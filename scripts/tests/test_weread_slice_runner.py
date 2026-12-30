#!/usr/bin/env python3
"""54 新号历史缺口分页续跑（#48）离线故障注入回归测试。

全程复用 #47 的 run_bounded_slice，使用系统 temp 与注入的 HTTP/gateway/clock，
不联网、不写真实 state / url_ledger / config / 凭据。锁定以下口径：
- 逐号逐页、每片 <=30 篇且 <=5 分钟，凭检查点恢复
- 处理 batch_checkpoint.json 现有 done 号与未入批次号
- -2012 连续失败熔断并写运行报告，不打印 skey 明文
- 单篇失败写死信不阻塞分页，不重复入库、不产生账外写入
- 支持 --dry-run / --report / --max-accounts / --max-slices / --checkpoint
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weread_auth as wa  # noqa: E402
import weread_bounded_slice as bs  # noqa: E402
import weread_slice_runner as sr  # noqa: E402
import write_gateway as gw  # noqa: E402

class _Clock:
    def __init__(self, start=1000.0, step=0.05):
        self.t = start
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


KB_ID = "ima_kb_" + "TESTFAKE"
BODY = "公开正文内容足够长，用于测试分页续跑、判重和检查点恢复逻辑。" * 12


def og_for(mid, idx):
    suffix = str(abs(hash(mid)) % 900000 + 100000)
    return (f"https://mp.weixin.qq.com/s?__biz=MzA1MjM0{suffix}&mid=224748{idx:04d}"
            f"&idx=1&sn=sn{suffix}{idx:04d}")


def aid_for(mid, idx):
    return f"{mid}_WR{idx:04d}"


def read_jsonl(path):
    p = Path(path)
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class FakeResp:
    def __init__(self, text="", status_code=200, headers=None):
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}


def html_with(og, body):
    tag = f'<meta property="og:url" content="{og}">' if og else ""
    return f"<html><head>{tag}</head><body>{body}</body></html>"


class RunnerFixture:
    def __init__(self, tmp, accounts=None, batch_done=None, articles_per_account=None):
        self.tmp = Path(tmp)
        self.accounts = accounts or [
            ("MP_WXS_1110000001", "Account A", "batch_new"),
            ("MP_WXS_2220000002", "Account B", "batch_done"),
            ("MP_WXS_3330000003", "Account C", "batch_new"),
        ]
        self.batch_done = batch_done if batch_done is not None else [
            mid for mid, _name, tag in self.accounts if tag == "batch_done"]
        counts = articles_per_account or [4, 3, 2]
        self.counts = {mid: n for (mid, _name, _tag), n in zip(self.accounts, counts)}
        self.new_accounts = self.tmp / "new_accounts.json"
        self.articles = self.tmp / "new_account_articles.jsonl"
        self.batch_checkpoint = self.tmp / "batch_checkpoint.json"
        self.config = self.tmp / "config.json"
        self.state = self.tmp / "state.json"
        self.ledger = self.tmp / "ledger"
        self.checkpoint = self.tmp / "runner_checkpoint.json"
        self.checkpoint_dir = self.tmp / "account_checkpoints"
        self.report = self.tmp / "run_report.json"
        self.dead_letter = self.ledger / "weread_dead_letter.jsonl"
        self.pending = self.ledger / "pending_urls.jsonl"
        self.ledger.mkdir(parents=True, exist_ok=True)
        self.ima_calls = []
        self.http_calls = []

        self.new_accounts.write_text(json.dumps({
            "shelf_total": len(self.accounts) + 2,
            "feeds_total": 2,
            "new_accounts": [{"mp_id": mid, "mp_name": name, "articles": self.counts[mid],
                              "pages": 1, "offset": self.counts[mid], "error": ""}
                             for mid, name, _tag in self.accounts],
            "total_new_articles": sum(self.counts.values()),
            "errors": [],
        }, ensure_ascii=False), encoding="utf-8")
        self.articles.write_text("".join(
            json.dumps({
                "mp_id": mid, "mp_name": name,
                "articles": [{"aid": aid_for(mid, i), "title": f"{mid}-T{i}", "link": ""}
                             for i in range(1, self.counts[mid] + 1)],
            }, ensure_ascii=False) + "\n"
            for mid, name, _tag in self.accounts), encoding="utf-8")
        self.batch_checkpoint.write_text(json.dumps({
            "done": self.batch_done, "last": {},
        }, ensure_ascii=False), encoding="utf-8")
        self.config.write_text(json.dumps({
            "knowledge_base": {"kb_id": KB_ID}, "accounts": [],
        }, ensure_ascii=False), encoding="utf-8")
        self.state.write_text(json.dumps({"imported": {}}, ensure_ascii=False), encoding="utf-8")

    def db_rows(self, mid):
        return [{"id": aid_for(mid, i) + "_TRUNCATED", "mp_id": mid,
                 "title": f"{mid}-T{i}", "url": "", "status": 1, "has_content": 0}
                for i in range(1, self.counts.get(mid, 0) + 1)]

    def gateway_factory(self, **kwargs):
        def factory():
            def ima_call(method, body):
                self.ima_calls.append((method, body))
                url = body["urls"][0]
                return {"code": 0, "data": {"results": {
                    url: {"ret_code": 0, "media_id": "media-" + str(len(self.ima_calls))}}}}
            return gw.WriteGateway(
                ima_call=ima_call, state_path=self.state, ledger_dir=self.ledger,
                inventory_keys=None, api_cjs=None, kb_id=KB_ID,
                actor="test_slice_runner", channel_prefix="weread_bounded_slice",
                sleep_fn=lambda _: None, dry_run=False,
            )
        return factory

    def http_get(self, *, errors=None):
        errors = errors or {}

        def get(url, params=None, headers=None, cookies=None, timeout=None):
            assert wa.assert_complete_headers(headers), "必须使用 weread_auth 完整请求头"
            rid = str((params or {}).get("reviewId") or "")
            self.http_calls.append(rid)
            if rid in errors:
                err = errors[rid]
                if err == "skey_expired":
                    return FakeResp('{"errCode":-2012,"errMsg":"登录超时"}')
                return FakeResp("", status_code=int(str(err).replace("http_", "")))
            mid, idx = rid.rsplit("_WR", 1)
            return FakeResp(html_with(og_for(mid, int(idx)), BODY))

        return get

    def run(self, **overrides):
        args = dict(
            new_accounts_json=self.new_accounts, articles_jsonl=self.articles,
            batch_checkpoint=self.batch_checkpoint, config=self.config,
            state=self.state, ledger_dir=self.ledger, pending=self.pending,
            dead_letter=self.dead_letter, checkpoint=self.checkpoint,
            checkpoint_dir=self.checkpoint_dir, report=self.report,
            max_articles=2, max_seconds=300,
            db_reader=self.db_rows,
            gateway_factory=self.gateway_factory(),
            backfill_runner=lambda *a, **kw: {"ok": True, "pages": 1, "seen": 0,
                                              "new": 0, "reason_code": ""},
            http_get=self.http_get(),
            body_extractor=lambda html: html.split("<body>", 1)[-1].split("</body>", 1)[0],
            clock=_Clock(), sleep_fn=lambda _: None,
        )
        args.update(overrides)
        return sr.run_slice_continuation(**args)


class SliceRunnerTest(unittest.TestCase):
    def test_paged_continuation_handles_batch_done_and_unbatched_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp)
            calls = []
            real = bs.run_bounded_slice

            def spy(*a, **kw):
                calls.append((a[0], kw.get("max_articles"), kw.get("max_seconds")))
                return real(*a, **kw)

            report = fx.run(slice_runner=spy)
            self.assertEqual(report["status"], "OK")
            self.assertFalse(report["network_confirmed"])
            self.assertLessEqual(report["max_articles"], 30)
            self.assertLessEqual(report["max_seconds"], 300)
            self.assertEqual(len(report["finished"]), 3)
            self.assertIn("MP_WXS_2220000002", report["batch_done_accounts"])
            # A=4/2 + B=3/2 + C=2/2 => 2+2+1 = 5 bounded slices
            self.assertEqual(len(calls), 5)
            self.assertTrue(all(arts <= 30 and secs <= 300 for _m, arts, secs in calls))
            self.assertEqual(len(fx.ima_calls), 9)
            acc = gw.compute_accounting(fx.ledger / "url_ledger.jsonl")
            self.assertEqual(acc["unaccounted"], 0)
            self.assertEqual(acc["orphans"], 0)
            self.assertTrue(fx.report.is_file())
            self.assertEqual(json.loads(fx.report.read_text(encoding="utf-8"))["status"], "OK")

    def test_checkpoint_resume_without_duplicate_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp, accounts=[("MP_WXS_1110000001", "Account A", "batch_new")],
                               articles_per_account=[4])
            real = bs.run_bounded_slice
            count = [0]

            def interrupt_second_slice(*a, **kw):
                count[0] += 1
                if count[0] == 2:
                    raise KeyboardInterrupt("simulated interruption")
                return real(*a, **kw)

            with self.assertRaises(KeyboardInterrupt):
                fx.run(slice_runner=interrupt_second_slice)
            cp = json.loads(fx.checkpoint.read_text(encoding="utf-8"))
            self.assertEqual(cp["slices_run"], 1)
            self.assertEqual(len(fx.ima_calls), 2)
            acp = bs.load_slice_checkpoint(fx.checkpoint_dir / "MP_WXS_1110000001.json")
            self.assertEqual(len(acp["processed"]), 2)

            report = fx.run()
            self.assertEqual(report["status"], "OK")
            # slices_run 为本次执行片数；total_slices_run 为含检查点的累计
            self.assertEqual(report["slices_run"], 1)
            self.assertEqual(report["total_slices_run"], 2)
            self.assertEqual(len(fx.ima_calls), 4)
            self.assertEqual(len(fx.http_calls), 4)
            acc = gw.compute_accounting(fx.ledger / "url_ledger.jsonl")
            self.assertEqual(acc["unaccounted"], 0)

    def test_2012_circuit_break_stops_and_writes_run_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp)
            session = Path(tmp) / "weread_session.yaml"
            lic = Path(tmp) / "wx.lic"
            session.write_text("cookies:\n  wr_skey: OLD_SECRET\nskey: OLD_SECRET\n", encoding="utf-8")
            lic.write_text("weread_data:\n  accounts:\n  - cookie: 'wr_vid=1; wr_skey=OLD_SECRET'\n",
                           encoding="utf-8")
            report = fx.run(
                session_path=session, lic_path=lic, auth_circuit_break=2,
                http_get=fx.http_get(errors={aid_for("MP_WXS_1110000001", 1): "skey_expired",
                                             aid_for("MP_WXS_1110000001", 2): "skey_expired"}),
                cover_get=lambda *a, **kw: FakeResp(headers={}),
            )
            self.assertEqual(report["status"], "CIRCUIT_BREAK")
            self.assertTrue(report["circuit_break"])
            self.assertEqual(report["stopped_reason"], "CREDENTIAL_CIRCUIT_BREAK")
            self.assertFalse(report["network_confirmed"])
            self.assertEqual(len(report["finished"]), 0)
            self.assertTrue(fx.report.is_file())
            text = fx.report.read_text(encoding="utf-8")
            self.assertNotIn("OLD_SECRET", text)
            self.assertTrue(json.loads(text)["circuit_break"])

    def test_dead_letter_does_not_block_and_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp, accounts=[("MP_WXS_1110000001", "Account A", "batch_new")],
                               articles_per_account=[4])
            bad_rid = aid_for("MP_WXS_1110000001", 1)
            report = fx.run(http_get=fx.http_get(errors={bad_rid: "http_500"}))
            self.assertEqual(report["status"], "OK")
            self.assertEqual(len(fx.ima_calls), 3)
            dead = read_jsonl(fx.dead_letter)
            self.assertEqual(len(dead), 1)
            self.assertEqual(dead[0]["reason_code"], "http_500")
            self.assertEqual(dead[0]["review_id"], bad_rid)

    def test_dry_run_and_limits_and_max_accounts_max_slices(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp)
            report = fx.run(dry_run=True, max_articles=2, max_seconds=9999,
                            max_accounts=2, max_slices=3,
                            report=fx.tmp / "dry_report.json")
            self.assertEqual(report["status"], "MAX_SLICES_REACHED")
            self.assertEqual(report["stopped_reason"], "MAX_SLICES_REACHED")
            self.assertEqual(report["max_seconds"], 300)
            self.assertEqual(report["slices_run"], 3)
            # 第 3 片停在账号中途：仅真正处理完的账号计入 finished，未完成账号须可续跑
            self.assertEqual(len(report["finished"]), 1)
            self.assertIn("MP_WXS_1110000001", report["finished"])
            self.assertNotIn("MP_WXS_2220000002", report["finished"])
            self.assertEqual(len(fx.ima_calls), 0)
            self.assertFalse(report["network_confirmed"])
            clamped = fx.run(dry_run=True, max_articles=100, max_seconds=9999,
                             max_accounts=1, max_slices=1,
                             checkpoint=fx.tmp / "cp_clamped.json",
                             checkpoint_dir=fx.tmp / "cps_clamped",
                             report=fx.tmp / "dry_clamped.json")
            self.assertEqual(clamped["max_articles"], 30)
            self.assertEqual(clamped["max_seconds"], 300)
            self.assertEqual(clamped["slices_run"], 1)

    def test_default_queue_is_dynamic_not_hardcoded(self):
        parser = sr.build_parser()
        self.assertIsNone(parser.parse_args(["--articles-jsonl", "a.jsonl"]).max_accounts)
        src = (ROOT / "scripts" / "tools" / "weread_slice_runner.py").read_text(
            encoding="utf-8")
        self.assertNotIn("DEFAULT_MAX_ACCOUNTS = 54", src)
        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp)
            plan = fx.tmp / "plan.json"
            plan.write_text(json.dumps({
                "total_accounts": 2,
                "accounts": [{"mp_id": fx.accounts[2][0], "mp_name": fx.accounts[2][1]},
                             {"mp_id": fx.accounts[0][0], "mp_name": fx.accounts[0][1]}],
            }, ensure_ascii=False), encoding="utf-8")
            report = fx.run(new_accounts_json=None, plan_json=plan,
                            articles_jsonl=fx.articles, max_accounts=None,
                            max_articles=30)
            self.assertEqual(report["status"], "OK")
            self.assertEqual({x["mp_id"] for x in report["queue"]},
                             {fx.accounts[0][0], fx.accounts[2][0]})
            self.assertEqual(report["queue_total"], 2)
            self.assertEqual(len(report["finished"]), 2)
            # batches not in plan must not be imported
            seen_mids = {rid.split("_WR")[0] for rid in fx.http_calls}
            self.assertNotIn(fx.accounts[1][0], seen_mids)

    def test_zero_progress_is_not_pass_and_all_done_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp, accounts=[("MP_WXS_1110000001", "Account A", "batch_new")],
                               articles_per_account=[3])
            short = "https://mp.weixin.qq.com/s/shorttoken"

            def short_http(url, params=None, headers=None, cookies=None, timeout=None):
                assert wa.assert_complete_headers(headers)
                rid = str((params or {}).get("reviewId") or "")
                fx.http_calls.append(rid)
                mid, idx = rid.rsplit("_WR", 1)
                return FakeResp(html_with(short, BODY))

            report = fx.run(http_get=short_http, max_articles=2)
            self.assertEqual(report["status"], "NO_PROGRESS")
            self.assertEqual(len(fx.ima_calls), 0)

        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp, accounts=[("MP_WXS_1110000001", "Account A", "batch_new")],
                               articles_per_account=[3])
            first = fx.run(max_articles=30)
            self.assertEqual(first["status"], "OK")
            self.assertEqual(len(fx.ima_calls), 3)
            second = fx.run(max_articles=30)
            self.assertEqual(second["status"], "ALREADY_DONE")
            self.assertEqual(second["slices_run"], 0)
            self.assertEqual(len(fx.ima_calls), 3)

    def test_empty_catalog_is_not_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = RunnerFixture(tmp, accounts=[], articles_per_account=[])
            fx.new_accounts.write_text(json.dumps({"new_accounts": []}), encoding="utf-8")
            fx.articles.write_text("", encoding="utf-8")
            report = fx.run(max_articles=2)
            self.assertEqual(report["status"], "NO_PROGRESS")
            self.assertEqual(len(fx.ima_calls), 0)

    def test_cli_parser_contract(self):
        parser = sr.build_parser()
        args = parser.parse_args([
            "--new-accounts", "new_accounts.json", "--articles-jsonl", "articles.jsonl",
            "--batch-checkpoint", "batch.json", "--db", "db.db", "--config", "config.json",
            "--state", "state.json", "--ledger-dir", "ledger", "--checkpoint", "cp.json",
            "--checkpoint-dir", "cps", "--report", "run.json",
            "--max-articles", "30", "--max-seconds", "300",
            "--max-accounts", "54", "--max-slices", "100",
            "--plan-json", "plan.json",
            "--dry-run",
        ])
        self.assertTrue(args.dry_run)
        self.assertEqual(args.max_accounts, 54)
        self.assertEqual(args.max_slices, 100)
        self.assertEqual(args.checkpoint, "cp.json")
        self.assertEqual(args.report, "run.json")
        self.assertEqual(args.plan_json, "plan.json")


if __name__ == "__main__":
    unittest.main()
