#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for check_cargo_test.py: the command line per manifest kind, and that every TEST_CRATES entry is a relative path."""

import os
import tempfile
import unittest

import check_cargo_test as chk  # noqa: E402


class CommandTests(unittest.TestCase):
    def _command(self, manifest):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "Cargo.toml"), "w", encoding="utf-8") as f:
                f.write(manifest)
            return chk.test_command(tmp)

    def test_package_crate_runs_plain_cargo_test(self):
        self.assertEqual(self._command('[package]\nname = "a"\n'), ["cargo", "test"])

    def test_virtual_workspace_runs_the_whole_workspace(self):
        self.assertEqual(self._command('[workspace]\nmembers = ["a"]\n'), ["cargo", "test", "--workspace"])

    def test_list_entries_are_relative_and_unique(self):
        self.assertEqual(len(set(chk.TEST_CRATES)), len(chk.TEST_CRATES))
        self.assertFalse([c for c in chk.TEST_CRATES if os.path.isabs(c)])


if __name__ == "__main__":
    unittest.main()
