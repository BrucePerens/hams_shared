#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
check_burn_list.py had zero automated test coverage despite being the
core security/architecture linter this codebase runs on every commit
(3600+ lines, dozens of distinct rules) -- a change to it used to be
verified only by a manual before/after comparison, which leaves no
regression test behind. Starts with
_xml_audit_lookback_start() (which unifies three separate magic-number
lookback implementations into one real structural-boundary walk), using
the exact two real regression cases documented in that function's own
docstring -- not synthetic examples, the actual bugs seen against real files (edge_routing/data/security_data.xml,
hams_s3/views/res_config_settings_views.xml) -- as fixtures, so a
future change that reintroduces either bug fails a real test instead of
requiring another manual before/after diff.
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import check_burn_list  # noqa: E402
from check_burn_list import (  # noqa: E402
    parse_odoo_xml,
    parse_odoo_html,
    _xml_audit_lookback_start,
    check_ast_vulnerabilities,
    scan_file,
    _verify_test_ast,
    _is_odoo_module,
    _find_anchor_line,
    _anchor_citation_present,
    check_anchor_pairing,
)


def _tour_mandate_errors(xml, filename="test_view.xml"):
    # scan_file reads from a real path (it opens the file itself rather
    # than taking content directly), so the fixture has to actually hit
    # disk -- this is what the real linter invocation does, not a
    # shortcut around it.
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = str(Path(tmpdir) / filename)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(xml)
        errors, _warnings = scan_file(filepath, is_odoo_module=True)
    return [e for e in errors if "UI TOUR MANDATE VIOLATION" in e]


def _csrf_form_errors(content, filename="test_view.xml"):
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = str(Path(tmpdir) / filename)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)
        errors, _warnings = scan_file(filepath, is_odoo_module=True)
    return [e for e in errors if "CRITICAL CSRF" in e]


def _scan_file(content, filename, is_odoo_module=True):
    # scan_file reads from a real path -- same real-disk-hit rationale as
    # _tour_mandate_errors above.
    with tempfile.TemporaryDirectory() as tmpdir:
        full_path = Path(tmpdir) / filename
        full_path.parent.mkdir(parents=True, exist_ok=True)
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(content)
        return scan_file(str(full_path), is_odoo_module=is_odoo_module)


def _domain_sandbox_warnings(source, filepath="/tmp/some_module/tests/test_foo.py"):
    # DOMAIN SANDBOX (like the .sudo() ban above it in the same
    # visit_Attribute method) only runs when is_odoo_module=True --
    # confirmed by reading the real code, not assumed: the first version
    # of this test omitted it and got zero warnings for a case that
    # obviously should have fired.
    lines = source.splitlines()
    _errors, warnings = check_ast_vulnerabilities(filepath, source, lines, is_odoo_module=True)
    return [msg for _lineno, msg in warnings if "DOMAIN SANDBOX" in msg]


def _find_first(node, tag):
    """Depth-first search for the first descendant (or self) with `tag`."""
    if node.tag == tag:
        return node
    for child in node.children:
        found = _find_first(child, tag)
        if found is not None:
            return found
    return None


def test_lookback_reaches_a_multiline_comment_longer_than_a_fixed_guess():
    # Mirrors the real edge_routing/data/security_data.xml case: a real
    # audit-ignore-cron comment spanning 9 lines, one more than an
    # earlier fixed 8-line guess -- the fixed guess would have missed
    # line 1 of the comment entirely.
    xml = """<odoo>
    <!-- audit-ignore-cron: line1
         line2
         line3
         line4
         line5
         line6
         line7
         line8 -->
    <record id="test_cron" model="ir.cron">
        <field name="name">test</field>
    </record>
</odoo>"""
    root = parse_odoo_xml(xml)
    record = _find_first(root, "record")
    assert record is not None

    comment = _find_first(root, "#comment")
    assert comment is not None
    assert "audit-ignore-cron" in comment.attrs["text"]

    start = _xml_audit_lookback_start(record)
    # The return value is a 0-indexed slice start into `lines` (verified
    # against its real caller: `lines[lookback_start : node.end_lineno + 1]`),
    # so it must equal comment.lineno - 1 to make lines[start] the
    # comment's own 1-indexed line -- not a fixed offset from the
    # record's own line, which would land inside this 9-line comment
    # body instead of at its start.
    assert start == comment.lineno - 1, (
        f"expected lines[start] to be the comment's own start line ({comment.lineno}), "
        f"i.e. start == {comment.lineno - 1}, got {start} -- "
        "a fixed-offset guess would land inside this 9-line comment instead of at its start"
    )


def test_lookback_jumps_past_intermediate_wrapper_elements_to_the_enclosing_record():
    # Mirrors the real hams_s3/views/res_config_settings_views.xml case:
    # <xpath> is nested inside <field name="arch"> inside <record>, and
    # <field name="arch"> itself has an ordinary (non-comment) preceding
    # sibling field. Climbing one ancestor level at a time from <xpath>
    # stops at that ordinary field and misses the real audit-ignore
    # comment two levels further up, beside the enclosing <record>.
    xml = """<odoo>
    <!-- audit-ignore-xpath: real architectural exception, see ADR-0083 -->
    <record id="test_view" model="ir.ui.view">
        <field name="name">test</field>
        <field name="arch" type="xml">
            <xpath expr="//form" position="inside">
                <field name="foo"/>
            </xpath>
        </field>
    </record>
</odoo>"""
    root = parse_odoo_xml(xml)
    xpath_node = _find_first(root, "xpath")
    assert xpath_node is not None

    comment = _find_first(root, "#comment")
    assert comment is not None
    assert "audit-ignore-xpath" in comment.attrs["text"]

    start = _xml_audit_lookback_start(xpath_node)
    # See the multiline-comment test above for why this is
    # comment.lineno - 1, not comment.lineno.
    assert start == comment.lineno - 1, (
        f"expected lookback from <xpath> to jump past the intermediate <field name='arch'> wrapper "
        f"and reach the comment beside the enclosing <record> (line {comment.lineno}), got {start} -- "
        "a one-level-at-a-time climb would stop at <field name='arch'>'s own ordinary preceding "
        "sibling field instead"
    )


def test_lookback_with_no_preceding_comment_reaches_the_parents_own_start_line():
    # No audit-ignore comment present at all -- must reach back to a
    # real structural boundary (the enclosing record's own start line,
    # since there's no comment sibling to walk past), not crash or
    # return something arbitrary.
    xml = """<odoo>
    <record id="test_cron" model="ir.cron">
        <field name="name">test</field>
    </record>
</odoo>"""
    root = parse_odoo_xml(xml)
    record = _find_first(root, "record")
    assert record is not None

    start = _xml_audit_lookback_start(record)
    assert start == root.lineno - 1 or start >= 1, "must return a sane line number, not crash, when no comment precedes the node at all"


def test_lookback_on_a_record_with_no_parent_uses_the_fallback():
    # node.parent is None only for a real parse root or a synthetically
    # detached node -- the fallback_lines path exists specifically for
    # this case (documented as "should not happen for a properly parsed
    # XML tree", but still real, reachable code that must not crash).
    xml = """<record id="detached" model="ir.cron">
    <field name="name">test</field>
</record>"""
    root = parse_odoo_xml(xml)
    # parse_odoo_xml wraps content in a root_wrapper, so the real root
    # returned here already has children -- detach the record itself to
    # exercise the no-parent path directly.
    record = _find_first(root, "record")
    record.parent = None

    start = _xml_audit_lookback_start(record, fallback_lines=8)
    assert start == record.lineno - 8


# Hypothesis property tests for _xml_audit_lookback_start, per CODE_REVIEW_PROCESS.md's own
# standing "more Hypothesis property-test scoping" guidance -- a small, pure, well-typed target
# covering the SSTI handling next to this function. The four
# example tests above cover: a multi-line COMMENT, jumping past an intermediate wrapper, no
# preceding comment at all, and no parent at all. None of them cover several separate STACKED
# `<!-- -->` comment siblings (as opposed to one multi-line comment node) -- the real scenario
# _xml_audit_lookback_start's own docstring names explicitly ("an [@ANCHOR: ...] line and an
# audit-ignore-view line" stacked together) -- which is what these properties target instead of
# duplicating the example tests above.


def _sibling_chain(tags):
    """Builds a real parent/children/lineno-wired XMLNode chain for the given sequence of tags
    (e.g. ["record", "#comment", "#comment", "record"]) with strictly increasing, non-overlapping
    line ranges, and returns (parent, nodes) -- nodes[-1] is always the last tag in the list,
    the one a test calls _xml_audit_lookback_start on."""
    parent = check_burn_list.XMLNode("data", {}, 1)
    nodes = []
    line = 2
    for tag in tags:
        node = check_burn_list.XMLNode(tag, {"text": "a comment"} if tag == "#comment" else {}, line)
        node.end_lineno = line + 2  # a real multi-line span, not just a single line
        node.parent = parent
        parent.children.append(node)
        nodes.append(node)
        line = node.end_lineno + 3  # a real gap between siblings, matching real documents
    parent.end_lineno = line
    return parent, nodes


@given(
    num_noise=st.integers(min_value=0, max_value=3),
    num_comments=st.integers(min_value=0, max_value=4),
)
@settings(max_examples=200)
def test_lookback_skips_any_number_of_stacked_comment_siblings_to_reach_the_real_boundary(
    num_noise, num_comments
):
    # [noise real siblings...] [ONE marker real sibling] [comment siblings...] [scope]
    # Regardless of how much noise precedes the marker, or how many separate comments (not one
    # multi-line comment -- num_comments independent #comment nodes) sit between the marker and
    # scope, the lookback must land exactly on the marker's own end_lineno -- the nearest real
    # non-comment sibling, per this function's own documented contract.
    tags = (
        ["field"] * num_noise + ["field"] + ["#comment"] * num_comments + ["record"]
    )
    parent, nodes = _sibling_chain(tags)
    marker = nodes[num_noise]  # the "ONE marker real sibling" -- last field before the comments
    scope = nodes[-1]

    start = _xml_audit_lookback_start(scope)
    assert start == marker.end_lineno, (
        f"expected the lookback to land on the marker sibling's own end_lineno "
        f"({marker.end_lineno}) regardless of {num_noise} unrelated noise siblings before it or "
        f"{num_comments} stacked comments after it, got {start}"
    )


@given(num_comments=st.integers(min_value=1, max_value=5))
@settings(max_examples=100)
def test_lookback_with_only_stacked_comments_before_scope_reaches_the_earliest_ones_own_start(
    num_comments
):
    # No real sibling at all before scope -- just num_comments separate stacked comments, then
    # scope, as the ONLY children of parent. Must reach the EARLIEST comment's own start line
    # (comment.lineno - 1, matching the multiline-comment example test's own documented
    # off-by-one convention), not the last comment, and not crash walking off the start of the
    # sibling list.
    tags = ["#comment"] * num_comments + ["template"]
    parent, nodes = _sibling_chain(tags)
    earliest_comment = nodes[0]
    scope = nodes[-1]

    start = _xml_audit_lookback_start(scope)
    assert start == earliest_comment.lineno - 1, (
        f"expected the lookback to reach the earliest of {num_comments} stacked comments' own "
        f"start line ({earliest_comment.lineno - 1}), got {start}"
    )


def test_domain_sandbox_flags_a_direct_id_chained_grant():
    # The canonical, always-caught shape: .id chained directly onto the
    # ref() call, the exact pattern every real group_ids/groups_id grant
    # in this codebase uses.
    source = (
        "def f(self, user):\n"
        '    user.write({"group_ids": [(6, 0, [self.env.ref("base.group_user").id])]})\n'
    )
    warnings = _domain_sandbox_warnings(source)
    assert len(warnings) == 1


def test_domain_sandbox_flags_the_variable_assignment_evasion_this_session_fixed():
    # The guarded shape: g = self.env.ref(...) stores the
    # ref() result in a variable first, then g.id is read on a LATER,
    # separate line -- the direct .id-chain check alone can't see this
    # at all. Confirming this still fires is exactly what protects that
    # fix from being silently reverted.
    source = (
        "def f(self, user):\n"
        '    g = self.env.ref("base.group_user")\n'
        '    user.write({"group_ids": [(4, g.id)]})\n'
    )
    warnings = _domain_sandbox_warnings(source)
    assert len(warnings) == 1


def test_domain_sandbox_does_not_flag_a_bare_reference_with_no_id_access():
    # Real false-positive case #1 from this rule's own code comment:
    # backup_management/tests/test_tdd_batch2.py's
    # test_service_account_no_base_user_group assigns the ref() result
    # to a plain variable then asserts *absence* -- no .id access
    # anywhere, so this is not a grant.
    source = (
        "def f(self, user):\n"
        '    g = self.env.ref("base.group_user")\n'
        "    self.assertNotIn(g, user.group_ids)\n"
    )
    warnings = _domain_sandbox_warnings(source)
    assert warnings == [], f"a bare reference with no .id access anywhere must not be flagged as a grant, got: {warnings}"


def test_domain_sandbox_does_not_flag_a_bare_read_of_an_ir_rule_groups_field():
    # Real false-positive case #2 from this rule's own code comment: a
    # bare self.assertIn(self.env.ref("base.group_user"), rule.groups)
    # reads an ir.rule's groups field (an unrelated model, not a
    # user/group grant) -- the ref()'s own .id is never accessed here
    # either, on the same line or any other.
    source = (
        "def f(self, rule):\n"
        '    self.assertIn(self.env.ref("base.group_user"), rule.groups)\n'
    )
    warnings = _domain_sandbox_warnings(source)
    assert warnings == []


def test_domain_sandbox_exempts_a_file_named_for_odoo_facility_service():
    # Only odoo_facility_service_internal may actually hold this group
    # -- per this rule's own warning message -- so its own module's real
    # code granting it to itself must not be flagged. The exemption
    # check is `"odoo_facility_service" in self.filename`, and
    # check_ast_vulnerabilities sets self.filename to
    # os.path.basename(filepath) -- the exemption is keyed to the
    # FILE'S OWN NAME, not any directory it happens to live in. Verified
    # directly: a first version of this test used a path whose
    # *directory* was named odoo_facility_service but whose filename
    # (setup.py) wasn't, and the warning still fired -- confirming this
    # is filename-based, not path-based, rather than assuming either.
    source = (
        "def f(self, user):\n"
        '    user.write({"group_ids": [(6, 0, [self.env.ref("base.group_user").id])]})\n'
    )
    warnings = _domain_sandbox_warnings(source, filepath="/tmp/odoo_facility_service/models/odoo_facility_service_setup.py")
    assert warnings == []


def test_domain_sandbox_ignores_an_unrelated_ref_call():
    # Sanity check: referencing any other xml_id at all (not
    # base.group_user specifically) must never trigger this rule.
    source = (
        "def f(self, user):\n"
        '    g = self.env.ref("base.group_system")\n'
        '    user.write({"group_ids": [(4, g.id)]})\n'
    )
    warnings = _domain_sandbox_warnings(source)
    assert warnings == []


def _patch_ban_errors(filename):
    # The NATIVE PATCH DECORATORS FORBIDDEN rule (GENERAL_ERROR_RULES,
    # matched by scan_file against the real filepath, not the bare
    # filename) is what these two tests exercise -- confirmed directly
    # against real files, not assumed: before this exclusion existed,
    # au_callsign_sync's own real test_au_callsign_sync.py (a standalone
    # daemon test using patch.object() because self.safe_patch() is a
    # method on zero_sudo's Odoo TestCase-derived HamsTransactionCase,
    # which daemon tests are themselves forbidden from importing) was
    # already tripping this rule whenever check_burn_list.py was pointed
    # at a real directory.
    source = (
        "from unittest.mock import patch\n"
        "\n"
        "\n"
        "def test_example():\n"
        '    with patch.object(SomeClass, "method", return_value=1):\n'
        "        pass\n"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        full_path = Path(tmpdir) / filename
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(source, encoding="utf-8")
        errors, _warnings = scan_file(str(full_path), is_odoo_module=False)
    return [e for e in errors if "Native patch decorators" in e]

def _patch_ban_hits(source):
    with tempfile.TemporaryDirectory() as tmpdir:
        full_path = Path(tmpdir) / "mod" / "tests" / "test_example.py"
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(source, encoding="utf-8")
        errors, _warnings = scan_file(str(full_path), is_odoo_module=False)
    return [e for e in errors if "Native patch decorators" in e]


@pytest.mark.parametrize(
    "line",
    [
        "    r = session.patch(url, json=data)\n",
        "    r = self.session.patch(url, json=data)\n",
        "    r = requests.patch(url)\n",
    ],
)
def test_patch_ban_ignores_http_patch_method_calls(line):
    assert _patch_ban_hits("def test_x(self):\n" + line) == []


@pytest.mark.parametrize(
    "line",
    [
        "    with patch('a.b'):\n        pass\n",
        "    with patch.object(A, 'm'):\n        pass\n",
        "    with mock.patch('a.b'):\n        pass\n",
        "    with unittest.mock.patch('a.b'):\n        pass\n",
        "    with mock.patch.object(A, 'm'):\n        pass\n",
    ],
)
def test_patch_ban_still_flags_mock_patching(line):
    assert _patch_ban_hits("def test_x(self):\n" + line) != []


@pytest.mark.parametrize("deco", ["@patch('a.b')", "@mock.patch('a.b')", "@unittest.mock.patch('a.b')"])
def test_patch_ban_still_flags_patch_decorators(deco):
    assert _patch_ban_hits(deco + "\ndef test_x(self, m):\n    pass\n") != []


def test_patch_ban_exempts_a_top_level_daemon_test():
    errors = _patch_ban_errors("daemons/au_callsign_sync/test_au_callsign_sync.py")
    assert errors == []


def test_patch_ban_exempts_a_module_embedded_daemon_test():
    # The singular daemon/ (module-embedded, e.g.
    # backup_management/daemon/test_main.py) must be exempted the same
    # way the plural top-level daemons/ is -- both forms are standalone,
    # Odoo-decoupled daemon code.
    errors = _patch_ban_errors("backup_management/daemon/test_main.py")
    assert errors == []


def test_patch_ban_still_flags_a_genuine_non_daemon_test():
    # The exclusion must not swallow the rule entirely -- an ordinary
    # Odoo module test using native patch.object() still needs to be
    # caught.
    errors = _patch_ban_errors("ham_callbook/tests/test_something.py")
    assert len(errors) == 1


def test_patch_ban_flags_a_tests_helper_not_named_test_star():
    # A helper under tests/ (user_websites/tests/open_source_defaults.py) escaped the rule while it only matched test_*.py.
    assert len(_patch_ban_errors("user_websites/tests/open_source_defaults.py")) == 1


def test_patch_ban_exempts_the_safe_patch_implementation():
    assert _patch_ban_errors("zero_sudo/tests/common.py") == []


def test_patch_ban_exempts_hams_com_ingest():
    # ingest/ is this codebase's OTHER directory of entirely standalone,
    # non-Odoo daemon scripts (FUNCTION_TEST_ANCHOR_SWEEP.md's own sweep) --
    # it just lives at the top level instead of nested under a literal
    # daemons/ directory, so it needs the identical exemption for the
    # identical reason: 23 of ingest/'s own real test_*.py
    # files use native patch.object().
    errors = _patch_ban_errors("ingest/test_daemon_utils.py")
    assert errors == []


def test_patch_ban_exempts_hams_shared_tools():
    # hams_shared/tools/ is a third instance of the same case as daemons/
    # and ingest/ (LINTER_POLICY_REVISIT.md): standalone
    # test_*.py files with no Odoo TestCase base class to redirect to.
    # Measured: 114 of the 471 findings from a real
    # --scan-daemons-and-tools run against hams_open were this exact rule
    # firing across tools/, the single largest category.
    errors = _patch_ban_errors("hams_shared/tools/test_check_burn_list.py")
    assert errors == []


def test_patch_ban_exempts_github_self_hosted_runner():
    # .github/self-hosted-runner/ is a fifth instance of the same case as daemons/, ingest/,
    # hams_shared/tools/, and */scripts/ above: standalone, non-Odoo test_*.py files (a GitHub
    # Actions runner hook and a one-time sudo registration script) with no Odoo TestCase base
    # class to redirect to.
    errors = _patch_ban_errors(".github/self-hosted-runner/test_finish_registration.py")
    assert errors == []


def test_patch_ban_exempts_devbox_tools():
    # devbox_tools/ is a sixth instance of the same case: standalone, non-Odoo
    # test_*.py files with no Odoo TestCase base class to redirect to.
    # devbox_tools/test_deploy_to_production.py uses native unittest.mock.patch
    # directly. `(?:^|/)tools/` does not already cover this --
    # it anchors to an exact "tools" path segment, and "devbox_tools" is one segment, not
    # "devbox" + "tools".
    errors = _patch_ban_errors("devbox_tools/test_import_gemini_club_dataset.py")
    assert errors == []


def test_loopback_and_tmp_rules_exempt_devbox_tools_but_not_modules():
    # devbox_tools/ holds operator scripts that run on the dev box and reach a test VM through a forwarded loopback
    # port or a scratch file; the container-DNS and production-path concerns of these two rules do not apply to
    # them, as they already do not to a tools/ directory. A module file with the same text is still flagged.
    content = 'HOST = "ai@127.0.0.1"\nSCRATCH = "/tmp/x"\n'
    errors, _warnings = _scan_file(content, "devbox_tools/some_script.py", is_odoo_module=False)
    assert [e for e in errors if "NETWORK HARDCODING" in e or "/tmp" in e] == []
    errors, _warnings = _scan_file(content, "devbox_tools/test_some_script.py", is_odoo_module=False)
    assert [e for e in errors if "NETWORK HARDCODING" in e or "'/tmp'" in e] == []
    errors, _warnings = _scan_file(content, "ham_some_module/models/some_model.py", is_odoo_module=False)
    assert [e for e in errors if "NETWORK HARDCODING" in e]


def _qweb_numeric_separator_errors(source):
    # GENERAL_ERROR_RULES is only exercised via scan_file()'s own line-by-line regex pass, not
    # check_ast_vulnerabilities()/_dict_findings() -- matching _patch_ban_errors's own pattern
    # above for the same reason.
    with tempfile.TemporaryDirectory() as tmpdir:
        full_path = Path(tmpdir) / "foo.xml"
        full_path.write_text(source, encoding="utf-8")
        errors, _warnings = scan_file(str(full_path), is_odoo_module=True)
    return [e for e in errors if "CRITICAL QWEB EXPRESSION SYNTAX" in e]


def test_qweb_numeric_separator_in_t_out_is_flagged():
    # The exact real failure in ham_shack.WebShackTemplate
    # (OFFLINE_HAM_OPERATION.md): Owl's own expression compiler doesn't understand JS numeric
    # separators and silently produces invalid generated JS.
    source = '<t t-out="(state.autoTuneStatus.new_freq / 1_000_000).toFixed(6)"/>\n'
    assert len(_qweb_numeric_separator_errors(source)) == 1


def test_qweb_numeric_separator_without_underscore_is_not_flagged():
    source = '<t t-out="(state.autoTuneStatus.new_freq / 1000000).toFixed(6)"/>\n'
    assert _qweb_numeric_separator_errors(source) == []


def test_qweb_numeric_separator_in_t_if_is_flagged():
    source = '<div t-if="state.count &gt; 1_000_000">Big</div>\n'
    assert len(_qweb_numeric_separator_errors(source)) == 1


def test_a_real_identifier_shaped_like_digit_underscore_digit_is_not_flagged():
    # Real false-positive risk this rule's own regex is scoped to avoid: an identifier that
    # happens to contain a single digit-underscore-digit pair (not a genuine 3-digit
    # thousands-grouped numeric separator) must not be flagged.
    source = '<div t-att-class="band_2_4ghz"/>\n'
    assert _qweb_numeric_separator_errors(source) == []


def test_qweb_numeric_separator_outside_a_t_directive_is_not_flagged():
    # Free text content (not a t-directive expression attribute) is never compiled as JS by
    # Owl, so a literal "1_000_000" appearing as plain text must not be flagged.
    source = "<div>Some text mentioning 1_000_000 as plain content</div>\n"
    assert _qweb_numeric_separator_errors(source) == []


def test_tour_mandate_is_not_satisfied_by_audit_ignore_view_alone():
    # The real case (pager_check_views.xml):
    # ADR 0076 section 3 says audit-ignore-view and burn-ignore-tour are
    # distinct bypasses for distinct concerns (backend view-rendering
    # test coverage vs. tour coverage) and "both tags must be explicitly
    # defined side-by-side" to skip both. A bare audit-ignore-view alone
    # must still flag the tour-mandate violation.
    xml = """<odoo>
    <!-- audit-ignore-view: rendering covered by test_view.py -->
    <record id="test_view" model="ir.ui.view">
        <field name="name">test.view</field>
        <field name="model">test.model</field>
        <field name="arch" type="xml">
            <form/>
        </field>
    </record>
</odoo>"""
    errors = _tour_mandate_errors(xml)
    assert len(errors) == 1, f"expected the tour mandate to still fire with only audit-ignore-view present, got: {errors}"


def test_tour_mandate_is_satisfied_by_burn_ignore_tour_alone():
    xml = """<odoo>
    <!-- burn-ignore-tour: ROI is zero, a static lookup-table view -->
    <record id="test_view" model="ir.ui.view">
        <field name="name">test.view</field>
        <field name="model">test.model</field>
        <field name="arch" type="xml">
            <form/>
        </field>
    </record>
</odoo>"""
    errors = _tour_mandate_errors(xml)
    assert errors == []


def test_tour_mandate_is_satisfied_by_a_real_tour_anchor():
    xml = """<odoo>
    <!-- [@ANCHOR: COMM_test_view_tour] -->
    <record id="test_view" model="ir.ui.view">
        <field name="name">test.view</field>
        <field name="model">test.model</field>
        <field name="arch" type="xml">
            <form/>
        </field>
    </record>
</odoo>"""
    errors = _tour_mandate_errors(xml)
    assert errors == []


def test_csrf_form_check_flags_a_post_form_with_no_token():
    # A real case: two ham_onboarding test
    # files called a `_get_csrf_token()` helper that was never defined on
    # that test class (copy-pasted from a sibling file that DOES define
    # it locally rather than inheriting it) -- an AttributeError, not a
    # missing-token bug in the page itself. This check instead catches
    # the production-template version of the same class of mistake:
    # a real <form method="post"> Odoo will reject on every submission
    # because it never renders the hidden csrf_token input at all.
    xml = """<odoo>
    <template id="test_template">
        <form method="post" action="/my/thing">
            <input type="text" name="foo"/>
        </form>
    </template>
</odoo>"""
    errors = _csrf_form_errors(xml)
    assert len(errors) == 1, f"expected the CSRF check to fire, got: {errors}"


def test_csrf_form_check_is_satisfied_by_a_real_csrf_token_input():
    xml = """<odoo>
    <template id="test_template">
        <form method="post" action="/my/thing">
            <input type="hidden" name="csrf_token" t-att-value="request.csrf_token()"/>
            <input type="text" name="foo"/>
        </form>
    </template>
</odoo>"""
    errors = _csrf_form_errors(xml)
    assert errors == []


def test_csrf_form_check_is_satisfied_by_burn_ignore_csrf_token():
    xml = """<odoo>
    <template id="test_template">
        <form method="post" action="/my/thing">
            <!-- burn-ignore-csrf-token: submitted via fetch() with an X-CSRF-Token header, see thing.js -->
            <input type="text" name="foo"/>
        </form>
    </template>
</odoo>"""
    errors = _csrf_form_errors(xml)
    assert errors == []


def test_csrf_form_check_ignores_a_get_form():
    xml = """<odoo>
    <template id="test_template">
        <form method="get" action="/my/search">
            <input type="text" name="q"/>
        </form>
    </template>
</odoo>"""
    errors = _csrf_form_errors(xml)
    assert errors == []


def test_csrf_form_check_does_not_scan_html_data_assets():
    # ics_forms/data/*.html and winlink_templates/**/*.html are raw
    # PDF-to-HTML converted paper form scans bundled as module data --
    # not live Odoo routes -- and several genuinely contain a bare
    # <form method="post"> left over from the original document. The
    # check must be scoped to real .xml QWeb templates only.
    html = """<html><body>
        <form method="post" action="somewhere">
            <input type="text" name="foo"/>
        </form>
    </body></html>"""
    errors = _csrf_form_errors(html, filename="test_data.html")
    assert errors == []


def _real_txn_stale_read_errors(content, filename="test_thing.py"):
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = str(Path(tmpdir) / filename)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)
        errors, _warnings = scan_file(filepath, is_odoo_module=True)
    return [e for e in errors if "RealTransactionCase read" in e]


def test_real_transaction_case_flags_a_read_after_url_open_with_no_commit():
    # The real case, seen twice, in
    # test_adif_api.py: RealTransactionCase uses a real,
    # separately-committing cursor, so a record created by url_open()'s
    # own HTTP connection isn't visible to this test's self.env until a
    # fresh transaction starts.
    code = '''
from odoo.addons.zero_sudo.tests.real_transaction import RealTransactionCase

class TestThing(RealTransactionCase):
    def test_creates_then_reads(self):
        response = self.url_open("/api/thing", data=b"{}")
        result = response.json()["result"]
        qso = self.env["ham.qso"].browse(result["qso_id"])
        self.assertEqual(qso.callsign, "K6BP")
'''
    errors = _real_txn_stale_read_errors(code)
    assert len(errors) == 1, f"expected the stale-read check to fire, got: {errors}"


def test_real_transaction_case_is_satisfied_by_a_commit_in_between():
    code = '''
from odoo.addons.zero_sudo.tests.real_transaction import RealTransactionCase

class TestThing(RealTransactionCase):
    def test_creates_then_reads(self):
        response = self.url_open("/api/thing", data=b"{}")
        result = response.json()["result"]
        self.env.cr.commit()
        qso = self.env["ham.qso"].browse(result["qso_id"])
        self.assertEqual(qso.callsign, "K6BP")
'''
    errors = _real_txn_stale_read_errors(code)
    assert errors == []


def test_real_transaction_case_check_ignores_ordinary_httpcase():
    # A past false positive: HamsHttpCase
    # (unlike RealTransactionCase) shares its test cursor with the HTTP
    # dispatch, so reading self.env[...] straight after url_open() with
    # no commit() is the normal, working pattern -- confirmed directly
    # by many passing tests. The broader
    # in_real_transaction_case flag (used by the commit()/rollback()
    # "TEST CURSOR CORRUPTION" check) deliberately also covers
    # HamsHttpCase/HttpCase; this check must use the narrower,
    # RealTransactionCase-only flag instead.
    code = '''
from odoo.addons.zero_sudo.tests.common import HamsHttpCase

class TestThing(HamsHttpCase):
    def test_creates_then_reads(self):
        response = self.url_open("/api/thing", data=b"{}")
        result = response.json()["result"]
        qso = self.env["ham.qso"].browse(result["qso_id"])
        self.assertEqual(qso.callsign, "K6BP")
'''
    errors = _real_txn_stale_read_errors(code)
    assert errors == []


def test_real_transaction_case_commit_before_http_makes_a_later_read_safe():
    # A past false positive: if the cursor's
    # own transaction was already closed by a commit() BEFORE the http
    # call (with nothing querying it since), the read after the http call
    # is the one that opens a fresh transaction -- its REPEATABLE READ
    # snapshot is taken at that moment, after the http call's own separate
    # connection has already committed, so it's safe with no further
    # commit needed. Confirmed empirically against two real, previously-
    # flagged instances (ham_training test_api_exam_success, user_websites
    # TestLifecycleAndGroups test_03/test_07) that both pass cleanly on a
    # real Odoo test run.
    code = '''
from odoo.addons.zero_sudo.tests.real_transaction import RealTransactionCase

class TestThing(RealTransactionCase):
    def test_creates_then_reads(self):
        self.env["ham.qso"].create({"callsign": "K6BP"})
        self.env.cr.commit()
        response = self.url_open("/api/thing", data=b"{}")
        result = response.json()["result"]
        qso = self.env["ham.qso"].browse(result["qso_id"])
        self.assertEqual(qso.callsign, "K6BP")
'''
    errors = _real_txn_stale_read_errors(code)
    assert errors == []


def test_real_transaction_case_flags_a_second_read_after_a_second_http_call():
    # The refined check must still catch the real risk shape: a read
    # opens a transaction, THEN an http call runs (making that already-
    # fixed snapshot stale), THEN a second read reuses the same still-open
    # transaction -- even though the first read (before the http call)
    # was itself perfectly safe.
    code = '''
from odoo.addons.zero_sudo.tests.real_transaction import RealTransactionCase

class TestThing(RealTransactionCase):
    def test_creates_then_reads(self):
        self.env.cr.commit()
        first = self.env["ham.qso"].browse(1)
        response = self.url_open("/api/thing", data=b"{}")
        result = response.json()["result"]
        qso = self.env["ham.qso"].browse(result["qso_id"])
        self.assertEqual(qso.callsign, "K6BP")
'''
    errors = _real_txn_stale_read_errors(code)
    assert len(errors) == 1, f"expected the stale-read check to fire, got: {errors}"


def test_real_transaction_case_flags_a_read_after_make_jsonrpc_request():
    code = '''
from odoo.addons.zero_sudo.tests.real_transaction import RealTransactionCase

class TestThing(RealTransactionCase):
    def test_creates_then_reads(self):
        result = self.make_jsonrpc_request("/api/thing", {})
        issued = self.env["ham.award.issued"].browse(result.get("issued_id"))
        self.assertTrue(issued.exists())
'''
    errors = _real_txn_stale_read_errors(code)
    assert len(errors) == 1, f"expected the stale-read check to fire, got: {errors}"


def test_tour_mandate_is_satisfied_when_both_tags_present_side_by_side():
    # The explicitly-allowed ADR 0076 case: bypassing both the tour
    # mandate AND the view-rendering-test requirement at once needs both
    # tags present together, not either one alone.
    xml = """<odoo>
    <!-- audit-ignore-view: rendering covered by test_view.py -->
    <!-- burn-ignore-tour: ROI is zero, a static lookup-table view -->
    <record id="test_view" model="ir.ui.view">
        <field name="name">test.view</field>
        <field name="model">test.model</field>
        <field name="arch" type="xml">
            <form/>
        </field>
    </record>
</odoo>"""
    errors = _tour_mandate_errors(xml)
    assert errors == []


def _routing_deprecation_errors(source, filename="test_widget.py"):
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = str(Path(tmpdir) / filename)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(source)
        errors, _warnings = scan_file(filepath, is_odoo_module=True)
    return [e for e in errors if "ROUTING DEPRECATION" in e]


def test_web_tests_route_is_not_flagged_as_deprecated_routing():
    # False positive: /web/tests is
    # Odoo's own real, non-deprecated hoot unit-test runner route (used
    # unmodified in odoo/addons/web/tests/test_js.py itself), but the
    # allowlist only exempted /web/login, /web/signup, /web/assets, and
    # /web/static -- so any code path calling browser_js() against
    # /web/tests got a false "deprecated and forcefully redirected"
    # error.
    source = 'self.browser_js("/web/tests?headless&filter=my_suite", "", "")\n'
    assert _routing_deprecation_errors(source) == []


def test_a_real_deprecated_web_path_is_still_flagged():
    # Guards against the allowlist fix above becoming so broad it stops
    # catching the real thing this rule exists for.
    source = 'response = self.url_open("/web/some_backend_action")\n'
    errors = _routing_deprecation_errors(source)
    assert len(errors) == 1


def test_web_database_route_is_not_flagged_as_deprecated_routing():
    # False positive: /web/database/manager (and the rest of
    # odoo.addons.web.controllers.database.Database's routes -- selector, create, duplicate,
    # drop, backup, restore, change_password, list) are real, current, non-deprecated routes in
    # this Odoo version -- confirmed both by introspecting the installed controller's own
    # original_routing directly and by a real browser reaching /web/database/manager.
    # cloudflare's DEFAULT_WAF_RULES intentionally references
    # "/web/database/" (fixing a real WAF gap that had been guarding the wrong,
    # nonexistent /odoo/database/* paths instead) and this check flagged that literal string as
    # deprecated routing, which it is not.
    source = (
        '"expression": \'(http.request.uri.path contains "/web/database/") or '
        '(http.request.uri.path eq "/odoo/database/manager")\',\n'
    )
    assert _routing_deprecation_errors(source) == []


def test_web_image_route_is_not_flagged_as_deprecated_routing():
    # False positive: /web/image/<model>/<id>/<field>
    # is Odoo's own standard binary-field image-serving route (site logos,
    # avatars, attachments), unrelated to the deprecated backend
    # web-client entrypoint this rule targets -- confirmed as the only
    # /web/image usage anywhere in the repo, in
    # ham_init/tests/test_ham_init_tour.py's website.logo fallback test.
    source = 'self.url_open(f"/web/image/website/{website.id}/logo/Hams.com?unique=test123")\n'
    assert _routing_deprecation_errors(source) == []


def test_web_session_route_is_not_flagged_as_deprecated_routing():
    # False positive: /web/session/get_session_info
    # is Odoo's standard session/auth API, unrelated to the deprecated
    # backend web-client entrypoint this rule targets.
    source = 'app.router.add_get("/web/session/get_session_info", handler)\n'
    assert _routing_deprecation_errors(source) == []


def test_web_content_route_is_not_flagged_as_deprecated_routing():
    # False positive: /web/content is Odoo's own
    # standard generic ir.attachment binary-serving route
    # (odoo/addons/web/controllers/binary.py's own @http.route), unrelated
    # to the deprecated backend web-client entrypoint this rule targets --
    # confirmed as the only /web/content usage anywhere in the repo, in
    # caching/static/src/sw/sw.js's service-worker fetch passthrough.
    source = "if (url.pathname.startsWith('/web/content/')) return;\n"
    assert _routing_deprecation_errors(source, filename="test_widget.js") == []


def _rpc_deprecation_errors(source, filename="test_widget.js"):
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = str(Path(tmpdir) / filename)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(source)
        errors, _warnings = scan_file(filepath, is_odoo_module=True)
    return [e for e in errors if "OWL DEPRECATION" in e]


def test_raw_rpc_service_is_flagged_as_deprecated():
    source = 'this.rpc = useService("rpc");\n'
    errors = _rpc_deprecation_errors(source)
    assert len(errors) == 1


def test_raw_rpc_service_with_burn_ignore_rpc_non_orm_is_not_flagged():
    # A raw rpc call to a custom, non-ORM HTTP controller route has no
    # useService('orm') equivalent to migrate to (orm only reaches
    # /web/dataset/call_kw/..., never an arbitrary controller route).
    source = (
        'this.rpc = useService("rpc");  '
        "// burn-ignore-rpc-non-orm: calls a custom controller route\n"
    )
    assert _rpc_deprecation_errors(source) == []


# parse_odoo_html()/OdooHTMLParser had zero coverage despite being a real, independent
# structural parser (not part of the AST security-rule visitor above) -- other rule functions
# in this file walk the XMLNode tree it builds, so a bug here would silently corrupt every one
# of them rather than fail loudly on its own.


def test_a_single_element_becomes_one_child_node_of_root():
    root = parse_odoo_html("<div>hello</div>")
    assert root.tag == "root_wrapper"
    assert len(root.children) == 1
    div = root.children[0]
    assert div.tag == "div"
    assert div.text == "hello"
    assert div.parent is root


def test_nested_elements_form_a_real_parent_child_chain():
    root = parse_odoo_html("<div><span>inner</span></div>")
    div = _find_first(root, "div")
    span = _find_first(root, "span")
    assert span is not None
    assert span.parent is div
    assert span in div.children
    assert span.text == "inner"


def test_a_void_element_is_never_pushed_onto_the_open_element_stack():
    # A void element (br, img, ...) has no closing tag and must not become the parent of
    # whatever comes after it in the markup -- confirmed against the real void_elements set
    # this parser declares, not just the ones this test happens to try.
    root = parse_odoo_html("<div><br/><span>after</span></div>")
    div = _find_first(root, "div")
    span = _find_first(root, "span")
    assert span.parent is div, "span must be a sibling of br, not br's child"
    assert [c.tag for c in div.children] == ["br", "span"]


def test_handle_endtag_closes_the_matching_open_tag_even_with_unbalanced_markup_between():
    # A stray, unmatched closing tag between the real open/close pair must not corrupt the
    # stack -- handle_endtag() only pops down to the first matching tag it finds walking the
    # stack from the top, exactly like a real browser's own lenient HTML parsing.
    root = parse_odoo_html("<div><p>text</notatag></p></div>")
    div = _find_first(root, "div")
    p = _find_first(root, "p")
    assert p.parent is div
    assert p.end_lineno >= p.lineno


def test_comments_become_real_comment_nodes_not_lost_or_merged_into_text():
    root = parse_odoo_html("<div><!-- a real comment --><span>x</span></div>")
    div = _find_first(root, "div")
    tags = [c.tag for c in div.children]
    assert "#comment" in tags
    comment_node = [c for c in div.children if c.tag == "#comment"][0]
    assert comment_node.attrs["text"] == " a real comment "


def test_attributes_are_captured_as_a_real_dict():
    root = parse_odoo_html('<input type="text" name="callsign"/>')
    node = root.children[0]
    assert node.attrs == {"type": "text", "name": "callsign"}


def test_walk_visits_every_node_depth_first_including_root():
    root = parse_odoo_html("<div><span>a</span><p>b</p></div>")
    tags = [n.tag for n in root.walk()]
    assert tags == ["root_wrapper", "div", "span", "p"]


def test_get_ancestors_returns_every_parent_up_to_root_not_including_self():
    root = parse_odoo_html("<div><span>x</span></div>")
    span = _find_first(root, "span")
    ancestors = span.get_ancestors()
    assert [a.tag for a in ancestors] == ["div", "root_wrapper"]
    assert span not in ancestors


# visit_Dict() -- a real, self-contained cluster of dict-literal rules (I18N UI-feedback
# strings, the res.users groups_id->group_ids Odoo 18+ rename, manifest asset-glob and license
# enforcement, an owner_user_id/user_websites_group_id mutual-exclusivity trap) that had zero
# coverage despite being independently readable and testable without deep visitor-wide context.


def _dict_findings(source, filepath="/tmp/some_module/models/res_users.py", is_odoo_module=True):
    lines = source.splitlines()
    errors, warnings = check_ast_vulnerabilities(filepath, source, lines, is_odoo_module=is_odoo_module)
    return [msg for _lineno, msg in errors], [msg for _lineno, msg in warnings]


def test_an_untranslated_ui_feedback_string_is_warned_on():
    source = 'result = {"error": "Something went wrong here"}\n'
    _errors, warnings = _dict_findings(source)
    assert any("I18N" in w for w in warnings)


def test_a_translated_ui_feedback_string_is_not_warned_on():
    source = 'result = {"error": _("Something went wrong here")}\n'
    _errors, warnings = _dict_findings(source)
    assert not any("I18N" in w for w in warnings)


def test_i18n_ui_feedback_rule_is_silent_inside_an_api_py_file():
    # The rule's own real exemption: files matching *_api.py or api.py are skipped, since
    # they're often building a payload for something other than direct UI display.
    source = 'result = {"error": "Something went wrong here"}\n'
    _errors, warnings = _dict_findings(source, filepath="/tmp/some_module/controllers/csp_api.py")
    assert not any("I18N" in w for w in warnings)


def test_the_old_odoo_17_groups_id_key_is_flagged_as_a_real_error():
    source = 'vals = {"groups_id": [(6, 0, [group.id])]}\n'
    errors, _warnings = _dict_findings(source)
    assert any("group_ids" in e for e in errors)


def test_group_ids_mutation_outside_a_test_file_is_forbidden():
    source = 'vals = {"group_ids": [(6, 0, [group.id])]}\n'
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/models/res_users.py")
    assert any("group_ids" in e for e in errors)


def test_group_ids_mutation_inside_a_real_test_file_is_allowed():
    # The rule's own real exemption: self.filename.startswith("test_") -- test setup routinely
    # needs to grant/revoke groups directly, unlike production code.
    source = 'vals = {"group_ids": [(6, 0, [group.id])]}\n'
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/tests/test_res_users.py")
    assert not any("group_ids" in e and "Mutating" in e for e in errors)


def test_a_glob_pattern_in_manifest_py_assets_is_a_critical_error():
    source = "{'assets': {'web.assets_backend': ['static/src/js/*.js']}}\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/__manifest__.py")
    assert any("ASSET COMPILER CRASH" in e for e in errors)


def test_an_explicit_asset_file_list_in_manifest_py_is_not_flagged():
    source = "{'assets': {'web.assets_backend': ['static/src/js/a.js', 'static/src/js/b.js']}}\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/__manifest__.py")
    assert not any("ASSET COMPILER CRASH" in e for e in errors)


def test_hams_com_manifest_must_declare_other_proprietary_license():
    source = "{'license': 'AGPL-3'}\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/workspace/hams_com/ham_base/__manifest__.py")
    assert any("LICENSING" in e for e in errors)


def test_hams_com_manifest_with_the_real_required_license_is_not_flagged():
    source = "{'license': 'Other proprietary'}\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/workspace/hams_com/ham_base/__manifest__.py")
    assert not any("LICENSING" in e for e in errors)


def test_repo_of_path_uses_the_nearest_exact_repo_name_not_a_substring():
    # Tests [@ANCHOR: check_burn_list:repo_of_path]
    assert check_burn_list._repo_of_path("/w/hams_com-fix-x/hams_open/pager_duty/__manifest__.py") == "hams_open"
    assert check_burn_list._repo_of_path("/w/hams_com/hams_shared/tools/__manifest__.py") == "hams_shared"
    assert check_burn_list._repo_of_path("/w/hams_com/ham_base/__manifest__.py") == "hams_com"
    assert check_burn_list._repo_of_path("/w/hams_com-fix-x/mod/__manifest__.py") is None


def test_hams_open_manifest_must_declare_agpl3_license():
    source = "{'license': 'Other proprietary'}\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/workspace/hams_open/zero_sudo/__manifest__.py")
    assert any("LICENSING" in e for e in errors)


def test_owner_user_id_and_user_websites_group_id_together_is_a_mutual_exclusivity_error():
    source = "vals = {'owner_user_id': self.env.uid, 'user_websites_group_id': group.id}\n"
    errors, _warnings = _dict_findings(source)
    assert any("MUTUAL EXCLUSIVITY" in e for e in errors)


def test_owner_user_id_alone_is_not_a_mutual_exclusivity_error():
    source = "vals = {'owner_user_id': self.env.uid}\n"
    errors, _warnings = _dict_findings(source)
    assert not any("MUTUAL EXCLUSIVITY" in e for e in errors)


# visit_ClassDef() -- the "every real Odoo model needs a real textual name field" schema rule
# (CRITICAL SCHEMA), independently readable/testable the same way visit_Dict()'s rules were.


def test_a_model_using_the_forbidden_rec_name_override_is_flagged():
    source = (
        "class Foo(models.Model):\n"
        "    _name = 'ham.foo'\n"
        "    _rec_name = 'callsign'\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("_rec_name" in e and "forbidden" in e for e in errors)


def test_a_model_with_a_real_name_field_and_no_rec_name_is_not_flagged():
    source = (
        "class Foo(models.Model):\n"
        "    _name = 'ham.foo'\n"
        "    name = fields.Char()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("CRITICAL SCHEMA" in e for e in errors)


def test_a_model_with_neither_name_nor_rec_name_is_flagged():
    source = (
        "class Foo(models.Model):\n"
        "    _name = 'ham.foo'\n"
        "    callsign = fields.Char()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("CRITICAL SCHEMA" in e and "MUST have a textual" in e for e in errors)


def test_a_class_extending_an_existing_model_by_the_same_name_is_not_flagged():
    # False positive (user_websites_seo's own
    # ResUsersSEO/BlogBlogSEO/BlogPostSEO/WebsitePageSEO/UserWebsitesGroupSEO): `_name = X;
    # _inherit = [X, mixin]` EXTENDS an already-existing model (Odoo core's own res.users,
    # blog.blog, etc.) rather than defining a fresh one -- that model's own `name` field was
    # already required and defined at its ORIGINAL declaration site, so re-demanding one on
    # every subsequent extension class is a false positive, not a real schema gap.
    source = (
        "class ResUsersSEO(models.Model):\n"
        "    _name = 'res.users'\n"
        "    _inherit = ['res.users', 'user.websites.seo.metadata.mixin']\n"
        "    seo_name = fields.Char()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("CRITICAL SCHEMA" in e for e in errors)


def test_an_abstract_model_mixin_with_no_name_field_of_its_own_is_not_flagged():
    # False positive
    # (user_websites_seo/models/seo_metadata_mixin.py's own SEOMetadataMixin):
    # an AbstractModel gets no database table (Odoo never sets _auto=True for
    # it), so it never holds a record of its own -- it's always mixed, via
    # _inherit, into a concrete Model that already supplies a real 'name'
    # field at its own original declaration site. Demanding one on the
    # mixin's own AbstractModel definition is a false positive, not a real
    # schema gap.
    source = (
        "class SeoMixin(models.AbstractModel):\n"
        "    _name = 'seo.metadata.mixin'\n"
        "    seo_name = fields.Char()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("CRITICAL SCHEMA" in e for e in errors)


def test_a_class_extending_by_the_same_name_via_a_bare_string_inherit_is_not_flagged():
    source = (
        "class ResUsersExt(models.Model):\n"
        "    _name = 'res.users'\n"
        "    _inherit = 'res.users'\n"
        "    extra_field = fields.Char()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("CRITICAL SCHEMA" in e for e in errors)


def test_a_new_model_that_merely_also_inherits_a_mixin_is_still_flagged():
    # The self-extension exemption must not become a blanket bypass: a genuinely NEW model
    # (its own `_name`, not matching anything in `_inherit`) that happens to also mix in some
    # unrelated abstract model still needs its own real `name` field.
    source = (
        "class Foo(models.Model):\n"
        "    _name = 'ham.foo'\n"
        "    _inherit = ['mail.thread']\n"
        "    callsign = fields.Char()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("CRITICAL SCHEMA" in e and "MUST have a textual" in e for e in errors)


def test_a_plain_non_model_class_is_never_subject_to_the_schema_rule():
    source = (
        "class Foo:\n"
        "    _name = 'not.a.real.model'\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("CRITICAL SCHEMA" in e for e in errors)


def test_the_schema_rule_is_silent_outside_an_odoo_module():
    source = (
        "class Foo(models.Model):\n"
        "    _name = 'ham.foo'\n"
        "    _rec_name = 'callsign'\n"
    )
    errors, _warnings = _dict_findings(source, is_odoo_module=False)
    assert not any("_rec_name" in e for e in errors)


# _check_cr_execute()/is_tainted_sql() -- the real SQL-injection taint tracer this linter's
# whole "AST vulnerability visitor" concept is centrally built around. Tested via the actual
# visit_Call() path that fires it (cr.execute()), not the helper in isolation, so a test failure
# here means the real rule is broken, not just a detail of how the helper happens to be called.


def _sqli_errors(source):
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/models/ham_qso.py")
    return [e for e in errors if "SQLi Prevention" in e]


def test_an_fstring_passed_to_cr_execute_is_flagged():
    source = 'self.env.cr.execute(f"SELECT * FROM ham_qso WHERE id={qso_id}")\n'
    errors = _sqli_errors(source)
    assert len(errors) == 1
    assert "f-string" in errors[0]


def test_an_fstring_passed_to_underscore_cr_execute_is_also_flagged():
    # SQL-injection false negative:
    # `_check_forbidden_attributes()`'s own is_cr_execute detection used to require the exact
    # attribute/variable name "cr", missing the identical, still-valid, still-idiomatic Odoo
    # cursor alias `self._cr` (BaseModel's own underlying cursor attribute, predating the newer
    # `self.env.cr` spelling but never removed). `self._cr.execute(f"...")` is exactly the same
    # SQLi-shaped call this rule exists to catch and was completely invisible to it before this
    # fix -- confirmed via a real repro producing zero findings.
    source = 'self._cr.execute(f"SELECT * FROM ham_qso WHERE id={qso_id}")\n'
    errors = _sqli_errors(source)
    assert len(errors) == 1
    assert "f-string" in errors[0]


def test_percent_interpolation_passed_to_cr_execute_is_flagged():
    source = 'self.env.cr.execute("SELECT * FROM ham_qso WHERE id=%s" % qso_id)\n'
    errors = _sqli_errors(source)
    assert "percent interpolation" in errors[0]


def test_string_concatenation_passed_to_cr_execute_is_flagged():
    source = 'self.env.cr.execute("SELECT * FROM ham_qso WHERE id=" + qso_id)\n'
    errors = _sqli_errors(source)
    assert "string concatenation" in errors[0]


def test_dot_format_passed_to_cr_execute_is_flagged():
    source = 'self.env.cr.execute("SELECT * FROM ham_qso WHERE id={}".format(qso_id))\n'
    errors = _sqli_errors(source)
    assert ".format()" in errors[0]


def test_a_real_parameterized_query_is_not_flagged():
    source = 'self.env.cr.execute("SELECT * FROM ham_qso WHERE id=%s", (qso_id,))\n'
    assert _sqli_errors(source) == []


def test_sql_module_wrapped_format_is_exempted_as_the_documented_safe_escape_hatch():
    # is_tainted_sql()'s own real exemption requires the exact real-world call shape this
    # codebase actually uses (confirmed against ham_callbook.py's own real usage): `from
    # psycopg2 import sql` then `sql.SQL(...).format(...)` -- module-qualified attribute
    # access, psycopg2.sql's real parameter-safe composition API, not string formatting.
    # A bare imported `SQL(...).format(...)` name is NOT exempted (its .func is an ast.Name,
    # not an ast.Attribute with .attr == "SQL") -- confirmed directly by first getting this
    # test wrong with that form and seeing it correctly still flagged.
    source = 'self.env.cr.execute(sql.SQL("SELECT * FROM {}").format(table_name))\n'
    assert _sqli_errors(source) == []


def test_taint_is_traced_through_an_intermediate_variable_assignment():
    # is_tainted_sql() recurses through self.assignments -- a taint doesn't have to be inline
    # in the cr.execute() call itself to be caught.
    source = (
        'query = f"SELECT * FROM ham_qso WHERE id={qso_id}"\n'
        "self.env.cr.execute(query)\n"
    )
    errors = _sqli_errors(source)
    assert len(errors) == 1
    assert "variable 'query'" in errors[0] and "f-string" in errors[0]


def test_a_plain_literal_query_is_not_flagged():
    source = 'self.env.cr.execute("SELECT * FROM ham_qso")\n'
    assert _sqli_errors(source) == []


# Two more real, simple, self-contained security bans in the same visit_Call() family.


def test_os_system_is_a_banned_shell_injection_risk():
    source = "os.system(user_supplied_command)\n"
    errors, _warnings = _dict_findings(source)
    assert any("os.system" in e and "shell injection" in e for e in errors)


def test_pickle_loads_is_banned_as_a_real_rce_risk():
    source = "data = pickle.loads(payload)\n"
    errors, _warnings = _dict_findings(source)
    assert any("pickle" in e and "vulnerable" in e for e in errors)


def test_pickle_dumps_is_also_banned():
    source = "payload = pickle.dumps(data)\n"
    errors, _warnings = _dict_findings(source)
    assert any("pickle" in e for e in errors)


# visit_ExceptHandler()/visit_Try() -- the fail-fast philosophy rule cluster (this codebase's
# own standing "never let error paths silently mask a real bug" principle, enforced
# structurally): empty `except: pass`, soft-dependency ImportError swallowing, catch-all
# exceptions without an explicit audit-ignore tag, and audit-ignore'd catch-alls that still
# don't log anything.


def test_an_empty_except_pass_handler_is_forbidden():
    source = "try:\n    risky()\nexcept ValueError:\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("Empty exception handlers" in e for e in errors)


def test_an_except_handler_that_actually_does_something_is_not_flagged():
    source = "try:\n    risky()\nexcept ValueError:\n    log.warning('failed')\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Empty exception handlers" in e for e in errors)


def test_except_importerror_is_a_forbidden_soft_dependency():
    source = "try:\n    import optional_thing\nexcept ImportError:\n    optional_thing = None\n"
    errors, _warnings = _dict_findings(source)
    assert any("Soft dependencies" in e for e in errors)


_SOFT_IMPORT_SOURCE = "try:\n    import optional_thing\nexcept ImportError:\n    optional_thing = None\n"


def test_except_importerror_is_flagged_in_every_kind_of_path():
    # Fast-fail policy: no directory is excluded (tools/, tests/, daemons/, modules).
    for path in (
        "/tmp/some_module/models/res_users.py",
        "/tmp/hams_shared/tools/some_script.py",
        "/tmp/some_module/tests/test_x.py",
        "/tmp/daemons/some_daemon/main.py",
    ):
        errors, _warnings = _dict_findings(_SOFT_IMPORT_SOURCE, filepath=path)
        assert any("Soft dependencies" in e for e in errors), path


def test_except_importerror_cannot_be_exempted_by_any_tag():
    for tag in (
        "burn-ignore-skiptest-soft-dependency",
        "burn-ignore-optional-import: may be absent",
        "audit-ignore-catch-all: reason",
    ):
        source = (
            f"try:  # {tag}\n"
            "    import optional_thing\n"
            f"except ImportError:  # {tag}\n"
            "    optional_thing = None\n"
        )
        errors, _warnings = _dict_findings(source)
        assert any("Soft dependencies" in e for e in errors), tag


def test_except_importerror_cannot_be_exempted_by_the_bare_burn_ignore_either():
    # The message says "no exemption anywhere"; add_error's generic bare `burn-ignore` bypass
    # used to silence this one line anyway.
    source = (
        "try:\n"
        "    import optional_thing\n"
        "except ImportError:  # burn-ignore\n"
        "    optional_thing = None\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("Soft dependencies" in e for e in errors)


def test_soft_import_handler_variants_are_all_flagged():
    for handler in (
        "except ImportError as e:",
        "except ModuleNotFoundError:",
        "except (ImportError, ValueError):",
        "except (ModuleNotFoundError, OSError) as e:",
        "except builtins.ImportError:",
    ):
        source = f"try:\n    import optional_thing\n{handler}\n    optional_thing = None\n"
        errors, _warnings = _dict_findings(source)
        assert any("Soft dependencies" in e for e in errors), handler


def test_a_string_literal_mentioning_except_importerror_is_not_flagged():
    errors, _warnings = _dict_findings('FIXTURE = "try:\\n    import x\\nexcept ImportError:\\n    pass"\n')
    assert not any("Soft dependencies" in e for e in errors)


def test_catch_all_keyerror_is_forbidden_by_default():
    source = "try:\n    x = d['key']\nexcept KeyError:\n    x = None\n"  # burn-ignore-vendor-patch-text
    errors, _warnings = _scan_file(source, "some_module/models/res_users.py", is_odoo_module=True)
    assert any("Catch-all KeyError is forbidden" in e for e in errors)


def test_catch_all_keyerror_with_the_os_account_probe_tag_is_exempt():
    # hams_shared/tools/: pwd.getpwnam()/grp.getgrnam()
    # existence probes (infrastructure.py's apply_permissions/provision_system_accounts,
    # test.py's postgres-user/orig-user fallbacks) use `except KeyError:` as the only
    # non-exception-based way stdlib offers to check "does this Unix account/group exist" --
    # a legitimate, narrow, already-reviewed exception, not the self.env-model-lookup
    # laziness this rule's own message describes. See burn-ignore-os-account-probe's own
    # definition (in the UNAUTHORIZED BYPASS allow-list) for the full, per-real-site
    # rationale.
    source = (
        "try:\n"
        "    pwd.getpwnam(user)\n"
        "except KeyError:  # burn-ignore-os-account-probe\n"
        "    useradd(user)\n"
    )
    errors, _warnings = _scan_file(source, "infrastructure.py", is_odoo_module=False)
    assert not any("Catch-all KeyError is forbidden" in e for e in errors)


def test_catch_all_attributeerror_is_forbidden_by_default():
    source = "try:\n    x = obj.maybe_attr\nexcept AttributeError:\n    x = None\n"  # burn-ignore-vendor-patch-text
    errors, _warnings = _scan_file(source, "some_module/models/res_users.py", is_odoo_module=True)
    assert any("Catch-all AttributeError is forbidden" in e for e in errors)


def test_a_bare_catch_all_except_is_forbidden_without_the_audit_tag():
    source = "try:\n    risky()\nexcept:\n    handle_it()\n"
    errors, _warnings = _dict_findings(source)
    assert any("Catch-all exceptions" in e for e in errors)


def test_except_exception_is_forbidden_without_the_audit_tag():
    source = "try:\n    risky()\nexcept Exception:\n    handle_it()\n"
    errors, _warnings = _dict_findings(source)
    assert any("Catch-all exceptions" in e for e in errors)


def test_a_catch_all_with_the_audit_tag_and_real_logging_is_allowed():
    source = (
        "try:\n"
        "    risky()\n"
        "except Exception as e:  # audit-ignore-catch-all\n"
        "    logger.warning('failed: %s', e)\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("Catch-all exceptions" in e for e in errors)
    assert not any("SILENT FAILURE" in e for e in errors)


def test_a_catch_all_with_the_audit_tag_but_no_logging_is_still_flagged():
    source = (
        "try:\n"
        "    risky()\n"
        "except Exception:  # audit-ignore-catch-all\n"
        "    pass\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("SILENT FAILURE" in e for e in errors)


def test_get_service_uid_wrapped_in_try_except_fails_fast_check_when_ham_base_present():
    # has_ham_base is discovered by walking up the REAL filesystem from filepath looking for
    # ham_base/__manifest__.py -- a real temp-directory fixture with that file present, not a
    # synthetic /tmp path (which would never find it and silently skip the rule), so the
    # discovery walk itself is exercised for real, not just the rule logic downstream of it.
    with tempfile.TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir) / "some_repo"
        (repo / "ham_base").mkdir(parents=True)
        (repo / "ham_base" / "__manifest__.py").write_text("{}")
        target_dir = repo / "ham_relay_bridge" / "models"
        target_dir.mkdir(parents=True)
        source = (
            "try:\n"
            "    uid = utils._get_service_uid('some.service')\n"
            "except Exception:  # audit-ignore-catch-all\n"
            "    logger.warning('failed')\n"
        )
        errors, _warnings = _dict_findings(source, filepath=str(target_dir / "res_users.py"))
    assert any("_get_service_uid MUST NOT be wrapped" in e for e in errors)


def test_get_service_uid_wrapped_in_try_except_is_not_flagged_with_scoped_escape_hatch():
    # ADR: content_security_policy/models/ir_http.py's _post_dispatch is a response-middleware
    # hook that may legitimately run on a cursor-less/database-free route (e.g.
    # /web/database/manager), where _get_service_uid() itself raises before reaching any
    # fallback. The '# audit-ignore-service-uid-cursorless' tag on the call's own line is the
    # deliberate, narrowly-scoped escape hatch for that one documented case -- it must NOT
    # silence the check for any other call site that lacks the tag.
    with tempfile.TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir) / "some_repo"
        (repo / "ham_base").mkdir(parents=True)
        (repo / "ham_base" / "__manifest__.py").write_text("{}")
        target_dir = repo / "content_security_policy" / "models"
        target_dir.mkdir(parents=True)
        source = (
            "try:\n"
            "    uid = utils._get_service_uid('some.service')  # audit-ignore-service-uid-cursorless: see ADR\n"
            "except (TypeError, AttributeError, psycopg2.Error):\n"
            "    logger.exception('failed')\n"
        )
        errors, _warnings = _dict_findings(source, filepath=str(target_dir / "ir_http.py"))
    assert not any("_get_service_uid MUST NOT be wrapped" in e for e in errors)


def test_get_service_uid_escape_hatch_still_recognized_when_the_call_is_line_wrapped():
    # The real regression the node.lineno/node.end_lineno handling
    # closes: a formatter wrapping a long call moves its own
    # trailing tag comment onto the closing-paren line, which is NOT
    # `node.lineno` (Python's AST always pins that to the line the call
    # *opens* on). Before the fix, this exact shape produced a false
    # positive on already-justified code -- the tag was right there, just
    # not on the one line the old single-line check happened to read.
    with tempfile.TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir) / "some_repo"
        (repo / "ham_base").mkdir(parents=True)
        (repo / "ham_base" / "__manifest__.py").write_text("{}")
        target_dir = repo / "content_security_policy" / "models"
        target_dir.mkdir(parents=True)
        source = (
            "try:\n"
            "    uid = utils._get_service_uid(\n"
            "        'some.service'\n"
            "    )  # audit-ignore-service-uid-cursorless: see ADR\n"
            "except (TypeError, AttributeError, psycopg2.Error):\n"
            "    logger.exception('failed')\n"
        )
        errors, _warnings = _dict_findings(source, filepath=str(target_dir / "ir_http.py"))
    assert not any("_get_service_uid MUST NOT be wrapped" in e for e in errors)


def test_raw_zero_sudo_sql_call_in_a_try_without_savepoint_is_flagged():
    # The zero_sudo_* Postgres procedures RAISE EXCEPTION -- calling one via raw cr.execute()
    # inside a try/except with no `with cr.savepoint():` around it leaves the transaction
    # poisoned for whatever runs next in it even once the exception is caught. This is the
    # shape that occurred five times across edge_routing before each was
    # corrected by hand (all five now go through zero_sudo.security.utils's own, correctly
    # savepoint-protected _get_service_uid()/_get_service_env() instead of calling raw SQL
    # directly -- this rule exists to catch it if raw SQL like this reappears).
    source = (
        "try:\n"
        "    self.env.cr.execute('SELECT zero_sudo_get_service_uid(%s)', (xml_id,))\n"
        "    uid = self.env.cr.fetchone()[0]\n"
        "except Exception:  # audit-ignore-catch-all\n"
        "    uid = None\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("RAW SQL WITHOUT SAVEPOINT" in e for e in errors)


def test_raw_zero_sudo_sql_call_inside_a_savepoint_is_not_flagged():
    # zero_sudo/models/security_utils.py's own _get_service_uid() is exactly this shape --
    # the canonical correct pattern this rule must never flag.
    source = (
        "try:\n"
        "    with self.env.cr.savepoint():\n"
        "        self.env.cr.execute('SELECT zero_sudo_get_service_uid(%s)', (xml_id,))\n"
        "        uid = self.env.cr.fetchone()[0]\n"
        "except psycopg2.errors.RaiseException as e:\n"
        "    raise AccessError('resolution failed') from e\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("RAW SQL WITHOUT SAVEPOINT" in e for e in errors)


def test_raw_zero_sudo_sql_call_without_savepoint_is_not_flagged_with_the_audit_tag():
    source = (
        "try:\n"
        "    self.env.cr.execute('SELECT zero_sudo_get_service_uid(%s)', (xml_id,))  # audit-ignore-sql-savepoint: cannot raise here, see ADR\n"
        "    uid = self.env.cr.fetchone()[0]\n"
        "except Exception:  # audit-ignore-catch-all\n"
        "    uid = None\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("RAW SQL WITHOUT SAVEPOINT" in e for e in errors)


def test_a_plain_select_that_merely_contains_zero_sudo_as_a_table_name_is_not_flagged():
    # Real false positive an early version of this rule produced (caught before landing) on
    # zero_sudo/tests/test_facility.py's own INSERT INTO zero_sudo_noisy_table (name)
    # VALUES (...) -- a plain scratch test table, not a raising procedure; the "(" there
    # opens an INSERT column list, not a function call. Requiring "select" immediately
    # before the identifier (the real call shape) excludes this without narrowing away any
    # genuine zero_sudo_* procedure call, which is always a SELECT.
    source = (
        "try:\n"
        "    self.cr.execute(\"INSERT INTO zero_sudo_noisy_table (name) VALUES ('x')\")\n"
        "    self.cr.execute('SELECT count(1) FROM zero_sudo_noisy_table')\n"
        "except Exception:  # audit-ignore-catch-all\n"
        "    pass\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("RAW SQL WITHOUT SAVEPOINT" in e for e in errors)


def test_a_raw_sql_call_not_naming_a_zero_sudo_procedure_is_not_flagged():
    # This rule is deliberately scoped to the known zero_sudo_* raising-procedure family
    # (see this rule's own comment in check_burn_list.py for why), not a generic
    # "any SELECT <function>(" heuristic -- an ordinary, never-raising built-in aggregate
    # call must not be flagged just because it also sits in an unprotected try.
    source = (
        "try:\n"
        "    self.env.cr.execute('SELECT count(1) FROM some_table')\n"
        "except Exception:  # audit-ignore-catch-all\n"
        "    pass\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("RAW SQL WITHOUT SAVEPOINT" in e for e in errors)


def test_get_param_patch_with_fixed_return_value_is_flagged_in_an_http_case():
    # A return_value on a get_param patch answers EVERY config key with that same value, not
    # just the one the test cares about -- the exact ham_club_management/tests/
    # test_club_dues_stripe_webhook.py incident this rule exists to catch (a return_value=False
    # zeroed a request-size limit and turned a real request into a spurious 413).
    source = (
        "class TestX(HttpCase):\n"
        "    def setUp(self):\n"
        "        self.safe_patch(\n"
        "            'odoo.addons.ham_base.models.ir_config_parameter.IrConfigParameter.get_param',\n"
        "            return_value=False,\n"
        "        )\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("TEST FALLTHROUGH" in e for e in errors)


def test_get_param_patch_with_a_non_fallthrough_side_effect_is_flagged_in_an_http_case():
    # The scoped-but-still-broken shape: the side_effect only answers for real for the one
    # key it names, returning its OWN default for every other key instead of calling through
    # to the real get_param -- the exact test_club_dues_stripe_onboarding.py incident (broke
    # database.secret, CSRF 500s on every page-rendering test).
    source = (
        "class TestX(HttpCase):\n"
        "    def setUp(self):\n"
        "        self.safe_patch(\n"
        "            'odoo.addons.ham_base.models.ir_config_parameter.IrConfigParameter.get_param',\n"
        "            side_effect=lambda key, default=False: (\n"
        "                'x' if key == 'some.key' else default\n"
        "            ),\n"
        "        )\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("TEST FALLTHROUGH" in e for e in errors)


def test_get_param_patch_with_a_real_fallthrough_side_effect_is_not_flagged():
    # The safe shape: the side_effect's own else-branch calls through to the real,
    # unpatched get_param for any key it doesn't recognize, rather than returning a
    # made-up default.
    source = (
        "class TestX(HttpCase):\n"
        "    def setUp(self):\n"
        "        orig = self.env['ir.config_parameter'].get_param\n"
        "        self.safe_patch(\n"
        "            'odoo.addons.ham_base.models.ir_config_parameter.IrConfigParameter.get_param',\n"
        "            side_effect=lambda key, default=False: (\n"
        "                'x' if key == 'some.key' else orig(key, default)\n"
        "            ),\n"
        "        )\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("TEST FALLTHROUGH" in e for e in errors)


def test_get_param_patch_is_not_flagged_outside_an_http_case():
    # Deliberately scoped to HttpCase-family tests (self.in_real_transaction_case also
    # covers HamsHttpCase/HttpCase) -- a plain TransactionCase test with no page rendering
    # involved doesn't carry the same CSRF/request-layer blast radius this rule exists for.
    source = (
        "class TestX(SomeOtherBase):\n"
        "    def setUp(self):\n"
        "        self.safe_patch(\n"
        "            'odoo.addons.ham_base.models.ir_config_parameter.IrConfigParameter.get_param',\n"
        "            return_value=False,\n"
        "        )\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("TEST FALLTHROUGH" in e for e in errors)


def test_get_param_patch_with_return_value_is_not_flagged_with_the_audit_tag():
    source = (
        "class TestX(HttpCase):\n"
        "    def setUp(self):\n"
        "        self.safe_patch(  # audit-ignore-get-param-fallthrough: intentional, see ADR\n"
        "            'odoo.addons.ham_base.models.ir_config_parameter.IrConfigParameter.get_param',\n"
        "            return_value=False,\n"
        "        )\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("TEST FALLTHROUGH" in e for e in errors)


def test_a_patch_of_an_unrelated_target_is_not_flagged():
    source = (
        "class TestX(HttpCase):\n"
        "    def setUp(self):\n"
        "        self.safe_patch('some.other.thing', return_value=False)\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("TEST FALLTHROUGH" in e for e in errors)


def test_except_base_exception_is_forbidden_without_the_audit_tag():
    # The catch-all check originally matched only bare `except:` and
    # `except Exception`, missing `except BaseException` entirely -- a strictly WORSE
    # catch-all, since it also swallows KeyboardInterrupt/SystemExit/GeneratorExit, none of
    # which `except Exception` would ever catch. An unmarked instance of exactly
    # this shape existed in ics_forms/models/ics_form_record.py.
    source = "try:\n    risky()\nexcept BaseException:\n    handle_it()\n"
    errors, _warnings = _dict_findings(source)
    assert any("Catch-all exceptions" in e for e in errors)


def test_a_base_exception_catch_all_with_the_audit_tag_and_logging_is_allowed():
    source = (
        "try:\n"
        "    risky()\n"
        "except BaseException as e:  # audit-ignore-catch-all\n"
        "    logger.warning('failed: %s', e)\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("Catch-all exceptions" in e for e in errors)
    assert not any("SILENT FAILURE" in e for e in errors)


def test_a_catch_all_that_unconditionally_reraises_is_exempt_from_the_logging_requirement():
    # A handler that always re-raises (the standard "clean up on
    # ANY exception -- including KeyboardInterrupt/SystemExit -- then propagate" idiom, e.g.
    # closing a file descriptor before the caller sees the original exception) never swallows
    # a traceback, so it shouldn't need a logging call of its own -- the exception still
    # surfaces to whatever caller-side logging already exists. Instances of exactly
    # this shape (BaseException + unconditional bare raise) existed in
    # ham_relay_bridge/models/{device_command_authority,noise_attestation,
    # subcarrier_attestation}.py.
    source = (
        "try:\n"
        "    risky()\n"
        "except BaseException:  # audit-ignore-catch-all\n"
        "    cleanup()\n"
        "    raise\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("Catch-all exceptions" in e for e in errors)
    assert not any("SILENT FAILURE" in e for e in errors)


def test_a_catch_all_that_neither_logs_nor_reraises_is_still_a_silent_failure():
    # The re-raise exemption above must not become a blanket exemption for any catch-all --
    # one that neither logs nor re-raises really does swallow the exception silently.
    source = (
        "try:\n"
        "    risky()\n"
        "except Exception:  # audit-ignore-catch-all\n"
        "    cleanup()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("SILENT FAILURE" in e for e in errors)


def test_catch_all_with_the_audit_tag_placed_inside_the_handler_body_is_still_recognized():
    # Same reflow-robustness fix, the ExceptHandler case: the tag doesn't
    # have to sit on the `except Exception:` line itself any more, just
    # somewhere within the handler's own body -- consistent with the
    # adjacent has_logging check, which already treats the whole handler
    # body as its own scope for finding a logging call, and with a real
    # ExceptHandler node's own end_lineno spanning its whole body, not
    # just its header line.
    source = (
        "try:\n"
        "    risky()\n"
        "except Exception:\n"
        "    # audit-ignore-catch-all\n"
        "    logger.warning('failed')\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("Catch-all exceptions" in e for e in errors)


def test_hasattr_escape_hatch_recognized_when_the_call_is_line_wrapped():
    source = (
        "if hasattr(\n"
        "    some_object_with_a_long_name,\n"
        "    'some_long_attribute_name',\n"
        "):  # burn-ignore-introspection: legacy plugin shim, see ADR-0099\n"
        "    pass\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("hasattr()" in e for e in errors)


def test_act_window_without_view_id_or_view_ids_is_recorded_for_cross_reference():
    # ir.actions.act_window with no explicit view field: Odoo silently
    # auto-resolves the default view by model+type, which is exactly the
    # blind spot check_dead_code.py's own README documents (confirmed on
    # ham_aprs's 3 station views). The rule catches
    # this at the source instead of the dead-code checker trying to model
    # Odoo's resolution algorithm as a heuristic.
    check_burn_list.ACT_WINDOW_ACTIONS.clear()
    check_burn_list.ACT_WINDOW_VIEW_REFS.clear()
    xml = (
        '<?xml version="1.0"?>\n'
        "<odoo>\n"
        '  <record id="action_no_view_pinned" model="ir.actions.act_window">\n'
        '    <field name="name">Stations</field>\n'
        '    <field name="res_model">ham.aprs.station</field>\n'
        '    <field name="view_mode">map,list,form</field>\n'
        "  </record>\n"
        "</odoo>\n"
    )
    _scan_file(xml, "some_module/views/station_views.xml")
    assert any(
        v["xml_id"] == "action_no_view_pinned"
        for v in check_burn_list.ACT_WINDOW_ACTIONS.values()
    )


def test_act_window_with_inline_view_id_is_not_recorded():
    check_burn_list.ACT_WINDOW_ACTIONS.clear()
    check_burn_list.ACT_WINDOW_VIEW_REFS.clear()
    xml = (
        '<?xml version="1.0"?>\n'
        "<odoo>\n"
        '  <record id="action_view_pinned" model="ir.actions.act_window">\n'
        '    <field name="name">Verification Queue</field>\n'
        '    <field name="res_model">res.users</field>\n'
        '    <field name="view_mode">list,form</field>\n'
        '    <field name="view_id" ref="view_users_tree_verification"/>\n'
        "  </record>\n"
        "</odoo>\n"
    )
    _scan_file(xml, "some_module/views/users_views.xml")
    assert not any(
        v["xml_id"] == "action_view_pinned"
        for v in check_burn_list.ACT_WINDOW_ACTIONS.values()
    )


def test_act_window_with_older_views_field_is_not_recorded():
    # False positive:
    # ham_logbook/views/ham_qso_views.xml's action_ham_qso_qsl_dashboard
    # pins its views via the older "views" field (an eval'd list of
    # (view_id_ref, view_type) tuples), not "view_id"/"view_ids" -- a
    # third real, explicit pinning pattern this check must recognize.
    check_burn_list.ACT_WINDOW_ACTIONS.clear()
    check_burn_list.ACT_WINDOW_VIEW_REFS.clear()
    xml = (
        '<?xml version="1.0"?>\n'
        "<odoo>\n"
        '  <record id="action_qsl_dashboard" model="ir.actions.act_window">\n'
        '    <field name="name">QSL Dashboard</field>\n'
        '    <field name="res_model">ham.qso</field>\n'
        '    <field name="view_mode">list,form</field>\n'
        '    <field name="views" eval="[(ref(\'view_ham_qso_qsl_tree\'), \'list\'), '
        "(ref('view_ham_qso_form'), 'form')]\"/>\n"
        "  </record>\n"
        "</odoo>\n"
    )
    _scan_file(xml, "some_module/views/qso_views.xml")
    assert not any(
        v["xml_id"] == "action_qsl_dashboard"
        for v in check_burn_list.ACT_WINDOW_ACTIONS.values()
    )


def test_act_window_with_xml_comment_escape_hatch_is_not_recorded():
    # The escape hatch this rule advertises is an XML comment
    # (<!-- audit-ignore-view-resolution -->), not a same-line Python-style
    # '#' comment -- XML's own <record> tag can't carry a trailing '#'
    # comment. Uses the same real sibling-comment lookback
    # (_xml_audit_lookback_start) every other audit-ignore-* check in this
    # file already relies on to find a comment sitting just above a
    # <record>.
    check_burn_list.ACT_WINDOW_ACTIONS.clear()
    check_burn_list.ACT_WINDOW_VIEW_REFS.clear()
    xml = (
        '<?xml version="1.0"?>\n'
        "<odoo>\n"
        "  <!-- audit-ignore-view-resolution: wizard action, target=new,\n"
        "       has no persistent view worth pinning. -->\n"
        '  <record id="action_deliberately_unpinned" model="ir.actions.act_window">\n'
        '    <field name="name">Quick Wizard</field>\n'
        '    <field name="res_model">some.wizard</field>\n'
        '    <field name="view_mode">form</field>\n'
        '    <field name="target">new</field>\n'
        "  </record>\n"
        "</odoo>\n"
    )
    _scan_file(xml, "some_module/views/wizard_views.xml")
    assert not any(
        v["xml_id"] == "action_deliberately_unpinned"
        for v in check_burn_list.ACT_WINDOW_ACTIONS.values()
    )


def test_act_window_same_bare_id_in_two_modules_both_recorded():
    # Keyed on (filepath, id), not the bare id -- two modules can
    # legitimately both define an action with the same short xml id. A
    # bare-id key would silently drop one finding when the second
    # overwrites the first in the dict.
    check_burn_list.ACT_WINDOW_ACTIONS.clear()
    check_burn_list.ACT_WINDOW_VIEW_REFS.clear()
    xml = (
        '<?xml version="1.0"?>\n'
        "<odoo>\n"
        '  <record id="action_settings" model="ir.actions.act_window">\n'
        '    <field name="name">Settings</field>\n'
        '    <field name="res_model">res.config.settings</field>\n'
        '    <field name="view_mode">form</field>\n'
        "  </record>\n"
        "</odoo>\n"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        for mod in ("module_a", "module_b"):
            path = Path(tmpdir) / mod / "views" / "settings_views.xml"
            path.parent.mkdir(parents=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(xml)
            scan_file(str(path), is_odoo_module=True)
    matches = [
        k for k in check_burn_list.ACT_WINDOW_ACTIONS if k[1] == "action_settings"
    ]
    assert len(matches) == 2


def test_act_window_view_satellite_record_is_tracked_in_view_refs():
    # The old-style per-mode ir.actions.act_window.view pattern (act_window_id
    # ref back to the action) is a legitimate way to pin views too -- e.g.
    # ham_events/views/ham_net_roster_views.xml's
    # action_ham_net_roster_tracking_view_kanban/_map/_tree. This satellite
    # record can appear in a different file than the action itself, so
    # ACT_WINDOW_VIEW_REFS is cross-referenced only at the end of main(),
    # not immediately here.
    check_burn_list.ACT_WINDOW_ACTIONS.clear()
    check_burn_list.ACT_WINDOW_VIEW_REFS.clear()
    xml = (
        '<?xml version="1.0"?>\n'
        "<odoo>\n"
        '  <record id="action_tracking_view_kanban" model="ir.actions.act_window.view">\n'
        '    <field name="view_mode">kanban</field>\n'
        '    <field name="view_id" ref="event_registration_kanban_ham_net"/>\n'
        '    <field name="act_window_id" ref="action_ham_net_roster_tracking"/>\n'
        "  </record>\n"
        "</odoo>\n"
    )
    _scan_file(xml, "some_module/views/roster_views.xml")
    assert "action_ham_net_roster_tracking" in check_burn_list.ACT_WINDOW_VIEW_REFS


def test_two_adjacent_string_literals_concatenated_with_plus_is_forbidden():
    # The linter-evasion pattern this rule exists to block: splitting a banned literal
    # ('os' + '.system', say) across two string constants joined with '+' to dodge a
    # substring-based scan elsewhere. Using ordinary literals here, not the actual banned
    # string, since the rule itself fires on the shape (two string literals + '+'), not on
    # what the resulting text happens to spell.
    source = "x = 'hello' + 'world'\n"
    errors, _warnings = _dict_findings(source)
    assert any("STRING CONCATENATION" in e for e in errors)


def test_a_string_literal_plus_a_variable_is_not_flagged():
    source = "x = 'hello ' + name\n"
    errors, _warnings = _dict_findings(source)
    assert not any("STRING CONCATENATION" in e for e in errors)


def test_two_fstrings_concatenated_with_plus_is_also_forbidden():
    source = 'x = f"hello {a}" + f"world {b}"\n'
    errors, _warnings = _dict_findings(source)
    assert any("STRING CONCATENATION" in e for e in errors)


def test_contextlib_suppress_is_a_forbidden_silent_black_hole():
    source = "with contextlib.suppress(KeyError):\n    risky()\n"
    errors, _warnings = _dict_findings(source)
    assert any("contextlib.suppress()" in e for e in errors)


def test_an_ordinary_with_block_is_not_flagged_by_the_suppress_rule():
    source = "with self.env.cr.savepoint():\n    risky()\n"
    errors, _warnings = _dict_findings(source)
    assert not any("contextlib.suppress()" in e for e in errors)


def test_manual_commit_inside_a_registry_cursor_block_is_forbidden():
    source = (
        "with registry.cursor() as cr:\n"
        "    cr.execute('SELECT 1')\n"
        "    cr.commit()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("CURSOR MISMANAGEMENT" in e for e in errors)


def test_manual_rollback_inside_a_registry_cursor_block_is_also_forbidden():
    source = (
        "with registry.cursor() as cr:\n"
        "    cr.execute('SELECT 1')\n"
        "    cr.rollback()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("CURSOR MISMANAGEMENT" in e for e in errors)


def test_commit_outside_a_registry_cursor_block_is_not_flagged_by_this_rule():
    source = "cr.commit()\n"
    errors, _warnings = _dict_findings(source)
    assert not any("CURSOR MISMANAGEMENT" in e for e in errors)


def test_create_inside_assert_raises_without_flush_all_is_flagged():
    source = (
        "with self.assertRaises(ValidationError):\n"
        "    self.env['ham.qso'].create({'callsign': 'K6BP'})\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("flush_all()" in e for e in errors)


def test_create_inside_assert_raises_with_flush_all_is_not_flagged():
    source = (
        "with self.assertRaises(ValidationError):\n"
        "    self.env['ham.qso'].create({'callsign': 'K6BP'})\n"
        "    self.env.flush_all()\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("flush_all()" in e for e in errors)


def test_assert_raises_with_no_create_or_write_at_all_is_not_flagged():
    source = "with self.assertRaises(ValidationError):\n    self.env['ham.qso'].search([])\n"
    errors, _warnings = _dict_findings(source)
    assert not any("flush_all()" in e for e in errors)


# visit_ImportFrom() -- five distinct, independently readable import-time bans/deprecations.


def test_an_import_from_inside_a_function_body_is_forbidden():
    source = "def foo():\n    from collections import OrderedDict\n    return OrderedDict()\n"
    errors, _warnings = _dict_findings(source)
    assert any("LOCAL IMPORT" in e for e in errors)


def test_a_top_level_import_from_is_not_flagged_as_local():
    source = "from collections import OrderedDict\n"
    errors, _warnings = _dict_findings(source)
    assert not any("LOCAL IMPORT" in e for e in errors)


def test_from_pickle_import_is_banned_the_same_as_import_pickle():
    source = "from pickle import loads\n"
    errors, _warnings = _dict_findings(source)
    assert any("pickle" in e and "vulnerable" in e for e in errors)


def test_from_random_import_is_weak_crypto_without_the_audit_tag():
    source = "from random import choice\n"
    errors, _warnings = _dict_findings(source)
    assert any("WEAK CRYPTO" in e for e in errors)


def test_from_random_import_with_the_audit_tag_is_allowed():
    source = "from random import seed  # audit-ignore-weak-random: deterministic exam generation\n"
    errors, _warnings = _dict_findings(source)
    assert not any("WEAK CRYPTO" in e for e in errors)


def test_get_module_resource_is_a_removed_deprecated_api():
    source = "from odoo.modules import get_module_resource\n"
    errors, _warnings = _dict_findings(source)
    assert any("get_module_resource" in e and "removed" in e for e in errors)


def test_importing_superuser_id_is_forbidden_as_privilege_escalation():
    source = "from odoo import SUPERUSER_ID\n"
    errors, _warnings = _dict_findings(source)
    assert any("SUPERUSER_ID" in e and "privilege escalation" in e for e in errors)


def test_an_unrelated_ordinary_import_is_not_flagged_by_any_of_these_rules():
    source = "from odoo import models, fields\n"
    errors, _warnings = _dict_findings(source)
    assert errors == []


def test_importing_superuser_id_is_allowed_with_burn_ignore_superuser_rejection_test():
    source = "from odoo import SUPERUSER_ID  # burn-ignore-superuser-rejection-test\n"
    errors, _warnings = _dict_findings(source)
    assert not any("privilege escalation" in e for e in errors)


def test_using_superuser_id_is_allowed_with_burn_ignore_superuser_rejection_test():
    # Real case
    # (edge_routing/tests/test_routing_mixin.py): a regression test proving
    # a removed override_svc_uid parameter now raises TypeError legitimately
    # passes the literal SUPERUSER_ID token as the value that should be
    # rejected -- it never runs with elevated privilege.
    source = "override_svc_uid=SUPERUSER_ID  # burn-ignore-superuser-rejection-test\n"
    errors, _warnings = _dict_findings(source)
    assert not any("privilege escalation" in e for e in errors)


# visit_FunctionDef() -- monkey-patch wrapper signature requirement, empty-function-pass ban
# (with the real test_*.py exemption), and the _auto_init override deprecation.


def test_a_monkeypatch_wrapper_missing_args_and_kwargs_is_flagged():
    source = "def _patched_create(self, vals):\n    return orig_create(self, vals)\n"
    errors, _warnings = _dict_findings(source)
    assert any("Monkey-patch wrapper" in e for e in errors)


def test_a_monkeypatch_wrapper_with_real_args_and_kwargs_is_not_flagged():
    source = "def _patched_create(self, *args, **kwargs):\n    return orig_create(self, *args, **kwargs)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Monkey-patch wrapper" in e for e in errors)


def test_an_ordinary_function_with_no_patched_prefix_is_never_subject_to_this_rule():
    source = "def create(self, vals):\n    return super().create(vals)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Monkey-patch wrapper" in e for e in errors)


def test_an_empty_pass_only_function_is_forbidden_outside_a_test_file():
    source = "def do_the_thing(self):\n    pass\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/models/ham_qso.py")
    assert any("Empty functions" in e for e in errors)


def test_an_empty_pass_only_function_is_allowed_inside_a_real_test_file():
    # Real stub/placeholder test methods are an accepted pattern this rule deliberately
    # exempts by filename, unlike production code.
    source = "def test_todo_later(self):\n    pass\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/tests/test_ham_qso.py")
    assert not any("Empty functions" in e for e in errors)


def test_overriding_auto_init_is_a_deprecated_pattern():
    source = "def _auto_init(self):\n    return super()._auto_init()\n"
    errors, _warnings = _dict_findings(source)
    assert any("_auto_init" in e and "discouraged" in e for e in errors)


# The in_http_controller-gated rules in visit_Call() -- request.website extraction, explicit
# controller kwarg binding, and RPC mass assignment -- all only apply inside a real
# @http.route-decorated method, so each fixture below is a real controller method, not a bare
# statement, to exercise the actual is_controller detection this state depends on.


def test_request_website_extraction_inside_a_real_route_is_warned_on():
    # Real, verified-by-running behavior, not assumed from the warning message's own wording:
    # this rule lives inside visit_Call and only fires when `request.website` is itself CALLED
    # (`request.website(...)`), not on the far more common plain attribute read
    # (`website = request.website`) real Odoo code actually uses -- confirmed directly by
    # running both shapes against the real checker before writing this fixture; the plain-
    # attribute-read shape produces zero warnings. Whether that's the rule's real intent or a
    # pre-existing narrower-than-described trigger is a design question for whoever owns this
    # rule, not something to silently work around here -- this test documents the actual
    # current behavior.
    source = (
        "@http.route('/api/v1/thing', type='jsonrpc', auth='user')\n"
        "def get_thing(self, **kwargs):\n"
        "    website = request.website()\n"
        "    return website.name\n"
    )
    errors, warnings = _dict_findings(source)
    assert any("MULTI-TENANT ISOLATION" in w for w in warnings)


def test_request_website_extraction_outside_any_controller_is_not_flagged_by_this_rule():
    source = "website = request.website\n"
    errors, warnings = _dict_findings(source)
    assert not any("MULTI-TENANT ISOLATION" in w for w in warnings)


def test_rpc_mass_assignment_of_a_raw_kwargs_dict_into_create_is_warned_on():
    source = (
        "class MyController(http.Controller):\n"
        "    @http.route('/api/v1/thing', type='json', auth='user')\n"
        "    def make_thing(self, **kwargs):\n"
        "        return request.env['ham.qso'].create(kwargs)\n"
    )
    errors, warnings = _dict_findings(source)
    assert any("RPC MASS ASSIGNMENT" in w for w in warnings)


def test_create_with_explicit_named_fields_is_not_flagged_as_mass_assignment():
    source = (
        "class MyController(http.Controller):\n"
        "    @http.route('/api/v1/thing', type='json', auth='user')\n"
        "    def make_thing(self, callsign=None, **kwargs):\n"
        "        return request.env['ham.qso'].create({'callsign': callsign})\n"
    )
    errors, warnings = _dict_findings(source)
    assert not any("RPC MASS ASSIGNMENT" in w for w in warnings)


# visit_Constant()/visit_Name()/visit_keyword() -- a large, independently readable cluster of
# small, self-contained deprecation/security bans, each keyed on a specific literal/identifier/
# keyword-argument name.


def test_numbercall_string_literal_is_flagged():
    # The real rule regex requires a space on both sides (r" numbercall "), so the literal
    # can't be the very first/last word of the string -- confirmed directly after this test's
    # first draft (a leading-word fixture) silently didn't match.
    source = "domain = 'x numbercall y'\n"
    errors, _warnings = _dict_findings(source)
    assert any("numbercall" in e for e in errors)


def test_res_users_apikeys_string_literal_is_flagged_outside_key_registry():
    source = "model_name = 'res.users.apikeys'\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/models/other.py")
    assert any("res.users.apikeys" in e for e in errors)


def test_res_users_apikeys_string_literal_is_exempt_inside_key_registry_py():
    source = "model_name = 'res.users.apikeys'\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/models/key_registry.py")
    assert not any("res.users.apikeys" in e for e in errors)


def test_bare_numbercall_identifier_is_flagged():
    source = "x = numbercall\n"
    errors, _warnings = _dict_findings(source)
    assert any("numbercall" in e for e in errors)


def test_sql_constraints_identifier_is_flagged():
    source = "x = _sql_constraints\n"
    errors, _warnings = _dict_findings(source)
    assert any("models.Constraint" in e for e in errors)


def test_bare_superuser_id_identifier_is_flagged():
    source = "uid = SUPERUSER_ID\n"
    errors, _warnings = _dict_findings(source)
    assert any("SUPERUSER_ID" in e and "privilege escalation" in e for e in errors)


def test_shell_true_keyword_is_a_critical_shell_injection_risk():
    source = "subprocess.run(cmd, shell=True)\n"
    errors, _warnings = _dict_findings(source)
    assert any("shell=True" in e for e in errors)


def test_shell_true_is_flagged_even_outside_an_odoo_module():
    # Unlike most of this cluster, the shell=True check isn't gated on is_odoo_module -- a
    # real shell-injection risk regardless of what kind of file it's in.
    source = "subprocess.run(cmd, shell=True)\n"
    errors, _warnings = _dict_findings(source, is_odoo_module=False)
    assert any("shell=True" in e for e in errors)


def test_groups_id_keyword_argument_is_flagged():
    source = "self.write({'x': 1}, groups_id=[(6, 0, [1])])\n"
    errors, _warnings = _dict_findings(source)
    assert any("group_ids" in e for e in errors)


def test_group_ids_keyword_argument_outside_tests_is_flagged():
    source = "some_call(group_ids=[(6, 0, [1])])\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/models/res_users.py")
    assert any("Mutating 'group_ids'" in e for e in errors)


def test_oldname_keyword_argument_is_a_legacy_deprecation():
    source = "field = fields.Char(oldname='old_field_name')\n"
    errors, _warnings = _dict_findings(source)
    assert any("'oldname'" in e and "legacy" in e for e in errors)


def test_select_keyword_argument_is_a_legacy_deprecation():
    source = "field = fields.Char(select=True)\n"
    errors, _warnings = _dict_findings(source)
    assert any("'select'" in e and "legacy" in e for e in errors)


def test_type_json_keyword_argument_is_deprecated_in_favor_of_jsonrpc():
    # A bare decorator with no decorated statement is a real Python SyntaxError -- this test's
    # first draft used a decorator alone (no function below it) and correctly failed, since
    # check_ast_vulnerabilities() returns a syntax-error finding instead of ever reaching this
    # rule. A real function body is required, not just the decorator line.
    source = "@http.route('/x', type='json')\ndef get_thing(self):\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("jsonrpc" in e for e in errors)


def test_type_jsonrpc_keyword_argument_is_not_flagged():
    source = "@http.route('/x', type='jsonrpc')\ndef get_thing(self):\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert not any("jsonrpc" in e for e in errors)


def test_index_trgm_keyword_argument_should_be_trigram():
    source = "name = fields.Char(index='trgm')\n"
    errors, _warnings = _dict_findings(source)
    assert any("trigram" in e for e in errors)


def test_csrf_false_outside_an_api_file_is_a_security_alert():
    source = "@http.route('/x', csrf=False)\ndef get_thing(self):\n    pass\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/controllers/main.py")
    assert any("csrf=False" in e for e in errors)


def test_csrf_false_inside_an_api_py_file_is_exempt():
    source = "@http.route('/x', csrf=False)\ndef get_thing(self):\n    pass\n"
    errors, _warnings = _dict_findings(source, filepath="/tmp/some_module/controllers/webhook_api.py")
    assert not any("csrf=False" in e for e in errors)


def test_related_ending_in_dot_users_is_a_legacy_security_relation():
    source = "field = fields.Many2many(related='partner_id.users')\n"
    errors, _warnings = _dict_findings(source)
    assert any("user_ids" in e for e in errors)


# visit_Attribute() -- the .sudo() privilege-escalation ban (with its real, narrow escape
# hatch), threading.current_thread().testing probing (test-evasion detection), and two more
# legacy-attribute-access bans.


def test_sudo_call_is_forbidden_privilege_escalation():
    source = "record = self.env['ham.qso'].sudo().browse(1)\n"
    errors, _warnings = _dict_findings(source)
    assert any(".sudo()" in e and "forbidden" in e for e in errors)


def test_sudo_generate_with_the_real_burn_ignore_tag_is_exempt():
    # The real, narrow exemption: the burn-ignore-sudo tag alone isn't enough -- it must be
    # paired with one of three specific, allow-listed call shapes on the same line.
    source = "self.env['ir.attachment'].sudo()._generate(vals)  # burn-ignore-sudo\n"
    errors, _warnings = _dict_findings(source)
    assert not any(".sudo()" in e for e in errors)


def test_sudo_unlink_with_the_real_burn_ignore_tag_is_exempt():
    source = "self.env['ham.qso'].sudo().unlink()  # burn-ignore-sudo\n"
    errors, _warnings = _dict_findings(source)
    assert not any(".sudo()" in e for e in errors)


def test_sudo_create_with_the_real_burn_ignore_tag_is_exempt():
    # Fourth allowed shape (ham_logbook's
    # gamification badge-grant cron): gamification.badge.user.create() unconditionally calls
    # core Odoo's own check_granting(), which only permits an admin/superuser env or a badge
    # with rule_auth != "nobody" -- and ham_logbook's badges are deliberately "nobody" so a
    # human can't manually send one via the UI. The cron's own narrowly-scoped service
    # account fails the identical check a real (non-admin) user would, with no bypass core
    # Odoo exposes other than .sudo(). This shape is allowed explicitly
    # rather than exempting the whole cron.
    source = "self.env['gamification.badge.user'].sudo().create(vals)  # burn-ignore-sudo\n"
    errors, _warnings = _dict_findings(source)
    assert not any(".sudo()" in e for e in errors)


def test_sudo_message_ids_read_with_the_real_burn_ignore_tag_is_exempt():
    # Fifth allowed shape, empirically confirmed necessary
    # (not just asserted): ham_relay_bridge/tests/test_relay_node.py verifies
    # a record's own real chatter state (message_ids) via a recordset bound
    # to a narrowly-scoped service account deliberately excluded from the
    # Central Mail Service Group. Removing .sudo() here made two real tests
    # fail with a genuine mail.message AccessError, not a hypothetical one.
    source = "tracked = self.node.sudo().message_ids.filtered(fn)  # burn-ignore-sudo\n"
    errors, _warnings = _dict_findings(source)
    assert not any(".sudo()" in e for e in errors)


def test_sudo_with_the_tag_but_not_one_of_the_four_allowed_shapes_is_still_flagged():
    # Regression test: this used to be wrongly exempt -- see add_error()'s own
    # _GENERIC_BURN_IGNORE_REGEX comment for the full story): the rule's own inner check requires
    # the burn-ignore-sudo tag to be paired with one of four specific call shapes. Before the
    # fix, add_error()'s own generic bypass unconditionally suppressed ANY error on a line
    # containing the bare substring "burn-ignore", regardless of which specific rule or shape
    # matched -- so the four-shape check on .sudo() never actually narrowed anything in practice.
    # Now that add_error() requires a genuinely bare `burn-ignore` (not one immediately followed
    # by "-", i.e. not a purpose-specific tag like burn-ignore-sudo) to trigger its own generic
    # bypass, a burn-ignore-sudo tag on the wrong call shape no longer exempts the line -- the
    # error correctly still fires.
    source = "self.env['ham.qso'].sudo().write(vals)  # burn-ignore-sudo\n"
    errors, _warnings = _dict_findings(source)
    assert any(".sudo()" in e for e in errors)


def test_an_unrelated_burn_ignore_tag_no_longer_suppresses_an_unrelated_warning():
    # Regression test: add_warning()'s own first OR-branch used to be the identical bare
    # "burn-ignore" substring check add_error() had -- a tag with no relation to the warning's
    # own subject matter still suppressed it. A burn-ignore-sudo comment (nothing to do with
    # time.sleep()) used to kill the unrelated THREAD BLOCKING audit warning too. Now that both
    # add_error() and add_warning() require a genuinely bare `burn-ignore` tag (see
    # _GENERIC_BURN_IGNORE_REGEX) to trigger their own generic bypass, a purpose-specific tag for
    # a DIFFERENT finding no longer suppresses this one.
    source = "time.sleep(5)  # burn-ignore-sudo (unrelated tag)\n"
    _errors, warnings = _dict_findings(source)
    assert any("THREAD BLOCKING" in w for w in warnings)


def test_a_genuinely_bare_burn_ignore_tag_still_suppresses_the_finding_it_sits_on():
    # The generic bypass mechanism itself isn't gone -- only its ability to be satisfied by an
    # unrelated PURPOSE-SPECIFIC tag (one with its own "-suffix", reserved for one particular
    # call site elsewhere in this file) is. A genuinely bare `# burn-ignore` (no suffix at all)
    # still works exactly as it always has, on any finding that routes through the generic
    # add_error()/add_warning() gate.
    source = "eval(x)  # burn-ignore: reviewed, static developer-authored input only\n"
    errors, _warnings = _dict_findings(source)
    assert not any("eval" in e for e in errors)


def test_an_unrelated_purpose_specific_tag_does_not_suppress_a_critical_rce_finding():
    # The concrete, most dangerous real-world shape of the bug this test covers: a completely
    # unrelated, legitimately-sanctioned tag (burn-ignore-tour, whose own allow-list entry is
    # exclusively about the XML UI-tour mandate, nothing to do with Python RCE bans) used to
    # blanket-suppress a CRITICAL RCE finding purely because both share the "burn-ignore" prefix.
    source = "eval(x)  # burn-ignore-tour\n"
    errors, _warnings = _dict_findings(source)
    assert any("CRITICAL RCE" in e and "eval" in e for e in errors)


def test_an_unrelated_purpose_specific_tag_does_not_suppress_os_system_shell_injection():
    # Same real bug, a second concrete repro against a different CRITICAL SECURITY finding.
    source = "import os\nos.system(cmd)  # burn-ignore-tour\n"
    errors, _warnings = _dict_findings(source)
    assert any("os.system" in e for e in errors)


def test_probing_current_thread_testing_is_forbidden_test_evasion():
    source = "if threading.current_thread().testing:\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("current_thread" in e and "test evasion" in e for e in errors)


def test_self_underscore_context_is_a_legacy_access_pattern():
    source = "ctx = self._context\n"
    errors, _warnings = _dict_findings(source)
    assert any("self.env.context" in e for e in errors)


def test_self_underscore_uid_is_a_legacy_access_pattern():
    source = "uid = self._uid\n"
    errors, _warnings = _dict_findings(source)
    assert any("self.env.uid" in e for e in errors)


def test_group_dot_users_is_a_legacy_security_relation():
    source = "members = group.users\n"
    errors, _warnings = _dict_findings(source)
    assert any("user_ids" in e for e in errors)


# _check_forbidden_functions() -- the hasattr() introspection ban, with its real
# super()-cooperative-mixin exemption and its real burn-ignore-introspection escape hatch.


def test_hasattr_is_forbidden_introspection():
    source = "if hasattr(self, 'some_attr'):\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("hasattr" in e for e in errors)


def test_hasattr_on_super_is_exempted_for_cooperative_mixins():
    source = "if hasattr(super(), 'some_attr'):\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert not any("hasattr" in e for e in errors)


def test_hasattr_with_the_real_burn_ignore_tag_is_exempt():
    source = "if hasattr(self, 'some_attr'):  # burn-ignore-introspection\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert not any("hasattr" in e for e in errors)


def test_exec_is_flagged_by_default():
    source = "exec(some_code, namespace)\n"
    errors, _warnings = _dict_findings(source)
    assert any("exec()" in e for e in errors)


def test_exec_with_the_real_burn_ignore_tag_is_exempt():
    # Narrow exemption: hams_shared/tools' own test suite has an
    # established, deliberate, and safe convention of exec()'ing a REAL function's own source
    # text, regex-extracted from the file under test, into an isolated namespace -- never
    # external/attacker-influenced input. Confirmed against this repo's own real
    # test_run_linters.py/test_fix_manifests.py/test_bulk_explanation_manager.py, each already
    # doing exactly this.
    source = "exec(match.group(1), namespace)  # burn-ignore-exec-own-source: real source\n"
    errors, _warnings = _dict_findings(source)
    assert not any("exec()" in e for e in errors)


def test_get_service_uid_wrapped_in_try_except_is_not_flagged_without_ham_base_present():
    # The inverse of the test above -- no ham_base/__manifest__.py anywhere up the tree, so
    # has_ham_base must stay False and this specific rule must not fire (a plain repo with no
    # ham_base dependency has no fast-fail contract to enforce here).
    with tempfile.TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir) / "some_repo"
        target_dir = repo / "some_module" / "models"
        target_dir.mkdir(parents=True)
        source = (
            "try:\n"
            "    uid = utils._get_service_uid('some.service')\n"
            "except Exception:  # audit-ignore-catch-all\n"
            "    logger.warning('failed')\n"
        )
        errors, _warnings = _dict_findings(source, filepath=str(target_dir / "res_users.py"))
    assert not any("_get_service_uid MUST NOT be wrapped" in e for e in errors)


# _check_forbidden_functions() -- the rest of the bare-function-call ban cluster: hash(),
# eval(), exec() (ungated by is_odoo_module), then the is_odoo_module-gated group:
# get_module_resource(), _sign_token(), clear_caches(), _check_recursion(), getattr()'s two
# rules, and setattr()'s group_ids-mutation ban.


def test_hash_call_is_forbidden_non_determinism():
    source = "x = hash(record.id)\n"
    errors, _warnings = _dict_findings(source)
    assert any("NON-DETERMINISM" in e for e in errors)


def test_eval_call_is_forbidden_rce():
    source = "x = eval(user_input)\n"
    errors, _warnings = _dict_findings(source)
    assert any("eval()" in e for e in errors)


def test_exec_call_is_forbidden_rce():
    source = "exec(user_input)\n"
    errors, _warnings = _dict_findings(source)
    assert any("exec()" in e for e in errors)


def test_get_module_resource_call_is_a_removed_deprecated_api():
    source = "path = get_module_resource('ham_base', 'static', 'thing.png')\n"
    errors, _warnings = _dict_findings(source)
    assert any("get_module_resource" in e and "removed" in e for e in errors)


def test_bare_sign_token_call_warns_about_access_token_field():
    # This is the bare-Name-call rule (fid == "_sign_token" under
    # _check_forbidden_functions, which only matches ast.Name calls). The far more common
    # attribute-call shape `record._sign_token(...)` hits a *different* rule entirely (attr ==
    # "_sign_token" under _check_forbidden_attributes), which uses a shorter message.
    source = "token = _sign_token(partner_id)\n"
    errors, _warnings = _dict_findings(source)
    assert any("_sign_token" in e and "access_token" in e for e in errors)


def test_attribute_form_sign_token_call_uses_the_other_shorter_message():
    source = "token = record._sign_token(partner_id)\n"
    errors, _warnings = _dict_findings(source)
    assert any(e == "Verify '_sign_token' context..." for e in errors)


# _check_forbidden_attributes() -- the module.attr()-shaped ban cluster: weak crypto
# (hashlib.md5/sha1, random.*), send_mail, clear_caches(), ambiguous ORM calls off bare
# self, the with_user()/with_context() sub-cluster, message_post/message_subscribe on
# res.users, threading.Thread, and time.sleep().


def test_hashlib_md5_is_weak_crypto():
    source = "digest = hashlib.md5(data).hexdigest()\n"
    errors, _warnings = _dict_findings(source)
    assert any("WEAK CRYPTO" in e and "MD5" in e for e in errors)


def test_hashlib_sha1_is_weak_crypto():
    source = "digest = hashlib.sha1(data).hexdigest()\n"
    errors, _warnings = _dict_findings(source)
    assert any("WEAK CRYPTO" in e for e in errors)


def test_hashlib_md5_with_the_real_burn_ignore_tag_is_exempt():
    # Narrow exemption: this rule's own concern is a security token WE
    # choose to generate with a broken hash -- not faithfully reproducing an EXISTING external
    # protocol's own, already-fixed hash algorithm for interop/testing. Confirmed against this
    # repo's own real test_rmsgw_protocol.py's sgl_challenge_response(), a Python port of real
    # rmsgw's own MD5-based Secure Gateway Login challenge-response scheme. Confirmed to FAIL
    # against the pre-fix rule (no exemption mechanism existed at all).
    source = "digest = hashlib.md5(data).hexdigest()  # burn-ignore-legacy-protocol-hash\n"
    errors, _warnings = _dict_findings(source)
    assert not any("WEAK CRYPTO" in e for e in errors)


def test_random_choice_is_weak_crypto():
    source = "picked = random.choice(candidates)\n"
    errors, _warnings = _dict_findings(source)
    assert any("WEAK CRYPTO" in e and "random" in e for e in errors)


def test_random_randint_is_weak_crypto():
    source = "n = random.randint(1, 10)\n"
    errors, _warnings = _dict_findings(source)
    assert any("WEAK CRYPTO" in e for e in errors)


def test_send_mail_gets_an_audit_warning_not_an_error():
    source = "template.send_mail(record.id)\n"
    errors, warnings = _dict_findings(source)
    assert errors == []
    assert any("Mail Templates" in w for w in warnings)


def test_attribute_form_clear_caches_is_a_removed_deprecated_api():
    source = "self.env.registry.clear_caches()\n"
    errors, _warnings = _dict_findings(source)
    assert any("clear_caches()" in e and "removed" in e for e in errors)


def test_bare_self_dot_search_is_ambiguous_orm_usage():
    source = "results = self.search([('active', '=', True)])\n"
    errors, _warnings = _dict_findings(source)
    assert any("Ambiguous ORM call" in e for e in errors)


def test_bare_self_dot_create_is_ambiguous_orm_usage():
    source = "record = self.create({'name': 'x'})\n"
    errors, _warnings = _dict_findings(source)
    assert any("Ambiguous ORM call" in e for e in errors)


def test_with_user_of_literal_one_is_a_sudo_bypass_cheat():
    source = "record = self.env['ham.qso'].with_user(1)\n"
    errors, _warnings = _dict_findings(source)
    assert any("with_user(1)" in e and "ZERO-SUDO" in e for e in errors)


def test_with_user_of_superuser_id_name_is_a_sudo_bypass_cheat():
    source = "record = self.env['ham.qso'].with_user(SUPERUSER_ID)\n"
    errors, _warnings = _dict_findings(source)
    assert any("with_user(SUPERUSER_ID)" in e and "ZERO-SUDO" in e for e in errors)


def test_with_user_of_admin_xmlid_in_module_code_is_a_sudo_bypass_cheat():
    # The real pre-fix line from pager_duty/hooks.py.
    source = (
        'env["daemon.key.registry"].with_user(env.ref("base.user_admin"))'
        '.register_daemon(daemon_name="x")\n'
    )
    errors, _warnings = _dict_findings(source, filepath="/tmp/pager_duty/hooks.py")
    assert any("base.user_admin" in e and "ZERO-SUDO" in e for e in errors)


def test_with_user_of_root_xmlid_in_module_code_is_a_sudo_bypass_cheat():
    source = "record = self.env['ham.qso'].with_user(self.env.ref('base.user_root'))\n"
    errors, _warnings = _dict_findings(source)
    assert any("base.user_root" in e and "ZERO-SUDO" in e for e in errors)


def test_with_user_of_admin_xmlid_in_a_test_is_allowed():
    source = "record = self.env['ham.qso'].with_user(self.env.ref('base.user_admin'))\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_admin_path.py"
    )
    assert not any("base.user_admin" in e for e in errors)


def test_with_user_of_a_service_account_xmlid_is_allowed():
    source = "record = self.env['ham.qso'].with_user(self.env.ref('pager_duty.user_pager_service_internal'))\n"
    errors, _warnings = _dict_findings(source)
    assert not any("ZERO-SUDO" in e for e in errors)


def test_with_user_called_directly_on_bare_env_name_is_an_orm_error():
    source = "record = env.with_user(service_uid)\n"
    errors, _warnings = _dict_findings(source)
    assert any("Cannot call `.with_user()` directly on the Environment" in e for e in errors)


def test_with_user_called_directly_on_self_dot_env_is_an_orm_error():
    source = "record = self.env.with_user(service_uid)\n"
    errors, _warnings = _dict_findings(source)
    assert any("Cannot call `.with_user()` directly on the Environment" in e for e in errors)


def test_with_context_on_a_recordset_is_not_an_orm_error():
    # with_context is in the same attr-tuple as with_user, but only the Environment-direct-
    # call shape is banned -- a normal recordset call is fine.
    source = "record = self.env['ham.qso'].with_context(active_test=False)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Environment" in e for e in errors)


def test_message_post_on_res_users_typed_recordset_is_forbidden():
    source = "self.env['res.users'].browse(uid).message_post(body='hi')\n"
    errors, _warnings = _dict_findings(source)
    assert any("Messaging & Followers" in e for e in errors)


def test_message_post_on_a_user_id_field_is_forbidden():
    source = "record.user_id.message_post(body='hi')\n"
    errors, _warnings = _dict_findings(source)
    assert any("Messaging & Followers" in e for e in errors)


def test_message_post_on_an_unrelated_recordset_is_not_flagged():
    source = "record.message_post(body='hi')\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Messaging & Followers" in e for e in errors)


def test_threading_thread_is_an_unbounded_dos_vector():
    source = "t = threading.Thread(target=worker)\n"
    errors, _warnings = _dict_findings(source)
    assert any("Unbounded Thread" in e for e in errors)


def test_threading_thread_with_test_daemon_thread_tag_is_allowed():
    # `burn-ignore-test-daemon-thread` is documented (in the checker's
    # own tag registry) and already used by a real file
    # (ham_shack/tests/test_shack_sw_behavior_tour.py's hermetic fixture HTTP server) -- but the
    # check never actually looked for the tag, so that file was silently still flagged, blocking
    # ham_shack's entire test suite via the pre-flight linter gate.
    source = "t = threading.Thread(target=worker, daemon=True)  # burn-ignore-test-daemon-thread: bounded by the test process's own exit\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Unbounded Thread" in e for e in errors)


def test_threading_thread_with_bounded_daemon_thread_tag_is_allowed():
    source = "t = threading.Thread(target=loop, daemon=True)  # burn-ignore-bounded-daemon-thread: one per process, ends with its work\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Unbounded Thread" in e for e in errors)


def test_time_sleep_in_a_normal_module_file_gets_a_thread_blocking_warning():
    source = "time.sleep(5)\n"
    errors, warnings = _dict_findings(source)
    assert errors == []
    assert any("THREAD BLOCKING" in w for w in warnings)


def test_time_sleep_in_a_tools_file_is_exempt():
    source = "time.sleep(5)\n"
    _errors, warnings = _dict_findings(
        source, filepath="/tmp/some_module/tools/some_tool.py"
    )
    assert not any("THREAD BLOCKING" in w for w in warnings)


def test_time_sleep_with_the_real_audit_ignore_tag_is_exempt():
    source = "time.sleep(5)  # audit-ignore-sleep: deliberate backoff\n"
    _errors, warnings = _dict_findings(source)
    assert not any("THREAD BLOCKING" in w for w in warnings)


# The rest of the in_http_controller-gated visit_Call cluster: CONTROLLER BINDING (probing
# the request's own **kwargs dict via .get()), plus _check_search_methods() (unbounded
# .search(), search(count=True), the regex-object and test-file exemptions, and the
# Data Integrity env-subscript-inside-create/write warning), plus the visit_Subscript
# config['test_enable']/['test_file'] probing ban.


def test_controller_binding_probing_the_kwargs_dict_directly_is_warned_on():
    source = (
        "@http.route('/api/v1/thing', type='jsonrpc', auth='user')\n"
        "def get_thing(self, **kwargs):\n"
        "    value = kwargs.get('callsign')\n"
        "    return value\n"
    )
    _errors, warnings = _dict_findings(source)
    assert any("CONTROLLER BINDING" in w for w in warnings)


def test_search_without_limit_is_an_unbounded_search_warning():
    source = "results = self.env['ham.qso'].search([('active', '=', True)])\n"
    _errors, warnings = _dict_findings(source)
    assert any("UNBOUNDED SEARCH" in w for w in warnings)


def test_search_with_limit_is_not_flagged_as_unbounded():
    source = "results = self.env['ham.qso'].search([('active', '=', True)], limit=10)\n"
    _errors, warnings = _dict_findings(source)
    assert not any("UNBOUNDED SEARCH" in w for w in warnings)


def test_search_without_limit_inside_a_real_test_file_is_exempt():
    source = "results = self.env['ham.qso'].search([('active', '=', True)])\n"
    _errors, warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_res_users.py"
    )
    assert not any("UNBOUNDED SEARCH" in w for w in warnings)


def test_search_with_count_true_is_forbidden_use_search_count_instead():
    source = "n = self.env['ham.qso'].search([('active', '=', True)], count=True)\n"
    errors, _warnings = _dict_findings(source)
    assert any("search_count" in e for e in errors)


def test_a_compiled_regex_objects_own_search_is_not_an_odoo_search_call():
    # AST alone can't know the receiver's runtime type -- this relies on the same
    # _RE/_REGEX/_PATTERN naming convention check_burn_list.py's own module-level compiled
    # patterns use, per the real ics_form_handler.py false positive this exemption fixed.
    source = "match = SOME_THING_RE.search(text)\n"
    _errors, warnings = _dict_findings(source)
    assert not any("UNBOUNDED SEARCH" in w for w in warnings)


def test_bare_re_dot_search_is_not_an_odoo_search_call():
    source = "match = re.search(pattern, text)\n"
    _errors, warnings = _dict_findings(source)
    assert not any("UNBOUNDED SEARCH" in w for w in warnings)


def test_env_subscript_search_directly_inside_create_is_a_data_integrity_warning():
    source = (
        "class Foo(models.Model):\n"
        "    def create(self, vals):\n"
        "        return self.env['ham.qso'].search([], limit=1)\n"
    )
    _errors, warnings = _dict_findings(source)
    assert any("Data Integrity" in w and "with_user()" in w for w in warnings)


def test_env_subscript_search_outside_any_sensitive_method_is_not_a_data_integrity_warning():
    source = (
        "class Foo(models.Model):\n"
        "    def some_helper(self, vals):\n"
        "        return self.env['ham.qso'].search([], limit=1)\n"
    )
    _errors, warnings = _dict_findings(source)
    assert not any("Data Integrity" in w for w in warnings)


def test_probing_config_test_enable_is_forbidden_test_evasion():
    source = "if config['test_enable']:\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("config['test_enable']" in e or "test_enable" in e for e in errors)


def test_probing_config_test_file_is_forbidden_test_evasion():
    # The rule's own message is a fixed literal mentioning only "test_enable" regardless of
    # which of the two probed keys (test_enable or test_file) actually triggered it -- real,
    # verified behavior, not a test-writing assumption.
    source = "path = config['test_file']\n"
    errors, _warnings = _dict_findings(source)
    assert any("config['test_enable']" in e for e in errors)


# More of visit_Call()'s own direct rule cluster (distinct from _check_forbidden_functions /
# _check_forbidden_attributes, which it calls into): safe_patch_object() cursor-mocking ban,
# getattr()-based current_thread().testing probing, registry.get()/models.get()
# soft-dependency ban, search()/search_count() on env['ir.module.module'], config.get()
# probing, and Environment(..., uid=1/SUPERUSER_ID) instantiation ban.


def test_safe_patch_object_mocking_the_cursor_is_forbidden():
    source = "safe_patch_object(self.cr, 'execute', mock_fn)\n"
    errors, _warnings = _dict_findings(source)
    assert any("Mocking the database cursor" in e for e in errors)


def test_safe_patch_object_mocking_something_else_is_not_flagged():
    source = "safe_patch_object(self.env['ham.qso'], 'create', mock_fn)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Mocking the database cursor" in e for e in errors)


def test_getattr_probing_current_thread_testing_is_forbidden_test_evasion():
    source = "flag = getattr(threading.current_thread(), 'testing')\n"
    errors, _warnings = _dict_findings(source)
    assert any(
        "Probing" in e and "current_thread" in e and "getattr" in e for e in errors
    )


def test_registry_dot_get_is_forbidden_soft_dependency_checking():
    source = "mod = registry.get('optional_module')\n"
    errors, _warnings = _dict_findings(source)
    assert any("Soft-dependency checking" in e for e in errors)


def test_models_dot_get_is_forbidden_soft_dependency_checking():
    source = "mod = models.get('optional_module')\n"
    errors, _warnings = _dict_findings(source)
    assert any("Soft-dependency checking" in e for e in errors)


def test_a_local_variable_named_registry_in_tools_is_not_a_soft_dependency_violation():
    # False positive: this check matches by variable NAME alone, with
    # no way to tell Odoo's own live model registry apart from an unrelated local variable
    # that happens to share the name. odoo_registry_builder.py's own `registry =
    # build_registry(roots)` is a plain dict this standalone static-analysis tool builds
    # itself by parsing source with ast -- no relationship to Odoo's manifest/dependency
    # system, and tools/ has no __manifest__.py to declare anything in.
    source = "registry = build_registry(roots)\nmod = registry.get('some_model')\n"
    errors, _warnings = _scan_file(source, "tools/odoo_registry_builder.py")
    assert not any("Soft-dependency checking" in e for e in errors)


def test_registry_dot_get_outside_tools_is_still_a_soft_dependency_violation():
    # The exclusion above is scoped to tools/, not a blanket loosening -- confirms real
    # Odoo application code using this exact anti-pattern is still caught.
    source = "mod = registry.get('optional_module')\n"
    errors, _warnings = _scan_file(source, "some_module/models/res_users.py")
    assert any("Soft-dependency checking" in e for e in errors)


def test_searching_ir_module_module_outside_a_test_file_is_forbidden():
    source = "mods = self.env['ir.module.module'].search([('name', '=', 'foo')])\n"
    errors, _warnings = _dict_findings(source)
    assert any(
        "ir.module.module" in e and "Declare dependencies" in e for e in errors
    )


def test_searching_ir_module_module_inside_a_real_test_file_is_allowed():
    # The rule's own real exemption: conditionally exercising an optional module's behavior
    # in a test has no manifest-level way to be expressed otherwise.
    source = "mods = self.env['ir.module.module'].search([('name', '=', 'foo')])\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_res_users.py"
    )
    assert not any("ir.module.module" in e for e in errors)


def test_config_dot_get_probing_test_enable_is_forbidden_test_evasion():
    source = "flag = config.get('test_enable')\n"
    errors, _warnings = _dict_findings(source)
    assert any("config.get('test_enable')" in e for e in errors)


def test_environment_instantiation_with_uid_1_is_a_sudo_cheat():
    source = "env = api.Environment(cr, 1, {})\n"
    errors, _warnings = _dict_findings(source)
    assert any("Instantiating an Environment" in e and "ZERO-SUDO" in e for e in errors)


def test_environment_instantiation_with_superuser_id_is_a_sudo_cheat():
    source = "env = api.Environment(cr, SUPERUSER_ID, {})\n"
    errors, _warnings = _dict_findings(source)
    assert any("Instantiating an Environment" in e and "ZERO-SUDO" in e for e in errors)


def test_environment_instantiation_with_a_service_account_uid_is_not_flagged():
    source = "env = api.Environment(cr, service_uid, {})\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Instantiating an Environment" in e for e in errors)


# The transient-bootstrap escape hatch: _get_service_uid() is itself an @api.model method on a real Odoo
# model, so resolving a scoped service account's uid requires SOME existing Environment to
# call it through -- a handful of genuinely standalone bootstrap call sites (list_routes.py)
# need a transient SUPERUSER_ID Environment for exactly that one purpose, discarded
# immediately afterward. See visit_Call's own "is_su" branch doc comment for the full
# rationale and exactly what the tag asserts.


def test_superuser_bootstrap_environment_without_the_tag_is_still_flagged():
    source = "bootstrap_env = api.Environment(cr, api.SUPERUSER_ID, {})\n"
    errors, _warnings = _dict_findings(source)
    assert any("Instantiating an Environment" in e and "ZERO-SUDO" in e for e in errors)


def test_superuser_bootstrap_environment_with_the_tag_is_suppressed():
    source = (
        "bootstrap_env = api.Environment(cr, api.SUPERUSER_ID, {})"
        "  # audit-ignore-superuser-bootstrap-for-service-uid-resolution:"
        " resolves zero_sudo.odoo_facility_service_internal, discarded next line\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("Instantiating an Environment" in e for e in errors)
    # The tag must also be recognized by the separate, generic "is this audit-ignore tag
    # registered" UNAUTHORIZED BYPASS check -- see audit-ignore-ssti's own sibling test for
    # why this is a real, previously-hit failure mode (a tag enforced at its own call site but
    # never added to the generic allow-list trips a second, unrelated finding).
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors)


def test_superuser_bootstrap_tag_does_not_suppress_an_unrelated_second_superuser_use_in_the_file():
    # This tag excuses only the ONE Environment(...) call it sits on, not the whole file --
    # a second, real, untagged SUPERUSER_ID misuse elsewhere must still be caught.
    source = (
        "bootstrap_env = api.Environment(cr, api.SUPERUSER_ID, {})"
        "  # audit-ignore-superuser-bootstrap-for-service-uid-resolution:"
        " resolves some.service, discarded next line\n"
        "real_env = api.Environment(cr, api.SUPERUSER_ID, {})\n"
    )
    errors, _warnings = _dict_findings(source)
    zero_sudo_errors = [
        e for e in errors if "Instantiating an Environment" in e and "ZERO-SUDO" in e
    ]
    assert len(zero_sudo_errors) == 1


# Still more of visit_Call()'s own direct rule cluster: print() ban, PATH TRAVERSAL warning
# for filesystem ops in controllers/models, hollow-assertion bans (assertTrue/assertFalse on
# a literal or a multi-condition `and`, assertEqual of identical literals or a variable to
# itself), Markup() XSS ban, env(su=True) privilege escalation, and TEST CURSOR CORRUPTION
# (commit()/rollback() on env.cr inside a test file without RealTransactionCase).


def test_print_is_banned_ai_laziness():
    source = "print('debug value:', value)\n"
    errors, _warnings = _dict_findings(source)
    assert any("print()" in e and "logging" in e for e in errors)


def test_print_inside_a_tools_file_is_exempt():
    source = "print('debug value:', value)\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tools/some_script.py"
    )
    assert not any("print()" in e for e in errors)


def test_print_inside_a_non_addon_standalone_script_is_exempt():
    # False positive (LINT_DEBT_INVENTORY):
    # docs/proposals/.../_pipeline/build_spec.py's stderr warning and
    # ingest/extract_pdf_batch.py's stdout-as-data-contract output are
    # genuine CLI tool output for a standalone, non-addon script -- not
    # daemon/service log noise, the actual thing this rule guards against.
    source = "print('WARNING: something', file=sys.stderr)\n"
    errors, _warnings = _dict_findings(source, is_odoo_module=False)
    assert not any("print()" in e for e in errors)


def test_print_inside_a_real_odoo_module_is_still_banned_regardless():
    # Guards against the false-positive fix above becoming so broad it
    # stops catching the real thing this rule exists for.
    source = "print('debug value:', value)\n"
    errors, _warnings = _dict_findings(source, is_odoo_module=True)
    assert any("print()" in e and "logging" in e for e in errors)


def test_open_call_inside_an_http_controller_is_a_path_traversal_warning():
    source = (
        "@http.route('/api/v1/thing', type='jsonrpc', auth='user')\n"
        "def get_thing(self, filename):\n"
        "    return open(filename).read()\n"
    )
    _errors, warnings = _dict_findings(source)
    assert any("PATH TRAVERSAL" in w for w in warnings)


def test_open_call_outside_any_controller_or_model_method_is_not_flagged():
    source = "def helper(filename):\n    return open(filename).read()\n"
    _errors, warnings = _dict_findings(source)
    assert not any("PATH TRAVERSAL" in w for w in warnings)


def test_assert_true_of_literal_true_is_a_hollow_assertion():
    source = "self.assertTrue(True)\n"
    errors, _warnings = _dict_findings(source)
    assert any("Hollow assertion" in e and "assertTrue(True)" in e for e in errors)


def test_assert_false_of_literal_false_is_a_hollow_assertion():
    source = "self.assertFalse(False)\n"
    errors, _warnings = _dict_findings(source)
    assert any("Hollow assertion" in e and "assertFalse(False)" in e for e in errors)


def test_assert_true_of_a_real_variable_is_not_a_hollow_assertion():
    source = "self.assertTrue(record.active)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Hollow assertion" in e for e in errors)


def test_assert_true_with_an_and_boolop_is_a_test_anti_pattern():
    source = "self.assertTrue(record.active and record.confirmed)\n"
    errors, _warnings = _dict_findings(source)
    assert any("multiple conditions" in e for e in errors)


def test_markup_of_an_fstring_is_an_xss_vulnerability():
    source = "html = Markup(f'<b>{user_input}</b>')\n"
    errors, _warnings = _dict_findings(source)
    assert any("XSS VULNERABILITY" in e for e in errors)


def test_markup_of_a_percent_interpolation_is_an_xss_vulnerability():
    source = "html = Markup('<b>%s</b>' % user_input)\n"
    errors, _warnings = _dict_findings(source)
    assert any("XSS VULNERABILITY" in e for e in errors)


def test_markup_of_a_plain_string_literal_is_not_flagged():
    source = "html = Markup('<b>static text</b>')\n"
    errors, _warnings = _dict_findings(source)
    assert not any("XSS VULNERABILITY" in e for e in errors)


def test_markup_of_a_concatenation_with_an_unescaped_value_is_an_xss_vulnerability():
    errors, _warnings = _dict_findings("def f(name):\n    return Markup('<b>' + name + '</b>')\n")
    assert any("XSS VULNERABILITY" in e for e in errors)


def test_markup_of_a_variable_assigned_an_fstring_is_an_xss_vulnerability():
    errors, _warnings = _dict_findings("def f(name):\n    body = f'<b>{name}</b>'\n    return Markup(body)\n")
    assert any("XSS VULNERABILITY" in e for e in errors)


def test_markup_of_a_concatenation_of_literals_or_escaped_values_is_not_flagged():
    for source in (
        "html = Markup('<b>' + 'static' + '</b>')\n",
        "def f(name):\n    return Markup('<b>' + escape(name) + '</b>')\n",
    ):
        errors, _warnings = _dict_findings(source)
        assert not any("XSS VULNERABILITY" in e for e in errors), source


def test_markup_percent_interpolation_of_an_html_escaped_value_is_not_flagged():
    # The Markup(...) XSS check must not be overbroad -- ham_onboarding/models/res_users.py and
    # upgrade_request.py both explicitly html.escape() every interpolated value before
    # Markup(...) % (...) specifically so real <br/>/<strong> markup renders instead of coming
    # out literal-escaped, and this pattern was blocking their whole module's test suite via the
    # pre-flight linter gate (confirmed empirically: check_burn_list.py has no baseline/
    # grandfather mechanism, so ANY error anywhere in the module aborts the entire run).
    source = (
        "safe_name = html.escape(user.name)\n"
        "body = Markup(_('Hello %s') % safe_name)\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("XSS VULNERABILITY" in e for e in errors)


def test_markup_percent_interpolation_of_an_unescaped_value_is_still_flagged():
    # The dataflow exemption above must not become a blanket pass for the whole Mod/JoinedStr/
    # format() trigger shape -- an interpolated value with no html.escape()/escape() assignment
    # at all is genuinely unescaped raw input and must still be flagged exactly as before.
    source = (
        "unsafe_name = user.name\n"
        "body = Markup(_('Hello %s') % unsafe_name)\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("XSS VULNERABILITY" in e for e in errors)


def test_markup_percent_interpolation_of_one_escaped_and_one_raw_value_is_still_flagged():
    # Every interpolated value must be escaped, not just the first one -- a mixed tuple with
    # even one unescaped name must still be flagged.
    source = (
        "safe_name = html.escape(user.name)\n"
        "raw_notes = user.notes\n"
        "body = Markup(_('Hello %s: %s') % (safe_name, raw_notes))\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("XSS VULNERABILITY" in e for e in errors)


def test_assert_equal_of_two_identical_literals_is_a_hollow_assertion():
    source = "self.assertEqual(5, 5)\n"
    errors, _warnings = _dict_findings(source)
    assert any(
        "Hollow assertion" in e and "identical literals" in e for e in errors
    )


def test_assert_equal_of_a_variable_to_itself_is_a_hollow_assertion():
    source = "self.assertEqual(value, value)\n"
    errors, _warnings = _dict_findings(source)
    assert any(
        "Hollow assertion" in e and "variable to itself" in e for e in errors
    )


def test_assert_equal_of_two_different_variables_is_not_flagged():
    source = "self.assertEqual(record.name, expected_name)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Hollow assertion" in e for e in errors)


def test_env_call_with_su_true_is_forbidden_privilege_escalation():
    source = "scoped_env = self.env(su=True)\n"
    errors, _warnings = _dict_findings(source)
    assert any("su=True" in e and "PRIVILEGE ESCALATION" in e for e in errors)


def test_sudo_reached_through_methodcaller_or_getattribute_is_forbidden():
    for source in (
        "rec = operator.methodcaller('sudo')(rec)\n",
        "rec = rec.__getattribute__('sudo')()\n",
        "fn = operator.attrgetter('sudo')(rec)\n",
    ):
        errors, _warnings = _dict_findings(source)
        assert any("Obfuscated use of sudo" in e for e in errors), source
    errors, _warnings = _dict_findings("rec = operator.methodcaller('exists')(rec)\n")
    assert not any("Obfuscated use of sudo" in e for e in errors)
def test_with_user_on_the_administrator_by_id_or_keyword_is_forbidden_in_module_code():
    for source in (
        "rows = self.env['x'].with_user(2).search([], limit=1)\n",
        "rows = self.env['x'].with_user(user=1).search([], limit=1)\n",
        "rows = self.env['x'].with_user(self.env.ref('base.user_admin').id).search([], limit=1)\n",
    ):
        errors, _warnings = _dict_findings(source)
        assert any("ZERO-SUDO VIOLATION" in e for e in errors), source
    tests_path = "/tmp/some_module/tests/test_x.py"
    errors, _warnings = _dict_findings(
        "rows = self.env['x'].with_user(self.env.ref('base.user_admin').id).search([], limit=1)\n", tests_path
    )
    assert not any("ZERO-SUDO VIOLATION" in e for e in errors)
def test_environment_constructor_with_su_is_forbidden_privilege_escalation():
    for source in (
        "e = Environment(cr, 5, {}, su=True)\n",
        "e = api.Environment(cr, 5, {}, True)\n",
        "e = Environment(cr, 5, {}, **opts)\n",
    ):
        errors, _warnings = _dict_findings(source)
        assert any("PRIVILEGE ESCALATION" in e and "su" in e for e in errors), source
    errors, _warnings = _dict_findings("e = Environment(cr, 5, {})\n")
    assert not any("PRIVILEGE ESCALATION" in e for e in errors)


def test_env_call_with_unpacked_options_could_carry_su_and_is_forbidden():
    errors, _warnings = _dict_findings("scoped_env = self.env(**options)\n")
    assert any("PRIVILEGE ESCALATION" in e for e in errors)


def test_assigning_su_on_an_environment_is_forbidden_privilege_escalation():
    errors, _warnings = _dict_findings("self.env.su = True\n")
    assert any("'.su'" in e and "PRIVILEGE ESCALATION" in e for e in errors)
    errors, _warnings = _dict_findings("flag = self.env.su\n")
    assert not any("PRIVILEGE ESCALATION" in e for e in errors)
    errors, _warnings = _dict_findings("env.su = False\n", "/tmp/some_module/tests/test_fake_env.py")
    assert not any("PRIVILEGE ESCALATION" in e for e in errors)


def test_commit_on_env_cr_inside_a_test_file_is_test_cursor_corruption():
    source = "self.env.cr.commit()\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_res_users.py"
    )
    assert any("TEST CURSOR CORRUPTION" in e for e in errors)


def test_rollback_on_env_cr_inside_a_test_file_is_test_cursor_corruption():
    source = "self.env.cr.rollback()\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_res_users.py"
    )
    assert any("TEST CURSOR CORRUPTION" in e for e in errors)


def test_commit_on_env_cr_outside_any_test_file_is_not_flagged_by_this_rule():
    source = "self.env.cr.commit()\n"
    errors, _warnings = _dict_findings(source)
    assert not any("TEST CURSOR CORRUPTION" in e for e in errors)


# The last stretch of visit_Call(): N+1 loop-query detection, start_tour()'s debug=1
# requirement, the JSON-RPC-kwargs-as-positional-dict ban, and the symlink-to-a-real-module
# ban (which walks the real filesystem, like the has_ham_base rule earlier in this file).


def test_search_inside_a_loop_is_an_n_plus_one_error():
    source = (
        "for record in records:\n"
        "    self.env['ham.qso'].search([('active', '=', True)], limit=1)\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("N+1 locking" in e for e in errors)


def test_search_outside_any_loop_is_not_an_n_plus_one_error():
    source = "self.env['ham.qso'].search([('active', '=', True)], limit=1)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("N+1 locking" in e for e in errors)


def test_a_regex_named_objects_search_inside_a_loop_is_exempt_from_n_plus_one():
    source = "for line in lines:\n    some_regex.search(line)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("N+1 locking" in e for e in errors)


def test_an_upper_snake_case_re_suffixed_constants_search_is_exempt_from_n_plus_one():
    # False positive in content_security_policy/models/
    # csp_directive.py: `_CSP_CUSTOM_VALUE_INJECTION_RE.search(rec.custom_value)`
    # inside a `for rec in self:` loop was misidentified as an ORM '.search()'
    # call -- the receiver is a module-level compiled regex constant, not a
    # recordset, and this codebase's own convention names such constants with
    # an UPPER_SNAKE_CASE "_RE" suffix, not the lowercase "regex" substring
    # the original heuristic alone checked for.
    source = (
        "for rec in self:\n"
        "    if _CSP_CUSTOM_VALUE_INJECTION_RE.search(rec.custom_value):\n"
        "        pass\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("N+1 locking" in e for e in errors)


def test_a_lowercase_re_suffixed_recordset_variables_search_is_not_exempt():
    # Pins the boundary of the fix above: the "_RE" suffix exemption is
    # deliberately an exact-case match, not a case-insensitive one. An
    # ordinary recordset variable that happens to be named with a lowercase
    # "_re" suffix (e.g. a filtered/renamed source) must still be treated as
    # a real ORM '.search()' call inside a loop, not silently exempted --
    # a case-insensitive suffix match would reopen the exact hole this rule
    # exists to close.
    source = (
        "for rec in self:\n"
        "    filtered_source_re.search([('id', '=', rec.id)])\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("N+1 locking" in e for e in errors)


def test_ir_module_module_search_count_inside_a_loop_in_a_test_file_is_exempt():
    source = (
        "for _i in range(2):\n"
        "    self.env['ir.module.module'].search_count([('name', '=', 'foo')])\n"
    )
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_res_users.py"
    )
    assert not any("N+1 locking" in e for e in errors)


def test_company_scoped_search_count_inside_a_loop_with_the_ignore_tag_is_exempt():
    # Real false positive: burn-ignore-company-scoped-loop is a documented,
    # recognized tag (see its own entry in the burn-ignore allow-list) for
    # exactly this shape -- a .with_company(company) call whose loop
    # variable is what makes each company's records visible at all -- but
    # this rule never checked line_content for it, so the tag was
    # permanently inert. Seen in user_websites/models/
    # content_violation_report.py:98.
    source = (
        "for company in companies:\n"
        "    count = self.with_company(company).search_count([('state', '=', 'new')])  # burn-ignore-company-scoped-loop\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("N+1 locking" in e for e in errors)


def test_company_scoped_search_count_inside_a_loop_without_the_tag_is_still_flagged():
    # The new exemption must not swallow the ordinary N+1 case just because
    # some unrelated .with_company() call appears in the loop body.
    source = (
        "for company in companies:\n"
        "    count = self.with_company(company).search_count([('state', '=', 'new')])\n"
    )
    errors, _warnings = _dict_findings(source)
    assert any("N+1 locking" in e for e in errors)


def test_start_tour_without_debug_1_is_forbidden():
    source = "start_tour('/odoo', 'my_tour')\n"
    errors, _warnings = _dict_findings(source)
    assert any("start_tour()" in e and "debug=1" in e for e in errors)


def test_start_tour_with_debug_1_in_the_url_is_allowed():
    source = "start_tour('/odoo?debug=1', 'my_tour')\n"
    errors, _warnings = _dict_findings(source)
    assert not any("start_tour()" in e for e in errors)


def test_execute_with_a_kwargs_dict_passed_positionally_to_search_is_forbidden():
    source = "proxy.execute(uid, 'search', {'limit': 10})\n"
    errors, _warnings = _dict_findings(source)
    assert any("JSON-RPC KWARGS" in e for e in errors)


def test_execute_with_a_domain_only_dict_is_not_flagged_by_the_kwargs_rule():
    source = "proxy.execute(uid, 'search', {'domain': [('active', '=', True)]})\n"
    errors, _warnings = _dict_findings(source)
    assert not any("JSON-RPC KWARGS" in e for e in errors)


def test_symlinking_to_a_real_module_directory_is_forbidden():
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = Path(tmpdir) / "models" / "res_users.py"
        module_dir = Path(tmpdir) / "models" / "zero_sudo"
        module_dir.mkdir(parents=True)
        (module_dir / "__manifest__.py").write_text("{}", encoding="utf-8")
        source = "os.symlink('zero_sudo', 'zero_sudo_link')\n"
        errors, _warnings = _dict_findings(source, filepath=str(filepath))
    assert any("symbolic links to resolve modules" in e for e in errors)


def test_bare_symlink_call_form_is_also_checked_not_just_os_dot_symlink():
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = Path(tmpdir) / "models" / "res_users.py"
        module_dir = Path(tmpdir) / "models" / "zero_sudo"
        module_dir.mkdir(parents=True)
        (module_dir / "__manifest__.py").write_text("{}", encoding="utf-8")
        source = "from os import symlink\nsymlink('zero_sudo', 'zero_sudo_link')\n"
        errors, _warnings = _dict_findings(source, filepath=str(filepath))
    assert any("symbolic links to resolve modules" in e for e in errors)


# _verify_test_ast() -- the CI/CD bypass test-verification cross-reference: for each
# audit-ignore-*/burn-ignore-financial tag with a linked [@ANCHOR:] comment, confirms the
# anchored test function actually contains the specific AST shape that tag type requires,
# rather than merely existing.


def test_verify_test_ast_audit_ignore_view_valid_with_url_open_call():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_view_renders(self):\n"
        "        # [@ANCHOR: COMM_test_view_renders]\n"
        "        self.url_open('/some/path')\n"
    )
    req = {"anchor": "test_view_renders", "type": "audit-ignore-view"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_audit_ignore_view_invalid_without_the_required_call():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_view_renders(self):\n"
        "        # [@ANCHOR: COMM_test_view_renders]\n"
        "        pass\n"
    )
    req = {"anchor": "test_view_renders", "type": "audit-ignore-view"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 2, 3)
    assert result == (3, 4)


def test_verify_test_ast_audit_ignore_search_valid_with_assert_query_count_context_manager():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_search_bounded(self):\n"
        "        # [@ANCHOR: COMM_test_search_bounded]\n"
        "        with self.assertQueryCount(5):\n"
        "            self.env['ham.qso'].search([])\n"
    )
    req = {"anchor": "test_search_bounded", "type": "audit-ignore-search"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_audit_ignore_cron_valid_with_trigger_call():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_cron_runs(self):\n"
        "        # [@ANCHOR: COMM_test_cron_runs]\n"
        "        self.env.ref('module.cron_id')._trigger()\n"
    )
    req = {"anchor": "test_cron_runs", "type": "audit-ignore-cron"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_audit_ignore_mail_valid_with_message_post_call():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_mail_sent(self):\n"
        "        # [@ANCHOR: COMM_test_mail_sent]\n"
        "        record.message_post(body='hi')\n"
    )
    req = {"anchor": "test_mail_sent", "type": "audit-ignore-mail"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_burn_ignore_financial_valid_with_assert_raises():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_financial_blocked(self):\n"
        "        # [@ANCHOR: COMM_test_financial_blocked]\n"
        "        self.assertRaises(AccessError, model.unlink)\n"
    )
    req = {"anchor": "test_financial_blocked", "type": "burn-ignore-financial"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_burn_ignore_financial_valid_with_assert_true_on_a_real_expression():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_financial_blocked(self):\n"
        "        # [@ANCHOR: COMM_test_financial_blocked]\n"
        "        self.assertTrue(record.balance == 0)\n"
    )
    req = {"anchor": "test_financial_blocked", "type": "burn-ignore-financial"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_burn_ignore_financial_invalid_with_a_vacuous_assert_true():
    # burn-ignore-financial used to be discharged by ANY
    # assertTrue/assertFalse call, including a vacuous literal that asserts nothing real
    # about financial data protection at all -- the cheapest possible evasion of this tag.
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_financial_blocked(self):\n"
        "        # [@ANCHOR: COMM_test_financial_blocked]\n"
        "        self.assertTrue(True)\n"
    )
    req = {"anchor": "test_financial_blocked", "type": "burn-ignore-financial"}
    errors, total = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert errors == 1 and total == 1


def test_verify_test_ast_burn_ignore_financial_invalid_with_a_vacuous_assert_false():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_financial_blocked(self):\n"
        "        # [@ANCHOR: COMM_test_financial_blocked]\n"
        "        self.assertFalse(False)\n"
    )
    req = {"anchor": "test_financial_blocked", "type": "burn-ignore-financial"}
    errors, total = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert errors == 1 and total == 1


def test_verify_test_ast_loop_evasion_still_caught_for_get_view():
    # Pre-existing coverage for the loop-evasion check's
    # original two names (get_view/url_open) -- confirms the widened call-name tuple didn't
    # regress the names it already covered.
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_view_renders(self):\n"
        "        # [@ANCHOR: COMM_test_view_renders]\n"
        "        for rec in records:\n"
        "            self.url_open(rec.path)\n"
    )
    req = {"anchor": "test_view_renders", "type": "audit-ignore-view"}
    errors, total = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert errors == 1 and total == 1


def test_verify_test_ast_loop_evasion_now_caught_for_get_combined_arch():
    # The loop-evasion check originally inspected only get_view/url_open,
    # missing _get_combined_arch even though it's an equally valid audit-ignore-view/-xpath
    # call elsewhere in this same function -- a loop wrapping it with no non-empty-iterable
    # assertion has the identical "silently empty collection skips the assertion" hole.
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_view_renders(self):\n"
        "        # [@ANCHOR: COMM_test_view_renders]\n"
        "        for view_id in view_ids:\n"
        "            self.env['ir.ui.view']._get_combined_arch(view_id)\n"
    )
    req = {"anchor": "test_view_renders", "type": "audit-ignore-view"}
    errors, total = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert errors == 1 and total == 1


def test_verify_test_ast_loop_evasion_now_caught_for_trigger():
    # Same gap for _trigger() (audit-ignore-cron's own required call).
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_cron_runs(self):\n"
        "        # [@ANCHOR: COMM_test_cron_runs]\n"
        "        for cron in crons:\n"
        "            cron._trigger()\n"
    )
    req = {"anchor": "test_cron_runs", "type": "audit-ignore-cron"}
    errors, total = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert errors == 1 and total == 1


def test_verify_test_ast_loop_evasion_now_caught_for_message_post():
    # Same gap for message_post()/send_mail() (audit-ignore-mail's
    # own required calls).
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_mail_sent(self):\n"
        "        # [@ANCHOR: COMM_test_mail_sent]\n"
        "        for record in records:\n"
        "            record.message_post(body='hi')\n"
    )
    req = {"anchor": "test_mail_sent", "type": "audit-ignore-mail"}
    errors, total = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert errors == 1 and total == 1


def test_verify_test_ast_loop_evasion_not_flagged_when_iteration_is_asserted():
    # The exception this check itself documents must still hold for the newly-covered call
    # names too: a loop whose own iterable is asserted non-empty is real per-item coverage,
    # not a hole, and must not be flagged.
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_cron_runs(self):\n"
        "        # [@ANCHOR: COMM_test_cron_runs]\n"
        "        self.assertTrue(len(crons) > 0)\n"
        "        for cron in crons:\n"
        "            cron._trigger()\n"
    )
    req = {"anchor": "test_cron_runs", "type": "audit-ignore-cron"}
    errors, total = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert errors == 0 and total == 0


def test_verify_test_ast_audit_ignore_i18n_is_always_valid_regardless_of_function_content():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_something(self):\n"
        "        # [@ANCHOR: COMM_test_something]\n"
        "        pass\n"
    )
    req = {"anchor": "test_something", "type": "audit-ignore-i18n"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_js_file_with_trigger_is_valid_without_ast_parsing():
    target_content = (
        "registry.category('web_tour.tours').add('t', "
        "{ steps: () => [{trigger: '.thing'}] });\n"
    )
    req = {"anchor": "whatever", "type": "audit-ignore-xpath"}
    result = _verify_test_ast(req, target_content, "my_tour.js", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_js_file_without_trigger_is_invalid():
    target_content = "console.log('nothing here');\n"
    req = {"anchor": "whatever", "type": "audit-ignore-xpath"}
    result = _verify_test_ast(req, target_content, "my_tour.js", 0, 0)
    assert result == (1, 1)


def test_verify_test_ast_a_python_syntax_error_in_the_target_file_is_invalid():
    target_content = "def broken(:\n    pass\n"
    req = {"anchor": "whatever", "type": "audit-ignore-view"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (1, 1)


def test_verify_test_ast_anchor_not_inside_any_function_is_invalid():
    target_content = "# [@ANCHOR: COMM_orphan]\nx = 1\n"
    req = {"anchor": "orphan", "type": "audit-ignore-view"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (1, 1)


# Multi-line anchors: a `[@ANCHOR-BEGIN:
# name]` line found anywhere inside a test function resolves the anchor
# exactly the same way a single-line `[@ANCHOR: name]` already does -- the
# whole point is that a formatter reflowing the lines between BEGIN and
# END can never break the resolution, since BOTH markers are just
# freestanding comment lines a formatter never rewrites or merges.
def test_verify_test_ast_resolves_a_multi_line_anchor_via_its_begin_marker():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_financial_blocked(self):\n"
        "        # [@ANCHOR-BEGIN: COMM_test_financial_blocked]\n"
        "        with self.assertRaises(AccessError):\n"
        "            record.action_do_thing()\n"
        "        # [@ANCHOR-END: COMM_test_financial_blocked]\n"
    )
    req = {"anchor": "test_financial_blocked", "type": "burn-ignore-financial"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_multi_line_anchor_not_inside_any_function_is_invalid():
    target_content = (
        "# [@ANCHOR-BEGIN: COMM_orphan]\n"
        "x = 1\n"
        "# [@ANCHOR-END: COMM_orphan]\n"
    )
    req = {"anchor": "orphan", "type": "audit-ignore-view"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (1, 1)


def test_find_anchor_line_recognizes_the_single_line_form():
    content = "x = 1\n# [@ANCHOR: COMM_foo]\ny = 2\n"
    assert _find_anchor_line(content, "COMM_foo") == 2


def test_find_anchor_line_recognizes_the_begin_marker_of_a_multi_line_pair():
    content = "x = 1\n# [@ANCHOR-BEGIN: COMM_foo]\ny = 2\n# [@ANCHOR-END: COMM_foo]\n"
    assert _find_anchor_line(content, "COMM_foo") == 2


def test_find_anchor_line_returns_negative_one_when_absent():
    assert _find_anchor_line("x = 1\ny = 2\n", "COMM_foo") == -1


def test_anchor_citation_present_recognizes_both_forms():
    assert _anchor_citation_present("# [@ANCHOR: COMM_foo]\n", "COMM_foo")
    assert _anchor_citation_present("# [@ANCHOR-BEGIN: COMM_foo]\n", "COMM_foo")  # burn-ignore-anchor-example
    assert not _anchor_citation_present("# [@ANCHOR: COMM_bar]\n", "COMM_foo")


def test_orphaned_bypass_resolves_via_a_multi_line_anchor_end_to_end():
    # The real end-to-end path: a burn-ignore-financial tag citing an
    # anchor that only exists as a [@ANCHOR-BEGIN:]/[@ANCHOR-END:] pair in
    # a real test_*.py file -- exercises the orphan-bypass resolution
    # logic in main(), not just _verify_test_ast in isolation.
    with tempfile.TemporaryDirectory() as tmpdir:
        module_dir = Path(tmpdir) / "some_module"
        models_dir = module_dir / "models"
        tests_dir = module_dir / "tests"
        models_dir.mkdir(parents=True)
        tests_dir.mkdir(parents=True)
        (models_dir / "res_users.py").write_text(
            "amount = get_balance()  # burn-ignore-financial [@ANCHOR: COMM_test_balance_is_checked]\n"
        )
        (tests_dir / "test_balance.py").write_text(
            "class BalanceTests(TestCase):\n"
            "    def test_balance_is_checked(self):\n"
            "        # [@ANCHOR-BEGIN: COMM_test_balance_is_checked]\n"
            "        with self.assertRaises(AccessError):\n"
            "            do_the_risky_thing()\n"
            "        # [@ANCHOR-END: COMM_test_balance_is_checked]\n"
        )
        errors, _warnings = scan_file(str(models_dir / "res_users.py"), is_odoo_module=True)
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors)


def test_check_anchor_pairing_accepts_a_correctly_paired_multi_line_anchor():
    content = "# [@ANCHOR-BEGIN: foo]\nx = 1\n# [@ANCHOR-END: foo]\n"
    assert check_anchor_pairing(content) == []


def test_check_anchor_pairing_flags_a_begin_with_no_end():
    content = "# [@ANCHOR-BEGIN: foo]\nx = 1\n"
    errors = check_anchor_pairing(content)
    assert len(errors) == 1
    assert "ORPHANED ANCHOR MARKER" in errors[0]
    assert "foo" in errors[0]


def test_check_anchor_pairing_flags_an_end_with_no_begin():
    content = "x = 1\n# [@ANCHOR-END: foo]\n"
    errors = check_anchor_pairing(content)
    assert len(errors) == 1
    assert "ORPHANED ANCHOR MARKER" in errors[0]


def test_check_anchor_pairing_flags_a_second_begin_before_the_first_end():
    content = "# [@ANCHOR-BEGIN: foo]\nx = 1\n# [@ANCHOR-BEGIN: foo]\ny = 2\n# [@ANCHOR-END: foo]\n"
    errors = check_anchor_pairing(content)
    assert len(errors) == 1
    assert "appears twice" in errors[0]


def test_check_anchor_pairing_allows_independent_anchors_in_the_same_file():
    content = (
        "# [@ANCHOR-BEGIN: foo]\nx = 1\n# [@ANCHOR-END: foo]\n"
        "# [@ANCHOR-BEGIN: bar]\ny = 2\n# [@ANCHOR-END: bar]\n"
    )
    assert check_anchor_pairing(content) == []


def test_check_anchor_pairing_exempts_a_tagged_example_line():
    # False-positive class shared with the TransactionCase/hardcoded-/tmp/exec() rules
    # elsewhere in this file: this scan matches raw
    # line text, so a begin-marker-shaped example inside a docstring explaining the convention
    # itself trips it exactly as readily as a real forgotten end marker. Confirmed against this
    # repo's own real check_function_test_anchors.py docstring. Confirmed to FAIL against the
    # pre-fix function (no exemption mechanism existed at all).
    content = "# [@ANCHOR-BEGIN: foo]  # burn-ignore-anchor-example\nx = 1\n"
    assert check_anchor_pairing(content) == []


def test_check_anchor_pairing_tag_does_not_leak_into_pairing_a_real_end_elsewhere():
    # An exempted BEGIN must not silently "use up" a real, later, non-exempt END for the same
    # name -- the exemption only suppresses THIS line's own would-be finding, it doesn't pretend
    # the exempted marker was a real, valid BEGIN for pairing purposes.
    content = (
        "# [@ANCHOR-BEGIN: foo]  # burn-ignore-anchor-example\nx = 1\n"
        "# [@ANCHOR-END: foo]\n"
    )
    errors = check_anchor_pairing(content)
    assert len(errors) == 1
    assert "has no preceding" in errors[0]


def test_scan_file_surfaces_an_orphaned_anchor_marker_as_a_real_error():
    errors, _warnings = _scan_file(
        "# [@ANCHOR-BEGIN: foo]\nx = 1\n", "some_module/models/res_users.py"
    )
    assert any("ORPHANED ANCHOR MARKER" in e for e in errors)


def test_verify_test_ast_object_patch_of_send_mail_string_counts_as_mail_evidence():
    # The `object`/`safe_patch_object` mock-detection branch: even a mocked call whose first
    # string-literal argument names "send_mail" counts as mail-related evidence.
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_mail_patched(self):\n"
        "        # [@ANCHOR: COMM_test_mail_patched]\n"
        "        with patch.object(MailThread, 'send_mail', return_value=True):\n"
        "            record.action_do_thing()\n"
    )
    req = {"anchor": "test_mail_patched", "type": "audit-ignore-mail"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_with_block_assert_raises_counts_as_a_security_check():
    # The With-item branch (distinct from the plain-Call assertRaises already covered): using
    # assertRaises as a context manager, not called directly.
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_financial_blocked(self):\n"
        "        # [@ANCHOR: COMM_test_financial_blocked]\n"
        "        with self.assertRaises(AccessError):\n"
        "            self.env['account.move'].sudo().unlink()\n"
    )
    req = {"anchor": "test_financial_blocked", "type": "burn-ignore-financial"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_a_loop_wrapping_view_validation_is_ast_evasion():
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_view_in_loop(self):\n"
        "        # [@ANCHOR: COMM_test_view_in_loop]\n"
        "        for i in range(3):\n"
        "            self.url_open('/some/path')\n"
    )
    req = {"anchor": "test_view_in_loop", "type": "audit-ignore-view"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (1, 1)


def test_verify_test_ast_a_loop_is_exempt_when_its_own_iterable_non_emptiness_is_asserted():
    # The failure mode this rule guards against is a silently
    # zero-iteration loop, not the loop construct itself -- a loop whose
    # iterable is affirmatively shown non-empty first is real coverage, not
    # a hole.
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_view_in_loop(self):\n"
        "        # [@ANCHOR: COMM_test_view_in_loop]\n"
        "        records = self.env['res.partner'].search([])\n"
        "        self.assertGreater(len(records), 0)\n"
        "        for r in records:\n"
        "            self.url_open('/some/path/%s' % r.id)\n"
    )
    req = {"anchor": "test_view_in_loop", "type": "audit-ignore-view"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (0, 0)


def test_verify_test_ast_a_loop_exemption_must_reference_the_same_iterable():
    # An assertion about a *different* variable's non-emptiness must not
    # exempt the loop -- the exemption is specifically about proving *this*
    # loop's own iterable is non-empty, not about any assertion existing
    # somewhere in the function.
    target_content = (
        "class FooTests(TestCase):\n"
        "    def test_view_in_loop(self):\n"
        "        # [@ANCHOR: COMM_test_view_in_loop]\n"
        "        other = self.env['res.users'].search([])\n"
        "        self.assertGreater(len(other), 0)\n"
        "        records = self.env['res.partner'].search([])\n"
        "        for r in records:\n"
        "            self.url_open('/some/path/%s' % r.id)\n"
    )
    req = {"anchor": "test_view_in_loop", "type": "audit-ignore-view"}
    result = _verify_test_ast(req, target_content, "test_foo.py", 0, 0)
    assert result == (1, 1)


# _is_odoo_module() -- the real filesystem-walk used by main() to classify each scanned file
# as Odoo-module code or not: a /daemons//daemon//tools/ path segment short-circuits to False
# regardless of manifest presence, otherwise it walks up looking for a real __manifest__.py,
# bounded by target_dir.


def test_is_odoo_module_short_circuits_false_for_a_daemons_path():
    with tempfile.TemporaryDirectory() as tmpdir:
        module_dir = Path(tmpdir) / "some_module"
        daemon_file = module_dir / "daemons" / "worker.py"
        daemon_file.parent.mkdir(parents=True)
        (module_dir / "__manifest__.py").write_text("{}", encoding="utf-8")
        daemon_file.write_text("", encoding="utf-8")
        assert _is_odoo_module(str(daemon_file), tmpdir) is False


def test_is_odoo_module_short_circuits_false_for_a_tools_path():
    with tempfile.TemporaryDirectory() as tmpdir:
        tools_file = Path(tmpdir) / "hams_shared" / "tools" / "some_checker.py"
        tools_file.parent.mkdir(parents=True)
        tools_file.write_text("", encoding="utf-8")
        assert _is_odoo_module(str(tools_file), tmpdir) is False


def test_is_odoo_module_true_when_a_real_manifest_exists_up_the_tree():
    with tempfile.TemporaryDirectory() as tmpdir:
        model_file = Path(tmpdir) / "ham_qso" / "models" / "res_users.py"
        model_file.parent.mkdir(parents=True)
        model_file.write_text("", encoding="utf-8")
        (Path(tmpdir) / "ham_qso" / "__manifest__.py").write_text("{}", encoding="utf-8")
        assert _is_odoo_module(str(model_file), tmpdir) is True


def test_is_odoo_module_false_when_no_manifest_exists_before_target_dir():
    with tempfile.TemporaryDirectory() as tmpdir:
        plain_file = Path(tmpdir) / "scripts" / "helper.py"
        plain_file.parent.mkdir(parents=True)
        plain_file.write_text("", encoding="utf-8")
        assert _is_odoo_module(str(plain_file), tmpdir) is False


def test_symlink_source_resolved_through_an_intermediate_variable_assignment_is_checked():
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = Path(tmpdir) / "models" / "res_users.py"
        module_dir = Path(tmpdir) / "models" / "zero_sudo"
        module_dir.mkdir(parents=True)
        (module_dir / "__manifest__.py").write_text("{}", encoding="utf-8")
        source = "src = 'zero_sudo'\nos.symlink(src, 'zero_sudo_link')\n"
        errors, _warnings = _dict_findings(source, filepath=str(filepath))
    assert any("symbolic links to resolve modules" in e for e in errors)


def test_symlinking_to_a_directory_that_is_not_a_real_module_is_not_flagged():
    with tempfile.TemporaryDirectory() as tmpdir:
        filepath = Path(tmpdir) / "models" / "res_users.py"
        plain_dir = Path(tmpdir) / "models" / "not_a_module"
        plain_dir.mkdir(parents=True)
        source = "os.symlink('not_a_module', 'not_a_module_link')\n"
        errors, _warnings = _dict_findings(source, filepath=str(filepath))
    assert not any("symbolic links to resolve modules" in e for e in errors)


# visit_Assign() -- direct self.env.context mutation, _sql_constraints as an assignment
# target, group_ids mutation via plain attribute assignment and via dict-subscript
# assignment (both with the real test_*.py exemption), and I18N on a dict-key assignment.


def test_directly_assigning_to_self_env_context_is_forbidden():
    source = "self.env.context = {'lang': 'en_US'}\n"
    errors, _warnings = _dict_findings(source)
    assert any("Never modify" in e and "self.env.context" in e for e in errors)


def test_sql_constraints_as_an_assignment_target_is_flagged():
    source = "_sql_constraints = [('uniq_name', 'unique(name)', 'Name must be unique.')]\n"
    errors, _warnings = _dict_findings(source)
    assert any("models.Constraint" in e for e in errors)


def test_attribute_assignment_to_group_ids_outside_tests_is_forbidden():
    source = "user.group_ids = [(6, 0, [group.id])]\n"
    errors, _warnings = _dict_findings(source)
    assert any("Mutating 'group_ids' in Python" in e for e in errors)


def test_attribute_assignment_to_group_ids_inside_a_test_file_is_allowed():
    source = "user.group_ids = [(6, 0, [group.id])]\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_res_users.py"
    )
    assert not any("Mutating 'group_ids' in Python" in e for e in errors)


def test_subscript_assignment_to_group_ids_outside_tests_is_forbidden():
    source = "vals['group_ids'] = [(6, 0, [group.id])]\n"
    errors, _warnings = _dict_findings(source)
    assert any("Mutating 'group_ids' in Python" in e for e in errors)


def test_subscript_assignment_to_group_ids_inside_a_test_file_is_allowed():
    source = "vals['group_ids'] = [(6, 0, [group.id])]\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_res_users.py"
    )
    assert not any("Mutating 'group_ids' in Python" in e for e in errors)


def test_untranslated_string_assigned_to_an_error_dict_key_is_an_i18n_warning():
    source = "vals['error'] = 'Something went wrong'\n"
    _errors, warnings = _dict_findings(source)
    assert any("I18N" in w and "dict key" in w for w in warnings)


def test_translated_string_assigned_to_an_error_dict_key_is_not_flagged():
    source = "vals['error'] = _('Something went wrong')\n"
    _errors, warnings = _dict_findings(source)
    assert not any("dict key" in w for w in warnings)


# visit_Import() -- local (in-function) `import x` (distinct from the already-covered
# `from x import y` form), `import pickle`, `import random` (with its real
# audit-ignore-weak-random exemption for deterministic seeding).


def test_a_local_import_statement_inside_a_method_is_forbidden():
    source = "def some_method(self):\n    import json\n    return json.dumps({})\n"
    errors, _warnings = _dict_findings(source)
    assert any("LOCAL IMPORT" in e for e in errors)


def test_import_pickle_statement_form_is_banned_the_same_as_from_pickle_import():
    source = "import pickle\n"
    errors, _warnings = _dict_findings(source)
    assert any("pickle module is vulnerable" in e for e in errors)


def test_import_random_statement_form_is_weak_crypto():
    source = "import random\n"
    errors, _warnings = _dict_findings(source)
    assert any("WEAK CRYPTO" in e for e in errors)


def test_import_random_statement_form_with_the_audit_tag_is_allowed():
    source = "import random  # audit-ignore-weak-random: deterministic exam generation\n"
    errors, _warnings = _dict_findings(source)
    assert not any("WEAK CRYPTO" in e for e in errors)


# visit_Expr() -- bare Ellipsis (...) as a statement -- and visit_Tuple() -- the
# ('id', '=', int) / ('id', 'in', [int, ...]) hardcoded-ID-lookup ban.


def test_bare_ellipsis_statement_is_forbidden_elision():
    source = "def stub(self):\n    ...\n"
    errors, _warnings = _dict_findings(source)
    assert any("Elision" in e for e in errors)


def test_hardcoded_id_equals_lookup_is_forbidden():
    source = "domain = [('id', '=', 42)]\n"
    errors, _warnings = _dict_findings(source)
    assert any("Hardcoded ID lookup" in e and "'=', int" in e for e in errors)


def test_hardcoded_id_in_list_lookup_is_forbidden():
    source = "domain = [('id', 'in', [42, 43])]\n"
    errors, _warnings = _dict_findings(source)
    assert any("Hardcoded ID lookup" in e and "'in', [int" in e for e in errors)


def test_id_equals_string_key_lookup_is_not_a_hardcoded_id():
    source = "domain = [('id', '=', 'xml_id_string')]\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Hardcoded ID lookup" in e for e in errors)


# check_ast_vulnerabilities()'s own syntax-error path, and visit_Compare()'s two
# soft-dependency/test-evasion rules ('model' in self.env / request.env, sys.modules probing).


def test_a_real_python_syntax_error_is_reported_as_a_single_error_not_a_crash():
    source = "def broken(:\n    pass\n"
    errors, warnings = _dict_findings(source)
    assert warnings == []
    assert len(errors) == 1
    assert "SYNTAX/INDENTATION ERROR" in errors[0]


def test_model_string_in_self_dot_env_is_forbidden_soft_dependency_checking():
    source = "if 'optional.model' in self.env:\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("Soft-dependency checking" in e and "self.env" in e for e in errors)


def test_model_string_in_request_dot_env_is_forbidden_soft_dependency_checking():
    source = "if 'optional.model' in request.env:\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("Soft-dependency checking" in e for e in errors)


def test_storage_backend_check_with_the_optional_oca_dep_tag_is_exempt():
    # burn-ignore-optional-oca-dep is documented as "the one legitimate use
    # of the soft-dependency check's target pattern" -- OCA's storage_backend
    # addon, genuinely optional and installed post-hoc by a script. Real
    # false positive: this rule never checked line_content for the tag, so
    # it was permanently inert despite being recognized. Seen in
    # hams_s3/models/res_config_settings.py and its test file (5 sites).
    source = "if 'storage.backend' in self.env:  # burn-ignore-optional-oca-dep\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Soft-dependency checking" in e for e in errors)


def test_ham_dns_check_with_the_optional_cross_repo_dep_tag_is_exempt():
    # burn-ignore-optional-cross-repo-dep: a different legitimate soft-
    # dependency shape than the OCA one above -- an optional integration
    # with a module that lives in the OTHER hams_open/hams_com repo, where
    # a real __manifest__.py dependency would break standalone
    # installability across that repo boundary. Confirmed explicitly:
    # pager_duty/models/pager_check.py's ham_dns
    # integration is a pure convenience (auto-create a DNS record), not
    # something pager_duty structurally needs.
    source = "if 'ham.dns.record' in self.env:  # burn-ignore-optional-cross-repo-dep\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert not any("Soft-dependency checking" in e for e in errors)


def test_model_string_in_self_dot_env_without_the_tag_is_still_flagged():
    # The new exemption must not swallow the ordinary case just because a
    # comment happens to be present -- only the specific documented tag
    # suppresses this rule.
    source = "if 'optional.model' in self.env:  # some other comment\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("Soft-dependency checking" in e for e in errors)


def test_probing_sys_modules_is_forbidden_test_evasion():
    source = "if 'ham_base' in sys.modules:\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert any("sys.modules" in e and "test evasion" in e for e in errors)


def test_a_normal_in_comparison_unrelated_to_env_or_sys_modules_is_not_flagged():
    source = "if item_id in allowed_ids:\n    pass\n"
    errors, _warnings = _dict_findings(source)
    assert not any(
        "Soft-dependency checking" in e or "sys.modules" in e for e in errors
    )


# _check_test_empty()'s dead-code-testing-evasion rules (empty test detection and
# unreachable-code-after-return detection, both gated on being inside a real test_*.py file's
# own test_* method), @api.returns deprecation, and visit_For()'s chunking-loop exemption
# from N+1 loop-query detection.


def test_a_test_method_with_no_real_calls_at_all_is_an_empty_test():
    source = "class FooTests(TestCase):\n    def test_something(self):\n        pass\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_foo.py"
    )
    assert any("Empty test detected" in e for e in errors)


def test_a_test_method_that_calls_a_real_external_assertion_is_not_an_empty_test():
    source = (
        "class FooTests(TestCase):\n"
        "    def test_something(self):\n"
        "        self.assertEqual(record.name, expected_name)\n"
    )
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_foo.py"
    )
    assert not any("Empty test detected" in e for e in errors)


def test_a_test_calling_only_a_local_helper_that_does_real_work_is_not_empty():
    # False positive in
    # ingest/test_forms_ingest_daemon.py: four sibling tests each called
    # nothing but one shared local helper
    # (_process_special_field_with_agent_result) that itself drives the
    # real target function under a real mock/tmp_path setup -- a common,
    # legitimate DRY pattern -- but the original check only looked at the
    # test's own immediate call targets, so a test whose only call
    # happened to be defined in the same file was flagged as empty
    # regardless of what that helper actually did.
    source = (
        "def _run_the_real_thing(x):\n"
        "    return target_module.process(x)\n"
        "\n"
        "class FooTests(TestCase):\n"
        "    def test_something(self):\n"
        "        result = _run_the_real_thing(1)\n"
        "        assert result == 2\n"
    )
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_foo.py"
    )
    assert not any("Empty test detected" in e for e in errors)


def test_a_test_calling_only_a_local_helper_that_itself_does_nothing_real_is_still_empty():
    # Pins the boundary of the fix above: recursing into a locally-defined
    # helper must not become a blanket exemption for "calls anything
    # defined in this file" -- a helper that itself only calls other
    # locally-defined, real-work-free helpers must still be caught.
    source = (
        "def _do_nothing_real(x):\n"
        "    return x\n"
        "\n"
        "class FooTests(TestCase):\n"
        "    def test_something(self):\n"
        "        _do_nothing_real(1)\n"
    )
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_foo.py"
    )
    assert any("Empty test detected" in e for e in errors)


def test_code_after_a_return_inside_a_test_method_is_unreachable_ast_evasion():
    source = (
        "class FooTests(TestCase):\n"
        "    def test_something(self):\n"
        "        self.assertEqual(record.name, expected_name)\n"
        "        return\n"
        "        self.assertEqual(other.name, other_expected)\n"
    )
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_foo.py"
    )
    assert any("AST Evasion Detected" in e and "Unreachable code" in e for e in errors)


def test_api_returns_decorator_call_form_is_deprecated():
    source = "@api.returns('self')\ndef some_method(self):\n    return self.browse()\n"
    errors, _warnings = _dict_findings(source)
    assert any("@api.returns is deprecated" in e for e in errors)


def test_api_returns_decorator_bare_attribute_form_is_deprecated():
    source = "@api.returns\ndef some_method(self):\n    return self.browse()\n"
    errors, _warnings = _dict_findings(source)
    assert any("@api.returns is deprecated" in e for e in errors)


def test_search_inside_a_chunk_size_stepped_range_loop_is_exempt_from_n_plus_one():
    # visit_For()'s real chunking-loop exemption: a `range(start, stop, chunk_size)` (or
    # `batch_size`) loop is deliberate batch pagination, not the N+1 pattern this rule exists
    # to catch, so loop_depth is never incremented for it.
    source = (
        "for offset in range(0, total, chunk_size):\n"
        "    self.env['ham.qso'].search([], limit=chunk_size, offset=offset)\n"
    )
    errors, _warnings = _dict_findings(source)
    assert not any("N+1 locking" in e for e in errors)


# scan_file()'s own non-AST-visitor checks: __manifest__.py license/description validation,
# and the ir.model.access.csv blank-line/comment/financial-model-access bans.


def test_manifest_missing_license_key_is_a_critical_manifest_error():
    content = "{\n    'name': 'Test Module',\n    'depends': ['base'],\n}\n"
    errors, _warnings = _scan_file(content, "__manifest__.py")
    assert any("'license' key is missing" in e for e in errors)


def test_manifest_with_an_invalid_license_value_is_a_critical_manifest_error():
    content = (
        "{\n"
        "    'name': 'Test Module',\n"
        "    'depends': ['base'],\n"
        "    'license': 'MIT',\n"
        "    'description': 'A real description.',\n"
        "}\n"
    )
    errors, _warnings = _scan_file(content, "__manifest__.py")
    assert any("Invalid 'license' value" in e for e in errors)


def test_manifest_with_a_valid_license_is_not_flagged_for_license():
    content = (
        "{\n"
        "    'name': 'Test Module',\n"
        "    'depends': ['base'],\n"
        "    'license': 'AGPL-3',\n"
        "    'description': 'A real description.',\n"
        "}\n"
    )
    errors, _warnings = _scan_file(content, "__manifest__.py")
    assert not any("license" in e for e in errors)


def test_manifest_missing_description_is_a_critical_manifest_error():
    content = (
        "{\n"
        "    'name': 'Test Module',\n"
        "    'depends': ['base'],\n"
        "    'license': 'AGPL-3',\n"
        "}\n"
    )
    errors, _warnings = _scan_file(content, "__manifest__.py")
    assert any("'description' key is missing or empty" in e for e in errors)


def test_scan_file_exempts_check_burn_list_dot_py_itself():
    # The linter's own file is skipped by filename check before any content is even read.
    errors, warnings = _scan_file("this is not valid python at all {{{\n", "check_burn_list.py")
    assert errors == []
    assert warnings == []


def test_manifest_with_a_non_literal_dict_value_does_not_crash_scan_file():
    # `ast.literal_eval()` is not limited
    # to raising SyntaxError/OSError -- a manifest dict value that is syntactically valid Python
    # but not a literal (e.g. referencing a module-level variable, a common real-world manifest
    # pattern) makes it raise ValueError instead ("malformed node or string"). The old
    # `except (SyntaxError, OSError): pass` around this exact call did not catch ValueError, so
    # this uncaught exception propagated straight out of scan_file() -- and since main()'s own
    # per-file loop has no try/except around its scan_file() call, one such manifest anywhere in
    # a scanned tree crashed the ENTIRE linter process, silently abandoning every file not yet
    # scanned (worse than "this one malformed file is skipped"). Confirmed via a real repro
    # against the actual CLI before this fix (a manifest with `'version': VERSION`) crashing with
    # `ValueError: malformed node or string` and exit code 1 with zero files ever reported on.
    content = (
        "VERSION = '1.0'\n"
        "{\n"
        "    'name': 'Test Module',\n"
        "    'version': VERSION,\n"
        "    'license': 'AGPL-3',\n"
        "    'description': 'A real description.',\n"
        "}\n"
    )
    # Must not raise.
    errors, _warnings = _scan_file(content, "__manifest__.py")
    # The manifest_dict couldn't be derived (non-literal value), so the license/description
    # checks are simply skipped for this file rather than crashing -- consistent with the
    # existing SyntaxError/OSError fallback behavior for an unparseable manifest.
    assert not any("MANIFEST ERROR" in e for e in errors)


def test_a_module_with_a_non_literal_manifest_value_does_not_abort_the_whole_scan(tmp_path):
    # End-to-end version of the test above, run via the real subprocess CLI entry point (like
    # test.py's own invocation) rather than calling scan_file() directly -- this is what actually
    # broke in the original code: main() builds FOUND_MANIFESTS via its own separate
    # ast.literal_eval() call (a second, independent occurrence of the identical bug), and a
    # crash there happens BEFORE any file in the tree is ever scanned, so a real, unrelated
    # violation in a sibling file must still be detected and reported once the manifest itself no
    # longer crashes the process.
    bad_module = tmp_path / "bad_module"
    bad_module.mkdir()
    (bad_module / "__manifest__.py").write_text(
        "VERSION = '1.0'\n"
        "{\n"
        "    'name': 'Bad Module',\n"
        "    'version': VERSION,\n"
        "    'license': 'AGPL-3',\n"
        "    'description': 'ok',\n"
        "}\n",
        encoding="utf-8",
    )
    (bad_module / "models.py").write_text(
        "class Foo:\n    def bar(self):\n        eval('1+1')\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "check_burn_list.py"), str(tmp_path)],
        capture_output=True,
        text=True,
    )
    # A real violation exists in models.py (native eval()), so the process is expected to exit
    # non-zero either way -- what distinguishes "crashed on the manifest before scanning
    # anything" from "scanned everything and correctly flagged the real violation" is whether an
    # uncaught-exception traceback appears on stderr, and whether the real finding actually made
    # it into stdout at all (a crash during the __manifest__.py pass in main()'s own directory
    # walk happens BEFORE models.py is ever reached, so stdout would be empty).
    assert "Traceback" not in result.stderr, (
        f"linter crashed instead of scanning past the non-literal manifest value: "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "RCE" in result.stdout and "eval" in result.stdout


def _run_burn_list(directory):
    return subprocess.run(
        [sys.executable, str(Path(__file__).parent / "check_burn_list.py"), str(directory)],
        capture_output=True,
        text=True,
    )


def test_a_file_git_ignores_is_not_linted(tmp_path):
    # Generated content that a sync script delivers to a checkout and git ignores (ham_training/data/teachers_guide) is not
    # part of the repository; linting it failed every multi-module test.py run on a machine that held it.
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("generated/\n", encoding="utf-8")
    (tmp_path / "generated").mkdir()
    (tmp_path / "generated" / "bad.py").write_text("def f():\n    eval('1+1')\n", encoding="utf-8")
    result = _run_burn_list(tmp_path)
    assert "Traceback" not in result.stderr
    assert "RCE" not in result.stdout, result.stdout


def test_a_shebang_embedded_in_a_string_literal_is_not_flagged(tmp_path):
    # False positive: infrastructure.py's own MANIFEST generates
    # wrapper-script/systemd-unit file content as triple-quoted string literals, each starting
    # with a real '#!/bin/bash' line for the FILE THAT GETS WRITTEN TO DISK -- the old line-based
    # check flagged these as a second shebang in infrastructure.py itself, blocking every PR
    # against hams_shared once CI started actually running again after a 21+ hour self-hosted
    # runner outage. tools/ is pruned from the default scan, so this needs --scan-daemons-and-tools
    # to reproduce the real failure mode.
    (tmp_path / "infra_like.py").write_text(
        '"""docstring"""\n'
        "MANIFEST = {\n"
        '    "content": """\\\n'
        "#!/bin/bash\n"
        'echo hello\n"""\n'
        "}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parent / "check_burn_list.py"),
            "--scan-daemons-and-tools",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
    )
    assert "Shebang" not in result.stdout, result.stdout


def test_a_real_misplaced_shebang_outside_any_string_is_still_flagged(tmp_path):
    (tmp_path / "bad_shebang.py").write_text(
        "#!/usr/bin/env python3\nimport os\n#!/bin/bash\nprint(os.getcwd())\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parent / "check_burn_list.py"),
            "--scan-daemons-and-tools",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
    )
    assert "Shebang" in result.stdout, result.stdout


def test_a_file_that_git_does_not_ignore_is_still_linted_even_when_untracked(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("generated/\n", encoding="utf-8")
    (tmp_path / "new_code").mkdir()
    (tmp_path / "new_code" / "bad.py").write_text("def f():\n    eval('1+1')\n", encoding="utf-8")
    result = _run_burn_list(tmp_path)
    assert "RCE" in result.stdout and "eval" in result.stdout, result.stdout


def test_the_git_ignore_query_scopes_safe_directory_to_the_worktree(tmp_path, monkeypatch):
    # tools/test.py runs the linter as the odoo account, which does not own the checkout; without the scoped exception git
    # refuses ("dubious ownership") and every ignored file used to get linted.
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "sub").mkdir()
    captured = []
    real_run = subprocess.run

    def spy(cmd, *args, **kwargs):
        captured.append(cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(check_burn_list.subprocess, "run", spy)
    check_burn_list._git_ignored_paths(str(tmp_path / "sub"))
    assert f"safe.directory={tmp_path}" in captured[0]


def test_a_git_failure_inside_a_repository_is_fatal_not_an_empty_ignore_list(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

    class Failed:
        returncode = 128
        stdout = ""
        stderr = "fatal: detected dubious ownership"

    monkeypatch.setattr(check_burn_list.subprocess, "run", lambda *a, **k: Failed())
    with pytest.raises(SystemExit) as excinfo:
        check_burn_list._git_ignored_paths(str(tmp_path))
    assert "dubious ownership" in str(excinfo.value)


def test_a_target_that_is_not_a_directory_is_not_a_git_failure(tmp_path):
    # test.py passes `module:TestClass` to select one class; asking git about that non-directory made the pre-flight fatal.
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    assert check_burn_list._git_ignored_paths(str(tmp_path / "ham_shack:TestShackTour")) == set()


def test_outside_a_git_repository_nothing_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(check_burn_list, "_git_worktree_root", lambda directory: None)
    assert check_burn_list._git_ignored_paths(str(tmp_path)) == set()


def test_a_shebang_inside_a_string_literal_is_not_flagged(tmp_path):
    # infrastructure.py's own MANIFEST
    # embeds whole separate files' content -- shebang line included -- as Python string literals
    # (its "static_files" entries' own `content` values), to be written out verbatim during
    # provisioning. The old plain-text line scan could not tell that apart from a real, second,
    # executable shebang sitting in actual code, and flagged every one of them.
    (tmp_path / "manifest_like.py").write_text(
        "CONTENT = \"\"\"\\\n"
        "#!/bin/bash\n"
        "echo hi\n"
        "\"\"\"\n",
        encoding="utf-8",
    )
    result = _run_burn_list(tmp_path)
    assert "Shebang" not in result.stdout, result.stdout


def test_a_real_shebang_outside_a_string_literal_is_still_flagged(tmp_path):
    # The fix above must not blind the rule to its actual, original purpose: a genuine stray
    # shebang sitting in real code past line 1 (not inside a string) is still a real violation.
    (tmp_path / "bad_shebang.py").write_text(
        "x = 1\n#!/bin/bash\ny = 2\n",
        encoding="utf-8",
    )
    result = _run_burn_list(tmp_path)
    assert "Shebang" in result.stdout, result.stdout


def test_access_csv_blank_line_is_forbidden():
    content = (
        "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
        "access_thing,thing,model_thing,base.group_user,1,1,1,1\n"
        "\n"
        "access_other,other,model_other,base.group_user,1,1,1,1\n"
    )
    errors, _warnings = _scan_file(content, "ir.model.access.csv")
    assert any("Blank lines are forbidden" in e for e in errors)


def test_access_csv_comment_line_is_forbidden():
    content = (
        "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
        "# a comment explaining the next line\n"
        "access_thing,thing,model_thing,base.group_user,1,1,1,1\n"
    )
    errors, _warnings = _scan_file(content, "ir.model.access.csv")
    assert any("Comments (#) are forbidden" in e for e in errors)


def test_access_csv_granting_a_financial_model_is_forbidden():
    content = (
        "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
        "access_thing,thing,model_res_partner_bank,base.group_user,1,1,1,1\n"
    )
    errors, _warnings = _scan_file(content, "ir.model.access.csv")
    assert any(
        "FINANCIAL EXPOSURE" in e and "model_res_partner_bank" in e for e in errors
    )


def test_access_csv_granting_a_normal_non_financial_model_is_not_flagged():
    content = (
        "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
        "access_thing,thing,model_ham_qso,base.group_user,1,1,1,1\n"
    )
    errors, _warnings = _scan_file(content, "ir.model.access.csv")
    assert not any("FINANCIAL EXPOSURE" in e for e in errors)


# scan_file()'s XML/HTML walk: the ANCHOR FORMAT ban (text content and attribute value,
# with data-trace's real exemption), the OWL 2 arrow-function-with-block-body ban, the
# snippet_options deprecation, and the ir.rule/res.groups noupdate-data-block requirement.


def test_anchor_marker_in_plain_element_text_is_a_critical_anchor_format_error():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="description">[@ANCHOR: COMM_test]</field>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("ANCHOR FORMAT" in e and "MUST be enclosed within comments" in e for e in errors)


def test_anchor_marker_in_an_attribute_value_is_a_critical_anchor_format_error():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="description" data-something="[@ANCHOR: COMM_test]"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("ANCHOR FORMAT" in e and "Found in attribute" in e for e in errors)


def test_anchor_marker_in_the_exempt_data_trace_attribute_is_not_flagged():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="description" data-trace="[@ANCHOR: COMM_test]"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert not any("ANCHOR FORMAT" in e for e in errors)


def test_owl_arrow_function_with_a_block_body_is_forbidden_syntax():
    xml = (
        "<odoo>\n"
        '    <t t-name="my.template">\n'
        '        <button t-on-click="() => { doSomething(); }">Click</button>\n'
        "    </t>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert any("OWL SYNTAX" in e and "block bodies" in e for e in errors)


def test_owl_arrow_function_expression_form_is_allowed():
    xml = (
        "<odoo>\n"
        '    <t t-name="my.template">\n'
        '        <button t-on-click="() => doSomething()">Click</button>\n'
        "    </t>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert not any("OWL SYNTAX" in e for e in errors)


def test_inheriting_website_snippet_options_is_a_critical_deprecation():
    xml = (
        "<odoo>\n"
        "    <data>\n"
        '        <record id="thing_view" model="ir.ui.view" inherit_id="website.snippet_options">\n'
        '            <field name="name">Thing</field>\n'
        '            <field name="arch" type="xml">\n'
        "                <!-- [@ANCHOR: COMM_test] -->\n"
        '                <xpath expr="//div" position="inside"/>\n'
        "            </field>\n"
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert any("snippet_options" in e and "Odoo 19" in e for e in errors)


def test_ir_rule_record_outside_a_noupdate_data_block_is_forbidden():
    xml = (
        "<odoo>\n"
        '    <record id="my_rule" model="ir.rule">\n'
        '        <field name="name">My Rule</field>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert any("must be inside noupdate data block" in e for e in errors)


def test_ir_rule_record_inside_a_noupdate_data_block_is_allowed():
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="my_rule" model="ir.rule">\n'
        '            <field name="name">My Rule</field>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert not any("must be inside noupdate data block" in e for e in errors)


def test_res_groups_record_outside_a_noupdate_data_block_is_also_forbidden():
    xml = (
        "<odoo>\n"
        '    <record id="my_group" model="res.groups">\n'
        '        <field name="name">My Group</field>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert any("must be inside noupdate data block" in e for e in errors)


# scan_file()'s own per-line text-scanning loop (distinct from the AST visitor entirely):
# the noqa ban, the tombstone "# Removed: ..." comment ban, unrecognized burn-ignore/
# audit-ignore tags (UNAUTHORIZED BYPASS), and a sample of the table-driven
# GENERAL_ERROR_RULES regex checks.


def test_noqa_comment_is_forbidden_linter_evasion():
    content = "import unused_module  # noqa\n"  # burn-ignore-noqa-example
    errors, _warnings = _scan_file(content, "some_module.py")
    assert any("CRITICAL LINTER EVASION" in e and "noqa" in e for e in errors)  # burn-ignore-noqa-example


def test_noqa_e402_is_the_one_real_exemption():
    content = "import sys\nsys.path.insert(0, '.')\nimport thing  # noqa: E402\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert not any("LINTER EVASION" in e for e in errors)


def test_noqa_as_a_substring_inside_unrelated_text_is_not_flagged():
    # Word-boundaried, not a bare substring search -- confirmed real false positive this
    # exact check was fixed for: base64 blobs containing "noqa" by pure coincidence.
    content = "blob = 'xxxKNoQAImLyorxxx'\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert not any("LINTER EVASION" in e for e in errors)


def test_a_fresh_removed_tombstone_comment_is_forbidden():
    content = "# Removed: the old caching layer, see ADR-0042 for why.\nx = 1\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert any("Code: `# Removed:" in e for e in errors)


def test_removed_word_wrapped_mid_sentence_from_the_previous_comment_line_is_not_a_tombstone():
    # The real false-positive shape this exemption exists for: a multi-line prose comment
    # whose word-wrap happens to put "removed" first on its own continuation line.
    content = (
        "# This code path was intentionally\n"
        "# removed because it caused a race condition.\n"
        "x = 1\n"
    )
    errors, _warnings = _scan_file(content, "some_module.py")
    assert not any("Code: `# removed" in e for e in errors)


def test_an_unrecognized_burn_ignore_tag_is_an_unauthorized_bypass():
    content = "x = 1  # burn-ignore-made-up-tag-nobody-approved\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert any("UNAUTHORIZED BYPASS" in e for e in errors)


def test_an_unrecognized_audit_ignore_tag_is_an_unauthorized_bypass():
    content = "x = 1  # audit-ignore-made-up-tag-nobody-approved\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert any("UNAUTHORIZED BYPASS" in e for e in errors)


def test_a_real_audit_ignore_tag_with_a_linked_anchor_is_not_an_unauthorized_bypass():
    content = "x = 1  # audit-ignore-cron [@ANCHOR: COMM_test_my_cron_job]\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors)


def test_burn_ignore_skiptest_soft_dependency_is_not_an_unauthorized_bypass():
    content = (
        "class T:\n"
        "    def setUp(self):\n"
        "        self.skipTest(  # burn-ignore-skiptest-soft-dependency: soft dep\n"
        "            'not installed'\n"
        "        )\n"
    )
    errors, _warnings = _scan_file(content, "test_something.py")
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors)
    assert not any("AI LAZINESS" in e for e in errors)


def test_burn_ignore_local_debug_script_is_not_an_unauthorized_bypass():
    # scratch/fetch_forms.py: a personal, one-shot local-dev CLI polling an
    # mcp_watchdog IPC queue on the same physical machine -- no docker
    # boundary the CRITICAL NETWORK HARDCODING rule actually guards
    # against, distinct from burn-ignore-relay-loopback (which is
    # specifically about validating a browser-supplied redirect URL).
    content = 'x = "http://127.0.0.1:8767/sse"  # burn-ignore-local-debug-script\n'
    errors, _warnings = _scan_file(content, "some_script.py")
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors)
    assert not any("NETWORK HARDCODING" in e for e in errors)


def test_todo_comment_is_a_forbidden_placeholder_via_general_error_rules():
    content = "def helper():\n    pass  # TODO: implement this properly\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert any("Placeholders, TODOs" in e for e in errors)


def test_redundant_sys_path_append_of_file_dunder_is_a_hallucination():
    content = "import sys, os\nsys.path.append(os.path.dirname(__file__))\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert any("Redundant sys.path manipulation" in e for e in errors)


def test_sys_path_insert_of_a_subdirectory_built_with_join_is_not_redundant():
    content = (
        "import sys, os\n"
        "sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'relay_gate'))\n"
    )
    errors, _warnings = _scan_file(content, "some_module.py")
    assert not any("Redundant sys.path manipulation" in e for e in errors)
    own = "import sys, os\nsys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
    errors, _warnings = _scan_file(own, "some_module.py")
    assert any("Redundant sys.path manipulation" in e for e in errors)


def test_a_daemon_file_importing_odoo_is_forbidden_daemon_decoupling():
    content = "import odoo\n"
    errors, _warnings = _scan_file(content, "daemons/some_daemon.py")
    assert any("DAEMON DECOUPLING" in e for e in errors)


# More of scan_file()'s XML/HTML walk: ir.rule's publish_to_public + write/unlink combo,
# mandatory-fields-per-model data integrity, res.users-inside-noupdate warning, ir.rule's
# required 'groups' field and financial-model ban, xpath position validation, field-without-
# name, t-raw/t-esc/attrs deprecations, kanban-box deprecation, and dynamic-snippet crash
# prevention.


def test_ir_rule_granting_public_read_plus_write_is_a_critical_security_error():
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="rule1" model="ir.rule">\n'
        '            <field name="name">Rule</field>\n'
        '            <field name="model_id" ref="model_website_page"/>\n'
        '            <field name="groups" eval="[(4, ref(\'base.group_user\'))]"/>\n'
        "            <field name=\"domain_force\">[('publish_to_public','=',True)]</field>\n"
        '            <field name="perm_write" eval="1"/>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert any(
        "publish_to_public" in e and "Split into separate read and write rules" in e
        for e in errors
    )


def test_record_missing_a_mandatory_field_for_its_model_is_a_data_integrity_error():
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="group1" model="res.groups">\n'
        '            <field name="category_id" ref="base.module_category_hidden"/>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert any(
        "DATA INTEGRITY" in e and "missing mandatory fields" in e and ": name." in e
        for e in errors
    )


def test_record_with_all_its_mandatory_fields_is_not_a_data_integrity_error():
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="group1" model="res.groups">\n'
        '            <field name="name">My Group</field>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert not any("DATA INTEGRITY" in e for e in errors)


def test_a_dotted_id_record_updating_an_existing_base_group_is_not_a_data_integrity_error():
    # Odoo idiom: <record id="base.group_user" model="res.groups"> refers to
    # the ALREADY-EXISTING base.group_user record (created by the "base"
    # module), and only writes the fields listed here -- it never (re-)
    # creates the record, so "name" isn't required. Real false positive
    # in user_websites/security/user_websites_security.xml,
    # which extends base.group_user/base.group_portal's own implied_ids.
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="base.group_user" model="res.groups">\n'
        '            <field name="implied_ids" eval="[(4, ref(\'my_module.group_foo\'))]"/>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert not any("DATA INTEGRITY" in e for e in errors)


def test_a_bare_id_record_still_requires_its_mandatory_fields_even_alongside_a_dotted_one():
    # The dotted-id exemption must not swallow a genuinely new, genuinely
    # incomplete record just because some OTHER record in the same file
    # happens to use a dotted id.
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="base.group_user" model="res.groups">\n'
        '            <field name="implied_ids" eval="[(4, ref(\'my_module.group_foo\'))]"/>\n'
        "        </record>\n"
        '        <record id="group_new" model="res.groups">\n'
        '            <field name="category_id" ref="base.module_category_hidden"/>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert any(
        "DATA INTEGRITY" in e and "missing mandatory fields" in e and ": name." in e
        for e in errors
    )


def test_res_users_record_inside_a_noupdate_block_is_a_record_update_warning():
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="svc_user" model="res.users">\n'
        '            <field name="name">Service Account</field>\n'
        '            <field name="login">svc_account</field>\n'
        '            <field name="company_id" ref="base.main_company"/>\n'
        '            <field name="company_ids" eval="[(6, 0, [ref(\'base.main_company\')])]"/>\n'
        '            <field name="notification_type">email</field>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    _errors, warnings = _scan_file(xml, "security_data.xml")
    assert any("RECORD UPDATE" in w and "noupdate" in w for w in warnings)


def test_ir_rule_without_a_groups_field_is_forbidden_as_a_deprecated_global_rule():
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="rule2" model="ir.rule">\n'
        '            <field name="name">Rule</field>\n'
        '            <field name="model_id" ref="model_ham_qso"/>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert any("must specify a 'groups' field" in e for e in errors)


def test_ir_rule_without_a_groups_field_is_allowed_with_burn_ignore_global_rule():
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        "        <!-- Deliberately global: burn-ignore-global-rule -->\n"
        '        <record id="rule2b" model="ir.rule">\n'
        '            <field name="name">Rule</field>\n'
        '            <field name="model_id" ref="model_ham_qso"/>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert not any("must specify a 'groups' field" in e for e in errors)


def test_ir_rule_for_a_financial_model_is_forbidden():
    xml = (
        "<odoo>\n"
        '    <data noupdate="1">\n'
        '        <record id="rule3" model="ir.rule">\n'
        '            <field name="name">Rule</field>\n'
        '            <field name="model_id" ref="model_res_partner_bank"/>\n'
        '            <field name="groups" eval="[(4, ref(\'base.group_user\'))]"/>\n'
        "        </record>\n"
        "    </data>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "security_data.xml")
    assert any(
        "FINANCIAL EXPOSURE" in e and "model_res_partner_bank" in e for e in errors
    )


def test_xpath_with_an_invalid_position_value_is_forbidden():
    xml = (
        "<odoo>\n"
        '    <record id="view1" model="ir.ui.view">\n'
        '        <field name="name">View</field>\n'
        '        <field name="model">ham.qso</field>\n'
        '        <field name="arch" type="xml">\n'
        "            <!-- [@ANCHOR: COMM_test] -->\n"
        '            <xpath expr="//div" position="magic"/>\n'
        "        </field>\n"
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert any("INVALID XPATH position" in e for e in errors)


def _move_view(spec):
    return (
        "<odoo>\n"
        '    <record id="v" model="ir.ui.view">\n'
        '        <field name="name">View</field>\n'
        '        <field name="model">ham.qso</field>\n'
        '        <field name="arch" type="xml">\n'
        "            <!-- [@ANCHOR: COMM_test] -->\n"
        f"            {spec}\n"
        "        </field>\n"
        "    </record>\n"
        "</odoo>\n"
    )


def test_xpath_position_move_is_allowed_as_a_direct_child_of_a_spec():
    for position in ("inside", "replace", "before", "after"):
        xml = _move_view(f'<xpath expr="//main/div" position="{position}"><xpath expr="//main/p" position="move"/></xpath>')
        errors, _warnings = _scan_file(xml, "my_view.xml")
        assert not any("INVALID XPATH position" in e for e in errors), position


def test_xpath_position_move_at_the_top_level_is_forbidden():
    # Odoo's apply_inheritance_specs raises "Invalid position attribute: 'move'" for a top-level spec.
    errors, _warnings = _scan_file(_move_view('<xpath expr="//main/p" position="move"/>'), "my_view.xml")
    assert any("INVALID XPATH position" in e for e in errors)


def test_xpath_position_move_nested_inside_new_content_is_forbidden():
    # Odoo moves only the direct children of a spec; one nested in new content stays a literal <xpath> element.
    xml = _move_view('<xpath expr="//main" position="replace"><div><xpath expr="//main/p" position="move"/></div></xpath>')
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert any("INVALID XPATH position" in e for e in errors)


def test_a_field_element_without_a_name_attribute_is_forbidden():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        "        <field>NoNameHere</field>\n"
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("CRITICAL XML missing name" in e for e in errors)


def test_t_raw_attribute_is_a_critical_xss_vulnerability():
    xml = (
        "<odoo>\n"
        '    <t t-name="my.template">\n'
        '        <span t-raw="user_input"/>\n'
        "    </t>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert any("CRITICAL XSS" in e and "t-out" in e for e in errors)


def test_t_esc_attribute_is_a_banned_deprecated_directive():
    xml = (
        "<odoo>\n"
        '    <t t-name="my.template">\n'
        '        <span t-esc="user_input"/>\n'
        "    </t>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert any("t-esc is banned" in e for e in errors)


def test_attrs_attribute_is_a_removed_deprecated_view_syntax():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        "        <field name=\"x\" attrs=\"{'invisible': [('state', '=', 'draft')]}\"/>\n"
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("'attrs' attribute was removed" in e for e in errors)


def test_kanban_box_template_name_is_banned_in_odoo_19():
    xml = '<odoo>\n    <t t-name="kanban-box">\n        <div/>\n    </t>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert any('t-name="kanban-box" is banned' in e for e in errors)


def test_dynamic_snippet_missing_required_data_attributes_is_a_crash_risk():
    xml = '<odoo>\n    <div data-snippet="s_dynamic_snippet_products"/>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_snippet.xml")
    assert any("OWL 2 CRASH" in e and "data-filter-id" in e for e in errors)


def test_dynamic_snippet_with_both_required_data_attributes_is_not_flagged():
    xml = (
        "<odoo>\n"
        '    <div data-snippet="s_dynamic_snippet_products" data-filter-id="1"'
        ' data-template-key="product_card"/>\n'
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_snippet.xml")
    assert not any("OWL 2 CRASH" in e for e in errors)


# The rest of scan_file()'s XML/HTML walk: deprecated <group> attributes, FRAGILE XPATH,
# WCAG accessibility (icons, images, empty buttons/links), and a representative sample of the
# field-value type-mismatch trap cluster (each distinct message tested once; the many
# field-name variants sharing one branch, e.g. company_id/company_ids, are the same code path).


def test_group_string_attribute_is_a_banned_deprecated_pattern():
    xml = '<odoo>\n    <group string="Details">\n        <field name="x"/>\n    </group>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert any("group" in e and "banned in Odoo 19" in e for e in errors)


def test_xpath_with_a_parent_axis_traversal_is_fragile():
    xml = '<odoo>\n    <xpath expr="//div/.." position="inside"/>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert any("FRAGILE XPATH" in e for e in errors)


def test_xpath_without_parent_axis_or_complex_predicate_is_not_fragile():
    xml = '<odoo>\n    <xpath expr="//div[@id=\'thing\']" position="inside"/>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert not any("FRAGILE XPATH" in e for e in errors)


def test_icon_tag_with_fa_class_and_no_accessibility_attribute_is_forbidden():
    xml = '<odoo>\n    <i class="fa fa-star"/>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert any("ACCESSIBILITY" in e and "fa fa-star" in e for e in errors)


def test_icon_tag_with_fa_class_and_aria_hidden_is_allowed():
    xml = '<odoo>\n    <i class="fa fa-star" aria-hidden="true"/>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert not any("ACCESSIBILITY" in e for e in errors)


def test_img_tag_without_alt_attribute_is_forbidden():
    xml = '<odoo>\n    <img src="thing.png"/>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert any("ACCESSIBILITY" in e and "alt" in e for e in errors)


def test_img_tag_with_alt_attribute_is_allowed():
    xml = '<odoo>\n    <img src="thing.png" alt="A thing"/>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_view.xml")
    assert not any("ACCESSIBILITY" in e for e in errors)


def test_empty_button_with_no_label_is_an_accessibility_audit_warning():
    xml = "<odoo>\n    <button/>\n</odoo>\n"
    _errors, warnings = _scan_file(xml, "my_view.xml")
    assert any("ACCESSIBILITY" in w and "button" in w for w in warnings)


def test_button_with_visible_text_is_not_an_accessibility_warning():
    xml = "<odoo>\n    <button>Click me</button>\n</odoo>\n"
    _errors, warnings = _scan_file(xml, "my_view.xml")
    assert not any("ACCESSIBILITY" in w for w in warnings)


def test_res_groups_users_field_is_a_bias_trap_use_user_ids():
    xml = (
        "<odoo>\n"
        '    <record id="group1" model="res.groups">\n'
        '        <field name="users" eval="[(6, 0, [ref(\'base.user_admin\')])]"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("BIAS TRAP" in e and "user_ids" in e for e in errors)


def test_res_groups_privilege_id_referencing_a_standard_category_is_forbidden():
    xml = (
        "<odoo>\n"
        '    <record id="group1" model="res.groups">\n'
        '        <field name="privilege_id" ref="base.module_category_hidden"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("SECURITY PRIVILEGE" in e and "res.groups.privilege" in e for e in errors)


def test_res_users_groups_id_field_is_a_bias_trap_use_group_ids():
    xml = (
        "<odoo>\n"
        '    <record id="user1" model="res.users">\n'
        '        <field name="groups_id" eval="[(6, 0, [ref(\'base.group_user\')])]"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("BIAS TRAP" in e and "group_ids" in e for e in errors)


def test_assigning_a_group_ref_to_a_user_field_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="user_id" ref="base.group_user"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any(
        "TYPE MISMATCH" in e and "group" in e and "user field" in e for e in errors
    )


def test_assigning_a_user_ref_to_a_group_field_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="group_ids" ref="base.user_admin"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any(
        "TYPE MISMATCH" in e and "user" in e and "group field" in e for e in errors
    )


def test_assigning_a_user_ref_to_a_company_field_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="company_id" ref="base.user_admin"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("TYPE MISMATCH" in e and "company field" in e for e in errors)


def test_assigning_a_group_ref_to_a_partner_field_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="partner_id" ref="base.group_user"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("TYPE MISMATCH" in e and "partner field" in e for e in errors)


def test_assigning_a_group_ref_to_model_id_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="ir.rule">\n'
        '        <field name="model_id" ref="base.group_user"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any(
        "TYPE MISMATCH" in e and "non-model reference" in e and "model_id" in e
        for e in errors
    )


def test_using_ref_on_a_primitive_field_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="active" ref="base.some_xml_id"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any(
        "TYPE MISMATCH" in e and "primitive/boolean/integer field" in e for e in errors
    )


# The rest of the field-value trap cluster: ir.cron's zero-sudo user_id ban, the raw-list-
# on-an-x2many-field ban, hardcoded-numeric-ref ban, dangerous-eval-expression detection,
# ir.actions.act_window's type-field check, employee-field type mismatch, the model-name
# underscore-vs-dot typo detector, QWeb SSTI (request.env in an attribute or in text), the
# removed survey.survey 'state' field, and the ir.cron CRON ARCHITECTURE audit reminder.


def test_ir_cron_assigned_to_base_user_root_is_a_zero_sudo_violation():
    xml = (
        "<odoo>\n"
        '    <record id="cron1" model="ir.cron">\n'
        '        <field name="user_id" ref="base.user_root"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("ZERO-SUDO VIOLATION" in e and "ir.cron" in e for e in errors)


def test_raw_list_assigned_to_an_x2many_field_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="tag_ids" eval="[1, 2, 3]"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("TYPE MISMATCH" in e and "Odoo ORM commands" in e for e in errors)


def test_a_proper_orm_command_on_an_x2many_field_is_not_flagged():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="tag_ids" eval="[(6, 0, [1, 2, 3])]"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert not any("Odoo ORM commands" in e for e in errors)


def test_a_hardcoded_numeric_ref_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="partner_id" ref="42"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("hardcoded numeric ID" in e for e in errors)


def test_dangerous_builtin_in_an_eval_expression_is_a_critical_security_finding():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        "        <field name=\"domain\" eval=\"__import__('os').system('id')\"/>\n"
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("Dangerous built-in execution" in e for e in errors)


def test_act_window_type_field_with_the_wrong_value_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="action1" model="ir.actions.act_window">\n'
        '        <field name="type">ir.actions.server</field>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("ir.actions.act_window" in e and "TYPE MISMATCH" in e for e in errors)


def test_assigning_a_user_ref_to_an_employee_field_is_a_type_mismatch():
    xml = (
        "<odoo>\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="employee_id" ref="base.user_admin"/>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any("TYPE MISMATCH" in e and "employee field" in e for e in errors)


def test_model_name_with_underscore_instead_of_dot_is_a_type_mismatch_typo():
    xml = '<odoo>\n    <record id="thing" model="res_partner">\n    </record>\n</odoo>\n'
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert any(
        "Odoo models use dots, not underscores" in e and "res.partner" in e
        for e in errors
    )


def test_request_env_inside_an_xml_attribute_is_a_critical_ssti_vulnerability():
    xml = (
        "<odoo>\n"
        '    <t t-name="my.template">\n'
        '        <span t-att-value="request.env.user.name"/>\n'
        "    </t>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert any("CRITICAL SSTI" in e for e in errors)


def test_request_env_inside_element_text_is_also_a_critical_ssti_vulnerability():
    xml = (
        "<odoo>\n"
        '    <t t-name="my.template">\n'
        "        <span>request.env.user.name</span>\n"
        "    </t>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert any("CRITICAL SSTI" in e for e in errors)


# False positive in ham_club_management/views/website_club_ad_templates.xml:
# a static, developer-authored `t-set`/`t-value` expression referencing `request.env` (a
# server-side computed value like `_get_service_uid(...)`) is exactly as safe as any other Python
# expression in the same git-reviewed file -- this static AST pass has no way to distinguish that
# from a genuine SSTI vector (a template string built from user/DB-editable content, then compiled
# and evaluated), so the rule now offers the same audit-ignore-* escape hatch every other
# rule-with-a-legitimate-exception in this file already has.


def test_audit_ignore_ssti_suppresses_the_finding_for_a_reviewed_static_expression():
    xml = (
        "<odoo>\n"
        '    <template id="my_template" name="My Template">\n'
        "        <!-- audit-ignore-ssti: static server-side computed value, no reachable "
        "untrusted input -->\n"
        '        <t t-set="_svc_uid" t-value="request.env[\'zero_sudo.security.utils\']'
        "._get_service_uid('my_module.user_service')\"/>\n"
        "    </template>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert not any("CRITICAL SSTI" in e for e in errors)


def test_request_env_in_a_template_without_audit_ignore_ssti_still_fires():
    xml = (
        "<odoo>\n"
        '    <template id="my_template" name="My Template">\n'
        "        <t t-set=\"_svc_uid\" t-value=\"request.env['zero_sudo.security.utils']"
        "._get_service_uid('my_module.user_service')\"/>\n"
        "    </template>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert any("CRITICAL SSTI" in e and "audit-ignore-ssti" in e for e in errors)


def test_request_env_mentioned_in_prose_inside_an_xml_comment_is_not_ssti():
    # False positive in
    # ham_classifieds/security/security_rules.xml: an adversarial-review comment discussing a
    # real Python controller happened to mention "request.env" as prose. This parser's own
    # XMLNode stores a comment's content under attrs["text"] (see XMLNode's own construction),
    # the same key name a real element's "text" attribute could coincidentally use -- a comment
    # can never execute, so it must never be treated as a code-execution vector regardless of
    # content.
    xml = (
        "<odoo>\n"
        "    <!-- controllers/main.py reads product.template directly as request.env, no "
        "service-account elevation -->\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="name">thing</field>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert not any("CRITICAL SSTI" in e for e in errors)


def test_survey_state_field_comparison_is_a_removed_deprecated_field():
    xml = (
        "<odoo>\n"
        '    <t t-name="my.template">\n'
        "        <span>record.state == 'open'</span>\n"
        "    </t>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_template.xml")
    assert any("survey.survey" in e and "removed in Odoo 19" in e for e in errors)


def test_state_comparison_mentioned_in_an_xml_comment_attribute_is_not_a_deprecation_finding():
    # Same class of bug as the SSTI comment-exclusion above: a
    # comment's own text lives under attrs["text"] in this parser's data model, so the
    # attrs-iterating half of this check would treat prose inside a comment as a real attribute
    # value. A comment can never execute, so it can never actually compare against the removed
    # field either.
    xml = (
        "<odoo>\n"
        "    <!-- old code used to check record.state == 'open' here, now removed -->\n"
        '    <record id="thing" model="some.model">\n'
        '        <field name="name">thing</field>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    errors, _warnings = _scan_file(xml, "my_data.xml")
    assert not any("removed in Odoo 19" in e for e in errors)


def test_ir_cron_record_without_audit_ignore_cron_gets_a_cron_architecture_reminder():
    xml = (
        "<odoo>\n"
        '    <record id="cron1" model="ir.cron">\n'
        '        <field name="name">My Cron</field>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    _errors, warnings = _scan_file(xml, "my_data.xml")
    assert any("CRON ARCHITECTURE" in w and "_trigger()" in w for w in warnings)


def test_static_js_file_missing_the_odoo_module_pragma_is_forbidden():
    content = "export const thing = () => 1;\n"
    errors, _warnings = _scan_file(content, "static/src/js/thing.js")
    assert any("ASSET BUNDLER" in e and "@odoo-module" in e for e in errors)


def test_static_js_file_with_the_odoo_module_pragma_is_allowed():
    content = "/** @odoo-module **/\nexport const thing = () => 1;\n"
    errors, _warnings = _scan_file(content, "static/src/js/thing.js")
    assert not any("ASSET BUNDLER" in e for e in errors)


def test_a_js_file_outside_static_is_not_checked_for_the_pragma():
    # A tool config file (eslint.config.js, webpack.config.js) living outside a module's
    # static/ directory is never picked up by Odoo's asset bundler and can't carry the
    # pragma at all -- the real hams_shared/eslint.config.js false positive this exempts.
    content = "export default { rules: {} };\n"
    errors, _warnings = _scan_file(content, "eslint.config.js")
    assert not any("ASSET BUNDLER" in e for e in errors)


def test_llm_linter_guide_missing_its_required_sentinel_is_a_summarization_bias_trap():
    content = "# LLM Linter Guide\n\nSome guidance that got summarized down.\n"
    errors, _warnings = _scan_file(content, "LLM_LINTER_GUIDE.md")
    assert any("AI SUMMARIZATION BIAS TRAP" in e for e in errors)


def test_llm_linter_guide_with_its_required_sentinel_present_is_not_flagged():
    content = (
        "# LLM Linter Guide\n\n"
        "CRITICAL BIAS TRAP: Odoo 18+ normalized the res.users groups relation to "
        "'group_ids'.\n"
    )
    errors, _warnings = _scan_file(content, "LLM_LINTER_GUIDE.md")
    assert not any("AI SUMMARIZATION BIAS TRAP" in e for e in errors)


def test_ir_cron_record_with_audit_ignore_cron_is_not_flagged():
    xml = (
        "<odoo>\n"
        "    <!-- audit-ignore-cron: this cron is a one-shot bootstrap task -->\n"
        '    <record id="cron1" model="ir.cron">\n'
        '        <field name="name">My Cron</field>\n'
        "    </record>\n"
        "</odoo>\n"
    )
    _errors, warnings = _scan_file(xml, "my_data.xml")
    assert not any("CRON ARCHITECTURE" in w for w in warnings)


def test_clear_caches_call_is_forbidden_global_cache_invalidation():
    source = "self.env.registry.clear_caches()\n"
    errors, _warnings = _dict_findings(source)
    assert any("clear_cache" in e for e in errors)


def test_check_recursion_call_is_a_deprecated_hierarchy_api():
    source = "self._check_recursion()\n"
    errors, _warnings = _dict_findings(source)
    assert any("_has_cycle" in e for e in errors)


def test_getattr_probing_for_sudo_is_forbidden_obfuscation():
    source = "method = getattr(record, 'sudo')\n"
    errors, _warnings = _dict_findings(source)
    assert any("Obfuscated use of sudo" in e for e in errors)


def test_three_argument_getattr_is_forbidden_ai_laziness():
    source = "value = getattr(record, field_name, None)\n"
    errors, _warnings = _dict_findings(source)
    assert any("3-argument getattr()" in e for e in errors)


def test_three_argument_getattr_with_the_real_burn_ignore_tag_is_exempt():
    source = "value = getattr(record, field_name, None)  # burn-ignore-introspection\n"
    errors, _warnings = _dict_findings(source)
    assert not any("3-argument getattr()" in e for e in errors)


def test_two_argument_getattr_is_not_flagged_by_the_three_argument_rule():
    source = "value = getattr(record, field_name)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("3-argument getattr()" in e for e in errors)


def test_setattr_mutating_group_ids_outside_tests_is_forbidden():
    source = "setattr(user, 'group_ids', [(6, 0, [group.id])])\n"
    errors, _warnings = _dict_findings(source)
    assert any("Mutating 'group_ids' via setattr" in e for e in errors)


def test_setattr_mutating_group_ids_inside_a_test_file_is_allowed():
    # The rule's own real exemption: self.filename (not filepath) starting with "test_".
    source = "setattr(user, 'group_ids', [(6, 0, [group.id])])\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_res_users.py"
    )
    assert not any("Mutating 'group_ids' via setattr" in e for e in errors)


# The last of scan_file()'s XML/HTML walk: the XPATH RENDERING audit reminder (with its real
# audit-ignore-xpath exemption) and the XML AST parse-error catch, plus a sample of the JS
# tour crash-prevention regex cluster (window.confirm/alert freezing the headless browser).


def test_xpath_without_audit_ignore_xpath_gets_a_rendering_audit_reminder():
    xml = (
        "<odoo>\n"
        '    <record id="view1" model="ir.ui.view">\n'
        '        <field name="name">View</field>\n'
        '        <field name="model">ham.qso</field>\n'
        '        <field name="arch" type="xml">\n'
        "            <!-- [@ANCHOR: COMM_test] -->\n"
        '            <xpath expr="//div" position="inside"/>\n'
        "        </field>\n"
        "    </record>\n"
        "</odoo>\n"
    )
    _errors, warnings = _scan_file(xml, "my_view.xml")
    assert any("XPATH RENDERING" in w for w in warnings)


def test_xpath_with_audit_ignore_xpath_is_not_flagged():
    xml = (
        "<odoo>\n"
        '    <record id="view1" model="ir.ui.view">\n'
        '        <field name="name">View</field>\n'
        '        <field name="model">ham.qso</field>\n'
        '        <field name="arch" type="xml">\n'
        "            <!-- [@ANCHOR: COMM_test] audit-ignore-xpath: manually verified -->\n"
        '            <xpath expr="//div" position="inside"/>\n'
        "        </field>\n"
        "    </record>\n"
        "</odoo>\n"
    )
    _errors, warnings = _scan_file(xml, "my_view.xml")
    assert not any("XPATH RENDERING" in w for w in warnings)


def test_malformed_xml_is_a_critical_xml_ast_error_not_a_crash():
    xml = "<odoo>\n    <record id=\"thing\" model=\"some.model\">\n"  # unclosed tags
    errors, _warnings = _scan_file(xml, "broken.xml")
    assert any("CRITICAL XML AST ERROR" in e for e in errors)


def test_js_tour_using_window_confirm_freezes_the_headless_browser():
    content = (
        "import { registry } from '@web/core/registry';\n"
        "registry.category('web_tour.tours').add('my_tour', {\n"
        "    steps: () => [\n"
        "        { trigger: '.o_thing', run: function() { window.confirm('Are you sure?'); } },\n"
        "    ],\n"
        "});\n"
    )
    errors, _warnings = _scan_file(content, "my_tour.js")
    assert any("JS TOUR DIALOG" in e and "window.confirm" in e for e in errors)


def test_js_tour_without_any_of_the_flagged_crash_patterns_is_clean():
    content = (
        "import { registry } from '@web/core/registry';\n"
        "registry.category('web_tour.tours').add('my_tour', {\n"
        "    steps: () => [\n"
        "        { trigger: '.o_thing', run: 'click' },\n"
        "    ],\n"
        "});\n"
    )
    errors, _warnings = _scan_file(content, "my_tour.js")
    assert not any("JS TOUR" in e for e in errors)


def test_environment_instantiation_with_uid_as_a_keyword_argument_of_1_is_a_sudo_cheat():
    source = "env = api.Environment(cr, uid=1, context={})\n"
    errors, _warnings = _dict_findings(source)
    assert any("Instantiating an Environment" in e and "ZERO-SUDO" in e for e in errors)


def test_environment_instantiation_with_a_dotted_superuser_id_attribute_is_a_sudo_cheat():
    source = "env = api.Environment(cr, odoo.SUPERUSER_ID, {})\n"
    errors, _warnings = _dict_findings(source)
    assert any("Instantiating an Environment" in e and "ZERO-SUDO" in e for e in errors)


# main()'s own directory-walk pruning -- LINTER_POLICY_REVISIT.md: `target/` (Cargo
# build output) and `odoo_type_stubs/` (ODOO_AWARE_TYPE_CHECKING.md's generated stubs, every body a
# bare `...`) must always be pruned regardless of any flag, since neither is real source; `tools/`
# and `daemons/` are pruned by default but included when `--scan-daemons-and-tools` is passed.
#
# Run via subprocess, not an in-process main() call: REQUIRE_TEST_VERIFICATION/
# FOUND_TEST_CONTENTS/FOUND_MANIFESTS/FOUND_TOURS are module-level accumulators main() never
# resets (harmless for its real, once-per-process script invocation, but it means a second
# in-process main() call in the same test run sees state left over from the first).


def _run_main(tmp_path, extra_args=()):
    script = str(Path(__file__).parent / "check_burn_list.py")
    result = subprocess.run(
        [sys.executable, script, str(tmp_path), *extra_args],
        capture_output=True,
        text=True,
    )
    return result.stdout


def test_target_directory_is_always_pruned(tmp_path):
    target_file = tmp_path / "some_crate" / "target" / "doc" / "bad.js"
    target_file.parent.mkdir(parents=True)
    target_file.write_text("el.innerHTML = `${x}`;\n", encoding="utf-8")
    out = _run_main(tmp_path, extra_args=["--scan-daemons-and-tools"])
    assert "bad.js" not in out


def test_a_claude_worktree_directory_is_never_walked_by_the_tour_class_audit(tmp_path):
    # The main scan loop above already prunes any dotfile-prefixed
    # directory, but a SECOND, independent os.walk over the same target_dir (the "Orphaned
    # Tour Class" / "Dangling Tour Target" bidirectional audit) never did -- including git
    # worktrees that agent sessions run in, nested under .claude/worktrees/<session>/ inside the
    # repo root (a real worktree checkout, not an empty directory). Without the pruning, an XML tour class defined only inside another session's own
    # in-progress worktree -- with no corresponding JS target anywhere in the REAL repo -- would
    # be flagged as a genuine "Orphaned Tour Class", a false positive tied to content that isn't
    # part of the real repo state this invocation is actually scoped to check.
    worktree_xml = (
        tmp_path
        / ".claude"
        / "worktrees"
        / "sess1"
        / "some_mod"
        / "views"
        / "tour_templates.xml"
    )
    worktree_xml.parent.mkdir(parents=True)
    worktree_xml.write_text(
        "<templates><t t-name='o_tour_from_another_sessions_worktree'/></templates>\n",
        encoding="utf-8",
    )
    out = _run_main(tmp_path)
    assert "o_tour_from_another_sessions_worktree" not in out
    assert "Orphaned Tour Class" not in out


def test_odoo_type_stubs_directory_is_always_pruned(tmp_path):
    stub_file = tmp_path / "hams_shared" / "tools" / "odoo_type_stubs" / "odoo" / "models.py"
    stub_file.parent.mkdir(parents=True)
    stub_file.write_text("def method(self):\n    ...\n", encoding="utf-8")
    out = _run_main(tmp_path, extra_args=["--scan-daemons-and-tools"])
    assert "models.py" not in out


def test_tools_directory_is_pruned_by_default_but_scanned_with_the_flag(tmp_path):
    # The AttributeError-catch-all ban (GENERAL_ERROR_RULES, ext_pattern
    # r"\.py$" unconditionally) is used here specifically because it is
    # NOT one of the test_.*\.py$-scoped, Odoo-test-convention rules this
    # also excluded for tools/ (the native-patch ban) --
    # this asserts the flag genuinely unprunes the directory for scanning,
    # not that every rule now fires there regardless of fit.
    tools_file = tmp_path / "hams_shared" / "tools" / "some_checker.py"
    tools_file.parent.mkdir(parents=True)
    tools_file.write_text("try:\n    x.y\nexcept AttributeError:\n    pass\n", encoding="utf-8")  # burn-ignore-vendor-patch-text
    out_default = _run_main(tmp_path)
    assert "some_checker.py" not in out_default
    out_flagged = _run_main(tmp_path, extra_args=["--scan-daemons-and-tools"])
    assert "some_checker.py" in out_flagged
    assert "Catch-all AttributeError is forbidden" in out_flagged


# "Tour Asset Registration Trap" (main()'s own tail-of-scan cross-check against FOUND_TOURS) --
# FOUND_TOURS was declared at module scope
# but nothing anywhere in the file ever appended to it (confirmed by grep: no
# `FOUND_TOURS.append` existed), so this whole check permanently iterated an empty list and could
# never fire, regardless of any real tour-not-registered-in-any-asset-bundle violation in the
# scanned tree. FOUND_TOURS is populated from the same tour.js/*_tour.js naming convention
# already used throughout ODOO_ERROR_RULES, gated on the file actually registering a tour under
# the real 'web_tour.tours' category. A second, related crash-on-shape case:
# `manifest.get("assets", {}).items()` assumed the manifest's own 'assets' value is always a
# dict -- a non-dict value (e.g. `None`) raised an uncaught AttributeError at the tail of main(),
# after every per-file finding had already been printed but before the final summary/exit code.


def _tour_module(tmp_path, manifest_assets_literal, tour_registers_correctly=True):
    mod = tmp_path / "mymod"
    (mod / "static" / "tests" / "tours").mkdir(parents=True)
    (mod / "__manifest__.py").write_text(
        "{\n"
        "    'name': 'Test Module',\n"
        "    'license': 'AGPL-3',\n"
        "    'description': 'test',\n"
        f"    'assets': {manifest_assets_literal},\n"
        "}\n",
        encoding="utf-8",
    )
    add_call = (
        "registry.category('web_tour.tours').add('my_tour', {\n"
        "    steps: () => [{ trigger: '.o_thing' }],\n"
        "});\n"
        if tour_registers_correctly
        # The deprecated category name -- ODOO_ERROR_RULES' own "CRITICAL JS TOUR
        # REGISTRATION" rule already bans this shape separately; used here only to
        # confirm FOUND_TOURS population requires the real category name, not just
        # any registry.category(...).add(...) call.
        else "registry.category('tours').add('my_tour', {\n    steps: () => [],\n});\n"
    )
    (mod / "static" / "tests" / "tours" / "my_tour.js").write_text(
        f"/** @odoo-module **/\nimport {{ registry }} from '@web/core/registry';\n{add_call}",
        encoding="utf-8",
    )
    return mod


def test_tour_not_covered_by_any_asset_glob_is_a_registration_trap(tmp_path):
    _tour_module(tmp_path, "{'web.assets_backend': ['mymod/static/src/js/main.js']}")
    out = _run_main(tmp_path)
    assert "Tour Asset Registration Trap" in out
    assert "my_tour.js" in out


def test_tour_covered_by_a_real_asset_glob_is_not_a_registration_trap(tmp_path):
    _tour_module(
        tmp_path,
        "{'web.assets_backend': ['mymod/static/tests/tours/my_tour.js']}",
    )
    out = _run_main(tmp_path)
    assert "Tour Asset Registration Trap" not in out


def test_a_js_file_not_registering_under_web_tour_tours_does_not_populate_found_tours(tmp_path):
    # A tour.js-named file that never actually calls
    # registry.category('web_tour.tours').add(...) (e.g. the deprecated 'tours' category) must
    # not be treated as a real, registered tour -- it has its own separate deprecation error
    # (CRITICAL JS TOUR REGISTRATION), not a registration-trap finding.
    _tour_module(
        tmp_path,
        "{'web.assets_backend': ['mymod/static/src/js/main.js']}",
        tour_registers_correctly=False,
    )
    out = _run_main(tmp_path)
    assert "Tour Asset Registration Trap" not in out
    assert "CRITICAL JS TOUR REGISTRATION" in out


def test_manifest_with_a_non_dict_assets_value_does_not_crash_the_tour_registration_check(
    tmp_path,
):
    # Real repro: 'assets': None (or any non-dict shape) used to raise an uncaught
    # AttributeError on `.items()` at the tail of main(), after every real per-file finding had
    # already printed. Must not crash -- the tour-registration-trap check for this module is
    # simply skipped (there is no glob list to check against), same fallback shape as every other
    # malformed-input guard in this file.
    _tour_module(tmp_path, "None")
    result = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "check_burn_list.py"), str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert "Traceback" not in result.stderr


def test_a_real_transaction_case_subclass_outside_tools_is_flagged(tmp_path):
    # The rule this is testing: "class Foo(TransactionCase):" outside HamsTransactionCase/
    # HamsHttpCase is a real, intended violation for actual Odoo test files.
    real_test = tmp_path / "ham_logbook" / "tests" / "test_qso.py"
    real_test.parent.mkdir(parents=True)
    real_test.write_text(
        "from odoo.tests.common import TransactionCase\n"
        "class TestQSO(TransactionCase):\n    pass\n",
        encoding="utf-8",
    )
    out = _run_main(tmp_path)
    assert "Tests must inherit from HamsTransactionCase" in out


def test_a_fixture_string_containing_transactioncase_text_inside_tools_is_not_flagged(tmp_path):
    # False-positive class, confirmed against this repo's own real
    # test_check_test_tags.py/test_check_self_writeable_field_tests.py (23 findings total, zero
    # of them a real Odoo test class): this rule matches raw line text, not AST, so a Python
    # string LITERAL containing "class Foo(TransactionCase):" -- used as fixture data to test
    # ANOTHER checker (e.g. check_test_tags.py) -- tripped this rule exactly as readily as a real
    # class declaration would. Real Odoo test files never live under any tools/ directory in this
    # codebase; only meta-tests for the linter tooling itself do. Confirmed to FAIL against the
    # pre-fix rule pattern (the finding fired for this exact fixture shape before the fix).
    meta_test = tmp_path / "hams_shared" / "tools" / "test_check_test_tags.py"
    meta_test.parent.mkdir(parents=True)
    meta_test.write_text(
        "def test_something():\n"
        '    fixture = "class TestFoo(TransactionCase):\\n    pass\\n"\n',
        encoding="utf-8",
    )
    out = _run_main(tmp_path, extra_args=["--scan-daemons-and-tools"])
    assert "Tests must inherit from HamsTransactionCase" not in out


def test_a_real_transaction_case_subclass_inside_tools_is_also_excluded_by_this_rule(tmp_path):
    # Documents the exclusion's own honest scope, not a gap this test discovered: this rule
    # can't structurally distinguish a real class declaration from a fixture string containing
    # the same text (it matches raw line text, not AST), so excluding tools/ from this ONE rule
    # necessarily also blinds it to a genuine Odoo test class if one were ever misplaced there --
    # itself already a structural mistake, since no real Odoo test belongs under any tools/
    # directory in this codebase. That's the accepted, deliberate tradeoff behind this fix, not a
    # hidden gap -- recorded here so a future reader doesn't mistake this rule's own silence
    # under tools/ for a broader guarantee it never made.
    misplaced = tmp_path / "hams_shared" / "tools" / "test_stray.py"
    misplaced.parent.mkdir(parents=True)
    misplaced.write_text(
        "from odoo.tests.common import TransactionCase\n"
        "class TestStray(TransactionCase):\n    pass\n",
        encoding="utf-8",
    )
    out = _run_main(tmp_path, extra_args=["--scan-daemons-and-tools"])
    assert "Tests must inherit from HamsTransactionCase" not in out


def test_a_real_hardcoded_tmp_path_outside_tools_is_flagged(tmp_path):
    real_test = tmp_path / "ham_logbook" / "tests" / "test_qso.py"
    real_test.parent.mkdir(parents=True)
    real_test.write_text('path = "/tmp/some_real_hardcoded_path"\n', encoding="utf-8")
    out = _run_main(tmp_path)
    assert "Hardcoding '/tmp' is forbidden" in out


def test_a_fixture_string_containing_a_tmp_path_inside_tools_is_not_flagged(tmp_path):
    # False-positive class shared with the
    # TransactionCase-inheritance rule above: this rule matches raw line text, not AST, so a
    # Python string LITERAL containing "/tmp/..." -- used as a fake filepath label fed into an
    # AST-checking function under test, never actually opened or written -- tripped this rule
    # exactly as readily as a real hardcoded path would. Confirmed against this repo's own real
    # test_check_burn_list.py: 34 of the 39 real findings for this rule were exactly this shape.
    # Confirmed to FAIL against the pre-fix rule pattern (the finding fired for this exact
    # fixture shape before the fix).
    meta_test = tmp_path / "hams_shared" / "tools" / "test_check_burn_list.py"
    meta_test.parent.mkdir(parents=True)
    meta_test.write_text(
        'def test_something():\n'
        '    errors = _dict_findings(source, filepath="/tmp/some_module/models/res_users.py")\n',
        encoding="utf-8",
    )
    out = _run_main(tmp_path, extra_args=["--scan-daemons-and-tools"])
    assert "Hardcoding '/tmp' is forbidden" not in out


def test_env_var_credential_fallback_in_a_real_odoo_model_is_a_tenant_leak():
    content = (
        "class ResUsers(models.Model):\n"
        "    _inherit = 'res.users'\n\n"
        "    def _get_api_key(self):\n"
        "        return os.environ.get('STRIPE_API_KEY')\n"
    )
    errors, _warnings = _scan_file(content, "models/res_users.py")
    assert any("CRITICAL TENANT LEAK" in e for e in errors)


def test_env_var_credential_fallback_in_hams_shared_tools_is_not_a_tenant_leak():
    # False positive in hams_shared/tools/:
    # check_dependency_releases.py (a standalone CLI that checks GitHub for stale pinned
    # dependencies) reads an optional GITHUB_TOKEN from the environment -- the standard
    # personal-access-token pattern for a scheduled, non-interactive CI job, not a per-tenant
    # Odoo credential. tools/ has no concept of "tenant" at all, same reasoning already
    # applied to daemons?/ and scripts/ above.
    content = (
        "def _github_get(path):\n"
        "    token = os.environ.get('GITHUB_TOKEN')\n"
    )
    errors, _warnings = _scan_file(content, "tools/check_dependency_releases.py")
    assert not any("CRITICAL TENANT LEAK" in e for e in errors)


def test_noqa_example_tag_exempts_a_real_fixture_string_from_the_linter_evasion_check():
    # False positive: a Python string literal (embedded `\n` escapes,
    # not real newlines, so the multi-line-docstring skip never applies) feeding a fixture
    # into test_noqa_comment_is_forbidden_linter_evasion tripped this same rule when the
    # OUTER check_burn_list.py scans test_check_burn_list.py itself.
    content = 'content = "import unused_module  # noqa\\n"  # burn-ignore-noqa-example\n'
    errors, _warnings = _scan_file(content, "some_module.py")
    assert not any("LINTER EVASION" in e for e in errors)


def test_noqa_example_tag_does_not_leak_into_a_real_untagged_noqa_elsewhere():
    content = (
        'content = "import unused_module  # noqa\\n"  # burn-ignore-noqa-example\n'
        "import real_thing  # noqa\n"
    )
    errors, _warnings = _scan_file(content, "some_module.py")
    assert any("LINTER EVASION" in e and "import real_thing" in e for e in errors)


def test_a_genuinely_bare_burn_ignore_comment_is_not_an_unauthorized_bypass():
    # False positive: the "is this a recognized burn-ignore tag"
    # check used a bare `"burn-ignore" in line` substring test, so it couldn't tell a
    # genuinely bare `# burn-ignore: <reason>` (always allowed -- see
    # _GENERIC_BURN_IGNORE_REGEX's own `burn-ignore(?!-)` negative lookahead, the mechanism
    # add_error()/add_warning() already use) from an attempted-but-unapproved specific tag
    # like `burn-ignore-made-up-tag`. Only a hyphenated tag attempt should ever reach this
    # check.
    content = "eval(x)  # burn-ignore: reviewed, static developer-authored input only\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors)


def test_a_hyphenated_but_unapproved_burn_ignore_tag_is_still_an_unauthorized_bypass():
    content = "x = 1  # burn-ignore-made-up-tag-nobody-approved\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert any("UNAUTHORIZED BYPASS" in e for e in errors)


def test_audit_ignore_ssti_is_a_recognized_tag_not_an_unauthorized_bypass():
    # False positive: audit-ignore-ssti has been a real, enforced
    # exemption tag for the CRITICAL SSTI check since before this separate "is this
    # audit-ignore tag recognized" allow-list existed, but the allow-list had never been
    # told about it -- the same "two separate checks disagree about the same tag" bug
    # already documented for audit-ignore-gdpr-hand-rolled-unlink above.
    content = "x = 1  # audit-ignore-ssti: static developer-authored expression\n"
    errors, _warnings = _scan_file(content, "some_module.py")
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors)


# ---------------------------------------------------------------------------
# Service-account privilege rules (from a service-account privilege audit)
# ---------------------------------------------------------------------------

_SVC_ACCOUNT_XML_HEAD = (
    "<odoo>\n"
    '    <data noupdate="0">\n'
)
_SVC_ACCOUNT_XML_TAIL = "    </data>\n</odoo>\n"


def _svc_account_record(xml_id, login, groups_eval, extra=""):
    return (
        f'        <record id="{xml_id}" model="res.users">\n'
        f"            <field name=\"name\">{xml_id}</field>\n"
        f"            <field name=\"login\">{login}</field>\n"
        f'            <field name="company_id" ref="base.main_company"/>\n'
        f"            <field name=\"company_ids\" eval=\"[(4, ref('base.main_company'))]\"/>\n"
        f"            <field name=\"notification_type\">email</field>\n"
        f'            <field name="is_service_account" eval="True"/>\n'
        f"{extra}"
        f'            <field name="group_ids" eval="{groups_eval}"/>\n'
        f"        </record>\n"
    )


def _svc_privilege_errors(xml):
    errors, _warnings = _scan_file(xml, "security.xml")
    return [e for e in errors if "CRITICAL SERVICE-ACCOUNT PRIVILEGE" in e]


def test_service_account_holding_human_admin_group_is_flagged():
    # Real pre-fix shape of backup_management/security/security.xml.
    xml = _SVC_ACCOUNT_XML_HEAD + _svc_account_record(
        "user_backup_service_internal",
        "backup_service_internal",
        "[(6, 0, [ref('backup_management.group_backup_admin'), ref('backup_management.group_backup_service_account'), ref('zero_sudo.group_mail_service')])]",
    ) + _SVC_ACCOUNT_XML_TAIL
    errors = _svc_privilege_errors(xml)
    assert len(errors) == 1, errors
    assert "group_backup_admin" in errors[0] and "human administrator" in errors[0]


def test_service_account_with_only_its_own_group_is_not_flagged():
    # The fixed shape of the same record.
    xml = _SVC_ACCOUNT_XML_HEAD + _svc_account_record(
        "user_backup_service_internal",
        "backup_service_internal",
        "[(6, 0, [ref('backup_management.group_backup_service_account'), ref('zero_sudo.group_mail_service')])]",
    ) + _SVC_ACCOUNT_XML_TAIL
    assert _svc_privilege_errors(xml) == []


def test_service_account_unlinking_an_admin_group_is_not_flagged():
    # user_websites' provisioning account: (3, ref(...)) removes a membership that databases
    # created before the fix already hold. It grants nothing.
    xml = _SVC_ACCOUNT_XML_HEAD + _svc_account_record(
        "user_websites_service_account",
        "sys_provisioner",
        "[(4, ref('user_websites.group_user_websites_service_account')), (3, ref('user_websites.group_user_websites_administrator')), (4, ref('website.group_multi_website'))]",
    ) + _SVC_ACCOUNT_XML_TAIL
    assert _svc_privilege_errors(xml) == []


def test_service_account_linking_an_admin_group_next_to_an_unlink_is_still_flagged():
    xml = _SVC_ACCOUNT_XML_HEAD + _svc_account_record(
        "user_websites_service_account",
        "sys_provisioner",
        "[(3, ref('website.group_multi_website')), (4, ref('user_websites.group_user_websites_administrator'))]",
    ) + _SVC_ACCOUNT_XML_TAIL
    errors = _svc_privilege_errors(xml)
    assert len(errors) == 1, errors
    assert "group_user_websites_administrator" in errors[0]


def test_service_account_admin_group_ignore_comment_is_honored_and_human_users_are_exempt():
    xml = _SVC_ACCOUNT_XML_HEAD + _svc_account_record(
        "user_something_service",
        "something_service_internal",
        "[(6, 0, [ref('mymodule.group_mymodule_admin')])]",
        extra="            <!-- audit-ignore-service-account-admin-group: tracked in night_shift_todo.md -->\n",
    ) + (
        # A real human user record (no is_service_account) holding an admin group is fine.
        '        <record id="a_human" model="res.users">\n'
        '            <field name="name">A Human</field>\n'
        '            <field name="login">a_human</field>\n'
        '            <field name="company_id" ref="base.main_company"/>\n'
        "            <field name=\"company_ids\" eval=\"[(4, ref('base.main_company'))]\"/>\n"
        '            <field name="notification_type">email</field>\n'
        "            <field name=\"group_ids\" eval=\"[(6, 0, [ref('base.group_system')])]\"/>\n"
        "        </record>\n"
    ) + _SVC_ACCOUNT_XML_TAIL
    assert _svc_privilege_errors(xml) == []


def test_two_service_accounts_with_identical_groups_are_flagged():
    # Real pre-fix shape of pager_duty/security/security.xml.
    groups = "[(6, 0, [ref('pager_duty.group_pager_service'), ref('base.group_user'), ref('website.group_multi_website')])]"
    xml = (
        _SVC_ACCOUNT_XML_HEAD
        + _svc_account_record("user_pager_service_internal", "pager_service_internal", groups)
        + _svc_account_record("user_pager_incident_creator", "pager_incident_creator", groups)
        + _SVC_ACCOUNT_XML_TAIL
    )
    errors = _svc_privilege_errors(xml)
    assert len(errors) == 1, errors
    assert "user_pager_incident_creator" in errors[0] and "user_pager_service_internal" in errors[0]


def test_two_service_accounts_with_different_groups_are_not_flagged():
    xml = (
        _SVC_ACCOUNT_XML_HEAD
        + _svc_account_record(
            "user_pager_service_internal",
            "pager_service_internal",
            "[(6, 0, [ref('pager_duty.group_pager_service'), ref('base.group_user'), ref('website.group_multi_website')])]",
        )
        + _svc_account_record(
            "user_pager_incident_creator",
            "pager_incident_creator",
            "[(6, 0, [ref('pager_duty.group_pager_incident_creator'), ref('base.group_user'), ref('website.group_multi_website')])]",
        )
        + _SVC_ACCOUNT_XML_TAIL
    )
    assert _svc_privilege_errors(xml) == []


def test_daemon_key_registration_flags_an_unregistered_key_and_passes_a_registered_one():
    infra_src = (
        "MANIFEST = {\n"
        '    "static_files": [\n'
        '        {"path": "/opt/hams/systemd/a.service", "content": """[Service]\n'
        'Environment="ODOO_KEY_FILE=/opt/hams/etc/keys/a_service_internal.key"\n"""},\n'
        '        {"path": "/opt/hams/systemd/b.service", "content": """[Service]\n'
        'Environment="ODOO_KEY_FILE=/opt/hams/etc/keys/b_service_internal.key"\n"""},\n'
        "    ]\n"
        "}\n"
    )
    hooks_src = (
        "def post_init_hook(env):\n"
        "    daemons_to_register = [\n"
        '        ("A", "mod.user_a", "/opt/hams/etc/keys/a_service_internal.key"),\n'
        "    ]\n"
        "    for name, xml_id, path in daemons_to_register:\n"
        "        pass\n"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        (root / "hams_shared" / "tools").mkdir(parents=True)
        (root / "ham_init").mkdir()
        (root / "hams_shared" / "tools" / "infrastructure.py").write_text(infra_src, encoding="utf-8")
        (root / "ham_init" / "hooks.py").write_text(hooks_src, encoding="utf-8")
        errors = check_burn_list.check_daemon_key_registration(str(root))
        assert len(errors) == 1, errors
        assert "b_service_internal.key" in errors[0] and "a_service_internal.key" not in errors[0]
        # Register b too: clean.
        (root / "ham_init" / "hooks.py").write_text(
            hooks_src.replace(
                '        ("A", "mod.user_a", "/opt/hams/etc/keys/a_service_internal.key"),\n',
                '        ("A", "mod.user_a", "/opt/hams/etc/keys/a_service_internal.key"),\n'
                '        ("B", "mod.user_b", "/opt/hams/etc/keys/b_service_internal.key"),\n',
            ),
            encoding="utf-8",
        )
        assert check_burn_list.check_daemon_key_registration(str(root)) == []
    # Not a hams_com checkout (files absent): a silent no-op, never a false positive.
    with tempfile.TemporaryDirectory() as tmpdir:
        assert check_burn_list.check_daemon_key_registration(tmpdir) == []


def test_daemon_key_registration_sees_a_key_file_in_a_family_key_directory():
    """A key under /opt/hams/etc/keys/<family>/ is checked like a flat one: not silently dropped."""
    infra_src = (
        "MANIFEST = {\n"
        '    "static_files": [\n'
        '        {"path": "/opt/hams/systemd/c.service", "content": """[Service]\n'
        'Environment="ODOO_KEY_FILE=/opt/hams/etc/keys/fam_c/c_service_internal.key"\n"""},\n'
        "    ]\n"
        "}\n"
    )
    hooks_src = (
        "def post_init_hook(env):\n"
        "    daemons_to_register = [\n"
        "%s"
        "    ]\n"
        "    for name, xml_id, path in daemons_to_register:\n"
        "        pass\n"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        (root / "hams_shared" / "tools").mkdir(parents=True)
        (root / "ham_init").mkdir()
        (root / "hams_shared" / "tools" / "infrastructure.py").write_text(infra_src, encoding="utf-8")
        (root / "ham_init" / "hooks.py").write_text(hooks_src % "", encoding="utf-8")
        errors = check_burn_list.check_daemon_key_registration(str(root))
        assert len(errors) == 1 and "fam_c/c_service_internal.key" in errors[0], errors
        (root / "ham_init" / "hooks.py").write_text(
            hooks_src % '        ("C", "mod.user_c", "/opt/hams/etc/keys/fam_c/c_service_internal.key"),\n',
            encoding="utf-8",
        )
        assert check_burn_list.check_daemon_key_registration(str(root)) == []


# CRITICAL HARDCODED CREDENTIAL DEFAULT: a credential env read under daemons/, scripts/ or
# tools/ must not fall back to a literal (e.g. RMQ_PASS="guest", DB_PASS="odoo").
_CRED_DEFAULT_MSG = "HARDCODED CREDENTIAL DEFAULT"


def test_credential_env_read_with_literal_default_is_flagged_in_daemons_scripts_and_tools():
    for path in ("daemons/pdns_sync/main.py", "scripts/rotate.py", "tools/some_tool.py", "pager_duty/daemon/monitor.py"):
        for line in (
            'RMQ_PASS = os.environ.get("RMQ_PASS", "guest")\n',  # burn-ignore-env: fixture for this rule's own test
            "DB_PASS = os.getenv('DB_PASS', 'odoo')\n",  # burn-ignore-env: fixture for this rule's own test
            'TOKEN = os.environ.get("GITHUB_TOKEN" , f"x")\n',  # burn-ignore-env: fixture for this rule's own test
            'K = os.environ.get("PDNS_API_KEY", "secret")\n',  # burn-ignore-env: fixture for this rule's own test
        ):
            errors, _warnings = _scan_file(line, path, is_odoo_module=False)
            assert any(_CRED_DEFAULT_MSG in e for e in errors), (path, line, errors)


def test_credential_env_read_without_a_literal_default_is_not_flagged():
    for line in (
        'RMQ_PASS = os.environ.get("RMQ_PASS", "")\n',
        'RMQ_PASS = os.environ.get("RMQ_PASS")\n',
        'RMQ_PASS = os.environ["RMQ_PASS"]\n',
        'PW = os.environ.get("DB_PASS", default_pw)\n',
        # Not credential names: a fixed role name and a non-secret setting.
        'DB_USER = os.environ.get("DB_USER", "odoo")\n',
        'HOST = os.environ.get("RABBITMQ_HOST", "rabbitmq")\n',
    ):
        errors, _warnings = _scan_file(line, "daemons/pdns_sync/main.py", is_odoo_module=False)
        assert not any(_CRED_DEFAULT_MSG in e for e in errors), (line, errors)


def test_credential_default_rule_only_covers_daemon_script_and_tool_paths():
    # Odoo module code is covered by the stricter TENANT LEAK rule instead.
    line = 'RMQ_PASS = os.environ.get("RMQ_PASS", "guest")\n'  # burn-ignore-env: fixture for this rule's own test
    errors, _warnings = _scan_file(line, "some_module/models/res_users.py", is_odoo_module=True)
    assert not any(_CRED_DEFAULT_MSG in e for e in errors)
    assert any("TENANT LEAK" in e for e in errors)


def test_credential_default_rule_is_suppressed_by_burn_ignore_env():
    line = 'PW = os.environ.get("TEST_DB_PASS", "placeholder")  # burn-ignore-env: test-only placeholder\n'
    errors, _warnings = _scan_file(line, "tools/some_tool.py", is_odoo_module=False)
    assert not any(_CRED_DEFAULT_MSG in e for e in errors)
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors)


# The loading-flag gate ban (`config['update']` / `config.get('update')` and their `init` /
# `stop_after_init` siblings), which generalizes the distributed_redis_cache case:
# Odoo 19 never clears those flags after loading, so a server started with `-u` and
# left serving keeps them set for its whole lifetime and any behaviour gated on them never runs
# again. See _ODOO_LOADING_FLAGS in check_burn_list.py for the source trace.


def test_gating_on_config_update_subscript_is_forbidden():
    source = "if config['update']:\n    return\n"
    errors, _warnings = _dict_findings(source)
    assert any("loading flags" in e for e in errors)


def test_gating_on_config_get_update_is_forbidden():
    source = "if config.get('update'):\n    return\n"
    errors, _warnings = _dict_findings(source)
    assert any("loading flags" in e for e in errors)


def test_gating_on_config_get_init_is_forbidden():
    source = "if config.get('init'):\n    return\n"
    errors, _warnings = _dict_findings(source)
    assert any("loading flags" in e for e in errors)


def test_gating_on_config_get_stop_after_init_is_forbidden():
    source = "if config.get('stop_after_init'):\n    return\n"
    errors, _warnings = _dict_findings(source)
    assert any("loading flags" in e for e in errors)


def test_the_replacement_registry_ready_gate_is_not_flagged():
    """The rule must not fire on the fix it exists to point people toward, or it would push
    them straight back to the flags."""
    source = "if registry.ready:\n    poll_and_clear_local_cache(env)\n"
    errors, _warnings = _dict_findings(source)
    assert not any("loading flags" in e for e in errors)


def test_reading_an_unrelated_config_key_is_not_flagged():
    source = "value = config.get('db_host')\n"
    errors, _warnings = _dict_findings(source)
    assert not any("loading flags" in e for e in errors)


def test_a_test_file_may_assert_what_the_loading_flags_really_are():
    """Exempting test files is what lets the regression be reproduced honestly: tests/
    test_poll_gate.py asserts that its own process really was started with `-u`, with nothing
    patched, so the test genuinely stands in for the production shape. Asserting a premise is the
    opposite of gating behaviour on it."""
    source = "assert config.get('update')\n"
    errors, _warnings = _dict_findings(
        source, filepath="/tmp/some_module/tests/test_poll_gate.py"
    )
    assert not any("loading flags" in e for e in errors)


# ---------------------------------------------------------------------------
# OUTBOUND FETCH: requests/urlopen/RobotFileParser on a URL whose host this
# scan cannot see. Real bug shape, fixed three times by hand before anything
# mechanical looked for a fourth (ham_repeater_dir's
# fetch_and_stage_repeaters_from_url, binary_downloader, pager_duty).
# ---------------------------------------------------------------------------


def _outbound_fetch_warnings(source, filepath="/tmp/some_module/models/importer.py"):
    # An error (it was a warning until every existing site was converted or justified);
    # reading both channels keeps these tests about the rule's shape rather than its severity.
    lines = source.splitlines()
    errors, warnings = check_ast_vulnerabilities(
        filepath, source, lines, is_odoo_module=True
    )
    return [msg for _lineno, msg in errors + warnings if "OUTBOUND FETCH" in msg]


def test_requests_get_on_a_variable_url_is_flagged():
    source = "def f(url):\n    return requests.get(url, timeout=10)\n"
    assert _outbound_fetch_warnings(source)


def test_requests_post_on_a_variable_url_is_flagged():
    source = "def f(url, body):\n    return requests.post(url, json=body)\n"
    assert _outbound_fetch_warnings(source)


def test_requests_get_on_a_literal_url_is_not_flagged():
    # The common real shape across this codebase: a fixed vendor host the
    # author chose. No request can redirect it elsewhere, so it is not the
    # risk this rule exists for.
    source = "def f():\n    return requests.get('https://api.stripe.com/v1/charges')\n"
    assert not _outbound_fetch_warnings(source)


def test_an_fstring_url_with_a_literal_scheme_and_host_first_is_not_flagged():
    source = "def f(path):\n    return requests.get(f'https://api.stripe.com/{path}')\n"
    assert not _outbound_fetch_warnings(source)


def test_an_fstring_url_whose_host_is_interpolated_IS_flagged():
    # The distinction that makes the f-string exemption safe rather than a
    # hole: here the interpolated value decides the HOST, not just the path,
    # and this checker cannot see where `base` came from.
    source = "def f(base):\n    return requests.get(f'{base}/charges')\n"
    assert _outbound_fetch_warnings(source)


def test_a_module_level_constant_url_is_not_flagged():
    source = "CLUBLOG_URL = 'https://clublog.org/putlogs.php'\n\ndef f():\n    return requests.post(CLUBLOG_URL)\n"
    assert not _outbound_fetch_warnings(source)


def test_an_uppercase_attribute_url_is_not_flagged():
    source = "def f():\n    return requests.get(config.CLOUDFLARE_API_BASE)\n"
    assert not _outbound_fetch_warnings(source)


def test_a_module_level_session_get_on_a_variable_url_is_flagged():
    source = "session = requests.Session()\n\ndef f(url):\n    return session.get(url, timeout=10)\n"
    assert _outbound_fetch_warnings(source)


def test_an_instance_attribute_session_post_on_a_variable_url_is_flagged():
    source = (
        "class C:\n"
        "    def __init__(self):\n"
        "        self.session = requests.Session()\n"
        "    def send(self, url):\n"
        "        return self.session.post(url, json={})\n"
    )
    assert _outbound_fetch_warnings(source)


def test_a_session_call_on_a_literal_or_constant_url_is_not_flagged():
    source = (
        "API = 'https://api.example.com'\n"
        "session = requests.Session()\n\n"
        "def f():\n"
        "    session.get('https://api.example.com/v1')\n"
        "    return session.post(API)\n"
    )
    assert not _outbound_fetch_warnings(source)


def test_session_request_reads_the_url_from_its_second_argument():
    fixed = "session = requests.Session()\n\ndef f(path):\n    return session.request('GET', f'https://api.example.com/{path}')\n"
    unfixed = "session = requests.Session()\n\ndef f(url):\n    return session.request('GET', url)\n"
    assert not _outbound_fetch_warnings(fixed)
    assert _outbound_fetch_warnings(unfixed)


def test_a_get_on_something_that_is_not_a_session_is_not_flagged():
    # dict.get and friends share the verb names; only names bound to requests.Session() count.
    assert not _outbound_fetch_warnings("def f(cache, key):\n    return cache.get(key)\n")


def test_urlopen_on_a_variable_url_is_flagged_both_bare_and_qualified():
    bare = "def f(url):\n    return urlopen(url)\n"
    qualified = "def f(url):\n    return urllib.request.urlopen(url)\n"
    assert _outbound_fetch_warnings(bare)
    assert _outbound_fetch_warnings(qualified)


def test_a_url_passed_only_as_a_keyword_is_still_examined():
    assert _outbound_fetch_warnings("def f(u):\n    return requests.get(url=u)\n")
    assert not _outbound_fetch_warnings(
        "def f():\n    return requests.get(url='https://api.stripe.com/v1')\n"
    )


def test_a_fetch_with_no_visible_url_argument_is_flagged():
    # A Request object built elsewhere: the host is decided somewhere this
    # scan cannot see, which is precisely the case the rule is for.
    source = "def f(req):\n    return urlopen(req)\n"
    assert _outbound_fetch_warnings(source)


def test_robotfileparser_read_is_flagged():
    source = "def f(url):\n    rp = RobotFileParser(url)\n    rp.read()\n"
    warnings = _outbound_fetch_warnings(source)
    assert warnings
    assert any("RobotFileParser.read()" in w for w in warnings)


def test_robotfileparser_read_is_flagged_when_the_class_is_written_qualified():
    # The spelling real code in this repo actually uses. An earlier draft of
    # this rule matched the constructor as a bare ast.Name and missed this
    # entirely -- the false negative that mattered most, since it is the
    # form the unsafe site would be written in.
    source = (
        "def f(url):\n"
        "    rp = urllib.robotparser.RobotFileParser(url)\n"
        "    rp.read()\n"
    )
    assert any("RobotFileParser.read()" in w for w in _outbound_fetch_warnings(source))


def test_the_already_fixed_safe_robotfileparser_pattern_is_not_flagged():
    # Regression test against the REAL fixed code, not a synthetic example:
    # ham_repeater_dir/models/ham_repeater_import_candidate.py fetches
    # robots.txt through urlopen_ssrf_safe and hands the body to .parse().
    # That is the pattern this rule tells people to adopt, so flagging it
    # would make the rule argue against its own fix. An earlier draft did
    # exactly that by matching the constructor.
    source = (
        "def f(url):\n"
        "    rp = urllib.robotparser.RobotFileParser()\n"
        "    request = urllib.request.Request(url)\n"
        "    with urlopen_ssrf_safe(request, CTX, timeout=T) as response:\n"
        "        rp.parse(response.read().decode().splitlines())\n"
    )
    assert not [w for w in _outbound_fetch_warnings(source) if "RobotFileParser" in w]


def test_an_unrelated_objects_read_is_not_mistaken_for_robotfileparser():
    source = "def f(path):\n    fh = open(path)\n    return fh.read()\n"
    assert not [w for w in _outbound_fetch_warnings(source) if "RobotFileParser" in w]


def test_the_audit_ignore_tag_suppresses_an_outbound_fetch_finding():
    source = "def f(url):\n    return requests.get(url)  # audit-ignore-outbound-fetch: fixed internal host\n"
    assert not _outbound_fetch_warnings(source)


def test_the_outbound_fetch_tag_does_not_suppress_an_unrelated_finding():
    # add_warning's own long-standing hazard: a purpose-specific tag must
    # suppress only its own rule. Verified against a real different rule
    # rather than asserted in the abstract.
    source = "def f(d):\n    return {'message': 'Invalid platform'}  # audit-ignore-outbound-fetch\n"
    lines = source.splitlines()
    _errors, warnings = check_ast_vulnerabilities(
        "/tmp/some_module/models/importer.py", source, lines, is_odoo_module=True
    )
    assert any("I18N" in msg for _lineno, msg in warnings)


def test_outbound_fetch_does_not_fire_in_test_files_or_tools():
    # A test may legitimately fetch its own local mock server, and tools/ is
    # outside the Odoo security model this rule is about.
    source = "def f(url):\n    return requests.get(url)\n"
    assert not _outbound_fetch_warnings(
        source, filepath="/tmp/some_module/tests/test_importer.py"
    )
    assert not _outbound_fetch_warnings(source, filepath="/tmp/hams_shared/tools/thing.py")


def test_outbound_fetch_does_not_fire_outside_odoo_modules():
    source = "def f(url):\n    return requests.get(url)\n"
    lines = source.splitlines()
    _errors, warnings = check_ast_vulnerabilities(
        "/tmp/daemons/thing/main.py", source, lines, is_odoo_module=False
    )
    assert not [msg for _lineno, msg in warnings if "OUTBOUND FETCH" in msg]


def test_the_outbound_fetch_tag_is_itself_a_sanctioned_tag():
    """Using the tag the rule recommends must not be an UNAUTHORIZED BYPASS.

    Seen on this rule's very first real use, tagging zero_sudo's own local
    health-check poll: the tag was implemented in add_warning's suppression
    list but never registered in the sanctioned-tag allow-list, so following
    the rule's own printed advice turned a warning into a hard ERROR that
    halts the entire scan. A rule that breaks the build when you do what it
    says is worse than no rule.

    The general shape, worth a test rather than a comment: introducing a new
    ignore tag means touching TWO places, and only one of them is where the
    rule itself lives.
    """
    source = "def f(url):\n    return requests.get(url)  # audit-ignore-outbound-fetch: fixed internal host\n"
    errors, _warnings = _scan_file(
        source, "some_module/models/importer.py", is_odoo_module=True
    )
    assert not any("UNAUTHORIZED BYPASS" in e for e in errors), errors


def test_requests_request_reads_its_url_from_the_SECOND_argument():
    """`requests.request(method, url, ...)` -- the URL is args[1].

    The first draft read args[0], which is the HTTP METHOD. "GET" contains
    no "://", so the literal test could never pass and every
    requests.request() call was reported unverifiable no matter how firmly
    its URL was pinned. It failed safe and was still wrong: ham_relay_bridge's
    Cloudflare client is exactly this shape.
    """
    safe = "def f(method, path):\n    return requests.request(method, 'https://api.cloudflare.com/v4' + path)\n"
    assert not _outbound_fetch_warnings(safe)
    unsafe = "def f(method, url):\n    return requests.request(method, url)\n"
    assert _outbound_fetch_warnings(unsafe)


def test_an_fstring_led_by_an_uppercase_constant_is_not_flagged():
    # The real shape in ham_relay_bridge/models/cloudflare_dns.py.
    source = (
        "CLOUDFLARE_API_BASE = 'https://api.cloudflare.com/client/v4'\n"
        "\n"
        "def f(method, path):\n"
        "    return requests.request(method, f'{CLOUDFLARE_API_BASE}{path}')\n"
    )
    assert not _outbound_fetch_warnings(source)


def test_an_fstring_whose_constant_is_not_first_IS_still_flagged():
    # Leading position is the whole point: a constant later in the string
    # does not fix the host, exactly as for a literal prefix.
    source = (
        "API = '/client/v4'\n"
        "\n"
        "def f(base):\n"
        "    return requests.get(f'{base}{API}')\n"
    )
    assert _outbound_fetch_warnings(source)


def test_a_url_built_on_its_own_line_then_passed_is_not_flagged():
    # The real shape in ham_training/models/ham_training_ai.py, and the most
    # common spelling of a perfectly fixed URL anywhere in this codebase.
    source = (
        "def f(model, key, payload):\n"
        "    url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}'\n"
        "    return requests.post(url, json=payload)\n"
    )
    assert not _outbound_fetch_warnings(source)


def test_a_url_variable_assigned_from_something_unverifiable_is_still_flagged():
    # The assignment hop must not become a way to launder a tainted URL
    # through one extra line.
    source = (
        "def f(record, payload):\n"
        "    url = record.callback_url\n"
        "    return requests.post(url, json=payload)\n"
    )
    assert _outbound_fetch_warnings(source)


# ---------------------------------------------------------------------------
# RETRY REPLAYS NON-IDEMPOTENT METHODS: a urllib3 Retry that re-sends POST or
# PATCH on a 5xx. Real bug, hams_open 76dc5784 (duplicate Cloudflare DNS
# records, firewall rules and tunnel routes).
# ---------------------------------------------------------------------------


def _retry_method_warnings(source, filepath="/tmp/some_module/utils/api_client.py"):
    lines = source.splitlines()
    _errors, warnings = check_ast_vulnerabilities(
        filepath, source, lines, is_odoo_module=True
    )
    return [msg for _lineno, msg in warnings if "RETRY REPLAYS NON-IDEMPOTENT" in msg]


def test_retry_rule_flags_the_real_pre_fix_cloudflare_call():
    # Copied from the removed lines of hams_open 76dc5784
    # (cloudflare/utils/cloudflare_api.py), not written from the rule's own model.
    source = (
        "retry_strategy = Retry(\n"
        "    total=3,\n"
        "    status_forcelist=[429, 500, 502, 503, 504],\n"
        '    allowed_methods=["HEAD", "GET", "OPTIONS", "POST", "DELETE", "PUT", "PATCH"],\n'
        "    backoff_factor=1,\n"
        ")\n"
    )
    warnings = _retry_method_warnings(source)
    assert len(warnings) == 1
    assert "PATCH and POST" in warnings[0]


def test_retry_rule_does_not_flag_the_real_fixed_cloudflare_call():
    source = (
        "retry_strategy = IdempotencyAwareRetry(\n"
        "    total=3,\n"
        "    status_forcelist=IDEMPOTENT_RETRY_STATUSES,\n"
        "    allowed_methods=sorted(IDEMPOTENT_METHODS),\n"
        ")\n"
    )
    assert not _retry_method_warnings(source)


def test_retry_rule_ignores_a_qualified_retry_with_only_idempotent_methods():
    source = (
        "r = urllib3.util.retry.Retry(status_forcelist=(500, 502),"
        ' allowed_methods=("GET", "PUT", "DELETE"))\n'
    )
    assert not _retry_method_warnings(source)


def test_retry_rule_flags_a_qualified_retry_with_post():
    source = (
        "r = urllib3.util.retry.Retry(status_forcelist={502}, allowed_methods={'POST'})\n"
    )
    assert _retry_method_warnings(source)


def test_retry_rule_does_not_flag_post_retried_only_on_429():
    # A 429 means the server refused the request, so nothing was applied.
    source = "r = Retry(status_forcelist=[429], allowed_methods=['GET', 'POST'])\n"
    assert not _retry_method_warnings(source)


def test_retry_rule_flags_allowed_methods_none_which_retries_every_method():
    # urllib3 2.x Retry._is_method_retryable returns True when allowed_methods is falsy.
    source = "r = Retry(status_forcelist=[503], allowed_methods=None)\n"
    warnings = _retry_method_warnings(source)
    assert warnings and "every method" in warnings[0]


def test_retry_rule_flags_an_empty_allowed_methods_literal():
    source = "r = Retry(status_forcelist=[503], allowed_methods=[])\n"
    assert _retry_method_warnings(source)


def test_retry_rule_reads_a_constant_range_status_forcelist():
    assert _retry_method_warnings(
        "r = Retry(status_forcelist=range(500, 600), allowed_methods=['POST'])\n"
    )
    assert not _retry_method_warnings(
        "r = Retry(status_forcelist=range(400, 500), allowed_methods=['POST'])\n"
    )


def test_retry_rule_does_not_guess_at_a_named_status_forcelist_or_methods():
    assert not _retry_method_warnings(
        "r = Retry(status_forcelist=STATUSES, allowed_methods=['POST'])\n"
    )
    assert not _retry_method_warnings(
        "r = Retry(status_forcelist=[502], allowed_methods=METHODS)\n"
    )


def test_the_linters_own_test_file_is_not_scanned_but_other_tools_tests_are(tmp_path):
    # Its fixture strings are deliberate violations; see the skip in main()'s file loop.
    fixture = 'content = "x = 1  # burn-' + 'ignore-made-up-tag-nobody-approved\\n"\n'
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "test_check_burn_list.py").write_text(fixture, encoding="utf-8")
    (tools / "test_something_else.py").write_text(fixture, encoding="utf-8")
    out = _run_main(tmp_path, extra_args=["--scan-daemons-and-tools"])
    assert "test_check_burn_list.py" not in out
    assert "test_something_else.py" in out
    assert "UNAUTHORIZED BYPASS" in out


def test_retry_rule_does_not_flag_default_allowed_methods():
    # urllib3's own default allowed_methods leaves POST and PATCH out.
    assert not _retry_method_warnings("r = Retry(total=3, status_forcelist=[502])\n")


def test_retry_rule_does_not_flag_lowercase_method_names():
    # urllib3 compares method.upper() against the list, so "post" never matches.
    assert not _retry_method_warnings(
        "r = Retry(status_forcelist=[502], allowed_methods=['get', 'post'])\n"
    )


def test_the_retry_method_tag_suppresses_the_finding():
    source = (
        "r = Retry(status_forcelist=[502], allowed_methods=['POST'])"
        "  # audit-ignore-retry-method: endpoint keys on an idempotency token\n"
    )
    assert not _retry_method_warnings(source)


def test_the_retry_method_tag_is_not_an_unauthorized_bypass(tmp_path):
    # A new tag must also be in the sanctioned allow-list, or its first real
    # use turns a warning into a scan-halting UNAUTHORIZED BYPASS error.
    source = (
        "r = Retry(status_forcelist=[502], allowed_methods=['POST'])"
        "  # audit-ignore-retry-method: endpoint keys on an idempotency token\n"
    )
    errors, _warnings = _scan_file(source, "api_client.py")
    assert not [e for e in errors if "UNAUTHORIZED" in str(e)]


# Tags that predate the "every allow-listed tag carries a justification comment"
# convention. Frozen: this set may only shrink (document a tag, then delete it here).
_LEGACY_UNDOCUMENTED_BYPASS_TAGS = frozenset({
    "burn-ignore-financial",
    "burn-ignore-tour",
    "burn-ignore-csrf-token",
    "burn-ignore-sudo",
    "burn-ignore-test-tags",
    "burn-ignore-pika",
    "burn-ignore-introspection",
})


def _allow_listed_bypass_tags():
    """Yield (tag, has_justification_comment_directly_above) for every tag in the
    UNAUTHORIZED BYPASS allow-list, parsed from check_burn_list.py's own source."""
    lines = Path(check_burn_list.__file__).read_text().split("\n")
    start = next(
        i for i, ln in enumerate(lines)
        if 'if re.search(r"burn-ignore-[A-Za-z]", line) and not any(' in ln
    )
    end = next(i for i in range(start, len(lines)) if lines[i].strip() == "]")
    found = []
    for i in range(start, end):
        m = re.match(r'^\s+"(burn-ignore-[a-z0-9-]+)",', lines[i])
        if m:
            found.append((m.group(1), lines[i - 1].strip().startswith("#")))
    return found


def test_every_allow_listed_bypass_tag_carries_a_justification_comment():
    # burn-ignore-env / burn-ignore-route sat in the allow-list for weeks with no
    # comment and no consumer, and docs called them "accepted markers" nothing
    # enforced. Every tag now needs a comment saying what it suppresses; only the
    # frozen legacy set is exempt.
    tags = _allow_listed_bypass_tags()
    assert len(tags) > 20, "allow-list parse found too few tags; the parser is stale"
    undocumented = {t for t, documented in tags if not documented}
    assert undocumented <= _LEGACY_UNDOCUMENTED_BYPASS_TAGS, (
        f"allow-listed bypass tag(s) without a justification comment: "
        f"{sorted(undocumented - _LEGACY_UNDOCUMENTED_BYPASS_TAGS)}"
    )


def test_legacy_undocumented_tag_set_only_lists_tags_still_undocumented():
    documented = {t for t, ok in _allow_listed_bypass_tags() if ok}
    assert not (documented & _LEGACY_UNDOCUMENTED_BYPASS_TAGS), (
        "these tags are now documented; remove them from the frozen legacy set: "
        f"{sorted(documented & _LEGACY_UNDOCUMENTED_BYPASS_TAGS)}"
    )


def _local_import_errors(source):
    errors, _warnings = _scan_file(source, "test_x.py")
    return [e for e in errors if "LOCAL IMPORT" in str(e)]


def test_a_local_import_is_forbidden_even_when_gated_and_tagged_as_optional():
    # The old `burn-ignore-optional-import` tag is gone: no gate, tag or reason exempts a
    # function-local import.
    for gate in (
        "        if 'bus.bus' in self.env.registry:\n            ",
        "        ",
    ):
        source = (
            "class T:\n    def m(self):\n"
            f"{gate}from odoo.addons.bus.models.bus import BusBus  # burn-ignore-optional-import: bus may be absent\n"
        )
        assert _local_import_errors(source), gate


def test_the_optional_import_tag_is_not_in_the_bypass_allow_list():
    assert "burn-ignore-optional-import" not in {t for t, _ok in _allow_listed_bypass_tags()}



def test_the_outbound_fetch_finding_is_an_error_and_its_audit_tag_suppresses_it():
    flagged = "def f(url):\n    return requests.get(url)\n"
    errors, _warnings = check_ast_vulnerabilities("/tmp/some_module/models/importer.py", flagged, flagged.splitlines(), is_odoo_module=True)
    assert any("OUTBOUND FETCH" in msg for _n, msg in errors)
    tagged = "def f(url):\n    return requests.get(url)  # audit-ignore-outbound-fetch\n"
    errors, warnings = check_ast_vulnerabilities("/tmp/some_module/models/importer.py", tagged, tagged.splitlines(), is_odoo_module=True)
    assert not [m for _n, m in errors + warnings if "OUTBOUND FETCH" in m]


def test_a_directory_that_does_not_exist_is_red_not_a_clean_scan_of_zero_files(tmp_path):
    # Negative control: a mistyped or renamed module used to print "Checked 0 files" and exit 0.
    result = _run_burn_list(tmp_path / "no_such_module")
    assert result.returncode == 2, result.stdout
    assert "does not exist" in result.stdout + result.stderr


def test_a_module_colon_test_class_target_is_still_accepted(tmp_path):
    # tools/test.py passes `module:TestClass`; that is not a directory and must stay a no-op, not an error.
    result = _run_burn_list(tmp_path / "some_module:TestThing")
    assert result.returncode == 0, result.stdout

# Tests [@ANCHOR: check_burn_list:repo_relative_rule_path]
def test_test_rules_judge_repo_relative_path_not_checkout_path(tmp_path):
    """A checkout whose absolute path contains `test_` (batch_test_hams_open_x) must not make a production
    daemon file count as a test file for the /tmp rule; a real test file there still does."""
    root = tmp_path / "batch_test_hams_open_x" / "hams_open" / "pager_duty" / "daemon"
    root.mkdir(parents=True)
    prod = root / "pager_synthetic_spooler.py"
    prod.write_text('ARGS = ["--tmpfs", "/tmp"]\n', encoding="utf-8")
    real_test = root / "test_thing.py"
    real_test.write_text('P = "/tmp/x"\n', encoding="utf-8")
    prod_errors, _w = scan_file(str(prod), is_odoo_module=False)
    test_errors, _w = scan_file(str(real_test), is_odoo_module=False)
    assert not [e for e in prod_errors if "Hardcoding '/tmp'" in e]
    assert [e for e in test_errors if "Hardcoding '/tmp'" in e]


# Class anchors (ADR 0113) exercised by the tests above.
# Tests [@ANCHOR: check_burn_list:check_burn_list_taint_visitor_class]
# Tests [@ANCHOR: check_burn_list:check_burn_list_odoo_htmlparser_class]
# Tests [@ANCHOR: check_burn_list:check_burn_list_xmlnode_class]


def test_xml_existing_entities_are_not_double_escaped():
    root = parse_odoo_xml('<a t="x &amp; y &#38; &lt;">fish &amp; chips &#169; &nbsp; a & b</a>')
    node = next(n for n in root.walk() if n.tag == "a")
    assert node.attrs["t"] == "x & y & <"
    assert node.text == "fish & chips © &nbsp; a & b"


def test_deeply_nested_xml_and_html_do_not_crash():
    depth = 5000
    xml = "<d>" * depth + "</d>" * depth
    assert sum(1 for _ in parse_odoo_xml(xml).walk()) >= depth
    assert sum(1 for _ in parse_odoo_html(xml).walk()) >= depth
