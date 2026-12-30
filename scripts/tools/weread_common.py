#!/usr/bin/env python3
"""weread_* 生产脚本共享 helper（spec #46 code review S2）。

收口原先跨脚本复制的逻辑形状（CODING_STANDARDS.md「共享 helper 优先于跨脚本复制」）：
- JSON / JSONL 读取与原子落盘；
- feeds 清单读取（列表、JSON 数组或逐行文本）；
- 按号排除配置加载与过滤；
- dry-run 网关工厂包装；
- 汇总检查输出中的 FAIL / SKIP / UNVERIFIED 标记。

纯 stdlib，import 期零副作用、不读凭据、不联网、不写业务状态。
"""
import json
import os
import re
from pathlib import Path


def read_json(path, default=None, *, error_prefix="JSON_UNREADABLE"):
    """读取 JSON；缺失返回 default，损坏 fail-closed 抛 ValueError。"""
    if path is None:
        return default
    p = Path(path)
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{error_prefix}: {p}: {exc}") from exc


def read_jsonl(path, *, error_prefix="JSONL_UNREADABLE"):
    """读取 JSONL；缺失返回空列表，损坏 fail-closed 抛 ValueError。"""
    if path is None:
        return []
    p = Path(path)
    if not p.is_file():
        return []
    rows = []
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{error_prefix}: {p}: {exc}") from exc
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as exc:
            raise ValueError(f"{error_prefix}: {p}:{lineno}: {exc}") from exc
    return rows


def atomic_write_text(path, text):
    """原子落盘（write+fsync+replace），返回 Path。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    return p


def atomic_write_json(path, obj, *, indent=2):
    """原子写 JSON（UTF-8，不转义中文）。"""
    return atomic_write_text(
        path, json.dumps(obj, ensure_ascii=False, indent=indent) + "\n")


def atomic_write_jsonl(path, rows):
    """原子写 JSONL（每行一个 JSON 对象）。"""
    return atomic_write_text(
        path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def read_feeds(source):
    """读取既有 feeds 清单；接受列表/集合、JSON 数组文件或逐行文本文件。"""
    if source is None:
        return []
    if isinstance(source, (list, tuple, set)):
        return [str(x) for x in source]
    p = Path(source)
    if not p.is_file():
        return []
    text = p.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        return [str(x) for x in data]
    return [line.strip() for line in text.splitlines() if line.strip()]


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXCLUDE_CONFIG = REPO_ROOT / "config" / "weread_new_account_exclude.json"


def load_exclude_config(path=None, *, default_path=None):
    """默认 {"exclude": []}；支持按 mp_id 或 name 排除，只增不删。"""
    p = Path(path) if path else (Path(default_path) if default_path
                                 else DEFAULT_EXCLUDE_CONFIG)
    if not p.is_file():
        return {"exclude": []}
    data = read_json(p, None, error_prefix="EXCLUDE_CONFIG_UNREADABLE")
    if not isinstance(data, dict) or not isinstance(data.get("exclude", []), list):
        raise ValueError(f"EXCLUDE_CONFIG_INVALID: {p}")
    return {"exclude": list(data.get("exclude") or [])}


def is_excluded(exclude_config, mp_id, mp_name=""):
    """按 mp_id 或 name 判定排除；配置可接受字符串或 {mp_id,name} 对象。"""
    entries = (exclude_config or {}).get("exclude") or []
    mid = str(mp_id or "")
    name = str(mp_name or "")
    for entry in entries:
        if isinstance(entry, str):
            if entry and entry in (mid, name):
                return True
        elif isinstance(entry, dict):
            eid = str(entry.get("mp_id") or entry.get("id") or "")
            ename = str(entry.get("name") or entry.get("mp_name") or "")
            if (eid and eid == mid) or (ename and ename == name):
                return True
    return False


def split_excluded(items, exclude_config, *, id_key="mp_id", name_key="mp_name",
                   reason="EXCLUDE_LIST_MATCH"):
    """把条目分为 (保留, 排除)；排除项带 reason，不产生反向删除。"""
    kept, excluded = [], []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if is_excluded(exclude_config, item.get(id_key, ""), item.get(name_key, "")):
            excluded.append(dict(item, reason=reason))
        else:
            kept.append(item)
    return kept, excluded


def dry_gateway_factory(base_factory):
    """包装网关工厂：dry-run 时强制实例 dry_run=True，绝不写真实状态。"""
    def factory(*args, **kwargs):
        gateway = base_factory(*args, **kwargs)
        gateway.dry_run = True
        return gateway
    return factory


FAIL_MARKER_RE = re.compile(
    r"(?m)^\s*(?:\[FAIL\]|FAIL\t)|(?<![A-Za-z0-9_])FAIL=[1-9]\d*\b")
UNVERIFIED_MARKER_RE = re.compile(
    r"(?m)^\s*(?:\[SKIP\]|\[SKIP\t|\[SKIP\s)|(?<![A-Za-z0-9_])UNVERIFIED=true\b")


def output_has_fail_markers(text):
    """检查链输出含 FAIL 标记（即使子进程 exit=0）时返回 True。"""
    return bool(FAIL_MARKER_RE.search(str(text or "")))


def output_is_unverified(text):
    """检查链输出含顶层 SKIP 或 UNVERIFIED=true 时返回 True。"""
    return bool(UNVERIFIED_MARKER_RE.search(str(text or "")))


def checks_output_state(text):
    """汇总检查链输出文本状态；无输出视为未提供任何失败证据。"""
    text = str(text or "")
    return {"has_fail": output_has_fail_markers(text),
            "unverified": output_is_unverified(text),
            "provided": bool(text.strip())}


def open_sqlite_ro(db_path):
    """只读打开 sqlite（URI mode=ro）；调用方负责 close。"""
    import sqlite3

    p = Path(db_path)
    uri = "file:" + str(p.resolve()).replace("\\", "/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def checks_passed(checks_no_fail, checks_output=None):
    """合并布尔标记与输出文本证据；返回 (passed, checks_state)。"""
    state = checks_output_state(checks_output)
    passed = bool(checks_no_fail) and not state["has_fail"] and not state["unverified"]
    return passed, state
