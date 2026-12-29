#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for lint_cache: the cargo target budget (LRU pruning by unit within one directory's cap, a free-space floor that only
warns and keeps a new directory from being made, no eviction of warm directories), the
locking, the managed-directory rule and the per-file result cache (a changed file never reads an old entry)."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

import lint_cache


def make_unit(profile, crate, unit_hash, size, age_seconds, incremental=0):
    """A fake compilation unit: deps/, .fingerprint/ and build/ files sharing one hash, last used age_seconds ago."""
    when = time.time() - age_seconds
    paths = [
        os.path.join(profile, "deps", f"lib{crate}-{unit_hash}.rlib"),
        os.path.join(profile, "deps", f"{crate}-{unit_hash}.d"),
        os.path.join(profile, ".fingerprint", f"{crate}-{unit_hash}", "lib-x"),
        os.path.join(profile, "build", f"{crate}-{unit_hash}", "output"),
    ]
    if incremental:
        paths.append(os.path.join(profile, "incremental", f"{crate}-{unit_hash}", "s-1", "dep-graph.bin"))
    for index, path in enumerate(paths):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"x" * (size if index == 0 else 10) if index != 4 else b"i" * incremental)
        os.utime(path, (when, when))
    return paths


def locked_free(path):
    """True when nobody holds the exclusive lock beside `path`."""
    with lint_cache.locked(path, wait=False) as held:
        return held


CURRENT = "1.96.0-fa990aef"  # a toolchain_id; the managed directories' names hold one
OTHER = "1.95.0-0badc0de"


class RamCargoBaseTest(unittest.TestCase):
    """The lint Cargo caches live on the disk, never in RAM (2026-12-29); a directory an older version left in RAM is moved to the disk."""

    def setUp(self):
        import ram_dirs
        self.ram_dirs = ram_dirs
        ram_dirs._warned.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "shm")
        os.makedirs(self.root)
        self.environ = {"HAMS_RAM_ROOT": self.root, "HAMS_RAM_DIRS": "1", "HOME": self._tmp.name, "HAMS_LINT_FREE_FLOOR_GB": "0"}
        self.disk = os.path.join(self._tmp.name, "disk", "hams-lint-cargo")  # the disk base of the adopt_ram_dir tests

    # Tests [@ANCHOR: lint_cache:cargo_base]
    # Tests [@ANCHOR: lint_cache:disk_cargo_base]
    def test_the_cargo_base_is_on_the_disk_even_when_ram_has_room(self):
        with unittest.mock.patch.object(self.ram_dirs, "free_gb", return_value=500):
            base = lint_cache.cargo_base(self.environ)
            self.assertEqual(base, lint_cache.disk_cargo_base(self.environ))
            self.assertFalse(lint_cache.in_ram(base, self.environ))
            self.assertFalse(base.startswith(self.root + os.sep))
            named = dict(self.environ, XDG_CACHE_HOME=os.path.join(self._tmp.name, "c"))
            self.assertEqual(lint_cache.cargo_base(named), os.path.join(self._tmp.name, "c", "hams-lint-cargo"))
        self.assertTrue(lint_cache.disk_cargo_base(self.environ).endswith(os.path.join(".cache", "hams-lint-cargo")) or
                        "hams-lint-cargo" in lint_cache.disk_cargo_base(self.environ))

    # Tests [@ANCHOR: lint_cache:cargo_bases]
    def test_show_prune_and_clear_see_the_ram_base_only_when_it_exists(self):
        disk = lint_cache.disk_cargo_base(self.environ)
        self.assertEqual(lint_cache.cargo_bases(self.environ), [disk])
        os.makedirs(os.path.join(self.root, "hams-lint-cargo"))
        self.assertEqual(lint_cache.cargo_bases(self.environ), [os.path.join(self.root, "hams-lint-cargo"), disk])
        self.assertEqual(lint_cache.cargo_bases(dict(self.environ, XDG_CACHE_HOME="/x")), ["/x/hams-lint-cargo"])

    # Tests [@ANCHOR: lint_cache:in_ram]
    def test_a_path_below_the_ram_root_is_in_ram(self):
        self.assertTrue(lint_cache.in_ram(os.path.join(self.root, "hams-lint-cargo", "a"), self.environ))
        self.assertFalse(lint_cache.in_ram(os.path.join(self._tmp.name, "a"), self.environ))

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_the_disk_floor_applies_and_a_disk_under_it_only_warns(self):
        target = os.path.join(self.disk, f"repo-{CURRENT}")
        make_unit(os.path.join(target, "debug"), "a", "0123456789abcdef", 1000, 10)
        environ = dict(self.environ, HAMS_RAM_MIN_FREE_GB="20", HAMS_LINT_FREE_FLOOR_GB="30")
        with unittest.mock.patch.object(lint_cache, "free_bytes", return_value=25 * lint_cache.GB):
            lines = lint_cache.prepare_cargo_target(target, environ)
        self.assertTrue(any("(floor 30 GB)" in line for line in lines), lines)
        self.assertTrue(any("WARNING" in line and "free-space floor" in line for line in lines), lines)
        self.assertFalse(any("pruned" in line or "cleared" in line or "lint cache: removed" in line for line in lines), lines)
        self.assertGreater(lint_cache.dir_bytes(target), 1000)

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_a_named_session_in_slot_3_has_its_own_directory_on_the_disk(self):
        environ = dict(self.environ, HAMS_LINT_SLOT="3", XDG_CACHE_HOME=os.path.join(self._tmp.name, "disk"))
        lines = []
        with unittest.mock.patch.object(self.ram_dirs, "free_gb", return_value=50), unittest.mock.patch.object(lint_cache, "toolchain_id", return_value="t1"):
            with lint_cache.named_cargo_session("relay-export-test", environ, log=lines.append) as target:
                pass
        self.assertEqual(target, os.path.join(self.disk, "relay-export-test-t1-s3"))
        self.assertFalse(any("RAM cache" in line for line in lines), lines)
        self.assertFalse(os.path.exists(os.path.join(self.root, "hams-lint-cargo")))

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_preparing_a_lint_build_leaves_the_ram_root_to_ram_dirs(self):
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait()
        dead = self.ram_dirs.claim(os.path.join(self.root, "hams-cargo-target-crashed"), pid=finished.pid)
        target = os.path.join(self.disk, f"repo-{CURRENT}")
        lines = []
        lint_cache.prepare_cargo_target(target, self.environ, log=lines.append)
        self.assertTrue(os.path.exists(dead), "ram_dirs.gc removes a dead job's directory, not the lint cache")
        self.assertFalse(os.path.exists(os.path.join(self.root, "hams-ram-usage.json")))
        self.assertFalse(any("RAM" in line for line in lines), lines)

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_only_another_toolchains_directory_goes_by_age(self):
        target = os.path.join(self.disk, f"repo-{CURRENT}")
        same = os.path.join(self.disk, f"other-{CURRENT}-s2")
        stale = os.path.join(self.disk, f"repo-{OTHER}")
        layer = os.path.join(self.disk, "warm-relayabc-0001")
        for path in (target, same, stale, layer):
            os.makedirs(path)
        long_ago = time.time() - 100 * 86400
        for path in (same, stale, layer):
            os.utime(path, (long_ago, long_ago))
        with unittest.mock.patch.object(lint_cache, "toolchain_id", return_value=CURRENT):
            lines = lint_cache.prepare_cargo_target(target, self.environ)
        self.assertFalse(os.path.exists(stale), lines)
        self.assertTrue(any(f"removed repo-{OTHER} (another toolchain's" in line for line in lines), lines)
        self.assertTrue(os.path.isdir(same) and os.path.isdir(layer), "a warm directory of the current toolchain or a warm_build layer stays")

    def adopt(self, target, environ=None):
        said = []
        return lint_cache.adopt_ram_dir(target, self.environ if environ is None else environ, said.append), said

    def ram_build(self, name):
        old = os.path.join(self.root, "hams-lint-cargo", name)
        make_unit(os.path.join(old, "debug"), "a", "0123456789abcdef", 1000, 10)
        return old

    # Tests [@ANCHOR: lint_cache:adopt_ram_dir]
    def test_a_warm_ram_directory_moves_to_an_empty_disk_target(self):
        name = f"repo-{CURRENT}"
        old = self.ram_build(name)
        target = os.path.join(self.disk, name)
        os.makedirs(target)
        open(os.path.join(target, ".last_used"), "w").close()  # a stamp alone is no build
        moved, said = self.adopt(target)
        self.assertTrue(moved, said)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.isfile(os.path.join(target, "debug", "deps", "liba-0123456789abcdef.rlib")))
        self.assertFalse(os.path.exists(target + ".from-ram"))
        self.assertTrue(any("moved the warm build" in line for line in said), said)
        self.assertEqual(self.adopt(target)[0], False)  # nothing left in RAM

    # Tests [@ANCHOR: lint_cache:adopt_ram_dir]
    def test_a_ram_directory_whose_lock_is_held_stays_where_it_is(self):
        name = f"repo-{CURRENT}"
        old = self.ram_build(name)
        target = os.path.join(self.disk, name)
        os.makedirs(target)
        with lint_cache.locked(old, wait=False) as held:  # a check still builds in it
            self.assertTrue(held)
            self.assertEqual(self.adopt(target)[0], False)
        self.assertTrue(os.path.isfile(os.path.join(old, "debug", "deps", "liba-0123456789abcdef.rlib")))
        self.assertEqual(os.listdir(target), [])
        self.assertTrue(self.adopt(target)[0])  # the next run moves it

    # Tests [@ANCHOR: lint_cache:adopt_ram_dir]
    def test_a_disk_target_that_holds_a_build_is_never_replaced(self):
        name = f"repo-{CURRENT}"
        old = self.ram_build(name)
        target = os.path.join(self.disk, name)
        mine = make_unit(os.path.join(target, "debug"), "b", "fedcba9876543210", 500, 10)
        self.assertEqual(self.adopt(target)[0], False)
        self.assertTrue(all(os.path.exists(p) for p in mine))
        self.assertTrue(os.path.isdir(old))
        self.assertFalse(os.path.exists(os.path.join(target, "debug", "deps", "liba-0123456789abcdef.rlib")))

    # Tests [@ANCHOR: lint_cache:adopt_ram_dir]
    def test_a_named_cache_location_never_adopts_from_ram(self):
        name = f"repo-{CURRENT}"
        old = self.ram_build(name)
        target = os.path.join(self.disk, name)
        os.makedirs(target)
        self.assertEqual(self.adopt(target, dict(self.environ, XDG_CACHE_HOME=os.path.dirname(self.disk)))[0], False)
        self.assertTrue(os.path.isdir(old))

    # Tests [@ANCHOR: lint_cache:adopt_ram_dir]
    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_preparing_a_new_disk_directory_adopts_its_ram_predecessor(self):
        name = f"repo-{CURRENT}"
        old = self.ram_build(name)
        target = os.path.join(self.disk, name)
        lines = lint_cache.prepare_cargo_target(target, self.environ)
        self.assertFalse(os.path.exists(old), lines)
        self.assertTrue(os.path.isfile(os.path.join(target, "debug", "deps", "liba-0123456789abcdef.rlib")))
        self.assertTrue(os.path.exists(os.path.join(target, ".last_used")))


class NoEvictionTest(unittest.TestCase):
    """Nothing removes a warm directory to make room (2026-12-29): `cargo_gb` caps each directory alone, a full disk only warns."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = os.path.join(self._tmp.name, "hams-lint-cargo")
        self.free = 10 ** 15  # fake free-space function: plenty unless a test lowers it
        patcher = unittest.mock.patch.object(lint_cache, "free_bytes", lambda _path: self.free)
        patcher.start()
        self.addCleanup(patcher.stop)
        toolchain = unittest.mock.patch.object(lint_cache, "toolchain_id", return_value=CURRENT)
        toolchain.start()
        self.addCleanup(toolchain.stop)

    def make(self, name, size, age):
        path = os.path.join(self.base, name)
        os.makedirs(path)
        with open(os.path.join(path, "blob"), "wb") as handle:
            handle.write(b"x" * size)
        stamp = os.path.join(path, ".last_used")
        open(stamp, "w").close()
        when = time.time() - age
        os.utime(stamp, (when, when))
        return path

    def prepare(self, own, budget_bytes, floor_bytes=0):
        budget = {"cargo_gb": budget_bytes / lint_cache.GB, "free_floor_gb": floor_bytes / lint_cache.GB, "results_mb": 1}
        return lint_cache.prepare_cargo_target(own, budget=budget, environ={})

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_a_tree_over_the_budget_loses_no_directory(self):
        own = self.make(f"own-{CURRENT}", 1000, 0)
        others = [self.make(f"{name}-{CURRENT}", 3000, age) for name, age in (("old", 5000), ("mid", 3000), ("new", 10))]
        lines = self.prepare(own, 4000)  # 10 kB in the tree against 4 kB: each directory is under its own cap
        self.assertTrue(all(os.path.exists(p) for p in others + [own]), lines)
        self.assertFalse(any("lint cache: removed" in line or "pruned" in line for line in lines), lines)

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_a_disk_under_the_floor_loses_no_directory_and_says_so(self):
        own = self.make(f"own-{CURRENT}", 1000, 0)
        old = self.make(f"old-{CURRENT}", 3000, 50 * 86400)
        self.free = 100
        lines = self.prepare(own, 10 ** 6, floor_bytes=2000)
        self.assertTrue(os.path.exists(old))
        self.assertEqual(lint_cache.dir_bytes(own), 1000)
        self.assertTrue(any(line.startswith("lint cache: WARNING: the disk is under its free-space floor") for line in lines), lines)

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_a_locked_directory_of_another_toolchain_is_not_removed_by_age(self):
        own = self.make(f"own-{CURRENT}", 1000, 0)
        busy = self.make(f"busy-{OTHER}", 3000, 30 * 86400)  # old enough to go, but a build holds it
        old = self.make(f"old-{OTHER}", 3000, 30 * 86400)
        with lint_cache.locked(busy, wait=False) as held:
            self.assertTrue(held)
            self.prepare(own, 10 ** 6)
        self.assertTrue(os.path.exists(busy))
        self.assertFalse(os.path.exists(old))

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_the_own_directory_is_capped_alone_whatever_the_others_hold(self):
        own = self.make(f"own-{CURRENT}", 4000, 0)
        busy = self.make(f"busy-{CURRENT}", 3000, 9000)
        lines = self.prepare(own, 5000)  # own 4 kB under its 5 kB cap: the 3 kB beside it take nothing from it
        self.assertTrue(os.path.exists(busy))
        self.assertEqual(lint_cache.dir_bytes(own), 4000)
        self.assertFalse(any("pruned" in line for line in lines), lines)

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_the_own_directory_over_its_cap_is_never_cleared(self):
        own = self.make(f"own-{CURRENT}", 4000, 0)  # 4 kB that are no build unit: pruning cannot take them
        lines = self.prepare(own, 2000)
        self.assertFalse(any("cleared" in line for line in lines), lines)
        self.assertEqual(lint_cache.dir_bytes(own), 4000)


class CargoBudgetTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.target = os.path.join(self._tmp.name, "hams-lint-cargo", "repo-1.0-abcd1234")
        self.profile = os.path.join(self.target, "debug")

    def test_under_budget_nothing_is_removed(self):
        paths = make_unit(self.profile, "a", "0123456789abcdef", 1000, 100)
        before, after, removed = lint_cache.prune_cargo_target(self.target, 10_000)
        self.assertEqual((removed, before, after), (0, before, before))
        self.assertTrue(all(os.path.exists(p) for p in paths))

    def test_prune_removes_least_recently_used_units_whole(self):
        old = make_unit(self.profile, "old", "aaaaaaaaaaaaaaaa", 4000, 5000)
        mid = make_unit(self.profile, "mid", "bbbbbbbbbbbbbbbb", 4000, 3000)
        new = make_unit(self.profile, "new", "cccccccccccccccc", 4000, 10)
        # 12 kB of payload against a 9 kB budget: the goal is 80 % = 7.2 kB, so the two oldest go.
        _before, after, removed = lint_cache.prune_cargo_target(self.target, 9000)
        self.assertEqual(removed, 2)
        self.assertFalse(any(os.path.exists(p) for p in old))
        self.assertFalse(any(os.path.exists(p) for p in mid))
        self.assertTrue(all(os.path.exists(p) for p in new))
        self.assertLessEqual(after, 9000)

    def test_incremental_data_goes_before_any_unit(self):
        unit = make_unit(self.profile, "a", "dddddddddddddddd", 1000, 9000, incremental=5000)
        _b, _a, removed = lint_cache.prune_cargo_target(self.target, 4000)
        self.assertEqual(removed, 1)
        self.assertFalse(os.path.exists(unit[4]))
        self.assertTrue(os.path.exists(unit[0]))

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_prepare_prunes_units_but_never_clears_when_pruning_cannot_reach_the_cap(self):
        make_unit(self.profile, "a", "eeeeeeeeeeeeeeee", 5000, 10)
        blob = os.path.join(self.target, "debug", "deps", "unhashed-blob")
        with open(blob, "wb") as handle:
            handle.write(b"z" * 7000)  # not a unit: pruning cannot remove it
        budget = {"cargo_gb": 6000 / lint_cache.GB, "free_floor_gb": 0, "results_mb": 1}
        lines = lint_cache.prepare_cargo_target(self.target, budget=budget, environ={})
        self.assertTrue(any("pruned 1 unit(s)" in line for line in lines), lines)
        self.assertFalse(any("cleared" in line for line in lines), lines)
        self.assertTrue(os.path.isfile(blob))

    # Tests [@ANCHOR: lint_cache:prepare_cargo_target]
    def test_free_space_floor_only_warns_and_prunes_nothing(self):
        unit = make_unit(self.profile, "a", "ffffffffffffffff", 1000, 10)
        budget = {"cargo_gb": 1, "free_floor_gb": 10 ** 9, "results_mb": 1}  # no machine has an exabyte free
        lines = lint_cache.prepare_cargo_target(self.target, budget=budget, environ={})
        self.assertFalse(any("pruned" in line for line in lines), lines)
        self.assertTrue(any("WARNING" in line for line in lines), lines)
        self.assertTrue(all(os.path.exists(p) for p in unit))

    def test_only_unused_directories_of_another_toolchain_are_dropped(self):
        base = os.path.dirname(self.target)
        stale = os.path.join(base, "repo-1.0.0-0badc0de")
        same = os.path.join(base, "other-1.1.0-abcd1234-s2")
        layer = os.path.join(base, "warm-relay0123-0001")
        fresh = os.path.join(base, "fresh-1.0.0-0badc0de")
        for path in (stale, same, layer, fresh, self.target):
            os.makedirs(path)
        long_ago = time.time() - 30 * 86400
        for path in (stale, same, layer, self.target):
            os.utime(path, (long_ago, long_ago))
        self.assertEqual(lint_cache.drop_unused_dirs(base, keep=self.target, current="1.1.0-abcd1234"), ["repo-1.0.0-0badc0de"])
        self.assertTrue(all(os.path.isdir(p) for p in (self.target, same, layer, fresh)))
        self.assertEqual(lint_cache.drop_unused_dirs(base, keep=None), [], "without the current toolchain nothing goes")

    def test_a_nightly_or_beta_toolchain_in_a_name_is_recognised(self):
        base = os.path.dirname(self.target)
        names = ["repo-1.85.0-nightly-0123abcd", "relay-structural-1.86.0-beta.3-89abcdef-s2", "repo-1.98.1-0badc0de-s3"]
        for name in names:
            os.makedirs(os.path.join(base, name))
            long_ago = time.time() - 30 * 86400
            os.utime(os.path.join(base, name), (long_ago, long_ago))
        self.assertEqual(lint_cache.drop_unused_dirs(base, keep=None, current="1.85.0-nightly-0123abcd"),
                         sorted(names[1:]))
        self.assertTrue(os.path.isdir(os.path.join(base, names[0])))

    def test_prune_waits_for_a_live_build(self):
        os.makedirs(self.target)
        with lint_cache.locked(self.target) as held:
            self.assertTrue(held)
            with lint_cache.locked(self.target, wait=False) as second:
                self.assertFalse(second)  # a second process would block here, not prune under the build

    def test_unmanaged_target_dir_is_left_alone(self):
        environ = {"CARGO_TARGET_DIR": self.target}
        make_unit(self.profile, "a", "0123456789abcdef", 1000, 10)
        with lint_cache.cargo_session(environ) as target:
            self.assertEqual(target, self.target)
        self.assertEqual(lint_cache.dir_bytes(self.target) > 0, True)

    def test_managed_directory_is_named_by_the_executing_host(self):
        cache = self._tmp.name
        shipped = os.path.join(cache, "hams-lint-cargo", "hams_open-1.98.1-deadbeef")  # named by the dispatcher's toolchain
        environ = {"XDG_CACHE_HOME": cache, "CARGO_TARGET_DIR": shipped, "HAMS_LINT_CARGO_MANAGED": shipped,
                   "HAMS_LINT_CARGO_REPO": "hams_open", "HAMS_LINT_FREE_FLOOR_GB": "0"}
        with lint_cache.cargo_session(environ) as target:
            self.assertEqual(target, lint_cache.cargo_target_dir("hams_open", environ))
            self.assertTrue(os.path.isdir(target))

    def test_no_cache_uses_a_throwaway_directory(self):
        environ = {"CARGO_TARGET_DIR": self.target, "HAMS_LINT_CARGO_MANAGED": self.target, "HAMS_LINT_NO_CACHE": "1"}
        with lint_cache.cargo_session(environ) as target:
            self.assertNotEqual(target, self.target)
            self.assertTrue(os.path.isdir(target))
        self.assertFalse(os.path.exists(target))

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_a_full_run_session_has_its_own_directory_and_lock_so_it_never_waits_behind_a_merge_pr_batch_lint(self):
        base = {"XDG_CACHE_HOME": self._tmp.name, "HAMS_LINT_FREE_FLOOR_GB": "0"}
        with lint_cache.named_cargo_session("relay-export-test", base) as shared:  # a merge_pr batch lint holds the shared lock
            with lint_cache.named_cargo_session("relay-export-test", dict(base, HAMS_LINT_FULL_RUN="1")) as own:
                self.assertNotEqual(own, shared)
                self.assertFalse(locked_free(shared))
                self.assertFalse(locked_free(own))

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_a_named_session_gives_up_when_the_lock_stays_busy(self):
        base = {"XDG_CACHE_HOME": self._tmp.name, "HAMS_LINT_FREE_FLOOR_GB": "0"}
        with lint_cache.named_cargo_session("relay-structural", base):
            with self.assertRaises(lint_cache.LockTimeout):
                with lint_cache.named_cargo_session("relay-structural", dict(base, HAMS_LINT_CARGO_LOCK_WAIT="0.1")):
                    self.fail("the lock was held elsewhere")
        with lint_cache.named_cargo_session("relay-structural", base) as target:  # released: the next one gets it
            self.assertTrue(os.path.isdir(target))

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_named_session_directory_is_under_the_budgeted_cargo_base(self):
        cache = self._tmp.name
        environ = {"XDG_CACHE_HOME": cache, "HAMS_LINT_FREE_FLOOR_GB": "0"}
        with lint_cache.named_cargo_session("relay-export-test", environ) as target:
            self.assertEqual(target, lint_cache.cargo_target_dir("relay-export-test", environ))
            self.assertEqual(os.path.dirname(target), lint_cache.cargo_base(environ))
            self.assertTrue(os.path.isdir(target))
            self.assertFalse(locked_free(target))  # the lock is held for the whole build
        self.assertTrue(locked_free(target))
        self.assertTrue(any("relay-export-test" in line for line in lint_cache.show_lines(environ)))

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_named_session_prunes_before_use_and_never_clears(self):
        cache = self._tmp.name
        base = {"XDG_CACHE_HOME": cache, "HAMS_LINT_CARGO_GB": str(9000 / lint_cache.GB), "HAMS_LINT_FREE_FLOOR_GB": "0"}
        target = lint_cache.cargo_target_dir("relay-export-test", base)
        profile = os.path.join(target, "debug")
        old = make_unit(profile, "old", "aaaaaaaaaaaaaaaa", 4000, 5000)
        new = make_unit(profile, "new", "cccccccccccccccc", 4000, 10)
        make_unit(profile, "mid", "bbbbbbbbbbbbbbbb", 4000, 3000)
        with lint_cache.named_cargo_session("relay-export-test", base):
            self.assertFalse(any(os.path.exists(p) for p in old))  # least recently used went first
            self.assertTrue(all(os.path.exists(p) for p in new))
        blob = os.path.join(profile, "deps", "unhashed-blob")
        with open(blob, "wb") as handle:
            handle.write(b"z" * 100)  # not a unit
        tiny = {**base, "HAMS_LINT_CARGO_GB": "0"}
        with lint_cache.named_cargo_session("relay-export-test", tiny) as kept:
            self.assertEqual(kept, target)
            self.assertFalse(any(os.path.exists(p) for p in new))  # every unit pruned at a cap of 0
            self.assertTrue(os.path.isfile(blob))  # the directory itself is not cleared

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    # Tests [@ANCHOR: lint_cache:cargo_session]
    def test_a_failing_flock_stops_the_session_instead_of_pruning_under_a_live_build(self):
        from unittest import mock
        env = {"XDG_CACHE_HOME": self._tmp.name, "HAMS_LINT_FREE_FLOOR_GB": "0"}
        with mock.patch.object(lint_cache.fcntl, "flock", side_effect=OSError("no locks")):
            with self.assertRaisesRegex(RuntimeError, "could not lock"):
                with lint_cache.named_cargo_session("relay-export-test", env):
                    self.fail("the body must not run without the lock")

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_named_session_leaves_an_explicit_cargo_target_dir_alone(self):
        make_unit(self.profile, "a", "0123456789abcdef", 1000, 10)
        environ = {"XDG_CACHE_HOME": self._tmp.name, "CARGO_TARGET_DIR": self.target, "HAMS_LINT_CARGO_GB": "0"}
        with lint_cache.named_cargo_session("relay-export-test", environ) as target:
            self.assertEqual(target, self.target)
        self.assertGreater(lint_cache.dir_bytes(self.target), 0)

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_named_session_no_cache_uses_a_throwaway_directory(self):
        environ = {"XDG_CACHE_HOME": self._tmp.name, "HAMS_LINT_NO_CACHE": "1"}
        with lint_cache.named_cargo_session("relay-export-test", environ) as target:
            self.assertTrue(os.path.isdir(target))
            self.assertNotEqual(os.path.dirname(target), lint_cache.cargo_base(environ))
        self.assertFalse(os.path.exists(target))

    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_named_session_name_is_part_of_the_directory(self):
        environ = {"XDG_CACHE_HOME": self._tmp.name, "HAMS_LINT_FREE_FLOOR_GB": "0"}
        with lint_cache.named_cargo_session("other-test-build", environ) as target:
            self.assertTrue(os.path.basename(target).startswith("other-test-build-"))

    # Tests [@ANCHOR: lint_cache:floor_refuses]
    # Tests [@ANCHOR: lint_cache:named_cargo_session]
    def test_under_the_floor_a_new_directory_goes_without_and_an_existing_one_is_used(self):
        environ = {"XDG_CACHE_HOME": self._tmp.name, "HAMS_LINT_FREE_FLOOR_GB": "30"}
        target = lint_cache.cargo_target_dir("relay-export-test", environ)
        lines = []
        with unittest.mock.patch.object(lint_cache, "free_bytes", return_value=10 * lint_cache.GB):
            self.assertTrue(lint_cache.floor_refuses(target, environ))
            with lint_cache.named_cargo_session("relay-export-test", environ, log=lines.append) as scratch:
                self.assertNotEqual(scratch, target)
                self.assertTrue(os.path.isdir(scratch))
                self.assertTrue(locked_free(target))  # no lock: nothing shared is built in
            self.assertFalse(os.path.exists(scratch))
            self.assertFalse(os.path.exists(target), "the new copy goes without; no room is made for it")
            self.assertTrue(any("not kept" in line for line in lines), lines)
            unit = make_unit(os.path.join(target, "debug"), "a", "0123456789abcdef", 1000, 10)
            self.assertFalse(lint_cache.floor_refuses(target, environ))
            with lint_cache.named_cargo_session("relay-export-test", environ) as used:
                self.assertEqual(used, target)
            self.assertTrue(all(os.path.exists(p) for p in unit))
        with unittest.mock.patch.object(lint_cache, "free_bytes", return_value=40 * lint_cache.GB):
            self.assertFalse(lint_cache.floor_refuses(lint_cache.cargo_target_dir("other", environ), environ))

    # Tests [@ANCHOR: lint_cache:floor_refuses]
    # Tests [@ANCHOR: lint_cache:cargo_session]
    def test_under_the_floor_a_managed_session_builds_in_a_scratch_directory(self):
        environ = {"XDG_CACHE_HOME": self._tmp.name, "HAMS_LINT_FREE_FLOOR_GB": "30", "HAMS_LINT_CARGO_REPO": "hams_open"}
        target = lint_cache.cargo_target_dir("hams_open", environ)
        environ.update(CARGO_TARGET_DIR=target, HAMS_LINT_CARGO_MANAGED=target)
        with unittest.mock.patch.object(lint_cache, "free_bytes", return_value=10 * lint_cache.GB):
            with lint_cache.cargo_session(environ) as scratch:
                self.assertNotEqual(scratch, target)
                self.assertTrue(os.path.isdir(scratch))
        self.assertFalse(os.path.exists(scratch))
        self.assertFalse(os.path.exists(target))

    # Tests [@ANCHOR: lint_cache:other_caches]
    def test_unbudgeted_caches_are_reported_with_sizes(self):
        home = os.path.join(self._tmp.name, "home")
        for relative, size in (("hams-lint-mirror/repo/file", 3000), (".cache/ms-playwright/chromium/file", 2000),
                               ("ctest-target/debug/file", 1000), ("ctest-src/tree/file", 1000)):
            path = os.path.join(home, relative)
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as handle:
                handle.write(b"x" * size)
        environ = {"HOME": home, "XDG_CACHE_HOME": os.path.join(home, ".cache")}
        paths = {entry[1] for entry in lint_cache.other_caches(environ)}
        self.assertEqual(paths, {os.path.join(home, "hams-lint-mirror"), "/opt/hams-testsrc",
                                 os.path.join(home, ".cache", "ms-playwright"), "/var/lib/machines",
                                 os.path.join(home, "ctest-target"), os.path.join(home, "ctest-src")})
        text = "\n".join(lint_cache.show_lines(environ))
        self.assertIn(f"other {os.path.join(home, 'hams-lint-mirror')}: 0.00 GB (not budgeted:", text)
        self.assertIn("ms-playwright", text)
        self.assertIn(f"other {os.path.join(home, 'ctest-target')}: 0.00 GB (not budgeted: relay test target", text)
        self.assertIn(f"other {os.path.join(home, 'ctest-src')}: 0.00 GB (not budgeted: relay test sources", text)
        self.assertIn("pruned by remote_cargo_test.py", text)

    # Tests [@ANCHOR: lint_cache:legacy_cargo_dirs]
    def test_old_export_test_directory_is_reported_and_cleared_with_the_cargo_caches(self):
        cache = self._tmp.name
        environ = {"XDG_CACHE_HOME": cache}
        self.assertEqual([os.path.basename(p) for p in lint_cache.legacy_cargo_dirs(environ)],
                         ["hams-cargo-target-lint", "hams-relay-export-test-target"])
        old = os.path.join(cache, "hams-relay-export-test-target")
        make_unit(os.path.join(old, "debug"), "a", "0123456789abcdef", 1000, 10)
        self.assertTrue(any("hams-relay-export-test-target" in line for line in lint_cache.show_lines(environ)))
        with unittest.mock.patch.dict(os.environ, environ), unittest.mock.patch("builtins.print"):
            self.assertEqual(lint_cache.main(["clear", "cargo"]), 0)
        self.assertFalse(os.path.exists(old))

    def test_clear_with_an_unknown_scope_removes_nothing_and_exits_2(self):
        environ = {"XDG_CACHE_HOME": self._tmp.name}
        old = os.path.join(self._tmp.name, "hams-relay-export-test-target")
        make_unit(os.path.join(old, "debug"), "a", "0123456789abcdef", 1000, 10)
        with unittest.mock.patch.dict(os.environ, environ), unittest.mock.patch("sys.stderr"):
            self.assertEqual(lint_cache.main(["clear", "cargoo"]), 2)
        self.assertTrue(os.path.exists(old))

    # Tests [@ANCHOR: lint_cache:main]
    def test_clear_keeps_the_work_checkout_of_a_target_a_build_holds_the_lock_of(self):
        """`clear cargo` removed `work/<target>` while a build holding that target's lock compiled from it."""
        cache = self._tmp.name
        environ = {"XDG_CACHE_HOME": cache}
        base = lint_cache.disk_cargo_base(environ)
        work = os.path.join(cache, "hams-lint", "work")
        for name in ("t1", "t2"):
            make_unit(os.path.join(base, name, "debug"), "a", "0123456789abcdef", 1000, 10)
            os.makedirs(os.path.join(work, name, "repo"))
        os.makedirs(os.path.join(work, "orphan", "repo"))  # a work checkout whose target is gone
        with unittest.mock.patch.dict(os.environ, environ), unittest.mock.patch("builtins.print"):
            with lint_cache.locked(os.path.join(base, "t1"), wait=False) as held:  # a build in progress
                self.assertTrue(held)
                self.assertEqual(lint_cache.main(["clear", "cargo"]), 0)
                self.assertTrue(os.path.isdir(os.path.join(base, "t1")))
                self.assertTrue(os.path.isdir(os.path.join(work, "t1", "repo")))
            self.assertFalse(os.path.exists(os.path.join(base, "t2")))
            self.assertFalse(os.path.exists(os.path.join(work, "t2")))
            self.assertFalse(os.path.exists(os.path.join(work, "orphan")))
            self.assertEqual(lint_cache.main(["clear", "all"]), 0)  # idle now: everything goes
        self.assertFalse(os.path.exists(os.path.join(base, "t1")))
        self.assertFalse(os.path.exists(os.path.join(work, "t1")))

    def test_legacy_directory_is_adopted_once(self):
        cache = self._tmp.name
        legacy = os.path.join(cache, "hams-cargo-target-lint")
        os.makedirs(os.path.join(legacy, "debug", "incremental", "a-0123456789abcdef"))
        os.makedirs(os.path.join(legacy, "debug", "deps"))
        self.assertEqual(lint_cache.adopt_legacy_dir(self.target, {"XDG_CACHE_HOME": cache}), legacy)
        self.assertTrue(os.path.isdir(os.path.join(self.target, "debug", "deps")))
        self.assertFalse(os.path.exists(os.path.join(self.target, "debug", "incremental")))  # never read again
        self.assertIsNone(lint_cache.adopt_legacy_dir(self.target, {"XDG_CACHE_HOME": cache}))


class SyncTreeTest(unittest.TestCase):
    """`sync_tree` and `work_checkout`: a copy at a fixed path whose unchanged files keep their mtime."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.src = os.path.join(self._tmp.name, "src")
        self.dst = os.path.join(self._tmp.name, "dst")
        os.makedirs(self.src)

    def put(self, rel, text="1", root=None):
        path = os.path.join(root or self.src, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    # Tests [@ANCHOR: lint_cache:sync_tree]
    def test_unchanged_files_keep_their_mtime_changed_ones_are_rewritten_and_stale_ones_removed(self):
        for rel in ("keep.rs", "change.rs", "a/b/deep.rs"):
            self.put(rel)
        os.chmod(os.path.join(self.src, "keep.rs"), 0o755)
        lint_cache.sync_tree(self.src, self.dst)
        for rel in ("keep.rs", "change.rs", "a/b/deep.rs"):
            os.utime(os.path.join(self.dst, rel), (1_000_000_000, 1_000_000_000))
        self.put("stale.rs", root=self.dst)
        self.put("gone/deeper/f", root=self.dst)
        self.put("change.rs", "22")
        os.symlink("keep.rs", os.path.join(self.src, "link.rs"))
        lint_cache.sync_tree(self.src, self.dst)
        self.assertEqual(os.path.getmtime(os.path.join(self.dst, "keep.rs")), 1_000_000_000)
        self.assertEqual(os.path.getmtime(os.path.join(self.dst, "a", "b", "deep.rs")), 1_000_000_000)
        self.assertGreater(os.path.getmtime(os.path.join(self.dst, "change.rs")), 1_000_000_000)
        self.assertEqual(open(os.path.join(self.dst, "change.rs"), encoding="utf-8").read(), "22")
        self.assertFalse(os.path.exists(os.path.join(self.dst, "stale.rs")))
        self.assertFalse(os.path.exists(os.path.join(self.dst, "gone")))
        self.assertEqual(os.readlink(os.path.join(self.dst, "link.rs")), "keep.rs")
        self.assertTrue(os.access(os.path.join(self.dst, "keep.rs"), os.X_OK))

    # Tests [@ANCHOR: lint_cache:sync_tree]
    def test_build_output_nested_checkouts_and_the_git_directory_are_left_out_but_a_submodule_is_kept(self):
        self.put("daemons/x/src/main.rs")
        self.put("daemons/x/target/debug/big.o")
        self.put(".git/HEAD")
        self.put("nested/.git", "gitdir: elsewhere")
        self.put("nested/file.rs")
        self.put("sub/.git", "gitdir: elsewhere")
        self.put("sub/file.rs")
        lint_cache.sync_tree(self.src, self.dst, submodules={"sub"})
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "daemons", "x", "src", "main.rs")))
        self.assertFalse(os.path.exists(os.path.join(self.dst, "daemons", "x", "target")))
        self.assertFalse(os.path.exists(os.path.join(self.dst, ".git")))
        self.assertFalse(os.path.exists(os.path.join(self.dst, "nested")))
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "sub", "file.rs")))

    # Tests [@ANCHOR: lint_cache:sync_tree]
    def test_the_git_file_of_a_linked_worktree_is_left_out_and_removed_from_an_old_copy(self):
        """With it in the copy the relay's build.rs watched the real repository's refs and recompiled the crate on every cargo call."""
        self.put(".git", "gitdir: /somewhere/worktrees/x")
        self.put("main.rs")
        self.put(".git", "gitdir: stale", root=self.dst)
        lint_cache.sync_tree(self.src, self.dst)
        self.assertEqual(sorted(os.listdir(self.dst)), ["main.rs"])

    # Tests [@ANCHOR: lint_cache:sync_tree]
    def test_a_relative_link_that_leaves_the_tree_still_resolves_and_one_inside_stays_relative(self):
        outside = self.put("elsewhere/shared/f.txt", "o", root=self._tmp.name)
        self.put("inside/f.txt")
        os.symlink(os.path.join("..", "elsewhere", "shared"), os.path.join(self.src, "link_out"))
        os.symlink("inside", os.path.join(self.src, "link_in"))
        os.makedirs(os.path.join(self._tmp.name, "src2"))
        # a link out of the tree: ../elsewhere is beside src, so it leaves it
        lint_cache.sync_tree(self.src, self.dst)
        self.assertEqual(os.path.realpath(os.path.join(self.dst, "link_out")), os.path.dirname(outside))
        self.assertEqual(os.readlink(os.path.join(self.dst, "link_in")), "inside")

    def test_a_checkout_made_over_another_directory_replaces_a_file_that_became_a_directory(self):
        self.put("thing", "file")
        lint_cache.sync_tree(self.src, self.dst)
        os.remove(os.path.join(self.src, "thing"))
        self.put("thing/inner.rs")
        lint_cache.sync_tree(self.src, self.dst)
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "thing", "inner.rs")))

    # Tests [@ANCHOR: lint_cache:work_checkout]
    def test_work_checkout_is_one_fixed_path_for_two_checkouts_and_follows_the_checkout(self):
        other = os.path.join(self._tmp.name, "other")
        self.put("c/a.rs", "same")
        self.put("c/a.rs", "same", root=other)
        environ = {"XDG_CACHE_HOME": os.path.join(self._tmp.name, "cache")}
        target = lint_cache.cargo_target_dir("relay-structural", environ)
        first = lint_cache.work_checkout(self.src, "hams_com", target, environ)
        os.utime(os.path.join(first, "c", "a.rs"), (1_000_000_000, 1_000_000_000))
        self.put("c/b.rs", "new", root=other)
        second = lint_cache.work_checkout(other, "hams_com", target, environ)
        self.assertEqual(first, second)
        self.assertEqual(os.path.getmtime(os.path.join(second, "c", "a.rs")), 1_000_000_000, "unchanged: same mtime, so cargo sees it fresh")
        self.assertTrue(os.path.isfile(os.path.join(second, "c", "b.rs")))
        self.assertIn(os.path.join("hams-lint", "work", os.path.basename(target)), second)
        self.assertNotEqual(first, lint_cache.work_checkout(self.src, "hams_open", target, environ), "a repository of its own")

    # Tests [@ANCHOR: lint_cache:work_checkout]
    def test_work_checkout_is_none_for_an_explicit_target_no_cache_or_a_copy_that_fails(self):
        self.put("c/a.rs")
        cache = os.path.join(self._tmp.name, "cache")
        environ = {"XDG_CACHE_HOME": cache}
        mine = os.path.join(self._tmp.name, "mine")
        self.assertIsNone(lint_cache.work_checkout(self.src, "r", mine, environ))
        self.assertIsNone(lint_cache.work_checkout(self.src, "r", None, environ))
        managed = lint_cache.cargo_target_dir("x", environ)
        self.assertIsNone(lint_cache.work_checkout(self.src, "r", managed, {**environ, "HAMS_LINT_NO_CACHE": "1"}))
        said = []
        with unittest.mock.patch.object(lint_cache, "sync_tree", side_effect=OSError("disk full")):
            self.assertIsNone(lint_cache.work_checkout(self.src, "r", managed, environ, log=said.append))
        self.assertTrue(any("disk full" in line for line in said))

    def test_an_unused_cargo_directory_takes_its_work_checkouts_with_it(self):
        home = os.path.join(self._tmp.name, "home")
        with unittest.mock.patch.dict(os.environ, {"XDG_CACHE_HOME": home}):
            base = lint_cache.disk_cargo_base()
            old = os.path.join(base, "old-1.0.0-abcd1234")
            os.makedirs(old)
            work = os.path.join(home, "hams-lint", "work", "old-1.0.0-abcd1234", "repo")
            os.makedirs(work)
            long_ago = time.time() - 100 * 86400
            os.utime(old, (long_ago, long_ago))
            self.assertEqual(lint_cache.drop_unused_dirs(base, keep=None, current="1.1.0-0badc0de"), ["old-1.0.0-abcd1234"])
            self.assertFalse(os.path.exists(work))


class BudgetTableTest(unittest.TestCase):
    def test_machine_budget_from_the_inventory_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"cache_budgets": {"default": {"cargo_gb": 7}, "m": {"free_floor_gb": 3}}}, handle)
        self.addCleanup(os.unlink, handle.name)
        got = lint_cache.budgets({"HAMS_LINT_MACHINE": "m"}, machines_file=handle.name)
        self.assertEqual((got["cargo_gb"], got["free_floor_gb"]), (7, 3))
        got = lint_cache.budgets({"HAMS_LINT_MACHINE": "m", "HAMS_LINT_CARGO_GB": "2"}, machines_file=handle.name)
        self.assertEqual(got["cargo_gb"], 2)

    def test_nan_and_negative_overrides_are_ignored(self):
        got = lint_cache.budgets({"HAMS_LINT_MACHINE": "devbox", "HAMS_LINT_CARGO_GB": "nan", "HAMS_LINT_FREE_FLOOR_GB": "-5"})
        self.assertEqual((got["cargo_gb"], got["free_floor_gb"]), (60, 60))  # the devbox row of lint_machines.json

    def test_shipped_inventory_has_a_budget_for_every_runner(self):
        with open(lint_cache.MACHINES_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        for name, machine in data["machines"].items():
            if machine.get("runner", True) and not machine.get("never"):
                self.assertIn(name, data["cache_budgets"], name)


class CheckerVersionTest(unittest.TestCase):
    """The result cache's version is the checker's source, not where the checkout happens to be."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def copy_of(self, text, *parts):
        path = os.path.join(self._tmp.name, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    # Tests [@ANCHOR: lint_cache:checker_version]
    def test_same_source_in_two_checkouts_has_one_version(self):
        first = self.copy_of("print(1)\n", "batch_1", "tools", "chk.py")
        second = self.copy_of("print(1)\n", "batch_2_other_path", "tools", "chk.py")
        self.assertEqual(lint_cache.checker_version(first), lint_cache.checker_version(second))

    # Tests [@ANCHOR: lint_cache:checker_version]
    def test_an_edit_to_the_source_changes_the_version(self):
        first = self.copy_of("print(1)\n", "a", "chk.py")
        second = self.copy_of("print(2)\n", "b", "chk.py")
        self.assertNotEqual(lint_cache.checker_version(first), lint_cache.checker_version(second))

    # Tests [@ANCHOR: lint_cache:checker_version]
    def test_a_different_file_name_with_the_same_text_is_a_different_version(self):
        first = self.copy_of("print(1)\n", "a", "chk_one.py")
        second = self.copy_of("print(1)\n", "a", "chk_two.py")
        self.assertNotEqual(lint_cache.checker_version(first), lint_cache.checker_version(second))

    # Tests [@ANCHOR: lint_cache:checker_version]
    def test_the_order_of_the_paths_does_not_matter(self):
        one = self.copy_of("a\n", "d", "one.py")
        two = self.copy_of("b\n", "d", "two.py")
        self.assertEqual(lint_cache.checker_version(one, two), lint_cache.checker_version(two, one))

    # Tests [@ANCHOR: lint_cache:checker_version]
    def test_editing_a_local_module_the_checker_imports_changes_the_version(self):
        checker = self.copy_of("import helper_a\n", "t", "chk.py")
        self.copy_of("from helper_b import f\n", "t", "helper_a.py")
        helper_b = self.copy_of("def f(): return 1\n", "t", "helper_b.py")
        self.copy_of("import os\n", "t", "unrelated.py")
        before = lint_cache.checker_version(checker)
        with open(helper_b, "w", encoding="utf-8") as handle:
            handle.write("def f(): return 2\n")
        self.assertNotEqual(before, lint_cache.checker_version(checker))

    # Tests [@ANCHOR: lint_cache:checker_version]
    def test_a_real_checker_run_from_two_checkouts_shares_one_cache_file(self):
        here = os.path.dirname(os.path.abspath(__file__))
        repo = os.path.join(self._tmp.name, "repo")
        os.makedirs(repo)
        with open(os.path.join(repo, "m.py"), "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")
        cache_root = os.path.join(self._tmp.name, "cache")
        env = {k: v for k, v in os.environ.items() if k != "HAMS_LINT_NO_CACHE"}
        env["XDG_CACHE_HOME"] = cache_root
        for checkout in ("worktree_a", "worktree_b_a_different_path"):
            tools = os.path.join(self._tmp.name, checkout, "tools")
            os.makedirs(tools)
            for name in ("check_float_isfinite.py", "check_target.py", "lint_cache.py", "tree_files.py", "source_text.py"):
                shutil.copy(os.path.join(here, name), tools)
            run = subprocess.run([sys.executable, os.path.join(tools, "check_float_isfinite.py"), repo],
                                 env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        stored = os.listdir(os.path.join(cache_root, "hams-lint-results", "check_float_isfinite"))
        self.assertEqual(len([n for n in stored if n.endswith(".json")]), 1, stored)


class ResultCacheTest(unittest.TestCase):
    def test_save_prunes_only_its_own_cache_root(self):
        with tempfile.TemporaryDirectory() as mine, tempfile.TemporaryDirectory() as other:
            stale = os.path.join(other, "hams-lint-results", "old", "v0.json")
            os.makedirs(os.path.dirname(stale))
            open(stale, "w").close()
            long_ago = time.time() - 60 * 86400
            os.utime(stale, (long_ago, long_ago))
            source = os.path.join(mine, "m.py")
            open(source, "w").write("x\n")
            with unittest.mock.patch.dict(os.environ, {"XDG_CACHE_HOME": other}):
                cache = lint_cache.ResultCache("chk", "v1", {"XDG_CACHE_HOME": mine})
                cache.put(source, [])
                cache.save()
            self.assertTrue(os.path.exists(stale))  # another cache root is never touched

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.environ = {"XDG_CACHE_HOME": self._tmp.name}
        self.source = os.path.join(self._tmp.name, "mod.py")

    def write(self, text):
        with open(self.source, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_hit_after_put_and_miss_after_the_file_changes(self):
        self.write("x = 1\n")
        cache = lint_cache.ResultCache("chk", "v1", self.environ)
        self.assertIsNone(cache.get(self.source))
        cache.put(self.source, [["finding", 3]])
        cache.save()
        again = lint_cache.ResultCache("chk", "v1", self.environ)
        self.assertEqual(again.get(self.source), [["finding", 3]])
        self.write("x = 2\n")  # same path, same size, new content: the entry must not be used
        self.assertIsNone(lint_cache.ResultCache("chk", "v1", self.environ).get(self.source))
        self.write("x = 1\n")  # back to the old content: the old entry is valid again
        self.assertEqual(lint_cache.ResultCache("chk", "v1", self.environ).get(self.source), [["finding", 3]])

    def test_new_checker_version_starts_empty(self):
        self.write("x = 1\n")
        cache = lint_cache.ResultCache("chk", "v1", self.environ)
        cache.put(self.source, [])
        cache.save()
        self.assertIsNone(lint_cache.ResultCache("chk", "v2", self.environ).get(self.source))

    def test_no_cache_never_reads_or_writes(self):
        self.write("x = 1\n")
        cache = lint_cache.ResultCache("chk", "v1", self.environ)
        cache.put(self.source, [])
        cache.save()
        off = lint_cache.ResultCache("chk", "v1", dict(self.environ, HAMS_LINT_NO_CACHE="1"))
        self.assertIsNone(off.get(self.source))
        off.put(self.source, ["other"])
        off.save()
        self.assertEqual(lint_cache.ResultCache("chk", "v1", self.environ).get(self.source), [])

    def test_two_writers_merge(self):
        self.write("a\n")
        other = os.path.join(self._tmp.name, "o.py")
        with open(other, "w") as handle:
            handle.write("b\n")
        first = lint_cache.ResultCache("chk", "v1", self.environ)
        second = lint_cache.ResultCache("chk", "v1", self.environ)
        first.put(self.source, ["A"])
        second.put(other, ["B"])
        first.save()
        second.save()
        merged = lint_cache.ResultCache("chk", "v1", self.environ)
        self.assertEqual((merged.get(self.source), merged.get(other)), (["A"], ["B"]))

    def test_cap_drops_the_oldest_entries(self):
        environ = dict(self.environ, HAMS_LINT_RESULTS_MB="0.001")  # about 1 kB
        cache = lint_cache.ResultCache("chk", "v1", environ)
        for index in range(40):
            path = os.path.join(self._tmp.name, f"f{index}.py")
            with open(path, "w") as handle:
                handle.write(f"v{index}\n")
            cache.put(path, ["r" * 20])
            cache.entries[lint_cache.file_digest(path)]["t"] = index
            cache.new[lint_cache.file_digest(path)]["t"] = index
        cache.save()
        self.assertLessEqual(os.path.getsize(cache.path), 1100)


class TmpGuardTest(unittest.TestCase):
    # Tests [@ANCHOR: lint_cache:scratch_root]
    def test_scratch_root_is_on_the_disk_and_overridable(self):
        with tempfile.TemporaryDirectory() as base:
            self.assertEqual(lint_cache.scratch_root({"HAMS_LINT_SCRATCH": os.path.join(base, "s")}), os.path.join(base, "s"))
            self.assertTrue(os.path.isdir(os.path.join(base, "s")))
            self.assertEqual(lint_cache.scratch_root({"XDG_CACHE_HOME": base}), os.path.join(base, "hams-lint-scratch"))
            self.assertIsNone(lint_cache.scratch_root({"HAMS_LINT_SCRATCH": "/proc/nope/x"}))

    # Tests [@ANCHOR: lint_cache:scratch_mkdtemp]
    def test_scratch_mkdtemp_lands_in_the_scratch_root(self):
        with tempfile.TemporaryDirectory() as base:
            made = lint_cache.scratch_mkdtemp("hams-x-", {"HAMS_LINT_SCRATCH": base})
            self.assertEqual(os.path.dirname(made), base)
            self.assertTrue(os.path.basename(made).startswith("hams-x-"))

    # Tests [@ANCHOR: lint_cache:tmp_entries]
    def test_tmp_entries_lists_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "a"))
            self.assertEqual(lint_cache.tmp_entries(tmp), {"a"})
            self.assertEqual(lint_cache.tmp_entries(os.path.join(tmp, "missing")), set())

    # Tests [@ANCHOR: lint_cache:tmp_growth_report]
    def test_growth_report_names_only_new_big_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "old"))
            with open(os.path.join(tmp, "old", "f"), "wb") as fh:
                fh.write(b"x" * 3000)  # already there before the run: never blamed
            before = lint_cache.tmp_entries(tmp)
            self.assertIsNone(lint_cache.tmp_growth_report(before, tmp, limit_bytes=1000))
            os.mkdir(os.path.join(tmp, "hams-relay-structural-cold-cargo-abc"))
            with open(os.path.join(tmp, "hams-relay-structural-cold-cargo-abc", "f"), "wb") as fh:
                fh.write(b"x" * 2000)
            self.assertIsNone(lint_cache.tmp_growth_report(before, tmp, limit_bytes=5000))
            report = lint_cache.tmp_growth_report(before, tmp, limit_bytes=1000)
            self.assertIn("hams-relay-structural-cold-cargo-abc", report)
            self.assertNotIn(os.path.join(tmp, "old"), report)


class FullRunPlacementTests(unittest.TestCase):
    # Tests [@ANCHOR: lint_cache:cargo_base]
    # Tests [@ANCHOR: lint_cache:lint_slot]
    def test_every_run_builds_on_disk_and_a_full_run_in_one_directory_whatever_its_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            environ = {"HOME": tmp, "HAMS_RAM_DIRS": "1", "HAMS_RAM_ROOT": os.path.join(tmp, "ram"),
                       "HAMS_RAM_MIN_FREE_GB": "0", "HAMS_LINT_SLOT": "3"}
            os.makedirs(environ["HAMS_RAM_ROOT"])
            with unittest.mock.patch.dict(os.environ, {"HOME": tmp}), unittest.mock.patch.object(lint_cache, "toolchain_id", lambda _e=None: "1.0-abc"):
                os.environ.pop("XDG_CACHE_HOME", None)
                merge = lint_cache.cargo_target_dir("hams_com", environ)
                full = lint_cache.cargo_target_dir("hams_com", dict(environ, HAMS_LINT_FULL_RUN="1"))
            self.assertEqual(merge, os.path.join(tmp, ".cache", "hams-lint-cargo", "hams_com-1.0-abc-s3"))
            self.assertEqual(full, os.path.join(tmp, ".cache", "hams-lint-cargo", "hams_com-1.0-abc"))


if __name__ == "__main__":
    unittest.main()

# Class anchors (ADR 0113) exercised by the tests above.
# Tests [@ANCHOR: lint_cache:lint_cache_result_cache_class]
