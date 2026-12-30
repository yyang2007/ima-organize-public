#!/usr/bin/env python3
"""只读汇总后台长跑运行态：冷却、等待器心跳、限流、任务映射、进程与流水线计数。

统一入口，避免每次排查跨 quota_state / plan_b_wait_state / 日志 / PowerShell 拼装。
只读：不写任何文件、不调用 IMA API、不联网。
退出码：0=输出成功；2=输入/路径错误。
"""
import argparse
import datetime as _dt
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline_status  # noqa: E402

WATCHED_PROCESS_KEYS = (
    "wait_plan_b_and_finish", "plan_b_md_backfill", "run_continuation",
    "monitor_continuation", "finish_plan_b", "finish_all_and_reconcile",
)
TAIL_LINES = 3


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _tail_lines(path, n=TAIL_LINES):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        return [line.rstrip("\r\n") for line in lines[-n:]]
    except OSError:
        return []


def _fmt_ts(epoch):
    if not epoch:
        return ""
    try:
        return _dt.datetime.fromtimestamp(float(epoch)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def discover_run_dir(root, explicit=None):
    """选择含运行态状态文件的最新 _automation_runs/<run> 目录。"""
    if explicit:
        p = Path(explicit)
        if p.is_absolute():
            return p.resolve()
        under_runs = root / "_automation_runs" / p
        return (under_runs if under_runs.is_dir() else root / p).resolve()
    base = root / "_automation_runs"
    if not base.is_dir():
        return None
    markers = ("quota_state.json", "plan_b_wait_state.json", "run_manifest.json")
    candidates = [p for p in sorted(base.iterdir())
                  if p.is_dir() and any((p / m).is_file() for m in markers)]
    return candidates[-1].resolve() if candidates else None


def _processes():
    try:
        import psutil
    except ImportError:
        return {"available": False, "items": []}
    items = []
    for p in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
        try:
            cl = " ".join(p.info["cmdline"] or [])
            if not any(k in cl for k in WATCHED_PROCESS_KEYS):
                continue
            items.append({
                "pid": p.info["pid"],
                "name": p.info["name"],
                "started_at": _fmt_ts(p.info["create_time"]),
                "cmd": cl[:240],
            })
        except Exception:
            continue
    items.sort(key=lambda x: x["pid"])
    return {"available": True, "items": items}


def _quota_scopes(quota):
    """拆分 quota_state 为 (content, articles) scope；兼容 schema2 与 v1 平铺。"""
    if not isinstance(quota, dict):
        return {}, {}
    scopes = quota.get("scopes")
    if isinstance(scopes, dict):
        return dict(scopes.get("content") or {}), dict(scopes.get("articles") or {})
    return dict(quota), {}


def collect(root, *, run_dir=None, include_processes=True):
    root = Path(root).expanduser().resolve()
    rdir = discover_run_dir(root, run_dir)
    quota = _read_json(rdir / "quota_state.json") if rdir else None
    waiter = _read_json(rdir / "plan_b_wait_state.json") if rdir else None
    legacy_articles = _read_json(rdir / "articles_limit_state.json") if rdir else None
    manifest = _read_json(rdir / "run_manifest.json") if rdir else None
    now = time.time()
    content_scope, articles = _quota_scopes(quota)
    if not articles and isinstance(legacy_articles, dict):
        articles = {
            "cooldown_until": legacy_articles.get("blocked_until"),
            "cooldown_reason": legacy_articles.get("reason") or "",
            "last_code": legacy_articles.get("reason_code") or legacy_articles.get("code") or "",
        }
    cooldown_until = float(content_scope.get("cooldown_until") or 0)
    blocked_until = float(articles.get("cooldown_until") or 0)
    pipeline = pipeline_status.collect(root)

    return {
        "generated_at": _fmt_ts(now),
        "run_root": str(root),
        "run_dir": str(rdir) if rdir else None,
        "cooldown": {
            "until": _fmt_ts(cooldown_until),
            "remaining_sec": round(max(0.0, cooldown_until - now)),
            "reason": content_scope.get("cooldown_reason", ""),
            "day": content_scope.get("day", ""),
            "day_count": content_scope.get("day_count", 0),
            "limits": content_scope.get("limits", {}),
        } if quota else None,
        "waiter": {
            "current_step": (waiter or {}).get("current_step", ""),
            "shelf_ok": (waiter or {}).get("shelf_ok"),
            "skey_expired": (waiter or {}).get("skey_expired"),
            "wait_started_at": (waiter or {}).get("wait_started_at", ""),
            "updated_at": (waiter or {}).get("updated_at", ""),
            "watched_files": len((waiter or {}).get("code_fingerprint") or {}),
            "heartbeat_tail": _tail_lines(rdir / "plan_b_wait_restart.log") if rdir else [],
        } if waiter else None,
        "articles_limit": {
            "until": _fmt_ts(blocked_until),
            "remaining_sec": round(max(0.0, blocked_until - now)),
            "reason_code": (articles or {}).get("last_code")
            or (articles or {}).get("reason_code", "")
            or (articles or {}).get("code", ""),
            "reason": (articles or {}).get("cooldown_reason")
            or (articles or {}).get("reason", ""),
            "hits": int((articles or {}).get("hits") or 0),
            "skipped": int((articles or {}).get("skipped") or 0),
        } if articles else None,
        "manifest": manifest,
        "monitor_events_tail": _tail_lines(rdir / "monitor_events.jsonl") if rdir else [],
        "pipeline": {
            "state_imported_count": pipeline["state"].get("imported_count"),
            "ledger_exists": pipeline["ledger"]["exists"],
            "pending_count": pipeline["pending"]["count"],
            "inventory_rows": pipeline["inventory"]["rows"],
        },
        "processes": _processes() if include_processes else {"available": False, "items": []},
    }


def summary(data):
    lines = ["RUN_STATUS %s" % data["generated_at"], "run_dir=%s" % data["run_dir"]]
    cd = data["cooldown"]
    if cd:
        lines.append("cooldown until=%s remaining=%ds day_count=%s reason=%s" %
                     (cd["until"], cd["remaining_sec"], cd["day_count"], cd["reason"]))
    w = data["waiter"]
    if w:
        lines.append("waiter step=%s shelf_ok=%s updated_at=%s watched=%d" %
                     (w["current_step"], w["shelf_ok"], w["updated_at"], w["watched_files"]))
        for line in w["heartbeat_tail"]:
            lines.append("  heartbeat: " + line)
    al = data["articles_limit"]
    if al:
        lines.append("articles_limit until=%s remaining=%ds reason=%s" %
                     (al["until"], al["remaining_sec"], al["reason_code"]))
    if data["manifest"]:
        lines.append("manifest keys=%s" % sorted(data["manifest"]))
    p = data["pipeline"]
    lines.append("pipeline imported=%s pending=%s inventory_rows=%s" %
                 (p["state_imported_count"], p["pending_count"], p["inventory_rows"]))
    ps = data["processes"]
    if ps["available"]:
        lines.append("processes=%d" % len(ps["items"]))
        for item in ps["items"]:
            lines.append("  pid=%s started=%s cmd=%s" %
                         (item["pid"], item["started_at"], item["cmd"]))
    else:
        lines.append("processes=unavailable(psutil missing or disabled)")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(ROOT), help="仓库根（默认本机工作区）")
    ap.add_argument("--run-dir", default=None, help="显式运行目录（默认自动发现最新）")
    ap.add_argument("--no-processes", action="store_true", help="跳过进程扫描")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    a = ap.parse_args(argv)
    root = Path(a.root).expanduser().resolve()
    if not root.is_dir():
        print("RUN_STATUS_INPUT_ERROR root missing: %s" % root, file=sys.stderr)
        return 2
    data = collect(root, run_dir=a.run_dir, include_processes=not a.no_processes)
    print(json.dumps(data, ensure_ascii=False, indent=2) if a.json else summary(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
