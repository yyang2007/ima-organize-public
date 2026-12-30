#!/usr/bin/env python3
"""state_view 迁移到 ima module 后的离线测试（假 Ima，不联网、不读凭据）。

Run: python -m unittest scripts.tests.test_state_view -v
"""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import state_view  # noqa: E402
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


def node(mid, title, mt=6):
    raw = {"media_id": mid, "title": title, "media_type": mt, "parent_folder_id": ""}
    return ima.Item(media_id=mid, title=title, media_type=mt, parent_folder_id="", raw=raw)


class StateViewTest(unittest.TestCase):
    def _run(self, fake, td, state):
        d = Path(td)
        cfg = d / "config.json"
        cfg.write_text(json.dumps({"knowledge_base": {"kb_name": "未分类"}}, ensure_ascii=False),
                       encoding="utf-8")
        mon = d / "monitor.json"
        mon.write_text(json.dumps({"imported": {"u1": {"title": "文章A", "date": "2026-12-20T00:00:00Z"}},
                                   "fingerprints": {}, "runs": []}), encoding="utf-8")
        out = d / "report.json"
        with patch.object(state_view, "CONFIG", cfg), patch.object(state_view, "STATE_MONITOR", mon), \
                patch.object(state_view, "Ima") as FakeCls, \
                patch.object(state_view.bm, "load_rules",
                             return_value={"bad_titles": [], "min_age_seconds": 900,
                                           "unknown_time_policy": "keep"}), \
                patch.object(state_view.bm, "import_time_index", return_value={}), \
                patch.object(state_view.bm, "progress_time_index", return_value={}), \
                patch.dict("os.environ", {"IMA_STATE": str(state), "IMA_CAPTURE": str(d / "req.log")}):
            FakeCls.from_capture.return_value = fake
            state_view.main(["--out", str(out), "--run-dir", str(d)])
        return json.loads(out.read_text(encoding="utf-8")), FakeCls

    def test_report_excludes_folders_and_uses_internal_kb_id(self):
        with temp_dir() as td:
            d = Path(td)
            state = d / "state.json"
            state.write_text(json.dumps({"kbs": {"① 甲": "ima_kb_A"}, "folders": {"f": 1},
                                         "moved_ids": ["a", "b"], "failed_ids": ["x"],
                                         "poison_ids": [], "daily_used": 3, "date": "2026-12-25"}),
                             encoding="utf-8")
            fake = FakeIma(kbs=[ima.Kb("11", "未分类")], pages={
                ("11", ""): ima.Listing(items=(node("f1", "子夹", 99), node("m1", "文章A"),
                                               node("m2", "http://example.com/x")),
                                        pages=1, total=3),
            })
            rep, FakeCls = self._run(fake, td, state)
            self.assertEqual(fake.calls, [("11", "")])
            self.assertEqual(rep["uncat_kb"], "11")
            self.assertIsNone(rep["err"])
            self.assertEqual(rep["未分类库三类分布"],
                             {"总数": 2, "已解析可搬": 1, "未解析": 1,
                              "解析中_未满观察窗口": 0, "时间未知": 1})
            self.assertEqual(rep["归位事实源"]["path"], str(state))
            self.assertEqual(rep["归位事实源"]["moved_ids"], 2)
            self.assertEqual(rep["采集事实源"]["imported"], 1)
            self.assertFalse(rep["完成判定_Q2"]["未分类库根目录平铺0"])
            FakeCls.from_capture.assert_called_once_with(str(d / "req.log"))

    def test_list_error_is_reported_not_raised(self):
        with temp_dir() as td:
            d = Path(td)
            state = d / "state.json"
            state.write_text(json.dumps({}), encoding="utf-8")
            fake = FakeIma(kbs=[ima.Kb("11", "未分类")],
                           pages={("11", ""): ima.ImaError("boom", code=500, http=200)})
            rep, _ = self._run(fake, td, state)
            self.assertIn("boom", rep["err"])
            self.assertEqual(rep["未分类库三类分布"]["总数"], 0)
            self.assertTrue(rep["完成判定_Q2"]["未分类库根目录平铺0"])

    def test_missing_state_raises(self):
        with temp_dir() as td:
            fake = FakeIma(kbs=[ima.Kb("11", "未分类")])
            with patch.object(state_view, "Ima") as FakeCls, \
                    patch.dict("os.environ", {"IMA_CAPTURE": "req.log"}, clear=True):
                FakeCls.from_capture.return_value = fake
                with self.assertRaises(RuntimeError):
                    state_view.main(["--capture", "req.log"])

    def test_missing_capture_exits(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(SystemExit):
                state_view.main([])


if __name__ == "__main__":
    unittest.main()
