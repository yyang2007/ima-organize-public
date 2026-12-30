import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "tools" / "backup_governance.py"


class BackupGovernanceTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(CLI), *map(str, args)], capture_output=True, text=True)

    def make_db(self, path):
        db = sqlite3.connect(path)
        try:
            db.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, body TEXT)")
            db.execute("INSERT INTO articles(body) VALUES ('safe')")
            db.commit()
        finally:
            db.close()

    def test_plan_is_dry_run_for_14_backups(self):
        result = self.run_cli("plan")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("files=14", result.stdout)
        self.assertIn("unique=9", result.stdout)
        self.assertIn("redundant=5", result.stdout, "冗余应排除每组唯一代表")
        self.assertIn("group_members=7", result.stdout, "同字节组成员数仍需单列")
        self.assertIn("DRY-RUN", result.stdout)

    def test_audit_and_restore_then_reject_missing_and_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            archive = tmp / "archive"
            archive.mkdir()
            source = archive / "snapshot.db"
            self.make_db(source)
            manifest = tmp / "manifest.json"
            made = self.run_cli("inventory", "--archive-dir", archive, "--output", manifest)
            self.assertEqual(made.returncode, 0, made.stderr)
            restored = tmp / "restored"
            result = self.run_cli("audit", "--manifest", manifest, "--archive-dir", archive, "--restore-dir", restored)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("snapshots=1", result.stdout)
            self.assertIn("RESTORE OK", result.stdout)
            self.assertTrue((restored / source.name).is_file())
            self.assertEqual(self.run_cli("audit", "--manifest", manifest, "--archive-dir", archive).returncode, 0)
            source.unlink()
            missing = self.run_cli("audit", "--manifest", manifest, "--archive-dir", archive)
            self.assertEqual(missing.returncode, 1)
            self.assertIn("MISSING", missing.stdout)
            self.make_db(source)
            with source.open("ab") as handle:
                handle.write(b"corruption")
            corrupt = self.run_cli("audit", "--manifest", manifest, "--archive-dir", archive)
            self.assertEqual(corrupt.returncode, 1)
            self.assertIn("CORRUPT", corrupt.stdout)


if __name__ == "__main__":
    unittest.main()
