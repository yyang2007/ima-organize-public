#!/usr/bin/env python3
"""check_all.py / check_chain.py 共用的小型工具。

只做必要抽取：路径解析、结果结构、稳定输出、子进程执行与计数解析。
不改变两个入口的业务检查内容。
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def resolve(base, value):
    p = Path(value).expanduser()
    return p.resolve() if p.is_absolute() else (base / p).resolve()


def child_env():
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("IMA_"):
            env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def make_result(level, code, ok, detail, output="", fail_count=None, warn_count=None):
    if fail_count is None:
        fail_count = 0 if ok else 1
    if warn_count is None:
        warn_count = 1 if level == "WARN" else 0
    return {"level": level, "code": code, "ok": ok, "detail": detail,
            "output": output, "fail_count": fail_count, "warn_count": warn_count}


def parse_counts(output):
    """读取子进程真实 FAIL/WARN 计数；无汇总行时按带标记的行计数。

    只累加未缩进的步骤/汇总行，避免把嵌套输出里的同一计数重复累加。
    """
    explicit_fail = explicit_warn = None
    line_fail = line_warn = 0
    for line in (output or "").splitlines():
        indented = bool(line[:1].isspace())
        if not indented:
            match = re.search(r"\bFAIL=(\d+)\b", line)
            if match:
                explicit_fail = (explicit_fail or 0) + int(match.group(1))
            match = re.search(r"\bWARN=(\d+)\b", line)
            if match:
                explicit_warn = (explicit_warn or 0) + int(match.group(1))
        if re.match(r"^\s*(?:\[FAIL\]|FAIL\t)", line):
            line_fail += 1
        if re.match(r"^\s*(?:\[WARN\]|WARN\t)", line):
            line_warn += 1
    return (max(explicit_fail or 0, line_fail),
            max(explicit_warn or 0, line_warn))


def emit(results, as_json=False, summary=False):
    if as_json:
        print(json.dumps({"ok": all(r["ok"] for r in results),
                          "results": results}, ensure_ascii=False, indent=2))
        return
    for item in results:
        flag = "PASS" if item["ok"] else item["level"]
        print(f"[{flag}] {item['code']}: {item['detail']}")
        if item.get("output"):
            for line in item["output"].rstrip().splitlines():
                print(f"    {line}")
    if summary:
        fails = sum(r.get("fail_count", 0 if not r["ok"] else 0) for r in results)
        warns = sum(r.get("warn_count", 0) for r in results)
        print(f"\nFAIL={fails} WARN={warns}")


def detect_unverified(output):
    """核心项处于 SKIP/UNVERIFIED 时返回 True。

    合法的 [WARN] ... SKIPPED 是带原因的历史欠账，不计入；只拦截顶层
    [SKIP] 标记与 UNVERIFIED=true 信号，避免把待验证项判为通过。
    """
    for line in (output or "").splitlines():
        if re.search(r"\bUNVERIFIED=true\b", line):
            return True
        if re.match(r"^\[SKIP\b", line):
            return True
    return False


def run_step(name, command, root, env=None):
    proc = subprocess.run(command, cwd=str(root), env=env or child_env(),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace")
    display_command = " ".join("python" if part == sys.executable else str(part)
                               for part in command)
    fail_count, warn_count = parse_counts(proc.stdout)
    unverified = detect_unverified(proc.stdout)
    if unverified and fail_count == 0:
        fail_count = 1
    ok = proc.returncode == 0 and fail_count == 0 and not unverified
    result = make_result(
        "PASS" if ok else "FAIL", name, ok,
        f"exit={proc.returncode} FAIL={fail_count} WARN={warn_count} "
        f"UNVERIFIED={int(unverified)}: {display_command}",
        proc.stdout, fail_count=fail_count, warn_count=warn_count)
    return result, proc.returncode
