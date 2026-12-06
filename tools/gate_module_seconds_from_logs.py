#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Rebuilds `gate_module_seconds.json` and the class seconds in `gate_module_splits.json` from the shard logs of real gate runs
(`<deploy-dir>/round<N>/run_shard<K>.log`, or any file with Odoo's `Starting <Class>.<test> ...` lines).

A module's seconds are the gaps between consecutive `odoo.addons.<module>.tests...: Starting` lines, each gap charged to the
module of the earlier line (the shard's wall time matches the sum of these gaps within a minute). Logs are given oldest first
and each is one run: a module's time in a run is its gaps summed over every shard log of that run (give a run's shard logs in
one `--run` group). The last module of a log is skipped (it may still be running). The newest run that measured a module wins;
a module measured only in older runs is scaled by the median new/old ratio over the modules both measured, so the table
reflects the box's current speed (gate 9 ran 2.5 times slower per module than the round 231 to 233 gates).

    gate_module_seconds_from_logs.py --run 'round231/run_shard[1-4].log' --run 'round234/run_shard[1-4].log' --write

Without --write it prints the table. Classes named in `gate_module_splits.json` get their own measured seconds the same way.
"""

import argparse
import collections
import glob
import json
import os
import re
import statistics
from datetime import datetime

LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \d+ \w+ \S+ odoo\.addons\.([a-z0-9_]+)\.\S*: Starting (\w+)\.")


# [@ANCHOR: gate_module_seconds_from_logs:measure_log]
def measure_log(path):
    """`({module: seconds}, {(module, class): seconds})` of one shard log, without the log's last module."""
    modules, classes = collections.Counter(), collections.Counter()
    previous = None
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            found = LINE.match(line)
            if not found:
                continue
            when = datetime.strptime(found[1], "%Y-%m-%d %H:%M:%S").timestamp()
            if previous:
                modules[previous[1]] += when - previous[0]
                classes[(previous[1], previous[2])] += when - previous[0]
            previous = (when, found[2], found[3])
    if previous:
        modules.pop(previous[1], None)
        for key in [k for k in classes if k[0] == previous[1]]:
            del classes[key]
    return modules, classes


# [@ANCHOR: gate_module_seconds_from_logs:combine_runs]
def combine_runs(runs):
    """`runs` is a list (oldest first) of `(modules, classes)` sums, one per run. Returns the same pair: the newest run's
    value per module, older-only modules scaled by the median new/old ratio over the modules the newest run and that run's
    predecessors share (each older run is scaled by its own ratio to the newest)."""
    modules, classes = dict(runs[-1][0]), dict(runs[-1][1])
    for older_modules, older_classes in reversed(runs[:-1]):
        shared = [m for m in older_modules if m in modules and older_modules[m] >= 5 and modules[m] >= 5]
        scale = statistics.median(modules[m] / older_modules[m] for m in shared) if shared else 1.0
        for module, seconds in older_modules.items():
            modules.setdefault(module, seconds * scale)
        for key, seconds in older_classes.items():
            classes.setdefault(key, seconds * scale)
    return modules, classes


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--run", action="append", required=True, help="glob of one run's shard logs; repeat, oldest first")
    parser.add_argument("--write", action="store_true", help="rewrite gate_module_seconds.json and gate_module_splits.json next to this script")
    options = parser.parse_args()
    runs = []
    for pattern in options.run:
        modules, classes = collections.Counter(), collections.Counter()
        for path in sorted(glob.glob(os.path.expanduser(pattern))):
            more_modules, more_classes = measure_log(path)
            modules.update(more_modules)
            classes.update(more_classes)
        runs.append((modules, classes))
    modules, classes = combine_runs(runs)
    here = os.path.dirname(os.path.abspath(__file__))
    splits_path = os.path.join(here, "gate_module_splits.json")
    with open(splits_path, encoding="utf-8") as handle:
        splits = json.load(handle)
    for module, parts in splits.items():
        for cls in parts:
            if (module, cls) in classes:
                parts[cls] = round(classes[(module, cls)], 1)
    table = {m: round(s, 1) for m, s in sorted(modules.items()) if s >= 0.5}
    if options.write:
        with open(os.path.join(here, "gate_module_seconds.json"), "w", encoding="utf-8") as handle:
            handle.write("{\n" + ",\n".join('"%s": %s' % item for item in table.items()) + "\n}\n")
        with open(splits_path, "w", encoding="utf-8") as handle:
            handle.write("{\n" + ",\n".join('"%s": %s' % (m, json.dumps(p)) for m, p in splits.items()) + "\n}\n")
    else:
        print(json.dumps({"seconds": table, "splits": splits}, indent=1))


if __name__ == "__main__":
    main()
