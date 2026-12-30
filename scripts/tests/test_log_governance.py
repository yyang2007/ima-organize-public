import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts/tools/log_governance.py"
CONSUMER_PATHS = [
    "_automation_runs/2026-12-09/fix_longtoken_full.log",
    "_automation_runs/2026-12-09/fix_longtoken_full2.log",
    "_automation_runs/2026-12-12/fix_long_token_full.log",
]


class LogGovernanceTest(unittest.TestCase):
    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(TOOL), *map(str, args)],
                              cwd=ROOT, text=True, capture_output=True)

    def test_inventory_marks_evidence_retention_references_and_consumers(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            logs = [
                "_automation_runs/2026-12-12/stageA_guard_rehearsal.log",
                "_automation_runs/2026-12-10/we-mp-rss_server.log",
                "_automation_runs/2026-12-09/fix_longtoken_full.log",
                "_automation_runs/2026-12-20/cron_heartbeat.log",
            ]
            for rel in logs:
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("synthetic log line\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            output = Path(tmp) / "manifest.json"
            result = self.run_tool("inventory", "--repo", repo, "--output", output)
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(manifest["source_files"], len(logs))
            by_path = {row["path"]: row for row in manifest["logs"]}
            audit = by_path["_automation_runs/2026-12-12/stageA_guard_rehearsal.log"]
            self.assertEqual(audit["retention_days"], 730)
            self.assertEqual(audit["evidence_level"], "audit_migration")
            self.assertTrue(audit["reference_sources"])
            self.assertEqual(by_path["_automation_runs/2026-12-10/we-mp-rss_server.log"]["retention_days"], 90)
            self.assertEqual(by_path["_automation_runs/2026-12-09/fix_longtoken_full.log"]["retention_days"], 730)
            self.assertEqual(len(by_path["_automation_runs/2026-12-09/fix_longtoken_full.log"]["program_consumers"]), 1)
            telemetry = by_path["_automation_runs/2026-12-20/cron_heartbeat.log"]
            self.assertEqual(telemetry["evidence_level"], "telemetry")
            self.assertEqual(telemetry["retention_days"], 30)

    def test_extract_runs_fails_when_source_log_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "runs.json"
            result = self.run_tool("extract-runs", "--repo", Path(tmp), "--output", output)
            self.assertEqual(result.returncode, 1)
            self.assertIn("MISSING", result.stdout)
            self.assertFalse(output.exists())

    def test_extract_runs_captures_counts_without_raw_log_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            source = repo / "_automation_runs/2026-12-09/fix_longtoken_full.log"
            source.parent.mkdir(parents=True)
            for path in CONSUMER_PATHS:
                target = repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('targets=12 todo=9\n{"todo": 9, "fixed": 8, "failed": 1}', encoding="utf-8")
            output = repo / "runs.json"
            result = self.run_tool("extract-runs", "--repo", repo, "--output", output)
            self.assertEqual(result.returncode, 0, result.stderr)
            runs = json.loads(output.read_text(encoding="utf-8"))["runs"]
            self.assertEqual(runs["12-09_first"]["targets"], 12)
            self.assertEqual(runs["12-09_first"]["result"], [9, 8, 1])
            self.assertNotIn("targets=12", output.read_text(encoding="utf-8"))

    def test_recount_consumer_uses_stable_summary_and_fails_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "runs.json"
            command = [sys.executable, str(ROOT / "scripts/tools/recount_pipeline.py"),
                       "--verify-sources", "--runs-json", str(summary)]
            missing = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(missing.returncode, 1)
            self.assertIn("MISSING", missing.stderr)
            summary.write_text(json.dumps({"runs": {"12-09_first": {
                "targets": 12, "todo": 9, "result": [9, 8, 1]}}}), encoding="utf-8")
            malformed = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(malformed.returncode, 1)
            self.assertIn("INVALID", malformed.stderr)
            runs = json.loads(summary.read_text(encoding="utf-8"))["runs"]
            runs.update({name: {"targets": 1, "todo": 1, "result": [1, 1, 0]}
                         for name in ("12-09_second", "12-12_full")})
            summary.write_text(json.dumps({"runs": runs}), encoding="utf-8")
            valid = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(valid.returncode, 0, valid.stderr)
            self.assertIn("12-09_first", valid.stdout)

    def test_verify_consumers_detects_missing_consumer(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "docs/evidence").mkdir(parents=True)
            (repo / "docs/evidence/ticket25-runs.json").write_text(json.dumps({"runs": {
                name: {"targets": 1, "todo": 1, "result": [1, 1, 0]}
                for name in ("12-09_first", "12-09_second", "12-12_full")}}), encoding="utf-8")
            result = self.run_tool("verify-consumers", "--repo", repo)
            self.assertEqual(result.returncode, 1)
            self.assertIn("MISSING_CONSUMER", result.stdout)

    def test_full_recount_uses_injected_paths_and_writes_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / "state.json"
            old = "https://mp.weixin.qq.com/s/" + "A" * 50
            good = "https://mp.weixin.qq.com/s?__biz=fixture&mid=2&idx=1"
            state.write_text(json.dumps({"imported": {
                old: {"title": old, "account": "a", "date": "2026-12-09T00:00:00+08:00"},
                good: {"title": "正常标题", "account": "a", "date": "2026-12-09T00:00:00+08:00"},
            }}), encoding="utf-8")
            progress = base / "progress.json"
            progress.write_text(json.dumps({
                old: {"status": "ok", "good_url": good, "account": "a"},
                "https://mp.weixin.qq.com/s/" + "B" * 50: {
                    "status": "fail", "title": "失败标题", "account": "a"},
            }), encoding="utf-8")
            csv_path = base / "cases.csv"
            csv_path.write_text(
                "账号,错误token(长度),发布时间,旧URL\n"
                f"a,token(50),1765180800,{old}\n", encoding="utf-8-sig")
            db_path = base / "db.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, "
                         "content TEXT, content_html TEXT)")
            conn.execute("INSERT INTO articles(title, content, content_html) VALUES (?, ?, ?)",
                         ("失败标题", "x" * 600, ""))
            conn.commit()
            conn.close()
            runs = base / "runs.json"
            runs.write_text(json.dumps({"runs": {
                name: {"targets": 1, "todo": 1, "result": [1, 1, 0]}
                for name in ("12-09_first", "12-09_second", "12-12_full")}}), encoding="utf-8")
            out = base / "result.json"
            command = [sys.executable, str(ROOT / "scripts/tools/recount_pipeline.py"),
                       "--runs-json", str(runs), "--state", str(state), "--db", str(db_path),
                       "--csv", str(csv_path), "--progress", str(progress), "--out", str(out)]
            result = subprocess.run(command, cwd=base, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["state_imported_total"], 2)
            self.assertEqual(payload["progress_ok"], 1)
            self.assertEqual(payload["progress_fail"], 1)
            self.assertEqual(payload["fail_items_db_has_content"], 1)

    def test_verify_consumers_runs_explicit_source_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "scripts/tools").mkdir(parents=True)
            (repo / "docs/evidence").mkdir(parents=True)
            (repo / "scripts/tools/recount_pipeline.py").write_text(
                (ROOT / "scripts/tools/recount_pipeline.py").read_text(encoding="utf-8"),
                encoding="utf-8")
            (repo / "docs/evidence/ticket25-runs.json").write_text(json.dumps({"runs": {
                name: {"targets": 1, "todo": 1, "result": [1, 1, 0]}
                for name in ("12-09_first", "12-09_second", "12-12_full")}}), encoding="utf-8")
            result = self.run_tool("verify-consumers", "--repo", repo)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("CONSUMER_SOURCE_CHECK", result.stdout)

    def test_verify_sources_accepts_env_and_config_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            summary = base / "runs.json"
            summary.write_text(json.dumps({"runs": {
                name: {"targets": 1, "todo": 1, "result": [1, 1, 0]}
                for name in ("12-09_first", "12-09_second", "12-12_full")}}), encoding="utf-8")
            tool = ROOT / "scripts/tools/recount_pipeline.py"
            env = os.environ.copy()
            env["RECOUNT_RUNS_JSON"] = str(summary)
            by_env = subprocess.run([sys.executable, str(tool), "--verify-sources"],
                                    cwd=base, env=env, text=True, capture_output=True)
            self.assertEqual(by_env.returncode, 0, by_env.stderr)
            self.assertIn("SOURCE_VERIFY", by_env.stdout)
            config = base / "recount.json"
            config.write_text(json.dumps({"runs_json": str(summary)}), encoding="utf-8")
            by_config = subprocess.run([sys.executable, str(tool), "--verify-sources",
                                        "--config", str(config)],
                                       cwd=base, text=True, capture_output=True)
            self.assertEqual(by_config.returncode, 0, by_config.stderr)
            self.assertIn("SOURCE_VERIFY", by_config.stdout)
