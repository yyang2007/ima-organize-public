#!/usr/bin/env python3
"""统一日任务阶段 0.0（#49）离线故障注入回归测试。

全程使用系统 temp 与注入的 HTTP/gateway/clock，不联网、不写真实 state /
url_ledger / config / 自动化 prompt / 凭据。锁定以下口径：
- 书架订阅与既有订阅配置单向差集，只增不删；排除名单按号生效
- 唯一写入口：run_bounded_slice / run_slice_continuation -> WriteGateway
- 显式运行态 --inventory-keys / --state / --ledger-dir / --config；无写死库 ID
- PAUSED / dry-run 试跑不写真实状态，防空转 UNVERIFIED
- -2012 经 weread_auth 双源写回，连续失败熔断并写运行报告，exception_policy 口径一致
"""
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import exception_policy as ep  # noqa: E402
import weread_auth as wa  # noqa: E402
import weread_bounded_slice as bs  # noqa: E402
import weread_slice_runner as sr  # noqa: E402
import weread_stage0 as s0  # noqa: E402
import write_gateway as gw  # noqa: E402

KB_ID = "ima_kb_" + "TESTFAKE"
BODY = "公开正文内容足够长，用于测试阶段 0.0 判重、网关入库与台账会计不变量。" * 12


def og_for(mid, idx):
    suffix = str(abs(hash(mid)) % 900000 + 100000)
    return (f"https://mp.weixin.qq.com/s?__biz=MzA1MjM0{suffix}&mid=224748{idx:04d}"
            f"&idx=1&sn=sn{suffix}{idx:04d}")


class FakeResp:
    def __init__(self, text="", status_code=200, headers=None):
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}


def html_with(og, body):
    tag = f'<meta property="og:url" content="{og}">' if og else ""
    return f"<html><head>{tag}</head><body>{body}</body></html>"


class Stage0Fixture:
    def __init__(self, tmp, *, new_mps=None, known_mps=None, articles_per_mp=2):
        self.tmp = Path(tmp)
        self.known_mps = known_mps or [("MP_WXS_9000000001", "Known A")]
        self.new_mps = list(new_mps) if new_mps is not None else [
            ("MP_WXS_1110000001", "New A"),
            ("MP_WXS_2220000002", "New B"),
        ]
        self.articles_per_mp = articles_per_mp
        self.config = self.tmp / "config.json"
        self.db = self.tmp / "db.db"
        self.state = self.tmp / "state.json"
        self.ledger = self.tmp / "ledger"
        self.inventory_keys = self.tmp / "ima_inventory_keys.jsonl"
        self.exclude_config = self.tmp / "exclude.json"
        self.articles = self.tmp / "articles.jsonl"
        self.shelf_json = self.tmp / "shelf.json"
        self.feeds_json = self.tmp / "feeds.json"
        self.run_dir = self.tmp / "run"
        self.report = self.run_dir / "stage0_0" / "stage0_report.json"
        self.ledger.mkdir(parents=True, exist_ok=True)
        self.ima_calls = []
        self.http_calls = []
        self.sync_calls = []

        self.config.write_text(json.dumps({
            "knowledge_base": {"kb_id": KB_ID},
            "accounts": [{"name": name, "wechat_id": ""} for _mid, name in self.known_mps],
            "subscription_configs": [str(self.config)],
        }, ensure_ascii=False), encoding="utf-8")
        self.exclude_config.write_text(json.dumps({"exclude": []}, ensure_ascii=False),
                                       encoding="utf-8")
        self.state.write_text(json.dumps({"imported": {}, "marker": "keep"}, ensure_ascii=False),
                              encoding="utf-8")
        self.inventory_keys.write_text("", encoding="utf-8")
        con = sqlite3.connect(str(self.db))
        try:
            con.execute("create table feeds (id text primary key, mp_name text)")
            con.executemany("insert into feeds values (?, ?)", self.known_mps)
            con.execute("create table articles (id text, mp_id text, title text, url text, "
                        "status integer, has_content integer, publish_time integer)")
            for mid, _name in self.new_mps:
                for i in range(1, articles_per_mp + 1):
                    con.execute("insert into articles values (?, ?, ?, ?, ?, ?, ?)",
                                (f"{mid}_WR{i:04d}_TRUNCATED", mid, f"{mid}-T{i}",
                                 "", 1, 0, 1700000000 + i))
            con.commit()
        finally:
            con.close()
        self.feeds_json.write_text(json.dumps([mid for mid, _ in self.known_mps]),
                                   encoding="utf-8")
        self.shelf_json.write_text(json.dumps({"books": [
            {"bookId": mid, "title": name} for mid, name in self.known_mps + self.new_mps
        ]}), encoding="utf-8")
        self.articles.write_text("".join(
            json.dumps({
                "mp_id": mid, "mp_name": name,
                "articles": [{"aid": f"{mid}_WR{i:04d}", "title": f"{mid}-T{i}", "link": ""}
                             for i in range(1, articles_per_mp + 1)],
            }, ensure_ascii=False) + "\n"
            for mid, name in self.new_mps), encoding="utf-8")

    def db_rows(self, mid):
        return [{"id": f"{mid}_WR{i:04d}_TRUNCATED", "mp_id": mid,
                 "title": f"{mid}-T{i}", "url": "", "status": 1,
                 "has_content": 0, "publish_time": 1700000000 + i}
                for i in range(1, self.articles_per_mp + 1)]

    def snapshot_real(self):
        return {
            "state": self.state.read_bytes(),
            "config": self.config.read_bytes(),
            "ledger": (self.ledger / "url_ledger.jsonl").read_bytes()
            if (self.ledger / "url_ledger.jsonl").is_file() else b"",
        }

    def http_get(self, *, skey_expired=False):
        def fetch(url, params=None, headers=None, timeout=None, **kwargs):
            self.http_calls.append((url, dict(params or {}), dict(headers or {})))
            if skey_expired:
                return FakeResp('{"errCode": -2012, "errMsg": "登录超时"}')
            if url.endswith("/web/shelf/sync"):
                books = [{"bookId": mid, "title": name}
                         for mid, name in self.known_mps + self.new_mps]
                return FakeResp(json.dumps({"books": books}))
            rid = str((params or {}).get("reviewId") or "")
            mid, idx = rid.rsplit("_WR", 1)
            return FakeResp(html_with(og_for(mid, int(idx)), BODY))
        return fetch

    def gateway_factory(self, **kwargs):
        captured = {}
        def factory():
            def ima_call(method, body):
                self.ima_calls.append((method, body))
                url = body["urls"][0]
                return {"code": 0, "data": {"results": {
                    url: {"ret_code": 0, "media_id": "media-" + str(len(self.ima_calls))}}}}
            g = gw.WriteGateway(
                ima_call=ima_call, state_path=self.state, ledger_dir=self.ledger,
                inventory_keys=self.inventory_keys, api_cjs=None, kb_id=KB_ID,
                actor="test_stage0", channel_prefix="weread_bounded_slice",
                sleep_fn=lambda _: None, dry_run=False,
            )
            captured["gateway"] = g
            return g
        factory.captured = captured
        return factory

    def credential_sync(self, new_skey, session_path, lic_path):
        self.sync_calls.append(("sync_dual_source_skey", new_skey, str(session_path),
                                str(lic_path)))
        return {"consistent": True, "session": new_skey, "lic": new_skey}


def read_jsonl(path):
    p = Path(path)
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class TestDiscoveryReadOnly(unittest.TestCase):
    def test_one_directional_diff_no_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            before_cfg = fx.config.read_bytes()
            con = sqlite3.connect(str(fx.db))
            feeds_before = con.execute("select id, mp_name from feeds").fetchall()
            con.close()
            disc = s0.discover_stage0_new_accounts(
                config=fx.config, shelf_json=fx.shelf_json, feeds_json=fx.feeds_json,
                exclude_config=fx.exclude_config,
            )
            self.assertEqual(disc["status"], "OK", disc)
            self.assertTrue(disc["one_directional"])
            self.assertEqual([a["mp_id"] for a in disc["new_accounts"]],
                             [mid for mid, _ in fx.new_mps])
            self.assertEqual(disc["shelf_total"], len(fx.known_mps) + len(fx.new_mps))
            self.assertEqual(disc["feeds_total"], len(fx.known_mps))
            self.assertEqual(disc["config_only"], [])
            self.assertEqual(disc["kb_id"], KB_ID)
            self.assertEqual(disc["unaccounted"], 0)
            self.assertFalse(disc["network_confirmed"])
            self.assertEqual(fx.config.read_bytes(), before_cfg)
            con = sqlite3.connect(str(fx.db))
            self.assertEqual(con.execute("select id, mp_name from feeds").fetchall(),
                             feeds_before)
            con.close()

    def test_exclude_config_by_id_and_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            fx.exclude_config.write_text(json.dumps({"exclude": [
                fx.new_mps[0][0], {"name": fx.new_mps[1][1]},
            ]}, ensure_ascii=False), encoding="utf-8")
            disc = s0.discover_stage0_new_accounts(
                config=fx.config, shelf_json=fx.shelf_json, feeds_json=fx.feeds_json,
                exclude_config=fx.exclude_config,
            )
            self.assertEqual(disc["new_accounts"], [])
            self.assertEqual(len(disc["excluded"]), 2)
            self.assertTrue(all(e["reason"] == "EXCLUDE_LIST_MATCH" for e in disc["excluded"]))

    def test_shelf_http_uses_weread_headers_and_flags_2012(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            disc = s0.discover_stage0_new_accounts(
                config=fx.config, http_get=fx.http_get(), cookie="wr_skey=REDACTED",
                exclude_config=fx.exclude_config,
            )
            self.assertEqual(disc["status"], "OK")
            url, params, headers = fx.http_calls[0]
            self.assertTrue(url.startswith(wa.BASE_URL + "/web/shelf/sync"))
            self.assertEqual(params.get("userVid"), "")
            wa.assert_complete_headers(headers)
            self.assertEqual(headers["Cookie"], "wr_skey=REDACTED")
            disc2 = s0.discover_stage0_new_accounts(
                config=fx.config, http_get=fx.http_get(skey_expired=True),
                cookie="wr_skey=REDACTED", exclude_config=fx.exclude_config,
            )
            self.assertEqual(disc2["status"], "CIRCUIT_BREAK")
            self.assertIn("CREDENTIAL_EXPIRED", disc2["reason_codes"])
            self.assertTrue(disc2["credential_manual_update_required"])
            self.assertNotIn("REDACTED", json.dumps(disc2))

    def test_no_input_is_unverified_not_green(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            disc = s0.discover_stage0_new_accounts(config=fx.config)
            self.assertEqual(disc["status"], "UNVERIFIED")
            self.assertEqual(disc["new_accounts"], [])


class TestIncrementalWrite(unittest.TestCase):
    def test_reuses_gateway_only_and_runtime_inventory_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            spy = {"calls": []}
            original = sr.run_slice_continuation

            def spy_runner(*args, **kwargs):
                spy["calls"].append(kwargs)
                return original(*args, **kwargs)

            factory = fx.gateway_factory()
            kwargs = dict(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows,
                gateway_factory=factory, run_dir=fx.run_dir,
                report=fx.report, slice_runner=spy_runner,
            )
            rep = s0.run_stage0_incremental(**kwargs)
            self.assertEqual(rep["status"], "OK", rep)
            self.assertEqual(len(spy["calls"]), 1)
            self.assertFalse(spy["calls"][0]["dry_run"])
            self.assertEqual(spy["calls"][0]["inventory_keys"], fx.inventory_keys)
            self.assertEqual(spy["calls"][0]["state"], fx.state)
            self.assertEqual(spy["calls"][0]["ledger_dir"], fx.ledger)
            self.assertEqual(factory.captured["gateway"].inventory_keys,
                             fx.inventory_keys)
            self.assertEqual(factory.captured["gateway"].kb_id, KB_ID)
            self.assertEqual(len(fx.ima_calls), len(fx.new_mps) * fx.articles_per_mp)
            imported = json.loads(fx.state.read_text(encoding="utf-8"))["imported"]
            self.assertEqual(len(imported), len(fx.ima_calls))
            acc = gw.compute_accounting(fx.ledger / "url_ledger.jsonl")
            self.assertEqual(acc["unaccounted"], 0)
            self.assertEqual(acc["orphans"], 0)
            src = (ROOT / "scripts" / "tools" / "weread_stage0.py").read_text(encoding="utf-8")
            self.assertNotIn("import_urls", src)
            self.assertNotIn("D:/IMA整理", src)
            self.assertNotIn("ima_kb_", src)

    def test_inventory_keys_dedup_prevents_second_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            mid, _name = fx.new_mps[0]
            first = og_for(mid, 1)
            biz = first.split("__biz=")[1].split("&")[0]
            m = first.split("&mid=")[1].split("&")[0]
            idx = first.split("&idx=")[1].split("&")[0]
            fx.inventory_keys.write_text(json.dumps({
                "media_id": "media-existing", "title": f"{mid}-T1",
                "quad": {"__biz": biz, "mid": m, "idx": idx, "sn": "sn-existing"},
            }) + "\n", encoding="utf-8")
            rep = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows,
                gateway_factory=fx.gateway_factory(), run_dir=fx.run_dir,
                report=fx.report,
            )
            self.assertEqual(rep["status"], "OK")
            self.assertEqual(len(fx.ima_calls), (len(fx.new_mps) * fx.articles_per_mp) - 1)
            self.assertEqual(gw.compute_accounting(fx.ledger / "url_ledger.jsonl")["unaccounted"], 0)

    def test_dry_run_and_paused_never_write_real_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            before = fx.snapshot_real()
            rep = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows,
                gateway_factory=fx.gateway_factory(), run_dir=fx.run_dir,
                report=fx.report, dry_run=True, apply_config=True,
                network_confirmed=True,
            )
            self.assertEqual(fx.snapshot_real(), before)
            self.assertEqual(rep["verification_status"], "UNVERIFIED")
            self.assertFalse(rep["network_confirmed"])
            self.assertTrue(rep["dry_run"])
            self.assertEqual(fx.ima_calls, [])
            self.assertTrue(fx.report.is_file())
            rep2 = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows,
                gateway_factory=fx.gateway_factory(), run_dir=fx.run_dir,
                report=fx.report, paused=True,
            )
            # PAUSED 下默认只读/dry-run 可运行，但不得写真实状态、不得判绿
            self.assertTrue(rep2["dry_run"])
            self.assertEqual(rep2["verification_status"], "UNVERIFIED")
            self.assertNotEqual(rep2["verification_status"],
                                "VERIFIED_PENDING_USER_CONFIRMATION")
            self.assertEqual(fx.snapshot_real(), before)
            self.assertEqual(fx.ima_calls, [])

    def test_paused_trial_single_account_small_budget_and_pass_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp, articles_per_mp=8)
            only_mid, _only_name = fx.new_mps[0]
            rep = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows,
                gateway_factory=fx.gateway_factory(), run_dir=fx.run_dir,
                report=fx.report, paused=True, trial=True, trial_mp_id=only_mid,
                network_confirmed=True, checks_no_fail=True,
            )
            self.assertTrue(rep["trial"])
            self.assertEqual(rep["trial_mp_id"], only_mid)
            self.assertEqual(rep["run_mode"], "trial")
            self.assertGreaterEqual(rep["imported_count"], 1)
            self.assertLessEqual(rep["imported_count"], s0.TRIAL_MAX_ARTICLES)
            imported = json.loads(fx.state.read_text(encoding="utf-8"))["imported"]
            self.assertEqual(len(imported), rep["imported_count"])
            ledger_rows = read_jsonl(fx.ledger / "url_ledger.jsonl")
            ok_rids = [str((r.get("meta") or {}).get("review_id") or "")
                       for r in ledger_rows if r.get("status") == "ok"]
            self.assertEqual(len(ok_rids), len(imported))
            self.assertTrue(all(rid.startswith(only_mid) for rid in ok_rids), ok_rids)
            # PASS（待用户确认）须有真实入库 >=1 且检查链无 FAIL
            self.assertEqual(rep["verification_status"],
                             "VERIFIED_PENDING_USER_CONFIRMATION")
            # 无 mp_id 的试跑不得通过
            rep_no_id = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows, gateway_factory=fx.gateway_factory(),
                run_dir=fx.run_dir, report=fx.report, paused=True, trial=True,
            )
            self.assertEqual(rep_no_id["status"], "UNVERIFIED")
            self.assertEqual(rep_no_id["verification_status"], "UNVERIFIED")
            # dry-run 试跑 0 写入不得判绿
            rep_dry = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows, gateway_factory=fx.gateway_factory(),
                run_dir=fx.run_dir, report=fx.report, paused=True, trial=True,
                trial_mp_id=only_mid, dry_run=True, network_confirmed=True,
                checks_no_fail=True,
            )
            self.assertEqual(rep_dry["verification_status"], "UNVERIFIED")

    def test_finish_red_on_fail_markers_and_self_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp, articles_per_mp=2)
            rep = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows, gateway_factory=fx.gateway_factory(),
                run_dir=fx.run_dir, report=fx.report, network_confirmed=True,
                checks_no_fail=True, checks_output="[FAIL] INJECTED\nFAIL=1\n",
            )
            self.assertEqual(rep["verification_status"], "UNVERIFIED")
            self.assertFalse(rep["checks_no_fail"])
            rep_skip = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows, gateway_factory=fx.gateway_factory(),
                run_dir=fx.run_dir, report=fx.report, network_confirmed=True,
                checks_no_fail=True, checks_output="[SKIP] CORE_CHECK\n",
            )
            self.assertEqual(rep_skip["verification_status"], "UNVERIFIED")
            self.assertEqual(s0.self_test(), 0)
            self.assertEqual(s0.main(["--self-test"]), 0)

    def test_dry_run_zero_discovery_is_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp, new_mps=[])
            rep = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                shelf_json=fx.shelf_json, feeds_json=fx.feeds_json,
                run_dir=fx.run_dir, report=fx.report, dry_run=True,
            )
            self.assertEqual(rep["status"], "NO_NEW_ACCOUNTS")
            self.assertEqual(rep["verification_status"], "UNVERIFIED")
            self.assertNotEqual(rep["status"], "OK")

    def test_verification_needs_real_import_and_clean_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            rep = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows,
                gateway_factory=fx.gateway_factory(), run_dir=fx.run_dir,
                report=fx.report, network_confirmed=True, checks_no_fail=True,
            )
            self.assertEqual(rep["verification_status"], "VERIFIED_PENDING_USER_CONFIRMATION")
            self.assertTrue(rep["network_confirmed"])
            rep2 = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(),
                db_reader=fx.db_rows,
                gateway_factory=fx.gateway_factory(), run_dir=fx.run_dir,
                report=fx.report, network_confirmed=True, checks_no_fail=False,
            )
            self.assertEqual(rep2["verification_status"], "UNVERIFIED")

    def test_2012_circuit_break_writes_report_and_uses_dual_source_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Stage0Fixture(tmp)
            session = fx.tmp / "session.yaml"
            lic = fx.tmp / "wx.lic"
            session.write_text("cookies: {}\n", encoding="utf-8")
            lic.write_text("weread_data:\n  accounts: []\n", encoding="utf-8")
            cover_get = lambda *a, **kw: FakeResp(
                "", headers={"set-cookie": "wr_skey=NEW_SKEY_VALUE"})
            rep = s0.run_stage0_incremental(
                config=fx.config, state=fx.state, ledger_dir=fx.ledger,
                inventory_keys=fx.inventory_keys, exclude_config=fx.exclude_config,
                articles_jsonl=fx.articles, db=fx.db, shelf_json=fx.shelf_json,
                feeds_json=fx.feeds_json, http_get=fx.http_get(skey_expired=True),
                db_reader=fx.db_rows,
                gateway_factory=fx.gateway_factory(), run_dir=fx.run_dir,
                report=fx.report, session_path=session, lic_path=lic,
                cover_get=cover_get, credential_sync=fx.credential_sync,
                auth_circuit_break=2,
            )
            self.assertTrue(rep["circuit_break"])
            self.assertTrue(fx.report.is_file())
            self.assertEqual(json.loads(fx.report.read_text(encoding="utf-8"))["status"],
                             rep["status"])
            self.assertIn("CREDENTIAL_EXPIRED", rep["reason_codes"])
            self.assertTrue(rep["credential_manual_update_required"])
            self.assertEqual(ep.classify(rep), "hard")
            self.assertTrue(fx.sync_calls)
            self.assertNotIn("NEW_SKEY_VALUE", json.dumps(rep))


class TestDailyRunStageOrder(unittest.TestCase):
    def test_stage0_0_inserted_before_legacy_ten_stages(self):
        import daily_run as dr
        names = [s["name"] for s in dr.STAGE_ORDER]
        self.assertEqual(names[:2], ["stage0_0_discover", "stage0_0_write"])
        legacy = [
            "stage0_collect", "stage0_identity_mirror", "stage0_diff",
            "stage35_backfill", "stage36_relocation_topic_plan",
            "stage36_relocation_topic", "stage36_relocation_regular_plan",
            "stage36_relocation_regular", "guard_verify", "guard_bypass",
            "guard_ima_duplicates",
        ]
        self.assertEqual(names[2:], legacy)
        self.assertFalse(dr.STAGE_BY_NAME["stage0_0_discover"]["writes"])
        self.assertTrue(dr.STAGE_BY_NAME["stage0_0_write"]["writes"])
        self.assertIn("{dry_run}", dr.STAGE_BY_NAME["stage0_0_write"]["default_cmd"])
        self.assertIn("{stage0_inventory_keys_arg}",
                      dr.STAGE_BY_NAME["stage0_0_write"]["default_cmd"])
        self.assertIn("{exclude_config}",
                      dr.STAGE_BY_NAME["stage0_0_discover"]["default_cmd"])
        # P3：写阶段默认关闭，仅显式 config / --enable-stage0-write + 确认票才进入
        self.assertIn("enable_stage0_write", dr.run_daily.__code__.co_varnames)
        self.assertIn("--enable-stage0-write", dr.build_parser().format_help())
        self.assertIn("stage0_write_enabled",
                      (ROOT / "scripts" / "tools" / "daily_run.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
