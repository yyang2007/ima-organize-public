#!/usr/bin/env python3
"""build_retry_input.py 离线测试（retro 第 4 条）。

每个用例仅通过子进程外部行为断言：退出码、stdout JSON、输出文件字节；
临时文件落在系统临时目录，不写仓库。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "scripts" / "tools"
for p in (str(TESTS), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from _spec28_testutil import run as run_child  # noqa: E402

SCRIPT = TOOLS / "build_retry_input.py"

BIZ_A = "MzkwNTY3NTk5Mg=="
URL_1 = f"https://mp.weixin.qq.com/s?__biz={BIZ_A}&mid=2247486371&idx=3&sn=aaaa"
URL_2 = f"https://mp.weixin.qq.com/s?__biz={BIZ_A}&mid=2247486371&idx=4&sn=bbbb"
URL_3 = f"https://mp.weixin.qq.com/s?__biz={BIZ_A}&mid=2247486372&idx=1&sn=cccc"
TRIPLE_1 = f"{BIZ_A}|2247486371|3"
TRIPLE_2 = f"{BIZ_A}|2247486371|4"
TRIPLE_3 = f"{BIZ_A}|2247486372|1"


def item(review_id, title, url):
    return {"review_id": review_id, "title": title, "account": "示例号01", "og_url": url}


def write_jsonl(path, items):
    lines = [json.dumps(x, ensure_ascii=False) for x in items]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return lines


def make_report(failures, results=None, dry_run=False):
    results = results if results is not None else [
        {"review_id": rid, "title": f"t-{rid}",
         "result": {"status": "fail", "reason_code": "IMA_ERROR_-100",
                    "hit_key": triple, "error": "fetch failed"}}
        for rid, triple in failures
    ]
    return {"command": "backfill", "dry_run": dry_run, "results": results,
            "failed": [{"review_id": x["review_id"], "status": x["result"]["status"],
                        "reason_code": x["result"].get("reason_code", ""), "error": ""}
                       for x in results if x["result"]["status"] in ("fail", "budget_stopped")]}


class BuildRetryInputTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.input = self.root / "items.jsonl"
        self.report = self.root / "report.json"
        self.output = self.root / "retry.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *extra):
        return run_child(SCRIPT, "--report", self.report, "--input", self.input,
                         "--output", self.output, *extra)

    def test_selects_failed_by_triple_not_by_title_or_account(self):
        lines = write_jsonl(self.input, [
            item("rv-1", "几何证明不会写", URL_1),
            item("rv-2", "另一篇无关文章", URL_2),
            item("rv-3", "预算中止的那篇", URL_3),
        ])
        results = [
            {"review_id": "rv-1", "title": "几何证明不会写",
             "result": {"status": "fail", "reason_code": "IMA_ERROR_-100", "hit_key": TRIPLE_1}},
            {"review_id": "rv-2", "title": "另一篇无关文章",
             "result": {"status": "ok", "reason_code": "IMPORTED", "hit_key": TRIPLE_2}},
            {"review_id": "rv-3", "title": "预算中止的那篇",
             "result": {"status": "budget_stopped", "reason_code": "BUDGET_REACHED",
                        "hit_key": TRIPLE_3}},
        ]
        self.report.write_text(json.dumps(make_report([], results=results), ensure_ascii=False),
                               encoding="utf-8")
        manifest = self.root / "manifest.json"
        cp = self._run("--manifest", manifest)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        out_lines = self.output.read_text(encoding="utf-8").splitlines()
        self.assertEqual(out_lines, [lines[0], lines[2]])
        summary = json.loads(cp.stdout)
        self.assertEqual(summary["selected"], 2)
        self.assertEqual([e["triple"] for e in summary["entries"]], [TRIPLE_1, TRIPLE_3])
        man = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(man["selected"], 2)
        self.assertEqual(man["entries"][0]["review_id"], "rv-1")

    def test_review_id_filter_and_unknown_id_fails_without_output(self):
        write_jsonl(self.input, [item("rv-1", "a", URL_1), item("rv-2", "b", URL_2)])
        self.report.write_text(json.dumps(make_report(
            [("rv-1", TRIPLE_1), ("rv-2", TRIPLE_2)]), ensure_ascii=False), encoding="utf-8")
        cp = self._run("--review-id", "rv-2")
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertEqual(json.loads(cp.stdout)["selected"], 1)
        self.assertIn("rv-2", self.output.read_text(encoding="utf-8"))

        self.output.unlink()
        cp = self._run("--review-id", "rv-9")
        self.assertEqual(cp.returncode, 2)
        self.assertIn("REVIEW_ID_NOT_IN_FAILED", cp.stderr)
        self.assertFalse(self.output.exists())

    def test_ambiguous_triple_in_input_is_rejected(self):
        write_jsonl(self.input, [item("rv-1", "a", URL_1), item("rv-1", "a dup", URL_1)])
        self.report.write_text(json.dumps(make_report([("rv-1", TRIPLE_1)]), ensure_ascii=False),
                               encoding="utf-8")
        cp = self._run()
        self.assertEqual(cp.returncode, 2)
        self.assertIn("RETRY_SOURCE_AMBIGUOUS", cp.stderr)
        self.assertFalse(self.output.exists())

    def test_missing_triple_in_input_is_rejected(self):
        write_jsonl(self.input, [item("rv-2", "b", URL_2)])
        self.report.write_text(json.dumps(make_report([("rv-1", TRIPLE_1)]), ensure_ascii=False),
                               encoding="utf-8")
        cp = self._run()
        self.assertEqual(cp.returncode, 2)
        self.assertIn("RETRY_SOURCE_NOT_FOUND", cp.stderr)
        self.assertFalse(self.output.exists())

    def test_review_id_mismatch_is_rejected(self):
        write_jsonl(self.input, [item("rv-other", "a", URL_1)])
        self.report.write_text(json.dumps(make_report([("rv-1", TRIPLE_1)]), ensure_ascii=False),
                               encoding="utf-8")
        cp = self._run()
        self.assertEqual(cp.returncode, 2)
        self.assertIn("RETRY_REVIEW_ID_MISMATCH", cp.stderr)

    def test_existing_output_requires_force(self):
        write_jsonl(self.input, [item("rv-1", "a", URL_1)])
        self.report.write_text(json.dumps(make_report([("rv-1", TRIPLE_1)]), ensure_ascii=False),
                               encoding="utf-8")
        self.output.write_text("keep\n", encoding="utf-8")
        cp = self._run()
        self.assertEqual(cp.returncode, 2)
        self.assertIn("OUTPUT_EXISTS", cp.stderr)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "keep\n")
        cp = self._run("--force")
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertNotIn("keep", self.output.read_text(encoding="utf-8"))

    def test_dry_run_report_and_no_failures_rejected(self):
        write_jsonl(self.input, [item("rv-1", "a", URL_1)])
        self.report.write_text(json.dumps(make_report([("rv-1", TRIPLE_1)], dry_run=True),
                                          ensure_ascii=False), encoding="utf-8")
        cp = self._run()
        self.assertEqual(cp.returncode, 2)
        self.assertIn("REPORT_IS_DRY_RUN", cp.stderr)
        results = [{"review_id": "rv-1", "title": "a",
                    "result": {"status": "ok", "reason_code": "IMPORTED", "hit_key": TRIPLE_1}}]
        self.report.write_text(json.dumps(make_report([], results=results), ensure_ascii=False),
                               encoding="utf-8")
        cp = self._run()
        self.assertEqual(cp.returncode, 2)
        self.assertIn("NO_FAILED_ITEMS_IN_REPORT", cp.stderr)

    def test_report_failed_list_mismatch_is_rejected(self):
        write_jsonl(self.input, [item("rv-1", "a", URL_1)])
        rep = make_report([("rv-1", TRIPLE_1)])
        rep["failed"] = []
        self.report.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
        cp = self._run()
        self.assertEqual(cp.returncode, 2)
        self.assertIn("REPORT_FAILED_MISMATCH", cp.stderr)


if __name__ == "__main__":
    unittest.main()
