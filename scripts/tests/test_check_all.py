#!/usr/bin/env python3
"""Ticket #24 unified offline check CLI tests.

Only external behavior is asserted: exit codes, failure categories and key
output. Run with:
    python -m unittest scripts.tests.test_check_all -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECK_ALL = ROOT / "scripts" / "tools" / "check_all.py"


def run(*args, cwd=None, env=None):
    child_env = os.environ.copy()
    for key in list(child_env):
        if key.startswith("IMA_"):
            child_env.pop(key, None)
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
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


class TestUnifiedCheckCLI(unittest.TestCase):
    def test_default_run_passes_from_unrelated_cwd_with_all_categories(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            code, out = run(CHECK_ALL, cwd=td)
        self.assertEqual(code, 0, out)
        for token in ("SYNTAX", "IMPORT", "CHECK_CHAIN", "FILE_GUARD",
                      "DOC_CONSISTENCY", "CHECK_ALL: PASS"):
            self.assertIn(token, out)
        self.assertNotIn("D:/IMA整理", out)

    def test_state_override_is_forwarded_to_check_chain(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "missing_state.json"
            code, out = run(CHECK_ALL, "--state", missing, cwd=ROOT)
        self.assertEqual(code, 2, out)
        self.assertIn("CONFIG_ERROR", out)
        self.assertIn("--state not found", out)
        self.assertIn("missing_state.json", out)
        self.assertNotIn("FIXTURE_STATE", out)


def write_config(base: Path, **overrides) -> Path:
    cfg = json.loads((ROOT / "config" / "check_all.json").read_text(encoding="utf-8"))
    cfg["repo_root"] = os.path.relpath(ROOT, base).replace(os.sep, "/")
    for section, values in overrides.items():
        cfg[section].update(values)
    path = base / "check_all.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def git_status():
    proc = subprocess.run(["git", "status", "--short"], cwd=str(ROOT),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace")
    return proc.stdout



class TestFaultInjection(unittest.TestCase):
    def test_syntax_break_fails_with_locatable_category(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            broken = base / "broken_syntax.py"
            broken.write_text("def broken(:\n    pass\n", encoding="utf-8")
            cfg = write_config(base, syntax={"files": [str(broken)]})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] SYNTAX", out)
        self.assertIn("SYNTAX_FAIL", out)
        self.assertIn("broken_syntax.py", out)

    def test_import_break_fails_with_locatable_category(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            broken = base / "broken_import.py"
            broken.write_text("raise RuntimeError('INJECTED_IMPORT_FAILURE')\n",
                              encoding="utf-8")
            cfg = write_config(base, imports={"modules": [str(broken)]})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] IMPORT", out)
        self.assertIn("broken_import.py", out)
        self.assertIn("INJECTED_IMPORT_FAILURE", out)

    def test_file_guard_rejects_declared_oversize_file(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            manifest = base / "oversize-manifest.json"
            manifest.write_text(json.dumps({"files": [
                {"path": "synthetic-oversize.bin", "size": 52428801}
            ]}), encoding="utf-8")
            cfg = write_config(base, file_guard={
                "mode": "manifest", "manifest": str(manifest)})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] FILE_GUARD", out)
        self.assertIn("SIZE_LIMIT", out)

    def test_doc_value_drift_fails_with_missing_token(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            doc = base / "drifted.md"
            doc.write_text("# drifted\n", encoding="utf-8")
            cfg = write_config(base, docs={"checks": [
                {"path": str(doc), "contains": ["EXPECTED_TOKEN"]}
            ]})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] DOC_CONSISTENCY", out)
        self.assertIn("EXPECTED_TOKEN", out)

    def test_rule_version_drift_fails_with_expected_actual_diff(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            doc = base / "rules.md"
            doc.write_text("# rules\n版本 v7，规则 31 条\n", encoding="utf-8")
            cfg = write_config(base, docs={"checks": [], "contracts": [{
                "name": "rules-v6",
                "assertions": [{"path": str(doc), "contains": ["版本 v6，规则 31 条"]}]
            }]})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] DOC_CONSISTENCY", out)
        self.assertIn("MISSING_TOKEN: 版本 v6，规则 31 条", out)
        self.assertIn("rules.md", out)

    def test_authority_rule_count_drift_fails_with_expected_actual_diff(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            authority = base / "rules.json"
            authority.write_text(json.dumps({"version": 6, "rules": [{}]}), encoding="utf-8")
            cfg = write_config(base, docs={"checks": [], "contracts": [{
                "name": "rules-v6",
                "assertions": [{"path": str(authority), "json": [
                    {"pointer": "$.version", "equals": 6},
                    {"pointer": "$.rules", "equals": [{}, {}]}
                ]}]
            }]})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("JSON_DIFF\t$.rules", out)
        self.assertIn("expected=[{}, {}]", out)
        self.assertIn("actual=[[{}]]", out)

    def test_authority_field_name_drift_fails_with_expected_actual_diff(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            authority = base / "rules.json"
            authority.write_text(json.dumps({
                "version": 6,
                "rules": [{"target": "x", "keywords": ["y"], "unexpected": True}],
                "min_age_seconds": 900
            }), encoding="utf-8")
            cfg = write_config(base, docs={"checks": [], "contracts": [{
                "name": "rules-v6",
                "assertions": [{"path": str(authority), "json": [
                    {"pointer": "$.keys", "equals": ["version", "rules", "min_age_seconds"]},
                    {"pointer": "$.rules[*].keys", "equals": ["target", "keywords"]}
                ]}]
            }]})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("JSON_DIFF\t$.rules[*].keys", out)
        self.assertIn("expected=['target', 'keywords']", out)
        self.assertIn("actual=[['target', 'keywords', 'unexpected']]", out)

    def test_authority_rule_length_drift_fails_with_expected_actual_diff(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            authority = base / "rules.json"
            authority.write_text(json.dumps({"version": 6, "rules": [{}]}), encoding="utf-8")
            cfg = write_config(base, docs={"checks": [], "contracts": [{
                "name": "rules-v6",
                "assertions": [{"path": str(authority), "json": [
                    {"pointer": "$.rules", "length": 2}
                ]}]
            }]})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("JSON_DIFF\t$.rules", out)
        self.assertIn("expected_length=2", out)
        self.assertIn("actual_length=1", out)

    def test_governance_decision_count_and_sources_drift_fails(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            registry = base / "decisions.json"
            registry.write_text(json.dumps({"decisions": [
                {"id": 15, "source": "https://github.com/yyang2007/ima-organize/issues/15"}
            ]}), encoding="utf-8")
            doc = base / "decisions.md"
            doc.write_text("# 决策\n共 1 项决策\n", encoding="utf-8")
            expected = [
                {"id": 15, "source": "https://github.com/yyang2007/ima-organize/issues/15"},
                {"id": 16, "source": "https://github.com/yyang2007/ima-organize/issues/16"}
            ]
            cfg = write_config(base, docs={"checks": [], "contracts": [{
                "name": "governance-decisions",
                "assertions": [
                    {"path": str(registry), "json": [
                        {"pointer": "$.decisions", "equals": expected}
                    ]},
                    {"path": str(doc), "contains": ["共 2 项决策"]}
                ]
            }]})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("JSON_DIFF\t$.decisions", out)
        self.assertIn("issues/16", out)
        self.assertIn("MISSING_TOKEN: 共 2 项决策", out)

    def test_empty_check_targets_fail_closed_as_config_error(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            cfg = write_config(base, syntax={"files": []})
            code, out = run(CHECK_ALL, "--config", cfg, cwd=base)
        self.assertEqual(code, 2, out)
        self.assertIn("CONFIG_ERROR", out)

    def test_bad_config_is_input_error(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            cfg = Path(td) / "bad.json"
            cfg.write_text("{", encoding="utf-8")
            code, out = run(CHECK_ALL, "--config", cfg, cwd=td)
        self.assertEqual(code, 2, out)
        self.assertIn("CONFIG_ERROR", out)

    def test_check_does_not_change_working_tree(self):
        before = git_status()
        code, out = run(CHECK_ALL, cwd=ROOT)
        after = git_status()
        self.assertEqual(code, 0, out)
        self.assertEqual(after, before, "unified check must not write to the repo")


class TestWorkflowContract(unittest.TestCase):
    def test_linux_workflow_runs_offline_gate_without_online_credentials(self):
        workflow = ROOT / ".github" / "workflows" / "offline-check.yml"
        self.assertTrue(workflow.is_file(), f"missing {workflow}")
        text = workflow.read_text(encoding="utf-8")
        for token in ("ubuntu-latest", "pull_request", "check_all.py",
                      "permissions:", "contents: read"):
            self.assertIn(token, text)
        for forbidden in ("secrets.", "IMA_CLIENT_ID", "IMA_API_KEY",
                          "self-hosted", "--online"):
            self.assertNotIn(forbidden, text)

    def test_workflow_runs_unit_tests_job(self):
        workflow = ROOT / ".github" / "workflows" / "offline-check.yml"
        text = workflow.read_text(encoding="utf-8")
        for token in ("unit-tests", "unittest discover", "scripts/tests",
                      "requests", "pyyaml", "      - main", "acceptance/**", "integration/**"):
            self.assertIn(token, text)

    def test_online_gate_is_documentation_only(self):
        self.assertFalse((ROOT / ".github" / "workflows" / "online-gate.yml").exists())
        plan = ROOT / "docs" / "evidence" / "ticket24-online-gate-plan.md"
        self.assertTrue(plan.is_file(), f"missing {plan}")
        text = plan.read_text(encoding="utf-8")
        for token in ("workflow_dispatch", "schedule", "self-hosted", "windows",
                      "integration/env-governance-spec20", "未启用"):
            self.assertIn(token, text)


class TestModuleRegistry(unittest.TestCase):
    def _cfg(self, registered):
        return {
            "syntax": {"files": list(registered)},
            "imports": {"modules": list(registered)},
            "module_registry": {"dir": "scripts/tools",
                                "baseline": "config/module_registry_baseline.json"},
        }

    def test_new_unregistered_module_fails_and_baseline_warns(self):
        sys.path.insert(0, str(ROOT / "scripts" / "tools"))
        import check_all  # noqa: E402
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "scripts" / "tools").mkdir(parents=True)
            (root / "config").mkdir()
            for name in ("registered.py", "legacy.py", "newbie.py"):
                (root / "scripts" / "tools" / name).write_text("X = 1\n", encoding="utf-8")
            (root / "config" / "module_registry_baseline.json").write_text(
                json.dumps({"exempt": ["scripts/tools/legacy.py"]}), encoding="utf-8")
            result = check_all.check_module_registry(
                root, self._cfg(["scripts/tools/registered.py"]))
        self.assertEqual(result["code"], "MODULE_REGISTRY")
        self.assertFalse(result["ok"])
        self.assertEqual(result["fail_count"], 1)
        self.assertEqual(result["warn_count"], 1)
        self.assertIn("newbie.py", result["output"])
        self.assertIn("legacy.py", result["output"])

    def test_registered_module_passes(self):
        sys.path.insert(0, str(ROOT / "scripts" / "tools"))
        import check_all  # noqa: E402
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "scripts" / "tools").mkdir(parents=True)
            (root / "config").mkdir()
            (root / "scripts" / "tools" / "registered.py").write_text("X = 1\n", encoding="utf-8")
            (root / "config" / "module_registry_baseline.json").write_text(
                json.dumps({"exempt": []}), encoding="utf-8")
            result = check_all.check_module_registry(
                root, self._cfg(["scripts/tools/registered.py"]))
        self.assertTrue(result["ok"], result["output"])
        self.assertEqual(result["fail_count"], 0)
        self.assertIn("unregistered_new=0", result["detail"])


class TestTmpLiterals(unittest.TestCase):
    def test_tmp_literal_fails_but_tempfile_usage_passes(self):
        sys.path.insert(0, str(ROOT / "scripts" / "tools"))
        import check_all  # noqa: E402
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "scripts" / "tools").mkdir(parents=True)
            bad = root / "scripts" / "tools" / "bad.py"
            bad.write_text('P = ' + chr(34) + '/' + 'tmp/x' + chr(34) + '\n', encoding="utf-8")
            good = root / "scripts" / "tools" / "good.py"
            good.write_text("import tempfile\nP = tempfile.gettempdir() + '/x'\n",
                            encoding="utf-8")
            result = check_all.check_tmp_literals(root)
        self.assertEqual(result["code"], "TMP_LITERALS")
        self.assertFalse(result["ok"])
        self.assertEqual(result["fail_count"], 1)
        self.assertIn("bad.py", result["output"])
        self.assertNotIn("good.py", result["output"])

    def test_clean_scripts_pass(self):
        sys.path.insert(0, str(ROOT / "scripts" / "tools"))
        import check_all  # noqa: E402
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "scripts" / "tools").mkdir(parents=True)
            (root / "scripts" / "tools" / "ok.py").write_text("X = 1\n", encoding="utf-8")
            result = check_all.check_tmp_literals(root)
        self.assertTrue(result["ok"], result["output"])
        self.assertEqual(result["fail_count"], 0)


class TestStepMeasurementIntegrity(unittest.TestCase):
    """Review finding #4: child FAIL/WARN counts must reach the summary."""

    def test_child_fail_with_zero_exit_marks_step_failed_and_child_warn_counted(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            scripts = base / "scripts" / "tools"
            scripts.mkdir(parents=True)
            (base / "config").mkdir()
            (base / "docs").mkdir()
            (scripts / "syntax_ok.py").write_text("VALUE = 1\n", encoding="utf-8")
            (scripts / "check_chain.py").write_text(
                "print('[PASS] INNER: exit=0 FAIL=0 WARN=4')\n"
                "print('    FAIL=0 WARN=4')\n"
                "print('[FAIL] INJECTED_CHILD_FAIL')\n", encoding="utf-8")
            (scripts / "file_guard.py").write_text(
                "print('CHECKED=1 FAIL=0 WARN=7 VIOLATIONS=0')\n", encoding="utf-8")
            (base / "config" / "check_chain.json").write_text("{}", encoding="utf-8")
            (base / "docs" / "ok.md").write_text("KEEP_TOKEN\n", encoding="utf-8")
            cfg = {
                "repo_root": "..",
                "check_chain": {"config": "config/check_chain.json"},
                "syntax": {"files": ["scripts/tools/syntax_ok.py"]},
                "imports": {"modules": ["scripts/tools/syntax_ok.py"]},
                "file_guard": {"mode": "head"},
                "docs": {"checks": [{"path": "docs/ok.md", "contains": ["KEEP_TOKEN"]}],
                         "contracts": []},
            }
            config = base / "config" / "check_all.json"
            config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            code, out = run(CHECK_ALL, "--config", config, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] CHECK_CHAIN", out)
        self.assertIn("WARN=11", out)


class TestGovernanceDecisionRefresh(unittest.TestCase):
    """Review finding #7: optional gh refresh detects title/number drift."""

    def make_stub(self, base: Path, issues):
        stub = base / "fake_gh.py"
        stub.write_text(
            "import json, os, sys\n"
            "issues = json.loads(os.environ['FAKE_GH_JSON'])\n"
            "print(json.dumps(issues[sys.argv[3]]))\n",
            encoding="utf-8")
        return stub

    def test_refresh_check_detects_title_drift_offline_with_stub(self):
        tool = ROOT / "scripts" / "tools" / "refresh_governance_decisions.py"
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            snapshot = ROOT / "docs/evidence/ticket27-governance-decisions.json"
            data = json.loads(snapshot.read_text(encoding="utf-8"))
            issues = {str(item["id"]): {
                "number": item["id"], "title": item["title"],
                "url": item["source"]} for item in data["decisions"]}
            stub = self.make_stub(base, issues)
            env = {"FAKE_GH_JSON": json.dumps(issues, ensure_ascii=False)}
            code, out = run(tool, "--check", "--snapshot", snapshot,
                            "--gh-script", stub, cwd=base, env=env)
            self.assertEqual(code, 0, out)
            issues["17"]["title"] = "漂移后的标题"
            env["FAKE_GH_JSON"] = json.dumps(issues, ensure_ascii=False)
            code, out = run(tool, "--check", "--snapshot", snapshot,
                            "--gh-script", stub, cwd=base, env=env)
        self.assertEqual(code, 1, out)
        self.assertIn("TITLE_DRIFT", out)
        self.assertIn("issues/17", out)


class TestBuiltinSelfTest(unittest.TestCase):
    """Retro #1: the aggregator ships its own RED fault-injection self test."""

    def test_self_test_passes_and_reports_all_probe_categories(self):
        code, out = run(CHECK_ALL, "--self-test", cwd=ROOT)
        self.assertEqual(code, 0, out)
        self.assertIn("SELFTEST PASS", out)
        for token in ("EMPTY_SET_FAIL_CLOSED", "WARN_FAITHFUL",
                      "SKIP_NOT_GREEN", "CHILD_FAIL_ZERO_EXIT",
                      "CLEAN_STUB_PASSES"):
            self.assertIn(f"[PASS] SELFTEST {token}", out)

    def test_self_test_does_not_read_repo_config_or_write_tree(self):
        before = git_status()
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            code, out = run(CHECK_ALL, "--self-test", cwd=td)
        after = git_status()
        self.assertEqual(code, 0, out)
        self.assertEqual(after, before)

    def test_unverified_core_item_is_reported_as_failure(self):
        """A SKIP/UNVERIFIED core item must never be aggregated as PASS."""
        with tempfile.TemporaryDirectory(dir=ROOT) as td:
            base = Path(td)
            scripts = base / "scripts" / "tools"
            scripts.mkdir(parents=True)
            (base / "config").mkdir()
            (base / "docs").mkdir()
            (scripts / "syntax_ok.py").write_text("VALUE = 1\n", encoding="utf-8")
            (scripts / "check_chain.py").write_text(
                "print('[SKIP] CORE_ITEM')\n"
                "print('UNVERIFIED=true')\n", encoding="utf-8")
            (scripts / "file_guard.py").write_text(
                "print('CHECKED=1 FAIL=0 WARN=0')\n", encoding="utf-8")
            (base / "config" / "check_chain.json").write_text("{}", encoding="utf-8")
            (base / "docs" / "ok.md").write_text("KEEP_TOKEN\n", encoding="utf-8")
            cfg = {
                "repo_root": "..",
                "check_chain": {"config": "config/check_chain.json"},
                "syntax": {"files": ["scripts/tools/syntax_ok.py"]},
                "imports": {"modules": ["scripts/tools/syntax_ok.py"]},
                "file_guard": {"mode": "head"},
                "docs": {"checks": [{"path": "docs/ok.md", "contains": ["KEEP_TOKEN"]}],
                         "contracts": []},
            }
            config = base / "config" / "check_all.json"
            config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            code, out = run(CHECK_ALL, "--config", config, cwd=base)
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] CHECK_CHAIN", out)
        self.assertIn("UNVERIFIED=1", out)
        self.assertIn("CHECK_ALL: FAIL", out)


if __name__ == "__main__":
    unittest.main()
