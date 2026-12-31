#!/usr/bin/env python3
"""Ticket #32: read-only weread baseline enumerator (spec28).

Pages each we-mp-rss account to ``complete=true`` (empty terminal page) and
records ``aid + title`` per article. Accounts returning -2012/401 are marked
"denominator unavailable", listed separately and never treated as complete.

This script intentionally does NOT import or call wemp_history.main(): it never
writes progress, export summaries or any IMA/state artefact. Two enumeration
seams exist:

  * online   - lazily reuses wemp_history.get_accounts/fetch_page/make_sessions
               (requires requests/pyyaml + live skey; not available in CI)
  * offline  - replays a frozen page-response fixture (--fixture). complete=true
               is then FIXTURE-DERIVED and is explicitly labelled as such; it is
               never passed off as a verified live-network result.

All paths are CLI-injected; no <repo_root> hardcoding.
"""
import argparse
import json
import re
import sys
from pathlib import Path

SCHEMA_VERSION = "weread-baseline/v1"

COMPLETE = "complete"
DENOM_2012 = "denominator_unavailable_-2012"
DENOM_401 = "denominator_unavailable_401"
INCOMPLETE_AUTH = "incomplete_auth"
INCOMPLETE_QUOTA = "incomplete_quota"
INCOMPLETE_MAX_PAGES = "incomplete_max_pages"

SWITCHABLE = ("errcode_-2012", "errcode_-2014", "errcode_-2041",
              "http_401", "http_403", "http_499")


def classify_error(err):
    e = str(err)
    if "errcode_-2012" in e or e.strip() == "-2012":
        return DENOM_2012
    if "http_401" in e or "errcode_401" in e or e.strip() == "401":
        return DENOM_401
    if "http_403" in e or "http_499" in e:
        return INCOMPLETE_AUTH
    return INCOMPLETE_QUOTA


def enumerate_account(account, fetch_page, sessions, max_pages):
    """Return one account's baseline rows + status. fetch_page is injected."""
    baseline, seen = [], set()
    offset, pages, acc_idx, final_err = 0, 0, 0, ""
    status = INCOMPLETE_MAX_PAGES
    evidence = {}
    while pages < max_pages:
        rows, group_count, err = [], 0, ""
        for _ in range(len(sessions)):
            session = sessions[acc_idx]
            rows, group_count, err = fetch_page(session, account["id"], offset)
            if not err:
                break
            if any(marker in str(err) for marker in SWITCHABLE):
                acc_idx = (acc_idx + 1) % len(sessions)
                continue
            break
        if err:
            final_err = err
            status = classify_error(err)
            evidence = {"final_offset": offset, "pages": pages,
                        "error": err, "status": status, "complete": False}
            break
        for row in rows:
            aid = str(row.get("aid") or "").strip()
            if not aid or aid in seen:
                continue
            seen.add(aid)
            baseline.append({
                "review_id": aid,
                "account_id": str(account["id"]),
                "account_name": account["name"],
                "title": str(row.get("title") or ""),
                "url": str(row.get("url") or ""),
            })
        pages += 1
        if group_count == 0:
            status = COMPLETE
            evidence = {"empty_page_at_offset": offset, "final_offset": offset,
                        "pages": pages, "complete": True}
            break
        offset += group_count
    else:
        status = INCOMPLETE_MAX_PAGES
        evidence = {"max_pages_reached": max_pages, "final_offset": offset,
                    "pages": pages, "complete": False}
    return {
        "account_id": str(account["id"]), "account_name": account["name"],
        "status": status, "complete": status == COMPLETE,
        "pages": pages, "final_offset": offset, "articles": len(baseline),
        "evidence": evidence,
        "stop_reason": "empty_page" if status == COMPLETE else (final_err or status),
        "baseline_rows": baseline,
    }


def build_fixture_fetcher(pages_map):
    """Replay canned page responses. Same (book_id, offset) always yields the
    same page so session retries on -2012/401 are stable, not accidentally
    'recovered' by advancing a cursor."""
    def fetch(_session, book_id, offset):
        specs = pages_map.get(str(book_id), [])
        i = int(offset)
        spec = specs[i] if 0 <= i < len(specs) else {"rows": [], "group_count": 0}
        return ([dict(r) for r in (spec.get("rows") or [])],
                int(spec.get("group_count", 0)),
                str(spec.get("err") or ""))
    return fetch


def build_online_seam():
    """Lazily reuse wemp_history's identity parsing; never call its main()."""
    monitor = Path(__file__).resolve().parents[1] / "monitor"
    sys.path.insert(0, str(monitor))
    try:
        import wemp_history  # noqa: E402
    except ImportError as exc:
        raise RuntimeError(f"ONLINE_DEPS_MISSING: {exc}; use --fixture offline seam") from exc
    accounts = wemp_history.get_accounts()
    sessions = wemp_history.make_sessions()
    return accounts, sessions, wemp_history.fetch_page


def resolve_config_accounts(config, account_map=None, online_accounts=None):
    """Resolve the manually maintained account roster to MP_WXS ids (ticket #35).

    The roster is ``config["accounts"][].name`` -- adding/removing an entry
    changes the result without touching code (no hardcoded account count).
    An id is taken, in order, from an additive ``mp_wxs_id`` field on the
    config entry, then from ``account_map`` ({name: id}, offline injection),
    then from ``online_accounts`` ({id,name} from wemp_history.get_accounts()).

    Fail closed: empty roster -> NO_ACCOUNTS; any name without an id ->
    ACCOUNT_UNMAPPED:<name>. Duplicate names are rejected.
    """
    raw = config.get("accounts") if isinstance(config, dict) else None
    if not isinstance(raw, list) or not raw:
        raise ValueError("NO_ACCOUNTS")
    online_by_name = {}
    for entry in online_accounts or []:
        if isinstance(entry, dict) and entry.get("name") and entry.get("id"):
            online_by_name[str(entry["name"])] = str(entry["id"])
    resolved, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("CONFIG_ACCOUNT_INVALID")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise ValueError("CONFIG_ACCOUNT_NAME_MISSING")
        if name in seen:
            raise ValueError(f"DUPLICATE_ACCOUNT_NAME:{name}")
        seen.add(name)
        acc_id = str(entry.get("mp_wxs_id") or "").strip()
        if not acc_id and isinstance(account_map, dict):
            acc_id = str(account_map.get(name) or "").strip()
        if not acc_id:
            acc_id = online_by_name.get(name, "")
        if not acc_id:
            raise ValueError(f"ACCOUNT_UNMAPPED:{name}")
        resolved.append({"id": acc_id, "name": name})
    return resolved


def load_account_map(path):
    """Read a name -> MP_WXS id JSON mapping; also accept a [{id,name}] list."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        if not all(isinstance(v, (str, int)) for v in data.values()):
            raise ValueError("ACCOUNT_MAP_INVALID")
        return {str(k): str(v) for k, v in data.items()}
    if isinstance(data, list):
        out = {}
        for entry in data:
            if isinstance(entry, dict) and entry.get("name") and entry.get("id"):
                out[str(entry["name"])] = str(entry["id"])
        if out:
            return out
    raise ValueError("ACCOUNT_MAP_INVALID")


def safe_name(value):
    return re.sub(r'[\\/:*?"<>|]', "_", str(value)).strip()[:120]


def write_outputs(out_dir, results, mode, network_confirmed, source_info=None):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    baseline = [row for r in results for row in r["baseline_rows"]]
    baseline.sort(key=lambda x: (x["account_id"], x["review_id"]))
    (out / "weread_baseline.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in baseline),
        encoding="utf-8", newline="\n")

    exports = out / "exports"
    used = set()
    for row in baseline:
        folder = exports / safe_name(row["account_name"])
        folder.mkdir(parents=True, exist_ok=True)
        name = safe_name(row["review_id"])
        target = folder / f"{name}.json"
        if target.name in used and target.exists():
            raise ValueError(f"EXPORT_NAME_COLLISION: {target}")
        used.add(target.name)
        target.write_text(json.dumps({"aid": row["review_id"], "title": row["title"],
                                      "url": row["url"]}, ensure_ascii=False), encoding="utf-8")

    accounts = [{k: v for k, v in r.items() if k != "baseline_rows"}
                for r in sorted(results, key=lambda x: x["account_id"])]
    counts = {
        "total": len(results),
        "complete": sum(r["status"] == COMPLETE for r in results),
        "denominator_unavailable": sum(r["status"].startswith("denominator_unavailable")
                                       for r in results),
        "incomplete": sum(r["status"].startswith("incomplete") for r in results),
    }
    status = {
        "schema_version": SCHEMA_VERSION,
        "read_only": True,
        "write_control": False,
        "enumeration_mode": mode,
        "network_confirmed": network_confirmed,
        "unverifiable": ("live network enumeration not performed; complete=true and account "
                         "statuses are FIXTURE-DERIVED and must be re-enumerated before use"
                         if mode == "offline_fixture" else ""),
        "counts": counts,
        "accounts": accounts,
    }
    if source_info:
        status.update(source_info)
    (out / "account_status.json").write_text(
        json.dumps(status, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8", newline="\n")
    return counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--fixture", help="frozen offline page-response JSON (see research notes)")
    ap.add_argument("--accounts", help="optional JSON list of {id,name}; needs --fixture")
    ap.add_argument("--accounts-config",
                    help="manually maintained config.json: accounts[].name is the roster (#35)")
    ap.add_argument("--account-map",
                    help="offline name -> MP_WXS id JSON; additive to config.mp_wxs_id")
    ap.add_argument("--sessions", type=int, default=1)
    ap.add_argument("--max-pages", type=int, default=100)
    ap.add_argument("--resume-from", help="optional prior account_status.json (complete accounts carried)")
    args = ap.parse_args(argv)
    try:
        out = Path(args.out_dir)
        inputs = [p for p in (args.fixture, args.accounts, args.accounts_config,
                              args.account_map, args.resume_from) if p]
        if any(Path(p).resolve() == out.resolve() for p in inputs):
            raise ValueError("OUTPUT_OVERWRITES_INPUT")
        source_info = {}
        if args.accounts_config:
            if args.accounts:
                raise ValueError("ACCOUNTS_AND_CONFIG_CONFLICT")
            config = json.loads(Path(args.accounts_config).read_text(encoding="utf-8"))
            account_map = load_account_map(args.account_map) if args.account_map else None
            if args.fixture:
                online = None
                fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
                sessions = [object() for _ in range(max(1, int(fixture.get("sessions", args.sessions))))]
                fetch = build_fixture_fetcher(fixture.get("pages", {}))
                mode, confirmed = "offline_fixture", False
            else:
                online_accounts, sessions, fetch = build_online_seam()
                online = online_accounts
                mode, confirmed = "live_network", True
            accounts = resolve_config_accounts(config, account_map, online)
            map_source = "account_map" if account_map else ("online" if online else "config")
            source_info = {
                "accounts_source": f"config:{Path(args.accounts_config).as_posix()}",
                "account_id_source": map_source,
                "account_count": len(accounts),
            }
        elif args.fixture:
            fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
            accounts = (json.loads(Path(args.accounts).read_text(encoding="utf-8"))
                        if args.accounts else fixture.get("accounts", []))
            sessions = [object() for _ in range(max(1, int(fixture.get("sessions", args.sessions))))]
            fetch = build_fixture_fetcher(fixture.get("pages", {}))
            mode, confirmed = "offline_fixture", False
            source_info = {"accounts_source": "fixture", "account_count": len(accounts)}
        else:
            accounts, sessions, fetch = build_online_seam()
            mode, confirmed = "live_network", True
            source_info = {"accounts_source": "online", "account_count": len(accounts)}
        if not accounts:
            raise ValueError("NO_ACCOUNTS")
        if args.max_pages < 1:
            raise ValueError("MAX_PAGES_INVALID")

        results = []
        resumed, carried_rows = {}, {}
        if args.resume_from:
            prior_status = json.loads(Path(args.resume_from).read_text(encoding="utf-8"))
            prior_baseline = Path(args.resume_from).parent / "weread_baseline.jsonl"
            if prior_baseline.exists():
                for line in prior_baseline.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    carried_rows.setdefault(str(row["account_id"]), []).append(row)
            for acc in prior_status.get("accounts", []):
                if acc.get("status") == COMPLETE:
                    resumed[str(acc["account_id"])] = acc
        for account in accounts:
            prior = resumed.get(str(account["id"]))
            if prior:
                carried = dict(prior)
                carried["resumed"] = True
                carried["baseline_rows"] = carried_rows.get(str(account["id"]), [])
                results.append(carried)
                continue
            results.append(enumerate_account(account, fetch, sessions, args.max_pages))

        counts = write_outputs(out, results, mode, confirmed, source_info=source_info)
        print(f"WEREAD_ENUM: {mode.upper()} total={counts['total']} complete={counts['complete']} "
              f"denominator_unavailable={counts['denominator_unavailable']} "
              f"incomplete={counts['incomplete']} accounts_source={source_info['accounts_source']}")
        return 0
    except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"WEREAD_ENUM: FAIL {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
