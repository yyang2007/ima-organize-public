#!/usr/bin/env python3
"""LONGRUN_FINGERPRINT lint 与 discover_watched 单测（含真实历史错误 RED 证明）。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import check_all as ca  # noqa: E402
import longrun_code_guard as cg  # noqa: E402


LOOP_BAD = """\
import time
while True:
    time.sleep(60)
"""

LOOP_GOOD = """\
import os, sys, time
import longrun_code_guard as cg
WATCHED = cg.discover_watched(Path(__file__).resolve().parent)
base = cg.fingerprint(WATCHED)
while True:
    if cg.changed(base, cg.fingerprint(WATCHED)):
        os.execv(sys.executable, [sys.executable, "-u", __file__])
    time.sleep(60)
"""

LOOP_SHOULD_RELOAD = """\
import os, sys, time
import longrun_code_guard as cg
base = cg.fingerprint([__file__])
while True:
    if cg.should_reload(base, [__file__]):
        os.execv(sys.executable, [sys.executable, "-u", __file__])
    time.sleep(60)
"""


class LongrunFingerprintLintTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.run_dir = self.root / "_automation_runs" / "2099-01-01"
        self.run_dir.mkdir(parents=True)
        self.script = self.run_dir / "wait_worker.py"

    def tearDown(self):
        self.tmp.cleanup()

    def _lint(self, cfg=None):
        return ca.check_longrun_fingerprint(
            self.root, {"longrun_fingerprint": cfg or {}})

    def test_red_stale_pid_4280_style_loop_fails(self):
        """PID 4280 同类无指纹长驻循环必须判 FAIL（RED）。"""
        self.script.write_text(LOOP_BAD, encoding="utf-8")
        res = self._lint()
        self.assertFalse(res["ok"])
        self.assertIn("LONGRUN_FINGERPRINT_MISSING", res["output"])
        self.assertIn("wait_worker.py", res["output"])

    def test_green_fingerprint_changed_execv_passes(self):
        self.script.write_text(LOOP_GOOD, encoding="utf-8")
        res = self._lint()
        self.assertTrue(res["ok"], res["output"])

    def test_green_should_reload_passes(self):
        self.script.write_text(LOOP_SHOULD_RELOAD, encoding="utf-8")
        res = self._lint()
        self.assertTrue(res["ok"], res["output"])

    def test_baseline_legacy_warns_without_failing(self):
        self.script.write_text(LOOP_BAD, encoding="utf-8")
        cfg = {"baseline": ["_automation_runs/2099-01-01/wait_worker.py"]}
        res = self._lint(cfg)
        self.assertTrue(res["ok"], res["output"])
        self.assertIn("LONGRUN_FINGERPRINT_LEGACY", res["output"])
        self.assertEqual(res["warn_count"], 1)

    def test_current_repo_has_no_new_violations(self):
        res = ca.check_longrun_fingerprint(ROOT, json_cfg())
        self.assertTrue(res["ok"], res["output"])
        # 基线里只统计本工作区实际存在的文件：公开 clone 无 _automation_runs',
        # 生产工作区存在，因此计数按存在性计算而非写死数字。
        bl = json.loads((ROOT / "config" / "longrun_fingerprint_baseline.json").read_text(encoding="utf-8"))
        expected = sum(1 for rel in bl["baseline"] if (ROOT / rel).exists())
        self.assertGreater(expected, 0)
        self.assertIn(f"legacy={expected}", res["detail"])


def json_cfg():
    import json
    return json.loads((ROOT / "config" / "check_all.json").read_text(encoding="utf-8"))


class DiscoverWatchedTest(unittest.TestCase):
    def test_discovers_run_dir_scripts_and_extra(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "wait_a.py").write_text("x=1\n", encoding="utf-8")
            (root / "_probe_tmp.py").write_text("x=1\n", encoding="utf-8")
            extra = ROOT / "scripts" / "tools" / "longrun_code_guard.py"
            found = cg.discover_watched(root, extra=[extra])
            names = [p.name for p in found]
            self.assertIn("wait_a.py", names)
            self.assertNotIn("_probe_tmp.py", names)
            self.assertIn("longrun_code_guard.py", names)
            self.assertEqual(len(found), 2)

    def test_missing_run_dir_returns_only_extra(self):
        found = cg.discover_watched(Path("/nonexistent/run/dir"),
                                    extra=[Path("a.py"), Path("a.py")])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].name, "a.py")


if __name__ == "__main__":
    unittest.main()
