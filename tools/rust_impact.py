#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Which Rust crates a `--changed` lint run must check: the crates with a changed file and the crates that depend on one by path.

`check_cargo_clippy.py` and `check_cargo_fmt.py` used to check every crate of both repositories whenever any `.rs`, `.toml` or `.lock` file
changed (17 crates one after another: 139 s on average, 1,329 s at worst, the longest step of 25 of 142 measured runs, 2026-11-08). Under
`--changed` the runner now hands them the changed paths (`--changed-files PATH...`) and they skip a crate whose directory, and the directories of
every crate it depends on by `path = "..."`, hold no changed file. The same premise as the step selection of `--changed`: the base commit passes, so
a crate whose inputs did not change still passes.

Conservative: anything it cannot decide checks every crate (a manifest that does not parse, a changed Rust file or toolchain pin outside every crate, a
changed path list too long to pass, no list at all). Every skipped crate is printed by the step, so a skip is never silent.
"""

import glob
import os
import re

try:
    import tomllib
except ImportError:  # Python before 3.11: every crate is checked
    tomllib = None

CHANGED_FLAG = "--changed-files"
MAX_PATHS = 5000  # run_linters passes no list when more files than this changed: the whole tree changed, check everything
DEPENDENCY_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")


def _under(path, directory):
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


# [@ANCHOR: rust_impact:split_argv]
def split_argv(argv):
    """(positional arguments, changed paths or None) from a checker's command line: everything after `--changed-files` is a changed path (made absolute and
    resolved), everything before it is positional. None means no list was given: check every crate. Pure. Full entry: tools/README.md."""
    args = list(argv)
    if CHANGED_FLAG not in args:
        return args, None
    at = args.index(CHANGED_FLAG)
    return args[:at], [os.path.realpath(path) for path in args[at + 1:]]


# [@ANCHOR: rust_impact:path_dependencies]
def path_dependencies(crate_dir):
    """The directories `crate_dir`'s Cargo.toml names with `path = ...` (dependencies, dev-dependencies, build-dependencies, their `[target.*]` forms,
    `[workspace.dependencies]` and `[patch.*]`), and the members its `[workspace]` lists, as resolved absolute paths. None when the manifest cannot be read or parsed (the caller then checks the
    crate). Reads one file. Full entry: tools/README.md."""
    if tomllib is None:
        return None
    try:
        with open(os.path.join(crate_dir, "Cargo.toml"), "rb") as handle:
            manifest = tomllib.load(handle)
    except (OSError, ValueError):
        return None
    tables = [manifest.get(name, {}) for name in DEPENDENCY_TABLES]
    tables += [manifest.get("workspace", {}).get("dependencies", {})]
    for target in manifest.get("target", {}).values():
        tables += [target.get(name, {}) for name in DEPENDENCY_TABLES]
    for patched in manifest.get("patch", {}).values():
        tables.append(patched)
    found = []
    # A virtual workspace (radioctl, hams_modem_vara) has no dependencies of its own: its members' decide.
    for pattern in manifest.get("workspace", {}).get("members", []):
        for member in glob.glob(os.path.join(crate_dir, pattern)):
            if os.path.isfile(os.path.join(member, "Cargo.toml")):
                found.append(os.path.realpath(member))
    for table in tables:
        if not isinstance(table, dict):
            continue
        for spec in table.values():
            if isinstance(spec, dict) and isinstance(spec.get("path"), str):
                found.append(os.path.realpath(os.path.join(crate_dir, spec["path"])))
    return found


def _is_global_trigger(path):
    name = os.path.basename(path)
    return name.startswith("rust-toolchain") or ".cargo" in path.split(os.sep)


_OUTSIDE_LITERAL = re.compile(r'"/?(\.\.(?:/[^"\n]*)?)"')
_INCLUDE = re.compile(r"include(?:_str|_bytes)?!|#\[path\b")


# [@ANCHOR: rust_impact:outside_references]
def outside_references(crate_dir):
    """Paths outside `crate_dir` that its Rust sources name with a relative string: `include_str!`/`#[path]` (resolved from the source file) and any
    other `"../..."` literal (resolved from the nearest manifest directory, as with CARGO_MANIFEST_DIR). A bare `".."`/`"../.."` counts only beside
    CARGO_MANIFEST_DIR. A separate workspace nested in the crate (a fuzz crate) is not read. Textual and generous. Full entry: tools/README.md."""
    # Imported here: run_linters imports this module on lint machines and in fixtures that carry only the files it needs at start.
    from tree_files import tree_walk

    top = os.path.realpath(crate_dir)
    found = set()
    for root, _dirs, names in tree_walk(top, ".rs", ("target", "node_modules"), skip_hidden=True, untracked=True):
        manifest_dir = root
        while manifest_dir != top and not os.path.isfile(os.path.join(manifest_dir, "Cargo.toml")):
            manifest_dir = os.path.dirname(manifest_dir)
        if manifest_dir != top:
            try:
                with open(os.path.join(manifest_dir, "Cargo.toml"), encoding="utf-8") as handle:
                    if "[workspace]" in handle.read():
                        continue
            except OSError:
                pass  # unreadable manifest: read the sources anyway
        for name in names:
            if not name.endswith(".rs"):
                continue
            with open(os.path.join(root, name), encoding="utf-8", errors="replace") as handle:
                lines = handle.read().split("\n")
            for number, line in enumerate(lines):
                for literal in _OUTSIDE_LITERAL.findall(line):
                    near = " ".join(lines[max(0, number - 3):number + 1])
                    if not literal.strip("./") and "CARGO_MANIFEST_DIR" not in near:
                        continue
                    base = root if _INCLUDE.search(" ".join(lines[max(0, number - 1):number + 1])) else manifest_dir
                    path = os.path.realpath(os.path.join(base, literal))
                    if not _under(path, top):
                        found.add(path)
    return found


# [@ANCHOR: rust_impact:select_crates]
def select_crates(crate_dirs, changed, references=False):
    """(selected, skipped): `crate_dirs` is a list of crate directories, `changed` the resolved changed paths or None. Returns two lists of the same
    directories; `skipped` is a list of (crate_dir, reason). A crate is selected when a changed path lies under it or under any directory it depends
    on by path (followed through those directories' own manifests), when its manifest cannot be read, or when a changed `.rs` file, `rust-toolchain*`
    or `.cargo/` file lies outside every crate (a file `include!`d from elsewhere, a pin of the toolchain): then every crate is selected. `changed`
    None selects every crate. With `references` a crate is also selected when a changed path lies under something its sources (or a path
    dependency's) name outside the crate (outside_references). A path-dependency directory that is not itself a listed crate still counts. Reads manifests only. Full entry: tools/README.md."""
    crates = [os.path.realpath(path) for path in crate_dirs]
    if changed is None:
        return list(crate_dirs), []
    owned = [path for path in changed if any(_under(path, crate) for crate in crates)]
    outside = [path for path in changed if path not in owned]
    trigger = next((path for path in outside if path.endswith(".rs") or _is_global_trigger(path)), None)
    if trigger is not None:
        return list(crate_dirs), []
    deps_memo, refs_memo = {}, {}

    def dependencies(directory):
        """The path dependencies of `directory` (read once); None when its manifest cannot be read."""
        if directory not in deps_memo:
            deps_memo[directory] = path_dependencies(directory) if os.path.isfile(os.path.join(directory, "Cargo.toml")) else []
        return deps_memo[directory]

    def closure(start):
        """Every directory `start` depends on, itself included; None when a manifest cannot be read. Each start walks its own graph, so a
        dependency cycle (a dev-dependency can close one) never leaves a partial result for another crate to reuse."""
        reach, queue = {start}, [start]
        while queue:
            deps = dependencies(queue.pop())
            if deps is None:
                return None
            for dep in deps:
                if dep not in reach:
                    reach.add(dep)
                    queue.append(dep)
        if references:
            for directory in list(reach):
                if os.path.isdir(directory):
                    if directory not in refs_memo:
                        refs_memo[directory] = outside_references(directory)
                    reach |= refs_memo[directory]
        return reach

    selected, skipped = [], []
    for given, crate in zip(crate_dirs, crates):
        reach = closure(crate)
        if reach is None:
            selected.append(given)
            continue
        hit = next((path for path in changed if any(_under(path, directory) for directory in reach)), None)
        if hit is None:
            skipped.append((given, "no changed file in the crate or in a crate it depends on"))
        else:
            selected.append(given)
    return selected, skipped
