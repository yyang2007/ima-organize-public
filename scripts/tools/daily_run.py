#!/usr/bin/env python3
"""spec #34 / issue #40 每日运行编排器（离线可测、无 import 期副作用）。

把 V1–V3 能力串成一次每日运行并产出稳定报告：
    stage0_0（新号发现 + 有界切片增量，spec #46/#49）
    -> stage0 采集 -> identity_mirror -> diff -> stage35 对账补缺/backfill
    -> stage36 专题 plan+execute -> stage36 常规 plan+execute
    -> guard_verify(verify_pipeline.py) -> guard_bypass(check_write_bypass.py)
默认链需要 --ima-snapshot（可由 enumerate_ima_snapshot.py 冻结产出）、--state、
--reorg；离线运行再用 --weread-fixture/--og-resolutions/--api-cjs/--kb-id 注入夹具/假适配器。

设计约束（对应 research/orchestration_alerting.md §6/§9/§10）：
- 阶段按固定顺序执行；任一阶段非零退出或结果硬失败 -> fail-fast，后续阶段不执行。
- 阶段 CLI 是注入的 command spec（--stage-cmd name=cmd），测试可注入假 CLI；
  `{report}`/`{python}`/`{run_dir}`/`{config}` 等占位符在运行时替换。
- 阶段结果只从 `--report` JSON 或「含 {"date" 的可解析行」读取，绝不抓末行
  （_automation_runs/2026-12-13/run.md:277 的假跳过 bug）。
- 自动模式前置通过即执行并写 plan_summary.json；手动模式默认 dry-run 预览，
  写阶段需 confirm-token（plan sha）门禁；两模式都出 plan / run_report.json / run.md。
- 账号名单读 --config 的 accounts[].name（默认 scripts/monitor/config.json），
  空/未映射 fail-closed，不硬编码 31。
- verify_pipeline.py --json 结果原样嵌入 guard.verify；check_write_bypass.py --json
  原样嵌入 guard.bypass；no_gateway_bypass 仅 violations==[] 时为 true。
- 写 API 失败 / 守卫 FAIL / I2>0 / unaccounted>0 / 凭据失效 / 未预期 -> 硬失败。
- 报告/pause 类产物原子写 + 文件锁，避免与日任务并发 last-write-wins。
- 通知适配器默认写 <run-dir>/alerts.jsonl + stdout [ALERT]；--notifier 可注入外部命令
  （alert JSON 走 stdin）；真实「对话推送」离线不可用，不得声称已外发。

用法：
  python scripts/tools/daily_run.py run --mode auto \\
      --config scripts/monitor/config.json --run-dir _automation_runs/2026-12-16 \\
      --offline --report <path>
  python scripts/tools/daily_run.py --self-test
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_VERSION = "spec34-daily-run/v1"
DEFAULT_CONFIG = REPO_ROOT / "scripts" / "monitor" / "config.json"
DEFAULT_THRESHOLD = 3
REPORT_NAME = "run_report.json"
PLAN_NAME = "plan_summary.json"

# issue #43：异常分级/暂停/通知策略模块可注入；共享原子 IO helper 复用同一实现
# （CODING_STANDARDS.md:18-22 共享 helper 优先于跨脚本复制）。
try:
    from scripts.tools import exception_policy as _policy
    from scripts.tools import intentional_exclusions as _exclusions
    from scripts.tools.exception_policy import (
        artifact_lock, atomic_write as _atomic_write,
    )
except ImportError:  # python scripts/tools/daily_run.py 直接执行时 scripts/tools 在 sys.path
    import exception_policy as _policy  # type: ignore
    import intentional_exclusions as _exclusions  # type: ignore
    from exception_policy import (  # type: ignore
        artifact_lock, atomic_write as _atomic_write,
    )

# 固定阶段顺序。writes=True 的阶段在手动预览（无 confirm-token）时跳过。
STAGE_ORDER = [
    # spec #46 / #49：阶段 0.0 只读发现 + 写阶段（复用 #47/#48 有界切片与统一写入网关）
    {"name": "stage0_0_discover", "writes": False,
     "report_rel": "stage0_0/discovery_report.json",
     "default_cmd": ('{python} scripts/tools/weread_stage0.py discover '
                     '--config {config} --exclude-config {exclude_config} '
                     '{shelf_json_arg} {shelf_online_arg} {cookie_file_arg} '
                     '{feeds_json_arg} {weread_db_arg} --report {report}')},
    {"name": "stage0_0_write", "writes": True,
     "report_rel": "stage0_0/stage0_report.json",
     "default_cmd": ('{python} scripts/tools/weread_stage0.py run '
                     '--config {config} --state {state} --ledger-dir {ledger_dir} '
                     '{stage0_inventory_keys_arg} --exclude-config {exclude_config} '
                     '--run-dir {run_dir} --checkpoint {stage0_0_checkpoint} '
                     '--checkpoint-dir {stage0_0_checkpoint_dir} --report {report} '
                     '{shelf_json_arg} {shelf_online_arg} {cookie_file_arg} '
                     '{feeds_json_arg} {weread_db_arg} '
                     '{articles_jsonl_arg} {api_cjs_arg} {session_path_arg} {lic_path_arg} '
                     '{dry_run} {stage0_apply_config_arg} {stage0_max_accounts_arg} '
                     '{stage0_max_slices_arg} {stage0_network_confirmed_arg}')},
    {"name": "stage0_collect", "writes": False,
     "report_rel": "stage0/account_status.json",
     "default_cmd": ('{python} scripts/tools/enumerate_weread_readonly.py '
                     '--out-dir {out_dir} --accounts-config {config} {weread_fixture_arg}')},
    {"name": "stage0_identity_mirror", "writes": False,
     "report_rel": "stage0/mirror_report.json",
     "default_cmd": ('{python} scripts/tools/build_identity_mirror.py '
                     '--weread-export {stage0}/exports --ima-snapshot {snapshot} '
                     '--state {state} --out {mirror} {og_resolutions_arg} '
                     '--report {report}')},
    {"name": "stage0_diff", "writes": False,
     "report_rel": "diff/diff_report.json",
     "default_cmd": ('{python} scripts/tools/build_weread_minus_ima.py '
                     '--baseline {stage0}/weread_baseline.jsonl '
                     '--account-status {stage0}/account_status.json '
                     '--identity-mirror {mirror} --ima-snapshot {snapshot} '
                     '--out-dir {diff_dir} --report {report}')},
    {"name": "stage35_backfill", "writes": True,
     "report_rel": "stage35/backfill_report.json",
     "default_cmd": ('{python} scripts/tools/backfill_weread_gaps.py '
                     '--diff-dir {diff_dir} '
                     '--account-status {stage0}/account_status.json '
                     '--state {state} --ledger-dir {ledger_dir} --report {report} '
                     '{dry_run} {fixture_arg} {api_cjs_arg} {kb_id_arg} '
                     '{exclude_list_arg} {daily_budget_arg}')},
    {"name": "stage36_relocation_topic_plan", "writes": False,
     "report_rel": "stage36_topic/relocation_plan.json",
     "default_cmd": ('{python} scripts/tools/relocation.py plan --kind topic '
                     '--snapshot {snapshot} --out-dir {out_dir} --folders {reorg} '
                     '--run-dir {run_dir} {monitor_state_arg} {now_arg}')},
    {"name": "stage36_relocation_topic", "writes": True,
     "report_rel": "stage36_topic/relocation_execute_report.json",
     "default_cmd": ('{python} scripts/tools/relocation.py execute '
                     '--plan {plan} --ledger-dir {ledger_dir} --reorg {reorg} '
                     '{auto} {confirm_token_arg} {gateway_factory_arg} {api_cjs_arg} '
                     '{daily_budget_arg}')},
    {"name": "stage36_relocation_regular_plan", "writes": False,
     "report_rel": "stage36_regular/relocation_plan.json",
     "default_cmd": ('{python} scripts/tools/relocation.py plan --kind regular '
                     '--snapshot {snapshot} --out-dir {out_dir} --folders {reorg} '
                     '--run-dir {run_dir} {monitor_state_arg} {now_arg}')},
    {"name": "stage36_relocation_regular", "writes": True,
     "report_rel": "stage36_regular/relocation_execute_report.json",
     "default_cmd": ('{python} scripts/tools/relocation.py execute '
                     '--plan {plan} --ledger-dir {ledger_dir} --reorg {reorg} '
                     '{auto} {confirm_token_arg} {gateway_factory_arg} {api_cjs_arg} '
                     '{daily_budget_arg}')},
    {"name": "guard_verify", "writes": False,
     "report_rel": "guard_verify.json",
     "default_cmd": ('{python} scripts/tools/verify_pipeline.py --json {offline}')},
    {"name": "guard_bypass", "writes": False,
     "report_rel": "guard_bypass.json",
     "default_cmd": '{python} scripts/tools/check_write_bypass.py --json'},
    {"name": "guard_ima_duplicates", "writes": False,
     "report_rel": "guard_ima_duplicates.json",
     "default_cmd": ('{python} scripts/tools/check_ima_duplicates.py '
                     '--inventory {snapshot} --keys {inventory_keys} '
                     '--max-groups {dup_max_groups} --report {report}')},
]
STAGE_BY_NAME = {s["name"]: s for s in STAGE_ORDER}

# 硬失败 reason_code（research §7）：写 API 失败 / 守卫 FAIL / 凭据失效 / 未预期。
HARD_REASON_CODES = {
    "IMA_BAD_RESPONSE", "IMA_CALL_EXCEPTION", "RATE_LIMIT_RETRY_EXHAUSTED",
    "RATE_LIMIT_HALTED", "MOVE_FAILED", "STATE_UNAVAILABLE", "STATE_WRITE_FAILED",
    "KB_ID_MISSING", "GUARD_FAIL", "I2_NEW_SHELL", "UNACCOUNTED", "GATEWAY_BYPASS",
    "CONFIRM_TOKEN_MISMATCH", "ACCOUNTS_CONFIG_EMPTY", "ACCOUNTS_UNMAPPED",
    "PLAN_ERROR", "STAGE_FAILED", "skey_expired_twice", "BLOCKED_BY_SKEY",
    "MOVED_NEW_MEDIA_ID_UNRESOLVED", "IMA_DUPLICATE_GROUPS",
    "IMA_DUPLICATE_INPUT_MISSING",
}
HARD_REASON_PREFIXES = ("IMA_ERROR_", "IMA_CODE_", "MOVE_RET_CODE_")


def _num(value):
    try:
        if isinstance(value, bool):
            return int(value)
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _is_hard_code(code):
    code = str(code or "")
    return code in HARD_REASON_CODES or code.startswith(HARD_REASON_PREFIXES)


# ---------- 原子写（artifact_lock / _atomic_write 来自 exception_policy 共享 helper） ----------

def _write_json(path, obj):
    with artifact_lock(path):
        _atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _append_jsonl(path, obj):
    with artifact_lock(path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")


# ---------- 阶段结果解析（禁止抓末行） ----------

def _parse_json_object(text):
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def extract_stage_result(stdout, report_path):
    """先读 --report JSON；否则扫含 `{"date"` 的可解析行；绝不取 splitlines()[-1]。"""
    if report_path:
        try:
            obj = _parse_json_object(Path(report_path).read_text(encoding="utf-8"))
            if obj is not None:
                return obj, "report"
        except OSError:
            pass
    obj = _parse_json_object((stdout or "").strip())
    if obj is not None:
        return obj, "stdout-json"
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if '{"date"' in stripped or (stripped.startswith("{") and stripped.endswith("}")):
            obj = _parse_json_object(stripped)
            if obj is not None:
                return obj, "stdout-line"
    return None, "none"


def _stage_hard_fail(result, codes=None):
    # review S2：与 exception_policy 共用同一判据，避免规则漂移（I5）。
    evidence = getattr(_policy, "hard_evidence", None)
    if callable(evidence):
        return bool(evidence(result, codes))
    # 注入了不含共享 helper 的 policy 时保留本地保守判据。
    if not isinstance(result, dict):
        return True
    if result.get("ok") is False:
        return True
    if str(result.get("status", "")).upper() in ("FAIL", "FAILED", "ERROR"):
        return True
    if any(_is_hard_code(c) for c in (result.get("reason_codes") or [])):
        return True
    if _num(result.get("unaccounted")) > 0 or _num(result.get("FAIL")) > 0 \
            or _num(result.get("I2_new_shell")) > 0:
        return True
    violations = result.get("violations")
    if isinstance(violations, list) and violations:
        return True
    failed = result.get("failed")
    if isinstance(failed, list) and failed:
        return True
    if _num(failed) > 0:
        return True
    inv = result.get("invariants")
    if isinstance(inv, dict) and any(v is False for v in inv.values()):
        return True
    if result.get("exit_code") not in (None, 0, "0"):
        return True
    return False


# ---------- 守卫评估 ----------

def _verify_fail_count(verify):
    if "FAIL" in verify:
        return _num(verify.get("FAIL"))
    return sum(1 for r in (verify.get("results") or [])
               if isinstance(r, dict) and r.get("level") == "FAIL" and not r.get("ok"))


def _verify_i2_count(verify):
    if "I2_new_shell" in verify:
        return _num(verify.get("I2_new_shell"))
    for r in (verify.get("results") or []):
        if isinstance(r, dict) and r.get("code") == "I2_token_url_new":
            if r.get("ok"):
                return 0
            m = re.search(r"新增空壳\s*(\d+)\s*条", str(r.get("detail", "")))
            return int(m.group(1)) if m else 1
    if "ok" in verify:
        return 0 if verify.get("ok") is True else 1
    return 1  # 无任何证据 fail-closed


def evaluate_guard(stage_results, selected):
    verify = stage_results.get("guard_verify") if isinstance(
        stage_results.get("guard_verify"), dict) else {}
    bypass = stage_results.get("guard_bypass") if isinstance(
        stage_results.get("guard_bypass"), dict) else {}
    dup = stage_results.get("guard_ima_duplicates") if isinstance(
        stage_results.get("guard_ima_duplicates"), dict) else {}
    guards_ran = "guard_verify" in selected and "guard_bypass" in selected
    # 重复组守卫为可选阶段：入选却无结果按 fail-closed 处理；未入选不影响旧口径。
    if "guard_ima_duplicates" in selected:
        dup_ok = bool(dup) and dup.get("ok") is True
    else:
        dup_ok = True
    dup_groups = _num(dup.get("duplicate_groups"))
    fail = _verify_fail_count(verify)
    i2 = _verify_i2_count(verify)
    unaccounted = (_num(verify.get("unaccounted")) if "unaccounted" in verify
                   else _num(verify.get("accounting", {}).get("unaccounted")))
    if not verify:
        unaccounted = 1
    violations = bypass.get("violations")
    # review N2：扫描到 0 文件不得 vacuous pass；注入的旧报告缺 files 时保守视为有证据。
    scanned_files = _num(bypass.get("files", 1))
    no_bypass = (isinstance(violations, list) and len(violations) == 0
                 and scanned_files > 0)
    verify_ok = verify.get("ok") is True if "ok" in verify else (fail == 0)
    ok = bool(guards_ran and verify_ok and fail == 0 and i2 == 0
              and unaccounted == 0 and no_bypass and dup_ok)
    return {
        "ok": ok, "FAIL": fail, "I2_new_shell": i2, "unaccounted": unaccounted,
        "no_gateway_bypass": no_bypass,
        "ima_duplicates_ok": dup_ok, "duplicate_groups": dup_groups,
        "ima_duplicates": dup,
        "verify": verify, "bypass": bypass,
    }


# ---------- 报告聚合 ----------

def aggregate_dashboard(stages):
    found = added = failed = 0
    for stage in stages:
        counts = stage.get("counts") or {}
        if not isinstance(counts, dict):
            continue
        found += _num(counts.get("found") or counts.get("scanned")
                      or counts.get("candidates") or counts.get("planned_moves"))
        added += _num(counts.get("added") or counts.get("imported")
                      or counts.get("moved") or counts.get("moved_count"))
        fv = counts.get("failed")
        failed += len(fv) if isinstance(fv, list) else _num(fv)
    return {"found": found, "added": added, "failed": failed}


def _render_run_md(report):
    lines = [
        f"# 每日运行 {report['date']}", "",
        f"- run_id: `{report['run_id']}`",
        f"- mode: `{report['mode']}` (dry_run={report['dry_run']}, "
        f"confirm={report['confirm_state']}, offline={report['offline']})",
        f"- accounts: {report['accounts_count']} (source: `{report['accounts_source']}`)",
        f"- exit_status: {report['exit_status']}", "", "## 阶段", "",
        "| 阶段 | 状态 | exit_code | counts | reason_codes |",
        "| --- | --- | --- | --- | --- |",
    ]
    for s in report["stages"]:
        lines.append("| {} | {} | {} | {} | {} |".format(
            s["name"], s["status"], s["exit_code"],
            json.dumps(s.get("counts") or {}, ensure_ascii=False, sort_keys=True),
            ",".join(s.get("reason_codes") or []) or "-"))
    guard = report["guard"]
    lines += ["", "## 守卫", "",
              f"- ok={guard['ok']} FAIL={guard['FAIL']} "
              f"I2_new_shell={guard['I2_new_shell']} "
              f"unaccounted={guard['unaccounted']} "
              f"no_gateway_bypass={guard['no_gateway_bypass']} "
              f"ima_duplicates_ok={guard.get('ima_duplicates_ok')} "
              f"duplicate_groups={guard.get('duplicate_groups')}",
              "", "## 告警", ""]
    lines += [f"- {json.dumps(a, ensure_ascii=False, sort_keys=True)}"
              for a in report["alerts"]] or ["- （无）"]
    lines += ["", "## pending", ""]
    lines += [json.dumps(p, ensure_ascii=False, sort_keys=True)
              for p in report["pending_list"]] or ["（无）"]
    return "\n".join(lines) + "\n"


# ---------- 命令模板替换 ----------

class _RawArg(str):
    """已经是完整、可信的 CLI 片段（开关或含 shlex.quote 的参数），不再二次引用。"""


def _as_epoch(value):
    """ISO 时间 -> epoch 秒；已是数字则原样返回；无法解析则不注入。"""
    if value is None or str(value) == "":
        return ""
    try:
        return str(float(value))
    except (TypeError, ValueError):
        pass
    try:
        return str(datetime.fromisoformat(str(value)).timestamp())
    except ValueError:
        return ""


def _quote_arg(value):
    """按宿主 shell 规则引用单个参数（review I3）。

    Windows 的 shell=True 走 cmd.exe，shlex.quote 的单引号不是引号，
    必须用 subprocess.list2cmdline；POSIX 仍用 shlex.quote。
    """
    text = str(value)
    return subprocess.list2cmdline([text]) if os.name == "nt" else shlex.quote(text)


def _opt(flag, value):
    """生成 `--flag <quoted-value>`；缺省时返回空片段，避免悬空开关。"""
    if value is None or str(value) == "":
        return _RawArg("")
    return _RawArg(f"{flag} {_quote_arg(str(value).replace(chr(92), '/'))}")


def _substitute(template, ctx):
    """所有插值按 shell 参数转义；路径含空格/引号不再被拆词（review I3）。"""
    result = str(template)
    for key, value in ctx.items():
        text = "" if value is None else str(value)
        if text and not isinstance(value, _RawArg):
            text = _quote_arg(text)
        result = result.replace("{" + key + "}", text)
    return result


def _child_env(strip_ima=True):
    """只读阶段/守卫剥离 IMA_*；写阶段透传凭据（review I3）。

    CODING_STANDARDS.md:24-28 只要求只读检查不接触凭据；在线写入必须由
    ima 包（OpenApi）从环境变量取得 IMA_API_CJS/IMA_CLIENT_ID/IMA_API_KEY。
    """
    env = dict(os.environ)
    if strip_ima:
        env = {k: v for k, v in env.items() if not k.startswith("IMA_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_command(cmd, strip_ima=True):
    proc = subprocess.run(cmd, shell=True, cwd=str(REPO_ROOT),
                          env=_child_env(strip_ima=strip_ima),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    return proc


def _notify(alert, notifier, notifier_cmd, run_dir):
    _append_jsonl(run_dir / "alerts.jsonl", alert)
    _atomic_write(run_dir / "last_alert.json",
                  json.dumps(alert, ensure_ascii=False, sort_keys=True) + "\n")
    print(f"[ALERT] {alert.get('code')} {alert.get('stage', '')}", file=sys.stderr)
    if callable(notifier):
        try:
            notifier(alert)
        except Exception:  # 通知失败不改变写入门禁结论
            pass
    elif notifier_cmd:
        try:
            subprocess.run(notifier_cmd, shell=True, cwd=str(REPO_ROOT), env=_child_env(),
                           input=json.dumps(alert, ensure_ascii=False) + "\n",
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        except OSError:
            pass


# ---------- 核心运行 ----------

def run_daily(*, mode, config, run_dir, stages=None, stage_cmds=None, notifier=None,
              notifier_cmd=None, now=None, state=None, reorg=None, offline=False,
              report=None, dry_run=False, confirm_token="", repo_root=None,
              pause_path=None, pause_store=None, policy=None, threshold=DEFAULT_THRESHOLD,
              weread_fixture=None, ima_snapshot=None, og_resolutions=None,
              api_cjs=None, gateway_factory=None, kb_id=None, monitor_state=None,
              inventory_keys=None, dup_max_groups=0, exclude_list=None,
              exclude_config=None, shelf_json=None, shelf_online=False,
              cookie_file=None, feeds_json=None,
              articles_jsonl=None, weread_db=None, session_path=None,
              lic_path=None, stage0_max_accounts=None, stage0_max_slices=None,
              stage0_apply_config=False, stage0_network_confirmed=False,
              enable_stage0_write=False, ledger_dir=None,
              python_exe=None, daily_budget=None):
    """执行一次每日运行，返回稳定报告 dict（无副作用于 import 期）。

    issue #43 注入接缝：pause_path / pause_store / policy / threshold；全部可选，
    默认 PauseStore(<repo>/config/pause.json) 与 exception_policy 模块。
    """
    root = Path(repo_root or REPO_ROOT)
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    if not exclude_list and _exclusions.DEFAULT_EXCLUSIONS.is_file():
        exclude_list = str(_exclusions.DEFAULT_EXCLUSIONS)
    if exclude_config is None:
        exclude_config = str(root / "config" / "weread_new_account_exclude.json")
    config = str(config)
    report_path = Path(report) if report else run_dir / REPORT_NAME
    plan_path = run_dir / PLAN_NAME
    date = str(now or datetime.now().isoformat())[:10]

    policy = policy or _policy
    store = pause_store or policy.PauseStore(
        pause_path or str(root / "config" / "pause.json"))
    pause_active = store.is_paused()  # fail-closed：暂停期间不得执行任何自动写入
    alerts = []
    pending = []
    stage_results = {}
    stage_records = []
    invoked = []

    # 账号名单：配置驱动，空 / 未映射 fail-closed。
    names = []
    accounts_error = ""
    config_data = {}
    try:
        data = json.loads(Path(config).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            config_data = data
        accounts = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(accounts, list) or not accounts:
            accounts_error = "ACCOUNTS_CONFIG_EMPTY"
        else:
            for item in accounts:
                if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                    accounts_error = "ACCOUNTS_UNMAPPED"
                    break
                names.append(str(item["name"]).strip())
    except (OSError, ValueError) as exc:
        accounts_error = "ACCOUNTS_CONFIG_EMPTY"
        alerts.append({"severity": "hard", "code": "ACCOUNTS_CONFIG_EMPTY",
                       "reason": f"{type(exc).__name__}: {exc}"})
    if accounts_error:
        alerts.append({"severity": "hard", "code": accounts_error})

    # spec #46 / #49 P3：阶段 0.0 写阶段默认关闭；仅在运行态配置显式
    # ``weread_new_accounts.stage0_write_enabled=true`` 或人工传
    # ``--enable-stage0-write``（且带确认票）时才进入执行链。
    cfg_new_accounts = config_data.get("weread_new_accounts") if isinstance(config_data, dict) else None
    stage0_write_enabled = bool(enable_stage0_write) or bool(
        isinstance(cfg_new_accounts, dict) and cfg_new_accounts.get("stage0_write_enabled") is True)

    selected = [s["name"] for s in STAGE_ORDER if stages is None or s["name"] in stages]
    if stages is None and not stage0_write_enabled and "stage0_0_write" in selected:
        selected = [n for n in selected if n != "stage0_0_write"]
    requested = list(stages or [])
    unknown = [n for n in requested if n not in STAGE_BY_NAME]
    if unknown:
        alerts.append({"severity": "hard", "code": "PLAN_ERROR",
                       "reason": "UNKNOWN_STAGE", "stages": unknown})

    cmds = dict(stage_cmds or {})
    plan_core = {
        "schema_version": "spec34-daily-run-plan/v1",
        "date": date, "mode": mode, "config": config,
        "accounts_count": len(names), "accounts_source": config,
        "offline": bool(offline), "state": str(state or ""), "reorg": str(reorg or ""),
        "exclude_list": str(exclude_list or ""),
        "exclude_config": str(exclude_config or ""),
        "stages": [{"name": n, "writes": STAGE_BY_NAME[n]["writes"],
                    "command": cmds.get(n, STAGE_BY_NAME[n]["default_cmd"])}
                   for n in selected],
    }
    plan_sha = hashlib.sha256(json.dumps(plan_core, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode("utf-8")).hexdigest()

    # 模式门禁：手动无 confirm-token = dry-run 预览，写阶段跳过；token 不符 fail-closed。
    effective_dry_run = bool(dry_run) or (mode == "manual" and not confirm_token)
    confirm_state = "N/A"
    token_error = ""
    if mode == "manual" and confirm_token:
        # review I3：confirm-token 必须是 64 位 sha，先校验再作为独立参数传递，
        # 携 shell 元字符的输入在模板替换前即被拒绝。
        is_sha = bool(re.fullmatch(r"[0-9a-fA-F]{64}", str(confirm_token)))
        confirm_state = ("CONFIRMED" if is_sha and confirm_token == plan_sha
                         else "MISMATCH")
        if confirm_state == "MISMATCH":
            token_error = "CONFIRM_TOKEN_MISMATCH"
            alerts.append({"severity": "hard", "code": token_error})
    elif mode == "manual":
        confirm_state = "PENDING"

    plan_artifact = dict(plan_core)
    plan_artifact.update({
        "plan_sha256": plan_sha, "dry_run": effective_dry_run,
        "confirm_state": confirm_state, "confirm_token_required": mode == "manual",
        "notification_delivery": "file/stdout (offline)",
    })
    _write_json(plan_path, plan_artifact)

    hard_error = bool(unknown or accounts_error or token_error)
    # --enable-stage0-write 人工开关：非 manual 模式也必须携带匹配当前
    # plan_sha256 的确认票，否则写阶段记为 SKIPPED_PENDING_CONFIRM。
    stage0_gate_pending = False
    if enable_stage0_write and not (mode == "manual" and confirm_state == "CONFIRMED"):
        is_sha = bool(re.fullmatch(r"[0-9a-fA-F]{64}", str(confirm_token)))
        stage0_gate_pending = not (is_sha and str(confirm_token) == plan_sha)
    if pause_active:
        pause_alert = {
            "severity": "hard", "code": "PAUSE_ACTIVE", "stage": "",
            "reason": "AUTO_WRITES_PAUSED_UNTIL_HUMAN_CONFIRMATION",
            "reason_codes": ["PAUSE_ACTIVE"], "pending_count": 0, "pending": [],
            "credential_manual_update_required": False,
            "pause_path": str(store.path),
            "notification_delivery": "file/stdout (offline)", "network_confirmed": False,
        }
        alerts.append(pause_alert)
        _notify(pause_alert, notifier, notifier_cmd, run_dir)
        hard_error = True
    ctx = {
        "python": str(python_exe or sys.executable).replace("\\", "/"),
        "run_dir": str(run_dir).replace("\\", "/"),
        "config": str(config).replace("\\", "/"), "accounts": str(config).replace("\\", "/"),
        "report": "",
        "state": str(state or (run_dir / "state.json")).replace("\\", "/"),
        "reorg": str(reorg or "").replace("\\", "/"),
        "stage0": str(run_dir / "stage0").replace("\\", "/"),
        "mirror": str(run_dir / "stage0" / "identity_mirror.jsonl").replace("\\", "/"),
        "snapshot": str(ima_snapshot or (run_dir / "stage0" / "ima_snapshot.jsonl")).replace("\\", "/"),
        "diff_dir": str(run_dir / "diff").replace("\\", "/"),
        "ledger_dir": str(ledger_dir or (run_dir / "ledger")).replace("\\", "/"),
        "offline": _RawArg("--offline" if offline else ""),
        "fixture_arg": _RawArg("--offline-fixture" if offline else ""),
        "dry_run": _RawArg("--dry-run" if effective_dry_run else ""),
        "auto": _RawArg("--auto" if mode == "auto" else ""),
        "weread_fixture_arg": _opt("--fixture", weread_fixture),
        "og_resolutions_arg": _opt("--og-resolutions", og_resolutions),
        "api_cjs_arg": _opt("--api-cjs", api_cjs),
        "kb_id_arg": _opt("--kb-id", kb_id),
        "gateway_factory_arg": _opt("--gateway-factory", gateway_factory),
        "monitor_state_arg": _opt("--monitor-state", monitor_state),
        "daily_budget_arg": _opt("--budget", daily_budget),
        "inventory_keys": str(inventory_keys or "").replace("\\", "/"),
        "dup_max_groups": str(int(dup_max_groups)),
        "exclude_list_arg": _opt("--exclude-list", exclude_list),
        # 阶段 0.0（spec #46 / #49）：运行态路径全部由 CLI/配置注入，不写死库 ID
        "exclude_config": str(exclude_config or "").replace("\\", "/"),
        "shelf_json_arg": _opt("--shelf-json", shelf_json),
        "shelf_online_arg": _RawArg("--shelf-online" if shelf_online else ""),
        "cookie_file_arg": _opt("--cookie-file", cookie_file),
        "feeds_json_arg": _opt("--feeds-json", feeds_json),
        "weread_db_arg": _opt("--db", weread_db),
        "articles_jsonl_arg": _opt("--articles-jsonl", articles_jsonl),
        "session_path_arg": _opt("--session-path", session_path),
        "lic_path_arg": _opt("--lic-path", lic_path),
        "stage0_inventory_keys_arg": _opt("--inventory-keys", inventory_keys),
        "stage0_apply_config_arg": _RawArg("--apply-config" if stage0_apply_config
                                          and not effective_dry_run else ""),
        "stage0_max_accounts_arg": _opt("--max-accounts", stage0_max_accounts),
        "stage0_max_slices_arg": _opt("--max-slices", stage0_max_slices),
        "stage0_network_confirmed_arg": _RawArg(
            "--network-confirmed" if stage0_network_confirmed and not effective_dry_run else ""),
        "stage0_0_checkpoint": str(run_dir / "stage0_0" / "runner_checkpoint.json"
                                   ).replace("\\", "/"),
        "stage0_0_checkpoint_dir": str(run_dir / "stage0_0" / "checkpoints"
                                       ).replace("\\", "/"),
        # relocation.py plan 的 --now 是 epoch 浮点；CLI 的 --now 是 ISO 时间。
        "now_arg": _opt("--now", _as_epoch(now)),
        "confirm_token_arg": _opt("--confirm-token",
                                  confirm_token if mode == "manual" and confirm_state == "CONFIRMED"
                                  else ""),
        "date": date, "now": str(now or ""),
    }

    for stage in STAGE_ORDER:
        name = stage["name"]
        if name not in selected:
            continue
        report_rel = stage["report_rel"]
        stage_ctx = dict(ctx)
        stage_ctx["report"] = str(run_dir / report_rel).replace("\\", "/")
        # review B1：relocation.py 的真实产物名是 relocation_plan.json，
        # 且与同目录 relocation_plan.csv 共同校验 sha。
        stage_ctx["plan"] = str(run_dir / Path(report_rel).parent /
                                "relocation_plan.json").replace("\\", "/")
        stage_ctx["out_dir"] = str(run_dir / Path(report_rel).parent).replace("\\", "/")
        # 手动确认后，归位 execute 需的是 relocation 自身 plan.csv 的 sha，
        # 而不是 daily_run 的 plan_sha256；从前序 plan 阶段落盘的摘要读取。
        if (name in ("stage36_relocation_topic", "stage36_relocation_regular")
                and mode == "manual" and confirm_state == "CONFIRMED"):
            try:
                stage_ctx["confirm_token_arg"] = _opt(
                    "--confirm-token",
                    json.loads(Path(stage_ctx["plan"]).read_text(encoding="utf-8"))["sha256"])
            except (OSError, ValueError, KeyError):
                stage_ctx["confirm_token_arg"] = _RawArg("")

        if hard_error:
            stage_records.append({"name": name, "status": "BLOCKED", "exit_code": None,
                                  "counts": {}, "reason_codes": [accounts_error or token_error
                                                                 or ("PAUSE_ACTIVE" if pause_active
                                                                     else "PLAN_ERROR")]})
            continue
        if name == "stage0_0_write" and stage0_gate_pending:
            stage_records.append({"name": name, "status": "SKIPPED_PENDING_CONFIRM",
                                  "exit_code": None, "counts": {},
                                  "reason_codes": ["CONFIRM_REQUIRED"]})
            continue
        if stage["writes"] and mode == "manual" and confirm_state == "PENDING":
            stage_records.append({"name": name, "status": "SKIPPED_PENDING_CONFIRM",
                                  "exit_code": None, "counts": {},
                                  "reason_codes": ["CONFIRM_REQUIRED"]})
            continue

        template = cmds.get(name, stage["default_cmd"])
        cmd = _substitute(template, stage_ctx)
        invoked.append(name)
        try:
            proc = _run_command(cmd, strip_ima=not stage["writes"])
            exit_code = proc.returncode
            result, source = extract_stage_result(proc.stdout, stage_ctx["report"])
        except OSError as exc:
            exit_code, result, source = 2, None, f"error:{type(exc).__name__}"
        if result is not None:
            stage_results[name] = result
        reason_codes = list(result.get("reason_codes") or []) if isinstance(result, dict) else []
        counts = dict(result.get("counts") or {}) if isinstance(result, dict) else {}
        pending_items = result.get("pending") if isinstance(result, dict) else None
        if isinstance(pending_items, list):
            pending.extend(pending_items)
        # issue #43：统一经 exception_policy 分级；pending 不阻断，hard 暂停 + fail-fast。
        severity = policy.classify(result if result is not None else {},
                                   threshold=threshold)
        hard = (exit_code != 0 or result is None or _stage_hard_fail(result)
                or severity == "hard")
        status = "FAIL" if hard else "OK"
        record = {
            "name": name, "status": status, "exit_code": exit_code,
            "counts": counts, "reason_codes": reason_codes, "result_source": source,
            "exception_severity": severity,
        }
        stage_records.append(record)
        if hard:
            handled = policy.handle(
                result if result is not None else {"reason_code": "STAGE_FAILED"},
                pause_store=store, notifier=None, threshold=threshold, source=name)
            alert = dict(handled["alert"])
            alert.update({"code": "STAGE_FAILED", "stage": name,
                          "exit_code": exit_code, "reason_codes": reason_codes})
            alerts.append(alert)
            _notify(alert, notifier, notifier_cmd, run_dir)
            hard_error = True
            break
        if severity == "pending":
            handled = policy.handle(result, pause_store=store, notifier=None,
                                    threshold=threshold, source=name)
            alert = dict(handled["alert"])
            alert.update({"code": "PENDING_ITEMS", "stage": name,
                          "reason_codes": reason_codes})
            alerts.append(alert)
            _notify(alert, notifier, notifier_cmd, run_dir)

    guard = evaluate_guard(stage_results, selected)
    guard["paused"] = store.is_paused()  # 守卫阶段同样 consult PauseStore（fail-closed）
    guard_severity = policy.classify(guard, threshold=threshold)
    if not guard["ok"]:
        codes = []
        if guard["FAIL"]:
            codes.append("GUARD_FAIL")
        if guard["I2_new_shell"]:
            codes.append("I2_NEW_SHELL")
        if guard["unaccounted"]:
            codes.append("UNACCOUNTED")
        if not guard["no_gateway_bypass"]:
            codes.append("GATEWAY_BYPASS")
        if not guard.get("ima_duplicates_ok", True):
            codes.append("IMA_DUPLICATE_GROUPS")
        if not hard_error:
            handled = policy.handle(guard, pause_store=store, notifier=None,
                                    threshold=threshold, source="guard")
            alert = dict(handled["alert"])
        else:
            alert = {"severity": "hard", "notification_delivery": "file/stdout (offline)",
                     "network_confirmed": False, "pending": [], "pending_count": 0}
        alert.update({"code": "GUARD_FAIL", "stage": "guard",
                      "reason_codes": codes or ["GUARD_NOT_VERIFIED"]})
        alerts.append(alert)
        _notify(alert, notifier, notifier_cmd, run_dir)
        hard_error = True

    dashboard = aggregate_dashboard(stage_records)
    # review N1：online 是否有实网证据取决于阶段 0 枚举结果，不再恒 False。
    stage0 = stage_results.get("stage0_collect")
    network_confirmed = (not offline and isinstance(stage0, dict)
                         and stage0.get("network_confirmed") is True)
    exit_status = 2 if (unknown or accounts_error or token_error) else (1 if hard_error else 0)
    report = {
        "schema_version": SCHEMA_VERSION,
        "date": date, "run_id": f"{date}-{mode}-{plan_sha[:10]}", "mode": mode,
        "accounts_count": len(names), "accounts_source": config,
        "accounts": len(names), "found": dashboard["found"],
        "added": dashboard["added"], "failed": dashboard["failed"],
        "stages": stage_records, "pending_list": pending, "alerts": alerts,
        "guard": guard, "no_gateway_bypass": guard["no_gateway_bypass"],
        "exit_status": exit_status, "network_confirmed": network_confirmed,
        "offline": bool(offline), "dry_run": effective_dry_run,
        "confirm_state": confirm_state, "plan_sha256": plan_sha,
        "notification_delivery": "file/stdout (offline)",
        "notification_note": ("离线运行无 WorkBuddy 对话推送 API：告警写入 alerts.jsonl / "
                              "last_alert.json / stdout 与注入 notifier，由上层 automation 读取转发；"
                              "不声称已真实外发"),
        "pause_state": {"path": str(store.path), "paused": store.is_paused()},
        "exception_threshold": threshold, "guard_exception_severity": guard_severity,
    }
    _write_json(report_path, report)
    _atomic_write(run_dir / "run.md", _render_run_md(report))
    for alert in alerts:
        if alert.get("code") in ("STAGE_FAILED", "GUARD_FAIL", "PENDING_ITEMS",
                                 "PAUSE_ACTIVE", "CONFIRM_TOKEN_MISMATCH",
                                 "ACCOUNTS_CONFIG_EMPTY", "ACCOUNTS_UNMAPPED", "PLAN_ERROR"):
            continue  # 已在上面通知，避免重复
        _notify(alert, notifier, notifier_cmd, run_dir)
    return report


# ---------- RED/GREEN 故障注入自检 ----------

def self_test():
    import textwrap

    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")

    def fake_script(path, name, result, exit_code=0):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(f'''\
            import json, os, sys
            from pathlib import Path
            result = {repr(result)}
            report = os.environ.get("FAKE_REPORT", "")
            if "--report" in sys.argv:
                report = sys.argv[sys.argv.index("--report") + 1]
            if report and not report.startswith("{{"):
                Path(report).parent.mkdir(parents=True, exist_ok=True)
                Path(report).write_text(json.dumps(result), encoding="utf-8")
            marker = os.environ.get("FAKE_MARKER", "")
            if marker:
                Path(marker).parent.mkdir(parents=True, exist_ok=True)
                with Path(marker).open("a", encoding="utf-8") as fh:
                    fh.write({json.dumps(name)} + "\\n")
            print("not json")
            print('decoy {{"date" line')
            print(json.dumps(result))
            print("tail not json")
            sys.exit({exit_code})
        '''), encoding="utf-8")
        return (f'"{sys.executable}" "{str(path).replace(chr(92), "/")}" '
                f'--report {{report}}')

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cfg = root / "accounts.json"
        cfg.write_text(json.dumps({"accounts": [{"name": "甲"}, {"name": "乙"}]}),
                       encoding="utf-8")
        base_results = {
            "stage0_0_discover": {"date": "2026-12-16", "status": "OK",
                                  "counts": {}, "new_accounts": []},
            "stage0_0_write": {"date": "2026-12-16", "status": "OK",
                               "counts": {}, "imported_count": 0},
            "stage0_collect": {"date": "2026-12-16", "counts": {"scanned": 7}},
            "stage0_identity_mirror": {"date": "2026-12-16", "counts": {"rows": 1}},
            "stage0_diff": {"date": "2026-12-16", "counts": {"candidates": 2}},
            "stage35_backfill": {"date": "2026-12-16", "counts": {"added": 2, "failed": 0}},
            "stage36_relocation_topic_plan": {"date": "2026-12-16", "counts": {"rows": 1}},
            "stage36_relocation_topic": {"date": "2026-12-16", "counts": {"moved": 1}},
            "stage36_relocation_regular_plan": {"date": "2026-12-16", "counts": {"rows": 0}},
            "stage36_relocation_regular": {"date": "2026-12-16", "counts": {"moved": 1}},
            "guard_verify": {"date": "2026-12-16", "ok": True,
                             "results": [{"level": "FAIL", "code": "I2_token_url_new",
                                          "ok": True, "detail": "新增空壳 0 条"}]},
            "guard_bypass": {"date": "2026-12-16", "violations": [], "allowed": []},
            "guard_ima_duplicates": {"date": "2026-12-16", "ok": True,
                                     "duplicate_groups": 0, "extra_rows": 0,
                                     "reason_codes": []},
        }

        pause_path = root / "pause.json"
        store = _policy.PauseStore(pause_path)

        def build(cmds, marker, mode="auto", token="", reset_pause=True,
                  enable_stage0_write=False):
            os.environ["FAKE_MARKER"] = str(marker)
            if reset_pause:
                _policy.write_json(pause_path, {"paused": False})
            return run_daily(mode=mode, config=str(cfg), run_dir=root / "run",
                             stage_cmds=cmds, now="2026-12-16T00:00:00", offline=True,
                             confirm_token=token, repo_root=root,
                             pause_path=str(pause_path),
                             enable_stage0_write=enable_stage0_write)

        def all_cmds(patch=None):
            patch = patch or {}
            return {n: fake_script(root / "fakes" / f"{n}.py", n,
                                   patch.get(n, base_results[n]),
                                   patch.get(f"{n}_exit", 0)) for n in STAGE_BY_NAME}

        default_order = [s["name"] for s in STAGE_ORDER if s["name"] != "stage0_0_write"]
        marker = root / "m1"
        rep = build(all_cmds(), marker)
        order = marker.read_text(encoding="utf-8").splitlines()
        check("GREEN: 固定顺序执行 + exit 0 + guard ok + 报告字段齐全",
              rep["exit_status"] == 0 and rep["guard"]["ok"]
              and rep["no_gateway_bypass"]
              and order == default_order
              and all(k in rep for k in ("date", "accounts", "found", "added", "failed",
                                         "pending_list", "alerts", "network_confirmed")))

        marker = root / "m2"
        patch = {"stage35_backfill": dict(base_results["stage35_backfill"],
                                          reason_codes=["IMA_CALL_EXCEPTION"])}
        rep = build(all_cmds(patch), marker)
        fail_at = default_order.index("stage35_backfill") + 1
        check("RED: 阶段硬失败 fail-fast，后续阶段未执行且 exit 非 0",
              rep["exit_status"] != 0
              and marker.read_text(encoding="utf-8").splitlines()
              == default_order[:fail_at])
        check("RED: 硬异常置 pause flag + 告警离线标注",
              store.is_paused() and any(a.get("severity") == "hard"
                                        and a.get("notification_delivery")
                                        == "file/stdout (offline)" for a in rep["alerts"]))

        # P3：--enable-stage0-write 无确认票时写阶段只记 SKIPPED_PENDING_CONFIRM
        marker = root / "m_gate"
        rep = build(all_cmds(), marker, enable_stage0_write=True)
        gate_rec = next((s for s in rep["stages"] if s["name"] == "stage0_0_write"), {})
        check("RED: --enable-stage0-write 无确认票跳过写阶段",
              marker.read_text(encoding="utf-8").splitlines() == default_order
              and gate_rec.get("status") == "SKIPPED_PENDING_CONFIRM")

        marker_paused = root / "m_paused"
        paused_state = store.pause("manual test", "tester")
        rep_paused = build(all_cmds(), marker_paused, reset_pause=False)
        check("RED: 暂停期间无写入阶段执行，且须人工确认才恢复",
              rep_paused["exit_status"] != 0 and not marker_paused.exists()
              and store.is_paused()
              and store.resume("human", "wrong")["ok"] is False
              and store.resume("human", paused_state["resume_token"])["ok"] is True)

        bad_guard = dict(base_results["guard_verify"])
        bad_guard["I2_new_shell"] = 2
        marker = root / "m3"
        rep = build(all_cmds({"guard_verify": bad_guard}), marker)
        check("RED: I2>0 -> guard.ok=false 且 exit 非 0",
              rep["guard"]["I2_new_shell"] == 2 and not rep["guard"]["ok"]
              and rep["exit_status"] != 0)

        bad_bypass = dict(base_results["guard_bypass"])
        bad_bypass["violations"] = [{"path": "scripts/x.py"}]
        marker = root / "m4"
        rep = build(all_cmds({"guard_bypass": bad_bypass}), marker)
        check("RED: bypass violations -> no_gateway_bypass=false",
              not rep["no_gateway_bypass"] and rep["exit_status"] != 0)

        marker = root / "m5"
        rep = build(all_cmds(), marker, mode="manual")
        check("RED: 手动预览跳过写阶段（无 confirm-token 不写）",
              marker.read_text(encoding="utf-8").splitlines()
              == [s["name"] for s in STAGE_ORDER if not s["writes"]]
              and rep["confirm_state"] == "PENDING")

        marker = root / "m6"
        rep = build(all_cmds(), marker, mode="manual", token="deadbeef")
        check("RED: confirm-token 不符 fail-closed，无阶段执行",
              rep["confirm_state"] == "MISMATCH" and rep["exit_status"] != 0
              and not marker.exists())

        cfg.write_text(json.dumps({"accounts": []}), encoding="utf-8")
        marker = root / "m7"
        rep = build(all_cmds(), marker)
        check("RED: 空账号名单 fail-closed", rep["exit_status"] != 0 and not marker.exists())
        cfg.write_text(json.dumps({"accounts": [{"name": "甲"}, {"name": "乙"}]}),
                       encoding="utf-8")

        check("守卫判据：verify FAIL/I2/unaccounted/重复组 全 0 才 ok",
              evaluate_guard({"guard_verify": {"ok": True, "results": []},
                              "guard_bypass": {"violations": []},
                              "guard_ima_duplicates": {"ok": True, "duplicate_groups": 0}},
                             [s["name"] for s in STAGE_ORDER])["ok"] is True)
        check("RED: 重复组>0 -> 守卫 ok=false",
              evaluate_guard({"guard_verify": {"ok": True, "results": []},
                              "guard_bypass": {"violations": []},
                              "guard_ima_duplicates": {"ok": False, "duplicate_groups": 3}},
                             [s["name"] for s in STAGE_ORDER])["ima_duplicates_ok"] is False)
        check("JSON 解析：不抓末行，取含 {\"date\" 的可解析行",
              extract_stage_result('noise\n{"date" decoy\n{"date": "2026-12-16"}\ntail',
                                   None)[0]["date"] == "2026-12-16")

    failed = [n for n, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAIL: {len(failed)}/{len(checks)}", file=sys.stderr)
        for name in failed:
            print(f"  FAILED: {name}", file=sys.stderr)
        return 1
    print(f"SELFTEST PASS ({len(checks)} checks)")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true", help="RED/GREEN 故障注入自检")
    parser.add_argument("--enable-stage0-write", action="store_true", default=False,
                        help="显式启用阶段 0.0 写阶段（须配合 --confirm-token plan_sha256；"
                             "默认关闭，仅只读发现）")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("run", help="执行一次每日运行")
    p.add_argument("--mode", choices=["auto", "manual"], required=True)
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    p.add_argument("--run-dir", required=True)
    p.add_argument("--stages", default=None, help="逗号分隔阶段名（保持固定相对顺序）")
    p.add_argument("--stage-cmd", action="append", default=[], metavar="NAME=CMD")
    p.add_argument("--notifier", default=None, help="外部通知命令（alert JSON 走 stdin）")
    p.add_argument("--now", default=None, help="注入时钟 ISO 时间（可复现）")
    p.add_argument("--state", default=None)
    p.add_argument("--reorg", default=None)
    p.add_argument("--offline", action="store_true")
    p.add_argument("--report", default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--confirm-token", default="")
    p.add_argument("--weread-fixture", default=None, help="阶段 0 离线页面响应夹具")
    p.add_argument("--ima-snapshot", default=None, help="冻结的 ima-snapshot/v1 JSONL（计划/mirror/diff 共用）")
    p.add_argument("--og-resolutions", default=None, help="冻结的 og:url 解析 JSONL")
    p.add_argument("--api-cjs", default=None, help="写阶段 IMA 适配器（离线假 cjs / 在线真实 cjs）")
    p.add_argument("--gateway-factory", default=None, help="归位写阶段假网关工厂 <file.py>:<attr>")
    p.add_argument("--kb-id", default=None, help="补缺写入目标知识库 id")
    p.add_argument("--monitor-state", default=None, help="monitor state.json（归位计划入库时间）")
    p.add_argument("--inventory-keys", default=None,
                   help="IMA inventory 判重键 jsonl（guard_ima_duplicates 用）")
    p.add_argument("--dup-max-groups", type=int, default=0,
                   help="guard_ima_duplicates 允许的重复组上限（默认 0）")
    p.add_argument("--exclude-list", default=None,
                   help="有意清理排除清单 CSV（默认 config/intentional_exclusions.csv）")
    p.add_argument("--exclude-config", default=None,
                   help="阶段 0.0 新号排除名单 JSON（默认 config/weread_new_account_exclude.json）")
    p.add_argument("--shelf-json", default=None, help="阶段 0.0 书架 books 只读 JSON")
    p.add_argument("--shelf-online", action="store_true",
                   help="阶段 0.0 在线只读 /web/shelf/sync（须配合 --cookie-file）")
    p.add_argument("--cookie-file", default=None,
                   help="阶段 0.0 在线书架凭据文件（仅路径，不回显明文）")
    p.add_argument("--ledger-dir", default=None,
                   help="运行态统一台账目录（默认 <run-dir>/ledger）")
    p.add_argument("--feeds-json", default=None, help="阶段 0.0 既有 feeds 清单")
    p.add_argument("--articles-jsonl", default=None, help="阶段 0.0 aid 权威清单")
    p.add_argument("--weread-db", default=None, help="阶段 0.0 we-mp-rss db.db（只读）")
    p.add_argument("--session-path", default=None, help="阶段 0.0 -2012 双源写回 weread_session.yaml")
    p.add_argument("--lic-path", default=None, help="阶段 0.0 -2012 双源写回 wx.lic")
    p.add_argument("--stage0-max-accounts", type=int, default=None)
    p.add_argument("--stage0-max-slices", type=int, default=None)
    p.add_argument("--stage0-apply-config", action="store_true")
    p.add_argument("--stage0-network-confirmed", action="store_true",
                   help="仅真实在线验收由人工显式传入；离线恒 false")
    p.add_argument("--enable-stage0-write", action="store_true",
                   default=argparse.SUPPRESS,
                   help="显式启用阶段 0.0 写阶段（须配合 --confirm-token plan_sha256；"
                        "默认关闭，仅只读发现）")
    p.add_argument("--pause-path", default=None, help="issue #43 pause flag 路径（注入）")
    p.add_argument("--python", default=None,
                   help="阶段命令解释器路径（在线枚举需 requests/pyyaml 时注入 we-mp-rss venv）")
    p.add_argument("--daily-budget", type=int, default=None,
                   help="当日 IMA 调用硬上限（注入写阶段 --budget）")
    p.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD,
                   help="pending 升级为硬异常的条数阈值")
    p.add_argument("--self-test", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.self_test:
        return self_test()
    if getattr(args, "command", None) != "run":
        build_parser().print_help()
        return 2
    stage_cmds = {}
    for item in args.stage_cmd:
        if "=" not in item:
            print(f"STAGE_CMD_INVALID: {item}", file=sys.stderr)
            return 2
        name, cmd = item.split("=", 1)
        stage_cmds[name.strip()] = cmd
    stages = [s.strip() for s in args.stages.split(",") if s.strip()] if args.stages else None
    report = run_daily(mode=args.mode, config=args.config, run_dir=args.run_dir,
                       stages=stages, stage_cmds=stage_cmds, notifier_cmd=args.notifier,
                       now=args.now, state=args.state, reorg=args.reorg,
                       offline=args.offline, report=args.report, dry_run=args.dry_run,
                       confirm_token=args.confirm_token, pause_path=args.pause_path,
                       threshold=args.threshold, weread_fixture=args.weread_fixture,
                       ima_snapshot=args.ima_snapshot, og_resolutions=args.og_resolutions,
                       api_cjs=args.api_cjs, gateway_factory=args.gateway_factory,
                       kb_id=args.kb_id, monitor_state=args.monitor_state,
                       inventory_keys=args.inventory_keys, dup_max_groups=args.dup_max_groups,
                       exclude_list=args.exclude_list, exclude_config=args.exclude_config,
                       shelf_json=args.shelf_json, shelf_online=args.shelf_online,
                       cookie_file=args.cookie_file, ledger_dir=args.ledger_dir,
                       feeds_json=args.feeds_json,
                       articles_jsonl=args.articles_jsonl, weread_db=args.weread_db,
                       session_path=args.session_path, lic_path=args.lic_path,
                       stage0_max_accounts=args.stage0_max_accounts,
                       stage0_max_slices=args.stage0_max_slices,
                       stage0_apply_config=args.stage0_apply_config,
                       stage0_network_confirmed=args.stage0_network_confirmed,
                       enable_stage0_write=args.enable_stage0_write,
                       python_exe=args.python, daily_budget=args.daily_budget)
    return report["exit_status"]


if __name__ == "__main__":
    sys.exit(main())
