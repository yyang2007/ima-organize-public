#!/usr/bin/env python3
"""shelf-first 探测守卫单测 + 历史旧代码 RED 证明（不联网）。"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import check_all as ca  # noqa: E402
import weread_probe_guard as pg  # noqa: E402
import weread_quota_guard as qg  # noqa: E402


class Resp:
    def __init__(self, text):
        self.text = text


class ShelfFirstProbeTest(unittest.TestCase):
    def test_shelf_ok_then_target_request(self):
        calls = []

        def fake_get(path, **kw):
            calls.append(path)
            if path == "/web/shelf/sync":
                return Resp('{"pureBookCount":93}')
            return Resp('{"errCode":-2041}')

        res = pg.probe_shelf_first("cookie", "/web/mp/content", {"reviewId": "r"},
                                   get=fake_get)
        self.assertEqual(calls, ["/web/shelf/sync", "/web/mp/content"])
        self.assertEqual(res["status"], "sent")
        self.assertTrue(res["request_sent"])
        self.assertTrue(res["shelf_ok"])
        self.assertEqual(res["text"], '{"errCode":-2041}')

    def test_skey_expired_refreshes_and_never_touches_target(self):
        calls = []
        refreshed = []

        def fake_get(path, **kw):
            calls.append(path)
            return Resp('{"errCode":-2012,"errMsg":"登录超时"}')

        res = pg.probe_shelf_first("cookie", "/web/mp/content", {"reviewId": "r"},
                                   get=fake_get,
                                   refresh_fn=lambda: refreshed.append(1) or {"ok": True})
        self.assertEqual(calls, ["/web/shelf/sync"])
        self.assertEqual(refreshed, [1])
        self.assertEqual(res["status"], "skey_expired_refreshed")
        self.assertFalse(res["request_sent"])
        self.assertTrue(res["skey_expired"])

    def test_shelf_unavailable_skips_target(self):
        calls = []

        def fake_get(path, **kw):
            calls.append(path)
            return Resp('{"errCode":-9999}')

        res = pg.probe_shelf_first("cookie", "/web/mp/articles", {"bookId": "b"},
                                   get=fake_get)
        self.assertEqual(calls, ["/web/shelf/sync"])
        self.assertEqual(res["status"], "shelf_unavailable")
        self.assertFalse(res["request_sent"])

    def test_refresh_failure_reported_without_target(self):
        calls = []

        def fake_get(path, **kw):
            calls.append(path)
            return Resp('{"errCode":-2012,"errMsg":"登录超时"}')

        res = pg.probe_shelf_first("cookie", "/web/mp/content", {}, get=fake_get,
                                   refresh_fn=lambda: {"ok": False})
        self.assertEqual(calls, ["/web/shelf/sync"])
        self.assertEqual(res["status"], "skey_expired_refresh_failed")
        self.assertFalse(res["request_sent"])


class ShelfFirstLintTest(unittest.TestCase):
    """证明 lint 会在 2026-12-29 11:51 的真实旧代码上失败。"""

    OLD_PROBE_VERIFICATION = '''\
def fetch_once(guard, cookie, review_id):
    return guard.get("/web/mp/content", params={"reviewId": review_id}, cookie=cookie)

def probe_verification(guard, cookie, sample):
    res = fetch_once(guard, cookie, sample["review_id"])
    if res["status"] == "ok":
        return True, "probe_ok"
    return False, "probe_%s" % res["status"]
'''

    def test_lint_fails_on_real_11_51_old_probe_verification(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p = root / "plan_b_md_backfill.py"
            p.write_text(self.OLD_PROBE_VERIFICATION, encoding="utf-8")
            res = ca.check_shelf_first_probes(root, {
                "shelf_first": {"globs": ["plan_b_md_backfill.py"]}})
            self.assertFalse(res["ok"])
            self.assertIn("SHELF_FIRST_MISSING", res["output"])
            self.assertIn("probe_shelf_first", res["output"])

    def test_lint_fails_on_direct_target_literal_bypass(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p = root / "articles_limit_guard.py"
            p.write_text('''\
def probe_articles_guarded(get):
    probe_shelf_first("c", "/web/mp/articles")
    return get("/web/mp/articles")
''', encoding="utf-8")
            res = ca.check_shelf_first_probes(root, {
                "shelf_first": {"globs": ["articles_limit_guard.py"]}})
            self.assertFalse(res["ok"])
            self.assertIn("SHELF_FIRST_BYPASS", res["output"])

    def test_lint_fails_on_new_tool_probe_without_shelf(self):
        """CI 场景：新增 scripts/tools/probe_*.py 绕过 shelf-first 时判 FAIL。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "scripts" / "tools").mkdir(parents=True)
            p = root / "scripts" / "tools" / "probe_content_new.py"
            p.write_text('''\
def probe_content_new(get):
    return get("/web/mp/content")
''', encoding="utf-8")
            res = ca.check_shelf_first_probes(root)
            self.assertFalse(res["ok"])
            self.assertIn("SHELF_FIRST_MISSING", res["output"])
            self.assertIn("scripts/tools/probe_content_new.py", res["output"])

    def test_lint_passes_on_current_repo(self):
        res = ca.check_shelf_first_probes(ROOT)
        self.assertTrue(res["ok"], res["output"])
        self.assertIn("checked=", res["detail"])



class ArticlesGuardTest(unittest.TestCase):
    """articles 限流窗口并入 quota_guard articles scope 后的离线行为验证。"""

    def _state(self, td):
        return str(Path(td) / "quota_state.json")

    def test_window_skip_no_network_and_scope_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            state = self._state(td)
            qg.QuotaGuard(state, scope="articles").note_rate_limit("-2041", now=1000.0)
            calls = []

            def fake_get(path, **kw):
                calls.append(path)
                return Resp('{"pureBookCount":1}')

            res = pg.probe_articles_guarded(state_path=state, cookie="c=1",
                                            now=1001.0, get=fake_get)
            self.assertEqual(res["status"], "skipped_limit_window")
            self.assertFalse(res["request_sent"])
            self.assertEqual(res["code"], "-2041")
            self.assertEqual(calls, [])
            self.assertEqual(qg.QuotaGuard(state, scope="articles").load()["skipped"], 1)
            # articles 窗口不得触碰 content 冷却
            self.assertEqual(qg.QuotaGuard(state).load()["cooldown_until"], 0.0)

    def test_shelf_first_limit_writes_articles_window_not_content(self):
        with tempfile.TemporaryDirectory() as td:
            state = self._state(td)
            calls = []

            def fake_get(path, **kw):
                calls.append(path)
                if path == "/web/shelf/sync":
                    return Resp('{"pureBookCount":93}')
                return Resp('{"errCode":-2041,"errMsg":"-2041"}')

            res = pg.probe_articles_guarded(state_path=state, cookie="c=1",
                                            now=2000.0, get=fake_get)
            self.assertEqual(calls, ["/web/shelf/sync", "/web/mp/articles"])
            self.assertEqual(res["status"], "limit_window_set")
            self.assertEqual(res["code"], "-2041")
            self.assertAlmostEqual(res["blocked_until"], 2000.0 + 6 * 3600, delta=1)
            self.assertEqual(qg.QuotaGuard(state).load()["cooldown_until"], 0.0)
            calls.clear()
            res2 = pg.probe_articles_guarded(state_path=state, cookie="c=1",
                                             now=2010.0, get=fake_get)
            self.assertEqual(res2["status"], "skipped_limit_window")
            self.assertEqual(calls, [])

    def test_skey_expired_refreshes_without_window(self):
        with tempfile.TemporaryDirectory() as td:
            state = self._state(td)
            calls, refreshed = [], []

            def fake_get(path, **kw):
                calls.append(path)
                return Resp('{"errCode":-2012,"errMsg":"登录超时"}')

            res = pg.probe_articles_guarded(
                state_path=state, cookie="c=1", now=3000.0, get=fake_get,
                refresh_fn=lambda a, b: refreshed.append(1) or {"ok": True})
            self.assertEqual(calls, ["/web/shelf/sync"])
            self.assertEqual(res["status"], "skey_expired_refreshed")
            self.assertEqual(refreshed, [1])
            self.assertFalse(res["request_sent"])
            self.assertEqual(qg.QuotaGuard(state, scope="articles").load()["cooldown_until"], 0.0)

    def test_ok_clears_expired_window(self):
        with tempfile.TemporaryDirectory() as td:
            state = self._state(td)
            qg.QuotaGuard(state, scope="articles").note_rate_limit(
                "-2041", cooldown_sec=500, now=1000.0)

            def fake_get(path, **kw):
                if path == "/web/shelf/sync":
                    return Resp('{"pureBookCount":93}')
                return Resp("<html>" + "正文" * 300 + "</html>")

            res = pg.probe_articles_guarded(state_path=state, cookie="c=1",
                                            now=2000.0, get=fake_get)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(qg.QuotaGuard(state, scope="articles").load()["cooldown_until"], 0.0)

    def test_content_cooldown_does_not_block_articles_probe(self):
        with tempfile.TemporaryDirectory() as td:
            state = self._state(td)
            qg.QuotaGuard(state).note_rate_limit("-2957", now=1000.0)
            calls = []

            def fake_get(path, **kw):
                calls.append(path)
                if path == "/web/shelf/sync":
                    return Resp('{"pureBookCount":93}')
                return Resp("<html>" + "正文" * 300 + "</html>")

            res = pg.probe_articles_guarded(state_path=state, cookie="c=1",
                                            now=2000.0, get=fake_get)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(calls, ["/web/shelf/sync", "/web/mp/articles"])
            self.assertFalse(qg.QuotaGuard(state).decision(now=2000.0)["allowed"])


if __name__ == "__main__":
    unittest.main()
