#!/usr/bin/env python3
"""ima module 的 interface：对动词（列库、列文件夹、搜索、删除、查在线态、通用 OpenAPI 调用）
的全部承诺。

调用方只需知道这些，不需要知道底下走内部 reader、内部 writer 还是 OpenAPI：

- 知识库一律用「知识库编号（内部）」定位（如 7513095580709218）。ima_kb_* 只挂在
  Kb.openapi_id 上，不能传给内部路由；search() 需要 OpenAPI 编号，构造 Ima 时传
  openapi_ids={库名: ima_kb_*}（或 {内部编号: ima_kb_*}）由 module 内部换算。
- list_folder() 自动翻页到 is_end 或 next_cursor 为空，返回规范化 Item；单夹最多 2000 页。
  Listing.total 原样是服务端 total_size：根目录（folder_id=""）是全库条数，
  非根文件夹是「直属条目 + 子文件夹」数。
- search() 走 OpenAPI search_knowledge，自动翻页到 is_end 或 next_cursor 为空，
  返回规范化 SearchHit；只检标题/片段（highlight_content），不能据此判正文。
- delete() 自动把 media_ids 切成 <=19 条的分片（服务端只验证到 19 条）。逐条结果看
  ret_code：0 成功、500010 已不在线、其余失败。任一分片出现传输错误、http != 200、
  code != 0 或漏条，就记入 errors 并停止后续分片；已发出的在途分片不撤回。
  DeleteReport.ok 是严格口径：所有 id 都有结果且 ret_code == 0。delete() 不向调用方
  抛业务异常，只看报告。
- media_info() 走官方 OpenAPI 单条查询，只用来核在线态；200001/220021 在 adapter 内退避重试。
- openapi_call() 是通用 OpenAPI 出口（含 move_knowledge / import_urls 等写方法）：
  单次调用、不重试、不写台账，返回服务端原始响应（业务 code != 0 不抛异常）。
  写操作只能由 write_gateway 统一编排预算/退避/台账，其他脚本不要直接调用写方法。
- list_folder() 是同步的，并发由调用方在文件夹维度编排；delete() 的 workers 默认 1
  （串行、失败即停），调高前先确认删除接口频控。
"""
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Mapping, Optional

from .auth import load_captured_headers, select_headers
from .internal_reader import InternalReader
from .internal_writer import InternalWriter
from .model import (DeleteOutcome, DeleteReport, ImaError, Item, Kb, Listing, MediaInfo,
                    SearchHit, SearchResult)
from .openapi import OpenApi

MAX_DELETE_BATCH = 19
MAX_LIST_PAGES = 2000
MAX_SEARCH_PAGES = 200


def _to_int(v: Any, default: Any = None) -> Any:
    if isinstance(v, bool) or v is None:
        return default
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


def _as_item(raw: Any, folder_id: str) -> Item:
    if not isinstance(raw, Mapping) or not raw.get("media_id"):
        raise ImaError(f"reader 条目缺 media_id: {str(raw)[:160]}")
    mt = _to_int(raw.get("media_type"))
    fi = raw.get("folder_info") if isinstance(raw.get("folder_info"), Mapping) else {}
    return Item(
        media_id=str(raw.get("media_id")),
        title=str(raw.get("title") or ""),
        media_type=mt,
        parent_folder_id=str(raw.get("parent_folder_id") or folder_id or ""),
        folder_id=str(fi.get("folder_id") or "") if mt == 99 else "",
        file_number=_to_int(fi.get("file_number"), 0) or 0,
        raw=dict(raw),
    )


def _as_hit(raw: Any) -> SearchHit:
    if not isinstance(raw, Mapping) or not raw.get("media_id"):
        raise ImaError(f"search 条目缺 media_id: {str(raw)[:160]}")
    return SearchHit(
        media_id=str(raw.get("media_id")),
        title=str(raw.get("title") or ""),
        media_type=_to_int(raw.get("media_type")),
        parent_folder_id=str(raw.get("parent_folder_id") or ""),
        highlight_content=str(raw.get("highlight_content") or ""),
        raw=dict(raw),
    )


class Ima:
    """IMA 访问 module。默认不创建任何依赖：三个 adapter 由调用方传入（测试可注入假 adapter）。"""

    def __init__(self, *, reader: Any = None, writer: Any = None, openapi: Any = None,
                 openapi_ids: Optional[Mapping[str, str]] = None):
        self._reader = reader
        self._writer = writer
        self._openapi = openapi
        self._openapi_ids = dict(openapi_ids or {})
        self._openapi_ids_cache: Optional[Dict[str, str]] = None

    @classmethod
    def from_capture(cls, capture_path: Any, *, openapi: Any = None,
                     openapi_ids: Optional[Mapping[str, str]] = None,
                     retries: int = 4) -> "Ima":
        """从一次性抓包日志挑出可用请求头，装配内部 reader/writer（OpenAPI 走默认凭据文件）。"""
        candidates = load_captured_headers(capture_path)

        def probe(h: Mapping[str, str]) -> bool:
            InternalReader(h, retries=0).list_kbs()
            return True

        chosen = select_headers(candidates, probe)
        return cls(reader=InternalReader(chosen, retries=retries),
                   writer=InternalWriter(chosen),
                   openapi=openapi or OpenApi(),
                   openapi_ids=openapi_ids)

    def _need(self, adapter: Any, name: str) -> Any:
        if adapter is None:
            raise ImaError(f"未装配 {name} adapter")
        return adapter

    def knowledge_bases(self) -> List[Kb]:
        """列出「我的知识库」，internal_id 为内部数值编号；openapi_id 按名称映射（未映射为空串）。"""
        entries = self._need(self._reader, "reader").list_kbs()
        out: List[Kb] = []
        for e in entries:
            if not isinstance(e, Mapping):
                continue
            iid = str(e.get("id") or "")
            if not iid:
                continue
            bi = e.get("basic_info") if isinstance(e.get("basic_info"), Mapping) else {}
            name = str(bi.get("name") or "").strip()
            out.append(Kb(internal_id=iid, name=name,
                          openapi_id=self._openapi_ids.get(name, "")))
        return out

    def list_folder(self, kb: str, folder_id: str = "", *, limit: int = 50) -> Listing:
        """翻完一个文件夹的全部分页。kb 为知识库编号（内部）；folder_id="" 为根目录。"""
        reader = self._need(self._reader, "reader")
        items: List[Item] = []
        cur = ""
        pages = 0
        total: Optional[int] = None
        while True:
            page = reader.list_page(kb, folder_id, cur, limit)
            pages += 1
            if page.get("total_size") is not None:
                total = _to_int(page.get("total_size"))
            for raw in (page.get("knowledge_list") or []):
                items.append(_as_item(raw, folder_id))
            cur = str(page.get("next_cursor") or "")
            if page.get("is_end") or not cur:
                break
            if pages >= MAX_LIST_PAGES:
                raise ImaError(f"文件夹分页超过 {MAX_LIST_PAGES} 页: {kb}/{folder_id}")
        return Listing(items=tuple(items), pages=pages, total=total)

    def _openapi_id_for(self, kb: str) -> str:
        """内部编号 -> OpenAPI 编号（ima_kb_*）。openapi_ids 可直接按内部编号或库名给。"""
        if not str(kb or "").strip():
            raise ImaError("知识库编号不能为空")
        direct = self._openapi_ids.get(kb)
        if direct:
            return direct
        if self._openapi_ids_cache is None:
            self._openapi_ids_cache = {k.internal_id: k.openapi_id for k in self.knowledge_bases()}
        mapped = self._openapi_ids_cache.get(kb) or ""
        if not mapped:
            raise ImaError(
                f"知识库 {kb} 缺 OpenAPI 编号映射；构造 Ima 时传 openapi_ids={{库名: ima_kb_*}}")
        return mapped

    def search(self, kb: str, query: str, *, max_pages: int = MAX_SEARCH_PAGES) -> SearchResult:
        """按关键词搜一个库并翻完全部分页。kb 为知识库编号（内部）；只检标题/片段。"""
        openapi = self._need(self._openapi, "openapi")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query 不能为空")
        oa_kb = self._openapi_id_for(kb)
        items: List[SearchHit] = []
        pages = 0
        cur = ""
        total: Optional[int] = None
        seen = {""}
        while True:
            data = openapi.search_knowledge(oa_kb, query, cur)
            pages += 1
            if not isinstance(data, Mapping):
                raise ImaError(f"search_knowledge 返回非对象: {str(data)[:160]}")
            if data.get("total_size") is not None:
                total = _to_int(data.get("total_size"))
            for raw in (data.get("info_list") or []):
                items.append(_as_hit(raw))
            cur = str(data.get("next_cursor") or "")
            if data.get("is_end") or not cur:
                break
            if cur in seen:
                raise ImaError(f"search({kb}) 分页游标重复: {cur}")
            if pages >= max_pages:
                raise ImaError(f"search({kb}) 分页超过 {max_pages} 页")
            seen.add(cur)
        return SearchResult(items=tuple(items), pages=pages, total=total)

    def openapi_call(self, method: str, body: Mapping[str, Any], *, opts_json: Optional[str] = None,
                     timeout: Optional[float] = None) -> Dict[str, Any]:
        """通用 OpenAPI 调用（含写方法），单次调用不重试，返回原始响应字典。

        成功或业务失败都原样返回 {'code','msg','data',...}；调用/解析失败返回
        {'_err','_msg'}。只做透传；写操作必须由 write_gateway 统一编排。
        """
        if not isinstance(method, str) or not method.strip():
            raise ValueError("method 不能为空")
        if not isinstance(body, Mapping):
            raise ValueError("body 必须是字典")
        return self._need(self._openapi, "openapi").raw_call(
            method, dict(body), opts_json=opts_json, timeout=timeout)

    def media_info(self, media_id: str) -> MediaInfo:
        return self._need(self._openapi, "openapi").get_media_info(media_id)

    def delete(self, kb: str, media_ids: Iterable[str], *, chunk_size: int = MAX_DELETE_BATCH,
               workers: int = 1) -> DeleteReport:
        """批量删除。自动切片、逐条收结果；失败即停（见模块 docstring 的约定）。"""
        writer = self._need(self._writer, "writer")
        ids = [str(m) for m in media_ids]
        if any(not m for m in ids):
            raise ValueError("media_ids 不能含空串")
        if len(set(ids)) != len(ids):
            raise ValueError("media_ids 含重复 id")
        if not 1 <= chunk_size <= MAX_DELETE_BATCH:
            raise ValueError(f"chunk_size 必须在 1..{MAX_DELETE_BATCH}")
        if workers < 1:
            raise ValueError("workers 必须 >= 1")
        if not ids:
            return DeleteReport(requested=(), outcomes={}, errors=())
        chunks = [ids[i:i + chunk_size] for i in range(0, len(ids), chunk_size)]
        per: Dict[str, DeleteOutcome] = {}
        errors: List[Dict[str, Any]] = []
        lock = threading.Lock()
        stop = threading.Event()

        def run(chunk: List[str]) -> None:
            if stop.is_set():
                return
            try:
                http, j = writer.del_batch(kb, chunk)
            except ImaError as e:
                with lock:
                    errors.append({"ids": list(chunk), "error": str(e),
                                   "http": e.http, "code": e.code})
                    stop.set()
                return
            if not isinstance(j, Mapping):
                j = {"_raw": str(j)[:300]}
            rmap = j.get("results") if isinstance(j.get("results"), Mapping) else {}
            local: Dict[str, DeleteOutcome] = {}
            for mid in chunk:
                rec = rmap.get(mid)
                rc = rec.get("ret_code") if isinstance(rec, Mapping) else None
                rc_i = _to_int(rc)
                if rc_i is None:
                    continue
                local[mid] = DeleteOutcome(mid, rc_i, rc_i == 0, rc_i == 500010)
            covered = len(local)
            ok_batch = (http == 200 and j.get("code") == 0 and covered == len(chunk))
            with lock:
                per.update(local)
                if not ok_batch:
                    errors.append({"ids": list(chunk), "http": http, "code": j.get("code"),
                                   "msg": str(j.get("msg") or ""), "covered": covered,
                                   "sample": str(j)[:300]})
                    stop.set()

        if workers == 1:
            for c in chunks:
                run(c)
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                list(ex.map(run, chunks))
        outcomes = {m: per[m] for m in ids if m in per}
        return DeleteReport(requested=tuple(ids), outcomes=outcomes, errors=tuple(errors))
