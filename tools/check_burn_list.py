#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Odoo DevSecOps AST Linter (ADR-0083, ADR-0022)

This script parses all source code (Python, JS, XML, CSV) into Abstract Syntax Trees (AST)
to physically block security vulnerabilities, linter evasion, and framework anti-patterns.

Future AI sessions MUST read this docstring. If this linter fails your code:
1. DO NOT attempt to obfuscate or bypass the check using string concatenation or `getattr`. The AST parser will trace it.
2. DO NOT wrap the offending logic in `try/except` to hide it.
3. FIX the underlying architectural violation described in the diagnostic message.
4. If the pattern is a false positive or an explicitly authorized exception, use the appropriate `# burn-ignore-...` or `audit-ignore-...` tag, AND append a tracing anchor.
"""
import argparse
import ast
import glob
import html.parser
import os
import re
import subprocess
import sys
import xml.parsers.expat

import check_target
from source_text import read_source
from tree_files import tree_walk

# The flags EVERY caller scanning a module (tools/test.py's pre-flight, devbox_tools/cycle_run.py's round pre-flight) must pass
# besides the directory, so both entry points scan the same file set. The caller adds "--ignore-file <hams_com ignore_list.txt>".
MODULE_SCAN_FLAGS = ("--scan-daemons-and-tools",)

# Odoo's command-line loading flags. Odoo 19 sets these in `odoo/tools/config.py` and never
# clears them: nothing in `odoo/modules/loading.py`, `odoo/orm/registry.py`,
# `odoo/service/server.py` or `odoo/cli/server.py` resets them once `load_modules()` returns
# (older Odoo reset `tools.config[kind] = {}` there; this version does not). So any runtime
# behaviour gated on them stays gated for the entire life of a process started with `-i`/`-u`,
# including one that goes on to serve -- which is how `distributed_redis_cache`'s cache
# invalidation poll came to be disabled forever on any server deployed with a one-step
# upgrade-and-restart. `registry.ready` is the honest form of the same question.
_ODOO_LOADING_FLAGS = ("init", "update", "stop_after_init")


_LICENSE_REPO_NAMES = ("hams_com", "hams_open", "hams_shared")


# [@ANCHOR: check_burn_list:repo_of_path]
def _repo_of_path(filepath):
    """The repository a file belongs to: the path component nearest the file that is exactly a repo name. A substring
    match made a worktree directory such as `hams_com-fix-x/hams_open/mod` count as hams_com."""
    for part in reversed(filepath.replace("\\", "/").split("/")[:-1]):
        if part in _LICENSE_REPO_NAMES:
            return part
    return None


# [@ANCHOR: check_burn_list:repo_relative_rule_path]
def _repo_relative_rule_path(filepath):
    """The path the path-keyed rules judge: relative to the nearest repo-name directory, so a checkout directory
    named like `batch_test_hams_open_x` cannot make a production file look like a test file. Paths with no repo
    component (fixtures, /tmp labels) are judged as given. The result keeps a leading "/" so rules anchored
    on a preceding slash (`(?<!/tools)/test_`) still see the first directory."""
    norm = filepath.replace("\\", "/")
    parts = norm.split("/")
    for i in range(len(parts) - 2, -1, -1):
        if parts[i] in _LICENSE_REPO_NAMES:
            return "/" + "/".join(parts[i + 1:])
    return norm


# [@ANCHOR: check_burn_list:check_burn_list_xmlnode_class]
class XMLNode:
    def __init__(self, tag, attrs, lineno):
        self.tag = tag
        self.attrs = attrs
        self.lineno = max(1, lineno)
        self.end_lineno = self.lineno
        self.children = []
        self.parent = None
        self.text = ""

    def walk(self):
        # Iterative pre-order: deeply nested markup must not hit the recursion limit.
        pending = [self]
        while pending:
            node = pending.pop()
            yield node
            pending.extend(reversed(node.children))

    def get_ancestors(self):
        anc = []
        p = self.parent
        while p:
            anc.append(p)
            p = p.parent
        return anc


# [@ANCHOR: check_burn_list:check_burn_list_odoo_htmlparser_class]
class OdooHTMLParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = XMLNode("root_wrapper", {}, 1)
        self.stack = [self.root]
        self.void_elements = {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "source",
            "track",
            "wbr",
        }

    def handle_starttag(self, tag, attrs):
        node = XMLNode(tag, dict(attrs), self.getpos()[0])
        node.parent = self.stack[-1]
        self.stack[-1].children.append(node)
        if tag not in self.void_elements:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag in self.void_elements:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                self.stack[i].end_lineno = self.getpos()[0]
                self.stack = self.stack[:i]
                break

    def handle_data(self, data):
        if self.stack:
            self.stack[-1].text += data

    def handle_comment(self, data):
        node = XMLNode("#comment", {"text": data}, self.getpos()[0])
        node.parent = self.stack[-1]
        self.stack[-1].children.append(node)


def parse_odoo_html(content):
    parser = OdooHTMLParser()
    parser.feed(content)
    return parser.root


def parse_odoo_xml(content):
    """Safely parses Odoo XML handling edge cases like bare ampersands and inline logic."""

    def preserve_lines(match):
        return re.sub(r"[^\n]", " ", match.group(0))

    content_clean = re.sub(
        r"^\s*\x3c\?xml[^\x3e]*\?\x3e",
        preserve_lines,
        content,
        flags=re.IGNORECASE,
    )
    content_clean = re.sub(
        r"\x3c!DOCTYPE[^\x3e]*\x3e",
        preserve_lines,
        content_clean,
        flags=re.IGNORECASE,
    )
    content_clean = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#[0-9]+|#x[0-9a-fA-F]+);)", "&amp;", content_clean)

    wrapped = f"\x3croot_wrapper\x3e{content_clean}\x3c/root_wrapper\x3e"
    parser = xml.parsers.expat.ParserCreate()
    stack = []
    root = None

    def start_element(name, attrs):
        node = XMLNode(name, attrs, parser.CurrentLineNumber)
        if stack:
            node.parent = stack[-1]
            stack[-1].children.append(node)
        else:
            nonlocal root
            root = node
        stack.append(node)

    def end_element(name):
        if stack:
            node = stack.pop()
            node.end_lineno = parser.CurrentLineNumber

    def char_data(data):
        if stack:
            stack[-1].text += data

    def comment(data):
        node = XMLNode("#comment", {"text": data}, parser.CurrentLineNumber)
        if stack:
            node.parent = stack[-1]
            stack[-1].children.append(node)

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.CharacterDataHandler = char_data
    parser.CommentHandler = comment

    parser.Parse(wrapped, True)
    return root


# -------------------------------------------------------------------------
# REGEX-BASED GLOBAL SCANNERS
# -------------------------------------------------------------------------

GENERAL_ERROR_RULES = [
    (
        r"hooks\.py$",
        re.compile(r"\bin\s+[a-zA-Z0-9_]+\._fields\b"),
        "CRITICAL ANTI-DEFENSIVE PATTERN: Do not check for field existence in hooks. Assume schema is correct and fail fast.",
    ),
    (
        r"\.(py|js|xml)$",
        re.compile(r"(?i)#\s*(TODO|FIXME|\.\.\.|insert logic|implement later)"),
        "CRITICAL AI LAZINESS: Placeholders, TODOs, and elisions (...) are strictly forbidden. You must write complete, functional code.",
    ),
    (
        # Fast, cheap, targeted companion to check_owl_templates.py's own full-Owl-compile
        # checker (real headless-Chrome verification, slower, catches any compile error) --
        # this one regex catches the exact failure that made ham_shack.WebShackTemplate
        # silently fail to compile for what several prior debugging sessions couldn't
        # root-cause (see OFFLINE_HAM_OPERATION.md): a JS numeric separator
        # (`1_000_000`) inside a QWeb t-directive expression attribute. Owl's own expression
        # compiler doesn't understand this ES2021 syntax and mangles it into invalid generated
        # JS (`1ctx['_000_000']`) rather than rejecting it up front -- the resulting error
        # ("Invalid or unexpected token", no line/column, the full generated JS embedded in the
        # message) is real but effectively undiagnosable from Odoo's own runtime alone, per
        # check_owl_templates.py's own module docstring. `\d_\d{3}\b` matches a real
        # thousands-grouped numeric separator specifically (not an arbitrary identifier that
        # happens to contain a digit-underscore-digit shape, e.g. a hypothetical
        # `band_2_4ghz`-style name), scoped to only the actual t-directive attributes that
        # become JS expressions, not free text content.
        r"\.xml$",
        re.compile(r'\bt-(?:esc|out|if|elif|att[-\w]*|on-[\w-]+|value)="[^"]*\d_\d{3}[^"]*"'),
        "CRITICAL QWEB EXPRESSION SYNTAX: JS numeric separators (e.g. 1_000_000) inside a t-directive expression are not understood by Owl's own compiler and silently produce invalid generated JS ('Invalid or unexpected token' with no line number, only discoverable by running check_owl_templates.py or reading the full generated code by hand). Write the literal without underscores (1000000).",
    ),
    (
        # No ".." in the matched call: this is specifically the "just
        # re-adding my own directory" shape, which is genuinely always
        # redundant (Python auto-adds the main script's own directory to
        # sys.path). A "sys.path.append(...'..'...)" call reaching into a
        # DIFFERENT, sibling directory is a different thing entirely and
        # is excluded here -- see the false positive this rule used to
        # produce on ingest/push_course_to_odoo.py: it imports
        # daemons/hams_config.py, which is not a package and is not on
        # sys.path any other way (confirmed: it's the only file anywhere
        # in the repo that imports hams_config, and removing its
        # sys.path.append makes the import fail). The old, unconditional
        # "Unnecessary sys.path.append with '..'" rule that used to sit
        # here made the same false claim for the same reason and has been
        # folded into this one instead of duplicated.
        r"^(?!.*daemons?/|.*parcel_extract\.py).*\.py$",
        # A path built with join() from the script's directory names a SUBDIRECTORY (os.path.join(
        # dirname(__file__), "relay_gate")), which Python does not add on its own, so that is not the
        # redundant "re-add my own directory" shape either.
        re.compile(r"sys\.path\.(append|insert)\((?!.*\.\.)(?![^)]*\bjoin\()[^)]*__file__[^)]*\)"),
        "CRITICAL HALLUCINATION: Redundant sys.path manipulation. Python automatically resolves imports from the script's directory.",
    ),
    (
        r"(?:/|^)daemons?/(?!.*parcel_extract\.py).*\.py$",
        re.compile(r"^\s*(?:import\s+odoo\b|from\s+odoo\b)"),
        "CRITICAL DAEMON DECOUPLING: Standalone daemons and their tests MUST NOT import Odoo modules or testing decorators. They must run entirely isolated.",
    ),
    (
        r"\.js$",
        re.compile(r"\.bindPopup\(\s*`|\.innerHTML\s*=\s*`"),
        "JS DOM XSS: Template literal passed to bindPopup or innerHTML.",
    ),
    (
        r"\.js$",
        re.compile(r"^(?!\s*try\s*\{).*useService\(['\"]rpc['\"]\)", re.MULTILINE),
        "CRITICAL TESTING: useService('rpc') MUST be wrapped in a try/catch block (e.g. `try { this.rpc = useService('rpc'); } catch(e) {}`) to prevent crashes in the standalone testing harness.",
    ),
    (
        r"\.xml$",
        re.compile(r"state\.[a-zA-Z0-9_]+\.toUpperCase\(\)"),
        "CRITICAL OWL SYNTAX: Calling .toUpperCase() directly on a state variable in XML will crash the component if the state is uninitialized. Use a fallback like `(state.var || '').toUpperCase()`.",
    ),
    (
        r"\.xml$",
        re.compile(r"t-foreach=[\"']state\.[a-zA-Z0-9_]+[\"']"),
        "CRITICAL OWL SYNTAX: Iterating directly over `state.X` in a t-foreach can crash if the array is uninitialized in useState(). Use a fallback like `t-foreach=\"state.X || []\"` or ensure strict initialization in the component.",
    ),
    (
        # Anchored to the START of the basename (`(?:^|/)`), not a bare
        # substring search -- `test_.*\.py$` alone false-positived on
        # daemons/event_sync/sm3cer_contest_sync.py, a real PRODUCTION sync
        # daemon whose own real, intentional `requests.get(SM3CER_URL, ...)`
        # call got flagged only because "contest_sync.py" happens to contain
        # the substring "test_sync.py". Confirmed via the same "basename
        # starts with test_" convention this file already uses everywhere
        # else it means to identify a real test file (e.g.
        # `self.filename.startswith("test_")`, line ~3994's
        # `filename.startswith("test_")`) -- this ext_pattern was the odd
        # one out, matching raw substrings instead, so sm3cer_contest_sync.py
        # was misclassified.
        r"(?:^|/)test_[^/]*\.py$",
        re.compile(
            r"(?<![\'\"])(?:urllib\.request\.urlretrieve|requests\.(?:get|post|put|delete))\s*\("
        ),
        "CRITICAL TEST ISOLATION: Tests must not make real external HTTP requests. Mock the network call (e.g., via unittest.mock.patch).",
    ),
    (
        r"^(?!.*(?:/|^)(?:devbox_)?tools/).*\.py$",
        re.compile(r"(127\.0\.0\.1|localhost)"),
        "CRITICAL NETWORK HARDCODING: 'localhost' and '127.0.0.1' are prohibited. In containerized environments, these resolve to the container's internal loopback, NOT the target service. Use Docker DNS names (e.g., 'odoo', 'redis').",
    ),
    (
        # False-positive class shared with the TransactionCase-inheritance rule above and
        # already handled for the localhost/127.0.0.1 rule two entries up
        # (`(?!.*(?:/|^)tools/)`, reused here verbatim for consistency): this rule matches raw line text, not AST, so a Python string LITERAL
        # containing "/tmp/..." trips it exactly as readily as a real hardcoded path.
        # Measured: 39 findings, 100% fixture/test-data strings, zero real production /tmp usage --
        # 34 in test_check_burn_list.py itself (fake filepath labels fed into this tool's own
        # AST-checking functions, e.g. filepath="/tmp/some_module/models/res_users.py", never
        # actually opened/written), 2 in test_infrastructure.py (a shell-injection ATTACK PAYLOAD
        # fixture, "/tmp/repo'; touch /tmp/PWNED; echo '", testing that a function properly
        # rejects it), and 3 across test_check_absolute_paths.py/test_run_js_coverage.py (source-
        # code-as-a-string fixture content written to a REAL tempfile.mkdtemp() path, where the
        # STRING CONTENT itself contains "/tmp/thing" as bait for the checker being tested to
        # catch). Real Odoo test files (this rule's actual intended target) never live under any
        # tools/ directory in this codebase -- only meta-tests for the linter tooling itself do.
        r"^(?!.*(?:/|^)(?:devbox_)?tools/).*test_.*\.py$",
        re.compile(r"['\"]/tmp(?:/|['\"])"),
        "CRITICAL TEST REALISM / PATHING: Hardcoding '/tmp' is forbidden. Tests must use the exact same paths as the production environment per AGENTS.md.",
    ),
    (
        r".*tour\.js$",
        re.compile(r"run:\s*['\"]text['\"]"),
        "CRITICAL TOUR ARCHITECTURE: 'text' is banned in JS tours. Use 'edit' instead to ensure proper mounting and event firing.",
    ),
    (
        r".*tour\.js$",
        re.compile(r"trigger:\s*['\"][^'\"]*:contains\("),
        "CRITICAL TOUR ARCHITECTURE: The ':contains' pseudo-selector is banned in Odoo 19 UI tours as it causes DOMExceptions on un-mounted elements.",
    ),
    (
        r".*tour\.js$",
        re.compile(
            r"trigger:\s*['\"]\.(modal|o_technical_modal)['\"],\s*run:\s*function"
        ),
        "CRITICAL TOUR RACE CONDITION: Do not poll the DOM natively for modals. You MUST use TourUtils.waitForAbsence or TourUtils.waitForElement to ensure they are mounted properly.",
    ),
    (
        # False-positive class: this rule matches raw line text, not AST
        # (see GENERAL_ERROR_RULES' own docstring note on this), so a Python string LITERAL
        # containing the text "class Foo(TransactionCase):" trips it exactly as readily as a
        # real class declaration would. `hams_shared/tools/test_check_test_tags.py` and
        # `test_check_self_writeable_field_tests.py` both legitimately need to feed a realistic-
        # looking "bad" Odoo test file (as a string, written to a temp fixture) to the checker
        # THEY test -- that fixture string is data describing what a real violation looks like,
        # not a real class declaration in this file's own code. Measured: 23 findings, one
        # per fixture-string occurrence across those two files, zero of them a real Odoo test
        # class. Real Odoo test files (this rule's actual, intended target) never live under any
        # `tools/` directory in this codebase -- only meta-tests for the linter tooling itself do
        # -- so the lookbehind below excludes any `.../tools/test_*.py` path from this ONE rule
        # rather than tagging every individual fixture-string line (which would need repeating
        # for every future test this whole tools/ suite adds).
        #
        # `[^/]*` between `test_` and `.py$`, NOT `.*`: a greedy `.*` can span MULTIPLE path
        # segments, letting `re.search` latch onto an EARLIER, unrelated "/test_...py$" match
        # elsewhere in the path (observed: a pytest `tmp_path` fixture's own directory name
        # is derived from the test function's name, e.g. `.../test_something_or_other0/hams_
        # shared/tools/real_file.py` -- an outer "/test_" segment the lookbehind was never meant
        # to police) and never even reach the real, later `/tools/` segment this exclusion
        # targets. Anchoring the match to a single path segment (no `/` inside it) makes the
        # lookbehind check the actual immediately-enclosing directory, not an arbitrary earlier
        # one anywhere up the tree.
        r"(?<!/tools)/test_[^/]*\.py$",
        re.compile(
            r"class\s+[A-Za-z0-9_]+\s*\(\s*(?:TransactionCase|HttpCase)\s*\)\s*:"
        ),
        "CRITICAL ARCHITECTURE: Tests must inherit from HamsTransactionCase or HamsHttpCase. Direct Odoo base class inheritance is forbidden.",
    ),
    (
        # Applies to every .py under a tests/ directory too, not only test_*.py: a helper such as
        # user_websites/tests/open_source_defaults.py patches just as natively. zero_sudo/tests/common.py is the one exception: it
        # IMPLEMENTS safe_patch/safe_patch_object on top of the native patch.
        # Excludes daemons?/ the same way the DAEMON DECOUPLING rule above
        # does: self.safe_patch()/self.safe_patch_object() are methods on
        # zero_sudo's Odoo TestCase-derived HamsTransactionCase/HamsHttpCase
        # (see zero_sudo/tests/common.py), which standalone daemon tests
        # are themselves forbidden from importing or inheriting from (they
        # "must run entirely isolated"). Without this exclusion the two
        # rules directly contradict each other for any daemon test that
        # needs to patch something -- confirmed this was already silently
        # violated, not hypothetical: au_callsign_sync's existing
        # test_au_callsign_sync.py uses native patch.object() and was
        # already tripping this rule whenever check_burn_list.py was run
        # against a real directory (its own filepath argument, not a bare
        # filename, is what the selector regex is matched against).
        #
        # Also excludes hams_com/ingest/ for the identical reason: it is
        # this codebase's OTHER directory of entirely standalone, non-Odoo
        # daemon scripts (FUNCTION_TEST_ANCHOR_SWEEP.md's own ~170-test
        # sweep), just one that happens to live at the top level rather
        # than nested under a literal daemons/ directory -- confirmed this
        # was already silently violated too, the same way au_callsign_sync
        # was: 23 of ingest/'s own real test_*.py files use plain
        # unittest.mock.patch()/patch.object(), found only once this rule
        # was actually run against a real directory argument rather than
        # assumed clean because the sweep's own dedicated anchor tooling
        # (verify_anchors.py/check_function_test_anchors.py) had separately
        # already passed.
        #
        # Also excludes hams_shared/tools/ (LINTER_POLICY_REVISIT.md):
        # the same third case, none of these ~200 test_*.py
        # files import or inherit from zero_sudo's Odoo TestCase-derived
        # classes either, so `self.safe_patch()` is not an available
        # method to redirect to. Measured, not assumed: 114 of the 471
        # findings from a real --scan-daemons-and-tools run were this
        # exact rule firing across tools/, the single largest category.
        #
        # Also excludes */scripts/: a fourth instance of the identical case, seen in
        # distributed_redis_cache/scripts/test_provision_cache_manager_db_role.py -- its own
        # docstring says "Plain stdlib + psycopg2 script, no Odoo dependency," and confirmed
        # directly, it's a bare `unittest.TestCase`, not a zero_sudo-derived one, so
        # `self.safe_patch()` is genuinely not available here either. Checked before widening
        # this: no test_*.py file anywhere in either repo's scripts/ directories imports
        # TransactionCase/HamsTransactionCase/odoo.tests, so this can't silently exempt a real
        # Odoo test file.
        #
        # Also excludes .github/self-hosted-runner/: a fifth instance of the same
        # case, seen in test_cleanup_after_job.py/test_finish_registration.py -- both plain
        # `unittest.TestCase`, no Odoo dependency at all (a GitHub Actions runner hook and a
        # one-time sudo registration script), so `self.safe_patch()` is not available here
        # either, the identical reasoning as daemons?/ingest/tools/scripts/ above.
        #
        # Also excludes devbox_tools/: a sixth instance of the same case, seen in
        # test_import_gemini_club_dataset.py -- devbox_tools/test_deploy_to_production.py
        # is a second such file (plain unittest.TestCase classes, already using
        # unittest.mock.patch directly), the same pattern as every other path in this list.
        # `(?:^|/)tools/` does not already cover this: it anchors to an exact "tools" path SEGMENT, and "devbox_tools" is one segment,
        # not "devbox" + "tools", so it never matched.
        r"^(?!.*daemons?/)(?!.*(?:^|/)ingest/)(?!.*(?:^|/)tools/)(?!.*(?:^|/)scripts/)(?!.*(?:^|/)\.github/self-hosted-runner/)(?!.*(?:^|/)devbox_tools/)(?!.*(?:^|/)zero_sudo/tests/common\.py$)(?:.*test_.*\.py|.*/tests/.*\.py)$",
        # Mock patching only: a bare `patch(`, `mock.patch(`, `unittest.mock.patch(`, `patch.object(`,
        # or an `@patch` decorator. `(?<![\w.])` keeps an attribute call on any other
        # object (an HTTP session's `session.patch(`, `requests.patch(`) from matching.
        re.compile(
            r"(?:@(?:(?:unittest\.)?mock\.)?patch\b"
            r"|(?<![\w.])(?:(?:unittest\.)?mock\.)?patch(?:\.object)?\s*\()"
        ),
        "CRITICAL ARCHITECTURE: Native patch decorators and context managers are forbidden. Use self.safe_patch() or self.safe_patch_object().",
    ),
    (
        # False positives: 5 hits, all in standalone,
        # single-tenant ops/infra scripts (pager_duty/daemon/*.py, distributed_redis_cache/
        # scripts/*.py) -- a Postgres-admin provisioning CLI reading its own password via
        # os.environ.get()-or-getpass(), and monitoring daemons reading REDIS_PASSWORD /
        # HAMS_CLOUDFLARE_ACCOUNT_ID from the environment (the standard, correct systemd
        # EnvironmentFile= pattern for a non-Odoo Linux daemon). None of these have any concept
        # of "tenant" at all -- the rule's own stated rationale ("multi-tenant systems... breaks
        # isolation") doesn't describe what they do. Excluded the same two path shapes
        # (daemons?/, scripts/) already carved out for the sibling mock.patch rule immediately
        # above, for the identical reason: real, single-tenant, non-Odoo code living alongside
        # actual multi-tenant Odoo models this rule still correctly covers (confirmed zero
        # TENANT LEAK hits inside any models/ file).
        #
        # More false positives of the same shape in tools/ itself: 3
        # hits -- check_dependency_releases.py's
        # GITHUB_TOKEN (a standard, optional CI personal-access-token for a scheduled dependency-
        # staleness check, not a per-customer secret) and env_validator.py's SMTP_PASS (a single,
        # systemwide daemon's outgoing-mail credential, read at process startup, not a per-tenant
        # Odoo model field). Neither file has any concept of "tenant" either -- extended the same
        # exclusion to tools/ for the identical reason as daemons?/ and scripts/ above.
        r"^(?!.*(?:^|/)daemons?/)(?!.*(?:^|/)scripts/)(?!.*(?:^|/)tools/).*\.py$",
        re.compile(
            r"os\.(?:environ\.get|getenv)\s*\(\s*['\"][A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASS|API|CRED)[A-Za-z0-9_]*['\"]",
            re.IGNORECASE,
        ),
        "CRITICAL TENANT LEAK: Do not use environment variables as fallbacks for credentials in multi-tenant systems. This breaks isolation. Use configuration models or secure daemon key registries instead.",
    ),
    (
        # The complement of the rule above, for exactly the paths it excludes. Reading a
        # credential from the environment is the correct pattern for a standalone daemon or
        # script; giving that read a hardcoded fallback is not. Seen in
        # adif_processor and pdns_sync defaulted RMQ_PASS to "guest" (RabbitMQ's factory
        # account) and dx_firehose defaulted DB_PASS to "odoo". Their systemd units use
        # EnvironmentFile=-, which tolerates a missing file, so a misnamed env file would have
        # started them with well-known credentials instead of failing (fail-fast philosophy).
        # An empty default is fine -- the daemon's own startup check refuses it. The name
        # list is deliberately narrow (no bare KEY/USER) so a cache-key prefix or a fixed
        # role name like DB_USER="odoo" isn't flagged. Suppress a real exception with
        # `# burn-ignore-env: <reason>`.
        r"(?:^|/)(?:daemons?|scripts|tools)/.*\.py$",
        re.compile(
            r"os\.(?:environ\.get|getenv)\s*\(\s*['\"][A-Za-z0-9_]*(?:PASS|SECRET|TOKEN|API_KEY|PRIVATE_KEY|CRED)[A-Za-z0-9_]*['\"]\s*,\s*[rbuf]?['\"][^'\"]"
        ),
        "CRITICAL HARDCODED CREDENTIAL DEFAULT: A credential read from the environment must not fall back to a literal value -- a missing env file would silently start the process with a well-known password. Default to empty and refuse to start when it is unset.",
    ),
    (
        r"\.(py|js|xml|csv)$",
        re.compile(r"\[[^\]\n]+\]\(https?://[^)\n]+\)"),
        "CRITICAL MARKDOWN BLEED: Found a Markdown-formatted URL `[text](url)` in a non-Markdown file. The Web UI occasionally corrupts raw URLs into markdown links. You MUST output URLs as raw strings.",
    ),
    (
        r"test_.*\.py$",
        re.compile(
            r"(?:@unittest\.skip\b|@skip\b|@skipIf\b|@skipUnless\b|\bskipTest\s*\()"
        ),
        "CRITICAL AI LAZINESS: The use of skipTest or @skip decorators is strictly forbidden. You must repair the test instead of skipping it.",
    ),
    (
        r"\.py$",
        re.compile(r"tools\.mute_logger\(['\"]odoo\.sql_db['\"]\)", re.IGNORECASE),
        "CRITICAL AI LAZINESS: Muting odoo.sql_db is strictly forbidden. It hides critical PostgreSQL RAISE EXCEPTION tracebacks from the test runner. Fail fast.",
    ),
    (
        r"\.py$",
        re.compile(r"except\s+AttributeError\b"),
        "CRITICAL AI LAZINESS: Catch-all AttributeError is forbidden. Let missing dependencies or broken schema contracts fail loudly.",
    ),
    (
        r"\.py$",
        re.compile(r"except\s+KeyError\b"),
        "CRITICAL AI LAZINESS: Catch-all KeyError is forbidden. Let missing models in self.env fail fast.",
    ),
    (
        r"\.py$",
        re.compile(r"in\s+dir\("),
        "CRITICAL AI LAZINESS: 'in dir()' is forbidden. It hides values that should be present. Fix the architecture.",
    ),
    (
        r"\.py$",
        re.compile(r"registry\.models"),
        "CRITICAL AI LAZINESS: Checking 'registry.models' to avoid soft-dependency failures is forbidden. Declare your dependencies.",
    ),
]

# Not in GENERAL_ERROR_RULES: every line this is meant to catch is, by
# construction, a comment-only line (the pattern requires '#'/'//' to be
# the first non-whitespace character) -- and scan_file's own main loop
# unconditionally skips comment-only lines before GENERAL_ERROR_RULES ever
# runs (to avoid false positives from other rules matching banned-pattern
# names inside ordinary prose comments). Checked separately, earlier in
# that same loop, before the skip.
REMOVED_COMMENT_RULE_REGEX = re.compile(r"^\s*(?:#|//)\s*[Rr]emoved\b")
REMOVED_COMMENT_RULE_MSG = (
    "CRITICAL AI LAZINESS: A comment marking code as 'removed' is forbidden. "
    "If it's gone, delete the comment too -- git history is the record of "
    "what used to be here, not a trailing comment that rots as the file "
    "changes around it."
)

ODOO_ERROR_RULES = [
    (
        r"\.py$",
        re.compile(r"['\"]test_enable['\"]"),
        "CRITICAL TEST EVASION: The use of 'test_enable' to bypass code execution during tests is strictly forbidden. Use RealTransactionCase for commit handling.",
    ),
    (
        # Moved here from GENERAL_ERROR_RULES: the rationale
        # ("bypasses Odoo's timezone context") and its suggested fix
        # (odoo.fields.Datetime.now() / Date.context_today(self)) both
        # assume an Odoo env/self exists to call them on. It doesn't for a
        # standalone script -- confirmed a real false positive on
        # ingest/daemon_utils.py, which has no Odoo import at all and
        # uses datetime.datetime.now() to timestamp a plain markdown log
        # file, which is the only correct thing to do there.
        r"\.py$",
        re.compile(r"\bdatetime\.datetime\.now\(\)|\bdatetime\.date\.today\(\)"),
        "CRITICAL TIMEZONE BUG: Native datetime fetching bypasses Odoo's timezone context. Use 'odoo.fields.Datetime.now()' or 'odoo.fields.Date.context_today(self)'.",
    ),
    (
        r"\.py$",
        re.compile(
            r"\bEnvironment\s*\(\s*[^,]+,\s*(?:uid\s*=\s*)?(?:1|odoo\.SUPERUSER_ID|SUPERUSER_ID)\b"
        ),
        "CRITICAL ZERO-SUDO VIOLATION: Instantiating Environment with SUPERUSER_ID or 1 is a sudo bypass cheat. Query for a service account ID instead.",
    ),
    (
        r"\.py$",
        re.compile(r"['\"]groups_id['\"]\s*:"),
        "CRITICAL BIAS TRAP: Odoo 18+ normalized the res.users groups relation to 'group_ids'.",
    ),
    (
        r"\.py$",
        re.compile(r"^\s*_sql_constraints\s*="),
        "CRITICAL DEPRECATION: Use 'models.Constraint' class attributes instead.",
    ),
    (
        r"\.py$",
        re.compile(r"\bget_module_resource\b"),
        "CRITICAL DEPRECATION: 'get_module_resource' was removed in Odoo 19. Use 'odoo.tools.file_open'.",
    ),
    (
        r"\.py$",
        re.compile(r"\bget_resource_path\b"),
        "CRITICAL DEPRECATION: 'get_resource_path' was removed in Odoo 19. Use 'odoo.tools.misc.file_path'.",
    ),
    (
        r"\.py$",
        re.compile(r"@(?:tools\.)?ormcache"),
        "CRITICAL ARCHITECTURE: Cannot use @ormcache anywhere. Use @distributed_cache from distributed_redis_cache instead.",
    ),
    (
        r"^(?!.*daemon_key_manager/).*\.(py|js|xml|csv)$",
        re.compile(r"res\.users\.apikeys"),
        "CRITICAL SECURITY: Odoo native RPC bearer token allocation (res.users.apikeys) is forbidden. Use 'daemon_key_manager' instead.",
    ),
    (
        r"\.js$",
        re.compile(r"registry\.category\(\s*['\"](tours|web_tours)['\"]\s*\)"),
        "CRITICAL JS TOUR REGISTRATION: Odoo 19 UI tours MUST be registered under 'web_tour.tours', not 'tours' or 'web_tours'.",
    ),
    (
        r"\.js$",
        re.compile(r"isCheck\s*:\s*true"),
        "CRITICAL JS TOUR DEPRECATION: 'isCheck: true' is removed in Odoo 19. Use 'run: () => {}' instead.",
    ),
    (
        r"\.js$",
        re.compile(r"test\s*:\s*true"),
        "CRITICAL JS TOUR DEPRECATION: 'test: true' is removed in Odoo 19. Tours are discovered automatically.",
    ),
    (
        r"\.js$",
        re.compile(r"\bwillUnmount\b"),
        "CRITICAL OWL 2 DEPRECATION: 'willUnmount' is removed in OWL 2. Use 'onWillUnmount' from '@odoo/owl'.",
    ),
    (
        r"\.js$",
        re.compile(
            r"publicWidget\.registry|['\"]web\.public\.widget['\"]|@web/legacy/js/public/public_widget"
        ),
        "CRITICAL OWL ARCHITECTURE: Legacy publicWidget is deprecated in Odoo 19. You MUST use the modern Interaction pattern (@web/public/interaction) and mountComponent.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"\.o_form_readonly"),
        "FRAGILE TOUR TRIGGER: '.o_form_readonly' is frequently unreliable in Odoo 19 tours. Use standard buttons, '.o_form_button_create', or 'body' instead.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"\.o_notification_success"),
        "FRAGILE TOUR TRIGGER: '.o_notification_success' changed in Odoo 19. Use standard notification classes or avoid waiting on toasts.",
    ),
    (
        r"\.js$",
        re.compile(r"\.o_form_saved_indicator"),
        "CRITICAL JS TOUR DEPRECATION: '.o_form_saved_indicator' was removed in Odoo 19. Do not use it.",
    ),
    (
        r"\.js$",
        re.compile(r"[^\s/]\s*;\s*(?:import|export)\b"),
        "CRITICAL JS ASSET PARSER: 'import' and 'export' keywords MUST be at the start of a new line or preceded only by spaces. Inline imports after a semicolon (e.g., `let a=1; import X`) crash the Odoo 19 regex transpiler.",
    ),
    (
        r"\.js$",
        re.compile(r"export\s*\{[^\}]*(?://|/\*)[^\}]*\}", re.DOTALL),
        "CRITICAL JS ASSET PARSER: Inline comments inside an export object block (e.g., `export { a, // comment \\n b }`) break Odoo's module loader. Place comments outside the export block.",
    ),
    (
        r"\.js$",
        re.compile(r"import\s+.*?\s+from\s+['\"](?!\.|@)[^'\"]+/[^'\"]+['\"]"),
        "CRITICAL JS PATH AMBIGUITY: Imports containing a '/' that do not start with '.' (relative) or '@' (Odoo alias) confuse the asset parser. Odoo will attempt to resolve it as a physical file path and throw an 'Unmet Dependencies' error.",
    ),
    (
        r"\.js$",
        re.compile(
            r"^(?!\s*//|\s*/\*\*|\s*\*|\s*(?:import|export)\b)[^\n]*?(?:import|export)\s+.*?from\s+['\"][^'\"]+['\"]",
            re.MULTILINE,
        ),
        "CRITICAL JS ASSET PARSER: Do not embed `import ... from ...` strings inside inline multi-line variable strings. Odoo's regex heuristic will falsely trigger on it and corrupt the transpilation.",
    ),
    (
        r"\.js$",
        re.compile(r"\$\("),
        "jQuery ($) is forbidden. Use Vanilla JS or modern OWL components.",
    ),
    (
        r"\.js$",
        re.compile(r'useService\s*\(\s*["\']company["\']\s*\)'),
        "useService('company') is deprecated in modern Odoo frontends.",
    ),
    (
        r"\.js$",
        re.compile(r'useService\s*\(\s*["\']rpc["\']\s*\)'),
        "CRITICAL OWL DEPRECATION: The raw 'rpc' service is deprecated. Use 'useService(\"orm\")' instead, unless explicitly burning this rule for a non-ORM controller.",
    ),
    (
        r"\.(py|js)$",
        re.compile(
            r"['\"]state['\"]\s*,\s*['\"](=|in)['\"]\s*,\s*(?:\[\s*)?['\"](open|closed)['\"]"
        ),
        "CRITICAL DEPRECATION: survey.survey 'state' field was removed in Odoo 19. Use 'active' (Boolean).",
    ),
    (
        r"\.py$",
        re.compile(r"['\"]detailed_type['\"]\s*:"),
        "CRITICAL DEPRECATION: 'detailed_type' on product.template was reverted to 'type' in Odoo 19.",
    ),
    (
        r"\.py$",
        re.compile(r"\bwith_context\s*\(\s*allowed_company_ids\s*="),
        "CRITICAL MULTI-TENANT BYPASS: Manually injecting 'allowed_company_ids' via with_context is forbidden per ADR-0083. You MUST use the architecturally mandated '.with_company(company_id)' method.",
    ),
    (
        r"\.(py|js|xml)$",
        re.compile(
            r"['\"](account\.move|account\.payment|res\.partner\.bank|payment\.token|payment\.transaction)['\"]|\.bank_ids|\.payment_token_ids"
        ),
        "CRITICAL FINANCIAL EXPOSURE: Access to financial models or relational fields is forbidden without 'burn-ignore-financial' and an anchor.",
    ),
    (
        r"\.xml$",
        re.compile(r"\x3ctree\b"),
        "CRITICAL DEPRECATION: The \x3ctree\x3e tag is banned in Odoo 19. Use \x3clist\x3e instead.",
    ),
    (
        r"\.xml$",
        re.compile(
            r"hasclass\(['\"]card['\"]\)|hasclass\(['\"]field-.*['\"]\)|//label\[@for='.*'\]|//button\[@string='.*'\]"
        ),
        "FRAGILE XPATH: Targeting 'hasclass(\"card\")', 'hasclass(\"field-*\")', labels by 'for', or buttons by 'string' is banned. Target robust structural elements.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(
            r"trigger:\s*['\"`].*?(?:\.o_app|\.nav-link|\.o_menu_brand|h[1-6]:contains).*?['\"`]"
        ),
        "FRAGILE TOUR TRIGGER: Odoo 19 UI shifted. Do not use '.o_app', '.nav-link', '.o_menu_brand', or 'h1:contains' in tour triggers. Use structure-agnostic selectors like '[data-menu-xmlid=...]' or '*:contains'.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(
            r"trigger:\s*['\"`](?:.*[\s,>])?(?:select|option)(?:[\[:#.\s].*?)?['\"`]"
        ),
        "CRITICAL JS TOUR DEPRECATION: Native \x3cselect\x3e and \x3coption\x3e tags are removed from backend form views in Odoo 19. Target '.o_select_menu' and '.o_select_menu_item' instead.",
    ),
    (
        r"\.js$",
        re.compile(r"window\.location"),
        "CRITICAL TOUR NAVIGATION: 'window.location' is banned. Use 'document.location'.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"trigger:\s*['\"`].*?\bselect\b.*?['\"`]"),
        "FRAGILE TOUR TRIGGER: Native \x3cselect\x3e elements are deprecated in Odoo 19 form views. Use '.o_select_menu' and '.o_select_menu_item' instead.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"trigger:\s*['\"`].*?:contains.*?['\"`]"),
        "CRITICAL JS TOUR SYNTAX: Odoo 19 native triggers use querySelectorAll, which crashes instantly on jQuery's ':contains' pseudo-selector. Target elements by name, id, or structural classes instead.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"run:\s*['\"`]text\b"),
        "CRITICAL JS TOUR ACTION: 'text' is not a valid action in Odoo 19. Use 'edit' to simulate text input.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"base\.menu_custom"),
        "CRITICAL TOUR DEPRECATION: The Technical menu (base.menu_custom) is strictly hidden/removed in this environment. Do not target it in UI tours.",
    ),
    (
        r"\.py$",
        re.compile(r"env\[['\"]ir\.module\.module['\"]\]\.search\("),
        "CRITICAL FRAMEWORK ACL: Searching 'ir.module.module' directly fails without 'base.group_user'. You MUST inject the 'zero_sudo.odoo_facility_service_internal' context via .with_user().",
    ),
    (
        r"\.(py|js)$",
        re.compile(r"['\"]/web#.*?['\"]"),
        "CRITICAL ROUTING DEPRECATION: Hash-based routing (/web#...) is deprecated and forcefully redirected in Odoo 19. Use query parameters (/odoo?...) instead.",
    ),
    (
        r"\.(py|js)$",
        # This rule targets the deprecated backend web-client entrypoint
        # (bare /web or /web#..., forcefully redirected to /odoo in Odoo
        # 19). It must not flag Odoo's other, unrelated /web/* data and
        # asset routes -- those aren't part of that redirect and have no
        # /odoo equivalent to move to. image/session were missing from
        # this allowlist: both are real, standard Odoo routes (binary-field
        # image serving -- ham_init/tests/test_ham_init_tour.py's own
        # website.logo test hits /web/image/website/<id>/logo/...; session
        # auth API -- /web/session/get_session_info) confirmed as the only
        # actual repo-wide usages of either prefix, distinct from every
        # other /web/* string literal in the codebase. dataset:
        # /web/dataset/call_kw is Odoo 19 core's own real,
        # current JSON-RPC model-method-call route (odoo/addons/web/
        # controllers/dataset.py's own @http.route), unrelated to the bare
        # /web backend-UI-entrypoint redirect this rule exists to catch --
        # confirmed as the only real repo-wide usage of the /web/dataset
        # prefix, ham_base/tests/test_impersonate.py's own real RPC call.
        # content: /web/content is Odoo 19 core's own real,
        # current generic ir.attachment binary-serving route (odoo/addons/
        # web/controllers/binary.py's own @http.route, lines 63-67),
        # unrelated to the bare /web backend-UI-entrypoint redirect --
        # confirmed as the only real repo-wide usage of the /web/content
        # prefix, caching/static/src/sw/sw.js's own service-worker
        # fetch-interception passthrough.
        re.compile(r"['\"]/web/(?!login\b|signup\b|assets\b|static\b|tests\b|database\b|image\b|session\b|dataset\b|content\b)[^'\"]*['\"]"),
        "CRITICAL ROUTING DEPRECATION: /web is deprecated and forcefully redirected to /odoo in Odoo 19, losing the query parameters! Use /odoo instead.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"\.\.\.TourUtils\.safeSave\("),
        "CRITICAL JS TOUR MINIFIER CRASH: Do not use the ES6 spread operator (...) inside tour step arrays. Odoo's rjsmin minifier corrupts it and throws 'Unexpected token :'. Use .concat(TourUtils.safeSave()) instead.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"\.ui-menu-item\b"),
        "CRITICAL JS TOUR DEPRECATION: jQuery autocomplete (.ui-menu-item) is removed in Odoo 19. Target '.o-autocomplete--dropdown-item' or '.dropdown-item' instead, and ensure you use TourUtils.deterministicInput() instead of 'edit' to trigger the dropdown.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"trigger:\s*['\"`]\.o_form_button_save['\"`]"),
        "CRITICAL JS TOUR LATENCY: Raw triggers on the save button are banned. You MUST use '.concat(TourUtils.safeSave())' to ensure the DOM blur and RPC resolution complete safely before the test runner tears down the environment.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"trigger:\s*['\"`].*?\.o_notification(?:_manager)?.*?['\"`]"),
        "CRITICAL JS TOUR LATENCY: Native implicit waits for notifications are banned because they deadlock headless Chrome on timeout. You MUST use 'TourUtils.waitForElement(\".o_notification\")' or 'TourUtils.waitForText(\"Success\")' instead.",
    ),
    (
        r"tour.*\.js$|.*_tour\.js$",
        re.compile(r"trigger:\s*['\"`]body:not\(:has\(.*?\)['\"`]"),
        "CRITICAL JS TOUR LATENCY: Native implicit waits for DOM element absence are banned because they deadlock headless Chrome on timeout. You MUST use 'TourUtils.waitForAbsence(selector)' instead.",
    ),
    (
        r"test_.*\.py$",
        re.compile(r"class\s+[a-zA-Z0-9_]+\s*\((?:HttpCase|TransactionCase)\):"),
        "CRITICAL TEST ARCHITECTURE: Do not inherit directly from Odoo's native HttpCase or TransactionCase. You MUST inherit from HamsHttpCase or HamsTransactionCase to ensure the Process Reaper and latency safeguards are active.",
    ),
    (
        r"\.py$",
        re.compile(r"IS\s+NULL\s+AND\s+.*?IS\s+NULL", re.IGNORECASE),
        "CRITICAL SQL EFFICIENCY: Verbose NULL checks (e.g., A IS NULL AND B IS NULL) are forbidden. Use 'IS NOT DISTINCT FROM' for NULL-safe comparisons.",
    ),
    (
        r"\.py$",
        re.compile(r"SET\s+LOCAL\s+default_transaction_read_only", re.IGNORECASE),
        "CRITICAL SQL SECURITY: 'SET LOCAL default_transaction_read_only' is vulnerable to semicolon chaining if concatenated dynamically. Use 'SET TRANSACTION READ ONLY' instead.",
    ),
    (
        r"controllers/.*\.py$",
        re.compile(r"return\s+(?:request\.not_found\(\)|werkzeug\.exceptions\.[A-Za-z0-9_]+\()"),
        "CRITICAL EXCEPTIONS: HTTPExceptions (like request.not_found() or werkzeug.exceptions.*) MUST be raised, not returned.",
    ),
]

WARNING_RULES = [
    (
        r"\.py$",
        # Was `zipfile\.ZipFile|tarfile\.open`, which fired on *every*
        # construction of either object -- including write-mode archive
        # creation (no extraction, no risk at all) and read-only member
        # access via `.open()`/`.namelist()` (reads bytes into memory,
        # never writes an archive-member's internal path to disk, so no
        # symlink-slip risk either). The real risk is specifically
        # `.extractall()`/`.extract()`, which write archive-member paths
        # to the filesystem -- a false
        # positive seen in ham_relay_bridge/tests/
        # test_relay_source_publish_api.py's `zipfile.ZipFile(buf, "w")`
        # (a test fixture that only ever writes a zip, never extracts
        # one).
        re.compile(r"\.extractall\(|\.extract\("),
        "[%AUDIT] PATH TRAVERSAL / ARCHIVE EXTRACTION: Ensure zip/tar extraction includes a check for symlink bits (e.g., `external_attr`) to prevent slip attacks.",
    ),
]
MULTILINE_WARNING_RULES = []
EXEMPTIONS = {}
REQUIRE_TEST_VERIFICATION = []
FOUND_TEST_CONTENTS = {}
FOUND_TOURS = []
FOUND_MANIFESTS = {}

# Multi-line anchors: the single-line `[@ANCHOR: name]`
# form (still fully supported, unchanged -- see ANCHOR_REGEX below) ties an
# anchor to whatever function happens to contain that one exact comment
# line. That's fine for a short test, but it can't express "this anchor
# covers this whole documented/tested body of code" the way a multi-line
# explanation or a multi-statement test sometimes needs -- and unlike the
# node.lineno/node.end_lineno fix applied to the bypass-declaration side
# (visit_Try etc., see that code's own comments), there's no AST node here
# to fall back on: an anchor comment on the test/documentation side isn't
# necessarily inside any single expression a checker already has a handle
# on. `[@ANCHOR-BEGIN: name]` / `[@ANCHOR-END: name]` is the explicit,
# human-placed equivalent -- immune to reformatting for the same reason
# BEGIN/END comments always are (a formatter never rewrites comment text
# or merges a standalone comment line into surrounding code), at the real,
# named cost of being uglier than a single tag. Both forms are recognized
# everywhere an anchor is searched for; a bare `[@ANCHOR: name]` remains
# valid and is not being deprecated.
ANCHOR_REGEX = re.compile(r"\[@ANCHOR:\s*([a-zA-Z0-9_]+)\s*\]")
ANCHOR_BEGIN_REGEX = re.compile(r"\[@ANCHOR-BEGIN:\s*([a-zA-Z0-9_]+)\s*\]")
ANCHOR_END_REGEX = re.compile(r"\[@ANCHOR-END:\s*([a-zA-Z0-9_]+)\s*\]")

# Bare-ignore bypass (documented by test_check_burn_list.py's own
# test_sudo_with_the_tag_but_not_one_of_the_four_allowed_shapes_is_still_exempt and
# test_an_unrelated_burn_ignore_tag_also_blanket_suppresses_an_unrelated_warning): TaintVisitor's
# own add_error()/add_warning() used to gate their generic bypass on a bare `"burn-ignore" in
# line` substring check. Every purpose-specific tag this file documents (burn-ignore-sudo,
# burn-ignore-introspection, burn-ignore-tour, burn-ignore-financial, ...) contains "burn-ignore"
# as its own literal prefix, so ANY sanctioned tag -- regardless of which single call site it was
# actually written to excuse -- silently suppressed EVERY OTHER finding on that same physical
# line too. Confirmed live: `os.system(cmd)  # burn-ignore-tour` (a tag whose own allow-list
# entry is exclusively about the XML UI-tour mandate) fully suppressed the unrelated "CRITICAL
# SECURITY: os.system is banned" shell-injection finding. This regex requires the tag to be
# genuinely bare (not immediately followed by a `-`) before the generic bypass fires -- a real
# purpose-specific tag like "burn-ignore-sudo" no longer satisfies it, so it can only excuse a
# finding whose own call site does its own separate, exact check for that specific tag (as the
# `.sudo()` and `hasattr()` checks already do) rather than being caught by this generic fallback
# at all. A genuinely bare `# burn-ignore` (no suffix) still works exactly as before -- no real
# usage of the bare form exists anywhere in either repo as of this writing (grepped), so this
# tightens closed a real hole without narrowing any actual sanctioned exception in use today.
_GENERIC_BURN_IGNORE_REGEX = re.compile(r"burn-ignore(?!-)")
_NOQA_REGEX = re.compile(r"\bnoqa\b", re.IGNORECASE)


def _find_anchor_line(content, anchor_name):
    """The line number where `[@ANCHOR: anchor_name]` or
    `[@ANCHOR-BEGIN: anchor_name]` first appears in `content`, or -1 if
    neither does. Used everywhere an anchor's own line is needed (e.g. to
    find its enclosing function) -- the BEGIN line is what "the anchor's
    line" means for a multi-line anchor, matching the existing single-line
    anchor's own semantics exactly (both mark where the anchor's scope
    starts; only the multi-line form also marks, separately, where it
    ends -- see anchor_covers() below for why END matters too).
    """
    for i, line_text in enumerate(content.splitlines(), 1):
        if ANCHOR_REGEX.search(line_text) and ANCHOR_REGEX.search(
            line_text
        ).group(1) == anchor_name:
            return i
        if ANCHOR_BEGIN_REGEX.search(line_text) and ANCHOR_BEGIN_REGEX.search(
            line_text
        ).group(1) == anchor_name:
            return i
    return -1


def _anchor_citation_present(content, anchor_name):
    """Whether `anchor_name` is cited anywhere in `content`, either as a
    single-line `[@ANCHOR: name]` or the BEGIN half of a multi-line pair --
    the orphan-bypass check's own "does this anchor exist anywhere in a
    test file" question, which doesn't care where the anchor's body ends.
    """
    return f"[@ANCHOR: {anchor_name}]" in content or f"[@ANCHOR-BEGIN: {anchor_name}]" in content


def check_anchor_pairing(content):
    """Every `[@ANCHOR-BEGIN: X]` needs exactly one `[@ANCHOR-END: X]`
    later in the same file, and vice versa -- an unpaired marker is a real
    authoring mistake (a forgotten END, a typo'd name, a copy-pasted BEGIN
    never closed), not a style nit, since a stray BEGIN with no END makes
    the anchor's own claimed scope silently unbounded rather than an error.
    Checked per-file, not per-anchor-name-globally: nothing requires a
    BEGIN/END pair to live in the same file as the code it documents, but
    a pair that spans files can't be validated as a real pairing at all
    (which file's copy of "the end" is authoritative?), so this only ever
    validates markers found together in one file, same as `_find_anchor_line`
    and `_anchor_citation_present` already only ever look within one file's
    own content.

    Returns a list of `"Line N: ..."` strings, matching `scan_file`'s own
    `errors_found` convention -- the caller appends these into the same
    list, so a pairing mistake counts toward the real pass/fail exit code
    like any other finding, not a side print nobody's told to check.
    """
    # False-positive class shared with the TransactionCase/hardcoded-/tmp/exec() rules
    # elsewhere in this file: this scan matches raw
    # line text, not AST, so a `[@ANCHOR-BEGIN: X]`-shaped example inside a docstring (explaining
    # the convention itself, e.g. this repo's own check_function_test_anchors.py) or a fixture
    # string testing THIS exact function's own detection logic (test_check_burn_list.py's own
    # test_scan_file_surfaces_an_orphaned_anchor_marker_as_a_real_error, whose whole point is to
    # prove an orphaned marker gets flagged) trips it exactly as readily as a real forgotten END
    # marker. Lines carrying `burn-ignore-anchor-example` are exempted per-line, tracked
    # separately so an exempted BEGIN doesn't still get silently paired against a real,
    # non-exempt END elsewhere in the same file.
    errors = []
    begins = {}
    for i, line_text in enumerate(content.splitlines(), 1):
        exempt = "burn-ignore-anchor-example" in line_text
        m = ANCHOR_BEGIN_REGEX.search(line_text)
        if m:
            name = m.group(1)
            if not exempt:
                if name in begins:
                    errors.append(
                        f"Line {i}: ORPHANED ANCHOR MARKER: [@ANCHOR-BEGIN: {name}] appears twice in "
                        f"this file (first at line {begins[name]}) with no [@ANCHOR-END: {name}] between them."
                    )
                begins[name] = i
        m = ANCHOR_END_REGEX.search(line_text)
        if m:
            name = m.group(1)
            if not exempt:
                if name not in begins:
                    errors.append(
                        f"Line {i}: ORPHANED ANCHOR MARKER: [@ANCHOR-END: {name}] has no preceding "
                        f"[@ANCHOR-BEGIN: {name}] in this file."
                    )
                else:
                    del begins[name]
    for name, line in begins.items():
        errors.append(
            f"Line {line}: ORPHANED ANCHOR MARKER: [@ANCHOR-BEGIN: {name}] has no [@ANCHOR-END: {name}] in this file."
        )
    return errors
# ir.actions.act_window records with no explicit view_id/view_ids: xml id ->
# {"file", "line"}. Cross-referenced at the end of main() against
# ACT_WINDOW_VIEW_REFS (the old-style satellite ir.actions.act_window.view
# pattern) before being reported -- see that check for why.
ACT_WINDOW_ACTIONS = {}
ACT_WINDOW_VIEW_REFS = set()


# -------------------------------------------------------------------------
# AST VULNERABILITY VISITOR (PYTHON)
# -------------------------------------------------------------------------


def _ancestors(tree, target):
    """Enclosing AST nodes of `target` (innermost first); [] if not found."""
    def walk(node, chain):
        if node is target:
            return chain
        for child in ast.iter_child_nodes(node):
            found = walk(child, [node] + chain)
            if found is not None:
                return found
        return None

    return walk(tree, []) or []


def check_ast_vulnerabilities(filepath, content, lines, is_odoo_module=False):
    errors = []
    warnings = []
    filename = os.path.basename(filepath)
    try:
        tree = ast.parse(content, filename=filepath)
    except SyntaxError as e:
        errors.append((e.lineno or 1, f"CRITICAL SYNTAX/INDENTATION ERROR: {e.msg}"))
        return errors, warnings

    # [@ANCHOR: check_burn_list:check_burn_list_taint_visitor_class]
    class TaintVisitor(ast.NodeVisitor):
        def __init__(self, filename, lines, is_odoo_module, filepath=""):
            self.errors = []
            self.warnings = []
            self.assignments = {}
            self.loop_depth = 0
            self.in_http_controller = False
            self.in_real_transaction_case = False
            # Narrower than in_real_transaction_case above (which also
            # covers HamsHttpCase/HttpCase, deliberately, for the
            # commit()/rollback() "TEST CURSOR CORRUPTION" check's own
            # purpose): true ONLY for a real RealTransactionCase subclass,
            # since HamsHttpCase/HttpCase tests do NOT have the
            # cross-connection stale-read problem
            # _check_real_transaction_case_stale_read() checks for --
            # confirmed directly by many passing HamsHttpCase
            # tests reading self.env[...] right after url_open() with no
            # commit() at all.
            self.in_strict_real_transaction_case = False
            self.filename = filename
            self.filepath = filepath
            self.lines = lines
            self.is_odoo_module = is_odoo_module
            self._assignment_stack = set()
            self.current_method = None
            self.current_decorators = []
            self.current_kwarg_name = None
            # One breadth-first walk of the whole tree for the four collections below (it was four
            # walks, about half of this checker's time); same nodes in the same order.
            _tree_nodes = list(ast.walk(tree))
            self.defined_functions = {
                n.name
                for n in _tree_nodes
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            # For _check_test_empty()'s own use: a name -> node lookup so a
            # test that only calls a LOCALLY-defined helper (a shared
            # multi-test setup/exercise function, a common and legitimate
            # DRY pattern) can be judged by whether that helper itself does
            # real work, instead of being flagged just because its one call
            # target happens to be defined in this same file. Last-definition
            # wins on a duplicate name (e.g. same method name in two
            # classes) -- a real, accepted imprecision, not just a
            # theoretical one: a call to a name that collides with an
            # unrelated same-named method/helper elsewhere in the file could
            # resolve to the WRONG node and inherit its "calls something
            # real" verdict. This can only produce a false NEGATIVE (an
            # actually-empty test judged non-empty because some unrelated
            # same-named function elsewhere does real work), never a new
            # false positive, so it's acceptable for a false-positive
            # reduction heuristic -- but it does mean this check is not a
            # sound proof that a passing test really exercises real logic.
            self.function_def_nodes_by_name = {
                n.name: n
                for n in _tree_nodes
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            }

            # Names bound to a RobotFileParser instance, so OUTBOUND FETCH can
            # match its `.read()` (where the fetch happens) rather than its
            # constructor (which is harmless, and which the correct
            # `.parse()`-on-a-safely-fetched-body pattern also uses). Both the
            # bare and the qualified spelling are collected -- real code in
            # this repo uses `urllib.robotparser.RobotFileParser()`, an
            # Attribute, which a Name-only match would miss entirely.
            self._robotfileparser_names = set()
            for n in _tree_nodes:
                if not isinstance(n, ast.Assign) or not isinstance(n.value, ast.Call):
                    continue
                called = n.value.func
                if getattr(called, "id", getattr(called, "attr", "")) != "RobotFileParser":
                    continue
                for target in n.targets:
                    if isinstance(target, ast.Name):
                        self._robotfileparser_names.add(target.id)

            # Names bound to a `requests.Session()`, for OUTBOUND FETCH: `session.get(url)` is exactly as unverifiable as
            # `requests.get(url)`, and the rule used to match only a receiver literally named `requests`, so the two real
            # Session users in module code (cloudflare_api's module-level `session`, json_rpc_client's `self.session`) went
            # unreported. Both a plain name and an attribute (`self.session = requests.Session()`) are collected.
            self._requests_session_names = set()
            for n in _tree_nodes:
                if not isinstance(n, ast.Assign) or not isinstance(n.value, ast.Call):
                    continue
                called = n.value.func
                if not (
                    (isinstance(called, ast.Attribute) and called.attr == "Session" and getattr(called.value, "id", "") == "requests")
                    or (isinstance(called, ast.Name) and called.id == "Session")
                ):
                    continue
                for target in n.targets:
                    if isinstance(target, ast.Name):
                        self._requests_session_names.add(target.id)
                    elif isinstance(target, ast.Attribute):
                        self._requests_session_names.add(target.attr)

            self.has_ham_base = False
            if self.filepath:
                current = os.path.abspath(self.filepath)
                if os.path.isfile(current):
                    current = os.path.dirname(current)
                while current and current != os.path.dirname(current):
                    if os.path.exists(
                        os.path.join(current, "ham_base", "__manifest__.py")
                    ):
                        self.has_ham_base = True
                        break
                    current = os.path.dirname(current)

        def node_span_text(self, node):
            """The joined text of every physical line `node` itself spans
            (`node.lineno` through `node.end_lineno`, both from Python's
            own AST -- available since 3.8, not re-derived here), for
            checkers that need to find an ignore-tag comment anywhere on
            a call/handler/statement that a formatter may have wrapped
            across multiple lines. Motivating case: reformatting long-line-wrapping a call
            like `self._get_service_uid(...)` moves its own trailing
            `# audit-ignore-service-uid-cursorless` comment onto the
            closing-paren line, while `node.lineno` (Python AST's own
            convention) stays pinned to the line the call *opens* on --
            a single-line `self.lines[node.lineno - 1]` check goes blind
            to a tag it used to see, a false positive on already-justified
            code, not a real new violation.

            Falls back to the single line at `node.lineno` when `node`
            has no `end_lineno` (only possible for a node type Python's
            parser doesn't attach one to -- not expected for anything
            this is actually called on, but a graceful floor rather than
            an IndexError if that assumption is ever wrong).
            """
            start = getattr(node, "lineno", None)
            if start is None or start > len(self.lines):
                return ""
            end = getattr(node, "end_lineno", start)
            end = min(end, len(self.lines))
            return "\n".join(self.lines[start - 1 : end])

        def add_error(self, lineno, msg):
            # See _GENERIC_BURN_IGNORE_REGEX's own module-level comment for why this is a
            # negative-lookahead regex and not a bare `"burn-ignore" in line` substring check --
            # the substring form let ANY sanctioned, purpose-specific tag (e.g.
            # burn-ignore-tour) suppress a completely unrelated finding (e.g. a CRITICAL
            # os.system() shell-injection error) on the same physical line, since every
            # purpose-specific tag contains "burn-ignore" as its own literal prefix.
            if lineno <= len(self.lines) and _GENERIC_BURN_IGNORE_REGEX.search(
                self.lines[lineno - 1]
            ):
                return
            # The OUTBOUND FETCH rule's own escape hatch, naming the trusted host (it was a warning until every existing
            # site was converted or justified; see _check_unguarded_outbound_fetch).
            if (
                lineno <= len(self.lines)
                and "audit-ignore-outbound-fetch" in self.lines[lineno - 1]
                and "OUTBOUND FETCH" in msg
            ):
                return
            self.errors.append((lineno, msg))

        def add_warning(self, lineno, msg):
            if lineno <= len(self.lines):
                line_content = self.lines[lineno - 1]
                if (
                    _GENERIC_BURN_IGNORE_REGEX.search(line_content)
                    or ("audit-ignore-mail" in line_content and "Mail Templates" in msg)
                    or (
                        "audit-ignore-search" in line_content
                        and "Data Integrity" in msg
                    )
                    or ("audit-ignore-i18n" in line_content and "I18N" in msg)
                    or ("audit-ignore-path" in line_content and "PATH TRAVERSAL" in msg)
                    or (
                        "audit-ignore-outbound-fetch" in line_content
                        and "OUTBOUND FETCH" in msg
                    )
                    or (
                        "audit-ignore-retry-method" in line_content
                        and "RETRY REPLAYS NON-IDEMPOTENT" in msg
                    )
                ):
                    return
            self.warnings.append((lineno, msg))

        def is_tainted_sql(self, node):
            """Recursively traces variables to detect if they contain f-strings or concatenation before being passed to cr.execute()"""
            if isinstance(node, ast.JoinedStr):
                return "f-string"
            if isinstance(node, ast.BinOp):
                if isinstance(node.op, ast.Mod):
                    return "percent interpolation"
                if isinstance(node.op, ast.Add):
                    return "string concatenation"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "format"
            ):
                is_safe_sql = (
                    isinstance(node.func.value, ast.Call)
                    and getattr(node.func.value.func, "attr", "") == "SQL"
                )
                if not is_safe_sql:
                    return ".format()"
            if isinstance(node, ast.Name):
                if node.id in self._assignment_stack:
                    return False
                if node.id in self.assignments:
                    self._assignment_stack.add(node.id)
                    res = self.is_tainted_sql(self.assignments[node.id])
                    self._assignment_stack.remove(node.id)
                    if res:
                        return f"variable '{node.id}' assigned via {res}"
            return False

        def is_untranslated_string(self, node):
            """Detects raw strings that are not wrapped in Odoo's _() translation function."""
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                val = node.value.strip()
                if (
                    len(val) < 5
                    or " " not in val
                    or val.upper().startswith(
                        ("SELECT ", "UPDATE ", "INSERT ", "DELETE ")
                    )
                ):
                    return False
                return True
            elif isinstance(node, ast.JoinedStr):
                return True
            elif isinstance(node, ast.BinOp) and isinstance(
                node.op, (ast.Mod, ast.Add)
            ):
                return self.is_untranslated_string(node.left)
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute) and node.func.attr == "format":
                    return self.is_untranslated_string(node.func.value)
                if isinstance(node.func, ast.Name) and node.func.id == "_":
                    return False
            return False

        def visit_Compare(self, node):
            if self.is_odoo_module:
                if len(node.ops) == 1 and isinstance(node.ops[0], ast.In):
                    comp = node.comparators[0]
                    if isinstance(comp, ast.Attribute) and comp.attr == "env":
                        if (
                            getattr(comp.value, "id", "") == "self"
                            or getattr(comp.value, "id", "") == "request"
                        ):
                            # burn-ignore-optional-oca-dep (documented at its
                            # own definition in GENERAL_ERROR_RULES's
                            # allow-list below) is "the one legitimate use of
                            # the soft-dependency check's target pattern":
                            # detecting whether OCA's storage_backend addon
                            # is installed, since it's genuinely optional and
                            # installed post-hoc by a script, not declared in
                            # __manifest__.py. This rule never actually
                            # checked line_content for it, so the tag was
                            # permanently inert. Confirmed live: hams_s3/
                            # models/res_config_settings.py's 3 sites and
                            # tests/test_res_config_settings.py's 2 sites all
                            # carry the tag and were still flagged.
                            #
                            # burn-ignore-optional-cross-repo-dep (own
                            # definition in the same allow-list) is a
                            # DIFFERENT, narrower legitimate case: an optional
                            # INTEGRATION with a module that lives in the
                            # OTHER hams_open/hams_com repo, where a real
                            # __manifest__.py 'depends' entry would force
                            # hams_open to no longer be installable/testable
                            # standalone without also checking out hams_com --
                            # not just "genuinely optional," but optional
                            # ACROSS A REPO BOUNDARY this codebase otherwise
                            # keeps clean. First used by pager_duty/models/
                            # pager_check.py's ham_dns integration.
                            line_content = (
                                self.lines[node.lineno - 1]
                                if node.lineno <= len(self.lines)
                                else ""
                            )
                            if (
                                "burn-ignore-optional-oca-dep" not in line_content
                                and "burn-ignore-optional-cross-repo-dep" not in line_content
                            ):
                                self.add_error(
                                    node.lineno,
                                    "CRITICAL ARCHITECTURE: Soft-dependency checking (`'model' in self.env`) is forbidden. You MUST explicitly declare dependencies in __manifest__.py.",
                                )
                    if (
                        isinstance(comp, ast.Attribute)
                        and comp.attr == "modules"
                        and getattr(comp.value, "id", "") == "sys"
                    ):
                        self.add_error(
                            node.lineno,
                            "CRITICAL ARCHITECTURE: Probing `sys.modules` for Odoo addons is forbidden (test evasion). Declare dependencies in __manifest__.py.",
                        )
            self.generic_visit(node)

        def visit_BinOp(self, node):
            if isinstance(node.op, ast.Add):

                def is_string_node(n):
                    if isinstance(n, ast.Constant) and isinstance(n.value, str):
                        return True
                    if isinstance(n, ast.JoinedStr):
                        return True
                    return False

                if is_string_node(node.left) and is_string_node(node.right):
                    self.add_error(
                        getattr(node, "lineno", 1),
                        "CRITICAL STRING CONCATENATION: Using '+' to concatenate two string literals is forbidden to prevent linter evasion.",
                    )
            self.generic_visit(node)

        def visit_With(self, node):
            if self.is_odoo_module:
                for item in node.items:
                    if isinstance(item.context_expr, ast.Call):
                        func_name = getattr(
                            item.context_expr.func,
                            "id",
                            getattr(item.context_expr.func, "attr", ""),
                        )
                        if func_name == "suppress":
                            self.add_error(
                                node.lineno,
                                "CRITICAL AI LAZINESS: contextlib.suppress() is strictly forbidden as it acts as a silent black hole for errors. Explicitly catch and log exceptions.",
                            )
                is_cursor = any(
                    isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute)
                    and item.context_expr.func.attr == "cursor"
                    for item in node.items
                )
                if is_cursor:
                    for child in ast.walk(node):
                        if (
                            isinstance(child, ast.Call)
                            and isinstance(child.func, ast.Attribute)
                            and child.func.attr in ("commit", "rollback")
                        ):
                            self.add_error(
                                child.lineno,
                                "CURSOR MISMANAGEMENT: Do not manually call commit() or rollback() inside a `with registry.cursor():` block.",
                            )

                for item in node.items:
                    if isinstance(item.context_expr, ast.Call) and getattr(
                        item.context_expr.func, "attr", ""
                    ) in ("assertRaises", "assertRaisesRegex"):
                        # False positive: this check's own message says
                        # "to trigger @api.constrains" -- it exists because @api.constrains
                        # validation can be deferred until flush, so ValidationError from a
                        # constrains method genuinely needs flush_all() to fire inside the
                        # assertRaises block. But the ORM's own permission checks (AccessError)
                        # raise synchronously, immediately, during create()/write() itself, with
                        # no dependency on flush timing at all -- flagging
                        # `assertRaises(AccessError): ...write(...)` here is a false positive.
                        # Only the exception class this rule's own docstring is actually about
                        # (ValidationError, what @api.constrains raises) needs this check.
                        asserted_exc = None
                        if item.context_expr.args:
                            first_arg = item.context_expr.args[0]
                            asserted_exc = getattr(
                                first_arg, "id", getattr(first_arg, "attr", None)
                            )
                        if asserted_exc == "ValidationError":
                            has_create_write = False
                            has_flush = False
                            for child in ast.walk(node):
                                if isinstance(child, ast.Call) and isinstance(
                                    child.func, ast.Attribute
                                ):
                                    if child.func.attr in ("create", "write"):
                                        has_create_write = True
                                    elif child.func.attr == "flush_all":
                                        has_flush = True
                            if has_create_write and not has_flush:
                                self.add_error(
                                    node.lineno,
                                    "[!] DIAGNOSTIC FOR AI: ORM create/write inside assertRaises requires self.env.flush_all() before the context manager exits to trigger @api.constrains.",
                                )

            self.generic_visit(node)

        def visit_Dict(self, node):
            keys_found = set()
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    keys_found.add(k.value)
                    if self.is_odoo_module:
                        if k.value in (
                            "error",
                            "success",
                            "warning",
                            "message",
                        ) and self.is_untranslated_string(v):
                            if not re.search(r".*_?api\.py$", self.filename):
                                self.add_warning(
                                    node.lineno,
                                    f"[%AUDIT] I18N: Untranslated string assigned to UI feedback dict key '{k.value}'.",
                                )
                        if k.value == "groups_id":
                            self.add_error(
                                node.lineno,
                                "[!] DIAGNOSTIC FOR AI: Odoo 18+ normalized the res.users groups relation to 'group_ids'.",
                            )
                        if k.value == "group_ids" and not self.filename.startswith(
                            "test_"
                        ):
                            self.add_error(
                                node.lineno,
                                "[!] DIAGNOSTIC FOR AI: Mutating 'group_ids' in Python is forbidden. Define privileges statically in XML/CSV.",
                            )
                    if self.filename == "__manifest__.py" and k.value == "assets":
                        if isinstance(v, ast.Dict):
                            for b_val in v.values:
                                if isinstance(b_val, ast.List):
                                    for elt in b_val.elts:
                                        if (
                                            isinstance(elt, ast.Constant)
                                            and isinstance(elt.value, str)
                                            and "*" in elt.value
                                        ):
                                            self.add_error(
                                                elt.lineno,
                                                "CRITICAL ASSET COMPILER CRASH: Glob patterns (*) are strictly forbidden in __manifest__.py asset lists. Odoo's asset compiler fails silently when matching directories. You MUST enumerate every file explicitly.",
                                            )
                    if self.filename == "__manifest__.py" and k.value == "license":
                        if isinstance(v, ast.Constant) and isinstance(v.value, str):
                            repo = _repo_of_path(self.filepath)
                            if repo == "hams_com" and v.value != "Other proprietary":
                                self.add_error(
                                    v.lineno,
                                    "CRITICAL LICENSING: All modules in hams_com MUST use the 'Other proprietary' license.",
                                )
                            elif repo in ("hams_open", "hams_shared") and v.value != "AGPL-3":
                                self.add_error(
                                    v.lineno,
                                    "CRITICAL LICENSING: All modules in hams_open and hams_shared MUST use the 'AGPL-3' license.",
                                )
            if (
                self.is_odoo_module
                and "owner_user_id" in keys_found
                and "user_websites_group_id" in keys_found
            ):
                self.add_error(
                    node.lineno,
                    "MUTUAL EXCLUSIVITY TRAP: Cannot assign both 'owner_user_id' and 'user_websites_group_id'.",
                )
            self.generic_visit(node)

        def visit_For(self, node):
            is_chunking_loop = False
            if (
                isinstance(node.iter, ast.Call)
                and getattr(node.iter.func, "id", "") == "range"
                and len(node.iter.args) == 3
            ):
                step_arg = node.iter.args[2]
                if isinstance(step_arg, ast.Name) and step_arg.id in (
                    "chunk_size",
                    "batch_size",
                ):
                    is_chunking_loop = True
            if not is_chunking_loop:
                self.loop_depth += 1
            self.generic_visit(node)
            if not is_chunking_loop:
                self.loop_depth -= 1

        def visit_ClassDef(self, node):
            if self.is_odoo_module:
                is_model = any(
                    getattr(base, "attr", "") in ("Model", "TransientModel", "AbstractModel")
                    for base in node.bases
                    if isinstance(base, ast.Attribute)
                )
                is_abstract_model = any(
                    getattr(base, "attr", "") == "AbstractModel"
                    for base in node.bases
                    if isinstance(base, ast.Attribute)
                )
                if is_model:
                    has_model_name = False
                    has_rname_lineno = None
                    has_name = False
                    name_value = None
                    inherit_values = []
                    for stmt in node.body:
                        if isinstance(stmt, ast.Assign):
                            for target in stmt.targets:
                                if isinstance(target, ast.Name):
                                    if target.id == "_name":
                                        has_model_name = True
                                        if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                                            name_value = stmt.value.value
                                    elif target.id == "_" + "rec_name":
                                        has_rname_lineno = stmt.lineno
                                    elif target.id == "name":
                                        has_name = True
                                    elif target.id == "_inherit":
                                        if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                                            inherit_values = [stmt.value.value]
                                        elif isinstance(stmt.value, (ast.List, ast.Tuple)):
                                            inherit_values = [
                                                elt.value
                                                for elt in stmt.value.elts
                                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                                            ]
                    if has_rname_lineno:
                        self.add_error(
                            has_rname_lineno,
                            "CRITICAL SCHEMA: The use of " + "'_" + "rec_name' is forbidden. Every model MUST have a textual 'name' field defined."
                        )
                    # False positive (user_websites_seo's own
                    # ResUsersSEO/BlogBlogSEO/BlogPostSEO/WebsitePageSEO/UserWebsitesGroupSEO,
                    # each `_name = X; _inherit = [X, some_mixin]`): this rule fires per-class,
                    # with no awareness that `_name == _inherit[0]` means the class is EXTENDING
                    # an already-existing model (Odoo core's own `res.users`/`blog.blog`/
                    # `blog.post`/`website.page`, or another module's own model), not defining a
                    # fresh one -- the `name` field was already required and defined at that
                    # model's ORIGINAL declaration site, so re-demanding it on every subsequent
                    # extension class is a false positive, not a real schema gap.
                    is_self_extension = bool(name_value) and name_value in inherit_values
                    # AbstractModel gets no database table at all (Odoo never
                    # sets _auto=True for it), so it never holds a directly
                    # displayed record of its own -- it's always combined,
                    # via _inherit, into a concrete Model/TransientModel that
                    # already supplies its own real 'name' field. Demanding
                    # one here too is a false positive: it appeared in
                    # user_websites_seo/models/seo_metadata_mixin.py's
                    # SEOMetadataMixin, an AbstractModel with no 'name' field
                    # of its own, always mixed into ResUsersSEO/BlogBlogSEO/
                    # etc., each of which already has one at its own
                    # (non-abstract) original model declaration.
                    if (
                        has_model_name
                        and not has_name
                        and not is_self_extension
                        and not is_abstract_model
                    ):
                        self.add_error(
                            node.lineno,
                            "CRITICAL SCHEMA: Every model MUST have a textual 'name' field defined. Relying on " + "'_" + "rec_name' or implicitly missing 'name' is forbidden."
                        )

            is_real_txn = any(
                getattr(base, "id", "") == "RealTransactionCase"
                or getattr(base, "attr", "") == "RealTransactionCase"
                or getattr(base, "id", "") in ("HamsHttpCase", "HttpCase")
                or getattr(base, "attr", "") in ("HamsHttpCase", "HttpCase")
                for base in node.bases
            )
            is_strict_real_txn = any(
                getattr(base, "id", "") == "RealTransactionCase"
                or getattr(base, "attr", "") == "RealTransactionCase"
                for base in node.bases
            )
            old_val = self.in_real_transaction_case
            old_strict_val = self.in_strict_real_transaction_case
            self.in_real_transaction_case = old_val or is_real_txn
            self.in_strict_real_transaction_case = old_strict_val or is_strict_real_txn
            self.generic_visit(node)
            self.in_real_transaction_case = old_val
            self.in_strict_real_transaction_case = old_strict_val

        def _node_calls_something_real(self, node, visited=None):
            """True if `node`'s body calls anything outside this file's own
            defined functions, OR calls a locally-defined helper that
            itself (recursively) does -- e.g. in
            ingest/test_forms_ingest_daemon.py, where four tests
            each call nothing but a single shared local helper
            (`_process_special_field_with_agent_result`) that itself drives
            the real target function under a real mock/tmp_path setup, a
            common and legitimate DRY pattern for a family of sibling
            tests -- but the original check only looked at the test's own
            immediate calls, so a test whose only call target happened to
            be defined in this same file was flagged as empty regardless
            of what that helper actually did. `visited` guards against
            infinite recursion on a self- or mutually-recursive helper.
            """
            if visited is None:
                visited = set()
            for child in ast.walk(node):
                if not isinstance(child, ast.Call):
                    continue
                callee_name = getattr(
                    child.func, "id", getattr(child.func, "attr", None)
                )
                if callee_name not in self.defined_functions:
                    return True
                if callee_name in visited:
                    continue
                helper_node = self.function_def_nodes_by_name.get(callee_name)
                if helper_node is not None and helper_node is not node:
                    visited.add(callee_name)
                    if self._node_calls_something_real(helper_node, visited):
                        return True
            return False

        def _check_test_empty(self, node):
            """Blocks dead-code testing evasion tactics."""
            if self.filename.startswith("test_") and node.name.startswith("test_"):
                calls_external = self._node_calls_something_real(node)
                if not calls_external:
                    self.add_error(
                        node.lineno,
                        f"[!] DIAGNOSTIC FOR AI: Empty test detected. Test '{node.name}' must actually execute target logic.",
                    )

                for i, stmt in enumerate(node.body):
                    if (
                        isinstance(
                            stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)
                        )
                        and i < len(node.body) - 1
                    ):
                        self.add_error(
                            stmt.lineno,
                            f"[!] DIAGNOSTIC FOR AI: AST Evasion Detected. Unreachable code detected after return/raise/break/continue in '{node.name}'. Tests must execute fully.",
                        )

        def _check_real_transaction_case_stale_read(self, node):
            """RealTransactionCase uses a real, separately-committing cursor
            (that's its whole point -- see its own docstring), unlike
            ordinary TransactionCase/HttpCase tests where Odoo's test
            framework shares one cursor between the test and any HTTP
            request it makes. A url_open()/make_jsonrpc_request() call in a
            RealTransactionCase test runs the actual route on ITS OWN
            connection; if that route creates/writes a record, this test's
            own self.env.cr won't see it until self.env.cr.commit() starts
            a fresh transaction. Reading such a record straight after the
            HTTP call (no intervening commit) either raises a real
            MissingError or, worse, silently reads stale data -- a real bug
            seen in ham_logbook/tests/test_adif_api.py.
            """
            if not (
                self.in_strict_real_transaction_case and node.name.startswith("test_")
            ):
                return

            events = []  # (lineno, "http" | "commit" | "read")
            for child in ast.walk(node):
                if not isinstance(child, ast.Call) or not isinstance(
                    child.func, ast.Attribute
                ):
                    continue
                attr = child.func.attr
                value = child.func.value
                if (
                    attr in ("url_open", "make_jsonrpc_request")
                    and getattr(value, "id", "") == "self"
                ):
                    events.append((child.lineno, "http"))
                elif (
                    attr in ("commit", "rollback")
                    and isinstance(value, ast.Attribute)
                    and value.attr == "cr"
                    and getattr(value.value, "id", getattr(value.value, "attr", ""))
                    == "env"
                ):
                    events.append((child.lineno, "commit"))
                elif (
                    attr in ("browse", "search", "search_read", "search_count", "read")
                    and isinstance(value, ast.Subscript)
                    and isinstance(value.value, ast.Attribute)
                    and value.value.attr == "env"
                    and getattr(value.value.value, "id", "") == "self"
                ):
                    events.append((child.lineno, "read"))

            events.sort(key=lambda e: e[0])
            # A read right after commit()-then-http() is actually SAFE and
            # must not be flagged: PostgreSQL's REPEATABLE READ (confirmed
            # in real_transaction.py's own teardown comment) only fixes a
            # snapshot at the FIRST statement of a NEW transaction. If the
            # cursor's own transaction was already closed by an earlier
            # commit() and nothing has queried it since, the read after the
            # http call is what opens the fresh transaction -- its snapshot
            # is taken at THAT moment, after the http call's own (separate
            # connection) commit already landed. Confirmed empirically,
            # on a real run: two previously-flagged instances
            # (ham_training test_api_exam_success, user_websites
            # TestLifecycleAndGroups test_03/test_07) both follow exactly
            # this commit-then-http-then-read shape and pass cleanly on a
            # real run -- they were false positives of the original,
            # cruder "any commit since the http call" check. The real risk
            # is only when a transaction is STILL OPEN (a query already ran
            # since the last commit) at the moment an http call lands --
            # that transaction's snapshot predates the http call and stays
            # stale for every read until the next commit.
            #
            # transaction_open defaults to True (not False): this AST walk
            # only sees one test method's own body, not setUp()'s -- if
            # setUp() left an uncommitted transaction open (e.g. its own
            # create() calls with no trailing commit()), that transaction
            # is still live when the test method starts. Only an explicit
            # commit() visible IN THIS METHOD can prove it's actually
            # closed; absent that, the conservative assumption is that it's
            # open, matching this check's original (still correct) test
            # case of a bare http-then-read with no commit anywhere.
            transaction_open = True
            snapshot_stale = False
            for lineno, kind in events:
                if kind == "commit":
                    transaction_open = False
                    snapshot_stale = False
                elif kind == "http":
                    if transaction_open:
                        snapshot_stale = True
                elif kind == "read":
                    if transaction_open and snapshot_stale:
                        self.add_error(
                            lineno,
                            "[!] DIAGNOSTIC FOR AI: RealTransactionCase read of "
                            "self.env[...] reuses a transaction that was already "
                            "open before an intervening url_open()/"
                            "make_jsonrpc_request() call -- that transaction's "
                            "REPEATABLE READ snapshot predates the HTTP call's own "
                            "commit on its separate connection, so this read won't "
                            "see it. Add self.env.cr.commit() right before this "
                            "read (see test_awards.py's own established pattern).",
                        )
                    transaction_open = True

        def visit_FunctionDef(self, node):
            if node.name.startswith("_patched_") or node.name.startswith("patched_"):
                if not node.args.vararg or not node.args.kwarg:
                    self.add_error(
                        node.lineno,
                        "[!] DIAGNOSTIC FOR AI: Monkey-patch wrapper functions MUST include *args and **kwargs to absorb unexpected framework arguments.",
                    )

            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                if not self.filename.startswith("test_"):
                    self.add_error(
                        node.lineno,
                        "[!] DIAGNOSTIC FOR AI: Empty functions using 'pass' are forbidden. Implement the logic or remove the method.",
                    )

            if self.is_odoo_module and node.name == "_auto_init":
                self.add_error(
                    node.lineno,
                    "CRITICAL DEPRECATION: Overriding '_auto_init' is discouraged in Odoo 19. Move custom SQL (extensions, indexes) to 'init(self)' instead."
                )

            is_controller = any(
                (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr == "route"
                )
                or (isinstance(dec, ast.Attribute) and dec.attr == "route")
                for dec in node.decorator_list
            )
            if self.is_odoo_module:
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Attribute)
                        and dec.attr == "returns"
                        and getattr(dec.value, "id", "") == "api"
                    ) or (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr == "returns"
                        and getattr(dec.func.value, "id", "") == "api"
                    ):
                        self.add_error(node.lineno, "@api.returns is deprecated.")

            self._check_test_empty(node)
            self._check_real_transaction_case_stale_read(node)

            old_assignments, old_http, old_method, old_decorators, old_kwarg = (
                self.assignments.copy(),
                self.in_http_controller,
                self.current_method,
                self.current_decorators,
                self.current_kwarg_name,
            )
            self.assignments, self.in_http_controller, self.current_method = (
                {},
                is_controller,
                node.name,
            )
            self.current_decorators = [
                (
                    dec.attr
                    if isinstance(dec, ast.Attribute)
                    else (
                        getattr(dec.func, "attr", "")
                        if hasattr(dec, "func")
                        else getattr(dec, "id", "")
                    )
                )
                for dec in node.decorator_list
            ]
            self.current_kwarg_name = node.args.kwarg.arg if node.args.kwarg else None

            self.generic_visit(node)

            (
                self.assignments,
                self.in_http_controller,
                self.current_method,
                self.current_decorators,
                self.current_kwarg_name,
            ) = (old_assignments, old_http, old_method, old_decorators, old_kwarg)

        def visit_Assign(self, node):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.assignments[target.id] = node.value
                elif self.is_odoo_module:
                    if (
                        isinstance(target, ast.Attribute)
                        and target.attr == "context"
                        and isinstance(target.value, ast.Attribute)
                        and target.value.attr == "env"
                        and getattr(target.value.value, "id", "") == "self"
                    ):
                        self.add_error(
                            node.lineno,
                            "Never modify `self.env.context` directly. Use `self.with_context()`.",
                        )
                    elif (
                        isinstance(target, ast.Name) and target.id == "_sql_constraints"
                    ):
                        self.add_error(
                            node.lineno,
                            "[!] DIAGNOSTIC FOR AI: Use 'models.Constraint' instead of '_sql_constraints'.",
                        )
                    elif (
                        isinstance(target, ast.Attribute)
                        and target.attr == "group_ids"
                        and not self.filename.startswith("test_")
                    ):
                        self.add_error(
                            node.lineno,
                            "[!] DIAGNOSTIC FOR AI: Mutating 'group_ids' in Python is forbidden. Define privileges statically in XML/CSV.",
                        )
                    elif isinstance(target, ast.Subscript) and getattr(
                        target, "slice", None
                    ):
                        slice_val = getattr(target.slice, "value", None)
                        if slice_val == "group_ids" and not self.filename.startswith(
                            "test_"
                        ):
                            self.add_error(
                                node.lineno,
                                "[!] DIAGNOSTIC FOR AI: Mutating 'group_ids' in Python is forbidden. Define privileges statically in XML/CSV.",
                            )
                        elif slice_val in (
                            "error",
                            "success",
                            "warning",
                            "message",
                        ) and self.is_untranslated_string(node.value):
                            self.add_warning(
                                node.lineno,
                                "[%AUDIT] I18N: Untranslated string assigned to dict key.",
                            )
            self.generic_visit(node)

        def visit_Import(self, node):

            if getattr(self, "current_method", None):
                self.add_error(
                    node.lineno,
                    "LOCAL IMPORT: Imports inside functions/methods are strictly forbidden.",
                )

            for alias in node.names:
                if alias.name == "pickle":
                    self.add_error(
                        node.lineno, "CRITICAL RCE: The pickle module is vulnerable."
                    )
                elif alias.name == "random":
                    line_content = self.node_span_text(node)
                    # `random` is genuinely insecure for anything
                    # security-sensitive (tokens, passwords, secrets) --
                    # this rule should keep flagging that. It's also the
                    # correct, standard tool for reproducible
                    # (`random.seed()`-driven) simulation/test/exam
                    # generation, a real, common, non-security use this
                    # blanket ban has no way to distinguish -- confirmed
                    # false-positive case: ingest/generate_practice_exam.py's
                    # `random.seed(args.seed)` for deterministic exam
                    # generation, which `secrets.SystemRandom` cannot do
                    # by design (it refuses to be seeded, on purpose).
                    if "audit-ignore-weak-random" not in line_content:
                        self.add_error(
                            node.lineno,
                            "WEAK CRYPTO: Do not use 'random'. If this is deliberately non-security use needing reproducible/seedable output (e.g. random.seed() for deterministic test/exam generation), add '# audit-ignore-weak-random' with a comment explaining why -- otherwise use 'secrets' instead.",
                        )
            self.generic_visit(node)

        def visit_Expr(self, node):
            if isinstance(node.value, ast.Constant) and node.value.value is Ellipsis:
                self.add_error(
                    node.lineno,
                    "CRITICAL AI LAZINESS: Elision (...) is strictly forbidden. Write complete code.",
                )
            self.generic_visit(node)

        def visit_Tuple(self, node):
            if len(node.elts) == 3:
                if (
                    isinstance(node.elts[0], ast.Constant)
                    and node.elts[0].value == "id"
                ):
                    if isinstance(node.elts[1], ast.Constant) and node.elts[
                        1
                    ].value in ("=", "in"):
                        if (
                            isinstance(node.elts[2], ast.Constant)
                            and type(node.elts[2].value) is int
                        ):
                            self.add_error(
                                node.lineno,
                                "CRITICAL AI LAZINESS: Hardcoded ID lookup ('id', '=', int). Use self.env.ref() or immutable string keys.",
                            )
                        elif isinstance(node.elts[2], ast.List):
                            if all(
                                isinstance(elt, ast.Constant) and type(elt.value) is int
                                for elt in node.elts[2].elts
                            ):
                                self.add_error(
                                    node.lineno,
                                    "CRITICAL AI LAZINESS: Hardcoded ID lookup ('id', 'in', [int, ...]). Use self.env.ref() or immutable string keys.",
                                )
            self.generic_visit(node)

        def visit_ExceptHandler(self, node):
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                self.add_error(
                    getattr(node, "lineno", 1),
                    "[!] DIAGNOSTIC FOR AI: Empty exception handlers using 'pass' are forbidden. Log the error or handle it.",
                )
            self.generic_visit(node)

        def visit_Try(self, node):
            if getattr(self, "has_ham_base", False):
                for child in ast.walk(node):
                    if (
                        isinstance(child, ast.Call)
                        and isinstance(getattr(child, "func", None), ast.Attribute)
                        and child.func.attr == "_get_service_uid"
                    ):
                        lineno = getattr(child, "lineno", node.lineno)
                        line_content = self.node_span_text(child)
                        if "audit-ignore-service-uid-cursorless" not in line_content:
                            self.add_error(
                                lineno,
                                "CRITICAL FAST FAIL: _get_service_uid MUST NOT be wrapped in a try/except block. It must fail fast if the service account is missing. If this call site is a response-middleware hook that may legitimately run on a cursor-less/database-free route, add '# audit-ignore-service-uid-cursorless' with a comment citing the evidence, plus a tracing anchor.",
                            )

            # A raw-SQL call to a Postgres procedure that can RAISE EXCEPTION, made inside a
            # try whose handler recovers, still poisons the transaction for whatever the SAME
            # transaction runs next unless the call sits inside `with <cursor>.savepoint():` --
            # zero_sudo/models/security_utils.py's own _get_service_uid() is the canonical
            # correctly-protected example this rule is modeled on. Deliberately scoped to the
            # zero_sudo_* procedures specifically (zero_sudo/data/postgres_procedures.xml is
            # the only place in either repo defining a Postgres function with RAISE EXCEPTION,
            # confirmed by grep, not assumed) rather than a generic "SELECT <anything>(" match
            # -- that broader shape also matches ordinary, never-raising built-in aggregates
            # (count(), sum(), ...), which a real full-codebase run against this rule showed
            # produces overwhelming false positives. Widen this list if a new raising-procedure
            # family is ever added elsewhere, with the same grep-first discipline. The match
            # requires "select" immediately before the identifier (the real call shape, e.g.
            # "SELECT zero_sudo_get_service_uid(%s)") rather than a bare `zero_sudo_\w+\(`
            # scan -- a real full-codebase run caught that looser version false-positiving on
            # zero_sudo/tests/test_facility.py's own "INSERT INTO zero_sudo_noisy_table
            # (name) VALUES (...)" (a plain scratch test table, not a procedure -- the "("
            # there opens an INSERT column list, not a function call). First: collect every
            # node covered by a savepoint `with` block inside this try, so a genuinely
            # protected call is never flagged.
            savepoint_protected_ids = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.With) and any(
                    isinstance(item.context_expr, ast.Call)
                    and isinstance(getattr(item.context_expr, "func", None), ast.Attribute)
                    and item.context_expr.func.attr == "savepoint"
                    for item in sub.items
                ):
                    for protected in ast.walk(sub):
                        savepoint_protected_ids.add(id(protected))
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Call)
                    and isinstance(getattr(child, "func", None), ast.Attribute)
                    and child.func.attr == "execute"
                    and getattr(
                        child.func.value, "attr", getattr(child.func.value, "id", "")
                    )
                    in ("cr", "_cr")
                    and id(child) not in savepoint_protected_ids
                    and child.args
                    and isinstance(child.args[0], ast.Constant)
                    and isinstance(child.args[0].value, str)
                    and re.search(
                        r"(?i)\bselect\s+zero_sudo_\w+\s*\(", child.args[0].value
                    )
                ):
                    lineno = getattr(child, "lineno", node.lineno)
                    line_content = self.node_span_text(child)
                    if "audit-ignore-sql-savepoint" not in line_content:
                        self.add_error(
                            lineno,
                            "CRITICAL RAW SQL WITHOUT SAVEPOINT: this cr.execute(...) calls what looks like a Postgres function that can RAISE EXCEPTION, inside a try block, without 'with <cursor>.savepoint():' around it. A caught exception here still poisons the whole transaction for whatever runs next in it -- see zero_sudo/models/security_utils.py's own _get_service_uid() for the correct pattern. If this call genuinely cannot raise (e.g. a plain, non-raising SELECT that only happens to match this heuristic), add '# audit-ignore-sql-savepoint' with a comment citing the evidence.",
                        )

            for handler in node.handlers:
                # Fast-fail policy: no exception handler may catch a failed import, anywhere
                # (modules, daemons, tests, tools, scripts). There is deliberately no exemption
                # marker and no excluded directory. A missing dependency must stop the program
                # with the interpreter's own ImportError; declare it in the manifest
                # `external_dependencies` / requirements file instead of falling back.
                handler_names = {
                    n.id if isinstance(n, ast.Name) else n.attr
                    for n in ast.walk(handler.type or ast.Constant(None))
                    if isinstance(n, (ast.Name, ast.Attribute))
                }
                if handler_names & {"ImportError", "ModuleNotFoundError"}:
                    # Not add_error(): its bare burn-ignore bypass would exempt a rule that has none.
                    self.errors.append(
                        (handler.lineno,
                        "CRITICAL FAST FAIL: Soft dependencies (try/except ImportError or ModuleNotFoundError) are forbidden, with no exemption anywhere. Programs, tests and tools must fast-fail on a missing dependency. If Odoo, use manifest external_dependencies; otherwise add it to the requirements file and import it at the top of the file.",
                    ))
                is_catch_all = handler.type is None or (
                    isinstance(handler.type, ast.Name)
                    and handler.type.id in ("Exception", "BaseException")
                )
                if is_catch_all:
                    handler_line = getattr(handler, "lineno", node.lineno)
                    line_content = self.node_span_text(handler)
                    if "audit-ignore-catch-all" not in line_content:
                        self.add_error(
                            handler_line,
                            "[!] DIAGNOSTIC FOR AI: Catch-all exceptions (bare, Exception, or BaseException) are forbidden. Target specific exceptions (e.g., KeyError, ValueError). BaseException also swallows KeyboardInterrupt/SystemExit/GeneratorExit, which must never be caught. Use # audit-ignore-catch-all ONLY where an operation must continue past failure.",
                        )
                    else:
                        has_logging = any(
                            isinstance(child, ast.Call)
                            and getattr(child.func, "attr", "")
                            in ("warning", "error", "critical", "exception", "info")
                            for child in ast.walk(handler)
                        )
                        # A handler that unconditionally re-raises (bare `raise`, or `raise
                        # NewError(...) from e`) never swallows the traceback -- it propagates
                        # to whatever caller-side logging already exists -- so it's exempt from
                        # the "must log" requirement below, which exists specifically to catch
                        # swallowed tracebacks. This is the standard "clean up on ANY exception
                        # (including KeyboardInterrupt/SystemExit), then re-raise" idiom (e.g.
                        # closing a file descriptor before propagating), not a silent failure.
                        has_reraise = any(
                            isinstance(child, ast.Raise) for child in ast.walk(handler)
                        )
                        if not has_logging and not has_reraise:
                            self.add_error(
                                handler_line,
                                "CRITICAL SILENT FAILURE: Even with audit-ignore-catch-all, the exception block must contain a logging call (or unconditionally re-raise) to prevent swallowed tracebacks.",
                            )
            self.generic_visit(node)

        def visit_ImportFrom(self, node):

            if getattr(self, "current_method", None):
                self.add_error(
                    node.lineno,
                    "LOCAL IMPORT: Imports inside functions/methods are strictly forbidden.",
                )

            if node.module == "pickle":
                self.add_error(
                    node.lineno, "CRITICAL RCE: The pickle module is vulnerable."
                )
            elif node.module == "random":
                line_content = self.node_span_text(node)
                if "audit-ignore-weak-random" not in line_content:
                    self.add_error(
                        node.lineno,
                        "WEAK CRYPTO: Do not use 'random'. If this is deliberately non-security use needing reproducible/seedable output (e.g. random.seed() for deterministic test/exam generation), add '# audit-ignore-weak-random' with a comment explaining why -- otherwise use 'secrets' instead.",
                    )
            elif (
                self.is_odoo_module
                and getattr(node, "module", "") == "odoo.modules"
                and any(alias.name == "get_module_resource" for alias in node.names)
            ):
                self.add_error(
                    node.lineno,
                    "CRITICAL DEPRECATION: 'get_module_resource' is removed.",
                )

            if any(alias.name == "SUPERUSER_ID" for alias in node.names):
                line_content = (
                    self.lines[node.lineno - 1]
                    if node.lineno <= len(self.lines)
                    else ""
                )
                if "burn-ignore-superuser-rejection-test" not in line_content:
                    self.add_error(
                        node.lineno,
                        "[!] DIAGNOSTIC FOR AI: `.sudo()` and `SUPERUSER_ID` are completely forbidden on this platform to prevent privilege escalation. Use the service account architecture (`with_user()`) instead.",
                    )

            self.generic_visit(node)

        def visit_Constant(self, node):
            if isinstance(node.value, str):
                if self.is_odoo_module:
                    if re.search(r" numbercall ", node.value):
                        self.add_error(
                            node.lineno,
                            "Remove 'numbercall'. Odoo 18+ crons run indefinitely.",
                        )
                    if (
                        node.value == "res.users.apikeys"
                        and "key_registry.py" not in self.filename
                    ):
                        self.add_error(
                            node.lineno,
                            "CRITICAL SECURITY: Odoo native RPC bearer token allocation (res.users.apikeys) is forbidden. Use 'daemon_key_manager'.",
                        )
            self.generic_visit(node)

        def visit_Name(self, node):
            if self.is_odoo_module:
                if node.id == "numbercall":
                    self.add_error(node.lineno, "Remove 'numbercall'.")
                elif node.id == "_sql_constraints":
                    self.add_error(
                        node.lineno,
                        "[!] DIAGNOSTIC FOR AI: Use 'models.Constraint' instead of '_sql_constraints'.",
                    )
                elif node.id == "SUPERUSER_ID":
                    line_content = (
                        self.lines[node.lineno - 1]
                        if node.lineno <= len(self.lines)
                        else ""
                    )
                    # A test proving a caller-supplied override_svc_uid
                    # parameter is now REJECTED (get_record_by_slug() and
                    # friends in edge_routing/tests/test_routing_mixin.py,
                    # the parameter itself was removed after an RPC
                    # privilege-escalation finding)
                    # legitimately passes the literal SUPERUSER_ID token as
                    # the value an attacker would have tried, inside
                    # assertRaises(TypeError) -- it never runs with elevated
                    # privilege, it proves the call now fails before it
                    # could. Narrowly tagged per call site, not a blanket
                    # exemption, since this check guards a real, otherwise
                    # unconditional privilege-escalation ban.
                    if "burn-ignore-superuser-rejection-test" not in line_content:
                        self.add_error(
                            node.lineno,
                            "[!] DIAGNOSTIC FOR AI: `.sudo()` and `SUPERUSER_ID` are completely forbidden on this platform to prevent privilege escalation. Use the service account architecture (`with_user()`) instead.",
                        )
            self.generic_visit(node)

        def visit_keyword(self, node):
            if node.arg == "shell" and getattr(node.value, "value", None) is True:
                self.add_error(
                    getattr(node, "lineno", 1),
                    "CRITICAL SHELL INJECTION: Avoid shell=True.",
                )
            if self.is_odoo_module:
                if node.arg == "numbercall":
                    self.add_error(getattr(node, "lineno", 1), "Remove 'numbercall'.")
                elif node.arg == "groups_id":
                    self.add_error(
                        getattr(node, "lineno", 1),
                        "[!] DIAGNOSTIC FOR AI: Do not use 'groups_id'. Odoo 19 requires 'group_ids'.",
                    )
                elif node.arg == "group_ids" and not self.filename.startswith("test_"):
                    self.add_error(
                        getattr(node, "lineno", 1),
                        "[!] DIAGNOSTIC FOR AI: Mutating 'group_ids' in Python is forbidden. Define privileges statically in XML/CSV.",
                    )
                elif node.arg in ("oldname", "select"):
                    self.add_error(
                        getattr(node, "lineno", 1),
                        f"CRITICAL DEPRECATION: '{node.arg}' is a legacy attribute.",
                    )
                elif (
                    node.arg == "type" and getattr(node.value, "value", None) == "json"
                ):
                    self.add_error(getattr(node, "lineno", 1), "Use type='jsonrpc'.")
                elif (
                    node.arg == "index" and getattr(node.value, "value", None) == "trgm"
                ):
                    self.add_error(getattr(node, "lineno", 1), "Use index='trigram'.")
                elif (
                    node.arg == "csrf"
                    and getattr(node.value, "value", None) in (False, 0)
                    and not re.search(r".*_?api\.py$", self.filename)
                ):
                    # False positive: this "is it an API" check was
                    # filename-only (must end in _api.py), never checking the same
                    # @http.route(...) call's own type= kwarg -- a real, correctly-
                    # authenticated (API-key, not cookie/session) type="jsonrpc" endpoint
                    # in a file with any other name (ham_relay_bridge/controllers/
                    # relay_repo_download.py, binary_download.py -- both real CI/updater
                    # JSON-RPC endpoints) got flagged anyway. csrf and type= are both
                    # keyword args of the same route() call, which can span several
                    # source lines -- checking a small window of nearby lines for the
                    # decorator's own type= value is simpler and safer here than
                    # restructuring this per-keyword visitor to track full call context.
                    window_start = max(0, getattr(node, "lineno", 1) - 6)
                    window_end = min(len(self.lines), getattr(node, "lineno", 1) + 5)
                    nearby = "\n".join(self.lines[window_start:window_end])
                    if not re.search(r"""type\s*=\s*['"](jsonrpc|json)['"]""", nearby):
                        self.add_error(
                            getattr(node, "lineno", 1),
                            "SECURITY ALERT: csrf=False found outside an API.",
                        )
                elif node.arg == "related" and getattr(
                    node.value, "value", ""
                ).endswith(".users"):
                    self.add_error(
                        getattr(node, "lineno", 1),
                        "Legacy security relation: Use 'user_ids'.",
                    )
            self.generic_visit(node)

        def visit_Attribute(self, node):
            if self.is_odoo_module:
                if (
                    node.attr == "su"
                    and isinstance(node.ctx, ast.Store)
                    # Tests build fake environments (a dict subclass with `.su`) that never reach the ORM.
                    and "/tests/" not in self.filepath.replace("\\", "/")
                ):
                    # `env.su = True` flips the shared Environment into superuser mode for every later caller.
                    self.add_error(
                        node.lineno,
                        "CRITICAL PRIVILEGE ESCALATION: Assigning to '.su' is strictly forbidden (Zero-Sudo evasion).",
                    )
                if node.attr == "sudo":
                    # Deliberately NOT `self.node_span_text(node)` here, unlike
                    # every other site that scans a statement's full span --
                    # `node` is the `Attribute` for `.sudo` alone (e.g. the
                    # `.sudo` in `record.sudo()._generate(vals)`), whose own
                    # `end_lineno` never extends into the outer `()._generate(
                    # vals)` call chain this check's own substring match
                    # (`"sudo()._generate("` etc.) actually needs to see --
                    # widening to `node.end_lineno` here would be a no-op,
                    # not a solution. A real solution needs the enclosing
                    # statement's own span, which this visitor doesn't
                    # currently track (no parent/statement stack exists to
                    # walk up to from here) -- left as single-line, a real,
                    # known, narrower version of the same reflow gap the
                    # other checks in this class no longer have.
                    line_content = (
                        self.lines[node.lineno - 1]
                        if node.lineno <= len(self.lines)
                        else ""
                    )
                    if not (
                        "# burn-ignore-sudo" in line_content  # fmt: skip
                        and (
                            "sudo()._generate(" in line_content
                            or ".sudo().unlink()" in line_content
                            or ".sudo().with_company(" in line_content
                            or ".sudo().create(" in line_content
                            # A test verifying a record's own real chatter
                            # state (message_ids) after some action already
                            # ran, against a recordset bound to a narrowly-
                            # scoped service account that deliberately lacks
                            # the Central Mail Service Group -- empirically
                            # confirmed necessary
                            # (ham_relay_bridge/tests/test_relay_node.py:
                            # removing .sudo() here made
                            # test_receive_telemetry_persists_and_tracks_operating_callsign
                            # and its _does_not_re_track_ sibling fail with a
                            # real AccessError on mail.message, not a false
                            # alarm). This bypasses ACL only to read back
                            # what the system under test already did, never
                            # to grant the service account itself broader
                            # access.
                            or ".sudo().message_ids" in line_content
                        )
                    ):
                        self.add_error(
                            node.lineno,
                            "[!] DIAGNOSTIC FOR AI: `.sudo()` is completely forbidden on this platform to prevent privilege escalation. Use the service account architecture (`with_user()`) instead.",
                        )
                if node.attr == "testing":
                    if (
                        isinstance(node.value, ast.Call)
                        and getattr(node.value.func, "attr", "") == "current_thread"
                    ):
                        self.add_error(
                            node.lineno,
                            "CRITICAL ARCHITECTURE: Probing `threading.current_thread().testing` is forbidden test evasion.",
                        )
                if getattr(node.value, "id", "") == "self":
                    if node.attr in ("_context", "_uid"):
                        self.add_error(
                            node.lineno, f"Use 'self.env.{node.attr.strip('_')}'."
                        )
                elif node.attr == "users" and getattr(
                    node.value, "id", getattr(node.value, "attr", "")
                ) in ("group", "groups", "_group_id"):
                    self.add_error(
                        node.lineno, "Legacy security relation: Use 'user_ids'."
                    )
            self.generic_visit(node)

        def _check_forbidden_functions(self, node):
            if not isinstance(node.func, ast.Name):
                return
            fid = node.func.id
            if fid == "hasattr":
                # Allow hasattr(super(), ...) for cooperative mixin architecture
                is_super = False
                if (
                    node.args
                    and isinstance(node.args[0], ast.Call)
                    and isinstance(node.args[0].func, ast.Name)
                    and node.args[0].func.id == "super"
                ):
                    is_super = True
                if not is_super:
                    line_content = self.node_span_text(node)
                    if "burn-ignore-introspection" not in line_content:
                        self.add_error(
                            node.lineno,
                            "CRITICAL AI LAZINESS: The use of hasattr() is strictly forbidden to prevent masking architectural type uncertainties.",
                        )
            elif fid == "hash":
                self.add_error(
                    node.lineno,
                    "CRITICAL NON-DETERMINISM: Python's native `hash()` is salted...",
                )
            elif fid == "eval":
                self.add_error(node.lineno, "CRITICAL RCE: Never use native eval()...")
            elif fid == "exec":
                # Narrow exemption, mirroring the hasattr()/super()
                # exemption immediately above: hams_shared/tools' own test suite has an
                # established, deliberate, and safe convention (test_run_linters.py,
                # test_fix_manifests.py, test_bulk_explanation_manager.py, each with its own
                # "real source, not user input" comment already in place) of regex-extracting a
                # REAL function's own source text from the file under test and exec()'ing it in
                # an isolated namespace, to unit-test a snippet that's otherwise entangled with
                # module-level side-effecting or environment-fragile code -- never external or
                # attacker-influenced input, always this exact repo's own already-committed
                # source. This is structurally the same trust boundary already accepted for
                # ast.literal_eval-based checks elsewhere in this file; exec() on a script's own
                # extracted source carries no more risk than importing the module directly would.
                # Confirmed live: without this exemption, this rule flagged all 3 of the above
                # files' own already-reviewed, already-comment-justified exec() calls.
                line_content = self.node_span_text(node)
                if "burn-ignore-exec-own-source" not in line_content:
                    self.add_error(
                        node.lineno,
                        "CRITICAL RCE: The use of exec() is strictly forbidden.",
                    )
            elif self.is_odoo_module:
                if fid == "get_module_resource":
                    self.add_error(
                        node.lineno,
                        "CRITICAL DEPRECATION: 'get_module_resource' was removed in Odoo 19. Use 'odoo.tools.file_open'.",
                    )
                elif fid == "_sign_token":
                    self.add_error(
                        node.lineno,
                        "Verify '_sign_token' is not called on models lacking an 'access_token' field...",
                    )
                elif fid == "clear_caches":
                    self.add_error(
                        node.lineno,
                        "ORM cache invalidation in Odoo 19+ MUST use targeted `.clear_cache(self)` or `self.env.registry.clear_cache()`.",
                    )
                elif fid == "_check_recursion":
                    self.add_error(
                        node.lineno, "Odoo 18+ Hierarchy: Use '_has_cycle()'..."
                    )
                elif fid == "getattr":
                    if (
                        len(node.args) >= 2
                        and getattr(node.args[1], "value", None) == "sudo"
                    ):
                        self.add_error(
                            node.lineno,
                            "[!] DIAGNOSTIC FOR AI: Obfuscated use of sudo via getattr() detected and blocked.",
                        )
                    if len(node.args) >= 3 or node.keywords:
                        line_content = self.node_span_text(node)
                        # Identity-gated, not tag-gated, and deliberately so: a
                        # `# burn-ignore-...` comment can be copy-pasted to any
                        # new 3-arg getattr() call with zero review friction,
                        # which is exactly the hole this rule exists to close.
                        # try_enable_line_buffering() in ingest/daemon_utils.py
                        # is the one, reviewed, tested, centralized location
                        # this codebase's stdlib-feature-detection pattern is
                        # allowed to live (see docs/proposals/
                        # LINTER_POLICY_REVISIT.md) -- exempted by matching
                        # this exact function's identity (file + name), which
                        # requires an actual code change to extend, not a
                        # comment anyone can add anywhere.
                        is_reviewed_stdlib_feature_check = (
                            self.filepath.replace("\\", "/").endswith("ingest/daemon_utils.py")
                            and self.current_method == "try_enable_line_buffering"
                        ) or (
                            # Same pattern, second reviewed home: response.geturl() isn't
                            # guaranteed on every urlopen()-like object (this module's own
                            # tests use plain io.BytesIO-based response doubles), not this
                            # codebase's own model/schema uncertainty.
                            self.filepath.replace("\\", "/").endswith(
                                "binary_downloader/models/binary_utils.py"
                            )
                            and self.current_method == "_safe_response_geturl"
                        )
                        if "burn-ignore-introspection" not in line_content and not is_reviewed_stdlib_feature_check:
                            self.add_error(
                                node.lineno,
                                "CRITICAL AI LAZINESS: 3-argument getattr() is forbidden to prevent silently defaulting on missing schema attributes. Access fields directly to ensure the schema contract is enforced.",
                            )
                elif (
                    fid == "setattr"
                    and len(node.args) >= 2
                    and getattr(node.args[1], "value", None) == "group_ids"
                    and not self.filename.startswith("test_")
                ):
                    self.add_error(
                        node.lineno,
                        "[!] DIAGNOSTIC FOR AI: Mutating 'group_ids' via setattr is forbidden. Define privileges statically.",
                    )

        def _check_i18n_messages(self, node, func_name):
            if re.search(r".*_?api\.py$", self.filename) or not self.is_odoo_module:
                return
            if func_name in ("UserError", "AccessError", "ValidationError"):
                if node.args and self.is_untranslated_string(node.args[0]):
                    self.add_warning(
                        node.lineno,
                        f"[%AUDIT] I18N: User-facing exception message in '{func_name}' should be wrapped in _() for translation.",
                    )
            elif func_name in ("message_post", "message_subscribe"):
                for kw in node.keywords:
                    if kw.arg in ("body", "subject") and self.is_untranslated_string(
                        kw.value
                    ):
                        self.add_warning(
                            node.lineno,
                            f"[%AUDIT] I18N: User-facing chatter '{kw.arg}' in {func_name} should be wrapped in _() for translation.",
                        )

        def _check_forbidden_attributes(self, node, attr):
            is_cr_execute = False
            if (
                attr == "execute"
                and getattr(node.func.value, "attr", getattr(node.func.value, "id", ""))
                # SQL-injection false negative: this used to require the exact
                # attribute/variable name "cr", missing the identical, still-valid, still-idiomatic Odoo cursor alias
                # `self._cr` (BaseModel's own underlying cursor attribute, predating the
                # newer `self.env.cr` spelling but never removed) -- `self._cr.execute(f"...
                # {name} ...")` is exactly the same SQLi-shaped call this rule exists to catch,
                # via `is_tainted_sql()`, and was silently invisible to it. Confirmed via a real
                # repro: an f-string interpolated straight into `self._cr.execute(...)` produced
                # zero findings when only "cr" was matched.
                in ("cr", "_cr")
            ):
                is_cr_execute = True

            if attr == "system" and getattr(node.func.value, "id", "") == "os":
                self.add_error(
                    node.lineno,
                    "CRITICAL SECURITY: 'os.system' is banned due to shell injection vulnerabilities. Use 'subprocess.run' with array arguments.",
                )
            if (
                attr in ("loads", "dumps")
                and getattr(node.func.value, "id", "") == "pickle"
            ):
                self.add_error(
                    node.lineno, "CRITICAL RCE: The pickle module is vulnerable."
                )
            elif (
                attr in ("md5", "sha1")
                and getattr(node.func.value, "id", "") == "hashlib"
            ):
                # Narrow exemption: this rule's own concern is a security
                # token WE choose to generate with a broken hash -- it doesn't apply to
                # faithfully reproducing an EXISTING external protocol's own, already-fixed,
                # unchangeable hash algorithm for interop/testing. First used by
                # test_rmsgw_protocol.py's sgl_challenge_response(), a Python port of real
                # rmsgw's own lib/sglchallenge.c sgl_challenge_response()/ChallengedPassword():
                # Winlink's real "Secure Gateway Login" challenge-response scheme is
                # MD5(challenge + password + salt), not a choice this codebase makes -- using
                # sha256 instead would make the test unable to interoperate with the real,
                # unmodified rmsgw binary it exists to exercise.
                line_content = self.node_span_text(node)
                if "burn-ignore-legacy-protocol-hash" not in line_content:
                    self.add_error(node.lineno, "WEAK CRYPTO: MD5/SHA1 broken.")
            elif (
                attr in ("choice", "randint", "random")
                and getattr(node.func.value, "id", "") == "random"
            ):
                self.add_error(node.lineno, "WEAK CRYPTO: Do not use 'random'.")

            if self.is_odoo_module:
                if attr == "send_mail":
                    self.add_warning(
                        node.lineno, "[%AUDIT] Mail Templates: Verify model_id matches."
                    )
                elif attr == "_sign_token":
                    self.add_error(node.lineno, "Verify '_sign_token' context...")
                elif attr == "clear_caches":
                    self.add_error(
                        node.lineno,
                        "CRITICAL DEPRECATION: `clear_caches()` is removed. Use `self.method.clear_cache(self)` or `self.env.registry.clear_cache()`.",
                    )
                elif (
                    attr in ("search", "create", "browse")
                    and getattr(node.func.value, "id", "") == "self"
                    and "model" not in self.current_decorators
                    # False positive: `self.browse()` with NO arguments
                    # always returns an empty recordset of self's own model -- by definition,
                    # not ambiguously. This is the standard idiom for "start an empty recordset
                    # of my own model to accumulate into" (Odoo core does this constantly), with
                    # none of the "self already held real records of a possibly-different
                    # context" concern a bare `self.browse(some_id)` or `self.search(domain)`
                    # can raise.
                    and not (attr == "browse" and not node.args and not node.keywords)
                ):
                    # False positive: inside an @api.model method, `self`
                    # is always the model's own empty recordset -- `self.search(...)` there is
                    # the standard, idiomatic Odoo pattern (Odoo core itself does this
                    # constantly), not an ambiguous call discarding some other recordset's real
                    # content the way it would be in a plain instance method.
                    self.add_error(
                        node.lineno,
                        "Ambiguous ORM call: Use `self.env['your.model']...`",
                    )
                elif attr in ("with_user", "with_context"):
                    if attr == "with_user" and (node.args or node.keywords):
                        arg0 = node.args[0] if node.args else node.keywords[0].value
                        # `with_user(user=1)` is the same call as `with_user(1)`; uid 2 is base.user_admin, a
                        # group_system user, and `ref('base.user_admin').id` reaches it through an xmlid; tests
                        # may still impersonate the administrator, like the ref() form below.
                        in_tests = "/tests/" in self.filepath.replace("\\", "/")
                        if (
                            not in_tests
                            and (
                                (isinstance(arg0, ast.Constant) and arg0.value == 2)
                                or (
                                    isinstance(arg0, ast.Attribute)
                                    and arg0.attr == "id"
                                    and isinstance(arg0.value, ast.Call)
                                    and isinstance(arg0.value.func, ast.Attribute)
                                    and arg0.value.func.attr == "ref"
                                    and arg0.value.args
                                    and isinstance(arg0.value.args[0], ast.Constant)
                                    and arg0.value.args[0].value in ("base.user_admin", "base.user_root")
                                )
                            )
                        ):
                            self.add_error(
                                node.lineno,
                                "CRITICAL ZERO-SUDO VIOLATION: Using .with_user() on the administrator (uid 2 or base.user_admin/base.user_root .id) runs module code as the administrator. Resolve a designated service account with zero_sudo.security.utils._get_service_uid() instead.",
                            )
                        if isinstance(arg0, ast.Constant) and arg0.value == 1:
                            self.add_error(
                                node.lineno,
                                "CRITICAL ZERO-SUDO VIOLATION: Using .with_user(1) is a sudo bypass cheat. Query for a designated service account ID instead.",
                            )
                        elif (
                            getattr(arg0, "id", "") == "SUPERUSER_ID"
                            or getattr(arg0, "attr", "") == "SUPERUSER_ID"
                        ):
                            self.add_error(
                                node.lineno,
                                "CRITICAL ZERO-SUDO VIOLATION: Using .with_user(SUPERUSER_ID) is a sudo bypass cheat. Query for a designated service account ID instead.",
                            )
                        elif (
                            isinstance(arg0, ast.Call)
                            and isinstance(arg0.func, ast.Attribute)
                            and arg0.func.attr == "ref"
                            and arg0.args
                            and isinstance(arg0.args[0], ast.Constant)
                            and arg0.args[0].value in ("base.user_admin", "base.user_root")
                            and "/tests/" not in self.filepath.replace("\\", "/")
                        ):
                            # Seen in pager_duty's post_init_hook
                            # registered its daemon key as base.user_admin,
                            # which the with_user(1)/SUPERUSER_ID checks above
                            # never saw because the admin is reached through
                            # an xmlid. Module code acts as a narrowly scoped
                            # service account; tests may still impersonate
                            # the administrator to exercise admin paths.
                            self.add_error(
                                node.lineno,
                                f"CRITICAL ZERO-SUDO VIOLATION: Using .with_user(env.ref('{arg0.args[0].value}')) runs module code as the administrator. Resolve a designated service account with zero_sudo.security.utils._get_service_uid() instead.",
                            )
                    caller = node.func.value
                    if isinstance(caller, ast.Name) and caller.id == "env":
                        self.add_error(
                            node.lineno,
                            f"CRITICAL ORM ERROR: Cannot call `.{attr}()` directly on the Environment object. Call it on a RecordSet (e.g., `env['model'].{attr}(...)`).",
                        )
                    elif (
                        isinstance(caller, ast.Attribute)
                        and caller.attr == "env"
                        and getattr(caller.value, "id", "") == "self"
                    ):
                        self.add_error(
                            node.lineno,
                            f"CRITICAL ORM ERROR: Cannot call `.{attr}()` directly on the Environment object. Call it on a RecordSet (e.g., `self.env['model'].{attr}(...)`).",
                        )
                elif attr == "_check_recursion":
                    self.add_error(
                        node.lineno, "Odoo 18+ Hierarchy: Use '_has_cycle()'..."
                    )
                elif attr in ("message_post", "message_subscribe") and (
                    "res.users"
                    in (
                        ast.unparse(node.func.value).strip()
                        if hasattr(ast, "unparse")
                        else ""
                    )
                    or str(getattr(node.func.value, "attr", "")) in ("user_id", "user")
                ):
                    self.add_error(
                        node.lineno,
                        "Messaging & Followers: Do not call on res.users directly.",
                    )
                elif (
                    attr == "ref"
                    and len(node.args) == 1
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == "base.group_user"
                ):
                    # Only a real grant -- the ref's .id chained directly
                    # onto this call, e.g.
                    # self.env.ref("base.group_user").id, the shape every
                    # real group_ids/groups_id grant in this codebase uses
                    # -- is what this rule exists to catch. A bare
                    # reference used only to read/compare the group
                    # record itself (no .id access) isn't a grant.
                    # Confirmed false positive via two real examples:
                    # backup_management/tests/test_tdd_batch2.py's
                    # test_service_account_no_base_user_group assigns the
                    # ref() result to a plain variable then asserts
                    # absence with assertNotIn -- nearby "group_ids" text
                    # (the field being read, not written) made an earlier,
                    # looser same-line-text version of this check
                    # misfire. Likewise a bare
                    # self.assertIn(self.env.ref("base.group_user"),
                    # rule.groups) reads an ir.rule's groups field, grants
                    # nothing.
                    line = self.lines[node.lineno - 1]
                    after_call = line[node.end_col_offset:]
                    is_grant = after_call.startswith(".id")
                    if not is_grant:
                        # Real evasion, not hypothetical: `.id` doesn't
                        # have to chain directly onto the ref() call to
                        # produce a real grant --
                        #   g = self.env.ref("base.group_user")
                        #   user.write({"group_ids": [(4, g.id)]})
                        # stores the ref() result in a variable first,
                        # which the same-line check above can't see at
                        # all. If this line is a simple assignment of the
                        # ref() call to a name, check whether that name's
                        # `.id` is read anywhere else in the file -- a
                        # real, if approximate (whole-file, not scope-
                        # aware), close of that gap. A false positive here
                        # (the name coincidentally reused for something
                        # else entirely, unrelated to this ref()) is
                        # possible but rare and easy to retag with an
                        # explicit different variable name; a silent false
                        # negative on a real grant is the worse failure
                        # mode for a security-boundary rule.
                        assign_match = re.match(
                            r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line
                        )
                        if assign_match:
                            var_name = assign_match.group(1)
                            id_pattern = re.compile(
                                r"\b" + re.escape(var_name) + r"\.id\b"
                            )
                            is_grant = any(
                                id_pattern.search(other_line)
                                for i, other_line in enumerate(self.lines)
                                if i != node.lineno - 1
                            )
                    if is_grant and not ("odoo_facility_service" in self.filename):
                        self.add_warning(
                            node.lineno,
                            "[%AUDIT] DOMAIN SANDBOX: Do not grant base.group_user (Internal User) in tests or logic. Only odoo_facility_service_internal may hold this.",
                        )
                elif (
                    attr == "sleep"
                    and getattr(node.func.value, "id", "") == "time"
                    and not any(
                        "audit-ignore-sleep" in self.lines[ln - 1]
                        for ln in range(
                            node.lineno,
                            min(getattr(node, "end_lineno", node.lineno), len(self.lines)) + 1,
                        )
                    )
                ):
                    if not any(
                        x in getattr(self, "filepath", self.filename).replace("\\", "/")
                        for x in ("tools/", "daemon/", "daemons/", "tests/")
                    ):
                        self.add_warning(
                            node.lineno,
                            "[%AUDIT] THREAD BLOCKING: 'time.sleep()' halts the worker...",
                        )
                elif (
                    attr == "Thread"
                    and getattr(node.func.value, "id", "") == "threading"
                ):
                    if not (
                        node.lineno <= len(self.lines)
                        and (
                            "burn-ignore-test-daemon-thread"
                            in self.lines[node.lineno - 1]
                            or "burn-ignore-bounded-daemon-thread"
                            in self.lines[node.lineno - 1]
                        )
                    ):
                        self.add_error(
                            node.lineno, "CRITICAL DOS VECTOR: Unbounded Thread."
                        )

            if self.in_http_controller and self.is_odoo_module:
                if (
                    attr == "website"
                    and getattr(node.func.value, "id", "") == "request"
                ):
                    self.add_warning(
                        node.lineno,
                        "[%AUDIT] MULTI-TENANT ISOLATION: When extracting 'request.website', ensure you immediately extract its '.id' or fallback to 0 for distributed cache keys (ADR-0083).",
                    )

                if (
                    attr == "get"
                    and getattr(node.func.value, "id", "") == self.current_kwarg_name
                ):
                    self.add_warning(
                        node.lineno,
                        "[%AUDIT] CONTROLLER BINDING: Ensure explicit inputs.",
                    )
                elif attr in ("create", "write") and (
                    any(
                        getattr(arg, "id", "") in ("kwargs", "kw", "post")
                        for arg in node.args
                    )
                    or any(
                        getattr(kw.value, "id", "") in ("kwargs", "kw", "post")
                        for kw in node.keywords
                        if kw.arg is None
                    )
                ):
                    self.add_warning(
                        node.lineno,
                        "[%AUDIT] RPC MASS ASSIGNMENT: Never pass raw request payloads directly to create/write.",
                    )
            return is_cr_execute

        def _check_search_methods(self, node, attr):
            receiver_id = getattr(node.func.value, "id", "")
            if receiver_id == "re":
                return
            # A compiled regex object's own .search() (e.g. `_SCHEMA_SCRIPT_RE =
            # re.compile(...); _SCHEMA_SCRIPT_RE.search(text)`) is unrelated to
            # an Odoo recordset's .search() -- no 'limit' concept applies to it
            # at all. AST alone can't know the receiver's runtime type, so this
            # relies on the same _RE/_REGEX/_PATTERN naming convention this
            # linter file's own module-level compiled patterns already use
            # (e.g. REMOVED_COMMENT_RULE_REGEX above) -- a false positive
            # seen in
            # ics_forms/models/ics_form_handler.py's `_SCHEMA_SCRIPT_RE.search()`.
            if receiver_id.upper().endswith(("_RE", "_REGEX", "_PATTERN")):
                return
            if attr == "search":
                if not any(
                    kw.arg == "limit" for kw in node.keywords
                ) and not self.filename.startswith("test_"):
                    self.add_warning(
                        node.lineno,
                        "[%AUDIT] UNBOUNDED SEARCH: '.search()' called without 'limit'. If this model is multi-tenant, also ensure explicitly filtering by 'company_id' or False.",
                    )
                if any(kw.arg == "count" for kw in node.keywords):
                    self.add_error(
                        node.lineno,
                        "[!] DIAGNOSTIC FOR AI: Use `search_count(...)` instead of search with count=True.",
                    )

            val = node.func.value
            is_env_subscript = (
                isinstance(val, ast.Subscript)
                and getattr(val.value, "attr", getattr(val.value, "id", "")) == "env"
            )
            if is_env_subscript and (
                self.current_method in ("create", "write")
                or (self.current_method or "").startswith(("_check_", "_validate_"))
                or any(d in self.current_decorators for d in ("constrains", "onchange"))
            ):
                self.add_warning(
                    node.lineno,
                    f"[%AUDIT] Data Integrity: Direct `{attr}()` on env without `.with_user()` micro-privilege context.",
                )

        def _check_cr_execute(self, node, is_cr_execute):
            """Blocks dynamic SQL construction."""
            if is_cr_execute and node.args:
                taint_reason = self.is_tainted_sql(node.args[0])
                if taint_reason:
                    self.add_error(
                        node.lineno,
                        f"[!] DIAGNOSTIC FOR AI: SQLi Prevention. Query constructed via {taint_reason} passed to cr.execute(). Use parameterized queries or psycopg2.sql.",
                    )

        def visit_Subscript(self, node):
            if self.is_odoo_module:
                val = getattr(node.value, "id", getattr(node.value, "attr", ""))
                if (
                    val == "config"
                    and isinstance(node.slice, ast.Constant)
                    and node.slice.value in ("test_enable", "test_file")
                ):
                    self.add_error(
                        node.lineno,
                        "CRITICAL ARCHITECTURE: Probing `config['test_enable']` to evade execution is strictly forbidden.",
                    )
                if (
                    val == "config"
                    and isinstance(node.slice, ast.Constant)
                    and node.slice.value in _ODOO_LOADING_FLAGS
                    # A test may assert what these flags really are in its own process, which is
                    # how the distributed_redis_cache regression is reproduced without patching
                    # anything (tests/test_poll_gate.py). Asserting a premise is the opposite of
                    # gating behaviour on it.
                    and not self.filename.startswith("test_")
                ):
                    self.add_error(node.lineno, "CRITICAL ARCHITECTURE: Gating runtime behaviour on the loading flags (`init`/`update`/`stop_after_init`) is forbidden -- Odoo 19 never clears them once loading finishes, so a server started with `-u` keeps them set for its whole lifetime and the gated code never runs again. Ask `registry.ready` whether the registry is still loading instead.")
            self.generic_visit(node)

        _OUTBOUND_REQUESTS_VERBS = (
            "get",
            "post",
            "put",
            "patch",
            "delete",
            "head",
            "options",
            "request",
        )

        def _outbound_url_arg_is_literal(self, node):
            """True when the URL a fetch is aimed at is fixed in the source.

            The SSRF risk this rule exists for is a fetch aimed at a URL
            that some caller, record field or HTTP parameter supplies -- a
            private address (169.254.169.254, 127.0.0.1, an internal 10.x
            host) reached from a server with network standing the caller
            does not have. A URL written literally in the source is not
            that: it names a fixed vendor host the author chose (Stripe,
            Cloudflare), and no request can redirect it elsewhere.

            Three shapes count as fixed, and the second is the one worth
            explaining. An f-string is safe ONLY when its literal scheme +
            host prefix comes first, e.g. f"https://api.stripe.com/{path}"
            -- there the interpolation can only extend the path of a host
            the source already chose. f"{base}/charges" is NOT safe by this
            rule even though it looks similar: `base` decides the host, and
            this checker cannot see where `base` came from.
            """
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return "://" in node.value
            if isinstance(node, ast.JoinedStr):
                first = node.values[0] if node.values else None
                if (
                    isinstance(first, ast.Constant)
                    and isinstance(first.value, str)
                    and "://" in first.value
                ):
                    return True
                # An f-string LED BY an ALL_CAPS constant fixes the host just
                # as firmly as a literal prefix does, and this is the common
                # real shape: ham_relay_bridge's Cloudflare client writes
                # f"{CLOUDFLARE_API_BASE}{path}". The leading position is what
                # matters, exactly as for a literal -- a constant appearing
                # later (f"{base}{CLOUDFLARE_API_BASE}") does not fix the host.
                if isinstance(first, ast.FormattedValue):
                    inner = first.value
                    if isinstance(inner, ast.Name) and inner.id.isupper():
                        return True
                    if isinstance(inner, ast.Attribute) and inner.attr.isupper():
                        return True
                return False
            # A module-level constant, by this codebase's own ALL_CAPS
            # naming convention -- CLUBLOG_URL, CLOUDFLARE_API_BASE. Read
            # as a NAME, not resolved: a local variable deliberately named
            # in caps would pass. That is an accepted false negative for a
            # rule whose job is to find the obviously-tainted sites, not to
            # prove the safe ones safe.
            if isinstance(node, ast.Name):
                return node.id.isupper()
            if isinstance(node, ast.Attribute):
                return node.attr.isupper()
            # `"https://host" + path` fixes the host exactly as firmly as the
            # f-string spelling of the same thing, and for the same reason:
            # concatenation can only extend what the leading term already
            # decided. Recurses on the LEFT operand only -- the right one can
            # never move the host.
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                return self._outbound_url_arg_is_literal(node.left)
            return False

        def _outbound_url_arg_is_literal_following_assignments(self, node):
            """`_outbound_url_arg_is_literal`, plus one hop through a local name.

            Building the URL on its own line and passing the variable is the
            most common real spelling of a perfectly fixed URL -- both
            ham_training's Gemini calls do exactly that with a
            literal-prefixed f-string one line above. Judging the bare `url`
            Name alone reports them as unverifiable, which is a false positive
            that would be resolved by a suppression tag, and a rule resolved
            by tags rather than by reading the code is how a linter becomes
            noise.

            ONE hop, and deliberately no further: `self.assignments` is a
            file-wide, last-definition-wins map with no scope or flow
            awareness (see its own use elsewhere in this visitor), so chasing
            it transitively would start inventing conclusions. One hop covers
            the real shape and stops well short of that.
            """
            if self._outbound_url_arg_is_literal(node):
                return True
            if isinstance(node, ast.Name):
                assigned = self.assignments.get(node.id)
                if assigned is not None and self._outbound_url_arg_is_literal(assigned):
                    return True
            return False

        def _check_unguarded_outbound_fetch(self, node, func_name):
            """Outbound HTTP on a URL this checker cannot see the host of.

            Real bug shape, fixed three separate times before anything
            mechanical looked for a fourth: `ham_repeater_dir`'s
            `fetch_and_stage_repeaters_from_url` fetched a caller-supplied
            URL with `requests.get()` and read its robots.txt through
            `RobotFileParser.read()` (plain `urlopen` underneath), neither
            with any private-address check; the same shape had already been
            fixed in `binary_downloader` and in `pager_duty`
            (hams_open `c37ef63d`).

            The fix is `zero_sudo.daemon.ssrf_safe_fetch.urlopen_ssrf_safe`,
            which validates and PINS the connection to a safe address on
            every hop, including redirect targets, rather than trusting a
            second independently-timed DNS lookup.

            This is an ERROR. It started as a warning, and the reason
            was blast radius rather than severity: this is a repo-wide scan
            that halts a run on its first error, so an error-level rule
            landing on the ~33 existing call sites would have broken every
            session's pre-flight on this shared box until all of them were
            triaged. Every site has now been converted to urlopen_ssrf_safe or
            justified with an audit-ignore-outbound-fetch tag naming why the
            host is fixed, and the rule also sees requests.Session receivers.
            """
            # Module code only. A test may legitimately fetch its own local
            # mock server, and daemons/ and tools/ are outside the Odoo
            # security model this rule is about.
            if not self.is_odoo_module:
                return
            normalised = self.filepath.replace("\\", "/")
            if "/tests/" in normalised or "/tools/" in normalised:
                return

            url_arg = None
            matched = None

            if isinstance(node.func, ast.Attribute):
                receiver = getattr(node.func.value, "id", "")
                session_name = receiver or getattr(node.func.value, "attr", "")
                if (
                    receiver == "requests"
                    and node.func.attr in self._OUTBOUND_REQUESTS_VERBS
                ):
                    matched = f"requests.{node.func.attr}()"
                elif (
                    session_name in self._requests_session_names
                    and node.func.attr in self._OUTBOUND_REQUESTS_VERBS
                ):
                    matched = f"{session_name}.{node.func.attr}()"
                elif node.func.attr == "urlopen":
                    matched = "urlopen()"
                elif (
                    node.func.attr == "read"
                    and getattr(node.func.value, "id", "") in self._robotfileparser_names
                ):
                    # `.read()` is where RobotFileParser actually fetches, and
                    # it is the only part of it that is ever unsafe. An
                    # earlier draft flagged the CONSTRUCTOR instead, which
                    # was wrong in both directions against real code:
                    # ham_repeater_dir's own already-fixed
                    # ham_repeater_import_candidate.py builds a
                    # `RobotFileParser()` and feeds it `.parse()` on a body
                    # already fetched through `urlopen_ssrf_safe` -- the
                    # correct pattern, which the constructor rule would have
                    # demanded a suppression tag for -- while missing the
                    # unsafe form entirely whenever it is written qualified
                    # (`urllib.robotparser.RobotFileParser()`), an Attribute
                    # rather than a Name. Matching `.read()` on a tracked
                    # receiver name gets both cases right.
                    self.add_error(
                        node.lineno,
                        "OUTBOUND FETCH: RobotFileParser.read() fetches robots.txt "
                        "itself, with no private-address check and no SSRF-safe variant. "
                        "Fetch it through zero_sudo.daemon.ssrf_safe_fetch.urlopen_ssrf_safe "
                        "and hand the body to .parse() instead -- see "
                        "ham_repeater_dir/models/ham_repeater_import_candidate.py for the "
                        "worked form. If this URL genuinely cannot be attacker-influenced, "
                        "add '# audit-ignore-outbound-fetch' naming the trusted host.",
                    )
                    return
            elif isinstance(node.func, ast.Name):
                if node.func.id == "urlopen":
                    matched = "urlopen()"

            if not matched:
                return

            # requests.request() is request(method, url, ...) -- the URL is
            # its SECOND positional argument. Reading args[0] there examines
            # the HTTP METHOD string as though it were the URL, which can
            # never match the literal test (no "://" in "GET"), so every
            # requests.request() call was reported unverifiable regardless of
            # how firmly its URL was pinned. It failed safe, and it was still
            # wrong: ham_relay_bridge's Cloudflare client is exactly this
            # shape and could not have been cleared by any amount of care at
            # the call site.
            url_index = 1 if matched.endswith(".request()") else 0
            if len(node.args) > url_index:
                url_arg = node.args[url_index]
            else:
                for kw in node.keywords:
                    if kw.arg in ("url", "fullurl"):
                        url_arg = kw.value
                        break

            # No URL argument at all (e.g. a Request object built
            # elsewhere, or **kwargs): this checker cannot see the host, so
            # it is exactly the case the rule is for.
            if url_arg is not None and self._outbound_url_arg_is_literal_following_assignments(
                url_arg
            ):
                return

            self.add_error(
                node.lineno,
                f"OUTBOUND FETCH: {matched} on a URL this scan cannot see the host of "
                "-- an SSRF risk if any part of it comes from a caller, a record field or an "
                "HTTP parameter, since the server can reach private addresses the caller "
                "cannot. Use zero_sudo.daemon.ssrf_safe_fetch.urlopen_ssrf_safe, which "
                "validates and pins every hop including redirects. If the host is genuinely "
                "fixed and trusted, add '# audit-ignore-outbound-fetch' naming it.",
            )

        _NON_IDEMPOTENT_RETRY_METHODS = ("POST", "PATCH")

        @staticmethod
        def _retry_literal_elements(node):
            """The elements of a literal list/tuple/set, or None when `node` is not one."""
            if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                return node.elts
            return None

        def _retry_status_forcelist_has_5xx(self, node):
            """True only when a literal status_forcelist visibly contains a status >= 500.

            A name or an arbitrary call is not guessed at. `range(a, b)` with constant
            bounds is read, because `status_forcelist=range(500, 600)` is a common spelling.
            """
            elements = self._retry_literal_elements(node)
            if elements is not None:
                return any(
                    isinstance(e, ast.Constant)
                    and isinstance(e.value, int)
                    and not isinstance(e.value, bool)
                    and e.value >= 500
                    for e in elements
                )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "range"
                and 1 <= len(node.args) <= 2
                and all(
                    isinstance(a, ast.Constant) and isinstance(a.value, int)
                    for a in node.args
                )
            ):
                return node.args[-1].value > 500
            return False

        def _check_retry_replays_non_idempotent_methods(self, node, func_name):
            """Flag a urllib3 Retry that replays POST/PATCH when the server answers 5xx.

            Real bug, hams_open 76dc5784: cloudflare_api.py mounted
            Retry(status_forcelist=[..., 500, 502, ...], allowed_methods=[..., "POST", ...]).
            A 5xx that arrives after the server already applied a POST gets the same POST
            sent again, which created duplicate DNS records, firewall rules and tunnel routes.
            It reads as thoroughness, and urllib3's own default allowed_methods (which leaves
            POST out) has to be overridden to produce it.

            Flagged: an `allowed_methods` literal containing "POST" or "PATCH", or
            `allowed_methods=None` / an empty literal (urllib3 then retries EVERY method --
            `_is_method_retryable` returns True when allowed_methods is falsy), together with
            a literal `status_forcelist` holding a status >= 500. A name or call passed as
            allowed_methods is deliberately not flagged: the fixed Cloudflare code passes
            `sorted(IDEMPOTENT_METHODS)`, and guessing at names would be noise. Lowercase
            entries are not flagged either, because urllib3 compares `method.upper()` against
            the list, so "post" never matches anything.

            Only the class name `Retry` (bare or qualified) is matched; a subclass such as
            IdempotencyAwareRetry is exactly the recommended fix and is left alone.
            """
            if func_name != "Retry":
                return
            keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
            methods = keywords.get("allowed_methods", keywords.get("method_whitelist"))
            status = keywords.get("status_forcelist")
            if methods is None or status is None:
                return
            if not self._retry_status_forcelist_has_5xx(status):
                return

            if isinstance(methods, ast.Constant) and methods.value is None:
                replayed = "every method (allowed_methods=None)"
            else:
                elements = self._retry_literal_elements(methods)
                if elements is None:
                    return
                if not elements:
                    replayed = "every method (an empty allowed_methods)"
                else:
                    hits = [
                        e.value
                        for e in elements
                        if isinstance(e, ast.Constant)
                        and e.value in self._NON_IDEMPOTENT_RETRY_METHODS
                    ]
                    if not hits:
                        return
                    replayed = " and ".join(sorted(set(hits)))

            self.add_warning(
                node.lineno,
                f"[%AUDIT] RETRY REPLAYS NON-IDEMPOTENT METHODS: this Retry re-sends {replayed} "
                "on a 5xx. A 5xx can arrive after the server already applied the request, so "
                "the replay duplicates whatever it created (hams_open 76dc5784: duplicate "
                "Cloudflare DNS records and firewall rules). Keep allowed_methods to the "
                "idempotent set and subclass Retry, overriding is_retry so POST/PATCH retry "
                "on 429 only -- see cloudflare/utils/cloudflare_api.py IdempotencyAwareRetry. "
                "If the endpoint is genuinely idempotent, add '# audit-ignore-retry-method' "
                "saying why.",
            )

        def visit_Call(self, node):
            self._check_forbidden_functions(node)
            func_name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            self._check_i18n_messages(node, func_name)
            self._check_unguarded_outbound_fetch(node, func_name)
            self._check_retry_replays_non_idempotent_methods(node, func_name)

            # A get_param patch whose replacement can return for an unmatched key without
            # calling through to the real get_param breaks EVERY other config lookup in the
            # process, not just the one key the test cares about -- including keys Odoo's own
            # HTTP layer needs (database.secret for CSRF, request-size limits, ...). Seen
            # twice in ham_club_management: a return_value=False mock zeroed a request-size
            # limit (spurious 413); a side_effect scoped to one key still broke
            # database.secret's own fallback (CSRF 500s on every page-rendering test,
            # including the 404 ones). Scoped to HttpCase-family tests (self.in_real_
            # transaction_case also covers HamsHttpCase/HttpCase, not just
            # RealTransactionCase -- see visit_ClassDef) since that's where a broken
            # fallback actually breaks page rendering, not a plain TransactionCase.
            if (
                func_name in ("safe_patch", "patch")
                and self.in_real_transaction_case
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and "get_param" in node.args[0].value
            ):
                line_content = self.node_span_text(node)
                if "audit-ignore-get-param-fallthrough" not in line_content:
                    for kw in node.keywords:
                        if kw.arg == "return_value":
                            # A fixed return_value applies to EVERY key, by definition --
                            # there is no way for this shape to fall through correctly.
                            self.add_error(
                                node.lineno,
                                "CRITICAL TEST FALLTHROUGH: A get_param patch with a fixed return_value answers EVERY config key with that same value, including keys Odoo's own HTTP layer needs (database.secret, request-size limits, ...) -- not just the one this test cares about. Use ir.config_parameter's own set_param() to set the real parameter for the key under test instead (ham_base/models/ir_config_parameter.py), or a side_effect that falls through to the real get_param for every other key. If this really is meant to answer every key (rare), add '# audit-ignore-get-param-fallthrough' with a comment explaining why.",
                            )
                        elif kw.arg == "side_effect" and isinstance(kw.value, ast.Lambda):
                            body = kw.value.body
                            if isinstance(body, ast.IfExp):
                                orelse = body.orelse
                                # Any call at all in the else-branch, not just a literal
                                # `x.get_param(...)` attribute call -- realistic fallthrough
                                # code captures the original bound method in a local variable
                                # BEFORE patching (referencing self.env[...].get_param directly
                                # inside the lambda would call the mock itself, once patched),
                                # so the actual call site is usually a bare Name call like
                                # `orig(key, default)`, not an attribute call. A bare
                                # Name/Constant orelse (just returning `default` or a fixed
                                # value) is what this rule exists to catch; any call is treated
                                # as a real fallthrough attempt.
                                falls_through = isinstance(orelse, ast.Call)
                                if not falls_through:
                                    self.add_error(
                                        node.lineno,
                                        "CRITICAL TEST FALLTHROUGH: This get_param side_effect returns its own default for every OTHER key instead of calling through to the real get_param -- including keys Odoo's own HTTP layer needs (database.secret, request-size limits, ...). Use ir.config_parameter's own set_param() to set the real parameter for the key under test instead (ham_base/models/ir_config_parameter.py), or fall through to the real (unpatched) get_param for any key this test doesn't care about. If this really is meant to answer every key (rare), add '# audit-ignore-get-param-fallthrough' with a comment explaining why.",
                                    )

            if func_name == "safe_patch_object" and node.args:
                target = node.args[0]
                target_attr = getattr(target, "attr", "")
                if target_attr == "cr" or (
                    isinstance(target, ast.Attribute)
                    and getattr(target.value, "attr", "") == "cr"
                ):
                    self.add_error(
                        node.lineno,
                        "CRITICAL ARCHITECTURE: Mocking the database cursor "
                        "(safe_patch_object(..., cr, ...)) is forbidden -- it "
                        "corrupts test teardown and raises RuntimeError at "
                        "runtime anyway. Use RealTransactionCase instead "
                        "(MASTER_12 section 9) to observe a real side effect "
                        "(e.g. LISTEN for a real pg_notify, or check real "
                        "committed state), or patch the specific helper "
                        "method that issues the query instead of the cursor "
                        "itself, or compare self.env.cr.sql_log_count "
                        "before/after for a zero-query-on-cache-hit proof.",
                    )

            if func_name == "getattr" and len(node.args) >= 2:
                arg1, arg2 = node.args[0], node.args[1]
                if (
                    isinstance(arg1, ast.Call)
                    and getattr(arg1.func, "attr", "") == "current_thread"
                ):
                    if isinstance(arg2, ast.Constant) and arg2.value == "testing":
                        self.add_error(
                            node.lineno,
                            "CRITICAL ARCHITECTURE: Probing `threading.current_thread().testing` via getattr is forbidden test evasion.",
                        )

            if func_name == "get" and isinstance(node.func, ast.Attribute):
                parent = getattr(
                    node.func.value, "attr", getattr(node.func.value, "id", "")
                )
                if parent in ("registry", "models") or (
                    isinstance(node.func.value, ast.Attribute)
                    and getattr(node.func.value.value, "attr", "")
                    in ("registry", "models")
                ):
                    # False positive (hams_shared/tools/): this check matches by variable
                    # NAME alone ("registry" or "models"), with no way to tell Odoo's own live model registry
                    # (self.env.registry / self.pool) apart from an unrelated local
                    # variable that happens to share the name. odoo_registry_builder.py's
                    # own `registry = build_registry(roots)` is a plain dict this
                    # standalone static-analysis tool builds itself by parsing source with
                    # ast -- it has no relationship to Odoo's manifest/dependency system at
                    # all, so the rule's own rationale ("declare dependencies in
                    # __manifest__.py") doesn't describe it. tools/ has no __manifest__.py
                    # to declare anything in.
                    in_tools_dir = "/tools/" in self.filepath.replace("\\", "/")
                    if not in_tools_dir:
                        self.add_error(
                            node.lineno,
                            "CRITICAL ARCHITECTURE: Soft-dependency checking via `registry.get()` is forbidden. Declare dependencies in __manifest__.py.",
                        )

            if func_name in ("search", "search_count"):
                val = getattr(node.func, "value", None)
                if (
                    isinstance(val, ast.Subscript)
                    and getattr(val.value, "attr", getattr(val.value, "id", ""))
                    == "env"
                ):
                    if (
                        isinstance(val.slice, ast.Constant)
                        and val.slice.value == "ir.module.module"
                        # Checking whether an optional module is
                        # installed is a fundamentally different
                        # operation from querying a data table -- Odoo
                        # has no manifest-level way to express "this
                        # test conditionally exercises an optional
                        # module", which is exactly what a test
                        # verifying both branches of that behavior has
                        # to do. See docs/proposals/
                        # LINTER_POLICY_REVISIT.md.
                        and not self.filename.startswith("test_")
                    ):
                        self.add_error(
                            node.lineno,
                            "CRITICAL ARCHITECTURE: Dynamic database querying for 'ir.module.module' is forbidden. Declare dependencies in __manifest__.py.",
                        )

            if func_name == "get" and isinstance(node.func, ast.Attribute):
                parent = getattr(
                    node.func.value, "id", getattr(node.func.value, "attr", "")
                )
                if parent == "config":
                    if (
                        node.args
                        and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value in ("test_enable", "test_file")
                    ):
                        self.add_error(
                            node.lineno,
                            "CRITICAL ARCHITECTURE: Probing `config.get('test_enable')` to evade execution is strictly forbidden.",
                        )
                    if (
                        node.args
                        and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value in _ODOO_LOADING_FLAGS
                        # See the visit_Subscript twin for why test files are exempt.
                        and not self.filename.startswith("test_")
                    ):
                        self.add_error(node.lineno, "CRITICAL ARCHITECTURE: Gating runtime behaviour on the loading flags (`init`/`update`/`stop_after_init`) is forbidden -- Odoo 19 never clears them once loading finishes, so a server started with `-u` keeps them set for its whole lifetime and the gated code never runs again. Ask `registry.ready` whether the registry is still loading instead.")

            if func_name == "Environment" or (
                isinstance(node.func, ast.Attribute) and node.func.attr == "Environment"
            ):
                # Environment(cr, uid, context, su=False): the superuser flag is the 4th argument, so
                # `Environment(cr, 5, {}, su=True)` and `Environment(cr, 5, {}, True)` are sudo() by another name.
                su_arg = node.args[3] if len(node.args) >= 4 else None
                for kw in node.keywords:
                    if kw.arg == "su" or kw.arg is None:
                        su_arg = kw.value
                if su_arg is not None and not (isinstance(su_arg, ast.Constant) and su_arg.value is False):
                    self.add_error(
                        node.lineno,
                        "CRITICAL PRIVILEGE ESCALATION: Environment(..., su=...) is strictly forbidden (Zero-Sudo evasion).",
                    )
                uid_arg = None
                if len(node.args) >= 2:
                    uid_arg = node.args[1]
                else:
                    for kw in node.keywords:
                        if kw.arg == "uid":
                            uid_arg = kw.value
                            break
                if uid_arg:
                    is_su = False
                    if isinstance(uid_arg, ast.Constant) and uid_arg.value == 1:
                        is_su = True
                    elif isinstance(uid_arg, ast.Name) and uid_arg.id == "SUPERUSER_ID":
                        is_su = True
                    elif (
                        isinstance(uid_arg, ast.Attribute)
                        and uid_arg.attr == "SUPERUSER_ID"
                    ):
                        is_su = True
                    if is_su:
                        # Narrow, sanctioned exception: `zero_sudo.security.
                        # utils._get_service_uid(xml_id)` -- the only sanctioned way to resolve a
                        # real, scoped service account's uid -- is itself an `@api.model` method
                        # on a real Odoo model, so calling it at all requires SOME existing
                        # Environment to look the account up through. There is no way to
                        # bootstrap a scoped-uid Environment without first having *an*
                        # Environment, so a handful of genuinely standalone, offline bootstrap
                        # call sites (list_routes.py's own sysadmin CLI, bootstrapping its own
                        # registry directly from odoo.conf, entirely outside the normal
                        # web-request lifecycle) need a transient SUPERUSER_ID Environment for
                        # exactly one purpose: resolving the real uid, then discarding that
                        # Environment immediately and building a SECOND, real Environment with
                        # the resolved uid for all actual work. This was chosen over the
                        # sibling option of just exempting these files outright. This tag is
                        # deliberately much narrower than a file/directory exemption: it excuses only the ONE Environment(...) call
                        # this exact tag sits on, not every SUPERUSER_ID use in the file, so a
                        # second, real, unrelated SUPERUSER_ID misuse added later to the same
                        # file still trips this check normally. Whoever adds this tag is
                        # asserting, in their own comment on the same call, that: (1) this
                        # Environment is used for nothing except a `_get_service_uid()`/
                        # `_get_service_env()` call, (2) it is discarded (not merely
                        # reassigned/shadowed) immediately afterward, and (3) a second,
                        # non-superuser Environment built from the resolved uid is what actually
                        # does the real work. See "audit-ignore-service-uid-cursorless" a few
                        # hundred lines below (the sibling escape hatch for a different, unrelated
                        # narrow case) for the same "one exact call site, not a blanket exemption"
                        # design this tag follows.
                        span_text = self.node_span_text(node)
                        if "audit-ignore-superuser-bootstrap-for-service-uid-resolution" not in span_text:
                            self.add_error(
                                node.lineno,
                                "CRITICAL ZERO-SUDO VIOLATION: Instantiating an Environment with SUPERUSER_ID or uid=1 is strictly forbidden (sudo cheat). Query for a service account ID instead. If this is a narrow, transient BOOTSTRAP environment used ONLY to resolve a real service account's uid via _get_service_uid()/_get_service_env() before being immediately discarded (never used for any other read or write), add '# audit-ignore-superuser-bootstrap-for-service-uid-resolution' with a comment naming the resolved service account and confirming the bootstrap env is discarded right after.",
                            )

            if isinstance(node.func, ast.Name) and node.func.id == "print":
                if not (
                    "tools/"
                    in getattr(self, "filepath", self.filename).replace("\\", "/")
                    or "scripts/"
                    in getattr(self, "filepath", self.filename).replace("\\", "/")
                    or self.filename == "check_burn_list.py"
                    # This rule exists to stop daemon/service code from
                    # using print() where structured logging belongs, not
                    # to force standalone, non-addon CLI tools to route
                    # their actual program output (a batch tool's stdout
                    # meant to be piped/parsed by a caller, a pipeline
                    # script's own stderr warning for the human running it
                    # directly) through logging instead. Confirmed
                    # repo-wide: every non-addon print() finding at
                    # the time of writing (build_spec.py's stderr warning,
                    # extract_pdf_batch.py's --count-only/batch-index JSON
                    # output, a scratch-like ingest/ debug script) is
                    # exactly this legitimate case, not log noise.
                    or not self.is_odoo_module
                ):
                    self.add_error(
                        node.lineno,
                        "CRITICAL AI LAZINESS: Native print() is banned. Use logging (_logger.info, etc.) for centralized log aggregation.",
                    )

            if func_name == "open" or (
                isinstance(node.func, ast.Attribute)
                and getattr(node.func, "attr", "")
                in ("open", "remove", "unlink", "symlink")
                and getattr(node.func.value, "id", "") == "os"
            ):
                if self.in_http_controller or "model" in self.current_decorators:
                    self.add_warning(
                        node.lineno,
                        "[%AUDIT] PATH TRAVERSAL: Ensure paths passed to filesystem operations in RPC/controller methods are strictly sanitized against directory traversal (e.g., checking for '..').",
                    )

            if func_name in ("assertTrue", "assertFalse"):
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, bool)
                ):
                    if (func_name == "assertTrue" and node.args[0].value is True) or (
                        func_name == "assertFalse" and node.args[0].value is False
                    ):
                        self.add_error(
                            node.lineno,
                            f"CRITICAL AI LAZINESS: Hollow assertion {func_name}({node.args[0].value}) is banned. Assert against actual variables.",
                        )
                if (
                    node.args
                    and isinstance(node.args[0], ast.BoolOp)
                    and isinstance(node.args[0].op, ast.And)
                ):
                    self.add_error(
                        node.lineno,
                        f"CRITICAL TEST ANTI-PATTERN: {func_name} with multiple conditions (and). Split into individual assertions for precise diagnostics.",
                    )
            elif func_name == "Markup":
                if node.args:
                    arg0 = node.args[0]
                    # Markup(name) where name was assigned the interpolated string above it.
                    if isinstance(arg0, ast.Name) and arg0.id in self.assignments:
                        arg0 = self.assignments[arg0.id]

                    def _is_escape_call(n):
                        # Recognizes html.escape(...)/
                        # markupsafe.escape(...)/bare escape(...) as a safe source, so a value
                        # that was explicitly escaped before interpolation isn't flagged as if
                        # it were raw, unescaped user input. This uses a trace of whether a
                        # specific interpolated name's own most recent assignment was an
                        # escape() call, reusing the existing
                        # self.assignments per-scope dataflow tracking (see is_tainted_sql's own
                        # _resolve_str above for the same pattern).
                        return isinstance(n, ast.Call) and (
                            getattr(n.func, "attr", "") == "escape"
                            or getattr(n.func, "id", "") == "escape"
                        )

                    def _is_safely_escaped(n):
                        if isinstance(n, ast.Name):
                            return _is_escape_call(self.assignments.get(n.id))
                        return _is_escape_call(n)

                    def _interpolated_exprs(n):
                        if isinstance(n, ast.JoinedStr):
                            return [
                                v.value
                                for v in n.values
                                if isinstance(v, ast.FormattedValue)
                            ]
                        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "format":
                            return list(n.args) + [kw.value for kw in n.keywords]
                        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
                            # "<b>" + name: the pieces are joined as plain str before Markup sees them.
                            operands, stack = [], [n]
                            while stack:
                                part = stack.pop()
                                if isinstance(part, ast.BinOp) and isinstance(part.op, ast.Add):
                                    stack += [part.left, part.right]
                                else:
                                    operands.append(part)
                            literal = any(isinstance(o, ast.Constant) and isinstance(o.value, str) for o in operands)
                            return [o for o in operands if not isinstance(o, ast.Constant)] if literal else []
                        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mod):
                            rhs = n.right
                            if isinstance(rhs, ast.Tuple):
                                return list(rhs.elts)
                            if isinstance(rhs, ast.Dict):
                                return list(rhs.values)
                            return [rhs]
                        return []

                    if (
                        isinstance(arg0, ast.JoinedStr)
                        or (
                            isinstance(arg0, ast.Call)
                            and getattr(arg0.func, "attr", "") == "format"
                        )
                        or (
                            isinstance(arg0, ast.BinOp) and isinstance(arg0.op, (ast.Mod, ast.Add))
                        )
                    ):
                        exprs = _interpolated_exprs(arg0)
                        is_pure_literal_sum = isinstance(arg0, ast.BinOp) and isinstance(arg0.op, ast.Add) and not exprs
                        if not is_pure_literal_sum and not (exprs and all(_is_safely_escaped(e) for e in exprs)):
                            self.add_error(
                                node.lineno,
                                "CRITICAL XSS VULNERABILITY: Do not interpolate variables directly into Markup(). Use odoo.tools.html_escape on user inputs first or use standard QWeb rendering.",
                            )
            elif func_name == "assertEqual" and len(node.args) == 2:
                arg1, arg2 = node.args[0], node.args[1]
                if type(arg1) == type(arg2):
                    if isinstance(arg1, ast.Constant) and arg1.value == arg2.value:
                        self.add_error(
                            node.lineno,
                            "CRITICAL AI LAZINESS: Hollow assertion (comparing identical literals) is banned.",
                        )
                    elif isinstance(arg1, ast.Name) and arg1.id == arg2.id:
                        self.add_error(
                            node.lineno,
                            "CRITICAL AI LAZINESS: Hollow assertion (comparing a variable to itself) is banned.",
                        )

            if (
                self.is_odoo_module
                and getattr(node.func, "attr", getattr(node.func, "id", ""))
                in ("methodcaller", "attrgetter", "__getattribute__", "__getattr__")
                and any(isinstance(a, ast.Constant) and a.value == "sudo" for a in node.args)
            ):
                self.add_error(
                    node.lineno,
                    "[!] DIAGNOSTIC FOR AI: Obfuscated use of sudo via methodcaller()/attrgetter()/__getattribute__() detected and blocked.",
                )

            if getattr(node.func, "attr", getattr(node.func, "id", "")) == "env":
                for kw in node.keywords:
                    # `env(**options)` can carry su=True where the scanner cannot see it.
                    if (kw.arg == "su" or kw.arg is None) and self.is_odoo_module:
                        self.add_error(
                            node.lineno,
                            "CRITICAL PRIVILEGE ESCALATION: Environment modification with 'su=True' is strictly forbidden (Zero-Sudo evasion).",
                        )

            is_cr_execute = False
            attr = (
                getattr(node.func, "attr", "")
                if isinstance(node.func, ast.Attribute)
                else ""
            )

            if (
                attr in ("commit", "rollback")
                and self.filename.startswith("test_")
                and self.is_odoo_module
            ):
                val = getattr(node.func, "value", None)
                if isinstance(val, ast.Attribute) and val.attr == "cr":
                    if (
                        getattr(val.value, "id", "") == "env"
                        or getattr(val.value, "attr", "") == "env"
                    ):
                        if not self.in_real_transaction_case:
                            self.add_error(
                                node.lineno,
                                "TEST CURSOR CORRUPTION: Calling commit() or rollback() inside tests breaks the test cursor. Use RealTransactionCase.",
                            )

            if attr:
                is_cr_execute = self._check_forbidden_attributes(node, attr)

            if (
                self.loop_depth > 0
                and attr in ("search", "search_count", "read_group")
                and self.is_odoo_module
            ):
                caller_id = (
                    getattr(node.func.value, "id", "")
                    if hasattr(node.func, "value")
                    else ""
                )
                # Same narrow carve-out as the dynamic-querying rule
                # above, and for the same reason: checking whether an
                # optional module is installed in a test that
                # deliberately exercises both branches isn't the
                # repeated-data-table-query pattern this rule exists to
                # catch. Scoped to this exact model + test files only,
                # not a blanket "no N+1 checking in tests" exemption.
                func_val = getattr(node.func, "value", None)
                is_ir_module_module_in_test = (
                    self.filename.startswith("test_")
                    and isinstance(func_val, ast.Subscript)
                    and getattr(func_val.value, "attr", getattr(func_val.value, "id", "")) == "env"
                    and isinstance(func_val.slice, ast.Constant)
                    and func_val.slice.value == "ir.module.module"
                )
                # burn-ignore-company-scoped-loop (documented at its own
                # definition in GENERAL_ERROR_RULES's allow-list below) is
                # meant to suppress exactly this finding for a
                # .with_company(company)-scoped call whose loop variable is
                # what makes each company's records visible at all -- but
                # this AST rule never actually checked line_content for it,
                # so the tag was permanently inert here despite being a
                # recognized, documented tag (confirmed live: user_websites/
                # models/content_violation_report.py:98 carries the tag and
                # was still flagged).
                line_content = (
                    self.lines[node.lineno - 1]
                    if node.lineno <= len(self.lines)
                    else ""
                )
                # Plus an exact uppercase "_RE" suffix (this codebase's own
                # observed convention for a module-level compiled-regex
                # constant, e.g. `_CSP_CUSTOM_VALUE_INJECTION_RE =
                # re.compile(...)`) -- the original check only matched a
                # literal "re" receiver or a lowercase "regex" substring, so
                # such a constant's own .search() call was misidentified as
                # an ORM '.search()' and flagged as N+1 locking. Deliberately
                # NOT case-insensitive/lowercased here: a generic
                # case-insensitive "_re" suffix would also exempt an ordinary
                # recordset variable someone happens to name e.g.
                # `filtered_source_re`, silently reopening the hole this
                # rule exists to close. Pinned to the exact spelling actually
                # observed in this codebase's own regex constants.
                is_regex_receiver = caller_id == "re" or "regex" in caller_id or caller_id.endswith("_RE")
                if (
                    not is_regex_receiver
                    and not is_ir_module_module_in_test
                    and "burn-ignore-company-scoped-loop" not in line_content
                ):
                    self.add_error(
                        node.lineno,
                        f"[!] DIAGNOSTIC FOR AI: ORM '.{attr}()' inside a loop causes N+1 locking. Pre-fetch data outside the loop.",
                    )

            if attr in ("search", "search_count") and self.is_odoo_module:
                self._check_search_methods(node, attr)

            if func_name == "start_tour":
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    if "debug=" not in node.args[0].value:
                        self.add_error(
                            node.lineno,
                            "[!] DIAGNOSTIC FOR AI: start_tour() URLs MUST explicitly include 'debug=1' to prevent Owl 'dev' mode crashes per ADR-0081.",
                        )

            self._check_cr_execute(node, is_cr_execute)

            if attr == "execute" and not is_cr_execute and self.is_odoo_module:
                if len(node.args) >= 2 and getattr(node.args[1], "value", None) in (
                    "search",
                    "search_read",
                    "read",
                ):
                    for arg in node.args[2:]:
                        if isinstance(arg, ast.Dict):
                            keys = [getattr(k, "value", None) for k in arg.keys]
                            if any(
                                k in ("fields", "limit", "offset", "order")
                                for k in keys
                            ):
                                self.add_error(
                                    node.lineno,
                                    "CRITICAL JSON-RPC KWARGS: Do not pass a dictionary of kwargs as a positional argument to search/search_read. Use explicit keyword arguments (e.g., fields=...).",
                                )

            if func_name == "symlink":
                is_os_symlink = False
                if (
                    isinstance(node.func, ast.Attribute)
                    and getattr(node.func.value, "id", "") == "os"
                ):
                    is_os_symlink = True
                elif isinstance(node.func, ast.Name):
                    is_os_symlink = True

                if is_os_symlink and node.args:

                    def _resolve_str(n):
                        if isinstance(n, ast.Constant) and isinstance(n.value, str):
                            return n.value
                        if isinstance(n, ast.Name) and n.id in self.assignments:
                            return _resolve_str(self.assignments[n.id])
                        return None

                    src_val = _resolve_str(node.args[0])
                    if src_val:
                        check_paths = [
                            src_val,
                            os.path.join(os.path.dirname(self.filepath), src_val),
                            os.path.join(os.getcwd(), src_val),
                        ]
                        for p in check_paths:
                            try:
                                if os.path.isdir(p) and os.path.isfile(
                                    os.path.join(p, "__manifest__.py")
                                ):
                                    self.add_error(
                                        node.lineno,
                                        "CRITICAL ARCHITECTURE: Creating symbolic links to resolve modules (like zero_sudo or distributed_redis_cache) is strictly forbidden. You MUST configure the Odoo --addons-path correctly instead.",
                                    )
                                    break
                            except (SyntaxError, OSError):
                                pass

            self.generic_visit(node)

    visitor = TaintVisitor(filename, lines, is_odoo_module, filepath=filepath)
    visitor.visit(tree)
    return visitor.errors, visitor.warnings


# -------------------------------------------------------------------------
# FILE INGESTION & XML SCANNING
# -------------------------------------------------------------------------


def _xml_audit_lookback_start(node, fallback_lines=8):
    """Where an audit-ignore-* comment search for `node` should start.

    A fixed line-count lookback is inherently arbitrary -- a real
    audit-ignore-* comment explaining a genuine architectural exception can
    run longer than any fixed guess (a real 9-line audit-ignore-cron comment
    in edge_routing/data/security_data.xml once ran one line past an
    earlier 8-line guess). Prefer a real structural boundary this custom XML
    parser already tracks: the end of the nearest ancestor's own previous
    non-comment sibling, or the start of the document if none exists.
    Comment siblings don't get a real end_lineno from this parser (it never
    tracks where a comment's text actually ends, only where it starts), so
    walk back past any run of comment siblings immediately preceding that
    ancestor and anchor on the EARLIEST one's start line -- that's where a
    multi-line explanation directly above it actually begins, however long
    it runs.

    A tag like <xpath> is routinely nested several levels below the
    <record>/<template> its audit-ignore comment actually sits beside (as a
    sibling of the enclosing <record>, not of <xpath> or any of the plain
    wrapper elements -- e.g. <field name="arch"> -- in between). Climbing
    one ancestor level at a time from <xpath> stops the instant it meets
    ANY non-comment sibling, even an unrelated wrapper element several
    levels short of the real <record>/<template> -- seen in
    hams_s3/views/res_config_settings_views.xml, where <field name="arch">
    (xpath's own immediate parent) has an ordinary preceding <field> sibling
    of its own, so a naive one-level-at-a-time climb stopped there and
    missed a real audit-ignore-xpath comment several lines further up,
    above the <record> two levels higher still. The comment always applies
    to the whole enclosing view, so jump straight to the nearest enclosing
    <record>/<template> ancestor (or `node` itself, if it already is one --
    the CRON rule's own case) before doing the sibling-comment walk.
    `fallback_lines` is used only when `node` has no parent at all (should
    not happen for a properly parsed XML tree).
    """
    if node.parent is None:
        return node.lineno - fallback_lines
    scope = node
    while scope.parent is not None and scope.tag not in ("record", "template"):
        scope = scope.parent
    if scope.parent is None:
        return scope.lineno - 1
    siblings = scope.parent.children
    idx = siblings.index(scope) if scope in siblings else -1
    boundary_idx = idx
    while boundary_idx > 0 and siblings[boundary_idx - 1].tag == "#comment":
        boundary_idx -= 1
    if boundary_idx > 0:
        return siblings[boundary_idx - 1].end_lineno
    if boundary_idx < idx:
        # Ran back to the start of the parent's children with only
        # comments in between -- include from the first of those comments.
        return siblings[boundary_idx].lineno - 1
    return scope.parent.lineno - 1


# Service-account privilege rules. Two findings of a service-account privilege audit generalize
# into cheap, low-noise, purely mechanical checks over a single security/data XML file; both
# match the earlier pager_duty/security/security.xml and backup_management/security/
# security.xml (via `git show`) and give zero hits on the current tree, see
# test_check_burn_list.py's service-account tests.
_SERVICE_ACCOUNT_HUMAN_ADMIN_GROUP_RE = re.compile(
    r"^(base\.group_system|base\.group_erp_manager|[a-z0-9_]+\.group_[a-z0-9_]*admin(istrator)?)$"
)
_SERVICE_ACCOUNT_ADMIN_GROUP_IGNORE = "audit-ignore-service-account-admin-group"
_GROUP_REMOVAL_COMMAND_RE = re.compile(r"\(\s*[23]\s*,\s*ref\('[^']+'\)\s*\)")


def _service_account_records(root_node):
    """Yields (record_node, xml_id, sorted tuple of group xml ids) for every
    <record model="res.users"> in the tree whose is_service_account field is True and
    that declares a group_ids field. refs are read from the field's own eval text
    (`ref('mod.xid')`), which is the only shape this codebase's own security XML uses.
    A ref inside a `(3, ref(...))` unlink or `(2, ref(...))` delete command removes that
    group rather than granting it, so it is not counted. user_websites' provisioning account
    uses `(3, ...)` to take back an administrator membership older databases already hold."""
    for node in root_node.walk():
        if node.tag != "record" or node.attrs.get("model") != "res.users":
            continue
        is_svc = False
        group_refs = None
        for child in node.children:
            if child.tag != "field":
                continue
            fname = child.attrs.get("name")
            if fname == "is_service_account" and child.attrs.get("eval") in ("True", "true", "1"):
                is_svc = True
            elif fname == "group_ids":
                granting_eval = _GROUP_REMOVAL_COMMAND_RE.sub("", child.attrs.get("eval", ""))
                group_refs = tuple(sorted(set(re.findall(r"ref\('([^']+)'\)", granting_eval))))
        if is_svc and group_refs is not None:
            yield node, node.attrs.get("id", ""), group_refs


def _xml_comment_precedes(node, marker):
    """True when a `#comment` node carrying `marker` sits directly inside `node` (this
    codebase's own convention places a justification comment inside the <record> body)."""
    # A "#comment" node's own text lives under attrs["text"] in this parser's data model
    # (see parse_odoo_xml's own comment handler), not under .text.
    return any(
        child.tag == "#comment" and marker in (child.attrs.get("text") or "")
        for child in node.children
    )


def check_service_account_group_hygiene(root_node):
    """Two mechanical service-account rules (findings #6 and #4 of the service-account
    privilege audit):

    1. A service account (is_service_account=True) MUST NOT hold a human-facing administrator
       group (base.group_system, base.group_erp_manager, or any `<module>.group_*admin` /
       `group_*administrator`). Real instance: backup_management.user_backup_service_internal
       held group_backup_admin purely for that group's CRUD rows, so every later admin-UI
       grant (restore wizard, latest-snapshot board, field-level secrets, admin-only ir.rules)
       was silently inherited by a daemon-key-bound account. The fix shape is always the
       same: give the account's OWN group the specific rows it exercises. A deliberate
       exception needs an `audit-ignore-service-account-admin-group` comment inside the record
       citing the tracked reason.
    2. Two distinct service accounts in one file MUST NOT declare byte-identical group_ids
       sets. Real instance: pager_duty.user_pager_incident_creator (the identity reachable
       from daemon reports and inbound email) held exactly user_pager_service_internal's
       groups, so the separately named lower-trust identity bought no privilege reduction at
       all. If two accounts genuinely need the same grant they are one account; if they
       don't, the lower-trust one needs its own narrower group.
    """
    errors = []
    seen = {}
    for node, xml_id, group_refs in _service_account_records(root_node):
        admin_hits = [g for g in group_refs if _SERVICE_ACCOUNT_HUMAN_ADMIN_GROUP_RE.match(g)]
        if admin_hits and not _xml_comment_precedes(node, _SERVICE_ACCOUNT_ADMIN_GROUP_IGNORE):
            errors.append(
                f"Line {node.lineno}: CRITICAL SERVICE-ACCOUNT PRIVILEGE: service account "
                f"'{xml_id}' holds human administrator group(s) {', '.join(admin_hits)}. A "
                f"service account inherits every future admin-UI grant made to that group; give "
                f"the account's own group the specific ir.model.access rows it actually "
                f"exercises instead (see backup_management/security/security.xml, 2026-09-14), "
                f"or add '{_SERVICE_ACCOUNT_ADMIN_GROUP_IGNORE}' in a comment inside the record "
                f"citing the tracked justification."
            )
        if group_refs in seen:
            errors.append(
                f"Line {node.lineno}: CRITICAL SERVICE-ACCOUNT PRIVILEGE: service account "
                f"'{xml_id}' declares exactly the same group_ids as '{seen[group_refs]}' "
                f"({', '.join(group_refs)}). Two separately named accounts with identical "
                f"grants give no privilege separation; either merge them or give the "
                f"lower-trust one its own narrower group (see pager_duty/security/security.xml's "
                f"group_pager_incident_creator, 2026-09-14)."
            )
        else:
            seen[group_refs] = xml_id
    return errors


# The optional `<family>/` directory is the per-family key directory (odoo:hamsd_<family> 0750, NIGHT_PLAN 226). A pattern
# that stopped at the first slash would silently drop every family-directory key from the check.
_DAEMON_KEY_FILE_RE = re.compile(r"ODOO_KEY_FILE=(/opt/hams/etc/keys/(?:[a-zA-Z0-9_.-]+/)?[a-zA-Z0-9_.-]+\.key)")
_DAEMONS_TO_REGISTER_RE = re.compile(r"daemons_to_register\s*=\s*\[(.*?)\n\s*\]", re.DOTALL)
_KEY_TUPLE_PATH_RE = re.compile(r'"(/opt/hams/etc/keys/(?:[a-zA-Z0-9_.-]+/)?[a-zA-Z0-9_.-]+\.key)"')


def check_daemon_key_registration(target_dir):
    """Repo-level rule (finding #5 of the service-account privilege audit): every
    ODOO_KEY_FILE a systemd unit in hams_shared/tools/infrastructure.py reads MUST be registered
    in ham_init/hooks.py's daemons_to_register list, because that loop is the only place a
    daemon.key.registry row is ever created in a real deployment and a daemon whose key file has
    no row can never authenticate. daemons/test_daemon_key_registration_coverage.py already
    enforced exactly this, but it is a plain unittest nobody was running: it was FAILING on two
    units (pota.sync/sota.sync as activator_data_service_internal, code.review.sweep) for an
    unknown time, so both daemons were dead on arrival. This gate runs before every Odoo test run
    on this box, so the same check here cannot go unrun. No-op unless both files exist under
    target_dir (i.e. only meaningful for a hams_com checkout)."""
    infra = os.path.join(target_dir, "hams_shared", "tools", "infrastructure.py")
    hooks = os.path.join(target_dir, "ham_init", "hooks.py")
    if not (os.path.isfile(infra) and os.path.isfile(hooks)):
        return []
    with open(infra, "r", encoding="utf-8") as f:
        required = set(_DAEMON_KEY_FILE_RE.findall(f.read()))
    with open(hooks, "r", encoding="utf-8") as f:
        hooks_src = f.read()
    m = _DAEMONS_TO_REGISTER_RE.search(hooks_src)
    if not m:
        return [
            "ham_init/hooks.py: CRITICAL DAEMON KEY REGISTRATION: could not find the "
            "daemons_to_register list -- did its shape change? check_daemon_key_registration() "
            "and daemons/test_daemon_key_registration_coverage.py both depend on it."
        ]
    registered = set(_KEY_TUPLE_PATH_RE.findall(m.group(1)))
    return [
        f"ham_init/hooks.py: CRITICAL DAEMON KEY REGISTRATION: a systemd unit in "
        f"hams_shared/tools/infrastructure.py reads ODOO_KEY_FILE={path} but nothing registers "
        f"that key in daemons_to_register, so that daemon can never authenticate in a real "
        f"deployment. Add a (\"<name>\", \"<module>.<xml_id>\", \"{path}\") entry."
        for path in sorted(required - registered)
    ]


def scan_file(filepath, is_odoo_module=False):
    filename = os.path.basename(filepath)
    if filename == "check_burn_list.py":
        return [], []

    errors_found, warnings_found = [], []
    try:
        # errors="replace": a .csv test fixture in Latin-1 (daemons/uk_ofcom_sync/testdata) crashed the
        # whole scan with UnicodeDecodeError; the rules read text, so an undecodable byte is just noise.
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
            lines = content.splitlines()
    except OSError as e:
        return [f"Could not read file: {e}"], []

    if filename == "__manifest__.py":
        try:
            tree = ast.parse(content, filename=filepath)
            for node in tree.body:
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Dict):
                    manifest_dict = ast.literal_eval(node.value)
                    valid_licenses = [
                        "GPL-2",
                        "GPL-2 or any later version",
                        "GPL-3",
                        "GPL-3 or any later version",
                        "AGPL-3",
                        "LGPL-3",
                        "Other OSI approved licence",
                        "OEEL-1",
                        "OPL-1",
                        "Other proprietary",
                    ]
                    if "license" not in manifest_dict:
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL MANIFEST ERROR: 'license' key is missing. It MUST be present and set to a valid Odoo license (e.g., 'Other proprietary')."
                        )
                    elif manifest_dict.get("license") not in valid_licenses:
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL MANIFEST ERROR: Invalid 'license' value '{manifest_dict.get('license')}'. Valid options are: {', '.join(valid_licenses)}. Note: 'Other proprietary' must use a lowercase 'p'."
                        )
                    
                    if "description" not in manifest_dict or not manifest_dict.get("description"):
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL MANIFEST ERROR: 'description' key is missing or empty. It MUST be present to prevent Odoo from falling back to README.md parsing."
                        )
        except (SyntaxError, OSError, ValueError, TypeError, MemoryError, RecursionError):
            # `ast.literal_eval()` does NOT limit itself to SyntaxError/OSError -- its own
            # documented failure modes also include ValueError, TypeError, MemoryError, and
            # RecursionError, depending on what the malformed/non-literal node looks like (e.g.
            # a manifest dict value that references a module-level variable, like
            # `"version": VERSION`, produces `ValueError: malformed node or string`). Before this
            # fix, that ValueError propagated straight out of scan_file() uncaught: main()'s own
            # per-file loop has no try/except around its scan_file() call, so ONE such manifest
            # anywhere in the tree crashed the entire linter process with a traceback -- silently
            # (from the caller's perspective) abandoning every file not yet scanned, on top of
            # the already-known, separately-tracked issue that test.py's own sys.exit(1) after a
            # non-zero returncode is currently commented out (that disablement is a distinct,
            # already-logged decision -- this fix is about the crash itself, not about whether
            # its exit code is enforced). Confirmed via a real repro: a `__manifest__.py`
            # containing a `{...}` literal with one non-literal value.
            pass

    if is_odoo_module and filename.endswith(".csv"):
        financial_models = [
            "model_res_partner_bank",
            "model_account_tax",
            "model_res_company",
            "model_account_move",
            "model_account_payment",
            "model_payment_token",
            "model_payment_transaction",
            "model_account_journal",
        ]
        for i, line in enumerate(lines, 1):
            stripped_line = line.strip()
            if not stripped_line:
                if i < len(lines):
                    errors_found.append(
                        f"Line {i}: CRITICAL CSV FORMAT: Blank lines are forbidden in Odoo CSV files."
                    )
                continue
            if stripped_line.startswith("#"):
                errors_found.append(
                    f"Line {i}: CRITICAL CSV FORMAT: Comments (#) are forbidden in Odoo CSV files."
                )

            if line.startswith("id,"):
                continue
            parts = line.split(",")
            if len(parts) >= 3:
                model_id = parts[2]
                if any(model_id == f_model for f_model in financial_models):
                    errors_found.append(
                        f"Line {i}: CRITICAL FINANCIAL EXPOSURE: Granting access to '{model_id}' in custom ir.model.access.csv is strictly forbidden."
                    )

    if filename.endswith(".xml"):
        # XML forbids "--"
        # ANYWHERE inside a comment body (not just as the closing "-->"), a rule this codebase's
        # own "--" comment-dash convention (used pervasively in Python/Rust prose comments) walks
        # right into whenever it's copy-pasted into an XML <!-- --> comment. Two real instances
        # existed, and one silently aborted a `-u all` Odoo module upgrade with a raw
        # lxml.etree.XMLSyntaxError. Checked via a
        # DOTALL regex over the whole file (not the line-by-line loop below) since a comment, and
        # the "--" inside it, can span multiple lines.
        for comment_match in re.finditer(r"<!--(.*?)-->", content, re.DOTALL):
            if "--" in comment_match.group(1):
                bad_line = content[: comment_match.start()].count("\n") + 1
                errors_found.append(
                    f"Line {bad_line}: CRITICAL XML SYNTAX: A '<!-- -->' comment contains '--' "
                    f"in its body -- XML forbids this anywhere inside a comment, not just as the "
                    f"closing '-->'. This is not a style nitpick: it raises a real "
                    f"lxml.etree.XMLSyntaxError that aborts Odoo module loading entirely. Rewrite "
                    f"the comment to avoid '--' (e.g. a comma or single hyphen instead of a prose "
                    f"dash)."
                )

    if is_odoo_module and filename.endswith((".xml", ".html")):
        try:
            if filename.endswith(".html"):
                root_node = parse_odoo_html(content)
            else:
                root_node = parse_odoo_xml(content)
                errors_found.extend(check_service_account_group_hygiene(root_node))

            for node in root_node.walk():
                if node.tag != "#comment":
                    if node.text and "[@ANCHOR:" in node.text:
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL ANCHOR FORMAT: Semantic anchors in XML/HTML MUST be enclosed within comments ()."
                        )
                    for attr_name, attr_val in node.attrs.items():
                        if "[@ANCHOR:" in str(attr_val):
                            if attr_name == "data-trace":
                                continue
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL ANCHOR FORMAT: Semantic anchors in XML/HTML MUST be enclosed within comments (). Found in attribute."
                            )
                        if attr_name.startswith("t-on-") and re.search(r"=>\s*\{", str(attr_val)):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL OWL SYNTAX: Owl 2 does not support arrow functions with block bodies (e.g. `() => {{ ... }}`) in `{attr_name}`. Use an expression arrow function (e.g. `() => doSomething()`) or bind to a component method."
                            )

                if node.tag == "template" or (
                    node.tag == "record" and node.attrs.get("model") == "ir.ui.view"
                ):
                    has_tour = any(
                        [
                            "[@ANCHOR:" in child.attrs.get("text", "")
                            for child in node.walk()
                            if child.tag == "#comment"
                        ]
                    )
                    if not has_tour:
                        # Real structural boundary, not a magic-number
                        # lookback -- see _xml_audit_lookback_start()'s own
                        # docstring. Subsumes the old immediate-previous-
                        # sibling-only check (same false-positive class: a
                        # real audit-ignore-view/anchor comment sitting a
                        # few lines above the <record> tag, e.g. after a
                        # multi-line explanatory comment block, rather than
                        # immediately adjacent to it).
                        lookback_start = _xml_audit_lookback_start(node)
                        raw_text = "\n".join(
                            lines[
                                max(0, lookback_start) : min(
                                    len(lines), node.end_lineno + 1
                                )
                            ]
                        )
                        # ADR 0076 section 3: `audit-ignore-view` covers only
                        # backend view-rendering test coverage, a distinct
                        # concern from the tour mandate -- it must NOT also
                        # satisfy this check on its own. Bypassing both
                        # requires both tags side-by-side, so only a real
                        # tour reference or the tour-specific bypass count
                        # here.
                        if (
                            "[@ANCHOR:" in raw_text
                            or "burn-ignore-tour" in raw_text
                        ):
                            has_tour = True
                    if not has_tour:
                        errors_found.append(
                            f"Line {node.lineno}: UI TOUR MANDATE VIOLATION: All XML views (\x3crecord model='ir.ui.view'\x3e) and templates must be tested by a UI tour (include an '\x3c!-- [@ANCHOR: COMM_...] --\x3e' comment linking to the tour) or explicitly bypassed using '\x3c!-- burn-ignore-tour --\x3e' if a tour is unjustified (see ADR 0076 for when this is a justified exception; note this is distinct from 'audit-ignore-view', which covers backend view-rendering test coverage, not the tour mandate -- both tags must be present side-by-side if bypassing both)."
                        )
                    if node.attrs.get("inherit_id") in (
                        "website.snippet_options",
                        "web_editor.snippet_options",
                    ):
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL DEPRECATION: snippet_options inheritance is highly volatile/removed in Odoo 19. Do not use it."
                        )
                if (
                    filename.endswith(".xml")
                    and node.tag == "form"
                    and str(node.attrs.get("method", "")).lower() == "post"
                ):
                    has_csrf_token = any(
                        child.tag == "input" and child.attrs.get("name") == "csrf_token"
                        for child in node.walk()
                    )
                    if not has_csrf_token:
                        raw_text = "\n".join(
                            lines[max(0, node.lineno - 1) : node.end_lineno]
                        )
                        if "burn-ignore-csrf-token" not in raw_text:
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL CSRF: \x3cform method=\"post\"\x3e has no "
                                "\x3cinput type=\"hidden\" name=\"csrf_token\" t-att-value=\"request.csrf_token()\"/\x3e "
                                "-- every real submission of this form will be rejected by Odoo's own "
                                "CSRF protection (a route with website=True defaults to csrf enforcement "
                                "on POST). If this form is submitted purely via JS with its own "
                                "X-CSRF-Token header instead of a hidden input, add "
                                "'\x3c!-- burn-ignore-csrf-token --\x3e' inside the \x3cform\x3e with a comment "
                                "citing where that header is set."
                            )
                if (
                    node.tag == "record"
                    and node.attrs.get("model") in ("ir.rule", "res.groups")
                    and not any(
                        anc.tag == "data"
                        and anc.attrs.get("noupdate") in ("1", "True", "true")
                        for anc in node.get_ancestors()
                    )
                ):
                    errors_found.append(
                        f"Line {node.lineno}: CRITICAL SECURITY: \x3crecord\x3e must be inside noupdate data block."
                    )
                if node.tag == "record":
                    model_name = node.attrs.get("model")
                    if model_name == "ir.rule":
                        domain_force = None
                        perm_write = False
                        perm_unlink = False
                        for child in node.children:
                            if child.tag == "field":
                                fname = child.attrs.get("name")
                                if fname == "domain_force":
                                    domain_force = child.text
                                elif fname == "perm_write" and (child.attrs.get("eval") in ("1", "True", "true") or child.text in ("1", "True", "true")):
                                    perm_write = True
                                elif fname == "perm_unlink" and (child.attrs.get("eval") in ("1", "True", "true") or child.text in ("1", "True", "true")):
                                    perm_unlink = True
                        if domain_force and "publish_to_public" in domain_force and (perm_write or perm_unlink):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL SECURITY: ir.rule grants write/unlink permissions alongside public read access (publish_to_public). Split into separate read and write rules."
                            )

                    defined_fields = {
                        child.attrs.get("name")
                        for child in node.children
                        if child.tag == "field"
                    }

                    mandatory_model_fields = {
                        "res.users": {
                            "name",
                            "login",
                            "company_id",
                            "company_ids",
                            "notification_type",
                        },
                        "ir.rule": {"name", "model_id"},
                        "ir.model.access": {"name", "model_id", "group_id"},
                        "ir.ui.view": {"name", "model"},
                        "ir.actions.act_window": {"name", "res_model"},
                        "ir.cron": {"name", "model_id", "user_id"},
                        "res.groups": {"name"},
                        "res.company": {"name"},
                        "res.partner": {"name"},
                    }

                    # A record `id` containing a "." (e.g. "base.group_user")
                    # names an ALREADY-EXISTING record from another module's
                    # own namespace, not a new one this module is creating --
                    # the standard Odoo idiom for extending a base record
                    # in-place (e.g. appending to a base group's implied_ids)
                    # writes only the fields being changed, not every field
                    # the record needed at its own original creation. Odoo
                    # itself never uses a dotted id to (re-)create a record
                    # in its own module's namespace (confirmed empirically:
                    # no module in this codebase's own security/data XML
                    # declares a `<record id="ITS_OWN_module.xxx">`), so this
                    # is a safe, narrow exemption, not a loosening that could
                    # mask a genuinely new, genuinely incomplete record.
                    record_id = node.attrs.get("id", "")
                    is_external_record_update = "." in record_id

                    if model_name in mandatory_model_fields and not is_external_record_update:
                        required = mandatory_model_fields[model_name]
                        missing = required - defined_fields
                        if missing:
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL XML DATA INTEGRITY: \x3crecord model='{model_name}'\x3e is missing mandatory fields required in Odoo 19: {', '.join(missing)}. This causes silent installation failures."
                            )

                    if model_name == "res.users" and any(
                        anc.tag == "data"
                        and anc.attrs.get("noupdate") in ("1", "True", "true")
                        for anc in node.get_ancestors()
                    ):
                        warnings_found.append(
                            f"Line {node.lineno}: [%AUDIT] RECORD UPDATE: \x3crecord model='res.users'\x3e is inside a noupdate='1' block. If this service account requires updates in the future, Odoo will ignore them."
                        )

                    # Odoo silently falls back to auto-resolving the default
                    # view by model+view_type when an ir.actions.act_window
                    # has no explicit view_id/view_ids, which means the live
                    # view's id can legitimately appear nowhere else in the
                    # repo as text -- a real, undressed blind spot in
                    # hams_shared/tools/check_dead_code.py (confirmed on
                    # ham_aprs's 3 station views). The rule catches this instead of trying to model
                    # Odoo's resolution algorithm as a heuristic, so every
                    # action can be filled in explicitly and the dead-code
                    # checker no longer needs to guess. Old-style actions
                    # that pin each view via a satellite
                    # ir.actions.act_window.view record (act_window_id ref)
                    # rather than an inline view_id/view_ids field are
                    # legitimate too -- cross-referenced against
                    # ACT_WINDOW_VIEW_REFS at the end of main(), since that
                    # satellite record can live in a different file or
                    # appear later in file-walk order than the action
                    # itself.
                    if model_name == "ir.actions.act_window":
                        action_xml_id = node.attrs.get("id")
                        has_view_id = any(
                            child.tag == "field"
                            and child.attrs.get("name") == "view_id"
                            for child in node.children
                        )
                        has_view_ids = any(
                            child.tag == "field"
                            and child.attrs.get("name") == "view_ids"
                            for child in node.children
                        )
                        # Older Odoo pattern, used in
                        # ham_logbook/views/ham_qso_views.xml's
                        # action_ham_qso_qsl_dashboard: a "views" field
                        # (not "view_ids") holding an eval'd list of
                        # (view_id_ref, view_type) tuples, e.g.
                        # eval="[(ref('view_x_tree'), 'list'),
                        # (ref('view_x_form'), 'form')]". A third real,
                        # explicit way to pin views, alongside view_id and
                        # view_ids -- must not be flagged as unpinned.
                        has_views = any(
                            child.tag == "field"
                            and child.attrs.get("name") == "views"
                            for child in node.children
                        )
                        # The escape hatch this rule advertises is an XML
                        # comment (<!-- audit-ignore-view-resolution -->),
                        # not a same-line Python-style '#' comment -- XML's
                        # own record tags can't carry a trailing '#'
                        # comment, so it has to be a sibling comment node,
                        # found the same way every other audit-ignore-*
                        # lookback in this file finds one (see
                        # _xml_audit_lookback_start's own docstring).
                        lookback_start = _xml_audit_lookback_start(node)
                        raw_text = "\n".join(
                            lines[
                                max(0, lookback_start) : min(
                                    len(lines), node.end_lineno + 1
                                )
                            ]
                        )
                        is_ignored = (
                            "audit-ignore-view-resolution" in raw_text
                            or "burn-ignore" in raw_text
                        )
                        if (
                            action_xml_id
                            and not (has_view_id or has_view_ids or has_views)
                            and not is_ignored
                        ):
                            # Keyed on (filepath, id), not the bare id --
                            # two modules can legitimately both define an
                            # action with the same short xml id (e.g.
                            # "action_settings"), and a bare-id key would
                            # silently drop one finding when the second
                            # overwrites the first.
                            ACT_WINDOW_ACTIONS[(filepath, action_xml_id)] = {
                                "file": filepath,
                                "line": node.lineno,
                                "xml_id": action_xml_id,
                            }
                    if model_name == "ir.actions.act_window.view":
                        for child in node.children:
                            if (
                                child.tag == "field"
                                and child.attrs.get("name") == "act_window_id"
                            ):
                                ref = child.attrs.get("ref")
                                if ref:
                                    ACT_WINDOW_VIEW_REFS.add(ref)

                if node.tag == "record" and node.attrs.get("model") == "ir.rule":
                    has_group = any(
                        child.tag == "field" and child.attrs.get("name") == "groups"
                        for child in node.children
                    )
                    if not has_group:
                        # A deliberately global ir.rule is a real, narrow
                        # exception, not the common case this check exists to
                        # catch (an accidentally-omitted `groups` field on
                        # what should have been a group-scoped rule): see
                        # ham_crm_security/security/security_rules.xml's own
                        # crm_lead_block_portal, whose lengthy comment
                        # documents exactly why it must be global to close a
                        # real disjoint-groups gap a group-scoped rule can't
                        # close. Same burn-ignore lookback as the
                        # act_window/views check just above.
                        lookback_start = _xml_audit_lookback_start(node)
                        raw_text = "\n".join(
                            lines[
                                max(0, lookback_start) : min(
                                    len(lines), node.end_lineno + 1
                                )
                            ]
                        )
                        if "burn-ignore" not in raw_text:
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL SECURITY: ir.rule must specify a 'groups' field. Global rules (no group) are deprecated and banned."
                            )
                    for child in node.children:
                        if (
                            child.tag == "field"
                            and child.attrs.get("name") == "model_id"
                        ):
                            ref = child.attrs.get("ref", "")
                            financial_models = [
                                "model_res_partner_bank",
                                "model_account_tax",
                                "model_res_company",
                                "model_account_move",
                                "model_account_payment",
                                "model_payment_token",
                                "model_payment_transaction",
                                "model_account_journal",
                            ]
                            if ref in financial_models:
                                errors_found.append(
                                    f"Line {node.lineno}: CRITICAL FINANCIAL EXPOSURE: Creating ir.rule for '{ref}' is strictly forbidden."
                                )
                if node.tag == "xpath" and node.attrs.get("position") not in (
                    "inside",
                    "replace",
                    "before",
                    "after",
                    "attributes",
                ) and not (
                    # Odoo moves the matched node only when it is a direct child of a replace/before/after/inside spec: at the top
                    # level "move" is an invalid position, and nested deeper in new content it stays a literal <xpath> element.
                    node.attrs.get("position") == "move"
                    and node.parent is not None
                    and node.parent.attrs.get("position") in ("inside", "replace", "before", "after")
                ):
                    errors_found.append(f"Line {node.lineno}: INVALID XPATH position.")
                if node.tag == "field" and "name" not in node.attrs:
                    errors_found.append(
                        f"Line {node.lineno}: CRITICAL XML missing name."
                    )
                if "t-raw" in node.attrs:
                    errors_found.append(f"Line {node.lineno}: CRITICAL XSS: use t-out.")
                if "t-esc" in node.attrs:
                    errors_found.append(
                        f"Line {node.lineno}: CRITICAL DEPRECATION: t-esc is banned. Use t-out."
                    )
                if "attrs" in node.attrs:
                    errors_found.append(
                        f"Line {node.lineno}: CRITICAL DEPRECATION: The 'attrs' attribute was removed in Odoo 17+. Use invisible, readonly, and required directly."
                    )
                if node.attrs.get("t-name") == "kanban-box":
                    errors_found.append(
                        f'Line {node.lineno}: CRITICAL DEPRECATION: t-name="kanban-box" is banned in Odoo 19. Use t-name="card".'
                    )
                if node.attrs.get("data-snippet", "").startswith("s_dynamic_snippet"):
                    if (
                        "data-filter-id" not in node.attrs
                        or "data-template-key" not in node.attrs
                    ):
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL OWL 2 CRASH: Dynamic snippets ({node.attrs.get('data-snippet')}) must explicitly declare 'data-filter-id' and 'data-template-key' to prevent InteractionService null pointer crashes on empty datasets."
                        )
                if node.tag == "group" and (
                    node.attrs.get("expand") == "0" or "string" in node.attrs
                ):
                    errors_found.append(
                        f'Line {node.lineno}: CRITICAL DEPRECATION: \x3cgroup expand="0"\x3e and \x3cgroup string="..."\x3e are banned in Odoo 19. Odoo 19 requires clean group tags.'
                    )
                if node.tag == "xpath" and "expr" in node.attrs:
                    expr = str(node.attrs.get("expr", ""))
                    if ".." in expr or re.search(
                        r"//[a-zA-Z0-9_]+\[\s*[a-zA-Z0-9_]+\[@", expr
                    ):
                        errors_found.append(
                            f"Line {node.lineno}: FRAGILE XPATH: Parent axis traversals (..) and complex container predicates are banned."
                        )

                # WCAG Accessibility Enforcement
                if node.tag == "i":
                    cls = str(node.attrs.get("class", ""))
                    if "fa " in cls or "fa-" in cls or "oi " in cls or "oi-" in cls:
                        if not any(
                            k in node.attrs
                            for k in ("title", "aria-label", "aria-hidden")
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL ACCESSIBILITY (WCAG): Icon \x3ci\x3e tags with '{cls}' must have 'title', 'aria-label', or 'aria-hidden=\"true\"'."
                            )

                if node.tag == "img":
                    # False positive: QWeb's own dynamic-attribute
                    # syntax (t-att-alt="expr" / t-attf-alt="...#{...}") genuinely sets the
                    # real HTML alt attribute at render time -- ham_profile/views/
                    # member_profile_templates.xml's own badge <img> already had a real,
                    # meaningful t-att-alt (the badge's own name) and was flagged anyway,
                    # since this check only ever looked for the literal static "alt" key.
                    if not any(
                        k in node.attrs for k in ("alt", "t-att-alt", "t-attf-alt")
                    ):
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL ACCESSIBILITY (WCAG): \x3cimg\x3e tags must have an 'alt' attribute."
                        )

                if node.tag in ("button", "a"):
                    if not any(
                        k in node.attrs for k in ("title", "aria-label", "string")
                    ):
                        # Only warn if it's completely empty of text as well (ignoring deep QWeb evaluation complexity for the warning)
                        if not (node.text and node.text.strip()) and not node.children:
                            warnings_found.append(
                                f"Line {node.lineno}: [%AUDIT] ACCESSIBILITY (WCAG): Empty \x3c{node.tag}\x3e tag lacks 'string', 'title', or 'aria-label'."
                            )

                if node.tag == "field":
                    record_anc = next(
                        (anc for anc in node.get_ancestors() if anc.tag == "record"),
                        None,
                    )
                    model = record_anc.attrs.get("model") if record_anc else None
                    field_name = node.attrs.get("name")
                    ref_val = str(node.attrs.get("ref", ""))
                    eval_val = str(node.attrs.get("eval", ""))

                    if model == "res.groups" and field_name == "users":
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL BIAS TRAP: use user_ids."
                        )
                    if model == "res.groups" and field_name == "category_id":
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL SECURITY CATEGORY: category_id is banned for res.groups. Use privilege_id."
                        )
                    if model == "res.groups" and field_name == "privilege_id":
                        if "base.module_category_" in ref_val:
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL SECURITY PRIVILEGE: 'privilege_id' cannot reference standard Odoo categories like '{ref_val}'. It must point to a 'res.groups.privilege' record."
                            )
                    if model == "res.users" and field_name == "groups_id":
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL BIAS TRAP: groups_id is banned for res.users. Use group_ids."
                        )

                    # Inappropriate Data Assignment Traps
                    if field_name in ("user_id", "user_ids"):
                        if "base.group_" in ref_val or "base.group_" in eval_val:
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a group to a user field '{field_name}'."
                            )
                        if (
                            "base.partner_" in ref_val
                            or "base.partner_" in eval_val
                            or "base.main_partner" in ref_val
                            or "base.main_partner" in eval_val
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a partner to a user field '{field_name}'."
                            )

                    if field_name in ("group_id", "group_ids", "groups"):
                        if "base.user_" in ref_val or "base.user_" in eval_val:
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a user to a group field '{field_name}'."
                            )
                        if (
                            "base.module_category_" in ref_val
                            or "base.module_category_" in eval_val
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a module category to a group field '{field_name}'."
                            )

                    if field_name in ("company_id", "company_ids"):
                        if (
                            "base.user_" in ref_val
                            or "base.user_" in eval_val
                            or "base.group_" in ref_val
                            or "base.group_" in eval_val
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a user or group to a company field '{field_name}'."
                            )

                    if field_name in ("partner_id", "partner_ids"):
                        if (
                            "base.user_" in ref_val
                            or "base.user_" in eval_val
                            or "base.group_" in ref_val
                            or "base.group_" in eval_val
                            or "base.module_category_" in ref_val
                            or "base.module_category_" in eval_val
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a user, group, or category to a partner field '{field_name}'."
                            )

                    if field_name == "model_id":
                        if (
                            "base.group_" in ref_val
                            or "base.user_" in ref_val
                            or "base.module_category_" in ref_val
                            or "base.partner_" in ref_val
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a non-model reference to a 'model_id' field '{field_name}'."
                            )

                    if field_name in (
                        "active",
                        "sequence",
                        "is_published",
                        "color",
                        "priority",
                    ):
                        if ref_val:
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Using 'ref' on primitive/boolean/integer field '{field_name}'. Use 'eval' or node text instead."
                            )

                    if model == "ir.cron" and field_name == "user_id":
                        if (
                            "base.user_root" in ref_val
                            or "base.user_admin" in ref_val
                            or "base.user_root" in eval_val
                            or "base.user_admin" in eval_val
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL ZERO-SUDO VIOLATION: ir.cron cannot be assigned to base.user_root or base.user_admin. You MUST use a dedicated service account."
                            )

                    if field_name and field_name.endswith("_ids") and eval_val:
                        eval_stripped = eval_val.replace(" ", "")
                        if (
                            eval_stripped.startswith("[")
                            and not eval_stripped.startswith("[(6,")
                            and not eval_stripped.startswith("[(4,")
                            and not eval_stripped.startswith("[(5,")
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a raw list to an x2many field '{field_name}'. You MUST use Odoo ORM commands (e.g., [(6, 0, [...])])."
                            )

                    if ref_val and ref_val.isdigit():
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL TYPE MISMATCH: 'ref' attribute must be an XML ID string, not a hardcoded numeric ID '{ref_val}'."
                        )

                    if eval_val and any(
                        bad in eval_val for bad in ("__import__", "exec(", "eval(")
                    ):
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL SECURITY: Dangerous built-in execution detected in 'eval' expression."
                        )

                    if model == "ir.actions.act_window" and field_name == "type":
                        node_text = node.text.strip() if node.text else ""
                        if node_text and node_text != "ir.actions.act_window":
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: 'type' for ir.actions.act_window must be 'ir.actions.act_window'."
                            )

                    if field_name in ("employee_id", "employee_ids"):
                        if "base.user_" in ref_val or "base.user_" in eval_val:
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Assigning a user to an employee field '{field_name}'."
                            )

                if node.tag == "record":
                    model_name = node.attrs.get("model", "")
                    if "_" in model_name and "." not in model_name:
                        if model_name.startswith(
                            (
                                "res_",
                                "ir_",
                                "account_",
                                "mail_",
                                "website_",
                                "crm_",
                                "sale_",
                            )
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL TYPE MISMATCH: Odoo models use dots, not underscores. Found '{model_name}'. Did you mean '{model_name.replace('_', '.', 1)}'?"
                            )

                # A "#comment" node's own text lives under attrs["text"] in this parser's data
                # model (see XMLNode's own doc/construction above) -- excluded here for the same
                # reason line 2697's own `if node.tag != "#comment":` guard exists: a comment can
                # never execute, so "request.env" appearing in one is prose discussing real code
                # elsewhere (a false positive in
                # ham_classifieds/security/security_rules.xml, an adversarial-review comment that
                # happens to mention "request.env" while describing a Python controller), never a
                # genuine SSTI vector -- no audit-ignore judgment call needed, just exclude it.
                has_request_env = node.tag != "#comment" and (
                    any("request.env" in str(v) for v in node.attrs.values())
                    or ("request.env" in node.text if node.text else False)
                )
                if has_request_env:
                    # `request.env` in a QWeb template attribute or text is only a real SSTI
                    # vector when the expression itself is reachable by untrusted input (a
                    # template string built from user/DB-editable content, then compiled and
                    # evaluated) -- a static, developer-authored `t-set`/`t-att-*`/`t-out`
                    # expression referencing `request.env` (e.g. a server-side computed value
                    # like `_get_service_uid(...)`) is exactly as safe as any other Python
                    # expression in this same, git-reviewed file, and this static AST pass has
                    # no way to tell the two apart -- confirmed false positive in
                    # ham_club_management/views/website_club_ad_templates.xml's own
                    # audit-ignore-view/audit-ignore-xpath-covered service-account pattern. Same
                    # escape hatch shape as every other rule in this file that can have a
                    # reviewed, legitimate exception (audit-ignore-weak-random,
                    # audit-ignore-catch-all, audit-ignore-cron, etc.) rather than silently
                    # deleting the check, which a genuine SSTI vector still needs.
                    lookback_start = _xml_audit_lookback_start(node)
                    raw_text = "\n".join(
                        lines[
                            max(0, lookback_start) : min(
                                len(lines), node.end_lineno + 1
                            )
                        ]
                    )
                    if "audit-ignore-ssti" not in raw_text:
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL SSTI: Using 'request.env' inside QWeb templates exposes the database to Remote Code Execution. If this is a static, developer-authored expression with no reachable untrusted input (not a template string built from user/DB-editable content), add '# audit-ignore-ssti' with a comment citing the evidence, plus a tracing anchor."
                        )
                # Same "#comment" exclusion as the SSTI check above, and for the identical
                # reason: a comment's own text lives under attrs["text"] in this parser's data
                # model, so this loop would otherwise treat prose inside a comment (e.g. one
                # discussing the very deprecation this rule flags) as a real attribute value.
                if node.tag != "#comment":
                    for k, v in node.attrs.items():
                        v_str = str(v)
                        if (
                            ".state" in v_str
                            and ("open" in v_str or "closed" in v_str)
                            and ("==" in v_str or "!=" in v_str)
                        ):
                            errors_found.append(
                                f"Line {node.lineno}: CRITICAL DEPRECATION: survey.survey 'state' field was removed in Odoo 19. Use 'active' (Boolean)."
                            )
                if node.text:
                    if (
                        ".state" in node.text
                        and ("open" in node.text or "closed" in node.text)
                        and ("==" in node.text or "!=" in node.text)
                    ):
                        errors_found.append(
                            f"Line {node.lineno}: CRITICAL DEPRECATION: survey.survey 'state' field was removed in Odoo 19. Use 'active' (Boolean)."
                        )

                if node.tag == "record" and node.attrs.get("model") == "ir.cron":
                    # Real structural boundary, not a magic-number lookback
                    # -- see _xml_audit_lookback_start()'s own docstring.
                    # Also can't accidentally pull in a DIFFERENT
                    # <record>'s own comment when multiple ir.cron records
                    # share one <data> block (confirmed this happens for
                    # real: cloudflare/data/cron.xml,
                    # user_websites/data/user_websites_data.xml both have
                    # 2-3 ir.cron siblings under the same parent).
                    lookback_start = _xml_audit_lookback_start(node)
                    raw_text = "\n".join(
                        lines[
                            max(0, lookback_start) : min(
                                len(lines), node.end_lineno + 1
                            )
                        ]
                    )
                    if "audit-ignore-cron" not in raw_text:
                        warnings_found.append(
                            f"Line {node.lineno}: [%AUDIT] CRON ARCHITECTURE: Ensure the Python method implements stateless batching via _trigger()."
                        )
                if node.tag == "xpath":
                    # Real structural boundary, not a magic-number lookback
                    # -- see _xml_audit_lookback_start()'s own docstring.
                    # A fixed 2-line window was too narrow whenever an
                    # audit-ignore-xpath comment sits above other stacked
                    # comments (e.g. an [@ANCHOR: ...] line and an
                    # audit-ignore-view line) rather than immediately
                    # before the <xpath> tag -- a false positive
                    # seen in
                    # ham_init/data/site_cleanup_data.xml's
                    # hams_minimal_footer template.
                    lookback_start = _xml_audit_lookback_start(node)
                    raw_text = "\n".join(
                        lines[
                            max(0, lookback_start) : min(
                                len(lines), node.end_lineno + 1
                            )
                        ]
                    )
                    if "audit-ignore-xpath" not in raw_text:
                        warnings_found.append(
                            f"Line {node.lineno}: [%AUDIT] XPATH RENDERING: All \x3cxpath\x3e injections must be proven to render correctly."
                        )
        except (SyntaxError, OSError, xml.parsers.expat.ExpatError) as e:
            errors_found.append(f"CRITICAL XML AST ERROR: {e}")

    if filename.endswith(".js") and ("tour" in filename or "tours" in filepath):
        js_tour_rules = [
            (
                r"trigger:\s*['\"`]button\[name=[^\]]+\]['\"`][^}]+run:\s*['\"`]click['\"`]\s*\}[\s\]\),;]*$",
                f"CRITICAL JS TOUR DIRTY FORM: The tour '{filename}' appears to end immediately after clicking an action button. It MUST explicitly wait for an RPC resolution (e.g., a verifiable DOM field state change) in a subsequent step to prevent a dirty form crash.",
            ),
            (
                r"window\.(confirm|alert)\s*\(",
                f"CRITICAL JS TOUR DIALOG: Tour '{filename}' contains an execution of window.confirm or window.alert. This will freeze the headless browser. You MUST override it (e.g., window.confirm = () => true;) in a separate step targeting 'body' before clicking the trigger.",
            ),
            (
                r"trigger:\s*['\"`]\.(modal-dialog|modal-content)['\"`][^}]+run:\s*['\"`][a-zA-Z]+['\"`]",
                f"CRITICAL JS TOUR MODAL: Tour '{filename}' attempts to perform an action (run: '...') directly on '.modal-dialog' or '.modal-content'. These must be used strictly as empty DOM polling steps (run: function() {{}}) to wait for the modal to render. Use '.modal-body' for neutral clicks.",
            ),
            (
                r"expectUnloadPage:\s*true[^}]+run:\s*(?:function|\(\)\s*=>)|run:\s*(?:function|\(\)\s*=>)[^}]+expectUnloadPage:\s*true",
                f"CRITICAL JS TOUR UNLOAD: Tour '{filename}' uses 'expectUnloadPage: true' alongside a custom JS closure for 'run'. This breaks Odoo's native unload event binding. You MUST use the native Odoo helper \"run: 'click'\" when expecting a page unload.",
            ),
            (
                r"run:\s*['\"`]edit[^}]*\}\s*\]\s*\.\s*concat\(\s*TourUtils\.safeSave",
                f"CRITICAL JS TOUR DOM BLUR: Tour '{filename}' calls TourUtils.safeSave() immediately after an 'edit' step. You MUST inject a neutral 'click away' step (e.g., trigger: '.o_form_sheet' or '.modal-body', run: 'click') before saving to ensure DOM blur events fire and prevent dirty form race conditions.",
            ),
            (
                r"run:\s*['\"`]edit[^}]+}\s*,\s*\{\s*(?:content:\s*['\"`][^'\"`]+['\"`]\s*,\s*)?trigger:\s*['\"`]button\[name=",
                f"CRITICAL JS TOUR DOM BLUR: Tour '{filename}' attempts to click a backend action button immediately after an 'edit' step. You MUST inject a neutral 'click away' step (e.g., trigger: '.o_form_sheet' or '.modal-body', run: 'click') to force the DOM blur event before the RPC fires.",
            ),
            (
                r"trigger:\s*['\"`]button\[name=[^\]]+\]['\"`][^}]+run:\s*['\"`]click['\"`]\s*\}[^\]]+trigger:\s*['\"`]\.o_notification['\"`]",
                f"CRITICAL JS TOUR RPC RESOLUTION: Tour '{filename}' clicks an action button and immediately waits for '.o_notification'. Backend methods returning 'True' (form reloads) DO NOT spawn notifications. Wait for a verifiable DOM state change (e.g., '.o_field_widget[name=\"...\"]:not(.o_field_empty)') instead.",
            ),
            (
                r"\{(?![^{}]*expectUnloadPage:\s*true)(?=[^{}]*run:\s*['\"`]click['\"`])[^{}]*trigger:\s*['\"`][^'\"`]*type=[\"']submit[\"'][^'\"`]*['\"`][^{}]*\}",
                f"CRITICAL JS TOUR UNLOAD EXPECTATION: Tour '{filename}' clicks a 'type=\"submit\"' button but lacks 'expectUnloadPage: true'. Form submissions trigger hard browser reloads. You MUST declare this flag to prevent the tour runner from crashing on the beforeUnload event.",
            ),
        ]
        for pattern, msg in js_tour_rules:
            for match in re.finditer(pattern, content, re.DOTALL):
                lineno = content[: match.start()].count("\n") + 1
                errors_found.append(f"Line {lineno}: {msg}")

    if filename.startswith("test_") and filename.endswith(".py"):
        FOUND_TEST_CONTENTS[filepath] = content

    # Odoo's asset bundler only ever picks up JS from a module's static/
    # directory -- a tool config file living outside one (eslint.config.js,
    # webpack.config.js, etc.) is never bundled and can't carry the pragma
    # at all. Seen as a false positive on hams_shared/eslint.config.js.
    if filename.endswith(".js") and "/static/" in filepath.replace(os.sep, "/"):
        has_pragma = False
        code_started = False
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if not stripped:
                continue
            if "/** @odoo-module **/" in stripped or "/** @odoo-module" in stripped:
                has_pragma = True
                break
            if (
                not stripped.startswith("//")
                and not stripped.startswith("/*")
                and not stripped.startswith("*")
            ):
                code_started = True
                break
        if code_started and not has_pragma:
            errors_found.append(
                "Line 1: CRITICAL ASSET BUNDLER: JavaScript file is missing the `/** @odoo-module **/` pragma at the absolute top of the file. Native imports will fail."
            )

    if filename.endswith(".py"):
        ast_errs, ast_warns = check_ast_vulnerabilities(
            filepath, content, lines, is_odoo_module
        )
        for lineno, msg in ast_errs:
            code_snippet = lines[lineno - 1].strip() if lineno <= len(lines) else ""
            errors_found.append(
                f"Line {lineno} (AST): {msg}\n      Code: `{code_snippet}`"
            )
        for lineno, msg in ast_warns:
            code_snippet = lines[lineno - 1].strip() if lineno <= len(lines) else ""
            warnings_found.append(
                f"Line {lineno} (AST): {msg}\n      Code: `{code_snippet}`"
            )

    # Protect against AI meta-editing failures
    if (
        filename == "LLM_LINTER_GUIDE.md"
        and "CRITICAL BIAS TRAP: Odoo 18+ normalized the res.users groups relation to 'group_ids'."
        not in content
    ):
        errors_found.append(
            "AI SUMMARIZATION BIAS TRAP: LLM_LINTER_GUIDE.md was truncated or summarized. All rules must be preserved."
        )

    in_py_multiline = False
    py_multiline_marker = None
    # Which line rules apply to this file depends on its path only, never on a line: decide it
    # once per file. (It was a `re.search(ext_pattern, path)` per rule per line, 8 million
    # string-pattern searches in one scan of hams_open; same rules, same order, same findings.)
    _norm_path = _repo_relative_rule_path(filepath)
    _general_rules = [
        (regex, msg)
        for ext_pattern, regex, msg in GENERAL_ERROR_RULES
        if re.search(ext_pattern, _norm_path)
    ]
    _odoo_rules = (
        [
            (regex, msg)
            for ext_pattern, regex, msg in ODOO_ERROR_RULES
            if re.search(ext_pattern, _norm_path)
        ]
        if is_odoo_module
        else []
    )
    _warning_rules = [
        (regex, msg)
        for ext_pattern, regex, msg in WARNING_RULES
        if re.search(ext_pattern, _norm_path)
    ]
    for line_num, line in enumerate(lines, 1):
        stripped = line.strip()

        # Checked here, before the pure-comment skip below, because it only
        # ever matches a comment-only line -- see REMOVED_COMMENT_RULE_REGEX's
        # own definition for why it can't live in GENERAL_ERROR_RULES.
        # Excludes the line where "removed" is the wrapped continuation of a
        # sentence the PREVIOUS comment line started (confirmed as a real
        # false-positive shape: a multi-line prose comment whose word-wrap
        # happens to put "removed" first on its own line, mid-sentence,
        # with no tombstone intent) -- if the previous line is the same
        # marker and doesn't end in sentence-final punctuation, treat this
        # line as that continuation and don't flag it.
        if REMOVED_COMMENT_RULE_REGEX.search(stripped) and "burn-ignore" not in line:
            marker = "#" if stripped.startswith("#") else "//"
            prev_stripped = lines[line_num - 2].strip() if line_num >= 2 else ""
            prev_is_continuing_comment = prev_stripped.startswith(
                marker
            ) and not prev_stripped.rstrip().endswith((".", "!", "?", ":", ";"))
            if not prev_is_continuing_comment:
                errors_found.append(
                    f"Line {line_num}: {REMOVED_COMMENT_RULE_MSG}\n      Code: `{stripped}`"
                )

        if filename.endswith(".py"):
            if not in_py_multiline:
                if '"""' in line or "'''" in line:
                    marker = '"""' if '"""' in line else "'''"
                    if line.count(marker) % 2 != 0:
                        in_py_multiline, py_multiline_marker = True, marker
                    continue
            else:
                if py_multiline_marker in line:
                    in_py_multiline, py_multiline_marker = False, None
                continue
            if stripped.startswith("#"):
                continue

        if filename.endswith(".js") and stripped.startswith("//"):
            continue
        if filename.endswith(".xml") and stripped.startswith("\x3c!--"):
            continue

        # Word-boundaried, not a bare substring search: a real `# noqa` /
        # `// noqa` suppression comment always has "noqa" as its own token.
        # A bare substring match also fires on any line containing a long
        # unbroken run of non-code text -- confirmed against a real false
        # positive: ham_training/data/review_ham_tech.html embeds base64
        # image blobs, and "noqa" turns up by pure alphabet coincidence
        # inside several of them (e.g. "...KNoQAImLyor...", no boundary on
        # either side), which the old bare-substring check flagged as 57
        # separate "linter evasion" errors in a file that contains no
        # actual noqa comment at all.
        if _NOQA_REGEX.search(line):
            if "noqa: e402" in line.lower():
                pass  # Exception allowed for sys.path injections in isolated daemon tests
            elif "burn-ignore-noqa-example" in line:
                # A Python string literal (embedded `\n` escapes, not real newlines) feeding
                # a fixture into a test of this exact noqa-ban rule itself -- e.g.
                # test_check_burn_list.py's own `content = "import unused_module  # noqa\n"`.
                # It's all on one physical source line, so the multi-line-docstring skip above
                # never applies, and the outer scan (this file scanning itself) sees a literal
                # "# noqa" substring in real, uncommented Python source. See
                # test_noqa_comment_is_forbidden_linter_evasion for why this exact fixture
                # shape is required to prove the rule's own detection logic works.
                pass
            else:
                errors_found.append(
                    f"Line {line_num}: CRITICAL LINTER EVASION: Use of 'noqa' is strictly forbidden.\n      Code: `{stripped}`"
                )

        # False positive: a genuinely bare `# burn-ignore: <reason>`
        # comment (no hyphenated tag name at all -- the always-allowed generic form
        # add_error()/add_warning() already recognize via _GENERIC_BURN_IGNORE_REGEX's own
        # `burn-ignore(?!-)` negative lookahead) used to be flagged as UNAUTHORIZED BYPASS
        # here too, since a bare substring check can't distinguish "burn-ignore: some prose"
        # from "burn-ignore-madeUpTagName", and the two mechanisms had never been made to
        # agree. Only fire when a HYPHENATED tag attempt is actually present.
        if re.search(r"burn-ignore-[A-Za-z]", line) and not any(
            allowed in line
            for allowed in [
                "burn-ignore-financial",
                "burn-ignore-tour",
                "burn-ignore-csrf-token",
                "burn-ignore-sudo",
                # Suppresses CRITICAL HARDCODED CREDENTIAL DEFAULT (GENERAL_ERROR_RULES) for a
                # credential env read whose literal fallback is genuinely safe, e.g. a
                # test-only placeholder. Always give the reason after the tag.
                "burn-ignore-env",
                # Suppresses CRITICAL ROUTING DEPRECATION (below) for a /web/... string literal
                # that is not actually a navigation target to the deprecated bare /web/
                # entrypoint -- e.g. a cache-control prefix classifier that must match every
                # /web/* sub-route, including ones already excluded by this rule's own
                # login/signup/assets/static/tests/database/image/session/dataset allowlist.
                # A literal that IS a legitimate, undocumented /web/ sub-route (like /web/image/
                # or /web/session/) should instead be added to that allowlist directly. Always
                # give the reason after the tag.
                "burn-ignore-route",
                # Suppresses CRITICAL OWL DEPRECATION ("the raw 'rpc' service is deprecated...
                # unless explicitly burning this rule for a non-ORM controller") for a
                # useService("rpc") call whose target is a custom HTTP controller route (e.g.
                # /api/v1/...), not an ORM model method -- useService("orm") only calls
                # /web/dataset/call_kw/... and cannot reach a custom controller, so there is no
                # non-deprecated equivalent to migrate to. Always give the reason after the tag.
                "burn-ignore-rpc-non-orm",
                "burn-ignore-test-tags",
                "burn-ignore-pika",
                "burn-ignore-introspection",
                # A standalone verification script connecting to a
                # 127.0.0.1 server it spawned itself moments earlier in
                # the same process tree (e.g. `python3 -m http.server`)
                # -- the CRITICAL NETWORK HARDCODING rule's own concern
                # (a different service living in a different container in
                # multi-service Odoo test infra) genuinely doesn't apply:
                # parent and child share the same loopback regardless of
                # containerization. First used by ham_shack/tests/
                # verify_noise_xx_handshake.py.
                "burn-ignore-self-hosted-server",
                # A service's own default LISTEN/BIND address, not a client
                # connecting OUT to a hardcoded service location -- the
                # CRITICAL NETWORK HARDCODING rule's actual concern (Docker
                # networking making a bare loopback address resolve to the
                # wrong container when one service connects to ANOTHER) does
                # not apply to what interface a process listens on itself.
                # Loopback-by-default, explicit-env-var-widens is this
                # codebase's own established real convention
                # (hams_simulated_band/src/main.rs's own resolve_bind_addr(),
                # [@ANCHOR: resolve_bind_addr]) for exactly this reason: the
                # safer default for a daemon with no documented need for
                # direct external exposure. First used by
                # daemons/hams_config.py's own resolve_bind_addr() (centralizing what
                # adif_ingress/main.py and gdpr_csv_export/main.py had each
                # written inline) -- the literal lives in exactly this
                # one shared, tested definition, not repeated per caller.
                "burn-ignore-bind-address-default",
                # cloudflared's own ingress architecture: it runs on the
                # SAME host as the services it fronts and proxies traffic
                # from Cloudflare's edge back to them over loopback --
                # localhost is the architecturally correct target here,
                # not a container-to-container networking mistake. First
                # used by cloudflare/models/tunnel.py's ingress config and
                # tunnel_route.py's matching help text (seen as a
                # false positive: this codebase's own established
                # ingress rules genuinely route to
                # ssh://localhost:22 / http://localhost:8069).
                "burn-ignore-cloudflared-ingress",
                # A loopback-address comparison validating that an
                # INCOMING request's own real transport peer (request.
                # httprequest.remote_addr) is the local Cloudflare Tunnel
                # process, not a hardcoded OUTBOUND connection target --
                # the reverse direction from the CRITICAL NETWORK
                # HARDCODING rule's actual concern (Docker networking
                # making a bare loopback address resolve to the wrong
                # container when Odoo connects OUT to it). This
                # deployment is Tunnel-only (cloudflared runs on the SAME
                # host as Odoo, confirmed -- see
                # docs/bug_hunt_claims/hams_open/cloudflare/models/claims/cf_get_request_context.md),
                # so a loopback remote_addr genuinely IS "this request came
                # through our own tunnel," used to decide whether to trust
                # CF-Connecting-IP/X-Forwarded-For headers rather than to
                # connect anywhere. Distinct from
                # burn-ignore-cloudflared-ingress above (a Tunnel *ingress
                # config* URL target) and burn-ignore-relay-loopback (a
                # browser-redirect-URL allow-list) -- this is a
                # security-check comparison, not a connection or a
                # redirect target. First used by
                # zero_sudo/models/security_utils.py's
                # _get_trusted_client_ip().
                "burn-ignore-tunnel-peer-check",
                # GENERAL_ERROR_RULES matches raw line text, not AST --
                # a string literal used as search/replace *data* for
                # patching a vendored third-party file (e.g. a dict key
                # like 'try:\n    import x\nexcept ImportError:\n...'
                # passed to a find-and-replace helper) can contain the
                # literal text a rule is looking for without containing
                # any real code that rule concerns. First used by
                # hams_s3/scripts/install_oca_storage.py's OCA
                # storage_backend vendoring/patch script.
                #
                # Second use (hams_shared/tools/): the
                # identical shape for the CRITICAL AI LAZINESS: Catch-all AttributeError
                # rule, not just the soft-dependency one above -- test_check_burn_list.py's
                # own test_tools_directory_is_pruned_by_default_but_scanned_with_the_flag
                # deliberately writes a fixture string containing "except AttributeError:"
                # to a REAL temp file to prove the AttributeError rule still fires under
                # --scan-daemons-and-tools for tools/ paths (unlike the soft-dependency and
                # native-patch-decorator rules, this one is intentionally NOT tools/-scoped)
                # -- but that fixture string is written as a single physical Python source
                # line in THIS file, so the outer scan of test_check_burn_list.py's own
                # source trips on its own test data, the same "string literal describing a
                # violation is not the violation" shape as the OCA vendoring case above.
                "burn-ignore-vendor-patch-text",
                # A search()/search_count()/read_group() call inside a
                # per-company loop that ISN'T the ordinary repeated-query
                # N+1 pattern this rule exists to catch: the loop variable
                # is passed to .with_company(company) on each iteration,
                # which is what makes that company's records visible at
                # all under the module's own ir.rule when the calling
                # service account's own company_ids is scoped to a single
                # company. Collapsing this into one grouped call outside
                # the loop would require widening the service account's
                # company membership -- a real privilege-scoping decision,
                # not a mechanical query rewrite. First used by
                # user_websites/models/content_violation_report.py's
                # _cron_notify_pending_reports().
                "burn-ignore-company-scoped-loop",
                # `'storage.backend' in self.env` detecting whether OCA's
                # storage_backend addon is installed -- this is the one
                # legitimate use of the soft-dependency check's target
                # pattern: storage.backend is genuinely optional, installed
                # after the fact by hams_s3/scripts/install_oca_storage.py,
                # and hams_s3 must run identically whether or not an admin
                # has ever run that script. A hard __manifest__.py
                # dependency would force every hams_s3 install to also
                # vendor and install an OCA addon that may not even exist in
                # the tree, breaking that bootstrap flow entirely. This tag
                # covers only the presence check itself (`'x' in self.env`)
                # -- it does NOT cover .sudo() calls on the same lines,
                # which remain a real, unresolved privilege-architecture
                # question (see hams_s3/models/res_config_settings.py's own
                # comment). First used there.
                "burn-ignore-optional-oca-dep",
                # `'ham.dns.record' in self.env` (pager_duty/models/
                # pager_check.py's update_lets_encrypt_domains()): a
                # different legitimate soft-dependency shape than the OCA
                # one above -- ham_dns lives in hams_com, pager_duty lives
                # in hams_open, and a real __manifest__.py 'depends' entry
                # would mean hams_open can no longer be installed/tested
                # standalone without also checking out hams_com (checked
                # directly: every OTHER cross-referenced module name in any
                # hams_open manifest is itself defined inside hams_open --
                # this would be the first exception). The DNS auto-
                # configuration this guards is a pure convenience
                # integration on top of pager_duty's own real job (certbot-
                # renewal monitoring, which needs nothing from ham_dns at
                # all) -- not something pager_duty structurally needs to
                # function, so keeping it soft-optional rather than forcing
                # every pager_duty install to also vendor ham_dns is the
                # right tradeoff, not a workaround.
                "burn-ignore-optional-cross-repo-dep",
                # `_is_safe_redirect()`'s allow-list of literal hostnames a
                # relay-login redirect_uri may target -- this isn't Odoo (or
                # anything else) connecting OUT to a hardcoded service
                # address, which is the CRITICAL NETWORK HARDCODING rule's
                # actual concern (Docker networking making a bare loopback
                # address resolve to the wrong container). It's the reverse
                # direction entirely: validating that a URL the *browser*
                # supplies is safe to redirect the user's own browser to.
                # "localhost" belongs in the allow-list because it's
                # hams_local_relay's own real default OAuth-callback address
                # (activeRelayUrl defaults to http://localhost:7388 in
                # web_shack.js) -- the relay daemon runs on the same
                # physical machine as the browser initiating the redirect,
                # so there is no docker-compose network boundary between
                # them the way there is for odoo/redis/rabbitmq, and no
                # Docker DNS name could stand in for "this browser's own
                # machine" even in principle. First used by
                # ham_relay_bridge/controllers/auth.py's _is_safe_redirect()
                # and the localhost/localhost.evil.com test cases in
                # ham_relay_bridge/tests/test_relay_node.py.
                "burn-ignore-relay-loopback",
                # A deliberately global ir.rule (no `groups` field) closing a
                # real gap a group-scoped rule structurally can't close --
                # ham_crm_security/security/security_rules.xml's
                # crm_lead_block_portal, whose own multi-paragraph comment
                # documents why (a group-scoped always-false rule is OR-ed
                # with, not AND-ed against, any other permissive group rule
                # on the same model, so it can be silently out-voted; a
                # global rule is AND-ed with everything and can't be). The
                # "ir.rule must specify groups" check exists to catch an
                # accidentally-omitted groups field, not to forbid this
                # narrow, already-reviewed exception.
                "burn-ignore-global-rule",
                # A regression test proving a caller-supplied override_svc_uid
                # parameter is now REJECTED, not a real use of elevated
                # privilege -- see the SUPERUSER_ID check's own comment in
                # visit_Name/visit_ImportFrom for the full explanation.
                # First used by edge_routing/tests/test_routing_mixin.py.
                "burn-ignore-superuser-rejection-test",
                # skipTest() for a genuinely optional soft dependency not being
                # installed, mirroring production's own graceful degradation
                # (e.g. a signup-flow CAPTCHA that silently omits itself when its
                # soft-dependency module isn't present) -- the same conceptual
                # category as "burn-ignore-optional-oca-dep" above (an optional
                # module genuinely may not be installed), just for a test that
                # exercises that dependency directly rather than an `in self.env`
                # presence check. Does NOT cover skipping a test because it's
                # inconvenient, flaky, or slow to fix -- that's exactly the "AI
                # LAZINESS" this rule exists to catch, and remains forbidden.
                # First used by ham_onboarding/tests/test_captcha_signup.py and
                # test_onboarding_tours.py, both gated on the same
                # zero_sudo.security.utils._resolve_dependency_cycle("ham_testing")
                # check the production signup page itself uses.
                #
                # Also covers a closely related, deliberately-not-split-into-a-separate-tag
                # shape (hams_shared/tools/): a test whose
                # entire premise (a chmod 0o000 directory genuinely denies access) is false
                # under a specific, checkable runtime precondition rather than a missing
                # library/binary -- test_reap_stale_test_databases.py's
                # test_an_unreadable_subdirectory_raises_rather_than_silently_under_reporting
                # skips only `if os.geteuid() == 0`, since root's own permission-bit bypass
                # means the directory genuinely ISN'T unreadable in that specific context, the
                # same "the test's real precondition genuinely isn't met right now, mirroring
                # a real runtime fact rather than laziness" shape as the soft-dependency case
                # above, just keyed on privilege level instead of package presence.
                #
                # This tag also covers two more of this tag's already-established
                # "genuinely optional binary not installed" shape (test_run_rust_coverage.py's
                # cargo-llvm-cov check, test_run_linters.py's flake8 check -- both confirmed
                # actually installed on the dev box used for the audit, so neither skip fires
                # there, the same way the original ham_onboarding uses aren't always live
                # either) and one more shape again keyed on a real, checkable runtime fact
                # rather than package presence: test_rmsgw_protocol.py's
                # RmsgwProtocolIntegrationTest.setUp() skips if a real, shared system file
                # (/usr/local/etc/rmsgw/hosts) isn't writable by the current user -- a one-time
                # operator `sudo chown` setup step the module's own docstring documents at
                # length, deliberately not automated by the test itself per this codebase's
                # zero-sudo policy for committed code.
                "burn-ignore-skiptest-soft-dependency",
                # A one-shot, personal local-dev CLI/debug script (not a
                # daemon, not shipped, not reachable in any deployed
                # environment) connecting to a service already confirmed
                # to run on the same physical machine as whoever runs the
                # script by hand -- no docker-compose network boundary
                # between them the way there is for odoo/redis/rabbitmq
                # (the CRITICAL NETWORK HARDCODING rule's actual concern).
                # Distinct from burn-ignore-relay-loopback above, which is
                # specifically about validating a browser-supplied
                # redirect URL, not a script's own outbound connection.
                # First used by scratch/fetch_forms.py, an ad-hoc tool for
                # manually polling an mcp_watchdog IPC queue.
                "burn-ignore-local-debug-script",
                # A literal loopback/link-local/private-range IP address
                # used as the *value under test* for an SSRF-rejection
                # check (e.g. asserting that writing "127.0.0.1" or
                # "169.254.169.254" as DNS record content is refused by
                # is_ssrf_safe_public_ip()) -- the string is test data
                # describing an attack payload, not a service address this
                # test itself connects to, so the CRITICAL NETWORK
                # HARDCODING rule's container-DNS concern doesn't apply.
                # Distinct from burn-ignore-relay-loopback above, which
                # covers the same category specifically for browser
                # redirect-URL validation. First used by
                # ham_dns/tests/test_dns_record_edge_cases.py's
                # test_09_a_record_rejects_a_private_ip.
                "burn-ignore-ssrf-test-value",
                # A real threading.Thread(...) spun up inside a test
                # specifically to exercise a genuine infinite-loop daemon
                # function (a real polling/tailing thread meant to run
                # forever in production) end to end -- the "Unbounded
                # Thread" rule's own DOS concern is about *production*
                # code spawning threads with no lifecycle bound; a test
                # thread constructed with daemon=True is bounded by the
                # test process's own exit (the interpreter reaps daemon
                # threads on exit, unlike a non-daemon thread, which would
                # actually hang the test runner) rather than an explicit
                # join()/cancellation, which the function under test has
                # no hook for in the first place. First used by
                # pager_duty/tests/test_pager_log_analyzer.py's own
                # tail_file() coverage.
                "burn-ignore-test-daemon-thread",
                # PRODUCTION code that starts ONE long-lived daemon thread whose
                # lifecycle is bounded in the code itself: at most one per
                # process (or per registry class), started lazily, stopped by
                # an Event, and ended by the thread itself when its work is
                # gone. The "Unbounded Thread" rule's DOS concern is a thread
                # per request or per record; this is the shape of a keepalive
                # or flusher. The comment after the tag must say what bounds
                # it. First used by hams_rabbitmq/models/rabbitmq_pool.py's
                # keepalive thread (pika's BlockingConnection answers
                # heartbeats only inside a pika call).
                "burn-ignore-bounded-daemon-thread",
                # A test spins up its OWN real HTTPServer bound to
                # 127.0.0.1 as a hermetic stand-in for a real device that
                # only ever exists on the operator's own LAN or loopback
                # (e.g. hams_local_relay running on the same machine as
                # the browser) -- there is no Docker-network boundary to
                # cross here the way there is for odoo/redis/rabbitmq
                # (the CRITICAL NETWORK HARDCODING rule's actual
                # concern), because the real production topology being
                # simulated genuinely is loopback/LAN, not a networked
                # service with its own DNS name. Distinct from
                # burn-ignore-local-debug-script above, which covers a
                # one-shot personal CLI script rather than a test's own
                # fixture server. First used by
                # ham_shack/tests/test_shack_sw_behavior_tour.py's
                # _FakeLocalRelayHandler/_FakeLocalRelayEmptyManifestHandler
                # fixtures.
                "burn-ignore-test-local-server",
                # A loopback address paired with a reserved/guaranteed-
                # closed port (e.g. 127.0.0.1:1 -- port 1 is reserved and
                # essentially never has anything listening) used
                # deliberately as an unreachable sentinel to force a real,
                # hermetic connection failure, exercising an error/
                # fallback code path for real rather than mocking the
                # failure -- not an attempt to reach any real service, so
                # the CRITICAL NETWORK HARDCODING rule's Docker-DNS
                # concern doesn't apply. Distinct from
                # burn-ignore-ssrf-test-value above, which covers a
                # loopback address used as attack-payload test data, not
                # a target this test's own code actually attempts to
                # connect to. First used by
                # ingest/test_daemon_utils.py's own
                # test_send_ipc_message_over_sse_writes_a_real_dead_letter_when_unreachable
                # and its sibling test, exercising
                # _send_ipc_message_over_sse()'s dead-letter fallback.
                "burn-ignore-unreachable-sentinel",
                # A module's __manifest__.py registers *.test.js file(s) in
                # web.assets_unit_tests without any tests/test_*.py runner
                # that actually executes them via browser_js() -- a real,
                # tracked gap (check_hoot_runner_coverage.py's own check),
                # not an intentional design choice. Grandfathers the 13
                # modules already in this state when the check was added;
                # new modules should add a runner
                # instead of reaching for this tag.
                "burn-ignore-hoot-runner-coverage",
                # exec() on a REAL function's own source text, regex-extracted from the file
                # under test into an isolated namespace -- never external/attacker-influenced
                # input, always this repo's own already-committed source. See the exec() check's
                # own comment (visit_Call, `fid == "exec"`) for the full rationale. First used by
                # test_run_linters.py/test_fix_manifests.py/test_bulk_explanation_manager.py,
                # each already carrying their own "real source, not user input" comment.
                "burn-ignore-exec-own-source",
                # A `[@ANCHOR-BEGIN: X]`-shaped example inside a docstring explaining the anchor
                # convention itself, or a fixture string testing check_anchor_pairing()'s own
                # orphaned-marker detection -- neither is a real, forgotten BEGIN/END pair. See
                # check_anchor_pairing()'s own comment for the full rationale.
                "burn-ignore-anchor-example",
                # hashlib.md5()/sha1() faithfully reproducing an existing external protocol's
                # own, already-fixed hash algorithm for interop/testing -- not a security token
                # this codebase chooses to generate. See the WEAK CRYPTO check's own comment for
                # the full rationale. First used by test_rmsgw_protocol.py's
                # sgl_challenge_response().
                "burn-ignore-legacy-protocol-hash",
                # A Python string literal (embedded `\n` escapes) feeding a fixture into a
                # test of the noqa-ban rule's own detection logic -- see the noqa check's own
                # comment for the full rationale. First used by test_check_burn_list.py's
                # test_noqa_comment_is_forbidden_linter_evasion.
                "burn-ignore-noqa-example",
                # `except KeyError:` (or `except KeyError as e:`) around pwd.getpwnam()/
                # grp.getgrnam(), used purely as an OS-level existence probe for a Unix
                # account or group, not to mask a missing Odoo model or a broken schema
                # contract (what the Catch-all KeyError rule's own message is actually
                # about -- "Let missing models in self.env fail fast"). The pwd/grp stdlib
                # modules offer no non-exception-based "does this user/group exist" check,
                # so this IS the correct, idiomatic mechanism, not a shortcut around one --
                # confirmed by reading every real site (all 9, in hams_shared/tools/), each already-tested or
                # already-idempotent-by-design:
                #   - infrastructure.py's apply_permissions(): an unresolvable "user:group"
                #     owner string skips chown but still chmods, already locked in by
                #     test_infrastructure.py's own
                #     test_an_unresolvable_owner_string_skips_chown_but_still_chmods.
                #   - infrastructure.py's provision_system_accounts(): the textbook
                #     idempotent "does this system group/user already exist? if not,
                #     create it" pattern (groupadd/useradd), plus the add_to_users loop's
                #     "only usermod -a -G if the extra user actually exists yet."
                #   - infrastructure.py's two "chown a cloned repo / a per-user tmp dir
                #     back to the invoking sudo user" sites: best-effort ownership
                #     restoration for orig_user, skipped (with a debug log) if that
                #     user genuinely doesn't resolve.
                #   - test.py's "prefer the postgres system user, fall back to root" and
                #     "resolve orig_user's uid, or -1 if it doesn't resolve" sites -- same
                #     existence-probe idiom, just for the test-runner's own sandboxing
                #     rather than production provisioning.
                # None of these touch self.env or an Odoo model at all; the rule's own
                # rationale doesn't describe any of them.
                "burn-ignore-os-account-probe",
            ]
        ):
            errors_found.append(
                f"Line {line_num}: UNAUTHORIZED BYPASS.\n      Code: `{stripped}`"
            )

        if "audit-ignore" in line:
            valid_audits = [
                "audit-ignore-cron",
                "audit-ignore-mail",
                "audit-ignore-search",
                "audit-ignore-xpath",
                "audit-ignore-sleep",
                "audit-ignore-view",
                "audit-ignore-i18n",
                "audit-ignore-catch-all",
                "audit-ignore-path",
                "audit-ignore-sql",
                "audit-ignore-weak-random",
                # The OUTBOUND FETCH rule's own escape hatch. Registering it
                # here is not paperwork: without it the tag is itself an
                # UNAUTHORIZED BYPASS error, so following the rule's own
                # advice ("add '# audit-ignore-outbound-fetch' naming the
                # trusted host") turned a warning into a hard error that
                # halts the whole scan. This showed on the first real
                # use, tagging zero_sudo's own local health-check poll.
                "audit-ignore-outbound-fetch",
                # The RETRY REPLAYS NON-IDEMPOTENT METHODS rule's escape hatch.
                # Registered here for the same reason as the tag above: an
                # unregistered tag is itself an UNAUTHORIZED BYPASS error.
                "audit-ignore-retry-method",
                # `_execute_gdpr_erasure()`'s own dedicated escape hatch,
                # defined and enforced by
                # hams_shared/tools/check_gdpr_erasure_uses_service_utility.py
                # (see that file's own docstring): the ordinary path is
                # `_erase_via_service_account`, but that utility is built for
                # a single user's own small, personal-scale dataset, not the
                # production-scale batching, savepoint-protected
                # concurrent-update retry, and mid-loop commits that
                # user_websites' website.page/blog.post/blog.blog erasure
                # genuinely needs for datasets that can run into the
                # thousands of records across users. Was already the one
                # sanctioned exception that check enforces -- this file's own
                # separate `audit-ignore` allow-list had simply never been
                # told about it, so the two checks disagreed about the same
                # three lines. First used by
                # user_websites/models/res_users.py's
                # _execute_gdpr_erasure().
                "audit-ignore-gdpr-hand-rolled-unlink",
                # check_service_account_acl.py's escape hatch for a call made as a service account whose ACL
                # row is real but invisible to a static scan (see that file's docstring).
                "audit-ignore-service-acl",
                # `_get_service_uid()`'s narrow, single-call-site escape hatch
                # from the "CRITICAL FAST FAIL" try/except ban above
                # (visit_Try, has_ham_base branch). Decision recorded in
                # docs/proposals/CSP_FAIL_FAST_VS_RESPONSE_MIDDLEWARE_SAFETY.md
                # (option 3): the existing broad-catch-with-safe-fallback design
                # in content_security_policy/models/ir_http.py's
                # _post_dispatch is fine as-is -- it's a response-middleware
                # hook that can legitimately run on a cursor-less/
                # database-free route (empirically: /web/database/manager
                # raises psycopg2.InterfaceError there), and the except
                # clause is already narrowed to the specific, evidence-backed
                # exception types rather than a bare catch-all. This tag must
                # go on the exact line calling `_get_service_uid(...)`, not
                # merely somewhere inside the try block, so
                # visit_Try's own line-scoped check (not this generic
                # allow-list) is what actually silences the CRITICAL FAST
                # FAIL error. First and only used by
                # content_security_policy/models/ir_http.py's
                # _post_dispatch.
                "audit-ignore-service-uid-cursorless",
                # The CRITICAL SSTI check's own dedicated escape hatch (visit_Call/
                # visit_XmlNode's "request.env inside QWeb templates" rule, a few hundred
                # lines above this generic allow-list), for a static, developer-authored
                # expression with no reachable untrusted input. Same gap as
                # audit-ignore-gdpr-hand-rolled-unlink above: the SSTI rule has enforced
                # this tag since before this allow-list existed, but this file's own separate
                # "is this audit-ignore tag recognized" check had never been told about it --
                # the matching test,
                # test_audit_ignore_ssti_suppresses_the_finding_for_a_reviewed_static_expression
                # fixture correctly suppressed the CRITICAL SSTI finding but then tripped
                # UNAUTHORIZED BYPASS on the exact same tag.
                "audit-ignore-ssti",
                # The CRITICAL ZERO-SUDO VIOLATION check's own dedicated escape hatch for
                # Environment(cr, SUPERUSER_ID, ...) instantiation (visit_Call's own "is_su"
                # branch, a few hundred lines above this generic allow-list) -- see that check's
                # own doc comment for the full rationale. Enforced there since before this
                # allow-list was told about it; registered here for the same reason
                # audit-ignore-service-uid-cursorless and audit-ignore-ssti are: without an
                # entry here, a correctly-tagged, correctly-suppressed transient-bootstrap line
                # would still trip this separate generic "is this audit-ignore tag recognized"
                # UNAUTHORIZED BYPASS check. First used by list_routes.py's own transient
                # SUPERUSER_ID bootstrap bootstrap.
                "audit-ignore-superuser-bootstrap-for-service-uid-resolution",
            ]
            if not any(tag in line for tag in valid_audits):
                errors_found.append(
                    f"Line {line_num}: UNAUTHORIZED BYPASS.\n      Code: `{stripped}`"
                )
            else:
                # Verification below re-adds the "COMM_" prefix itself
                # (searching for f"[@ANCHOR: COMM_{anchor}]") -- strip it
                # here if the source tag already carried it, or every
                # correctly-tagged bypass whose anchor was written the
                # normal way (with the prefix, matching every other
                # [@ANCHOR: COMM_...] tag in the codebase) reports as
                # "Orphaned Bypass" even when a real, correctly-tagged
                # test exists, because the search string ends up doubled
                # to "COMM_COMM_...". Confirmed against a real case:
                # ham_init/hooks.py's audit-ignore-catch-all cites
                # COMM_test_post_init_hook_daemon_registry, and
                # ham_init/tests/test_admin_password_bootstrap.py already
                # has a correctly-tagged
                # `# Tests [@ANCHOR: COMM_test_post_init_hook_daemon_registry]`
                # -- undetectable by the original single-name check.
                anchor_match = re.search(r"\[@ANCHOR:\s*([a-zA-Z0-9_]+)\s*\]", line)
                if anchor_match:
                    REQUIRE_TEST_VERIFICATION.append(
                        {
                            "anchor": anchor_match.group(1).removeprefix("COMM_"),
                            "type": next(
                                (tag for tag in valid_audits if tag in line), None
                            ),
                            "file": filepath,
                            "line": line_num,
                        }
                    )

        for burn_type in ["burn-ignore-financial"]:
            if burn_type in line:
                anchor_match = re.search(r"\[@ANCHOR:\s*([a-zA-Z0-9_]+)\s*\]", line)
                if anchor_match:
                    REQUIRE_TEST_VERIFICATION.append(
                        {
                            "anchor": anchor_match.group(1).removeprefix("COMM_"),
                            "type": burn_type,
                            "file": filepath,
                            "line": line_num,
                        }
                    )

        for regex, msg in _general_rules:
            if regex.search(line):
                if "burn-ignore" not in line:
                    errors_found.append(
                        f"Line {line_num}: {msg}\n      Code: `{stripped}`"
                    )

        for regex, msg in _odoo_rules:
            if regex.search(line):
                if "burn-ignore" not in line:
                    errors_found.append(
                        f"Line {line_num}: {msg}\n      Code: `{stripped}`"
                    )

        for regex, msg in _warning_rules:
            if regex.search(line):
                if "audit-ignore" not in line:
                    warnings_found.append(
                        f"Line {line_num}: {msg}\n      Code: `{stripped}`"
                    )

    errors_found.extend(check_anchor_pairing(content))

    return errors_found, warnings_found


# -------------------------------------------------------------------------
# CI/CD BYPASS TEST VERIFICATION
# -------------------------------------------------------------------------


_EMPTINESS_ASSERT_METHODS = (
    "assertTrue",
    "assertGreater",
    "assertGreaterEqual",
    "assertNotEqual",
)


def _loop_iteration_is_asserted(target_func, loop_node):
    """True if `target_func` asserts, anywhere, that `loop_node`'s own
    iterable is non-empty -- e.g. `self.assertTrue(len(records) > 0)`,
    `self.assertGreater(len(records), 0)`, or `self.assertTrue(records)`,
    where `records` (or the exact expression the loop iterates over, such
    as `self.env['x'].search([])`) matches `loop_node.iter`'s own source.

    Deliberately a source-text match (via `ast.unparse`), not a full
    variable-flow analysis: this is a coarse, conservative check meant to
    require the *same* thing the loop iterates over be shown non-empty, not
    to prove it formally. A test that renames the iterable between the
    assertion and the loop, or asserts non-emptiness of something merely
    equivalent rather than textually identical, will still be rejected --
    the fix in that case is to make the assertion reference the loop's own
    iterable directly, not to weaken this check.
    """
    try:
        iter_src = ast.unparse(loop_node.iter).strip()
    except Exception:
        return False
    if not iter_src:
        return False

    for node in ast.walk(target_func):
        if not isinstance(node, ast.Call):
            continue
        method = getattr(node.func, "attr", "")
        if method not in _EMPTINESS_ASSERT_METHODS:
            continue
        for arg in node.args:
            try:
                arg_src = ast.unparse(arg).strip()
            except Exception:
                continue
            if iter_src in arg_src:
                return True
    return False


def _verify_test_ast(
    req, target_content, target_file, verification_errors, total_errors
):
    anchor, b_type = req["anchor"], req["type"]
    if target_file.endswith(".js"):
        if b_type == "audit-ignore-xpath" and not any(
            k in target_content
            for k in ("get_view", "url_open", "_get_combined_arch", "trigger:")
        ):
            print(
                "  ❌ ERROR: Invalid JS Test Implementation. Must contain 'trigger:' to verify UI rendering in JS."
            )
            return verification_errors + 1, total_errors + 1
        return verification_errors, total_errors

    try:
        tree = ast.parse(target_content, filename=target_file)
    except SyntaxError as e:
        print(f"  ❌ ERROR: Syntax error in test file {target_file}: {e}")
        return verification_errors + 1, total_errors + 1

    # `_find_anchor_line` recognizes both the single-line `[@ANCHOR: ...]`
    # form and the BEGIN half of a multi-line `[@ANCHOR-BEGIN: ...]` /
    # `[@ANCHOR-END: ...]` pair -- either
    # way, the anchor's own line is what "does this test function's line
    # range contain the anchor" below needs; the END marker (if present)
    # exists for the reformatting-robustness/documentation reasons named
    # where `[@ANCHOR-BEGIN:`/`[@ANCHOR-END:` are defined, not because this
    # specific check needs the closing line too.
    anchor_line = _find_anchor_line(target_content, f"COMM_{anchor}")

    target_func = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            start_line = getattr(node, "lineno", 0)
            end_line = getattr(node, "end_lineno", float("inf"))
            if start_line <= anchor_line <= end_line:
                target_func = node
                break

    if not target_func:
        print(
            f"  ❌ ERROR: Test Anchor '{anchor}' is not inside an AST FunctionDef in {target_file}."
        )
        return verification_errors + 1, total_errors + 1

    found_qcount = False
    found_view = False
    found_trigger = False
    found_mail = False
    found_security_check = False

    for node in ast.walk(target_func):
        if isinstance(node, ast.Call):
            func_attr = getattr(node.func, "attr", "")
            if func_attr in ("assertQueryCount", "assertLess", "assertLessEqual"):
                found_qcount = True
            if func_attr in ("get_view", "url_open", "_get_combined_arch"):
                found_view = True
            if func_attr == "_trigger":
                found_trigger = True
            if func_attr in ("send_mail", "message_post"):
                found_mail = True
            if func_attr in ("assertRaises", "assertRaisesRegex"):
                found_security_check = True
            if func_attr in ("assertFalse", "assertTrue"):
                # burn-ignore-financial used to be discharged by
                # ANY assertTrue/assertFalse call, including a vacuous, always-true literal
                # (assertTrue(True), assertFalse(False)) that asserts nothing real about
                # financial data protection at all -- a tag anyone could satisfy with a
                # tautology instead of an actual security check. Requiring the asserted
                # expression itself (unittest's own API: assertTrue(expr, msg=None), always
                # the first positional arg) to not be a bare literal constant closes the
                # easiest version of this hole -- it can't catch a non-constant but still
                # trivially-true expression (e.g. `assertTrue(1 == 1)`), which is a deeper,
                # real-dataflow problem this shallow AST check was never going to solve, but
                # it does close the cheapest, most likely-to-be-copy-pasted evasion.
                if node.args and not isinstance(node.args[0], ast.Constant):
                    found_security_check = True
            if func_attr in ("object", "safe_patch_object"):
                for arg in getattr(node, "args", []):
                    if isinstance(arg, ast.Constant) and arg.value in (
                        "send_mail",
                        "message_post",
                        "execute",
                    ):
                        if arg.value == "execute":
                            found_qcount = True
                        else:
                            found_mail = True

        if isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    func_attr = getattr(item.context_expr.func, "attr", "")
                    if func_attr == "assertQueryCount":
                        found_qcount = True
                    elif func_attr in ("assertRaises", "assertRaisesRegex"):
                        found_security_check = True

    # This loop-evasion check originally inspected only `get_view`/
    # `url_open` calls -- but the surrounding validity checks above (found_view/found_trigger/
    # found_mail) also treat `_get_combined_arch`, `_trigger`, `send_mail`, and `message_post`
    # as equally valid evidence for their own tag types (audit-ignore-view/-xpath,
    # audit-ignore-cron, audit-ignore-mail respectively). A test wrapping any of THOSE calls in
    # a loop with no non-empty-iterable assertion had the identical "silently empty collection
    # skips the assertion" hole this check exists to catch, just via a different call name --
    # confirmed live-reachable via a real test fixture for each of the 3 previously-missed
    # names (see test_check_burn_list.py).
    _LOOP_EVASION_CALL_NAMES = (
        "get_view",
        "url_open",
        "_get_combined_arch",
        "_trigger",
        "send_mail",
        "message_post",
    )
    for node in ast.walk(target_func):
        if isinstance(node, (ast.For, ast.While)):
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Call)
                    and getattr(child.func, "attr", "") in _LOOP_EVASION_CALL_NAMES
                ):
                    # Exception: a loop is only a problem when it can
                    # silently iterate zero times, making the assertion inside it
                    # never run at all -- not because it's a loop. If the function
                    # also asserts the loop's own iterable is non-empty (a
                    # length/truthiness check referencing the same iterable
                    # expression, anywhere in the function), the loop provably runs
                    # and the assertion inside it is real coverage across every
                    # item, not a hole. See hams_shared/tools/linter_rules.md's own
                    # "Additionally, wrapping assertions..." paragraph for the
                    # matching prose rule.
                    if _loop_iteration_is_asserted(target_func, node):
                        continue
                    print(
                        f"  ❌ ERROR: AST Evasion Detected. Found loop wrapping view/URL/cron/mail validation in test anchor '{anchor}' in {target_file}, "
                        "with no assertion that the loop's own iterable is non-empty (e.g. assertTrue(len(x) > 0) or assertGreater(len(x), 0)) -- "
                        "a silently empty collection would skip the assertion inside the loop entirely."
                    )
                    return verification_errors + 1, total_errors + 1

    is_valid, msg = True, ""
    if b_type in ("audit-ignore-xpath", "audit-ignore-view"):
        is_valid, msg = (
            (True, "")
            if found_view
            else (
                False,
                "AST requires 'get_view', 'url_open', or '_get_combined_arch' call.",
            )
        )
    elif b_type == "audit-ignore-search":
        is_valid, msg = (
            (True, "") if found_qcount else (False, "AST requires 'assertQueryCount'.")
        )
    elif b_type == "audit-ignore-cron":
        is_valid, msg = (
            (True, "") if found_trigger else (False, "AST requires '_trigger()' call.")
        )
    elif b_type == "audit-ignore-mail":
        is_valid, msg = (
            (True, "")
            if found_mail
            else (False, "AST requires 'send_mail' or 'message_post'.")
        )
    elif b_type == "burn-ignore-financial":
        is_valid, msg = (
            (True, "")
            if found_security_check
            else (
                False,
                "AST requires security assertion (e.g., assertRaises, assertTrue) to verify financial data protection limits.",
            )
        )
    elif b_type == "audit-ignore-i18n":
        is_valid, msg = True, ""

    if not is_valid:
        print(
            f"  ❌ ERROR: Invalid Test Implementation (AST) in {target_file}. {b_type} cites anchor '{anchor}'. {msg}"
        )
        return verification_errors + 1, total_errors + 1
    return verification_errors, total_errors


def _is_odoo_module(filepath, target_dir):
    filepath_forward = filepath.replace("\\", "/")
    if (
        "/daemons/" in filepath_forward
        or "/daemon/" in filepath_forward
        or "/tools/" in filepath_forward
    ):
        return False

    current = os.path.dirname(os.path.abspath(filepath))
    target_abs = os.path.abspath(target_dir)
    while current:
        if os.path.exists(os.path.join(current, "__manifest__.py")):
            return True
        if current == target_abs or current == os.path.dirname(current):
            break
        current = os.path.dirname(current)
    return False


def _git_worktree_root(directory):
    """The nearest ancestor of `directory` (itself included) that holds a `.git` entry, or None outside a repository."""
    current = os.path.abspath(directory)
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def _git_ignored_paths(target_dir):
    """Paths under `target_dir` (relative to it) that git ignores, with an ignored directory listed once instead of
    every file in it. Empty outside a git repository.

    `-c safe.directory=<worktree>` is scoped to this one call: tools/test.py runs this linter as the `odoo` account, which
    does not own the checkout, and git then refuses with "detected dubious ownership". Falling back to an empty set on that
    failure lints every ignored file, which fails a multi-module test run on a machine holding synced course content
    (one case: 538 false errors from ham_training/data/teachers_guide). So a git failure inside a repository is fatal."""
    if not os.path.isdir(target_dir):
        # test.py names a single test class as `module:TestClass`; there is no such directory to ask git about, and the walk
        # below finds nothing to scan for it either.
        return set()
    root = _git_worktree_root(target_dir)
    if root is None:
        return set()
    result = subprocess.run(
        [
            "git", "-c", f"safe.directory={root}", "-C", target_dir,
            "ls-files", "--others", "--ignored", "--exclude-standard", "--directory",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"check_burn_list: cannot ask git which files under {target_dir} are ignored: {result.stderr.strip()}")
    return {os.path.normpath(line.rstrip("/")) for line in result.stdout.splitlines() if line.strip()}


# [@ANCHOR: tools:check_burn_list_main]
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", nargs="?", default=".")
    parser.add_argument(
        "--ignore-file", default="ignore_list.txt", help="Path to ignore config file"
    )
    parser.add_argument(
        "--scan-daemons-and-tools",
        action="store_true",
        help=(
            "Also walk into tools/, daemons/, hams_local_relay/, and hams_community/ "
            "directories, which are pruned from every scan by default (LINTER_POLICY_REVISIT.md, "
            "'Discovered, not acted on'). _is_odoo_module() already returns False for any file "
            "under a daemons/daemon/tools path, so ODOO_ERROR_RULES and the AST checks gated on "
            "is_odoo_module already skip these files automatically once they're walked at all -- "
            "this flag only stops pruning the directories, it does not change which rules apply. "
            "Per Bruce's own decision (night_shift_todo.md, 2026-09-07): apply the existing "
            "generic (model-agnostic) rules to these directories too, without inferring which of "
            "the ~90 rules count as 'generic enough' beyond what is_odoo_module already encodes."
        ),
    )
    args = parser.parse_args()
    target_dir = os.path.abspath(args.directory)
    total_errors, total_warnings, scanned_files = 0, 0, 0
    # A directory that does not exist walks nothing and used to print "Checked 0 files ... Passed" with exit 0: a mistyped or renamed
    # module looked clean. tools/test.py names a single test class as `module:TestClass`, which is deliberately not a directory.
    if not os.path.isdir(target_dir) and ":" not in os.path.basename(target_dir):
        check_target.require_directory(args.directory, "check_burn_list")

    ignore_patterns = []
    ignore_path = (
        args.ignore_file
        if os.path.isabs(args.ignore_file)
        else os.path.join(target_dir, args.ignore_file)
    )
    if os.path.exists(ignore_path):
        with open(ignore_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    ignore_patterns.append(re.compile(stripped))

    # Files git itself ignores (generated content such as ham_training/data/teachers_guide, delivered to a checkout by
    # a sync script and never committed) are not part of the repository, so they are not linted. Before this, a checkout
    # that held that generated HTML failed every test.py run at this pre-flight step with hundreds of "UI tour mandate"
    # findings about files CI never sees. Outside a git repository nothing is skipped.
    git_ignored = _git_ignored_paths(target_dir)

    def is_ignored(path_str):
        for pat in ignore_patterns:
            if pat.search(path_str):
                return True
        parts = os.path.normpath(path_str).split(os.sep)
        return any(os.sep.join(parts[:i]) in git_ignored for i in range(1, len(parts) + 1))

    # The directories never entered (the hidden ones too, and any whose name holds "env"), the way the old walk pruned them.
    always_pruned_dirs = [
        "__pycache__",
        "node_modules",
        "hams_com",
        # Genuinely vendored upstream Cloudflare client source
        # (daemons/cloudflared/README.md says so directly) --
        # found live: scanning `daemons` directly as this
        # function's own target_dir doesn't trigger the
        # sibling "daemons" exclusion above (that only prunes
        # it as a *subdirectory* encountered during the walk,
        # not when it's the root itself), so cloudflared's own
        # component-tests/ tripped 36 errors against this
        # project's conventions it was never written to follow.
        "cloudflared",
        # Cargo build output (rustdoc HTML/JS, compiled artifacts) --
        # generated, gitignored, not source; scanning it produces
        # bogus findings (e.g. rustdoc's own bundled JS tripping the
        # DOM-XSS rule) that have nothing to do with this codebase.
        "target",
        # ODOO_AWARE_TYPE_CHECKING.md's own generated Odoo core type
        # stubs (odoo_type_stubs/odoo/...), used only to give
        # odoo_mypy_plugin.py's MRO-merging something to attach to --
        # every stub method body is a bare `...`, its own file header
        # says "AUTO-GENERATED -- do not hand-edit". Found live: with
        # tools/ unpruned this one 725-file generated tree alone
        # produced thousands of bogus "Elision (...) is strictly
        # forbidden" findings, drowning any real finding elsewhere.
        "odoo_type_stubs",
    ]
    non_odoo_source_dirs = (
        []
        if args.scan_daemons_and_tools
        else ["tools", "daemons", "hams_local_relay", "hams_community"]
    )
    skip_dir_names = set(always_pruned_dirs) | set(non_odoo_source_dirs) | {"radae"}
    ignored_dir_cache = {}

    def dir_is_scanned(rel):
        """False for a file under a directory named "env", or one the ignore file or git ignores (each directory on the way is asked)."""
        parts = rel.split("/")[:-1]
        if any("env" in part for part in parts):
            return False
        for depth in range(1, len(parts) + 1):
            prefix = os.sep.join(parts[:depth])
            if prefix not in ignored_dir_cache:
                ignored_dir_cache[prefix] = is_ignored(prefix)
            if ignored_dir_cache[prefix]:
                return False
        return True

    # tree_walk: the files git tracks plus new ones not yet added, never another checkout nested under this one (another
    # agent's worktree), which a raw os.walk read as part of this tree.
    for root, dirs, files in tree_walk(
        target_dir, (".py", ".xml", ".js", ".csv", ".html"), skip_dir_names, skip_hidden=True, accept=dir_is_scanned, untracked=True
    ):
        if "venv" in root or "site-packages" in root:
            continue
        for file in files:
            # test_check_burn_list.py for the same reason as the linter itself: its fixtures are
            # deliberate violations (made-up bypass tags, TODOs, `noqa`, requests.get calls,
            # unpaired anchor markers) held in strings, and the line-regex rules can't tell a
            # string from code. Only a scan with --scan-daemons-and-tools reaches tools/, and
            # from hams_com it never did (hams_shared is a symlink there, which os.walk doesn't
            # follow), so from hams_open it halted every multi-module test.py run on 30-odd
            # fixture lines. Its own code is still covered by pytest, which runs it.
            if file in ("check_burn_list.py", "test_check_burn_list.py", "LLM_LINTER_GUIDE.md"):
                continue
            filepath = os.path.join(root, file)
            if is_ignored(os.path.relpath(filepath, target_dir)):
                continue

            if file == "__manifest__.py":
                manifest_content, problem = read_source(filepath)
                if problem and os.path.exists(filepath):
                    total_errors += 1
                    print(f"  ❌ ERROR: {problem}")
                try:
                    if manifest_content is None:
                        raise OSError(problem)
                    tree = ast.parse(manifest_content, filename=filepath)
                    for node in tree.body:
                        if isinstance(node, ast.Expr) and isinstance(
                            node.value, ast.Dict
                        ):
                            manifest_dict = ast.literal_eval(node.value)
                            FOUND_MANIFESTS[os.path.abspath(root)] = manifest_dict
                except (SyntaxError, OSError, ValueError, TypeError, MemoryError, RecursionError):
                    # See the identical fix (and its full rationale) in scan_file()'s own
                    # __manifest__.py handling above -- ast.literal_eval()'s real failure modes
                    # aren't limited to SyntaxError/OSError, and this call sits in main()'s own
                    # per-file loop with no surrounding try/except, so an uncaught ValueError here
                    # crashes the whole scan (verified: a manifest referencing a module-level
                    # variable as a dict value reproduces this).
                    pass

            if file.endswith((".py", ".xml", ".js", ".csv", ".html")):
                if file.endswith(".min.js"):
                    continue
                scanned_files += 1
                is_odoo = _is_odoo_module(filepath, target_dir)
                errors, warnings = scan_file(filepath, is_odoo_module=is_odoo)
                # `FOUND_TOURS` (declared
                # at module scope, consumed by the "Tour Asset Registration Trap" check at the
                # tail of main()) was NEVER appended to anywhere in this file -- that whole check
                # has been permanently dead code, always iterating an empty list, since the
                # consuming loop was never wired to a producing side.
                # Confirmed by grep: no `FOUND_TOURS.append` or reassignment existed anywhere.
                # This populates it the same way every other "is this a real, registered JS
                # tour" question in this file is answered: the same tour.js/*_tour.js filename
                # convention ODOO_ERROR_RULES already uses throughout, actually registering under
                # the real (non-deprecated) 'web_tour.tours' category.
                if (
                    is_odoo
                    and file.endswith(".js")
                    and re.search(r"(?:^|[/\\])(?:tour[^/\\]*|[^/\\]*_tour)\.js$", filepath)
                ):
                    try:
                        js_tour_content, problem = read_source(filepath)
                        if problem:
                            total_errors += 1
                            print(f"  ❌ ERROR: {problem}")
                        elif re.search(
                            r"registry\.category\(\s*['\"]web_tour\.tours['\"]\s*\)\.add\(",
                            js_tour_content,
                        ):
                            FOUND_TOURS.append(filepath)
                    except OSError:
                        pass
                if file.endswith(".py"):
                    try:
                        text, problem = read_source(filepath)
                        if problem and os.path.exists(filepath):
                            errors.append(problem)  # (a broken symlink was already reported by scan_file)
                        if text is not None:
                            lines = text.splitlines(True)
                            if lines:
                                first_line = lines[0]
                                filepath_forward = filepath.replace("\\", "/")
                                if (
                                    first_line.startswith("#!")
                                    and is_odoo
                                    and not "daemons/" in filepath_forward
                                    and not "daemon/" in filepath_forward
                                    and not "tools/" in filepath_forward
                                    and not "scripts/" in filepath_forward
                                    and not filepath.endswith("setup.py")
                                    and not filepath.endswith("__init__.py")
                                ):
                                    errors.append(
                                        "Line 1 (Shebang): Shebangs are strictly prohibited in standard Odoo module files as they can interfere with packaging and execution expectations."
                                    )
                                if file == "__manifest__.py":
                                    if first_line.startswith("#!"):
                                        errors.append(
                                            "Line 1 (__manifest__.py format): __manifest__.py must not contain a shebang. It should ideally start with the dictionary '{' or standard -*- coding -*- comment."
                                        )
                                # A '#!' line inside a multi-line string literal (e.g. a daemon's
                                # systemd-unit or wrapper-script template embedded as generated
                                # file content, as in infrastructure.py's own MANIFEST) is real
                                # shebang content for the FILE THAT GETS WRITTEN TO DISK, not a
                                # second shebang in this .py source file -- exclude those lines so
                                # this check only flags an actual misplaced source-level shebang.
                                string_literal_lines = set()
                                try:
                                    # Parse only a file that has a later `#!` line at all: the set is only
                                    # consulted for those lines, and parsing and walking every file's tree a
                                    # second time was 7 of the 59 s of a hams_com scan (measured).
                                    if any(line.startswith("#!") for line in lines[1:]):
                                        for node in ast.walk(
                                            ast.parse("".join(lines), filename=filepath)
                                        ):
                                            if isinstance(node, ast.Constant) and isinstance(
                                                node.value, str
                                            ):
                                                string_literal_lines.update(
                                                    range(
                                                        node.lineno,
                                                        getattr(node, "end_lineno", node.lineno) + 1,
                                                    )
                                                )
                                except SyntaxError:
                                    pass
                                for idx, line in enumerate(lines[1:], start=2):
                                    if line.startswith("#!") and idx not in string_literal_lines:
                                        errors.append(f"Line {idx} (Shebang): Shebangs are only allowed on the first line of the file.")
                    except (SyntaxError, OSError):
                        pass
                if errors or warnings:
                    print(f" 📄 {os.path.relpath(filepath, target_dir)}")
                    for w in warnings:
                        print(f"  ⚠️  WARNING: {w}")
                    for e in errors:
                        print(f"  ❌ ERROR: {e}")
                    total_warnings += len(warnings)
                    total_errors += len(errors)

    verification_errors = 0
    for req in REQUIRE_TEST_VERIFICATION:
        anchor = req["anchor"]

        def get_mod_dir(p):
            d = os.path.dirname(os.path.abspath(p))
            while d and d != os.path.dirname(d):
                if os.path.exists(os.path.join(d, "__manifest__.py")):
                    return d
                d = os.path.dirname(d)
            return None

        req_mod = get_mod_dir(req["file"])
        best_match = None
        # Accept the citation both with and without the "COMM_" prefix.
        # `anchor` above already had any "COMM_" the code-side tag carried
        # stripped off (see where REQUIRE_TEST_VERIFICATION entries are
        # built), so a real citation written the normal way (matching every
        # other [@ANCHOR: COMM_...] tag in the codebase) is found either
        # way. This only widens what counts as a match -- an anchor string
        # still has to appear literally in a real test file for
        # _verify_test_ast to run on it -- so a bypass that used to resolve
        # still resolves, and nothing that used to be flagged as orphaned
        # can newly resolve through a DIFFERENT anchor's citation.
        # `_anchor_citation_present` also accepts the BEGIN half of a
        # multi-line `[@ANCHOR-BEGIN: ...]`/`[@ANCHOR-END: ...]` pair
        # -- same widening in kind as the COMM_-prefix
        # tolerance above, same reason (a real citation, written either
        # supported way, must still resolve).
        for f, c in FOUND_TEST_CONTENTS.items():
            if _anchor_citation_present(c, f"COMM_{anchor}") or _anchor_citation_present(c, anchor):
                if req_mod and get_mod_dir(f) == req_mod:
                    best_match = (c, f)
                    break
                elif not best_match:
                    best_match = (c, f)

        target_content, target_file = best_match if best_match else (None, None)

        if not target_content:
            print(
                f"  ❌ ERROR: Orphaned Bypass. {req['type']} in {req['file']}:{req['line']} cites anchor '{anchor}', but no [@ANCHOR: {anchor}], [@ANCHOR: COMM_{anchor}], [@ANCHOR-BEGIN: {anchor}], or [@ANCHOR-BEGIN: COMM_{anchor}] citation was found in any test file. "
                f"Note: the citation must be on the SAME source line as the {req['type']} tag itself -- one on a comment line just above/before it will not register."
            )
            verification_errors += 1
            total_errors += 1
            continue
        verification_errors, total_errors = _verify_test_ast(
            req, target_content, target_file, verification_errors, total_errors
        )

    for tour_path in FOUND_TOURS:
        abs_tour = os.path.abspath(tour_path)
        mod_dir = os.path.dirname(abs_tour)
        found_mod = None
        while mod_dir and mod_dir != os.path.dirname(mod_dir):
            if mod_dir in FOUND_MANIFESTS:
                found_mod = mod_dir
                break
            mod_dir = os.path.dirname(mod_dir)

        if not found_mod:
            continue

        manifest = FOUND_MANIFESTS[found_mod]
        assets = manifest.get("assets", {})
        # `assets` comes straight from
        # ast.literal_eval() of the manifest dict with no shape validation -- a manifest with a
        # non-dict `'assets'` value (e.g. `None`, or an old pre-bundle-dict-format list) would
        # raise AttributeError on `.items()` here, uncaught, at the very tail of main() after
        # every real per-file finding has already been printed. Not the same crash as the
        # scan_file()/FOUND_MANIFESTS ast.literal_eval() ValueError handled elsewhere in this same
        # module (that one aborted the scan before a single file was checked); this one only
        # loses the tour-asset-registration and orphan/dangling-tour checks and the final
        # exit-code summary, but it's still a real, silent fail-closed for those two checks.
        if not isinstance(assets, dict):
            continue

        matched = False
        parent_dir = os.path.dirname(found_mod)
        for bundle_name, patterns in assets.items():
            if not isinstance(patterns, (list, tuple)):
                continue
            for pattern in patterns:
                if not isinstance(pattern, str):
                    continue
                abs_glob_pattern = os.path.join(parent_dir, pattern)
                matched_files = [
                    os.path.abspath(p)
                    for p in glob.glob(abs_glob_pattern, recursive=True)
                ]
                if abs_tour in matched_files:
                    matched = True
                    break
            if matched:
                break

        if not matched:
            print(
                f"  ❌ ERROR: Tour Asset Registration Trap. Tour file '{os.path.relpath(tour_path, target_dir)}' is not matched by any glob pattern in 'assets' of its __manifest__.py."
            )
            total_errors += 1

    # ir.actions.act_window with no explicit view pinning (see ACT_WINDOW_ACTIONS'
    # own comment above scan_file for why this matters). The audit-ignore-view-
    # resolution/burn-ignore escape hatch is already resolved inside scan_file
    # (via _xml_audit_lookback_start, the same real sibling-comment lookback
    # every other audit-ignore-* check in this file uses) -- an entry only
    # reaches ACT_WINDOW_ACTIONS at all if it wasn't ignored there, so no
    # second same-line re-check is needed or possible here (XML's escape
    # hatch is a sibling comment node, not a same-line '#' comment, so a
    # naive re-read of just the <record> line could never find it anyway).
    # [%AUDIT]-level, not a hard error: this is a large, pre-existing surface
    # across many modules that needs individual triage (does the action need
    # view_id, view_ids, or a satellite ir.actions.act_window.view per mode?),
    # not a mass blind edit.
    for (act_file, action_xml_id), info in ACT_WINDOW_ACTIONS.items():
        if action_xml_id in ACT_WINDOW_VIEW_REFS:
            continue
        print(f" 📄 {os.path.relpath(act_file, target_dir)}")
        print(
            f"  ⚠️  WARNING: Line {info['line']}: [%AUDIT] IMPLICIT VIEW RESOLUTION: "
            f"\x3crecord id='{action_xml_id}' model='ir.actions.act_window'\x3e has no explicit "
            f"'view_id' or 'view_ids' field, and no ir.actions.act_window.view satellite record "
            f"references it. Odoo will silently auto-resolve the default view by model+type at "
            f"runtime, which also means this view's id can never be found by searching the repo's "
            f"own text (a real blind spot in hams_shared/tools/check_dead_code.py). Pin the view(s) "
            f"explicitly, or add '\x3c!-- audit-ignore-view-resolution --\x3e' with a comment "
            f"explaining why implicit resolution is intentional here."
        )
        total_warnings += 1

    # Audit Orphaned o_tour_ classes and Dangling Tour Targets (Bidirectional Audit)
    #
    # This check is inherently repo-wide (a class
    # is "orphaned" only if it's absent from *every* JS tour file, not any single one),
    # but its own findings used to print with no "📄 <file>" header of their own at
    # all -- the console output just inherited whichever file header the *previous*,
    # unrelated section (the ACT_WINDOW_ACTIONS loop just above) had last printed,
    # making every orphaned/dangling finding LOOK like it belonged to that other
    # file. Confirmed live: 'o_tour_event_card'/'o_tour_event_card_title' printed
    # under ham_repeater_dir/views/ham_repeater_import_candidate_views.xml (that
    # section's own last-printed file), when both classes only actually exist in
    # ham_club_management/views/events_directory_templates.xml. Now tracks and
    # prints each class's own real defining file(s)/target file(s) explicitly.
    xml_tour_classes = {}  # class name -> set of relative file paths where it appears
    js_tour_targets = {}  # class name -> set of relative file paths where it appears
    xml_content_all = ""
    js_content_all = ""
    def not_under_env_dir(rel):
        return not any("env" in part for part in rel.split("/")[:-1])

    # The same selection as the main scan above (tracked and new files, never a nested checkout), minus its ignore-file rules.
    for root, dirs, files in tree_walk(
        target_dir, (".xml", ".js"), ("radae",), skip_hidden=True, accept=not_under_env_dir, untracked=True
    ):
        # Bug: unlike the main scan loop above (which prunes any
        # dotfile-prefixed directory), this second, independent walk over the same target_dir
        # never excluded dotfile directories at all -- including git worktrees that
        # agent sessions run in, nested under .claude/worktrees/<session>/ inside the repo
        # root (a real worktree checkout, not an empty directory).
        # Without this, a real XML/JS tour file inside another session's own in-progress
        # worktree would be scanned for o_tour_ classes, potentially producing a bogus
        # "orphaned"/"dangling" tour finding tied to content that isn't part of the real repo
        # state this invocation is actually scoped to check.
        if "venv" in root or "site-packages" in root:
            continue
        if "node_modules" in root:
            continue
        for file in files:
            filepath = os.path.join(root, file)
            rel_path = os.path.relpath(filepath, target_dir)
            if file.endswith(".xml"):
                content, problem = read_source(filepath)
                if problem:
                    total_errors += 1
                    print(f"  ❌ ERROR: {problem}")
                else:
                    for cls in re.findall(r"o_tour_[a-zA-Z0-9_-]+", content):
                        xml_tour_classes.setdefault(cls, set()).add(rel_path)
                    xml_content_all += content
            elif file.endswith(".js"):
                content, problem = read_source(filepath)
                if problem:
                    total_errors += 1
                    print(f"  ❌ ERROR: {problem}")
                else:
                    for cls in re.findall(r"o_tour_[a-zA-Z0-9_-]+", content):
                        js_tour_targets.setdefault(cls, set()).add(rel_path)
                    js_content_all += content

    for cls, found_in in sorted(xml_tour_classes.items()):
        if cls not in js_content_all:
            print(f" 📄 {', '.join(sorted(found_in))}")
            print(
                f"  ❌ ERROR: Orphaned Tour Class: '{cls}' found in XML but never targeted in any JS tour. Remove dead code."
            )
            total_errors += 1

    for target, found_in in sorted(js_tour_targets.items()):
        if target not in xml_content_all:
            print(f" 📄 {', '.join(sorted(found_in))}")
            print(
                f"  ❌ ERROR: Dangling Tour Target: '{target}' found in a JS tour but missing from all backend XML views. Tour will fatally timeout."
            )
            total_errors += 1

    for err in check_daemon_key_registration(target_dir):
        print(" 📄 ham_init/hooks.py")
        print(f"  ❌ ERROR: {err}")
        total_errors += 1

    # Always print a summary, even with zero findings -- a fully silent,
    # zero-byte-output exit was previously indistinguishable from the
    # tool having crashed, hung, or been invoked wrong (e.g. against an
    # empty/nonexistent directory), a real
    # scan that genuinely had zero errors and zero warnings printed
    # nothing at all.
    # A real directory that held none of the files this checker reads is not a pass either (`module:TestClass` names no directory and
    # scans nothing on purpose).
    if os.path.isdir(target_dir):
        check_target.require_scanned(scanned_files, target_dir, "check_burn_list", "*.py, *.xml, *.js, *.csv and *.html files")
    print(f"\nScan Complete: Checked {scanned_files} files.")
    print(
        f"Total Errors: {total_errors} | Total Warnings (Audits): {total_warnings}"
    )

    if total_errors > 0:
        sys.exit(1)
    if total_warnings > 0:
        print("✅ Passed with warnings. Audits require manual verification.")
    else:
        print("✅ Passed with zero findings.")
    sys.exit(0)


if __name__ == "__main__":
    main()
