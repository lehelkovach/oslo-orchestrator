#!/usr/bin/env python3
"""Four faults the CPL1 rung found in the phone relay and left (rung CPL1b).

  1. A redirect answered by a phone's Control API is not followed, anywhere
     the orchestrator calls a phone or a provider address.
  2. Text typed on a phone (take-over stream, `/phones/<id>/*`, `/relay/phone/*`,
     operations, procedures) stays out of the log; the log keeps the event
     type and the length of the text.
  3. The Control API's install routes get their own, longer timeout; a timeout
     there says the phone may still be installing.
  4. A client that is still uploading a body over the relay's limit reads the
     413, not a connection reset.

The stubs and the two base cases come from tests/test_phone_relay.py. Everything
is offline: fake owners, fake tokens, fake typed text, loopback servers only.
"""

import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time
import unittest
from urllib.parse import urlparse

import requests
import simple_websocket
from flask import Flask, Response, jsonify, request

from orchestrator import hibernate as hib
from orchestrator import server as orch
from orchestrator.cloudphone_logging import recent_logs, redact
from orchestrator.providers import oci_compute as ocp
from orchestrator.proxy_relay import LeaseProxyRelay
from tests import test_phone_relay as base
from tests.fixtures.isolation_harness import FAKE_ORCH_TOKEN, OWNER_A, Served

REDIRECTS = (301, 302, 303, 307, 308)


def repoint(lease, url):
    """Put a leased mock phone behind another stub Control API."""
    with orch._instances_lock:
        orch._instances[lease["session"]["instance_id"]]["api_url"] = url


# ---------------------------------------------------------------------------
# 1. Redirects
# ---------------------------------------------------------------------------

def redirecting_control_app(state):
    """A phone whose Control API answers every call with `state["status"]` and a Location."""
    app = Flask("redirecting-phone")
    calls = []

    @app.route("/config", methods=["GET", "POST", "PUT", "DELETE"])
    def config():
        calls.append((request.method, "/config"))
        return jsonify({"config": "should never be relayed"})

    @app.route("/", defaults={"sub": ""}, methods=["GET", "POST", "PUT", "DELETE"])
    @app.route("/<path:sub>", methods=["GET", "POST", "PUT", "DELETE"])
    def anything(sub):
        request.get_data()
        calls.append((request.method, "/" + sub))
        return Response(status=state["status"], headers={"Location": state["location"]})

    return app, calls


class RedirectCase(base.PhoneRelayCase):
    """Owner A's phone answers redirects to a canary; nothing may ever call the canary."""

    def setUp(self):
        super().setUp()
        self.canary_app, self.canary_hits = base.canary_app()
        self.canary = Served(self.canary_app)
        self.evil = f"127.0.0.1:{self.canary.port}"
        self.state = {"status": 307, "location": f"http://{self.evil}/stolen"}
        self.redirector_app, self.redirected = redirecting_control_app(self.state)
        self.redirector = Served(self.redirector_app)
        repoint(self.pa, self.redirector.url)
        orch._audit.lines.clear()

    def tearDown(self):
        self.redirector.close()
        self.canary.close()
        super().tearDown()

    def assert_not_followed(self, why):
        self.assertEqual(self.canary_hits, [], f"{why}: the redirect was followed to another address")
        self.assertEqual([c for c in self.redirected if c[1] == "/config"], [],
                         f"{why}: the redirect was followed to the phone's config route")


class RelayDoesNotFollowRedirects(RedirectCase):
    def test_relay_refuses_a_redirect_on_get_and_post(self):
        attempts = {
            "GET health": lambda: requests.get(f"{self.api}/health", headers=self.ticket(self.pa), timeout=5),
            "POST device/input": lambda: requests.post(
                f"{self.api}/device/input", headers=self.ticket(self.pa), timeout=5,
                json={"type": "tap", "x": 1, "y": 2}),
            "POST adb/install": lambda: requests.post(
                f"{self.api}/adb/install", headers=self.ticket(self.pa), timeout=5,
                files={"file": ("demo-app.apk", base.FAKE_APK)}),
        }
        locations = (f"http://{self.evil}/stolen", f"//{self.evil}/stolen", "/config")
        for location in locations:
            for status in REDIRECTS:
                self.state.update(status=status, location=location)
                for verb, call in attempts.items():
                    why = f"{verb} answered {status} Location: {location}"
                    del self.redirected[:]
                    orch._audit.lines.clear()
                    r = call()
                    self.assert_not_followed(why)
                    self.assertEqual(r.status_code, 502, (why, r.text))
                    self.assertEqual(r.json()["code"], "upstream_redirect", why)
                    self.assertNotIn(self.evil, r.text, f"{why}: the refusal names where the phone pointed")
                    self.assertNotIn("canary", r.text, why)
                    self.assertNotIn("should never be relayed", r.text, why)
                    self.assertEqual(len(self.redirected), 1, f"{why}: the phone was called more than once")
                    lines = [l for l in orch._audit.lines if l["verb"] == verb]
                    self.assertEqual([l["ok"] for l in lines], [False], f"{why}: one audit line, not ok")
        logged = [l["msg"] for l in recent_logs("ORC", n=4000) if "redirect" in l["msg"]
                  and self.pa["session"]["lease_id"] in l["msg"]]
        self.assertTrue(logged, "a refused redirect is not in the ORC log")
        self.assertNotIn(self.evil, "\n".join(logged), "the log names where the phone pointed")

    def test_stream_frames_and_input_do_not_follow_a_redirect(self):
        ws = self.stream(self.pa)
        frame = json.loads(ws.receive(timeout=5))
        self.assert_not_followed("a frame grab")
        self.assertEqual(frame["frame"], {"error": "frame unavailable"}, "the owner was shown another address's answer")
        ws.send(json.dumps({"type": "tap", "x": 3, "y": 4}))
        deadline = time.time() + 4
        lines = []
        while time.time() < deadline and not lines:
            lines = [l for l in orch._audit.lines if l["verb"] == "input.tap"]
            time.sleep(0.02)
        self.assertEqual([l["ok"] for l in lines], [False], "input through a redirecting phone must not count as sent")
        self.assert_not_followed("stream input")
        self.assertIn(("POST", "/device/input"), self.redirected)

    def test_unticketed_phone_routes_refuse_a_redirect(self):
        inst = self.pa["session"]["instance_id"]
        calls = [
            ("GET", f"/phones/{inst}/health", None),
            ("GET", f"/phones/{inst}/status", None),
            ("GET", f"/phones/{inst}/screenshot", None),
            ("POST", f"/phones/{inst}/input", {"type": "tap", "x": 1, "y": 2}),
            ("POST", f"/phones/{inst}/ui", {"action": "tap", "x": 1, "y": 2}),
            ("POST", f"/phones/{inst}/jobs", {"type": "screenshot", "payload": {}}),
        ]
        for status in REDIRECTS:
            self.state["status"] = status
            for method, path, body in calls:
                r = requests.request(method, self.h.base + path, json=body, headers=self.h.headers(), timeout=5)
                why = f"{method} {path} answered {status}"
                self.assert_not_followed(why)
                self.assertEqual(r.status_code, 502, (why, r.text))
                self.assertEqual(r.json()["code"], "upstream_redirect", why)
                self.assertNotIn(self.evil, r.text, why)

    def test_health_waits_do_not_follow_a_redirect(self):
        url = f"{self.redirector.url}/health"
        waits = {"hibernate wake (server)": orch._hibernate_http_get,
                 "hibernate wake (default)": hib._default_http_get,
                 "oci provider": ocp._default_http_get}
        for status in REDIRECTS:
            self.state["status"] = status
            for name, http_get in waits.items():
                got_status, body = http_get(url, timeout=3)
                self.assert_not_followed(f"{name} answered {status}")
                self.assertEqual(got_status, status, f"{name}: a redirect must read as not healthy")
                self.assertNotEqual((body or {}).get("canary"), True, name)

    def test_remote_step_driver_does_not_follow_a_redirect(self):
        drive = orch._remote_driver(self.redirector.url, "web")
        for status in REDIRECTS:
            self.state["status"] = status
            with self.assertRaises(orch.ControlRedirectError):
                drive("type", {"action": "type", "text": "fake words"})
            self.assert_not_followed(f"the step driver answered {status}")


class _RedirectingProxy(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.recv(4096)
        self.request.sendall(b"HTTP/1.1 302 Found\r\nLocation: http://" + self.server.evil.encode()
                             + b"/stolen\r\nContent-Length: 0\r\n\r\n")


class ProxyRelayDoesNotFollowRedirects(unittest.TestCase):
    """A guard, not a fix: the per-lease CONNECT relay has no redirect handling to follow one with."""

    def test_an_upstream_redirect_is_passed_back_as_a_refusal(self):
        canary_app, hits = base.canary_app()
        canary = Served(canary_app)
        up = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _RedirectingProxy)
        up.evil = f"127.0.0.1:{canary.port}"
        threading.Thread(target=up.serve_forever, daemon=True).start()
        relay = LeaseProxyRelay(f"http://user-a:pass-a@127.0.0.1:{up.server_address[1]}").start()
        try:
            s = socket.create_connection(("127.0.0.1", relay.port), timeout=5)
            s.sendall(b"CONNECT site.example.test:443 HTTP/1.1\r\nHost: site.example.test:443\r\n\r\n")
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
            s.close()
            self.assertIn(b" 302 ", data.split(b"\r\n", 1)[0])
            self.assertNotIn(b"location", data.lower())
            self.assertEqual(hits, [])
        finally:
            relay.stop()
            up.shutdown()
            up.server_close()
            canary.close()


# ---------------------------------------------------------------------------
# 2. Typed text stays out of the log
# ---------------------------------------------------------------------------

class RedactTypedText(unittest.TestCase):
    def test_typed_text_is_logged_as_a_length(self):
        self.assertEqual(redact({"type": "text", "text": "fake words!"}), {"type": "text", "text": "<11 chars>"})
        self.assertEqual(redact({"action": "input_text", "text": ""}), {"action": "input_text", "text": "<0 chars>"})
        self.assertEqual(redact({"type": "text", "text": 123456})["text"], "<6 chars>")
        self.assertEqual(redact({"clipboard": "fake copy", "x": 1}), {"clipboard": "<9 chars>", "x": 1})
        self.assertEqual(redact({"type": "device_input", "payload": {"type": "text", "text": "abc"}}),
                         {"type": "device_input", "payload": {"type": "text", "text": "<3 chars>"}})
        self.assertEqual(redact({"steps": [{"action": "type", "text": "abcd"}]}),
                         {"steps": [{"action": "type", "text": "<4 chars>"}]})
        # What is not typed text is still shown.
        tap = {"type": "tap", "x": 12, "y": 34, "text": None}
        self.assertEqual(redact(tap), tap)


class TypedTextStaysOutOfTheLogs(base.RealOrchestratorCase):
    """A real orchestrator process at DEBUG; a distinctive fake string typed through every route that carries text."""

    def setUp(self):
        super().setUp()
        self.failed = []

        def fail_on_request():
            # A phone that refuses the text and echoes it in its error: the error path.
            body = request.get_json(silent=True)
            if isinstance(body, dict) and str(body.get("text", "")).endswith("-refuse"):
                self.failed.append(body)
                return jsonify({"success": False, "error": f"cannot type {body['text']}", "echo": body}), 500
            return None

        self.stub_app.before_request(fail_on_request)

    def test_typed_text_never_reaches_stdout_stderr_or_the_log_route(self):
        base_url = self.start()
        auth = {"Authorization": f"Bearer {FAKE_ORCH_TOKEN}"}
        lease = requests.post(base_url + "/sessions", headers=auth, timeout=10,
                              json={"owner_user_id": OWNER_A, "ttl_seconds": 600}).json()
        ticket = {"X-Orch-Ticket": lease["ticket"]}
        inst = lease["session"]["instance_id"]
        api = lease["relay"]["phone_api_url"]
        typed = {name: f"fake-typed-{i:02d}-{name}" for i, name in enumerate((
            "stream", "stream-refuse", "phones-input", "phones-input-refuse", "phones-input-clipboard",
            "phones-ui", "phones-jobs", "relay-device-input", "relay-device-input-refuse", "relay-ui-text",
            "relay-ui-command", "operation-step", "operation-login-user", "operation-login-pass",
            "procedure-step", "procedure-login-user", "procedure-login-pass"))}

        # The take-over stream.
        ws = simple_websocket.Client.connect(lease["relay"]["phone_stream_url"], headers=ticket)
        try:
            json.loads(ws.receive(timeout=5))
            ws.send(json.dumps({"type": "text", "text": typed["stream"]}))
            ws.send(json.dumps({"type": "text", "text": typed["stream-refuse"]}))
            time.sleep(0.5)
        finally:
            ws.close()

        def post(url, body, headers, ok=True):
            r = requests.post(url, json=body, headers=headers, timeout=10)
            if ok:
                self.assertLess(r.status_code, 300, (url, r.text))
            else:
                self.assertGreaterEqual(r.status_code, 500, (url, r.text))
            return r

        # The unticketed routes.
        post(f"{base_url}/phones/{inst}/input", {"type": "text", "text": typed["phones-input"]}, auth)
        post(f"{base_url}/phones/{inst}/input", {"type": "text", "text": typed["phones-input-refuse"]}, auth,
             ok=False)
        post(f"{base_url}/phones/{inst}/input", {"type": "clipboard", "clipboard": typed["phones-input-clipboard"]},
             auth)
        post(f"{base_url}/phones/{inst}/ui", {"action": "text", "text": typed["phones-ui"]}, auth)
        post(f"{base_url}/phones/{inst}/jobs",
             {"type": "device_input", "payload": {"type": "text", "text": typed["phones-jobs"]}}, auth)
        # The ticketed relay.
        post(f"{api}/device/input", {"type": "text", "text": typed["relay-device-input"]}, ticket)
        post(f"{api}/device/input", {"type": "text", "text": typed["relay-device-input-refuse"]}, ticket, ok=False)
        post(f"{api}/ui/text", {"text": typed["relay-ui-text"]}, ticket)
        post(f"{api}/ui/command", {"action": "text", "text": typed["relay-ui-command"]}, ticket)
        # The step runners.
        ops = [
            post(f"{base_url}/operations", {"instance_id": inst, "owner_user_id": OWNER_A, "steps": [
                {"action": "input_text", "text": typed["operation-step"]}]}, auth).json()["operation_id"],
            post(f"{base_url}/operations", {"instance_id": inst, "owner_user_id": OWNER_A, "operation": "login",
                                            "app_package": "com.fake.app",
                                            "login": {"username": typed["operation-login-user"],
                                                      "password": typed["operation-login-pass"]}},
                 auth).json()["operation_id"],
        ]
        post(f"{base_url}/procedures", {"instance_id": inst, "owner_user_id": OWNER_A, "sync": True, "steps": [
            {"action": "type", "text": typed["procedure-step"]}]}, auth)
        post(f"{base_url}/procedures", {"instance_id": inst, "owner_user_id": OWNER_A, "sync": True,
                                        "app_package": "com.fake.app",
                                        "login": {"username": typed["procedure-login-user"],
                                                  "password": typed["procedure-login-pass"]}}, auth)
        deadline = time.time() + 10
        for op in ops:
            while time.time() < deadline:
                if requests.get(f"{base_url}/operations/{op}", headers=auth, timeout=5,
                                params={"owner_user_id": OWNER_A}).json()["status"] == "done":
                    break
                time.sleep(0.1)
            else:
                self.fail("an operation did not finish")

        served = requests.get(base_url + "/logs?n=4000", headers=auth, timeout=5)
        self.assertEqual(served.status_code, 200, served.text)
        printed = self.stop_and_read_output()

        # Not vacuous: the phone was sent every string.
        reached = json.dumps([c["json"] for c in self.calls] + self.failed)
        for name, value in typed.items():
            self.assertIn(value, reached, f"the text typed through {name} never reached the phone")

        places = {"stdout+stderr": printed, "GET /logs": served.text}
        leaks = [f"{name} in {where}" for where, text in places.items() for name, value in typed.items()
                 if value in text]
        self.assertFalse(leaks, f"typed text appears in the log: {leaks}")
        for where, text in places.items():
            self.assertNotIn("fake-typed-", text, f"typed text appears in {where}")
            # The lines are still there, with the event type and the length of the text.
            n = len(typed["stream"])
            self.assertRegex(text, r"Control POST \S+/device/input payload=\{'type': 'text', 'text': '<%d chars>'\}" % n,
                             f"the stream's text event is not in {where}")
            self.assertRegex(text, r"step action=input_text payload=\{'action': 'input_text', 'text': '<%d chars>'\}"
                             % len(typed["operation-step"]), f"the operation's step is not in {where}")
            self.assertIn("verb=input.text", text, f"the audit line for typed text is not in {where}")


# ---------------------------------------------------------------------------
# 3. Install routes get their own timeout
# ---------------------------------------------------------------------------

def slow_control_app(delays):
    """A phone that answers `path` after `delays[path]` seconds."""
    app = Flask("slow-phone")
    calls = []

    @app.route("/", defaults={"sub": ""}, methods=["GET", "POST", "PUT", "DELETE"])
    @app.route("/<path:sub>", methods=["GET", "POST", "PUT", "DELETE"])
    def anything(sub):
        request.get_data()
        calls.append((request.method, "/" + sub))
        time.sleep(delays.get("/" + sub, 0))
        return jsonify({"success": True, "path": "/" + sub})

    return app, calls


INSTALL_ROUTES = ("adb/install", "apps/install", "apps/play/install")


class InstallTimeout(base.PhoneRelayCase):
    def setUp(self):
        super().setUp()
        self.delays = {}
        self.slow_app, self.slow_calls = slow_control_app(self.delays)
        self.slow = Served(self.slow_app)
        repoint(self.pa, self.slow.url)
        self._saved = {name: getattr(orch, name, None) for name in ("ORCH_API_TIMEOUT", "ORCH_INSTALL_TIMEOUT")}
        orch._audit.lines.clear()

    def tearDown(self):
        for name, value in self._saved.items():
            if value is not None:
                setattr(orch, name, value)
            elif hasattr(orch, name):
                delattr(orch, name)
        self.slow.close()
        super().tearDown()

    def timeouts(self, ordinary, install):
        orch.ORCH_API_TIMEOUT = ordinary
        orch.ORCH_INSTALL_TIMEOUT = install

    def test_default_covers_the_phones_own_install_time(self):
        self.assertIsNotNone(self._saved["ORCH_INSTALL_TIMEOUT"],
                             "the orchestrator has no install timeout (ORCH_INSTALL_TIMEOUT)")
        # The Control API gives `adb install` 120 s, /apps/install 300 s and a waited Play install 600 s.
        self.assertGreaterEqual(self._saved["ORCH_INSTALL_TIMEOUT"], 600)
        self.assertGreater(self._saved["ORCH_INSTALL_TIMEOUT"], self._saved["ORCH_API_TIMEOUT"])

    def test_the_variable_is_read_from_the_environment(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ORCH_")}
        env.update({"ORCH_INSTALL_TIMEOUT": "7.5", "PYTHONPATH": base.ROOT})
        out = subprocess.run([sys.executable, "-c",
                              "from orchestrator import server as s; print(s.ORCH_INSTALL_TIMEOUT)"],
                             env=env, cwd=base.ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip().splitlines()[-1:], ["7.5"], out.stderr[-400:])

    def test_relay_waits_for_install_routes(self):
        self.timeouts(ordinary=0.5, install=5)
        for route in INSTALL_ROUTES:
            self.delays["/" + route] = 1.2  # longer than the ordinary timeout
        calls = {
            "adb/install": dict(files={"file": ("demo-app.apk", base.FAKE_APK)}),
            "apps/install": dict(json={"path": "/fake/demo-app.apk"}),
            "apps/play/install": dict(json={"package": "com.fake.app", "wait": True}),
        }
        for route, kw in calls.items():
            t0 = time.time()
            r = requests.post(f"{self.api}/{route}", headers=self.ticket(self.pa), timeout=10, **kw)
            self.assertEqual(r.status_code, 200, (route, round(time.time() - t0, 2), r.text))
            self.assertEqual(r.json()["path"], "/" + route)
        lines = [l for l in orch._audit.lines if l["verb"].startswith("POST ")]
        self.assertEqual([l["ok"] for l in lines], [True] * len(calls))

    def test_ordinary_calls_still_time_out_at_the_ordinary_timeout(self):
        self.timeouts(ordinary=0.5, install=5)
        ordinary = [("POST", "apps/fake.pkg/start"), ("POST", "device/input"), ("POST", "adb/shell"),
                    ("GET", "adb/install"), ("GET", "apps/install"), ("PUT", "apps/install"),
                    ("POST", "apps/install/extra"), ("POST", "apps/com.fake.app/install")]
        for _, path in ordinary:
            self.delays["/" + path] = 1.5
        for method, path in ordinary:
            t0 = time.time()
            r = requests.request(method, f"{self.api}/{path}", headers=self.ticket(self.pa), timeout=10, json={})
            took = time.time() - t0
            self.assertEqual(r.status_code, 502, (method, path, r.text))
            self.assertEqual(r.json()["code"], "upstream_unreachable", (method, path))
            self.assertLess(took, 1.3, f"{method} {path} waited {took:.2f}s: longer than the ordinary timeout")

    def test_an_install_timeout_says_the_phone_may_still_be_installing(self):
        self.timeouts(ordinary=0.3, install=1.0)
        self.delays["/adb/install"] = 2.5
        t0 = time.time()
        r = requests.post(f"{self.api}/adb/install", headers=self.ticket(self.pa), timeout=10,
                          files={"file": ("demo-app.apk", base.FAKE_APK)})
        took = time.time() - t0
        self.assertEqual(r.status_code, 504, r.text)
        body = r.json()
        self.assertEqual(body["code"], "upstream_timeout")
        self.assertIn("may still be installing", body["error"])
        self.assertEqual(body["timeout_seconds"], 1.0)
        self.assertTrue(0.9 <= took < 2.4, f"answered after {took:.2f}s")
        self.assertEqual([l["ok"] for l in orch._audit.lines if l["verb"] == "POST adb/install"], [False])
        logged = [l["msg"] for l in recent_logs("ORC", n=4000) if "may still be installing" in l["msg"]
                  and self.pa["session"]["lease_id"] in l["msg"]]
        self.assertTrue(logged, "an install timeout is not in the ORC log")

    def test_a_phone_that_is_down_is_still_unreachable_on_an_install_route(self):
        self.timeouts(ordinary=0.5, install=5)
        port = self.slow.port
        self.slow.close()
        with socket.socket() as s:  # nothing listens here any more
            self.assertNotEqual(s.connect_ex(("127.0.0.1", port)), 0)
        r = requests.post(f"{self.api}/apps/install", headers=self.ticket(self.pa), timeout=10,
                          json={"path": "/fake/demo-app.apk"})
        self.assertEqual((r.status_code, r.json()["code"]), (502, "upstream_unreachable"), r.text)

    def test_control_post_waits_for_an_install_and_names_a_timeout(self):
        # What a procedure's `install` step and every other orchestrator-side call goes through.
        self.timeouts(ordinary=0.5, install=5)
        self.delays["/apps/install"] = 1.2
        got = orch._control_post(self.slow.url, "/apps/install", {"path": "/fake/demo-app.apk"})
        self.assertEqual(got["path"], "/apps/install")
        self.timeouts(ordinary=0.3, install=0.6)
        with self.assertRaises(orch.ControlInstallTimeout) as raised:
            orch._control_post(self.slow.url, "/apps/install", {"path": "/fake/demo-app.apk"})
        self.assertIn("may still be installing", str(raised.exception))
        self.delays["/device/input"] = 1.2
        with self.assertRaises(requests.exceptions.ReadTimeout):
            orch._control_post(self.slow.url, "/device/input", {"type": "tap", "x": 1, "y": 2})


# ---------------------------------------------------------------------------
# 4. A 413 while the client is still uploading
# ---------------------------------------------------------------------------

def upload(base_url, target, headers, total, block=65536, pause=0.0, chunked=False, timeout=20):
    """Send `total` body bytes over one socket, then read the answer.

    Returns (status or None, body text, the send error or None, the read error or None,
    bytes sent). A client library that hits a send error usually reports that
    and never shows the response, so the tests want no send error at all.
    """
    u = urlparse(base_url)
    s = socket.create_connection((u.hostname, u.port), timeout=timeout)
    head = [f"POST {target} HTTP/1.1", f"Host: {u.hostname}:{u.port}", "Content-Type: application/octet-stream"]
    head += [f"{k}: {v}" for k, v in headers.items()]
    head.append("Transfer-Encoding: chunked" if chunked else f"Content-Length: {total}")
    data = b"x" * block
    sent, send_error, read_error, raw = 0, None, None, b""
    try:
        try:
            s.sendall(("\r\n".join(head) + "\r\n\r\n").encode())
            while sent < total:
                part = data[:min(block, total - sent)]
                s.sendall(b"%x\r\n%s\r\n" % (len(part), part) if chunked else part)
                sent += len(part)
                if pause:
                    time.sleep(pause)
            if chunked:
                s.sendall(b"0\r\n\r\n")
        except OSError as exc:
            send_error = exc
        try:
            while b"\r\n\r\n" not in raw:
                chunk = s.recv(65536)
                if not chunk:
                    break
                raw += chunk
            head_bytes, _, body = raw.partition(b"\r\n\r\n")
            m = re.search(rb"content-length:\s*(\d+)", head_bytes, re.I)
            while m and len(body) < int(m.group(1)):
                chunk = s.recv(65536)
                if not chunk:
                    break
                body += chunk
        except OSError as exc:
            read_error = exc
            head_bytes, _, body = raw.partition(b"\r\n\r\n")
    finally:
        s.close()
    m = re.match(rb"HTTP/1\.[01] (\d{3})", raw)
    return (int(m.group(1)) if m else None), body.decode("utf-8", "replace"), send_error, read_error, sent


class OversizedUploadReadsIts413(base.RealOrchestratorCase):
    """A real orchestrator process with a 1 MB relay limit and a client that keeps uploading.

    A guard, not a fix: this passed before any change. The relay answers 413
    without reading a body whose declared length is over the limit, and the
    server (werkzeug) then discards what is still arriving, so the client
    reads the 413. Not covered here, and seen to cut an upload off in a probe:
    an upload that stalls for more than 10 ms at the moment the server has
    discarded an exact multiple of 10,000,000 bytes (docs/isolation.md).
    """

    LIMIT = 1024 * 1024

    def lease(self):
        self.base_url = self.start({"ORCH_RELAY_MAX_BODY_MB": "1"})
        auth = {"Authorization": f"Bearer {FAKE_ORCH_TOKEN}"}
        lease = requests.post(self.base_url + "/sessions", headers=auth, timeout=10,
                              json={"owner_user_id": OWNER_A, "ttl_seconds": 600}).json()
        return {"X-Orch-Ticket": lease["ticket"]}

    def assert_413(self, name, **kw):
        ticket = kw.pop("ticket")
        t0 = time.time()
        status, body, send_error, read_error, sent = upload(self.base_url, "/relay/phone/adb/push-raw", ticket, **kw)
        took = time.time() - t0
        self.assertIsNone(send_error, f"{name}: the upload was cut off after {sent} bytes ({send_error!r})")
        self.assertIsNone(read_error, f"{name}: reading the answer failed ({read_error!r})")
        self.assertEqual(status, 413, f"{name}: {body[:200]}")
        self.assertEqual(json.loads(body)["code"], "body_too_large", name)
        self.assertEqual(sent, kw["total"], name)
        self.assertLess(took, 15, f"{name}: took {took:.1f}s")
        return took

    def test_a_client_still_uploading_reads_the_413(self):
        ticket = self.lease()
        mb = 1024 * 1024
        self.assert_413("4 MB over the limit", ticket=ticket, total=self.LIMIT + 4 * mb)
        self.assert_413("64 MB, far over the limit", ticket=ticket, total=64 * mb, block=mb)
        self.assert_413("5 MB in pieces 30 ms apart", ticket=ticket, total=5 * mb, block=128 * 1024, pause=0.03)
        self.assert_413("5 MB chunked, no declared length", ticket=ticket, total=5 * mb, chunked=True)
        self.assert_413("5 MB chunked in pieces 30 ms apart", ticket=ticket, total=5 * mb, block=128 * 1024,
                        pause=0.03, chunked=True)
        # The phone heard nothing, and the orchestrator still answers.
        self.assertEqual([c for c in self.calls if c["path"] == "/adb/push-raw"], [])
        ok = requests.post(f"{self.base_url}/relay/phone/adb/push-raw", headers={
            **ticket, "Content-Type": "application/octet-stream"}, data=b"x" * self.LIMIT, timeout=10)
        self.assertEqual(ok.status_code, 200, "a body exactly at the limit must still pass")
        self.assertEqual(len([c for c in self.calls if c["path"] == "/adb/push-raw"]), 1)


if __name__ == "__main__":
    unittest.main()
