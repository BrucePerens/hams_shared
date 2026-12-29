#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""host_pressure.py against files standing in for /proc."""
import os
import tempfile
import unittest

import host_pressure


class HostPressureTests(unittest.TestCase):
    """Tests [@ANCHOR: host_pressure:limits] [@ANCHOR: host_pressure:read_ticks] [@ANCHOR: host_pressure:pressure]
    [@ANCHOR: host_pressure:mem_available_gb] [@ANCHOR: host_pressure:idle_percent] [@ANCHOR: host_pressure:verdict]
    [@ANCHOR: host_pressure:hold]"""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = scratch.name
        os.makedirs(os.path.join(self.root, "pressure"))
        self.env = {"HAMS_CPU_SAMPLES": os.path.join(self.root, "samples")}
        self.stat(800, 1000)
        self.put("meminfo", "MemAvailable: %d kB\n" % (64 * 1024 ** 2))
        self.put("pressure/memory", "some avg10=50.00 avg60=1.00 avg300=1 total=1\n")
        self.put("pressure/cpu", "some avg10=90.00 avg60=80.00 avg300=1 total=1\n")

    def put(self, name, text):
        with open(os.path.join(self.root, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def stat(self, idle, total):
        self.put("stat", "cpu  %d 0 0 %d 0 0 0 0 0 0\n" % (total - idle, idle))

    def hold(self, now, **kw):
        kw.setdefault("sleep", lambda _s: self.stat(1600, 2000))
        return host_pressure.hold(self.env, proc_root=self.root, now=lambda: now, **kw)

    def test_a_busy_minute_holds_and_cpu_pressure_alone_does_not(self):
        self.assertEqual(self.hold(100.0), "", "80% idle in the short sample; 80% CPU pressure is not a hold")
        self.stat(850, 2000)  # since the sample at 100: 50 idle of 1000, 5%
        why = self.hold(160.0)
        self.assertIn("5% idle", why)
        self.assertIn("CPU pressure 80%", why)
        self.stat(1050, 3000)  # since 100 it is 250 of 2000, but the sample nearest a minute old (160) gives 20%
        self.assertEqual(self.hold(220.0), "")

    def test_memory_pressure_or_little_memory_holds(self):
        self.put("pressure/memory", "some avg10=0.00 avg60=12.00 avg300=1 total=1\n")
        self.assertIn("waited for memory 12%", self.hold(1.0))
        self.put("pressure/memory", "some avg10=0.00 avg60=0.00 avg300=1 total=1\n")
        self.assertIn("needs 100", self.hold(2.0, min_mem_gb=100.0))
        self.put("meminfo", "MemAvailable: %d kB\n" % (8 * 1024 ** 2))
        self.assertIn("needs 16", self.hold(3.0))

        for text in ("MemTotal: 1 kB\n", "MemAvailable: lots kB\n"):
            self.put("meminfo", text)
            self.assertIsNone(host_pressure.mem_available_gb(self.root))

    def test_old_and_later_samples_are_dropped_and_the_limits_can_be_set(self):
        self.put("samples", "[[1, 0, 100], [999999, 0, 100]]")
        self.assertEqual(host_pressure.idle_percent(self.env, self.root, lambda _s: self.stat(801, 1100), lambda: 500.0), 1.0)
        self.assertEqual(host_pressure.limits({"HAMS_GATE_MIN_IDLE_PERCENT": "5", "HAMS_GATE_MEM_PSI_PERCENT": "x"}), (5.0, 10.0, 16.0))

    def test_free_jobs_and_the_memory_of_a_process_tree(self):
        """Tests [@ANCHOR: host_pressure:free_jobs] [@ANCHOR: host_pressure:tree_rss_gb]"""
        self.assertEqual(host_pressure.free_jobs(cpus=32, idle=75.0), 24)
        self.assertEqual(host_pressure.free_jobs(cpus=32, idle=0.0), 2)
        self.assertGreater(host_pressure.tree_rss_gb(os.getpid()), 0.0)
        self.assertEqual(host_pressure.tree_rss_gb(os.getpid(), os.path.join(self.root, "none")), 0.0)

    def test_what_cannot_be_measured_holds_only_extra_work(self):
        empty = os.path.join(self.root, "none")
        self.assertEqual(host_pressure.hold(self.env, proc_root=empty), "")
        self.assertIn("cannot be measured", host_pressure.hold(self.env, proc_root=empty, require=True))


if __name__ == "__main__":
    unittest.main()
