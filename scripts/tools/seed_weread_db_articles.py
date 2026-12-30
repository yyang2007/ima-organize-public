#!/usr/bin/env python3
"""从 new_account_articles.jsonl 本地清单种子化 db.db 待处理行（去掉 /web/mp/articles 回填）。

背景：2026-12-26 实证 /web/mp/articles 是风控面（-2041），而剩余新号在本地
清单里已有完整 aid/title/link；后续切片只需 /web/mp/content。本脚本把清单写成
db.db articles 的 has_content=0 行，id 口径与 we-mp-rss 现有行一致：
``{mp_id 去掉 MP_WXS_ 前缀}-{aid}``。

约束：只增不删；按 id 与标题双重幂等跳过已有行；--apply 写前先做 SQLite 备份；
默认 dry-run 只输出计划；不联网、不读凭据。
"""
import argparse
import datetime as _dt
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weread_common as wc  # noqa: E402

# 清单无发布时间；用递减占位值让 publish_time desc 与清单原有顺序一致（1e9=2001-09-09）
PLACEHOLDER_PUBLISH_BASE = 1_000_000_000


def short_mp_id(mp_id):
    text = str(mp_id or "")
    return text[len("MP_WXS_"):] if text.startswith("MP_WXS_") else text


def article_row_id(mp_id, aid):
    return f"{short_mp_id(mp_id)}-{aid}"


def load_articles_by_account(articles_jsonl):
    """返回 {mp_id: [article,...]}；同一账号内按 aid 去重并保持原顺序。"""
    out = {}
    for rec in wc.read_jsonl(articles_jsonl):
        if not isinstance(rec, dict):
            continue
        mid = str(rec.get("mp_id") or "")
        if not mid:
            continue
        seen = set()
        arts = []
        for art in rec.get("articles") or []:
            if not isinstance(art, dict):
                continue
            aid = str(art.get("aid") or "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            arts.append({"aid": aid, "title": str(art.get("title") or ""),
                         "link": str(art.get("link") or "")})
        out[mid] = arts
    return out


def plan_account(conn, mp_id, articles):
    """计算该号待插入行；已有同 id 或同标题一律跳过（只增不删）。"""
    existing = conn.execute(
        "select id, title from articles where mp_id=?", (mp_id,)).fetchall()
    existing_ids = {str(r[0]) for r in existing}
    existing_titles = {str(r[1] or "").strip() for r in existing if str(r[1] or "").strip()}
    total = len(articles)
    rows, skipped = [], {"existing_id": 0, "existing_title": 0}
    for idx, art in enumerate(articles):
        row_id = article_row_id(mp_id, art["aid"])
        title = art["title"].strip()
        if row_id in existing_ids:
            skipped["existing_id"] += 1
            continue
        if title and title in existing_titles:
            skipped["existing_title"] += 1
            continue
        rows.append({
            "id": row_id, "mp_id": mp_id, "title": art["title"],
            "url": art["link"],
            "publish_time": PLACEHOLDER_PUBLISH_BASE - idx,
            "order_idx": idx, "total": total,
        })
    return rows, skipped


def backup_sqlite(db_path, backup_path):
    dst = Path(backup_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(db_path))
    try:
        out = sqlite3.connect(str(dst))
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return dst


def seed_db(db_path, articles_jsonl, mp_ids=None, *, apply=False, backup=None,
            now=None, clock=time.time):
    """种子化写入；返回 {ok, apply, backup, accounts:[...], inserted_total}。"""
    db_path = Path(db_path)
    if not db_path.is_file():
        raise ValueError(f"DB_NOT_FOUND: {db_path}")
    by_account = load_articles_by_account(articles_jsonl)
    selected = list(mp_ids) if mp_ids else sorted(by_account)
    now = float(now if now is not None else clock())
    now_iso = _dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
    now_ms = now * 1000.0
    result = {"ok": True, "apply": bool(apply), "db": str(db_path),
              "backup": "", "accounts": [], "inserted_total": 0,
              "missing_in_file": [], "skipped_existing_total": 0}

    conn = sqlite3.connect(str(db_path), timeout=15)
    try:
        plans = []
        for mid in selected:
            arts = by_account.get(mid)
            if arts is None:
                result["missing_in_file"].append(mid)
                continue
            rows, skipped = plan_account(conn, mid, arts)
            plans.append((mid, rows, skipped))
            result["skipped_existing_total"] += skipped["existing_id"] + skipped["existing_title"]
        if apply:
            backup = backup or db_path.with_name(
                db_path.name + ".bak_seed_" + time.strftime("%Y%m%d_%H%M%S", time.localtime(now)))
            result["backup"] = str(backup_sqlite(db_path, backup))
            for mid, rows, skipped in plans:
                inserted = 0
                for row in rows:
                    cur = conn.execute(
                        "insert into articles (id, mp_id, title, url, status, publish_time, "
                        "create_time, publish_status, publish_type, publish_src, art_type, "
                        "show_type, publish_info, original_check_type, in_profile, "
                        "pre_publish_status, service_type, item_show_type, copyright_stat, "
                        "has_red_packet_cover, created_at, updated_at, updated_at_millis, "
                        "is_read, is_favorite, fix_fail_count, has_content) "
                        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (row["id"], mid, row["title"][:1000], row["url"][:500], 5,
                         int(row["publish_time"]), int(row["publish_time"]), "200",
                         0, 0, 0, 0, "{}", 0, 0, 0, 0, 0, 0, 0,
                         now_iso, int(now), now_ms, 0, 0, 0, 0))
                    inserted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 1
                conn.commit()
                result["inserted_total"] += inserted
                result["accounts"].append({
                    "mp_id": mid, "in_file": len(by_account.get(mid) or []),
                    "to_insert": len(rows), "inserted": inserted,
                    "skipped_existing_id": skipped["existing_id"],
                    "skipped_existing_title": skipped["existing_title"]})
        else:
            for mid, rows, skipped in plans:
                result["accounts"].append({
                    "mp_id": mid, "in_file": len(by_account.get(mid) or []),
                    "to_insert": len(rows), "inserted": 0,
                    "skipped_existing_id": skipped["existing_id"],
                    "skipped_existing_title": skipped["existing_title"]})
    finally:
        conn.close()
    return result


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", required=True, help="we-mp-rss db.db")
    ap.add_argument("--articles-jsonl", required=True, help="new_account_articles.jsonl")
    ap.add_argument("--mp-id", action="append", default=None,
                    help="要种子化的账号；可重复；缺省为清单中全部账号")
    ap.add_argument("--apply", action="store_true", help="实际写入（默认只输出计划）")
    ap.add_argument("--backup", default=None, help="写前 SQLite 备份路径")
    ap.add_argument("--json", action="store_true")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        res = seed_db(args.db, args.articles_jsonl, args.mp_id,
                      apply=args.apply, backup=args.backup)
    except (ValueError, sqlite3.Error, OSError) as exc:
        print(f"SEED_ERROR: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        mode = "APPLIED" if res["apply"] else "DRY_RUN"
        print(f"SEED {mode} accounts={len(res['accounts'])} to_insert="
              f"{sum(a['to_insert'] for a in res['accounts'])} inserted={res['inserted_total']} "
              f"skipped_existing={res['skipped_existing_total']} backup={res['backup'] or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
