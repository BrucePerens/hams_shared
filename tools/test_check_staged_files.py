#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Unit tests for check_staged_files.py and the fail-closed lookup in git-hooks/pre-commit, against real temporary git
repositories and the real hook script.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

_TOOLS = os.path.dirname(os.path.abspath(__file__))
_HOOK = os.path.join(_TOOLS, "git-hooks", "pre-commit")


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def _init(repo):
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")


def _run(args, repo):
    return subprocess.run(args, cwd=repo, capture_output=True, text=True)


class StagedFilesTests(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        _init(self.repo)

    def _check(self):
        return _run([sys.executable, os.path.join(_TOOLS, "check_staged_files.py")], self.repo)

    def test_a_small_ordinary_file_passes(self):
        _write(os.path.join(self.repo, "a/b.py"), b"print(1)\n")
        _git(self.repo, "add", "a/b.py")
        self.assertEqual(self._check().returncode, 0)

    def test_a_file_over_the_limit_is_refused(self):
        _write(os.path.join(self.repo, "big.bin"), b"x" * (5 * 1024 * 1024 + 1))
        _git(self.repo, "add", "big.bin")
        result = self._check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("big.bin", result.stderr)

    def test_the_named_opus_archive_may_exceed_the_limit_but_the_same_name_elsewhere_may_not(self):
        allowed = "daemons/hams_local_relay/rade_c/third_party/opus-940d4e5af64351ca8ba8390df3f555484c567fbb.zip"
        _write(os.path.join(self.repo, allowed), b"x" * (5 * 1024 * 1024 + 1))
        _git(self.repo, "add", allowed)
        self.assertEqual(self._check().returncode, 0)
        elsewhere = "third_party/opus-940d4e5af64351ca8ba8390df3f555484c567fbb.zip"
        _write(os.path.join(self.repo, elsewhere), b"x" * (5 * 1024 * 1024 + 1))
        _git(self.repo, "add", elsewhere)
        result = self._check()
        self.assertEqual(result.returncode, 1)
        self.assertIn(elsewhere, result.stderr)

    def test_the_iturhfprop_ionospheric_tables_may_exceed_the_limit_only_at_their_path(self):
        allowed = "engines/iturhfprop/P372/Data/ionos07.bin"
        _write(os.path.join(self.repo, allowed), b"x" * (5 * 1024 * 1024 + 1))
        _git(self.repo, "add", allowed)
        self.assertEqual(self._check().returncode, 0)
        elsewhere = "engines/iturhfprop/P372/Data/ionos13.bin"
        _write(os.path.join(self.repo, elsewhere), b"x" * (5 * 1024 * 1024 + 1))
        _git(self.repo, "add", elsewhere)
        self.assertEqual(self._check().returncode, 1)

    def test_a_file_under_a_target_directory_is_refused_at_any_depth(self):
        _write(os.path.join(self.repo, "daemons/x/target/debug/app"), b"y")
        _git(self.repo, "add", "-f", "daemons/x/target/debug/app")
        result = self._check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("build output", result.stderr)

    def test_a_file_merely_named_target_is_allowed(self):
        _write(os.path.join(self.repo, "docs/target"), b"z")
        _write(os.path.join(self.repo, "targets/readme.md"), b"z")
        _git(self.repo, "add", "docs/target", "targets/readme.md")
        self.assertEqual(self._check().returncode, 0)

    def test_deleting_a_large_file_is_allowed(self):
        _write(os.path.join(self.repo, "big.bin"), b"x" * (5 * 1024 * 1024 + 1))
        _git(self.repo, "add", "big.bin")
        _git(self.repo, "commit", "-q", "--no-verify", "-m", "add")
        _git(self.repo, "rm", "-q", "big.bin")
        self.assertEqual(self._check().returncode, 0)

    def test_a_submodule_pointer_bump_is_allowed(self):
        # A staged gitlink is a commit with no size; asking git for its size used to crash the check and block every bump.
        sub = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, sub, True)
        _init(sub)
        _write(os.path.join(sub, "s.txt"), b"s")
        _git(sub, "add", "s.txt")
        _git(sub, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "s")
        sha = _git(sub, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")
        self.assertEqual(self._check().returncode, 0)
        _write(os.path.join(self.repo, "target", "x.o"), b"x")
        _git(self.repo, "add", "target/x.o")
        self.assertNotEqual(self._check().returncode, 0)  # the checks still apply to ordinary files beside it

    def test_a_symlink_replacing_a_submodule_pointer_is_refused(self):
        # 2026-11-12: a worktree's hams_shared symlink (made by fix_worktree_symlinks.py) was committed over the hams_shared gitlink.
        sub = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, sub, True)
        _init(sub)
        _write(os.path.join(sub, "s.txt"), b"s")
        _git(sub, "add", "s.txt")
        _git(sub, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "s")
        sha = _git(sub, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")
        _git(self.repo, "commit", "-qm", "add sub")
        _git(self.repo, "rm", "-q", "--cached", "sub")
        os.symlink("../elsewhere", os.path.join(self.repo, "sub"))
        _git(self.repo, "add", "sub")
        result = self._check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("sub", result.stderr)
        self.assertIn("submodule", result.stderr)


class HookFailsClosedTests(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        _init(self.repo)
        _write(os.path.join(self.repo, "a.txt"), b"a")
        _git(self.repo, "add", "a.txt")

    def test_a_checkout_without_the_checkers_refuses_the_commit(self):
        result = _run(["bash", _HOOK], self.repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not found", result.stderr)

    def test_checkers_in_tools_run_and_a_clean_commit_passes(self):
        for name in ("check_summation_bias.py", "check_staged_files.py"):
            shutil.copy(os.path.join(_TOOLS, name), self._tools(name))
        self.assertEqual(_run(["bash", _HOOK], self.repo).returncode, 0)

    def _tools(self, name):
        os.makedirs(os.path.join(self.repo, "tools"), exist_ok=True)
        return os.path.join(self.repo, "tools", name)

    def test_a_worktree_with_an_empty_hams_shared_uses_the_main_checkout(self):
        for name in ("check_summation_bias.py", "check_staged_files.py"):
            shutil.copy(os.path.join(_TOOLS, name), self._shared_tools(name))
        _git(self.repo, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", "base")
        worktree = os.path.join(self.repo, ".claude", "worktrees", "w")
        _git(self.repo, "worktree", "add", "-q", "-b", "w", worktree)
        os.makedirs(os.path.join(worktree, "hams_shared"), exist_ok=True)
        _write(os.path.join(worktree, "big.bin"), b"x" * (5 * 1024 * 1024 + 1))
        _git(worktree, "add", "big.bin")
        result = _run(["bash", _HOOK], worktree)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("big.bin", result.stderr)

    def _shared_tools(self, name):
        os.makedirs(os.path.join(self.repo, "hams_shared", "tools"), exist_ok=True)
        return os.path.join(self.repo, "hams_shared", "tools", name)


if __name__ == "__main__":
    unittest.main()
