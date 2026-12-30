#!/usr/bin/env python3
"""薄适配（spec #34 / issue #38）：旧微信读书全量历史同步 → 统一写入网关。

旧实现把微信读书 ~75 字符 originalId 当微信短链直调入库，违反 ADR-0002
（token 链不写 IMA）。现只负责从 we-mp-rss SQLite 读取候选并组装 items，
逐条交给 WriteGateway.import_item：只有 og:url 三元组齐全的永久长链才会入库；
token/短链被网关拒绝并写入 append-only pending 台账（带 reason_code），不写 IMA。
进度文件 wemp_sync_process.json 不再由本脚本直接写（由 url_ledger 台账替代，
重复运行按 state/台账幂等跳过）。

用法：
  python sync_weread_bulk.py --mp-id MP_WXS_3561132689 --days 2000 \
      --state <state.json> --ledger-dir <dir> [--api-cjs <cjs>] [--kb-id <id>] \
      [--limit N] [--dry-run] [--budget N] [--report <json>]
"""
import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import write_gateway as wg  # noqa: E402

MONITOR = Path(r"<session_dir>\monitor")
WEMP_DB = Path(r"<session_dir>\we-mp-rss\data\db.db")
STATE = MONITOR / "state.json"
CONFIG = MONITOR / "config.json"


def load_rows(db_path, mp_id, days):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cutoff = int(time.time()) - days * 86400
        return [dict(r) for r in conn.execute(
            "SELECT a.id, a.mp_id, a.title, a.url, a.publish_time, f.mp_name "
            "FROM articles a LEFT JOIN feeds f ON a.mp_id=f.id "
            "WHERE a.status!=3 AND a.publish_time>=? AND a.mp_id=? "
            "ORDER BY a.publish_time DESC", (cutoff, mp_id)).fetchall()]
    finally:
        conn.close()


def build_items(rows):
    items = []
    for row in rows:
        url = str(row.get("url") or "").strip()
        if not url.startswith("https://mp.weixin.qq.com/s"):
            continue
        items.append({"url": url, "og_url": url, "title": row.get("title") or "",
                      "account": row.get("mp_name") or row.get("mp_id") or "",
                      "review_id": str(row.get("id") or "")})
    return items


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mp-id", required=True)
    ap.add_argument("--days", type=int, default=2000)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--batch", type=int, default=10,
                    help="兼容旧参数；网关逐条记账，此值仅保留 CLI 兼容")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--db", default=str(WEMP_DB))
    ap.add_argument("--state", default=str(STATE))
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--ledger-dir", default=str(wg.DEFAULT_LEDGER_DIR))
    ap.add_argument("--api-cjs", default=None)
    ap.add_argument("--kb-id", default=None)
    ap.add_argument("--actor", default="sync_weread_bulk")
    ap.add_argument("--channel", default="weread-bulk")
    ap.add_argument("--budget", type=int, default=None)
    ap.add_argument("--report", default=None)
    args = ap.parse_args(argv)

    rows = load_rows(args.db, args.mp_id, args.days)
    items = build_items(rows)
    if args.limit > 0:
        items = items[:args.limit]
    gw = wg.WriteGateway(state_path=args.state, ledger_dir=args.ledger_dir,
                         actor=args.actor, channel_prefix=args.channel,
                         budget=args.budget, dry_run=args.dry_run,
                         api_cjs=args.api_cjs, kb_id=args.kb_id,
                         config_path=args.config if Path(args.config).is_file() else None)
    results, stopped = [], None
    for item in items:
        res = gw.import_item(item)
        results.append({"title": item.get("title", ""), "result": res})
        if res["status"] == "budget_stopped":
            stopped = "budget"
            break
        if res.get("reason_code") in ("RATE_LIMIT_RETRY_EXHAUSTED", "RATE_LIMIT_HALTED"):
            stopped = "rate_limit"
            break
    counts = {}
    for row in results:
        status = row["result"].get("status", "unknown")
        counts[status] = counts.get(status, 0) + 1
    report = {"adapter": "sync_weread_bulk", "command": "backfill",
              "mp_id": args.mp_id, "scanned": len(rows), "candidates": len(items),
              "dry_run": gw.dry_run, "processed": len(results), "stopped": stopped,
              "calls_made": gw.used, "budget": gw.budget, "counts": counts,
              "results": results, "accounting": gw.accounting(wg.URL_LEDGER)}
    wg._write_report(report, args.report)
    print(json.dumps({"adapter": "sync_weread_bulk", "mp_id": args.mp_id,
                      "candidates": len(items), "counts": counts,
                      "calls_made": gw.used, "stopped": stopped,
                      "accounting": {k: report["accounting"][k] for k in
                                     ("identified", "ok", "fail", "unaccounted")}},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
