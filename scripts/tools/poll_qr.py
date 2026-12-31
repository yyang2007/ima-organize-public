#!/usr/bin/env python3
"""轮询微信读书扫码状态，扫完即退出。最多 6 分钟。"""
import json
import time
from pathlib import Path

import requests

TOKEN = Path(r"<repo_root>/_automation_runs/2026-12-10/token.txt").read_text().strip()
BASE = "http://127.0.0.1:8001/api/v1/wx/weread"
H = {"Authorization": f"Bearer {TOKEN}"}
LIC = Path(r"<session_dir>/we-mp-rss/data/wx.lic")

before = LIC.stat().st_mtime
print("起始 wx.lic mtime", time.strftime("%H:%M:%S", time.localtime(before)), flush=True)

for i in range(120):  # 120 * 3s = 6min
    try:
        r = requests.get(f"{BASE}/qr/status", headers=H, timeout=15)
        p = r.json()
        d = p.get("data") or {}
        st = d.get("login_status")
        msg = d.get("msg", "")
        if st:
            print(f"[{time.strftime('%H:%M:%S')}] LOGIN_OK msg={msg}", flush=True)
            data = d.get("data") or {}
            ck = data.get("cookies") or {}
            print("  vid=", data.get("vid"), "cookie字段=", list(ck.keys()), flush=True)
            try:
                requests.get(f"{BASE}/qr/over", headers=H, timeout=20)
            except Exception:
                pass
            time.sleep(1)
            after = LIC.stat().st_mtime
            print("wx.lic mtime", time.strftime("%H:%M:%S", time.localtime(after)),
                  "changed" if after != before else "unchanged", flush=True)
            if after != before:
                import yaml
                lic = yaml.safe_load(LIC.read_text(encoding="utf-8"))
                accs = lic.get("weread_data", {}).get("accounts", [])
                print("wx.lic 账号数", len(accs), [a.get("name") for a in accs], flush=True)
            raise SystemExit(0)
        if d.get("login_error"):
            print(f"[{time.strftime('%H:%M:%S')}] LOGIN_ERROR {d.get('login_error')}", flush=True)
            raise SystemExit(2)
        if i % 10 == 0:
            print(f"[{time.strftime('%H:%M:%S')}] waiting... msg={msg}", flush=True)
    except SystemExit:
        raise
    except Exception as e:
        if i % 10 == 0:
            print(f"[{time.strftime('%H:%M:%S')}] poll err {str(e)[:50]}", flush=True)
    time.sleep(3)

print("TIMEOUT 未扫码", flush=True)
raise SystemExit(3)
