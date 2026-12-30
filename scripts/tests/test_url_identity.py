#!/usr/bin/env python3
"""url_identity 外部行为测试（retro #5）。

Run: python -m unittest scripts.tests.test_url_identity -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import url_identity as ui  # noqa: E402


class TestClassifyKey(unittest.TestCase):
    def test_long_triple(self):
        kind, d = ui.classify_key("https://mp.weixin.qq.com/s?__biz=Biz==&mid=123&idx=1&sn=abc")
        self.assertEqual(kind, ui.LONG_TRIPLE)
        self.assertEqual(d["triple"], "Biz==|123|1")

    def test_host_case_folded(self):
        kind, d = ui.classify_key("https://MP.Weixin.QQ.com/s?__biz=Biz==&mid=1&idx=2&sn=x")
        self.assertEqual(kind, ui.LONG_TRIPLE)
        self.assertEqual(d["triple"], "Biz==|1|2")

    def test_mp_short_token(self):
        kind, d = ui.classify_key("https://mp.weixin.qq.com/s/AbC123_-xyz")
        self.assertEqual(kind, ui.MP_SHORT)
        self.assertEqual(d["token"], "AbC123_-xyz")
        self.assertEqual(d["canonical"], "https://mp.weixin.qq.com/s/AbC123_-xyz")

    def test_weread_review(self):
        kind, d = ui.classify_key("https://weread.qq.com/web/mp/content?reviewId=MP_WXS_1_WRabc")
        self.assertEqual(kind, ui.WEREAD_REVIEW)
        self.assertEqual(d["review_id"], "MP_WXS_1_WRabc")

    def test_file_local(self):
        kind, d = ui.classify_key("file://D:/data/a.md")
        self.assertEqual(kind, ui.FILE_LOCAL)
        self.assertEqual(d["raw"], "file://D:/data/a.md")

    def test_empty_and_garbage(self):
        self.assertEqual(ui.classify_key("")[0], ui.OTHER)
        self.assertEqual(ui.classify_key("not a url")[0], ui.OTHER)
        self.assertEqual(ui.identity_of(""), ("", ""))

    def test_long_triple_wins_over_review(self):
        # 同时带 __biz 与 reviewId 时按长链三元组归类（权威身份优先）。
        key = "https://mp.weixin.qq.com/s?__biz=Biz==&mid=1&idx=1&sn=x&reviewId=R1"
        self.assertEqual(ui.classify_key(key)[0], ui.LONG_TRIPLE)


class TestIdentityOf(unittest.TestCase):
    def test_schemes(self):
        self.assertEqual(ui.identity_of("https://mp.weixin.qq.com/s?__biz=B&mid=1&idx=2&sn=x")[0], "triple")
        self.assertEqual(ui.identity_of("https://mp.weixin.qq.com/s/TOKEN")[0], "canonical")
        self.assertEqual(ui.identity_of("https://weread.qq.com/x?reviewId=R")[0], "review")
        self.assertEqual(ui.identity_of("file://D:/x.md")[0], "file")

    def test_canonical_short_is_stable(self):
        a = ui.identity_of("https://mp.weixin.qq.com/s/TOKEN")
        b = ui.identity_of("https://MP.weixin.qq.com/s/TOKEN#frag")
        self.assertEqual(a, b)


class TestIndexes(unittest.TestCase):
    def test_build_identity_index(self):
        idx = ui.build_identity_index([
            "https://mp.weixin.qq.com/s?__biz=B&mid=1&idx=2&sn=x",
            "https://mp.weixin.qq.com/s/TOKEN",
            "https://mp.weixin.qq.com/s/TOKEN",
            "file://D:/x.md",
        ])
        self.assertEqual(idx["triple"]["B|1|2"], 1)
        self.assertEqual(idx["canonical"]["https://mp.weixin.qq.com/s/TOKEN"], 2)
        self.assertEqual(idx["file"]["file://D:/x.md"], 1)

    def test_classify_counts(self):
        counts = ui.classify_counts([
            "https://mp.weixin.qq.com/s?__biz=B&mid=1&idx=2&sn=x",
            "https://mp.weixin.qq.com/s/TOKEN",
            "file://D:/x.md",
            "",
        ])
        self.assertEqual(counts[ui.LONG_TRIPLE], 1)
        self.assertEqual(counts[ui.MP_SHORT], 1)
        self.assertEqual(counts[ui.FILE_LOCAL], 1)
        self.assertEqual(counts[ui.OTHER], 1)


class TestSelfTest(unittest.TestCase):
    def test_builtin_self_test_passes(self):
        self.assertEqual(ui.self_test(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
