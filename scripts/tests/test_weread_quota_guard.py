#!/usr/bin/env python3
"""配额闸 weread_quota_guard 离线故障注入测试（不联网、不读真实凭据/状态）。"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weread_quota_guard as qg  # noqa: E402


class FakeResp:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code


class QuotaGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.state_path = self.dir / "quota_state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_daily_limit_blocks_and_resets_next_local_day(self):
        guard = qg.QuotaGuard(self.state_path, {"daily_limit": 2, "hourly_limit": 10,
                                                "min_interval_sec": 0}, clock=lambda: 0)
        self.assertTrue(guard.reserve(now=100.0)["allowed"])
        self.assertTrue(guard.reserve(now=200.0)["allowed"])
        dec = guard.reserve(now=300.0)
        self.assertFalse(dec["allowed"])
        self.assertEqual(dec["reason_code"], qg.REASON_DAILY)
        self.assertGreater(dec["retry_after"], 0)
        # 次日（UTC+8 零点后）恢复
        next_day = qg.next_day_start(300.0) + 5
        self.assertTrue(guard.reserve(now=next_day)["allowed"])
        self.assertEqual(guard.load()["day_count"], 1)

    def test_hourly_limit_rolls_window(self):
        guard = qg.QuotaGuard(self.state_path, {"daily_limit": 100, "hourly_limit": 2,
                                                "min_interval_sec": 0})
        guard.reserve(now=1000.0)
        guard.reserve(now=1100.0)
        dec = guard.reserve(now=1200.0)
        self.assertEqual(dec["reason_code"], qg.REASON_HOURLY)
        self.assertAlmostEqual(dec["retry_after"], 1000.0 + 3600.0 - 1200.0, delta=1.0)
        self.assertTrue(guard.reserve(now=1000.0 + 3601.0)["allowed"])

    def test_min_interval_blocks_then_allows(self):
        guard = qg.QuotaGuard(self.state_path, {"daily_limit": 10, "hourly_limit": 10,
                                                "min_interval_sec": 5})
        self.assertTrue(guard.reserve(now=1000.0)["allowed"])
        dec = guard.reserve(now=1002.0)
        self.assertFalse(dec["allowed"])
        self.assertEqual(dec["reason_code"], qg.REASON_INTERVAL)
        self.assertAlmostEqual(dec["retry_after"], 3.0, delta=0.01)
        self.assertTrue(guard.reserve(now=1005.1)["allowed"])

    def test_rate_limit_codes_set_cooldown_and_block_requests(self):
        for code in ("-2012", "-2041", "-2957"):
            p = self.dir / f"q{code}.json"
            guard = qg.QuotaGuard(p, {"cooldown_sec": 3600}, clock=lambda: 0)
            self.assertEqual(guard.observe_text('{"errCode":%s,"errMsg":"x"}' % code, now=500.0),
                             code)
            dec = guard.decision(now=501.0)
            self.assertFalse(dec["allowed"])
            self.assertEqual(dec["reason_code"], qg.REASON_COOLDOWN)
            self.assertAlmostEqual(dec["retry_after"], 3599.0, delta=1.0)
            self.assertTrue(guard.decision(now=500.0 + 3600.0)["allowed"])

    def test_detect_rate_limit_only_prefix_text(self):
        self.assertEqual(qg.detect_rate_limit_code("x" * 5000 + "-2041"), "")
        self.assertEqual(qg.detect_rate_limit_code('{"errCode":-2041}'), "-2041")
        self.assertEqual(qg.detect_rate_limit_code('<html>ok</html>'), "")

    def test_corrupt_state_fails_closed(self):
        self.state_path.write_text("{bad json", encoding="utf-8")
        guard = qg.QuotaGuard(self.state_path)
        with self.assertRaises(ValueError):
            guard.decision(now=1.0)

    def test_guard_get_denied_issues_no_network_request(self):
        guard = qg.QuotaGuard(self.state_path, {"daily_limit": 1, "hourly_limit": 10,
                                                "min_interval_sec": 0})
        calls = []

        def fake_get(url, **kw):
            calls.append(url)
            return FakeResp('{"ok":true}')

        guard.reserve(now=100.0)
        with self.assertRaises(qg.QuotaGuardDenied) as ctx:
            guard.get("/web/mp/content", params={"reviewId": "x"}, get=fake_get, now=101.0)
        self.assertEqual(ctx.exception.reason_code, qg.REASON_DAILY)
        self.assertEqual(calls, [])

    def test_guard_get_rate_limited_writes_cooldown_and_raises(self):
        guard = qg.QuotaGuard(self.state_path, {"cooldown_sec": 7200})
        with self.assertRaises(qg.WereadRateLimited) as ctx:
            guard.get("/web/mp/content", params={"reviewId": "x"},
                      get=lambda url, **kw: FakeResp('{"errCode":-2957}'), now=100.0)
        self.assertEqual(ctx.exception.code, "-2957")
        self.assertGreaterEqual(guard.load()["cooldown_until"], 100.0 + 7200 - 1)
        self.assertFalse(guard.decision(now=101.0)["allowed"])

    def test_guard_get_success_reserves_count(self):
        guard = qg.QuotaGuard(self.state_path)
        resp = guard.get("/web/mp/content", params={"reviewId": "x"},
                         get=lambda url, **kw: FakeResp("<html>ok</html>"), now=100.0)
        self.assertEqual(resp.status_code, 200)
        st = guard.load()
        self.assertEqual(st["day_count"], 1)
        self.assertEqual(st["cooldown_until"], 0.0)

    def test_cli_status_exit_codes(self):
        guard = qg.QuotaGuard(self.state_path, {"daily_limit": 1})
        self.assertEqual(qg.main(["status", "--state", str(self.state_path), "--json"]), 0)
        now = 1000.0
        # 同一 day 下写满
        qg.save_state(self.state_path, dict(qg.default_state(), day=qg.local_day(now),
                                           day_count=1, last_request_at=now))
        self.assertEqual(qg.main(["check", "--state", str(self.state_path),
                                  "--now", str(now), "--json"]), 1)
        self.assertEqual(qg.main(["clear-cooldown", "--state", str(self.state_path)]), 2)
        self.assertEqual(qg.main(["clear-cooldown", "--state", str(self.state_path),
                                  "--confirm"]), 0)

    def test_disabled_account_index_documented(self):
        self.assertIn(1, qg.DISABLED_ACCOUNT_INDICES)


class QuotaGuardConcurrencyTest(unittest.TestCase):
    """跨进程/跨线程写锁：证明历史无锁读改写会丢计数，新守卫计数精确。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "quota_state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_red_proof_unlocked_read_modify_write_loses_count(self):
        """复现 2026-12-28 并发 --probe-once 的读改写竞态（只给 save 加锁仍不够）。"""
        barrier = threading.Barrier(8)

        def unlocked_reserve():
            st = qg.load_state(self.state_path)
            barrier.wait()
            st["day_count"] = int(st.get("day_count") or 0) + 1
            qg.save_state(self.state_path, st)

        threads = [threading.Thread(target=unlocked_reserve) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLess(qg.load_state(self.state_path)["day_count"], 8)

    def test_guarded_reserve_concurrent_exact_count(self):
        guard = qg.QuotaGuard(self.state_path, {"daily_limit": 100, "hourly_limit": 100,
                                                "min_interval_sec": 0})
        barrier = threading.Barrier(8)

        def call():
            barrier.wait()
            guard.reserve(now=1000.0)

        threads = [threading.Thread(target=call) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        st = guard.load()
        self.assertEqual(st["day_count"], 8)
        self.assertEqual(len(st["requests"]), 8)

    def test_cross_process_lock_timeout_fail_closed(self):
        import subprocess
        tools = Path(qg.__file__).resolve().parent
        flag = Path(self.tmp.name) / "locked.flag"
        code = (
            "import sys,time;sys.path.insert(0,%r);import weread_quota_guard as qg;"
            "cm=qg.state_lock(%r,timeout=10);cm.__enter__();"
            "open(%r,'w').write('1');time.sleep(1.5);cm.__exit__(None,None,None)"
        ) % (str(tools), str(self.state_path), str(flag))
        proc = subprocess.Popen([sys.executable, "-c", code])
        try:
            deadline = time.time() + 10
            while not flag.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(flag.exists(), "child did not acquire lock")
            with self.assertRaises(qg.QuotaGuardDenied) as ctx:
                with qg.state_lock(self.state_path, timeout=0.2):
                    pass
            self.assertEqual(ctx.exception.reason_code, "QUOTA_STATE_BUSY")
        finally:
            proc.wait(timeout=10)


class QuotaScopeTest(unittest.TestCase):
    """scope 化（#2）：一份状态文件、一把锁、content/articles 冷却互不影响。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.state_path = self.dir / "quota_state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema2_file_and_scope_isolation(self):
        content = qg.QuotaGuard(self.state_path, {"cooldown_sec": 3600})
        articles = qg.QuotaGuard(self.state_path, scope="articles")
        content.observe_text('{"errCode":-2041}', now=100.0)
        self.assertFalse(content.decision(now=101.0)["allowed"])
        self.assertTrue(articles.decision(now=101.0)["allowed"])
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], qg.STATE_SCHEMA)
        self.assertIn("content", data["scopes"])
        self.assertIn("articles", data["scopes"])

    def test_articles_observe_sets_6h_and_does_not_touch_content(self):
        content = qg.QuotaGuard(self.state_path)
        articles = qg.QuotaGuard(self.state_path, scope="articles")
        code = articles.observe_text('{"errCode":-2041}', now=1000.0)
        self.assertEqual(code, "-2041")
        self.assertAlmostEqual(articles.load()["cooldown_until"], 1000.0 + 6 * 3600, delta=1)
        self.assertEqual(articles.load()["cooldown_reason"], "WEREAD_RATE_LIMIT_2041")
        self.assertEqual(content.load()["cooldown_until"], 0.0)
        self.assertTrue(content.decision(now=1001.0)["allowed"])

    def test_login_timeout_does_not_write_cooldown(self):
        content = qg.QuotaGuard(self.state_path)
        code = content.observe_text('{"errCode":-2012,"errMsg":"登录超时"}', now=500.0)
        self.assertEqual(code, "")
        self.assertEqual(content.load()["cooldown_until"], 0.0)

    def test_clear_cooldown_only_clears_current_scope(self):
        content = qg.QuotaGuard(self.state_path)
        articles = qg.QuotaGuard(self.state_path, scope="articles")
        content.observe_text('{"errCode":-2957}', now=100.0)
        articles.observe_text('{"errCode":-2041}', now=100.0)
        articles.clear_cooldown(now=200.0)
        self.assertTrue(articles.decision(now=201.0)["allowed"])
        self.assertFalse(content.decision(now=201.0)["allowed"])

    def test_v1_flat_state_read_and_migrated_on_clear(self):
        self.state_path.write_text(json.dumps({
            "day": "2026-12-29", "day_count": 3, "requests": [1.0],
            "last_request_at": 1.0, "cooldown_until": 5000.0,
            "cooldown_reason": "WEREAD_RATE_LIMIT_2012", "total_count": 9,
            "updated_at": 1.0,
        }), encoding="utf-8")
        guard = qg.QuotaGuard(self.state_path)
        self.assertEqual(guard.load()["day_count"], 3)
        self.assertEqual(guard.cooldown_remaining(now=1000.0), 4000.0)
        guard.clear_cooldown(now=1000.0)
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], 2)
        self.assertEqual(data["scopes"]["content"]["day_count"], 3)
        self.assertEqual(data["scopes"]["content"]["cooldown_until"], 0.0)
        self.assertEqual(data["scopes"]["articles"]["cooldown_until"], 0.0)

    def test_migrate_articles_state_absorbs_legacy_window(self):
        legacy = self.dir / "articles_limit_state.json"
        legacy.write_text(json.dumps({
            "blocked_until": 5000.0, "code": "-2041", "reason": "articles_limit_window",
            "hits": 1, "skipped": 2, "last_probe_at": 900.0,
        }), encoding="utf-8")
        content = qg.QuotaGuard(self.state_path)
        content.reserve(now=100.0)
        arts = qg.migrate_articles_state(self.state_path, legacy, now=1000.0)
        self.assertEqual(arts["cooldown_until"], 5000.0)
        self.assertEqual(arts["last_code"], "-2041")
        self.assertEqual(arts["hits"], 1)
        self.assertEqual(arts["skipped"], 2)
        self.assertEqual(arts["cooldown_reason"], "WEREAD_RATE_LIMIT_2041")
        self.assertEqual(content.load()["day_count"], 1)
        again = qg.migrate_articles_state(self.state_path, legacy, now=1100.0)
        self.assertEqual(again["hits"], 1)
        self.assertEqual(again["cooldown_until"], 5000.0)

    def test_note_rate_limit_mark_skipped_and_scoped_cli(self):
        articles = qg.QuotaGuard(self.state_path, scope="articles")
        self.assertEqual(qg.main(["report-code", "-2045", "--state", str(self.state_path),
                                  "--scope", "articles", "--now", "1000"]), 0)
        snap = articles.snapshot(now=1001.0)
        self.assertFalse(snap["allowed"])
        self.assertEqual(snap["last_code"], "-2045")
        self.assertAlmostEqual(snap["retry_after"], 6 * 3600 - 1, delta=2)
        articles.mark_probe(now=1002.0)
        articles.mark_skipped(now=1003.0)
        st = articles.load()
        self.assertEqual(st["skipped"], 1)
        self.assertEqual(st["last_request_at"], 1002.0)
        self.assertEqual(qg.main(["clear-cooldown", "--state", str(self.state_path),
                                  "--scope", "articles", "--now", "1100"]), 2)
        self.assertEqual(qg.main(["clear-cooldown", "--state", str(self.state_path),
                                  "--scope", "articles", "--confirm", "--now", "1100"]), 0)
        self.assertTrue(articles.decision(now=1200.0)["allowed"])

    def test_get_scope_mismatch_raises(self):
        articles = qg.QuotaGuard(self.state_path, scope="articles")
        with self.assertRaises(ValueError):
            articles.get("/web/mp/content", get=lambda *a, **k: FakeResp("{}"))

    def test_articles_scope_get_rate_limited(self):
        articles = qg.QuotaGuard(self.state_path, scope="articles", clock=lambda: 1000.0)
        with self.assertRaises(qg.WereadRateLimited) as ctx:
            articles.get("/web/mp/articles", params={"bookId": "b"}, cookie="c",
                         get=lambda *a, **k: FakeResp('{"errCode":-2041}'), now=1000.0)
        self.assertEqual(ctx.exception.code, "-2041")
        self.assertAlmostEqual(articles.load()["cooldown_until"], 1000.0 + 6 * 3600, delta=1)
        self.assertEqual(qg.QuotaGuard(self.state_path).load()["cooldown_until"], 0.0)


if __name__ == "__main__":
    unittest.main()
