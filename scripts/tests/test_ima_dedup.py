#!/usr/bin/env python3
"""Ticket #31 IMA dedup candidate report external behavior tests.

Run: python -m unittest scripts.tests.test_ima_dedup -v
"""
import csv
import hashlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_testutil import ROOT, remove_tmp, run  # noqa: E402

BUILDER = ROOT / "scripts/tools/build_ima_dedup_report.py"
CHECKER = ROOT / "scripts/tools/check_dedup_accounting.py"
URL_A = "https://mp.weixin.qq.com/s?__biz=Biz==&mid=123&idx=1&sn=abc"
URL_B = "https://mp.weixin.qq.com/s?__biz=Biz==&mid=456&idx=1&sn=xyz"
URL_C = "https://mp.weixin.qq.com/s?__biz=Biz==&mid=789"
URL_D = "https://mp.weixin.qq.com/s?__biz=Biz==&mid=999&idx=1&sn=ddd"
BODY_SAME = "正文第一段内容，用于判重测试。\n第二段不应该参与首段判重。xyz"
BODY_UNIQUE = "另一篇完全不同的正文开头。"


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def read_csv(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


class TestImaDedupReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT, ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.snapshot = self.base / "ima_snapshot.jsonl"
        write_jsonl(self.snapshot, [
            {"knowledge_base_id": "kb1", "knowledge_base_name": "知识库甲", "folder_id": "f1",
             "folder_name": "Orca 实战", "media_id": "m1", "title": "同题",
             "url_info": {"url": URL_A}, "body_text": BODY_SAME},
            {"knowledge_base_id": "kb1", "knowledge_base_name": "知识库甲", "folder_id": "f2",
             "folder_name": "未分类/待整理", "media_id": "m2", "title": "同题",
             "url_info": {"url": URL_A}, "body_text": BODY_SAME},
            {"knowledge_base_id": "kb2", "knowledge_base_name": "知识库乙", "folder_id": "f3",
             "folder_name": "正式", "media_id": "m3", "title": "同题",
             "url_info": {"url": URL_B}, "body_text": BODY_SAME},
            {"knowledge_base_id": "kb1", "knowledge_base_name": "知识库甲", "folder_id": "f2",
             "folder_name": "未分类/待整理", "media_id": "m4", "title": "残链甲",
             "url_info": {"url": URL_C}, "body_text": BODY_SAME},
            {"knowledge_base_id": "kb1", "knowledge_base_name": "知识库甲", "folder_id": "f2",
             "folder_name": "未分类/待整理", "media_id": "m5", "title": "残链乙",
             "url_info": {"url": URL_C}, "body_text": BODY_SAME},
            {"knowledge_base_id": "kb2", "knowledge_base_name": "知识库乙", "folder_id": "f4",
             "folder_name": "未分类", "media_id": "m6", "title": "同题",
             "url_info": {"url": ""}, "url_info_error": "URL_INFO_EMPTY"},
            {"knowledge_base_id": "kb2", "knowledge_base_name": "知识库乙", "folder_id": "f3",
             "folder_name": "正式", "media_id": "m7", "title": "唯一",
             "url_info": {"url": URL_D}},
            {"knowledge_base_id": "kb2", "knowledge_base_name": "知识库乙", "folder_id": "f4",
             "folder_name": "未分类", "media_id": "m8", "title": "孤链",
             "url_info": {"url": URL_C}, "body_text": BODY_UNIQUE},
        ])
        self.mirror = self.base / "identity_mirror.jsonl"
        write_jsonl(self.mirror, [
            {"review_id": "r1", "triple_key": "Biz==|123|1", "ima_media_ids": ["m1", "m2"],
             "ima_match_status": "IMA_MATCH_AMBIGUOUS", "rules_version": "og-url-triple-v1",
             "missing_reason": ["IMA_MATCH_AMBIGUOUS"], "provenance": {"triple": {"level": "inference"}}},
            {"review_id": "r2", "triple_key": "Biz==|999|1", "ima_media_ids": ["m7"],
             "ima_match_status": "IMA_MATCH_TRIPLE", "rules_version": "og-url-triple-v1",
             "missing_reason": [], "provenance": {"triple": {"level": "inference"}}},
            {"review_id": "r3", "triple_key": None, "ima_media_ids": [],
             "ima_match_status": "IMA_NOT_FOUND", "rules_version": "og-url-triple-v1",
             "missing_reason": ["OG_URL_MISSING"], "provenance": {"triple": {"level": "inference"}}},
        ])
        self.seed = self.base / "orca_seed.md"
        self.seed.write_text("- 01_许愿.md\n- 02_同题.md\n", encoding="utf-8")
        self.out = self.base / "dedup"
        self.snapshot_hash = hashlib.sha256(self.snapshot.read_bytes()).hexdigest()
        self.mirror_hash = hashlib.sha256(self.mirror.read_bytes()).hexdigest()

    def tearDown(self):
        remove_tmp(self.tmp)

    def build(self, out=None, extra=()):
        return run(BUILDER, "--snapshot", self.snapshot, "--identity-mirror", self.mirror,
                   "--orca-seed", self.seed, "--out-dir", out or self.out, *extra)

    def test_groups_keep_reason_and_pending_delete_fields(self):
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        groups = read_jsonl(self.out / "ima_duplicate_groups.jsonl")
        self.assertEqual(len(groups), 2, groups)
        triple = next(g for g in groups if g["hit_level"] == "og_triple")
        body = next(g for g in groups if g["hit_level"] == "body_fingerprint")
        self.assertEqual(set(triple["media_ids"]), {"m1", "m2"})
        self.assertEqual(set(body["media_ids"]), {"m4", "m5"})
        self.assertEqual(triple["keep_media_id"], "m1")
        self.assertTrue(triple["keep_reason_codes"])
        pending = read_csv(self.out / "ima_pending_delete.csv")
        by_id = {r["delete_media_id"]: r for r in pending}
        self.assertEqual(set(by_id), {"m2", "m4" if body["keep_media_id"] == "m5" else "m5"})
        required = {"group_id", "delete_media_id", "delete_title", "delete_kb", "delete_folder",
                    "keep_media_id", "keep_title", "keep_kb", "keep_folder",
                    "hit_key", "hit_level", "reason_code", "evidence_source", "requires_human_confirm"}
        for row in pending:
            self.assertTrue(required <= set(row), row)
            self.assertIn(row["hit_level"], {"og_triple", "body_fingerprint"})
            self.assertNotEqual(row["delete_media_id"], row["keep_media_id"])
            self.assertEqual(row["requires_human_confirm"], "true")
            self.assertTrue(row["reason_code"])

    def test_title_only_is_candidate_not_auto_delete(self):
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        candidates = read_csv(self.out / "ima_title_candidates.csv")
        same = [r for r in candidates if "同题" in r["title"]]
        self.assertTrue(same)
        self.assertTrue(all(r["candidate_only"] == "true" and r["human_decision"] == "" for r in same))
        pending_ids = {r["delete_media_id"] for r in read_csv(self.out / "ima_pending_delete.csv")}
        self.assertNotIn("m6", pending_ids)
        report = json.loads((self.out / "ima_dedup_accounting.json").read_text(encoding="utf-8"))
        self.assertTrue(report["invariants"]["no_title_only_auto_delete"])

    def test_triple_not_overridden_by_body_and_versions_explicit(self):
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        groups = read_jsonl(self.out / "ima_duplicate_groups.jsonl")
        grouped = {mid for g in groups for mid in g["media_ids"]}
        self.assertNotIn("m3", grouped)
        pending_ids = {r["delete_media_id"] for r in read_csv(self.out / "ima_pending_delete.csv")}
        self.assertNotIn("m3", pending_ids)
        body = next(g for g in groups if g["hit_level"] == "body_fingerprint")
        self.assertTrue(all(mid in {"m4", "m5"} for mid in body["media_ids"]))
        self.assertEqual(body["hit_algorithm"], "body_first_paragraph_md5_v1")
        self.assertEqual(body["audit_algorithm"], "body_first1200_md5_v1")
        self.assertNotEqual(body["hit_algorithm"], body["audit_algorithm"])
        manual = read_csv(self.out / "ima_manual_review.csv")
        cross = [r for r in manual if r["media_id"] == "m3"]
        self.assertTrue(cross)
        self.assertIn("CROSS_SOURCE_SAME_BODY_DIFFERENT_TRIPLE", {r["reason_code"] for r in cross})

    def test_accounting_every_media_id_and_checker(self):
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads((self.out / "ima_dedup_accounting.json").read_text(encoding="utf-8"))
        counts = report["counts"]
        self.assertEqual(counts["identified"], 8)
        self.assertEqual(counts["identified"], counts["ok"] + counts["fail"] + counts["unaccounted"])
        self.assertEqual(counts["unaccounted"], 0)
        dispositions = read_jsonl(self.out / "ima_media_disposition.jsonl")
        ids = [r["media_id"] for r in dispositions]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), {f"m{i}" for i in range(1, 9)})
        for row in dispositions:
            self.assertTrue(row["reason_code"], row["media_id"])
            self.assertIn(row["disposition"], {"keep", "pending_delete", "unique_keep",
                                               "manual_review", "unresolved"})
        self.assertEqual(run(CHECKER, "--report", self.out / "ima_dedup_accounting.json").returncode, 0)
        bad = self.base / "bad_accounting.json"
        bad.write_text(json.dumps({"counts": {"identified": 8, "ok": 3, "fail": 2, "unaccounted": 3}}),
                       encoding="utf-8")
        self.assertEqual(run(CHECKER, "--report", bad).returncode, 2)

    def test_mirror_schema_consumed_and_inputs_unchanged(self):
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        triple = next(g for g in read_jsonl(self.out / "ima_duplicate_groups.jsonl")
                      if g["hit_level"] == "og_triple")
        self.assertEqual(triple["mirror_review_ids"], ["r1"])
        self.assertEqual(triple["mirror_match_status"], "IMA_MATCH_AMBIGUOUS")
        self.assertEqual(triple["mirror_rules_version"], "og-url-triple-v1")
        report = json.loads((self.out / "ima_dedup_accounting.json").read_text(encoding="utf-8"))
        self.assertEqual(report["rules_version"], "og-url-triple-v1")
        self.assertIn("corroboration", report["mirror_usage"])
        self.assertEqual(hashlib.sha256(self.snapshot.read_bytes()).hexdigest(), self.snapshot_hash)
        self.assertEqual(hashlib.sha256(self.mirror.read_bytes()).hexdigest(), self.mirror_hash)
        source = BUILDER.read_text(encoding="utf-8")
        self.assertNotIn("D:/IMA整理", source)
        self.assertFalse(re.search(r"\b(delete_knowledge|remove_knowledge)\s*\(", source))

    def test_deterministic_rebuild_and_invalid_mirror_rejected(self):
        out2 = self.base / "dedup2"
        self.assertEqual(self.build().returncode, 0)
        self.assertEqual(self.build(out2).returncode, 0)
        for name in ("ima_duplicate_groups.jsonl", "ima_pending_delete.csv",
                     "ima_title_candidates.csv", "ima_media_disposition.jsonl",
                     "ima_dedup_accounting.json"):
            self.assertEqual((self.out / name).read_bytes(), (out2 / name).read_bytes(), name)
        write_jsonl(self.mirror, [{"review_id": "r1"}])
        out3 = self.base / "dedup3"
        proc = self.build(out3)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIRROR_SCHEMA_INVALID", proc.stderr)


if __name__ == "__main__":
    unittest.main()
