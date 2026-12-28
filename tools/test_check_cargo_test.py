#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for check_cargo_test.py: the command line per manifest kind, and that every TEST_CRATES entry is a relative path."""

import os
import shutil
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

    def test_the_protocol_models_run_in_release_two_at_a_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            crate = os.path.join(tmp, "daemons", "radioctl", "models", "tx_protocol")
            os.makedirs(crate)
            with open(os.path.join(crate, "Cargo.toml"), "w", encoding="utf-8") as f:
                f.write('[package]\nname = "tx_protocol_models"\n\n[workspace]\n')
            self.assertEqual(
                chk.test_command(crate), ["cargo", "test", "--release", "--", "--test-threads", "2"]
            )
        self.assertIn("daemons/radioctl/models/tx_protocol", chk.TEST_CRATES)
        self.assertIn("daemons/shack_console", chk.TEST_CRATES)

    # Tests [@ANCHOR: tools:check_cargo_test_run]
    def test_two_checkouts_sharing_the_cargo_cache_each_test_their_own_sources(self):
        """The binary bakes in its manifest directory: built in place in one shared directory, the second checkout ran the first one's."""
        with tempfile.TemporaryDirectory() as tmp:
            def checkout(name, expected):
                root = os.path.join(tmp, name, "hams_open")
                os.makedirs(os.path.join(root, "daemons", "a", "src"))
                files = {
                    "daemons/a/Cargo.toml": '[package]\nname = "a"\nversion = "0.1.0"\nedition = "2021"\n\n[workspace]\n',
                    "daemons/a/expected.txt": expected,
                    "daemons/a/src/lib.rs": '#[test]\nfn reads_its_own_file() {\n    let p = concat!(env!("CARGO_MANIFEST_DIR"), "/expected.txt");\n'
                                            '    assert_eq!(std::fs::read_to_string(p).unwrap(), "' + expected + '");\n}\n',
                }
                for rel, text in files.items():
                    with open(os.path.join(root, rel), "w", encoding="utf-8") as f:
                        f.write(text)
                return root

            newer_first = [checkout("two", "two"), checkout("one", "one")]
            shared = os.path.join(tmp, "cache", "hams-lint-cargo", "shared")
            for root in (newer_first[1], newer_first[0]):
                environ = dict(os.environ, XDG_CACHE_HOME=os.path.join(tmp, "cache"), CARGO_TARGET_DIR=shared, HAMS_LINT_CARGO_MANAGED=shared, HAMS_LINT_FREE_FLOOR_GB="0")
                environ.pop("HAMS_LINT_NO_CACHE", None)
                self.assertFalse(chk.run_tests([(root, os.path.join(root, "daemons", "a"))], [root], environ))
                self.assertNotEqual(environ["CARGO_TARGET_DIR"], shared)
                shutil.rmtree(root)  # a merge's worktree is removed after its lint

    def test_list_entries_are_relative_and_unique(self):
        self.assertEqual(len(set(chk.TEST_CRATES)), len(chk.TEST_CRATES))
        self.assertFalse([c for c in chk.TEST_CRATES if os.path.isabs(c)])


if __name__ == "__main__":
    unittest.main()
