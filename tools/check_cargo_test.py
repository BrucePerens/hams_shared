#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
cargo-test gate
---------------
`cargo test` ran on a crate in the lint or the round gate only for the relay's structural subset; the rest ran in CI workflows or nowhere. hams_open's
bench_mcp had a red `cargo test` on main (fixed by #4019) and relay_broker's conventions test was red too, unnoticed. This step runs `cargo test` on
the crates in TEST_CRATES (repository-relative paths, in either repository). Under `--changed` only the crates rust_impact selects run, as for
clippy and fmt.

Not listed, on purpose (add a crate here once it needs no hardware and finishes in minutes):
  * daemons/hams_local_relay: the relay release gate (relay_release_gate.py) and the "relay structural tests" step.
  * hams_data_relay is listed and needs a Redis server on the machine (REDIS_URL, by default database 15 of the local one).
  * daemons/ham_digital_modes: its DSP simulations take over 25 minutes in a debug build.
  * Not run by any merge check (CI workflows only): the nightly layout-stability job of shack-console-node-tests.yml (real Chrome, about 15 minutes),
    the browser tests (they need Chrome), and build-relay.yml, test-jetson.yml and the pi500 smoke (containers, cross builds,
    ARM and hardware legs). The console's Node tests run in the lint ("console node tests", step 51d) and its integration tests here (shack_console,
    one `integration` binary, which includes the bundle_tests the workflow runs).
  * fuzz crates, hams_local_relay/tools/* (audio hardware probes), ham_digital_modes' riscv32 and codegen-check crates: no host tests.
"""

import os
import subprocess
import sys

import check_target
import lint_cache
import lint_exec
import rust_impact
from check_cargo_clippy import _in_work_checkouts, _resolve_repo_roots, find_cargo_crates

TEST_CRATES = (
    "daemons/hams_auth_gateway",
    "daemons/hams_data_relay",
    "daemons/hams_relay_bridge",
    "daemons/hams_simulated_band",
    "daemons/hams_local_relay/hamsnet",
    "daemons/hams_modem_vara_recordings",
    "daemons/lime_vusb",
    "daemons/loupedeck_ct",
    "daemons/shack_console",
    "daemons/shack_console/hams_core",
    "reference/ambe/imbe.rs",
    "daemons/bench_mcp",
    "daemons/codec2_3200_capi",
    "daemons/elad_usb",
    "daemons/ham_codec2",
    "daemons/ham_proxy",
    "daemons/ham_quac",
    "daemons/ham_quac_nginx",
    "daemons/ham_quac_web",
    "daemons/hams_flow_inspect",
    "daemons/hams_modem_vara",
    "daemons/hams_net_bcast",
    "daemons/hams_net_core",
    "daemons/hams_net_ffi",
    "daemons/hpsdr",
    "daemons/radioctl",
    "daemons/radioctl/models/tx_protocol",
    "daemons/radiod_client",
    "daemons/relay_broker",
    "daemons/rsp_open",
    "daemons/vnwa_open",
    "daemons/voice_corpus_recorder",
    "hams_shared/tools/hams_lint",
    "hams_shared/tools/rust_function_scan",
)


# Extra arguments for one crate. The transmit-protocol models (manual 17 section 6) are model checkers: a debug build would take
# hours, a release build about three minutes, and each state-space test uses up to 8 threads, so two at a time.
EXTRA_ARGS = {
    "daemons/radioctl/models/tx_protocol": ["--release", "--", "--test-threads", "2"],
}


# Extra environment for one crate, where the caller has not set it. hams_data_relay's tests clear their keys: keep them off database 0.
EXTRA_ENV = {
    "daemons/hams_data_relay": {"REDIS_URL": "redis://127.0.0.1/15"},
}


def test_environment(crate_dir, environ):
    """`environ` with the crate's EXTRA_ENV defaults added."""
    extra = next((v for rel, v in EXTRA_ENV.items() if os.path.normpath(crate_dir).endswith(os.path.normpath(rel))), {})
    return {**extra, **environ}


def test_command(crate_dir):
    """`cargo test` for `crate_dir`; `--workspace` where the manifest is a virtual workspace (radioctl, hams_modem_vara); plus the crate's
    EXTRA_ARGS."""
    with open(os.path.join(crate_dir, "Cargo.toml"), encoding="utf-8") as f:
        text = f.read()
    extra = next((a for rel, a in EXTRA_ARGS.items() if os.path.normpath(crate_dir).endswith(os.path.normpath(rel))), [])
    return ["cargo", "test"] + (["--workspace"] if "[package]" not in text else []) + extra


# [@ANCHOR: check_cargo_test:narrow]
def narrow(crate_dirs, universe, changed):
    """`crate_dirs` ((repo_root, crate_dir) pairs of TEST_CRATES) that the changed paths can affect; prints each skipped crate. `universe` is every
    crate of the repositories: a changed `.rs` file of a crate that is not tested here (the relay, ham_digital_modes) is inside that crate, not
    "outside every crate", which ran every tested crate's tests for each such change (3190 s for hams_open #4690)."""
    if changed is None:
        return crate_dirs
    listed = [crate for _root, crate in crate_dirs]
    everything = listed + [crate for crate in universe if crate not in listed]
    selected, skipped = rust_impact.select_crates(everything, changed, references=True)
    keep = set(selected)
    reasons = dict(skipped)
    for crate in listed:
        if crate not in keep:
            print(f"test: skipped {os.path.relpath(crate, os.path.dirname(os.path.dirname(crate)))}: {reasons[crate]}")
    kept = [(root, crate) for root, crate in crate_dirs if crate in keep]
    print(f"test: {len(kept)} of {len(crate_dirs)} crates checked ({len(crate_dirs) - len(kept)} skipped)")
    return kept


# [@ANCHOR: tools:check_cargo_test_run]
def run_tests(crate_dirs, roots, environ=None):
    """`cargo test` in each of the (repo root, crate directory) pairs; True when any failed.

    The tests build in a managed Cargo directory of their own, from copies of every checkout in `roots` at fixed paths
    (lint_cache.work_checkout), as siblings. A test binary bakes its checkout's path in (`env!("CARGO_MANIFEST_DIR")`), and cargo
    does not see a change of checkout: building in the real worktree, in a directory shared by every worktree, ran the binaries
    another pull request's worktree had built, from its sources and reading its files (main_check 2026-12-28: cargo test failed in
    11 crates on paths of a removed worktree). A `CARGO_TARGET_DIR` of the caller's own is used as before, in the checkout."""
    environ = os.environ if environ is None else environ
    managed = environ.get("HAMS_LINT_CARGO_MANAGED")
    if managed and environ.get("CARGO_TARGET_DIR") and os.path.abspath(environ["CARGO_TARGET_DIR"]) == os.path.abspath(managed):
        del environ["CARGO_TARGET_DIR"]  # the shared lint directory: named_cargo_session would yield it untouched
    slot = lint_cache.lint_slot(environ)
    name = "cargo-test" + (f"-slot{slot}" if slot > 1 else "")  # per slot also in RAM: a test run holds its directory for minutes
    failed = False
    with lint_cache.named_cargo_session(name, environ, log=print) as target:
        environ["CARGO_TARGET_DIR"] = target
        work_roots = {}
        for root in roots:
            work = lint_cache.work_checkout(root, lint_exec.repo_name(root) or os.path.basename(root), target, environ, log=print)
            if work:
                work_roots[root] = work
        moved, display = _in_work_checkouts(crate_dirs, work_roots)
        for repo_root, crate_dir in moved:
            res = subprocess.run(test_command(crate_dir), capture_output=True, text=True, cwd=crate_dir, env=test_environment(crate_dir, environ))
            if res.returncode != 0:
                failed = True
                print(f"❌ cargo test failed in {os.path.relpath(display(crate_dir), os.path.dirname(display(repo_root)))}:")
                print(display("\n".join((res.stdout + res.stderr).splitlines()[-60:])))
    return failed


def main():
    positional, changed = rust_impact.split_argv(sys.argv[1:])
    if not positional:
        print("Usage: check_cargo_test.py <repo_root> [--changed-files PATH...]")
        sys.exit(1)
    target = check_target.require_directory(positional[0], "check_cargo_test")
    crate_dirs = [
        (repo_root, os.path.join(repo_root, rel))
        for repo_root in _resolve_repo_roots(target)
        for rel in TEST_CRATES
        if os.path.isfile(os.path.join(repo_root, rel, "Cargo.toml"))
    ]
    check_target.require_scanned(len(crate_dirs), target, "check_cargo_test", "TEST_CRATES crates")
    # Every checkout, not only the selected crates' ones: a test may read a file of the sibling repository.
    roots = list(dict.fromkeys(root for root, _crate in crate_dirs))
    universe = [crate for root in _resolve_repo_roots(target) for crate in find_cargo_crates(root)]
    crate_dirs = narrow(crate_dirs, universe, changed)
    sys.exit(1 if crate_dirs and run_tests(crate_dirs, roots) else 0)


if __name__ == "__main__":
    main()
