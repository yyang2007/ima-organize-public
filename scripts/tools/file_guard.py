#!/usr/bin/env python3
"""仓库文件守卫（只读）。

拦截"新进入版本控制"的越界文件：
  - 超过 50 MiB（52,428,800 字节）的文件（SIZE_LIMIT）
  - 字节码缓存目录/文件（BYTECODE_CACHE）
  - 依赖目录（DEPENDENCY_DIR）
  - 已知历史大文件（KNOWN_LARGE，replay 时证明召回）
  - 一次性脚本落在 scripts/tools 顶层（SCRATCH_LOCATION，应放
    _automation_runs/<日期>/ 或 scripts/tools/_scratch/）

设计遵循 ADR-0004：守卫只判"从今天起不许再出现"的回归；
已在 HEAD 中跟踪的历史文件属欠账（baseline），只报 WARN，不新增 FAIL。

本脚本只读：只 stat / 读取 manifest / 调 git ls-files，不写业务状态、
不调用 IMA API、不外网。

用法：
  python file_guard.py --check-files <path> [<path> ...]
  python file_guard.py --check-manifest <manifest.json>
  python file_guard.py --check-head            # 扫描当前 HEAD 跟踪文件（零误报验证）
  python file_guard.py --check-staged --repo <dir>  # 拦截暂存新增文件
退出码：0 = 无新增 FAIL；1 = 存在新增 FAIL；2 = 用法/输入错误。

阈值与 denylist 唯一来源：config/file_guard.json（ADR-0005 度量可信）。
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_SIZE_LIMIT = 50 * 1024 * 1024  # 52,428,800 字节，严格大于才拒绝
ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "file_guard.json"

BYTECODE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
BYTECODE_SUFFIXES = (".pyc", ".pyo", ".pyd")
DEPENDENCY_DIRS = {"node_modules", ".venv", "venv", "site-packages",
                   "bower_components", ".pnpm-store"}
TOOLS_DIR_PARTS = ("scripts", "tools")


def load_config():
    """读取阈值与已知大文件 denylist（只读）。

    fail-closed：配置缺失/损坏时抛错 → 退出码 2，绝不静默回退到空 denylist
    （否则 replay 会因"零命中"假绿，违反 ADR-0005 度量可信）。
    """
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    limit = cfg.get("size_limit_bytes", DEFAULT_SIZE_LIMIT)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        raise ValueError(f"非法 size_limit_bytes：{limit!r}")
    known = cfg.get("known_large_files")
    if not isinstance(known, list):
        raise ValueError("config 缺少 known_large_files 数组")
    prefixes = cfg.get("scratch_script_prefixes")
    if not isinstance(prefixes, list) or not prefixes or \
            any(not isinstance(p, str) or not p for p in prefixes):
        raise ValueError("config 缺少非空的 scratch_script_prefixes 字符串数组")
    return (limit,
            {str(p).replace("\\", "/").lower() for p in known},
            tuple(str(p).lower() for p in prefixes))


try:
    SIZE_LIMIT, KNOWN_LARGE, SCRATCH_PREFIXES = load_config()
except (OSError, ValueError, json.JSONDecodeError) as _cfg_err:
    print(f"GUARD_INPUT_ERROR: 配置文件不可用：{_cfg_err}", file=sys.stderr)
    sys.exit(2)


def _parts(path):
    """规范化路径为小写组件列表（兼容 Windows 反斜杠）。"""
    return [p.lower() for p in str(path).replace("\\", "/").split("/") if p]


def classify(path, size):
    """返回该文件的违规列表 [(category, reason), ...]。"""
    out = []
    parts = _parts(path)
    if size > SIZE_LIMIT:
        out.append(("SIZE_LIMIT",
                    f"文件大小 {size} 字节超过 50 MiB 上限 {SIZE_LIMIT} 字节"))
    if any(p in BYTECODE_DIRS for p in parts) or str(path).lower().endswith(BYTECODE_SUFFIXES):
        out.append(("BYTECODE_CACHE", "字节码缓存目录或 .pyc/.pyo/.pyd 文件"))
    if any(p in DEPENDENCY_DIRS for p in parts):
        out.append(("DEPENDENCY_DIR", "依赖目录（node_modules/.venv/venv/site-packages 等）"))
    norm = str(path).replace("\\", "/").lower()
    if norm in KNOWN_LARGE:
        out.append(("KNOWN_LARGE", "已知历史大文件（denylist 命中，大小低于 50 MiB 但禁止新增）"))
    if (len(parts) == 3 and tuple(parts[:2]) == TOOLS_DIR_PARTS
            and parts[2].endswith(".py")
            and any(parts[2].startswith(p) for p in SCRATCH_PREFIXES)):
        out.append(("SCRATCH_LOCATION",
                    "一次性脚本不得新增在 scripts/tools 顶层；"
                    "应放 _automation_runs/<日期>/ 或 scripts/tools/_scratch/"))
    return out


def iter_file_records_from_paths(paths, tracked=None):
    """把文件或目录参数展开成 (name, relpath, size, baseline) 记录。"""
    for raw in paths:
        p = Path(raw)
        entries = [p] if p.is_file() else (
            (Path(root) / name
             for root, _dirs, files in os.walk(str(p)) for name in files)
            if p.is_dir() else None)
        if entries is None:
            raise ValueError(f"路径不存在：{raw}")
        for fp in entries:
            rel = _rel(fp)
            baseline = tracked is not None and rel in tracked
            yield (fp.name, rel, fp.stat().st_size, baseline)


def load_manifest(path):
    """manifest.json: {"files": [{"path":..., "size":<int>, "baseline":<bool>?}, ...]}"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    files = data.get("files")
    if not isinstance(files, list):
        raise ValueError("manifest 缺少 files 数组")
    out = []
    for item in files:
        name = str(item["path"])
        size = item["size"]
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError(f"非法 size：{item}")
        out.append((Path(name).name, name, size, bool(item.get("baseline", False))))
    return out


def _rel(fp):
    """相对 ROOT 的 posix 路径；不在 ROOT 下则返回绝对路径。"""
    try:
        return Path(fp).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return Path(fp).resolve().as_posix()


def tracked_paths(repo=ROOT):
    """当前 HEAD 跟踪的文件集合（relpath，posix）——只读 git ls-files。

    fail-closed：命令失败时抛错 → main 退出 2；绝不返回空集合造成 CHECKED=0 假绿。
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"], cwd=str(repo),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise ValueError(f"git ls-files 无法执行：{exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"git ls-files 失败（exit={proc.returncode}）：{detail or '无错误输出'}")
    return {s.decode("utf-8", "replace") for s in proc.stdout.split(b"\0") if s}


def staged_new_records(repo):
    """暂存区新增文件（A）——进入仓库前的拦截对象，baseline=False。

    只读 git diff --cached --diff-filter=A；被跟踪已久的旧文件不在其中。
    """
    try:
        out = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=A", "-z"],
            cwd=str(repo), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"git diff --cached 失败：{exc}")
    records = []
    for raw in out.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", "replace")
        fp = Path(repo) / rel
        if fp.is_file():
            records.append((fp.name, rel, fp.stat().st_size, False))
    return records


def check(records):
    """返回 (violations, warns, checked)。violation/warn = (path, category, reason)。"""
    violations, warns, checked = [], [], 0
    for name, relpath, size, baseline in records:
        checked += 1
        for category, reason in classify(relpath, size):
            if baseline:
                warns.append((name, f"[{category}] 历史欠账（HEAD 已跟踪，非新增）：{reason}"))
            else:
                violations.append((name, category, reason))
    return violations, warns, checked


def report(violations, warns, checked):
    """稳定输出：FAIL/WARN 每行含文件名/类别/拒绝原因；末尾汇总。"""
    for name, category, reason in violations:
        print(f"FAIL\t{name}\t{category}\t{reason}")
    for name, text in warns:
        print(f"WARN\t{name}\t{text}")
    print(f"CHECKED={checked} FAIL={len(violations)} WARN={len(warns)} "
          f"VIOLATIONS={len(violations)}")
    return 1 if violations else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="仓库文件守卫（只读）")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--check-files", nargs="+", metavar="PATH",
                     help="检查给定文件或目录（读取真实字节数）")
    src.add_argument("--check-manifest", metavar="JSON",
                     help="检查声明字节数的 manifest（边界/replay 测试用）")
    src.add_argument("--check-head", action="store_true",
                     help="扫描当前 HEAD 跟踪文件，基线欠账只报 WARN（零误报验证）")
    src.add_argument("--check-staged", action="store_true",
                     help="检查暂存区新增文件（进入仓库前拦截，baseline=False）")
    ap.add_argument("--repo", metavar="DIR", default=str(ROOT),
                    help="目标仓库根（默认守卫所在仓库；--check-staged/head 用）")
    args = ap.parse_args(argv)

    try:
        repo = Path(args.repo)
        if args.check_files:
            records = iter_file_records_from_paths(args.check_files,
                                                   tracked=tracked_paths(repo))
        elif args.check_manifest:
            records = load_manifest(args.check_manifest)
        elif args.check_staged:
            records = staged_new_records(repo)
        else:
            tracked = tracked_paths(repo)
            records = ((Path(p).name, p, (repo / p).stat().st_size, True)
                       for p in sorted(tracked) if (repo / p).is_file())
        violations, warns, checked = check(records)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"GUARD_INPUT_ERROR: {exc}", file=sys.stderr)
        return 2

    return report(violations, warns, checked)


if __name__ == "__main__":
    sys.exit(main())
