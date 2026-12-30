#!/usr/bin/env python3
"""共享 URL 身份解析（retro #5）：离线可判定短链/伪链键的身份。

背景：state.imported 的键不全是 __biz&mid&idx&sn 长链，约 25% 是
mp.weixin.qq.com/s/<token> 短链、weread reviewId 伪链、file:// 本地条目。
旧的离线对账 quad_from_url 只认四元组，把这些键一律丢弃并计为
state_unparsed_keys，导致 D0 看似有大量"不在 state"（解析虚高）。

本模块提供统一的分类与身份提取，供离线对账复用：
  - classify_key(key) -> (kind, detail)：可判定每个键的类别，不丢弃。
  - identity_of(key)  -> (scheme, value)：稳定身份键，用于"是否已在库"判定。
    long_triple  -> ("triple", "biz|mid|idx")
    mp_short     -> ("canonical", 规范化短链 URL)
    weread_review-> ("review", reviewId 字符串)
    file         -> ("file", 原 file:// 路径)
    other        -> ("canonical"/"raw", 规范化 URL 或原串)

约束：纯 stdlib、离线、只读。canonical_url/parse_triple 复用
build_identity_mirror 的单一实现，不另造规范化逻辑。不联网、不写文件、
不调用 IMA，无法把短链还原成长链（那需要在线跳转），只给稳定身份键。
"""
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_identity_mirror as mirror  # noqa: E402

canonical_url = mirror.canonical_url
parse_triple = mirror.parse_triple

MP_SHORT = "mp_short"
WEREAD_REVIEW = "weread_review"
LONG_TRIPLE = "long_triple"
FILE_LOCAL = "file"
OTHER = "other"

_MP_SHORT_RE = re.compile(r"^/s/[A-Za-z0-9_-]+/?$")


def classify_key(key):
    """返回 (kind, detail dict)。detail 含解析出的字段，不抛异常。"""
    raw = str(key or "").strip()
    if not raw:
        return OTHER, {"raw": raw}
    if raw.lower().startswith("file://"):
        return FILE_LOCAL, {"raw": raw}
    canon = canonical_url(raw)
    if not canon:
        return OTHER, {"raw": raw}
    p = urlsplit(canon)
    query = dict(parse_qsl(p.query, keep_blank_values=True))
    biz, mid, idx, _reason = parse_triple(canon)
    if biz:
        return LONG_TRIPLE, {"canonical": canon,
                             "triple": f"{biz}|{mid}|{idx}"}
    if query.get("reviewId") and p.hostname and "weread" in p.hostname:
        return WEREAD_REVIEW, {"canonical": canon,
                               "review_id": str(query["reviewId"])}
    if p.hostname == "mp.weixin.qq.com" and _MP_SHORT_RE.match(p.path):
        return MP_SHORT, {"canonical": canon, "token": p.path.rstrip("/").rsplit("/", 1)[-1]}
    return OTHER, {"canonical": canon, "raw": raw}


def identity_of(key):
    """返回 (scheme, value)。scheme ∈ triple/canonical/review/file/raw；空键返回 ("","")。"""
    kind, detail = classify_key(key)
    if kind == LONG_TRIPLE:
        return "triple", detail["triple"]
    if kind == WEREAD_REVIEW:
        return "review", detail["review_id"]
    if kind == MP_SHORT:
        return "canonical", detail["canonical"]
    if kind == FILE_LOCAL:
        return "file", detail["raw"]
    if detail.get("canonical"):
        return "canonical", detail["canonical"]
    raw = detail.get("raw", "")
    if not raw:
        return "", ""
    return "raw", raw


def build_identity_index(keys):
    """把一组键按身份建索引，返回 dict[scheme][value] = 出现次数。"""
    index = {}
    for key in keys:
        scheme, value = identity_of(key)
        if not scheme or not value:
            continue
        bucket = index.setdefault(scheme, {})
        bucket[value] = bucket.get(value, 0) + 1
    return index


def classify_counts(keys):
    """返回各类别的键数量 dict，便于对账报告解释 state_unparsed_keys。"""
    counts = {}
    for key in keys:
        kind, _ = classify_key(key)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def self_test():
    """内置断言：覆盖四类键的分类与身份，纯内存，退出码 0/1。"""
    cases = [
        ("https://mp.weixin.qq.com/s?__biz=Biz==&mid=123&idx=1&sn=abc",
         LONG_TRIPLE, ("triple", "Biz==|123|1")),
        ("https://mp.weixin.qq.com/s/AbC123_-xyz", MP_SHORT, ("canonical", "https://mp.weixin.qq.com/s/AbC123_-xyz")),
        ("https://weread.qq.com/web/mp/content?reviewId=MP_WXS_1_WRabc", WEREAD_REVIEW, ("review", "MP_WXS_1_WRabc")),
        ("file://D:/data/a.md", FILE_LOCAL, ("file", "file://D:/data/a.md")),
        ("", OTHER, ("", "")),
        ("not a url", OTHER, ("raw", "not a url")),
    ]
    ok = True
    for key, want_kind, want_identity in cases:
        kind, _ = classify_key(key)
        ident = identity_of(key)
        good = (kind == want_kind and ident == want_identity)
        ok = ok and good
        print(f"[{'PASS' if good else 'FAIL'}] {kind} {key[:40]!r} -> {ident}")
    print(f"SELFTEST {'PASS' if ok else 'FAIL'} ({sum(1 for _ in cases)} cases)")
    return 0 if ok else 1


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        raise SystemExit(self_test())
    ap.print_help()
