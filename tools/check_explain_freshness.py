# SPDX-License-Identifier: AGPL-3.0-or-later

"""Advisory: which paragraphs of `docs/explain/*.md` may have gone false because the code they cite changed.

An explain doc (or one heading of it) carries two lines:

    Read against: <hams_com commit sha>     the commit at which a person last re-read it
    Watches: <glob>, <glob>                  repo-relative paths an anchor cannot bind (models/, security/, nginx/, *.service, ...)

and cites code as `[@ANCHOR: module:name]` (the module prefix is required; `#field` may follow). Per cited anchor the tool hashes the
anchored item at the read sha and at HEAD with check_claims_freshness' own hashing (comments and formatting do not count) and reports
a differing hash, an anchor that does not exist at the read sha, files matching `Watches:` changed since the read sha (path level, no
hashing) and `file:line` citations (unbound: nothing can notice they moved). A doc with no `Read against:` anywhere is not converted
yet and is skipped. The sha is a hams_com commit; in hams_open and hams_shared the commit current at that commit's time is used.

`--for-files FILE...` prints, for each explain section citing an anchor defined in those files, its doc, heading, line range and
whether it is current or stale (agents read these sections before changing the code).

`--recheck-list [PATH]` writes the stale sections of all docs (anchors, code files, watched files, safety-critical docs marked) to
PATH (default ~/workspace/tmp/reports/EXPLAIN_RECHECK.md) for the post-merge bug hunt, and exits 0.

Advisory (lint_advisory.ADVISORY_STEPS): exit 1 lists problems, never blocks a merge.
"""

import argparse
import contextlib
import fnmatch
import glob
import hashlib
import json
import os
import re
import sys
import tempfile

import check_claims_freshness as ccf
import check_function_test_anchors as cfta
import claim_normalizers as cn
import verify_anchors as va

READ_RE = re.compile(r"^\s*Read against:\s*`?([0-9a-fA-F]{7,40})`?")
WATCH_RE = re.compile(r"^\s*Watches:\s*(.+)$")
HEADING_RE = re.compile(r"^(#{2,6})\s+(.*)$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
FILE_LINE_RE = re.compile(r"(?<![\w/.-])[\w./-]*[\w-]\.(?:py|rs|js|xml|csv|conf|toml|service|sh|json|html|yml|yaml|sql|md):\d+")


# [@ANCHOR: check_explain_freshness:parse_doc]
def parse_doc(text):
    """Sections of one explain doc: [{heading, start, end, sha, watches, anchors: {name: [line]}, unbound: [line]}]. Line numbers
    are 1-based. The first section is the doc header (before any heading). `sha` and `watches` come from the deepest enclosing
    heading (the section itself, its parents, then the header) that carries a `Read against:` / `Watches:` line; None / [] if none."""
    lines = text.splitlines()
    sections = []
    chain = []  # [(level, own-dict)] of the headings enclosing the current line

    def open_section(level, heading, line_no):
        if sections:
            sections[-1]["end"] = line_no - 1
        while chain and chain[-1][0] >= level:
            chain.pop()
        chain.append((level, {}))
        sections.append({"heading": heading, "start": line_no, "end": len(lines), "anchors": {}, "unbound": [],
                         "_chain": [own for _level, own in chain]})

    open_section(1, "(header)", 1)
    in_fence = False
    for number, line in enumerate(lines, 1):
        if FENCE_RE.match(line):
            in_fence = not in_fence
        # A heading, `Read against:` or `Watches:` line inside a fenced code block is an example, not the doc's own.
        heading = None if in_fence else HEADING_RE.match(line)
        if heading:
            open_section(len(heading.group(1)), heading.group(2).strip(), number)
        section, own = sections[-1], chain[-1][1]
        found = None if in_fence else READ_RE.match(line)
        if found:
            own["sha"] = found.group(1)
        found = None if in_fence else WATCH_RE.match(line)
        if found:
            own["watches"] = [g for g in re.split(r"[\s,]+", found.group(1).replace("`", "")) if g]
        for m in va.ANCHOR_PATTERN.finditer(line):
            section["anchors"].setdefault(va._clean(m.group(1)), []).append(number)
        section["unbound"] += [number] * len(FILE_LINE_RE.findall(va.ANCHOR_PATTERN.sub("", line)))
    for section in sections:
        owns = section.pop("_chain")[::-1]
        section["sha"] = next((o["sha"] for o in owns if "sha" in o), None)
        section["watches"] = next((o["watches"] for o in owns if "watches" in o), [])
    return sections


_REV_MEMO = {}
_TIME_MEMO = {}
_DIFF_MEMO = {}

CACHE_PATH = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "hams", "explain_hashes.json")


def _hasher_stamp():
    """Changes whenever the code that computes the hashes (or the Python it runs on) does."""
    digest = hashlib.sha256(sys.version.encode("utf-8"))
    for module in (ccf, cn, cfta, va):
        with open(module.__file__, "rb") as handle:
            digest.update(handle.read())
    return digest.hexdigest()


# [@ANCHOR: check_explain_freshness:hash_cache]
@contextlib.contextmanager
def _hash_cache():
    """While active, ccf.anchor_hashes_from_text keeps its results on disk, keyed by language and file content, so an
    unchanged file or old revision is parsed once per machine, not once per run. The file holds only what the last run used."""
    parse = ccf.anchor_hashes_from_text
    stamp = _hasher_stamp()
    try:
        with open(CACHE_PATH, encoding="utf-8") as handle:
            stored = json.load(handle)
        old = stored["entries"] if stored["stamp"] == stamp else {}
    except (OSError, ValueError, KeyError, TypeError):
        old = {}
    used = {}

    def cached(content, path, wanted=None):  # every anchor is kept: the next run may want others
        key = hashlib.sha256(f"{cn.language_for_path(path)}\0{content}".encode("utf-8", "replace")).hexdigest()
        if key not in used:
            used[key] = old[key] if key in old else {name: list(h) for name, h in parse(content, path).items()}
        return {name: ccf.Hashes(*h) for name, h in used[key].items()}

    ccf.anchor_hashes_from_text = cached
    try:
        yield
    finally:
        ccf.anchor_hashes_from_text = parse
    if used != old:
        try:
            os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=os.path.dirname(CACHE_PATH), delete=False) as handle:
                json.dump({"stamp": stamp, "entries": used}, handle)
            os.replace(handle.name, CACHE_PATH)
        except OSError as error:
            print(f"[*] explain hash cache not saved: {error}", file=sys.stderr)


def _rev_in(root, sha, when):
    """`sha` itself if `root` has that commit, else the newest commit of `root`'s first-parent line not after unix time `when` (None
    if none). First parent: since hams_shared's history was merged into hams_open, a hams_shared commit can be the newest one by date."""
    key = (root, sha, when)
    if key not in _REV_MEMO:
        if ccf._git_out(root, "cat-file", "-e", sha + "^{commit}") is not None:
            _REV_MEMO[key] = sha
        else:
            out = ccf._git_out(root, "rev-list", "-1", "--first-parent", f"--before={when + 1}", "HEAD")
            _REV_MEMO[key] = out.strip() or None if out is not None else None
    return _REV_MEMO[key]


def _commit_time(roots, sha):
    key = (tuple(roots), sha)
    if key not in _TIME_MEMO:
        _TIME_MEMO[key] = None
        for root in roots:
            out = ccf._git_out(root, "log", "-1", "--format=%ct", sha)
            if out and out.strip().isdigit():
                _TIME_MEMO[key] = int(out)
                break
    return _TIME_MEMO[key]


def _gitlink_commit(root, rev, path):
    """The commit a submodule pointer `path` (a top-level entry) records at `rev`, else None. hams_shared before it became a plain
    directory of hams_open: its files at that time are in that commit (its history is part of hams_open's)."""
    found = re.match(r"^160000 commit ([0-9a-f]{40})\t", ccf._git_out(root, "ls-tree", rev, "--", path) or "")
    return found.group(1) if found else None


def _hash_at(root, rev, rel, name, memo):
    """v2 hash of anchor `name` in `rel` at `rev`; None when the file or the anchor is not there. A file below a submodule pointer at
    `rev` is read from the pointer's commit."""
    key = (root, rev, rel)
    if key not in memo:
        # One git read and one parse per file and revision, hashing every anchor in it (not once per cited anchor).
        text = ccf._git_out(root, "show", f"{rev}:{rel}")
        top, _, inner = rel.partition("/")
        commit = _gitlink_commit(root, rev, top) if text is None and inner else None
        if commit:
            text = ccf._git_out(root, "show", f"{commit}:{inner}")
        memo[key] = ccf.anchor_hashes_from_text(text, rel) if text is not None else None
    found = memo[key].get(name) if memo[key] is not None else None
    return found.v2 if found else None


def _roots(com_root):
    """The checkouts anchors may live in: this one, the sibling hams_open and its hams_shared submodule."""
    sibling = os.path.join(os.path.dirname(os.path.abspath(com_root)), "hams_open")
    candidates = [os.path.abspath(com_root), sibling, os.path.join(sibling, "hams_shared")]
    return [r for r in candidates if os.path.exists(os.path.join(r, ".git")) or os.path.isdir(os.path.join(r, ".git"))]


def _keys(name):
    """A doc citation `module:name` matches a code anchor written `module:name` or just `name` (the module is then the file's).
    The full name comes first: a set here made the findings vary from run to run when both forms are defined."""
    return tuple(dict.fromkeys((name, name.split(":", 1)[-1])))


def _anchor_state(name, sha, when, index, memo):
    """"current" | "stale" | "missing" for one anchor: its hash at the read sha against the hash now. `missing` = not defined at the
    read sha (new, renamed or moved since) or not defined now; unknown to `index` is "gone"."""
    key = next((k for k in _keys(name) if k in index), None)
    if key is None:
        return "gone"
    info, name = index[key], key
    rev = _rev_in(info.root, sha, when)
    rel = os.path.relpath(info.path, info.root)
    old = _hash_at(info.root, rev, rel, name, memo) if rev else None
    if old is None:
        return "missing"
    return "current" if old == info.hashes.v2 else "stale"


def _watched_changes(roots, sha, when, globs):
    """Paths changed since the read sha that match a glob. One `git diff` per checkout and revision, one regex per glob list:
    sixty lists against thousands of changed paths was millions of fnmatch calls."""
    match = re.compile("|".join(fnmatch.translate(g) for g in globs) or r"(?!)").match
    changed = []
    for root in roots:
        rev = _rev_in(root, sha, when)
        key = (root, rev)
        if key not in _DIFF_MEMO:
            out = ccf._git_out(root, "diff", "--name-only", rev, "HEAD") if rev else None
            names = (out or "").splitlines()
            # A submodule pointer at `rev` that is a directory now lists every file below it: compare with the pointer's commit instead.
            for top in [n for n in names if "/" not in n]:
                commit = _gitlink_commit(root, rev, top) if any(n.startswith(top + "/") for n in names) else None
                inner = ccf._git_out(root, "diff", "--name-only", commit, "HEAD:" + top) if commit else None
                if inner is not None:
                    names = [n for n in names if n != top and not n.startswith(top + "/")] + [top + "/" + n for n in inner.splitlines()]
            _DIFF_MEMO[key] = names
        prefix = "hams_open/hams_shared/" if root.endswith("hams_shared") else "hams_open/" if root.endswith("hams_open") else ""
        changed += [prefix + rel for rel in _DIFF_MEMO[key] if match(rel) or (prefix and match(prefix + rel))]
    return changed


def _scan_uncached(com_root):
    """(records, skipped doc names, unbound count). A record is one explain section with findings: {doc, heading, start, end, sha,
    lines (problem text), anchors [(name, state, code path or "")], watched [rel path]}. A finding is a stale or missing anchor, a changed
    watched file, or a section citing anchors with no `Read against:`."""
    _REV_MEMO.clear()
    _TIME_MEMO.clear()
    _DIFF_MEMO.clear()
    roots = _roots(com_root)
    docs = sorted(glob.glob(os.path.join(com_root, "docs", "explain", "*.md")))
    parsed = {}
    for path in docs:
        with open(path, encoding="utf-8") as handle:
            sections = parse_doc(handle.read())
        if any(s["sha"] for s in sections):
            parsed[path] = sections
    wanted = {k for sections in parsed.values() for s in sections for name in s["anchors"] for k in _keys(name)}
    index = {}
    if wanted:
        for root in roots:
            index.update(ccf.build_anchor_index(root, wanted))
    memo, records, unbound = {}, [], 0
    for path, sections in parsed.items():
        doc = os.path.basename(path)
        reported = set()
        for s in sections:
            unbound += len(s["unbound"])
            where = f"{doc}:{s['start']} {s['heading']}"
            record = {"doc": doc, "heading": s["heading"], "start": s["start"], "end": s["end"], "sha": s["sha"], "lines": [], "anchors": [], "watched": []}
            if s["anchors"] and not s["sha"]:
                record["lines"].append(f"{where}: cites anchors but has no Read against")
            elif s["sha"]:
                when = _commit_time(roots, s["sha"])
                if when is None:
                    record["lines"].append(f"{where}: Read against {s['sha']} is not a commit of any checkout")
                    when = False
                for name, cite_lines in s["anchors"].items() if when else ():
                    state = _anchor_state(name, s["sha"], when, index, memo)
                    if state != "current":
                        record["lines"].append(f"{doc}:{cite_lines[0]} {name}: {state} against {s['sha'][:10]} ({s['heading']})")
                        key = next((k for k in _keys(name) if k in index), None)
                        record["anchors"].append((name, state, os.path.relpath(index[key].path, com_root) if key else ""))
                key = (s["sha"], tuple(s["watches"]))
                if when and s["watches"] and key not in reported:
                    reported.add(key)
                    for rel in _watched_changes(roots, s["sha"], when, s["watches"]):
                        record["lines"].append(f"{doc}:{s['start']} watched file changed since {s['sha'][:10]}: {rel}")
                        record["watched"].append(rel)
            if record["lines"]:
                records.append(record)
    skipped = [os.path.basename(p) for p in docs if p not in parsed]
    return records, skipped, unbound


def _scan(com_root):
    with _hash_cache():
        return _scan_uncached(com_root)


# [@ANCHOR: check_explain_freshness:check_docs]
def check_docs(com_root):
    """(problem lines, skipped doc names, unbound count) for every `docs/explain/*.md` of `com_root`. A problem is a stale or
    missing anchor, a changed watched file, or a section citing anchors with no `Read against:`."""
    records, skipped, unbound = _scan(com_root)
    return [line for r in records for line in r["lines"]], skipped, unbound


# Docs on keying, RF boundary, access, money, privacy and retention: a stale section there is also listed in deploy-readiness PENDING.
SAFETY_DOCS = frozenset({"privacy-and-minors.md", "security.md", "transmit-safety.md", "part97-compliance.md"})
RECHECK_DEFAULT = os.path.expanduser("~/workspace/tmp/reports/EXPLAIN_RECHECK.md")


# [@ANCHOR: check_explain_freshness:write_recheck_list]
def write_recheck_list(com_root, path):
    """Write the post-merge re-check list (markdown) to `path`: per stale section its doc, heading, lines, `Read against:` sha, the
    stale or missing anchors with the code file behind each and the watched files that changed. Safety-critical docs are marked.
    Returns the number of stale sections. The bug hunt reads this file (agents/skills/bug-hunt/SKILL.md)."""
    records, skipped, _unbound = _scan(com_root)
    head = (ccf._git_out(com_root, "rev-parse", "--short", "HEAD") or "?").strip()
    out = ["# Explain re-check list", "", f"Generated by check_explain_freshness.py --recheck-list against hams_com {head}. Advisory; never blocks a merge.",
           f"{len(records)} stale section(s) in {len({r['doc'] for r in records})} doc(s)."]
    if skipped:
        out.append(f"Not converted yet (no Read against): {', '.join(skipped)}.")
    for doc in sorted({r["doc"] for r in records}):
        out += ["", f"## {doc}" + ("  [SAFETY-CRITICAL: add one line to deploy-readiness PENDING]" if doc in SAFETY_DOCS else "")]
        for r in (r for r in records if r["doc"] == doc):
            out.append(f"### {r['heading']} (lines {r['start']}-{r['end']}, Read against {(r['sha'] or 'none')[:10]})")
            out += [f"- anchor {name}: {state}" + (f"; code {code}" if code else "") for name, state, code in r["anchors"]]
            out += [f"- watched file changed: {rel}" for rel in r["watched"]]
            out += [f"- {line}" for line in r["lines"] if not r["anchors"] and not r["watched"]]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(out) + "\n")
    return len(records)


# [@ANCHOR: check_explain_freshness:for_files]
def for_files(com_root, files):
    """Lines naming each explain section that cites an anchor defined in `files`: doc, heading, line range, state, citing lines
    (a citing line inside a heading that mentions "gap" is marked as a gap-table row). Hashes only those anchors."""
    roots = _roots(com_root)
    defined = {}  # anchor name -> (root, path)
    for file in files:
        path = os.path.abspath(file)
        root = ccf._git_out(os.path.dirname(path), "rev-parse", "--show-toplevel")
        text = ccf._read_text(path)
        if not root or text is None:
            continue
        for m in va.ANCHOR_PATTERN.finditer(text):
            defined[va._clean(m.group(1))] = (root.strip(), path)
    out, memo = [], {}
    for doc_path in sorted(glob.glob(os.path.join(com_root, "docs", "explain", "*.md"))):
        with open(doc_path, encoding="utf-8") as handle:
            sections = parse_doc(handle.read())
        for s in sections:
            hits = sorted(n for n in s["anchors"] if any(k in defined for k in _keys(n)))
            if not hits:
                continue
            when = _commit_time(roots, s["sha"]) if s["sha"] else None
            states = set()
            for name in hits:
                if when is None:
                    states.add("no Read against")
                    continue
                code_name = next(k for k in _keys(name) if k in defined)
                root, path = defined[code_name]
                found = ccf.anchor_hashes_from_text(ccf._read_text(path), path, {code_name}).get(code_name)
                states.add(_anchor_state(code_name, s["sha"], when, {code_name: ccf.AnchorInfo(root, path, found)} if found else {}, memo))
            state = "current" if states == {"current"} else "STALE or unverified (" + ", ".join(sorted(states - {"current"})) + ")"
            gap = " (gap table)" if "gap" in s["heading"].lower() else ""
            cites = ", ".join(f"{n}@{s['anchors'][n][0]}" for n in hits)
            out.append(f"{os.path.basename(doc_path)} lines {s['start']}-{s['end']} {s['heading']}{gap}: {state}; cites {cites}")
    return out


# [@ANCHOR: check_explain_freshness:main]
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", nargs="?", default=None, help="hams_com checkout (default: the current repo if it has docs/explain, else $HAMS_COM_TREE)")
    parser.add_argument("--for-files", nargs="+", metavar="FILE", help="list the explain sections citing anchors defined in these files")
    parser.add_argument("--recheck-list", nargs="?", const=RECHECK_DEFAULT, metavar="PATH", help=f"write the stale sections as a markdown re-check list (default {RECHECK_DEFAULT}) and exit 0")
    args = parser.parse_args(argv)
    root = args.root
    if root is None:
        top = (ccf._git_out(".", "rev-parse", "--show-toplevel") or "").strip()
        root = next((r for r in (top, os.environ.get("HAMS_COM_TREE", "")) if r and os.path.isdir(os.path.join(r, "docs", "explain"))), top or ".")
    if args.recheck_list:
        if not os.path.isdir(os.path.join(root, "docs", "explain")):
            print("[+] no docs/explain in this checkout, nothing to write")
            return 0
        print(f"[*] {write_recheck_list(root, args.recheck_list)} stale section(s) written to {args.recheck_list}")
        return 0
    if args.for_files:
        lines = for_files(root, args.for_files)
        print("\n".join(lines) if lines else "no explain section cites an anchor defined in these files")
        return 0
    if not os.path.isdir(os.path.join(root, "docs", "explain")):
        print("[+] no docs/explain in this checkout, nothing to check")
        return 0
    problems, skipped, unbound = check_docs(root)
    if problems:
        print(f"[!] {len(problems)} explain-doc finding(s): sections that may be out of date (advisory)")
        for line in problems:
            print("    - " + line)
    else:
        print("[+] explain docs: every converted section is current against its Read against sha")
    if skipped:
        print(f"[*] not converted yet (no Read against): {', '.join(skipped)}")
    if unbound:
        print(f"[*] {unbound} file:line citation(s) are unbound (nothing notices when they move)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
