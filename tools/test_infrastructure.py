#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Unit tests for infrastructure.py's smaller, more self-contained pieces:
OS-identification, path/permission helpers, the download/keyring/pycache
provisioning hooks (each already designed for testability via an injected
run_cmd_func rather than shelling out directly), and password generation.

infrastructure.py is 2000+ lines of real system provisioning (systemd
units, PostgreSQL, Odoo database bootstrap, static-file layout) -- the
large environment-level orchestration functions (provision_environment,
initialize_odoo_database, run_post_provision_smoketest, and friends) are
genuinely destructive/host-dependent and not attempted here, matching
test_provision.py's own reasoning for why provision() itself is tested by
mocking infrastructure wholesale rather than executing it for real. This
file covers the smaller units that logic actually lives in.
"""

import builtins
import hashlib
import inspect
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, call, patch

import b2_backup
import infrastructure as infra
import provision_cache
import smoketest_fixtures as sf_fixtures

_REAL_OPEN = builtins.open



class TestHostsHasAlias(unittest.TestCase):
    def test_whole_name_on_uncommented_line_only(self):
        # Tests [@ANCHOR: infrastructure:_hosts_has_alias]
        self.assertTrue(infra._hosts_has_alias("127.0.0.1 localhost redis # x\n", "redis"))
        self.assertTrue(infra._hosts_has_alias("::1\tredis\n", "redis"))
        self.assertFalse(infra._hosts_has_alias("10.0.0.5 redis-cache\n", "redis"))
        self.assertFalse(infra._hosts_has_alias("# 127.0.0.1 redis\n127.0.0.1 localhost # redis\n", "redis"))
        self.assertFalse(infra._hosts_has_alias("redis\n", "redis"))
        self.assertFalse(infra._hosts_has_alias("", "redis"))

class _SafePatchTestCase(unittest.TestCase):
    """Matches test_provision.py's own convention: a self.safe_patch()
    wrapper instead of a bare `with patch(...)` context manager or
    `@patch` decorator at each call site. Every test gets its own empty provisioning download cache
    (HAMS_PROVISION_CACHE), so none reads or writes the developer's real one."""

    def setUp(self):
        cache = tempfile.mkdtemp(prefix="hams-test-cache-")
        self.addCleanup(shutil.rmtree, cache, ignore_errors=True)
        env = patch.dict(os.environ, {"HAMS_PROVISION_CACHE": cache})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HAMS_PROVISION_REFRESH", None)
        super().setUp()

    def safe_patch(self, target, *args, **kwargs):
        patcher = patch(target, *args, **kwargs)
        mock_obj = patcher.start()
        self.addCleanup(patcher.stop)
        return mock_obj

    def safe_patch_object(self, target, attribute, *args, **kwargs):
        patcher = patch.object(target, attribute, *args, **kwargs)
        mock_obj = patcher.start()
        self.addCleanup(patcher.stop)
        return mock_obj


class _TmpDirTestCase(_SafePatchTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        # _hook_failures is module-level state shared by every test in this
        # process -- reset it before and after each test so one test's
        # recorded failures can never leak into another's assertions.
        infra.reset_hook_failures()
        self.addCleanup(infra.reset_hook_failures)


def _write_os_release(path, id_line=None, codename_line=None):
    with open(path, "w") as f:
        if id_line is not None:
            f.write(f'ID="{id_line}"\n')
        if codename_line is not None:
            f.write(f'VERSION_CODENAME={codename_line}\n')


class GetPgBinTests(_SafePatchTestCase):
    def test_picks_the_highest_numeric_major_version_not_the_lexicographically_last_path(self):
        # A bare `sorted(paths)[-1]` ranks "9.6" above "14" and "12" (string
        # '9' > '1'), so a box with both an old 9.6 cluster and a newer 14
        # installed side by side (e.g. mid-upgrade) would silently get the
        # ancient binary. Real version-number ordering must win instead.
        fake_paths = [
            "/usr/lib/postgresql/9.6/bin/psql",
            "/usr/lib/postgresql/12/bin/psql",
            "/usr/lib/postgresql/14/bin/psql",
        ]
        self.safe_patch_object(infra.glob, "glob", return_value=fake_paths)
        self.assertEqual(infra.get_pg_bin("psql"), "/usr/lib/postgresql/14/bin/psql")

    def test_two_digit_and_one_digit_majors_still_sort_numerically(self):
        fake_paths = [
            "/usr/lib/postgresql/9/bin/psql",
            "/usr/lib/postgresql/10/bin/psql",
        ]
        self.safe_patch_object(infra.glob, "glob", return_value=fake_paths)
        self.assertEqual(infra.get_pg_bin("psql"), "/usr/lib/postgresql/10/bin/psql")

    def test_falls_back_to_shutil_which_when_no_versioned_dir_exists(self):
        self.safe_patch_object(infra.glob, "glob", return_value=[])
        self.safe_patch_object(infra.shutil, "which", return_value="/usr/bin/psql")
        self.assertEqual(infra.get_pg_bin("psql"), "/usr/bin/psql")


class GetOsIdentifierTests(_TmpDirTestCase):
    def test_reads_the_real_id_field_from_os_release(self):
        path = os.path.join(self.tmp, "os-release")
        _write_os_release(path, id_line="debian")
        self.safe_patch("builtins.open", side_effect=lambda p, *a, **kw: _REAL_OPEN(path) if p == "/etc/os-release" else _REAL_OPEN(p, *a, **kw))
        self.assertEqual(infra.get_os_identifier(), "debian")

    def test_falls_back_to_ubuntu_when_os_release_is_unreadable(self):
        self.safe_patch("builtins.open", side_effect=OSError("no such file"))
        self.assertEqual(infra.get_os_identifier(), "ubuntu")


class GetOsCodenameTests(_TmpDirTestCase):
    def test_reads_the_real_codename_field_from_os_release(self):
        path = os.path.join(self.tmp, "os-release")
        _write_os_release(path, codename_line="bookworm")
        self.safe_patch("builtins.open", side_effect=lambda p, *a, **kw: _REAL_OPEN(path) if p == "/etc/os-release" else _REAL_OPEN(p, *a, **kw))
        self.assertEqual(infra.get_os_codename(), "bookworm")

    def test_falls_back_to_jammy_when_os_release_is_unreadable(self):
        self.safe_patch("builtins.open", side_effect=OSError("no such file"))
        self.assertEqual(infra.get_os_codename(), "jammy")


class FormatEnvTests(unittest.TestCase):
    def test_empty_text_returns_empty_string(self):
        self.assertEqual(infra.format_env("", {"X": "1"}), "")
        self.assertEqual(infra.format_env(None, {"X": "1"}), "")

    def test_substitutes_a_real_variable(self):
        self.assertEqual(infra.format_env("host={DOMAIN}", {"DOMAIN": "hams.com"}), "host=hams.com")

    def test_the_key_bootstrapper_unit_names_the_real_database(self):
        # The unit template once said DB=${DB_NAME}; format_env() turned that into "$hams_prod",
        # a shell variable that does not exist, so the service silently fell back to the
        # hams_test database and failed on the first real production release (2026-09-21).
        entry = next(
            item for item in infra.MANIFEST["static_files"]
            if item.get("path") == "/opt/hams/systemd/hams.daemon.keys.service"
        )
        text = infra.format_env(entry["content"], {"DB_NAME": "hams_prod"})
        self.assertIn('DB=hams_prod;', text)
        self.assertNotIn("$hams_prod", text)

    def test_the_dx_daemon_unit_lists_fallback_cluster_nodes_in_order(self):
        # The unit set no DX_NODES, so when dxc.nc7j.com was down the DX feed stopped (2026-11-03).
        entry = next(
            item for item in infra.MANIFEST["static_files"]
            if item.get("path") == "/opt/hams/systemd/ham.dx.daemon.service"
        )
        text = infra.format_env(entry["content"], {})
        self.assertIn('Environment="DX_NODES=dxc.nc7j.com:7373,w3lpl.net:7373"', text)

    def test_the_key_bootstrapper_commits_what_succeeded_then_fails_on_a_partial_result(self):
        # action_force_provision_all() now returns a "danger" result instead of raising when a daemon fails, so
        # the unit must commit what succeeded (files are already written) and then fail the unit itself.
        entry = next(
            item for item in infra.MANIFEST["static_files"]
            if item.get("path") == "/opt/hams/systemd/hams.daemon.keys.service"
        )
        text = infra.format_env(entry["content"], {"DB_NAME": "hams_prod"})
        command = next(line for line in text.splitlines() if line.startswith("ExecStart="))
        self.assertLess(command.index("env.cr.commit()"), command.index("assert r['params']['type'] == 'success'"))
        self.assertIn("r = env['daemon.key.registry'].action_force_provision_all()", command)

    def test_a_missing_variable_now_raises_instead_of_silently_degrading(self):
        # This must raise rather than silently return the unformatted
        # template, on the theory that "a hook with an unresolved
        # placeholder shouldn't crash the whole provisioning run" -- but format_env() is
        # never actually called on a hook's own template text (see format_env's own
        # docstring for the full, checked-against-every-real-call-site rationale). Every
        # real caller is provision_static_files() writing a path/src/url/content to disk;
        # a missing key there always means a real authoring bug, and used to mean silently
        # writing a real file to disk with a literal, unresolved "{VAR}" while reporting
        # success. See test_provision_static_files_raises_loudly_on_an_unresolved_placeholder
        # in ProvisionStaticFilesPermissionTests below for that end-to-end case.
        with self.assertRaises(KeyError):
            infra.format_env("host={MISSING}", {})


class SafeRemoveTests(_TmpDirTestCase):
    def test_removes_a_real_existing_file(self):
        path = os.path.join(self.tmp, "f.txt")
        with open(path, "w") as f:
            f.write("x")
        infra.safe_remove(path)
        self.assertFalse(os.path.exists(path))

    def test_a_missing_file_is_a_silent_no_op(self):
        keep = os.path.join(self.tmp, "keep.txt")
        with open(keep, "w") as f:
            f.write("x")
        self.assertIsNone(infra.safe_remove(os.path.join(self.tmp, "nope.txt")))
        self.assertEqual(os.listdir(self.tmp), ["keep.txt"])

    def test_a_directory_is_left_alone_and_the_oserror_is_swallowed(self):
        directory = os.path.join(self.tmp, "d")
        os.mkdir(directory)
        with self.assertLogs(infra._logger, "DEBUG") as logs:
            self.assertIsNone(infra.safe_remove(directory))
        self.assertTrue(os.path.isdir(directory))
        self.assertEqual(len(logs.records), 1)
        self.assertTrue(logs.output[0].endswith("OSError removing file: " + str(logs.records[0].args[0])))


class ApplyPermissionsTests(_TmpDirTestCase):
    def test_applies_mode_only_when_no_owner_given(self):
        path = os.path.join(self.tmp, "f.txt")
        with open(path, "w") as f:
            f.write("x")
        infra.apply_permissions(path, None, 0o600)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_applies_chown_when_a_real_owner_string_resolves(self):
        path = os.path.join(self.tmp, "f.txt")
        with open(path, "w") as f:
            f.write("x")
        mock_pwd = self.safe_patch_object(infra.pwd, "getpwnam")
        mock_pwd.return_value.pw_uid = 4242
        mock_grp = self.safe_patch_object(infra.grp, "getgrnam")
        mock_grp.return_value.gr_gid = 4343
        mock_chown = self.safe_patch_object(infra.os, "chown")
        infra.apply_permissions(path, "someuser:somegroup", 0o644)
        mock_chown.assert_called_once_with(path, 4242, 4343)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)

    def test_an_unresolvable_owner_string_skips_chown_but_still_chmods(self):
        path = os.path.join(self.tmp, "f.txt")
        with open(path, "w") as f:
            f.write("x")
        self.safe_patch_object(infra.pwd, "getpwnam", side_effect=KeyError("no such user"))
        mock_chown = self.safe_patch_object(infra.os, "chown")
        infra.apply_permissions(path, "nosuchuser:nosuchgroup", 0o644)
        mock_chown.assert_not_called()
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)

    def test_a_chmod_failure_is_swallowed_not_raised(self):
        mock_chmod = self.safe_patch_object(infra.os, "chmod", side_effect=OSError("simulated"))
        infra.apply_permissions(os.path.join(self.tmp, "f.txt"), None, 0o644)  # must not raise
        mock_chmod.assert_called_once()


class DownloadFileTests(_TmpDirTestCase):
    def test_writes_the_real_response_body_to_the_destination_path(self):
        mock_response = MagicMock()
        mock_response.read.side_effect = [b"file contents", b""]
        mock_response.__enter__.return_value = mock_response
        mock_response.__exit__.return_value = False
        self.safe_patch_object(infra.urllib.request, "urlopen", return_value=mock_response)

        dest = os.path.join(self.tmp, "downloaded.bin")
        infra.download_file("https://example.invalid/file", dest, 0o644, {})

        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"file contents")

    def test_a_network_failure_writes_an_empty_file_rather_than_crashing(self):
        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=OSError("simulated network partition"))
        dest = os.path.join(self.tmp, "downloaded.bin")
        infra.download_file("https://example.invalid/file", dest, 0o644, {})
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"")

    def test_a_network_failure_keeps_a_copy_that_is_already_installed(self):
        dest = os.path.join(self.tmp, "downloaded.bin")
        with open(dest, "wb") as f:
            f.write(b"good existing key")
        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=OSError("simulated timeout"))
        infra.download_file("https://example.invalid/file", dest, 0o644, {})
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"good existing key")

    def test_the_configured_user_agent_env_var_is_sent(self):
        captured = {}

        def fake_urlopen(req, timeout=5):
            captured["ua"] = req.headers.get("User-agent")
            m = MagicMock()
            m.read.return_value = b""
            m.__enter__.return_value = m
            m.__exit__.return_value = False
            return m

        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=fake_urlopen)
        infra.download_file("https://example.invalid/file", os.path.join(self.tmp, "f"), 0o644, {"SYSTEM_USER_AGENT": "MyAgent/1.0"})
        self.assertEqual(captured["ua"], "MyAgent/1.0")


class HonestUserAgentDefaultTests(_SafePatchTestCase):
    """ADR 0104: the provisioned and fallback User-Agent is URL-only, with no personal contact."""

    HONEST = "HamsComSyncDaemon/1.0 (+https://crawler.hams.com)"

    def test_download_file_default_user_agent_is_the_honest_string(self):
        captured = {}

        def fake_urlopen(req, timeout=5):
            captured["ua"] = req.headers.get("User-agent")
            m = MagicMock()
            m.read.return_value = b""
            m.__enter__.return_value = m
            m.__exit__.return_value = False
            return m

        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=fake_urlopen)
        with tempfile.TemporaryDirectory() as tmp:
            infra.download_file("https://example.invalid/file", os.path.join(tmp, "f"), 0o644, {})
        self.assertEqual(captured["ua"], self.HONEST)

    def test_every_system_user_agent_literal_in_this_module_is_the_honest_string(self):
        source = inspect.getsource(infra)
        literals = re.findall(r"SYSTEM_USER_AGENT=([^\"\n]+)", source)
        literals += re.findall(r"(?:get|setdefault)\(\s*\"SYSTEM_USER_AGENT\",\s*\"([^\"]+)\"", source)
        self.assertGreaterEqual(len(literals), 3)
        for literal in literals:
            self.assertEqual(literal, self.HONEST)
            self.assertNotRegex(literal, r"@|(?i:bruce|perens)|\d{3}[ .-]\d{3}[ .-]\d{4}")


class HookGenerateSslTests(_TmpDirTestCase):
    def test_generates_certs_via_run_cmd_func_when_none_exist_yet(self):
        fullchain = os.path.join(self.tmp, "fullchain.pem")

        def fake_run_cmd(cmd):
            # Simulate openssl actually producing the cert files.
            with open(fullchain, "w") as f:
                f.write("cert")
            with open(os.path.join(self.tmp, "privkey.pem"), "w") as f:
                f.write("key")

        mock_run = MagicMock(side_effect=fake_run_cmd)
        infra.hook_generate_ssl({"DOMAIN": "hams.com"}, "", self.tmp, mock_run)

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        self.assertIn("openssl", cmd)
        self.assertIn("CN=hams.com", cmd[-1])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "fullchain.pem")))

    def test_does_nothing_when_a_fullchain_already_exists(self):
        with open(os.path.join(self.tmp, "fullchain.pem"), "w") as f:
            f.write("existing cert")
        mock_run = MagicMock()
        infra.hook_generate_ssl({}, "", self.tmp, mock_run)
        mock_run.assert_not_called()

    def test_a_run_cmd_failure_is_swallowed(self):
        mock_run = MagicMock(side_effect=RuntimeError("simulated openssl failure"))
        infra.hook_generate_ssl({}, "", self.tmp, mock_run)  # must not raise
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "fullchain.pem")))


class HookCreatePdnsSqliteSchemaTests(_TmpDirTestCase):
    def test_creates_schema_via_sqlite3_stdin_when_no_db_exists_yet(self):
        db_path = os.path.join(self.tmp, "pdns.sqlite3")
        schema_path = os.path.join(self.tmp, "schema.sqlite3.sql")
        with open(schema_path, "w") as f:
            f.write("CREATE TABLE domains (id INTEGER);")
        self.safe_patch(
            "infrastructure.os.path.exists",
            side_effect=lambda p: p in (schema_path,),
        )
        self.safe_patch("infrastructure._PDNS_SQLITE_SCHEMA_PATH", schema_path)
        self.safe_patch("infrastructure.apply_permissions")
        mock_run = MagicMock()
        infra.hook_create_pdns_sqlite_schema({}, "", self.tmp, mock_run)

        mock_run.assert_called_once()
        (cmd,), kwargs = mock_run.call_args
        self.assertEqual(cmd, ["sqlite3", db_path])
        self.assertIn("stdin", kwargs)
        infra.apply_permissions.assert_called_once_with(db_path, "pdns:pdns", 0o664)

    def test_does_nothing_when_the_database_already_exists(self):
        db_path = os.path.join(self.tmp, "pdns.sqlite3")
        with open(db_path, "w") as f:
            f.write("existing db")
        mock_run = MagicMock()
        infra.hook_create_pdns_sqlite_schema({}, "", self.tmp, mock_run)
        mock_run.assert_not_called()

    def test_missing_packaged_schema_file_is_a_recorded_failure_not_a_raise(self):
        # A path that genuinely doesn't exist, rather than trusting this
        # box's own real pdns-backend-sqlite3 install state (which does
        # have the real schema file, so patching only os.path.exists
        # would still resolve the real _PDNS_SQLITE_SCHEMA_PATH to True).
        self.safe_patch(
            "infrastructure._PDNS_SQLITE_SCHEMA_PATH",
            os.path.join(self.tmp, "does-not-exist.sql"),
        )
        mock_run = MagicMock()
        infra.hook_create_pdns_sqlite_schema({}, "", self.tmp, mock_run)  # must not raise
        mock_run.assert_not_called()
        names = [name for name, _ in infra.get_hook_failures()]
        self.assertIn("hook_create_pdns_sqlite_schema", names)


class PdnsPublicConfigTests(_TmpDirTestCase):
    """The one PowerDNS that owns port 53 has no rate limiter in front of it (Bruce, 2026-10-04), so
    its shipped configuration is what keeps it from being an amplifier or an open resolver. The
    first tests read the MANIFEST; the last start a real pdns_server with exactly that file."""

    SCHEMA = infra._PDNS_SQLITE_SCHEMA_PATH
    TYPE_TXT, TYPE_ANY, TYPE_A, TYPE_AXFR = 16, 255, 1, 252

    @staticmethod
    def _static(path):
        return next(i for i in infra.MANIFEST["static_files"] if i.get("path") == path)

    def _config(self):
        return self._static("/opt/hams/etc/pdns-gsqlite3.conf")["content"]

    def _shipped_lua(self):
        """The script as provisioning writes it (static file contents go through str.format)."""
        return infra.format_env(self._static("/opt/hams/etc/pdns-prequery.lua")["content"], {})

    def _settings(self):
        return dict(l.split("=", 1) for l in self._config().splitlines() if "=" in l)

    def test_no_python_proxy_second_pdns_or_rate_limit_units_remain(self):
        paths = [i.get("path", "") for i in infra.MANIFEST["static_files"]]
        for gone in ("pdns-callbook.conf", "pdns.callbook.service", "callbook.dns.rrl.service"):
            self.assertFalse([p for p in paths if gone in p], gone)
        self.assertNotIn("callbook.dns.rrl.service", infra.SHARED_ODOO_ACCOUNT_UNITS)
        export = self._static("/opt/hams/systemd/callbook.dns.export.service")["content"]
        self.assertIn("After=network.target pdns.service", export)
        self.assertIn("CALLBOOK_PDNS_API_URL=http://127.0.0.1:8081/", export)
        self.assertNotIn("pdns.callbook", export)

    def test_one_instance_serves_both_zones_and_is_authoritative_only(self):
        c = self._settings()
        self.assertEqual(c["launch"], "gsqlite3:main,gsqlite3:callbook")
        self.assertEqual(c["gsqlite3-callbook-database"], "/var/lib/powerdns/callbook/callbook.sqlite3")
        self.assertNotIn("recursor", c)
        self.assertNotIn("local-port", c, "port 53 is the default")
        # ns1 has AAAA glue: listen on IPv6 too, but never fail to start on a host with IPv6 disabled
        self.assertEqual((c["local-address"], c["local-address-nonexist-fail"]), ("0.0.0.0, ::", "no"))
        # hams1 is the primary for prove1 (ns2) only: transfers to its address, no NOTIFY accepted, main backend DNSSEC-capable (hams.com unsigned)
        self.assertEqual((c["primary"], c["secondary"], c["disable-axfr"], c["allow-notify-from"]), ("yes", "no", "no", ""))
        self.assertEqual((c["allow-axfr-ips"], c["also-notify"], c["default-api-rectify"]), ("149.28.221.130", "149.28.221.130", "yes"))
        self.assertEqual((c["gsqlite3-main-dnssec"], c["gsqlite3-callbook-dnssec"]), ("yes", "no"))

    def test_alias_expansion_settings_match_what_runs_on_hams1(self):
        """The apex hams.com ALIAS to hams.perens.com needs these three (set by hand on hams1 on 2026-11-16, so
        a provisioning run must render them, not undo them). The resolver is only used for ALIAS lookups; the
        server still answers no recursion (see test_names_outside_our_zones_are_still_refused...)."""
        c = self._settings()
        self.assertEqual(infra.PDNS_ALIAS_RESOLVER, "108.61.10.10")
        self.assertEqual(c["resolver"], infra.PDNS_ALIAS_RESOLVER)
        self.assertEqual((c["expand-alias"], c["outgoing-axfr-expand-alias"]), ("yes", "yes"))
        self.assertNotIn("{", c["resolver"])

    def test_amplification_and_exposure_settings(self):
        c = self._settings()
        self.assertEqual(c["any-to-tcp"], "yes")
        # Bruce, 2026-10-04: PowerDNS's own default, so a ~700-byte callbook answer is ONE UDP packet.
        # The ~14x reflection factor for a forged 55-byte query is accepted (see the runbook).
        self.assertEqual(c["udp-truncation-threshold"], "1232")
        self.assertEqual(c["lua-prequery-script"], "/opt/hams/etc/pdns-prequery.lua")
        self.assertEqual(c["version-string"], "anonymous")
        self.assertEqual(c["security-poll-suffix"], "")
        self.assertEqual(c["log-dns-queries"], "no")
        self.assertLessEqual(int(c["max-tcp-connections-per-client"]), 10)
        self.assertGreater(int(c["max-tcp-transactions-per-conn"]), 0)
        self.assertEqual(c["webserver-address"], "127.0.0.1")
        self.assertEqual(c["webserver-allow-from"], "127.0.0.0/8,::1/128")
        self.assertEqual(c["allow-dnsupdate-from"], "127.0.0.0/8,::1/128")

    def test_callbook_database_is_created_before_pdns_starts(self):
        entry = next(d for d in infra.MANIFEST["directories"] if d["path"] == "/var/lib/powerdns/callbook")
        self.assertIn(infra.hook_create_callbook_sqlite_schema, entry["post_provision_hooks"])
        mock_run = MagicMock()
        self.safe_patch("infrastructure.apply_permissions")
        self.safe_patch("infrastructure._PDNS_SQLITE_SCHEMA_PATH", os.path.join(self.tmp, "none.sql"))
        infra.hook_create_callbook_sqlite_schema({}, "", self.tmp, mock_run)
        mock_run.assert_not_called()
        self.assertEqual(infra.get_hook_failures(), [], "a host without pdns needs no database")

    # ---- real pdns_server ----
    @staticmethod
    def _packet(name, qtype, bufsize=None, qclass=1):
        labels = b"".join(bytes([len(p)]) + p.encode() for p in name.rstrip(".").split("."))
        extra = b"\x00\x00\x29" + struct.pack("!H", bufsize) + b"\x00\x00\x00\x00\x00\x00" if bufsize else b""
        header = struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 1 if bufsize else 0)
        return header + labels + b"\x00" + struct.pack("!HH", qtype, qclass) + extra

    @staticmethod
    def _reply_fields(data):
        flags = struct.unpack("!H", data[2:4])[0]
        return {"tc": bool(flags & 0x200), "ra": bool(flags & 0x80), "rcode": flags & 15,
                "answers": struct.unpack("!H", data[6:8])[0], "size": len(data)}

    # [@ANCHOR: test_infrastructure:pdns_hang_seconds]
    _PDNS_HANG_SECONDS = 90
    _PDNS_READY_LINE = "ready to distribute questions"

    # [@ANCHOR: test_infrastructure:pdns_udp]
    def _udp(self, port, packet):
        """One query, and the reply. A reply is certain to come, so wait for it for as long as only a hung server
        takes (`_PDNS_HANG_SECONDS`) instead of guessing how slow a busy machine is."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(self._PDNS_HANG_SECONDS)
            sock.sendto(packet, ("127.0.0.1", port))
            return self._reply_fields(sock.recv(65535)) | {}

    def _tcp(self, port, packet):
        with socket.create_connection(("127.0.0.1", port), timeout=self._PDNS_HANG_SECONDS) as sock:
            sock.sendall(struct.pack("!H", len(packet)) + packet)
            size = struct.unpack("!H", sock.recv(2))[0]
            data = b""
            while len(data) < size:
                chunk = sock.recv(size - len(data))
                if not chunk:
                    break
                data += chunk
            return self._reply_fields(data)

    def _make_db(self, path, zone, records):
        """records: (name relative to the zone or '', type, content). A SOA and an NS are added."""
        import sqlite3
        conn = sqlite3.connect(path)
        with open(self.SCHEMA) as fh:
            conn.executescript(fh.read())
        conn.execute("INSERT INTO domains(id, name, type) VALUES (1, ?, 'NATIVE')", (zone,))
        rows = [(1, zone, "SOA", f"ns1.{zone} hostmaster.{zone} 1 10800 3600 604800 3600", 300),
                (1, zone, "NS", f"ns1.{zone}", 300)]
        rows += [(1, f"{label}.{zone}" if label else zone, rtype, content, 300) for label, rtype, content in records]
        conn.executemany("INSERT INTO records(domain_id,name,type,content,ttl,auth) VALUES (?,?,?,?,?,1)",
                         rows)
        conn.commit()
        conn.close()

    # [@ANCHOR: test_infrastructure:pdns_udp_dropped]
    def _udp_dropped(self, port, packet):
        """True when the server answers `packet` with nothing. A missing reply cannot be waited for, so the absence is
        shown by ordering instead of by a timeout: after `packet` the same socket sends three control queries (id
        0x4321) and waits for all three replies, each of which needs the server's threads to run, then 0.3 s more for a
        straggler; any reply that does not carry the control id is the answer to `packet`."""
        control = bytearray(self._packet("alias.u.example.org", self.TYPE_TXT))
        struct.pack_into("!H", control, 0, 0x4321)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(self._PDNS_HANG_SECONDS)
            sock.sendto(packet, ("127.0.0.1", port))
            answered = False
            for _ in range(3):
                sock.sendto(bytes(control), ("127.0.0.1", port))
                while True:
                    data = sock.recv(65535)
                    if struct.unpack("!H", data[:2])[0] == 0x4321:
                        break
                    answered = True
            sock.settimeout(0.3)
            try:
                while True:
                    if struct.unpack("!H", sock.recv(65535)[:2])[0] != 0x4321:
                        answered = True
            except socket.timeout:
                pass
            return not answered

    @staticmethod
    def _txt(*strings):
        return " ".join('"' + x + '"' for x in strings)

    def _start_shipped_pdns(self):
        """A real pdns_server with exactly the shipped config and the exact shipped Lua script
        (only the file paths and the port differ). Returns the UDP/TCP port."""
        main_db = os.path.join(self.tmp, "main.sqlite3")
        callbook_db = os.path.join(self.tmp, "callbook.sqlite3")
        self._make_db(main_db, "u.example.org", [
            ("alias", "TXT", self._txt("small")), ("alias", "A", "192.0.2.7"), ("alias", "AAAA", "2001:db8::7"),
            ("alias", "MX", "10 mail.u.example.org"), ("alias", "CAA", '0 issue "letsencrypt.org"'),
            ("alias", "LOC", "37 52 0.000 N 122 16 0.000 W 0.00m 1m 10000m 10m"),
            ("_sip._tcp.alias", "SRV", "10 5 5060 alias.u.example.org"), ("www.alias", "CNAME", "alias.u.example.org"),
        ])
        self._make_db(callbook_db, "callbook.example.org", [
            ("k6bp", "TXT", self._txt("x" * 250, "y" * 250, "z" * 250)),
            ("huge", "TXT", self._txt(*["h" * 250] * 6)),
        ])
        config = self._config().replace("{DOMAIN}", "example.org").replace("{PDNS_API_KEY}", "testkey")
        config = config.replace("/var/lib/powerdns/pdns.sqlite3", main_db)
        config = config.replace("/var/lib/powerdns/callbook/callbook.sqlite3", callbook_db)
        shipped_lua = os.path.join(self.tmp, "pdns-prequery.lua")
        with open(shipped_lua, "w") as fh:
            fh.write(self._shipped_lua())
        self.assertIn("lua-prequery-script=/opt/hams/etc/pdns-prequery.lua", config)
        config = config.replace("/opt/hams/etc/pdns-prequery.lua", shipped_lua)
        # The shipped ALIAS resolver is a real one on the internet; the test server gets a closed loopback port.
        resolver = f"resolver={infra.PDNS_ALIAS_RESOLVER}"
        self.assertIn(resolver, config)
        config = config.replace(resolver, "resolver=127.0.0.1:9")
        config_dir = os.path.join(self.tmp, "etc")
        os.makedirs(config_dir)
        with open(os.path.join(config_dir, "pdns-shipped.conf"), "w") as fh:
            fh.write(config)
        sockdir = tempfile.mkdtemp(prefix="pdp")  # a UNIX socket path must be short
        self.addCleanup(lambda: shutil.rmtree(sockdir, ignore_errors=True))
        # pdns binds the port on UDP and on TCP, and the port is chosen here before pdns starts, so a parallel
        # test step can take it in between ("Unable to bind UDP socket ... Address already in use"). Reserve the
        # port on both protocols, and when pdns still reports the address in use, choose new ports and start again.
        for attempt in range(5):
            dns_port, web_port = self._free_dns_and_web_ports()
            log = open(os.path.join(self.tmp, "pdns.log"), "w")
            proc = subprocess.Popen(
                ["pdns_server", "--guardian=no", "--daemon=no", "--disable-syslog", "--write-pid=no",
                 f"--config-dir={config_dir}", "--config-name=shipped", f"--socket-dir={sockdir}",
                 "--local-address=127.0.0.1", f"--local-port={dns_port}", f"--webserver-port={web_port}"],
                stdout=log, stderr=subprocess.STDOUT)
            self.addCleanup(lambda proc=proc, log=log: (proc.terminate(), proc.wait(self._PDNS_HANG_SECONDS), log.close()))
            # Ready is what pdns says in its log, not an answer inside a guessed time: with 100 CPU hogs on 16 cores
            # the start took longer than the old fixed 15 s. Wait while the process lives, up to the
            # hang limit.
            deadline = time.time() + self._PDNS_HANG_SECONDS
            while proc.poll() is None and time.time() < deadline:
                log.flush()
                with open(os.path.join(self.tmp, "pdns.log")) as fh:
                    if self._PDNS_READY_LINE in fh.read():
                        self._udp(dns_port, self._packet("alias.u.example.org", self.TYPE_TXT))
                        return dns_port
                time.sleep(0.1)
            log.flush()
            with open(os.path.join(self.tmp, "pdns.log")) as fh:
                tail = fh.read()[-800:]
            if proc.poll() is not None and "Address already in use" in tail and attempt < 4:
                continue
            self.fail("pdns_server did not start: " + tail)

    @staticmethod
    def _free_dns_and_web_ports():
        """A port that is free on both UDP and TCP (DNS uses both) and a free TCP port for the web server."""
        held = []
        try:
            while True:
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                held.append(udp)
                udp.bind(("127.0.0.1", 0))
                port = udp.getsockname()[1]
                tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                held.append(tcp)
                try:
                    tcp.bind(("127.0.0.1", port))
                except OSError:
                    continue
                web = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                held.append(web)
                web.bind(("127.0.0.1", 0))
                return port, web.getsockname()[1]
        finally:
            for s in held:
                s.close()

    def _skip_without_pdns(self):
        if not shutil.which("pdns_server") or not os.path.exists(self.SCHEMA):
            self.skipTest("pdns_server or its sqlite3 schema is not installed")

    def test_single_packet_answers_fit_at_1232_and_truncate_only_above_it(self):
        self._skip_without_pdns()
        port = self._start_shipped_pdns()
        small = self._udp(port, self._packet("alias.u.example.org", self.TYPE_TXT, bufsize=1232))
        self.assertEqual((small["rcode"], small["answers"], small["tc"]), (0, 1, False))
        # A callbook-sized answer (~800 bytes) goes out in ONE UDP packet to a client that advertises 1232.
        callbook = self._udp(port, self._packet("k6bp.callbook.example.org", self.TYPE_TXT, bufsize=1232))
        self.assertEqual((callbook["rcode"], callbook["answers"], callbook["tc"]), (0, 1, False))
        self.assertGreater(callbook["size"], 700)
        self.assertLessEqual(callbook["size"], 1232)
        # The same, and a bigger buffer, still fit; a client with no EDNS gets 512 bytes at most, so it is told to use TCP.
        self.assertFalse(self._udp(port, self._packet("k6bp.callbook.example.org", self.TYPE_TXT, bufsize=4096))["tc"])
        plain = self._udp(port, self._packet("k6bp.callbook.example.org", self.TYPE_TXT))
        self.assertTrue(plain["tc"] and plain["answers"] == 0 and plain["size"] <= 512, plain)
        # An answer above 1232 is never sent over UDP, whatever the client advertises.
        huge = self._udp(port, self._packet("huge.callbook.example.org", self.TYPE_TXT, bufsize=4096))
        self.assertTrue(huge["tc"] and huge["answers"] == 0 and huge["size"] <= 100, huge)
        over_tcp = self._tcp(port, self._packet("k6bp.callbook.example.org", self.TYPE_TXT))
        self.assertEqual((over_tcp["rcode"], over_tcp["answers"]), (0, 1))
        self.assertEqual(self._tcp(port, self._packet("huge.callbook.example.org", self.TYPE_TXT))["answers"], 1)

    def test_every_type_our_zones_hold_is_answered(self):
        self._skip_without_pdns()
        port = self._start_shipped_pdns()
        for qtype, name in ((1, "alias.u.example.org"), (28, "alias.u.example.org"), (15, "alias.u.example.org"),
                            (16, "alias.u.example.org"), (257, "alias.u.example.org"), (29, "alias.u.example.org"),
                            (33, "_sip._tcp.alias.u.example.org"), (5, "www.alias.u.example.org"),
                            (2, "u.example.org"), (6, "u.example.org"), (2, "callbook.example.org"),
                            (6, "callbook.example.org"), (16, "k6bp.callbook.example.org")):
            reply = self._udp(port, self._packet(name, qtype, bufsize=1232))
            self.assertEqual(reply["rcode"], 0, (name, qtype))
            self.assertGreaterEqual(reply["answers"], 1, (name, qtype))
        # Types we hold no record of, but that resolvers and browsers ask for any name, are an empty
        # NOERROR (NODATA), not REFUSED: refusing them would make resolvers distrust this server.
        for qtype in (43, 44, 35, 48, 64, 65):  # 48 DNSKEY: asked by validators once hams.com is signed; a small NODATA while unsigned
            reply = self._udp(port, self._packet("alias.u.example.org", qtype, bufsize=1232))
            self.assertEqual((reply["rcode"], reply["answers"]), (0, 0), qtype)
            self.assertLessEqual(reply["size"], 150, qtype)

    def test_unusual_query_types_are_refused_with_a_reply_no_larger_than_the_query(self):
        self._skip_without_pdns()
        port = self._start_shipped_pdns()
        # ANY, IXFR, AXFR, MAILB, MAILA, TKEY, TSIG, RRSIG, NSEC, NSEC3, NULL, WKS, HINFO, ISDN, unassigned, 0.
        for qtype in (255, 251, 252, 253, 254, 249, 250, 46, 47, 50, 10, 11, 13, 20, 99, 0, 65280):
            for name in ("alias.u.example.org", "k6bp.callbook.example.org", "u.example.org", "www.example.com"):
                query = self._packet(name, qtype, bufsize=4096)
                reply = self._udp(port, query)
                self.assertEqual(reply["rcode"], 5, (name, qtype, reply))
                self.assertEqual(reply["answers"], 0)
                self.assertLessEqual(reply["size"], len(query), (name, qtype, "no amplification"))
        # Measured: the prequery hook runs for UDP only. Over TCP (the handshake proves the source address)
        # ANY is answered normally, which is what RFC 8482 allows and what we want.
        any_tcp = self._tcp(port, self._packet("k6bp.callbook.example.org", self.TYPE_ANY))
        self.assertEqual((any_tcp["rcode"], any_tcp["answers"]), (0, 1), any_tcp)

    def test_what_powerdns_itself_does_with_the_rest(self):
        """The Lua hook cannot see class, opcode or flags, so these are PowerDNS's own behavior,
        pinned here so an upgrade that changes it fails a test."""
        self._skip_without_pdns()
        port = self._start_shipped_pdns()
        for qclass in (3, 4):  # CH, HS: refused or not implemented, never an answer, never larger than the query
            query = self._packet("alias.u.example.org", self.TYPE_TXT, qclass=qclass, bufsize=1232)
            reply = self._udp(port, query)
            self.assertIn(reply["rcode"], (4, 5), qclass)
            self.assertEqual(reply["answers"], 0)
            self.assertLessEqual(reply["size"], len(query))
        # Class ANY (255) is answered like IN, with an answer of the same size: no amplification beyond IN.
        as_in = self._udp(port, self._packet("alias.u.example.org", self.TYPE_TXT, bufsize=1232))
        as_any = self._udp(port, self._packet("alias.u.example.org", self.TYPE_TXT, qclass=255, bufsize=1232))
        self.assertEqual((as_any["rcode"], as_any["size"]), (as_in["rcode"], as_in["size"]))
        # Opcodes IQUERY, STATUS and 3 and a reply sent as a query are dropped without any answer; NOTIFY and
        # UPDATE are answered with an error (FORMERR/NOTIMP/REFUSED) no larger than the query.
        for opcode in (1, 2, 3):
            self.assertTrue(self._udp_dropped(port, self._query_with(opcode=opcode)), opcode)
        for opcode in (4, 5):
            reply = self._udp(port, self._query_with(opcode=opcode))
            self.assertIn(reply["rcode"], (1, 4, 5), opcode)
            self.assertEqual(reply["answers"], 0)
            self.assertLessEqual(reply["size"], len(self._query_with(opcode=opcode)))
        self.assertTrue(self._udp_dropped(port, self._query_with(flags=0x8100)), "a packet with the response bit set")
        # Malformed packets are dropped by PowerDNS itself: a truncated header, a question count with no question.
        self.assertTrue(self._udp_dropped(port, b"\x12\x34\x01"))
        self.assertTrue(self._udp_dropped(port, b"\x12\x34\x01\x00\x00\x05\x00\x00\x00\x00\x00\x00"))

    # ---- the query helpers themselves, against a stub server (no pdns_server needed) ----
    def _stub_dns(self, behaviour):
        """A UDP server on loopback; `behaviour(sock, data, addr)` runs for every datagram. Returns its port."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(0.1)
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    data, addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                behaviour(sock, data, addr)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(5), sock.close()))
        return sock.getsockname()[1]

    @staticmethod
    def _reply_to(data):
        return bytes([data[0], data[1], 0x81, 0x80]) + data[4:]

    def test_a_reply_that_takes_longer_than_the_old_fixed_wait_is_still_received(self):
        """Tests [@ANCHOR: test_infrastructure:pdns_udp] and [@ANCHOR: test_infrastructure:pdns_hang_seconds]:
        a server that is only slow (3.6 s, longer than the 3 s the helper once allowed) is not a failure."""
        def slow(sock, data, addr):
            time.sleep(3.6)
            sock.sendto(self._reply_to(data), addr)
        port = self._stub_dns(slow)
        reply = self._udp(port, self._packet("alias.u.example.org", self.TYPE_TXT))
        self.assertEqual(reply["rcode"], 0)

    def test_a_server_that_never_answers_still_fails_the_helper(self):
        """Tests [@ANCHOR: test_infrastructure:pdns_hang_seconds]: the wait is bounded, so a hung server fails."""
        port = self._stub_dns(lambda sock, data, addr: None)
        self.safe_patch("test_infrastructure.PdnsPublicConfigTests._PDNS_HANG_SECONDS", 0.5)
        with self.assertRaises(socket.timeout):
            self._udp(port, self._packet("alias.u.example.org", self.TYPE_TXT))

    def test_dropped_is_true_for_a_packet_the_server_ignores_even_when_replies_are_slow(self):
        """Tests [@ANCHOR: test_infrastructure:pdns_udp_dropped]: only the control queries are answered, each after 0.4 s."""
        def answer_control_only(sock, data, addr):
            if data[:2] == b"\x43\x21":
                time.sleep(0.4)
                sock.sendto(self._reply_to(data), addr)
        port = self._stub_dns(answer_control_only)
        self.assertTrue(self._udp_dropped(port, self._query_with(opcode=1)))

    def test_dropped_is_false_when_the_server_does_answer_the_packet(self):
        """Tests [@ANCHOR: test_infrastructure:pdns_udp_dropped]: a reply to the probe, however slow, is not a drop."""
        def answer_everything(sock, data, addr):
            time.sleep(0.2)
            sock.sendto(self._reply_to(data), addr)
        port = self._stub_dns(answer_everything)
        self.assertFalse(self._udp_dropped(port, self._query_with(opcode=1)))


    def _query_with(self, opcode=0, flags=0x0100):
        packet = bytearray(self._packet("alias.u.example.org", self.TYPE_TXT))
        struct.pack_into("!H", packet, 2, flags | (opcode << 11))
        return bytes(packet)

    def test_names_outside_our_zones_are_still_refused_and_it_is_not_a_resolver(self):
        self._skip_without_pdns()
        port = self._start_shipped_pdns()
        for qtype in (self.TYPE_A, self.TYPE_TXT, 28, 2, 6):
            query = self._packet("www.example.com", qtype, bufsize=1232)
            outside = self._udp(port, query)
            self.assertEqual(outside["rcode"], 5, qtype)
            self.assertFalse(outside["ra"], "recursion is not available")
            self.assertEqual(outside["answers"], 0)
            self.assertLessEqual(outside["size"], len(query))
        self.assertEqual(self._tcp(port, self._packet("www.example.com", self.TYPE_A))["rcode"], 5)
        self.assertEqual(self._udp(port, self._packet(".", 2))["rcode"], 5)
        axfr = self._tcp(port, self._packet("callbook.example.org", self.TYPE_AXFR))
        self.assertTrue(axfr["rcode"] != 0 or axfr["answers"] == 0, axfr)
        version = self._udp(port, self._packet("version.bind", self.TYPE_TXT, qclass=3))
        self.assertEqual(version["answers"], 0, "no version string is revealed")

    def test_the_shipped_script_fails_open_and_uses_only_the_two_documented_calls(self):
        script = self._shipped_lua()
        self.assertNotIn("{{", script, "provisioning's str.format turns doubled braces into one; none may remain")
        self.assertIn("pcall(", script, "a changed PowerDNS API must not SERVFAIL every query")
        self.assertEqual(sorted(set(re.findall(r"\bp:(\w+)\(", script))), ["getQuestion", "setRcode"])
        served = {int(n) for n in re.findall(r"\[(\d+)\] = true", script)}
        self.assertEqual(served, {1, 2, 5, 6, 15, 16, 28, 29, 33, 35, 43, 44, 48, 64, 65, 257})
        for never in (255, 251, 252, 46, 47):
            self.assertNotIn(never, served)


class HookClearPycacheTests(_TmpDirTestCase):
    def test_removes_every_entry_under_the_pycache_dir(self):
        pycache = os.path.join(self.tmp, "pycache")
        os.makedirs(os.path.join(pycache, "subdir"))
        with open(os.path.join(pycache, "a.pyc"), "w") as f:
            f.write("x")
        infra.hook_clear_pycache({}, self.tmp, pycache, MagicMock())
        self.assertEqual(os.listdir(pycache), [])

    def test_recompiles_daemons_when_a_daemons_dir_exists_under_dest_dir(self):
        pycache = os.path.join(self.tmp, "pycache")
        os.makedirs(pycache)
        daemons_dir = os.path.join(self.tmp, "opt", "hams", "daemons")
        os.makedirs(daemons_dir)
        mock_compile = self.safe_patch_object(infra.compileall, "compile_dir")
        infra.hook_clear_pycache({}, self.tmp, pycache, MagicMock())
        mock_compile.assert_called_once_with(daemons_dir, quiet=1)

    def test_a_missing_pycache_dir_is_a_silent_no_op_for_the_removal_step(self):
        infra.hook_clear_pycache({}, self.tmp, os.path.join(self.tmp, "nope"), MagicMock())  # must not raise


class HookInstallKeyringTests(_TmpDirTestCase):
    def test_hook_install_odoo_key_dearmors_into_the_odoo_keyring_path(self):
        key_path = os.path.join(self.tmp, "downloaded.key")
        with open(key_path, "w") as f:
            f.write("armored key data")
        mock_run = MagicMock()
        infra.hook_install_odoo_key({}, self.tmp, key_path, mock_run)
        out = os.path.join(self.tmp, "usr/share/keyrings/odoo-archive-keyring.gpg")
        mock_run.assert_called_once_with(["gpg", "--dearmor", "-o", out, "--yes", key_path])
        self.assertFalse(os.path.exists(key_path))

    def test_an_empty_download_keeps_an_installed_keyring_and_never_runs_gpg(self):
        # QA-018: with the key server unreachable download_file() leaves an empty file; gpg --dearmor on it died.
        out = os.path.join(self.tmp, "usr/share/keyrings/odoo-archive-keyring.gpg")
        os.makedirs(os.path.dirname(out))
        with open(out, "wb") as f:
            f.write(b"installed keyring")
        key_path = os.path.join(self.tmp, "downloaded.key")
        open(key_path, "w").close()
        mock_run = MagicMock()
        infra.hook_install_odoo_key({}, self.tmp, key_path, mock_run)
        mock_run.assert_not_called()
        with open(out, "rb") as f:
            self.assertEqual(f.read(), b"installed keyring")
        self.assertFalse(os.path.exists(key_path))

    def test_an_empty_download_with_no_keyring_fails_with_a_message_naming_the_url_and_the_keyring(self):
        key_path = os.path.join(self.tmp, "downloaded.key")
        open(key_path, "w").close()
        for hook, url in ((infra.hook_install_odoo_key, "nightly.odoo.com/odoo.key"),
                          (infra.hook_install_pg_key, "postgresql.org/media/keys")):
            with self.assertRaises(RuntimeError) as ctx:
                hook({}, self.tmp, key_path, MagicMock())
            self.assertIn(url, str(ctx.exception))
            self.assertIn("keyring", str(ctx.exception))

    def test_provisioning_does_not_fetch_a_key_whose_keyring_is_already_installed(self):
        # QA-018: a run needs no network for a key it already has.
        out = os.path.join(self.tmp, "usr/share/keyrings/odoo-archive-keyring.gpg")
        os.makedirs(os.path.dirname(out))
        with open(out, "wb") as f:
            f.write(b"installed keyring")
        spec = next(d for d in infra.MANIFEST["static_files"] if d.get("url") == "https://nightly.odoo.com/odoo.key")
        self.assertEqual(spec["skip_if_installed"], "/usr/share/keyrings/odoo-archive-keyring.gpg")
        with patch.dict(infra.MANIFEST, {"static_files": [spec]}), \
                patch.object(infra, "download_file") as mock_download:
            infra.provision_static_files(MagicMock(), {}, environment="early_prod", dest_dir=self.tmp)
        mock_download.assert_not_called()

    def test_hook_install_pg_key_dearmors_into_the_postgresql_keyring_path(self):
        key_path = os.path.join(self.tmp, "downloaded.key")
        with open(key_path, "w") as f:
            f.write("armored key data")
        mock_run = MagicMock()
        infra.hook_install_pg_key({}, self.tmp, key_path, mock_run)
        out = os.path.join(self.tmp, "usr/share/keyrings/postgresql-keyring.gpg")
        mock_run.assert_called_once_with(["gpg", "--dearmor", "-o", out, "--yes", key_path])
        self.assertFalse(os.path.exists(key_path))


class HookInstallKopiaBinaryTests(_TmpDirTestCase):
    # KOPIA_ARCH is always passed explicitly in env_vars here (rather than left for
    # _kopia_release_arch to auto-resolve via a real dpkg-architecture call) so these
    # tests are deterministic regardless of the real architecture of whatever machine
    # actually runs them -- _kopia_release_arch itself has its own dedicated tests below.
    def test_extracts_and_chmods_the_kopia_binary_via_run_cmd_func(self):
        archive_path = os.path.join(self.tmp, "kopia.tar.gz")
        with open(archive_path, "w") as f:
            f.write("fake archive bytes")

        mock_run = MagicMock()
        infra.hook_install_kopia_binary({"KOPIA_ARCH": "arm64"}, self.tmp, archive_path, mock_run)

        target_dir = os.path.join(self.tmp, "usr", "bin")
        self.assertEqual(mock_run.call_count, 2)
        extract_cmd = mock_run.call_args_list[0][0][0]
        self.assertIn("tar", extract_cmd)
        self.assertIn(target_dir, extract_cmd)
        # On a real Raspberry Pi 500 (aarch64) the internal tar-extraction path must not be
        # hardcoded to "kopia-0.23.1-linux-x64/kopia" regardless of the real machine
        # architecture -- tar/chmod both "succeed" against the wrong-architecture
        # binary (they don't inspect ELF headers), so the mistake would stay silent until kopia
        # was actually invoked later and failed with "Exec format error". The x86_64 dev box
        # cannot catch it. This asserts the extracted path name matches the real (here, mocked) architecture.
        self.assertIn("kopia-0.23.1-linux-arm64/kopia", extract_cmd)
        chmod_cmd = mock_run.call_args_list[1][0][0]
        self.assertEqual(chmod_cmd, ["chmod", "+x", os.path.join(target_dir, "kopia")])
        self.assertFalse(os.path.exists(archive_path))

    def test_a_run_cmd_failure_is_swallowed_and_the_archive_is_still_cleaned_up(self):
        archive_path = os.path.join(self.tmp, "kopia.tar.gz")
        with open(archive_path, "w") as f:
            f.write("fake archive bytes")
        mock_run = MagicMock(side_effect=RuntimeError("simulated tar failure"))
        infra.hook_install_kopia_binary(
            {"KOPIA_ARCH": "arm64"}, self.tmp, archive_path, mock_run
        )  # must not raise
        self.assertFalse(os.path.exists(archive_path))
        # Swallowing the failure must not be the end of the story: provisioning
        # would otherwise report plain success even with no kopia binary
        # installed. The failure must also be recorded for the end-of-run summary, not just logged and forgotten.
        failures = infra.get_hook_failures()
        self.assertEqual(len(failures), 1)
        name, msg = failures[0]
        self.assertEqual(name, "hook_install_kopia_binary")
        self.assertIn("simulated tar failure", msg)
        summary = infra.render_hook_failure_summary()
        self.assertIn("DEGRADED", summary)
        self.assertIn("hook_install_kopia_binary", summary)

    def test_an_unresolvable_architecture_is_swallowed_too_not_raised(self):
        # hook_install_kopia_binary's own try/except covers _kopia_release_arch's
        # deliberate RuntimeError for an unmapped architecture too, same as any other
        # failure in this best-effort install -- it logs and cleans up rather than
        # crashing the rest of provisioning over an optional backup tool.
        archive_path = os.path.join(self.tmp, "kopia.tar.gz")
        with open(archive_path, "w") as f:
            f.write("fake archive bytes")
        infra.hook_install_kopia_binary(
            {"DEB_TARGET_ARCH_CPU": "riscv64"}, self.tmp, archive_path, MagicMock()
        )  # must not raise
        self.assertFalse(os.path.exists(archive_path))


class HookInstallWkhtmltopdfTests(_TmpDirTestCase):
    # Real production failure: "Unable to find Wkhtmltopdf on this system"
    # -- Debian dropped the wkhtmltopdf package from its own repos entirely, so Odoo's own PDF
    # reports (e.g. Event: Registration Confirmation's attached ticket) failed outright. Odoo's
    # own docs point at wkhtmltopdf's own GitHub releases instead of a distro package.
    def test_installs_the_downloaded_deb_via_apt_get_so_its_own_deps_resolve(self):
        deb_path = os.path.join(self.tmp, "wkhtmltox.deb")
        with open(deb_path, "w") as f:
            f.write("fake deb bytes")
        mock_run = MagicMock()
        infra.hook_install_wkhtmltopdf({}, self.tmp, deb_path, mock_run)
        # apt-get install (not a bare dpkg -i) so the package's own declared Depends
        # (xfonts-75dpi, xfonts-base, and friends) resolve automatically instead of being
        # left missing, exactly as verified against the real production install.
        mock_run.assert_called_once_with(["apt-get", "install", "-y", deb_path])
        self.assertFalse(os.path.exists(deb_path))

    def test_a_run_cmd_failure_is_swallowed_and_the_deb_is_still_cleaned_up(self):
        deb_path = os.path.join(self.tmp, "wkhtmltox.deb")
        with open(deb_path, "w") as f:
            f.write("fake deb bytes")
        mock_run = MagicMock(side_effect=RuntimeError("simulated apt failure"))
        infra.hook_install_wkhtmltopdf({}, self.tmp, deb_path, mock_run)  # must not raise
        self.assertFalse(os.path.exists(deb_path))
        failures = infra.get_hook_failures()
        self.assertEqual(len(failures), 1)
        name, msg = failures[0]
        self.assertEqual(name, "hook_install_wkhtmltopdf")
        self.assertIn("simulated apt failure", msg)
        summary = infra.render_hook_failure_summary()
        self.assertIn("DEGRADED", summary)
        self.assertIn("hook_install_wkhtmltopdf", summary)


class HookFailureSummaryTests(_TmpDirTestCase):
    """Tests for the end-of-run hook-failure summary mechanism itself:
    non-fatal hook failures must be collected across a run and surfaced in
    one prominent summary, without aborting the run for any single one."""

    def test_two_failing_hooks_both_appear_in_the_end_of_run_summary(self):
        archive_path = os.path.join(self.tmp, "kopia.tar.gz")
        with open(archive_path, "w") as f:
            f.write("fake archive bytes")
        infra.hook_install_kopia_binary(
            {"KOPIA_ARCH": "arm64"},
            self.tmp,
            archive_path,
            MagicMock(side_effect=RuntimeError("simulated tar failure")),
        )

        ssl_dir = os.path.join(self.tmp, "ssl")
        os.makedirs(ssl_dir, exist_ok=True)
        infra.hook_generate_ssl(
            {},
            self.tmp,
            ssl_dir,
            MagicMock(side_effect=RuntimeError("simulated openssl failure")),
        )

        failures = infra.get_hook_failures()
        names = [name for name, _ in failures]
        self.assertEqual(len(failures), 2)
        self.assertIn("hook_install_kopia_binary", names)
        self.assertIn("hook_generate_ssl", names)

        summary = infra.render_hook_failure_summary()
        self.assertIn("DEGRADED", summary)
        self.assertIn("hook_install_kopia_binary", summary)
        self.assertIn("hook_generate_ssl", summary)
        self.assertIn("simulated tar failure", summary)
        self.assertIn("simulated openssl failure", summary)

        self.assertTrue(infra.print_hook_failure_summary())

    def test_a_clean_run_with_no_hook_failures_produces_no_degraded_marker(self):
        self.assertEqual(infra.get_hook_failures(), [])
        self.assertIsNone(infra.render_hook_failure_summary())
        self.assertFalse(infra.print_hook_failure_summary())

    def test_reset_hook_failures_clears_prior_recordings(self):
        infra.record_hook_failure("some_hook", RuntimeError("boom"))
        self.assertEqual(len(infra.get_hook_failures()), 1)
        infra.reset_hook_failures()
        self.assertEqual(infra.get_hook_failures(), [])
        self.assertIsNone(infra.render_hook_failure_summary())


class ExecuteHooksTests(_TmpDirTestCase):
    """execute_hooks() is the dispatcher that runs MANIFEST["directories"]
    entries' post_provision_hooks for a given environment. It must actually
    be called from provision_environment (an isolated exercise is not enough):
    apply_production_directories() creates the directories but never runs
    their hooks, so without that call hook_generate_ssl and hook_clear_pycache
    would silently never run during a real provisioning run. These tests call the real
    execute_hooks() (not a mock of it) with a
    mocked run_cmd_func, matching HookGenerateSslTests'/HookClearPycacheTests'
    own boundary, and assert the real, observable effects of the hooks it
    dispatches to -- proving the dispatch itself works, not just the hooks
    in isolation (already covered above)."""

    def test_prod_environment_actually_generates_ssl_certs_and_clears_pycache(self):
        ssl_dir = os.path.join(self.tmp, "opt/hams/nginx/ssl")
        pycache_dir = os.path.join(self.tmp, "opt/hams/pycache")
        os.makedirs(ssl_dir)
        os.makedirs(pycache_dir)
        with open(os.path.join(pycache_dir, "stale.pyc"), "w") as f:
            f.write("x")

        fullchain = os.path.join(ssl_dir, "fullchain.pem")

        # **kwargs: a real run_cmd_func accepts stdin=... too (hook_create_
        # pdns_sqlite_schema's own real invocation passes it) -- since the
        # /var/lib/powerdns MANIFEST["directories"] entry (moved there from
        # "static_files", 2026-09-23 -- see that entry's own comment) now
        # correctly reaches execute_hooks() too, this fake needs to accept
        # the same call shape a real one would.
        def fake_run_cmd(cmd, **kwargs):
            if cmd[:1] == ["openssl"]:
                with open(fullchain, "w") as f:
                    f.write("cert")
                with open(os.path.join(ssl_dir, "privkey.pem"), "w") as f:
                    f.write("key")

        mock_run = MagicMock(side_effect=fake_run_cmd)

        infra.execute_hooks("prod", mock_run, {"DOMAIN": "hams.com"}, dest_dir=self.tmp)

        # hook_generate_ssl really ran, against the real, correctly
        # dest_dir-joined MANIFEST directory path.
        openssl_calls = [c for c in mock_run.call_args_list if c.args[0][:1] == ["openssl"]]
        self.assertEqual(len(openssl_calls), 1)
        self.assertTrue(os.path.exists(os.path.join(ssl_dir, "fullchain.pem")))

        # hook_clear_pycache really ran too.
        self.assertEqual(os.listdir(pycache_dir), [])

        # hook_create_pdns_sqlite_schema now really runs too, since its own
        # MANIFEST entry moved from "static_files" (which execute_hooks()
        # never iterated at all) to "directories" (which it does) -- the
        # real gap this whole move exists to close (see that entry's own
        # comment: "nothing in this codebase ever created pdns.sqlite3").
        sqlite_calls = [c for c in mock_run.call_args_list if c.args[0][:1] == ["sqlite3"]]
        # Two databases: the main one, and callbook.sqlite3 (the second backend of the one
        # PowerDNS that owns port 53, which needs its tables before it starts).
        self.assertEqual(len(sqlite_calls), 2)
        self.assertEqual(
            sorted(c.args[0][1] for c in sqlite_calls),
            sorted(os.path.join(self.tmp, "var/lib/powerdns", n) for n in ("pdns.sqlite3", "callbook/callbook.sqlite3")),
        )
        for recorded in sqlite_calls:
            self.assertIn("stdin", recorded.kwargs)

    def test_an_environment_with_no_hooked_directories_runs_no_hooks(self):
        mock_run = MagicMock()
        infra.execute_hooks("nonexistent_env", mock_run, {}, dest_dir=self.tmp)
        mock_run.assert_not_called()


class KopiaReleaseArchTests(_SafePatchTestCase):
    def test_maps_known_debian_architectures_to_kopias_own_asset_names(self):
        self.assertEqual(infra._kopia_release_arch({"DEB_TARGET_ARCH_CPU": "amd64"}), "x64")
        self.assertEqual(infra._kopia_release_arch({"DEB_TARGET_ARCH_CPU": "arm64"}), "arm64")
        self.assertEqual(infra._kopia_release_arch({"DEB_TARGET_ARCH_CPU": "armhf"}), "arm")

    def test_raises_rather_than_guessing_for_an_unknown_architecture(self):
        # Real bug this whole function exists to close: silently falling back to
        # "x64" (or any other guess) for an architecture kopia doesn't publish a
        # release for would just reproduce the original wrong-binary bug under a
        # different name. Fail loudly instead.
        with self.assertRaises(RuntimeError):
            infra._kopia_release_arch({"DEB_TARGET_ARCH_CPU": "riscv64"})

    def test_resolves_deb_target_arch_cpu_itself_when_not_already_set(self):
        env_vars = {}
        mock_run = self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=0, stdout="arm64\n"),
        )
        result = infra._kopia_release_arch(env_vars)
        mock_run.assert_called_once_with(
            ["dpkg-architecture", "-q", "DEB_TARGET_ARCH_CPU"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result, "arm64")
        self.assertEqual(env_vars["DEB_TARGET_ARCH_CPU"], "arm64")


class HookDaemonsPermsTests(_TmpDirTestCase):
    def test_chowns_and_chmods_when_the_target_exists(self):
        target = os.path.join(self.tmp, "daemons")
        os.makedirs(target)
        mock_run = MagicMock()
        infra.hook_daemons_perms({}, "", target, mock_run)
        self.assertEqual(mock_run.call_count, 2)
        # Tests [@ANCHOR: infrastructure:hook_daemons_perms]
        # Only root-owned entries change owner, so odoo-owned daemon paths keep their owner.
        self.assertEqual(
            mock_run.call_args_list[0][0][0],
            ["find", "-P", target, "-user", "root", "-exec", "chown", "-h", "hams_com:hams_com", "{}", "+"],
        )
        self.assertEqual(mock_run.call_args_list[1][0][0], ["chmod", "-R", "a+rX", target])

    def test_the_find_selector_leaves_non_root_entries_alone(self):
        # Run the real find (with `-print` in place of the chown) over a tree holding a file owned
        # by this non-root test user: it must not be selected.
        target = os.path.join(self.tmp, "daemons")
        os.makedirs(target)
        mine = os.path.join(target, "owned_by_someone_else.py")
        open(mine, "w").close()
        commands = []
        infra.hook_daemons_perms({}, "", target, commands.append)
        find_cmd = commands[0]
        selector = find_cmd[: find_cmd.index("-exec")] + ["-print"]
        out = subprocess.run(selector, capture_output=True, text=True, check=True).stdout.split()
        if os.geteuid() != 0:
            self.assertNotIn(mine, out)
        self.assertNotIn("-R", find_cmd)

    def test_does_nothing_when_the_target_does_not_exist(self):
        mock_run = MagicMock()
        infra.hook_daemons_perms({}, "", os.path.join(self.tmp, "nope"), mock_run)
        mock_run.assert_not_called()


class ServiceStartCommandTests(unittest.TestCase):
    """_service_start_command() is the one piece of run_post_provision_
    smoketest()'s own logic worth testing in isolation (see that function's
    own module-level NON_BLOCKING_START_SERVICES comment for the real
    production incident it addresses) -- pure, no subprocess/host
    interaction, matching this file's own established reasoning for why the
    smoketest function itself isn't attempted here."""

    def test_callbook_geo_enrich_gets_no_block(self):
        self.assertEqual(
            infra._service_start_command("callbook.geo.enrich.service"),
            ["systemctl", "start", "--no-block", "callbook.geo.enrich.service"],
        )

    def test_an_ordinary_service_stays_blocking(self):
        # fcc.uls.sync.service and hamcall.idx.sync.service are the two other
        # real one-shot sync services in the same smoketest loop -- both fail
        # or finish in seconds (confirmed from the real 2026-09-24 incident
        # log), so they must NOT pick up --no-block just because they sit next
        # to callbook.geo.enrich.service in the same MANIFEST/loop.
        for svc in ("fcc.uls.sync.service", "hamcall.idx.sync.service", "odoo", "postgresql"):
            with self.subTest(svc=svc):
                self.assertEqual(
                    infra._service_start_command(svc),
                    ["systemctl", "start", svc],
                )

    def test_non_blocking_start_services_contains_exactly_callbook_geo_enrich(self):
        # Guards against someone widening the exception set casually --
        # today it should be exactly this one service, not a growing list.
        self.assertEqual(
            infra.NON_BLOCKING_START_SERVICES, {"callbook.geo.enrich.service"}
        )


class GenerateSecurePasswordTests(unittest.TestCase):
    def test_default_length_is_32_characters(self):
        self.assertEqual(len(infra.generate_secure_password()), 32)

    def test_a_custom_length_is_honored(self):
        self.assertEqual(len(infra.generate_secure_password(16)), 16)

    def test_two_calls_produce_different_passwords(self):
        # Not a cryptographic proof, just confirms this isn't a fixed
        # constant or a deterministic-seed bug.
        self.assertNotEqual(infra.generate_secure_password(), infra.generate_secure_password())

    def test_only_uses_letters_and_digits(self):
        pw = infra.generate_secure_password(200)
        allowed = set(infra.string.ascii_letters + infra.string.digits)
        self.assertTrue(set(pw) <= allowed)


class GetMountPathsTests(unittest.TestCase):
    def test_filters_by_environment_and_runtime_mount_type(self):
        fake_manifest = {
            "directories": [
                {"path": "/a", "environments": ["prod"], "runtime_mount": "bind"},
                {"path": "/b", "environments": ["prod", "test"], "runtime_mount": "bind"},
                {"path": "/c", "environments": ["prod"], "runtime_mount": "tmpfs"},
                {"path": "/d", "environments": ["test"], "runtime_mount": "bind"},
            ]
        }
        with patch.dict(infra.MANIFEST, fake_manifest, clear=True):
            self.assertEqual(sorted(infra.get_mount_paths("prod", "bind")), ["/a", "/b"])
            self.assertEqual(infra.get_mount_paths("test", "bind"), ["/b", "/d"])
            self.assertEqual(infra.get_mount_paths("prod", "tmpfs"), ["/c"])
            self.assertEqual(infra.get_mount_paths("test", "tmpfs"), [])


def _mode_at_first_write(tmp, target_path, real_open, action):
    """
    Runs `action()` (expected to os.open() + write to target_path, which
    must already exist on disk) and returns the file's permission bits at
    the exact moment the first write-mode `open(fd, ...)` call is made on
    it -- i.e. whether the file was already hardened to its final mode
    *before* any content was written, or only after
    (`apply_permissions()`/a trailing chmod runs later).
    """
    captured = {}

    def spying_open(fd_or_path, *a, **kw):
        f = real_open(fd_or_path, *a, **kw)
        if isinstance(fd_or_path, int) and "mode" not in captured:
            captured["mode"] = os.stat(target_path).st_mode & 0o777
        return f

    with patch("builtins.open", side_effect=spying_open):
        action()
    return captured["mode"]


class WriteEnvFilesTests(_TmpDirTestCase):
    def test_creates_new_files_at_mode_400(self):
        infra.write_env_files(self.tmp, {"DB_NAME": "hams_test"}, MagicMock())
        path = os.path.join(self.tmp, "db.env")
        self.assertTrue(os.path.exists(path))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o400)

    def test_a_pre_existing_looser_permission_file_is_hardened_before_any_content_is_written(self):
        # Regression test for a real credential-handling gap: os.open()'s
        # own `mode` argument is silently ignored by the kernel when the
        # target file already exists, so re-provisioning over a legacy/
        # loosely-permissioned db.env used to write fresh secret content
        # (DB_PASS, ODOO_ADMIN_PASSWORD, CLOUDFLARE_API_TOKEN, ...) into a
        # file still world/group-readable for the entire duration of the
        # write, only tightened by the trailing apply_permissions() call
        # *after* the secret was already on disk at the old permissions.
        filepath = os.path.join(self.tmp, "db.env")
        with open(filepath, "w") as f:
            f.write("DB_NAME=old\n")
        os.chmod(filepath, 0o644)
        self.assertEqual(os.stat(filepath).st_mode & 0o777, 0o644)

        mode_during_write = _mode_at_first_write(
            self.tmp,
            filepath,
            _REAL_OPEN,
            lambda: infra.write_env_files(
                self.tmp, {"DB_NAME": "hams_test", "POSTGRES_PASSWORD": "s3cr3t"}, MagicMock()
            ),
        )

        self.assertEqual(
            mode_during_write,
            0o400,
            "db.env must already be hardened to 0o400 by the time secret "
            "content is written, not left at its old, looser permissions "
            "until a trailing chmod runs after the write",
        )
        # And the final state is still correct too.
        self.assertEqual(os.stat(filepath).st_mode & 0o777, 0o400)
        with open(filepath) as f:
            self.assertIn("POSTGRES_PASSWORD=s3cr3t", f.read())

    def test_only_writes_keys_present_in_env_vars(self):
        infra.write_env_files(self.tmp, {"DB_NAME": "hams_test"}, MagicMock())
        with open(os.path.join(self.tmp, "db.env")) as f:
            content = f.read()
        self.assertIn("DB_NAME=hams_test", content)
        self.assertNotIn("DB_PASS=", content)


class UnchangeableKeyTests(_TmpDirTestCase):
    """Bruce, 2026-11-09: provisioning never replaces HAMS_CRYPTO_KEY or another key that backups depend on.
    Tests [@ANCHOR: infrastructure:_refuse_to_change_unchangeable_keys]"""

    def write_core(self, text):
        path = os.path.join(self.tmp, "core.env")
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o600)
        return path

    def test_a_different_crypto_key_is_refused_and_the_file_is_left_alone(self):
        path = self.write_core("HAMS_CRYPTO_KEY=old\nDOMAIN=a.example\n")
        with self.assertRaisesRegex(RuntimeError, "Refusing to change HAMS_CRYPTO_KEY"):
            infra.write_env_files(self.tmp, {"HAMS_CRYPTO_KEY": "new", "DOMAIN": "a.example"}, MagicMock())
        with open(path) as f:
            self.assertEqual(f.read(), "HAMS_CRYPTO_KEY=old\nDOMAIN=a.example\n")

    def test_dropping_the_key_is_refused(self):
        path = self.write_core("HAMS_CRYPTO_KEY=old\n")
        with self.assertRaisesRegex(RuntimeError, "Refusing to drop HAMS_CRYPTO_KEY"):
            infra.write_env_files(self.tmp, {"DOMAIN": "a.example"}, MagicMock())
        with open(path) as f:
            self.assertEqual(f.read(), "HAMS_CRYPTO_KEY=old\n")

    def test_the_same_value_new_keys_and_a_missing_file_are_fine(self):
        self.write_core("HAMS_CRYPTO_KEY=same\n")
        infra.write_env_files(self.tmp, {"HAMS_CRYPTO_KEY": "same", "DOMAIN": "b.example"}, MagicMock())
        with open(os.path.join(self.tmp, "core.env")) as f:
            self.assertIn("HAMS_CRYPTO_KEY=same", f.read())
        other = os.path.join(self.tmp, "fresh")
        infra.write_env_files(other, {"HAMS_CRYPTO_KEY": "brand-new"}, MagicMock())
        with open(os.path.join(other, "core.env")) as f:
            self.assertIn("HAMS_CRYPTO_KEY=brand-new", f.read())

    def test_other_variables_may_change_and_every_protected_name_is_covered(self):
        self.write_core("DOMAIN=old.example\n")
        infra.write_env_files(self.tmp, {"DOMAIN": "new.example"}, MagicMock())
        for name in ("HAMS_CRYPTO_KEY", "ODOO_BACKUP_CRYPTO_KEY", "KOPIA_PASSWORD", "PGBACKREST_REPO2_CIPHER_PASS", "PGBACKREST_REPO3_CIPHER_TYPE"):
            path = os.path.join(self.tmp, "x.env")
            with open(path, "w") as f:
                f.write(f"{name}=old\n")
            with self.assertRaises(RuntimeError, msg=name):
                infra._refuse_to_change_unchangeable_keys(path, f"{name}=new\n")
        infra._refuse_to_change_unchangeable_keys(os.path.join(self.tmp, "absent.env"), "HAMS_CRYPTO_KEY=x\n")

    def test_the_mode_switch_override_does_not_lift_the_refusal(self):
        self.write_core("HAMS_CRYPTO_KEY=old\nHAMS_PROVISION_MODE=prod\n")
        with patch.dict(os.environ, {"HAMS_ALLOW_PROVISION_MODE_SWITCH": "1"}):
            with self.assertRaises(RuntimeError):
                infra.write_env_files(self.tmp, {"HAMS_CRYPTO_KEY": "fresh", "HAMS_PROVISION_MODE": "test"}, MagicMock())


class ProvisionStaticFilesPermissionTests(_TmpDirTestCase):
    def test_a_pre_existing_looser_permission_file_is_hardened_before_content_is_written(self):
        fake_manifest = {
            "static_files": [
                {
                    "path": os.path.join(self.tmp, "secret.conf"),
                    "content": "top-secret-value\n",
                    "owner": None,
                    "mode": "600",
                    "environments": ["prod"],
                }
            ]
        }
        target = os.path.join(self.tmp, "secret.conf")
        with open(target, "w") as f:
            f.write("old\n")
        os.chmod(target, 0o644)

        with patch.dict(infra.MANIFEST, fake_manifest, clear=True):
            mode_during_write = _mode_at_first_write(
                self.tmp,
                target,
                _REAL_OPEN,
                lambda: infra.provision_static_files(MagicMock(), {}, environment="prod"),
            )

        self.assertEqual(mode_during_write, 0o600)
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)

    def test_provision_static_files_raises_loudly_on_an_unresolved_placeholder(self):
        # Companion to FormatEnvTests.test_a_missing_variable_now_raises_instead_of_silently_degrading:
        # confirms the fix actually surfaces end-to-end through provision_static_files(),
        # not just in format_env() in isolation -- a manifest entry referencing a variable
        # missing from env_vars (a typo, or a var some pre-population step failed to set)
        # must fail the provisioning run rather than write a file to disk with a literal,
        # unresolved "{VAR}" in it while reporting success.
        fake_manifest = {
            "static_files": [
                {
                    "path": os.path.join(self.tmp, "broken.conf"),
                    "content": "key={TYPOED_VAR_NAME}\n",
                    "owner": None,
                    "mode": "600",
                    "environments": ["prod"],
                }
            ]
        }
        with patch.dict(infra.MANIFEST, fake_manifest, clear=True):
            with self.assertRaises(KeyError):
                infra.provision_static_files(MagicMock(), {}, environment="prod")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "broken.conf")))


class UnitEnvironmentFilesExistTests(unittest.TestCase):
    """Every EnvironmentFile= of every MANIFEST unit names a file this project creates, so a unit cannot load a file
    nothing writes (the failure is silent for a "-" file, and a startup failure for the others)."""

    # Written by a provisioning hook at run time and not in env_groups or static_files.
    # Operator-supplied or written by a provisioning hook / the signer setup; listed so a NEW unreferenced file fails here.
    HOOK_WRITTEN = {
        "/opt/hams/etc/aws.env",
        "/opt/hams/etc/ticket_triage.env",
        "/opt/hams/etc/site_monitor.env",
        "/opt/hams/etc/relay_signer/signer.env",
        "/opt/hams/etc/relay_ca/signer.env",
        "/opt/hams/etc/identity_ca/signer.env",
        "/etc/hams-llm/server.env",
    }
    # Per-service login files minted by the Daemon Key Manager / provisioning hooks, not by static MANIFEST entries.
    KEY_DIR = "/opt/hams/etc/keys/"

    def test_every_environment_file_is_created_by_the_manifest(self):
        written = {"/opt/hams/etc/" + name for name in infra.MANIFEST["env_groups"]}
        written |= {entry["path"] for entry in infra.MANIFEST["static_files"]}
        missing = []
        for entry in infra.MANIFEST["static_files"]:
            if not entry["path"].endswith((".service", ".timer")):
                continue
            for line in (entry.get("content") or "").splitlines():
                if line.startswith("EnvironmentFile="):
                    for path in line.split("=", 1)[1].split():
                        path = path.lstrip("-")
                        if path.startswith(self.KEY_DIR):
                            continue
                        if path not in written and path not in self.HOOK_WRITTEN:
                            missing.append((os.path.basename(entry["path"]), path))
        self.assertEqual(missing, [])


class ProvisionSystemdOverrideTests(_TmpDirTestCase):
    def setUp(self):
        super().setUp()
        self.override_dir = os.path.join(self.tmp, "etc/systemd/system/odoo.service.d")

    def test_a_pre_existing_looser_permission_override_file_is_hardened_before_content_is_written(self):
        os.makedirs(self.override_dir, exist_ok=True)
        override_file = os.path.join(self.override_dir, "override.conf")
        with open(override_file, "w") as f:
            f.write("old\n")
        os.chmod(override_file, 0o666)

        mode_during_write = _mode_at_first_write(
            self.tmp,
            override_file,
            _REAL_OPEN,
            lambda: infra.provision_systemd_override(MagicMock(), {}, environment="prod", dest_dir=self.tmp),
        )

        self.assertEqual(mode_during_write, 0o644)
        self.assertEqual(os.stat(override_file).st_mode & 0o777, 0o644)

    def test_pdns_override_writes_to_its_own_unit_dir_with_cleared_execstart(self):
        # Generalized 2026-09-22 to also cover pdns.service (see
        # systemd_pdns_override's own comment) -- this pins that the
        # manifest_key/unit_name parameters actually route to a distinct
        # file, and that ExecStart's two-item list produces the
        # clear-then-set idiom systemd requires to override rather than
        # append to a packaged unit's own ExecStart=.
        infra.provision_systemd_override(
            MagicMock(),
            {},
            environment="prod",
            dest_dir=self.tmp,
            manifest_key="systemd_pdns_override",
            unit_name="pdns",
        )
        override_file = os.path.join(
            self.tmp, "etc/systemd/system/pdns.service.d/override.conf"
        )
        self.assertTrue(os.path.exists(override_file))
        with open(override_file) as f:
            content = f.read()
        lines = content.splitlines()
        self.assertIn("[Service]", lines)
        execstart_lines = [ln for ln in lines if ln.startswith("ExecStart=")]
        self.assertEqual(execstart_lines[0], "ExecStart=")
        self.assertIn("--config-name=gsqlite3", execstart_lines[1])
        # The odoo override must be untouched by this call.
        self.assertFalse(
            os.path.exists(
                os.path.join(self.tmp, "etc/systemd/system/odoo.service.d/override.conf")
            )
        )

    def test_the_odoo_override_creates_the_socket_directory_and_joins_the_socket_group(self):
        # hams_rpc_guard's Unix socket: /run/odoo must be 0755 (0750 locks the hamsd daemon users out of it) and the unit
        # needs the group the socket is given to (hams_open #1880, the rehearsal in HAMS1_RPC_GUARD_REPORT_MODE_2026-11-12).
        infra.provision_systemd_override(MagicMock(), {}, environment="prod", dest_dir=self.tmp)
        with open(os.path.join(self.override_dir, "override.conf")) as f:
            lines = f.read().splitlines()
        for line in ("RuntimeDirectory=odoo", "RuntimeDirectoryMode=0755", "SupplementaryGroups=hamsd"):
            self.assertEqual(lines.count(line), 1, line)

    def test_the_socket_group_is_created_before_the_unit_that_names_it_and_only_when_missing(self):
        run_cmd = MagicMock()
        self.safe_patch_object(infra.grp, "getgrnam", side_effect=KeyError("hamsd"))
        self.safe_patch_object(infra, "provision_systemd_override")
        infra.provision_odoo_systemd_override(run_cmd, {}, False)
        run_cmd.assert_called_once_with(["groupadd", "--system", "hamsd"])
        run_cmd.reset_mock()
        self.safe_patch_object(infra.grp, "getgrnam", return_value=MagicMock())
        infra.provision_odoo_systemd_override(run_cmd, {}, False)
        run_cmd.assert_not_called()

    def test_the_odoo_override_may_write_the_relay_files_directory(self):
        # Odoo deletes a pruned or refused release file in /var/lib/hams/relay_files (ham_relay_bridge/relay_files.py); under
        # ProtectSystem=strict that fails with EROFS unless the directory is in ReadWritePaths. "-": the directory is created
        # by hand once, so the unit must still start before it exists.
        infra.provision_systemd_override(MagicMock(), {}, environment="prod", dest_dir=self.tmp)
        with open(os.path.join(self.override_dir, "override.conf")) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines.count("ReadWritePaths=-/var/lib/hams/relay_files"), 1)

    def test_the_odoo_override_carries_the_kernel_and_syscall_sandbox(self):
        # docs/explain/security.md gap G13: odoo.service had only ProtectSystem/PrivateTmp/PrivateDevices/NoNewPrivileges.
        # @resources stays allowed because Odoo workers call setrlimit (limit_memory_hard).
        infra.provision_systemd_override(MagicMock(), {}, environment="prod", dest_dir=self.tmp)
        with open(os.path.join(self.override_dir, "override.conf")) as f:
            lines = f.read().splitlines()
        for line in ("ProtectHome=true", "ProtectKernelTunables=true", "ProtectKernelModules=true",
                     "ProtectControlGroups=true", "RestrictNamespaces=true", "LockPersonality=true",
                     "RestrictRealtime=true", "NoNewPrivileges=true", "SystemCallFilter=@system-service",
                     "SystemCallFilter=~@privileged"):
            self.assertEqual(lines.count(line), 1, line)

    def test_odoo_override_restarts_on_failure(self):
        # Real incident, 2026-10-01: odoo.service had no Restart= at all, so a
        # transient PostgreSQL restart (check_registries()'s own pre-fork
        # health check opening a cursor mid-restart, with no retry) crashed
        # the whole server process -- and systemd just left it "failed"
        # rather than bringing it back, a real site outage twice in one
        # night until someone noticed and ran `systemctl start odoo` by
        # hand. See this file's own comment at the manifest entry.
        infra.provision_systemd_override(MagicMock(), {}, environment="prod", dest_dir=self.tmp)
        override_file = os.path.join(self.override_dir, "override.conf")
        with open(override_file) as f:
            lines = f.read().splitlines()
        self.assertIn("Restart=on-failure", lines)
        self.assertIn("RestartSec=5", lines)

    # Bruce, 2026-12-21: Odoo's own fetchers stay unsigned; only the standalone daemons sign, so odoo.service has no key.

    def _override_lines(self, environment):
        infra.provision_systemd_override(MagicMock(), {}, environment=environment, dest_dir=self.tmp)
        with open(os.path.join(self.override_dir, "override.conf")) as f:
            return f.read().splitlines()

    def _provision_like_provision_environment(self, is_test):
        infra.provision_odoo_systemd_override(MagicMock(), {}, is_test, dest_dir=self.tmp)
        with open(os.path.join(self.override_dir, "override.conf")) as f:
            return f.read().splitlines()

    def test_the_old_prod_then_test_sequence_dropped_the_key_lines_hams_shared_233(self):
        # Reproduces the order bug: both calls write the same drop-in, so the one made last wins.
        infra.provision_systemd_override(MagicMock(), {}, environment="prod", dest_dir=self.tmp)
        infra.provision_systemd_override(MagicMock(), {}, environment="test", dest_dir=self.tmp)
        with open(os.path.join(self.override_dir, "override.conf")) as f:
            self.assertNotIn("web_bot_auth", f.read())

    def test_neither_a_production_nor_a_test_run_gives_odoo_a_web_bot_auth_key(self):
        for is_test in (False, True):
            lines = self._provision_like_provision_environment(is_test=is_test)
            self.assertFalse([ln for ln in lines if "web_bot_auth" in ln.lower()], lines)

    def test_provision_environment_writes_the_odoo_override_exactly_once(self):
        import inspect
        source = inspect.getsource(infra.provision_environment)
        self.assertEqual(source.count("provision_odoo_systemd_override("), 1)
        self.assertNotRegex(source, r'provision_systemd_override\(\s*run_cmd_func,\s*env_vars,\s*environment="(prod|test)"\s*\)')

    def test_the_production_odoo_override_keeps_the_env_validator_and_has_no_web_bot_auth_key(self):
        lines = self._override_lines("prod")
        self.assertFalse([ln for ln in lines if "web_bot_auth" in ln.lower()], lines)
        pre = [ln for ln in lines if ln.startswith("ExecStartPre=")]
        self.assertTrue(pre[0].startswith("ExecStartPre=+") and "env_validator.py" in pre[0], pre)
        self.assertIn("Environment=ODOO_RC=/etc/odoo/odoo.conf", lines)

    def test_a_test_host_odoo_override_has_no_web_bot_auth_key(self):
        lines = self._override_lines("test")
        self.assertFalse([ln for ln in lines if "WEB_BOT_AUTH" in ln or "web_bot_auth" in ln], lines)


class ProvisionModeEnvFileTests(_TmpDirTestCase):
    """load_and_prompt_env() must not carry saved *.env values across test-mode and production
    provisioning (the test-mode env directory leak). Real files in a temporary
    directory stand in for /opt/hams/etc: glob is pointed at them, so the reader, the setdefault
    ordering and the mode marker all run for real."""

    def setUp(self):
        super().setUp()
        self.safe_patch("infrastructure.os.path.exists", return_value=True)
        real_glob = infra.glob.glob
        self.safe_patch(
            "infrastructure.glob.glob",
            side_effect=lambda pattern: real_glob(os.path.join(self.tmp, "*.env")),
        )
        os.environ.pop("HAMS_ALLOW_PROVISION_MODE_SWITCH", None)

    def _write(self, name, text):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(text)

    def _prod_files(self):
        self._write("db.env", "DB_NAME=hams_prod\nDB_PASS=prod-generated-secret\nDB_HOST=prod-db\n")
        self._write("core.env", "DOMAIN=hams.com\nHAMS_PROVISION_MODE=prod\n")

    def test_a_test_run_refuses_env_files_saved_by_production(self):
        # Tests [@ANCHOR: infrastructure:_refuse_env_files_from_other_provision_mode]
        self._prod_files()
        with self.assertRaisesRegex(RuntimeError, "HAMS_ALLOW_PROVISION_MODE_SWITCH"):
            infra.load_and_prompt_env({}, is_test=True)

    def test_an_explicit_switch_to_test_uses_test_defaults_not_production_values(self):
        self._prod_files()
        env_vars = {}
        with patch.dict(os.environ, {"HAMS_ALLOW_PROVISION_MODE_SWITCH": "1"}):
            infra.load_and_prompt_env(env_vars, is_test=True)
        self.assertEqual(env_vars["DB_NAME"], "hams_test")
        self.assertEqual(env_vars["DB_PASS"], "odoo")
        self.assertEqual(env_vars["DB_HOST"], "postgres")
        self.assertNotEqual(env_vars["DOMAIN"], "hams.com")
        self.assertEqual(env_vars["HAMS_PROVISION_MODE"], "test")

    def test_a_production_run_refuses_env_files_saved_by_a_test_run(self):
        self._write("db.env", "DB_NAME=hams_test\nDB_PASS=odoo\n")
        self._write("odoo.env", "ODOO_ADMIN_PASSWORD=admin\n")
        self._write("core.env", "DOMAIN=test.invalid\nHAMS_PROVISION_MODE=test\n")
        with self.assertRaisesRegex(RuntimeError, "'test' mode"):
            infra.load_and_prompt_env({"DOMAIN": "hams.com"}, is_test=False)

        env_vars = {"DOMAIN": "hams.com"}
        with patch.dict(os.environ, {"HAMS_ALLOW_PROVISION_MODE_SWITCH": "1"}):
            infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["DB_NAME"], "hams_prod")
        self.assertNotIn("DB_PASS", env_vars, "production has no database password: the odoo role is peer-only")
        self.assertNotEqual(env_vars["ODOO_ADMIN_PASSWORD"], "admin")
        self.assertEqual(env_vars["HAMS_PROVISION_MODE"], "prod")

    def test_same_mode_reprovisioning_keeps_saved_values(self):
        self._prod_files()
        env_vars = {}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["DB_PASS"], "prod-generated-secret")
        self.assertEqual(env_vars["DOMAIN"], "hams.com")
        self.assertEqual(env_vars["HAMS_PROVISION_MODE"], "prod")

    def test_files_from_before_the_marker_existed_are_still_read(self):
        self._write("db.env", "DB_NAME=legacy_db\n")
        env_vars = {}
        infra.load_and_prompt_env(env_vars, is_test=True)
        self.assertEqual(env_vars["DB_NAME"], "legacy_db")
        self.assertEqual(env_vars["HAMS_PROVISION_MODE"], "test")

    def test_the_mode_is_persisted_to_core_env(self):
        env_vars = {}
        infra.load_and_prompt_env(env_vars, is_test=True)
        out = os.path.join(self.tmp, "written")
        self.safe_patch("infrastructure.apply_permissions")
        infra.write_env_files(out, env_vars, MagicMock())
        with open(os.path.join(out, "core.env")) as f:
            self.assertIn("HAMS_PROVISION_MODE=test\n", f.read())


class LoadAndPromptEnvTests(_SafePatchTestCase):
    """load_and_prompt_env() no longer prompts interactively -- these confirm
    the replacement non-interactive contract: DOMAIN has no safe default and
    must fail fast rather than silently guess or block on stdin; every other
    previously-prompted value falls back to its old default unattended;
    ODOO_ADMIN_PASSWORD is generated like the other secrets, not left for a
    human to type in. Patches os.path.exists to False so these never touch
    the real box's /opt/hams/etc."""

    def setUp(self):
        super().setUp()
        self.safe_patch("infrastructure.os.path.exists", return_value=False)

    def test_raises_when_domain_is_missing(self):
        with self.assertRaisesRegex(RuntimeError, "DOMAIN"):
            infra.load_and_prompt_env({}, is_test=False)

    def test_does_not_raise_when_domain_is_supplied(self):
        env_vars = {"DOMAIN": "hams.com"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["DOMAIN"], "hams.com")

    def test_test_mode_never_raises_even_without_domain(self):
        env_vars = {}
        infra.load_and_prompt_env(env_vars, is_test=True)
        self.assertEqual(env_vars["DOMAIN"], "localhost")

    def test_pdns_catalog_and_parent_zone_survive_and_are_production_only(self):
        # Tests [@ANCHOR: infrastructure:set_pdns_zone_defaults]
        # pdns_sync reads both; without them new zones are Native with no catalog and the
        # secondary never gets them (incident 2026-11-21). write_env_files rewrites pdns.env
        # from env_groups only, so unlisted lines were dropped on re-provision.
        for key in ("PDNS_CATALOG_ZONE", "PDNS_PARENT_ZONE"):
            self.assertIn(key, infra.MANIFEST["env_groups"]["pdns.env"])
        env_vars = {"DOMAIN": "hams.com"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["PDNS_CATALOG_ZONE"], "catalog.hams.com")
        self.assertEqual(env_vars["PDNS_PARENT_ZONE"], "hams.com")
        test_vars = {}
        infra.load_and_prompt_env(test_vars, is_test=True)
        self.assertNotIn("PDNS_CATALOG_ZONE", test_vars)
        self.assertNotIn("PDNS_PARENT_ZONE", test_vars)
        kept = {"DOMAIN": "hams.com", "PDNS_CATALOG_ZONE": "c.example"}
        infra.load_and_prompt_env(kept, is_test=False)
        self.assertEqual(kept["PDNS_CATALOG_ZONE"], "c.example")

    def test_pdns_zone_defaults_derive_from_domain(self):
        # [@ANCHOR: infrastructure:test_pdns_zone_defaults]
        # Tests [@ANCHOR: infrastructure:set_pdns_zone_defaults]
        # pdns_sync names these in every zone it creates; Cloudflare
        # delegates u.<DOMAIN> to ns1/ns2.<DOMAIN> (hams_com, 2026-10-03).
        env_vars = {"DOMAIN": "hams.com"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(
            env_vars["PDNS_ZONE_NAMESERVERS"], "ns1.hams.com,ns2.hams.com"
        )
        self.assertEqual(env_vars["PDNS_PERSONAL_PARENT_ZONE"], "u.hams.com")
        self.assertIn(
            "PDNS_ZONE_NAMESERVERS", infra.MANIFEST["env_groups"]["pdns.env"]
        )
        self.assertIn(
            "PDNS_PERSONAL_PARENT_ZONE",
            infra.MANIFEST["env_groups"]["pdns.env"],
        )

        test_vars = {}
        infra.load_and_prompt_env(test_vars, is_test=True)
        self.assertEqual(test_vars["PDNS_PERSONAL_PARENT_ZONE"], "u.localhost")

        kept = {"DOMAIN": "hams.com", "PDNS_ZONE_NAMESERVERS": "a.example."}
        infra.load_and_prompt_env(kept, is_test=False)
        self.assertEqual(kept["PDNS_ZONE_NAMESERVERS"], "a.example.")

    def test_generates_odoo_admin_password_when_missing(self):
        env_vars = {"DOMAIN": "hams.com"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(len(env_vars["ODOO_ADMIN_PASSWORD"]), 32)

    def test_preserves_a_supplied_odoo_admin_password(self):
        env_vars = {"DOMAIN": "hams.com", "ODOO_ADMIN_PASSWORD": "already-set"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["ODOO_ADMIN_PASSWORD"], "already-set")

    def test_previously_prompted_values_fall_back_to_their_old_defaults(self):
        env_vars = {"DOMAIN": "hams.com"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        # Bruce, 2026-09-22: hams.com sends outbound mail through Amazon SES, not
        # Mailgun -- the old smtp.mailgun.org default was stale from an earlier
        # provider and never actually configured deliberately. SES's SMTP endpoint
        # is region-specific; AWS_REGION defaults to us-east-1 to match
        # daemons/ses_inbound_mail_ingest's own default for the same account.
        self.assertEqual(env_vars["AWS_REGION"], "us-east-1")
        self.assertEqual(env_vars["SMTP_HOST"], "email-smtp.us-east-1.amazonaws.com")
        self.assertEqual(env_vars["SMTP_PORT"], "587")
        # SES authenticates with an IAM access key id (as SMTP_USER), not an email
        # address -- "none" fails closed exactly as it did for the old default.
        self.assertEqual(env_vars["SMTP_USER"], "none")
        self.assertEqual(env_vars["SMTP_PASS"], "none")
        self.assertEqual(env_vars["GEMINI_API_KEY"], "none")
        self.assertEqual(env_vars["GEMINI_MODEL"], "gemini-2.5-pro")
        self.assertEqual(env_vars["CLOUDFLARE_API_TOKEN"], "none")
        self.assertEqual(env_vars["CLOUDFLARE_ZONE_ID"], "none")
        self.assertEqual(env_vars["CLOUDFLARE_TUNNEL_TOKEN"], "none")

    def test_cloudflare_zone_id_derivation_failure_is_logged_and_falls_back_to_none(self):
        # Regression test for the narrow catch-all-exception fix: a real API
        # token is supplied (so the urllib.request.urlopen() branch actually
        # runs) and urlopen is mocked to raise, simulating a real-world
        # failure mode (DNS/network error, HTTP error, malformed JSON, etc).
        # This must not crash load_and_prompt_env -- Zone ID derivation is
        # best-effort -- but the failure must now be both printed (existing
        # behavior) and logged via _logger.warning (added so the
        # `# audit-ignore-catch-all` handler satisfies check_burn_list.py's
        # own "must log or re-raise" requirement instead of silently
        # swallowing the traceback).
        env_vars = {"DOMAIN": "hams.com", "CLOUDFLARE_API_TOKEN": "a-real-token"}
        with patch(
            "urllib.request.OpenerDirector.open",
            side_effect=OSError("simulated network failure"),
        ), self.assertLogs("infrastructure", level="WARNING") as log_ctx:
            infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["CLOUDFLARE_ZONE_ID"], "none")
        self.assertTrue(
            any("Failed to fetch Cloudflare Zone ID" in msg for msg in log_ctx.output)
        )

    def test_the_zone_id_lookup_does_not_follow_a_redirect_with_the_bearer_token(self):
        # The request carries `Authorization: Bearer ...`; urllib would copy it to whatever host a 3xx names.
        self.assertIsNone(infra._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.example/"))

    def test_never_reads_stdin(self):
        # A regression guard against prompting: nothing
        # in load_and_prompt_env should call input() or getpass.getpass()
        # unattended, which would hang a headless provisioning run forever.
        env_vars = {"DOMAIN": "hams.com"}
        with patch("builtins.input", side_effect=AssertionError("must not prompt")):
            infra.load_and_prompt_env(env_vars, is_test=False)
        # A regression guard checking whether a specific name is bound in the infra
        # module's own namespace, not a production-code probe for an uncertain interface.
        self.assertFalse(hasattr(infra, "getpass"))  # burn-ignore-introspection


class BridgeApiKeyProvisioningTests(_TmpDirTestCase):
    """BRIDGE_API_KEY (bridge.env) and Odoo's ham_relay_bridge.api_key must exist and agree after
    provisioning. hams1 ran 2026-09-23..10-03 with both empty, and every relay uplink was refused.
    subprocess.run is mocked: these never reach a real database, and no assertion prints a key."""

    KEY = "k" * 64

    def setUp(self):
        super().setUp()
        self.safe_patch("infrastructure.os.path.exists", return_value=False)

    def _psql(self, matches_sequence, db_exists=True):
        """Mocks the read-only probes: _database_exists, then each _bridge_api_key_matches_odoo."""
        self.safe_patch("infrastructure._database_exists", return_value=db_exists)
        results = [
            subprocess.CompletedProcess([], 0, stdout="1\n" if m else "0\n", stderr="")
            for m in matches_sequence
        ]
        return self.safe_patch("infrastructure.subprocess.run", side_effect=results)

    def test_generates_a_key_in_both_modes_when_absent_or_empty(self):
        for is_test, start in ((False, {"DOMAIN": "hams.com"}), (True, {}),
                               (False, {"DOMAIN": "hams.com", "BRIDGE_API_KEY": ""})):
            env_vars = dict(start)
            infra.load_and_prompt_env(env_vars, is_test=is_test)
            self.assertGreaterEqual(len(env_vars["BRIDGE_API_KEY"]), 64)

    def test_keeps_an_existing_key(self):
        env_vars = {"DOMAIN": "hams.com", "BRIDGE_API_KEY": "already-set"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["BRIDGE_API_KEY"], "already-set")

    def test_write_env_files_persists_it_to_bridge_env_at_0400(self):
        run = MagicMock()
        self.safe_patch("infrastructure.apply_permissions")
        infra.write_env_files(self.tmp, {"BRIDGE_API_KEY": self.KEY}, run)
        path = os.path.join(self.tmp, "bridge.env")
        self.assertEqual(infra._read_env_value(path, "BRIDGE_API_KEY"), self.KEY)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o400)

    def test_matching_parameter_is_left_alone(self):
        self._psql([True])
        run = MagicMock()
        infra._sync_bridge_api_key_to_odoo(run, "hams_prod", self.KEY)
        run.assert_not_called()
        self.assertEqual(infra.get_hook_failures(), [])

    def test_missing_or_different_parameter_is_written_then_verified(self):
        # Tests [@ANCHOR: infrastructure:_sync_bridge_api_key_to_odoo]
        # Tests [@ANCHOR: infrastructure:_bridge_api_key_matches_odoo]
        probe = self._psql([False, True])
        run = MagicMock()
        infra._sync_bridge_api_key_to_odoo(run, "hams_prod", self.KEY)
        run.assert_called_once()
        cmd = run.call_args.args[0]
        sql = run.call_args.kwargs["input"]
        self.assertIn(f"bridge_api_key={self.KEY}", cmd)
        self.assertIn("ham_relay_bridge.api_key", sql)
        self.assertIn("ON CONFLICT (key) DO UPDATE", sql)
        # The key travels only as a psql variable, never inside the SQL text.
        self.assertNotIn(self.KEY, sql)
        for recorded in probe.call_args_list:
            self.assertNotIn(self.KEY, recorded.kwargs["input"])
        self.assertEqual(infra.get_hook_failures(), [])

    def test_a_value_that_does_not_read_back_is_a_hook_failure(self):
        self._psql([False, False])
        infra._sync_bridge_api_key_to_odoo(MagicMock(), "hams_prod", self.KEY)
        [(name, msg)] = infra.get_hook_failures()
        self.assertEqual(name, "bridge_api_key")
        self.assertNotIn(self.KEY, msg)

    def test_a_failed_write_records_no_key(self):
        self._psql([False])
        run = MagicMock(side_effect=subprocess.CalledProcessError(1, ["psql", f"bridge_api_key={self.KEY}"]))
        infra._sync_bridge_api_key_to_odoo(run, "hams_prod", self.KEY)
        [(name, msg)] = infra.get_hook_failures()
        self.assertEqual(name, "bridge_api_key")
        self.assertNotIn(self.KEY, msg)

    def test_an_empty_key_is_a_hook_failure(self):
        run = MagicMock()
        infra._sync_bridge_api_key_to_odoo(run, "hams_prod", "")
        run.assert_not_called()
        self.assertEqual([n for n, _ in infra.get_hook_failures()], ["bridge_api_key"])

    def test_plan_mode_probes_but_never_writes(self):
        self._psql([False])
        run = MagicMock()
        with infra.planning() as plan:
            infra._sync_bridge_api_key_to_odoo(run, "hams_prod", self.KEY)
        run.assert_not_called()
        self.assertEqual(len(plan.actions), 1)
        self.assertIn("ham_relay_bridge.api_key", plan.actions[0][1])
        self.assertNotIn(self.KEY, plan.actions[0][1])

    def test_redact_command_masks_the_key_variable(self):
        printed = " ".join(infra.redact_command(["psql", "-v", f"bridge_api_key={self.KEY}"]))
        self.assertNotIn(self.KEY, printed)
        self.assertIn("bridge_api_key=<redacted>", printed)


class CreateOdooRoleIfMissingTests(_SafePatchTestCase):
    def _run(self, db_pass, role_already_exists, is_test=False):
        mock_role_exists = self.safe_patch_object(
            infra, "_role_exists", return_value=role_already_exists
        )
        mock_run_cmd_func = MagicMock()
        infra._create_odoo_role_if_missing(mock_run_cmd_func, db_pass, is_test=is_test)
        mock_role_exists.assert_called_once_with("odoo")
        return mock_run_cmd_func

    def test_a_single_quote_in_db_pass_does_not_reach_the_sql_text_unescaped(self):
        # Regression test for a real SQL-injection bug: an older version of
        # this code f-string-interpolated db_pass directly into
        # `PASSWORD '{db_pass}'`, so a password containing a single quote
        # broke out of the SQL string literal and injected arbitrary SQL,
        # executed as the postgres superuser via `sudo -u postgres`.
        malicious_pass = "x'; DROP TABLE pg_roles; --"
        mock_run_cmd_func = self._run(malicious_pass, role_already_exists=False, is_test=True)

        cmd = mock_run_cmd_func.call_args[0][0]
        sql_text = mock_run_cmd_func.call_args.kwargs["input"]
        self.assertNotIn(malicious_pass, sql_text)
        self.assertIn(":'db_pass'", sql_text)

        # The raw value is instead passed via psql's own `-v` mechanism,
        # which the SQL text references as `:'db_pass'` -- psql itself
        # (not this code) applies SQL-literal quoting at expansion time.
        v_value = cmd[cmd.index("-v") + 1]
        self.assertEqual(v_value, f"db_pass={malicious_pass}")

    def test_in_test_mode_an_existing_role_gets_the_env_files_password(self):
        # The Debian odoo package creates the role before provisioning runs; the env files carry DB_PASS and the
        # daemons log in with it, so a test host sets the role's password to it (smoketest, 2026-10-30).
        mock_role_exists = self.safe_patch_object(infra, "_role_exists", return_value=True)
        run = MagicMock()
        infra._create_odoo_role_if_missing(run, "pw'with-quote", is_test=True)
        mock_role_exists.assert_called_once_with("odoo")
        alter = run.call_args_list[-1]
        self.assertEqual(alter.kwargs["input"], "ALTER ROLE odoo WITH PASSWORD :'db_pass';\n")
        self.assertIn("db_pass=pw'with-quote", alter.args[0])
        self.assertNotIn("-c", alter.args[0])
        self.assertNotIn("pw'with-quote", alter.kwargs["input"])

    def test_in_production_mode_an_existing_role_keeps_its_password(self):
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        run = MagicMock()
        infra._create_odoo_role_if_missing(run, "normalPass123")
        for recorded in run.call_args_list:
            self.assertNotIn("PASSWORD", " ".join(str(a) for a in recorded.args[0]) + str(recorded.kwargs.get("input", "")))

    # Verified by [@ANCHOR: infrastructure:_create_odoo_role_if_missing]
    def test_a_new_production_role_is_not_a_superuser(self):
        run = self._run("normalPass123", role_already_exists=False)
        sql_text = run.call_args.kwargs["input"]
        self.assertIn("NOSUPERUSER", sql_text)
        self.assertIn("NOCREATEDB", sql_text)
        self.assertIn("NOCREATEROLE", sql_text)
        self.assertIn("NOREPLICATION", sql_text)
        self.assertIn("NOBYPASSRLS", sql_text)
        self.assertNotIn("WITH SUPERUSER", sql_text)

    def test_a_new_production_role_has_no_password(self):
        # Peer authentication over the unix socket only: no password reaches the role, so a TCP password login is refused.
        run = self._run("normalPass123", role_already_exists=False)
        self.assertEqual(run.call_args.kwargs["input"], f"CREATE ROLE odoo WITH {infra.ODOO_ROLE_ATTRIBUTES};\n")
        self.assertNotIn("normalPass123", " ".join(run.call_args.args[0]))

    def test_a_new_test_host_role_is_a_superuser(self):
        # test.py drops and creates databases as `odoo`, so only a test host keeps the superuser role.
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        run = MagicMock()
        infra._create_odoo_role_if_missing(run, "pw", is_test=True)
        self.assertIn("WITH SUPERUSER LOGIN", run.call_args.kwargs["input"])

    def test_an_existing_production_role_is_never_promoted(self):
        # A superuser `odoo` role makes any SQL injection command execution as the postgres OS account.
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        run = MagicMock()
        infra._create_odoo_role_if_missing(run, "normalPass123")
        run.assert_not_called()

    def test_in_test_mode_an_existing_role_is_made_a_superuser_for_test_py(self):
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        run = MagicMock()
        infra._create_odoo_role_if_missing(run, "pw", is_test=True)
        self.assertTrue(any("ALTER ROLE odoo WITH SUPERUSER;" in " ".join(c.args[0]) for c in run.call_args_list))

    # Verified by [@ANCHOR: infrastructure:_precreate_odoo_extensions]
    def test_extensions_are_created_by_postgres_in_the_application_database(self):
        run = MagicMock()
        infra._precreate_odoo_extensions(run, "hams_prod")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:4], ["sudo", "-u", "postgres", "psql"])
        self.assertEqual(cmd[-2:], ["-d", "hams_prod"])
        for name in ("pg_trgm", "vector", "pg_stat_statements"):
            self.assertIn(f"CREATE EXTENSION IF NOT EXISTS {name};", run.call_args.kwargs["input"])

    def test_a_failing_extension_step_is_logged_not_raised(self):
        run = MagicMock(side_effect=RuntimeError("no pgvector package"))
        infra._precreate_odoo_extensions(run, "hams_prod")
        self.assertEqual([n for n, _ in infra.get_hook_failures()], ["postgres_extensions"])

    def test_provisioning_precreates_the_extensions_after_the_database_owner_step(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertLess(
            source.index("_alter_database_owner_to_odoo(run_cmd_func, db_name)"),
            source.index("_precreate_odoo_extensions(run_cmd_func, db_name)"),
        )

    def test_provisioning_passes_the_test_flag_to_the_role_step(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn("_create_odoo_role_if_missing(run_cmd_func, db_pass, is_test=is_test)", source)

    def test_wkhtmltox_is_fetched_for_the_machines_own_architecture_with_a_pinned_hash(self):
        spec = next(f for f in infra.MANIFEST["static_files"] if f["path"] == "/tmp/wkhtmltox.deb")
        self.assertIn("{DEB_TARGET_ARCH_CPU}", spec["url"])
        self.assertNotIn("amd64", spec["url"])
        self.assertEqual(sorted(spec["sha256_by_arch"]), ["amd64", "arm64"])
        self.assertEqual(infra._pinned_sha256(spec, {"DEB_TARGET_ARCH_CPU": "arm64"}), spec["sha256_by_arch"]["arm64"])
        self.assertNotEqual(spec["sha256_by_arch"]["amd64"], spec["sha256_by_arch"]["arm64"])

    def test_normal_password_still_produces_a_working_command_shape(self):
        cmd = self._run("normalPass123", role_already_exists=False, is_test=True).call_args[0][0]
        self.assertEqual(cmd[:4], ["sudo", "-u", "postgres", "psql"])
        self.assertIn("db_pass=normalPass123", cmd)

    def test_role_creation_sql_is_not_wrapped_in_a_dollar_quoted_do_block(self):
        # The CREATE ROLE must not be wrapped in a `DO $$...$$` PL/pgSQL block (to let the
        # SQL itself check IF NOT EXISTS): psql's own `:'variable'`
        # substitution does not apply inside a dollar-quoted string body,
        # so `PASSWORD :'db_pass'` would reach the server as the literal,
        # unsubstituted text, which PostgreSQL's parser rejects outright
        # with "syntax error at or near ':'" -- breaking role creation on
        # every genuinely fresh box (seen on a fresh Raspberry Pi 500). The dev box
        # cannot catch it because its own `odoo` role already exists.
        # This asserts there is no dollar-quoting anywhere in the SQL.
        call = self._run("normalPass123", role_already_exists=False).call_args
        sql_text = call.kwargs["input"]
        self.assertNotIn("$$", sql_text, f"SQL must not use dollar-quoting: {sql_text!r}")
        self.assertNotIn("DO ", sql_text, f"SQL must not be a DO block: {sql_text!r}")
        self.assertIn("CREATE ROLE odoo", sql_text)

    def test_role_creation_sql_is_not_passed_via_dash_c(self):
        # Dollar-quoting alone is not enough: the failure persists
        # identically on a real, genuinely fresh Postgres 18 instance:
        # psql's `:'variable'` substitution does not apply at all when SQL
        # is passed via `-c` (confirmed directly with a bare
        # `psql -v x=hello -c "SELECT :'x';"`, which fails with the
        # identical syntax error the dollar-quoting bug produced, on both a
        # real Raspberry Pi 500 and the x86_64 dev box, same psql version)
        # -- only when the SQL is read as a script over stdin. This asserts
        # the complete solution: -c is gone from the argv, the SQL goes
        # over stdin (`input=`) instead.
        call = self._run("normalPass123", role_already_exists=False).call_args
        cmd = call.args[0]
        self.assertNotIn("-c", cmd, f"SQL must not be passed via -c: {cmd!r}")
        self.assertIn("input", call.kwargs, "SQL must be piped over stdin instead")

    def test_existing_role_is_neither_recreated_nor_granted_superuser(self):
        # Reverses hams_shared PR #66 (d31aad3, jetson-1, 2026-10-02), which ALTERed the odoo apt package's own
        # non-superuser role to SUPERUSER so `CREATE EXTENSION vector` worked. A superuser `odoo` role makes any SQL injection
        # command execution as the postgres OS account (hams_com docs/runbooks/ODOO_DB_ROLE_DEMOTION.md). The extension is now
        # created by postgres (_precreate_odoo_extensions), so no command runs here: no CREATE ROLE, no ALTER ROLE, no db_pass.
        mock_run_cmd_func = self._run("normalPass123", role_already_exists=True)
        mock_run_cmd_func.assert_not_called()


class ProvisionSecretBrokerTests(_SafePatchTestCase):
    # Verified by [@ANCHOR: infrastructure:_provision_secret_broker]
    def setUp(self):
        super().setUp()
        infra.reset_hook_failures()
        self.addCleanup(infra.reset_hook_failures)

    def test_it_runs_the_broker_provisioning_script_for_the_odoo_account(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            script = os.path.join(root, "zero_sudo/daemon/secret_broker/provision.py")
            os.makedirs(os.path.dirname(script))
            open(script, "w").close()
            run = MagicMock()
            infra._provision_secret_broker(run, {"HAMS_COMMUNITY_DIR": root})
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:2], ["python3", script])
        self.assertIn("--odoo-unit", cmd)
        self.assertEqual(cmd[cmd.index("--web-user") + 1], "odoo")
        self.assertNotIn("--enable", cmd)

    def test_a_missing_script_or_directory_is_skipped(self):
        run = MagicMock()
        infra._provision_secret_broker(run, {})
        infra._provision_secret_broker(run, {"HAMS_COMMUNITY_DIR": "/nonexistent-community-dir"})
        run.assert_not_called()

    def test_a_failure_is_recorded_and_not_raised(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            script = os.path.join(root, "zero_sudo/daemon/secret_broker/provision.py")
            os.makedirs(os.path.dirname(script))
            open(script, "w").close()
            infra._provision_secret_broker(MagicMock(side_effect=RuntimeError("boom")), {"HAMS_COMMUNITY_DIR": root})
        self.assertEqual([n for n, _ in infra.get_hook_failures()], ["secret_broker"])


class ProvisionSecretSchemaTests(_SafePatchTestCase):
    # Verified by [@ANCHOR: infrastructure:_provision_secret_schema]
    def setUp(self):
        super().setUp()
        infra.reset_hook_failures()
        self.addCleanup(infra.reset_hook_failures)

    def test_the_schema_is_owned_by_the_broker_role_and_revoked_from_public(self):
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        run = MagicMock()
        infra._provision_secret_schema(run, "hams_prod")
        create_role, create_schema = run.call_args_list
        self.assertEqual(create_role.kwargs["input"], f"CREATE ROLE hams_secret_broker WITH {infra.ODOO_ROLE_ATTRIBUTES};\n")
        self.assertEqual(create_schema.args[0][-2:], ["-d", "hams_prod"])
        self.assertIn("CREATE SCHEMA IF NOT EXISTS hams_secret AUTHORIZATION hams_secret_broker;", create_schema.kwargs["input"])
        self.assertIn("REVOKE ALL ON SCHEMA hams_secret FROM PUBLIC;", create_schema.kwargs["input"])
        self.assertNotIn("odoo", create_schema.kwargs["input"])

    def test_an_existing_owner_role_is_not_recreated(self):
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        run = MagicMock()
        infra._provision_secret_schema(run, "hams_prod")
        self.assertEqual(len(run.call_args_list), 1)
        self.assertNotIn("CREATE ROLE", run.call_args.kwargs["input"])

    def test_a_failure_is_logged_not_raised(self):
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        infra._provision_secret_schema(MagicMock(side_effect=RuntimeError("no cluster")), "hams_prod")
        self.assertEqual([n for n, _ in infra.get_hook_failures()], ["secret_schema"])

    def test_provisioning_creates_the_schema_after_the_extensions(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertLess(
            source.index("_precreate_odoo_extensions(run_cmd_func, db_name)"),
            source.index("_provision_secret_schema(run_cmd_func, db_name)"),
        )


class ProvisionDxFirehoseRoleTests(_SafePatchTestCase):
    # Verified by [@ANCHOR: infrastructure:_provision_dx_firehose_role]
    def setUp(self):
        super().setUp()
        infra.reset_hook_failures()
        self.addCleanup(infra.reset_hook_failures)

    def test_the_role_has_no_password_and_only_select_on_its_tables(self):
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        run = MagicMock()
        infra._provision_dx_firehose_role(run, "hams_prod")
        create_role, grants = run.call_args_list
        self.assertEqual(create_role.kwargs["input"], f'CREATE ROLE :"role_name" WITH {infra.ODOO_ROLE_ATTRIBUTES};\n')
        self.assertIn("role_name=hamsd_dx_firehose", create_role.args[0])
        self.assertNotIn("PASSWORD", create_role.kwargs["input"])
        sql = grants.kwargs["input"]
        self.assertIn('GRANT CONNECT ON DATABASE :"db_name" TO :"role_name";', sql)
        self.assertIn("GRANT SELECT ON %I TO %I", sql)
        self.assertIn("'ham_qso', 'ham_dxcc_entity'", sql)
        self.assertNotIn("INSERT", sql)
        self.assertEqual(grants.args[0][-2:], ["-d", "hams_prod"])

    def test_an_existing_role_is_not_recreated(self):
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        run = MagicMock()
        infra._provision_dx_firehose_role(run, "hams_prod")
        self.assertEqual(len(run.call_args_list), 1)
        self.assertNotIn("CREATE ROLE", run.call_args.kwargs["input"])

    def test_a_failure_is_logged_not_raised(self):
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        infra._provision_dx_firehose_role(MagicMock(side_effect=RuntimeError("no cluster")), "hams_prod")
        self.assertEqual([n for n, _ in infra.get_hook_failures()], ["dx_firehose_role"])

    def test_production_generates_no_database_password_and_provisioning_creates_the_role(self):
        self.assertNotIn('env_vars["DB_PASS"] = generate_secure_password()', inspect.getsource(infra.load_and_prompt_env))
        self.assertIn("_provision_dx_firehose_role(run_cmd_func, db_name)", inspect.getsource(infra.provision_environment))


def _postgres_reachable_as_superuser():
    try:
        res = subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-XAtq"], input="SELECT 1;\n",
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return res.returncode == 0 and res.stdout.strip() == "1"


@unittest.skipUnless(_postgres_reachable_as_superuser(), "needs a local PostgreSQL cluster and passwordless sudo to postgres")
class DxFirehoseRoleOnARealClusterTests(_SafePatchTestCase):
    """Runs the real statements on the local cluster with a scratch role and database."""

    def _psql(self, sql, db="postgres", check=True):
        res = subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", db],
                             input=sql, capture_output=True, text=True, timeout=60)
        if check and res.returncode != 0:
            self.fail(f"psql failed: {res.stderr}")
        return res

    def setUp(self):
        super().setUp()
        suffix = f"{os.getpid()}_{int(time.time())}"
        self.db = f"dx_role_test_{suffix}"
        self.role = f"dx_role_test_reader_{suffix}"
        self.addCleanup(self._psql, f"DROP DATABASE IF EXISTS {self.db};\nDROP ROLE IF EXISTS {self.role};\n", "postgres", False)
        self._psql(f"CREATE DATABASE {self.db};\n")

        def run(cmd, **kwargs):
            return subprocess.run(["sudo", "-n"] + cmd[1:] if cmd[0] == "sudo" else cmd, check=True,
                                  capture_output=True, timeout=60, **kwargs)

        self.provision = lambda: infra._provision_dx_firehose_role(run, self.db, self.role)
        self.provision()  # before the modules' tables exist: the role and CONNECT only, nothing else to grant
        self._psql("CREATE TABLE ham_qso (id int); CREATE TABLE ham_dxcc_entity (id int); CREATE TABLE res_users (id int);\n", self.db)
        self.provision()  # after: grants the two tables
        self.provision()  # idempotent

    def test_the_role_reads_only_its_two_tables_and_writes_nothing(self):
        out = self._psql(f"SET ROLE {self.role};\nSELECT count(*) FROM ham_qso;\nSELECT count(*) FROM ham_dxcc_entity;\n", self.db).stdout
        self.assertEqual(out.split(), ["0", "0"])
        for sql in ("SELECT 1 FROM res_users;", "INSERT INTO ham_qso VALUES (1);", "DELETE FROM ham_qso;"):
            res = self._psql(f"SET ROLE {self.role};\n{sql}\n", self.db, check=False)
            self.assertNotEqual(res.returncode, 0, sql)
            self.assertIn("permission denied", res.stderr, sql)

    def test_the_role_has_no_password_and_no_privileges_beyond_login(self):
        row = self._psql(f"SELECT rolpassword IS NULL, rolsuper, rolcreatedb, rolcreaterole, rolcanlogin FROM pg_authid WHERE rolname = '{self.role}';\n").stdout.strip()
        self.assertEqual(row, "t|f|f|f|t")


@unittest.skipUnless(_postgres_reachable_as_superuser(), "needs a local PostgreSQL cluster and passwordless sudo to postgres")
class SecretSchemaOnARealClusterTests(_SafePatchTestCase):
    """Runs the real provisioning statements on the local cluster: a scratch database owned by a scratch role created with the
    production attributes of the `odoo` role (ODOO_ROLE_ATTRIBUTES), and a scratch owner in place of hams_secret_broker. The real
    `odoo` role of a test host stays as it is (a superuser there, for test.py)."""

    def _psql(self, sql, db="postgres", check=True):
        res = subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", db],
                             input=sql, capture_output=True, text=True, timeout=60)
        if check and res.returncode != 0:
            self.fail(f"psql failed: {res.stderr}")
        return res

    def setUp(self):
        super().setUp()
        suffix = f"{os.getpid()}_{int(time.time())}"
        self.db = f"hams_secret_schema_test_{suffix}"
        self.web_role = f"hams_secret_schema_test_web_{suffix}"
        self.owner_role = f"hams_secret_schema_test_owner_{suffix}"
        self.addCleanup(self._psql, f"DROP DATABASE IF EXISTS {self.db};\nDROP ROLE IF EXISTS {self.web_role};\n"
                        f"DROP ROLE IF EXISTS {self.owner_role};\n", "postgres", False)
        self._psql(f"CREATE ROLE {self.web_role} WITH {infra.ODOO_ROLE_ATTRIBUTES};\n")
        self._psql(f"CREATE DATABASE {self.db} OWNER {self.web_role};\n")
        self.safe_patch_object(infra, "SECRET_SCHEMA_OWNER", self.owner_role)

        def run(cmd, **kwargs):
            return subprocess.run(["sudo", "-n"] + cmd[1:] if cmd[0] == "sudo" else cmd, check=True,
                                  capture_output=True, timeout=60, **kwargs)

        infra._provision_secret_schema(run, self.db)
        infra._provision_secret_schema(run, self.db)  # idempotent
        self._psql(f"SET ROLE {self.owner_role};\nCREATE TABLE hams_secret.probe (value text);\n", self.db)

    def test_the_web_role_cannot_read_the_secret_schema(self):
        res = self._psql(f"SET ROLE {self.web_role};\nSELECT * FROM hams_secret.probe;\n", self.db, check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("permission denied for schema hams_secret", res.stderr)

    def test_the_web_role_cannot_grant_itself_access(self):
        res = self._psql(f"SET ROLE {self.web_role};\nGRANT USAGE ON SCHEMA hams_secret TO {self.web_role};\n", self.db,
                         check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("permission denied", res.stderr)
        res = self._psql(f"SET ROLE {self.web_role};\nALTER SCHEMA hams_secret OWNER TO {self.web_role};\n", self.db,
                         check=False)
        self.assertNotEqual(res.returncode, 0)

    def test_the_web_role_has_no_privilege_on_the_schema(self):
        out = self._psql(f"SELECT has_schema_privilege('{self.web_role}', 'hams_secret', 'USAGE'), "
                         f"has_schema_privilege('{self.web_role}', 'hams_secret', 'CREATE');\n", self.db).stdout.strip()
        self.assertEqual(out, "f|f")

    def test_a_tcp_password_login_is_refused_for_the_web_role(self):
        # The production role has no password: whatever password a TCP client offers, the login fails.
        res = subprocess.run(["psql", "-XAtq", "-h", "127.0.0.1", "-U", self.web_role, "-d", self.db, "-c", "SELECT 1"],
                             env={**os.environ, "PGPASSWORD": "any-password", "PGCONNECT_TIMEOUT": "10"},
                             capture_output=True, text=True, timeout=60)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("password authentication failed", res.stderr)

    def test_the_unix_socket_uses_peer_authentication_for_the_web_role(self):
        # The first `local` rule that matches the role (pg_hba.conf is first-match) is peer: no password prompt path.
        rows = self._psql("SELECT user_name, database, auth_method FROM pg_hba_file_rules WHERE type = 'local' "
                          "ORDER BY rule_number;\n").stdout.splitlines()
        for row in rows:
            users, databases, method = row.split("|")
            if users in ("{all}", f"{{{self.web_role}}}") and "all" in databases:
                self.assertEqual(method, "peer")
                break
        else:
            self.fail(f"no local rule matches the role: {rows}")


class ProvisionCacheManagerRoleTests(_TmpDirTestCase):
    """Tests [@ANCHOR: infrastructure:_provision_cache_manager_role]

    No automated
    provisioning flow ever called scripts/provision_cache_manager_db_role.py, so cache_manager.py's
    own "odoo"/"odoo" fallback was the normal case on every deployment, not an edge case. This is
    the automated-provisioning half of that fix -- see cache_manager.py's own _require_db_credentials
    for the daemon-side half that refuses to start without it.
    """

    def _env_path(self):
        return os.path.join(self.tmp, "keys", "cache_manager_db.env")

    def test_creates_when_the_role_is_absent_and_alters_when_present(self):
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        self.safe_patch_object(infra, "apply_permissions")
        infra._provision_cache_manager_role(run_cmd, "hams_test", env_file=self._env_path())
        create_sql = run_cmd.call_args_list[0].kwargs["input"]
        self.assertIn("CREATE ROLE", create_sql)
        self.assertNotIn("ALTER ROLE", create_sql)

        # The role exists but no env file records its password: rotate it.
        os.remove(self._env_path())
        run_cmd.reset_mock()
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        infra._provision_cache_manager_role(run_cmd, "hams_test", env_file=self._env_path())
        alter_sql = run_cmd.call_args_list[0].kwargs["input"]
        self.assertIn("ALTER ROLE", alter_sql)
        self.assertNotIn("CREATE ROLE", alter_sql)

    def test_never_splices_role_name_db_name_or_password_into_the_sql_text(self):
        # Same SQL-injection class already fixed once for _create_odoo_role_if_missing
        # (see that test class's own docstring) -- role_name/db_name go through psql's
        # :"var" identifier substitution, the generated password through :'var' literal
        # substitution, neither ever f-string-interpolated directly into the SQL text.
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        self.safe_patch_object(infra, "apply_permissions")
        malicious_db = 'x"; DROP DATABASE hams_prod; --'
        infra._provision_cache_manager_role(
            run_cmd, malicious_db, role_name="cache_manager_ro", env_file=self._env_path()
        )
        role_sql = run_cmd.call_args_list[0].kwargs["input"]
        grant_sql = run_cmd.call_args_list[1].kwargs["input"]
        self.assertIn(':"role_name"', role_sql)
        self.assertIn(":'db_pass'", role_sql)
        self.assertIn(':"db_name"', grant_sql)
        self.assertIn(':"role_name"', grant_sql)
        self.assertNotIn(malicious_db, grant_sql)
        for recorded in run_cmd.call_args_list:
            self.assertNotIn("-c", recorded.args[0])

    def test_grant_is_connect_only_no_table_privilege(self):
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        self.safe_patch_object(infra, "apply_permissions")
        infra._provision_cache_manager_role(run_cmd, "hams_test", env_file=self._env_path())
        grant_sql = run_cmd.call_args_list[1].kwargs["input"]
        self.assertIn("GRANT CONNECT ON DATABASE", grant_sql)
        self.assertNotIn("ALL PRIVILEGES", grant_sql)
        self.assertNotIn("SELECT", grant_sql)

    def test_writes_an_owner_only_env_file_and_hands_ownership_to_odoo(self):
        # os.open()'s own mode
        # argument only ever governs a brand-new file's initial permissions, so the result
        # must be readable by the daemon's own OS user (odoo), not just root running
        # provisioning: a file left root:root is unreadable while the daemon's own load_dotenv()
        # call runs as the unprivileged odoo user (unlike cache_manager.env, loaded by
        # systemd's EnvironmentFile= as root before it drops to User=odoo). A mocked
        # test alone cannot see this (it needs an end-to-end run against a real local
        # Postgres instance, reading the result back as the odoo user); this test pins
        # the behaviour so it can't silently regress.
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        mock_apply_permissions = self.safe_patch_object(infra, "apply_permissions")
        env_path = self._env_path()

        infra._provision_cache_manager_role(run_cmd, "hams_test", env_file=env_path)

        # Since 2026-11-06 the daemon runs as hamsd_cache_manager and reads the file through the group (odoo, a member,
        # still reads it for the real-daemon Odoo test). The file is created 0600 and only then handed to the group.
        mock_apply_permissions.assert_called_once_with(env_path, "odoo:hamsd_cache_manager", 0o640)
        with open(env_path) as f:
            content = f.read()
        self.assertIn("DB_NAME=hams_test\n", content)
        self.assertIn("DB_USER=cache_manager_ro\n", content)
        self.assertRegex(content, r"DB_PASS=\S{20,}\n")
        mode = os.stat(env_path).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_the_old_flat_file_is_neither_read_nor_kept(self):
        # The old flat keys/cache_manager_db.env is gone from hams1 (2026-11-07): provisioning must not take its password
        # (so the role is rotated, not silently kept) and the function takes no parameter naming it.
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        self.safe_patch_object(infra, "apply_permissions")
        legacy = os.path.join(self.tmp, "keys", "cache_manager_db.env")
        os.makedirs(os.path.dirname(legacy))
        with open(legacy, "w") as f:
            f.write("DB_USER=cache_manager_ro\nDB_PASS=the-old-password\n")
        new = os.path.join(self.tmp, "keys", "cache_manager", "cache_manager_db.env")
        infra._provision_cache_manager_role(run_cmd, "hams_test", env_file=new)
        self.assertNotEqual(infra._read_env_value(new, "DB_PASS"), "the-old-password")
        self.assertTrue(any("ALTER ROLE" in c.kwargs["input"] for c in run_cmd.call_args_list))
        self.assertNotIn("legacy_env_file", infra._provision_cache_manager_role.__code__.co_varnames)

    def test_the_pager_monitor_login_is_in_the_family_directory(self):
        # pager-os-monitor.service runs as hamsd_pager_monitor: its login is odoo:hamsd_pager_monitor 0640 in keys/pager_monitor.
        calls = []
        self.safe_patch_object(infra, "_provision_cache_manager_role", side_effect=lambda *a, **k: calls.append(k))
        infra._provision_pager_monitor_role(MagicMock(), "hams_test")
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            (calls[0]["env_file"], calls[0]["owner"], calls[0]["mode"]),
            ("/opt/hams/etc/keys/pager_monitor/pager_monitor_db.env", "odoo:hamsd_pager_monitor", 0o640),
        )

    def test_a_rerun_keeps_the_recorded_password_and_alters_nothing(self):
        # Round-2 production runbook, 2026-10-03: the password used to rotate on every run.
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        self.safe_patch_object(infra, "apply_permissions")
        env_path = self._env_path()

        infra._provision_cache_manager_role(run_cmd, "hams_test", env_file=env_path)
        with open(env_path) as f:
            first = f.read()
        mtime = os.stat(env_path).st_mtime_ns

        run_cmd.reset_mock()
        self.safe_patch_object(infra, "_role_exists", return_value=True)
        infra._provision_cache_manager_role(run_cmd, "hams_test", env_file=env_path)
        with open(env_path) as f:
            self.assertEqual(f.read(), first)
        self.assertEqual(os.stat(env_path).st_mtime_ns, mtime)
        sql = [c.kwargs["input"] for c in run_cmd.call_args_list]
        self.assertFalse(any("ROLE" in q and "PASSWORD" in q for q in sql), sql)
        self.assertTrue(any("GRANT CONNECT" in q for q in sql))

    def test_a_missing_role_is_created_with_the_recorded_password(self):
        # Tests [@ANCHOR: infrastructure:_read_env_value]
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "apply_permissions")
        env_path = self._env_path()
        os.makedirs(os.path.dirname(env_path))
        with open(env_path, "w") as f:
            f.write("DB_PASS=kept-secret-value\n")
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        infra._provision_cache_manager_role(run_cmd, "hams_test", env_file=env_path)
        first = run_cmd.call_args_list[0]
        self.assertIn("CREATE ROLE", first.kwargs["input"])
        self.assertIn("db_pass=kept-secret-value", first.args[0])
        self.assertEqual(infra._read_env_value(env_path, "DB_PASS"), "kept-secret-value")


class RoleExistsTests(_SafePatchTestCase):
    def test_never_splices_role_name_into_a_shell_or_sql_string(self):
        malicious_name = "x'; DROP TABLE pg_roles; --"
        mock_run = self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=0, stdout="1\n"),
        )
        result = infra._role_exists(malicious_name)
        self.assertTrue(result)

        cmd = mock_run.call_args[0][0]
        kwargs = mock_run.call_args.kwargs
        self.assertNotIn("bash", cmd, f"expected no shell invocation: {cmd!r}")
        # See
        # CreateOdooRoleIfMissingTests.test_role_creation_sql_is_not_passed_via_dash_c
        # for the full investigation -- `:'variable'` substitution never applies via
        # `-c`/`-tAc`, only over stdin.
        self.assertNotIn("-tAc", cmd)
        sql_text = kwargs["input"]
        self.assertNotIn(malicious_name, sql_text)
        self.assertIn(":'role_name'", sql_text)

    def test_returns_false_when_the_role_is_absent(self):
        self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=0, stdout=""),
        )
        self.assertFalse(infra._role_exists("odoo"))


class DatabaseExistsAndOwnerTests(_SafePatchTestCase):
    def test_database_exists_never_splices_db_name_into_a_shell_or_sql_string(self):
        malicious_name = "x'; DROP DATABASE hams_prod; --"
        mock_run = self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=0, stdout="1\n"),
        )
        result = infra._database_exists(malicious_name)
        self.assertTrue(result)

        cmd = mock_run.call_args[0][0]
        kwargs = mock_run.call_args.kwargs
        # No shell is invoked at all (no "bash" in the argv), and the SQL
        # text itself never contains the raw malicious value.
        self.assertNotIn("bash", cmd)
        # psql's
        # `:'variable'` substitution does not apply at all when SQL is passed via
        # `-c`/`-tAc` -- verified against a real Postgres 18 instance on
        # both a real Raspberry Pi 500 and the x86_64 dev box -- only when it's
        # read as a script over stdin. The SQL now goes over stdin (`input=`), and
        # `-tAc` is gone from the argv entirely (replaced by the boolean `-tA`).
        self.assertNotIn("-tAc", cmd)
        self.assertIn("-tA", cmd)
        sql_text = kwargs["input"]
        self.assertNotIn(malicious_name, sql_text)
        self.assertIn(":'db_name'", sql_text)

    def test_create_database_if_missing_only_creates_when_absent(self):
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_database_exists", return_value=True)
        infra._create_database_if_missing(run_cmd, "hams_test")
        run_cmd.assert_not_called()

        self.safe_patch_object(infra, "_database_exists", return_value=False)
        infra._create_database_if_missing(run_cmd, "hams_test")
        run_cmd.assert_called_once_with(["sudo", "-u", "postgres", "createdb", "-O", "odoo", "hams_test"])

    def test_alter_database_owner_never_splices_db_name_into_a_shell_or_sql_string(self):
        malicious_name = 'x"; DROP DATABASE hams_prod; --'
        run_cmd = MagicMock()
        infra._alter_database_owner_to_odoo(run_cmd, malicious_name)

        cmd = run_cmd.call_args[0][0]
        kwargs = run_cmd.call_args.kwargs
        self.assertNotIn("bash", cmd)
        # Same real `-c` bug as _database_exists above, fixed the same way: the
        # SQL is piped over stdin, not passed via -c.
        self.assertNotIn("-c", cmd)
        sql_text = kwargs["input"]
        self.assertNotIn(malicious_name, sql_text)
        self.assertIn(':"db_name"', sql_text)
        self.assertEqual(cmd[cmd.index("-v") + 1], f"db_name={malicious_name}")


class GetInstalledModuleNamesTests(_SafePatchTestCase):
    def test_returns_empty_set_when_the_database_does_not_exist(self):
        self.safe_patch_object(infra, "_database_exists", return_value=False)
        mock_run = self.safe_patch_object(infra.subprocess, "run")
        self.assertEqual(infra._get_installed_module_names("hams_test"), set())
        mock_run.assert_not_called()

    def test_parses_one_module_name_per_line_from_a_real_query_result(self):
        self.safe_patch_object(infra, "_database_exists", return_value=True)
        self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=0, stdout="ham_base\nham_logbook\n\n", stderr=""),
        )
        result = infra._get_installed_module_names("hams_prod")
        self.assertEqual(result, {"ham_base", "ham_logbook"})

    def test_a_fresh_database_with_no_ir_module_module_table_yet_returns_empty_set(self):
        # A genuinely fresh database (created but never initialized) has no
        # ir_module_module table at all -- the query itself fails with
        # "relation ... does not exist", which must be read as "nothing
        # installed yet" (matching this function's pre-existing behavior
        # for a fresh database), not surfaced as a warning/error.
        self.safe_patch_object(infra, "_database_exists", return_value=True)
        self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(
                returncode=1, stdout="",
                stderr='ERROR:  relation "ir_module_module" does not exist',
            ),
        )
        mock_warning = self.safe_patch_object(infra._logger, "warning")
        result = infra._get_installed_module_names("hams_test")
        self.assertEqual(result, set())
        mock_warning.assert_not_called()

    def test_an_unexpected_query_failure_stops_instead_of_reporting_nothing_installed(self):
        # An empty set would send every module to `-i` (a no-op for an installed one), so a provisioning run would
        # succeed while applying none of its updates.
        self.safe_patch_object(infra, "_database_exists", return_value=True)
        self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=1, stdout="", stderr="FATAL: connection refused"),
        )
        with self.assertRaises(RuntimeError) as ctx:
            infra._get_installed_module_names("hams_prod")
        self.assertIn("connection refused", str(ctx.exception))
        self.assertIn("hams_prod", str(ctx.exception))


class SplitModulesByInstallStateTests(unittest.TestCase):
    def test_a_module_not_yet_installed_goes_to_install(self):
        to_install, to_update = infra._split_modules_by_install_state(
            {"ham_base"}, installed_modules=set()
        )
        self.assertEqual(to_install, ["ham_base"])
        self.assertEqual(to_update, [])

    def test_an_already_installed_module_goes_to_update_not_install(self):
        # This is the real bug the split exists to fix: a module already
        # 'installed' passed to `-i` again is a no-op in Odoo, so it must
        # route to `-u` instead to actually pick up a later change.
        to_install, to_update = infra._split_modules_by_install_state(
            {"ham_communications_consent"},
            installed_modules={"ham_communications_consent"},
        )
        self.assertEqual(to_install, [])
        self.assertEqual(to_update, ["ham_communications_consent"])

    def test_a_mix_of_new_and_already_installed_modules_splits_correctly(self):
        to_install, to_update = infra._split_modules_by_install_state(
            {"ham_base", "ham_communications_consent", "ham_new_module"},
            installed_modules={"ham_base", "ham_communications_consent"},
        )
        self.assertEqual(to_install, ["ham_new_module"])
        self.assertEqual(to_update, ["ham_base", "ham_communications_consent"])


class OptInOnlyModuleTests(_TmpDirTestCase):
    def _module(self, name, manifest_text):
        directory = os.path.join(self.tmp, name)
        os.makedirs(directory)
        with open(os.path.join(directory, "__manifest__.py"), "w") as handle:
            handle.write(manifest_text)

    # [@ANCHOR: test_opt_in_only_modules_are_found_from_their_manifests]
    def test_opt_in_only_modules_are_found_from_their_manifests(self):
        # Tests [@ANCHOR: infrastructure:_opt_in_only_modules]
        self._module("ham_demo_mode", '# header\n{"name": "x", "hams_opt_in_only": True}\n')
        self._module("ham_base", '{"name": "y"}\n')
        self._module("ham_off", '{"name": "z", "hams_opt_in_only": False}\n')
        self._module("ham_broken", "this is not python (")
        found = infra._opt_in_only_modules(
            [self.tmp, None], {"ham_demo_mode", "ham_base", "ham_off", "ham_broken", "ham_absent"}
        )
        self.assertEqual(found, {"ham_demo_mode"})


class DiscoverHamsComDirTests(_TmpDirTestCase):
    """Regression test for a real production incident: correcting
    provision.py's own repo_root computation exposed this function's own ambiguity, since hams_open has its own,
    unrelated top-level daemons/ directory -- the exact real
    /opt/hams/src/{hams_com,hams_open} sibling layout is reproduced here
    directly, not simplified away, since that's precisely what the bug
    depended on."""

    def _make_hams_open(self, with_daemons=True):
        hams_open = os.path.join(self.tmp, "hams_open")
        if with_daemons:
            os.makedirs(os.path.join(hams_open, "daemons"))
        else:
            os.makedirs(hams_open)
        return hams_open

    def _make_sibling_hams_com(self):
        hams_com = os.path.join(self.tmp, "hams_com")
        os.makedirs(os.path.join(hams_com, "ham_base"))
        with open(os.path.join(hams_com, "ham_base", "__manifest__.py"), "w") as f:
            f.write("{}")
        return hams_com

    def test_finds_the_real_sibling_hams_com_even_though_hams_open_has_its_own_daemons_dir(self):
        hams_open = self._make_hams_open(with_daemons=True)
        hams_com = self._make_sibling_hams_com()
        self.assertEqual(infra._discover_hams_com_dir(hams_open), os.path.abspath(hams_com))

    def test_returns_repo_root_itself_when_it_really_is_hams_com(self):
        # The /app-style single-repo layout: repo_root IS hams_com.
        repo_root = os.path.join(self.tmp, "app")
        os.makedirs(os.path.join(repo_root, "ham_base"))
        with open(os.path.join(repo_root, "ham_base", "__manifest__.py"), "w") as f:
            f.write("{}")
        self.assertEqual(infra._discover_hams_com_dir(repo_root), os.path.abspath(repo_root))

    def test_returns_none_when_hams_com_cannot_be_found_anywhere(self):
        hams_open = self._make_hams_open(with_daemons=True)
        self.assertIsNone(infra._discover_hams_com_dir(hams_open))


class RefuseUnsafeTestDbDropTests(unittest.TestCase):
    def test_refuses_to_drop_the_well_known_prod_db_name(self):
        # Regression test for a real destructive-operation bug:
        # load_and_prompt_env() reads *.env files unconditionally (before
        # the is_test branch even runs) and populates DB_NAME via
        # setdefault, so a stale/shared /opt/hams/etc/db.env from a prior
        # non-test provisioning run silently survives into a later
        # is_test=True run. Without this guard, provision_environment's
        # test-mode branch would run `dropdb --if-exists hams_prod`.
        with self.assertRaisesRegex(RuntimeError, "^Refusing to drop database 'hams_prod' during test-mode provisioning: .*explicit, different DB_NAME"):
            infra._refuse_if_unsafe_test_db_drop("hams_prod")

    def test_does_not_raise_for_an_ordinary_test_db_name(self):
        self.assertIsNone(infra._refuse_if_unsafe_test_db_drop("hams_test"))
        self.assertIsNone(infra._refuse_if_unsafe_test_db_drop("some_custom_test_db"))
        # only the exact name is refused, not a name that merely contains it
        self.assertIsNone(infra._refuse_if_unsafe_test_db_drop("hams_prod_copy"))


class InitializeOdooDatabaseInjectionTests(_SafePatchTestCase):
    def setUp(self):
        # _get_installed_module_names() queries the real database via a
        # real subprocess.run() (psql) -- default it to "nothing installed"
        # (the -i/-u split's original, pre-split behavior: everything goes
        # to -i) for every test in this class so none of them accidentally
        # shells out for real. Tests below that specifically exercise the
        # split override this per-test.
        self.safe_patch_object(infra, "_get_installed_module_names", return_value=set())

    def _run_with_dirs(self, hams_open_dir, hams_com_dir, run_cmd):
        self.safe_patch_object(infra.os, "listdir", return_value=["ham_base"])
        # Force at least one "module" so the function doesn't bail out
        # early on "no custom modules found" -- both the repo dirs
        # themselves and every module dir's own __manifest__.py must
        # appear to exist.
        self.safe_patch_object(
            infra.os.path, "exists",
            side_effect=lambda p: p.endswith("__manifest__.py") or p in (hams_com_dir, hams_open_dir),
        )
        self.safe_patch_object(infra.os.path, "isdir", return_value=True)
        infra.initialize_odoo_database(run_cmd, hams_open_dir, hams_com_dir)

    def test_a_single_quote_in_a_repo_dir_does_not_break_out_of_the_shell_quoting(self):
        # Regression test for a real shell-injection bug: the prior code
        # f-string-interpolated addons_path_str (built from hams_com_dir/
        # hams_open_dir) directly into `bash -c "echo '...' >> ..."`; a
        # single quote in either directory path broke out of the quoted
        # echo argument and let arbitrary shell commands run as root via
        # sudo.
        malicious_dir = "/tmp/repo'; touch /tmp/PWNED; echo '"
        run_cmd = MagicMock()
        self._run_with_dirs(malicious_dir, "/tmp/hams_com", run_cmd)

        addons_path_calls = [
            c.args[0] for c in run_cmd.call_args_list
            if len(c.args[0]) >= 3 and c.args[0][:2] == ["sudo", "bash"]
            and "addons_path" in c.args[0][3]
        ]
        self.assertTrue(addons_path_calls, "expected an `addons_path` `sudo bash -c ...` call")
        script = addons_path_calls[0][3]
        # shlex.split must parse the echo's argument as a single, complete
        # token containing the whole malicious path literally -- if the
        # quoting were broken, shlex would either raise or split it into
        # multiple tokens (the injected `touch` becoming its own command
        # instead of inert text inside the echo).
        parsed = shlex.split(script)
        self.assertIn("echo", parsed)
        echoed = parsed[parsed.index("echo") + 1]
        self.assertIn(malicious_dir, echoed)
        self.assertNotIn("touch", [t for t in parsed if t != echoed])

    def test_a_failure_stopping_odoo_service_is_logged_and_does_not_abort_init(self):
        # Regression test for the `# audit-ignore-catch-all` tag added to this
        # handler (it already logged via _logger.warning, just lacked the
        # tag check_burn_list.py's catch-all-exception rule requires):
        # stopping odoo.service before init is explicitly best-effort (a
        # fresh box may not have the service installed/running yet), so a
        # failure here must be logged, not raised, and initialization must
        # still proceed to the actual `odoo -i ...` call below it.
        def run_cmd(cmd, *a, **kw):
            if cmd[:3] == ["sudo", "systemctl", "stop"]:
                raise RuntimeError("simulated: odoo.service not found")
            return MagicMock()

        run_cmd_mock = MagicMock(side_effect=run_cmd)
        with self.assertLogs("infrastructure", level="WARNING") as log_ctx:
            self._run_with_dirs("/tmp/hams_open", "/tmp/hams_com", run_cmd_mock)
        self.assertTrue(
            any("Failed to stop odoo.service before init" in msg for msg in log_ctx.output)
        )
        init_calls = [
            c.args[0] for c in run_cmd_mock.call_args_list
            if len(c.args[0]) >= 2 and c.args[0][0] == "sudo" and c.args[0][1] == "-u"
        ]
        self.assertTrue(init_calls, "expected the actual `odoo -i ...` init call to still run")

    def test_database_name_is_used_for_the_module_install_not_a_hardcoded_one(self):
        # Regression test: the install used "-d hams_test" even on a production run, whose
        # empty, already-provisioned database is DB_NAME (default hams_prod).
        run_cmd = MagicMock()
        self.safe_patch_object(infra.os, "listdir", return_value=["ham_base"])
        self.safe_patch_object(
            infra.os.path, "exists",
            side_effect=lambda p: p.endswith("__manifest__.py") or p in ("/a", "/b"),
        )
        self.safe_patch_object(infra.os.path, "isdir", return_value=True)
        infra.initialize_odoo_database(run_cmd, "/a", "/b", db_name="hams_prod")
        install = [c.args[0] for c in run_cmd.call_args_list if "--stop-after-init" in c.args[0]][0]
        self.assertEqual(install[install.index("-d") + 1], "hams_prod")

    def test_database_name_defaults_to_the_test_database(self):
        run_cmd = MagicMock()
        self.safe_patch_object(infra.os, "listdir", return_value=["ham_base"])
        self.safe_patch_object(
            infra.os.path, "exists",
            side_effect=lambda p: p.endswith("__manifest__.py") or p in ("/a", "/b"),
        )
        self.safe_patch_object(infra.os.path, "isdir", return_value=True)
        infra.initialize_odoo_database(run_cmd, "/a", "/b")
        install = [c.args[0] for c in run_cmd.call_args_list if "--stop-after-init" in c.args[0]][0]
        self.assertEqual(install[install.index("-d") + 1], "hams_test")

    def test_an_already_installed_custom_module_gets_dash_u_not_a_no_op_dash_i(self):
        # The real bug this whole split exists to fix, exercised end to end
        # through initialize_odoo_database itself (not just the pure split
        # helper above): a module the target database already has installed
        # -- exactly hams_prod's own situation for ham_communications_consent
        # after Phase 1 -- must reach the actual `odoo` command via `-u`, or a
        # later change to that module (new fields, new models) would never
        # apply to a real, already-provisioned database.
        run_cmd = MagicMock()
        self.safe_patch_object(
            infra, "_get_installed_module_names",
            return_value={"ham_communications_consent"},
        )
        self.safe_patch_object(
            infra.os, "listdir",
            return_value=["ham_base", "ham_communications_consent"],
        )
        self.safe_patch_object(
            infra.os.path, "exists",
            side_effect=lambda p: p.endswith("__manifest__.py") or p in ("/a", "/b"),
        )
        self.safe_patch_object(infra.os.path, "isdir", return_value=True)
        infra.initialize_odoo_database(run_cmd, "/a", "/b", db_name="hams_prod")

        install = [c.args[0] for c in run_cmd.call_args_list if "--stop-after-init" in c.args[0]][0]
        install_value = install[install.index("-i") + 1]
        # base and the never-before-installed ham_base go to -i; the
        # already-installed ham_communications_consent must NOT be in there.
        self.assertIn("base", install_value.split(","))
        self.assertIn("ham_base", install_value.split(","))
        self.assertNotIn("ham_communications_consent", install_value.split(","))
        # "-u" also appears earlier as part of "sudo -u odoo"; the module-update
        # flag is the one after "-d", so search from there.
        after_d = install.index("-d")
        self.assertIn("-u", install[after_d:])
        update_idx = after_d + install[after_d:].index("-u")
        self.assertEqual(install[update_idx + 1], "ham_communications_consent")

    def test_the_rpc_guard_socket_lines_are_written_to_odoo_conf_once_each(self):
        run_cmd = MagicMock()
        self._run_with_dirs("/tmp/hams_open", "/tmp/hams_com", run_cmd)
        cmds = [c.args[0] for c in run_cmd.call_args_list]
        expected = {
            "server_wide_modules": "base,rpc,web,hams_rpc_guard",
            "hams_rpc_guard_socket": "/run/odoo/rpc.sock",
            "hams_rpc_guard_socket_group": "hamsd",
            "hams_rpc_guard_socket_mode": "0660",
        }
        self.assertEqual(dict(infra.ODOO_CONF_RPC_SOCKET), expected)
        for key, value in expected.items():
            delete = ["sudo", "sed", "-i", f"/^{key}[[:space:]]*=/d", "/etc/odoo/odoo.conf"]
            append = [
                c for c in cmds
                if c[:2] == ["sudo", "bash"] and shlex.split(c[3])[:2] == ["echo", f"{key} = {value}"]
            ]
            self.assertIn(delete, cmds)
            self.assertEqual(len(append), 1, f"expected exactly one append of {key}")
            self.assertLess(cmds.index(delete), cmds.index(append[0]))

    def test_gevent_memory_limits_are_written_to_odoo_conf(self):
        # Tests [@ANCHOR: infrastructure:odoo_conf_gevent_memory_limits]
        # Regression for the 2026-09-30 gevent restart loop: an unset
        # limit_memory_soft_gevent fell back to a 2 GiB ceiling the worker's
        # own VSZ crossed under ordinary websocket load. Provisioning must
        # write a soft limit with headroom AND a gevent hard limit above it
        # (Odoo's limit_memory_hard default, 2.5 GiB, is below 3 GiB).
        run_cmd = MagicMock()
        self._run_with_dirs("/tmp/hams_open", "/tmp/hams_com", run_cmd)
        cmds = [c.args[0] for c in run_cmd.call_args_list]
        limits = dict(infra.ODOO_CONF_GEVENT_MEMORY_LIMITS + infra.ODOO_CONF_WORKER_LIMITS)
        self.assertEqual(limits["limit_memory_soft_gevent"], 3 * 1024 ** 3)
        self.assertEqual(limits["limit_memory_hard_gevent"], 4 * 1024 ** 3)
        self.assertLess(limits["limit_memory_soft_gevent"], limits["limit_memory_hard_gevent"])
        for key, value in limits.items():
            delete = ["sudo", "sed", "-i", f"/^{key}[[:space:]]*=/d", "/etc/odoo/odoo.conf"]
            append = [
                c for c in cmds
                if c[:2] == ["sudo", "bash"] and shlex.split(c[3])[:2] == ["echo", f"{key} = {value}"]
            ]
            self.assertIn(delete, cmds)
            self.assertEqual(len(append), 1, f"expected exactly one append of {key}")
            # Delete before append, or a re-provision would remove the fresh line.
            self.assertLess(cmds.index(delete), cmds.index(append[0]))
        # The actual sed address used must match the key's own line but not
        # a longer key sharing its prefix (limit_memory_soft must not take out
        # limit_memory_soft_gevent, nor limit_time_real take out limit_time_real_cron).
        conf_lines = [
            "limit_memory_soft = 1", "limit_memory_hard = 4294967296",
            "limit_memory_soft_gevent = 1", "limit_memory_hard_gevent = 1",
            "limit_memory_soft_gevent_x = 1",
            "limit_time_real = 1", "limit_time_real_cron = 1", "limit_time_cpu = 1", "max_cron_threads = 1",
        ]
        for c in cmds:
            if c[:3] != ["sudo", "sed", "-i"] or not ("limit_" in c[3] or "max_cron" in c[3]):
                continue
            address = c[3][1:-2].replace("[[:space:]]", r"\s")  # strip "/" ... "/d"
            matched = [line for line in conf_lines if re.match(address, line)]
            self.assertEqual(len(matched), 1, f"{c[3]} must delete exactly one key, got {matched}")
            self.assertIn(matched[0].split(" = ")[0], limits)


class OdooLogrotateTests(unittest.TestCase):
    """Audit row 19: Odoo's log is rotated daily, compressed and kept for two weeks."""

    def _entry(self):
        return next(s for s in infra.MANIFEST["static_files"] if s["path"] == "/etc/logrotate.d/odoo")

    def test_rendered_file_has_the_audited_directives(self):
        text = infra.format_env(self._entry()["content"], {})
        self.assertTrue(text.startswith("/var/log/odoo/*.log {\n"), text)
        directives = {line.strip() for line in text.splitlines()}
        for wanted in ("daily", "rotate 14", "maxsize 300M", "compress", "delaycompress", "copytruncate",
                       "missingok", "notifempty"):
            self.assertIn(wanted, directives)
        self.assertNotIn("weekly", directives)
        self.assertEqual(text.count("{"), 1)
        self.assertEqual(text.count("}"), 1)

    def test_it_is_for_production_and_root_owned(self):
        entry = self._entry()
        self.assertEqual(entry["environments"], ["prod"])
        self.assertEqual((entry["owner"], entry["mode"]), ("root:root", "644"))

    def test_the_path_matches_the_log_odoo_writes(self):
        self.assertIn("/var/log/odoo/", self._entry()["content"])


class StaticFilesRenderTests(unittest.TestCase):
    """Every MANIFEST static_files entry is a str.format template; the text written to disk is the rendered one.

    Bug 2026-10-11: /etc/logrotate.d/odoo on hams1 held the raw template ("{{ ... }}") and logrotate failed for days.
    No provisioning path writes raw content (they all go through render_static_content); the file reached the box by a
    hand copy of the MANIFEST text. These tests pin the rendering and refuse a doubled brace in any rendered file."""

    LOGROTATE = (
        "/var/log/odoo/*.log {\n    daily\n    rotate 14\n    maxsize 300M\n    compress\n    delaycompress\n"
        "    copytruncate\n    missingok\n    notifempty\n}\n"
    )

    @staticmethod
    def _env_for(content):
        import string
        return {name: f"<{name}>" for _, name, _, _ in string.Formatter().parse(content) if name}

    def _entries(self):
        return [spec for spec in infra.MANIFEST["static_files"] if spec.get("content") is not None]

    def test_logrotate_odoo_renders_to_exactly_the_expected_file(self):
        # Tests [@ANCHOR: infrastructure:render_static_content]
        entry = next(s for s in infra.MANIFEST["static_files"] if s["path"] == "/etc/logrotate.d/odoo")
        self.assertEqual(infra.render_static_content(entry, {}), self.LOGROTATE)

    def test_no_rendered_entry_contains_a_doubled_brace_unless_it_opts_in(self):
        # Tests [@ANCHOR: infrastructure:render_static_content]
        checked = 0
        for spec in self._entries():
            env = self._env_for(spec["content"])
            rendered = infra.format_env(spec["content"], env)
            checked += 1
            if spec.get("allow_double_braces"):
                continue
            self.assertNotIn("{{", rendered, spec["path"])
            self.assertNotIn("}}", rendered, spec["path"])
        self.assertGreater(checked, 50)

    def test_every_rendered_entry_has_balanced_braces_unless_it_opts_out(self):
        for spec in self._entries():
            rendered = infra.format_env(spec["content"], self._env_for(spec["content"]))
            if spec.get("allow_unbalanced_braces"):
                continue
            self.assertEqual(rendered.count("{"), rendered.count("}"), spec["path"])

    def test_brace_structured_configs_have_real_single_braces_after_rendering(self):
        for spec in self._entries():
            path = spec["path"]
            if not ("/logrotate.d/" in path or "/nginx/" in path):
                continue
            rendered = infra.render_static_content(spec, self._env_for(spec["content"]))
            self.assertEqual(rendered.count("{"), rendered.count("}"), path)
            self.assertTrue(rendered.count("{") >= 1 or "/nginx/" in path, path)

    def test_render_refuses_a_doubled_brace_that_survives_formatting(self):
        # Tests [@ANCHOR: infrastructure:render_static_content]
        spec = {"path": "/etc/x", "content": "a {{{{ b\n"}
        with self.assertRaisesRegex(ValueError, "doubled brace"):
            infra.render_static_content(spec, {})
        self.assertEqual(infra.render_static_content({**spec, "allow_double_braces": True}, {}), "a {{ b\n")

    def test_provisioning_writes_the_rendered_logrotate_file_not_the_template(self):
        # Tests [@ANCHOR: infrastructure:provision_static_files]
        entry = next(s for s in infra.MANIFEST["static_files"] if s["path"] == "/etc/logrotate.d/odoo")
        with tempfile.TemporaryDirectory() as dest, \
                patch.dict(infra.MANIFEST, {"static_files": [entry]}), \
                patch.object(infra, "apply_permissions"):
            infra.provision_static_files(MagicMock(), {}, environment="prod", dest_dir=dest)
            with open(os.path.join(dest, "etc/logrotate.d/odoo"), encoding="utf-8") as handle:
                written = handle.read()
        self.assertEqual(written, self.LOGROTATE)
        self.assertNotIn("{{", written)

    def test_the_hand_install_tool_prints_the_rendered_text(self):
        import render_static_file
        self.assertEqual(render_static_file.render("/etc/logrotate.d/odoo"), self.LOGROTATE)
        with self.assertRaises(KeyError):
            render_static_file.render("/etc/no/such/file")


class OdooWorkerLimitsTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:odoo_conf_gevent_memory_limits] for the worker pool's explicit limits (audit row 16)."""

    def test_the_limits_are_the_audited_values(self):
        limits = dict(infra.ODOO_CONF_WORKER_LIMITS)
        self.assertEqual(limits["limit_memory_soft"], 2 * 1024 ** 3)
        self.assertEqual(limits["limit_memory_hard"], 4 * 1024 ** 3)
        self.assertEqual((limits["limit_time_cpu"], limits["limit_time_real"], limits["limit_time_real_cron"]),
                         (120, 240, 1800))
        self.assertEqual(limits["max_cron_threads"], 2)

    def test_soft_is_below_hard_and_a_request_cannot_outlast_a_cron_job(self):
        limits = dict(infra.ODOO_CONF_WORKER_LIMITS)
        self.assertLess(limits["limit_memory_soft"], limits["limit_memory_hard"])
        self.assertLess(limits["limit_time_cpu"], limits["limit_time_real"])
        self.assertLessEqual(limits["limit_time_real"], limits["limit_time_real_cron"])

    def test_workers_is_not_changed_by_this(self):
        self.assertNotIn("workers", dict(infra.ODOO_CONF_WORKER_LIMITS))

    def test_the_limits_are_in_the_provisioning_loop(self):
        source = inspect.getsource(infra.initialize_odoo_database)
        self.assertIn("ODOO_CONF_GEVENT_MEMORY_LIMITS + ODOO_CONF_WORKER_LIMITS", source)


class RustToolchainPackageTests(unittest.TestCase):
    def test_cargo_is_installed_by_provisioning_because_the_rust_daemon_hook_needs_it(self):
        names = [
            p.get("debian_name", p["name"])
            for p in infra.MANIFEST["apt_packages"]
            if "early_prod" in p["environments"]
        ]
        # Debian's own plain cargo (1.85) is too old for the daemons' dependencies; cargo-web is 1.96.
        self.assertIn("cargo-web", names)


class HoldOdooTests(unittest.TestCase):
    """provision_environment() is too host-dependent to execute here, so these read its source,
    like the neighbouring tests. The behaviour being pinned: with hold_odoo the database module
    install and the service smoketest (which starts Odoo and every daemon) are both skipped."""

    def test_hold_odoo_parameter_exists_and_defaults_to_false(self):
        param = inspect.signature(infra.provision_environment).parameters["hold_odoo"]
        self.assertIs(param.default, False)

    def test_hold_branch_comes_before_and_excludes_the_init_and_smoketest_calls(self):
        source = inspect.getsource(infra.provision_environment)
        hold_idx = source.index("if hold_odoo:")
        elif_idx = source.index("elif not is_isolated_ns", hold_idx)
        init_idx = source.index("initialize_odoo_database(\n", hold_idx)
        smoke_idx = source.index("run_post_provision_smoketest(\n", hold_idx)
        # The init and smoketest calls sit inside the elif of the hold check, never
        # unconditionally after it.
        self.assertLess(hold_idx, elif_idx)
        self.assertLess(elif_idx, init_idx)
        self.assertLess(init_idx, smoke_idx)

    def test_the_database_install_receives_db_name_from_env_vars(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn('db_name=env_vars.get("DB_NAME", "hams_test")', source)


class LinkedSystemdTimersAreActuallyEnabledTests(unittest.TestCase):
    """provision_environment() is too host-dependent to execute here (see this file's own
    established pattern for it), so this reads its source, like the neighbouring tests.

    Linking a unit into /etc/systemd/system with a
    bare os.symlink() leaves it in systemd's own "linked" state, not "enabled" -- [Install]
    WantedBy=timers.target is only acted on by an explicit `systemctl enable`, which this
    provisioning step never issued. Left that way, ~18 of ~20 hams.com-specific timers sit
    "linked (dead)" with zero timer-driven run history,
    silently never syncing regulator callbook data, AMSAT TLE, contest calendars, POTA/SOTA, or
    ingesting inbound support email -- visible only in `systemctl list-timers --all`."""

    def test_every_linked_timer_is_enabled_after_the_linking_loop(self):
        source = inspect.getsource(infra.provision_environment)
        link_idx = source.index('_logger.info("[*] Linking custom systemd units...")')
        enable_idx = source.index('"systemctl", "enable", unit', link_idx)
        self.assertGreater(
            enable_idx,
            link_idx,
            "the systemctl enable call must come after the symlinking loop, "
            "not before it (nothing to enable yet before units are linked)",
        )
        self.assertIn('item.endswith((".timer", ".path"))', source[link_idx:enable_idx])

    def test_enable_is_not_enable_now_to_avoid_an_immediate_first_run_stampede(self):
        # `enable --now` would force every one of ~20 daemons to run for the very first time
        # the instant this provisioning step runs -- including sensitive ones like inbound
        # support-email ingestion, which could process a real backlog and fire real
        # notification mail. Plain `enable` only wires the timer into
        # timers.target.wants/ so it fires at its own next OnCalendar tick.
        source = inspect.getsource(infra.provision_environment)
        self.assertIn('["systemctl", "enable", unit]', source)
        self.assertNotIn('["systemctl", "enable", "--now"', source)

    def test_daemon_reload_runs_before_any_enable_call(self):
        source = inspect.getsource(infra.provision_environment)
        reload_idx = source.index('["systemctl", "daemon-reload"]')
        enable_idx = source.index('"systemctl", "enable", unit')
        self.assertLess(reload_idx, enable_idx)

    def test_path_units_are_linked_and_enabled_the_same_way_as_timers(self):
        # Added 2026-10-01 alongside this codebase's first .path unit
        # (hams-pgbackrest-backup.path, ADR 0103): a .path unit is an
        # [Install] WantedBy= activation unit exactly like a .timer, with
        # the identical "linked but not enabled" footgun this whole test
        # class exists to guard against -- it must get the same explicit
        # `systemctl enable` treatment, not just the symlink.
        source = inspect.getsource(infra.provision_environment)
        link_idx = source.index('_logger.info("[*] Linking custom systemd units...")')
        self.assertIn('item.endswith((".service", ".timer", ".path"))', source[link_idx:])
        self.assertIn(
            'linked_activation_units.append(item)',
            source[link_idx:],
        )


class LoadAndPromptEnvRabbitmqUserDefaultTests(unittest.TestCase):
    def test_rmq_user_defaults_to_a_real_non_guest_service_account(self):
        # This must not default to the literal "guest" (RabbitMQ's factory-default account),
        # which daemons/adif_processor/main.py's own _require_rabbitmq_credentials
        # deliberately refuses for either RMQ_USER or RMQ_PASS -- see
        # _create_rabbitmq_user_if_missing's own docstring for the full
        # investigation. The dev box cannot catch it because adif.processor.service
        # has never been started there either.
        env_vars = {"DOMAIN": "hams.com"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertNotEqual(env_vars["RMQ_USER"], "guest")
        self.assertTrue(env_vars["RMQ_USER"], "RMQ_USER must not be empty")


class RabbitmqUserExistsTests(_SafePatchTestCase):
    def test_returns_true_when_the_user_is_present(self):
        self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(
                returncode=0,
                stdout='[\n{"user":"guest","tags":["administrator"]},\n{"user":"hams_rabbitmq","tags":[]}\n]',
            ),
        )
        self.assertTrue(infra._rabbitmq_user_exists("hams_rabbitmq"))

    def test_returns_false_when_the_user_is_absent(self):
        self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=0, stdout='[\n{"user":"guest","tags":["administrator"]}\n]'),
        )
        self.assertFalse(infra._rabbitmq_user_exists("hams_rabbitmq"))

    def test_returns_false_on_a_non_zero_exit_or_malformed_json(self):
        self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=1, stdout=""),
        )
        self.assertFalse(infra._rabbitmq_user_exists("hams_rabbitmq"))

        self.safe_patch_object(
            infra.subprocess, "run",
            return_value=MagicMock(returncode=0, stdout="not json"),
        )
        self.assertFalse(infra._rabbitmq_user_exists("hams_rabbitmq"))


class CreateRabbitmqUserIfMissingTests(_SafePatchTestCase):
    def test_refuses_to_provision_a_user_literally_named_guest(self):
        # Real bug this whole function exists to close: provisioning "guest" as
        # this project's own real service account would defeat the entire point
        # -- adif_processor's own security check specifically rejects it.
        with self.assertRaises(RuntimeError):
            infra._create_rabbitmq_user_if_missing(MagicMock(), "guest", "somepass")

    def test_adds_a_new_user_and_grants_permissions_when_absent(self):
        self.safe_patch_object(infra, "_rabbitmq_user_exists", return_value=False)
        run_cmd = MagicMock()
        infra._create_rabbitmq_user_if_missing(run_cmd, "hams_rabbitmq", "realpass123")

        calls = [c.args[0] for c in run_cmd.call_args_list]
        self.assertIn(["rabbitmqctl", "add_user", "hams_rabbitmq", "realpass123"], calls)
        self.assertNotIn(["rabbitmqctl", "change_password", "hams_rabbitmq", "realpass123"], calls)
        self.assertIn(
            ["rabbitmqctl", "set_permissions", "-p", "/", "hams_rabbitmq", ".*", ".*", ".*"],
            calls,
        )

    def test_changes_the_password_and_re_grants_permissions_when_already_present(self):
        self.safe_patch_object(infra, "_rabbitmq_user_exists", return_value=True)
        run_cmd = MagicMock()
        infra._create_rabbitmq_user_if_missing(run_cmd, "hams_rabbitmq", "realpass123")

        calls = [c.args[0] for c in run_cmd.call_args_list]
        self.assertIn(["rabbitmqctl", "change_password", "hams_rabbitmq", "realpass123"], calls)
        self.assertNotIn(["rabbitmqctl", "add_user", "hams_rabbitmq", "realpass123"], calls)
        self.assertIn(
            ["rabbitmqctl", "set_permissions", "-p", "/", "hams_rabbitmq", ".*", ".*", ".*"],
            calls,
        )


class RabbitmqGuestDefaultRemovedTests(unittest.TestCase):
    """provision_environment() applies MANIFEST["env_defaults"] with setdefault() BEFORE
    load_and_prompt_env(); a guest/guest entry there pre-empted the real production defaults."""

    def test_env_defaults_carry_no_rabbitmq_credentials(self):
        self.assertNotIn("RMQ_USER", infra.MANIFEST["env_defaults"])
        self.assertNotIn("RMQ_PASS", infra.MANIFEST["env_defaults"])

    def test_production_env_after_env_defaults_gets_the_real_account_and_a_generated_password(self):
        # The exact order provision_environment() uses.
        env_vars = {"DOMAIN": "hams.com", "CLOUDFLARE_ZONE_ID": "none"}
        for k, v in infra.MANIFEST["env_defaults"].items():
            env_vars.setdefault(k, v)
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["RMQ_USER"], "hams_rabbitmq")
        self.assertNotEqual(env_vars["RMQ_PASS"], "guest")
        self.assertGreaterEqual(len(env_vars["RMQ_PASS"]), 32)

    def test_test_env_keeps_the_private_brokers_factory_account(self):
        env_vars = {"HAMS_ISOLATED_NS": "1"}
        for k, v in infra.MANIFEST["env_defaults"].items():
            env_vars.setdefault(k, v)
        infra.load_and_prompt_env(env_vars, is_test=True)
        self.assertEqual((env_vars["RMQ_USER"], env_vars["RMQ_PASS"]), ("guest", "guest"))

    def test_a_test_host_with_its_own_broker_gets_a_real_account_the_daemons_accept(self):
        # Tests [@ANCHOR: infrastructure:_set_test_rabbitmq_credentials]
        # provision.py --test on a VM: adif.processor refuses guest/guest, so the env files must not carry it.
        with patch.dict(os.environ):
            os.environ.pop("HAMS_ISOLATED_NS", None)
            env_vars = {}
            infra._set_test_rabbitmq_credentials(env_vars)
        self.assertEqual(env_vars["RMQ_USER"], "hams_rabbitmq")
        self.assertNotEqual(env_vars["RMQ_PASS"], "guest")
        self.assertGreaterEqual(len(env_vars["RMQ_PASS"]), 32)

    def test_guest_left_in_the_env_files_by_an_earlier_run_is_replaced_and_a_real_account_is_kept(self):
        # Tests [@ANCHOR: infrastructure:_set_test_rabbitmq_credentials]
        with patch.dict(os.environ):
            os.environ.pop("HAMS_ISOLATED_NS", None)
            stale = {"RMQ_USER": "guest", "RMQ_PASS": "guest"}
            infra._set_test_rabbitmq_credentials(stale)
            kept = {"RMQ_USER": "svc", "RMQ_PASS": "s3cret-value"}
            infra._set_test_rabbitmq_credentials(kept)
        self.assertEqual(stale["RMQ_USER"], "hams_rabbitmq")
        self.assertNotEqual(stale["RMQ_PASS"], "guest")
        self.assertEqual((kept["RMQ_USER"], kept["RMQ_PASS"]), ("svc", "s3cret-value"))

    def test_the_isolated_namespace_is_recognised_from_the_process_environment_too(self):
        # Tests [@ANCHOR: infrastructure:_set_test_rabbitmq_credentials]
        with patch.dict(os.environ, {"HAMS_ISOLATED_NS": "1"}):
            env_vars = {}
            infra._set_test_rabbitmq_credentials(env_vars)
        self.assertEqual((env_vars["RMQ_USER"], env_vars["RMQ_PASS"]), ("guest", "guest"))


class DeleteRabbitmqGuestUserTests(_SafePatchTestCase):
    def test_deletes_guest_when_present(self):
        # Tests [@ANCHOR: infrastructure:_delete_rabbitmq_guest_user_if_present]
        self.safe_patch_object(infra, "_rabbitmq_user_exists", side_effect=lambda user: user == "guest")
        run_cmd = MagicMock()
        infra._delete_rabbitmq_guest_user_if_present(run_cmd)
        run_cmd.assert_called_once_with(["rabbitmqctl", "delete_user", "guest"])

    def test_does_nothing_when_guest_is_already_gone(self):
        self.safe_patch_object(infra, "_rabbitmq_user_exists", return_value=False)
        run_cmd = MagicMock()
        infra._delete_rabbitmq_guest_user_if_present(run_cmd)
        run_cmd.assert_not_called()

    def test_provisioning_deletes_guest_only_for_production_and_only_after_the_real_account(self):
        source = inspect.getsource(infra.provision_environment)
        create_idx = source.index("_create_rabbitmq_user_if_missing(run_cmd_func, rmq_user, rmq_pass)")
        guard_idx = source.index("if not is_test:", create_idx)
        delete_idx = source.index("_delete_rabbitmq_guest_user_if_present(run_cmd_func)")
        self.assertLess(create_idx, guard_idx)
        self.assertLess(guard_idx, delete_idx)


class EnsureLineInFileTests(_SafePatchTestCase):
    def test_appends_once_and_is_idempotent(self):
        # Tests [@ANCHOR: infrastructure:_ensure_line_in_file]
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "rabbitmq-env.conf")
            with open(path, "w") as f:
                f.write("# comment\n#NODE_IP_ADDRESS=127.0.0.1")  # no trailing newline
            self.assertTrue(infra._ensure_line_in_file(path, "NODE_IP_ADDRESS=127.0.0.1"))
            self.assertFalse(infra._ensure_line_in_file(path, "NODE_IP_ADDRESS=127.0.0.1"))
            with open(path) as f:
                lines = f.read().splitlines()
            self.assertEqual(lines, ["# comment", "#NODE_IP_ADDRESS=127.0.0.1", "NODE_IP_ADDRESS=127.0.0.1"])

    def test_creates_a_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "new.conf")
            self.assertTrue(infra._ensure_line_in_file(path, "include /etc/redis/hams-acl.conf"))
            with open(path) as f:
                self.assertEqual(f.read(), "include /etc/redis/hams-acl.conf\n")

    def test_rabbitmq_env_conf_is_no_longer_appended_blindly(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn('"/etc/rabbitmq/rabbitmq-env.conf", "NODE_IP_ADDRESS=127.0.0.1"', source)
        self.assertIn("rabbitmq_conf_changed = _ensure_line_in_file(", source)
        self.assertNotIn('open("/etc/rabbitmq/rabbitmq-env.conf", "a")', source)


class RedisAclTests(_SafePatchTestCase):
    def test_production_env_gets_redis_credentials_and_a_matching_url(self):
        # Tests [@ANCHOR: infrastructure:redis_url]
        env_vars = {"DOMAIN": "hams.com", "CLOUDFLARE_ZONE_ID": "none"}
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["REDIS_USERNAME"], "hams_redis")
        self.assertGreaterEqual(len(env_vars["REDIS_PASSWORD"]), 32)
        self.assertEqual(
            env_vars["REDIS_URL"],
            f"redis://hams_redis:{env_vars['REDIS_PASSWORD']}@redis:6379/0",
        )

    def test_an_existing_password_is_kept_and_the_url_follows_it(self):
        env_vars = {
            "DOMAIN": "hams.com", "CLOUDFLARE_ZONE_ID": "none",
            "REDIS_PASSWORD": "p@ss/word", "REDIS_URL": "redis://stale@redis:6379/0",
        }
        infra.load_and_prompt_env(env_vars, is_test=False)
        self.assertEqual(env_vars["REDIS_PASSWORD"], "p@ss/word")
        self.assertEqual(env_vars["REDIS_URL"], "redis://hams_redis:p%40ss%2Fword@redis:6379/0")

    def test_test_env_gets_no_redis_credentials(self):
        env_vars = {}
        infra.load_and_prompt_env(env_vars, is_test=True)
        self.assertNotIn("REDIS_PASSWORD", env_vars)
        self.assertNotIn("REDIS_USERNAME", env_vars)

    def test_redis_env_file_carries_the_credentials(self):
        self.assertEqual(
            infra.MANIFEST["env_groups"]["redis.env"],
            ["REDIS_HOST", "REDIS_PORT", "REDIS_USERNAME", "REDIS_PASSWORD", "REDIS_URL"],
        )

    def test_acl_fragment_turns_default_off_and_stores_only_a_hash(self):
        # Tests [@ANCHOR: infrastructure:_redis_acl_include_content]
        content = infra._redis_acl_include_content("hams_redis", "secretvalue")
        digest = hashlib.sha256(b"secretvalue").hexdigest()
        lines = [line for line in content.splitlines() if not line.startswith("#")]
        self.assertEqual(
            lines,
            [
                "user default off resetpass resetkeys resetchannels -@all",
                f"user hams_redis on #{digest} ~* &* +@all",
            ],
        )
        self.assertNotIn("secretvalue", content)

    def test_write_include_creates_fragment_and_include_line_idempotently(self):
        # Tests [@ANCHOR: infrastructure:_write_redis_acl_include]
        self.safe_patch_object(infra, "apply_permissions")
        with tempfile.TemporaryDirectory() as directory:
            conf = os.path.join(directory, "redis.conf")
            include = os.path.join(directory, "hams-acl.conf")
            with open(conf, "w") as f:
                f.write("bind 127.0.0.1 -::1\n")
            env_vars = {"REDIS_USERNAME": "hams_redis", "REDIS_PASSWORD": "pw"}
            infra._write_redis_acl_include(env_vars, conf, include)
            infra._write_redis_acl_include(env_vars, conf, include)
            with open(conf) as f:
                self.assertEqual(f.read().splitlines(), ["bind 127.0.0.1 -::1", f"include {include}"])
            with open(include) as f:
                self.assertEqual(f.read(), infra._redis_acl_include_content("hams_redis", "pw"))
            self.assertEqual(os.stat(include).st_mode & 0o777, 0o640)
        infra.apply_permissions.assert_called_with(include, "redis:redis", 0o640)

    def test_write_include_refuses_missing_or_default_credentials(self):
        for env_vars in ({}, {"REDIS_USERNAME": "hams_redis"}, {"REDIS_USERNAME": "default", "REDIS_PASSWORD": "pw"}):
            with self.subTest(env_vars=env_vars), self.assertRaises(RuntimeError):
                infra._write_redis_acl_include(env_vars, "/nonexistent/redis.conf", "/nonexistent/acl.conf")

    def test_provisioning_applies_the_acl_for_production_only(self):
        source = inspect.getsource(infra.provision_environment)
        call_idx = source.index("_write_redis_acl_include(env_vars)")
        guard = source.rfind("if not is_test:", 0, call_idx)
        self.assertNotEqual(guard, -1)
        self.assertNotIn("is_test", source[guard + len("if not is_test:"):call_idx])


class AptPackagesManifestTests(unittest.TestCase):
    def test_python3_fitz_is_installed_for_ham_onboardings_real_external_dependency(self):
        # A real, previously-masked missing dependency on a genuinely fresh
        # Raspberry Pi 500: ham_onboarding/__manifest__.py declares a real external Python
        # dependency on `fitz` (PyMuPDF's import name), but this project's own
        # apt_packages MANIFEST never installed the package that provides it --
        # `odoo -i ham_onboarding` fails on a fresh box with "external
        # dependency is not met: fitz". The dev box cannot catch it because it
        # already has python3-pymupdf/python3-fitz installed incidentally from
        # unrelated prior work. This is a narrow regression guard for this one
        # real finding, not a general manifest-vs-apt-packages cross-checker
        # (a real, separate, larger undertaking -- most external_dependencies
        # entries don't share their apt package's name 1:1, e.g. "yaml" vs
        # "python3-yaml", so a general check needs a real name-mapping table,
        # not attempted here).
        fitz_entries = [
            pkg for pkg in infra.MANIFEST["apt_packages"]
            if pkg.get("debian_name") == "python3-fitz"
        ]
        self.assertTrue(
            fitz_entries,
            "expected an apt_packages MANIFEST entry installing python3-fitz "
            "for ham_onboarding's real fitz/PyMuPDF dependency",
        )
        self.assertIn("early_prod", fitz_entries[0]["environments"])

    def test_python3_dotenv_is_installed_for_distributed_redis_caches_external_dependency(self):
        # distributed_redis_cache's manifest declares python-dotenv as an external dependency, so
        # Odoo will not install that module without it. The first real release provision on a
        # fresh production server (2026-09-21) failed here because nothing installed it.
        entries = [
            pkg for pkg in infra.MANIFEST["apt_packages"]
            if pkg.get("debian_name") == "python3-dotenv"
        ]
        self.assertTrue(entries, "expected an apt_packages MANIFEST entry installing python3-dotenv")
        self.assertIn("early_prod", entries[0]["environments"])

    def test_python3_feedparser_is_installed_for_wa7bnm_contest_syncs_real_runtime_dependency(self):
        # wa7bnm_contest_sync.py's `import feedparser` is a module-level,
        # unconditional import in real daemon code, not test code --
        # confirmed live on hams1, 2026-09-22:
        # wa7bnm.contest.sync.service crashed with ModuleNotFoundError on
        # every run, because feedparser had only ever been installed under
        # `if is_test:` further down in provision_environment() (grouped
        # there with other daemons' genuinely test-only dependencies).
        entries = [
            pkg for pkg in infra.MANIFEST["apt_packages"]
            if pkg.get("debian_name") == "python3-feedparser"
        ]
        self.assertTrue(
            entries,
            "expected an apt_packages MANIFEST entry installing python3-feedparser "
            "for wa7bnm_contest_sync.py's real feedparser dependency",
        )
        self.assertIn("early_prod", entries[0]["environments"])

    def test_python3_aiohttp_is_installed_for_adif_ingress_and_gdpr_csv_exports_real_runtime_dependency(self):
        # The same miscategorization as the feedparser test above, behind an
        # intermittent adif-ingress aiohttp ModuleNotFoundError crash loop:
        # daemons/adif_ingress/main.py and daemons/gdpr_csv_export/main.py both do
        # a real, unconditional module-level `import aiohttp` / `from aiohttp import web`, but
        # this package had only ever been installed under `if is_test:` further down in
        # provision_environment() (grouped there with other daemons' genuinely test-only
        # dependencies). With no `early_prod` entry, a fresh/re-provisioning run never
        # guaranteed this package was present before adif.ingress.service (Restart=always,
        # WantedBy=multi-user.target) first tried to start -- explaining the observed
        # intermittent ModuleNotFoundError crash loop on boot.
        entries = [
            pkg for pkg in infra.MANIFEST["apt_packages"]
            if pkg.get("debian_name") == "python3-aiohttp"
        ]
        self.assertTrue(
            entries,
            "expected an apt_packages MANIFEST entry installing python3-aiohttp "
            "for adif_ingress/main.py's and gdpr_csv_export/main.py's real aiohttp dependency",
        )
        self.assertIn("early_prod", entries[0]["environments"])

    def test_adif_ingress_waits_for_its_own_aiohttp_dependency_before_execstart(self):
        # Defense in depth alongside the MANIFEST fix above: adif.ingress.service's own
        # ExecStart crashes with ModuleNotFoundError before main() runs anything if aiohttp
        # is ever transiently unavailable for any reason (a regression in the fix above, a
        # future unattended-upgrades operation mid-flight, etc). Unlike this unit's siblings
        # (adif.processor.service, gdpr.csv.export.service), it previously had no
        # ExecStartPre resource check at all. This pins that it now retries the one real
        # dependency that actually crashed in production, bounded, before ExecStart ever runs.
        entry = next(
            item for item in infra.MANIFEST["static_files"]
            if item.get("path") == "/opt/hams/systemd/adif.ingress.service"
        )
        text = infra.format_env(entry["content"], {})
        pre_line = next(
            line for line in text.splitlines() if line.startswith("ExecStartPre=")
        )
        self.assertIn("import aiohttp", pre_line)
        exec_start_index = text.index("\nExecStart=")
        self.assertLess(text.index(pre_line), exec_start_index)

    def test_awscli_is_installed_for_ses_inbound_mail_ingests_real_runtime_dependency(self):
        # Real gap on hams1: daemons/ses_inbound_mail_ingest/main.py
        # shells out to the `aws` CLI, but nothing in this MANIFEST ever installed it --
        # ses.inbound.mail.ingest.service crashed with an unhandled FileNotFoundError
        # ('aws' not found), before any of the daemon's own logging ran, which is why
        # journalctl showed zero entries for the unit despite StandardError=journal.
        entries = [
            pkg for pkg in infra.MANIFEST["apt_packages"]
            if pkg.get("debian_name") == "awscli"
        ]
        self.assertTrue(
            entries,
            "expected an apt_packages MANIFEST entry installing awscli for "
            "ses_inbound_mail_ingest's real `aws` CLI dependency",
        )
        self.assertIn("early_prod", entries[0]["environments"])


class StaticFilesEntriesHaveContentTests(unittest.TestCase):
    """Regression test for a real production incident, 2026-09-23: three
    MANIFEST["static_files"] entries (/var/lib/powerdns, /var/lib/powerdns/
    callbook, /opt/hams/hamcall) had none of content/src/url -- they were
    directory-only declarations, meant for MANIFEST["directories"], sitting
    in the wrong list. provision_static_files() iterates every entry in
    "static_files" and, finding none of those three keys, falls through to
    its own "write file content" branch and calls os.open() on the path --
    which crashed with IsADirectoryError the moment any of those three
    paths already existed as a real directory (which, in production, they
    always do -- each is created by a package's own postinst or a daemon's
    own setup before this ever runs). Each of the three was a path that crashed
    a real provisioning run (found by running provision.py against hams1) until
    this check covered it. Every entry in "static_files" must declare one
    of content/src/url -- a directory-only entry belongs in "directories"
    instead."""

    def test_every_static_files_entry_declares_content_src_or_url(self):
        missing = [
            entry["path"] for entry in infra.MANIFEST["static_files"]
            if not any(k in entry for k in ("content", "src", "url"))
        ]
        self.assertEqual(
            missing, [],
            f"static_files entries with none of content/src/url (belong in "
            f"'directories' instead): {missing}",
        )


class Pi500FccUlsSyncManifestTests(unittest.TestCase):
    """pi500-1's real, currently-working fcc.uls.sync.service/.timer used to exist only as
    hand-edited files on that one physical machine, with nothing in version control to
    reconstruct them from if the box were ever reprovisioned. Confirms the real content (pulled
    directly from /etc/systemd/system/ on pi500-1) is captured, and that it is
    tagged with its own "pi500-1" environment -- never "prod"/"test" -- so provision_environment()
    (default environment="prod") never touches it unless something explicitly targets pi500-1."""

    def _pi500_entries(self):
        return [
            entry for entry in infra.MANIFEST["static_files"]
            if entry["path"] in (
                "/etc/systemd/system/fcc.uls.sync.service",
                "/etc/systemd/system/fcc.uls.sync.timer",
            )
        ]

    def test_both_the_real_service_and_timer_are_captured(self):
        paths = {entry["path"] for entry in self._pi500_entries()}
        self.assertEqual(
            paths,
            {"/etc/systemd/system/fcc.uls.sync.service", "/etc/systemd/system/fcc.uls.sync.timer"},
            "expected both the real, live fcc.uls.sync.service and .timer as captured in git",
        )

    def test_both_are_tagged_pi500_1_only_not_prod_or_test(self):
        for entry in self._pi500_entries():
            with self.subTest(path=entry["path"]):
                self.assertEqual(
                    entry["environments"], ["pi500-1"],
                    "must be scoped to its own environment, never prod/test -- provisioning a "
                    "real production or test box must never accidentally lay down pi500-1's "
                    "own residential-egress-path unit file",
                )

    def test_service_content_matches_the_real_deployment_shape(self):
        service = next(
            e for e in self._pi500_entries() if e["path"].endswith("fcc.uls.sync.service")
        )
        content = service["content"]
        # The real, currently-working deployment's own distinguishing features, as read from the
        # live machine: the venv-based ExecStart (not system Python), the
        # UMask=0002 setting, and the residential
        # ODOO_URL pointing at the real production site rather than a local address.
        self.assertIn("UMask=0002", content)
        self.assertIn(
            "/opt/hams/daemons/fcc_uls_sync/.venv/bin/python3", content,
            "must use the real venv interpreter, not system /usr/bin/python3 -- that was the "
            "OLD, stale deployment shape this entry replaces",
        )
        self.assertIn('Environment="ODOO_URL=https://hams.com"', content)

    def test_service_names_its_registry_for_remote_self_rotation(self):
        # hams1's Odoo cannot write pi500-1's key file. Without this variable the daemon
        # never rotates its own key, and hams1's 59-day cron would revoke it instead
        # (a known open item).
        service = next(
            e for e in self._pi500_entries() if e["path"].endswith("fcc.uls.sync.service")
        )
        self.assertIn(
            'Environment="ODOO_KEY_SELF_ROTATE_DAEMON=FCC ULS Sync (pi500-1)"',
            service["content"],
        )

    def test_timer_content_matches_the_real_deployment_shape(self):
        timer = next(e for e in self._pi500_entries() if e["path"].endswith("fcc.uls.sync.timer"))
        self.assertIn("OnCalendar=*-*-* 05:00:00", timer["content"])


class ClaudeWrapperCiOauthTokenTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:claude_wrapper_ci_oauth_token]

    The two Claude CLI wrapper scripts prefer a
    provisioned `~/.claude/ci_oauth_token` as CLAUDE_CODE_OAUTH_TOKEN; a drifted MANIFEST copy
    would be restored by a re-provisioning run and revert that. These run the real rendered
    MANIFEST content (what provision_static_files() writes to disk) under bash, with only the
    account's home path redirected to a temp dir so it can run off-box, and a stand-in `claude`
    that reports what it was given."""

    ACCOUNTS = ("hams_ai_agent", "hams_event_agent")

    def _rendered(self, account):
        path = f"/usr/local/sbin/run-hams-{account.removeprefix('hams_').replace('_', '-')}-claude.sh"
        entry = next(e for e in infra.MANIFEST["static_files"] if e["path"] == path)
        self.assertEqual((entry["owner"], entry["mode"], entry["environments"]), ("root:root", "755", ["prod"]))
        return infra.format_env(entry["content"], {})

    def _run(self, account, token_text):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, account)
            os.makedirs(os.path.join(home, ".claude"))
            os.makedirs(os.path.join(home, ".local", "bin"))
            fake = os.path.join(home, ".local", "bin", "claude")
            with open(fake, "w") as f:
                f.write('#!/bin/bash\necho "cwd=$PWD"\necho "home=$HOME"\n'
                        'echo "token=${CLAUDE_CODE_OAUTH_TOKEN-UNSET}"\necho "args=$*"\n')
            os.chmod(fake, 0o755)
            if token_text is not None:
                with open(os.path.join(home, ".claude", "ci_oauth_token"), "w") as f:
                    f.write(token_text)
            script = self._rendered(account).replace(f"{infra.ACCOUNT_HOME_PARENT}/{account}", home)
            env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}
            out = subprocess.run(
                ["bash", "-c", script, "wrapper", "-p", "hi"],
                capture_output=True, text=True, check=True, env=env, cwd=tmp,
            ).stdout
            return dict(line.split("=", 1) for line in out.splitlines()), home

    def test_content_survives_format_env_unchanged(self):
        for account in self.ACCOUNTS:
            with self.subTest(account=account):
                self.assertIn("ci_oauth_token", self._rendered(account))

    def test_a_provisioned_token_file_is_exported(self):
        for account in self.ACCOUNTS:
            with self.subTest(account=account):
                seen, home = self._run(account, "tok-from-file\n")
                self.assertEqual(seen["token"], "tok-from-file")
                self.assertEqual((seen["cwd"], seen["home"], seen["args"]), (home, home, "-p hi"))

    def test_no_token_file_or_an_empty_one_keeps_the_old_behavior(self):
        for account in self.ACCOUNTS:
            for token_text in (None, ""):
                with self.subTest(account=account, token_text=token_text):
                    seen, home = self._run(account, token_text)
                    self.assertEqual(seen["token"], "UNSET")
                    self.assertEqual((seen["cwd"], seen["home"]), (home, home))


class CrawlClaudeWrapperTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:crawl_claude_wrapper_pins_sandbox]

    Review M6 (2026-10-24): the club crawl account's sudo grant ran a wrapper that execs `claude "$@"`, so the
    no-tools sandbox was only the caller's argv. The crawl's wrapper pins it. Runs the rendered MANIFEST content under
    bash with the account home redirected to a temp dir and a stand-in `claude` that reports its arguments."""

    PATH = "/usr/local/sbin/run-hams-crawl-claude.sh"
    # What the deployed crawl daemons send today (daemons/club_registry_recrawl/repeater_recrawl.py CLAUDE_COMMAND, plus
    # club_crawl's --effort).
    DAEMON_ARGV = ["-p", "--output-format", "json", "--tools", "", "--strict-mcp-config",
                   "--permission-mode", "bypassPermissions", "--model", "sonnet", "--effort", "low"]
    PINNED = '-p --output-format json --tools  --strict-mcp-config --model sonnet'

    def _rendered(self):
        entry = next(e for e in infra.MANIFEST["static_files"] if e["path"] == self.PATH)
        self.assertEqual((entry["owner"], entry["mode"], entry["environments"]), ("root:root", "755", ["prod"]))
        return infra.format_env(entry["content"], {})

    def _run(self, argv):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "hams_ai_agent")
            os.makedirs(os.path.join(home, ".claude"))
            os.makedirs(os.path.join(home, ".local", "bin"))
            fake = os.path.join(home, ".local", "bin", "claude")
            with open(fake, "w") as f:
                f.write('#!/bin/bash\necho "args=$*"\necho "count=$#"\n')
            os.chmod(fake, 0o755)
            script = self._rendered().replace(f"{infra.ACCOUNT_HOME_PARENT}/hams_ai_agent", home)
            return subprocess.run(["bash", "-c", script, "wrapper", *[a.replace(f"{infra.ACCOUNT_HOME_PARENT}/hams_ai_agent", home) for a in argv]], capture_output=True, text=True, cwd=tmp)

    # [@ANCHOR: infrastructure:test_crawl_claude_wrapper_pins_sandbox]
    def test_the_daemons_argv_runs_the_pinned_sandbox_without_bypass_permissions(self):
        done = self._run(self.DAEMON_ARGV)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"args={self.PINNED} --effort low", done.stdout)
        self.assertNotIn("bypassPermissions", done.stdout)
        self.assertNotIn("--permission-mode", done.stdout)
        # The daemon's argv after its own change (no --permission-mode) runs the same command.
        without = [a for a in self.DAEMON_ARGV if a not in ("--permission-mode", "bypassPermissions")]
        self.assertEqual(self._run(without).stdout, done.stdout)

    def test_version_alone_is_allowed(self):
        done = self._run(["--version"])
        self.assertEqual((done.returncode, done.stdout.splitlines()[0]), (0, "args=--version"))

    def test_any_other_argument_is_refused_before_the_cli_starts(self):
        for extra in (["--dangerously-skip-permissions"], ["--tools", "Bash"], ["--mcp-config", "/tmp/x.json"],
                      ["--permission-mode", "acceptEdits"], ["--model", "../../bin/sh"], ["--effort", "ultra"],
                      ["--output-format", "stream-json"], ["write a file"], ["--allowedTools", "Bash"],
                      ["--settings", "/tmp/s.json"], ["--model"], ["--add-dir", "/"]):
            with self.subTest(extra=extra):
                done = self._run(self.DAEMON_ARGV + extra)
                self.assertEqual(done.returncode, 64, done.stdout)
                self.assertNotIn("args=", done.stdout)
                self.assertIn("argument not allowed", done.stderr)
        done = self._run(["--version", "--tools", "Bash"])
        self.assertEqual(done.returncode, 64)

    def test_the_crawl_account_may_run_only_this_wrapper(self):
        grant = next(e for e in infra.MANIFEST["static_files"] if e["path"] == "/etc/sudoers.d/club-crawl-claude-sandbox")
        self.assertEqual(grant["content"], "hamsd_club_crawl ALL=(hams_ai_agent) NOPASSWD: /usr/local/sbin/run-hams-crawl-claude.sh\n")
        for entry in infra.MANIFEST["static_files"]:
            if entry["path"].startswith("/etc/sudoers.d/") and entry["path"] != grant["path"]:
                self.assertNotIn("hamsd_club_crawl", entry.get("content") or "", entry["path"])


class ClubCrawlCapacityTests(unittest.TestCase):
    """The club crawl runs twice a day for 1000 sites and 800 model calls a day (a backlog of overdue sites made clubs wait days)."""

    def _file(self, path):
        return next(e for e in infra.MANIFEST["static_files"] if e["path"] == path)["content"]

    def test_the_unit_asks_for_a_thousand_sites_a_day_in_runs_the_timeout_allows(self):
        unit = self._file("/opt/hams/systemd/club.crawl.service")
        args = re.search(r'DAEMON_ARGS=([^"]+)"', unit).group(1)
        self.assertIn("--max-sites=500 --max-sites-per-day=1000 ", args + " ")
        self.assertIn("--max-model-calls-per-run=400 --max-model-calls-per-day=800", args)
        hours = int(re.search(r"^TimeoutStartSec=(\d+)h$", unit, re.M).group(1))
        timer = self._file("/opt/hams/systemd/club.crawl.timer")
        slots = re.findall(r"^OnCalendar=\*-\*-\* (\d\d):(\d\d):00$", timer, re.M)
        self.assertEqual(len(slots), 2)
        gap = (int(slots[1][0]) - int(slots[0][0])) % 24
        # A worst-case run, plus the timer's 10 minute random delay, ends before the next slot opens.
        self.assertLess(hours + 1 / 6, min(gap, 24 - gap))


class TriageClaudeWrapperTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:triage_claude_wrapper_pins_sandbox]

    The ticket triage account's sudo grant used to run the general wrapper (`claude "$@"`), so the no-tools,
    triage-MCP-only sandbox was only the caller's argv. The triage wrapper pins it. Runs the rendered MANIFEST
    content under bash with a stand-in `claude` that reports its arguments."""

    PATH = "/usr/local/sbin/run-hams-triage-claude.sh"
    MCP = f"{infra.ACCOUNT_HOME_PARENT}/hams_ai_agent/.claude/mcp_config.json"
    # daemons/ticket_triage_agent/main.py CLAUDE_COMMAND after the sudo part.
    DAEMON_ARGV = ["-p", "--output-format", "json", "--mcp-config", MCP, "--strict-mcp-config", "--tools", "",
                   "--permission-mode", "bypassPermissions", "--model", "sonnet"]

    def _run(self, argv):
        entry = next(e for e in infra.MANIFEST["static_files"] if e["path"] == self.PATH)
        self.assertEqual((entry["owner"], entry["mode"], entry["environments"]), ("root:root", "755", ["prod"]))
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "hams_ai_agent")
            os.makedirs(os.path.join(home, ".claude"))
            os.makedirs(os.path.join(home, ".local", "bin"))
            fake = os.path.join(home, ".local", "bin", "claude")
            with open(fake, "w") as f:
                f.write('#!/bin/bash\necho "args=$*"\n')
            os.chmod(fake, 0o755)
            script = infra.format_env(entry["content"], {}).replace(f"{infra.ACCOUNT_HOME_PARENT}/hams_ai_agent", home)
            result = subprocess.run(["bash", "-c", script, "wrapper", *[a.replace(f"{infra.ACCOUNT_HOME_PARENT}/hams_ai_agent", home) for a in argv]], capture_output=True, text=True, cwd=tmp)
            return result, home

    # [@ANCHOR: infrastructure:test_triage_claude_wrapper_pins_sandbox]
    def test_the_daemons_argv_runs_the_pinned_sandbox(self):
        done, home = self._run(self.DAEMON_ARGV)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            done.stdout.strip(),
            f"args=-p --output-format json --mcp-config {home}/.claude/mcp_config.json --strict-mcp-config --tools  "
            "--permission-mode bypassPermissions --model sonnet",
        )

    def test_version_alone_is_allowed(self):
        done, _home = self._run(["--version"])
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "args=--version"))

    def test_any_other_argument_is_refused_before_the_cli_starts(self):
        for extra in (["--dangerously-skip-permissions"], ["--tools", "Bash"], ["--mcp-config", "/tmp/x.json"],
                      ["--permission-mode", "acceptEdits"], ["--model", "../../bin/sh"], ["--allowedTools", "Bash"],
                      ["--output-format", "stream-json"], ["write a file"], ["--settings", "/tmp/s.json"],
                      ["--add-dir", "/"], ["--model"]):
            with self.subTest(extra=extra):
                done, _home = self._run(self.DAEMON_ARGV + extra)
                self.assertEqual(done.returncode, 64, done.stdout)
                self.assertNotIn("args=", done.stdout)
        done, _home = self._run(["--version", "--tools", "Bash"])
        self.assertEqual(done.returncode, 64)
        done, _home = self._run(["--mcp-config", "/tmp/other.json"] + self.DAEMON_ARGV[:3])
        self.assertEqual(done.returncode, 64)

    def test_the_triage_account_may_run_only_this_wrapper_as_the_agent(self):
        grant = next(e for e in infra.MANIFEST["static_files"] if e["path"] == "/etc/sudoers.d/ticket-triage-claude-sandbox")
        self.assertEqual(grant["content"], "hamsd_ticket_triage ALL=(hams_ai_agent) NOPASSWD: /usr/local/sbin/run-hams-triage-claude.sh\n")


class EventClaudeWrapperTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:event_claude_wrapper_pins_sandbox]

    The event enrichment account's (and odoo's) sudo grant used to run the general wrapper (`claude "$@"`), so the
    no-tools, enrichment-MCP-only sandbox was only the caller's argv. The event wrapper pins it. Runs the rendered MANIFEST
    content under bash with a stand-in `claude` that reports its arguments."""

    PATH = "/usr/local/sbin/run-hams-event-claude.sh"
    MCP = f"{infra.ACCOUNT_HOME_PARENT}/hams_event_agent/.claude/mcp_config.json"
    # daemons/event_ai_enrichment/main.py CLAUDE_COMMAND after the sudo part.
    DAEMON_ARGV = ["-p", "--output-format", "json", "--mcp-config", MCP, "--strict-mcp-config", "--tools", "",
                   "--permission-mode", "bypassPermissions", "--model", "sonnet"]

    def _run(self, argv):
        entry = next(e for e in infra.MANIFEST["static_files"] if e["path"] == self.PATH)
        self.assertEqual((entry["owner"], entry["mode"], entry["environments"]), ("root:root", "755", ["prod"]))
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "hams_event_agent")
            os.makedirs(os.path.join(home, ".claude"))
            os.makedirs(os.path.join(home, ".local", "bin"))
            fake = os.path.join(home, ".local", "bin", "claude")
            with open(fake, "w") as f:
                f.write('#!/bin/bash\necho "args=$*"\n')
            os.chmod(fake, 0o755)
            script = infra.format_env(entry["content"], {}).replace(f"{infra.ACCOUNT_HOME_PARENT}/hams_event_agent", home)
            result = subprocess.run(["bash", "-c", script, "wrapper", *[a.replace(f"{infra.ACCOUNT_HOME_PARENT}/hams_event_agent", home) for a in argv]], capture_output=True, text=True, cwd=tmp)
            return result, home

    # [@ANCHOR: infrastructure:test_event_claude_wrapper_pins_sandbox]
    def test_the_daemons_argv_runs_the_pinned_sandbox(self):
        done, home = self._run(self.DAEMON_ARGV)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            done.stdout.strip(),
            f"args=-p --output-format json --mcp-config {home}/.claude/mcp_config.json --strict-mcp-config --tools  "
            "--permission-mode bypassPermissions --model sonnet",
        )

    def test_the_organizer_backfill_may_pass_the_inline_empty_config_and_nothing_else_inline(self):
        argv = [("{\"mcpServers\":{}}" if a == self.MCP else a) for a in self.DAEMON_ARGV]
        done, _home = self._run(argv)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('--mcp-config {"mcpServers":{}} --strict-mcp-config', done.stdout)
        done, _home = self._run([("{\"mcpServers\":{\"x\":{\"command\":\"/bin/sh\"}}}" if a == self.MCP else a) for a in self.DAEMON_ARGV])
        self.assertEqual(done.returncode, 64)

    def test_version_alone_is_allowed(self):
        done, _home = self._run(["--version"])
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "args=--version"))

    def test_any_other_argument_is_refused_before_the_cli_starts(self):
        for extra in (["--dangerously-skip-permissions"], ["--tools", "Bash"], ["--mcp-config", "/tmp/x.json"],
                      ["--permission-mode", "acceptEdits"], ["--model", "../../bin/sh"], ["--allowedTools", "Bash"],
                      ["--output-format", "stream-json"], ["write a file"], ["--settings", "/tmp/s.json"],
                      ["--add-dir", "/"], ["--model"]):
            with self.subTest(extra=extra):
                done, _home = self._run(self.DAEMON_ARGV + extra)
                self.assertEqual(done.returncode, 64, done.stdout)
                self.assertNotIn("args=", done.stdout)
        done, _home = self._run(["--version", "--tools", "Bash"])
        self.assertEqual(done.returncode, 64)
        done, _home = self._run(["--mcp-config", "/tmp/other.json"] + self.DAEMON_ARGV[:3])
        self.assertEqual(done.returncode, 64)

    def test_the_event_accounts_may_run_only_this_wrapper_as_the_agent(self):
        grant = next(e for e in infra.MANIFEST["static_files"] if e["path"] == "/etc/sudoers.d/event-enrichment-claude-sandbox")
        self.assertEqual(grant["content"], "hamsd_event_enrichment ALL=(hams_event_agent) NOPASSWD: /usr/local/sbin/run-hams-event-claude.sh\n")
        odoo = next(e for e in infra.MANIFEST["static_files"] if e["path"] == "/etc/sudoers.d/odoo-event-agent-claude-sandbox")
        self.assertEqual(odoo["content"], "odoo ALL=(hams_event_agent) NOPASSWD: /usr/local/sbin/run-hams-event-claude.sh\n")


class SystemdUnitPathTests(unittest.TestCase):
    """A path in ReadWritePaths= that does not exist stops the service before it starts (systemd
    status 226/NAMESPACE) unless it has a leading "-". The first production release hit this on
    three services (2026-09-21), and it only shows on a fresh server that lacks those directories."""

    def _tokens(self):
        for entry in infra.MANIFEST["static_files"]:
            text = entry.get("content") or ""
            for match in re.finditer(r"^(ReadWritePaths|ReadOnlyPaths|BindPaths)=(.*)$", text, re.M):
                for token in match.group(2).split():
                    yield entry["path"].rsplit("/", 1)[-1], token

    def test_every_required_path_under_opt_hams_is_a_provisioned_directory(self):
        directories = {item["path"] for item in infra.MANIFEST["directories"]}
        missing = [
            (unit, token) for unit, token in self._tokens()
            if token.startswith("/opt/hams") and token not in directories
        ]
        self.assertEqual(missing, [], "these paths are required by a unit but nothing creates them")

    def test_paths_a_fresh_server_lacks_are_marked_optional(self):
        by_unit = {}
        for unit, token in self._tokens():
            by_unit.setdefault(unit, []).append(token)
        backup = by_unit["backup.worker.service"]
        for path in ("/var/lib/odoo/backup_repo", "/var/backups/global", "/opt/hams/backup", "/mnt/backup"):
            self.assertIn("-" + path, backup)
        self.assertTrue(any(item["path"] == "/opt/hams/spool/adif_uploads" for item in infra.MANIFEST["directories"]))


class PostgresqlLockdownTests(unittest.TestCase):
    def test_does_not_loosen_pg_hba_authentication(self):
        # Regression test: this step used to run `sed -i 's/peer/trust/g'`
        # over pg_hba.conf, letting any local OS account connect as any
        # PostgreSQL role, the superuser included. See
        # _postgresql_lockdown_commands()'s docstring.
        source = inspect.getsource(infra._apply_postgresql_lockdown).split('"""')[-1]
        self.assertNotIn("pg_hba", source)
        self.assertNotIn("trust", source)
        for key, value in infra.POSTGRESQL_LOCKDOWN_SETTINGS:
            self.assertNotIn("pg_hba", key + value)

    def test_still_binds_postgresql_to_loopback(self):
        # Tests [@ANCHOR: infrastructure:postgresql_lockdown]
        settings = dict(infra.POSTGRESQL_LOCKDOWN_SETTINGS)
        self.assertEqual(settings["listen_addresses"], "'127.0.0.1, ::1'")
        self.assertEqual(settings["shared_preload_libraries"], "'pg_stat_statements'")

    def _conf(self, text):
        path = os.path.join(self._tmpdir.name, "postgresql.conf")
        with open(path, "w") as f:
            f.write(text)
        return path

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)

    def test_collapses_duplicate_pairs_without_asking_for_a_restart(self):
        # Tests [@ANCHOR: infrastructure:_apply_postgresql_lockdown]
        # hams1 had eleven duplicate pairs, all with the wanted values.
        pair = "listen_addresses = '127.0.0.1, ::1'\nshared_preload_libraries = 'pg_stat_statements'\n"
        path = self._conf("#listen_addresses = 'localhost'\nport = 5432\n" + pair * 11)
        self.assertFalse(infra._apply_postgresql_lockdown([path]))
        with open(path) as f:
            text = f.read()
        self.assertEqual(text, "#listen_addresses = 'localhost'\nport = 5432\n" + pair)
        # And a second run changes nothing at all.
        self.assertFalse(infra._apply_postgresql_lockdown([path]))
        with open(path) as f:
            self.assertEqual(f.read(), text)

    def test_a_real_value_change_asks_for_a_restart(self):
        path = self._conf("listen_addresses = '*'\nport = 5432")
        self.assertTrue(infra._apply_postgresql_lockdown([path]))
        with open(path) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0], "listen_addresses = '127.0.0.1, ::1'")
        self.assertIn("shared_preload_libraries = 'pg_stat_statements'", lines)
        self.assertEqual(sum(1 for line in lines if line.startswith("listen_addresses")), 1)

    def test_set_conf_key_uses_the_last_active_line_as_the_effective_value(self):
        # Tests [@ANCHOR: infrastructure:_set_conf_key]
        text = "listen_addresses = '127.0.0.1, ::1'  # ok\nlisten_addresses = '*'\n"
        new_text, changed = infra._set_conf_key(text, "listen_addresses", "'127.0.0.1, ::1'")
        self.assertTrue(changed)
        self.assertEqual(new_text, "listen_addresses = '127.0.0.1, ::1'\n")
        _, changed = infra._set_conf_key(new_text, "listen_addresses", "'127.0.0.1, ::1'")
        self.assertFalse(changed)
        # Commented-out lines are neither counted nor removed.
        new_text, changed = infra._set_conf_key("#listen_addresses = 'x'\n", "listen_addresses", "'y'")
        self.assertTrue(changed)
        self.assertEqual(new_text, "#listen_addresses = 'x'\nlisten_addresses = 'y'\n")

    def test_plan_mode_writes_nothing(self):
        path = self._conf("listen_addresses = '*'\n")
        with infra.planning() as plan:
            self.assertTrue(infra._apply_postgresql_lockdown([path]))
        with open(path) as f:
            self.assertEqual(f.read(), "listen_addresses = '*'\n")
        self.assertEqual(plan.actions[0][0], "write")

    def test_provision_environment_uses_the_lockdown_commands_and_no_pg_hba_edit(self):
        # provision_environment() itself is too host-dependent to execute
        # here (see this file's docstring), so check its source: the
        # blanket substitution must not come back inline.
        source = inspect.getsource(infra.provision_environment)
        self.assertIn("_apply_postgresql_lockdown()", source)
        # The restart is conditional on a real change (a PostgreSQL restart can crash odoo).
        restart_idx = source.index('["systemctl", "restart", "postgresql"]')
        self.assertIn("if postgresql_restart_needed:", source[restart_idx - 200:restart_idx])
        self.assertNotIn("pg_hba", source)
        self.assertNotIn("s/peer/trust", source)


class CacheManagerSocketRuleForTestHostsTests(unittest.TestCase):
    STOCK = (
        "local   all             postgres                                peer\n"
        "local   all             all                                     peer\n"
        "host    all             all             127.0.0.1/32            scram-sha-256\n"
    )

    def _hba(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "pg_hba.conf")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_inserts_the_rule_before_the_catch_all_peer_rule_once(self):
        # Tests [@ANCHOR: infrastructure:_allow_cache_manager_socket_password_for_test]
        path = self._hba(self.STOCK)
        self.assertTrue(infra._allow_cache_manager_socket_password_for_test([path]))
        with open(path) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0].split()[2], "postgres")
        self.assertEqual(lines[1].split(), ["local", "all", "cache_manager_ro", "scram-sha-256"])
        self.assertEqual(lines[2].split(), ["local", "all", "all", "peer"])
        with open(path) as f:
            first = f.read()
        self.assertFalse(infra._allow_cache_manager_socket_password_for_test([path]))
        with open(path) as f:
            self.assertEqual(f.read(), first)

    def test_a_file_without_a_local_catch_all_rule_is_an_error_not_a_guess(self):
        path = self._hba("host all all 127.0.0.1/32 scram-sha-256\n")
        with self.assertRaises(RuntimeError):
            infra._allow_cache_manager_socket_password_for_test([path])

    def test_only_a_test_provision_reaches_it(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn("if is_test and _allow_cache_manager_socket_password_for_test()", source)


class PostgresqlArchiveTimeoutTests(unittest.TestCase):
    """archive_timeout bounds how much WAL a quiet site can lose (hams1 had 0, 2026-10-12)."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)

    def _conf(self, text):
        path = os.path.join(self._tmpdir.name, "postgresql.conf")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_setting_is_five_minutes(self):
        # Tests [@ANCHOR: infrastructure:_apply_postgresql_archive_timeout]
        self.assertEqual(dict(infra.POSTGRESQL_ARCHIVE_SETTINGS)["archive_timeout"], "300")

    def test_slot_wal_keep_is_capped_at_16gb(self):
        # Tests [@ANCHOR: infrastructure:_apply_postgresql_archive_timeout]
        self.assertEqual(dict(infra.POSTGRESQL_ARCHIVE_SETTINGS)["max_slot_wal_keep_size"], "16GB")
        path = self._conf("archive_mode = on\n")
        self.assertTrue(infra._apply_postgresql_archive_timeout([path]))
        with open(path) as f:
            self.assertEqual(f.read().count("max_slot_wal_keep_size = 16GB\n"), 1)

    def test_sets_it_on_an_archiving_cluster_and_asks_only_for_a_reload(self):
        path = self._conf("archive_mode = on\narchive_command = 'pgbackrest --stanza=x archive-push %p'\n")
        self.assertTrue(infra._apply_postgresql_archive_timeout([path]))
        with open(path) as f:
            text = f.read()
        self.assertEqual(text.count("archive_timeout = 300\n"), 1)
        # Idempotent: a second run changes nothing and asks for nothing.
        self.assertFalse(infra._apply_postgresql_archive_timeout([path]))
        with open(path) as f:
            self.assertEqual(f.read(), text)

    def test_replaces_a_zero_and_leaves_one_line(self):
        path = self._conf("archive_mode = 'on'\narchive_timeout = 0\n#archive_timeout = 9\n")
        self.assertTrue(infra._apply_postgresql_archive_timeout([path]))
        with open(path) as f:
            lines = f.read().splitlines()
        self.assertEqual([l for l in lines if l.startswith("archive_timeout")], ["archive_timeout = 300"])
        self.assertIn("#archive_timeout = 9", lines)

    def test_leaves_a_non_archiving_cluster_alone(self):
        for text in ("port = 5432\n", "archive_mode = off\n", "#archive_mode = on\n"):
            path = self._conf(text)
            self.assertFalse(infra._apply_postgresql_archive_timeout([path]))
            with open(path) as f:
                self.assertEqual(f.read(), text)

    def test_plan_mode_writes_nothing(self):
        path = self._conf("archive_mode = on\n")
        with infra.planning() as plan:
            self.assertTrue(infra._apply_postgresql_archive_timeout([path]))
        with open(path) as f:
            self.assertEqual(f.read(), "archive_mode = on\n")
        self.assertEqual(plan.actions[0][0], "write")

    def test_provisioning_applies_it_with_a_reload_not_a_restart(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn("_apply_postgresql_archive_timeout()", source)
        reload_idx = source.index('["systemctl", "reload", "postgresql"]')
        self.assertIn("postgresql_reload_needed", source[reload_idx - 250:reload_idx])


class PgbackrestRepo1RetiredTests(unittest.TestCase):
    CONF = (
        "[global]\nrepo1-type=s3\nrepo1-s3-bucket=b\nrepo1-path=/hams_prod\nrepo1-retention-full=30\n"
        "repo2-type=s3\nrepo2-path=/hams_prod_enc\nrepo2-cipher-type=aes-256-cbc\nprocess-max=2\n"
        "\n[hams_prod]\npg1-path=/var/lib/postgresql/18/main\n"
    )

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.path = os.path.join(self._tmpdir.name, "pgbackrest.conf")

    def _write(self, text):
        with open(self.path, "w") as f:
            f.write(text)
        os.chmod(self.path, 0o640)

    def test_removes_only_repo1_lines_and_keeps_the_mode(self):
        # Tests [@ANCHOR: infrastructure:_retire_pgbackrest_repo1]
        self._write(self.CONF)
        self.assertTrue(infra._retire_pgbackrest_repo1(self.path))
        with open(self.path) as f:
            text = f.read()
        self.assertNotIn("repo1", text)
        self.assertIn("repo2-cipher-type=aes-256-cbc", text)
        self.assertIn("process-max=2", text)
        self.assertIn("[hams_prod]\npg1-path=", text)
        self.assertEqual(os.stat(self.path).st_mode & 0o7777, 0o640)
        # Idempotent.
        self.assertFalse(infra._retire_pgbackrest_repo1(self.path))

    def test_replacement_is_never_group_or_world_readable_while_written(self):
        # Tests [@ANCHOR: infrastructure:_replace_file_keeping_owner]
        self._write(self.CONF)
        modes = []
        real_replace = os.replace

        def spy(src, dst):
            modes.append(os.stat(src).st_mode & 0o7777)
            return real_replace(src, dst)

        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        with unittest.mock.patch.object(os, "replace", spy):
            self.assertTrue(infra._retire_pgbackrest_repo1(self.path))
        self.assertEqual(modes, [0o640])
        self.assertFalse(os.path.exists(self.path + ".hams-provision.tmp"))

    def test_stale_loose_tmp_file_is_tightened_and_failure_removes_tmp(self):
        # Tests [@ANCHOR: infrastructure:_replace_file_keeping_owner]
        self._write("a\n")
        tmp = self.path + ".hams-provision.tmp"
        with open(tmp, "w") as f:
            f.write("old")
        os.chmod(tmp, 0o666)
        seen = []
        real_fdopen = os.fdopen

        def spy(fd, *a, **k):
            seen.append(os.fstat(fd).st_mode & 0o7777)
            return real_fdopen(fd, *a, **k)

        with unittest.mock.patch.object(os, "fdopen", spy):
            infra._replace_file_keeping_owner(self.path, "b\n")
        self.assertEqual(seen, [0o600])
        with unittest.mock.patch.object(os, "chown", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                infra._replace_file_keeping_owner(self.path, "c\n")
        self.assertFalse(os.path.exists(tmp))
        with open(self.path) as f:
            self.assertEqual(f.read(), "b\n")

    def test_leaves_a_host_whose_only_repository_is_repo1(self):
        text = "[global]\nrepo1-type=s3\nrepo1-path=/x\n"
        self._write(text)
        self.assertFalse(infra._retire_pgbackrest_repo1(self.path))
        with open(self.path) as f:
            self.assertEqual(f.read(), text)

    def test_missing_file_is_a_no_op(self):
        self.assertFalse(infra._retire_pgbackrest_repo1(self.path))

    def test_plan_mode_writes_nothing(self):
        self._write(self.CONF)
        with infra.planning() as plan:
            infra._retire_pgbackrest_repo1(self.path)
        with open(self.path) as f:
            self.assertEqual(f.read(), self.CONF)
        self.assertEqual(plan.actions[0][0], "write")

    def test_provisioning_calls_it(self):
        self.assertIn("_retire_pgbackrest_repo1()", inspect.getsource(infra.provision_environment))


class ProvisionEnvironmentHookWiringTests(unittest.TestCase):
    """provision_environment() itself is too host-dependent to execute here
    (see this file's docstring, and PostgresqlLockdownTests'
    test_provision_environment_uses_the_lockdown_commands_and_no_pg_hba_edit
    above for the established pattern this follows), so this checks its
    source instead of running it. execute_hooks() is covered by ExecuteHooksTests
    above in isolation, but must also be called from provision_environment (or
    somewhere else in production); otherwise hook_generate_ssl/hook_clear_pycache
    silently never run during a real provisioning run despite being attached to MANIFEST["directories"]
    entries via post_provision_hooks."""

    def test_provision_environment_calls_execute_hooks_for_prod_and_test(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn('execute_hooks("prod", run_cmd_func, env_vars)', source)
        self.assertIn('execute_hooks("test", run_cmd_func, env_vars)', source)

    def test_execute_hooks_runs_after_the_directories_it_hooks_against_are_created(self):
        # apply_production_directories() is what actually creates the
        # MANIFEST["directories"] paths on disk -- execute_hooks() must run
        # after it, not before, or the hooks would fire against
        # directories that don't exist yet.
        source = inspect.getsource(infra.provision_environment)
        dirs_prod_idx = source.index(
            'apply_production_directories(run_cmd_func, environment="prod")'
        )
        hooks_prod_idx = source.index('execute_hooks("prod", run_cmd_func, env_vars)')
        self.assertLess(dirs_prod_idx, hooks_prod_idx)

        dirs_test_idx = source.index(
            'apply_production_directories(run_cmd_func, environment="test")'
        )
        hooks_test_idx = source.index('execute_hooks("test", run_cmd_func, env_vars)')
        self.assertLess(dirs_test_idx, hooks_test_idx)

class LocalDatabaseBackupUnitTests(unittest.TestCase):
    """Bruce 2026-12-02: no plaintext database dumps are kept, so the interim nightly local pg_dump unit (db-daily) is gone and a deploy must not install or enable it."""

    def test_no_unit_writes_a_plaintext_dump_to_db_daily(self):
        paths = [item.get("path", "") for item in infra.MANIFEST["static_files"]]
        self.assertFalse([p for p in paths if "hams.db.local.backup" in p])
        self.assertFalse([item["path"] for item in infra.MANIFEST["static_files"] if "db-daily" in item.get("content", "")])

class ProgressWatchdogDropinTests(unittest.TestCase):
    """Daemon audit D3: the units of the daemons that use hams_config.ProgressWatchdog get Type=notify and WatchdogSec= (without it the
    class does nothing), and no other unit does."""

    def _specs(self, name):
        return [s for s in infra.MANIFEST["static_files"]
                if s["path"] == f"/etc/systemd/system/{name}.d/hams-watchdog.conf"]

    # Tests [@ANCHOR: infrastructure:progress_watchdog]
    # Tests [@ANCHOR: infrastructure:progress_watchdog_dropin_entries]
    def test_each_progress_watchdog_daemon_gets_a_notify_drop_in(self):
        self.assertEqual(set(infra.PROGRESS_WATCHDOG_UNITS), {"noaa-swpc-sync.service", "aprs.is.sync.service"})
        for name, seconds in infra.PROGRESS_WATCHDOG_UNITS.items():
            (spec,) = self._specs(name)
            lines = [line for line in spec["content"].splitlines() if not line.startswith("#")]
            self.assertEqual(lines, ["[Service]", "Type=notify", f"WatchdogSec={seconds}"], name)
            self.assertEqual(spec["environments"], ["prod", "test"], name)

    def test_only_listed_services_are_given_one(self):
        manifest = {"static_files": [
            {"path": "/opt/hams/systemd/noaa-swpc-sync.service", "content": "Type=simple\n", "environments": ["prod"]},
            {"path": "/opt/hams/systemd/other.service", "content": "Type=simple\n", "environments": ["prod"]},
            {"path": "/etc/systemd/system/aprs.is.sync.service", "content": "x", "environments": ["prod"]},
        ]}
        entries = infra.progress_watchdog_dropin_entries(manifest)
        self.assertEqual([e["path"] for e in entries], ["/etc/systemd/system/noaa-swpc-sync.service.d/hams-watchdog.conf"])
        self.assertEqual(entries[0]["environments"], ["prod"])


class OneshotStreakStateDirTests(unittest.TestCase):
    """Daemon audit D6: oneshot_streak keeps its count under /var/lib/hams/oneshot_failures unless HAMS_ONESHOT_FAILURE_DIR says
    otherwise, and the sandboxed units cannot write there. Each unit whose sync calls record_outcome points the count at its own spool."""

    def test_each_streak_unit_keeps_its_count_in_a_path_it_may_write(self):
        for name, spool in (("amsat.tle.sync.service", "/opt/hams/spool/amsat_tle_sync"),
                            ("skimmer.list.sync.service", "/opt/hams/spool/skimmer_list_sync")):
            (spec,) = [s for s in infra.MANIFEST["static_files"] if s["path"] == f"/opt/hams/systemd/{name}"]
            text = spec["content"]
            self.assertIn(f'Environment="HAMS_ONESHOT_FAILURE_DIR={spool}"', text, name)
            self.assertIn(spool, infra._unit_directives(text)["ReadWritePaths"], name)


class OneshotRunTimeoutTests(unittest.TestCase):
    """A Type=oneshot service has no start timeout by default, so a hung timer-driven sync ran forever, silenced its timer and
    never failed (hams1, 2026-10-30: 45 oneshots with TimeoutStartUSec=infinity). Every oneshot either sets TimeoutStartSec
    itself, gets the generated drop-in, or is excluded with the owner's reason."""

    DROPIN = "/etc/systemd/system/{}.d/hams-run-timeout.conf"

    def _services(self):
        for spec in infra.MANIFEST["static_files"]:
            path = spec["path"]
            if os.path.dirname(path) == "/opt/hams/systemd" and path.endswith(".service"):
                yield os.path.basename(path), spec

    def _dropins(self, name):
        return [s for s in infra.MANIFEST["static_files"] if s["path"] == self.DROPIN.format(name)]

    # Tests [@ANCHOR: infrastructure:oneshot_run_timeout]
    def test_every_oneshot_is_bounded_or_excluded_and_nothing_else_is_given_a_drop_in(self):
        bounded = 0
        for name, spec in self._services():
            directives = infra._unit_directives(spec["content"])
            oneshot = directives.get("Type") == "oneshot"
            own = "TimeoutStartSec" in directives
            drop = self._dropins(name)
            if name in infra.EXCEPTION_REPORT_EXCLUDED_UNITS or not oneshot or own:
                self.assertEqual(drop, [], f"{name} must not get a generated start timeout")
            else:
                self.assertEqual(len(drop), 1, f"{name} is a oneshot with no TimeoutStartSec and no drop-in")
                bounded += 1
        self.assertGreater(bounded, 30)

    def test_the_drop_in_is_a_service_section_with_one_timeout(self):
        for name in ("fcc.uls.sync.service", "uk.ofcom.sync.service", "pota.sync.service"):
            (spec,) = self._dropins(name)
            lines = [line for line in spec["content"].splitlines() if not line.startswith("#")]
            self.assertEqual(lines, ["[Service]", f"TimeoutStartSec={infra.ONESHOT_RUN_TIMEOUT_DEFAULT}"], name)
            self.assertEqual((spec["owner"], spec["mode"]), ("root:root", "644"))

    def test_the_overrides_apply_and_name_real_units(self):
        names = {name for name, _ in self._services()}
        for name, value in infra.ONESHOT_RUN_TIMEOUT_OVERRIDES.items():
            self.assertIn(name, names)
            (spec,) = self._dropins(name)
            self.assertIn(f"TimeoutStartSec={value}\n", spec["content"])

    def test_a_unit_that_sets_its_own_timeout_keeps_it_and_a_comment_does_not_count(self):
        manifest = {"static_files": [
            {"path": "/opt/hams/systemd/own.service", "content": "Type=oneshot\nTimeoutStartSec=8h\n", "environments": ["prod"]},
            {"path": "/opt/hams/systemd/talks.service",
             "content": "# a longer TimeoutStartSec: debounce\nType=oneshot\n", "environments": ["prod", "test"],
             "host_class": "ca_signer"},
            {"path": "/opt/hams/systemd/daemon.service", "content": "Type=simple\nRestart=always\n", "environments": ["prod"]},
            {"path": "/opt/hams/systemd/hams-tenant-health.service", "content": "Type=oneshot\n", "environments": ["prod"]},
        ]}
        entries = infra.oneshot_run_timeout_dropin_entries(manifest)
        self.assertEqual([e["path"] for e in entries], ["/etc/systemd/system/talks.service.d/hams-run-timeout.conf"])
        self.assertEqual(entries[0]["environments"], ["prod", "test"])
        self.assertEqual(entries[0]["host_class"], "ca_signer")

    def test_the_timeout_ends_a_hung_run_as_a_failed_unit(self):
        """Behaviour, not text: a real transient oneshot that hangs, under the generated bound, ends as Result=timeout."""
        if shutil.which("systemd-run") is None or not os.path.isdir("/run/systemd/system"):
            self.skipTest("no systemd on this host")
        probe = subprocess.run(["systemd-run", "--user", "--wait", "--collect", "-p", "Type=oneshot", "-p", "TimeoutStartSec=1",
                                "/bin/sleep", "30"], capture_output=True, text=True, timeout=60, check=False)
        if "Failed to connect" in probe.stderr or "No such file" in probe.stderr:
            self.skipTest("no user systemd session: " + probe.stderr.strip()[:80])
        self.assertIn("timeout", (probe.stdout + probe.stderr).lower())


class RotatedKeyReloadPolicyTests(unittest.TestCase):
    """A rotated Odoo API key is rewritten on disk and the old key revoked while nothing is restarted, so every process that
    outlives a rotation must re-read its key. The MANIFEST must not hold a long-running key holder that nobody has accounted for."""

    # Tests [@ANCHOR: infrastructure:long_running_key_holders]
    def test_every_long_running_key_holder_in_the_manifest_has_a_declared_reload_mechanism(self):
        holders = infra.long_running_key_holders(infra.MANIFEST)
        self.assertGreater(len(holders), 10)  # the real set is found, not an empty one that passes trivially
        undeclared = sorted(set(holders) - set(infra.ROTATED_KEY_RELOAD_POLICY))
        self.assertEqual(
            undeclared, [],
            "These non-oneshot units or wrapper scripts name a key under /opt/hams/etc/keys/ but are not in "
            "ROTATED_KEY_RELOAD_POLICY. A rotation rewrites the key and revokes the old one without restarting anything, so the "
            "process must re-read its key after a 401 (hams_config.get_odoo_client() does). Add the row with the mechanism and "
            "the file that proves it, and a row to the audit table in daemon_key_manager/README.md.")

    # Tests [@ANCHOR: infrastructure:rotated_key_reload_policy]
    def test_the_policy_names_only_real_holders_with_a_known_mechanism_and_a_reason(self):
        holders = infra.long_running_key_holders(infra.MANIFEST)
        self.assertEqual(sorted(set(infra.ROTATED_KEY_RELOAD_POLICY) - set(holders)), [],
                         "ROTATED_KEY_RELOAD_POLICY has a row for a unit that is gone, is a oneshot now, or no longer names a key")
        for name, (mechanism, reason) in infra.ROTATED_KEY_RELOAD_POLICY.items():
            with self.subTest(name=name):
                self.assertIn(mechanism, infra.KEY_RELOAD_MECHANISMS)
                self.assertGreater(len(reason.strip()), 20, "say which file does the re-read")

    def test_a_key_loaded_through_environment_file_needs_its_own_reload_or_to_be_unused(self):
        """systemd reads EnvironmentFile= once, at start. hams_config and the per-call clients read the file, never the environment, so
        a unit that gets its key only through EnvironmentFile has to say it re-reads the file itself (or never uses the key)."""
        holders = infra.long_running_key_holders(infra.MANIFEST)
        for name, how in holders.items():
            if "environment_file" in how:
                with self.subTest(name=name):
                    self.assertIn(infra.ROTATED_KEY_RELOAD_POLICY[name][0], {"own_reload", "unused"})

    def test_the_guard_trips_on_a_new_daemon_and_ignores_oneshots_comments_and_unrelated_files(self):
        key = "/opt/hams/etc/keys/new_thing_service_internal.key"
        manifest = {"static_files": [
            {"path": "/opt/hams/systemd/new.thing.service",
             "content": f'[Service]\nType=simple\nEnvironment="ODOO_KEY_FILE={key}"\n'},
            {"path": "/opt/hams/systemd/typeless.service", "content": f"[Service]\nEnvironmentFile=-{key}\n"},
            {"path": "/opt/hams/systemd/timer.driven.service",
             "content": f'[Service]\nType=oneshot\nEnvironment="ODOO_KEY_FILE={key}"\n'},
            {"path": "/opt/hams/systemd/commented.service",
             "content": f"[Service]\nType=simple\n# Environment=ODOO_KEY_FILE={key}\n"},
            {"path": "/usr/local/sbin/run-new-mcp.sh", "content": f"#!/bin/bash\nexport ODOO_KEY_FILE={key}\nexec x\n"},
            {"path": "/etc/systemd/system/new.thing.service.d/keys.conf", "content": f"[Service]\nReadWritePaths={key}\n"},
        ]}
        holders = infra.long_running_key_holders(manifest)
        self.assertEqual(holders, {
            "new.thing.service": {"key_file"},
            "typeless.service": {"environment_file"},
            "run-new-mcp.sh": {"key_file"},
        })
        undeclared = sorted(set(holders) - set(infra.ROTATED_KEY_RELOAD_POLICY))
        self.assertEqual(undeclared, ["new.thing.service", "run-new-mcp.sh", "typeless.service"])


class TimerDrivenUnitTests(unittest.TestCase):
    """A sync that has a timer runs once and exits, so its service must be Type=oneshot and must not carry
    Restart=always. ncvec.sync and au.pii.sync were Type=simple with Restart=always and RestartSec=60 while their main
    scripts run one pass and exit, so systemd restarted them every minute for days (8,247 and 7,738 restarts on hams1),
    re-scraping ncvec.org once a minute."""

    def _units(self):
        # Comment lines removed: several units explain, in a comment, the restart loop they used to have.
        return {
            item["path"].rsplit("/", 1)[1]: "\n".join(
                line for line in item["content"].splitlines() if not line.lstrip().startswith("#")
            )
            for item in infra.MANIFEST["static_files"]
            if item.get("path", "").startswith("/opt/hams/systemd/")
        }

    def test_every_service_that_has_a_timer_is_a_oneshot_that_is_not_restarted(self):
        units = self._units()
        timers = [name for name in units if name.endswith(".timer")]
        self.assertGreater(len(timers), 10)
        for timer in timers:
            service = timer[: -len(".timer")] + ".service"
            self.assertIn(service, units, f"{timer} has no service to run")
            self.assertIn("Type=oneshot", units[service], f"{service} is started by a timer, so it must be oneshot")
            self.assertNotIn("Restart=always", units[service], f"{service} must not restart itself under a timer")

    def test_ncvec_sync_writes_its_data_under_the_writable_spool_not_the_read_only_source_tree(self):
        # ProtectSystem=strict makes /opt/hams/daemons read-only; the daemon's default of ../../ham_training/data failed
        # every cycle with "Read-only file system".
        unit = self._units()["ncvec.sync.service"]
        self.assertIn('Environment="HAMS_NCVEC_DATA_DIR=/opt/hams/spool/ncvec"', unit)
        self.assertIn("ReadWritePaths=/opt/hams/spool", unit)

    def test_ncvec_and_au_pii_are_now_timer_driven(self):
        units = self._units()
        for name in ("ncvec.sync", "au.pii.sync"):
            self.assertIn(f"{name}.timer", units)
            self.assertIn("OnCalendar=daily", units[f"{name}.timer"])
            self.assertIn("WantedBy=timers.target", units[f"{name}.timer"])
            self.assertNotIn("WantedBy=multi-user.target", units[f"{name}.service"])

    def test_uk_ofcom_sync_polls_weekly_not_daily(self):
        # Ofcom's amateur callsign CSV changes rarely; a daily poll of someone else's server for an
        # almost-always-unchanged file is load for nothing (2026-10-02).
        timer = self._units()["uk.ofcom.sync.timer"]
        self.assertIn("OnCalendar=weekly", timer)
        self.assertNotIn("OnCalendar=daily", timer)
        self.assertIn("Persistent=true", timer)

    def test_callbook_dns_export_follows_each_country_sync(self):
        # docs/proposals/CALLBOOK_DNS_SERVICE.md (hams_com), "Serving": the zone is rebuilt after
        # each sync of a country it publishes. CA and AU sync on this host and chain with OnSuccess=;
        # fcc.uls.sync runs on pi500-1 (05:00 America/New_York + up to 1h), so the export timer has
        # its own run two hours after that window, in the same time zone.
        units = self._units()
        export = "OnSuccess=callbook.dns.export.service"
        for name in ("ised.canada.sync.service", "au.acma.sync.service"):
            self.assertIn(export, units[name], f"{name} must trigger the callbook DNS export")
        self.assertIn("callbook.dns.export.service", units)
        timer = units["callbook.dns.export.timer"]
        self.assertIn("OnCalendar=daily", timer)
        self.assertIn("OnCalendar=*-*-* 08:00:00 America/New_York", timer)
        fcc_timer = next(
            item["content"] for item in infra.MANIFEST["static_files"]
            if item.get("path") == "/etc/systemd/system/fcc.uls.sync.timer" and "pi500-1" in item["environments"]
        )
        self.assertIn("OnCalendar=*-*-* 05:00:00", fcc_timer)
        self.assertIn("RandomizedDelaySec=1h", fcc_timer)


class SigningKeyMigrationHookTests(_TmpDirTestCase):
    """Tests [@ANCHOR: infrastructure:migrate_signing_key]

    hams_com's relay_signer/subcarrier_signer daemons
    take over keys that older Odoo code kept in /var/lib/odoo. The hooks run as root
    in production; here the account lookups resolve to the test runner's
    own uid/gid, so the real fchown/rename/remove path runs unpatched."""

    KEY_NAME = "hams_subcarrier_signing_ed25519.key"
    OLD_MTIME = 1_700_000_000

    def setUp(self):
        super().setUp()
        self.old_dir = os.path.join(self.tmp, "var/lib/odoo")
        self.new_dir = os.path.join(self.tmp, "opt/hams/etc/subcarrier_signer")
        os.makedirs(self.old_dir)
        os.makedirs(self.new_dir)
        self.old_path = os.path.join(self.old_dir, self.KEY_NAME)
        self.new_path = os.path.join(self.new_dir, self.KEY_NAME)
        self.uid = os.getuid()
        self.gid = os.getgid()
        self.safe_patch(
            "infrastructure.pwd.getpwnam",
            return_value=MagicMock(pw_uid=self.uid),
        )
        self.safe_patch(
            "infrastructure.grp.getgrnam",
            return_value=MagicMock(gr_gid=self.gid),
        )

    def _write_old_key(self, raw=b"k" * 32):
        with open(self.old_path, "wb") as f:
            f.write(raw)
        os.chmod(self.old_path, 0o600)
        os.utime(self.old_path, (self.OLD_MTIME, self.OLD_MTIME))
        return raw

    def _run_hook(self):
        infra.hook_migrate_subcarrier_signing_key({}, self.tmp, self.new_dir, None)

    def test_moves_the_key_preserving_bytes_mode_and_mtime(self):
        raw = self._write_old_key()
        self._run_hook()
        self.assertFalse(os.path.exists(self.old_path))
        with open(self.new_path, "rb") as f:
            self.assertEqual(f.read(), raw)
        st = os.stat(self.new_path)
        self.assertEqual(st.st_mode & 0o777, 0o600)
        self.assertEqual(int(st.st_mtime), self.OLD_MTIME)
        self.assertEqual((st.st_uid, st.st_gid), (self.uid, self.gid))
        self.assertEqual(os.listdir(self.new_dir), [self.KEY_NAME])
        self.assertEqual(infra.get_hook_failures(), [])

    def test_no_old_key_is_a_no_op(self):
        self._run_hook()
        self.assertEqual(os.listdir(self.new_dir), [])
        self.assertEqual(infra.get_hook_failures(), [])

    def test_identical_leftover_old_key_is_removed(self):
        raw = self._write_old_key()
        with open(self.new_path, "wb") as f:
            f.write(raw)
        self._run_hook()
        self.assertFalse(os.path.exists(self.old_path))
        self.assertEqual(infra.get_hook_failures(), [])

    def test_different_old_key_is_kept_and_reported(self):
        self._write_old_key(b"o" * 32)
        with open(self.new_path, "wb") as f:
            f.write(b"n" * 32)
        self._run_hook()
        self.assertTrue(os.path.exists(self.old_path))
        with open(self.new_path, "rb") as f:
            self.assertEqual(f.read(), b"n" * 32)
        failures = infra.get_hook_failures()
        self.assertEqual(
            [name for name, _ in failures], ["hook_migrate_subcarrier_signing_key"]
        )

    def test_missing_account_keeps_the_old_key(self):
        self._write_old_key()
        self.safe_patch("infrastructure.pwd.getpwnam", side_effect=KeyError("nope"))
        self._run_hook()
        self.assertTrue(os.path.exists(self.old_path))
        self.assertEqual(os.listdir(self.new_dir), [])
        self.assertEqual(len(infra.get_hook_failures()), 1)

    def test_a_stale_migrating_file_from_a_killed_run_does_not_block_the_move(self):
        raw = self._write_old_key()
        with open(self.new_path + ".migrating", "wb") as f:
            f.write(b"partial")
        self._run_hook()
        self.assertFalse(os.path.exists(self.old_path))
        with open(self.new_path, "rb") as f:
            self.assertEqual(f.read(), raw)
        self.assertEqual(os.listdir(self.new_dir), [self.KEY_NAME])
        self.assertEqual(infra.get_hook_failures(), [])

    @unittest.skipIf(os.geteuid() == 0, "root can chown to any uid")
    def test_failed_chown_keeps_the_old_key_and_leaves_no_partial_copy(self):
        self._write_old_key()
        self.safe_patch(
            "infrastructure.pwd.getpwnam", return_value=MagicMock(pw_uid=0)
        )
        self._run_hook()
        self.assertTrue(os.path.exists(self.old_path))
        self.assertEqual(os.listdir(self.new_dir), [])
        self.assertEqual(len(infra.get_hook_failures()), 1)


class SignerDaemonManifestTests(unittest.TestCase):
    """The MANIFEST pieces hams_com's three signer daemons need to start at
    all. The defaults below are copied from each daemon's own main.py
    (BASE_DIR/PUBLIC_DIR/SOCKET_PATH) and its Odoo-side client."""

    SIGNERS = {
        "subcarrier_signer": ("subcarrier-signer", "SUBCARRIER_SIGNER"),
        "relay_signer": ("relay-signer", "RELAY_SIGNER"),
    }

    def _unit(self, unit_name):
        for entry in infra.MANIFEST["static_files"]:
            if entry["path"] == f"/opt/hams/systemd/hams-{unit_name}.service":
                return entry["content"]
        self.fail(f"no hams-{unit_name}.service in static_files")

    def test_accounts_exist_and_odoo_joins_each_group(self):
        accounts = {a["user"]: a for a in infra.MANIFEST["system_accounts"]}
        for name in self.SIGNERS:
            account = accounts[f"hams_{name}"]
            self.assertEqual(account["group"], f"hams_{name}")
            self.assertEqual(account["shell"], "/usr/sbin/nologin")
            self.assertEqual(account["add_to_users"], ["odoo"])
            self.assertEqual(account["environments"], ["prod", "test"])

    def test_private_dir_is_0700_and_public_dir_is_0755(self):
        dirs = {d["path"]: d for d in infra.MANIFEST["directories"]}
        hooks = {
            "subcarrier_signer": [infra.hook_migrate_subcarrier_signing_key],
            "relay_signer": None,
        }
        for name in self.SIGNERS:
            owner = f"hams_{name}:hams_{name}"
            private = dirs[f"/opt/hams/etc/{name}"]
            public = dirs[f"/opt/hams/etc/{name}_public"]
            self.assertEqual((private["owner"], private["provision_mode"]), (owner, "700"))
            self.assertEqual((public["owner"], public["provision_mode"]), (owner, "755"))
            if hooks[name] is None:
                self.assertNotIn("post_provision_hooks", private)
            else:
                self.assertEqual(private["post_provision_hooks"], hooks[name])

    def test_unit_can_start_and_odoo_can_reach_its_socket(self):
        for name, (unit_name, env_prefix) in self.SIGNERS.items():
            unit = self._unit(unit_name)
            self.assertTrue(unit.startswith("[Unit]\n"))
            self.assertIn(f"User=hams_{name}\n", unit)
            # /opt/hams and /opt/hams/etc are 0750 hams_com.
            self.assertIn("SupplementaryGroups=hams_com\n", unit)
            # --start-test writes the public key, so both dirs are writable.
            self.assertIn(
                f"ReadWritePaths=/opt/hams/etc/{name} /opt/hams/etc/{name}_public\n",
                unit,
            )
            self.assertIn(f"RuntimeDirectory=hams_{name}\n", unit)
            self.assertIn("RuntimeDirectoryMode=0750\n", unit)
            expected_env = {
                "BASE_DIR": f"/opt/hams/etc/{name}",
                "PUBLIC_DIR": f"/opt/hams/etc/{name}_public",
                "SOCKET_PATH": f"/run/hams_{name}/signer.sock",
            }
            for key, value in expected_env.items():
                self.assertIn(f'Environment="{env_prefix}_{key}={value}"\n', unit)
            main_py = f"/opt/hams/daemons/{name}/main.py"
            self.assertIn(f"ExecStartPre=/usr/bin/python3 {main_py} --start-test\n", unit)
            self.assertIn(f"ExecStart=/usr/bin/python3 {main_py}\n", unit)
            self.assertIn("WantedBy=multi-user.target\n", unit)



class RelayIssuerSignerManifestTests(unittest.TestCase):
    """The unit for hams_com's daemons/relay_signer (docs/proposals/OPERATOR_LIST_HSM_SIGNING.md in hams_com): the signed operator
    list and the theft check-in answer are signed by a Google Cloud KMS HSM key, so the daemon asks Google (one narrow
    service-account key file) and holds no signing key. It is external_fetch like the CA signers, waits for its credential and
    signer.env, and reaches Google over HTTPS plus its own Unix socket. Unlike them it is NOT opt_in: Odoo cannot sign without it, so it
    stays in the boot set and the site monitor's unit list."""

    def _unit(self):
        for entry in infra.MANIFEST["static_files"]:
            if entry["path"] == "/opt/hams/systemd/hams-relay-signer.service":
                return entry
        self.fail("no hams-relay-signer.service in static_files")

    def test_the_unit_asks_google_and_waits_for_its_credential_and_pin(self):
        spec = self._unit()
        unit = spec["content"]
        self.assertIn("ConditionPathExists=/opt/hams/etc/relay_signer/signer.env\n", unit)
        self.assertIn("ConditionPathExists=/opt/hams/etc/relay_signer/gcp_service_account.json\n", unit)
        self.assertIn("RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n", unit)
        self.assertIn('Environment="RELAY_CA_CREDENTIALS_FILE=/opt/hams/etc/relay_signer/gcp_service_account.json"\n', unit)
        self.assertIn("EnvironmentFile=/opt/hams/etc/relay_signer/signer.env\n", unit)
        self.assertIn("ReadWritePaths=/opt/hams/etc/relay_signer /opt/hams/etc/relay_signer_public\n", unit)
        self.assertIn("User=hams_relay_signer\nGroup=hams_relay_signer\n", unit)
        self.assertIn("NoNewPrivileges=true\n", unit)
        self.assertIn("CapabilityBoundingSet=\n", unit)
        self.assertIn("ExecStartPre=/usr/bin/python3 /opt/hams/daemons/relay_signer/main.py --start-test\n", unit)
        self.assertIn("Restart=on-failure\n", unit)
        self.assertNotIn("capability_issuer", unit, "no software issuer key or chain is named any more")

    def test_it_is_external_fetch_so_a_test_host_never_starts_it_and_stays_monitored_in_production(self):
        name = "hams-relay-signer.service"
        self.assertIn(name, infra.external_fetch_unit_names())
        self.assertNotIn(name, infra.opt_in_unit_names())
        self.assertFalse(infra._activation_units_to_enable([name], is_test_env=True))
        self.assertIn(name, infra.boot_service_unit_names())
        self.assertEqual(self._unit()["environments"], ["prod", "test"])

    def test_the_account_and_its_private_directory_are_unchanged_so_odoo_still_reaches_only_the_socket(self):
        accounts = {a["user"]: a for a in infra.MANIFEST["system_accounts"]}
        self.assertEqual(accounts["hams_relay_signer"].get("add_to_users"), ["odoo"])
        dirs = {d["path"]: d for d in infra.MANIFEST["directories"]}
        private = dirs["/opt/hams/etc/relay_signer"]
        self.assertEqual((private["owner"], private["provision_mode"]), ("hams_relay_signer:hams_relay_signer", "700"))


class RelayCaSignerManifestTests(unittest.TestCase):
    """The MANIFEST pieces for hams_com's daemons/relay_ca: TWO signer daemons on hams1 (docs/proposals/
    CLOUD_HSM_CA_SIGNING.md), each its own account, state directory, Unix socket and unit, each holding its own Google
    service-account key file and signing with one Google Cloud KMS HSM key. They belong to the "ca_signer" host class
    and to prod only, so no other host (the dev box, every test host) gets an account, a directory or a unit, and no
    other host holds a signing credential. The defaults are copied from daemons/relay_ca/signer_daemon.py."""

    SIGNERS = {
        # purpose: (unit, account, state dir, public dir or None, allowed socket users, odoo joins the group)
        "relay": ("hams-relay-ca.service", "hams_relay_ca", "relay_ca", "relay_ca_public", "odoo", True),
        "identity": ("hams-identity-ca.service", "hams_identity_ca", "identity_ca", "identity_ca_public", "odoo", True),
    }

    def _spec(self, unit):
        for entry in infra.MANIFEST["static_files"]:
            if entry["path"] == f"/opt/hams/systemd/{unit}":
                return entry
        self.fail(f"no {unit} in static_files")

    def test_each_signer_has_its_own_account_and_only_odoo_joins_the_ones_it_may_ask(self):
        accounts = {a["user"]: a for a in infra.MANIFEST["system_accounts"]}
        for purpose, (unit, account, state, public, allowed, odoo_joins) in self.SIGNERS.items():
            spec = accounts[account]
            self.assertEqual((spec["group"], spec["home"], spec["shell"]),
                             (account, f"/opt/hams/etc/{state}", "/usr/sbin/nologin"), purpose)
            self.assertEqual((spec["host_class"], spec["environments"]), ("ca_signer", ["prod"]), purpose)
            self.assertEqual(spec.get("add_to_users"), ["odoo"] if odoo_joins else None, purpose)
        self.assertEqual(len({a["user"] for a in accounts.values() if a["user"] in {v[1] for v in self.SIGNERS.values()}}), 2)

    def test_private_dirs_are_0700_public_dirs_0755_and_all_are_class_gated_and_prod_only(self):
        dirs = {d["path"]: d for d in infra.MANIFEST["directories"]}
        for purpose, (unit, account, state, public, allowed, _) in self.SIGNERS.items():
            private = dirs[f"/opt/hams/etc/{state}"]
            self.assertEqual((private["owner"], private["provision_mode"]), (f"{account}:{account}", "700"), purpose)
            self.assertNotIn("post_provision_hooks", private)
            for entry in (private, dirs[f"/opt/hams/etc/{public}"] if public else private):
                self.assertEqual((entry["host_class"], entry["environments"]), ("ca_signer", ["prod"]), purpose)
            if public:
                self.assertEqual(dirs[f"/opt/hams/etc/{public}"]["provision_mode"], "755")
        self.assertNotIn("/opt/hams/etc/capability_ca", dirs, "the capability root signer is gone")

    def test_nothing_naming_a_signer_account_or_directory_exists_on_a_host_without_the_class(self):
        pattern = re.compile(r"hams_(relay|identity)_ca|/opt/hams/etc/(relay|identity)_ca(?!_client)")
        for kind in ("static_files", "directories", "system_accounts"):
            for spec in infra.MANIFEST[kind]:
                text = json.dumps(spec, default=str)
                if pattern.search(text):
                    self.assertEqual(spec.get("host_class"), "ca_signer", spec.get("path") or spec.get("user"))
                    self.assertEqual(spec.get("environments"), ["prod"], spec.get("path") or spec.get("user"))

    def test_the_odoo_side_directory_holds_only_the_pinned_certificate_and_no_credential(self):
        dirs = {d["path"]: d for d in infra.MANIFEST["directories"]}
        client = dirs["/opt/hams/etc/relay_ca_client"]
        self.assertEqual((client["owner"], client["provision_mode"]), ("odoo:odoo", "700"))
        self.assertNotIn("host_class", client)

    def test_each_unit_runs_isolated_talks_only_to_google_and_its_socket_and_waits_for_setup(self):
        for purpose, (unit_name, account, state, public, allowed, _) in self.SIGNERS.items():
            spec = self._spec(unit_name)
            unit = spec["content"]
            self.assertTrue(unit.startswith("[Unit]\n"), purpose)
            # Skipped, not restart-looping, until cloudkms_setup.py has written the key file and signer.env.
            self.assertIn(f"ConditionPathExists=/opt/hams/etc/{state}/signer.env\n", unit)
            self.assertIn(f"ConditionPathExists=/opt/hams/etc/{state}/gcp_service_account.json\n", unit)
            self.assertIn(f"User={account}\nGroup={account}\n", unit)
            self.assertIn("RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n", unit)
            self.assertIn("NoNewPrivileges=true\n", unit)
            self.assertIn("CapabilityBoundingSet=\n", unit)
            self.assertIn(f"ReadWritePaths=/opt/hams/etc/{state}\n", unit)
            self.assertIn(f"RuntimeDirectory={account}\nRuntimeDirectoryMode=0750\n", unit)
            for key, value in (
                ("PURPOSE", purpose), ("STATE_DIR", f"/opt/hams/etc/{state}"),
                ("SOCKET_PATH", f"/run/{account}/signer.sock"),
                ("CREDENTIALS_FILE", f"/opt/hams/etc/{state}/gcp_service_account.json"), ("ALLOWED_USERS", allowed),
            ):
                self.assertIn(f'Environment="RELAY_CA_{key}={value}"\n', unit, purpose)
            if public:
                self.assertIn(f'Environment="RELAY_CA_PUBLIC_DIR=/opt/hams/etc/{public}"\n', unit)
            self.assertIn(f"EnvironmentFile=/opt/hams/etc/{state}/signer.env\n", unit)
            main_py = "/opt/hams/daemons/relay_ca/signer_daemon.py"
            self.assertIn(f"ExecStartPre=/usr/bin/python3 {main_py} --start-test\n", unit)
            self.assertIn(f"ExecStart=/usr/bin/python3 {main_py}\n", unit)
            self.assertIn("WantedBy=multi-user.target\n", unit)
            self.assertNotIn("IPAddressAllow", unit)
            self.assertNotIn("WireGuard", unit)
            self.assertEqual((spec["host_class"], spec["environments"]), ("ca_signer", ["prod"]), purpose)

    def test_the_capability_root_signer_is_gone_from_the_manifest(self):
        text = json.dumps(infra.MANIFEST, default=str)
        for retired in ("hams-capability-ca", "hams_capability_ca", "capability_ca", "RELAY_CA_PURPOSE=capability"):
            self.assertNotIn(retired, text)

    def test_the_signers_call_google_so_they_are_external_fetch_and_opt_in_and_never_started_by_provisioning(self):
        names = {v[0] for v in self.SIGNERS.values()}
        self.assertEqual(names & infra.external_fetch_unit_names(), names)
        self.assertEqual(names & infra.opt_in_unit_names(), names)
        with patch.object(infra, "host_classes", return_value={"ca_signer"}):
            self.assertFalse(names & set(infra._smoketest_candidate_services()))
        for name in names:
            self.assertFalse(name in infra._activation_units_to_enable([name], is_test_env=False))

    def test_no_signer_unit_for_the_retired_pi500_host_or_for_wireguard_remains(self):
        paths = [e["path"] for e in infra.MANIFEST["static_files"]]
        self.assertNotIn("/opt/hams/systemd/hams-relay-ca-signer.service", paths)
        text = json.dumps(infra.MANIFEST, default=str)
        self.assertNotIn("RELAY_CA_BIND", text)
        self.assertNotIn("authorized_clients", text)

    def test_the_kms_client_library_is_provisioned(self):
        with open(infra.__file__, encoding="utf-8") as f:
            self.assertIn('"google-cloud-kms"', f.read())


class HostClassTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:host_classes]"""

    def test_plain_host_has_no_class_and_skips_class_specs(self):
        with tempfile.TemporaryDirectory() as tmp:
            classes = infra.host_classes(environ={}, path=os.path.join(tmp, "host_classes"))
        self.assertEqual(classes, set())
        self.assertTrue(infra._in_host_class({"path": "/x"}, classes))
        self.assertFalse(infra._in_host_class({"path": "/x", "host_class": "ca_signer"}, classes))
        self.assertTrue(infra._in_host_class({"path": "/x", "host_class": "ca_signer"}, {"ca_signer"}))

    def test_classes_come_from_the_environment_and_the_file_and_typos_are_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "host_classes")
            self.assertTrue(infra.record_host_class("ca_signer", path))
            self.assertFalse(infra.record_host_class("ca_signer", path), "idempotent")
            self.assertEqual(infra.host_classes(environ={}, path=path), {"ca_signer"})
            self.assertEqual(infra.host_classes(environ={"HAMS_HOST_CLASSES": "ca_signer"}, path=path + "x"),
                             {"ca_signer"})
            with open(path, "a") as f:
                f.write("# comment\nca_signr\n")
            with self.assertRaises(ValueError):
                infra.host_classes(environ={}, path=path)
            with self.assertRaises(ValueError):
                infra.record_host_class("ca_signr", path)

    def test_recording_a_class_after_a_hand_edited_file_without_a_final_newline_keeps_both_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "host_classes")
            with open(path, "w") as f:
                f.write("ca_signer")
            self.assertTrue(infra.record_host_class("b2_backup", path))
            self.assertEqual(infra.host_classes(environ={}, path=path), {"ca_signer", "b2_backup"})

    def test_a_plain_host_creates_no_signer_account_directory_file_or_unit(self):
        calls = []
        with patch.object(infra, "host_classes", return_value=set()), \
                patch.object(infra, "grp") as grp, patch.object(infra, "pwd") as pwd:
            grp.getgrnam.side_effect = KeyError
            pwd.getpwnam.side_effect = KeyError
            infra.provision_system_accounts(lambda cmd, **kw: calls.append(cmd), environment="prod")
        created = " ".join(" ".join(c) for c in calls)
        for account in ("hams_relay_ca", "hams_identity_ca"):
            self.assertNotIn(account, created)
        self.assertIn("hams_relay_signer", created, "the other signers are still created")
        with patch.object(infra, "host_classes", return_value={"ca_signer"}), \
                patch.object(infra, "grp") as grp, patch.object(infra, "pwd") as pwd:
            grp.getgrnam.side_effect = KeyError
            pwd.getpwnam.side_effect = KeyError
            calls.clear()
            infra.provision_system_accounts(lambda cmd, **kw: calls.append(cmd), environment="prod")
        joined = " ".join(" ".join(c) for c in calls)
        for account in ("hams_relay_ca", "hams_identity_ca"):
            self.assertIn(account, joined)
        with patch.object(infra, "host_classes", return_value=set()):
            self.assertNotIn("/opt/hams/etc/relay_ca", infra.get_mount_paths("prod", "ro"))
            self.assertIn("/opt/hams/etc/relay_ca_client", infra.get_mount_paths("prod", "ro"))
        with patch.object(infra, "host_classes", return_value={"ca_signer"}):
            self.assertIn("/opt/hams/etc/relay_ca", infra.get_mount_paths("prod", "ro"))
            self.assertIn("/opt/hams/etc/identity_ca", infra.get_mount_paths("prod", "ro"))

    def test_only_host_class_plan_touches_only_that_class(self):
        # Tests [@ANCHOR: infrastructure:provision_host_class]
        commands = []
        with patch.object(infra, "host_classes", return_value=set()), infra.planning() as plan:
            infra.provision_host_class("ca_signer", lambda cmd, **kw: commands.append(cmd))
        details = " ".join(f"{kind} {detail}" for kind, detail in plan.actions) + " " + " ".join(
            " ".join(c) for c in commands)
        for expected in ("hams_relay_ca", "hams_identity_ca", "/opt/hams/etc/relay_ca ",
                         "/opt/hams/etc/relay_ca_public", "/opt/hams/etc/identity_ca",
                         "hams-relay-ca.service", "hams-identity-ca.service",
                         "daemon-reload"):
            self.assertIn(expected, details)
        for unexpected in ("hams_relay_signer", "relay_ca_client", "enable", " start", "apt"):
            self.assertNotIn(unexpected, details)
        self.assertIn("usermod -a -G hams_relay_ca odoo", details)
        self.assertIn("usermod -a -G hams_identity_ca odoo", details)
        with self.assertRaises(ValueError):
            infra.provision_host_class("nonsense", lambda cmd, **kw: None)

    def test_class_gated_units_are_listed(self):
        tenant_units = {
            "hams-tenant@.service", "hams-tenant-firewall.service", "hams-tenant-backup.service",
            "hams-tenant-backup.timer", "hams-tenant-restore-test.service",
            "hams-tenant-restore-test.timer", "hams-tenant-health.service", "hams-tenant-health.timer",
            "hams-static@.service",
        }
        b2_units = {
            "hams-b2-backup.service", "hams-b2-backup.timer", "hams-b2-restore-test.service",
            "hams-b2-restore-test.timer", "hams-b2-backup-check.service", "hams-b2-backup-check.timer",
            "hams-backup-selftest.service", "hams-backup-selftest.timer",
        }
        self.assertEqual(
            infra.host_class_unit_names(),
            {"hams-relay-ca.service", "hams-identity-ca.service"} | tenant_units | b2_units
        )


class BackupSelftestUnitWindowTests(unittest.TestCase):
    """The weekly timer starts between 07:30 and 08:15 UTC and the pgBackRest full backup starts at 13:13 UTC (pgbackrest locks are not
    shared with this unit: it has its own PrivateTmp), so the unit must be killed well before then: 08:15 plus the timeout stays under 13:00."""

    def test_timeout_ends_before_the_daily_full_backup(self):
        unit = [s for s in infra.MANIFEST["static_files"] if s["path"].endswith("hams-backup-selftest.service")][0]["content"]
        hours = int(re.search(r"^TimeoutStartSec=(\d+)h$", unit, re.M).group(1))
        self.assertLessEqual(8.25 + hours, 13.0)


class BackupSelftestScratchMountTests(unittest.TestCase):
    """hams1 keeps its SSD out of the scratch restore: /var/lib/hams-backup-selftest/scratch is an NFS mount of a dev-box /storage directory
    (docs/runbooks/BACKUP_SELFTEST.md section 8). The unit must pull that mount in before it starts, and the mount sits under a ReadWritePaths
    directory, so the sandbox keeps seeing it. With no mount unit for the path the line only requires the parent filesystems."""

    def test_unit_requires_the_scratch_mount(self):
        unit = [s for s in infra.MANIFEST["static_files"] if s["path"].endswith("hams-backup-selftest.service")][0]["content"]
        self.assertIn("RequiresMountsFor=/var/lib/hams-backup-selftest/scratch\n", unit)
        self.assertIn("ReadWritePaths=/var/lib/hams-backup-selftest ", unit)


class BackupSelftestDirectoryTests(unittest.TestCase):
    """hams-backup-selftest.service lists /var/lib/hams-backup-selftest in ReadWritePaths; systemd fails the unit at namespace setup
    (status 226) when a ReadWritePaths directory is missing, and nothing created it. The state directory is 755 because the
    scratch directory inside it is chowned to postgres, which must be able to reach it; the config directory holds no keys but stays root-only."""

    def test_state_and_config_directories_exist_in_the_manifest_for_the_b2_backup_class(self):
        for path, mode in (("/var/lib/hams-backup-selftest", "755"), ("/opt/hams/etc/backup_selftest", "700")):
            found = [x for x in infra.MANIFEST["directories"] if x["path"] == path]
            self.assertEqual(len(found), 1, path)
            d = found[0]
            self.assertEqual((d["owner"], d["provision_mode"], d["host_class"], d["environments"]),
                             ("root:root", mode, "b2_backup", ["prod"]), path)


class TenantUnitExecPathTests(unittest.TestCase):
    """The tenant backup, restore-test and health services run as root, so they must run the root-owned
    deployed tree. On hams1 /opt/hams/hams_shared is a stale hams_com-owned copy without tenant_ctl.py,
    which made all three units fail with "can't open file"."""

    def test_tenant_ctl_services_use_the_deployed_root_owned_tree(self):
        specs = [s for s in infra.MANIFEST["static_files"]
                 if s["path"].startswith("/opt/hams/systemd/hams-tenant-") and "tenant_ctl.py" in s["content"]]
        self.assertEqual(len(specs), 3, [s["path"] for s in specs])
        for spec in specs:
            self.assertIn("/opt/hams/src/hams_open/hams_shared/tools/tenant_ctl.py", spec["content"], spec["path"])
            self.assertNotIn(" /opt/hams/hams_shared/", spec["content"], spec["path"])


class B2BackupManifestTests(unittest.TestCase):
    """Tests [@ANCHOR: b2_backup:tool]: the off-site backup is for hams1 only, never a test host,
    never started by provisioning, and quiet during the nightly Odoo window."""

    def _specs(self):
        return [s for s in infra.MANIFEST["static_files"] if "b2_backup" in s["path"] or "hams-b2-" in s["path"]]

    def test_every_b2_file_unit_and_directory_is_prod_only_and_class_gated(self):
        specs = self._specs()
        self.assertEqual(len(specs), 7, [s["path"] for s in specs])
        for spec in specs:
            self.assertEqual(spec["host_class"], "b2_backup", spec["path"])
            self.assertEqual(spec["environments"], ["prod"], spec["path"])
        for path in ("/opt/hams/etc/b2_backup", "/var/lib/hams-b2-backup"):
            d = [x for x in infra.MANIFEST["directories"] if x["path"] == path][0]
            self.assertEqual((d["owner"], d["provision_mode"], d["host_class"], d["environments"]),
                             ("root:root", "700", "b2_backup", ["prod"]))
        self.assertIn("b2_backup", infra.KNOWN_HOST_CLASSES)

    def test_config_uses_the_shared_bucket_under_its_own_files_prefix(self):
        spec = [s for s in self._specs() if s["path"].endswith("b2_backup/config.json")][0]
        backend = json.loads(spec["content"].replace("{{", "{").replace("}}", "}"))["backend"]
        self.assertEqual((backend["bucket"], backend["prefix"]), ("hams-com-prod-backups", "files/"))

    def test_config_backs_up_the_crypto_secret_as_a_file_source_not_its_directory(self):
        spec = [s for s in self._specs() if s["path"].endswith("b2_backup/config.json")][0]
        config = json.loads(spec["content"].replace("{{", "{").replace("}}", "}"))
        self.assertEqual([f["path"] for f in config["files"]], ["/var/lib/odoo/hams_crypto.secret"])
        self.assertNotIn("/var/lib/odoo", [p["path"] for p in config["paths"]])

    def test_config_enables_the_system_config_set(self):
        """[@ANCHOR: b2_backup:config_set]: the off-site set carries the system configuration (secrets stripped by the tool)."""
        spec = [s for s in self._specs() if s["path"].endswith("b2_backup/config.json")][0]
        config = json.loads(spec["content"].replace("{{", "{").replace("}}", "}"))
        self.assertIs(config["config_set"], True)

    def test_services_run_the_root_owned_deployed_tool(self):
        services = [s for s in self._specs() if s["path"].endswith(".service")]
        self.assertEqual(len(services), 3)
        for spec in services:
            self.assertIn("ExecStart=/usr/bin/python3 /opt/hams/src/hams_open/hams_shared/tools/b2_backup.py ",
                          spec["content"], spec["path"])
            self.assertNotIn("/opt/hams/hams_shared", spec["content"], spec["path"])

    def test_units_are_opt_in_so_provisioning_never_enables_or_starts_them(self):
        names = {os.path.basename(s["path"]) for s in self._specs() if s["path"].endswith((".service", ".timer"))}
        self.assertEqual(len(names), 6)
        self.assertTrue(names <= infra.opt_in_unit_names())
        self.assertFalse(names & infra.external_fetch_unit_names())
        self.assertFalse(infra._activation_units_to_enable(sorted(names), is_test_env=False))
        with patch.object(infra, "host_classes", return_value={"b2_backup"}):
            self.assertFalse(names & set(infra._smoketest_candidate_services()))
        with patch.object(infra, "host_classes", return_value=set()):
            self.assertFalse(names & set(infra._smoketest_candidate_services()))

    def test_backup_timer_avoids_the_nightly_odoo_window_and_the_service_is_throttled(self):
        by_name = {os.path.basename(s["path"]): s["content"] for s in self._specs()}
        timer = by_name["hams-b2-backup.timer"]
        match = re.search(r"OnCalendar=\*-\*-\* (\d\d):(\d\d):\d\d UTC", timer)
        self.assertTrue(match, timer)
        start = int(match.group(1)) * 60 + int(match.group(2))
        delay = int(re.search(r"RandomizedDelaySec=(\d+)m", timer).group(1))
        self.assertGreater(start, 20, "must start after 00:20 UTC")
        self.assertLess(start + delay, 24 * 60)
        for unit in ("hams-b2-backup.service", "hams-b2-restore-test.service"):
            text = by_name[unit]
            for line in ("Nice=19", "IOSchedulingClass=idle", "CPUQuota=100%", "ProtectSystem=strict",
                         "ConditionPathExists=/opt/hams/etc/b2_backup/b2_backup.env"):
                self.assertIn(line, text, unit)
        self.assertIn("b2_backup.py backup", by_name["hams-b2-backup.service"])
        self.assertIn("b2_backup.py restore-test", by_name["hams-b2-restore-test.service"])
        self.assertIn("b2_backup.py check", by_name["hams-b2-backup-check.service"])

    def test_shipped_config_is_valid_and_excludes_its_own_credentials(self):
        spec = [s for s in self._specs() if s["path"].endswith("b2_backup/config.json")][0]
        raw = json.loads(infra.format_env(spec["content"], {}))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w") as f:
                json.dump(raw, f)
            cfg = b2_backup.load_config(path)
        self.assertEqual(cfg.backend["endpoint"], "s3.us-east-005.backblazeb2.com")
        self.assertEqual(cfg.retention, {"daily": 14, "weekly": 8, "monthly": 12})
        etc = [p for p in cfg.paths if p["path"] == "/opt/hams/etc"][0]
        self.assertEqual(etc["exclude"], ["b2_backup/b2_backup.env"])
        # ADR 0106: the tenants live in hams_prod, so its filestore and database cover them. What is still
        # per tenant: the retired instances' archives (including tenant_ctl delete's final one) and the
        # static tree, both optional so a host without them does not fail the night.
        by_name = {p["name"]: p for p in cfg.paths}
        self.assertIn("filestore_hams_prod", by_name)
        self.assertEqual(cfg.databases, ["hams_prod"])
        self.assertEqual((by_name["tenant_archives"]["path"], by_name["tenant_archives"]["optional"]),
                         ("/opt/hams/backups/tenants", True))
        self.assertEqual((by_name["static_perens_com"]["path"], by_name["static_perens_com"]["optional"]),
                         ("/var/lib/hams-static/perens_com/static", True))
        self.assertFalse(by_name["filestore_hams_prod"]["optional"])
        self.assertEqual(cfg.env_file, "/opt/hams/etc/b2_backup/b2_backup.env")
        filestore = [p for p in cfg.paths if p["name"] == "filestore_hams_prod"][0]
        self.assertEqual(filestore["path"], "/var/lib/odoo/.local/share/Odoo/filestore/hams_prod")


class ExternalFetchUnitClassificationTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:external_fetch_unit_names]

    Standing rule (2026-10-03): a test or development machine never runs a unit that fetches
    from third-party servers. On 2026-10-02 `provision.py --test` enabled every timer and its
    smoketest started every service on fresh test hosts; one of them pulled the whole national
    licence database. The MANIFEST now marks each such unit "external_fetch". This class forces
    every systemd unit in the MANIFEST into exactly one of two audited buckets, so a new unit
    cannot be added without someone deciding which it is (by reading its daemon's code)."""

    # Read each daemon's code, 2026-10-02: none of these talks to a third-party server on its own.
    AUDITED_LOCAL_ONLY_UNITS = {
        "adif.ingress.service": "HTTP upload endpoint; only calls the local Odoo and RabbitMQ",
        "adif.processor.service": "RabbitMQ consumer; local Odoo only",
        "backup.worker.service": "runs only backup jobs an operator configured; idle otherwise",
        "cache-manager.service": "LISTENs on local PostgreSQL and writes the local Redis counter; fetches nothing",
        "callsign.parking.service": "answers HTTP for <callsign>.hams.com from one local PostgreSQL view; fetches nothing",
        "callsign.parking.tls.service": "TLS front for the parking page: copies decrypted bytes to the local parking daemon; fetches nothing",
        "callbook.dns.export.service": "reads Odoo, writes the local PowerDNS zone",
        "callbook.dns.export.timer": "activates callbook.dns.export.service (local)",
        "dx.firehose.service": "local websocket server over the local database",
        "hams-exception-report@.service": "posts to the local Odoo (ODOO_URL, loopback on hams1) and reads local journals; fetches nothing",
        "gdpr.csv.export.service": "local HTTP export server",
        "propagation-predict.service": "polls the local Odoo and runs the local voacapl engine; fetches nothing",
        "nec-antenna.service": "polls the local Odoo and runs the local nec2c engine; fetches nothing",
        "hamcall.idx.sync.service": "reads a licensed file already on disk; no timer",
        "hams-auth-gateway.service": "local server",
        "hams-turn.service": "coturn relays only what a credentialed client sends it; fetches nothing from a third party",
        "hams-llama-server.service": "llama.cpp serves a model file already on disk to loopback clients; it opens no outgoing connection (IPAddressDeny=any in the unit; built without libcurl)",
        "shack-console.service": "local static server on 127.0.0.1; serves embedded files, fetches nothing",
        "hams-pgbackrest-backup.path": "fires only on a spool file a configured backup job writes",
        "hams-pgbackrest-backup.service": "runs only for a configured backup job",
        "hams-pycache.service": "compiles local Python files",
        "hams-subcarrier-signer.service": "local signing socket",
        "hams-static@.service": "read-only loopback file server for a tenant's static tree; no outbound network at all",
        "hams-tenant@.service": "an Odoo tenant: loopback listener, local PostgreSQL socket; fetches nothing",
        "hams-tenant-firewall.service": "loads a local nftables table",
        "hams-tenant-backup.service": "local pg_dump and tar of tenant data",
        "hams-tenant-backup.timer": "activates hams-tenant-backup.service (local)",
        "hams-tenant-health.service": "checks local units, loopback HTTP and backup age",
        "hams-tenant-health.timer": "activates hams-tenant-health.service (local)",
        "hams-tenant-restore-test.service": "restores a local backup into a scratch database",
        "hams-b2-backup.service": "uploads encrypted backups to our own B2 bucket; fetches nothing from a third party",
        "hams-b2-backup.timer": "activates hams-b2-backup.service (own bucket)",
        "hams-b2-restore-test.service": "reads back our own B2 bucket into a scratch location and database",
        "hams-b2-restore-test.timer": "activates hams-b2-restore-test.service (own bucket)",
        "hams-backup-selftest.service": "checks our own pgBackRest repository and runs a kopia restore test against our own bucket; fetches nothing from a third party",
        "hams-backup-selftest.timer": "activates hams-backup-selftest.service (own repositories)",
        "hams-b2-backup-check.service": "reads two local status files",
        "hams-b2-backup-check.timer": "activates hams-b2-backup-check.service (local)",
        "hams-tenant-restore-test.timer": "activates hams-tenant-restore-test.service (local)",
        "hams.daemon.keys.service": "provisions daemon keys in the local database",
        "hams.data.relay.service": "serves map data from local Redis; no ingestion task",
        "hams.relay.bridge.service": "local websocket bridge to the local Odoo",
        "hams.simulated.band.service": "local server; STUN only while negotiating with a peer",
        "hams.simulated.bots.service": "local band client; speech model fetched once into a cache",
        "hams.simulated.observer.service": "local band client, same as the bots",
        "callbook.delta.export.service": "reads the local Odoo and signs through a local socket; no outside server",
        "callbook.delta.export.timer": "activates callbook.delta.export.service (local)",
        "relay.satellites.publish.service": "reads the local Odoo and signs through a local socket; no outside server",
        "relay.satellites.publish.timer": "activates relay.satellites.publish.service (local)",
        "relay.manuals.publish.service": "reads files of the deployed repository and signs through a local socket; no outside server",
        "relay.manuals.publish.timer": "activates relay.manuals.publish.service (local)",
        "pdns.sync.service": "RabbitMQ consumer writing to the local PowerDNS API",
        "pager-log-analyzer.service": "reads local log files and talks only to the local Redis; fetches nothing",
        "hams-site-monitor.service": "probes local ports, our own site and units; posts only to the operator's own webhook or SMTP",
        "hams-site-monitor.timer": "activates hams-site-monitor.service (local)",
        "stray.odoo.shell.detector.service": "inspects local processes",
        "stray.odoo.shell.detector.timer": "activates stray.odoo.shell.detector.service (local)",
        "web.bot.auth.directory.service": "signs a file in its own directory; AF_UNIX only, no network",
        "web.bot.auth.directory.timer": "activates web.bot.auth.directory.service (local)",
    }

    # Units seen running on test hosts in the 2026-10-02 incident; each must stay classified.
    INCIDENT_UNITS = (
        "fcc.uls.sync.service",
        "fcc.uls.sync.timer",
        "uk.ofcom.sync.timer",
        "au.acma.sync.timer",
        "de.bnetza.sync.timer",
        "br.anatel.sync.timer",
        "pota.sync.timer",
        "sota.sync.timer",
        "wa7bnm.contest.sync.timer",
        "arrl.hamfests.sync.timer",
    )

    def _unit_specs(self):
        return [
            spec for spec in infra.MANIFEST["static_files"]
            if "/systemd/" in spec["path"]
            and spec["path"].endswith((".service", ".timer", ".path"))
        ]

    def test_every_systemd_unit_is_classified_exactly_once(self):
        flagged = infra.external_fetch_unit_names()
        for spec in self._unit_specs():
            name = os.path.basename(spec["path"])
            in_local = name in self.AUDITED_LOCAL_ONLY_UNITS
            self.assertNotEqual(
                name in flagged,
                in_local,
                f"{name} must be either MANIFEST external_fetch or listed in "
                "AUDITED_LOCAL_ONLY_UNITS, not both and not neither -- read its daemon's code",
            )

    def test_audited_local_set_has_no_stale_names(self):
        names = {os.path.basename(spec["path"]) for spec in self._unit_specs()}
        stale = set(self.AUDITED_LOCAL_ONLY_UNITS) - names
        self.assertEqual(stale, set())

    def test_every_flag_is_a_non_empty_reason(self):
        for spec in infra.MANIFEST["static_files"]:
            if "external_fetch" in spec:
                self.assertIsInstance(spec["external_fetch"], str, spec["path"])
                self.assertTrue(spec["external_fetch"].strip(), spec["path"])

    def test_a_timer_and_its_service_are_classified_together(self):
        flagged = infra.external_fetch_unit_names()
        names = {os.path.basename(spec["path"]) for spec in self._unit_specs()}
        for name in names:
            if not name.endswith(".timer"):
                continue
            service = name[: -len(".timer")] + ".service"
            self.assertIn(service, names, name)
            self.assertEqual(name in flagged, service in flagged, f"{name} vs {service}")

    def test_every_copy_of_a_unit_carries_the_same_flag(self):
        # fcc.uls.sync has a second pair of entries for its dedicated egress host.
        seen = {}
        for spec in self._unit_specs():
            name = os.path.basename(spec["path"])
            seen.setdefault(name, set()).add(bool(spec.get("external_fetch")))
        for name, flags in seen.items():
            self.assertEqual(len(flags), 1, f"{name} is flagged in one entry but not another")

    def test_incident_units_are_classified_external(self):
        flagged = infra.external_fetch_unit_names()
        for name in self.INCIDENT_UNITS:
            self.assertIn(name, flagged)

    def test_system_startup_is_classified_because_it_starts_an_external_sync(self):
        # Its ExecStart is `systemctl start amsat.tle.sync.service`, and the smoketest used to
        # start it in test mode only (the daemons_to_skip check skips it in production).
        unit = next(
            spec for spec in infra.MANIFEST["static_files"]
            if spec["path"].endswith("/system-startup.service")
        )
        self.assertIn("amsat.tle.sync.service", unit["content"])
        self.assertIn("amsat.tle.sync.service", infra.external_fetch_unit_names())
        self.assertIn("system-startup.service", infra.external_fetch_unit_names())


class BootServiceUnitTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:boot_service_unit_names]

    Fails if a long-running production daemon would be left link-only (never started again after
    a reboot), or if a unit that needs a deliberate release step would be enabled at boot."""

    def test_the_known_production_daemons_are_enabled_at_boot(self):
        names = infra.boot_service_unit_names()
        for expected in (
            "backup.worker.service",
            "adif.ingress.service",
            "dx.firehose.service",
            "hams.simulated.band.service",
            "hams.simulated.bots.service",
            "hams.relay.bridge.service",
        ):
            self.assertIn(expected, names)

    def test_release_time_and_custody_units_stay_link_only(self):
        names = infra.boot_service_unit_names()
        for excluded in infra.BOOT_ENABLE_EXCLUDED_SERVICES:
            self.assertNotIn(excluded, names)
        self.assertIn("hams-auth-gateway.service", infra.BOOT_ENABLE_EXCLUDED_SERVICES)
        self.assertIn("hams-relay-ca.service", infra.BOOT_ENABLE_EXCLUDED_SERVICES)

    def test_no_oneshot_template_or_opt_in_unit_is_enabled_at_boot(self):
        names = infra.boot_service_unit_names()
        by_name = {os.path.basename(spec["path"]): spec for spec in infra.MANIFEST["static_files"]}
        for name in names:
            self.assertNotIn("@", name)
            self.assertNotIn("Type=oneshot", by_name[name]["content"], name)
            self.assertIn("WantedBy=multi-user.target", by_name[name]["content"], name)
        self.assertEqual(names & infra.opt_in_unit_names(), set())

    def test_every_excluded_unit_is_a_real_manifest_unit(self):
        # A stale exclusion would silently stop excluding anything if the unit were renamed.
        by_name = {os.path.basename(spec["path"]) for spec in infra.MANIFEST["static_files"]}
        for name in infra.BOOT_ENABLE_EXCLUDED_SERVICES:
            self.assertIn(name, by_name)

    def test_provisioning_only_enables_them_outside_test_and_hold_runs(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn(
            "boot_services = set() if (is_test_env or hold_odoo) else boot_service_unit_names()",
            source,
        )

    def test_a_production_run_enables_the_boot_services_it_links(self):
        linked = ["backup.worker.service", "odoo-fake.timer"]
        enabled = infra._activation_units_to_enable(linked, is_test_env=False)
        self.assertEqual(enabled, linked)


class ExternalFetchUnitsNeverActivatedInTestTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:activation_units_to_enable]
    Tests [@ANCHOR: infrastructure:smoketest_candidate_services]

    Fails if any external-fetch unit would be enabled or started in a test environment, and
    also if the flag silently dropped one from production."""

    def _linked_activation_units(self):
        # Same selection provision_environment()'s linking loop makes from /opt/hams/systemd.
        return sorted(
            {
                os.path.basename(spec["path"])
                for spec in infra.MANIFEST["static_files"]
                if spec["path"].startswith("/opt/hams/systemd/")
                and spec["path"].endswith((".timer", ".path"))
            }
        )

    def test_no_external_fetch_unit_is_enabled_in_a_test_environment(self):
        linked = self._linked_activation_units()
        enabled = infra._activation_units_to_enable(linked, is_test_env=True)
        flagged = infra.external_fetch_unit_names()
        self.assertEqual(set(enabled) & flagged, set())
        self.assertTrue(set(linked) & flagged, "expected some flagged timers to be linked")
        # Local timers are still enabled in test.
        self.assertIn("stray.odoo.shell.detector.timer", enabled)

    def test_production_enables_every_linked_unit_except_opt_in_ones(self):
        # Tests [@ANCHOR: infrastructure:opt_in_unit_names]
        linked = self._linked_activation_units()
        opt_in = infra.opt_in_unit_names()
        self.assertIn("code.review.sweep.timer", opt_in)
        self.assertIn("code.review.sweep.timer", linked)
        self.assertEqual(
            infra._activation_units_to_enable(linked, is_test_env=False),
            [unit for unit in linked if unit not in opt_in],
        )

    def test_an_opt_in_unit_is_enabled_only_when_named(self):
        linked = self._linked_activation_units()
        enabled = infra._activation_units_to_enable(
            linked, is_test_env=False, opt_in_units=("code.review.sweep.timer",)
        )
        self.assertIn("code.review.sweep.timer", enabled)
        # A test environment still never enables an external-fetch unit, opted in or not.
        enabled_test = infra._activation_units_to_enable(
            linked, is_test_env=True, opt_in_units=("code.review.sweep.timer",)
        )
        self.assertNotIn("code.review.sweep.timer", enabled_test)

    def test_au_pii_sync_timer_is_not_enabled_until_a_pii_source_exists(self):
        # Tests [@ANCHOR: infrastructure:opt_in_unit_names]
        # The daemon refuses placeholder PII and exits 1 every day (no real source), which pages the failed-units tracker.
        units = {"au.pii.sync.service", "au.pii.sync.timer"}
        self.assertTrue(units <= infra.opt_in_unit_names())
        enabled = infra._activation_units_to_enable(self._linked_activation_units(), is_test_env=False)
        self.assertFalse(units & set(enabled))

    def test_club_web_search_discovery_units_never_run_on_test_hosts_or_unasked(self):
        # Tests [@ANCHOR: infrastructure:external_fetch_unit_names]
        # Tests [@ANCHOR: infrastructure:opt_in_unit_names]
        # NIGHT_PLAN decision 67: a paid, third-party, search-grounded discovery pass. Both
        # the .service and the .timer must be external_fetch (never on a test host) AND opt_in
        # (never enabled in production until Bruce names it).
        units = {
            "club.web.search.discovery.service",
            "club.web.search.discovery.timer",
        }
        self.assertTrue(units <= infra.external_fetch_unit_names())
        self.assertTrue(units <= infra.opt_in_unit_names())
        linked = self._linked_activation_units()
        self.assertIn("club.web.search.discovery.timer", linked)
        for is_test_env in (True, False):
            enabled = infra._activation_units_to_enable(linked, is_test_env=is_test_env)
            self.assertFalse(units & set(enabled))
        for is_test_env in (True, False):
            started = infra._smoketest_candidate_services(True, is_test_env=is_test_env)
            self.assertNotIn("club.web.search.discovery.service", started)
        service = next(
            spec for spec in infra.MANIFEST["static_files"]
            if spec["path"].endswith("club.web.search.discovery.service")
        )
        self.assertIn(
            "ODOO_KEY_FILE=/opt/hams/etc/keys/club_search/club_web_search_discovery_service_internal.key",
            service["content"],
        )
        self.assertIn("--max-requests-per-day=", service["content"])

    def test_smoketest_candidates_skip_units_the_environment_does_not_install(self):
        """A prod-only unit (the site monitor) is not started by a --test smoketest."""
        for name in ("hams-site-monitor.service",):
            self.assertNotIn(name, infra._smoketest_candidate_services(True, is_test_env=True))
            self.assertIn(name, infra._smoketest_candidate_services(True, is_test_env=False))

    # [@ANCHOR: infrastructure:test_smoketest_fixtures]
    def test_no_unit_is_skipped_by_a_flag_in_the_test_smoketest(self):
        """A unit a test host cannot run gets a fixture, not a skip flag."""
        self.assertEqual([], [sf["path"] for sf in infra.MANIFEST["static_files"] if "smoketest_skip_in_test" in sf])
        test_started = infra._smoketest_candidate_services(True, is_test_env=True)
        for name in (
            "callbook.dns.export.service", "callbook.delta.export.service", "relay.satellites.publish.service",
            "relay.manuals.publish.service", "hams.simulated.band.service", "hams.simulated.observer.service",
        ):
            self.assertIn(name, test_started)

    def test_the_test_host_signer_has_no_kms_call_and_a_throwaway_key(self):
        text = sf_fixtures.relay_signer_test_dropin()
        for reset in ("ConditionPathExists=\n", "EnvironmentFile=\n", "ExecStartPre=\n"):
            self.assertIn(reset, text)
        self.assertIn("ExecStart=/usr/bin/python3 " + sf_fixtures.TEST_SIGNER_PATH, text)
        launcher = open(sf_fixtures.TEST_SIGNER_SOURCE).read()
        self.assertIn("ec.generate_private_key", launcher)
        self.assertNotIn("build_client", launcher)
        self.assertNotIn("open(", launcher)  # the key lives in memory only
        self.assertIn("hams-relay-signer.service", sf_fixtures.TEST_SUBSTITUTED_UNITS)
        with tempfile.TemporaryDirectory() as tmp:
            path = sf_fixtures.install_relay_signer_test_dropin(root=tmp)
            self.assertTrue(os.path.exists(path))
            self.assertTrue(os.path.exists(os.path.join(tmp, sf_fixtures.TEST_SIGNER_PATH.lstrip("/"))))

    def test_hamcall_sync_is_started_only_where_the_licensed_file_is(self):
        entry = next(sf for sf in infra.MANIFEST["static_files"] if sf["path"].endswith("hamcall.idx.sync.service"))
        self.assertEqual(sf_fixtures.HAMCALL_INSTALLED, entry["smoketest_requires_file"])
        with patch.object(os.path, "exists", side_effect=lambda p: False if p == sf_fixtures.HAMCALL_INSTALLED else True):
            self.assertNotIn("hamcall.idx.sync.service", infra._smoketest_candidate_services(True, is_test_env=True))
        with patch.object(os.path, "exists", return_value=True):
            self.assertIn("hamcall.idx.sync.service", infra._smoketest_candidate_services(True, is_test_env=True))

    def test_hamcall_copy_is_installed_for_one_run_and_removed_with_its_staged_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            staged = os.path.join(tmp, "staged.idx")
            dest = os.path.join(tmp, "opt", "hamcall.idx")
            with open(staged, "w") as f:
                f.write("W1AW 2020 1\n")
            env = {sf_fixtures.HAMCALL_STAGED_ENV: staged}
            owners = []
            installed = sf_fixtures.stage_hamcall_index(env, dest=dest, chown=lambda p, o: owners.append((p, o)))
            self.assertEqual(dest, installed)
            self.assertEqual(0o640, stat.S_IMODE(os.stat(dest).st_mode))
            self.assertEqual([(dest, sf_fixtures.HAMCALL_OWNER)], owners)
            # An operator's own file is neither replaced nor removed.
            self.assertIsNone(sf_fixtures.stage_hamcall_index(env, dest=dest))
            sf_fixtures.remove_hamcall_index(installed, env)
            sf_fixtures.remove_hamcall_index(installed, env)
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(staged))
            self.assertIsNone(sf_fixtures.stage_hamcall_index({}, dest=dest))

    def test_the_test_pdns_listens_on_a_loopback_port_that_is_not_53(self):
        text = sf_fixtures.pdns_test_dropin("/usr/sbin/pdns_server --config-name=gsqlite3")
        self.assertIn("ExecStart=\nExecStart=/usr/sbin/pdns_server --config-name=gsqlite3 ", text)
        self.assertIn("--local-address=127.0.0.1 --local-port=5300", text)
        self.assertNotEqual(53, sf_fixtures.PDNS_TEST_PORT)
        with tempfile.TemporaryDirectory() as tmp:
            path = sf_fixtures.install_pdns_test_dropin("/usr/sbin/pdns_server", root=tmp)
            self.assertTrue(path.endswith("pdns.service.d/zz-test-port.conf"))
            self.assertIn("--local-port=5300", open(path).read())

    def test_the_drop_ins_default_to_the_real_root_not_the_working_directory(self):
        import inspect as _inspect
        for fn in (sf_fixtures.install_pdns_test_dropin, sf_fixtures.install_observer_test_dropin,
                   sf_fixtures.install_relay_signer_test_dropin):
            self.assertEqual("/", _inspect.signature(fn).parameters["root"].default)
        for path in (sf_fixtures.TEST_SIGNER_PATH, sf_fixtures.OBSERVER_PYDEPS_DIR):
            self.assertTrue(path.startswith("/usr/local/lib/hams-test/"))  # readable by every service account

    def test_the_callbook_fixture_is_deterministic_idempotent_test_data(self):
        sql = sf_fixtures.callbook_fixture_sql()
        self.assertEqual(sql, sf_fixtures.callbook_fixture_sql())
        self.assertEqual(len(sf_fixtures.TEST_CALLBOOK_ROWS), sql.count("INSERT INTO ham_callbook"))
        self.assertEqual(len(sf_fixtures.TEST_CALLBOOK_ROWS), sql.count("WHERE NOT EXISTS"))
        self.assertIn("W1TST", sql)
        calls = []
        sf_fixtures.install_callbook_fixture(lambda *a, **k: calls.append((a, k)), "hams_test")
        self.assertEqual("hams_test", calls[0][0][0][calls[0][0][0].index("-d") + 1])
        with self.assertRaises(RuntimeError):
            sf_fixtures.install_callbook_fixture(lambda *a, **k: None, "hams_prod")
        self.assertIn("'' ", sf_fixtures.callbook_fixture_sql((("O'X", "A", "B", "C", "D", "E", "F", "G"),)).replace("''", "'' "))

    def test_the_fixture_element_set_passes_the_publishers_own_checksum(self):
        import importlib.util
        # Reached as hams_com/tools (a symlink to hams_shared/tools): the daemons directory is beside the path as named, not beside the real file.
        path = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "daemons", "relay_satellites", "publish.py"))
        if not os.path.exists(path):
            self.skipTest("run from hams_shared alone: hams_com daemons are not beside tools")
        spec = importlib.util.spec_from_file_location("relay_satellites_publish", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(module.tle_checksum_ok(sf_fixtures.TEST_TLE[1]))
        self.assertTrue(module.tle_checksum_ok(sf_fixtures.TEST_TLE[2]))
        self.assertIn("ham_satellite_tle", sf_fixtures.tle_fixture_sql())

    def test_band_keys_are_random_private_and_never_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            keys, bot = os.path.join(tmp, "band", "band_bot_keys"), os.path.join(tmp, "bots", "band.key")
            wrote = sf_fixtures.generate_band_keys(band_keys_file=keys, bot_key_file=bot)
            self.assertEqual([keys, bot], wrote)
            name, secret = open(keys).read().strip().split(":")
            self.assertEqual(sf_fixtures.BAND_KEYS_HOST_NAME, name)
            self.assertGreaterEqual(len(secret), 43)
            self.assertRegex(secret, r"^[A-Za-z0-9_=+/-]+$")
            self.assertEqual(secret, open(bot).read().strip())
            self.assertEqual(0o640, stat.S_IMODE(os.stat(keys).st_mode))
            self.assertEqual(0o600, stat.S_IMODE(os.stat(bot).st_mode))
            self.assertEqual([], sf_fixtures.generate_band_keys(band_keys_file=keys, bot_key_file=bot))
            grouped, owned = [], []
            sf_fixtures.generate_band_keys(band_keys_file=keys + "2", bot_key_file=bot + "2",
                                           chown=lambda path, who: owned.append((path, who)),
                                           chown_group=lambda path, group: grouped.append((path, group)))
            self.assertEqual([(keys + "2", "hams_band_keys")], grouped)
            self.assertEqual([(bot + "2", "odoo"), (os.path.dirname(bot + "2"), "odoo")], owned)
            self.assertNotEqual(sf_fixtures.new_band_secret(), sf_fixtures.new_band_secret())

    def test_deployed_source_layout_is_mirrored_for_the_units_that_run_from_it(self):
        dirs = sf_fixtures.unit_working_directories(infra.MANIFEST["static_files"])
        self.assertIn(("hams_com", "daemons/relay_satellites"), dirs)
        self.assertIn(("hams_com", "daemons/relay_manuals"), dirs)
        with tempfile.TemporaryDirectory() as tmp:
            src, dest = os.path.join(tmp, "com"), os.path.join(tmp, "deployed")
            os.makedirs(os.path.join(src, "daemons", "relay_manuals", "__pycache__"))
            with open(os.path.join(src, "daemons", "relay_manuals", "publish.py"), "w") as f:
                f.write("print(1)\n")
            copied = sf_fixtures.mirror_deployed_sources(infra.MANIFEST["static_files"], {"hams_com": src, "hams_open": os.path.join(tmp, "none")}, dest_root=dest)
            self.assertEqual([os.path.join(dest, "hams_com", "daemons", "relay_manuals")], copied)
            self.assertTrue(os.path.exists(os.path.join(copied[0], "publish.py")))
            self.assertFalse(os.path.exists(os.path.join(copied[0], "__pycache__")))

    def test_dnspython_is_a_manifest_apt_package_because_ham_ipv6net_depends_on_it(self):
        self.assertIn("python3-dnspython", {p["name"] for p in infra.MANIFEST["apt_packages"]})

    def test_the_exception_reporter_is_installed_with_the_module_it_imports(self):
        paths = {f.get("path") for f in infra.MANIFEST["static_files"]}
        self.assertIn("/opt/hams/daemons/exception_reporter.py", paths)
        self.assertIn("/opt/hams/daemons/pagerduty_maintenance.py", paths)

    def test_manual_catalog_files_reads_a_catalogue_whose_titles_are_lazy_translation_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            controllers = os.path.join(tmp, "ham_relay_bridge", "controllers")
            os.makedirs(controllers)
            with open(os.path.join(controllers, "binary_download.py"), "w") as f:
                f.write('MANUAL_CATALOG = {"a": {"title": _lt("A"), "module": "m1", "path": "data/a.html"},\n'
                        '                  "b": {"title": _lt("B"), "module": "m2", "path": "data/b.html"}}\n')
            self.assertEqual([os.path.join("ham_relay_bridge", "controllers", "binary_download.py"),
                              "m1/data/a.html", "m2/data/b.html"], sf_fixtures.manual_catalog_files(tmp))
        self.assertEqual([], sf_fixtures.manual_catalog_files("/nonexistent"))

    def test_observer_libraries_install_only_from_hash_pinned_wheels(self):
        with open(sf_fixtures.OBSERVER_REQUIREMENTS) as f:
            entries = sf_fixtures.parse_requirements(f.read())
        names = {n.lower() for n, _, _ in entries}
        self.assertLessEqual({"aiortc", "av"}, names)
        self.assertTrue(all(hashes for _, _, hashes in entries))
        with self.assertRaises(ValueError):
            sf_fixtures.parse_requirements("aiortc>=1\n")
        with self.assertRaises(ValueError):
            sf_fixtures.parse_requirements("aiortc==1.0\n")
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            sf_fixtures.install_observer_dependencies(lambda cmd, **k: calls.append(cmd), pydeps_dir=tmp)
            self.assertEqual(1, len(calls))
            for flag in ("--require-hashes", "--only-binary=:all:", "--no-deps"):
                self.assertIn(flag, calls[0])
            sf_fixtures.install_observer_dependencies(lambda cmd, **k: calls.append(cmd), pydeps_dir=tmp)
            self.assertEqual(1, len(calls))
        dropin = sf_fixtures.observer_test_dropin()
        self.assertIn("ODOO_URL=http://127.0.0.1:8069", dropin)
        self.assertNotIn("hams.com", dropin)

    def test_provision_environment_prepares_and_cleans_up_around_the_test_smoketest(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn("prepare_test_host_for_smoketest(", source)
        self.assertIn("cleanup_test_host_after_smoketest(hamcall_copy)", source)
        self.assertIn("finally:", source[source.index("prepare_test_host_for_smoketest("):])

    def test_hams_open_shared_daemon_modules_are_installed_flat(self):
        """backup.worker imports exception_reporter from PYTHONPATH=/opt/hams/daemons; provisioning must put it there."""
        paths = {sf["path"] for sf in infra.MANIFEST["static_files"]}
        for name in ("exception_reporter.py", "glyph_normalizer.py", "ssrf_safe_fetch.py", "club_spam.py"):
            self.assertIn("/opt/hams/daemons/" + name, paths)

    def test_the_units_of_the_ai_daemons_have_the_daemons_pythonpath(self):
        """The AI daemons import ai_quota.py and exception_reporter.py (flat in /opt/hams/daemons) to file the one quota
        ticket; credential.touch.timer lacked PYTHONPATH (hams_shared #379) and the two ticket.triage units did too."""
        units = {sf["path"]: sf for sf in infra.MANIFEST["static_files"]}
        for name in ("credential.touch.timer", "ticket.triage", "ticket.triage.event", "event.ai.enrichment"):
            body = units["/opt/hams/systemd/%s.service" % name]["content"]
            self.assertIn('Environment="PYTHONPATH=/opt/hams/daemons"', body, name)

    def test_smoketest_never_starts_an_opt_in_service_unless_named(self):
        self.assertNotIn(
            "code.review.sweep.service", infra._smoketest_candidate_services(True, is_test_env=False)
        )
        self.assertIn(
            "code.review.sweep.service",
            infra._smoketest_candidate_services(
                True, is_test_env=False, opt_in_units=("code.review.sweep.service",)
            ),
        )

    def test_provision_environment_enables_only_the_filtered_list(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn("_activation_units_to_enable(", source)
        self.assertIn("linked_activation_units, is_test_env", source)
        self.assertIn("for unit in units_to_enable:", source)
        self.assertNotIn("for unit in linked_activation_units:", source)

    def test_smoketest_never_lists_an_external_fetch_service_in_a_test_environment(self):
        # The one exception is the KMS signer, which a test host runs with a throwaway key and no network call.
        flagged = infra.external_fetch_unit_names() - sf_fixtures.TEST_SUBSTITUTED_UNITS
        for has_hams_com in (True, False):
            candidates = infra._smoketest_candidate_services(has_hams_com, is_test_env=True)
            self.assertEqual(set(candidates) & flagged, set())
        candidates = infra._smoketest_candidate_services(True, is_test_env=True)
        self.assertIn("adif.processor.service", candidates)

    def test_smoketest_still_starts_external_fetch_services_in_production(self):
        candidates = infra._smoketest_candidate_services(True, is_test_env=False)
        self.assertNotIn("qrz.scraper.service", candidates)
        self.assertIn("fcc.uls.sync.service", candidates)
        self.assertNotIn("system-startup.service", candidates)


class SmoketestTestModeTests(_SafePatchTestCase):
    """Tests [@ANCHOR: infrastructure:smoketest_test_mode_always_stops]

    Runs the real run_post_provision_smoketest() with systemctl replaced by a recorder."""

    FAILING_SERVICE = "gdpr.csv.export.service"

    def _fake_systemctl(self, calls, fail_service=None):
        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            stdout = ""
            returncode = 0
            if cmd[:2] == ["systemctl", "is-active"]:
                stdout = "inactive\n"
            elif cmd[:2] == ["systemctl", "is-failed"]:
                stdout = "active\n"
            elif cmd[:2] == ["systemctl", "start"] and cmd[-1] == fail_service:
                returncode = 1
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

        return fake_run

    def _run(self, is_test_env, fail_service=None):
        calls = []
        self.safe_patch_object(
            infra.subprocess, "run", side_effect=self._fake_systemctl(calls, fail_service)
        )
        self.safe_patch_object(infra.time, "sleep")
        self.safe_patch_object(infra, "_test_fixture_unit_problems", return_value=[])
        exited = False
        try:
            infra.run_post_provision_smoketest(has_hams_com=True, is_test_env=is_test_env)
        except SystemExit:
            exited = True
        return calls, exited

    @staticmethod
    def _started(calls):
        return [cmd[-1] for cmd in calls if cmd[:2] == ["systemctl", "start"]]

    @staticmethod
    def _stopped(calls):
        return [cmd[-1] for cmd in calls if cmd[:2] == ["systemctl", "stop"]]

    def test_test_mode_never_starts_an_external_fetch_service(self):
        calls, exited = self._run(is_test_env=True)
        self.assertFalse(exited)
        started = self._started(calls)
        self.assertTrue(started)
        self.assertEqual(set(started) & (infra.external_fetch_unit_names() - sf_fixtures.TEST_SUBSTITUTED_UNITS), set())

    def test_test_mode_fails_the_smoketest_when_a_fixture_unit_check_finds_a_problem(self):
        calls = []
        self.safe_patch_object(infra.subprocess, "run", side_effect=self._fake_systemctl(calls))
        self.safe_patch_object(infra.time, "sleep")
        self.safe_patch_object(infra, "_test_fixture_unit_problems", return_value=["hams.simulated.band.service is inactive"])
        with self.assertRaises(SystemExit):
            infra.run_post_provision_smoketest(has_hams_com=True, is_test_env=True)

    def test_test_mode_stops_what_it_started_on_success(self):
        calls, _ = self._run(is_test_env=True)
        self.assertEqual(sorted(self._stopped(calls)), sorted(self._started(calls)))

    def test_test_mode_stops_what_it_started_even_when_a_start_fails(self):
        calls, exited = self._run(is_test_env=True, fail_service=self.FAILING_SERVICE)
        self.assertTrue(exited, "a failed start must still fail the smoketest")
        started = self._started(calls)
        self.assertIn(self.FAILING_SERVICE, started)
        self.assertEqual(sorted(self._stopped(calls)), sorted(started))

    def test_production_starts_external_fetch_services_and_leaves_them_running(self):
        calls, exited = self._run(is_test_env=False)
        self.assertFalse(exited)
        self.assertIn("fcc.uls.sync.service", self._started(calls))
        self.assertEqual(self._stopped(calls), [])


class SharedOdooAccountRatchetTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:shared_odoo_account_ratchet]"""

    def test_every_unit_running_as_odoo_is_on_the_reviewed_list(self):
        running_as_odoo = infra.systemd_units_running_as(infra.MANIFEST, "odoo")
        unlisted = sorted(running_as_odoo - set(infra.SHARED_ODOO_ACCOUNT_UNITS))
        self.assertEqual(
            unlisted, [],
            "These units run as User=odoo and so can read every other daemon's key file. Give "
            "each its own account, or add it to SHARED_ODOO_ACCOUNT_UNITS in a reviewed change.",
        )

    def test_no_listed_unit_has_already_moved_off_the_odoo_account(self):
        running_as_odoo = infra.systemd_units_running_as(infra.MANIFEST, "odoo")
        stale = sorted(set(infra.SHARED_ODOO_ACCOUNT_UNITS) - running_as_odoo)
        self.assertEqual(
            stale, [],
            "These units no longer run as User=odoo; remove them from SHARED_ODOO_ACCOUNT_UNITS.",
        )

    def test_every_exemption_names_a_real_reason(self):
        """A unit stays on the shared account only with a written reason, so the list is a list of decisions."""
        for unit, reason in infra.SHARED_ODOO_ACCOUNT_UNITS.items():
            with self.subTest(unit=unit):
                self.assertIsInstance(reason, str)
                self.assertGreaterEqual(len(reason.split()), 12, "a reason, not a label")
                self.assertTrue(reason.strip().endswith((".", ")")), "a finished sentence")

    def test_the_two_permanently_privileged_units_say_so(self):
        for unit in ("hams.daemon.keys.service", "stray.odoo.shell.detector.service"):
            with self.subTest(unit=unit):
                self.assertIn("permanent", infra.SHARED_ODOO_ACCOUNT_UNITS[unit])

    # The pinned final list. Deliberately a literal in the test as well as the map in infrastructure.py: a unit cannot join the
    # shared odoo account by editing one place. When a unit moves to its own account, delete it here in the same change.
    PINNED_ODOO_UNITS = (
        "backup.worker.service",
        "hams.daemon.keys.service", "stray.odoo.shell.detector.service",
    )

    def test_exactly_the_pinned_units_run_as_odoo(self):
        self.assertEqual(tuple(sorted(infra.systemd_units_running_as(infra.MANIFEST, "odoo"))), self.PINNED_ODOO_UNITS)
        self.assertEqual(tuple(sorted(infra.SHARED_ODOO_ACCOUNT_UNITS)), self.PINNED_ODOO_UNITS)

    def test_the_permanent_odoo_units_are_exactly_the_two_privileged_ones(self):
        self.assertEqual(
            infra.PERMANENT_ODOO_ACCOUNT_UNITS,
            {"hams.daemon.keys.service", "stray.odoo.shell.detector.service"},
        )
        self.assertLessEqual(infra.PERMANENT_ODOO_ACCOUNT_UNITS, set(self.PINNED_ODOO_UNITS))

    def test_the_b2_units_carry_what_was_derived_safe(self):
        values = lambda u, d: infra.systemd_unit_directive_values(infra.MANIFEST, u, d)
        for unit in ("hams-b2-backup.service", "hams-b2-restore-test.service"):
            with self.subTest(unit=unit):
                self.assertEqual(infra.SANDBOX_BASELINE_EXEMPTIONS[unit][0], {"CapabilityBoundingSet"})
                self.assertEqual(values(unit, "NoNewPrivileges"), ["true"])
                self.assertEqual(values(unit, "RestrictAddressFamilies"), ["AF_INET", "AF_INET6", "AF_UNIX"])
        self.assertNotIn("hams-b2-backup-check.service", infra.SANDBOX_BASELINE_EXEMPTIONS)
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, "hams-b2-backup-check.service"), set())

    def test_the_units_with_their_own_account_are_found_under_that_account(self):
        # The same parser must see the existing dedicated-account units, or the two checks
        # above could pass on a parser that finds nothing.
        self.assertIn(
            "ncvec.sync.service",
            infra.systemd_units_running_as(infra.MANIFEST, "hamsd_ncvec_sync"),
        )


class SandboxBaselineTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:sandbox_baseline]: every server unit carries the ADR-0070 sandbox or is listed, with the
    directives it lacks and the reason."""

    def _server_units(self):
        return sorted(
            os.path.basename(e["path"]) for e in infra.MANIFEST["static_files"]
            if e["path"].endswith(".service") and infra._is_server_unit(e)
        )

    def test_the_parser_sees_a_gap_and_an_empty_capability_set(self):
        # A parser that reads every unit as complete would pass the ratchet below with nothing checked.
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, "hams-pycache.service"), set(infra.SANDBOX_BASELINE))
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, "ncvec.sync.service"), set())
        self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, "ncvec.sync.service", "CapabilityBoundingSet"), [])

    def test_the_gap_check_rejects_a_weaker_value_than_the_baseline(self):
        manifest = {"static_files": [{
            "path": "/opt/hams/systemd/x.service", "environments": ["prod"],
            "content": "[Service]\nProtectSystem=full\nProtectHome=no\nPrivateTmp=false\nNoNewPrivileges=false\n"
                       "PrivateDevices=true\nRestrictAddressFamilies=AF_UNIX\nCapabilityBoundingSet=\n",
        }]}
        self.assertEqual(
            infra.systemd_unit_sandbox_gaps(manifest, "x.service"),
            {"ProtectSystem", "ProtectHome", "PrivateTmp", "NoNewPrivileges"},
        )

    def test_every_server_unit_has_the_baseline_or_an_exact_listed_exemption(self):
        wrong = {}
        for unit in self._server_units():
            gaps = infra.systemd_unit_sandbox_gaps(infra.MANIFEST, unit)
            exempt = infra.SANDBOX_BASELINE_EXEMPTIONS.get(unit, (frozenset(), ""))[0]
            if gaps != set(exempt):
                wrong[unit] = {"lacks": sorted(gaps), "exempt": sorted(exempt)}
        self.assertEqual(
            wrong, {},
            "Each unit must carry ProtectSystem=strict, ProtectHome, PrivateTmp, NoNewPrivileges, PrivateDevices, "
            "RestrictAddressFamilies and CapabilityBoundingSet=, or be listed in SANDBOX_BASELINE_EXEMPTIONS with exactly "
            "the directives it lacks and a reason. A listed directive the unit now has must be removed from the list.",
        )

    def test_every_exemption_names_a_server_unit_and_gives_a_reason(self):
        units = set(self._server_units())
        for unit, (directives, reason) in infra.SANDBOX_BASELINE_EXEMPTIONS.items():
            with self.subTest(unit=unit):
                self.assertIn(unit, units)
                self.assertTrue(directives and directives <= set(infra.SANDBOX_BASELINE))
                self.assertGreaterEqual(len(reason.split()), 12)

    def test_a_unit_running_as_a_family_account_has_no_exemption(self):
        for unit in infra.FAMILY_ACCOUNT_UNITS:
            with self.subTest(unit=unit):
                exempt = infra.SANDBOX_BASELINE_EXEMPTIONS.get(unit, (frozenset(),))[0]
                if infra.FAMILY_ACCOUNT_UNITS[unit].get("agent_sudo"):
                    self.assertEqual(exempt, {"NoNewPrivileges"})
                else:
                    self.assertEqual(exempt, frozenset())

    def test_the_key_bootstrapper_is_hardened_and_only_protect_system_is_relaxed(self):
        unit = "hams.daemon.keys.service"
        self.assertEqual(infra.SANDBOX_BASELINE_EXEMPTIONS[unit][0], {"ProtectSystem"})
        values = lambda d: infra.systemd_unit_directive_values(infra.MANIFEST, unit, d)
        self.assertEqual(values("ProtectSystem"), ["full"])
        self.assertEqual(values("NoNewPrivileges"), ["true"])
        self.assertEqual(values("User"), ["odoo"])
        # It must still be able to write every key directory: nothing narrows ReadWritePaths for it.
        self.assertEqual(values("ReadWritePaths"), [])
        self.assertEqual(values("ProtectHome"), ["read-only"])


class SimulatedBandUnitHardeningTests(unittest.TestCase):
    """The simulated-band units' ADR-0070 lines, pinned against what their libraries need.

    The SFU's WebRTC library lists the host's interfaces over a netlink socket; a unit without AF_NETLINK
    offers no host candidates, so audio never connects on a network without internet. The bots' one process
    runs a thread per receiver and decoder, so a small TasksMax silently deafens a robot."""

    SERVICES = ("hams.simulated.band.service", "hams.simulated.bots.service", "hams.simulated.observer.service")

    def _values(self, unit, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, unit, directive)

    def test_every_webrtc_unit_may_open_a_netlink_socket(self):
        for unit in self.SERVICES:
            with self.subTest(unit=unit):
                families = self._values(unit, "RestrictAddressFamilies")
                self.assertEqual(sorted(families), ["AF_INET", "AF_INET6", "AF_NETLINK", "AF_UNIX"])

    def test_the_band_server_needs_no_hand_placed_netlink_drop_in(self):
        # Production once carried hams.simulated.band.service.d/30-netlink.conf by hand; the unit itself now says it.
        content = next(e["content"] for e in infra.MANIFEST["static_files"] if e["path"].endswith("/hams.simulated.band.service"))
        self.assertRegex(content, r"(?m)^RestrictAddressFamilies=.*\bAF_NETLINK\b")
        self.assertNotIn("\nRestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX\n", content)

    def test_the_bots_and_the_observer_can_file_safety_tickets(self):
        # main.create_safety_ticket() loads hams_config.load_credentials(), which exits the process without ODOO_KEY_FILE:
        # the Observer's flag of 2026-10-17 never became a ticket because its unit had no key file.
        for unit in ("hams.simulated.bots.service", "hams.simulated.observer.service"):
            with self.subTest(unit=unit):
                key_files = [v.strip('"') for v in self._values(unit, "Environment") if v.strip('"').startswith("ODOO_KEY_FILE=")]
                self.assertEqual(key_files, ["ODOO_KEY_FILE=/opt/hams/etc/keys/simbots/ai_safety_reporting_service_internal.env"])
                self.assertIn("/opt/hams/etc/common.env", self._values(unit, "EnvironmentFile"))  # DB_NAME, which hams_config needs

    def test_the_rest_of_the_sandbox_is_still_whole(self):
        for unit in self.SERVICES:
            with self.subTest(unit=unit):
                self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, unit), set())
                self.assertNotIn(unit, infra.SANDBOX_BASELINE_EXEMPTIONS)
                # No capability is added back: the network stack needs none for unprivileged UDP and netlink reads.
                self.assertEqual(self._values(unit, "CapabilityBoundingSet"), [])

    def test_the_bot_fleet_has_a_thread_limit_above_its_measured_baseline_with_room_for_people(self):
        # Ten robots idle at about 242 threads and gain about 16 per person who transmits.
        limit = self._values("hams.simulated.bots.service", "TasksMax")
        self.assertEqual(len(limit), 1)
        self.assertGreaterEqual(int(limit[0]), 4096)
        self.assertGreaterEqual(int(limit[0]), 242 + 16 * 100)

    def test_the_observer_has_a_thread_limit_for_one_receiver_per_person(self):
        limit = self._values("hams.simulated.observer.service", "TasksMax")
        self.assertEqual(len(limit), 1)
        self.assertGreaterEqual(int(limit[0]), 1024)

    def test_the_band_server_keeps_the_default_thread_limit_not_a_small_one(self):
        # The async runtime sizes its own pool; a low cap would be a new way to fail silently.
        self.assertEqual(self._values("hams.simulated.band.service", "TasksMax"), [])


class SimulatedBandRecordingProvisioningTests(unittest.TestCase):
    """The Simulated Band's QSO recording directory and the drop-in that turns recording on.

    On hams1, HAMS_QSO_RECORDING_DIR alone would have panicked the SFU, because the unit is
    ProtectSystem=strict with an empty ReadWritePaths=; Odoo reads the same path from a system parameter. Recordings are
    kept forever (Bruce's standing rule), so provisioning creates the directory and nothing ever deletes in it."""

    UNIT = "hams.simulated.band.service"
    PATH = "/var/lib/hams/qso_recordings"
    DROPIN = "/etc/systemd/system/hams.simulated.band.service.d/qso-recording.conf"

    def _dropin(self):
        matches = [e for e in infra.MANIFEST["static_files"] if e["path"] == self.DROPIN]
        self.assertEqual(len(matches), 1, "the MANIFEST must carry exactly one qso-recording.conf drop-in")
        return matches[0]

    def _directory(self):
        matches = [d for d in infra.MANIFEST["directories"] if d["path"] == self.PATH]
        self.assertEqual(len(matches), 1, "the MANIFEST must carry exactly one recordings directory")
        return matches[0]

    def test_the_dropin_sets_the_variable_and_opens_the_same_path_for_writing(self):
        text = self._dropin()["content"]
        self.assertIn("[Service]\n", text)
        self.assertIn('Environment="HAMS_QSO_RECORDING_DIR=' + self.PATH + '"\n', text)
        self.assertIn("ReadWritePaths=" + self.PATH + "\n", text)
        # One path in both lines, and nothing else writable.
        self.assertEqual(set(re.findall(r"/var/lib/[\w/]+", text)), {self.PATH})

    def test_the_directory_is_the_band_accounts_private_and_production_only(self):
        # Since 2026-11-07 the SFU runs as hamsd_simband; odoo reads the recordings through the group (it only lists and opens
        # them), and recursive_owner hands the recordings written as odoo to the new account.
        spec = self._directory()
        self.assertEqual(spec["owner"], "hamsd_simband:hamsd_simband")
        self.assertEqual(spec["provision_mode"], "750")
        self.assertTrue(spec["recursive_owner"])
        self.assertEqual(spec["environments"], ["prod"])
        self.assertNotIn("runtime_mount", spec)
        self.assertNotIn("preserve_existing", spec)
        account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_simband"][0]
        self.assertIn("odoo", account["add_to_users"])
        self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, "UMask"), ["0027"])

    def test_the_dropin_is_root_owned_world_readable_and_production_only(self):
        spec = self._dropin()
        self.assertEqual(spec["owner"], "root:root")
        self.assertEqual(spec["mode"], "644")
        self.assertEqual(spec["environments"], ["prod"])

    def test_the_unit_runs_as_the_directory_owner_and_keeps_an_empty_base_write_list(self):
        # The base unit stays writable nowhere: a test environment has no recordings directory, and a missing
        # ReadWritePaths= target fails the unit (226/NAMESPACE). The drop-in adds the path in production only.
        self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, "User"), [self._directory()["owner"].split(":")[0]])
        self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, "ReadWritePaths"), [])
        self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, "ProtectSystem"), ["strict"])
        content = next(e["content"] for e in infra.MANIFEST["static_files"] if e["path"].endswith("/" + self.UNIT))
        self.assertNotIn("HAMS_QSO_RECORDING_DIR", content)

    def test_nothing_in_the_provisioning_deletes_recordings(self):
        # Retained forever: no cron, timer or unit in the MANIFEST may touch the directory except to read it.
        for spec in infra.MANIFEST["static_files"]:
            if spec["path"] == self.DROPIN:
                continue
            text = spec.get("content") or ""
            if self.PATH in text:
                self.assertNotRegex(text, r"(?i)\b(rm|find\b.*-delete|tmpfiles|systemd-tmpfiles)\b", spec["path"])


class OdooUnitSecondTierTests(unittest.TestCase):
    """The second sandbox tier on four units that still run as odoo (daemon OS isolation, 2026-11-07), each derived from its
    daemon's code: none sets a kernel tunable, loads a module, reads the kernel log, writes a cgroup, sets the clock, makes a
    namespace, asks for realtime scheduling, creates a setuid or setgid file or changes personality. Units whose needs come from
    configuration or from tools that use those features are left out on purpose: pager-os-monitor (remediation commands and checks
    configured in Odoo), backup.worker (kopia restore may recreate setuid files), the agent units (the CLI's own sandbox), the
    simulated bots (native speech libraries, unmeasured) and the relay units (Bruce reviews them)."""

    SECOND_TIER = {
        "ProtectKernelTunables": ["true"], "ProtectKernelModules": ["true"], "ProtectKernelLogs": ["true"],
        "ProtectControlGroups": ["true"], "ProtectClock": ["true"], "RestrictNamespaces": ["true"],
        "RestrictRealtime": ["true"], "RestrictSUIDSGID": ["true"], "LockPersonality": ["true"],
        "SystemCallArchitectures": ["native"],
    }
    UNITS = ("stray.odoo.shell.detector.service",)

    def test_the_unit_carries_the_second_tier(self):
        for unit in self.UNITS:
            for directive, value in self.SECOND_TIER.items():
                with self.subTest(unit=unit, directive=directive):
                    self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, directive), value)

    def test_they_still_share_odoo_so_no_proc_hiding_or_umask(self):
        # The stray detector must see every odoo process (ps -eo).
        for unit in self.UNITS:
            with self.subTest(unit=unit):
                self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "User"), ["odoo"])
                for directive in ("ProtectProc", "ProcSubset", "UMask"):
                    self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, directive), [])

    def test_the_units_left_out_are_still_left_out(self):
        # A unit that gains RestrictNamespaces or RestrictSUIDSGID later must be a reviewed change: the reasons are above.
        for unit in ("backup.worker.service",):
            with self.subTest(unit=unit):
                self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "RestrictNamespaces"), [])


class AdifPipelineAccountTests(unittest.TestCase):
    """adif.ingress and adif.processor, each on its own account (daemon OS isolation): the two units hold different Odoo service logins and the
    RPC guard binds one unix user to one login, so they cannot share an account. The three spool directories were hams_com 770, shared with
    Odoo; they are now the accounts', and Odoo reaches the upload spool through the ingress group."""

    UNITS = ("adif.ingress.service", "adif.processor.service")
    ACCOUNTS = {"adif.ingress.service": "hamsd_adif_ingress", "adif.processor.service": "hamsd_adif_processor"}

    def _values(self, unit, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, unit, directive)

    def test_both_units_run_as_the_account_and_left_the_shared_odoo_list(self):
        for unit in self.UNITS:
            with self.subTest(unit=unit):
                self.assertEqual((self._values(unit, "User"), self._values(unit, "Group")), ([self.ACCOUNTS[unit]], [self.ACCOUNTS[unit]]))
                self.assertEqual(infra.FAMILY_ACCOUNT_UNITS[unit]["user"], self.ACCOUNTS[unit])
                self.assertNotIn(unit, infra.SHARED_ODOO_ACCOUNT_UNITS)

    def test_the_spool_directories_belong_to_the_account_and_only_the_upload_spool_is_open_to_odoo(self):
        modes = {d["path"]: (d["owner"], d["provision_mode"]) for d in infra.MANIFEST["directories"]}
        self.assertEqual(modes["/opt/hams/spool/adif_uploads"], ("hamsd_adif_ingress:hamsd_adif_ingress", "2770"))
        self.assertEqual(modes["/opt/hams/spool/adif_queue"], ("hamsd_adif_processor:hamsd_adif_processor", "750"))
        self.assertEqual(modes["/opt/hams/failed_input"], ("hamsd_adif_processor:hamsd_adif_processor", "750"))
        self.assertEqual(modes["/opt/hams/etc/keys/adif_ingress"], ("odoo:hamsd_adif_ingress", "750"))
        self.assertEqual(modes["/opt/hams/etc/keys/adif_processor"], ("odoo:hamsd_adif_processor", "750"))

    def test_the_writable_paths_are_the_spool_directories_and_nothing_wider(self):
        self.assertEqual(self._values("adif.ingress.service", "ReadWritePaths"), ["/opt/hams/spool/adif_uploads"])
        self.assertEqual(sorted(self._values("adif.processor.service", "ReadWritePaths")),
                         ["/opt/hams/failed_input", "/opt/hams/spool/adif_queue"])

    def test_each_unit_reads_its_own_key_from_the_family_directory_and_no_wide_environment_file(self):
        keys = {
            "adif.ingress.service": "/opt/hams/etc/keys/adif_ingress/logbook_api_service_internal.key",
            "adif.processor.service": "/opt/hams/etc/keys/adif_processor/logbook_sync_service_internal.key",
        }
        for unit, key in keys.items():
            with self.subTest(unit=unit):
                self.assertIn(f'"ODOO_KEY_FILE={key}"', self._values(unit, "Environment"))
                loaded = {os.path.basename(v.lstrip("-")) for v in self._values(unit, "EnvironmentFile")}
                self.assertEqual(loaded, {"common.env", "rabbitmq.env"})
                self.assertEqual(self._values(unit, "UMask"), ["0027"])
                self.assertEqual(self._values(unit, "ProtectProc"), ["invisible"])


    def test_both_units_hold_the_reporter_key_group_so_the_in_process_crash_report_works(self):
        """The in-process report reads keys/exception_report/exception_reporter.env (odoo:hamsd_exception_report 0640); the account is
        not in that group, so each unit names it for itself, and only the one group (a unit never gains a group by account membership)."""
        for unit in self.UNITS:
            with self.subTest(unit=unit):
                account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == self.ACCOUNTS[unit]][0]
                self.assertNotIn("hamsd_exception_report", account.get("member_of", []))
                self.assertEqual(self._values(unit, "SupplementaryGroups"), ["hamsd_exception_report"])

    def test_every_unix_user_maps_to_exactly_one_odoo_service_login(self):
        """hams_rpc_guard `unix_peers` is `<unix user>=<service login>`: a unix user running two units with different ODOO_USER values cannot be
        bound. This holds for every unit in the MANIFEST, not only the ADIF pair."""
        import re
        logins = {}
        for entry in infra.MANIFEST["static_files"]:
            content = entry.get("content") or ""
            if not entry["path"].endswith(".service") or "ODOO_USER=" not in content:
                continue
            user = re.search(r"^User=(\S+)", content, re.M)
            login = re.search(r'ODOO_USER=([^"\s]+)', content).group(1)
            logins.setdefault(user.group(1) if user else "root", {}).setdefault(login, []).append(os.path.basename(entry["path"]))
        for user, by_login in logins.items():
            with self.subTest(user=user):
                self.assertEqual(len(by_login), 1, f"{user} runs units with different Odoo logins: {by_login}")



class TicketTriageAccountTests(unittest.TestCase):
    """ticket.triage (timer and event units) on its own account, hamsd_ticket_triage (daemon OS isolation): the MCP server the model starts runs as
    it too and shares its key and state directory, Odoo writes the wake-up spool through the group, and the account's only reaches into others are one
    CLI wrapper line and the root stop helper in one argument shape."""

    UNITS = ("ticket.triage.service", "ticket.triage.event.service")

    def _values(self, unit, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, unit, directive)

    def _static(self, path):
        return [e for e in infra.MANIFEST["static_files"] if e["path"] == path][0]

    def test_both_units_run_as_the_account_and_left_the_shared_odoo_list(self):
        for unit in self.UNITS:
            with self.subTest(unit=unit):
                self.assertEqual((self._values(unit, "User"), self._values(unit, "Group")), (["hamsd_ticket_triage"], ["hamsd_ticket_triage"]))
                self.assertEqual(self._values(unit, "SupplementaryGroups"), ["hamsd_exception_report"])
                self.assertNotIn(unit, infra.SHARED_ODOO_ACCOUNT_UNITS)
                # The stop helper reads other uids' processes and signals them: no ProtectProc, CAP_KILL kept for it.
                self.assertEqual(self._values(unit, "ProtectProc"), [])
                self.assertEqual(self._values(unit, "CapabilityBoundingSet"), ["CAP_SETUID", "CAP_SETGID", "CAP_KILL"])
        self.assertEqual(self._values("ticket.triage.service", "ReadWritePaths"), [f"{infra.ACCOUNT_HOME_PARENT}/hams_ai_agent"])
        self.assertEqual(sorted(self._values("ticket.triage.event.service", "ReadWritePaths")),
                         sorted([f"{infra.ACCOUNT_HOME_PARENT}/hams_ai_agent", "/opt/hams/spool/ticket_triage"]))

    def test_the_spool_is_the_accounts_and_odoo_writes_into_it_through_the_group(self):
        directories = {d["path"]: (d["owner"], d["provision_mode"]) for d in infra.MANIFEST["directories"]}
        self.assertEqual(directories["/opt/hams/spool/ticket_triage"], ("hamsd_ticket_triage:hamsd_ticket_triage", "2770"))
        self.assertEqual(directories["/opt/hams/etc/keys/ticket_triage"], ("odoo:hamsd_ticket_triage", "750"))
        account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_ticket_triage"][0]
        self.assertEqual(account["add_to_users"], ["odoo"])

    def test_the_mcp_server_runs_as_the_account_with_the_key_in_its_family_directory(self):
        self.assertEqual(self._static("/etc/sudoers.d/hams_ai_agent-mcp-servers")["content"],
                         "hams_ai_agent ALL=(hamsd_ticket_triage) NOPASSWD: /usr/local/sbin/run-ticket-triage-mcp.sh\n")
        wrapper = self._static("/usr/local/sbin/run-ticket-triage-mcp.sh")["content"]
        self.assertIn("export ODOO_KEY_FILE=/opt/hams/etc/keys/ticket_triage/ai_triage_service_internal.key\n", wrapper)

    def test_the_accounts_sudoers_lines_are_exactly_the_cli_wrapper_and_the_pinned_stop_helper(self):
        lines = sorted(
            line for entry in infra.MANIFEST["static_files"] if entry["path"].startswith("/etc/sudoers.d/")
            for line in entry["content"].splitlines() if line.startswith("hamsd_ticket_triage ")
        )
        self.assertEqual(lines, [
            "hamsd_ticket_triage ALL=(hams_ai_agent) NOPASSWD: /usr/local/sbin/run-hams-triage-claude.sh",
            "hamsd_ticket_triage ALL=(root) NOPASSWD: /usr/local/sbin/hams-triage-stop [0-9]* KILL",
        ])
        helper = self._static("/usr/local/sbin/hams-triage-stop")
        self.assertEqual((helper["owner"], helper["mode"], helper["environments"]), ("root:root", "755", ["prod"]))
        self.assertIn('ALLOWED_USERS = ("hamsd_ticket_triage", "hams_ai_agent")', infra.render_static_content(helper, {}))

    def test_the_helper_copy_is_the_deploy_file_of_hams_com(self):
        here = os.path.dirname(os.path.abspath(__file__))
        found = [path for path in (os.path.join(here, up, "hams_com", "daemons", "ticket_triage_agent", "deploy", "hams-triage-stop")
                                   for up in ("../..", "../../..")) if os.path.exists(path)]
        if not found:
            self.skipTest("the hams_com daemons tree is not beside this checkout")
        with open(found[0], encoding="utf-8") as handle:
            self.assertEqual(infra.render_static_content(self._static("/usr/local/sbin/hams-triage-stop"), {}), handle.read())


class CredentialTouchAccountTests(unittest.TestCase):
    """credential.touch.timer on its own account, hamsd_credential_touch (daemon OS isolation): no key, no environment file, one sudoers
    line per agent that pins the wrapper and the probe's one argument, and the exception reporter's key group for the quota ticket."""

    UNIT = "credential.touch.timer.service"
    PROBE = r"-p Reply\ with\ exactly\:\ OK"

    def _values(self, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, directive)

    def test_the_unit_runs_as_its_own_account_and_left_the_shared_odoo_list(self):
        self.assertEqual((self._values("User"), self._values("Group")), (["hamsd_credential_touch"], ["hamsd_credential_touch"]))
        self.assertNotIn(self.UNIT, infra.SHARED_ODOO_ACCOUNT_UNITS)
        self.assertEqual(self._values("EnvironmentFile"), [])
        self.assertEqual(self._values("SupplementaryGroups"), ["hamsd_exception_report"])
        self.assertEqual(sorted(self._values("ReadWritePaths")),
                         [f"{infra.ACCOUNT_HOME_PARENT}/hams_ai_agent", f"{infra.ACCOUNT_HOME_PARENT}/hams_event_agent"])

    def test_the_sudoers_file_has_exactly_one_pinned_line_per_agent(self):
        grant = [e for e in infra.MANIFEST["static_files"] if e["path"] == "/etc/sudoers.d/credential-touch-claude-sandbox"][0]
        self.assertEqual(grant["content"].splitlines(), [
            "hamsd_credential_touch ALL=(hams_ai_agent) NOPASSWD: /usr/local/sbin/run-hams-ai-agent-claude.sh " + self.PROBE,
            "hamsd_credential_touch ALL=(hams_event_agent) NOPASSWD: /usr/local/sbin/run-hams-event-agent-claude.sh " + self.PROBE,
        ])
        self.assertEqual((grant["owner"], grant["mode"]), ("root:root", "440"))

    def test_the_pinned_probe_is_the_daemons_own_argument_and_the_wrappers_are_the_ones_it_names(self):
        here = os.path.dirname(os.path.abspath(__file__))
        candidates = [os.path.join(here, up, "hams_com", "daemons", "credential_touch", "main.py") for up in ("../..", "../../..")]
        found = [path for path in candidates if os.path.exists(path)]
        if not found:
            self.skipTest("the hams_com daemons tree is not beside this checkout")
        source = open(found[0], encoding="utf-8").read()
        self.assertIn('TOUCH_PROMPT = "Reply with exactly: OK"', source)
        for agent, command in infra.FAMILY_ACCOUNT_UNITS[self.UNIT]["agent_sudo"].items():
            self.assertIn(f'("{agent}", "{command.split()[0]}")', source)

    def test_the_sudoers_file_parses_with_visudo(self):
        visudo = shutil.which("visudo", path=os.environ.get("PATH", "") + ":/usr/sbin")
        if not visudo:
            self.skipTest("visudo is not installed")
        grant = [e for e in infra.MANIFEST["static_files"] if e["path"] == "/etc/sudoers.d/credential-touch-claude-sandbox"][0]
        with tempfile.NamedTemporaryFile("w", suffix=".sudoers", delete=False) as handle:
            handle.write(grant["content"])
        try:
            result = subprocess.run([visudo, "-c", "-q", "-f", handle.name], capture_output=True, text=True)
        finally:
            os.unlink(handle.name)
        self.assertEqual(result.returncode, 0, result.stderr)


class EventEnrichmentAccountTests(unittest.TestCase):
    """event.ai.enrichment on its own account, hamsd_event_enrichment (daemon OS isolation): the Odoo key is in keys/event_enrichment, the MCP
    server the model starts runs as the same account (not odoo), the Web Bot Auth key is the account's own, and the one reach into another account is
    one sudoers line for the CLI wrapper."""

    UNIT = "event.ai.enrichment.service"

    def _values(self, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, directive)

    def _static(self, path):
        return [e for e in infra.MANIFEST["static_files"] if e["path"] == path][0]

    def test_the_unit_runs_as_its_own_account_and_holds_only_the_reporter_group_and_the_search_credential(self):
        self.assertEqual((self._values("User"), self._values("Group")), (["hamsd_event_enrichment"], ["hamsd_event_enrichment"]))
        self.assertEqual(self._values("SupplementaryGroups"), ["hamsd_exception_report"])
        self.assertEqual(self._values("LoadCredential"), ["google_search_api_key:/etc/hams-event-enrichment/google_search_api_key"])
        self.assertEqual({os.path.basename(v) for v in self._values("EnvironmentFile")}, {"common.env"})
        self.assertEqual(sorted(self._values("ReadWritePaths")), sorted([
            f"{infra.ACCOUNT_HOME_PARENT}/hams_event_agent", "/opt/hams/spool/web_bot_auth_keys/hamsd_event_enrichment"]))

    def test_the_key_lives_in_the_family_directory_that_odoo_hands_over_through_the_group(self):
        directory = [d for d in infra.MANIFEST["directories"] if d["path"] == "/opt/hams/etc/keys/event_enrichment"][0]
        self.assertEqual((directory["owner"], directory["provision_mode"]), ("odoo:hamsd_event_enrichment", "750"))
        account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_event_enrichment"][0]
        self.assertEqual(account["add_to_users"], ["odoo"])

    def test_the_mcp_server_runs_as_the_account_and_reads_the_same_key(self):
        grant = self._static("/etc/sudoers.d/hams_event_agent-mcp-servers")["content"]
        self.assertEqual(grant, "hams_event_agent ALL=(hamsd_event_enrichment) NOPASSWD: /usr/local/sbin/run-event-enrichment-mcp.sh\n")
        wrapper = self._static("/usr/local/sbin/run-event-enrichment-mcp.sh")["content"]
        self.assertIn("export ODOO_KEY_FILE=/opt/hams/etc/keys/event_enrichment/event_ai_correction_service_internal.key\n", wrapper)
        self.assertIn('"ODOO_KEY_FILE=/opt/hams/etc/keys/event_enrichment/event_ai_correction_service_internal.key"', self._values("Environment"))

    def test_a_family_run_writes_the_mcp_grant_and_its_wrapper_besides_the_accounts_own_grant(self):
        self.assertEqual(infra.daemon_family_sudo_commands({"hamsd_event_enrichment"}),
                         {"/usr/local/sbin/run-hams-event-claude.sh", "/usr/local/sbin/run-event-enrichment-mcp.sh"})
        for path in ("/etc/sudoers.d/hams_event_agent-mcp-servers", "/etc/sudoers.d/event-enrichment-claude-sandbox",
                     "/usr/local/sbin/run-event-enrichment-mcp.sh", "/usr/local/sbin/run-hams-event-claude.sh"):
            with self.subTest(path=path), infra.only_daemon_families({"hamsd_event_enrichment"}):
                spec = [e for e in infra.MANIFEST["static_files"] if e["path"] == path][0]
                self.assertTrue(infra._spec_selected(spec), path)

    def test_the_account_reaches_the_cli_through_one_sudoers_line(self):
        grant = self._static("/etc/sudoers.d/event-enrichment-claude-sandbox")
        self.assertEqual(grant["content"], "hamsd_event_enrichment ALL=(hams_event_agent) NOPASSWD: /usr/local/sbin/run-hams-event-claude.sh\n")
        self.assertEqual((grant["owner"], grant["mode"], grant["environments"]), ("root:root", "440", ["prod"]))
        self.assertNotIn(self.UNIT, infra.SHARED_ODOO_ACCOUNT_UNITS)


class PagerMonitorAccountTests(unittest.TestCase):
    """pager-os-monitor on its own account, hamsd_pager_monitor: its Odoo key and database login are in keys/pager_monitor, Odoo writes
    the exported check list into a directory the account reads through the group, and its process checks keep the whole /proc."""

    UNIT = "pager-os-monitor.service"

    def _values(self, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, directive)

    def test_the_unit_left_the_shared_account_and_reads_its_key_from_the_family_directory(self):
        self.assertEqual((self._values("User"), self._values("Group")), (["hamsd_pager_monitor"], ["hamsd_pager_monitor"]))
        self.assertNotIn(self.UNIT, infra.SHARED_ODOO_ACCOUNT_UNITS)
        self.assertIn("PAGER_KEY_ENV_FILE=/opt/hams/etc/keys/pager_monitor/pager_duty.env", self._values("Environment"))
        self.assertIn("HAMS_GITHUB_PAT_PATH=/opt/hams/etc/keys/pager_monitor/github_pat_ticket_triage.token", self._values("Environment"))

    def test_the_directories(self):
        directories = {d["path"]: (d["owner"], d["provision_mode"]) for d in infra.MANIFEST["directories"]}
        self.assertEqual(directories["/opt/hams/etc/keys/pager_monitor"], ("odoo:hamsd_pager_monitor", "750"))
        self.assertEqual(directories["/opt/hams/spool/pager_duty"], ("odoo:hamsd_pager_monitor", "750"))

    def test_it_keeps_the_proc_view_and_has_no_other_gap(self):
        self.assertEqual((self._values("ProtectProc"), self._values("ProcSubset")), ([], []))
        self.assertEqual(self._values("ReadWritePaths"), [])
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, self.UNIT), set())


class ExceptionReporterAccountTests(unittest.TestCase):
    """hams-exception-report@ on its own account, hamsd_exception_report: the reporter key is in its family directory, readable by odoo
    (the group) for the daemons that still run as odoo and read it through the helper's default path."""

    UNIT = "hams-exception-report@.service"

    def _values(self, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, directive)

    def test_the_unit_left_the_shared_account_and_names_its_key(self):
        self.assertEqual((self._values("User"), self._values("Group")), (["hamsd_exception_report"], ["hamsd_exception_report"]))
        self.assertNotIn(self.UNIT, infra.SHARED_ODOO_ACCOUNT_UNITS)
        self.assertEqual(self._values("Environment"), ['"EXCEPTION_REPORTER_KEY_FILE=/opt/hams/etc/keys/exception_report/exception_reporter.env"'])
        self.assertEqual(self._values("SupplementaryGroups"), ["systemd-journal"])

    def test_the_key_directory_is_the_accounts_and_odoo_is_in_the_group(self):
        directory = [d for d in infra.MANIFEST["directories"] if d["path"] == "/opt/hams/etc/keys/exception_report"][0]
        self.assertEqual((directory["owner"], directory["provision_mode"]), ("odoo:hamsd_exception_report", "750"))
        account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_exception_report"][0]
        self.assertIn("odoo", account["add_to_users"])
        self.assertEqual(account["not_member_of"], ["hams_com"])

    def test_it_takes_the_family_isolation_tier(self):
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, self.UNIT), set())
        self.assertEqual((self._values("ProtectProc"), self._values("UMask")), (["invisible"], ["0027"]))


class SimulatedBandAccountTests(unittest.TestCase):
    """The Simulated Band SFU on its own account, hamsd_simband (daemon OS isolation, 2026-11-07). Derived from
    daemons/hams_simulated_band/src: no Odoo key, no environment file, the hand-placed secrets in /etc/hams-band re-read while
    running, the recordings its only write, interfaces listed over netlink, no other process looked at."""

    UNIT = "hams.simulated.band.service"

    def _values(self, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, directive)

    def test_the_unit_left_the_shared_account(self):
        self.assertEqual((self._values("User"), self._values("Group")), (["hamsd_simband"], ["hamsd_simband"]))
        self.assertNotIn(self.UNIT, infra.SHARED_ODOO_ACCOUNT_UNITS)
        self.assertEqual(infra.FAMILY_ACCOUNT_UNITS[self.UNIT]["user"], "hamsd_simband")

    def test_the_unit_carries_the_isolation_set_and_keeps_netlink(self):
        expected = {
            "ProtectProc": ["invisible"], "ProcSubset": ["pid"], "UMask": ["0027"], "ProtectKernelTunables": ["true"],
            "ProtectKernelModules": ["true"], "ProtectKernelLogs": ["true"], "ProtectControlGroups": ["true"],
            "ProtectClock": ["true"], "RestrictNamespaces": ["true"], "RestrictRealtime": ["true"],
            "RestrictSUIDSGID": ["true"], "LockPersonality": ["true"], "SystemCallArchitectures": ["native"],
            "CapabilityBoundingSet": [], "ReadWritePaths": [], "EnvironmentFile": [], "SupplementaryGroups": [],
        }
        for directive, value in expected.items():
            with self.subTest(directive=directive):
                self.assertEqual(self._values(directive), value)
        self.assertEqual(sorted(self._values("RestrictAddressFamilies")), ["AF_INET", "AF_INET6", "AF_NETLINK", "AF_UNIX"])

    def test_the_bot_key_file_stays_a_path_the_account_reads_in_a_root_owned_directory(self):
        # The SFU re-reads band_bot_keys on every bot connection, so revocation is immediate: no LoadCredential= snapshot.
        self.assertIn('"HAMS_BAND_BOT_KEYS_FILE=/etc/hams-band/band_bot_keys"', self._values("Environment"))
        self.assertEqual(self._values("LoadCredential"), [])
        entry = [d for d in infra.MANIFEST["directories"] if d["path"] == "/etc/hams-band"]
        self.assertEqual(len(entry), 1)
        self.assertEqual(
            (entry[0]["owner"], entry[0]["provision_mode"], entry[0]["environments"]),
            ("root:hams_band_keys", "750", ["prod", "test"]),
        )
        # Only the directory: provisioning never writes, re-owns or re-modes the secrets inside it.
        self.assertNotIn("recursive_owner", entry[0])
        self.assertEqual([e for e in infra.MANIFEST["static_files"] if e["path"].startswith("/etc/hams-band/")], [])

    def test_odoo_cannot_read_the_band_keys_only_the_sfu_account_is_in_their_group(self):
        # odoo is in hamsd_simband to read the recordings, so the key directory must not be group hamsd_simband: a group odoo is in
        # would let it (and any addon code) read every bot host's secret. The keys get a group of their own.
        entry = [d for d in infra.MANIFEST["directories"] if d["path"] == "/etc/hams-band"][0]
        group = entry["owner"].split(":")[1]
        self.assertNotEqual(group, "hamsd_simband")
        accounts = infra.MANIFEST["system_accounts"]
        for acc in accounts:
            if acc["group"] == group:
                self.assertNotIn("odoo", acc.get("add_to_users", []))
        sfu = [a for a in accounts if a["user"] == "hamsd_simband"][0]
        self.assertIn(group, sfu["member_of"])
        self.assertEqual(
            [a["user"] for a in accounts if a["user"] != "hamsd_simband" and group in a.get("member_of", [])], [])

    def test_the_account_is_a_nologin_family_account_odoo_reads_through(self):
        account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_simband"]
        self.assertEqual(len(account), 1)
        self.assertEqual(
            {k: account[0][k] for k in ("group", "home", "shell", "add_to_users", "member_of", "not_member_of", "environments")},
            {"group": "hamsd_simband", "home": "/nonexistent", "shell": "/usr/sbin/nologin", "add_to_users": ["odoo"],
             "member_of": ["hams_traverse", "hams_band_keys"], "not_member_of": ["hams_com"], "environments": ["prod", "test"]},
        )
        rules = infra.FAMILY_ACCOUNT_UNITS[self.UNIT]
        self.assertTrue(rules["no_key"] and rules["odoo_reads"] and rules["no_state"])
        self.assertEqual(rules["environment_files"], frozenset())


# The units whose speech libraries (onnxruntime) read /proc/cpuinfo, so they run without ProcSubset=pid.
SIMBOTS_UNITS = ("hams.simulated.bots.service", "hams.simulated.observer.service")


class SimbotsAccountTests(unittest.TestCase):
    """The simulated bots and the Official Observer on one low-privilege account, hamsd_simbots (Bruce, 2026-11-19): it owns the
    AI safety reporting key (family key directory) and the model-cache state, and holds neither root-only secret."""

    UNITS = SIMBOTS_UNITS

    def _values(self, unit, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, unit, directive)

    def test_both_units_run_as_the_one_account_and_have_left_the_shared_odoo_list(self):
        for unit in self.UNITS:
            with self.subTest(unit=unit):
                self.assertEqual(self._values(unit, "User"), ["hamsd_simbots"])
                self.assertEqual(self._values(unit, "Group"), ["hamsd_simbots"])
                self.assertEqual(infra.FAMILY_ACCOUNT_UNITS[unit]["user"], "hamsd_simbots")
                self.assertNotIn(unit, infra.SHARED_ODOO_ACCOUNT_UNITS)

    def test_the_account_is_a_nologin_family_account_odoo_hands_the_key_to(self):
        account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_simbots"]
        self.assertEqual(len(account), 1)
        self.assertEqual(
            {k: account[0][k] for k in ("group", "shell", "add_to_users", "member_of", "not_member_of", "environments")},
            {"group": "hamsd_simbots", "shell": "/usr/sbin/nologin", "add_to_users": ["odoo"],
             "member_of": ["hams_traverse"], "not_member_of": ["hams_com"], "environments": ["prod", "test"]},
        )

    def test_the_key_and_the_state_are_the_accounts_and_the_cache_path_is_gone(self):
        directories = {d["path"]: d for d in infra.MANIFEST["directories"]}
        self.assertEqual(directories["/opt/hams/etc/keys/simbots"]["owner"], "odoo:hamsd_simbots")
        self.assertEqual(directories["/opt/hams/spool/simbots"]["owner"], "hamsd_simbots:hamsd_simbots")
        for unit in self.UNITS:
            with self.subTest(unit=unit):
                self.assertEqual(self._values(unit, "ReadWritePaths"), ["/opt/hams/spool/simbots"])
                self.assertIn('"HF_HOME=/opt/hams/spool/simbots"', self._values(unit, "Environment"))
                self.assertNotIn("/opt/hams/cache/whisper", " ".join(self._values(unit, "Environment") + self._values(unit, "ReadWritePaths")))

    def test_the_two_hand_placed_secrets_come_in_by_credential_and_are_never_read_by_the_account(self):
        bots = {v.split(":", 1)[0]: v.split(":", 1)[1] for v in self._values("hams.simulated.bots.service", "LoadCredential")}
        self.assertEqual(bots, {"band.key": "/etc/hams-bots/band.key", "coordinator.key": "/etc/hams-bots/coordinator.key"})
        observer = self._values("hams.simulated.observer.service", "LoadCredential")
        self.assertEqual(observer, ["band.key:/etc/hams-bots/band.key"])
        for unit in self.UNITS:
            env = self._values(unit, "Environment")
            self.assertIn('"HAMS_SIMULATED_BAND_KEY_FILE=band.key"', env)
            self.assertEqual([v for v in env if "/etc/hams-bots" in v], [])
        self.assertIn('"HAMS_SIMULATED_BOT_COORDINATOR_TOKEN_FILE=coordinator.key"', self._values("hams.simulated.bots.service", "Environment"))
        self.assertEqual([d for d in infra.MANIFEST["directories"] if d["path"].startswith("/etc/hams-bots")], [])

    def test_the_speech_models_are_readable_through_the_accounts_group_only(self):
        for entry in infra.MANIFEST["directories"]:
            if entry["path"] in ("/opt/hams/models", "/opt/hams/models/piper", "/opt/hams/models/faster-whisper-tiny.en"):
                self.assertEqual((entry["owner"], entry["provision_mode"]), ("hams_com:hamsd_simbots", "750"))
        for spec in infra.MANIFEST["model_files"]:
            if spec["path"].startswith("/opt/hams/models/"):
                self.assertEqual((spec["owner"], spec["mode"]), ("hams_com:hamsd_simbots", "640"))

    def test_the_units_hide_other_accounts_processes_but_leave_proc_cpuinfo_to_the_speech_libraries(self):
        # onnxruntime failed to parse /proc/cpuinfo under ProcSubset=pid on hams1 (2026-11-20) and ran without CPU feature detection.
        for unit in self.UNITS:
            with self.subTest(unit=unit):
                self.assertEqual(self._values(unit, "ProtectProc"), ["invisible"])
                self.assertEqual(self._values(unit, "ProcSubset"), [])
                self.assertEqual(self._values(unit, "UMask"), ["0027"])
                self.assertEqual(self._values(unit, "RestrictNamespaces"), ["true"])
                self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, unit), set())



class FamilyAccountUnitTests(_SafePatchTestCase):
    """Tests [@ANCHOR: infrastructure:family_account_units]: a unit that has left the shared `odoo`
    account is held to the account, directory and environment rules of the isolation plan."""

    SECRET_NAME = re.compile(r"(PASSWORD|PASS|TOKEN|SECRET|KEY)$")

    def _directories_owned_by(self, user):
        return {
            d["path"]
            for d in infra.MANIFEST["directories"]
            if d.get("owner", "").split(":")[0] == user
        }

    def test_each_migrated_unit_runs_as_and_in_the_group_of_its_account(self):
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            with self.subTest(unit=unit):
                user = rules["user"]
                self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "User"), [user])
                self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "Group"), [user])
                self.assertIn(unit, infra.systemd_units_running_as(infra.MANIFEST, user))
                self.assertNotIn(unit, infra.systemd_units_running_as(infra.MANIFEST, "odoo"))
                self.assertNotIn(unit, infra.SHARED_ODOO_ACCOUNT_UNITS)

    def test_every_unit_running_as_a_daemon_family_account_is_listed_with_its_rules(self):
        accounts = {a["user"] for a in infra.MANIFEST["system_accounts"] if a["user"].startswith("hamsd_")}
        running = set()
        for account in accounts:
            running |= infra.systemd_units_running_as(infra.MANIFEST, account)
        self.assertEqual(
            sorted(running), sorted(infra.FAMILY_ACCOUNT_UNITS),
            "A unit under a hamsd_ account must be in FAMILY_ACCOUNT_UNITS so the narrow-write and "
            "environment rules apply to it.",
        )

    def test_a_daemon_family_account_is_provisioned_the_way_the_key_flow_needs(self):
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            with self.subTest(unit=unit):
                matches = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == rules["user"]]
                self.assertEqual(len(matches), 1)
                account = matches[0]
                self.assertEqual(account["group"], rules["user"])
                self.assertEqual(account["shell"], "/usr/sbin/nologin")
                # odoo must be in the group to hand it a key file (chgrp, never chown); a unit with no key
                # file has nothing to hand over and odoo is not in its group.
                if rules.get("no_key") and not rules.get("odoo_reads") and not rules.get("db_login"):
                    self.assertNotIn("odoo", account.get("add_to_users", []))
                else:
                    # `odoo_reads`: no key to hand over, but odoo reads what the unit writes (group read, never write).
                    # `db_login`: a provisioned database login in the family key directory, which odoo reads in a test.
                    self.assertIn("odoo", account["add_to_users"])
                # The traversal group (not hams_com) is what lets the account reach /opt/hams, and the
                # account is taken out of hams_com so it cannot read the ADIF queue or other hams_com data.
                # The SFU also joins hams_band_keys, the group of its hand-placed secrets (odoo is not in it).
                # hamsd (the RPC guard socket's group) is pinned by the next test.
                self.assertEqual([g for g in account["member_of"] if g != "hamsd"],
                                 ["hams_traverse"] + (["hams_band_keys"] if unit == "hams.simulated.band.service" else []))
                self.assertEqual(account["not_member_of"], ["hams_com"])
                self.assertEqual(account["environments"], ["prod", "test"])

    def test_the_accounts_that_call_odoo_may_open_the_rpc_guard_socket(self):
        accounts = infra.MANIFEST["system_accounts"]
        members = {a["user"] for a in accounts if infra.ODOO_RPC_SOCKET_GROUP in a.get("member_of", [])}
        # Callers with no ODOO_USER= line: the monitor reads its login from an environment file; the others file
        # exception reports, as do the units holding the reporter's group.
        expected = {"hamsd_pager_monitor", "hamsd_exception_report", "hamsd_ticket_triage", "hamsd_credential_touch"}
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            if "ODOO_USER=" in str(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "Environment")):
                expected.add(rules["user"])
        self.assertEqual(members, expected)
        # The group is created by an earlier entry, or the usermod for the first member fails.
        order = [a["user"] for a in accounts]
        self.assertLess(order.index(infra.ODOO_RPC_SOCKET_GROUP), min(order.index(user) for user in members))

    def test_the_writable_paths_are_only_directories_the_account_owns(self):
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            with self.subTest(unit=unit):
                writable = [p for p in infra.systemd_unit_directive_values(infra.MANIFEST, unit, "ReadWritePaths")
                            if not p.startswith(WEB_BOT_AUTH_KEY_ROOT + "/")]  # the account's own key directory, tested below
                if rules.get("no_state"):
                    # A daemon that fetches and pushes to Odoo and writes no file has no writable path at all.
                    self.assertEqual(writable, [])
                    continue
                self.assertTrue(writable, "a oneshot daemon with no writable path cannot spool anything")
                if rules.get("agent_sudo"):
                    # The documented exception: the agent's own home and nothing else (the CLI, running
                    # as the agent, writes its session state there; the daemon's account never does).
                    homes = sorted(f"{infra.ACCOUNT_HOME_PARENT}/{agent}" for agent in rules["agent_sudo"])
                    # Besides the agents' homes only a directory the account itself owns (the triage wake-up spool Odoo also writes).
                    own = [p for p in writable if p in self._directories_owned_by(rules["user"])]
                    self.assertEqual(sorted(set(writable) - set(own)), homes)
                    self.assertLessEqual(set(own), set(rules.get("odoo_writes", ())))
                    for agent in rules["agent_sudo"]:
                        self.assertIn(f"{infra.ACCOUNT_HOME_PARENT}/{agent}", self._directories_owned_by(agent))
                    continue
                # `group_write`: a path owned by another account's group that the unit writes through SupplementaryGroups=
                # (checked in its own test below); every other writable path is the account's own.
                writable = [p for p in writable if p not in rules.get("group_write", {})]
                owned = self._directories_owned_by(rules["user"])
                self.assertEqual(sorted(set(writable) - owned), [])
                for shared in ("/opt/hams/spool", "/opt/hams/downloads", "/opt/hams/cache", "/opt/hams"):
                    self.assertNotIn(shared, writable)

    def test_the_state_directories_are_private_to_the_account_and_readable_by_odoo(self):
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            if rules.get("agent_sudo"):
                continue  # its only writable path is the agent's home, checked above
            for path in infra.systemd_unit_directive_values(infra.MANIFEST, unit, "ReadWritePaths"):
                if path.startswith(WEB_BOT_AUTH_KEY_ROOT + "/"):
                    continue  # the account's own key directory: mode 755 on purpose, tested below
                if path in rules.get("group_write", {}):
                    continue  # another account's directory, written through a unit-level group: tested below
                with self.subTest(unit=unit, path=path):
                    entry = [d for d in infra.MANIFEST["directories"] if d["path"] == path][0]
                    self.assertEqual(entry["owner"], f"{rules['user']}:{rules['user']}")
                    # `odoo_writes`: Odoo (in the account's group) writes into it too: setgid and group-writable, never other-writable.
                    expected_mode = "2770" if path in rules.get("odoo_writes", ()) else "755" if path in rules.get("public_dirs", []) else "750"
                    self.assertEqual(entry["provision_mode"], expected_mode)
                    self.assertTrue(entry["recursive_owner"])
                    self.assertEqual(entry["environments"], ["prod", "test"])

    def test_a_group_write_path_is_the_groups_setgid_directory_and_the_unit_alone_holds_the_group(self):
        """The one way a family account writes a directory it does not own (callbook.dns.export into PowerDNS's
        database directory): the directory is that group's, setgid so new files inherit the group, group-writable;
        the unit names the group (SupplementaryGroups=) and the account is NOT a member of it, so no other process
        of that account, and no login, ever holds it."""
        checked = 0
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            for path, group in rules.get("group_write", {}).items():
                checked += 1
                with self.subTest(unit=unit, path=path):
                    entry = [d for d in infra.MANIFEST["directories"] if d["path"] == path][0]
                    self.assertEqual(entry["owner"].split(":")[1], group)
                    mode = int(entry["provision_mode"], 8)
                    self.assertTrue(mode & 0o2000, "setgid, or a new file does not take the group")
                    self.assertTrue(mode & 0o020, "group-writable")
                    self.assertFalse(mode & 0o002, "never world-writable")
                    self.assertIn(path, infra.systemd_unit_directive_values(infra.MANIFEST, unit, "ReadWritePaths"))
                    self.assertEqual(
                        infra.systemd_unit_directive_values(infra.MANIFEST, unit, "SupplementaryGroups"), [group]
                    )
                    account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == rules["user"]][0]
                    self.assertNotIn(group, account.get("member_of", []))
                    self.assertNotIn(rules["user"], [
                        u for a in infra.MANIFEST["system_accounts"] if a["user"] == group for u in a.get("add_to_users", [])
                    ])
                    # The group's database files must stay group-writable: the unit keeps the umask that makes them so.
                    self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "UMask"), ["0002"])
        self.assertGreaterEqual(checked, 1)

    def test_a_unit_takes_no_supplementary_group_except_a_declared_group_write_group(self):
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            with self.subTest(unit=unit):
                self.assertEqual(
                    infra.systemd_unit_directive_values(infra.MANIFEST, unit, "SupplementaryGroups"),
                    sorted(set(rules.get("group_write", {}).values()) | set(rules.get("socket_groups", []))),
                )

    def test_a_migrated_unit_loads_only_the_environment_files_it_uses(self):
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            with self.subTest(unit=unit):
                loaded = {
                    os.path.basename(value.lstrip("-"))
                    for value in infra.systemd_unit_directive_values(infra.MANIFEST, unit, "EnvironmentFile")
                }
                self.assertEqual(loaded, set(rules["environment_files"]))
                self.assertLessEqual(loaded - set(rules.get("operator_env_files", ())), set(infra.MANIFEST["env_groups"]))

    def test_common_env_carries_no_secret(self):
        keys = infra.MANIFEST["env_groups"]["common.env"]
        self.assertEqual(sorted(k for k in keys if self.SECRET_NAME.search(k)), [])
        # A value duplicated here must stay in its own file too: no existing unit changes behavior.
        for key in keys:
            self.assertTrue(
                any(key in values for name, values in infra.MANIFEST["env_groups"].items() if name != "common.env"),
                f"{key} is only in common.env: remove the original deliberately, in its own change",
            )

    def test_the_key_directory_is_traversable_by_hams_com_and_not_listable(self):
        entry = [d for d in infra.MANIFEST["directories"] if d["path"] == "/opt/hams/etc/keys"][0]
        self.assertEqual((entry["owner"], entry["provision_mode"]), ("odoo:hams_com", "710"))

    def test_a_migrated_unit_keeps_the_sandbox_and_adds_the_isolation_directives(self):
        required = {
            "ProtectSystem": ["strict"],
            "PrivateTmp": ["true"],
            "NoNewPrivileges": ["true"],
            "ProtectProc": ["invisible"],
            "ProcSubset": ["pid"],
            "ProtectKernelTunables": ["true"],
            "RestrictSUIDSGID": ["true"],
            "LockPersonality": ["true"],
        }
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            for directive, expected in required.items():
                if rules.get("agent_sudo") and directive == "NoNewPrivileges":
                    # sudo's uid switch cannot work under NoNewPrivileges=true: the unit omits it and
                    # keeps only the two capabilities the switch needs.
                    with self.subTest(unit=unit, directive=directive):
                        self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, directive), [])
                        self.assertEqual(
                            infra.systemd_unit_directive_values(infra.MANIFEST, unit, "CapabilityBoundingSet"),
                            ["CAP_SETUID", "CAP_SETGID"] + rules.get("extra_caps", []),
                        )
                    continue
                if directive == "ProcSubset" and unit in SIMBOTS_UNITS:
                    continue  # onnxruntime needs /proc/cpuinfo: SimbotsAccountTests pins the omission
                if rules.get("no_proc_view") and directive in ("ProtectProc", "ProcSubset"):
                    continue  # the pager monitor's process, uptime and CPU checks read all of /proc: PagerMonitorAccountTests pins it
                with self.subTest(unit=unit, directive=directive):
                    self.assertEqual(
                        infra.systemd_unit_directive_values(infra.MANIFEST, unit, directive), expected
                    )

    def test_an_agent_sudo_unit_reaches_each_agent_through_one_sudoers_line_and_nothing_wider(self):
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            agents = rules.get("agent_sudo")
            if not agents:
                continue
            with self.subTest(unit=unit):
                user = rules["user"]
                lines = [
                    (entry, line) for entry in infra.MANIFEST["static_files"]
                    if entry["path"].startswith("/etc/sudoers.d/")
                    for line in entry["content"].splitlines() if line.startswith(user + " ")
                ]
                # One line per agent the unit becomes, each naming exactly the declared command (a wrapper path, and its arguments when pinned).
                # `root_sudo` names a root helper the unit may run (command -> the one pinned argument shape).
                roots = rules.get("root_sudo", {})
                self.assertEqual(sorted(line for _, line in lines), sorted(
                    [f"{user} ALL=({agent}) NOPASSWD: {command}" for agent, command in agents.items()]
                    + [f"{user} ALL=(root) NOPASSWD: {command} {args}" for command, args in roots.items()]))
                for grant, line in lines:
                    self.assertEqual((grant["owner"], grant["mode"], grant["environments"]), ("root:root", "440", ["prod"]))
                    self.assertNotIn("ALL=(ALL)", line)
                for command in list(agents.values()) + list(roots):
                    self.assertIn(command.split()[0].rsplit("/", 1)[-1], [
                        e["path"].rsplit("/", 1)[-1] for e in infra.MANIFEST["static_files"]
                    ])
                account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == user][0]
                self.assertNotIn("sudo", account.get("member_of", []))
                # The unit is prod-only and opt-in: the agent account and wrapper exist only on hams1.
                entry = [e for e in infra.MANIFEST["static_files"] if e["path"].endswith("/" + unit)][0]
                self.assertEqual(entry["environments"], ["prod"])
                self.assertTrue(entry.get("opt_in") or entry.get("external_fetch"))

    def test_the_key_file_a_migrated_unit_reads_is_under_the_key_directory(self):
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            with self.subTest(unit=unit):
                if rules.get("no_key"):
                    # A unit that holds no Odoo key (dx.firehose connects to the database itself): none is named.
                    values = infra.systemd_unit_directive_values(infra.MANIFEST, unit, "Environment")
                    self.assertEqual([v for v in values if "ODOO_KEY_FILE" in v], [])
                    continue
                values = infra.systemd_unit_directive_values(infra.MANIFEST, unit, "Environment")
                key_files = [v.strip('"').split("=", 1)[1] for v in values if v.strip('"').startswith("ODOO_KEY_FILE=")]
                if rules.get("key_in_wrapper"):
                    # The unit's own environment names no key: the wrapper it (and the model's MCP session) runs does (TicketTriageAccountTests).
                    self.assertEqual(key_files, [])
                    continue
                self.assertEqual(len(key_files), 1)
                self.assertTrue(key_files[0].startswith("/opt/hams/etc/keys/"))

    def test_each_family_has_its_own_key_directory_owned_by_odoo_with_the_family_group(self):
        """Bruce, NIGHT_PLAN 226: key directories are owned by odoo with group = the consuming daemon
        account, 0750, and the key file the unit reads is in its family's directory."""
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            with self.subTest(unit=unit):
                user = rules["user"]
                family = user[len("hamsd_"):]
                directory = f"/opt/hams/etc/keys/{family}"
                if rules.get("no_key") and not rules.get("db_login"):
                    self.assertEqual([d for d in infra.MANIFEST["directories"] if d["path"] == directory], [])
                    continue
                entries = [d for d in infra.MANIFEST["directories"] if d["path"] == directory]
                self.assertEqual(len(entries), 1)
                self.assertEqual((entries[0]["owner"], entries[0]["provision_mode"]), (f"odoo:{user}", "750"))
                self.assertEqual(entries[0].get("environments"), ["prod", "test"])
                # odoo must be a member of the group, or it cannot chgrp the directory or the key files.
                account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == user][0]
                self.assertIn("odoo", account.get("add_to_users", []))
                if rules.get("db_login"):
                    # No Odoo key: the daemon reads its database login from the family directory itself.
                    self.assertEqual(os.path.dirname(rules["db_login"]), directory)
                    continue
                if rules.get("key_in_wrapper"):
                    continue  # the wrapper's key path is pinned in TicketTriageAccountTests
                values = infra.systemd_unit_directive_values(infra.MANIFEST, unit, "Environment")
                key_file = [v.strip('"').split("=", 1)[1] for v in values if v.strip('"').startswith("ODOO_KEY_FILE=")][0]
                self.assertEqual(os.path.dirname(key_file), directory)

    def test_no_key_file_is_read_by_the_units_of_two_different_accounts(self):
        """The reason for one account per key: a key file readable by two accounts isolates nothing."""
        readers = {}
        for unit, rules in infra.FAMILY_ACCOUNT_UNITS.items():
            values = infra.systemd_unit_directive_values(infra.MANIFEST, unit, "Environment")
            for v in values:
                v = v.strip('"')
                if v.startswith("ODOO_KEY_FILE="):
                    readers.setdefault(v.split("=", 1)[1], set()).add(rules["user"])
        for key_file, users in readers.items():
            with self.subTest(key_file=key_file):
                self.assertEqual(len(users), 1, f"{key_file} is read by {sorted(users)}")

    def test_the_hamcall_directory_belongs_to_the_one_daemon_that_reads_it(self):
        entry = [d for d in infra.MANIFEST["directories"] if d["path"] == "/opt/hams/hamcall"][0]
        self.assertEqual((entry["owner"], entry["provision_mode"]), ("hamsd_hamcall_sync:hamsd_hamcall_sync", "750"))
        self.assertTrue(entry["recursive_owner"])
        values = infra.systemd_unit_directive_values(infra.MANIFEST, "hamcall.idx.sync.service", "Environment")
        self.assertIn('"HAMCALL_IDX_PATH=/opt/hams/hamcall/hamcall.idx"', values)

    def test_au_pii_has_its_own_key_not_the_country_syncs(self):
        pii = infra.systemd_unit_directive_values(infra.MANIFEST, "au.pii.sync.service", "Environment")
        country = infra.systemd_unit_directive_values(infra.MANIFEST, "au.acma.sync.service", "Environment")
        self.assertIn('"ODOO_KEY_FILE=/opt/hams/etc/keys/au_pii/au_pii_sync_service_internal.key"', pii)
        self.assertIn('"ODOO_KEY_FILE=/opt/hams/etc/keys/country_sync/callbook_sync_service_internal.key"', country)

    def test_the_key_root_stays_traversable_only_and_no_family_directory_is_group_writable(self):
        paths = {d["path"]: d for d in infra.MANIFEST["directories"]}
        self.assertEqual(paths["/opt/hams/etc/keys"]["provision_mode"], "710")
        for path, entry in paths.items():
            if path.startswith("/opt/hams/etc/keys/"):
                with self.subTest(path=path):
                    self.assertTrue(entry["owner"].startswith("odoo:"))
                    self.assertEqual(int(entry["provision_mode"], 8) & 0o027, 0)


class ApplyProductionDirectoriesSymlinkTests(unittest.TestCase):
    # Tests [@ANCHOR: infrastructure:apply_production_directories]
    def test_a_symbolic_link_in_place_of_a_manifest_directory_is_refused_untouched(self):
        with tempfile.TemporaryDirectory() as root:
            target = os.path.join(root, "elsewhere")
            os.mkdir(target, 0o700)
            os.symlink(target, os.path.join(root, "var_lib_thing"))
            entry = {"path": "/var_lib_thing", "environments": ["test"], "provision_mode": "0755", "owner": None}
            with patch.dict(infra.MANIFEST, {"directories": [entry]}):
                with self.assertRaises(RuntimeError):
                    infra.apply_production_directories(environment="test", dest_dir=root)
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o700, "the link target was not chmod'ed")


class ProvisionDaemonFamiliesTests(_SafePatchTestCase):
    """Tests [@ANCHOR: infrastructure:daemon_family_selection] and
    [@ANCHOR: infrastructure:provision_daemon_families]: `provision.py --daemon-family` touches one
    family's entries and nothing else."""

    def _plan(self, accounts, env_exists=True):
        commands = []
        real_exists = os.path.exists
        real_isdir = os.path.isdir
        self.safe_patch_object(
            infra.os.path, "exists",
            side_effect=lambda p: (
                True if p.endswith("/common.env") and env_exists
                # A provisioned host (the Odoo test VM) already has the wrappers and grants; the plan must not see them.
                else False if p.startswith(("/usr/local/sbin/", "/etc/sudoers.d/", "/opt/hams/")) and not p.endswith("/common.env")
                else real_exists(p)
            ),
        )
        # apply_production_directories asks isdir, not exists: a host whose /opt/hams/etc/keys exists (any host that was
        # provisioned) printed "owner -> ..." instead of "(owner, mode)", and the sudoers test below failed there.
        self.safe_patch_object(
            infra.os.path, "isdir",
            side_effect=lambda p: False if p.startswith("/opt/hams/") else real_isdir(p),
        )
        # Nothing exists on this machine for the planner to find, so every entry is "new".
        with infra.planning() as plan:
            infra.provision_daemon_families(
                accounts, lambda cmd, **kw: commands.append(list(cmd)), {"DOMAIN": "example.test"}
            )
        return plan.actions, commands

    def test_only_the_named_familys_entries_are_selected(self):
        actions, commands = self._plan(["hamsd_ncvec_sync"])
        details = " ".join(detail for _kind, detail in actions) + " " + " ".join(" ".join(c) for c in commands)
        self.assertIn("hamsd_ncvec_sync", details)
        self.assertIn("/opt/hams/systemd/ncvec.sync.service", details)
        self.assertIn("/opt/hams/systemd/ncvec.sync.timer", details)
        self.assertIn("/opt/hams/etc/keys/ncvec_sync", details)
        for other in ("club_crawl", "club-crawl", "pota.sync", "hams_subcarrier_signer", "pdns", "odoo.service"):
            self.assertNotIn(other, details, f"{other} is not part of the ncvec_sync family")

    def test_a_sudoers_grant_and_the_shared_key_root_come_with_the_family_that_needs_them(self):
        actions, commands = self._plan(["hamsd_club_crawl"])
        details = " ".join(detail for _kind, detail in actions)
        self.assertIn("/etc/sudoers.d/club-crawl-claude-sandbox", details)
        self.assertIn("/opt/hams/etc/keys (odoo:hams_com, 710)", details)

    def test_the_wrapper_a_familys_grant_names_is_installed_before_the_grant(self):
        # hams1, 2026-10-25: the crawl grant named run-hams-crawl-claude.sh (#252) but the family run
        # wrote only the grant, which would have left the account's one sudo permission on a missing file.
        actions, _commands = self._plan(["hamsd_club_crawl"])
        writes = [detail for kind, detail in actions if kind == "write"]
        wrapper = next(i for i, d in enumerate(writes) if d.startswith("/usr/local/sbin/run-hams-crawl-claude.sh "))
        grant = next(i for i, d in enumerate(writes) if d.startswith("/etc/sudoers.d/club-crawl-claude-sandbox "))
        self.assertIn("owner root:root, mode 755", writes[wrapper])
        self.assertLess(wrapper, grant)
        self.assertEqual([d for kind, d in actions if kind == "missing"], [])

    def test_a_wrapper_only_another_accounts_grant_names_is_never_written(self):
        actions, _commands = self._plan(["hamsd_club_crawl"])
        sbin = [d.split()[0] for kind, d in actions if kind == "write" and d.startswith("/usr/local/sbin/")]
        self.assertEqual(sbin, ["/usr/local/sbin/run-hams-crawl-claude.sh"])
        actions, _commands = self._plan(["hamsd_ncvec_sync"])
        self.assertEqual([d for _kind, d in actions if "/usr/local/sbin/" in d or "sudoers" in d], [])

    def test_the_commands_of_a_grant_are_read_exactly(self):
        text = ("# comment\nodoo ALL=(hams_ai_agent) NOPASSWD: /usr/local/sbin/a.sh, /usr/local/sbin/b.sh --x\n"
                "hamsd_x ALL=(root) NOPASSWD:SETENV: /usr/local/sbin/c.sh\nai ALL=(ALL) NOPASSWD:ALL\n")
        self.assertEqual(infra._sudoers_commands(text),
                         ["/usr/local/sbin/a.sh", "/usr/local/sbin/b.sh", "/usr/local/sbin/c.sh"])
        self.assertEqual(infra._sudoers_commands(text, {"hamsd_x"}), ["/usr/local/sbin/c.sh"])
        self.assertEqual(infra.daemon_family_sudo_commands({"hamsd_club_crawl"}),
                         {"/usr/local/sbin/run-hams-crawl-claude.sh"})

    def test_a_grant_that_lets_another_account_become_a_family_account_is_part_of_that_family(self):
        text = "hams_event_agent ALL=(hamsd_x) NOPASSWD: /usr/local/sbin/m.sh\nodoo ALL=(hams_ai_agent) NOPASSWD: /usr/local/sbin/a.sh\n"
        self.assertEqual(infra._sudoers_commands(text, {"hamsd_x"}), ["/usr/local/sbin/m.sh"])
        self.assertTrue(infra._sudoers_line_names_account("hams_event_agent ALL=(hamsd_x:grp) NOPASSWD: /x", {"hamsd_x"}))
        self.assertFalse(infra._sudoers_line_names_account("odoo ALL=(hams_ai_agent) NOPASSWD: /x", {"hamsd_x"}))

    def test_every_command_a_sudoers_grant_names_is_a_manifest_file_for_the_same_hosts(self):
        files = {spec["path"]: spec for spec in infra.MANIFEST["static_files"]}
        for spec in infra.MANIFEST["static_files"]:
            if not spec["path"].startswith("/etc/sudoers.d/"):
                continue
            for command in infra._sudoers_commands(spec["content"]):
                with self.subTest(grant=spec["path"], command=command):
                    self.assertIn(command, files)
                    self.assertTrue(set(spec["environments"]) <= set(files[command]["environments"]))
                    self.assertEqual(files[command].get("owner"), "root:root")

    def test_nothing_is_enabled_started_or_restarted(self):
        actions, commands = self._plan(["hamsd_ncvec_sync"])
        for command in commands:
            self.assertNotIn(command[:2], (["systemctl", "enable"], ["systemctl", "start"], ["systemctl", "restart"]))
        self.assertEqual([c for c in commands if c[0] == "systemctl"], [])
        self.assertEqual([d for kind, d in actions if kind == "run"], ["systemctl daemon-reload"])

    def test_a_missing_required_environment_file_is_refused_before_anything_is_written(self):
        written = []
        real_exists = os.path.exists
        self.safe_patch_object(
            infra.os.path, "exists",
            side_effect=lambda p: False if p.endswith("/common.env") else real_exists(p),
        )
        self.safe_patch_object(infra, "provision_system_accounts", side_effect=lambda *a, **k: written.append("accounts"))
        self.safe_patch_object(infra, "_derived_env_values", return_value=None)
        with self.assertRaisesRegex(RuntimeError, "common.env"):
            infra.provision_daemon_families(["hamsd_ncvec_sync"], lambda cmd, **kw: written.append(cmd), {})
        self.assertEqual(written, [])

    def test_an_account_that_is_not_a_daemon_family_is_refused(self):
        for bad in ("odoo", "hams_com", "hamsd_no_such_family"):
            with self.subTest(account=bad):
                with self.assertRaises(ValueError):
                    infra.provision_daemon_families([bad], lambda cmd, **kw: None, {})

    def test_the_selection_is_off_again_after_the_block(self):
        self._plan(["hamsd_ncvec_sync"])
        self.assertIsNone(infra._DAEMON_FAMILY_ACCOUNTS)
        self.assertTrue(infra._spec_selected({"path": "/x", "environments": ["prod"]}))

    def test_every_unit_of_every_family_account_is_found_by_the_selection(self):
        accounts = [a["user"] for a in infra.MANIFEST["system_accounts"] if a["user"].startswith("hamsd_")]
        found = infra.daemon_family_unit_paths(accounts)
        for unit in infra.FAMILY_ACCOUNT_UNITS:
            self.assertIn(f"/opt/hams/systemd/{unit}", found)


class SudoersInstallTests(_TmpDirTestCase):
    """Tests [@ANCHOR: infrastructure:sudoers_file_checked_before_install]: a sudoers.d file is checked with
    visudo under a name sudo skips, renamed into place only then (the old one kept as .previous), and never
    written when it would grant a command that does not exist."""

    GRANT = "hamsd_x ALL=(hams_ai_agent) NOPASSWD: /usr/local/sbin/run-x.sh\n"

    def setUp(self):
        super().setUp()
        self.safe_patch_object(infra, "apply_permissions")
        self.checked = []
        self.verdict = (0, "parsed OK")
        self.safe_patch_object(infra, "_visudo_check", side_effect=self._check)
        os.makedirs(os.path.join(self.tmp, "etc/sudoers.d"))
        os.makedirs(os.path.join(self.tmp, "usr/local/sbin"))
        self.path = os.path.join(self.tmp, "etc/sudoers.d/x-sandbox")

    def _check(self, path):
        with open(path, encoding="utf-8") as f:
            self.checked.append((os.path.basename(path), f.read(), stat_mode(path)))
        return self.verdict

    def _wrapper(self):
        with open(os.path.join(self.tmp, "usr/local/sbin/run-x.sh"), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")

    def _old(self, text="hamsd_x ALL=(hams_ai_agent) NOPASSWD: /usr/local/sbin/old.sh\n"):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)
        return text

    def _read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    # [@ANCHOR: infrastructure:test_sudoers_file_checked_before_install]
    def test_the_new_file_is_checked_under_a_name_sudo_skips_then_replaces_the_old_one(self):
        self._wrapper()
        old = self._old()
        infra._install_sudoers_file(self.path, self.GRANT, "root:root", 0o440, self.tmp)
        self.assertEqual(len(self.checked), 1)
        name, text, mode = self.checked[0]
        self.assertTrue(name.startswith(".") and "." in name[1:], name)
        self.assertEqual((text, mode), (self.GRANT, 0o440))
        self.assertEqual(self._read(self.path), self.GRANT)
        self.assertEqual(stat_mode(self.path), 0o440)
        self.assertEqual(self._read(self.path + ".previous"), old)
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.path))), ["x-sandbox", "x-sandbox.previous"])

    def test_a_file_visudo_refuses_leaves_the_old_one_untouched(self):
        self._wrapper()
        old = self._old()
        self.verdict = (1, "syntax error")
        with self.assertRaisesRegex(RuntimeError, "visudo -cf refused"):
            infra._install_sudoers_file(self.path, self.GRANT, "root:root", 0o440, self.tmp)
        self.assertEqual(self._read(self.path), old)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["x-sandbox"])

    def test_a_grant_of_a_missing_command_is_refused_before_anything_is_written(self):
        old = self._old()
        with self.assertRaisesRegex(RuntimeError, "run-x.sh, which does not exist"):
            infra._install_sudoers_file(self.path, self.GRANT, "root:root", 0o440, self.tmp)
        self.assertEqual((self._read(self.path), self.checked), (old, []))

    def test_an_unchanged_file_is_not_rewritten(self):
        self._wrapper()
        self._old(self.GRANT)
        infra._install_sudoers_file(self.path, self.GRANT, "root:root", 0o440, self.tmp)
        self.assertEqual((self.checked, os.listdir(os.path.dirname(self.path))), ([], ["x-sandbox"]))

    @unittest.skipUnless(os.path.exists("/usr/sbin/visudo"), "visudo is not installed")
    def test_the_real_visudo_refuses_a_broken_line(self):
        bad = os.path.join(self.tmp, "bad")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("hamsd_x ALL=(hams_ai_agent NOPASSWD: /usr/local/sbin/run-x.sh\n")
        good = os.path.join(self.tmp, "good")
        with open(good, "w", encoding="utf-8") as f:
            f.write(self.GRANT)
        self.assertNotEqual(_REAL_VISUDO_CHECK(bad)[0], 0)
        self.assertEqual(_REAL_VISUDO_CHECK(good)[0], 0)

    def test_a_crawl_family_run_installs_the_wrapper_before_its_grant_is_checked(self):
        seen = []
        self.safe_patch_object(infra, "_visudo_check", side_effect=lambda path: seen.append(
            os.path.exists(os.path.join(self.tmp, "usr/local/sbin/run-hams-crawl-claude.sh"))) or (0, "parsed OK"))
        with infra.only_daemon_families({"hamsd_club_crawl"}):
            infra.provision_static_files(lambda cmd, **kw: None, {"DOMAIN": "example.test"}, "prod", dest_dir=self.tmp)
        self.assertEqual(seen, [True])
        grant = self._read(os.path.join(self.tmp, "etc/sudoers.d/club-crawl-claude-sandbox"))
        self.assertIn("/usr/local/sbin/run-hams-crawl-claude.sh", grant)
        wrapper = self._read(os.path.join(self.tmp, "usr/local/sbin/run-hams-crawl-claude.sh"))
        self.assertIn('--tools "" --strict-mcp-config', wrapper)


# Taken before any test patches it.
_REAL_VISUDO_CHECK = getattr(infra, "_visudo_check", None)


class DerivedEnvFileTests(_TmpDirTestCase):
    """Tests [@ANCHOR: infrastructure:derived_env_files]: an env group that is a split of others is cut from them."""

    def _etc(self, files):
        for name, text in files.items():
            with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as f:
                f.write(text)
        return os.path.join(self.tmp, "common.env")

    def test_common_env_is_cut_from_core_odoo_and_db_env(self):
        target = self._etc({
            "core.env": "DOMAIN=example.test\nSYSTEM_USER_AGENT=Agent/1 (+x; y)\nHAMS_CRYPTO_KEY=secretsecret\n",
            "odoo.env": "ODOO_ADMIN_PASSWORD=adminsecret\nODOO_URL=http://odoo:8069\n",
            "db.env": "DB_NAME=hams_prod\nPOSTGRES_PASSWORD=pgsecret\n",
        })
        values = infra._derived_env_values(target)
        self.assertEqual(values, {
            "DOMAIN": "example.test", "SYSTEM_USER_AGENT": "Agent/1 (+x; y)",
            "ODOO_URL": "http://odoo:8069", "DB_NAME": "hams_prod",
        })

    def test_a_key_with_no_source_means_the_file_cannot_be_derived(self):
        target = self._etc({"core.env": "DOMAIN=example.test\n"})
        self.assertIsNone(infra._derived_env_values(target))

    def test_a_file_that_is_not_an_env_group_is_never_derived(self):
        self._etc({"core.env": "DOMAIN=example.test\n"})
        self.assertIsNone(infra._derived_env_values(os.path.join(self.tmp, "aws.env")))

    def test_the_derived_file_is_private_and_holds_exactly_the_group_keys(self):
        target = self._etc({"core.env": "DOMAIN=d\nSYSTEM_USER_AGENT=a\n", "odoo.env": "ODOO_URL=u\nODOO_ADMIN_PASSWORD=adminsecret\n",
                            "db.env": "DB_NAME=n\nPOSTGRES_PASSWORD=super\n"})
        values = infra._derived_env_values(target)
        self.safe_patch_object(infra, "apply_permissions")
        infra._write_derived_env_file(target, values)
        with open(target, encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(stat_mode(target), 0o400)
        self.assertNotIn("super", text)
        self.assertNotIn("adminsecret", text)
        self.assertEqual(sorted(line.split("=")[0] for line in text.splitlines()), sorted(infra.MANIFEST["env_groups"]["common.env"]))

    def test_no_env_group_or_unit_carries_the_application_database_login_any_more(self):
        self.assertNotIn("db_app.env", infra.MANIFEST["env_groups"])
        self.assertEqual(infra.FAMILY_ACCOUNT_UNITS["dx.firehose.service"]["environment_files"], frozenset({"common.env"}))
        for entry in infra.MANIFEST["static_files"]:
            self.assertNotIn("db_app.env", entry.get("content", ""), entry["path"])


    def test_provisioning_plans_the_derived_file_instead_of_refusing(self):
        real_exists = os.path.exists
        self.safe_patch_object(infra.os.path, "exists", side_effect=lambda p: False if p.endswith("/common.env") else real_exists(p))
        self.safe_patch_object(infra, "_derived_env_values", return_value={"DOMAIN": "x", "ODOO_URL": "y", "DB_NAME": "z", "SYSTEM_USER_AGENT": "a"})
        with infra.planning() as plan:
            infra.provision_daemon_families(["hamsd_ncvec_sync"], lambda cmd, **kw: None, {})
        writes = [d for kind, d in plan.actions if kind == "write" and "derived" in d]
        self.assertEqual(len(writes), 1)
        self.assertIn("/opt/hams/etc/common.env", writes[0])
        self.assertNotIn("example", writes[0])
        self.assertEqual([d for kind, d in plan.actions if kind == "missing"], [])


class BrowserFetchingFamilyUnitTests(_SafePatchTestCase):
    """uk.ofcom.sync fetches the Ofcom file through Chromium (daemons/uk_ofcom_sync fetch_with_browser):
    it must find the shared Playwright install, reach it as a family account, and still write nothing
    outside its own directories."""

    UNIT = "uk.ofcom.sync.service"
    BROWSERS = "/opt/hams/cache/ms-playwright"

    def _unit_text(self):
        for entry in infra.MANIFEST["static_files"]:
            if entry["path"].endswith("/" + self.UNIT):
                return entry["content"]
        self.fail("unit not found")

    def test_the_unit_points_playwright_at_the_shared_install(self):
        self.assertIn(f'Environment="PLAYWRIGHT_BROWSERS_PATH={self.BROWSERS}"', self._unit_text())

    def test_the_install_is_reachable_by_the_family_account_and_never_writable_by_it(self):
        dirs = {d["path"]: d for d in infra.MANIFEST["directories"]}
        for path in ("/opt/hams/cache", self.BROWSERS):
            self.assertEqual(dirs[path]["acl"], ["g:hams_traverse:--x"])
            self.assertEqual(dirs[path]["owner"], "hams_com:hams_com")
        writable = infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, "ReadWritePaths")
        self.assertNotIn(self.BROWSERS, writable)
        self.assertNotIn("/opt/hams/cache", writable)

    def test_the_other_cache_directories_are_not_opened_up(self):
        for d in infra.MANIFEST["directories"]:
            if d["path"].startswith("/opt/hams/cache/") and d["path"] != self.BROWSERS:
                self.assertNotIn("acl", d, d["path"])


WEB_BOT_AUTH_KEY_ROOT = "/opt/hams/spool/web_bot_auth_keys"


class WebBotAuthSigningUnitTests(_SafePatchTestCase):
    """Bruce's decision, 2026-10-05: every source that downloads from a third-party server signs its requests with Web Bot Auth,
    each signing account with its own key; the directory publisher reads each account's public JWK by path."""

    # The units whose daemon sends requests to third-party web servers (daemons/web_bot_auth.py signed_headers / smart_download).
    SIGNING_UNITS = {
        "noaa-swpc-sync.service": "hamsd_space_weather", "amsat.tle.sync.service": "hamsd_satellite_sync",
        "au.acma.sync.service": "hamsd_country_sync",
        "au.callsign.sync.service": "hamsd_country_sync", "br.anatel.sync.service": "hamsd_country_sync",
        "de.bnetza.sync.service": "hamsd_country_sync", "nz.rsm.sync.service": "hamsd_country_sync",
        "uk.ofcom.sync.service": "hamsd_country_sync", "fcc.uls.sync.service": "hamsd_country_sync",
        "ised.canada.sync.service": "hamsd_country_sync", "wa7bnm.contest.sync.service": "hamsd_event_sync",
        "arrl.hamfests.sync.service": "hamsd_event_sync", "event.cover.image.sync.service": "hamsd_event_sync",
        "rac.events.sync.service": "hamsd_event_sync",
        "electronicsfleamarket.sync.service": "hamsd_event_sync", "radio.history.events.sync.service": "hamsd_event_sync",
        "hamstudy.sessions.sync.service": "hamsd_event_sync", "microwave.events.sync.service": "hamsd_event_sync",
        "usnara.hamfests.sync.service": "hamsd_event_sync",
        "monthly.events.recheck.service": "hamsd_event_sync", "callbook.geo.enrich.service": "hamsd_callbook_geo",
        "ncvec.sync.service": "hamsd_ncvec_sync", "pota.sync.service": "hamsd_activator_sync",
        "sota.sync.service": "hamsd_activator_sync", "skimmer.list.sync.service": "hamsd_dx_daemon", "wwff.spots.service": "hamsd_dx_daemon",
        "club.web.search.discovery.service": "hamsd_club_search",
        "club.crawl.service": "hamsd_club_crawl", "event.ai.enrichment.service": "hamsd_event_enrichment",
    }

    def _unit_text(self, unit):
        return [e for e in infra.MANIFEST["static_files"]
                if e["path"] == f"/opt/hams/systemd/{unit}"][0]["content"]

    def test_every_signing_unit_creates_and_uses_its_accounts_own_key(self):
        for unit, account in self.SIGNING_UNITS.items():
            with self.subTest(unit=unit):
                text = self._unit_text(unit)
                self.assertIn(f"User={account}\n", text)
                directory = f"{WEB_BOT_AUTH_KEY_ROOT}/{account}"
                key, jwk = f"{directory}/{account}.key", f"{directory}/{account}.jwk"
                self.assertIn(f"ReadWritePaths={directory}\n", text)
                self.assertIn(f'Environment="HAMS_WEB_BOT_AUTH_KEY_FILE={key}"\n', text)
                self.assertIn(
                    f"ExecStartPre=/usr/bin/python3 /opt/hams/daemons/web_bot_auth.py ensure-key --key-file {key} --jwk-file {jwk}\n", text)
                self.assertLess(text.index("ExecStartPre=/usr/bin/python3 /opt/hams/daemons/web_bot_auth.py"), text.index("\nExecStart="))

    def test_each_signing_account_has_a_key_directory_it_owns_that_the_publisher_can_pass_through(self):
        dirs = {d["path"]: d for d in infra.MANIFEST["directories"]}
        self.assertEqual(dirs[WEB_BOT_AUTH_KEY_ROOT]["acl"], ["g:hams_traverse:--x"])
        publisher = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_web_bot_auth"][0]
        self.assertIn("hams_traverse", publisher["member_of"])
        for account in set(self.SIGNING_UNITS.values()):
            with self.subTest(account=account):
                entry = dirs[f"{WEB_BOT_AUTH_KEY_ROOT}/{account}"]
                self.assertEqual(entry["owner"], f"{account}:{account}")
                self.assertEqual(entry["provision_mode"], "755")  # the key file is 0600 (ensure-key); only the public JWK is read
                self.assertEqual(entry["environments"], ["prod", "test"])

    def test_the_publisher_lists_one_jwk_file_per_signing_account(self):
        text = self._unit_text("web.bot.auth.directory.service")
        # Odoo's own fetchers do not sign (Bruce, 2026-12-21), so the odoo account has no key and is not listed.
        accounts = set(self.SIGNING_UNITS.values())
        self.assertNotIn("web_bot_auth_keys/odoo/", text)
        for account in accounts:
            with self.subTest(account=account):
                self.assertIn(f"--jwk-file {WEB_BOT_AUTH_KEY_ROOT}/{account}/{account}.jwk", text)
        self.assertEqual(len(re.findall(r"^\s+--jwk-file ", text, re.M)), len(accounts))

    def test_no_unit_that_fetches_from_a_third_party_through_the_shared_helpers_is_left_unsigned(self):
        signing = set(self.SIGNING_UNITS)
        for entry in infra.MANIFEST["static_files"]:
            path = entry["path"]
            if not path.startswith("/opt/hams/systemd/") or not path.endswith(".service"):
                continue
            if "HAMS_WEB_BOT_AUTH_KEY_FILE" in entry["content"]:
                self.assertIn(os.path.basename(path), signing, f"{path} signs but is not listed here")

    # Every external_fetch service unit that is not a crawler of public third-party web content, and why it needs no signature
    # (it speaks another protocol, calls an authenticated API, or is the signer itself). A new external_fetch unit that is in
    # neither this table nor SIGNING_UNITS fails the test below: add it to SIGNING_UNITS with its key, or here with the reason.
    NOT_CRAWLERS = {
        "system-startup.service": "starts amsat.tle.sync.service, which signs",
        "ham.dx.daemon.service": "telnet to a DX cluster, not HTTP",
        "aprs.is.sync.service": "APRS-IS TCP feed, not HTTP",
        "ses.inbound.mail.ingest.service": "AWS SQS/S3 API with credentials",
        "hams-relay-signer.service": "Google Cloud KMS API, authenticated",
        "hams-relay-ca.service": "Google Cloud KMS API, authenticated",
        "hams-identity-ca.service": "Google Cloud KMS API, authenticated",
        "code.review.sweep.service": "LLM API with an API key",
        "au.pii.sync.service": "stub: fetches nothing yet (no HTTP client in daemons/au_pii_sync)",
        "credential.touch.timer.service": "refreshes our own OAuth session",
        "ticket.triage.service": "Anthropic through the Claude Code CLI",
        "ticket.triage.event.service": "Anthropic through the Claude Code CLI",
        "pager-os-monitor.service": "monitoring probes of our own sites and the DNS roots",
        "hams-auth-cert-renew.service": "ACME to Let's Encrypt, authenticated by the account key",
        "hams-turn-cert-renew.service": "ACME to Let's Encrypt, authenticated by the account key",
        "hams-parking-cert-renew.service": "ACME to Let's Encrypt, authenticated by the account key",
        "member.cert.service": "ACME to Let's Encrypt, authenticated by the account key (one-click member certificates)",
    }

    def test_every_external_fetch_service_unit_is_either_a_signing_unit_or_a_listed_non_crawler(self):
        seen = set()
        for entry in infra.MANIFEST["static_files"]:
            path = entry["path"]
            if not entry.get("external_fetch") or not path.endswith(".service"):
                continue
            name = os.path.basename(path)
            if "pi500-1" in entry.get("environments", []):
                continue  # the pi500-1 variant of fcc.uls.sync: another host, its key signing is a known open item
            if name == "fcc.uls.sync.service" and "User=odoo" in entry["content"]:
                continue
            seen.add(name)
            with self.subTest(unit=name):
                self.assertTrue(name in self.SIGNING_UNITS or name in self.NOT_CRAWLERS, f"{name} fetches externally: sign it or list it")
                if name in self.SIGNING_UNITS:
                    self.assertIn("HAMS_WEB_BOT_AUTH_KEY_FILE", entry["content"], name)
        self.assertTrue(set(self.SIGNING_UNITS) <= seen, set(self.SIGNING_UNITS) - seen)
        self.assertTrue(set(self.NOT_CRAWLERS) <= seen, set(self.NOT_CRAWLERS) - seen)

    def test_the_event_enrichment_mcp_wrapper_gives_fetch_page_text_the_daemons_own_key(self):
        wrapper = [e for e in infra.MANIFEST["static_files"] if e["path"] == "/usr/local/sbin/run-event-enrichment-mcp.sh"][0]["content"]
        self.assertIn("export HAMS_WEB_BOT_AUTH_KEY_FILE=/opt/hams/spool/web_bot_auth_keys/hamsd_event_enrichment/hamsd_event_enrichment.key\n", wrapper)
        self.assertLess(wrapper.index("HAMS_WEB_BOT_AUTH_KEY_FILE"), wrapper.index("exec /usr/bin/python3"))


class TraversalGrantTests(_SafePatchTestCase):
    """Tests [@ANCHOR: infrastructure:directory_acl]: a daemon family account reaches its own paths
    through an execute-only ACL for hams_traverse, not through hams_com."""

    GRANTED = [
        "/opt/hams", "/opt/hams/etc", "/opt/hams/etc/keys", "/opt/hams/spool", "/opt/hams/downloads",
        "/opt/hams/cache", "/opt/hams/cache/ms-playwright", "/opt/hams/spool/web_bot_auth_keys",
    ]

    ACME_ACCOUNT_PATHS = ["/var/lib/hams-acme", "/var/lib/hams-acme/config", "/var/lib/hams-acme/config/accounts"]

    def _dirs(self):
        return {d["path"]: d for d in infra.MANIFEST["directories"]}

    def test_the_member_cert_account_reads_the_acme_account_and_nothing_else_under_certbots_directory(self):
        # The ACME account certbot registered is read by member.cert.service as hamsd_dns_sync (daemons/member_cert load_account):
        # traverse on the two parents, read on config/accounts below. Never config/live or config/archive (the certificate keys).
        dirs = self._dirs()
        self.assertEqual(dirs["/var/lib/hams-acme"]["acl"], ["u:hamsd_dns_sync:--x"])
        self.assertEqual(dirs["/var/lib/hams-acme/config"]["acl"], ["u:hamsd_dns_sync:--x"])
        accounts = dirs["/var/lib/hams-acme/config/accounts"]
        self.assertEqual(accounts["acl"], ["u:hamsd_dns_sync:rX"])
        self.assertTrue(accounts["acl_recursive"])
        for d in infra.MANIFEST["directories"]:
            if d["path"].startswith("/var/lib/hams-acme"):
                self.assertEqual(d["environments"], ["prod"])
                self.assertIn(d["path"], self.ACME_ACCOUNT_PATHS, "no other path under certbot's directory gets an entry or an ACL")

    def test_a_recursive_directory_acl_runs_setfacl_with_dash_r(self):
        calls = []
        spec = {"path": "/x", "acl": ["u:hamsd_dns_sync:rX"], "acl_recursive": True}
        self.safe_patch_object(infra.shutil, "which", return_value="/usr/bin/setfacl")
        infra._apply_directory_acl(spec, "/x", "prod", calls.append)
        self.assertEqual(calls, [["setfacl", "-R", "-m", "u:hamsd_dns_sync:rX", "/x"]])

    def test_the_directories_a_family_passes_through_grant_execute_only_to_the_traversal_group(self):
        dirs = self._dirs()
        for path in self.GRANTED:
            with self.subTest(path=path):
                self.assertEqual(dirs[path]["acl"], ["g:hams_traverse:--x"])

    def test_nothing_else_carries_an_acl_and_no_grant_is_more_than_execute(self):
        for d in infra.MANIFEST["directories"]:
            if d["path"] in self.ACME_ACCOUNT_PATHS:
                continue
            for entry in d.get("acl", []):
                with self.subTest(path=d["path"], entry=entry):
                    self.assertIn(d["path"], self.GRANTED)
                    self.assertTrue(entry.endswith(":--x"), "a traversal grant must never read or write")

    def test_the_traversal_group_has_no_member_but_the_family_accounts_and_is_created_first(self):
        accounts = infra.MANIFEST["system_accounts"]
        names = [a["user"] for a in accounts]
        traverse = accounts[names.index("hams_traverse")]
        self.assertEqual((traverse["group"], traverse["shell"]), ("hams_traverse", "/usr/sbin/nologin"))
        self.assertNotIn("add_to_users", traverse)
        for acc in accounts:
            if acc["user"].startswith("hamsd_"):
                self.assertLess(names.index("hams_traverse"), names.index(acc["user"]))

    def test_no_family_account_is_in_hams_com(self):
        for acc in infra.MANIFEST["system_accounts"]:
            if acc["user"].startswith("hamsd_"):
                with self.subTest(account=acc["user"]):
                    self.assertNotIn("hams_com", acc.get("member_of", []))
                    self.assertIn("hams_com", acc["not_member_of"])

    def test_a_directory_acl_runs_setfacl_in_production_and_is_planned_without_running(self):
        calls = []
        spec = {"path": "/opt/hams/x", "owner": None, "provision_mode": "750", "environments": ["prod"],
                "acl": ["g:hams_traverse:--x"]}
        self.safe_patch_object(infra.shutil, "which", return_value="/usr/bin/setfacl")
        infra._apply_directory_acl(spec, "/opt/hams/x", "prod", calls.append)
        self.assertEqual(calls, [["setfacl", "-m", "g:hams_traverse:--x", "/opt/hams/x"]])
        calls.clear()
        infra._apply_directory_acl(spec, "/opt/hams/x", "test", calls.append)
        self.assertEqual(calls, [], "a test host does not need the grant and may not have setfacl")
        with infra.planning() as plan:
            infra._apply_directory_acl(spec, "/opt/hams/x", "prod", calls.append)
        self.assertEqual(calls, [])
        self.assertEqual(plan.actions, [("setfacl", "/opt/hams/x: g:hams_traverse:--x")])

    def test_a_missing_setfacl_is_refused_with_the_package_name(self):
        spec = {"path": "/opt/hams/x", "acl": ["g:hams_traverse:--x"]}
        self.safe_patch_object(infra.shutil, "which", return_value=None)
        with self.assertRaisesRegex(RuntimeError, "apt-get install acl"):
            infra._apply_directory_acl(spec, "/opt/hams/x", "prod", lambda c: None)

    def test_the_acl_package_is_installed_by_provisioning(self):
        self.assertIn("acl", [p["debian_name"] for p in infra.MANIFEST["apt_packages"]])

    def test_not_member_of_removes_only_an_existing_membership(self):
        account = [{"user": "hamsd_x", "group": "hamsd_x", "not_member_of": ["hams_com"], "environments": ["prod"]}]
        for members, expected in ((["odoo", "hamsd_x"], [["gpasswd", "-d", "hamsd_x", "hams_com"]]), (["odoo"], [])):
            with self.subTest(members=members):
                calls = []
                patcher = patch.dict(infra.MANIFEST, {"system_accounts": account})
                patcher.start()
                self.addCleanup(patcher.stop)
                self.safe_patch_object(infra.pwd, "getpwnam", return_value=MagicMock())
                self.safe_patch_object(infra.grp, "getgrnam", return_value=MagicMock(gr_mem=members))
                infra.provision_system_accounts(calls.append, environment="prod")
                self.assertEqual([c for c in calls if c[0] == "gpasswd"], expected)


class SystemAccountMemberOfTests(_SafePatchTestCase):
    def _provision(self, accounts):
        calls = []
        self.safe_patch_dict(infra.MANIFEST, {"system_accounts": accounts})
        self.safe_patch_object(infra.pwd, "getpwnam", side_effect=KeyError("no such user"))
        self.safe_patch_object(infra.grp, "getgrnam", side_effect=KeyError("no such group"))
        infra.provision_system_accounts(calls.append, environment="prod")
        return calls

    def safe_patch_dict(self, target, values):
        patcher = patch.dict(target, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_member_of_adds_the_account_to_each_existing_group_after_creating_it(self):
        calls = self._provision([{
            "user": "hamsd_example", "group": "hamsd_example", "shell": "/usr/sbin/nologin",
            "member_of": ["hams_com", "other_group"], "environments": ["prod"],
        }])
        self.assertEqual(calls[0], ["groupadd", "--system", "hamsd_example"])
        self.assertEqual(calls[1][0], "useradd")
        self.assertEqual(calls[2:], [
            ["usermod", "-a", "-G", "hams_com", "hamsd_example"],
            ["usermod", "-a", "-G", "other_group", "hamsd_example"],
        ])

    def test_an_account_without_member_of_gets_no_extra_usermod(self):
        calls = self._provision([{
            "user": "plain", "group": "plain", "environments": ["prod"],
        }])
        self.assertEqual([c[0] for c in calls], ["groupadd", "useradd"])


class RecursiveOwnerTests(_TmpDirTestCase):
    """apply_permissions(recursive=True) re-owns what an earlier run left below a state directory."""

    def _fake_account(self):
        self.safe_patch_object(infra.pwd, "getpwnam", return_value=MagicMock(pw_uid=4242))
        self.safe_patch_object(infra.grp, "getgrnam", return_value=MagicMock(gr_gid=4343))

    def test_every_entry_below_is_re_owned_and_symlinks_are_not_followed(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(outside, ignore_errors=True))
        with open(os.path.join(outside, "victim"), "w", encoding="utf-8") as victim:
            victim.write("x")
        top = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(top, "images"))
        with open(os.path.join(top, "images", "a.png"), "w", encoding="utf-8") as png:
            png.write("x")
        os.symlink(outside, os.path.join(top, "escape"))
        self._fake_account()
        chowned = []
        self.safe_patch_object(infra.os, "chown", side_effect=lambda p, u, g: chowned.append(("chown", p, u, g)))
        self.safe_patch_object(infra.os, "lchown", side_effect=lambda p, u, g: chowned.append(("lchown", p, u, g)))
        infra.apply_permissions(top, "acct:acct", 0o750, recursive=True)
        self.assertIn(("chown", top, 4242, 4343), chowned)
        lchowned = {path for kind, path, _u, _g in chowned if kind == "lchown"}
        self.assertEqual(
            lchowned,
            {
                os.path.join(top, "images"),
                os.path.join(top, "images", "a.png"),
                os.path.join(top, "escape"),
            },
        )
        self.assertFalse(any(p.startswith(outside) for _k, p, _u, _g in chowned), "a symlink target was followed")
        self.assertEqual(stat_mode(top), 0o750)
        self.assertNotEqual(stat_mode(os.path.join(top, "images")), 0o750, "children keep their own mode")

    def test_without_recursive_only_the_directory_itself_is_touched(self):
        top = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(top, "images"))
        self._fake_account()
        chowned = []
        self.safe_patch_object(infra.os, "chown", side_effect=lambda p, u, g: chowned.append(p))
        self.safe_patch_object(infra.os, "lchown", side_effect=lambda p, u, g: chowned.append(p))
        infra.apply_permissions(top, "acct:acct", 0o750)
        self.assertEqual(chowned, [top])

    def test_apply_production_directories_passes_recursive_owner_through(self):
        directories = [
            {"path": "/opt/hams/x_state", "owner": "acct:acct", "provision_mode": "750",
             "recursive_owner": True, "environments": ["prod"]},
            {"path": "/opt/hams/y_plain", "owner": "acct:acct", "provision_mode": "750",
             "environments": ["prod"]},
        ]
        self.safe_patch_object(infra, "apply_permissions")
        with patch.dict(infra.MANIFEST, {"directories": directories}):
            infra.apply_production_directories(environment="prod", dest_dir=self.tmp)
        flags = {call.args[0].rsplit("/", 1)[1]: call.kwargs["recursive"] for call in infra.apply_permissions.call_args_list}
        self.assertEqual(flags, {"x_state": True, "y_plain": False})


class AclDirectoryMaskTests(_TmpDirTestCase):
    """A directory that carries a named ACL entry shows its mask as the group bits (710 = mask --x). A chmod to the
    manifest's 700 zeroes the mask until setfacl re-runs: a window (and, if setfacl fails, a lasting lockout) for the
    named user on every provisioning run. Found 2026-12-10 on hams1 (/var/lib/hams-acme/config)."""

    def _run(self, current_mode, wanted="700", has_acl=True):
        path = os.path.join(self.tmp, "acme_config")
        os.makedirs(path)
        os.chmod(path, current_mode)
        self.safe_patch_object(infra.os, "listxattr",
                               return_value=["system.posix_acl_access"] if has_acl else [])
        self.safe_patch_object(infra, "apply_permissions")
        self.safe_patch_object(infra, "_apply_directory_acl")
        spec = {"path": path, "owner": None, "provision_mode": wanted, "acl": ["u:x:--x"], "environments": ["prod"]}
        with patch.dict(infra.MANIFEST, {"directories": [spec]}):
            infra.apply_production_directories(environment="prod")
        return infra.apply_permissions.call_args

    def test_group_bits_of_an_acl_directory_are_its_mask_and_are_not_chmodded(self):
        # Tests [@ANCHOR: infrastructure:apply_production_directories]
        self.assertIsNone(self._run(0o710).args[2])

    def test_other_bits_of_an_acl_directory_are_still_corrected(self):
        self.assertEqual(self._run(0o717).args[2], 0o700)

    def test_a_directory_without_an_acl_is_chmodded_as_before(self):
        self.assertEqual(self._run(0o710, has_acl=False).args[2], 0o700)

    def test_plan_does_not_report_the_mask_as_a_mode_change(self):
        # Tests [@ANCHOR: infrastructure:plan_ownership]
        path = os.path.join(self.tmp, "p")
        os.makedirs(path)
        os.chmod(path, 0o710)
        self.safe_patch_object(infra.os, "listxattr", return_value=["system.posix_acl_access"])
        spec = {"path": path, "owner": None, "provision_mode": "700", "acl": ["u:x:--x"], "environments": ["prod"]}
        with patch.dict(infra.MANIFEST, {"directories": [spec]}), infra.planning(), \
                patch.object(infra, "_plan") as plan:
            infra.apply_production_directories(environment="prod")
        self.assertNotIn("chmod", [c.args[0] for c in plan.call_args_list])


def stat_mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class RedactCommandTests(unittest.TestCase):
    def test_masks_psql_password_variables_and_rabbitmq_passwords(self):
        # Tests [@ANCHOR: infrastructure:redact_command]
        self.assertEqual(
            infra.redact_command(["sudo", "-u", "postgres", "psql", "-v", "role_name=x", "-v", "db_pass=s3cret"]),
            ["sudo", "-u", "postgres", "psql", "-v", "role_name=x", "-v", "db_pass=<redacted>"],
        )
        self.assertEqual(
            infra.redact_command(["rabbitmqctl", "change_password", "hams", "s3cret"]),
            ["rabbitmqctl", "change_password", "hams", "<redacted>"],
        )
        self.assertEqual(infra.redact_command(["systemctl", "restart", "x"]), ["systemctl", "restart", "x"])


class AptInstallSafetyTests(_TmpDirTestCase):
    """Round-2 production runbook, 2026-10-03: a re-run's `apt-get install -y <MANIFEST list>` aborted
    on hams1's `apt-mark hold odoo`, and without the hold would have upgraded odoo, pgbackrest and
    pgvector and replaced the installed Rust toolchain."""

    def test_filter_skips_installed_held_and_toolchain_packages(self):
        # Tests [@ANCHOR: infrastructure:_filter_apt_install]
        to_install, skipped = infra._filter_apt_install(
            ["odoo", "pgbackrest", "cargo-web", "redis-server", "python3-new", "python3-new"],
            installed={"pgbackrest", "redis-server"},
            held={"odoo"},
            have_cargo=True,
        )
        self.assertEqual(to_install, ["python3-new"])
        self.assertEqual(skipped["odoo"], "held (apt-mark hold)")
        self.assertEqual(skipped["pgbackrest"], "already installed")
        self.assertIn("cargo", skipped["cargo-web"])
        to_install, _ = infra._filter_apt_install(["cargo-web"], set(), set(), have_cargo=False)
        self.assertEqual(to_install, ["cargo-web"])

    def test_parse_apt_simulation(self):
        # Tests [@ANCHOR: infrastructure:_parse_apt_simulation]
        out = (
            "Inst libfoo1 (1.2 Debian:13 [amd64])\n"
            "Inst odoo [19.0.20260923] (19.0.20261002 Odoo [all])\n"
            "Remv rustc-web [1.96]\n"
            "Conf libfoo1 (1.2 Debian:13 [amd64])\n"
        )
        self.assertEqual(infra._parse_apt_simulation(out), (["libfoo1"], ["odoo"], ["rustc-web"]))

    def _fake_probes(self, installed="", held="", simulation="", sim_rc=0):
        def fake_run(cmd, **kwargs):
            if cmd[0] == "dpkg-query":
                return subprocess.CompletedProcess(cmd, 0, stdout=installed, stderr="")
            if cmd[:2] == ["apt-mark", "showhold"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=held, stderr="")
            if cmd[:2] == ["apt-get", "-s"]:
                return subprocess.CompletedProcess(cmd, sim_rc, stdout=simulation, stderr="E: held")
            raise AssertionError(f"unexpected command {cmd}")
        self.safe_patch_object(infra.subprocess, "run", side_effect=fake_run)
        self.safe_patch_object(infra.shutil, "which", return_value="/usr/bin/cargo")

    def test_installs_only_missing_packages_with_no_upgrade(self):
        # Tests [@ANCHOR: infrastructure:_apt_install_missing]
        # Tests [@ANCHOR: infrastructure:_installed_apt_packages]
        # Tests [@ANCHOR: infrastructure:_held_apt_packages]
        self._fake_probes(installed="ii  odoo\nii  pgbackrest\nrc  oldpkg\n", held="odoo\n",
                          simulation="Inst python3-new (1 Debian [all])\n")
        run_cmd = MagicMock()
        installed = infra._apt_install_missing(
            run_cmd, ["odoo", "pgbackrest", "python3-new", "cargo-web"], ["-o", "x"], "t"
        )
        self.assertEqual(installed, ["python3-new"])
        run_cmd.assert_called_once_with(["apt-get", "install", "-y", "--no-upgrade", "-o", "x", "python3-new"])

    def test_refuses_an_install_that_would_remove_or_upgrade_a_protected_package(self):
        for simulation in ("Remv rustc-web [1.96]\nInst rustc (1.85 Debian [amd64])\n",
                           "Inst postgresql-18-pgvector [0.8.0] (0.8.1 PGDG [amd64])\nInst python3-new (1)\n"):
            with self.subTest(simulation=simulation):
                infra.reset_hook_failures()
                self._fake_probes(simulation=simulation)
                run_cmd = MagicMock()
                self.assertEqual(infra._apt_install_missing(run_cmd, ["python3-new"], [], "t"), [])
                run_cmd.assert_not_called()
                self.assertEqual(infra.get_hook_failures()[0][0], "apt_install:t")

    def test_refuses_when_apt_itself_refuses_over_a_hold(self):
        self._fake_probes(sim_rc=100)
        run_cmd = MagicMock()
        self.assertEqual(infra._apt_install_missing(run_cmd, ["python3-new"], [], "t"), [])
        run_cmd.assert_not_called()

    def test_provision_environment_has_no_bare_apt_install_left(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertNotIn('["apt-get", "install", "-y"]', source)
        self.assertEqual(source.count("_apt_install_missing("), 3)


class PlaywrightTestBrowserTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:playwright_test_browser_commands]"""

    def test_browser_goes_into_the_invoking_users_own_cache(self):
        me = pwd.getpwuid(os.getuid())
        if me.pw_name == "root":
            self.skipTest("needs a non-root invoking user")
        deps, browser = infra.playwright_test_browser_commands(me.pw_name)
        self.assertEqual(deps[-3:], ["playwright", "install-deps", "chromium-headless-shell"])
        self.assertEqual(
            browser,
            ["runuser", "-u", me.pw_name, "--", "env", "-u", "PLAYWRIGHT_BROWSERS_PATH", f"HOME={me.pw_dir}",
             "python3", "-m", "playwright", "install", "chromium-headless-shell"],
        )

    def test_provisioning_as_root_installs_into_roots_cache(self):
        for user in (None, "", "root"):
            with self.subTest(user=user):
                _deps, browser = infra.playwright_test_browser_commands(user)
                self.assertEqual(browser, ["python3", "-m", "playwright", "install", "chromium-headless-shell"])

    def test_provision_environment_installs_it_only_for_a_test_host(self):
        source = inspect.getsource(infra.provision_environment)
        self.assertIn("playwright_test_browser_commands(orig_user)", source)
        # It sits after the test-only apt install, inside the same `if is_test:` block.
        self.assertGreater(
            source.index("playwright_test_browser_commands(orig_user)"),
            source.index('"test-only",'),
        )


class DeployedDaemonsCopyTests(_TmpDirTestCase):
    """Tests [@ANCHOR: infrastructure:_skip_deployed_copy]

    Round-2 production runbook, 2026-10-03: provisioning copied hams_com's src daemons/ over
    /opt/hams/daemons and so reverted 79 newer files deployed by `deploy_to_production.py
    --sync-daemons`, then crashed on a dangling symlink."""

    def _manifest(self, src, dest, flagged=True):
        spec = {
            "src": src, "path": dest, "owner": None, "mode": "755",
            "environments": ["prod"], "post_provision_hooks": [MagicMock(__name__="hook")],
        }
        if flagged:
            spec["deployed_by_sync_daemons"] = True
        self.safe_patch_dict(infra.MANIFEST, {"static_files": [spec]})
        return spec

    def safe_patch_dict(self, target, values):
        patcher = patch.dict(target, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _tree(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        with open(os.path.join(src, "main.py"), "w") as f:
            f.write("new = 1\n")
        dest = os.path.join(self.tmp, "daemons")
        return src, dest

    def test_a_deployed_host_keeps_its_daemons_and_runs_no_hooks(self):
        src, dest = self._tree()
        os.makedirs(dest)
        with open(os.path.join(dest, "main.py"), "w") as f:
            f.write("deployed = 2\n")
        deploy_log = os.path.join(self.tmp, "DEPLOY_LOG")
        open(deploy_log, "w").close()
        self.safe_patch_object(infra, "DEPLOY_LOG_PATH", deploy_log)
        spec = self._manifest(src, dest)
        infra.provision_static_files(MagicMock(), {}, environment="prod")
        with open(os.path.join(dest, "main.py")) as f:
            self.assertEqual(f.read(), "deployed = 2\n")
        spec["post_provision_hooks"][0].assert_not_called()

    def test_a_fresh_install_still_copies_and_skips_a_dangling_symlink(self):
        src, dest = self._tree()
        os.symlink("/nonexistent/hams_open/ham_digital_modes", os.path.join(src, "ham_digital_modes"))
        self.safe_patch_object(infra, "DEPLOY_LOG_PATH", os.path.join(self.tmp, "no_DEPLOY_LOG"))
        self.safe_patch_object(infra, "apply_permissions")
        spec = self._manifest(src, dest)
        infra.provision_static_files(MagicMock(), {}, environment="prod")
        with open(os.path.join(dest, "main.py")) as f:
            self.assertEqual(f.read(), "new = 1\n")
        spec["post_provision_hooks"][0].assert_called_once()
        self.assertEqual(infra.get_hook_failures(), [])

    def test_both_daemon_trees_are_flagged_in_the_manifest(self):
        flagged = {s["path"] for s in infra.MANIFEST["static_files"] if s.get("deployed_by_sync_daemons")}
        self.assertEqual(flagged, {"/opt/hams/daemons", "/opt/hams/daemons/backup_worker"} | {
            "/opt/hams/daemons/" + n for n in (
                "robots_txt_policy.py", "ssrf_safe_fetch.py", "glyph_normalizer.py", "repeater_page_text.py", "club_spam.py",
                "exception_reporter.py", "pagerduty_maintenance.py")})


class PreserveExistingDirectoryTests(_TmpDirTestCase):
    def test_an_existing_preserve_existing_directory_keeps_its_mode(self):
        # Tests [@ANCHOR: infrastructure:apply_production_directories]
        existing = os.path.join(self.tmp, "var/log/redis")
        os.makedirs(existing)
        os.chmod(existing, 0o2750)
        missing = os.path.join(self.tmp, "new")
        self.safe_patch_dict(infra.MANIFEST, {"directories": [
            {"path": existing, "owner": None, "provision_mode": "755", "environments": ["prod"],
             "preserve_existing": True},
            {"path": missing, "owner": None, "provision_mode": "750", "environments": ["prod"],
             "preserve_existing": True},
        ]})
        infra.apply_production_directories(environment="prod")
        self.assertEqual(os.stat(existing).st_mode & 0o7777, 0o2750)
        self.assertEqual(os.stat(missing).st_mode & 0o777, 0o750)

    def safe_patch_dict(self, target, values):
        patcher = patch.dict(target, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_var_log_redis_is_preserved(self):
        entry = [d for d in infra.MANIFEST["directories"] if d["path"] == "/var/log/redis"][0]
        self.assertTrue(entry.get("preserve_existing"))


class ConditionalRestartTests(_SafePatchTestCase):
    def test_redis_acl_write_reports_whether_anything_changed(self):
        self.safe_patch_object(infra, "apply_permissions")
        with tempfile.TemporaryDirectory() as directory:
            conf = os.path.join(directory, "redis.conf")
            include = os.path.join(directory, "hams-acl.conf")
            open(conf, "w").close()
            env_vars = {"REDIS_USERNAME": "hams_redis", "REDIS_PASSWORD": "pw"}
            self.assertTrue(infra._write_redis_acl_include(env_vars, conf, include))
            self.assertFalse(infra._write_redis_acl_include(env_vars, conf, include))
            env_vars["REDIS_PASSWORD"] = "pw2"
            self.assertTrue(infra._write_redis_acl_include(env_vars, conf, include))

    def test_each_restart_is_conditional_on_its_config_change(self):
        source = inspect.getsource(infra.provision_environment)
        for service, guard in (
            ("rabbitmq-server", "if rabbitmq_conf_changed:"),
            ("redis-server", "redis_conf_changed"),
            ("postgresql", "if postgresql_restart_needed:"),
        ):
            idx = source.index(f'["systemctl", "restart", "{service}"]')
            self.assertIn(guard, source[idx - 300:idx], service)


class ProvisionPlanModeTests(_TmpDirTestCase):
    """Tests [@ANCHOR: infrastructure:provision_plan]

    provision_environment(plan=True) runs end to end here with every mutating primitive patched to
    fail the test: nothing may be written, created, linked, chowned, copied or run."""

    READ_ONLY_PREFIXES = (
        "dpkg-query", "apt-mark showhold", "apt-get -s", "apt-cache", "bash -c apt-cache",
        "systemctl is-enabled", "rabbitmqctl list_users", "sudo -u postgres psql", "dpkg-architecture",
    )

    def _forbid(self, name):
        def fail(*args, **kwargs):
            raise AssertionError(f"plan mode called {name}{args}")
        return fail

    def test_plan_changes_nothing_and_prints_no_secret(self):
        repo = os.path.join(self.tmp, "hams_open")
        for rel in ("hams_shared/tools", "zero_sudo", "backup_management/daemon"):
            os.makedirs(os.path.join(repo, rel))
        open(os.path.join(repo, "zero_sudo", "__manifest__.py"), "w").close()
        hams_com = os.path.join(self.tmp, "hams_com")
        os.makedirs(os.path.join(hams_com, "ham_base"))
        os.makedirs(os.path.join(hams_com, "daemons"))
        open(os.path.join(hams_com, "ham_base", "__manifest__.py"), "w").close()
        pg_conf = os.path.join(self.tmp, "postgresql.conf")
        with open(pg_conf, "w") as f:
            f.write("listen_addresses = '*'\n")

        printed = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            text = " ".join(cmd)
            if text.startswith("sudo -u postgres psql") and "SELECT" not in (kwargs.get("input") or ""):
                raise AssertionError(f"plan mode ran a mutating psql: {cmd}")
            if not text.startswith(self.READ_ONLY_PREFIXES):
                raise AssertionError(f"plan mode ran {cmd}")
            stdout = ""
            if text.startswith("systemctl is-enabled"):
                stdout = "disabled\n"
            elif text.startswith("apt-cache show"):
                stdout = f"Package: {cmd[-1]}\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        real_open = builtins.open

        def guarded_open(file, mode="r", *args, **kwargs):
            if any(flag in mode for flag in "wax+"):
                raise AssertionError(f"plan mode opened {file!r} for writing")
            return real_open(file, mode, *args, **kwargs)

        real_os_open = os.open

        def guarded_os_open(path, flags, *args, **kwargs):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                raise AssertionError(f"plan mode os.open'ed {path!r} for writing")
            return real_os_open(path, flags, *args, **kwargs)

        self.safe_patch_object(infra.subprocess, "run", side_effect=fake_subprocess_run)
        self.safe_patch_object(builtins, "open", side_effect=guarded_open)
        self.safe_patch_object(infra.os, "open", side_effect=guarded_os_open)
        for name in ("symlink", "makedirs", "chown", "chmod", "replace", "remove", "rename", "fchmod"):
            self.safe_patch_object(infra.os, name, side_effect=self._forbid(f"os.{name}"))
        for name in ("copytree", "copy2", "rmtree"):
            self.safe_patch_object(infra.shutil, name, side_effect=self._forbid(f"shutil.{name}"))

        def fill_env(env, is_test):
            # Stands in for load_and_prompt_env (which reads the host's real /opt/hams/etc):
            # every placeholder the MANIFEST renders gets a harmless value.
            for spec in infra.MANIFEST["static_files"]:
                for field in ("content", "path", "src"):
                    for name in re.findall(r"\{([A-Z][A-Z0-9_]*)\}", spec.get(field, "") or ""):
                        env.setdefault(name, "placeholder")
            for keys in infra.MANIFEST["env_groups"].values():
                for key in keys:
                    env.setdefault(key, "placeholder")

        self.safe_patch_object(infra, "load_and_prompt_env", side_effect=fill_env)
        self.safe_patch_object(infra, "download_file", side_effect=self._forbid("download_file"))
        self.safe_patch_object(infra, "initialize_odoo_database", side_effect=self._forbid("initialize_odoo_database"))
        self.safe_patch_object(infra, "run_post_provision_smoketest", side_effect=self._forbid("smoketest"))
        original_lockdown = infra._apply_postgresql_lockdown
        self.safe_patch_object(infra, "_apply_postgresql_lockdown", side_effect=lambda: original_lockdown([pg_conf]))
        self.safe_patch_dict(os.environ, {"HAMS_ISOLATED_NS": ""})
        del os.environ["HAMS_ISOLATED_NS"]

        def plan_run(cmd, **kwargs):
            printed.append(" ".join(infra.redact_command(cmd)))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        env_vars = {
            "REPO_ROOT": repo, "DB_NAME": "hams_prod", "DB_PASS": "SEKRET-db",
            "REDIS_USERNAME": "hams_redis", "REDIS_PASSWORD": "SEKRET-redis",
            "RMQ_USER": "hams_rabbitmq", "RMQ_PASS": "SEKRET-rmq",
        }
        with patch("sys.stdout") as stdout:
            recorded = infra.provision_environment(
                plan_run, env_vars, None, os_id="debian", hold_odoo=True, plan=True
            )
        stdout_text = "".join(str(c.args[0]) for c in stdout.write.call_args_list if c.args)
        self.assertFalse(infra._planning(), "plan mode must be switched off afterwards")
        kinds = {kind for kind, _ in recorded.actions}
        self.assertTrue({"write", "hook"} <= kinds, kinds)
        self.assertTrue(any("restart postgresql" in cmd for cmd in printed), printed)
        self.assertTrue(any(cmd.startswith("apt-get install -y --no-upgrade") for cmd in printed), printed)
        everything = stdout_text + "\n".join(printed) + repr(recorded.actions)
        for secret in ("SEKRET-db", "SEKRET-redis", "SEKRET-rmq"):
            self.assertNotIn(secret, everything)
        with real_open(pg_conf) as f:
            self.assertEqual(f.read(), "listen_addresses = '*'\n")

    def safe_patch_dict(self, target, values):
        patcher = patch.dict(target, values)
        patcher.start()
        self.addCleanup(patcher.stop)


class TicketTriageTimerUnitTests(unittest.TestCase):
    """Bruce, 2026-10-04 (NIGHT_PLAN decision 199): the AI ticket-triage agent runs on a timer,
    drafts only. The unit must be linked but never enabled until the operator opts in, must never
    run in a test environment, and must carry the kill switch and a state directory."""

    UNITS = (
        "ticket.triage.service", "ticket.triage.timer", "ticket.triage.path", "ticket.triage.event.service",
    )

    def _spec(self, name):
        for spec in infra.MANIFEST["static_files"]:
            if os.path.basename(spec["path"]) == name:
                return spec
        self.fail(f"{name} missing from the MANIFEST")

    def test_both_units_are_external_fetch_and_opt_in_and_prod_only(self):
        for name in self.UNITS:
            spec = self._spec(name)
            self.assertTrue(spec.get("external_fetch"), name)
            self.assertTrue(spec.get("opt_in"), name)
            self.assertEqual(spec["environments"], ["prod"], name)
        self.assertLessEqual(set(self.UNITS), infra.opt_in_unit_names())
        self.assertLessEqual(set(self.UNITS), infra.external_fetch_unit_names())

    def test_the_timer_never_replays_missed_runs_and_spreads_its_start(self):
        text = self._spec("ticket.triage.timer")["content"]
        self.assertIn("Persistent=false", text)
        self.assertIn("RandomizedDelaySec=", text)
        # The timer is only the FALLBACK since triage became event-driven (NIGHT_PLAN decision 222):
        # every few hours, not hourly.
        self.assertIn("OnCalendar=*-*-* 00/4:07:00", text)
        self.assertNotIn("OnCalendar=hourly", text)

    def test_the_service_has_the_kill_switch_state_directory_and_a_timeout_above_the_cli_ceiling(self):
        text = self._spec("ticket.triage.service")["content"]
        self.assertIn("ConditionPathExists=!/opt/hams/etc/ticket_triage.disabled", text)
        self.assertIn("StateDirectory=hams-ticket-triage", text)
        timeout = int(re.search(r"^TimeoutStartSec=(\d+)$", text, re.M).group(1))
        self.assertGreater(timeout, 660)  # pre-check 60s + CLI hard timeout 600s
        self.assertIn("Type=oneshot", text)

    def test_the_path_unit_watches_the_spool_hams_helpdesk_writes_and_starts_the_event_service(self):
        text = self._spec("ticket.triage.path")["content"]
        self.assertIn("PathExistsGlob=/opt/hams/spool/ticket_triage/ticket-*.json", text)
        self.assertIn("Unit=ticket.triage.event.service", text)
        self.assertIn("WantedBy=paths.target", text)
        self.assertIn("TriggerLimitBurst=", text)

    def test_the_spool_directory_is_the_triage_accounts_group_writable_for_odoo_and_prod_only(self):
        entries = [e for e in infra.MANIFEST["directories"] if e["path"] == "/opt/hams/spool/ticket_triage"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["owner"], "hamsd_ticket_triage:hamsd_ticket_triage")
        self.assertEqual(entries[0]["provision_mode"], "2770")
        self.assertEqual(entries[0]["environments"], ["prod"])

    def test_the_event_service_consumes_before_anything_can_skip_or_fail_it(self):
        text = self._spec("ticket.triage.event.service")["content"]
        self.assertIn("ExecStart=/usr/bin/python3 /opt/hams/daemons/ticket_triage_agent/main.py --event", text)
        # A skipped or failed start would leave the wake-up files, and the path unit would re-fire
        # until its trigger limit: the kill switch lives in main.py, which deletes the files first.
        self.assertNotIn("ConditionPathExists", text)
        self.assertNotIn("ExecStartPre", text)
        self.assertIn(
            f"ReadWritePaths={infra.ACCOUNT_HOME_PARENT}/hams_ai_agent /opt/hams/spool/ticket_triage", text
        )
        self.assertIn("HAMS_TRIAGE_SPOOL_DIR=/opt/hams/spool/ticket_triage", text)
        self.assertIn("StateDirectory=hams-ticket-triage", text)  # the same lock and counters as the timer path
        self.assertIn("Type=oneshot", text)
        timeout = int(re.search(r"^TimeoutStartSec=(\d+)$", text, re.M).group(1))
        self.assertGreaterEqual(timeout, 120 + 700 + 60 + 600)  # debounce + lock wait + pre-check + CLI

    def test_the_event_service_has_the_same_sandbox_as_the_timer_service_apart_from_its_spool_path(self):
        def sandbox(name):
            text = self._spec(name)["content"]
            keep = ("ProtectSystem=", "ProtectHome=", "PrivateTmp=", "PrivateDevices=", "RestrictAddressFamilies=",
                    "CapabilityBoundingSet=", "User=", "StateDirectory=", "WorkingDirectory=")
            return {line for line in text.splitlines() if line.startswith(keep)}
        self.assertEqual(sandbox("ticket.triage.service"), sandbox("ticket.triage.event.service"))
        directives = [
            line for line in self._spec("ticket.triage.event.service")["content"].splitlines()
            if not line.startswith("#")
        ]
        self.assertFalse([line for line in directives if line.startswith("NoNewPrivileges")])

    def test_the_event_service_is_off_the_shared_odoo_account_ratchet(self):
        self.assertNotIn("ticket.triage.event.service", infra.SHARED_ODOO_ACCOUNT_UNITS)

    def test_provisioning_links_but_does_not_enable_the_path_unit_unless_named_and_never_in_test(self):
        linked = ["ticket.triage.path", "ticket.triage.timer", "stray.odoo.shell.detector.timer"]
        self.assertEqual(
            infra._activation_units_to_enable(linked, is_test_env=False), ["stray.odoo.shell.detector.timer"],
        )
        self.assertIn(
            "ticket.triage.path",
            infra._activation_units_to_enable(linked, False, opt_in_units=("ticket.triage.path",)),
        )
        self.assertNotIn(
            "ticket.triage.path",
            infra._activation_units_to_enable(linked, True, opt_in_units=("ticket.triage.path",)),
        )
        for name in ("ticket.triage.event.service", "ticket.triage.path"):
            self.assertIn(name, infra.opt_in_unit_names())
            self.assertIn(name, infra.external_fetch_unit_names())
        self.assertNotIn("ticket.triage.event.service", infra._smoketest_candidate_services(True, False))
        self.assertNotIn(
            "ticket.triage.event.service",
            infra._smoketest_candidate_services(True, True, opt_in_units=("ticket.triage.event.service",)),
        )

    def test_the_model_is_not_given_a_shell_account_the_unit_is_only_the_supervisor(self):
        accounts = {a["user"]: a for a in infra.MANIFEST["system_accounts"]}
        self.assertEqual(accounts["hams_ai_agent"]["shell"], "/usr/sbin/nologin")
        self.assertNotIn("ticket.triage.service", infra.SHARED_ODOO_ACCOUNT_UNITS)

    def test_provisioning_links_but_does_not_enable_the_timer_unless_named(self):
        linked = ["ticket.triage.timer", "stray.odoo.shell.detector.timer"]
        self.assertEqual(
            infra._activation_units_to_enable(linked, is_test_env=False),
            ["stray.odoo.shell.detector.timer"],
        )
        self.assertIn(
            "ticket.triage.timer",
            infra._activation_units_to_enable(linked, False, opt_in_units=("ticket.triage.timer",)),
        )
        self.assertNotIn(
            "ticket.triage.timer",
            infra._activation_units_to_enable(linked, True, opt_in_units=("ticket.triage.timer",)),
        )

    def test_the_smoketest_never_starts_the_service_unless_named_and_never_in_test(self):
        self.assertNotIn("ticket.triage.service", infra._smoketest_candidate_services(True, False))
        self.assertNotIn(
            "ticket.triage.service",
            infra._smoketest_candidate_services(True, True, opt_in_units=("ticket.triage.service",)),
        )

    def test_the_mcp_wrapper_refuses_every_argument_but_count_pending(self):
        text = self._spec("run-ticket-triage-mcp.sh")["content"]
        self.assertIn("--count-pending)", text)
        self.assertIn("exit 2", text)
        self.assertNotIn("export HAMS_TRIAGE_ENABLE_PROPOSE_FIX", text)


class ModelFilesTests(_SafePatchTestCase):
    """Tests [@ANCHOR: infrastructure:provision_model_files]

    The simulated-band bots' Piper voice and faster-whisper model are fetched on a production
    host only, checksum-verified. No test here touches the network: the transport is injected."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        infra.reset_hook_failures()

    def _manifest(self, contents):
        specs = []
        for name, data in contents.items():
            specs.append({
                "path": os.path.join(self.tmp, name),
                "url": f"https://example.invalid/{name}",
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "owner": "hams_com:hams_com",
                "mode": "640",
            })
        return patch.dict(infra.MANIFEST, {"model_files": specs})

    def _fetcher(self, served, calls):
        def fetch(url, part_path, expected_size):
            calls.append(url)
            with open(part_path, "wb") as f:
                f.write(served[url.rsplit("/", 1)[1]])
        return fetch

    def test_the_manifest_pins_every_file_and_has_a_directory_for_it(self):
        specs = infra.MANIFEST["model_files"]
        self.assertGreaterEqual(len(specs), 6)
        directories = {d["path"] for d in infra.MANIFEST["directories"]}
        seen = set()
        for spec in specs:
            self.assertRegex(spec["sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(spec["size"], 0)
            self.assertTrue(spec["url"].startswith("https://"))
            self.assertTrue(spec["path"].startswith(("/opt/hams/models/", "/opt/hams/llm/models/")))
            self.assertNotIn(spec["path"], seen)
            seen.add(spec["path"])
            self.assertIn(os.path.dirname(spec["path"]), directories)

    def test_the_bot_units_point_the_daemon_at_exactly_the_manifest_paths(self):
        paths = {s["path"] for s in infra.MANIFEST["model_files"]}
        for unit in ("hams.simulated.bots.service", "hams.simulated.observer.service"):
            spec = next(s for s in infra.MANIFEST["static_files"] if s["path"].endswith("/" + unit))
            self.assertIn('Environment="HAMS_PIPER_VOICE_PATH=/opt/hams/models/piper/en_US-lessac-low.onnx"', spec["content"])
            self.assertIn('Environment="HAMS_WHISPER_MODEL_DIR=/opt/hams/models/faster-whisper-tiny.en"', spec["content"])
        self.assertIn("/opt/hams/models/piper/en_US-lessac-low.onnx", paths)
        for name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
            self.assertIn("/opt/hams/models/faster-whisper-tiny.en/" + name, paths)

    def test_a_test_environment_never_fetches(self):
        calls = []
        with self._manifest({"a.bin": b"abc"}):
            self.assertEqual(infra.provision_model_files(environment="test", fetch=self._fetcher({"a.bin": b"abc"}, calls)), [])
            with patch.dict(os.environ, {"HAMS_ISOLATED_NS": "1"}):
                self.assertEqual(infra.provision_model_files(environment="prod", fetch=self._fetcher({"a.bin": b"abc"}, calls)), [])
            self.assertEqual(infra.provision_model_files(environment="prod", dest_dir=self.tmp, fetch=self._fetcher({"a.bin": b"abc"}, calls)), [])
        self.assertEqual(calls, [])

    def test_the_default_transport_is_never_reached_by_a_test_environment(self):
        with self._manifest({"a.bin": b"abc"}), patch.object(infra, "_fetch_model_to") as real:
            infra.provision_model_files(environment="test")
        real.assert_not_called()

    def test_a_missing_file_is_fetched_verified_and_installed(self):
        calls = []
        data = {"a.bin": b"abc" * 100}
        with self._manifest(data), patch.object(infra, "apply_permissions"):
            failed = infra.provision_model_files(environment="prod", fetch=self._fetcher(data, calls))
        self.assertEqual(failed, [])
        self.assertEqual(len(calls), 1)
        with open(os.path.join(self.tmp, "a.bin"), "rb") as f:
            self.assertEqual(f.read(), data["a.bin"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "a.bin.part")))

    def test_a_file_that_already_verifies_is_not_fetched_again(self):
        calls = []
        data = {"a.bin": b"hello"}
        with open(os.path.join(self.tmp, "a.bin"), "wb") as f:
            f.write(data["a.bin"])
        with self._manifest(data), patch.object(infra, "apply_permissions"):
            self.assertEqual(infra.provision_model_files(environment="prod", fetch=self._fetcher(data, calls)), [])
        self.assertEqual(calls, [])

    def test_a_file_that_already_verifies_still_gets_the_manifests_owner_and_mode(self):
        # The speech models moved to the group hamsd_simbots (2026-11-19): the copies already on a host must follow the manifest
        # without a new download.
        calls = []
        data = {"a.bin": b"hello"}
        path = os.path.join(self.tmp, "a.bin")
        with open(path, "wb") as f:
            f.write(data["a.bin"])
        with self._manifest(data), patch.object(infra, "apply_permissions") as apply:
            infra.provision_model_files(environment="prod", fetch=self._fetcher(data, calls))
            with infra.planning():
                infra.provision_model_files(environment="prod", fetch=self._fetcher(data, calls))
        apply.assert_called_once_with(path, "hams_com:hams_com", 0o640)  # the real run; plan mode changes nothing
        self.assertEqual(calls, [])

    def test_a_download_that_fails_the_checksum_is_not_installed_and_is_recorded(self):
        calls = []
        wrong = {"a.bin": b"WRONG"}
        with self._manifest({"a.bin": b"right"}), patch.object(infra, "apply_permissions"):
            failed = infra.provision_model_files(environment="prod", fetch=self._fetcher(wrong, calls))
        self.assertEqual(failed, [os.path.join(self.tmp, "a.bin")])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "a.bin")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "a.bin.part")))
        self.assertTrue(any(name.startswith("model_files:") for name, _ in infra.get_hook_failures()))

    def test_a_bad_download_never_replaces_an_installed_file(self):
        installed = os.path.join(self.tmp, "a.bin")
        with open(installed, "wb") as f:
            f.write(b"OLD")  # does not verify, so a refetch is attempted
        calls = []
        with self._manifest({"a.bin": b"right"}), patch.object(infra, "apply_permissions"):
            failed = infra.provision_model_files(environment="prod", fetch=self._fetcher({"a.bin": b"bad!!"}, calls))
        self.assertEqual(failed, [installed])
        with open(installed, "rb") as f:
            self.assertEqual(f.read(), b"OLD")

    def test_a_transport_error_is_recorded_not_raised(self):
        def broken(url, part_path, expected_size):
            raise OSError("network down")
        with self._manifest({"a.bin": b"x"}), patch.object(infra, "apply_permissions"):
            failed = infra.provision_model_files(environment="prod", fetch=broken)
        self.assertEqual(len(failed), 1)

    def test_plan_mode_downloads_nothing(self):
        calls = []
        with self._manifest({"a.bin": b"x"}), patch("builtins.print"), infra.planning():
            infra.provision_model_files(environment="prod", fetch=self._fetcher({"a.bin": b"x"}, calls))
        self.assertEqual(calls, [])


class EventAiEnrichmentTimerUnitTests(unittest.TestCase):
    """NIGHT_PLAN 203 (Bruce, 2026-10-04): the AI correction of scraped hamfest listings runs on a timer next to
    the automatic club crawl. Linked but never enabled until the operator opts in, never run in a test
    environment, with a kill switch, a state directory for its ledger, and the credential.touch.timer
    exception (it reaches the CLI through sudo)."""

    UNITS = ("event.ai.enrichment.service", "event.ai.enrichment.timer")

    def _spec(self, name):
        for spec in infra.MANIFEST["static_files"]:
            if os.path.basename(spec["path"]) == name:
                return spec
        self.fail(f"{name} missing from the MANIFEST")

    def test_both_units_are_external_fetch_opt_in_and_prod_only(self):
        for name in self.UNITS:
            spec = self._spec(name)
            self.assertTrue(spec.get("external_fetch"), name)
            self.assertTrue(spec.get("opt_in"), name)
            self.assertEqual(spec["environments"], ["prod"], name)
        self.assertLessEqual(set(self.UNITS), infra.opt_in_unit_names())
        self.assertLessEqual(set(self.UNITS), infra.external_fetch_unit_names())

    def test_provisioning_links_but_enables_and_starts_only_when_the_operator_names_the_unit(self):
        timer = "event.ai.enrichment.timer"
        linked = [timer, "stray.odoo.shell.detector.timer"]
        self.assertNotIn(timer, infra._activation_units_to_enable(linked, False))
        self.assertNotIn(timer, infra._activation_units_to_enable(linked, True))
        self.assertIn(timer, infra._activation_units_to_enable(linked, False, opt_in_units=(timer,)))
        self.assertNotIn(timer, infra._activation_units_to_enable(linked, True, opt_in_units=(timer,)))
        service = "event.ai.enrichment.service"
        self.assertNotIn(service, infra._smoketest_candidate_services(True, False))
        self.assertNotIn(service, infra._smoketest_candidate_services(False, False))

    def test_the_timer_never_replays_missed_runs_and_spreads_its_start(self):
        text = self._spec("event.ai.enrichment.timer")["content"]
        self.assertIn("Persistent=false", text)
        self.assertIn("RandomizedDelaySec=", text)
        self.assertIn("OnCalendar=*-*-* 00/3:40:00", text)
        self.assertNotIn("OnCalendar=hourly", text)

    def test_the_service_has_the_kill_switch_state_directory_caps_and_a_smoketest(self):
        text = self._spec("event.ai.enrichment.service")["content"]
        self.assertIn("ConditionPathExists=!/opt/hams/etc/event_ai_enrichment.disabled", text)
        self.assertIn("StateDirectory=hams-event-ai-enrichment", text)
        self.assertIn("EVENT_AI_ENRICHMENT_STATE_DIR=/var/lib/hams-event-ai-enrichment", text)
        self.assertIn("EVENT_AI_ENRICHMENT_MAX_EVENTS_PER_DAY=", text)
        self.assertIn("ExecStartPre=/usr/bin/python3 /opt/hams/daemons/event_ai_enrichment/main.py --start-test", text)
        self.assertIn("ExecStart=/usr/bin/python3 /opt/hams/daemons/event_ai_enrichment/main.py --scheduled", text)
        self.assertIn("Type=oneshot", text)
        self.assertIn("ODOO_KEY_FILE=/opt/hams/etc/keys/event_enrichment/event_ai_correction_service_internal.key", text)
        timeout = int(re.search(r"^TimeoutStartSec=(\d+)h$", text, re.M).group(1))
        self.assertGreaterEqual(timeout, 1)

    def test_the_service_has_the_agent_sudo_shape_and_no_credential_beyond_common_env(self):
        text = self._spec("event.ai.enrichment.service")["content"]
        self.assertNotRegex(text, r"(?m)^NoNewPrivileges=")  # the sudo hop to hams_event_agent needs a setuid binary
        self.assertIn("CapabilityBoundingSet=CAP_SETUID CAP_SETGID", text)
        self.assertIn(f"ReadWritePaths={infra.ACCOUNT_HOME_PARENT}/hams_event_agent\n", text)
        env_files = re.findall(r"^EnvironmentFile=-?(\S+)$", text, re.M)
        self.assertEqual(env_files, ["/opt/hams/etc/common.env"])
        self.assertNotIn("event.ai.enrichment.service", infra.SHARED_ODOO_ACCOUNT_UNITS)

    def test_the_odoo_grant_to_the_agent_wrapper_it_uses_exists(self):
        grants = [
            spec for spec in infra.MANIFEST["static_files"]
            if spec["path"] == "/etc/sudoers.d/odoo-event-agent-claude-sandbox"
        ]
        self.assertEqual(len(grants), 1)
        self.assertIn("odoo ALL=(hams_event_agent) NOPASSWD: /usr/local/sbin/run-hams-event-claude.sh", grants[0]["content"])


class CallsignParkingProvisioningTests(_TmpDirTestCase):
    """Tests [@ANCHOR: infrastructure:_provision_parking_role]

    The callsign parking page (hams_com daemons/callsign_parking): its login, grant, account, key directory, unit and firewall rule."""

    UNIT = "callsign.parking.service"

    def _unit(self):
        matches = [s for s in infra.MANIFEST["static_files"] if s["path"] == "/opt/hams/systemd/" + self.UNIT]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def _provision(self, view_exists):
        sql_path = os.path.join(self.tmp, "parking_ro.sql")
        with open(sql_path, "w", encoding="utf-8") as f:
            f.write("-- the role grants\nGRANT SELECT ON public.ham_callbook_parking_view TO parking_ro;\n")
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        self.safe_patch_object(infra, "apply_permissions")
        probe = self.safe_patch_object(
            infra.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="t\n" if view_exists else "f\n", stderr="")
        )
        env_file = os.path.join(self.tmp, "keys", "parking", "parking_db.env")
        infra._provision_parking_role(run_cmd, "hams_test", sql_path=sql_path, env_file=env_file)
        return run_cmd, probe, env_file

    def test_the_login_is_written_for_parking_ro_and_the_grant_follows_the_view(self):
        run_cmd, probe, env_file = self._provision(view_exists=True)
        with open(env_file, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("DB_USER=parking_ro\n", content)
        self.assertIn("DB_NAME=hams_test\n", content)
        self.assertRegex(content, r"DB_PASS=[A-Za-z0-9]{32}\n")
        self.assertEqual(os.stat(env_file).st_mode & 0o777, 0o600)  # apply_permissions is mocked: the file itself is never wider
        self.assertIn("CREATE ROLE", run_cmd.call_args_list[0].kwargs["input"])
        self.assertIn("GRANT SELECT ON public.ham_callbook_parking_view", run_cmd.call_args_list[-1].kwargs["input"])
        self.assertIn("ON_ERROR_STOP=1", run_cmd.call_args_list[-1].args[0])
        self.assertNotIn("parking_ro.sql", " ".join(run_cmd.call_args_list[-1].args[0]))  # piped over stdin, no path for postgres to read

    def test_no_view_yet_means_a_login_but_no_grant_and_no_failure(self):
        run_cmd, probe, env_file = self._provision(view_exists=False)
        self.assertTrue(os.path.exists(env_file))
        for c in run_cmd.call_args_list:
            self.assertNotIn("GRANT SELECT", c.kwargs.get("input", ""))

    def test_a_failure_is_logged_and_never_raised(self):
        self.safe_patch_object(infra, "_provision_cache_manager_role", side_effect=RuntimeError("psql down"))
        infra._provision_parking_role(MagicMock(), "hams_test")
        self.assertEqual([n for n, _ in infra.get_hook_failures()], ["parking_role"])

    def test_the_narrow_family_path_makes_the_login_too_and_only_for_this_family(self):
        for name in ("provision_system_accounts", "apply_production_directories", "provision_static_files"):
            self.safe_patch_object(infra, name)
        role = self.safe_patch_object(infra, "_provision_parking_role")
        with infra.planning():
            infra.provision_daemon_families(["hamsd_parking"], MagicMock(), {})
            infra.provision_daemon_families(["hamsd_parking"], MagicMock(), {"DB_NAME": "other_db"})
            infra.provision_daemon_families(["hamsd_ncvec_sync"], MagicMock(), {"DOMAIN": "example.test"})
        self.assertEqual([c.args[1] for c in role.call_args_list], ["hams_prod", "other_db"])

    def test_provisioning_runs_it_after_the_cache_manager_role(self):
        text = open(infra.__file__, encoding="utf-8").read()
        self.assertLess(text.index("_provision_cache_manager_role(run_cmd_func, db_name)\n"), text.index("_provision_parking_role(run_cmd_func, db_name)\n"))

    def test_the_unit_is_the_audited_shape_and_never_started_by_provisioning(self):
        spec = self._unit()
        self.assertEqual(spec["environments"], ["prod"])
        self.assertIn(self.UNIT, infra.opt_in_unit_names())
        self.assertNotIn(self.UNIT, infra.boot_service_unit_names())
        content = spec["content"]
        for line in ("User=hamsd_parking", "Group=hamsd_parking", "AmbientCapabilities=CAP_NET_BIND_SERVICE",
                     "CapabilityBoundingSet=CAP_NET_BIND_SERVICE", "NoNewPrivileges=true", "ProtectSystem=strict",
                     "ExecStart=/usr/bin/python3 /opt/hams/daemons/callsign_parking/main.py"):
            self.assertIn(line, content)
        self.assertNotIn("EnvironmentFile", content)
        self.assertNotIn("ReadWritePaths", content)
        self.assertEqual(infra.FAMILY_ACCOUNT_UNITS[self.UNIT]["db_login"], infra.PARKING_DB_ENV_FILE)
        # The daemon reads the path provisioning writes (the path is a constant in main.py, like cache_manager.py's).
        main = os.path.join(os.path.dirname(infra.__file__), "..", "..", "daemons", "callsign_parking", "main.py")
        if os.path.exists(main):
            with open(main, encoding="utf-8") as f:
                self.assertIn('DB_ENV_FILE = "' + infra.PARKING_DB_ENV_FILE + '"', f.read())

    def test_the_tls_front_is_its_own_account_holding_the_key_and_the_daemon_never_reads_it(self):
        """Bruce 2026-12-20: the `*.hams.com` key belongs to the TLS front alone."""
        name = "callsign.parking.tls.service"
        spec = next(s for s in infra.MANIFEST["static_files"] if s["path"] == "/opt/hams/systemd/" + name)
        self.assertEqual(spec["environments"], ["prod"])
        self.assertIn(name, infra.opt_in_unit_names())
        self.assertNotIn(name, infra.boot_service_unit_names())
        for line in ("User=hamsd_parking_tls", "Group=hamsd_parking_tls", "AmbientCapabilities=CAP_NET_BIND_SERVICE",
                     "CapabilityBoundingSet=CAP_NET_BIND_SERVICE", "NoNewPrivileges=true", "ProtectSystem=strict",
                     "ExecStart=/usr/bin/python3 /opt/hams/daemons/callsign_parking/tls_front.py"):
            self.assertIn(line, spec["content"])
        self.assertNotIn("EnvironmentFile", spec["content"])
        self.assertNotIn("ReadWritePaths", spec["content"])
        self.assertEqual(infra.FAMILY_ACCOUNT_UNITS[name]["user"], "hamsd_parking_tls")
        self.assertNotIn("db_login", infra.FAMILY_ACCOUNT_UNITS[name])
        accounts = {a["user"]: a for a in infra.MANIFEST["system_accounts"]}
        self.assertNotIn("add_to_users", accounts["hamsd_parking_tls"])
        # The parking daemon's account is not in the key directory's group.
        self.assertEqual(accounts["hamsd_parking"]["group"], "hamsd_parking")

    def test_the_key_directory_and_account_match_the_login(self):
        directory = [d for d in infra.MANIFEST["directories"] if d["path"] == os.path.dirname(infra.PARKING_DB_ENV_FILE)]
        self.assertEqual([(d["owner"], d["provision_mode"], d["environments"]) for d in directory],
                         [("odoo:hamsd_parking", "750", ["prod", "test"])])

    def test_the_grant_file_names_the_role_and_view_provisioning_assumes(self):
        # The SQL ships in hams_com daemons/callsign_parking (hams_shared has no copy); skip on a checkout without it.
        sql = os.path.join(os.path.dirname(infra.__file__), "..", "..", "daemons", "callsign_parking", "parking_ro.sql")
        if not os.path.exists(sql):
            self.skipTest("hams_shared checked out without hams_com")
        with open(sql, encoding="utf-8") as f:
            text = f.read()
        self.assertIn(infra.PARKING_DB_ROLE, text)
        self.assertIn(infra.PARKING_VIEW, text)
        self.assertEqual(os.path.basename(infra.PARKING_RO_SQL), "parking_ro.sql")


class CacheManagerUnitTests(unittest.TestCase):
    """The cache-manager.service unit in the MANIFEST.

    On hams1 global_cache_invalidation_counter was empty and no cache-manager unit
    existed, because nothing in the MANIFEST ever installed distributed_redis_cache's daemon, so no Odoo worker
    ever learned of another worker's cache invalidation. The site monitor skips a unit that is not linked on
    the host, so the missing unit raised no alarm either."""

    UNIT = "cache-manager.service"
    DAEMON = "/opt/hams/src/hams_open/distributed_redis_cache/daemons/cache_manager.py"

    def _text(self):
        matches = [
            spec["content"]
            for spec in infra.MANIFEST["static_files"]
            if spec["path"] == "/opt/hams/systemd/" + self.UNIT
        ]
        self.assertEqual(len(matches), 1, "the MANIFEST must carry exactly one cache-manager.service")
        return matches[0]

    def test_unit_is_enabled_at_boot_and_started_on_a_deploy(self):
        self.assertIn(self.UNIT, infra.boot_service_unit_names())
        self.assertIn("WantedBy=multi-user.target", self._text())
        self.assertIn("Restart=always", self._text())

    def test_unit_loads_the_redis_login_and_runs_the_deployed_module_file(self):
        text = self._text()
        # Production Redis refuses unauthenticated clients; without redis.env the daemon would try localhost, no AUTH.
        self.assertIn("EnvironmentFile=/opt/hams/etc/redis.env\n", text)
        self.assertIn("ExecStart=/usr/bin/python3 " + self.DAEMON + "\n", text)
        self.assertNotIn("/opt/odoo/addons", text)

    @staticmethod
    def _hams_open_dir():
        """The hams_open checkout this file sits in (hams_shared is its submodule); None for a standalone hams_shared."""
        here = os.path.dirname(os.path.realpath(infra.__file__))
        while here != os.path.dirname(here):
            if os.path.isdir(os.path.join(here, "distributed_redis_cache", "daemons")):
                return here
            here = os.path.dirname(here)
        return None

    def test_the_file_the_unit_runs_exists_in_hams_open(self):
        hams_open = self._hams_open_dir()
        if hams_open is None:
            self.skipTest("hams_shared checked out without hams_open")
        daemon = os.path.join(hams_open, self.DAEMON.split("/hams_open/", 1)[1])
        self.assertTrue(os.path.isfile(daemon), daemon)

    def test_unit_is_sandboxed_and_writes_nothing(self):
        text = self._text()
        for line in ("ProtectSystem=strict", "PrivateTmp=true", "PrivateDevices=true", "NoNewPrivileges=true",
                     "CapabilityBoundingSet=", "User=hamsd_cache_manager", "Group=hamsd_cache_manager"):
            self.assertIn(line + "\n", text)
        self.assertNotIn("ReadWritePaths", text)
        self.assertNotIn("SupplementaryGroups", text)

    def test_unit_is_classified(self):
        # Left the shared odoo account 2026-11-06 (daemon OS isolation): a family unit, not an external fetch.
        self.assertNotIn(self.UNIT, infra.SHARED_ODOO_ACCOUNT_UNITS)
        self.assertEqual(infra.FAMILY_ACCOUNT_UNITS[self.UNIT]["user"], "hamsd_cache_manager")
        self.assertNotIn(self.UNIT, infra.external_fetch_unit_names())

    def test_unit_carries_the_isolation_set_derived_from_the_daemon(self):
        # cache_manager.py writes no file, starts no process and reads no other process (code audit in the unit comment), so
        # it takes the full family set; it connects to PostgreSQL and Redis over loopback TCP, hence the three families.
        values = lambda d: infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, d)
        expected = {
            "ProtectProc": ["invisible"], "ProcSubset": ["pid"], "UMask": ["0027"], "ProtectHome": ["read-only"],
            "ProtectKernelTunables": ["true"], "ProtectKernelModules": ["true"], "ProtectKernelLogs": ["true"],
            "ProtectControlGroups": ["true"], "ProtectClock": ["true"], "RestrictNamespaces": ["true"],
            "RestrictRealtime": ["true"], "RestrictSUIDSGID": ["true"], "LockPersonality": ["true"],
            "SystemCallArchitectures": ["native"], "RestrictAddressFamilies": ["AF_INET", "AF_INET6", "AF_UNIX"],
            "CapabilityBoundingSet": [], "ReadWritePaths": [],
        }
        for directive, value in expected.items():
            with self.subTest(directive=directive):
                self.assertEqual(values(directive), value)
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, self.UNIT), set())
        self.assertNotIn(self.UNIT, infra.SANDBOX_BASELINE_EXEMPTIONS)

    def test_unit_loads_only_the_redis_login_and_no_odoo_key(self):
        # The Odoo key file keys/cache_manager.env was never used by the daemon; systemd would hand its ODOO_RPC_KEY to the
        # new account if the unit still loaded it.
        self.assertEqual(
            infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, "EnvironmentFile"), ["/opt/hams/etc/redis.env"]
        )
        directives = [line for line in self._text().splitlines() if line and not line.startswith("#")]
        self.assertEqual([line for line in directives if "/opt/hams/etc/keys/" in line], [])
        self.assertNotIn(self.UNIT, infra.long_running_key_holders(infra.MANIFEST))
        self.assertNotIn(self.UNIT, infra.ROTATED_KEY_RELOAD_POLICY)

    def test_account_is_a_nologin_family_account_odoo_can_hand_the_login_to(self):
        account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_cache_manager"]
        self.assertEqual(len(account), 1)
        account = account[0]
        self.assertEqual(
            {k: account[k] for k in ("group", "home", "shell", "add_to_users", "member_of", "not_member_of", "environments")},
            {"group": "hamsd_cache_manager", "home": "/nonexistent", "shell": "/usr/sbin/nologin", "add_to_users": ["odoo"],
             "member_of": ["hams_traverse"], "not_member_of": ["hams_com"], "environments": ["prod", "test"]},
        )

    def test_the_login_lives_in_the_family_key_directory_where_provisioning_writes_it(self):
        login = infra.FAMILY_ACCOUNT_UNITS[self.UNIT]["db_login"]
        self.assertEqual(login, "/opt/hams/etc/keys/cache_manager/cache_manager_db.env")
        directory = [d for d in infra.MANIFEST["directories"] if d["path"] == os.path.dirname(login)]
        self.assertEqual(len(directory), 1)
        self.assertEqual(
            (directory[0]["owner"], directory[0]["provision_mode"], directory[0]["environments"]),
            ("odoo:hamsd_cache_manager", "750", ["prod", "test"]),
        )
        defaults = dict(zip(
            infra._provision_cache_manager_role.__code__.co_varnames[2:8], infra._provision_cache_manager_role.__defaults__
        ))
        self.assertEqual(defaults["env_file"], login)
        self.assertEqual((defaults["owner"], defaults["mode"]), ("odoo:hamsd_cache_manager", 0o640))

    def test_the_daemon_reads_the_path_provisioning_writes(self):
        hams_open = self._hams_open_dir()
        if hams_open is None:
            self.skipTest("hams_shared checked out without hams_open")
        with open(os.path.join(hams_open, "distributed_redis_cache", "daemons", "cache_manager.py"), encoding="utf-8") as f:
            code = f.read()
        self.assertIn('DB_ENV_FILE = "' + infra.FAMILY_ACCOUNT_UNITS[self.UNIT]["db_login"] + '"', code)

    def test_packaging_copy_in_hams_open_matches(self):
        hams_open = self._hams_open_dir()
        if hams_open is None:
            self.skipTest("hams_shared checked out without hams_open")
        with open(os.path.join(hams_open, "distributed_redis_cache", "daemons", self.UNIT), encoding="utf-8") as f:
            packaging = "".join(line for line in f if not line.startswith("#"))
        manifest = "".join(line for line in self._text().splitlines(keepends=True) if not line.startswith("#"))
        self.assertEqual(packaging, manifest)


class ExceptionReportUnitTests(unittest.TestCase):
    """Tests [@ANCHOR: infrastructure:exception_report_dropins]

    hams_open's external daemon failure reporting (hams_helpdesk/daemon): the hams-exception-report@.service template
    and one OnFailure= drop-in per production service. Every service must be covered or excluded with a reason, so a
    new daemon cannot silently go unreported."""

    TEMPLATE = "hams-exception-report@.service"
    HELPER = "/opt/hams/src/hams_open/hams_helpdesk/daemon/exception_reporter.py"
    DROPIN = "/etc/systemd/system/{}.d/hams-exception-report.conf"

    @staticmethod
    def _entries(path):
        return [spec for spec in infra.MANIFEST["static_files"] if spec["path"] == path]

    def _text(self):
        matches = self._entries("/opt/hams/systemd/" + self.TEMPLATE)
        self.assertEqual(len(matches), 1)
        return matches[0]["content"]

    @staticmethod
    def _hams_open_dir():
        here = os.path.dirname(os.path.realpath(infra.__file__))
        while here != os.path.dirname(here):
            if os.path.isdir(os.path.join(here, "hams_helpdesk", "daemon")):
                return here
            here = os.path.dirname(here)
        return None

    @staticmethod
    def _production_services():
        return sorted(
            os.path.basename(spec["path"])
            for spec in infra.MANIFEST["static_files"]
            if os.path.dirname(spec["path"]) == "/opt/hams/systemd"
            and spec["path"].endswith(".service")
            and "prod" in spec.get("environments", [])
        )

    def test_every_production_service_is_covered_or_excluded_with_a_reason(self):
        services = self._production_services()
        self.assertGreater(len(services), 40)
        for name in services:
            covered = self._entries(self.DROPIN.format(name))
            if name in infra.EXCEPTION_REPORT_EXCLUDED_UNITS:
                self.assertEqual(covered, [], name + " is excluded and must have no drop-in")
                self.assertGreater(len(infra.EXCEPTION_REPORT_EXCLUDED_UNITS[name]), 40, name)
            else:
                self.assertEqual(len(covered), 1, name + " has no OnFailure drop-in and is not excluded")

    def test_an_exclusion_names_a_real_unit(self):
        services = set(self._production_services())
        for name in infra.EXCEPTION_REPORT_EXCLUDED_UNITS:
            self.assertIn(name, services, name + " is excluded but not in the MANIFEST: remove it")

    def test_no_drop_in_for_a_timer_path_or_unknown_unit(self):
        services = set(self._production_services())
        for spec in infra.MANIFEST["static_files"]:
            if spec["path"].endswith("/hams-exception-report.conf"):
                unit = spec["path"].split("/")[-2][: -len(".d")]
                self.assertIn(unit, services, spec["path"])
                self.assertTrue(unit.endswith(".service"), spec["path"])

    def test_the_drop_in_names_the_template_with_the_units_own_name(self):
        for spec in infra.MANIFEST["static_files"]:
            if spec["path"].endswith("/hams-exception-report.conf"):
                self.assertIn("[Unit]\nOnFailure=hams-exception-report@%n.service\n", spec["content"])
                self.assertEqual((spec["owner"], spec["mode"], spec["environments"]), ("root:root", "644", ["prod"]))

    def test_tenant_host_class_is_kept_on_the_drop_in(self):
        manifest = {"static_files": [
            {"path": "/opt/hams/systemd/x.service", "content": "", "environments": ["prod"], "host_class": "ca_signer"},
            {"path": "/opt/hams/systemd/y.service", "content": "", "environments": ["test"]},
        ]}
        entries = infra.exception_report_dropin_entries(manifest)
        self.assertEqual([e["path"] for e in entries], ["/etc/systemd/system/x.service.d/hams-exception-report.conf"])
        self.assertEqual(entries[0]["host_class"], "ca_signer")

    def test_template_allows_the_helper_to_wait_out_an_odoo_restart(self):
        """The helper retries while Odoo is down (ten minutes); a start timeout shorter than that kills the report and leaves
        a failed hams-exception-report@ instance that the systemd failed-services check then pages for."""
        match = re.search(r"^TimeoutStartSec=(\d+)$", self._text(), re.M)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(int(match.group(1)), 600 + 120)

    def test_template_reports_the_unit_name_as_written_from_the_deployed_tree(self):
        text = self._text()
        self.assertIn("ExecStart=/usr/bin/python3 " + self.HELPER + " report-unit %i\n", text)
        self.assertNotIn("%I", text.replace("%i", ""), "%I would unescape the dashes of a unit name")
        self.assertNotIn("/opt/odoo/addons", text)
        self.assertIn("EnvironmentFile=-/opt/hams/etc/common.env\n", text)
        self.assertNotIn("ODOO_KEY_FILE", text)

    def test_template_is_sandboxed_and_runs_as_its_own_account(self):
        text = self._text()
        for line in ("User=hamsd_exception_report", "Type=oneshot", "SupplementaryGroups=systemd-journal", "ProtectSystem=strict",
                     "PrivateTmp=true", "PrivateDevices=true", "NoNewPrivileges=true", "CapabilityBoundingSet="):
            self.assertIn(line + "\n", text)
        self.assertNotIn("ReadWritePaths", text)
        self.assertNotIn("OnFailure", text)
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, self.TEMPLATE), set())

    def test_template_is_classified_and_never_enabled_or_started_by_provisioning(self):
        self.assertIn(self.TEMPLATE, infra.FAMILY_ACCOUNT_UNITS)
        self.assertNotIn(self.TEMPLATE, infra.external_fetch_unit_names())
        self.assertNotIn(self.TEMPLATE, infra.boot_service_unit_names())
        self.assertNotIn(self.TEMPLATE, infra._smoketest_candidate_services())
        self.assertIn(self.TEMPLATE, infra.EXCEPTION_REPORT_EXCLUDED_UNITS)

    CRASH_DROPIN = "/etc/systemd/system/{}.d/hams-exception-report-crash.conf"

    def test_every_self_restarting_covered_service_has_the_crash_drop_in_and_no_other_does(self):
        restarting = 0
        for spec in infra.MANIFEST["static_files"]:
            path = spec["path"]
            if os.path.dirname(path) != "/opt/hams/systemd" or not path.endswith(".service"):
                continue
            if "prod" not in spec.get("environments", []):
                continue
            name = os.path.basename(path)
            has = self._entries(self.CRASH_DROPIN.format(name))
            wanted = name not in infra.EXCEPTION_REPORT_EXCLUDED_UNITS and any(
                line.startswith("Restart=") and line != "Restart=no" for line in spec["content"].splitlines()
            )
            self.assertEqual(len(has), 1 if wanted else 0, name)
            restarting += wanted
        self.assertGreater(restarting, 15)
        for name in ("dx.firehose.service", "aprs.is.sync.service", "hams-turn.service", "adif.ingress.service"):
            self.assertEqual(len(self._entries(self.CRASH_DROPIN.format(name))), 1, name)
        for name in ("fcc.uls.sync.service", "club.crawl.service", "ses.inbound.mail.ingest.service",
                     "hams-tenant@.service", "hams-site-monitor.service", self.TEMPLATE):
            self.assertEqual(self._entries(self.CRASH_DROPIN.format(name)), [], name)

    def test_crash_drop_in_reports_only_a_failed_stop_as_root_without_failing_the_daemon(self):
        content = infra.EXCEPTION_REPORT_CRASH_DROPIN_CONTENT
        lines = [line for line in content.splitlines() if not line.startswith("#")]
        self.assertEqual(lines[0], "[Service]")
        self.assertEqual(len(lines), 2)
        line = lines[1]
        # "-" keeps a failed report from failing the daemon, "+" gives a hamsd_* unit the right to start a unit.
        self.assertTrue(line.startswith("ExecStopPost=-+/bin/sh -c '"), line)
        self.assertIn('[ "$SERVICE_RESULT" = success ] || ', line)
        self.assertIn("systemctl start --no-block hams-exception-report@%n.service'", line)
        self.assertNotIn("%N", line)
        for spec in infra.MANIFEST["static_files"]:
            if spec["path"].endswith("/hams-exception-report-crash.conf"):
                self.assertEqual(spec["content"], content)
                self.assertEqual((spec["owner"], spec["mode"], spec["environments"]), ("root:root", "644", ["prod"]))

    def test_restarts_itself(self):
        self.assertTrue(infra._restarts_itself("[Service]\nRestart=always\n"))
        self.assertTrue(infra._restarts_itself("Restart=on-failure"))
        self.assertFalse(infra._restarts_itself("Restart=no"))
        self.assertFalse(infra._restarts_itself("Type=oneshot\n"))
        self.assertFalse(infra._restarts_itself(None))

    def test_crash_drop_in_keeps_the_host_class_and_skips_a_oneshot(self):
        manifest = {"static_files": [
            {"path": "/opt/hams/systemd/x.service", "content": "Restart=always\n", "environments": ["prod"],
             "host_class": "ca_signer"},
            {"path": "/opt/hams/systemd/y.service", "content": "Type=oneshot\n", "environments": ["prod"]},
        ]}
        entries = {e["path"]: e for e in infra.exception_report_dropin_entries(manifest)}
        self.assertEqual(sorted(entries), [
            "/etc/systemd/system/x.service.d/hams-exception-report-crash.conf",
            "/etc/systemd/system/x.service.d/hams-exception-report.conf",
            "/etc/systemd/system/y.service.d/hams-exception-report.conf",
        ])
        self.assertEqual(entries["/etc/systemd/system/x.service.d/hams-exception-report-crash.conf"]["host_class"],
                         "ca_signer")

    def test_template_start_limit_bounds_a_crash_loop(self):
        text = self._text()
        self.assertIn("StartLimitIntervalSec=300\n", text)
        self.assertIn("StartLimitBurst=5\n", text)

    def test_packaging_copies_in_hams_open_match(self):
        hams_open = self._hams_open_dir()
        if hams_open is None:
            self.skipTest("hams_shared checked out without hams_open")

        def body(text):
            return "".join(line for line in text.splitlines(keepends=True) if not line.lstrip().startswith("#"))

        daemon = os.path.join(hams_open, "hams_helpdesk", "daemon")
        with open(os.path.join(daemon, self.TEMPLATE), encoding="utf-8") as f:
            self.assertEqual(body(f.read()), body(self._text()))
        with open(os.path.join(daemon, "hams-exception-report.conf"), encoding="utf-8") as f:
            self.assertEqual(body(f.read()), body(infra.EXCEPTION_REPORT_DROPIN_CONTENT))
        with open(os.path.join(daemon, "hams-exception-report-crash.conf"), encoding="utf-8") as f:
            self.assertEqual(body(f.read()), body(infra.EXCEPTION_REPORT_CRASH_DROPIN_CONTENT))
        self.assertTrue(os.path.isfile(os.path.join(daemon, "exception_reporter.py")))


class PagerLogAnalyzerUnitTests(_SafePatchTestCase):
    """Tests [@ANCHOR: infrastructure:boot_service_unit_names]

    The pager-log-analyzer.service unit in the MANIFEST (2026-11-07, Bruce approved paging on the PANIC and CRITICAL log
    patterns). The analyzer chroots to /var/log and drops to nobody:adm by itself, so the unit is the one pager unit that
    runs as root, with only the capabilities that sequence uses."""

    UNIT = "pager-log-analyzer.service"
    DAEMON = "/opt/hams/src/hams_open/pager_duty/daemon/pager_log_analyzer.py"

    def _text(self):
        matches = [
            spec["content"]
            for spec in infra.MANIFEST["static_files"]
            if spec["path"] == "/opt/hams/systemd/" + self.UNIT
        ]
        self.assertEqual(len(matches), 1, "the MANIFEST must carry exactly one pager-log-analyzer.service")
        return matches[0]

    def test_unit_is_enabled_at_boot_and_runs_the_deployed_module_file(self):
        self.assertIn(self.UNIT, infra.boot_service_unit_names())
        text = self._text()
        self.assertIn("ExecStart=/usr/bin/python3 " + self.DAEMON + "\n", text)
        self.assertIn("Restart=always", text)
        self.assertNotIn("/opt/odoo/addons", text)
        self.assertNotIn("/etc/pager_daemons.env", text)

    def test_the_odoo_log_directory_is_group_adm_so_the_analyzer_can_enter_it(self):
        # Tests [@ANCHOR: infrastructure:var_log_odoo_directory]
        entries = [d for d in infra.MANIFEST["directories"] if d["path"] == "/var/log/odoo"]
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]["owner"], entries[0]["provision_mode"]), ("odoo:adm", "750"))
        self.assertIn("prod", entries[0]["environments"])

    def test_unit_loads_the_redis_login_only_and_names_the_monitors_config_file(self):
        files = re.findall(r"^EnvironmentFile=(\S+)$", self._text(), re.M)
        self.assertEqual(files, ["/opt/hams/etc/redis.env"])
        self.assertIn("Environment=PAGER_CONFIG_PATH=/opt/hams/spool/pager_duty/pager_config.json\n", self._text())

    def test_unit_has_the_monitors_sandbox_and_only_the_capabilities_of_its_own_isolation_sequence(self):
        text = self._text()
        for line in ("ProtectSystem=strict", "ProtectHome=read-only", "PrivateTmp=true", "PrivateDevices=true",
                     "NoNewPrivileges=true", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX"):
            self.assertIn(line + "\n", text)
        # Root by default, never an explicit User=root: with NoNewPrivileges that drops CAP_SETUID from the
        # effective set and the daemon's own drop to nobody:adm fails (hams1, 2026-11-07).
        self.assertNotRegex(text, r"(?m)^User=")
        self.assertNotIn("ReadWritePaths", text)
        caps = re.search(r"^CapabilityBoundingSet=(.*)$", text, re.M).group(1).split()
        self.assertEqual(sorted(caps), ["CAP_DAC_READ_SEARCH", "CAP_SETGID", "CAP_SETPCAP", "CAP_SETUID", "CAP_SYS_CHROOT"])
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, self.UNIT), set())

    def test_the_sample_unit_in_hams_open_carries_the_same_sandbox_and_capability_set(self):
        # The sample unit next to the daemon (copied by pager_duty/DEPLOYMENT.md on stock Odoo hosts) was root with no
        # sandbox at all; it now carries the MANIFEST unit's sandbox directives and capability set.
        here = os.path.dirname(os.path.realpath(infra.__file__))
        sample = None
        while here != os.path.dirname(here):
            candidate = os.path.join(here, "pager_duty", "daemon", "pager-log-analyzer.service")
            if os.path.isfile(candidate):
                sample = candidate
                break
            here = os.path.dirname(here)
        if sample is None:  # a hams_shared-only checkout has no hams_open above it
            self.skipTest("no hams_open checkout above this hams_shared")
        with open(sample, encoding="utf-8") as f:
            text = f.read()
        for line in ("ProtectSystem=strict", "ProtectHome=read-only", "PrivateTmp=true", "PrivateDevices=true",
                     "ProtectKernelTunables=true", "ProtectKernelModules=true", "ProtectControlGroups=true",
                     "NoNewPrivileges=true", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX"):
            self.assertIn(line + "\n", text)
        self.assertNotRegex(text, r"(?m)^User=")
        self.assertNotIn("ReadWritePaths", text)
        caps = re.search(r"^CapabilityBoundingSet=(.*)$", text, re.M).group(1).split()
        self.assertEqual(sorted(caps), ["CAP_DAC_READ_SEARCH", "CAP_SETGID", "CAP_SETPCAP", "CAP_SETUID", "CAP_SYS_CHROOT"])

    def test_unit_is_prod_only_local_only_and_not_a_shared_odoo_unit(self):
        spec = [s for s in infra.MANIFEST["static_files"] if s["path"] == "/opt/hams/systemd/" + self.UNIT][0]
        self.assertEqual(spec["environments"], ["prod"])
        self.assertNotIn(self.UNIT, infra.external_fetch_unit_names())
        self.assertNotIn(self.UNIT, infra.SHARED_ODOO_ACCOUNT_UNITS)

    def test_the_file_the_unit_runs_exists_in_hams_open(self):
        here = os.path.dirname(os.path.realpath(infra.__file__))
        found = False
        while here != os.path.dirname(here):
            if os.path.isfile(os.path.join(here, "pager_duty", "daemon", "pager_log_analyzer.py")):
                found = True
                break
            here = os.path.dirname(here)
        if not found:  # a hams_shared-only checkout has no hams_open above it
            self.skipTest("no hams_open checkout above this hams_shared")


class PagerOsMonitorUnitTests(_SafePatchTestCase):
    """Tests [@ANCHOR: infrastructure:_provision_pager_monitor_role]

    The pager-os-monitor.service unit in the MANIFEST. On hams1, pager_duty's generalized monitor was
    never installed (the sample unit points at /opt/odoo/addons and /etc/pager_daemons.env), so its 24 check rows all said
    "passing" while none had ever run."""

    UNIT = "pager-os-monitor.service"
    DAEMON = "/opt/hams/src/hams_open/pager_duty/daemon/generalized_monitor.py"

    def _text(self):
        matches = [
            spec["content"]
            for spec in infra.MANIFEST["static_files"]
            if spec["path"] == "/opt/hams/systemd/" + self.UNIT
        ]
        self.assertEqual(len(matches), 1, "the MANIFEST must carry exactly one pager-os-monitor.service")
        return matches[0]

    def test_unit_is_enabled_at_boot_and_runs_the_deployed_module_file(self):
        self.assertIn(self.UNIT, infra.boot_service_unit_names())
        text = self._text()
        self.assertIn("ExecStart=/usr/bin/python3 " + self.DAEMON + "\n", text)
        self.assertIn("Restart=always", text)
        self.assertNotIn("/opt/odoo/addons", text)
        self.assertNotIn("/etc/pager_daemons.env", text)

    def test_unit_loads_the_redis_login_the_odoo_key_the_database_login_and_the_smtp_fallback_only(self):
        files = re.findall(r"^EnvironmentFile=(\S+)$", self._text(), re.M)  # includes the "-" prefix
        self.assertEqual(
            files,
            [
                "/opt/hams/etc/redis.env",
                "-/opt/hams/etc/rabbitmq.env",
                "/opt/hams/etc/keys/pager_monitor/pager_duty.env",
                "/opt/hams/etc/keys/pager_monitor/pager_monitor_db.env",
                "/opt/hams/etc/site_monitor.env",
            ],
        )
        # odoo.env and core.env carry the administrator password, the Cloudflare tokens and the Gemini key.
        for secret_file in ("odoo.env", "core.env", "db.env", "db_app.env"):
            self.assertNotIn("/opt/hams/etc/" + secret_file, self._text())

    def test_unit_loads_the_rabbitmq_login_the_amqp_check_reads_by_name(self):
        # hams_open PR #790: the RabbitMQ check logs in with RMQ_USER / RMQ_PASS from the environment (RMQ_VHOST optional,
        # default "/"), with no guest fallback. Without rabbitmq.env the check fails "no credentials" and pages.
        self.assertIn("EnvironmentFile=-/opt/hams/etc/rabbitmq.env\n", self._text())
        self.assertLessEqual({"RMQ_USER", "RMQ_PASS"}, set(infra.MANIFEST["env_groups"]["rabbitmq.env"]))
        # systemd reads EnvironmentFile as root, so the file stays root-only: the account holds no group access to it
        self.assertIn("rabbitmq.env", infra.FAMILY_ACCOUNT_UNITS[self.UNIT]["environment_files"])

    def test_unit_names_its_config_file_explicitly_in_a_directory_odoo_writes_and_the_account_reads(self):
        text = self._text()
        self.assertIn("Environment=PAGER_CONFIG_PATH=/opt/hams/spool/pager_duty/pager_config.json\n", text)
        directory = [d for d in infra.MANIFEST["directories"] if d["path"] == "/opt/hams/spool/pager_duty"]
        self.assertEqual(len(directory), 1)
        self.assertEqual(directory[0]["owner"], "odoo:hamsd_pager_monitor")
        self.assertEqual(directory[0]["provision_mode"], "750")

    def test_unit_is_sandboxed_and_writes_nothing(self):
        text = self._text()
        for line in ("ProtectSystem=strict", "PrivateTmp=true", "PrivateDevices=true", "NoNewPrivileges=true",
                     "CapabilityBoundingSet=", "User=hamsd_pager_monitor"):
            self.assertIn(line + "\n", text)
        self.assertNotIn("ReadWritePaths", text)
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, self.UNIT), set())

    def test_unit_is_prod_only_external_fetch_and_a_family_account_unit(self):
        spec = [s for s in infra.MANIFEST["static_files"] if s["path"] == "/opt/hams/systemd/" + self.UNIT][0]
        self.assertEqual(spec["environments"], ["prod"])
        self.assertIn(self.UNIT, infra.external_fetch_unit_names())
        self.assertIn(self.UNIT, infra.FAMILY_ACCOUNT_UNITS)

    def test_the_file_the_unit_runs_exists_in_hams_open(self):
        here = os.path.dirname(os.path.realpath(infra.__file__))
        root = None
        while here != os.path.dirname(here):
            if os.path.isdir(os.path.join(here, "pager_duty", "daemon")):
                root = here
                break
            here = os.path.dirname(here)
        if root is None:
            self.skipTest("hams_shared checked out without hams_open")
        self.assertTrue(os.path.isfile(os.path.join(root, "pager_duty", "daemon", "generalized_monitor.py")))

    def test_the_database_login_is_its_own_connect_only_role(self):
        run_cmd = MagicMock()
        self.safe_patch_object(infra, "_role_exists", return_value=False)
        self.safe_patch_object(infra, "apply_permissions")
        written = {}
        self.safe_patch_object(infra, "_file_state", side_effect=lambda path, content: written.update(p=path, c=content) or "unchanged")
        infra._provision_pager_monitor_role(run_cmd, "hams_test")
        role_call, grant_call = run_cmd.call_args_list[0], run_cmd.call_args_list[1]
        self.assertIn("role_name=pager_monitor_ro", role_call.args[0])
        self.assertIn("CREATE ROLE", role_call.kwargs["input"])
        self.assertIn("GRANT CONNECT ON DATABASE", grant_call.kwargs["input"])
        self.assertEqual(written["p"], "/opt/hams/etc/keys/pager_monitor/pager_monitor_db.env")
        self.assertIn("pager_duty's PostgreSQL ping check", written["c"])
        self.assertIn("DB_USER=pager_monitor_ro\n", written["c"])


if __name__ == "__main__":
    unittest.main()


class EtcHostsTemplateTests(_SafePatchTestCase):
    """The /etc/hosts template must keep the machine's own name resolvable (2026-10-03)."""

    def _hosts_entry(self):
        entries = [e for e in infra.MANIFEST["static_files"] if e.get("path") == "/etc/hosts"]
        self.assertEqual(len(entries), 1)
        return entries[0]

    def test_template_has_a_hostname_line(self):
        self.assertIn("127.0.1.1 {LOCAL_HOSTNAME}", self._hosts_entry()["content"])

    def test_local_hostname_is_filled_from_the_machine(self):
        self.safe_patch("infrastructure.socket.gethostname", return_value="testbox")
        env_vars = {}
        infra._ensure_local_hostname(self._hosts_entry()["content"], env_vars)
        rendered = infra.format_env(self._hosts_entry()["content"], env_vars)
        self.assertIn("127.0.1.1 testbox\n", rendered)

    def test_entries_without_the_placeholder_are_untouched(self):
        env_vars = {}
        infra._ensure_local_hostname("no placeholder here", env_vars)
        self.assertEqual(env_vars, {})


class FirewallRulesProvisioningTests(_TmpDirTestCase):
    """MANIFEST["firewall_rules"]: stun.hams.com's UDP 3478 on production only, added only to an
    active ufw, only when missing, never on a test host. subprocess.run (`ufw status`) is mocked."""

    ACTIVE = "Status: active\n\nTo   Action   From\n--   ------   ----\n51820/udp   ALLOW   Anywhere\n"
    WITH_STUN = ACTIVE + "3478/udp   ALLOW   Anywhere\n3478/udp (v6)   ALLOW   Anywhere (v6)\n80/tcp   ALLOW   Anywhere\n80/tcp (v6)   ALLOW   Anywhere (v6)\n"

    def _ufw(self, status_text, installed=True):
        self.safe_patch("infrastructure.shutil.which", return_value="/usr/sbin/ufw" if installed else None)
        return self.safe_patch(
            "infrastructure.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout=status_text, stderr=""),
        )

    def test_the_manifest_opens_only_stun_udp_and_parking_http_and_only_on_production(self):
        # Tests [@ANCHOR: infrastructure:provision_firewall_rules]
        rules = infra.MANIFEST["firewall_rules"]
        self.assertEqual([r["args"] for r in rules], [["allow", "3478/udp"], ["allow", "80/tcp"]])
        self.assertEqual([r["environments"] for r in rules], [["prod"], ["prod"]])

    def test_adds_the_rule_to_an_active_ufw_that_lacks_it(self):
        # Tests [@ANCHOR: infrastructure:provision_firewall_rules]
        self._ufw(self.ACTIVE)
        run = MagicMock()
        infra.provision_firewall_rules(run, environment="prod")
        self.assertEqual(
            run.call_args_list,
            [
                call(["ufw", "allow", "3478/udp", "comment", "stun.hams.com (hams_relay_bridge STUN responder)"]),
                call(["ufw", "allow", "80/tcp", "comment", "callsign parking page (daemons/callsign_parking), HTTP only"]),
            ],
        )

    def test_a_rule_already_present_is_left_alone(self):
        # Tests [@ANCHOR: infrastructure:provision_firewall_rules]
        self._ufw(self.WITH_STUN)
        run = MagicMock()
        infra.provision_firewall_rules(run, environment="prod")
        run.assert_not_called()

    def test_a_test_host_never_gets_a_public_port(self):
        # Tests [@ANCHOR: infrastructure:provision_firewall_rules]
        probe = self._ufw(self.ACTIVE)
        run = MagicMock()
        infra.provision_firewall_rules(run, environment="test")
        run.assert_not_called()
        probe.assert_not_called()

    def test_no_ufw_or_an_inactive_one_is_not_touched(self):
        # Tests [@ANCHOR: infrastructure:provision_firewall_rules]
        run = MagicMock()
        self._ufw("", installed=False)
        infra.provision_firewall_rules(run, environment="prod")
        self._ufw("Status: inactive\n")
        infra.provision_firewall_rules(run, environment="prod")
        run.assert_not_called()

    def test_plan_mode_reports_the_rule_and_runs_nothing(self):
        # Tests [@ANCHOR: infrastructure:provision_firewall_rules]
        self._ufw(self.ACTIVE)
        run = MagicMock()
        with infra.planning() as plan:
            infra.provision_firewall_rules(run, environment="prod")
        run.assert_not_called()
        self.assertEqual([k for k, _ in plan.actions], ["firewall", "firewall"])
        self.assertIn("3478/udp", plan.actions[0][1])
        self.assertIn("80/tcp", plan.actions[1][1])

    def test_a_failing_ufw_is_a_hook_failure_not_a_crash(self):
        # Tests [@ANCHOR: infrastructure:provision_firewall_rules]
        self._ufw(self.ACTIVE)
        run = MagicMock(side_effect=subprocess.CalledProcessError(1, ["ufw"]))
        infra.provision_firewall_rules(run, environment="prod")
        self.assertEqual({n for n, _ in infra.get_hook_failures()}, {"firewall_rules"})

    def test_production_gets_a_stun_bind_default_and_a_test_host_does_not(self):
        # Tests [@ANCHOR: infrastructure:provision_firewall_rules]
        prod = {"DOMAIN": "hams.com"}
        infra.load_and_prompt_env(prod, is_test=False)
        self.assertEqual(prod["BRIDGE_STUN_BIND"], "[::]:3478")
        test = {}
        infra.load_and_prompt_env(test, is_test=True)
        self.assertNotIn("BRIDGE_STUN_BIND", test)
        # An operator's value, including an empty one that switches the responder off, is kept.
        for value in ("0.0.0.0:3478", ""):
            custom = {"DOMAIN": "hams.com", "BRIDGE_STUN_BIND": value}
            infra.load_and_prompt_env(custom, is_test=False)
            self.assertEqual(custom["BRIDGE_STUN_BIND"], value)

    def test_the_bind_default_is_written_to_bridge_env(self):
        self.assertIn("BRIDGE_STUN_BIND", infra.MANIFEST["env_groups"]["bridge.env"])


class ShackConsoleUnitTests(unittest.TestCase):
    """The shack console's unit as provisioned (hams_com daemons/shack_console/packaging/shack-console.service is identical)."""

    def _unit(self):
        entry = next(i for i in infra.MANIFEST["static_files"] if i.get("path") == "/opt/hams/systemd/shack-console.service")
        return entry["content"]

    def test_the_dynamic_user_can_reach_the_binary_under_opt_hams(self):
        # hams1's /opt/hams is mode 750 with an execute-only ACL for hams_traverse; DynamicUser cannot exec without it.
        self.assertIn("\nSupplementaryGroups=hams_traverse\n", self._unit())

    def test_it_stays_loopback_only_and_dynamic(self):
        unit = self._unit()
        for line in ("DynamicUser=yes", "IPAddressDeny=any", "IPAddressAllow=localhost"):
            self.assertIn(line, unit)


class AuthGatewayDirectoriesTests(unittest.TestCase):
    """The auth.hams.com gateway (hams_com daemons/hams_auth_gateway) reads its pinned trust anchors from one
    directory per anchor under /etc/hams/auth/anchors. Its config pins files in `arrl_lotw` (licence verification
    only) and `hams_member` (sign-in); a directory missing here makes install_config.py (hams_com) fail at release
    time, so both are ratcheted."""

    ANCHOR_DIRECTORIES = (
        "/etc/hams/auth/anchors/arrl_lotw",
        "/etc/hams/auth/anchors/hams_member",
    )

    def _directories(self):
        return {d["path"]: d for d in infra.MANIFEST["directories"]}

    def test_the_configuration_and_both_anchor_directories_exist(self):
        directories = self._directories()
        for path in ("/etc/hams/auth",) + self.ANCHOR_DIRECTORIES:
            self.assertIn(path, directories)

    def test_they_are_production_only_group_hams_auth_and_never_mounted_elsewhere(self):
        directories = self._directories()
        for path in ("/etc/hams/auth",) + self.ANCHOR_DIRECTORIES:
            spec = directories[path]
            self.assertEqual(spec["owner"], "root:hams-auth", path)
            self.assertEqual(spec["provision_mode"], "750", path)
            self.assertEqual(spec["environments"], ["prod"], path)
            self.assertNotIn("runtime_mount", spec, path)

    def test_the_account_and_unit_are_still_provisioned(self):
        users = {u["user"]: u for u in infra.MANIFEST["system_accounts"]}
        self.assertIn("hams-auth", users)
        self.assertEqual(users["hams-auth"]["shell"], "/usr/sbin/nologin")
        self.assertEqual(users["hams-auth"]["environments"], ["prod"])
        paths = {f["path"] for f in infra.MANIFEST["static_files"]}
        self.assertIn("/opt/hams/systemd/hams-auth-gateway.service", paths)

    def test_the_account_can_reach_its_binary_under_opt_hams_but_is_not_in_hams_com(self):
        # /opt/hams is 0750 hams_com with an execute-only ACL for hams_traverse; the unit's ExecStart is under it.
        accounts = infra.MANIFEST["system_accounts"]
        names = [a["user"] for a in accounts]
        account = accounts[names.index("hams-auth")]
        self.assertEqual(account["member_of"], ["hams_traverse"])
        self.assertEqual(account["not_member_of"], ["hams_com"])
        self.assertLess(names.index("hams_traverse"), names.index("hams-auth"))
        unit = next(f for f in infra.MANIFEST["static_files"] if f["path"].endswith("/hams-auth-gateway.service"))
        self.assertIn("ExecStart=/opt/hams/daemons/", unit["content"])
        dirs = {d["path"]: d for d in infra.MANIFEST["directories"]}
        self.assertEqual(dirs["/opt/hams"]["acl"], ["g:hams_traverse:--x"])


class TurnOwnAddressTests(unittest.TestCase):
    """turn.hams.com (coturn) has a public IPv4 address of its own on the production host, so it holds 443/udp and 443/tcp (TLS only)
    there, while the auth.hams.com gateway binds 443/tcp on the primary address: nothing is shared and no router sits in front of
    either. This pins the provisioned pieces: who may bind a privileged port, that no router account, directory or unit remains, and
    that nothing here starts by itself."""

    def _static(self, path):
        return next(f for f in infra.MANIFEST["static_files"] if f["path"] == path)

    def _unit(self, name):
        return self._static(f"/opt/hams/systemd/{name}")["content"]

    def _directive(self, name, key):
        return [line.split("=", 1)[1] for line in self._unit(name).splitlines() if line.startswith(key + "=")]

    def test_there_is_no_tls_router_and_one_coturn_unit(self):
        paths = {f["path"] for f in infra.MANIFEST["static_files"]}
        self.assertIn("/opt/hams/systemd/hams-turn.service", paths)
        for gone in ("/opt/hams/systemd/hams-mux.service", "/opt/hams/systemd/hams-turn-udp.service", "/etc/hams/mux/haproxy.cfg"):
            self.assertNotIn(gone, paths, gone)
        self.assertNotIn("hams-mux", {a["user"] for a in infra.MANIFEST["system_accounts"]})
        self.assertNotIn("/etc/hams/mux", {d["path"] for d in infra.MANIFEST["directories"]})

    def test_the_turn_unit_is_opt_in_production_only_and_never_enabled_by_provisioning(self):
        name = "hams-turn.service"
        self.assertIn(name, infra.opt_in_unit_names())
        self.assertNotIn(name, infra.boot_service_unit_names(), "an opt-in unit is never enabled at boot by provisioning")
        self.assertEqual(self._static(f"/opt/hams/systemd/{name}")["environments"], ["prod"])
        self.assertNotIn(name, infra.external_fetch_unit_names())

    def test_only_the_turn_unit_binds_port_443_and_only_through_the_one_capability(self):
        name = "hams-turn.service"
        self.assertEqual(self._directive(name, "AmbientCapabilities"), ["CAP_NET_BIND_SERVICE"])
        self.assertEqual(self._directive(name, "CapabilityBoundingSet"), ["CAP_NET_BIND_SERVICE"])

    def test_the_turn_unit_runs_as_its_own_account_with_no_new_privileges_and_a_read_only_configuration(self):
        name = "hams-turn.service"
        self.assertEqual(self._directive(name, "User"), ["hams-turn"])
        self.assertEqual(self._directive(name, "Group"), ["hams-turn"])
        self.assertEqual(self._directive(name, "NoNewPrivileges"), ["yes"])
        self.assertEqual(self._directive(name, "ProtectSystem"), ["strict"])
        self.assertEqual(self._directive(name, "ReadOnlyPaths"), ["/etc/hams/turn"])

    def test_the_turn_unit_reads_one_file_waits_for_the_certificate_and_reloads_it_with_a_signal(self):
        unit = self._unit("hams-turn.service")
        self.assertIn("-c /etc/hams/turn/turnserver.conf ", unit)
        self.assertIn("ConditionPathExists=/etc/hams/turn/turn.crt", unit)
        self.assertIn("ExecReload=/bin/kill -USR2 $MAINPID", unit, "a renewed certificate is picked up without a restart")
        # coturn retries a bind to an address that is not there yet or is held by itself (tested, hams_com TURN_GO_LIVE.md section 6); the policy covers a crash.
        self.assertEqual(self._directive("hams-turn.service", "Restart"), ["always"])
        self.assertEqual(self._directive("hams-turn.service", "RestartSec"), ["5"])

    def test_the_gateway_unit_restarts_itself_because_it_binds_its_own_address_by_name(self):
        # hams_auth_gateway listens on the host's primary address, which the DHCP client configures: if it is not there yet at boot the bind
        # fails and the daemon EXITS (status 1, tested), and only a restart policy brings the login back.
        self.assertEqual(self._directive("hams-auth-gateway.service", "Restart"), ["always"])
        self.assertEqual(self._directive("hams-auth-gateway.service", "RestartSec"), ["5"])


class MemberCertUnitTests(unittest.TestCase):
    """The one-click member certificate daemon (hams_com daemons/member_cert, docs/proposals/MEMBER_CERTIFICATES.md)."""

    def _unit(self):
        for spec in infra.MANIFEST["static_files"]:
            if spec["path"] == "/opt/hams/systemd/member.cert.service":
                return spec
        self.fail("member.cert.service is not in the MANIFEST")

    def test_unit_is_external_fetch_and_opt_in_on_production_only(self):
        spec = self._unit()
        self.assertTrue(spec.get("external_fetch"))
        self.assertTrue(spec.get("opt_in"))
        self.assertEqual(spec["environments"], ["prod"])
        self.assertIn("member.cert.service", infra.external_fetch_unit_names())
        self.assertIn("member.cert.service", infra.opt_in_unit_names())

    def test_unit_runs_as_the_dns_sync_account_with_its_odoo_key_and_writes_only_the_redirect_directory(self):
        content = self._unit()["content"]
        self.assertIn("User=hamsd_dns_sync", content)
        self.assertIn('Environment="ODOO_KEY_FILE=/opt/hams/etc/keys/dns_sync/dns_api_service_internal.key"', content)
        self.assertIn("ExecStart=/usr/bin/python3 /opt/hams/daemons/member_cert/main.py", content)
        self.assertIn("ProtectSystem=strict", content)
        # A redirect order's certificate is written under MEMBER_CERT_REDIRECT_DIR (main.py install_redirect_cert); with the variable unset
        # every redirect order fails. StateDirectory makes the directory and is the unit's one writable path (ProtectSystem=strict).
        self.assertIn('Environment="MEMBER_CERT_REDIRECT_DIR=/var/lib/hams-redirect-certs"', content)
        self.assertIn("StateDirectory=hams-redirect-certs", content)
        self.assertIn("StateDirectoryMode=0700", content)
        self.assertNotIn("ReadWritePaths", content)
        self.assertEqual(infra.ROTATED_KEY_RELOAD_POLICY["member.cert.service"][0], "hams_config")


class AuthCertRenewUnitTests(unittest.TestCase):
    """The auth.hams.com certificate renewal unit pair (hams_com daemons/auth_cert_renew)."""

    def _unit(self, name):
        for spec in infra.MANIFEST["static_files"]:
            if spec["path"] == f"/opt/hams/systemd/{name}":
                return spec
        self.fail(f"{name} is not in the MANIFEST")

    def test_both_units_are_external_fetch_and_opt_in(self):
        # It talks to Let's Encrypt, so no test host may ever enable it; and it must not be enabled by a
        # production provisioning run before the delegation, the CNAME and the first issuance exist.
        for name in ("hams-auth-cert-renew.service", "hams-auth-cert-renew.timer"):
            spec = self._unit(name)
            self.assertTrue(spec.get("external_fetch"), name)
            self.assertTrue(spec.get("opt_in"), name)
            self.assertEqual(spec["environments"], ["prod"], name)
            self.assertIn(name, infra.external_fetch_unit_names())
            self.assertIn(name, infra.opt_in_unit_names())

    def test_service_is_inert_until_issued_and_runs_the_renew_subcommand(self):
        content = self._unit("hams-auth-cert-renew.service")["content"]
        self.assertIn("ConditionPathExists=/var/lib/hams-acme/config/renewal/auth-hams-com.conf", content)
        self.assertIn("ConditionPathExists=/usr/local/sbin/hams-install-auth-cert", content)
        self.assertIn("ExecStart=/usr/bin/python3 /opt/hams/daemons/auth_cert_renew/main.py renew", content)
        self.assertIn("Type=oneshot", content)

    def test_service_is_sandboxed_with_a_narrow_write_set_and_no_third_party_credential(self):
        content = self._unit("hams-auth-cert-renew.service")["content"]
        for line in ("ProtectSystem=strict", "NoNewPrivileges=true", "PrivateTmp=true", "ProtectHome=true",
                     "StateDirectory=hams-acme", "StateDirectoryMode=0700", "ReadWritePaths=/etc/hams/auth",
                     "CapabilityBoundingSet=CAP_CHOWN CAP_DAC_OVERRIDE CAP_FOWNER",
                     "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX"):
            self.assertIn(line, content)
        self.assertEqual(re.findall(r"^ReadWritePaths=(.*)$", content, re.M), ["/etc/hams/auth"])
        # The PowerDNS key is read by the hook from its root-only file; the unit carries no credential file.
        self.assertNotIn("EnvironmentFile", content)
        self.assertNotIn("cloudflare", content.lower())

    def test_timer_runs_twice_a_day_and_is_persistent(self):
        content = self._unit("hams-auth-cert-renew.timer")["content"]
        self.assertIn("OnCalendar=*-*-* 04,16:23:00", content)
        self.assertIn("Persistent=true", content)
        self.assertIn("WantedBy=timers.target", content)


class TurnServerManifestTests(unittest.TestCase):
    """turn.hams.com (hams_com daemons/hams_turn): the members-only TURN server on hams1 and its certificate renewal."""

    def _unit(self, name):
        for spec in infra.MANIFEST["static_files"]:
            if spec["path"] == f"/opt/hams/systemd/{name}":
                return spec
        self.fail(f"{name} is not in the MANIFEST")

    def test_the_server_is_prod_only_opt_in_and_never_enabled_or_started_by_provisioning(self):
        spec = self._unit("hams-turn.service")
        self.assertEqual(spec["environments"], ["prod"])
        self.assertTrue(spec.get("opt_in"))
        self.assertIn("hams-turn.service", infra.opt_in_unit_names())
        self.assertNotIn("hams-turn.service", infra.boot_service_unit_names())
        self.assertNotIn("hams-turn.service", infra._smoketest_candidate_services(True, False))
        # coturn fetches nothing from a third party, so it is classified local (AUDITED_LOCAL_ONLY_UNITS), not external_fetch.
        self.assertNotIn("hams-turn.service", infra.external_fetch_unit_names())

    def test_the_server_is_one_process_on_its_own_address_with_only_the_bind_capability(self):
        unit = self._unit("hams-turn.service")["content"]
        self.assertIn("User=hams-turn", unit)
        self.assertIn("ReadOnlyPaths=/etc/hams/turn", unit)
        self.assertIn("AmbientCapabilities=CAP_NET_BIND_SERVICE", unit)
        self.assertIn("CapabilityBoundingSet=CAP_NET_BIND_SERVICE", unit)
        self.assertIn("ExecReload=/bin/kill -USR2 $MAINPID", unit)
        self.assertIn("ExecStart=/usr/bin/turnserver -c /etc/hams/turn/turnserver.conf", unit)
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, "hams-turn.service"), set())
        accounts = {a["user"]: a for a in infra.MANIFEST["system_accounts"]}
        self.assertEqual(accounts["hams-turn"]["shell"], "/usr/sbin/nologin")
        self.assertEqual(accounts["hams-turn"]["environments"], ["prod"])
        self.assertNotIn("member_of", accounts["hams-turn"])
        directory = {d["path"]: d for d in infra.MANIFEST["directories"]}["/etc/hams/turn"]
        self.assertEqual((directory["owner"], directory["provision_mode"], directory["environments"]), ("root:hams-turn", "750", ["prod"]))
        self.assertNotIn("runtime_mount", directory)

    def test_the_provisioning_has_no_firewall_rule_for_it(self):
        # The ports are opened by the reviewed install step only (TURN_GO_LIVE.md), never by a provisioning run that
        # would open them before the service exists. MANIFEST["firewall_rules"] is applied on every production run.
        for rule in infra.MANIFEST["firewall_rules"]:
            self.assertNotIn("443", " ".join(rule["args"]), rule)

    def test_the_certificate_units_are_external_fetch_opt_in_and_use_the_turn_profile(self):
        for name in ("hams-turn-cert-renew.service", "hams-turn-cert-renew.timer"):
            spec = self._unit(name)
            self.assertTrue(spec.get("external_fetch"), name)
            self.assertTrue(spec.get("opt_in"), name)
            self.assertEqual(spec["environments"], ["prod"], name)
            self.assertIn(name, infra.external_fetch_unit_names())
        content = self._unit("hams-turn-cert-renew.service")["content"]
        self.assertIn("ExecStart=/usr/bin/python3 /opt/hams/daemons/auth_cert_renew/main.py renew --profile turn", content)
        self.assertIn("ConditionPathExists=/var/lib/hams-acme/config/renewal/turn-hams-com.conf", content)
        self.assertIn("ConditionPathExists=/usr/local/sbin/hams-install-turn-cert", content)
        self.assertEqual(re.findall(r"^ReadWritePaths=(.*)$", content, re.M), ["/etc/hams/turn"])
        self.assertNotIn("EnvironmentFile", content)
        auth = self._unit("hams-auth-cert-renew.timer")["content"]
        turn = self._unit("hams-turn-cert-renew.timer")["content"]
        self.assertNotEqual(re.search(r"OnCalendar=(.*)", auth).group(1), re.search(r"OnCalendar=(.*)", turn).group(1),
                            "the two renewals must not run at the same minute (certbot's lock)")


class ParkingCertificateUnitsTests(_TmpDirTestCase):
    """The `*.hams.com` certificate of the callsign parking page's HTTPS listener: its own renewal units, directory and key owner."""

    def _unit(self, name):
        return next(e for e in infra.MANIFEST["static_files"] if e["path"] == "/opt/hams/systemd/" + name)

    def test_the_renewal_units_use_the_parking_profile_and_write_only_the_parking_directory(self):
        for name in ("hams-parking-cert-renew.service", "hams-parking-cert-renew.timer"):
            spec = self._unit(name)
            self.assertTrue(spec.get("external_fetch"), name)
            self.assertTrue(spec.get("opt_in"), name)
            self.assertEqual(spec["environments"], ["prod"], name)
            self.assertIn(name, infra.external_fetch_unit_names())
        content = self._unit("hams-parking-cert-renew.service")["content"]
        self.assertIn("ExecStart=/usr/bin/python3 /opt/hams/daemons/auth_cert_renew/main.py renew --profile parking", content)
        self.assertIn("ConditionPathExists=/var/lib/hams-acme/config/renewal/parking-hams-com.conf", content)
        self.assertIn("ConditionPathExists=/usr/local/sbin/hams-install-parking-cert", content)
        self.assertEqual(re.findall(r"^ReadWritePaths=(.*)$", content, re.M), ["/etc/hams/parking"])
        self.assertNotIn("EnvironmentFile", content)
        calendars = {re.search(r"OnCalendar=(.*)", self._unit(f"hams-{p}-cert-renew.timer")["content"]).group(1) for p in ("auth", "turn", "parking")}
        self.assertEqual(len(calendars), 3, "the three renewals must not run at the same minute (certbot's lock)")

    def test_the_key_directory_is_readable_by_the_tls_front_account_only_never_the_parking_daemon(self):
        directory = next(d for d in infra.MANIFEST["directories"] if d["path"] == "/etc/hams/parking")
        self.assertEqual((directory["owner"], directory["provision_mode"], directory["environments"]), ("root:hamsd_parking_tls", "750", ["prod"]))
        self.assertNotIn("runtime_mount", directory)


class NginxFrontEndManifestTests(_TmpDirTestCase):
    """Tests [@ANCHOR: infrastructure:hook_enable_nginx_front_end]

    Production's loopback buffering proxy (127.0.0.1:8085, the Cloudflare tunnel's catch-all) was
    installed by hand on 2026-10-05 because Odoo's prefork workers cut a send that stalls for 2
    seconds. These tests make a fresh provision reproduce it, and keep Debian's port-80 default
    site and the hand-made acme-only site from coming back."""

    def _entry(self):
        return next(
            e for e in infra.MANIFEST["static_files"]
            if e["path"] == "/etc/nginx/hams/hams-tunnel-origin.conf"
        )

    def test_the_site_is_copied_from_hams_com_in_production_only(self):
        entry = self._entry()
        self.assertEqual(entry["src"], "{HAMS_COM_DIR}/nginx/prod/hams-tunnel-origin.conf")
        self.assertEqual(entry["environments"], ["prod"])
        self.assertEqual(entry["owner"], "root:root")
        self.assertIn(infra.hook_enable_nginx_front_end, entry["post_provision_hooks"])

    def test_nginx_package_is_still_installed(self):
        self.assertTrue(any(p["name"] == "nginx" for p in infra.MANIFEST["apt_packages"]))

    def test_no_manifest_entry_writes_an_acme_only_or_port_80_site(self):
        for entry in infra.MANIFEST["static_files"]:
            path = entry["path"]
            if path.startswith("/etc/nginx/"):
                self.assertNotIn("acme-only", path)
                self.assertNotIn("sites-available", path)
                self.assertNotIn("listen 80", entry.get("content", ""))
        self.assertIn("default", infra.NGINX_SITES_TO_DISABLE)
        self.assertIn("acme-only.conf", infra.NGINX_SITES_TO_DISABLE)

    def _stage(self):
        sites = os.path.join(self.tmp, "sites-enabled")
        os.makedirs(sites)
        for name in ("default", "acme-only.conf"):
            os.symlink("/nonexistent", os.path.join(sites, name))
        conf = os.path.join(self.tmp, "hams-tunnel-origin.conf")
        with open(conf, "w") as f:
            f.write("server { listen 127.0.0.1:8085; }\n")
        self.safe_patch_object(infra, "NGINX_SITES_ENABLED", sites)
        return sites, conf

    def test_hook_links_the_site_removes_port_80_sites_then_tests_before_enabling(self):
        sites, conf = self._stage()
        run = MagicMock()
        infra.hook_enable_nginx_front_end({}, "", conf, run)
        self.assertEqual(sorted(os.listdir(sites)), ["hams-tunnel-origin.conf"])
        self.assertEqual(
            os.readlink(os.path.join(sites, "hams-tunnel-origin.conf")), infra.NGINX_TUNNEL_ORIGIN_CONF
        )
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [
                ["/usr/sbin/nginx", "-t"],
                ["systemctl", "enable", "nginx.service"],
                ["systemctl", "reload-or-restart", "nginx.service"],
            ],
        )

    def test_hook_creates_the_ban_lists_the_site_file_includes_and_never_overwrites_one(self):
        sites, conf = self._stage()
        infra.hook_enable_nginx_front_end({}, "", conf, MagicMock())
        for name in ("bans.geo", "exempt.geo"):
            self.assertTrue(os.path.isfile(os.path.join(self.tmp, name)), name)
        with open(os.path.join(self.tmp, "exempt.geo"), encoding="utf-8") as handle:
            self.assertIn("127.0.0.0/8 1;", handle.read())
        bans = os.path.join(self.tmp, "bans.geo")
        with open(bans, "w", encoding="utf-8") as handle:
            handle.write("203.0.113.9 1; # hams-scanner\n")
        infra.hook_enable_nginx_front_end({}, "", conf, MagicMock())
        with open(bans, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "203.0.113.9 1; # hams-scanner\n")

    def test_hook_does_not_enable_nginx_when_the_config_test_fails(self):
        self._stage()
        conf = os.path.join(self.tmp, "hams-tunnel-origin.conf")
        run = MagicMock(side_effect=subprocess.CalledProcessError(1, "nginx -t"))
        infra.hook_enable_nginx_front_end({}, "", conf, run)
        self.assertEqual(run.call_count, 1)
        self.assertEqual([n for n, _ in infra.get_hook_failures()], ["hook_enable_nginx_front_end"])

    def test_a_failed_config_test_puts_sites_enabled_back_as_it_was(self):
        sites, conf = self._stage()
        old = os.path.join(sites, "hams-tunnel-origin.conf")
        os.symlink("/old/target.conf", old)
        run = MagicMock(side_effect=subprocess.CalledProcessError(1, "nginx -t"))
        infra.hook_enable_nginx_front_end({}, "", conf, run)
        self.assertEqual(
            sorted(os.listdir(sites)), ["acme-only.conf", "default", "hams-tunnel-origin.conf"]
        )
        self.assertEqual(os.readlink(old), "/old/target.conf")
        self.assertEqual(os.readlink(os.path.join(sites, "default")), "/nonexistent")

    def test_a_failed_config_test_leaves_no_new_link_behind(self):
        sites, conf = self._stage()
        run = MagicMock(side_effect=subprocess.CalledProcessError(1, "nginx -t"))
        infra.hook_enable_nginx_front_end({}, "", conf, run)
        self.assertNotIn("hams-tunnel-origin.conf", os.listdir(sites))

    def test_hook_is_idempotent(self):
        sites, conf = self._stage()
        run = MagicMock()
        infra.hook_enable_nginx_front_end({}, "", conf, run)
        infra.hook_enable_nginx_front_end({}, "", conf, run)
        self.assertEqual(os.listdir(sites), ["hams-tunnel-origin.conf"])
        self.assertEqual(infra.get_hook_failures(), [])

    def test_hook_does_nothing_when_the_site_file_was_not_installed(self):
        sites, _ = self._stage()
        run = MagicMock()
        infra.hook_enable_nginx_front_end({}, "", os.path.join(self.tmp, "missing.conf"), run)
        run.assert_not_called()
        self.assertEqual(len(os.listdir(sites)), 2)

    def test_a_staged_tree_is_only_linked_never_started(self):
        stage = os.path.join(self.tmp, "stage")
        conf = os.path.join(stage, "etc/nginx/hams/hams-tunnel-origin.conf")
        os.makedirs(os.path.dirname(conf))
        with open(conf, "w") as f:
            f.write("x\n")
        run = MagicMock()
        infra.hook_enable_nginx_front_end({}, stage, conf, run)
        run.assert_not_called()
        self.assertTrue(os.path.islink(os.path.join(stage, "etc/nginx/sites-enabled/hams-tunnel-origin.conf")))


class ProvisionDownloadCacheTests(_TmpDirTestCase):
    """Tests provision_cache.py: the provisioning download cache. No test touches the network; the
    transport is a fake that counts its calls."""

    URL = "https://example.invalid/odoo.key"

    def _transport(self, body=b"KEY-1", etag='"v1"', fail=None, calls=None):
        calls = calls if calls is not None else []

        def download(url, tmp_path, request_headers):
            calls.append(dict(request_headers))
            if fail:
                raise fail
            if request_headers.get("If-None-Match") == etag:
                return 304, {}
            with open(tmp_path, "wb") as f:
                f.write(body)
            return 200, {"ETag": etag}
        return download, calls

    def _read(self, result):
        with open(result.path, "rb") as f:
            return f.read()

    def test_a_cache_hit_makes_no_network_request(self):
        download, calls = self._transport()
        first = provision_cache.fetch(self.URL, downloader=download)
        second = provision_cache.fetch(self.URL, downloader=download)
        self.assertEqual((first.status, second.status), ("fetched", "hit"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._read(second), b"KEY-1")

    def test_an_old_entry_is_revalidated_with_the_etag_and_a_304_renews_it(self):
        download, calls = self._transport()
        provision_cache.fetch(self.URL, downloader=download, now=1000)
        later = 1000 + 8 * 86400
        result = provision_cache.fetch(self.URL, downloader=download, now=later)
        self.assertEqual(result.status, "revalidated")
        self.assertEqual(calls[1].get("If-None-Match"), '"v1"')
        again = provision_cache.fetch(self.URL, downloader=download, now=later + 60)
        self.assertEqual(again.status, "hit")
        self.assertEqual(len(calls), 2)

    def test_the_cache_dir_defaults_and_the_env_override(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HAMS_PROVISION_CACHE", None)
            with patch.object(provision_cache.os, "geteuid", return_value=0):
                self.assertEqual(provision_cache.cache_root(), "/var/cache/hams-provision")
            with patch.object(provision_cache.os, "geteuid", return_value=1000):
                self.assertTrue(provision_cache.cache_root().endswith("/.cache/hams_provision"))
        self.assertEqual(provision_cache.cache_root(), os.environ["HAMS_PROVISION_CACHE"])

    def test_a_changed_trust_on_first_use_hash_is_refused_and_the_old_copy_kept(self):
        download, _ = self._transport()
        provision_cache.fetch(self.URL, downloader=download, now=0)
        evil, _ = self._transport(body=b"KEY-2", etag='"v2"')
        with self.assertRaises(provision_cache.HashRejected) as ctx:
            provision_cache.fetch(self.URL, downloader=evil, now=10 * 86400)
        self.assertIn(hashlib.sha256(b"KEY-1").hexdigest(), str(ctx.exception))
        self.assertIn(hashlib.sha256(b"KEY-2").hexdigest(), str(ctx.exception))
        # The refused change did not replace the recorded copy.
        kept = provision_cache.fetch(self.URL, downloader=download, now=1)
        self.assertEqual(self._read(kept), b"KEY-1")

    def test_refresh_accepts_a_changed_hash(self):
        download, _ = self._transport()
        provision_cache.fetch(self.URL, downloader=download, now=0)
        new, _ = self._transport(body=b"KEY-2", etag='"v2"')
        with patch.dict(os.environ, {"HAMS_PROVISION_REFRESH": "1"}):
            result = provision_cache.fetch(self.URL, downloader=new, now=1)
        self.assertEqual(self._read(result), b"KEY-2")

    def test_the_network_failing_falls_back_to_the_cached_copy_with_a_warning(self):
        download, _ = self._transport()
        provision_cache.fetch(self.URL, downloader=download, now=0)
        down, _ = self._transport(fail=OSError("unreachable"))
        with self.assertLogs(provision_cache._logger, "WARNING"):
            result = provision_cache.fetch(self.URL, downloader=down, now=30 * 86400)
        self.assertEqual((result.status, self._read(result)), ("stale", b"KEY-1"))

    def test_the_network_failing_with_no_cached_copy_is_an_error(self):
        down, _ = self._transport(fail=OSError("unreachable"))
        with self.assertRaises(provision_cache.Unavailable):
            provision_cache.fetch(self.URL, downloader=down)

    def test_a_pinned_hash_is_used_without_network_and_a_wrong_download_is_never_cached(self):
        good = hashlib.sha256(b"KEY-1").hexdigest()
        wrong, calls = self._transport(body=b"EVIL")
        with self.assertRaises(provision_cache.HashRejected):
            provision_cache.fetch(self.URL, expected_sha256=good, downloader=wrong)
        download, calls = self._transport()
        provision_cache.fetch(self.URL, expected_sha256=good, downloader=download, now=0)
        result = provision_cache.fetch(self.URL, expected_sha256=good, downloader=download, now=999 * 86400)
        self.assertEqual((result.status, len(calls)), ("hit", 1))

    def test_a_corrupted_blob_is_not_served(self):
        download, calls = self._transport()
        result = provision_cache.fetch(self.URL, downloader=download, now=0)
        with open(result.path, "wb") as f:
            f.write(b"tampered")
        with self.assertRaises(provision_cache.HashRejected):
            provision_cache.fetch(self.URL, downloader=self._transport(body=b"other")[0], now=1)

    def test_credentialed_and_non_https_urls_are_never_stored(self):
        for url in ("https://user:pw@example.invalid/f", "https://example.invalid/f?token=abc",
                    "https://example.invalid/f?X-Amz-Signature=1", "http://example.invalid/f"):
            self.assertFalse(provision_cache.is_cacheable(url), url)
            download, _ = self._transport()
            result = provision_cache.fetch(url, downloader=download)
            self.assertFalse(result.cached)
            os.unlink(result.path)
        self.assertEqual(os.listdir(provision_cache.cache_root()), [])

    def test_writes_are_atomic_a_failed_download_leaves_no_entry_or_partial_file(self):
        def partial(url, tmp_path, request_headers):
            with open(tmp_path, "wb") as f:
                f.write(b"half")
            raise OSError("connection reset")
        with self.assertRaises(provision_cache.Unavailable):
            provision_cache.fetch(self.URL, downloader=partial)
        entry = provision_cache._entry_dir(self.URL)
        self.assertEqual(os.listdir(entry), [])

    def test_a_crash_while_swapping_in_the_blob_keeps_the_previous_entry_intact(self):
        download, _ = self._transport()
        provision_cache.fetch(self.URL, downloader=download, now=0)
        new, _ = self._transport(body=b"KEY-2", etag='"v2"')
        with patch.dict(os.environ, {"HAMS_PROVISION_REFRESH": "1"}), \
                patch.object(provision_cache, "_write_meta", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                provision_cache.fetch(self.URL, downloader=new, now=1)
        # meta (the index) still names KEY-1, whose blob is intact.
        result = provision_cache.fetch(self.URL, downloader=download, now=2)
        self.assertEqual(self._read(result), b"KEY-1")

    def test_install_is_atomic_and_leaves_an_existing_file_on_failure(self):
        dest = os.path.join(self.tmp, "out.bin")
        with open(dest, "wb") as f:
            f.write(b"old")
        missing = provision_cache.Result(os.path.join(self.tmp, "nope"), "hit", "0" * 64)
        with self.assertRaises(OSError):
            provision_cache.install(missing, dest, 0o644)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["out.bin"])


class DownloadFileCacheIntegrationTests(_TmpDirTestCase):
    def _urlopen(self, body, calls):
        def fake(req, timeout=5):
            calls.append(req.full_url)
            m = MagicMock()
            m.read.side_effect = [body, b""]
            m.__enter__.return_value = m
            m.__exit__.return_value = False
            return m
        return fake

    def test_a_second_download_of_the_same_url_does_not_use_the_network(self):
        calls = []
        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=self._urlopen(b"key", calls))
        for name in ("a", "b"):
            infra.download_file("https://example.invalid/k", os.path.join(self.tmp, name), 0o644, {})
        self.assertEqual(len(calls), 1)
        with open(os.path.join(self.tmp, "b"), "rb") as f:
            self.assertEqual(f.read(), b"key")

    def test_a_changed_key_raises_instead_of_being_installed(self):
        calls = []
        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=self._urlopen(b"key", calls))
        dest = os.path.join(self.tmp, "k")
        infra.download_file("https://example.invalid/k", dest, 0o644, {})
        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=self._urlopen(b"other", calls))
        with patch.dict(os.environ, {"HAMS_PROVISION_CACHE_MAX_AGE_DAYS": "0"}):
            with self.assertRaises(provision_cache.HashRejected):
                infra.download_file("https://example.invalid/k", dest, 0o644, {})
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"key")

    def test_offline_with_a_cached_copy_still_installs_it(self):
        calls = []
        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=self._urlopen(b"key", calls))
        infra.download_file("https://example.invalid/k", os.path.join(self.tmp, "a"), 0o644, {})
        self.safe_patch_object(infra.urllib.request, "urlopen", side_effect=OSError("down"))
        with patch.dict(os.environ, {"HAMS_PROVISION_CACHE_MAX_AGE_DAYS": "0"}):
            infra.download_file("https://example.invalid/k", os.path.join(self.tmp, "b"), 0o644, {})
        with open(os.path.join(self.tmp, "b"), "rb") as f:
            self.assertEqual(f.read(), b"key")

    def test_a_non_finite_max_age_is_the_default_not_an_endless_or_undefined_age(self):
        default = provision_cache.DEFAULT_MAX_AGE_DAYS * 86400
        for text in ("nan", "inf", "-inf", "Infinity", "x"):
            with patch.dict(os.environ, {provision_cache.MAX_AGE_ENV: text}):
                self.assertEqual(provision_cache.max_age_seconds(), default, text)
        with patch.dict(os.environ, {provision_cache.MAX_AGE_ENV: "2"}):
            self.assertEqual(provision_cache.max_age_seconds(), 2 * 86400)


class AptOnlyStaticFilesTests(_TmpDirTestCase):
    def _apt_specs(self):
        return [s for s in infra.MANIFEST["static_files"] if infra.is_apt_only(s)]

    def test_the_apt_keys_and_source_lists_are_apt_only_and_other_downloads_are_not(self):
        paths = {s["path"] for s in self._apt_specs()}
        self.assertTrue({"/etc/apt/sources.list.d/odoo.list", "/etc/apt/sources.list.d/pgdg.list",
                         "/tmp/odoo.key", "/tmp/pg.key"} <= paths)
        for s in infra.MANIFEST["static_files"]:
            if s.get("url") and "kopia" in s["url"]:
                self.assertFalse(infra.is_apt_only(s))
                self.assertEqual(set(s["sha256_by_arch"]), {"x64", "arm64", "arm"})

    def test_apt_only_is_derived_from_the_destination(self):
        self.assertTrue(infra.is_apt_only({"path": "/usr/share/keyrings/x.gpg"}))
        self.assertTrue(infra.is_apt_only({"path": "/etc/apt/preferences.d/x"}))
        self.assertFalse(infra.is_apt_only({"path": "/etc/hams/x"}))

    def test_skip_apt_fetches_and_writes_nothing_apt_related(self):
        specs = self._apt_specs()
        with patch.dict(infra.MANIFEST, {"static_files": specs}), \
                patch.object(infra, "download_file") as dl, \
                patch.object(infra, "apply_permissions"):
            infra.provision_static_files(MagicMock(), {"DEB_CODENAME": "trixie"}, environment="early_prod",
                                         dest_dir=self.tmp, skip_apt=True)
        dl.assert_not_called()
        self.assertEqual(os.listdir(self.tmp), [])

    def test_without_skip_apt_the_apt_key_is_still_downloaded(self):
        spec = next(s for s in self._apt_specs() if s.get("url", "").endswith("odoo.key"))
        spec = dict(spec, post_provision_hooks=[])
        with patch.dict(infra.MANIFEST, {"static_files": [spec]}), \
                patch.object(infra, "download_file") as dl, patch.object(infra, "apply_permissions"):
            infra.provision_static_files(MagicMock(), {}, environment="early_prod", dest_dir=self.tmp)
        dl.assert_called_once()

    def test_test_py_style_provisioning_passes_skip_apt_to_every_static_files_call(self):
        src = inspect.getsource(infra.provision_environment)
        for env in ("early_prod", "prod", "test"):
            self.assertRegex(src, r'provision_static_files\(run_cmd_func, env_vars, environment="%s", skip_apt=skip_apt\)' % env)


class ModelFilesCacheTests(_SafePatchTestCase):
    def test_models_go_through_the_cache_so_a_wiped_models_dir_is_not_redownloaded(self):
        data = b"model" * 50
        spec = {"path": None, "url": "https://example.invalid/m.bin", "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data), "owner": "x:x", "mode": "640"}
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        spec["path"] = os.path.join(tmp, "m.bin")
        calls = []

        def fake_fetch(url, part, size):
            calls.append(url)
            with open(part, "wb") as f:
                f.write(data)
        with patch.dict(infra.MANIFEST, {"model_files": [spec]}), patch.object(infra, "apply_permissions"), \
                patch.object(infra, "_fetch_model_to", side_effect=fake_fetch):
            self.assertEqual(infra.provision_model_files(environment="prod"), [])
            os.unlink(spec["path"])
            self.assertEqual(infra.provision_model_files(environment="prod"), [])
        self.assertEqual(len(calls), 1)
        with open(spec["path"], "rb") as f:
            self.assertEqual(f.read(), data)


class LlamaServerUnitTests(unittest.TestCase):
    """The local LLM server (hams_com docs/design/HAMS1_LLM_SERVER.md): loopback only, its own account, capped
    so that Odoo is not starved, and a checksum-pinned model."""

    UNIT = "hams-llama-server.service"

    def _values(self, directive):
        return infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, directive)

    def _spec(self):
        return [s for s in infra.MANIFEST["static_files"] if s["path"] == f"/opt/hams/systemd/{self.UNIT}"][0]

    def _exec_start(self):
        """ExecStart= with its backslash line continuations joined (the directive reader returns only the first line)."""
        text = self._spec()["content"].replace("\\\n", " ")
        return " ".join(" ".join(l.split("=", 1)[1] for l in text.splitlines() if l.startswith("ExecStart=")).split())

    def test_the_unit_is_prod_only_opt_in_and_never_enabled_or_started_by_provisioning(self):
        self.assertEqual(self._spec()["environments"], ["prod"])
        self.assertIn(self.UNIT, infra.opt_in_unit_names())
        self.assertNotIn(self.UNIT, infra.boot_service_unit_names())
        self.assertNotIn(self.UNIT, infra._smoketest_candidate_services(True, False))
        self.assertNotIn(self.UNIT, infra.external_fetch_unit_names())

    def test_the_server_listens_on_loopback_only_and_the_key_is_not_on_the_command_line(self):
        exec_start = self._exec_start()
        self.assertIn("--host 127.0.0.1 --port 8179", exec_start)
        self.assertNotIn("0.0.0.0", exec_start)
        self.assertNotIn("--api-key", exec_start, "the key comes from LLAMA_API_KEY in the environment file, not from ps")
        self.assertEqual(self._values("EnvironmentFile"), ["/etc/hams-llm/server.env"])
        self.assertEqual(self._values("IPAddressDeny"), ["any"])
        self.assertEqual(self._values("IPAddressAllow"), ["localhost"])
        self.assertIn("--no-webui", exec_start)

    def test_the_unit_runs_as_its_own_account_with_the_baseline_sandbox_and_no_writable_path(self):
        self.assertEqual(self._values("User"), ["hams-llm"])
        self.assertEqual(self._values("Group"), ["hams-llm"])
        self.assertEqual(infra.systemd_unit_sandbox_gaps(infra.MANIFEST, self.UNIT), set())
        self.assertEqual(self._values("ReadWritePaths"), [])
        self.assertEqual(self._values("ReadOnlyPaths"), ["/opt/hams/llm"])
        self.assertEqual(self._values("MemoryDenyWriteExecute"), ["true"])
        accounts = {a["user"]: a for a in infra.MANIFEST["system_accounts"]}
        account = accounts["hams-llm"]
        self.assertEqual((account["shell"], account["home"], account["environments"]), ("/usr/sbin/nologin", "/nonexistent", ["prod"]))
        self.assertEqual(account["member_of"], ["hams_traverse"])
        self.assertEqual(account["not_member_of"], ["hams_com"])
        self.assertNotIn("odoo", account.get("add_to_users", []))

    def test_the_unit_is_capped_and_deprioritised_so_odoo_keeps_the_machine(self):
        self.assertEqual(self._values("Nice"), ["10"])
        self.assertEqual(self._values("CPUWeight"), ["20"])
        self.assertEqual(self._values("MemoryMax"), ["6G"])
        self.assertEqual(self._values("TasksMax"), ["64"])
        self.assertIn("-t 10 -tb 12", self._exec_start())

    def test_the_command_line_is_the_tuning_that_runs_on_hams1(self):
        """Adopted from the live unit 2026-11-07 (the copy in /etc/systemd/system had been tuned by hand and never brought back)."""
        self.assertIn("-t 10 -tb 12 -c 4096 -np 2 -cram 1536 --no-webui", self._exec_start())
        self.assertNotIn("-cram 64", self._exec_start())

    def test_the_tree_is_root_owned_and_the_key_directory_is_not_readable_by_the_service_account(self):
        dirs = {d["path"]: d for d in infra.MANIFEST["directories"]}
        for path in ("/opt/hams/llm", "/opt/hams/llm/bin", "/opt/hams/llm/models"):
            self.assertEqual((dirs[path]["owner"], dirs[path]["provision_mode"]), ("root:root", "755"))
            self.assertNotIn("runtime_mount", dirs[path])
        self.assertEqual((dirs["/etc/hams-llm"]["owner"], dirs["/etc/hams-llm"]["provision_mode"]), ("root:root", "750"))

    def test_the_model_is_checksum_pinned_to_the_published_upstream_file_and_lands_where_the_unit_reads_it(self):
        spec = [m for m in infra.MANIFEST["model_files"] if m["path"].endswith("Llama-3.2-3B-Instruct-Q4_K_M.gguf")][0]
        self.assertEqual(spec["sha256"], "6c1a2b41161032677be168d354123594c0e6e67d2b9227c84f296ad037c728ff")
        self.assertEqual(spec["size"], 2019377696)
        self.assertTrue(spec["url"].startswith("https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/"))
        self.assertEqual((spec["owner"], spec["mode"]), ("root:root", "644"))
        self.assertIn(f"-m {spec['path']}", self._exec_start())


class EventCoverSyncLiveTuningTests(unittest.TestCase):
    """event.cover.image.sync.service carries the 10 places per prompt that runs on hams1 (adopted 2026-11-07)."""

    def test_places_per_prompt_is_the_live_value(self):
        spec = [e for e in infra.MANIFEST["static_files"] if e["path"] == "/opt/hams/systemd/event.cover.image.sync.service"][0]
        self.assertIn('Environment="EVENT_COVER_PLACES_PER_PROMPT=10"', spec["content"])
        self.assertNotIn("EVENT_COVER_PLACES_PER_PROMPT=20", spec["content"])


class RelayPublisherUnitTests(unittest.TestCase):
    """The two publishers of the signed downloads a relay fetches (hams_com docs/design/RELAY_MANUALS_DOWNLOAD.md, RELAY_SATELLITES.md)."""

    UNITS = {
        "relay.satellites.publish": ("hamsd_satellite_sync", "/var/lib/hams/relay_satellites", "relay_satellites"),
        "relay.manuals.publish": ("hamsd_relay_manuals", "/var/lib/hams/relay_manuals", "relay_manuals"),
    }

    def _content(self, name):
        return [e for e in infra.MANIFEST["static_files"] if e["path"] == f"/opt/hams/systemd/{name}"][0]["content"]

    def test_each_publisher_has_a_service_and_a_daily_timer_that_activates_it(self):
        for stem, (_user, _dir, daemon) in self.UNITS.items():
            with self.subTest(unit=stem):
                self.assertIn("Type=oneshot", self._content(f"{stem}.service"))
                timer = self._content(f"{stem}.timer")
                self.assertIn("OnCalendar=*-*-*", timer)
                self.assertIn("Persistent=true", timer)
                self.assertIn("WantedBy=timers.target", timer)
                self.assertNotIn("opt_in", [e for e in infra.MANIFEST["static_files"] if e["path"].endswith(f"{stem}.timer")][0])

    def test_each_publisher_runs_from_the_deployed_repository_because_it_finds_its_inputs_from_its_own_place_in_it(self):
        # The /opt/hams/daemons/<name> copy is two levels below /opt/hams, where there is no ham_satellite or ham_shack directory.
        for stem, (_user, _dir, daemon) in self.UNITS.items():
            with self.subTest(unit=stem):
                self.assertEqual(
                    infra.systemd_unit_directive_values(infra.MANIFEST, f"{stem}.service", "ExecStart"),
                    ["/usr/bin/python3", f"/opt/hams/src/hams_com/daemons/{daemon}/publish.py"],
                )

    def test_each_publisher_writes_only_its_own_public_directory_and_reaches_the_signer_by_the_unit_alone(self):
        for stem, (user, directory, _daemon) in self.UNITS.items():
            with self.subTest(unit=stem):
                unit = f"{stem}.service"
                self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "ReadWritePaths"), [directory])
                self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "SupplementaryGroups"), ["hams_relay_signer"])
                self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "UMask"), ["0022"])
                entry = [d for d in infra.MANIFEST["directories"] if d["path"] == directory][0]
                self.assertEqual((entry["owner"], entry["provision_mode"]), (f"{user}:{user}", "755"))
                account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == user][0]
                self.assertNotIn("hams_relay_signer", account.get("member_of", []))

    def test_the_manuals_publisher_holds_no_odoo_key_and_loads_no_environment_file(self):
        unit = "relay.manuals.publish.service"
        self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, unit, "EnvironmentFile"), [])
        self.assertNotIn("ODOO_KEY_FILE", self._content(unit))
        account = [a for a in infra.MANIFEST["system_accounts"] if a["user"] == "hamsd_relay_manuals"][0]
        self.assertNotIn("odoo", account.get("add_to_users", []))

    def test_the_satellites_publisher_uses_the_key_of_the_sync_that_feeds_it_and_follows_each_sync_by_on_success(self):
        publish = self._content("relay.satellites.publish.service")
        sync = self._content("amsat.tle.sync.service")
        key = "ODOO_KEY_FILE=/opt/hams/etc/keys/satellite_sync/satellite_sync_service_internal.key"
        self.assertIn(key, publish)
        self.assertIn(key, sync)
        # OnSuccess= and not ExecStartPost=: a publishing failure must not mark the sync failed, and the publisher needs the signer's group.
        self.assertIn("OnSuccess=relay.satellites.publish.service", sync.split("[Service]")[0])
        self.assertNotIn("relay_satellites", sync)

    def test_a_publisher_unit_is_part_of_its_family_provisioning_and_neither_fetches_from_outside(self):
        paths = infra.daemon_family_unit_paths({"hamsd_relay_manuals"})
        self.assertEqual(paths, ["/opt/hams/systemd/relay.manuals.publish.service", "/opt/hams/systemd/relay.manuals.publish.timer"])
        self.assertIn("/opt/hams/systemd/relay.satellites.publish.timer", infra.daemon_family_unit_paths({"hamsd_satellite_sync"}))
        external = infra.external_fetch_unit_names()
        for stem in self.UNITS:
            self.assertNotIn(f"{stem}.service", external)
            self.assertNotIn(f"{stem}.timer", external)


class ProvisionUnitsTests(_SafePatchTestCase):
    """Tests [@ANCHOR: infrastructure:provision_units]: `provision.py --units` touches unit files, drop-ins and sbin wrappers only."""

    def test_only_unit_files_dropins_and_wrappers_are_selected(self):
        with infra.only_units():
            chosen = [spec["path"] for spec in infra.MANIFEST["static_files"] if infra._spec_selected(spec)]
        self.assertTrue(chosen)
        for path in chosen:
            with self.subTest(path=path):
                self.assertTrue(path.startswith(infra._UNIT_PATH_PREFIXES))
        self.assertNotIn("/etc/hosts", chosen)
        self.assertFalse(any(path.startswith("/etc/sudoers.d/") for path in chosen))
        self.assertFalse(infra._UNITS_ONLY)

    def test_plan_lists_writes_links_and_one_reload_and_runs_nothing_else(self):
        commands = []
        with infra.planning() as plan:
            infra.provision_units(lambda cmd, **kw: commands.append(list(cmd)), {"DOMAIN": "example.test", "DB_NAME": "x"})
        kinds = {action[0] for action in plan.actions}
        self.assertTrue(kinds <= {"write", "link", "run", "skip", "copy"}, kinds)
        self.assertEqual(commands, [])
        self.assertEqual(sum(1 for a in plan.actions if a[0] == "run" and "daemon-reload" in a[1]), 1)

    def test_plan_without_db_name_in_the_environment_does_not_crash_and_names_the_default_database(self):
        """`--plan --units` on hams1 died with KeyError: 'DB_NAME' (2026-11-07): the daemon-key unit's ExecStart names the database."""
        for environment, expected in (("prod", "hams_prod"), ("test", "hams_test")):
            with self.subTest(environment=environment):
                env_vars = {"DOMAIN": "example.test"}
                with infra.planning():
                    infra.provision_units(lambda cmd, **kw: None, env_vars, environment)
                self.assertEqual(env_vars["DB_NAME"], expected)

    def test_a_database_name_the_operator_set_is_kept(self):
        env_vars = {"DOMAIN": "example.test", "DB_NAME": "hams_other"}
        with infra.planning():
            infra.provision_units(lambda cmd, **kw: None, env_vars)
        self.assertEqual(env_vars["DB_NAME"], "hams_other")


class AuthGatewayJournalNamespaceTests(unittest.TestCase):
    """The auth gateway logs client addresses, so its journal is its own namespace with a 14-day cap (to-do gateway-logs-client-ip)."""

    UNIT = "hams-auth-gateway.service"
    CONF = "/etc/systemd/journald@hams-auth.conf"

    def test_the_unit_logs_to_the_hams_auth_namespace(self):
        self.assertEqual(infra.systemd_unit_directive_values(infra.MANIFEST, self.UNIT, "LogNamespace"), ["hams-auth"])

    def test_the_namespace_config_caps_retention_at_fourteen_days_in_production(self):
        matches = [e for e in infra.MANIFEST["static_files"] if e["path"] == self.CONF]
        self.assertEqual(len(matches), 1)
        self.assertIn("[Journal]\n", matches[0]["content"])
        self.assertIn("MaxRetentionSec=14d\n", matches[0]["content"])
        self.assertEqual(matches[0]["environments"], ["prod"])

# Class anchors (ADR 0113) exercised by the tests above.
# Tests [@ANCHOR: infrastructure:infrastructure_provision_plan_class]
# Tests [@ANCHOR: infrastructure:infrastructure__no_redirect_class]
# Tests [@ANCHOR: provision_cache:provision_cache_result_class]
# Tests [@ANCHOR: provision_cache:provision_cache_unavailable_class]
# Tests [@ANCHOR: provision_cache:provision_cache_hash_rejected_class]
# Tests [@ANCHOR: provision_cache:provision_cache_cache_error_class]
