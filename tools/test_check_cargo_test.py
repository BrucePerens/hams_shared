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

    def test_list_entries_are_relative_and_unique(self):
        self.assertEqual(len(set(chk.TEST_CRATES)), len(chk.TEST_CRATES))
        self.assertFalse([c for c in chk.TEST_CRATES if os.path.isabs(c)])


class NarrowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)

    def _write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _crate(self, name, deps=(), source=""):
        body = f'[package]\nname = "{os.path.basename(name)}"\n[dependencies]\n'
        body += "".join(f'd{i} = {{ path = "{d}" }}\n' for i, d in enumerate(deps))
        self._write(f"{name}/Cargo.toml", body)
        self._write(f"{name}/src/lib.rs", source)
        return os.path.join(self.root, name)

    def _narrow(self, tested, universe, changed_rel):
        kept = chk.narrow([(self.root, c) for c in tested], universe, [os.path.join(self.root, changed_rel)])
        return [os.path.basename(crate) for _root, crate in kept]

    def test_a_change_in_an_untested_crate_runs_only_its_users(self):
        big = self._crate("d/big")
        user = self._crate("d/user", deps=["../big"])
        other = self._crate("d/other")
        self.assertEqual(self._narrow([user, other], [big, user, other], "d/big/src/lib.rs"), ["user"])

    def test_a_change_outside_every_crate_runs_everything(self):
        other = self._crate("d/other")
        self.assertEqual(self._narrow([other], [other], "d/loose/x.rs"), ["other"])

    def test_a_file_read_across_crates_selects_the_reader(self):
        relay = self._crate("d/relay")
        reads = self._crate("d/reads", source='const A: &str = include_str!("../../relay/src/lib.rs");\n')
        joins = self._crate("d/joins", source='let p = dir().join("../relay/certs/a.pem");\n')
        whole = self._crate("d/whole", source='let r = Path::new(env!("CARGO_MANIFEST_DIR"))\n    .join("../..");\n')
        alone = self._crate("d/alone", source='let s = x.starts_with("../");\n')
        crates = [relay, reads, joins, whole, alone]
        self.assertEqual(self._narrow(crates[1:], crates, "d/relay/src/lib.rs"), ["reads", "whole"])
        self.assertEqual(self._narrow(crates[1:], crates, "d/relay/certs/a.pem"), ["joins", "whole"])

    def test_a_virtual_workspace_follows_its_members_dependencies(self):
        big = self._crate("d/big")
        member = self._crate("d/space/crates/m", deps=["../../../big"])
        self._write("d/space/Cargo.toml", '[workspace]\nmembers = ["crates/*"]\n')
        space = os.path.join(self.root, "d/space")
        self.assertEqual(self._narrow([space], [big, member], "d/big/src/lib.rs"), ["space"])


if __name__ == "__main__":
    unittest.main()
