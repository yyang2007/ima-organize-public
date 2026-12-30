#!/usr/bin/env python3
"""ima 模块的公开数据形状（interface 的一部分，调用方按此理解返回值）。"""
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple


class ImaError(RuntimeError):
    """IMA 访问失败：传输错误、HTTP 非 200 或响应 code != 0。

    code / http 保留服务端原始值，便于调用方在日志里定位；msg 是给人看的一句话。
    """

    def __init__(self, message: str, *, code: Any = None, http: Any = None):
        super().__init__(message)
        self.code = code
        self.http = http


@dataclass(frozen=True)
class Kb:
    """知识库。internal_id 用于所有内部路由；openapi_id 只在配置/官方 OpenAPI 里有意义。"""

    internal_id: str
    name: str
    openapi_id: str = ""


@dataclass(frozen=True)
class Item:
    """list_folder 返回的一行，可能是条目，也可能是文件夹（is_folder）。"""

    media_id: str
    title: str
    media_type: Optional[int]
    parent_folder_id: str
    folder_id: str = ""
    file_number: int = 0
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_folder(self) -> bool:
        return self.media_type == 99


@dataclass(frozen=True)
class Listing:
    """一个文件夹的全部分页结果。

    total 原样取自服务端 total_size：根目录（folder_id=""）是全库条数，
    非根文件夹是「直属条目 + 子文件夹」数。服务端未返回时为 None。
    """

    items: Tuple[Item, ...]
    pages: int
    total: Optional[int]


@dataclass(frozen=True)
class SearchHit:
    """search() 返回的一条命中。raw 保留服务端原字段（含未解包的高亮片段等）。

    highlight_content 只是标题/片段命中，不能当作正文可读的证据；
    要看正文是否被索引，需另用正文独有句再搜一次核对（见 probe_content_readable）。
    """

    media_id: str
    title: str
    media_type: Optional[int]
    parent_folder_id: str = ""
    highlight_content: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_folder(self) -> bool:
        return self.media_type == 99


@dataclass(frozen=True)
class SearchResult:
    """search() 的全部分页结果。total 取自 total_size（服务端未返回时为 None）。"""

    items: Tuple[SearchHit, ...]
    pages: int
    total: Optional[int]


@dataclass(frozen=True)
class DeleteOutcome:
    """单条删除结果。ret_code: 0 已删除；500010 已不在线（幂等成功）；其他为失败。"""

    media_id: str
    ret_code: int
    ok: bool
    absent: bool


@dataclass(frozen=True)
class DeleteReport:
    """delete() 的全量结果。ok 为 False 时调用方必须停止后续步骤并核对。"""

    requested: Tuple[str, ...]
    outcomes: Mapping[str, DeleteOutcome]
    errors: Tuple[Mapping[str, Any], ...]

    @property
    def ok(self) -> bool:
        """严格口径：无分片错误、每条都有结果且 ret_code == 0 才算全成。"""
        return not self.errors and len(self.outcomes) == len(self.requested) \
            and all(o.ok for o in self.outcomes.values())

    @property
    def succeeded(self) -> Tuple[str, ...]:
        return tuple(o.media_id for o in self.outcomes.values() if o.ok)

    @property
    def absent(self) -> Tuple[str, ...]:
        return tuple(o.media_id for o in self.outcomes.values() if o.absent)

    @property
    def failed(self) -> Tuple[str, ...]:
        return tuple(o.media_id for o in self.outcomes.values() if not (o.ok or o.absent))

    @property
    def missing(self) -> Tuple[str, ...]:
        return tuple(m for m in self.requested if m not in self.outcomes)


@dataclass(frozen=True)
class MediaInfo:
    """官方 OpenAPI get_media_info 的结果。code == 0 表示在线；220030 为已删除。"""

    media_id: str
    code: Optional[int]
    msg: str
    data: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def ok(self) -> bool:
        return self.code == 0
