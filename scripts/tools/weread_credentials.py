#!/usr/bin/env python3
"""微信读书凭据续期/探测的唯一固定运维入口（/correct 类 1）。

背景：2026-12-26 #47/#48 线上续跑期间，凭据 -2012/-2041 恢复以对话内临时
Python 命令重复执行了 3 次，操作者纠正「把续期脚本存成文件，下次直接跑」。
本模块把手册 Step 1/2/3 固化为可复跑命令，禁止再在对话里内联重写：

  python scripts/tools/weread_credentials.py probe
  python scripts/tools/weread_credentials.py refresh

约定：
- 只经 weread_auth（唯一 HTTP 头 / cover 续期 / 双源写回出口）；
- refresh 写回前以 .bak_<时间戳> 备份 wx.lic 与 weread_session.yaml；
- stdout / JSON 只输出布尔与长度，绝不打印 skey 明文。
"""
import argparse
import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weread_auth as wa  # noqa: E402
import weread_response as wr  # noqa: E402

LIC_DEFAULT = str(wa.LIC_DEFAULT)
SESSION_DEFAULT = str(wa.SESSION_DEFAULT)
PROBE_BOOK_DEFAULT = "MP_WXS_3081555183"
SHELF_ENDPOINT = wr.ENDPOINT_BY_SCOPE[wr.SCOPE_SHELF]
ARTICLES_ENDPOINT = wr.ENDPOINT_BY_SCOPE[wr.SCOPE_ARTICLES]


def probe_shelf(lic_path=LIC_DEFAULT, *, get=None):
    try:
        r = wa.weread_get(SHELF_ENDPOINT, params={"userVid": "", "synckey": "0"},
                          cookie=wa.load_lic_cookie(lic_path), timeout=(8, 30),
                          get=get)
        return (r.status_code == 200
                and wr.classify(r.text or "", SHELF_ENDPOINT)["outcome"] == wr.OUTCOME_OK)
    except Exception:
        return False


def probe_articles(lic_path=LIC_DEFAULT, book_id=PROBE_BOOK_DEFAULT, *, get=None):
    try:
        r = wa.weread_get(ARTICLES_ENDPOINT,
                          params={"bookId": book_id, "offset": "0"},
                          cookie=wa.load_lic_cookie(lic_path), timeout=(8, 30),
                          get=get)
        return (r.status_code == 200
                and wr.classify(r.text or "", ARTICLES_ENDPOINT)["outcome"] == wr.OUTCOME_OK)
    except Exception:
        return False


def _backup(path, stamp):
    shutil.copy2(path, str(path) + ".bak_" + stamp)
    return str(path) + ".bak_" + stamp


def refresh_credentials(lic_path=LIC_DEFAULT, session_path=SESSION_DEFAULT, *,
                        cover_refresh=None, sync=None, backup_fn=None, stamp=None):
    lic, sess = Path(lic_path), Path(session_path)
    stamp = stamp or time.strftime("%Y%m%d_%H%M%S")
    out = {"ok": False, "cover_status": None, "new_skey_present": False,
           "old_skey_present": False, "dual_source_consistent": False,
           "backup_suffix": stamp}
    if not lic.is_file() or not sess.is_file():
        out["reason_code"] = "CREDENTIAL_FILES_MISSING"
        return out
    backup = backup_fn or _backup
    backup(lic, stamp)
    backup(sess, stamp)
    cover = cover_refresh or wa.cover_refresh_skey
    cookie = wa.load_lic_cookie(str(lic))
    new_skey, old_skey, status = cover(cookie)
    out["cover_status"] = status
    out["new_skey_present"] = bool(new_skey)
    out["old_skey_present"] = bool(old_skey)
    if status == 200 and new_skey:
        do_sync = sync or wa.sync_dual_source_skey
        state = do_sync(new_skey, str(sess), str(lic))
        out["dual_source_consistent"] = bool(
            isinstance(state, dict) and state.get("consistent"))
        out["ok"] = out["dual_source_consistent"]
    else:
        # cover 未返回新 Cookie 时登录态可能仍有效，交给 probe 判定
        out["ok"] = probe_shelf(str(lic))
        out["reason_code"] = "COVER_NO_NEW_SKEY"
    return out


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("probe", "refresh"):
        p = sub.add_parser(name)
        p.add_argument("--lic-path", default=LIC_DEFAULT)
        p.add_argument("--session-path", default=SESSION_DEFAULT)
        p.add_argument("--probe-book", default=PROBE_BOOK_DEFAULT)
        p.add_argument("--json", action="store_true", help="输出 JSON 结果")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "probe":
        res = {"shelf_ok": probe_shelf(args.lic_path),
               "articles_ok": probe_articles(args.lic_path, args.probe_book),
               "lic_present": Path(args.lic_path).is_file(),
               "session_present": Path(args.session_path).is_file()}
        res["ok"] = bool(res["shelf_ok"] and res["articles_ok"])
        print(json.dumps(res, ensure_ascii=False) if args.json
              else "PROBE shelf_ok=%s articles_ok=%s" % (res["shelf_ok"], res["articles_ok"]))
        return 0 if res["ok"] else 1
    res = refresh_credentials(args.lic_path, args.session_path)
    if res.get("ok"):
        res["shelf_ok"] = probe_shelf(args.lic_path)
        res["articles_ok"] = probe_articles(args.lic_path, args.probe_book)
    print(json.dumps(res, ensure_ascii=False) if args.json
          else "REFRESH " + " ".join("%s=%s" % (k, v) for k, v in res.items()))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
