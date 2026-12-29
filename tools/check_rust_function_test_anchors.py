#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Rust Function-Level Test-Anchor Ratchet (ADR 0090 decision 2's Rust sub-track)

`check_function_test_anchors.py`'s own doc comment names this directly: "Rust (.rs) functions are
not scanned by any anchor mechanism yet -- a real, named, NOT YET DONE follow-on." This script is
that follow-on -- the same ratchet as the Python and JS scripts, extended to Rust via a real `syn`
AST parse (`rust_function_scan`, a small standalone Rust binary under this same directory) rather
than a regex/text-scan approximation, matching the JS sub-track's own "a real function-boundary
computation needs a real parser, not a guess" reasoning.

Scope, matching `check_function_test_anchors.py`'s Python scope and `check_js_function_test_
anchors.py`'s JS scope as closely as Rust's own real conventions allow -- see
`rust_function_scan/src/main.rs`'s own module doc comment for the exact walked-unit rules (free
functions, impl methods qualified as `Type::method`, trait default-method bodies qualified as
`Trait::method`; `#[test]`-attributed functions and anything inside a `#[cfg(test)]` module
excluded; nested/closure functions not independently walked).

File-level scope, mirroring the other two scanners' own vendored/tooling exclusions: git-tracked
`.rs` files only, excluding `vendor/` (this codebase's own real vendored-C-and-Rust convention --
confirmed real directories exist at this exact path shape, `daemons/*/vendor/`), `reference/`
(a second, real vendored-code convention this codebase also uses -- `reference/ambe/imbe.rs/` is
a full third-party MIT-licensed crate, kchmck/imbe.rs, vendored read-only for cross-checking this
codebase's own from-scratch AMBE port against, not code we own or maintain; confirmed directly
that `reference/`'s entire tree contains nothing else, no in-house code mixed in, before excluding
the whole directory), `target/` (build artifacts, though git wouldn't track these anyway),
`examples/` and `benches/` (cargo's own reserved demo/benchmark directories -- the same "not core
product code" reasoning `check_function_test_anchors.py` gives for excluding `tools`/`scripts`),
and `tests/` (a crate's own top-level integration-test directory -- these ARE the tests, the Rust
analogue of Python's `test_*.py` and JS's `*.test.js` exclusions, applied by directory name since
Rust's own convention places integration tests in a dedicated directory rather than a filename
pattern).

Real gap found and fixed 2026-09-13 (`hams_local_relay`'s own first full run against this scanner
surfaced it): `fuzz/` (cargo-fuzz's own reserved top-level sub-crate directory, e.g.
`fuzz/fuzz_targets/*.rs`) was missing from the same "not core product code" exclusion list
`examples/`/`benches/` already get, and `build.rs` (cargo's own reserved build-script filename,
compile-time codegen that never ships in the runtime binary) had no exclusion at all -- both were
being flagged as needing a runtime anchor+test, which doesn't apply to either shape of code. Fixed
by adding `fuzz` to `EXCLUDE_DIRS` and a `build.rs`-basename check alongside it.
"""

import argparse
import json
import os
import re
import subprocess
import sys

import check_target  # noqa: E402
from tree_files import git_listed  # noqa: E402
import verify_anchors as va  # noqa: E402
from check_function_test_anchors import _is_base_anchor_declaration  # noqa: E402

EXCLUDE_DIRS = {
    ".git",
    "target",
    "vendor",
    "reference",
    "examples",
    "benches",
    "tests",
    "fuzz",
    "node_modules",
    "hams_community",
    "hams_com",
    # The developer tools (hams_lint, rust_function_scan). This check has only ever run on hams_com and hams_open, so they were never
    # in its scope while hams_shared was a submodule; as a directory of hams_open they stay out, as tools/ is out of the Python and
    # JavaScript scans. A tools/ directory elsewhere (daemons/*/tools) is scanned as before.
    "hams_shared",
}

DEFAULT_BASELINE_FILENAME = "rust_function_test_anchor_baseline.json"

_SCAN_CRATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rust_function_scan")
_SCAN_BINARY = os.path.join(_SCAN_CRATE_DIR, "target", "release", "rust_function_scan")


def _git_tracked_rust_files(repo_root):
    """Only git-tracked .rs files -- same real-world-safety reason
    `_git_tracked_python_files`/`_git_tracked_js_files` use `git ls-files`
    over a raw `os.walk`."""
    try:
        names = git_listed(repo_root, "ls-files", "*.rs")
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    files = []
    for rel in names:
        parts = rel.split("/")
        if any(p in EXCLUDE_DIRS for p in parts):
            continue
        # `build.rs` (cargo's own reserved build-script filename, always run at compile time,
        # never part of the shipped runtime binary) -- same "not core product code" exclusion
        # as EXCLUDE_DIRS above, just filename- rather than directory-based since a build
        # script is a single file at its own crate's root, not a whole subdirectory.
        if os.path.basename(rel) == "build.rs":
            continue
        files.append(os.path.join(repo_root, rel))
    return files


# `#[cfg(test)]` (optionally with `#[path = "..."]`) on an out-of-line `mod name;` declaration.
_CFG_TEST_FILE_MODULE = re.compile(
    r'#\[cfg\(test\)\]\s*(?:#\[path\s*=\s*"([^"]+)"\]\s*)?(?:pub(?:\([^)]*\))?\s+)?mod\s+(\w+)\s*;'
)


def _cfg_test_module_files(path, content):
    """The files that `path`'s `#[cfg(test)] mod name;` declarations pull in (via `#[path]`, or
    `name.rs` / `name/mod.rs` next to a crate-root, `mod.rs` or `lib.rs`/`main.rs`, or in a `stem/`
    directory next to any other file). A file reached only that way is compiled for tests alone:
    its functions are test helpers, exactly like the functions inside an in-file `#[cfg(test)]
    mod tests { ... }`, which the scanner already skips."""
    here = os.path.dirname(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    base = here if stem in ("lib", "main", "mod") else os.path.join(here, stem)
    found = []
    for explicit, name in _CFG_TEST_FILE_MODULE.findall(content):
        if explicit:
            found.append(os.path.normpath(os.path.join(here, explicit)))
        else:
            found.append(os.path.normpath(os.path.join(base, name + ".rs")))
            found.append(os.path.normpath(os.path.join(base, name, "mod.rs")))
    return found


def _ensure_scan_binary_built():
    """Builds `rust_function_scan` in release mode if its own binary
    doesn't already exist -- subsequent calls are near-free (cargo's own
    incremental build cache), the same per-invocation cargo overhead
    `check_cargo_clippy.py`/`check_cargo_deny.py` already accept as the
    cost of using the real toolchain rather than a mock. Returns True on
    success (binary present after this call), False otherwise."""
    if os.path.exists(_SCAN_BINARY):
        return True
    # `--target-dir` pins the output to _SCAN_BINARY's location. Without it an inherited
    # CARGO_TARGET_DIR (hams_com's .claude/settings.json sets one for Claude sessions, to share
    # a build cache) would put the binary elsewhere, the existence check below would fail, and
    # _run_rust_scan would return {} -- the anchor check passing vacuously.
    proc = subprocess.run(
        ["cargo", "build", "--release", "--quiet", "--target-dir", os.path.join(_SCAN_CRATE_DIR, "target")],
        cwd=_SCAN_CRATE_DIR,
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and os.path.exists(_SCAN_BINARY)


def _run_rust_scan(filepaths):
    """Batches every file into one real `rust_function_scan` invocation
    (not one process per file), the same batching `_run_js_scan` already
    does for Node/acorn. Returns {filepath: [(name, start, end,
    is_trivial)]}, silently omitting any file the real `syn` parser
    itself failed to parse (matching `_run_js_scan`'s own SyntaxError-skip
    behavior)."""
    if not filepaths:
        return {}
    # A scanner that did not build or run is not a clean scan (and must never write an empty baseline): fail with the reason.
    if not _ensure_scan_binary_built():
        raise SystemExit("[!] Rust function scan: rust_function_scan could not be built (cargo build --release in tools/rust_function_scan)")
    try:
        proc = subprocess.run(
            [_SCAN_BINARY],
            input=json.dumps(filepaths),
            capture_output=True,
            text=True,
        )
    except OSError as error:
        raise SystemExit(f"[!] Rust function scan could not start {_SCAN_BINARY}: {error}")
    if proc.returncode != 0 or not proc.stdout:
        raise SystemExit(f"[!] Rust function scan failed (exit {proc.returncode}): {proc.stderr.strip()[:500]}")
    try:
        results = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise SystemExit(f"[!] Rust function scan printed output that is not JSON: {error}")
    return {
        entry["file"]: [
            (f["name"], f["start"], f["end"], f["is_trivial"]) for f in entry["functions"]
        ]
        for entry in results
    }


def scan_tree(repo_root):
    """Returns {identity: True} for every in-scope Rust function/method
    currently lacking a base anchor, across the whole real repo.
    `identity` is `{relpath}::{qualname}`, the same key shape the other
    two scanners use, so all three baselines can coexist without
    collision even where a Python/JS/Rust file happen to share a
    relative path stem.

    Skips any function `rust_function_scan` marks `is_trivial` -- Bruce's
    own direct answer to Stage 1's real anchor-scope question (`ANCHOR_
    COVERAGE_AND_REMEDIATION_PLAN.md`, 2026-09-07): "Exclude small
    helpers by a size/shape rule." A trivial function is never a real gap
    to report, not merely a low-priority one -- it's out of scope for the
    anchor requirement entirely."""
    candidate_files = []
    file_contents = {}
    for filepath in _git_tracked_rust_files(repo_root):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        file_contents[filepath] = content
        candidate_files.append(filepath)

    test_only_files = {
        os.path.normpath(test_file)
        for filepath, content in file_contents.items()
        for test_file in _cfg_test_module_files(filepath, content)
    }
    candidate_files = [f for f in candidate_files if os.path.normpath(f) not in test_only_files]

    scanned = _run_rust_scan(candidate_files)

    gaps = {}
    for filepath in candidate_files:
        functions = scanned.get(filepath)
        if functions is None:
            continue  # syn itself failed to parse this file
        content = file_contents[filepath]
        lines = content.splitlines()
        rel_path = os.path.relpath(filepath, repo_root)
        for qualname, start, end, is_trivial in functions:
            if is_trivial:
                continue
            span_lines = lines[start - 1 : min(end, len(lines))]
            # A bare `ANCHOR_PATTERN.search` over the joined span would count a mere citation --
            # `// Verified by [@ANCHOR: name]`, `// Tests [@ANCHOR: name]` -- as if it were a real
            # base anchor declaration, silently exempting the function from the gap check below.
            has_anchor = any(
                _is_base_anchor_declaration(line, m, span_lines[i - 1] if i > 0 else "")
                for i, line in enumerate(span_lines)
                for m in va.ANCHOR_PATTERN.finditer(line)
            )
            identity = f"{rel_path}::{qualname}"
            if not has_anchor:
                gaps[identity] = True
    return gaps


def load_baseline(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_baseline(path, gaps):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(gaps.keys()), f, indent=2)
        f.write("\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", nargs="?", default=".")
    parser.add_argument(
        "--baseline",
        default=None,
        help="Path to the baseline JSON file (default: alongside this script)",
    )
    parser.add_argument(
        "--generate-baseline",
        action="store_true",
        help=(
            "Regenerate the baseline from the current tree's real state instead of checking it. "
            "ALWAYS pass --baseline with the repo-suffixed filename (e.g. "
            "rust_function_test_anchor_baseline_hams_open.json) -- run_linters.py's own step "
            "always does. Omitting it silently targets the unqualified default file, which is "
            "not what any real per-repo baseline is named; this has bitten manual invocations "
            "more than once."
        ),
    )
    args = parser.parse_args()

    repo_root = check_target.require_directory(args.directory, "check_rust_function_test_anchors")
    check_target.require_scanned(
        len(_git_tracked_rust_files(repo_root)), repo_root, "check_rust_function_test_anchors", "git-tracked Rust files"
    )
    baseline_path = args.baseline or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), DEFAULT_BASELINE_FILENAME
    )

    current_gaps = scan_tree(repo_root)

    if args.generate_baseline:
        save_baseline(baseline_path, current_gaps)
        print(
            f"[*] Baseline written: {len(current_gaps)} pre-existing unanchored Rust functions "
            f"recorded at {baseline_path}"
        )
        return 0

    baseline = load_baseline(baseline_path)
    new_gaps = sorted(k for k in current_gaps if k not in baseline)

    if new_gaps:
        print("[!] CI/CD FAILURE: New Unanchored Rust Functions Detected (ADR 0090):")
        for identity in new_gaps:
            print(f"    - {identity}")
        print(
            "      [!] DIAGNOSTIC FOR AI: This function is new (or was modified to lose its "
            "anchor) since the baseline was taken -- it is not grandfathered in. Add a real "
            "`// [@ANCHOR: name]` (or `[@ANCHOR-BEGIN:]`/`[@ANCHOR-END:]`) and a real test citing "
            "it with `// Tests [@ANCHOR: name]`, matching verify_anchors.py's own rules."
        )
        return 1

    print(
        f"[+] SUCCESS: No new unanchored Rust functions ({len(current_gaps)} pre-existing, "
        f"grandfathered, tracked in the baseline for the real sweep)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
