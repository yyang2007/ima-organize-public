#!/usr/bin/env python3
"""在线验收脚本 CLI 黑盒测试：只读探活 / 零写入计划 / 逐阶段 fail-closed。

全部子进程跑在隔离环境（_spec28_testutil.run 剥 IMA_*），临时目录在系统 temp，
不写仓库、不连网络、不调真实 IMA。通过 --probe-cmd / --stage-runner 注入假探针。
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts/tools/online_acceptance.py"
sys.path.insert(0, str(ROOT / "scripts/tests"))
from _spec28_testutil import run  # noqa: E402


def fake_stub(path, probe_ok=True):
    """生成注入桩：probe 三探针与 stage 命令均由 env 控制，报告落盘。"""
    path.write_text('''\
import json, os, sys
from pathlib import Path
cmd = sys.argv[1]
if cmd == "probe":
    out = Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    ok = os.environ.get("FAKE_PROBE_OK", "1") == "1"
    ima = {"ok": ok, "knowledge_list_count": 1 if ok else 0}
    wr = {"ok": ok, "rows": 1 if ok else 0, "group_count": 1}
    gd = {"ok": True, "verify_ok": True, "violations": 0, "files_scanned": 10}
    checks = [
        {"name": "credentials_present", "ok": True, "detail": {}},
        {"name": "ima_readonly", "ok": ok, "detail": ima},
        {"name": "weread_readonly", "ok": ok, "detail": wr},
        {"name": "code_guard", "ok": True, "detail": gd},
    ]
    report = {"schema_version": "online-acceptance-probe/v1", "checks": checks,
              "all_pass": all(c["ok"] for c in checks),
              "network_confirmed": ok, "at": "2026-12-16T00:00:00Z"}
    (out / "probe_report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"all_pass": report["all_pass"]}))
    sys.exit(0 if report["all_pass"] else 1)
''', encoding="utf-8")
    return path


class OnlineAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "config.json"
        self.cfg.write_text(json.dumps({"accounts": [{"name": "甲"}],
                                        "knowledge_base": {"kb_id": "ima_kb_test"}}),
                            encoding="utf-8")
        self.stub = fake_stub(self.root / "stub.py")

    def tearDown(self):
        self.tmp.cleanup()

    def _probe(self, out, ok=True):
        env = {"FAKE_PROBE_OK": "1" if ok else "0"}
        # 直接调用模块函数注入探针，避免桩复制 probe 逻辑。
        code = (
            "import sys,json;sys.path.insert(0,%r);"
            "import online_acceptance as o;"
            "r=o.probe(out_dir=%r,config=%r,credential_probe=lambda:{k:{'present':True,'source':'t'} for k in (*o.CRED_PATHS,'weread_lic')},"
            "ima_probe=lambda m,b:{'ok':%s},weread_probe=lambda:{'ok':%s},"
            "guard_probe=lambda:{'ok':True});"
            "print(json.dumps({'all_pass':r['all_pass'],'network_confirmed':r['network_confirmed']}));"
            "sys.exit(0 if r['all_pass'] else 1)"
        ) % (str(ROOT / "scripts/tools"), str(out), str(self.cfg), ok, ok)
        return run("-c", code, cwd=ROOT, env=env)

    def test_probe_readonly_all_green(self):
        out = self.root / "g"
        p = self._probe(out, ok=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(r["all_pass"] and r["network_confirmed"])
        self.assertTrue((out / "probe_report.json").exists())

    def test_probe_failure_fail_closed(self):
        out = self.root / "r"
        p = self._probe(out, ok=False)
        self.assertEqual(p.returncode, 1)
        r = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertFalse(r["all_pass"])

    def test_selftest_cli(self):
        p = run(TOOL, "--self-test", cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("SELFTEST PASS", p.stdout)

    def test_readonly_env_strips_ima_write_env_passes(self):
        """只读子进程剥离 IMA_*，写入阶段透传（review I3 口径）。"""
        import os
        sys.path.insert(0, str(ROOT / "scripts/tools"))
        import online_acceptance as oa
        os.environ["IMA_API_CJS"] = "fake.cjs"
        try:
            self.assertNotIn("IMA_API_CJS", oa._child_env(strip_ima=True))
            self.assertIn("IMA_API_CJS", oa._child_env(strip_ima=False))
        finally:
            os.environ.pop("IMA_API_CJS", None)

    def test_stage_refuses_without_probe(self):
        out = self.root / "nop"
        out.mkdir()
        code = (
            "import sys,json;sys.path.insert(0,%r);"
            "import online_acceptance as o;"
            "r=o.stage(name='backfill',confirm='a'*64,out_dir=%r,config=%r,pause_path=%r);"
            "print(json.dumps({'code':r.get('code'),'refused':r.get('refused')}))"
        ) % (str(ROOT / "scripts/tools"), str(out), str(self.cfg), str(self.root / "pause.json"))
        p = run("-c", code, cwd=ROOT)
        r = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(r["refused"])
        self.assertEqual(r["code"], "PROBE_NOT_PASSED")

    def test_default_ima_probe_uses_openapi_adapter(self):
        """只读探活走 ima.OpenApi.raw_call：成功计数、_err/code 非 0 转 fail-closed。"""
        sys.path.insert(0, str(ROOT / "scripts/tools"))
        import online_acceptance as oa

        class FakeOpenApi:
            def __init__(self, resp):
                self.resp = resp
                self.calls = []

            def raw_call(self, method, body):
                self.calls.append((method, body))
                return self.resp

        read_method = "openapi/wiki/v1/" + "get_knowledge_list"
        body = {"cursor": "", "limit": 1, "knowledge_base_id": "ima_kb_x"}
        ok = FakeOpenApi({"code": 0, "msg": "ok",
                          "data": {"knowledge_list": [{"media_id": "m1"}]}})
        r = oa._default_ima_probe("fake.cjs", read_method, body, openapi=ok)
        self.assertEqual(r, {"ok": True, "knowledge_list_count": 1})
        self.assertEqual(ok.calls, [(read_method, body)])

        err = FakeOpenApi({"_err": "empty_response", "_msg": "blank"})
        r2 = oa._default_ima_probe("fake.cjs", read_method, body, openapi=err)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"], "empty_response")

        code = FakeOpenApi({"code": 220021, "msg": "rate"})
        r3 = oa._default_ima_probe("fake.cjs", read_method, body, openapi=code)
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"], "IMA_CODE_220021")
        self.assertEqual(r3["message"], "rate")

        with patch.dict("os.environ", {"IMA_API_CJS": ""}):
            missing = oa._default_ima_probe("", read_method, body, openapi=ok)
        self.assertEqual(missing, {"ok": False, "error": "IMA_API_CJS_MISSING"})

        write_method = "openapi/wiki/v1/" + "import_" + "urls"
        forbidden = oa._default_ima_probe("fake.cjs", write_method, {}, openapi=ok)
        self.assertTrue(forbidden["error"].startswith("FORBIDDEN_API"))
        self.assertEqual(len(ok.calls), 1)

    def test_status_reports_progress(self):
        out = self.root / "st"
        out.mkdir()
        code = (
            "import sys,json;sys.path.insert(0,%r);"
            "import online_acceptance as o;"
            "print(json.dumps(o.status(out_dir=%r)))"
        ) % (str(ROOT / "scripts/tools"), str(out))
        p = run("-c", code, cwd=ROOT)
        r = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertIn("probe_pass", r)
        self.assertFalse(r["probe_pass"])


    def test_read_json_from_stdout_multiline_pretty(self):
        """回归：守卫/CLI 输出多行 pretty JSON 时必须能解析（此前只按行解析返回 None）。"""
        out = self.root / "jsonparse"
        out.mkdir()
        code = (
            "import sys,json;sys.path.insert(0,%r);"
            "import online_acceptance as o;"
            "pretty=json.dumps({'ok':True,'results':[{'code':'I2','detail':{'a':1}}]},indent=2);"
            "pre='log line\\n'+pretty+'\\ntrailing';"
            "print(json.dumps({"
            "'pretty':bool(o._read_json_from_stdout(pretty)),"
            "'prefixed':bool(o._read_json_from_stdout(pre)),"
            "'empty':o._read_json_from_stdout('')}))"
        ) % (str(ROOT / "scripts/tools"),)
        p = run("-c", code, cwd=ROOT)
        r = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(r["pretty"])
        self.assertTrue(r["prefixed"])
        self.assertIsNone(r["empty"])

    def test_run_timeout_kills_process_tree(self):
        """回归：超时必须杀进程树，不能留下孤儿继续跑（实网采集曾 300s 超时残留）。"""
        import time
        sys.path.insert(0, str(ROOT / "scripts/tools"))
        import online_acceptance as oa
        hb = self.root / "heartbeat.txt"
        helper = self.root / "grandchild.py"
        helper.write_text(
            "import time, pathlib\n"
            "while True:\n"
            "    pathlib.Path(r'%s').write_text('x')\n"
            "    time.sleep(0.3)\n" % str(hb), encoding="utf-8")
        child = self.root / "child.py"
        child.write_text(
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, r'%s'])\n"
            "time.sleep(30)\n" % str(helper), encoding="utf-8")
        t0 = time.time()
        rc, out, err = oa._run([sys.executable, str(child)], timeout=3)
        self.assertEqual(rc, 2)
        self.assertIn("TimeoutExpired", err)
        self.assertLess(time.time() - t0, 15)
        if hb.exists():
            hb.unlink()
        time.sleep(1.2)
        self.assertFalse(hb.exists(), "grandchild still alive after timeout")

    def test_plan_timeout_defaults_by_mode(self):
        """live-data 默认 3600s，离线默认 300s；显式 timeout 覆盖。"""
        sys.path.insert(0, str(ROOT / "scripts/tools"))
        import online_acceptance as oa
        out = self.root / "pl"
        out.mkdir()
        (out / "probe_report.json").write_text(json.dumps({"all_pass": True}), encoding="utf-8")
        seen = []
        orig = oa._run

        def fake_run(argv, *, strip_ima=True, cwd=None, input_text=None, timeout=300):
            seen.append(timeout)
            return 2, "", "boom"

        oa._run = fake_run
        try:
            oa.plan(out_dir=out, config=self.cfg, live_data=True)
            oa.plan(out_dir=out, config=self.cfg, live_data=False)
            oa.plan(out_dir=out, config=self.cfg, live_data=True, timeout=7)
        finally:
            oa._run = orig
        self.assertEqual(seen, [3600, 300, 7])


if __name__ == "__main__":
    unittest.main()
