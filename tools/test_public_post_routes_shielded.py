#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Every public POST form route in hams_com and hams_open reaches the form shield or demands a signed-in user, or is listed here with the
reason it needs neither.

A route is "public POST" when it is `type="http"`, `auth` is "public" or "none", and `methods` names POST. The test follows the calls
the route's function makes through the functions defined in the `controllers/` directories of both repositories (by name, so a helper
shared through a mixin counts) and asks whether it reaches `check_form` (the form shield) or `_is_public` (the sign-in gate of the
listing forms and the claim/release forms). A route that reaches neither must be in ALLOWED_WITHOUT_SHIELD_OR_LOGIN with a reason:
a webhook checks a signature, an API checks a key or a token, and so on. Security to-do
test-every-public-post-route-is-behind-form-shield-or-login (docs/explain/security.md, section 3.2 item 6, gap G09).
"""

import ast
import os
import tempfile
import unittest

import lint_exec

SKIP_DIRS = {".git", "node_modules", "__pycache__", "tests", "tools", "daemons", "tmp", "target", "radae"}
SHIELD_CALLS = {"check_form"}
LOGIN_CALLS = {"_is_public"}
# (module, function) -> why a public POST route may reach neither the shield nor a sign-in check.
ALLOWED_WITHOUT_SHIELD_OR_LOGIN = {
    ("form_shield", "challenge"): "issues the shield's own challenges; the question kind is rationed per network, writes nothing",
    ("hams_helpdesk", "report"): "browser exception report, rate limited per network (_rate_limited)",
    ("hams_helpdesk", "receive_github_webhook"): "GitHub webhook, verify_github_signature",
    ("knowledge", "manual_feedback"): "helpful/not-helpful vote: honeypot, once per session, per-network hourly cap",
    ("ham_onboarding", "report"): "broken sign-in page beacon (the page's scripts may be what failed): code words only, per-address limit",
    ("pager_duty", "heartbeat"): "the uuid in the URL is the secret; unknown uuids are counted per network",
    ("parking", "inquiry"): "parked-domain form: stateless HMAC token bound to the host, honeypot, per-address and global rate limit",
    ("ses_webhook", "receive_sns_webhook"): "SNS webhook, verify_sns_signature",
    ("content_security_policy", "csp_report"): "browser CSP report, rate limited (_rate_limited)",
    ("ham_club_management", "paypal_dues_webhook"): "PayPal webhook, verify_paypal_webhook_signature",
    ("ham_club_management", "stripe_dues_webhook"): "Stripe webhook, verify_stripe_webhook_signature",
    ("ham_communications_consent", "comm_consent_stripe_webhook"): "Stripe webhook, verify_stripe_webhook_signature",
    ("ham_dns", "acme_update"): "ACME DNS-01 client call, authenticated with the member's DDNS credential and rate limited",
    ("ham_dns", "dyndns2_update"): "dyndns2 client call, authenticated with the member's DDNS credential and rate limited",
    ("ham_ipv6net", "gateway_paypal_webhook"): "PayPal webhook, verify_paypal_webhook_signature",
    ("ham_ipv6net", "gateway_stripe_webhook"): "Stripe webhook, verify_stripe_webhook_signature",
    ("ham_logbook", "qso"): "Cloudlog-compatible API, authenticated with the member's API key, rate limited per key",
    ("ham_logbook", "auth"): "Cloudlog-compatible API, authenticated with the member's API key",
    ("ham_logbook", "station_info"): "Cloudlog-compatible API, authenticated with the member's API key",
    ("ham_logbook", "lookup"): "keyed callbook lookup, authenticated with the member's API key, rate limited per key",
    ("ham_logbook", "qrz"): "QRZ-style callbook lookup: login with the member's API key, then a session token; lookups rate limited per key",
    ("ham_onboarding", "cert_login_start"): "client-certificate sign-in: mints a nonce into the visitor's own session, per-address limit",
    ("ham_onboarding", "cert_login_complete"): "client-certificate sign-in: consumes the one-time token (verify_cert_login_token)",
    ("ham_rig_reports", "post_report"): "anonymous relay rig report: JSON only, size capped, validated, rate limited in Redis",
    ("ham_simulated_band", "eligibility"): "read-only preview for the console; writes nothing",
    ("ham_net_bcast", "post"): "bulletin upload: the body carries the author certificate signature, verified against the CA files; seq and storage caps",
}


def _repo_roots():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parent = os.path.dirname(here)
    roots = []
    for env, name in (("HAMS_OPEN_TREE", "hams_open"), ("HAMS_COM_TREE", "hams_com")):
        candidates = [os.environ.get(env), os.path.join(parent, name), os.path.join(os.path.dirname(parent), name)]
        found = next((c for c in candidates if c and lint_exec.has_odoo_module(c)), None)
        if found is None:
            raise AssertionError(f"{name} not found beside this checkout; looked in {candidates}")
        roots.append(found)
    return roots


def _called_names(function):
    return {n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id
            for n in ast.walk(function) if isinstance(n, ast.Call) and isinstance(n.func, (ast.Attribute, ast.Name))}


def _route_literal(decorator, name):
    for keyword in decorator.keywords:
        if keyword.arg == name:
            return ast.literal_eval(keyword.value)
    return None


def scan(roots):
    """(public POST routes [(module, function, path:line)], {function name: names it calls}) over the `controllers/` directories."""
    calls, routes = {}, []
    for root in roots:
        for module in sorted(os.listdir(root)):
            controllers = os.path.join(root, module, "controllers")
            if module in SKIP_DIRS or not os.path.isfile(os.path.join(root, module, "__manifest__.py")) or not os.path.isdir(controllers):
                continue
            for directory, subdirs, files in os.walk(controllers):
                subdirs[:] = sorted(d for d in subdirs if d not in SKIP_DIRS)
                for name in sorted(files):
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(directory, name)
                    with open(path, encoding="utf-8") as handle:
                        tree = ast.parse(handle.read(), filename=path)
                    for node in ast.walk(tree):
                        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            continue
                        calls.setdefault(node.name, set()).update(_called_names(node))
                        for decorator in node.decorator_list:
                            if not (isinstance(decorator, ast.Call) and getattr(decorator.func, "attr", getattr(decorator.func, "id", None)) == "route"):
                                continue
                            methods = _route_literal(decorator, "methods") or []
                            if (_route_literal(decorator, "type") or "http") == "http" and (_route_literal(decorator, "auth") or "user") in ("public", "none") and "POST" in methods:
                                routes.append((module, node.name, f"{os.path.relpath(path, os.path.dirname(root))}:{node.lineno}"))
    return routes, calls


def reached(function, calls):
    """Every function name reachable from `function` through calls to functions defined under `controllers/`, with what they call."""
    seen, stack, names = set(), [function], set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        names |= calls.get(current, set())
        stack.extend(n for n in calls.get(current, ()) if n in calls)
    return names


class PublicPostRoutesTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.routes, cls.calls = scan(_repo_roots())

    def test_the_scan_finds_the_public_post_routes(self):
        self.assertGreater(len(self.routes), 40, "the scan lost the routes (50 were found on 2026-12-04)")

    def test_every_public_post_route_reaches_the_shield_or_a_login_gate_or_is_allowed_with_a_reason(self):
        bad = [route for route in self.routes
               if not reached(route[1], self.calls) & (SHIELD_CALLS | LOGIN_CALLS) and (route[0], route[1]) not in ALLOWED_WITHOUT_SHIELD_OR_LOGIN]
        self.assertEqual(bad, [], "public POST routes with no form shield and no sign-in gate; fix, or allow with a reason")

    def test_the_allowlist_names_only_live_routes_and_gives_reasons(self):
        live = {(m, f) for m, f, _ in self.routes}
        self.assertEqual([k for k in ALLOWED_WITHOUT_SHIELD_OR_LOGIN if k not in live], [])
        self.assertEqual([k for k, why in ALLOWED_WITHOUT_SHIELD_OR_LOGIN.items() if len(why) < 20], [])

    def test_the_scan_follows_a_helper_and_flags_a_bare_route(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "m", "controllers"))
            open(os.path.join(root, "m", "__manifest__.py"), "w").close()
            with open(os.path.join(root, "m", "controllers", "c.py"), "w") as handle:
                handle.write("@http.route('/a', type='http', auth='public', methods=['POST'])\ndef a(self): return self._h()\n"
                             "def _h(self): return env['form.shield'].check_form('a', {})\n"
                             "@http.route('/b', type='http', auth='public', methods=['POST'])\ndef b(self): return write()\n"
                             "@http.route('/c', type='http', auth='public', methods=['GET'])\ndef c(self): return write()\n"
                             "@http.route('/d', type='http', auth='user', methods=['POST'])\ndef d(self): return write()\n")
            routes, calls = scan([root])
        self.assertEqual([r[1] for r in routes], ["a", "b"])
        self.assertTrue(reached("a", calls) & SHIELD_CALLS)
        self.assertFalse(reached("b", calls) & (SHIELD_CALLS | LOGIN_CALLS))


if __name__ == "__main__":
    unittest.main()
