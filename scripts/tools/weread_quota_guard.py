#!/usr/bin/env python3
"""微信读书请求配额闸（spec #46 风控治理；#2 scope 化）。

背景（2026-12-26/27 实证，见 _automation_runs/2026-12-26_new_accounts_continuation/
analyze_risk_history.py 结果）：单账号连续拉正文 12-26 02:00~22:00 入库 5,393 篇后，
/web/mp/articles 返回 -2041/-2012、/web/mp/content 返回 -2957，冷却约 6.5 小时；
响应无 Retry-After 头，只能靠业务码判断。wx.lic 的账号1 是失效坏账号，
cover 恒 401、全接口 -2012，不得参与任何探测或 failover。

本模块是 all-scope 请求配额与冷却的唯一权威（一份状态文件、一把锁、一个清冷却入口）：
- scope=content：/web/mp/content，日上限（默认 1500）、每小时上限（默认 150）、
  最小请求间隔（默认 5s）、命中限额码冷却 8h；
- scope=articles：/web/mp/articles，无日/时计数限制、命中限额码冷却 6h
  （吸收原 articles_limit_guard.py 的窗口状态与读写实现）；
- 响应分类交 weread_response.classify/policy（唯一码表），冷却只在 guard 内写入；
- 状态文件 schema 2：{"schema": 2, "scopes": {"content": {...}, "articles": {...}}}
  读取兼容 v1 平铺（视为 content scope）；损坏 fail-closed；
- 状态读改写统一经 state_lock 跨进程互斥，原子写。

CLI（--scope 默认 content）：
  python scripts/tools/weread_quota_guard.py status --state <state.json> [--scope articles]
  python scripts/tools/weread_quota_guard.py check  --state <state.json> [--now <epoch>]
  python scripts/tools/weread_quota_guard.py clear-cooldown --state <state.json> --confirm
  python scripts/tools/weread_quota_guard.py report-code -2041 --state <state.json> --scope articles
"""
import argparse
import contextlib
import datetime as _dt
import json
import sys
import threading
import time
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weread_auth as wa  # noqa: E402
import weread_common as wc  # noqa: E402
import weread_response as wr  # noqa: E402

RATE_LIMIT_CODES = wr.RATE_LIMIT_CODES
DISABLED_ACCOUNT_INDICES = (1,)
SCOPES = wr.TARGET_SCOPES
STATE_SCHEMA = 2
DEFAULT_LIMITS_BY_SCOPE = {
    wr.SCOPE_CONTENT: {
        "daily_limit": 1500,
        "hourly_limit": 150,
        "min_interval_sec": 5.0,
        "cooldown_sec": float(wr.COOLDOWN_SEC[wr.SCOPE_CONTENT]),
        "day_tz_offset_hours": 8,
    },
    wr.SCOPE_ARTICLES: {
        "daily_limit": None,
        "hourly_limit": None,
        "min_interval_sec": 0.0,
        "cooldown_sec": float(wr.COOLDOWN_SEC[wr.SCOPE_ARTICLES]),
        "day_tz_offset_hours": 8,
    },
}
DEFAULT_LIMITS = dict(DEFAULT_LIMITS_BY_SCOPE[wr.SCOPE_CONTENT])
REASON_COOLDOWN = "QUOTA_COOLDOWN_ACTIVE"
REASON_DAILY = "QUOTA_DAILY_LIMIT"
REASON_HOURLY = "QUOTA_HOURLY_LIMIT"
REASON_INTERVAL = "QUOTA_MIN_INTERVAL"


class QuotaGuardDenied(wa.WereadGetError):
    """请求被配额闸拒绝；未发出任何网络请求。"""

    def __init__(self, reason_code, retry_after=0.0, state=None):
        super().__init__(reason_code, f"retry_after={retry_after}")
        self.retry_after = float(retry_after or 0.0)
        self.state = dict(state or {})


class WereadRateLimited(wa.WereadGetError):
    """响应命限额码；已写入冷却。"""

    def __init__(self, code, cooldown_until=0.0):
        super().__init__("WEREAD_RATE_LIMITED_" + str(code).lstrip("-"), str(code))
        self.code = str(code)
        self.cooldown_until = float(cooldown_until or 0.0)


def _check_scope(scope):
    if scope not in SCOPES:
        raise ValueError("QUOTA_SCOPE_UNKNOWN: %s" % scope)
    return scope


def default_state(scope=wr.SCOPE_CONTENT):
    """单个 scope 的状态；所有 scope 共用同一组字段（未用到的计数保持 0）。"""
    _check_scope(scope)
    return {
        "day": "",
        "day_count": 0,
        "requests": [],
        "last_request_at": 0.0,
        "cooldown_until": 0.0,
        "cooldown_reason": "",
        "last_code": "",
        "total_count": 0,
        "hits": 0,
        "skipped": 0,
        "updated_at": 0.0,
    }


def default_file_state():
    return {"schema": STATE_SCHEMA,
            "scopes": {s: default_state(s) for s in SCOPES},
            "updated_at": 0.0}


def local_day(now, tz_offset_hours=8):
    tz = _dt.timezone(_dt.timedelta(hours=tz_offset_hours))
    return _dt.datetime.fromtimestamp(float(now), tz).strftime("%Y-%m-%d")


def next_day_start(now, tz_offset_hours=8):
    tz = _dt.timezone(_dt.timedelta(hours=tz_offset_hours))
    dt = _dt.datetime.fromtimestamp(float(now), tz)
    nxt = (dt + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.timestamp()


def detect_rate_limit_code(text, endpoint=wr.ENDPOINT_BY_SCOPE[wr.SCOPE_CONTENT]):
    """从响应文本识别限额码；返回命中的码或空串（凭据过期不算限额码）。"""
    res = wr.classify(text, endpoint)
    if res["outcome"] == wr.OUTCOME_RATE_LIMITED:
        return res["code"]
    return ""


def _merge_scope(data, scope):
    st = default_state(scope)
    st.update({k: v for k, v in (data or {}).items() if k in st})
    if not isinstance(st.get("requests"), list):
        st["requests"] = []
    return st


def _is_flat_v1(data):
    return isinstance(data, dict) and "scopes" not in data and (
        "cooldown_until" in data or "day_count" in data or "requests" in data)


def _normalize_file(data):
    if not isinstance(data, dict):
        raise ValueError("QUOTA_STATE_INVALID")
    out = default_file_state()
    if _is_flat_v1(data):
        out["scopes"][wr.SCOPE_CONTENT] = _merge_scope(data, wr.SCOPE_CONTENT)
        return out
    scopes = data.get("scopes")
    if not isinstance(scopes, dict):
        raise ValueError("QUOTA_STATE_INVALID")
    for scope in SCOPES:
        out["scopes"][scope] = _merge_scope(scopes.get(scope), scope)
    out["updated_at"] = float(data.get("updated_at") or 0.0)
    return out


def load_file_state(path):
    """读取完整 schema2 文件状态；缺失返回空状态，损坏 fail-closed 抛 ValueError。"""
    p = Path(path) if path else None
    if not p or not p.is_file():
        return default_file_state()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"QUOTA_STATE_UNREADABLE: {p}: {exc}") from exc
    return _normalize_file(data)


def load_state(path, scope=wr.SCOPE_CONTENT):
    """读取指定 scope 的状态（兼容 v1 平铺文件，视为 content）。"""
    _check_scope(scope)
    return load_file_state(path)["scopes"][scope]


_THREAD_LOCKS = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(path):
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(str(path), threading.RLock())


@contextlib.contextmanager
def state_lock(path, timeout=30.0):
    """跨进程 + 跨线程独占配额状态写锁；超时抛 QuotaGuardDenied(QUOTA_STATE_BUSY)。

    防止多个探测进程同时读改写 quota_state.json 与 Windows os.replace 撞锁
    （2026-12-28/29 并发 --probe-once 实证）。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.with_name(p.name + ".lock")
    with _thread_lock_for(lock_path):
        if not lock_path.is_file():
            lock_path.write_bytes(b"\0")
        with lock_path.open("r+b") as fh:
            fh.seek(0)
            deadline = time.time() + float(timeout)
            while True:
                try:
                    if sys.platform == "win32":
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise QuotaGuardDenied(
                            "QUOTA_STATE_BUSY", max(0.0, deadline - time.time()))
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                try:
                    if sys.platform == "win32":
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def save_state(path, state, scope=wr.SCOPE_CONTENT, *, _locked=False):
    """写入指定 scope 状态；保留其他 scope。读改写全过程持跨进程锁。"""
    _check_scope(scope)

    def _write():
        fs = load_file_state(path)
        fs["scopes"][scope] = _merge_scope(state, scope)
        fs["schema"] = STATE_SCHEMA
        fs["updated_at"] = float(time.time())
        wc.atomic_write_json(path, fs)

    if _locked:
        _write()
    else:
        with state_lock(path):
            _write()


def migrate_articles_state(quota_state_path, legacy_path, *, now=None):
    """把旧 articles_limit_state.json 的窗口状态吸收进 schema2 的 articles scope。

    幂等：adopt 较晚的 cooldown_until、累加计数取旧文件值；旧文件保留给调用方归档。
    """
    legacy = {}
    lp = Path(legacy_path)
    if lp.is_file():
        try:
            legacy = json.loads(lp.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            legacy = {}
    if not isinstance(legacy, dict):
        legacy = {}
    now = float(now if now is not None else time.time())
    with state_lock(quota_state_path):
        fs = load_file_state(quota_state_path)
        arts = fs["scopes"][wr.SCOPE_ARTICLES]
        code = str(legacy.get("code") or legacy.get("reason_code") or "")
        blocked = float(legacy.get("blocked_until") or 0.0)
        if blocked > float(arts.get("cooldown_until") or 0.0):
            arts["cooldown_until"] = blocked
            arts["cooldown_reason"] = ("WEREAD_RATE_LIMIT_" + code.lstrip("-")) if code \
                else str(legacy.get("reason") or "")
        if code:
            arts["last_code"] = code
        arts["hits"] = max(int(arts.get("hits") or 0), int(legacy.get("hits") or 0))
        arts["skipped"] = max(int(arts.get("skipped") or 0), int(legacy.get("skipped") or 0))
        arts["last_request_at"] = max(float(arts.get("last_request_at") or 0.0),
                                      float(legacy.get("last_probe_at") or 0.0))
        arts["updated_at"] = now
        fs["schema"] = STATE_SCHEMA
        fs["updated_at"] = now
        wc.atomic_write_json(quota_state_path, fs)
        return dict(arts)


def normalize_limits(limits=None, scope=wr.SCOPE_CONTENT):
    """把 limits 归一化到指定 scope；未启用的上限保持 None。"""
    _check_scope(scope)
    out = dict(DEFAULT_LIMITS_BY_SCOPE[scope])
    if isinstance(limits, dict):
        for key, val in limits.items():
            if key in out and val is not None:
                out[key] = val
    if out["daily_limit"] is not None:
        out["daily_limit"] = int(out["daily_limit"])
    if out["hourly_limit"] is not None:
        out["hourly_limit"] = int(out["hourly_limit"])
    out["min_interval_sec"] = float(out["min_interval_sec"])
    out["cooldown_sec"] = float(out["cooldown_sec"])
    out["day_tz_offset_hours"] = int(out["day_tz_offset_hours"])
    return out


def _roll(state, now, limits):
    day = local_day(now, limits["day_tz_offset_hours"])
    if state.get("day") != day:
        state["day"] = day
        state["day_count"] = 0
    hour_ago = float(now) - 3600.0
    state["requests"] = [float(t) for t in state.get("requests") or []
                         if float(t) > hour_ago]
    return state


def evaluate(state, now, limits=None, scope=wr.SCOPE_CONTENT):
    """纯判定：返回 {allowed, reason_code, retry_after, day_count, hourly_used,...}。"""
    lim = normalize_limits(limits, scope)
    st = _roll(json.loads(json.dumps(state)), now, lim)
    hourly = len(st["requests"])
    out = {"allowed": True, "reason_code": "", "retry_after": 0.0,
           "day_count": int(st["day_count"]), "hourly_used": hourly,
           "cooldown_until": float(st["cooldown_until"] or 0.0),
           "cooldown_reason": str(st.get("cooldown_reason") or ""),
           "day": st["day"], "scope": scope}
    cooldown_until = float(st["cooldown_until"] or 0.0)
    if cooldown_until > float(now):
        out.update(allowed=False, reason_code=REASON_COOLDOWN,
                   retry_after=cooldown_until - float(now))
        return out
    if lim["daily_limit"] is not None and int(st["day_count"]) >= lim["daily_limit"]:
        out.update(allowed=False, reason_code=REASON_DAILY,
                   retry_after=max(1.0, next_day_start(now, lim["day_tz_offset_hours"]) - float(now)))
        return out
    if lim["hourly_limit"] is not None and hourly >= lim["hourly_limit"]:
        oldest = min(st["requests"]) if st["requests"] else float(now)
        out.update(allowed=False, reason_code=REASON_HOURLY,
                   retry_after=max(1.0, oldest + 3600.0 - float(now)))
        return out
    last = float(st.get("last_request_at") or 0.0)
    if lim["min_interval_sec"] > 0 and last and float(now) - last < lim["min_interval_sec"]:
        out.update(allowed=False, reason_code=REASON_INTERVAL,
                   retry_after=lim["min_interval_sec"] - (float(now) - last))
        return out
    return out


class QuotaGuard:
    """scope 化的持久化配额闸；clock 可注入以便离线单测。

    scope 默认 content（兼容旧调用）；articles scope 共用同一状态文件与锁。
    """

    def __init__(self, state_path, limits=None, clock=time.time, scope=wr.SCOPE_CONTENT):
        self.scope = _check_scope(scope)
        self.state_path = Path(state_path)
        self.limits = normalize_limits(limits, self.scope)
        self.clock = clock

    def load(self):
        return load_state(self.state_path, self.scope)

    def _save_unlocked(self, state):
        state["updated_at"] = float(self.clock())
        save_state(self.state_path, state, self.scope, _locked=True)

    def save(self, state):
        with state_lock(self.state_path):
            state["updated_at"] = float(self.clock())
            save_state(self.state_path, state, self.scope, _locked=True)

    def _now(self, now):
        return float(now if now is not None else self.clock())

    def decision(self, now=None):
        now = self._now(now)
        return evaluate(self.load(), now, self.limits, self.scope)

    def cooldown_remaining(self, now=None):
        """当前冷却剩余秒数（只读，不评估日/时上限）；等待方只问 guard 不读 JSON。"""
        now = self._now(now)
        st = self.load()
        return max(0.0, float(st.get("cooldown_until") or 0.0) - now)

    def reserve(self, now=None):
        """判定并占用一次请求额度；读改写全程持跨进程锁，拒绝时不增计数。"""
        with state_lock(self.state_path):
            now = self._now(now)
            state = _roll(self.load(), now, self.limits)
            dec = evaluate(state, now, self.limits, self.scope)
            if dec["allowed"]:
                state["day_count"] = int(state.get("day_count") or 0) + 1
                state["requests"].append(now)
                state["last_request_at"] = now
                state["total_count"] = int(state.get("total_count") or 0) + 1
            self._save_unlocked(state)
            dec["day_count"] = int(state["day_count"])
            dec["hourly_used"] = len(state["requests"])
            return dec

    def _write_cooldown_unlocked(self, state, now, code, seconds, reason):
        state["cooldown_until"] = max(float(state.get("cooldown_until") or 0.0),
                                      now + float(seconds))
        state["cooldown_reason"] = reason
        state["last_code"] = str(code or "")
        state["hits"] = int(state.get("hits") or 0) + 1

    def note_rate_limit(self, code, *, cooldown_sec=None, reason="", now=None):
        """外部回报限额码（或显式延长窗口）：只写冷却，不发请求。"""
        now = self._now(now)
        sec = float(self.limits["cooldown_sec"] if cooldown_sec is None else cooldown_sec)
        reason = reason or ("WEREAD_RATE_LIMIT_" + str(code or "").lstrip("-"))
        with state_lock(self.state_path):
            state = self.load()
            self._write_cooldown_unlocked(state, now, code, sec, reason)
            self._save_unlocked(state)
            return state

    def observe_text(self, text, now=None):
        """检查响应文本；限额码在锁内写冷却并返回码（凭据过期/验证页不写冷却）。"""
        res = wr.classify(text, wr.ENDPOINT_BY_SCOPE[self.scope])
        if res["outcome"] != wr.OUTCOME_RATE_LIMITED:
            return ""
        dec = wr.policy(res, self.scope)
        with state_lock(self.state_path):
            now = self._now(now)
            state = self.load()
            self._write_cooldown_unlocked(state, now, res["code"],
                                          self.limits["cooldown_sec"], dec["reason"])
            self._save_unlocked(state)
            return res["code"]

    def mark_probe(self, now=None):
        """记录一次已发出的探测时间（不增配额计数，只更新 last_request_at）。"""
        with state_lock(self.state_path):
            now = self._now(now)
            state = self.load()
            state["last_request_at"] = now
            self._save_unlocked(state)
            return state

    def mark_skipped(self, now=None):
        """记录一次窗口内跳过（articles 探测用）。"""
        with state_lock(self.state_path):
            now = self._now(now)
            state = self.load()
            state["skipped"] = int(state.get("skipped") or 0) + 1
            self._save_unlocked(state)
            return state

    def clear_cooldown(self, now=None):
        """唯一清冷却入口：锁内清空当前 scope 的冷却与原因。"""
        with state_lock(self.state_path):
            now = self._now(now)
            fs = load_file_state(self.state_path)
            state = fs["scopes"][self.scope]
            state["cooldown_until"] = 0.0
            state["cooldown_reason"] = ""
            state["last_code"] = ""
            state["updated_at"] = now
            fs["schema"] = STATE_SCHEMA
            fs["updated_at"] = now
            wc.atomic_write_json(self.state_path, fs)
            return state

    def snapshot(self, now=None):
        now = self._now(now)
        dec = self.decision(now)
        st = self.load()
        dec["limits"] = dict(self.limits)
        dec["cooldown_remaining"] = max(0.0, float(dec["cooldown_until"]) - now)
        dec["last_code"] = str(st.get("last_code") or "")
        dec["hits"] = int(st.get("hits") or 0)
        dec["skipped"] = int(st.get("skipped") or 0)
        dec["updated_at"] = float(st.get("updated_at") or 0.0)
        return dec

    def get(self, path_or_url, *, params=None, cookie="", headers=None,
            timeout=wa.DEFAULT_TIMEOUT, get=None, now=None):
        """配额闸保护的 weread_get：先 reserve，再请求，命中限额码写冷却并抛错。"""
        if wr.scope_for(path_or_url) != self.scope:
            raise ValueError("QUOTA_SCOPE_ENDPOINT_MISMATCH: guard=%s endpoint=%s"
                             % (self.scope, path_or_url))
        now = self._now(now)
        dec = self.reserve(now)
        if not dec["allowed"]:
            raise QuotaGuardDenied(dec["reason_code"], dec["retry_after"], state=self.load())
        resp = wa.weread_get(path_or_url, params=params, cookie=cookie,
                             headers=headers, timeout=timeout, get=get)
        code = self.observe_text(getattr(resp, "text", "") or "", now)
        if code:
            raise WereadRateLimited(code, self.load().get("cooldown_until"))
        return resp


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("status", "check", "clear-cooldown", "report-code"):
        p = sub.add_parser(name)
        p.add_argument("--state", required=True, help="配额状态 JSON 路径")
        p.add_argument("--scope", choices=SCOPES, default=wr.SCOPE_CONTENT)
        p.add_argument("--now", type=float, default=None, help="覆盖当前时间（epoch 秒）")
        p.add_argument("--json", action="store_true")
    sub.choices["clear-cooldown"].add_argument("--confirm", action="store_true",
                                               help="人工确认清除冷却（不做自动调用）")
    sub.choices["report-code"].add_argument("code")
    sub.choices["report-code"].add_argument("--cooldown-sec", type=float, default=None)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    guard = QuotaGuard(args.state, scope=args.scope)
    if args.command == "status":
        snap = guard.snapshot(args.now)
        print(json.dumps(snap, ensure_ascii=False) if args.json
              else "QUOTA scope=%s allowed=%s reason=%s day_count=%s hourly=%s cooldown_until=%s"
              % (args.scope, snap["allowed"], snap["reason_code"] or "-", snap["day_count"],
                 snap["hourly_used"], snap["cooldown_until"]))
        return 0 if snap["allowed"] else 1
    if args.command == "check":
        dec = guard.decision(args.now)
        print(json.dumps(dec, ensure_ascii=False) if args.json
              else "QUOTA_CHECK scope=%s allowed=%s reason=%s retry_after=%.0f"
              % (args.scope, dec["allowed"], dec["reason_code"] or "-", dec["retry_after"]))
        return 0 if dec["allowed"] else 1
    if args.command == "report-code":
        guard.note_rate_limit(args.code, cooldown_sec=args.cooldown_sec, now=args.now)
        print("QUOTA_COOLDOWN_SET scope=%s code=%s" % (args.scope, args.code))
        return 0
    if not args.confirm:
        print("CLEAR_COOLDOWN_REQUIRES_CONFIRM", file=sys.stderr)
        return 2
    guard.clear_cooldown(args.now)
    print("QUOTA_COOLDOWN_CLEARED scope=%s" % args.scope)
    return 0


if __name__ == "__main__":
    sys.exit(main())
