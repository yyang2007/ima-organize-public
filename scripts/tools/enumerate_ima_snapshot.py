#!/usr/bin/env python3
"""Freeze a read-only IMA inventory snapshot for spec28 #29/#31/#33.

Only get_knowledge_list and get_media_info are allowed. The reorg state is an
input, never a write target. Output paths are injected; telemetry defaults next
to the snapshot rather than the repository's production telemetry file.

数据访问走 ima module 的 OpenApi adapter（call 带限流退避重试；telemetry 回调保留
限流/重试埋点）；只读白名单在调用 adapter 之前强校验，写方法不会触达网络。
"""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from ima import ImaError, OpenApi  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOWED_METHODS = {"openapi/wiki/v1/get_knowledge_list", "openapi/wiki/v1/get_media_info"}
TELEMETRY = Path(os.environ.get(
    "IMA_TELEMETRY", str(REPO_ROOT / "data/telemetry/ratelimit.jsonl"))).expanduser()
PACE = 1.2  # 与旧 ima_client.call 一致的调用间隔（秒）


def _record_event(rec):
    """只观测，不改行为：限流/重试/空响应事件写入 TELEMETRY。"""
    try:
        TELEMETRY.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        row.update(rec)
        with open(TELEMETRY, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _default_openapi():
    return OpenApi(telemetry=_record_event, retries=3)


def read_only_call(method, body, *, openapi=None, pace=None):
    """白名单校验后调用只读 OpenAPI；返回 data 字典，失败返回 {'_err','_msg'}。"""
    if method not in ALLOWED_METHODS:
        raise AssertionError(f"FORBIDDEN_API: {method}")
    api = openapi if openapi is not None else _default_openapi()
    wait = PACE if pace is None else pace
    try:
        try:
            return api.call(method, body)
        finally:
            if wait:
                time.sleep(wait)
    except ImaError as exc:
        err = exc.code if exc.code is not None else "bad_response"
        return {"_err": err, "_msg": str(exc)}


def targets(state):
    kbs = state.get("kbs") or {}
    folders = state.get("folders") or {}
    if not isinstance(kbs, dict) or not isinstance(folders, dict):
        raise ValueError("REORG_STATE_INVALID: kbs/folders must be objects")
    if not kbs:
        raise ValueError("REORG_STATE_EMPTY")
    result = [(kb_id, kb_id, kb_name, "") for kb_name, kb_id in sorted(kbs.items())]
    for full_name, folder_id in sorted(folders.items()):
        kb_name = full_name.split("||", 1)[0]
        if kb_name not in kbs:
            raise ValueError(f"REORG_FOLDER_UNKNOWN_KB: {full_name}")
        result.append((kbs[kb_name], folder_id, kb_name, full_name))
    return result


def enumerate_snapshot(state_path, *, openapi=None, pace=None):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    rows, errors = [], []
    seen = set()
    for kb_id, folder_id, kb_name, folder_name in targets(state):
        cursor, cursors = "", set()
        while True:
            if cursor in cursors:
                errors.append({"kb": kb_name, "folder": folder_name, "error": "REPEATED_CURSOR"})
                break
            cursors.add(cursor)
            data = read_only_call("openapi/wiki/v1/get_knowledge_list", {
                "cursor": cursor, "limit": 50, "knowledge_base_id": kb_id, "folder_id": folder_id},
                openapi=openapi, pace=pace)
            if data.get("_err"):
                errors.append({"kb": kb_name, "folder": folder_name,
                               "error": str(data["_err"]), "message": str(data.get("_msg", ""))})
                break
            for item in data.get("knowledge_list") or []:
                if str(item.get("media_type")) == "99":
                    continue
                media_id = str(item.get("media_id") or "")
                if not media_id:
                    errors.append({"kb": kb_name, "folder": folder_name, "error": "MISSING_MEDIA_ID"})
                    continue
                if media_id in seen:
                    for row in rows:
                        if row["media_id"] == media_id:
                            row["duplicate_page_rows"] += 1
                            break
                    continue
                seen.add(media_id)
                rows.append({
                    "knowledge_base_id": kb_id, "knowledge_base_name": kb_name,
                    "folder_id": folder_id, "folder_name": folder_name,
                    "media_id": media_id, "media_type": item.get("media_type"),
                    "title": item.get("title"), "url_info": None, "url_info_error": None,
                    "duplicate_page_rows": 0,
                })
            if data.get("is_end", True) or not data.get("next_cursor"):
                break
            cursor = data["next_cursor"]
    for row in rows:
        data = read_only_call("openapi/wiki/v1/get_media_info", {"media_id": row["media_id"]},
                              openapi=openapi, pace=pace)
        if data.get("_err"):
            row["url_info_error"] = str(data["_err"])
        else:
            row["url_info"] = data.get("url_info") or None
            if not row["url_info"]:
                row["url_info_error"] = "URL_INFO_EMPTY"
    return sorted(rows, key=lambda row: row["media_id"]), errors


def write_snapshot(out, rows, errors):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    out.write_text(text, encoding="utf-8", newline="\n")
    report = {
        "schema_version": "ima-snapshot/v1", "read_only": True,
        "rows": len(rows), "unique_media_ids": len({r["media_id"] for r in rows}),
        "duplicate_page_rows": sum(r["duplicate_page_rows"] for r in rows),
        "errors": errors, "snapshot_sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
    }
    out.with_suffix(out.suffix + ".report.json").write_text(
        json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8", newline="\n")


def main(argv=None):
    global TELEMETRY
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, help="read-only reorg state input")
    parser.add_argument("--out", required=True)
    parser.add_argument("--telemetry", help="default: <out directory>/ima_telemetry.jsonl")
    args = parser.parse_args(argv)
    out, state = Path(args.out), Path(args.state)
    try:
        if out.resolve() == state.resolve() or out.with_suffix(out.suffix + ".report.json").resolve() == state.resolve():
            raise ValueError("OUTPUT_OVERWRITES_STATE")
        telemetry = Path(args.telemetry) if args.telemetry else out.parent / "ima_telemetry.jsonl"
        if telemetry.resolve() == state.resolve():
            raise ValueError("TELEMETRY_OVERWRITES_STATE")
        TELEMETRY = telemetry.expanduser()
        rows, errors = enumerate_snapshot(state)
        write_snapshot(out, rows, errors)
        failed = len(errors)
        print(f"IMA_SNAPSHOT: {'FAIL' if failed else 'PASS'} rows={len(rows)} errors={failed}")
        return 1 if failed else 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"IMA_SNAPSHOT: FAIL {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
