#!/usr/bin/env python3
"""spec28 #30 证据报告 CLI 的外部行为测试（混淆矩阵可复算 / 错分清单带来源 / 诚实标注）。

只通过子进程调用 CLI，断言退出码与产物内容：
  - gold_60 盲标一级精度 55/60=0.917、Wilson 下界 0.819（与 v6 基线一致，回归不退化）；
  - 混淆矩阵可复算（合计=60、对角线=hit）；
  - 错分清单逐条带来源文件+位置+证据等级；
  - holdout 盲标未填 → 状态 unscored_blind_empty、证据等级「无法确认」（不得伪造达标）；
  - 同输入重跑字节一致。
运行：python -m unittest scripts.tests.test_spec28_gold_report -v
"""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_testutil import ROOT, run  # noqa: E402

REPORT = ROOT / "scripts" / "tools" / "spec28_gold_report.py"
GOLD_EVAL = ROOT / "scripts" / "tools" / "gold_eval.py"
FIX_GOLD = ROOT / "fixtures" / "public" / "data" / "gold"
CAND = str(FIX_GOLD / "spec28_topic_rules_candidate.json")

ARTIFACTS = ["confusion_matrix_60.json", "confusion_matrix_60.csv",
             "misclassification_60.csv", "holdout_status.json", "spec28_gold_report.json"]


class TestReportCLI(unittest.TestCase):
    def _run_report(self, outdir):
        proc = run(REPORT, "--root", ROOT, "--rules", CAND, "--gold", FIX_GOLD,
                   "--holdout", FIX_GOLD, "--out", outdir)
        return proc.returncode, proc.stdout

    def test_metrics_confusion_misclassification_and_honest_holdout(self):
        with tempfile.TemporaryDirectory() as td:
            code, out = self._run_report(td)
            self.assertEqual(code, 0, out)
            cm = json.loads((Path(td) / "confusion_matrix_60.json").read_text(encoding="utf-8"))
            self.assertEqual((cm["n"], cm["hit"], cm["acc"]), (60, 55, 0.917))
            self.assertEqual(cm["wilson95"], [0.819, 0.964])
            self.assertEqual(cm["wilson_lower"], 0.819)
            # 混淆矩阵可复算：合计=60，对角线=hit
            total = sum(sum(row.values()) for row in cm["confusion"].values())
            diag = sum(cm["confusion"][c][c] for c in cm["codes"])
            self.assertEqual(total, 60)
            self.assertEqual(diag, 55)
            # 错分清单逐条带来源文件与位置
            with open(Path(td) / "misclassification_60.csv", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 5)
            for r in rows:
                self.assertTrue(r["来源文件"].strip(), f"缺来源文件: {r}")
                self.assertTrue(r["来源位置"].strip(), f"缺来源位置: {r}")
                self.assertRegex(r["来源位置"], r"gold_60_blind\.csv:L\d+", f"位置无行号: {r}")
                self.assertEqual(r["证据等级"], "事实")
                self.assertEqual(r["规则sha"], cm["rules_sha"])
            # 正式 holdout 不可得 → 无法确认（不得伪造达标）
            hold = json.loads((Path(td) / "holdout_status.json").read_text(encoding="utf-8"))
            self.assertEqual(hold["status"], "unscored_blind_empty")
            self.assertEqual(hold["evidence_level"], "无法确认")
            self.assertEqual(hold["n_labeled"], 0)
            # 门槛判定
            rep = json.loads((Path(td) / "spec28_gold_report.json").read_text(encoding="utf-8"))
            verdicts = {g["name"][0]: g["verdict"] for g in rep["gates"]}
            self.assertEqual(verdicts["A"], "PASS")
            self.assertEqual(verdicts["B"], "无法确认")
            self.assertEqual(verdicts["C"], "PASS")
            # B 未确认如实保留 → 总体不判 PASS（INCOMPLETE，不伪造达标）
            self.assertEqual(rep["overall"], "INCOMPLETE")
            gates = {g["name"][0]: g for g in rep["gates"]}
            self.assertIn("0005-measurement-integrity.md:72-88",
                          gates["A"]["threshold_source"])
            # 证据等级必须区分 事实 / 推断 / 无法确认
            levels = " ".join(rep["evidence_levels"].values())
            for token in ("事实", "推断", "无法确认"):
                self.assertIn(token, levels, f"缺少证据等级「{token}」")

    def test_same_input_rerun_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as td:
            code, out = self._run_report(td)
            self.assertEqual(code, 0, out)
            first = {n: (Path(td) / n).read_bytes() for n in ARTIFACTS}
            code, out = self._run_report(td)
            self.assertEqual(code, 0, out)
            second = {n: (Path(td) / n).read_bytes() for n in ARTIFACTS}
            for n in ARTIFACTS:
                self.assertEqual(first[n], second[n], f"同输入重跑不一致: {n}")

    def test_gold_eval_cli_regression_not_below_v6(self):
        proc = run(GOLD_EVAL, "--root", ROOT, "--rules", CAND, "--gold", FIX_GOLD,
                   "--labels", "revised", "--json")
        code, out = proc.returncode, proc.stdout
        self.assertEqual(code, 0, out)
        d = json.loads(out)
        self.assertEqual(d["n"], 60)
        self.assertGreaterEqual(d["acc"], 0.917)
        self.assertGreaterEqual(d["hit"], 55)


if __name__ == "__main__":
    unittest.main()
