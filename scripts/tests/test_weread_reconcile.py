#!/usr/bin/env python3
"""三份对账清单与历史存量验收报告（#48）离线故障注入回归测试。

全程系统 temp + 注入 fixture，不联网、不写真实 state / url_ledger / config。
锁定以下口径：
- ① 书架订阅与既有订阅配置单向差集（只增不删、无反向删除）
- ② 微信读书库正文与 og:url 覆盖（分母不可得账号单列且不计入完成率）
- ③ IMA 库存与写入台账对齐（unaccounted=0、重复判重均为 ALREADY_DONE）
- 例外清单覆盖付费试读 / og:url 缺失进 pending / 单篇死信 / 分母不可得
- unaccounted!=0 时验收结论为「不可进入持续增量固化」
- 离线 fixture 不得伪造 network_confirmed=true
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weread_reconcile as rc  # noqa: E402
import write_gateway as gw  # noqa: E402

KB_ID = "ima_kb_" + "TESTFAKE"
BODY = "公开正文内容足够长，用于测试对账覆盖、判重与台账会计一致性。" * 12
NEW = [("MP_WXS_1110000001", "New A"), ("MP_WXS_2220000002", "New B")]
OLD = [("MP_WXS_9000000001", "Old A"), ("MP_WXS_9000000002", "Old B")]


def og_for(mid, idx):
    suffix = str(abs(hash(mid)) % 900000 + 100000)
    return (f"https://mp.weixin.qq.com/s?__biz=MzA1MjM0{suffix}&mid=224748{idx:04d}"
            f"&idx=1&sn=sn{suffix}{idx:04d}")


def aid_for(mid, idx):
    return f"{mid}_WR{idx:04d}"


def quad_for(og):
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(og).query)
    return {"__biz": q["__biz"][0], "mid": q["mid"][0],
            "idx": q["idx"][0], "sn": q["sn"][0]}


def read_jsonl(path):
    p = Path(path)
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def write_jsonl(path, rows):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                 encoding="utf-8")


class ReconcileFixture:
    def __init__(self, tmp, per_account=2):
        self.tmp = Path(tmp)
        self.per_account = per_account
        self.out = self.tmp / "out"
        self.shelf = self.tmp / "shelf.json"
        self.config = self.tmp / "config.json"
        self.feeds = self.tmp / "feeds.json"
        self.articles = self.tmp / "new_account_articles.jsonl"
        self.og_index = self.tmp / "og_index.jsonl"
        self.db = self.tmp / "db.db"
        self.account_status = self.tmp / "account_status.json"
        self.ledger = self.tmp / "ledger"
        self.state = self.ledger / "state.json"
        self.pending = self.ledger / "pending_urls.jsonl"
        self.dead_letter = self.ledger / "weread_dead_letter.jsonl"
        self.inventory = self.tmp / "ima_inventory.jsonl"
        self.inventory_keys = self.tmp / "ima_inventory_keys.jsonl"
        self.ledger.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"imported": {}}, ensure_ascii=False), encoding="utf-8")
        self.ima_calls = []
        self.items = []

        self.shelf.write_text(json.dumps({
            "books": ([{"bookId": mid, "title": name} for mid, name in NEW + OLD]),
        }, ensure_ascii=False), encoding="utf-8")
        self.config.write_text(json.dumps({
            "knowledge_base": {"kb_id": KB_ID},
            "accounts": [{"name": name} for _mid, name in OLD],
        }, ensure_ascii=False), encoding="utf-8")
        self.feeds.write_text(json.dumps([mid for mid, _name in OLD], ensure_ascii=False),
                              encoding="utf-8")

        art_rows, og_rows, db_rows = [], [], []
        con = sqlite3.connect(str(self.db))
        con.execute("create table articles (id text, mp_id text, title text, url text, "
                    "status int, has_content int, publish_time int)")
        for mid, name in NEW:
            arts = []
            for idx in range(1, per_account + 1):
                og = og_for(mid, idx)
                aid = aid_for(mid, idx)
                title = f"{mid}-T{idx}"
                arts.append({"aid": aid, "title": title, "link": og})
                og_rows.append({"aid": aid, "mp_id": mid, "mp_name": name,
                                "title": title, "og_url": og, "err": ""})
                db_rows.append((aid + "_TRUNCATED", mid, title, og, 1, 1, idx))
                self.items.append({"mp_id": mid, "mp_name": name, "review_id": aid,
                                   "title": title, "og_url": og, "body": BODY})
            art_rows.append({"mp_id": mid, "mp_name": name, "articles": arts})
        con.executemany("insert into articles values (?,?,?,?,?,?,?)", db_rows)
        con.commit()
        con.close()
        write_jsonl(self.articles, art_rows)
        write_jsonl(self.og_index, og_rows)
        self.account_status.write_text(json.dumps({
            "schema_version": "weread-enumerate/v1", "network_confirmed": False,
            "counts": {"total": len(NEW), "complete": len(NEW),
                       "denominator_unavailable": 0, "incomplete": 0},
            "accounts": [{"account_id": mid, "account_name": name, "status": "complete",
                          "complete": True} for mid, name in NEW],
        }, ensure_ascii=False), encoding="utf-8")

        # 用真实 write_gateway 建立一致的 state / url_ledger 基线
        def ima_call(method, body):
            self.ima_calls.append((method, body))
            url = body["urls"][0]
            return {"code": 0, "data": {"results": {
                url: {"ret_code": 0, "media_id": "media-" + str(len(self.ima_calls))}}}}

        gate = gw.WriteGateway(
            ima_call=ima_call, state_path=self.state, ledger_dir=self.ledger,
            kb_id=KB_ID, actor="test_reconcile",
            channel_prefix="weread_bounded_slice", sleep_fn=lambda _: None,
        )
        for item in self.items:
            res = gate.import_item(item)
            assert res["status"] == "ok", res

        inv_rows, key_rows = [], []
        for idx, item in enumerate(self.items, 1):
            mid = "media-" + str(idx)
            inv_rows.append({"kb_id": KB_ID, "kb_name": "test", "media_id": mid,
                             "title": item["title"], "parent_folder_id": "root",
                             "media_type": "article"})
            key_rows.append({"media_id": mid, "title": item["title"],
                             "kb_name": "test", "quad": quad_for(item["og_url"])})
        write_jsonl(self.inventory, inv_rows)
        write_jsonl(self.inventory_keys, key_rows)

    def run(self, **overrides):
        args = dict(
            shelf_json=self.shelf, config_json=self.config, feeds_json=self.feeds,
            articles_jsonl=self.articles, og_index_jsonl=self.og_index, db=self.db,
            account_status_json=self.account_status,
            pending=self.pending, dead_letter=self.dead_letter,
            state=self.state, ledger_dir=self.ledger,
            inventory=self.inventory, inventory_keys=self.inventory_keys,
            out_dir=self.out, report=self.out / "acceptance_report.json",
            require_network_confirmed=False,
        )
        args.update(overrides)
        return rc.run_reconciliation(**args)


class ReconcileTest(unittest.TestCase):
    def test_three_lists_and_acceptance_report_green(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp)
            res = fx.run()
            diff = res["subscription_diff"]
            self.assertTrue(diff["only_additive"])
            self.assertEqual(diff["reverse_deletions"], [])
            self.assertEqual([x["mp_id"] for x in diff["new_accounts"]], [m for m, _ in NEW])
            cov = res["coverage"]
            self.assertEqual(cov["counts"]["total_known"], 4)
            self.assertEqual(cov["counts"]["covered"], 4)
            self.assertEqual(cov["completion_rate"], 1.0)
            align = res["ima_alignment"]
            self.assertEqual(align["accounting"]["unaccounted"], 0)
            self.assertTrue(align["accounting"]["all_ok"])
            self.assertEqual(align["duplicate_check"]["duplicate_groups"], 0)
            self.assertEqual(align["duplicate_verdicts"]["checked"], 4)
            self.assertEqual(align["duplicate_verdicts"]["ALREADY_DONE"], 4)
            self.assertTrue(align["duplicate_verdicts"]["all_already_done"])
            acc = res["acceptance"]
            self.assertFalse(acc["network_confirmed"])
            # 未联网确认不得给出可启用结论：显式待线上确认
            self.assertEqual(acc["conclusion"], rc.CONCLUSION_PENDING)
            self.assertEqual(acc["conclusion"], "BLOCKED_PENDING_ONLINE_ACCEPTANCE")
            self.assertFalse(acc["can_enter_continuous_incremental"])
            self.assertEqual(acc["unmet_items"], [])
            self.assertTrue(acc["checks"]["denominator_unavailable_excluded"])
            for name in ("01_subscription_diff.json", "02_weread_coverage.json",
                         "03_ima_alignment.json", "exceptions.jsonl",
                         "acceptance_report.json"):
                self.assertTrue((fx.out / name).is_file(), name)
            online = fx.run(data_source="online", network_confirmed=True,
                            require_network_confirmed=True)
            self.assertTrue(online["acceptance"]["network_confirmed"])
            self.assertEqual(online["acceptance"]["conclusion"], "可进入持续增量固化")
            self.assertTrue(online["acceptance"]["can_enter_continuous_incremental"])

    def test_all_denominator_unavailable_is_null_rate_not_zero_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp, per_account=1)
            status = json.loads(fx.account_status.read_text(encoding="utf-8"))
            status["counts"]["denominator_unavailable"] = len(NEW)
            status["counts"]["complete"] = 0
            for row in status["accounts"]:
                row.update({"status": "denominator_unavailable_-2012", "complete": False,
                            "evidence": {"error": "errcode_-2012"}})
            fx.account_status.write_text(json.dumps(status, ensure_ascii=False),
                                         encoding="utf-8")
            res = fx.run()
            cov = res["coverage"]
            self.assertIsNone(cov["completion_rate"])
            self.assertEqual(cov["completion_rate_display"], "N/A")
            self.assertEqual(cov["counts"]["total_known"], 0)
            self.assertEqual(cov["counts"]["denominator_unavailable_accounts"], len(NEW))
            self.assertTrue(cov["denominator_unavailable_excluded"])
            for acc in cov["accounts"]:
                self.assertIsNone(acc["completion_rate"])
            acceptance = res["acceptance"]
            self.assertFalse(acceptance["can_enter_continuous_incremental"])
            self.assertIn("NO_EFFECTIVE_DENOMINATOR", acceptance["unmet_items"])
            self.assertNotIn("COMPLETION_RATE_BELOW_THRESHOLD", acceptance["unmet_items"])
            self.assertIsNone(acceptance["checks"]["completion_rate"])
            self.assertEqual(acceptance["checks"]["completion_rate_display"], "N/A")

    def test_denominator_unavailable_excluded_flag_computed_and_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp, per_account=1)
            res = fx.run()
            cov = res["coverage"]
            self.assertTrue(cov["denominator_unavailable_excluded"])
            sub = res["subscription_diff"]
            align = res["ima_alignment"]
            bad_cov = dict(cov, denominator_unavailable_excluded=False)
            acceptance = rc.build_acceptance(
                subscription_diff=sub, coverage=bad_cov, ima_alignment=align,
                exceptions=[], data_source="online", network_confirmed=True)
            self.assertFalse(acceptance["checks"]["denominator_unavailable_excluded"])
            self.assertIn("DENOMINATOR_UNAVAILABLE_NOT_EXCLUDED", acceptance["unmet_items"])
            self.assertFalse(acceptance["can_enter_continuous_incremental"])

    def test_fault_injection_requires_checks_output_clean_and_self_test_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp, per_account=1)
            base = fx.run()
            kwargs = dict(subscription_diff=base["subscription_diff"],
                          coverage=base["coverage"], ima_alignment=base["ima_alignment"],
                          exceptions=base["exceptions"], data_source="online",
                          network_confirmed=True)
            fail = rc.build_acceptance(checks_output="[FAIL] INJECTED\nFAIL=1\n", **kwargs)
            self.assertIn("OFFLINE_CHECKS_FAIL", fail["unmet_items"])
            self.assertFalse(fail["can_enter_continuous_incremental"])
            unverified = rc.build_acceptance(checks_output="[SKIP] CORE_ITEM\n", **kwargs)
            self.assertIn("OFFLINE_CHECKS_FAIL", unverified["unmet_items"])
            self.assertEqual(rc.self_test(), 0)
            self.assertEqual(rc.main(["--self-test"]), 0)

    def test_subscription_diff_one_way_without_reverse_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp)
            # 书架减少一个既有号 + 配置多一个不在书架的号，均不得产生反向删除
            shelf = json.loads(fx.shelf.read_text(encoding="utf-8"))
            shelf["books"] = [b for b in shelf["books"] if b["bookId"] != OLD[1][0]]
            fx.shelf.write_text(json.dumps(shelf, ensure_ascii=False), encoding="utf-8")
            cfg = json.loads(fx.config.read_text(encoding="utf-8"))
            cfg["accounts"] = [a for a in cfg["accounts"] if a["name"] != OLD[0][1]]
            cfg["accounts"].append({"name": "ConfigOnlyGhost"})
            fx.config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            excl = fx.tmp / "exclude.json"
            excl.write_text(json.dumps({"exclude": [NEW[1][0]]}, ensure_ascii=False),
                            encoding="utf-8")
            diff = fx.run(exclude_config=excl)["subscription_diff"]
            self.assertTrue(diff["only_additive"])
            self.assertEqual(diff["reverse_deletions"], [])
            self.assertEqual([x["mp_id"] for x in diff["new_accounts"]], [NEW[0][0]])
            self.assertEqual([x["mp_id"] for x in diff["excluded"]], [NEW[1][0]])
            self.assertIn(OLD[0][0], [x["mp_id"] for x in diff["config_only"]])
            payload = json.loads((fx.out / "01_subscription_diff.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["reverse_deletions"], [])

    def test_denominator_unavailable_excluded_from_completion_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp, per_account=1)
            # 追加一个分母不可得账号；其文章不进入完成率分子/分母
            bad_mid, bad_name = "MP_WXS_4440000004", "AuthBroken"
            rows = read_jsonl(fx.articles)
            rows.append({"mp_id": bad_mid, "mp_name": bad_name,
                         "articles": [{"aid": aid_for(bad_mid, 1), "title": "X1", "link": ""}]})
            write_jsonl(fx.articles, rows)
            status = json.loads(fx.account_status.read_text(encoding="utf-8"))
            status["counts"]["denominator_unavailable"] = 1
            status["accounts"].append({
                "account_id": bad_mid, "account_name": bad_name,
                "status": "denominator_unavailable_-2012", "complete": False,
                "evidence": {"error": "errcode_-2012"},
            })
            fx.account_status.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
            res = fx.run()
            cov = res["coverage"]
            self.assertEqual(cov["counts"]["total_known"], 2)
            self.assertEqual(cov["completion_rate"], 1.0)
            self.assertIn(bad_mid, cov["excluded_from_rate"])
            self.assertEqual([x["account_id"] for x in cov["denominator_unavailable_accounts"]],
                             [bad_mid])
            self.assertTrue(any(e["category"] == "denominator_unavailable"
                                and e["mp_id"] == bad_mid for e in res["exceptions"]))

    def test_dead_letter_pending_paywall_enter_exceptions(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp, per_account=2)
            first = fx.items[0]
            write_jsonl(fx.pending, [{"status": "pending", "old_url": "https://mp.weixin.qq.com/s/short",
                                      "title": "PendingOne", "mp_id": first["mp_id"],
                                      "review_id": first["review_id"],
                                      "reason_code": "REJECT_SHORT_LINK"}])
            write_jsonl(fx.dead_letter, [{"status": "dead_letter", "mp_id": first["mp_id"],
                                          "review_id": aid_for(first["mp_id"], 2),
                                          "title": "FailedOne", "reason_code": "http_500"}])
            ledger_rows = read_jsonl(fx.ledger / "url_ledger.jsonl")
            for row in ledger_rows:
                if row.get("status") == "ok" and row.get("new_url") == first["og_url"]:
                    row.setdefault("meta", {})["paywall_marker"] = True
            write_jsonl(fx.ledger / "url_ledger.jsonl", ledger_rows)
            res = fx.run()
            cats = {e["category"] for e in res["exceptions"]}
            self.assertIn("paywall_excerpt", cats)
            self.assertIn("og_url_missing", cats)
            self.assertIn("article_failed", cats)
            pending_exc = [e for e in res["exceptions"] if e["category"] == "og_url_missing"]
            self.assertTrue(all(e["disposition"] == "pending" for e in pending_exc))
            self.assertEqual(res["coverage"]["counts"]["pending"], 1)
            self.assertEqual(res["coverage"]["counts"]["dead_letter"], 1)
            self.assertEqual(res["coverage"]["counts"]["paywall_excerpt"], 1)
            self.assertEqual(len(read_jsonl(fx.out / "exceptions.jsonl")),
                             len(res["exceptions"]))

    def test_unaccounted_nonzero_forbids_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp, per_account=1)
            gw.append_jsonl(fx.ledger / "url_ledger.jsonl", {
                "at": "2026-12-25T00:00:00+00:00", "op_id": "orphan_intent_for_test",
                "status": "intent", "channel": "weread_bounded_slice",
                "new_url": og_for(NEW[0][0], 9), "meta": {},
            })
            res = fx.run()
            self.assertEqual(res["ima_alignment"]["accounting"]["unaccounted"], 1)
            acc = res["acceptance"]
            self.assertEqual(acc["conclusion"], "不可进入持续增量固化")
            self.assertFalse(acc["can_enter_continuous_incremental"])
            self.assertTrue(any("UNACCOUNTED" in x for x in acc["unmet_items"]))

    def test_network_confirmed_never_faked_on_offline_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = ReconcileFixture(tmp, per_account=1)
            res = fx.run(network_confirmed=True, data_source="offline_fixture",
                         require_network_confirmed=True)
            self.assertFalse(res["acceptance"]["network_confirmed"])
            self.assertIn("NETWORK_NOT_CONFIRMED", res["acceptance"]["unmet_items"])
            self.assertEqual(res["acceptance"]["conclusion"], "不可进入持续增量固化")

    def test_cli_parser_contract(self):
        parser = rc.build_parser()
        args = parser.parse_args([
            "--out-dir", "out", "--report", "out/report.json",
            "--shelf-json", "shelf.json", "--config-json", "config.json",
            "--feeds-json", "feeds.json", "--articles-jsonl", "articles.jsonl",
            "--og-index-jsonl", "og.jsonl", "--db", "db.db",
            "--state", "state.json", "--ledger-dir", "ledger",
            "--inventory", "inv.jsonl", "--inventory-keys", "keys.jsonl",
            "--require-network-confirmed",
        ])
        self.assertEqual(args.out_dir, "out")
        self.assertTrue(args.require_network_confirmed)
        self.assertFalse(parser.parse_args(["--out-dir", "out",
                                            "--allow-offline-acceptance"]).require_network_confirmed)
        self.assertEqual(args.ledger_dir, "ledger")
        self.assertFalse(parser.parse_args(["--out-dir", "out"]).network_confirmed)


if __name__ == "__main__":
    unittest.main()
