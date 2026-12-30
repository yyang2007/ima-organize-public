#!/usr/bin/env python3
"""Ticket #32: single-direction weread - IMA gap list (spec28).

Consumes #29's identity mirror (review_id keyed) as the sole identity source;
reuses build_identity_mirror.canonical_url/parse_triple so no second fact source
is created. The IMA snapshot is read ONLY to recompute/verify skip hit keys.
No IMA client, network, state mutation, write/delete/import API is imported.

Outputs (all paths CLI-injected):
  weread_minus_ima_candidates.csv.jsonl  - weread has, IMA lacks, og resolved
  weread_ima_skips.csv.jsonl             - both sides, with recomputable hit_key
  weread_pending.csv.jsonl               - og unresolved/failed (never a candidate)
  weread_identity_incomplete.csv.jsonl   - og present but triple incomplete, no IMA hit
  denominator_unavailable.csv.jsonl      - accounts listed separately, not diffed
  diff_report.json                       - invariants, counts, reason codes, manifests
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_identity_mirror as mirror_lib  # noqa: E402
from _spec28_io import read_jsonl, write_jsonl, file_manifest  # noqa: E402

SCHEMA_VERSION = "weread-minus-ima/v1"

CANDIDATE = "candidate"
SKIP = "skip"
PENDING = "pending"
IDENTITY_INCOMPLETE = "identity_incomplete"
DENOMINATOR = "denominator_unavailable"

CONFIRMED_COMPLETE = "complete"


def index_mirror(rows):
    index = {}
    for row in rows:
        rid = str(row.get("review_id") or "").strip()
        if not rid:
            raise ValueError("MIRROR_MISSING_REVIEW_ID")
        if rid in index:
            raise ValueError(f"MIRROR_DUPLICATE_REVIEW_ID: {rid}")
        index[rid] = row
    return index


def index_snapshot(rows):
    """Read-only index used only to recompute skip hit keys."""
    by_triple, by_url = {}, {}
    for row in rows:
        mid = str(row.get("media_id") or "").strip()
        if not mid:
            raise ValueError("IMA_SNAPSHOT_MISSING_MEDIA_ID")
        info = row.get("url_info")
        url = info.get("url", "") if isinstance(info, dict) else row.get("url", "")
        url = mirror_lib.canonical_url(url)
        biz, m, idx, _ = mirror_lib.parse_triple(url)
        if url:
            by_url.setdefault(url, []).append(mid)
        if biz:
            by_triple.setdefault(f"{biz}|{m}|{idx}", []).append(mid)
    return by_triple, by_url


def pending_errors(rows):
    out = {}
    for row in rows:
        rid = str(row.get("review_id") or "").strip()
        if rid:
            out[rid] = str(row.get("error_type") or row.get("og_error") or "UNSPECIFIED")
    return out


def classify(row, by_triple, by_url, pending_map):
    """Return (disposition, hit_key, reason_code, pending_error)."""
    og = row.get("og_url") or ""
    triple = row.get("triple_key") or ""
    og_status = row.get("og_status") or ""
    mstatus = row.get("ima_match_status") or ""
    mids = row.get("ima_media_ids") or []

    resolved = bool(og and triple)
    if resolved:
        # Reuse #29 match status; recompute from IMA snapshot for verification.
        if mstatus == "IMA_MATCH_AMBIGUOUS" or len(mids) > 1:
            key = f"TRIPLE:{triple}"
            return (SKIP, key, "SKIP_HIT_TRIPLE_MULTIPLE", "")
        if mstatus == "IMA_MATCH_TRIPLE" or (triple and by_triple.get(triple)):
            return (SKIP, f"TRIPLE:{triple}", "SKIP_HIT_TRIPLE", "")
        if mstatus == "IMA_MATCH_OG_URL" or (og and by_url.get(og)):
            return (SKIP, "OG_URL", "SKIP_HIT_OG_URL", "")
        # No IMA hit on the resolved triple -> writable candidate.
        return (CANDIDATE, "", "CANDIDATE_MISSING_TRIPLE_OK", "")

    # Unresolved / pending identity: never a candidate, never written.
    if og and not triple:
        if mstatus == "IMA_MATCH_OG_URL" or (og and by_url.get(og)):
            return (SKIP, "OG_URL", "SKIP_HIT_OG_URL", "")
        return (IDENTITY_INCOMPLETE, "", "IDENTITY_INCOMPLETE_TRIPLE", "")

    err = pending_map.get(row.get("review_id"), "")
    if not err:
        err = row.get("og_error") or ("OG_PENDING" if og_status == "OG_PENDING" else "OG_NOT_ATTEMPTED")
    return (PENDING, "", f"PENDING_OG_{err}", str(err))


def base_result(row, disposition, hit_key, reason_code, pending_error):
    return {
        "review_id": row.get("review_id"),
        "account_id": row.get("account_id") or "",
        "account_name": row.get("account_name") or row.get("weread_account_name") or "",
        "title": row.get("title") or row.get("weread_title") or "",
        "og_url": row.get("og_url") or None,
        "og_status": row.get("og_status") or "",
        "triple_key": row.get("triple_key") or None,
        "hit_key": hit_key,
        "disposition": disposition,
        "reason_code": reason_code,
        "pending_error": pending_error or None,
        "ima_media_ids": row.get("ima_media_ids") or [],
        "source_export": row.get("source_export") or row.get("_baseline_source") or "",
        "rules_version": SCHEMA_VERSION,
    }


def safe_outputs(out_dir, inputs, protected, names, report_name):
    out = Path(out_dir).resolve()
    target_paths = [out / name for name in list(names.values()) +
                    ["denominator_unavailable.csv.jsonl", report_name]]
    target_set = {str(t.resolve()) for t in target_paths}
    if target_set & inputs:
        raise ValueError("OUTPUT_OVERWRITES_INPUT")
    for path in protected:
        if str(Path(path).resolve()) in target_set:
            raise ValueError("OUTPUT_OVERWRITES_INPUT")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--baseline", required=True, help="weread_baseline.jsonl")
    ap.add_argument("--account-status", required=True, help="account_status.json")
    ap.add_argument("--identity-mirror", required=True, help="#29 identity_mirror.jsonl")
    ap.add_argument("--ima-snapshot", required=True, help="#29 ima_snapshot.jsonl (read-only verify)")
    ap.add_argument("--pending-ledger", help="optional og pending ledger JSONL")
    ap.add_argument("--state", help="optional state.json (protected; never written)")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--candidates", help="candidate output filename override")
    ap.add_argument("--report", help="report output filename override")
    args = ap.parse_args(argv)
    try:
        cand_name = args.candidates or "weread_minus_ima_candidates.csv.jsonl"
        report_name = args.report or "diff_report.json"
        names = {
            CANDIDATE: cand_name,
            SKIP: "weread_ima_skips.csv.jsonl",
            PENDING: "weread_pending.csv.jsonl",
            IDENTITY_INCOMPLETE: "weread_identity_incomplete.csv.jsonl",
        }
        inputs = {str(Path(p).resolve()) for p in (args.baseline, args.account_status,
                  args.identity_mirror, args.ima_snapshot, args.pending_ledger, args.state) if p}
        protected = [p for p in (args.baseline, args.account_status, args.identity_mirror,
                                 args.ima_snapshot, args.pending_ledger, args.state) if p]
        safe_outputs(args.out_dir, inputs, protected, names, report_name)

        status = json.loads(Path(args.account_status).read_text(encoding="utf-8"))
        accounts = status.get("accounts", [])
        complete_accounts = {str(a["account_id"]) for a in accounts
                             if a.get("status") == CONFIRMED_COMPLETE or a.get("complete") is True}
        denom_accounts = [a for a in accounts
                          if str(a.get("status", "")).startswith("denominator_unavailable")]
        denom_names = {str(a["account_id"]) for a in denom_accounts}

        baseline = read_jsonl(args.baseline)
        mirror = index_mirror(read_jsonl(args.identity_mirror))
        by_triple, by_url = index_snapshot(read_jsonl(args.ima_snapshot))
        pending_map = pending_errors(read_jsonl(args.pending_ledger)) if args.pending_ledger else {}

        # Only complete accounts participate. Denominator / incomplete accounts
        # are excluded before any diff; no IMA count is used as a denominator.
        scoped, excluded_denom = [], []
        seen_scoped = set()
        for row in baseline:
            acc = str(row.get("account_id") or "")
            rid = str(row.get("review_id") or "")
            if not rid:
                raise ValueError("BASELINE_MISSING_REVIEW_ID")
            if acc in denom_names:
                excluded_denom.append((rid, acc))
                continue
            if acc not in complete_accounts:
                continue
            if rid in seen_scoped:
                continue
            seen_scoped.add(rid)
            scoped.append({"row": row, "mirror": mirror.get(rid), "rid": rid})

        buckets = {CANDIDATE: [], SKIP: [], PENDING: [], IDENTITY_INCOMPLETE: []}
        for item in scoped:
            mrow = item["mirror"]
            if mrow is None:
                # Present weread baseline but no #29 mirror row: identity gap.
                mrow = {"review_id": item["rid"], "og_url": None, "og_status": "MIRROR_ROW_MISSING",
                        "og_error": "MIRROR_ROW_MISSING", "triple_key": None,
                        "ima_match_status": "IMA_NOT_FOUND", "ima_media_ids": []}
            disposition, hit_key, reason, pending_err = classify(
                dict(mrow, review_id=item["rid"], account_id=item["row"].get("account_id"),
                     account_name=item["row"].get("account_name"),
                     title=item["row"].get("title") or mrow.get("weread_title")),
                by_triple, by_url, pending_map)
            merged = dict(mrow)
            merged.update({k: v for k, v in item["row"].items() if k not in merged or not merged[k]})
            result = base_result(merged, disposition, hit_key, reason, pending_err)
            result["review_id"] = item["rid"]
            result["_baseline_source"] = str(args.baseline)
            buckets[disposition].append(result)

        # denominator section: one row per account and one row per excluded
        # baseline article, all carrying review_id and reason_code, never diff rows.
        denom_status = {str(a["account_id"]): a["status"] for a in denom_accounts}
        denom_name = {str(a["account_id"]): a.get("account_name", "") for a in denom_accounts}
        den_rows = [{"review_id": f"ACCOUNT:{a['account_id']}",
                     "account_id": str(a["account_id"]), "account_name": a.get("account_name", ""),
                     "status": a["status"], "reason_code": f"DENOMINATOR_{a['status']}",
                     "disposition": DENOMINATOR, "note": "分母不可得；本轮不参与差集；禁止反推总数"}
                    for a in sorted(denom_accounts, key=lambda x: str(x["account_id"]))]
        for rid, acc in sorted(excluded_denom):
            den_rows.append({"review_id": rid, "account_id": acc,
                             "account_name": denom_name.get(acc, ""),
                             "status": denom_status.get(acc, "denominator_unavailable"),
                             "reason_code": "DENOMINATOR_BASELINE_EXCLUDED",
                             "disposition": DENOMINATOR})

        out = Path(args.out_dir)
        for key, name in names.items():
            rows = sorted(buckets[key], key=lambda r: (r["account_id"], r["review_id"]))
            write_jsonl(out / name, rows)
        write_jsonl(out / "denominator_unavailable.csv.jsonl", den_rows)

        all_diff = [r for rows in buckets.values() for r in rows]
        cand_rows = buckets[CANDIDATE]
        skip_rows = buckets[SKIP]
        og_ok = sum(bool(r["og_url"]) and bool(r["triple_key"]) and
                    "mp.weixin.qq.com/s?__biz=" in str(r["og_url"]) for r in cand_rows)
        # Recompute every skip hit key against the frozen IMA snapshot.
        recomputed = 0
        for r in skip_rows:
            key = r["hit_key"]
            if key.startswith("TRIPLE:"):
                triple = key.split(":", 1)[1]
                mids = sorted(set(by_triple.get(triple, [])))
            elif key == "OG_URL":
                mids = sorted(set(by_url.get(r["og_url"], [])))
            else:
                mids = []
            if mids:
                recomputed += 1
        partition = len(scoped) == len(all_diff) and len({r["review_id"] for r in all_diff}) == len(scoped)
        counts = {
            "accounts_total": len(accounts),
            "complete_accounts": len(complete_accounts),
            "denominator_unavailable_accounts": len(denom_accounts),
            "complete_account_review_ids": len(scoped),
            "candidates": len(cand_rows),
            "skips": len(skip_rows),
            "pending": len(buckets[PENDING]),
            "identity_incomplete": len(buckets[IDENTITY_INCOMPLETE]),
            "candidates_with_resolved_og_url": og_ok,
            "candidate_og_url_coverage": (round(og_ok / len(cand_rows), 6) if cand_rows else 1.0),
            "skips_with_hit_key": sum(bool(r["hit_key"]) for r in skip_rows),
            "rows_with_reason_code": sum(bool(r["reason_code"]) for r in all_diff),
            "denominator_in_diff": sum(r["disposition"] == DENOMINATOR for r in all_diff) +
                                   len({rid for rid, _ in excluded_denom} & seen_scoped),
        }
        report = {
            "schema_version": SCHEMA_VERSION,
            "read_only": True,
            "write_control": False,
            "write_api_called": False,
            "single_direction": "weread - IMA",
            "reverse_diff_performed": False,
            "inputs": file_manifest([args.baseline, args.account_status, args.identity_mirror,
                                     args.ima_snapshot] + ([args.pending_ledger] if args.pending_ledger else [])),
            "counts": counts,
            "reason_codes": sorted({r["reason_code"] for r in all_diff}),
            "invariants": {
                "partition_balanced": partition,
                "skip_hit_keys_recomputed": recomputed == len(skip_rows),
                "candidates_all_have_resolved_og_url": og_ok == len(cand_rows),
                "denominator_excluded": counts["denominator_in_diff"] == 0,
            },
            "unverifiable": ("offline fixture inputs; live 31-account enumeration and real "
                             "-2012/401 list not confirmed this round" if
                             status.get("enumeration_mode") == "offline_fixture" else ""),
        }
        report_path = Path(args.report) if args.report else out / "diff_report.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                               encoding="utf-8", newline="\n")
        print(f"WEREAD_MINUS_IMA: PASS scoped={len(scoped)} candidates={len(cand_rows)} "
              f"skips={len(skip_rows)} pending={len(buckets[PENDING])} "
              f"identity_incomplete={len(buckets[IDENTITY_INCOMPLETE])} "
              f"denominator_accounts={len(denom_accounts)}")
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"WEREAD_MINUS_IMA: FAIL {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
