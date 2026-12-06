# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for gate_module_seconds_from_logs.py."""

import os
import tempfile
import unittest

import gate_module_seconds_from_logs as gm


def line(second, module, cls):
    return "2026-12-04 02:30:%02d,500 1 INFO db odoo.addons.%s.tests.test_x: Starting %s.test_a ... \n" % (second, module, cls)


class MeasureTests(unittest.TestCase):
    # Tests [@ANCHOR: gate_module_seconds_from_logs:measure_log]
    def test_gaps_go_to_the_earlier_module_and_the_last_module_is_dropped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "run_shard1.log")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("noise\n" + line(0, "a", "TestOne") + line(10, "a", "TestTwo") + line(15, "b", "TestThree") + line(40, "c", "TestFour"))
            modules, classes = gm.measure_log(path)
        self.assertEqual(dict(modules), {"a": 15.0, "b": 25.0})
        self.assertEqual(classes[("a", "TestOne")], 10.0)
        self.assertNotIn(("c", "TestFour"), classes)

    # Tests [@ANCHOR: gate_module_seconds_from_logs:combine_runs]
    def test_newest_run_wins_and_older_only_modules_are_scaled_by_the_median_ratio(self):
        old = ({"a": 100.0, "b": 50.0, "only_old": 10.0}, {})
        new = ({"a": 200.0, "b": 100.0}, {})
        modules, _ = gm.combine_runs([old, new])
        self.assertEqual(modules["a"], 200.0)
        self.assertEqual(modules["only_old"], 20.0)


if __name__ == "__main__":
    unittest.main()
