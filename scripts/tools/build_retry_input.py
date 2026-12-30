#!/usr/bin/env python3
"""从 write_gateway backfill 报告精确生成重试输入（retro 第 4 条）。

背景：放量补入 1 条失败后，手工按 review_id 前缀 + 标题临时拼脚本取件，
误取了同账号另一篇已入库文章（duplicate，no-op）。本工具只按失败条自身的
og:url 三元组（hit_key）回原输入文件匹配，断言命中唯一且 review_id 一致，
不匹配即非零退出，不写输出文件。

用法：
  python scripts/tools/build_retry_input.py \
      --report <backfill_report.json> --input <original_items.jsonl> \
      --output <retry_items.jsonl> [--review-id <id> ...] [--manifest <json>]
      [--allow-dry-run-report] [--force]

退出码：0 成功；2 校验失败（不写输出）。
"""
import argparse
import json
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import write_gateway as gw  # noqa: E402  (gate_og_url: single URL->triple impl)

RETRY_STATUSES = ("fail", "budget_stopped")


class RetryInputError(RuntimeError):
    """取件校验失败：缺报告、三元组不匹配、命中不唯一等。"""


def _load_json(path, label):
    p = Path(path)
    if not p.is_file():
        raise RetryInputError(f"{label}_MISSING: {p}")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise RetryInputError(f"{label}_INVALID: {p}: {exc}")


def _load_items_with_raw(path):
    """返回 [(raw_line, item_dict)]；保持原始行不变，重试输入逐字复用。"""
    p = Path(path)
    if not p.is_file():
        raise RetryInputError(f"INPUT_MISSING: {p}")
    rows = []
    for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise RetryInputError(f"INPUT_LINE_INVALID: line {lineno}: {exc}")
        if not isinstance(item, dict):
            raise RetryInputError(f"INPUT_LINE_NOT_OBJECT: line {lineno}")
        rows.append((line, item))
    return rows


def _item_triple(item):
    gate = gw.gate_og_url(item.get("og_url") or item.get("url") or "")
    return gate["triple_key"] if gate.get("ok") else ""


def collect_failures(report):
    """从报告 results 提取失败/预算中止条目，并与顶层 failed 交叉核对。"""
    results = report.get("results")
    if not isinstance(results, list):
        raise RetryInputError("REPORT_RESULTS_MISSING")
    entries, seen = [], set()
    for row in results:
        res = row.get("result") or {}
        status = res.get("status")
        if status not in RETRY_STATUSES:
            continue
        triple = res.get("hit_key") or res.get("triple_key") or ""
        review_id = row.get("review_id") or res.get("review_id") or ""
        if not triple:
            raise RetryInputError(
                f"REPORT_FAILED_WITHOUT_TRIPLE: review_id={review_id or '-'} status={status}")
        if triple in seen:
            continue
        seen.add(triple)
        entries.append({"review_id": review_id, "triple": triple, "status": status,
                        "reason_code": res.get("reason_code", ""),
                        "title": row.get("title", "")})
    top_failed = report.get("failed")
    if isinstance(top_failed, list):
        top_ids = sorted(str(x.get("review_id") or "") for x in top_failed
                         if isinstance(x, dict) and x.get("status") in RETRY_STATUSES)
        got_ids = sorted(str(x["review_id"]) for x in entries)
        if top_ids != got_ids:
            raise RetryInputError(
                f"REPORT_FAILED_MISMATCH: top_failed={len(top_ids)} results_failed={len(got_ids)}")
    return entries


def build_retry_input(report_path, input_path, review_ids=None):
    """返回 (selected_rows, manifest)。selected_rows 为 [(raw_line, item, failure)]。"""
    report = _load_json(report_path, "REPORT")
    if report.get("dry_run"):
        raise RetryInputError("REPORT_IS_DRY_RUN: 干跑报告没有可重试的真实失败")
    failures = collect_failures(report)
    if review_ids:
        wanted = list(review_ids)
        known = {f["review_id"] for f in failures}
        missing = [rid for rid in wanted if rid not in known]
        if missing:
            raise RetryInputError(
                f"REVIEW_ID_NOT_IN_FAILED: {', '.join(missing)}")
        failures = [f for f in failures if f["review_id"] in set(wanted)]
    if not failures:
        raise RetryInputError("NO_FAILED_ITEMS_IN_REPORT")

    rows = _load_items_with_raw(input_path)
    by_triple = {}
    for raw, item in rows:
        triple = _item_triple(item)
        if triple:
            by_triple.setdefault(triple, []).append((raw, item))

    selected, manifest_entries = [], []
    for fail in failures:
        matches = by_triple.get(fail["triple"], [])
        if not matches:
            raise RetryInputError(
                f"RETRY_SOURCE_NOT_FOUND: triple={fail['triple']} review_id={fail['review_id']}")
        if len(matches) > 1:
            raise RetryInputError(
                f"RETRY_SOURCE_AMBIGUOUS: triple={fail['triple']} hits={len(matches)}")
        raw, item = matches[0]
        src_rid = str(item.get("review_id") or "")
        if src_rid and fail["review_id"] and src_rid != fail["review_id"]:
            raise RetryInputError(
                f"RETRY_REVIEW_ID_MISMATCH: triple={fail['triple']} "
                f"report={fail['review_id']} input={src_rid}")
        if _item_triple(item) != fail["triple"]:
            raise RetryInputError(f"RETRY_TRIPLE_MISMATCH: {fail['triple']}")
        selected.append((raw, item, fail))
        manifest_entries.append(dict(fail, account=item.get("account", ""),
                                     og_url=item.get("og_url") or item.get("url") or ""))

    manifest = {"report": str(Path(report_path)), "input": str(Path(input_path)),
                "selected": len(selected), "entries": manifest_entries}
    return selected, manifest


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--report", required=True, help="write_gateway backfill 报告 JSON")
    p.add_argument("--input", required=True, help="当时的输入 jsonl（回原文件精确取件）")
    p.add_argument("--output", required=True, help="重试输入 jsonl 输出路径")
    p.add_argument("--review-id", action="append", default=None,
                   help="只取指定 review_id（精确匹配，可重复；缺省取全部失败条）")
    p.add_argument("--manifest", default=None, help="取件清单 JSON（可选，便于审计）")
    p.add_argument("--force", action="store_true", help="允许覆盖已存在的输出文件")
    args = p.parse_args(argv)

    out = Path(args.output)
    if out.exists() and not args.force:
        print(f"OUTPUT_EXISTS: {out} (use --force to overwrite)", file=sys.stderr)
        return 2
    try:
        selected, manifest = build_retry_input(args.report, args.input, args.review_id)
    except RetryInputError as exc:
        print(f"RETRY_INPUT_ERROR: {exc}", file=sys.stderr)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        for raw, _item, _fail in selected:
            fh.write(raw.rstrip("\r\n") + "\n")
    if args.manifest:
        mp = Path(args.manifest)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(out), "selected": len(selected),
                      "entries": [{"review_id": e["review_id"], "triple": e["triple"],
                                   "reason_code": e["reason_code"]}
                                  for e in manifest["entries"]]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
