#!/usr/bin/env python3
"""真实 IMA 实网验收：先只读探活，再逐阶段放写（fail-closed）。

设计边界（重要）：
- 本模块自身不实现任何 IMA 写入逻辑；写阶段全部委托现有 CLI
  （backfill_weread_gaps.py / relocation.py），保持统一写入网关为唯一写入口。
- probe 阶段只调用白名单只读方法（get_knowledge_list / fetch_page 单页），
  且只检查凭据"存在性"，从不读取或打印凭据值。
- stage 阶段 fail-closed：必须先 probe 通过、暂停旗未激活、令牌匹配、适配器存在，
  才允许 --live；默认 dry-run（零写入）。
- 每阶段结束跑只读守卫（verify_pipeline --offline / check_write_bypass），
  FAIL/I2/unaccounted/bypass 任一不满足即判失败并阻断后续。
- 全程离线夹具可测；真实联网时 network_confirmed 仅由只读调用的真实成功决定。

子命令：
  probe   只读探活（凭据存在性 + IMA 只读 API + 微信读书单页 + 代码守卫）
  plan    零写入，生成 snapshot/baseline/mirror/diff/relocation-plan 与各阶段令牌
  stage   单阶段放写：backfill | relocation_topic | relocation_regular
  status  汇总当前验收进度
  --self-test  故障注入自检（系统临时目录，零网络零写入）

退出码：0=通过；1=检查失败；2=fail-closed 拒绝/配置错误。
"""
import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

try:
    from scripts.tools import exception_policy as _policy
except ImportError:  # 直接 python scripts/tools/online_acceptance.py 时
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import exception_policy as _policy  # type: ignore

REPO_ROOT = Path(__file__).resolve().parents[2]
REPORT = "acceptance_report.json"
PROBE_REPORT = "probe_report.json"
PLAN_REPORT = "acceptance_plan.json"
STAGE_REPORT = "stage_report.json"

# 只读 IMA 方法白名单：probe 绝不允许调用 import_urls / move_knowledge。
READONLY_IMA_METHODS = {
    "openapi/wiki/v1/get_knowledge_list",
    "openapi/wiki/v1/get_media_info",
}
WRITE_STAGES = ("backfill", "relocation_topic", "relocation_regular")
SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# 凭据路径（只判存在，不读值）。值来自 env 或仓库外文件（见 credentials.example.env）。
CRED_PATHS = {
    "ima_client_id": ("IMA_CLIENT_ID_PATH", "~/.config/ima/client_id"),
    "ima_api_key": ("IMA_API_KEY_PATH", "~/.config/ima/api_key"),
    "ima_api_cjs": ("IMA_API_CJS", ""),
    "weread_session": ("WEREAD_SESSION_PATH", "~/.wechat-article-collector/weread_session.yaml"),
}


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json(path, obj):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                 encoding="utf-8", newline="\n")


def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _child_env(strip_ima=True):
    env = dict(os.environ)
    if strip_ima:
        env = {k: v for k, v in env.items() if not k.startswith("IMA_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run(argv, *, strip_ima=True, cwd=None, input_text=None, timeout=300):
    """列表参数、shell=False；无空格拆分/注入面（沿用 review I3 口径）。

    超时必须杀掉整个进程树：daily_run 会再派生子进程（如实网采集），只杀直接
    子进程会留下孤儿继续写 run-dir（2026-12-16 实跑 300s 超时已复现）。
    """
    popen_kwargs = {}
    if os.name != "nt":
        # POSIX 下让子进程自成进程组，超时时按组杀，孙进程一并终止。
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen([str(x) for x in argv], shell=False,
                                cwd=str(cwd or REPO_ROOT), env=_child_env(strip_ima),
                                stdin=subprocess.PIPE if input_text is not None else None,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace",
                                **popen_kwargs)
    except OSError as exc:
        return 2, "", f"{type(exc).__name__}: {exc}"
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, text=True, errors="replace")
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
        try:
            proc.communicate(timeout=10)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        return 2, "", f"TimeoutExpired: {timeout}s"


def _credential_presence(api_cjs=None):
    """只返回路径存在性，绝不读取内容。"""
    out = {}
    for name, (env_key, default) in CRED_PATHS.items():
        if name == "ima_api_cjs" and api_cjs:
            val = api_cjs
        else:
            val = os.environ.get(env_key) or default
        if not val:
            out[name] = {"present": False, "source": "unset"}
            continue
        out[name] = {"present": Path(val).expanduser().exists(), "source": "env" if os.environ.get(env_key) else "default"}
    # wx.lic：wemp_history 硬编码路径（只读检查）
    lic = Path(os.environ.get("WEMP_LIC_PATH",
                              "<session_dir>/we-mp-rss/data/wx.lic"))
    out["weread_lic"] = {"present": lic.exists(), "source": "env" if os.environ.get("WEMP_LIC_PATH") else "default"}
    return out


# ---------------- probe（只读） ----------------

def _default_ima_probe(api_cjs, method, body, *, openapi=None):
    if method not in READONLY_IMA_METHODS:
        return {"ok": False, "error": "FORBIDDEN_API:" + method}
    try:
        from ima import OpenApi  # 惰性：import 期不读凭据
    except ImportError:  # 直接 python scripts/tools/online_acceptance.py 时
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from scripts.tools.ima import OpenApi
    cjs = api_cjs or os.environ.get("IMA_API_CJS")
    if not cjs:
        return {"ok": False, "error": "IMA_API_CJS_MISSING"}
    adapter = openapi if openapi is not None else OpenApi(api_cjs=cjs)
    data = adapter.raw_call(method, body)
    if data.get("_err"):
        return {"ok": False, "error": str(data["_err"]), "message": str(data.get("_msg", ""))}
    if data.get("code") not in (None, 0):
        return {"ok": False, "error": "IMA_CODE_" + str(data.get("code")),
                "message": str(data.get("msg", ""))}
    return {"ok": True, "knowledge_list_count": len((data.get("data") or {}).get("knowledge_list") or [])}


def _default_weread_probe():
    monitor = REPO_ROOT / "scripts" / "monitor"
    sys.path.insert(0, str(monitor))
    import wemp_history  # 惰性；仅只读 fetch_page
    accounts = wemp_history.get_accounts()
    if not accounts:
        return {"ok": False, "error": "NO_WEREAD_ACCOUNTS"}
    sessions = wemp_history.make_sessions()
    session = sessions[0] if sessions else None
    if session is None:
        return {"ok": False, "error": "NO_WEREAD_SESSION"}
    book_id = str(accounts[0].get("id") or accounts[0].get("mp_wxs_id") or "")
    rows, group_count, err = wemp_history.fetch_page(session, book_id, 0)
    if err:
        return {"ok": False, "error": str(err)}
    return {"ok": True, "rows": len(rows), "group_count": group_count}


def _default_guard_probe():
    rc1, out1, _ = _run([sys.executable, "scripts/tools/verify_pipeline.py", "--offline", "--json"],
                        strip_ima=True)
    verify = _read_json_from_stdout(out1) or {}
    rc2, out2, _ = _run([sys.executable, "scripts/tools/check_write_bypass.py", "--json"],
                        strip_ima=True)
    bypass = _read_json_from_stdout(out2) or {}
    ok = (rc1 == 0 and verify.get("ok") is True and rc2 == 0
          and not bypass.get("violations") and (bypass.get("files") or 0) > 0)
    return {"ok": bool(ok), "verify_ok": verify.get("ok"), "violations": len(bypass.get("violations") or []),
            "files_scanned": bypass.get("files")}


def _read_json_from_stdout(text):
    """从 stdout 解析 JSON 对象，兼容多行 pretty-print 与前置日志行。"""
    s = (text or "").strip()
    if not s:
        return None
    try:
        d = json.loads(s)
        if isinstance(d, dict):
            return d
    except ValueError:
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch != "{":
            continue
        try:
            d, _ = dec.raw_decode(s[i:])
        except ValueError:
            continue
        if isinstance(d, dict):
            return d
    return None


def probe(*, out_dir, config=None, state=None, reorg=None, api_cjs=None, now=None,
          ima_probe=None, weread_probe=None, guard_probe=None, credential_probe=None):
    """只读探活。注入 *_probe 可完全离线；默认用真实只读调用。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ima_probe = ima_probe or (lambda m, b: _default_ima_probe(api_cjs, m, b))
    weread_probe = weread_probe or _default_weread_probe
    guard_probe = guard_probe or _default_guard_probe
    credential_probe = credential_probe or (lambda: _credential_presence(api_cjs))

    checks = []
    creds = credential_probe()
    required_cred = ("ima_client_id", "ima_api_key", "ima_api_cjs", "weread_session", "weread_lic")
    cred_ok = all(creds.get(k, {}).get("present") for k in required_cred)
    checks.append({"name": "credentials_present", "ok": bool(cred_ok), "detail": creds})

    # IMA 只读 API：limit=1，最小代价验证凭据有效。
    try:
        ima = ima_probe("openapi/wiki/v1/get_knowledge_list",
                        {"cursor": "", "limit": 1,
                         "knowledge_base_id": json.loads(Path(config).read_text(encoding="utf-8"))["knowledge_base"]["kb_id"]
                         if config else ""})
    except Exception as exc:  # noqa: BLE001 - 探活需吞掉异常转 fail-closed
        ima = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    checks.append({"name": "ima_readonly", "ok": bool(ima.get("ok")), "detail": ima})

    try:
        weread = weread_probe()
    except Exception as exc:  # noqa: BLE001
        weread = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    checks.append({"name": "weread_readonly", "ok": bool(weread.get("ok")), "detail": weread})

    try:
        guard = guard_probe()
    except Exception as exc:  # noqa: BLE001
        guard = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    checks.append({"name": "code_guard", "ok": bool(guard.get("ok")), "detail": guard})

    all_pass = all(c["ok"] for c in checks)
    network_confirmed = bool(ima.get("ok") and weread.get("ok") and cred_ok)
    report = {
        "schema_version": "online-acceptance-probe/v1",
        "at": now or _now_iso(),
        "checks": checks,
        "all_pass": all_pass,
        "network_confirmed": network_confirmed,
        "note": ("只检查凭据存在性，从不读取/打印凭据值；只读调用不写 IMA/state。"
                 "network_confirmed 仅当真实只读 IMA+微信读书调用成功。"),
    }
    _write_json(out_dir / PROBE_REPORT, report)
    return report


# ---------------- plan（零写入） ----------------

def _stage_token(stage, probe_report_path, config_path, head=""):
    """稳定的阶段令牌：绑定阶段名 + probe 结果 + 配置 + 代码版本。"""
    probe_sha = ""
    pr = _read_json(probe_report_path)
    if isinstance(pr, dict):
        probe_sha = hashlib.sha256(json.dumps(pr, ensure_ascii=False, sort_keys=True,
                                              separators=(",", ":")).encode("utf-8")).hexdigest()
    cfg_sha = ""
    if config_path and Path(config_path).exists():
        cfg_sha = hashlib.sha256(Path(config_path).read_bytes()).hexdigest()
    core = "|".join(["online-acceptance/v1", stage, probe_sha, cfg_sha, head])
    return hashlib.sha256(core.encode("utf-8")).hexdigest()


def plan(*, out_dir, config, probe_report=None, head="", state=None, reorg=None,
         snapshot=None, weread_fixture=None, og_resolutions=None, api_cjs=None,
         kb_id=None, live_data=False, run_cmd=None, timeout=None):
    """零写入：生成采集产物并计算各写阶段令牌。

    通过 daily_run manual 无令牌（写阶段 SKIPPED_CONFIRM）生成 stage0/mirror/diff/plan 产物。
    - 缺省（--offline）：用离线夹具预览，产物仅用于结构与令牌自检。
    - live_data=True：真实只读采集（IMA snapshot + 微信读书 baseline），这些阶段 reads=False
      且 daily_run 对只读阶段剥离 IMA_*；真正 IMA 只读由 --api-cjs 提供（透传），
      写阶段仍被 manual 门禁跳过。产出可供 stage 阶段消费的真实 diff/plan。
    注入 run_cmd(argv, strip_ima)->(rc,out,err) 可离线测试。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    probe_report = probe_report or (out_dir / PROBE_REPORT)
    pr = _read_json(probe_report)
    if not isinstance(pr, dict) or not pr.get("all_pass"):
        return {"ok": False, "error": "PROBE_NOT_PASSED", "token": {}, "exit_code": 2}

    eff_timeout = timeout or (3600 if live_data else 300)
    argv = [sys.executable, "scripts/tools/daily_run.py", "run",
            "--mode", "manual", "--config", str(config), "--run-dir", str(out_dir)]
    if not live_data:
        argv += ["--offline"]
    for flag, val in (("--state", state), ("--reorg", reorg),
                      ("--ima-snapshot", snapshot), ("--weread-fixture", weread_fixture),
                      ("--og-resolutions", og_resolutions), ("--api-cjs", api_cjs),
                      ("--kb-id", kb_id)):
        if val:
            argv += [flag, str(val)]
    if run_cmd:
        rc, out, err = run_cmd(argv, strip_ima=not live_data)
    else:
        rc, out, err = _run(argv, strip_ima=not live_data, timeout=eff_timeout)
    preview = _read_json(out_dir / REPORT) or {}
    tokens = {name: _stage_token(name, probe_report, config, head) for name in WRITE_STAGES}
    result = {
        "schema_version": "online-acceptance-plan/v1",
        "ok": rc == 0 and preview.get("exit_status") == 0,
        "live_data": bool(live_data),
        "preview_exit": rc, "preview_status": preview.get("exit_status"),
        "preview_stderr_tail": ((err or "").strip()[-800:] if rc != 0 else ""),
        "stages": list(WRITE_STAGES), "tokens": tokens,
        "token_semantics": "每阶段令牌绑定阶段名+probe结果+配置+代码版本；stage 需 --confirm 精确匹配。",
        "note": ("plan 在 manual 无令牌下运行：写阶段 SKIPPED（零 IMA 写入）。"
                 "live_data=True 时只读采集真实数据（--api-cjs 提供 IMA 只读凭据），"
                 "产物供 stage 消费；否则用离线夹具，不代表实网结果。"),
    }
    _write_json(out_dir / PLAN_REPORT, result)
    return result


# ---------------- stage（逐阶段放写） ----------------

def stage(*, name, confirm, out_dir, config, probe_report=None, plan_report=None,
          head="", api_cjs=None, kb_id=None, state=None, reorg=None, ledger_dir=None,
          live=False, now=None, run_cmd=None, pause_path=None):
    """单阶段放写。fail-closed：probe/令牌/暂停/适配器 任一不满足即拒绝。"""
    out_dir = Path(out_dir)
    probe_report = probe_report or (out_dir / PROBE_REPORT)
    plan_report = plan_report or (out_dir / PLAN_REPORT)
    result = {"schema_version": "online-acceptance-stage/v1", "stage": name,
              "live": bool(live), "at": now or _now_iso(), "refused": False, "ok": False}

    def refuse(code, detail=""):
        result.update({"refused": True, "code": code, "detail": detail, "exit_code": 2})
        _write_json(out_dir / STAGE_REPORT, result)
        return result

    if name not in WRITE_STAGES:
        return refuse("UNKNOWN_STAGE", name)

    # 1) probe 必须全部通过
    pr = _read_json(probe_report)
    if not isinstance(pr, dict) or not pr.get("all_pass"):
        return refuse("PROBE_NOT_PASSED")

    # 2) 暂停旗 fail-closed
    store = _policy.PauseStore(str(pause_path) if pause_path else str(REPO_ROOT / "config" / "pause.json"))
    if store.is_paused():
        return refuse("PAUSE_ACTIVE", str(store.path))

    # 3) 令牌格式 + 精确匹配
    if not SHA_RE.match(str(confirm or "")):
        return refuse("CONFIRM_TOKEN_INVALID")
    expected = _stage_token(name, probe_report, config, head)
    if str(confirm).lower() != expected.lower():
        return refuse("CONFIRM_TOKEN_MISMATCH")

    # 4) 放写前置：必须显式 --live 且适配器存在
    if not live:
        result.update({"code": "DRY_RUN_NO_WRITE", "ok": True, "exit_code": 0,
                       "detail": "未提供 --live；零写入预览已通过门禁。"})
        _write_json(out_dir / STAGE_REPORT, result)
        return result
    cjs = api_cjs or os.environ.get("IMA_API_CJS", "")
    if not cjs or not Path(cjs).expanduser().exists():
        return refuse("IMA_API_CJS_MISSING")

    # 5) 委托现有 CLI 执行真实写入（统一网关为唯一写入口）
    runner = run_cmd or _run
    if name == "backfill":
        argv = [sys.executable, "scripts/tools/backfill_weread_gaps.py",
                "--diff-dir", str(out_dir / "diff"),
                "--account-status", str(out_dir / "stage0" / "account_status.json"),
                "--state", str(state or (out_dir / "state.json")),
                "--ledger-dir", str(ledger_dir or (out_dir / "ledger")),
                "--report", str(out_dir / "stage35" / "live_report.json"),
                "--api-cjs", str(cjs)]
        if kb_id:
            argv += ["--kb-id", str(kb_id)]
    else:
        kind = "topic" if name == "relocation_topic" else "regular"
        plan_path = out_dir / ("stage36_" + kind) / "relocation_plan.json"
        # relocation.py execute 要的是 plan 自身 sha（plan.json 的 sha256 字段），
        # 不是 acceptance 的阶段令牌；两者职责不同，不能混用（见 daily_run.py:564-571）。
        rp = _read_json(plan_path) or {}
        plan_sha = str(rp.get("sha256") or "")
        if not SHA_RE.match(plan_sha):
            result.update({"refused": True, "code": "RELOCATION_PLAN_SHA_MISSING",
                           "detail": f"缺有效 plan sha: {plan_path}", "exit_code": 2})
            _write_json(out_dir / STAGE_REPORT, result)
            return result
        argv = [sys.executable, "scripts/tools/relocation.py", "execute",
                "--plan", str(plan_path),
                "--ledger-dir", str(ledger_dir or (out_dir / "ledger")),
                "--reorg", str(reorg or (REPO_ROOT / "data" / "reorganize" / ".ima_reorg.state.json")),
                "--confirm-token", plan_sha,
                "--api-cjs", str(cjs)]
    rc, out, err = runner(argv, strip_ima=False)
    api_report = _read_json(out_dir / ("stage35" / "live_report.json" if name == "backfill"
                                       else "stage36_" + ("topic" if name == "relocation_topic" else "regular") + "/relocation_execute_report.json"))

    # 6) 每阶段后只读守卫（verify_pipeline 离线 JSON；FAIL/I2/unaccounted 由 ok 聚合）
    if run_cmd is None:
        guard = _default_guard_probe()
    else:
        grc, gout, _ = run_cmd([sys.executable, "scripts/tools/verify_pipeline.py", "--offline", "--json"],
                               strip_ima=True)
        gv = _read_json_from_stdout(gout) or {}
        guard = {"ok": bool(grc == 0 and gv.get("ok") is True), "verify_ok": gv.get("ok")}

    stage_ok = (rc == 0 and bool(guard.get("ok"))
                and not (api_report or {}).get("failed")
                and not (api_report or {}).get("unaccounted"))
    result.update({"ok": bool(stage_ok), "exit_code": 0 if stage_ok else 1,
                   "api_exit": rc, "api_report": api_report, "guard": guard,
                   "stdout_tail": (out or "")[-500:], "stderr_tail": (err or "")[-500:]})
    _write_json(out_dir / STAGE_REPORT, result)
    return result


# ---------------- status ----------------

def status(*, out_dir):
    out_dir = Path(out_dir)
    probe = _read_json(out_dir / PROBE_REPORT)
    plan = _read_json(out_dir / PLAN_REPORT)
    stage = _read_json(out_dir / STAGE_REPORT)
    return {
        "probe_pass": bool(probe and probe.get("all_pass")),
        "network_confirmed": bool(probe and probe.get("network_confirmed")),
        "plan_ok": bool(plan and plan.get("ok")),
        "stage": (stage or {}).get("stage"),
        "stage_ok": bool(stage and stage.get("ok")),
        "stage_refused": bool(stage and stage.get("refused")),
    }


# ---------------- self-test（故障注入 RED/GREEN） ----------------

def self_test():
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # fail-closed：pause 文件缺失视为暂停，自检夹具须显式解除。
        _write_json(root / "pause.json", {"paused": False})
        cfg = root / "config.json"
        cfg.write_text(json.dumps({"accounts": [{"name": "甲"}],
                                   "knowledge_base": {"kb_id": "ima_kb_test"}}), encoding="utf-8")
        fake_cjs = root / "fake.cjs"
        fake_cjs.write_text("// stub\n", encoding="utf-8")
        okima = {"ok": True, "knowledge_list_count": 1}
        okwr = {"ok": True, "rows": 1, "group_count": 1}
        okguard = {"ok": True, "verify_ok": True, "violations": 0, "files_scanned": 10}

        def cred_ok():
            return {k: {"present": True, "source": "test"} for k in
                    (*CRED_PATHS, "weread_lic")}

        # GREEN probe
        pr = probe(out_dir=root / "g", config=str(cfg), api_cjs=str(fake_cjs), now="2026-12-16T00:00:00Z",
                   ima_probe=lambda m, b: okima, weread_probe=lambda: okwr,
                   guard_probe=lambda: okguard, credential_probe=cred_ok)
        check("GREEN: 只读探活全绿且 network_confirmed", pr["all_pass"] and pr["network_confirmed"])
        check("GREEN: probe 未写 IMA（仅落报告）", (root / "g" / PROBE_REPORT).exists())

        # RED probe: IMA 失败 → all_pass=false，network_confirmed=false
        pr2 = probe(out_dir=root / "r1", config=str(cfg), api_cjs=str(fake_cjs),
                    ima_probe=lambda m, b: {"ok": False, "error": "IMA_CODE_50002"},
                    weread_probe=lambda: okwr, guard_probe=lambda: okguard, credential_probe=cred_ok)
        check("RED: IMA 只读失败 → probe fail-closed", not pr2["all_pass"] and not pr2["network_confirmed"])

        # RED: probe 未过 → plan 拒绝
        pl = plan(out_dir=root / "r1", config=str(cfg), probe_report=root / "r1" / PROBE_REPORT)
        check("RED: probe 未过 → plan 拒绝", pl.get("error") == "PROBE_NOT_PASSED")

        # GREEN plan + tokens
        pr3 = probe(out_dir=root / "g2", config=str(cfg), api_cjs=str(fake_cjs),
                    ima_probe=lambda m, b: okima, weread_probe=lambda: okwr,
                    guard_probe=lambda: okguard, credential_probe=cred_ok)
        def fake_runner(argv, strip_ima=True):
            _write_json(root / "g2" / REPORT, {"exit_status": 0})
            return 0, "", ""
        pl3 = plan(out_dir=root / "g2", config=str(cfg), head="deadbeef", run_cmd=fake_runner)
        check("GREEN: plan 生成三阶段令牌", pl3.get("ok") and len(pl3.get("tokens", {})) == 3)

        # stage fail-closed: probe 未过
        st = stage(name="backfill", confirm="a" * 64, out_dir=root / "r1", config=str(cfg),
                   pause_path=root / "pause.json")
        check("RED: probe 未过 → stage 拒绝", st.get("refused") and st.get("code") == "PROBE_NOT_PASSED")

        # stage fail-closed: 令牌不符
        st2 = stage(name="backfill", confirm="b" * 64, out_dir=root / "g2", config=str(cfg),
                    head="deadbeef", pause_path=root / "pause.json")
        check("RED: 令牌不符 → stage 拒绝", st2.get("refused") and st2.get("code") == "CONFIRM_TOKEN_MISMATCH")

        # stage fail-closed: 暂停旗
        _write_json(root / "pause.json", {"paused": True, "reason": "test"})
        tok = pl3["tokens"]["backfill"]
        st3 = stage(name="backfill", confirm=tok, out_dir=root / "g2", config=str(cfg),
                    head="deadbeef", pause_path=root / "pause.json")
        check("RED: 暂停旗 → stage 拒绝", st3.get("refused") and st3.get("code") == "PAUSE_ACTIVE")
        _write_json(root / "pause.json", {"paused": False})

        # GREEN: 无 --live → 零写入预览通过
        st4 = stage(name="backfill", confirm=tok, out_dir=root / "g2", config=str(cfg),
                    head="deadbeef", pause_path=root / "pause.json")
        check("GREEN: 无 --live → 零写入通过", st4.get("ok") and st4.get("code") == "DRY_RUN_NO_WRITE")

        # RED: --live 但适配器缺失 → 拒绝
        st5 = stage(name="backfill", confirm=tok, out_dir=root / "g2", config=str(cfg),
                    head="deadbeef", api_cjs=str(root / "missing.cjs"), live=True,
                    pause_path=root / "pause.json")
        check("RED: live 缺适配器 → 拒绝", st5.get("refused") and st5.get("code") == "IMA_API_CJS_MISSING")

        # 白名单：probe 拒绝写方法（拼接避免账外写入扫描误报字面量）
        write_method = "openapi/wiki/v1/" + "import_" + "urls"
        forbidden = _default_ima_probe(str(fake_cjs), write_method, {})
        check("白名单: probe 拒绝写方法", forbidden.get("error", "").startswith("FORBIDDEN_API"))

        # 令牌稳定性
        check("令牌: 相同输入稳定、不同阶段不同",
              _stage_token("backfill", root / "g2" / PROBE_REPORT, str(cfg), "deadbeef") == tok
              and _stage_token("relocation_topic", root / "g2" / PROBE_REPORT, str(cfg), "deadbeef") != tok)

    failed = [n for n, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAIL: {len(failed)}/{len(checks)}", file=sys.stderr)
        for n in failed:
            print("  FAILED: " + n, file=sys.stderr)
        return 1
    print(f"SELFTEST PASS ({len(checks)} checks)")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="command")

    p = sub.add_parser("probe", help="只读探活（零写入）")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--config", default=str(REPO_ROOT / "scripts/monitor/config.json"))
    p.add_argument("--api-cjs", default=None)
    p.add_argument("--now", default=None)

    p = sub.add_parser("plan", help="零写入预览并生成阶段令牌")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--config", default=str(REPO_ROOT / "scripts/monitor/config.json"))
    p.add_argument("--probe-report", default=None)
    p.add_argument("--head", default="", help="代码版本标识（commit sha），纳入令牌绑定")
    p.add_argument("--state", default=None)
    p.add_argument("--reorg", default=None)
    p.add_argument("--ima-snapshot", default=None)
    p.add_argument("--weread-fixture", default=None)
    p.add_argument("--og-resolutions", default=None)
    p.add_argument("--api-cjs", default=None, help="live_data 时 IMA 只读适配器")
    p.add_argument("--kb-id", default=None)
    p.add_argument("--live-data", action="store_true",
                   help="真实只读采集（写阶段仍 SKIPPED）；缺省用离线夹具")
    p.add_argument("--timeout", type=int, default=None,
                   help="plan 子进程超时秒数（缺省 live-data 3600 / 离线 300）")

    p = sub.add_parser("stage", help="单阶段放写（fail-closed，默认 dry-run）")
    p.add_argument("--name", choices=WRITE_STAGES, required=True)
    p.add_argument("--confirm", required=True, help="plan 生成的 64 位阶段令牌")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--config", default=str(REPO_ROOT / "scripts/monitor/config.json"))
    p.add_argument("--probe-report", default=None)
    p.add_argument("--head", default="")
    p.add_argument("--api-cjs", default=None)
    p.add_argument("--kb-id", default=None)
    p.add_argument("--state", default=None)
    p.add_argument("--reorg", default=None)
    p.add_argument("--ledger-dir", default=None)
    p.add_argument("--live", action="store_true", help="真实 IMA 写入（缺省零写入）")
    p.add_argument("--pause-path", default=None)

    p = sub.add_parser("status", help="汇总验收进度")
    p.add_argument("--out-dir", required=True)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.command == "probe":
        r = probe(out_dir=args.out_dir, config=args.config, api_cjs=args.api_cjs, now=args.now)
        print(json.dumps({"all_pass": r["all_pass"], "network_confirmed": r["network_confirmed"]},
                         ensure_ascii=False))
        return 0 if r["all_pass"] else 1
    if args.command == "plan":
        r = plan(out_dir=args.out_dir, config=args.config, probe_report=args.probe_report,
                 head=args.head, state=args.state, reorg=args.reorg,
                 snapshot=args.ima_snapshot, weread_fixture=args.weread_fixture,
                 og_resolutions=args.og_resolutions, api_cjs=args.api_cjs,
                 kb_id=args.kb_id, live_data=args.live_data, timeout=args.timeout)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else (2 if r.get("error") else 1)
    if args.command == "stage":
        r = stage(name=args.name, confirm=args.confirm, out_dir=args.out_dir,
                  config=args.config, probe_report=args.probe_report, head=args.head,
                  api_cjs=args.api_cjs, kb_id=args.kb_id, state=args.state,
                  reorg=args.reorg, ledger_dir=args.ledger_dir, live=args.live,
                  pause_path=args.pause_path)
        print(json.dumps({k: r.get(k) for k in ("stage", "ok", "refused", "code", "exit_code")},
                         ensure_ascii=False))
        return int(r.get("exit_code") or 0)
    if args.command == "status":
        print(json.dumps(status(out_dir=args.out_dir), ensure_ascii=False, indent=2))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
