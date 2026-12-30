#!/usr/bin/env python3
"""scripts/tools/exception_policy.py + daily_run.py #43 集成黑盒测试。

全程 CLI 子进程（_spec28_testutil.run 过滤 IMA_*/禁字节码），临时目录位于系统 temp；
阶段 CLI / 通知器 / pause 路径全部注入假实现，不联网、不调真实 IMA、不改仓库状态。
四类硬异常均做故障注入 RED/GREEN：正常路径判绿、故障路径判红。
"""
import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from scripts.tests._spec28_testutil import ROOT, run

POLICY = ROOT / "scripts" / "tools" / "exception_policy.py"
DAILY = ROOT / "scripts" / "tools" / "daily_run.py"
STAGES = ["stage0_collect", "stage0_identity_mirror", "stage0_diff",
          "stage35_backfill", "stage36_relocation_topic_plan",
          "stage36_relocation_topic", "stage36_relocation_regular_plan",
          "stage36_relocation_regular", "guard_verify", "guard_bypass",
          "guard_ima_duplicates"]
GOOD_VERIFY = {"date": "2026-12-16", "ok": True,
               "results": [{"level": "FAIL", "code": "I2_token_url_new", "ok": True,
                            "detail": "新增空壳 0 条"}]}
GOOD_BYPASS = {"date": "2026-12-16", "violations": [], "allowed": []}
GOOD_DUP = {"date": "2026-12-16", "ok": True, "duplicate_groups": 0, "extra_rows": 0,
            "reason_codes": []}


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8")


def write_fake_stage(path, name, result, exit_code=0):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(f'''\
        import json, os, sys
        from pathlib import Path
        result = {repr(result)}
        report = ""
        if "--report" in sys.argv:
            report = sys.argv[sys.argv.index("--report") + 1]
        if report:
            Path(report).parent.mkdir(parents=True, exist_ok=True)
            Path(report).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        marker = os.environ.get("FAKE_MARKER", "")
        if marker:
            Path(marker).parent.mkdir(parents=True, exist_ok=True)
            with Path(marker).open("a", encoding="utf-8") as fh:
                fh.write({json.dumps(name)} + "\\n")
        print(json.dumps(result, ensure_ascii=False))
        sys.exit({int(exit_code)})
    '''), encoding="utf-8")


def write_fake_notifier(path, log):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent('''\
        import sys
        from pathlib import Path
        data = sys.stdin.read().strip()
        p = Path(sys.argv[1])
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(data + "\\n")
    '''), encoding="utf-8")


class ExceptionPolicyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.config = self.root / "accounts.json"
        write_json(self.config, {"accounts": [{"name": "账号甲"}, {"name": "账号乙"}]})
        self.run_dir = self.root / "runs" / "2026-12-16"
        self.marker = self.root / "invoked.jsonl"
        self.notifier_log = self.root / "notified.jsonl"
        self.pause_path = self.root / "pause.json"
        write_json(self.pause_path, {"paused": False})
        self.fakes = self.root / "fakes"
        self.results = {
            "stage0_collect": {"date": "2026-12-16", "counts": {"scanned": 5}},
            "stage0_identity_mirror": {"date": "2026-12-16", "counts": {"rows": 1}},
            "stage0_diff": {"date": "2026-12-16", "counts": {"candidates": 1}},
            "stage35_backfill": {"date": "2026-12-16", "counts": {"added": 1, "failed": 0}},
            "stage36_relocation_topic_plan": {"date": "2026-12-16", "counts": {"rows": 0}},
            "stage36_relocation_topic": {"date": "2026-12-16", "counts": {"moved": 1}},
            "stage36_relocation_regular_plan": {"date": "2026-12-16", "counts": {"rows": 0}},
            "stage36_relocation_regular": {"date": "2026-12-16", "counts": {"moved": 1}},
            "guard_verify": GOOD_VERIFY,
            "guard_bypass": GOOD_BYPASS,
            "guard_ima_duplicates": GOOD_DUP,
        }
        for name in STAGES:
            self.install(name, self.results[name])
        write_fake_notifier(self.fakes / "notifier.py", self.notifier_log)

    def install(self, name, result, exit_code=0):
        write_fake_stage(self.fakes / f"{name}.py", name, result, exit_code)

    def invoked(self):
        if not self.marker.is_file():
            return []
        return [line.strip() for line in self.marker.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def notifier_alerts(self):
        if not self.notifier_log.is_file():
            return []
        return [json.loads(line) for line in self.notifier_log.read_text(encoding="utf-8")
                .splitlines() if line.strip()]

    def report(self):
        return json.loads((self.run_dir / "run_report.json").read_text(encoding="utf-8"))

    def paused(self):
        return json.loads(self.pause_path.read_text(encoding="utf-8")).get("paused") is True

    def daily_args(self, threshold=None):
        py = sys.executable
        args = [str(DAILY), "run", "--mode", "auto", "--config", str(self.config),
                "--run-dir", str(self.run_dir), "--now", "2026-12-16T00:00:00",
                "--offline", "--pause-path", str(self.pause_path)]
        for name in STAGES:
            cmd = (f'"{py}" "{str(self.fakes / (name + ".py")).replace(chr(92), "/")}" '
                   f'--report {{report}}')
            args += ["--stage-cmd", f"{name}={cmd}"]
        notifier = (f'"{py}" "{str(self.fakes / "notifier.py").replace(chr(92), "/")}" '
                    f'"{str(self.notifier_log).replace(chr(92), "/")}"')
        args += ["--notifier", notifier]
        if threshold is not None:
            args += ["--threshold", str(threshold)]
        return args

    def invoke_daily(self, threshold=None):
        return run(*self.daily_args(threshold), cwd=ROOT,
                   env={"FAKE_MARKER": str(self.marker)})

    def reset(self):
        self.marker.write_text("", encoding="utf-8")
        self.notifier_log.write_text("", encoding="utf-8")
        write_json(self.pause_path, {"paused": False})


class TestNormalPath(ExceptionPolicyBase):
    def test_green_no_hard_alert_no_pause_exit_zero(self):
        proc = self.invoke_daily()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.invoked(), STAGES)
        self.assertFalse(self.paused())
        self.assertFalse(any(a["severity"] == "hard" for a in self.notifier_alerts()))
        rpt = self.report()
        self.assertEqual(rpt["exit_status"], 0)
        self.assertFalse(rpt["pause_state"]["paused"])
        self.assertFalse(rpt["network_confirmed"])
        self.assertEqual(rpt["notification_delivery"], "file/stdout (offline)")

    def test_offline_alert_flags_honest(self):
        bad = dict(self.results["stage35_backfill"], reason_codes=["IMA_CALL_EXCEPTION"])
        self.install("stage35_backfill", bad)
        self.invoke_daily()
        alerts = self.notifier_alerts()
        self.assertTrue(alerts)
        for alert in alerts:
            self.assertEqual(alert["notification_delivery"], "file/stdout (offline)")
            self.assertFalse(alert["network_confirmed"])
        self.assertTrue((self.run_dir / "alerts.jsonl").is_file())
        last = json.loads((self.run_dir / "last_alert.json").read_text(encoding="utf-8"))
        self.assertEqual(last["severity"], "hard")


class TestFourHardClasses(ExceptionPolicyBase):
    def assert_hard_block(self, *, stop_after, reason_fragment):
        proc = self.invoke_daily()
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self.paused(), "硬异常必须置持久 pause flag")
        self.assertEqual(self.invoked(), STAGES[:stop_after],
                         "硬异常后不得执行后续阶段")
        rpt = self.report()
        self.assertNotEqual(rpt["exit_status"], 0)
        self.assertTrue(rpt["pause_state"]["paused"])
        hard = [a for a in rpt["alerts"] if a.get("severity") == "hard"]
        self.assertTrue(hard)
        self.assertTrue(any(reason_fragment in json.dumps(a, ensure_ascii=False)
                            for a in hard), hard)
        self.assertTrue(any(a.get("severity") == "hard" for a in self.notifier_alerts()))

    def test_hard_write_api_failure(self):
        bad = dict(self.results["stage35_backfill"], reason_codes=["IMA_CALL_EXCEPTION"])
        self.install("stage35_backfill", bad)
        self.assert_hard_block(stop_after=4, reason_fragment="IMA_CALL_EXCEPTION")

    def test_hard_guard_fail_and_i2(self):
        for label, patch in (("FAIL", {"ok": False, "FAIL": 1}),
                             ("I2", {"I2_new_shell": 2})):
            with self.subTest(label=label):
                self.reset()
                guard = dict(GOOD_VERIFY)
                guard.update(patch)
                self.install("guard_verify", guard)
                self.assert_hard_block(stop_after=9, reason_fragment="GUARD_FAIL" if label == "FAIL"
                                       else "I2_NEW_SHELL")

    def test_hard_unaccounted(self):
        bad = dict(self.results["stage35_backfill"], unaccounted=2)
        self.install("stage35_backfill", bad)
        self.assert_hard_block(stop_after=4, reason_fragment="UNACCOUNTED")

    def test_hard_credential_expiry_no_auto_refresh(self):
        for code in ("skey_expired", "-2012", "skey_expired_twice"):
            with self.subTest(code=code):
                self.reset()
                bad = dict(self.results["stage35_backfill"], reason_codes=[code])
                self.install("stage35_backfill", bad)
                self.assert_hard_block(stop_after=4, reason_fragment=code)
                alerts = self.notifier_alerts()
                hard = [a for a in alerts if a.get("severity") == "hard"]
                self.assertTrue(any(a.get("credential_manual_update_required")
                                    and "NO_AUTO_REFRESH" in a.get("reason", "")
                                    for a in hard), hard)
                self.assertEqual(self.invoked(), STAGES[:4])


class TestPendingAndThreshold(ExceptionPolicyBase):
    def pending_result(self):
        return dict(self.results["stage35_backfill"],
                    reason_codes=["IMA_MATCH_AMBIGUOUS", "no_target"],
                    pending=[{"reason_code": "IMA_MATCH_AMBIGUOUS"},
                             {"reason_code": "no_target"},
                             {"reason_code": "OG_URL_MISSING"}])

    def test_pending_multi_match_no_target_notify_but_not_block(self):
        self.install("stage35_backfill", self.pending_result())
        proc = self.invoke_daily(threshold=10)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(self.paused())
        self.assertEqual(self.invoked(), STAGES)
        rpt = self.report()
        self.assertEqual(rpt["exit_status"], 0)
        self.assertEqual(len(rpt["pending_list"]), 3)
        self.assertTrue(any(a["code"] == "PENDING_ITEMS" for a in rpt["alerts"]))
        self.assertTrue(any(a["severity"] == "pending" for a in self.notifier_alerts()))

    def test_pending_threshold_escalates_to_hard(self):
        self.install("stage35_backfill", self.pending_result())
        proc = self.invoke_daily(threshold=3)
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(self.paused())
        self.assertLess(len(self.invoked()), len(STAGES))
        hard = [a for a in self.report()["alerts"] if a.get("severity") == "hard"]
        self.assertTrue(any("PENDING_THRESHOLD_EXCEEDED" in a.get("reason", "") for a in hard))


class TestClassificationSemantics(unittest.TestCase):
    """review I1/I2：pending 去重计数；-2012 仅精确码判凭据失效。"""

    def classify_cli(self, value, threshold=3):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "value.json"
            write_json(path, value)
            proc = run(str(POLICY), "classify", "--input", str(path),
                       "--threshold", str(threshold), "--json", cwd=ROOT)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout.strip().splitlines()[-1])["severity"]

    def test_two_pending_items_not_hard_at_threshold_three(self):
        value = {"reason_codes": ["REJECT_TOKEN_LINK", "OG_URL_MISSING"],
                 "pending": [{"review_id": "r1", "reason_code": "REJECT_TOKEN_LINK"},
                             {"review_id": "r2", "reason_code": "OG_URL_MISSING"}]}
        self.assertEqual(self.classify_cli(value, 3), "pending")

    def test_deduplicated_pending_key_counts_once(self):
        value = {"reason_codes": ["OG_URL_MISSING"],
                 "pending": [{"review_id": "r1"}, {"review_id": "r1"}]}
        self.assertEqual(self.classify_cli(value, 2), "pending")

    def test_denominator_2012_is_not_credential_hard(self):
        for code in ("denominator_unavailable_-2012", "DENOMINATOR_UNAVAILABLE",
                     "denominator_unavailable_401"):
            with self.subTest(code=code):
                self.assertNotEqual(self.classify_cli({"reason_codes": [code]}), "hard")

    def test_exact_credential_codes_are_hard(self):
        for code in ("-2012", "skey_expired", "SKEY_EXPIRED", "50002"):
            with self.subTest(code=code):
                self.assertEqual(self.classify_cli({"reason_codes": [code]}), "hard")

    def test_shared_hard_evidence_helper(self):
        script = (
            "import sys; sys.path.insert(0, r'" + str(ROOT) + "'); "
            "from scripts.tools import daily_run as d, exception_policy as e; "
            "cases=[{'reason_codes':['ok']}, {'failed':1}, {'unaccounted':2}, "
            "{'reason_codes':['IMA_CALL_EXCEPTION']}, {'violations':[1]}, None]; "
            "print('MATCH', all(d._stage_hard_fail(c) == bool(e.hard_evidence(c)) "
            "for c in cases))"
        )
        proc = run("-c", script, cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("MATCH True", proc.stdout)


class TestPausePersistence(ExceptionPolicyBase):
    def test_pause_persists_until_explicit_human_confirmation(self):
        # 用 policy CLI 制造一次硬异常 pause
        result = self.root / "hard.json"
        write_json(result, {"reason_codes": ["WRITE_API_FAILED"]})
        made = run(str(POLICY), "handle", "--input", str(result),
                   "--pause-path", str(self.pause_path), "--run-dir", str(self.run_dir),
                   "--json", cwd=ROOT)
        self.assertNotEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertTrue(self.paused())
        token = json.loads(self.pause_path.read_text(encoding="utf-8"))["resume_token"]

        # 暂停期间：daily_run 不执行任何阶段（尤其不写）
        blocked = self.invoke_daily()
        self.assertNotEqual(blocked.returncode, 0)
        self.assertEqual(self.invoked(), [])
        self.assertTrue(self.report()["pause_state"]["paused"])

        # 错误 token 不得恢复
        wrong = run(str(POLICY), "resume", "--pause-path", str(self.pause_path),
                    "--actor", "human", "--confirmation", "wrong-token", cwd=ROOT)
        self.assertNotEqual(wrong.returncode, 0)
        self.assertTrue(self.paused())

        # 显式人工确认后才恢复，恢复后可正常写入
        right = run(str(POLICY), "resume", "--pause-path", str(self.pause_path),
                    "--actor", "human", "--confirmation", token, cwd=ROOT)
        self.assertEqual(right.returncode, 0, right.stdout + right.stderr)
        self.assertFalse(self.paused())
        self.reset()
        resumed = self.invoke_daily()
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(self.invoked(), STAGES)

    def test_missing_or_corrupt_pause_file_fail_closed(self):
        for mode in ("missing", "corrupt", "no_field"):
            with self.subTest(mode=mode):
                self.reset()
                if mode == "missing":
                    self.pause_path.unlink()
                elif mode == "corrupt":
                    self.pause_path.write_text("{not json", encoding="utf-8")
                else:
                    write_json(self.pause_path, {"actor": "nobody"})
                proc = self.invoke_daily()
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(self.invoked(), [])


class TestPolicyCliAndSelfTest(ExceptionPolicyBase):
    def test_handle_cli_json_notifier_and_files(self):
        result = self.root / "result.json"
        write_json(result, {"reason_codes": ["MOVE_FAILED"]})
        cmd = (f'"{sys.executable}" "{str(self.fakes / "notifier.py").replace(chr(92), "/")}" '
               f'"{str(self.notifier_log).replace(chr(92), "/")}"')
        proc = run(str(POLICY), "handle", "--input", str(result),
                   "--pause-path", str(self.pause_path), "--run-dir", str(self.run_dir),
                   "--notifier-cmd", cmd, "--json", cwd=ROOT)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["severity"], "hard")
        self.assertTrue(payload["blocked"])
        self.assertTrue(payload["paused"])
        self.assertEqual(payload["alert"]["notification_delivery"], "file/stdout (offline)")
        self.assertNotIn("resume_token", payload["alert"])
        self.assertEqual(len(self.notifier_alerts()), 1)
        self.assertTrue((self.run_dir / "alerts.jsonl").is_file())
        self.assertTrue((self.run_dir / "last_alert.json").is_file())

    def test_classify_cli_and_self_test(self):
        pending = self.root / "pending.json"
        write_json(pending, {"reason_codes": ["OG_URL_MISSING"], "pending": [{"u": 1}]})
        proc = run(str(POLICY), "classify", "--input", str(pending),
                   "--threshold", "10", "--json", cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip())["severity"], "pending")
        st = run(str(POLICY), "--self-test", cwd=ROOT)
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIn("SELFTEST PASS", st.stdout)

    def test_import_side_effect_free(self):
        proc = run("-c",
                   "import sys; sys.path.insert(0, r'" + str(ROOT) + "'); "
                   "import scripts.tools.exception_policy as e; "
                   "print('IMPORT_OK', e.classify('skey_expired'))",
                   cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("IMPORT_OK hard", proc.stdout)


if __name__ == "__main__":
    unittest.main()
