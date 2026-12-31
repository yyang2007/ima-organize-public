#!/usr/bin/env python3
"""ADR-001 灰度版：解析今日新增 token 链，只记账，不写 IMA。

阶段 0.5（阶段 0 入库之后、阶段 1 整理之前）执行。

设计约束（灰度期，故意保守）：
  - 不调用 import_urls，不写 state.json，不删任何条目
  - 台账 append-only：_automation_runs/ledger/pending_urls.jsonl
  - 一条 URL 只解析一次（台账已有记录即跳过），避免重复消耗配额
  - 失败只记 error_type，不重试超过 2 次（沿用 fix_long_token_urls 的语义）

台账每条记录：
  {at, run_id, old_url, title, account, status, good_url, error_type}

status:
  resolved  已取到 og:url（/s?__biz=...），灰度期不写入，仅记录
  pending   解析失败，需人工/兜底。error_type 说明原因

退出码：0 正常（哪怕有 pending）；2 环境错误（无 state / 无凭据）

用法：
  python scripts/tools/pending_url_resolve.py                 # 默认：今日新增
  python scripts/tools/pending_url_resolve.py --since 2026-12-12
  python scripts/tools/pending_url_resolve.py --limit 5       # 小批试跑
  python scripts/tools/pending_url_resolve.py --report        # 只读汇总，不解析
  python scripts/tools/pending_url_resolve.py --self-test     # 离线校验台账逻辑
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from write_gateway import gate_og_url  # noqa: E402  (spec #34/#38: 唯一写前门禁判据)

ROOT = Path(r"<repo_root>")
WEMP_ROOT = Path(r"<session_dir>\we-mp-rss")
MONITOR = Path(r"<session_dir>\monitor")
STATE = MONITOR / "state.json"
DB = WEMP_ROOT / "data" / "db.db"
GUARDS = ROOT / "config" / "guards.json"
LEDGER_DIR = ROOT / "_automation_runs" / "ledger"
LEDGER = LEDGER_DIR / "pending_urls.jsonl"

TOKEN_RE = re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]{40,})")
DELAY = float(os.getenv("PENDING_DELAY", "3"))


# ---------- 台账 ----------
def read_ledger():
    if not LEDGER.exists():
        return {}
    out = {}
    for line in LEDGER.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue  # 跳过损坏行，不中断
        if r.get("old_url"):
            out[r["old_url"]] = r
    return out


def append_ledger(rec):
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------- 数据源 ----------
def load_cutoff():
    try:
        g = json.loads(GUARDS.read_text(encoding="utf-8"))
        return g.get("token_url_cutoff") or datetime.now().strftime("%Y-%m-%d")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d")


def load_mp_map():
    if not DB.exists():
        return {}
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row
    try:
        return {r["mp_name"]: r["id"].replace("MP_WXS_", "")
                for r in conn.execute("select mp_name,id from feeds where id like 'MP_WXS_%'")}
    finally:
        conn.close()


def collect_targets(since):
    state = json.loads(STATE.read_text(encoding="utf-8"))
    imported = state.get("imported", {})
    mp_map = load_mp_map()
    out = []
    for url, v in imported.items():
        if not isinstance(v, dict):
            continue
        if str(v.get("date", ""))[:10] < since:
            continue
        m = TOKEN_RE.search(url)
        if not m:
            continue
        out.append({
            "old_url": url,
            "token": m.group(1),
            "title": v.get("title", ""),
            "account": v.get("account", ""),
            "date": str(v.get("date", ""))[:19],
            "mp_digits": mp_map.get(v.get("account", "")),
        })
    return out


# ---------- 解析器（延迟导入，避免 --report/--self-test 拉起 we-mp-rss 栈）----------
_fetcher = None
VENV_PY = WEMP_ROOT / ".venv" / "Scripts" / "python.exe"


def ensure_deps():
    """本脚本依赖 requests + pyyaml，只有 we-mp-rss venv 装了。
    若被别的解释器（如 3.13.12 便携版）启动，自动 re-exec 到 venv，
    使调用方无需关心解释器路径。"""
    try:
        import requests  # noqa: F401
        import yaml  # noqa: F401
        return
    except ImportError:
        pass
    if VENV_PY.exists() and Path(sys.executable).resolve() != VENV_PY.resolve():
        os.execv(str(VENV_PY), [str(VENV_PY), os.path.abspath(__file__)] + sys.argv[1:])
    raise SystemExit("缺少 requests/pyyaml，且未找到 we-mp-rss venv python")


def get_fetcher():
    global _fetcher
    if _fetcher is not None:
        return _fetcher
    ensure_deps()
    sys.path.insert(0, str(WEMP_ROOT))
    cwd = os.getcwd()
    os.chdir(WEMP_ROOT)
    from core.wx.model.weread_mp import MpsWereadMP  # noqa: E402
    wx = MpsWereadMP()
    wx._load_weread_auth()
    os.chdir(cwd)

    def fetch(review_id):
        for attempt in range(2):
            try:
                r = wx._weread_http_get(
                    "https://weread.qq.com/web/mp/content",
                    params={"reviewId": review_id}, include_ticket=True, timeout=(10, 60),
                )
            except Exception as e:
                return "", "req_err_" + str(e)[:30]
            if r.status_code != 200 or len(r.text) < 1000:
                return "", f"http_{r.status_code}_len_{len(r.text)}"
            m = re.search(r'<meta property="og:url" content="([^"]+)"', r.text)
            if m:
                url = m.group(1).replace("&amp;", "&")
                return (url, "ok") if "/s?" in url else ("", "bad_og")
            if "-2012" in r.text or "验证" in r.text[:500]:
                if attempt == 0:
                    try:
                        wx._load_weread_auth()
                    except Exception:
                        pass
                    time.sleep(3)
                    continue
                return "", "skey_expired"
            return "", "no_og"
        return "", "unknown"

    _fetcher = fetch
    return _fetcher


# ---------- 自测（离线，不碰网络）----------
def self_test():
    """验证台账去重 + 分类逻辑，用临时文件，不污染真实台账。"""
    global LEDGER, LEDGER_DIR
    tmp_dir = ROOT / "_automation_runs" / "2026-12-12" / "_selftest_ledger"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    old_ledger, old_dir = LEDGER, LEDGER_DIR
    LEDGER, LEDGER_DIR = tmp_dir / "pending_urls.jsonl", tmp_dir
    if LEDGER.exists():
        LEDGER.unlink()
    try:
        append_ledger({"at": "t0", "old_url": "u1", "status": "resolved", "good_url": "g1"})
        append_ledger({"at": "t1", "old_url": "u2", "status": "pending", "error_type": "no_og"})
        led = read_ledger()
        assert len(led) == 2, f"台账行数应为 2，实际 {len(led)}"
        assert led["u1"]["status"] == "resolved"
        assert led["u2"]["error_type"] == "no_og"
        # 同 URL 再写一次，read_ledger 应保留最后一条（append-only，读时取最新）
        append_ledger({"at": "t2", "old_url": "u2", "status": "resolved", "good_url": "g2"})
        led = read_ledger()
        assert led["u2"]["status"] == "resolved", "重复记录应以最后一条为准"
        # 损坏行不应中断
        with LEDGER.open("a", encoding="utf-8") as f:
            f.write("{bad json\n")
        assert len(read_ledger()) == 2, "损坏行应被跳过"
        print("SELFTEST PASS: 台账去重 / 覆盖 / 脏行容错 均正确")
        return 0
    finally:
        LEDGER, LEDGER_DIR = old_ledger, old_dir


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="", help="起始日期 YYYY-MM-DD，默认取 guards.json 的 cutoff")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--report", action="store_true", help="只读汇总，不解析")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()

    if a.self_test:
        return self_test()

    if not STATE.exists():
        print(json.dumps({"error": "state_not_found", "path": str(STATE)}, ensure_ascii=False))
        return 2

    since = a.since or load_cutoff()
    targets = collect_targets(since)
    ledger = read_ledger()
    done = {u for u, r in ledger.items() if r.get("status") in ("resolved", "pending")}
    todo = [t for t in targets if t["old_url"] not in done]
    if a.limit:
        todo = todo[:a.limit]

    if a.report:
        by_status = {}
        for t in targets:
            r = ledger.get(t["old_url"])
            k = (r or {}).get("status", "untouched")
            by_status[k] = by_status.get(k, 0) + 1
        print(json.dumps({
            "since": since,
            "targets": len(targets),
            "by_status": by_status,
            "ledger_total": len(ledger),
        }, ensure_ascii=False, indent=1))
        return 0

    resolved = pending = skipped = 0
    samples = []
    for t in todo:
        if not t["mp_digits"]:
            append_ledger({"at": datetime.now().isoformat(timespec="seconds"),
                           "old_url": t["old_url"], "title": t["title"][:60],
                           "account": t["account"], "item_date": t.get("date", "")[:10],
                           "status": "pending", "error_type": "account_unmapped",
                           "reason_code": "account_unmapped"})
            pending += 1
            samples.append(("account_unmapped", t["title"][:30]))
            continue
        fetch = get_fetcher()
        good, status = fetch(f"MP_WXS_{t['mp_digits']}_{t['token']}")
        rec = {"at": datetime.now().isoformat(timespec="seconds"),
               "old_url": t["old_url"], "title": t["title"][:60],
               "account": t["account"], "item_date": t.get("date", "")[:10]}
        if status == "ok":
            # 写前门槛同一判据：只有 __biz+mid+idx 齐全的长链才算 resolved。
            gate = gate_og_url(good)
            if gate["ok"]:
                rec.update({"status": "resolved", "good_url": good,
                            "new_url": gate["canonical"], "reason_code": "OG_URL_TRIPLE_OK"})
                resolved += 1
            else:
                rec.update({"status": "pending", "error_type": "bad_og",
                            "reason_code": gate["reason_code"]})
                pending += 1
                samples.append((gate["reason_code"], t["title"][:30]))
        else:
            rec.update({"status": "pending", "error_type": status, "reason_code": status})
            pending += 1
            samples.append((status, t["title"][:30]))
        append_ledger(rec)
        time.sleep(DELAY * 3 if status in ("skey_expired", "no_og") else DELAY)

    skipped = len(targets) - len(todo)
    print(json.dumps({
        "since": since,
        "targets": len(targets),
        "processed": len(todo),
        "resolved": resolved,
        "pending": pending,
        "skipped_already_logged": skipped,
        "pending_samples": samples[:8],
        "note": "灰度期只记账不写入；pending 汇总见 --report",
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
