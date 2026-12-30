#!/usr/bin/env python3
"""薄适配（spec #34 / issue #38）：旧批量 URL 入库入口 → 统一写入网关。

只负责读取 fix_bad_urls_progress.json 里 status=ok 的 og:url 候选并组装 items，
逐条交给 scripts/tools/write_gateway.WriteGateway.import_item。门禁（og:url 三元组）、
判重、append-only 台账、预算、限流退避与 state 原子写入全部在网关内完成；
本脚本不直接调用 IMA、不直接写 state 或台账。

用法：
  python batch_import_urls.py --state <state.json> --ledger-dir <dir> \
      [--og-progress <json>] [--api-cjs <fake.cjs>] [--kb-id <id>] [--limit N] \
      [--dry-run] [--budget N] [--report <json>]
"""
import argparse
import json
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import write_gateway as wg  # noqa: E402

MONITOR = Path(r"<session_dir>\monitor")
DEFAULT_OG_PROGRESS = MONITOR / "history_reports" / "fix_bad_urls_progress.json"
DEFAULT_STATE = MONITOR / "state.json"
DEFAULT_CONFIG = MONITOR / "config.json"


def collect_items(og_path):
    data = json.loads(Path(og_path).read_text(encoding="utf-8"))
    items, seen = [], set()
    if not isinstance(data, dict):
        return items
    for value in data.values():
        if not isinstance(value, dict):
            continue
        url = str(value.get("url") or "").strip()
        if value.get("status") != "ok" or not url or url in seen:
            continue
        seen.add(url)
        items.append({"og_url": url, "url": url, "title": value.get("title") or "",
                      "account": value.get("account") or "",
                      "review_id": value.get("review_id") or ""})
    return items


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--og-progress", default=str(DEFAULT_OG_PROGRESS))
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--ledger-dir", default=str(wg.DEFAULT_LEDGER_DIR))
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--api-cjs", default=None)
    ap.add_argument("--kb-id", default=None)
    ap.add_argument("--folder-id", default=None)
    ap.add_argument("--actor", default="batch_import_urls")
    ap.add_argument("--channel", default="batch_url_import")
    ap.add_argument("--budget", type=int, default=None)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", default=None)
    args = ap.parse_args(argv)

    items = collect_items(args.og_progress)
    if args.limit:
        items = items[:args.limit]
    gw = wg.WriteGateway(state_path=args.state, ledger_dir=args.ledger_dir,
                         actor=args.actor, channel_prefix=args.channel,
                         budget=args.budget, dry_run=args.dry_run,
                         api_cjs=args.api_cjs, kb_id=args.kb_id,
                         folder_id=args.folder_id,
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
    report = {"adapter": "batch_import_urls", "command": "backfill",
              "dry_run": gw.dry_run, "candidates": len(items),
              "processed": len(results), "stopped": stopped,
              "calls_made": gw.used, "budget": gw.budget, "counts": counts,
              "results": results, "accounting": gw.accounting(wg.URL_LEDGER)}
    wg._write_report(report, args.report)
    print(json.dumps({"adapter": "batch_import_urls", "counts": counts,
                      "calls_made": gw.used, "stopped": stopped,
                      "accounting": {k: report["accounting"][k] for k in
                                     ("identified", "ok", "fail", "unaccounted")}},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
