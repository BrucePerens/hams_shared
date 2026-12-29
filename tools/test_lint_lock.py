#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for lint_lock.py: the run lock (queue, stale holders, timeout, bypasses) and the load gate."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)
import lint_lock  # noqa: E402
import lock_queue  # noqa: E402

HOLDER_SCRIPT = textwrap.dedent(
    """
    import os, sys, time
    sys.path.insert(0, {tools!r})
    import lint_lock
    lock = lint_lock.RunLock({{"XDG_CACHE_HOME": {cache!r}, "HAMS_LINT_SLOTS": {slots!r}, "HAMS_LINT_SCHEDULER": "off"}})
    assert lock.acquire({info!r}), "child could not take the lock"
    print("held", flush=True)
    time.sleep(120)
    """
)


class Base(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.mkdtemp(prefix="lintlock-")
        self.env = {"XDG_CACHE_HOME": self.cache, "HAMS_LINT_SLOTS": "1", "HAMS_LINT_SCHEDULER": "off"}  # one slot, no admission: the machine's own load must not decide a test
        self.children = []
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait()
        import shutil

        shutil.rmtree(self.cache, ignore_errors=True)
        os.environ.pop(lint_lock.HELD_ENV, None)

    def start_holder(self, info="/work/tree/A\trun_linters.py --changed", slots="1"):
        child = subprocess.Popen(
            [sys.executable, "-c", HOLDER_SCRIPT.format(tools=TOOLS, cache=self.cache, info=info, slots=slots)],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.children.append(child)
        self.assertEqual(child.stdout.readline().strip(), "held")
        return child


class DecisionTests(Base):
    def test_cheap_known_steps_take_no_lock(self):
        take, reason = lint_lock.lock_decision({}, ["a", "b"], {"a": 10.0, "b": 20.0})
        self.assertFalse(take)
        self.assertIn("cheap", reason)

    def test_threshold_is_the_sum_and_is_configurable(self):
        durations = {"a": 40.0, "b": 40.0}
        self.assertTrue(lint_lock.lock_decision({}, ["a", "b"], durations)[0])
        self.assertFalse(lint_lock.lock_decision({"HAMS_LINT_CHEAP_SECONDS": "100"}, ["a", "b"], durations)[0])

    def test_unknown_step_counts_as_heavy(self):
        self.assertTrue(lint_lock.lock_decision({}, ["a", "never_measured"], {"a": 1.0})[0])

    def test_nothing_pending_takes_no_lock(self):
        self.assertFalse(lint_lock.lock_decision({}, [], {})[0])

    def test_env_override_and_parent_hold_skip_the_lock(self):
        heavy = {"a": 500.0}
        self.assertEqual(lint_lock.lock_decision({"HAMS_LINT_NO_LOCK": "1"}, ["a"], heavy)[0], False)
        self.assertEqual(lint_lock.lock_decision({lint_lock.HELD_ENV: "123"}, ["a"], heavy)[0], False)
        self.assertTrue(lint_lock.lock_decision({}, ["a"], heavy)[0])

    def test_known_durations_is_the_median_over_cache_files(self):
        directory = os.path.join(self.cache, "hams-lint")
        os.makedirs(directory)
        for index, value in enumerate((10.0, 20.0, 1000.0)):
            with open(os.path.join(directory, "c%d.json" % index), "w", encoding="utf-8") as handle:
                json.dump({"seconds": {"step": value}}, handle)
        with open(os.path.join(directory, "bad.json"), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(lint_lock.known_durations(directory), {"step": 20.0})


class LockTests(Base):
    def test_second_run_waits_names_the_holder_and_times_out(self):
        child = self.start_holder()
        lines = []
        lock = lint_lock.RunLock(self.env)
        got = lock.acquire("/work/tree/B\tx", timeout=2.5, out=lines.append, report_every=0.2, poll=0.1)
        self.assertFalse(got)
        self.assertTrue(lines)
        self.assertIn("waiting for the lint run in /work/tree/A (pid %d), position 1" % child.pid, lines[0])
        mine = [t for t in lock_queue.live_tickets(lock.qdir) if t["pid"] == os.getpid()]
        self.assertEqual(mine, [], "a timed-out waiter must leave the queue")

    def test_lock_is_taken_when_the_holder_exits_and_dead_holder_is_stale(self):
        child = self.start_holder()
        os.kill(child.pid, signal.SIGKILL)  # no cleanup: the holder record stays behind
        child.wait()
        lock = lint_lock.RunLock(self.env)
        self.assertTrue(lock.acquire("/work/tree/B\tx", timeout=10, out=lambda _l: None, poll=0.1))
        try:
            holder = lock_queue.read_holder(lock.qdir)
            self.assertEqual(holder["pid"], os.getpid())
            self.assertEqual(os.environ[lint_lock.HELD_ENV], str(os.getpid()))
        finally:
            lock.release()
        self.assertNotIn(lint_lock.HELD_ENV, os.environ)
        self.assertIsNone(lock_queue.read_holder(lock.qdir))

    def test_waiter_gets_the_lock_when_holder_finishes(self):
        child = self.start_holder()
        lock = lint_lock.RunLock(self.env)
        killer = subprocess.Popen([sys.executable, "-c", "import time,os,signal;time.sleep(1.5);os.kill(%d,9)" % child.pid])
        self.children.append(killer)
        self.assertTrue(lock.acquire("/work/tree/B\tx", timeout=30, out=lambda _l: None, poll=0.1))
        lock.release()

    def test_dead_waiter_ticket_does_not_count_for_position(self):
        qdir = lint_lock.queue_dir(self.env)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        start = lock_queue.proc_start_time(os.getpid())
        os.makedirs(qdir, exist_ok=True)
        with open(os.path.join(qdir, "0000000001-%d-%d" % (dead.pid, start)), "w", encoding="utf-8") as handle:
            json.dump({"pid": dead.pid, "start": start, "queued_at": time.time(), "info": "x\ty"}, handle)
        self.assertIn("position 1", lint_lock.waiting_message(qdir))

    def test_begin_heavy_run_cheap_takes_no_lock_heavy_takes_it(self):
        ok, lock = lint_lock.begin_heavy_run(self.env, ["a"], {"a": 1.0}, "/wt", "cmd", out=lambda _l: None)
        self.assertEqual((ok, lock), (True, None))
        env = dict(self.env, HAMS_SKIP_CI_LOAD_GATE="1")
        ok, lock = lint_lock.begin_heavy_run(env, ["a"], {"a": 900.0}, "/wt", "cmd", out=lambda _l: None)
        self.assertTrue(ok)
        try:
            self.assertIsNotNone(lock)
            self.assertEqual(lock_queue.read_holder(lock.qdir)["info"], "/wt\tcmd")
        finally:
            lock.release()

    def test_begin_heavy_run_times_out_cleanly_behind_a_holder(self):
        self.start_holder()
        out = []
        ok, lock = lint_lock.begin_heavy_run(
            self.env, ["a"], {"a": 900.0}, "/wt", "cmd", lock_timeout=1.0, out=out.append
        )
        self.assertEqual((ok, lock), (False, None))
        self.assertTrue(any("gave up waiting" in line for line in out))


class LoadGateTests(unittest.TestCase):
    def test_returns_at_once_when_quiet(self):
        slept = []
        self.assertTrue(lint_lock.wait_for_load(8, 100, environ={}, loadavg=lambda: 3.0, sleep=slept.append, out=lambda _l: None))
        self.assertEqual(slept, [])

    def test_waits_until_load_falls(self):
        values = iter([20.0, 15.0, 7.0])
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds

        self.assertTrue(
            lint_lock.wait_for_load(8, 600, environ={}, loadavg=lambda: next(values), sleep=sleep, now=lambda: clock[0], out=lambda _l: None)
        )
        self.assertGreater(clock[0], 0)

    def test_fails_clearly_at_the_timeout(self):
        clock = [0.0]
        lines = []

        def sleep(seconds):
            clock[0] += seconds

        ok = lint_lock.wait_for_load(8, 60, environ={}, loadavg=lambda: 30.0, sleep=sleep, now=lambda: clock[0], out=lines.append)
        self.assertFalse(ok)
        self.assertIn("ERROR", lines[-1])
        self.assertIn("HAMS_SKIP_CI_LOAD_GATE=1", lines[-1])

    def test_skip_env_is_the_same_switch_as_the_test_runners_gate(self):
        self.assertTrue(lint_lock.wait_for_load(1, 1, environ={"HAMS_SKIP_CI_LOAD_GATE": "1"}, loadavg=lambda: 99.0, out=lambda _l: None))

    def test_limit_and_timeout_precedence(self):
        self.assertEqual(lint_lock.load_limit({"HAMS_LINT_MACHINE": "mac1-vm"}, cpu_count=16), 16.0)
        self.assertEqual(lint_lock.load_limit({"HAMS_LINT_MACHINE": "devbox"}, cpu_count=32), 48.0, "Tests [@ANCHOR: lint_lock:machine_load_ratio]: 1.5 per core")
        self.assertEqual(lint_lock.load_limit({"HAMS_LINT_MACHINE": "devbox", "HAMS_CI_LOAD_GATE_RATIO": "1"}, cpu_count=32), 32.0)
        self.assertEqual(lint_lock.load_limit({"HAMS_CI_LOAD_GATE_RATIO": "0.5"}, cpu_count=16), 8.0)
        self.assertEqual(lint_lock.load_limit({"HAMS_LINT_LOAD_LIMIT": "12", "HAMS_CI_LOAD_GATE_RATIO": "0.5"}, cpu_count=16), 12.0)
        self.assertEqual(lint_lock.load_limit({"HAMS_LINT_LOAD_LIMIT": "12"}, cpu_count=16, override=3), 3.0)
        self.assertEqual(lint_lock.load_limit({"HAMS_LINT_LOAD_LIMIT": "nan"}, cpu_count=4), 4.0)
        self.assertEqual(lint_lock.load_timeout({}), 900.0)
        self.assertEqual(lint_lock.load_timeout({"HAMS_CI_LOAD_GATE_TIMEOUT": "30"}), 30.0)
        self.assertEqual(lint_lock.load_timeout({"HAMS_LINT_LOAD_TIMEOUT": "5", "HAMS_CI_LOAD_GATE_TIMEOUT": "30"}), 5.0)


class RunnerIntegrationTests(Base):
    def test_lock_status_and_help_document_the_options(self):
        env = dict(os.environ, XDG_CACHE_HOME=self.cache, HAMS_LINT_SLOTS="1", HAMS_LINT_SCHEDULER="off")
        script = os.path.join(TOOLS, "run_linters.py")
        help_text = subprocess.run([sys.executable, script, "--help"], capture_output=True, text=True, env=env).stdout
        for flag in ("--lock-timeout", "--no-lock", "--lock-status", "--load-limit", "--load-timeout"):
            self.assertIn(flag, help_text)
        self.start_holder()
        status = subprocess.run([sys.executable, script, "--lock-status"], capture_output=True, text=True, env=env)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("holder: pid", status.stdout)


class DistributionTests(Base):
    def test_a_free_lock_and_a_quiet_box_is_not_busy(self):
        busy, _why = lint_lock.local_busy(self.env, loadavg=lambda: 0.5, cpu_count=16)
        self.assertFalse(busy)

    def test_a_run_holding_the_lock_makes_it_busy(self):
        self.start_holder()
        busy, why = lint_lock.local_busy(self.env, loadavg=lambda: 0.5, cpu_count=16)
        self.assertTrue(busy)
        self.assertIn("hold or wait", why)

    def test_load_above_the_limit_makes_it_busy_unless_the_gate_is_skipped(self):
        busy, why = lint_lock.local_busy(self.env, loadavg=lambda: 40.0, cpu_count=16)
        self.assertTrue(busy)
        self.assertIn("above the lint limit", why)
        env = dict(self.env, HAMS_SKIP_CI_LOAD_GATE="1")
        self.assertFalse(lint_lock.local_busy(env, loadavg=lambda: 40.0, cpu_count=16)[0])

    def test_the_residue_of_a_shipped_run_skips_the_queue_but_not_the_load_gate(self):
        self.start_holder()
        # The queue decision is under test, not the load: a dev box above its load limit (a busy afternoon) failed this.
        self.env = dict(self.env, HAMS_LINT_LOAD_LIMIT="100000")
        steps = ["pytest tools/[host-bound]", "check_pip_audit"]
        durations = {steps[0]: 65.0, steps[1]: 8.0}
        lines = []
        ok, lock = lint_lock.begin_heavy_run(self.env, steps, durations, "/w", "cmd", lock_timeout=1, out=lines.append, residue=True)
        self.assertEqual((ok, lock), (True, None), lines)
        self.assertTrue(any("rest of the run is on other machines" in line for line in lines))
        # not a residue (the same steps, a plain run): they total over 60 s, so they queue behind the holder
        ok, lock = lint_lock.begin_heavy_run(self.env, steps, durations, "/w", "cmd", lock_timeout=1, out=lambda _l: None)
        self.assertEqual((ok, lock), (False, None))
        # a residue that is itself heavy queues too
        ok, lock = lint_lock.begin_heavy_run(self.env, steps, {steps[0]: 900.0, steps[1]: 8.0}, "/w", "cmd", lock_timeout=1,
                                             out=lambda _l: None, residue=True)
        self.assertEqual((ok, lock), (False, None))

    def test_the_residue_still_waits_for_the_load_gate(self):
        steps = ["pytest tools/[host-bound]"]
        env = dict(self.env, HAMS_LINT_LOAD_LIMIT="0.0001", HAMS_LINT_LOAD_TIMEOUT="0")
        lines = []
        ok, lock = lint_lock.begin_heavy_run(env, steps, {steps[0]: 65.0}, "/w", "cmd", out=lines.append, residue=True)
        self.assertEqual((ok, lock), (False, None), lines)

    def test_a_machine_is_claimed_by_one_run_at_a_time_and_a_dead_claim_frees_it(self):
        first = lint_lock.try_claim("mac1-vm", self.env)
        self.assertIsNotNone(first)
        self.assertIsNone(lint_lock.try_claim("mac1-vm", self.env))
        self.assertIsNotNone(lint_lock.try_claim("bruce-yoga", self.env), "claims are per machine")
        self.assertEqual(lint_lock.claimed(["mac1-vm", "bruce-yoga"], self.env), {"mac1-vm"})
        first.close()
        self.assertEqual(lint_lock.claimed(["mac1-vm"], self.env), set())

    def test_a_claim_is_not_inherited_by_a_child_process(self):
        first = lint_lock.try_claim("mac1-vm", self.env)
        self.addCleanup(first.close)
        code = "import sys; sys.path.insert(0, %r); import lint_lock; print(lint_lock.try_claim('mac1-vm', {'XDG_CACHE_HOME': %r}) is None)" % (TOOLS, self.cache)
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "True", "the child sees the claim as taken (it does not hold it)")
        first.close()
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "False", "and gets it once the owner let go: no child kept it open")



    def test_the_odoo_test_lock_is_exclusive_with_an_odoo_run_and_released_together_with_the_claim(self):
        """Tests [@ANCHOR: lint_lock:try_odoo_test_lock]
        Tests [@ANCHOR: lint_lock:held_locks]"""
        directory = os.path.join(self.cache, "odoo-locks")
        odoo_run = lint_lock.try_odoo_test_lock("mac1", directory)  # stands for remote_odoo_test.py holding mac1.lock
        self.assertIsNotNone(odoo_run)
        self.assertIsNone(lint_lock.try_odoo_test_lock("mac1", directory), "an Odoo test run holds it: the lint run must not take it")
        other = lint_lock.try_odoo_test_lock("bruce17", directory)
        self.assertIsNotNone(other, "the lock is per host")
        other.close()
        odoo_run.close()
        taken = lint_lock.try_odoo_test_lock("mac1", directory)
        self.assertIsNotNone(taken)
        with open(os.path.join(directory, "mac1.lock"), encoding="utf-8") as stamp:
            self.assertIn("lint run", stamp.read())
        claim = lint_lock.try_claim("mac1-vm", self.env)
        pair = lint_lock.HeldLocks([claim, taken, None])
        self.assertIsNone(lint_lock.try_odoo_test_lock("mac1", directory))
        pair.close()
        pair.close()
        self.assertEqual(lint_lock.claimed(["mac1-vm"], self.env), set(), "closing the pair released the claim")
        reopened = lint_lock.try_odoo_test_lock("mac1", directory)
        self.assertIsNotNone(reopened, "and the Odoo-test lock")
        reopened.close()


class SlotTests(Base):
    """Tests [@ANCHOR: lint_lock:slot_count] [@ANCHOR: lint_lock:slot_lock_path] [@ANCHOR: lint_lock:enter_slot]
    [@ANCHOR: lint_lock:running_count] [@ANCHOR: lint_cache:cargo_target_dir]: several heavy runs side by side on one machine."""

    def setUp(self):
        super().setUp()
        self.env3 = dict(self.env, HAMS_LINT_SLOTS="3")
        # A real /opt/hams/etc/lint_slots or ~/.config/hams-lint/slots must not leak in: point the setting file at a path that does not exist.
        self.no_file = {"HAMS_LINT_SLOTS_FILE": os.path.join(self.cache, "no_such_slots_file")}

    def test_slot_count_comes_from_the_environment_then_the_machine_entry_then_no_fixed_number(self):
        table = os.path.join(self.cache, "machines.json")
        with open(table, "w", encoding="utf-8") as handle:
            json.dump({"machines": {"devbox": {"lint_slots": 4}, "other": {}}}, handle)
        self.assertEqual(lint_lock.slot_count(dict(self.no_file, HAMS_LINT_SLOTS="6"), table), 6)
        self.assertEqual(lint_lock.slot_count(self.no_file, table), 4)  # devbox is what an unknown host name resolves to
        self.assertEqual(lint_lock.slot_count(dict(self.no_file, HAMS_LINT_MACHINE="other"), table), lint_lock.MAX_RUNS)
        for bad in ("0", "99", "x", "-1", "2.5"):
            self.assertEqual(lint_lock.slot_count(dict(self.no_file, HAMS_LINT_SLOTS=bad), table), 1, bad)
        self.assertEqual(lint_lock.slot_count(self.no_file, os.path.join(self.cache, "missing.json")), lint_lock.MAX_RUNS)

    def test_the_committed_inventory_sets_no_fixed_number_of_runs(self):
        for name in ("devbox", "mac1-vm", "bruce17", "bruce-yoga"):
            self.assertEqual(lint_lock.slot_count(dict(self.no_file, HAMS_LINT_MACHINE=name)), lint_lock.MAX_RUNS, name)

    def test_slot_one_is_the_original_lock_file(self):
        self.assertEqual(lint_lock.slot_lock_path(1, self.env), lint_lock.lock_path(self.env))
        self.assertTrue(lint_lock.slot_lock_path(3, self.env).endswith("run.lock.slot-3"))

    def test_three_runs_hold_three_slots_at_once_and_the_fourth_waits(self):
        # Separate processes: a holder record is named by pid, so one process can hold one slot.
        children = [self.start_holder("/wt/%d\tcmd" % n, slots="3") for n in range(3)]
        qdir = lint_lock.queue_dir(self.env3)
        self.assertEqual(sorted(h["slot"] for h in lock_queue.read_holders(qdir)), [1, 2, 3])
        self.assertEqual(lint_lock.running_count(qdir), 3)
        fourth = lint_lock.RunLock(self.env3)
        self.assertFalse(fourth.acquire("/wt\tcmd", timeout=0.5, out=lambda _l: None, poll=0.1))
        children[1].kill()
        children[1].wait()
        again = lint_lock.RunLock(self.env3)
        self.assertTrue(again.acquire("/wt\tcmd", timeout=10, out=lambda _l: None, poll=0.1))
        self.assertEqual(again.slot, 2)  # the slot that was freed
        again.release()

    def test_release_removes_this_runs_holder_record_while_another_slot_holds_a_newer_one(self):
        qdir = lint_lock.queue_dir(self.env3)
        mine = lint_lock.RunLock(self.env3)
        self.assertTrue(mine.acquire("/wt/mine\tcmd", timeout=10, out=lambda _l: None, poll=0.1))
        self.start_holder("/wt/other\tcmd", slots="3")  # takes the next slot and writes a newer record
        self.assertEqual(len(lock_queue.read_holders(qdir)), 2)
        mine.release()
        remaining = lock_queue.read_holders(qdir)
        self.assertEqual([h["info"] for h in remaining], ["/wt/other\tcmd"])

    def test_local_busy_only_when_every_slot_is_taken(self):
        qdir = lint_lock.queue_dir(self.env3)
        self.start_holder("/wt/1\tcmd", slots="3")
        busy, why = lint_lock.local_busy(self.env3, loadavg=lambda: 0.5, cpu_count=16, qdir=qdir)
        self.assertFalse(busy, why)
        self.start_holder("/wt/2\tcmd", slots="3")
        self.start_holder("/wt/3\tcmd", slots="3")
        busy, why = lint_lock.local_busy(self.env3, loadavg=lambda: 0.5, cpu_count=16, qdir=qdir)
        self.assertTrue(busy)
        self.assertIn("slots are busy", why)

    def test_lock_status_lists_every_slot_on_a_multi_slot_machine(self):
        self.start_holder("/wt/1\tcmd", slots="3")
        self.start_holder("/wt/2\tcmd", slots="3")
        lines = lint_lock.status_lines(self.env3)
        self.assertTrue(any(line.startswith("slots: 3, 2 busy") for line in lines), lines)
        self.assertEqual(len([line for line in lines if "/wt/" in line]), 2, lines)
        self.assertFalse(any(line.startswith("slots:") for line in lint_lock.status_lines(self.env)), "one slot: the old format")

    def test_slot_count_reads_the_setting_files_in_order(self):
        """Tests [@ANCHOR: lint_lock:slots_files]"""
        path = os.path.join(self.cache, "lint_slots")
        env = {"HAMS_LINT_SLOTS_FILE": path, "HAMS_LINT_MACHINE": "mac1-vm"}
        self.assertEqual(lint_lock.slots_files(env), [path], "the override names the only file")
        self.assertEqual(lint_lock.slots_files({"HOME": "/h"})[-1], "/h/.config/hams-lint/slots")
        self.assertEqual(lint_lock.slots_files({})[0], "/opt/hams/etc/lint_slots")
        self.assertEqual(lint_lock.slot_count(env), lint_lock.MAX_RUNS, "no file and no inventory entry: no fixed number")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("3\n# comment\n")
        self.assertEqual(lint_lock.slot_count(env), 3)
        self.assertEqual(lint_lock.slot_count(dict(env, HAMS_LINT_SLOTS="5")), 5, "the environment wins over the file")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("lots\n")
        self.assertEqual(lint_lock.slot_count(dict(env, HAMS_LINT_MACHINE="devbox")), 1, "a typo is one run")

    def test_each_slot_has_its_own_cargo_target_directory(self):
        # The Cargo target directory follows the slot.
        import lint_cache

        one = lint_cache.cargo_target_dir("hams_com", {"XDG_CACHE_HOME": self.cache})
        two = lint_cache.cargo_target_dir("hams_com", {"XDG_CACHE_HOME": self.cache, "HAMS_LINT_SLOT": "2"})
        self.assertEqual(two, one + "-s2")
        self.assertEqual(lint_cache.cargo_target_dir("hams_com", {"XDG_CACHE_HOME": self.cache, "HAMS_LINT_SLOT": "1"}), one)


class SchedulerTests(Base):
    """Tests [@ANCHOR: lint_lock:try_admit] [@ANCHOR: lint_lock:run_need_gb] [@ANCHOR: lint_lock:known_peaks]
    [@ANCHOR: lint_lock:burst_headroom] [@ANCHOR: lint_lock:burst_limits]: when the next queued heavy run starts."""

    def setUp(self):
        super().setUp()
        self.env = {"XDG_CACHE_HOME": self.cache}
        os.makedirs(lint_lock.cache_dir(self.env), exist_ok=True)
        self.qdir = lint_lock.queue_dir(self.env)

    def running(self, reserve_gb=0.0):
        """A held run of this process (the queue ticket, the holder record and slot 1)."""
        lock = lint_lock.RunLock(self.env)
        self.assertTrue(lock._lock_slot(1))
        ticket = lock_queue.take_ticket(self.qdir, info="/wt\tcmd")
        lock_queue.write_holder(self.qdir, "/wt\tcmd", slot=1, ticket=ticket, reserve_gb=reserve_gb)
        self.addCleanup(lock.release)
        lock.ticket = ticket

    def admit(self, hold=lambda _e, **_k: "", now=time.time, **need):
        lock = lint_lock.RunLock(self.env)
        lock.need_gb = need.get("need_gb", 1.0)
        admitted = lock._try_admit(hold=hold, now=now)
        self.addCleanup(lock.release)
        return admitted

    def test_an_empty_machine_starts_a_run_however_full_it_is(self):
        self.assertTrue(self.admit(hold=lambda _e, **_k: "full"))

    def test_a_second_run_needs_room_memory_for_its_peak_and_the_spacing(self):
        self.running(reserve_gb=20.0)
        asked = []

        def hold(_environ, min_mem_gb):
            asked.append(min_mem_gb)
            return "full" if len(asked) == 1 else ""

        self.assertFalse(self.admit(hold=hold, need_gb=5.0), "no room")
        self.assertGreater(asked[0], 16.0 + 5.0 + 19.0, "the floor, its own peak and what the running one has yet to take")
        self.assertTrue(self.admit(hold=hold))
        self.assertFalse(self.admit(), "30 s spacing after a start")
        self.assertTrue(self.admit(now=lambda: time.time() + 31))

    def test_a_waiting_merge_check_goes_before_an_earlier_agents_run(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        lock_queue.take_ticket(self.qdir, info="/agent\tcmd")
        lock_queue.take_ticket(self.qdir, info=lint_lock.MERGE_MARK + "/merge\tcmd", pid=sleeper.pid)
        self.assertFalse(self.admit(), "the merge check's turn, though it came later")

    def test_the_reservation_is_the_largest_step_peaks_side_by_side(self):
        with open(os.path.join(self.cache, "a.json"), "w", encoding="utf-8") as handle:
            json.dump({"peak_gb": {"x": 6.0, "y": 2.0}}, handle)
        peaks = lint_lock.known_peaks(self.cache)
        self.assertEqual(lint_lock.run_need_gb(["x", "y", "z"], peaks, 2), 8.0)
        self.assertEqual(lint_lock.run_need_gb([], peaks, 4), 1.0)

    def test_headroom_is_the_gates_rule_with_a_memory_floor_and_needs_a_measurement(self):
        asked = []

        def hold(environ, **kw):
            asked.append(kw)
            return "" if not asked[1:] else "full"

        self.assertTrue(lint_lock.burst_headroom({}, hold)[0])
        self.assertEqual(asked, [{"min_mem_gb": 24.0, "require": True}])
        self.assertEqual(lint_lock.burst_headroom({}, hold), (False, "full"))
        self.assertEqual(lint_lock.burst_limits({"HAMS_LINT_BURST_MIN_MEM_GB": "8", "HAMS_LINT_BURST_SPACING_SECONDS": "x"}), (8.0, 20.0))


class MutationPinTests(Base):
    """Cases a mutation run (2026-11-17) showed the other tests did not pin."""

    def test_lock_decision_names_the_reason_for_each_outcome(self):
        heavy = {"a": 9999.0}
        self.assertEqual(lint_lock.lock_decision({"HAMS_LINT_NO_LOCK": "1"}, ["a"], heavy), (False, "HAMS_LINT_NO_LOCK=1"))
        self.assertEqual(lint_lock.lock_decision({lint_lock.HELD_ENV: "123"}, ["a"], heavy),
                         (False, "the lock is held by the parent run (pid 123)"))
        self.assertEqual(lint_lock.lock_decision({}, [], heavy),
                         (False, "no step left to run here (cached passes, or sent to other machines)"))
        take, reason = lint_lock.lock_decision({"HAMS_LINT_CHEAP_SECONDS": "100"}, ["a"], {"a": 5.0})
        self.assertEqual((take, reason), (False, "cheap run (known steps total at most 100 s)"))
        self.assertEqual(lint_lock.lock_decision({}, ["a"], heavy), (True, "heavy run"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

# Class anchors (ADR 0113) exercised by the tests above.
# Tests [@ANCHOR: lint_lock:lint_lock_run_lock_class]
