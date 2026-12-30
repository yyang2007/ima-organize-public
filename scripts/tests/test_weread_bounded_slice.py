#!/usr/bin/env python3
"""单号有界历史切片（#47）离线故障注入回归测试。

全程使用系统 temp 与注入的 HTTP/DB/gateway/clock，不联网、不写真实
state / url_ledger / config / 凭据。锁定以下验收口径：
- 付费仅公开试读并写可审计标注（url_ledger.meta + state.imported）
- og:url 不全进 pending，绝不进 IMA
- reviewId 唯一权威来源是 new_account_articles.jsonl 的 aid
- 单篇死信不阻塞同批
- 检查点续跑、排除名单、<=30 篇 / <=5 分钟上限
- -2012 走 weread_auth 双源写回（写前备份、不打印 skey 明文）与连续失败熔断
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weread_auth as wa  # noqa: E402
import weread_bounded_slice as bs  # noqa: E402
import weread_quota_guard as qg  # noqa: E402
import write_gateway as gw  # noqa: E402

class _Clock:
    def __init__(self, start=1000.0, step=0.05):
        self.t = start
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


MID = "MP_WXS_3002301673"
NAME = "AI Engineer"
KB_ID = "ima_kb_" + "TESTFAKE"


def og_for(idx):
    return (f"https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=224748{idx:04d}"
            f"&idx=1&sn=sn{idx:04d}")


def aid_for(idx):
    return f"MP_WXS_3002301673_WR{idx:04d}"


class FakeResp:
    def __init__(self, text="", status_code=200, headers=None):
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}

    def close(self):
        pass


def html_with(og, body):
    og_tag = f'<meta property="og:url" content="{og}">' if og else ""
    return f"<html><head>{og_tag}</head><body>{body}</body></html>"


def read_jsonl(path):
    p = Path(path)
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


class SliceFixture:
    def __init__(self, tmp, count=3, body="正文内容足够长，用于测试有界切片的公开试读与判重逻辑。" * 15):
        self.tmp = Path(tmp)
        self.count = count
        self.body = body
        self.config = self.tmp / "config.json"
        self.state = self.tmp / "state.json"
        self.ledger = self.tmp / "ledger"
        self.articles = self.tmp / "new_account_articles.jsonl"
        self.checkpoint = self.tmp / "checkpoint.json"
        self.report = self.tmp / "report.json"
        self.dead_letter = self.tmp / "weread_dead_letter.jsonl"
        self.pending = self.ledger / "pending_urls.jsonl"
        self.ledger.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps({
            "knowledge_base": {"kb_id": KB_ID},
            "accounts": [],
        }, ensure_ascii=False), encoding="utf-8")
        self.state.write_text(json.dumps({"imported": {}}, ensure_ascii=False), encoding="utf-8")
        self.articles.write_text(json.dumps({
            "mp_id": MID, "mp_name": NAME,
            "articles": [{"aid": aid_for(i), "title": f"T{i}", "link": ""}
                         for i in range(1, count + 1)],
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.ima_calls = []
        self.http_calls = []

    def db_rows(self, count=None):
        count = count or self.count
        return [{"id": f"MP_WXS_3002301673_WR{i:04d}_TRUNCATED",
                 "mp_id": MID, "title": f"T{i}", "url": "",
                 "status": 1, "has_content": 0} for i in range(1, count + 1)]

    def gateway_factory(self, **kwargs):
        def factory():
            def ima_call(method, body):
                self.ima_calls.append((method, body))
                url = body["urls"][0]
                return {"code": 0, "data": {"results": {url: {"ret_code": 0,
                                                              "media_id": "media-" + str(len(self.ima_calls))}}}}
            return gw.WriteGateway(
                ima_call=ima_call, state_path=self.state, ledger_dir=self.ledger,
                inventory_keys=None, api_cjs=None, kb_id=KB_ID,
                actor="test_bounded_slice", channel_prefix="weread_bounded_slice",
                sleep_fn=lambda _: None, dry_run=False,
            )
        return factory

    def http_get(self, *, bodies=None, ogs=None, errors=None, cover_get=None):
        """构造注入 HTTP；覆盖 index 从 1 开始。"""
        bodies = bodies or {}
        ogs = ogs or {}
        errors = errors or {}

        def get(url, params=None, headers=None, cookies=None, timeout=None):
            assert wa.assert_complete_headers(headers), "完整请求头必须使用 weread_auth.weread_headers()"
            idx = int(str(params.get("reviewId") or "").split("_WR")[-1]) if params else 0
            self.http_calls.append((url, dict(params or {}), dict(headers or {})))
            if idx in errors:
                err = errors[idx]
                if isinstance(err, Exception):
                    raise err
                if err == "skey_expired":
                    return FakeResp('{"errCode":-2012,"errMsg":"登录超时"}')
                if str(err).startswith("-"):
                    return FakeResp('{"errCode":%s,"errMsg":"limited"}' % err)
                return FakeResp("", status_code=int(str(err).replace("http_", "")))
            og = ogs.get(idx, og_for(idx))
            body = bodies.get(idx, self.body)
            return FakeResp(html_with(og, body))

        return get

    def run(self, **overrides):
        args = dict(
            mp_id=MID, mp_name=NAME,
            articles_jsonl=self.articles, config=self.config, state=self.state,
            ledger_dir=self.ledger, pending=self.pending, dead_letter=self.dead_letter,
            checkpoint=self.checkpoint, report=self.report,
            db_reader=self.db_rows,
            gateway_factory=self.gateway_factory(),
            backfill_runner=lambda *a, **kw: {"ok": True, "pages": 1, "seen": self.count,
                                              "new": self.count, "reason_code": ""},
            http_get=self.http_get(),
            body_extractor=lambda html: html.split("<body>", 1)[-1].split("</body>", 1)[0],
            clock=_Clock(), sleep_fn=lambda _: None,
        )
        args.update(overrides)
        return bs.run_bounded_slice(**args)


class BoundedSliceTest(unittest.TestCase):
    def test_normal_slice_imports_and_idempotent_already_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=3)
            report = fx.run()
            self.assertEqual(report["status"], "OK")
            self.assertEqual(report["stats"].get("ok:IMPORTED"), 3)
            self.assertEqual(len(fx.ima_calls), 3)
            acc = gw.compute_accounting(fx.ledger / "url_ledger.jsonl")
            self.assertEqual(acc["unaccounted"], 0)
            self.assertEqual(acc["orphans"], 0)
            # 同批重复执行（无检查点）：判重命中 ALREADY_DONE，不产生新 IMA 调用
            report2 = fx.run(checkpoint=fx.tmp / "cp_fresh.json")
            self.assertEqual(report2["status"], "OK")
            self.assertEqual(report2["stats"].get("duplicate:ALREADY_DONE"), 3)
            self.assertEqual(len(fx.ima_calls), 3)

    def test_paywall_excerpt_annotated_and_auditable(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=1, body="公开试读段落，付费后继续阅读完整专栏内容。")
            http_get = fx.http_get(bodies={1: "公开试读段落，付费后继续阅读完整专栏内容。"})
            report = fx.run(http_get=http_get)
            self.assertEqual(report["stats"].get("ok:IMPORTED"), 1)
            self.assertEqual(report["stats"].get("paywall_marker"), 1)
            rows = read_jsonl(fx.ledger / "url_ledger.jsonl")
            ok_rows = [r for r in rows if r.get("status") == "ok"]
            self.assertEqual(len(ok_rows), 1)
            self.assertTrue(ok_rows[0]["meta"].get("paywall_marker"))
            self.assertEqual(ok_rows[0]["meta"].get("paywall_note"), bs.PAYWALL_MARKER)
            state = json.loads(fx.state.read_text(encoding="utf-8"))
            rec = state["imported"][og_for(1)]
            self.assertTrue(rec.get("paywall_marker"))
            self.assertEqual(rec.get("paywall_note"), bs.PAYWALL_MARKER)
            self.assertIn(bs.PAYWALL_MARKER, bs.annotate_excerpt("试读到此"))

    def test_incomplete_og_goes_to_pending_not_ima(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=2)
            http_get = fx.http_get(ogs={1: "https://mp.weixin.qq.com/s/shorttoken"})
            report = fx.run(http_get=http_get)
            self.assertEqual(report["stats"].get("pending"), 1)
            self.assertEqual(report["stats"].get("ok:IMPORTED"), 1)
            pending = read_jsonl(fx.pending)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["status"], "pending")
            self.assertEqual(pending[0]["reason_code"], "REJECT_SHORT_LINK")
            self.assertEqual(pending[0]["review_id"], aid_for(1))
            self.assertEqual(len(fx.ima_calls), 1)

    def test_review_id_authority_is_aid_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=1)
            # aid 索引为空；db.db 的截断 articles.id 不得用于构造 reviewId
            empty_articles = fx.tmp / "empty_articles.jsonl"
            empty_articles.write_text(json.dumps({"mp_id": MID, "mp_name": NAME,
                                                  "articles": []}, ensure_ascii=False) + "\n",
                                      encoding="utf-8")
            report = fx.run(articles_jsonl=empty_articles)
            self.assertEqual(report["stats"].get("no_review_id"), 1)
            self.assertEqual(fx.http_calls, [])
            dead = read_jsonl(fx.dead_letter)
            self.assertEqual(dead[0]["reason_code"], "no_review_id")

    def test_no_og_goes_to_pending_and_dead_letter_not_ima(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=2)
            http_get = fx.http_get(ogs={1: ""})
            report = fx.run(http_get=http_get)
            self.assertEqual(report["stats"].get("pending"), 1)
            self.assertEqual(report["stats"].get("ok:IMPORTED"), 1)
            pending = read_jsonl(fx.pending)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["status"], "pending")
            self.assertEqual(pending[0]["reason_code"], "OG_URL_MISSING")
            dead = read_jsonl(fx.dead_letter)
            self.assertEqual(dead[0]["reason_code"], "no_og")
            self.assertEqual(len(fx.ima_calls), 1)

    def test_dead_letter_does_not_block_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=3)
            http_get = fx.http_get(errors={1: "http_500"})
            report = fx.run(http_get=http_get)
            self.assertEqual(report["status"], "OK")
            self.assertEqual(report["stats"].get("ok:IMPORTED"), 2)
            dead = read_jsonl(fx.dead_letter)
            self.assertEqual(len(dead), 1)
            self.assertEqual(dead[0]["reason_code"], "http_500")
            self.assertEqual(dead[0]["mp_id"], MID)
            self.assertEqual(dead[0]["review_id"], aid_for(1))
            self.assertEqual(dead[0]["status"], "dead_letter")
            self.assertIn("at", dead[0])

    def test_checkpoint_resume_skips_processed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=4)
            seen = []

            def stop_after_two(url, params=None, headers=None, cookies=None, timeout=None):
                if len(seen) >= 3:
                    raise KeyboardInterrupt("simulated interruption")
                return fx.http_get()(url, params=params, headers=headers,
                                     cookies=cookies, timeout=timeout)

            def tracked_get(url, params=None, headers=None, cookies=None, timeout=None):
                seen.append(params["reviewId"])
                return stop_after_two(url, params=params, headers=headers,
                                      cookies=cookies, timeout=timeout)

            with self.assertRaises(KeyboardInterrupt):
                fx.run(http_get=tracked_get)
            cp = bs.load_slice_checkpoint(fx.checkpoint)
            self.assertEqual(len(cp["processed"]), 2)
            self.assertEqual(len(fx.ima_calls), 2)
            report = fx.run()
            self.assertEqual(report["status"], "OK")
            self.assertEqual(report["stats"].get("ok:IMPORTED"), 2)
            self.assertEqual(len(fx.ima_calls), 4)
            self.assertEqual(seen[:2], [aid_for(1), aid_for(2)])

    def test_exclude_config_default_empty_and_filter_by_id_and_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no_exclude.json"
            self.assertEqual(bs.load_exclude_config(missing), {"exclude": []})
            cfg_path = Path(tmp) / "exclude.json"
            cfg_path.write_text(json.dumps({"exclude": [{"mp_id": MID}]}, ensure_ascii=False),
                                encoding="utf-8")
            self.assertTrue(bs.is_excluded(bs.load_exclude_config(cfg_path), MID, NAME))
            fx = SliceFixture(tmp, count=2)
            report = fx.run(exclude_config=cfg_path)
            self.assertEqual(report["status"], "EXCLUDED")
            self.assertEqual(fx.http_calls, [])
            cfg_path.write_text(json.dumps({"exclude": ["AI Engineer"]}, ensure_ascii=False),
                                encoding="utf-8")
            self.assertTrue(bs.is_excluded(bs.load_exclude_config(cfg_path), MID, NAME))
            report2 = fx.run(exclude_config=cfg_path)
            self.assertEqual(report2["status"], "EXCLUDED")

    def test_max_articles_and_max_seconds_hard_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=40)
            now = [1000.0]

            def ticking_clock():
                now[0] += 6.0
                return now[0]

            report = fx.run(max_articles=30, max_seconds=300,
                            db_reader=fx.db_rows, clock=ticking_clock)
            self.assertLessEqual(report["processed_count"], 30)
            self.assertEqual(report["stats"].get("ok:IMPORTED"), 30)
            self.assertLessEqual(report["elapsed_sec"], 300)
            # 时间上限：即使文章更多也按时熔断
            now2 = [2000.0]

            def fast_clock():
                now2[0] += 15.0
                return now2[0]

            report2 = fx.run(max_articles=30, max_seconds=60, clock=fast_clock,
                             checkpoint=Path(tmp) / "cp2.json",
                             dead_letter=Path(tmp) / "dl2.jsonl",
                             pending=fx.ledger / "pending2.jsonl")
            self.assertEqual(report2["status"], "TIME_BUDGET_REACHED")
            # 预留尾部余量（<= max_seconds//4）：fast_clock 每步 15s，60s 上限内最多 2 篇
            self.assertEqual(report2["processed_count"], 2)
            self.assertLessEqual(report2["elapsed_sec"], 60)

    def test_db_account_article_count_and_backfill_reused_only_from_checkpoint(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db.sqlite"
            con = sqlite3.connect(str(db))
            con.execute("create table articles (id text, mp_id text, title text, url text, "
                        "content text, has_content integer, status integer)")
            con.execute("insert into articles (id, mp_id, title) values ('a1', ?, 't1')",
                        (MID,))
            con.commit()
            con.close()
            self.assertEqual(bs.db_account_article_count(db, MID), 1)
            self.assertEqual(bs.db_account_article_count(db, "MP_WXS_OTHER"), 0)
            fx = SliceFixture(tmp, count=1)
            called = []

            def bf(*a, **kw):
                called.append(1)
                return {"ok": True, "pages": 1, "seen": 1, "new": 1, "reason_code": ""}

            first = fx.run(db=str(db), backfill_runner=bf, db_reader=fx.db_rows)
            # 仅 db 已有行不得跳过回填（否则部分历史永远补不全）；首次必须跑回填
            self.assertEqual(called, [1])
            self.assertFalse(first["backfill"].get("skipped"))
            second = fx.run(db=str(db), backfill_runner=bf, db_reader=fx.db_rows)
            # 检查点已记 backfill_done 时复用，不重复回填
            self.assertEqual(called, [1])
            self.assertTrue(second["backfill"].get("skipped"))

    def test_update_db_article_content_writes_back_url_and_body(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db.sqlite"
            con = sqlite3.connect(str(db))
            con.execute("create table articles (id text, url text, content text, "
                        "has_content integer, status integer)")
            con.execute("insert into articles values (?, '', '', 0, 0)", ("art-1",))
            con.commit()
            con.close()
            n = bs.update_db_article_content(
                db, "art-1", url="https://mp.weixin.qq.com/s?__biz=x&mid=1&idx=1",
                content="公开正文")
            self.assertEqual(n, 1)
            con = sqlite3.connect(str(db))
            row = con.execute("select url, content, has_content, status from articles "
                              "where id='art-1'").fetchone()
            con.close()
            self.assertIn("__biz=x", row[0])
            self.assertEqual(row[1], "公开正文")
            self.assertEqual(row[2], 1)
            self.assertEqual(row[3], 1)

    def test_2012_dual_source_writeback_and_circuit_break(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=3)
            session = Path(tmp) / "weread_session.yaml"
            lic = Path(tmp) / "wx.lic"
            session.write_text("cookies:\n  wr_skey: OLD_SKEY\nskey: OLD_SKEY\n", encoding="utf-8")
            lic.write_text("weread_data:\n  accounts:\n  - cookie: 'wr_vid=1; wr_skey=OLD_SKEY'\n",
                           encoding="utf-8")
            cover_get = lambda *a, **kw: FakeResp(
                headers={"set-cookie": "wr_skey=NEW_SKEY_VALUE; path=/"})
            report = fx.run(
                session_path=session, lic_path=lic,
                auth_circuit_break=2,
                http_get=fx.http_get(errors={1: "skey_expired", 2: "skey_expired",
                                            3: "skey_expired"}),
                cover_get=cover_get,
            )
            self.assertEqual(report["status"], "CIRCUIT_BREAK")
            self.assertTrue(report["circuit_break"])
            self.assertEqual(report["stats"].get("credential_refresh"), 2)
            state = wa.dual_source_skey_state(session, lic)
            self.assertTrue(state["consistent"])
            self.assertEqual(state["session"], "NEW_SKEY_VALUE")
            self.assertEqual(state["lic"], "NEW_SKEY_VALUE")
            self.assertTrue(list(Path(tmp).glob("wx.lic.bak_*")))
            self.assertTrue(list(Path(tmp).glob("weread_session.yaml.bak_*")))
            report_text = json.dumps(report, ensure_ascii=False)
            self.assertNotIn("NEW_SKEY_VALUE", report_text)
            self.assertNotIn("OLD_SKEY", report_text)
            self.assertTrue(fx.report.is_file())

    def test_checkpoint_filters_before_cap_and_all_done_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=5)
            first = fx.run(max_articles=2)
            self.assertEqual(first["status"], "OK")
            self.assertEqual(first["stats"].get("ok:IMPORTED"), 2)
            second = fx.run(max_articles=2)
            # 先按检查点过滤，再取至多 2 篇：不能因已完成前 2 篇而空转/不足额
            self.assertEqual(second["status"], "OK")
            self.assertEqual(second["stats"].get("ok:IMPORTED"), 2)
            third = fx.run(max_articles=2)
            self.assertEqual(third["status"], "OK")
            self.assertEqual(third["stats"].get("ok:IMPORTED"), 1)
            self.assertEqual(len(fx.ima_calls), 5)
            calls_before = len(fx.http_calls)
            fourth = fx.run(max_articles=2)
            self.assertEqual(fourth["status"], "ALREADY_DONE")
            self.assertEqual(fourth["stopped_reason"], "ALL_ARTICLES_PROCESSED")
            self.assertEqual(len(fx.http_calls), calls_before)
            self.assertEqual(len(fx.ima_calls), 5)

    def test_no_progress_is_not_pass_and_empty_source_is_not_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=2)
            short = "https://mp.weixin.qq.com/s/shorttoken"
            report = fx.run(http_get=fx.http_get(ogs={1: short, 2: short}))
            self.assertEqual(report["status"], "NO_PROGRESS")
            self.assertEqual(report["stopped_reason"], "ZERO_PROGRESS")
            self.assertNotIn("OK", report["status"])
            self.assertEqual(len(fx.ima_calls), 0)
            report2 = fx.run(db_reader=lambda: [],
                             checkpoint=fx.tmp / "cp_empty.json",
                             dead_letter=fx.tmp / "dl_empty.jsonl",
                             pending=fx.tmp / "pending_empty.jsonl")
            self.assertEqual(report2["status"], "NO_PROGRESS")
            self.assertEqual(report2["stopped_reason"], "NO_CANDIDATE_ROWS")

    def test_backfill_2012_refreshes_via_auth_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=2)
            session = Path(tmp) / "weread_session.yaml"
            lic = Path(tmp) / "wx.lic"
            session.write_text("cookies:\n  wr_skey: OLD_SKEY\nskey: OLD_SKEY\n", encoding="utf-8")
            lic.write_text("weread_data:\n  accounts:\n  - cookie: 'wr_vid=1; wr_skey=OLD_SKEY'\n",
                           encoding="utf-8")
            calls = []

            def bf(*a, **kw):
                calls.append(1)
                if len(calls) == 1:
                    return {"ok": False, "reason_code": "BACKFILL_AUTH_ERROR",
                            "error": "-2012 登录超时", "pages": 0}
                return {"ok": True, "pages": 1, "seen": 2, "new": 2, "reason_code": ""}

            cover_get = lambda *a, **kw: FakeResp(
                headers={"set-cookie": "wr_skey=NEW_SKEY_VALUE; path=/"})
            report = fx.run(backfill_runner=bf, session_path=session, lic_path=lic,
                            cover_get=cover_get)
            self.assertEqual(report["status"], "OK")
            self.assertEqual(len(calls), 2)
            self.assertEqual(report["stats"].get("credential_refresh"), 1)
            self.assertEqual(report["stats"].get("backfill_retry"), 1)
            state = wa.dual_source_skey_state(session, lic)
            self.assertTrue(state["consistent"])
            self.assertEqual(state["session"], "NEW_SKEY_VALUE")
            self.assertNotIn("NEW_SKEY_VALUE", json.dumps(report, ensure_ascii=False))

    def test_backfill_2012_repeated_failure_circuit_breaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=2)
            session = Path(tmp) / "weread_session.yaml"
            lic = Path(tmp) / "wx.lic"
            session.write_text("cookies:\n  wr_skey: OLD_SKEY\nskey: OLD_SKEY\n", encoding="utf-8")
            lic.write_text("weread_data:\n  accounts:\n  - cookie: 'wr_vid=1; wr_skey=OLD_SKEY'\n",
                           encoding="utf-8")
            calls = []

            def bf(*a, **kw):
                calls.append(1)
                return {"ok": False, "reason_code": "BACKFILL_AUTH_ERROR",
                        "error": "-2012 登录超时", "pages": 0}

            cover_get = lambda *a, **kw: FakeResp(
                headers={"set-cookie": "wr_skey=NEW_SKEY_VALUE; path=/"})
            report = fx.run(backfill_runner=bf, session_path=session, lic_path=lic,
                            cover_get=cover_get, auth_circuit_break=2)
            self.assertEqual(report["status"], "CIRCUIT_BREAK")
            self.assertTrue(report["circuit_break"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(report["stats"].get("credential_refresh"), 1)

    def test_checkpoint_saves_non_import_branches_and_resets_foreign_mp(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=2)
            short = "https://mp.weixin.qq.com/s/shorttoken"
            fx.run(http_get=fx.http_get(ogs={1: short, 2: short}), max_articles=1)
            cp = bs.load_slice_checkpoint(fx.checkpoint)
            self.assertEqual(cp["mp_id"], MID)
            self.assertEqual(len(cp["processed"]), 1)
            # 别的号复用同一检查点文件：不得沿用其 processed/backfill_done
            foreign = dict(cp)
            foreign["mp_id"] = "MP_WXS_OTHER"
            fx.checkpoint.write_text(json.dumps(foreign, ensure_ascii=False), encoding="utf-8")
            fx2 = SliceFixture(tmp, count=1)
            fx2.checkpoint.write_text(json.dumps(foreign, ensure_ascii=False), encoding="utf-8")
            report = fx2.run()
            self.assertEqual(report["status"], "OK")
            self.assertEqual(report["stats"].get("ok:IMPORTED"), 1)

    def test_pre_dedup_uses_state_imported_not_only_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=1)
            fx.state.write_text(json.dumps({
                "imported": {og_for(1): {"title": "T1", "date": "2026-12-26"}}
            }, ensure_ascii=False), encoding="utf-8")
            report = fx.run()
            self.assertEqual(report["status"], "OK")
            self.assertEqual(report["stats"].get("duplicate:ALREADY_DONE"), 1)
            self.assertEqual(len(fx.ima_calls), 0)

    def test_history_backfill_separates_login_timeout_from_rate_limit(self):
        class Proc:
            def __init__(self, rc, out):
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        cases = [
            (0, "PAGE page=0 offset=0 groups=0 articles=0 new=0\n"
                "DONE x pages=1 seen=0 new=0 final_offset=0\n",
             "BACKFILL_RATE_LIMITED", "seen_zero"),
            (0, "PAGE_ERR page=0 offset=0 err=WeRead MP API error -2041: x\n"
                "DONE x pages=0 seen=0 new=0 final_offset=0\n",
             "BACKFILL_RATE_LIMITED", "err_2041"),
            (0, "PAGE_ERR page=0 offset=0 err=WeRead MP API error -2957: x\n"
                "DONE x pages=0 seen=0 new=0 final_offset=0\n",
             "BACKFILL_RATE_LIMITED", "err_2957"),
            (0, "PAGE_ERR page=0 offset=0 err=WeRead MP API error -2012: 登录超时\n"
                "DONE x pages=0 seen=0 new=0 final_offset=0\n",
             "BACKFILL_AUTH_ERROR", "login_timeout"),
        ]
        for rc, out, expected, label in cases:
            with mock.patch.object(bs.subprocess, "run", return_value=Proc(rc, out)):
                res = bs.run_history_backfill(MID, NAME, cmd=["fake"],
                                              deadline=100000.0, clock=_Clock())
            self.assertFalse(res["ok"], label)
            self.assertEqual(res["reason_code"], expected, label)
        ok_proc = Proc(0, "PAGE page=0 offset=0 groups=1 articles=2 new=2\n"
                          "DONE x pages=1 seen=2 new=2 final_offset=1\n")
        with mock.patch.object(bs.subprocess, "run", return_value=ok_proc):
            ok = bs.run_history_backfill(MID, NAME, cmd=["fake"],
                                         deadline=100000.0, clock=_Clock())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["seen"], 2)

    def test_backfill_rate_limit_does_not_refresh_credentials_or_circuit_break(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=2)
            session = Path(tmp) / "weread_session.yaml"
            lic = Path(tmp) / "wx.lic"
            session.write_text("cookies:\n  wr_skey: OLD_SKEY\nskey: OLD_SKEY\n",
                               encoding="utf-8")
            lic.write_text("weread_data:\n  accounts:\n"
                           "  - cookie: 'wr_vid=1; wr_skey=OLD_SKEY'\n", encoding="utf-8")
            calls = []

            def bf(*a, **kw):
                calls.append(1)
                return {"ok": False, "reason_code": "BACKFILL_RATE_LIMITED",
                        "error": "WeRead MP API error -2041", "pages": 0}

            def cover_get(*a, **kw):
                raise AssertionError("rate limit must not trigger cover refresh")

            report = fx.run(backfill_runner=bf, session_path=session, lic_path=lic,
                            cover_get=cover_get)
            self.assertEqual(report["status"], "RATE_LIMITED")
            self.assertEqual(report["stopped_reason"], "BACKFILL_RATE_LIMITED")
            self.assertFalse(report["circuit_break"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(report["stats"].get("credential_refresh", 0), 0)
            state = wa.dual_source_skey_state(session, lic)
            self.assertEqual(state["session"], "OLD_SKEY")

    def test_gateway_private_helpers_are_not_used(self):
        src = (ROOT / "scripts" / "tools" / "weread_bounded_slice.py").read_text(
            encoding="utf-8")
        for private in ("gateway._iso_now", "gateway._new_op_id", "gateway._get_index"):
            self.assertNotIn(private, src)

    def test_quota_guard_denied_stops_slice_without_dead_letter(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=3)
            qst = fx.tmp / "quota.json"
            qg.save_state(qst, dict(qg.default_state(), cooldown_until=10 ** 12,
                                    cooldown_reason="WEREAD_RATE_LIMIT_2957"))
            rep = fx.run(quota_state=str(qst), quota_limits={"min_interval_sec": 0})
            self.assertEqual(rep["status"], "QUOTA_GUARD_DENIED")
            self.assertEqual(len(fx.http_calls), 0)
            self.assertEqual(len(fx.ima_calls), 0)
            self.assertFalse(fx.dead_letter.exists())
            self.assertEqual(bs.load_slice_checkpoint(fx.checkpoint)["processed"], [])
            self.assertEqual(rep["quota"]["cooldown_until"], 10 ** 12)

    def test_quota_rate_limit_sets_cooldown_and_breaks_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=3)
            qst = fx.tmp / "quota.json"
            rep = fx.run(http_get=fx.http_get(errors={1: "-2957"}), quota_state=str(qst),
                         quota_limits={"min_interval_sec": 0})
            self.assertEqual(rep["status"], "CIRCUIT_BREAK")
            self.assertEqual(rep["stopped_reason"], "QUOTA_COOLDOWN_SET")
            self.assertTrue(rep["circuit_break"])
            self.assertEqual(len(fx.http_calls), 1)  # 命中限额码后立即停批，不再发后续请求
            self.assertEqual(len(fx.ima_calls), 0)
            state = qg.load_state(qst)
            self.assertGreater(state["cooldown_until"], 0)
            self.assertEqual(state["cooldown_reason"], "WEREAD_RATE_LIMIT_2957")
            self.assertFalse(fx.dead_letter.exists())
            self.assertEqual(bs.load_slice_checkpoint(fx.checkpoint)["processed"], [])

    def test_skip_known_review_ids_before_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = SliceFixture(tmp, count=2)
            fx.state.write_text(json.dumps({"imported": {
                og_for(1): {"title": "T1", "review_id": aid_for(1)}
            }}, ensure_ascii=False), encoding="utf-8")
            rep = fx.run()
            self.assertEqual(rep["status"], "OK")
            self.assertEqual(rep["stats"].get("ok:IMPORTED"), 1)
            self.assertEqual(rep["stats"].get("duplicate:ALREADY_DONE"), 1)
            self.assertEqual(rep["stats"].get("skip_known_prefetch"), 1)
            self.assertEqual([c[1].get("reviewId") for c in fx.http_calls], [aid_for(2)])

    def test_cli_parser_contract(self):
        parser = bs.build_parser()
        args = parser.parse_args([
            "--mp-id", MID, "--mp-name", NAME,
            "--max-articles", "30", "--max-seconds", "300",
            "--articles-jsonl", "a.jsonl", "--db", "db.db",
            "--config", "config.json", "--state", "state.json",
            "--ledger-dir", "ledger", "--pending", "pending.jsonl",
            "--dead-letter", "dead.jsonl", "--inventory-keys", "inv.jsonl",
            "--checkpoint", "cp.json", "--api-cjs", "api.cjs",
            "--exclude-config", "exclude.json", "--deadline", "1800",
            "--dry-run", "--report", "report.json",
            "--session-path", "session.yaml", "--lic-path", "wx.lic",
        ])
        self.assertEqual(args.max_articles, 30)
        self.assertEqual(args.max_seconds, 300)
        self.assertTrue(args.dry_run)
        self.assertEqual(args.mp_id, MID)


if __name__ == "__main__":
    unittest.main()
