#!/usr/bin/env python3
"""weread_new_accounts 离线测试：书架新号发现、只增不删与完整 reviewId 解析。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/tools"))
import weread_new_accounts as wna  # noqa: E402


class ShelfParseTest(unittest.TestCase):
    def test_only_mp_wxs_books_are_kept(self):
        books = [
            {"bookId": "MP_WXS_1", "title": "甲号"},
            {"bookId": "978711111", "title": "某本书"},
            {"bookId": "MP_WXS_2", "title": "乙号"},
            {"title": "缺 id"},
            None,
        ]
        self.assertEqual(wna.parse_shelf_books(books),
                         {"MP_WXS_1": "甲号", "MP_WXS_2": "乙号"})

    def test_empty_or_none(self):
        self.assertEqual(wna.parse_shelf_books(None), {})
        self.assertEqual(wna.parse_shelf_books([]), {})


class DiffAccountsTest(unittest.TestCase):
    def test_new_accounts_and_config_only_are_disjoint(self):
        shelf = {"MP_WXS_1": "甲号", "MP_WXS_2": "乙号", "MP_WXS_3": "丙号"}
        new, config_only = wna.diff_accounts(shelf, {"MP_WXS_1", "MP_WXS_2"}, {"甲号"})
        self.assertEqual(new, [{"mp_id": "MP_WXS_3", "mp_name": "丙号", "in_config": False}])
        self.assertEqual(config_only, [{"mp_id": "MP_WXS_2", "mp_name": "乙号"}])

    def test_never_deletes_accounts_absent_from_shelf(self):
        # 书架里少了一个旧号，不应产生任何删除指令
        new, config_only = wna.diff_accounts({"MP_WXS_1": "甲号"},
                                             {"MP_WXS_1", "MP_WXS_2"}, {"甲号", "乙号"})
        self.assertEqual(new, [])
        self.assertEqual(config_only, [])


class ReviewIdTest(unittest.TestCase):
    def test_aid_map_preferred_over_baseline(self):
        aid_map = wna.aid_index_from_rows([
            {"mp_id": "MP_WXS_9", "articles": [{"aid": "MP_WXS_9_WR_FULL", "title": "甲"}]}
        ])
        self.assertEqual(wna.resolve_review_id("MP_WXS_9", "甲", aid_map,
                                               {"甲": "MP_WXS_9_WR_BASE"}),
                         "MP_WXS_9_WR_FULL")

    def test_truncated_article_id_is_never_used(self):
        # db.db articles.id 的 _WR 后缀被截断，不能拼出可用 reviewId
        self.assertEqual(wna.resolve_review_id("MP_WXS_9", "甲", {}, {}), "")
        self.assertEqual(wna.resolve_review_id("MP_WXS_9", "甲", {},
                                               {"甲": "MP_WXS_9_WR_BASE"}), "MP_WXS_9_WR_BASE")


class CliTest(unittest.TestCase):
    def test_cli_writes_new_only(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "shelf.json").write_text(json.dumps({"books": [
                {"bookId": "MP_WXS_1", "title": "甲号"},
                {"bookId": "MP_WXS_2", "title": "乙号"}]}), encoding="utf-8")
            (d / "config.json").write_text(json.dumps({"accounts": [{"name": "甲号", "wechat_id": ""}]}),
                                           encoding="utf-8")
            (d / "feeds.txt").write_text("MP_WXS_1\n", encoding="utf-8")
            out = d / "new.json"
            rc = wna.main(["--shelf-json", str(d / "shelf.json"),
                           "--config-json", str(d / "config.json"),
                           "--feeds-json", str(d / "feeds.txt"), "--out", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["new_accounts"],
                             [{"mp_id": "MP_WXS_2", "mp_name": "乙号", "in_config": False}])
            self.assertEqual(data["config_only"], [])


if __name__ == "__main__":
    unittest.main()
