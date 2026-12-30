#!/usr/bin/env python3
"""pipeline_status 离线测试：只读汇总各计数与错误路径。"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/tools"))
import pipeline_status as ps  # noqa: E402


class PipelineStatusTest(unittest.TestCase):
    def _fixture(self, td):
        root = Path(td)
        (root / "data" / "monitor").mkdir(parents=True)
        (root / "data" / "monitor" / "state.json").write_text(
            json.dumps({"imported": {"a": {}, "b": {}}}), encoding="utf-8")
        ledger = root / "_automation_runs" / "ledger"
        ledger.mkdir(parents=True)
        rows = [
            {"at": "2026-12-26T00:00:00Z", "actor": "test", "channel": "test",
             "op_id": "op1", "status": "intent"},
            {"at": "2026-12-26T00:00:01Z", "actor": "test", "channel": "test",
             "op_id": "op1", "status": "ok"},
        ]
        (ledger / "url_ledger.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        (ledger / "pending_urls.jsonl").write_text(
            json.dumps({"old_url": "u1"}) + "\n", encoding="utf-8")
        inv = root / "_automation_runs" / "2026-12-17" / "reconcile"
        inv.mkdir(parents=True)
        (inv / "ima_inventory_keys_20261225.jsonl").write_text(
            "k1\nk2\nk3\n", encoding="utf-8")
        return root

    def test_collect_reports_counts(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._fixture(td)
            r = ps.collect(root)
        self.assertEqual(r["state"]["imported_count"], 2)
        self.assertEqual(r["ledger"]["identified"], 1)
        self.assertEqual(r["ledger"]["ok"], 1)
        self.assertEqual(r["ledger"]["unaccounted"], 0)
        self.assertTrue(r["ledger"]["all_ok"])
        self.assertEqual(r["pending"]["count"], 1)
        self.assertEqual(r["inventory"]["rows"], 3)
        self.assertTrue(r["inventory"]["path"].endswith("ima_inventory_keys_20261225.jsonl"))
        self.assertIn("2026-12-17", r["latest_runs"])

    def test_missing_files_are_null_not_errors(self):
        with tempfile.TemporaryDirectory() as td:
            r = ps.collect(Path(td))
        self.assertIsNone(r["pending"]["count"])
        self.assertIsNone(r["inventory"]["rows"])
        self.assertTrue(r["state"]["exists"] is False)
        self.assertTrue(r["ledger"]["exists"] is False)

    def test_main_prints_json_and_handles_missing_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._fixture(td)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ps.main(["--run-root", str(root)])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["state"]["imported_count"], 2)
            self.assertEqual(ps.main(["--run-root", str(Path(td) / "missing")]), 2)


if __name__ == "__main__":
    unittest.main()
