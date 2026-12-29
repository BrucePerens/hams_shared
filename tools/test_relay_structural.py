#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Tests for relay_structural.py, the lint step that runs the relay's fast structural `cargo test` group. A fake `cargo` on PATH answers the version, list and
test commands, so no Rust build is needed; the crate tree is a real throwaway directory of manifests.

Tests [@ANCHOR: relay_structural:watched_dirs]
Tests [@ANCHOR: relay_structural:cargo_command]
Tests [@ANCHOR: relay_structural:listed_tests]
Tests [@ANCHOR: relay_structural:unmatched_filters]
Tests [@ANCHOR: relay_structural:passed_count]
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)

import lint_cache  # noqa: E402
import relay_structural as rs  # noqa: E402

LISTING = "\n".join("%s: test" % name for name in (
    "exposure_tests::a", "path_inventory_scan_tests::b", "key_material_scan_tests::c", "keying_scan_tests::d", "supervisor_scan_tests::e",
    "certificate_cull_source_scan_tests::f", "demo_lock::tests::g", "relay_manuals::tests::no_manual_is_compiled_into_the_relay",
    "data_dir::tests::h", "other::unrelated")) + "\n\n10 tests, 0 benchmarks\n"


class OpenTreeTests(unittest.TestCase):
    def test_the_hams_open_beside_the_checkout_is_named_and_none_when_absent(self):
        job = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, job, True)
        repo = os.path.join(job, "hams_com")
        os.makedirs(repo)
        self.assertIsNone(rs.open_tree(repo))
        os.makedirs(os.path.join(job, "hams_open"))
        self.assertEqual(rs.open_tree(repo), os.path.join(job, "hams_open"))


class StepScopeTests(unittest.TestCase):
    def test_the_step_files_named_in_run_linters_exist(self):
        import run_linters

        here = os.path.dirname(os.path.abspath(__file__))
        for name in run_linters.RELAY_STEP_TOOLS:
            self.assertTrue(os.path.isfile(os.path.join(here, name)), name)


class ReuseTests(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.cache = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.addCleanup(shutil.rmtree, self.cache, True)
        relay = os.path.join(self.repo, rs.RELAY_REL)
        os.makedirs(os.path.join(relay, "src"))
        for name, text in (("Cargo.toml", "[package]\nname='hams_local_relay'\nversion='0.1.0'\n"), (os.path.join("src", "main.rs"), "fn main() {}\n")):
            with open(os.path.join(relay, name), "w") as handle:
                handle.write(text)
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
        self.old_cache = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = self.cache
        self.addCleanup(self.restore)
        plain = mock.patch.dict(os.environ, {"HAMS_LINT_RELAY_OVERLAY": "0"})  # these tests replace _run_group, the plain shared-directory path
        plain.start()
        self.addCleanup(plain.stop)

    def restore(self):
        if self.old_cache is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = self.old_cache

    def git(self, *args):
        subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)

    def test_the_key_follows_the_relay_content_and_refuses_a_dirty_tree(self):
        key = rs.input_key(self.repo)
        self.assertTrue(key)
        self.assertEqual(rs.input_key(self.repo), key)
        path = os.path.join(self.repo, rs.RELAY_REL, "src", "main.rs")
        with open(path, "a") as handle:
            handle.write("// edit\n")
        self.assertIsNone(rs.input_key(self.repo))
        self.git("commit", "-qam", "edit", "--author=t <t@t>")
        self.assertNotEqual(rs.input_key(self.repo), key)

    def test_a_recorded_pass_for_the_same_key_skips_the_cargo_run(self):
        calls = []
        original = rs._run_group
        rs._run_group = lambda *args: calls.append(args) or 0
        self.addCleanup(setattr, rs, "_run_group", original)
        self.assertEqual(rs.main([self.repo]), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(rs.main([self.repo]), 0)
        self.assertEqual(len(calls), 1)  # the second run reused the pass

    def test_a_failure_is_not_recorded(self):
        calls = []
        original = rs._run_group
        rs._run_group = lambda *args: calls.append(args) or 1
        self.addCleanup(setattr, rs, "_run_group", original)
        self.assertEqual(rs.main([self.repo]), 1)
        self.assertEqual(rs.main([self.repo]), 1)
        self.assertEqual(len(calls), 2)


FAKE_CARGO = """#!/bin/sh
case "$1" in
  --version) echo cargo-fake; exit 0;;
esac
echo "$@" >> "$CARGO_TARGET_DIR/log"
if echo "$@" | grep -q -- --list; then
cat <<'EOT'
%s
EOT
else
  echo "test result: ok. 10 passed; 0 failed"
fi
"""


class OverlayTests(unittest.TestCase):
    """The group run through a warm_build overlay with a fake `cargo` that logs its calls into its target directory."""

    def setUp(self):
        import warm_build

        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cache = os.path.join(self.tmp, "cache")
        os.makedirs(self.cache)
        if not self._probe(warm_build):
            self.skipTest("unprivileged overlay mounts are not available here")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, rs.RELAY_REL, "src"))
        with open(os.path.join(self.repo, rs.RELAY_REL, "Cargo.toml"), "w") as handle:
            handle.write("[package]\nname='hams_local_relay'\nversion='0.1.0'\n")
        with open(os.path.join(self.repo, rs.RELAY_REL, "src", "main.rs"), "w") as handle:
            handle.write("fn main() {}\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "cargo"), "w") as handle:
            handle.write(FAKE_CARGO % LISTING.strip())
        os.chmod(os.path.join(self.bin, "cargo"), 0o755)
        self.env = dict(os.environ, XDG_CACHE_HOME=self.cache, PATH=self.bin + os.pathsep + os.environ["PATH"])
        for name in ("HAMS_LINT_RELAY_OVERLAY", "CARGO_TARGET_DIR", "HAMS_LINT_NO_CACHE"):
            self.env.pop(name, None)  # the overlay is the default
        self.base = os.path.join(self.cache, "hams-lint-cargo")

    def _probe(self, warm_build):
        os.makedirs(os.path.join(self.cache, "hams-lint-cargo"), exist_ok=True)
        return warm_build.available(os.path.join(self.cache, "hams-lint-cargo"))

    def git(self, *args):
        subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)

    def run_step(self):
        return subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay_structural.py"), self.repo],
                              env=self.env, capture_output=True, text=True)

    def stack(self):
        names = os.listdir(self.base) if os.path.isdir(self.base) else []
        return [n for n in names if n.startswith("warm-relay") and not n.endswith((".lock", "-current"))]

    def test_main_runs_stack_up_in_the_overlay_and_a_pr_run_is_discarded(self):
        first = self.run_step()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("passed", first.stdout)
        self.assertEqual(len(self.stack()), 1)
        with open(os.path.join(self.repo, rs.RELAY_REL, "src", "main.rs"), "a") as handle:
            handle.write("// main moved\n")  # a new main commit (an identical tree would reuse the recorded pass instead)
        self.git("commit", "-qam", "next", "--author=t <t@t>")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        second = self.run_step()  # exactly origin/main: promoted too
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        layers = self.stack()
        self.assertEqual(len(layers), 2)
        with open(os.path.join(self.repo, rs.RELAY_REL, "src", "main.rs"), "a") as handle:
            handle.write("// a pull request edit\n")
        third = self.run_step()
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        self.assertEqual(sorted(self.stack()), sorted(layers))  # not main: its upper was thrown away

    def test_with_no_base_a_pr_run_builds_the_base_from_origin_main_not_from_itself(self):
        main_rs = os.path.join(self.repo, rs.RELAY_REL, "src", "main.rs")
        with open(main_rs, "a") as handle:
            handle.write("// a pull request edit\n")
        done = self.run_step()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("building it from origin/main", done.stdout)
        layers = self.stack()
        self.assertEqual(len(layers), 1)
        built = os.path.join(self.base, layers[0], "work", rs.RELAY_REL, "src", "main.rs")
        self.assertTrue(os.path.exists(built))
        self.assertNotIn("pull request edit", open(built).read())
        self.assertEqual(self.git_worktrees(), 1)  # the temporary main checkout is gone again

    def test_a_run_does_not_wait_for_another_runs_bootstrap(self):
        """The bootstrap lock held by another run (a cold build of ten minutes or more): this run goes on cold at once instead of queueing behind it."""
        import fcntl
        import threading

        key = "relaytest"
        os.makedirs(self.base, exist_ok=True)
        with open(os.path.join(self.base, key + ".bootstrap.lock"), "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            worker = threading.Thread(target=rs._bootstrap_base, args=(self.base, key, self.repo, self.env), daemon=True)
            worker.start()
            worker.join(10)
            blocked = worker.is_alive()
        worker.join(10)
        self.assertFalse(blocked, "_bootstrap_base waited on a bootstrap lock held by another run")
        self.assertEqual(self.stack(), [])

    def git_worktrees(self):
        out = subprocess.run(["git", "-C", self.repo, "worktree", "list"], capture_output=True, text=True).stdout
        return len(out.strip().splitlines())

    def test_the_overlay_is_the_default_and_its_layers_live_in_the_disk_base(self):
        import ram_dirs

        done = self.run_step()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(len(self.stack()), 1)
        self.assertEqual(self.base, lint_cache.cargo_base(self.env))
        self.assertFalse(ram_dirs.under_ram_root(self.base, environ=self.env))
        self.assertFalse([n for n in os.listdir(self.base) if n.startswith("relay-structural-")], "the plain shared directory was not used")

    def test_the_bootstrap_checkout_is_made_beside_the_base_and_removed(self):
        made = []
        real = tempfile.mkdtemp

        def record(*args, **kwargs):
            made.append(real(*args, **kwargs))
            return made[-1]

        os.makedirs(self.base, exist_ok=True)
        with mock.patch.object(rs.tempfile, "mkdtemp", record), mock.patch.object(rs, "_overlay_run", lambda *args: 0):
            rs._bootstrap_base(self.base, "relaytest", self.repo, self.env)
        self.assertEqual(len(made), 1)
        self.assertEqual(os.path.dirname(made[0]), self.cache)
        self.assertTrue(os.path.basename(made[0]).startswith("hams-relay-base-"))
        self.assertFalse(os.path.exists(made[0]))
        self.assertEqual(self.git_worktrees(), 1)

    def test_the_overlay_can_be_turned_off(self):
        self.env["HAMS_LINT_RELAY_OVERLAY"] = "0"
        done = self.run_step()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse([n for n in os.listdir(self.base) if n.startswith("warm-")] if os.path.isdir(self.base) else [])


class BuildSlotTests(unittest.TestCase):
    # Tests [@ANCHOR: relay_structural:build_slot]
    # [@ANCHOR: test_a_third_relay_build_waits_for_a_slot_and_the_wait_is_reported]
    def test_a_third_relay_build_waits_for_a_slot_and_the_wait_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            wait_file = os.path.join(tmp, "wait")
            env = {"XDG_CACHE_HOME": tmp, "HAMS_LINT_LOCK_WAIT_FILE": wait_file, "CARGO_BUILD_JOBS": "2"}
            first, second = rs.build_slot(env), rs.build_slot(env)
            jobs = first.__enter__()["CARGO_BUILD_JOBS"]
            second.__enter__()
            self.addCleanup(second.__exit__, None, None, None)
            self.assertEqual(jobs, str(max(2, min(rs.BUILD_JOBS, (os.cpu_count() or 1) // 4))))
            self.assertFalse(os.path.exists(wait_file))  # a free slot is no wait
            waits = []

            def release_one(_seconds):
                waits.append(open(wait_file).read())
                first.__exit__(None, None, None)

            with mock.patch.object(rs, "_sleep", release_one), rs.build_slot(env):
                self.assertEqual(len(waits), 1)
                self.assertEqual(len(waits[0].split()), 1)  # the wait was open while it waited
                self.assertEqual(len(open(wait_file).read().split()), 2)  # and closed once it had a slot


class PureTests(unittest.TestCase):
    def test_the_command_names_the_features_the_binary_and_every_filter(self):
        command = rs.cargo_command()
        self.assertEqual(command[:7], ["cargo", "test", "--locked", "--features", rs.FEATURES, "--bin", rs.BIN])
        self.assertEqual(command[command.index("--") + 1:], list(rs.STRUCTURAL_FILTERS))
        self.assertEqual(rs.cargo_command(("x",), list_only=True)[-2:], ["--list", "x"])

    def test_listing_and_counting_read_cargo_output(self):
        self.assertEqual(rs.listed_tests(LISTING)[0], "exposure_tests::a")
        self.assertEqual(len(rs.listed_tests(LISTING)), 10)
        self.assertEqual(rs.passed_count("test result: ok. 12 passed; 0 failed\ntest result: ok. 3 passed; 0 failed\n"), 15)
        self.assertEqual(rs.passed_count("nothing"), 0)

    def test_a_filter_that_matches_nothing_is_reported_and_the_real_group_matches_the_listing(self):
        tests = rs.listed_tests(LISTING)
        self.assertEqual(rs.unmatched_filters(tests), [])
        self.assertEqual(rs.unmatched_filters(tests[:3]), [f for f in rs.STRUCTURAL_FILTERS if not any(f in t for t in tests[:3])])
        self.assertEqual(rs.unmatched_filters(tests, ("gone::",)), ["gone::"])

    def test_the_group_names_the_tests_that_failed_on_2026_11_08(self):
        names = " ".join(rs.STRUCTURAL_FILTERS)
        for needle in ("demo_lock::", "relay_manuals::", "key_material_scan_tests::", "path_inventory_scan_tests::", "data_dir::", "exposure_tests::"):
            self.assertIn(needle, names)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="relaystruct-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def crate(self, rel, deps=()):
        directory = os.path.join(self.root, "repo", rel)
        os.makedirs(directory, exist_ok=True)
        lines = ['[package]', 'name = "%s"' % os.path.basename(rel), 'version = "0.1.0"', "", "[dependencies]"]
        for dep in deps:
            lines.append('%s = { path = "%s" }' % (os.path.basename(dep), os.path.relpath(os.path.join(self.root, "repo", dep), directory)))
        with open(os.path.join(directory, "Cargo.toml"), "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        return directory


class WatchedDirsTests(Fixture):
    def test_the_relay_its_path_dependencies_and_its_dependents_are_watched(self):
        lib = self.crate("daemons/lib_of_relay")
        relay = self.crate("daemons/hams_local_relay", deps=["daemons/lib_of_relay"])
        console = self.crate("daemons/shack_console", deps=["daemons/hams_local_relay"])
        self.crate("daemons/unrelated")
        found = rs.watched_dirs(os.path.join(self.root, "repo"))
        self.assertEqual(found, sorted([lib, relay, console]))

    def test_a_repository_without_the_relay_watches_nothing(self):
        self.crate("daemons/other")
        self.assertEqual(rs.watched_dirs(os.path.join(self.root, "repo")), [])


class MainTests(Fixture):
    def setUp(self):
        super().setUp()
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(lint_cache.FULL_RUN_ENV, None)  # a full lint run sets it, and it changes the slot and target directory names
        os.environ["HAMS_LINT_RELAY_OVERLAY"] = "0"  # these tests check the plain shared-directory path (OverlayTests the default)
        os.environ["HAMS_LINT_FREE_FLOOR_GB"] = "0"  # the cache is in a temporary directory, which may be a small tmpfs

    def run_main(self, listing, test_exit=0, with_relay=True):
        bin_dir = os.path.join(self.root, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        with open(os.path.join(self.root, "listing.txt"), "w", encoding="utf-8") as handle:
            handle.write(listing)
        record = os.path.join(self.root, "calls.txt")
        fake = os.path.join(bin_dir, "cargo")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write(
                '#!/bin/sh\n'
                'if [ "$1" = "--version" ]; then echo cargo; exit 0; fi\n'
                'echo "$@ target=$CARGO_TARGET_DIR cwd=$(pwd -P)" >> %s\n'
                'case "$*" in *--list*) cat %s; exit 0;; esac\n'
                'echo "test result: ok. 7 passed; 0 failed"\nexit %d\n' % (record, os.path.join(self.root, "listing.txt"), test_exit))
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
        if with_relay:
            self.crate("daemons/hams_local_relay")
        env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"], XDG_CACHE_HOME=os.path.join(self.root, "cache"), HAMS_LINT_SLOT="2")
        done = subprocess.run([sys.executable, os.path.join(HERE, "relay_structural.py"), os.path.join(self.root, "repo")], capture_output=True, text=True, env=env)
        calls = open(record, encoding="utf-8").read().splitlines() if os.path.exists(record) else []
        return done, calls

    def test_a_good_group_lists_then_runs_in_the_slots_cargo_directory(self):
        done, calls = self.run_main(LISTING)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(len(calls), 2)
        self.assertIn("--list", calls[0])
        self.assertNotIn("exposure_tests::", calls[0], "the listing is of every test, so a filter that matches nothing shows")
        self.assertNotIn("--list", calls[1])
        self.assertIn("relay-structural", calls[1])
        self.assertIn("-s2", calls[1], "one Cargo directory per lint slot")
        self.assertIn("relay structural tests: 7 tests of %d filters passed" % len(rs.STRUCTURAL_FILTERS), done.stdout)

    # Tests [@ANCHOR: lint_cache:work_checkout]
    def test_two_checkouts_build_from_the_same_fixed_directory_and_the_second_sees_its_own_files(self):
        first, calls_one = self.run_main(LISTING)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second_repo = os.path.join(self.root, "repo2")
        shutil.copytree(os.path.join(self.root, "repo"), second_repo)
        with open(os.path.join(second_repo, "daemons", "hams_local_relay", "changed.rs"), "w", encoding="utf-8") as handle:
            handle.write("second")
        env = dict(os.environ, PATH=os.path.join(self.root, "bin") + os.pathsep + os.environ["PATH"],
                   XDG_CACHE_HOME=os.path.join(self.root, "cache"), HAMS_LINT_SLOT="2")
        done = subprocess.run([sys.executable, os.path.join(HERE, "relay_structural.py"), second_repo], capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        calls_two = open(os.path.join(self.root, "calls.txt"), encoding="utf-8").read().splitlines()[len(calls_one):]
        cwd_one = calls_one[0].split("cwd=")[1]
        self.assertEqual(calls_two[0].split("cwd=")[1], cwd_one, "the same directory for a different checkout")
        self.assertNotEqual(os.path.dirname(os.path.dirname(cwd_one)), os.path.join(self.root, "repo"))
        self.assertIn(os.path.join("hams-lint", "work"), cwd_one)
        self.assertTrue(os.path.isfile(os.path.join(cwd_one, "changed.rs")), "the copy holds the second checkout's file")

    def test_an_explicit_cargo_target_dir_builds_in_the_checkout(self):
        bin_dir = os.path.join(self.root, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        with open(os.path.join(self.root, "listing.txt"), "w", encoding="utf-8") as handle:
            handle.write(LISTING)
        fake = os.path.join(bin_dir, "cargo")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\nif [ "$1" = "--version" ]; then echo cargo; exit 0; fi\n'
                         'echo "cwd=$(pwd -P)" >> %s\ncase "$*" in *--list*) cat %s; exit 0;; esac\necho "test result: ok. 7 passed"\n'
                         % (os.path.join(self.root, "calls.txt"), os.path.join(self.root, "listing.txt")))
        os.chmod(fake, 0o755)
        relay = self.crate("daemons/hams_local_relay")
        env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"], XDG_CACHE_HOME=os.path.join(self.root, "cache"),
                   CARGO_TARGET_DIR=os.path.join(self.root, "mine"))
        done = subprocess.run([sys.executable, os.path.join(HERE, "relay_structural.py"), os.path.join(self.root, "repo")], capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(open(os.path.join(self.root, "calls.txt"), encoding="utf-8").read().split(), ["cwd=" + relay] * 2)

    def test_a_busy_build_directory_fails_the_step_with_a_message_instead_of_waiting_forever(self):
        self.crate("daemons/hams_local_relay")
        cache = os.path.join(self.root, "cache")
        env = dict(os.environ, XDG_CACHE_HOME=cache, HAMS_LINT_CARGO_LOCK_WAIT="0.1")
        env.pop("CARGO_TARGET_DIR", None)
        env.pop("HAMS_LINT_NO_CACHE", None)
        with lint_cache.named_cargo_session(rs.SESSION_NAME, dict(env)):
            done = subprocess.run([sys.executable, os.path.join(HERE, "relay_structural.py"), os.path.join(self.root, "repo")], capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("stayed locked", done.stdout)

    def test_a_group_that_shrank_fails_before_running_anything(self):
        done, calls = self.run_main("exposure_tests::a: test\n")
        self.assertEqual(done.returncode, 1)
        self.assertIn("match no test", done.stdout)
        self.assertEqual(len(calls), 1, "only the listing ran")

    def test_a_failing_test_fails_the_step_and_shows_the_output(self):
        done, _calls = self.run_main(LISTING, test_exit=101)
        self.assertEqual(done.returncode, 1)
        self.assertIn("relay structural tests failed", done.stdout)

    def test_a_repository_without_the_relay_says_so(self):
        os.makedirs(os.path.join(self.root, "repo"), exist_ok=True)
        done, calls = self.run_main(LISTING, with_relay=False)
        self.assertEqual(done.returncode, 0)
        self.assertIn("no relay crate", done.stdout)
        self.assertEqual(calls, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
