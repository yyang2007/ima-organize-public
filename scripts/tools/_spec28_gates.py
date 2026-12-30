#!/usr/bin/env python3
"""spec28 汇总器的共享 PASS/FAIL 收口 + RED 故障注入自检。

CODING_STANDARDS.md:5-16：把多个子检查合成一个结论的组件必须自带故障注入
自检，覆盖空集合 / 计数丢失 / SKIP 判绿 / 子进程 exit=0 但输出含 FAIL。

口径与 _check_common.py 一致；本模块 import 期无副作用。
"""
import re
import sys

PROBES = ("EMPTY_SET_FAIL_CLOSED", "WARN_FAITHFUL", "SKIP_NOT_GREEN",
          "CHILD_FAIL_ZERO_EXIT", "CLEAN_STUB_PASSES")

_FAIL_MARKER = re.compile(r"^\s*(?:\[FAIL\b|FAIL\t)", re.M)
_UNVERIFIED_MARKER = re.compile(r"\bUNVERIFIED=true\b|^\s*\[SKIP\b", re.M)


def _parse_counts(gate):
    """显式计数与输出标记取较大值：子进程输出里的 FAIL/WARN 不得被归零。"""
    fail = int(gate.get("fail_count") or 0)
    warn = int(gate.get("warn_count") or 0)
    output = gate.get("output") or ""
    for match in re.finditer(r"\bFAIL=(\d+)\b", output):
        fail = max(fail, int(match.group(1)))
    for match in re.finditer(r"\bWARN=(\d+)\b", output):
        warn = max(warn, int(match.group(1)))
    if _FAIL_MARKER.search(output) or _UNVERIFIED_MARKER.search(output):
        fail = max(fail, 1)
    return fail, warn


def summarize(gates):
    """把子检查列表合成结论。gate: {code, verdict, fail_count, warn_count, output}。

    verdict 取值：PASS / FAIL / SKIP / UNVERIFIED / 无法确认 / CHECK。
    SKIP、UNVERIFIED 一律判红；「无法确认」是诚实标注的限制，判 INCOMPLETE
    （既不判 PASS，也不伪造为硬 FAIL），保留 gate B 的原始标注。
    """
    if not gates:
        return {"verdict": "FAIL", "fail_count": 1, "warn_count": 0,
                "unverified": False, "incomplete": False,
                "reasons": ["EMPTY_SET_FAIL_CLOSED"]}

    fail_count = warn_count = 0
    unverified = incomplete = False
    reasons = []
    for gate in gates:
        code = gate.get("code", "?")
        verdict = str(gate.get("verdict") or "").strip().upper()
        fail, warn = _parse_counts(gate)
        fail_count += fail
        warn_count += warn
        if verdict in ("SKIP", "UNVERIFIED") or gate.get("unverified"):
            unverified = True
            fail_count = max(fail_count, 1)
            reasons.append("SKIP_NOT_GREEN:" + code)
        elif verdict == "FAIL" or fail > 0:
            reasons.append(("CHILD_FAIL_ZERO_EXIT:" if verdict == "PASS" and fail > 0
                            else "FAIL:") + code)
        elif verdict in ("无法确认", "CHECK", "INCOMPLETE"):
            incomplete = True
            reasons.append("INCOMPLETE:" + code)

    if unverified or any(r.startswith(("FAIL:", "CHILD_FAIL_ZERO_EXIT:")) for r in reasons):
        verdict = "FAIL"
    elif incomplete:
        verdict = "INCOMPLETE"
    else:
        verdict = "PASS"
    return {"verdict": verdict, "fail_count": fail_count, "warn_count": warn_count,
            "unverified": unverified, "incomplete": incomplete, "reasons": reasons}


def _results(extra=()):
    results = []
    clean = {"code": "CLEAN", "verdict": "PASS", "output": "CHECKED=1 FAIL=0 WARN=0"}
    result = summarize([clean])
    results.append(("CLEAN_STUB_PASSES",
                    result["verdict"] == "PASS" and result["fail_count"] == 0,
                    f"verdict={result['verdict']} FAIL={result['fail_count']}"))

    result = summarize([])
    results.append(("EMPTY_SET_FAIL_CLOSED",
                    result["verdict"] == "FAIL" and "EMPTY_SET_FAIL_CLOSED" in result["reasons"],
                    f"verdict={result['verdict']}"))

    result = summarize([{"code": "WARN", "verdict": "PASS",
                         "output": "CHECKED=1 FAIL=0 WARN=596"}])
    results.append(("WARN_FAITHFUL",
                    result["warn_count"] == 596 and result["verdict"] == "PASS",
                    f"summary WARN={result['warn_count']} (child WARN=596)"))

    result = summarize([{"code": "SKIP", "verdict": "SKIP",
                         "output": "UNVERIFIED=true"}])
    results.append(("SKIP_NOT_GREEN",
                    result["verdict"] == "FAIL" and result["fail_count"] >= 1,
                    f"verdict={result['verdict']} FAIL={result['fail_count']}"))

    result = summarize([{"code": "CHILD", "verdict": "PASS", "exit_code": 0,
                         "output": "[FAIL] INJECTED_CHILD_FAIL"}])
    results.append(("CHILD_FAIL_ZERO_EXIT",
                    result["verdict"] == "FAIL" and result["fail_count"] >= 1,
                    f"verdict={result['verdict']} FAIL={result['fail_count']}"))

    results.extend(extra)
    return results


def emit(results):
    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] SELFTEST {name}: {detail}")
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nSELFTEST {'PASS' if passed == len(results) else 'FAIL'} "
          f"({passed}/{len(results)})")
    return 0 if passed == len(results) else 1


def self_test(extra=()):
    return emit(_results(extra))
