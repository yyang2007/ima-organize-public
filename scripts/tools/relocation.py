#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""spec #34 / ticket #36：专题与常规分类归位编排（端到端）。

设计约束（权威源见脚注）：
- import 期零副作用：只构造 Path 常量、导入共享 helper，不读凭据、不写文件、不联网。
- 唯一写入口是 V1 统一写入网关 ``write_gateway.WriteGateway.move_item``；
  本模块绝不直调 IMA OpenAPI，也不直写 state.imported。
- 复用单一规则口径 ``rule_router``（含只读 ``matches_all`` 多解审计）与
  ``build_mapping.classify`` 的「已解析」定义（ADR-0001）；不复制逻辑。
- 台账先于 state/IMA：网关的 move_ledger intent 行先落盘，成功终态行与
  media_id_mapping 随后写入；本模块只在确认台账存在终态 ok 行后才更新 reorg state。
- dry-run 默认：plan 只产出计划/异常清单/摘要（不写 stats、不碰 IMA/state）；
  execute 需 plan CSV 实时 sha == plan.json sha == --confirm-token；
  --auto 供 V4 日常编排在全部前置条件通过后免人工令牌调用，仍写执行摘要。
- 核验使用 mapping 的 new_media_id；离线执行如实标注「未实网确认」，
  verify_pipeline.py 以 --offline 只读运行，不伪造在线结论。

脚注（事实来源）：
- issue #36 验收标准：仅移满足前置条件条目，多解/无目标/无匹配逐条列出不搬；
  old->new media_id 映射；台账先于 state；旧入口收敛；verify_pipeline FAIL=0 且 I2=0。
- ADR-0001 / build_mapping.py:79-101：已解析 = 非 URL/非坏标题 + 900s 窗口。
- ADR-0005 决策一：一级夹不同才算 MULTI_MATCH，二级夹差异只记录。
- data/gold/spec28_topic_rules_candidate.json + data/topics/spec28_topic_targets.json：
  专题规则与目标夹必须同源，漂移即 fail closed。

CLI:
  python scripts/tools/relocation.py plan --kind topic|regular|both --snapshot <jsonl> \
      --out-dir <dir> [--rules <v6.json>] [--topic-rules <candidate.json>] \
      [--target-map <targets.json>] [--folders <reorg.json>] [--monitor-state <state.json>] \
      [--run-dir <dir>] [--uncat-kb <id>] [--min-age N] [--now <epoch>]
  python scripts/tools/relocation.py execute --plan <relocation_plan.json> \
      [--confirm-token <sha> | --auto] --ledger-dir <dir> --reorg <reorg.json> \
      [--gateway-factory <file.py:attr>] [--api-cjs <adapter>] [--budget N] \
      [--max-moves N] [--actor <name>]
  python scripts/tools/relocation.py verify --plan <relocation_plan.json> \
      --mapping <media_id_mapping.jsonl> --post-snapshot <jsonl> --state <state.json> \
      --reorg <reorg.json> --ledger-dir <dir> --out-dir <dir>
  python scripts/tools/relocation.py --self-test
"""
import argparse
import csv
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
REPO_ROOT = TOOLS.parents[1]
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import build_mapping as bm  # noqa: E402  (已解析口径唯一实现)
import rule_router as rr  # noqa: E402  (唯一匹配口径 + matches_all)
import write_gateway as wg  # noqa: E402  (唯一写入口)
from _spec28_gates import summarize  # noqa: E402
from _spec28_io import read_jsonl  # noqa: E402
from move_topics import (hit_keyword, index_snapshot, is_root,  # noqa: E402
                         load_targets, sha256_file)

PLAN_CSV = "relocation_plan.csv"
PLAN_JSON = "relocation_plan.json"
EXCEPTIONS_CSV = "relocation_exceptions.csv"
EXEC_REPORT = "relocation_execute_report.json"
VERIFY_REPORT = "relocation_verify_report.json"
DEFAULT_LEDGER_DIR = REPO_ROOT / "_automation_runs" / "ledger"
def _public_asset(path):
    """公开库脱敏快照的默认资产解析：仓库根 data/ 不存在时回退到 fixtures/public 同名文件。

    生产工作区 data/ 存在，始终走生产文件；公开 clone 没有 data/，默认参数指向脱敏 fixture。
    """
    if path.exists():
        return path
    try:
        rel = path.relative_to(REPO_ROOT)
    except ValueError:
        return path
    alt = REPO_ROOT / "fixtures" / "public" / rel
    return alt if alt.exists() else path

DEFAULT_TOPIC_RULES = _public_asset(REPO_ROOT / "data/gold/spec28_topic_rules_candidate.json")
DEFAULT_TARGET_MAP = _public_asset(REPO_ROOT / "data/topics/spec28_topic_targets.json")
DEFAULT_RULES = REPO_ROOT / "scripts/monitor/classify_rules.json"
DEFAULT_FOLDERS = _public_asset(REPO_ROOT / "data/reorganize/.ima_reorg.state.json")
DEFAULT_MONITOR_CONFIG = _public_asset(REPO_ROOT / "scripts/monitor/config.json")
VERIFY_PIPELINE = TOOLS / "verify_pipeline.py"

KINDS = ("topic", "regular", "both")
ACTIONS = ("move", "already_at_target")
BUCKETS = ("no_match", "no_target", "multi_match", "not_parsed",
           "ambiguous_source", "missing_source")
PLAN_FIELDS = ["kind", "topic", "old_media_id", "title", "src_kb", "src_fid", "src_folder",
               "dst_kb", "dst_fid", "dst_folder", "rule_target", "hit_keyword", "action",
               "reason_code", "reason_detail"]
EXCEPTION_FIELDS = ["bucket", "kind", "topic", "old_media_id", "title",
                    "reason_code", "reason_detail"]
TOKEN_RE = re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]{40,})")


# ---------------------------------------------------------------------------
# 只读基础工具
# ---------------------------------------------------------------------------
def _read_jsonl_optional(path):
    p = Path(path) if path else None
    return read_jsonl(p) if p and p.is_file() else []


def _sha_or_empty(path):
    p = Path(path) if path else None
    return sha256_file(p) if p and p.is_file() else ""


def _uncat_kb(path=None):
    """未分类库 id 从 monitor config 读取；绝不硬编码 ima_kb_* 字面量。"""
    cfg_path = Path(path) if path else DEFAULT_MONITOR_CONFIG
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        return str((cfg.get("knowledge_base") or {}).get("kb_id") or "")
    except (OSError, ValueError):
        return ""


def load_topic_spec(rules_path, target_map_path):
    """加载专题候选规则 + 目标映射，并校验同源一致；漂移即 fail closed。

    目标夹 kb/fid 来自 target-map，专题词/排除词来自候选 rules[0:2] 的
    ``topic`` 字段；两处不一致时拒绝规划，避免「规则说 A、搬去 B」。
    """
    cfg = rr.load_rules(Path(rules_path))
    tmap = load_targets(target_map_path)
    targets = tmap["topics"]
    by_topic = {}
    for rule in cfg.get("rules", []):
        name = rule.get("topic")
        if name in targets:
            by_topic.setdefault(name, []).append(rule)
    for name, target in targets.items():
        candidates = by_topic.get(name, [])
        if len(candidates) != 1:
            raise ValueError(f"TOPIC_RULE_DRIFT:{name}:rules={len(candidates)}")
        rule = candidates[0]
        if str(rule.get("target") or "") != str(target.get("rule_target") or ""):
            raise ValueError(f"TOPIC_RULE_DRIFT:{name}:target")
        for field in ("keywords", "exclude_keywords"):
            left = {rr.norm(x) for x in (rule.get(field) or [])}
            right = {rr.norm(x) for x in (target.get(field) or [])}
            if left != right:
                raise ValueError(f"TOPIC_RULE_DRIFT:{name}:{field}")
    meta = cfg.get("spec28_topic_priority") or {}
    if meta:
        for name, rules in by_topic.items():
            for rule in rules:
                if int(rule.get("priority", 0)) != int(meta.get("priority", 0)):
                    raise ValueError(f"TOPIC_RULE_DRIFT:{name}:priority")
    return {"rules": cfg, "targets": targets, "topic_rules": by_topic,
            "target_map": tmap}


def _row(title, kind, topic, item, dst_kb="", dst_fid="", dst_folder="",
         rule_target="", hit_keyword="", action="", reason_code="", reason_detail=""):
    return {
        "kind": kind, "topic": topic,
        "old_media_id": str(item.get("media_id") or ""), "title": title,
        "src_kb": str(item.get("knowledge_base_id") or ""),
        "src_fid": str(item.get("folder_id") or ""),
        "src_folder": str(item.get("folder_name") or ""),
        "dst_kb": str(dst_kb or ""), "dst_fid": str(dst_fid or ""),
        "dst_folder": str(dst_folder or ""), "rule_target": str(rule_target or ""),
        "hit_keyword": str(hit_keyword or ""), "action": action,
        "reason_code": reason_code, "reason_detail": reason_detail,
    }


def _exception(bucket, r, reason_code, detail=""):
    return {"bucket": bucket, "kind": r["kind"], "topic": r["topic"],
            "old_media_id": r["old_media_id"], "title": r["title"],
            "reason_code": reason_code, "reason_detail": str(detail)[:300]}


def _l1(target):
    return str(target or "").split("||", 1)[0].strip()


def decide_topic(item, spec):
    """专题前置条件：命中专题词（排除词生效）；目标夹来自 target-map。"""
    title = str(item.get("title") or "")
    r = _row(title, "topic", "", item)
    hits = []
    for topic, rules in sorted(spec["topic_rules"].items()):
        sub_cfg = {"rules": rules, "default_target": spec["rules"].get("default_target", "")}
        for target, keyword, _rule in rr.matches_all(title, sub_cfg):
            hits.append((topic, target, keyword))
    if not hits:
        return None, _exception("no_match", r, "TOPIC_KEYWORD_NOT_HIT")
    topics = sorted({h[0] for h in hits})
    if len(topics) > 1:
        detail = "; ".join(f"{t}:{k}" for t, _target, k in hits)
        return None, _exception("multi_match", r, "TOPIC_MULTI_MATCH", detail)
    topic = topics[0]
    target = spec["targets"][topic]
    r["topic"] = topic
    r["rule_target"] = str(target.get("rule_target") or "")
    r["hit_keyword"] = hits[0][2]
    r["dst_kb"] = str(target.get("dst_kb") or "")
    r["dst_fid"] = str(target.get("dst_folder_id") or "")
    r["dst_folder"] = str(target.get("dst_folder_name") or r["rule_target"])
    if not (r["dst_kb"] and r["dst_fid"] and r["rule_target"]):
        return None, _exception("no_target", r, "TOPIC_TARGET_MAP_INCOMPLETE")
    if (item.get("knowledge_base_id") == r["dst_kb"]
            and item.get("folder_id") == r["dst_fid"]):
        r["action"] = "already_at_target"
        r["reason_code"] = "ALREADY_AT_TARGET"
    else:
        r["action"] = "move"
        r["reason_code"] = "TOPIC_KEYWORD_HIT"
    return r, None


def decide_regular(item, cfg, folders, kbs, imp_times, prog_times, min_age,
                   uncat_kb, now_fn):
    """常规前置条件：未分类根 + 已解析 + 单一规则首中 + 目标可解析。

    专题/常规同源的「已解析」判定直接复用 build_mapping.classify；多解只作审计
    分桶，首中目标仍由 rule_router.route_detail 决定（ADR-0005 决策一）。
    """
    title = str(item.get("title") or "")
    r = _row(title, "regular", "", item)
    ready, waiting, too_young, unknown = bm.classify(
        [item], cfg, min_age, imp_times, prog_times, now_fn=now_fn)
    if not ready:
        code = "NOT_PARSED_WAITING" if waiting else "NOT_PARSED_TOO_YOUNG"
        detail = f"time_unknown={unknown}"
        return None, _exception("not_parsed", r, code, detail)
    target, keyword, rule = rr.route_detail(title, cfg)
    r["rule_target"] = str(target or "")
    r["hit_keyword"] = str(keyword or "")
    if rule is None:
        return None, _exception("no_match", r, "DEFAULT_TARGET_EXCLUDED",
                                f"default_target={target}")
    matches = rr.matches_all(title, cfg)
    l1s = sorted({_l1(m[0]) for m in matches})
    targets = sorted({str(m[0]) for m in matches})
    if len(l1s) > 1:
        return None, _exception("multi_match", r, "MULTI_MATCH_L1", ", ".join(targets))
    if len(targets) > 1:
        r["reason_detail"] = "SECONDARY_MULTI_RECORD_ONLY:" + ",".join(targets)
    resolved = rr.resolve(target, folders)
    if not resolved:
        return None, _exception("no_target", r, "NO_FOLDER_FOR_TARGET", target)
    top, _sub, fid = resolved
    dk = kbs.get(top)
    if not dk:
        return None, _exception("no_target", r, "NO_KB_FOR_TARGET", top)
    r["dst_kb"] = str(dk)
    r["dst_fid"] = str(fid)
    r["dst_folder"] = target
    if (item.get("knowledge_base_id") == uncat_kb
            and item.get("folder_id") == fid):
        r["action"] = "already_at_target"
        r["reason_code"] = "ALREADY_AT_TARGET"
    else:
        r["action"] = "move"
        r["reason_code"] = "SINGLE_RULE_MATCH"
    return r, None


def build_plan(args, now_fn=None, spec=None):
    """产出计划/异常/摘要；只读，不写 stats，不改 state，不连 IMA。"""
    clock = now_fn if now_fn is not None else (
        (lambda: float(args.now)) if getattr(args, "now", None) is not None else time.time)
    kind = args.kind
    if kind not in KINDS:
        raise ValueError(f"KIND_INVALID:{kind}")
    rows, exceptions = [], []
    snap = index_snapshot(read_jsonl(args.snapshot))
    inputs = {"snapshot_sha256": sha256_file(args.snapshot)}

    if kind in ("topic", "both"):
        spec = spec or load_topic_spec(args.topic_rules, args.target_map)
        inputs["topic_rules_sha256"] = sha256_file(args.topic_rules)
        inputs["target_map_sha256"] = sha256_file(args.target_map)
        for mid in sorted(snap["by_id"]):
            item = snap["by_id"][mid]
            r, exc = decide_topic(item, spec)
            if mid in snap["multi"]:
                exceptions.append(_exception("ambiguous_source", r or _row(
                    str(item.get("title") or ""), "topic", "", item),
                    "DUP_MEDIA_ID_IN_SNAPSHOT"))
                continue
            if exc:
                exceptions.append(exc)
            elif r:
                rows.append(r)
    if kind in ("regular", "both"):
        cfg = rr.load_rules(Path(args.rules))
        state = json.loads(Path(args.folders).read_text(encoding="utf-8")) if args.folders else {}
        folders = state.get("folders") or {}
        kbs = state.get("kbs") or {}
        uncat = args.uncat_kb or _uncat_kb()
        min_age = (args.min_age if args.min_age is not None
                   else int(cfg.get("min_age_seconds", 900)))
        imp_times = bm.import_time_index(args.monitor_state)
        prog_times = bm.progress_time_index(args.run_dir) if args.run_dir else {}
        inputs["rules_sha256"] = sha256_file(args.rules)
        inputs["folders_sha256"] = _sha_or_empty(args.folders)
        inputs["monitor_state_sha256"] = _sha_or_empty(args.monitor_state)
        for mid in sorted(snap["by_id"]):
            item = snap["by_id"][mid]
            if not is_root(item) or str(item.get("knowledge_base_id") or "") != uncat:
                continue  # 常规分类只处理未分类库根
            r, exc = decide_regular(item, cfg, folders, kbs, imp_times, prog_times,
                                    min_age, uncat, clock)
            if mid in snap["multi"]:
                base = r or _row(str(item.get("title") or ""), "regular", "", item)
                exceptions.append(_exception("ambiguous_source", base, "DUP_MEDIA_ID_IN_SNAPSHOT"))
                continue
            if exc:
                exceptions.append(exc)
            elif r:
                rows.append(r)

    rows.sort(key=lambda x: (x["kind"], x["rule_target"], x["old_media_id"]))
    exceptions.sort(key=lambda x: (x["bucket"], x["kind"], x["old_media_id"]))
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    csv_path = out / PLAN_CSV
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=PLAN_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with (out / EXCEPTIONS_CSV).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=EXCEPTION_FIELDS)
        writer.writeheader()
        writer.writerows(exceptions)
    counts = {a: sum(1 for r in rows if r["action"] == a) for a in ACTIONS}
    buckets = {b: sum(1 for e in exceptions if e["bucket"] == b) for b in BUCKETS}
    plan = {
        "schema_version": "spec34-relocation-plan/v1",
        "kind": kind, "sha256": sha256_file(csv_path),
        "rows": len(rows), "counts": dict(counts, exceptions=len(exceptions)),
        "buckets": buckets, "inputs": inputs,
        "write_backend": "write_gateway", "read_only": True,
        "min_age_seconds": (args.min_age if args.min_age is not None
                            else int(rr.load_rules(Path(args.rules)).get("min_age_seconds", 900))
                            if kind in ("regular", "both") else None),
    }
    (out / PLAN_JSON).write_text(
        json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8", newline="\n")
    print(f"DRY_RUN kind={kind} rows={len(rows)} moves={counts['move']} "
          f"already={counts['already_at_target']} exceptions={len(exceptions)} "
          f"sha256={plan['sha256']}")
    return plan


def _load_gateway_factory(spec):
    """加载 ``<file.py>:<attr>`` 注入的网关工厂（测试/离线假 IMA 缝）。"""
    if not spec:
        return None
    text = str(spec)
    # Windows 盘符本身带冒号：用最后一个冒号分离 <file.py>:<attr>。
    if ":" in text:
        file_part, attr = text.rsplit(":", 1)
        if not attr or "/" in attr or "\\" in attr:
            file_part, attr = text, "build"
    else:
        file_part, attr = text, "build"
    path = Path(file_part)
    if not path.is_file():
        raise ValueError(f"GATEWAY_FACTORY_MISSING:{path}")
    module_name = "relocation_gateway_" + hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:10]
    module_spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    factory = getattr(module, attr)
    if not callable(factory):
        raise ValueError(f"GATEWAY_FACTORY_NOT_CALLABLE:{attr}")
    return factory


def _ima_error_code(payload):
    """从网关失败载荷里取 IMA 错误码（兼容 IMA_CODE_*/IMA_ERROR_* 两种包装）。"""
    if not isinstance(payload, dict):
        return ""
    for prefix in ("IMA_CODE_", "IMA_ERROR_"):
        rc = str(payload.get("reason_code") or "")
        if rc.startswith(prefix):
            return rc[len(prefix):]
    if payload.get("_err") is not None:
        return str(payload.get("_err"))
    if payload.get("code") is not None:
        return str(payload.get("code"))
    return ""


def build_media_resolver(gateway, max_pages=60):
    """只读 resolver：move 响应 ret_code=0 但无新 id 时反查新 media_id。

    条件（缺一 fail-closed 返回 None）：
    1) 翻页 get_knowledge_list(dst_kb, dst_folder) 按标题匹配，唯一命中；
       命中多条（歧义）或 0 条 → None；
    2) get_media_info(old_id) 返回 220030（旧 id 已失效）；
    调用全部走 gateway._call_with_retry，计入网关 used/daily 统计并受预算约束。
    """
    max_pages = max(1, int(max_pages))

    def resolve(old_id, item):
        old_id = str(old_id or "")
        item = item if isinstance(item, dict) else {}
        title = str(item.get("title") or "").strip()
        dst_kb = str(item.get("dst_kb") or "")
        dst_folder = str(item.get("dst_folder_id") or "")
        if not (old_id and title and dst_kb and dst_folder):
            return None
        hits = set()
        cursor = ""
        for _ in range(max_pages):
            outcome, payload = gateway._call_with_retry(
                "openapi/wiki/v1/get_knowledge_list",
                {"cursor": cursor, "limit": 50, "knowledge_base_id": dst_kb,
                 "folder_id": dst_folder})
            if outcome != "ok":
                return None
            for it in (payload.get("knowledge_list") or []):
                if not isinstance(it, dict) or str(it.get("media_type")) == "99":
                    continue
                if str(it.get("title") or "").strip() == title:
                    mid = str(it.get("media_id") or "")
                    if mid:
                        hits.add(mid)
            if len(hits) > 1:
                return None  # 重复标题命中多条：歧义，fail-closed
            if payload.get("is_end", True) or not payload.get("next_cursor"):
                break
            cursor = str(payload.get("next_cursor") or "")
            if not cursor:
                break
        if len(hits) != 1:
            return None
        new_id = next(iter(hits))
        if new_id == old_id:
            return None
        outcome, payload = gateway._call_with_retry(
            "openapi/wiki/v1/get_media_info", {"media_id": old_id})
        if outcome == "ok":
            return None  # 旧 id 仍有效，不认定搬移完成
        if _ima_error_code(payload) != "220030":
            return None  # 非预期失败码，不复用结果
        return new_id

    return resolve


def _make_gateway(args, factory=None):
    kwargs = {
        "ledger_dir": str(args.ledger_dir), "reorg_path": str(args.reorg),
        "actor": args.actor or "relocation", "budget": args.budget,
        "api_cjs": args.api_cjs, "channel_prefix": "relocation",
    }
    if factory is not None:
        gw = factory(kwargs)
        if gw is None or not callable(getattr(gw, "move_item", None)):
            raise ValueError("GATEWAY_FACTORY_INVALID")
        return gw
    gw = wg.WriteGateway(ledger_dir=kwargs["ledger_dir"], reorg_path=kwargs["reorg_path"],
                         actor=kwargs["actor"], budget=kwargs["budget"],
                         api_cjs=kwargs["api_cjs"], config_path=str(DEFAULT_MONITOR_CONFIG))
    gw.media_resolver = build_media_resolver(gw)
    return gw


def update_reorg_state(gateway, reorg_path, new_media_id, op_id):
    """仅在 move ledger 已有 intent + ok 终态行后更新 reorg state.moved_ids。

    复用网关的锁/原子写实现；台账缺终态即拒（LedgerBypassError），
    杜绝「先改 state 后补账」或账外 state 改写。
    """
    rows = wg._read_rows(Path(gateway.ledger_dir) / wg.MOVE_LEDGER)
    statuses = [str(r.get("status") or "") for r in rows
                if str(r.get("op_id") or "") == str(op_id)]
    if "intent" not in statuses or "ok" not in statuses:
        raise wg.LedgerBypassError(f"STATE_WRITE_WITHOUT_LEDGER_TERMINAL:op_id={op_id}")
    path = Path(reorg_path)
    with wg._state_lock(path):
        state = {}
        if path.is_file():
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("REORG_STATE_NOT_OBJECT")
        ids = state.setdefault("moved_ids", [])
        if not isinstance(ids, list):
            ids = state["moved_ids"] = []
        if new_media_id and new_media_id not in ids:
            ids.append(new_media_id)
        wg._atomic_write_json(path, state)


def execute_plan(args, gateway=None, confirm_token=None, auto=False):
    """按确认后的计划经网关执行；幂等、台账先于 state、只写新 media_id。"""
    plan_path = Path(args.plan)
    out = plan_path.parent
    csv_path = out / PLAN_CSV
    if not plan_path.is_file() or not csv_path.is_file():
        print("PLAN_MISSING: 先跑 plan 生成计划", file=sys.stderr)
        return 2
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    live_sha = sha256_file(csv_path)
    token = confirm_token if confirm_token is not None else (args.confirm_token or "")
    if live_sha != plan.get("sha256"):
        print(f"PLAN_SHA_MISMATCH: plan={plan.get('sha256')} live={live_sha}", file=sys.stderr)
        return 2
    if not auto and not args.auto and token != plan.get("sha256"):
        print(f"CONFIRM_TOKEN_MISMATCH: plan={plan.get('sha256')} token={token}",
              file=sys.stderr)
        return 2
    reorg_path = Path(args.reorg).resolve()
    ledger_dir = Path(args.ledger_dir)
    for guard in (out / EXEC_REPORT, ledger_dir / wg.MOVE_LEDGER,
                  ledger_dir / wg.MAPPING_LEDGER):
        if guard.resolve() == reorg_path:
            print("OUTPUT_OVERWRITES_STATE", file=sys.stderr)
            return 2
    injected_gateway = gateway is not None or bool(args.gateway_factory)
    gw = gateway if gateway is not None else _make_gateway(
        args, _load_gateway_factory(args.gateway_factory))
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8-sig")))
    moves = [r for r in rows if r.get("action") == "move"]

    # review I4：幂等必须要求 mapping 台账中存在 old->new 映射。move_ledger
    # 的 ok 只代表 IMA 调用成功，new_media_id 未解析时同样会写 ok（旧实现），
    # 把它当幂等会让映射永久缺失，重跑再也不会补录。
    mapped = {str(r.get("old_media_id") or "") for r in
              _read_jsonl_optional(ledger_dir / wg.MAPPING_LEDGER)
              if str(r.get("new_media_id") or "")}

    max_moves = getattr(args, "max_moves", None)
    if max_moves is not None:
        try:
            max_moves = int(max_moves)
        except (TypeError, ValueError):
            max_moves = 0
        if max_moves < 1:
            print("MAX_MOVES_INVALID: --max-moves 必须 >= 1", file=sys.stderr)
            return 2
    moved, skipped, failed = [], [], []
    for r in moves:
        old_id = str(r.get("old_media_id") or "")
        if not old_id or old_id in mapped:
            skipped.append(old_id)
            continue
        item = {
            "old_media_id": old_id, "title": r.get("title") or "",
            "src_kb": r.get("src_kb") or "", "src_folder": r.get("src_fid") or r.get("src_kb") or "",
            "dst_kb": r.get("dst_kb") or "", "dst_folder_id": r.get("dst_fid") or "",
            "url": "", "channel": "relocation_" + str(r.get("kind") or "unknown"),
            "plan_sha": plan["sha256"],
        }
        res = gw.move_item(item)
        status = str(res.get("status") or "fail")
        if status == "ok":
            new_id = str(res.get("new_media_id") or "")
            if not new_id:
                failed.append({"old_media_id": old_id, "reason_code": "NEW_MEDIA_ID_UNRESOLVED",
                               "error": "move ok without new_media_id; no mapping persisted"})
                break
            try:
                update_reorg_state(gw, reorg_path, new_id, res.get("ledger_op_id") or "")
            except Exception as exc:
                failed.append({"old_media_id": old_id, "reason_code": "STATE_WRITE_FAILED",
                               "error": f"{type(exc).__name__}: {exc}"})
                break
            moved.append({"old_media_id": old_id, "new_media_id": new_id})
            mapped.add(old_id)
            if max_moves is not None and len(moved) >= max_moves:
                break
        elif status in ("budget_stopped",) or res.get("reason_code") == "RATE_LIMIT_RETRY_EXHAUSTED":
            failed.append({"old_media_id": old_id, "reason_code": res.get("reason_code", status),
                           "error": res.get("error", "")})
            break
        else:
            failed.append({"old_media_id": old_id, "reason_code": res.get("reason_code", status),
                           "error": res.get("error", "")})
            break

    report = {
        "schema_version": "spec34-relocation-execute/v1",
        "plan_sha256": plan["sha256"], "kind": plan.get("kind", ""),
        "actor": gw.actor, "auto": bool(auto or args.auto),
        "write_backend": "write_gateway", "direct_api_writes": False,
        "real_ima_writes": (not getattr(gw, "dry_run", False)) and not injected_gateway,
        "gateway_calls_made": getattr(gw, "used", 0),
        "planned_moves": len(moves), "max_moves": max_moves,
        "moved": moved, "moved_count": len(moved),
        "skipped_idempotent": skipped, "failed": failed,
        "calls_made": getattr(gw, "used", 0),
        "live_verified": False,
        "evidence_level": "offline-unverified" if not getattr(args, "online_claim", False)
                          else "operator-claimed-online",
    }
    (out / EXEC_REPORT).write_text(
        json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8", newline="\n")
    print(f"EXECUTE plan={plan['sha256']} moved={len(moved)} skipped={len(skipped)} "
          f"failed={len(failed)} backend=write_gateway auto={report['auto']}")
    return 1 if failed else 0


def _i2_new_shell(state):
    cutoff = time.strftime("%Y-%m-%d")
    count = 0
    for url, value in (state.get("imported") or {}).items():
        if not isinstance(value, dict) or not TOKEN_RE.search(url):
            continue
        if str(value.get("date", ""))[:10] < cutoff:
            continue
        title = str(value.get("title") or "").strip()
        if (not title) or title.startswith("http") or title == url:
            count += 1
    return count, cutoff


def _run_pipeline(args):
    """只读调用 verify_pipeline.py --offline；不伪造在线确认。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("IMA_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [sys.executable, str(VERIFY_PIPELINE), "--offline", "--root", str(REPO_ROOT),
           "--state", str(args.state), "--reorg", str(args.reorg)]
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    output = proc.stdout + proc.stderr
    fail_match = re.findall(r"\bFAIL=(\d+)\b", output)
    pipeline_fail = int(fail_match[-1]) if fail_match else 1
    i2_pass = "[PASS] I2_token_url_new" in output
    if proc.returncode != 0:
        pipeline_fail = max(pipeline_fail, 1)
    return {"command": "verify_pipeline.py --offline", "exit_code": proc.returncode,
            "fail": pipeline_fail, "i2_pass": i2_pass, "output": output[-4000:]}


def verify_plan(args):
    """用 new_media_id 核验落点/残留/目标外/证据，并运行只读守卫。"""
    plan_path = Path(args.plan)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    rows = list(csv.DictReader((plan_path.parent / PLAN_CSV).open(encoding="utf-8-sig")))
    mapping = _read_jsonl_optional(args.mapping)
    id_map = {str(r.get("old_media_id") or ""): str(r.get("new_media_id") or "")
              for r in mapping if r.get("new_media_id")}
    post = index_snapshot(read_jsonl(args.post_snapshot))
    by_folder = post["by_folder"]

    in_target, root_residual, outside = 0, 0, 0
    details = []
    for r in rows:
        if r.get("action") not in ACTIONS:
            continue
        expected = id_map.get(r["old_media_id"], r["old_media_id"])
        key = (r.get("dst_kb"), r.get("dst_fid"))
        where = [k for k, ids in by_folder.items() if expected in ids]
        if key in where:
            in_target += 1
        elif not where:
            details.append({"media_id": expected, "reason": "EXPECTED_NOT_IN_TARGET"})
        else:
            at_root = any(k[0] == k[1] or not k[1] for k in where)
            if at_root:
                root_residual += 1
                details.append({"media_id": expected, "reason": "RESIDUE_AT_ROOT"})
            else:
                outside += 1
                details.append({"media_id": expected, "reason": "OUTSIDE_TARGET"})
    missing_evidence = sum(1 for r in rows
                           if r.get("action") == "move" and not id_map.get(r["old_media_id"]))
    unaccounted = sum(1 for r in rows if r.get("action") not in ACTIONS)
    exc_path = plan_path.parent / EXCEPTIONS_CSV
    exceptions = []
    if exc_path.is_file():
        with exc_path.open(encoding="utf-8-sig", newline="") as fh:
            exceptions = list(csv.DictReader(fh))
    exception_moved = sum(1 for e in exceptions if e.get("old_media_id") in id_map)

    state = json.loads(Path(args.state).read_text(encoding="utf-8"))
    i2, cutoff = _i2_new_shell(state)
    pipeline = _run_pipeline(args)
    gates = []
    not_in_target = sum(1 for d in details if d["reason"] == "EXPECTED_NOT_IN_TARGET")
    for code, count in (("NOT_IN_TARGET", not_in_target), ("ROOT_RESIDUAL", root_residual),
                        ("OUTSIDE_TARGET", outside), ("UNACCOUNTED", unaccounted),
                        ("MISSING_EVIDENCE", missing_evidence),
                        ("EXCEPTION_MOVED", exception_moved), ("I2_NEW_SHELL", i2),
                        ("VERIFY_PIPELINE_FAIL", pipeline["fail"])):
        gates.append({"code": code, "verdict": "PASS" if count == 0 else "FAIL",
                      "fail_count": count})
    if not pipeline["i2_pass"]:
        gates.append({"code": "VERIFY_PIPELINE_I2", "verdict": "FAIL", "fail_count": 1})
    summary = summarize(gates)
    report = {
        "schema_version": "spec34-relocation-verify/v1",
        "plan_sha256": plan["sha256"], "media_id_mapping_used": bool(mapping),
        "in_target": in_target, "root_residual": root_residual, "outside_target": outside,
        "unaccounted": unaccounted, "missing_evidence": missing_evidence,
        "exception_moved": exception_moved, "i2_new_shell": i2, "cutoff": cutoff,
        "verify_pipeline": pipeline, "fail": summary["fail_count"],
        "overall": summary["verdict"], "details": details,
        "live_verified": False, "evidence_level": "offline-unverified",
        "caveat": "离线快照核验；未调用实时 IMA，不能作为在线落点确认",
    }
    (out / VERIFY_REPORT).write_text(
        json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8", newline="\n")
    print(f"VERIFY {summary['verdict']} FAIL={summary['fail_count']} I2_new_shell={i2} "
          f"pipeline_FAIL={pipeline['fail']} mapping_used={bool(mapping)} "
          f"in_target={in_target} root_residual={root_residual}")
    return 0 if summary["verdict"] == "PASS" else 1


# ---------------------------------------------------------------------------
# 自检（RED/GREEN 故障注入；仅系统 temp，不写仓库）
# ---------------------------------------------------------------------------
def run_self_test():
    import tempfile

    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")

    try:
        from _spec28_gates import self_test as gate_self_test
        # 汇总器四类故障注入（空集合 / WARN 丢失 / SKIP 判绿 / exit=0 含 FAIL）
        rc = gate_self_test()
        check("aggregator RED/GREEN probes", rc == 0)
        cfg = {"rules": [
            {"target": "A||A1", "keywords": ["alpha"], "priority": 10},
            {"target": "B||B1", "keywords": ["beta"], "priority": 10},
        ], "default_target": "Z||Z1", "bad_titles": [""],
            "min_age_seconds": 900, "unknown_time_policy": "skip"}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            reorg = tmp / "reorg.json"
            reorg.write_text(json.dumps({"folders": {}, "kbs": {}, "moved_ids": []}),
                             encoding="utf-8")
            gw = wg.WriteGateway(ledger_dir=tmp / "ledger", reorg_path=reorg,
                                 now_fn=lambda: 1700000000.0, sleep_fn=lambda s: None)
            # RED：只有 intent，没有终态行时禁止改 state
            wg.append_jsonl(Path(gw.ledger_dir) / wg.MOVE_LEDGER,
                            {"at": 1, "op_id": "op-red", "status": "intent"})
            bypass_ok = False
            try:
                update_reorg_state(gw, reorg, "new-red", "op-red")
            except wg.LedgerBypassError:
                bypass_ok = True
            check("RED: state write without ledger terminal rejected",
                  bypass_ok and reorg.read_text(encoding="utf-8").find("new-red") < 0)
            # GREEN：intent + ok 后可更新，且只记新 id
            wg.append_jsonl(Path(gw.ledger_dir) / wg.MOVE_LEDGER,
                            {"at": 2, "op_id": "op-green", "status": "intent"})
            wg.append_jsonl(Path(gw.ledger_dir) / wg.MOVE_LEDGER,
                            {"at": 3, "op_id": "op-green", "status": "ok"})
            update_reorg_state(gw, reorg, "new-green", "op-green")
            state = json.loads(reorg.read_text(encoding="utf-8"))
            check("GREEN: terminal-ledger state update records new_media_id",
                  state["moved_ids"] == ["new-green"])
            # 多解只读分桶不改首中
            hits = rr.matches_all("alpha beta", cfg)
            check("multi-match: matches_all collects both, route stays first",
                  len(hits) == 2 and rr.route("alpha beta", cfg) == "A||A1")
            # 未解析不搬（ADR-0001）
            items = [{"media_id": "u1", "title": "https://mp.weixin.qq.com/s/abc"}]
            ready, waiting, too_young, _ = bm.classify(
                items, cfg, 900, {}, {}, now_fn=lambda: 1700000000.0)
            check("not-parsed: URL title bucketed waiting, not ready",
                  not ready and len(waiting) == 1)
    except Exception as exc:  # pragma: no cover - surfaced as RED
        check(f"self-test exception: {type(exc).__name__}: {exc}", False)
    failed = [n for n, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAIL: {len(failed)}/{len(checks)}", file=sys.stderr)
        for n in failed:
            print(f"  FAILED: {n}", file=sys.stderr)
        return 1
    print(f"SELFTEST PASS ({len(checks)} checks)")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true", help="故障注入自检（系统临时目录）")
    sub = ap.add_subparsers(dest="command")

    p = sub.add_parser("plan", help="dry-run 计划（始终产出计划/异常/摘要，不写 IMA/state）")
    p.add_argument("--kind", choices=KINDS, required=True)
    p.add_argument("--snapshot", required=True, help="ima-snapshot/v1 JSONL（只读）")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--rules", default=str(DEFAULT_RULES), help="常规 v6 规则表（只读）")
    p.add_argument("--topic-rules", default=str(DEFAULT_TOPIC_RULES))
    p.add_argument("--target-map", default=str(DEFAULT_TARGET_MAP))
    p.add_argument("--folders", default=str(DEFAULT_FOLDERS), help="reorg state（kbs/folders）")
    p.add_argument("--monitor-state", default=None, help="monitor state.json（标题->入库时间）")
    p.add_argument("--run-dir", default=None)
    p.add_argument("--uncat-kb", default=None, help="未分类库 id；缺省从 monitor config 读取")
    p.add_argument("--min-age", type=int, default=None)
    p.add_argument("--now", type=float, default=None, help="注入时钟（可复现计划）")

    e = sub.add_parser("execute", help="经统一写入网关执行（confirm-token 或 --auto）")
    e.add_argument("--plan", required=True)
    e.add_argument("--confirm-token", default="")
    e.add_argument("--auto", action="store_true", help="V4 编排免人工令牌（仍校验计划 sha）")
    e.add_argument("--ledger-dir", default=str(DEFAULT_LEDGER_DIR))
    e.add_argument("--reorg", default=str(DEFAULT_FOLDERS))
    e.add_argument("--actor", default="relocation")
    e.add_argument("--budget", type=int, default=None)
    e.add_argument("--max-moves", type=int, default=None,
                   help="成功搬移达到 N 条即停；本轮任一条失败也立即终止")
    e.add_argument("--api-cjs", default=None)
    e.add_argument("--gateway-factory", default=None, help="<file.py>:<attr> 注入假 IMA 网关")
    e.add_argument("--online-claim", action="store_true",
                   help="操作者声明已在线；仅改证据标注，不代替实网确认")

    v = sub.add_parser("verify", help="用 new_media_id 只读核验并运行 verify_pipeline")
    v.add_argument("--plan", required=True)
    v.add_argument("--mapping", required=True)
    v.add_argument("--post-snapshot", required=True)
    v.add_argument("--state", required=True)
    v.add_argument("--reorg", default=str(DEFAULT_FOLDERS))
    v.add_argument("--ledger-dir", default=str(DEFAULT_LEDGER_DIR))
    v.add_argument("--out-dir", required=True)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.self_test:
        return run_self_test()
    if not args.command:
        build_parser().print_help()
        return 2
    try:
        if args.command == "plan":
            build_plan(args)
            return 0
        if args.command == "execute":
            return execute_plan(args)
        if args.command == "verify":
            return verify_plan(args)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"RELOCATION_FAIL: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
