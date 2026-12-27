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
