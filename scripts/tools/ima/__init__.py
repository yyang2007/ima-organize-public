#!/usr/bin/env python3
"""ima：IMA 访问 module。

公开 interface：Ima（列库、列文件夹、搜索、删除、查在线态、通用 OpenAPI 调用）、
返回形状（Kb / Item / Listing / SearchHit / SearchResult / DeleteOutcome /
DeleteReport / MediaInfo）与 ImaError。装配用的三个 adapter 与抓包头工具也在此导出；
调用方通常只用 `Ima.from_capture(...)` 或自行注入 adapter。
"""
from .auth import load_captured_headers, select_headers
from .client import MAX_DELETE_BATCH, MAX_LIST_PAGES, MAX_SEARCH_PAGES, Ima
from .internal_reader import InternalReader
from .internal_writer import InternalWriter
from .model import (DeleteOutcome, DeleteReport, ImaError, Item, Kb, Listing, MediaInfo,
                    SearchHit, SearchResult)
from .openapi import OpenApi

__all__ = [
    "Ima", "ImaError", "Kb", "Item", "Listing", "SearchHit", "SearchResult",
    "DeleteOutcome", "DeleteReport", "MediaInfo",
    "InternalReader", "InternalWriter", "OpenApi",
    "load_captured_headers", "select_headers",
    "MAX_DELETE_BATCH", "MAX_LIST_PAGES", "MAX_SEARCH_PAGES",
]
