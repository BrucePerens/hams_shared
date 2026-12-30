#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Run lock and load gate for run_linters.py.

Many agents lint at once on the shared dev box. Each `run_linters.py --changed` starts as many
workers as half the cores; ten of them together push the load to 50, every timing-sensitive test
fails, and each run takes 20-40 minutes instead of 5. So heavy runs queue:

  * RUN LOCK. One heavy run per machine (and per user): an exclusive flock on
    `~/.cache/hams-lint/run.lock`, fronted by the FIFO ticket queue of `lock_queue.py` (the queue
    test.py uses), so waiters are served in order and each prints
    "waiting for the lint run in <worktree> (pid N), position K". The kernel drops the flock when
    the holder dies, and a dead waiter's ticket is ignored (pid and start time are checked), so
    nothing can be left stale. The lock is per machine: a run on another host (run_linters.py
    --remote) takes that host's own lock.
  * CHEAP BYPASS. A run whose uncached steps all have a known duration and add up to no more than
    HAMS_LINT_CHEAP_SECONDS (default 60) takes no lock and no gate: `--only check_summation_bias`
    must not wait behind a half-hour run. A step with no recorded duration counts as heavy. A run
    in which every step is a cached pass takes no lock either.
  * LOAD GATE. After the lock is held, a heavy run waits (bounded) until the one-minute load
    average is at or below the limit (default: the number of cores) and fails clearly when it
    does not get there. Same environment names as test.py's CI load gate: HAMS_SKIP_CI_LOAD_GATE=1
    skips it, HAMS_CI_LOAD_GATE_RATIO scales the limit (cores x ratio), HAMS_CI_LOAD_GATE_TIMEOUT
    bounds the wait; HAMS_LINT_LOAD_LIMIT / HAMS_LINT_LOAD_TIMEOUT (or --load-limit /
    --load-timeout) override those for lint only. The runner-process check of test.py's gate is not
    used here: a lint run does not need the box free of CI, only not overloaded.
  * DISTRIBUTION (2026-11-03, narrowed 2026-11-08: overflow only). A run that would have to queue here, because every slot is
    taken or a run waits for one (on a single-slot machine also: the load is above the limit), does not wait while another machine is idle: run_linters.py
    --remote auto ships the whole run (every step the machine can run) to the least-loaded capable
    machine, which has its own lock and gate, and takes this lock only for the steps that must stay
    here. That remainder (git history, network, this checkout: about 75 s in all) does not queue behind
    other runs either when its known durations total at most HAMS_LINT_RESIDUE_SECONDS (default 240): it
    waits only for the load gate. `local_busy` is that decision; `claim` keeps two runs on this machine from picking the same
    idle machine at the same moment (an flock per machine, held while the run's share is executing).
  * SCHEDULER (2026-12-29). No fixed number of runs. The next queued run starts when the machine has room (`host_pressure`: over 10 % idle
    for the last minute, memory not under pressure) and its recorded memory peak fits, at least 30 s after the last start; merge checks go
    ahead of agents' runs (`RunLock._try_admit`). Each running run holds a slot file whose number names its Cargo target directory and TMPDIR.
  * OVERRIDES. HAMS_LINT_NO_LOCK=1 (CI, a machine that is used by one run at a time) takes no lock;
    the gate has its own switch above. The holder exports HAMS_LINT_LOCK_HELD so the runs it
    starts itself (tests that call run_linters.py) never queue behind their own parent.
"""

import fcntl
import json
import math
import os
import re
import statistics
import sys
import time

import host_pressure
import lock_queue
import runner_slots

DEFAULT_CHEAP_SECONDS = 60.0
DEFAULT_RESIDUE_SECONDS = 240.0
DEFAULT_LOAD_TIMEOUT_SECONDS = 900.0
EXIT_TEMPFAIL = lock_queue.EXIT_WAIT_TIMEOUT  # 75, same as test.py's wait timeout
POLL_SECONDS = 15.0
HELD_ENV = "HAMS_LINT_LOCK_HELD"


def cache_dir(environ=None):
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "hams-lint")


def lock_path(environ=None):
    return os.path.join(cache_dir(environ), "run.lock")


SLOTS_ENV = "HAMS_LINT_SLOTS"
SLOT_ENV = "HAMS_LINT_SLOT"
SLOT_NICE = 10
# No fixed number of runs (Bruce, 2026-12-29): slot numbers only name each run's Cargo and temporary directory; admission decides.
MAX_RUNS = 64
SPACING_SECONDS = 30.0
UNKNOWN_STEP_GB = 1.0
MERGE_MARK = "[merge] "
MACHINES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lint_machines.json")


SLOTS_FILE = "/opt/hams/etc/lint_slots"


# [@ANCHOR: lint_lock:slots_files]
def slots_files(environ=None):
    """The setting files `slot_count` reads, first match wins: `$HAMS_LINT_SLOTS_FILE` alone when set (tests), else the machine-wide
    `/opt/hams/etc/lint_slots` (like test.py's `test_slots`), then the user's `~/.config/hams-lint/slots`. The first line holds the number.
    Full entry: tools/README.md."""
    environ = os.environ if environ is None else environ
    if environ.get("HAMS_LINT_SLOTS_FILE"):
        return [environ["HAMS_LINT_SLOTS_FILE"]]
    home = environ.get("HOME") or os.path.expanduser("~")
    return [SLOTS_FILE, os.path.join(home, ".config", "hams-lint", "slots")]


# [@ANCHOR: lint_lock:slot_count]
def slot_count(environ=None, machines_file=None):
    """How many heavy lint runs this machine lets go at once: HAMS_LINT_SLOTS, else the first line of the setting file (`slots_files`), else `lint_slots` of this machine's entry in
    lint_machines.json (the entry lint_cache.machine_name picks), else MAX_RUNS (no fixed limit: admission decides). A value that is not a
    whole number from 1 to runner_slots.MAX_SLOTS means one run (a typo must not stop the lint, and one is the safe answer). Full entry: tools/README.md."""
    environ = os.environ if environ is None else environ
    if environ.get(SLOTS_ENV):
        try:
            return runner_slots.parse_slot_count(environ[SLOTS_ENV], SLOTS_ENV)
        except runner_slots.SlotConfigError:
            return 1
    for path in slots_files(environ):
        try:
            with open(path, encoding="utf-8") as handle:
                first_line = handle.readline()
        except OSError:
            continue  # no such file (the machine has not opted in this way) or unreadable: the next source
        try:
            return runner_slots.parse_slot_count(first_line, path)
        except runner_slots.SlotConfigError:
            return 1
    try:
        import lint_cache

        name = lint_cache.machine_name(environ, machines_file)
        with open(machines_file or MACHINES_FILE, encoding="utf-8") as handle:
            entry = json.load(handle).get("machines", {}).get(name, {})
        return runner_slots.parse_slot_count(entry["lint_slots"], "lint_slots") if "lint_slots" in entry else MAX_RUNS
    except runner_slots.SlotConfigError:
        return 1
    except (OSError, ValueError, AttributeError):
        return MAX_RUNS


DEFAULT_BURST_MIN_MEM_GB = 24.0
DEFAULT_BURST_SPACING_SECONDS = 20.0


# [@ANCHOR: lint_lock:burst_limits]
def burst_limits(environ=None):
    """(minimum available GiB, spacing seconds) an extra worker or batch needs: HAMS_LINT_BURST_MIN_MEM_GB (24), HAMS_LINT_BURST_SPACING_SECONDS (20)."""
    environ = os.environ if environ is None else environ
    return (_finite(environ.get("HAMS_LINT_BURST_MIN_MEM_GB"), DEFAULT_BURST_MIN_MEM_GB),
            _finite(environ.get("HAMS_LINT_BURST_SPACING_SECONDS"), DEFAULT_BURST_SPACING_SECONDS))


# [@ANCHOR: lint_lock:burst_headroom]
def burst_headroom(environ=None, hold=host_pressure.hold):
    """(ok, reason): may one more worker or batch start: the gate's own rule (`host_pressure`), with the burst memory floor,
    and nothing added when it cannot be measured. Full entry: tools/README.md."""
    why = hold(environ, min_mem_gb=burst_limits(environ)[0], require=True)
    return not why, why or "the processors and memory have room"


# [@ANCHOR: lint_lock:slot_lock_path]
def slot_lock_path(slot, environ=None):
    """The lock file of `slot`: run.lock for slot 1 (so a checkout without slots excludes the slotted runs on it), run.lock.slot-K."""
    return runner_slots.slot_lock_path(lock_path(environ), slot)


def queue_dir(environ=None):
    return lock_queue.queue_dir_for_lock(lock_path(environ), {})


def _finite(text, default):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def cheap_seconds(environ=None):
    environ = os.environ if environ is None else environ
    return _finite(environ.get("HAMS_LINT_CHEAP_SECONDS"), DEFAULT_CHEAP_SECONDS)


def known_durations(directory=None):
    """step name -> median recorded seconds, over every cache file of this user (`lint_exec.Cache`
    stores the last measured duration of each step it ran). Unreadable files are skipped."""
    directory = directory or cache_dir()
    samples = {}
    try:
        names = os.listdir(directory)
    except OSError:
        return {}
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                data = json.load(handle)
            seconds = data.get("seconds", {})
        except (OSError, ValueError, AttributeError):
            continue
        for step, value in seconds.items():
            if isinstance(value, (int, float)) and math.isfinite(value):
                samples.setdefault(step, []).append(float(value))
    return {step: statistics.median(values) for step, values in samples.items()}


def is_cheap(step_names, durations, threshold):
    """True when every step has a recorded duration and they add up to at most `threshold`.
    Steps with no recorded duration are heavy. No steps at all is cheap (nothing to protect)."""
    total = 0.0
    for name in step_names:
        if name not in durations:
            return False
        total += durations[name]
    return total <= threshold


def lock_decision(environ, pending_names, durations):
    """(take_lock: bool, reason: str). `pending_names` are the steps that will actually run
    (cached passes and static failures excluded)."""
    if environ.get("HAMS_LINT_NO_LOCK") == "1":
        return False, "HAMS_LINT_NO_LOCK=1"
    if environ.get(HELD_ENV):
        return False, "the lock is held by the parent run (pid %s)" % environ[HELD_ENV]
    if not pending_names:
        return False, "no step left to run here (cached passes, or sent to other machines)"
    threshold = cheap_seconds(environ)
    if is_cheap(pending_names, durations, threshold):
        return False, "cheap run (known steps total at most %g s)" % threshold
    return True, "heavy run"


def residue_seconds(environ=None):
    environ = os.environ if environ is None else environ
    return _finite(environ.get("HAMS_LINT_RESIDUE_SECONDS"), DEFAULT_RESIDUE_SECONDS)


def describe_info(worktree, command):
    return "%s\t%s" % (worktree, command)


def _split_info(info):
    worktree, _, command = (info or "").partition("\t")
    return worktree or "?", command


# [@ANCHOR: lint_lock:waiting_message]
def waiting_message(qdir, pid=None, slots=1):
    """'waiting for the lint run in <worktree> (pid N), position K'."""
    pid = os.getpid() if pid is None else pid
    holder = lock_queue.read_holder(qdir)
    # The running holder keeps its own ticket (lock_queue keeps it for the whole run); it is not ahead
    # of anyone in the waiting line. With slots every running holder's ticket is one of those.
    running_pids = {h.get("pid") for h in lock_queue.read_holders(qdir)} if slots > 1 else {holder.get("pid")} if holder else set()
    tickets = [t for t in lock_queue.live_tickets(qdir, clean=False) if t["pid"] not in running_pids]
    position = len(tickets) + 1
    for index, ticket in enumerate(tickets, 1):
        if ticket["pid"] == pid:
            position = index
            break
    if holder:
        worktree, _command = _split_info(holder.get("info"))
        return "waiting for the lint run in %s (pid %s), position %d" % (worktree, holder.get("pid"), position)
    return "waiting for another lint run (holder not recorded), position %d" % position


# [@ANCHOR: lint_lock:lint_lock_run_lock_class]
class RunLock:
    """The machine-wide run lock. `acquire` returns True when held, False on timeout. With `slots` > 1 (see `slot_count`)
    that many runs hold one lock file each at the same time; `slot` is the number taken (1 when there is one slot)."""

    # [@ANCHOR: lint_lock:run_lock_init]
    def __init__(self, environ=None, slots=None):
        self.environ = os.environ if environ is None else environ
        self.path = lock_path(self.environ)
        self.qdir = queue_dir(self.environ)
        self.slots = slot_count(self.environ) if slots is None else slots
        self.need_gb = UNKNOWN_STEP_GB
        self.fd = None
        self.slot = None
        self.ticket = None

    def _lock_slot(self, slot):
        """One non-blocking flock of `slot`; keeps it open in self.fd and returns True when it was free."""
        fd = os.open(slot_lock_path(slot, self.environ), os.O_CREAT | os.O_RDWR, 0o666)  # not inheritable: steps never hold it
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.fd, self.slot = fd, slot
        return True

    # [@ANCHOR: lint_lock:run_lock_try_flock]
    def _try_flock(self):
        """One non-blocking pass over the slot files, lowest first; keeps the first one it locks open in self.fd."""
        return any(self._lock_slot(slot) for slot in range(1, self.slots + 1))

    # [@ANCHOR: lint_lock:try_admit]
    def _try_admit(self, hold=host_pressure.hold, now=time.time):
        """The scheduler of every heavy run, merge checks and agents' alike. With no run on this machine one starts at once. Else: it must be
        this waiter's turn (merge checks first, then arrival), the last start at least SPACING_SECONDS ago, the machine must have room
        (`host_pressure.hold`), and this run's recorded memory peak must fit beside what the running ones have yet to take.
        HAMS_LINT_SCHEDULER=off leaves only the slot cap (tests). Full entry: tools/README.md."""
        if self.environ.get("HAMS_LINT_SCHEDULER") == "off":
            return self._try_flock()
        stamp = os.path.join(cache_dir(self.environ), "admit")
        fd = os.open(stamp, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            holders = lock_queue.read_holders(self.qdir)
            running = {h.get("ticket") for h in holders}
            waiting = [t for t in lock_queue.live_tickets(self.qdir, clean=False) if t["name"] not in running]
            waiting.sort(key=lambda t: (not t["info"].startswith(MERGE_MARK), t["seq"]))
            if waiting and waiting[0]["pid"] != os.getpid():
                return False
            if holders:
                info = os.fstat(fd)
                if info.st_size and now() - info.st_mtime < SPACING_SECONDS:
                    return False
                unused = sum(max(0.0, h.get("reserve_gb", 0.0) - host_pressure.tree_rss_gb(h["pid"])) for h in holders)
                if hold(self.environ, min_mem_gb=host_pressure.limits(self.environ)[2] + unused + self.need_gb):
                    return False
            if not self._try_flock():
                return False
            os.pwrite(fd, b"1", 0)
            os.utime(fd)
            return True
        finally:
            os.close(fd)

    # [@ANCHOR: lint_lock:run_lock_acquire]
    def acquire(self, info, timeout=None, out=print, report_every=30.0, poll=1.5, sleep=time.sleep, now=time.time):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if self.environ.get("HAMS_RUN_PRIORITY") == "merge":
            info = MERGE_MARK + info
        status, ticket = lock_queue.acquire(
            self.qdir,
            self._try_admit,
            info=info,
            timeout=timeout,
            poll=poll,
            report_every=report_every,
            sleep=sleep,
            now=now,
            out=lambda _line: out("[*] " + waiting_message(self.qdir, slots=self.slots)),
            slots=self.slots,
        )
        if status != lock_queue.ACQUIRED:
            return False
        self.ticket = ticket
        lock_queue.write_holder(self.qdir, info, slot=self.slot, ticket=ticket, reserve_gb=round(self.need_gb, 2))
        # Runs started by this one (tests that call run_linters.py) must not queue behind us.
        os.environ[HELD_ENV] = str(os.getpid())
        os.environ[SLOT_ENV] = str(self.slot)
        return True

    # [@ANCHOR: lint_lock:run_lock_release]
    def release(self):
        if self.ticket:
            lock_queue.release_ticket(self.qdir, self.ticket)
            self.ticket = None
        # This process's own record, by name: with several slots the newest record (`read_holder`) is usually another run's.
        start = lock_queue.proc_start_time(os.getpid())
        if start is not None:
            try:
                os.unlink(os.path.join(self.qdir, "holder-%d-%d" % (os.getpid(), start)))
            except OSError:
                pass
        if self.fd is not None:
            try:
                os.close(self.fd)  # drops the flock
            except OSError:
                pass
            self.fd = None
        os.environ.pop(HELD_ENV, None)
        os.environ.pop(SLOT_ENV, None)


# [@ANCHOR: lint_lock:enter_slot]
def enter_slot(lock, environ=None, base_tmp=None):
    """Give a run that holds a slot of a machine with several its own working space: it runs at nice SLOT_NICE, and with
    a slot above 1 its TMPDIR is `<TMPDIR or /tmp>/s<K>` (created; short, see below). Returns the environment changes
    ({} for a run without a lock or with a single slot) so the caller can pass them on to steps whose environment was
    captured earlier. Full entry: tools/README.md."""
    environ = os.environ if environ is None else environ
    if lock is None or lock.slot is None or lock.slots <= 1:
        return {}
    try:
        os.nice(SLOT_NICE)
    except OSError:
        pass
    base = base_tmp or environ.get("TMPDIR") or "/tmp"
    # Slot 1 keeps the caller's TMPDIR; a later slot gets `<TMPDIR>/s<K>`. The name is deliberately short: Chrome's profile
    # directory lives under TMPDIR and its singleton socket path must stay under the 107 bytes of a unix socket address
    # (`<TMPDIR>/hams-lint-slot-1/owl_x/com.google.Chrome.x/SingletonSocket` was 119 and failed 2026-11-08).
    if lock.slot > 1:
        if re.fullmatch(r"s\d+", os.path.basename(base)):
            base = os.path.dirname(base)
        base = os.path.join(base, "s%d" % lock.slot)
        os.makedirs(base, exist_ok=True)
    changes = {SLOT_ENV: str(lock.slot), "TMPDIR": base}
    os.environ.update(changes)
    return changes


# [@ANCHOR: lint_lock:running_count]
def running_count(qdir):
    """How many runs hold a slot right now (live holder records, one per slot)."""
    return len(lock_queue.read_holders(qdir))


# [@ANCHOR: lint_lock:local_busy]
def local_busy(environ=None, loadavg=None, cpu_count=None, qdir=None, slots=None):
    """(busy, reason): True when a heavy run started now would wait here for a slot: every slot is taken or a run waits for one.
    With a single slot that is "a lint run holds or waits for the lock", as before, and also a 1-minute load average above the
    limit; with several slots the load does not count (the run waits at the load gate instead, which `load_limit` sizes for the
    machine). Takes no lock; reads the queue only."""
    environ = os.environ if environ is None else environ
    qdir = qdir or queue_dir(environ)
    slots = slot_count(environ) if slots is None else slots
    tickets = lock_queue.live_tickets(qdir, clean=False)
    holders = lock_queue.read_holders(qdir)
    if slots <= 1:
        if tickets or lock_queue.read_holder(qdir):
            return True, "%d lint run(s) hold or wait for the lock here" % max(len(tickets), 1)
    else:
        running = {h.get("ticket") for h in holders if h.get("ticket")}
        running_pids = {h.get("pid") for h in holders}  # a holder written by an older checkout names no ticket
        waiting = [t for t in tickets if t["name"] not in running and t["pid"] not in running_pids]
        if len(holders) >= slots:
            return True, "all %d lint slots are busy here (%d waiting)" % (slots, len(waiting))
        if waiting:
            return True, "%d lint run(s) wait for a slot here (%d of %d slots running)" % (len(waiting), len(holders), slots)
    if slots > 1:
        # A machine with several slots (the dev box) is not "busy" because its load is high: that is its other work, mostly niced
        # (cargo tests, the other lint runs), and a smaller machine would finish later than this run waiting at the load gate.
        return False, "a lint slot is free (%d of %d running)" % (len(holders), slots)
    if environ.get("HAMS_SKIP_CI_LOAD_GATE") == "1":
        return False, "the lock is free"
    try:
        current = (loadavg or (lambda: os.getloadavg()[0]))()
    except OSError:
        return False, "the lock is free"
    limit = load_limit(environ, cpu_count=cpu_count)
    if current > limit:
        return True, "load %.1f is above the lint limit %.1f" % (current, limit)
    return False, "the lock is free and the load is %.1f" % current


def claim_dir(environ=None):
    return os.path.join(cache_dir(environ), "claims")


def try_claim(machine, environ=None):
    """Claim `machine` for the whole run of this process: an exclusive non-blocking flock on
    claims/<machine>.lock. Returns the open file (close it to release; the kernel drops it when the process
    dies) or None when another run on this machine has it."""
    directory = claim_dir(environ)
    try:
        os.makedirs(directory, exist_ok=True)
        handle = open(os.path.join(directory, machine + ".lock"), "a+", encoding="utf-8")  # noqa: SIM115 - held by the caller
    except OSError:
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


# [@ANCHOR: lint_lock:held_locks]
class HeldLocks:
    """Several open lock files released together: `close()` closes every one (and may be called again). Full entry: tools/README.md."""

    def __init__(self, handles):
        self.handles = [handle for handle in handles if handle is not None]

    def close(self):
        for handle in self.handles:
            handle.close()


ODOO_TEST_LOCK_DIR = os.path.expanduser("~/.cache/hams-remote-test")


# [@ANCHOR: lint_lock:try_odoo_test_lock]
def try_odoo_test_lock(lock_name, directory=None):
    """Take the dev box's Odoo-test lock for a remote host without waiting; None when an Odoo test run holds it. Full entry: tools/README.md."""
    directory = directory or ODOO_TEST_LOCK_DIR
    try:
        os.makedirs(directory, exist_ok=True)
        handle = open(os.path.join(directory, lock_name + ".lock"), "a+", encoding="utf-8")  # noqa: SIM115 - held by the caller
    except OSError:
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write("pid %d lint run since %s\n" % (os.getpid(), time.strftime("%Y-%m-%dT%H:%M:%S")))
    handle.flush()
    return handle


def claimed(machines, environ=None):
    """The subset of `machines` that another run holds a claim on right now."""
    taken = set()
    for machine in machines:
        handle = try_claim(machine, environ)
        if handle is None:
            taken.add(machine)
        else:
            handle.close()
    return taken


# [@ANCHOR: lint_lock:lock_status_lines]
def status_lines(environ=None):
    """For `--lock-status`: the holder and the queue."""
    qdir = queue_dir(environ)
    return lock_queue.describe_queue(qdir, slots=slot_count(environ))


# [@ANCHOR: lint_lock:load_limit]
def load_limit(environ=None, cpu_count=None, override=None):
    """The 1-minute load average above which a heavy run does not start."""
    environ = os.environ if environ is None else environ
    cores = cpu_count or os.cpu_count() or 1
    if override is not None:
        return float(override)
    if environ.get("HAMS_LINT_LOAD_LIMIT"):
        return _finite(environ["HAMS_LINT_LOAD_LIMIT"], float(cores))
    ratio = _finite(environ.get("HAMS_CI_LOAD_GATE_RATIO"), machine_load_ratio(environ))
    return max(1.0, cores * ratio)


# [@ANCHOR: lint_lock:machine_load_ratio]
def machine_load_ratio(environ=None, machines_file=None):
    """The load-per-core ratio of this machine's load gate for lint: `lint_load_ratio` of its entry in lint_machines.json (the dev box: 1.5,
    because with several lint slots and niced cargo tests the load runs above the core count by design), else 1.0. Full entry: tools/README.md."""
    environ = os.environ if environ is None else environ
    try:
        import lint_cache

        name = lint_cache.machine_name(environ, machines_file)
        with open(machines_file or MACHINES_FILE, encoding="utf-8") as handle:
            value = json.load(handle).get("machines", {}).get(name, {}).get("lint_load_ratio", 1.0)
        return _finite(value, 1.0) if isinstance(value, (int, float)) and value > 0 else 1.0
    except (OSError, ValueError, AttributeError):
        return 1.0


def load_timeout(environ=None, override=None):
    environ = os.environ if environ is None else environ
    if override is not None:
        return float(override)
    for name in ("HAMS_LINT_LOAD_TIMEOUT", "HAMS_CI_LOAD_GATE_TIMEOUT"):
        if environ.get(name):
            return _finite(environ[name], DEFAULT_LOAD_TIMEOUT_SECONDS)
    return DEFAULT_LOAD_TIMEOUT_SECONDS


# [@ANCHOR: lint_lock:wait_for_room]
def wait_for_room(timeout, environ=None, hold=host_pressure.hold, sleep=time.sleep, now=time.monotonic, out=print):
    """Block while `host_pressure.hold` (test.py's rule too) says the machine has no room. True when the run may start (also at once when
    HAMS_SKIP_CI_LOAD_GATE=1), False after `timeout` seconds (it prints why). Polls every 15 s. Full entry: tools/README.md."""
    environ = os.environ if environ is None else environ
    if environ.get("HAMS_SKIP_CI_LOAD_GATE") == "1":
        out("[*] Skipping the lint load gate (HAMS_SKIP_CI_LOAD_GATE=1).")
        return True
    why = hold(environ)
    if not why:
        return True
    deadline = now() + timeout
    out("[*] No room to start: %s. Waiting up to %d s (HAMS_SKIP_CI_LOAD_GATE=1 skips this)." % (why, int(timeout)))
    while now() < deadline:
        sleep(min(POLL_SECONDS, max(0.0, deadline - now())))
        why = hold(environ)
        if not why:
            out("[*] There is room now: starting.")
            return True
    out("ERROR: %s after %d s. Not starting a heavy lint run. Run again later, raise --load-timeout, or set HAMS_SKIP_CI_LOAD_GATE=1."
        % (why, int(timeout)))
    return False


def wait_for_load(limit, timeout, environ=None, loadavg=None, sleep=time.sleep, now=time.monotonic, out=print):
    """Block until the 1-minute load average is at or below `limit`. True when the run may start,
    False when `timeout` seconds passed first. HAMS_SKIP_CI_LOAD_GATE=1 skips the wait."""
    environ = os.environ if environ is None else environ
    if environ.get("HAMS_SKIP_CI_LOAD_GATE") == "1":
        out("[*] Skipping the lint load gate (HAMS_SKIP_CI_LOAD_GATE=1).")
        return True
    loadavg = loadavg or (lambda: os.getloadavg()[0])
    try:
        current = loadavg()
    except OSError:
        return True  # no load average on this platform: nothing to gate on
    if current <= limit:
        return True
    deadline = now() + timeout
    out(
        "[*] The one-minute load average is %.1f, above the lint limit of %.1f: waiting up to %d s for it to "
        "fall (HAMS_SKIP_CI_LOAD_GATE=1 skips this, HAMS_LINT_LOAD_LIMIT / --load-limit change it)."
        % (current, limit, int(timeout))
    )
    while now() < deadline:
        sleep(min(POLL_SECONDS, max(0.0, deadline - now())))
        try:
            current = loadavg()
        except OSError:
            return True
        if current <= limit:
            out("[*] Load average %.1f: starting." % current)
            return True
    out(
        "ERROR: the load average is still %.1f (limit %.1f) after %d s. Not starting a heavy lint run: its "
        "timing tests would fail for load, not for code. Run again when the box is quiet, raise "
        "--load-timeout, or set HAMS_SKIP_CI_LOAD_GATE=1." % (current, limit, int(timeout))
    )
    return False


# [@ANCHOR: lint_lock:gate]
def gate(environ, load_limit_override=None, load_timeout_override=None, out=print, hold=host_pressure.hold):
    """The gate of a heavy lint run: idle processor time and memory (`wait_for_room`), unless somebody set a load limit explicitly
    (`--load-limit`, HAMS_LINT_LOAD_LIMIT, HAMS_CI_LOAD_GATE_RATIO): then the 1-minute load average against `load_limit`. Full entry: tools/README.md."""
    explicit = (load_limit_override is not None or environ.get("HAMS_LINT_LOAD_LIMIT") or environ.get("HAMS_CI_LOAD_GATE_RATIO"))
    timeout = load_timeout(environ, load_timeout_override)
    if not explicit:
        return wait_for_room(timeout, environ=environ, hold=hold, out=out)
    return wait_for_load(load_limit(environ, override=load_limit_override), timeout, environ=environ, out=out)


# [@ANCHOR: lint_lock:run_need_gb]
def run_need_gb(pending_names, peaks, jobs):
    """GiB to reserve for a run: the `jobs` largest recorded step peaks side by side (a step never measured counts UNKNOWN_STEP_GB)."""
    sizes = sorted((peaks.get(name, UNKNOWN_STEP_GB) for name in pending_names), reverse=True)
    return max(UNKNOWN_STEP_GB, sum(sizes[:max(1, jobs)]))


# [@ANCHOR: lint_lock:known_peaks]
def known_peaks(directory=None):
    """step name -> largest recorded peak memory in GiB, over every cache file of this user."""
    directory = directory or cache_dir()
    peaks = {}
    try:
        names = os.listdir(directory)
    except OSError:
        return {}
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                data = json.load(handle).get("peak_gb", {})
            for step, value in data.items():
                peaks[step] = max(peaks.get(step, 0.0), _finite(value, 0.0))
        except (OSError, ValueError, AttributeError):
            continue
    return peaks


# [@ANCHOR: lint_lock:begin_heavy_run]
def begin_heavy_run(environ, pending_names, durations, worktree, command, lock_timeout=None,
                    load_limit_override=None, load_timeout_override=None, out=print, residue=False, need_gb=UNKNOWN_STEP_GB):
    """Everything run_linters.py does before it starts steps. Returns (ok, RunLock or None); on
    not ok the caller exits with EXIT_TEMPFAIL after printing what `out` received.

    `residue`: the rest of this run went to other machines, so these are the few steps that had to stay
    (or came back): when they are short they take no place in the queue, only the load gate."""
    take, reason = lock_decision(environ, pending_names, durations)
    if take and residue and is_cheap(pending_names, durations, residue_seconds(environ)):
        out("[*] lint lock not needed: the steps left here total at most %g s (the rest of the run is on other machines)"
            % residue_seconds(environ))
        if not gate(environ, load_limit_override, load_timeout_override, out=out):
            return False, None
        return True, None
    if not take:
        if reason.startswith(("cheap", "no step")):
            out("[*] lint lock not needed: " + reason)
        return True, None
    lock = RunLock(environ)
    lock.need_gb = need_gb
    if not lock.acquire(describe_info(worktree, command), timeout=lock_timeout, out=out):
        out("ERROR: gave up waiting for the lint run lock after %g s (%s)." % (lock_timeout, lock.path))
        return False, None
    explicit = load_limit_override is not None or environ.get("HAMS_LINT_LOAD_LIMIT") or environ.get("HAMS_CI_LOAD_GATE_RATIO")
    if explicit and not gate(environ, load_limit_override, load_timeout_override, out=out):
        lock.release()
        return False, None
    return True, lock


if __name__ == "__main__":  # pragma: no cover
    print("\n".join(status_lines()))
    sys.exit(0)
