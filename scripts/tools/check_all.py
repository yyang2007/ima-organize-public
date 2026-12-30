#!/usr/bin/env python3
"""统一离线检查入口（ticket #24）。

一个命令串联语法、导入、现有可移植检查链、仓库文件守卫与文档一致性检查。
本脚本只读取仓库内容，不写业务状态，不调用 IMA API，不执行外发；子进程环境
中的 IMA_* 变量会被移除，且禁用字节码写入。

退出码：0=全部通过；1=检查失败；2=配置或输入错误。
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _check_common as cc  # noqa: E402
import check_terms  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "config" / "check_all.json"

IMPORT_PROBE = r'''
import importlib.util
import json
import os
import sys

sys.dont_write_bytecode = True
pairs = json.loads(sys.argv[1])
for name, path in pairs:
    parent = os.path.dirname(path)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        print(f"IMPORT_FAIL\t{name}\t{path}\tNO_SPEC")
        sys.exit(1)
    try:
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as exc:
        print(f"IMPORT_FAIL\t{name}\t{path}\t{type(exc).__name__}: {exc}")
        sys.exit(1)
print(f"IMPORT_OK\t{len(pairs)}")
'''


child_env = cc.child_env
make_result = cc.make_result
run_step = cc.run_step
resolve = cc.resolve


def display(path, root):
    p = Path(path).resolve()
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return p.as_posix()


def emit(results, as_json=False):
    cc.emit(results, as_json=as_json, summary=True)


def load_config(path):
    if not path.is_file():
        raise ValueError(f"config missing: {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"config unreadable: {path}: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ValueError(f"config must be an object: {path}")
    for section in ("check_chain", "syntax", "imports", "file_guard", "docs"):
        if not isinstance(cfg.get(section), dict):
            raise ValueError(f"config must contain a {section} object: {path}")
    for section, key in (("syntax", "files"), ("imports", "modules")):
        value = cfg[section].get(key)
        if not isinstance(value, list) or not value:
            raise ValueError(f"config.{section}.{key} must be a non-empty array: {path}")
    checks = cfg["docs"].get("checks")
    contracts = cfg["docs"].get("contracts", [])
    if not isinstance(checks, list) or not isinstance(contracts, list):
        raise ValueError(f"config.docs.checks/contracts must be arrays: {path}")
    if not checks and not contracts:
        raise ValueError(f"config.docs must declare checks or contracts: {path}")
    mr = cfg.get("module_registry")
    if mr is not None:
        if not isinstance(mr, dict) or not isinstance(mr.get("baseline"), str) \
                or not mr["baseline"]:
            raise ValueError(
                f"config.module_registry.baseline must be a non-empty string: {path}")
    return cfg


def check_syntax(root, files):
    problems = []
    for raw in files:
        path = resolve(root, raw)
        name = display(path, root)
        if not path.is_file():
            problems.append(f"SYNTAX_FAIL\t{name}\tMISSING")
            continue
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        except SyntaxError as exc:
            problems.append(f"SYNTAX_FAIL\t{name}:{exc.lineno}:{exc.offset}\t{exc.msg}")
        except (OSError, UnicodeError) as exc:
            problems.append(f"SYNTAX_FAIL\t{name}\tUNREADABLE: {exc}")
    ok = not problems
    detail = f"compiled={len(files)} files (no bytecode written)" if ok else \
             f"failed={len(problems)}; {problems[0]}"
    return make_result("PASS" if ok else "FAIL", "SYNTAX", ok, detail,
                       "\n".join(problems), fail_count=len(problems))


def check_imports(root, modules):
    pairs = []
    for idx, raw in enumerate(modules):
        path = resolve(root, raw)
        pairs.append([f"check_all_probe_{idx}_{path.stem}", str(path)])
    proc = subprocess.run(
        [sys.executable, "-c", IMPORT_PROBE, json.dumps(pairs, ensure_ascii=False)],
        cwd=str(root), env=child_env(), stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    ok = proc.returncode == 0
    detail = f"imported={len(pairs)} modules (offline env)" if ok else \
             f"import failed; exit={proc.returncode}"
    return make_result("PASS" if ok else "FAIL", "IMPORT", ok, detail, proc.stdout,
                       fail_count=0 if ok else 1)


def check_module_registry(root, cfg):
    """新增 scripts/tools 顶层模块必须在 syntax.files 与 imports.modules 同时登记。

    历史未登记模块记在 config/module_registry_baseline.json（只 WARN 欠账）；
    不在基线的未登记模块判 FAIL（ADR-0004：守卫只判回归）。
    """
    section = cfg.get("module_registry") or {}
    baseline_rel = section.get("baseline")
    if not baseline_rel:
        raise ValueError("module_registry.baseline is required")
    baseline_path = resolve(root, baseline_rel)
    if not baseline_path.is_file():
        raise ValueError(f"module_registry baseline missing: {baseline_path}")
    try:
        data = json.loads(baseline_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"module_registry baseline unreadable: {baseline_path}: {exc}") from exc
    exempt_list = data.get("exempt") if isinstance(data, dict) else None
    if not isinstance(exempt_list, list):
        raise ValueError(f"module_registry baseline must contain an exempt array: {baseline_path}")
    exempt = set(exempt_list)
    registered = (set(cfg["syntax"].get("files", []))
                  & set(cfg["imports"].get("modules", [])))
    tool_dir = resolve(root, section.get("dir", "scripts/tools"))
    if not tool_dir.is_dir():
        raise ValueError(f"module_registry dir missing: {tool_dir}")

    fails, warns = [], []
    total = 0
    for path in sorted(tool_dir.glob("*.py")):
        total += 1
        rel = display(path, root)
        if rel in registered:
            continue
        if rel in exempt:
            warns.append(
                f"WARN\t{rel}\t[UNREGISTERED_BASELINE] 历史欠账（未同时登记 "
                f"syntax.files 与 imports.modules）：新增模块不得沿用此豁免")
        else:
            fails.append(
                f"FAIL\t{rel}\t[MODULE_UNREGISTERED] 新模块必须在 config/check_all.json "
                f"的 syntax.files 与 imports.modules 同时登记")
    ok = not fails
    detail = (f"registered={total - len(fails) - len(warns)} "
              f"baseline_exempt={len(warns)} unregistered_new={len(fails)}")
    return make_result("PASS" if ok else "FAIL", "MODULE_REGISTRY", ok, detail,
                       "\n".join(fails + warns),
                       fail_count=len(fails), warn_count=len(warns))


DEFAULT_SHELF_FIRST_GLOBS = (
    "scripts/tools/*.py",
    "_automation_runs/*/plan_b_md_backfill.py",
)
# 凭据诊断探针需独立上报 shelf_ok / articles_ok，不属限流/验证探测
DEFAULT_SHELF_FIRST_EXEMPT = frozenset(("scripts/tools/weread_credentials.py",))
SHELF_FIRST_TARGETS = frozenset(("/web/mp/content", "/web/mp/articles"))


def check_shelf_first_probes(root, cfg=None):
    """所有 probe_* 探测必须先经 weread_probe_guard.probe_shelf_first。

    防止把「skey 过期」误判为「接口限流」，也防止 shelf 前置在多个
    运行脚本里手工复制导致改一处漏一处（2026-12-29 反复 8h 冷却根因）。
    """
    import ast
    section = (cfg or {}).get("shelf_first") or {}
    globs = section.get("globs") or DEFAULT_SHELF_FIRST_GLOBS
    exempt = set(section.get("exempt") or DEFAULT_SHELF_FIRST_EXEMPT)
    paths, seen = [], set()
    for pattern in globs:
        for p in sorted(root.glob(pattern)):
            if p.is_file() and p not in seen:
                seen.add(p)
                paths.append(p)
    problems, checked, skipped = [], 0, 0
    for path in paths:
        rel = display(path, root)
        if rel in exempt:
            skipped += 1
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        except (OSError, SyntaxError, UnicodeError) as exc:
            problems.append(f"FAIL\t{rel}\t[SHELF_FIRST_UNREADABLE]\t{exc}")
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("probe_") or node.name.startswith("probe_shelf"):
                continue
            checked += 1
            calls, literals, allowed = set(), set(), set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    fname = (sub.func.id if isinstance(sub.func, ast.Name)
                             else sub.func.attr if isinstance(sub.func, ast.Attribute)
                             else "")
                    if fname:
                        calls.add(fname)
                    if fname == "probe_shelf_first":
                        for arg in ast.walk(sub):
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                allowed.add(id(arg))
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str) \
                        and sub.value in SHELF_FIRST_TARGETS and id(sub) not in allowed:
                    literals.add(sub.value)
            if "probe_shelf_first" not in calls:
                problems.append(
                    f"FAIL\t{rel}:{node.lineno}\t[SHELF_FIRST_MISSING]\t"
                    f"{node.name} 必须先调用 weread_probe_guard.probe_shelf_first"
                    "（先只读 /web/shelf/sync 判 skey，再探目标接口）")
            if literals:
                problems.append(
                    f"FAIL\t{rel}:{node.lineno}\t[SHELF_FIRST_BYPASS]\t"
                    f"{node.name} 不得直接请求 {sorted(literals)}，请走 probe_shelf_first")
    ok = not problems
    return make_result("PASS" if ok else "FAIL", "SHELF_FIRST_PROBE", ok,
                       f"checked={checked} probe functions, exempt={skipped}",
                       "\n".join(problems), fail_count=len(problems))


DEFAULT_LONGRUN_GLOBS = (
    "_automation_runs/*/*.py",
    "scripts/tools/*.py",
)
LONGRUN_RELOAD_CALLS = frozenset(("fingerprint", "should_reload"))
LONGRUN_EXEC_CALLS = frozenset(("execv", "should_reload"))


def _call_name(node):
    import ast
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def check_longrun_fingerprint(root, cfg=None):
    """含 sleep 的 While 长驻循环必须接入代码指纹重载，杜绝旧代码进程空转。"""
    import ast
    section = (cfg or {}).get("longrun_fingerprint") or {}
    globs = section.get("globs") or DEFAULT_LONGRUN_GLOBS
    raw_baseline = section.get("baseline") or []
    if isinstance(raw_baseline, str):
        bpath = resolve(root, raw_baseline)
        baseline = set(json.loads(bpath.read_text(encoding="utf-8")).get("baseline", [])) \
            if bpath.is_file() else set()
    else:
        baseline = set(raw_baseline)
    paths, seen = [], set()
    for pattern in globs:
        for p in sorted(root.glob(pattern)):
            if p.is_file() and p not in seen:
                seen.add(p)
                paths.append(p)
    problems, warns, checked, legacy = [], [], 0, 0
    root_abs = root.resolve()
    for path in paths:
        rel = display(path, root_abs)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        except (OSError, SyntaxError, UnicodeError) as exc:
            problems.append(f"FAIL\t{rel}\t[LONGRUN_UNREADABLE]\t{exc}")
            continue
        calls = {_call_name(n) for n in ast.walk(tree) if isinstance(n, ast.Call)}
        has_sleep_while = any(
            isinstance(n, ast.While)
            and any(isinstance(s, ast.Call) and _call_name(s) == "sleep"
                    for s in ast.walk(n))
            for n in ast.walk(tree))
        if not has_sleep_while:
            continue
        checked += 1
        if (calls & LONGRUN_RELOAD_CALLS) and (calls & LONGRUN_EXEC_CALLS):
            continue
        if rel in baseline:
            legacy += 1
            warns.append(f"WARN\t{rel}\t[LONGRUN_FINGERPRINT_LEGACY]\t"
                         "存量长驻脚本未接入指纹重载（基线欠账；新增脚本不得再犯）")
            continue
        problems.append(
            f"FAIL\t{rel}\t[LONGRUN_FINGERPRINT_MISSING]\t"
            "长驻循环必须调用 longrun_code_guard.fingerprint+changed+os.execv"
            "（或 should_reload）")
    ok = not problems
    return make_result("PASS" if ok else "FAIL", "LONGRUN_FINGERPRINT", ok,
                       f"checked={checked} longrun scripts, legacy={legacy}",
                       "\n".join(problems + warns),
                       fail_count=len(problems), warn_count=len(warns))


def json_values(document, pointer):
    """Resolve a small JSON-pointer subset; return all values for wildcards."""
    if pointer in ("", "$"):
        return [document]
    if pointer == "$keys":
        return [list(document) if isinstance(document, dict) else None]
    parts = pointer.removeprefix("$.").split(".")
    values = [document]
    for part in parts:
        if part == "keys":
            values = [list(value) if isinstance(value, dict) else None
                      for value in values]
            continue
        wildcard = part.endswith("[*]")
        key = part[:-3] if wildcard else part
        next_values = []
        for value in values:
            if not isinstance(value, dict) or key not in value:
                next_values.append(None)
                continue
            child = value[key]
            if wildcard:
                next_values.extend(child if isinstance(child, list) else [None])
            else:
                next_values.append(child)
        values = next_values
    return values


TMP_LITERAL_RE = re.compile(r"""(["'])/tmp(?:/|["'])""")


def check_tmp_literals(root):
    """scripts/**/*.py 不得写 POSIX /tmp 字面量（Windows 下 Bash 与 Python 解析不同）。"""
    scripts = root / "scripts"
    if not scripts.is_dir():
        return make_result("PASS", "TMP_LITERALS", True, "scanned=0 files")
    files = [p for p in sorted(scripts.rglob("*.py"))
             if "__pycache__" not in p.parts and "_scratch" not in p.parts]
    problems = []
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for lineno, line in enumerate(lines, 1):
            if TMP_LITERAL_RE.search(line):
                problems.append(
                    f"FAIL\t{display(path, root)}:{lineno}\t[TMP_LITERAL] "
                    f"不要写 POSIX /tmp 字面量；用 tempfile.gettempdir() 或 scripts/tools/tmp_path.py")
    ok = not problems
    detail = f"scanned={len(files)} files; violations={len(problems)}"
    return make_result("PASS" if ok else "FAIL", "TMP_LITERALS", ok, detail,
                       "\n".join(problems), fail_count=len(problems))


def check_terminology(root, section):
    """核心规范文档不得使用 GLOSSARY 的 Avoid 叫法；配置见 config/terminology_rules.json。"""
    config = resolve(root, section.get("config", "config/terminology_rules.json"))
    files, findings = check_terms.scan_repo(root, config)
    lines = check_terms.format_findings(findings)
    ok = not findings
    detail = f"scanned={len(files)} files; violations={len(findings)}"
    return make_result("PASS" if ok else "FAIL", "TERMS", ok, detail,
                       "\n".join(lines), fail_count=len(findings))


def check_docs(root, checks, contracts=None):
    problems = []
    checked = 0
    documents = {}
    entries = list(checks)
    for contract in contracts or []:
        if not isinstance(contract, dict) or not isinstance(contract.get("assertions"), list):
            raise ValueError(f"docs contract must contain an assertions array: {contract}")
        entries.extend(contract["assertions"])
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ValueError(f"docs entry must contain a path: {item}")
        path = resolve(root, item["path"])
        name = display(path, root)
        if not path.is_file():
            problems.append(f"DOC_CONSISTENCY_FAIL\t{name}\tMISSING")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        documents[path] = text
        for token in item.get("contains", []):
            checked += 1
            if token not in text:
                problems.append(f"DOC_CONSISTENCY_FAIL\t{name}\tMISSING_TOKEN: {token}")
        for assertion in item.get("json", []):
            pointer = assertion.get("pointer", "")
            actual = json_values(json.loads(text), pointer)
            expected = assertion.get("equals")
            checked += 1
            if "length" in assertion:
                expected_length = assertion["length"]
                actual_length = len(actual[0]) if len(actual) == 1 and \
                    isinstance(actual[0], (list, dict, str)) else None
                if actual_length != expected_length:
                    problems.append(
                        f"DOC_CONSISTENCY_FAIL\t{name}\tJSON_DIFF\t{pointer}\t"
                        f"expected_length={expected_length}\tactual_length={actual_length}")
            elif actual != [expected] and not (
                    "[*]" in pointer and actual == expected) and not (
                    pointer.endswith("[*].keys") and actual and
                    all(value == expected for value in actual)):
                problems.append(
                    f"DOC_CONSISTENCY_FAIL\t{name}\tJSON_DIFF\t{pointer}\t"
                    f"expected={expected!r}\tactual={actual!r}")
    ok = not problems
    detail = f"checked={checked} documented facts" if ok else \
             f"failed={len(problems)}; {problems[0]}"
    return make_result("PASS" if ok else "FAIL", "DOC_CONSISTENCY", ok, detail,
                       "\n".join(problems), fail_count=len(problems))


def file_guard_command(root, cfg):
    guard = root / "scripts" / "tools" / "file_guard.py"
    section = cfg["file_guard"]
    mode = section.get("mode", "head")
    if mode == "head":
        return [sys.executable, str(guard), "--check-head", "--repo", str(root)]
    if mode == "files":
        files = section.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError("file_guard.files must be a non-empty array in files mode")
        return [sys.executable, str(guard), "--check-files",
                *[str(resolve(root, item)) for item in files]]
    if mode == "manifest":
        manifest = section.get("manifest")
        if not manifest:
            raise ValueError("file_guard.manifest is required in manifest mode")
        return [sys.executable, str(guard), "--check-manifest",
                str(resolve(root, manifest))]
    raise ValueError(f"unsupported file_guard.mode: {mode}")


SELF_TEST_PROBES = (
    ("WARN_FAITHFUL",
     "print('CHECKED=1 FAIL=0 WARN=596')\n",
     lambda r: r["warn_count"] == 596 and "WARN=596" in r["detail"]),
    ("SKIP_NOT_GREEN",
     "print('[SKIP] PW_CORE')\nprint('UNVERIFIED=true')\n",
     lambda r: (not r["ok"]) and r["fail_count"] >= 1
     and "UNVERIFIED=1" in r["detail"]),
    ("CHILD_FAIL_ZERO_EXIT",
     "print('[FAIL] INJECTED_CHILD_FAIL')\n",
     lambda r: (not r["ok"]) and r["fail_count"] >= 1),
    ("CLEAN_STUB_PASSES",
     "print('CHECKED=1 FAIL=0 WARN=0')\n",
     lambda r: r["ok"] and r["fail_count"] == 0),
)


def self_test():
    """内置故障注入自检：不读仓库 config，验证汇总器 fail-closed 与计数保真。"""
    import tempfile
    results = []
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "empty.json"
        cfg_path.write_text(json.dumps({
            "repo_root": "..",
            "check_chain": {"config": "x.json"},
            "syntax": {"files": []},
            "imports": {"modules": ["x.py"]},
            "file_guard": {"mode": "head"},
            "docs": {"checks": [{"path": "x.md", "contains": ["X"]}],
                     "contracts": []},
        }), encoding="utf-8")
        try:
            load_config(cfg_path)
            results.append(("EMPTY_SET_FAIL_CLOSED", False,
                            "load_config accepted empty syntax.files"))
        except ValueError:
            results.append(("EMPTY_SET_FAIL_CLOSED", True,
                            "empty syntax.files rejected"))

    for name, code, check in SELF_TEST_PROBES:
        step, _ = run_step(name, [sys.executable, "-c", code], REPO_ROOT)
        results.append((name, bool(check(step)), step["detail"]))

    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] SELFTEST {name}: {detail}")
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nSELFTEST {'PASS' if passed == len(results) else 'FAIL'} "
          f"({passed}/{len(results)})")
    return 0 if passed == len(results) else 1


def main():
    ap = argparse.ArgumentParser(description="统一离线检查（ticket #24）")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true",
                    help="run built-in fault-injection self test")
    ap.add_argument("--state", default=None,
                    help="覆盖 check_chain 的 state 路径（根工作区实时验收传 data/monitor/state.json）")
    ap.add_argument("--reorg", default=None, help="覆盖 check_chain 的 reorg 路径")
    a = ap.parse_args()
    if a.self_test:
        return self_test()

    config_path = Path(a.config).expanduser()
    if not config_path.is_absolute():
        config_path = Path.cwd() / config_path
    try:
        cfg = load_config(config_path)
        root = resolve(config_path.parent, cfg.get("repo_root", ".."))
        if not root.is_dir():
            raise ValueError(f"repo_root missing: {root}")
        chain_config = resolve(root, cfg["check_chain"].get("config", ""))
        if not chain_config.is_file():
            raise ValueError(f"check_chain config missing: {chain_config}")
    except (ValueError, OSError) as exc:
        emit([make_result("FAIL", "CONFIG_ERROR", False, str(exc))], a.json)
        return 2

    results = [check_syntax(root, cfg["syntax"].get("files", [])),
               check_imports(root, cfg["imports"].get("modules", [])),
               check_tmp_literals(root),
               check_shelf_first_probes(root, cfg),
               check_longrun_fingerprint(root, cfg)]

    if cfg.get("module_registry") is not None:
        try:
            results.append(check_module_registry(root, cfg))
        except (ValueError, OSError) as exc:
            emit(results + [make_result("FAIL", "CONFIG_ERROR", False, str(exc))], a.json)
            return 2

    if cfg.get("terms") is not None:
        try:
            results.append(check_terminology(root, cfg["terms"]))
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            emit(results + [make_result("FAIL", "CONFIG_ERROR", False, str(exc))], a.json)
            return 2

    chain_cmd = [sys.executable, str(root / "scripts" / "tools" / "check_chain.py"),
                 "--config", str(chain_config)]
    for flag, raw in (("--state", a.state), ("--reorg", a.reorg)):
        if raw:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = Path.cwd() / path
            chain_cmd += [flag, str(path.resolve())]
    step, code = run_step("CHECK_CHAIN", chain_cmd, root)
    results.append(step)
    input_error = code == 2

    try:
        guard_command = file_guard_command(root, cfg)
    except ValueError as exc:
        emit(results + [make_result("FAIL", "CONFIG_ERROR", False, str(exc))], a.json)
        return 2
    step, code = run_step("FILE_GUARD", guard_command, root)
    results.append(step)
    input_error = input_error or code == 2

    try:
        results.append(check_docs(root, cfg["docs"]["checks"],
                                  cfg["docs"].get("contracts", [])))
    except (ValueError, OSError) as exc:
        emit(results + [make_result("FAIL", "CONFIG_ERROR", False, str(exc))], a.json)
        return 2

    ok = all(r["ok"] for r in results)
    results.append(make_result("PASS" if ok else "FAIL", "CHECK_ALL", ok,
                               "PASS" if ok else "FAIL"))
    emit(results, a.json)
    return 2 if input_error else (0 if ok else 1)


if __name__ == "__main__":
    sys.exit(main())
