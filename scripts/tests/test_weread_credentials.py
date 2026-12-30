#!/usr/bin/env python3
"""weread_credentials 固定运维入口测试（/correct 类 1）。

锁定：凭据续期/探测有唯一可复跑入口，输出不泄露 skey 明文。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import weread_credentials as cred  # noqa: E402


class FakeResp:
    def __init__(self, text="", status_code=200, headers=None):
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}


class CredentialsTest(unittest.TestCase):
    def _write_creds(self, tmp):
        d = Path(tmp)
        lic = d / "wx.lic"
        sess = d / "weread_session.yaml"
        lic.write_text(
            "weread_data:\n  accounts:\n  - cookie: 'wr_vid=1; wr_skey=OLD_SECRET'\n",
            encoding="utf-8")
        sess.write_text("cookies:\n  wr_skey: OLD_SECRET\nskey: OLD_SECRET\n",
                        encoding="utf-8")
        return lic, sess

    def test_lic_extension_still_parses_yaml_cookie(self):
        import weread_auth as wa
        with tempfile.TemporaryDirectory() as tmp:
            lic, _sess = self._write_creds(tmp)
            cookie = wa.load_lic_cookie(str(lic))
            self.assertEqual(cookie, "wr_vid=1; wr_skey=OLD_SECRET")
            self.assertNotIn("weread_data", cookie)

    def test_probe_shelf_and_articles_use_injected_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            lic, _sess = self._write_creds(tmp)
            ok_get = lambda *a, **kw: FakeResp(json.dumps({"pureBookCount": 86, "reviews": []}))
            self.assertTrue(cred.probe_shelf(str(lic), get=ok_get))
            self.assertTrue(cred.probe_articles(str(lic), "MP_WXS_1", get=ok_get))
            bad_get = lambda *a, **kw: FakeResp('{"errCode":-2041,"errMsg":"-2041"}')
            self.assertFalse(cred.probe_shelf(str(lic), get=bad_get))
            self.assertFalse(cred.probe_articles(str(lic), "MP_WXS_1", get=bad_get))

    def test_refresh_backs_up_syncs_and_never_prints_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            lic, sess = self._write_creds(tmp)
            calls = {"backup": [], "sync": []}
            cover_calls = []

            def fake_cover(cookie, **kw):
                cover_calls.append((cookie, kw))
                return "NEW_SECRET", "OLD_SECRET", 200

            def fake_sync(new_skey, session_path, lic_path):
                calls["sync"].append((new_skey, str(session_path), str(lic_path)))
                return {"consistent": True}

            res = cred.refresh_credentials(
                lic_path=str(lic), session_path=str(sess),
                cover_refresh=fake_cover, sync=fake_sync,
                backup_fn=lambda p, stamp: calls["backup"].append((str(p), stamp)))
            self.assertTrue(res["ok"])
            self.assertTrue(res["new_skey_present"])
            self.assertEqual(len(calls["backup"]), 2)
            self.assertEqual(calls["sync"][0][0], "NEW_SECRET")
            self.assertNotIn("OLD_SECRET", json.dumps(res, ensure_ascii=False))
            self.assertNotIn("NEW_SECRET", json.dumps(res, ensure_ascii=False))

    def test_cli_has_probe_and_refresh_subcommands(self):
        parser = cred.build_parser()
        args = parser.parse_args(["probe", "--lic-path", "x.lic"])
        self.assertEqual(args.command, "probe")
        args2 = parser.parse_args(["refresh"])
        self.assertEqual(args2.command, "refresh")
        self.assertIn("refresh", parser.format_help())


if __name__ == "__main__":
    unittest.main()
