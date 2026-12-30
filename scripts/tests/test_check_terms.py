import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts" / "tools" / "check_terms.py"
CONFIG = ROOT / "config" / "terminology_rules.json"
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import check_terms  # noqa: E402


class TestCheckTerms(unittest.TestCase):
    def test_current_core_docs_have_no_banned_terms(self):
        files, findings = check_terms.scan_repo(ROOT, CONFIG)
        self.assertGreaterEqual(len(files), 8)
        self.assertEqual(findings, [])

    def test_past_mistake_docs_fail_with_file_and_replacement(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "docs" / "adr").mkdir(parents=True)
            (root / "docs" / "adr" / "0004-guard-regressions-only.md").write_text(
                "| `I1_archive_flat` | 归档库 ①~⑦ | **FAIL** |\n"
                "日任务每阶段把正文请求塞进分类链路会挤掉搬迁额度。\n",
                encoding="utf-8")
            files, findings = check_terms.scan_repo(root, CONFIG)
        self.assertEqual(len(files), 1)
        text = "\n".join(check_terms.format_findings(findings))
        self.assertIn("docs/adr/0004-guard-regressions-only.md:1", text)
        self.assertIn("「归档库」改用「目标库」", text)
        self.assertIn("「搬迁」改用「归位」", text)

    def test_inline_code_and_history_note_are_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "docs" / "adr").mkdir(parents=True)
            (root / "docs" / "adr" / "0005-measurement-integrity.md").write_text(
                "历史清单 `兜底改判_搬移清单` 保留原名。\n"
                "> 文件名沿用旧称「规则路由」；代码模块 `rule_router.py` 为原文件名。\n",
                encoding="utf-8")
            _, findings = check_terms.scan_repo(root, CONFIG)
        self.assertEqual(findings, [])

    def test_cli_returns_1_on_violation_and_2_on_bad_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "AGENTS.md").write_text("禁止写死知识库 ID\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(TOOL), "--root", str(root), "--config", str(CONFIG)],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("「知识库 ID」改用「知识库编号」", proc.stdout)
            bad = root / "bad.json"
            bad.write_text(json.dumps({"scope": [], "rules": []}), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(TOOL), "--root", str(root), "--config", str(bad)],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("TERMS_CONFIG_ERROR", proc.stdout)


if __name__ == "__main__":
    unittest.main()
