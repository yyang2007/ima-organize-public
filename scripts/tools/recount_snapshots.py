#!/usr/bin/env python3
"""用历史快照复算「798 → 748 → 660 → 10」的演化。只读。"""
import collections
import json
import re
from pathlib import Path

TOKEN_RE = re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]{40,})")
R = Path(r"<repo_root>/_automation_runs/2026-12-09")
CUR = Path(r"<session_dir>/monitor/state.json")

snaps = {
    "A_before_sync_18:51": R / "state_backup_before_sync_progress.json",
    "B_before_sort_21:12": R / "state_before_normal_sort.json",
    "C_current": CUR,
}

prog = json.loads((R / "long_token_fix_progress.json").read_text(encoding="utf-8"))
prog_ok = {k for k, v in prog.items() if isinstance(v, dict) and v.get("status") == "ok"}

for name, p in snaps.items():
    if not p.exists():
        print(f"{name}: MISSING")
        continue
    s = json.loads(p.read_text(encoding="utf-8"))
    imp = s["imported"]
    d09 = [u for u, v in imp.items() if isinstance(v, dict) and str(v.get("date", ""))[:10] == "2026-12-09"]
    tok09 = [u for u in d09 if TOKEN_RE.search(u)]
    ok_still = sum(1 for u in prog_ok if u in imp)
    print(f"{name}: imported={len(imp)} date1209={len(d09)} token1209={len(tok09)} prog_ok_still_present={ok_still}")

# 当前：进度 ok 项是否都已消失（应为 0）
s = json.loads(CUR.read_text(encoding="utf-8"))
imp = s["imported"]
print("current prog_ok_present =", sum(1 for u in prog_ok if u in imp))
print("current token1209 =", sum(1 for u, v in imp.items() if isinstance(v, dict)
                                  and str(v.get("date", ""))[:10] == "2026-12-09" and TOKEN_RE.search(u)))
