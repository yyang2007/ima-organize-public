#!/usr/bin/env python3
"""weekly_reports 只读统计口径单测（窗口、台账会计、待删清单）。"""
import json
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weekly_reports as wr  # noqa: E402


class WeeklyReportsTest(unittest.TestCase):
    def test_last_week_window(self):
        start, end = wr.last_week_window(date(2026, 12, 28))  # Monday
        self.assertEqual(start, datetime(2026, 12, 21, 0, 0, 0))
        self.assertEqual(end, datetime(2026, 12, 28, 0, 0, 0))
        start2, end2 = wr.last_week_window("2026-12-30")  # Wednesday
        self.assertEqual((start2, end2), (start, end))

    def test_accounting_and_delete_list(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ledger = base / "ledger"
            ledger.mkdir()
            rows = [
                {"at": 1797800000, "row_type": "intent", "status": "intent"},
                {"at": 1797800001, "row_type": "ok", "status": "ok"},
                {"at": 1797800002, "row_type": "fail", "status": "fail", "fail_resolved": False},
            ]
            (ledger / "url_ledger.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            acc = wr._accounting(ledger / "url_ledger.jsonl")
            self.assertEqual(acc["unaccounted"], 0)
            self.assertEqual(acc["fail_open"], 1)

            keys = base / "keys.jsonl"
            keys.write_text(json.dumps({"media_id": "old-1"}) + "\n"
                            + json.dumps({"media_id": "other"}) + "\n", encoding="utf-8")
            (ledger / "move_ledger.jsonl").write_text(
                json.dumps({"status": "ok", "old_media_id": "old-1",
                            "new_media_id": "new-1", "title": "t", "at": 1797800000}) + "\n"
                + json.dumps({"status": "ok", "old_media_id": "gone-2",
                              "new_media_id": "new-2", "title": "t2", "at": 1797800000}) + "\n"
                + json.dumps({"status": "intent", "old_media_id": "old-1"}) + "\n",
                encoding="utf-8")
            rep = wr.build_delete_list(keys_path=keys, ledger_dir=ledger)
            self.assertEqual(rep["candidate_count"], 1)
            self.assertEqual(rep["candidates"][0]["old_media_id"], "old-1")
            md = wr.render_delete_md(rep)
            self.assertIn("old-1", md)
            self.assertIn("不自动删除", md)

    def test_render_html_has_four_blocks(self):
        start, end = wr.last_week_window(date(2026, 12, 28))
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ledger = base / "ledger"
            ledger.mkdir()
            (base / "state.json").write_text(json.dumps({"imported": {"a": 1}}), encoding="utf-8")
            (base / "pause.json").write_text(json.dumps({"paused": False}), encoding="utf-8")
            (base / "rules.json").write_text(json.dumps({"version": "v6", "rules": [1, 2]}),
                                             encoding="utf-8")
            (base / "keys.jsonl").write_text("", encoding="utf-8")
            data = wr.build_dashboard_data(
                start=start, end=end, state_path=base / "state.json",
                ledger_dir=ledger, keys_path=base / "keys.jsonl",
                run_root=base, rules_path=base / "rules.json", pause_path=base / "pause.json")
            h = wr.render_html(data)
            for title in ("关键数字总览", "规则匹配质量", "待我处理清单", "异常与运行状态"):
                self.assertIn(title, h)
            self.assertIn("2026-12-21T00:00:00", h)


if __name__ == "__main__":
    unittest.main()
