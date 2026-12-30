#!/usr/bin/env python3
"""Ticket #29 read-only identity mirror external behavior tests.

Run: python -m unittest scripts.tests.test_identity_mirror -v
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_testutil import ROOT, remove_tmp, run, temp_dir  # noqa: E402

BUILDER = ROOT / "scripts/tools/build_identity_mirror.py"
ENUMERATOR = ROOT / "scripts/tools/enumerate_ima_snapshot.py"
URL = "https://mp.weixin.qq.com/s?__biz=Biz==&mid=123&idx=1&sn=abc"


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


class TestIdentityMirrorCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT, ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.export = self.base / "export"
        write_jsonl(self.export / "账号甲/r1.json", [{"aid": "r1", "title": "甲", "url": ""}])
        write_jsonl(self.export / "账号甲/r2.json", [{"aid": "r2", "title": "乙", "url": URL}])
        write_jsonl(self.export / "账号甲/r3.json", [{"aid": "r3", "title": "丙", "url": ""}])
        self.snapshot = self.base / "ima.jsonl"
        write_jsonl(self.snapshot, [
            {"media_id": "m1", "title": "甲", "url_info": {"url": URL}},
            {"media_id": "m2", "title": "丙", "url_info": {"url": ""}, "url_info_error": "no_url"},
        ])
        self.state = self.base / "state.json"
        self.state.write_text(json.dumps({"imported": {URL: {"title": "乙"}}}), encoding="utf-8")
        self.resolutions = self.base / "og.jsonl"
        write_jsonl(self.resolutions, [{"review_id": "r1", "og_url": URL, "status": "resolved"}])
        self.out = self.base / "mirror.jsonl"
        self.report = self.base / "report.json"
        self.state_hash = hashlib.sha256(self.state.read_bytes()).hexdigest()

    def tearDown(self):
        remove_tmp(self.tmp)

    def build(self, out=None, report=None):
        return run(BUILDER, "--weread-export", self.export, "--ima-snapshot", self.snapshot,
                   "--state", self.state, "--og-resolutions", self.resolutions,
                   "--out", out or self.out, "--report", report or self.report)

    def test_unique_keys_completeness_reasons_and_read_only(self):
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rows = [json.loads(x) for x in self.out.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["review_id"] for r in rows], ["r1", "r2", "r3"])
        self.assertEqual(len(rows), len({r["review_id"] for r in rows}))
        required = {"review_id", "og_url", "biz", "mid", "idx", "triple_key",
                    "ima_media_ids", "import_status", "missing_reason", "provenance"}
        for row in rows:
            self.assertTrue(required <= row.keys())
            if any(row[key] is None for key in ("og_url", "triple_key")) or not row["ima_media_ids"]:
                self.assertTrue(row["missing_reason"], row["review_id"])
            self.assertTrue(row["provenance"])
        r1, r2, r3 = rows
        self.assertEqual(r1["triple_key"], "Biz==|123|1")
        self.assertEqual(r1["ima_media_ids"], ["m1"])
        self.assertEqual(r1["ima_match_status"], "IMA_MATCH_TRIPLE")
        self.assertEqual(r2["import_status"], "IMA_PRESENT")
        self.assertEqual(r2["state_evidence"], "STATE_URL_EXACT")
        self.assertEqual(r3["og_status"], "OG_NOT_ATTEMPTED")
        self.assertEqual(r3["ima_match_status"], "IMA_NOT_FOUND")
        self.assertEqual(hashlib.sha256(self.state.read_bytes()).hexdigest(), self.state_hash)
        report = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(report["counts"]["rows"], 3)
        self.assertEqual(report["counts"]["unaccounted"], 0)
        self.assertEqual(report["read_only"], True)

    def test_same_inputs_rebuild_byte_identically(self):
        out2, report2 = self.base / "mirror2.jsonl", self.base / "report2.json"
        self.assertEqual(self.build().returncode, 0)
        self.assertEqual(self.build(out2, report2).returncode, 0)
        self.assertEqual(self.out.read_bytes(), out2.read_bytes())
        self.assertEqual(self.report.read_bytes(), report2.read_bytes())

    def test_ambiguous_match_keeps_single_review_row_and_reasons(self):
        write_jsonl(self.snapshot, [{"media_id": "m2", "url_info": {"url": URL}},
                                    {"media_id": "m1", "url_info": {"url": URL}}])
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = [json.loads(x) for x in self.out.read_text(encoding="utf-8").splitlines()]
        r1 = next(r for r in rows if r["review_id"] == "r1")
        self.assertEqual(r1["ima_media_ids"], ["m1", "m2"])
        self.assertEqual(r1["ima_match_status"], "IMA_MATCH_AMBIGUOUS")
        self.assertIn("IMA_MATCH_AMBIGUOUS", r1["missing_reason"])

    def test_incomplete_triple_and_url_only_match_have_explicit_reasons(self):
        write_jsonl(self.export / "账号甲/r2.json", [
            {"aid": "r2", "title": "乙", "url": "https://mp.weixin.qq.com/s?__biz=Biz==&mid=123"}])
        write_jsonl(self.snapshot, [
            {"media_id": "m9", "url_info": {"url": "https://mp.weixin.qq.com/s?__biz=Biz==&mid=123"}}])
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = [json.loads(x) for x in self.out.read_text(encoding="utf-8").splitlines()]
        r2 = next(r for r in rows if r["review_id"] == "r2")
        self.assertEqual(r2["ima_match_status"], "IMA_MATCH_OG_URL")
        self.assertIsNone(r2["triple_key"])
        self.assertIn("TRIPLE_INCOMPLETE", r2["missing_reason"])

    def test_duplicate_review_export_is_rejected_not_silently_deduplicated(self):
        write_jsonl(self.export / "账号甲/r1-copy.json", [{"aid": "r1", "title": "甲", "url": ""}])
        proc = self.build()
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("DUPLICATE_REVIEW_ID", proc.stderr)

    def test_cannot_overwrite_state(self):
        proc = self.build(self.state)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("OUTPUT_OVERWRITES_STATE", proc.stderr)
        self.assertEqual(hashlib.sha256(self.state.read_bytes()).hexdigest(), self.state_hash)


class _FakeOpenApi:
    """假 adapter：call(method, body) 返回 data 或抛 ImaError，记录调用方法。"""

    def __init__(self, fn):
        self.fn = fn
        self.calls = []

    def call(self, method, body):
        self.calls.append(method)
        out = self.fn(method, body)
        if isinstance(out, Exception):
            raise out
        return out


class TestEnumerateSnapshotReadOnly(unittest.TestCase):
    def test_write_api_is_rejected_before_client_call(self):
        sys.path.insert(0, str(ROOT / "scripts/tools"))
        import enumerate_ima_snapshot as enum

        class Boom:
            def call(self, method, body):
                raise AssertionError("adapter must not be called")

        with self.assertRaisesRegex(AssertionError, "FORBIDDEN_API"):
            enum.read_only_call("openapi/wiki/v1/move_knowledge", {},
                                openapi=Boom(), pace=0)

    def test_only_read_apis_are_called_and_duplicate_media_is_collapsed(self):
        sys.path.insert(0, str(ROOT / "scripts/tools"))
        import enumerate_ima_snapshot as enum
        calls = []

        def fake_call(method, body):
            calls.append(method)
            if method.endswith("get_knowledge_list"):
                first = sum(m.endswith("get_knowledge_list") for m in calls) == 1
                return {"knowledge_list": [{"media_id": "m1", "media_type": "1"}],
                        "next_cursor": "c1" if first else "", "is_end": not first}
            if method.endswith("get_media_info"):
                return {"url_info": {"url": URL}}
            raise AssertionError("forbidden API: " + method)

        api = _FakeOpenApi(fake_call)
        with temp_dir() as td:
            state = Path(td) / "reorg.json"
            state.write_text(json.dumps({"kbs": {"库": "kb"}, "folders": {}}), encoding="utf-8")
            before = state.read_bytes()
            out = Path(td) / "snapshot.jsonl"
            rows, errors = enum.enumerate_snapshot(state, openapi=api, pace=0)
            enum.write_snapshot(out, rows, errors)
            self.assertEqual(errors, [])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["media_id"], "m1")
            self.assertEqual(state.read_bytes(), before)
            self.assertEqual(set(calls), {"openapi/wiki/v1/get_knowledge_list",
                                          "openapi/wiki/v1/get_media_info"})
            self.assertEqual(json.loads(out.read_text(encoding="utf-8").splitlines()[0])["duplicate_page_rows"], 1)

    def test_adapter_error_is_captured_and_telemetry_still_written(self):
        sys.path.insert(0, str(ROOT / "scripts/tools"))
        import enumerate_ima_snapshot as enum
        from ima import ImaError

        def fake_call(method, body):
            if method.endswith("get_knowledge_list"):
                return {"knowledge_list": [{"media_id": "m1", "media_type": "1"}],
                        "is_end": True}
            raise ImaError("gone", code=220030)

        api = _FakeOpenApi(fake_call)
        with temp_dir() as td:
            state = Path(td) / "reorg.json"
            state.write_text(json.dumps({"kbs": {"库": "kb"}, "folders": {}}), encoding="utf-8")
            rows, errors = enum.enumerate_snapshot(state, openapi=api, pace=0)
            telemetry = Path(td) / "telemetry.jsonl"
            with patch.object(enum, "TELEMETRY", telemetry):
                enum._record_event({"method": "m", "code": 220021, "attempt": 0, "msg": "rate"})
                record = json.loads(telemetry.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["url_info_error"], "220030")
        self.assertEqual(record["code"], 220021)
        self.assertEqual(record["method"], "m")
        self.assertIn("ts", record)

        api2 = _FakeOpenApi(lambda m, b: {"knowledge_list": [], "is_end": True})
        self.assertEqual(enum.read_only_call("openapi/wiki/v1/get_knowledge_list", {},
                                             openapi=api2, pace=0),
                         {"knowledge_list": [], "is_end": True})


if __name__ == "__main__":
    unittest.main()
