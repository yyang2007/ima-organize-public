#!/usr/bin/env python3
"""微信读书认证防重犯测试：回放真实 -2012 历史失误，锁定共享入口。

- 2026-12-17：裸 session / 缺 Origin/Accept/Accept-Language 拿到假 -2012/-2041；
- 2026-12-11：只刷新 weread_session.yaml 未写回 wx.lic，空转 6.5 小时、100 条 skey_expired。

离线运行：python -m unittest scripts.tests.test_weread_auth -v
"""
import ast
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weread_auth as wa  # noqa: E402


class FakeResp:
    def __init__(self, headers=None, status_code=200, text=""):
        self.headers = headers or {}
        self.status_code = status_code
        self.text = text


class HeaderContractTest(unittest.TestCase):
    def test_complete_headers_match_runbook_step1(self):
        h = wa.weread_headers()
        self.assertEqual(set(wa.REQUIRED_HEADERS), set(h))
        self.assertEqual(h["Origin"], "https://weread.qq.com")
        self.assertEqual(h["Referer"], "https://weread.qq.com/")
        self.assertNotIn("userVid", h)
        self.assertTrue(wa.assert_complete_headers(h))

    def test_bare_headers_fail_with_actionable_message(self):
        # 2026-12-17 真实失误形态：仅 User-Agent + Referer
        bare = {"User-Agent": "Mozilla/5.0", "Referer": "https://weread.qq.com/"}
        with self.assertRaises(ValueError) as ctx:
            wa.assert_complete_headers(bare)
        msg = str(ctx.exception)
        self.assertIn("WEREAD_INCOMPLETE_HEADERS", msg)
        self.assertIn("weread_auth.weread_headers", msg)
        for missing in ("Accept", "Accept-Language", "Origin"):
            self.assertIn(missing, msg)

    def test_cover_refresh_replays_2017_bare_header_regression(self):
        # 服务端对缺完整头的请求返回 -2012/-2041（手册 §3 12-17 案例）
        def fake_get(url, params=None, headers=None, cookies=None, timeout=None):
            if not all(headers.get(k) for k in wa.REQUIRED_HEADERS):
                return FakeResp(status_code=200, text='{"errCode":-2012,"errMsg":"登录超时"}')
            return FakeResp(headers={"set-cookie": "wr_skey=NEW_SKEY; path=/"})

        got = wa.cover_refresh_skey("wr_skey=OLD_SKEY; wr_vid=1", get=fake_get)
        self.assertEqual(got, ("NEW_SKEY", "OLD_SKEY", 200))


class DualSourceTest(unittest.TestCase):
    def _fixtures(self, d):
        session = d / "weread_session.yaml"
        lic = d / "wx.lic"
        session.write_text(
            "cookies:\n  wr_skey: OLD_SESSION\n  wr_vid: '1'\n", encoding="utf-8")
        lic.write_text(
            "weread_data:\n  accounts:\n  - cookie: 'wr_skey=OLD_LIC; wr_vid=1'\n    vid: '1'\n",
            encoding="utf-8")
        return session, lic

    def test_sync_replays_2011_single_source_mismatch(self):
        # 2026-12-11 真实失误：session 已刷新、wx.lic 仍为旧 skey
        with tempfile.TemporaryDirectory() as td:
            session, lic = self._fixtures(Path(td))
            before = wa.dual_source_skey_state(session, lic)
            self.assertFalse(before["consistent"])
            self.assertEqual((before["session"], before["lic"]), ("OLD_SESSION", "OLD_LIC"))
            after = wa.sync_dual_source_skey("NEW_SKEY", session, lic)
            self.assertTrue(after["consistent"])
            self.assertEqual((after["session"], after["lic"]), ("NEW_SKEY", "NEW_SKEY"))

    def test_replace_skey_preserves_other_cookies(self):
        self.assertEqual(
            wa.replace_skey("wr_vid=1; wr_skey=OLD; foo=bar", "NEW"),
            "wr_vid=1; wr_skey=NEW; foo=bar")


class ActiveEntryGuardTest(unittest.TestCase):
    def test_refresh_entry_delegates_to_shared_auth(self):
        # 防止再次在活跃入口复制裸请求头或只写单一凭据源
        path = ROOT / "scripts/monitor/refresh_skey.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = [n.module for n in ast.walk(tree)
                   if isinstance(n, ast.ImportFrom) and n.module]
        imports += [a.name for n in ast.walk(tree)
                    if isinstance(n, ast.Import) for a in n.names]
        self.assertIn("weread_auth", imports,
                      "refresh_skey.py 必须复用 weread_auth，禁止复制裸请求头/单源写回")
        direct_get = [n for n in ast.walk(tree)
                      if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                      and n.func.attr == "get" and isinstance(n.func.value, ast.Name)
                      and n.func.value.id == "requests"]
        self.assertEqual(direct_get, [],
                         "refresh_skey.py 不得直接 requests.get，须经 weread_auth.cover_refresh_skey")


class SharedHttpGetTest(unittest.TestCase):
    def test_weread_get_is_shared_entry_with_complete_headers_cookie_timeout(self):
        calls = {}

        def fake_get(url, params=None, headers=None, timeout=None, cookies=None):
            calls.update({"url": url, "params": params, "headers": headers,
                          "timeout": timeout, "cookies": cookies})
            return FakeResp(text='{"ok": 1}')

        resp = wa.weread_get("/web/shelf/sync", params={"userVid": ""},
                             cookie="wr_skey=REDACTED; wr_vid=1",
                             timeout=(3, 9), get=fake_get)
        self.assertEqual(resp.text, '{"ok": 1}')
        self.assertEqual(calls["url"], wa.BASE_URL + "/web/shelf/sync")
        self.assertEqual(calls["params"], {"userVid": ""})
        self.assertEqual(calls["timeout"], (3, 9))
        self.assertTrue(wa.assert_complete_headers(calls["headers"]))
        self.assertEqual(calls["headers"]["Cookie"], "wr_skey=REDACTED; wr_vid=1")
        self.assertEqual(wa.DEFAULT_TIMEOUT, (8, 30))

    def test_weread_get_default_timeout_and_error_mapping(self):
        seen = {}

        def fake_get(url, params=None, headers=None, timeout=None, cookies=None):
            seen["timeout"] = timeout
            return FakeResp()

        wa.weread_get("/api/mp/cover", get=fake_get)
        self.assertEqual(seen["timeout"], wa.DEFAULT_TIMEOUT)

        def boom(url, params=None, headers=None, timeout=None, cookies=None):
            raise OSError("network down")

        with self.assertRaises(wa.WereadGetError) as ctx:
            wa.weread_get("/web/shelf/sync", get=boom)
        self.assertEqual(ctx.exception.reason_code, "WEREAD_HTTP_OSError")
        self.assertEqual(ctx.exception.cause_type, "OSError")
        self.assertIn("WEREAD_HTTP_OSError", str(ctx.exception))

    def test_active_weread_tools_never_call_requests_directly(self):
        # main 上所有 weread_* 工具必须经 weread_auth.weread_get，唯一直接 requests.get 在 weread_auth
        tools = sorted((ROOT / "scripts" / "tools").glob("weread_*.py"))
        self.assertGreater(len(tools), 1)
        for tool in tools:
            if tool.name == "weread_auth.py":
                continue
            tree = ast.parse(tool.read_text(encoding="utf-8"))
            direct = [n for n in ast.walk(tree)
                      if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                      and n.func.attr == "get" and isinstance(n.func.value, ast.Name)
                      and n.func.value.id == "requests"]
            self.assertEqual(direct, [],
                             tool.name + " 必须经 weread_auth.weread_get，不得直接 requests.get")


if __name__ == "__main__":
    unittest.main()
