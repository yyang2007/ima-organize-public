#!/usr/bin/env python3
"""
刷新微信读书 wr_skey 并写回会话文件，解除 -2012 登录超时。

原理：cover 接口每次调用会 Set-Cookie 一个新的 wr_skey（有效期 30 天）。
旧 skey 过期后，content/articles/shelf 接口返回 -2012，we-mp-rss 误判为配额耗尽。
完整请求头与双源写回统一由 scripts/tools/weread_auth.py 负责，禁止在本文件复制实现。

用法：python refresh_skey.py
"""
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import weread_auth as wa  # noqa: E402

SESSION = wa.SESSION_DEFAULT
LIC = wa.LIC_DEFAULT
BOOK_ID = wa.BOOK_ID


def get_new_skey(cookie_str, ua):
    return wa.cover_refresh_skey(cookie_str, ua)


def replace_skey(cookie_str, new_skey):
    return wa.replace_skey(cookie_str, new_skey)


def main():
    s = yaml.safe_load(SESSION.read_text(encoding="utf-8")) or {}
    ua = s.get("user_agent", wa.DEFAULT_UA)
    cookie_str = "; ".join(
        f"{k}={v}" for k, v in (s.get("cookies") or {}).items()
        if str(v).lower() not in ("nan", "", "none")
    )
    new_skey, old_skey, status = get_new_skey(cookie_str, ua)
    print(f"cover status={status} old_skey={old_skey} new_skey={new_skey}")
    if not new_skey:
        # cover 有时返回 200 但不下发 Set-Cookie。现有 skey 仍可能有效，
        # 不能据此判定失败；后续用 mps/update 或内容接口验证真实登录态。
        print("WARN: cover 未返回新 skey，沿用现有 skey，继续验证接口")
    else:
        # 写回 weread_session.yaml，并同步写回 wx.lic 主账号（双源一致）
        wa.sync_dual_source_skey(new_skey, SESSION, LIC)

    # 写回 wx.lic，每个账号用自身 cookie 调 cover 取自己的 skey（仍走完整头）
    d = yaml.safe_load(LIC.read_text(encoding="utf-8")) or {}
    accounts = (d.get("weread_data") or {}).get("accounts") or []
    account0_skey = ""
    for i, acc in enumerate(accounts):
        c = acc.get("cookie", "")
        acc_skey, old, st = get_new_skey(c, ua)
        if acc_skey:
            acc["cookie"] = replace_skey(c, acc_skey)
            if i == 0:
                account0_skey = acc_skey
            print(f"updated wx.lic account {i} vid={acc.get('vid')} {old}->{acc_skey} status={st}")
        else:
            print(f"skip wx.lic account {i}: cover 未返回 skey status={st}")
    primary_skey, _, _ = get_new_skey((d.get("weread_data") or {}).get("cookie", ""), ua)
    if primary_skey:
        d["weread_data"]["cookie"] = replace_skey(
            (d.get("weread_data") or {}).get("cookie", ""), primary_skey)
    LIC.write_text(yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding="utf-8")

    state = wa.dual_source_skey_state(SESSION, LIC)
    if not state["consistent"] and account0_skey:
        state = wa.sync_dual_source_skey(account0_skey, SESSION, LIC)
        print("OK: 主账号新 skey 已同步到双源")
    print(f"dual_source_consistent={state['consistent']}")
    if new_skey:
        print("OK: skey 已刷新到两个会话文件")
    else:
        print("OK: skey 检查完成，沿用现有会话文件")


if __name__ == "__main__":
    main()
