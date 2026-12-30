#!/usr/bin/env python3
"""剩余只读工具迁移到 ima module 后的离线测试（假 Ima，不联网、不读凭据）。

覆盖 build_mapping / simulate_rules4 / scan_kb_titles / gold_build / gold_holdout
的解析与列目录行为。

Run: python -m unittest scripts.tests.test_readonly_tools_migration -v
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
import build_mapping as bm  # noqa: E402
import simulate_rules4 as s4  # noqa: E402
import scan_kb_titles as scan  # noqa: E402
import gold_build as gb  # noqa: E402
import gold_holdout as gh  # noqa: E402
import ima  # noqa: E402
from _spec28_testutil import temp_dir  # noqa: E402


class FakeIma:
    def __init__(self, kbs=None, pages=None):
        self.kbs = kbs or []
        self.pages = pages or {}
        self.calls = []

    def knowledge_bases(self):
        return self.kbs

    def list_folder(self, kb, folder):
        self.calls.append((kb, folder))
        v = self.pages[(kb, folder)]
        if isinstance(v, Exception):
            raise v
        return v


def item(mid, title, mt=6):
    raw = {"media_id": mid, "title": title, "media_type": mt, "parent_folder_id": ""}
    return ima.Item(media_id=mid, title=title, media_type=mt, parent_folder_id="", raw=raw)


def listing(items, pages=1):
    return ima.Listing(items=tuple(items), pages=pages, total=len(items))


class BuildMappingTest(unittest.TestCase):
    def _fake(self):
        return FakeIma(kbs=[ima.Kb("11", "未分类"), ima.Kb("22", "① 甲")], pages={
            ("11", ""): listing([item("f1", "夹", 99), item("m1", "文1"), item("m2", "文2")]),
        })

    def test_resolve_and_list_filters_folders(self):
        with temp_dir() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text(json.dumps({"knowledge_base": {"kb_name": "未分类"}}), encoding="utf-8")
            fake = self._fake()
            with patch.object(bm, "CONFIG", cfg):
                self.assertEqual(bm.resolve_uncat_kb(fake), "11")
                items, err = bm.list_uncat_root(fake, "11")
            self.assertIsNone(err)
            self.assertEqual([x["media_id"] for x in items], ["m1", "m2"])
            self.assertEqual(fake.calls, [("11", "")])

    def test_missing_kb_raises(self):
        with temp_dir() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text(json.dumps({"knowledge_base": {"kb_name": "未分类"}}), encoding="utf-8")
            with patch.object(bm, "CONFIG", cfg):
                with self.assertRaises(ima.ImaError):
                    bm.resolve_uncat_kb(FakeIma(kbs=[]))

    def test_load_folders_reads_state_and_requires_env(self):
        with temp_dir() as td:
            state = Path(td) / "state.json"
            state.write_text(json.dumps({"folders": {"⑥||⑥.1": "folder_1"}},
                                        ensure_ascii=False), encoding="utf-8")
            with patch.dict("os.environ", {"IMA_STATE": str(state)}):
                self.assertEqual(bm.load_folders(), {"⑥||⑥.1": "folder_1"})
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(RuntimeError):
                bm.load_folders()


class SimulateRulesTest(unittest.TestCase):
    def test_current_items_uses_config_kb_name(self):
        with temp_dir() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text(json.dumps({"knowledge_base": {"kb_name": "未分类"}}), encoding="utf-8")
            fake = FakeIma(kbs=[ima.Kb("11", "未分类")], pages={
                ("11", ""): listing([item("f", "夹", 99), item("m1", "文")]),
            })
            with patch.object(s4, "CONFIG", cfg):
                items = s4.current_items(fake)
            self.assertEqual([x["media_id"] for x in items], ["m1"])


class ScanKbTitlesTest(unittest.TestCase):
    def test_resolve_by_prefix_and_layer_raw(self):
        fake = FakeIma(kbs=[ima.Kb("11", "① 甲"), ima.Kb("44", "④ 后端架构与基础设施")], pages={
            ("44", ""): listing([item("f1", "夹", 99)], pages=2),
        })
        self.assertEqual(scan.resolve_kb(fake, "④"), "44")
        rows, pages, err = scan.layer(fake, "44", "")
        self.assertEqual((len(rows), pages, err), (1, 2, None))
        self.assertEqual(rows[0]["media_id"], "f1")
        with self.assertRaises(ima.ImaError):
            scan.resolve_kb(fake, "⑨")

    def test_layer_error(self):
        fake = FakeIma(kbs=[], pages={("44", "f1"): ima.ImaError("boom")})
        rows, pages, err = scan.layer(fake, "44", "f1")
        self.assertEqual((rows, pages), ([], 0))
        self.assertIn("boom", err)

    def test_main_filters_titles_by_keyword(self):
        fake = FakeIma(kbs=[ima.Kb("44", "④ 后端架构与基础设施")], pages={
            ("44", ""): listing([item("f1", "Kafka", 99)]),
            ("44", "f1"): listing([item("m1", "Kafka 零拷贝"), item("m2", "其他")]),
        })
        buf = io.StringIO()
        with patch.object(scan, "Ima") as FakeCls, \
                patch.object(scan.time, "sleep", lambda s: None), redirect_stdout(buf):
            FakeCls.from_capture.return_value = fake
            scan.main(["④", "kafka", "--capture", "req.log"])
        out = buf.getvalue()
        self.assertIn("命中 1", out)
        self.assertIn("Kafka 零拷贝", out)
        FakeCls.from_capture.assert_called_once_with("req.log")


class GoldBuildTest(unittest.TestCase):
    def test_live_supplement_takes_prefix_and_skips_folders(self):
        folders = {
            "③ 机器学习与数据科学||③.1 甲": "folder_1",
            "③ 机器学习与数据科学||③.2 乙": "folder_2",
            "③ 机器学习与数据科学||③.3 丙": "folder_3",
        }
        fake = FakeIma(kbs=[ima.Kb("33", "③ 机器学习与数据科学")], pages={
            ("33", "folder_1"): listing([item("f", "子夹", 99)] + [item("m%d" % i, "长标题文章%d" % i)
                                                                  for i in range(8)]),
            ("33", "folder_2"): listing([]),
            ("33", "folder_3"): listing([item("mx", "另一篇长标题")]),
        })
        added = gb.live_supplement(fake, folders, want=(("③ 机器学习与数据科学", 3),), per_folder=6)
        mids = [x["media_id"] for x in added]
        self.assertEqual(mids[:6], ["m0", "m1", "m2", "m3", "m4", "m5"])
        self.assertIn("mx", mids)
        self.assertNotIn("f", mids)
        self.assertEqual([c[0] for c in fake.calls], ["33", "33", "33"])

    def test_load_state_requires_env(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(RuntimeError):
                gb.load_state()


class GoldHoldoutTest(unittest.TestCase):
    def test_enumerate_all_collects_items_and_errors(self):
        kbs = list(gh.KBS)
        folders = {kbs[0] + "||①.1 子": "folder_1", kbs[0] + "||①.2 子": "folder_2"}
        fake = FakeIma(kbs=[ima.Kb("k%d" % i, n) for i, n in enumerate(kbs, 1)], pages={
            ("k1", "folder_1"): listing([item("f", "夹", 99), item("m1", "文章1")]),
            ("k1", "folder_2"): ima.ImaError("boom"),
        })
        with temp_dir() as td:
            state = Path(td) / "state.json"
            state.write_text(json.dumps({"folders": folders}, ensure_ascii=False), encoding="utf-8")
            with patch.dict("os.environ", {"IMA_STATE": str(state)}):
                snap, errs = gh.enumerate_all(fake, verbose=False)
        self.assertEqual(set(snap), {"m1"})
        self.assertEqual(snap["m1"], {"kb": kbs[0], "folder": "①.1 子", "title": "文章1"})
        self.assertEqual(list(errs), [kbs[0] + "||①.2 子"])
        self.assertIn("boom", errs[kbs[0] + "||①.2 子"])

    def test_pool_uncat_live_uses_config_and_skips_folders(self):
        with temp_dir() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text(json.dumps({"knowledge_base": {"kb_name": "未分类"}}), encoding="utf-8")
            fake = FakeIma(kbs=[ima.Kb("11", "未分类")], pages={
                ("11", ""): listing([item("f", "夹", 99), item("m1", " 标题 ")]),
            })
            with patch.object(gh, "CONFIG", cfg):
                rows = gh.pool_uncat_live(fake)
        self.assertEqual(rows, [{"media_id": "m1", "title": "标题", "folder": "", "src": "uncat_live"}])

    def test_make_ima_requires_capture(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(SystemExit):
                gh.make_ima()


if __name__ == "__main__":
    unittest.main()
