#!/usr/bin/env python3
"""Six faults the CPL1b rung found around the phone relay and left (rung CPL1c).

What a phone is sent must not be readable afterwards, in the log or in a
stored record, and a phone that fails must get a plain answer:

  1. Key codes: a navigation key is logged by name, any other key as `<key>`,
     so text typed key by key cannot be read back from the log.
  2. Shell commands: the log names the program and the length, never the
     arguments.
  3. `GET /operations/<id>` and `GET /procedures/<id>` (and the record in
     memory) never hold the request's password or typed text.
  4. A phone that answers an error, answers garbage, refuses the connection
     or times out on `/phones/<id>/*` gets a JSON answer with a code and an
     audit line, not a 500 page and a traceback.
  5. A phone's `success: false` error string is logged capped, with what the
     step sent masked.
  6. Query values on `/relay/phone/*` stay out of the access log.

The stubs and the two base cases come from tests/test_phone_relay.py. Everything
is offline: fake owners, fake tokens, fake typed text, loopback servers only.
"""

import json
import logging
import os
import re
import socket
import time
import unittest
from urllib.parse import urlparse

import requests
import simple_websocket
from flask import Response, jsonify, request

from orchestrator import browser_pool as bp
from orchestrator import cloudphone_logging as cpl
from orchestrator import procedures as proc
from orchestrator import server as orch
from orchestrator.cloudphone_logging import recent_logs, redact
from tests import test_phone_relay as base
from tests.fixtures.isolation_harness import FAKE_ORCH_TOKEN, OWNER_A
from tests.test_relay_hardening import repoint

AUTH = {"Authorization": f"Bearer {FAKE_ORCH_TOKEN}"}
NAVIGATION = {3: "HOME", 4: "BACK", 61: "TAB", 66: "ENTER", 67: "DEL"}
LOGGED_KEY = re.compile(r"'(?:keycode|key)': ('[^']*'|[^,}\s]+)")


def letter_codes(word):
    """Android key codes for lower-case letters: KEYCODE_A is 29."""
    return [29 + ord(c) - ord("a") for c in word]


def logged_keys(text):
    return [value.strip("'") for value in LOGGED_KEY.findall(text)]


def lease_on(case, base_url):
    lease = requests.post(base_url + "/sessions", headers=AUTH, timeout=10,
                          json={"owner_user_id": OWNER_A, "ttl_seconds": 600}).json()
    return lease, {"X-Orch-Ticket": lease["ticket"]}, lease["session"]["instance_id"]


def post_ok(case, url, body, headers):
    r = requests.post(url, json=body, headers=headers, timeout=15)
    case.assertLess(r.status_code, 300, (url, r.text))
    return r


def wait_done(case, base_url, kind, op_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        record = requests.get(f"{base_url}/{kind}/{op_id}", headers=AUTH, timeout=5,
                              params={"owner_user_id": OWNER_A}).json()  # the runs here are made for OWNER_A
        if record["status"] not in ("queued", "running"):
            return record
        time.sleep(0.05)
    case.fail(f"{kind}/{op_id} did not finish")


# ---------------------------------------------------------------------------
# 1 and 2. redact(): key codes and shell commands
# ---------------------------------------------------------------------------

class RedactKeysAndCommands(unittest.TestCase):
    def test_navigation_keys_are_named_and_every_other_key_is_not(self):
        named = {3: "HOME", 4: "BACK", 19: "DPAD_UP", 20: "DPAD_DOWN", 21: "DPAD_LEFT", 22: "DPAD_RIGHT",
                 23: "DPAD_CENTER", 24: "VOLUME_UP", 25: "VOLUME_DOWN", 26: "POWER", 61: "TAB", 66: "ENTER",
                 67: "DEL", 82: "MENU", 84: "SEARCH", 92: "PAGE_UP", 93: "PAGE_DOWN", 111: "ESCAPE",
                 112: "FORWARD_DEL", 122: "MOVE_HOME", 123: "MOVE_END", 160: "NUMPAD_ENTER", 164: "VOLUME_MUTE",
                 187: "APP_SWITCH", 223: "SLEEP", 224: "WAKEUP"}
        for code, name in named.items():
            self.assertEqual(redact({"type": "key", "keycode": code}), {"type": "key", "keycode": name})
            self.assertEqual(redact({"type": "key", "keycode": str(code)})["keycode"], name)
        for spelled in ("enter", "ENTER", "KEYCODE_ENTER", "keycode_enter"):
            self.assertEqual(redact({"action": "key", "key": spelled})["key"], "ENTER")
        # Digits, letters, punctuation, space, the number pad: whatever puts a character in a field.
        printable = (list(range(7, 19)) + list(range(29, 57)) + [62] + list(range(68, 78)) + [81]
                     + [c for c in range(144, 164) if c != 160])
        for code in printable:
            self.assertEqual(redact({"type": "key", "keycode": code})["keycode"], "<key>", code)
            self.assertEqual(redact({"type": "key", "keycode": str(code)})["keycode"], "<key>", code)
        # Not on the list means not shown: a letter by name, a modifier, an unknown code.
        for value in ("a", "Z", "KEYCODE_A", "keycode_7", "space", 59, 9999, -1, "fake-key-name", 6.5, True):
            self.assertEqual(redact({"action": "key", "key": value})["key"], "<key>", value)
            self.assertEqual(redact({"type": "key", "keycode": value})["keycode"], "<key>", value)
        # Nested the way a job and a procedure carry them; everything else is still shown.
        self.assertEqual(redact({"type": "device_input", "payload": {"type": "key", "keycode": 45}}),
                         {"type": "device_input", "payload": {"type": "key", "keycode": "<key>"}})
        self.assertEqual(redact({"steps": [{"action": "key", "keycode": 4}, {"action": "key", "keycode": 30}]}),
                         {"steps": [{"action": "key", "keycode": "BACK"}, {"action": "key", "keycode": "<key>"}]})
        tap = {"type": "tap", "x": 12, "y": 34, "keycode": None}
        self.assertEqual(redact(tap), tap)

    def test_a_shell_command_is_logged_as_its_program_and_length(self):
        typed = "input text fake-typed-shell"
        self.assertEqual(redact({"command": typed}), {"command": f"<input, {len(typed)} chars>"})
        broadcast = "am broadcast -a com.fake.SET --es password fake-pass-shell"
        self.assertEqual(redact({"type": "adb_shell", "payload": {"command": broadcast}}),
                         {"type": "adb_shell", "payload": {"command": f"<am, {len(broadcast)} chars>"}})
        self.assertEqual(redact({"action": "shell", "command": "/system/bin/input keyevent 66"}),
                         {"action": "shell", "command": "</system/bin/input, 29 chars>"})
        self.assertEqual(redact({"cmd": "  pm list packages"})["cmd"], "<pm, 18 chars>")
        # A first word that is not a plain program name is not shown either.
        for command in ("PASS=fake-pass-shell input text x", "'fake quoted' x", "fake$(id)", "x" * 80 + " y", "",
                        "   "):
            self.assertEqual(redact({"command": command})["command"], f"<?, {len(command)} chars>", command)
        self.assertEqual(redact({"command": ["input", "text", "fake-typed-shell"]})["command"], "<input, 3 args>")
        self.assertEqual(redact({"command": None}), {"command": None})
        self.assertNotIn("fake", json.dumps(redact({"steps": [{"action": "shell", "command": typed}]})))


# ---------------------------------------------------------------------------
# 1. Key codes: a real process at DEBUG
# ---------------------------------------------------------------------------

class KeyByKeyTypingStaysOutOfTheLogs(base.RealOrchestratorCase):
    """A real orchestrator process at DEBUG; fake words typed one key at a time through every route that carries keys."""

    def test_printable_keys_are_not_in_the_log_and_navigation_keys_are(self):
        base_url = self.start()
        lease, ticket, inst = lease_on(self, base_url)
        words = {"stream": "zqxjk", "phones-input": "vwyzq", "phones-jobs": "kjxqz", "operation": "qzjxv",
                 "procedure": "xvkqj"}
        codes = {name: letter_codes(word) for name, word in words.items()}

        ws = simple_websocket.Client.connect(lease["relay"]["phone_stream_url"], headers=ticket)
        try:
            json.loads(ws.receive(timeout=5))
            for code in codes["stream"] + [4, 3, 66]:
                ws.send(json.dumps({"type": "key", "keycode": code}))
            time.sleep(0.6)
        finally:
            ws.close()
        for code in codes["phones-input"] + [66]:
            post_ok(self, f"{base_url}/phones/{inst}/input", {"type": "key", "keycode": code}, AUTH)
        for letter in "ab":
            post_ok(self, f"{base_url}/phones/{inst}/ui", {"action": "key", "key": letter}, AUTH)
        post_ok(self, f"{base_url}/phones/{inst}/ui", {"action": "key", "key": "back"}, AUTH)
        for code in codes["phones-jobs"]:
            post_ok(self, f"{base_url}/phones/{inst}/jobs",
                    {"type": "device_input", "payload": {"type": "key", "keycode": code}}, AUTH)
        op = post_ok(self, f"{base_url}/operations", {"instance_id": inst, "owner_user_id": OWNER_A, "steps": [
            {"action": "key", "keycode": code} for code in codes["operation"] + [66]]}, AUTH).json()["operation_id"]
        post_ok(self, f"{base_url}/procedures", {"instance_id": inst, "owner_user_id": OWNER_A, "sync": True, "steps": [
            {"action": "key", "keycode": code} for code in codes["procedure"] + [4]]}, AUTH)
        self.assertEqual(wait_done(self, base_url, "operations", op)["status"], "done")

        served = requests.get(base_url + "/logs?n=4000", headers=AUTH, timeout=5)
        self.assertEqual(served.status_code, 200, served.text)
        printed = self.stop_and_read_output()

        # Not vacuous: the phone was sent every key.
        sent = [c["json"].get("keycode") for c in self.calls if c["path"] == "/device/input"]
        for name, wanted in codes.items():
            if name != "phones-jobs":
                for code in wanted:
                    self.assertIn(code, sent, f"a key typed through {name} never reached the phone")
        self.assertEqual(len([c for c in self.calls if c["path"] == "/jobs"]), len(codes["phones-jobs"]))

        for where, text in {"stdout+stderr": printed, "GET /logs": served.text}.items():
            shown = logged_keys(text)
            leaked = sorted(set(shown) - {"<key>"} - set(NAVIGATION.values()))
            self.assertFalse(leaked, f"key codes that are not navigation keys are in {where}: {leaked}")
            self.assertGreaterEqual(shown.count("<key>"), sum(len(c) for c in codes.values()),
                                    f"the key events are not in {where}")
            for name in ("BACK", "HOME", "ENTER"):
                self.assertIn(f"'keycode': '{name}'", text, f"the {name} key is not named in {where}")
            self.assertIn("'key': 'BACK'", text, f"a key named by the caller is not in {where}")
            self.assertRegex(text, r"Control POST \S+/device/input payload=\{'type': 'key', 'keycode': '<key>'\}")
            self.assertIn("verb=input.key", text, f"the audit line for a key is not in {where}")


# ---------------------------------------------------------------------------
# 2. Shell commands: a real process at DEBUG
# ---------------------------------------------------------------------------

class ShellCommandsStayOutOfTheLogs(base.RealOrchestratorCase):
    def test_arguments_of_a_shell_command_never_reach_the_log(self):
        base_url = self.start()
        lease, ticket, inst = lease_on(self, base_url)
        api = lease["relay"]["phone_api_url"]
        commands = {
            "phones-jobs": "input text fake-shell-01-jobs",
            "phones-jobs-broadcast": "am broadcast -a com.fake.SET --es password fake-shell-02-broadcast",
            "procedure-shell": "input text fake-shell-03-procedure",
            "relay-adb-shell": "input text fake-shell-04-relay",
        }
        for name in ("phones-jobs", "phones-jobs-broadcast"):
            post_ok(self, f"{base_url}/phones/{inst}/jobs",
                    {"type": "adb_shell", "payload": {"command": commands[name]}}, AUTH)
        post_ok(self, f"{base_url}/procedures", {"instance_id": inst, "owner_user_id": OWNER_A, "sync": True, "steps": [
            {"action": "shell", "command": commands["procedure-shell"]}]}, AUTH)
        post_ok(self, f"{api}/adb/shell", {"command": commands["relay-adb-shell"]}, ticket)

        served = requests.get(base_url + "/logs?n=4000", headers=AUTH, timeout=5)
        self.assertEqual(served.status_code, 200, served.text)
        printed = self.stop_and_read_output()

        reached = json.dumps([c["json"] for c in self.calls])
        for name, command in commands.items():
            self.assertIn(command, reached, f"the command sent through {name} never reached the phone")

        places = {"stdout+stderr": (printed, printed.splitlines()),
                  "GET /logs": (served.text, [line["msg"] for line in served.json()["logs"]])}
        for where, (text, lines) in places.items():
            leaks = [name for name, command in commands.items()
                     if command in text or command.split(" ", 1)[1] in text]
            self.assertFalse(leaks, f"shell command arguments are in {where}: {leaks}")
            self.assertNotIn("fake-shell-", text, f"shell command arguments are in {where}")
            # The lines are still there: the program and the length of the command.
            n = len(commands["phones-jobs"])
            self.assertRegex(text, r"Control POST \S+/jobs payload=\{'type': 'adb_shell', 'payload': "
                                   r"\{'command': '<input, %d chars>'\}\}" % n, where)
            self.assertIn("'command': '<am, %d chars>'" % len(commands["phones-jobs-broadcast"]), text, where)
            self.assertRegex(text, r"Control POST \S+/adb/shell payload=\{'command': '<input, %d chars>'\}"
                             % len(commands["procedure-shell"]), where)
            # The audit trail names the verb, never the command.
            audit = [line for line in lines if "relay owner=" in line]
            self.assertTrue([line for line in audit if "verb=POST adb/shell" in line], where)
            for line in audit:
                self.assertNotRegex(line, r"input text|am broadcast|--es", where)


# ---------------------------------------------------------------------------
# 3. Stored operations and procedures
# ---------------------------------------------------------------------------

FAKE_USER = "fake-user-at-rest@example.test"
FAKE_PASS = "fake-pass-at-rest-0001"
FAKE_TYPED = "fake-typed-at-rest-0002"


class StoredRecordsHoldNoPassword(base.PhoneRelayCase):
    """`GET /operations/<id>` and `GET /procedures/<id>` while a run is in flight and after it."""

    def setUp(self):
        super().setUp()
        self.inst = self.pa["session"]["instance_id"]
        self.echo = False

        def answer():
            body = request.get_json(silent=True)
            if self.echo and request.path == "/device/input" and isinstance(body, dict):
                # A phone that says back what it was sent, in its answer and in an error string.
                self.calls.append({"method": request.method, "path": request.path, "json": body})
                return jsonify({"success": body.get("text") != FAKE_PASS, "status": "healthy", "echo": body,
                                "error": f"cannot type {body.get('text')} into the field"})
            return None

        self.stub_app.before_request(answer)

    def typed_on_the_phone(self):
        return [c["json"].get("text") for c in self.calls
                if c["path"] == "/device/input" and (c["json"] or {}).get("type") == "text"]

    def follow(self, kind, op_id):
        """Every answer `GET /<kind>/<id>` gives until the run is over, as text."""
        seen, statuses = [], []
        deadline = time.time() + 15
        while time.time() < deadline:
            r = requests.get(f"{self.h.base}/{kind}/{op_id}", headers=self.h.headers(), timeout=5,
                             params={"owner_user_id": OWNER_A})
            self.assertEqual(r.status_code, 200, r.text)
            seen.append(r.text)
            statuses.append(r.json()["status"])
            if statuses[-1] not in ("queued", "running"):
                return seen, statuses, r.json()
            time.sleep(0.03)
        self.fail(f"{kind}/{op_id} did not finish")

    def assert_clean(self, what, *texts):
        for text in texts:
            for name, value in (("the password", FAKE_PASS), ("the user name", FAKE_USER),
                                ("typed text", FAKE_TYPED)):
                self.assertNotIn(value, text, f"{name} is in {what}")

    def at_rest(self, op_id):
        with orch._ops_lock:
            return json.dumps(orch._ops[op_id], default=str)

    def test_a_login_operation_never_returns_or_keeps_its_password(self):
        queued = requests.post(f"{self.h.base}/operations", headers=self.h.headers(), timeout=5, json={
            "instance_id": self.inst, "owner_user_id": OWNER_A, "operation": "login", "app_package": "com.fake.app",
            "login": {"username": FAKE_USER, "password": FAKE_PASS}})
        self.assertEqual(queued.status_code, 202, queued.text)
        op_id = queued.json()["operation_id"]
        seen, statuses, final = self.follow("operations", op_id)
        self.assertIn("running", statuses, "no GET saw the operation while it ran: the check below would be vacuous")
        self.assert_clean("an answer of GET /operations/<id>", queued.text, *seen)
        self.assert_clean("the stored operation", self.at_rest(op_id))
        # The operation still works: the phone was typed the real user name and password.
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(self.typed_on_the_phone(), [FAKE_USER, FAKE_PASS])
        # The record still says what was asked for and what ran.
        self.assertEqual(final["payload"]["app_package"], "com.fake.app")
        self.assertEqual(final["payload"]["login"]["password"], "***")
        ran = [s for s in final["result"]["steps"] if s["action"] == "input_text"]
        self.assertEqual([s["text"] for s in ran], [f"<{len(FAKE_USER)} chars>", f"<{len(FAKE_PASS)} chars>"])
        self.assertEqual(len(final["result"]["results"]), len(final["result"]["steps"]))

    def test_an_operation_with_steps_never_returns_or_keeps_its_typed_text(self):
        queued = requests.post(f"{self.h.base}/operations", headers=self.h.headers(), timeout=5, json={
            "instance_id": self.inst, "owner_user_id": OWNER_A, "steps": [
                {"action": "sleep_ms", "duration": 400},
                {"action": "input_text", "text": FAKE_TYPED},
                {"action": "tap", "x": 5, "y": 6}]})
        op_id = queued.json()["operation_id"]
        seen, statuses, final = self.follow("operations", op_id)
        self.assertIn("running", statuses)
        self.assert_clean("an answer of GET /operations/<id>", *seen)
        self.assert_clean("the stored operation", self.at_rest(op_id))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(self.typed_on_the_phone(), [FAKE_TYPED])
        self.assertEqual(final["payload"]["steps"][1], {"action": "input_text", "text": f"<{len(FAKE_TYPED)} chars>"})
        self.assertEqual(final["payload"]["steps"][2], {"action": "tap", "x": 5, "y": 6})

    def test_a_procedure_login_never_returns_or_keeps_its_password(self):
        body = {"instance_id": self.inst, "owner_user_id": OWNER_A, "app_package": "com.fake.app",
                "login": {"username": FAKE_USER, "password": FAKE_PASS}}
        # sync: the finished record is the answer to the POST itself.
        done = requests.post(f"{self.h.base}/procedures", headers=self.h.headers(), timeout=15,
                             json={**body, "sync": True})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(done.json()["status"], "done", done.text)
        self.assert_clean("the answer of a sync POST /procedures", done.text)
        self.assert_clean("the stored procedure", self.at_rest(done.json()["id"]))
        self.assertEqual(done.json()["payload"]["login"]["password"], "***")
        self.assertEqual(self.typed_on_the_phone(), [FAKE_USER, FAKE_PASS])
        # queued: followed while it runs.
        self.calls.clear()
        queued = requests.post(f"{self.h.base}/procedures", headers=self.h.headers(), timeout=5, json=body)
        self.assertEqual(queued.status_code, 202, queued.text)
        seen, statuses, final = self.follow("procedures", queued.json()["procedure_id"])
        self.assertIn("running", statuses)
        self.assert_clean("an answer of GET /procedures/<id>", queued.text, *seen)
        self.assert_clean("the stored procedure", self.at_rest(queued.json()["procedure_id"]))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(self.typed_on_the_phone(), [FAKE_USER, FAKE_PASS])

    def test_a_procedure_with_steps_never_returns_or_keeps_its_typed_text(self):
        queued = requests.post(f"{self.h.base}/procedures", headers=self.h.headers(), timeout=5, json={
            "instance_id": self.inst, "owner_user_id": OWNER_A, "steps": [
                {"action": "wait", "duration_ms": 400},
                {"action": "type", "text": FAKE_TYPED},
                {"action": "key", "keycode": 66},
                {"action": "key", "keycode": 45},
                {"action": "shell", "command": f"input text {FAKE_TYPED}"}]})
        op_id = queued.json()["procedure_id"]
        seen, statuses, final = self.follow("procedures", op_id)
        self.assertIn("running", statuses)
        self.assert_clean("an answer of GET /procedures/<id>", *seen)
        self.assert_clean("the stored procedure", self.at_rest(op_id))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(self.typed_on_the_phone(), [FAKE_TYPED])
        self.assertEqual(final["payload"]["steps"], [
            {"action": "wait", "duration_ms": 400},
            {"action": "type", "text": f"<{len(FAKE_TYPED)} chars>"},
            {"action": "key", "keycode": "ENTER"},
            {"action": "key", "keycode": "<key>"},
            {"action": "shell", "command": f"<input, {len(FAKE_TYPED) + 11} chars>"}])
        self.assertEqual([s["status"] for s in final["result"]["steps"]], ["ok"] * 5)
        sent = [c["json"] for c in self.calls if c["method"] == "POST" and c["json"]]
        self.assertIn({"type": "key", "keycode": 45}, sent)
        self.assertIn({"command": f"input text {FAKE_TYPED}"}, sent)

    def test_a_phone_that_echoes_the_password_does_not_put_it_in_the_record(self):
        self.echo = True
        login = {"instance_id": self.inst, "owner_user_id": OWNER_A, "app_package": "com.fake.app",
                 "login": {"username": FAKE_USER, "password": FAKE_PASS}}
        op_id = requests.post(f"{self.h.base}/operations", headers=self.h.headers(), timeout=5,
                              json={**login, "operation": "login"}).json()["operation_id"]
        seen, _, final = self.follow("operations", op_id)
        self.assertEqual(final["status"], "done", final)
        for text in seen + [self.at_rest(op_id)]:
            self.assertNotIn(FAKE_PASS, text, "a password the phone echoed is in the operation's record")
        # What the phone answered is otherwise kept: the echo of the user name step is still its answer.
        self.assertIn("cannot type", json.dumps(final["result"]["results"]))
        # The procedure runner stops at the step the phone refused (the password) and stores its error string.
        login["login"]["password_label"] = "fake-label-at-rest"
        failed = requests.post(f"{self.h.base}/procedures", headers=self.h.headers(), timeout=15,
                               json={**login, "sync": True})
        self.assertEqual(failed.json()["status"], "failed", failed.text)
        for text in (failed.text, self.at_rest(failed.json()["id"])):
            self.assertNotIn(FAKE_PASS, text, "a password the phone echoed is in the procedure's record")
        record = failed.json()
        self.assertEqual(record["error"], "cannot type <redacted> into the field")
        refused = record["result"]["steps"][record["result"]["failed_index"]]
        self.assertEqual(refused["result"]["echo"], {"type": "text", "text": "<redacted>"})
        self.assertEqual(refused["result"]["error"], "cannot type <redacted> into the field")
        # Only the password is replaced: the label of the password field is the phone's answer, as it was sent.
        self.assertEqual(record["result"]["steps"][4]["result"]["echo"],
                         {"type": "tap_label", "label": "fake-label-at-rest"})
        self.assertEqual(self.typed_on_the_phone().count(FAKE_PASS), 2, "the phone was not sent the real password")


class AFailedOperationsErrorHoldsNoPassword(base.PhoneRelayCase):
    def test_an_error_string_that_repeats_the_password_is_stored_without_it(self):
        # The only way a password gets into an exception here: an app package equal to it, in the URL of a phone
        # that answers an error.
        def broken():
            return (jsonify({"success": False}), 500) if request.path.startswith("/apps/") else None

        self.stub_app.before_request(broken)
        op_id = requests.post(f"{self.h.base}/operations", headers=self.h.headers(), timeout=5, json={
            "instance_id": self.pa["session"]["instance_id"], "owner_user_id": OWNER_A, "operation": "login",
            "app_package": FAKE_PASS,
            "login": {"username": FAKE_USER, "password": FAKE_PASS}}).json()["operation_id"]
        final = wait_done(self, self.h.base, "operations", op_id)
        self.assertEqual(final["status"], "failed", final)
        self.assertIn("/apps/<redacted>/start", final["error"])
        self.assertNotIn(FAKE_PASS, final["error"])


class NothingTypedIsInTheStateFile(base.RealOrchestratorCase):
    """A guard: operations and procedures are kept in memory, so the state file never held them."""

    def test_a_finished_login_leaves_no_password_on_disk(self):
        base_url = self.start()
        lease, _, inst = lease_on(self, base_url)
        login = {"instance_id": inst, "owner_user_id": OWNER_A, "app_package": "com.fake.app",
                 "login": {"username": FAKE_USER, "password": FAKE_PASS}}
        op = post_ok(self, f"{base_url}/operations", {**login, "operation": "login"}, AUTH).json()["operation_id"]
        post_ok(self, f"{base_url}/procedures", {**login, "sync": True}, AUTH)
        post_ok(self, f"{base_url}/procedures", {"instance_id": inst, "owner_user_id": OWNER_A, "sync": True, "steps": [
            {"action": "type", "text": FAKE_TYPED}]}, AUTH)
        self.assertEqual(wait_done(self, base_url, "operations", op)["status"], "done")
        self.stop_and_read_output()
        self.assertEqual([c["json"]["text"] for c in self.calls if (c["json"] or {}).get("type") == "text"].count(
            FAKE_PASS), 2)
        files = [name for name in os.listdir(self.tmp) if name.startswith("s.sqlite3")]
        self.assertIn("s.sqlite3", files)
        on_disk = b""
        for name in files:
            with open(os.path.join(self.tmp, name), "rb") as fh:
                on_disk += fh.read()
        self.assertIn(inst.encode(), on_disk, "the state file is empty: the check below would be vacuous")
        for name, value in (("the password", FAKE_PASS), ("the user name", FAKE_USER), ("typed text", FAKE_TYPED)):
            self.assertNotIn(value.encode(), on_disk, f"{name} is in the state file")


# ---------------------------------------------------------------------------
# 4. /phones/<id>/* when the phone fails
# ---------------------------------------------------------------------------

FAKE_SENT = "fake-typed-phones-0003"


def phone_routes(inst):
    """(method, path, body, the audit verb) for every route that calls the phone."""
    return [
        ("GET", f"/phones/{inst}/status", None, "GET phones/status"),
        ("GET", f"/phones/{inst}/health", None, "GET phones/health"),
        ("POST", f"/phones/{inst}/input", {"type": "text", "text": FAKE_SENT}, "POST phones/input"),
        ("GET", f"/phones/{inst}/screenshot", None, "GET phones/screenshot"),
        ("POST", f"/phones/{inst}/jobs", {"type": "adb_shell", "payload": {"command": f"input text {FAKE_SENT}"}},
         "POST phones/jobs"),
        ("GET", f"/phones/{inst}/jobs/job-fake-1", None, "GET phones/jobs"),
        ("POST", f"/phones/{inst}/ui", {"action": "text", "text": FAKE_SENT}, "POST phones/ui"),
        ("GET", f"/phones/{inst}/appium", None, "GET phones/appium"),
        ("GET", f"/phones/{inst}/vnc", None, "GET phones/vnc"),
        ("GET", f"/phones/{inst}/logs?type=ADB&n=5", None, "GET phones/logs"),
    ]


def failing_phone(state):
    """A `before_request` hook: the stub phone misbehaves as `state["mode"]` says, echoing what it was sent."""
    def misbehave():
        mode = state.get("mode")
        sent = request.get_data(as_text=True)
        state.setdefault("got", []).append((request.path, request.get_json(silent=True)))
        if mode in ("500", "404"):
            return jsonify({"success": False, "error": f"the phone broke on {sent}"}), int(mode)
        if mode in ("401", "403"):
            return jsonify({"success": False, "error": "Unauthorized", "code": "auth_invalid"}), int(mode)
        if mode == "garbage":
            return Response(f"<html>not json at all {sent}</html>", status=200, content_type="text/html")
        if mode == "slow":
            time.sleep(state["delay"])
        return None
    return misbehave


class _Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


class PhoneRoutesAnswerAFailingPhone(base.PhoneRelayCase):
    EXPECTED = {
        "500": (502, "upstream_error"),
        "404": (502, "upstream_error"),
        "garbage": (502, "upstream_error"),
        "401": (502, "upstream_auth"),
        "403": (502, "upstream_auth"),
        "refused": (502, "upstream_unreachable"),
        "slow": (504, "upstream_timeout"),
    }

    def setUp(self):
        super().setUp()
        self.inst = self.pa["session"]["instance_id"]
        self.state = {"mode": None, "delay": 1.0}
        self.stub_app.before_request(failing_phone(self.state))
        self._timeout = orch.ORCH_API_TIMEOUT
        self.unhandled = _Records()
        orch.app.logger.addHandler(self.unhandled)
        orch._audit.lines.clear()

    def tearDown(self):
        orch.app.logger.removeHandler(self.unhandled)
        orch.ORCH_API_TIMEOUT = self._timeout
        super().tearDown()

    def call(self, method, path, body):
        return requests.request(method, self.h.base + path, json=body, headers=self.h.headers(), timeout=10)

    def test_a_working_phone_is_audited_too(self):
        for method, path, body, verb in phone_routes(self.inst):
            orch._audit.lines.clear()
            r = self.call(method, path, body)
            self.assertLess(r.status_code, 300, (method, path, r.text))
            self.assertEqual(r.json()["phone"], self.adb_a, "the answer is not the phone's")
            lines = list(orch._audit.lines)
            self.assertEqual([(l["verb"], l["ok"], l["kind"]) for l in lines], [(verb, True, "phone")], path)
            self.assertEqual((lines[0]["owner"], lines[0]["lease"]),
                             (bp.owner_token(OWNER_A), self.pa["session"]["lease_id"]))
        self.assertNotIn(FAKE_SENT, json.dumps(list(orch._audit.lines)) + json.dumps(recent_logs(n=4000)))

    def test_each_failure_is_a_json_answer_with_a_code_and_an_audit_line(self):
        for mode, (status, code) in self.EXPECTED.items():
            self.state["mode"] = mode
            orch.ORCH_API_TIMEOUT = 0.3 if mode == "slow" else self._timeout
            if mode == "refused":
                repoint(self.pa, f"http://127.0.0.1:{base._free_port()}")  # nothing listens there
            else:
                repoint(self.pa, self.stub.url)
            for method, path, body, verb in phone_routes(self.inst):
                why = f"{method} {path} with the phone in mode {mode}"
                orch._audit.lines.clear()
                del self.unhandled.records[:]
                t0 = time.time()
                r = self.call(method, path, body)
                took = time.time() - t0
                self.assertEqual(r.status_code, status, (why, r.text[:300]))
                self.assertTrue(r.headers.get("Content-Type", "").startswith("application/json"), (why, r.text[:300]))
                answer = r.json()
                self.assertEqual(answer["code"], code, why)
                self.assertTrue(answer.get("error"), why)
                self.assertNotIn(FAKE_SENT, r.text, f"{why}: the answer repeats what was sent")
                self.assertNotIn("not json at all", r.text, f"{why}: the answer repeats the phone's body")
                if mode in ("500", "404"):
                    self.assertEqual(answer["upstream_status"], int(mode), why)
                if mode == "slow":
                    self.assertEqual(answer["timeout_seconds"], 0.3, why)
                    self.assertLess(took, 0.9, f"{why}: answered after {took:.2f}s")
                lines = list(orch._audit.lines)
                self.assertEqual([(l["verb"], l["ok"], l["kind"]) for l in lines], [(verb, False, "phone")], why)
                self.assertEqual((lines[0]["owner"], lines[0]["lease"]),
                                 (bp.owner_token(OWNER_A), self.pa["session"]["lease_id"]), why)
                # No unhandled exception, so no traceback.
                self.assertEqual([rec.getMessage() for rec in self.unhandled.records], [], why)
        logged = [l for l in recent_logs("ORC", n=4000) if self.inst in l["msg"] and "code=upstream_" in l["msg"]]
        self.assertEqual({l["level"] for l in logged}, {"ERROR"})
        for code in {c for _, c in self.EXPECTED.values()}:
            self.assertTrue([l for l in logged if f"code={code}" in l["msg"]], f"{code} is not in the ORC log")
        everything = json.dumps(recent_logs(n=4000)) + json.dumps(list(orch._audit.lines))
        self.assertNotIn(FAKE_SENT, everything, "what was sent to a failing phone is in the log")
        self.assertNotIn("not json at all", everything)

    def test_an_unknown_phone_and_an_unleased_phone(self):
        r = self.call("GET", "/phones/no-such-instance/health", None)
        self.assertEqual((r.status_code, r.json()), (404, {"error": "instance not found"}))
        requests.delete(f"{self.h.base}/sessions/{OWNER_A}", headers=self.h.headers(), timeout=5)
        orch._audit.lines.clear()
        self.state["mode"] = "500"
        r = self.call("GET", f"/phones/{self.inst}/health", None)
        self.assertEqual((r.status_code, r.json()["code"]), (502, "upstream_error"), r.text)
        lines = list(orch._audit.lines)
        self.assertEqual([(l["owner"], l["lease"], l["verb"], l["ok"]) for l in lines],
                         [("-", "-", "GET phones/health", False)])


class PhoneRouteFailuresPrintNoTraceback(base.RealOrchestratorCase):
    def test_a_real_process_prints_one_error_line_and_no_traceback(self):
        state = {"mode": None, "delay": 2.5}
        self.stub_app.before_request(failing_phone(state))
        base_url = self.start({"ORCH_API_TIMEOUT": "1"})
        lease, _, inst = lease_on(self, base_url)
        typed = {mode: f"fake-typed-fail-{mode}" for mode in ("500", "garbage", "slow", "refused")}
        expected = PhoneRoutesAnswerAFailingPhone.EXPECTED
        for mode in ("500", "garbage", "slow", "refused"):
            state["mode"] = mode
            if mode == "refused":
                self.stub.close()
                time.sleep(0.3)
            r = requests.post(f"{base_url}/phones/{inst}/input", json={"type": "text", "text": typed[mode]},
                              headers=AUTH, timeout=10)
            self.assertEqual((r.status_code, r.json()["code"]), expected[mode], (mode, r.text[:300]))
        served = requests.get(base_url + "/logs?n=4000", headers=AUTH, timeout=5)
        printed = self.stop_and_read_output()
        self.assertEqual([body["text"] for path, body in state["got"] if path == "/device/input"],
                         [typed["500"], typed["garbage"], typed["slow"]], "the phone was not sent the text")
        for where, text in {"stdout+stderr": printed, "GET /logs": served.text}.items():
            self.assertNotIn("Traceback", text, f"a traceback is in {where}")
            self.assertNotIn("fake-typed-fail-", text, f"what was sent to a failing phone is in {where}")
            self.assertNotIn("not json at all", text, f"the phone's body is in {where}")
            failed = re.findall(r"relay owner=\S+ lease=pl-\S+ kind=phone verb=POST phones/input ms=\S+ ok=false", text)
            self.assertEqual(len(failed), 4, f"one audit line per failed call is not in {where}")
            for code in ("upstream_error", "upstream_timeout", "upstream_unreachable"):
                self.assertRegex(text, r"Phone call failed instance=%s verb=POST phones/input code=%s" % (inst, code),
                                 where)
        self.assertEqual(len(re.findall(r"\[ERROR\] Phone call failed instance=", printed)), 4)


# ---------------------------------------------------------------------------
# 5. A phone's error string in the procedure runner's log
# ---------------------------------------------------------------------------

class _Lines:
    """A logger stand-in that keeps every formatted line."""

    def __init__(self):
        self.lines = []

    def _keep(self, level, msg, *args, **kwargs):
        self.lines.append(f"{level} {msg % args if args else msg}")

    def info(self, msg, *args, **kwargs):
        self._keep("INFO", msg, *args)

    def error(self, msg, *args, **kwargs):
        self._keep("ERROR", msg, *args)

    def exception(self, msg, *args, **kwargs):
        import traceback
        self._keep("ERROR", msg, *args)
        self.lines.append(traceback.format_exc())


class _Refusing(proc.SurfaceAdapter):
    name = proc.MOBILE
    capabilities = frozenset({"type", "shell", "key"})

    def execute(self, action, step, context):
        sent = step.get("text") or step.get("command")
        if step.get("raise"):
            raise RuntimeError(f"the driver refused {sent}")
        return {"success": False, "error": f"cannot type {sent} into the field; " + "detail " * 200}


class ProcedureRunnerMasksAPhonesError(unittest.TestCase):
    def run_one(self, step):
        log = _Lines()
        outcome = proc.run_procedure([step], {proc.MOBILE: _Refusing()}, logger=log)
        self.assertEqual(outcome["status"], "failed")
        return "\n".join(log.lines), outcome

    def test_a_refused_step_is_logged_capped_and_without_what_it_sent(self):
        for step in ({"action": "type", "text": "fake-typed-runner-0004"},
                     {"action": "shell", "command": "input text fake-typed-runner-0005"}):
            logged, outcome = self.run_one(step)
            sent = step.get("text") or step.get("command")
            self.assertNotIn("fake-typed-runner", logged, "the phone's echo of what was typed is in the log")
            self.assertNotIn(sent, logged)
            line = [l for l in logged.splitlines() if "failed" in l]
            self.assertEqual(len(line), 1, logged)
            self.assertRegex(line[0], r"^ERROR step 0 \(%s on mobile\) failed: cannot type <redacted> into the field"
                             % step["action"])
            self.assertRegex(line[0].split("failed: ", 1)[1], r"^.{240}\.\.\.\(\d+ chars\)$",
                             "the phone's error string is not capped at 240 characters in the log")
            # What the caller is answered is the phone's own string, as before.
            self.assertTrue(outcome["error"].startswith(f"cannot type {sent} into the field"))

    def test_a_step_that_raises_is_logged_without_what_it_sent(self):
        for step in ({"action": "type", "text": "fake-typed-runner-0006", "raise": True},
                     {"action": "shell", "command": "input text fake-typed-runner-0007", "raise": True}):
            logged, _ = self.run_one(step)
            self.assertNotIn("fake-typed-runner", logged, "an exception's echo of what was typed is in the log")
            self.assertRegex(logged, r"ERROR step 0 \(%s on mobile\) raised RuntimeError: the driver refused "
                                     r"<redacted>" % step["action"])

    def test_a_key_that_is_not_a_number_is_not_logged(self):
        log = _Lines()
        adapter = proc.MobileAdapter(control_post=lambda path, payload=None, instance=None: {"success": True})
        outcome = proc.run_procedure([{"action": "key", "keycode": "fake-key-q"}], {proc.MOBILE: adapter}, logger=log)
        self.assertEqual(outcome["status"], "failed")
        self.assertNotIn("fake-key-q", "\n".join(log.lines))


class RefusedStepsStayOutOfTheLogs(base.RealOrchestratorCase):
    def setUp(self):
        super().setUp()
        self.refused = []

        def refuse():
            body = request.get_json(silent=True) or {}
            sent = str(body.get("text") or body.get("command") or "")
            if sent.endswith("-refuse"):
                # 200 with success false: the procedure runner reads and logs the error string.
                self.refused.append(body)
                return jsonify({"success": False, "error": f"cannot type {sent} into the field; " + "detail " * 200,
                                "echo": body})
            return None

        self.stub_app.before_request(refuse)

    def test_a_refused_step_never_puts_what_it_sent_in_the_log(self):
        base_url = self.start()
        _, _, inst = lease_on(self, base_url)
        sent = {"type": "fake-typed-05-type-refuse", "shell": "input text fake-typed-05-shell-refuse"}
        for action, field in (("type", "text"), ("shell", "command")):
            r = post_ok(self, f"{base_url}/procedures", {
                "instance_id": inst, "owner_user_id": OWNER_A, "sync": True,
                "steps": [{"action": action, field: sent[action]}]}, AUTH)
            self.assertEqual(r.json()["status"], "failed", r.text)
        served = requests.get(base_url + "/logs?n=4000", headers=AUTH, timeout=5)
        printed = self.stop_and_read_output()
        reached = json.dumps(self.refused)
        for value in sent.values():
            self.assertIn(value, reached, "the phone was not sent the step")
        for where, text in {"stdout+stderr": printed, "GET /logs": served.text}.items():
            self.assertNotIn("fake-typed-05", text, f"what a refused step sent is in {where}")
            for action in sent:
                self.assertRegex(text, r"step 0 \(%s on mobile\) failed: cannot type <redacted> into the field"
                                 % action, where)
        for line in printed.splitlines():
            if ") failed: " in line:
                self.assertLess(len(line), 360, "the phone's error string is not capped in the log")


# ---------------------------------------------------------------------------
# 6. Query values in the access log
# ---------------------------------------------------------------------------

class MaskQuery(unittest.TestCase):
    def test_named_free_text_values_are_masked_and_names_are_kept(self):
        mask = cpl.mask_query
        self.assertEqual(mask('"GET /phones/i-1/logs?type=ADB&n=5&q=fake-q HTTP/1.1" 200 -'),
                         '"GET /phones/i-1/logs?type=ADB&n=5&q=[redacted] HTTP/1.1" 200 -')
        hidden = ("text", "password", "passwd", "pwd", "clipboard", "code", "otp", "pin", "q", "query", "search",
                  "ticket", "token", "api_token", "auth_token", "secret", "api_key", "authorization", "command",
                  "cmd", "key", "keycode")
        self.assertEqual(mask("GET /x?" + "&".join(f"{name}=fake-{i}" for i, name in enumerate(hidden))
                              + "&keep=o&type=ADB&n=5 HTTP/1.1"),
                         "GET /x?" + "&".join(f"{name}=[redacted]" for name in hidden)
                         + "&keep=o&type=ADB&n=5 HTTP/1.1")
        # A name is read the way the server reads it: decoded, any case.
        self.assertEqual(mask("/x?TEXT=a&te%78t=b&new_password=c&p+q=d"),
                         "/x?TEXT=[redacted]&te%78t=[redacted]&new_password=[redacted]&p+q=d")
        # On the relay every value is the owner's and goes to the phone: all masked, names kept.
        self.assertEqual(mask('"POST /relay/phone/adb/push-raw?path=/sdcard/fake.bin&note=fake&flag HTTP/1.1"'),
                         '"POST /relay/phone/adb/push-raw?path=[redacted]&note=[redacted]&flag HTTP/1.1"')
        self.assertEqual(mask("ws /relay/phone/stream?ticket=ort_fake"), "ws /relay/phone/stream?ticket=[redacted]")
        # The access log decodes quotes and non-ASCII spaces; a value does not end at one.
        self.assertEqual(mask('"GET /x?text=fake%20a"b\'c\u3000d\u00a0e&n=1 HTTP/1.1" 200 -'),
                         '"GET /x?text=[redacted]&n=1 HTTP/1.1" 200 -')
        # A request line the server refused because of a raw space is logged too.
        self.assertEqual(mask("code 400, message Bad request syntax ('GET /x?n=1&text=fake a b HTTP/1.1')"),
                         "code 400, message Bad request syntax ('GET /x?n=1&text=[redacted] HTTP/1.1')")
        self.assertEqual(mask("GET /x?n=fake a&m=2 HTTP/1.1"), "GET /x?n=[redacted]&m=2 HTTP/1.1")
        self.assertEqual(mask("first /a?n=1&q=fake-1 then /b?text=fake-2&m=3 end"),
                         "first /a?n=1&q=[redacted] then /b?text=[redacted]&m=3 end")
        for untouched in ("no query here", "GET /health HTTP/1.1", "what? nothing", 404, None):
            self.assertEqual(mask(untouched), untouched)


class QueryTextStaysOutOfTheAccessLog(base.RealOrchestratorCase):
    def test_query_values_on_the_relay_are_not_in_the_access_log(self):
        base_url = self.start()
        lease, ticket, inst = lease_on(self, base_url)
        api = lease["relay"]["phone_api_url"]
        names = ("text", "password", "clipboard", "code", "q", "query", "search", "note")
        values = {name: f"fake-query-{i:02d}-{name}" for i, name in enumerate(names)}
        query = "&".join(f"{name}={value}" for name, value in values.items())
        encoded = "fake-query-20-encoded-name"
        in_url = "fake-query-21-ticket-in-url"
        phones = "fake-query-22-phones"
        calls = [
            requests.get(f"{api}/ui/dump?{query}", headers=ticket, timeout=5),
            requests.post(f"{api}/ui/text?{query}", headers=ticket, json={}, timeout=5),
            requests.get(f"{api}/ui/dump?ticket={lease['ticket']}&text={in_url}", timeout=5),
            requests.get(f"{base_url}/phones/{inst}/logs?type=ADB&n=5&q={phones}", headers=AUTH, timeout=5),
        ]
        for r in calls:
            self.assertEqual(r.status_code, 200, r.text)
        # A parameter name sent percent-encoded (requests would decode it before sending).
        status, _ = base.raw_request(base_url, "GET", f"/relay/phone/ui/dump?te%78t={encoded}", headers=ticket)
        self.assertEqual(status, 200)
        # Quotes and a non-ASCII space, which the access log prints decoded.
        decoded = "fake-query-23-head%22fake-query-23-quote%27fake-query-23-apos%E3%80%80fake-query-23-tail"
        status, _ = base.raw_request(base_url, "GET", f"/relay/phone/ui/dump?text={decoded}&n=1", headers=ticket)
        self.assertEqual(status, 200)
        # A request line with a raw space: refused by the server (400), and logged.
        u = urlparse(base_url)
        with socket.create_connection((u.hostname, u.port), timeout=5) as s:
            s.sendall(b"GET /relay/phone/ui/dump?text=fake-query-24-head fake-query-24-tail HTTP/1.1\r\n"
                      b"Host: x\r\nConnection: close\r\n\r\n")
            self.assertIn(b" 400 ", s.recv(4096).split(b"\r\n", 1)[0])
        served = requests.get(base_url + "/logs?n=4000", headers=AUTH, timeout=5)
        printed = self.stop_and_read_output()

        # Not vacuous: the phone was sent every value, and the lines are in the capture.
        reached = "\n".join(c["query"] for c in self.calls)
        for value in list(values.values()) + [in_url, phones]:
            self.assertIn(value, reached, "a query value never reached the phone")
        self.assertIn(f"text={encoded}", reached, "the relay did not read the encoded name as `text`")
        self.assertIn("fake-query-23-tail", reached)
        self.assertIn("/relay/phone/ui/dump?", printed)
        self.assertIn("Bad request syntax", printed)

        for where, text in {"stdout+stderr": printed, "GET /logs": served.text}.items():
            self.assertNotIn("fake-query-", text, f"a query value is in {where}")
            self.assertNotIn(lease["ticket"], text, where)
        kept = "&".join(f"{name}=[redacted]" for name in names)
        self.assertIn(f'"GET /relay/phone/ui/dump?{kept} HTTP/1.1" 200', printed)
        self.assertIn(f'"POST /relay/phone/ui/text?{kept} HTTP/1.1" 200', printed)
        # werkzeug decodes the name before it logs the line.
        self.assertIn('"GET /relay/phone/ui/dump?text=[redacted] HTTP/1.1" 200', printed)
        self.assertIn("/relay/phone/ui/dump?ticket=[redacted]&text=[redacted] ", printed)
        # Off the relay a parameter that is not free text is still shown.
        self.assertIn(f'"GET /phones/{inst}/logs?type=ADB&n=5&q=[redacted] HTTP/1.1" 200', printed)
        self.assertRegex(printed, r"Control GET \S+/logs\?type=ADB&n=5&q=\[redacted\]")


if __name__ == "__main__":
    unittest.main()
