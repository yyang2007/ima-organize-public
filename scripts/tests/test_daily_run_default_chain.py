#!/usr/bin/env python3
"""review B1/B2/S1：daily_run 默认阶段链（不注入 --stage-cmd）离线端到端。

所有输入为系统临时目录中的离线夹具；IMA 由假 .cjs 应答，归位计划为空；
不联网、不写仓库业务状态。另覆盖 I3：路径含空格与 IMA_* 透传/隔离。
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_testutil import ROOT as TEST_ROOT, run  # noqa: E402

DAILY = ROOT / "scripts" / "tools" / "daily_run.py"
URL = "https://mp.weixin.qq.com/s?__biz=MzE2ODUy&mid=2247480201&idx=1&sn=e2e111"
MP_ID = "MP_WXS_E2E_1"
RID = "rid-e2e-1"
KB_ID = "kb-e2e"

FAKE_CJS = r"""
const args = process.argv.slice(2);
const method = args[0];
const body = JSON.parse(args[1] || '{}');
if (method.endsWith('import_urls')) {
  const results = {};
  for (const u of (body.urls || [])) results[u] = {ret_code: 0, media_id: 'media-e2e'};
  process.stdout.write(JSON.stringify({code: 0, data: {results}}));
} else {
  process.stdout.write(JSON.stringify({code: 0, data: {}}));
}
"""


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8", newline="\n")


class DefaultChainOfflineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.config = self.base / "accounts.json"
        write_json(self.config, {"accounts": [{"name": "账号甲", "mp_wxs_id": MP_ID}],
                                 "knowledge_base": {"kb_id": KB_ID}})
        self.fixture = self.base / "weread_fixture.json"
        write_json(self.fixture, {"sessions": 1, "pages": {MP_ID: [
            {"rows": [{"aid": RID, "title": "E2E 文章", "url": ""}], "group_count": 1},
            {"rows": [], "group_count": 0}]}})
        self.og = self.base / "og.jsonl"
        write_jsonl(self.og, [{"review_id": RID, "og_url": URL, "status": "resolved"}])
        self.snapshot = self.base / "ima_snapshot.jsonl"
        write_jsonl(self.snapshot, [{
            "knowledge_base_id": KB_ID, "knowledge_base_name": "甲",
            "folder_id": KB_ID, "folder_name": "", "media_id": "media-e2e-existing",
            "media_type": 6, "title": "既有条目", "url_info": None,
            "url_info_error": None, "duplicate_page_rows": 0}])
        self.inv_keys = self.base / "ima_inventory_keys.jsonl"
        write_jsonl(self.inv_keys, [{
            "media_id": "media-e2e-existing", "title": "既有条目",
            "quad": {"__biz": "MzE2ODUy", "mid": "2247480900", "idx": "1", "sn": "x900"}}])
        self.state = self.base / "state.json"
        write_json(self.state, {"imported": {}, "marker": "keep"})
        self.reorg = self.base / "reorg.json"
        write_json(self.reorg, {"folders": {}, "kbs": {"甲": KB_ID}, "moved_ids": []})
        self.cjs = self.base / "fake_ima.cjs"
        self.cjs.write_text(FAKE_CJS, encoding="utf-8")
        self.pause = self.base / "pause.json"
        write_json(self.pause, {"paused": False})
        self.run_dir = self.base / "run"

    def invoke(self, extra=(), run_dir=None):
        args = [DAILY, "run", "--mode", "auto", "--config", self.config,
                "--run-dir", run_dir or self.run_dir, "--now", "2026-12-16T00:00:00",
                "--offline", "--pause-path", self.pause,
                "--weread-fixture", self.fixture, "--ima-snapshot", self.snapshot,
                "--og-resolutions", self.og, "--api-cjs", self.cjs,
                "--kb-id", KB_ID, "--state", self.state, "--reorg", self.reorg,
                "--inventory-keys", self.inv_keys,
                *map(str, extra)]
        return run(*args, cwd=ROOT)

    def test_default_commands_run_plan_diff_execute_and_guards(self):
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads((self.run_dir / "run_report.json").read_text(encoding="utf-8"))
        self.assertEqual([s["name"] for s in report["stages"]],
                         [s["name"] for s in json.loads(
                             (self.run_dir / "plan_summary.json").read_text(encoding="utf-8"))["stages"]])
        self.assertTrue(all(s["status"] == "OK" for s in report["stages"]), report["stages"])
        self.assertTrue(report["guard"]["ok"])
        self.assertFalse(report["network_confirmed"])
        # B2：默认链实际产出 mirror + 四个 diff 文件，backfill 不再 DIFF_FILE_MISSING。
        self.assertTrue((self.run_dir / "stage0" / "weread_baseline.jsonl").is_file())
        self.assertTrue((self.run_dir / "stage0" / "identity_mirror.jsonl").is_file())
        candidates = self.run_dir / "diff" / "weread_minus_ima_candidates.csv.jsonl"
        self.assertTrue(candidates.is_file())
        self.assertEqual([json.loads(x)["review_id"] for x in candidates.read_text(
            encoding="utf-8").splitlines() if x.strip()], [RID])
        self.assertTrue((self.run_dir / "diff" / "diff_report.json").is_file())
        # B1：真实产物名 relocation_plan.json + relocation_plan.csv，execute 未收到 --kind。
        for kind_dir in ("stage36_topic", "stage36_regular"):
            out = self.run_dir / kind_dir
            self.assertTrue((out / "relocation_plan.json").is_file(), kind_dir)
            self.assertTrue((out / "relocation_plan.csv").is_file(), kind_dir)
            executed = json.loads((out / "relocation_execute_report.json").read_text(
                encoding="utf-8"))
            self.assertEqual(executed["planned_moves"], 0, kind_dir)
            self.assertEqual(executed["failed"], [], kind_dir)
        # 写入经网关落到 state，且 ledger 为 intent -> ok。
        imported = json.loads(self.state.read_text(encoding="utf-8"))["imported"]
        self.assertIn(URL, imported)
        rows = [json.loads(x) for x in (self.run_dir / "ledger" / "url_ledger.jsonl").read_text(
            encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual([r["status"] for r in rows], ["intent", "ok"])
        # 默认有意清理排除清单自动注入 stage35_backfill。
        plan = json.loads((self.run_dir / "plan_summary.json").read_text(encoding="utf-8"))
        self.assertTrue(plan["exclude_list"].endswith("intentional_exclusions.csv"))
        backfill_cmd = next(s["command"] for s in plan["stages"]
                            if s["name"] == "stage35_backfill")
        self.assertIn("{exclude_list_arg}", backfill_cmd)
        backfill = json.loads((self.run_dir / "stage35" / "backfill_report.json").read_text(
            encoding="utf-8"))
        self.assertTrue(backfill["exclusions"]["path"].endswith("intentional_exclusions.csv"))
        self.assertGreater(backfill["exclusions"]["listed"], 0)
        self.assertEqual(backfill["counts"]["excluded_intentional"], 0)
        self.assertTrue(backfill["invariants"]["excluded_never_reached_gateway"])

    def test_exclude_list_skips_intentionally_cleaned_article(self):
        ex = self.base / "exclusions.csv"
        ex.write_text("biz,mid,idx,sn,title\nMzE2ODUy,2247480201,1,e2e111,E2E 文章\n",
                      encoding="utf-8")
        proc = self.invoke(("--exclude-list", ex))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        backfill = json.loads((self.run_dir / "stage35" / "backfill_report.json").read_text(
            encoding="utf-8"))
        self.assertEqual(backfill["counts"]["written_ok"], 0)
        self.assertEqual(backfill["counts"]["excluded_intentional"], 1)
        self.assertEqual(backfill["exclusions"]["excluded_items"][0]["review_id"], RID)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8"))["imported"], {})
        self.assertFalse((self.run_dir / "ledger" / "url_ledger.jsonl").exists())

    def test_manual_confirmed_default_chain_passes_relocation_plan_sha(self):
        base = [DAILY, "run", "--mode", "manual", "--config", self.config,
                "--run-dir", self.run_dir, "--now", "2026-12-16T00:00:00", "--offline",
                "--pause-path", self.pause, "--weread-fixture", self.fixture,
                "--ima-snapshot", self.snapshot, "--og-resolutions", self.og,
                "--api-cjs", self.cjs, "--kb-id", KB_ID, "--state", self.state,
                "--reorg", self.reorg, "--inventory-keys", self.inv_keys]
        preview = run(*base, cwd=ROOT)
        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
        sha = json.loads((self.run_dir / "plan_summary.json").read_text(
            encoding="utf-8"))["plan_sha256"]
        confirmed = run(*base, "--confirm-token", sha, cwd=ROOT)
        self.assertEqual(confirmed.returncode, 0, confirmed.stdout + confirmed.stderr)
        for kind_dir in ("stage36_topic", "stage36_regular"):
            executed = json.loads((self.run_dir / kind_dir /
                                   "relocation_execute_report.json").read_text(encoding="utf-8"))
            self.assertFalse(executed["auto"])
            self.assertEqual(executed["failed"], [])

    def test_path_with_spaces_and_ima_credentials_scoped_to_write_stages(self):
        spaced = self.base / "run with spaces"
        marker = self.base / "env marker.jsonl"
        args = [DAILY, "run", "--mode", "auto", "--config", self.config,
                "--run-dir", spaced, "--now", "2026-12-16T00:00:00", "--offline",
                "--pause-path", self.pause,
                "--stages", "stage0_collect,stage35_backfill,guard_verify,guard_bypass",
                "--stage-cmd", "stage0_collect=" + self._env_probe("stage0_collect", marker),
                "--stage-cmd", "stage35_backfill=" + self._env_probe("stage35_backfill", marker),
                "--stage-cmd", "guard_verify=" + self._env_probe("guard_verify", marker)]
        env = os.environ.copy()
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env["IMA_CLIENT_ID"] = "fake-client-id"
        env["IMA_API_KEY"] = "fake-api-key"
        proc = subprocess.run([sys.executable, *map(str, args)], cwd=str(ROOT), env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        seen = {json.loads(x)["stage"]: json.loads(x)["client"] for x in
                marker.read_text(encoding="utf-8").splitlines() if x.strip()}
        self.assertEqual(seen["stage35_backfill"], "fake-client-id")
        self.assertIsNone(seen["stage0_collect"])
        self.assertIsNone(seen["guard_verify"])

    @staticmethod
    def _env_probe(stage, marker):
        script = Path(marker).parent / f"probe_{stage}.py"
        body = textwrap.dedent(f'''\
            import json, os, sys
            from pathlib import Path
            Path(r"{marker}").parent.mkdir(parents=True, exist_ok=True)
            with Path(r"{marker}").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({{"stage": "{stage}", "client": os.environ.get("IMA_CLIENT_ID")}}) + "\\n")
            print(json.dumps({{"date": "2026-12-16", "ok": True}}))
        ''')
        script.write_text(body, encoding="utf-8")
        return f'"{sys.executable}" "{str(script).replace(chr(92), "/")}"'


if __name__ == "__main__":
    unittest.main()
