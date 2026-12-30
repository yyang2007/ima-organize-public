#!/usr/bin/env python3
"""IMA 重复组只读检查（日常对账告警用）。

读 inventory 与 inventory 键（含四元组）两个 jsonl，按四元组分组统计重复；
重复组数 > 阈值时 exit 1 并输出 reason_codes=["IMA_DUPLICATE_GROUPS"]。
只读：不联网、不调 IMA API、不写业务状态；--report 仅在显式给出时写报告。

用法：
  python scripts/tools/check_ima_duplicates.py \
      --inventory <ima_inventory.jsonl> --keys <ima_inventory_keys.jsonl> \
      [--max-groups 0] [--report out.json]
"""
import argparse
import collections
import json
import sys
from pathlib import Path

SCAN_FIELDS = ("media_id", "title", "quad")


def _read_jsonl(path):
    p = Path(path)
    rows = []
    if not p.is_file():
        return rows
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def quad_key(row):
    """四元组键；sn 缺失退化到三元组。无 quad 返回空串。"""
    q = row.get("quad") if isinstance(row.get("quad"), dict) else {}
    biz = str(q.get("__biz") or "").strip()
    mid = str(q.get("mid") or "").strip()
    idx = str(q.get("idx") or "").strip()
    if not (biz and mid and idx):
        return ""
    sn = str(q.get("sn") or "").strip()
    return f"{biz}|{mid}|{idx}|{sn}" if sn else f"{biz}|{mid}|{idx}"


def check_duplicates(inventory_rows, key_rows, max_groups=0):
    inv_ids = {str(r.get("media_id") or "") for r in inventory_rows
               if r.get("media_id")} if inventory_rows else None
    groups = collections.defaultdict(list)
    for r in key_rows:
        mid = str(r.get("media_id") or "")
        if inv_ids is not None and mid and mid not in inv_ids:
            continue
        k = quad_key(r)
        if not k:
            continue
        groups[k].append({"media_id": mid, "title": str(r.get("title") or "")})
    dups = {k: v for k, v in groups.items() if len(v) > 1}
    extra = sum(len(v) - 1 for v in dups.values())
    over = len(dups) > max_groups
    return {
        "checked_rows": sum(len(v) for v in groups.values()),
        "unique_quads": len(groups),
        "duplicate_groups": len(dups),
        "extra_rows": extra,
        "max_groups": max_groups,
        "ok": not over,
        "reason_codes": ["IMA_DUPLICATE_GROUPS"] if over else [],
        "samples": [
            {"quad": k, "copies": [x["media_id"] for x in v[:5]],
             "titles": [x["title"][:40] for x in v[:3]]}
            for k, v in list(dups.items())[:10]
        ],
    }


def main(argv=None):
    p = argparse.ArgumentParser(description="IMA 重复组只读检查")
    p.add_argument("--inventory", default=None, help="ima_inventory*.jsonl（用于限定仍在库的条目）")
    p.add_argument("--keys", required=True, help="含 quad 的键 jsonl（如 ima_inventory_keys_*.jsonl）")
    p.add_argument("--max-groups", type=int, default=0, help="允许的重复组上限，默认 0")
    p.add_argument("--report", default=None, help="可选：报告 JSON 输出路径")
    args = p.parse_args(argv)
    inventory = _read_jsonl(args.inventory) if args.inventory else []
    keys = _read_jsonl(args.keys)
    # fail-closed：键文件缺失/为空，或显式给了 inventory 却读不到，都不允许空过。
    if not keys or not Path(args.keys).is_file() or (
            args.inventory and (not inventory or not Path(args.inventory).is_file())):
        res = {"checked_rows": 0, "unique_quads": 0, "duplicate_groups": 0,
               "extra_rows": 0, "max_groups": args.max_groups, "ok": False,
               "reason_codes": ["IMA_DUPLICATE_INPUT_MISSING"], "samples": []}
        if args.report:
            rp = Path(args.report)
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")
        print(json.dumps({k: res[k] for k in
                          ("checked_rows", "unique_quads", "duplicate_groups", "extra_rows",
                           "max_groups", "ok", "reason_codes")}, ensure_ascii=False))
        return 2
    res = check_duplicates(inventory, keys, max_groups=args.max_groups)
    if args.report:
        rp = Path(args.report)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: res[k] for k in
                      ("checked_rows", "unique_quads", "duplicate_groups", "extra_rows",
                       "max_groups", "ok", "reason_codes")}, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
