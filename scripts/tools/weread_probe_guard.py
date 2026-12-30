#!/usr/bin/env python3
"""微信读书探测唯一入口：先只读 shelf 判 skey，再探目标接口；articles 窗口同源。

背景（2026-12-28/29 实证）：
- /web/shelf/sync 报 -2012「登录超时」表示 skey 过期，应双源续期；
- /web/mp/content 或 /web/mp/articles 报 -2012/-2041/-2957（无登录超时）表示
  接口级限流，应走冷却/跳过窗口，不能靠反复刷新凭据或反复探测处理；
- 曾因探测函数先打 content/articles、且 shelf 前置在多个运行脚本里手工复制，
  改一处漏一处，旧进程把 8h 冷却反复推后（见 skey过期排查与处置_2026-12-29.md）。

本模块是 shelf 判据与探测顺序的唯一 owner：
  probe_shelf()            只读 shelf，返回 (ok, skey_expired, detail)
  probe_shelf_first()      先 shelf；skey 过期则刷新；shelf 不可用直接跳过目标接口；
                           shelf 正常才最多发 1 次目标接口请求，分类交回调用方
  probe_articles_guarded() articles 专属：冷却窗口内跳过；窗口外先 shelf 再最多 1 次
                           articles，限额码写入 quota_guard 的 articles scope
                           （吸收原 articles_limit_guard.py，不再单开状态文件）

CLI（articles 窗口，状态统一在 quota_state.json 的 articles scope）：
  python scripts/tools/weread_probe_guard.py articles-status --state <quota_state.json>
  python scripts/tools/weread_probe_guard.py articles-probe  --state <quota_state.json>
  python scripts/tools/weread_probe_guard.py articles-report-code -2041 --state <quota_state.json>
  python scripts/tools/weread_probe_guard.py articles-clear  --state <quota_state.json> --confirm
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weread_auth as wa  # noqa: E402
import weread_credentials as cred  # noqa: E402
import weread_quota_guard as qg  # noqa: E402
import weread_response as wr  # noqa: E402

SHELF_PATH = wr.ENDPOINT_BY_SCOPE[wr.SCOPE_SHELF]
SHELF_PARAMS = {"userVid": "", "synckey": "0"}
SHELF_OK_MARKER = wr.SHELF_OK_MARKER
SKEY_MARKERS = wr.SKEY_MARKERS
DEFAULT_TIMEOUT = (8, 30)
ARTICLES_PATH = wr.ENDPOINT_BY_SCOPE[wr.SCOPE_ARTICLES]
ARTICLES_PARAMS = {"bookId": "3292191666", "offset": "0"}


def is_skey_expired(text):
    """从响应文本判定 skey 过期（唯一码表，见 weread_response）。"""
    return wr.classify(text, SHELF_PATH)["outcome"] == wr.OUTCOME_SKEY_EXPIRED


def probe_shelf(cookie, *, get=None, timeout=DEFAULT_TIMEOUT):
    """只读探测 shelf；返回 (ok, skey_expired, detail)。get 可注入用于离线自检。"""
    caller = get or wa.weread_get
    try:
        r = caller(SHELF_PATH, params=SHELF_PARAMS, cookie=cookie, timeout=timeout)
        text = getattr(r, "text", "") or ""
    except Exception as exc:
        return False, False, "shelf_http_error:" + type(exc).__name__
    outcome = wr.classify(text, SHELF_PATH)["outcome"]
    if outcome == wr.OUTCOME_OK:
        return True, False, "shelf_ok"
    if outcome == wr.OUTCOME_SKEY_EXPIRED:
        return False, True, "skey_expired"
    return False, False, "shelf_unknown"


def probe_shelf_first(cookie, target_path, target_params=None, *, get=None,
                      shelf_get=None, target_get=None, refresh_fn=None,
                      timeout=DEFAULT_TIMEOUT):
    """先 shelf 判 skey，再最多发 1 次目标接口请求。

    shelf_get / target_get 可分别注入：shelf 只读不走配额闸，
    target_get 可注入 weread_quota_guard.QuotaGuard.get 保证 content 唯一入口。
    透传 wa.WereadGetError（配额闸拒绝 / 限额码异常）给调用方，由其写冷却或退避。

    返回 dict：{status, request_sent, shelf_ok, skey_expired, detail, text, refresh, response}
    status ∈ {skey_expired_refreshed, skey_expired_refresh_failed,
              shelf_unavailable, http_error, sent}
    response 是对目标响应按 weread_response 分类的 outcome（仅 sent 时非 None）。
    """
    shelf_ok, skey_expired, detail = probe_shelf(cookie, get=shelf_get or get, timeout=timeout)
    if skey_expired:
        do_refresh = refresh_fn or cred.refresh_credentials
        d = do_refresh()
        return {"status": "skey_expired_refreshed" if d.get("ok")
                else "skey_expired_refresh_failed",
                "request_sent": False, "shelf_ok": False, "skey_expired": True,
                "detail": detail, "text": "", "refresh": d, "response": None}
    if not shelf_ok:
        return {"status": "shelf_unavailable", "request_sent": False,
                "shelf_ok": False, "skey_expired": False,
                "detail": detail, "text": "", "refresh": {}, "response": None}
    caller = target_get or get or wa.weread_get
    try:
        r = caller(target_path, params=target_params or {}, cookie=cookie, timeout=timeout)
        text = getattr(r, "text", "") or ""
    except wa.WereadGetError:
        raise
    except Exception as exc:
        return {"status": "http_error", "request_sent": True, "shelf_ok": True,
                "skey_expired": False, "detail": type(exc).__name__,
                "text": "", "refresh": {}, "response": None}
    return {"status": "sent", "request_sent": True, "shelf_ok": True,
            "skey_expired": False, "detail": "target_sent",
            "text": text, "refresh": {},
            "response": wr.classify(text, target_path)}


def probe_articles_guarded(*, state_path, lic_path=wa.LIC_DEFAULT,
                           session_path=wa.SESSION_DEFAULT,
                           book_id=ARTICLES_PARAMS["bookId"],
                           cooldown_sec=None, now=None, get=None, cookie=None,
                           refresh_fn=None, guard=None):
    """articles 限流窗口内的探测守卫：窗口内跳过，窗口外先 shelf 再最多 1 次 articles。

    状态写入 quota_guard 的 articles scope（同一个 quota_state.json），
    不触碰 content scope 的冷却。返回 dict 含 status / request_sent 等字段。
    """
    now = float(now if now is not None else time.time())
    limits = {"cooldown_sec": float(cooldown_sec)} if cooldown_sec else None
    guard = guard or qg.QuotaGuard(state_path, limits, scope=wr.SCOPE_ARTICLES)
    if not guard.decision(now)["allowed"]:
        st = guard.mark_skipped(now)
        return {"status": "skipped_limit_window", "request_sent": False,
                "blocked_until": float(st.get("cooldown_until") or 0.0),
                "retry_after": round(max(0.0, float(st.get("cooldown_until") or 0.0) - now), 1),
                "code": str(st.get("last_code") or "")}

    cookie = cookie if cookie is not None else wa.load_lic_cookie(str(lic_path))
    if refresh_fn is not None:
        do_refresh = lambda: refresh_fn(str(lic_path), str(session_path))
    else:
        do_refresh = lambda: cred.refresh_credentials(str(lic_path), str(session_path))
    try:
        res = probe_shelf_first(cookie, ARTICLES_PATH,
                                {"bookId": book_id, "offset": "0"},
                                get=get, refresh_fn=do_refresh)
    except Exception as exc:
        return {"status": "articles_http_error", "request_sent": True,
                "reason_code": type(exc).__name__, "blocked_until": 0.0}
    pstatus = res["status"]
    if pstatus in ("skey_expired_refreshed", "skey_expired_refresh_failed"):
        return {"status": pstatus, "request_sent": False,
                "refresh": res["refresh"], "blocked_until": 0.0}
    if pstatus == "shelf_unavailable":
        # shelf 异常（网络/未知码）时保守跳过 articles，不重试
        return {"status": "shelf_" + res["detail"].lower(), "request_sent": False,
                "code": "", "blocked_until": float(guard.load().get("cooldown_until") or 0.0)}
    if pstatus == "http_error":
        return {"status": "articles_http_error", "request_sent": True,
                "reason_code": res["detail"], "blocked_until": 0.0}

    guard.mark_probe(now)
    outcome = res["response"]["outcome"]
    if outcome == wr.OUTCOME_OK:
        guard.clear_cooldown(now)
        return {"status": "ok", "request_sent": True, "blocked_until": 0.0}
    if outcome == wr.OUTCOME_RATE_LIMITED:
        code = guard.observe_text(res["text"], now) or res["response"]["code"]
        return {"status": "limit_window_set", "request_sent": True, "code": code,
                "blocked_until": float(guard.load().get("cooldown_until") or 0.0),
                "retry_after": guard.cooldown_remaining(now)}
    return {"status": "unknown_response", "request_sent": True,
            "code": res["response"]["code"], "blocked_until": 0.0}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("articles-status", "articles-probe", "articles-report-code",
                 "articles-clear"):
        p = sub.add_parser(name)
        p.add_argument("--state", required=True, help="quota_state.json 路径")
        p.add_argument("--now", type=float, default=None)
        p.add_argument("--json", action="store_true")
    sub.choices["articles-probe"].add_argument("--book-id", default=ARTICLES_PARAMS["bookId"])
    sub.choices["articles-probe"].add_argument("--cooldown-sec", type=float, default=None)
    sub.choices["articles-report-code"].add_argument("code")
    sub.choices["articles-clear"].add_argument("--confirm", action="store_true")
    args = ap.parse_args(argv)
    guard = qg.QuotaGuard(args.state, scope=wr.SCOPE_ARTICLES)
    if args.cmd == "articles-status":
        snap = guard.snapshot(args.now)
        print(json.dumps(snap, ensure_ascii=False) if args.json
              else "ARTICLES scope=articles allowed=%s in_window=%s retry_after=%.0f code=%s"
              % (snap["allowed"], not snap["allowed"], snap["retry_after"], snap["last_code"]))
        return 0 if snap["allowed"] else 1
    if args.cmd == "articles-clear":
        if not args.confirm:
            print("CLEAR_REQUIRES_CONFIRM", file=sys.stderr)
            return 2
        guard.clear_cooldown(args.now)
        print("ARTICLES_LIMIT_WINDOW_CLEARED")
        return 0
    if args.cmd == "articles-report-code":
        guard.note_rate_limit(args.code, now=args.now)
        print("ARTICLES_LIMIT_WINDOW_SET", args.code)
        return 0
    res = probe_articles_guarded(state_path=args.state, book_id=args.book_id,
                                 cooldown_sec=args.cooldown_sec, now=args.now)
    print(json.dumps(res, ensure_ascii=False, default=str))
    return 0 if res["status"] in ("ok", "skipped_limit_window", "limit_window_set") else 1


if __name__ == "__main__":
    sys.exit(main())
