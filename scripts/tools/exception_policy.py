#!/usr/bin/env python3
"""spec #34 / issue #43 异常分级、暂停与通知（离线可测、无 import 期副作用）。

权威词表来自 research/orchestration_alerting.md §7；离线通知边界见 §3/§10：
宿主没有可调用的「对话推送」API，Agent Mail 需网络，本模块只做
「适配器 + 文件/stdout 落地 + 上层 automation 消费」，绝不声称已真实外发。
报告/告警一律带 notification_delivery="file/stdout (offline)"。

公开 API：
  classify(value, threshold=...) -> "hard"|"pending"|"info"
  PauseStore(path) -> is_paused / pause / resume（原子写 + 文件锁，fail-closed）
  Notifier(run_dir[, quiet]) -> notify(alert) -> dict（默认文件/stdout 实现）
  FakeNotifier() -> 内存适配器（测试注入）
  handle(value, pause_store, notifier, threshold=...) -> 分级处置结果

CLI：
  python scripts/tools/exception_policy.py handle --input r.json \
      --pause-path <path> --run-dir <dir> [--threshold N] [--notifier-cmd CMD] [--json]
  python scripts/tools/exception_policy.py resume --pause-path <path> \
      --actor <人> --confirmation <token>
  python scripts/tools/exception_policy.py classify --input r.json [--threshold N] [--json]
  python scripts/tools/exception_policy.py --self-test
"""
import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PAUSE_PATH = REPO_ROOT / "config" / "pause.json"
DEFAULT_THRESHOLD = 3
NOTIFICATION_DELIVERY = "file/stdout (offline)"
SCHEMA_VERSION = "spec34-exception-policy/v1"

# ---- §7 词表（来源逐项见 research/orchestration_alerting.md:62-67） ----
HARD_CODES = {
    "IMA_BAD_RESPONSE", "IMA_CALL_EXCEPTION", "IMA_IMPORT_FAILED",
    "RATE_LIMIT_RETRY_EXHAUSTED", "RATE_LIMIT_HALTED",
    "MOVE_FAILED", "MOVE_NO_PER_ITEM_RESULT", "MOVE_ARG_MISSING",
    "STATE_UNAVAILABLE", "STATE_WRITE_FAILED", "STATE_READ_FAILED",
    "KB_ID_MISSING", "OLD_URL_NOT_IN_STATE",
    "GUARD_FAIL", "GUARD_NOT_VERIFIED", "I2_NEW_SHELL", "UNACCOUNTED",
    "GATEWAY_BYPASS", "CONFIRM_TOKEN_MISMATCH", "ACCOUNTS_CONFIG_EMPTY",
    "ACCOUNTS_UNMAPPED", "PLAN_ERROR", "STAGE_FAILED", "PAUSE_ACTIVE",
    "UNEXPECTED_ERROR", "skey_expired_twice", "CREDENTIAL_EXPIRED",
    "MOVED_NEW_MEDIA_ID_UNRESOLVED", "IMA_DUPLICATE_GROUPS",
    "IMA_DUPLICATE_INPUT_MISSING",
}
HARD_PREFIXES = ("IMA_ERROR_", "IMA_CODE_", "IMA_RET_CODE_", "MOVE_RET_CODE_", "STATE_")
CREDENTIAL_CODES = {
    "skey_expired", "SKEY_EXPIRED", "skey_expired_twice", "-2012",
    "CREDENTIAL_EXPIRED", "BLOCKED_BY_SKEY", "cookie_expired", "50002",
}
CREDENTIAL_MARKERS = ("skey_expired", "cookie_expired")
# review I2：-2012 只在「精确码」或词边界独立出现时才是凭据失效；
# denominator_unavailable_-2012 是合法的分母不可得码，禁止子串误判。
CREDENTIAL_STANDALONE_RE = re.compile(r"(?<![A-Za-z0-9_])[-]2012(?![A-Za-z0-9_])")
DENOMINATOR_PREFIX = "denominator_unavailable_"
PENDING_CODES = {
    "REJECT_TOKEN_LINK", "REJECT_SHORT_LINK", "OG_URL_MISSING",
    "OG_URL_NOT_WECHAT_ARTICLE", "TRIPLE_INCOMPLETE", "no_og", "no_target",
    "no_match", "ambiguous", "IMA_MATCH_AMBIGUOUS", "OG_PENDING",
    "OG_NOT_ATTEMPTED", "account_unmapped", "pending", "PENDING",
    "MULTI_MATCH", "NO_TARGET", "DENOMINATOR_UNAVAILABLE",
}
PENDING_PREFIXES = ("REJECT_", "OG_", "DENOMINATOR_")
INFO_CODES = {
    "ALREADY_DONE", "duplicate", "BUDGET_REACHED", "budget_stopped",
    "DRY_RUN_NO_WRITE", "WARN", "SKIP_NO_FOLDER", "SKIP_NO_KB",
    "H3_token_form_only", "too_young", "waiting", "IMPORTED", "KEY_REWRITTEN",
}
INFO_PREFIXES = ("WARN",)


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _num(value):
    try:
        if isinstance(value, bool):
            return int(value)
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _text(value):
    if value is None:
        return ""
    return str(value)


# ---- 共享原子写 + 文件锁（daily_run.py 复用本处实现） ----

@contextmanager
def artifact_lock(path, timeout=10.0):
    """独占创建 <path>.lock；超时 fail-closed；退出必删锁文件。"""
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fd = None
    while fd is None:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.monotonic() - lock.stat().st_mtime > 60:
                    lock.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"LOCK_TIMEOUT: {lock}")
            time.sleep(0.01)
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
        yield lock
    finally:
        os.close(fd)
        try:
            lock.unlink()
        except OSError:
            pass


def atomic_write(path, text):
    """同目录临时文件 + os.replace；失败清理临时文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(path, obj):
    with artifact_lock(path):
        atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def append_jsonl(path, obj):
    with artifact_lock(path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")


# ---- 分级 ----

def is_credential(value):
    """凭据失效判定：精确码 + 独立 -2012 + 边界 marker；排除分母不可得码。"""
    text = _text(value).strip()
    if not text or text.lower().startswith(DENOMINATOR_PREFIX):
        return False
    if text in CREDENTIAL_CODES or CREDENTIAL_STANDALONE_RE.search(text):
        return True
    lowered = text.lower()
    return any(m in lowered for m in CREDENTIAL_MARKERS)


def classify_code(code):
    """单条 reason_code -> hard / pending / info。"""
    text = _text(code).strip()
    if not text:
        return "info"
    if is_credential(text):
        return "hard"  # 凭据失效永不自动刷新
    if text in HARD_CODES or text.startswith(HARD_PREFIXES):
        return "hard"
    if re.match(r"http_\d+_len_\d+", text):
        return "pending"
    if text in PENDING_CODES or text.startswith(PENDING_PREFIXES):
        return "pending"
    if text in INFO_CODES or text.startswith(INFO_PREFIXES):
        return "info"
    if "fail" in text.lower() or "error" in text.lower() or "exception" in text.lower():
        return "hard"  # 未预期错误 fail-closed
    return "info"


def hard_evidence(value, codes=None):
    """阶段结果/守卫报告的顶层硬失败证据（review S2 单一判据）。

    daily_run 与 exception_policy 共用本函数，避免两处规则漂移（I5 的
    嵌套 counts.fail 不会被识别；报告须在顶层给出 failed/reason_codes）。
    返回 reason_code 列表；空列表表示无顶层硬失败证据。
    """
    if not isinstance(value, dict):
        return ["UNEXPECTED_INPUT_TYPE"] if value is not None else []
    reasons = []
    if str(value.get("status", "")).upper() in ("FAIL", "FAILED", "ERROR"):
        reasons.append("STATUS_FAIL")
    if value.get("ok") is False:
        reasons.append("OK_FALSE")
    if value.get("exit_code") not in (None, 0, "0"):
        reasons.append("EXIT_NONZERO")
    if any(k in value for k in ("exception", "traceback", "unexpected_error")):
        reasons.append("UNEXPECTED_ERROR")
    if _num(value.get("unaccounted")) > 0:
        reasons.append("UNACCOUNTED")
    if _num(value.get("FAIL")) > 0 or _num(value.get("failed")) > 0:
        reasons.append("FAIL_POSITIVE")
    if isinstance(value.get("failed"), list) and value["failed"]:
        reasons.append("FAIL_POSITIVE")
    if _num(value.get("I2_new_shell")) > 0:
        reasons.append("I2_NEW_SHELL")
    if value.get("no_gateway_bypass") is False:
        reasons.append("GATEWAY_BYPASS")
    if isinstance(value.get("violations"), list) and value["violations"]:
        reasons.append("GATEWAY_BYPASS")
    inv = value.get("invariants")
    if isinstance(inv, dict) and any(v is False for v in inv.values()):
        reasons.append("INVARIANT_FAIL")
    results = value.get("results")
    if isinstance(results, list) and any(
            isinstance(r, dict) and r.get("level") == "FAIL" and not r.get("ok")
            for r in results):
        reasons.append("GUARD_FAIL")
    for code in codes or []:
        if classify_code(code) == "hard":
            reasons.append(code)
    return reasons


def _analyze(value, threshold=None):
    """返回分级明细；value 可为 dict（result / guard）、str（单码）或 None。"""
    analysis = {
        "severity": "info", "codes": [], "pending_items": [],
        "hard_reason": "", "credential": False, "pending_count": 0,
    }
    if isinstance(value, str):
        severity = classify_code(value)
        analysis.update(severity=severity, codes=[value] if severity != "info" else [],
                        hard_reason=value if severity == "hard" else "",
                        credential=(severity == "hard" and is_credential(value)))
        return analysis
    if value is None or not isinstance(value, dict):
        if value is not None:
            analysis.update(severity="hard", hard_reason="UNEXPECTED_INPUT_TYPE")
        return analysis

    for key in ("skey_expired", "credential_expired", "credential_expiry"):
        if value.get(key) is True:
            analysis["credential"] = True
            analysis["hard_reason"] = "skey_expired"
    for key in ("error", "error_type", "message", "reason", "detail"):
        if is_credential(value.get(key)):
            analysis["credential"] = True
            analysis["hard_reason"] = analysis["hard_reason"] or "skey_expired"

    codes = []
    raw_codes = value.get("reason_codes")
    if isinstance(raw_codes, str):
        raw_codes = [raw_codes]
    if isinstance(raw_codes, (list, tuple)):
        codes += [_text(c) for c in raw_codes if _text(c)]
    if value.get("code"):
        codes.append(_text(value["code"]))
    analysis["codes"] = codes

    pending_items = []
    for key in ("pending", "pending_list", "pending_items"):
        items = value.get(key)
        if isinstance(items, list):
            pending_items.extend(items)
    analysis["pending_items"] = pending_items

    def pending_key(item):
        # review I1：同一缺口只计一次。优先业务唯一键，缺失时用规范化 JSON。
        if isinstance(item, dict):
            for field in ("review_id", "old_url", "og_url", "url", "op_id", "media_id"):
                if item.get(field):
                    return (field, _text(item[field]))
            return ("json", json.dumps(item, ensure_ascii=False, sort_keys=True))
        return ("value", _text(item))

    pending_codes = [c for c in codes if classify_code(c) == "pending"]
    unique_items = {pending_key(i) for i in pending_items}
    # 阈值语义：pending_count = 唯一待处理条目数；只有没有条目时才按唯一 reason_code 计。
    # 条目的 reason_code 不另计一次（review I1：双重计数会让 2 条 pending 在阈值 3 判硬）。
    analysis["pending_count"] = len(unique_items) if unique_items else len(set(pending_codes))

    hard = analysis["credential"]
    if hard and not analysis["hard_reason"]:
        analysis["hard_reason"] = "CREDENTIAL_EXPIRED"

    def mark(cond, why):
        nonlocal hard
        if cond and not hard:
            hard = True
            analysis["hard_reason"] = why

    # review S2：顶层硬失败判据统一走 hard_evidence，daily_run 复用同一实现。
    for evidence in hard_evidence(value, codes):
        if evidence in codes and is_credential(evidence):
            analysis["credential"] = True
        mark(True, evidence)

    # 升级：pending 数量 >= 阈值 -> hard（阈值 None 时不升级）。
    if threshold is not None and analysis["pending_count"] >= max(1, int(threshold)):
        mark(True, f"PENDING_THRESHOLD_EXCEEDED:{analysis['pending_count']}>={threshold}")

    if hard:
        analysis["severity"] = "hard"
    elif analysis["pending_count"] > 0 or any(
            classify_code(c) == "pending" for c in codes):
        analysis["severity"] = "pending"
    else:
        analysis["severity"] = "info"
    return analysis


def classify(value, threshold=DEFAULT_THRESHOLD):
    """返回 "hard" / "pending" / "info"。

    threshold 语义：唯一待处理「条目数」（按 review_id/old_url 等业务键去重）；
    无条目时才按唯一 pending reason_code 计数，条目的 reason_code 不重复计。
    """
    return _analyze(value, threshold)["severity"]


# ---- 暂停状态（fail-closed + 原子写 + 锁） ----

class PauseStore:
    """持久 pause flag。缺文件 / 损坏 / 缺 paused 字段 / paused=true 均视为暂停。"""

    def __init__(self, path=None, repo_root=None):
        self.path = Path(path) if path else Path(repo_root or REPO_ROOT) / "config" / "pause.json"

    def is_paused(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return True
        if not isinstance(data, dict) or not isinstance(data.get("paused"), bool):
            return True
        return data["paused"] is True

    def pause(self, reason, actor, at=None):
        token = secrets.token_hex(8)
        state = {
            "schema_version": SCHEMA_VERSION, "paused": True,
            "reason": _text(reason), "actor": _text(actor), "since": _text(at or _now()),
            "resume_token": token, "confirmed_by": "",
            "note": "恢复须人工显式确认 token；系统不得自动刷新凭据或自动恢复写入",
        }
        write_json(self.path, state)
        return state

    def resume(self, actor, confirmation):
        """仅接受暂停时生成的显式确认 token + 非空 actor；否则保持暂停。"""
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {"ok": False, "reason": "CONFIRMATION_REQUIRED"}
        if not isinstance(state, dict) or state.get("paused") is not True:
            return {"ok": False, "reason": "NOT_PAUSED"}
        expected = _text(state.get("resume_token"))
        actor = _text(actor).strip()
        confirmation = _text(confirmation).strip()
        if not expected or not actor or not confirmation or confirmation != expected:
            return {"ok": False, "reason": "CONFIRMATION_REQUIRED"}
        state.update({"paused": False, "resumed_by": actor, "resumed_at": _now(),
                      "resume_token": "", "confirmed_by": actor})
        write_json(self.path, state)
        return {"ok": True, "state": state}


# ---- 通知适配器（默认离线落地，不声称真实推送） ----

class Notifier:
    """默认实现：alerts.jsonl + last_alert.json + stdout `[ALERT]` 行。"""

    def __init__(self, run_dir=None, quiet=False):
        self.run_dir = Path(run_dir) if run_dir else None
        self.quiet = bool(quiet)

    def notify(self, alert):
        payload = dict(alert) if isinstance(alert, dict) else {"alert": alert}
        payload["notification_delivery"] = NOTIFICATION_DELIVERY
        payload.setdefault("network_confirmed", False)
        files = []
        if self.run_dir is not None:
            append_jsonl(self.run_dir / "alerts.jsonl", payload)
            write_json(self.run_dir / "last_alert.json", payload)
            files = ["alerts.jsonl", "last_alert.json"]
        if not self.quiet:
            print(f"[ALERT] {payload.get('severity', '')} {payload.get('code', '')} "
                  f"{payload.get('stage', '')}".rstrip())
        return {"delivered": True, "delivery": NOTIFICATION_DELIVERY, "files": files}


class FakeNotifier:
    """内存适配器，供单测/注入使用；不写文件、不打印。"""

    def __init__(self):
        self.alerts = []

    def notify(self, alert):
        self.alerts.append(dict(alert))
        return {"delivered": True, "delivery": "fake (offline)", "count": len(self.alerts)}


class CommandNotifier(Notifier):
    """把 alert JSON 走 stdin 交给外部命令（测试以假命令注入）。"""

    def __init__(self, run_dir=None, cmd=None, quiet=False):
        super().__init__(run_dir=run_dir, quiet=quiet)
        self.cmd = cmd

    def notify(self, alert):
        result = super().notify(alert)
        if self.cmd:
            env = {k: v for k, v in os.environ.items() if not k.startswith("IMA_")}
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            try:
                proc = subprocess.run(self.cmd, shell=True, cwd=str(REPO_ROOT), env=env,
                                      input=json.dumps(alert, ensure_ascii=False) + "\n",
                                      capture_output=True, text=True, encoding="utf-8",
                                      errors="replace")
                result["cmd_exit"] = proc.returncode
            except OSError as exc:
                result["cmd_error"] = type(exc).__name__
        return result


# ---- 处置编排 ----

def handle(value, pause_store=None, notifier=None, threshold=DEFAULT_THRESHOLD, *, source=""):
    """分级处置：hard -> 暂停 + 告警 + 非零；pending -> 进清单 + 通知不阻断。"""
    analysis = _analyze(value, threshold)
    severity = analysis["severity"]
    now = _now()
    alert = {
        "schema_version": SCHEMA_VERSION, "at": now, "severity": severity,
        "code": (analysis["hard_reason"].split(":")[0] if severity == "hard"
                 else "PENDING_ITEMS" if severity == "pending" else "INFO_ONLY"),
        "source": _text(source), "reason": analysis["hard_reason"],
        "reason_codes": analysis["codes"], "pending_count": analysis["pending_count"],
        "pending": analysis["pending_items"],
        "credential_manual_update_required": analysis["credential"],
        "notification_delivery": NOTIFICATION_DELIVERY,
        "network_confirmed": False,
    }
    if analysis["credential"]:
        alert["reason"] = "CREDENTIAL_EXPIRED_MANUAL_UPDATE_REQUIRED_NO_AUTO_REFRESH"

    blocked = severity == "hard"
    if blocked:
        store = pause_store if pause_store is not None else PauseStore()
        state = store.pause(reason=alert["reason"], actor="exception_policy", at=now)
        alert["resume_token"] = state.get("resume_token", "")
        alert["pause_path"] = str(getattr(store, "path", DEFAULT_PAUSE_PATH))
    notified = False
    if notifier is not None and severity in ("hard", "pending"):
        notifier.notify(alert)
        notified = True
    return {
        "severity": severity, "blocked": blocked, "paused": blocked,
        "exit_status": 1 if blocked else 0, "alert": alert, "analysis": analysis,
        "notified": notified, "pending_list": analysis["pending_items"] if severity == "pending" else [],
    }


# ---- RED/GREEN 故障注入自检 ----

def self_test():
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = PauseStore(root / "pause.json")
        write_json(store.path, {"paused": False})
        fake = FakeNotifier()

        check("GREEN: 正常结果 -> info、不暂停、零退出",
              classify({"ok": True, "counts": {"added": 1}}, threshold=3) == "info"
              and handle({"ok": True}, store, fake, 3)["exit_status"] == 0
              and not store.is_paused() and not fake.alerts)

        w = handle({"reason_codes": ["IMA_CALL_EXCEPTION"]}, store, fake, 3)
        check("RED-1: 写 API 失败 -> hard + 暂停 + 告警 + 非零",
              w["blocked"] and store.is_paused() and w["exit_status"] != 0
              and fake.alerts[-1]["severity"] == "hard")

        write_json(store.path, {"paused": False})
        g = handle({"ok": False, "FAIL": 1, "I2_new_shell": 2}, store, fake, 3)
        check("RED-2: 守卫 FAIL / I2>0 -> hard + 暂停",
              g["blocked"] and store.is_paused() and g["alert"]["reason"] in
              ("OK_FALSE", "FAIL_POSITIVE", "I2_NEW_SHELL"))

        write_json(store.path, {"paused": False})
        u = handle({"unaccounted": 2}, store, fake, 3)
        check("RED-3: unaccounted>0 -> hard + 暂停",
              u["blocked"] and store.is_paused() and u["alert"]["reason"] == "UNACCOUNTED")

        write_json(store.path, {"paused": False})
        c = handle({"reason_codes": ["skey_expired"]}, store, fake, 3)
        check("RED-4: skey_expired/-2012 -> hard + 人工更新提示 + 不自动刷新",
              c["blocked"] and store.is_paused()
              and c["alert"]["credential_manual_update_required"]
              and "NO_AUTO_REFRESH" in c["alert"]["reason"])

        write_json(store.path, {"paused": False})
        check("review I2: denominator_unavailable_-2012 不是凭据失效硬异常",
              classify("denominator_unavailable_-2012", threshold=3) != "hard"
              and not is_credential("denominator_unavailable_-2012")
              and classify("-2012", threshold=3) == "hard")

        write_json(store.path, {"paused": False})
        two = handle({"reason_codes": ["REJECT_TOKEN_LINK", "OG_URL_MISSING"],
                      "pending": [{"review_id": "r1", "reason_code": "REJECT_TOKEN_LINK"},
                                  {"review_id": "r2", "reason_code": "OG_URL_MISSING"}]},
                     store, fake, 3)
        check("review I1: 2 条 pending（含 reason_code）在阈值 3 不判硬",
              two["severity"] == "pending" and not two["blocked"]
              and two["analysis"]["pending_count"] == 2)

        write_json(store.path, {"paused": False})
        p = handle({"pending": [{"old_url": "u1"}], "reason_codes": ["OG_URL_MISSING"]},
                   store, fake, 3)
        check("GREEN: 单条 pending -> 进清单 + 通知但不阻断",
              p["severity"] == "pending" and not p["blocked"]
              and p["exit_status"] == 0 and not store.is_paused()
              and len(p["pending_list"]) == 1 and fake.alerts[-1]["severity"] == "pending")

        write_json(store.path, {"paused": False})
        e = handle({"pending": [{"i": 1}, {"i": 2}, {"i": 3}]}, store, fake, 3)
        check("RED: pending 超阈值 -> hard",
              e["blocked"] and store.is_paused()
              and e["alert"]["reason"].startswith("PENDING_THRESHOLD_EXCEEDED"))

        store.path.write_text("{not json", encoding="utf-8")
        check("RED: 损坏 pause 文件 fail-closed", store.is_paused() is True)
        wrong = store.resume("human", "wrong-token")
        check("RED: 无正确确认 token 不得恢复", wrong["ok"] is False and store.is_paused())
        store.path.unlink()
        check("RED: pause 文件缺失 fail-closed", store.is_paused() is True)

        state = store.pause("test", "tester")
        ok = store.resume("human", state["resume_token"])
        check("GREEN: 人工显式确认后恢复写入",
              ok["ok"] is True and store.is_paused() is False)

        n = Notifier(root / "run", quiet=True)
        n.notify({"severity": "hard", "code": "STAGE_FAILED"})
        lines = (root / "run" / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
        check("离线通知诚实标注", len(lines) == 1
              and json.loads(lines[0])["notification_delivery"] == NOTIFICATION_DELIVERY
              and json.loads((root / "run" / "last_alert.json").read_text(encoding="utf-8"))
              ["network_confirmed"] is False)

    failed = [name for name, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAIL: {len(failed)}/{len(checks)}", file=sys.stderr)
        for name in failed:
            print(f"  FAILED: {name}", file=sys.stderr)
        return 1
    print(f"SELFTEST PASS ({len(checks)} checks)")
    return 0


# ---- CLI ----

def build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true", help="RED/GREEN 故障注入自检")
    sub = parser.add_subparsers(dest="command")

    h = sub.add_parser("handle", help="分级处置并（硬异常时）暂停")
    h.add_argument("--input", required=True, help="result/guard JSON 文件")
    h.add_argument("--pause-path", default=None)
    h.add_argument("--run-dir", default=None)
    h.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    h.add_argument("--notifier-cmd", default=None)
    h.add_argument("--json", action="store_true")

    r = sub.add_parser("resume", help="人工显式确认恢复")
    r.add_argument("--pause-path", default=None)
    r.add_argument("--actor", required=True)
    r.add_argument("--confirmation", required=True)
    r.add_argument("--json", action="store_true")

    c = sub.add_parser("classify", help="仅输出分级")
    c.add_argument("--input", required=True)
    c.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    c.add_argument("--json", action="store_true")
    return parser


def _load_input(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return {"unexpected_error": f"{type(exc).__name__}: {exc}"}
    return data


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.self_test:
        return self_test()
    if args.command == "classify":
        severity = classify(_load_input(args.input), threshold=args.threshold)
        print(json.dumps({"severity": severity}, ensure_ascii=False) if args.json else severity)
        return 0
    if args.command == "resume":
        store = PauseStore(args.pause_path)
        result = store.resume(args.actor, args.confirmation)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True) if args.json
              else f"RESUME {'OK' if result['ok'] else 'BLOCKED'}: "
                   f"{result.get('reason', 'CONFIRMED')}")
        return 0 if result["ok"] else 2
    if args.command != "handle":
        build_parser().print_help()
        return 2

    value = _load_input(args.input)
    store = PauseStore(args.pause_path)
    run_dir = Path(args.run_dir) if args.run_dir else None
    notifier = CommandNotifier(run_dir=run_dir, cmd=args.notifier_cmd, quiet=args.json)
    result = handle(value, pause_store=store, notifier=notifier,
                    threshold=args.threshold, source="cli")
    if args.json:
        result = dict(result)
        result["alert"] = dict(result["alert"])
        result["alert"].pop("resume_token", None)  # token 只在 pause 文件/告警文件内
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        alert = result["alert"]
        print(f"{result['severity'].upper()} code={alert['code']} "
              f"blocked={result['blocked']} delivery={NOTIFICATION_DELIVERY}")
    return result["exit_status"]


if __name__ == "__main__":
    sys.exit(main())
