#!/usr/bin/env python3
"""check_root_flat 迁移到 ima module 后的离线测试（假 Ima，不联网、不读凭据）。

Run: python -m unittest scripts.tests.test_check_root_flat -v
"""
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_root_flat as crf  # noqa: E402
import ima  # noqa: E402
from _spec28_testutil import temp_dir  # noqa: E402


class FakeIma:
    def __init__(self, kbs=None, pages=None):
        self.kbs = kbs or []
        self.pages = pages or {}
        self.calls = []

    def knowledge_bases(self):
        return self.kbs

    def list_folder(self, kb, folder_id):
        self.calls.append((kb, folder_id))
        v = self.pages[(kb, folder_id)]
        if isinstance(v, Exception):
            raise v
        return v


def item(mid, title, mt):
    return ima.Item(media_id=mid, title=title, media_type=mt, parent_folder_id="")


def listing(items, pages=1, total=None):
    return ima.Listing(items=tuple(items), pages=pages, total=total)


class TargetsTest(unittest.TestCase):
    def _env(self, td, state_doc):
        d = Path(td)
        state = d / "state.json"
        state.write_text(json.dumps(state_doc, ensure_ascii=False), encoding="utf-8")
        return state

    def test_orders_by_archive_rank_and_resolves_internal_ids(self):
        with temp_dir() as td:
            state = self._env(td, {"kbs": {"⑤ 戊": "old", "① 甲": "old", "④ 丁": "old"}})
            fake = FakeIma(kbs=[ima.Kb("11", "① 甲"), ima.Kb("22", "④ 丁"),
                                ima.Kb("33", "⑤ 戊"), ima.Kb("44", "未分类")])
            with patch.dict("os.environ", {"IMA_STATE": str(state)}):
                self.assertEqual(crf.targets(fake), {"① 甲": "11", "④ 丁": "22", "⑤ 戊": "33"})

    def test_missing_state_raises(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(RuntimeError):
                crf.targets(FakeIma())

    def test_missing_kb_raises(self):
        with temp_dir() as td:
            state = self._env(td, {"kbs": {"① 甲": "old"}})
            with patch.dict("os.environ", {"IMA_STATE": str(state)}):
                with self.assertRaises(ima.ImaError):
                    crf.targets(FakeIma(kbs=[ima.Kb("44", "未分类")]))


class CountTest(unittest.TestCase):
    def test_counts_folders_and_flat_with_sample_cap(self):
        items = [item("f%d" % i, "夹%d" % i, 99) for i in range(2)]
        items += [item("m%d" % i, "条%d" % i, 6) for i in range(7)]
        fake = FakeIma(pages={("kb1", ""): listing(items, pages=4, total=9)})
        r = crf.count(fake, "kb1")
        self.assertEqual(fake.calls, [("kb1", "")])
        self.assertEqual((r["flat"], r["folders"], r["pages"]), (7, 2, 4))
        self.assertIsNone(r["err"])
        self.assertEqual(len(r["samples"]), 5)
        self.assertEqual(r["samples"][0], {"media_id": "m0", "title": "条0"})

    def test_list_error_is_reported_not_raised(self):
        fake = FakeIma(pages={("kb1", ""): ima.ImaError("boom", code=500, http=200)})
        r = crf.count(fake, "kb1")
        self.assertEqual((r["flat"], r["folders"], r["pages"]), (0, 0, 0))
        self.assertIn("boom", r["err"])


class AuditTest(unittest.TestCase):
    def _setup(self, td):
        d = Path(td)
        state = d / "state.json"
        state.write_text(json.dumps({"kbs": {"① 甲": "x", "② 乙": "x"}},
                                    ensure_ascii=False), encoding="utf-8")
        cfg = d / "config.json"
        cfg.write_text(json.dumps({"knowledge_base": {"kb_name": "未分类"}},
                                  ensure_ascii=False), encoding="utf-8")
        fake = FakeIma(kbs=[ima.Kb("11", "① 甲"), ima.Kb("22", "② 乙"), ima.Kb("33", "未分类")],
                       pages={
                           ("11", ""): listing([item("f1", "夹", 99)]),
                           ("22", ""): listing([item("f2", "夹", 99), item("m1", "漏归档", 6)]),
                           ("33", ""): listing([item("m2", "在途", 6), item("m3", "在途2", 6)]),
                       })
        return state, cfg, fake

    def test_full_audit_includes_uncat_and_kb_ids(self):
        with temp_dir() as td:
            state, cfg, fake = self._setup(td)
            with patch.object(crf, "CONFIG", cfg), patch.dict("os.environ", {"IMA_STATE": str(state)}):
                res = crf.audit(pause=0, ima=fake)
            self.assertEqual(set(res["archive"]), {"① 甲", "② 乙"})
            self.assertEqual(res["archive"]["① 甲"]["kb"], "11")
            self.assertEqual(res["archive"]["① 甲"]["flat"], 0)
            self.assertEqual(res["archive"]["② 乙"]["flat"], 1)
            self.assertEqual(res["uncat"]["kb"], "33")
            self.assertEqual(res["uncat"]["flat"], 2)
            self.assertEqual(fake.calls, [("11", ""), ("22", ""), ("33", "")])

    def test_only_skips_uncat_and_filters_by_name_or_id(self):
        with temp_dir() as td:
            state, cfg, fake = self._setup(td)
            with patch.object(crf, "CONFIG", cfg), patch.dict("os.environ", {"IMA_STATE": str(state)}):
                res = crf.audit(only={"②"}, pause=0, ima=fake)
                self.assertEqual(set(res["archive"]), {"② 乙"})
                self.assertIsNone(res["uncat"])
                self.assertEqual(fake.calls, [("22", "")])
                res2 = crf.audit(only={"11"}, pause=0, ima=fake)
                self.assertEqual(set(res2["archive"]), {"① 甲"})

    def test_builds_ima_from_capture_when_not_injected(self):
        with temp_dir() as td:
            state, cfg, fake = self._setup(td)
            with patch.object(crf, "CONFIG", cfg), patch.dict("os.environ", {"IMA_STATE": str(state)}), \
                    patch.object(crf, "Ima") as FakeCls:
                FakeCls.from_capture.return_value = fake
                crf.audit(capture="req.log", pause=0)
            FakeCls.from_capture.assert_called_once_with("req.log")

    def test_missing_capture_raises(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(RuntimeError):
                crf.audit()


class MainTest(unittest.TestCase):
    def _run(self, argv, td, fake):
        d = Path(td)
        state = d / "state.json"
        state.write_text(json.dumps({"kbs": {"① 甲": "x"}}, ensure_ascii=False), encoding="utf-8")
        cfg = d / "config.json"
        cfg.write_text(json.dumps({"knowledge_base": {"kb_name": "未分类"}}), encoding="utf-8")
        out = d / "root_flat.json"
        buf = io.StringIO()
        with patch.object(crf, "CONFIG", cfg), patch.object(crf, "OUT", out), \
                patch.dict("os.environ", {"IMA_STATE": str(state)}), \
                patch.object(crf, "Ima") as FakeCls, \
                patch.object(crf.time, "sleep", lambda s: None), redirect_stdout(buf):
            FakeCls.from_capture.return_value = fake
            code = crf.main(argv)
        return code, buf.getvalue(), out

    def test_json_mode_and_exit_zero(self):
        fake = FakeIma(kbs=[ima.Kb("11", "① 甲"), ima.Kb("33", "未分类")],
                       pages={("11", ""): listing([item("f1", "夹", 99)]),
                              ("33", ""): listing([item("m1", "在途", 6)])})
        with temp_dir() as td:
            code, out, path = self._run(["--capture", "req.log", "--json"], td, fake)
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["archive"]["① 甲"]["flat"], 0)
            self.assertEqual(data["uncat"]["flat"], 1)
            self.assertFalse(path.exists())

    def test_table_mode_writes_output_and_reports_nonzero(self):
        fake = FakeIma(kbs=[ima.Kb("11", "① 甲"), ima.Kb("33", "未分类")],
                       pages={("11", ""): listing([item("m1", "散文件", 6)]),
                              ("33", ""): listing([])})
        with temp_dir() as td:
            code, out, path = self._run(["--capture", "req.log"], td, fake)
            self.assertEqual(code, 1)
            self.assertIn("非零归档库：① 甲=1", out)
            self.assertIn("SAVED", out)
            self.assertTrue(path.exists())
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["archive"]["① 甲"]["flat"], 1)

    def test_error_exit_code_two(self):
        fake = FakeIma(kbs=[ima.Kb("11", "① 甲"), ima.Kb("33", "未分类")],
                       pages={("11", ""): ima.ImaError("boom"), ("33", ""): listing([])})
        with temp_dir() as td:
            code, _, _ = self._run(["--capture", "req.log", "--json"], td, fake)
            self.assertEqual(code, 2)

    def test_requires_capture(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(SystemExit):
                crf.main([])


if __name__ == "__main__":
    unittest.main()
