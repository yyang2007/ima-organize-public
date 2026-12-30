#!/usr/bin/env python3
"""Ticket #23 portable check-chain CLI tests.

Only external behavior is asserted: exit code, failure category and missing item
in output. Run with:
    python -m unittest scripts.tests.test_check_chain -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECK_CHAIN = ROOT / "scripts" / "tools" / "check_chain.py"
VERIFY_PIPELINE = ROOT / "scripts" / "tools" / "verify_pipeline.py"
GOLD_EVAL = ROOT / "scripts" / "tools" / "gold_eval.py"
DEFAULT_CONFIG = ROOT / "config" / "check_chain.json"


def run(*args, cwd=None, env=None):
    child_env = os.environ.copy()
    for key in list(child_env):
        if key.startswith("IMA_"):
            child_env.pop(key, None)
    if env:
        child_env.update(env)
    proc = subprocess.run(
        [sys.executable, *[str(a) for a in args]],
        cwd=str(cwd or ROOT),
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout


def write_config(base: Path, **overrides) -> Path:
    repo_root = os.path.relpath(ROOT, base).replace(os.sep, "/")
    cfg = {
        "repo_root": repo_root,
        "paths": {
            "state": "fixtures/check_chain/state.json",
            "reorg": "fixtures/check_chain/reorg.json",
            "rules": "scripts/monitor/classify_rules.json",
            "guards": "config/guards.json",
            "gold_dir": "data/gold",
            "kb_baseline": "scripts/tools/kb_baseline.json",
        },
    }
    normalized = {}
    for key, value in overrides.items():
        if isinstance(value, Path) and value.is_absolute():
            normalized[key] = os.path.relpath(value, ROOT).replace(os.sep, "/")
        else:
            normalized[key] = value
    cfg["paths"].update(normalized)
    path = base / "check_chain.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class TestCheckChainCLI(unittest.TestCase):
    def test_default_config_runs_from_unrelated_cwd_without_credentials(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            code, out = run(CHECK_CHAIN, cwd=td)
        self.assertEqual(code, 0, out)
        self.assertIn("CHECK_CHAIN: PASS", out)
        self.assertNotIn("D:/IMA整理", out)
        self.assertNotIn("C:\\Users\\Administrator", out)
        self.assertNotIn("C:/Users/Administrator", out)

    def test_wrong_rules_path_fails_and_names_missing_item(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            cfg = write_config(base, rules="fixtures/does-not-exist.json")
            code, out = run(CHECK_CHAIN, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("FIXTURE_RULES", out)
        self.assertIn("does-not-exist.json", out)
        self.assertIn("MISSING", out)

    def test_missing_state_fails_and_names_missing_item(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            cfg = write_config(base, state="fixtures/missing-state.json")
            code, out = run(CHECK_CHAIN, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("FIXTURE_STATE", out)
        self.assertIn("missing-state.json", out)

    def test_empty_state_fails_closed(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            empty = base / "empty-state.json"
            empty.write_text("{}", encoding="utf-8")
            cfg = write_config(base, state=empty)
            code, out = run(CHECK_CHAIN, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("FIXTURE_STATE", out)
        self.assertIn("EMPTY", out)

    def test_empty_rules_fail_closed(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            empty = base / "empty-rules.json"
            empty.write_text(json.dumps({"default_target": "X||Y", "rules": []}), encoding="utf-8")
            cfg = write_config(base, rules=empty)
            code, out = run(CHECK_CHAIN, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("FIXTURE_RULES", out)
        self.assertIn("EMPTY", out)

    def test_empty_gold_fixture_fails_closed(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            gold = base / "gold"
            gold.mkdir()
            (gold / "gold_60_key.csv").write_text("序号,标题\n", encoding="utf-8-sig")
            (gold / "gold_60_blind.csv").write_text("序号,标题,一级夹(填①-⑦)\n", encoding="utf-8-sig")
            cfg = write_config(base, gold_dir=gold)
            code, out = run(CHECK_CHAIN, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("FIXTURE_GOLD", out)
        self.assertIn("EMPTY", out)

    def test_bad_config_is_input_error(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            cfg = base / "broken.json"
            cfg.write_text("{", encoding="utf-8")
            code, out = run(CHECK_CHAIN, "--config", cfg, cwd=base)
        self.assertEqual(code, 2, out)
        self.assertIn("CONFIG_ERROR", out)


class TestCredentialExternalization(unittest.TestCase):
    def test_credentials_can_be_injected_from_environment(self):
        code = (
            "import json,sys; sys.path.insert(0,sys.argv[1]); "
            "import ima_client; print(ima_client.opts())"
        )
        code, out = run(
            "-c", code, ROOT / "scripts" / "tools",
            env={"IMA_CLIENT_ID": "synthetic-client", "IMA_API_KEY": "synthetic-key"},
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out), {"clientId": "synthetic-client", "apiKey": "synthetic-key"})

    def test_online_call_without_api_path_fails_before_network(self):
        code = (
            "import sys; sys.path.insert(0,sys.argv[1]); "
            "import ima_client; ima_client.call('openapi/wiki/v1/get_knowledge_list', {})"
        )
        code, out = run("-c", code, ROOT / "scripts" / "tools")
        self.assertNotEqual(code, 0, out)
        self.assertIn("IMA_API_CJS", out)


class TestExistingEntryFailClosed(unittest.TestCase):
    def test_verify_pipeline_missing_state_fails(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            missing = Path(td) / "missing.json"
            code, out = run(
                VERIFY_PIPELINE, "--offline", "--state", missing,
                "--reorg", ROOT / "fixtures/check_chain/reorg.json",
                "--rules", ROOT / "scripts/monitor/classify_rules.json",
                "--guards", ROOT / "config/guards.json",
                "--root", ROOT,
                "--kb-baseline", ROOT / "scripts/tools/kb_baseline.json",
                cwd=td,
            )
        self.assertEqual(code, 1, out)
        self.assertIn("FIXTURE_STATE", out)
        self.assertIn("missing.json", out)

    def test_verify_pipeline_empty_imported_fails(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            empty = Path(td) / "state.json"
            empty.write_text(json.dumps({"imported": {}}), encoding="utf-8")
            code, out = run(
                VERIFY_PIPELINE, "--offline", "--state", empty,
                "--reorg", ROOT / "fixtures/check_chain/reorg.json",
                "--rules", ROOT / "scripts/monitor/classify_rules.json",
                "--guards", ROOT / "config/guards.json",
                "--root", ROOT,
                "--kb-baseline", ROOT / "scripts/tools/kb_baseline.json",
                cwd=td,
            )
        self.assertEqual(code, 1, out)
        self.assertIn("FIXTURE_STATE", out)
        self.assertIn("EMPTY", out)

    def test_gold_eval_empty_rules_fails(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            rules = Path(td) / "rules.json"
            rules.write_text(json.dumps({"default_target": "X||Y", "rules": []}), encoding="utf-8")
            code, out = run(
                GOLD_EVAL, "--rules", rules,
                "--gold", ROOT / "fixtures/public/data/gold", "--json", cwd=td,
            )
        self.assertEqual(code, 1, out)
        self.assertIn("GOLD_FIXTURE_ERROR", out)
        self.assertIn("rules", out)


class TestOnlineFixtureFailClosed(unittest.TestCase):
    """Review finding #1: online mode must not PASS on synthetic fixtures."""

    def online_args(self, state, reorg):
        return [
            VERIFY_PIPELINE, "--state", state, "--reorg", reorg,
            "--rules", ROOT / "scripts/monitor/classify_rules.json",
            "--guards", ROOT / "config/guards.json",
            "--root", ROOT,
            "--kb-baseline", ROOT / "scripts/tools/kb_baseline.json",
        ]

    def test_online_default_refuses_synthetic_fixtures(self):
        code, out = run(VERIFY_PIPELINE, "--root", ROOT, cwd=ROOT)
        self.assertEqual(code, 1, out)
        self.assertIn("ONLINE_INPUT_REQUIRED", out)
        self.assertIn("--state", out)
        self.assertIn("--reorg", out)

    def test_online_empty_kbs_fails_closed_without_network(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            state = base / "state.json"
            state.write_text(json.dumps({"imported": {
                "https://mp.weixin.qq.com/s?__biz=x": {"title": "real", "date": "2026-01-01"}}}),
                encoding="utf-8")
            reorg = base / "reorg.json"
            reorg.write_text(json.dumps({"daily_used": 0, "kbs": {}}), encoding="utf-8")
            code, out = run(*self.online_args(state, reorg), cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("FIXTURE_REORG", out)
        self.assertIn("EMPTY", out)
        self.assertIn("kbs", out)
        self.assertNotIn("I1_archive_flat: PASS", out)


class TestFixtureStateLedgerOrder(unittest.TestCase):
    """夹具 state 不参与 I5 台账顺序校验；实时验收用真实 --state 覆盖。"""

    def test_fixture_state_skips_i5_even_with_future_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td)
            ledger = runs / "ledger"
            ledger.mkdir()
            row = {"at": int(time.time()) + 7200, "status": "ok",
                   "new_url": "https://mp.weixin.qq.com/s?__biz=MzA=&mid=1&idx=1&sn=x"}
            (ledger / "url_ledger.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
            code, out = run(
                VERIFY_PIPELINE, "--offline",
                "--state", ROOT / "fixtures/check_chain/state.json",
                "--reorg", ROOT / "fixtures/check_chain/reorg.json",
                "--rules", ROOT / "scripts/monitor/classify_rules.json",
                "--guards", ROOT / "config/guards.json",
                "--root", ROOT,
                "--kb-baseline", ROOT / "scripts/tools/kb_baseline.json",
                "--runs", runs,
                cwd=ROOT)
        self.assertEqual(code, 0, out)
        self.assertIn("[WARN] I5_state_after_ledger", out)
        self.assertIn("SKIPPED", out)

    def test_state_override_missing_is_reported(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "custom_state.json"
            code, out = run(CHECK_CHAIN, "--state", missing, cwd=ROOT)
        self.assertEqual(code, 2, out)
        self.assertIn("CONFIG_ERROR", out)
        self.assertIn("--state not found", out)
        self.assertIn("custom_state.json", out)
        self.assertNotIn("FIXTURE_STATE", out)


class TestWriteBypassVacuousPass(unittest.TestCase):
    """review N2：扫描目标为空时不得 vacuous pass。"""

    def test_empty_scan_target_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as td:
            allowlist = ROOT / "config" / "write_bypass_allowlist.json"
            code, out = run(ROOT / "scripts/tools/check_write_bypass.py",
                            "--root", td, "--allowlist", allowlist, "--json", cwd=ROOT)
        self.assertNotEqual(code, 0, out)
        self.assertIn("NO_FILES_SCANNED", out)


if __name__ == "__main__":
    unittest.main()
