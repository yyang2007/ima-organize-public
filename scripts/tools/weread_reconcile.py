#!/usr/bin/env python3
"""三份对账清单与历史存量补齐验收报告（spec #46 / ticket #48）。

只读消费各域事实源并落盘可核对清单（所有路径 CLI/参数注入）：
  ① 01_subscription_diff.json：书架订阅与既有订阅配置的单向差集（只增不删）
  ② 02_weread_coverage.json：微信读书库正文与 og:url 覆盖（按 mp_id/aid 统计）
  ③ 03_ima_alignment.json：IMA 库存与写入台账对齐（unaccounted=0 / ALREADY_DONE）
  + exceptions.jsonl：付费试读、og:url 缺失进 pending、单篇失败/死信、分母不可得等
  + acceptance_report.json：可进入 / 不可进入持续增量固化的明确结论

复用口径：weread_new_accounts.diff_accounts、write_gateway.compute_accounting /
build_existing_index / dedup_check / gate_og_url、check_ima_duplicates.check_duplicates、
enumerate_weread_readonly 的 denominator_unavailable_* 状态。
离线 fixture 的 network_confirmed 恒为 false，绝不把离线结果冒充线上验收。
"""
import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_ima_duplicates as cid  # noqa: E402
import weread_bounded_slice as bs  # noqa: E402
import weread_common as wc  # noqa: E402
import weread_new_accounts as wna  # noqa: E402
import write_gateway as gw  # noqa: E402

SCHEMA_VERSION = "weread-history-acceptance/v1"
CONCLUSION_OK = "可进入持续增量固化"
CONCLUSION_NO = "不可进入持续增量固化"
CONCLUSION_PENDING = "BLOCKED_PENDING_ONLINE_ACCEPTANCE"
DENOM_PREFIX = "denominator_unavailable"


def _dedup_exceptions(rows):
    seen, out = set(), []
    for row in rows:
        key = (row.get("category"), row.get("mp_id"), row.get("review_id"),
               row.get("reason_code"))
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# ① 书架订阅 − 既有订阅配置单向差集（只增不删）
# ---------------------------------------------------------------------------
def build_subscription_diff(*, shelf_json=None, config_json=None, feeds_json=None,
                            new_accounts_json=None, exclude_config=None):
    exclude_cfg = bs.load_exclude_config(exclude_config)
    if shelf_json and config_json:
        shelf = wc.read_json(shelf_json, {}) or {}
        cfg = wc.read_json(config_json, {}) or {}
        names = {a.get("name") or a.get("mp_name") for a in cfg.get("accounts", [])
                 if isinstance(a, dict)}
        feed_ids = wc.read_feeds(feeds_json)
        shelf_mps = wna.parse_shelf_books(shelf.get("books"))
        new, config_only = wna.diff_accounts(shelf_mps, feed_ids, names)
        source = "weread_new_accounts.diff_accounts"
        shelf_total, feeds_total = len(shelf_mps), len(set(feed_ids))
    elif new_accounts_json:
        raw = wc.read_json(new_accounts_json, {}) or {}
        if isinstance(raw, dict):
            rows = raw.get("new_accounts") or []
            shelf_total = int(raw.get("shelf_total") or len(rows))
            feeds_total = int(raw.get("feeds_total") or 0)
        else:
            rows, shelf_total, feeds_total = raw, len(raw), 0
        new = [{"mp_id": str(r.get("mp_id") or ""), "mp_name": str(r.get("mp_name") or ""),
                "in_config": bool(r.get("in_config", False))}
               for r in rows if isinstance(r, dict) and r.get("mp_id")]
        config_only = []
        source = "fixture_new_accounts"
    else:
        raise ValueError("SUBSCRIPTION_INPUTS_MISSING: 需要 shelf/config/feeds 或 new_accounts_json")

    excluded_cfg = bs.load_exclude_config(exclude_config)
    kept, excluded = wc.split_excluded(
        [{"mp_id": row["mp_id"], "mp_name": row.get("mp_name", ""),
          "in_config": row.get("in_config", False),
          "source": row.get("source", "")} for row in new],
        excluded_cfg)
    return {
        "schema_version": SCHEMA_VERSION,
        "only_additive": True,
        "reverse_deletions": [],
        "new_accounts": kept,
        "config_only": config_only,
        "excluded": excluded,
        "source": source,
        "counts": {"shelf_total": shelf_total, "feeds_total": feeds_total,
                   "new_accounts": len(kept), "config_only": len(config_only),
                   "excluded": len(excluded)},
    }


# ---------------------------------------------------------------------------
# ② 微信读书库正文与 og:url 覆盖清单
# ---------------------------------------------------------------------------
def _load_db_articles(db):
    """只读打开 we-mp-rss db.db（mode=ro），绝不写库。"""
    if not db or not Path(db).is_file():
        return []
    con = wc.open_sqlite_ro(db)
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute(
            "select id, mp_id, title, url, status, has_content from articles").fetchall()]
    finally:
        con.close()


def _denominator_unavailable(status_json, explicit=None, exclude_cfg=None):
    status = wc.read_json(status_json, {}) or {}
    accounts = status.get("accounts") or []
    out = {}
    for row in accounts:
        if not isinstance(row, dict):
            continue
        st = str(row.get("status") or "")
        if st.startswith(DENOM_PREFIX) or (
                row.get("complete") is False and ("-2012" in st or "401" in st)):
            mid = str(row.get("account_id") or "")
            out[mid] = {"account_id": mid, "account_name": str(row.get("account_name") or ""),
                        "status": st, "evidence": row.get("evidence") or {},
                        "reason_code": st}
    for item in explicit or []:
        mid = str((item.get("account_id") or item.get("mp_id") or item)
                  if isinstance(item, dict) else item)
        if not mid:
            continue
        st = str((item.get("status") or DENOM_PREFIX + "_explicit")
                 if isinstance(item, dict) else DENOM_PREFIX + "_explicit")
        out.setdefault(mid, {"account_id": mid, "account_name": "", "status": st,
                             "evidence": {}, "reason_code": st})
    excluded_ids = set()
    if exclude_cfg:
        for row in accounts:
            mid = str((row or {}).get("account_id") or "")
            if mid and bs.is_excluded(exclude_cfg, mid, str((row or {}).get("account_name") or "")):
                excluded_ids.add(mid)
    return [dict(v) for _mid, v in sorted(out.items())], sorted(excluded_ids)


def build_coverage_list(*, articles_jsonl=None, og_index_jsonl=None, db=None,
                        content_progress_jsonl=None, account_status_json=None,
                        denominator_unavailable=None, pending=None, dead_letter=None,
                        state=None, ledger_dir=None, exclude_config=None,
                        completion_threshold=1.0):
    """按 (mp_id, aid) 统计正文/og:url 覆盖，分母不可得账号单列且不计入完成率。"""
    articles, denominators = {}, Counter()
    for row in wc.read_jsonl(articles_jsonl):
        mid = str(row.get("mp_id") or "")
        name = str(row.get("mp_name") or "")
        for art in row.get("articles") or []:
            aid = str(art.get("aid") or "")
            if not mid or not aid:
                continue
            articles[(mid, aid)] = {
                "mp_id": mid, "mp_name": name, "review_id": aid,
                "title": str(art.get("title") or ""), "link": str(art.get("link") or ""),
            }
            denominators[mid] += 1

    db_rows = _load_db_articles(db)
    db_by_title = {(str(r.get("mp_id") or ""), str(r.get("title") or "")): r for r in db_rows}
    db_by_url = {gw.mirror.canonical_url(str(r.get("url") or "")): r
                 for r in db_rows if r.get("url")}

    og_by_aid, og_by_title = {}, {}
    for row in wc.read_jsonl(og_index_jsonl):
        aid = str(row.get("aid") or row.get("review_id") or "")
        if aid:
            og_by_aid[aid] = row
        key = (str(row.get("mp_id") or ""), str(row.get("title") or ""))
        if key[0]:
            og_by_title[key] = row

    paywall_reviews, paywall_urls = set(), set()

    def add_paywall(row):
        if row.get("paywall_marker"):
            rid = str(row.get("review_id") or "")
            if rid:
                paywall_reviews.add(rid)
            url = gw.mirror.canonical_url(str(row.get("og_url") or row.get("new_url") or ""))
            if url:
                paywall_urls.add(url)

    for row in wc.read_jsonl(content_progress_jsonl):
        add_paywall(row)
    ledger_rows = wc.read_jsonl(Path(ledger_dir) / gw.URL_LEDGER if ledger_dir else None)
    for row in ledger_rows:
        if row.get("status") == "ok":
            add_paywall(dict(row.get("meta") or {}, new_url=row.get("new_url", ""),
                             og_url=row.get("new_url", "")))
    state_data = wc.read_json(state, {}) or {}
    imported = state_data.get("imported", {}) if isinstance(state_data, dict) else {}
    if isinstance(imported, dict):
        for url, rec in imported.items():
            if isinstance(rec, dict) and rec.get("paywall_marker"):
                paywall_reviews.add(str(rec.get("review_id") or ""))
                paywall_urls.add(gw.mirror.canonical_url(str(url)))

    pending_reviews, pending_urls, pending_rows = set(), {}, wc.read_jsonl(pending)
    for row in pending_rows:
        if str(row.get("status") or "pending") != "pending":
            continue
        rid = str(row.get("review_id") or "")
        if rid:
            pending_reviews.add(rid)
        url = gw.mirror.canonical_url(str(row.get("old_url") or ""))
        if url:
            pending_urls[url] = row

    dead_reviews, dead_titles, dead_rows = set(), set(), wc.read_jsonl(dead_letter)
    for row in dead_rows:
        if str(row.get("status") or "dead_letter") != "dead_letter":
            continue
        rid = str(row.get("review_id") or "")
        if rid:
            dead_reviews.add(rid)
        key = (str(row.get("mp_id") or ""), str(row.get("title") or ""))
        if key[0]:
            dead_titles.add(key)

    excl_cfg = bs.load_exclude_config(exclude_config)
    unavail, excluded_ids = _denominator_unavailable(
        account_status_json, explicit=denominator_unavailable, exclude_cfg=excl_cfg)
    unavail_ids = {x["account_id"] for x in unavail}
    excluded_from_rate = sorted(unavail_ids | set(excluded_ids))

    exceptions = []
    per_account = {}
    counts = Counter()
    excluded_articles = set()

    for (mid, aid), art in sorted(articles.items()):
        if mid in excluded_ids:
            excluded_articles.add(art["review_id"])
            continue
        name = art["mp_name"]
        title, rid = art["title"], art["review_id"]
        link = art["link"]
        og_row = og_by_aid.get(aid) or og_by_title.get((mid, title)) or {}
        db_row = db_by_title.get((mid, title)) or db_by_url.get(gw.mirror.canonical_url(link))
        # og:url 来源优先级：og_index 解析结果 > 微信读书库正文已写回的 url > 发现清单原始 link
        og_raw = str(og_row.get("og_url")
                     or ((db_row or {}).get("url") or "")
                     or link or "")
        gate = gw.gate_og_url(og_raw)
        body_covered = bool(db_row and int(db_row.get("has_content") or 0) == 1)
        og_covered = bool(gate["ok"])
        canon = gate["canonical"] or gw.mirror.canonical_url(link)
        paywall = rid in paywall_reviews or (bool(canon) and canon in paywall_urls)
        pend = pending_rows and (rid in pending_reviews or
                                 (bool(canon) and canon in pending_urls))
        pend_row = pending_urls.get(canon, {}) if canon else {}
        dead = rid in dead_reviews or (mid, title) in dead_titles
        covered = body_covered and og_covered and not pend and not dead
        unavailable = mid in unavail_ids

        acc = per_account.setdefault(mid, {
            "mp_id": mid, "mp_name": name,
            "denominator_available": not unavailable,
            "total": 0, "covered": 0, "uncovered": 0,
            "body_covered": 0, "og_covered": 0, "og_missing": 0,
            "paywall_excerpt": 0, "pending": 0, "dead_letter": 0,
        })
        if unavailable:
            # 分母不可得账号仅单列，不进入完成率统计
            continue
        for k, v in (("total", 1), ("covered", covered), ("uncovered", not covered),
                     ("body_covered", body_covered), ("og_covered", og_covered),
                     ("og_missing", not og_covered), ("paywall_excerpt", paywall),
                     ("pending", bool(pend)), ("dead_letter", dead)):
            acc[k] += int(bool(v))
            counts[k] += int(bool(v))

        base = {"mp_id": mid, "mp_name": name, "review_id": rid, "title": title}
        if paywall:
            exceptions.append(dict(base, category="paywall_excerpt",
                                   reason_code="PAYWALL_EXCERPT_ONLY",
                                   disposition="paywall_excerpt_annotated"))
        if pend and not og_covered:
            exceptions.append(dict(base, category="og_url_missing",
                                   reason_code=str(pend_row.get("reason_code") or
                                                   og_row.get("err") or gate["reason_code"] or
                                                   "OG_URL_MISSING"),
                                   disposition="pending"))
        elif not og_covered:
            exceptions.append(dict(base, category="og_url_missing",
                                   reason_code=str(og_row.get("err") or
                                                   gate["reason_code"] or "OG_URL_MISSING"),
                                   disposition="pending"))
        elif pend:
            exceptions.append(dict(base, category="og_url_missing",
                                   reason_code=str(pend_row.get("reason_code") or
                                                   "PENDING_URL"),
                                   disposition="pending"))
        if dead:
            dead_row = next((r for r in dead_rows
                             if str(r.get("review_id") or "") == rid), {})
            exceptions.append(dict(base, category="article_failed",
                                   reason_code=str(dead_row.get("reason_code") or "DEAD_LETTER"),
                                   disposition="dead_letter"))
        if not covered and og_covered and not pend and not dead:
            exceptions.append(dict(base, category="body_missing",
                                   reason_code="BODY_NOT_FETCHED",
                                   disposition="pending_backfill"))

    for row in unavail:
        exceptions.append({"category": "denominator_unavailable",
                           "mp_id": row["account_id"], "mp_name": row["account_name"],
                           "review_id": "", "title": "",
                           "reason_code": row["reason_code"],
                           "disposition": "excluded_from_completion_rate",
                           "evidence": row.get("evidence") or {}})

    total_known = counts["total"]
    # 分母不可得账号不计入完成率；有效分母为 0 时完成率为 N/A（null），不得算 0.0
    rate = round(counts["covered"] / total_known, 6) if total_known else None
    for acc in per_account.values():
        den = acc["total"]
        acc["completion_rate"] = round(acc["covered"] / den, 6) if den else None
    unavailable_ids = {x["account_id"] for x in unavail}
    unavailable_with_counts = any(
        acc["mp_id"] in unavailable_ids and int(acc.get("total") or 0) > 0
        for acc in per_account.values())
    denom_excluded = (
        unavailable_ids <= set(excluded_from_rate)
        and not unavailable_with_counts
        and sum(int(acc.get("total") or 0) for acc in per_account.values()
                if acc["mp_id"] in unavailable_ids) == 0)
    return {
        "schema_version": SCHEMA_VERSION,
        "articles": len(articles),
        "accounts": [per_account[k] for k in sorted(per_account)],
        "denominator_unavailable_accounts": unavail,
        "denominator_unavailable_excluded": denom_excluded,
        "excluded_from_rate": excluded_from_rate,
        "excluded_articles": sorted(excluded_articles),
        "counts": {
            "known_accounts": len([a for a in per_account.values() if a["denominator_available"]]),
            "denominator_unavailable_accounts": len(unavail),
            "total_known": total_known,
            "effective_denominator": total_known,
            "covered": counts["covered"], "uncovered": counts["uncovered"],
            "body_covered": counts["body_covered"], "og_covered": counts["og_covered"],
            "og_missing": counts["og_missing"], "paywall_excerpt": counts["paywall_excerpt"],
            "pending": counts["pending"], "dead_letter": counts["dead_letter"],
        },
        "completion_rate": rate,
        "completion_rate_display": "N/A" if rate is None else rate,
        "completion_threshold": float(completion_threshold),
        "exceptions": _dedup_exceptions(exceptions),
    }


# ---------------------------------------------------------------------------
# ③ IMA 库存与写入台账对齐清单
# ---------------------------------------------------------------------------
def build_ima_alignment(*, state=None, ledger_dir=None, inventory=None,
                        inventory_keys=None, ledger_name=gw.URL_LEDGER):
    ledger_path = Path(ledger_dir) / ledger_name if ledger_dir else None
    if ledger_path and ledger_path.is_file():
        accounting = gw.compute_accounting(ledger_path)
    else:
        accounting = {"ledger": str(ledger_path or ""), "identified": 0, "ok": 0,
                      "fail": 0, "unaccounted": -1, "orphans": 0,
                      "invariants": {}, "all_ok": False}
    ledger_rows = wc.read_jsonl(ledger_path)
    inv_rows = wc.read_jsonl(inventory)
    key_rows = wc.read_jsonl(inventory_keys)
    if key_rows:
        duplicate_check = cid.check_duplicates(inv_rows, key_rows, max_groups=0)
    else:
        duplicate_check = {"checked_rows": 0, "unique_quads": 0, "duplicate_groups": 0,
                           "extra_rows": 0, "max_groups": 0, "ok": False,
                           "reason_codes": ["IMA_DUPLICATE_INPUT_MISSING"], "samples": []}

    state_data = wc.read_json(state, {}) or {}
    index = gw.build_existing_index(state=state_data, ledger_dir=ledger_dir,
                                    inventory_keys=inventory_keys)
    imported_items = {}
    for row in ledger_rows:
        if row.get("status") != "ok":
            continue
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        url = str(row.get("new_url") or "")
        canon = gw.mirror.canonical_url(url)
        if not canon:
            continue
        imported_items.setdefault(canon, {"og_url": canon, "title": str(meta.get("title") or ""),
                                          "review_id": str(meta.get("review_id") or ""),
                                          "body_fp": str(meta.get("body_fp") or ""),
                                          "media_id": str(meta.get("media_id") or "")})
    if isinstance(state_data.get("imported"), dict):
        for url, rec in state_data["imported"].items():
            canon = gw.mirror.canonical_url(str(url))
            if canon:
                rec = rec if isinstance(rec, dict) else {}
                imported_items.setdefault(canon, {"og_url": canon,
                                                  "title": str(rec.get("title") or ""),
                                                  "review_id": str(rec.get("review_id") or ""),
                                                  "body_fp": "", "media_id": ""})
    verdicts = {}
    non_already_done = []
    for canon, item in sorted(imported_items.items()):
        res = gw.dedup_check(item, index)
        code = res["reason_code"] if res["duplicate"] else "NOT_DUPLICATE"
        verdicts[code] = verdicts.get(code, 0) + 1
        if code != "ALREADY_DONE":
            non_already_done.append({"og_url": canon, "reason_code": code,
                                     "hit_level": res["hit_level"],
                                     "hit_source": res["hit_source"]})
    dup_verdicts = {
        "checked": len(imported_items),
        "ALREADY_DONE": verdicts.get("ALREADY_DONE", 0),
        "other": sum(v for k, v in verdicts.items() if k != "ALREADY_DONE"),
        "reason_codes": verdicts,
        "all_already_done": bool(imported_items) and not non_already_done,
        "non_already_done": non_already_done[:20],
    }
    inv_ids = {str(r.get("media_id") or "") for r in inv_rows if r.get("media_id")}
    ledger_ids = {v["media_id"] for v in imported_items.values() if v["media_id"]}
    both = sorted(inv_ids & ledger_ids)
    ima_only = sorted(inv_ids - ledger_ids)
    ledger_only = sorted(ledger_ids - inv_ids)
    alignment = {
        "inventory_rows": len(inv_rows), "key_rows": len(key_rows),
        "in_ima_and_ledger_count": len(both),
        "in_ima_only_count": len(ima_only), "in_ledger_only_count": len(ledger_only),
        "in_ima_only": ima_only[:50], "in_ledger_only": ledger_only[:50],
    }
    exceptions = []
    for code, count in sorted(verdicts.items()):
        if code != "ALREADY_DONE":
            exceptions.append({"category": "duplicate_verdict", "mp_id": "",
                               "review_id": "", "title": "", "reason_code": code,
                               "disposition": "review_required", "count": count})
    for mid in ima_only[:50]:
        exceptions.append({"category": "ima_only", "mp_id": "", "review_id": "",
                           "title": "", "reason_code": "IMA_NOT_IN_LEDGER",
                           "disposition": "review_required", "media_id": mid})
    for mid in ledger_only[:50]:
        exceptions.append({"category": "ledger_only", "mp_id": "", "review_id": "",
                           "title": "", "reason_code": "LEDGER_NOT_IN_IMA",
                           "disposition": "review_required", "media_id": mid})
    for sample in duplicate_check.get("samples") or []:
        exceptions.append({"category": "ima_duplicate_group", "mp_id": "", "review_id": "",
                           "title": "", "reason_code": "IMA_DUPLICATE_GROUPS",
                           "disposition": "review_required", "sample": sample})
    if accounting.get("unaccounted", 0) != 0:
        exceptions.append({"category": "unaccounted_ledger", "mp_id": "", "review_id": "",
                           "title": "", "reason_code": "UNACCOUNTED_LEDGER",
                           "disposition": "block_acceptance",
                           "count": accounting.get("unaccounted")})
    return {
        "schema_version": SCHEMA_VERSION,
        "accounting": accounting,
        "unaccounted": accounting.get("unaccounted"),
        "duplicate_check": duplicate_check,
        "duplicate_verdicts": dup_verdicts,
        "alignment": alignment,
        "ok": (accounting.get("all_ok") and accounting.get("unaccounted") == 0
               and duplicate_check.get("ok") and dup_verdicts["all_already_done"]),
        "exceptions": _dedup_exceptions(exceptions),
    }


# ---------------------------------------------------------------------------
# 总验收报告
# ---------------------------------------------------------------------------
def build_acceptance(*, subscription_diff, coverage, ima_alignment, exceptions,
                     data_source="offline_fixture", network_confirmed=False,
                     require_network_confirmed=True, offline_checks_ok=True,
                     checks_output=None):
    """显式给出可进入 / 不可进入 / 待线上确认结论与未满足项。

    - 离线/本地事实源绝不标 network_confirmed=true；未确认时不得给出可启用结论，
      无其他阻塞项时结论为 BLOCKED_PENDING_ONLINE_ACCEPTANCE。
    - 分母不可得账号不计入完成率；有效分母为 0 时 completion_rate=null 且以
      NO_EFFECTIVE_DENOMINATOR 拒绝，不得按 0% 判 COMPLETION_RATE_BELOW_THRESHOLD。
    - checks_output 含 FAIL/SKIP/UNVERIFIED 标记时（即便子进程 exit=0）判失败。
    """
    # 离线 fixture / 本地事实源绝不标 true；只有真实在线数据源 + 人工显式确认才可能为 true
    confirmed = bool(network_confirmed) and data_source == "online"
    unmet = []
    acc = ima_alignment["accounting"]
    if acc.get("unaccounted") != 0 or not acc.get("all_ok"):
        unmet.append("UNACCOUNTED_LEDGER")
    if not ima_alignment["duplicate_check"].get("ok"):
        unmet.append(ima_alignment["duplicate_check"].get("reason_codes", ["IMA_DUPLICATE"])[0])
    if not ima_alignment["duplicate_verdicts"]["all_already_done"]:
        unmet.append("DUPLICATE_VERDICT_NOT_ALREADY_DONE")
    if coverage["counts"]["uncovered"] > 0:
        unmet.append("WEREAD_COVERAGE_INCOMPLETE")
    raw_rate = coverage.get("completion_rate")
    threshold = float(coverage["completion_threshold"])
    if raw_rate is None or int(coverage["counts"].get("total_known") or 0) <= 0:
        unmet.append("NO_EFFECTIVE_DENOMINATOR")
    elif float(raw_rate) + 1e-9 < threshold:
        unmet.append("COMPLETION_RATE_BELOW_THRESHOLD")
    denom_excluded = bool(coverage.get("denominator_unavailable_excluded"))
    if not denom_excluded:
        unmet.append("DENOMINATOR_UNAVAILABLE_NOT_EXCLUDED")
    if str(coverage.get("status") or "").upper() in ("UNVERIFIED", "SKIP", "SKIPPED"):
        unmet.append("COVERAGE_UNVERIFIED")
    checks_ok, checks_state = wc.checks_passed(offline_checks_ok, checks_output)
    if checks_state["unverified"]:
        unmet.append("COVERAGE_UNVERIFIED")
    if not checks_ok:
        unmet.append("OFFLINE_CHECKS_FAIL")
    if require_network_confirmed and not confirmed:
        unmet.append("NETWORK_NOT_CONFIRMED")
    unmet = list(dict.fromkeys(unmet))
    if unmet:
        conclusion = CONCLUSION_NO
        can_enter = False
    elif not confirmed:
        conclusion = CONCLUSION_PENDING
        can_enter = False
    else:
        conclusion = CONCLUSION_OK
        can_enter = True
    return {
        "schema_version": SCHEMA_VERSION,
        "conclusion": conclusion,
        "can_enter_continuous_incremental": can_enter,
        "pending_online_acceptance": not confirmed,
        "network_confirmed": confirmed,
        "data_source": data_source,
        "unmet_items": unmet,
        "checks": {
            "one_way_subscription_diff": bool(subscription_diff["only_additive"]
                                              and not subscription_diff["reverse_deletions"]),
            "unaccounted_zero": acc.get("unaccounted") == 0,
            "accounting_all_ok": bool(acc.get("all_ok")),
            "duplicate_groups_zero": ima_alignment["duplicate_check"]["duplicate_groups"] == 0,
            "duplicate_verdicts_all_already_done":
                ima_alignment["duplicate_verdicts"]["all_already_done"],
            "completion_rate": raw_rate,
            "completion_rate_display": "N/A" if raw_rate is None else raw_rate,
            "completion_threshold": threshold,
            "denominator_unavailable_excluded": denom_excluded,
            "empty_denominator_rejected": "NO_EFFECTIVE_DENOMINATOR" in unmet,
            "checks_output_has_fail": checks_state["has_fail"],
            "checks_output_unverified": checks_state["unverified"],
            "exceptions_recorded": len(exceptions or []),
            "offline_checks_ok": bool(offline_checks_ok),
            "checks_ok": checks_ok,
        },
        "counts": {
            "new_accounts": subscription_diff["counts"]["new_accounts"],
            "known_articles": coverage["counts"]["total_known"],
            "covered_articles": coverage["counts"]["covered"],
            "uncovered_articles": coverage["counts"]["uncovered"],
            "denominator_unavailable_accounts":
                coverage["counts"]["denominator_unavailable_accounts"],
            "exceptions": len(exceptions or []),
        },
    }


def run_reconciliation(*, shelf_json=None, config_json=None, feeds_json=None,
                       new_accounts_json=None, exclude_config=None,
                       articles_jsonl=None, og_index_jsonl=None, db=None,
                       content_progress_jsonl=None, account_status_json=None,
                       denominator_unavailable=None, pending=None, dead_letter=None,
                       state=None, ledger_dir=None, inventory=None, inventory_keys=None,
                       out_dir=None, report=None,
                       data_source="offline_fixture", network_confirmed=False,
                       require_network_confirmed=True, offline_checks_ok=True,
                       checks_output=None, completion_threshold=1.0):
    """生成三份对账清单、例外清单与总验收报告（只读业务事实源）。"""
    subscription_diff = build_subscription_diff(
        shelf_json=shelf_json, config_json=config_json, feeds_json=feeds_json,
        new_accounts_json=new_accounts_json, exclude_config=exclude_config)
    coverage = build_coverage_list(
        articles_jsonl=articles_jsonl, og_index_jsonl=og_index_jsonl, db=db,
        content_progress_jsonl=content_progress_jsonl,
        account_status_json=account_status_json,
        denominator_unavailable=denominator_unavailable, pending=pending,
        dead_letter=dead_letter, state=state, ledger_dir=ledger_dir,
        exclude_config=exclude_config, completion_threshold=completion_threshold)
    ima_alignment = build_ima_alignment(
        state=state, ledger_dir=ledger_dir, inventory=inventory,
        inventory_keys=inventory_keys)
    exceptions = _dedup_exceptions(
        list(coverage["exceptions"]) + list(ima_alignment["exceptions"]))
    acceptance = build_acceptance(
        subscription_diff=subscription_diff, coverage=coverage,
        ima_alignment=ima_alignment, exceptions=exceptions,
        data_source=data_source, network_confirmed=network_confirmed,
        require_network_confirmed=require_network_confirmed,
        offline_checks_ok=offline_checks_ok, checks_output=checks_output)
    paths = {}
    if out_dir:
        out = Path(out_dir)
        paths = {
            "subscription_diff": wc.atomic_write_json(out / "01_subscription_diff.json", subscription_diff),
            "coverage": wc.atomic_write_json(out / "02_weread_coverage.json", coverage),
            "ima_alignment": wc.atomic_write_json(out / "03_ima_alignment.json", ima_alignment),
            "exceptions": wc.atomic_write_jsonl(out / "exceptions.jsonl", exceptions),
            "acceptance": wc.atomic_write_json(out / "acceptance_report.json", acceptance),
        }
    if report and Path(report) != paths.get("acceptance"):
        wc.atomic_write_json(report, acceptance)
    return {"subscription_diff": subscription_diff, "coverage": coverage,
            "ima_alignment": ima_alignment, "exceptions": exceptions,
            "acceptance": acceptance, "files": {k: str(v) for k, v in paths.items()},
            "report": str(report) if report else (str(paths.get("acceptance") or ""))}


def self_test():
    """RED/GREEN 故障注入自检（CODING_STANDARDS.md 汇总器自检四类）。

    覆盖：空集合拒绝、计数丢失如实反映、SKIP/UNVERIFIED 判失败、
    子进程 exit=0 但输出含 FAIL 标记仍判失败；另含离线未确认不得判绿。
    """
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] SELFTEST {name}")

    def base():
        sub = {"only_additive": True, "reverse_deletions": [],
               "counts": {"new_accounts": 1}}
        cov = {"completion_rate": 1.0, "completion_threshold": 1.0,
               "denominator_unavailable_excluded": True,
               "counts": {"total_known": 2, "covered": 2, "uncovered": 0,
                          "denominator_unavailable_accounts": 0}}
        align = {"accounting": {"unaccounted": 0, "all_ok": True},
                 "duplicate_check": {"ok": True, "duplicate_groups": 0,
                                     "reason_codes": []},
                 "duplicate_verdicts": {"all_already_done": True}}
        return sub, cov, align

    def accept(sub, cov, align, **kw):
        params = dict(subscription_diff=sub, coverage=cov, ima_alignment=align,
                      exceptions=kw.pop("exceptions", []), data_source="online",
                      network_confirmed=True, require_network_confirmed=True,
                      offline_checks_ok=True)
        params.update(kw)
        return build_acceptance(**params)

    sub, cov, align = base()
    green = accept(sub, cov, align, checks_output="FAIL=0 WARN=0\n[PASS] ok")
    check("GREEN: online + confirmed + 无 FAIL 才可进入",
          green["can_enter_continuous_incremental"]
          and green["conclusion"] == CONCLUSION_OK)

    # 1) 空集合（分母不可得/无有效分母）拒绝，且不得按 0% 失败
    sub, cov, align = base()
    empty_cov = dict(cov, completion_rate=None, completion_rate_display="N/A",
                     counts=dict(cov["counts"], total_known=0, covered=0, uncovered=0))
    empty = accept(sub, empty_cov, align)
    check("FAULT_EMPTY_SET: 有效分母为 0 拒绝且不判 0%",
          (not empty["can_enter_continuous_incremental"])
          and "NO_EFFECTIVE_DENOMINATOR" in empty["unmet_items"]
          and "COMPLETION_RATE_BELOW_THRESHOLD" not in empty["unmet_items"]
          and empty["checks"]["empty_denominator_rejected"] is True)

    # 2) 计数丢失：未覆盖与例外计数必须如实反映
    sub, cov, align = base()
    loss_cov = dict(cov, completion_rate=0.5,
                    counts=dict(cov["counts"], covered=1, uncovered=1))
    lost = accept(sub, loss_cov, align, exceptions=[{"category": "a"}, {"category": "b"}])
    check("FAULT_COUNT_LOSS: uncovered/exceptions 计数如实反映",
          lost["counts"]["uncovered_articles"] == 1
          and lost["counts"]["exceptions"] == 2
          and lost["checks"]["exceptions_recorded"] == 2
          and "WEREAD_COVERAGE_INCOMPLETE" in lost["unmet_items"]
          and "COMPLETION_RATE_BELOW_THRESHOLD" in lost["unmet_items"])

    # 3) SKIP / UNVERIFIED 判失败
    sub, cov, align = base()
    unverified_cov = dict(cov, status="UNVERIFIED")
    skipped = accept(sub, unverified_cov, align, checks_output="[SKIP] CORE_ITEM\n")
    check("FAULT_SKIP_UNVERIFIED: SKIP/UNVERIFIED 判失败",
          (not skipped["can_enter_continuous_incremental"])
          and "OFFLINE_CHECKS_FAIL" in skipped["unmet_items"]
          and "COVERAGE_UNVERIFIED" in skipped["unmet_items"])

    # 4) 子进程 exit=0 但输出含 FAIL 标记 -> 仍判失败
    sub, cov, align = base()
    failed_output = accept(sub, cov, align,
                           checks_output="[FAIL] INJECTED_CHILD_FAIL\nFAIL=1\n")
    check("FAULT_CHILD_FAIL_ZERO_EXIT: 输出含 FAIL 仍判失败",
          (not failed_output["can_enter_continuous_incremental"])
          and failed_output["checks"]["checks_output_has_fail"] is True
          and "OFFLINE_CHECKS_FAIL" in failed_output["unmet_items"])

    # 5) 离线/本地事实源未确认：不得给出可启用结论
    sub, cov, align = base()
    pending = accept(sub, cov, align, data_source="offline_fixture",
                     network_confirmed=False, require_network_confirmed=False)
    check("FAULT_OFFLINE_UNCONFIRMED: 只能待线上确认不得启用",
          (not pending["can_enter_continuous_incremental"])
          and pending["network_confirmed"] is False
          and pending["conclusion"] == CONCLUSION_PENDING)

    failed = [n for n, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAIL: {len(failed)}/{len(checks)}", file=sys.stderr)
        for name in failed:
            print(f"  FAILED: {name}", file=sys.stderr)
        return 1
    print(f"SELFTEST PASS ({len(checks)} checks)")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--shelf-json", default=None, help="/web/shelf/sync 只读快照")
    ap.add_argument("--config-json", default=None, help="monitor/config.json")
    ap.add_argument("--feeds-json", default=None, help="既有 feeds JSON 数组或文本")
    ap.add_argument("--new-accounts-json", default=None, help="离线 fixture 新号清单（可注入）")
    ap.add_argument("--exclude-config", default=str(bs.DEFAULT_EXCLUDE_CONFIG))
    ap.add_argument("--articles-jsonl", default=None, help="new_account_articles.jsonl")
    ap.add_argument("--og-index-jsonl", default=None, help="og_index.jsonl")
    ap.add_argument("--db", default=None, help="we-mp-rss db.db")
    ap.add_argument("--content-progress-jsonl", default=None, help="正文/付费试读进度")
    ap.add_argument("--account-status-json", default=None, help="enumerate_weread_readonly 状态")
    ap.add_argument("--denominator-unavailable-json", default=None,
                    help="额外分母不可得账号清单（JSON 数组）")
    ap.add_argument("--pending", default=None, help="pending_urls.jsonl")
    ap.add_argument("--dead-letter", default=None, help="weread_dead_letter.jsonl")
    ap.add_argument("--state", default=None, help="IMA state.json")
    ap.add_argument("--ledger-dir", default=None, help="台账目录")
    ap.add_argument("--ledger", default=gw.URL_LEDGER)
    ap.add_argument("--inventory", default=None, help="ima_inventory*.jsonl")
    ap.add_argument("--inventory-keys", default=None, help="ima_inventory_keys*.jsonl")
    ap.add_argument("--out-dir", default=None, help="三份对账与例外清单输出目录")
    ap.add_argument("--report", default=None, help="总验收报告路径")
    ap.add_argument("--data-source", choices=("offline_fixture", "local_facts", "online"),
                    default="offline_fixture")
    ap.add_argument("--checks-output", default=None,
                    help="外部检查链输出文本或文件路径；含 FAIL/SKIP/UNVERIFIED 标记判失败")
    ap.add_argument("--self-test", action="store_true",
                    help="RED/GREEN 故障注入自检（不读仓库业务状态）")
    ap.add_argument("--network-confirmed", action="store_true",
                    help="仅真实在线验收由人工显式传入；离线 fixture 强制 false")
    ap.add_argument("--require-network-confirmed", action="store_true", default=True,
                    help="默认要求 online + network_confirmed 才允许给出可进入结论")
    ap.add_argument("--allow-offline-acceptance", dest="require_network_confirmed",
                    action="store_false",
                    help="仅离线演练时放宽网络确认门槛；不得作为线上验收结论")
    ap.add_argument("--offline-checks-ok", action="store_true", default=True,
                    help="离线检查链无 FAIL 时保持默认 true")
    ap.add_argument("--completion-threshold", type=float, default=1.0)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.out_dir:
        ap.error("--out-dir is required unless --self-test")
    checks_output = args.checks_output
    if checks_output and Path(checks_output).is_file():
        checks_output = Path(checks_output).read_text(encoding="utf-8", errors="replace")
    try:
        res = run_reconciliation(
            shelf_json=args.shelf_json, config_json=args.config_json,
            feeds_json=args.feeds_json, new_accounts_json=args.new_accounts_json,
            exclude_config=args.exclude_config, articles_jsonl=args.articles_jsonl,
            og_index_jsonl=args.og_index_jsonl, db=args.db,
            content_progress_jsonl=args.content_progress_jsonl,
            account_status_json=args.account_status_json,
            denominator_unavailable=wc.read_json(args.denominator_unavailable_json, []),
            pending=args.pending, dead_letter=args.dead_letter,
            state=args.state, ledger_dir=args.ledger_dir,
            inventory=args.inventory, inventory_keys=args.inventory_keys,
            out_dir=args.out_dir, report=args.report or str(Path(args.out_dir) / "acceptance_report.json"),
            data_source=args.data_source, network_confirmed=args.network_confirmed,
            require_network_confirmed=args.require_network_confirmed,
            offline_checks_ok=args.offline_checks_ok,
            checks_output=checks_output,
            completion_threshold=args.completion_threshold,
        )
    except (ValueError, OSError) as exc:
        print(f"RECONCILE_ERROR: {exc}", file=sys.stderr)
        return 2
    acc = res["acceptance"]
    print("RECONCILE_SUMMARY " + json.dumps({
        "conclusion": acc["conclusion"], "network_confirmed": acc["network_confirmed"],
        "unmet_items": acc["unmet_items"], "counts": acc["counts"],
        "files": res["files"],
    }, ensure_ascii=False), flush=True)
    return 0 if acc["can_enter_continuous_incremental"] else 1


if __name__ == "__main__":
    sys.exit(main())
