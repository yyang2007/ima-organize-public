#!/usr/bin/env python3
"""打印跨 Git Bash 与 Windows Python 一致的临时文件路径（基于 tempfile.gettempdir()）。

用法：
    python scripts/tools/tmp_path.py body.md   # 打印文件绝对路径（可含子目录）
    python scripts/tools/tmp_path.py --dir     # 打印临时目录

Git Bash 的 /tmp 与 Python 的 tempfile.gettempdir() 在 Windows 上指向同一目录；
不要把 POSIX 临时路径字面量（如 `/tmp/...`）交给 Windows Python（会落到当前盘根 D:\\tmp 或 C:\\tmp）。
"""
import argparse
import sys
import tempfile
from pathlib import Path, PureWindowsPath


def resolve(name):
    if not name:
        raise ValueError("name must be non-empty")
    path = Path(name)
    win_path = PureWindowsPath(name)
    if (path.is_absolute() or path.anchor or path.drive or win_path.drive
            or win_path.root or ".." in path.parts or ".." in win_path.parts):
        raise ValueError(f"name must be a relative path without '..': {name}")
    return Path(tempfile.gettempdir()) / path


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", nargs="?", help="临时文件名（可含子目录，相对临时目录）")
    ap.add_argument("--dir", action="store_true", help="打印临时目录而不是文件路径")
    args = ap.parse_args(argv)
    if args.dir:
        print(tempfile.gettempdir())
        return 0
    if not args.name:
        print("INPUT_ERROR\tmissing name (or use --dir)", file=sys.stderr)
        return 2
    try:
        print(str(resolve(args.name)))
    except ValueError as exc:
        print(f"INPUT_ERROR\t{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
