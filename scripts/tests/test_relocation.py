#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""spec #34 / ticket #36 归位编排外部行为测试（离线，fake IMA，仅系统 temp）。

覆盖 issue #36 全部验收点：
- 专题/常规经统一写入网关执行（子进程断言 fake IMA 调用、无直连 API）；
- 前置条件：仅移合格条目；no_match/no_target/multi_match/not_parsed 逐条列出不搬；
- old→new mapping 保存且 verify 用 new_media_id；
- 台账先于 IMA/state（fake IMA 调用时 ledger 已有 intent 且 reorg 未改）；
- 确认闸门、计划摘要、--auto、重复执行幂等；
- 旧入口退役 + check_write_bypass violations=0 且无 move_knowledge TODO；
- verify_pipeline --offline FAIL=0 且 I2 新空壳=0（如实标注未实网确认）。

运行：python -m unittest scripts.tests.test_relocation -v
"""
import csv
import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_testutil import ROOT, run  # noqa: E402

TOOL = ROOT / "scripts/tools/relocation.py"
TOOLS = ROOT / "scripts/tools"
FIX = ROOT / "fixtures" / "public"
TARGET_MAP = FIX / "data/topics/spec28_topic_targets.json"
TOPIC_RULES = FIX / "data/gold/spec28_topic_rules_candidate.json"
MONITOR_CONFIG = FIX / "scripts/monitor/config.json"
GOOD_URL = "https://mp.weixin.qq.com/s?__biz=Biz==&mid=1&idx=1&sn=abc"
NOW = 1700000000.0

_TARGETS = json.loads(TARGET_MAP.read_text(encoding="utf-8"))["topics"]
ORCA_KB = _TARGETS["Orca"]["dst_kb"]
ORCA_FID = _TARGETS["Orca"]["dst_folder_id"]
POTATO_FID = _TARGETS["土豆姐"]["dst_folder_id"]
UNC_KB = str(json.loads(MONITOR_CONFIG.read_text(encoding="utf-8"))
             ["knowledge_base"]["kb_id"])
KB_A, KB_B = "kb-alpha", "kb-beta"
FID_A, FID_A2, FID_B = "folder_a1", "folder_a2", "folder_b1"

FAKE_TEMPLATE = '''import json, sys
from pathlib import Path
sys.path.insert(0, "__TOOLS__")
import write_gateway as wg

def build(kwargs):
    ledger_dir = Path(kwargs["ledger_dir"])
    reorg = Path(kwargs["reorg_path"])
    calls = Path("__TMP__/fake_calls.jsonl")
    watch = Path("__TMP__/ledger_watch.jsonl")

    def fake(method, body):
        with calls.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"method": method, "body": body}, ensure_ascii=False) + "\\n")
        lp = ledger_dir / "move_ledger.jsonl"
        statuses = []
        if lp.is_file():
            statuses = [json.loads(line).get("status")
                        for line in lp.read_text(encoding="utf-8").splitlines() if line.strip()]
        snap = json.loads(reorg.read_text(encoding="utf-8")) if reorg.is_file() else {}
        with watch.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"statuses": statuses, "moved_ids": snap.get("moved_ids", [])},
                               ensure_ascii=False) + "\\n")
        old = body["infos"][0]["media_id"]
        return {"code": 0, "data": {"move_results": {
            old: {"ret_code": 0, "err_msg": "", "new_media_id": "new-" + old}}}}

    return wg.WriteGateway(ima_call=fake, ledger_dir=ledger_dir, reorg_path=reorg,
                           actor=kwargs["actor"], budget=kwargs.get("budget"),
                           now_fn=lambda: __NOW__, sleep_fn=lambda s: None)
'''


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8")


def snap(mid, kb, fid, title, folder_name=""):
    return {"knowledge_base_id": kb, "knowledge_base_name": kb, "folder_id": fid,
            "folder_name": folder_name, "media_id": mid, "media_type": "1",
            "title": title, "url_info": None, "url_info_error": None,
            "duplicate_page_rows": 0}


class RelocationBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.reorg = self.base / "reorg.json"
        self.state = self.base / "state.json"
        self.rules = self.base / "rules.json"
        self.monitor = self.base / "monitor_state.json"
        self.snap_topic = self.base / "topic.jsonl"
        self.snap_regular = self.base / "regular.jsonl"
        self.ledger = self.base / "ledger"
        self.factory = self.base / "fake_gateway.py"
        self.out = self.base / "plan"
        self.verify_out = self.base / "verify"

        write_json(self.reorg, {"date": "2026-12-16", "daily_used": 0,
                                "folders": {"A||A1": FID_A, "A||A2": FID_A2, "B||B1": FID_B},
                                "kbs": {"A": KB_A, "B": KB_B}, "moved_ids": []})
        write_json(self.state, {"imported": {GOOD_URL: {"title": "正常", "date": "2020-01-01"}}})
        write_json(self.rules, {
            "version": 6, "min_age_seconds": 900, "unknown_time_policy": "skip",
            "bad_titles": [""], "default_target": "Z||Z1",
            "rules": [
                {"target": "A||A1", "keywords": ["alpha"]},
                {"target": "A||A2", "keywords": ["次级"]},
                {"target": "B||B1", "keywords": ["beta"]},
                {"target": "C||C1", "keywords": ["gamma"]},
            ]})
        recent = datetime.fromtimestamp(NOW, tz=timezone.utc).isoformat()
        write_json(self.monitor, {"imported": {
            "https://example.com/a": {"title": "Alpha 实战教程", "date": "2020-01-01"},
            "https://example.com/a2": {"title": "Alpha 次级差异", "date": "2020-01-01"},
            "https://example.com/b": {"title": "Beta 新文章", "date": recent},
            "https://example.com/d": {"title": "随手记一条", "date": "2020-01-01"},
            "https://example.com/e": {"title": "Gamma 无目标条目", "date": "2020-01-01"},
            "https://example.com/f": {"title": "alpha beta 双解", "date": "2020-01-01"},
        }})
        write_jsonl(self.snap_topic, [
            snap("t1", UNC_KB, UNC_KB, "Orca 实测：5 个免费工具同时改一个项目"),
            snap("t2", UNC_KB, UNC_KB, "虎鲸 Orca 的海洋生活"),
            snap("t3", UNC_KB, UNC_KB, "Orca 实测 土豆姐方法论"),
            snap("t4", ORCA_KB, POTATO_FID, "土豆姐 提示词工程"),
        ])
        write_jsonl(self.snap_regular, [
            snap("r1", UNC_KB, UNC_KB, "Alpha 实战教程"),
            snap("r2", UNC_KB, UNC_KB, "https://mp.weixin.qq.com/s/abc"),
            snap("r3", UNC_KB, UNC_KB, "Beta 新文章"),
            snap("r4", UNC_KB, UNC_KB, "随手记一条"),
            snap("r5", UNC_KB, UNC_KB, "Gamma 无目标条目"),
            snap("r6", UNC_KB, UNC_KB, "alpha beta 双解"),
            snap("r7", UNC_KB, UNC_KB, "Alpha 次级差异"),
            snap("r8", KB_A, FID_A, "Alpha 不在未分类库根"),
        ])
        self.factory.write_text(
            FAKE_TEMPLATE.replace("__TOOLS__", str(TOOLS).replace("\\", "/"))
                         .replace("__TMP__", str(self.base).replace("\\", "/"))
                         .replace("__NOW__", repr(NOW)), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _plan(self, kind, snapshot=None, out=None, extra=()):
        out = out or self.out
        proc = run(TOOL, "plan", "--kind", kind, "--snapshot", snapshot or self.snap_topic,
                   "--out-dir", out, "--rules", self.rules, "--topic-rules", TOPIC_RULES,
                   "--target-map", TARGET_MAP, "--folders", self.reorg,
                   "--monitor-state", self.monitor, "--uncat-kb", UNC_KB,
                   "--now", NOW, *extra)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        plan = json.loads((out / "relocation_plan.json").read_text(encoding="utf-8"))
        return proc, plan, out

    def _execute(self, plan_path, token=None, extra=(), auto=False):
        args = [TOOL, "execute", "--plan", plan_path, "--ledger-dir", self.ledger,
                "--reorg", self.reorg, "--gateway-factory", f"{self.factory}:build"]
        if auto:
            args.append("--auto")
        else:
            args += ["--confirm-token", token or ""]
        return run(*args, *extra)

    def _verify(self, plan_path, post, out=None):
        out = out or self.verify_out
        return run(TOOL, "verify", "--plan", plan_path,
                   "--mapping", self.ledger / "media_id_mapping.jsonl",
                   "--post-snapshot", post, "--state", self.state, "--reorg", self.reorg,
                   "--ledger-dir", self.ledger, "--out-dir", out)

    @staticmethod
    def _rows(path):
        with Path(path).open(encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))


class TestPlanBuckets(RelocationBase):
    def test_topic_preconditions_and_exception_manifest(self):
        proc, plan, out = self._plan("topic")
        rows = self._rows(out / "relocation_plan.csv")
        exc = self._rows(out / "relocation_exceptions.csv")
        self.assertIn("DRY_RUN", proc.stdout)
        self.assertIn("sha256=", proc.stdout)
        self.assertEqual(plan["write_backend"], "write_gateway")
        by_id = {r["old_media_id"]: r for r in rows}
        self.assertEqual(by_id["t1"]["action"], "move")
        self.assertEqual(by_id["t1"]["dst_fid"], ORCA_FID)
        self.assertEqual(by_id["t4"]["action"], "already_at_target")
        buckets = {(e["old_media_id"], e["bucket"]) for e in exc}
        self.assertIn(("t2", "no_match"), buckets)   # 排除词拦截
        self.assertIn(("t3", "multi_match"), buckets)  # 两个专题同时命中
        self.assertTrue(all(e["old_media_id"] not in by_id for e in exc))
        self.assertFalse((out / "relocation_execute_report.json").exists())
        self.assertFalse(self.ledger.exists())

    def test_regular_buckets_only_eligible_and_root_only(self):
        _proc, plan, out = self._plan("regular", self.snap_regular)
        rows = self._rows(out / "relocation_plan.csv")
        exc = self._rows(out / "relocation_exceptions.csv")
        by_id = {r["old_media_id"]: r for r in rows}
        self.assertEqual(set(by_id), {"r1", "r7"})  # r7 仅二级夹差异，仍可搬
        self.assertEqual(by_id["r1"]["dst_fid"], FID_A)
        self.assertIn("SECONDARY_MULTI_RECORD_ONLY", by_id["r7"]["reason_detail"])
        buckets = {e["old_media_id"]: e["bucket"] for e in exc}
        self.assertEqual(buckets["r2"], "not_parsed")
        self.assertIn("WAITING", exc[[e["old_media_id"] for e in exc].index("r2")]["reason_code"])
        self.assertEqual(buckets["r3"], "not_parsed")
        self.assertEqual(buckets["r4"], "no_match")
        self.assertEqual(buckets["r5"], "no_target")
        self.assertEqual(buckets["r6"], "multi_match")
        self.assertEqual(plan["buckets"]["not_parsed"], 2)
        self.assertNotIn("r8", by_id)  # 非未分类库根完全不进入计划

    def test_plan_does_not_write_stats_or_mutate_inputs(self):
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in (self.reorg, self.state, self.monitor)}
        self._plan("regular", self.snap_regular)
        after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in before}
        self.assertEqual(before, after)
        self.assertFalse(self.ledger.exists())


class TestExecuteAndVerify(RelocationBase):
    def test_topic_end_to_end_through_gateway(self):
        _proc, plan, out = self._plan("topic")
        ex = self._execute(out / "relocation_plan.json", plan["sha256"])
        self.assertEqual(ex.returncode, 0, ex.stdout + ex.stderr)
        calls = [json.loads(x) for x in (self.base / "fake_calls.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual([c["method"] for c in calls], ["openapi/wiki/v1/move_knowledge"])
        watch = [json.loads(x) for x in (self.base / "ledger_watch.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual(watch[0]["statuses"], ["intent"])
        self.assertEqual(watch[0]["moved_ids"], [])
        mapping = [json.loads(x) for x in (self.ledger / "media_id_mapping.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual({(m["old_media_id"], m["new_media_id"]) for m in mapping},
                         {("t1", "new-t1")})
        ledger = [json.loads(x) for x in (self.ledger / "move_ledger.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual([r["status"] for r in ledger], ["intent", "ok"])
        self.assertEqual(ledger[0]["op_id"], ledger[1]["op_id"])
        self.assertIn("new-t1", json.loads(self.reorg.read_text(encoding="utf-8"))["moved_ids"])
        report = json.loads((out / "relocation_execute_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["write_backend"], "write_gateway")
        self.assertFalse(report["direct_api_writes"])
        self.assertFalse(report["real_ima_writes"])  # fake IMA，不冒充线上

        post = self.base / "post_topic.jsonl"
        write_jsonl(post, [
            snap("new-t1", ORCA_KB, ORCA_FID, "Orca 实测"),
            snap("t4", ORCA_KB, POTATO_FID, "土豆姐 提示词工程"),
        ])
        vp = self._verify(out / "relocation_plan.json", post)
        self.assertEqual(vp.returncode, 0, vp.stdout + vp.stderr)
        vrep = json.loads((self.verify_out / "relocation_verify_report.json").read_text(
            encoding="utf-8"))
        self.assertTrue(vrep["media_id_mapping_used"])
        self.assertEqual(vrep["in_target"], 2)
        self.assertEqual(vrep["fail"], 0)
        self.assertEqual(vrep["i2_new_shell"], 0)
        self.assertEqual(vrep["verify_pipeline"]["fail"], 0)
        self.assertTrue(vrep["verify_pipeline"]["i2_pass"])
        self.assertFalse(vrep["live_verified"])
        self.assertIn("未调用实时 IMA", vrep["caveat"])

    def test_verify_uses_new_id_not_old_id(self):
        _proc, plan, out = self._plan("topic")
        self.assertEqual(self._execute(out / "relocation_plan.json", plan["sha256"]).returncode, 0)
        post = self.base / "post_old_id.jsonl"
        # 目标夹只有旧 id：若核验仍按旧 id 比对就会假绿，必须判红。
        write_jsonl(post, [snap("t1", ORCA_KB, ORCA_FID, "Orca 实测")])
        vp = self._verify(out / "relocation_plan.json", post, self.base / "verify_old")
        self.assertEqual(vp.returncode, 1, vp.stdout + vp.stderr)
        vrep = json.loads((self.base / "verify_old" / "relocation_verify_report.json").read_text(
            encoding="utf-8"))
        self.assertGreater(vrep["fail"], 0)
        self.assertTrue(any(d["reason"] == "EXPECTED_NOT_IN_TARGET" for d in vrep["details"]))

    def test_regular_execution_only_moves_eligible(self):
        _proc, plan, out = self._plan("regular", self.snap_regular)
        ex = self._execute(out / "relocation_plan.json", plan["sha256"])
        self.assertEqual(ex.returncode, 0, ex.stdout + ex.stderr)
        calls = [json.loads(x) for x in (self.base / "fake_calls.jsonl").read_text(
            encoding="utf-8").splitlines()]
        moved_ids = {c["body"]["infos"][0]["media_id"] for c in calls}
        self.assertEqual(moved_ids, {"r1", "r7"})
        mapping = [json.loads(x) for x in (self.ledger / "media_id_mapping.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual({m["old_media_id"] for m in mapping}, {"r1", "r7"})
        for mid in ("r2", "r3", "r4", "r5", "r6", "r8"):
            self.assertNotIn(mid, moved_ids)
            self.assertFalse(any(m["old_media_id"] == mid for m in mapping))

    def test_confirm_gate_rejects_mismatch_without_writes(self):
        _proc, plan, out = self._plan("topic")
        bad = self._execute(out / "relocation_plan.json", "0" * 64)
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)
        self.assertIn("CONFIRM_TOKEN_MISMATCH", bad.stderr)
        self.assertFalse((out / "relocation_execute_report.json").exists())
        self.assertFalse(self.ledger.exists())
        self.assertFalse((self.base / "fake_calls.jsonl").exists())

    def test_auto_flag_bypasses_token_but_writes_summary(self):
        _proc, plan, out = self._plan("topic")
        ex = self._execute(out / "relocation_plan.json", auto=True)
        self.assertEqual(ex.returncode, 0, ex.stdout + ex.stderr)
        report = json.loads((out / "relocation_execute_report.json").read_text(encoding="utf-8"))
        self.assertTrue(report["auto"])
        self.assertEqual(report["plan_sha256"], plan["sha256"])
        self.assertEqual(report["moved_count"], 1)
        self.assertIn("plan=", ex.stdout)

    def test_repeated_execute_is_idempotent(self):
        _proc, plan, out = self._plan("topic")
        self.assertEqual(self._execute(out / "relocation_plan.json", plan["sha256"]).returncode, 0)
        second = self._execute(out / "relocation_plan.json", plan["sha256"])
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        calls = [json.loads(x) for x in (self.base / "fake_calls.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        report = json.loads((out / "relocation_execute_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["skipped_idempotent"], ["t1"])
        self.assertEqual(report["moved_count"], 0)

    def test_unresolved_new_id_is_retried_not_idempotent(self):
        """review I4：ok 但无 mapping 的 move 不得在重跑时被当作幂等跳过。"""
        factory = self.base / "unresolved_gateway.py"
        factory.write_text('''import json, sys
from pathlib import Path
sys.path.insert(0, "__TOOLS__")
import write_gateway as wg

def build(kwargs):
    ledger_dir = Path(kwargs["ledger_dir"])
    reorg = Path(kwargs["reorg_path"])
    counter = Path("__TMP__/unresolved_counter.txt")
    n = int(counter.read_text(encoding="utf-8") or "0") if counter.is_file() else 0
    counter.write_text(str(n + 1), encoding="utf-8")

    def fake(method, body):
        old = body["infos"][0]["media_id"]
        new = "" if n == 0 else "new-" + old
        return {"code": 0, "data": {"move_results": {
            old: {"ret_code": 0, "err_msg": "", "new_media_id": new}}}}

    return wg.WriteGateway(ima_call=fake, ledger_dir=ledger_dir, reorg_path=reorg,
                           actor=kwargs["actor"], budget=kwargs.get("budget"),
                           now_fn=lambda: __NOW__, sleep_fn=lambda s: None)
'''.replace("__TOOLS__", str(TOOLS).replace("\\", "/"))
           .replace("__TMP__", str(self.base).replace("\\", "/"))
           .replace("__NOW__", repr(NOW)), encoding="utf-8")

        _proc, plan, out = self._plan("topic")
        first = run(TOOL, "execute", "--plan", out / "relocation_plan.json",
                    "--ledger-dir", self.ledger, "--reorg", self.reorg,
                    "--gateway-factory", f"{factory}:build", "--auto")
        self.assertNotEqual(first.returncode, 0, first.stdout + first.stderr)
        first_report = json.loads((out / "relocation_execute_report.json").read_text(
            encoding="utf-8"))
        self.assertEqual(first_report["moved_count"], 0)
        self.assertEqual(first_report["failed"][0]["reason_code"],
                         "MOVED_NEW_MEDIA_ID_UNRESOLVED")
        self.assertFalse((self.ledger / "media_id_mapping.jsonl").exists())

        second = run(TOOL, "execute", "--plan", out / "relocation_plan.json",
                     "--ledger-dir", self.ledger, "--reorg", self.reorg,
                     "--gateway-factory", f"{factory}:build", "--auto")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        mapping = [json.loads(x) for x in (self.ledger / "media_id_mapping.jsonl").read_text(
            encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual([r["old_media_id"] for r in mapping], ["t1"])
        self.assertEqual([r["new_media_id"] for r in mapping], ["new-t1"])


class TestFailClosedAndRetirement(RelocationBase):
    def test_topic_target_drift_is_rejected(self):
        drifted = self.base / "targets_drift.json"
        cfg = json.loads(TARGET_MAP.read_text(encoding="utf-8"))
        cfg["topics"]["Orca"]["keywords"].append("不存在的漂移词")
        write_json(drifted, cfg)
        proc = run(TOOL, "plan", "--kind", "topic", "--snapshot", self.snap_topic,
                   "--out-dir", self.base / "drift_out", "--topic-rules", TOPIC_RULES,
                   "--target-map", drifted)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("TOPIC_RULE_DRIFT", proc.stderr)

    def test_state_write_without_ledger_terminal_rejected(self):
        sys.path.insert(0, str(TOOLS))
        import write_gateway as wg
        import relocation
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            reorg = td / "reorg.json"
            write_json(reorg, {"moved_ids": []})
            gw = wg.WriteGateway(ledger_dir=td / "ledger", reorg_path=reorg,
                                 now_fn=lambda: NOW, sleep_fn=lambda s: None)
            wg.append_jsonl(Path(gw.ledger_dir) / wg.MOVE_LEDGER,
                            {"at": 1, "op_id": "op-x", "status": "intent"})
            with self.assertRaises(wg.LedgerBypassError):
                relocation.update_reorg_state(gw, reorg, "new-x", "op-x")
            self.assertEqual(json.loads(reorg.read_text(encoding="utf-8"))["moved_ids"], [])

    def test_selftest_and_bypass_guard_and_retired_entries(self):
        st = run(TOOL, "--self-test")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIn("SELFTEST PASS", st.stdout)
        bp = run(TOOLS / "check_write_bypass.py")
        self.assertEqual(bp.returncode, 0, bp.stdout + bp.stderr)
        self.assertIn("violations=0", bp.stdout)
        config = json.loads((ROOT / "config/write_bypass_allowlist.json").read_text(
            encoding="utf-8"))
        for entry in config["allow"]:
            if "move_knowledge" in entry["patterns"]:
                self.assertEqual(entry.get("todo", ""), "", entry)
        for script, args in (("topic_move.py", []), ("classify_settle.py", []),
                             ("reorganize/reorganize.py", ["--mode", "sort"])):
            path = TOOLS / script if "/" not in script else ROOT / "scripts" / script
            proc = run(path, *args)
            self.assertEqual(proc.returncode, 2, f"{script}: {proc.stdout + proc.stderr}")
            self.assertIn("DEPRECATED", proc.stdout + proc.stderr)


class ResolverTest(unittest.TestCase):
    """方案 A：解析缺失新 id 时的只读 resolver（标题唯一命中 + 旧 id 220030 失效）。"""

    OLD = "old-media-id"
    NEW = "new-media-id"
    TITLE = "示例文章"
    ITEM = {"old_media_id": OLD, "title": TITLE, "src_kb": "kb-src",
            "src_folder": "kb-src", "dst_kb": "kb-dst",
            "dst_folder_id": "folder-dst", "url": ""}

    def _gateway(self, tmp, list_payload, media_info_resp, budget=10):
        import write_gateway as wg
        calls = []

        def fake(method, body):
            calls.append(method)
            if method.endswith("move_knowledge"):
                old = body["infos"][0]["media_id"]
                return {"code": 0, "data": {"move_results": {
                    old: {"ret_code": 0, "err_msg": ""}}}}
            if method.endswith("get_knowledge_list"):
                return {"code": 0, "data": list_payload}
            if method.endswith("get_media_info"):
                return media_info_resp
            return {"code": 0, "data": {}}

        reorg = Path(tmp) / "reorg.json"
        reorg.write_text(json.dumps({"moved_ids": []}), encoding="utf-8")
        gw = wg.WriteGateway(ima_call=fake, ledger_dir=Path(tmp) / "ledger",
                             reorg_path=reorg, actor="relocation", budget=budget,
                             now_fn=lambda: NOW, sleep_fn=lambda s: None)
        return gw, calls, reorg

    def _resolver(self, gw):
        import relocation
        return relocation.build_media_resolver(gw)

    def test_resolver_success_writes_mapping_ok_and_moved_ids(self):
        import relocation
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"knowledge_list": [
                {"media_id": "other", "title": "别的文章", "media_type": "6"},
                {"media_id": self.NEW, "title": self.TITLE, "media_type": "6"}],
                "is_end": True, "next_cursor": ""}
            gw, calls, reorg = self._gateway(
                tmp, payload, {"code": 220030, "msg": "该文件获取失败"})
            gw.media_resolver = self._resolver(gw)
            res = gw.move_item(dict(self.ITEM))
            self.assertEqual(res["status"], "ok", res)
            self.assertEqual(res["new_media_id"], self.NEW)
            self.assertEqual(gw.used, 3, "move + list + get_media_info 都要计入网关统计")
            self.assertEqual(len(calls), 3)
            rows = [json.loads(x) for x in (Path(tmp) / "ledger" / "move_ledger.jsonl")
                    .read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual([r["status"] for r in rows], ["intent", "ok"])
            mapping = [json.loads(x) for x in (Path(tmp) / "ledger" / "media_id_mapping.jsonl")
                       .read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual([(r["old_media_id"], r["new_media_id"]) for r in mapping],
                             [(self.OLD, self.NEW)])
            relocation.update_reorg_state(gw, reorg, self.NEW, res["ledger_op_id"])
            state = json.loads(reorg.read_text(encoding="utf-8"))
            self.assertEqual(state["moved_ids"], [self.NEW])

    def test_resolver_ambiguous_title_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"knowledge_list": [
                {"media_id": "new-a", "title": self.TITLE, "media_type": "6"},
                {"media_id": "new-b", "title": self.TITLE, "media_type": "6"}],
                "is_end": True, "next_cursor": ""}
            gw, calls, reorg = self._gateway(
                tmp, payload, {"code": 220030, "msg": "该文件获取失败"})
            gw.media_resolver = self._resolver(gw)
            res = gw.move_item(dict(self.ITEM))
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "MOVED_NEW_MEDIA_ID_UNRESOLVED")
            self.assertEqual(len(calls), 2, "歧义在列表阶段即终止，不再查旧 id")
            self.assertFalse((Path(tmp) / "ledger" / "media_id_mapping.jsonl").exists())
            self.assertEqual(json.loads(reorg.read_text(encoding="utf-8"))["moved_ids"], [])

    def test_resolver_old_id_still_valid_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"knowledge_list": [
                {"media_id": self.NEW, "title": self.TITLE, "media_type": "6"}],
                "is_end": True, "next_cursor": ""}
            gw, calls, _reorg = self._gateway(tmp, payload, {"code": 0, "data": {}})
            gw.media_resolver = self._resolver(gw)
            res = gw.move_item(dict(self.ITEM))
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["reason_code"], "MOVED_NEW_MEDIA_ID_UNRESOLVED")
            self.assertEqual(len(calls), 3)
            self.assertFalse((Path(tmp) / "ledger" / "media_id_mapping.jsonl").exists())


class MaxMovesExecuteTest(unittest.TestCase):
    """--max-moves：成功条数达到即停；本轮任一条失败也立即终止。"""

    @staticmethod
    def _ensure_path():
        if str(TOOLS) not in sys.path:
            sys.path.insert(0, str(TOOLS))

    def _plan(self, base, count=2):
        import csv as _csv
        import hashlib
        from types import SimpleNamespace
        plan_dir = base / "plan"
        plan_dir.mkdir()
        fields = ["kind", "topic", "old_media_id", "title", "src_kb", "src_fid",
                  "src_folder", "dst_kb", "dst_fid", "dst_folder", "rule_target",
                  "hit_keyword", "action", "reason_code", "reason_detail"]
        csv_path = plan_dir / "relocation_plan.csv"
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            w = _csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for i in range(1, count + 1):
                w.writerow({"kind": "regular", "topic": "", "old_media_id": f"t{i}",
                            "title": f"标题{i}", "src_kb": "kb-src", "src_fid": "kb-src",
                            "src_folder": "", "dst_kb": "kb-dst", "dst_fid": "f1",
                            "dst_folder": "A||A1", "rule_target": "A||A1",
                            "hit_keyword": "kw", "action": "move",
                            "reason_code": "SINGLE_RULE_MATCH", "reason_detail": ""})
        sha = hashlib.sha256(csv_path.read_bytes()).hexdigest()
        plan_path = plan_dir / "relocation_plan.json"
        plan_path.write_text(json.dumps({"sha256": sha, "kind": "regular"}),
                             encoding="utf-8")
        return plan_dir, plan_path, sha, SimpleNamespace

    def _gateway(self, base, calls, fail=False):
        self._ensure_path()
        import write_gateway as wg

        def fake(method, body):
            calls.append(method)
            old = body["infos"][0]["media_id"]
            if fail:
                return {"code": 0, "data": {"move_results": {
                    old: {"ret_code": 220002, "err_msg": "rejected"}}}}
            return {"code": 0, "data": {"move_results": {
                old: {"ret_code": 0, "err_msg": "", "new_media_id": "new-" + old}}}}

        reorg = base / "reorg.json"
        reorg.write_text(json.dumps({"moved_ids": []}), encoding="utf-8")
        gw = wg.WriteGateway(ima_call=fake, ledger_dir=base / "ledger",
                             reorg_path=reorg, actor="relocation", budget=10,
                             now_fn=lambda: NOW, sleep_fn=lambda s: None)
        return gw, reorg

    def test_first_success_stops_second_row_with_zero_calls(self):
        self._ensure_path()
        import relocation
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            plan_dir, plan_path, sha, NS = self._plan(base, 2)
            calls = []
            gw, reorg = self._gateway(base, calls)
            args = NS(plan=str(plan_path), confirm_token=sha, auto=False, reorg=str(reorg),
                      ledger_dir=str(base / "ledger"), gateway_factory=None, budget=10,
                      online_claim=False, actor="relocation", max_moves=1)
            rc = relocation.execute_plan(args, gateway=gw, confirm_token=sha, auto=False)
            report = json.loads((plan_dir / "relocation_execute_report.json")
                                .read_text(encoding="utf-8"))
            self.assertEqual(rc, 0)
            self.assertEqual(report["moved_count"], 1)
            self.assertEqual(report["max_moves"], 1)
            self.assertEqual(len(calls), 1, "第二条计划行必须零调用")
            state = json.loads(reorg.read_text(encoding="utf-8"))
            self.assertEqual(state["moved_ids"], ["new-t1"])

    def test_any_failure_stops_following_rows(self):
        self._ensure_path()
        import relocation
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            plan_dir, plan_path, sha, NS = self._plan(base, 2)
            calls = []
            gw, reorg = self._gateway(base, calls, fail=True)
            args = NS(plan=str(plan_path), confirm_token=sha, auto=False, reorg=str(reorg),
                      ledger_dir=str(base / "ledger"), gateway_factory=None, budget=10,
                      online_claim=False, actor="relocation", max_moves=1)
            rc = relocation.execute_plan(args, gateway=gw, confirm_token=sha, auto=False)
            report = json.loads((plan_dir / "relocation_execute_report.json")
                                .read_text(encoding="utf-8"))
            self.assertEqual(rc, 1)
            self.assertEqual(report["moved_count"], 0)
            self.assertEqual(len(report["failed"]), 1)
            self.assertEqual(len(calls), 1, "第一条失败后不得继续第二条")
            state = json.loads(reorg.read_text(encoding="utf-8"))
            self.assertEqual(state["moved_ids"], [])

    def test_max_moves_zero_rejected(self):
        self._ensure_path()
        import relocation
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            plan_dir, plan_path, sha, NS = self._plan(base, 1)
            calls = []
            gw, reorg = self._gateway(base, calls)
            args = NS(plan=str(plan_path), confirm_token=sha, auto=False, reorg=str(reorg),
                      ledger_dir=str(base / "ledger"), gateway_factory=None, budget=10,
                      online_claim=False, actor="relocation", max_moves=0)
            rc = relocation.execute_plan(args, gateway=gw, confirm_token=sha, auto=False)
            self.assertEqual(rc, 2)
            self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
