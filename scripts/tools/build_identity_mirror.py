#!/usr/bin/env python3
"""Build a deterministic, offline, read-only identity mirror (spec28 #29).

review_id is the mirror's reconciliation key, NOT an IMA identity. media_id is
only a target-side locator. No IMA client, network, state mutation or write
control is imported here. All input and output paths are explicit CLI options.
"""
import argparse
import json
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_io import read_jsonl, write_jsonl, file_manifest  # noqa: E402

SCHEMA_VERSION = "identity-mirror/v1"
RULES_VERSION = "og-url-triple-v1"


def canonical_url(value):
    """Normalize scheme/host case/fragment; preserve query values exactly.

    review N3：主机名大小写不参与身份，必须折叠为小写，否则 state 键与
    write_gateway 判重索引会出现大小写不一致的同一篇文章。
    """
    if not isinstance(value, str) or not value.strip():
        return ""
    value = value.strip()
    try:
        p = urlsplit(value)
        if p.scheme not in ("http", "https") or not p.netloc:
            return ""
        host = p.netloc.lower()
        return urlunsplit(("https", host, p.path, p.query, ""))
    except ValueError:
        return ""


def parse_triple(url):
    """Return (biz, mid, idx, reason); no title-based inference."""
    url = canonical_url(url)
    if not url:
        return "", "", "", "OG_URL_MISSING"
    p = urlsplit(url)
    if p.hostname != "mp.weixin.qq.com" or not p.path.startswith("/s"):
        return "", "", "", "OG_URL_NOT_WECHAT_ARTICLE"
    query = dict(parse_qsl(p.query, keep_blank_values=True))
    values = [query.get(k, "") for k in ("__biz", "mid", "idx")]
    if not all(values):
        return "", "", "", "TRIPLE_INCOMPLETE"
    return values[0], values[1], values[2], ""


def load_exports(root):
    records = {}
    paths = sorted(Path(root).rglob("*.json"), key=lambda p: p.as_posix())
    for path in paths:
        row = json.loads(path.read_text(encoding="utf-8"))
        review_id = str(row.get("aid") or row.get("review_id") or "").strip()
        if not review_id:
            raise ValueError(f"{path}: MISSING_REVIEW_ID")
        if review_id in records:
            raise ValueError(f"DUPLICATE_REVIEW_ID: {review_id} ({records[review_id]['path']} / {path})")
        records[review_id] = {"path": path, "row": row,
                              "account_name": path.parent.name}
    return records, paths


def load_resolutions(path):
    records = {}
    if not path:
        return records
    for row in read_jsonl(path):
        review_id = str(row.get("review_id") or "").strip()
        if not review_id:
            raise ValueError(f"{path}: MISSING_REVIEW_ID")
        if review_id in records:
            raise ValueError(f"DUPLICATE_OG_RESOLUTION: {review_id}")
        records[review_id] = row
    return records


def load_state(path):
    state = json.loads(Path(path).read_text(encoding="utf-8"))
    imported = state.get("imported", {})
    if not isinstance(imported, dict):
        raise ValueError(f"{path}: imported must be an object")
    return imported


def index_snapshot(rows):
    by_triple, by_url = {}, {}
    seen = set()
    for row in rows:
        media_id = str(row.get("media_id") or "").strip()
        if not media_id:
            raise ValueError("IMA_SNAPSHOT_MISSING_MEDIA_ID")
        if media_id in seen:
            raise ValueError(f"IMA_SNAPSHOT_DUPLICATE_MEDIA_ID: {media_id}")
        seen.add(media_id)
        info = row.get("url_info")
        url = info.get("url", "") if isinstance(info, dict) else row.get("url", "")
        url = canonical_url(url)
        biz, mid, idx, _ = parse_triple(url)
        if url:
            by_url.setdefault(url, []).append(media_id)
        if biz:
            by_triple.setdefault(f"{biz}|{mid}|{idx}", []).append(media_id)
    return by_triple, by_url


def index_state(imported):
    """State is corroborating evidence only; it is never the IMA inventory."""
    by_url, by_triple, by_review = {}, {}, {}
    for key in imported:
        normalized = canonical_url(key)
        if normalized:
            by_url[normalized] = "STATE_URL_EXACT"
        try:
            query = dict(parse_qsl(urlsplit(key).query, keep_blank_values=True))
        except ValueError:
            continue
        if query.get("reviewId"):
            by_review[query["reviewId"]] = "STATE_REVIEW_ID_KEY"
        if all(query.get(k) for k in ("__biz", "mid", "idx")):
            by_triple["|".join(query[k] for k in ("__biz", "mid", "idx"))] = "STATE_TRIPLE_KEY"
    return by_url, by_triple, by_review


def state_status(state_index, review_id, url, triple):
    by_url, by_triple, by_review = state_index
    url = canonical_url(url)
    if url and url in by_url:
        return "STATE_PRESENT", by_url[url]
    if review_id and review_id in by_review:
        return "STATE_PRESENT", by_review[review_id]
    if triple and triple in by_triple:
        return "STATE_PRESENT", by_triple[triple]
    return "STATE_ABSENT", ""


def build_rows(exports, resolutions, snapshot, imported):
    by_triple, by_url = index_snapshot(snapshot)
    state_index = index_state(imported)
    result = []
    for review_id in sorted(exports):
        export = exports[review_id]
        source = export["row"]
        export_url = canonical_url(source.get("url"))
        resolution = resolutions.get(review_id)
        resolution_url = canonical_url(resolution.get("og_url") or resolution.get("good_url")) if resolution else ""
        og_url = export_url or resolution_url
        if export_url:
            og_source = {"path": str(export["path"]), "level": "fact"}
            og_status, og_error = "OG_PRESENT_IN_EXPORT", ""
        elif resolution_url:
            og_source = {"path": "og-resolutions", "level": "fact"}
            og_status, og_error = "OG_RESOLVED", ""
        elif resolution and resolution.get("status") == "pending":
            og_source = {"path": "og-resolutions", "level": "fact"}
            og_status = "OG_PENDING"
            og_error = str(resolution.get("error_type") or "UNSPECIFIED")
        else:
            og_source, og_status, og_error = {"path": str(export["path"]), "level": "fact"}, "OG_NOT_ATTEMPTED", ""
        biz, mid, idx, triple_error = parse_triple(og_url)
        triple = f"{biz}|{mid}|{idx}" if biz else ""
        media_ids, match_key = [], ""
        if triple and by_triple.get(triple):
            media_ids = sorted(set(by_triple[triple]))
            match_key = "TRIPLE"
        elif og_url and by_url.get(og_url):
            media_ids = sorted(set(by_url[og_url]))
            match_key = "OG_URL"
        if len(media_ids) > 1:
            match_status = "IMA_MATCH_AMBIGUOUS"
        elif media_ids:
            match_status = "IMA_MATCH_TRIPLE" if match_key == "TRIPLE" else "IMA_MATCH_OG_URL"
        else:
            match_status = "IMA_NOT_FOUND"
        import_status, state_key = state_status(state_index, review_id, og_url, triple)
        if media_ids:
            import_status = "IMA_PRESENT"
        reasons = []
        if not og_url:
            reasons.append(og_error or "OG_URL_MISSING")
        elif triple_error:
            reasons.append(triple_error)
        if not media_ids:
            reasons.append(match_status)
        if match_status == "IMA_MATCH_AMBIGUOUS":
            reasons.append(match_status)
        if state_key == "STATE_REVIEW_ID_KEY":
            reasons.append("STATE_REVIEW_ID_KEY_NOT_IMA_PROOF")
        provenance = {
            "review_id": {"path": str(export["path"]), "field": "aid", "level": "fact"},
            "og_url": og_source,
            "triple": {"path": str(export["path"]), "derived_from": "og_url",
                       "algorithm": RULES_VERSION, "level": "inference"},
            "media_id": {"path": "ima-snapshot", "match_key": match_key or None,
                         "level": "inference"},
            "import_status": {"path": "ima-snapshot" if media_ids else "state",
                              "state_key": state_key or None, "level": "inference"},
        }
        result.append({
            "review_id": review_id,
            "account_name": export["account_name"],
            "weread_title": str(source.get("title") or ""),
            "og_url": og_url or None, "og_status": og_status, "og_error": og_error or None,
            "biz": biz or None, "mid": mid or None, "idx": idx or None,
            "triple_key": triple or None,
            "ima_media_ids": media_ids, "ima_match_status": match_status,
            "ima_match_key": match_key or None,
            "import_status": import_status,
            "missing_reason": sorted(set(reasons)),
            "state_evidence": state_key or None,
            "source_export": str(export["path"]),
            "rules_version": RULES_VERSION,
            "provenance": provenance,
        })
    return result


def safe_outputs(out, report, state):
    state_path = Path(state).resolve()
    if Path(out).resolve() == state_path or Path(report).resolve() == state_path:
        raise ValueError("OUTPUT_OVERWRITES_STATE")
    if Path(out).resolve() == Path(report).resolve():
        raise ValueError("OUTPUT_PATHS_MUST_DIFFER")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weread-export", required=True)
    parser.add_argument("--ima-snapshot", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--og-resolutions", help="optional frozen JSONL keyed by review_id")
    parser.add_argument("--out", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args(argv)
    try:
        safe_outputs(args.out, args.report, args.state)
        exports, export_paths = load_exports(args.weread_export)
        resolutions = load_resolutions(args.og_resolutions)
        snapshot_path = Path(args.ima_snapshot)
        state_path = Path(args.state)
        imported = load_state(state_path)
        rows = build_rows(exports, resolutions, read_jsonl(snapshot_path), imported)
        report = {
            "schema_version": SCHEMA_VERSION,
            "read_only": True,
            "write_control": False,
            "inputs": file_manifest(export_paths + [snapshot_path, state_path] +
                                    ([Path(args.og_resolutions)] if args.og_resolutions else [])),
            "counts": {
                "rows": len(rows), "unique_review_ids": len({r["review_id"] for r in rows}),
                "unaccounted": len(exports) - len(rows),
                "ima_present": sum(r["import_status"] == "IMA_PRESENT" for r in rows),
                "state_present_only": sum(r["import_status"] == "STATE_PRESENT" for r in rows),
                "missing_og_url": sum(not r["og_url"] for r in rows),
                "ambiguous": sum(r["ima_match_status"] == "IMA_MATCH_AMBIGUOUS" for r in rows),
            },
            "reason_codes": sorted({code for r in rows for code in r["missing_reason"]}),
        }
        write_jsonl(args.out, rows)
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                               encoding="utf-8", newline="\n")
        print(f"IDENTITY_MIRROR: PASS rows={len(rows)} unique={report['counts']['unique_review_ids']} unaccounted=0")
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"IDENTITY_MIRROR: FAIL {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
