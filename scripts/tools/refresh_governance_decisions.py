#!/usr/bin/env python3
"""可选的治理决策来源核对/刷新工具（离线不执行网络调用）。

离线快照 `docs/evidence/ticket27-governance-decisions.json` 带 captured_at 与
issue URL；`--check` 用 gh 读取当前 issue id/title/url 并与快照比对，使改名、
编号或 URL 漂移可被发现。`--write` 用当前 gh 结果重写快照。
本脚本在 review-fix 环境只通过 --gh-script 注入桩测试，未联网、未调用 gh。
"""
import argparse
import datetime
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SNAPSHOT = REPO_ROOT / "docs/evidence/ticket27-governance-decisions.json"
DECISION_IDS = (15, 16, 17, 18, 19)
DEFAULT_REPO = "yyang2007/ima-organize"


def gh_prefix(args):
    if args.gh_script:
        return [sys.executable, str(Path(args.gh_script).expanduser().resolve())]
    return [args.gh]


def fetch(prefix, repo, issue_id):
    command = [*prefix, "issue", "view", str(issue_id), "--repo", repo,
               "--json", "number,title,url"]
    proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"gh issue view {issue_id} 失败（exit={proc.returncode}）："
                           f"{proc.stderr.strip() or proc.stdout.strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh issue view {issue_id} 返回非法 JSON：{exc}") from exc


def check(args):
    snapshot = Path(args.snapshot).expanduser().resolve()
    data = json.loads(snapshot.read_text(encoding="utf-8"))
    rows = data.get("decisions", [])
    ids = [row.get("id") for row in rows]
    failures = 0
    if len(ids) != len(DECISION_IDS) or set(ids) != set(DECISION_IDS):
        print(f"ID_SET_DRIFT expected={list(DECISION_IDS)} actual={ids}")
        failures += 1
    prefix = gh_prefix(args)
    by_id = {row.get("id"): row for row in rows}
    for issue_id in DECISION_IDS:
        row = by_id.get(issue_id)
        if row is None:
            continue
        live = fetch(prefix, args.repo, issue_id)
        source = row.get("source", "")
        label = f"issues/{issue_id} ({source})"
        if live.get("number") != issue_id:
            print(f"NUMBER_DRIFT\t{label}\texpected={issue_id}\tactual={live.get('number')}")
            failures += 1
        if live.get("url") != source:
            print(f"SOURCE_DRIFT\t{label}\texpected={source}\tactual={live.get('url')}")
            failures += 1
        if live.get("title") != row.get("title"):
            print(f"TITLE_DRIFT\t{label}\texpected={row.get('title')}\tactual={live.get('title')}")
            failures += 1
    print(f"CHECK decisions={len(rows)} failures={failures} captured_at={data.get('captured_at')}")
    return 1 if failures else 0


def write_snapshot(args):
    snapshot = Path(args.snapshot).expanduser().resolve()
    prefix = gh_prefix(args)
    decisions = []
    for issue_id in DECISION_IDS:
        live = fetch(prefix, args.repo, issue_id)
        if live.get("number") != issue_id:
            raise RuntimeError(f"issue 编号漂移：期望 {issue_id}，实际 {live.get('number')}")
        decisions.append({"id": issue_id, "source": live["url"], "title": live["title"]})
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    payload = {
        "schema_version": 2,
        "captured_at": now.isoformat(timespec="seconds"),
        "source_of_truth": "GitHub issue URL + id captured via gh; titles are snapshot evidence, not hardcoded expectations",
        "refresh": {
            "command": "python scripts/tools/refresh_governance_decisions.py --check",
            "write_command": "python scripts/tools/refresh_governance_decisions.py --write",
            "tool": "gh",
            "note": "Online refresh requires gh and network access; offline CI uses the annotated snapshot.",
        },
        "research_issues_excluded": [10, 11, 12, 13, 14],
        "decisions": decisions,
    }
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    print(f"WRITTEN {snapshot} decisions={len(decisions)} captured_at={payload['captured_at']}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="用 gh 当前结果与快照比对")
    mode.add_argument("--write", action="store_true", help="用 gh 当前结果重写快照")
    ap.add_argument("--snapshot", default=str(DEFAULT_SNAPSHOT))
    ap.add_argument("--gh", default="gh", help="gh 可执行文件路径（默认 PATH 中的 gh）")
    ap.add_argument("--gh-script", help="测试用 gh 兼容 Python 桩，不联网")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    args = ap.parse_args()
    try:
        return check(args) if args.check else write_snapshot(args)
    except (OSError, ValueError, RuntimeError, KeyError, json.JSONDecodeError) as exc:
        print(f"REFRESH_ERROR {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
