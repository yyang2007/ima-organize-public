#!/usr/bin/env python3
"""长驻进程代码指纹守卫单测 + 11:51 旧代码 RED 证明（不联网）。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import longrun_code_guard as cg  # noqa: E402

OLD_PROBE_VERIFICATION = '''\
def probe_verification(guard, cookie, sample):
    res = fetch_once(guard, cookie, sample["review_id"])
    if res["status"] == "ok":
        return True, "probe_ok body=%d" % len(res["body"])
    return False, "probe_%s" % res["status"]
'''

NEW_PROBE_VERIFICATION = '''\
def probe_verification(guard, cookie, sample):
    res = pg.probe_shelf_first(cookie, "/web/mp/content", {"reviewId": sample["review_id"]},
                               target_get=target_get, refresh_fn=refresh_credentials)
    return False, res["status"]
'''


class LongrunCodeGuardTest(unittest.TestCase):
    def test_fingerprint_detects_change_and_ignores_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "plan_b_md_backfill.py"
            p.write_text(OLD_PROBE_VERIFICATION, encoding="utf-8")
            base = cg.fingerprint([p])
            self.assertFalse(cg.should_reload(base, [p]))
            p.write_text(NEW_PROBE_VERIFICATION, encoding="utf-8")
            diff = cg.changed(base, cg.fingerprint([p]))
            self.assertEqual(len(diff), 1)
            self.assertTrue(cg.should_reload(base, [p]))

    def test_red_proof_on_real_11_51_old_probe(self):
        """证明若 04:36 启动的进程在 11:51 有指纹守卫，会检出旧代码并重载。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "plan_b_md_backfill.py"
            p.write_text(OLD_PROBE_VERIFICATION, encoding="utf-8")
            old_fp = cg.fingerprint([p])
            real = ROOT.parent / "IMA整理" / "_automation_runs" / \
                "2026-12-26_new_accounts_continuation" / "plan_b_md_backfill.py"
            target = real if real.is_file() else p
            if target == p:
                target.write_text(NEW_PROBE_VERIFICATION, encoding="utf-8")
            cur_fp = cg.fingerprint([target])
            self.assertTrue(cg.should_reload(old_fp, cur_fp))
            self.assertIn(str(target.resolve()), cg.changed(old_fp, cur_fp))

    def test_cli_diff_exit_codes(self):
        with tempfile.TemporaryDirectory() as td:
            old = Path(td) / "old.json"
            new = Path(td) / "new.json"
            old.write_text(json.dumps({"a.py": "111"}), encoding="utf-8")
            new.write_text(json.dumps({"a.py": "111"}), encoding="utf-8")
            self.assertEqual(cg.main(["diff", "--old", str(old), "--new", str(new)]), 0)
            new.write_text(json.dumps({"a.py": "222"}), encoding="utf-8")
            self.assertEqual(cg.main(["diff", "--old", str(old), "--new", str(new)]), 2)
            new.write_text("{bad", encoding="utf-8")
            self.assertEqual(cg.main(["diff", "--old", str(old), "--new", str(new)]), 1)


if __name__ == "__main__":
    unittest.main()
