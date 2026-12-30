#!/usr/bin/env python3
"""文件守卫的外部行为测试。

只通过 CLI（子进程）验证：退出码、失败类别、输出中的文件名/类别/拒绝原因。
不导入被测模块、不测内部函数结构。运行：
    python -m unittest scripts.tests.test_file_guard -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "scripts" / "tools" / "file_guard.py"
MIB = 1024 * 1024


def run_guard(*args, cwd=None):
    """调用守卫 CLI，返回 (returncode, stdout+stderr)。"""
    proc = subprocess.run(
        [sys.executable, str(GUARD), *[str(a) for a in args]],
        cwd=str(cwd or ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout


class TestFileGuardCLI(unittest.TestCase):
    """Slice 1: 单个超过 50 MiB 的合成文件被拒绝，输出文件名/类别/拒绝原因。"""

    def test_oversize_file_denied_with_category_and_reason(self):
        with tempfile.TemporaryDirectory() as td:
            big = Path(td) / "big.bin"
            big.write_bytes(b"x" * (50 * MIB + 1))
            code, out = run_guard("--check-files", td)
        self.assertEqual(code, 1, f"EXIT_CODE: expected 1, got {code}\n{out}")
        self.assertIn("big.bin", out, f"FILENAME missing\n{out}")
        self.assertIn("SIZE_LIMIT", out, f"CATEGORY missing\n{out}")
        self.assertIn("52428801", out, f"REASON (byte count) missing\n{out}")


class TestSizeBoundary(unittest.TestCase):
    """Slice 2: 阈值边界（manifest 声明字节数，避免重复写 50MB 文件）。"""

    def _check_sizes(self, specs):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "manifest.json"
            manifest.write_text(
                json.dumps({"files": specs}), encoding="utf-8")
            return run_guard("--check-manifest", manifest, cwd=ROOT)

    def test_exactly_50mib_allowed(self):
        code, out = self._check_sizes(
            [{"path": "exact.bin", "size": 50 * MIB}])
        self.assertEqual(code, 0, f"边界值应放行\n{out}")
        self.assertIn("VIOLATIONS=0", out)

    def test_one_byte_under_50mib_allowed(self):
        code, out = self._check_sizes(
            [{"path": "under.bin", "size": 50 * MIB - 1}])
        self.assertEqual(code, 0, f"阈值下应放行\n{out}")

    def test_one_byte_over_50mib_denied_with_reason(self):
        code, out = self._check_sizes(
            [{"path": "over.bin", "size": 50 * MIB + 1}])
        self.assertEqual(code, 1, f"超阈值应拒绝\n{out}")
        self.assertIn("over.bin", out)
        self.assertIn("SIZE_LIMIT", out)
        self.assertIn("52428801", out)


class TestCacheAndDependency(unittest.TestCase):
    """Slice 3: 字节码缓存/依赖目录被拒绝；已跟踪基线文件只报 WARN（零误报）。"""

    def _check(self, specs):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "manifest.json"
            manifest.write_text(
                json.dumps({"files": specs}), encoding="utf-8")
            return run_guard("--check-manifest", manifest, cwd=ROOT)

    def test_pyc_file_denied(self):
        code, out = self._check([{"path": "pkg/mod.pyc", "size": 10}])
        self.assertEqual(code, 1, out)
        self.assertIn("mod.pyc", out)
        self.assertIn("BYTECODE_CACHE", out)

    def test_pycache_dir_denied(self):
        code, out = self._check(
            [{"path": "scripts/__pycache__/x.cpython-313.pyc", "size": 10}])
        self.assertEqual(code, 1, out)
        self.assertIn("BYTECODE_CACHE", out)

    def test_node_modules_denied(self):
        code, out = self._check(
            [{"path": "_pw_probe/node_modules/playwright/index.js", "size": 10}])
        self.assertEqual(code, 1, out)
        self.assertIn("DEPENDENCY_DIR", out)

    def test_venv_denied(self):
        code, out = self._check(
            [{"path": ".venv/lib/site-packages/foo.py", "size": 10}])
        self.assertEqual(code, 1, out)
        self.assertIn("DEPENDENCY_DIR", out)

    def test_baseline_debt_is_warn_not_fail(self):
        # 当前 HEAD 已跟踪的缓存文件：属历史欠账，只 WARN，不新增 FAIL。
        code, out = self._check([{
            "path": "scripts/__pycache__/repair.cpython-311.pyc",
            "size": 10,
            "baseline": True,
        }])
        self.assertEqual(code, 0, f"基线欠账不应新增 FAIL\n{out}")
        self.assertIn("WARN", out)
        self.assertIn("欠账", out)

    def test_legit_file_zero_findings(self):
        code, out = self._check([
            {"path": "scripts/tools/rule_router.py", "size": 9000},
            {"path": "docs/adr/0004-guard-regressions-only.md", "size": 2000},
        ])
        self.assertEqual(code, 0, out)
        self.assertIn("VIOLATIONS=0", out)


class TestKnownLargeReplay(unittest.TestCase):
    """Slice 4: 七个已知历史大文件全部被捕获（按 denylist，而非大小阈值）。"""

    KNOWN = [
        "_automation_runs/2026-12-09/db_backup_before_add_accounts.db",
        "data/monitor/backups/db_before_daily_2accts_20261208_195601.db",
        "data/monitor/backups/db_before_2accts_20261208_121228.db",
        "data/monitor/backups/db_before_aicodecell_20261208_114528.db",
        "_automation_runs/2026-12-10/we-mp-rss_server.log",
        "_automation_runs/2026-12-06/8001_server.log",
        "data/monitor/backups/db_before_badurl_fix_20261129_213137.db",
    ]

    def test_replay_captures_all_seven(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "manifest.json"
            manifest.write_text(json.dumps({"files": [
                {"path": p, "size": 1} for p in self.KNOWN
            ]}), encoding="utf-8")
            code, out = run_guard("--check-manifest", manifest, cwd=ROOT)
        self.assertEqual(code, 1, out)
        for p in self.KNOWN:
            self.assertIn(Path(p).name, out, f"未捕获：{p}\n{out}")
        self.assertIn("KNOWN_LARGE", out)
        self.assertIn("FAIL=7", out)

    def test_replay_known_file_as_baseline_is_warn(self):
        # 回放文件在 HEAD 中已跟踪时应降级为 WARN，不计新增 FAIL。
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "manifest.json"
            manifest.write_text(json.dumps({"files": [
                {"path": self.KNOWN[0], "size": 1, "baseline": True}
            ]}), encoding="utf-8")
            code, out = run_guard("--check-manifest", manifest, cwd=ROOT)
        self.assertEqual(code, 0, out)
        self.assertIn("WARN", out)
        self.assertIn("欠账", out)


class TestStabilityAndSafety(unittest.TestCase):
    """Slice 5: 退出码稳定、只读无副作用、输入错误稳定退出 2。"""

    def test_exit_code_stable_across_repeated_runs(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "m.json"
            manifest.write_text(json.dumps({"files": [
                {"path": "big.bin", "size": 50 * MIB + 1}]}), encoding="utf-8")
            r1 = run_guard("--check-manifest", manifest, cwd=ROOT)
            r2 = run_guard("--check-manifest", manifest, cwd=ROOT)
        self.assertEqual(r1[0], r2[0], "退出码不稳定")
        self.assertEqual(r1[1], r2[1], "输出不稳定")
        self.assertEqual(r1[0], 1)

    def test_guard_is_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "payload.txt"
            target.write_text("keep-me", encoding="utf-8")
            before = (target.read_bytes(), target.stat().st_mtime_ns)
            run_guard("--check-files", td, cwd=ROOT)
            after = (target.read_bytes(), target.stat().st_mtime_ns)
        self.assertEqual(before, after, "守卫修改了被检查文件")

    def test_input_error_exits_two(self):
        code, out = run_guard("--check-manifest", "/nonexistent/no.json", cwd=ROOT)
        self.assertEqual(code, 2, f"输入错误应稳定退出 2\n{out}")
        self.assertIn("GUARD_INPUT_ERROR", out)


class TestStagedInterception(unittest.TestCase):
    """Slice 6: 暂存新增文件在进入仓库前被拦截（真实 git 仓库）。"""

    def test_staged_oversize_file_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
            (repo / "seed.txt").write_text("init", encoding="utf-8")
            subprocess.run(["git", "add", "seed.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
            big = repo / "new.db"
            big.write_bytes(b"x" * (50 * MIB + 1))
            subprocess.run(["git", "add", "new.db"], cwd=repo, check=True)
            code, out = run_guard("--check-staged", "--repo", repo, cwd=repo)
        self.assertEqual(code, 1, f"暂存大文件应拦截\n{out}")
        self.assertIn("new.db", out)
        self.assertIn("SIZE_LIMIT", out)


    def test_missing_config_fails_closed(self):
        # 配置不可用时必须退出 2，绝不静默回退（防 replay 假绿）。
        import os
        cfg = ROOT / "config" / "file_guard.json"
        backup = cfg.read_bytes()
        try:
            cfg.write_text("{bad json", encoding="utf-8")
            code, out = run_guard("--check-head", cwd=ROOT)
        finally:
            cfg.write_bytes(backup)
        self.assertEqual(code, 2, f"配置损坏应 fail-closed 退出 2\n{out}")
        self.assertIn("GUARD_INPUT_ERROR", out)


    def test_git_ls_files_failure_fails_closed(self):
        # 非 Git 目录不能返回空集合后判 PASS；必须是输入错误退出 2。
        with tempfile.TemporaryDirectory() as td:
            code, out = run_guard("--check-head", "--repo", td, cwd=td)
        self.assertEqual(code, 2, out)
        self.assertIn("GUARD_INPUT_ERROR", out)
        self.assertNotIn("CHECKED=0", out)


class TestScratchLocation(unittest.TestCase):
    """Slice 7: 一次性脚本不得新增在 scripts/tools 顶层（retro #7）。

    新增 FAIL；历史已跟踪基线只 WARN。允许落点 _automation_runs/<日期>/ 与
    scripts/tools/_scratch/ 不命中，正式工具（非一次性前缀）不命中。
    """

    def _check(self, specs):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "manifest.json"
            manifest.write_text(
                json.dumps({"files": specs}), encoding="utf-8")
            return run_guard("--check-manifest", manifest, cwd=ROOT)

    def test_new_probe_script_in_tools_denied(self):
        code, out = self._check(
            [{"path": "scripts/tools/probe_new.py", "size": 10}])
        self.assertEqual(code, 1, out)
        self.assertIn("probe_new.py", out)
        self.assertIn("SCRATCH_LOCATION", out)

    def test_all_scratch_prefixes_captured(self):
        names = ["_tools_x.py", "analyze_x.py", "apply_x.py", "deep_dig_x.py",
                 "diag_x.py", "diagnose_x.py", "dump_x.py", "fetch_x.py",
                 "probe_x.py"]
        specs = [{"path": f"scripts/tools/{n}", "size": 1} for n in names]
        code, out = self._check(specs)
        self.assertEqual(code, 1, out)
        self.assertIn(f"FAIL={len(names)}", out)
        self.assertIn("SCRATCH_LOCATION", out)

    def test_baseline_scratch_is_warn_not_fail(self):
        code, out = self._check([{
            "path": "scripts/tools/probe_legacy.py",
            "size": 10,
            "baseline": True,
        }])
        self.assertEqual(code, 0, f"基线欠账不应新增 FAIL\n{out}")
        self.assertIn("WARN", out)
        self.assertIn("欠账", out)
        self.assertIn("SCRATCH_LOCATION", out)

    def test_automation_runs_allowed(self):
        code, out = self._check([
            {"path": "_automation_runs/2026-12-21/probe_tmp.py", "size": 10},
            {"path": "_automation_runs/2026-12-21/analyze_v9.py", "size": 10},
        ])
        self.assertEqual(code, 0, out)
        self.assertIn("VIOLATIONS=0", out)
        self.assertNotIn("SCRATCH_LOCATION", out)

    def test_tools_scratch_subdir_allowed(self):
        code, out = self._check([
            {"path": "scripts/tools/_scratch/probe_tmp.py", "size": 10},
        ])
        self.assertEqual(code, 0, out)
        self.assertIn("VIOLATIONS=0", out)
        self.assertNotIn("SCRATCH_LOCATION", out)

    def test_legit_tools_not_flagged(self):
        code, out = self._check([
            {"path": "scripts/tools/rule_router.py", "size": 9000},
            {"path": "scripts/tools/write_gateway.py", "size": 9000},
            {"path": "scripts/tools/check_all.py", "size": 9000},
        ])
        self.assertEqual(code, 0, out)
        self.assertIn("VIOLATIONS=0", out)
        self.assertNotIn("SCRATCH_LOCATION", out)

    def test_scratch_nested_subdir_not_flagged(self):
        # 顶层名匹配但不在 scripts/tools 直接子级，不命中。
        code, out = self._check([
            {"path": "docs/probe_notes.py", "size": 10},
            {"path": "scripts/monitor/analyze_helper.py", "size": 10},
        ])
        self.assertEqual(code, 0, out)
        self.assertNotIn("SCRATCH_LOCATION", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
