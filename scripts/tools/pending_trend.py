#!/usr/bin/env python3
"""ADR-001 灰度期趋势汇总：判断 pending 占比是否够低，能否前移为写前拦截。

只读。数据源：_automation_runs/ledger/pending_urls.jsonl

判定条件（写死在 docs/adr/0002-og-url-before-import.md）：
  连续观测 >=3 天，且每天的 pending / (resolved + pending) < 20%，
  且无规模性 skey_expired  → 可前移为写入前拦截。

规模性 skey_expired 定义为：任一天 skey_expired >= 当日解析总数的 10%，
因为那是凭证问题，不是源站问题，前移后会导致大面积误拦。

用法：
  python scripts/tools/pending_trend.py
  python scripts/tools/pending_trend.py --since 2026-12-12
  python scripts/tools/pending_trend.py --json
"""
import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(r"<repo_root>")
MONITOR = Path(r"<session_dir>\monitor")
STATE = MONITOR / "state.json"
LEDGER = ROOT / "_automation_runs" / "ledger" / "pending_urls.jsonl"
MIN_DAYS = 3
PENDING_MAX = 0.20
SKEY_MAX = 0.10


def read_ledger():
    """同一 old_url 多次出现时取最后一条（append-only，后者覆盖）。"""
    if not LEDGER.exists():
        return {}
    out = {}
    for line in LEDGER.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("old_url"):
            out[r["old_url"]] = r
    return out


def load_item_dates():
    """state.imported 的 URL -> 条目自身日期。用于修正「回填历史条目」造成的时间错位。"""
    if not STATE.exists():
        return {}
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for u, v in (st.get("imported") or {}).items():
        if isinstance(v, dict):
            d = str(v.get("date", ""))[:10]
            if d:
                out[u] = d
    return out


def resolve_day(rec, item_dates):
    """优先用条目自身日期（item_date / state.date），最后才退回记账时间 at。

    为什么必须这样：历史失败条目会用 --since 回填进台账，其 at 是今天，
    若按 at 分组，会把 10 条历史 pending 算成「今日新增」，使 pending 占比虚高，
    三天后必然误判 HOLD。日期的语义必须是「条目哪天入库」，不是「哪天记的账。
    """
    d = str(rec.get("item_date") or "")[:10]
    if d:
        return d, "item_date"
    d = item_dates.get(rec["old_url"], "")
    if d:
        return d, "state"
    return str(rec.get("at", ""))[:10], "at"


def by_day(records, item_dates):
    days = defaultdict(lambda: {"resolved": 0, "pending": 0, "errors": Counter()})
    src_count = Counter()
    for r in records.values():
        day, src = resolve_day(r, item_dates)
        if not day:
            continue
        src_count[src] += 1
        d = days[day]
        st = r.get("status")
        if st == "resolved":
            d["resolved"] += 1
        elif st == "pending":
            d["pending"] += 1
            d["errors"][r.get("error_type") or "unknown"] += 1
    return days, src_count


def load_cutoff():
    """灰度起点 = guards.json 的 token_url_cutoff。早于该日的记录是历史回填基线，
    不参与「连续 N 天」判定——否则 12-09 那天 100% pending 会把门槛永久拉黑。"""
    try:
        g = json.loads((ROOT / "config" / "guards.json").read_text(encoding="utf-8"))
        return str(g.get("token_url_cutoff") or "")[:10]
    except Exception:
        return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="", help="观测起点，默认取 guards.json 的 token_url_cutoff")
    ap.add_argument("--all", action="store_true", help="把灰度起点之前的历史也计入判定（不推荐）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    if not LEDGER.exists():
        print(json.dumps({"error": "ledger_not_found", "path": str(LEDGER)}, ensure_ascii=False))
        return 2

    records = read_ledger()
    item_dates = load_item_dates()
    all_days, src_count = by_day(records, item_dates)

    since = a.since or ("" if a.all else load_cutoff())
    if since:
        days = {k: v for k, v in all_days.items() if k >= since}
        baseline = {k: v for k, v in all_days.items() if k < since}
    else:
        days, baseline = all_days, {}

    if not days:
        print(json.dumps({"error": "no_records", "since": since}, ensure_ascii=False))
        return 0

    rows = []
    for day in sorted(days):
        d = days[day]
        total = d["resolved"] + d["pending"]
        ratio = (d["pending"] / total) if total else 0.0
        skey = d["errors"].get("skey_expired", 0)
        rows.append({
            "date": day,
            "resolved": d["resolved"],
            "pending": d["pending"],
            "total": total,
            "pending_ratio": round(ratio, 4),
            "skey_expired": skey,
            "skey_ratio": round(skey / total, 4) if total else 0.0,
            "errors": dict(d["errors"]),
        })

    # 判定
    enough_days = len(rows) >= MIN_DAYS
    max_ratio = max(r["pending_ratio"] for r in rows)
    any_skey_burst = any(r["skey_ratio"] >= SKEY_MAX for r in rows)
    zero_sample_days = [r["date"] for r in rows if r["total"] == 0]

    if not enough_days:
        verdict = "INSUFFICIENT_DAYS"
        reason = f"仅 {len(rows)} 天数据，需 >= {MIN_DAYS} 天"
    elif any_skey_burst:
        verdict = "BLOCKED_BY_SKEY"
        reason = "存在 skey_expired 突发日，属凭证问题；先修登录态再谈前移"
    elif max_ratio < PENDING_MAX:
        verdict = "GO"
        reason = f"各日 pending 占比最高 {max_ratio:.1%} < {PENDING_MAX:.0%}，可前移为写入前拦截"
    else:
        verdict = "HOLD"
        reason = f"pending 占比最高 {max_ratio:.1%} >= {PENDING_MAX:.0%}，先治理 pending 来源"

    base_rows = []
    for day in sorted(baseline):
        d = baseline[day]
        total = d["resolved"] + d["pending"]
        base_rows.append({"date": day, "resolved": d["resolved"], "pending": d["pending"],
                          "total": total, "errors": dict(d["errors"])})

    if a.json:
        print(json.dumps({"since": since, "days": rows, "baseline_excluded": base_rows,
                          "verdict": verdict, "reason": reason,
                          "date_source": dict(src_count),
                          "thresholds": {"min_days": MIN_DAYS,
                                         "pending_max": PENDING_MAX,
                                         "skey_max": SKEY_MAX}},
                         ensure_ascii=False, indent=1))
        return 0

    print("## ADR-001 灰度趋势\n")
    print("| 日期 | resolved | pending | 合计 | pending 占比 | skey_expired | 主要 error_type |")
    print("|---|---|---|---|---|---|---|")
    for r in rows:
        top = ", ".join(f"{k}×{v}" for k, v in Counter(r["errors"]).most_common(3)) or "—"
        print(f"| {r['date']} | {r['resolved']} | {r['pending']} | {r['total']} "
              f"| {r['pending_ratio']:.0%} | {r['skey_expired']} | {top} |")
    print()
    print(f"**判定：`{verdict}`** — {reason}")
    if zero_sample_days:
        print(f"\n注意：以下日期的 target 为 0，说明当日无新增 token 链，不计入有效样本：{', '.join(zero_sample_days)}")
    if base_rows:
        tot_p = sum(r["pending"] for r in base_rows)
        tot = sum(r["total"] for r in base_rows)
        print(f"\n基线（早于 {since}，不参与判定）：{len(base_rows)} 天 / {tot} 条 / pending {tot_p} 条。"
              f"这批是历史回填，形态上必然高 pending，只作对照。")
    print(f"\n阈值：≥{MIN_DAYS} 天 / pending <{PENDING_MAX:.0%} / 单日 skey_expired <{SKEY_MAX:.0%}")
    if src_count:
        pretty = {"item_date": "台账 item_date", "state": "state.json 反查", "at": "记账时间(兜底)"}
        print("日期来源：" + "，".join(f"{pretty.get(k, k)} {v} 条" for k, v in src_count.items()))
        if src_count.get("at"):
            print("⚠ 有记录只能退回记账时间，其日期不可信，请补齐 item_date。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
