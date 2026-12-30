#!/usr/bin/env python3
"""Ticket #35 acceptance tests: 31-account config, full reconciliation and
historical residual backfill (offline fixtures only).

Run: python -m unittest scripts.tests.test_weread_backfill -v
No network, no real IMA writes, no monitor state changes. Temp dirs are created
under the system temp dir (never the repo) and cleaned in tearDown.
Source of truth: https://github.com/yyang2007/ima-organize/issues/35
"""
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_testutil import ROOT, run  # noqa: E402

TOOLS = ROOT / "scripts" / "tools"
ENUM = TOOLS / "enumerate_weread_readonly.py"
MIRROR = TOOLS / "build_identity_mirror.py"
DIFF = TOOLS / "build_weread_minus_ima.py"
BACKFILL = TOOLS / "backfill_weread_gaps.py"
GATEWAY = TOOLS / "write_gateway.py"
VERIFY = TOOLS / "verify_pipeline.py"

KB = "kb-ticket35-test"
URL_A = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480101&idx=1&sn=aaa111"
URL_B = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480102&idx=1&sn=bbb222"
URL_C = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480103&idx=1&sn=ccc333"
URL_D = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480104&idx=1&sn=ddd444"
TOKEN_URL = "https://mp.weixin.qq.com/s/" + "A" * 60
SHORT_URL = "https://mp.weixin.qq.com/s/AbCdEf123"
INCOMPLETE_URL = "https://mp.weixin.qq.com/s?__biz=MzA1&mid=1"
OTHER_HOST = "https://example.com/s?__biz=MzA1&mid=1&idx=1"
REDIRECT_URL = "https://mp.weixin.qq.com/s?src=11&timestamp=1700000000&ver=1"
XIAOBAO_ID = "MP_WXS_3093589842"
XIAOBAO_AID = "R_XIAOBAO_1"

FAKE_CJS = r"""
const fs = require('fs');
const args = process.argv.slice(2);
const method = args[0];
const body = JSON.parse(args[1] || '{}');
const cfg = JSON.parse(fs.readFileSync(process.env.FAKE_IMA_CONFIG, 'utf8'));
if (!fs.existsSync(cfg.counter)) fs.writeFileSync(cfg.counter, '0');
const n = parseInt(fs.readFileSync(cfg.counter, 'utf8').trim() || '0', 10);
fs.writeFileSync(cfg.counter, String(n + 1));
const call = { method, body, index: n, ledger_statuses_at_call: [] };
if (cfg.ledger_watch && fs.existsSync(cfg.ledger_watch)) {
  const lines = fs.readFileSync(cfg.ledger_watch, 'utf8').split('\n').filter(Boolean);
  for (const line of lines) {
    try { call.ledger_statuses_at_call.push(JSON.parse(line).status); }
    catch (e) { call.ledger_statuses_at_call.push('corrupt'); }
  }
}
if (cfg.state_watch && fs.existsSync(cfg.state_watch)) {
  const text = fs.readFileSync(cfg.state_watch, 'utf8');
  call.state_has_url_at_call = cfg.watch_url ? text.includes(cfg.watch_url) : null;
}
fs.appendFileSync(cfg.log, JSON.stringify(call) + '\n');
let resp;
if (cfg.mode === 'rate_limit_always' || (cfg.mode === 'rate_limit_twice' && n < 2)) {
  resp = { code: 220021, msg: 'rate limited' };
} else if (method.endsWith('import_urls')) {
  const results = {};
  for (const u of (body.urls || [])) results[u] = { ret_code: 0, media_id: 'media-' + (n + 1) };
  resp = { code: 0, msg: '', data: { results } };
} else {
  resp = { code: 0, msg: '', data: {} };
}
process.stdout.write(JSON.stringify(resp) + '\n');
"""


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8", newline="\n")


def read_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_fake_api(tmp, mode="ok", ledger_watch=None, state_watch=None, watch_url=None):
    tmp = Path(tmp)
    cjs = tmp / "fake_ima_api.cjs"
    cjs.write_text(FAKE_CJS, encoding="utf-8")
    cfg = {"log": str(tmp / "fake_calls.jsonl"), "counter": str(tmp / "fake_counter.txt"),
           "mode": mode}
    if ledger_watch:
        cfg["ledger_watch"] = str(ledger_watch)
    if state_watch:
        cfg["state_watch"] = str(state_watch)
    if watch_url:
        cfg["watch_url"] = watch_url
    cfg_path = tmp / "fake_cfg.json"
    write_json(cfg_path, cfg)
    env = {"FAKE_IMA_CONFIG": str(cfg_path),
           "IMA_CLIENT_ID": "ticket35-client", "IMA_API_KEY": "ticket35-key"}
    return cjs, env, Path(cfg["log"])


def diff_seed(base, candidates, pending=None, identity=None, denom=None):
    d = Path(base) / "diff"
    d.mkdir(parents=True, exist_ok=True)
    write_jsonl(d / "weread_minus_ima_candidates.csv.jsonl", candidates)
    write_jsonl(d / "weread_pending.csv.jsonl", pending or [])
    write_jsonl(d / "weread_identity_incomplete.csv.jsonl", identity or [])
    write_jsonl(d / "denominator_unavailable.csv.jsonl", denom or [])
    write_json(d / "diff_report.json", {"schema_version": "weread-minus-ima/v1",
                                        "single_direction": "weread - IMA"})
    return d


def offline_status(path):
    write_json(path, {"schema_version": "weread-baseline/v1",
                      "enumeration_mode": "offline_fixture", "network_confirmed": False,
                      "unverifiable": "FIXTURE-DERIVED", "accounts": []})


def candidate(rid, url, title="标题", account="账号甲", reason="CANDIDATE_MISSING_TRIPLE_OK"):
    return {"review_id": rid, "account_id": "A1", "account_name": account,
            "title": title, "og_url": url, "triple_key": "",
            "hit_key": "", "disposition": "candidate", "reason_code": reason}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()
        self.assertFalse(self.base.exists(), "temp dir must be cleaned up")


class TestConfigRoster(_Base):
    """31 账号名单来自手动维护配置；加号减号不改代码。"""

    def _roster(self, n):
        names = [f"账号{i:02d}" for i in range(1, n + 1)]
        names[-1] = "示例号01"
        mapping = {name: f"MP_WXS_{1000 + i}" for i, name in enumerate(names)}
        return names, mapping

    def _make_inputs(self, n):
        names, mapping = self._roster(n)
        cfg = self.base / "config.json"
        write_json(cfg, {"accounts": [{"name": name, "wechat_id": ""} for name in names],
                         "knowledge_base": {"kb_id": KB, "kb_name": "fixture"}})
        amap = self.base / "account_map.json"
        write_json(amap, mapping)
        pages = {}
        for name in names:
            pages[mapping[name]] = [
                {"rows": [{"aid": f"aid_{name}", "title": name, "url": ""}], "group_count": 1},
                {"rows": [], "group_count": 0},
            ]
        fixture = self.base / "fixture.json"
        write_json(fixture, {"accounts": [], "sessions": 1, "pages": pages})
        return cfg, amap, fixture, names, mapping

    def test_config_roster_drives_count_add_remove_without_code_change(self):
        cfg, amap, fixture, names, mapping = self._make_inputs(31)
        out = self.base / "weread31"
        proc = run(ENUM, "--accounts-config", cfg, "--account-map", amap,
                   "--fixture", fixture, "--out-dir", out)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status = json.loads((out / "account_status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["counts"]["total"], 31)
        self.assertEqual(status["account_count"], 31)
        self.assertTrue(status["accounts_source"].startswith("config:"))
        self.assertEqual(status["enumeration_mode"], "offline_fixture")
        self.assertFalse(status["network_confirmed"])
        self.assertTrue(status["unverifiable"])
        self.assertEqual({a["account_name"] for a in status["accounts"]}, set(names))
        baseline = read_jsonl(out / "weread_baseline.jsonl")
        self.assertEqual({b["review_id"] for b in baseline},
                         {f"aid_{name}" for name in names})

        # Remove one entry from the config only -> count becomes 30.
        kept = names[:-1]
        write_json(cfg, {"accounts": [{"name": name} for name in kept]})
        out2 = self.base / "weread30"
        proc2 = run(ENUM, "--accounts-config", cfg, "--account-map", amap,
                    "--fixture", fixture, "--out-dir", out2)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        status2 = json.loads((out2 / "account_status.json").read_text(encoding="utf-8"))
        self.assertEqual(status2["counts"]["total"], 30)
        self.assertEqual(status2["account_count"], 30)
        self.assertNotIn("示例号01", {a["account_name"] for a in status2["accounts"]})

    def test_unmapped_and_empty_roster_fail_closed(self):
        cfg = self.base / "cfg_bad.json"
        amap = self.base / "map_partial.json"
        write_json(amap, {"甲": "MP_WXS_1"})
        fixture = self.base / "fixture_empty.json"
        write_json(fixture, {"pages": {}})
        write_json(cfg, {"accounts": [{"name": "甲"}, {"name": "未映射"}]})
        proc = run(ENUM, "--accounts-config", cfg, "--account-map", amap,
                   "--fixture", fixture, "--out-dir", self.base / "out_bad")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("ACCOUNT_UNMAPPED:未映射", proc.stderr)

        write_json(cfg, {"accounts": []})
        proc2 = run(ENUM, "--accounts-config", cfg, "--account-map", amap,
                    "--fixture", fixture, "--out-dir", self.base / "out_empty")
        self.assertEqual(proc2.returncode, 2, proc2.stdout + proc2.stderr)
        self.assertIn("NO_ACCOUNTS", proc2.stderr)

    def test_mp_wxs_id_field_and_online_name_resolution_seam(self):
        cfg = self.base / "cfg_inline.json"
        write_json(cfg, {"accounts": [{"name": "甲", "mp_wxs_id": "MP_WXS_900"}]})
        fixture = self.base / "fixture_inline.json"
        write_json(fixture, {"pages": {"MP_WXS_900": [
            {"rows": [], "group_count": 0}]}})
        out = self.base / "out_inline"
        proc = run(ENUM, "--accounts-config", cfg, "--fixture", fixture, "--out-dir", out)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status = json.loads((out / "account_status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["accounts"][0]["account_id"], "MP_WXS_900")
        self.assertEqual(status["account_id_source"], "config")

        # Online name -> id resolution via get_accounts() shape (no network here).
        spec = importlib.util.spec_from_file_location("t35_enum", ENUM)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        resolved = module.resolve_config_accounts(
            {"accounts": [{"name": "甲"}, {"name": "乙"}]},
            None, [{"id": "MP_WXS_1", "name": "甲"}, {"id": "MP_WXS_2", "name": "乙"}])
        self.assertEqual(resolved, [{"id": "MP_WXS_1", "name": "甲"},
                                    {"id": "MP_WXS_2", "name": "乙"}])


class TestResidualFixture(_Base):
    """历史残余「示例号01」1 篇：同一路径找出并补齐且幂等。"""

    def _build_pipeline(self):
        cfg = self.base / "config.json"
        write_json(cfg, {"accounts": [{"name": "示例号01", "mp_wxs_id": XIAOBAO_ID}],
                         "knowledge_base": {"kb_id": KB}})
        fixture = self.base / "fixture.json"
        write_json(fixture, {"sessions": 1, "pages": {XIAOBAO_ID: [
            {"rows": [{"aid": XIAOBAO_AID, "title": "示例号01那1篇", "url": ""}],
             "group_count": 1},
            {"rows": [], "group_count": 0}]}})
        weread = self.base / "weread"
        proc = run(ENUM, "--accounts-config", cfg, "--fixture", fixture, "--out-dir", weread)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        resolutions = self.base / "og.jsonl"
        write_jsonl(resolutions, [{"review_id": XIAOBAO_AID, "og_url": URL_A,
                                   "status": "resolved"}])
        snapshot = self.base / "ima.jsonl"
        write_jsonl(snapshot, [])
        state = self.base / "state.json"
        write_json(state, {"imported": {}, "marker": "keep"})
        mirror = self.base / "mirror.jsonl"
        proc = run(MIRROR, "--weread-export", weread / "exports",
                   "--ima-snapshot", snapshot, "--state", state,
                   "--og-resolutions", resolutions, "--out", mirror,
                   "--report", self.base / "mirror_report.json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        diff = self.base / "diff"
        proc = run(DIFF, "--baseline", weread / "weread_baseline.jsonl",
                   "--account-status", weread / "account_status.json",
                   "--identity-mirror", mirror, "--ima-snapshot", snapshot,
                   "--out-dir", diff)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        cands = read_jsonl(diff / "weread_minus_ima_candidates.csv.jsonl")
        self.assertEqual([r["review_id"] for r in cands], [XIAOBAO_AID])
        self.assertEqual(cands[0]["og_url"], URL_A)
        return {"cfg": cfg, "fixture": fixture, "weread": weread, "resolutions": resolutions,
                "snapshot": snapshot, "state": state, "mirror": mirror, "diff": diff}

    def test_residual_found_filled_idempotent_and_inputs_readonly(self):
        p = self._build_pipeline()
        state, diff = p["state"], p["diff"]
        protected = [diff / "weread_minus_ima_candidates.csv.jsonl",
                     diff / "diff_report.json", p["cfg"], p["fixture"],
                     p["resolutions"], p["snapshot"], p["mirror"],
                     p["weread"] / "account_status.json"]
        before = {f: digest(f) for f in protected}
        state_before = digest(state)

        ledger = self.base / "ledger"
        cjs, env, log = make_fake_api(
            self.base, "ok", ledger_watch=ledger / "url_ledger.jsonl",
            state_watch=state, watch_url="mid=2247480101")
        report = self.base / "report.json"
        todo = self.base / "todo.jsonl"
        cmd = [BACKFILL, "--diff-dir", diff, "--account-status",
               p["weread"] / "account_status.json", "--state", state,
               "--ledger-dir", ledger, "--api-cjs", cjs, "--kb-id", KB,
               "--actor", "ticket35", "--report", report, "--pending-todo", todo]

        proc = run(*cmd, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls = read_jsonl(log)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"].split("/")[-1], "import_urls")
        self.assertEqual(calls[0]["body"]["urls"], [URL_A])
        # Ledger-first: intent row existed and state untouched at IMA call time.
        self.assertEqual(calls[0]["ledger_statuses_at_call"], ["intent"])
        self.assertFalse(calls[0]["state_has_url_at_call"])

        ledger_rows = read_jsonl(ledger / "url_ledger.jsonl")
        self.assertEqual([r["status"] for r in ledger_rows], ["intent", "ok"])
        self.assertEqual([r["op_id"] for r in ledger_rows][0],
                         [r["op_id"] for r in ledger_rows][1])
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["imported"][URL_A]["review_id"],
                         XIAOBAO_AID)
        body = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(body["counts"]["written_ok"], 1)
        self.assertEqual(body["counts"]["candidates_total"], 1)
        self.assertEqual(body["accounting"]["unaccounted"], 0)
        self.assertTrue(body["invariants"]["accounting_unaccounted_is_zero"])
        self.assertTrue(body["invariants"]["written_all_have_parsed_triple"])
        self.assertTrue(body["offline_fixture"])
        self.assertTrue(body["fixture_derived"])
        self.assertFalse(body["network_confirmed"])
        self.assertNotIn("live_network", json.dumps(body, ensure_ascii=False))
        self.assertTrue(body["unverifiable"])
        self.assertEqual(read_jsonl(todo), [])
        self.assertFalse((ledger / "pending_urls.jsonl").exists())
        self.assertNotEqual(digest(state), state_before)
        for f, h in before.items():
            self.assertEqual(digest(f), h, f)

        # Repeat run: gateway dedup -> already_done, no second IMA write.
        proc2 = run(*cmd, env=env)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(len(read_jsonl(log)), 1)
        body2 = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(body2["counts"]["already_done"], 1)
        self.assertEqual(body2["counts"]["written_ok"], 0)
        self.assertEqual(body2["calls_made"], 0)
        self.assertEqual(sum(1 for r in read_jsonl(ledger / "url_ledger.jsonl")
                             if r["status"] == "ok"), 1)


class TestBackfillGates(_Base):
    def _seed_status(self):
        status = self.base / "account_status.json"
        offline_status(status)
        return status

    def test_token_short_and_pending_never_written_to_ima(self):
        status = self._seed_status()
        state = self.base / "state.json"
        write_json(state, {"imported": {}, "marker": "keep"})
        cands = [
            candidate("r_ok", URL_A),
            candidate("r_token", TOKEN_URL),
            candidate("r_short", SHORT_URL),
            candidate("r_incomplete", INCOMPLETE_URL),
            candidate("r_redirect", REDIRECT_URL),
            candidate("r_other", OTHER_HOST),
        ]
        pending = [{"review_id": "r_no_og", "account_id": "A1", "og_url": None,
                    "disposition": "pending", "reason_code": "PENDING_OG_no_og"}]
        ident = [{"review_id": "r_ident", "account_id": "A1", "og_url": INCOMPLETE_URL,
                  "disposition": "identity_incomplete",
                  "reason_code": "IDENTITY_INCOMPLETE_TRIPLE"}]
        diff = diff_seed(self.base, cands, pending, ident)
        ledger = self.base / "ledger"
        cjs, env, log = make_fake_api(self.base, "ok")
        report = self.base / "report.json"
        todo = self.base / "todo.jsonl"
        proc = run(BACKFILL, "--diff-dir", diff, "--account-status", status,
                   "--state", state, "--ledger-dir", ledger, "--api-cjs", cjs,
                   "--kb-id", KB, "--report", report, "--pending-todo", todo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(read_jsonl(log)), 1)
        self.assertEqual(read_jsonl(log)[0]["body"]["urls"], [URL_A])
        imported = json.loads(state.read_text(encoding="utf-8"))["imported"]
        self.assertEqual(set(imported), {URL_A})

        pend_rows = read_jsonl(ledger / "pending_urls.jsonl")
        codes = {r["reason_code"] for r in pend_rows}
        self.assertIn("REJECT_TOKEN_LINK", codes)
        self.assertIn("REJECT_SHORT_LINK", codes)
        self.assertIn("OG_URL_NOT_WECHAT_ARTICLE", codes)
        self.assertIn("TRIPLE_INCOMPLETE", codes)
        self.assertIn("OG_URL_MISSING", codes)
        todo_rows = read_jsonl(todo)
        self.assertEqual({r["review_id"] for r in todo_rows},
                         {"r_token", "r_short", "r_incomplete", "r_redirect", "r_other",
                          "r_no_og", "r_ident"})
        body = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(body["counts"]["written_ok"], 1)
        self.assertEqual(body["counts"]["rejected_pending"], 5)
        self.assertEqual(body["counts"]["pending_from_diff"], 2)
        self.assertEqual(body["accounting"]["unaccounted"], 0)
        self.assertTrue(body["invariants"]["written_all_have_parsed_triple"])
        self.assertFalse(body["network_confirmed"])

    def test_budget_cap_stops_cleanly(self):
        status = self._seed_status()
        state = self.base / "state.json"
        write_json(state, {"imported": {}})
        diff = diff_seed(self.base, [candidate("r1", URL_A), candidate("r2", URL_B),
                                     candidate("r3", URL_C)])
        ledger = self.base / "ledger"
        cjs, env, log = make_fake_api(self.base, "ok")
        report = self.base / "report.json"
        proc = run(BACKFILL, "--diff-dir", diff, "--account-status", status,
                   "--state", state, "--ledger-dir", ledger, "--api-cjs", cjs,
                   "--kb-id", KB, "--budget", "1", "--report", report, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(read_jsonl(log)), 1)
        body = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(body["stopped"], "budget")
        self.assertEqual(body["counts"]["written_ok"], 1)
        self.assertEqual(body["counts"]["budget_stopped"], 1)
        # 1 written + 1 budget_stopped + 1 remaining skipped = 3 candidates.
        self.assertEqual(body["counts"]["skipped"], 1)
        self.assertEqual(body["counts"]["written_ok"] + body["counts"]["budget_stopped"] +
                         body["counts"]["skipped"], body["counts"]["candidates_total"])
        self.assertEqual(body["accounting"]["unaccounted"], 0)

    def test_official_rate_limit_bounded_backoff(self):
        status = self._seed_status()
        state = self.base / "state.json"
        write_json(state, {"imported": {}})
        diff = diff_seed(self.base, [candidate("r1", URL_A), candidate("r2", URL_B)])
        ledger = self.base / "ledger"
        cjs, env, log = make_fake_api(self.base, "rate_limit_always")
        report = self.base / "report.json"
        proc = run(BACKFILL, "--diff-dir", diff, "--account-status", status,
                   "--state", state, "--ledger-dir", ledger, "--api-cjs", cjs,
                   "--kb-id", KB, "--max-retries", "1", "--backoff-base", "0.01",
                   "--report", report, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(read_jsonl(log)), 2)  # 1 initial + 1 bounded retry
        body = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(body["stopped"], "rate_limit")
        self.assertIn("RATE_LIMIT_RETRY_EXHAUSTED", body["reason_codes"])
        self.assertEqual([r["status"] for r in read_jsonl(ledger / "url_ledger.jsonl")],
                         ["intent", "fail"])
        self.assertEqual(body["accounting"]["unaccounted"], 0)

    def test_dry_run_writes_nothing(self):
        status = self._seed_status()
        state = self.base / "state.json"
        write_json(state, {"imported": {}, "marker": "keep"})
        before = digest(state)
        diff = diff_seed(self.base, [candidate("r1", URL_A), candidate("r_bad", TOKEN_URL)])
        ledger = self.base / "ledger"
        cjs, env, log = make_fake_api(self.base, "ok")
        report = self.base / "report.json"
        proc = run(BACKFILL, "--diff-dir", diff, "--account-status", status,
                   "--state", state, "--ledger-dir", ledger, "--api-cjs", cjs,
                   "--kb-id", KB, "--dry-run", "--report", report, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(read_jsonl(log), [])
        self.assertEqual(digest(state), before)
        self.assertFalse((ledger / "url_ledger.jsonl").exists())
        self.assertFalse((ledger / "pending_urls.jsonl").exists())


class TestIntentionalExclusions(_Base):
    """用户有意清理的条目不重新补回；对账事实不被改写，仅写入门前跳过。"""

    def _ex_csv(self, biz="MzA1MjM0", mid="2247480101", idx="1", sn="aaa111"):
        p = self.base / "exclusions.csv"
        p.write_text("biz,mid,idx,sn,title,reason,confirmed_at,confirmed_by\n"
                     f"{biz},{mid},{idx},{sn},甲,USER_INTENTIONAL_CLEANUP,2026-12-23,user\n",
                     encoding="utf-8")
        return p

    def test_excluded_candidate_and_pending_never_reach_gateway(self):
        status = self.base / "status.json"
        offline_status(status)
        state = self.base / "state.json"
        write_json(state, {"imported": {}, "marker": "keep"})
        url_same_triple_other_sn = URL_A.replace("sn=aaa111", "sn=zzz999")
        cands = [candidate("r_ex", URL_A), candidate("r_keep", URL_B),
                 candidate("r_other_sn", url_same_triple_other_sn)]
        pending = [{"review_id": "r_ex_pending", "account_id": "A1", "og_url": URL_A,
                    "disposition": "pending", "reason_code": "PENDING_OG_no_og"}]
        ident = [{"review_id": "r_ex_ident", "account_id": "A1", "og_url": URL_A,
                  "disposition": "identity_incomplete", "reason_code": "TRIPLE_INCOMPLETE"}]
        diff = diff_seed(self.base, cands, pending, ident)
        ex = self._ex_csv()
        ledger = self.base / "ledger"
        cjs, env, log = make_fake_api(self.base, "ok")
        report = self.base / "report.json"
        proc = run(BACKFILL, "--diff-dir", diff, "--account-status", status,
                   "--state", state, "--ledger-dir", ledger, "--api-cjs", cjs,
                   "--kb-id", KB, "--exclude-list", ex, "--report", report, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        body = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(body["counts"]["excluded_intentional"], 3)
        self.assertEqual(body["counts"]["written_ok"], 2)
        self.assertEqual(body["exclusions"]["listed"], 1)
        self.assertEqual(body["exclusions"]["excluded_count"], 3)
        self.assertTrue(body["invariants"]["excluded_never_reached_gateway"])
        self.assertEqual({r["review_id"] for r in body["exclusions"]["excluded_items"]},
                         {"r_ex", "r_ex_pending", "r_ex_ident"})
        calls = read_jsonl(log)
        called_urls = {u for c in calls for u in (c["body"].get("urls") or [])}
        self.assertEqual(called_urls, {URL_B, url_same_triple_other_sn})
        self.assertNotIn(URL_A, called_urls)
        self.assertEqual(set(json.loads(state.read_text(encoding="utf-8"))["imported"]),
                         {URL_B, url_same_triple_other_sn})
        ledger_path = ledger / "url_ledger.jsonl"
        ledger_rids = {json.loads(l).get("review_id")
                       for l in ledger_path.read_text(encoding="utf-8").splitlines()
                       if l.strip()} if ledger_path.exists() else set()
        self.assertFalse({"r_ex", "r_ex_pending", "r_ex_ident"} & ledger_rids)
        self.assertEqual(body["accounting"]["unaccounted"], 0)

    def test_explicit_missing_exclude_list_fail_closed(self):
        status = self.base / "status.json"
        offline_status(status)
        state = self.base / "state.json"
        write_json(state, {"imported": {}})
        diff = diff_seed(self.base, [candidate("r1", URL_A)])
        cjs, env, _log = make_fake_api(self.base, "ok")
        proc = run(BACKFILL, "--diff-dir", diff, "--account-status", status,
                   "--state", state, "--ledger-dir", self.base / "ledger",
                   "--api-cjs", cjs, "--kb-id", KB,
                   "--exclude-list", self.base / "missing.csv",
                   "--report", self.base / "report.json", env=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("EXCLUDE_LIST_MISSING", proc.stderr)


class TestFullChainAndDenominator(_Base):
    """复用 spec28 管线：单向差集原因码/命中键与分母不可得单列。"""

    def test_pipeline_single_direction_reason_codes_denominator_and_backfill(self):
        cfg = self.base / "config.json"
        write_json(cfg, {"accounts": [{"name": "账号甲", "mp_wxs_id": "MP_WXS_A1"},
                                      {"name": "账号乙", "mp_wxs_id": "MP_WXS_A2"},
                                      {"name": "账号丙", "mp_wxs_id": "MP_WXS_A3"}]})
        fixture = self.base / "fixture.json"
        write_json(fixture, {"sessions": 1, "pages": {
            "MP_WXS_A1": [
                {"rows": [{"aid": "r1", "title": "命中三元组", "url": ""},
                          {"aid": "r2", "title": "缺口", "url": ""},
                          {"aid": "r3", "title": "无og", "url": ""}], "group_count": 3},
                {"rows": [], "group_count": 0}],
            "MP_WXS_A2": [{"err": "errcode_-2012"}],
            "MP_WXS_A3": [{"err": "http_401"}],
        }})
        weread = self.base / "weread"
        proc = run(ENUM, "--accounts-config", cfg, "--fixture", fixture,
                   "--out-dir", weread)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        acc_status = json.loads((weread / "account_status.json").read_text(encoding="utf-8"))
        self.assertEqual(acc_status["counts"]["denominator_unavailable"], 2)

        resolutions = self.base / "og.jsonl"
        write_jsonl(resolutions, [
            {"review_id": "r1", "og_url": URL_A, "status": "resolved"},
            {"review_id": "r2", "og_url": URL_B, "status": "resolved"},
            {"review_id": "r3", "status": "pending", "error_type": "no_og"},
        ])
        snapshot = self.base / "ima.jsonl"
        write_jsonl(snapshot, [
            {"media_id": "m1", "url_info": {"url": URL_A}},
            {"media_id": "mIMA", "url_info": {"url": URL_D}},  # IMA-only, no baseline
        ])
        state = self.base / "state.json"
        write_json(state, {"imported": {}})
        mirror = self.base / "mirror.jsonl"
        proc = run(MIRROR, "--weread-export", weread / "exports",
                   "--ima-snapshot", snapshot, "--state", state,
                   "--og-resolutions", resolutions, "--out", mirror,
                   "--report", self.base / "mirror_report.json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        diff = self.base / "diff"
        proc = run(DIFF, "--baseline", weread / "weread_baseline.jsonl",
                   "--account-status", weread / "account_status.json",
                   "--identity-mirror", mirror, "--ima-snapshot", snapshot,
                   "--pending-ledger", resolutions, "--out-dir", diff)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        cands = read_jsonl(diff / "weread_minus_ima_candidates.csv.jsonl")
        skips = read_jsonl(diff / "weread_ima_skips.csv.jsonl")
        pend = read_jsonl(diff / "weread_pending.csv.jsonl")
        den = read_jsonl(diff / "denominator_unavailable.csv.jsonl")
        self.assertEqual([r["review_id"] for r in cands], ["r2"])
        self.assertEqual(cands[0]["reason_code"], "CANDIDATE_MISSING_TRIPLE_OK")
        self.assertEqual([r["review_id"] for r in skips], ["r1"])
        self.assertEqual(skips[0]["hit_key"], "TRIPLE:MzA1MjM0|2247480101|1")
        self.assertEqual([r["review_id"] for r in pend], ["r3"])
        self.assertTrue(pend[0]["reason_code"].startswith("PENDING_OG_"))
        den_ids = {r["review_id"] for r in den}
        self.assertIn("ACCOUNT:MP_WXS_A2", den_ids)
        self.assertIn("ACCOUNT:MP_WXS_A3", den_ids)
        self.assertTrue(any(r["reason_code"] == "DENOMINATOR_denominator_unavailable_-2012"
                            for r in den))
        self.assertTrue(any(r["reason_code"] == "DENOMINATOR_denominator_unavailable_401"
                            for r in den))
        all_rows = cands + skips + pend + den
        self.assertNotIn("mIMA", {r["review_id"] for r in all_rows})
        diff_rids = {r["review_id"] for r in cands + skips + pend}
        self.assertNotIn("rD", diff_rids)
        self.assertNotIn("rE", diff_rids)
        dreport = json.loads((diff / "diff_report.json").read_text(encoding="utf-8"))
        self.assertEqual(dreport["counts"]["denominator_in_diff"], 0)
        self.assertEqual(dreport["counts"]["denominator_unavailable_accounts"], 2)
        self.assertTrue(dreport["invariants"]["denominator_excluded"])

        ledger = self.base / "ledger"
        cjs, env, log = make_fake_api(self.base, "ok")
        report = self.base / "report.json"
        proc = run(BACKFILL, "--diff-dir", diff, "--account-status",
                   weread / "account_status.json", "--state", state,
                   "--ledger-dir", ledger, "--api-cjs", cjs, "--kb-id", KB,
                   "--report", report, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        body = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual({r["review_id"] for r in body["denominator_unavailable"]},
                         {"ACCOUNT:MP_WXS_A2", "ACCOUNT:MP_WXS_A3"})
        self.assertTrue(body["invariants"]["denominator_not_in_candidate_set"])
        self.assertNotIn("rD", {r["review_id"] for r in body["results"]})
        self.assertNotIn("rE", {r["review_id"] for r in body["results"]})
        self.assertEqual(len(read_jsonl(log)), 1)
        self.assertEqual(body["accounting"]["unaccounted"], 0)


class TestGates(_Base):
    def test_offline_gates_and_gateway_selftest(self):
        off = run(VERIFY, "--offline")
        self.assertEqual(off.returncode, 0, off.stdout + off.stderr)
        self.assertIn("FAIL=0", off.stdout)
        st = run(VERIFY, "--self-test")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIn("SELFTEST PASS", st.stdout)
        gwst = run(GATEWAY, "--self-test")
        self.assertEqual(gwst.returncode, 0, gwst.stdout + gwst.stderr)
        self.assertIn("SELFTEST PASS", gwst.stdout)
        self.assertNotIn("[FAIL]", gwst.stdout)


if __name__ == "__main__":
    unittest.main()
