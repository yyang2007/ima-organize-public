#!/usr/bin/env python3
"""定位「账外消失」条目：12-09 快照里是坏链、当前 state 里已不存在、且不在修复台账里。只读。"""
import csv
import json
import re
from pathlib import Path

TOK = re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]{40,})")
B = json.load(open(r"<repo_root>/_automation_runs/2026-12-09/state_before_normal_sort.json", encoding="utf-8"))["imported"]
C = json.load(open(r"<session_dir>/monitor/state.json", encoding="utf-8"))["imported"]
P = json.load(open(r"<repo_root>/_automation_runs/2026-12-09/long_token_fix_progress.json", encoding="utf-8"))
OUT = Path(r"<repo_root>/outputs/账外消失条目_2026-12-12.csv")

rows = []
for u, v in B.items():
    if not isinstance(v, dict) or str(v.get("date", ""))[:10] != "2026-12-09" or not TOK.search(u):
        continue
    if u in C or u in P:
        continue
    rows.append({
        "旧URL": u,
        "标题": v.get("title", ""),
        "账号": v.get("account", ""),
        "入库日期": v.get("date", ""),
    })

with OUT.open("w", encoding="utf-8-sig", newline="") as f:
    w = csv.DictWriter(f, fieldnames=["旧URL", "标题", "账号", "入库日期"])
    w.writeheader()
    w.writerows(rows)

print("账外消失 =", len(rows))
from collections import Counter
print("按账号 =", dict(Counter(r["账号"] for r in rows)))
print("写出 =", OUT)
