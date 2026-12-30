#!/usr/bin/env python3
"""统一日任务阶段 0.0：书架新号自动发现与持续增量（spec #46 / ticket #49）。

把「书架新号只读发现 → 排除名单过滤 → 复用 #47 有界切片 / #48 分页续跑与
统一写入门禁 → 入库与留痕」固化为唯一日任务的阶段 0.0，作为持续增量能力：

- ``discover_stage0_new_accounts``：只读发现。书架 ``MP_WXS_*`` 订阅与既有
  订阅配置（db.db feeds / config accounts）做单向差集，只增不删；按
  ``config/weread_new_account_exclude.json`` 按号排除。
- ``run_stage0_incremental``：写阶段执行器。内部**只**调用
  ``weread_slice_runner.run_slice_continuation``（其唯一执行单元是
  ``weread_bounded_slice.run_bounded_slice`` -> ``write_gateway.WriteGateway``），
  绝不另起写入通道；显式使用运行态 ``--inventory-keys`` / ``--state`` /
  ``--ledger-dir`` / ``--config``，不写死库 ID 或绝对路径。

硬约束：
- 只增不删；-2012 全走 ``weread_auth.weread_headers()`` 与
  ``sync_dual_source_skey()`` 双源写回（经 #47 的 ``bs.refresh_credentials``），
  连续失败熔断并写运行报告；``exception_policy`` 口径一致，不自动刷新凭据 /
  不自动恢复写入。
- dry-run 与暂停态绝不写真实 state / 台账 / 订阅配置；防空转：仅 dry-run 且
  0 发现 / 0 写入标 ``UNVERIFIED``，须实际入库 >=1 篇且检查链无 FAIL 才进入
  ``VERIFIED_PENDING_USER_CONFIRMATION``（仍需用户确认才可改 ACTIVE）。
- 模块 import 期零副作用、不读凭据、不联网；所有路径与执行接缝均可注入。
"""
import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weread_auth as wa  # noqa: E402
import weread_bounded_slice as bs  # noqa: E402
import weread_common as wc  # noqa: E402
import weread_new_accounts as wna  # noqa: E402
import weread_response as wr  # noqa: E402
import weread_slice_runner as sr  # noqa: E402
import write_gateway as gw  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXCLUDE_CONFIG = bs.DEFAULT_EXCLUDE_CONFIG
SHELF_PATH = "/web/shelf/sync"
CREDENTIAL_CODES = ["CREDENTIAL_EXPIRED", "skey_expired"]
CREDENTIAL_POLICY_NOTE = "CREDENTIAL_EXPIRED_MANUAL_UPDATE_REQUIRED_NO_AUTO_REFRESH"
LEDGER_COPY_NAMES = (
    gw.URL_LEDGER, "pending_urls.jsonl", bs.DEAD_LETTER_LEDGER,
    "move_ledger.jsonl", "media_id_mapping.jsonl",
)
# 单号试跑上限：小规模、可中断，绝不等于全量切片
TRIAL_MAX_ARTICLES = 5
TRIAL_MAX_SECONDS = 120


def _config_dict(config):
    if isinstance(config, dict):
        return dict(config)
    if config is None:
        return {}
    data = wc.read_json(config, None)
    if not isinstance(data, dict):
        raise ValueError(f"RUNTIME_CONFIG_INVALID: {config}")
    return data


def _read_feeds_from_db(db_path):
    """只读打开 we-mp-rss db.db 取 feeds(id, mp_name)。"""
    p = Path(db_path)
    if not p.is_file():
        return {}
    con = wc.open_sqlite_ro(p)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute("select id, mp_name from feeds").fetchall()
        return {str(r["id"]): str(r["mp_name"] or "") for r in rows}
    finally:
        con.close()


def _read_cookie_file(path):
    """从 yaml lic / session 或纯文本 cookie 文件读凭据；绝不回显明文。"""
    return wa.load_cookie_file(path)


def fetch_shelf_books(http_get, cookie, *, timeout=None):
    if timeout is None:
        timeout = wa.DEFAULT_TIMEOUT
    """只读 GET /web/shelf/sync；HTTP 唯一出口为 weread_auth.weread_get。"""
    try:
        resp = wa.weread_get(SHELF_PATH, params={"userVid": "", "synckey": "0"},
                             cookie=cookie, timeout=timeout, get=http_get)
    except wa.WereadGetError as exc:
        return {"ok": False, "books": [],
                "reason_code": "SHELF_HTTP_" + exc.cause_type}
    status = getattr(resp, "status_code", 200)
    text = getattr(resp, "text", "") or ""
    if status != 200:
        return {"ok": False, "books": [], "reason_code": f"http_{status}"}
    if wr.classify(text, SHELF_PATH)["outcome"] == wr.OUTCOME_SKEY_EXPIRED:
        return {"ok": False, "books": [], "reason_code": "CREDENTIAL_EXPIRED"}
    try:
        payload = json.loads(text)
    except ValueError:
        return {"ok": False, "books": [], "reason_code": "SHELF_JSON_INVALID"}
    books = payload.get("books") if isinstance(payload, dict) else payload
    return {"ok": True, "books": books or [], "reason_code": ""}


def discover_stage0_new_accounts(
    *, config=None, config_names=None, feed_ids=None, feeds_json=None, db=None,
    shelf_books=None, shelf_json=None, shelf_provider=None,
    http_get=None, shelf_online=False, cookie=None, exclude_config=None,
    network_confirmed=False, timeout=(8, 30),
):
    """只读发现书架新增订阅；单向差集 + 排除名单，返回可落盘报告 dict。

    参数全部可注入，默认不联网、不写任何文件。``shelf_books`` / ``shelf_json`` /
    ``shelf_provider`` / ``http_get`` 任一提供即可取书架；否则返回 UNVERIFIED
    （fail-closed，不把「无输入」判作「无新号」）。
    """
    cfg = _config_dict(config)
    names = set(config_names or ())
    if not names:
        names = {str(a.get("mp_name") or a.get("name") or "")
                 for a in (cfg.get("accounts") or []) if isinstance(a, dict)}
    names.discard("")
    kb_id = bs.kb_id_from_config(cfg)

    feeds = set(feed_ids or ())
    if not feeds and feeds_json:
        feeds = set(wc.read_feeds(feeds_json))
    if not feeds and db:
        feeds = set(_read_feeds_from_db(db))

    excl = bs.load_exclude_config(exclude_config)
    result = {
        "status": "UNVERIFIED", "reason_codes": [], "new_accounts": [],
        "excluded": [], "config_only": [], "shelf_total": 0, "feeds_total": len(feeds),
        "config_accounts": len(names), "kb_id": kb_id,
        "one_directional": True, "unaccounted": 0,
        "network_confirmed": False, "discovery_only": True,
    }
    if shelf_books is not None:
        books = shelf_books
    elif shelf_json:
        data = wc.read_json(shelf_json, {}) or {}
        books = data.get("books") if isinstance(data, dict) else data
    elif shelf_provider is not None:
        books = shelf_provider()
        if isinstance(books, dict):
            books = books.get("books") or []
    elif http_get is not None or shelf_online:
        fetched = fetch_shelf_books(http_get, cookie, timeout=timeout)
        if not fetched["ok"]:
            code = fetched["reason_code"]
            result["reason_codes"] = list(CREDENTIAL_CODES) if code == "CREDENTIAL_EXPIRED" else [code]
            result["status"] = "CIRCUIT_BREAK" if code == "CREDENTIAL_EXPIRED" else "UNVERIFIED"
            result["credential_manual_update_required"] = code == "CREDENTIAL_EXPIRED"
            result["credential_policy_note"] = CREDENTIAL_POLICY_NOTE
            return result
        books = fetched["books"]
    else:
        result["reason_codes"] = ["DISCOVERY_INPUT_MISSING"]
        return result

    shelf_mps = wna.parse_shelf_books(books)
    new, config_only = wna.diff_accounts(shelf_mps, feeds, names)
    filtered, excluded = wc.split_excluded(new, excl)
    result.update({
        "status": "OK", "reason_codes": [], "new_accounts": filtered,
        "excluded": excluded, "config_only": config_only,
        "shelf_total": len(shelf_mps),
        "network_confirmed": bool(network_confirmed) and bool(
            http_get is not None or shelf_online),
    })
    return result


def evaluate_verification(network_confirmed, imported_count, checks_no_fail, status,
                          circuit_break, dry_run, checks_output=None):
    """阶段 0.0 判绿门槛（纯函数）：必须真实入库 >=1 篇且检查链无 FAIL/SKIP。

    返回 ``(verified, effective_checks_no_fail, checks_state)``。
    """
    effective_checks, checks_state = wc.checks_passed(checks_no_fail, checks_output)
    verified = bool(
        network_confirmed and int(imported_count or 0) >= 1 and effective_checks
        and status in ("OK", "MAX_SLICES_REACHED")
        and not circuit_break and not dry_run)
    return verified, effective_checks, checks_state


def _isolate_dry_run(base, state, ledger_dir):
    """把 dry-run 的 state/ledger/checkpoint 重定向到独立目录，绝不触碰真实路径。"""
    dry = base / "stage0_0_dry"
    dry_state = dry / "state.json"
    dry_ledger = dry / "ledger"
    dry_state.parent.mkdir(parents=True, exist_ok=True)
    dry_ledger.mkdir(parents=True, exist_ok=True)
    st = Path(state) if state else None
    if st and st.is_file():
        shutil.copy2(st, dry_state)
    else:
        dry_state.write_text(json.dumps({"imported": {}}, ensure_ascii=False) + "\n",
                             encoding="utf-8")
    src_ledger = Path(ledger_dir) if ledger_dir else None
    for name in LEDGER_COPY_NAMES:
        src = src_ledger / name if src_ledger else None
        if src and src.is_file():
            shutil.copy2(src, dry_ledger / name)
    return {
        "state": dry_state, "ledger_dir": dry_ledger,
        "checkpoint": dry / "runner_checkpoint.json",
        "checkpoint_dir": dry / "checkpoints",
    }


def _sum_imported(stats):
    return sum(int(v) for k, v in (stats or {}).items()
               if str(k).startswith("ok:") and str(v).lstrip("-").isdigit())


def _sum_dry_run(stats):
    return sum(int(v) for k, v in (stats or {}).items()
               if str(k).startswith("dry_run:") and str(v).lstrip("-").isdigit())


def run_stage0_incremental(
    *, config, state=None, ledger_dir=None, inventory_keys=None,
    exclude_config=None, articles_jsonl=None, db=None, api_cjs=None,
    shelf_books=None, shelf_json=None, shelf_provider=None, http_get=None,
    shelf_online=False, cookie=None, feeds_json=None, feed_ids=None,
    config_names=None, db_reader=None, body_extractor=None, gateway_factory=None,
    run_dir=None, checkpoint=None, checkpoint_dir=None, report=None,
    max_articles=bs.DEFAULT_MAX_ARTICLES, max_seconds=bs.DEFAULT_MAX_SECONDS,
    max_accounts=None, max_slices=None, deadline=None,
    dry_run=False, paused=False, trial=False, trial_mp_id=None,
    network_confirmed=False, checks_no_fail=False, checks_output=None,
    apply_config=False, config_paths=None, config_writer=None,
    backfill_cmd=None, backfill_runner=None, skip_backfill=False,
    session_path=None, lic_path=None, cover_get=None,
    credential_sync=None, credential_backup=None,
    auth_circuit_break=None, pause=0.0, clock=time.time, sleep_fn=time.sleep,
    slice_runner=None, discovery_fn=None,
):
    """阶段 0.0 写阶段执行器：只读发现 -> 排除名单 -> 复用 #47/#48 有界切片与网关。

    不提供任何第二写入通道；仅写自己的运行报告与检查点（dry-run 时重定向至
    ``run_dir/stage0_0_dry``）。返回报告 dict；``verification_status`` 为
    ``UNVERIFIED`` 时严禁判绿或报用户确认启用。
    """
    start = clock()
    base = Path(run_dir) if run_dir else (Path(report).parent if report else None)
    report_path = Path(report) if report else (
        base / "stage0_0" / "stage0_report.json" if base else None)
    # PAUSED 下默认只读 dry-run；显式单号试跑（trial=True + trial_mp_id）才允许
    # 在暂停态执行小规模写入，且必须经网关/预算/熔断约束，结果仅待用户确认。
    trial = bool(trial)
    trial_mp_id = str(trial_mp_id or "")
    effective_dry_run = bool(dry_run) or (bool(paused) and not trial)
    effective_network_confirmed = bool(network_confirmed) and not effective_dry_run
    run_mode = ("dry_run" if effective_dry_run
                else ("trial" if trial else "production"))
    excl_path = Path(exclude_config) if exclude_config else DEFAULT_EXCLUDE_CONFIG
    discover = discovery_fn or discover_stage0_new_accounts
    effective_checks_no_fail, checks_state = wc.checks_passed(checks_no_fail, checks_output)
    result = {
        "status": "UNVERIFIED", "stopped_reason": "", "circuit_break": False,
        "reason_codes": [], "credential_manual_update_required": False,
        "credential_policy_note": CREDENTIAL_POLICY_NOTE,
        "verification_status": "UNVERIFIED",
        "dry_run": effective_dry_run, "paused": bool(paused),
        "trial": trial, "trial_mp_id": trial_mp_id, "run_mode": run_mode,
        "network_confirmed": False,
        "checks_no_fail": effective_checks_no_fail,
        "checks_output_has_fail": checks_state["has_fail"],
        "checks_output_unverified": checks_state["unverified"],
        "config": str(config), "exclude_config": str(excl_path),
        "inventory_keys": str(inventory_keys or ""),
        "state": str(state or ""), "ledger_dir": str(ledger_dir or ""),
        "report": str(report_path or ""),
        "discovery": {}, "accounts": [], "slice_report": {}, "stats": {},
        "imported_count": 0, "dry_run_count": 0, "ledger_accounting": {},
        "elapsed_sec": 0.0, "automation_status": "PAUSED",
    }

    def finish(status, stopped_reason="", circuit_break=False):
        result["status"] = status
        result["stopped_reason"] = stopped_reason
        result["circuit_break"] = bool(circuit_break)
        result["elapsed_sec"] = round(max(0.0, clock() - start), 1)
        if circuit_break:
            result["reason_codes"] = list(CREDENTIAL_CODES)
            result["credential_manual_update_required"] = True
        verified, eff_checks, _cs = evaluate_verification(
            result["network_confirmed"], result["imported_count"],
            result["checks_no_fail"], status, circuit_break,
            effective_dry_run, checks_output=None)
        result["checks_no_fail"] = eff_checks
        result["verification_status"] = (
            "VERIFIED_PENDING_USER_CONFIRMATION" if verified else "UNVERIFIED")
        if report_path:
            wc.atomic_write_json(report_path, result)
        return result

    if trial and not trial_mp_id:
        result["reason_codes"] = ["TRIAL_MP_ID_REQUIRED"]
        return finish("UNVERIFIED", "TRIAL_MP_ID_REQUIRED")

    disc = discover(
        config=config, config_names=config_names, feed_ids=feed_ids,
        feeds_json=feeds_json, db=db, shelf_books=shelf_books,
        shelf_json=shelf_json, shelf_provider=shelf_provider,
        http_get=http_get, shelf_online=shelf_online, cookie=cookie,
        exclude_config=excl_path, network_confirmed=effective_network_confirmed,
    )
    result["discovery"] = disc
    if disc.get("status") == "CIRCUIT_BREAK":
        result["credential_manual_update_required"] = True
        return finish("CIRCUIT_BREAK", CREDENTIAL_POLICY_NOTE, circuit_break=True)
    if disc.get("status") != "OK":
        result["reason_codes"] = list(disc.get("reason_codes") or [])
        return finish("UNVERIFIED", "DISCOVERY_UNVERIFIED")

    accounts = {str(a["mp_id"]): str(a.get("mp_name") or "")
                for a in disc.get("new_accounts") or [] if a.get("mp_id")}
    if trial:
        if trial_mp_id not in accounts:
            result["reason_codes"] = ["TRIAL_ACCOUNT_NOT_DISCOVERED"]
            return finish("UNVERIFIED", "TRIAL_ACCOUNT_NOT_DISCOVERED")
        accounts = {trial_mp_id: accounts[trial_mp_id]}
        max_accounts = 1
        max_slices = 1
        max_articles = min(int(max_articles), TRIAL_MAX_ARTICLES)
        max_seconds = min(int(max_seconds), TRIAL_MAX_SECONDS)
    result["accounts"] = sorted(accounts)
    if not accounts:
        return finish("NO_NEW_ACCOUNTS", "ZERO_DISCOVERY_AFTER_EXCLUDE")

    if effective_dry_run:
        if base is None:
            raise ValueError("RUN_DIR_REQUIRED_FOR_DRY_RUN")
        isolated = _isolate_dry_run(base, state, ledger_dir)
        effective_state, effective_ledger = isolated["state"], isolated["ledger_dir"]
        effective_checkpoint = checkpoint or isolated["checkpoint"]
        effective_checkpoint_dir = checkpoint_dir or isolated["checkpoint_dir"]
        effective_apply_config = False
        effective_gateway_factory = (
            wc.dry_gateway_factory(gateway_factory)
            if gateway_factory is not None else None)
    else:
        if not state or not ledger_dir:
            raise ValueError("STATE_AND_LEDGER_REQUIRED: 请注入 --state 与 --ledger-dir")
        effective_state, effective_ledger = Path(state), Path(ledger_dir)
        effective_checkpoint = Path(checkpoint) if checkpoint else (
            base / "stage0_0" / "runner_checkpoint.json" if base else None)
        effective_checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir else (
            base / "stage0_0" / "checkpoints" if base else None)
        # 试跑只验证单号切片，不改订阅配置
        effective_apply_config = bool(apply_config) and not trial
        effective_gateway_factory = gateway_factory

    # 注入 db_reader 表示离线夹具已带清单，不再触发 #47 子进程回填；
    # 在线运行沿用 #47 的 backfill_weread_full.py 全量历史清单回填。
    effective_skip_backfill = bool(skip_backfill) or db_reader is not None
    fn = slice_runner or sr.run_slice_continuation
    slice_rep = fn(
        accounts=accounts, exclude_config=excl_path,
        checkpoint=effective_checkpoint, checkpoint_dir=effective_checkpoint_dir,
        report=None,
        max_articles=min(bs.DEFAULT_MAX_ARTICLES, max(1, int(max_articles))),
        max_seconds=min(bs.DEFAULT_MAX_SECONDS, max(1, int(max_seconds))),
        max_accounts=max_accounts, max_slices=max_slices, deadline=deadline,
        dry_run=effective_dry_run, network_confirmed=effective_network_confirmed,
        articles_jsonl=articles_jsonl, db=db, config=config,
        state=effective_state, ledger_dir=effective_ledger,
        inventory_keys=inventory_keys, api_cjs=api_cjs,
        session_path=session_path, lic_path=lic_path,
        apply_config=effective_apply_config, config_paths=config_paths,
        backfill_cmd=backfill_cmd, backfill_runner=backfill_runner,
        skip_backfill=effective_skip_backfill, http_get=http_get,
        db_reader=db_reader, body_extractor=body_extractor,
        gateway_factory=effective_gateway_factory, config_writer=config_writer,
        cover_get=cover_get, credential_sync=credential_sync,
        credential_backup=credential_backup, auth_circuit_break=auth_circuit_break,
        pause=pause, clock=clock, sleep_fn=sleep_fn,
    )
    result["slice_report"] = {k: v for k, v in slice_rep.items()
                              if k != "slice_reports"}
    result["stats"] = dict(slice_rep.get("stats") or {})
    result["imported_count"] = _sum_imported(result["stats"])
    result["dry_run_count"] = _sum_dry_run(result["stats"])
    cb = bool(slice_rep.get("circuit_break") or result["stats"].get("circuit_break"))
    stopped = str(slice_rep.get("stopped_reason") or "")
    ledger_file = effective_ledger / gw.URL_LEDGER
    if ledger_file.is_file():
        acc = gw.compute_accounting(ledger_file)
        result["ledger_accounting"] = {
            "unaccounted": acc.get("unaccounted", 0),
            "orphans": acc.get("orphans", 0),
            "identified": acc.get("identified", 0),
        }
    result["network_confirmed"] = effective_network_confirmed
    return finish(slice_rep.get("status") or "OK", stopped, circuit_break=cb)


# ---------------------------------------------------------------------------
# CLI（只读发现 + 写阶段；所有路径由参数注入）
# ---------------------------------------------------------------------------
def _common_args(ap):
    ap.add_argument("--config", required=True, help="运行态 config.json（kb_id 来源）")
    ap.add_argument("--exclude-config", default=str(DEFAULT_EXCLUDE_CONFIG))
    ap.add_argument("--shelf-json", default=None, help="书架 books 离线 JSON（只读）")
    ap.add_argument("--feeds-json", default=None, help="既有 feeds 清单 JSON/文本")
    ap.add_argument("--db", default=None, help="we-mp-rss db.db（只读 feeds 与待拉清单）")
    ap.add_argument("--cookie-file", default=None,
                    help="yaml lic/session 或纯文本 cookie（仅在线只读发现，绝不回显）")
    ap.add_argument("--shelf-online", action="store_true",
                    help="显式在线读取 /web/shelf/sync；不得与 --dry-run 混淆")
    ap.add_argument("--report", default=None, help="运行报告 JSON 路径")


def self_test():
    """RED/GREEN 故障注入自检（CODING_STANDARDS.md 汇总器自检四类）。"""
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] SELFTEST {name}")

    # GREEN：真实入库 >=1 + 已确认 + 检查链干净
    ok, eff, _ = evaluate_verification(True, 1, True, "OK", False, False,
                                       checks_output="FAIL=0 WARN=0\n[PASS] ok")
    check("GREEN: 入库>=1 + 已确认 + 无 FAIL 才判绿", ok and eff)

    # 1) 空集合：0 入库不得判绿
    ok, _eff, _ = evaluate_verification(True, 0, True, "OK", False, False,
                                        checks_output="FAIL=0\n")
    check("FAULT_EMPTY_SET: 0 入库拒绝判绿", not ok)

    # 2) 计数丢失：dry-run 计数不得冒充真实入库
    ok, _eff, _ = evaluate_verification(True, 0, True, "OK", False, True,
                                        checks_output="FAIL=0\n")
    check("FAULT_COUNT_LOSS: dry-run 0 真实入库不得判绿", not ok)

    # 3) SKIP / UNVERIFIED 判失败
    ok, eff, st = evaluate_verification(True, 1, True, "OK", False, False,
                                        checks_output="[SKIP] CORE_CHECK\n")
    check("FAULT_SKIP_UNVERIFIED: SKIP/UNVERIFIED 判失败",
          (not ok) and (not eff) and st["unverified"])

    # 4) 子进程 exit=0 但输出含 FAIL 标记仍判失败
    ok, eff, st = evaluate_verification(True, 1, True, "OK", False, False,
                                        checks_output="[FAIL] INJECTED\nFAIL=1\n")
    check("FAULT_CHILD_FAIL_ZERO_EXIT: 输出含 FAIL 仍判失败",
          (not ok) and (not eff) and st["has_fail"])

    failed = [n for n, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAIL: {len(failed)}/{len(checks)}", file=sys.stderr)
        for name in failed:
            print(f"  FAILED: {name}", file=sys.stderr)
        return 1
    print(f"SELFTEST PASS ({len(checks)} checks)")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--self-test", action="store_true",
                    help="RED/GREEN 故障注入自检（不读仓库业务状态）")
    sub = ap.add_subparsers(dest="command")
    disc = sub.add_parser("discover", help="阶段 0.0 只读发现（单向差集 + 排除名单）")
    _common_args(disc)
    disc.add_argument("--network-confirmed", action="store_true",
                      help="仅真实在线验收由人工显式传入；离线恒为 false")
    run = sub.add_parser("run", help="阶段 0.0 写阶段（复用 #47/#48 有界切片与网关）")
    _common_args(run)
    run.add_argument("--state", default=None, help="运行态 IMA state.json")
    run.add_argument("--ledger-dir", default=None, help="运行态台账目录")
    run.add_argument("--inventory-keys", default=None, help="运行态 IMA 库存判重键 jsonl")
    run.add_argument("--articles-jsonl", default=None, help="aid 权威清单")
    run.add_argument("--api-cjs", default=None)
    run.add_argument("--run-dir", default=None, help="运行目录（dry-run 隔离区落点）")
    run.add_argument("--checkpoint", default=None)
    run.add_argument("--checkpoint-dir", default=None)
    run.add_argument("--max-articles", type=int, default=bs.DEFAULT_MAX_ARTICLES)
    run.add_argument("--max-seconds", type=int, default=bs.DEFAULT_MAX_SECONDS)
    run.add_argument("--max-accounts", type=int, default=None)
    run.add_argument("--max-slices", type=int, default=None)
    run.add_argument("--deadline", default=None)
    run.add_argument("--session-path", default=None, help="weread_session.yaml（-2012 双源写回）")
    run.add_argument("--lic-path", default=None, help="wx.lic（-2012 双源写回）")
    run.add_argument("--apply-config", action="store_true")
    run.add_argument("--config-paths", nargs="*", default=None)
    run.add_argument("--backfill-cmd", nargs="*", default=None)
    run.add_argument("--skip-backfill", action="store_true")
    run.add_argument("--auth-circuit-break", type=int, default=bs.DEFAULT_AUTH_CIRCUIT_BREAK)
    run.add_argument("--pause", type=float, default=0.0)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--paused", action="store_true",
                     help="自动化 PAUSED 闸门：默认只读 dry-run；单号试跑需显式 --trial")
    run.add_argument("--trial", action="store_true",
                     help="PAUSED 下显式单号小规模试跑（需 --trial-mp-id，仅经网关）")
    run.add_argument("--trial-mp-id", default=None, help="试跑唯一账号 mp_id")
    run.add_argument("--checks-no-fail", action="store_true",
                     help="外部检查链已确认无 FAIL；防空转断言必要证据之一")
    run.add_argument("--checks-output", default=None,
                     help="外部检查链输出文本或文件；含 FAIL/SKIP/UNVERIFIED 标记判失败")
    run.add_argument("--network-confirmed", action="store_true",
                     help="仅真实在线验收由人工显式传入；离线恒为 false")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.command not in ("discover", "run"):
        ap.print_help()
        return 2
    try:
        cookie = _read_cookie_file(args.cookie_file) if args.cookie_file else ""
        if args.shelf_online and not cookie:
            ap.error("--shelf-online 需要 --cookie-file（不回显凭据明文）")
        checks_output = getattr(args, "checks_output", None)
        if checks_output and Path(checks_output).is_file():
            checks_output = Path(checks_output).read_text(encoding="utf-8",
                                                          errors="replace")
        if args.command == "discover":
            rep = discover_stage0_new_accounts(
                config=args.config, feeds_json=args.feeds_json, db=args.db,
                shelf_json=args.shelf_json, shelf_online=args.shelf_online,
                cookie=cookie, exclude_config=args.exclude_config,
                network_confirmed=args.network_confirmed,
            )
            if args.report:
                wc.atomic_write_json(args.report, rep)
            print("STAGE0_DISCOVERY " + json.dumps(rep, ensure_ascii=False), flush=True)
            return 1 if rep.get("status") == "CIRCUIT_BREAK" else 0
        rep = run_stage0_incremental(
            config=args.config, state=args.state, ledger_dir=args.ledger_dir,
            inventory_keys=args.inventory_keys, exclude_config=args.exclude_config,
            articles_jsonl=args.articles_jsonl, db=args.db,
            shelf_json=args.shelf_json, shelf_online=args.shelf_online,
            feeds_json=args.feeds_json, cookie=cookie, api_cjs=args.api_cjs,
            run_dir=args.run_dir, checkpoint=args.checkpoint,
            checkpoint_dir=args.checkpoint_dir, report=args.report,
            max_articles=args.max_articles, max_seconds=args.max_seconds,
            max_accounts=args.max_accounts, max_slices=args.max_slices,
            deadline=args.deadline, dry_run=args.dry_run, paused=args.paused,
            trial=args.trial, trial_mp_id=args.trial_mp_id,
            network_confirmed=args.network_confirmed,
            checks_no_fail=args.checks_no_fail, checks_output=checks_output,
            apply_config=args.apply_config,
            config_paths=args.config_paths, backfill_cmd=args.backfill_cmd,
            skip_backfill=args.skip_backfill,
            session_path=args.session_path, lic_path=args.lic_path,
            auth_circuit_break=args.auth_circuit_break, pause=args.pause,
        )
    except (ValueError, OSError) as exc:
        print(f"STAGE0_ERROR: {exc}", file=sys.stderr)
        return 2
    print("STAGE0_SUMMARY " + json.dumps({
        k: v for k, v in rep.items() if k not in ("discovery", "slice_report")
    }, ensure_ascii=False), flush=True)
    return 1 if rep.get("circuit_break") or rep.get("status") == "BACKFILL_FAILED" else 0


if __name__ == "__main__":
    sys.exit(main())
