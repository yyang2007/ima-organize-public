#!/usr/bin/env python3
"""一次性抓包请求头的读取与挑选。

抓包日志（本地代理写的 requests.log，每行一条 JSON，含 headers 字典）属于临时凭据，
不存进本仓库；模块只提供解析函数，路径由调用方给。
"""
import json
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping

from .model import ImaError


def load_captured_headers(path: Any) -> List[Dict[str, str]]:
    """从抓包日志提取去重后的候选请求头（要求 x-ima-cookie 含 IMA-TOKEN）。"""
    p = Path(path)
    if not p.exists():
        raise ImaError(f"抓包日志不存在: {p}")
    out: List[Dict[str, str]] = []
    seen = set()
    with p.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            headers = rec.get("headers") if isinstance(rec, dict) else None
            if not isinstance(headers, dict):
                continue
            low = {k.lower(): v for k, v in headers.items()}
            cookie = low.get("x-ima-cookie", "")
            if "IMA-TOKEN" not in cookie:
                continue
            if cookie in seen:
                continue
            seen.add(cookie)
            out.append(dict(low))
    return out


def select_headers(candidates: Iterable[Mapping[str, str]],
                   probe: Callable[[Mapping[str, str]], bool]) -> Dict[str, str]:
    """按顺序挑第一套 probe 返回 True 的请求头；全失败抛 ImaError。"""
    tried = 0
    for h in candidates:
        tried += 1
        try:
            if probe(h):
                return dict(h)
        except ImaError:
            continue
    raise ImaError(f"{tried} 套候选请求头都不可用")
