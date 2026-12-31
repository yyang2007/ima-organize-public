#!/usr/bin/env python3
"""账号2 救活验证：用 wr_rt 调 /web/login/renewal 换新 wr_skey，再验证列表接口。
只读验证，不写 wx.lic。成功才由调用方决定是否落盘。
"""
import json
import re
import sys
from pathlib import Path

import requests
import yaml

LIC = Path(r"<session_dir>/we-mp-rss/data/wx.lic")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
BASE = "https://weread.qq.com"


def parse_cookie(s):
    d = {}
    for part in str(s).split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            d[k] = v
    return d


def jstr(d):
    return "; ".join(f"{k}={v}" for k, v in d.items())


def verify(ck, book_id="MP_WXS_3016750529"):
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA, "Referer": "https://weread.qq.com/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://weread.qq.com",
    })
    for k, v in ck.items():
        s.cookies.set(k, v, domain=".weread.qq.com")
    r = s.get(f"{BASE}/web/mp/articles",
              params={"bookId": book_id, "offset": 0}, timeout=(10, 40))
    body = r.text
    if '"errCode"' in body[:80]:
        try:
            p = json.loads(body)
            return False, f"errCode={p.get('errCode')} {p.get('errMsg')} len={len(body)}"
        except Exception:
            return False, f"errbody len={len(body)}"
    try:
        p = r.json()
        revs = p.get("reviews") or []
        n = sum(len(g.get("subReviews") or []) for g in revs)
        return True, f"OK len={len(body)} 条目={n}"
    except Exception:
        return False, f"notjson len={len(body)}"


def renew(ck):
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Origin": "https://weread.qq.com",
        "Referer": "https://weread.qq.com/",
        "Content-Type": "application/json",
    })
    # 关键：注入到 weread.qq.com（不带前缀点），对齐生产实现
    for k, v in ck.items():
        s.cookies.set(k, v, domain="weread.qq.com", path="/")
    body = {"rq": "%2Fweb%2Fbook%2Fread", "ql": True}
    r = s.post(f"{BASE}/web/login/renewal",
               data=json.dumps(body, separators=(",", ":")), timeout=25)
    out = f"HTTP {r.status_code}"
    try:
        p = r.json()
        out += f" errCode={p.get('errCode')} errMsg={str(p.get('errMsg'))[:40]}"
    except ValueError:
        out += f" len={len(r.text)} notjson"
    sc = r.headers.get("set-cookie", "")
    m = re.search(r"wr_skey=([^;]+)", sc)
    if m:
        out += f" set-cookie新skey={m.group(1)[:8]}"
    # 合并 jar 里的最终 cookie
    merged = dict(ck)
    for c in s.cookies:
        if c.domain and "weread" in c.domain:
            merged[c.name] = c.value
    return merged, out


def main():
    d = yaml.safe_load(LIC.read_text(encoding="utf-8"))
    accs = d["weread_data"]["accounts"]
    idx = 1  # 账号2
    a = accs[idx]
    ck = parse_cookie(a.get("cookie", ""))
    print(f"账号2 name={a.get('name')} vid={a.get('vid')} cookie项={list(ck.keys())}")
    print("wr_rt 长度", len(ck.get("wr_rt", "")))

    print("\n[1] 续期前直接验证")
    ok, msg = verify(ck)
    print("   ", msg)

    print("\n[2] 调 /web/login/renewal")
    merged, info = renew(ck)
    print("   ", info)
    changed = {k: v for k, v in merged.items() if ck.get(k) != v}
    print("    变化字段:", list(changed.keys()))
    if "wr_skey" in changed:
        print(f"    新 wr_skey={changed['wr_skey'][:10]} (len={len(changed['wr_skey'])})")

    print("\n[3] 续期后验证")
    ok2, msg2 = verify(merged)
    print("   ", msg2)

    if ok2:
        print("\nRESULT=REVIVABLE")
        Path(r"<repo_root>/_automation_runs/2026-12-10/account2_renewed.json").write_text(
            json.dumps({"ok": True, "cookie": jstr(merged), "vid": a.get("vid"),
                        "name": a.get("name")}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        sys.exit(0)
    print("\nRESULT=DEAD")
    sys.exit(2)


if __name__ == "__main__":
    main()
