#!/usr/bin/env python3
"""内部接口（reader / writer）的 HTTP 传输：包内唯一发请求的地方。

只做「把 JSON POST 发出去并解析回来」，不重试、不切片、不懂业务。
三个 adapter 与 facade 都不得自建连接。
"""
import http.client
import json
from typing import Any, Mapping, Tuple

HOST = "ima.qq.com"
_TIMEOUT = 25.0
_SKIP_HEADERS = {
    "host", "content-length", "connection", "proxy-connection", "accept-encoding",
}


def post_json(headers: Mapping[str, str], path: str, body: Mapping[str, Any],
              timeout: float = _TIMEOUT) -> Tuple[int, Any]:
    """发送一次内部接口 POST，返回 (http_status, parsed_json)。

    抓来的请求头里可能带 hop-by-hop 字段，这里统一丢掉再补 Content-Type/Length。
    响应不是 JSON 时返回 {"_raw": 前 300 字符}，由 adapter 判为失败。
    连接错误、超时抛出 OSError 的子类（由 adapter 转成 ImaError）。
    """
    h = {}
    for k, v in headers.items():
        if k.lower() in _SKIP_HEADERS:
            continue
        h[k] = v
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    h["Content-Type"] = "application/json"
    h["Content-Length"] = str(len(data))
    conn = http.client.HTTPSConnection(HOST, 443, timeout=timeout)
    try:
        try:
            conn.request("POST", path, body=data, headers=h)
            resp = conn.getresponse()
            raw = resp.read()
        except http.client.HTTPException as e:
            raise OSError(f"HTTP protocol error: {e!r}") from e
        try:
            j = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            j = {"_raw": raw[:300].decode("utf-8", "replace")}
        return resp.status, j
    finally:
        try:
            conn.close()
        except Exception:
            pass
