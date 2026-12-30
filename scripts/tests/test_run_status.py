#!/usr/bin/env python3
"""run_status.py 只读状态聚合单测。"""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import run_status as rs  # noqa: E402


class RunStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.run = self.root / "_automation_runs" / "2099-01-01"
        self.run.mkdir(parents=True)
        self.now = time.time()
        (self.run / "quota_state.json").write_text(json.dumps({
            "cooldown_until": self.now + 600,
            "cooldown_reason": "WEREAD_RATE_LIMIT_2012",
            "day": "2099-01-01", "day_count": 303,
            "limits": {"daily_limit": 1500},
        }), encoding="utf-8")
        (self.run / "plan_b_wait_state.json").write_text(json.dumps({
            "current_step": "wait_cooldown", "shelf_ok": True,
            "skey_expired": False, "updated_at": "2099-01-01 12:00:00",
            "code_fingerprint": {"a.py": "abc"},
        }), encoding="utf-8")
        (self.run / "articles_limit_state.json").write_text(json.dumps({
            "blocked_until": self.now + 120, "reason_code": "-2041",
        }), encoding="utf-8")
        (self.run / "plan_b_wait_restart.log").write_text(
            "\n".join("BEAT %d" % i for i in range(6)) + "\n", encoding="utf-8")
        (self.run / "monitor_events.jsonl").write_text("EVENT_A\nEVENT_B\n", encoding="utf-8")
        (self.run / "run_manifest.json").write_text(json.dumps({
            "G3B4ya": {"pid": 1234, "script": "wait_plan_b_and_finish.py"},
        }), encoding="utf-8")
        (self.root / "data" / "monitor").mkdir(parents=True)
        (self.root / "data" / "monitor" / "state.json").write_text(
            json.dumps({"imported": {"a": 1, "b": 2}}), encoding="utf-8")
        (self.root / "_automation_runs" / "ledger").mkdir(parents=True)
        (self.root / "_automation_runs" / "ledger" / "pending_urls.jsonl").write_text(
            '{"url":"u1"}\n{"url":"u2"}\n', encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _snapshot(self):
        return {str(p.relative_to(self.root)): (p.stat().st_size, p.stat().st_mtime_ns)
                for p in sorted(self.root.rglob("*")) if p.is_file()}

    def test_collect_aggregates_and_is_read_only(self):
        before = self._snapshot()
        d = rs.collect(self.root, include_processes=False)
        self.assertEqual(self._snapshot(), before, "run_status 不得写任何文件")
        self.assertEqual(d["run_dir"], str(self.run))
        self.assertEqual(d["cooldown"]["day_count"], 303)
        self.assertGreater(d["cooldown"]["remaining_sec"], 590)
        self.assertEqual(d["cooldown"]["reason"], "WEREAD_RATE_LIMIT_2012")
        self.assertEqual(d["waiter"]["current_step"], "wait_cooldown")
        self.assertEqual(d["waiter"]["watched_files"], 1)
        self.assertEqual(d["waiter"]["heartbeat_tail"], ["BEAT 3", "BEAT 4", "BEAT 5"])
        self.assertEqual(d["articles_limit"]["reason_code"], "-2041")
        self.assertIn("G3B4ya", d["manifest"])
        self.assertEqual(d["pipeline"]["state_imported_count"], 2)
        self.assertEqual(d["pipeline"]["pending_count"], 2)
        self.assertIn("wait_cooldown", rs.summary(d))

    def test_discover_run_dir_explicit_and_auto(self):
        self.assertEqual(rs.discover_run_dir(self.root), self.run)
        self.assertEqual(rs.discover_run_dir(self.root, "2099-01-01"), self.run)

    def test_cli_json_and_bad_root(self):
        script = ROOT / "scripts" / "tools" / "run_status.py"
        p = subprocess.run(
            [sys.executable, str(script), "--root", str(self.root),
             "--no-processes", "--json"],
            capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual(d["cooldown"]["day_count"], 303)
        bad = subprocess.run(
            [sys.executable, str(script), "--root", str(self.root / "missing")],
            capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)

    def test_collect_schema2_scopes_without_legacy_articles_file(self):
        run2 = self.root / "_automation_runs" / "2099-01-02"
        run2.mkdir(parents=True)
        (run2 / "quota_state.json").write_text(json.dumps({
            "schema": 2,
            "scopes": {
                "content": {"day": "2099-01-02", "day_count": 12,
                            "cooldown_until": self.now + 300,
                            "cooldown_reason": "WEREAD_RATE_LIMIT_2012"},
                "articles": {"cooldown_until": self.now + 900,
                             "cooldown_reason": "WEREAD_RATE_LIMIT_2041",
                             "last_code": "-2041", "hits": 2, "skipped": 3},
            },
        }), encoding="utf-8")
        d = rs.collect(self.root, run_dir="2099-01-02", include_processes=False)
        self.assertEqual(d["run_dir"], str(run2))
        self.assertEqual(d["cooldown"]["day_count"], 12)
        self.assertEqual(d["cooldown"]["reason"], "WEREAD_RATE_LIMIT_2012")
        self.assertGreater(d["cooldown"]["remaining_sec"], 290)
        self.assertEqual(d["articles_limit"]["reason_code"], "-2041")
        self.assertEqual(d["articles_limit"]["reason"], "WEREAD_RATE_LIMIT_2041")
        self.assertEqual(d["articles_limit"]["hits"], 2)
        self.assertEqual(d["articles_limit"]["skipped"], 3)
        self.assertGreater(d["articles_limit"]["remaining_sec"], 890)

    def test_real_workspace_is_readable(self):
        d = rs.collect(ROOT, include_processes=False)
        self.assertEqual(d["run_root"], str(ROOT))
        # 公开仓库不带 _automation_runs 运行产物：允许无运行目录，但不得报错。
        self.assertTrue(d["run_dir"] is None or Path(d["run_dir"]).exists())


if __name__ == "__main__":
    unittest.main()
