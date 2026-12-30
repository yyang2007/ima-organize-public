#!/usr/bin/env python3
"""微信读书 web 域认证与凭据双源写回的唯一入口。

历史重犯（见 docs/微信读书-2012排查手册.md §3）：
- 2026-12-11：只刷新 weread_session.yaml 未写回 wx.lic，空转 6.5 小时、100 条 skey_expired；
- 2026-12-17 / 12-22：裸 session 或缺 Origin/Accept/Accept-Language、非空 userVid 拿到假 -2012/-2041。

调用方不得自行拼请求头或只写一处凭据：
- weread_headers() 固定完整请求头，host 固定 weread.qq.com，userVid 必须为空；
- cover_refresh_skey() 是 cover 续期的唯一 HTTP 出口；
- write_session_skey / write_lic_skey / sync_dual_source_skey 是凭据写回的唯一出口；
- dual_source_skey_state() 只读核对双源一致性。

纯 stdlib + PyYAML（运行期），import 期零副作用、不读凭据、不联网。
"""
import re
from pathlib import Path

BASE_URL = "https://weread.qq.com"
COVER_PATH = "/api/mp/cover"
BOOK_ID = "MP_WXS_3931319086"
DEFAULT_TIMEOUT = (8, 30)
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
REQUIRED_HEADERS = ("User-Agent", "Accept", "Accept-Language", "Origin", "Referer")
SESSION_DEFAULT = Path.home() / ".wechat-article-collector/weread_session.yaml"
LIC_DEFAULT = Path(r"<session_dir>\we-mp-rss\data\wx.lic")
SKEY_RE = re.compile(r"wr_skey=([^;]+)")


def weread_headers(ua=None):
    """返回经实证的完整请求头；缺任一关键头会触发假 -2012/-2041。"""
    return {
        "User-Agent": ua or DEFAULT_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Origin": BASE_URL,
        "Referer": BASE_URL + "/",
    }


def assert_complete_headers(headers):
    """断言请求头完整；错误文案直接给出应使用的共享入口。"""
    headers = headers or {}
    missing = [k for k in REQUIRED_HEADERS if not headers.get(k)]
    if missing:
        raise ValueError(
            "WEREAD_INCOMPLETE_HEADERS: 缺少 " + ",".join(missing)
            + "；请使用 weread_auth.weread_headers()，完整头是 -2012/-2041 防误判的前置条件"
        )
    if "userVid" in headers and headers["userVid"]:
        raise ValueError("WEREAD_USERVID_NOT_EMPTY: userVid 必须为空字符串")
    return True


class WereadGetError(RuntimeError):
    """统一 HTTP GET 的传输异常映射；reason_code 可直接写入运行报告。"""

    def __init__(self, reason_code, message="", *, cause_type=""):
        super().__init__(reason_code + (": " + message if message else ""))
        self.reason_code = reason_code
        self.cause_type = cause_type or reason_code.rsplit("_", 1)[-1]


def default_http_get(url, **kwargs):
    """唯一默认 transport：直接 requests.get；调用方经 weread_get 注入替换。"""
    import requests
    return requests.get(url, **kwargs)


def weread_get(path_or_url, *, params=None, cookie="", headers=None,
               timeout=DEFAULT_TIMEOUT, get=None, ua=None):
    """微信读书 web 域唯一 HTTP GET 出口。

    固定完整请求头（weread_headers + assert_complete_headers）、
    默认 Cookie 头与超时；传输异常统一映射为 WereadGetError。
    ``get`` / ``timeout`` / ``cookie`` 均可注入以便离线测试。
    """
    req_headers = weread_headers(ua)
    if headers:
        req_headers.update(headers)
    assert_complete_headers(req_headers)
    if cookie:
        req_headers["Cookie"] = str(cookie)
    url = path_or_url if str(path_or_url).startswith("http") else BASE_URL + path_or_url
    fetch = get or default_http_get
    try:
        return fetch(url, params=dict(params or {}), headers=req_headers,
                     timeout=timeout)
    except Exception as exc:
        reason = "WEREAD_HTTP_" + type(exc).__name__
        raise WereadGetError(reason, str(exc), cause_type=type(exc).__name__) from exc


def cookie_to_jar(cookie_str):
    jar = {}
    for part in (cookie_str or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            jar[k.strip()] = v.strip()
    return jar


def replace_skey(cookie_str, new_skey):
    parts = []
    found = False
    for part in (cookie_str or "").split(";"):
        p = part.strip()
        if not p:
            continue
        if p.startswith("wr_skey="):
            parts.append("wr_skey=" + new_skey)
            found = True
        else:
            parts.append(p)
    if not found:
        parts.append("wr_skey=" + new_skey)
    return "; ".join(parts)


def cookie_skey(cookie_str):
    m = SKEY_RE.search(cookie_str or "")
    return m.group(1) if m else ""


def cover_refresh_skey(cookie_str, ua=None, *, get=None):
    """唯一的 cover skey 续期出口；返回 (new_skey, old_skey, http_status)。"""
    import requests

    headers = weread_headers(ua)
    assert_complete_headers(headers)
    jar = cookie_to_jar(cookie_str)
    old_skey = jar.get("wr_skey", "")
    fetch = get or requests.get
    resp = fetch(
        BASE_URL + COVER_PATH,
        params={"bookId": BOOK_ID},
        headers=headers,
        cookies=jar,
        timeout=30,
    )
    m = SKEY_RE.search(resp.headers.get("set-cookie", "") or "")
    return (m.group(1) if m else "", old_skey, resp.status_code)


def load_cookie_file(path, *, account_index=0):
    """读取 wx.lic / session yaml 或纯文本 cookie 文件（只看不打印，不写回）。"""
    import yaml

    p = Path(path)
    if not p or not p.is_file():
        return ""
    text = p.read_text(encoding="utf-8")
    stripped = text.strip()
    # wx.lic 是 YAML 结构但扩展名是 .lic；按内容判定，不能只看后缀
    is_yaml = p.suffix.lower() in (".yaml", ".yml", ".lic") or stripped.startswith((
        "weread_data:", "cookies:", "{"))
    if is_yaml:
        data = yaml.safe_load(text) or {}
        if isinstance(data, dict):
            accounts = (data.get("weread_data") or {}).get("accounts") or []
            if accounts:
                if len(accounts) <= account_index:
                    return ""
                return str(accounts[account_index].get("cookie") or "")
            cookies = data.get("cookies") or {}
            return str(cookies.get("wr_skey") or "") if isinstance(cookies, dict) else ""
    return stripped


def load_lic_cookie(lic_path=LIC_DEFAULT, *, account_index=0):
    """读取 wx.lic 指定账号的 cookie 字符串（只看不打印，不写回）。"""
    return load_cookie_file(lic_path, account_index=account_index)


def dual_source_skey_state(session_path=SESSION_DEFAULT, lic_path=LIC_DEFAULT):
    """只读核对两个凭据源的 wr_skey 是否一致。"""
    import yaml

    session_path, lic_path = Path(session_path), Path(lic_path)
    s = yaml.safe_load(session_path.read_text(encoding="utf-8")) or {}
    lic = yaml.safe_load(lic_path.read_text(encoding="utf-8")) or {}
    accounts = (lic.get("weread_data") or {}).get("accounts") or []
    session_skey = str((s.get("cookies") or {}).get("wr_skey") or "")
    lic_skey = cookie_skey(accounts[0].get("cookie", "")) if accounts else ""
    return {
        "session": session_skey,
        "lic": lic_skey,
        "consistent": bool(session_skey and session_skey == lic_skey),
    }


def write_session_skey(new_skey, session_path=SESSION_DEFAULT):
    """只被 sync_dual_source_skey 或逐账号补刷调用；写 weread_session.yaml。"""
    import time
    import yaml

    session_path = Path(session_path)
    s = yaml.safe_load(session_path.read_text(encoding="utf-8")) or {}
    s.setdefault("cookies", {})["wr_skey"] = new_skey
    s["skey"] = new_skey
    s["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    session_path.write_text(yaml.safe_dump(s, allow_unicode=True, sort_keys=False), encoding="utf-8")


def write_lic_skey(new_skey, lic_path=LIC_DEFAULT, *, account_index=0):
    """只被 sync_dual_source_skey 或逐账号补刷调用；写 wx.lic 指定账号。"""
    import yaml

    lic_path = Path(lic_path)
    d = yaml.safe_load(lic_path.read_text(encoding="utf-8")) or {}
    accounts = (d.get("weread_data") or {}).get("accounts") or []
    c = accounts[account_index].get("cookie", "")
    accounts[account_index]["cookie"] = replace_skey(c, new_skey)
    lic_path.write_text(yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding="utf-8")


def sync_dual_source_skey(new_skey, session_path=SESSION_DEFAULT, lic_path=LIC_DEFAULT):
    """一次写回两个凭据源，杜绝 12-11 的双源不同步重犯。"""
    write_session_skey(new_skey, session_path)
    write_lic_skey(new_skey, lic_path)
    return dual_source_skey_state(session_path, lic_path)
