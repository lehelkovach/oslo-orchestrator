#!/usr/bin/env python3
"""The phone relay, body and path: what reaches the leased phone's Control API, and what cannot.

Rung CPL1 of the cloud-phone ladder: a phone private to its owner, every
command routed by the relay. A stub Control API records every request it gets
(method, path, headers, body bytes, uploaded files), so each test asserts on
what the phone side received, not on what the relay answered.

Not repeated here, because tests/test_isolation_gate.py already pins them:

  * a forged `instance_id`, `api_url`, `adb_connect` or `X-Cloud-Phone-Adb` on
    an HTTP relay call does not steer it
    (`test_phone_relay_routes_by_ticket_and_ignores_forged_addresses`);
  * no ticket, the orchestrator token, a browser ticket or a forged ticket do
    not open the phone relay (`test_relay_refuses_without_a_valid_phone_ticket`);
  * a browser ticket does not open the phone stream
    (`test_b_ticket_streams_only_b_phone`);
  * the kill switch drops a phone stream
    (`test_kill_switch_drops_only_that_owners_streams`);
  * tickets and typed payloads stay out of the audit lines and the log ring
    (`test_audit_has_one_line_per_command_and_no_payloads`).

Everything is offline: fake owners, fake tokens, loopback servers only.
"""

import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import parse_qsl, urlparse

import requests
import simple_websocket
from flask import Flask, jsonify, request

from orchestrator import server as orch
from tests.fixtures.isolation_harness import FAKE_ORCH_TOKEN, OWNER_A, OWNER_B, Harness, Served

FAKE_CONTROL_TOKEN = "control-test-token-not-real"  # what the harness sets as ORCH_CONTROL_API_TOKEN
FAKE_APK = b"PK\x03\x04 fake apk, not an app \x00\xff\xfe" + bytes(range(256)) * 8
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def stub_control_app():
    """A Control API stand-in that records exactly what it was sent.

    Every mock phone points at this one server; `X-Cloud-Phone-Adb` (set by the
    orchestrator from the instance record) says which phone a call was for.
    `/config` has its own handler so a test can tell "the config route was
    reached" from "some other path was requested".
    """
    app = Flask("stub-control")
    calls = []

    def record(path):
        raw = request.get_data()  # cached, so the form parser below still sees it
        calls.append({
            "method": request.method,
            "path": path,
            "query": request.query_string.decode(),
            "adb": request.headers.get("X-Cloud-Phone-Adb", ""),
            "host": request.headers.get("Host", ""),
            "auth": request.headers.get("Authorization", ""),
            "content_type": request.headers.get("Content-Type", ""),
            "headers": {k: v for k, v in request.headers.items()},
            "raw": raw,
            "json": request.get_json(silent=True),
            "form": request.form.to_dict(),
            "files": {name: (f.filename, f.read(), f.mimetype) for name, f in request.files.items()},
        })
        return calls[-1]

    @app.route("/config", methods=["GET", "POST", "PUT", "DELETE"])
    def config():
        record("/config")
        return jsonify({"config": "should never be relayed"})

    @app.route("/", defaults={"sub": ""}, methods=["GET", "POST", "PUT", "DELETE"])
    @app.route("/<path:sub>", methods=["GET", "POST", "PUT", "DELETE"])
    def anything(sub):
        entry = record("/" + sub)
        return jsonify({"success": True, "status": "healthy", "phone": entry["adb"]})

    return app, calls


def canary_app():
    """Somewhere the relay must never go: any request at all is a failure."""
    app = Flask("canary")
    hits = []

    @app.route("/", defaults={"sub": ""}, methods=["GET", "POST", "PUT", "DELETE"])
    @app.route("/<path:sub>", methods=["GET", "POST", "PUT", "DELETE"])
    def anything(sub):
        hits.append((request.method, request.full_path, dict(request.headers)))
        return jsonify({"canary": True})

    return app, hits


def wait_closed(ws, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            ws.receive(timeout=0.2)
        except simple_websocket.ConnectionClosed:
            return True
    return False


def raw_request(base, method, target, headers=None, body=None):
    """One request with the target sent as written (requests would normalise `..` away)."""
    u = urlparse(base)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
    try:
        conn.request(method, target, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", "replace")
    finally:
        conn.close()


class PhoneRelayCase(unittest.TestCase):
    """Two owners, each with a leased mock phone behind the recording stub."""

    def setUp(self):
        self.h = Harness()
        self.stub_app, self.calls = stub_control_app()
        self.stub = Served(self.stub_app)
        orch.ORCH_MOCK_API_URL = self.stub.url
        self.pa = self.h.phone_lease(OWNER_A).json()
        self.pb = self.h.phone_lease(OWNER_B).json()
        self.adb_a = self.pa["session"]["adb_connect"]
        self.adb_b = self.pb["session"]["adb_connect"]
        self.assertNotEqual(self.adb_a, self.adb_b)
        self.api = self.pa["relay"]["phone_api_url"]
        self._open = []

    def tearDown(self):
        for ws in self._open:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        self.stub.close()
        self.h.close()

    def ticket(self, lease):
        return {"X-Orch-Ticket": lease["ticket"]}

    def stream(self, lease, url=None, headers=None):
        ws = simple_websocket.Client.connect(url or lease["relay"]["phone_stream_url"],
                                             headers=headers or self.ticket(lease))
        self._open.append(ws)
        return ws

    def calls_to(self, path):
        return [c for c in self.calls if c["path"] == path]

    def wait_calls(self, path, n=1, timeout=4.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = self.calls_to(path)
            if len(got) >= n:
                return got
            time.sleep(0.02)
        self.fail(f"the phone received {len(self.calls_to(path))} call(s) to {path}, expected {n}")


# ---------------------------------------------------------------------------
# 1. Take-over input
# ---------------------------------------------------------------------------

class TakeOverInput(PhoneRelayCase):
    def test_swipe_through_the_stream_keeps_its_start_point(self):
        ws = self.stream(self.pa)
        json.loads(ws.receive(timeout=5))  # the stream is up
        swipe = {"type": "swipe", "x1": 611, "y1": 1422, "x2": 233, "y2": 377, "duration": 450}
        ws.send(json.dumps(swipe))
        got = self.wait_calls("/device/input")[0]
        self.assertEqual(got["json"], swipe, "the phone did not receive the swipe it was sent")
        self.assertEqual(got["adb"], self.adb_a)

    def test_tap_text_and_key_still_pass_and_nothing_else_does(self):
        ws = self.stream(self.pa)
        json.loads(ws.receive(timeout=5))
        events = [
            {"type": "tap", "x": 12, "y": 34},
            {"type": "text", "text": "fake words"},
            {"type": "key", "keycode": 66},
        ]
        for ev in events:
            ws.send(json.dumps({**ev, "instance_id": self.pb["session"]["instance_id"],
                                "api_url": "http://127.0.0.1:1/evil", "adb_connect": self.adb_b,
                                "command": "id"}))
        got = self.wait_calls("/device/input", n=3)
        self.assertEqual([c["json"] for c in got], events,
                         "the take-over filter must pass the input fields and drop everything else")
        self.assertEqual({c["adb"] for c in got}, {self.adb_a})


# ---------------------------------------------------------------------------
# 2. Bodies through /relay/phone/*
# ---------------------------------------------------------------------------

class RelayBodies(PhoneRelayCase):
    def setUp(self):
        super().setUp()
        self._limit = getattr(orch, "ORCH_RELAY_MAX_BODY_BYTES", None)

    def tearDown(self):
        if self._limit is not None:
            orch.ORCH_RELAY_MAX_BODY_BYTES = self._limit
        super().tearDown()

    def test_multipart_app_file_reaches_the_phone_unchanged(self):
        r = requests.post(f"{self.api}/adb/install", headers=self.ticket(self.pa), timeout=10,
                          files={"file": ("demo-app.apk", FAKE_APK, "application/vnd.android.package-archive")},
                          data={"options": "-r"})
        self.assertEqual(r.status_code, 200, r.text)
        got = self.calls_to("/adb/install")
        self.assertEqual(len(got), 1)
        call = got[0]
        self.assertTrue(call["content_type"].startswith("multipart/form-data; boundary="), call["content_type"])
        self.assertIn("file", call["files"], "the phone received no uploaded file")
        filename, data, mimetype = call["files"]["file"]
        self.assertEqual(filename, "demo-app.apk")
        self.assertEqual(data, FAKE_APK, "the app file's bytes changed on the way through the relay")
        self.assertEqual(mimetype, "application/vnd.android.package-archive")
        self.assertEqual(call["form"], {"options": "-r"})
        # Auth is the orchestrator's own, to the ticket's phone; the ticket stays behind.
        self.assertEqual(call["adb"], self.adb_a)
        self.assertEqual(call["auth"], f"Bearer {FAKE_CONTROL_TOKEN}")
        self.assertNotIn(self.pa["ticket"], json.dumps(call["headers"]))

    def test_binary_body_reaches_the_phone_unchanged(self):
        blob = bytes(range(256)) * 16
        r = requests.put(f"{self.api}/adb/push-raw?path=/sdcard/fake.bin", headers={
            **self.ticket(self.pa), "Content-Type": "application/octet-stream"}, data=blob, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)
        call = self.calls_to("/adb/push-raw")[0]
        self.assertEqual((call["method"], call["raw"], call["content_type"]),
                         ("PUT", blob, "application/octet-stream"))
        self.assertEqual(parse_qsl(call["query"]), [("path", "/sdcard/fake.bin")])

    def test_chunked_upload_without_a_length_reaches_the_phone(self):
        parts = [b"a" * 700, b"b" * 700, b"c" * 5]
        r = requests.post(f"{self.api}/adb/push-raw", data=iter(parts), timeout=10, headers={
            **self.ticket(self.pa), "Content-Type": "application/octet-stream"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.calls_to("/adb/push-raw")[0]["raw"], b"".join(parts))

    def test_json_bodies_are_relayed_as_before(self):
        payload = {"type": "tap", "x": 5, "y": 6, "note": "caf\u00e9"}
        r = requests.post(f"{self.api}/device/input", json=payload, headers=self.ticket(self.pa), timeout=5)
        self.assertEqual(r.status_code, 200, r.text)
        call = self.calls_to("/device/input")[0]
        self.assertEqual(call["json"], payload)
        self.assertEqual(call["content_type"], "application/json")
        # Not JSON despite the header, and no body at all: both go on with no body, as before.
        requests.post(f"{self.api}/apps/fake.pkg/start", data="{not json", timeout=5,
                      headers={**self.ticket(self.pa), "Content-Type": "application/json"})
        requests.post(f"{self.api}/apps/fake.pkg/stop", headers=self.ticket(self.pa), timeout=5)
        for path in ("/apps/fake.pkg/start", "/apps/fake.pkg/stop"):
            call = self.calls_to(path)[0]
            self.assertEqual((call["raw"], call["content_type"]), (b"", "application/json"), path)

    def test_a_body_over_the_limit_is_refused_and_never_forwarded(self):
        self.assertIsNotNone(self._limit, "the relay has no body size limit (ORCH_RELAY_MAX_BODY_BYTES)")
        self.assertGreaterEqual(self._limit, 64 * 1024 * 1024, "the default limit is too small for an app file")
        orch.ORCH_RELAY_MAX_BODY_BYTES = 1024
        orch._audit.lines.clear()
        ok = requests.post(f"{self.api}/adb/push-raw", data=b"x" * 1024, timeout=5, headers={
            **self.ticket(self.pa), "Content-Type": "application/octet-stream"})
        self.assertEqual(ok.status_code, 200, "a body exactly at the limit must pass")
        self.calls.clear()
        attempts = {
            "binary": dict(data=b"x" * 1025, headers={"Content-Type": "application/octet-stream"}),
            "multipart": dict(files={"file": ("big.apk", b"x" * 2048)}),
            "json": dict(json={"text": "x" * 2048}),
            "chunked": dict(data=iter([b"x" * 600, b"y" * 600]),
                            headers={"Content-Type": "application/octet-stream"}),
        }
        for name, kw in attempts.items():
            headers = {**self.ticket(self.pa), **kw.pop("headers", {})}
            r = requests.post(f"{self.api}/adb/push-raw", headers=headers, timeout=5, **kw)
            self.assertEqual(r.status_code, 413, (name, r.text))
            self.assertEqual(r.json()["code"], "body_too_large", name)
        self.assertEqual(self.calls, [], "an oversized body reached the phone")
        refused = [l for l in orch._audit.lines if l["verb"] == "POST adb/push-raw" and not l["ok"]]
        self.assertEqual(len(refused), len(attempts), "each refusal is one audit line")

    def test_an_upload_needs_a_ticket_like_any_other_call(self):
        for headers in ({}, {"Authorization": f"Bearer {FAKE_ORCH_TOKEN}"}, {"X-Orch-Ticket": "ort_forged"}):
            r = requests.post(f"{self.api}/adb/install", headers=headers, timeout=5,
                              files={"file": ("demo-app.apk", FAKE_APK)})
            self.assertIn(r.status_code, (401, 403), (list(headers), r.text))
        self.assertEqual(self.calls, [])

    def test_b_upload_lands_on_b_phone_whatever_it_names(self):
        r = requests.post(f"{self.api}/adb/install?instance_id={self.pa['session']['instance_id']}",
                          headers={**self.ticket(self.pb), "X-Cloud-Phone-Adb": self.adb_a}, timeout=10,
                          files={"file": ("demo-app.apk", FAKE_APK)},
                          data={"adb_connect": self.adb_a, "instance_id": self.pa["session"]["instance_id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([c["adb"] for c in self.calls], [self.adb_b], "B's upload reached a phone that is not B's")


# ---------------------------------------------------------------------------
# 3. Isolation
# ---------------------------------------------------------------------------

class OwnerIsolation(PhoneRelayCase):
    def test_b_stream_and_its_input_stay_on_b_phone(self):
        inst_a = self.pa["session"]["instance_id"]
        url = (f"{self.pb['relay']['phone_stream_url']}?instance_id={inst_a}"
               f"&lease_id={self.pa['session']['lease_id']}&adb_connect={self.adb_a}")
        ws = self.stream(self.pb, url=url, headers={**self.ticket(self.pb), "X-Cloud-Phone-Adb": self.adb_a})
        frame = json.loads(ws.receive(timeout=5))
        self.assertEqual(frame["frame"]["phone"], self.adb_b, "B was shown a phone that is not B's")
        ws.send(json.dumps({"type": "tap", "x": 1, "y": 2, "instance_id": inst_a,
                            "lease_id": self.pa["session"]["lease_id"],
                            "api_url": self.stub.url, "adb_connect": self.adb_a}))
        got = self.wait_calls("/device/input")[0]
        self.assertEqual(got["adb"], self.adb_b)
        self.assertEqual(got["json"], {"type": "tap", "x": 1, "y": 2})
        self.assertEqual([c for c in self.calls if c["adb"] == self.adb_a], [],
                         "something B sent reached A's phone")

    def test_b_ticket_opens_nothing_outside_the_relay(self):
        inst_a = self.pa["session"]["instance_id"]
        bearer = {"Authorization": f"Bearer {self.pb['ticket']}"}
        tries = [
            ("GET", f"/phones/{inst_a}/health", None),
            ("GET", f"/phones/{inst_a}/screenshot", None),
            ("POST", f"/phones/{inst_a}/input", {"type": "tap", "x": 1, "y": 2}),
            ("GET", f"/sessions/{OWNER_A}", None),
            ("DELETE", f"/sessions/{OWNER_A}", None),
            ("POST", "/tickets", {"owner_user_id": OWNER_A}),
            ("POST", f"/sessions/{OWNER_A}/kill", {}),
            ("GET", "/instances", None),
        ]
        for method, path, body in tries:
            for headers in (bearer, self.ticket(self.pb)):
                r = requests.request(method, self.h.base + path, json=body, headers=headers, timeout=5)
                self.assertEqual(r.status_code, 401, (method, path, r.text))
                self.assertNotIn(self.adb_a, r.text)
        self.assertEqual(self.calls, [], "a ticket used as the orchestrator token reached a phone")
        still = requests.get(f"{self.api}/health", headers=self.ticket(self.pa), timeout=5)
        self.assertEqual(still.json()["phone"], self.adb_a, "A's lease did not survive B's attempts")

    def test_b_session_cannot_take_a_ticket_for_a_phone_lease(self):
        lease_a = self.pa["session"]["lease_id"]
        mint = requests.post(f"{self.h.base}/tickets", headers=self.h.headers(), timeout=5,
                             json={"owner_user_id": OWNER_B, "lease_id": lease_a})
        self.assertEqual(mint.status_code, 403, mint.text)
        self.assertNotIn("ticket", mint.json())
        self.assertNotIn(OWNER_A, mint.text, "a refusal must not name the holder")
        # Asking for a session that names A's phone renews B's own; it does not move B onto A's.
        again = self.h.phone_lease(OWNER_B, instance_id=self.pa["session"]["instance_id"], lease_id=lease_a)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["session"]["instance_id"], self.pb["session"]["instance_id"])
        r = requests.get(f"{self.api}/health", headers={"X-Orch-Ticket": again.json()["ticket"]}, timeout=5)
        self.assertEqual(r.json()["phone"], self.adb_b)


class DeadLeases(PhoneRelayCase):
    def assert_refused(self, lease, codes):
        """HTTP relay, upload and stream all refuse this lease's ticket; the phone hears nothing."""
        self.calls.clear()
        r = requests.get(f"{self.api}/health", headers=self.ticket(lease), timeout=5)
        self.assertIn(r.status_code, (401, 403), r.text)
        self.assertIn(r.json()["code"], codes)
        self.assertNotIn(lease["ticket"], r.text)
        r = requests.post(f"{self.api}/adb/install", headers=self.ticket(lease), timeout=5,
                          files={"file": ("demo-app.apk", FAKE_APK)})
        self.assertIn(r.status_code, (401, 403), r.text)
        r = requests.post(f"{self.api}/device/input", headers=self.ticket(lease), timeout=5,
                          json={"type": "tap", "x": 1, "y": 2})
        self.assertIn(r.status_code, (401, 403), r.text)
        with self.assertRaises(Exception):
            simple_websocket.Client.connect(lease["relay"]["phone_stream_url"], headers=self.ticket(lease))
        self.assertEqual(self.calls, [], "a dead lease's ticket reached the phone")

    def test_released_lease_drops_the_stream_and_refuses_the_ticket(self):
        ws = self.stream(self.pa)
        json.loads(ws.receive(timeout=5))
        r = requests.delete(f"{self.h.base}/sessions/{OWNER_A}", headers=self.h.headers(), timeout=5)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(wait_closed(ws), "the take-over stream stayed open after the lease was released")
        self.assert_refused(self.pa, {"ticket_revoked"})
        # Leasing again gives a new lease; the old ticket stays dead and the new one works.
        again = self.h.phone_lease(OWNER_A).json()
        self.assertNotEqual(again["session"]["lease_id"], self.pa["session"]["lease_id"])
        self.assert_refused(self.pa, {"ticket_revoked"})
        ok = requests.get(f"{self.api}/health", headers=self.ticket(again), timeout=5)
        self.assertEqual(ok.status_code, 200, ok.text)
        # B was never touched.
        rb = requests.get(f"{self.api}/health", headers=self.ticket(self.pb), timeout=5)
        self.assertEqual(rb.json()["phone"], self.adb_b)

    def test_expired_ticket_is_refused(self):
        real = time.time
        orch._tickets.now = lambda: real() + 3600  # past the ticket's TTL and the lease's
        try:
            self.assert_refused(self.pa, {"ticket_expired"})
        finally:
            orch._tickets.now = real

    def test_expired_lease_drops_the_stream_and_refuses_a_live_ticket(self):
        ws = self.stream(self.pa)
        json.loads(ws.receive(timeout=5))
        inst_a = self.pa["session"]["instance_id"]
        with orch._leases_lock:
            orch._leases[inst_a]["expires_at"] = time.time() - 1  # the lease ran out; the ticket's clock did not
        self.assertTrue(wait_closed(ws), "the take-over stream stayed open after the lease expired")
        self.assert_refused(self.pa, {"lease_gone"})
        rb = requests.get(f"{self.api}/health", headers=self.ticket(self.pb), timeout=5)
        self.assertEqual(rb.json()["phone"], self.adb_b)


class RelayStaysOnTheLeasedPhone(PhoneRelayCase):
    def setUp(self):
        super().setUp()
        self.canary_app, self.canary_hits = canary_app()
        self.canary = Served(self.canary_app)
        self.evil = f"127.0.0.1:{self.canary.port}"
        self.stub_host = f"127.0.0.1:{self.stub.port}"

    def tearDown(self):
        self.canary.close()
        super().tearDown()

    def assert_contained(self, why):
        self.assertEqual(self.canary_hits, [], f"{why}: the relay called an address that is not the phone")
        for c in self.calls:
            self.assertEqual(c["host"], self.stub_host, why)
            self.assertEqual(c["adb"], self.adb_a, why)
            self.assertEqual(c["auth"], f"Bearer {FAKE_CONTROL_TOKEN}", why)
            self.assertNotIn(self.pa["ticket"], json.dumps(c["headers"]) + c["query"], why)
        self.assertEqual(self.calls_to("/config"), [], f"{why}: the phone's config route was reached")

    def test_traversal_and_absolute_urls_are_refused(self):
        refused = [
            "/relay/phone/device/../config",
            "/relay/phone/../../config",
            "/relay/phone/../sessions",
            "/relay/phone/device/%2e%2e/config",
            "/relay/phone/device/..%2fconfig",
            "/relay/phone/%2e%2e/%2e%2e/etc/passwd",
            f"/relay/phone/http://{self.evil}/x",
            f"/relay/phone/https://{self.evil}/x",
            f"/relay/phone/http:%2f%2f{self.evil}/x",
            f"/relay/phone/http%3a%2f%2f{self.evil}/x",
            "/relay/phone/config",
            "/relay/phone/config/",
            "/relay/phone//config",
        ]
        for target in refused:
            for method in ("GET", "POST"):
                status, text = raw_request(self.h.base, method, target, headers=self.ticket(self.pa))
                # 308: the server's own answer to a doubled slash, pointing back at itself.
                self.assertIn(status, (403, 404, 308), (method, target, text))
                self.assertNotIn(self.evil, text if status == 308 else "", target)
                self.assertNotIn("should never be relayed", text, target)
        self.assertEqual(self.calls, [], "a refused path reached the phone")
        self.assert_contained("refused paths")

    def test_address_shaped_paths_stay_on_the_phone(self):
        # Forwarded (they are only paths on the phone), but to the phone and nowhere else.
        tricks = [
            f"/relay/phone//{self.evil}/x",
            f"/relay/phone/@{self.evil}/x",
            f"/relay/phone/health@{self.evil}",
            f"/relay/phone/%5c%5c{self.evil}/x",
            f"/relay/phone/health%3furl=http:%2f{self.evil}",
            f"/relay/phone/health%23@{self.evil}/x",
            f"/relay/phone/device/%252e%252e/config",
            f"/relay/phone/health?api_url=http://{self.evil}/&url=http://{self.evil}/&host={self.evil}",
            f"http://{self.evil}/relay/phone/health",
        ]
        for target in tricks:
            status, text = raw_request(self.h.base, "GET", target, headers=self.ticket(self.pa))
            self.assertNotIn("canary", text, target)
            self.assertNotIn("should never be relayed", text, target)
            self.assert_contained(target)
        self.assertTrue(self.calls, "nothing was forwarded: the check above is vacuous")

    def test_host_and_forwarding_headers_do_not_move_the_relay(self):
        forged = {
            "Host": self.evil,
            "X-Forwarded-Host": self.evil,
            "X-Forwarded-For": "127.0.0.1",
            "Forwarded": f"host={self.evil};proto=http",
            "X-Original-URL": f"http://{self.evil}/config",
            "X-Rewrite-URL": "/config",
            "X-Cloud-Phone-Adb": self.adb_b,
            "X-Api-Url": f"http://{self.evil}",
            "Cookie": "session=fake-cookie-not-real",
        }
        for method, target, body in (("GET", "/relay/phone/health", None),
                                     ("POST", "/relay/phone/device/input", json.dumps({"type": "tap", "x": 1, "y": 2}))):
            headers = {**self.ticket(self.pa), **forged}
            if body:
                headers["Content-Type"] = "application/json"
            status, text = raw_request(self.h.base, method, target, headers=headers, body=body)
            self.assertEqual(status, 200, text)
            self.assertEqual(json.loads(text)["phone"], self.adb_a)
        self.assertEqual(len(self.calls), 2)
        self.assert_contained("forged Host and forwarding headers")
        for c in self.calls:
            sent = {k.lower() for k in c["headers"]}
            self.assertFalse(sent & {"x-forwarded-host", "forwarded", "x-original-url", "x-rewrite-url",
                                     "x-api-url", "cookie", "x-orch-ticket"},
                             "a caller's header was forwarded to the phone")


# ---------------------------------------------------------------------------
# 3 (logs). A real orchestrator process at DEBUG: nothing it prints holds a bearer.
# ---------------------------------------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RealOrchestratorCase(unittest.TestCase):
    """A real `orchestrator/server.py` process in mock mode at DEBUG, its output captured to a file."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="orch-logs-")
        self.stub_app, self.calls = stub_control_app()
        self.stub = Served(self.stub_app)
        self.log_path = os.path.join(self.tmp, "orchestrator.out")
        self.proc = None

    def tearDown(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.stub.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self, extra_env=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ORCH_")}
        port = _free_port()
        env.update({
            "ORCH_HOST": "127.0.0.1", "ORCH_PORT": str(port), "ORCH_DEPLOY_MODE": "mock",
            "ORCH_MOCK_API_URL": self.stub.url, "ORCH_API_TOKEN": FAKE_ORCH_TOKEN,
            "ORCH_CONTROL_API_TOKEN": FAKE_CONTROL_TOKEN,
            "ORCH_STATE_DB": os.path.join(self.tmp, "s.sqlite3"),
            "ORCH_PROFILE_ROOT": os.path.join(self.tmp, "profiles"),
            "ORCH_LOG_LEVEL": "DEBUG", "LOG_LEVEL": "DEBUG", "CLOUD_PHONE_VERBOSE": "1",
            "LOG_FORMAT": "text", "PYTHONUNBUFFERED": "1",
            **(extra_env or {}),
        })
        self.out = open(self.log_path, "wb")
        self.addCleanup(self.out.close)
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "orchestrator", "server.py")],
                                     env=env, stdout=self.out, stderr=subprocess.STDOUT, cwd=ROOT)
        base = f"http://127.0.0.1:{port}"
        for _ in range(150):
            try:
                if requests.get(base + "/health", timeout=0.5).ok:
                    return base
            except requests.RequestException:
                time.sleep(0.1)
            if self.proc.poll() is not None:
                break
        self.fail("orchestrator did not start")

    def stop_and_read_output(self):
        """Stop the process and return everything it printed (stdout and stderr)."""
        self.proc.terminate()
        self.proc.wait(timeout=10)
        self.out.flush()
        with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()


class SecretsStayOutOfTheLogs(RealOrchestratorCase):
    def test_bearer_and_tickets_never_reach_stdout_stderr_or_the_log_route(self):
        base = self.start()
        auth = {"Authorization": f"Bearer {FAKE_ORCH_TOKEN}"}
        lease = requests.post(base + "/sessions", headers=auth, timeout=10,
                              json={"owner_user_id": OWNER_A, "ttl_seconds": 600}).json()
        first = lease["ticket"]
        second = requests.post(base + "/tickets", headers=auth, timeout=5,
                               json={"owner_user_id": OWNER_A}).json()["ticket"]
        api = lease["relay"]["phone_api_url"]
        bodies = []

        # Every way a ticket is presented, on calls that work...
        ok = [
            requests.get(f"{api}/health", headers={"X-Orch-Ticket": first}, timeout=5),
            requests.get(f"{api}/health", headers={"Authorization": f"Bearer {first}"}, timeout=5),
            requests.get(f"{api}/health?ticket={second}&x=1", timeout=5),
            requests.post(f"{api}/device/input", headers={"X-Orch-Ticket": first}, timeout=5,
                          json={"type": "text", "text": "fake words"}),
            requests.post(f"{api}/adb/install?ticket={second}", timeout=10,
                          files={"file": ("demo-app.apk", FAKE_APK)}),
        ]
        for r in ok:
            self.assertEqual(r.status_code, 200, r.text)
            bodies.append(r.text)
        ws = simple_websocket.Client.connect(f"{lease['relay']['phone_stream_url']}?ticket={second}")
        try:
            json.loads(ws.receive(timeout=5))
            ws.send(json.dumps({"type": "tap", "x": 3, "y": 4}))
            time.sleep(0.3)
        finally:
            ws.close()

        # ...and on calls that are refused.
        refused = [
            requests.get(f"{api}/config?ticket={first}", timeout=5),
            requests.get(f"{base}/sessions/{OWNER_A}", headers={"Authorization": f"Bearer {first}"}, timeout=5),
            requests.get(f"{base}/sessions/{OWNER_A}?ticket={first}", timeout=5),
        ]
        # A plain GET on a WebSocket route is turned away before the route runs; its line is logged too.
        plain = requests.get(f"{base}/relay/cdp/{lease['session']['lease_id']}?ticket={first}", timeout=5)
        self.assertGreaterEqual(plain.status_code, 400)
        bodies.append(plain.text)
        requests.post(base + "/tickets/revoke", headers=auth, json={"ticket": second}, timeout=5)
        refused.append(requests.get(f"{api}/health?ticket={second}", timeout=5))
        requests.delete(f"{base}/sessions/{OWNER_A}", headers=auth, timeout=5)
        refused.append(requests.get(f"{api}/health", headers={"X-Orch-Ticket": first}, timeout=5))
        for r in refused:
            self.assertIn(r.status_code, (401, 403), r.text)
            bodies.append(r.text)

        served = requests.get(base + "/logs?n=4000", headers=auth, timeout=5)
        self.assertEqual(served.status_code, 200, served.text)
        printed = self.stop_and_read_output()

        # The capture is not empty: the calls above are in it.
        self.assertIn("/relay/phone/health", printed)
        self.assertIn("ticket=[redacted]", printed)
        self.assertRegex(printed, r"relay owner=\S+ lease=pl-\S+ kind=phone verb=POST adb/install")
        self.assertIn("relay owner=", served.text)

        places = {"stdout+stderr": printed, "GET /logs": served.text, "relay answers": "\n".join(bodies)}
        secrets = {"ORCH_API_TOKEN": FAKE_ORCH_TOKEN, "ORCH_CONTROL_API_TOKEN": FAKE_CONTROL_TOKEN,
                   "the session's ticket": first, "the minted ticket": second}
        for where, text in places.items():
            for name, value in secrets.items():
                self.assertNotIn(value, text, f"{name} appears in {where}")
            self.assertIsNone(re.search(r"ort_[A-Za-z0-9_-]{20,}", text), f"a ticket appears in {where}")
        # What the phone was sent carries the Control API token (that is its job) and never a ticket.
        for c in self.calls:
            self.assertNotIn("ort_", json.dumps(c["headers"]) + c["query"])


if __name__ == "__main__":
    unittest.main()
