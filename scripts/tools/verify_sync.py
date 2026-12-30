#!/usr/bin/env python3
"""核对当前分支与远端跟踪分支是否完全一致（push 后必跑）。

只做 git fetch / rev-parse / rev-list 只读核对，不改工作区、不改远端。
退出码：0=一致；1=领先/落后/分叉；2=输入或仓库错误。
"""
import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def git(repo, *args, check=False):
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip())
    return proc


def current_branch(repo):
    proc = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def verify(repo, branch=None, remote="origin", fetch=True):
    repo = Path(repo)
    branch = branch or current_branch(repo)
    if not branch:
        return {"status": "ERROR", "message": "DETACHED_HEAD; 请传 --branch <name>"}
    if fetch:
        proc = git(repo, "fetch", "--quiet", remote,
                   f"refs/heads/{branch}:refs/remotes/{remote}/{branch}")
        if proc.returncode != 0:
            return {"status": "ERROR",
                    "message": f"FETCH_FAILED remote={remote} branch={branch}; "
                               f"检查远端与网络: {proc.stderr.strip()}"}
    local_proc = git(repo, "rev-parse", "--verify", f"refs/heads/{branch}")
    remote_proc = git(repo, "rev-parse", "--verify", f"refs/remotes/{remote}/{branch}")
    if local_proc.returncode != 0:
        return {"status": "ERROR", "message": f"LOCAL_BRANCH_MISSING {branch}"}
    if remote_proc.returncode != 0:
        return {"status": "ERROR",
                "message": f"REMOTE_BRANCH_MISSING {remote}/{branch}; "
                           f"先 git push {remote} {branch}"}
    local = local_proc.stdout.strip()
    remote_sha = remote_proc.stdout.strip()
    if local == remote_sha:
        return {"status": "SYNCED", "branch": branch, "remote": remote,
                "local": local, "remote_sha": remote_sha,
                "message": f"SYNC_OK {remote}/{branch} {local[:12]}"}
    counts = git(repo, "rev-list", "--left-right", "--count",
                 f"{local}...{remote_sha}", check=True).stdout.split()
    ahead, behind = int(counts[0]), int(counts[1])
    if ahead and behind:
        return {"status": "DIVERGED", "branch": branch, "ahead": ahead, "behind": behind,
                "message": f"DIVERGED {branch} ahead={ahead} behind={behind}; "
                           f"先 git pull --rebase {remote} {branch} 再 push"}
    if ahead:
        return {"status": "LOCAL_AHEAD", "branch": branch, "ahead": ahead, "behind": 0,
                "message": f"LOCAL_AHEAD {branch} ahead={ahead}; "
                           f"修复: git push {remote} {branch}"}
    return {"status": "LOCAL_BEHIND", "branch": branch, "ahead": 0, "behind": behind,
            "message": f"LOCAL_BEHIND {branch} behind={behind}; "
                       f"修复: git pull --ff-only {remote} {branch}"}


def main():
    ap = argparse.ArgumentParser(description="核对本地分支与远端跟踪分支一致")
    ap.add_argument("--repo", default=str(REPO_ROOT))
    ap.add_argument("--branch", default=None)
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--no-fetch", action="store_true")
    a = ap.parse_args()
    try:
        result = verify(a.repo, branch=a.branch, remote=a.remote,
                        fetch=not a.no_fetch)
    except (OSError, RuntimeError) as exc:
        print(f"SYNC_CONFIG_ERROR: {exc}")
        return 2
    print(result["message"])
    if result["status"] == "SYNCED":
        return 0
    return 2 if result["status"] == "ERROR" else 1


if __name__ == "__main__":
    sys.exit(main())
