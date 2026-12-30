#!/usr/bin/env python3
"""单号有界历史切片（spec #46 / ticket #47）。

把 2026-12-25 实证脚本（discover_new_accounts / run_new_accounts /
content_ingest / refresh_credentials）产品化为可独立执行、幂等、可断点续跑的
生产模块：订阅配置生效 → 全量历史清单回填 → 正文与 og:url 拉取 →
写前门禁与判重 → 经统一写入网关入库 → 检查点/台账/运行报告落盘。

硬约束：
- 单切片 <=30 篇、<=300 秒；所有路径由 CLI/配置注入，无硬编码路径或库 ID；
- reviewId 唯一权威来源是 new_account_articles.jsonl 的 aid，禁止从
  db.db articles.id 截断构造；
- og:url 三元组不齐一律进 pending；付费仅公开试读并加可审计标注；
- 单篇失败写统一死信台账，不阻塞同批；-2012 走 weread_auth 双源写回，
  写前备份、不打印 skey 明文，连续失败熔断并写运行报告。

所有 HTTP / DB / gateway / clock / backfill / 凭据写回均可通过参数注入，
模块 import 期零副作用、不读凭据、不联网。
"""
import argparse
import datetime as _dt
import html as _html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weread_auth as wa  # noqa: E402
import weread_common as wc  # noqa: E402
import weread_new_accounts as wna  # noqa: E402
import weread_quota_guard as qg  # noqa: E402
import weread_response as wr  # noqa: E402
import write_gateway as gw  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXCLUDE_CONFIG = wc.DEFAULT_EXCLUDE_CONFIG
DEFAULT_MAX_ARTICLES = 30
DEFAULT_MAX_SECONDS = 300
DEFAULT_AUTH_CIRCUIT_BREAK = 3
# 预留尾部时间，避免最后一条请求把整片拖过硬上限（线上实测单条约 5-16s）
SLICE_TAIL_MARGIN = 20
PAYWALL_MARKER = "付费专栏·试读到此"
PAYWALL_KEYWORDS = ("付费后", "付费阅读", "订阅后继续", "试读到此")
PAYWALL_SHORT_BODY = 300
CONTENT_PATH = "/web/mp/content"
PENDING_LEDGER = "pending_urls.jsonl"
DEAD_LETTER_LEDGER = "weread_dead_letter.jsonl"
CHECKPOINT_FILE = "weread_slice_checkpoint.json"
OG_URL_RE = re.compile(
    r'<meta\s+property=["\']og:url["\']\s+content=["\']([^"\']+)["\']',
    re.IGNORECASE)
OG_URL_REV_RE = re.compile(
    r'<meta\s+content=["\']([^"\']+)["\']\s+property=["\']og:url["\']',
    re.IGNORECASE)
AUTH_OR_NET_PREFIXES = ("skey_expired", "http_")


# ---------------------------------------------------------------------------
# 纯函数：排除名单 / 配置 / 死信 / 检查点 / 付费试读 / URL 提取
# ---------------------------------------------------------------------------
def load_exclude_config(path=None):
    """默认 {"exclude": []}；共享实现见 weread_common.load_exclude_config。"""
    return wc.load_exclude_config(path, default_path=DEFAULT_EXCLUDE_CONFIG)


def is_excluded(exclude_config, mp_id, mp_name=""):
    """按 mp_id 或 name 判定排除；共享实现见 weread_common.is_excluded。"""
    return wc.is_excluded(exclude_config, mp_id, mp_name)


def load_runtime_config(path):
    """读取运行态配置；kb_id 一律从此处取，禁止写死。"""
    p = Path(path)
    cfg = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"RUNTIME_CONFIG_INVALID: {p}")
    return cfg


def kb_id_from_config(cfg):
    return str((cfg or {}).get("knowledge_base", {}).get("kb_id") or "")


def subscription_config_paths(cfg, config_path=None, cli_paths=None):
    """返回待生效的配置路径列表；绝不带默认硬编码绝对路径。"""
    if cli_paths:
        return [str(p) for p in cli_paths]
    declared = (cfg or {}).get("subscription_configs") or []
    if declared:
        return [str(p) for p in declared]
    return [str(config_path)] if config_path else []


def ensure_subscription_config(config_paths, mp_name, *, writer=None):
    """显式在线执行时把号加入两处生产 config（已存在则幂等跳过）。"""
    def default_writer(path, name):
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {"accounts": []}
        accounts = data.setdefault("accounts", [])
        if name not in {(a or {}).get("name") for a in accounts if isinstance(a, dict)}:
            accounts.append({"name": name, "wechat_id": ""})
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return name in {(a or {}).get("name") for a in accounts if isinstance(a, dict)}

    write = writer or default_writer
    updated = []
    for path in config_paths:
        write(path, mp_name)
        updated.append(str(path))
    return updated


def load_aid_index(articles_jsonl, mp_id=None):
    """从 new_account_articles.jsonl 建 (mp_id, title) -> aid 索引。

    完整 reviewId 的唯一权威来源；不读取 db.db articles.id。
    """
    p = Path(articles_jsonl) if articles_jsonl else None
    if not p or not p.is_file():
        return {}
    rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    return wna.aid_index_from_rows(rows)


def resolve_slice_review_id(mp_id, title, aid_index):
    """严格按 aid 索引解析 reviewId；截断的 db.db id 不得参与构造。"""
    return wna.resolve_review_id(mp_id, title, aid_index)


def load_pending_article_rows(db_path, mp_id, limit=None):
    """读取 db.db 中该号尚未拉取正文的文章清单（默认 DB 读取器，可注入替换）。"""
    con = wc.open_sqlite_ro(db_path)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "select id, mp_id, title, url, status, has_content from articles "
            "where mp_id=? and has_content=0 order by publish_time desc", (mp_id,)
        ).fetchall()
        out = [dict(r) for r in (rows[:limit] if limit else rows)]
        return out
    finally:
        con.close()


def update_db_article_content(db_path, article_id, *, url="", content=""):
    """切片成功后回写 db.db 正文与 og:url，使 db/台账/IMA 三处可见同一批文章。"""
    if not db_path or not article_id:
        return 0
    con = sqlite3.connect(str(Path(db_path)), timeout=10)
    try:
        cur = con.execute(
            "update articles set url=?, content=?, has_content=1, status=1 where id=?",
            (str(url or ""), str(content or ""), str(article_id)))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


def db_account_article_count(db_path, mp_id):
    """只读统计 db.db 中该号已有文章行数；用于避免重复历史回填刷出重复行。"""
    p = Path(db_path) if db_path else None
    if not p or not p.is_file():
        return 0
    con = wc.open_sqlite_ro(p)
    try:
        row = con.execute("select count(*) from articles where mp_id=?",
                          (str(mp_id),)).fetchone()
        return int(row[0] or 0) if row else 0
    finally:
        con.close()


def load_known_review_ids(state_path=None, ledger_dir=None, pending=None):
    """拉正文前的 review_id 去重集合：state.imported + 台账 ok。

    只含已入库(imported)身份；pending 未入库不跳过，重试后 og:url 可能可得。
    pending 参数保留仅为接口兼容。
    """
    ids = set()
    try:
        state = wc.read_json(state_path, {}) or {}
    except ValueError:
        state = {}
    imported = state.get("imported") if isinstance(state, dict) else None
    if isinstance(imported, dict):
        for rec in imported.values():
            if isinstance(rec, dict) and rec.get("review_id"):
                ids.add(str(rec["review_id"]))
    if ledger_dir:
        ledger = Path(ledger_dir) / "url_ledger.jsonl"
        if ledger.is_file():
            for row in wc.read_jsonl(ledger):
                if isinstance(row, dict) and row.get("status") == "ok":
                    rid = (row.get("meta") or {}).get("review_id")
                    if rid:
                        ids.add(str(rid))
    return ids


def extract_og_url(html_text):
    """从 /web/mp/content 响应提取 og:url，并还原 HTML 实体。"""
    if not html_text:
        return ""
    m = OG_URL_RE.search(html_text) or OG_URL_REV_RE.search(html_text)
    if not m:
        return ""
    return _html.unescape(m.group(1)).strip()


def default_body_extractor(html_text):
    """正文提取；优先 we-mp-rss 的 extract_mp_content，离线无依赖时降级为纯文本。"""
    try:
        from core.wx.model.weread_mp import extract_mp_content  # noqa: WPS433
        return extract_mp_content(html_text)
    except Exception:
        text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html_text or "")
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        return _html.unescape(re.sub(r"\s+", " ", text)).strip()


def detect_paywall_excerpt(body):
    """判定是否仅公开试读（付费关键词或过短正文）；不抓付费全文。"""
    text = str(body or "")
    if not text.strip():
        return False
    if any(k in text for k in PAYWALL_KEYWORDS):
        return True
    return len(text.strip()) < PAYWALL_SHORT_BODY


def annotate_excerpt(body, marker=PAYWALL_MARKER):
    """在公开试读正文末尾追加幂等可审计标注。"""
    text = str(body or "")
    if marker in text:
        return text
    suffix = f"\n\n[{marker}：仅保留公开试读内容，未抓取付费全文]\n"
    return text.rstrip() + suffix


def _iso_now():
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def write_dead_letter(path, record):
    """单篇失败写统一死信台账（append-only，fsync），不阻塞同批。"""
    row = dict(record or {})
    row.setdefault("at", _iso_now())
    row["status"] = "dead_letter"
    return gw.append_jsonl(Path(path), row)


def load_dead_letters(path):
    p = Path(path) if path else None
    if not p or not p.is_file():
        return []
    return wc.read_jsonl(p)


def append_pending_url(gateway, item, url, gate, pending_path):
    """og:url 不全进 pending_urls.jsonl，绝不硬写 IMA；与网关 pending schema 一致。"""
    rec = {
        "at": gateway.now_iso(),
        "op_id": gateway.new_op_id(),
        "old_url": str(url or ""),
        "new_url": "",
        "title": str(item.get("title") or ""),
        "account": str(item.get("account") or ""),
        "status": "pending",
        "reason_code": gate["reason_code"],
        "error_type": str(item.get("error_type") or gate["reason_code"]),
    }
    if item.get("review_id"):
        rec["review_id"] = str(item["review_id"])
    if item.get("item_date") or item.get("date"):
        rec["item_date"] = str(item.get("item_date") or item.get("date"))[:10]
    return gw.append_jsonl(Path(pending_path), rec)


def default_checkpoint():
    return {"mp_id": "", "processed": [], "stats": {}, "last_review_id": "",
            "backfill_done": False, "elapsed_sec": 0.0, "circuit_break": False}


def load_slice_checkpoint(path):
    """读取检查点；缺失返回空检查点，损坏则 fail-closed 抛 ValueError。"""
    p = Path(path) if path else None
    if not p or not p.is_file():
        return default_checkpoint()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"CHECKPOINT_UNREADABLE: {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"CHECKPOINT_INVALID: {p}")
    cp = default_checkpoint()
    cp.update(data)
    if not isinstance(cp.get("processed"), list):
        raise ValueError(f"CHECKPOINT_INVALID_PROCESSED: {p}")
    return cp


def save_slice_checkpoint(path, checkpoint):
    """原子落检查点（write+fsync+replace，复用 weread_common）。"""
    return wc.atomic_write_json(path, checkpoint)


def parse_deadline(value, now=None):
    """支持 epoch 秒或 ISO-8601；解析失败抛 ValueError。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.timestamp()


# ---------------------------------------------------------------------------
# 历史清单回填 / HTTP 正文与 og:url / 凭据双源写回
# ---------------------------------------------------------------------------
def run_history_backfill(mp_id, mp_name, *, cmd=None, max_pages=300, deadline=None,
                         clock=time.time, sleep_fn=time.sleep, runner=None):
    """复用 backfill_weread_full.py 口径回填该号全量历史清单，支持注入 runner。"""
    if runner is not None:
        return runner(mp_id, mp_name, max_pages=max_pages, deadline=deadline, cmd=cmd)
    if cmd is None:
        cmd = [sys.executable, str(Path(__file__).with_name("backfill_weread_full.py")),
               mp_id, mp_name, str(max_pages)]
    else:
        cmd = list(cmd)
        if not any(str(mp_id) == str(a) for a in cmd):
            cmd += [mp_id, mp_name, str(max_pages)]
    started = clock()
    try:
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=max(1, int(deadline - started)) if deadline else None)
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        rc = proc.returncode
    except Exception as exc:
        return {"ok": False, "pages": 0, "seen": 0, "new": 0,
                "reason_code": "BACKFILL_EXCEPTION", "error": str(exc)}
    lines = [ln for ln in output.splitlines() if ln.strip()]
    done = next((ln for ln in lines if ln.startswith("DONE ")), "")
    errs = [ln for ln in lines if ln.startswith(("PAGE_ERR", "PARSE_ERR"))]
    seen_match = re.search(r"\bseen=(\d+)", done)
    seen = int(seen_match.group(1)) if seen_match else 0
    # 接口被风控/配额时可能静默返回空列表：rc=0 且有 DONE 但 seen=0 不能算回填成功
    ok = rc == 0 and bool(done) and not errs and seen > 0
    empty_success = rc == 0 and bool(done) and not errs and seen == 0
    auth_like = any(code in output for code in wr.RATE_LIMIT_CODES)
    login_timeout = wr.is_login_timeout(output[:wr.TEXT_HEAD])
    if ok:
        reason = ""
    elif login_timeout:
        # 唯一码表：仅「登录超时」是 skey 过期，才允许走凭据刷新
        reason = "BACKFILL_AUTH_ERROR"
    elif auth_like or empty_success:
        # content/articles 的 -2012/-2041/-2957 与静默空返回属接口级限流，走冷却
        reason = "BACKFILL_RATE_LIMITED"
    else:
        reason = "BACKFILL_FAILED"
    error = "; ".join(errs[-2:])
    if empty_success and not error:
        error = "EMPTY_BACKFILL(seen=0)"
    return {"ok": ok, "pages": len([ln for ln in lines if ln.startswith("PAGE ")]),
            "seen": seen, "new": 0, "reason_code": reason, "error": error,
            "tail": lines[-2:], "elapsed_sec": round(max(0.0, clock() - started), 1)}


def fetch_mp_content(http_get, cookie, review_id, *, body_extractor=None, headers=None,
                     timeout=None, guard=None, now=None):
    """GET /web/mp/content?reviewId=；统一经 weread_auth.weread_get（完整头/超时/错误映射）。

    传入 guard（weread_quota_guard.QuotaGuard）时先过配额闸：
    - 被拒（冷却/日上限/时上限/最小间隔）返回 err=quota_denied + reason_code，未发请求；
    - 响应命 -2012/-2041/-2957 返回 err=rate_limited 且 guard 已写冷却，不走凭据续期。
    """
    extract = body_extractor or default_body_extractor
    if timeout is None:
        timeout = wa.DEFAULT_TIMEOUT
    try:
        if guard is not None:
            resp = guard.get(CONTENT_PATH, params={"reviewId": review_id},
                             cookie=cookie, headers=headers, timeout=timeout,
                             get=http_get, now=now)
        else:
            resp = wa.weread_get(CONTENT_PATH, params={"reviewId": review_id},
                                 cookie=cookie, headers=headers, timeout=timeout,
                                 get=http_get)
    except qg.QuotaGuardDenied as exc:
        return {"og_url": "", "body": "", "err": "quota_denied",
                "reason_code": exc.reason_code, "retry_after": exc.retry_after}
    except qg.WereadRateLimited as exc:
        return {"og_url": "", "body": "", "err": "rate_limited",
                "reason_code": exc.code, "retry_after": 0.0}
    except wa.WereadGetError as exc:
        return {"og_url": "", "body": "", "err": "http_exception_" + exc.cause_type}
    status = getattr(resp, "status_code", 200)
    if status != 200:
        return {"og_url": "", "body": "", "err": f"http_{status}"}
    text = getattr(resp, "text", "") or ""
    classified = wr.classify(text, CONTENT_PATH)
    if classified["outcome"] == wr.OUTCOME_SKEY_EXPIRED:
        return {"og_url": "", "body": "", "err": "skey_expired"}
    if classified["outcome"] == wr.OUTCOME_RATE_LIMITED:
        # guard=None 时返回给调用方；有 guard 时该分支已在 guard.get 内抛出并写冷却
        return {"og_url": "", "body": "", "err": "rate_limited",
                "reason_code": classified["code"]}
    og = extract_og_url(text)
    if not og:
        return {"og_url": "", "body": "", "err": "no_og"}
    try:
        body = extract(text)
    except Exception as exc:
        return {"og_url": og, "body": "", "err": "body_" + type(exc).__name__}
    return {"og_url": og, "body": body or "", "err": ""}


def backup_credential_file(path, stamp=None):
    """写回前备份凭据文件（同目录，带时间戳），不打印内容。"""
    p = Path(path)
    stamp = stamp or time.strftime("%Y%m%d_%H%M%S")
    bak = p.with_name(p.name + ".bak_" + stamp)
    shutil.copy2(p, bak)
    return bak


def refresh_credentials(cookie, *, session_path, lic_path, cover_get=None,
                        sync=None, backup=None):
    """-2012 恢复：cover 续期 + 写前备份 + weread_auth 双源写回，不打印 skey 明文。"""
    session_path, lic_path = Path(session_path), Path(lic_path)
    if not session_path.is_file() or not lic_path.is_file():
        return {"ok": False, "reason_code": "CREDENTIAL_PATHS_MISSING",
                "cookie": cookie, "consistent": False, "backups": []}
    do_backup = backup or backup_credential_file
    do_sync = sync or wa.sync_dual_source_skey
    stamp = time.strftime("%Y%m%d_%H%M%S")
    try:
        new_skey, _old_skey, status = wa.cover_refresh_skey(cookie, get=cover_get)
        if not new_skey or status != 200:
            return {"ok": False, "reason_code": "COVER_REFRESH_FAILED",
                    "cookie": cookie, "consistent": False, "backups": []}
        backups = [str(do_backup(session_path, stamp)), str(do_backup(lic_path, stamp))]
        state = do_sync(new_skey, session_path, lic_path)
        # 双源写回后按手册只读核对一致性；不打印 skey
        consistent = bool(state.get("consistent")) if isinstance(state, dict) else False
        if not consistent:
            return {"ok": False, "reason_code": "DUAL_SOURCE_INCONSISTENT",
                    "cookie": cookie, "consistent": False, "backups": backups}
        return {"ok": True, "reason_code": "", "cookie": wa.replace_skey(cookie, new_skey),
                "consistent": True, "backups": backups}
    except Exception as exc:
        return {"ok": False, "reason_code": "CREDENTIAL_REFRESH_" + type(exc).__name__,
                "cookie": cookie, "consistent": False, "backups": []}


# ---------------------------------------------------------------------------
# 有界切片执行器
# ---------------------------------------------------------------------------
def _record_key(review_id, article_id):
    return str(review_id or ("article:" + str(article_id or "")))


record_key = _record_key


def slice_progress(stats):
    """防空转：仅统计真实处理（ok:* 与 duplicate:ALREADY_DONE）；dry_run 不计实际处理。"""
    total = 0
    for key, val in (stats or {}).items():
        key = str(key)
        try:
            count = int(val)
        except (TypeError, ValueError):
            continue
        if key.startswith("ok:") or key == "duplicate:ALREADY_DONE":
            total += count
    return total


def dry_run_progress(stats):
    """dry-run 预览计数（单独统计，不作为实际处理的判绿依据）。"""
    total = 0
    for key, val in (stats or {}).items():
        if str(key).startswith("dry_run:"):
            try:
                total += int(val)
            except (TypeError, ValueError):
                continue
    return total


def run_bounded_slice(
    mp_id, mp_name, *,
    max_articles=DEFAULT_MAX_ARTICLES,
    max_seconds=DEFAULT_MAX_SECONDS,
    articles_jsonl=None,
    db=None,
    config=None,
    state=None,
    ledger_dir=None,
    pending=None,
    dead_letter=None,
    inventory_keys=None,
    checkpoint=None,
    api_cjs=None,
    exclude_config=None,
    deadline=None,
    dry_run=False,
    report=None,
    session_path=None,
    lic_path=None,
    apply_config=False,
    config_paths=None,
    backfill_cmd=None,
    backfill_runner=None,
    skip_backfill=False,
    http_get=None,
    db_reader=None,
    body_extractor=None,
    gateway_factory=None,
    clock=time.time,
    sleep_fn=time.sleep,
    pause=0.0,
    auth_circuit_break=DEFAULT_AUTH_CIRCUIT_BREAK,
    cover_get=None,
    credential_sync=None,
    credential_backup=None,
    config_writer=None,
    network_confirmed=False,
    quota_state=None,
    quota_limits=None,
    known_review_ids=None,
    skip_known=True,
):
    """执行单号有界切片，返回可落盘的运行报告（纯离线时 network_confirmed=False）。"""
    max_articles = max(1, int(max_articles))
    max_seconds = max(1, int(max_seconds))
    start = clock()
    deadline_ts = start + max_seconds
    if deadline is not None:
        deadline_ts = min(deadline_ts, parse_deadline(deadline, start))
    ledger_dir = Path(ledger_dir) if ledger_dir else None
    pending = Path(pending) if pending else (ledger_dir / PENDING_LEDGER if ledger_dir else None)
    dead_letter = (Path(dead_letter) if dead_letter
                   else (ledger_dir / DEAD_LETTER_LEDGER if ledger_dir else None))
    checkpoint = Path(checkpoint) if checkpoint else (
        ledger_dir / CHECKPOINT_FILE if ledger_dir else None)
    stats = Counter()
    report_data = {
        "mp_id": mp_id, "mp_name": mp_name, "status": "OK",
        "stats": {}, "max_articles": max_articles, "max_seconds": max_seconds,
        "deadline": deadline_ts, "elapsed_sec": 0.0, "processed_count": 0,
        "circuit_break": False, "stopped_reason": "", "network_confirmed": bool(network_confirmed),
        "backfill": {"ok": True, "skipped": bool(skip_backfill)},
        "checkpoint": str(checkpoint) if checkpoint else "",
        "report": str(report) if report else "",
        "quota": {},
    }
    guard = qg.QuotaGuard(quota_state, quota_limits, clock=clock) if quota_state else None

    def finish(status, stopped_reason="", last_now=None):
        elapsed = max(0.0, (last_now if last_now is not None else clock()) - start)
        report_data["status"] = status
        report_data["stopped_reason"] = stopped_reason
        report_data["elapsed_sec"] = round(elapsed, 1)
        report_data["stats"] = dict(stats)
        if guard is not None:
            report_data["quota"] = guard.snapshot(last_now if last_now is not None else clock())
        if checkpoint:
            cp = load_slice_checkpoint(checkpoint)
            cp.update({"mp_id": mp_id, "stats": dict(stats),
                       "elapsed_sec": report_data["elapsed_sec"],
                       "circuit_break": bool(report_data["circuit_break"])})
            save_slice_checkpoint(checkpoint, cp)
        if report:
            p = Path(report)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(report_data, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
        return report_data

    # 1) 排除名单（默认空）
    exclude_cfg = load_exclude_config(exclude_config)
    if is_excluded(exclude_cfg, mp_id, mp_name):
        return finish("EXCLUDED", "EXCLUDE_LIST_MATCH", start)

    # 2) 运行态配置与两处订阅配置（仅显式在线执行时处理）
    cfg = load_runtime_config(config) if config else {}
    kb_id = kb_id_from_config(cfg)
    if apply_config and not dry_run:
        targets = subscription_config_paths(cfg, config, config_paths)
        ensure_subscription_config(targets, mp_name, writer=config_writer)
        stats["config_updated"] = len(targets)

    # 3) 全量历史清单回填（可注入 runner）；检查点已标记 backfill_done 则复用，不重跑
    cp = load_slice_checkpoint(checkpoint)
    if cp.get("mp_id") and str(cp.get("mp_id")) != str(mp_id):
        # 检查点属于其他账号：不复用其 processed / backfill_done，避免跨号误过滤
        cp = default_checkpoint()
    cookie = str(cfg.get("weread_cookie") or "")
    if not cookie and lic_path:
        cookie = wa.load_lic_cookie(lic_path)
    existing_rows = db_account_article_count(db, mp_id) if db else 0
    if not skip_backfill:
        # 只有检查点 backfill_done 才可复用回填（db 已有行不能跳过，否则部分历史补不全）；
        # 若 backfill_done 但 db 实际 0 行（曾遇空返回误标），允许重试回填。
        if cp.get("backfill_done") and (not db or existing_rows > 0):
            report_data["backfill"] = {"ok": True, "skipped": True, "reused": True}
            stats["backfill_reused"] += 1
        else:
            auth_failures = 0
            limit = max(1, int(auth_circuit_break))
            while True:
                bf = run_history_backfill(
                    mp_id, mp_name, cmd=backfill_cmd, max_pages=300,
                    deadline=deadline_ts, clock=clock, sleep_fn=sleep_fn,
                    runner=backfill_runner,
                )
                report_data["backfill"] = bf
                if bf.get("ok"):
                    cp["backfill_done"] = True
                    cp["mp_id"] = mp_id
                    if checkpoint:
                        save_slice_checkpoint(checkpoint, cp)
                    break
                err_text = str(bf.get("error") or "") + " " + " ".join(
                    str(x) for x in (bf.get("tail") or []))
                if bf.get("reason_code") == "BACKFILL_RATE_LIMITED" or (
                        any(c in err_text for c in wr.RATE_LIMIT_CODES)
                        and not wr.is_login_timeout(err_text[:wr.TEXT_HEAD])):
                    stats["backfill_rate_limited"] += 1
                    report_data["backfill"] = bf
                    return finish("RATE_LIMITED", "BACKFILL_RATE_LIMITED")
                auth_error = (bf.get("reason_code") == "BACKFILL_AUTH_ERROR"
                              or wr.is_login_timeout(err_text[:wr.TEXT_HEAD]))
                if not auth_error:
                    stats["backfill_failed"] += 1
                    return finish("BACKFILL_FAILED",
                                  bf.get("reason_code") or "BACKFILL_FAILED")
                auth_failures += 1
                if auth_failures >= limit or dry_run or not (session_path and lic_path):
                    stats["circuit_break"] = 1
                    report_data["circuit_break"] = True
                    return finish("CIRCUIT_BREAK",
                                  bf.get("reason_code") or "BACKFILL_AUTH_ERROR")
                refreshed = refresh_credentials(
                    cookie, session_path=session_path, lic_path=lic_path,
                    cover_get=cover_get, sync=credential_sync,
                    backup=credential_backup,
                )
                stats["credential_refresh"] += 1
                if not refreshed.get("ok"):
                    stats["circuit_break"] = 1
                    report_data["circuit_break"] = True
                    return finish("CIRCUIT_BREAK",
                                  refreshed.get("reason_code") or "CREDENTIAL_REFRESH_FAILED")
                cookie = refreshed["cookie"]
                stats["backfill_retry"] += 1

    # 4) 候选清单与检查点续跑：先按检查点过滤已处理项，再取至多 max_articles 篇
    read_rows = db_reader or (lambda: load_pending_article_rows(db, mp_id))
    all_rows = list(read_rows() or [])
    aid_index = load_aid_index(articles_jsonl, mp_id)
    processed = set(cp.get("processed") or [])
    if not all_rows:
        report_data["processed_count"] = len(processed)
        return finish("NO_PROGRESS", "NO_CANDIDATE_ROWS", start)

    candidates = []
    for row in all_rows:
        title = str(row.get("title") or "")
        article_id = str(row.get("id") or "")
        review_id = resolve_slice_review_id(mp_id, title, aid_index)
        key = _record_key(review_id, article_id)
        if key in processed:
            continue
        candidates.append({"row": row, "title": title, "article_id": article_id,
                           "review_id": review_id, "key": key})
    if not candidates:
        stats["already_processed"] = len(all_rows)
        report_data["processed_count"] = len(processed)
        return finish("ALREADY_DONE", "ALL_ARTICLES_PROCESSED", start)
    rows = candidates[:max_articles]

    if gateway_factory is not None:
        gateway = gateway_factory()
    else:
        if not state or not ledger_dir:
            raise ValueError("STATE_AND_LEDGER_REQUIRED: 请注入 --state 与 --ledger-dir")
        gateway = gw.WriteGateway(
            state_path=state, ledger_dir=ledger_dir, inventory_keys=inventory_keys,
            api_cjs=api_cjs, kb_id=kb_id or None,
            actor="weread_bounded_slice", channel_prefix="weread_bounded_slice",
            dry_run=dry_run, now_fn=clock, sleep_fn=sleep_fn,
        )

    def persist_processed(key, review_id=""):
        processed.add(key)
        cp["mp_id"] = mp_id
        cp["processed"] = sorted(processed)
        if review_id:
            cp["last_review_id"] = review_id
        cp["backfill_done"] = True
        if checkpoint:
            save_slice_checkpoint(checkpoint, cp)

    known_ids = set(known_review_ids) if known_review_ids is not None else (
        load_known_review_ids(state, ledger_dir, pending) if skip_known else set())
    auth_fail_consecutive = 0
    last_now = start
    circuit_break = False
    stopped_reason = ""
    for cand in rows:
        title, article_id = cand["title"], cand["article_id"]
        review_id, key = cand["review_id"], cand["key"]
        now = clock()
        last_now = now
        remaining = deadline_ts - now
        if remaining <= min(SLICE_TAIL_MARGIN, max_seconds // 4):
            stopped_reason = "TIME_BUDGET_REACHED"
            break
        read_timeout = (wa.DEFAULT_TIMEOUT[0],
                        max(1.0, min(float(wa.DEFAULT_TIMEOUT[1]), remaining - 1.0)))
        if not review_id:
            stats["no_review_id"] += 1
            write_dead_letter(dead_letter, {
                "mp_id": mp_id, "mp_name": mp_name, "review_id": "",
                "article_id": article_id, "title": title, "stage": "review_id",
                "reason_code": "no_review_id",
                "error": "aid 缺失；禁止由 db.db articles.id 截断构造 reviewId",
            })
            persist_processed(key, review_id)
            continue

        if skip_known and review_id and review_id in known_ids:
            stats["duplicate:ALREADY_DONE"] += 1
            stats["skip_known_prefetch"] += 1
            processed.add(key)
            cp["mp_id"] = mp_id
            cp["processed"] = sorted(processed)
            cp["backfill_done"] = True
            if checkpoint:
                save_slice_checkpoint(checkpoint, cp)
            continue

        fetched = fetch_mp_content(http_get, cookie, review_id,
                                   body_extractor=body_extractor, timeout=read_timeout,
                                   guard=guard, now=now)
        err = fetched["err"]
        if err == "skey_expired":
            refreshed = refresh_credentials(
                cookie, session_path=session_path, lic_path=lic_path,
                cover_get=cover_get, sync=credential_sync, backup=credential_backup,
            )
            stats["credential_refresh"] += 1
            if refreshed["ok"]:
                cookie = refreshed["cookie"]
                fetched = fetch_mp_content(http_get, cookie, review_id,
                                           body_extractor=body_extractor,
                                           timeout=read_timeout, guard=guard, now=now)
                err = fetched["err"]
        if err == "quota_denied":
            # 配额闸拒绝：未发请求、不写死信、不推进 processed，停片等待冷却/额度恢复
            stats["quota_denied:" + str(fetched.get("reason_code") or "-")] += 1
            stopped_reason = "QUOTA_GUARD_DENIED"
            break
        if err == "rate_limited":
            # 响应命限额码：guard 已写冷却；熔断停整批，不走凭据续期
            stats["rate_limited:" + str(fetched.get("reason_code") or "-")] += 1
            circuit_break = True
            stopped_reason = "QUOTA_COOLDOWN_SET"
            report_data["circuit_break"] = True
            break
        if err == "no_og":
            # og:url 缺失属于写前门禁未过，统一进 pending 台账，绝不硬写 IMA
            gate = gw.gate_og_url("")
            stats["pending"] += 1
            append_pending_url(gateway, {
                "title": title, "account": mp_name, "review_id": review_id,
                "error_type": gate["reason_code"],
            }, "", gate, pending)
            write_dead_letter(dead_letter, {
                "mp_id": mp_id, "mp_name": mp_name, "review_id": review_id,
                "article_id": article_id, "title": title, "stage": "fetch",
                "reason_code": "no_og", "error": "no_og",
            })
            auth_fail_consecutive = 0
            processed.add(key)
            if pause:
                sleep_fn(pause)
            continue
        if err:
            stats["err_" + err] += 1
            write_dead_letter(dead_letter, {
                "mp_id": mp_id, "mp_name": mp_name, "review_id": review_id,
                "article_id": article_id, "title": title, "stage": "fetch",
                "reason_code": err, "error": err,
            })
            auth_or_net = err == "skey_expired" or err.startswith(AUTH_OR_NET_PREFIXES)
            auth_fail_consecutive = auth_fail_consecutive + 1 if auth_or_net else 0
            if auth_or_net and auth_fail_consecutive >= max(1, int(auth_circuit_break)):
                circuit_break = True
                stopped_reason = "CREDENTIAL_CIRCUIT_BREAK"
                report_data["circuit_break"] = True
                break
            if pause:
                sleep_fn(pause)
            continue
        auth_fail_consecutive = 0

        og = fetched["og_url"]
        body = fetched["body"]
        gate = gw.gate_og_url(og)
        if not gate["ok"]:
            stats["pending"] += 1
            append_pending_url(gateway, {
                "title": title, "account": mp_name, "review_id": review_id,
                "error_type": gate["reason_code"],
            }, og, gate, pending)
            persist_processed(key, review_id)
            continue

        paywall = detect_paywall_excerpt(body)
        if paywall:
            body = annotate_excerpt(body)
            stats["paywall_marker"] += 1
        item = {
            "review_id": review_id, "article_id": article_id, "mp_id": mp_id,
            "account": mp_name, "title": title,
            "og_url": gate["canonical"], "url": og,
            "body": body, "body_fp": gw.body_fingerprint(body),
            "kb_id": kb_id or None,
        }
        if paywall:
            item["paywall_marker"] = True
            item["paywall_note"] = PAYWALL_MARKER
        pre_dup = gw.dedup_check(item, gateway.existing_index())
        if pre_dup["duplicate"]:
            stats["duplicate:" + pre_dup["reason_code"]] += 1
            if db and not dry_run:
                try:
                    update_db_article_content(db, article_id, url=gate["canonical"], content=body)
                except sqlite3.Error:
                    stats["db_writeback_failed"] += 1
            persist_processed(key, review_id)
            continue
        if not body:
            stats["empty_body"] += 1
            write_dead_letter(dead_letter, {
                "mp_id": mp_id, "mp_name": mp_name, "review_id": review_id,
                "article_id": article_id, "title": title, "stage": "body",
                "reason_code": "empty_body", "og_url": gate["canonical"],
                "error": "empty_body",
            })
            persist_processed(key, review_id)
            continue

        res = gateway.import_item(item)
        code = res.get("reason_code") or "-"
        stats[f"{res['status']}:{code}"] += 1
        if res["status"] == "ok" and db and not dry_run:
            try:
                update_db_article_content(db, article_id, url=gate["canonical"], content=body)
            except sqlite3.Error:
                stats["db_writeback_failed"] += 1
        if res["status"] == "fail":
            write_dead_letter(dead_letter, {
                "mp_id": mp_id, "mp_name": mp_name, "review_id": review_id,
                "article_id": article_id, "title": title, "stage": "gateway",
                "reason_code": code, "og_url": gate["canonical"],
                "error": str(res.get("error") or ""),
            })
            persist_processed(key, review_id)
        elif res["status"] in ("ok", "duplicate", "dry_run", "rejected"):
            persist_processed(key, review_id)
        elif res["status"] == "budget_stopped":
            stopped_reason = code or "BUDGET_REACHED"
            break
        if code in ("RATE_LIMIT_RETRY_EXHAUSTED", "RATE_LIMIT_HALTED"):
            stopped_reason = code
            break

        report_data["processed_count"] = len(processed)
        if pause:
            sleep_fn(pause)

    if checkpoint:
        cp["mp_id"] = mp_id
        cp["processed"] = sorted(processed)
        cp["last_review_id"] = cp.get("last_review_id") or ""
        cp["backfill_done"] = True
        save_slice_checkpoint(checkpoint, cp)
    report_data["processed_count"] = len(processed)
    progress = slice_progress(stats)
    report_data["progress_count"] = progress
    elapsed = max(0.0, (last_now if last_now is not None else clock()) - start)
    if circuit_break:
        return finish("CIRCUIT_BREAK", stopped_reason, last_now)
    if stopped_reason:
        return finish(stopped_reason, stopped_reason, last_now)
    if dry_run and dry_run_progress(stats) > 0 and progress <= 0:
        return finish("DRY_RUN", "DRY_RUN_ONLY", last_now)
    if progress <= 0 or elapsed <= 0:
        # 防空转（#47 review P2）：ok:IMPORTED + ALREADY_DONE 为 0（或耗时 0）
        # 不得判 OK/PASS。
        reason = "ZERO_PROGRESS" if progress <= 0 else "ZERO_ELAPSED"
        return finish("NO_PROGRESS", reason, last_now)
    return finish("OK", "", last_now)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mp-id", required=True)
    ap.add_argument("--mp-name", required=True)
    ap.add_argument("--max-articles", type=int, default=DEFAULT_MAX_ARTICLES)
    ap.add_argument("--max-seconds", type=int, default=DEFAULT_MAX_SECONDS)
    ap.add_argument("--articles-jsonl", required=True,
                    help="new_account_articles.jsonl（reviewId 唯一权威来源）")
    ap.add_argument("--db", required=True, help="we-mp-rss db.db（只读读取待拉清单）")
    ap.add_argument("--config", required=True, help="运行态 config.json（kb_id 来源）")
    ap.add_argument("--state", required=True, help="IMA state.json")
    ap.add_argument("--ledger-dir", required=True, help="台账目录")
    ap.add_argument("--pending", default=None, help="pending_urls.jsonl 路径")
    ap.add_argument("--dead-letter", default=None, help="死信台账路径")
    ap.add_argument("--inventory-keys", default=None, help="IMA 库存键第三判重源")
    ap.add_argument("--checkpoint", default=None, help="切片检查点 JSON 路径")
    ap.add_argument("--api-cjs", default=None, help="ima_api.cjs 路径")
    ap.add_argument("--exclude-config", default=str(DEFAULT_EXCLUDE_CONFIG))
    ap.add_argument("--deadline", default=None, help="绝对截止 epoch 或 ISO-8601（不放松 5 分钟上限）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", default=None, help="运行报告 JSON 路径")
    ap.add_argument("--session-path", default=None, help="weread_session.yaml（-2012 双源写回）")
    ap.add_argument("--lic-path", default=None, help="wx.lic（-2012 双源写回）")
    ap.add_argument("--apply-config", action="store_true",
                    help="显式在线执行时把号写入订阅配置；dry-run 禁止")
    ap.add_argument("--config-paths", nargs="*", default=None,
                    help="待生效的两处生产 config 路径；缺省取 --config 或运行配置声明")
    ap.add_argument("--backfill-cmd", nargs="*", default=None,
                    help="覆盖历史清单回填命令前缀（自动追加 mp_id mp_name max_pages；"
                         "可用 we-mp-rss venv 解释器）")
    ap.add_argument("--skip-backfill", action="store_true")
    ap.add_argument("--pause", type=float, default=0.0)
    ap.add_argument("--auth-circuit-break", type=int, default=DEFAULT_AUTH_CIRCUIT_BREAK)
    ap.add_argument("--network-confirmed", action="store_true",
                    help="仅在真实在线验收后由人工显式传入；离线运行永远为 false")
    ap.add_argument("--quota-state", default=None, help="配额闸状态 JSON（weread_quota_guard）")
    ap.add_argument("--quota-daily-limit", type=int, default=None)
    ap.add_argument("--quota-hourly-limit", type=int, default=None)
    ap.add_argument("--quota-min-interval", type=float, default=None)
    ap.add_argument("--no-skip-known", action="store_true",
                    help="关闭拉正文前按 state/台账/pending review_id 去重跳过")
    return ap


def _quota_limits_from_args(args):
    limits = {}
    if args.quota_daily_limit is not None:
        limits["daily_limit"] = args.quota_daily_limit
    if args.quota_hourly_limit is not None:
        limits["hourly_limit"] = args.quota_hourly_limit
    if args.quota_min_interval is not None:
        limits["min_interval_sec"] = args.quota_min_interval
    return limits or None


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.apply_config and args.dry_run:
        ap.error("--apply-config 不能与 --dry-run 同用（订阅配置只在显式在线执行时处理）")
    if args.max_articles < 1 or args.max_seconds < 1:
        ap.error("--max-articles / --max-seconds 必须为正整数")
    try:
        result = run_bounded_slice(
            mp_id=args.mp_id, mp_name=args.mp_name,
            max_articles=args.max_articles, max_seconds=args.max_seconds,
            articles_jsonl=args.articles_jsonl, db=args.db, config=args.config,
            state=args.state, ledger_dir=args.ledger_dir, pending=args.pending,
            dead_letter=args.dead_letter, inventory_keys=args.inventory_keys,
            checkpoint=args.checkpoint, api_cjs=args.api_cjs,
            exclude_config=args.exclude_config, deadline=args.deadline,
            dry_run=args.dry_run, report=args.report,
            session_path=args.session_path, lic_path=args.lic_path,
            apply_config=args.apply_config, config_paths=args.config_paths,
            backfill_cmd=args.backfill_cmd, skip_backfill=args.skip_backfill,
            pause=args.pause, auth_circuit_break=args.auth_circuit_break,
            network_confirmed=args.network_confirmed,
            quota_state=args.quota_state, quota_limits=_quota_limits_from_args(args),
            skip_known=not args.no_skip_known,
        )
    except (ValueError, OSError) as exc:
        print(f"SLICE_ERROR: {exc}", file=sys.stderr)
        return 2
    print("SLICE_SUMMARY " + json.dumps(result, ensure_ascii=False), flush=True)
    ok_status = result.get("status") in ("OK", "ALREADY_DONE")
    return 0 if ok_status and not result.get("circuit_break") else 1


if __name__ == "__main__":
    sys.exit(main())
