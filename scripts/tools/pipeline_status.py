#!/usr/bin/env python3
"""只读汇总流水线状态：state.imported、url_ledger 会计、pending、inventory 与最近 run。

用法：
    python scripts/tools/pipeline_status.py --run-root <repo_root>
    python scripts/tools/pipeline_status.py --run-root . --state ... --ledger-dir ... --inventory ...
只读，不写任何文件；不调用 IMA API、不联网。
退出码：0=输出成功；2=输入/路径错误。
"""
import argparse
import glob
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))


def count_lines(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return None


def latest_inventory(run_root):
    pattern = str(Path(run_root) / "_automation_runs" / "*" / "reconcile"
                  / "ima_inventory_keys_*.jsonl")
    found = sorted(glob.glob(pattern))
    return Path(found[-1]) if found else None


def collect(run_root, *, state=None, ledger_dir=None, inventory=None):
    root = Path(run_root).expanduser().resolve()
    state_path = (Path(state).expanduser() if state
                  else root / "data" / "monitor" / "state.json")
    ledger_dir_p = (Path(ledger_dir).expanduser() if ledger_dir
                    else root / "_automation_runs" / "ledger")
    ledger_path = ledger_dir_p / "url_ledger.jsonl"
    pending_path = ledger_dir_p / "pending_urls.jsonl"
    inv_path = Path(inventory).expanduser() if inventory else latest_inventory(root)

    out = {
        "run_root": str(root),
        "state": {"path": str(state_path), "exists": state_path.is_file()},
        "ledger": {"path": str(ledger_path), "exists": ledger_path.is_file()},
        "pending": {"path": str(pending_path), "count": count_lines(pending_path)},
        "inventory": {
            "path": str(inv_path) if inv_path else None,
            "rows": count_lines(inv_path) if inv_path else None,
        },
    }
    if state_path.is_file():
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            out["state"]["imported_count"] = len(st.get("imported") or {})
        except (OSError, json.JSONDecodeError) as exc:
            out["state"]["error"] = f"{type(exc).__name__}: {exc}"
    if ledger_path.is_file():
        try:
            import write_gateway as gw
            acc = gw.compute_accounting(ledger_path)
            out["ledger"].update({
                k: acc.get(k) for k in
                ("identified", "ok", "fail", "unaccounted",
                 "fail_resolved", "fail_open", "all_ok")
            })
        except Exception as exc:  # 只读诊断：保留错误，不让查询中断
            out["ledger"]["error"] = f"{type(exc).__name__}: {exc}"
    runs_root = root / "_automation_runs"
    runs = sorted(p.name for p in runs_root.glob("*") if p.is_dir()) if runs_root.is_dir() else []
    out["latest_runs"] = runs[-5:]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-root", default=".",
                    help="运行根目录（含 data/ 与 _automation_runs/），默认当前目录")
    ap.add_argument("--state", default=None, help="state.json 路径覆盖")
    ap.add_argument("--ledger-dir", default=None, help="台账目录覆盖（含 url_ledger.jsonl）")
    ap.add_argument("--inventory", default=None, help="inventory keys 文件覆盖")
    args = ap.parse_args(argv)

    root = Path(args.run_root).expanduser()
    if not root.is_dir():
        print(f"INPUT_ERROR\t运行根目录不存在: {root}", file=sys.stderr)
        return 2
    result = collect(root, state=args.state, ledger_dir=args.ledger_dir,
                     inventory=args.inventory)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
