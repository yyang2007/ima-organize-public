#!/usr/bin/env python3
"""硬编码 kb_id 扫描（AST，只读）。

用途：阶段 A 门禁。区分「历史欠账」与「新增违规」：
- 默认模式：只对新出现的硬编码 exit 1（基线内视为已登记欠账，不阻塞）
- --strict：任何硬编码都 exit 1（用于整改验收）
- --update-baseline：重新登记当前全部命中为基线（需人工确认后执行）

用法：
  python check_hardcoded_kb.py
  python check_hardcoded_kb.py --strict
  python check_hardcoded_kb.py --update-baseline
"""
import argparse
import ast
import json
import re
import sys
from pathlib import Path

KB_RE = re.compile(r"^ima_kb_[A-Za-z0-9]{6,}$")
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ROOT = REPO_ROOT / "scripts"
BASELINE = REPO_ROOT / "scripts/tools/kb_baseline.json"
SKIP = (".bak", "check_hardcoded_kb")


def scan(path: Path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if KB_RE.match(node.value.strip()):
                hits.append((node.lineno, node.value.strip()))
    return hits


def collect(root: Path):
    cur = {}
    for p in sorted(root.rglob("*.py")):
        if any(x in p.name for x in SKIP):
            continue
        hits = scan(p)
        if hits:
            cur[p.name] = sorted({v for _, v in hits})
    return cur


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--baseline", default=str(BASELINE))
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--update-baseline", action="store_true")
    a = ap.parse_args()
    root = Path(a.root)
    baseline = Path(a.baseline)

    cur = collect(root)
    total = sum(len(v) for v in cur.values())

    if a.update_baseline:
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text(json.dumps(cur, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"baseline written: {baseline} files={len(cur)} ids={total}")
        sys.exit(0)

    if not baseline.exists():
        print(f"KB_BASELINE_ERROR: missing: {baseline}", file=sys.stderr)
        sys.exit(2)
    try:
        base = json.loads(baseline.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"KB_BASELINE_ERROR: unreadable: {baseline}: {exc}", file=sys.stderr)
        sys.exit(2)
    if not isinstance(base, dict) or not base:
        print(f"KB_BASELINE_ERROR: EMPTY: {baseline}", file=sys.stderr)
        sys.exit(2)

    new = {f: sorted(set(ids) - set(base.get(f, []))) for f, ids in cur.items()}
    new = {f: ids for f, ids in new.items() if ids}
    new_count = sum(len(v) for v in new.values())

    if a.strict:
        for f, ids in cur.items():
            for i in ids:
                print(f"STRICT {f}: {i}")
        print(f"\nHARDCODED_KB_FILES={len(cur)} HARDCODED_KB_HITS={total} NEW={new_count}")
        sys.exit(1 if total else 0)

    for f, ids in new.items():
        for i in ids:
            print(f"NEW {f}: {i}")
    print(f"\nHARDCODED_KB_FILES={len(cur)} HARDCODED_KB_HITS={total} "
          f"BASELINE={sum(len(v) for v in base.values())} NEW={new_count}")
    sys.exit(1 if new_count else 0)


if __name__ == "__main__":
    main()
