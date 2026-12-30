#!/usr/bin/env python3
"""Acceptance tests for spec #34 ticket #38: unified write gateway.

Every test runs offline. Temp state/ledgers live under the system temp dir
(tempfile.TemporaryDirectory), never inside the repo. IMA is replaced by a
fake node stub (.cjs) or an injected in-process callable. Source of truth for
acceptance criteria: https://github.com/yyang2007/ima-organize/issues/38
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[2]
TESTS = Path(__file__).resolve().parent
TOOLS = ROOT / "scripts" / "tools"
for p in (str(TESTS), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from _spec28_testutil import run as run_child  # noqa: E402
import write_gateway as gw  # noqa: E402

URL_A = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480001&idx=1&sn=aaa111"
URL_B = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480002&idx=1&sn=bbb222"
URL_C = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480003&idx=1&sn=ccc333"
URL_HTTP_A = "http://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480001&idx=1&sn=aaa111#rd"
TOKEN_URL = "https://mp.weixin.qq.com/s/" + "A" * 60
TOKEN_URL_OLD = "https://mp.weixin.qq.com/s/" + "B" * 55
SHORT_URL = "https://mp.weixin.qq.com/s/AbCdEf123"
REDIRECT_URL = "https://mp.weixin.qq.com/s?src=11&timestamp=1700000000&ver=1&signature=xyz"
OTHER_HOST_URL = "https://example.com/s?__biz=MzA1&mid=1&idx=1"
KB_ID = "kb-gateway-test"
FIXED_NOW = 1790000000.0

FAKE_CJS = r"""
const fs = require('fs');
const args = process.argv.slice(2);
const method = args[0];
const body = JSON.parse(args[1] || '{}');
const cfg = JSON.parse(fs.readFileSync(process.env.FAKE_IMA_CONFIG, 'utf8'));
if (!fs.existsSync(cfg.counter)) fs.writeFileSync(cfg.counter, '0');
const n = parseInt(fs.readFileSync(cfg.counter, 'utf8').trim() || '0', 10);
fs.writeFileSync(cfg.counter, String(n + 1));
const call = { method: method, body: body, index: n };
call.ledger_statuses_at_call = [];
if (cfg.ledger_watch && fs.existsSync(cfg.ledger_watch)) {
  const lines = fs.readFileSync(cfg.ledger_watch, 'utf8').split('\n').filter(Boolean);
  for (const line of lines) {
    try { call.ledger_statuses_at_call.push(JSON.parse(line).status); }
    catch (e) { call.ledger_statuses_at_call.push('corrupt'); }
  }
}
if (cfg.state_watch && fs.existsSync(cfg.state_watch)) {
  const st = fs.readFileSync(cfg.state_watch, 'utf8');
  call.state_has_watch_url_at_call = cfg.watch_url ? st.includes(cfg.watch_url) : null;
}
fs.appendFileSync(cfg.log, JSON.stringify(call) + '\n');
let resp;
if (cfg.mode === 'rate_limit_always' || (cfg.mode === 'rate_limit_twice' && n < 2)) {
  resp = { code: 220021, msg: 'rate limited' };
} else if (cfg.mode === 'raise') {
  process.stderr.write(JSON.stringify({ code: 220002, msg: 'stub error' }));
  process.exit(1);
} else if (method.endsWith('import_urls')) {
  const results = {};
  for (const u of (body.urls || [])) {
    if (cfg.mode === 'import_ret_fail') results[u] = { ret_code: 220002, err_msg: 'bad url' };
    else results[u] = { ret_code: 0, media_id: (cfg.media_prefix || 'media-') + (n + 1) };
  }
  resp = { code: 0, msg: '', data: { results: results } };
} else if (method.endsWith('move_knowledge')) {
  const mr = {};
  for (const info of (body.infos || [])) {
    const old = info.media_id;
    if (cfg.mode === 'move_item_fail') mr[old] = { ret_code: 220002, err_msg: 'move rejected' };
    else if (cfg.mode === 'move_missing_result') { /* intentionally absent */ }
    else if (cfg.mode === 'move_no_new_id') mr[old] = { ret_code: 0, err_msg: '' };
    else mr[old] = { ret_code: 0, err_msg: '', new_media_id: (cfg.move_new_prefix || 'new-') + old };
  }
  resp = { code: 0, msg: '', data: { move_results: mr } };
} else {
  resp = { code: 0, msg: '', data: {} };
}
process.stdout.write(JSON.stringify(resp) + '\n');
"""


def read_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def write_state(path, imported=None, **extra):
    state = {"imported": imported or {}, "fingerprints": {}, "runs": [], "marker": "keep"}
    state.update(extra)
    write_json(path, state)
    return state


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def make_fake_api(tmp, mode="ok", ledger_watch=None, state_watch=None, watch_url=None, **extra):
    tmp = Path(tmp)
    cjs = tmp / "fake_ima_api.cjs"
    cjs.write_text(FAKE_CJS, encoding="utf-8")
    cfg = {
        "log": str(tmp / "fake_calls.jsonl"),
        "counter": str(tmp / "fake_counter.txt"),
        "mode": mode,
    }
    if ledger_watch:
        cfg["ledger_watch"] = str(ledger_watch)
    if state_watch:
        cfg["state_watch"] = str(state_watch)
    if watch_url:
        cfg["watch_url"] = watch_url
    cfg.update(extra)
    cfg_path = tmp / "fake_cfg.json"
    write_json(cfg_path, cfg)
    env = {"FAKE_IMA_CONFIG": str(cfg_path), "IMA_CLIENT_ID": "test-client", "IMA_API_KEY": "test-key"}
    return cjs, env, Path(cfg["log"])


def base_item(url=URL_A, title="深度解析 AI Agent 架构", **extra):
    item = {"title": title, "account": "测试号", "og_url": url, "url": url}
    item.update(extra)
    return item


def fake_gateway(tmp, fake_call, **kwargs):
    tmp = Path(tmp)
    state_path = tmp / "state.json"
    if not state_path.exists():
        write_state(state_path)
    params = {
        "ima_call": fake_call,
        "state_path": state_path,
        "ledger_dir": tmp / "ledger",
        "actor": "tester",
        "channel_prefix": "test_channel",
        "kb_id": KB_ID,
        "now_fn": lambda: FIXED_NOW,
        "sleep_fn": lambda s: None,
    }
    params.update(kwargs)
    return gw.WriteGateway(**params)


def make_memory_api(mode="ok"):
    calls = []
    holder = {"n": 0}

    def fake(method, body):
        n = holder["n"]
        holder["n"] += 1
        record = {"method": method, "body": body, "n": n}
        calls.append(record)
        hook = getattr(fake, "on_call", None)
        if hook:
            hook(record)
        if mode == "rate_limit_always":
            return {"code": 220021, "msg": "rate limited"}
        if mode == "rate_limit_twice" and n < 2:
            return {"code": 220021, "msg": "rate limited"}
        if mode == "raise":
            raise RuntimeError("boom")
        if method.endswith("import_urls"):
            if mode == "import_ret_fail":
                return {"code": 0, "data": {"results": {
                    u: {"ret_code": 220002, "err_msg": "bad"} for u in body["urls"]}}}
            return {"code": 0, "data": {"results": {
                u: {"ret_code": 0, "media_id": "media-%d" % (n + 1)} for u in body["urls"]}}}
        if method.endswith("move_knowledge"):
            mr = {}
            for info in body.get("infos", []):
                old = info["media_id"]
                if mode == "move_item_fail":
                    mr[old] = {"ret_code": 220002, "err_msg": "move rejected"}
                elif mode == "move_missing_result":
                    continue
                elif mode == "move_no_new_id":
                    mr[old] = {"ret_code": 0, "err_msg": ""}
                else:
                    mr[old] = {"ret_code": 0, "err_msg": "", "new_media_id": "new-" + old}
            return {"code": 0, "data": {"move_results": mr}}
        return {"code": 0, "data": {}}

    fake.calls = calls
    return fake


class GateOgUrlTest(unittest.TestCase):
    def test_only_complete_triple_passes(self):
        gate = gw.gate_og_url(URL_A)
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["reason_code"], "")
        self.assertEqual(gate["triple_key"], "MzA1MjM0|2247480001|1")
        self.assertEqual(gate["canonical"], URL_A)
        self.assertEqual(set(gate), {"ok", "reason_code", "triple_key", "canonical"})

    def test_http_and_fragment_canonicalized(self):
        gate = gw.gate_og_url(URL_HTTP_A)
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["canonical"], URL_A)
        self.assertEqual(gate["triple_key"], "MzA1MjM0|2247480001|1")

    def test_token_link_rejected(self):
        gate = gw.gate_og_url(TOKEN_URL)
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["reason_code"], "REJECT_TOKEN_LINK")

    def test_short_link_rejected(self):
        gate = gw.gate_og_url(SHORT_URL)
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["reason_code"], "REJECT_SHORT_LINK")

    def test_uppercase_host_is_canonicalized(self):
        upper = URL_A.replace("mp.weixin.qq.com", "MP.WEIXIN.QQ.COM")
        self.assertEqual(gw.canonical_url(upper), URL_A)
        gate = gw.gate_og_url(upper)
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["canonical"], URL_A)
        self.assertEqual(gate["triple_key"], "MzA1MjM0|2247480001|1")

    def test_missing_and_non_wechat_and_incomplete(self):
        self.assertEqual(gw.gate_og_url("")["reason_code"], "OG_URL_MISSING")
        self.assertEqual(gw.gate_og_url(None)["reason_code"], "OG_URL_MISSING")
        self.assertEqual(gw.gate_og_url(OTHER_HOST_URL)["reason_code"],
                         "OG_URL_NOT_WECHAT_ARTICLE")
        self.assertEqual(gw.gate_og_url(REDIRECT_URL)["reason_code"], "TRIPLE_INCOMPLETE")
        self.assertEqual(gw.gate_og_url(
            "https://mp.weixin.qq.com/s?__biz=MzA1&mid=1")["reason_code"], "TRIPLE_INCOMPLETE")


class ImportGatewayCliTest(unittest.TestCase):
    def test_backfill_ok_through_gateway_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            items = tmp / "items.jsonl"
            write_jsonl(items, [base_item(URL_A, review_id="rv-1")])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(
                tmp, "ok", ledger_watch=ledger_dir / "url_ledger.jsonl",
                state_watch=state_path, watch_url="mid=2247480001")
            report = tmp / "report.json"
            proc = run_child("scripts/tools/write_gateway.py", "backfill",
                             "--input", items, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--actor", "cli_test",
                             "--channel", "weread_backfill", "--report", report, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            calls = read_jsonl(log)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["method"], "openapi/wiki/v1/import_urls")
            self.assertEqual(calls[0]["body"]["urls"], [URL_A])
            self.assertEqual(calls[0]["body"]["knowledge_base_id"], KB_ID)
            # Ledger-first: intent row existed and state was untouched at IMA call time.
            self.assertEqual(calls[0]["ledger_statuses_at_call"], ["intent"])
            self.assertFalse(calls[0]["state_has_watch_url_at_call"])
            # State updated, other keys preserved.
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(URL_A, state["imported"])
            rec = state["imported"][URL_A]
            self.assertEqual(rec["title"], "深度解析 AI Agent 架构")
            self.assertEqual(rec["account"], "测试号")
            self.assertEqual(rec["source"], "weread_backfill")
            self.assertEqual(rec["review_id"], "rv-1")
            self.assertTrue(rec["date"])
            self.assertEqual(state["marker"], "keep")
            # URL ledger: intent then ok, required fields.
            rows = read_jsonl(ledger_dir / "url_ledger.jsonl")
            self.assertEqual([r["status"] for r in rows], ["intent", "ok"])
            self.assertEqual(rows[0]["op_id"], rows[1]["op_id"])
            for row in rows:
                for field in ("at", "actor", "channel", "old_url", "new_url", "status", "op_id"):
                    self.assertIn(field, row)
                self.assertIsInstance(row["at"], int)
                self.assertEqual(row["actor"], "cli_test")
                self.assertEqual(row["channel"], "weread_backfill")
                self.assertEqual(row["new_url"], URL_A)
            self.assertEqual(rows[1]["meta"]["triple"], "MzA1MjM0|2247480001|1")
            self.assertEqual(rows[1]["meta"]["media_id"], "media-1")
            self.assertFalse((ledger_dir / "pending_urls.jsonl").exists())
            # Report + recomputable accounting.
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(body["counts"].get("ok"), 1)
            self.assertEqual(body["accounting"]["identified"], 1)
            self.assertEqual(body["accounting"]["ok"], 1)
            self.assertEqual(body["accounting"]["unaccounted"], 0)
            acc = run_child("scripts/tools/write_gateway.py", "accounting",
                            "--ledger-dir", ledger_dir)
            self.assertEqual(acc.returncode, 0, acc.stderr)
            acc_json = json.loads(acc.stdout)
            self.assertEqual(acc_json["identified"], 1)
            self.assertEqual(acc_json["ok"], 1)
            self.assertEqual(acc_json["fail"], 0)
            self.assertEqual(acc_json["unaccounted"], 0)
            self.assertTrue(acc_json["invariants"]["identified_equals_ok_plus_fail_plus_unaccounted"])
            self.assertTrue(acc_json["invariants"]["unaccounted_is_zero"])

    def test_rejects_without_ima_write_and_appends_pending_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            items = tmp / "items.jsonl"
            write_jsonl(items, [
                {"title": "token", "account": "a", "review_id": "r1", "og_url": TOKEN_URL},
                {"title": "short", "account": "a", "og_url": SHORT_URL},
                {"title": "no url", "account": "a"},
                {"title": "redirect", "account": "a", "og_url": REDIRECT_URL},
                {"title": "other", "account": "a", "og_url": OTHER_HOST_URL},
            ])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "ok")
            report = tmp / "report.json"
            proc = run_child("scripts/tools/write_gateway.py", "backfill",
                             "--input", items, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--report", report, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertEqual(read_jsonl(log), [])
            self.assertFalse((ledger_dir / "url_ledger.jsonl").exists())
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["imported"], {})
            pending = read_jsonl(ledger_dir / "pending_urls.jsonl")
            self.assertEqual(len(pending), 5)
            self.assertEqual([r["reason_code"] for r in pending], [
                "REJECT_TOKEN_LINK", "REJECT_SHORT_LINK", "OG_URL_MISSING",
                "TRIPLE_INCOMPLETE", "OG_URL_NOT_WECHAT_ARTICLE"])
            for row in pending:
                for field in ("at", "old_url", "new_url", "title", "account",
                              "status", "reason_code", "error_type"):
                    self.assertIn(field, row)
                self.assertEqual(row["status"], "pending")
                self.assertEqual(row["error_type"], row["reason_code"])
                self.assertIsInstance(row["at"], str)
            self.assertEqual(pending[0]["review_id"], "r1")
            self.assertEqual(pending[0]["old_url"], TOKEN_URL)
            report_body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(report_body["counts"].get("rejected"), 5)
            self.assertEqual(report_body["calls_made"], 0)
            self.assertEqual(report_body["accounting"]["identified"], 0)

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            before = state_path.read_bytes()
            items = tmp / "items.jsonl"
            write_jsonl(items, [base_item(URL_A)])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "ok")
            report = tmp / "report.json"
            proc = run_child("scripts/tools/write_gateway.py", "backfill",
                             "--input", items, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--dry-run", "--report", report, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(read_jsonl(log), [])
            self.assertEqual(state_path.read_bytes(), before)
            self.assertFalse((ledger_dir / "url_ledger.jsonl").exists())
            self.assertFalse((ledger_dir / "pending_urls.jsonl").exists())
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(body["counts"].get("dry_run"), 1)
            self.assertTrue(body["dry_run"])

    def test_ret_code_failure_writes_fail_terminal_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            items = tmp / "items.jsonl"
            write_jsonl(items, [base_item(URL_A)])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "import_ret_fail")
            report = tmp / "report.json"
            proc = run_child("scripts/tools/write_gateway.py", "backfill",
                             "--input", items, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--report", report, env=env)
            self.assertNotEqual(proc.returncode, 0, proc.stderr)
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertIn("IMA_RET_CODE_220002", body["reason_codes"])
            self.assertEqual(len(body["failed"]), 1)
            rows = read_jsonl(ledger_dir / "url_ledger.jsonl")
            self.assertEqual([r["status"] for r in rows], ["intent", "fail"])
            self.assertEqual(rows[1]["reason_code"], "IMA_RET_CODE_220002")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["imported"], {})
            acc = gw.compute_accounting(ledger_dir / "url_ledger.jsonl")
            self.assertEqual((acc["identified"], acc["ok"], acc["fail"], acc["unaccounted"]),
                             (1, 0, 1, 0))
            self.assertTrue(acc["all_ok"])


    def test_backfill_progress_output_and_heartbeat_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            items = tmp / "items.jsonl"
            write_jsonl(items, [base_item(URL_A, review_id="rv-1"),
                                base_item(URL_B, review_id="rv-2", title="第二篇")])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "ok")
            report = tmp / "report.json"
            progress = tmp / "custom_progress.json"
            proc = run_child("scripts/tools/write_gateway.py", "backfill",
                             "--input", items, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--channel", "weread_backfill_progress",
                             "--report", report, "--progress-file", progress, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            # stdout stays a single JSON document; progress goes to stderr.
            summary = json.loads(proc.stdout)
            self.assertEqual(summary["counts"], {"ok": 2})
            self.assertIn("[backfill] start total=2", proc.stderr)
            self.assertIn("[backfill] 1/2 status=ok", proc.stderr)
            self.assertIn("[backfill] 2/2 status=ok", proc.stderr)
            prog = json.loads(progress.read_text(encoding="utf-8"))
            self.assertEqual(prog["total"], 2)
            self.assertEqual(prog["processed"], 2)
            self.assertEqual(prog["remaining"], 0)
            self.assertEqual(prog["counts"], {"ok": 2})
            self.assertEqual(prog["calls_made"], 2)
            self.assertEqual(prog["stopped"], None)
            self.assertEqual(prog["last_status"], "ok")
            self.assertEqual(prog["last_review_id"], "rv-2")
            self.assertIn("rate_per_min", prog)
            self.assertIn("eta_sec", prog)
            # Without --progress-file, heartbeat derives from --report.
            report2 = tmp / "derived.json"
            proc2 = run_child("scripts/tools/write_gateway.py", "backfill",
                              "--input", items, "--state", state_path,
                              "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                              "--kb-id", KB_ID, "--channel", "weread_backfill_progress",
                              "--report", report2, env=env)
            self.assertEqual(proc2.returncode, 0, proc2.stderr + proc2.stdout)
            derived = tmp / "derived.progress.json"
            self.assertTrue(derived.exists())
            prog2 = json.loads(derived.read_text(encoding="utf-8"))
            self.assertEqual(prog2["counts"], {"duplicate": 2})


class DedupLogicTest(unittest.TestCase):
    def test_title_similar_different_triple_writes_with_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path, imported={
                URL_A: {"title": "深度解析 AI Agent 架构", "account": "a",
                        "date": "2026-12-01T00:00:00+08:00", "source": "old"},
            }, fingerprints={"deadbeefdeadbeef": {"title": "深度解析 AI Agent 架构"}})
            fake = make_memory_api("ok")
            g = fake_gateway(tmp, fake)
            res = g.import_item({
                "title": "深度解析 AI Agent 架构！", "account": "b",
                "og_url": URL_B, "url": URL_B, "review_id": "rv-sim",
            })
            self.assertEqual(res["status"], "ok", res)
            self.assertEqual(len(fake.calls), 1)
            codes = [c["reason_code"] for c in res["candidates"]]
            self.assertIn("TITLE_SIMILAR_DIFFERENT_TRIPLE", codes)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(URL_B, state["imported"])
            self.assertIn(URL_A, state["imported"])

    def test_same_body_different_triple_not_auto_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            fake = make_memory_api("ok")
            g = fake_gateway(tmp, fake)
            first = g.import_item(dict(base_item(URL_A), body_fp="body-fp-1", review_id="rv-a"))
            self.assertEqual(first["status"], "ok", first)
            second = g.import_item(dict(base_item(URL_B, "另一标题"), body_fp="body-fp-1", review_id="rv-b"))
            self.assertEqual(second["status"], "ok", second)
            self.assertEqual(len(fake.calls), 2)
            codes = [c["reason_code"] for c in second["candidates"]]
            self.assertIn("CROSS_SOURCE_SAME_BODY_DIFFERENT_TRIPLE", codes)
            again = g.import_item(dict(base_item(URL_A), body_fp="body-fp-1", review_id="rv-a"))
            self.assertEqual(again["status"], "duplicate")
            self.assertEqual(again["reason_code"], "ALREADY_DONE")
            self.assertEqual(again["hit_key"], "MzA1MjM0|2247480001|1")
            self.assertEqual(len(fake.calls), 2)
            rows = read_jsonl(tmp / "ledger" / "url_ledger.jsonl")
            self.assertEqual(sum(1 for r in rows if r["status"] == "ok"), 2)

    def test_title_only_never_duplicate_and_lcs_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path, imported={
                URL_A: {"title": "深度解析 AI Agent 架构", "account": "a", "date": "2026-12-01"},
            })
            state = json.loads(state_path.read_text(encoding="utf-8"))
            index = gw.build_existing_index(state)
            dd = gw.dedup_check({"title": "深度解析 AI Agent 架构", "og_url": URL_B, "url": URL_B}, index)
            self.assertFalse(dd["duplicate"])
            self.assertTrue(any(c["reason_code"].startswith("TITLE_SIMILAR") for c in dd["candidates"]))
            # Same triple is a duplicate via triple (priority over title).
            dd2 = gw.dedup_check({"title": "完全不同的标题", "og_url": URL_A, "url": URL_A}, index)
            self.assertTrue(dd2["duplicate"])
            self.assertEqual(dd2["hit_level"], "og_triple")
            self.assertEqual(dd2["hit_key"], "MzA1MjM0|2247480001|1")
            # Fuzzy title auto-skip code is gone from legacy JS/Python entries.
            js = (ROOT / "scripts/monitor/ima_sync.js").read_text(encoding="utf-8")
            self.assertNotIn("lcsLen", js)
            self.assertNotIn("normalized_title_lcs", js)
            self.assertNotRegex(js, r"(?<![A-Za-z0-9_])import_urls(?![A-Za-z0-9_])")
            py = (ROOT / "scripts/tools/search_import_urls.py").read_text(encoding="utf-8")
            self.assertNotIn("lcs_len", py)
            self.assertNotIn("ima_has_title", py)

    def test_review_id_state_key_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            rid_url = "https://weread.qq.com/web/mp/content?reviewId=rv-known"
            write_state(state_path, imported={
                rid_url: {"title": "old", "account": "a", "date": "2026-12-01"},
            })
            fake = make_memory_api("ok")
            g = fake_gateway(tmp, fake)
            res = g.import_item({"title": "new", "og_url": URL_C, "url": URL_C, "review_id": "rv-known"})
            self.assertEqual(res["status"], "duplicate")
            self.assertEqual(res["reason_code"], "ALREADY_DONE")
            self.assertEqual(res["hit_level"], "state_key")
            self.assertEqual(fake.calls, [])

    def test_dedup_check_incomplete_existing_body_is_duplicate(self):
        state = {"imported": {"https://mp.weixin.qq.com/s?__biz=Z&mid=1&idx=1":
                              {"title": "t", "date": "2026-12-01"}}}
        index = gw.build_existing_index(state)
        index["by_body_fp"]["fp-x"] = [{"source": "url_ledger", "key": "k", "triple": "",
                                        "body_fp": "fp-x", "title": "t", "done": False}]
        dd = gw.dedup_check({"title": "t", "og_url": URL_A, "url": URL_A, "body_fp": "fp-x"}, index)
        self.assertTrue(dd["duplicate"])
        self.assertEqual(dd["hit_level"], "body_fingerprint")
        self.assertEqual(dd["reason_code"], "DUP_BODY")


    def test_inventory_keys_third_source_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            inv = tmp / "ima_inventory_keys.jsonl"
            write_jsonl(inv, [
                {"media_id": "wechatarticle_x_1", "title": "已在 IMA 的旧文",
                 "quad": {"__biz": "MzA1MjM0", "mid": "2247480001", "idx": "1", "sn": "aaa111"}},
                {"media_id": "wechatarticle_x_2", "title": "无 quad 的失败行", "quad": None},
                {"media_id": "wechatarticle_x_3", "title": "三元组不全",
                 "quad": {"__biz": "MzA1MjM0", "mid": "", "idx": "1", "sn": ""}},
            ])
            fake = make_memory_api("ok")
            g = fake_gateway(tmp, fake, inventory_keys=inv)
            res = g.import_item(dict(base_item(URL_A), review_id="rv-inv"))
            self.assertEqual(res["status"], "duplicate", res)
            self.assertEqual(res["reason_code"], "ALREADY_DONE")
            self.assertEqual(res["hit_level"], "og_triple")
            self.assertEqual(res["hit_source"], "ima_inventory")
            self.assertEqual(fake.calls, [])
            # 无 quad / 三元组不全的行不进索引，不阻挡正常写入
            res2 = g.import_item(dict(base_item(URL_B), review_id="rv-inv2"))
            self.assertEqual(res2["status"], "ok", res2)
            self.assertEqual(len(fake.calls), 1)
            rows = read_jsonl(tmp / "ledger" / "url_ledger.jsonl")
            self.assertEqual(sum(1 for r in rows if r["status"] == "ok"), 1)

    def test_inventory_keys_accepts_multi_paths_and_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            a = tmp / "inv_a.jsonl"
            b = tmp / "inv_b.jsonl"
            write_jsonl(a, [])
            write_jsonl(b, [{"media_id": "m-b", "title": "t", "quad": {
                "__biz": "MzA1MjM0", "mid": "2247480002", "idx": "1", "sn": "bbb222"}}])
            index = gw.build_existing_index({}, None, [a, b, tmp / "not_exists.jsonl"])
            hits = index["by_triple"].get("MzA1MjM0|2247480002|1") or []
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["source"], "ima_inventory")
            self.assertTrue(hits[0]["done"])
            dd = gw.dedup_check({"title": "t", "og_url": URL_B, "url": URL_B}, index)
            self.assertTrue(dd["duplicate"])
            self.assertEqual(dd["hit_source"], "ima_inventory")


class IdempotencyBudgetRateLimitTest(unittest.TestCase):
    def test_rerun_same_item_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            items = tmp / "items.jsonl"
            write_jsonl(items, [base_item(URL_A, review_id="rv-idem")])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "ok")
            for _ in range(2):
                proc = run_child("scripts/tools/write_gateway.py", "backfill",
                                 "--input", items, "--state", state_path,
                                 "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                                 "--kb-id", KB_ID, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(read_jsonl(log)), 1)
            rows = read_jsonl(ledger_dir / "url_ledger.jsonl")
            self.assertEqual(sum(1 for r in rows if r["status"] == "ok"), 1)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(list(state["imported"]), [URL_A])
            self.assertEqual(gw.compute_accounting(ledger_dir / "url_ledger.jsonl")["all_ok"], True)

    def test_budget_cap_stops_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            fake = make_memory_api("ok")
            g = fake_gateway(tmp, fake, budget=2)
            r1 = g.import_item(base_item(URL_A, "t1"))
            r2 = g.import_item(base_item(URL_B, "t2"))
            r3 = g.import_item(base_item(URL_C, "t3"))
            self.assertEqual([r1["status"], r2["status"], r3["status"]],
                             ["ok", "ok", "budget_stopped"])
            self.assertEqual(r3["reason_code"], "BUDGET_REACHED")
            self.assertEqual(len(fake.calls), 2)
            acc = g.accounting()
            self.assertEqual((acc["identified"], acc["ok"], acc["fail"], acc["unaccounted"]),
                             (2, 2, 0, 0))
            self.assertTrue(acc["all_ok"])

    def test_budget_stop_immediate_when_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_memory_api("ok")
            g = fake_gateway(Path(tmp), fake, budget=0)
            res = g.import_item(base_item(URL_A))
            self.assertEqual(res["status"], "budget_stopped")
            self.assertEqual(fake.calls, [])

    def test_budget_cap_via_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            items = tmp / "items.jsonl"
            write_jsonl(items, [base_item(URL_A, "t1"), base_item(URL_B, "t2")])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "ok")
            report = tmp / "report.json"
            proc = run_child("scripts/tools/write_gateway.py", "backfill",
                             "--input", items, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--budget", "1", "--report", report, env=env)
            self.assertNotEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(read_jsonl(log)), 1)
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(body["stopped"], "budget")
            self.assertIn("BUDGET_REACHED", body["reason_codes"])
            self.assertEqual(len(body["failed"]), 1)
            self.assertEqual(body["counts"].get("ok"), 1)
            self.assertEqual(body["counts"].get("budget_stopped"), 1)

    def test_rate_limit_exponential_backoff_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            sleeps = []
            fake = make_memory_api("rate_limit_always")
            g = fake_gateway(Path(tmp), fake, max_retries=2, backoff_base=1.0,
                             sleep_fn=lambda s: sleeps.append(s))
            res = g.import_item(base_item(URL_A))
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "RATE_LIMIT_RETRY_EXHAUSTED")
            self.assertEqual(len(fake.calls), 3)
            self.assertEqual(sleeps, [1.0, 2.0])
            rows = read_jsonl(Path(tmp) / "ledger" / "url_ledger.jsonl")
            self.assertEqual([r["status"] for r in rows], ["intent", "fail"])
            self.assertEqual(rows[1]["reason_code"], "RATE_LIMIT_RETRY_EXHAUSTED")
            acc = g.accounting()
            self.assertEqual((acc["identified"], acc["fail"], acc["unaccounted"]), (1, 1, 0))
            # After exhaustion the gateway halts without further calls.
            res2 = g.import_item(base_item(URL_B))
            self.assertEqual(res2["status"], "fail")
            self.assertEqual(len(fake.calls), 3)

    def test_rate_limit_recovers_after_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            sleeps = []
            fake = make_memory_api("rate_limit_twice")
            g = fake_gateway(Path(tmp), fake, max_retries=3, backoff_base=0.5,
                             sleep_fn=lambda s: sleeps.append(s))
            res = g.import_item(base_item(URL_A))
            self.assertEqual(res["status"], "ok", res)
            self.assertEqual(len(fake.calls), 3)
            self.assertEqual(sleeps, [0.5, 1.0])
            self.assertEqual(g.accounting()["all_ok"], True)

    def test_rate_limit_cli_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            items = tmp / "items.jsonl"
            write_jsonl(items, [base_item(URL_A, "t1"), base_item(URL_B, "t2")])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "rate_limit_always")
            report = tmp / "report.json"
            proc = run_child("scripts/tools/write_gateway.py", "backfill",
                             "--input", items, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--max-retries", "1",
                             "--backoff-base", "0.01", "--report", report, env=env)
            self.assertNotEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(read_jsonl(log)), 2)
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(body["counts"].get("fail"), 1)
            self.assertEqual(body["stopped"], "rate_limit")
            self.assertTrue(body["reason_codes"])
            self.assertEqual(len(body["failed"]), 1)


class OrderingAndBypassTest(unittest.TestCase):
    def test_ledger_intent_precedes_ima_and_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            ledger_path = tmp / "ledger" / "url_ledger.jsonl"
            observed = {}
            fake = make_memory_api("ok")

            def hook(record):
                rows = read_jsonl(ledger_path)
                observed["ledger"] = [r["status"] for r in rows]
                observed["state_text"] = state_path.read_text(encoding="utf-8")
            fake.on_call = hook
            g = fake_gateway(tmp, fake)
            res = g.import_item(base_item(URL_A))
            self.assertEqual(res["status"], "ok")
            self.assertEqual(observed["ledger"], ["intent"])
            self.assertNotIn(URL_A, json.loads(observed["state_text"])["imported"])
            rows = read_jsonl(ledger_path)
            self.assertEqual([r["status"] for r in rows], ["intent", "ok"])
            self.assertEqual(rows[0]["seq"], 1)
            self.assertEqual(rows[1]["seq"], 2)

    def test_state_write_without_ledger_handle_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path)
            before = state_path.read_bytes()
            g = fake_gateway(tmp, make_memory_api("ok"))
            self.assertFalse(hasattr(g, "write_state"))
            for bad_handle in (None, {}, {"op_id": "forged"}, "token"):
                with self.assertRaises(gw.LedgerBypassError):
                    g.guarded_state_write(bad_handle, lambda s: s["imported"].update({"x": {}}))
            self.assertEqual(state_path.read_bytes(), before)
            # A dict copied from a real handle is not accepted (identity-bound token).
            res = g.import_item(base_item(URL_A))
            self.assertEqual(res["status"], "ok")
            g2 = fake_gateway(tmp, make_memory_api("ok"))
            copied = {"op_id": res["ledger_op_id"], "ledger": "url_ledger.jsonl",
                      "path": str(tmp / "ledger" / "url_ledger.jsonl"), "status": "intent"}
            with self.assertRaises(gw.LedgerBypassError):
                g2.guarded_state_write(copied, lambda s: s["imported"].update({"y": {}}))

    def test_fail_closed_state_missing_or_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            fake = make_memory_api("ok")
            g = gw.WriteGateway(ima_call=fake, state_path=tmp / "missing.json",
                                ledger_dir=tmp / "ledger", kb_id=KB_ID)
            res = g.import_item(base_item(URL_A))
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "STATE_UNAVAILABLE")
            self.assertEqual(fake.calls, [])
            bad = tmp / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            g2 = gw.WriteGateway(ima_call=fake, state_path=bad,
                                 ledger_dir=tmp / "ledger", kb_id=KB_ID)
            res2 = g2.import_item(base_item(URL_A))
            self.assertEqual(res2["reason_code"], "STATE_UNAVAILABLE")
            self.assertEqual(fake.calls, [])
            self.assertFalse((tmp / "ledger" / "url_ledger.jsonl").exists())

    def test_missing_kb_id_fails_without_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            write_state(tmp / "state.json")
            fake = make_memory_api("ok")
            g = gw.WriteGateway(ima_call=fake, state_path=tmp / "state.json",
                                ledger_dir=tmp / "ledger",
                                config_path=tmp / "no-such-config.json")
            res = g.import_item(base_item(URL_A))
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "KB_ID_MISSING")
            self.assertEqual(fake.calls, [])
            self.assertFalse((tmp / "ledger" / "url_ledger.jsonl").exists())

    def test_ima_call_exception_recorded_as_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            g = fake_gateway(tmp, make_memory_api("raise"))
            res = g.import_item(base_item(URL_A))
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "IMA_CALL_EXCEPTION")
            rows = read_jsonl(Path(tmp) / "ledger" / "url_ledger.jsonl")
            self.assertEqual([r["status"] for r in rows], ["intent", "fail"])
            acc = g.accounting()
            self.assertEqual((acc["identified"], acc["ok"], acc["fail"], acc["unaccounted"]),
                             (1, 0, 1, 0))
            self.assertTrue(acc["all_ok"])

    def test_default_ima_call_requires_api_cjs(self):
        """默认调用走 ima.OpenApi.raw_call；缺 IMA_API_CJS 时 fail-closed 记 IMA_CALL_EXCEPTION。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            write_state(tmp / "state.json")
            with mock.patch.dict(os.environ, {"IMA_API_CJS": ""}):
                g = gw.WriteGateway(state_path=tmp / "state.json",
                                    ledger_dir=tmp / "ledger", kb_id=KB_ID)
                res = g.import_item(base_item(URL_A))
        self.assertEqual(res["status"], "fail")
        self.assertEqual(res["reason_code"], "IMA_CALL_EXCEPTION")

    def test_rewrite_key_ledger_first_and_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state_path = tmp / "state.json"
            write_state(state_path, imported={
                TOKEN_URL_OLD: {"title": "迁移文", "account": "acc",
                                "date": "2026-12-01T10:00:00+08:00", "source": "weread-bulk"},
            })
            ledger_path = tmp / "ledger" / "url_ledger.jsonl"
            g = fake_gateway(tmp, make_memory_api("ok"))
            observed = {}
            original = g._mutate_state_with_handle

            def wrapped(handle, mutate):
                observed["ledger_before_state"] = [r["status"] for r in read_jsonl(ledger_path)]
                return original(handle, mutate)
            g._mutate_state_with_handle = wrapped
            meta = {"title": "迁移文（已解析）", "triple": "MzA1MjM0|2247480001|1"}
            res = g.rewrite_key(TOKEN_URL_OLD, URL_A, meta=meta)
            self.assertEqual(res["status"], "ok", res)
            self.assertEqual(observed["ledger_before_state"], ["intent"])
            rows = read_jsonl(ledger_path)
            self.assertEqual([r["status"] for r in rows], ["intent", "ok"])
            self.assertEqual(rows[0]["old_url"], TOKEN_URL_OLD)
            self.assertEqual(rows[0]["new_url"], URL_A)
            self.assertEqual(rows[1]["reason_code"], "KEY_REWRITTEN")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn(TOKEN_URL_OLD, state["imported"])
            self.assertIn(URL_A, state["imported"])
            self.assertEqual(state["imported"][URL_A]["title"], "迁移文（已解析）")
            self.assertEqual(state["imported"][URL_A]["account"], "acc")
            self.assertEqual(state["imported"][URL_A]["source"], "weread-bulk")
            self.assertEqual(state["marker"], "keep")
            # Idempotent rerun -> duplicate, no new ledger rows.
            res2 = g.rewrite_key(TOKEN_URL_OLD, URL_A, meta=meta)
            self.assertEqual(res2["status"], "duplicate")
            self.assertEqual(res2["reason_code"], "ALREADY_DONE")
            self.assertEqual(len(read_jsonl(ledger_path)), 2)
            # Reject token as new key; no state/ledger change.
            res3 = g.rewrite_key(URL_A, TOKEN_URL)
            self.assertEqual(res3["status"], "rejected")
            self.assertEqual(res3["reason_code"], "REJECT_TOKEN_LINK")
            self.assertEqual(len(read_jsonl(ledger_path)), 2)
            # Missing old key -> fail, no ledger write.
            res4 = g.rewrite_key("https://mp.weixin.qq.com/s?__biz=NOPE&mid=1&idx=1", URL_B)
            self.assertEqual(res4["status"], "fail")
            self.assertEqual(res4["reason_code"], "OLD_URL_NOT_IN_STATE")
            self.assertEqual(len(read_jsonl(ledger_path)), 2)
            acc = g.accounting()
            self.assertEqual((acc["identified"], acc["ok"], acc["fail"], acc["unaccounted"]),
                             (1, 1, 0, 0))
            self.assertTrue(acc["all_ok"])


class StateCacheTest(unittest.TestCase):
    def test_dry_run_reuses_cached_state_and_reloads_on_external_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_memory_api("ok")
            g = fake_gateway(tmp, fake, dry_run=True)
            with mock.patch.object(gw, "load_state_strict",
                                   wraps=gw.load_state_strict) as spy:
                r1 = g.import_item(base_item(URL_A, review_id="rv-1"))
                r2 = g.import_item(base_item(URL_B, review_id="rv-2", title="第二篇"))
                self.assertEqual(r1["status"], "dry_run")
                self.assertEqual(r2["status"], "dry_run")
                self.assertEqual(spy.call_count, 1)  # parsed once for the whole batch
                # External edit (size/mtime change) must invalidate the cache.
                state = json.loads(g.state_path.read_text(encoding="utf-8"))
                state["imported"][URL_A] = {"title": "外部新增", "account": "外部"}
                write_json(g.state_path, state)
                r3 = g.import_item(base_item(URL_A, review_id="rv-1"))
                self.assertEqual(r3["status"], "duplicate")
                self.assertEqual(spy.call_count, 2)

    def test_live_writes_refresh_cache_without_extra_dedup_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_memory_api("ok")
            g = fake_gateway(tmp, fake)
            with mock.patch.object(gw, "load_state_strict",
                                   wraps=gw.load_state_strict) as spy:
                r1 = g.import_item(base_item(URL_A, review_id="rv-1"))
                r2 = g.import_item(base_item(URL_B, review_id="rv-2", title="第二篇"))
                self.assertEqual(r1["status"], "ok")
                self.assertEqual(r2["status"], "ok")
                # item1: dedup load + locked mutate load; item2: dedup reuses the
                # cache refreshed by item1's own write, only locked mutate loads.
                self.assertEqual(spy.call_count, 3)


class MoveGatewayTest(unittest.TestCase):
    def test_move_ok_ledger_ordering_and_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            ledger_path = tmp / "ledger" / "move_ledger.jsonl"
            observed = {}
            fake = make_memory_api("ok")

            def hook(record):
                observed["ledger"] = [r["status"] for r in read_jsonl(ledger_path)]
            fake.on_call = hook
            g = fake_gateway(tmp, fake)
            item = {"old_media_id": "old-1", "title": "搬移文", "src_kb": "kb-src",
                    "src_folder": "kb-src", "dst_kb": "kb-dst",
                    "dst_folder_id": "folder-dst", "url": URL_A, "channel": "move_test"}
            res = g.move_item(item)
            self.assertEqual(res["status"], "ok", res)
            self.assertEqual(res["old_media_id"], "old-1")
            self.assertEqual(res["new_media_id"], "new-old-1")
            self.assertEqual(observed["ledger"], ["intent"])
            self.assertEqual(len(fake.calls), 1)
            call = fake.calls[0]
            self.assertEqual(call["method"], "openapi/wiki/v1/move_knowledge")
            self.assertEqual(call["body"]["src_knowledge_base_id"], "kb-src")
            self.assertEqual(call["body"]["dst_knowledge_base_id"], "kb-dst")
            self.assertEqual(call["body"]["dst_folder_id"], "folder-dst")
            self.assertEqual(call["body"]["infos"], [{"media_id": "old-1"}])
            rows = read_jsonl(ledger_path)
            self.assertEqual([r["status"] for r in rows], ["intent", "ok"])
            self.assertEqual(rows[0]["op_id"], rows[1]["op_id"])
            for row in rows:
                for field in ("at", "actor", "channel", "old_media_id", "new_media_id",
                              "status", "op_id", "src_kb", "dst_kb", "dst_folder_id"):
                    self.assertIn(field, row)
                self.assertEqual(row["channel"], "move_test")
                self.assertIsInstance(row["at"], int)
            self.assertEqual(rows[0]["new_media_id"], "")
            self.assertEqual(rows[1]["new_media_id"], "new-old-1")
            mapping = read_jsonl(tmp / "ledger" / "media_id_mapping.jsonl")
            self.assertEqual(len(mapping), 1)
            self.assertEqual(mapping[0]["old_media_id"], "old-1")
            self.assertEqual(mapping[0]["new_media_id"], "new-old-1")
            self.assertEqual(mapping[0]["dst_folder_id"], "folder-dst")
            acc = g.accounting("move_ledger.jsonl")
            self.assertEqual((acc["identified"], acc["ok"], acc["fail"], acc["unaccounted"]),
                             (1, 1, 0, 0))
            self.assertTrue(acc["all_ok"])

    def test_move_parses_per_item_ret_code_even_if_batch_code_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            g = fake_gateway(tmp, make_memory_api("move_item_fail"))
            res = g.move_item({"old_media_id": "old-2", "title": "t", "src_kb": "a",
                               "dst_kb": "b", "dst_folder_id": "f"})
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "MOVE_RET_CODE_220002")
            self.assertEqual(res["new_media_id"], "")
            rows = read_jsonl(tmp / "ledger" / "move_ledger.jsonl")
            self.assertEqual([r["status"] for r in rows], ["intent", "fail"])
            self.assertFalse((tmp / "ledger" / "media_id_mapping.jsonl").exists())
            acc = g.accounting("move_ledger.jsonl")
            self.assertEqual((acc["identified"], acc["ok"], acc["fail"], acc["unaccounted"]),
                             (1, 0, 1, 0))
            self.assertTrue(acc["all_ok"])

    def test_move_missing_per_item_result_is_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            g = fake_gateway(tmp, make_memory_api("move_missing_result"))
            res = g.move_item({"old_media_id": "old-3", "src_kb": "a", "dst_kb": "b",
                               "dst_folder_id": "f"})
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "MOVE_NO_PER_ITEM_RESULT")
            rows = read_jsonl(Path(tmp) / "ledger" / "move_ledger.jsonl")
            self.assertEqual(rows[-1]["status"], "fail")

    def test_move_resolver_supplies_new_media_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen = []

            def resolver(old, item):
                seen.append((old, item["title"]))
                return "resolved-" + old
            g = fake_gateway(tmp, make_memory_api("move_no_new_id"), media_resolver=resolver)
            res = g.move_item({"old_media_id": "old-4", "title": "t4", "src_kb": "a",
                               "dst_kb": "b", "dst_folder_id": "f"})
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["new_media_id"], "resolved-old-4")
            self.assertEqual(res["reason_code"], "MOVED")
            self.assertEqual(seen, [("old-4", "t4")])
            mapping = read_jsonl(Path(tmp) / "ledger" / "media_id_mapping.jsonl")
            self.assertEqual(mapping[0]["new_media_id"], "resolved-old-4")

    def test_move_missing_args_and_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            fake = make_memory_api("ok")
            g = fake_gateway(tmp, fake)
            res = g.move_item({"old_media_id": "old-5"})
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "MOVE_ARG_MISSING")
            self.assertEqual(fake.calls, [])
            self.assertFalse((tmp / "ledger" / "move_ledger.jsonl").exists())
            g_dry = fake_gateway(tmp, fake, dry_run=True)
            res_dry = g_dry.move_item({"old_media_id": "old-6", "src_kb": "a", "dst_kb": "b",
                                       "dst_folder_id": "f"})
            self.assertEqual(res_dry["status"], "dry_run")
            self.assertEqual(fake.calls, [])
            self.assertFalse((tmp / "ledger" / "move_ledger.jsonl").exists())

    def test_move_cli_and_reorg_daily_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            items = tmp / "moves.jsonl"
            write_jsonl(items, [{"old_media_id": "old-9", "title": "搬移", "src_kb": "kb-src",
                                 "src_folder": "kb-src", "dst_kb": "kb-dst",
                                 "dst_folder_id": "folder-dst", "url": URL_A}])
            reorg = tmp / "reorg.json"
            write_json(reorg, {"kbs": {"a": "kb-a"}, "daily_used": 3,
                               "daily_base": 3, "date": time.strftime("%Y-%m-%d", time.gmtime())})
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "ok")
            report = tmp / "report.json"
            proc = run_child("scripts/tools/write_gateway.py", "move",
                             "--input", items, "--ledger-dir", ledger_dir,
                             "--reorg", reorg, "--api-cjs", cjs,
                             "--actor", "cli_move", "--report", report, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            calls = read_jsonl(log)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["method"], "openapi/wiki/v1/move_knowledge")
            rows = read_jsonl(ledger_dir / "move_ledger.jsonl")
            self.assertEqual([r["status"] for r in rows], ["intent", "ok"])
            self.assertEqual(rows[1]["new_media_id"], "new-old-9")
            mapping = read_jsonl(ledger_dir / "media_id_mapping.jsonl")
            self.assertEqual(mapping[0]["new_media_id"], "new-old-9")
            reorg_state = json.loads(reorg.read_text(encoding="utf-8"))
            self.assertEqual(reorg_state["daily_used"], 4)
            self.assertEqual(reorg_state["kbs"], {"a": "kb-a"})
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(body["counts"].get("ok"), 1)
            self.assertEqual(body["accounting"]["unaccounted"], 0)

    def test_move_cli_item_failure_via_fake(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            items = tmp / "moves.jsonl"
            write_jsonl(items, [{"old_media_id": "old-10", "title": "bad", "src_kb": "a",
                                 "dst_kb": "b", "dst_folder_id": "f"}])
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "move_item_fail")
            report = tmp / "report.json"
            proc = run_child("scripts/tools/write_gateway.py", "move",
                             "--input", items, "--ledger-dir", ledger_dir,
                             "--api-cjs", cjs, "--report", report, env=env)
            self.assertNotEqual(proc.returncode, 0, proc.stderr)
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(body["counts"].get("fail"), 1)
            self.assertTrue(body["reason_codes"])
            self.assertEqual(len(body["failed"]), 1)
            self.assertFalse((ledger_dir / "media_id_mapping.jsonl").exists())


class FailedIntentAndUnresolvedMoveTest(unittest.TestCase):
    """review B3/I4：失败 intent 不得污染判重；未解析 new_id 不得判 ok 幂等。"""

    def test_write_fails_then_retry_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def flaky_api(method, body):
                calls.append(method)
                urls = body["urls"]
                if len(calls) == 1:
                    results = {u: {"ret_code": 220002, "err_msg": "temporary"}
                               for u in urls}
                else:
                    results = {u: {"ret_code": 0, "media_id": "media-recovered"}
                               for u in urls}
                return {"code": 0, "data": {"results": results}}

            first = fake_gateway(tmp, flaky_api).import_item(
                base_item(URL_A, review_id="rv-retry"))
            self.assertEqual(first["status"], "fail")
            state_path = Path(tmp) / "state.json"
            self.assertNotIn(URL_A, json.loads(state_path.read_text(encoding="utf-8"))["imported"])
            rows = read_jsonl(Path(tmp) / "ledger" / gw.URL_LEDGER)
            self.assertEqual([r["status"] for r in rows], ["intent", "fail"])

            second = fake_gateway(tmp, flaky_api).import_item(
                base_item(URL_A, review_id="rv-retry"))
            self.assertEqual(second["status"], "ok", second)
            self.assertEqual(len(calls), 2, "恢复后必须再次调用 IMA，不能判永久 duplicate")
            self.assertIn(URL_A, json.loads(state_path.read_text(encoding="utf-8"))["imported"])
            rows = read_jsonl(Path(tmp) / "ledger" / gw.URL_LEDGER)
            self.assertEqual([r["status"] for r in rows], ["intent", "fail", "intent", "ok"])
            fail_op = rows[1]["op_id"]
            self.assertEqual(rows[0].get("retry_of"), None)
            self.assertEqual(rows[2]["retry_of"], fail_op)
            self.assertEqual(rows[3]["retry_of"], fail_op)
            acc = gw.compute_accounting(Path(tmp) / "ledger" / gw.URL_LEDGER)
            self.assertEqual((acc["identified"], acc["ok"], acc["fail"], acc["unaccounted"]),
                             (2, 1, 1, 0))
            self.assertEqual((acc["fail_resolved"], acc["fail_open"], acc["ok_retried"]),
                             (1, 0, 1))
            self.assertEqual(acc["retry_links"],
                             [{"ok_op_id": rows[3]["op_id"], "retry_of": fail_op,
                               "via": "retry_of"}])
            self.assertTrue(acc["all_ok"])

    def test_retry_chain_fail_twice_then_ok_resolves_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def flaky_api(method, body):
                calls.append(method)
                if len(calls) <= 2:
                    results = {u: {"ret_code": 220002, "err_msg": "temporary"}
                               for u in body["urls"]}
                else:
                    results = {u: {"ret_code": 0, "media_id": "media-3"}
                               for u in body["urls"]}
                return {"code": 0, "data": {"results": results}}

            item = base_item(URL_A, review_id="rv-chain")
            for _ in range(3):
                res = fake_gateway(tmp, flaky_api).import_item(item)
            self.assertEqual(res["status"], "ok", res)
            rows = read_jsonl(Path(tmp) / "ledger" / gw.URL_LEDGER)
            self.assertEqual([r["status"] for r in rows],
                             ["intent", "fail", "intent", "fail", "intent", "ok"])
            first_fail, second_fail = rows[1]["op_id"], rows[3]["op_id"]
            self.assertEqual(rows[2]["retry_of"], first_fail)
            self.assertEqual(rows[4]["retry_of"], second_fail)
            self.assertEqual(rows[5]["retry_of"], second_fail)
            acc = gw.compute_accounting(Path(tmp) / "ledger" / gw.URL_LEDGER)
            self.assertEqual((acc["fail"], acc["fail_resolved"], acc["fail_open"]), (2, 2, 0))
            self.assertEqual(acc["ok_retried"], 1)
            self.assertEqual([(l["retry_of"], l["via"]) for l in acc["retry_links"]],
                             [(second_fail, "retry_of"), (first_fail, "retry_of")])
            self.assertTrue(acc["all_ok"])

    def test_unresolved_new_media_id_is_fail_and_retry_writes_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def flaky_api(method, body):
                calls.append(body)
                old = body["infos"][0]["media_id"]
                new = "" if len(calls) == 1 else "new-" + old
                return {"code": 0, "data": {"move_results": {
                    old: {"ret_code": 0, "err_msg": "", "new_media_id": new}}}}

            item = {"old_media_id": "old-retry", "title": "搬移", "src_kb": "kb-src",
                    "src_folder": "kb-src", "dst_kb": "kb-dst",
                    "dst_folder_id": "folder-dst", "url": URL_A,
                    "plan_sha": "sha-retry"}
            first = fake_gateway(tmp, flaky_api).move_item(item)
            self.assertEqual(first["status"], "fail")
            self.assertEqual(first["reason_code"], "MOVED_NEW_MEDIA_ID_UNRESOLVED")
            rows = read_jsonl(Path(tmp) / "ledger" / gw.MOVE_LEDGER)
            self.assertEqual([r["status"] for r in rows], ["intent", "fail"])
            self.assertFalse((Path(tmp) / "ledger" / gw.MAPPING_LEDGER).exists())

            second = fake_gateway(tmp, flaky_api).move_item(item)
            self.assertEqual(second["status"], "ok")
            self.assertEqual(second["new_media_id"], "new-old-retry")
            mapping = read_jsonl(Path(tmp) / "ledger" / gw.MAPPING_LEDGER)
            self.assertEqual([r["new_media_id"] for r in mapping], ["new-old-retry"])


class AccountingSelfTestInvariantTest(unittest.TestCase):
    def test_dangling_intent_unaccounted_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            ledger = tmp / "url_ledger.jsonl"
            write_jsonl(ledger, [
                {"at": 1, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "intent", "op_id": "op-1"},
                {"at": 2, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "ok", "op_id": "op-1"},
                {"at": 3, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_B,
                 "status": "intent", "op_id": "op-2"},
            ])
            acc = gw.compute_accounting(ledger)
            self.assertEqual((acc["identified"], acc["ok"], acc["fail"], acc["unaccounted"]),
                             (2, 1, 0, 1))
            self.assertTrue(acc["invariants"]["identified_equals_ok_plus_fail_plus_unaccounted"])
            self.assertFalse(acc["invariants"]["unaccounted_is_zero"])
            self.assertFalse(acc["all_ok"])
            g = gw.WriteGateway(ledger_dir=tmp)
            self.assertFalse(g.self_check())

    def test_orphan_terminal_breaks_identified_invariant(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "url_ledger.jsonl"
            write_jsonl(ledger, [
                {"at": 1, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "ok", "op_id": "op-orphan"},
            ])
            acc = gw.compute_accounting(ledger)
            self.assertFalse(acc["invariants"]["identified_equals_ok_plus_fail_plus_unaccounted"])
            self.assertFalse(acc["all_ok"])

    def test_unresolved_fail_stays_fail_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "url_ledger.jsonl"
            write_jsonl(ledger, [
                {"at": 1, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "intent", "op_id": "op-fail",
                 "meta": {"triple": "biz|1|1", "review_id": "rv-fail"}},
                {"at": 2, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "fail", "op_id": "op-fail", "reason_code": "IMA_ERROR_-100",
                 "meta": {"triple": "biz|1|1", "review_id": "rv-fail"}},
                {"at": 3, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_B,
                 "status": "intent", "op_id": "op-ok",
                 "meta": {"triple": "biz|2|1", "review_id": "rv-other"}},
                {"at": 4, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_B,
                 "status": "ok", "op_id": "op-ok", "reason_code": "IMPORTED",
                 "meta": {"triple": "biz|2|1", "review_id": "rv-other"}},
            ])
            acc = gw.compute_accounting(ledger)
            self.assertEqual((acc["fail"], acc["fail_resolved"], acc["fail_open"]), (1, 0, 1))
            self.assertEqual(acc["ok_retried"], 0)
            self.assertEqual(acc["retry_links"], [])
            self.assertTrue(acc["all_ok"])

    def test_legacy_ledger_without_retry_of_resolves_by_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "url_ledger.jsonl"
            write_jsonl(ledger, [
                {"at": 1, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "intent", "op_id": "op-legacy-fail",
                 "meta": {"triple": "biz|1|1", "review_id": "rv-legacy"}},
                {"at": 2, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "fail", "op_id": "op-legacy-fail", "reason_code": "IMA_ERROR_-100",
                 "meta": {"triple": "biz|1|1", "review_id": "rv-legacy"}},
                {"at": 3, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "intent", "op_id": "op-legacy-ok",
                 "meta": {"triple": "biz|1|1", "review_id": "rv-legacy"}},
                {"at": 4, "actor": "a", "channel": "c", "old_url": "", "new_url": URL_A,
                 "status": "ok", "op_id": "op-legacy-ok", "reason_code": "IMPORTED",
                 "meta": {"triple": "biz|1|1", "review_id": "rv-legacy"}},
            ])
            acc = gw.compute_accounting(ledger)
            self.assertEqual((acc["fail"], acc["fail_resolved"], acc["fail_open"]), (1, 1, 0))
            self.assertEqual(acc["ok_retried"], 1)
            self.assertEqual(acc["retry_links"],
                             [{"ok_op_id": "op-legacy-ok", "retry_of": "op-legacy-fail",
                               "via": "identity"}])
            self.assertTrue(acc["all_ok"])

    def test_corrupt_ledger_line_is_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "url_ledger.jsonl"
            ledger.write_text("{bad json\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                gw.compute_accounting(ledger)

    def test_empty_ledger_accounting_and_self_test_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            g = gw.WriteGateway(ledger_dir=tmp)
            acc = g.accounting()
            self.assertEqual((acc["identified"], acc["unaccounted"]), (0, 0))
            proc = run_child("scripts/tools/write_gateway.py", "--self-test")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("SELFTEST PASS", proc.stdout)
            self.assertIn("[PASS]", proc.stdout)
            self.assertNotIn("[FAIL]", proc.stdout)


class LegacyEntriesTest(unittest.TestCase):
    RETIRED = [
        "scripts/tools/search_import_urls.py",
        "scripts/tools/topic_import.py",
        "scripts/tools/fix_long_token_urls.py",
        "scripts/tools/fix_longtoken_v2.py",
        "scripts/tools/apply_true_urls.py",
        "scripts/tools/apply2_true_urls.py",
        "scripts/tools/ingest_uncat.py",
        "scripts/tools/reimport_unparsed.py",
        "scripts/tools/reimport_loop.py",
        "scripts/tools/reimport_one_by_one.py",
        "scripts/tools/settle_daemon.py",
        "scripts/tools/fix_short_links.py",
        "scripts/tools/fix_shell_titles.py",
        "scripts/tools/probe_final12.py",
        "scripts/monitor/backfill_state_from_urls.py",
        "scripts/monitor/import_wemp_history.py",
    ]

    def test_retired_scripts_exit_with_deprecation_pointer(self):
        for rel in self.RETIRED:
            path = ROOT / rel
            self.assertTrue(path.is_file(), rel)
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?<![A-Za-z0-9_])import_urls(?![A-Za-z0-9_])", rel)
            self.assertNotIn("state.imported", text, rel)
            self.assertNotIn('state["imported"]', text, rel)
            self.assertNotIn("move_knowledge", text, rel)
            proc = run_child(rel, "--limit", "1")
            self.assertEqual(proc.returncode, 2, rel + ": " + proc.stdout + proc.stderr)
            self.assertIn("DEPRECATED", proc.stderr, rel)
            self.assertIn("write_gateway.py", proc.stderr, rel)

    def test_batch_import_urls_is_thin_gateway_adapter(self):
        rel = "scripts/monitor/batch_import_urls.py"
        text = (ROOT / rel).read_text(encoding="utf-8")
        self.assertIn("WriteGateway", text)
        self.assertNotRegex(text, r"(?<![A-Za-z0-9_])import_urls(?![A-Za-z0-9_])")
        self.assertNotIn("write_text", text)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            og = tmp / "og_progress.json"
            write_json(og, {
                "a": {"status": "ok", "url": URL_A, "title": "t1"},
                "b": {"status": "ok", "url": TOKEN_URL, "title": "token"},
                "c": {"status": "fail", "url": URL_B},
            })
            state_path = tmp / "state.json"
            write_state(state_path)
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "ok")
            report = tmp / "report.json"
            proc = run_child(rel, "--og-progress", og, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--report", report, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            calls = read_jsonl(log)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["body"]["urls"], [URL_A])
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(URL_A, state["imported"])
            pending = read_jsonl(ledger_dir / "pending_urls.jsonl")
            self.assertEqual([(r["old_url"], r["reason_code"]) for r in pending],
                             [(TOKEN_URL, "REJECT_TOKEN_LINK")])
            # Adapter itself never writes state or pending ledger.
            dry_proc = run_child(rel, "--og-progress", og, "--state", state_path,
                                 "--ledger-dir", tmp / "ledger2", "--api-cjs", cjs,
                                 "--kb-id", KB_ID, "--dry-run", env=env)
            self.assertEqual(dry_proc.returncode, 0, dry_proc.stderr)
            self.assertFalse((tmp / "ledger2" / "url_ledger.jsonl").exists())

    def test_sync_weread_bulk_is_thin_gateway_adapter(self):
        rel = "scripts/tools/sync_weread_bulk.py"
        text = (ROOT / rel).read_text(encoding="utf-8")
        self.assertIn("WriteGateway", text)
        self.assertNotRegex(text, r"(?<![A-Za-z0-9_])import_urls(?![A-Za-z0-9_])")
        self.assertNotIn("state_lock", text)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            db = tmp / "wemp.db"
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("CREATE TABLE feeds (id TEXT PRIMARY KEY, mp_name TEXT)")
                conn.execute("CREATE TABLE articles (id TEXT PRIMARY KEY, mp_id TEXT, title TEXT,"
                             " url TEXT, publish_time INTEGER, status INTEGER)")
                conn.execute("INSERT INTO feeds VALUES ('MP_WXS_1', '测试号')")
                now = int(time.time())
                conn.execute("INSERT INTO articles VALUES ('a1','MP_WXS_1','好文','%s',%d,0)"
                             % (URL_A, now))
                conn.execute("INSERT INTO articles VALUES ('a2','MP_WXS_1','token','%s',%d,0)"
                             % (TOKEN_URL, now))
                conn.commit()
            finally:
                conn.close()
            state_path = tmp / "state.json"
            write_state(state_path)
            ledger_dir = tmp / "ledger"
            cjs, env, log = make_fake_api(tmp, "ok")
            report = tmp / "report.json"
            proc = run_child(rel, "--mp-id", "MP_WXS_1", "--days", "30",
                             "--db", db, "--state", state_path,
                             "--ledger-dir", ledger_dir, "--api-cjs", cjs,
                             "--kb-id", KB_ID, "--report", report, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            calls = read_jsonl(log)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["body"]["urls"], [URL_A])
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(URL_A, state["imported"])
            pending = read_jsonl(ledger_dir / "pending_urls.jsonl")
            self.assertEqual([(r["old_url"], r["reason_code"]) for r in pending],
                             [(TOKEN_URL, "REJECT_TOKEN_LINK")])

    def test_ima_sync_url_mode_retired_and_state_imported_not_in_url_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "sample.md").write_text("# t\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("IMA_")}
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(["node", str(ROOT / "scripts/monitor/ima_sync.js"),
                                   "--dir", str(tmp), "--url-mode"],
                                  cwd=str(ROOT), env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace")
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("DEPRECATED_URL_MODE", proc.stderr)
            self.assertIn("write_gateway.py", proc.stderr)

    def test_pending_url_resolve_reuses_gate_and_reason_code(self):
        import pending_url_resolve as pur  # noqa: E402
        self.assertIs(pur.gate_og_url, gw.gate_og_url)
        text = (ROOT / "scripts/tools/pending_url_resolve.py").read_text(encoding="utf-8")
        self.assertIn("reason_code", text)
        self.assertIn("gate_og_url", text)


class BypassScannerAndPipelineTest(unittest.TestCase):
    def test_check_write_bypass_clean_and_self_test(self):
        proc = run_child("scripts/tools/check_write_bypass.py")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("violations=0", proc.stdout)
        self.assertIn("ALLOWED", proc.stdout)
        self.assertIn("TODO", proc.stdout)
        st = run_child("scripts/tools/check_write_bypass.py", "--self-test")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIn("SELFTEST PASS", st.stdout)

    def test_check_write_bypass_red_green_fault_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bad = tmp / "scripts" / "tools" / "bad_writer.py"
            bad.parent.mkdir(parents=True)
            bad.write_text(
                'def f(state, u):\n'
                '    call("openapi/wiki/v1/import_urls", {})\n'
                '    state["imported"][u] = {"title": "x"}\n',
                encoding="utf-8")
            (tmp / "scripts" / "tools" / "write_gateway.py").write_text(
                'call("openapi/wiki/v1/import_urls", {})\n', encoding="utf-8")
            allow = tmp / "allow.json"
            write_json(allow, {"schema_version": "write-bypass-allowlist/v1", "allow": []})
            red = run_child("scripts/tools/check_write_bypass.py", "--root", tmp,
                            "--allowlist", allow)
            self.assertEqual(red.returncode, 1, red.stdout + red.stderr)
            self.assertIn("VIOLATION", red.stdout)
            self.assertIn("import_urls", red.stdout)
            self.assertIn("state.imported", red.stdout)
            self.assertNotIn("write_gateway.py\t", red.stdout.replace("bad_writer.py", ""))
            write_json(allow, {"schema_version": "write-bypass-allowlist/v1", "allow": [
                {"path": "scripts/tools/bad_writer.py",
                 "patterns": ["import_urls", "state.imported"],
                 "reason": "fault injection allow", "todo": "V4 finalize"}]})
            green = run_child("scripts/tools/check_write_bypass.py", "--root", tmp,
                              "--allowlist", allow)
            self.assertEqual(green.returncode, 0, green.stdout + green.stderr)
            self.assertIn("violations=0", green.stdout)

    def test_verify_pipeline_self_test_and_offline_fail_zero(self):
        st = run_child("scripts/tools/verify_pipeline.py", "--self-test")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIn("SELFTEST PASS", st.stdout)
        off = run_child("scripts/tools/verify_pipeline.py", "--offline")
        self.assertEqual(off.returncode, 0, off.stdout + off.stderr)
        self.assertIn("FAIL=0", off.stdout)

    def test_parse_move_result_real_response(self):
        """固化 2026-12-16 真实响应形态：move_results 条目只有 ret_code/err_msg。"""
        fixture = json.loads((ROOT / "scripts/tests/fixtures/move_knowledge_resp_20261216_2.json")
                             .read_text(encoding="utf-8"))
        old_id = next(iter(fixture["move_results"]))
        parsed = gw.WriteGateway._parse_move_result(fixture, old_id)
        self.assertEqual(parsed, {"ok": True, "new_media_id": "", "ret_code": 0})
        with tempfile.TemporaryDirectory() as tmp:
            g = fake_gateway(tmp, lambda m, b: {"code": 0, "data": fixture})
            res = g.move_item({"old_media_id": old_id, "title": "cursor…",
                               "src_kb": "kb-src", "src_folder": "kb-src",
                               "dst_kb": "kb-dst", "dst_folder_id": "folder-dst"})
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "MOVED_NEW_MEDIA_ID_UNRESOLVED")
            rows = read_jsonl(Path(tmp) / "ledger" / gw.MOVE_LEDGER)
            self.assertEqual([r["status"] for r in rows], ["intent", "fail"])
            self.assertEqual(rows[-1]["response_trace"]["entry_keys"], ["err_msg", "ret_code"])
            self.assertFalse((Path(tmp) / "ledger" / gw.MAPPING_LEDGER).exists())


if __name__ == "__main__":
    unittest.main()
