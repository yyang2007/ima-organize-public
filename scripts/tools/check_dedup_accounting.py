#!/usr/bin/env python3
"""Assert spec28 #31 dedup accounting invariants; read-only, no IMA access."""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_gates import self_test as gate_self_test, summarize  # noqa: E402

REQUIRED = {"identified", "ok", "fail", "unaccounted"}
INVARIANTS = ("identified_equals_ok_plus_fail_plus_unaccounted", "unaccounted_is_zero",
              "every_media_id_has_one_disposition", "no_title_only_auto_delete",
              "no_triple_override")


def check(report):
    # 子进程 exit=0 但输出仍带 FAIL 标记时不得判绿（Standards 故障类四）。
    output = report.get("output") or ""
    if report.get("declared_exit") == 0 and (
        re.search(r"\[FAIL\b|^\s*FAIL\t", output, re.M)
        or re.search(r"\bFAIL=[1-9]\d*\b", output)
    ):
        return "CHILD_FAIL_ZERO_EXIT"
    counts = report.get("counts") or {}
    if not REQUIRED <= set(counts):
        return "ACCOUNTING_SCHEMA_INVALID"
    if not all(isinstance(counts[k], int) for k in REQUIRED):
        return "ACCOUNTING_COUNT_NOT_INT"
    if counts["identified"] != counts["ok"] + counts["fail"] + counts["unaccounted"]:
        return "IDENTIFIED_NOT_EQUAL_SUM"
    if counts["unaccounted"] != 0:
        return "UNACCOUNTED_NOT_ZERO"
    invariants = report.get("invariants") or {}
    for key in INVARIANTS:
        if invariants.get(key) is not True:
            return "INVARIANT_FALSE:" + key
    if report.get("read_only") is not True or report.get("delete_executed") is not False:
        return "DELETE_OR_WRITE_FLAG_INVALID"
    return ""


def self_test():
    """自检：共享四类故障探针 + 本 checker 的领域故障注入。"""
    counts = {"identified": 2, "ok": 2, "fail": 0, "unaccounted": 0}
    invariants = {key: True for key in INVARIANTS}
    clean = {"counts": counts, "invariants": invariants,
             "read_only": True, "delete_executed": False}

    def probe(name, report, expected):
        error = check(report)
        return (name, error == expected, f"error={error!r} expected={expected!r}")

    extra = [
        probe("DEDUP_EMPTY_SET_FAIL_CLOSED", {}, "ACCOUNTING_SCHEMA_INVALID"),
        probe("DEDUP_WARN_FAITHFUL",
              dict(clean, counts={"identified": 10, "ok": 3, "fail": 2, "unaccounted": 0}),
              "IDENTIFIED_NOT_EQUAL_SUM"),
        probe("DEDUP_SKIP_NOT_GREEN",
              dict(clean, invariants=dict(invariants, unaccounted_is_zero="SKIP")),
              "INVARIANT_FALSE:unaccounted_is_zero"),
        probe("DEDUP_CHILD_FAIL_ZERO_EXIT",
              dict(clean, declared_exit=0, output="[FAIL] INJECTED_CHILD_FAIL"),
              "CHILD_FAIL_ZERO_EXIT"),
        probe("DEDUP_CLEAN_STUB_PASSES", clean, ""),
    ]
    return gate_self_test(extra)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report")
    parser.add_argument("--self-test", action="store_true",
                        help="内置故障注入自检（正常绿、四类故障红）")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.report:
        parser.error("--report is required unless --self-test is given")
    try:
        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
        error = check(report)
        gate = {"code": "DEDUP_ACCOUNTING", "verdict": "FAIL" if error else "PASS",
                "fail_count": 1 if error else 0}
        if summarize([gate])["verdict"] == "FAIL":
            print(f"DEDUP_ACCOUNTING: FAIL {error}", file=sys.stderr)
            return 2
        counts = report["counts"]
        print(f"DEDUP_ACCOUNTING: PASS identified={counts['identified']} ok={counts['ok']} "
              f"fail={counts['fail']} unaccounted=0")
        return 0
    except (OSError, json.JSONDecodeError) as exc:
        print(f"DEDUP_ACCOUNTING: FAIL {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
