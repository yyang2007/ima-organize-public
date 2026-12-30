#!/usr/bin/env python3
"""Adapter：客户端内部 reader 路由（只读）。

对 facade 只承诺两件事：给知识库编号（内部）和文件夹编号，拿回原始页；
自己处理请求头、超时、退避重试，失败抛 ImaError。不翻页、不切片、不解释业务字段。
"""
import time
from typing import Any, Callable, Dict, List, Mapping, Optional

from ._transport import post_json
from .model import ImaError

LIST_PAGE = "/cgi-bin/knowledge_tab_reader/get_knowledge_list"
LIST_KBS = "/cgi-bin/knowledge_tab_reader/get_knowledge_base_list"

# 读接口不加密、不认 OpenAPI 的 ima_kb_* 编号；knowledge_base_id 必须传内部数值编号。
_KB_GROUP_MINE = 1001
_MAX_KB_PAGES = 20


class InternalReader:
    """内部 reader adapter。headers 是一次性抓到的客户端请求头（x-ima-cookie / x-ima-bkn 等）。"""

    def __init__(self, headers: Mapping[str, str], *, timeout: float = 25.0,
                 retries: int = 4, backoff: float = 0.6,
                 sleep: Callable[[float], None] = time.sleep,
                 post: Callable[..., Any] = post_json):
        if not headers:
            raise ImaError("InternalReader 需要请求头")
        self._headers = dict(headers)
        self._timeout = timeout
        self._retries = retries
        self._backoff = backoff
        self._sleep = sleep
        self._post = post

    def _call(self, path: str, body: Mapping[str, Any]) -> Dict[str, Any]:
        last_code: Any = None
        last_http: Any = None
        for attempt in range(self._retries + 1):
            try:
                http, j = self._post(self._headers, path, body, self._timeout)
            except OSError as e:
                last_http, last_code = None, None
                if attempt >= self._retries:
                    raise ImaError(f"{path} 传输失败: {e!r}", code=None, http=None)
            else:
                last_http = http
                if isinstance(j, dict) and http == 200 and j.get("code") == 0:
                    return j
                last_code = j.get("code") if isinstance(j, dict) else None
                if attempt >= self._retries:
                    snippet = str(j)[:200]
                    raise ImaError(f"{path} 失败 http={http} code={last_code} body={snippet}",
                                   code=last_code, http=http)
            self._sleep(self._backoff * (2 ** attempt))
        raise ImaError(f"{path} 重试耗尽 http={last_http} code={last_code}",
                       code=last_code, http=last_http)

    def list_kbs(self) -> List[Dict[str, Any]]:
        """返回当前账号可见的「我的知识库」原始条目列表（含 id 与 basic_info.name）。"""
        out: List[Dict[str, Any]] = []
        cursor = ""
        for _ in range(_MAX_KB_PAGES):
            body = {"params": [{"type": _KB_GROUP_MINE, "cursor": cursor, "limit": 50}]}
            j = self._call(LIST_KBS, body)
            next_cursor = ""
            for grp in (j.get("results") or []):
                out.extend(grp.get("knowledge_base_list") or [])
                if not grp.get("is_end") and grp.get("next_cursor"):
                    next_cursor = str(grp.get("next_cursor"))
            if not next_cursor or next_cursor == cursor:
                return out
            cursor = next_cursor
        raise ImaError("知识库列表分页超过上限", code=None, http=200)

    def list_page(self, kb: str, folder_id: str, cursor: str = "", limit: int = 50) -> Dict[str, Any]:
        """取一页原始列表。kb 必须是知识库编号（内部），folder_id 为 "" 表示根目录。"""
        body = {
            "sort_type": 9, "need_default_cover": True,
            "knowledge_base_id": kb,
            "compared_knowledge_base_id": "", "compared_folder_id": "",
            "folder_id": folder_id if folder_id is not None else "",
            "cursor": cursor, "limit": limit,
            "version": "", "filters": [], "ext_info": {"share_id": ""},
        }
        return self._call(LIST_PAGE, body)
