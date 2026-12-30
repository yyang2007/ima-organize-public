#!/usr/bin/env python3
"""spec28 code-review fixes: standards + Fowler baseline regression tests.

Every assertion here describes the INTENDED behavior and fails against the
pre-fix tree. Run: python -m unittest scripts.tests.test_spec28_review_fixes -v
"""
import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "scripts" / "tools"
TESTS = ROOT / "scripts" / "tests"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TESTS))
from _spec28_testutil import temp_dir  # noqa: E402

PROBES = ("EMPTY_SET_FAIL_CLOSED", "WARN_FAITHFUL", "SKIP_NOT_GREEN",
          "CHILD_FAIL_ZERO_EXIT", "CLEAN_STUB_PASSES")


def cli(script, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("IMA_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    p = subprocess.run([sys.executable, str(script), *map(str, args)], cwd=str(ROOT),
                       env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, encoding="utf-8", errors="replace")
    return p.returncode, p.stdout


class TestSharedIOHelpers(unittest.TestCase):
    def test_module_exposes_all_four_helpers(self):
        mod = importlib.import_module("_spec28_io")
        for name in ("read_jsonl", "write_jsonl", "file_manifest", "rules_sha"):
            self.assertTrue(callable(getattr(mod, name, None)), f"missing {name}")

    def test_read_jsonl_and_write_jsonl_contract(self):
        mod = importlib.import_module("_spec28_io")
        with temp_dir(ROOT) as td:
            p = Path(td) / "a.jsonl"
            p.write_text('{"a":1}\n\n{"b":2}\n', encoding="utf-8")
            self.assertEqual(mod.read_jsonl(p), [{"a": 1}, {"b": 2}])
            p.write_text("[1]\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                mod.read_jsonl(p)
            mod.write_jsonl(p, [{"z": 1, "a": 2}])
            self.assertEqual(p.read_text(encoding="utf-8"), '{"a": 2, "z": 1}\n')

    def test_rules_sha_is_lf_normalized(self):
        mod = importlib.import_module("_spec28_io")
        with temp_dir(ROOT) as td:
            a = Path(td) / "a.json"
            a.write_text('{"x":1}\n{"y":2}\n', encoding="utf-8")
            b = Path(td) / "b.json"
            b.write_text('{"x":1}\r\n{"y":2}\r\n', newline="", encoding="utf-8")
            self.assertEqual(mod.rules_sha(a), mod.rules_sha(b))

    def test_callers_no_longer_define_local_copies(self):
        for name in ("build_identity_mirror", "build_weread_minus_ima",
                     "build_ima_dedup_report", "move_topics"):
            src = (TOOLS / f"{name}.py").read_text(encoding="utf-8")
            self.assertIn("_spec28_io", src, name)
            for bad in ("def read_jsonl(", "def write_jsonl(", "def file_manifest("):
                self.assertNotIn(bad, src, f"{name} still defines {bad}")
        for name in ("rules_spec28_topics", "spec28_gold_report"):
            src = (TOOLS / f"{name}.py").read_text(encoding="utf-8")
            self.assertIn("_spec28_io", src, name)
            self.assertNotIn("def rules_sha(", src, name)
            self.assertNotIn("def _rules_sha(", src, name)


class TestSharedTestUtil(unittest.TestCase):
    NAMES = ("test_identity_mirror", "test_ima_dedup", "test_move_topics",
             "test_weread_minus_ima", "test_spec28_gold_report")

    def test_shared_run_disables_bytecode(self):
        sys.path.insert(0, str(TESTS))
        util = importlib.import_module("_spec28_testutil")
        proc = util.run("-c",
                        "import os; print(os.environ.get('PYTHONDONTWRITEBYTECODE'))")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "1")

    def test_spec28_tests_import_shared_run(self):
        for name in self.NAMES:
            src = (TESTS / f"{name}.py").read_text(encoding="utf-8")
            self.assertIn("_spec28_testutil", src, name)
            self.assertNotIn("def run(", src, f"{name} still defines run()")


class TestAggregatorSelfTests(unittest.TestCase):
    def test_shared_summarizer_covers_four_faults(self):
        gates = importlib.import_module("_spec28_gates")
        self.assertEqual(gates.summarize([])["verdict"], "FAIL")
        s = gates.summarize([{"code": "W", "verdict": "PASS", "output": "FAIL=0 WARN=596"}])
        self.assertEqual(s["warn_count"], 596)
        self.assertEqual(gates.summarize([{"code": "S", "verdict": "SKIP"}])["verdict"], "FAIL")
        s = gates.summarize([{"code": "C", "verdict": "PASS", "output": "[FAIL] INJECTED"}])
        self.assertEqual(s["verdict"], "FAIL")
        self.assertEqual(gates.summarize([{"code": "OK", "verdict": "PASS"}])["verdict"], "PASS")

    def test_unverified_is_not_green_but_honest_incomplete_is_preserved(self):
        gates = importlib.import_module("_spec28_gates")
        self.assertEqual(gates.summarize([{"code": "U", "verdict": "UNVERIFIED"}])["verdict"], "FAIL")
        s = gates.summarize([{"code": "B", "verdict": "无法确认"}])
        self.assertEqual(s["verdict"], "INCOMPLETE")

    def test_each_aggregator_ships_self_test(self):
        for script in ("check_dedup_accounting.py", "move_topics.py", "spec28_gold_report.py"):
            with self.subTest(script=script):
                code, out = cli(TOOLS / script, "--self-test")
                self.assertEqual(code, 0, out)
                self.assertIn("SELFTEST PASS", out)
                for probe in PROBES:
                    self.assertIn(f"[PASS] SELFTEST {probe}", out)


class TestSourceAnnotations(unittest.TestCase):
    def test_gold_report_threshold_cites_adr(self):
        src = (TOOLS / "spec28_gold_report.py").read_text(encoding="utf-8")
        self.assertIn("0005-measurement-integrity.md:72-88", src)

    def test_magic_counts_are_derived_from_authoritative_sources(self):
        src = (TESTS / "test_move_topics.py").read_text(encoding="utf-8")
        self.assertNotIn("self.assertEqual(len(rows), 239)", src)
        self.assertNotIn('{"Orca": 108, "土豆姐": 131}', src)
        src2 = (TESTS / "test_topic_priority.py").read_text(encoding="utf-8")
        self.assertNotIn("len(rules), 33", src2)


class TestRouteDetail(unittest.TestCase):
    def test_route_detail_returns_target_kw_and_rule(self):
        rr = importlib.import_module("rule_router")
        cfg = {"rules": [{"target": "T||S", "keywords": ["k"]}], "default_target": "D||E"}
        self.assertEqual(rr.route_detail("k", cfg), ("T||S", "k", cfg["rules"][0]))
        self.assertEqual(rr.route_detail("none", cfg), ("D||E", None, None))
        self.assertEqual(rr.matched_rule("k", cfg), (cfg["rules"][0], "k"))


if __name__ == "__main__":
    unittest.main()
