#!/usr/bin/env python3
"""tests for scripts/tools/check_ima_duplicates.py（只读检查，临时夹具）。"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "tools" / "check_ima_duplicates.py"


def write_jsonl(path, rows):
    Path(path).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                          encoding="utf-8")


def row(mid, biz="MzA1MjM0", m="2247480001", idx="1", sn="aaa111", title="t"):
    return {"media_id": mid, "title": title,
            "quad": {"__biz": biz, "mid": m, "idx": idx, "sn": sn}}


class CheckImaDuplicatesTest(unittest.TestCase):
    def run_cli(self, inv_rows, key_rows, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            inv, keys = tmp / "inv.jsonl", tmp / "keys.jsonl"
            write_jsonl(inv, inv_rows)
            write_jsonl(keys, key_rows)
            p = subprocess.run([sys.executable, str(SCRIPT), "--inventory", str(inv),
                                "--keys", str(keys), *extra],
                               capture_output=True, text=True, encoding="utf-8")
            return p.returncode, json.loads(p.stdout)

    def test_clean(self):
        code, out = self.run_cli([row("a")], [row("a")])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["duplicate_groups"], 0)
        self.assertTrue(out["ok"])

    def test_dup_detected(self):
        code, out = self.run_cli([row("a"), row("b")], [row("a"), row("b")])
        self.assertEqual(code, 1, out)
        self.assertEqual(out["duplicate_groups"], 1)
        self.assertEqual(out["extra_rows"], 1)
        self.assertIn("IMA_DUPLICATE_GROUPS", out["reason_codes"])

    def test_dropped_media_id_ignored_and_threshold(self):
        # b 已不在 inventory：不参与重复统计
        code, out = self.run_cli([row("a")], [row("a"), row("b")])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["duplicate_groups"], 0)
        code2, out2 = self.run_cli([row("a"), row("b")], [row("a"), row("b")],
                                   "--max-groups", "1")
        self.assertEqual(code2, 0, out2)

    def test_missing_or_empty_keys_fail_closed(self):
        code, out = self.run_cli([row("a")], [])
        self.assertEqual(code, 2, out)
        self.assertFalse(out["ok"])
        self.assertIn("IMA_DUPLICATE_INPUT_MISSING", out["reason_codes"])

    def test_no_quad_rows_skipped(self):
        code, out = self.run_cli([{"media_id": "a"}, {"media_id": "b"}],
                                 [{"media_id": "a", "quad": None},
                                  {"media_id": "b", "quad": {"__biz": "B", "mid": "", "idx": "1"}}])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["checked_rows"], 0)


if __name__ == "__main__":
    unittest.main()
