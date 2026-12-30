#!/usr/bin/env python3
"""Shared IMA read-only pacing layer tests (Pacer + call_paced).

Offline only: no node, no credentials, no network. Sleep/rand/call_once injected.

Run: python -m unittest scripts.tests.test_ima_client_pacing -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import ima_client as ic  # noqa: E402


class PacerTest(unittest.TestCase):
    def test_first_call_no_wait_then_spaced_by_interval(self):
        clock = [100.0]
        slept = []

        def fake_time():
            return clock[0]

        def fake_sleep(sec):
            slept.append(sec)
            clock[0] += sec

        orig_mono, orig_sleep = ic.time.monotonic, ic.time.sleep
        ic.time.monotonic, ic.time.sleep = fake_time, fake_sleep
        try:
            p = ic.Pacer(0.6)
            p.wait()
            self.assertEqual(slept, [])  # first call immediate
            clock[0] += 0.1  # 0.1s later, second call waits 0.5s
            p.wait()
            self.assertAlmostEqual(slept[-1], 0.5, places=6)
            clock[0] += 0.9  # past next_at, no wait
            p.wait()
            self.assertAlmostEqual(slept[-1], 0.5, places=6)
            self.assertEqual(len(slept), 1)
        finally:
            ic.time.monotonic, ic.time.sleep = orig_mono, orig_sleep

    def test_shared_across_instances_via_same_pacer(self):
        clock = [0.0]
        slept = []
        orig_mono, orig_sleep = ic.time.monotonic, ic.time.sleep
        ic.time.monotonic, ic.time.sleep = lambda: clock[0], lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s))
        try:
            p = ic.Pacer(1.0)
            p.wait()
            p.wait()
            self.assertAlmostEqual(slept[0], 1.0, places=6)
        finally:
            ic.time.monotonic, ic.time.sleep = orig_mono, orig_sleep


class CallPacedTest(unittest.TestCase):
    def setUp(self):
        self.orig_call_once = ic.call_once

    def tearDown(self):
        ic.call_once = self.orig_call_once

    def _fake_caller(self, sequence):
        calls = []

        def fake(api_cjs, method, body, **kw):
            calls.append(body)
            return sequence[min(len(calls) - 1, len(sequence) - 1)]

        ic.call_once = fake
        return calls

    def test_success_single_attempt(self):
        self._fake_caller([{"code": 0, "data": {"url": "u"}}])
        sleeps = []
        res, attempts, limited = ic.call_paced(
            "m", {}, "api", sleep=lambda s: sleeps.append(s), rand=lambda: 0)
        self.assertEqual(res["data"], {"url": "u"})
        self.assertEqual(attempts, 1)
        self.assertFalse(limited)
        self.assertEqual(sleeps, [])

    def test_rate_limit_then_recovers_with_backoff(self):
        self._fake_caller([{"code": 200001, "msg": "rate"},
                           {"code": 0, "data": {"ok": 1}}])
        sleeps = []
        delays = []
        res, attempts, limited = ic.call_paced(
            "m", {}, "api", tries=3, backoff_base=5.0,
            sleep=lambda s: sleeps.append(s), rand=lambda: 0.5)
        delays = sleeps
        self.assertEqual(res["data"], {"ok": 1})
        self.assertEqual(attempts, 2)
        self.assertTrue(limited)
        self.assertAlmostEqual(delays[0], 5.5, places=6)  # 5*2^0 + 0.5

    def test_rate_limit_exhausted_bounded(self):
        self._fake_caller([{"code": 200001, "msg": "rate"}])
        sleeps = []
        res, attempts, limited = ic.call_paced(
            "m", {}, "api", tries=4, backoff_base=2.0,
            sleep=lambda s: sleeps.append(s), rand=lambda: 0)
        self.assertEqual(attempts, 4)
        self.assertTrue(limited)
        self.assertEqual(len(sleeps), 3)  # no sleep after last attempt
        self.assertEqual(res["code"], 200001)

    def test_deterministic_error_not_retried(self):
        self._fake_caller([{"_err": "empty_response", "_msg": "bad"}])
        sleeps = []
        res, attempts, limited = ic.call_paced(
            "m", {}, "api", tries=5, sleep=lambda s: sleeps.append(s), rand=lambda: 0)
        self.assertEqual(res["_err"], "empty_response")
        self.assertEqual(attempts, 1)
        self.assertFalse(limited)
        self.assertEqual(sleeps, [])

    def test_pacer_invoked_each_attempt(self):
        self._fake_caller([{"code": 220021}, {"code": 0, "data": {}}])
        waited = []

        class FakePacer:
            def wait(self):
                waited.append(1)

        ic.call_paced("m", {}, "api", pacer=FakePacer(), tries=3,
                      sleep=lambda s: None, rand=lambda: 0)
        self.assertEqual(len(waited), 2)  # once per attempt


if __name__ == "__main__":
    unittest.main()
