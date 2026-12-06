#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Unit test for run_linters.py's step-27 test-suite discovery glob.

run_linters.py's main() is one large, non-decomposed, side-effecting
function -- it hardcodes dir_path from its own real location, runs
~27 real linter/subprocess steps against the real repo tree, and has
no way to be pointed at a fixture. Exercising the whole orchestrator
per test run is neither isolated nor fast, so this test extracts and
execs just the two-statement discovery snippet (the exact source lines,
not a re-implementation of them) against a controlled fixture dir_path,
to lock in the specific regression this step exists to prevent: a
future edit narrowing the glob back to `test_check_*.py` (which is
exactly how the "nothing runs these tests" bug happened the first
time), or removing a runner script from the exclusion set so pytest
tries to collect test.py/test_mcp_server.py and executes their
module-level Odoo-launching code instead of running unit tests.
"""

import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import run_linters  # noqa: E402

_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_linters.py")


def _extract_discovery_snippet():
    with open(_SCRIPT, encoding="utf-8") as f:
        source = f.read()
    match = re.search(
        r"([ \t]*_RUNNER_SCRIPTS_NOT_SUITES = \{.*?\n[ \t]*\)\n)",
        source,
        re.DOTALL,
    )
    if not match:
        raise AssertionError(
            "Could not locate the test-suite discovery snippet in run_linters.py -- "
            "its source shape changed; update this test's extraction regex."
        )
    return textwrap.dedent(match.group(1))


def _write(path, content=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


class DiscoverySnippetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.snippet = _extract_discovery_snippet()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_snippet(self):
        namespace = {"glob": glob, "os": os, "dir_path": self.tmp}
        exec(self.snippet, namespace)  # burn-ignore-exec-own-source: real source, not user input
        return namespace["tool_test_files"]

    def test_a_real_test_suite_file_is_collected(self):
        _write(os.path.join(self.tmp, "tools", "test_check_dependency_cycles.py"))
        self.assertEqual(
            self._run_snippet(),
            [os.path.join(self.tmp, "tools", "test_check_dependency_cycles.py")],
        )

    def test_a_suite_not_named_after_a_check_script_is_still_collected(self):
        # The exact regression this step's own commit message documents:
        # a `test_check_*` glob would silently skip a suite like this one.
        _write(os.path.join(self.tmp, "tools", "test_run_linters.py"))
        self.assertEqual(
            self._run_snippet(),
            [os.path.join(self.tmp, "tools", "test_run_linters.py")],
        )

    def test_test_py_the_odoo_runner_script_is_excluded(self):
        _write(os.path.join(self.tmp, "tools", "test.py"))
        self.assertEqual(self._run_snippet(), [])

    def test_test_mcp_server_py_is_excluded(self):
        _write(os.path.join(self.tmp, "tools", "test_mcp_server.py"))
        self.assertEqual(self._run_snippet(), [])

    def test_a_mix_of_runner_scripts_and_real_suites_keeps_only_the_suites_sorted(self):
        _write(os.path.join(self.tmp, "tools", "test.py"))
        _write(os.path.join(self.tmp, "tools", "test_mcp_server.py"))
        _write(os.path.join(self.tmp, "tools", "test_zzz_last.py"))
        _write(os.path.join(self.tmp, "tools", "test_aaa_first.py"))
        result = self._run_snippet()
        self.assertEqual(
            result,
            [
                os.path.join(self.tmp, "tools", "test_aaa_first.py"),
                os.path.join(self.tmp, "tools", "test_zzz_last.py"),
            ],
        )

    def test_no_matching_files_yields_an_empty_list(self):
        os.makedirs(os.path.join(self.tmp, "tools"))
        self.assertEqual(self._run_snippet(), [])


class ResolveRepoRootTests(unittest.TestCase):
    # Regression test for the repo-root redirect shared with 9 other checker scripts
    # (see docs/proposals/LINTER_POLICY_REVISIT.md): run_linters.py's own `dir_path`
    # resolves to .../hams_shared, not a real repo root, whenever it's invoked from hams_shared
    # directly -- a third, intentionally valid invocation mode per AGENTS.md. Without the redirect,
    # check_burn_list.py scans only 3 files via that exact invocation, versus
    # 557 once `targets`/module-discovery/the sibling-repo resolution all switched from `dir_path`
    # to `_resolve_repo_root(dir_path)`.
    def test_a_hams_shared_path_redirects_to_its_parent_repo(self):
        fake_repo = os.path.join(os.sep, "some", "workspace", "some_repo")
        self.assertEqual(
            run_linters._resolve_repo_root(os.path.join(fake_repo, "hams_shared")),
            fake_repo,
        )

    def test_a_real_repo_root_passes_through_unchanged(self):
        fake_repo = os.path.join(os.sep, "some", "workspace", "some_repo")
        self.assertEqual(run_linters._resolve_repo_root(fake_repo), fake_repo)


# Tests [@ANCHOR: run_linters:shared_worktree_root]
class SharedWorktreeRootTests(unittest.TestCase):
    """A hams_shared worktree must be a scan root of its own: flake8, the absolute-path and the shebang checker
    scanned the hams_open main checkout instead, so a branch's findings were never seen and the main checkout's
    (stale) findings failed the run on files the branch did not touch (2026-10-30)."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = os.path.join(self.tmp, "hams_open")
        os.makedirs(os.path.join(self.repo, "hams_shared", "tools"))

    def _worktree(self, name="wt"):
        path = os.path.join(self.tmp, name)
        _write(os.path.join(path, "tools", "run_linters.py"))
        _write(os.path.join(path, "eslint.config.js"))
        return path

    def test_a_hams_shared_worktree_outside_the_repository_is_a_scan_root(self):
        worktree = self._worktree()
        self.assertEqual(run_linters.shared_worktree_root(worktree, self.repo), worktree)

    def test_the_main_checkout_inside_the_repository_adds_nothing(self):
        main = os.path.join(self.repo, "hams_shared")
        _write(os.path.join(main, "eslint.config.js"))
        self.assertIsNone(run_linters.shared_worktree_root(main, self.repo))

    def test_the_repository_itself_adds_nothing(self):
        self.assertIsNone(run_linters.shared_worktree_root(self.repo, self.repo))

    def test_a_worktree_of_another_repository_adds_nothing(self):
        # hams_com / hams_open link `tools` to hams_shared; their worktrees are not hams_shared worktrees.
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        os.symlink(os.path.join(self.repo, "hams_shared", "tools"), os.path.join(other, "tools"))
        _write(os.path.join(other, "eslint.config.js"))
        self.assertIsNone(run_linters.shared_worktree_root(other, self.repo))

    def test_the_findings_steps_are_wired_to_the_worktree_root(self):
        source = _read_source()
        for step in sorted(run_linters.SHARED_WORKTREE_STEPS):
            self.assertIn(f'scope_for("{step}")', source, f"{step} does not take its scan roots from scope_for")
        self.assertIn("shared_worktree_root(dir_path, repo_root)", source)

    def test_the_console_node_tests_are_a_lint_step(self):
        source = _read_source()
        self.assertIn('"console node tests", ["node", console_node_runner]', source)
        self.assertIn('"daemons", "shack_console", "console", "tests", "run_node.mjs"', source)


def _make_manifest_dir(base, name):
    mod_dir = os.path.join(base, name)
    os.makedirs(mod_dir, exist_ok=True)
    _write(os.path.join(mod_dir, "__manifest__.py"), "{}")
    return mod_dir


class ResolveModulePathTests(unittest.TestCase):
    # `targets` (the list handed to
    # flake8/check_burn_list/verify_anchors/etc when modules are explicitly named) used to be
    # recomputed from scratch as `os.path.join(repo_root, mod)` for every named module,
    # completely ignoring the `community_dir` (sibling-repo) fallback the neighboring
    # pre-flight-check loop already performs one path resolution earlier. A module that exists
    # only in the sibling repo got a `targets` entry pointing at a path that doesn't exist under
    # `repo_root` at all -- `os.walk()` on a nonexistent directory silently yields zero files, so
    # every targets-scoped checker reported a clean pass for that module without ever having
    # scanned it. `_resolve_module_path` is the single resolution `main()` now shares between the
    # pre-flight loop and the `targets` computation, closing that divergence.
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo_root = os.path.join(self.tmp, "hams_com")
        self.community_dir = os.path.join(self.tmp, "hams_open")
        os.makedirs(self.repo_root)
        os.makedirs(self.community_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_module_in_repo_root_resolves_there(self):
        mod_dir = _make_manifest_dir(self.repo_root, "local_mod")
        self.assertEqual(
            run_linters._resolve_module_path("local_mod", self.repo_root, self.community_dir),
            mod_dir,
        )

    def test_a_module_only_in_the_sibling_repo_falls_back_there(self):
        # The exact case the real bug got wrong: `zero_sudo` (or any module) that exists only
        # under `community_dir`, not `repo_root`.
        mod_dir = _make_manifest_dir(self.community_dir, "zero_sudo")
        self.assertEqual(
            run_linters._resolve_module_path("zero_sudo", self.repo_root, self.community_dir),
            mod_dir,
        )

    def test_a_module_in_neither_repo_resolves_to_none(self):
        self.assertIsNone(
            run_linters._resolve_module_path("nonexistent_mod", self.repo_root, self.community_dir)
        )

    def test_no_community_dir_and_module_missing_resolves_to_none(self):
        self.assertIsNone(
            run_linters._resolve_module_path("nonexistent_mod", self.repo_root, None)
        )


class RunPerTargetCheckerTests(unittest.TestCase):
    # run_linters.py invoked several hams_shared/tools/check_*.py
    # scripts as ONE subprocess call with every scoped target appended to the same argv list
    # (`[script] + targets`). check_manifest_dependencies.py, check_test_tags.py,
    # check_absolute_paths.py, check_rabbitmq_pool.py, check_shebang.py, and
    # check_init_imports.py all read only `sys.argv[1]`, silently ignoring every target after the
    # first; check_burn_list.py's `nargs="?"` positional argument makes argparse reject 2+
    # positional values outright. Confirmed empirically against the real, unmodified
    # check_shebang.py (git-stashed back to this file's pre-fix state first): a batched call
    # `[sys.executable, "check_shebang.py", modA, modB]` where modB (the SECOND target) contains
    # a real, unambiguous violation (a `#!` on line 2, not line 1) returned exit code 0 -- the
    # violation was silently never seen. `_run_per_target_checker` is the fix: run the checker
    # once per target and aggregate. This test exercises it against the real check_shebang.py
    # script (not a fake/mock), with the violation deliberately placed in the SECOND target, so
    # it fails if the "only the first target is ever actually checked" bug is reintroduced.
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_violation_in_the_second_of_two_targets_is_still_caught(self):
        mod_a = os.path.join(self.tmp, "modA")
        mod_b = os.path.join(self.tmp, "modB")
        os.makedirs(mod_a)
        os.makedirs(mod_b)
        _write(os.path.join(mod_a, "clean.py"), "print(1)\n")
        # A real, unambiguous check_shebang.py violation: a shebang line that isn't line 1.
        _write(os.path.join(mod_b, "bad.py"), "x = 1\n#!/usr/bin/env python3\n")

        tools_dir = os.path.dirname(os.path.abspath(run_linters.__file__))
        dir_path = os.path.dirname(tools_dir)
        any_failed = run_linters._run_per_target_checker(
            sys.executable, dir_path, "check_shebang.py", [mod_a, mod_b]
        )
        self.assertTrue(
            any_failed,
            "check_shebang.py's real violation in the SECOND target was not detected -- "
            "the per-target loop silently only checked the first target again.",
        )

    def test_a_clean_second_target_does_not_report_a_false_failure(self):
        mod_a = os.path.join(self.tmp, "modA")
        mod_b = os.path.join(self.tmp, "modB")
        os.makedirs(mod_a)
        os.makedirs(mod_b)
        _write(os.path.join(mod_a, "clean.py"), "print(1)\n")
        _write(os.path.join(mod_b, "also_clean.py"), "print(2)\n")

        tools_dir = os.path.dirname(os.path.abspath(run_linters.__file__))
        dir_path = os.path.dirname(tools_dir)
        any_failed = run_linters._run_per_target_checker(
            sys.executable, dir_path, "check_shebang.py", [mod_a, mod_b]
        )
        self.assertFalse(any_failed)

    def test_a_single_element_targets_list_makes_exactly_one_call_with_unchanged_argv(self):
        # The docstring on `_run_per_target_checker` asserts, but this file's own tests never
        # actually pinned down, that the common unscoped case (`targets == [repo_root]`, the
        # shape every call site uses before any multi-module scoping is requested) "produces
        # exactly one subprocess call with exactly the same argv as before" the refactor that
        # introduced this helper. This is the single most-exercised invocation shape of all --
        # a regression here (e.g. an accidental double-invocation, or an argv reordering) would
        # hit every unscoped lint run silently. Mocks subprocess.run directly rather than
        # exercising a real checker script, since the point here is call *shape*, not a real
        # checker's own pass/fail behavior (already covered by the two tests above).
        fake_result = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(
            run_linters.subprocess, "run", return_value=fake_result
        ) as mock_run:
            any_failed = run_linters._run_per_target_checker(
                "/usr/bin/python3", "/repo", "check_shebang.py", ["/repo"]
            )
        self.assertFalse(any_failed)
        mock_run.assert_called_once_with(
            ["/usr/bin/python3", os.path.join("/repo", "tools", "check_shebang.py"), "/repo"],
            capture_output=True,
            text=True,
            # A checker step carries the declaration that an empty scan is normal here (check_target.py).
            env=dict(os.environ, HAMS_CHECK_ALLOW_EMPTY="1"),
        )


def _read_source():
    with open(_SCRIPT, encoding="utf-8") as f:
        return f.read()


class Flake8ExcludeListTests(unittest.TestCase):
    # Passing a custom --exclude to flake8
    # REPLACES its own built-in default exclude list rather than adding to it (flake8 only
    # appends to the defaults when --extend-exclude is used instead) -- so the hand-written
    # --exclude value at run_linters.py's flake8 step never excluded ".claude", and flake8
    # would descend straight into ".claude/worktrees/<session>/", this project's own standing,
    # documented convention (see check_dependency_cycles.py and 4 other sibling checkers,
    # which exclude it for the identical reason) of running agent sessions in isolated git
    # worktrees INSIDE the repo root.
    # Without the entry, a lint run started while another session's worktree existed could fail
    # (or spuriously pass) based on that OTHER session's own in-progress, uncommitted code --
    # not the real repo state this invocation was actually scoped to check.
    def _extract_exclude_value(self):
        match = re.search(r'"--exclude=([^"]*)"', _read_source())
        self.assertIsNotNone(
            match,
            "Could not find flake8's --exclude=... literal in run_linters.py -- its source "
            "shape changed; update this test's extraction regex.",
        )
        return match.group(1)

    def test_the_exclude_list_names_dot_claude(self):
        self.assertIn(
            ".claude",
            self._extract_exclude_value().split(","),
            "run_linters.py's flake8 --exclude list no longer excludes .claude -- a "
            "concurrent session's own .claude/worktrees/<session>/ tree would be scanned "
            "as if it were real repo content again.",
        )

    def test_flake8_with_the_real_exclude_value_does_not_scan_a_worktree(self):
        # Empirical, not just textual: actually invoke the real flake8 binary (as run_linters.py
        # itself does) against a fixture tree with one real, unambiguous F401 violation sitting
        # inside a fake .claude/worktrees/<session>/ directory, using the EXACT --exclude value
        # this file's own flake8 step passes. Confirmed to fail against the pre-fix exclude
        # value (no ".claude" entry): flake8 reported the worktree file's F401 violation.
        if shutil.which("flake8") is None:
            # Genuinely optional dev tool (confirmed live, 2026-09-12: `which flake8`
            # resolves on this dev box at /usr/bin/flake8, version 7.1.1, so this branch
            # does NOT currently fire here) -- a checkout on a machine without flake8
            # installed (e.g. a minimal container) can't run this specific real-flake8
            # empirical test at all; the textual test above (test_the_exclude_list_names_dot_claude)
            # still covers the same regression without needing the real binary.
            self.skipTest("flake8 not installed in this environment")  # burn-ignore-skiptest-soft-dependency
        tmp = tempfile.mkdtemp()
        try:
            worktree_file = os.path.join(tmp, ".claude", "worktrees", "sess1", "bad.py")
            _write(worktree_file, "import os\nx = 1\n")
            _write(os.path.join(tmp, "clean.py"), "print(1)\n")
            exclude_value = self._extract_exclude_value()
            res = subprocess.run(
                [
                    "flake8",
                    tmp,
                    f"--exclude={exclude_value}",
                    "--select=E9,F,E402",
                    "--per-file-ignores=__init__.py:F401",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                res.returncode,
                0,
                "flake8 scanned .claude/worktrees/<session>/ despite the --exclude value "
                f"extracted from run_linters.py's own source. stdout:\n{res.stdout}",
            )
            self.assertNotIn("bad.py", res.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class PreFlightCheckStepPrintsOnSuccessTests(unittest.TestCase):
    # Every OTHER subprocess-checking step in run_linters.py prints
    # a checker's stdout when it's non-empty even on a clean (returncode == 0) pass -- this
    # pre-flight-check step (step 6) was the sole exception, silently dropping any diagnostic
    # pre_flight_check.py prints on success. For example:
    # pre_flight_check.py's own module-tier dormancy notice ("[*] Module-tier architecture
    # check skipped: ... not found") is unconditionally printed with returncode 0 whenever
    # tier_config.json is absent -- true for every real invocation today, since no
    # tier_config.json exists anywhere in either repo -- so that notice must reach live
    # CI/terminal output.
    def _render(self, returncode, stdout, stderr):
        import lint_exec

        step = lint_exec.Step(name="pre_flight_check[m]", argv=["x"])
        return lint_exec.render_output(step, returncode, stdout, stderr)

    def test_the_pre_flight_step_is_declared_to_print_a_passing_runs_stdout(self):
        source = _read_source()
        block = source[source.index("pre_flight_cmd,"):]
        block = block[: block.index("# 7. Flake8")]
        self.assertNotIn("print_ok=False", block)

    def test_a_clean_pass_with_diagnostic_stdout_still_prints_it(self):
        printed = self._render(
            0, "[*] Module-tier architecture check skipped: tier_config.json not found.\n", ""
        )
        self.assertIn("Module-tier architecture check skipped", printed)

    def test_a_clean_pass_with_no_stdout_prints_nothing(self):
        self.assertEqual(self._render(0, "", ""), "")

    def test_a_real_failure_prints_stdout_and_stderr(self):
        printed = self._render(1, "some violation\n", "traceback\n")
        self.assertIn("some violation", printed)
        self.assertIn("traceback", printed)


# Tests [@ANCHOR: run_linters:eslint_node_env]
class EslintNodeEnvTests(unittest.TestCase):
    """An empty NODE_OPTIONS (the agents' shells had one) kept `setdefault` from adding the heap size, so
    ESLint ran with node's default ~2 GB heap and died out of memory (2026-11-03)."""

    HEAP = "--max-old-space-size=4096"

    def test_an_unset_node_options_gets_the_heap_option(self):
        self.assertEqual(run_linters.eslint_node_env({"PATH": "/bin"})["NODE_OPTIONS"], self.HEAP)

    def test_an_empty_node_options_gets_the_heap_option(self):
        self.assertEqual(run_linters.eslint_node_env({"NODE_OPTIONS": ""})["NODE_OPTIONS"], self.HEAP)

    def test_a_blank_node_options_gets_the_heap_option(self):
        self.assertEqual(run_linters.eslint_node_env({"NODE_OPTIONS": "  \t"})["NODE_OPTIONS"], self.HEAP)

    def test_a_real_node_options_is_kept(self):
        self.assertEqual(
            run_linters.eslint_node_env({"NODE_OPTIONS": "--max-old-space-size=8192"})["NODE_OPTIONS"],
            "--max-old-space-size=8192",
        )

    def test_the_other_variables_are_kept_and_the_input_is_not_changed(self):
        base = {"NODE_OPTIONS": "", "PATH": "/bin"}
        result = run_linters.eslint_node_env(base)
        self.assertEqual(result["PATH"], "/bin")
        self.assertEqual(base["NODE_OPTIONS"], "")

    def test_the_eslint_step_uses_it(self):
        self.assertIn("eslint_node_env(os.environ)", _read_source())


if __name__ == "__main__":
    unittest.main()


class StepsWithoutResultTests(unittest.TestCase):
    """A pass stamp lists the steps that passed: a selected step with no result must fail the run, not be stamped."""

    @staticmethod
    def _result(name, code=0):
        return run_linters.lint_exec.Result(name, code, "", 0.0)

    def test_a_selected_step_with_no_result_is_named(self):
        # Tests [@ANCHOR: run_linters:steps_without_result]
        results = [self._result("flake8"), self._result("verify_anchors")]
        self.assertEqual(run_linters.steps_without_result(["flake8", "check_js_syntax", "verify_anchors", "eslint"], results), ["check_js_syntax", "eslint"])

    def test_no_selected_step_missing_is_empty(self):
        self.assertEqual(run_linters.steps_without_result(["a", "b"], [self._result("b"), self._result("a")]), [])

    def test_no_results_at_all_names_every_step(self):
        self.assertEqual(run_linters.steps_without_result(["a", "b"], []), ["a", "b"])

    def test_a_failed_result_counts_as_a_result(self):
        self.assertEqual(run_linters.steps_without_result(["a"], [self._result("a", 1)]), [])

    def test_main_fails_before_the_stamp_when_a_step_is_missing(self):
        """Structural control on main(): the missing-step failure is decided before the stamp branch reads `linters_failed`."""
        source = open(run_linters.__file__, encoding="utf-8").read()
        body = source[source.index("def main()"):]
        check = body.index("steps_without_result([step.name for step in all_steps], results)")
        failed = body.index("linters_failed = True", check)
        stamp = body.index("_write_pass_stamps(", failed)
        self.assertLess(check, failed)
        self.assertLess(failed, stamp)
