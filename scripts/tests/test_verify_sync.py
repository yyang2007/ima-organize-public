import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts" / "tools" / "verify_sync.py"
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import verify_sync  # noqa: E402


def run_git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise AssertionError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


def make_repo(path):
    Path(path).mkdir(parents=True, exist_ok=True)
    run_git(path, "init")
    run_git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    run_git(path, "config", "user.email", "test@example.com")
    run_git(path, "config", "user.name", "Test")
    return path


def commit(repo, name, text):
    (Path(repo) / name).write_text(text, encoding="utf-8")
    run_git(repo, "add", name)
    run_git(repo, "commit", "-m", text)


class TestVerifySync(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        base = Path(self._td.name)
        self.remote = base / "remote.git"
        subprocess.run(["git", "init", "--bare", str(self.remote)],
                       capture_output=True, check=True)
        self.local = make_repo(base / "local")
        commit(self.local, "a.txt", "v1")
        run_git(self.local, "remote", "add", "origin", str(self.remote))
        run_git(self.local, "push", "-u", "origin", "main")

    def tearDown(self):
        self._td.cleanup()

    def test_synced_branch_passes(self):
        result = verify_sync.verify(self.local)
        self.assertEqual(result["status"], "SYNCED")
        self.assertIn("SYNC_OK origin/main", result["message"])

    def test_local_commit_ahead_fails_with_push_fix(self):
        commit(self.local, "b.txt", "v2")
        result = verify_sync.verify(self.local)
        self.assertEqual(result["status"], "LOCAL_AHEAD")
        self.assertEqual(result["ahead"], 1)
        self.assertIn("git push origin main", result["message"])

    def test_remote_ahead_fails_with_pull_fix(self):
        other = make_repo(Path(self._td.name) / "other")
        run_git(other, "remote", "add", "origin", str(self.remote))
        run_git(other, "fetch", "origin", "main")
        run_git(other, "checkout", "-b", "main", "origin/main")
        commit(other, "b.txt", "v2")
        run_git(other, "push", "origin", "main")
        result = verify_sync.verify(self.local)
        self.assertEqual(result["status"], "LOCAL_BEHIND")
        self.assertEqual(result["behind"], 1)
        self.assertIn("git pull --ff-only origin main", result["message"])

    def test_diverged_fails(self):
        other = make_repo(Path(self._td.name) / "other")
        run_git(other, "remote", "add", "origin", str(self.remote))
        run_git(other, "fetch", "origin", "main")
        run_git(other, "checkout", "-b", "main", "origin/main")
        commit(other, "b.txt", "remote-side")
        run_git(other, "push", "origin", "main")
        commit(self.local, "c.txt", "local-side")
        result = verify_sync.verify(self.local)
        self.assertEqual(result["status"], "DIVERGED")
        self.assertIn("git pull --rebase origin main", result["message"])

    def test_cli_exit_codes(self):
        commit(self.local, "b.txt", "v2")
        proc = subprocess.run(
            [sys.executable, str(TOOL), "--repo", str(self.local)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("LOCAL_AHEAD", proc.stdout)
        run_git(self.local, "push", "origin", "main")
        proc = subprocess.run(
            [sys.executable, str(TOOL), "--repo", str(self.local)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("SYNC_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
