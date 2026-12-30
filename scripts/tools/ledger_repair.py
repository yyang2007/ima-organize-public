#!/usr/bin/env python3
"""台账未闭合 intent 的固定修复入口（UNACCOUNTED_LEDGER 告警处置）。

背景：WriteGateway 写 IMA 分两步，先追加 status=intent 行，再调 IMA，最终补 ok/fail
终态行。进程在两步之间被杀会留下未闭合 intent，台账会计 unaccounted>0。
本模块把散落的排查与补行步骤固化为可复跑命令：

  python scripts/tools/ledger_repair.py scan --ledger <url_ledger.jsonl> --state <state.json>
  python scripts/tools/ledger_repair.py repair --ledger <url_ledger.jsonl> --state <state.json> [--dry-run]

处置口径：
- state.json 已含该规范化 URL：判定已入库，追加同 op_id 的 status=ok 终态行；
- state 未含且存在其它 ok op 同身份：不动台账，报 NEEDS_REVIEW / SUPERSEDED_BY_OTHER_OK；
- state 未含且无其它证据：默认不动台账，报 NEEDS_REVIEW / NOT_IN_STATE_NO_EVIDENCE；
  只有操作者人工确认 IMA 未入库并显式传 --assume-not-imported 才追加 fail 终态行。
约束：写前备份台账；只追加终态行，不改写、不删除旧行；修复后复算会计不变量。
"""
import argparse
import copy
import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import write_gateway as gw  # noqa: E402

DEFAULT_MIN_AGE_SECONDS = 180
OPEN_STATUSES = ("intent", "pending")
TERMINAL_STATUSES = ("ok", "fail")
REPAIRABLE_ACTIONS = ("append_ok", "append_fail")


def accounting(ledger_path):
    return gw.compute_accounting(str(ledger_path))


def load_rows_strict(ledger_path):
    p = Path(ledger_path)
    if not p.is_file():
        raise ValueError(f"LEDGER_MISSING: {p}")
    rows = []
    for lineno, line in enumerate(
            p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"LEDGER_CORRUPT_LINE:{p}:{lineno}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"LEDGER_ROW_NOT_OBJECT:{p}:{lineno}")
        rows.append(obj)
    return rows


def load_state_imported(state_path):
    p = Path(state_path)
    if not p.is_file():
        raise ValueError(f"STATE_MISSING: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"STATE_INVALID_JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("STATE_NOT_OBJECT")
    imported = data.get("imported", {})
    if not isinstance(imported, dict):
        raise ValueError("STATE_IMPORTED_INVALID")
    out = {}
    for key, rec in imported.items():
        canon = gw.canonical_url(str(key))
        if canon:
            out[canon] = rec if isinstance(rec, dict) else {}
    return out


def find_stuck_intents(rows, *, min_age_seconds=DEFAULT_MIN_AGE_SECONDS,
                       now=None, op_ids=None):
    now_ts = time.time() if now is None else float(now)
    terminals, opened = {}, {}
    for row in rows:
        status = row.get("status")
        op_id = str(row.get("op_id") or "")
        if not op_id:
            continue
        if status in TERMINAL_STATUSES:
            terminals.setdefault(op_id, status)
        elif status in OPEN_STATUSES:
            cur = opened.get(op_id)
            if cur is None or float(row.get("at") or 0) < float(cur.get("at") or 0):
                opened[op_id] = row
    explicit = {str(x) for x in (op_ids or [])}
    out = []
    for op_id in sorted(opened):
        if op_id in terminals:
            continue
        row = opened[op_id]
        age = max(0.0, now_ts - float(row.get("at") or now_ts))
        if op_id not in explicit and age < float(min_age_seconds):
            continue
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        out.append({
            "op_id": op_id,
            "at": row.get("at"),
            "age_seconds": round(age, 1),
            "new_url": str(row.get("new_url") or ""),
            "canonical_url": gw.canonical_url(str(row.get("new_url") or "")),
            "title": str(meta.get("title") or ""),
            "account": str(meta.get("account") or ""),
            "review_id": str(meta.get("review_id") or ""),
            "_row": row,
        })
    return out


def classify_stuck(stuck_item, rows, state_canon, *, assume_not_imported=False):
    canon = stuck_item.get("canonical_url") or ""
    if canon and canon in state_canon:
        return {"verdict": "IMPORTED_IN_STATE", "action": "append_ok",
                "reason_code": "IMPORTED", "evidence": {"state_key": canon}}
    meta = stuck_item["_row"].get("meta") if isinstance(stuck_item["_row"].get("meta"), dict) else {}
    review_id = str(meta.get("review_id") or "")
    triple = str(meta.get("triple") or "")
    other_ok = []
    for row in rows:
        if row.get("status") != "ok":
            continue
        other_op = str(row.get("op_id") or "")
        if other_op == stuck_item["op_id"]:
            continue
        row_canon = gw.canonical_url(str(row.get("new_url") or ""))
        row_meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        if ((canon and row_canon == canon)
                or (review_id and str(row_meta.get("review_id") or "") == review_id)
                or (triple and str(row_meta.get("triple") or "") == triple)):
            other_ok.append(other_op)
    if other_ok:
        return {"verdict": "NEEDS_REVIEW", "action": "none",
                "note": "SUPERSEDED_BY_OTHER_OK",
                "other_ok_op_ids": sorted(set(other_ok))[:5]}
    if assume_not_imported:
        return {"verdict": "NOT_IN_STATE", "action": "append_fail",
                "reason_code": "INTERRUPTED_NOT_IMPORTED"}
    return {"verdict": "NEEDS_REVIEW", "action": "none",
            "note": "NOT_IN_STATE_NO_EVIDENCE"}


def build_terminal_row(intent_row, terminal_status, reason_code, at):
    meta = intent_row.get("meta") if isinstance(intent_row.get("meta"), dict) else {}
    row = {
        "at": int(at),
        "actor": intent_row.get("actor") or "ledger_repair",
        "channel": intent_row.get("channel") or "ledger_repair",
        "old_url": intent_row.get("old_url") or "",
        "new_url": intent_row.get("new_url") or "",
        "status": terminal_status,
        "op_id": str(intent_row.get("op_id") or ""),
        "seq": 2,
        "reason_code": reason_code,
        "meta": copy.deepcopy(meta),
    }
    retry_of = intent_row.get("retry_of") or meta.get("retry_of") or ""
    if retry_of:
        row["retry_of"] = str(retry_of)
    return row


def _backup_path(ledger_path, backup_dir, stamp):
    src = Path(ledger_path)
    target_dir = Path(backup_dir) if backup_dir else src.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    base = f"{src.name}.bak_{stamp}"
    candidate = target_dir / base
    idx = 1
    while candidate.exists():
        candidate = target_dir / f"{base}_{idx}"
        idx += 1
    return candidate


def repair_ledger(ledger_path, state_path, *, min_age_seconds=DEFAULT_MIN_AGE_SECONDS,
                  now=None, op_ids=None, assume_not_imported=False,
                  dry_run=False, backup_dir=None, stamp=None):
    now_ts = time.time() if now is None else float(now)
    rows = load_rows_strict(ledger_path)
    acc_before = accounting(ledger_path)
    stuck = find_stuck_intents(rows, min_age_seconds=min_age_seconds,
                               now=now_ts, op_ids=op_ids)
    state_canon = load_state_imported(state_path)
    plan, needs_review = [], []
    for item in stuck:
        verdict = classify_stuck(item, rows, state_canon,
                                 assume_not_imported=assume_not_imported)
        entry = {k: v for k, v in item.items() if not k.startswith("_")}
        entry.update(verdict)
        plan.append(entry)
        if verdict["action"] == "none":
            needs_review.append(entry)
    applicable = [p for p in plan if p["action"] in REPAIRABLE_ACTIONS]
    result = {
        "ok": not needs_review,
        "dry_run": bool(dry_run),
        "open_before": int(acc_before.get("unaccounted") or 0),
        "stuck": plan,
        "plan": plan,
        "needs_review": needs_review,
        "applied": [],
        "backup": None,
        "accounting_before": acc_before,
        "accounting_after": acc_before,
    }
    if dry_run or not applicable:
        return result

    before_bytes = Path(ledger_path).read_bytes()
    backup = _backup_path(ledger_path, backup_dir,
                          stamp or time.strftime("%Y%m%d_%H%M%S"))
    shutil.copy2(ledger_path, backup)
    if Path(ledger_path).read_bytes() != before_bytes:
        raise ValueError("LEDGER_CHANGED_DURING_REPAIR")
    intent_by_op = {x["op_id"]: x["_row"] for x in stuck}
    for entry in applicable:
        intent_row = intent_by_op[entry["op_id"]]
        terminal_status = "ok" if entry["action"] == "append_ok" else "fail"
        terminal = build_terminal_row(intent_row, terminal_status,
                                      entry["reason_code"], int(now_ts))
        gw.append_jsonl(ledger_path, terminal)
        result["applied"].append({
            "op_id": entry["op_id"], "status": terminal_status,
            "reason_code": entry["reason_code"], "seq": 2,
        })
    acc_after = accounting(ledger_path)
    result["backup"] = str(backup)
    result["accounting_after"] = acc_after
    result["ok"] = bool(
        not needs_review
        and int(acc_after.get("unaccounted") or 0) == 0
        and int(acc_after.get("orphans") or 0) == 0
        and acc_after.get("all_ok"))
    return result


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("scan", "repair"):
        p = sub.add_parser(name)
        p.add_argument("--ledger", required=True, help="url_ledger.jsonl 路径")
        p.add_argument("--state", required=True, help="state.json 路径")
        p.add_argument("--min-age-seconds", type=float,
                       default=DEFAULT_MIN_AGE_SECONDS,
                       help="未闭合 intent 的年龄下限（秒），默认 180")
        p.add_argument("--op-id", action="append", default=None,
                       help="只处理指定 op_id（可重复）；指定后不看年龄下限")
        p.add_argument("--json", action="store_true", help="输出 JSON")
        p.add_argument("--now", type=float, default=None, help=argparse.SUPPRESS)
        if name == "repair":
            p.add_argument("--dry-run", action="store_true",
                           help="只输出修复计划，不备份不写台账")
            p.add_argument("--backup-dir", default=None,
                           help="备份目录，默认与台账同目录")
            p.add_argument("--assume-not-imported", action="store_true",
                           help="人工确认 IMA 未入库后，对无 state 证据的 intent 补 fail")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == "scan":
            rows = load_rows_strict(args.ledger)
            acc = accounting(args.ledger)
            stuck = find_stuck_intents(rows, min_age_seconds=args.min_age_seconds,
                                       now=args.now, op_ids=args.op_id)
            state_canon = load_state_imported(args.state)
            plan = []
            for item in stuck:
                verdict = classify_stuck(item, rows, state_canon,
                                         assume_not_imported=False)
                entry = {k: v for k, v in item.items() if not k.startswith("_")}
                entry.update(verdict)
                plan.append(entry)
            out = {"ok": not plan, "open_before": int(acc.get("unaccounted") or 0),
                   "stuck": plan, "accounting": acc}
            if args.json:
                print(json.dumps(out, ensure_ascii=False))
            else:
                print(f"LEDGER_SCAN stuck={len(plan)} unaccounted={out['open_before']} "
                      f"all_ok={acc.get('all_ok')}")
                for entry in plan:
                    print(f"  op={entry['op_id']} age={entry['age_seconds']}s "
                          f"verdict={entry['verdict']} action={entry['action']} "
                          f"title={entry['title'][:30]}")
            return 0 if not plan else 1

        rep = repair_ledger(
            args.ledger, args.state, min_age_seconds=args.min_age_seconds,
            now=args.now, op_ids=args.op_id,
            assume_not_imported=args.assume_not_imported,
            dry_run=args.dry_run, backup_dir=args.backup_dir)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False))
        else:
            after = rep["accounting_after"]
            print(f"LEDGER_REPAIR ok={rep['ok']} dry_run={rep['dry_run']} "
                  f"stuck={len(rep['stuck'])} applied={len(rep['applied'])} "
                  f"needs_review={len(rep['needs_review'])} "
                  f"unaccounted={after.get('unaccounted')} all_ok={after.get('all_ok')}")
            if rep.get("backup"):
                print(f"  backup={rep['backup']}")
            for entry in rep["needs_review"]:
                print(f"  NEEDS_REVIEW op={entry['op_id']} note={entry.get('note')}")
        return 0 if rep["ok"] else 1
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"LEDGER_REPAIR_ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
