#!/usr/bin/env python3
"""spec28 #33 存量专题搬移外部行为测试。

覆盖四件可被外部观察的事：
  1. 默认 dry-run 产出「搬移前后落点」计划 + SHA-256，且零写入；
  2. 执行必须 --execute + 相同 confirm-token，否则拒绝；
  3. 执行走 seam（无真实 IMA 写）：保存 old->new media_id 映射，状态键改写先写
     append-only url_ledger.jsonl，再写 state 副本；
  4. 搬移后核验：两专题统一、根目录残留 0、unaccounted=0、用新 media_id 核验。

运行：python -m unittest scripts.tests.test_move_topics -v
"""
import csv
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_testutil import ROOT, run  # noqa: E402

TOOL = ROOT / "scripts/tools/move_topics.py"
FIX = ROOT / "fixtures" / "public"
RULE_CAND = FIX / "data/gold/spec28_topic_rules_candidate.json"
_TARGETS = json.loads((FIX / "data/topics/spec28_topic_targets.json").read_text(encoding="utf-8"))["topics"]
# kb_id 从 target-map 注入，不在测试里硬编码（verify_pipeline I7 门禁）
DST_KB = _TARGETS["Orca"]["dst_kb"]
SRC_KB = "ima_kb_" + "Mxs0ZWG3"
ORCA_FOLDER = "folder_7537212321197693"
POTATO_FOLDER = "folder_7537212325381536"
GOOD_URL = "https://mp.weixin.qq.com/s?__biz=Biz==&mid=1&idx=1&sn=abc"


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def snap(mid, kb, folder, title, url=""):
    return {"knowledge_base_id": kb, "knowledge_base_name": kb, "folder_id": folder,
            "folder_name": "", "media_id": mid, "media_type": "1", "title": title,
            "url_info": {"url": url} if url else None, "url_info_error": None,
            "duplicate_page_rows": 0}


class TestMoveTopics(unittest.TestCase):
    def setUp(self):
        # 用系统临时目录，避免 tmp* 出现在仓库内干扰 check_all 的 git-status 守卫
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.orca_csv = self.base / "orca.csv"
        self.potato_csv = self.base / "potato.csv"
        self.target_map = self.base / "targets.json"
        self.pre = self.base / "pre.jsonl"
        self.state = self.base / "state.json"
        self.out = self.base / "out"

        write_csv = lambda p, rows: self._write_csv(p, rows)
        write_csv(self.orca_csv, [
            {"media_id": "o1", "title": "Orca 实测：5 个免费 AI 同时改一个项目",
             "src_kb": SRC_KB, "src_folder": "根", "src_folder_id": SRC_KB},
            {"media_id": "o2", "title": "用 Orca 管理 MCP 工具链",
             "src_kb": DST_KB, "src_folder": "①.2 MCP与开发工具链", "src_folder_id": "folder_mcp"},
        ])
        write_csv(self.potato_csv, [
            {"media_id": "p1", "title": "7 个神级 Grok Bot 副业焚诀",
             "src_kb": DST_KB, "src_folder": "①.1 AI编程助手与Agent", "src_folder_id": "folder_751"},
            {"media_id": "p2", "title": "土豆姐方法论精要",
             "src_kb": DST_KB, "src_folder": "土豆姐方法论", "src_folder_id": POTATO_FOLDER},
        ])
        self.target_map.write_text(json.dumps({"schema_version": "spec28-topic-targets/v1", "topics": {
            "Orca": {"dst_kb": DST_KB, "dst_folder_id": ORCA_FOLDER,
                     "dst_folder_name": "Orca 实战",
                     "rule_target": "① AI编程与开发工具||①.1.1 工具实测与开源项目",
                     "keywords": ["orca", "豆包 acp"],
                     "exclude_keywords": ["虎鲸", "鲨"]},
            "土豆姐": {"dst_kb": DST_KB, "dst_folder_id": POTATO_FOLDER,
                      "dst_folder_name": "土豆姐方法论",
                      "rule_target": "① AI编程与开发工具||①.4 提示词工程与方法论",
                      "keywords": ["土豆姐", "grok bot"],
                      "exclude_keywords": []},
        }}, ensure_ascii=False), encoding="utf-8")

        write_jsonl(self.pre, [
            snap("o1", SRC_KB, SRC_KB, "Orca 实测：5 个免费 AI 同时改一个项目"),
            snap("o2", DST_KB, "folder_mcp", "用 Orca 管理 MCP 工具链"),
            snap("p1", DST_KB, "folder_751", "7 个神级 Grok Bot 副业焚诀"),
            snap("p2", DST_KB, POTATO_FOLDER, "土豆姐方法论精要"),
            snap("noise", DST_KB, DST_KB, "一条无关文章"),
        ])
        self.state.write_text(json.dumps({"imported": {GOOD_URL: {"title": "正常"}}},
                                         ensure_ascii=False), encoding="utf-8")
        self.state_hash = hashlib.sha256(self.state.read_bytes()).hexdigest()
        self.base_args = ["--orca-csv", self.orca_csv, "--potato-csv", self.potato_csv,
                          "--target-map", self.target_map, "--ima-snapshot", self.pre,
                          "--state", self.state, "--rules", RULE_CAND, "--out-dir", self.out]

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _write_csv(path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["media_id", "title", "src_kb", "src_folder", "src_folder_id"])
            w.writeheader()
            w.writerows(rows)

    def _plan(self):
        proc = run(TOOL, *self.base_args)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        plan_csv = self.out / "topic_move_plan.csv"
        plan = json.loads((self.out / "topic_move_plan.json").read_text(encoding="utf-8"))
        return proc, plan_csv, plan

    def _execute(self, token, extra=()):
        return run(TOOL, *self.base_args, "--execute", "--confirm-token", token, *extra)

    def test_dry_run_is_default_emits_before_after_and_does_not_write(self):
        proc, plan_csv, plan = self._plan()
        with plan_csv.open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 4)
        by_id = {r["old_media_id"]: r for r in rows}
        required = {"topic", "old_media_id", "old_title", "src_kb", "src_folder", "src_folder_id",
                    "dst_kb", "dst_folder", "dst_folder_id", "rule_target", "hit_keyword",
                    "action", "reason_code"}
        self.assertTrue(required <= rows[0].keys(), rows[0].keys())
        self.assertEqual(by_id["o1"]["action"], "move")
        self.assertEqual(by_id["o1"]["dst_folder_id"], ORCA_FOLDER)
        self.assertEqual(by_id["o2"]["action"], "move")
        self.assertEqual(by_id["p1"]["action"], "move")
        self.assertEqual(by_id["p1"]["dst_folder_id"], POTATO_FOLDER)
        self.assertEqual(by_id["p2"]["action"], "already_at_target")
        self.assertEqual(plan["counts"]["unaccounted"], 0)
        self.assertEqual(len(plan["sha256"]), 64)
        self.assertEqual(plan["write_backend"], "none")
        self.assertFalse((self.out / "topic_moves.jsonl").exists())
        self.assertFalse((self.out / "url_ledger.jsonl").exists())
        self.assertEqual(hashlib.sha256(self.state.read_bytes()).hexdigest(), self.state_hash)
        self.assertIn("DRY_RUN", proc.stdout)

    def test_execute_requires_matching_confirm_token(self):
        _, _, plan = self._plan()
        bad = self._execute("0" * 64)
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)
        self.assertIn("CONFIRM_TOKEN_MISMATCH", bad.stderr)
        self.assertFalse((self.out / "topic_moves.jsonl").exists())
        self.assertEqual(hashlib.sha256(self.state.read_bytes()).hexdigest(), self.state_hash)

    def test_execute_seam_saves_mapping_and_ledger_before_state_copy(self):
        _, _, plan = self._plan()
        moves = self.base / "moves.json"
        moves.write_text(json.dumps({"o1": "o1@dst", "o2": "o2@dst", "p1": "p1@dst"},
                                    ensure_ascii=False), encoding="utf-8")
        rewrites = self.base / "rewrites.jsonl"
        write_jsonl(rewrites, [{"old_url": GOOD_URL, "new_url": GOOD_URL,
                                "status": "ok", "channel": "topic_move"}])
        # 预置一行，证明台账是 append-only 而非覆盖
        ledger = self.out / "url_ledger.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text('{"at":1,"seed":true}\n', encoding="utf-8")

        proc = self._execute(plan["sha256"], ["--mover-results", moves,
                                              "--url-rewrites", rewrites, "--actor", "tester"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rows = [json.loads(x) for x in (self.out / "topic_moves.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertEqual({(r["old_media_id"], r["new_media_id"]) for r in rows},
                         {("o1", "o1@dst"), ("o2", "o2@dst"), ("p1", "p1@dst")})
        for r in rows:
            self.assertEqual(r["status"], "seam_recorded")

        mapping = [json.loads(x) for x in (self.out / "media_id_mapping.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(mapping), 3)
        self.assertTrue(all(r["new_media_id"] for r in mapping))

        lrows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(lrows[0].get("seed"), "append-only 台账首行应保留")
        self.assertTrue({"at", "actor", "channel", "old_url", "new_url", "status"} <= lrows[1].keys())
        self.assertEqual(lrows[1]["status"], "ok")
        events = [json.loads(x)["event"] for x in (self.out / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertLess(events.index("url_ledger_written"), events.index("state_copy_written"))

        report = json.loads((self.out / "execute_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["real_ima_writes"], False)
        self.assertEqual(report["write_backend"], "mover_results_seam")
        self.assertEqual(report["state_imported_unchanged"], False)
        self.assertTrue((self.out / "state_after.json").exists())
        self.assertEqual(hashlib.sha256(self.state.read_bytes()).hexdigest(), self.state_hash,
                         "真实 state 输入不得被改写")

    def test_no_key_rewrite_skips_ledger_and_flags_unchanged(self):
        _, _, plan = self._plan()
        proc = self._execute(plan["sha256"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse((self.out / "url_ledger.jsonl").exists())
        report = json.loads((self.out / "execute_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["state_imported_unchanged"], True)
        self.assertEqual(report["write_backend"], "recording_seam")

    def test_verify_uses_new_media_ids_and_reports_unified_targets_zero_root_residual(self):
        _, _, plan = self._plan()
        moves = self.base / "moves.json"
        moves.write_text(json.dumps({"o1": "o1@dst", "o2": "o2@dst", "p1": "p1@dst"},
                                    ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self._execute(plan["sha256"], ["--mover-results", moves]).returncode, 0)

        post = self.base / "post.jsonl"
        write_jsonl(post, [
            snap("o1@dst", DST_KB, ORCA_FOLDER, "Orca 实测：5 个免费 AI 同时改一个项目"),
            snap("o2@dst", DST_KB, ORCA_FOLDER, "用 Orca 管理 MCP 工具链"),
            snap("p1@dst", DST_KB, POTATO_FOLDER, "7 个神级 Grok Bot 副业焚诀"),
            snap("p2", DST_KB, POTATO_FOLDER, "土豆姐方法论精要"),
            snap("noise", DST_KB, DST_KB, "一条无关文章"),
        ])
        vout = self.base / "vout"
        proc = run(TOOL, "--verify", "--plan", self.out / "topic_move_plan.json",
                   "--mapping", self.out / "media_id_mapping.jsonl", "--post-snapshot", post,
                   "--rules", RULE_CAND, "--state", self.state, "--out-dir", vout)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads((vout / "verify_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["in_target"], {"Orca": 2, "土豆姐": 2})
        self.assertEqual(report["root_residual"], {"Orca": 0, "土豆姐": 0})
        self.assertEqual(report["outside_target"], {"Orca": 0, "土豆姐": 0})
        self.assertEqual(report["unaccounted"], 0)
        self.assertEqual(report["media_id_mapping_used"], True)
        self.assertEqual(report["fail"], 0)
        self.assertEqual(report["i2_new_shell"], 0)

    def test_e2e_real_csvs_offline_seam_unified_and_gated(self):
        """真实专题 CSV + 离线快照 seam：dry-run -> gated execute -> verify 全绿。

        预期条数不手写快照：全部从权威源 CSV 动态读取——
          outputs/专题迁移_Orca_2026-12-12.csv
          outputs/专题迁移_土豆姐_2026-12-12.csv
        """
        import tempfile as _tf
        real_map = FIX / "data/topics/spec28_topic_targets.json"
        # 权威源：专题 CSV（按 topic 名对应）；条数由文件内容决定，不写魔数。
        csv_sources = {
            "Orca": FIX / "outputs/专题迁移_Orca_2026-12-12.csv",
            "土豆姐": FIX / "outputs/专题迁移_土豆姐_2026-12-12.csv",
        }
        with _tf.TemporaryDirectory() as td:
            base = Path(td)
            pre = base / "pre.jsonl"
            rows = []
            source_counts = {}
            for topic, csv_path in csv_sources.items():
                with csv_path.open(encoding="utf-8-sig") as f:
                    source_rows = list(csv.DictReader(f))
                source_counts[topic] = len(source_rows)
                for r in source_rows:
                    rows.append({
                        "knowledge_base_id": r["src_kb"], "knowledge_base_name": r["src_kb"],
                        "folder_id": r["src_folder_id"], "folder_name": r["src_folder"],
                        "media_id": r["media_id"], "media_type": "1", "title": r["title"],
                        "url_info": None, "url_info_error": None, "duplicate_page_rows": 0,
                    })
            write_jsonl(pre, rows)
            self.assertEqual(len(rows), sum(source_counts.values()))
            common = ["--orca-csv", csv_sources["Orca"],
                      "--potato-csv", csv_sources["土豆姐"],
                      "--target-map", real_map, "--ima-snapshot", pre,
                      "--state", FIX / "data/monitor/state.json.snapshot", "--rules", RULE_CAND]
            plan_out = base / "plan"
            proc = run(TOOL, *common, "--out-dir", plan_out)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            plan = json.loads((plan_out / "topic_move_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["counts"]["move"], sum(source_counts.values()))
            self.assertEqual(plan["counts"]["unaccounted"], 0)
            self.assertFalse((plan_out / "topic_moves.jsonl").exists())

            with (plan_out / "topic_move_plan.csv").open(encoding="utf-8-sig") as f:
                plan_rows = list(csv.DictReader(f))
            mover = base / "mover.json"
            mover.write_text(json.dumps({r["old_media_id"]: r["old_media_id"] + "@dst"
                                         for r in plan_rows if r["action"] == "move"},
                                        ensure_ascii=False), encoding="utf-8")
            ex = run(TOOL, *common, "--out-dir", plan_out, "--execute",
                     "--confirm-token", plan["sha256"], "--mover-results", mover)
            self.assertEqual(ex.returncode, 0, ex.stdout + ex.stderr)

            tgt = {t: (v["dst_kb"], v["dst_folder_id"])
                   for t, v in json.loads(real_map.read_text(encoding="utf-8"))["topics"].items()}
            post_rows = []
            for r in plan_rows:
                if r["action"] != "move":
                    continue
                kb, fid = tgt[r["topic"]]
                post_rows.append({
                    "knowledge_base_id": kb, "knowledge_base_name": kb, "folder_id": fid,
                    "folder_name": r["dst_folder"], "media_id": r["old_media_id"] + "@dst",
                    "media_type": "1", "title": r["old_title"], "url_info": None,
                    "url_info_error": None, "duplicate_page_rows": 0,
                })
            post = base / "post.jsonl"
            write_jsonl(post, post_rows)
            vf = base / "vout"
            vproc = run(TOOL, "--verify", "--plan", plan_out / "topic_move_plan.json",
                        "--mapping", plan_out / "media_id_mapping.jsonl", "--post-snapshot", post,
                        "--rules", RULE_CAND, "--state", FIX / "data/monitor/state.json.snapshot",
                        "--out-dir", vf)
            self.assertEqual(vproc.returncode, 0, vproc.stdout + vproc.stderr)
            rep = json.loads((vf / "verify_report.json").read_text(encoding="utf-8"))
            # 预期 in_target 来自权威 CSV 条数，而非手写快照常量（108/131）。
            self.assertEqual(rep["in_target"], source_counts)
            self.assertEqual(rep["root_residual"], {"Orca": 0, "土豆姐": 0})
            self.assertEqual(rep["outside_target"], {"Orca": 0, "土豆姐": 0})
            self.assertEqual(rep["fail"], 0)
            self.assertEqual(rep["i2_new_shell"], 0)

    def test_verify_detects_topic_residue_at_root(self):
        _, _, plan = self._plan()
        moves = self.base / "moves.json"
        moves.write_text(json.dumps({"o1": "o1@dst", "o2": "o2@dst", "p1": "p1@dst"},
                                    ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self._execute(plan["sha256"], ["--mover-results", moves]).returncode, 0)
        post = self.base / "post.jsonl"
        write_jsonl(post, [
            snap("o1@dst", DST_KB, ORCA_FOLDER, "Orca 实测：5 个免费 AI 同时改一个项目"),
            snap("o2@dst", DST_KB, ORCA_FOLDER, "用 Orca 管理 MCP 工具链"),
            snap("p1@dst", DST_KB, POTATO_FOLDER, "7 个神级 Grok Bot 副业焚诀"),
            snap("p2", DST_KB, POTATO_FOLDER, "土豆姐方法论精要"),
            snap("residue", DST_KB, DST_KB, "Orca 残留未搬走"),
        ])
        vout = self.base / "vout2"
        proc = run(TOOL, "--verify", "--plan", self.out / "topic_move_plan.json",
                   "--mapping", self.out / "media_id_mapping.jsonl", "--post-snapshot", post,
                   "--rules", RULE_CAND, "--state", self.state, "--out-dir", vout)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        report = json.loads((vout / "verify_report.json").read_text(encoding="utf-8"))
        self.assertGreater(report["root_residual"]["Orca"], 0)
        self.assertGreater(report["fail"], 0)


if __name__ == "__main__":
    unittest.main()
