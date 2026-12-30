#!/usr/bin/env python3
"""Portable offline check-chain entry point (ticket #23).

Paths come from a JSON config; credentials are neither required nor read.
Exit codes: 0=all checks passed, 1=fixture/check failure, 2=config/input error.
"""
import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _check_common as cc  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "config" / "check_chain.json"
REQUIRED_PATHS = ("state", "reorg", "rules", "guards", "gold_dir", "kb_baseline")
PORTABLE_FILES = (
    "scripts/tools/_check_common.py",
    "scripts/tools/check_chain.py",
    "scripts/tools/recount_pipeline.py",
    "scripts/tools/rule_router.py",
    "scripts/tools/verify_pipeline.py",
    "scripts/tools/gold_eval.py",
    "scripts/tools/check_root_flat.py",
    "scripts/tools/check_hardcoded_kb.py",
    "scripts/tools/ima_client.py",
)


emit = cc.emit
resolve = cc.resolve
run_step = cc.run_step


def fail(code, detail, level="FAIL"):
    return {"level": level, "code": code, "ok": False, "detail": detail}


def load_config(path):
    if not path.exists():
        raise ValueError(f"config missing: {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"config unreadable: {path}: {exc}") from exc
    if not isinstance(cfg, dict) or not isinstance(cfg.get("paths"), dict):
        raise ValueError(f"config must contain a paths object: {path}")
    return cfg


def _public_asset(path, root):
    """公开库脱敏快照：仓库根下没有 data/ 时回退到 fixtures/public 同名资产。"""
    if path.exists():
        return path
    try:
        rel = path.relative_to(root)
    except ValueError:
        return path
    alt = root / "fixtures" / "public" / rel
    return alt if alt.exists() else path


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def validate_fixtures(root, paths):
    results = []

    def add(code, ok, detail):
        results.append({"level": "PASS" if ok else "FAIL", "code": code, "ok": ok, "detail": detail})

    for name in REQUIRED_PATHS:
        path = paths[name]
        if name == "gold_dir":
            if not path.is_dir():
                add("FIXTURE_GOLD", False, f"MISSING: {path}")
                continue
            key = path / "gold_60_key.csv"
            blind = path / "gold_60_blind.csv"
            missing = [str(p) for p in (key, blind) if not p.exists()]
            if missing:
                add("FIXTURE_GOLD", False, "MISSING: " + ", ".join(missing))
                continue
            try:
                counts = (len(csv_rows(key)), len(csv_rows(blind)))
            except Exception as exc:
                add("FIXTURE_GOLD", False, f"UNREADABLE: {path}: {exc}")
                continue
            if not all(counts):
                add("FIXTURE_GOLD", False, f"EMPTY: key_rows={counts[0]} blind_rows={counts[1]} path={path}")
            else:
                add("FIXTURE_GOLD", True, f"key_rows={counts[0]} blind_rows={counts[1]}")
            continue

        if not path.exists():
            add(f"FIXTURE_{name.upper()}", False, f"MISSING: {path}")
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            add(f"FIXTURE_{name.upper()}", False, f"UNREADABLE: {path}: {exc}")
            continue
        if not isinstance(value, dict) or not value:
            add(f"FIXTURE_{name.upper()}", False, f"EMPTY_OR_INVALID: {path}")
            continue
        if name == "state":
            imported = value.get("imported")
            if not isinstance(imported, dict) or not imported:
                add("FIXTURE_STATE", False, f"EMPTY: imported collection is empty: {path}")
                continue
        if name == "rules" and (not isinstance(value.get("rules"), list) or not value["rules"]):
            add("FIXTURE_RULES", False, f"EMPTY: rules collection is empty: {path}")
            continue
        add(f"FIXTURE_{name.upper()}", True, str(path))
    return results


def validate_portability(root):
    forbidden = (
        "/".join(("D:", "IMA整理")),
        "\\".join(("D:", "IMA整理")),
        "/".join(("C:", "Users", "Administrator")),
        "\\".join(("C:", "Users", "Administrator")),
    )
    hits = []
    for rel in PORTABLE_FILES:
        path = root / rel
        if not path.exists():
            hits.append(f"{rel}: MISSING")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if any(item in text for item in forbidden):
            hits.append(f"{rel}: DEVELOPER_ABSOLUTE_PATH")
    example = root / "config" / "credentials.example.env"
    if not example.exists():
        hits.append("config/credentials.example.env: MISSING")
    else:
        for line in example.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("IMA_CLIENT_ID=") or stripped.startswith("IMA_API_KEY="):
                hits.append("config/credentials.example.env: INLINE_CREDENTIAL")
                break
    if hits:
        return [fail("PORTABILITY", "; ".join(hits))]
    return [{"level": "PASS", "code": "PORTABILITY", "ok": True,
             "detail": "check code has no developer absolute paths; credential example contains paths only"}]


def _override_path(raw):
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--state", default=None,
                    help="覆盖配置中的 state 路径（根工作区实时验收传 data/monitor/state.json）")
    ap.add_argument("--reorg", default=None, help="覆盖配置中的 reorg 路径")
    a = ap.parse_args()

    config_path = Path(a.config).expanduser()
    if not config_path.is_absolute():
        config_path = Path.cwd() / config_path
    try:
        cfg = load_config(config_path)
        root = resolve(config_path.parent, cfg.get("repo_root", ".."))
        if not root.is_dir():
            raise ValueError(f"repo_root missing: {root}")
        fixture_paths = {name: _public_asset(resolve(root, cfg["paths"][name]), root)
                         for name in REQUIRED_PATHS}
        paths = dict(fixture_paths)
        override_errors = []
        for key, raw in (("state", a.state), ("reorg", a.reorg)):
            if raw:
                override_path = _override_path(raw)
                if not override_path.is_file():
                    override_errors.append(f"--{key} not found: {override_path}")
                paths[key] = override_path
        if override_errors:
            raise ValueError("; ".join(override_errors))
    except ValueError as exc:
        emit([fail("CONFIG_ERROR", str(exc))], a.json)
        return 2

    results = validate_portability(root) + validate_fixtures(root, paths)
    if not all(r["ok"] for r in results):
        emit(results, a.json)
        return 1

    tools = root / "scripts" / "tools"

    def common(selected):
        return [
            "--state", str(selected["state"]),
            "--reorg", str(selected["reorg"]),
            "--rules", str(selected["rules"]),
            "--guards", str(selected["guards"]),
            "--root", str(root),
            "--kb-baseline", str(selected["kb_baseline"]),
        ]

    commands = [
        ("MODULE_SELFTEST", [sys.executable, str(tools / "rule_router.py"),
                             "--rules", str(paths["rules"])]),
        # 自检依赖夹具里刻意构造的 FAIL 场景，固定用配置中的夹具路径；
        # 真实 state 只用于 PIPELINE_OFFLINE 的实时顺序验收。
        ("PIPELINE_SELFTEST", [sys.executable, str(tools / "verify_pipeline.py"),
                               "--offline", "--self-test", *common(fixture_paths)]),
        ("PIPELINE_OFFLINE", [sys.executable, str(tools / "verify_pipeline.py"),
                              "--offline", *common(paths)]),
        ("GOLD_EVAL", [sys.executable, str(tools / "gold_eval.py"),
                       "--root", str(root), "--rules", str(paths["rules"]),
                       "--gold", str(paths["gold_dir"]), "--json"]),
    ]
    for name, command in commands:
        step, _code = run_step(name, command, root)
        results.append(step)

    ok = all(r["ok"] for r in results)
    results.append({"level": "PASS" if ok else "FAIL", "code": "CHECK_CHAIN",
                    "ok": ok, "detail": "PASS" if ok else "FAIL"})
    emit(results, a.json)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
