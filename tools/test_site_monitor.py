#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright © Bruce Perens K6BP. License: AGPL-3.0.
"""Tests for site_monitor.py and its MANIFEST units (hams1 readiness audit row 3)."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import infrastructure as infra  # noqa: E402
import site_monitor as sm  # noqa: E402


def fake_get(table):
    def get(url, timeout=10, opener=None):
        value = table[url]
        if isinstance(value, Exception):
            raise value
        return value
    return get


class OdooCheckTests(unittest.TestCase):
    def test_pass(self):
        ok, _ = sm.check_odoo("u", http_get=fake_get({"u": (200, '{"status": "pass"}')}))
        self.assertTrue(ok)

    def test_non_200_wrong_body_and_unreachable_fail(self):
        self.assertFalse(sm.check_odoo("u", http_get=fake_get({"u": (503, "pass")}))[0])
        self.assertFalse(sm.check_odoo("u", http_get=fake_get({"u": (200, "<html>")}))[0])
        self.assertFalse(sm.check_odoo("u", http_get=fake_get({"u": ConnectionRefusedError("no")}))[0])
        self.assertFalse(sm.check_odoo("u", http_get=fake_get({"u": urllib.error.URLError("x")}))[0])
        self.assertFalse(sm.check_odoo("u", http_get=fake_get({"u": TimeoutError("slow")}))[0])


class TunnelAndPublicTests(unittest.TestCase):
    def test_tunnel_needs_a_ready_edge_connection(self):
        ready = lambda n: fake_get({"u": (200, json.dumps({"status": 200, "readyConnections": n}))})
        self.assertTrue(sm.check_tunnel("u", http_get=ready(4))[0])
        self.assertTrue(sm.check_tunnel("u", http_get=ready(1))[0])
        self.assertFalse(sm.check_tunnel("u", http_get=ready(0))[0])
        self.assertFalse(sm.check_tunnel("u", http_get=fake_get({"u": (200, "garbage")}))[0])
        self.assertFalse(sm.check_tunnel("u", http_get=fake_get({"u": (200, "[]")}))[0])
        self.assertFalse(sm.check_tunnel("u", http_get=fake_get({"u": OSError("refused")}))[0])

    REAL_PAGE = '<html><head><link rel="stylesheet" href="/web/assets/1/abc/web.assets_frontend.min.css"></head></html>'
    RESTART_PAGE = "<p>hams.com is restarting with a bug fix; this takes about two minutes. Please reload shortly.</p>"

    def _public(self, status, body):
        return sm.check_public_site("u", http_get=fake_get({"u": (status, body)}))

    def test_public_site_must_answer_200_with_the_real_page(self):
        self.assertTrue(self._public(200, self.REAL_PAGE)[0])
        self.assertFalse(sm.check_public_site("u", http_get=fake_get({"u": OSError("tls")}))[0])

    def test_a_502_the_restart_page_a_redirect_and_an_error_page_are_all_failures(self):
        self.assertFalse(self._public(502, "")[0])
        self.assertFalse(self._public(502, "<html>Bad gateway</html>")[0])
        ok, detail = self._public(503, self.RESTART_PAGE)  # the nginx catcher
        self.assertFalse(ok)
        self.assertIn("restart page", detail)
        self.assertFalse(self._public(503, "")[0])
        self.assertFalse(self._public(500, self.REAL_PAGE)[0])
        ok, detail = self._public(301, "")
        self.assertFalse(ok)
        self.assertIn("redirect", detail)
        self.assertFalse(self._public(302, self.REAL_PAGE)[0])

    def test_a_200_that_is_the_restart_page_or_not_the_real_page_is_a_failure(self):
        self.assertFalse(self._public(200, self.RESTART_PAGE)[0])
        self.assertFalse(self._public(200, self.RESTART_PAGE + self.REAL_PAGE)[0])
        ok, detail = self._public(200, "<html>Cloudflare error</html>")
        self.assertFalse(ok)
        self.assertIn("not the real page", detail)
        self.assertFalse(self._public(200, "")[0])

    def test_the_marker_can_be_overridden_for_another_site(self):
        self.assertTrue(sm.check_public_site("u", http_get=fake_get({"u": (200, "<b>Welcome</b>")}), marker="Welcome")[0])
        results = sm.run_checks({"HAMS_MONITOR_PUBLIC_URL": "u", "HAMS_MONITOR_PUBLIC_MARKER": "Welcome"},
                                {"http": {"http_get": fake_get({"u": (200, "<b>Welcome</b>")})},
                                 "pg": {"run": lambda *a, **k: SimpleNamespace(returncode=0), "find": lambda: "/x"},
                                 "units_list": {"manifest_units": ()},
                                 "units": {"run": lambda cmd, **k: SimpleNamespace(stdout="active\n" * (len(cmd) - 2), returncode=0)},
                                 "disk": {"usage": lambda p: (100, 10, 90)}})
        self.assertTrue(results["public site"][0])

    def test_the_real_probe_returns_every_status_and_never_follows_a_redirect(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(301)
                    self.send_header("Location", "/real")
                    body = b""
                elif self.path == "/down":
                    self.send_response(503)
                    body = TunnelAndPublicTests.RESTART_PAGE.encode()
                else:
                    self.send_response(200)
                    body = TunnelAndPublicTests.REAL_PAGE.encode()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:%d" % server.server_port
        self.assertEqual(sm._public_get(base + "/redirect")[0], 301)  # not followed to /real (which would be 200)
        self.assertEqual(sm._public_get(base + "/down")[0], 503)
        self.assertEqual(sm.check_public_site(base + "/")[0], True)
        self.assertEqual(sm.check_public_site(base + "/redirect")[0], False)
        ok, detail = sm.check_public_site(base + "/down")
        self.assertFalse(ok)
        self.assertIn("restart page", detail)

    def test_the_restart_page_sentence_is_the_one_nginx_serves(self):
        # The sentence lives in hams_com nginx/prod/hams-tunnel-origin.conf (location @hams_restarting). Skipped only where
        # no hams_com checkout that has that location is beside this one (this repository is also used on its own).
        here = os.path.dirname(os.path.abspath(__file__))
        candidates = [os.environ.get("HAMS_COM_DIR", "")] + [os.path.join(here, *([".."] * depth), "hams_com") for depth in (2, 3, 4)]
        for root in candidates:
            conf = os.path.join(root, "nginx", "prod", "hams-tunnel-origin.conf") if root else ""
            if conf and os.path.exists(conf):
                with open(conf, encoding="utf-8") as handle:
                    text = handle.read()
                if "location @hams_restarting" in text:
                    self.assertIn("hams.com " + sm.MAINTENANCE_PAGE_MARKER + ";", text)
                    return
        self.skipTest("no hams_com checkout with the restart page beside this one")


class PostgresqlCheckTests(unittest.TestCase):
    def _run(self, code):
        return lambda *a, **k: SimpleNamespace(returncode=code)

    def test_pg_isready_probes_over_tcp_so_the_server_logs_no_fatal_role_line(self):
        seen = []

        def run(cmd, **_kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        sm.check_postgresql(run=run, find=lambda: "/x/pg_isready")
        self.assertIn("-h", seen[0])
        self.assertEqual(seen[0][seen[0].index("-h") + 1], "127.0.0.1")

    def test_pg_isready_exit_code_decides(self):
        self.assertTrue(sm.check_postgresql(run=self._run(0), find=lambda: "/x/pg_isready")[0])
        self.assertFalse(sm.check_postgresql(run=self._run(2), find=lambda: "/x/pg_isready")[0])

    def test_timeout_and_missing_binary(self):
        def slow(*a, **k):
            raise subprocess.TimeoutExpired("pg_isready", 15)
        self.assertFalse(sm.check_postgresql(run=slow, find=lambda: "/x")[0])

        class Sock:
            def close(self):
                pass
        self.assertTrue(sm.check_postgresql(find=lambda: None, connect=lambda *a, **k: Sock())[0])

        def refuse(*a, **k):
            raise ConnectionRefusedError()
        self.assertFalse(sm.check_postgresql(find=lambda: None, connect=refuse)[0])


class UnitsCheckTests(unittest.TestCase):
    def test_the_daemon_list_comes_from_the_manifest_and_skips_unlinked_units(self):
        manifest = infra.boot_service_unit_names()
        linked = {os.path.join(sm.SYSTEMD_DIR, "hams-relay-signer.service")}
        units = sm.monitored_units(manifest, exists=lambda p: p in linked)
        for core in sm.CORE_UNITS:
            self.assertIn(core, units)
        self.assertIn("hams-relay-signer.service", units)
        self.assertNotIn("hams-subcarrier-signer.service", units)

    def test_every_boot_daemon_and_both_signers_are_monitored_once_linked(self):
        units = sm.monitored_units(exists=lambda p: True)
        for name in infra.boot_service_unit_names():
            self.assertIn(name, units)
        self.assertIn("hams-relay-signer.service", units)
        self.assertIn("hams-subcarrier-signer.service", units)

    def test_all_active_passes_and_any_other_state_fails(self):
        run = lambda out: (lambda *a, **k: SimpleNamespace(stdout=out, returncode=0))
        self.assertTrue(sm.check_units(["a", "b"], run=run("active\nactive\n"))[0])
        ok, detail = sm.check_units(["a", "b"], run=run("active\nfailed\n"))
        self.assertFalse(ok)
        self.assertIn("b=failed", detail)
        self.assertFalse(sm.check_units(["a", "b"], run=run("active\n"))[0])

    def test_systemctl_missing_is_a_failure(self):
        def boom(*a, **k):
            raise FileNotFoundError("systemctl")
        self.assertFalse(sm.check_units(["a"], run=boom)[0])


class DiskCheckTests(unittest.TestCase):
    def test_threshold(self):
        self.assertTrue(sm.check_disk(["/"], usage=lambda p: (100, 50, 50))[0])
        self.assertFalse(sm.check_disk(["/"], usage=lambda p: (100, 90, 10))[0])
        self.assertFalse(sm.check_disk(["/"], usage=lambda p: (0, 0, 0))[0])

    def test_unreadable_path_fails(self):
        def boom(p):
            raise FileNotFoundError(p)
        self.assertFalse(sm.check_disk(["/gone"], usage=boom)[0])


class RunChecksTests(unittest.TestCase):
    def test_a_crashing_check_is_a_failed_check_not_a_crash(self):
        def boom(*a, **k):
            raise RuntimeError("bug")
        results = sm.run_checks({"HAMS_MONITOR_PUBLIC_URL": ""}, {"disk": {"usage": boom}})
        self.assertFalse(results["disk"][0])
        self.assertNotIn("public site", results)


# [@ANCHOR: site_monitor:one_incident_per_outage]
class DecideTests(unittest.TestCase):
    def test_pages_only_after_consecutive_failures(self):
        down = {"odoo": (False, "dead")}
        state, msgs = {}, []
        for now in (100, 160):
            state, msgs = sm.decide(state, down, now)
            self.assertEqual(msgs, [])
        state, msgs = sm.decide(state, down, 220)
        self.assertEqual([m[:2] for m in msgs], [("page", "hams.com")])
        self.assertIn("odoo: dead", msgs[0][2])

    def test_a_short_flap_sends_nothing_at_all(self):
        down, up = {"odoo": (False, "x"), "public site": (False, "503")}, {"odoo": (True, "ok"), "public site": (True, "ok")}
        state, msgs = sm.decide({}, down, 1)
        state, msgs2 = sm.decide(state, down, 61)
        state, msgs3 = sm.decide(state, up, 121)
        state, msgs4 = sm.decide(state, down, 181)
        self.assertEqual(msgs + msgs2 + msgs3 + msgs4, [])
        self.assertNotIn(sm.INCIDENT, state)

    def test_several_failing_checks_are_one_incident_with_one_message(self):
        down = {"odoo": (False, "refused"), "units": (False, "odoo inactive"), "public site": (False, "503"), "disk": (True, "ok")}
        state, all_msgs = {}, []
        for now in (0, 60, 120):
            state, msgs = sm.decide(state, down, now)
            all_msgs += msgs
        self.assertEqual(len(all_msgs), 1)
        kind, name, detail = all_msgs[0]
        self.assertEqual((kind, name), ("page", "hams.com"))
        for check in ("odoo", "units", "public site"):
            self.assertIn(check, detail)
        self.assertNotIn("disk", detail)

    def test_a_check_that_starts_failing_later_joins_the_open_incident_silently(self):
        state, _ = sm.decide({}, {"odoo": (False, "x"), "disk": (True, "ok")}, 0)
        state, _ = sm.decide(state, {"odoo": (False, "x"), "disk": (True, "ok")}, 60)
        state, msgs = sm.decide(state, {"odoo": (False, "x"), "disk": (True, "ok")}, 120)
        state = sm.commit_paged(state, msgs, 120)
        for now in (180, 240, 300, 360):
            state, msgs = sm.decide(state, {"odoo": (False, "x"), "disk": (False, "full")}, now)
            self.assertEqual(msgs, [])
        # one check recovering while another is still down is not the end of the incident
        state, msgs = sm.decide(state, {"odoo": (True, "ok"), "disk": (False, "full")}, 420)
        self.assertEqual(msgs, [])

    def test_no_repeat_until_repage_interval_lists_everything_then_one_recovery_with_the_duration(self):
        down = {"odoo": (False, "dead"), "units": (False, "inactive")}
        state = {"odoo": {"fails": 5, "down_since": 900}, "units": {"fails": 5, "down_since": 900},
                 sm.INCIDENT: {"since": 900, "paged_at": 1000}}
        state, msgs = sm.decide(state, down, 1000 + sm.REPAGE_SECONDS - 1)
        self.assertEqual(msgs, [])
        state, msgs = sm.decide(state, down, 1000 + sm.REPAGE_SECONDS)
        self.assertEqual([m[:2] for m in msgs], [("repage", "hams.com")])
        self.assertIn("units", msgs[0][2])
        state = sm.commit_paged(state, msgs, 5000)
        self.assertEqual(state[sm.INCIDENT]["paged_at"], 5000)
        state, msgs = sm.decide(state, {"odoo": (True, "back"), "units": (True, "ok")}, 5100)
        self.assertEqual([m[:2] for m in msgs], [("recovered", "hams.com")])
        self.assertIn("70m00s", msgs[0][2], "5100 - 900 seconds")
        state, msgs = sm.decide(state, {"odoo": (True, "back"), "units": (True, "ok")}, 5200)
        self.assertEqual(msgs, [])

    def test_recovery_without_a_page_is_silent(self):
        state, _ = sm.decide({}, {"odoo": (False, "x")}, 1)
        _, msgs = sm.decide(state, {"odoo": (True, "ok")}, 2)
        self.assertEqual(msgs, [])


class DeliveryTests(unittest.TestCase):
    def test_webhook_json_and_text_bodies(self):
        seen = []

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(request, timeout=0):
            seen.append(request)
            return Resp()

        sm.send_webhook("https://h/x", "T", "body", "page", urlopen=opener)
        self.assertEqual(json.loads(seen[0].data), {"content": "body", "text": "body"})
        sm.send_webhook("https://h/x", "T", "body", "page", urlopen=opener, style="text")
        self.assertEqual(seen[1].data, b"body")
        self.assertEqual(seen[1].get_header("Priority"), "urgent")

    def _channels(self, email=None, webhook=None, sms=None):
        def fail(*a, **k):
            raise OSError("down")
        chans = [("email", sm.CHANNELS[0][1], email or (lambda env, kind, title, text: None)),
                 ("webhook", sm.CHANNELS[1][1], webhook or (lambda env, kind, title, text: None))]
        if sms:
            chans.append(("sms", lambda env: bool(env.get("SMS_TO")), sms))
        return tuple(chans)

    def test_email_is_the_primary_channel_and_its_recipient_comes_from_the_environment(self):
        self.assertEqual(sm.CHANNELS[0][0], "email")
        env = {"PAGER_FALLBACK_EMAIL": "someone@example.org", "SMTP_HOST": "m", "SMTP_USER": "u", "SMTP_PASS": "p"}
        sent = []

        class Smtp:
            def __init__(self, host, port, timeout=0):
                sent.append(("connect", host, port))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def starttls(self):
                pass

            def login(self, u, p):
                pass

            def send_message(self, message):
                sent.append(("to", message["To"], message["Subject"]))

        sm.send_email(env, "[hams.com DOWN] hams.com is down", "text", smtp=Smtp)
        self.assertIn(("to", "someone@example.org", "[hams.com DOWN] hams.com is down"), sent)
        source = open(sm.__file__, encoding="utf-8").read()
        self.assertNotIn("perens.com", source)
        self.assertNotIn("http://", source.replace("http://127.0.0.1", ""))

    def test_message_is_delivered_when_any_channel_accepts(self):
        env = {"PAGER_WEBHOOK_URL": "https://h", "PAGER_FALLBACK_EMAIL": "a@b", "SMTP_HOST": "m"}

        def bad(*a, **k):
            raise OSError("down")

        mails = []
        done = sm.deliver([("page", "odoo", "dead")], env, "hams1",
                          channels=self._channels(webhook=bad, email=lambda e, k, t, x: mails.append(t)))
        self.assertEqual(len(done), 1)
        self.assertEqual(mails, ["[hams.com DOWN] hams.com is down"])

    def test_each_successful_send_is_logged_without_addresses(self):
        env = {"PAGER_FALLBACK_EMAIL": "secret@b", "SMTP_HOST": "m"}
        with self.assertLogs(sm.logger, level="INFO") as logs:
            sm.deliver([("recovered", "public", "ok")], env, "h",
                       channels=self._channels(email=lambda e, k, t, x: None))
        self.assertEqual(logs.output, ["INFO:%s:recovered message sent for public via email" % sm.logger.name])
        self.assertNotIn("secret", logs.output[0])

    def test_message_is_not_delivered_when_every_channel_fails(self):
        env = {"PAGER_FALLBACK_EMAIL": "a@b", "SMTP_HOST": "m", "PAGER_WEBHOOK_URL": "https://h"}

        def bad(*a, **k):
            raise OSError("down")

        self.assertEqual(sm.deliver([("page", "odoo", "dead")], env, "h", channels=self._channels(bad, bad)), [])

    def test_a_channel_that_gets_a_cut_off_reply_is_a_failed_send_not_a_crash(self):
        # Tests [@ANCHOR: site_monitor:http_exception_is_a_failed_send]
        # A webhook that answers with garbage or hangs up mid-reply raises http.client.HTTPException, which is not an OSError.
        # Uncaught, it ended the pass before the state was saved, so the failure count never advanced and nothing paged.
        env = {"PAGER_FALLBACK_EMAIL": "a@b", "SMTP_HOST": "m", "PAGER_WEBHOOK_URL": "https://h"}
        mails = []

        def cut_off(*a, **k):
            raise http.client.BadStatusLine("")

        done = sm.deliver([("page", "odoo", "dead")], env, "h",
                          channels=self._channels(webhook=cut_off, email=lambda e, k, t, x: mails.append(t)))
        self.assertEqual(len(done), 1)
        self.assertEqual(mails, ["[hams.com DOWN] hams.com is down"])

    def test_a_heartbeat_with_a_cut_off_reply_is_a_failed_ping_not_a_crash(self):
        # Tests [@ANCHOR: site_monitor:http_exception_is_a_failed_send]
        def cut_off(request, timeout=0):
            raise http.client.IncompleteRead(b"")

        with self.assertLogs(sm.logger, level="ERROR"):
            self.assertFalse(sm.ping_heartbeat("https://beat/ping", urlopen=cut_off))

    def test_a_new_channel_is_one_entry_and_unconfigured_channels_are_skipped(self):
        got = []
        env = {"PAGER_FALLBACK_EMAIL": "a@b", "SMTP_HOST": "m", "SMS_TO": "+1"}
        chans = self._channels(sms=lambda e, k, t, x: got.append(t))
        self.assertEqual(len(sm.deliver([("page", "odoo", "d")], env, "h", channels=chans)), 1)
        self.assertEqual(got, ["[hams.com DOWN] hams.com is down"])
        self.assertEqual(sm.channels_configured({}, chans), {"email": False, "webhook": False, "sms": False})

    def test_no_odoo_or_ses_anywhere_in_the_paging_path(self):
        source = open(sm.__file__, encoding="utf-8").read()
        for forbidden in ("xmlrpc", "/json/2/", "message_post", "amazonses"):
            self.assertNotIn(forbidden, source)


class _Ctx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


DOWN = "[hams.com DOWN] hams.com is down"
BACK = "[hams.com RECOVERED] hams.com is back"


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sent = []
        self.pings = []

    @staticmethod
    def _chan(send):
        return (("email", sm.CHANNELS[0][1], send),)

    def _beat(self, req, timeout=0):
        self.pings.append(req.full_url)
        self.beat_auth = req.get_header("Authorization")
        return _Ctx()

    def _deps(self, ok=True):
        good = (200, '{"status":"pass","readyConnections":4}')
        table = {
            "http://127.0.0.1:8069/web/health": good if ok else OSError("refused"),
            "http://127.0.0.1:20241/ready": good,
        }
        pg_code = 0
        return {
            "http": {"http_get": fake_get(table)},
            "pg": {"run": lambda *a, **k: SimpleNamespace(returncode=pg_code), "find": lambda: "/x"},
            "units_list": {"manifest_units": ()},
            "units": {"run": lambda cmd, **k: SimpleNamespace(stdout="active\n" * (len(cmd) - 2), returncode=0)},
            "disk": {"usage": lambda p: (100, 10, 90)},
            "delivery": {"channels": self._chan(lambda env, kind, title, text: self.sent.append(title))},
            "heartbeat": {"urlopen": self._beat},
        }

    def _env(self, **extra):
        env = {"STATE_DIRECTORY": self.tmp.name, "HAMS_MONITOR_PUBLIC_URL": "",
               "PAGER_FALLBACK_EMAIL": "ops@example.org", "SMTP_HOST": "mx", "HAMS_MONITOR_HEARTBEAT_URL": "https://beat/ping"}
        env.update(extra)
        return env

    def test_healthy_run_exits_zero_and_pings_the_dead_man_switch(self):
        deps = self._deps()
        self.assertEqual(sm.main(env=self._env(), now=1000, deps=deps, host="hams1"), 0)
        self.assertEqual(self.pings, ["https://beat/ping"])
        self.assertEqual(self.sent, [])

    def test_failure_pages_on_the_second_run_and_withholds_the_heartbeat(self):
        deps = self._deps(ok=False)
        self.assertEqual(sm.main(env=self._env(), now=1000, deps=deps, host="hams1"), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(sm.main(env=self._env(), now=1060, deps=deps, host="hams1"), 0)
        self.assertEqual(self.sent, [], "two failed minutes in a row are still a flap")
        self.assertEqual(sm.main(env=self._env(), now=1120, deps=deps, host="hams1"), 1)
        self.assertEqual(self.sent, [DOWN])
        self.assertEqual(sm.main(env=self._env(), now=1180, deps=deps, host="hams1"), 1)
        self.assertEqual(self.sent, [DOWN], "no repeat inside the re-page interval")
        self.assertEqual(self.pings, [])

    def test_a_restart_that_fails_three_checks_sends_one_down_and_one_back_email(self):
        deps = self._deps(ok=False)
        deps["units"] = {"run": lambda cmd, **k: SimpleNamespace(stdout="inactive\n" * (len(cmd) - 2), returncode=0)}
        env = self._env()
        for now in (1000, 1060, 1120, 1180, 1240):
            sm.main(env=env, now=now, deps=deps, host="h")
        self.assertEqual(self.sent, [DOWN], "odoo and units both fail, still one email")
        with open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8") as handle:
            self.assertEqual(sorted(k for k in json.load(handle) if k != sm.INCIDENT), sorted(sm.run_checks(env, self._deps())))
        sm.main(env=env, now=1300, deps=self._deps(ok=True), host="h")
        self.assertEqual(self.sent, [DOWN, BACK])

    def test_a_two_minute_outage_sends_nothing(self):
        for now, ok in ((1000, False), (1060, False), (1120, True), (1180, True)):
            sm.main(env=self._env(), now=now, deps=self._deps(ok=ok), host="h")
        self.assertEqual(self.sent, [])

    def test_recovery_is_announced_once(self):
        down, up = self._deps(ok=False), self._deps(ok=True)
        for now in (1000, 1060, 1120):
            sm.main(env=self._env(), now=now, deps=down, host="h")
        self.assertEqual(sm.main(env=self._env(), now=1180, deps=up, host="h"), 0)
        self.assertEqual(self.sent, [DOWN, BACK])

    def _run_logged(self, env, deps, now, host="h"):
        with self.assertLogs("site_monitor", level="DEBUG") as logs:
            sm.main(env=env, now=now, deps=deps, host=host)
        return [(r.levelname, r.getMessage()) for r in logs.records]

    def test_a_healthy_pass_is_quiet_after_the_first_one_and_a_recovery_is_logged(self):
        up, down = self._deps(ok=True), self._deps(ok=False)
        first = self._run_logged(self._env(), up, 1000)
        self.assertTrue(any(m.startswith("odoo: ok") for lvl, m in first if lvl == "INFO"), first)
        second = self._run_logged(self._env(), up, 1060)
        self.assertEqual([m for lvl, m in second if lvl != "DEBUG"], [], "a pass where nothing changed logs nothing above debug")
        failing = self._run_logged(self._env(), down, 1120)
        self.assertIn(("ERROR", "odoo: FAIL (http://127.0.0.1:8069/web/health: refused)"), failing)
        still = self._run_logged(self._env(), down, 1180)
        self.assertEqual([lvl for lvl, m in still if m.startswith("odoo")], ["ERROR"], "a failing check is logged on every pass")
        back = self._run_logged(self._env(), up, 1240)
        self.assertTrue(any(lvl == "INFO" and m.startswith("odoo: ok again, recovered") for lvl, m in back), back)
        self.assertEqual([m for lvl, m in self._run_logged(self._env(), up, 1300) if lvl != "DEBUG"], [])

    def test_the_missing_heartbeat_warning_is_logged_once_per_boot_not_every_minute(self):
        env = self._env()
        del env["HAMS_MONITOR_HEARTBEAT_URL"]
        deps = dict(self._deps(), boot_id=lambda: "boot-a")
        first = self._run_logged(env, deps, 1000)
        warnings = [m for lvl, m in first if lvl == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("HAMS_MONITOR_HEARTBEAT_URL is not set", warnings[0])
        for now in (1060, 1120):
            self.assertEqual([m for lvl, m in self._run_logged(env, deps, now) if lvl == "WARNING"], [])
        rebooted = dict(deps, boot_id=lambda: "boot-b")
        self.assertEqual(len([m for lvl, m in self._run_logged(env, rebooted, 1180) if lvl == "WARNING"]), 1)
        self.assertEqual(self.pings, [])  # nothing to ping

    def test_setting_the_heartbeat_later_ends_the_warning_and_pings(self):
        env = self._env()
        no_beat = dict(env)
        del no_beat["HAMS_MONITOR_HEARTBEAT_URL"]
        deps = dict(self._deps(), boot_id=lambda: "boot-a")
        self._run_logged(no_beat, deps, 1000)
        quiet = self._run_logged(env, deps, 1060)
        self.assertEqual([m for lvl, m in quiet if lvl == "WARNING"], [])
        self.assertEqual(self.pings, ["https://beat/ping"])

    def test_no_channel_configured_is_loud(self):
        env = self._env()
        del env["PAGER_FALLBACK_EMAIL"]
        self.assertEqual(sm.main(env=env, now=1, deps=self._deps(), host="h"), 2)

    def test_undelivered_page_is_retried_next_run(self):
        deps = self._deps(ok=False)
        fails = {"n": 0}

        def flaky(env, kind, title, text):
            fails["n"] += 1
            if fails["n"] == 1:
                raise OSError("down")
            self.sent.append(title)

        deps["delivery"] = {"channels": self._chan(flaky)}
        sm.main(env=self._env(), now=1000, deps=deps, host="h")
        sm.main(env=self._env(), now=1060, deps=deps, host="h")
        self.assertEqual(sm.main(env=self._env(), now=1120, deps=deps, host="h"), 3)
        self.assertEqual(self.sent, [])
        self.assertEqual(sm.main(env=self._env(), now=1180, deps=deps, host="h"), 1)
        self.assertEqual(self.sent, [DOWN])


class MaintenanceTests(MainTests):
    """The pagerduty maintenance flag (/etc/pagerduty/maintenance): checks run, nothing pages, and state restarts."""

    NOW = 1_000_000

    def _flag(self, **data):
        path = os.path.join(self.tmp.name, "flag")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        return path

    def _menv(self, path):
        return self._env(PAGERDUTY_MAINTENANCE_FILE=path)

    def _active(self, minutes=20, **extra):
        return self._flag(set_at=self.NOW, until=self.NOW + minutes * 60, reason="deploy", set_by="ai", **extra)

    def test_default_path_and_variable_name(self):
        self.assertEqual(sm.maintenance_flag_path({}), "/etc/pagerduty/maintenance")
        self.assertEqual(sm.maintenance_flag_path({"PAGERDUTY_MAINTENANCE_FILE": "/x"}), "/x")

    def test_no_page_and_no_recovery_notice_during_maintenance_but_checks_still_run(self):
        flag = self._active()
        down, up = self._deps(ok=False), self._deps(ok=True)
        with self.assertLogs("site_monitor", level="INFO") as logs:
            for step in range(4):
                sm.main(env=self._menv(flag), now=self.NOW + 60 * step, deps=down, host="h")
        text = "\n".join(logs.output)
        self.assertEqual(self.sent, [])
        self.assertEqual(text.count("pagerduty maintenance active until"), 4, "one INFO line per pass")
        self.assertIn("odoo: FAIL", text, "the check ran and was logged")
        with self.assertLogs("site_monitor", level="INFO"):
            sm.main(env=self._menv(flag), now=self.NOW + 300, deps=up, host="h")
        self.assertEqual(self.sent, [], "no recovered notice")

    def test_failures_during_maintenance_do_not_count_toward_paging(self):
        flag = self._active()
        deps = self._deps(ok=False)
        for step in range(5):
            sm.main(env=self._menv(flag), now=self.NOW + 60 * step, deps=deps, host="h")
        self.assertEqual(sm.main(env=self._menv(os.path.join(self.tmp.name, "none")), now=self.NOW + 1500, deps=deps, host="h"), 0)  # first failure after maintenance is a flap
        self.assertEqual(self.sent, [], "the first failing pass after maintenance is only failure number one")
        for step in (1560, 1620):
            sm.main(env=self._menv(os.path.join(self.tmp.name, "none")), now=self.NOW + step, deps=deps, host="h")
        self.assertEqual(self.sent, [DOWN], "the normal consecutive failures then page")

    def test_a_failure_that_spans_the_end_of_maintenance_is_paged_normally(self):
        flag = self._active(minutes=2)
        deps = self._deps(ok=False)
        for now in (self.NOW, self.NOW + 60):
            sm.main(env=self._menv(flag), now=now, deps=deps, host="h")
        for now in (self.NOW + 121, self.NOW + 181, self.NOW + 241):
            sm.main(env=self._menv(flag), now=now, deps=deps, host="h")   # the flag has expired by itself
        self.assertEqual(self.sent, [DOWN])

    def test_paged_state_before_maintenance_is_forgotten(self):
        deps = self._deps(ok=False)
        for now in (self.NOW - 260, self.NOW - 200, self.NOW - 140):
            sm.main(env=self._env(), now=now, deps=deps, host="h")
        self.assertEqual(len(self.sent), 1)
        flag = self._active()
        sm.main(env=self._menv(flag), now=self.NOW, deps=self._deps(ok=True), host="h")
        self.sent.clear()
        sm.main(env=self._menv(os.path.join(self.tmp.name, "none")), now=self.NOW + 1500, deps=deps, host="h")
        self.assertEqual(self.sent, [], "starts fresh: one failure is not yet a page")

    def test_expired_flag_is_ignored_and_never_deleted_by_the_monitor(self):
        flag = self._flag(set_at=self.NOW - 600, until=self.NOW - 60, reason="old", set_by="x")
        deps = self._deps(ok=False)
        sm.main(env=self._menv(flag), now=self.NOW, deps=deps, host="h")
        for step in (60, 120):
            sm.main(env=self._menv(flag), now=self.NOW + step, deps=deps, host="h")
        self.assertEqual(self.sent, [DOWN])
        self.assertTrue(os.path.exists(flag), "the unit's /etc is read-only; the commands tidy the file")

    def test_until_is_capped_at_two_hours_after_it_was_set(self):
        flag = self._flag(set_at=self.NOW, until=self.NOW + 24 * 3600, reason="forgot", set_by="x")
        self.assertEqual(sm.read_maintenance(flag, self.NOW + 7199)["state"], "active")
        self.assertEqual(sm.read_maintenance(flag, self.NOW + 7201)["state"], "expired")

    def test_malformed_unreadable_or_future_flags_are_not_maintenance(self):
        bad = os.path.join(self.tmp.name, "bad")
        for content in ("not json", "[]", '{"until": 5}', '{"set_at": "x", "until": 9}', '{"set_at": 1e999, "until": 2e999}',
                        '{"set_at": NaN, "until": 9}', '{"set_at": 1, "until": NaN}', '{"set_at": 1, "until": Infinity}',
                        '{"set_at": -1e18, "until": -1e18}', '{"set_at": 1, "until": 1e18}', '{"set_at": 1, "until": -1e300}',
                        '{"set_at": 4611686018427387904, "until": 4611686018427387904}'):
            with open(bad, "w") as handle:
                handle.write(content)
            self.assertEqual(sm.read_maintenance(bad, self.NOW)["state"], "malformed", content)
        future = self._flag(set_at=self.NOW + 10_000, until=self.NOW + 20_000)
        self.assertEqual(sm.read_maintenance(future, self.NOW)["state"], "malformed")
        self.assertEqual(sm.read_maintenance(self.tmp.name, self.NOW)["state"], "malformed", "a directory is unreadable")
        deps = self._deps(ok=False)
        with self.assertLogs("site_monitor", level="ERROR") as logs:
            for now in (self.NOW, self.NOW + 60, self.NOW + 120):
                sm.main(env=self._menv(bad), now=now, deps=deps, host="h")
        self.assertEqual(self.sent, [DOWN])
        self.assertTrue(any("paging stays ON" in line for line in logs.output))

    def test_absent_flag_is_normal_operation(self):
        self.assertEqual(sm.read_maintenance(os.path.join(self.tmp.name, "none"), self.NOW)["state"], "absent")

    def test_a_flap_shorter_than_the_page_threshold_exits_zero_so_no_daemon_failure_ticket(self):
        # Tests [@ANCHOR: site_monitor:flap_exit_zero]. Ticket 114: single failed probes (reset, TLS alert) failed the unit.
        down, up = self._deps(ok=False), self._deps(ok=True)
        self.assertEqual(sm.main(env=self._env(), now=1000, deps=down, host="h"), 0)
        self.assertEqual(sm.main(env=self._env(), now=1060, deps=down, host="h"), 0)
        self.assertEqual(sm.main(env=self._env(), now=1120, deps=up, host="h"), 0)
        self.assertEqual(self.sent, [])

    def test_two_flaps_of_two_runs_each_never_page_and_never_exit_one(self):
        # Tests [@ANCHOR: site_monitor:flap_exit_zero]
        # The failure count restarts after a passing run: fail, fail, ok, fail, fail is never three in a row.
        down, up = self._deps(ok=False), self._deps(ok=True)
        for now, deps in ((1000, down), (1060, down), (1120, up), (1180, down), (1240, down), (1300, up)):
            self.assertEqual(sm.main(env=self._env(), now=now, deps=deps, host="h"), 0, now)
        self.assertEqual(self.sent, [])

    def test_the_third_failed_run_exits_one_and_the_first_passing_run_after_it_exits_zero_with_the_heartbeat(self):
        # Tests [@ANCHOR: site_monitor:flap_exit_zero]
        down, up = self._deps(ok=False), self._deps(ok=True)
        codes = [sm.main(env=self._env(), now=1000 + 60 * i, deps=down, host="h") for i in range(4)]
        self.assertEqual(codes, [0, 0, 1, 1])
        self.assertEqual(self.pings, [], "no heartbeat while a check fails, flap or not")
        self.assertEqual(sm.main(env=self._env(), now=1240, deps=up, host="h"), 0)
        self.assertEqual(self.pings, ["https://beat/ping"])
        self.assertEqual(self.sent, [DOWN, BACK])

    def test_failing_checks_during_maintenance_exit_zero_so_the_unit_does_not_fail(self):
        # Tests [@ANCHOR: site_monitor:maintenance_exit_zero]
        # A non-zero exit leaves hams-site-monitor.service "failed", which the failed-units checks then report for the whole deploy.
        status = sm.main(env=self._menv(self._active()), now=self.NOW, deps=self._deps(ok=False), host="h")
        self.assertEqual(status, 0)

    def test_heartbeat_is_still_sent_during_maintenance(self):
        sm.main(env=self._menv(self._active()), now=self.NOW, deps=self._deps(ok=False), host="h")
        self.assertEqual(self.pings, ["https://beat/ping"])

    def test_heartbeat_token_is_sent_as_a_bearer_header_and_absent_without_it(self):
        sm.main(env=self._env(HAMS_MONITOR_HEARTBEAT_TOKEN="tok"), now=1000, deps=self._deps(), host="h")
        self.assertEqual(self.beat_auth, "Bearer tok")
        sm.main(env=self._env(), now=2000, deps=self._deps(), host="h")
        self.assertIsNone(self.beat_auth)

    def test_no_paging_channel_is_still_loud_during_maintenance(self):
        env = self._menv(self._active())
        del env["PAGER_FALLBACK_EMAIL"]
        self.assertEqual(sm.main(env=env, now=self.NOW, deps=self._deps(), host="h"), 2)

    def test_the_manifest_provisions_the_flag_directory_and_the_operator_command(self):
        directory = next(d for d in infra.MANIFEST["directories"] if d["path"] == "/etc/pagerduty")
        self.assertEqual((directory["owner"], directory["provision_mode"]), ("root:root", "755"))
        command = next(f for f in infra.MANIFEST["static_files"] if f["path"] == "/usr/local/sbin/pagerduty-maintenance")
        self.assertEqual((command["owner"], command["mode"]), ("root:root", "755"))
        self.assertTrue(command["src"].endswith("pager_duty/daemon/pagerduty_maintenance.py"))

    def test_the_unit_can_read_the_flag_under_its_hardening(self):
        unit = next(s for s in infra.MANIFEST["static_files"] if s["path"].endswith("hams-site-monitor.service"))
        content = unit["content"]
        self.assertIn("ProtectSystem=strict", content, "read-only /etc is the assumption: the monitor must only read")
        for directive in ("InaccessiblePaths", "TemporaryFileSystem", "BindPaths"):
            self.assertNotIn(directive, content)
        self.assertNotIn("ProtectSystem=full", content)
        import inspect
        self.assertNotIn("unlink", inspect.getsource(sm.read_maintenance))
        self.assertNotIn("os.remove", inspect.getsource(sm.main))


class ManifestUnitTests(unittest.TestCase):
    """Tests the MANIFEST entries for hams-site-monitor.service and .timer."""

    def _entries(self):
        return {os.path.basename(s["path"]): s for s in infra.MANIFEST["static_files"]
                if os.path.basename(s["path"]).startswith("hams-site-monitor.")}

    def test_both_units_exist_for_production_only(self):
        entries = self._entries()
        self.assertEqual(set(entries), {"hams-site-monitor.service", "hams-site-monitor.timer"})
        for entry in entries.values():
            self.assertEqual(entry["environments"], ["prod"])

    def test_the_service_runs_one_pass_off_odoo_and_off_the_database(self):
        unit = self._entries()["hams-site-monitor.service"]["content"]
        self.assertIn("Type=oneshot", unit)
        self.assertIn("EnvironmentFile=-/opt/hams/etc/site_monitor.env", unit)
        self.assertIn("site_monitor.py", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("NoNewPrivileges=true", unit)
        self.assertIn("StateDirectory=hams-monitor", unit)
        self.assertIn("After=network-online.target", unit)
        self.assertNotIn("Requires=odoo", unit)
        self.assertNotIn("Requires=postgresql", unit)

    def test_the_timer_runs_every_minute_and_is_enabled_as_a_timer(self):
        timer = self._entries()["hams-site-monitor.timer"]["content"]
        self.assertIn("OnUnitActiveSec=1min", timer)
        self.assertIn("OnBootSec=", timer)
        self.assertIn("WantedBy=timers.target", timer)

    def test_the_unit_script_exists_in_this_repository(self):
        unit = self._entries()["hams-site-monitor.service"]["content"]
        line = next(l for l in unit.splitlines() if l.startswith("ExecStart="))
        relative = line.split("/hams_shared/", 1)[1]
        self.assertTrue(os.path.exists(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), relative)))

    def test_the_monitor_is_classified_local_and_is_never_enabled_in_a_test_environment(self):
        # Its public-site and webhook calls go to our own site and to the operator's own webhook only.
        self.assertNotIn("hams-site-monitor.service", infra.external_fetch_unit_names())
        self.assertNotIn("hams-site-monitor.service", infra.boot_service_unit_names())


if __name__ == "__main__":
    unittest.main()

# Class anchors (ADR 0113) exercised by the tests above.
# Tests [@ANCHOR: site_monitor:site_monitor__no_redirects_class]
