#!/usr/bin/env python3
"""tmp_path 离线测试：跨 Bash/Python 一致的临时路径解析。"""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/tools"))
import tmp_path as tp  # noqa: E402


class TmpPathTest(unittest.TestCase):
    def test_resolve_lands_under_system_temp(self):
        p = tp.resolve("sub/body.md")
        self.assertEqual(p, Path(tempfile.gettempdir()) / "sub" / "body.md")

    def test_rejects_absolute_and_parent_escape(self):
        for bad in ("/" + "tmp/x", "C:/tmp/x", "../x", "a/../../x", ""):
            with self.assertRaises(ValueError):
                tp.resolve(bad)

    def test_cli_dir_and_file_and_missing_name(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = tp.main(["--dir"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), tempfile.gettempdir())

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = tp.main(["demo.txt"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), str(Path(tempfile.gettempdir()) / "demo.txt"))

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tp.main([]), 2)


if __name__ == "__main__":
    unittest.main()
