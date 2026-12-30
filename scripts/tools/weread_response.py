#!/usr/bin/env python3
"""微信读书响应分类与冷却策略（唯一码表 + 闭集 outcome）。

背景（2026-12-29 实证与架构评审 #1）：
- 同一段响应文本此前被 6 个 module 用不同码表、不同截断长度各自解析；
  `-2012` 在 shelf 表示「登录超时（skey 过期）」，在 content/articles
  通常表示接口级限流，同一码分裂导致冷却被重复写入（两次 8h 推后）。
- 本模块是码表、分类与冷却决策的唯一 owner；caller 不再扫描原始 text。

scope（由接口决定）：
  shelf     /web/shelf/sync     pureBookCount => ok；-2012/登录超时 => skey_expired
  content   /web/mp/content     -2012/-2041/-2957 => rate_limited；登录超时 => skey_expired
  articles  /web/mp/articles    同 content

outcome 闭集：
  ok | skey_expired | rate_limited | verify_page | payload_error | unknown

冷却策略 policy(outcome, scope) 是唯一决策点：
  rate_limited  -> cooldown（content 8h / articles 6h）
  skey_expired  -> refresh_credentials（不写冷却）
  verify_page   -> backoff 900s
  其他          -> none
"""
import json

SCOPE_SHELF = "shelf"
SCOPE_CONTENT = "content"
SCOPE_ARTICLES = "articles"
TARGET_SCOPES = (SCOPE_CONTENT, SCOPE_ARTICLES)

ENDPOINT_BY_SCOPE = {
    SCOPE_SHELF: "/web/shelf/sync",
    SCOPE_CONTENT: "/web/mp/content",
    SCOPE_ARTICLES: "/web/mp/articles",
}
SCOPE_BY_ENDPOINT = {v: k for k, v in ENDPOINT_BY_SCOPE.items()}

# 唯一码表：限额码（content/articles 命中即 rate_limited）与凭据过期标记
RATE_LIMIT_CODES = ("-2012", "-2041", "-2957")
SKEY_MARKERS = ("-2012", "登录超时")
SHELF_OK_MARKER = '"pureBookCount"'
TEXT_HEAD = 4096

OUTCOME_OK = "ok"
OUTCOME_SKEY_EXPIRED = "skey_expired"
OUTCOME_RATE_LIMITED = "rate_limited"
OUTCOME_VERIFY_PAGE = "verify_page"
OUTCOME_PAYLOAD_ERROR = "payload_error"
OUTCOME_UNKNOWN = "unknown"
OUTCOMES = (OUTCOME_OK, OUTCOME_SKEY_EXPIRED, OUTCOME_RATE_LIMITED,
            OUTCOME_VERIFY_PAGE, OUTCOME_PAYLOAD_ERROR, OUTCOME_UNKNOWN)

ACTION_NONE = "none"
ACTION_COOLDOWN = "cooldown"
ACTION_REFRESH = "refresh_credentials"
ACTION_BACKOFF = "backoff"

# 冷却默认时长（秒）：content 8h，articles 6h（12-26 实证约 6.5h）
COOLDOWN_SEC = {
    SCOPE_CONTENT: 8 * 3600,
    SCOPE_ARTICLES: 6 * 3600,
}
VERIFY_BACKOFF_SEC = 900


def _path_of(endpoint):
    raw = str(endpoint or "").strip()
    if "?" in raw:
        raw = raw.split("?", 1)[0]
    if "://" in raw:
        raw = "/" + raw.split("://", 1)[1].split("/", 1)[-1] if "/" in raw.split("://", 1)[1] else "/"
    return raw


def scope_for(endpoint):
    """由接口路径判定 scope；未知接口 fail-closed 抛 ValueError。"""
    path = _path_of(endpoint)
    scope = SCOPE_BY_ENDPOINT.get(path)
    if not scope:
        raise ValueError("WEREAD_ENDPOINT_UNKNOWN: %s" % path)
    return scope


def _extract_err_code(text, head):
    """优先解析 JSON errCode；JSON 失败再在前缀扫描限额码。"""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        for code in RATE_LIMIT_CODES:
            if code in head:
                return code
        return ""
    if not isinstance(obj, dict):
        return ""
    return str(obj.get("errCode", "") or "")


def is_login_timeout(head):
    return "登录超时" in head


def is_verify_page(text):
    """微信读书人机验证页：约 2055 字节，含「验证」且无真实正文。"""
    return len(text) < 4000 and ("验证" in text or "captcha" in text.lower())


def is_param_error_page(text):
    """参数错误页：体积较大但无 og:url，正文提取为空。"""
    return "参数错误" in text[:6000]


def classify(text, endpoint):
    """把响应文本按接口 scope 归入闭集 outcome。

    返回 {"outcome", "code", "scope", "detail"}；不写任何状态、不联网。
    """
    scope = scope_for(endpoint)
    raw = str(text or "")
    head = raw[:TEXT_HEAD]
    out = {"outcome": OUTCOME_UNKNOWN, "code": "", "scope": scope, "detail": ""}

    if scope == SCOPE_SHELF:
        if SHELF_OK_MARKER in raw:
            out.update(outcome=OUTCOME_OK, detail="shelf_ok")
        elif any(m in head for m in SKEY_MARKERS):
            out.update(outcome=OUTCOME_SKEY_EXPIRED, code="-2012", detail="login_timeout")
        else:
            out.update(detail="shelf_unknown")
        return out

    # content / articles：登录态失效在所有接口一致（12-29 实证 errMsg=登录超时）
    if is_login_timeout(head):
        out.update(outcome=OUTCOME_SKEY_EXPIRED, code="-2012", detail="login_timeout")
        return out
    code = _extract_err_code(raw, head)
    if code in RATE_LIMIT_CODES:
        out.update(outcome=OUTCOME_RATE_LIMITED, code=code, detail="rate_limit")
        return out
    if code.startswith("-"):
        out.update(outcome=OUTCOME_UNKNOWN, code=code, detail="err_code")
        return out
    if is_verify_page(raw):
        out.update(outcome=OUTCOME_VERIFY_PAGE, detail="verify_page")
        return out
    if is_param_error_page(raw):
        out.update(outcome=OUTCOME_PAYLOAD_ERROR, detail="payload_error")
        return out
    return dict(out, outcome=OUTCOME_OK, code=code, detail="ok")


def policy(outcome, scope):
    """冷却唯一决策点：outcome + scope -> action/seconds/reason。

    outcome 可为 classify() 返回的 dict 或 outcome 字符串。
    """
    if isinstance(outcome, dict):
        name = str(outcome.get("outcome") or OUTCOME_UNKNOWN)
        code = str(outcome.get("code") or "")
    else:
        name = str(outcome or OUTCOME_UNKNOWN)
        code = ""
    if name == OUTCOME_RATE_LIMITED:
        scope = scope if scope in COOLDOWN_SEC else SCOPE_CONTENT
        suffix = code.lstrip("-") if code else "RATE"
        return {"action": ACTION_COOLDOWN, "seconds": float(COOLDOWN_SEC[scope]),
                "reason": "WEREAD_RATE_LIMIT_" + suffix,
                "scope": scope, "outcome": name, "code": code}
    if name == OUTCOME_SKEY_EXPIRED:
        return {"action": ACTION_REFRESH, "seconds": 0.0,
                "reason": "SKEY_EXPIRED", "scope": scope or "",
                "outcome": name, "code": code or "-2012"}
    if name == OUTCOME_VERIFY_PAGE:
        return {"action": ACTION_BACKOFF, "seconds": float(VERIFY_BACKOFF_SEC),
                "reason": "VERIFY_PAGE", "scope": scope or "",
                "outcome": name, "code": code}
    return {"action": ACTION_NONE, "seconds": 0.0, "reason": "",
            "scope": scope or "", "outcome": name, "code": code}
