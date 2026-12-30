#!/usr/bin/env python3
"""ledger_repair 固定修复入口测试（UNACCOUNTED_LEDGER 告警处置）。

锁定：卡住的 intent 只在有证据（state 已入库）时补 ok；证据不足时不动台账并报待人工确认；
所有写前先备份；只增不删；修复后会计不变量闭合；重复运行幂等。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import ledger_repair as lr  # noqa: E402
import write_gateway as gw  # noqa: E402

URL_A = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480001&idx=1&sn=aaa111"
URL_B = "https://mp.weixin.qq.com/s?__biz=MzA1MjM0&mid=2247480002&idx=1&sn=bbb222"
NOW = 1790000000


def write_ledger(path, rows):
    with Path(path).open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_rows(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()]


def intent_row(op_id, url, at, title="测试文章", review_id="MP_WXS_1_WRtest"):
    return {
        "at": at, "actor": "weread_bounded_slice", "channel": "weread_bounded_slice",
        "old_url": "", "new_url": url, "status": "intent", "op_id": op_id,
        "seq": 1, "reason_code": "",
        "meta": {"triple": "MzA1|1|1", "title": title, "account": "测试号",
                 "body_fp": "fp1", "review_id": review_id, "kb_id": "kb-test",
                 "folder_id": "kb-test"},
    }


class LedgerRepairTest(unittest.TestCase):
    def _fixture(self, tmp, state_has_url=False):
        root = Path(tmp)
        ledger = root / "url_ledger.jsonl"
        state = root / "state.json"
        write_ledger(ledger, [intent_row("op-1", URL_A, NOW - 600)])
        state.write_text(json.dumps({
            "imported": ({URL_A: {"title": "测试文章", "account": "测试号"}}
                         if state_has_url else {})
        }, ensure_ascii=False), encoding="utf-8")
        return ledger, state

    def test_scan_ignores_fresh_in_flight_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=True)
            write_ledger(ledger, [intent_row("op-1", URL_A, NOW - 10)])
            rep = lr.repair_ledger(str(ledger), str(state), now=NOW, dry_run=True)
            self.assertEqual(rep["stuck"], [])
            self.assertEqual(rep["open_before"], 1)
            self.assertEqual(rep["applied"], [])

    def test_scan_reports_stuck_intent_with_state_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=True)
            code = lr.main(["scan", "--ledger", str(ledger), "--state", str(state),
                            "--now", str(NOW), "--json"])
            self.assertEqual(code, 1)
            rep = lr.repair_ledger(str(ledger), str(state), now=NOW, dry_run=True)
            self.assertEqual(len(rep["stuck"]), 1)
            self.assertEqual(rep["stuck"][0]["verdict"], "IMPORTED_IN_STATE")
            self.assertEqual(rep["stuck"][0]["action"], "append_ok")

    def test_repair_in_state_appends_ok_with_backup_and_closes_accounting(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=True)
            original = ledger.read_text(encoding="utf-8")
            rep = lr.repair_ledger(str(ledger), str(state), now=NOW,
                                   backup_dir=str(Path(tmp) / "backups"))
            self.assertTrue(rep["ok"])
            self.assertTrue(rep["applied"])
            self.assertEqual(rep["accounting_before"]["unaccounted"], 1)
            self.assertFalse(rep["accounting_before"]["all_ok"])
            self.assertEqual(rep["accounting_after"]["unaccounted"], 0)
            self.assertTrue(rep["accounting_after"]["all_ok"])
            rows = read_rows(ledger)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["status"], "intent")
            self.assertEqual(rows[1]["status"], "ok")
            self.assertEqual(rows[1]["op_id"], "op-1")
            self.assertEqual(rows[1]["seq"], 2)
            self.assertEqual(rows[1]["reason_code"], "IMPORTED")
            self.assertEqual(rows[1]["new_url"], URL_A)
            self.assertEqual(rows[1]["meta"]["review_id"], "MP_WXS_1_WRtest")
            backup = Path(rep["backup"])
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_text(encoding="utf-8"), original)
            # 原 intent 行未被改写
            self.assertEqual(ledger.read_text(encoding="utf-8").splitlines()[0],
                             original.splitlines()[0])

    def test_repair_not_in_state_requires_review_and_does_not_mutate(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=False)
            original = ledger.read_text(encoding="utf-8")
            rep = lr.repair_ledger(str(ledger), str(state), now=NOW)
            self.assertFalse(rep["ok"])
            self.assertEqual(rep["applied"], [])
            self.assertEqual(len(rep["needs_review"]), 1)
            self.assertEqual(rep["needs_review"][0]["verdict"], "NEEDS_REVIEW")
            self.assertEqual(rep["needs_review"][0]["note"], "NOT_IN_STATE_NO_EVIDENCE")
            self.assertEqual(ledger.read_text(encoding="utf-8"), original)
            self.assertEqual(lr.main(["repair", "--ledger", str(ledger), "--state", str(state),
                                      "--now", str(NOW), "--json"]), 1)

    def test_repair_not_in_state_assume_not_imported_appends_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=False)
            rep = lr.repair_ledger(str(ledger), str(state), now=NOW,
                                   assume_not_imported=True)
            self.assertTrue(rep["ok"])
            rows = read_rows(ledger)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["status"], "fail")
            self.assertEqual(rows[1]["reason_code"], "INTERRUPTED_NOT_IMPORTED")
            self.assertEqual(rows[1]["op_id"], "op-1")
            self.assertEqual(rep["accounting_after"]["unaccounted"], 0)
            self.assertTrue(rep["accounting_after"]["all_ok"])

    def test_repair_idempotent_second_run_no_new_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=True)
            first = lr.repair_ledger(str(ledger), str(state), now=NOW,
                                     backup_dir=str(Path(tmp) / "b"))
            self.assertTrue(first["ok"])
            rows_after_first = ledger.read_text(encoding="utf-8")
            second = lr.repair_ledger(str(ledger), str(state), now=NOW,
                                      backup_dir=str(Path(tmp) / "b"))
            self.assertTrue(second["ok"])
            self.assertEqual(second["stuck"], [])
            self.assertEqual(second["applied"], [])
            self.assertEqual(ledger.read_text(encoding="utf-8"), rows_after_first)

    def test_dry_run_plans_without_writing_or_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=True)
            original = ledger.read_text(encoding="utf-8")
            rep = lr.repair_ledger(str(ledger), str(state), now=NOW,
                                   backup_dir=str(Path(tmp) / "b"), dry_run=True)
            self.assertTrue(rep["ok"])
            self.assertTrue(rep["dry_run"])
            self.assertEqual(len(rep["plan"]), 1)
            self.assertEqual(rep["applied"], [])
            self.assertEqual(ledger.read_text(encoding="utf-8"), original)
            self.assertFalse((Path(tmp) / "b").exists())

    def test_superseded_by_other_ok_goes_to_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=False)
            ok = {"at": NOW - 500, "actor": "write_gateway", "channel": "c",
                  "old_url": "", "new_url": URL_A, "status": "ok", "op_id": "op-2",
                  "seq": 2, "reason_code": "IMPORTED", "meta": {"review_id": "MP_WXS_1_WRtest"}}
            write_ledger(ledger, [intent_row("op-1", URL_A, NOW - 600), ok])
            rep = lr.repair_ledger(str(ledger), str(state), now=NOW)
            self.assertFalse(rep["ok"])
            self.assertEqual(rep["needs_review"][0]["note"], "SUPERSEDED_BY_OTHER_OK")
            self.assertEqual(rep["needs_review"][0]["other_ok_op_ids"], ["op-2"])

    def test_explicit_op_id_selects_young_intent_and_cli_parser(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=True)
            write_ledger(ledger, [intent_row("op-1", URL_A, NOW - 5)])
            rep = lr.repair_ledger(str(ledger), str(state), now=NOW, dry_run=True,
                                   op_ids=["op-1"])
            self.assertEqual(len(rep["stuck"]), 1)
            parser = lr.build_parser()
            args = parser.parse_args(["scan", "--ledger", "l.jsonl", "--state", "s.json"])
            self.assertEqual(args.command, "scan")
            self.assertIn("repair", parser.format_help())

    def test_corrupt_ledger_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, state = self._fixture(tmp, state_has_url=True)
            ledger.write_text("{not-json}\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                lr.repair_ledger(str(ledger), str(state), now=NOW)
            self.assertEqual(lr.main(["scan", "--ledger", str(ledger), "--state", str(state)]), 2)

    def test_accounting_helper_matches_gateway_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            root.mkdir()
            ledger = root / gw.URL_LEDGER
            write_ledger(ledger, [intent_row("op-1", URL_A, NOW - 600)])
            acc = lr.accounting(str(ledger))
            self.assertEqual(acc["unaccounted"], 1)
            self.assertFalse(acc["all_ok"])
            rows = read_rows(ledger)
            self.assertEqual(rows[0]["status"], "intent")


if __name__ == "__main__":
    unittest.main()
