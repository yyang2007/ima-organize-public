#!/usr/bin/env python3
"""Adapter：客户端内部 writer 路由（删除）。

唯一写操作为 del_knowledge。真实前缀是 knowledge_tab_writer（knowledge/del_knowledge 为 404）。
本 adapter 只发一次请求、返回原始 (http, payload)，不切片、不重试、不解释 ret_code。
"""
from typing import Any, Mapping, Sequence, Tuple

from ._transport import post_json
from .model import ImaError

DEL_PATH = "/cgi-bin/knowledge_tab_writer/del_knowledge"


class InternalWriter:
    """内部 writer adapter。headers 与 InternalReader 同源。"""

    def __init__(self, headers: Mapping[str, str], *, timeout: float = 25.0,
                 post: Any = post_json):
        if not headers:
            raise ImaError("InternalWriter 需要请求头")
        self._headers = dict(headers)
        self._timeout = timeout
        self._post = post

    def del_batch(self, kb: str, media_ids: Sequence[str]) -> Tuple[int, Any]:
        """删除一批条目，返回 (http, parsed_json)。

        kb 必须是知识库编号（内部）；media_ids 由 facade 保证非空且不超过切片上限。
        网络失败抛 ImaError；业务失败（http != 200 或 code != 0）由 facade 记入报告。
        """
        body = {"knowledge_base_id": kb, "media_ids": list(media_ids)}
        try:
            return self._post(self._headers, DEL_PATH, body, self._timeout)
        except OSError as e:
            raise ImaError(f"{DEL_PATH} 传输失败: {e!r}")
