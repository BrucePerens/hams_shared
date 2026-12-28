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


if __name__ == "__main__":
    unittest.main()
