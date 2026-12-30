#!/usr/bin/env python3
"""统一写入网关（spec #34 / ticket #38）：唯一的 IMA / state 写入口。

依据（权威源）：
- docs/adr/0002-og-url-before-import.md：写前必须持有 __biz+mid+idx 永久长链；
  token 链 / 短链 / 未解析一律不写 IMA，进 append-only pending 台账。
- docs/adr/0003-single-url-ledger.md：任何改写 state.imported 的操作先 append
  url_ledger.jsonl（at/actor/channel/old_url/new_url/status），再改 state。
- docs/adr/0006-two-domain-cleaning.md：判重优先级 og:url 三元组 > 正文指纹 >
  state/台账键；归一化标题只列候选，不自动判重。
- https://github.com/yyang2007/ima-organize/issues/38 验收标准。

设计约束：
- 纯 stdlib；import 期零副作用（不读凭据、不写文件、不联网）。
- 依赖全部可注入：ima_call / now_fn / sleep_fn / state_path / ledger_dir /
  reorg_path / api_cjs / media_resolver。
- 写顺序（ledger-first）：先 append 意图行（status="intent"）→ 调 IMA →
  用台账 append 返回的 handle 改 state（原子替换）→ append 终态行（ok/fail）。
- 账本会计：按 op_id 聚合，identified == ok + fail + unaccounted 且
  unaccounted == 0（ADR-0003）。
- 绕过台账改 state：guarded_state_write 必须持有台账 append 返回的 handle
  （身份绑定 + 台账文件存在对应 intent 行），否则抛 LedgerBypassError。

台账 schema（均为 UTF-8 JSONL、append-only、write+flush+fsync）：
- url_ledger.jsonl：at(int epoch) / actor / channel / old_url / new_url /
  status(intent|ok|fail) / op_id / seq / reason_code / meta{triple,title,
  account,body_fp,review_id,kb_id,folder_id,media_id?,retry_of?} / retry_of?
  （重试 op 带 retry_of=<先前失败 op_id>，把失败与重试成功在台账上关联起来）
- move_ledger.jsonl：at(int) / actor / channel / old_media_id / new_media_id /
  status(intent|ok|fail) / op_id / seq / reason_code / src_kb / src_folder /
  dst_kb / dst_folder_id / title / url / error
- media_id_mapping.jsonl：at / actor / channel / old_media_id / new_media_id /
  title / src_kb / src_folder / dst_kb / dst_folder_id / op_id（仅 ok 且解析到新 id）
- pending_urls.jsonl（复用 ADR-0002 既有路径 _automation_runs/ledger/）：
  at(ISO) / op_id / old_url / new_url("") / title / account / review_id? /
  status="pending" / reason_code / error_type / item_date?

CLI:
  python scripts/tools/write_gateway.py backfill --input <jsonl> --state <state.json>
      --ledger-dir <dir> [--api-cjs <fake.cjs>] [--kb-id ...] [--actor ...]
      [--channel ...] [--budget N] [--dry-run] [--report <json>]
  python scripts/tools/write_gateway.py move --input <jsonl> --ledger-dir <dir>
      [--reorg <reorg.json>] [--api-cjs <fake.cjs>] [--budget N] [--dry-run] [--report <json>]
  python scripts/tools/write_gateway.py rewrite-key --input <jsonl> --state <state.json>
      --ledger-dir <dir> [--dry-run] [--report <json>]
  python scripts/tools/write_gateway.py accounting --ledger-dir <dir> [--ledger url_ledger.jsonl]
  python scripts/tools/write_gateway.py --self-test
"""
import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

TOOLS = Path(__file__).resolve().parent
REPO_ROOT = TOOLS.parents[1]
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import build_identity_mirror as mirror  # noqa: E402  (single URL canonical/triple impl)
import build_ima_dedup_report as dedup  # noqa: E402  (body fp algorithm constants)

canonical_url = mirror.canonical_url
parse_triple = mirror.parse_triple

URL_LEDGER = "url_ledger.jsonl"
MOVE_LEDGER = "move_ledger.jsonl"
MAPPING_LEDGER = "media_id_mapping.jsonl"
PENDING_LEDGER = "pending_urls.jsonl"
DEFAULT_LEDGER_DIR = REPO_ROOT / "_automation_runs" / "ledger"

BODY_ALGORITHM = dedup.BODY_ALGORITHM
TRIPLE_ALGORITHM = dedup.TRIPLE_ALGORITHM
# GLOSSARY.md:23-25 官方限流=220021；ima.openapi.RATE_CODES 同时含 200001。
RATE_LIMIT_CODES = (220021, 200001)
# verify_pipeline.py:34 TOKEN_RE 以 >=40 字符 token 为长 token 坏链。
TOKEN_LINK_MIN_LEN = 40
REQUIRED_URL_LEDGER_FIELDS = ("at", "actor", "channel", "old_url", "new_url", "status")
REQUIRED_MOVE_LEDGER_FIELDS = ("at", "actor", "channel", "old_media_id", "new_media_id", "status")
STATE_WRITE_META_KEYS = ("title", "account", "date", "source", "review_id")


class LedgerBypassError(RuntimeError):
    """尝试在缺少有效台账 handle 的情况下改写 state.imported。"""


# ---------------------------------------------------------------------------
# URL gate（写前门槛）
# ---------------------------------------------------------------------------
def gate_og_url(url):
    """判定 URL 是否为三元组齐全的微信永久长链；不访问网络。

    返回 {"ok", "reason_code", "triple_key", "canonical"}。
    只有 __biz+mid+idx 齐全的 mp.weixin.qq.com/s?... 才 ok；
    /s/<长 token> -> REJECT_TOKEN_LINK；/s/<短 token> -> REJECT_SHORT_LINK；
    其余沿用 build_identity_mirror.parse_triple 的 OG reason codes。
    """
    canonical = mirror.canonical_url(url)
    if not canonical:
        return {"ok": False, "reason_code": "OG_URL_MISSING", "triple_key": "", "canonical": ""}
    parts = urlsplit(canonical)
    if parts.hostname != "mp.weixin.qq.com":
        return {"ok": False, "reason_code": "OG_URL_NOT_WECHAT_ARTICLE",
                "triple_key": "", "canonical": canonical}
    if parts.path.startswith("/s/"):
        token = parts.path[3:].strip("/")
        if token and all(ch.isalnum() or ch in "_-" for ch in token):
            code = "REJECT_TOKEN_LINK" if len(token) >= TOKEN_LINK_MIN_LEN else "REJECT_SHORT_LINK"
            return {"ok": False, "reason_code": code, "triple_key": "", "canonical": canonical}
        return {"ok": False, "reason_code": "TRIPLE_INCOMPLETE",
                "triple_key": "", "canonical": canonical}
    biz, mid, idx, reason = mirror.parse_triple(canonical)
    if reason:
        return {"ok": False, "reason_code": reason, "triple_key": "", "canonical": canonical}
    return {"ok": True, "reason_code": "", "triple_key": f"{biz}|{mid}|{idx}",
            "canonical": canonical}


def body_fingerprint(text):
    """正文指纹：复用 build_ima_dedup_report.body_fingerprints 的第一段 MD5 算法。"""
    if not isinstance(text, str) or not text.strip():
        return ""
    return dedup.body_fingerprints(text)[0]


_TITLE_PUNCT_RE = re.compile(
    "[\\s　,.。:：;；!！?？，、\"'“”‘’()（）\\[\\]【】《》—\\-–·…]+")


def candidate_title_norm(title):
    """标题候选归一化（仅用于人工候选，绝不用于自动判重）。

    先复用 build_ima_dedup_report.normalize_title（剥序号 + rule_router.norm），
    再去标点，兼容既有 state.fingerprints（ima_sync.js norm）口径。
    """
    return _TITLE_PUNCT_RE.sub("", dedup.normalize_title(str(title or "")))


# ---------------------------------------------------------------------------
# 台账 IO（append-only，UTF-8，fsync）
# ---------------------------------------------------------------------------
def append_jsonl(path, record):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def _read_rows(path, strict=False):
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            if strict:
                raise ValueError(f"LEDGER_CORRUPT_LINE:{path}:{lineno}: {exc}") from exc
            continue
        if not isinstance(obj, dict):
            if strict:
                raise ValueError(f"LEDGER_ROW_NOT_OBJECT:{path}:{lineno}")
            continue
        rows.append(obj)
    return rows


def _row_identity_keys(row):
    """提取一行的身份键（review_id / og:url 三元组 / 规范化 URL），用于识别重试成功。"""
    keys = []
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    review_id = str(meta.get("review_id") or "").strip()
    if review_id:
        keys.append("review_id:" + review_id)
    triple = str(meta.get("triple") or "").strip()
    if triple:
        keys.append("triple:" + triple)
    canon = canonical_url(str(row.get("new_url") or ""))
    if canon:
        keys.append("url:" + canon)
    return keys


def _row_retry_of(row):
    link = str(row.get("retry_of") or "")
    if link:
        return link
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    return str(meta.get("retry_of") or "")


def compute_accounting(ledger_path, require_nonempty=False):
    """按 op_id 复算台账会计：identified == ok + fail + unaccounted 且 unaccounted == 0。

    重试成功关联：重试 op 的 intent/终态行带 retry_of=<先前失败 op_id>。旧台账无该字段时，
    按同一身份（review_id / 三元组 / 规范化 URL）且终态行更晚的成功 op 推断。
    已被后续成功覆盖的失败计入 fail_resolved，仍未解决的计入 fail_open；op 级 fail 不变。
    """
    rows = _read_rows(ledger_path, strict=True)
    intents = set()
    terminals = {}
    terminal_pos = {}
    retry_of = {}
    identities = {}
    for pos, row in enumerate(rows):
        status = row.get("status")
        if status not in ("intent", "pending", "ok", "fail"):
            continue
        op_id = str(row.get("op_id") or "")
        if not op_id:
            raise ValueError(f"LEDGER_ROW_MISSING_OP_ID: status={status} at={row.get('at')}")
        if status in ("intent", "pending"):
            intents.add(op_id)
        elif op_id not in terminals:
            terminals[op_id] = status
            terminal_pos[op_id] = pos
        link = _row_retry_of(row)
        if link and op_id not in retry_of:
            retry_of[op_id] = link
        keys = identities.setdefault(op_id, [])
        for key in _row_identity_keys(row):
            if key not in keys:
                keys.append(key)
    ok_ops = [op for op in intents if terminals.get(op) == "ok"]
    fail_ops = [op for op in intents if terminals.get(op) == "fail"]
    fail_set = set(fail_ops)
    resolved = set()
    ok_retried = set()
    retry_links = []
    # 1) 显式 retry_of 链：ok -> fail -> fail ...
    for ok_op in ok_ops:
        cur = retry_of.get(ok_op, "")
        seen = set()
        chain = []
        while cur and cur not in seen:
            seen.add(cur)
            if cur not in fail_set:
                break
            chain.append(cur)
            cur = retry_of.get(cur, "")
        if not chain:
            continue
        ok_retried.add(ok_op)
        for fail_op in chain:
            if fail_op in resolved:
                continue
            resolved.add(fail_op)
            retry_links.append({"ok_op_id": ok_op, "retry_of": fail_op, "via": "retry_of"})
    # 2) 旧台账无 retry_of：同身份、终态更晚的成功 op 视为该失败的重试成功
    for fail_op in sorted(fail_ops, key=lambda op: terminal_pos.get(op, 0)):
        if fail_op in resolved:
            continue
        fail_keys = set(identities.get(fail_op, []))
        if not fail_keys:
            continue
        for ok_op in sorted(ok_ops, key=lambda op: terminal_pos.get(op, 0)):
            if terminal_pos.get(ok_op, 0) <= terminal_pos.get(fail_op, 0):
                continue
            if fail_keys & set(identities.get(ok_op, [])):
                resolved.add(fail_op)
                ok_retried.add(ok_op)
                retry_links.append({"ok_op_id": ok_op, "retry_of": fail_op, "via": "identity"})
                break
    ok = len(ok_ops)
    fail = len(fail_ops)
    fail_resolved = len(resolved)
    fail_open = fail - fail_resolved
    unaccounted = len(intents) - ok - fail
    orphans = len(set(terminals) - intents)
    identified = len(intents | set(terminals))
    eq_ok = identified == ok + fail + unaccounted
    zero_ok = unaccounted == 0
    invariants = {
        "identified_equals_ok_plus_fail_plus_unaccounted": eq_ok,
        "unaccounted_is_zero": zero_ok,
        "no_orphan_terminals": orphans == 0,
        "fail_resolved_within_fail": 0 <= fail_resolved <= fail,
        "fail_open_plus_resolved_equals_fail": fail_open + fail_resolved == fail,
        "nonempty_when_required": (not require_nonempty) or identified > 0,
    }
    return {
        "ledger": str(ledger_path),
        "identified": identified, "ok": ok, "fail": fail, "unaccounted": unaccounted,
        "fail_resolved": fail_resolved, "fail_open": fail_open,
        "ok_retried": len(ok_retried), "retry_links": retry_links,
        "orphans": orphans, "invariants": invariants,
        "all_ok": all(invariants.values()),
    }


# ---------------------------------------------------------------------------
# state 读写（失败即关闭；锁目录 + 临时文件 fsync + os.replace）
# ---------------------------------------------------------------------------
def load_state_strict(path):
    if not path:
        raise ValueError("STATE_NOT_CONFIGURED")
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"STATE_MISSING: {p}")
    try:
        state = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"STATE_INVALID_JSON: {exc}") from exc
    if not isinstance(state, dict):
        raise ValueError("STATE_NOT_OBJECT")
    if "imported" in state and not isinstance(state["imported"], dict):
        raise ValueError("STATE_IMPORTED_INVALID")
    return state


@contextlib.contextmanager
def _state_lock(path, timeout=30.0, stale=30.0, poll=0.05):
    lockdir = Path(str(path) + ".lockdir")
    lockdir.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.mkdir(lockdir)
            break
        except FileExistsError:
            try:
                age = time.time() - lockdir.stat().st_mtime
                if age > stale:
                    os.rmdir(lockdir)
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise TimeoutError(f"STATE_LOCK_TIMEOUT: {lockdir}")
            time.sleep(poll)
    try:
        yield
    finally:
        try:
            os.rmdir(lockdir)
        except OSError:
            pass


def _atomic_write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    data = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 判重索引与判重逻辑
# ---------------------------------------------------------------------------
def _index_entry(source, key, status, title="", triple="", body_fp="", review_id=""):
    return {"source": source, "key": key, "status": status, "done": status == "ok",
            "title": title, "triple": triple, "body_fp": body_fp, "review_id": review_id}


def _index_add(index, bucket, key, entry):
    if not key:
        return
    entries = index.setdefault(bucket, {}).setdefault(key, [])
    for existing in entries:
        if existing["key"] == entry["key"] and existing["source"] == entry["source"]:
            return
    entries.append(entry)


def _index_add_entry(index, entry):
    canon = canonical_url(entry["key"])
    _index_add(index, "by_url", canon, entry)
    _index_add(index, "by_triple", entry["triple"], entry)
    _index_add(index, "by_body_fp", entry["body_fp"], entry)
    _index_add(index, "by_state_key", entry["review_id"], entry)
    _index_add(index, "titles", candidate_title_norm(entry["title"]), entry)


def _inventory_key_paths(value):
    """把 inventory_keys 参数归一成路径列表；支持 str（; 或 , 分隔）/ Path / 可迭代。"""
    if not value:
        return []
    if isinstance(value, (str, Path)):
        raw = str(value)
        parts = raw.replace(",", os.pathsep).split(os.pathsep)
        return [Path(p.strip()) for p in parts if p.strip()]
    out = []
    for item in value:
        out.extend(_inventory_key_paths(item))
    return out


def _inventory_index_entries(value):
    """从 IMA inventory 键 jsonl 读取四元组（只读）。

    行格式与 reconcile/ima_keys.jsonl 一致：{"media_id", "title", "quad": {"__biz","mid","idx","sn"}}。
    只收 quad 三元组齐全的行；无 quad 的失败/已删行跳过。作为判重索引第三来源，
    覆盖「已在 IMA、但不在 state.imported / url_ledger」的条目，避免日常增量重复导入。
    """
    entries = []
    for path in _inventory_key_paths(value):
        for row in _read_rows(path):
            quad = row.get("quad") if isinstance(row.get("quad"), dict) else {}
            biz = str(quad.get("__biz") or "").strip()
            mid = str(quad.get("mid") or "").strip()
            idx = str(quad.get("idx") or "").strip()
            if not (biz and mid and idx):
                continue
            media_id = str(row.get("media_id") or "").strip()
            key = media_id or f"ima:{biz}|{mid}|{idx}"
            entries.append(_index_entry("ima_inventory", key, "ok",
                                        str(row.get("title") or ""),
                                        f"{biz}|{mid}|{idx}", "", ""))
    return entries


def build_existing_index(state=None, ledger_dir=None, inventory_keys=None):
    """从 state.imported、url_ledger.jsonl 与 IMA inventory 键建立判重索引（只读）。

    inventory_keys 为可选的 jsonl 路径（或路径列表），每行需含 quad 四元组；
    命中时 hit_source=ima_inventory，同样判 ALREADY_DONE 跳过，不写台账/state。
    """
    index = {"by_triple": {}, "by_body_fp": {}, "by_url": {},
             "by_state_key": {}, "titles": {}}
    imported = state.get("imported", {}) if isinstance(state, dict) else {}
    if not isinstance(imported, dict):
        imported = {}
    for key, value in imported.items():
        value = value if isinstance(value, dict) else {}
        biz, mid, idx, _ = parse_triple(key)
        triple = f"{biz}|{mid}|{idx}" if biz else ""
        review_id = ""
        try:
            query = dict(parse_qsl(urlsplit(key).query, keep_blank_values=True))
            review_id = str(query.get("reviewId") or "")
        except ValueError:
            pass
        entry = _index_entry("state", key, "ok", str(value.get("title") or ""),
                             triple, "", review_id)
        _index_add_entry(index, entry)
    if ledger_dir is not None:
        ledger_rows = _read_rows(Path(ledger_dir) / URL_LEDGER)
        # review B3：intent 行只是「已尝试」，不是「已完成」。按 op_id 读取终态，
        # 只有 ok 终态才能进判重索引；fail 终态的 intent 不得让重试变成永久 duplicate。
        terminals = {}
        for row in ledger_rows:
            status = row.get("status")
            if status not in ("ok", "fail"):
                continue
            op_id = str(row.get("op_id") or "")
            if op_id and op_id not in terminals:
                terminals[op_id] = status
        seen_ok_ops = set()
        for row in ledger_rows:
            if row.get("status") != "ok":
                continue
            op_id = str(row.get("op_id") or "")
            if not op_id or op_id in seen_ok_ops or terminals.get(op_id) != "ok":
                continue
            seen_ok_ops.add(op_id)
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            new_url = str(row.get("new_url") or "")
            canon = canonical_url(new_url)
            triple = str(meta.get("triple") or "")
            if not triple and canon:
                biz, mid, idx, _ = parse_triple(canon)
                triple = f"{biz}|{mid}|{idx}" if biz else ""
            entry = _index_entry("url_ledger", new_url, "ok",
                                 str(meta.get("title") or ""), triple,
                                 str(meta.get("body_fp") or ""),
                                 str(meta.get("review_id") or ""))
            _index_add_entry(index, entry)
    # IMA inventory 来源（可选）：覆盖只在 IMA 里、不在 state/ledger 的条目。
    for entry in _inventory_index_entries(inventory_keys):
        _index_add_entry(index, entry)
    return index


def dedup_check(item, existing_index=None):
    """判重：og:url 三元组 > 正文指纹 > state/台账键；归一化标题只列候选。

    三元组齐全但不同、正文相同 -> 不自动判重，写入并输出候选
    CROSS_SOURCE_SAME_BODY_DIFFERENT_TRIPLE；相似标题 -> 仅候选。
    """
    existing_index = existing_index if isinstance(existing_index, dict) else {}
    if "imported" in existing_index or not any(
            k in existing_index for k in ("by_triple", "by_body_fp", "by_url", "titles")):
        # 兼容直接传入 state 对象（{"imported": {...}}）或空索引
        if isinstance(existing_index.get("imported"), dict):
            existing_index = build_existing_index(existing_index)
    item = item if isinstance(item, dict) else {}
    gate = gate_og_url(item.get("og_url") or item.get("url") or "")
    triple = gate["triple_key"] if gate["ok"] else ""
    body_fp = str(item.get("body_fp") or "")
    if not body_fp and item.get("body"):
        body_fp = body_fingerprint(str(item.get("body")))
    result = {"duplicate": False, "hit_level": "", "hit_key": "", "hit_source": "",
              "reason_code": "", "candidates": [], "gate": gate,
              "triple_key": triple, "body_fp": body_fp}
    seen_candidates = set()

    def bucket(name, key):
        if not key:
            return []
        mapping = existing_index.get(name) or {}
        if not isinstance(mapping, dict):
            return []
        return list(mapping.get(key) or [])

    def mark_duplicate(level, key, entry, default_reason):
        result["duplicate"] = True
        result["hit_level"] = level
        result["hit_key"] = key
        result["hit_source"] = entry.get("source", "")
        result["reason_code"] = "ALREADY_DONE" if entry.get("done") else default_reason
        return result

    def add_candidate(reason_code, level, key, entry):
        token = (reason_code, level, key, entry.get("key"))
        if token in seen_candidates:
            return
        seen_candidates.add(token)
        result["candidates"].append({
            "reason_code": reason_code, "hit_level": level, "hit_key": key,
            "existing_key": entry.get("key", ""), "existing_source": entry.get("source", ""),
            "existing_title": entry.get("title", ""), "existing_triple": entry.get("triple", ""),
            "existing_status": entry.get("status", ""),
        })

    # 1. og:url 三元组优先
    for entry in bucket("by_triple", triple):
        return mark_duplicate("og_triple", triple, entry, "DUP_TRIPLE")
    # 2. 正文指纹（不越级覆盖不同的完整三元组）
    for entry in bucket("by_body_fp", body_fp):
        entry_triple = entry.get("triple") or ""
        if triple and entry_triple and entry_triple != triple:
            add_candidate("CROSS_SOURCE_SAME_BODY_DIFFERENT_TRIPLE",
                          "body_fingerprint", body_fp, entry)
            continue
        if not triple or not entry_triple or entry_triple == triple:
            return mark_duplicate("body_fingerprint", body_fp, entry, "DUP_BODY")
    # 3. state / 台账键（URL 规范化键、review_id 键）
    checked_urls = []
    for field in ("og_url", "url"):
        canon = canonical_url(item.get(field))
        if canon and canon not in checked_urls:
            checked_urls.append(canon)
    for canon in checked_urls:
        for entry in bucket("by_url", canon):
            return mark_duplicate("state_key", canon, entry, "DUP_STATE_KEY")
    review_id = str(item.get("review_id") or "")
    for entry in bucket("by_state_key", review_id):
        return mark_duplicate("state_key", review_id, entry, "DUP_REVIEW_ID")
    # 4. 归一化标题：只列候选，永不自动判重
    norm_title = candidate_title_norm(str(item.get("title") or ""))
    for entry in bucket("titles", norm_title):
        entry_triple = entry.get("triple") or ""
        if triple and entry_triple and triple != entry_triple:
            code = "TITLE_SIMILAR_DIFFERENT_TRIPLE"
        else:
            code = "TITLE_SIMILAR_CANDIDATE"
        add_candidate(code, "normalized_title", norm_title, entry)
    return result


# ---------------------------------------------------------------------------
# 写入网关
# ---------------------------------------------------------------------------
class WriteGateway:
    """统一写入网关：gate -> dedup -> ledger intent -> IMA -> state -> terminal ledger。

    预算：budget 为本次实例允许的 IMA 调用上限（含重试）；used >= budget 立即停。
    若提供 reorg_path，则每次 IMA 调用同时把 daily_used +1（UTC 日滚动，尽力而为，
    仅作观测；预算裁决仍以进程内 used 为准）。
    """

    def __init__(self, ima_call=None, state_path=None, ledger_dir=None, reorg_path=None,
                 actor="gateway", channel_prefix="gateway", budget=None,
                 now_fn=time.time, sleep_fn=time.sleep, max_retries=3, backoff_base=3.0,
                 dry_run=False, api_cjs=None, node=None, kb_id=None, folder_id=None,
                 media_resolver=None, config_path=None, inventory_keys=None):
        self._custom_ima_call = ima_call
        self.inventory_keys = inventory_keys
        self.state_path = Path(state_path) if state_path else None
        self.ledger_dir = Path(ledger_dir) if ledger_dir else DEFAULT_LEDGER_DIR
        self.reorg_path = Path(reorg_path) if reorg_path else None
        self.actor = actor or "gateway"
        self.channel_prefix = channel_prefix or "gateway"
        self.budget = int(budget) if budget is not None else None
        self.now_fn = now_fn
        self.sleep_fn = sleep_fn
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = float(backoff_base)
        self.dry_run = bool(dry_run)
        self.api_cjs = str(api_cjs) if api_cjs else None
        self.node = node
        self.kb_id = kb_id or self._kb_from_config(config_path)
        self.folder_id = folder_id
        self.media_resolver = media_resolver
        self.used = 0
        self.halted_reason = ""
        self.budget_stopped = False
        self._handles = {}
        self._counter = 0
        self._index = None
        self._state_cache = None  # ((path, mtime_ns, size), parsed_state)
        self._fail_index = None   # {身份键: [失败 op_id]}，用于给重试 op 写 retry_of

    # ---- 基础工具 ----
    def _kb_from_config(self, config_path=None):
        path = Path(config_path) if config_path else (REPO_ROOT / "scripts/monitor/config.json")
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            return str((cfg.get("knowledge_base") or {}).get("kb_id") or "") or None
        except (OSError, ValueError):
            return None

    def _now(self):
        return float(self.now_fn())

    def _at(self):
        return int(self._now())

    def _iso_at(self, ts):
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")

    def _iso_now(self):
        return self._iso_at(self._now())

    def _new_op_id(self):
        self._counter += 1
        return f"op-{self._at()}-{os.getpid()}-{self._counter:04d}-{uuid.uuid4().hex[:6]}"

    # 公开最小 helper：供 weread_bounded_slice 等调用方写 pending 与预判重，
    # 避免依赖私有方法（spec #46 code review Feature Envy）。
    def now_iso(self):
        return self._iso_now()

    def new_op_id(self):
        return self._new_op_id()

    def existing_index(self):
        return self._get_index()

    def _channel(self, item=None):
        if isinstance(item, dict) and item.get("channel"):
            return str(item["channel"])
        return self.channel_prefix

    # ---- IMA 调用与重试 / 退避 / 预算 ----
    def _default_ima_call(self, method, body):
        from ima import OpenApi  # lazy import: offline tests never need credentials
        api = self.api_cjs or os.environ.get("IMA_API_CJS")
        if not api:
            raise RuntimeError("IMA_API_CJS is required for online calls; see config/credentials.example.env")
        adapter = OpenApi(api_cjs=api, node=self.node, retries=0)
        try:
            opts_json = adapter.opts_json()
        except Exception:
            opts_json = "{}"  # fake stubs ignore opts; real API will fail closed
        return adapter.raw_call(method, body, opts_json=opts_json)

    def _call_ima(self, method, body):
        if self._custom_ima_call is not None:
            return self._custom_ima_call(method, body)
        return self._default_ima_call(method, body)

    def _classify_response(self, resp, method="", op_id=""):
        if not isinstance(resp, dict):
            return "fail", {"reason_code": "IMA_BAD_RESPONSE",
                            "error": type(resp).__name__}, ""
        if "_err" in resp:
            err = resp.get("_err")
            msg = str(resp.get("_msg") or "")
            if str(err) in {str(c) for c in RATE_LIMIT_CODES}:
                return "retry", None, err
            return "fail", {"reason_code": f"IMA_ERROR_{err}", "error": msg}, err
        if "code" in resp and resp.get("code") is not None:
            code = resp.get("code")
            if str(code) == "0":
                data = resp.get("data")
                payload = data if isinstance(data, dict) else {}
                if method == "openapi/wiki/v1/move_knowledge":
                    self._trace_move_response(resp, op_id)
                return "ok", payload, 0
            if str(code) in {str(c) for c in RATE_LIMIT_CODES}:
                return "retry", None, code
            return "fail", {"reason_code": f"IMA_CODE_{code}",
                            "error": str(resp.get("msg") or "")[:200]}, code
        if method == "openapi/wiki/v1/move_knowledge":
            self._trace_move_response(resp, op_id)
        return "ok", resp, 0

    def _trace_move_response(self, resp, op_id):
        """临时诊断留痕：move_knowledge 成功响应的 data 原文落盘，失败不影响主流程。"""
        try:
            override = os.environ.get("IMA_RESP_TRACE_DIR")
            trace_dir = (Path(override) if override
                         else Path(tempfile.gettempdir()) / "ima-acceptance-20261216" / "resp_trace")
            trace_dir.mkdir(parents=True, exist_ok=True)
            safe_op = re.sub(r"[^A-Za-z0-9_.-]", "_", str(op_id or "no-op"))
            data = resp.get("data") if isinstance(resp, dict) and "data" in resp else resp
            target = trace_dir / f"move_knowledge_{safe_op}_{int(time.time() * 1000)}.json"
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8", newline="\n")
            os.replace(tmp, target)
        except Exception:
            pass

    def _budget_available(self):
        return self.budget is None or self.used < self.budget

    def _bump_reorg_used(self):
        if self.reorg_path is None:
            return
        try:
            state = {}
            if self.reorg_path.is_file():
                state = json.loads(self.reorg_path.read_text(encoding="utf-8"))
                if not isinstance(state, dict):
                    return
            today = time.strftime("%Y-%m-%d", time.gmtime(self._now()))
            if state.get("date") != today:
                state["date"] = today
                state["daily_base"] = 0
                state["daily_used"] = 0
            state["daily_used"] = int(state.get("daily_used") or 0) + 1
            _atomic_write_json(self.reorg_path, state)
        except Exception:
            pass  # 观测字段；失败不影响预算裁决（预算用内存计数）

    def _call_with_retry(self, method, body, op_id=""):
        """返回 (outcome, payload)；outcome in ok|fail|budget|rate_exhausted。"""
        attempt = 0
        while True:
            if not self._budget_available():
                self.budget_stopped = True
                return "budget", {"reason_code": "BUDGET_REACHED",
                                  "error": f"budget={self.budget} used={self.used}"}
            self.used += 1
            self._bump_reorg_used()
            try:
                resp = self._call_ima(method, body)
            except Exception as exc:
                return "fail", {"reason_code": "IMA_CALL_EXCEPTION",
                                "error": f"{type(exc).__name__}: {exc}"}
            kind, payload, code = self._classify_response(resp, method=method, op_id=op_id)
            if kind == "ok":
                return "ok", payload
            if kind == "retry":
                if attempt >= self.max_retries:
                    self.halted_reason = "RATE_LIMIT_RETRY_EXHAUSTED"
                    return "rate_exhausted", {
                        "reason_code": "RATE_LIMIT_RETRY_EXHAUSTED",
                        "error": f"code={code} attempts={attempt + 1}"}
                delay = self.backoff_base * (2 ** attempt)
                self.sleep_fn(delay)
                attempt += 1
                continue
            return "fail", payload

    # ---- 台账 append 与 handle ----
    def _append_url_ledger(self, row, op_id):
        path = self.ledger_dir / URL_LEDGER
        append_jsonl(path, row)
        handle = {"op_id": op_id, "ledger": URL_LEDGER, "path": str(path),
                  "status": row.get("status")}
        self._handles[op_id] = handle
        return handle

    def _append_url_terminal(self, op_id, url, status, reason_code, channel, meta, error=""):
        row = {"at": self._at(), "actor": self.actor, "channel": channel,
               "old_url": "", "new_url": url, "status": status, "op_id": op_id, "seq": 2,
               "reason_code": reason_code, "meta": meta}
        if str(meta.get("retry_of") or ""):
            row["retry_of"] = str(meta["retry_of"])
        if error:
            row["error"] = str(error)[:300]
        if status == "fail":
            self._remember_failed_op(op_id, meta, url)
        append_jsonl(self.ledger_dir / URL_LEDGER, row)

    @staticmethod
    def _identity_keys(review_id, triple, url):
        keys = []
        if review_id:
            keys.append("review_id:" + str(review_id))
        if triple:
            keys.append("triple:" + str(triple))
        canon = canonical_url(str(url or ""))
        if canon:
            keys.append("url:" + canon)
        return keys

    def _get_fail_index(self):
        if self._fail_index is not None:
            return self._fail_index
        fail_index = {}
        rows = _read_rows(self.ledger_dir / URL_LEDGER)
        terminals, order, identities = {}, [], {}
        for row in rows:
            status = row.get("status")
            if status not in ("intent", "pending", "ok", "fail"):
                continue
            op_id = str(row.get("op_id") or "")
            if not op_id:
                continue
            if status in ("ok", "fail") and op_id not in terminals:
                terminals[op_id] = status
                order.append(op_id)
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            keys = identities.setdefault(op_id, [])
            for key in self._identity_keys(str(meta.get("review_id") or ""),
                                           str(meta.get("triple") or ""),
                                           str(row.get("new_url") or "")):
                if key not in keys:
                    keys.append(key)
        for op_id in order:
            if terminals.get(op_id) != "fail":
                continue
            for key in identities.get(op_id, []):
                fail_index.setdefault(key, []).append(op_id)
        self._fail_index = fail_index
        return fail_index

    def _find_retry_source(self, review_id, triple, url):
        # 查找同身份最近一次失败 op_id；没有则返回空串。
        fail_index = self._get_fail_index()
        for key in self._identity_keys(review_id, triple, url):
            hits = fail_index.get(key) or []
            if hits:
                return hits[-1]
        return ""

    def _remember_failed_op(self, op_id, meta, url):
        if self._fail_index is None:
            return
        for key in self._identity_keys(str(meta.get("review_id") or ""),
                                       str(meta.get("triple") or ""), url):
            bucket = self._fail_index.setdefault(key, [])
            if op_id not in bucket:
                bucket.append(op_id)

    def _append_move_ledger(self, row):
        append_jsonl(self.ledger_dir / MOVE_LEDGER, row)

    def _append_move_terminal(self, op_id, old_id, new_id, status, reason_code, channel,
                              meta, error="", extra=None):
        row = {"at": self._at(), "actor": self.actor, "channel": channel,
               "old_media_id": old_id, "new_media_id": new_id, "status": status,
               "op_id": op_id, "seq": 2, "reason_code": reason_code,
               "src_kb": meta.get("src_kb", ""), "src_folder": meta.get("src_folder", ""),
               "dst_kb": meta.get("dst_kb", ""), "dst_folder_id": meta.get("dst_folder_id", ""),
               "title": meta.get("title", ""), "url": meta.get("url", ""),
               "plan_sha": meta.get("plan_sha", "")}
        if error:
            row["error"] = str(error)[:300]
        if extra:
            row.update(extra)
        append_jsonl(self.ledger_dir / MOVE_LEDGER, row)

    @staticmethod
    def _move_entry_trace(payload, old_id):
        """失败留痕：只记录响应键名与截断值，不改变解析口径。"""
        if not isinstance(payload, dict):
            return {"payload_type": type(payload).__name__, "payload_keys": [],
                    "entry_keys": [], "entry": None}
        trace = {"payload_keys": sorted(str(k) for k in payload.keys())}
        entries = payload.get("move_results")
        entry = None
        if isinstance(entries, dict):
            entry = entries.get(old_id)
        elif isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict) and str(
                        item.get("media_id") or item.get("old_media_id") or "") == old_id:
                    entry = item
                    break
        if entry is None and "move_results" not in payload and (
                "ret_code" in payload or "err_msg" in payload):
            entry = payload
        if isinstance(entry, dict):
            trace["entry_keys"] = sorted(str(k) for k in entry.keys())
            trace["entry"] = {
                str(k): (v if v is None or isinstance(v, (int, float, bool)) else str(v)[:200])
                for k, v in entry.items()}
        else:
            trace["entry_keys"] = []
            trace["entry"] = None
            if isinstance(entries, dict):
                trace["move_results_keys"] = [str(k)[:120] for k in list(entries.keys())[:10]]
        return trace

    def _append_mapping(self, row):
        append_jsonl(self.ledger_dir / MAPPING_LEDGER, row)

    def _append_pending(self, item, url, gate):
        rec = {
            "at": self._iso_now(),
            "op_id": self._new_op_id(),
            "old_url": str(url or ""),
            "new_url": "",
            "title": str(item.get("title") or ""),
            "account": str(item.get("account") or ""),
            "status": "pending",
            "reason_code": gate["reason_code"],
            "error_type": str(item.get("error_type") or gate["reason_code"]),
        }
        if item.get("review_id"):
            rec["review_id"] = str(item["review_id"])
        item_date = item.get("item_date") or item.get("date")
        if item_date:
            rec["item_date"] = str(item_date)[:10]
        append_jsonl(self.ledger_dir / PENDING_LEDGER, rec)
        return rec

    # ---- 受保护的 state 写入 ----
    def _handle_valid(self, handle):
        if not isinstance(handle, dict):
            return False
        op_id = handle.get("op_id")
        issued = self._handles.get(op_id)
        if issued is None or issued is not handle:
            return False
        ledger_path = Path(str(handle.get("path") or ""))
        if not ledger_path.is_file():
            return False
        for row in _read_rows(ledger_path):
            if str(row.get("op_id") or "") == str(op_id) and row.get("status") in ("intent", "pending"):
                return True
        return False

    def _mutate_state_with_handle(self, handle, mutate):
        if not self._handle_valid(handle):
            raise LedgerBypassError("STATE_WRITE_WITHOUT_LEDGER_APPEND")
        if self.state_path is None:
            raise ValueError("STATE_NOT_CONFIGURED")
        with _state_lock(self.state_path):
            state = load_state_strict(self.state_path)
            mutate(state)
            _atomic_write_json(self.state_path, state)
            # Our own write is now the newest on-disk version; refresh the
            # parsed-state cache so the next import_item skips re-parsing ~6MB.
            try:
                self._state_cache = (self._state_signature(Path(self.state_path)), state)
            except OSError:
                self._state_cache = None
        return True

    def guarded_state_write(self, handle, mutate):
        """改写 state 的唯一入口：必须传入台账 append 返回的 handle，否则拒绝。"""
        return self._mutate_state_with_handle(handle, mutate)

    # ---- state / 索引缓存 ----
    @staticmethod
    def _state_signature(path):
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)

    def _load_state_cached(self):
        """按 (path, mtime_ns, size) 缓存已解析 state，避免每条重复解析大 JSON。

        文件缺失/损坏仍按原语义抛 ValueError（import_item 转 STATE_UNAVAILABLE）；
        外部进程改动 state 会改变 mtime/size 从而触发重新加载。
        """
        if not self.state_path:
            raise ValueError("STATE_NOT_CONFIGURED")
        p = Path(self.state_path)
        if not p.is_file():
            raise ValueError(f"STATE_MISSING: {p}")
        sig = self._state_signature(p)
        cached = self._state_cache
        if cached is not None and cached[0] == sig:
            return cached[1]
        state = load_state_strict(self.state_path)
        self._state_cache = (self._state_signature(p), state)
        self._index = None  # state changed on disk; rebuild dedup index from it
        return state

    def _get_index(self, state=None):
        if self._index is None:
            if state is None:
                try:
                    state = load_state_strict(self.state_path)
                except ValueError:
                    state = {"imported": {}}
            self._index = build_existing_index(state, self.ledger_dir, self.inventory_keys)
        return self._index

    def _record_index_import(self, url, triple, body_fp, title, review_id, media_id):
        entry = _index_entry("url_ledger", url, "ok", title, triple, body_fp, review_id)
        entry["media_id"] = media_id
        _index_add_entry(self._get_index(), entry)

    # ---- 单条补入 ----
    def import_item(self, item):
        item = dict(item or {})
        title = str(item.get("title") or "").strip()
        account = str(item.get("account") or "").strip()
        review_id = str(item.get("review_id") or "").strip()
        source_url = item.get("og_url") or item.get("url") or ""
        gate = gate_og_url(source_url)
        if not gate["ok"]:
            rec = self._append_pending(item, source_url, gate)
            return {"status": "rejected", "reason_code": gate["reason_code"], "hit_key": "",
                    "hit_level": "", "triple_key": "", "ledger_op_id": rec["op_id"],
                    "pending_ledger": str(self.ledger_dir / PENDING_LEDGER), "candidates": []}
        url = gate["canonical"]
        triple = gate["triple_key"]
        try:
            state = self._load_state_cached()
        except (ValueError, OSError) as exc:
            return {"status": "fail", "reason_code": "STATE_UNAVAILABLE", "hit_key": triple,
                    "error": str(exc)}
        if self.halted_reason:
            return {"status": "fail", "reason_code": self.halted_reason, "hit_key": triple,
                    "error": "gateway halted after rate limit exhaustion"}
        dedup_result = dedup_check(dict(item, og_url=source_url, url=item.get("url") or source_url),
                                   self._get_index(state))
        if dedup_result["duplicate"]:
            return {"status": "duplicate", "reason_code": dedup_result["reason_code"],
                    "hit_key": dedup_result["hit_key"], "hit_level": dedup_result["hit_level"],
                    "hit_source": dedup_result.get("hit_source", ""),
                    "candidates": dedup_result["candidates"], "triple_key": triple}
        candidates = dedup_result["candidates"]
        if not self._budget_available():
            self.budget_stopped = True
            return {"status": "budget_stopped", "reason_code": "BUDGET_REACHED",
                    "hit_key": triple, "candidates": candidates,
                    "used": self.used, "budget": self.budget}
        if self.dry_run:
            return {"status": "dry_run", "reason_code": "DRY_RUN_NO_WRITE", "hit_key": triple,
                    "would_write": {"new_url": url, "triple_key": triple},
                    "candidates": candidates}
        kb = item.get("kb_id") or self.kb_id
        if not kb:
            return {"status": "fail", "reason_code": "KB_ID_MISSING", "hit_key": triple,
                    "error": "knowledge base id required (kb_id / config)"}
        folder = item.get("folder_id") or self.folder_id or kb
        body_fp = dedup_result["body_fp"]
        channel = self._channel(item)
        op_id = self._new_op_id()
        retry_of = self._find_retry_source(review_id, triple, url)
        meta = {"triple": triple, "title": title, "account": account, "body_fp": body_fp,
                "review_id": review_id, "body_algorithm": BODY_ALGORITHM,
                "triple_algorithm": TRIPLE_ALGORITHM, "kb_id": str(kb),
                "folder_id": str(folder)}
        if retry_of:
            meta["retry_of"] = retry_of
        # 付费公开试读可审计标注（spec #46/#47）：只标真值，不改变既有无标注条目的 meta 结构
        if item.get("paywall_marker"):
            meta["paywall_marker"] = True
            paywall_note = str(item.get("paywall_note") or "")
            if paywall_note:
                meta["paywall_note"] = paywall_note
        intent_row = {
            "at": self._at(), "actor": self.actor, "channel": channel,
            "old_url": "", "new_url": url, "status": "intent",
            "op_id": op_id, "seq": 1, "reason_code": "", "meta": meta,
        }
        if retry_of:
            intent_row["retry_of"] = retry_of
        handle = self._append_url_ledger(intent_row, op_id)
        body = {"knowledge_base_id": str(kb), "folder_id": str(folder), "urls": [url]}
        outcome, payload = self._call_with_retry("openapi/wiki/v1/import_urls", body)
        if outcome != "ok":
            reason = payload.get("reason_code", "IMA_IMPORT_FAILED")
            if outcome == "budget":
                self.budget_stopped = True
            self._append_url_terminal(op_id, url, "fail", reason, channel, meta,
                                      payload.get("error", ""))
            return {"status": "budget_stopped" if outcome == "budget" else "fail",
                    "reason_code": reason, "hit_key": triple, "ledger_op_id": op_id,
                    "error": payload.get("error", ""), "candidates": candidates}
        per = self._parse_import_results(payload, url)
        if not self._ret_ok(per.get("ret_code")):
            reason = f"IMA_RET_CODE_{per.get('ret_code')}"
            self._append_url_terminal(op_id, url, "fail", reason, channel, meta,
                                      per.get("err_msg", ""))
            return {"status": "fail", "reason_code": reason, "hit_key": triple,
                    "ledger_op_id": op_id, "error": str(per.get("err_msg") or ""),
                    "candidates": candidates}
        media_id = str(per.get("media_id") or "")
        rec = {"title": title, "account": account, "date": self._iso_now(),
               "source": str(item.get("source") or channel)}
        if review_id:
            rec["review_id"] = review_id
        if item.get("paywall_marker"):
            rec["paywall_marker"] = True
            if meta.get("paywall_note"):
                rec["paywall_note"] = meta["paywall_note"]

        def mutate(state_obj):
            imported = state_obj.setdefault("imported", {})
            imported[url] = rec

        try:
            self._mutate_state_with_handle(handle, mutate)
        except Exception as exc:
            self._append_url_terminal(op_id, url, "fail", "STATE_WRITE_FAILED", channel,
                                      meta, f"{type(exc).__name__}: {exc}")
            return {"status": "fail", "reason_code": "STATE_WRITE_FAILED", "hit_key": triple,
                    "ledger_op_id": op_id, "error": str(exc), "candidates": candidates}
        meta_done = dict(meta, media_id=media_id)
        self._append_url_terminal(op_id, url, "ok", "IMPORTED", channel, meta_done)
        self._record_index_import(url, triple, body_fp, title, review_id, media_id)
        return {"status": "ok", "reason_code": "IMPORTED", "hit_key": triple,
                "hit_level": "og_triple", "media_id": media_id, "url": url,
                "ledger_op_id": op_id, "candidates": candidates}

    @staticmethod
    def _ret_ok(value):
        return value == 0 or str(value) == "0"

    @staticmethod
    def _parse_import_results(payload, url):
        results = payload.get("results")
        if isinstance(results, dict):
            result = results.get(url)
            if result is None:
                for key, value in results.items():
                    if canonical_url(key) == url:
                        result = value
                        break
            if isinstance(result, dict):
                return result
            if result is not None:
                return {"ret_code": None, "err_msg": "MOVE_RESULT_BAD_SHAPE"}
            return {"ret_code": None, "err_msg": "no_result_for_url"}
        if "ret_code" in payload:
            return payload
        return {"ret_code": None, "err_msg": "results_missing"}

    # ---- 迁移搬移 ----
    def move_item(self, item):
        item = dict(item or {})
        old_id = str(item.get("old_media_id") or "")
        src_kb = str(item.get("src_kb") or "")
        dst_kb = str(item.get("dst_kb") or "")
        dst_folder = str(item.get("dst_folder_id") or "")
        if not (old_id and src_kb and dst_kb and dst_folder):
            return {"status": "fail", "reason_code": "MOVE_ARG_MISSING",
                    "old_media_id": old_id, "new_media_id": "",
                    "error": "old_media_id/src_kb/dst_kb/dst_folder_id required"}
        if self.halted_reason:
            return {"status": "fail", "reason_code": self.halted_reason,
                    "old_media_id": old_id, "new_media_id": "",
                    "error": "gateway halted after rate limit exhaustion"}
        if not self._budget_available():
            self.budget_stopped = True
            return {"status": "budget_stopped", "reason_code": "BUDGET_REACHED",
                    "old_media_id": old_id, "new_media_id": "", "error": ""}
        if self.dry_run:
            return {"status": "dry_run", "reason_code": "DRY_RUN_NO_WRITE",
                    "old_media_id": old_id, "new_media_id": "",
                    "would_write": {"old_media_id": old_id, "src_kb": src_kb,
                                    "dst_kb": dst_kb, "dst_folder_id": dst_folder}}
        channel = self._channel(item)
        title = str(item.get("title") or "")
        url = str(item.get("url") or "")
        src_folder = str(item.get("src_folder") or src_kb)
        meta = {"title": title, "url": url, "src_kb": src_kb, "src_folder": src_folder,
                "dst_kb": dst_kb, "dst_folder_id": dst_folder,
                "plan_sha": str(item.get("plan_sha") or "")}
        op_id = self._new_op_id()
        self._append_move_ledger({
            "at": self._at(), "actor": self.actor, "channel": channel,
            "old_media_id": old_id, "new_media_id": "", "status": "intent",
            "op_id": op_id, "seq": 1, "reason_code": "",
            "src_kb": src_kb, "src_folder": src_folder, "dst_kb": dst_kb,
            "dst_folder_id": dst_folder, "title": title, "url": url,
            "plan_sha": meta["plan_sha"],
        })
        body = {"src_knowledge_base_id": src_kb, "dst_knowledge_base_id": dst_kb,
                "dst_folder_id": dst_folder, "infos": [{"media_id": old_id}]}
        per = {"ok": False, "reason_code": "MOVE_FAILED", "error": ""}
        outcome = "fail"
        payload = {}
        rate_rounds = 0
        while True:
            outcome, payload = self._call_with_retry(
                "openapi/wiki/v1/move_knowledge", body, op_id=op_id)
            if outcome != "ok":
                break
            per = self._parse_move_result(payload, old_id)
            if per["ok"] or str(per.get("ret_code")) not in {str(c) for c in RATE_LIMIT_CODES}:
                break
            if rate_rounds >= self.max_retries:
                per = {"ok": False, "ret_code": per.get("ret_code"),
                       "reason_code": "RATE_LIMIT_RETRY_EXHAUSTED",
                       "error": f"move ret_code={per.get('ret_code')} attempts={rate_rounds + 1}"}
                break
            self.sleep_fn(self.backoff_base * (2 ** rate_rounds))
            rate_rounds += 1
        if outcome == "budget":
            self.budget_stopped = True
            self._append_move_terminal(op_id, old_id, "", "fail", "BUDGET_REACHED", channel,
                                       meta, payload.get("error", ""))
            return {"status": "budget_stopped", "old_media_id": old_id, "new_media_id": "",
                    "reason_code": "BUDGET_REACHED", "error": payload.get("error", ""),
                    "ledger_op_id": op_id}
        if outcome != "ok":
            reason = payload.get("reason_code", "MOVE_FAILED")
            self._append_move_terminal(op_id, old_id, "", "fail", reason, channel, meta,
                                       payload.get("error", ""))
            return {"status": "fail", "old_media_id": old_id, "new_media_id": "",
                    "reason_code": reason, "error": payload.get("error", ""),
                    "ledger_op_id": op_id}
        if not per["ok"]:
            reason = per.get("reason_code") or f"MOVE_RET_CODE_{per.get('ret_code')}"
            self._append_move_terminal(
                op_id, old_id, "", "fail", reason, channel, meta, per.get("error", ""),
                extra={"response_trace": self._move_entry_trace(payload, old_id)})
            return {"status": "fail", "old_media_id": old_id, "new_media_id": "",
                    "reason_code": reason, "error": per.get("error", ""),
                    "ledger_op_id": op_id}
        new_id = str(per.get("new_media_id") or "")
        if not new_id and self.media_resolver is not None:
            try:
                new_id = str(self.media_resolver(old_id, item) or "")
            except Exception:
                new_id = ""
        if not new_id:
            # review I4：IMA 已搬但 new_media_id 未解析时不得写 ok 终态，
            # 否则重跑会被误判幂等、old->new 映射永久缺失。保留 fail 终态，
            # 让 resolver 补录 mapping 后重跑可继续。
            reason = "MOVED_NEW_MEDIA_ID_UNRESOLVED"
            error = "move ok without new_media_id; no mapping persisted"
            self._append_move_terminal(
                op_id, old_id, "", "fail", reason, channel, meta, error,
                extra={"response_trace": self._move_entry_trace(payload, old_id)})
            return {"status": "fail", "old_media_id": old_id, "new_media_id": "",
                    "reason_code": reason, "error": error, "hit_key": old_id,
                    "ledger_op_id": op_id}
        self._append_mapping({
            "at": self._at(), "actor": self.actor, "channel": channel,
            "old_media_id": old_id, "new_media_id": new_id, "title": title,
            "src_kb": src_kb, "src_folder": src_folder, "dst_kb": dst_kb,
            "dst_folder_id": dst_folder, "op_id": op_id,
        })
        self._append_move_terminal(op_id, old_id, new_id, "ok", "MOVED", channel, meta)
        return {"status": "ok", "old_media_id": old_id, "new_media_id": new_id,
                "reason_code": "MOVED", "error": "", "hit_key": old_id,
                "ledger_op_id": op_id}

    @staticmethod
    def _parse_move_result(payload, old_id):
        entries = payload.get("move_results")
        entry = None
        if isinstance(entries, dict):
            entry = entries.get(old_id)
        elif isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict) and str(item.get("media_id") or item.get("old_media_id") or "") == old_id:
                    entry = item
                    break
        if entry is None and "move_results" not in payload and (
                "ret_code" in payload or "err_msg" in payload):
            entry = payload
        if not isinstance(entry, dict):
            return {"ok": False, "reason_code": "MOVE_NO_PER_ITEM_RESULT",
                    "error": "missing move_results entry for old media_id"}
        ret_code = entry.get("ret_code")
        if not (ret_code == 0 or str(ret_code) == "0"):
            return {"ok": False, "ret_code": ret_code,
                    "reason_code": f"MOVE_RET_CODE_{ret_code}",
                    "error": str(entry.get("err_msg") or entry.get("msg") or "")}
        new_id = entry.get("new_media_id") or entry.get("media_id_new") or ""
        if not new_id:
            mid = entry.get("media_id")
            if mid and str(mid) != old_id:
                new_id = mid
        return {"ok": True, "new_media_id": str(new_id or ""), "ret_code": 0}

    # ---- state.imported 键改写 ----
    def rewrite_key(self, old_url, new_url, meta=None):
        old = str(old_url or "")
        meta = dict(meta) if isinstance(meta, dict) else {}
        if not old:
            return {"status": "fail", "reason_code": "OLD_URL_MISSING",
                    "old_url": old, "new_url": str(new_url or "")}
        try:
            state = load_state_strict(self.state_path)
        except (ValueError, OSError) as exc:
            return {"status": "fail", "reason_code": "STATE_UNAVAILABLE", "old_url": old,
                    "new_url": str(new_url or ""), "error": str(exc)}
        gate = gate_og_url(new_url)
        if not gate["ok"]:
            return {"status": "rejected", "reason_code": gate["reason_code"], "hit_key": "",
                    "old_url": old, "new_url": str(new_url or "")}
        new_canon = gate["canonical"]
        imported = state.get("imported") or {}
        if old not in imported:
            if new_canon in imported:
                return {"status": "duplicate", "reason_code": "ALREADY_DONE",
                        "hit_key": gate["triple_key"], "old_url": old, "new_url": new_canon}
            return {"status": "fail", "reason_code": "OLD_URL_NOT_IN_STATE",
                    "old_url": old, "new_url": new_canon}
        if old == new_canon:
            return {"status": "duplicate", "reason_code": "ALREADY_DONE",
                    "hit_key": gate["triple_key"], "old_url": old, "new_url": new_canon}
        if self.dry_run:
            return {"status": "dry_run", "reason_code": "DRY_RUN_NO_WRITE",
                    "hit_key": gate["triple_key"], "old_url": old, "new_url": new_canon}
        channel = str(meta.get("channel") or self.channel_prefix or "rewrite_key")
        op_id = self._new_op_id()
        ledger_meta = dict(meta)
        ledger_meta.setdefault("triple", gate["triple_key"])
        handle = self._append_url_ledger({
            "at": self._at(), "actor": self.actor, "channel": channel,
            "old_url": old, "new_url": new_canon, "status": "intent",
            "op_id": op_id, "seq": 1, "reason_code": "", "meta": ledger_meta,
        }, op_id)
        state_fields = meta.get("state_fields") if isinstance(meta.get("state_fields"), dict) else {}

        def mutate(state_obj):
            imp = state_obj.setdefault("imported", {})
            value = imp.pop(old)
            if isinstance(value, dict):
                merged = dict(value)
                for key in STATE_WRITE_META_KEYS:
                    if meta.get(key) is not None:
                        merged[key] = meta[key]
                merged.update(state_fields)
                imp[new_canon] = merged
            else:
                imp[new_canon] = value

        try:
            self._mutate_state_with_handle(handle, mutate)
        except Exception as exc:
            self._append_url_terminal(op_id, new_canon, "fail", "STATE_WRITE_FAILED",
                                      channel, ledger_meta, f"{type(exc).__name__}: {exc}")
            return {"status": "fail", "reason_code": "STATE_WRITE_FAILED", "old_url": old,
                    "new_url": new_canon, "ledger_op_id": op_id, "error": str(exc)}
        self._append_url_terminal(op_id, new_canon, "ok", "KEY_REWRITTEN", channel, ledger_meta)
        self._index = None  # state keys changed; rebuild lazily on next import
        return {"status": "ok", "reason_code": "KEY_REWRITTEN", "hit_key": gate["triple_key"],
                "old_url": old, "new_url": new_canon, "ledger_op_id": op_id}

    # ---- 会计 ----
    def accounting(self, ledger_name=URL_LEDGER):
        return compute_accounting(self.ledger_dir / ledger_name)

    def self_check(self, ledger_name=URL_LEDGER, require_nonempty=False):
        return compute_accounting(self.ledger_dir / ledger_name,
                                  require_nonempty=require_nonempty)["all_ok"]


# ---------------------------------------------------------------------------
# 旧入口退役 helper（薄适配脚本统一引用，避免复制 deprecation 文案）
# ---------------------------------------------------------------------------
def retired_entry(name, replacement="python scripts/tools/write_gateway.py backfill"):
    print(f"DEPRECATED: {name} 已退役（spec #34 / issue #38）：禁止再直接写 IMA 或 state；"
          f"统一改用写入网关 {replacement}", file=sys.stderr)
    return 2


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _load_items(path):
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        data = json.loads(text)
        items = data.get("items") if isinstance(data, dict) else data
    else:
        items = [json.loads(line) for line in text.splitlines() if line.strip()]
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise ValueError("INPUT_ITEMS_INVALID")
    return items


def _status_counts(results):
    counts = {}
    for res in results:
        key = res.get("status", "unknown")
        counts[key] = counts.get(key, 0) + 1
    return counts


def _cli_failure_info(results, id_field, accounting):
    """review I5：CLI 报告顶层输出 failed/reason_codes，供统一分级消费。"""
    failed = []
    for item in results:
        res = item.get("result") or {}
        status = res.get("status", "unknown")
        if status not in ("fail", "budget_stopped"):
            continue
        failed.append({id_field: item.get(id_field, ""),
                       "status": status,
                       "reason_code": res.get("reason_code", "WRITE_FAILED"),
                       "error": res.get("error", "")})
    codes = sorted({row["reason_code"] for row in failed})
    if _num_like(accounting.get("unaccounted")) > 0:
        codes.append("UNACCOUNTED")
    return failed, codes


def _num_like(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _write_report(report, path):
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8", newline="\n")


def _gateway_from_args(args, default_channel):
    return WriteGateway(
        state_path=getattr(args, "state", None),
        ledger_dir=args.ledger_dir,
        reorg_path=getattr(args, "reorg", None),
        actor=getattr(args, "actor", None) or "write_gateway",
        channel_prefix=getattr(args, "channel", None) or default_channel,
        budget=args.budget,
        dry_run=getattr(args, "dry_run", False),
        api_cjs=getattr(args, "api_cjs", None),
        inventory_keys=getattr(args, "inventory_keys", None),
        kb_id=getattr(args, "kb_id", None),
        folder_id=getattr(args, "folder_id", None),
        max_retries=args.max_retries,
        backoff_base=args.backoff_base,
        config_path=str(REPO_ROOT / "scripts/monitor/config.json"),
    )


def _progress_target(args):
    """进度心跳文件：显式 --progress-file 优先，否则由 --report 派生 *.progress.json。"""
    explicit = getattr(args, "progress_file", None)
    if explicit:
        return Path(explicit)
    report = getattr(args, "report", None)
    if report:
        return Path(report).with_suffix(".progress.json")
    return None


def _write_progress(path, payload):
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError:
        pass  # 进度心跳是观测辅助，失败不影响主流程


def _fmt_eta(seconds):
    if seconds is None:
        return "?"
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def cmd_backfill(args):
    started = time.monotonic()
    items = _load_items(args.input)
    progress_path = _progress_target(args)
    print(f"[backfill] start total={len(items)} dry_run={bool(args.dry_run)} "
          f"channel={getattr(args, 'channel', None) or 'weread_backfill'} "
          f"budget={args.budget} progress={progress_path or '-'}", file=sys.stderr, flush=True)
    gw = _gateway_from_args(args, "weread_backfill")
    print(f"[backfill] gateway ready elapsed={time.monotonic() - started:.1f}s", file=sys.stderr, flush=True)
    results = []
    stopped = None
    loop_started = time.monotonic()
    for idx, item in enumerate(items, 1):
        res = gw.import_item(item)
        results.append({"review_id": item.get("review_id", ""), "title": item.get("title", ""),
                        "result": res})
        if res["status"] == "budget_stopped":
            stopped = "budget"
        elif res.get("reason_code") in ("RATE_LIMIT_RETRY_EXHAUSTED", "RATE_LIMIT_HALTED"):
            stopped = "rate_limit"
        elapsed = max(1e-6, time.monotonic() - loop_started)
        counts = _status_counts([r["result"] for r in results])
        remaining = len(items) - idx
        eta = (elapsed / idx) * remaining if remaining > 0 else 0
        prog = {"command": "backfill", "total": len(items), "processed": idx,
                "remaining": remaining, "counts": counts, "calls_made": gw.used,
                "budget": gw.budget, "stopped": stopped,
                "elapsed_sec": round(elapsed, 1),
                "rate_per_min": round(idx / elapsed * 60, 1),
                "eta_sec": round(eta, 1),
                "last_status": res.get("status", "unknown"),
                "last_reason_code": res.get("reason_code", ""),
                "last_review_id": item.get("review_id", ""),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        _write_progress(progress_path, prog)
        print(f"[backfill] {idx}/{len(items)} status={prog['last_status']} "
              f"reason={prog['last_reason_code'] or '-'} counts={json.dumps(counts, ensure_ascii=False)} "
              f"calls={gw.used}/{gw.budget} elapsed={elapsed:.1f}s "
              f"rate={prog['rate_per_min']}/min eta={_fmt_eta(eta)}", file=sys.stderr, flush=True)
        if stopped:
            break
    accounting = gw.accounting(URL_LEDGER)
    failed, reason_codes = _cli_failure_info(results, "review_id", accounting)
    exit_code = 1 if (failed or stopped or reason_codes) else 0
    report = {"command": "backfill", "dry_run": gw.dry_run, "actor": gw.actor,
              "channel": gw.channel_prefix, "input_count": len(items),
              "processed": len(results), "stopped": stopped,
              "calls_made": gw.used, "budget": gw.budget,
              "counts": _status_counts([r["result"] for r in results]),
              "failed": failed, "reason_codes": reason_codes,
              "ok": not exit_code, "results": results, "accounting": accounting}
    _write_report(report, args.report)
    print(json.dumps({"command": "backfill", "counts": report["counts"],
                      "calls_made": gw.used, "stopped": stopped,
                      "failed": failed, "reason_codes": reason_codes,
                      "accounting": {k: accounting[k] for k in
                                     ("identified", "ok", "fail", "unaccounted")}},
                     ensure_ascii=False))
    return exit_code


def cmd_move(args):
    items = _load_items(args.input)
    gw = _gateway_from_args(args, "gateway_move")
    results = []
    stopped = None
    for item in items:
        res = gw.move_item(item)
        results.append({"old_media_id": item.get("old_media_id", ""),
                        "title": item.get("title", ""), "result": res})
        if res["status"] == "budget_stopped":
            stopped = "budget"
            break
        if res.get("reason_code") in ("RATE_LIMIT_RETRY_EXHAUSTED", "RATE_LIMIT_HALTED"):
            stopped = "rate_limit"
            break
    accounting = gw.accounting(MOVE_LEDGER)
    failed, reason_codes = _cli_failure_info(results, "old_media_id", accounting)
    exit_code = 1 if (failed or stopped or reason_codes) else 0
    report = {"command": "move", "dry_run": gw.dry_run, "actor": gw.actor,
              "channel": gw.channel_prefix, "input_count": len(items),
              "processed": len(results), "stopped": stopped,
              "calls_made": gw.used, "budget": gw.budget,
              "counts": _status_counts([r["result"] for r in results]),
              "failed": failed, "reason_codes": reason_codes,
              "ok": not exit_code, "results": results, "accounting": accounting}
    _write_report(report, args.report)
    print(json.dumps({"command": "move", "counts": report["counts"],
                      "calls_made": gw.used, "stopped": stopped,
                      "failed": failed, "reason_codes": reason_codes,
                      "accounting": {k: accounting[k] for k in
                                     ("identified", "ok", "fail", "unaccounted")}},
                     ensure_ascii=False))
    return exit_code


def cmd_rewrite_key(args):
    items = _load_items(args.input)
    gw = _gateway_from_args(args, "rewrite_key")
    results = []
    for item in items:
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else None
        res = gw.rewrite_key(item.get("old_url", ""), item.get("new_url", ""), meta=meta)
        results.append({"old_url": item.get("old_url", ""), "result": res})
    accounting = gw.accounting(URL_LEDGER)
    report = {"command": "rewrite-key", "dry_run": gw.dry_run, "actor": gw.actor,
              "channel": gw.channel_prefix, "input_count": len(items),
              "counts": _status_counts([r["result"] for r in results]),
              "results": results, "accounting": accounting}
    _write_report(report, args.report)
    print(json.dumps({"command": "rewrite-key", "counts": report["counts"],
                      "accounting": {k: accounting[k] for k in
                                     ("identified", "ok", "fail", "unaccounted")}},
                     ensure_ascii=False))
    return 0


def cmd_accounting(args):
    acc = compute_accounting(Path(args.ledger_dir) / args.ledger,
                             require_nonempty=args.require_nonempty)
    print(json.dumps(acc, ensure_ascii=False))
    return 0 if acc["all_ok"] else 1


# ---------------------------------------------------------------------------
# 自检（RED/GREEN 故障注入，不写仓库，仅系统 temp）
# ---------------------------------------------------------------------------
def run_self_test():
    import tempfile

    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")

    try:
        # gate
        upper = URL_A_SELF.replace("mp.weixin.qq.com", "MP.WEIXIN.QQ.COM")
        check("review N3: uppercase host canonicalized to the same state key",
              gate_og_url(upper)["ok"] and canonical_url(upper) == URL_A_SELF)
        check("gate: complete triple ok", gate_og_url(URL_A_SELF)["ok"])
        check("gate: token link rejected",
              gate_og_url("https://mp.weixin.qq.com/s/" + "A" * 60)["reason_code"] == "REJECT_TOKEN_LINK")
        check("gate: short link rejected",
              gate_og_url("https://mp.weixin.qq.com/s/AbCdEf123")["reason_code"] == "REJECT_SHORT_LINK")
        check("gate: missing/non-wechat/incomplete",
              gate_og_url("")["reason_code"] == "OG_URL_MISSING"
              and gate_og_url("https://example.com/s?__biz=a&mid=1&idx=1")["reason_code"]
              == "OG_URL_NOT_WECHAT_ARTICLE"
              and gate_og_url("https://mp.weixin.qq.com/s?__biz=a&mid=1")["reason_code"]
              == "TRIPLE_INCOMPLETE")
        # review B3：fail 终态的 intent 不得进入判重索引，重试必须能再次调 IMA。
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            failed_ledger = tmp / URL_LEDGER
            append_jsonl(failed_ledger, {"at": 1, "actor": "a", "channel": "c",
                                         "old_url": "", "new_url": URL_A_SELF,
                                         "status": "intent", "op_id": "op-fail",
                                         "meta": {"triple": "MzA1MjM0|2247480001|1"}})
            append_jsonl(failed_ledger, {"at": 2, "actor": "a", "channel": "c",
                                         "old_url": "", "new_url": URL_A_SELF,
                                         "status": "fail", "op_id": "op-fail",
                                         "reason_code": "IMA_RET_CODE_12345", "meta": {}})
            failed_index = build_existing_index({}, tmp)
            check("review B3: failed intent excluded from dedup index",
                  not dedup_check({"og_url": URL_A_SELF, "url": URL_A_SELF},
                                  failed_index)["duplicate"])
        # dedup: title only candidate
        index = build_existing_index({"imported": {
            URL_A_SELF: {"title": "标题 A", "date": "2026-12-01"}}})
        dd = dedup_check({"title": "标题 A", "og_url": URL_B_SELF, "url": URL_B_SELF}, index)
        check("dedup: title-similar different triple is not duplicate + candidate",
              (not dd["duplicate"]) and any(c["reason_code"].startswith("TITLE_SIMILAR")
                                             for c in dd["candidates"]))
        index["by_body_fp"]["fp-self"] = [{
            "source": "url_ledger", "key": URL_A_SELF, "status": "ok", "done": True,
            "title": "x", "triple": "MzA1MjM0|2247480001|1", "body_fp": "fp-self",
            "review_id": ""}]
        dd2 = dedup_check({"title": "别的", "og_url": URL_B_SELF, "url": URL_B_SELF,
                           "body_fp": "fp-self"}, index)
        check("dedup: same body different complete triple -> write + candidate",
              (not dd2["duplicate"]) and any(
                  c["reason_code"] == "CROSS_SOURCE_SAME_BODY_DIFFERENT_TRIPLE"
                  for c in dd2["candidates"]))
        # accounting GREEN / RED
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            ledger = tmp / "green.jsonl"
            append_jsonl(ledger, {"at": 1, "actor": "a", "channel": "c", "old_url": "",
                                  "new_url": URL_A_SELF, "status": "intent", "op_id": "op-1"})
            append_jsonl(ledger, {"at": 2, "actor": "a", "channel": "c", "old_url": "",
                                  "new_url": URL_A_SELF, "status": "ok", "op_id": "op-1"})
            append_jsonl(ledger, {"at": 3, "actor": "a", "channel": "c", "old_url": "",
                                  "new_url": URL_B_SELF, "status": "intent", "op_id": "op-2"})
            append_jsonl(ledger, {"at": 4, "actor": "a", "channel": "c", "old_url": "",
                                  "new_url": URL_B_SELF, "status": "fail", "op_id": "op-2"})
            green = compute_accounting(ledger)
            check("accounting GREEN: identified=2 ok=1 fail=1 unaccounted=0",
                  (green["identified"], green["ok"], green["fail"], green["unaccounted"])
                  == (2, 1, 1, 0) and green["all_ok"])
            dangling = tmp / "dangling.jsonl"
            append_jsonl(dangling, {"at": 1, "actor": "a", "channel": "c", "old_url": "",
                                    "new_url": URL_A_SELF, "status": "intent", "op_id": "op-x"})
            red = compute_accounting(dangling)
            check("accounting RED: dangling intent -> unaccounted=1 fails",
                  red["unaccounted"] == 1 and not red["all_ok"])
            orphan = tmp / "orphan.jsonl"
            append_jsonl(orphan, {"at": 1, "actor": "a", "channel": "c", "old_url": "",
                                  "new_url": URL_A_SELF, "status": "ok", "op_id": "op-y"})
            red2 = compute_accounting(orphan)
            check("accounting RED: orphan terminal -> identified invariant fails",
                  not red2["all_ok"])
            corrupt = tmp / "corrupt.jsonl"
            corrupt.write_text("{bad\n", encoding="utf-8")
            try:
                compute_accounting(corrupt)
                corrupt_raised = False
            except ValueError:
                corrupt_raised = True
            check("accounting RED: corrupt ledger line raises", corrupt_raised)
            empty = compute_accounting(tmp / "missing.jsonl", require_nonempty=True)
            check("accounting RED: empty ledger rejected when nonempty required",
                  not empty["all_ok"])
        # bypass + state write guard
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            state_path.write_text(json.dumps({"imported": {}, "marker": 1}), encoding="utf-8")
            before = state_path.read_bytes()
            gw_guard = WriteGateway(state_path=state_path, ledger_dir=tmp / "ledger",
                                    kb_id="kb-self", actor="selftest",
                                    now_fn=lambda: 1790000000.0, sleep_fn=lambda s: None)
            bypass_ok = False
            try:
                gw_guard.guarded_state_write(None, lambda st: st["imported"].update({"x": {}}))
            except LedgerBypassError:
                bypass_ok = True
            check("guard: state write without ledger handle rejected",
                  bypass_ok and state_path.read_bytes() == before)
            # ordering + idempotency + rate limit + budget + rewrite + move with fake IMA
            calls = []
            ledger_path = tmp / "ledger" / URL_LEDGER
            observed = {}

            def fake(method, body):
                calls.append((method, body))
                observed.setdefault("statuses_at_call", []).append(
                    [r.get("status") for r in _read_rows(ledger_path)])
                observed.setdefault("state_at_call", state_path.read_text(encoding="utf-8"))
                if fake.mode == "rate_always":
                    return {"code": 220021, "msg": "rate limited"}
                if method.endswith("import_urls"):
                    return {"code": 0, "data": {"results": {
                        u: {"ret_code": 0, "media_id": "m-%d" % len(calls)}
                        for u in body["urls"]}}}
                if method.endswith("move_knowledge"):
                    old = body["infos"][0]["media_id"]
                    return {"code": 0, "data": {"move_results": {
                        old: {"ret_code": 0, "err_msg": "", "new_media_id": "new-" + old}}}}
                return {"code": 0, "data": {}}

            fake.mode = "ok"
            gw = WriteGateway(ima_call=fake, state_path=state_path,
                              ledger_dir=tmp / "ledger", kb_id="kb-self", actor="selftest",
                              now_fn=lambda: 1790000000.0, sleep_fn=lambda s: None)
            item = {"title": "自检文", "account": "acc", "og_url": URL_A_SELF,
                    "url": URL_A_SELF, "review_id": "rv-self"}
            res = gw.import_item(item)
            rows = _read_rows(ledger_path)
            check("ordering: intent ledger row exists and state untouched at IMA call",
                  res["status"] == "ok"
                  and observed["statuses_at_call"][0] == ["intent"]
                  and URL_A_SELF not in json.loads(observed["state_at_call"])["imported"])
            check("ledger: intent+ok rows share op_id; state updated; accounting green",
                  [r["status"] for r in rows] == ["intent", "ok"]
                  and rows[0]["op_id"] == rows[1]["op_id"]
                  and URL_A_SELF in json.loads(state_path.read_text(encoding="utf-8"))["imported"]
                  and gw.self_check())
            rerun = gw.import_item(item)
            check("idempotent: rerun is duplicate ALREADY_DONE without second IMA call",
                  rerun["status"] == "duplicate" and rerun["reason_code"] == "ALREADY_DONE"
                  and len(calls) == 1)
            # rate limit bounded backoff
            sleeps = []
            gw_rate = WriteGateway(ima_call=fake, state_path=state_path,
                                   ledger_dir=tmp / "ledger_rate", kb_id="kb-self",
                                   now_fn=lambda: 1790000000.0,
                                   sleep_fn=lambda s: sleeps.append(s),
                                   max_retries=2, backoff_base=1.0)
            fake.mode = "rate_always"
            before_calls = len(calls)
            rr = gw_rate.import_item({"title": "限流", "og_url": URL_B_SELF,
                                      "url": URL_B_SELF, "review_id": "rv-rate"})
            check("rate limit: bounded retries with exponential backoff",
                  rr["status"] == "fail"
                  and rr["reason_code"] == "RATE_LIMIT_RETRY_EXHAUSTED"
                  and len(calls) - before_calls == 3 and sleeps == [1.0, 2.0]
                  and gw_rate.self_check())
            # budget
            fake.mode = "ok"
            gw_budget = WriteGateway(ima_call=fake, state_path=state_path,
                                     ledger_dir=tmp / "ledger_budget", kb_id="kb-self",
                                     now_fn=lambda: 1790000000.0, sleep_fn=lambda s: None,
                                     budget=1)
            b1 = gw_budget.import_item({"title": "预算1", "og_url": URL_C_SELF,
                                        "url": URL_C_SELF, "review_id": "rv-b1"})
            b2 = gw_budget.import_item({"title": "预算2", "og_url": URL_D_SELF,
                                        "url": URL_D_SELF, "review_id": "rv-b2"})
            check("budget: stops immediately at cap",
                  b1["status"] == "ok" and b2["status"] == "budget_stopped"
                  and gw_budget.used == 1 and gw_budget.self_check())
            # move
            gw_move = WriteGateway(ima_call=fake, state_path=state_path,
                                   ledger_dir=tmp / "ledger_move", kb_id="kb-self",
                                   now_fn=lambda: 1790000000.0, sleep_fn=lambda s: None)
            mv = gw_move.move_item({"old_media_id": "old-s", "title": "搬",
                                    "src_kb": "a", "dst_kb": "b", "dst_folder_id": "f"})
            mv_rows = _read_rows(tmp / "ledger_move" / MOVE_LEDGER)
            mapping = _read_rows(tmp / "ledger_move" / MAPPING_LEDGER)
            check("move: per-item result parsed, intent->ok ledger, mapping persisted",
                  mv["status"] == "ok" and mv["new_media_id"] == "new-old-s"
                  and [r["status"] for r in mv_rows] == ["intent", "ok"]
                  and len(mapping) == 1 and gw_move.self_check(MOVE_LEDGER))
            # review I5：CLI 失败在顶层暴露 failed/reason_codes。
            cli_failed, cli_codes = _cli_failure_info(
                [{"review_id": "rv-x", "result": {"status": "fail",
                                                  "reason_code": "IMA_RET_CODE_1"}}],
                "review_id", {"unaccounted": 0})
            check("review I5: CLI failure surfaced at top level",
                  len(cli_failed) == 1 and cli_codes == ["IMA_RET_CODE_1"])
    except Exception as exc:  # pragma: no cover - surfaced as RED self-test
        checks.append(("self-test exception", False))
        print(f"[FAIL] unexpected exception: {type(exc).__name__}: {exc}")

    failed = [name for name, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAIL：{len(failed)}/{len(checks)} 项失败", file=sys.stderr)
        for name in failed:
            print(f"  FAILED: {name}", file=sys.stderr)
        return 1
    print(f"SELFTEST PASS ({len(checks)} checks)")
    return 0


URL_A_SELF = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480001&idx=1&sn=aaa111"
URL_B_SELF = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480002&idx=1&sn=bbb222"
URL_C_SELF = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480003&idx=1&sn=ccc333"
URL_D_SELF = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480004&idx=1&sn=ddd444"


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true",
                        help="RED/GREEN 故障注入自检（系统临时目录，不写仓库）")
    sub = parser.add_subparsers(dest="command")

    def common_gateway(p, with_state=True, with_reorg=False):
        if with_state:
            p.add_argument("--state", required=True, help="state.json 路径（失败即关闭）")
        if with_reorg:
            p.add_argument("--reorg", default=None, help="reorg state（daily_used 观测，可选）")
        p.add_argument("--ledger-dir", default=str(DEFAULT_LEDGER_DIR))
        p.add_argument("--api-cjs", default=None, help="IMA node adapter / 测试桩 .cjs")
        p.add_argument("--actor", default="write_gateway")
        p.add_argument("--channel", default=None)
        p.add_argument("--budget", type=int, default=None, help="本次实例 IMA 调用上限")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--report", default=None)
        p.add_argument("--max-retries", type=int, default=3)
        p.add_argument("--backoff-base", type=float, default=3.0)
        p.add_argument("--inventory-keys", default=None,
                       help="IMA inventory 键 jsonl（含 quad，判重索引第三来源；; 或 , 分隔多路径）")

    p = sub.add_parser("backfill", help="经网关补入 URL 条目（先门禁，后写台账/IMA/state）")
    p.add_argument("--input", required=True)
    common_gateway(p)
    p.add_argument("--kb-id", default=None)
    p.add_argument("--folder-id", default=None)
    p.add_argument("--progress-file", default=None,
                   help="进度心跳 JSON 路径（默认从 --report 派生 *.progress.json；stderr 始终逐条输出）")

    p = sub.add_parser("move", help="经网关搬移 IMA 条目（move ledger + media_id mapping）")
    p.add_argument("--input", required=True)
    common_gateway(p, with_state=False, with_reorg=True)

    p = sub.add_parser("rewrite-key", help="经网关改写 state.imported 键（先台账后 state）")
    p.add_argument("--input", required=True)
    common_gateway(p)

    p = sub.add_parser("accounting", help="复算台账会计不变量")
    p.add_argument("--ledger-dir", required=True)
    p.add_argument("--ledger", default=URL_LEDGER)
    p.add_argument("--require-nonempty", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.self_test:
        return run_self_test()
    if not args.command:
        build_parser().print_help()
        return 2
    try:
        if args.command == "backfill":
            return cmd_backfill(args)
        if args.command == "move":
            return cmd_move(args)
        if args.command == "rewrite-key":
            return cmd_rewrite_key(args)
        if args.command == "accounting":
            return cmd_accounting(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"WRITE_GATEWAY_FAIL: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
