#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Semantic Anchor Verification Linter (ADR-0054, ADR-0055, ADR-0074)

This script enforces bidirectional traceability between source code, automated tests,
and user-facing documentation. Future AI sessions MUST read this docstring to understand
how to resolve anchor-related CI/CD failures.

RULES OF TRACEABILITY:
1. BASE ANCHOR: Define a feature in source code using: `# [@ANCHOR: COMM_feature_name]`

2. TEST LINK: The test file testing that feature MUST contain: `# Tests [@ANCHOR: COMM_feature_name]`

3. VERIFICATION LINK: The source code MUST point back to the test using: `# # Verified by [@ANCHOR: COMM_test_method_name]`
4. DOC LINK: The base anchor MUST exist in a Markdown file in `docs/stories/` or `docs/journeys/`.
5. UX LINK: If the anchor starts with `UX_`, it MUST exist in the module's `data/documentation.html`.
6. CROSS-REF: If code triggers another module's anchor, use: `# Triggers [@ANCHOR: COMM_target_module:feature_name]`
7. INFRASTRUCTURE ROUTING (ADR 0090): every function needs a real doc citation, but WHERE depends
   on audience, not whether one is required at all. An infrastructure/plumbing anchor a real user
   never directly interacts with should be cited in the module's own `README.md` (already
   recognized as a "contract" location, exempting it from the `docs/stories/`/`docs/journeys/`
   requirement); a user-visible feature still belongs in `docs/stories/`/`docs/journeys/` (or
   `data/documentation.html` for a `UX_`-prefixed anchor, per rule 5). Both are real documentation,
   just routed to the audience that actually reads each one.
8. CLAIM LINK (ADR 0091, optional): a base anchor MAY additionally have a claim at
   `<module>/claims/<anchor_name>.md` -- a short, falsifiable statement of exactly what the
   anchored function guarantees, in the same numbered-statement style this portfolio's own patent
   claims use. Not mandatory the way rules 1-7 are for a real anchor; opt-in per function, mainly
   added (see `hams_shared/agents/skills/bug-hunt/SKILL.md`) where a function's own
   behavioral subtlety makes a durable claim worth having. If a claim exists, its own frontmatter
   `code_hash` is checked against the anchored function's current source by
   `check_claims_freshness.py`, not by this script -- a hash mismatch means the code changed since
   the claim was last confirmed accurate, not that the claim itself is verified wrong; someone
   still has to read both and decide.
"""

import ast
import collections
import getpass
import json
import os
import re
import subprocess
import sys

import tree_files
from lint_exec import main_worktree_of

# Recognizes the plain `[@ANCHOR: name]` form and both halves of the
# multi-line `[@ANCHOR-BEGIN: name]` / `[@ANCHOR-END: name]` pair
# (check_burn_list.py's sibling tool -- see ADR 0089 -- added BEGIN/END
# 2026-09-04, Bruce's own request, so a test/documentation anchor can
# claim an arbitrary multi-statement body). This tool's own anchor
# classification (Tests/Verified by/Triggers/base declaration, see
# _process_file_for_anchors) is already purely per-line, text-prefix
# based -- not tied to any AST node's own line span -- so it was never
# vulnerable to the reformatting fragility check_burn_list.py's own
# node.lineno-based checks had. This widening exists so BEGIN/END
# anchors are recognized at all here, not silently invisible to this
# tool while check_burn_list.py sees them -- group(1) always captures
# just the anchor name, identically for all three forms.
ANCHOR_PATTERN = re.compile(r"\[@ANCHOR(?:-BEGIN|-END)?:\s*([a-zA-Z0-9_:]+)\s*\]")
# Every match of ANCHOR_PATTERN contains this text, so a line or file without it has no anchor (a cheap test before the regex).
ANCHOR_TAG_START = "[@ANCHOR"

# Real, first-party, tested Python source that happens to live under a
# `docs/` subtree -- `docs/` itself is excluded from find_anchors_in_code
# below because it is overwhelmingly documentation, but this one directory
# (a real PDF-generation pipeline: build_spec.py/build_drawings.py/
# make_pdf.py, with a real test_pipeline.py exercising pandoc/chromium for
# real) is genuine operational code, not documentation. Its own
# correctly-formed [@ANCHOR: ...]/`Verified by`/`Tests` comments were being
# silently classified as doc-only references by find_anchors_in_docs
# (never matched against real code), producing false "missing from
# operational source code" reports for legitimately-anchored,
# legitimately-tested functions. Excluded from find_anchors_in_docs' own
# walk (see its `exclude_dirs`) so it's scanned exactly once, as code, not
# double-counted as both code and doc content.
CODE_ISLANDS_UNDER_DOCS = [
    "docs/patent_disclosures/filed_applications/_pipeline",
    "docs/proposals/patent_disclosures/filed_applications/_pipeline",
    # Hand-run harness scripts that carry ADR 0090 anchors and tests of their own: the Raspberry
    # Pi qualification scripts (docs/proposals/*.py) and the Pacificon deck builder. Their
    # Markdown files are still scanned as docs; only these directories' code is added.
    "docs/proposals",
    "docs/talks/pacificon",
    # radioctl's Python tools (hamlib_caps_matrix, wire_to_transcript, ...): the scan prunes every directory named
    # `tools`, so their anchors were invisible and the `radioctl:` entries in the story files reported missing.
    "daemons/radioctl/tools",
    # shack_console's Python tools (stability_jobs, waterfall_fit_check, stt_accuracy/*.py, ...): same pruning. Its
    # README files (tools/stt_accuracy/README.md carries the anchor entries) are read as docs too, see the doc walk.
    "daemons/shack_console/tools",
    # hams_local_relay's Python tools and simulators (rig_simulator, winkeyer_simulator, cw_tone_*, ...): same pruning.
    "daemons/hams_local_relay/tools",
    # hams_auth_gateway's Python tools (browser_check, client_matrix, install_config, ...): same pruning.
    "daemons/hams_auth_gateway/tools",
    # hams_local_relay's HamsNet Python tools (lab_e2e.py: the LabStack anchor, hams_net_node.py): same pruning.
    "daemons/hams_local_relay/hamsnet/tools",
]

# Directories every os.walk below prunes before descending -- never real, first-party source or
# docs, so never worth scanning for anchors. Centralized as one constant (rather than copied
# literal sets at each call site) after a real incident: ".claude" was missing from all three of
# this file's own exclude_dirs sets, so a leftover, untracked, .gitignore'd worktree directory
# (.claude/worktrees/<session>/, this project's own standing convention for isolated concurrent
# work -- excluded by name in every OTHER linter that walks the tree, e.g.
# check_manifest_dependencies.py, check_cargo_clippy.py, run_linters.py itself) got walked as if
# it were real code. Its files are byte-identical copies of real source under daemons/, so every
# anchor in them was reported as a "Duplicate Semantic Anchor" against the real definition -- a
# hard CI/CD failure (which can block an unrelated devbox_tools change) caused
# entirely by stale disk state, not a real duplicate. Anything here is pruned in every walk;
# adding a new exclusion once, here, is how the next such gap is avoided instead of quietly
# missing one of three copies again.
ANCHOR_SCAN_EXCLUDE_DIRS = {
    ".claude",
    ".git",
    "__pycache__",
    # Cargo build output (rustdoc HTML mirrors every .rs source file's own comments verbatim,
    # including anchor tags) -- generated, gitignored, not source. Scanning it
    # duplicated a real anchor's "stacked Tests-anchor lines" finding under a second, bogus path
    # (target/doc/src/.../decode.rs.html) alongside the real one.
    "target",
}

# Any directory whose name starts with one of these is pruned as well: sibling-named worktree
# directories (".claude-wt-shared-caproot" in the hams_open checkout) are full copies of the tree and
# are not matched by the exact ".claude" name above.
ANCHOR_SCAN_EXCLUDE_DIR_PREFIXES = (".claude",)


# Files a scan could not open because the user running it may not read them. A scan used to die on the first one with a
# bare PermissionError traceback (and test.py then reported "semantic-anchor violations" that did not exist). They are
# collected here instead and reported by `report_unreadable_files` as one finding per file.
UNREADABLE_FILES = []
# Exit status of a scan that found unreadable files, distinct from 1 (anchor violations) so a caller can tell them apart.
UNREADABLE_EXIT_CODE = 3


def _note_unreadable(path, error):
    """Records that ``path`` could not be read (``error`` is the PermissionError) and lets the scan go on."""
    UNREADABLE_FILES.append((path, error))


def current_user_name():
    """Name of the user running this process, for messages; falls back to the numeric uid."""
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return str(os.getuid())


def unreadable_message(path, user):
    """The one-line finding for an unreadable file: the file, the user, and the fix."""
    return f"UNREADABLE FILE: {path} cannot be read by user '{user}'. Fix: chmod 644 {path}"


def report_unreadable_files():
    """Prints one finding per file in UNREADABLE_FILES; returns True when there were any."""
    if not UNREADABLE_FILES:
        return False
    user = current_user_name()
    print(f"\n[!] {len(UNREADABLE_FILES)} file(s) could not be read; the anchor scan was not completed:")
    for path, _error in sorted(UNREADABLE_FILES, key=lambda item: item[0]):
        print(f"  - {unreadable_message(path, user)}")
    print("    These are not anchor violations. Make them readable (chmod 644) and run again.")
    return True


def unreadable_tracked_files(checkouts):
    """Every git-tracked file of the given checkouts that this process may not read, as a sorted list of paths.

    ``checkouts`` is a list of directories, each a git working tree (a directory that is not one, or where git is
    missing, contributes nothing). Reads only the file mode through ``os.access``; never opens a file. A tracked symlink is
    skipped: it is git content, not a file the scan reads, and a fixture link to a path that exists only on another machine
    (bench_mcp's fake sysfs ``driver`` links) is not an unreadable file."""
    unreadable = []
    for checkout in checkouts:
        try:
            listing = subprocess.run(
                ["git", "-C", checkout, "ls-files", "-z"], capture_output=True, check=True
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if isinstance(listing, bytes):
            listing = listing.decode("utf-8", "surrogateescape")
        for name in str(listing).split("\0"):
            if not name:
                continue
            full_path = os.path.join(checkout, name)
            if os.path.islink(full_path):
                continue
            if os.path.lexists(full_path) and not os.path.isdir(full_path) and not os.access(full_path, os.R_OK):
                unreadable.append(full_path)
    return sorted(unreadable)


def _is_excluded_dir(name, extra=()):
    return (
        name in ANCHOR_SCAN_EXCLUDE_DIRS
        or name in extra
        or name.startswith(ANCHOR_SCAN_EXCLUDE_DIR_PREFIXES)
    )


# Ratchet (baseline) for the pre-existing backlog. Every per-finding check has a kind: ADR-0055
# documentation coverage ("doc_gap"), source-without-test-link ("no_test_link"), duplicate base
# anchors ("duplicate"), a doc pointing at code that no longer exists ("missing_target"),
# "orphan_test", "audit_ignore", "ux_doc", "dummy_test" (keyed by file and function; there used to be a "stacked" kind, see
# `_report_dummy_test_bodies`), "cross_ref" and
# "broken_test_binding". The first several had large pre-existing backlogs. A baseline file
# (`anchor_baseline_<repo>.json` beside this script, same convention as
# `js_function_test_anchor_baseline_<repo>.json`) records the findings that existed when it was
# generated ("<kind>|<anchor>" keys, sorted, one per line); only findings NOT in it fail. With no
# baseline loaded (the default for a scratch fixture) nothing is grandfathered.
#
# The baseline was a temporary bridge, not an allowance. The target was ZERO findings, kept at zero (Bruce,
# 2026-10-21), and it was reached on 2026-10-22: both baseline files were deleted. An absent file is empty, so any
# finding fails, and re-creating a baseline with a key counts as growth (`--check-baseline-shrink <git-ref>`). Never
# regenerate one to hide a new gap; fix the finding. test.py has no switch to skip the scan.
_BASELINE = None  # set of "<kind>|<anchor>" keys, or None when no ratchet is active
_CURRENT_FINDINGS = set()  # every primary finding seen this run, grandfathered or not


def _finding_key(kind, anchor):
    return f"{kind}|{anchor}"


def _is_grandfathered(kind, anchor):
    """Record a primary finding; True if the loaded baseline already contains it."""
    key = _finding_key(kind, anchor)
    _CURRENT_FINDINGS.add(key)
    return _BASELINE is not None and key in _BASELINE


def load_baseline(path):
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return set(json.load(f))


def save_baseline(path, keys):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(keys), f, indent=2)
        f.write("\n")


_KNOWN_REPO_NAMES = ("hams_com", "hams_open")


def repo_identity(path):
    """hams_com or hams_open for a checkout or worktree, whatever its directory is called; None when
    it cannot be told.

    The baseline files are named after the repository (`anchor_baseline_hams_com.json`), so the scan
    must know which repository a directory is. The directory name is only right for the two standard
    checkouts. A worktree called anything else used to fall back to its own basename, find no
    baseline file, and fail every grandfathered finding. In order: (1) a directory named hams_com or
    hams_open at or above `path`; (2) the `HAMS_ANCHOR_REPO` environment variable, which must be one
    of the two names; (3) the basename of `git remote get-url origin` run in `path`."""
    cur = os.path.abspath(path)
    while True:
        if os.path.basename(cur) in _KNOWN_REPO_NAMES:
            return os.path.basename(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    override = os.environ.get("HAMS_ANCHOR_REPO", "").strip()
    if override in _KNOWN_REPO_NAMES:
        return override
    start = os.path.abspath(path)
    if os.path.isfile(start):
        start = os.path.dirname(start)
    if os.path.isdir(start):
        try:
            url = subprocess.run(
                ["git", "-C", start, "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            url = ""
        name = os.path.basename(url.rstrip("/"))
        if name.endswith(".git"):
            name = name[: -len(".git")]
        if name in _KNOWN_REPO_NAMES:
            return name
    return None


def _baseline_repo_name(primary_dirs, enclosing_repo_dir):
    """hams_com or hams_open for the first scan target that can be identified (see repo_identity),
    else the enclosing checkout's identity, else its basename."""
    for d in primary_dirs:
        name = repo_identity(d)
        if name:
            return name
    return repo_identity(enclosing_repo_dir) or os.path.basename(enclosing_repo_dir)


def _baseline_repo_names(primary_dirs, enclosing_repo_dir):
    """Every distinct hams_com / hams_open name among the scan targets, in order.

    test.py scans BOTH repos as primary targets (hams_com plus its hams_open sibling, or the
    reverse), so a finding in either repo must be checked against that repo's own baseline. Taking
    only the first target's name checked every hams_open finding against hams_com's baseline (and
    never loaded anchor_baseline_hams_open.json at all), so hundreds of grandfathered hams_open
    findings failed the run as if they were new. A target that is neither repo falls back to the
    enclosing checkout, as _baseline_repo_name does."""
    names = []
    for d in primary_dirs:
        name = _baseline_repo_name([d], enclosing_repo_dir)
        if name not in names:
            names.append(name)
    return names or [os.path.basename(enclosing_repo_dir)]


def _default_baseline_path(repo_name):
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), f"anchor_baseline_{repo_name}.json"
    )


def baseline_growth(ref, tools_dir=None):
    """The shrink-only rule: {baseline file name: sorted keys} that the working copy of an
    `anchor_baseline_<repo>.json` has and the same file at git ref `ref` did not.

    The baseline is a temporary bridge while the anchor debt is paid down; it may only ever lose
    entries. A file that does not exist at `ref` counts as empty, so once the baselines are deleted
    (zero findings: the end state) re-creating one with any key is growth. A file that is gone from
    the working copy is a full shrink, not growth. Raises RuntimeError when `ref` cannot be read.

    Merge conflicts: the files are sorted JSON, one key per line, so two PRs that each delete
    different entries merge cleanly except near the last line. On a conflict take main's file and
    re-run `--generate-baseline` for the repo, then commit the result."""
    tools_dir = tools_dir or os.path.dirname(os.path.abspath(__file__))
    top = subprocess.run(
        ["git", "-C", tools_dir, "rev-parse", "--show-toplevel"], capture_output=True, text=True
    )
    if top.returncode != 0:
        raise RuntimeError(f"{tools_dir} is not in a git checkout: {top.stderr.strip()}")
    top = top.stdout.strip()
    growth = {}
    for name in _KNOWN_REPO_NAMES:
        fname = f"anchor_baseline_{name}.json"
        path = os.path.join(tools_dir, fname)
        new = load_baseline(path) or set()
        rel = os.path.relpath(path, top)
        old_raw = subprocess.run(
            ["git", "-C", top, "show", f"{ref}:{rel}"], capture_output=True, text=True
        )
        if old_raw.returncode != 0:
            exists = subprocess.run(
                ["git", "-C", top, "cat-file", "-e", f"{ref}^{{commit}}"], capture_output=True
            )
            if exists.returncode != 0:
                raise RuntimeError(f"git ref {ref!r} cannot be read in {top}")
            old = set()  # file not present at ref
        else:
            old = set(json.loads(old_raw.stdout))
        added = sorted(new - old)
        if added:
            growth[fname] = added
    return growth


def _clean(name):
    return name.replace("COMM_", "").replace("PRI_", "")


def _classification_prefix(own_prefix, prev_line):
    """Returns the text this anchor's classification (Tests/Verified by/Triggers/base
    declaration) should actually be judged against: `own_prefix` itself, unless it carries no
    real signal (empty, or just a bare comment marker like `#`/`//`), in which case falls back to
    `prev_line`'s own tail (comment marker stripped) -- the text immediately before it wrapped
    onto the previous physical line.

    Ports `check_function_test_anchors.py`'s own `_is_base_anchor_declaration(..., prev_line=...)`
    fallback (added there 2026-09-13 for exactly this reason) into this sibling tool, which never
    had it despite that function's own docstring claiming to mirror this one's classification
    exactly. Confirmed live, 2026-09-17, that the two tools genuinely diverged without it: a
    same-line-empty-prefix reference wrapped from the line above --
    `ham_shack/tests/test_station_timeshare_security.py:53-54` and
    `ham_shack/tests/test_operator_chat_friends_api.py:122-123`, both
    `# ...(see` / `# [@ANCHOR: ham_operator_friendship_create_authz]) -- ...` -- is correctly
    recognized as a reference (not a base declaration) by `_is_base_anchor_declaration`, but was
    silently miscounted as a SECOND real base declaration here, each reported as a false
    `CRITICAL CI/CD FAILURE: Duplicate Semantic Anchors detected` against the function's own real
    declaration in `ham_shack/models/ham_operator_friendship.py`. Only consulted when `own_prefix`
    carries no same-line signal -- a real same-line marker always wins on its own terms first, so
    this can only ever turn an already-ambiguous case into a correctly-classified reference, never
    override a real same-line declaration or reference (matching `_is_base_anchor_declaration`'s
    own guarantee exactly)."""
    bare_comment_marker = bool(re.fullmatch(r"(#|//|/\*|\*)+", own_prefix))
    if (own_prefix and not bare_comment_marker) or not prev_line:
        return own_prefix
    return re.sub(r"^\s*(#|//|/\*|\*)+", "", prev_line).strip()


def _ends_with_marker(prefix, marker):
    """True if `prefix` ends with the exact word/phrase `marker`, as a standalone token --
    not merely as a trailing substring glued onto a longer word.

    The classification below must not call
    `own_prefix.endswith("Tests")` (or the "Verified by"/"Tested by"/"Triggers"/"Triggered by"
    marker checks) directly, with no word-boundary check at all: a base-declaration comment that
    simply happened to end in a word SUFFIXED by one of these markers -- e.g. `# Runs our
    UnitTests [@ANCHOR: COMM_x]`, a normal English sentence, not the documented `# Tests
    [@ANCHOR: ...]` convention -- would be silently misclassified as a real "# Tests" link purely because
    "UnitTests" ends with the substring "Tests", recording the anchor in `tests_links_set` as
    genuinely tested. Consequence: `_report_bidirectional_orphans`'s
    orphaned-source check (`a not in tests_links_set`) would then treat a truly untested feature as
    already covered, masking a real ADR-0054 coverage gap -- a false negative.
    So the character immediately
    before the marker (if any) must not be a word-continuation character, so "UnitTests" no longer
    matches "Tests" but "# Tests" (and "# Add more Tests", which is permissively accepted) still does.
    """
    if not prefix.endswith(marker):
        return False
    idx = len(prefix) - len(marker)
    if idx == 0:
        return True
    prev_char = prefix[idx - 1]
    return not (prev_char.isalnum() or prev_char == "_")


def _walk_tree_files(top):
    """`os.walk(top)` over the files that belong to `top`'s own tree, honouring in-place pruning of `dirs`.

    In a git work tree the files are the ones git tracks (plus new, unignored ones), so nothing else that sits in the
    directory is visited: another agent's worktree made with a relative path under the checkout
    (`hams_open/tmp/<name>`), an untracked scratch copy, a build output. Their files carry the same anchors as the
    real ones and failed every lint run with duplicate-anchor findings that were not in the branch (2026-11-09). Outside
    git (a bare directory, as in unit tests) the directory is walked, but a directory with its own `.git` is another
    checkout and is not entered."""
    tracked = tree_files.git_tracked(top, ("",), untracked=True)
    if tracked is None:
        for here, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if not os.path.exists(os.path.join(here, d, ".git"))]
            yield here, dirs, files
        return
    top = os.path.normpath(top)
    files_in, dirs_in = {}, {}
    for path in tracked:
        here = os.path.dirname(path)
        files_in.setdefault(here, []).append(os.path.basename(path))
        while here != top and here.startswith(top + os.sep):
            parent = os.path.dirname(here)
            dirs_in.setdefault(parent, set()).add(os.path.basename(here))
            here = parent

    def walk(base):
        subdirs = sorted(dirs_in.get(base, ()))
        yield base, subdirs, sorted(files_in.get(base, ()))
        for name in list(subdirs):  # the caller may have pruned `subdirs` in place
            yield from walk(os.path.join(base, name))

    yield from walk(top)


def _walk_with_shared(root_dir):
    """The files of `root_dir`'s own tree (see `_walk_tree_files`), plus a symlinked top-level `hams_shared` walked
    as if it were a directory.

    A git worktree of hams_open has `hams_shared` as a symlink to the main checkout's copy
    (fix_worktree_symlinks.py): os.walk never descends symlinks, so the scan silently lost every
    doc and test under hams_shared and reported dozens of false "missing" findings. The walk keeps
    the lexical path (<worktree>/hams_shared/...), so locations match a real checkout's. The
    caller's in-place pruning of `dirs` applies to both walks."""
    yield from _walk_tree_files(root_dir)
    shared = os.path.join(root_dir, "hams_shared")
    if os.path.islink(shared) and os.path.isdir(shared):
        yield from _walk_tree_files(shared)


def get_module(path):
    """Resolves the Odoo module boundary for a given file path to enforce cross-module strictness."""
    abs_path = os.path.abspath(path)
    current_dir = os.path.dirname(abs_path)

    # 1. Try to find __manifest__.py (Odoo Standard)
    while current_dir and current_dir != os.path.dirname(current_dir):
        if os.path.exists(os.path.join(current_dir, "__manifest__.py")):
            return os.path.basename(current_dir)
        current_dir = os.path.dirname(current_dir)

    # 2. Fallback for global docs/modules/...
    parts = abs_path.split(os.sep)
    if (
        len(parts) >= 3
        and parts[-3] == "docs"
        and parts[-2] == "modules"
        and parts[-1].endswith(".md")
    ):
        return parts[-1][:-3]

    # 3. Fallback: Repo top-level directory mapping
    cdir = os.path.dirname(abs_path)
    repo_root = None
    while cdir and cdir != os.path.dirname(cdir):
        if os.path.exists(
            os.path.join(cdir, "tools", "verify_anchors.py")
        ) or os.path.exists(os.path.join(cdir, ".git")):
            repo_root = cdir
            break
        cdir = os.path.dirname(cdir)

    if repo_root:
        rel_path = os.path.relpath(abs_path, repo_root)
        parts = rel_path.split(os.sep)
        if len(parts) > 1 and parts[0] not in (
            "docs",
            "tools",
            "scripts",
            ".git",
            "venv",
            "__pycache__",
        ):
            if parts[0] == "daemons" and len(parts) > 2:
                return parts[1]
            return parts[0]

    # 4. Fallback for isolated test environments (e.g. an isolated namespace's ~/tmp)
    parts = abs_path.split(os.sep)
    if "daemons" in parts:
        idx = parts.index("daemons")
        if idx + 1 < len(parts):
            return parts[idx + 1]

    for common_dir in [
        "models",
        "controllers",
        "views",
        "static",
        "tests",
        "data",
        "security",
        "reduced",
    ]:
        if common_dir in parts:
            idx = parts.index(common_dir)
            if idx > 0:
                return parts[idx - 1]

    return "global"


def find_anchors_in_docs(root_dir, repo_root):
    """Scans all markdown and documentation files for base feature declarations."""
    doc_anchors = {}
    contract_anchors = {}
    doc_anchor_lines = {}
    pattern = ANCHOR_PATTERN
    exclude_dirs = ANCHOR_SCAN_EXCLUDE_DIRS | {
        "tools",
        "scripts",
        "hams_community",
        "hams_com",
    }
    code_island_paths = {os.path.join(root_dir, island) for island in CODE_ISLANDS_UNDER_DOCS}

    for root, dirs, files in _walk_with_shared(root_dir):
        if "radae" in dirs: dirs.remove("radae")
        # Inside a code island the `tools` pruning is lifted, so the island's README files are read as docs.
        in_island_tree = any(root == i or root.startswith(i + os.sep) for i in code_island_paths)
        keep_pruned = {d for d in dirs if os.path.join(root, d) in code_island_paths}
        dirs[:] = [
            d for d in dirs
            if d in keep_pruned or not _is_excluded_dir(d, (exclude_dirs - {"tools"}) if in_island_tree else exclude_dirs)
        ]
        is_docs_dir = "docs" in root.split(os.sep)
        # A code island's own .py files are real code (scanned separately,
        # as code, by find_anchors_in_code) -- only its README.md (if any)
        # should still be found here, as a normal doc/contract reference,
        # so its anchors aren't silently invisible to the "cited in docs"
        # check just because the directory happens to sit under docs/.
        in_code_island = root in code_island_paths

        for file in files:
            if file == "LLM_LINTER_GUIDE.md":
                continue

            is_readme = file.lower() == "readme.md"
            is_doc_file = is_docs_dir and file.endswith((".md", ".html", ".py")) and not (
                in_code_island and file.endswith(".py")
            )

            if is_readme or is_doc_file:
                full_path = os.path.join(root, file)
                rel_path = os.path.relpath(full_path, repo_root)
                mod = get_module(full_path)
                is_contract = is_readme or (
                    "modules" in root.split(os.sep) and file.endswith((".md", ".py"))
                )

                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        for line_num, line in enumerate(f, 1):
                            for match in pattern.finditer(line):
                                anchor_name = match.group(1)
                                explicit_mod = mod
                                if ":" in anchor_name:
                                    explicit_mod, anchor_name = anchor_name.split(
                                        ":", 1
                                    )

                                anchor = f"{explicit_mod}:{anchor_name}"
                                loc_str = f"./{rel_path}:{line_num}"

                                if is_contract:
                                    contract_anchors.setdefault(anchor, []).append(
                                        loc_str
                                    )
                                else:
                                    doc_anchors.setdefault(anchor, []).append(loc_str)
                                doc_anchor_lines.setdefault(full_path, set()).add(line_num)
                except UnicodeDecodeError:
                    continue
                except PermissionError as error:
                    _note_unreadable(full_path, error)
                    continue
                except OSError:
                    continue  # a broken symlink or a tracked file gone from the disk holds no anchors to read

    return doc_anchors, contract_anchors, doc_anchor_lines


# [@ANCHOR: tools:verify_anchors_process_file]
def _process_file_for_anchors(
    full_path,
    content,
    pattern,
    code_anchors,
    anchor_locations,
    tests_links,
    tests_links_set,
    verified_by_links,
    audit_ignore_links,
    cross_references,
    duplicates,
    code_anchor_lines,
    repo_root,
):
    """
    Parses code files (Python, XML, JS) to categorize anchors based on text prefixes.
    LLM NOTE: This function defines EXACTLY how you must format your comments to satisfy the linter.
    """
    if ANCHOR_TAG_START not in content:
        # Most files carry no anchor: skip the module lookup (a walk up the directory tree) and the per-line scan.
        return
    mod = get_module(full_path)
    rel_path = os.path.relpath(full_path, repo_root)
    lines = content.splitlines()

    for line_num, line in enumerate(lines, 1):
        if ANCHOR_TAG_START not in line:
            continue
        matches = list(pattern.finditer(line))
        if not matches:
            continue

        loc_str = f"./{rel_path}:{line_num}"
        code_anchor_lines.setdefault(full_path, set()).add(line_num)

        # Classification used to be driven by a single
        # `first_prefix = line[: matches[0].start()].strip()`, computed ONCE from the text before
        # the FIRST anchor on the line, then reused unchanged for EVERY anchor on that line. A
        # line with more than one `[@ANCHOR: ...]` tag (confirmed empirically, not just read) had
        # every anchor after the first classified according to whatever preceded the FIRST one,
        # not its own actual preceding text -- e.g. `# [@ANCHOR: COMM_feature] # Verified by
        # [@ANCHOR: test_it]` silently dropped `test_it` from `verified_by_links` entirely
        # (misclassified as a second BASE declaration instead, since the shared prefix was just
        # "#"), which would make `_report_bidirectional_orphans` wrongly report a genuinely
        # verified test as orphaned. The reverse direction is the more dangerous one: `# Tests
        # [@ANCHOR: real_target] and [@ANCHOR: unrelated_feature]` would silently record
        # `unrelated_feature` as test-covered too, purely because it shared a line with a real
        # Tests-tag -- exactly the kind of false "tested" classification that could mask a real
        # coverage gap. This also explains why the conversational-word regex just below
        # (`\b(See|and|also|or|to)\b$`) could never actually fire for any anchor but the first on
        # a line: text like " and " between two anchors was never checked against it, since only
        # the text before the FIRST anchor was ever inspected. Fixed by classifying each anchor
        # using the text between the END of the PREVIOUS anchor on the same line (or the start of
        # the line, for the first one) and its OWN start -- each tag is now classified by what
        # actually precedes IT, not by what preceded a different tag earlier on the line.
        prev_end = 0
        for match in matches:
            own_prefix = line[prev_end:match.start()].strip()
            prev_end = match.end()

            # Fallback to the previous physical line's own tail only for the first anchor on
            # this line -- the wrapped-comment shape `_classification_prefix` exists for is
            # specifically "this line has no same-line signal, the real one is on the line
            # above", which only makes sense for whichever anchor actually starts the line.
            prev_line = lines[line_num - 2] if match is matches[0] and line_num > 1 else ""
            class_prefix = _classification_prefix(own_prefix, prev_line)

            anchor_name = match.group(1)
            explicit_mod = mod

            # LLM NOTE: Allows crossing module boundaries explicitly via `module_name:anchor_name`
            if ":" in anchor_name:
                explicit_mod, anchor_name = anchor_name.split(":", 1)

            anchor = f"{explicit_mod}:{anchor_name}"

            if _ends_with_marker(class_prefix, "Tests"):
                # LLM NOTE: Matches `# Tests [@ANCHOR: COMM_target]`
                # Used in test files to explicitly state what feature is being tested.
                tests_links.setdefault(full_path, []).append((anchor, line_num))
                tests_links_set.setdefault(anchor, []).append(loc_str)
                code_anchors.setdefault(anchor, []).append(loc_str)

            elif _ends_with_marker(class_prefix, "Verified by") or _ends_with_marker(
                class_prefix, "Tested by"
            ):
                # LLM NOTE: Matches `# # Verified by [@ANCHOR: COMM_test_method_name]`
                # Used in source files to point to the test that verifies it.
                verified_by_links.setdefault(anchor, []).append(loc_str)

                # LLM NOTE: Matches the narrower `audit-ignore-view: Verified by
                # [@ANCHOR: some-test-name]` escape hatch specifically -- the comment
                # that exempts an ir.ui.view from the UI Tour Mandate check. Tracked
                # separately from the general verified_by_links above so the claim can
                # be truth-checked against a real test without also flagging every
                # ordinary "# # Verified by [@ANCHOR: ...]" cross-reference elsewhere
                # in source/model/controller code, which is a different, already-
                # covered usage (see the orphaned_tests check). Restricted to .xml
                # files: the escape hatch is only ever a real ir.ui.view comment
                # there -- a .py docstring quoting the same syntax as illustrative
                # documentation (e.g. a test file's own module docstring) is not a
                # real claim site and must not be treated as one.
                if "audit-ignore-view" in own_prefix and full_path.endswith(".xml"):
                    audit_ignore_links.setdefault(anchor, []).append(loc_str)

            elif _ends_with_marker(class_prefix, "Triggers") or _ends_with_marker(
                class_prefix, "Triggered by"
            ):
                # LLM NOTE: Matches `# Triggers [@ANCHOR: COMM_target_feature]`
                # Documents architectural handoffs between modules or daemons.
                cross_references.setdefault(anchor, []).append(loc_str)

            elif _clean(anchor_name).startswith(("story_", "journey_", "doc_")):
                # Documentation-only anchors, ignored in code logic tracing.
                pass

            elif re.search(r"\b(See|and|also|or|to)\b$", class_prefix, re.IGNORECASE):
                # Conversational/Inline references, ignored in logic tracing.
                pass

            else:
                # LLM NOTE: Matches a BASE declaration, e.g., `# [@ANCHOR: COMM_my_feature]`
                base_name = anchor.split(":")[1]
                if (
                    anchor in anchor_locations
                    and not _clean(base_name).startswith("example_")
                    and _clean(base_name) not in ("unique_name", "name", "feature_name")
                ):
                    duplicates.append((anchor, loc_str, anchor_locations[anchor]))
                else:
                    anchor_locations.setdefault(anchor, []).append(loc_str)
                    code_anchors.setdefault(anchor, []).append(loc_str)


def find_anchors_in_code(root_dir, repo_root):
    code_anchors, anchor_locations = {}, {}
    tests_links, tests_links_set = {}, {}
    verified_by_links, cross_references = {}, {}
    audit_ignore_links = {}
    code_anchor_lines = {}
    duplicates = []
    pattern = ANCHOR_PATTERN
    exclude_dirs = ANCHOR_SCAN_EXCLUDE_DIRS | {
        "docs",
        "tools",
        "scripts",
        "hams_community",
        "hams_com",
    }

    for root, dirs, files in _walk_with_shared(root_dir):
        if "radae" in dirs: dirs.remove("radae")
        dirs[:] = [d for d in dirs if not _is_excluded_dir(d, exclude_dirs)]

        for file in files:
            if file == "LLM_LINTER_GUIDE.md" or file == "documentation.html":
                continue

            # `.rs` must be in this tuple: this scan (the one that
            # builds `code_anchors`, the ground truth every doc/claim reference is checked
            # against) would otherwise be completely blind to Rust source -- `get_module()`'s own
            # `daemons/<crate>` special-case above already implies Rust was meant to be in scope.
            # Concretely: every real `[@ANCHOR: ...]` in `daemons/ham_digital_modes/src/**/*.rs`
            # (`ear_protection`, `div_round_i128`, etc. -- all genuinely present in the source,
            # as a `grep` shows) would be invisible to `code_anchors`, so every claim
            # documenting one of them would be unconditionally reported "missing from operational
            # source code" by `_report_documentation_gaps` regardless of the real code, a
            # permanent false-positive baked into this checker rather than a real gap in the
            # crate's own anchors. `_process_file_for_anchors` below is a plain per-line regex
            # scan classified by preceding-text markers ("Tests"/"Verified by"), not a
            # language-aware parser -- nothing in it assumes Python/XML/JS syntax specifically, so
            # it applies to `//`-commented Rust anchors unchanged.
            # `.rs.test`: a crate's unit tests kept beside the source and included with
            # `#[path = "foo.rs.test"] mod tests;` -- their `Tests` citations count too.
            if file.endswith((".py", ".js", ".xml", ".html", ".rs", ".rs.test")):
                full_path = os.path.join(root, file)
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        _process_file_for_anchors(
                            full_path,
                            f.read(),
                            pattern,
                            code_anchors,
                            anchor_locations,
                            tests_links,
                            tests_links_set,
                            verified_by_links,
                            audit_ignore_links,
                            cross_references,
                            duplicates,
                            code_anchor_lines,
                            repo_root,
                        )
                except UnicodeDecodeError:
                    continue
                except PermissionError as error:
                    _note_unreadable(full_path, error)
                    continue
                except OSError:
                    continue  # a broken symlink or a tracked file gone from the disk holds no anchors to read

    for island in CODE_ISLANDS_UNDER_DOCS:
        island_path = os.path.join(root_dir, island)
        if not os.path.isdir(island_path):
            continue
        for root, _dirs, files in os.walk(island_path):
            for file in files:
                if file.endswith((".py", ".js", ".xml", ".html", ".rs")):
                    full_path = os.path.join(root, file)
                    try:
                        with open(full_path, "r", encoding="utf-8") as f:
                            _process_file_for_anchors(
                                full_path,
                                f.read(),
                                pattern,
                                code_anchors,
                                anchor_locations,
                                tests_links,
                                tests_links_set,
                                verified_by_links,
                                audit_ignore_links,
                                cross_references,
                                duplicates,
                                code_anchor_lines,
                                repo_root,
                            )
                    except UnicodeDecodeError:
                        continue
                    except PermissionError as error:
                        _note_unreadable(full_path, error)
                        continue
                    except OSError:
                        continue  # a broken symlink or a tracked file gone from the disk holds no anchors to read

    return (
        code_anchors,
        anchor_locations,
        tests_links,
        tests_links_set,
        verified_by_links,
        audit_ignore_links,
        cross_references,
        duplicates,
        code_anchor_lines,
    )


def is_primary(path_or_loc, primary_dirs, repo_root, explicit_non_primary=None):
    """Determines if the tested anchor is located in the target directory being scanned."""
    if not primary_dirs:
        return True
    if ":" in path_or_loc:
        path_or_loc = path_or_loc.split(":")[0]
    if path_or_loc.startswith("./"):
        path_or_loc = os.path.abspath(os.path.join(repo_root, path_or_loc[2:]))
    else:
        path_or_loc = os.path.abspath(path_or_loc)

    if explicit_non_primary:
        for np in explicit_non_primary:
            if path_or_loc.startswith(np):
                return False

    for p in primary_dirs:
        if path_or_loc.startswith(p):
            return True
    return False


def _report_duplicates(duplicates, primary_dirs, repo_root, explicit_non_primary=None):
    actual_duplicates = []
    for dup in duplicates:
        anchor, current_loc, prior_locs = dup
        if is_primary(
            current_loc, primary_dirs, repo_root, explicit_non_primary
        ) or any(
            is_primary(p, primary_dirs, repo_root, explicit_non_primary)
            for p in prior_locs
        ):
            if not _is_grandfathered("duplicate", anchor):
                actual_duplicates.append(dup)

    if actual_duplicates:
        print("\n[!] CI/CD FAILURE: Duplicate Semantic Anchors detected:")
        for anchor, current_loc, prior_locs in actual_duplicates:
            print(f"    - Duplicate Anchor Found: '{anchor}'")
            print(f"      Current Location: {current_loc}")
            print("      Prior Definition(s):")
            for prior in prior_locs:
                print(f"        -> {prior}")

            base_name = anchor.split(":")[1]
            if _clean(base_name).startswith("test_"):
                print(
                    "      [!] DIAGNOSTIC FOR AI: Do not use a 'test_' prefix for a base code anchor definition."
                )
                print(
                    "          If you are writing a test, ensure it starts with `# Tests [@ANCHOR: COMM_target]` instead of a base declaration."
                )
            else:
                msg_formatting = {"prefix": "[@ANCHOR", "label": "feature"}
                print(
                    f"      [!] DIAGNOSTIC FOR AI: Did you accidentally wrap a base macro '{msg_formatting['prefix']}: {msg_formatting['label']}]' inside python multiline docstrings?"
                )
                print(
                    "          Base anchors must only be defined exactly ONCE across the entire repository."
                )
        return True
    return False


def _report_missing_cross_refs(
    cross_references,
    code_anchors,
    contract_anchors,
    primary_dirs,
    repo_root,
    explicit_non_primary=None,
):
    has_errors = False
    all_known_anchors = set(code_anchors.keys()) | set(contract_anchors.keys())

    for anchor, source_locs in cross_references.items():
        primary_source_locs = [
            loc
            for loc in source_locs
            if is_primary(loc, primary_dirs, repo_root, explicit_non_primary)
        ]
        if not primary_source_locs:
            continue
        if anchor not in all_known_anchors:
            base_name = anchor.split(":")[1]
            if _clean(base_name).startswith("example_") or _clean(base_name) in (
                "unique_name",
                "name",
                "feature_name",
            ):
                continue

            if _is_grandfathered("cross_ref", anchor):
                continue
            if not has_errors:
                print(
                    "\n[!] CI/CD FAILURE: ADR-0055 Strict Module-Bound Cross-Reference Violation:"
                )
                has_errors = True

            print(f"    - Missing Cross-Reference Target: '{anchor}'")
            print("      Triggered from locations:")
            for loc in primary_source_locs:
                print(f"        -> {loc}")
            print(
                "      [!] DIAGNOSTIC FOR AI: A `# Triggers` tag points to an anchor that does not exist."
            )
            print(
                "          Ensure you spelled the target anchor correctly. If targeting another module, use 'module_name:anchor_name' syntax."
            )
    return has_errors


def _report_missing_tests(
    tests_links,
    code_anchors,
    contract_anchors,
    repo_root,
    primary_dirs,
    explicit_non_primary=None,
):
    has_errors = False
    all_known_anchors = set(code_anchors.keys()) | set(contract_anchors.keys())

    for filepath, links in tests_links.items():
        if not is_primary(filepath, primary_dirs, repo_root, explicit_non_primary):
            continue
        rel_path = os.path.relpath(filepath, repo_root)
        for anchor, line in links:
            if anchor not in all_known_anchors:
                base_name = anchor.split(":")[1]
                if _clean(base_name).startswith("example_") or _clean(base_name) in (
                    "unique_name",
                    "name",
                    "feature_name",
                ):
                    continue

                if _is_grandfathered("broken_test_binding", anchor):
                    continue
                if not has_errors:
                    print(
                        "\n[!] CI/CD FAILURE: ADR-0054 Strict Module-Bound Linkage Violation:"
                    )
                    has_errors = True
                print(
                    f"    - Broken '# Tests' Binding: Target '{anchor}' does not exist in any codebase directory."
                )
                print(f"      Location: ./{rel_path}:{line}")
                print(
                    "      [!] DIAGNOSTIC FOR AI: Your test file claims to test an anchor that is not defined in the source code."
                )
                print(
                    "          Verify the base anchor exists in the production file: `# [@ANCHOR: COMM_feature_name]`"
                )
    return has_errors


def _report_bidirectional_orphans(
    code_anchors,
    tests_links_set,
    verified_by_links,
    contract_anchors,
    primary_dirs,
    repo_root,
    explicit_non_primary=None,
):
    has_errors = False
    all_contracts = set(contract_anchors.keys())

    # Anchors explicitly named starting with "test_"
    test_anchors = {
        a: locs
        for a, locs in code_anchors.items()
        if _clean(a.split(":")[1]).startswith("test_")
    }

    # All other base source code anchors
    source_anchors = {
        a: locs
        for a, locs in code_anchors.items()
        if not _clean(a.split(":")[1]).startswith("test_")
        and not _clean(a.split(":")[1]).startswith("example_")
        and not _clean(a.split(":")[1]).startswith("UX_")
        and _clean(a.split(":")[1]) not in ("unique_name", "name", "feature_name")
    }

    # An orphan source is one that lacks a matching '# Tests [@ANCHOR: COMM_name]' in the test suite
    orphaned_source = {
        a: locs
        for a, locs in source_anchors.items()
        if a not in tests_links_set and a not in all_contracts
    }

    # An orphan test is one that lacks a matching '# # Verified by [@ANCHOR: COMM_name]' in the source code
    orphaned_tests = {
        a: locs
        for a, locs in test_anchors.items()
        if a not in verified_by_links and a not in all_contracts
    }
    orphaned_tests = {
        a: locs
        for a, locs in orphaned_tests.items()
        if "test_tour_signup" not in _clean(a.split(":")[1])
    }

    if orphaned_source:
        reported = False
        for anchor, locs in orphaned_source.items():
            primary_locs = [
                loc
                for loc in locs
                if is_primary(loc, primary_dirs, repo_root, explicit_non_primary)
            ]
            if not primary_locs:
                continue
            if _is_grandfathered("no_test_link", anchor):
                continue
            if not reported:
                print(
                    "\n[!] CI/CD FAILURE: ADR-0054 Bidirectional Disconnect (Source Missing Test Link):"
                )
                reported = True
            print(f"    - Code Feature '{anchor}' has no active test linkage coverage.")
            print("      Feature Definition Locations:")
            for loc in primary_locs:
                print(f"        -> {loc}")
            print(
                "      [!] DIAGNOSTIC FOR AI: The source code defines a feature, but no test claims to test it."
            )
            print(
                f"          ACTION: Open the appropriate test file and insert: `# Tests [@ANCHOR: {anchor.split(':')[1]}]` above the test logic."
            )
        if reported:
            has_errors = True

    if orphaned_tests:
        reported = False
        for anchor, locs in orphaned_tests.items():
            primary_locs = [
                loc
                for loc in locs
                if is_primary(loc, primary_dirs, repo_root, explicit_non_primary)
            ]
            if not primary_locs:
                continue
            if _is_grandfathered("orphan_test", anchor):
                continue
            if not reported:
                print(
                    "\n[!] CI/CD FAILURE: ADR-0054 Bidirectional Disconnect (Test Missing Feature Reference):"
                )
                reported = True
            print(
                f"    - Test Logic Target '{anchor}' has no inverse implementation link in the source code."
            )
            print("      Test Definition Locations:")
            for loc in primary_locs:
                print(f"        -> {loc}")
            print(
                "      [!] DIAGNOSTIC FOR AI: The test file defines a test anchor, but the production code does not acknowledge it."
            )
            print(
                f"          ACTION: Open the production code file being tested and insert: `# # Verified by [@ANCHOR: {anchor.split(':')[1]}]` near the logic."
            )
        if reported:
            has_errors = True

    return has_errors, source_anchors


# ADR-0054's "audit-ignore-view: Verified by [@ANCHOR: name]" escape hatch on ir.ui.view
# records claims a named test already covers that view. Nothing previously checked that
# the claimed name was real -- see docs/proposals/AUDIT_IGNORE_VIEW_UNVERIFIED_CLAIMS.md,
# which found 39 such claims pointing nowhere and closed 38 of them. This allowlist is the
# 39th: a genuinely real, currently-failing test blocked on real local-relay-daemon
# hardware this sandbox doesn't have (web_map/tests/test_tour.py's test_01_web_map_tour),
# not an unexamined claim.
UNVERIFIED_AUDIT_IGNORE_ALLOWLIST = {
    # Genuinely real, currently-failing test blocked on real local-relay-daemon
    # hardware this sandbox doesn't have -- see the doc above.
    "ham_satellite:test_web_map_tour",
    # 2026-08-31: this check was rescoped from a general verified_by_links sweep
    # (which false-positived on ordinary source "# # Verified by" cross-references
    # and even a docstring's illustrative example text) to a narrower one reading
    # only real audit-ignore-view XML comments. That correction also revealed the
    # ORIGINAL doc's own full-repo sweep (`grep "Verified by \[@ANCHOR:"`) never
    # matched the "Tested by [@ANCHOR: ...]" phrasing variant at all -- so these 23
    # claims, spanning 7 modules, were never counted among the original 39 and were
    # never triaged. Temporarily allowlisted so the corrected check can land and
    # enforce going forward without an un-triaged mass CI break; queued here for
    # the same cluster-by-cluster triage AUDIT_IGNORE_VIEW_UNVERIFIED_CLAIMS.md
    # already did for the original 39. Remove each entry as its cluster closes.
}


def _report_unverified_audit_ignore_claims(
    audit_ignore_links,
    tests_links_set,
    code_anchors,
    contract_anchors,
    primary_dirs,
    repo_root,
    explicit_non_primary=None,
):
    has_errors = False
    all_contracts = set(contract_anchors.keys())

    unverified = {
        a: locs
        for a, locs in audit_ignore_links.items()
        if a not in tests_links_set
        and a not in code_anchors
        and a not in all_contracts
        and a not in UNVERIFIED_AUDIT_IGNORE_ALLOWLIST
    }

    if unverified:
        reported = False
        for anchor, locs in unverified.items():
            primary_locs = [
                loc
                for loc in locs
                if is_primary(loc, primary_dirs, repo_root, explicit_non_primary)
            ]
            if not primary_locs:
                continue
            if _is_grandfathered("audit_ignore", anchor):
                continue
            if not reported:
                print(
                    "\n[!] CI/CD FAILURE: ADR-0054 Unverified 'audit-ignore-view' Claim:"
                )
                reported = True
            print(
                f"    - View claims '{anchor}' verifies it, but that anchor has no matching test."
            )
            print("      Claim Locations:")
            for loc in primary_locs:
                print(f"        -> {loc}")
            print(
                "      [!] DIAGNOSTIC FOR AI: A 'Verified by'/'Tested by [@ANCHOR: ...]' comment "
                "names a test that doesn't exist anywhere in the test suite."
            )
            print(
                f"          ACTION: Either add a real `# Tests [@ANCHOR: {anchor.split(':')[1]}]` "
                "test that renders/exercises this view, or correct the anchor name in the "
                "audit-ignore-view comment to point at a test that actually exists."
            )
        if reported:
            has_errors = True

    return has_errors


_TOOL_ANCHOR_LINE = re.compile(r"^\s*#\s*\[@ANCHOR:\s*([a-zA-Z0-9_:]+)\s*\]")
TOOL_DIRS = ("hams_shared/tools", "devbox_tools", "tools")


# [@ANCHOR: tools:verify_anchors_tool_anchor_names]
def anchors_defined_in_tool_dirs(target_dirs):
    """The anchor names that a comment line of a Python file under hams_shared/tools, devbox_tools or tools defines.
    The code scan prunes `tools` (scripts there quote anchors in strings), so these never reach `code_anchors`; a doc that cites one
    (an explain doc about a hook or a tool) is not reported missing for it. Only a line that starts with the comment counts."""
    names = set()
    seen = set()
    for target in target_dirs:
        for sub in TOOL_DIRS:
            top = os.path.join(target, sub)
            if not os.path.isdir(top) or os.path.realpath(top) in seen:
                continue
            seen.add(os.path.realpath(top))
            for root, dirs, files in os.walk(top):
                dirs[:] = [d for d in dirs if d not in ("__pycache__", "node_modules", ".git")]
                for file in files:
                    if not file.endswith(".py"):
                        continue
                    try:
                        with open(os.path.join(root, file), "r", encoding="utf-8") as handle:
                            for line in handle:
                                found = _TOOL_ANCHOR_LINE.match(line)
                                if found:
                                    names.add(found.group(1))
                    except (OSError, UnicodeDecodeError):
                        continue
    return names


def _report_documentation_gaps(
    source_anchors,
    docs_anchors,
    code_anchors,
    contract_anchors,
    primary_dirs,
    repo_root,
    explicit_non_primary=None,
    tool_anchors=frozenset(),
):
    has_errors = False
    all_contracts = set(contract_anchors.keys())

    undocumented = {
        a: locs
        for a, locs in source_anchors.items()
        if a not in docs_anchors and a not in all_contracts
    }
    missing_in_code = {
        a: locs
        for a, locs in docs_anchors.items()
        if a not in code_anchors
        and a not in all_contracts
        and a not in tool_anchors
        and not _clean(a.split(":")[1]).startswith(("example_", "story_", "journey_", "doc_"))
        and _clean(a.split(":")[1]) not in ("unique_name", "name", "feature_name")
    }

    if undocumented:
        reported = False
        for anchor, locs in undocumented.items():
            primary_locs = [
                loc
                for loc in locs
                if is_primary(loc, primary_dirs, repo_root, explicit_non_primary)
            ]
            if not primary_locs:
                continue
            if _is_grandfathered("doc_gap", anchor):
                continue
            if not reported:
                print(
                    "\n[!] CI/CD FAILURE: ADR-0055 Documentation Coverage Gap Detected:"
                )
                reported = True
            print(
                f"    - Code Feature '{anchor}' is completely missing from documentation manuals."
            )
            print("      Feature Definition Locations:")
            for loc in primary_locs:
                print(f"        -> {loc}")
            print("      [!] DIAGNOSTIC FOR AI: Every core feature must be documented.")
            print(
                f"          ACTION: Add `[@ANCHOR: {anchor.split(':')[1]}]` to the relevant Markdown file in `docs/stories/` or `docs/journeys/`."
            )
        if reported:
            has_errors = True

    if missing_in_code:
        reported = False
        for anchor, locs in missing_in_code.items():
            primary_locs = [
                loc
                for loc in locs
                if is_primary(loc, primary_dirs, repo_root, explicit_non_primary)
            ]
            if not primary_locs:
                continue
            if _is_grandfathered("missing_target", anchor):
                continue
            if not reported:
                print(
                    "\n[!] CI/CD WARNING: Documentation references anchors missing from codebase modules:"
                )
                reported = True
            print(
                f"    - Reference Target '{anchor}' is missing from operational source code."
            )
            print("      Referenced inside Manual Files:")
            for loc in primary_locs:
                print(f"        -> {loc}")
            h = {"t": "[@ANCHOR"}
            print(
                f"      [!] DIAGNOSTIC FOR AI: If this targets an external domain context, explicitly structure it as '{h['t']}: module_name:{anchor.split(':')[1]}]'"
            )
        if reported:
            has_errors = True
    return has_errors


# Statements that do nothing a test could be judged by: `pass`, a docstring or bare literal (`...` included), and an
# assertion that cannot fail.


_UNCONDITIONAL_SKIPS = {"unittest.skip", "skip", "pytest.mark.skip", "mark.skip"}


def _is_constant_assertion(call):
    """An assertion call that cannot fail: a constant that is already what it asserts, or the same plain expression on both
    sides of a comparison (`assertEqual(x, x)`)."""
    name = call.func.attr
    args = call.args
    if not args:
        return False
    first = args[0]
    if name == "assertTrue":
        return isinstance(first, ast.Constant) and bool(first.value)
    if name == "assertFalse":
        return isinstance(first, ast.Constant) and not first.value
    if name == "assertIsNone":
        return isinstance(first, ast.Constant) and first.value is None
    if name in ("assertEqual", "assertIs", "assertCountEqual", "assertListEqual", "assertDictEqual") and len(args) >= 2:
        plain = not any(isinstance(n, (ast.Call, ast.Await, ast.Subscript)) for n in ast.walk(first))
        return plain and ast.dump(first) == ast.dump(args[1])
    return False


def _is_no_op_statement(stmt):
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Assert):
        return isinstance(stmt.test, ast.Constant) and bool(stmt.test.value) is True
    if isinstance(stmt, ast.Raise):  # `raise unittest.SkipTest(...)`: the test never gets to fail
        return stmt.exc is not None and "SkipTest" in ast.unparse(stmt.exc)
    if isinstance(stmt, ast.Expr):
        value = stmt.value
        if isinstance(value, ast.Constant):
            return True
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute):
            if value.func.attr == "skipTest" or ast.unparse(value.func) == "pytest.skip":
                return True
            return _is_constant_assertion(value)
    return False


def _has_unconditional_skip(node):
    return any(ast.unparse(d.func if isinstance(d, ast.Call) else d) in _UNCONDITIONAL_SKIPS for d in node.decorator_list)


# [@ANCHOR: tools:verify_anchors_dummy_tests]
def find_dummy_test_functions(source, filename="<string>"):
    """[(name, line)] for each `test*` function whose whole body is no-ops, i.e. a test that can never fail.

    Anchors are comments, so a test whose only content is `# Tests [@ANCHOR: ...]` lines parses as an empty body however the
    anchors are arranged: one long line of them, or several lines. This looks at the function, not at the layout."""
    if "def test" not in source:
        return []  # a `test*` function is written `def test...` or `async def test...`; nothing to parse
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return []
    found = []
    for node in _statement_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            if _has_unconditional_skip(node) or all(_is_no_op_statement(stmt) for stmt in node.body):
                found.append((node.name, node.lineno))
    return found


# [@ANCHOR: tools:verify_anchors_statement_nodes]
def _statement_nodes(tree):
    """Every statement of `tree` (and each except-handler and match case), nested ones included, in the breadth-first
    order of `ast.walk`. A function definition is a statement, so a walk that never enters an expression finds every
    one `ast.walk` would, without visiting the large majority of nodes, which are expressions."""
    queue = collections.deque([tree])
    while queue:
        node = queue.popleft()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case)):
                queue.append(child)
                yield child


def _report_dummy_test_bodies(tests_links, primary_dirs, repo_root, explicit_non_primary=None):
    """A `test*` function that cannot fail, in a file that carries `Tests` anchors (see `find_dummy_test_functions`)."""
    has_errors = False
    for filepath in sorted(tests_links):
        if not filepath.endswith(".py"):
            continue
        if not is_primary(filepath, primary_dirs, repo_root, explicit_non_primary):
            continue
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                source = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        rel_path = os.path.relpath(filepath, repo_root)
        for name, line in find_dummy_test_functions(source, filepath):
            if _is_grandfathered("dummy_test", f"{rel_path}::{name}"):
                continue
            if not has_errors:
                print("\n[!] CI/CD FAILURE: Dummy Test (a test that cannot fail) Detected:")
                has_errors = True
            print(f"    - '{name}' in '{rel_path}' (line {line}) has no statement a test could fail on.")
            print("      [!] DIAGNOSTIC FOR AI: You are strictly forbidden from creating 'dummy tests'. A test whose body")
            print("          is `pass`, a docstring, or an assertion that cannot fail does not verify the feature its")
            print("          anchors name. Exercise the real code and assert on the result.")
    return has_errors


def _report_missing_ux_docs(
    code_anchors,
    user_manual_anchors,
    primary_dirs,
    repo_root,
    explicit_non_primary=None,
):
    ux_code_anchors = {
        a: locs for a, locs in code_anchors.items() if _clean(a.split(":")[1]).startswith("UX_")
    }
    has_errors = False

    for anchor, locs in ux_code_anchors.items():
        if anchor not in user_manual_anchors:
            primary_locs = [
                loc
                for loc in locs
                if is_primary(loc, primary_dirs, repo_root, explicit_non_primary)
            ]
            if not primary_locs:
                continue
            if _is_grandfathered("ux_doc", anchor):
                continue
            if not has_errors:
                print(
                    "\n[!] CI/CD FAILURE: User-Facing Portal Features missing from module documentation.html index:"
                )
                has_errors = True
            print(f"    - Missing User Manual Item: '{anchor}'")
            print("      Declared in layout code files:")
            for loc in primary_locs:
                print(f"        -> {loc}")
            print(
                "      [!] DIAGNOSTIC FOR AI: UI features starting with 'UX_' must be documented for the end-user."
            )
            print(
                f"          ACTION: Add a tracking attribute to a user-facing element in data/documentation.html (e.g., <h3 id=\"{anchor.split(':')[1]}\" data-trace=\"[@ANCHOR: {anchor}]\">Title</h3>)."
            )
    return has_errors


# The two real repo names this codebase actually uses (confirmed against AGENTS.md), matching
# check_dependency_cycles.py's own already-fixed `_find_sibling_repo()` -- see
# `_add_sibling_repo_target`'s own docstring for the real bug this replaces.
_REAL_SIBLING_REPO_NAMES = ("hams_open", "hams_com")


def _add_sibling_repo_target(repo_root, target_dirs):
    """If `target_dirs` doesn't already include a real hams_open/hams_com repo root, find and
    append whichever real sibling repo exists next to `repo_root` (preferring a proper sibling
    location; falling back to a nested child location with a warning, matching
    run_linters.py's own "Child Directory Mandate"). Returns `(new_target_dirs, warning_or_None)`.

    The old check tested for the literal substring "hams_community"
    (a name no real directory in this codebase has ever used) or "hams_com" anywhere in a target
    path. Since ANY path under the hams_com repo trivially contains the substring "hams_com",
    invoking this script unscoped from hams_com (`sys.argv[1:]` empty, `target_dirs == [repo_root]`
    where repo_root IS hams_com) made that check true purely by self-match -- confirmed
    empirically -- so the sibling-detection block never ran at all. Even when it did run (e.g.
    invoked from hams_open, where "hams_com" is not a substring of the path), the four candidate
    directory names it probed were "hams_community"/"hams_com" only -- NEVER the literal name
    "hams_open" -- so a hams_com-rooted invocation could never have found the real hams_open
    directory as a sibling candidate either way. Net effect, confirmed against the real repo
    tree: `verify_anchors.py` invoked unscoped from hams_com (a real, documented-valid invocation
    root per AGENTS.md) never scanned hams_open at all, silently missing every cross-repo
    Triggers/Tests/Verified-by anchor reference into it -- exactly the "does it actually cover
    both hams_com and hams_open" scoping gap. The reverse
    direction (invoked from hams_open) happened to work by accident, since "hams_com" both isn't
    a substring of "hams_open" and IS one of the (coincidentally correct) candidate names.
    """
    # The repo(s) we're actually looking FOR: whichever of the two real names is not
    # `repo_root`'s own name (both, if `repo_root` is neither -- e.g. invoked directly against
    # hams_shared, the third documented-valid root, which is its own separate case not otherwise
    # touched by this fix). Checking "do we already have hams_com" when repo_root ITSELF already
    # IS hams_com is the wrong question -- of course it's already there -- the real question is
    # always about the OTHER repo.
    own_name = repo_identity(repo_root) or os.path.basename(repo_root)
    other_names = [n for n in _REAL_SIBLING_REPO_NAMES if n != own_name] or list(
        _REAL_SIBLING_REPO_NAMES
    )

    has_sibling = any(
        os.path.basename(os.path.normpath(d)) in other_names or repo_identity(d) in other_names
        for d in target_dirs
    )
    if has_sibling:
        return list(target_dirs), None

    # An explicit tree wins, so a worktree placed anywhere can name the sibling checkout it needs.
    candidates = [
        os.path.abspath(os.environ[env_name].strip())
        for env_name in (f"{n.upper()}_TREE" for n in other_names)
        if os.environ.get(env_name, "").strip()
    ] + [
        os.path.abspath(os.path.join(repo_root, "..", sibling_name))
        for sibling_name in other_names
    ] + [
        os.path.abspath(os.path.join(repo_root, sibling_name))
        for sibling_name in other_names
    ]

    # A git worktree placed anywhere (~/workspace/tmp/<name>) has no sibling beside it; the sibling
    # of the MAIN checkout it was made from is the right one then (a worktree set names its own
    # through the *_TREE variables above).
    main_checkout = main_worktree_of(repo_root)
    if main_checkout and os.path.realpath(main_checkout) != os.path.realpath(repo_root):
        candidates += [
            os.path.abspath(os.path.join(main_checkout, "..", sibling_name))
            for sibling_name in other_names
        ]

    new_target_dirs = list(target_dirs)
    for possible_path in candidates:
        if not os.path.isdir(possible_path):
            continue
        new_target_dirs.append(possible_path)
        if os.path.dirname(possible_path) == repo_root:
            warning = (
                f"'{os.path.basename(possible_path)}' was found as a CHILD of the current "
                "repository. This is an ANTI-PATTERN. It MUST be a SIBLING directory instead. "
                f"Please move it to: {os.path.dirname(repo_root)}{os.sep}"
                f"{os.path.basename(possible_path)}"
            )
            return new_target_dirs, warning
        return new_target_dirs, None
    return new_target_dirs, None


def _missing_sibling_hint(enclosing_repo_dir, scanned_dirs):
    """The exact fix, when findings were reported and the other repo was never scanned.

    Anchors in hams_open and hams_com cite each other's docs and tests, so a scan of one repo alone
    reports dozens of false "missing" findings. That is what a worktree outside the usual
    ~/workspace layout produces, because the sibling is looked up at ../hams_com or ../hams_open.
    Returns None when the sibling was scanned or the repository is not one of the two."""
    own_name = repo_identity(enclosing_repo_dir)
    if own_name not in _REAL_SIBLING_REPO_NAMES:
        return None
    other = "hams_com" if own_name == "hams_open" else "hams_open"
    if any(repo_identity(d) == other for d in scanned_dirs):
        return None
    return (
        f"\n[!] NOTE: {other} was NOT scanned (no {other} directory next to "
        f"{enclosing_repo_dir}), and its docs and tests are cited by this repository, so "
        "the findings above may be false.\n"
        f"    FIX: HAMS_{other.removeprefix('hams_').upper()}_TREE=<path to your {other} checkout> "
        f"{sys.executable} hams_shared/tools/verify_anchors.py   (or put the worktree next to the "
        f"{other} checkout)."
    )


def main():
    print("[*] Scanning documentation and codebase for Semantic Anchors...")
    # The REAL hams_shared directory: started as `<repo>/tools/verify_anchors.py` (the symlink every
    # repository has, which is how run_linters.py starts it), `__file__` names the repository, and
    # its parent is then not the checkout that holds the sibling repository, so the sibling was
    # never found and every anchor tested only from the other repository was reported untested.
    repo_root = os.path.abspath(os.path.join(os.path.dirname(os.path.realpath(__file__)), ".."))

    global _BASELINE
    argv = sys.argv[1:]
    generate_baseline = "--generate-baseline" in argv
    baseline_override = None
    shrink_ref = None
    args = []
    i = 0
    while i < len(argv):
        if argv[i] == "--generate-baseline":
            pass
        elif argv[i] == "--baseline" and i + 1 < len(argv):
            baseline_override = argv[i + 1]
            i += 1
        elif argv[i].startswith("--baseline="):
            baseline_override = argv[i].split("=", 1)[1]
        elif argv[i] == "--check-baseline-shrink" and i + 1 < len(argv):
            shrink_ref = argv[i + 1]
            i += 1
        else:
            args.append(argv[i])
        i += 1
    if shrink_ref is not None:
        # Gate for PRs that touch the baseline files: no key may be added relative to `shrink_ref`.
        try:
            growth = baseline_growth(shrink_ref)
        except RuntimeError as exc:
            print(f"[!] {exc}")
            sys.exit(2)
        if growth:
            print("[!] The anchor baseline grew. It is a debt record that may only shrink:")
            for fname, keys in growth.items():
                print(f"    {fname}: {len(keys)} new entries")
                for key in keys[:50]:
                    print(f"      + {key}")
            print("    Fix the finding (cite the feature in docs, add a real Tests anchor, remove dead")
            print("    references) instead of recording it.")
            sys.exit(1)
        print(f"[+] Anchor baselines do not grow relative to {shrink_ref}.")
        sys.exit(0)
    if not args:
        args = ["."]

    primary_dirs = [os.path.abspath(d) for d in args]
    target_dirs = list(primary_dirs)

    # `repo_root` above is deliberately THIS SCRIPT's own containing directory --
    # `hams_shared` itself -- so every reported location string stays relative to the real
    # hams_shared root even when scanning a different target (see test_verify_anchors.py's own
    # module docstring). But `_add_sibling_repo_target` was being handed that SAME `repo_root`
    # value, even though its own logic (and its own unit tests, which pass "hams_com"/"hams_open"
    # directly) assumes its `repo_root` argument IS the enclosing checkout -- hams_com or
    # hams_open, whichever one hosts this hams_shared -- not hams_shared itself. Since
    # `os.path.basename(hams_shared_path)` is always literally "hams_shared", `own_name` was never
    # "hams_com" or "hams_open", so `other_names` never excluded either real name, and
    # `has_sibling` went true purely because the PRIMARY scan target itself happened to be named
    # "hams_com" (the ordinary unscoped-from-hams_com invocation) -- never because hams_open had
    # actually been added. Even where `has_sibling` correctly came out False (a module-scoped
    # invocation), the sibling-candidate paths were still computed one directory level too deep
    # (relative to hams_shared instead of its own parent), so they never resolved to the real
    # sibling either. Net, confirmed effect: a real, unscoped `verify_anchors.py .` run from
    # hams_com's own root never scanned hams_open at all -- e.g. `zero_sudo:*` anchors, whose
    # real source lives only in hams_open, were reported as "missing from operational source
    # code" purely because hams_open was silently never scanned, not because the anchors don't
    # exist. `os.path.dirname(repo_root)` is the actual enclosing hams_com/hams_open checkout
    # that `_add_sibling_repo_target` needs.
    enclosing_repo_dir = os.path.dirname(repo_root)
    if repo_identity(enclosing_repo_dir) is None:
        # A worktree of hams_shared sits anywhere, so its parent says nothing about which
        # repository is being scanned: take the identity from a scanned directory instead.
        for scanned in primary_dirs:
            if repo_identity(scanned):
                enclosing_repo_dir = scanned
                break
    baseline_paths = (
        [baseline_override]
        if baseline_override
        else [
            _default_baseline_path(name)
            for name in _baseline_repo_names(primary_dirs, enclosing_repo_dir)
        ]
    )
    # --generate-baseline writes the first target's own file only, exactly as before; a run that
    # reads is checked against the union of every scanned repo's baseline.
    baseline_path = baseline_paths[0]
    if generate_baseline:
        _BASELINE = None
    else:
        loaded = [b for b in (load_baseline(path) for path in baseline_paths) if b is not None]
        _BASELINE = set().union(*loaded) if loaded else None
    _CURRENT_FINDINGS.clear()
    # This script lives in whichever repo hosts hams_shared (hams_open), which is not the repo being
    # scanned when an agent worktree of hams_com runs it: the sibling is looked up from the scanned
    # checkout itself, so a hams_com-only scan finds hams_open (a missing one used to give ~220
    # false "missing from operational source code" failures).
    sibling_base = enclosing_repo_dir
    scanning_repo_root = False
    for scanned in primary_dirs:
        if repo_identity(scanned) and os.path.exists(os.path.join(scanned, ".git")):
            sibling_base = scanned
            scanning_repo_root = True
            break
    target_dirs, sibling_warning = _add_sibling_repo_target(sibling_base, target_dirs)
    scanned_identities = {repo_identity(d) for d in target_dirs}
    if scanning_repo_root and len(scanned_identities & set(_REAL_SIBLING_REPO_NAMES)) == 1:
        missing = [n for n in _REAL_SIBLING_REPO_NAMES if n not in scanned_identities]
        print(
            f"[!] verify_anchors: scanning {sibling_base} but its sibling repo {missing[0]} was not "
            f"found (looked for ${missing[0].upper()}_TREE and ../{missing[0]}). Anchors would be "
            "reported missing falsely. Pass it explicitly: verify_anchors.py . ../" + missing[0]
        )
        sys.exit(2)
    if sibling_warning:
        print(
            "\n================================================================================"
        )
        print("🚨 CRITICAL REPOSITORY STRUCTURE WARNING 🚨")
        print(sibling_warning)
        print(
            "================================================================================\n"
        )

    scanned_realpaths = set()
    final_targets = []
    for d in target_dirs:
        rp = os.path.realpath(d)
        if rp not in scanned_realpaths:
            scanned_realpaths.add(rp)
            final_targets.append(d)

    docs_anchors, contract_anchors = {}, {}
    code_anchors, anchor_locations = {}, {}
    tests_links, tests_links_set = {}, {}
    verified_by_links, cross_references = {}, {}
    audit_ignore_links = {}
    user_manual_anchors = set()
    duplicates = []

    for target_dir in final_targets:
        da, ca, _dal = find_anchors_in_docs(target_dir, repo_root)
        for k, v in da.items():
            docs_anchors.setdefault(k, []).extend(v)
        for k, v in ca.items():
            contract_anchors.setdefault(k, []).extend(v)

        (
            c_anchors,
            a_locs,
            t_links,
            t_links_set,
            v_by_links,
            a_ignore_links,
            c_refs,
            dups,
            _cal,
        ) = find_anchors_in_code(target_dir, repo_root)

        # `find_anchors_in_code`'s own
        # duplicate-base-anchor detection (see `_process_file_for_anchors`) only ever compares
        # against the `anchor_locations` dict it builds DURING THAT SINGLE CALL -- scoped to one
        # `target_dir`. Since this tool's flagship use case is scanning hams_com and hams_open
        # TOGETHER (see `_add_sibling_repo_target` above), a base anchor declared once in each
        # repo -- a real, genuine ADR-0054 duplicate -- was never compared against the other
        # repo's own already-accumulated `anchor_locations` at all, so it silently passed the
        # "Duplicate Semantic Anchors" check entirely. Confirmed directly: two fixtures each
        # declaring the same base anchor, passed as two separate positional target directories,
        # produced zero duplicate-anchor output before this fix. Caught here, incrementally, by
        # comparing this target_dir's own newly-found base anchors against the anchor_locations
        # already accumulated from EARLIER target_dirs before merging them in -- intra-target_dir
        # duplicates stay exactly as already reported by `dups` below; this only adds the
        # cross-target_dir case that a single, per-target_dir call can never see on its own.
        for anchor, locs in a_locs.items():
            base_name = anchor.split(":")[1]
            if _clean(base_name).startswith("example_") or _clean(base_name) in (
                "unique_name",
                "name",
                "feature_name",
            ):
                continue
            if anchor in anchor_locations:
                for loc in locs:
                    duplicates.append((anchor, loc, list(anchor_locations[anchor])))

        for k, v in c_anchors.items():
            code_anchors.setdefault(k, []).extend(v)
        for k, v in a_locs.items():
            anchor_locations.setdefault(k, []).extend(v)
        for k, v in t_links.items():
            tests_links.setdefault(k, []).extend(v)
        for k, v in t_links_set.items():
            tests_links_set.setdefault(k, []).extend(v)
        for k, v in v_by_links.items():
            verified_by_links.setdefault(k, []).extend(v)
        for k, v in a_ignore_links.items():
            audit_ignore_links.setdefault(k, []).extend(v)
        for k, v in c_refs.items():
            cross_references.setdefault(k, []).extend(v)
        duplicates.extend(dups)

        for root, dirs, files in _walk_with_shared(target_dir):
            if "radae" in dirs: dirs.remove("radae")
            dirs[:] = [
                d
                for d in dirs
                if not _is_excluded_dir(d, ("tools", "scripts", "hams_community", "hams_com"))
            ]
            if "documentation.html" in files:
                full_doc_path = os.path.join(root, "documentation.html")
                try:
                    with open(full_doc_path, "r", encoding="utf-8") as f:
                        for line in f:
                            for match in ANCHOR_PATTERN.finditer(line):
                                mod = get_module(full_doc_path)
                                anchor_name = match.group(1)
                                if ":" in anchor_name:
                                    mod, anchor_name = anchor_name.split(":", 1)
                                if _clean(anchor_name).startswith("UX_"):
                                    user_manual_anchors.add(f"{mod}:{anchor_name}")
                except PermissionError as error:
                    _note_unreadable(full_doc_path, error)
                    continue
                except (OSError, UnicodeDecodeError):
                    continue

    if report_unreadable_files():
        sys.exit(UNREADABLE_EXIT_CODE)

    explicit_non_primary = [
        os.path.abspath(d) for d in final_targets if d not in primary_dirs
    ]
    errs = [
        _report_duplicates(duplicates, primary_dirs, repo_root, explicit_non_primary),
        _report_missing_cross_refs(
            cross_references,
            code_anchors,
            contract_anchors,
            primary_dirs,
            repo_root,
            explicit_non_primary,
        ),
        _report_missing_tests(
            tests_links,
            code_anchors,
            contract_anchors,
            repo_root,
            primary_dirs,
            explicit_non_primary,
        ),
        _report_missing_ux_docs(
            code_anchors,
            user_manual_anchors,
            primary_dirs,
            repo_root,
            explicit_non_primary,
        ),
        _report_dummy_test_bodies(
            tests_links,
            primary_dirs,
            repo_root,
            explicit_non_primary,
        ),
    ]

    bidi_err, source_anchors = _report_bidirectional_orphans(
        code_anchors,
        tests_links_set,
        verified_by_links,
        contract_anchors,
        primary_dirs,
        repo_root,
        explicit_non_primary,
    )
    errs.append(bidi_err)
    errs.append(
        _report_unverified_audit_ignore_claims(
            audit_ignore_links,
            tests_links_set,
            code_anchors,
            contract_anchors,
            primary_dirs,
            repo_root,
            explicit_non_primary,
        )
    )
    errs.append(
        _report_documentation_gaps(
            source_anchors,
            docs_anchors,
            code_anchors,
            contract_anchors,
            primary_dirs,
            repo_root,
            explicit_non_primary,
            anchors_defined_in_tool_dirs(final_targets),
        )
    )

    if generate_baseline:
        save_baseline(baseline_path, _CURRENT_FINDINGS)
        print(
            f"[*] Baseline written: {len(_CURRENT_FINDINGS)} pre-existing findings recorded at "
            f"{baseline_path}"
        )
        sys.exit(0)

    if any(errs):
        hint = _missing_sibling_hint(enclosing_repo_dir, final_targets)
        if hint:
            print(hint)
        sys.exit(1)
    else:
        if _BASELINE is not None:
            print(
                f"\n[*] Ratchet: {len(_CURRENT_FINDINGS & _BASELINE)} pre-existing findings "
                f"grandfathered by {', '.join(os.path.basename(path) for path in baseline_paths)}; "
                f"{len(_BASELINE - _CURRENT_FINDINGS)} baseline entries no longer occur "
                "(regenerate with --generate-baseline to shrink the floor)."
            )
        print(
            f"\n[+] SUCCESS: Verified {len(code_anchors)} Semantic Anchors and {len(contract_anchors)} API Contracts. (Module Bounds Secure & Explicit Targeting Profile Operational)"
        )
        sys.exit(0)


if __name__ == "__main__":
    main()
