#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
import os
import subprocess
import tempfile
import unittest

import run_linters


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@localhost", *args], check=True, capture_output=True)


def _pin(repo, digit, message):
    _git(repo, "update-index", "--add", "--cacheinfo", "160000,%s,hams_shared" % (digit * 40))
    _git(repo, "commit", "-qm", message)


class PinMovedTests(unittest.TestCase):
    # [@ANCHOR: test_only_a_committed_pin_change_counts_as_a_tooling_change]
    # Tests [@ANCHOR: run_linters:pin_moved]
    def test_only_a_committed_pin_change_counts_as_a_tooling_change(self):
        with tempfile.TemporaryDirectory() as repo:
            _git(repo, "init", "-q", "-b", "main")
            _pin(repo, "1", "base")
            _git(repo, "branch", "base")
            self.assertFalse(run_linters.pin_moved(repo, "base"))
            _git(repo, "commit", "-qm", "other", "--allow-empty")
            os.makedirs(os.path.join(repo, "hams_shared"))  # a checkout in the work tree, whatever it holds, is not a commit
            self.assertFalse(run_linters.pin_moved(repo, "base"))
            _pin(repo, "2", "bump")
            self.assertTrue(run_linters.pin_moved(repo, "base"))

    # [@ANCHOR: test_a_moved_pin_counts_as_the_files_changed_between_the_two_commits]
    # Tests [@ANCHOR: run_linters:pin_changed_files]
    def test_a_moved_pin_counts_as_the_files_changed_between_the_two_commits(self):
        with tempfile.TemporaryDirectory() as shared:
            _git(shared, "init", "-q", "-b", "main")
            os.makedirs(os.path.join(shared, "tools"))
            heads = []
            for text in ("1", "2"):
                with open(os.path.join(shared, "tools", "check_a.py"), "w", encoding="utf-8") as handle:
                    handle.write(text)
                _git(shared, "add", "-A")
                _git(shared, "commit", "-qm", text)
                heads.append(run_linters._git_lines(shared, "rev-parse", "HEAD")[0])
            self.assertEqual(run_linters.pin_changed_files(shared, heads), {os.path.join(shared, "tools/check_a.py")})
            self.assertIsNone(run_linters.pin_changed_files(shared, ("9" * 40, heads[1])))


if __name__ == "__main__":
    unittest.main()
