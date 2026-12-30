#!/usr/bin/env python3
"""周一 HTML 看板与每月待删清单（只读统计，不碰 IMA 写入）。

口径：
- 周看板统计窗口为「上周一 00:00 至周日 24:00」，四块固定为
  关键数字总览 / 规则匹配质量 / 待我处理清单 / 异常与运行状态。
- 每月待删清单列出 move_ledger 中已归位成功但旧 media_id 仍出现在
  IMA inventory 键表里的条目；IMA 无删除 API，本脚本只出清单。
- 所有路径注入，缺失数据显式标注「无数据」，不填 0 冒充观测值。
"""
import argparse
import html
import json
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEFAULT_STATE = REPO / "data" / "monitor" / "state.json"
DEFAULT_LEDGER = REPO / "_automation_runs" / "ledger"
DEFAULT_KEYS = REPO / "_automation_runs" / "2026-12-17" / "reconcile" / "ima_inventory_keys_20261225.jsonl"
DEFAULT_RUNS = REPO / "_automation_runs"
DEFAULT_RULES = REPO / "scripts" / "monitor" / "classify_rules.json"
DEFAULT_PAUSE = REPO / "config" / "pause.json"


def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _iter_jsonl(path):
    p = Path(path)
    if not p.is_file():
        return
    with p.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def _ts(row):
    at = row.get("at")
    if isinstance(at, (int, float)):
        return datetime.fromtimestamp(at)
    if isinstance(at, str):
        try:
            return datetime.fromisoformat(at.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _in_window(ts, start, end):
    return ts is not None and start <= ts < end


def last_week_window(today=None):
    """上周一 00:00 至周日 24:00（不含），返回 (start, end)。"""
    d = today or date.today()
    if isinstance(d, str):
        d = date.fromisoformat(d[:10])
    this_monday = d - timedelta(days=d.weekday())
    start = this_monday - timedelta(days=7)
    return datetime.combine(start, datetime.min.time()), datetime.combine(this_monday, datetime.min.time())


def _count_lines(path):
    p = Path(path)
    if not p.is_file():
        return None
    with p.open(encoding="utf-8", errors="replace") as fh:
        return sum(1 for line in fh if line.strip())


def _accounting(url_ledger):
    identified = ok = fail = fail_open = retry_links = 0
    for row in _iter_jsonl(url_ledger):
        rt = row.get("row_type") or row.get("status")
        if rt == "intent":
            identified += 1
        elif rt == "ok":
            ok += 1
        elif rt == "fail":
            fail += 1
            if row.get("fail_resolved") is not True:
                fail_open += 1
        elif rt == "retry":
            retry_links += 1
    return {"identified": identified, "ok": ok, "fail": fail,
            "fail_open": fail_open, "retry_links": retry_links,
            "unaccounted": max(0, identified - ok - fail)}


def _collect_status(run_root):
    try:
        proc = subprocess.run([sys.executable, str(REPO / "scripts" / "tools" / "run_status.py"),
                               "--json"], capture_output=True, text=True, timeout=30,
                              cwd=str(REPO), check=False)
        if proc.returncode == 0:
            return json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _collect_alerts(run_root, start, end):
    alerts = []
    root = Path(run_root)
    if not root.is_dir():
        return alerts
    for path in sorted(root.glob("*/alerts.jsonl")):
        try:
            d = date.fromisoformat(path.parent.name)
            if not (start.date() <= d <= end.date()):
                continue
        except ValueError:
            continue
        for row in _iter_jsonl(path):
            ts = _ts(row)
            if _in_window(ts, start, end):
                alerts.append(row)
    return alerts[-200:]


def _collect_run_reports(run_root, start, end):
    reports = []
    root = Path(run_root)
    if not root.is_dir():
        return reports
    for path in sorted(root.glob("*/run_report.json")):
        try:
            d = date.fromisoformat(path.parent.name)
            if not (start.date() <= d <= end.date()):
                continue
        except ValueError:
            continue
        rep = _read_json(path)
        if isinstance(rep, dict):
            reports.append({"dir": path.parent.name,
                            "exit_status": rep.get("exit_status"),
                            "guard_ok": (rep.get("guard") or {}).get("ok"),
                            "alerts": len(rep.get("alerts") or [])})
    return reports


def build_dashboard_data(*, start, end, state_path, ledger_dir, keys_path,
                         run_root, rules_path, pause_path):
    state = _read_json(state_path, {}) or {}
    url_ledger = Path(ledger_dir) / "url_ledger.jsonl"
    move_ledger = Path(ledger_dir) / "move_ledger.jsonl"
    pending_path = Path(ledger_dir) / "pending_urls.jsonl"
    rules = _read_json(rules_path, {}) or {}
    pause = _read_json(pause_path, {}) or {}

    window_ok = window_fail = window_fail_open = 0
    acc = _accounting(url_ledger)
    for row in _iter_jsonl(url_ledger):
        if not _in_window(_ts(row), start, end):
            continue
        rt = row.get("row_type") or row.get("status")
        if rt == "ok":
            window_ok += 1
        elif rt == "fail":
            window_fail += 1
            if row.get("fail_resolved") is not True:
                window_fail_open += 1

    move_by_channel = Counter()
    move_ok = move_fail = 0
    move_by_dst = Counter()
    for row in _iter_jsonl(move_ledger):
        if not _in_window(_ts(row), start, end):
            continue
        st = row.get("status")
        if st == "ok":
            move_ok += 1
            move_by_channel[row.get("channel") or "unknown"] += 1
            move_by_dst[row.get("dst_kb") or "unknown"] += 1
        elif st == "fail":
            move_fail += 1

    pending_status = Counter()
    pending_unresolved = 0
    for row in _iter_jsonl(pending_path):
        st = row.get("status") or "unknown"
        pending_status[st] += 1
        if st not in ("resolved", "imported"):
            pending_unresolved += 1

    alerts = _collect_alerts(run_root, start, end)
    reports = _collect_run_reports(run_root, start, end)
    status = _collect_status(run_root)
    pipeline = (status or {}).get("pipeline") or {}

    todo = []
    if pause.get("paused"):
        todo.append({"level": "HIGH", "item": f"自动写入已暂停（{pause.get('reason') or '原因未填写'}），需人工确认恢复"})
    if acc["unaccounted"]:
        todo.append({"level": "HIGH", "item": f"台账未闭合 intent {acc['unaccounted']} 条，须走 ledger_repair 修复"})
    if window_fail_open:
        todo.append({"level": "HIGH", "item": f"本周新增失败且未闭合 {window_fail_open} 条"})
    if any(a.get("credential_manual_update_required") for a in alerts):
        todo.append({"level": "HIGH", "item": "凭据失效需人工更新（不自动刷新）"})
    if pending_unresolved:
        todo.append({"level": "MEDIUM", "item": f"pending_urls 未解析 {pending_unresolved} 条（总数 {sum(pending_status.values())}）"})
    if ((status or {}).get("waiter") or {}).get("skey_expired"):
        todo.append({"level": "HIGH", "item": "微信读书 skey 已过期，需手动更新凭据"})
    cooldown = (status or {}).get("cooldown") or {}
    if cooldown.get("remaining_sec", 0) > 0:
        todo.append({"level": "MEDIUM", "item": f"接口冷却中，剩余 {cooldown['remaining_sec']} 秒（{cooldown.get('reason') or ''}）"})
    if not todo:
        todo.append({"level": "OK", "item": "无待处理项"})

    rules_count = len(rules.get("rules") or []) if isinstance(rules, dict) else 0
    return {
        "window": {"start": start.isoformat(timespec="seconds"),
                   "end": end.isoformat(timespec="seconds")},
        "sources": {"state": str(state_path), "url_ledger": str(url_ledger),
                    "move_ledger": str(move_ledger), "pending_urls": str(pending_path),
                    "inventory_keys": str(keys_path), "run_status": "scripts/tools/run_status.py --json",
                    "rules": str(rules_path), "pause": str(pause_path)},
        "overview": {
            "week_imported_ok": window_ok,
            "week_import_failed": window_fail,
            "week_moves_ok": move_ok,
            "week_moves_failed": move_fail,
            "state_imported_total": len(state.get("imported") or {}),
            "inventory_keys_total": _count_lines(keys_path),
            "ledger_identified": acc["identified"],
            "ledger_ok": acc["ok"],
            "ledger_fail": acc["fail"],
            "ledger_unaccounted": acc["unaccounted"],
        },
        "quality": {
            "rules_version": rules.get("version", "无数据") if isinstance(rules, dict) else "无数据",
            "rules_count": rules_count,
            "move_by_channel": dict(move_by_channel),
            "move_by_dst": dict(move_by_dst),
            "pending_status": dict(pending_status),
            "pending_unresolved": pending_unresolved,
        },
        "todo": todo,
        "runtime": {
            "paused": bool(pause.get("paused")),
            "shelf_ok": (status or {}).get("waiter", {}).get("skey_expired") is False
            if (status or {}).get("waiter") else None,
            "skey_expired": ((status or {}).get("waiter") or {}).get("skey_expired"),
            "cooldown_remaining_sec": cooldown.get("remaining_sec", 0),
            "cooldown_reason": cooldown.get("reason", ""),
            "day_count": cooldown.get("day_count"),
            "pipeline": pipeline,
            "alerts_in_window": len(alerts),
            "alert_samples": alerts[-5:],
            "run_reports": reports,
        },
    }


def render_html(data):
    e = html.escape
    ov = data["overview"]
    q = data["quality"]
    rt = data["runtime"]
    w = data["window"]
    src = data["sources"]

    def kv_table(pairs):
        rows = "".join(f"<tr><td>{e(str(k))}</td><td>{e(str(v))}</td></tr>" for k, v in pairs)
        return f"<table><tbody>{rows}</tbody></table>"

    def dist_table(d):
        if not d:
            return "<p class='muted'>无数据</p>"
        return kv_table(sorted(d.items(), key=lambda x: -x[1]))

    todo_rows = "".join(
        f"<li class='{e(str(t['level']).lower())}'><span class='tag'>{e(str(t['level']))}</span>{e(str(t['item']))}</li>"
        for t in data["todo"])
    alert_rows = "".join(f"<tr><td>{e(str(a.get('severity') or a.get('code') or ''))}</td>"
                         f"<td>{e(str(a.get('code') or ''))}</td>"
                         f"<td>{e(str(a.get('reason') or a.get('reason_codes') or ''))[:240]}</td></tr>"
                         for a in rt["alert_samples"]) or "<tr><td colspan='3'>无数据</td></tr>"
    report_rows = "".join(f"<tr><td>{e(str(r['dir']))}</td><td>{e(str(r['exit_status']))}</td>"
                          f"<td>{e(str(r['guard_ok']))}</td><td>{e(str(r['alerts']))}</td></tr>"
                          for r in rt["run_reports"]) or "<tr><td colspan='4'>窗口内无 run_report.json</td></tr>"
    pipeline = rt["pipeline"]
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>IMA 周看板 {e(w['start'][:10])} ~ {e(w['end'][:10])}</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--line:#e3e6ea;--ink:#1c2430;--muted:#6b7684;--accent:#2563eb;--hi:#c2410c;--ok:#15803d}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif}}
main{{max-width:1120px;margin:0 auto;padding:24px}}h1{{font-size:22px;margin:0 0 6px}}h2{{font-size:16px;margin:0 0 12px}}
.sub{{color:var(--muted);margin-bottom:20px}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:14px}}
.metric{{display:flex;justify-content:space-between;border-bottom:1px dashed var(--line);padding:6px 0}}
.metric b{{font-size:17px}}.muted{{color:var(--muted)}}table{{width:100%;border-collapse:collapse;font-size:13px}}
td,th{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}}td:last-child{{text-align:right}}
ul{{list-style:none;padding:0;margin:0}}li{{padding:8px 10px;border:1px solid var(--line);border-radius:6px;margin-bottom:8px}}
li.high{{border-color:#f3b18b;background:#fff7f2}}li.medium{{border-color:#f3d38b;background:#fffbf0}}
li.ok{{border-color:#b7e3c6;background:#f4fbf6}}.tag{{display:inline-block;font-size:11px;font-weight:600;padding:1px 6px;border-radius:4px;margin-right:8px;background:#e9edf3}}
code{{font-size:11px;color:var(--muted);word-break:break-all}}.src{{margin-top:16px;font-size:12px;color:var(--muted)}}
</style></head><body><main>
<h1>IMA 知识库周看板</h1>
<div class="sub">统计窗口：{e(w['start'])} 至 {e(w['end'])}（上周一 00:00 至周日 24:00） · 自动生成，只读统计</div>

<section><h2>1. 关键数字总览</h2><div class="grid">
<div>{kv_table([('本周网关入库 ok', ov['week_imported_ok']),('本周入库 fail', ov['week_import_failed']),
('本周归位 ok', ov['week_moves_ok']),('本周归位 fail', ov['week_moves_failed'])]) }</div>
<div>{kv_table([('state.imported 总数', ov['state_imported_total']),('IMA inventory 键数', ov['inventory_keys_total'] if ov['inventory_keys_total'] is not None else '无数据'),
('url_ledger identified', ov['ledger_identified']),('url_ledger ok / fail', f"{ov['ledger_ok']} / {ov['ledger_fail']}")]) }</div>
</div></section>

<section><h2>2. 规则匹配质量</h2><div class="grid">
<div><h3>规则表</h3>{kv_table([('版本', q['rules_version']),('规则条数', q['rules_count']),('未解析 pending', q['pending_unresolved'])]) }</div>
<div><h3>本周归位通道</h3>{dist_table(q['move_by_channel'])}</div>
<div><h3>本周归位目标库</h3>{dist_table(q['move_by_dst'])}</div>
<div><h3>pending 状态分布</h3>{dist_table(q['pending_status'])}</div>
</div></section>

<section><h2>3. 待我处理清单</h2><ul>{todo_rows}</ul></section>

<section><h2>4. 异常与运行状态</h2><div class="grid">
<div>{kv_table([('暂停闸门', 'ON' if rt['paused'] else 'OFF'),('shelf_ok', rt['shelf_ok']),
('skey_expired', rt['skey_expired']),('冷却剩余秒', rt['cooldown_remaining_sec']),
('冷却原因', rt['cooldown_reason'] or '无'),('当日调用计数', rt['day_count']),
('窗口内告警数', rt['alerts_in_window']),('pending_count', pipeline.get('pending_count')),
('inventory_rows', pipeline.get('inventory_rows'))]) }</div>
<div><h3>窗口内 run_report</h3><table><thead><tr><th>目录</th><th>exit</th><th>guard</th><th>alerts</th></tr></thead><tbody>{report_rows}</tbody></table></div>
</div>
<h3>最近告警样本</h3><table><thead><tr><th>severity</th><th>code</th><th>reason</th></tr></thead><tbody>{alert_rows}</tbody></table>
</section>

<div class="src">数据来源：<code>{e(json.dumps(src, ensure_ascii=False))}</code></div>
</main></body></html>
"""


def build_delete_list(*, keys_path, ledger_dir):
    keys = set()
    for row in _iter_jsonl(keys_path):
        mid = row.get("media_id")
        if mid:
            keys.add(str(mid))
    rows = []
    for r in _iter_jsonl(Path(ledger_dir) / "move_ledger.jsonl"):
        if r.get("status") != "ok":
            continue
        old = str(r.get("old_media_id") or "")
        if old and old in keys:
            rows.append({"old_media_id": old, "new_media_id": r.get("new_media_id") or "",
                         "title": r.get("title") or "", "dst_kb": r.get("dst_kb") or "",
                         "at": r.get("at")})
    return {"inventory_keys": str(keys_path), "inventory_key_count": len(keys),
            "candidate_count": len(rows), "candidates": rows}


def render_delete_md(data):
    lines = ["# IMA 待删清单（仅提示，不执行删除）", "",
             f"- 库存键表：`{data['inventory_keys']}`（{data['inventory_key_count']} 条）",
             f"- 候选重复旧条目：{data['candidate_count']} 条",
             "- 判定口径：`move_ledger` 中 `status=ok` 且 `old_media_id` 仍存在于 IMA inventory 键表",
             "- IMA 无删除 API，需人工在客户端删除；本任务不自动删除任何条目", "",
             "| 旧 media_id | 标题 | 目标库 | 时间 |",
             "|---|---|---|---|"]
    for r in data["candidates"]:
        lines.append(f"| `{r['old_media_id']}` | {str(r['title']).replace('|', '｜')} | {r['dst_kb']} | {r['at']} |")
    if not data["candidates"]:
        lines.append("| （无） | | | |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command")
    d = sub.add_parser("weekly-dashboard", help="生成上周一至周日的 HTML 看板")
    d.add_argument("--out", required=True)
    d.add_argument("--window-end", default=None, help="截止日期 YYYY-MM-DD（默认今天）")
    d.add_argument("--state", default=str(DEFAULT_STATE))
    d.add_argument("--ledger-dir", default=str(DEFAULT_LEDGER))
    d.add_argument("--inventory-keys", default=str(DEFAULT_KEYS))
    d.add_argument("--run-root", default=str(DEFAULT_RUNS))
    d.add_argument("--rules", default=str(DEFAULT_RULES))
    d.add_argument("--pause", default=str(DEFAULT_PAUSE))
    d.add_argument("--report", default=None, help="可选 JSON 数据落点")
    m = sub.add_parser("monthly-delete-list", help="生成待删清单 Markdown")
    m.add_argument("--out", required=True)
    m.add_argument("--inventory-keys", default=str(DEFAULT_KEYS))
    m.add_argument("--ledger-dir", default=str(DEFAULT_LEDGER))
    m.add_argument("--report", default=None)
    args = ap.parse_args(argv)
    if args.command == "weekly-dashboard":
        start, end = last_week_window(args.window_end)
        data = build_dashboard_data(start=start, end=end, state_path=args.state,
                                    ledger_dir=args.ledger_dir, keys_path=args.inventory_keys,
                                    run_root=args.run_root, rules_path=args.rules,
                                    pause_path=args.pause)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_html(data), encoding="utf-8")
        if args.report:
            Path(args.report).parent.mkdir(parents=True, exist_ok=True)
            Path(args.report).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                                         encoding="utf-8")
        print(json.dumps({"command": "weekly-dashboard", "out": str(out),
                          "window": data["window"], "overview": data["overview"]},
                         ensure_ascii=False))
        return 0
    if args.command == "monthly-delete-list":
        data = build_delete_list(keys_path=args.inventory_keys, ledger_dir=args.ledger_dir)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_delete_md(data), encoding="utf-8")
        if args.report:
            Path(args.report).parent.mkdir(parents=True, exist_ok=True)
            Path(args.report).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                                         encoding="utf-8")
        print(json.dumps({"command": "monthly-delete-list", "out": str(out),
                          "candidate_count": data["candidate_count"]}, ensure_ascii=False))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
