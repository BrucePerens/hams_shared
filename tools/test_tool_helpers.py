#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Unit tests for small pure helpers of agent_procs.py, test.py and run_linters.py that had no test: command
classification for the memory cap, the runner's module selection, lock and slot helpers, and the lint
dependency closure and step filters. No network, no git, no real processes.

Tests [@ANCHOR: test:_env_percent]
Tests [@ANCHOR: test:_no_slot_message]
Tests [@ANCHOR: run_linters:stamp_text]
Tests [@ANCHOR: run_linters:pytest_argv_prefix]
Tests [@ANCHOR: run_linters:timeout_retried_field]
"""

import argparse
import fcntl
import importlib.util
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import agent_procs  # noqa: E402
import run_linters  # noqa: E402


def _load_test_py():
    spec = importlib.util.spec_from_file_location("_tool_helpers_test_runner", os.path.join(_HERE, "test.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


runner = _load_test_py()


class AgentProcsCommandTests(unittest.TestCase):
    def test_scope_unit_names_this_process(self):
        self.assertEqual(agent_procs.scope_unit(), "agent-job-%d.scope" % os.getpid())

    def test_short_command_keeps_short_and_cuts_long(self):
        info = SimpleNamespace(argv=["a", "b"])
        self.assertEqual(agent_procs.short_command(info), "a b")
        long = SimpleNamespace(argv=["x" * 200])
        out = agent_procs.short_command(long, width=20)
        self.assertEqual(len(out), 20)
        self.assertTrue(out.endswith("..."))

    def test_command_words_takes_basenames_inside_shell_strings(self):
        words = agent_procs.command_words(["bash", "-c", "cd /x && /usr/bin/git -C d push origin"])
        self.assertIn("git", words)
        self.assertIn("push", words)
        self.assertEqual(agent_procs.command_words(None), [])

    def test_command_words_reads_shell_script_arguments(self):
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "go.sh")
            with open(script, "w") as f:
                f.write("git push origin HEAD\n")
            self.assertTrue(agent_procs.runs_git_push(agent_procs.command_words([script])))

    def test_runs_git_push(self):
        self.assertTrue(agent_procs.runs_git_push(["git", "-C", "dir", "push"]))
        self.assertFalse(agent_procs.runs_git_push(["git", "status", "a", "b", "c", "d", "push"]))  # beyond 5 words
        self.assertFalse(agent_procs.runs_git_push(["echo", "push"]))
        self.assertFalse(agent_procs.runs_git_push([]))

    def test_default_mem_max_by_command_kind(self):
        self.assertEqual(agent_procs.default_mem_max(["cycle_run.py"]), "none")
        self.assertEqual(agent_procs.default_mem_max(["git", "push"]), agent_procs.LINT_MEM_MAX)
        self.assertEqual(agent_procs.default_mem_max(["cargo", "test"]), agent_procs.CARGO_MEM_MAX)
        self.assertEqual(agent_procs.default_mem_max(["sleep", "1"]), agent_procs.DEFAULT_MEM_MAX)


class TestRunnerHelperTests(unittest.TestCase):
    def test_is_ignored_matches_any_regex(self):
        self.assertTrue(runner.is_ignored("/a/b/node_modules/x", [r"zzz", r"node_modules"]))
        self.assertFalse(runner.is_ignored("/a/b", [r"zzz"]))
        self.assertFalse(runner.is_ignored("/a/b", []))

    # Tests [@ANCHOR: test:_env_percent]
    def test_env_percent_default_valid_and_malformed(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("X_PCT", None)
            self.assertEqual(runner._env_percent("X_PCT", 80.0), 80.0)
            os.environ["X_PCT"] = "55.5"
            self.assertEqual(runner._env_percent("X_PCT", 80.0), 55.5)
            for bad in ("abc", "nan", "inf"):
                os.environ["X_PCT"] = bad
                with mock.patch("builtins.print"):
                    self.assertEqual(runner._env_percent("X_PCT", 80.0), 80.0)

    # Tests [@ANCHOR: test:_no_slot_message]
    def test_no_slot_message_wording(self):
        self.assertIn("Another instance", runner._no_slot_message(1, False))
        self.assertIn("Another instance", runner._no_slot_message(4, True))
        self.assertIn("All 4 test.py slots", runner._no_slot_message(4, False))

    def test_lock_path_override_and_default(self):
        with mock.patch.dict(os.environ, {"HAMS_TEST_LOCK_PATH": "/x/y.lock"}):
            self.assertEqual(runner._test_runner_lock_path(), "/x/y.lock")
        with mock.patch.dict(os.environ):
            os.environ.pop("HAMS_TEST_LOCK_PATH", None)
            self.assertEqual(runner._test_runner_lock_path(), "/tmp/hams_odoo_test_runner.lock")

    def test_try_flock_once_is_exclusive_across_open_files(self):
        with tempfile.NamedTemporaryFile() as a, open(a.name) as b:
            self.assertTrue(runner._try_flock_once(a))
            self.assertFalse(runner._try_flock_once(b))
            fcntl.flock(a, fcntl.LOCK_UN)
            self.assertTrue(runner._try_flock_once(b))

    def _args(self, module=None, test_tags=None):
        return SimpleNamespace(module=module, test_tags=test_tags)

    def test_select_modules_explicit_list_strips_prefix_and_install_drops_class(self):
        targets, installs = runner.select_modules(self._args(module="hams_open/a, b:Cls"), "/nonexistent", [])
        self.assertEqual(targets, ["a", "b:Cls"])
        self.assertEqual(installs, ["a", "b"])

    def test_select_modules_default_scans_dir_and_drops_caching(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("alpha", "caching", "ignored_mod", "hams_com"):
                os.makedirs(os.path.join(d, name))
                open(os.path.join(d, name, "__manifest__.py"), "w").close()
            os.makedirs(os.path.join(d, "no_manifest"))
            targets, installs = runner.select_modules(self._args(), d, ["ignored_mod"])
        self.assertEqual(installs, ["alpha", "caching"])
        self.assertEqual(targets, ["alpha"])

    def test_arg_parser_defaults_and_rejects_bad_mode(self):
        parser = runner.build_arg_parser()
        args = parser.parse_args(["-u", "m"])
        self.assertEqual((args.mode, args.db, args.module), ("standard", "hams_test", "m"))
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            parser.parse_args(["-m", "bogus"])


class RunLintersHelperTests(unittest.TestCase):
    def _step(self, name, aliases=()):
        return SimpleNamespace(name=name, aliases=tuple(aliases))

    def test_filter_by_name_only_skip_and_aliases(self):
        steps = [self._step("pytest[a]"), self._step("eslint"), self._step("merged", ["old name"])]
        names = lambda out: [s.name for s in out]  # noqa: E731
        self.assertEqual(names(run_linters._filter_by_name(steps, "pytest", "")), ["pytest[a]"])
        self.assertEqual(names(run_linters._filter_by_name(steps, "", "eslint")), ["pytest[a]", "merged"])
        self.assertEqual(names(run_linters._filter_by_name(steps, "old name", "")), ["merged"])
        self.assertEqual(names(run_linters._filter_by_name(steps, " , ", " ")), names(steps))

    def _modules(self, root, deps):
        dirs = {}
        for name, depends in deps.items():
            path = os.path.join(root, name)
            os.makedirs(path)
            with open(os.path.join(path, "__manifest__.py"), "w") as f:
                f.write(repr({"name": name, "depends": depends}))
            dirs[name] = path
        return dirs

    def test_manifest_depends_and_bad_manifests(self):
        with tempfile.TemporaryDirectory() as d:
            dirs = self._modules(d, {"a": ["base", "b"]})
            self.assertEqual(run_linters.manifest_depends(dirs["a"]), ["base", "b"])
            self.assertEqual(run_linters.manifest_depends(os.path.join(d, "missing")), [])
            os.makedirs(os.path.join(d, "bad"))
            with open(os.path.join(d, "bad", "__manifest__.py"), "w") as f:
                f.write("{ not python")
            self.assertEqual(run_linters.manifest_depends(os.path.join(d, "bad")), [])

    def test_dependents_closure_is_transitive_and_includes_changed(self):
        with tempfile.TemporaryDirectory() as d:
            dirs = self._modules(d, {"core": [], "mid": ["core"], "top": ["mid"], "other": ["base"]})
            self.assertEqual(run_linters.dependents_closure({"core"}, dirs), {"core", "mid", "top"})
            self.assertEqual(run_linters.dependents_closure({"top"}, dirs), {"top"})
            self.assertEqual(run_linters.dependents_closure(set(), dirs), set())

    def test_dependents_closure_survives_dependency_cycle(self):
        with tempfile.TemporaryDirectory() as d:
            dirs = self._modules(d, {"x": ["y"], "y": ["x"]})
            self.assertEqual(run_linters.dependents_closure({"x"}, dirs), {"x", "y"})

    def test_widens_module_scope_rust_does_not(self):
        self.assertFalse(run_linters.widens_module_scope("/r/daemons/a/src/lib.rs"))
        self.assertTrue(run_linters.widens_module_scope("/r/daemons/a/tool.py"))

    def test_stamp_text_fields(self):
        text = run_linters.stamp_text("changed", ["pytest[a]", "eslint x"], hosts=["h2", "h1"], siblings=["s"], impact=["i"])
        self.assertTrue(text.startswith("changed "))
        self.assertTrue(text.endswith("\n"))
        for part in ("steps=2", "names=eslint,pytest", "hosts=h1,h2", "siblings=s", "impact=i"):
            self.assertIn(part, text)
        self.assertNotIn("hosts=", run_linters.stamp_text("full", []))

    def test_timeout_retried_field(self):
        self.assertEqual(run_linters.timeout_retried_field([]), "")
        self.assertEqual(run_linters.timeout_retried_field(["a b", "c"]), " timeout-retried=a_b,c")

    def test_pytest_argv_prefix_plain_and_isolated(self):
        self.assertEqual(run_linters.pytest_argv_prefix("/v/bin/python", "py", "/d"), ["/v/bin/python", "-m", "pytest", "-q"])
        argv = run_linters.pytest_argv_prefix(run_linters.ISOLATED_VENV_PREFIX + "hams_simulated_bots/fine_tuning", "py", "/d")
        self.assertEqual(argv[0], "py")
        self.assertIn("hams_simulated_bots_fine_tuning", argv)
        self.assertIn("/d/daemons/hams_simulated_bots/fine_tuning/requirements.txt", argv)
        self.assertEqual(argv[-4:], ["--", "-m", "pytest", "-q"][-4:])

    def test_pass_stamp_dir_honours_xdg_cache(self):
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": "/c"}):
            self.assertEqual(run_linters.pass_stamp_dir(), "/c/hams-lint/passed")

    def test_default_remote_applies(self):
        opts = argparse.Namespace(run_bundle=None, only="", skip="", list_steps=False, list_json=False, lock_status=False, where=False)
        env = {}
        self.assertTrue(run_linters.default_remote_applies(opts, env))
        self.assertFalse(run_linters.default_remote_applies(opts, {"HAMS_LINT_REMOTE": "local"}))
        self.assertFalse(run_linters.default_remote_applies(opts, {"CI": "1"}))
        opts.only = "x"
        self.assertFalse(run_linters.default_remote_applies(opts, env))
        opts.only = ""
        opts.list_steps = True
        self.assertFalse(run_linters.default_remote_applies(opts, env))


if __name__ == "__main__":
    unittest.main()
