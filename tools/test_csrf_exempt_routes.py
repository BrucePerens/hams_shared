#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Every `csrf=False` route in hams_com and hams_open is either JSON-RPC, or an `http` route with auth="public" or auth="none".

An `http` route with a signed-in user and no CSRF check can be driven by any page the user visits (cross-site request forgery).
JSON-RPC routes are safe from that: a cross-site form cannot send their JSON content type. The `check_burn_list.py` rule is a
filename and five-line-window heuristic that ignores `auth`; this test reads the decorators. Security to-do
test-no-csrf-exempt-http-route-requires-login (docs/explain/security.md, section 3.1, gap G08).
"""

import ast
import os
import tempfile
import unittest

import lint_exec

SKIP_DIRS = {".git", "node_modules", "__pycache__", "tests", "tools", "daemons", "tmp", "target", "radae"}
# (repo-relative path, function name) -> reason. An `http` route with a user session and csrf=False needs a line here.
ALLOWED_HTTP_USER_ROUTES = {}
SAFE_HTTP_AUTH = {"public", "none"}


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


def _keyword(call, name):
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def csrf_exempt_routes(roots):
    """[(repo-relative path, function, type, auth)] for every route decorator with csrf=False under the modules of `roots`."""
    found = []
    for root in roots:
        for module in sorted(os.listdir(root)):
            if module in SKIP_DIRS or module.startswith(".") or not os.path.isfile(os.path.join(root, module, "__manifest__.py")):
                continue
            for directory, subdirs, files in os.walk(os.path.join(root, module)):
                subdirs[:] = sorted(d for d in subdirs if d not in SKIP_DIRS and not d.startswith("."))
                for name in sorted(files):
                    if not name.endswith(".py") or name.startswith("test_"):
                        continue
                    path = os.path.join(directory, name)
                    with open(path, encoding="utf-8") as handle:
                        tree = ast.parse(handle.read(), filename=path)
                    for node in ast.walk(tree):
                        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            continue
                        for decorator in node.decorator_list:
                            if not isinstance(decorator, ast.Call):
                                continue
                            func = decorator.func
                            if not ((isinstance(func, ast.Attribute) and func.attr == "route") or (isinstance(func, ast.Name) and func.id == "route")):
                                continue
                            csrf = _keyword(decorator, "csrf")
                            if csrf is None:
                                continue
                            if not isinstance(csrf, ast.Constant):
                                raise AssertionError(f"{path}:{node.lineno} {node.name}: csrf is not a literal, so this test cannot judge the route")
                            if csrf.value is not False:
                                continue
                            kind, auth = _keyword(decorator, "type"), _keyword(decorator, "auth")
                            found.append((
                                os.path.relpath(path, os.path.dirname(root)), node.name,
                                kind.value if isinstance(kind, ast.Constant) else "http" if kind is None else "?",
                                auth.value if isinstance(auth, ast.Constant) else "user" if auth is None else "?",
                            ))
    return found


class CsrfExemptRoutesTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.routes = csrf_exempt_routes(_repo_roots())

    def test_the_scan_finds_the_csrf_exempt_routes(self):
        self.assertGreater(len(self.routes), 50, "the scan lost the routes (94 were found on 2026-12-04)")

    def test_no_http_route_with_a_user_session_is_csrf_exempt(self):
        bad = [r for r in self.routes if r[2] != "jsonrpc" and r[3] not in SAFE_HTTP_AUTH and (r[0], r[1]) not in ALLOWED_HTTP_USER_ROUTES]
        self.assertEqual(bad, [], "csrf=False on a non-JSON-RPC route that has a user session: use csrf=True, or allowlist it with a reason")

    def test_the_allowlist_has_no_stale_entries(self):
        live = {(r[0], r[1]) for r in self.routes}
        self.assertEqual([k for k in ALLOWED_HTTP_USER_ROUTES if k not in live], [])

    def test_the_checker_flags_an_http_user_route(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "m", "controllers"))
            open(os.path.join(root, "m", "__manifest__.py"), "w").close()
            with open(os.path.join(root, "m", "controllers", "c.py"), "w") as handle:
                handle.write("@http.route('/x', type='http', auth='user', csrf=False)\ndef x(self): pass\n"
                             "@http.route('/y', type='jsonrpc', auth='user', csrf=False)\ndef y(self): pass\n"
                             "@http.route('/z', type='http', auth='public', csrf=False)\ndef z(self): pass\n"
                             "@http.route('/w', csrf=False)\ndef w(self): pass\n")
            routes = csrf_exempt_routes([root])
        self.assertEqual([(r[1], r[2], r[3]) for r in routes], [("x", "http", "user"), ("y", "jsonrpc", "user"), ("z", "http", "public"), ("w", "http", "user")])


if __name__ == "__main__":
    unittest.main()
