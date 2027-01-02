"""Tests for reading the git revision without running git."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest

from mypy.git import git_revision_no_subprocess, have_git


@unittest.skipUnless(have_git(), "requires git")
class GitRevisionSuite(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = os.path.join(tmp.name, "repo")
        self.worktree = os.path.join(tmp.name, "worktree")
        os.mkdir(self.repo)
        self.git("init", "-q")
        self.commit(self.repo)

    def git(self, *args: str, cwd: str | None = None) -> bytes:
        # Ignore variables such as GIT_DIR, which are set when running in a git hook.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        config = ["-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgsign=false"]
        return subprocess.check_output(
            ["git", *config, *args], cwd=cwd or self.repo, env=env
        ).strip()

    def commit(self, cwd: str) -> None:
        self.git("commit", "-q", "--allow-empty", "-m", "test", cwd=cwd)

    def revision(self, dir: str) -> bytes:
        return self.git("rev-parse", "HEAD", cwd=dir)

    def check(self, dir: str) -> None:
        assert git_revision_no_subprocess(dir) == self.revision(dir)

    def test_regular_repository(self) -> None:
        self.check(self.repo)
        self.git("pack-refs", "--all")
        self.check(self.repo)
        self.git("checkout", "-q", "--detach")
        self.check(self.repo)

    def test_worktree(self) -> None:
        self.git("worktree", "add", "-q", "-b", "other", self.worktree)
        # Use different revisions in the main repository and the worktree.
        self.commit(self.worktree)
        assert self.revision(self.worktree) != self.revision(self.repo)
        self.check(self.worktree)
        self.check(self.repo)
        self.git("pack-refs", "--all")
        self.check(self.worktree)
        self.git("checkout", "-q", "--detach", cwd=self.worktree)
        self.check(self.worktree)
