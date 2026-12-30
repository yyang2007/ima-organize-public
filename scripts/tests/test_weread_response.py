#!/usr/bin/env python3
"""weread_response 响应分类与冷却策略离线单测（不联网）。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weread_response as wr  # noqa: E402


class ScopeAndClassifyTest(unittest.TestCase):
    def test_scope_for_known_and_unknown_endpoints(self):
        self.assertEqual(wr.scope_for("/web/shelf/sync"), wr.SCOPE_SHELF)
        self.assertEqual(wr.scope_for("/web/mp/content"), wr.SCOPE_CONTENT)
        self.assertEqual(wr.scope_for("https://weread.qq.com/web/mp/articles?bookId=1"),
                         wr.SCOPE_ARTICLES)
        with self.assertRaises(ValueError):
            wr.scope_for("/web/unknown/api")

    def test_2012_semantics_split_by_scope(self):
        """同一 -2012：shelf 是 skey 过期，content/articles 是接口限流。"""
        login_timeout = '{"errCode":-2012,"errMsg":"登录超时","errLog":"x","info":""}'
        rate_payload = '{"errCode":-2012,"errMsg":"-2012"}'
        self.assertEqual(wr.classify(login_timeout, "/web/shelf/sync")["outcome"],
                         wr.OUTCOME_SKEY_EXPIRED)
        self.assertEqual(wr.classify(rate_payload, "/web/mp/content")["outcome"],
                         wr.OUTCOME_RATE_LIMITED)
        self.assertEqual(wr.classify(rate_payload, "/web/mp/articles")["outcome"],
                         wr.OUTCOME_RATE_LIMITED)
        self.assertEqual(wr.classify(rate_payload, "/web/mp/content")["code"], "-2012")

    def test_login_timeout_on_target_endpoint_is_credential_not_rate_limit(self):
        """12-29 实证：skey 过期时 articles 与 shelf 同样返回 errMsg=登录超时。"""
        text = '{"errCode":-2012,"errMsg":"登录超时","errLog":"CFgo4n8","info":""}'
        for endpoint in ("/web/mp/content", "/web/mp/articles"):
            res = wr.classify(text, endpoint)
            self.assertEqual(res["outcome"], wr.OUTCOME_SKEY_EXPIRED, endpoint)
            self.assertEqual(res["code"], "-2012")

    def test_shelf_ok_marker(self):
        res = wr.classify('{"pureBookCount":93,"books":[]}', "/web/shelf/sync")
        self.assertEqual(res["outcome"], wr.OUTCOME_OK)
        self.assertEqual(wr.classify('{"errCode":-9999}', "/web/shelf/sync")["outcome"],
                         wr.OUTCOME_UNKNOWN)

    def test_rate_limit_codes_all_recognized(self):
        for code in ("-2012", "-2041", "-2957"):
            res = wr.classify('{"errCode":%s,"errMsg":"x"}' % code, "/web/mp/content")
            self.assertEqual(res["outcome"], wr.OUTCOME_RATE_LIMITED)
            self.assertEqual(res["code"], code)

    def test_prefix_scan_when_not_json(self):
        self.assertEqual(wr.classify("oops -2041 here", "/web/mp/articles")["outcome"],
                         wr.OUTCOME_RATE_LIMITED)
        # 超过前缀窗口的码不误判（正文里出现数字串）
        body = "正文" * 3000 + "-2041"
        self.assertEqual(wr.classify(body, "/web/mp/content")["outcome"], wr.OUTCOME_OK)

    def test_verify_page_and_payload_error(self):
        page = "<html>请完成验证后继续访问</html>"
        self.assertEqual(wr.classify(page, "/web/mp/content")["outcome"],
                         wr.OUTCOME_VERIFY_PAGE)
        param = "参数错误" + "x" * 4000
        self.assertEqual(wr.classify(param, "/web/mp/content")["outcome"],
                         wr.OUTCOME_PAYLOAD_ERROR)
        ok_html = "<html><body>" + "公开正文" * 300 + "</body></html>"
        self.assertEqual(wr.classify(ok_html, "/web/mp/content")["outcome"], wr.OUTCOME_OK)

    def test_unknown_negative_code(self):
        res = wr.classify('{"errCode":-9999}', "/web/mp/content")
        self.assertEqual(res["outcome"], wr.OUTCOME_UNKNOWN)
        self.assertEqual(res["code"], "-9999")


class PolicyTest(unittest.TestCase):
    def test_rate_limited_policy_per_scope(self):
        content = wr.policy(wr.classify('{"errCode":-2041}', "/web/mp/content"), "content")
        self.assertEqual(content["action"], wr.ACTION_COOLDOWN)
        self.assertEqual(content["seconds"], 8 * 3600)
        self.assertEqual(content["reason"], "WEREAD_RATE_LIMIT_2041")
        articles = wr.policy(wr.classify('{"errCode":-2041}', "/web/mp/articles"), "articles")
        self.assertEqual(articles["seconds"], 6 * 3600)
        self.assertEqual(articles["action"], wr.ACTION_COOLDOWN)

    def test_skey_expired_policy_is_refresh_not_cooldown(self):
        pol = wr.policy(wr.OUTCOME_SKEY_EXPIRED, "content")
        self.assertEqual(pol["action"], wr.ACTION_REFRESH)
        self.assertEqual(pol["seconds"], 0.0)

    def test_verify_page_backoff_and_ok_none(self):
        self.assertEqual(wr.policy(wr.OUTCOME_VERIFY_PAGE, "content")["seconds"],
                         float(wr.VERIFY_BACKOFF_SEC))
        self.assertEqual(wr.policy(wr.OUTCOME_OK, "content")["action"], wr.ACTION_NONE)


if __name__ == "__main__":
    unittest.main()
