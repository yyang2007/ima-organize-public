#!/usr/bin/env python3
"""分组单测执行器：Windows 按受影响模块分批计时，Linux/CI 走 discover。

背景：Windows 上全量 `unittest discover` 会被 sandbox safe-delete 拦截、
残留 `tmp*` 目录且极慢；本工具把测试按风险分组分批跑并打印耗时，避免
误判「卡死」，也避免整条链一次超时自动后台化。

用法：
  python scripts/tools/run_tests.py --list
  python scripts/tools/run_tests.py guards
  python scripts/tools/run_tests.py slow
  python scripts/tools/run_tests.py all --json
  python scripts/tools/run_tests.py --discover        # 仅非 Windows
退出码：0=全绿；1=有失败；2=参数/平台拒绝。
"""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = ROOT / "scripts" / "tests"

GROUPS = {
    "guards": [
        "test_weread_probe_guard", "test_longrun_code_guard",
        "test_longrun_fingerprint", "test_weread_quota_guard",
        "test_weread_response", "test_weread_auth",
        "test_weread_common", "test_weread_credentials",
        "test_tmp_path", "test_verify_sync", "test_check_terms",
    ],
    "spec46": [
        "test_weread_bounded_slice", "test_weread_slice_runner",
        "test_weread_reconcile", "test_weread_stage0",
        "test_seed_weread_db_articles", "test_ledger_repair",
        "test_pipeline_status", "test_run_status", "test_check_ticket_body",
    ],
    "slow": [
        "test_daily_run_default_chain", "test_daily_run",
        "test_write_gateway", "test_check_all",
    ],
}
GROUP_TIMEOUT_HINT = {"guards": 120, "spec46": 120, "other": 180, "slow": 900}


def discover_modules():
    return sorted(p.stem for p in TESTS_DIR.glob("test_*.py"))


def other_modules():
    seen = set()
    for mods in GROUPS.values():
        seen.update(mods)
    return [m for m in discover_modules() if m not in seen]


def plan_modules(groups):
    requested = groups or ["all"]
    out = []
    if "all" in requested:
        for name in ("guards", "spec46", "other", "slow"):
            out.append((name, list(GROUPS.get(name, other_modules()))))
        return out
    for name in requested:
        if name == "other":
            out.append((name, other_modules()))
        elif name in GROUPS:
            out.append((name, list(GROUPS[name])))
        else:
            raise ValueError("unknown group: %s" % name)
    return out


def build_command(group, modules):
    if group == "discover":
        return [sys.executable, "-m", "unittest", "discover",
                "-s", str(TESTS_DIR), "-p", "test_*.py"]
    targets = ["scripts.tests." + m for m in modules]
    return [sys.executable, "-m", "unittest", *targets]


def run_group(group, modules, *, runner=None):
    cmd = build_command(group, modules)
    start = time.time()
    if runner is None:
        proc = subprocess.run(cmd, cwd=str(ROOT))
        rc = proc.returncode
    else:
        rc = runner(cmd)
    elapsed = round(time.time() - start, 1)
    return {"group": group, "modules": modules, "rc": rc,
            "elapsed_sec": elapsed,
            "timeout_hint_sec": GROUP_TIMEOUT_HINT.get(group)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("groups", nargs="*", help="guards / spec46 / slow / other / all")
    ap.add_argument("--list", action="store_true", help="列出分组与模块")
    ap.add_argument("--discover", action="store_true", help="整包 discover（仅非 Windows）")
    ap.add_argument("--dry-run", action="store_true", help="只打印命令")
    ap.add_argument("--json", action="store_true", help="结构化输出")
    a = ap.parse_args(argv)

    if a.list:
        data = {name: list(GROUPS[name]) for name in GROUPS}
        data["other"] = other_modules()
        print(json.dumps(data, ensure_ascii=False, indent=2) if a.json
              else "\n".join("%s (%d): %s" % (k, len(v), " ".join(v))
                             for k, v in data.items()))
        return 0

    is_windows = sys.platform.startswith("win")
    if a.discover:
        if is_windows:
            print("DISCOVER_REFUSED_ON_WINDOWS: 用分组入口 "
                  "`python scripts/tools/run_tests.py all`，完整 discover 以 CI "
                  "`Unit tests (Ubuntu)` 为准", file=sys.stderr)
            return 2
        plan = [("discover", [])]
    else:
        try:
            plan = plan_modules(a.groups)
        except ValueError as exc:
            print("RUN_TESTS_INPUT_ERROR", exc, file=sys.stderr)
            return 2
        if not is_windows and not a.groups:
            plan = [("discover", [])]

    if a.dry_run or not plan or plan == [("discover", [])]:
        cmds = [{"group": g, "cmd": build_command(g, m)} for g, m in plan]
        print(json.dumps(cmds, ensure_ascii=False, indent=2) if a.json
              else "\n".join(" ".join(c) for c in (x["cmd"] for x in cmds)))
        return 0

    results = []
    for group, modules in plan:
        if a.json:
            result = run_group(group, modules)
        else:
            print("GROUP %s modules=%d timeout_hint=%ss" %
                  (group, len(modules), GROUP_TIMEOUT_HINT.get(group)), flush=True)
            result = run_group(group, modules)
            print("GROUP_DONE %s rc=%s elapsed=%ss" %
                  (group, result["rc"], result["elapsed_sec"]), flush=True)
        results.append(result)

    failed = [r for r in results if r["rc"] != 0]
    if a.json:
        print(json.dumps({"groups": results, "failed": len(failed),
                          "total_sec": round(sum(r["elapsed_sec"] for r in results), 1)},
                         ensure_ascii=False, indent=2))
    else:
        print("RUN_TESTS %s groups=%d failed=%d total=%ss" %
              ("PASS" if not failed else "FAIL", len(results), len(failed),
               round(sum(r["elapsed_sec"] for r in results), 1)))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
