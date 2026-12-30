#!/usr/bin/env python3
"""Ticket #35: thin full-reconciliation backfill orchestrator (V2).

Consumes the spec28 read-only pipeline outputs (enumerate_weread_readonly ->
build_identity_mirror -> build_weread_minus_ima) and delegates EVERY write to
``write_gateway.WriteGateway.import_item``. This module deliberately contains
no second identity/gate implementation and no direct IMA / node call: the
gateway is the only write path (spec #34 / issue #38).

Inputs (all CLI-injected, all read-only here):
  --diff-dir            output dir of build_weread_minus_ima (JSONL files)
  --account-status      account_status.json (network_confirmed / enumeration_mode)
  --state / --ledger-dir / --api-cjs / --kb-id ...  forwarded to the gateway

Behaviour:
  - candidate rows are handed to gateway.import_item as-is; the gateway
    enforces the parsed og:url triple, rejects token/short/incomplete URLs
    into its append-only pending ledger and never writes them to IMA;
  - diff pending / identity-incomplete rows are recorded in the pending
    ledger via the same gateway seam and listed in the pending todo output;
  - -2012/401 accounts are reported separately from diff and never used to
    infer a total;
  - repeat runs are idempotent (gateway dedup => already_done, no second
    write); budget caps stop cleanly; official rate limits are handled by
    the gateway's bounded backoff;
  - user-confirmed intentional cleanups are skipped via --exclude-list
    (default config/intentional_exclusions.csv) before the gateway seam,
    without altering diff facts or writing ledger rows;
  - report never claims a live network confirmation in offline/fixture mode.

Usage:
  python scripts/tools/backfill_weread_gaps.py --diff-dir <dir> \
      --account-status <json> --state <state.json> --ledger-dir <dir> \
      [--api-cjs <fake.cjs>] [--kb-id <id>] [--actor <who>] [--budget N] \
      [--exclude-list <csv>] [--dry-run] [--report <json>]
"""
import argparse
import json
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
REPO_ROOT = TOOLS.parents[1]
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import write_gateway as gw  # noqa: E402  (single write seam)
import intentional_exclusions as ix  # noqa: E402  (user-confirmed cleanup skip)
from _spec28_io import file_manifest, read_jsonl  # noqa: E402

SCHEMA_VERSION = "weread-backfill/v1"
CANDIDATES = "weread_minus_ima_candidates.csv.jsonl"
DIFF_PENDING = "weread_pending.csv.jsonl"
IDENTITY_INCOMPLETE = "weread_identity_incomplete.csv.jsonl"
DENOMINATOR = "denominator_unavailable.csv.jsonl"
DIFF_REPORT = "diff_report.json"
DEFAULT_CHANNEL = "weread_backfill"


def _read_rows(path):
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"DIFF_FILE_MISSING:{p.name}")
    return read_jsonl(p)


def _existing_pending_keys(ledger_dir):
    rows = gw._read_rows(Path(ledger_dir) / gw.PENDING_LEDGER)
    return {(str(r.get("review_id") or ""), str(r.get("old_url") or ""))
            for r in rows}


def _item_from_row(row, dry_run, kb_id, folder_id, channel, reason_hint=""):
    og = str(row.get("og_url") or "")
    item = {
        "review_id": str(row.get("review_id") or ""),
        "title": str(row.get("title") or ""),
        "account": str(row.get("account_name") or ""),
        "account_id": str(row.get("account_id") or ""),
        "og_url": og,
        "url": og,
        "channel": channel,
        "error_type": str(reason_hint or row.get("pending_error") or ""),
    }
    if kb_id:
        item["kb_id"] = kb_id
    if folder_id:
        item["folder_id"] = folder_id
    return item


def run_backfill(args):
    diff = Path(args.diff_dir)
    candidates = _read_rows(diff / CANDIDATES)
    pending_rows = _read_rows(diff / DIFF_PENDING)
    identity_rows = _read_rows(diff / IDENTITY_INCOMPLETE)
    denom_rows = _read_rows(diff / DENOMINATOR)

    status = json.loads(Path(args.account_status).read_text(encoding="utf-8"))
    offline_fixture = bool(args.offline_fixture) or \
        status.get("enumeration_mode") == "offline_fixture"
    network_confirmed = bool(status.get("network_confirmed")) and not offline_fixture

    exclusions = ix.load_exclusions(args.exclude_list, required=bool(args.exclude_list))

    report_path = Path(args.report)
    todo_path = Path(args.pending_todo)
    protected = [diff / CANDIDATES, diff / DIFF_PENDING, diff / IDENTITY_INCOMPLETE,
                 diff / DENOMINATOR, diff / DIFF_REPORT, Path(args.account_status),
                 Path(args.config) if args.config else None, Path(args.state),
                 Path(exclusions.path) if exclusions.path else None]
    protected = [p for p in protected if p is not None]
    if any(report_path.resolve() == p.resolve() or todo_path.resolve() == p.resolve()
           for p in protected):
        raise ValueError("BACKFILL_OUTPUT_OVERWRITES_INPUT")

    gateway = gw.WriteGateway(
        state_path=args.state,
        ledger_dir=args.ledger_dir,
        reorg_path=args.reorg,
        actor=args.actor,
        channel_prefix=args.channel or DEFAULT_CHANNEL,
        budget=args.budget,
        dry_run=args.dry_run,
        api_cjs=args.api_cjs,
        kb_id=args.kb_id,
        folder_id=args.folder_id,
        max_retries=args.max_retries,
        backoff_base=args.backoff_base,
        config_path=args.config or (REPO_ROOT / "scripts/monitor/config.json"),
    )

    counts = {
        "candidates_total": len(candidates),
        "eligible": 0, "written_ok": 0, "written_fail": 0, "already_done": 0,
        "rejected_pending": 0, "pending_from_diff": 0, "skipped": 0,
        "budget_stopped": 0, "dry_run": 0, "excluded_intentional": 0,
    }
    results, pending, reason_codes = [], [], set()
    excluded_items = []
    stopped = None
    seen = set()
    pending_keys = _existing_pending_keys(args.ledger_dir)

    def _excluded(row, rid, og):
        hit, match_key = exclusions.match(dict(row, review_id=rid, og_url=og))
        if hit:
            counts["excluded_intentional"] += 1
            excluded_items.append({"review_id": rid, "title": str(row.get("title") or ""),
                                   "og_url": og, "match_key": match_key,
                                   "reason": "USER_INTENTIONAL_CLEANUP"})
        return hit

    for idx, row in enumerate(candidates):
        rid = str(row.get("review_id") or "")
        og = str(row.get("og_url") or "")
        key = (rid, og)
        if key in seen:
            counts["skipped"] += 1
            continue
        seen.add(key)
        if _excluded(row, rid, og):
            continue
        gate = gw.gate_og_url(og)
        if gate["ok"]:
            counts["eligible"] += 1
        item = _item_from_row(row, args.dry_run, args.kb_id, args.folder_id,
                              gateway.channel_prefix, row.get("reason_code") or "")
        if args.dry_run and not gate["ok"]:
            # Gate failure in dry-run must not append to any ledger.
            counts["rejected_pending"] += 1
            reason_codes.add(gate["reason_code"])
            pending.append({"review_id": rid, "reason_code": gate["reason_code"],
                            "og_url": og, "source": "dry_run_gate",
                            "account_id": str(row.get("account_id") or ""),
                            "account_name": str(row.get("account_name") or "")})
            continue
        res = gateway.import_item(item)
        code = str(res.get("reason_code") or "")
        if code:
            reason_codes.add(code)
        result = {"review_id": rid, "title": str(row.get("title") or ""),
                  "status": res.get("status"), "reason_code": code,
                  "triple_key": gate["triple_key"], "hit_key": res.get("hit_key", ""),
                  "og_url": og, "gate_ok": gate["ok"], "gate_reason": gate["reason_code"]}
        results.append(result)
        state = res.get("status")
        if state == "ok":
            counts["written_ok"] += 1
        elif state == "duplicate":
            counts["already_done"] += 1
        elif state == "rejected":
            counts["rejected_pending"] += 1
            pending.append({"review_id": rid, "reason_code": code, "og_url": og,
                            "source": "candidate_gate",
                            "account_id": str(row.get("account_id") or ""),
                            "account_name": str(row.get("account_name") or "")})
            pending_keys.add((rid, og))
        elif state == "fail":
            counts["written_fail"] += 1
            if code == "RATE_LIMIT_RETRY_EXHAUSTED":
                stopped = "rate_limit"
        elif state == "budget_stopped":
            counts["budget_stopped"] += 1
            stopped = "budget"
        elif state == "dry_run":
            counts["dry_run"] += 1
        if stopped:
            counts["skipped"] += len(candidates) - idx - 1
            break

    # Diff-produced pending / identity-incomplete rows are never candidates.
    # Route them through the same gateway seam so a reason code lands in the
    # append-only pending ledger; dry-run only lists them (no writes).
    for source, rows in (("diff_pending", pending_rows),
                         ("identity_incomplete", identity_rows)):
        for row in rows:
            rid = str(row.get("review_id") or "")
            og = str(row.get("og_url") or "")
            if _excluded(row, rid, og):
                continue
            diff_reason = str(row.get("reason_code") or "")
            if diff_reason:
                reason_codes.add(diff_reason)
            entry = {"review_id": rid, "reason_code": diff_reason or "OG_UNRESOLVED",
                     "og_url": og, "source": source,
                     "account_id": str(row.get("account_id") or ""),
                     "account_name": str(row.get("account_name") or "")}
            pending.append(entry)
            if args.dry_run:
                continue
            if (rid, og) in pending_keys:
                counts["skipped"] += 1
                continue
            item = _item_from_row(row, False, args.kb_id, args.folder_id,
                                  gateway.channel_prefix, diff_reason)
            res = gateway.import_item(item)
            if res.get("reason_code"):
                reason_codes.add(str(res["reason_code"]))
                entry["reason_code"] = str(res["reason_code"])
            pending_keys.add((rid, og))
            counts["pending_from_diff"] += 1

    denom_accounts = [{"review_id": r.get("review_id"), "account_id": r.get("account_id"),
                       "account_name": r.get("account_name"),
                       "reason_code": r.get("reason_code")}
                      for r in denom_rows]
    denom_rids = {str(r.get("review_id") or "") for r in denom_rows
                  if not str(r.get("review_id") or "").startswith("ACCOUNT:")}
    candidate_rids = {str(r.get("review_id") or "") for r in candidates}
    denom_in_candidates = len(denom_rids & candidate_rids)

    accounting = gateway.accounting(gw.URL_LEDGER)
    written = [r for r in results if r["status"] == "ok"]
    excluded_rids = {str(r.get("review_id") or "") for r in excluded_items}
    touched_rids = ({str(r.get("review_id") or "") for r in results} |
                    {str(p.get("review_id") or "") for p in pending})
    invariants = {
        "accounting_unaccounted_is_zero": accounting["unaccounted"] == 0,
        "written_all_have_parsed_triple": all(r["gate_ok"] and r["triple_key"] for r in written),
        "denominator_not_in_candidate_set": denom_in_candidates == 0,
        "network_confirmed_not_faked": (not offline_fixture) or (not network_confirmed),
        "output_paths_disjoint_from_inputs": True,
        "excluded_never_reached_gateway": not (excluded_rids & touched_rids),
    }
    report = {
        "schema_version": SCHEMA_VERSION,
        "command": "backfill_weread_gaps",
        "read_only": False,
        "write_control": True,
        "dry_run": bool(args.dry_run),
        "network_confirmed": network_confirmed,
        "enumeration_mode": status.get("enumeration_mode", ""),
        "offline_fixture": offline_fixture,
        "fixture_derived": offline_fixture,
        "unverifiable": (status.get("unverifiable") or
                         ("offline fixture inputs; no real IMA write or live "
                          "enumeration confirmed this round" if offline_fixture else "")),
        "actor": args.actor,
        "channel": gateway.channel_prefix,
        "stopped": stopped,
        "budget": gateway.budget,
        "calls_made": gateway.used,
        "counts": counts,
        "reason_codes": sorted(reason_codes),
        "exclusions": {
            "path": exclusions.path,
            "listed": len(exclusions),
            "excluded_count": len(excluded_items),
            "excluded_items": excluded_items,
        },
        "pending": pending,
        "denominator_unavailable": denom_accounts,
        "results": results,
        "accounting": accounting,
        "invariants": invariants,
        "inputs": file_manifest([diff / CANDIDATES, diff / DIFF_PENDING,
                                 diff / IDENTITY_INCOMPLETE, diff / DENOMINATOR,
                                 diff / DIFF_REPORT, Path(args.account_status),
                                 Path(args.state)] +
                                ([Path(args.config)] if args.config else []) +
                                ([Path(exclusions.path)] if exclusions.path else [])),
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8", newline="\n")
    todo_path.parent.mkdir(parents=True, exist_ok=True)
    todo_path.write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in pending),
                         encoding="utf-8", newline="\n")
    print(json.dumps({"command": "backfill_weread_gaps", "counts": counts,
                      "stopped": stopped, "calls_made": gateway.used,
                      "offline_fixture": offline_fixture,
                      "network_confirmed": network_confirmed,
                      "unaccounted": accounting["unaccounted"],
                      "invariants": invariants}, ensure_ascii=False))
    return 0 if all(invariants.values()) else 1


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--diff-dir", required=True)
    ap.add_argument("--account-status", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--ledger-dir", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--pending-todo", default=None)
    ap.add_argument("--config", default=None)
    ap.add_argument("--api-cjs", default=None)
    ap.add_argument("--kb-id", default=None)
    ap.add_argument("--folder-id", default=None)
    ap.add_argument("--reorg", default=None)
    ap.add_argument("--actor", default=DEFAULT_CHANNEL)
    ap.add_argument("--channel", default=DEFAULT_CHANNEL)
    ap.add_argument("--budget", type=int, default=None)
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--backoff-base", type=float, default=3.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--offline-fixture", action="store_true",
                    help="force fixture-derived labelling even if status omits it")
    ap.add_argument("--exclude-list", default=None,
                    help="user-confirmed intentional cleanup CSV (default: config/intentional_exclusions.csv)")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.pending_todo:
        args.pending_todo = str(Path(args.report).with_name("backfill_pending_todo.jsonl"))
    try:
        return run_backfill(args)
    except (OSError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"WEREAD_BACKFILL_FAIL: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
