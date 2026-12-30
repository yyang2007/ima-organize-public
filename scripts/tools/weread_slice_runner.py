#!/usr/bin/env python3
"""新号历史缺口分页续跑（spec #46 / ticket #48）。

以 #47 的 ``weread_bounded_slice.run_bounded_slice`` 为**唯一**执行单元，
逐号逐页推进：每片 <=30 篇、<=300 秒，凭运行检查点与逐号切片检查点恢复，
不一次性大批量长跑。队列由输入动态提供（发现差集输出 / ``new_accounts_plan.json``
/ 文章清单），不硬编码账号数；消费 ``batch_checkpoint.json`` 现有 done 号与
未入批次号，按 ``config/weread_new_account_exclude.json`` 只增不删地过滤。

硬约束：
- 不新增任何 IMA 写入口：所有入库/判重/台账均经 run_bounded_slice ->
  WriteGateway；本模块只写自己的运行检查点与运行报告；
- -2012 凭据问题全走 weread_auth，连续失败熔断并写运行报告，不打印 skey 明文；
- 单篇失败写死信并跳过，不阻塞同批与后续分页；
- 所有路径与执行接缝均可注入；离线运行 network_confirmed 恒为 false。
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weread_auth as wa  # noqa: E402
import weread_bounded_slice as bs  # noqa: E402
import weread_common as wc  # noqa: E402
import weread_new_accounts as wna  # noqa: E402

MAX_ARTICLES_CAP = bs.DEFAULT_MAX_ARTICLES
MAX_SECONDS_CAP = bs.DEFAULT_MAX_SECONDS
# 队列规模由运行时输入决定；不再硬编码历史快照数（#48 review P4）。
DEFAULT_MAX_ACCOUNTS = None
AUTH_STOP_REASONS = frozenset({"CREDENTIAL_CIRCUIT_BREAK", "BACKFILL_AUTH_ERROR"})
PAGE_STOP_REASONS = frozenset({"TIME_BUDGET_REACHED", "BUDGET_REACHED",
                               "RATE_LIMIT_RETRY_EXHAUSTED", "RATE_LIMIT_HALTED",
                               "EXCLUDED", "BACKFILL_FAILED", "CREDENTIAL_CIRCUIT_BREAK",
                               "QUOTA_GUARD_DENIED", "QUOTA_COOLDOWN_SET"})


def default_runner_checkpoint():
    return {"slices_run": 0, "finished": [], "blocked": [], "in_progress": "",
            "circuit_break": False, "stopped_reason": "", "network_confirmed": False}


def load_runner_checkpoint(path):
    """读运行检查点；缺失返回空检查点，损坏则 fail-closed。"""
    data = wc.read_json(path, None)
    if data is None:
        return default_runner_checkpoint()
    if not isinstance(data, dict):
        raise ValueError(f"RUNNER_CHECKPOINT_INVALID: {path}")
    cp = default_runner_checkpoint()
    cp.update(data)
    if not isinstance(cp["finished"], list):
        raise ValueError(f"RUNNER_CHECKPOINT_INVALID_FINISHED: {path}")
    return cp


def save_runner_checkpoint(path, checkpoint):
    return wc.atomic_write_json(path, checkpoint)


def load_batch_checkpoint(path):
    """读 batch_checkpoint.json 的 done 号；缺失视为空。"""
    data = wc.read_json(path, {}) or {}
    if not isinstance(data, dict):
        raise ValueError(f"BATCH_CHECKPOINT_INVALID: {path}")
    done = data.get("done") or []
    if not isinstance(done, list):
        raise ValueError(f"BATCH_CHECKPOINT_INVALID_DONE: {path}")
    return {"done": [str(x) for x in done], "last": data.get("last") or {}}


def _rows_from_catalog(data):
    if isinstance(data, dict):
        rows = data.get("accounts") if "accounts" in data else data.get("new_accounts")
        if rows is None:
            rows = data
    else:
        rows = data
    return rows if isinstance(rows, list) else []


def load_account_catalog(new_accounts_json=None, articles_jsonl=None, *,
                         plan_json=None, discovery=None):
    """从动态输入建立 {mp_id: mp_name} 队列目录（只读）。

    优先级：plan_json（new_accounts_plan.json）> discovery（发现差集输出）>
    new_accounts_json；articles_jsonl 仅补充缺失名称，不决定队列。
    数量仅为运行时统计，不硬编码账号总数。
    """
    catalog = {}
    primary_given = False

    def add_rows(rows):
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("mp_id") or "")
            if mid:
                catalog[mid] = str(row.get("mp_name") or row.get("name") or "")

    if plan_json:
        primary_given = True
        add_rows(_rows_from_catalog(wc.read_json(plan_json, {}) or {}))
    elif discovery:
        primary_given = True
        add_rows(discovery.get("new_accounts") if isinstance(discovery, dict) else discovery)
    elif new_accounts_json:
        primary_given = True
        add_rows(_rows_from_catalog(wc.read_json(new_accounts_json, {}) or {}))
    if articles_jsonl:
        for row in wc.read_jsonl(articles_jsonl):
            if not isinstance(row, dict):
                continue
            mid = str(row.get("mp_id") or "")
            if not mid:
                continue
            if primary_given:
                # 队列由主输入决定；文章清单只补充已有账号名称，不扩充队列
                if mid in catalog and not catalog[mid]:
                    catalog[mid] = str(row.get("mp_name") or "")
            else:
                catalog.setdefault(mid, str(row.get("mp_name") or ""))
    return dict(sorted(catalog.items()))


def build_account_queue(accounts, *, batch_done=None, exclude_config=None,
                        checkpoint=None, max_accounts=None):
    """生成待续跑号队列：未入批次号优先，再处理 batch_checkpoint done 号。

    已排除号与运行检查点已 finished 号显式记录，不产生任何反向删除。
    """
    done = set(batch_done or ())
    excl = bs.load_exclude_config(exclude_config)
    ckpt = load_runner_checkpoint(checkpoint)
    finished = set(ckpt.get("finished") or [])
    blocked = set(ckpt.get("blocked") or [])
    items = []
    for mid, name in sorted(dict(accounts or {}).items()):
        items.append({"mp_id": mid, "mp_name": name,
                      "in_batch_done": mid in done,
                      "source": "batch_done" if mid in done else "batch_new"})
    kept, excluded = wc.split_excluded(items, excl)
    fresh, already_done, skipped, skipped_blocked = [], [], [], []
    for item in kept:
        if item["mp_id"] in finished:
            skipped.append(item)
        elif item["mp_id"] in blocked:
            skipped_blocked.append(item)
        elif item["in_batch_done"]:
            already_done.append(item)
        else:
            fresh.append(item)
    queue = fresh + already_done
    queue_total = len(queue)
    if max_accounts is not None:
        queue = queue[:max(0, int(max_accounts))]
    return {"queue": queue, "excluded": excluded, "skipped_finished": skipped,
            "skipped_blocked": skipped_blocked,
            "batch_done_total": len(done), "queue_total": queue_total}


def dead_letter_identity_keys(dead_letter, mp_id):
    """读取该号死信的 review_id / title，避免分页反复重试同一失败单篇。"""
    rows = bs.load_dead_letters(dead_letter) if dead_letter else []
    reviews, titles = set(), set()
    for row in rows:
        if str(row.get("mp_id") or "") != str(mp_id):
            continue
        rid = str(row.get("review_id") or "")
        if rid:
            reviews.add(rid)
        title = str(row.get("title") or "")
        if title:
            titles.add(title)
    return reviews, titles


def build_paged_db_reader(mp_id, rows_provider, account_checkpoint,
                          aid_index, dead_reviews, dead_titles, max_articles):
    """按切片检查点与死信过滤已处理文章，实现真正的逐页推进。"""
    def read_page():
        cp = bs.load_slice_checkpoint(account_checkpoint) if account_checkpoint else {}
        processed = set(cp.get("processed") or [])
        out = []
        for row in (rows_provider(mp_id) if rows_provider else None) or []:
            title = str(row.get("title") or "")
            article_id = str(row.get("id") or "")
            review_id = wna.resolve_review_id(mp_id, title, aid_index)
            key = bs.record_key(review_id, article_id)
            if key in processed:
                continue
            if (review_id and review_id in dead_reviews) or (
                    not review_id and title and title in dead_titles):
                continue
            out.append(row)
            if len(out) >= max_articles:
                break
        return out
    return read_page


def _sum_stats(slice_reports):
    out = {}
    for rep in slice_reports:
        for key, val in (rep.get("stats") or {}).items():
            out[key] = out.get(key, 0) + int(val)
    return out


def run_slice_continuation(
    accounts=None, *,
    new_accounts_json=None, articles_jsonl=None, batch_checkpoint=None,
    plan_json=None, discovery=None, discovery_json=None,
    checkpoint=None, checkpoint_dir=None, report=None,
    max_articles=MAX_ARTICLES_CAP, max_seconds=MAX_SECONDS_CAP,
    max_accounts=DEFAULT_MAX_ACCOUNTS, max_slices=None, deadline=None,
    dry_run=False, network_confirmed=False,
    exclude_config=None, db=None, config=None, state=None, ledger_dir=None,
    pending=None, dead_letter=None, inventory_keys=None, api_cjs=None,
    session_path=None, lic_path=None, apply_config=False, config_paths=None,
    backfill_cmd=None, backfill_runner=None, skip_backfill=False,
    http_get=None, db_reader=None, body_extractor=None,
    gateway_factory=None, config_writer=None, cover_get=None,
    credential_sync=None, credential_backup=None,
    auth_circuit_break=None, pause=0.0, clock=time.time, sleep_fn=time.sleep,
    slice_runner=None,
    quota_state=None, quota_limits=None, skip_known=True,
):
    """逐号逐页调用 #47 有界切片，凭检查点恢复，返回运行报告。"""
    max_articles = min(MAX_ARTICLES_CAP, max(1, int(max_articles)))
    max_seconds = min(MAX_SECONDS_CAP, max(1, int(max_seconds)))
    start = clock()
    slice_fn = slice_runner or bs.run_bounded_slice
    discovery_data = discovery
    if discovery_data is None and discovery_json:
        discovery_data = wc.read_json(discovery_json, {})
    catalog = accounts if isinstance(accounts, dict) and accounts else \
        load_account_catalog(new_accounts_json, articles_jsonl,
                             plan_json=plan_json, discovery=discovery_data)
    batch = load_batch_checkpoint(batch_checkpoint)
    if checkpoint_dir is None:
        base = Path(checkpoint).parent if checkpoint else (Path(ledger_dir) if ledger_dir else Path("."))
        checkpoint_dir = base / "weread_slice_checkpoints"
    checkpoint_dir = Path(checkpoint_dir)
    ledger_dir = Path(ledger_dir) if ledger_dir else None
    pending = Path(pending) if pending else (
        ledger_dir / bs.PENDING_LEDGER if ledger_dir else None)
    dead_letter = Path(dead_letter) if dead_letter else (
        ledger_dir / bs.DEAD_LETTER_LEDGER if ledger_dir else None)
    page_reader = db_reader or (lambda mid: bs.load_pending_article_rows(db, mid))
    if dry_run and gateway_factory is not None:
        gateway_factory = wc.dry_gateway_factory(gateway_factory)
    queue_info = build_account_queue(
        catalog, batch_done=batch["done"], exclude_config=exclude_config,
        checkpoint=checkpoint, max_accounts=max_accounts)
    runner_cp = load_runner_checkpoint(checkpoint)
    base_slices = int(runner_cp.get("slices_run") or 0)
    confirmed = bool(network_confirmed) and not bool(dry_run)
    result = {
        "status": "OK", "stopped_reason": "", "circuit_break": False,
        "network_confirmed": confirmed, "dry_run": bool(dry_run),
        "max_articles": max_articles, "max_seconds": max_seconds,
        "max_accounts": max_accounts, "max_slices": max_slices,
        "slices_run": 0, "total_slices_run": base_slices,
        "queue": queue_info["queue"], "excluded": queue_info["excluded"],
        "queue_total": queue_info["queue_total"],
        "skipped_finished": queue_info["skipped_finished"],
        "skipped_blocked": queue_info.get("skipped_blocked", []),
        "blocked_accounts": [],
        "batch_done_accounts": sorted(set(batch["done"]) & set(catalog)),
        "finished": list(runner_cp.get("finished") or []), "in_progress": "",
        "slice_reports": [], "stats": {}, "progress_count": 0,
        "idle_completed_accounts": 0, "idle_empty_accounts": 0,
        "checkpoint": str(checkpoint) if checkpoint else "",
        "checkpoint_dir": str(checkpoint_dir), "report": str(report) if report else "",
        "elapsed_sec": 0.0, "quota": {},
    }
    stop_all = False
    consecutive_auth_slices = 0
    idle_completed_accounts = 0
    idle_empty_accounts = 0

    def write_report(status, reason=""):
        result["status"] = status
        result["stopped_reason"] = reason
        result["elapsed_sec"] = round(max(0.0, clock() - start), 1)
        result["stats"] = _sum_stats(result["slice_reports"])
        result["progress_count"] = bs.slice_progress(result["stats"])
        result["idle_completed_accounts"] = idle_completed_accounts
        result["idle_empty_accounts"] = idle_empty_accounts
        result["finished"] = sorted(set(result["finished"]))
        result["network_confirmed"] = confirmed
        result["total_slices_run"] = base_slices + result["slices_run"]
        runner_cp.update({
            "slices_run": result["total_slices_run"],
            "finished": result["finished"],
            "blocked": sorted(set(runner_cp.get("blocked") or [])
                              | {b["mp_id"] for b in result["blocked_accounts"]}),
            "circuit_break": result["circuit_break"],
            "stopped_reason": result["stopped_reason"],
            "network_confirmed": confirmed,
        })
        if checkpoint:
            save_runner_checkpoint(checkpoint, runner_cp)
        if report:
            wc.atomic_write_json(report, result)
        return result

    try:
        for item in queue_info["queue"]:
            if max_slices is not None and result["slices_run"] >= max(0, int(max_slices)):
                result["status"] = "MAX_SLICES_REACHED"
                result["stopped_reason"] = "MAX_SLICES_REACHED"
                break
            if deadline is not None and bs.parse_deadline(deadline, clock()) <= clock():
                result["status"] = "TIME_BUDGET_REACHED"
                result["stopped_reason"] = "TIME_BUDGET_REACHED"
                break
            mid, name = item["mp_id"], item["mp_name"]
            acp = checkpoint_dir / f"{mid}.json"
            result["in_progress"] = mid
            runner_cp["in_progress"] = mid
            if checkpoint:
                save_runner_checkpoint(checkpoint, runner_cp)

            account_complete = True
            while True:
                if max_slices is not None and result["slices_run"] >= max(0, int(max_slices)):
                    result["status"] = "MAX_SLICES_REACHED"
                    result["stopped_reason"] = "MAX_SLICES_REACHED"
                    stop_all = True
                    account_complete = False
                    break
                aid_index = bs.load_aid_index(articles_jsonl, mid)
                dead_reviews, dead_titles = dead_letter_identity_keys(dead_letter, mid)
                before_cp = bs.load_slice_checkpoint(acp) if acp.is_file() else {}
                before_processed = len(before_cp.get("processed") or [])
                page = build_paged_db_reader(
                    mid, page_reader, acp, aid_index, dead_reviews, dead_titles, max_articles)
                if not page():
                    # 尚未回填且 db 无该号任何行：先进入 slice 触发历史回填，
                    # 回填后 slice 内再次调用 page() 取候选（否则新号永远无候选）。
                    acp_data = bs.load_slice_checkpoint(acp) if acp.is_file() else {}
                    needs_backfill = (
                        not skip_backfill and db and bs.db_account_article_count(db, mid) == 0
                        and not (acp_data.get("processed") or []))
                    if not needs_backfill:
                        if before_processed > 0:
                            idle_completed_accounts += 1
                        else:
                            idle_empty_accounts += 1
                        break
                slice_args = dict(
                    max_articles=max_articles, max_seconds=max_seconds,
                    articles_jsonl=articles_jsonl, db=db, config=config,
                    state=state, ledger_dir=ledger_dir, pending=pending,
                    dead_letter=dead_letter, inventory_keys=inventory_keys,
                    checkpoint=acp, api_cjs=api_cjs, exclude_config=exclude_config,
                    deadline=deadline, dry_run=dry_run, report=None,
                    session_path=session_path, lic_path=lic_path,
                    apply_config=apply_config, config_paths=config_paths,
                    backfill_cmd=backfill_cmd, backfill_runner=backfill_runner,
                    skip_backfill=skip_backfill, http_get=http_get,
                    db_reader=page, body_extractor=body_extractor,
                    gateway_factory=gateway_factory, clock=clock, sleep_fn=sleep_fn,
                    pause=pause, cover_get=cover_get,
                    credential_sync=credential_sync, credential_backup=credential_backup,
                    config_writer=config_writer, network_confirmed=confirmed,
                    quota_state=quota_state, quota_limits=quota_limits,
                    skip_known=skip_known,
                )
                if auth_circuit_break is not None:
                    slice_args["auth_circuit_break"] = auth_circuit_break
                rep = slice_fn(mid, name, **slice_args)
                result["slices_run"] += 1
                result["slice_reports"].append({
                    k: rep.get(k) for k in ("mp_id", "mp_name", "status", "stopped_reason",
                                            "elapsed_sec", "processed_count", "stats",
                                            "circuit_break", "network_confirmed")
                })
                if rep.get("quota"):
                    result["quota"] = rep.get("quota") or {}
                runner_cp["slices_run"] = base_slices + result["slices_run"]
                if checkpoint:
                    save_runner_checkpoint(checkpoint, runner_cp)

                auth_slices = int((rep.get("stats") or {}).get("err_skey_expired", 0)) > 0 or \
                    bool((rep.get("stats") or {}).get("credential_refresh"))
                consecutive_auth_slices = consecutive_auth_slices + 1 if auth_slices else 0
                limit = max(1, int(auth_circuit_break or bs.DEFAULT_AUTH_CIRCUIT_BREAK))
                if (rep.get("circuit_break") or rep.get("status") == "CIRCUIT_BREAK"
                        or rep.get("stopped_reason") in AUTH_STOP_REASONS
                        or consecutive_auth_slices >= limit):
                    result["circuit_break"] = True
                    write_report("CIRCUIT_BREAK",
                                 rep.get("stopped_reason") or "CREDENTIAL_CIRCUIT_BREAK")
                    return result
                after_cp = bs.load_slice_checkpoint(acp) if acp.is_file() else {}
                after_processed = len(after_cp.get("processed") or [])
                rep_status = rep.get("status")
                if rep_status == "ALREADY_DONE":
                    break
                if rep_status in ("NO_PROGRESS", "UNVERIFIED"):
                    # 候选已全部处置（如全部进 pending 台账）时算该号完成；
                    # 只有检查点未推进（如 aid 清单缺行）才记 blocked 并继续下一号
                    if rep_status == "NO_PROGRESS" and after_processed > before_processed:
                        break
                    result["blocked_accounts"].append({
                        "mp_id": mid, "mp_name": name, "status": rep_status,
                        "stopped_reason": rep.get("stopped_reason") or rep_status,
                        "processed_count": rep.get("processed_count", 0),
                        "stats": rep.get("stats") or {},
                    })
                    account_complete = False
                    break
                if rep_status in PAGE_STOP_REASONS:
                    reason = rep.get("stopped_reason") or rep["status"]
                    # 单片到达 5 分钟上限且已有进展：该号继续下一片，不判完成也不停整批
                    if rep_status == "TIME_BUDGET_REACHED" and after_processed > before_processed:
                        continue
                    result["status"] = "STOPPED"
                    result["stopped_reason"] = reason
                    stop_all = reason != "EXCLUDED"
                    account_complete = reason == "EXCLUDED"
                    break
                if after_processed <= before_processed and not page():
                    break
            if account_complete and mid not in result["finished"]:
                result["finished"].append(mid)
                runner_cp["finished"] = result["finished"]
                if checkpoint:
                    save_runner_checkpoint(checkpoint, runner_cp)
            result["in_progress"] = ""
            runner_cp["in_progress"] = ""
            if stop_all:
                break
    except KeyboardInterrupt:
        write_report("INTERRUPTED", "KEYBOARD_INTERRUPT")
        raise

    status = result["status"]
    progress = bs.slice_progress(_sum_stats(result["slice_reports"]))
    result["progress_count"] = progress
    if status == "OK":
        if progress > 0:
            return write_report("OK", "")
        queue_len = len(queue_info["queue"])
        if result["slices_run"] == 0:
            if queue_len and idle_completed_accounts == queue_len and idle_empty_accounts == 0:
                return write_report("ALREADY_DONE", "ALL_ACCOUNTS_ALREADY_DONE")
            if not queue_len and (result["skipped_finished"]
                                  or result["skipped_blocked"]
                                  or result["batch_done_accounts"]):
                return write_report("ALREADY_DONE", "NO_PENDING_ACCOUNTS")
        # 防空转（#47 review P2）：无可处理且非「全部已完成」态一律未通过
        return write_report("NO_PROGRESS", "ZERO_PROGRESS")
    return write_report(status, result["stopped_reason"])


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--new-accounts", default=None, help="new_accounts.json（发现产物）")
    ap.add_argument("--plan-json", default=None, help="new_accounts_plan.json（动态队列输入）")
    ap.add_argument("--discovery-json", default=None,
                    help="阶段 0.0 发现差集输出（动态队列输入）")
    ap.add_argument("--articles-jsonl", default=None, help="new_account_articles.jsonl")
    ap.add_argument("--batch-checkpoint", default=None, help="batch_checkpoint.json")
    ap.add_argument("--db", default=None, help="we-mp-rss db.db（只读待拉清单）")
    ap.add_argument("--config", default=None, help="运行态 config.json（kb_id 来源）")
    ap.add_argument("--state", default=None, help="IMA state.json")
    ap.add_argument("--ledger-dir", default=None, help="台账目录")
    ap.add_argument("--pending", default=None)
    ap.add_argument("--dead-letter", default=None)
    ap.add_argument("--inventory-keys", default=None)
    ap.add_argument("--api-cjs", default=None)
    ap.add_argument("--exclude-config", default=str(bs.DEFAULT_EXCLUDE_CONFIG))
    ap.add_argument("--checkpoint", default=None, help="运行检查点 JSON 路径")
    ap.add_argument("--checkpoint-dir", default=None, help="逐号切片检查点目录")
    ap.add_argument("--report", default=None, help="运行报告 JSON 路径")
    ap.add_argument("--max-articles", type=int, default=MAX_ARTICLES_CAP)
    ap.add_argument("--max-seconds", type=int, default=MAX_SECONDS_CAP)
    ap.add_argument("--max-accounts", type=int, default=DEFAULT_MAX_ACCOUNTS)
    ap.add_argument("--max-slices", type=int, default=None)
    ap.add_argument("--deadline", default=None)
    ap.add_argument("--session-path", default=None)
    ap.add_argument("--lic-path", default=None)
    ap.add_argument("--apply-config", action="store_true")
    ap.add_argument("--config-paths", nargs="*", default=None)
    ap.add_argument("--backfill-cmd", nargs="*", default=None)
    ap.add_argument("--skip-backfill", action="store_true")
    ap.add_argument("--pause", type=float, default=0.0)
    ap.add_argument("--auth-circuit-break", type=int, default=bs.DEFAULT_AUTH_CIRCUIT_BREAK)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--quota-state", default=None, help="配额闸状态 JSON（透传切片）")
    ap.add_argument("--quota-daily-limit", type=int, default=None)
    ap.add_argument("--quota-hourly-limit", type=int, default=None)
    ap.add_argument("--quota-min-interval", type=float, default=None)
    ap.add_argument("--no-skip-known", action="store_true")
    ap.add_argument("--network-confirmed", action="store_true",
                    help="仅真实在线验收由人工显式传入；离线运行恒为 false")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.apply_config and args.dry_run:
        ap.error("--apply-config 不能与 --dry-run 同用")
    if not (args.new_accounts or args.articles_jsonl or args.plan_json
            or args.discovery_json):
        ap.error("需要 --new-accounts / --articles-jsonl / --plan-json / --discovery-json 之一")
    quota_limits = {}
    if args.quota_daily_limit is not None:
        quota_limits["daily_limit"] = args.quota_daily_limit
    if args.quota_hourly_limit is not None:
        quota_limits["hourly_limit"] = args.quota_hourly_limit
    if args.quota_min_interval is not None:
        quota_limits["min_interval_sec"] = args.quota_min_interval
    try:
        result = run_slice_continuation(
            new_accounts_json=args.new_accounts, articles_jsonl=args.articles_jsonl,
            plan_json=args.plan_json, discovery_json=args.discovery_json,
            batch_checkpoint=args.batch_checkpoint, checkpoint=args.checkpoint,
            checkpoint_dir=args.checkpoint_dir, report=args.report,
            max_articles=args.max_articles, max_seconds=args.max_seconds,
            max_accounts=args.max_accounts, max_slices=args.max_slices,
            deadline=args.deadline, dry_run=args.dry_run,
            network_confirmed=args.network_confirmed, exclude_config=args.exclude_config,
            db=args.db, config=args.config, state=args.state, ledger_dir=args.ledger_dir,
            pending=args.pending, dead_letter=args.dead_letter,
            inventory_keys=args.inventory_keys, api_cjs=args.api_cjs,
            session_path=args.session_path, lic_path=args.lic_path,
            apply_config=args.apply_config, config_paths=args.config_paths,
            backfill_cmd=args.backfill_cmd, skip_backfill=args.skip_backfill,
            pause=args.pause, auth_circuit_break=args.auth_circuit_break,
            quota_state=args.quota_state, quota_limits=quota_limits or None,
            skip_known=not args.no_skip_known,
        )
    except (ValueError, OSError) as exc:
        print(f"SLICE_RUNNER_ERROR: {exc}", file=sys.stderr)
        return 2
    print("SLICE_RUNNER_SUMMARY " + json.dumps({
        k: v for k, v in result.items() if k != "slice_reports"
    }, ensure_ascii=False), flush=True)
    failed_status = result["status"] in ("BACKFILL_FAILED", "NO_PROGRESS", "UNVERIFIED",
                                         "STOPPED", "CIRCUIT_BREAK")
    return 1 if result.get("circuit_break") or failed_status else 0


if __name__ == "__main__":
    sys.exit(main())
