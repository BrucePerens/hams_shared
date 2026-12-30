#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
When may this machine take more work (Bruce, 2026-12-29): the one rule of the lint run gate, its burst slots and extra workers, and test.py's gate.

Add no work while the processors are less than 10 % idle over about a minute, or memory is short (/proc/pressure/memory `some avg60`, or
little MemAvailable). Neither the load average nor CPU pressure holds anything: a load in the hundreds is wanted, and CPU pressure only says
how oversubscribed the processors are, so it is named in the reason and nothing more.
"""

import json
import math
import math
import os
import time

MIN_IDLE_PERCENT = 10.0
MEM_PSI_PERCENT = 10.0
MIN_MEM_GB = 16.0
WINDOW_SECONDS = 60.0
OLDEST_SECONDS = 90.0
YOUNGEST_SECONDS = 30.0
SPACING_SECONDS = 5.0
SHORT_SAMPLE_SECONDS = 2.0


def _number(text, default):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


# [@ANCHOR: host_pressure:limits]
def limits(environ=None):
    """(minimum idle percent, memory pressure percent, minimum available GiB): HAMS_GATE_MIN_IDLE_PERCENT, HAMS_GATE_MEM_PSI_PERCENT,
    HAMS_GATE_MIN_MEM_GB."""
    environ = os.environ if environ is None else environ
    return (_number(environ.get("HAMS_GATE_MIN_IDLE_PERCENT"), MIN_IDLE_PERCENT),
            _number(environ.get("HAMS_GATE_MEM_PSI_PERCENT"), MEM_PSI_PERCENT),
            _number(environ.get("HAMS_GATE_MIN_MEM_GB"), MIN_MEM_GB))


# [@ANCHOR: host_pressure:read_ticks]
def read_ticks(proc_root="/proc"):
    """(idle, total) jiffies of all processors from `proc_root`/stat (iowait is idle; guest time is inside user and nice), or None."""
    try:
        with open(os.path.join(proc_root, "stat"), encoding="utf-8") as handle:
            fields = handle.readline().split()
        values = [int(v) for v in fields[1:9]]
    except (OSError, ValueError):
        return None
    if fields[:1] != ["cpu"] or len(values) < 5:
        return None
    return values[3] + values[4], sum(values)


# [@ANCHOR: host_pressure:pressure]
def pressure(resource, proc_root="/proc"):
    """`some avg60` of `proc_root`/pressure/<resource>, or None."""
    try:
        with open(os.path.join(proc_root, "pressure", resource), encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("some "):
                    for word in line.split()[1:]:
                        if word.startswith("avg60="):
                            return _number(word[len("avg60="):], None)
    except OSError:
        pass
    return None


# [@ANCHOR: host_pressure:mem_available_gb]
def mem_available_gb(proc_root="/proc"):
    """MemAvailable in GiB, or None."""
    try:
        with open(os.path.join(proc_root, "meminfo"), encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / (1024.0 * 1024.0)
    except (OSError, ValueError, IndexError):
        pass
    return None


def samples_path(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("HAMS_CPU_SAMPLES"):
        return environ["HAMS_CPU_SAMPLES"]
    base = environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "hams-lint", "cpu.samples")


def _percent(first, second):
    if first is None or second is None or second[1] <= first[1]:
        return None
    return max(0.0, min(100.0, 100.0 * (second[0] - first[0]) / (second[1] - first[1])))


# [@ANCHOR: host_pressure:idle_percent]
def idle_percent(environ=None, proc_root="/proc", sleep=time.sleep, now=time.monotonic):
    """The share of processor time that was idle over about the last minute, 0 to 100, or None. The samples of every caller on the machine are
    kept in one small file (`samples_path`), so the average needs no waiting; with no sample 30 to 90 seconds old it measures 2 seconds."""
    current = read_ticks(proc_root)
    if current is None:
        return None
    path, stamp = samples_path(environ), now()
    try:
        with open(path, encoding="utf-8") as handle:
            kept = [(float(t), int(i), int(n)) for t, i, n in json.load(handle)]
    except (OSError, ValueError, TypeError):
        kept = []
    kept = [row for row in kept if math.isfinite(row[0]) and 0 <= stamp - row[0] <= OLDEST_SECONDS]  # a reboot restarts the clock and the counters
    if not kept or stamp - kept[-1][0] >= SPACING_SECONDS:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open("%s.%d" % (path, os.getpid()), "w", encoding="utf-8") as handle:
                json.dump(kept + [(stamp, current[0], current[1])], handle)
            os.replace("%s.%d" % (path, os.getpid()), path)
        except OSError:
            pass  # an unwritable cache costs only the short measurement below
    old = [row for row in kept if stamp - row[0] >= YOUNGEST_SECONDS]
    if old:
        oldest = min(old, key=lambda row: abs(stamp - row[0] - WINDOW_SECONDS))
        value = _percent((oldest[1], oldest[2]), current)
        if value is not None:
            return value
    sleep(SHORT_SAMPLE_SECONDS)
    return _percent(current, read_ticks(proc_root))


# [@ANCHOR: host_pressure:verdict]
def verdict(idle, mem_psi, mem_gb, cpu_psi, min_idle, mem_psi_limit, min_mem_gb):
    """Why no work may be added, or "" when it may. A signal that is None does not hold. Pure."""
    held = []
    if idle is not None and idle < min_idle:
        held.append("the processors were %.0f%% idle over the last minute (hold below %.0f%%)" % (idle, min_idle))
    if mem_psi is not None and mem_psi >= mem_psi_limit:
        held.append("tasks waited for memory %.0f%% of the last minute (limit %.0f%%)" % (mem_psi, mem_psi_limit))
    if mem_gb is not None and mem_gb < min_mem_gb:
        held.append("%.0f GiB of memory available (needs %.0f)" % (mem_gb, min_mem_gb))
    if held and cpu_psi is not None:
        held.append("CPU pressure %.0f%%, for information" % cpu_psi)
    return "; ".join(held)


# [@ANCHOR: host_pressure:hold]
def hold(environ=None, min_mem_gb=None, proc_root="/proc", require=False, sleep=time.sleep, now=time.monotonic):
    """`verdict` of this machine now: "" when more work may start. `min_mem_gb` replaces the memory floor. With `require`, idle time or memory
    that cannot be measured also holds (for extra work, which is not added blind)."""
    min_idle, mem_psi_limit, floor = limits(environ)
    idle, mem_gb = idle_percent(environ, proc_root, sleep, now), mem_available_gb(proc_root)
    if require and (idle is None or mem_gb is None):
        return "the processor or memory load cannot be measured"
    return verdict(idle, pressure("memory", proc_root), mem_gb, pressure("cpu", proc_root), min_idle, mem_psi_limit,
                   floor if min_mem_gb is None else min_mem_gb)


# [@ANCHOR: host_pressure:tree_rss_gb]
def tree_rss_gb(pid, proc_root="/proc"):
    """Resident memory, in GiB, of process `pid` and all its descendants now (shared pages count once per process)."""
    children, rss = {}, {}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return 0.0
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, "stat"), encoding="utf-8", errors="replace") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
            children.setdefault(int(fields[1]), []).append(int(name))
            rss[int(name)] = int(fields[21])
        except (OSError, IndexError, ValueError):
            continue
    pages, todo = 0, [int(pid)]
    while todo:
        current = todo.pop()
        pages += rss.get(current, 0)
        todo.extend(children.get(current, ()))
    return pages * os.sysconf("SC_PAGE_SIZE") / 1024.0 ** 3


# [@ANCHOR: host_pressure:free_jobs]
def free_jobs(environ=None, cpus=None, idle=None):
    """Parallel steps for a run starting now: one per idle processor, at least 2."""
    cpus = cpus or os.cpu_count() or 2
    idle = idle_percent(environ) if idle is None else idle
    return max(2, cpus // 2 if idle is None else int(cpus * idle / 100.0))
