#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""spec28 #33 存量专题搬移：dry-run 计划 / 关卡化执行 seam / 搬移后只读核验。

设计要点（事实标注见下方注释）：
- 默认只产出计划（dry-run），绝不写 IMA、绝不改真实 state.json；只有显式
  ``--execute --confirm-token <plan-sha256>`` 才进入执行阶段。
- 本 spec 无真实 IMA 写权限：执行阶段是 seam。``--mover-results`` 提供
  old->new media_id 的写入回填（模拟 move_knowledge 的返回），未提供时用
  ``recording_seam`` 只记录意图。报告明确 ``real_ima_writes=false``。
- F18：move_knowledge 会改变 media_id；执行保存 ``media_id_mapping.jsonl``，
  核验阶段一律用 new_media_id，不用旧 id 做事后核验。
- ADR-0003：若搬移改写 state.imported 键（由 ``--url-rewrites`` 提供证据），
  必须先 append-only 写 ``url_ledger.jsonl``，再写 state 副本；顺序记入 events。
- 消费 #29 的 ima-snapshot/v1 枚举快照（避免重复枚举）与 #30 的规则文件
  （hit_keyword / 专题目标），不读取主工作区 <repo_root>。

用法：
  # 1) 默认 dry-run：产物 topic_move_plan.csv + topic_move_plan.json（含 sha256）
  python move_topics.py --orca-csv <csv> --potato-csv <csv> --target-map <json> \
      --ima-snapshot <jsonl> --state <state.json> --rules <candidate.json> --out-dir <dir>

  # 2) 人工确认 plan 后，带相同 sha256 执行（seam，不写真实 IMA）
  python move_topics.py ... --execute --confirm-token <sha> \
      [--mover-results <json>] [--url-rewrites <jsonl>] [--actor <name>]

  # 3) 搬移后只读核验（可独立运行；权威守卫另见 verify_pipeline.py）
  python move_topics.py --verify --plan <plan.json> --mapping <mapping.jsonl> \
      --post-snapshot <jsonl> --rules <candidate.json> --state <state.json> --out-dir <dir>
"""
import argparse
import csv
import hashlib
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rule_router as rr  # noqa: E402
from _spec28_io import read_jsonl  # noqa: E402
from _spec28_gates import self_test as gate_self_test, summarize  # noqa: E402

PLAN_CSV = "topic_move_plan.csv"
PLAN_JSON = "topic_move_plan.json"
MOVE_LOG = "topic_moves.jsonl"
MAPPING = "media_id_mapping.jsonl"
URL_LEDGER = "url_ledger.jsonl"
EVENTS = "events.jsonl"
EXEC_REPORT = "execute_report.json"
VERIFY_REPORT = "verify_report.json"
STATE_COPY = "state_after.json"

KNOWN_ACTIONS = {"move", "already_at_target", "missing_source", "ambiguous_source", "no_target"}
TOKEN_RE = re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]{40,})")
PLAN_FIELDS = ["topic", "old_media_id", "old_title", "src_kb", "src_folder", "src_folder_id",
               "dst_kb", "dst_folder", "dst_folder_id", "rule_target", "hit_keyword",
               "action", "reason_code"]


def append_line(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_targets(path):
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    topics = cfg.get("topics")
    if not isinstance(topics, dict) or not topics:
        raise ValueError("TARGET_MAP_EMPTY")
    for name, t in topics.items():
        for key in ("dst_kb", "dst_folder_id", "rule_target"):
            if not t.get(key):
                raise ValueError(f"TARGET_MAP_MISSING {name}.{key}")
    return cfg


def index_snapshot(rows):
    """按 media_id 与 (kb,folder) 建索引；重复 media_id 记入 ambiguous 集合。"""
    by_id, multi, by_folder = {}, set(), {}
    for row in rows:
        mid = str(row.get("media_id") or "")
        if not mid:
            continue
        if mid in by_id:
            multi.add(mid)
        by_id[mid] = row
        key = (row.get("knowledge_base_id"), row.get("folder_id"))
        by_folder.setdefault(key, set()).add(mid)
    return {"by_id": by_id, "multi": multi, "by_folder": by_folder}


def is_root(row):
    return (row.get("folder_id") == row.get("knowledge_base_id")
            or str(row.get("folder_name") or "") == "根")


def hit_keyword(title, topic_cfg, rules_cfg):
    """优先用 #30 规则判命中词；否则按专题词表 + 排除词兜底。"""
    try:
        target, kw = rr.route(title or "", rules_cfg, with_kw=True)
        if target == topic_cfg["rule_target"] and kw:
            return kw
    except Exception:
        pass
    text = rr.norm(title)
    if any(rr.norm(x) and rr.norm(x) in text for x in topic_cfg.get("exclude_keywords", [])):
        return ""
    for k in topic_cfg.get("keywords", []):
        nk = rr.norm(k)
        if nk and nk in text:
            return k
    return ""


def build_plan(args):
    targets = load_targets(args.target_map)["topics"]
    rules_cfg = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    snap = index_snapshot(read_jsonl(args.ima_snapshot))
    rows = []
    for topic in sorted(targets):
        t = targets[topic]
        csv_path = args.orca_csv if topic == "Orca" else args.potato_csv if topic == "土豆姐" else None
        if csv_path is None:
            continue
        with Path(csv_path).open(encoding="utf-8-sig", newline="") as f:
            source = list(csv.DictReader(f))
        for r in source:
            mid = str(r.get("media_id") or "")
            cur = snap["by_id"].get(mid)
            before_kb = cur.get("knowledge_base_id") if cur else r.get("src_kb", "")
            before_folder = (cur.get("folder_name") or cur.get("folder_id")) if cur else r.get("src_folder", "")
            before_fid = cur.get("folder_id") if cur else r.get("src_folder_id", "")
            if not mid:
                action, reason = "missing_source", "EMPTY_MEDIA_ID"
            elif mid in snap["multi"]:
                action, reason = "ambiguous_source", "DUP_MEDIA_ID_IN_SNAPSHOT"
            elif cur is None:
                action, reason = "missing_source", "SOURCE_NOT_IN_SNAPSHOT"
            elif (cur.get("knowledge_base_id") == t["dst_kb"]
                  and cur.get("folder_id") == t["dst_folder_id"]):
                action, reason = "already_at_target", "ALREADY_AT_TARGET"
            else:
                action, reason = "move", "TOPIC_SCATTERED"
            rows.append({
                "topic": topic, "old_media_id": mid, "old_title": r.get("title", ""),
                "src_kb": before_kb or "", "src_folder": before_folder or "", "src_folder_id": before_fid or "",
                "dst_kb": t["dst_kb"], "dst_folder": t.get("dst_folder_name", t["rule_target"]),
                "dst_folder_id": t["dst_folder_id"], "rule_target": t["rule_target"],
                "hit_keyword": hit_keyword(r.get("title", ""), t, rules_cfg),
                "action": action, "reason_code": reason,
            })
    return rows


def write_plan(args, rows):
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    plan_csv = out / PLAN_CSV
    with plan_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PLAN_FIELDS)
        w.writeheader()
        w.writerows(rows)
    by_action = {a: sum(1 for r in rows if r["action"] == a) for a in sorted(KNOWN_ACTIONS)}
    unaccounted = sum(1 for r in rows
                      if r["action"] not in KNOWN_ACTIONS
                      or (r["action"] not in ("move", "already_at_target") and not r["reason_code"]))
    plan = {
        "schema_version": "spec28-topic-move-plan/v1",
        "sha256": sha256_file(plan_csv),
        "rows": len(rows),
        "counts": dict(by_action, unaccounted=unaccounted),
        "inputs": {
            "orca_csv_sha256": sha256_file(args.orca_csv),
            "potato_csv_sha256": sha256_file(args.potato_csv),
            "target_map_sha256": sha256_file(args.target_map),
            "ima_snapshot_sha256": sha256_file(args.ima_snapshot),
            "rules_sha256": sha256_file(args.rules),
        },
        "write_backend": "none",
        "read_only": True,
    }
    (out / PLAN_JSON).write_text(json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                                 encoding="utf-8", newline="\n")
    print(f"DRY_RUN rows={len(rows)} moves={by_action['move']} "
          f"already={by_action['already_at_target']} unaccounted={unaccounted} "
          f"sha256={plan['sha256']}")
    return plan


def event(out, name):
    append_line(out / EVENTS, {"event": name, "at": time.time()})


def execute(args):
    out = Path(args.out_dir)
    plan_path = out / PLAN_JSON
    plan_csv = out / PLAN_CSV
    if not plan_path.exists() or not plan_csv.exists():
        print("PLAN_MISSING: 先跑 dry-run 生成计划", file=sys.stderr)
        return 2
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    live_sha = sha256_file(plan_csv)
    token = args.confirm_token or ""
    if live_sha != plan["sha256"] or token != plan["sha256"]:
        print(f"CONFIRM_TOKEN_MISMATCH: plan={plan['sha256']} live={live_sha} token={token}",
              file=sys.stderr)
        return 2
    state_path = Path(args.state).resolve()
    if (out / STATE_COPY).resolve() == state_path or (out / URL_LEDGER).resolve() == state_path:
        print("OUTPUT_OVERWRITES_STATE", file=sys.stderr)
        return 2

    rows = list(csv.DictReader(plan_csv.open(encoding="utf-8-sig")))
    moves = [r for r in rows if r["action"] == "move"]
    backend = "mover_results_seam" if args.mover_results else "recording_seam"
    id_map = {}
    if args.mover_results:
        raw = json.loads(Path(args.mover_results).read_text(encoding="utf-8"))
        id_map = {str(k): str(v) for k, v in raw.items() if v}

    out.mkdir(parents=True, exist_ok=True)
    moved = 0
    groups = {}
    for r in moves:
        key = (r["src_kb"], r["dst_kb"], r["dst_folder_id"])
        groups.setdefault(key, []).append(r)
    for (src_kb, dst_kb, dst_fid), batch_rows in groups.items():
        for i in range(0, len(batch_rows), args.batch):
            for r in batch_rows[i:i + args.batch]:
                new_id = id_map.get(r["old_media_id"], "")
                append_line(out / MOVE_LOG, {
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "actor": args.actor,
                    "topic": r["topic"], "old_media_id": r["old_media_id"],
                    "new_media_id": new_id, "title": r["old_title"],
                    "src_kb": src_kb, "src_folder": r["src_folder"],
                    "dst_kb": dst_kb, "dst_folder": r["dst_folder"],
                    "status": "seam_recorded", "error": "",
                })
                if new_id:
                    append_line(out / MAPPING, {
                        "old_media_id": r["old_media_id"], "new_media_id": new_id,
                        "topic": r["topic"], "dst_kb": dst_kb, "dst_folder_id": dst_fid,
                        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    })
                moved += 1

    applied = 0
    rewrites = read_jsonl(args.url_rewrites) if args.url_rewrites else []
    if rewrites:
        for rw in rewrites:
            append_line(out / URL_LEDGER, {
                "at": int(time.time()), "actor": args.actor,
                "channel": rw.get("channel", "topic_move"),
                "old_url": rw.get("old_url", ""), "new_url": rw.get("new_url", ""),
                "status": rw.get("status", "ok"),
            })
        event(out, "url_ledger_written")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        imported = dict(state.get("imported") or {})
        for rw in rewrites:
            old, new = rw.get("old_url"), rw.get("new_url")
            if rw.get("status") == "ok" and old in imported and new:
                imported[new] = imported.pop(old)
                applied += 1
        state_copy = dict(state)
        state_copy["imported"] = imported
        (out / STATE_COPY).write_text(
            json.dumps(state_copy, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8", newline="\n")
        event(out, "state_copy_written")

    report = {
        "schema_version": "spec28-topic-move-execute/v1",
        "real_ima_writes": False,
        "write_backend": backend,
        "actor": args.actor,
        "planned_moves": len(moves),
        "seam_recorded": moved,
        "batch": args.batch,
        "url_rewrites_provided": len(rewrites),
        "url_rewrites_applied": applied,
        "state_imported_unchanged": (applied == 0),
        "state_input_sha256": sha256_file(state_path),
        "confirm_token_matched": True,
    }
    (out / EXEC_REPORT).write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                                   encoding="utf-8", newline="\n")
    print(f"EXECUTE backend={backend} seam_recorded={moved} url_ledger_rows={len(rewrites)} "
          f"real_ima_writes=false")
    return 0


def verify(args):
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    rules_cfg = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    targets = load_targets(args.target_map)["topics"] if getattr(args, "target_map", None) else None

    mapping_rows = read_jsonl(args.mapping) if Path(args.mapping).exists() else []
    id_map = {str(r["old_media_id"]): str(r.get("new_media_id") or "") for r in mapping_rows}
    post = index_snapshot(read_jsonl(args.post_snapshot))

    plan_rows = list(csv.DictReader(Path(args.plan).with_name(PLAN_CSV).open(encoding="utf-8-sig")))
    rule_to_topic = {}
    if targets:
        for topic, t in targets.items():
            rule_to_topic[t["rule_target"]] = topic
        topics = list(targets)
    else:
        # 无 target-map 时从 plan 推断（兼容独立运行）
        topics = sorted({r["topic"] for r in plan_rows})
        for r in plan_rows:
            rule_to_topic[r["rule_target"]] = r["topic"]

    expected = {topic: set() for topic in topics}
    dst = {}
    for r in plan_rows:
        if r["action"] not in ("move", "already_at_target"):
            continue
        topic = r["topic"]
        expected[topic].add(id_map.get(r["old_media_id"], r["old_media_id"]))
        dst[topic] = r["dst_folder_id"]

    in_target = {t: 0 for t in topics}
    root_residual = {t: 0 for t in topics}
    outside = {t: 0 for t in topics}
    details = []
    for topic in topics:
        fid = dst.get(topic)
        # 目标库 kb 从 plan 推断
        kb = next((r["dst_kb"] for r in plan_rows if r["topic"] == topic), "")
        in_here = post["by_folder"].get((kb, fid), set())
        in_target[topic] = len(expected[topic] & in_here)
        for mid in sorted(expected[topic] - in_here):
            details.append({"topic": topic, "media_id": mid, "reason": "EXPECTED_NOT_IN_TARGET"})

    mid_to_topic = {}
    for topic, ids in expected.items():
        for mid in ids:
            mid_to_topic[mid] = topic

    for row in read_jsonl(args.post_snapshot):
        title = row.get("title", "")
        mid = str(row.get("media_id") or "")
        # 已登记为计划条目 -> 以 plan 归属为准（不再用标题重判，避免跨题关键词误归责）
        topic = mid_to_topic.get(mid)
        if topic is None:
            try:
                target, _ = rr.route(title or "", rules_cfg, with_kw=True)
            except Exception:
                target = ""
            topic = rule_to_topic.get(target)
        if not topic:
            continue
        if mid in post["by_folder"].get((row.get("knowledge_base_id"), dst.get(topic)), set()):
            continue
        if is_root(row):
            root_residual[topic] += 1
            details.append({"topic": topic, "media_id": mid, "reason": "TOPIC_RESIDUE_AT_ROOT"})
        else:
            outside[topic] += 1
            details.append({"topic": topic, "media_id": mid, "reason": "TOPIC_OUTSIDE_TARGET"})

    unaccounted = sum(1 for r in plan_rows
                      if r["action"] not in KNOWN_ACTIONS
                      or (r["action"] not in ("move", "already_at_target") and not r["reason_code"]))
    missing_evidence = sum(1 for r in plan_rows
                           if r["action"] == "move" and not id_map.get(r["old_media_id"]))

    state = json.loads(Path(args.state).read_text(encoding="utf-8"))
    cutoff = time.strftime("%Y-%m-%d")
    i2 = 0
    for url, v in (state.get("imported") or {}).items():
        if not isinstance(v, dict) or not TOKEN_RE.search(url):
            continue
        if str(v.get("date", ""))[:10] < cutoff:
            continue
        t = str(v.get("title", "") or "").strip()
        if (not t) or t.startswith("http") or t == url:
            i2 += 1

    # 把逐专题 / 逐不变量检查收口成单一结论；四类故障由 --self-test 覆盖。
    gates = []
    for topic in topics:
        sub_fail = (len(expected[topic]) - in_target[topic]
                    + root_residual[topic] + outside[topic])
        gates.append({"code": f"TOPIC:{topic}", "verdict": "PASS" if sub_fail == 0 else "FAIL",
                      "fail_count": sub_fail})
    for code, count in (("UNACCOUNTED", unaccounted), ("MISSING_EVIDENCE", missing_evidence)):
        gates.append({"code": code, "verdict": "PASS" if count == 0 else "FAIL",
                      "fail_count": count})
    fail = summarize(gates)["fail_count"]
    all_gates = gates + [{"code": "I2_NEW_SHELL", "verdict": "PASS" if i2 == 0 else "FAIL",
                          "fail_count": i2}]
    summary = summarize(all_gates)
    report = {
        "schema_version": "spec28-topic-move-verify/v1",
        "plan_sha256": plan["sha256"],
        "media_id_mapping_used": bool(mapping_rows),
        "in_target": in_target,
        "root_residual": root_residual,
        "outside_target": outside,
        "unaccounted": unaccounted,
        "missing_evidence": missing_evidence,
        "fail": fail,
        "overall": summary["verdict"],
        "i2_new_shell": i2,
        "cutoff": cutoff,
        "details": details,
        "post_snapshot_sha256": sha256_file(args.post_snapshot),
    }
    (out / VERIFY_REPORT).write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                                     encoding="utf-8", newline="\n")
    print(f"VERIFY {summary['verdict']} "
          f"FAIL={fail} I2_new_shell={i2} unaccounted={unaccounted} "
          f"root_residual={sum(root_residual.values())}")
    return 0 if summary["verdict"] == "PASS" else 1


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--orca-csv")
    ap.add_argument("--potato-csv")
    ap.add_argument("--target-map")
    ap.add_argument("--ima-snapshot")
    ap.add_argument("--state")
    ap.add_argument("--rules")
    ap.add_argument("--out-dir")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--confirm-token", default="")
    ap.add_argument("--mover-results")
    ap.add_argument("--url-rewrites")
    ap.add_argument("--actor", default="spec28-ticket33")
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--plan")
    ap.add_argument("--mapping")
    ap.add_argument("--post-snapshot")
    ap.add_argument("--self-test", action="store_true",
                    help="内置故障注入自检（正常绿、四类故障红）")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        return gate_self_test()
    if not args.out_dir:
        print("OUT_DIR_REQUIRED: --out-dir", file=sys.stderr)
        return 2
    try:
        if args.verify:
            if not args.plan or not args.post_snapshot or not args.rules or not args.state:
                print("VERIFY_INPUT_REQUIRED: --plan/--post-snapshot/--rules/--state", file=sys.stderr)
                return 2
            return verify(args)
        if args.execute:
            return execute(args)
        for name in ("orca_csv", "potato_csv", "target_map", "ima_snapshot", "state", "rules"):
            if not getattr(args, name):
                print(f"PLAN_INPUT_REQUIRED: --{name.replace('_', '-')}", file=sys.stderr)
                return 2
        plan = write_plan(args, build_plan(args))
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"MOVE_TOPICS FAIL: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
