"""check_explain_freshness: stale/missing anchors, watched files, unbound citations and --for-files, on throwaway git repos."""
import os
import subprocess
import tempfile
import unittest

import check_explain_freshness as cef

A = "[@" + "ANCHOR: "  # keeps the temp files' anchors out of this file's own anchor scan
CODE = "# " + A + "mod:guard]\ndef guard(user):\n    # comment\n    return user.is_adult\n\n\n# " + A + "bare_name]\ndef bare():\n    return 1\n"


def git(root, *args):
    return subprocess.run(["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, text=True).stdout.strip()


def dated_git(root, when, *args):
    env = dict(os.environ, GIT_AUTHOR_DATE="@%d +0000" % when, GIT_COMMITTER_DATE="@%d +0000" % when)
    return subprocess.run(["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


class FoldedSharedHistoryTest(unittest.TestCase):
    """hams_shared folded into hams_open as a plain directory, its history the fold commit's second parent. A doc read while it was a
    submodule still finds hams_shared's anchors (in the pointer's commit) and hams_open's (on the first-parent line), and a watched
    hams_shared file that did not change is not listed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        saved = cef.CACHE_PATH
        self.addCleanup(setattr, cef, "CACHE_PATH", saved)
        cef.CACHE_PATH = os.path.join(self.tmp.name, "cache", "hashes.json")
        base = 1_700_000_000
        shared = os.path.join(self.tmp.name, "shared")
        self.open = os.path.join(self.tmp.name, "hams_open")
        self.com = os.path.join(self.tmp.name, "hams_com")
        for root in (shared, self.open, os.path.join(self.com, "docs", "explain")):
            os.makedirs(root)
        for root in (shared, self.open, self.com):
            git(root, "init", "-q", "-b", "main")
        self.write(shared, "tools/x.py", "# " + A + "shared:thing]\ndef thing():\n    return 1\n")
        dated_git(shared, base, "add", "-A")
        dated_git(shared, base, "commit", "-q", "-m", "s1")
        pinned = git(shared, "rev-parse", "HEAD")
        self.write(self.open, "mod_o/code.py", "# " + A + "open:thing]\ndef other():\n    return 2\n")
        git(self.open, "fetch", "-q", shared, "main")
        git(self.open, "add", "-A")
        git(self.open, "update-index", "--add", "--cacheinfo", "160000,%s,hams_shared" % pinned)
        dated_git(self.open, base + 100, "commit", "-q", "-m", "o1")
        # A hams_shared commit newer than hams_open's, older than the doc: the newest commit by date in the folded history
        self.write(shared, "tools/y.py", "y = 1\n")
        dated_git(shared, base + 200, "add", "-A")
        dated_git(shared, base + 200, "commit", "-q", "-m", "s2")
        tip = git(shared, "rev-parse", "HEAD")
        doc = (f"# Doc\nWatches: hams_open/hams_shared/tools/x.py\n\n## One\n{A}shared:thing] and {A}open:thing].\n")
        self.write(self.com, "docs/explain/doc.md", doc)
        dated_git(self.com, base + 300, "add", "-A")
        dated_git(self.com, base + 300, "commit", "-q", "-m", "c1")
        sha = git(self.com, "rev-parse", "HEAD")
        self.write(self.com, "docs/explain/doc.md", doc.replace("# Doc\n", f"# Doc\nRead against: {sha}\n"))
        dated_git(self.com, base + 300, "commit", "-q", "-am", "c2")
        # The fold: hams_shared's tree at `tip` becomes the directory, with hams_shared's history as the second parent.
        git(self.open, "fetch", "-q", shared, "main")
        git(self.open, "rm", "-q", "--cached", "hams_shared")
        git(self.open, "read-tree", "--prefix=hams_shared/", tip)
        tree = git(self.open, "write-tree")
        fold = dated_git(self.open, base + 400, "commit-tree", tree, "-p", "HEAD", "-p", tip, "-m", "fold")
        git(self.open, "reset", "-q", "--hard", fold)

    def write(self, root, rel, text):
        os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
        with open(os.path.join(root, rel), "w", encoding="utf-8") as handle:
            handle.write(text)

    # Tests [@ANCHOR: check_explain_freshness:check_docs]
    def test_a_doc_read_before_the_fold_is_still_current(self):
        self.assertEqual(git(self.open, "ls-tree", "HEAD", "hams_shared").split()[0], "040000")
        self.assertEqual(cef.check_docs(self.com)[0], [])
        self.write(self.open, "hams_shared/tools/x.py", "# " + A + "shared:thing]\ndef thing():\n    return 3\n")
        git(self.open, "commit", "-q", "-am", "change")
        problems = cef.check_docs(self.com)[0]
        self.assertTrue(any("shared:thing: stale" in p for p in problems), problems)
        self.assertTrue(any("watched file changed" in p and p.endswith("hams_open/hams_shared/tools/x.py") for p in problems), problems)
        self.assertFalse(any("open:thing" in p for p in problems), problems)


class ExplainFreshnessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        saved = cef.CACHE_PATH
        self.addCleanup(setattr, cef, "CACHE_PATH", saved)
        cef.CACHE_PATH = os.path.join(self.tmp.name, "cache", "hashes.json")
        self.root = os.path.join(self.tmp.name, "hams_com")
        os.makedirs(os.path.join(self.root, "docs", "explain"))
        os.makedirs(os.path.join(self.root, "mod", "security"))
        git(self.root, "init", "-q")
        self.write("mod/code.py", CODE)
        self.write("mod/security/rules.csv", "a,b\n")
        self.sha = self.commit("first")
        doc = f"# Doc\nRead against: {self.sha}\nWatches: mod/security/*\n\n## One\nThe guard {A}mod:guard]#age holds. See mod/code.py:4 too.\n\n## Gap table\n| G1 | {A}mod:guard] | open |\n"
        self.write("docs/explain/doc.md", doc)
        self.write("docs/explain/old.md", "# Old\nSee mod/code.py:2\n")
        self.commit("doc")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        with open(os.path.join(self.root, rel), "w", encoding="utf-8") as handle:
            handle.write(text)

    def commit(self, message):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)
        return git(self.root, "rev-parse", "HEAD")

    # Tests [@ANCHOR: check_explain_freshness:parse_doc]
    def test_sections_inherit_sha_and_watches_and_count_unbound(self):
        sections = {s["heading"]: s for s in cef.parse_doc(open(os.path.join(self.root, "docs/explain/doc.md")).read())}
        self.assertEqual(sections["One"]["sha"], self.sha)
        self.assertEqual(sections["One"]["watches"], ["mod/security/*"])
        self.assertEqual(sections["One"]["anchors"], {"mod:guard": [6]})
        self.assertEqual(sections["One"]["unbound"], [6])
        text = f"## A\nRead against: {self.sha}\n### B\nRead against: abcdef1\n## C\n"
        by = {s["heading"]: s["sha"] for s in cef.parse_doc(text)}
        self.assertEqual(by, {"(header)": None, "A": self.sha, "B": "abcdef1", "C": None})

    # Tests [@ANCHOR: check_explain_freshness:parse_doc]
    def test_heading_and_read_against_inside_a_code_fence_are_examples(self):
        fence = "`" * 3
        text = f"## A\nRead against: abcdef1\n{fence}\n## Fake\nRead against: 1234567\nWatches: x/*\n{fence}\nafter\n## C\n"
        by = {s["heading"]: s["sha"] for s in cef.parse_doc(text)}
        self.assertEqual(by, {"(header)": None, "A": "abcdef1", "C": None})

    # Tests [@ANCHOR: check_explain_freshness:check_docs]
    def test_module_prefixed_citation_of_an_anchor_written_without_the_prefix(self):
        text = open(os.path.join(self.root, "docs/explain/doc.md")).read() + f"\nBare {A}mod:bare_name].\n"
        self.write("docs/explain/doc.md", text)
        self.commit("bare")
        self.assertEqual(cef.check_docs(self.root)[0], [])
        self.write("mod/code.py", CODE.replace("return 1", "return 2"))
        self.commit("bare changed")
        self.assertTrue(any("mod:bare_name: stale" in p for p in cef.check_docs(self.root)[0]))

    # Tests [@ANCHOR: check_explain_freshness:check_docs]
    def test_clean_then_comment_only_change_is_still_clean(self):
        self.assertEqual(cef.check_docs(self.root)[0], [])
        self.write("mod/code.py", CODE.replace("# comment", "# a longer comment"))
        self.commit("comment")
        problems, skipped, unbound = cef.check_docs(self.root)
        self.assertEqual((problems, skipped, unbound), ([], ["old.md"], 1))

    # Tests [@ANCHOR: check_explain_freshness:check_docs]
    def test_code_change_is_stale_and_watched_file_is_listed(self):
        self.write("mod/code.py", CODE.replace("is_adult", "is_minor"))
        self.write("mod/security/rules.csv", "a,c\n")
        self.commit("behaviour")
        problems = cef.check_docs(self.root)[0]
        self.assertTrue(any("mod:guard: stale" in p for p in problems), problems)
        self.assertTrue(any("watched file changed" in p and "mod/security/rules.csv" in p for p in problems), problems)

    # Tests [@ANCHOR: check_explain_freshness:check_docs]
    def test_many_citations_of_one_file_hash_it_once_per_revision(self):
        doc = f"# Doc\nRead against: {self.sha}\n\n## A\n{A}mod:guard] and {A}bare_name].\n\n## B\n{A}mod:guard] again, {A}bare_name].\n"
        self.write("docs/explain/doc.md", doc)
        self.write("mod/code.py", CODE + "# a comment, so the old revision is different content\n")
        self.commit("many")
        real, parses = cef.ccf.anchor_hashes_from_text, []

        def counting(text, path, *args):
            parses.append(path)
            return real(text, path, *args)

        cef.ccf.anchor_hashes_from_text = counting
        try:
            self.assertEqual(cef.check_docs(self.root)[0], [])
        finally:
            cef.ccf.anchor_hashes_from_text = real
        self.assertEqual(parses.count("mod/code.py"), 1, parses)

    # Tests [@ANCHOR: check_explain_freshness:check_docs]
    def test_anchor_added_after_the_read_sha_and_a_vanished_anchor(self):
        self.write("mod/other.py", "# " + A + "mod:late]\ndef late():\n    return 1\n")
        self.commit("late")
        doc = os.path.join(self.root, "docs/explain/doc.md")
        text = open(doc).read() + f"\nAlso {A}mod:late] and {A}mod:vanished].\n"
        self.write("docs/explain/doc.md", text)
        self.commit("cite")
        problems = cef.check_docs(self.root)[0]
        self.assertTrue(any("mod:late: missing" in p for p in problems), problems)
        self.assertTrue(any("mod:vanished: gone" in p for p in problems), problems)

    # Tests [@ANCHOR: check_explain_freshness:for_files]
    def test_for_files_names_the_section_and_its_state(self):
        files = [os.path.join(self.root, "mod/code.py")]
        lines = cef.for_files(self.root, files)
        self.assertEqual(len(lines), 2)
        self.assertTrue(any(l.startswith("doc.md lines 5-7 One: current") for l in lines), lines)
        self.assertTrue(any("Gap table (gap table): current" in l for l in lines))
        self.write("mod/code.py", CODE.replace("is_adult", "is_minor"))
        self.assertTrue(all("STALE" in l for l in cef.for_files(self.root, files)))
        self.assertEqual(cef.for_files(self.root, [os.path.join(self.root, "mod/security/rules.csv")]), [])

    # Tests [@ANCHOR: check_explain_freshness:main]
    def test_main_exit_codes(self):
        self.assertEqual(cef.main([self.root]), 0)
        self.write("mod/code.py", CODE.replace("is_adult", "is_minor"))
        self.commit("behaviour")
        self.assertEqual(cef.main([self.root]), 1)

    # Tests [@ANCHOR: check_explain_freshness:check_docs]
    def test_the_full_name_wins_over_the_bare_name(self):
        self.assertEqual(cef._keys("mod:guard"), ("mod:guard", "guard"))
        self.assertEqual(cef._keys("bare_name"), ("bare_name",))

    # Tests [@ANCHOR: check_explain_freshness:hash_cache]
    def test_hash_cache_is_reused_between_runs_and_still_sees_changes(self):
        real, parses = cef.ccf.anchor_hashes_from_text, []

        def counting(text, path, *args):
            parses.append(path)
            return real(text, path, *args)

        cef.ccf.anchor_hashes_from_text = counting
        self.addCleanup(setattr, cef.ccf, "anchor_hashes_from_text", real)
        self.assertEqual(cef.check_docs(self.root)[0], [])
        self.assertTrue(parses)
        del parses[:]
        self.assertEqual(cef.check_docs(self.root)[0], [])
        self.assertEqual(parses, [], "unchanged content is not parsed again")
        self.write("mod/code.py", CODE.replace("is_adult", "is_minor"))
        self.commit("behaviour")
        self.assertIn("mod:guard: stale", "\n".join(cef.check_docs(self.root)[0]))

    def test_damaged_or_outdated_cache_is_ignored(self):
        os.makedirs(os.path.dirname(cef.CACHE_PATH))
        for text in ("not json", '{"stamp": "old", "entries": {}}', "[]"):
            with open(cef.CACHE_PATH, "w", encoding="utf-8") as handle:
                handle.write(text)
            self.assertEqual(cef.check_docs(self.root)[0], [])

    # Tests [@ANCHOR: check_explain_freshness:write_recheck_list]
    def test_recheck_list_names_stale_section_anchor_code_and_watched_file(self):
        out = os.path.join(self.tmp.name, "reports", "EXPLAIN_RECHECK.md")
        self.assertEqual(cef.main([self.root, "--recheck-list", out]), 0)
        self.assertIn("0 stale section(s)", open(out).read())
        self.write("mod/code.py", CODE.replace("is_adult", "is_minor"))
        self.write("mod/security/rules.csv", "a,b\nc,d\n")
        self.commit("behaviour")
        self.assertEqual(cef.main([self.root, "--recheck-list", out]), 0)
        text = open(out).read()
        self.assertIn("## doc.md", text)
        self.assertIn("### One (lines 5-7", text)
        self.assertIn("anchor mod:guard: stale; code mod/code.py", text)
        self.assertIn("watched file changed: mod/security/rules.csv", text)
        self.assertNotIn("SAFETY-CRITICAL", text)


if __name__ == "__main__":
    unittest.main()
