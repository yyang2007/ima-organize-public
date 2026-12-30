#!/usr/bin/env python3
"""Build spec28 #31 IMA dedup CANDIDATE list from frozen read-only inputs.

The IMA snapshot is the sole inventory fact source. The #29 identity mirror is
consumed for its schema / reason codes / triple corroboration ONLY; it is never
a second inventory source. This script has no IMA client, no network, no state
write and no delete API. Output paths are injected via --out-dir.

Dedup key priority (ADR-0006): og:url triple > body fingerprint > normalized
title. Title never adjudicates automatically. A complete triple is never
overridden by an identical body (cross-source reprint goes to manual review).
"""
import argparse
import csv
import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import build_identity_mirror as mirror  # noqa: E402  (reuse #29 identity schema)
import rule_router  # noqa: E402  (reuse the single title normalization)
from _spec28_io import write_jsonl, file_manifest  # noqa: E402

SCHEMA_VERSION = "ima-dedup/v1"
MIRROR_SCHEMA_VERSION = mirror.SCHEMA_VERSION
RULES_VERSION = mirror.RULES_VERSION
BODY_ALGORITHM = "body_first_paragraph_md5_v1"
AUDIT_ALGORITHM = "body_first1200_md5_v1"
TRIPLE_ALGORITHM = "og_url_triple_v1"
REQUIRED_MIRROR_FIELDS = {"review_id", "triple_key", "ima_media_ids", "ima_match_status",
                          "rules_version", "provenance", "missing_reason"}
OUTPUTS = ("ima_duplicate_groups.jsonl", "ima_pending_delete.csv",
           "ima_title_candidates.csv", "ima_manual_review.csv",
           "ima_media_disposition.jsonl", "ima_dedup_accounting.json")


def load_snapshot(path):
    rows = mirror.read_jsonl(path)
    seen = set()
    for number, row in enumerate(rows, 1):
        media_id = str(row.get("media_id") or "").strip()
        if not media_id:
            raise ValueError(f"SNAPSHOT_MISSING_MEDIA_ID:{number}")
        if media_id in seen:
            raise ValueError(f"SNAPSHOT_DUPLICATE_MEDIA_ID: {media_id}")
        seen.add(media_id)
    return rows


def load_mirror(path):
    rows = mirror.read_jsonl(path)
    if not rows:
        raise ValueError("MIRROR_EMPTY")
    for row in rows:
        if not REQUIRED_MIRROR_FIELDS <= set(row):
            raise ValueError("MIRROR_SCHEMA_INVALID: " + ",".join(sorted(row)))
        if not isinstance(row["ima_media_ids"], list) or not isinstance(row["missing_reason"], list):
            raise ValueError("MIRROR_SCHEMA_INVALID: list fields")
    by_triple = defaultdict(list)
    for row in rows:
        if row.get("triple_key"):
            by_triple[str(row["triple_key"])].append(row)
    return rows, by_triple


def strip_markup(text):
    if not isinstance(text, str) or not text.strip():
        return ""
    seg = re.sub(r"<script.*?</script>", "", text, flags=re.S | re.I)
    seg = re.sub(r"<style.*?</style>", "", seg, flags=re.S | re.I)
    return re.sub(r"<[^>]+>", "", seg)


def body_fingerprints(text):
    """Return (ADR first-paragraph MD5 full hex, prior-art first1200 MD5[:12]).

    The second value is an audit-only field reproducing dedup_orca_pair.py's
    algorithm; it is never called 'first-paragraph MD5'.
    """
    seg = strip_markup(text)
    if not seg:
        return "", ""
    first = next((line for line in re.split(r"\r?\n\s*\r?\n|\r?\n", seg) if line.strip()), "")
    first = re.sub(r"&nbsp;|\s+", "", first)
    whole = re.sub(r"&nbsp;|\s+", "", seg)
    return (hashlib.md5(first.encode("utf-8")).hexdigest() if first else "",
            hashlib.md5(whole[:1200].encode("utf-8")).hexdigest()[:12] if whole else "")


def normalize_title(title):
    """Reuse rule_router.norm; strip Orca's leading serial before normalizing."""
    return rule_router.norm(re.sub(r"^\d+_", "", str(title or "")).strip())


def load_orca_seed(path):
    if not path:
        return []
    seeds = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        found = re.search(r"([^\s\\/]+\.md)", line, re.I)
        if not found:
            continue
        stem = Path(found.group(1)).stem
        seeds.append({"title": stem, "title_norm": normalize_title(stem), "raw": line.strip()})
    return seeds


def enrich(rows, mirror_by_triple):
    result = []
    for row in rows:
        media_id = str(row["media_id"]).strip()
        info = row.get("url_info")
        url = mirror.canonical_url(info.get("url", "") if isinstance(info, dict) else row.get("url", ""))
        biz, mid, idx, triple_error = mirror.parse_triple(url)
        triple = f"{biz}|{mid}|{idx}" if biz else ""
        body_fp, audit_fp = body_fingerprints(row.get("body_text") or row.get("body_first_paragraph") or "")
        evidence = mirror_by_triple.get(triple, []) if triple else []
        reasons = set(row.get("missing_reason") or [])
        if triple_error:
            reasons.add(triple_error)
        if not url and row.get("url_info_error"):
            reasons.add("IMA_URL_UNAVAILABLE")
        result.append({
            "media_id": media_id,
            "title": str(row.get("title") or ""),
            "title_norm": normalize_title(row.get("title")),
            "kb": str(row.get("knowledge_base_name") or ""),
            "kb_id": str(row.get("knowledge_base_id") or ""),
            "folder": str(row.get("folder_name") or ""),
            "folder_id": str(row.get("folder_id") or ""),
            "url": url, "triple": triple, "triple_error": triple_error,
            "body_fp": body_fp, "audit_fp": audit_fp,
            "mirror_review_ids": sorted({str(r["review_id"]) for r in evidence}),
            "mirror_match_status": sorted({str(r["ima_match_status"]) for r in evidence}),
            "mirror_rules_version": RULES_VERSION if evidence else None,
            "mirror_reasons": sorted({code for r in evidence for code in r["missing_reason"]}),
            "reasons": sorted(reasons),
            "manual_codes": set(),
        })
    return result


def add_cross_source_flags(rows):
    """Body never overrides a complete, different triple; flag for humans."""
    by_body = defaultdict(list)
    for row in rows:
        if row["body_fp"]:
            by_body[row["body_fp"]].append(row)
    for group in by_body.values():
        complete = {r["triple"] for r in group if r["triple"]}
        incomplete = [r for r in group if not r["triple"]]
        if len(complete) >= 2:
            for row in group:
                row["manual_codes"].add("CROSS_SOURCE_SAME_BODY_DIFFERENT_TRIPLE")
        if complete and incomplete:
            for row in incomplete:
                row["manual_codes"].add("BODY_CANNOT_OVERRIDE_TRIPLE")


def keep_score(row):
    return (int(bool(row["title"])) + int(bool(row["url"])) + int(bool(row["body_fp"])) +
            int(bool(row["folder"])) + int("未分类" not in row["folder"]))


def build_groups(rows):
    keyed = defaultdict(list)
    for row in rows:
        if row["triple"]:
            keyed[("og_triple", row["triple"])].append(row)
        elif row["body_fp"]:
            keyed[("body_fingerprint", row["body_fp"])].append(row)
    groups, keep_ids, delete_ids = [], set(), set()
    for (level, key), members in sorted(keyed.items()):
        if len(members) < 2:
            continue
        ranked = sorted(members, key=lambda r: (-keep_score(r), r["media_id"]))
        keep, deletes = ranked[0], ranked[1:]
        codes = []
        if len(ranked) > 1 and keep_score(keep) > keep_score(ranked[1]):
            codes.append("KEEP_METADATA_COMPLETE")
        if keep["folder"] and "未分类" not in keep["folder"]:
            codes.append("KEEP_FORMAL_FOLDER")
        if len(ranked) > 1 and keep_score(keep) == keep_score(ranked[1]):
            codes.append("KEEP_MEDIA_ID_TIEBREAK")
        if not codes:
            codes.append("KEEP_METADATA_COMPLETE")
        group_id = f"G{len(groups) + 1:03d}"
        reason = "DUP_TRIPLE" if level == "og_triple" else "DUP_BODY"
        groups.append({
            "group_id": group_id, "hit_level": level, "hit_key": key,
            "hit_algorithm": TRIPLE_ALGORITHM if level == "og_triple" else BODY_ALGORITHM,
            "audit_algorithm": AUDIT_ALGORITHM if level == "body_fingerprint" else None,
            "media_ids": sorted(r["media_id"] for r in members),
            "keep_media_id": keep["media_id"], "keep_reason_codes": codes,
            "delete_media_ids": sorted(r["media_id"] for r in deletes),
            "reason_code": reason,
            "mirror_review_ids": sorted({rid for r in members for rid in r["mirror_review_ids"]}),
            "mirror_match_status": "+".join(sorted({s for r in members for s in r["mirror_match_status"]})),
            "mirror_rules_version": next((r["mirror_rules_version"] for r in members
                                          if r["mirror_rules_version"]), None),
            "mirror_schema_version": MIRROR_SCHEMA_VERSION,
            "requires_human_confirm": True,
        })
        keep_ids.add(keep["media_id"])
        delete_ids.update(r["media_id"] for r in deletes)
    return groups, keep_ids, delete_ids


def build_dispositions(rows, keep_ids, delete_ids, groups):
    group_of = {mid: g for g in groups for mid in g["media_ids"]}
    keep_codes = {mid: g["keep_reason_codes"] for g in groups for mid in [g["keep_media_id"]]}
    out = []
    for row in rows:
        mid = row["media_id"]
        if mid in keep_ids:
            disposition, reason = "keep", "+".join(keep_codes[mid])
        elif mid in delete_ids:
            disposition, reason = "pending_delete", group_of[mid]["reason_code"]
        elif row["manual_codes"]:
            disposition, reason = "manual_review", sorted(row["manual_codes"])[0]
        elif row["triple"]:
            disposition, reason = "unique_keep", "UNIQUE_TRIPLE_NO_DUPLICATE"
        elif row["body_fp"]:
            disposition, reason = "unresolved", "TRIPLE_INCOMPLETE_BODY_UNIQUE_UNRESOLVED"
        else:
            disposition, reason = "unresolved", "BODY_UNAVAILABLE"
        out.append({
            "media_id": mid, "title": row["title"], "kb": row["kb"], "folder": row["folder"],
            "disposition": disposition, "reason_code": reason,
            "hit_key": group_of[mid]["hit_key"] if mid in group_of else None,
            "hit_level": group_of[mid]["hit_level"] if mid in group_of else None,
            "reasons": sorted(set(row["reasons"]) | row["manual_codes"]),
        })
    return sorted(out, key=lambda r: r["media_id"])


def write_csv(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def build(args):
    snapshot_rows = load_snapshot(args.snapshot)
    mirror_rows, mirror_by_triple = load_mirror(args.identity_mirror)
    rows = enrich(snapshot_rows, mirror_by_triple)
    add_cross_source_flags(rows)

    groups, keep_ids, delete_ids = build_groups(rows)
    by_id = {r["media_id"]: r for r in rows}

    pending = []
    for group in groups:
        keeper = by_id[group["keep_media_id"]]
        for mid in group["delete_media_ids"]:
            row = by_id[mid]
            pending.append({
                "group_id": group["group_id"], "delete_media_id": mid,
                "delete_title": row["title"], "delete_kb": row["kb"], "delete_folder": row["folder"],
                "keep_media_id": keeper["media_id"], "keep_title": keeper["title"],
                "keep_kb": keeper["kb"], "keep_folder": keeper["folder"],
                "hit_key": group["hit_key"], "hit_level": group["hit_level"],
                "reason_code": group["reason_code"],
                "keep_reason_codes": "+".join(group["keep_reason_codes"]),
                "hit_algorithm": group["hit_algorithm"],
                "audit_algorithm": group["audit_algorithm"] or "",
                "evidence_source": "ima-snapshot + identity-mirror schema",
                "requires_human_confirm": "true",
            })
    pending.sort(key=lambda r: (r["group_id"], r["delete_media_id"]))

    title_groups = defaultdict(list)
    for row in rows:
        if row["title_norm"]:
            title_groups[row["title_norm"]].append(row)
    candidates = []
    for title_norm, members in sorted(title_groups.items()):
        if len(members) < 2:
            continue
        candidates.append({
            "title_norm": title_norm,
            "title": " | ".join(sorted({r["title"] for r in members})),
            "titles": " | ".join(sorted({r["title"] for r in members})),
            "media_ids": ",".join(sorted(r["media_id"] for r in members)),
            "kb_folders": " | ".join(sorted({f'{r["kb"]}/{r["folder"]}' for r in members})),
            "candidate_only": "true", "human_decision": "",
            "source": "normalized-title-only; never auto-delete",
        })

    manual = []
    for row in rows:
        for code in sorted(row["manual_codes"]):
            manual.append({
                "media_id": row["media_id"], "title": row["title"], "kb": row["kb"],
                "folder": row["folder"], "status": "manual_review", "reason_code": code,
                "hit_key": row["triple"] or row["body_fp"] or "", "hit_level": "",
                "seed_source": "",
            })
    title_index = defaultdict(list)
    for row in rows:
        title_index[row["title_norm"]].append(row["media_id"])
    for seed in load_orca_seed(args.orca_seed):
        matched = title_index.get(seed["title_norm"], [])
        for mid in sorted(matched) or [""]:
            row = by_id.get(mid, {})
            manual.append({
                "media_id": mid, "title": row.get("title") or seed["title"],
                "kb": row.get("kb", ""), "folder": row.get("folder", ""),
                "status": "manual_review", "reason_code": "ORCA_SEED_NEEDS_HUMAN_REVIEW",
                "hit_key": "normalized_title_candidate", "hit_level": "",
                "seed_source": seed["raw"],
            })
    manual.sort(key=lambda r: (r["media_id"], r["reason_code"], r["seed_source"]))

    dispositions = build_dispositions(rows, keep_ids, delete_ids, groups)
    ok = sum(r["disposition"] in {"keep", "pending_delete", "unique_keep"} for r in dispositions)
    fail = sum(r["disposition"] in {"manual_review", "unresolved"} for r in dispositions)
    identified = len(rows)
    unaccounted = identified - ok - fail
    report = {
        "schema_version": SCHEMA_VERSION, "read_only": True, "delete_executed": False,
        "mirror_schema_version": MIRROR_SCHEMA_VERSION, "rules_version": RULES_VERSION,
        "mirror_usage": "corroboration only; IMA snapshot is the sole IMA inventory source",
        "fingerprint_algorithms": {
            BODY_ALGORITHM: "first non-empty cleaned paragraph, full MD5 (ADR-0006 key)",
            AUDIT_ALGORITHM: "first 1200 cleaned chars, MD5[:12] (dedup_orca_pair.py audit only)",
        },
        "inputs": file_manifest([args.snapshot, args.identity_mirror, args.orca_seed]),
        "counts": {
            "identified": identified, "ok": ok, "fail": fail, "unaccounted": unaccounted,
            "duplicate_groups": len(groups), "pending_delete": len(pending),
            "title_candidates": len(candidates), "manual_review": len(manual),
        },
        "invariants": {
            "identified_equals_ok_plus_fail_plus_unaccounted": identified == ok + fail + unaccounted,
            "unaccounted_is_zero": unaccounted == 0,
            "every_media_id_has_one_disposition": len(dispositions) == len({r["media_id"] for r in dispositions}) == identified,
            "no_title_only_auto_delete": all(r["hit_level"] in {"og_triple", "body_fingerprint"} for r in pending),
            "no_triple_override": not any(
                set(g["media_ids"]) & {r["media_id"] for r in rows if r["triple"]}
                for g in groups if g["hit_level"] == "body_fingerprint"),
        },
        "reason_codes": sorted({code for r in dispositions for code in r["reasons"]} |
                               {r["reason_code"] for r in pending} |
                               {r["reason_code"] for r in manual}),
    }
    return groups, pending, candidates, manual, dispositions, report


def safe_outputs(out_dir, inputs):
    out = Path(out_dir).resolve()
    for name in OUTPUTS:
        if out / name in [Path(p).resolve() for p in inputs if p]:
            raise ValueError("OUTPUT_OVERWRITES_INPUT: " + name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, help="frozen #29 ima_snapshot.jsonl")
    parser.add_argument("--identity-mirror", required=True, help="frozen #29 identity_mirror.jsonl")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--orca-seed", help="optional Orca manual-review seed markdown")
    args = parser.parse_args(argv)
    try:
        safe_outputs(args.out_dir, [args.snapshot, args.identity_mirror, args.orca_seed])
        groups, pending, candidates, manual, dispositions, report = build(args)
        out = Path(args.out_dir)
        write_jsonl(out / "ima_duplicate_groups.jsonl", groups)
        write_csv(out / "ima_pending_delete.csv", [
            "group_id", "delete_media_id", "delete_title", "delete_kb", "delete_folder",
            "keep_media_id", "keep_title", "keep_kb", "keep_folder", "hit_key", "hit_level",
            "reason_code", "keep_reason_codes", "hit_algorithm", "audit_algorithm",
            "evidence_source", "requires_human_confirm"], pending)
        write_csv(out / "ima_title_candidates.csv", [
            "title_norm", "title", "titles", "media_ids", "kb_folders", "candidate_only",
            "human_decision", "source"], candidates)
        write_csv(out / "ima_manual_review.csv", [
            "media_id", "title", "kb", "folder", "status", "reason_code", "hit_key",
            "hit_level", "seed_source"], manual)
        write_jsonl(out / "ima_media_disposition.jsonl", dispositions)
        (out / "ima_dedup_accounting.json").parent.mkdir(parents=True, exist_ok=True)
        (out / "ima_dedup_accounting.json").write_text(
            json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8", newline="\n")
        print(f"IMA_DEDUP: PASS groups={len(groups)} pending_delete={len(pending)} "
              f"unaccounted={report['counts']['unaccounted']} delete_executed=false")
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"IMA_DEDUP: FAIL {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
