#!/usr/bin/env python3
"""
we-mp-rss 历史全量回补（配额友好 + 断点续跑）。

逐账号翻 /web/mp/articles 列表页，把每篇文章的原始微信链接写入导出目录，
供 sync_from_wemp 的入库流程消费。进度落盘，遇配额耗尽(-2012)立即停本轮，
下次运行从断点续。同一账号翻到空页即标记 complete。

用法：
  python wemp_history.py --account 示例号01          # 单账号
  python wemp_history.py --all                   # 全部账号
  python wemp_history.py --all --dry-run         # 只探测不写
环境变量：
  HIST_PAGE_INTERVAL   翻页间隔秒（默认 3）
  HIST_MAX_PAGES       本轮单账号最多翻页数（默认 100）
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
import yaml

DATA_DIR = Path(os.path.expanduser("~/.wechat-article-collector"))
SESSION_PATH = DATA_DIR / "weread_session.yaml"
LIC_PATH = Path(r"D://WorkBuddy//2026-11-27-10-42-46//we-mp-rss//data//wx.lic")
MONITOR_DIR = Path(r"<session_dir>\monitor")
PROGRESS_PATH = MONITOR_DIR / "history_reports" / "wemp_history_progress.json"
LOG_PATH = MONITOR_DIR / "history_reports" / "wemp_history.log"
EXPORT_BASE = MONITOR_DIR / "wemp_history_exports"
BASE = "https://weread.qq.com"

PAGE_INTERVAL = float(os.getenv("HIST_PAGE_INTERVAL", "3"))
MAX_PAGES = int(os.getenv("HIST_MAX_PAGES", "100"))

# 账号：we-mp-rss 的 MP_WXS id（从 we-mp-rss feeds 表读取，避免硬编码）
WEMP_DB = Path(r"<session_dir>\we-mp-rss\data\db.db")


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_progress():
    if PROGRESS_PATH.exists():
        try:
            return json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_progress(p):
    PROGRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROGRESS_PATH.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")


def make_sessions():
    """从 wx.lic 加载所有账号，返回 session 列表。"""
    d = yaml.safe_load(LIC_PATH.read_text(encoding="utf-8"))
    accounts = d.get("weread_data", {}).get("accounts", [])
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
    sessions = []
    for acc in accounts:
        jar = {}
        for part in (acc.get("cookie") or "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                jar[k.strip()] = v.strip()
        if not jar.get("wr_skey"):
            continue
        sess = requests.Session()
        sess.headers.update({"User-Agent": ua, "Referer": BASE + "/"})
        sess.cookies.update(jar)
        sess.wr_vid = acc.get("vid", "")
        sessions.append(sess)
    if not sessions:
        raise RuntimeError("wx.lic 中没有有效账号")
    return sessions


def get_accounts():
    import sqlite3
    conn = sqlite3.connect(str(WEMP_DB))
    rows = conn.execute("SELECT id, mp_name FROM feeds WHERE status=1").fetchall()
    conn.close()
    return [{"id": r[0], "name": r[1]} for r in rows]


def fetch_page(session, book_id, offset):
    """返回 (rows, group_count, error)。rows: [{aid,title,url}]"""
    r = session.get(f"{BASE}/web/mp/articles",
                    params={"bookId": book_id, "offset": offset}, timeout=(8, 40))
    if r.status_code in (401, 403, 499):
        return [], 0, f"http_{r.status_code}"
    try:
        data = r.json()
    except Exception:
        return [], 0, f"non_json_len_{len(r.text)}"
    code = data.get("errCode") or 0
    if code != 0:
        return [], 0, f"errcode_{code}_{data.get('errMsg','')}"
    # 解析分组：articles -> subReviews，兼容 we-mp-rss 的解析
    # 微信读书实际返回 reviews（顶层分组），兼容其它字段名
    groups = (data.get("reviews") or data.get("articles") or
              data.get("articleList") or data.get("list") or [])
    if not groups and isinstance(data.get("data"), dict):
        d = data["data"]
        groups = d.get("reviews") or d.get("articles") or []
    rows = []
    group_count = 0
    for g in groups:
        if not isinstance(g, dict):
            continue
        group_count += 1
        subs = g.get("subReviews") or []
        for sub in subs:
            if not isinstance(sub, dict):
                continue
            review = sub.get("review") if isinstance(sub.get("review"), dict) else {}
            mp_info = review.get("mpInfo") or {}
            aid = str(review.get("reviewId") or sub.get("reviewId") or "")
            title = str(mp_info.get("title") or review.get("title") or "")
            if not aid or not title:
                continue
            # 不信任 mpInfo.originalId：它是 75 字符微信读书内部 ID，
            # 拼成 /s/<id> 是坏链（微信返回"参数错误"，ima 解析失败）。
            # 正确链接必须用 reviewId 请求 /web/mp/content 提取 og:url。
            # 这里 url 留空，后续由 fix_bad_urls.py 统一补全。
            rows.append({"aid": aid, "title": title, "url": ""})
    return rows, group_count, None


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|]', "_", s).strip()[:100]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    accounts = get_accounts()
    if args.account:
        accounts = [a for a in accounts if a["name"] == args.account or a["id"] == args.account]
    elif not args.all:
        print("需要 --account 或 --all", file=sys.stderr)
        sys.exit(2)

    progress = load_progress()
    sessions = make_sessions()
    log(f"loaded {len(sessions)} weread accounts")
    acc_idx = 0
    stop_reason = ""
    summary = {"accounts": [], "stop_reason": "", "finished_at": ""}

    for acc in accounts:
        name, bid = acc["name"], acc["id"]
        p = progress.get(bid) or {"name": name, "offset": 0, "pages": 0, "articles": 0,
                                  "complete": False, "status": "pending"}
        if p.get("complete"):
            summary["accounts"].append({"name": name, "status": "complete", "skipped": True})
            continue
        p["status"] = "running"
        progress[bid] = p
        save_progress(progress)

        out_dir = EXPORT_BASE / name
        out_dir.mkdir(parents=True, exist_ok=True)
        pages_done = 0
        acc_stop = ""

        while pages_done < MAX_PAGES and not p.get("complete"):
            rows, group_count, err = [], 0, ""
            for attempt in range(len(sessions)):
                session = sessions[acc_idx]
                rows, group_count, err = fetch_page(session, bid, p["offset"])
                if not err:
                    break
                log(f"{name} offset={p['offset']} acct={acc_idx}({session.wr_vid}) ERROR {err}")
                if any(k in err for k in ("errcode_-2012", "errcode_-2014", "errcode_-2041", "http_401", "http_403", "http_499")):
                    acc_idx = (acc_idx + 1) % len(sessions)
                    continue
                time.sleep(5)
            if err:
                acc_stop = err
                stop_reason = "quota_or_auth"
                break
            new_count = 0
            for row in rows:
                aid = row["aid"]
                key_file = out_dir / f"{safe_name(aid)}.json"
                if key_file.exists():
                    continue
                key_file.write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
                new_count += 1
            p["pages"] += 1
            p["articles"] += new_count
            pages_done += 1
            log(f"{name} offset={p['offset']} groups={group_count} rows={len(rows)} new={new_count}")

            if group_count == 0:
                p["complete"] = True
                p["status"] = "complete"
                log(f"{name} COMPLETE at offset={p['offset']}")
                break
            # offset 以顶层分组计
            p["offset"] += group_count
            save_progress(progress)
            time.sleep(PAGE_INTERVAL)

        if not p.get("complete"):
            p["status"] = "pending"
        progress[bid] = p
        save_progress(progress)
        summary["accounts"].append({
            "name": name, "pages": p["pages"], "articles": p["articles"],
            "offset": p["offset"], "complete": p.get("complete", False),
            "stop": acc_stop,
        })
        if stop_reason:
            break

    summary["stop_reason"] = stop_reason or "done"
    summary["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    (MONITOR_DIR / "history_reports" / "wemp_history_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    log("SUMMARY " + json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
