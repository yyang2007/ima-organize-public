#!/usr/bin/env python3
"""Read-only database backup inventory, audit and isolated restore evidence.

Never deletes files, changes Git tracking, writes archives, or accesses a network.
"""
import argparse
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

BACKUPS = [
    "_automation_runs/2026-12-09/db_backup_before_add_accounts.db",
    "data/monitor/backups/db_before_2accts_20261208_121228.db",
    "data/monitor/backups/db_before_aicodecell_20261208_114528.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_113804.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_114150.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_115101.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_115123.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_115932.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_115939.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_120016.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_135840.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_135944.db",
    "data/monitor/backups/db_before_badurl_fix_20261129_213137.db",
    "data/monitor/backups/db_before_daily_2accts_20261208_195601.db",
]
KEY_TABLES = ["articles", "feeds", "users"]


def redundancy_counts(groups):
    """同字节组成员数与纯冗余副本数分开统计（每组保留一个唯一代表）。"""
    members = sum(len(g["members"]) for g in groups)
    redundant = sum(len(g["members"]) - 1 for g in groups)
    return members, redundant


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_db(path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {}
        for table in set(tables + KEY_TABLES):
            if table in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                counts[table] = connection.execute("SELECT COUNT(*) FROM " + quoted).fetchone()[0]
        return integrity, tables, counts
    finally:
        connection.close()


def make_record(path, source_path=None):
    integrity, tables, counts = inspect_db(path)
    return {
        "archive_path": path.name,
        "source_path": source_path or path.name,
        "sha256": sha256(path),
        "bytes": path.stat().st_size,
        "integrity_check": integrity,
        "tables": tables,
        "table_count": len(tables),
        "row_counts": counts,
    }


def inventory(args):
    if args.source_repo:
        source = args.source_repo.resolve()
        records = [make_record(source / path, path) for path in BACKUPS]
    else:
        records = [make_record(path, path.name) for path in sorted(args.archive_dir.glob("*.db"))]
    if not records:
        raise ValueError("no database snapshots found")
    grouped = {}
    for record in records:
        grouped.setdefault(record["sha256"], []).append(record)
    snapshots = []
    members = []
    redundancy_groups = []
    for digest, group in grouped.items():
        if len(group) > 1:
            redundancy_groups.append({"sha256": digest, "members": [item["source_path"] for item in group],
                                      "keep_one_for_archive": group[0]["source_path"]})
        representative = dict(group[0])
        representative["members"] = [item["source_path"] for item in group]
        representative["redundant_members"] = [item["source_path"] for item in group[1:]]
        representative["archive_status"] = "pending_manual_confirmation"
        snapshots.append(representative)
        for item in group[1:]:
            members.append({"source_path": item["source_path"], "duplicate_of": group[0]["source_path"],
                            "sha256": digest, "retention": "exit_long_term_retention_pending_confirmation"})
    manifest = {"schema_version": 1, "source_files": len(records), "unique_snapshots": snapshots,
                "byte_redundant_copies": members, "redundancy_groups": redundancy_groups, "retention": {
                    "unique_snapshots_months": 12, "review": "annual_integrity_and_sampled_restore",
                    "extension": "open_audit_or_investigation_until_closed",
                    "archive_location": "pending_manual_confirmation",
                    "encryption": "pending_manual_confirmation",
                    "sensitivity": "pending_manual_confirmation"},
                "references": ["https://github.com/yyang2007/ima-organize/issues/10",
                               "https://github.com/yyang2007/ima-organize/issues/15",
                               "https://github.com/yyang2007/ima-organize/issues/20",
                               "https://github.com/yyang2007/ima-organize/issues/22"]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    group_members, redundant = redundancy_counts(redundancy_groups)
    print(f"INVENTORY files={len(records)} unique={len(snapshots)} "
          f"group_members={group_members} redundant={redundant}")
    return 0


def plan(args):
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    tracked = set(subprocess.check_output(
        ["git", "ls-files"], cwd=args.repo, text=True).splitlines())
    paths = [m["source_path"] for s in manifest["unique_snapshots"] for m in
             [{"source_path": path} for path in [s["source_path"]] + s["redundant_members"]]]
    paths = sorted(paths)
    group_members, redundant = redundancy_counts(manifest.get("redundancy_groups", []))
    print(f"DRY-RUN files={len(paths)} unique={len(manifest['unique_snapshots'])} "
          f"group_members={group_members} redundant={redundant}")
    for path in paths:
        print(("TRACKED " if path in tracked else "NOT_TRACKED ") + path)
    print("No Git index or local file was changed. Execution requires explicit approval.")
    return 0


def audit(args):
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    failures = 0
    restored_count = 0
    if args.restore_dir:
        args.restore_dir.mkdir(parents=True, exist_ok=True)
    for snapshot in manifest["unique_snapshots"]:
        path = args.archive_dir / snapshot["archive_path"]
        label = snapshot["archive_path"]
        if not path.is_file():
            print(f"MISSING {label}")
            failures += 1
            continue
        try:
            current = make_record(path)
            if current["sha256"] != snapshot["sha256"]:
                print(f"CORRUPT {label} sha256_mismatch")
                failures += 1
                continue
            if current["integrity_check"] != "ok":
                print(f"CORRUPT {label} integrity={current['integrity_check']}")
                failures += 1
                continue
            for field in ("table_count", "row_counts"):
                if current[field] != snapshot[field]:
                    print(f"CORRUPT {label} {field}_mismatch")
                    failures += 1
                    break
            else:
                print(f"OK {label} tables={current['table_count']} "
                      f"articles={current['row_counts'].get('articles')} sha256={current['sha256']}")
                if args.restore_dir and (args.restore_all or restored_count == 0):
                    target = args.restore_dir / label
                    shutil.copy2(path, target)
                    _, tables, counts = inspect_db(target)
                    if tables != snapshot["tables"] or counts != snapshot["row_counts"]:
                        print(f"CORRUPT {label} restored_content_mismatch")
                        failures += 1
                    else:
                        restored_count += 1
                        print(f"RESTORE OK {label} tables={len(tables)} rows={sum(counts.values())}")
        except (sqlite3.Error, OSError) as error:
            print(f"CORRUPT {label} {type(error).__name__}: {error}")
            failures += 1
    print(f"AUDIT snapshots={len(manifest['unique_snapshots'])} restored={restored_count} failures={failures}")
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory")
    group = inv.add_mutually_exclusive_group(required=True)
    group.add_argument("--source-repo", type=Path)
    group.add_argument("--archive-dir", type=Path)
    inv.add_argument("--output", type=Path, required=True)
    inv.set_defaults(func=inventory)
    pl = sub.add_parser("plan", help="dry-run only: print paths proposed for untracking")
    pl.add_argument("--manifest", type=Path, default=Path("docs/evidence/ticket22-manifest.json"))
    pl.add_argument("--repo", type=Path, default=Path("."))
    pl.set_defaults(func=plan)
    au = sub.add_parser("audit")
    au.add_argument("--manifest", type=Path, required=True)
    au.add_argument("--archive-dir", type=Path, required=True)
    au.add_argument("--restore-dir", type=Path)
    au.add_argument("--restore-all", action="store_true")
    au.set_defaults(func=audit)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (ValueError, OSError, sqlite3.Error) as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
