#!/usr/bin/env python3
"""spec28 共享 IO helper（code review：共享 helper 优先于跨脚本复制）。

read_jsonl / write_jsonl / file_manifest / rules_sha 曾散落在 spec28 的多个
脚本中，口径略有差异（行尾、是否校验 dict、是否排序）。这里收口为唯一实现：
  - JSONL 每行须为 dict，空行忽略；
  - 写出按 key 排序、LF 行尾，同输入字节一致；
  - manifest 按路径排序并跳过缺失文件；
  - rules_sha 做 LF 归一化后取 sha256[:12]（预注册与复算同口径）。

本模块 import 期无副作用：不读文件、不联网、不写业务状态。
"""
import hashlib
import json
from pathlib import Path


def read_jsonl(path):
    rows = []
    with Path(path).open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{number}: expected JSON object")
            rows.append(value)
    return rows


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    path.write_text(text, encoding="utf-8", newline="\n")


def file_manifest(paths):
    result = []
    for path in sorted((p for p in paths if p), key=lambda p: str(p)):
        item = Path(path)
        if not item.exists():
            continue
        data = item.read_bytes()
        result.append({"path": str(item), "sha256": hashlib.sha256(data).hexdigest(),
                       "bytes": len(data)})
    return result


def rules_sha(path) -> str:
    """LF 归一化的内容 sha256[:12]（跨平台/行尾不变；预注册与复算用同一口径）。"""
    text = Path(path).read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
