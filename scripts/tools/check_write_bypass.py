#!/usr/bin/env python3
"""只读扫描器：列出绕过统一写入网关的账外写入点（spec #34 / issue #38）。

检查三类模式（V1 范围）：
- import_urls：直接调用 IMA import_urls 的字符串常量/调用；
- state.imported：直接改写 state.imported 的赋值/变异；
- move_knowledge：直接调用 IMA move_knowledge（V1 仅登记，V3 收口、V4 定稿）。

规则：
- 只读：不写业务状态、不调 IMA API、不联网、不写字节码。
- 网关自身 scripts/tools/write_gateway.py 豁免；scripts/tests 与 __pycache__ 不扫。
- 文档字符串（Python docstring）与 JS 注释行中的说明文字不算调用。
- 其余命中必须列入 config/write_bypass_allowlist.json（带 reason；未收口项带 todo），
  未列入者以 VIOLATION 输出并 exit 1。

用法：
  python scripts/tools/check_write_bypass.py
  python scripts/tools/check_write_bypass.py --root <repo> --allowlist <json>
  python scripts/tools/check_write_bypass.py --self-test   # RED/GREEN 故障注入
"""
import argparse
import ast
import fnmatch
import json
import re
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ALLOWLIST = REPO_ROOT / "config" / "write_bypass_allowlist.json"
GATEWAY_REL = "scripts/tools/write_gateway.py"
SELF_NAME = "check_write_bypass.py"
PATTERNS = ("import_urls", "state.imported", "move_knowledge")
IMPORTED_NAMES = {"imported", "IMPORTED"}
MUTATORS = {"update", "pop", "setdefault", "clear"}
IMPORT_URLS_RE = re.compile(r"(?<![A-Za-z0-9_])import_urls(?![A-Za-z0-9_])")
MOVE_RE = re.compile(r"(?<![A-Za-z0-9_])move_knowledge(?![A-Za-z0-9_])")
JS_IMPORTED_RE = re.compile(r"\b[A-Za-z_$][\w$]*\.imported\s*\[[^\]]*\]\s*(?:\+?=|\?\?=)")
JS_COMMENT_PREFIX = ("//", "*", "/*", "*/")


def load_allowlist(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"ALLOWLIST_MISSING: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"ALLOWLIST_UNREADABLE: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("allow"), list):
        raise ValueError(f"ALLOWLIST_INVALID: {path}")
    entries = []
    for item in data["allow"]:
        if not isinstance(item, dict) or not item.get("path") or not item.get("patterns"):
            raise ValueError(f"ALLOWLIST_ENTRY_INVALID: {item!r}")
        entries.append({
            "path": str(item["path"]).replace("\\", "/"),
            "patterns": [str(p) for p in item["patterns"]],
            "reason": str(item.get("reason") or ""),
            "todo": str(item.get("todo") or ""),
        })
    return entries


def _allow_match(entries, rel, pattern):
    for entry in entries:
        if fnmatch.fnmatch(rel, entry["path"]) or rel == entry["path"]:
            if pattern in entry["patterns"] or "*" in entry["patterns"]:
                return entry
    return None


def _docstring_nodes(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def _imported_expr(node):
    """True if expression refers to imported / state['imported'] / state.imported."""
    if isinstance(node, ast.Subscript):
        sl = node.slice
        if isinstance(sl, ast.Constant) and sl.value == "imported":
            return True
        if isinstance(node.value, ast.Name) and node.value.id in IMPORTED_NAMES:
            return True
        if isinstance(node.value, ast.Attribute) and node.value.attr == "imported":
            return True
        return _imported_expr(node.value)
    return False


def _imported_target(node):
    if _imported_expr(node):
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Name) and node.value.id in IMPORTED_NAMES:
                return True
            return True
        return False
    if isinstance(node, (ast.Tuple, ast.List)):
        return any(_imported_target(e) for e in node.elts)
    if isinstance(node, ast.Starred):
        return _imported_target(node.value)
    return False


def scan_python(path):
    hits = []
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, UnicodeDecodeError):
        return hits
    docs = _docstring_nodes(tree)
    seen = set()

    def add(pattern, lineno, snippet):
        key = (pattern, lineno)
        if key in seen:
            return
        seen.add(key)
        hits.append({"pattern": pattern, "line": lineno, "snippet": snippet[:120]})

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docs:
                continue
            for pattern, regex in (("import_urls", IMPORT_URLS_RE), ("move_knowledge", MOVE_RE)):
                if regex.search(node.value):
                    add(pattern, getattr(node, "lineno", 0), node.value.replace("\n", " ")[:80])
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if _imported_target(target):
                    add("state.imported", getattr(target, "lineno", 0), "assignment to imported")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in MUTATORS and _imported_expr(node.func.value):
            add("state.imported", getattr(node, "lineno", 0),
                f"imported.{node.func.attr}()")
    return hits


def scan_js(path):
    hits = []
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(JS_COMMENT_PREFIX):
            continue
        if IMPORT_URLS_RE.search(line):
            hits.append({"pattern": "import_urls", "line": lineno, "snippet": stripped[:120]})
        if MOVE_RE.search(line):
            hits.append({"pattern": "move_knowledge", "line": lineno, "snippet": stripped[:120]})
        if JS_IMPORTED_RE.search(line):
            hits.append({"pattern": "state.imported", "line": lineno, "snippet": stripped[:120]})
    return hits


def _skip_dir(parts):
    return any(p in ("tests", "__pycache__", "node_modules", ".git") for p in parts)


def iter_targets(root):
    scripts = Path(root) / "scripts"
    if not scripts.is_dir():
        return []
    out = []
    for pattern in ("**/*.py", "**/*.js"):
        for path in sorted(scripts.glob(pattern)):
            if not path.is_file():
                continue
            rel = path.relative_to(Path(root)).as_posix()
            parts = path.relative_to(scripts).parts
            if _skip_dir(parts[:-1]):
                continue
            if any(x in path.name for x in (".bak",)):
                continue
            if path.name == SELF_NAME or rel == GATEWAY_REL:
                continue
            out.append((rel, path))
    return out


def scan(root, allowlist_entries):
    violations, allowed = [], []
    files = iter_targets(root)
    for rel, path in files:
        hits = scan_python(path) if path.suffix == ".py" else scan_js(path)
        for hit in hits:
            entry = _allow_match(allowlist_entries, rel, hit["pattern"])
            record = {"path": rel, "pattern": hit["pattern"], "line": hit["line"],
                      "snippet": hit["snippet"]}
            if entry:
                record.update({"reason": entry["reason"], "todo": entry["todo"]})
                allowed.append(record)
            else:
                violations.append(record)
    result = {"files": len(files), "violations": violations, "allowed": allowed}
    if not files:
        # review N2：空集合不得 vacuous pass，须给出显式证据码。
        result["code"] = "NO_FILES_SCANNED"
    return result


def guard_ok(result):
    """只读守卫判据：必须实际扫到文件且零 violation（CODING_STANDARDS.md:11）。"""
    return isinstance(result, dict) and _num_files(result) > 0 and not result.get("violations")


def _num_files(result):
    try:
        return int(result.get("files") or 0)
    except (TypeError, ValueError):
        return 0


def render(result, as_json=False):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    for item in result["allowed"]:
        print(f"ALLOWED\t{item['path']}\t{item['pattern']}\tline={item['line']}"
              f"\treason={item['reason']}\tTODO={item['todo'] or '-'}")
    for item in result["violations"]:
        print(f"VIOLATION\t{item['path']}\t{item['pattern']}\tline={item['line']}"
              f"\t{item['snippet']}")
    print(f"SUMMARY files={result['files']} violations={len(result['violations'])} "
          f"allowed={len(result['allowed'])}")


def self_test():
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tools = root / "scripts" / "tools"
        monitor = root / "scripts" / "monitor"
        tools.mkdir(parents=True)
        monitor.mkdir(parents=True)
        (tools / "bad_writer.py").write_text(
            '"""docstring mentions import_urls but is not a call"""\n'
            'def f(state, u):\n'
            '    call("openapi/wiki/v1/import_urls", {})\n'
            '    state["imported"][u] = {"title": "x"}\n'
            '    state["imported"].pop(u)\n',
            encoding="utf-8")
        (monitor / "bad_sync.js").write_text(
            "// comment import_urls is ignored\n"
            "call('openapi/wiki/v1/move_knowledge', {});\n"
            "state.imported[key] = rec;\n",
            encoding="utf-8")
        (tools / "write_gateway.py").write_text(
            'call("openapi/wiki/v1/import_urls", {})\nstate["imported"][u] = 1\n',
            encoding="utf-8")
        (root / "scripts" / "tests").mkdir(parents=True)
        (root / "scripts" / "tests" / "test_stub.py").write_text(
            'x = "import_urls"\n', encoding="utf-8")
        red = scan(root, [])
        red_patterns = sorted({(v["path"], v["pattern"]) for v in red["violations"]})
        check("RED: python import_urls + state.imported flagged",
              ("scripts/tools/bad_writer.py", "import_urls") in red_patterns
              and ("scripts/tools/bad_writer.py", "state.imported") in red_patterns)
        check("RED: js move_knowledge + state.imported flagged",
              ("scripts/monitor/bad_sync.js", "move_knowledge") in red_patterns
              and ("scripts/monitor/bad_sync.js", "state.imported") in red_patterns)
        check("GREEN: gateway/tests/docstrings/comments exempt",
              not any(v["path"] == GATEWAY_REL for v in red["violations"])
              and not any("/tests/" in v["path"] for v in red["violations"])
              and sum(1 for v in red["violations"]
                      if v["path"] == "scripts/tools/bad_writer.py"
                      and v["pattern"] == "import_urls") == 1)
        allow = [
            {"path": "scripts/tools/bad_writer.py", "patterns": ["*"], "reason": "test",
             "todo": "V4 finalize"},
            {"path": "scripts/monitor/bad_sync.js", "patterns": ["*"], "reason": "test",
             "todo": ""},
        ]
        green = scan(root, allow)
        check("GREEN: allowlisted hits become ALLOWED with TODO, violations=0",
              not green["violations"] and len(green["allowed"]) >= 4
              and any(a["todo"] for a in green["allowed"]))
        partial = [{"path": "scripts/tools/bad_writer.py", "patterns": ["import_urls"],
                    "reason": "partial", "todo": ""}]
        partial_result = scan(root, partial)
        check("RED: partially allowlisted file still flags remaining pattern",
              any(v["path"] == "scripts/tools/bad_writer.py"
                  and v["pattern"] == "state.imported" for v in partial_result["violations"]))
    empty_allow = []
    missing_root = scan(Path(tempfile.gettempdir()) / "does-not-exist-write-bypass", empty_allow)
    check("RED: empty scan target has no files (vacuous pass must not be claimed)",
          missing_root["files"] == 0 and missing_root["violations"] == []
          and missing_root.get("code") == "NO_FILES_SCANNED"
          and guard_ok(missing_root) is False)
    failed = [name for name, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAIL: {len(failed)}/{len(checks)}")
        for name in failed:
            print(f"  FAILED: {name}", file=sys.stderr)
        return 1
    print(f"SELFTEST PASS ({len(checks)} checks)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=str(REPO_ROOT), help="仓库根（只读扫描其 scripts/）")
    parser.add_argument("--allowlist", default=str(DEFAULT_ALLOWLIST))
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        entries = load_allowlist(args.allowlist)
        result = scan(Path(args.root), entries)
    except (OSError, ValueError) as exc:
        print(f"WRITE_BYPASS_ERROR: {exc}", file=sys.stderr)
        return 2
    render(result, as_json=args.json)
    if guard_ok(result):
        return 0
    return 2 if result["files"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
