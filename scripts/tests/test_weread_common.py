#!/usr/bin/env python3
"""共享 helper（spec #46 code review S2）离线契约测试。

锁定跨脚本复制已收口到 weread_common：
- JSON/JSONL 读取与原子落盘；
- feeds 清单读取；
- 排除名单过滤；
- dry-run 网关工厂包装；
- 三个 weread_* 生产脚本均复用共享模块且不再各自复制实现。
"""
import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weread_common as wc  # noqa: E402

TOOLS = ROOT / "scripts" / "tools"


class WereadCommonTest(unittest.TestCase):
    def test_read_json_missing_default_and_corrupt_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            self.assertEqual(wc.read_json(d / "missing.json", {"d": 1}), {"d": 1})
            good = d / "good.json"
            good.write_text(json.dumps({"a": 1}), encoding="utf-8")
            self.assertEqual(wc.read_json(good, {}), {"a": 1})
            bad = d / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                wc.read_json(bad, {})
            self.assertIn("JSON_UNREADABLE", str(ctx.exception))

    def test_atomic_write_json_and_jsonl_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "nested"
            jp = wc.atomic_write_json(d / "x.json", {"b": [1, 2]})
            self.assertEqual(json.loads(jp.read_text(encoding="utf-8")), {"b": [1, 2]})
            self.assertFalse(list(d.glob("*.tmp")))
            lp = wc.atomic_write_jsonl(d / "x.jsonl", [{"a": 1}, {"a": 2}])
            self.assertEqual(wc.read_jsonl(lp), [{"a": 1}, {"a": 2}])
            self.assertEqual(wc.read_jsonl(d / "missing.jsonl"), [])

    def test_read_feeds_accepts_list_json_and_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            self.assertEqual(wc.read_feeds(["a", "b"]), ["a", "b"])
            self.assertEqual(wc.read_feeds(None), [])
            jf = d / "feeds.json"
            jf.write_text(json.dumps(["MP_WXS_1", "MP_WXS_2"]), encoding="utf-8")
            self.assertEqual(wc.read_feeds(jf), ["MP_WXS_1", "MP_WXS_2"])
            tf = d / "feeds.txt"
            tf.write_text("MP_WXS_1\n\nMP_WXS_2\n", encoding="utf-8")
            self.assertEqual(wc.read_feeds(tf), ["MP_WXS_1", "MP_WXS_2"])
            self.assertEqual(wc.read_feeds(d / "missing.json"), [])

    def test_exclude_config_and_split_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no.json"
            self.assertEqual(wc.load_exclude_config(missing), {"exclude": []})
            cfg = Path(tmp) / "excl.json"
            cfg.write_text(json.dumps({"exclude": ["MP_WXS_2", {"name": "B"}]}),
                           encoding="utf-8")
            excl = wc.load_exclude_config(cfg)
            kept, excluded = wc.split_excluded(
                [{"mp_id": "MP_WXS_1", "mp_name": "A"},
                 {"mp_id": "MP_WXS_2", "mp_name": "A2"},
                 {"mp_id": "MP_WXS_3", "mp_name": "B"}], excl)
            self.assertEqual([x["mp_id"] for x in kept], ["MP_WXS_1"])
            self.assertEqual([x["mp_id"] for x in excluded], ["MP_WXS_2", "MP_WXS_3"])
            self.assertTrue(all(x["reason"] == "EXCLUDE_LIST_MATCH" for x in excluded))

    def test_dry_gateway_factory_wraps_and_marks_dry_run(self):
        made = []

        class FakeGateway:
            def __init__(self):
                self.dry_run = False
                made.append(self)

        wrapped = wc.dry_gateway_factory(lambda *a, **kw: FakeGateway())
        g = wrapped()
        self.assertIs(g, made[0])
        self.assertTrue(g.dry_run)

    def test_reconcile_and_check_helpers(self):
        self.assertTrue(wc.output_has_fail_markers("FAIL=1"))
        self.assertTrue(wc.output_has_fail_markers("[FAIL] INJECTED"))
        self.assertFalse(wc.output_has_fail_markers("FAIL=0 WARN=2\n[PASS] ok"))
        self.assertTrue(wc.output_is_unverified("[SKIP] PW_CORE\n"))
        self.assertTrue(wc.output_is_unverified("UNVERIFIED=true\n"))
        self.assertFalse(wc.output_is_unverified("FAIL=0 WARN=0\n"))

    def test_callers_reuse_shared_helpers_instead_of_local_copies(self):
        for rel in ("weread_stage0.py", "weread_slice_runner.py", "weread_reconcile.py"):
            src = (TOOLS / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)
            imports = [a.name for n in ast.walk(tree)
                       if isinstance(n, ast.Import) for a in n.names]
            self.assertIn("weread_common", imports, rel)
            for forbidden in ("def _atomic_write_json", "def _read_feeds_json",
                              "def _read_jsonl", "def dry_gateway_factory"):
                self.assertNotIn(forbidden, src, f"{rel} 仍保留重复 helper: {forbidden}")


if __name__ == "__main__":
    unittest.main()
