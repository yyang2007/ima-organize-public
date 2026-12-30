#!/usr/bin/env python3
"""
从 we-mp-rss 的 SQLite 读取文章，生成伪 md 导出目录，供 ima_sync.js --url-mode 去重入库。

流程：
1. 读 we-mp-rss/data/db.db 的 articles 表（可按 mp_id / 近 N 天过滤）
2. 用 process.json 记录已同步过的文章 id，实现增量
3. 生成伪 md（# 标题 / - 公众号 / - 原文 URL 为原始 mp.weixin.qq.com 链接）
4. 调用 ima_sync.js --url-mode 去重入库（spec #34 / #38 起该模式已退役并拒绝，
   统一改走 scripts/tools/write_gateway.py；此处失败即不推进 synced 进度）
5. 更新 process.json

用法：
  python sync_from_wemp.py --days 2
  python sync_from_wemp.py --mp-id MP_WXS_xxx --days 1
  python sync_from_wemp.py --dry-run
环境变量：
  WEMP_DB       we-mp-rss 数据库路径（默认工作区 we-mp-rss/data/db.db）
  SYNC_DAYS     默认回溯天数（命令行 --days 覆盖）
"""
import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

MONITOR_DIR = Path(r"<session_dir>\monitor")
sys.path.insert(0, str(MONITOR_DIR))
from state_lock import StateFile

WEMP_DB = Path(os.getenv("WEMP_DB", r"<session_dir>\we-mp-rss\data\db.db"))
EXPORT_DIR = MONITOR_DIR / "wemp_exports"
PROCESS_PATH = MONITOR_DIR / "history_reports" / "wemp_sync_process.json"
IMA_SYNC = MONITOR_DIR / "ima_sync.js"


def load_process():
    if PROCESS_PATH.exists():
        try:
            return json.loads(PROCESS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_process(p):
    """锁内重读最新 process -> 合并本次 synced -> 原子写，避免与 bulk 脚本并发覆盖。"""
    PROCESS_PATH.parent.mkdir(parents=True, exist_ok=True)
    sf = StateFile(PROCESS_PATH)
    with sf.locked() as fresh:
        fresh.setdefault("synced", {})
        for k, v in (p.get("synced") or {}).items():
            fresh["synced"][k] = v
        fresh["last_run"] = p.get("last_run") or time.strftime("%Y-%m-%dT%H:%M:%S")
        sf.commit(fresh)


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s).strip()[:100]


def to_iso(ts):
    """we-mp-rss publish_time 是 Unix 秒。"""
    try:
        n = int(ts)
        if n <= 0:
            return ""
        return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(n))
    except Exception:
        return str(ts or "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=int(os.getenv("SYNC_DAYS", "2")))
    ap.add_argument("--mp-id", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-import", action="store_true", help="只生成伪 md，不调用 ima_sync")
    args = ap.parse_args()

    if not WEMP_DB.exists():
        print(json.dumps({"error": "we-mp-rss 数据库不存在", "path": str(WEMP_DB)}, ensure_ascii=False))
        sys.exit(2)

    process = load_process()
    synced = process.get("synced", {})

    conn = sqlite3.connect(str(WEMP_DB))
    conn.row_factory = sqlite3.Row
    cutoff = int(time.time()) - args.days * 86400
    sql = (
        "SELECT a.id, a.mp_id, a.title, a.url, a.publish_time, f.mp_name "
        "FROM articles a LEFT JOIN feeds f ON a.mp_id = f.id "
        "WHERE a.status != 3 AND a.publish_time >= ?"
    )
    params = [cutoff]
    if args.mp_id:
        sql += " AND a.mp_id = ?"
        params.append(args.mp_id)
    sql += " ORDER BY a.publish_time DESC"
    rows = conn.execute(sql, params).fetchall()
    conn.close()

    # 清空导出目录，仅写本次待同步文章
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    for old in EXPORT_DIR.glob("*.md"):
        old.unlink()

    pending = []
    for r in rows:
        aid = r["id"]
        if aid in synced:
            continue
        url = (r["url"] or "").strip()
        if not re.match(r"https?://mp\.weixin\.qq\.com/s", url):
            # 尝试把 weread 阅读器链接跳过（ima 会显示 URL 标题）
            continue
        title = (r["title"] or "").strip()
        if not title or not url:
            continue
        account = (r["mp_name"] or r["mp_id"] or "未知").strip()
        fname = safe_name(title) + ".md"
        content = (
            f"# {title}\n\n"
            f"- 公众号：{account}\n"
            f"- 原文：{url}\n"
            f"- 发布时间：{to_iso(r['publish_time'])}\n\n"
            f"（we-mp-rss 增量同步，正文由 ima 服务端抓取）\n"
        )
        (EXPORT_DIR / fname).write_text(content, encoding="utf-8")
        pending.append({"id": aid, "title": title, "url": url, "account": account, "file": fname})

    result = {
        "scanned": len(rows),
        "pending": len(pending),
        "export_dir": str(EXPORT_DIR),
        "titles": [p["title"] for p in pending][:20],
    }

    if not args.dry_run and not args.no_import and pending:
        cmd = ["node", str(IMA_SYNC), "--dir", str(EXPORT_DIR), "--url-mode"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=str(MONITOR_DIR))
        if proc.returncode != 0:
            # ima_sync --url-mode 已退役（指向 write_gateway）；失败不得把条目误记为 synced。
            result["error"] = "ima_sync_url_mode_refused"
            result["ima_sync_stderr"] = (proc.stderr or "").strip()[-300:]
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        try:
            # ima_sync.js 输出可能有前置日志行，取第一个完整 JSON 对象（balanced braces）
            text = proc.stdout
            start = text.find("{")
            depth = 0
            end = -1
            for i in range(start, len(text)):
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
            report = json.loads(text[start:end]) if end > 0 else {}
        except Exception:
            report = {"raw": proc.stdout[-1000:], "stderr": proc.stderr[-500:]}
        result["ima_report"] = {
            "imported": len(report.get("imported", [])),
            "skipped_ima": len(report.get("skipped_ima", [])),
            "skipped_state": len(report.get("skipped_state", [])),
            "failed": len(report.get("failed", [])),
        }
        # 所有非失败的都视为已处理（成功入库或去重跳过）
        failed_titles = {f.get("title") for f in report.get("failed", [])}
        for p in pending:
            if p["title"] not in failed_titles:
                synced[p["id"]] = {
                    "title": p["title"],
                    "account": p["account"],
                    "url": p["url"],
                    "synced_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
        process["synced"] = synced
        process["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        save_process(process)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
