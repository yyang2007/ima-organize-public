#!/usr/bin/env python3
"""tests for scripts/tools/daily_run.py — spec #34 / issue #40.

黑盒 CLI 测试：所有阶段 CLI / 验证守卫 / 通知器均通过临时目录里的假脚本注入，
临时目录位于系统 temp（不在仓库内）。不联网、不调真实 IMA、不写真实业务状态。
"""
import json
import os
import shutil
import tempfile
import textwrap
import unittest
from pathlib import Path

from scripts.tests._spec28_testutil import ROOT, run

DAILY = ROOT / "scripts" / "tools" / "daily_run.py"

STAGE_NAMES = [
    "stage0_0_discover",
    "stage0_0_write",
    "stage0_collect",
    "stage0_identity_mirror",
    "stage0_diff",
    "stage35_backfill",
    "stage36_relocation_topic_plan",
    "stage36_relocation_topic",
    "stage36_relocation_regular_plan",
    "stage36_relocation_regular",
    "guard_verify",
    "guard_bypass",
    "guard_ima_duplicates",
]
# P3：默认链只做只读 stage0_0_discover，写阶段默认关闭
STAGE_NAMES_DEFAULT = [n for n in STAGE_NAMES if n != "stage0_0_write"]


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8")


def make_accounts(path, names):
    write_json(path, {"accounts": [{"name": n, "wechat_id": ""} for n in names]})


def write_fake_stage(path, *, name, exit_code=0, result=None, emit_stdout=True,
                     touch_marker=None, extra=None):
    """假阶段 CLI：把 result 写到 {report} 并在 stdout 打印含 {"date" 的行。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = textwrap.dedent(f'''\
        import json, os, sys
        from pathlib import Path
        result = {repr(result if result is not None else {})}
        report = os.environ.get("FAKE_REPORT", "")
        if "--report" in sys.argv:
            report = sys.argv[sys.argv.index("--report") + 1]
        if report and not report.startswith("{{"):
            Path(report).parent.mkdir(parents=True, exist_ok=True)
            Path(report).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        marker = os.environ.get("FAKE_MARKER", "")
        if marker:
            Path(marker).parent.mkdir(parents=True, exist_ok=True)
            with Path(marker).open("a", encoding="utf-8") as fh:
                fh.write({json.dumps(name)} + "\\n")
        if {str(bool(emit_stdout))}:
            print("log line before json")
            print('A line with {{"date" marker to prove we never scrape last line')
            print(json.dumps(result, ensure_ascii=False))
            print("log line after json")
        {extra or "pass"}
        sys.exit({int(exit_code)})
    ''')
    path.write_text(body, encoding="utf-8")


def fake_cmd(script, marker=None, report_path=None):
    cmd = f'"{sys_executable()}" "{str(script).replace(chr(92), "/")}"'
    return cmd


def sys_executable():
    import sys
    return sys.executable


class DailyRunTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.config = self.root / "accounts.json"
        self.run_dir = self.root / "runs" / "2026-12-16"
        self.marker = self.root / "invoked.jsonl"
        self.notifier_log = self.root / "notified.jsonl"
        # issue #43 注入暂停闸门：隔离到系统 temp，不触碰仓库 config/pause.json
        self.pause_path = self.root / "pause.json"
        write_json(self.pause_path, {"paused": False})
        make_accounts(self.config, ["账号甲", "账号乙", "账号丙"])
        self.fake_dir = self.root / "fakes"
        self.fake_dir.mkdir(parents=True, exist_ok=True)
        good_verify = {
            "ok": True, "date": "2026-12-16",
            "results": [
                {"level": "FAIL", "code": "I2_token_url_new", "ok": True,
                 "detail": "cutoff=2026-12-01 新增空壳 0 条"},
            ],
        }
        good_bypass = {"date": "2026-12-16", "files": 42, "violations": [], "allowed": []}
        self.results = {
            "stage0_0_discover": {"date": "2026-12-16", "status": "OK",
                                  "counts": {}, "new_accounts": []},
            "stage0_0_write": {"date": "2026-12-16", "status": "OK",
                               "counts": {}, "imported_count": 0},
            "stage0_collect": {"date": "2026-12-16", "counts": {"scanned": 12},
                               "network_confirmed": False},
            "stage0_identity_mirror": {"date": "2026-12-16", "counts": {"rows": 2}},
            "stage0_diff": {"date": "2026-12-16", "counts": {"candidates": 3}},
            "stage35_backfill": {"date": "2026-12-16", "counts": {"added": 3, "failed": 0},
                                 "pending": [{"old_url": "u1"}], "reason_codes": []},
            "stage36_relocation_topic_plan": {"date": "2026-12-16", "counts": {"rows": 1}},
            "stage36_relocation_topic": {"date": "2026-12-16", "counts": {"moved": 2,
                                          "failed": 0}, "reason_codes": []},
            "stage36_relocation_regular_plan": {"date": "2026-12-16", "counts": {"rows": 0}},
            "stage36_relocation_regular": {"date": "2026-12-16", "counts": {"moved": 1,
                                            "failed": 0}, "reason_codes": []},
            "guard_verify": good_verify,
            "guard_bypass": good_bypass,
            "guard_ima_duplicates": {"date": "2026-12-16", "ok": True,
                                     "duplicate_groups": 0, "extra_rows": 0,
                                     "reason_codes": []},
        }
        self.exit_codes = {n: 0 for n in STAGE_NAMES}
        for n in STAGE_NAMES:
            self._install_fake(n, self.results[n], self.exit_codes[n])

    def _install_fake(self, name, result, exit_code=0, extra=None):
        write_fake_stage(self.fake_dir / f"{name}.py", name=name, exit_code=exit_code,
                         result=result, extra=extra)

    def stage_cmds(self):
        args = []
        for name in STAGE_NAMES:
            cmd = fake_cmd(self.fake_dir / f"{name}.py") + ' --report {report}'
            args += ["--stage-cmd", f"{name}={cmd}"]
        return args

    def invoke(self, *extra, config=None, stages=None, override=None):
        args = [str(DAILY), "run", "--mode", "auto",
                "--config", str(config or self.config), "--run-dir", str(self.run_dir),
                "--now", "2026-12-16T00:00:00", "--offline",
                "--pause-path", str(self.pause_path)]
        if stages is not None:
            args += ["--stages", ",".join(stages)]
        args += self.stage_cmds()
        if override:
            for name, patch in override.items():
                args += ["--stage-cmd", f"{name}={patch}"]
        notice = fake_cmd(self.fake_dir / "notifier.py")
        # 注入通知器脚本：把 stdin 的 alert 追加到日志
        (self.fake_dir / "notifier.py").write_text(textwrap.dedent('''\
            import sys
            from pathlib import Path
            data = sys.stdin.read()
            p = Path(sys.argv[1])
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(data.strip() + "\\n")
        '''), encoding="utf-8")
        args += ["--notifier", f'{notice} "{str(self.notifier_log).replace(chr(92), "/")}"']
        args += list(extra)
        return run(*args, cwd=ROOT, env={"FAKE_MARKER": str(self.marker)})

    def report(self):
        return json.loads((self.run_dir / "run_report.json").read_text(encoding="utf-8"))

    def invoked(self):
        if not self.marker.is_file():
            return []
        return [line.strip() for line in self.marker.read_text(encoding="utf-8").splitlines()
                if line.strip()]


class TestStageOrderAndFailFast(DailyRunTestBase):
    def test_stage_order_honored_and_report_schema(self):
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.invoked(), STAGE_NAMES_DEFAULT)
        rpt = self.report()
        self.assertEqual([s["name"] for s in rpt["stages"]], STAGE_NAMES_DEFAULT)
        self.assertEqual(rpt["date"], "2026-12-16")
        self.assertEqual(rpt["mode"], "auto")
        self.assertEqual(rpt["accounts_count"], 3)
        self.assertEqual(rpt["accounts_source"], str(self.config))
        self.assertTrue(rpt["guard"]["ok"])
        self.assertTrue(rpt["no_gateway_bypass"])
        self.assertFalse(rpt["network_confirmed"])
        self.assertEqual(rpt["exit_status"], 0)
        for key in ("date", "accounts", "found", "added", "failed", "run_id",
                    "pending_list", "alerts", "guard", "plan_sha256"):
            self.assertIn(key, rpt, key)
        self.assertEqual(rpt["accounts"], 3)
        self.assertEqual(rpt["found"], 15)
        self.assertEqual(rpt["added"], 6)
        self.assertEqual(rpt["failed"], 0)
        self.assertEqual(rpt["pending_list"], [{"old_url": "u1"}])
        self.assertEqual(rpt["guard"]["FAIL"], 0)
        self.assertEqual(rpt["guard"]["I2_new_shell"], 0)
        self.assertEqual(rpt["guard"]["unaccounted"], 0)
        self.assertTrue((self.run_dir / "plan_summary.json").is_file())
        self.assertTrue((self.run_dir / "run.md").is_file())

    def test_failing_stage_stops_later_stages(self):
        bad = dict(self.results["stage35_backfill"])
        bad["reason_codes"] = ["IMA_CALL_EXCEPTION"]
        self._install_fake("stage35_backfill", bad, 3)
        proc = self.invoke()
        self.assertNotEqual(proc.returncode, 0)
        stop_at = STAGE_NAMES_DEFAULT.index("stage35_backfill") + 1
        self.assertEqual(self.invoked(), STAGE_NAMES_DEFAULT[:stop_at])
        rpt = self.report()
        self.assertNotEqual(rpt["exit_status"], 0)
        self.assertEqual([s["name"] for s in rpt["stages"]], STAGE_NAMES_DEFAULT[:stop_at])
        self.assertEqual(rpt["stages"][stop_at - 1]["exit_code"], 3)
        self.assertEqual(rpt["stages"][stop_at - 1]["status"], "FAIL")
        self.assertTrue(rpt["alerts"])

    def test_nonzero_exit_without_json_stops(self):
        self._install_fake("stage0_collect", {}, 7)
        proc = self.invoke()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.invoked(),
                         STAGE_NAMES_DEFAULT[:STAGE_NAMES_DEFAULT.index("stage0_collect") + 1])
        self.assertNotEqual(self.report()["exit_status"], 0)

    def test_stages_subset_keeps_fixed_order(self):
        # 打乱输入顺序，验证按 STAGE_ORDER 固定相对顺序执行（守卫须都选中以判绿）。
        proc = self.invoke(stages=["guard_bypass", "guard_verify", "stage35_backfill",
                                   "stage0_collect"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.invoked(),
                         ["stage0_collect", "stage35_backfill",
                          "guard_verify", "guard_bypass"])
        self.assertEqual([s["name"] for s in self.report()["stages"]], self.invoked())


class TestManualMode(DailyRunTestBase):
    def test_manual_preview_no_writes_without_confirm(self):
        args = [str(DAILY), "run", "--mode", "manual",
                "--config", str(self.config), "--run-dir", str(self.run_dir),
                "--now", "2026-12-16T00:00:00", "--offline",
                "--pause-path", str(self.pause_path)]
        args += self.stage_cmds()
        proc = run(*args, cwd=ROOT, env={"FAKE_MARKER": str(self.marker)})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        expected = [n for n in STAGE_NAMES if n not in
                    ("stage0_0_write", "stage35_backfill",
                     "stage36_relocation_topic", "stage36_relocation_regular")]
        self.assertEqual(self.invoked(), expected)
        rpt = self.report()
        self.assertEqual(rpt["mode"], "manual")
        self.assertTrue(rpt["dry_run"])
        self.assertEqual(rpt["confirm_state"], "PENDING")
        self.assertEqual(rpt["exit_status"], 0)
        self.assertTrue((self.run_dir / "plan_summary.json").is_file())
        plan = json.loads((self.run_dir / "plan_summary.json").read_text(encoding="utf-8"))
        self.assertIn("plan_sha256", plan)

    def test_manual_confirm_token_gate(self):
        # 第一次 preview 取 plan sha
        preview = [str(DAILY), "run", "--mode", "manual",
                   "--config", str(self.config), "--run-dir", str(self.run_dir),
                   "--now", "2026-12-16T00:00:00", "--offline",
                   "--pause-path", str(self.pause_path)]
        preview += self.stage_cmds()
        run(*preview, cwd=ROOT, env={"FAKE_MARKER": str(self.marker)})
        sha = json.loads((self.run_dir / "plan_summary.json").read_text(encoding="utf-8"))["plan_sha256"]

        bad = run(*(preview + ["--confirm-token", "deadbeef"]), cwd=ROOT,
                  env={"FAKE_MARKER": str(self.marker)})
        self.assertNotEqual(bad.returncode, 0)
        rpt = self.report()
        self.assertEqual(rpt["confirm_state"], "MISMATCH")
        self.assertNotEqual(rpt["exit_status"], 0)

        self.marker.write_text("", encoding="utf-8")
        good = run(*(preview + ["--confirm-token", sha]), cwd=ROOT,
                   env={"FAKE_MARKER": str(self.marker)})
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.assertEqual(self.invoked(), STAGE_NAMES_DEFAULT)
        rpt = self.report()
        self.assertEqual(rpt["confirm_state"], "CONFIRMED")
        self.assertFalse(rpt["dry_run"])


class TestGuardAndBypass(DailyRunTestBase):
    def test_guard_ok_only_when_all_zero(self):
        cases = [
            ({"ok": False}, "GUARD_NOT_OK"),
            ({"FAIL": 1}, "FAIL_POSITIVE"),
            ({"I2_new_shell": 1}, "I2_POSITIVE"),
            ({"unaccounted": 1}, "UNACCOUNTED_POSITIVE"),
        ]
        for patch, label in cases:
            with self.subTest(label=label):
                v = dict(self.results["guard_verify"])
                v.update(patch)
                self._install_fake("guard_verify", v, 0 if "ok" in patch else 0)
                self.marker.write_text("", encoding="utf-8")
                proc = self.invoke()
                self.assertNotEqual(proc.returncode, 0, label)
                rpt = self.report()
                self.assertFalse(rpt["guard"]["ok"], label)
                self.assertNotEqual(rpt["exit_status"], 0, label)

    def test_bypass_violations_disable_no_gateway_bypass(self):
        b = dict(self.results["guard_bypass"])
        b["violations"] = [{"path": "scripts/x.py", "pattern": "import_urls"}]
        self._install_fake("guard_bypass", b, 1)
        proc = self.invoke()
        self.assertNotEqual(proc.returncode, 0)
        rpt = self.report()
        self.assertFalse(rpt["no_gateway_bypass"])
        self.assertFalse(rpt["guard"]["ok"])

    def test_ima_duplicates_guard_red(self):
        d = dict(self.results["guard_ima_duplicates"])
        d.update({"ok": False, "duplicate_groups": 3, "extra_rows": 4,
                  "reason_codes": ["IMA_DUPLICATE_GROUPS"]})
        self._install_fake("guard_ima_duplicates", d, 1)
        proc = self.invoke()
        self.assertNotEqual(proc.returncode, 0)
        rpt = self.report()
        self.assertFalse(rpt["guard"]["ok"])
        self.assertFalse(rpt["guard"]["ima_duplicates_ok"])
        self.assertEqual(rpt["guard"]["duplicate_groups"], 3)
        codes = [c for a in rpt["alerts"] for c in (a.get("reason_codes") or [])]
        self.assertIn("IMA_DUPLICATE_GROUPS", codes)

    def test_bypass_result_embedded_in_guard_section(self):
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0)
        g = self.report()["guard"]
        self.assertEqual(g["bypass"]["violations"], [])
        self.assertIn("verify", g)

    def test_notifier_receives_hard_alert(self):
        bad = dict(self.results["stage36_relocation_topic"])
        bad["reason_codes"] = ["MOVE_FAILED"]
        self._install_fake("stage36_relocation_topic", bad, 4)
        self.invoke()
        content = self.notifier_log.read_text(encoding="utf-8")
        self.assertIn("STAGE_FAILED", content)


class TestStage0WriteGate(DailyRunTestBase):
    def test_default_chain_only_readonly_discovery(self):
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.invoked(), STAGE_NAMES_DEFAULT)
        plan = json.loads((self.run_dir / "plan_summary.json").read_text(encoding="utf-8"))
        self.assertNotIn("stage0_0_write", [s["name"] for s in plan["stages"]])
        self.assertIn("stage0_0_discover", [s["name"] for s in plan["stages"]])

    def test_runtime_config_explicit_enable_turns_on_write_stage(self):
        make_accounts(self.config, ["账号甲"])
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg["weread_new_accounts"] = {"stage0_write_enabled": True}
        write_json(self.config, cfg)
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.invoked(), STAGE_NAMES)
        plan = json.loads((self.run_dir / "plan_summary.json").read_text(encoding="utf-8"))
        self.assertIn("stage0_0_write", [s["name"] for s in plan["stages"]])

    def test_cli_flag_requires_confirm_token(self):
        self.marker.write_text("", encoding="utf-8")
        first = self.invoke("--enable-stage0-write")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(self.invoked(), STAGE_NAMES_DEFAULT)
        rpt = self.report()
        write_rec = next(s for s in rpt["stages"] if s["name"] == "stage0_0_write")
        self.assertEqual(write_rec["status"], "SKIPPED_PENDING_CONFIRM")
        sha = json.loads((self.run_dir / "plan_summary.json").read_text(
            encoding="utf-8"))["plan_sha256"]
        self.marker.write_text("", encoding="utf-8")
        second = self.invoke("--enable-stage0-write", "--confirm-token", sha)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(self.invoked(), STAGE_NAMES)


class TestConfigAndReproducibility(DailyRunTestBase):
    def test_account_config_driven(self):
        make_accounts(self.config, ["甲"])
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.report()["accounts_count"], 1)
        make_accounts(self.config, ["甲", "乙", "丙", "丁", "戊"])
        self.invoke()
        self.assertEqual(self.report()["accounts_count"], 5)

    def test_empty_or_unmapped_accounts_fail_closed(self):
        for names in ([], [{"wechat_id": "x"}], [{"name": "ok"}, {"wechat_id": "bad"}]):
            with self.subTest(names=names):
                write_json(self.config, {"accounts": names})
                self.marker.write_text("", encoding="utf-8")
                proc = self.invoke()
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotEqual(self.report()["exit_status"], 0)
                self.assertEqual(self.invoked(), [])

    def test_rerun_stable_fields(self):
        fields = ("date", "run_id", "mode", "accounts_count", "accounts_source",
                  "found", "added", "failed", "network_confirmed", "plan_sha256")
        first = self.invoke()
        self.assertEqual(first.returncode, 0)
        a = self.report()
        self.marker.write_text("", encoding="utf-8")
        second = self.invoke()
        self.assertEqual(second.returncode, 0)
        b = self.report()
        for key in fields:
            self.assertEqual(a[key], b[key], key)
        self.assertEqual([s["name"] for s in a["stages"]], [s["name"] for s in b["stages"]])
        self.assertEqual(a["guard"], b["guard"])

    def test_offline_flags_honest(self):
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(self.report()["network_confirmed"])
        self.assertTrue(self.report()["offline"])

    def test_report_arg_override(self):
        custom = self.root / "custom" / "report.json"
        proc = self.invoke("--report", str(custom))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(custom.is_file())
        self.assertEqual(json.loads(custom.read_text(encoding="utf-8"))["date"], "2026-12-16")


class TestSelfTest(unittest.TestCase):
    def test_self_test_red_green(self):
        proc = run(str(DAILY), "--self-test", cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("SELFTEST PASS", proc.stdout)

    def test_import_side_effect_free(self):
        proc = run("-c",
                   "import sys; sys.path.insert(0, r'" + str(ROOT) + "'); "
                   "import scripts.tools.daily_run as d; "
                   "print('IMPORT_OK', d.STAGE_ORDER[0]['name'])",
                   cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("IMPORT_OK stage0_0_discover", proc.stdout)


if __name__ == "__main__":
    unittest.main()
