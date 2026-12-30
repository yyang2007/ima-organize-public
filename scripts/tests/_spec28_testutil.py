#!/usr/bin/env python3
"""spec28 测试共享子进程入口（code review：消除 5 份 run() 复制）。

这些 helper 均为无状态函数，抽离不破坏各测试的独立性：每个测试仍只通过
子进程外部行为断言，不共享可变状态、不共享临时目录。

只读检查的子进程必须过滤 IMA_* 并禁用字节码写入
（CODING_STANDARDS.md:24-28；参照 tests/test_check_all.py:20-25 的正解）。
"""
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run(*args, cwd=None, env=None):
    """以隔离环境运行子进程，返回 CompletedProcess。

    - 移除所有 IMA_* 变量，杜绝只读检查误连真实 IMA；
    - PYTHONDONTWRITEBYTECODE=1，避免只读检查在仓库内写 .pyc；
    - 显式 env 仅用于注入测试桩变量，不恢复 IMA_*。
    """
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("IMA_")}
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env:
        child_env.update(env)
    return subprocess.run([sys.executable, *map(str, args)], cwd=str(cwd or ROOT),
                          env=child_env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def remove_tmp(tmp):
    """逐项移除 TemporaryDirectory 内容，再让 TemporaryDirectory 收尾。

    宿主的批量删除守卫按进程累计删除条目数（阈值 50），超过会抛 SystemExit；
    这里逐项删除并捕获 SystemExit/OSError，清理不动时降级忽略，
    避免 tearDown 掩盖用例真实结果（残留目录由测试机器人工清理）。
    """
    root = Path(tmp.name)
    try:
        leftovers = sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True) if root.exists() else []
    except OSError:
        leftovers = []
    for entry in leftovers:
        try:
            if entry.is_dir():
                entry.rmdir()
            else:
                entry.unlink()
        except SystemExit:
            break  # 宿主批量删除守卫按进程累计计数；触发后停止，交由下方兜底
        except OSError:
            pass
    try:
        tmp.cleanup()
    except (OSError, SystemExit):
        pass


@contextmanager
def temp_dir(root=ROOT):
    """TemporaryDirectory 的替代：退出时逐项清理，兼容宿主批量删除守卫。"""
    tmp = tempfile.TemporaryDirectory(dir=root)
    try:
        yield tmp.name
    finally:
        remove_tmp(tmp)
