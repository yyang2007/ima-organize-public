#!/usr/bin/env python3
"""长驻进程代码指纹守卫：磁盘代码变化即触发重载，杜绝旧代码进程继续跑。

背景（2026-12-29 实证）：
- 04:36 启动的 plan_b_md_backfill.py（PID 4280）持续持有旧版 probe_verification；
  磁盘上已修 shelf 前置，但进程不重载，11:51 仍按旧逻辑探 content 并把 8h
  冷却推后到 19:51:10，等待器 UYKhNc 随之空等。

用法（库）：
  from longrun_code_guard import fingerprint, changed, should_reload
  base = fingerprint(watched_paths)
  ...每轮循环前...
  if should_reload(base, watched_paths):
      os.execv(sys.executable, [sys.executable, "-u", str(Path(__file__).resolve())])

CLI：
  python scripts/tools/longrun_code_guard.py diff --old <fp.json> --new <fp.json>
  0=一致，2=代码已变化需重载，1=输入错误
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path


def fingerprint(paths):
    """返回 {path: sha256}；缺失文件记为空串（不抛错，由调用方决定是否容忍）。"""
    out = {}
    for raw in paths:
        p = Path(raw)
        key = str(p.resolve()) if p.exists() else str(p)
        try:
            out[key] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
        except OSError:
            out[key] = ""
    return out


def changed(before, after):
    """返回哈希不同的文件列表；新增/删除键也算变化。"""
    keys = sorted(set(before or {}) | set(after or {}))
    return [k for k in keys if (before or {}).get(k) != (after or {}).get(k)]


def should_reload(before, paths_or_after):
    """磁盘代码相对启动快照是否变化。"""
    after = (paths_or_after if isinstance(paths_or_after, dict)
             else fingerprint(paths_or_after))
    return bool(changed(before, after))


def discover_watched(run_dir, extra=()):
    """自动发现运行目录内受监控的入口脚本，避免手写 watched 列表漏新脚本。

    覆盖 run_dir 顶层所有 .py（排除下划线开头的临时/探针脚本），再并入 extra
    中仓库外依赖（如 scripts/tools 下的守卫模块），按路径去重排序。
    """
    base = Path(run_dir)
    found = []
    if base.is_dir():
        found.extend(sorted(p.resolve() for p in base.glob("*.py")
                            if not p.name.startswith("_")))
    for raw in extra:
        p = Path(raw)
        found.append(p.resolve() if p.exists() else p)
    seen, out = set(), []
    for p in found:
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("diff")
    p.add_argument("--old", required=True)
    p.add_argument("--new", required=True)
    a = ap.parse_args(argv)
    try:
        old = json.loads(Path(a.old).read_text(encoding="utf-8"))
        new = json.loads(Path(a.new).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print("FINGERPRINT_INPUT_ERROR", exc, file=sys.stderr)
        return 1
    diff = changed(old, new)
    if diff:
        for path in diff:
            print("CODE_CHANGED\t%s" % path)
        return 2
    print("CODE_UNCHANGED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
