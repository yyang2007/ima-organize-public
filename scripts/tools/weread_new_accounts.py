#!/usr/bin/env python3
"""发现微信读书书架新增公众号（只读），供日任务阶段 0 自动发现新号使用。

事实源：微信读书 web 域 `/web/shelf/sync` 的 books（bookId 以 MP_WXS_ 开头）。
与 `config.json` 的 accounts 和 `we-mp-rss` db.db 的 feeds 做差集，只增不删：
书架里已不在的号不会触发 config/feeds 反向删除（ADR-0006 单向性不变量）。

reviewId 不能从 db.db articles.id 截断后的 `_WR...` 后缀构造，必须从
`/web/mp/articles` 的 reviewId（aid）取得；本模块提供 aid 索引与解析函数。
"""
import argparse
import json
import sys
from pathlib import Path

MP_PREFIX = "MP_WXS_"


def parse_shelf_books(books):
    """从 /web/shelf/sync 的 books 提取 {mp_id: title}。"""
    out = {}
    for b in books or []:
        if not isinstance(b, dict):
            continue
        bid = str(b.get("bookId") or "")
        if bid.startswith(MP_PREFIX):
            out[bid] = str(b.get("title") or "")
    return out


def diff_accounts(shelf_mps, feed_ids, config_names):
    """按 Q9 计算新增号；只增不删，返回 (新号清单, 仅缺 config 的号)。"""
    feed_ids = set(feed_ids or ())
    config_names = set(config_names or ())
    new = [{"mp_id": mid, "mp_name": title, "in_config": title in config_names}
           for mid, title in sorted(shelf_mps.items()) if mid not in feed_ids]
    config_only = [{"mp_id": mid, "mp_name": title}
                   for mid, title in sorted(shelf_mps.items())
                   if mid in feed_ids and title not in config_names]
    return new, config_only


def aid_index_from_rows(rows):
    """从只读枚举产物（含 mp_id 与 articles[{aid, title}]）建 (mp_id, title) -> aid。"""
    index = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("mp_id") or "")
        for art in row.get("articles") or []:
            if isinstance(art, dict) and art.get("aid"):
                index.setdefault((mid, str(art.get("title") or "")), str(art["aid"]))
    return index


def resolve_review_id(mp_id, title, aid_map=None, baseline=None):
    """解析完整 reviewId；拒绝从 db.db 截断后的 article.id 构造。"""
    if aid_map:
        aid = aid_map.get((mp_id, title))
        if aid:
            return str(aid)
    if baseline:
        rid = baseline.get((mp_id, title)) or baseline.get(title) or baseline.get((title,))
        if rid:
            return str(rid)
    return ""


def load_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--shelf-json", required=True, help="含 books 列表的 JSON（离线只读输入）")
    ap.add_argument("--config-json", required=True, help="monitor/config.json")
    ap.add_argument("--feeds-json", required=True, help="JSON 数组或每行一个 mp_id 的 feeds 清单")
    ap.add_argument("--out", default=None, help="输出新号清单 JSON；缺省打印到 stdout")
    args = ap.parse_args(argv)

    shelf = json.loads(Path(args.shelf_json).read_text(encoding="utf-8"))
    cfg = json.loads(Path(args.config_json).read_text(encoding="utf-8"))
    names = {a.get("name") or a.get("mp_name") for a in cfg.get("accounts", [])}
    feeds = args.feeds_json
    if Path(feeds).exists():
        text = Path(feeds).read_text(encoding="utf-8").strip()
        if text.startswith("["):
            feed_ids = json.loads(text)
        else:
            feed_ids = [line.strip() for line in text.splitlines() if line.strip()]
    else:
        feed_ids = []
    new, config_only = diff_accounts(parse_shelf_books(shelf.get("books")), feed_ids, names)
    result = {"new_accounts": new, "config_only": config_only}
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
