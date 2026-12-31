#!/usr/bin/env python3
"""Read-only log inventory and consumer migration checks; never changes Git or logs."""
import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

SERVICE_LOGS = {
    "_automation_runs/2026-12-10/we-mp-rss_server.log",
    "_automation_runs/2026-12-06/8001_server.log",
    "_automation_runs/2026-12-11/we-mp-rss_server_reauth.log",
}
CONSUMER_LOGS = {
    "_automation_runs/2026-12-09/fix_longtoken_full.log": "12-09_first",
    "_automation_runs/2026-12-09/fix_longtoken_full2.log": "12-09_second",
    "_automation_runs/2026-12-12/fix_long_token_full.log": "12-12_full",
}
AUDIT_HINTS = ("guard", "archive", "migration", "rehearsal", "step4", "fix_longtoken", "fix_long_token", "settle", "ingest")
DEBUG_HINTS = ("skey", "token", "cookie", "qr_poll", "login", "probe", "diag", "refresh", "fetch_urls")
HARDCODED_PATHS = ("D:/WorkBuddy", "C:/Users/Administrator", "D:/IMA整理", r"D:\IMA整理")
EXACT_REFERENCES = {
    "_automation_runs/2026-11-28/move_600.log": ["outputs/未分类_搬运结果.md:35"],
    "_automation_runs/2026-11-28/stage4.log": ["_automation_runs/2026-11-28/run.md:87"],
    "_automation_runs/2026-11-28/update.log": ["_automation_runs/2026-11-28/run.md:96"],
    "_automation_runs/2026-11-29/inventory_uncategorized.log": ["_automation_runs/2026-11-29/run_uncategorized_inventory.md:44"],
    "_automation_runs/2026-11-29/manual_incremental.log": ["outputs/手动整理_2026-11-29/手动整理报告.md:20"],
    "_automation_runs/2026-11-29/manual_merge.log": ["outputs/手动整理_2026-11-29/手动整理报告.md:37"],
    "_automation_runs/2026-11-29/stage4_manual.log": ["_automation_runs/2026-11-29/run_classification.md:52"],
    "_automation_runs/2026-11-29/uncategorized_sort.log": ["_automation_runs/2026-11-29/run_uncategorized_reclassify.md:51"],
    "_automation_runs/2026-11-29/update_manual.log": ["_automation_runs/2026-11-29/run_classification.md:61"],
    "_automation_runs/2026-12-08/aicodecell_history_fetch.log": ["outputs/AI代码蜂巢x_历史URL回补报告.md:49"],
    "_automation_runs/2026-12-08/aicodecell_og_fix.log": ["outputs/AI代码蜂巢x_历史URL回补报告.md:50"],
    "_automation_runs/2026-12-08/aicodecell_url_import.log": ["outputs/AI代码蜂巢x_历史URL回补报告.md:51"],
    "_automation_runs/2026-12-10/step4_continue_v2.log": [".workbuddy/memory/2026-12-11.md:36", "_automation_runs/2026-12-11/run.md:126"],
    "_automation_runs/2026-12-11/step4_minimal_verify.log": [".workbuddy/memory/2026-12-11.md:21"],
    "_automation_runs/2026-12-12/fix_long_token_full.log": [".workbuddy/memory/automations/f3bd8d15-b5c5-4c5d-8fb2-1216a6b8105f/memory.md:258"],
    "_automation_runs/2026-12-12/stageA_guard_rehearsal.log": [".workbuddy/memory/2026-12-12.md:91"],
}


def classify(path):
    name = Path(path).name.lower()
    if path in SERVICE_LOGS:
        return "service_raw", 90, "research #11 §generation C / candidate archive"
    if path in CONSUMER_LOGS or path in EXACT_REFERENCES or any(h in name for h in AUDIT_HINTS):
        return "audit_migration", 730, "research #11 exact references / audit-migration candidate"
    if any(h in name for h in DEBUG_HINTS):
        return "debug", 30, "research #11 filename heuristic (inference)"
    return "telemetry", 30, "research #11 filename heuristic (inference)"


def inventory(args):
    paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=args.repo).decode().split("\0")
    logs = []
    for path in sorted(p for p in paths if p.endswith(".log")):
        level, days, basis = classify(path)
        logs.append({"path": path, "evidence_level": level, "retention_days": days,
                     "retention_extension": "open_item_until_closed_plus_12_months" if level == "audit_migration" else "open_item_until_closed",
                     "classification_basis": basis,
                     "reference_sources": EXACT_REFERENCES.get(path, []),
                     "program_consumers": ["scripts/tools/recount_pipeline.py"] if path in CONSUMER_LOGS else [],
                     "disposition": "pending_manual_confirmation"})
    if not logs:
        raise ValueError("no tracked logs found")
    manifest = {"schema_version": 1, "source_files": len(logs), "logs": logs,
                "retention_policy": {"audit_migration_months": 24, "service_raw_days": 90,
                                     "telemetry_days": 30, "debug_days": 30,
                                     "source": "spec #20; decision #16"},
                "references": ["research/log-retention.md", "https://github.com/yyang2007/ima-organize/issues/16"],
                "safety": "inventory only; untracking, rotation, archival and deletion require manual confirmation"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"INVENTORY files={len(logs)} bytes_of_policy=no_file_reads")
    return 0


def extract_runs(args):
    runs = {}
    missing = []
    for path, name in CONSUMER_LOGS.items():
        source = args.repo / path
        if not source.is_file():
            missing.append(path)
            continue
        raw = source.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        targets = re.search(r"targets=(\d+)", text)
        todo = re.search(r"todo=(\d+)", text)
        result = re.search(r'\{"todo": (\d+), "fixed": (\d+), "failed": (\d+)', text)
        if not (targets and todo):
            raise ValueError(f"unparseable run summary: {path}")
        runs[name] = {"source_path": path, "source_sha256": hashlib.sha256(raw).hexdigest(),
                      "targets": int(targets.group(1)), "todo": int(todo.group(1)),
                      "result": [int(value) for value in result.groups()] if result else None}
    if missing:
        for path in missing:
            print(f"MISSING {path}")
        print(f"EXTRACT failures={len(missing)}")
        return 1
    payload = {"schema_version": 1, "runs": runs,
               "provenance": "counts extracted from research #11 identified logs; no raw text retained"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"EXTRACT runs={len(runs)} raw_text=retained:0")
    return 0


def verify_consumers(args):
    consumer = args.repo / "scripts/tools/recount_pipeline.py"
    summary = args.repo / "docs/evidence/ticket25-runs.json"
    failures = 0
    if not consumer.is_file():
        print(f"MISSING_CONSUMER {consumer}")
        return 1
    source = consumer.read_text(encoding="utf-8")
    if any(path in source for path in CONSUMER_LOGS):
        print("LEGACY_LOG_READ scripts/tools/recount_pipeline.py")
        failures += 1
    if any(path in source for path in HARDCODED_PATHS):
        print("HARDCODED_PATH scripts/tools/recount_pipeline.py")
        failures += 1
    if not summary.is_file():
        print(f"MISSING_SUMMARY {summary}")
        return 1
    try:
        runs = json.loads(summary.read_text(encoding="utf-8"))["runs"]
        if set(runs) != set(CONSUMER_LOGS.values()):
            raise ValueError("run names do not match migrated consumers")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        print(f"INVALID_SUMMARY {error}")
        return 1
    result = subprocess.run([sys.executable, str(consumer), "--verify-sources",
                             "--runs-json", str(summary)],
                            cwd=args.repo, text=True, capture_output=True)
    if result.returncode:
        print("CONSUMER_EXECUTION_FAILED")
        print(result.stderr.strip())
        failures += 1
    print(f"CONSUMER_SOURCE_CHECK consumers=1 migrated_logs={len(CONSUMER_LOGS)} failures={failures}")
    return 1 if failures else 0


def plan(args):
    tracked = set(subprocess.check_output(["git", "ls-files", "-z"], cwd=args.repo).decode().split("\0"))
    candidates = sorted(SERVICE_LOGS | set(CONSUMER_LOGS))
    print(f"DRY-RUN candidates={len(candidates)} index_changed=0 local_files_changed=0")
    for path in candidates:
        print(("TRACKED " if path in tracked else "NOT_TRACKED ") + path)
    print("Execution requires per-path manual approval; this command never changes Git.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory")
    inv.add_argument("--repo", type=Path, default=Path("."))
    inv.add_argument("--output", type=Path, required=True)
    inv.set_defaults(func=inventory)
    ext = sub.add_parser("extract-runs")
    ext.add_argument("--repo", type=Path, default=Path("."))
    ext.add_argument("--output", type=Path, required=True)
    ext.set_defaults(func=extract_runs)
    ver = sub.add_parser("verify-consumers")
    ver.add_argument("--repo", type=Path, default=Path("."))
    ver.set_defaults(func=verify_consumers)
    pl = sub.add_parser("plan", help="dry-run only; never changes Git")
    pl.add_argument("--repo", type=Path, default=Path("."))
    pl.set_defaults(func=plan)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
