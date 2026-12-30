#!/usr/bin/env python3
"""run_tests.py 分组执行器单测。"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import run_tests as rt  # noqa: E402


class RunTestsPlanTest(unittest.TestCase):
    def test_all_covers_every_discovered_module(self):
        planned = []
        for _, mods in rt.plan_modules(["all"]):
            planned.extend(mods)
        self.assertEqual(sorted(planned), rt.discover_modules())
        self.assertEqual(len(planned), len(set(planned)), "分组不得重复列同一模块")

    def test_other_excludes_named_groups(self):
        other = set(rt.other_modules())
        for name, mods in rt.GROUPS.items():
            self.assertFalse(other & set(mods), name)
        self.assertEqual(sorted(other | set(sum(rt.GROUPS.values(), []))),
                         rt.discover_modules())

    def test_slow_group_has_measured_heavy_modules(self):
        self.assertEqual(set(rt.GROUPS["slow"]),
                         {"test_daily_run_default_chain", "test_daily_run",
                          "test_write_gateway", "test_check_all"})

    def test_unknown_group_raises(self):
        with self.assertRaises(ValueError):
            rt.plan_modules(["nope"])


class RunTestsCliTest(unittest.TestCase):
    def test_list_json(self):
        import io
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = rt.main(["--list", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("guards", data)
        self.assertIn("slow", data)
        self.assertIn("other", data)

    def test_windows_refuses_discover(self):
        import io
        err = io.StringIO()
        with mock.patch.object(rt.sys, "platform", "win32"), \
                mock.patch("sys.stderr", err):
            rc = rt.main(["--discover"])
        self.assertEqual(rc, 2)
        self.assertIn("DISCOVER_REFUSED_ON_WINDOWS", err.getvalue())

    def test_dry_run_commands_on_windows_groups(self):
        import io
        buf = io.StringIO()
        with mock.patch.object(rt.sys, "platform", "win32"), \
                mock.patch("sys.stdout", buf):
            rc = rt.main(["guards", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        cmds = json.loads(buf.getvalue())
        self.assertEqual(cmds[0]["group"], "guards")
        self.assertIn("scripts.tests.test_weread_probe_guard", cmds[0]["cmd"])

    def test_run_group_uses_injected_runner(self):
        seen = []

        def runner(cmd):
            seen.append(cmd)
            return 1

        res = rt.run_group("slow", ["test_daily_run"], runner=runner)
        self.assertEqual(res["rc"], 1)
        self.assertEqual(seen[0][1:3], ["-m", "unittest"])
        self.assertIn("scripts.tests.test_daily_run", seen[0])
        self.assertGreaterEqual(res["elapsed_sec"], 0)
        self.assertEqual(res["timeout_hint_sec"], 900)


if __name__ == "__main__":
    unittest.main()
