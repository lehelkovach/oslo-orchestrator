#!/usr/bin/env python3
"""Rung CPL1d: `POST /operations` and `POST /procedures` run on the caller's owner's phone only.

Before this rung both routes chose a phone with no owner, lease or tenancy
check: a call could name any instance, and a call that named nothing took
whichever phone was idle, whoever's state was on it. The steps are taps, typed
text and a login with a password.

The rule these tests pin (docs/isolation.md, "Operations and procedures"):

  * A call that names an owner (`owner_user_id`, as on `POST /sessions`) runs
    on the phone that owner holds a lease on, and on nothing else. Naming an
    instance or a lease that is not that owner's is answered exactly like
    naming one that does not exist.
  * A call that names no owner may only use a phone that is nobody's: not
    leased, and carrying no owner's state.
  * The record of a run made for an owner is read by naming that owner.

Every mock phone points at one recording stub; `X-Cloud-Phone-Adb` (set by the
orchestrator from the instance record) says which phone a call was for, so the
tests assert on what each phone received. Everything is offline: fake owners,
fake tokens, fake typed text, loopback servers only.
"""

import copy
import json
import re
import time
import unittest
import uuid

import requests
from flask import jsonify, request

from orchestrator import browser_pool as bp
from orchestrator import server as orch
from orchestrator.cloudphone_logging import clear_logs, recent_logs
from tests import test_phone_relay as base
from tests.fixtures.isolation_harness import FAKE_ORCH_TOKEN, Harness, Served
from tests.test_relay_hardening import repoint

OWNER_A = "avery-example"
OWNER_B = "contoso-labs"
FAKE_USER = "fake-user-cpl1d"
FAKE_PASS = "fake-pass-cpl1d-9d1c"
FAKE_TYPED = "fake-typed-cpl1d-41b7"
FAKE_KEY = "fake-typed-key-cpl1d-77e0"        # text sent where a key code belongs
FAKE_ACTION = "fake-typed-action-cpl1d-c2f9"  # text sent where an action belongs
AUTH = {"Authorization": f"Bearer {FAKE_ORCH_TOKEN}"}

LOGIN = {"app_package": "com.fake.app", "login": {"username": FAKE_USER, "password": FAKE_PASS}}
# Every way the two routes make a phone do something: (path, body).
RUNS = {
    "operation, steps": ("/operations", {"steps": [{"action": "input_text", "text": FAKE_TYPED}]}),
    "operation, login": ("/operations", {"operation": "login", **LOGIN}),
    "procedure, queued": ("/procedures", {"steps": [{"action": "type", "text": FAKE_TYPED}]}),
    "procedure, sync": ("/procedures", {"sync": True, "steps": [{"action": "type", "text": FAKE_TYPED}]}),
    "procedure, login": ("/procedures", {"sync": True, **LOGIN}),
}
NOT_FOUND = (404, "phone_not_found")
NO_LEASE = (409, "no_lease")


def named_owner(who):
    return who.get("owner_user_id") or who.get("owner") or who.get("user_id")


class Case(unittest.TestCase):
    """A live orchestrator in mock mode; every mock phone is the one recording stub."""

    MAX_PHONES = 4

    def setUp(self):
        self.h = Harness(max_phones=self.MAX_PHONES)
        self.stub_app, self.calls = base.stub_control_app()
        self.stub = Served(self.stub_app)
        orch.ORCH_MOCK_API_URL = self.stub.url
        orch._ops.clear()

    def tearDown(self):
        orch._ops.clear()
        self.stub.close()
        self.h.close()

    # -- calls ---------------------------------------------------------------
    def lease(self, owner):
        r = self.h.phone_lease(owner)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def release(self, owner):
        r = requests.delete(f"{self.h.base}/sessions/{owner}", headers=AUTH, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)
        return r

    def post(self, path, body):
        return requests.post(self.h.base + path, json=body, headers=AUTH, timeout=20)

    def read(self, path, ident, owner=None):
        return requests.get(f"{self.h.base}{path}/{ident}", headers=AUTH, timeout=10,
                            params={"owner_user_id": owner} if owner else None)

    def run_as(self, name, **who):
        """Make one run and wait for it to end. Returns (the answer to the POST, the final record or None)."""
        path, body = RUNS[name]
        r = self.post(path, {**copy.deepcopy(body), **who})
        answer = r.json() if r.headers.get("Content-Type", "").startswith("application/json") else {}
        ident = answer.get("operation_id") or answer.get("procedure_id")
        if r.status_code == 202 and ident:
            deadline = time.time() + 15
            while time.time() < deadline:
                record = self.read(path, ident, named_owner(who)).json()
                if record.get("status") not in ("queued", "running"):
                    return r, record
                time.sleep(0.03)
            self.fail(f"{name}: {path}/{ident} did not finish")
        return r, (answer if "status" in answer and "id" in answer else None)

    def refused(self, name, who, expected, why):
        """The call is refused with (status, code). Any run it queued instead has ended, so the stub saw it."""
        r, _ = self.run_as(name, **who)
        got = (r.status_code, (r.json() or {}).get("code"))
        self.assertEqual(got, expected, f"{why} [{name}]: {r.text[:300]}")
        return r

    def lands(self, name, who, lease, why):
        """The run is done, and what it typed arrived on the leased phone."""
        before = len(self.typed_on(lease["session"]["adb_connect"]))
        r, record = self.run_as(name, **who)
        self.assertLess(r.status_code, 300, f"{why} [{name}]: {r.text[:300]}")
        self.assertEqual(record["status"], "done", f"{why} [{name}]: {record}")
        self.assertEqual(record["result"]["instance"]["id"], lease["session"]["instance_id"],
                         f"{why} [{name}]: the run was on another phone")
        self.assertGreater(len(self.typed_on(lease["session"]["adb_connect"])), before,
                           f"{why} [{name}]: nothing was typed on the owner's phone")
        return record

    # -- what the phones received -------------------------------------------
    def touched(self, lease):
        """Every call the phone behind this lease received, `/health` included."""
        return [(c["method"], c["path"]) for c in self.calls if c["adb"] == lease["session"]["adb_connect"]]

    def typed_on(self, adb):
        return [c["json"]["text"] for c in self.calls
                if c["adb"] == adb and isinstance(c["json"], dict) and "text" in c["json"]]

    def assert_untouched(self, lease, why):
        self.assertEqual(self.touched(lease), [], f"{why}: the other owner's phone was sent something")


# ---------------------------------------------------------------------------
# 1. Owner B and a phone leased to owner A
# ---------------------------------------------------------------------------

class APhoneLeasedToAnotherOwner(Case):
    def setUp(self):
        super().setUp()
        self.pa = self.lease(OWNER_A)
        self.inst_a = self.pa["session"]["instance_id"]
        self.lease_a = self.pa["session"]["lease_id"]

    def both_ways(self):
        """Once while B has no phone at all, once while B holds a lease of their own."""
        yield "B holds no lease"
        self.pb = self.lease(OWNER_B)
        yield "B holds a lease of their own"

    def test_b_naming_a_instance_is_answered_like_a_phone_that_does_not_exist(self):
        for state in self.both_ways():
            for name in RUNS:
                why = f"B names A's instance ({state})"
                r = self.refused(name, {"owner_user_id": OWNER_B, "instance_id": self.inst_a}, NOT_FOUND, why)
                missing = self.refused(name, {"owner_user_id": OWNER_B, "instance_id": "no-such-instance"},
                                       NOT_FOUND, "B names a phone that does not exist")
                self.assertEqual(r.json(), missing.json(), f"{why} [{name}]: the answer tells the two apart")
        self.assert_untouched(self.pa, "B named A's instance")
        self.assertEqual(orch._ops, {}, "a refused call left a record")

    def test_b_naming_a_lease_is_answered_like_a_lease_that_does_not_exist(self):
        for state in self.both_ways():
            for name in RUNS:
                why = f"B names A's lease ({state})"
                r = self.refused(name, {"owner_user_id": OWNER_B, "lease_id": self.lease_a}, NOT_FOUND, why)
                missing = self.refused(name, {"owner_user_id": OWNER_B, "lease_id": "pl-0000000000000000"},
                                       NOT_FOUND, "B names a lease that does not exist")
                self.assertEqual(r.json(), missing.json(), f"{why} [{name}]: the answer tells the two apart")
                # A's lease beside B's own instance, and A's instance beside B's own lease: still not B's.
                if state == "B holds a lease of their own":
                    mine = self.pb["session"]
                    self.refused(name, {"owner_user_id": OWNER_B, "lease_id": self.lease_a,
                                        "instance_id": mine["instance_id"]}, NOT_FOUND, why)
                    self.refused(name, {"owner_user_id": OWNER_B, "lease_id": mine["lease_id"],
                                        "instance_id": self.inst_a}, NOT_FOUND, why)
        self.assert_untouched(self.pa, "B named A's lease")
        self.assertEqual(orch._ops, {}, "a refused call left a record")

    def test_b_naming_nothing_gets_no_phone_without_a_lease_and_their_own_with_one(self):
        phones = len(orch._instances)
        for name in RUNS:
            self.refused(name, {"owner_user_id": OWNER_B}, NO_LEASE, "B names nothing and holds no lease")
        self.assertEqual(len(orch._instances), phones, "a refused call started a phone")
        self.assertEqual(orch._ops, {}, "a refused call left a record")
        pb = self.lease(OWNER_B)
        for name in RUNS:
            self.lands(name, {"owner_user_id": OWNER_B}, pb, "B names nothing and holds a lease")
            # An address in the body steers nothing: the phone comes from B's lease.
            self.lands(name, {"owner_user_id": OWNER_B, "adb_connect": self.pa["session"]["adb_connect"],
                              "api_url": self.pa["session"]["api_url"]}, pb, "B sends A's phone address")
        self.assert_untouched(self.pa, "B named nothing")

    def test_a_call_with_no_owner_cannot_name_a_instance_or_lease_and_never_lands_on_it(self):
        for name in RUNS:
            r = self.refused(name, {"instance_id": self.inst_a}, NOT_FOUND, "no owner, A's instance named")
            missing = self.refused(name, {"instance_id": "no-such-instance"}, NOT_FOUND,
                                   "no owner, a phone that does not exist")
            self.assertEqual(r.json(), missing.json())
            self.refused(name, {"lease_id": self.lease_a}, NOT_FOUND, "no owner, A's lease named")
            self.refused(name, {"lease_id": self.lease_a, "instance_id": self.inst_a}, NOT_FOUND,
                         "no owner, A's lease and instance named")
        self.assertEqual(orch._ops, {}, "a refused call left a record")
        # Naming nothing: the run goes to a phone that is nobody's (here a new one), as before.
        for name in RUNS:
            r, record = self.run_as(name)
            self.assertEqual(record["status"], "done", (name, record))
            self.assertNotEqual(record["result"]["instance"]["id"], self.inst_a)
        self.assert_untouched(self.pa, "a call named no owner")


# ---------------------------------------------------------------------------
# 2. An idle phone that still carries A's state
# ---------------------------------------------------------------------------

class AnIdlePhoneThatCarriesAnotherOwnersState(Case):
    def setUp(self):
        super().setUp()
        self.pa = self.lease(OWNER_A)
        self.inst_a = self.pa["session"]["instance_id"]
        self.release(OWNER_A)
        self.assertFalse(orch._is_lease_valid(self.inst_a))
        self.assertTrue(orch.holds_state_of(self.inst_a, OWNER_A))

    def test_it_is_not_chosen_for_b_and_cannot_be_named_by_b(self):
        for name in RUNS:
            self.refused(name, {"owner_user_id": OWNER_B}, NO_LEASE, "B names nothing; A's idle phone is there")
            self.refused(name, {"owner_user_id": OWNER_B, "instance_id": self.inst_a}, NOT_FOUND,
                         "B names A's idle phone")
            self.refused(name, {"owner_user_id": OWNER_B, "lease_id": self.pa["session"]["lease_id"]}, NOT_FOUND,
                         "B names the lease A had")
            self.refused(name, {"instance_id": self.inst_a}, NOT_FOUND, "no owner, A's idle phone named")
        self.assertEqual(orch._ops, {}, "a refused call left a record")
        # No owner and nothing named: a phone that is nobody's (the pool has room for a new one), not A's.
        for name in RUNS:
            _, record = self.run_as(name)
            self.assertEqual(record["status"], "done", (name, record))
            self.assertNotEqual(record["result"]["instance"]["id"], self.inst_a,
                                f"{name}: a call with no owner ran on the phone that carries A's state")
        # With a lease B gets a phone of their own (CPL2), and B's runs land there.
        pb = self.lease(OWNER_B)
        self.assertNotEqual(pb["session"]["instance_id"], self.inst_a)
        for name in RUNS:
            self.lands(name, {"owner_user_id": OWNER_B}, pb, "B holds a lease")
        self.assert_untouched(self.pa, "A's idle phone")

    def test_a_without_a_lease_is_asked_to_lease_first(self):
        for name in RUNS:
            self.refused(name, {"owner_user_id": OWNER_A}, NO_LEASE, "A names nothing and holds no lease")
            self.refused(name, {"owner_user_id": OWNER_A, "instance_id": self.inst_a}, NOT_FOUND,
                         "A names the phone they no longer lease")
        self.assert_untouched(self.pa, "A's idle phone")
        again = self.lease(OWNER_A)
        self.assertEqual(again["session"]["instance_id"], self.inst_a, "A comes back to their own phone")
        self.lands("operation, steps", {"owner_user_id": OWNER_A}, again, "A leased again")


class AnIdlePhoneThatCarriesAnotherOwnersStateInAFullPool(Case):
    MAX_PHONES = 1

    def test_a_call_with_no_owner_fails_instead_of_using_it(self):
        pa = self.lease(OWNER_A)
        self.release(OWNER_A)
        for name in RUNS:
            r, record = self.run_as(name)
            self.assertLess(r.status_code, 300, r.text)
            self.assertEqual(record["status"], "failed",
                             f"{name}: with no other phone the run used the one that carries A's state")
            for needle in (OWNER_A, bp.owner_token(OWNER_A), pa["session"]["instance_id"],
                           pa["session"]["lease_id"], pa["session"]["adb_connect"]):
                self.assertNotIn(needle, json.dumps(record), f"{name}: the failed record names A's {needle!r}")
        self.assert_untouched(pa, "the only phone carries A's state")
        self.assertEqual(len(orch._instances), 1)


# ---------------------------------------------------------------------------
# 3. Owner A's own call
# ---------------------------------------------------------------------------

class TheOwnersOwnCall(Case):
    def setUp(self):
        super().setUp()
        self.pa = self.lease(OWNER_A)
        self.pb = self.lease(OWNER_B)
        self.sa = self.pa["session"]

    def test_it_lands_on_a_phone_named_or_not(self):
        ways = (
            {"owner_user_id": OWNER_A},
            {"owner_user_id": OWNER_A, "instance_id": self.sa["instance_id"]},
            {"owner_user_id": OWNER_A, "lease_id": self.sa["lease_id"]},
            {"owner_user_id": OWNER_A, "instance_id": self.sa["instance_id"], "lease_id": self.sa["lease_id"]},
            {"owner": OWNER_A},      # the other two names POST /sessions takes for the owner
            {"user_id": OWNER_A},
        )
        phones = len(orch._instances)
        for name in RUNS:
            # A login waits about a second between its steps: one way is enough for those.
            for who in (ways[:1] if "login" in name else ways):
                self.lands(name, who, self.pa, f"A's own call {sorted(who)}")
        self.assert_untouched(self.pb, "A's own calls")
        self.assertEqual(len(orch._instances), phones, "A's own call started another phone")
        # What was typed is what A sent, on A's phone.
        typed = self.typed_on(self.sa["adb_connect"])
        self.assertIn(FAKE_TYPED, typed)
        self.assertIn(FAKE_PASS, typed)

    def test_a_phone_leased_with_the_raw_lease_route_is_the_owners_too(self):
        inst = requests.post(f"{self.h.base}/instances", headers=AUTH, timeout=10).json()
        owner = "raw-lease-example"
        r = requests.post(f"{self.h.base}/instances/{inst['id']}/lease", headers=AUTH, timeout=10,
                          json={"owner": owner, "ttl_seconds": 600})
        self.assertEqual(r.status_code, 200, r.text)
        mine = {"session": {"instance_id": inst["id"], "adb_connect": inst["adb_connect"]}}
        for name in RUNS:
            self.lands(name, {"owner_user_id": owner}, mine, "an owner with a raw lease")
            if "login" not in name:
                self.lands(name, {"owner_user_id": owner, "instance_id": inst["id"]}, mine,
                           "an owner with a raw lease")
            self.refused(name, {"owner_user_id": OWNER_B, "instance_id": inst["id"]}, NOT_FOUND,
                         "B names a phone leased to somebody else with the raw route")
            self.refused(name, {"instance_id": inst["id"]}, NOT_FOUND, "no owner, a raw-leased phone named")

    def test_an_owner_instance_or_lease_that_is_not_a_string_is_a_400(self):
        for name in RUNS:
            for field in ("owner_user_id", "owner", "user_id", "instance_id", "lease_id"):
                for value in ({"owner_user_id": OWNER_A}, [OWNER_A]):
                    r, _ = self.run_as(name, **{field: value})
                    self.assertEqual((r.status_code, r.json()), (400, {"error": f"{field} must be a string"}), name)
        self.assertEqual(orch._ops, {})
        self.assertEqual(self.calls, [])

    def test_a_lease_that_ended_before_the_run_started_is_not_used(self):
        # The answer to the POST is given before a queued run starts; the run looks again.
        for runner, body in ((orch._run_operation, RUNS["operation, steps"][1]),
                             (orch._run_procedure_operation, RUNS["procedure, queued"][1])):
            pa = self.h.phone_lease(OWNER_A).json()  # the lease from setUp the first time, a new one the second
            self.assertTrue(orch._is_lease_valid(pa["session"]["instance_id"], owner=OWNER_A))
            op_id = uuid.uuid4().hex
            orch._ops[op_id] = {"id": op_id, "status": "queued"}
            self.release(OWNER_A)
            del self.calls[:]
            runner(op_id, {**copy.deepcopy(body), "owner_user_id": OWNER_A,
                           "instance_id": pa["session"]["instance_id"]})
            self.assertEqual(orch._ops[op_id]["status"], "failed", orch._ops[op_id])
            self.assertEqual(self.calls, [], "a run whose lease had ended was sent to a phone")


# ---------------------------------------------------------------------------
# 4. The record of a run
# ---------------------------------------------------------------------------

class TheRecordOfARun(Case):
    def test_a_record_is_read_by_naming_a_and_by_nobody_else(self):
        pa = self.lease(OWNER_A)
        self.lease(OWNER_B)
        for name, (path, _) in RUNS.items():
            _, record = self.run_as(name, owner_user_id=OWNER_A, instance_id=pa["session"]["instance_id"])
            self.assertEqual(record["status"], "done", (name, record))
            ident = record["id"]
            self.assertEqual(self.read(path, "0" * 32).status_code, 404)
            for other in ("/operations", "/procedures"):  # both routes read the same store
                for who, reader in (("nobody", None), ("B", OWNER_B), ("A's owner token", bp.owner_token(OWNER_A))):
                    r = self.read(other, ident, reader)
                    self.assertEqual(r.status_code, 404, f"{name}: GET {other}/<A's run> naming {who}: {r.text[:200]}")
                    self.assertEqual(r.json(), self.read(other, "0" * 32, reader).json(),
                                     f"{name}: the answer tells A's run from one that does not exist")
            mine = self.read(path, ident, OWNER_A)
            self.assertEqual((mine.status_code, mine.json()["id"]), (200, ident))
            self.assertEqual(mine.json()["owner_user_id"], OWNER_A)
            self.assertEqual(mine.json()["result"]["instance"]["id"], pa["session"]["instance_id"])

    def test_a_record_of_a_run_with_no_owner_reads_as_before(self):
        for name, (path, _) in RUNS.items():
            _, record = self.run_as(name)
            self.assertEqual(record["status"], "done", record)
            self.assertNotIn("owner_user_id", record)
            for reader in (None, OWNER_B):
                r = self.read(path, record["id"], reader)
                self.assertEqual((r.status_code, r.json()["id"]), (200, record["id"]), name)


# ---------------------------------------------------------------------------
# 5. A refusal names nothing of A's
# ---------------------------------------------------------------------------

class ARefusalNamesNothingOfTheOtherOwner(Case):
    def test_no_answer_and_no_log_line_names_a_owner_lease_or_phone(self):
        pa = self.lease(OWNER_A)
        sa = pa["session"]
        # A's phone gets an address of its own, so "the phone's address" is A's alone.
        own_app, own_calls = base.stub_control_app()
        own = Served(own_app)
        self.addCleanup(own.close)
        repoint(pa, own.url)
        _, mine = self.run_as("operation, steps", owner_user_id=OWNER_A)
        self.assertEqual(mine["status"], "done", mine)
        sent_to_a = len(own_calls)
        pb = self.lease(OWNER_B)
        names = {"A's owner id": OWNER_A, "A's owner token": bp.owner_token(OWNER_A), "A's lease id": sa["lease_id"],
                 "A's instance id": sa["instance_id"], "A's adb address": sa["adb_connect"],
                 "A's phone address": own.url.split("//")[1], "A's ticket": pa["ticket"]}
        clear_logs()
        orch._audit.lines.clear()

        answers = []
        for name, (path, _) in RUNS.items():
            for who, expected in (
                ({"owner_user_id": OWNER_B, "instance_id": sa["instance_id"]}, NOT_FOUND),
                ({"owner_user_id": OWNER_B, "lease_id": sa["lease_id"]}, NOT_FOUND),
                ({"instance_id": sa["instance_id"]}, NOT_FOUND),
                ({"lease_id": sa["lease_id"]}, NOT_FOUND),
            ):
                answers.append(self.refused(name, who, expected, f"B or nobody names A's phone {sorted(who)}").text)
            answers.append(self.read(path, mine["id"]).text)
            answers.append(self.read(path, mine["id"], OWNER_B).text)
        self.release(OWNER_B)
        for name in RUNS:
            answers.append(self.refused(name, {"owner_user_id": OWNER_B}, NO_LEASE, "B holds no lease").text)

        self.assertEqual(len(own_calls), sent_to_a, "A's phone was sent something")
        logged = recent_logs(n=4000)
        refusals = [l for l in logged if l["level"] == "WARNING" and "Refused" in l["msg"]]
        self.assertTrue([l for l in refusals if "phone_not_found" in l["msg"]], "a refusal is not in the log")
        self.assertTrue([l for l in refusals if "no_lease" in l["msg"]], "a refusal is not in the log")
        everything = {"an answer": "\n".join(answers), "the log": json.dumps(logged),
                      "the audit lines": json.dumps(list(orch._audit.lines))}
        for where, text in everything.items():
            for what, needle in names.items():
                self.assertNotIn(needle, text, f"{where} of a refusal holds {what}")
            for needle in (FAKE_TYPED, FAKE_PASS, FAKE_USER):
                self.assertNotIn(needle, text, f"{where} of a refusal holds what the refused call would have typed")
        self.assertNotIn(pb["ticket"], everything["the log"])


# ---------------------------------------------------------------------------
# 6. A caller that names no owner, as every caller did before this rung
# ---------------------------------------------------------------------------

class ACallerThatNamesNoOwner(Case):
    def test_it_still_runs_on_a_phone_that_is_nobodys(self):
        # An empty pool: a phone is started for the run, as before.
        _, record = self.run_as("procedure, sync")
        self.assertEqual(record["status"], "done", record)
        first = record["result"]["instance"]["id"]
        self.assertEqual(list(orch._instances), [first])
        # The idle phone that is nobody's is used again, named or not.
        for name in RUNS:
            for who in ({}, {"instance_id": first}):
                _, record = self.run_as(name, **who)
                self.assertEqual(record["status"], "done", (name, record))
                self.assertEqual(record["result"]["instance"]["id"], first, name)
        self.assertEqual(len(orch._instances), 1)
        # A phone made with POST /instances and never leased can be named too.
        made = requests.post(f"{self.h.base}/instances", headers=AUTH, timeout=10).json()
        _, record = self.run_as("operation, login", instance_id=made["id"])
        self.assertEqual((record["status"], record["result"]["instance"]["id"]), ("done", made["id"]))
        self.assertIn(FAKE_PASS, self.typed_on(made["adb_connect"]))

    def test_known_gap_what_such_a_run_leaves_on_a_phone_goes_to_the_next_owner(self):
        """Not closed by this rung, pinned so it is not forgotten.

        A run with no owner leaves no tenancy record, so the phone it typed on
        still counts as nobody's and the next owner's lease takes it.
        """
        _, record = self.run_as("operation, login")
        used = record["result"]["instance"]
        self.assertIn(FAKE_PASS, self.typed_on(used["adb_connect"]))
        pb = self.lease(OWNER_B)
        self.assertEqual(pb["session"]["instance_id"], used["id"])
        self.assertEqual(pb["session"]["saved_state"], "new")


# ---------------------------------------------------------------------------
# 7. A run that fails is one ERROR line
# ---------------------------------------------------------------------------

class AFailedRunIsOneErrorLine(base.RealOrchestratorCase):
    """`logger.exception` printed a traceback whose last line is the exception's message.

    That message can repeat what the call sent: text where a key code belongs
    (`invalid literal for int() ... 'what was sent'`), an unknown action, the
    URL of the phone. The record keeps the error; the log names the class.
    """

    def test_a_real_process_prints_the_exception_class_and_no_traceback(self):
        def broken():
            return (jsonify({"success": False}), 500) if request.path.startswith("/apps/") else None

        self.stub_app.before_request(broken)
        base_url = self.start()

        def post(path, body):
            r = requests.post(base_url + path, json=body, headers=AUTH, timeout=15)
            self.assertLess(r.status_code, 300, r.text)
            return r.json()

        key = post("/operations", {"steps": [{"action": "key", "keycode": FAKE_KEY}]})["operation_id"]
        app = post("/operations", {"steps": [{"action": "start_app", "package": "com.fake.app"}]})["operation_id"]
        bad = post("/procedures", {"sync": True, "steps": [{"action": FAKE_ACTION, "text": FAKE_TYPED}]})
        self.assertEqual(bad["status"], "failed", bad)
        deadline = time.time() + 15
        for op in (key, app):
            while requests.get(f"{base_url}/operations/{op}", headers=AUTH, timeout=5).json()["status"] != "failed":
                self.assertLess(time.time(), deadline, "an operation that cannot work did not fail")
                time.sleep(0.05)
        failed = ((key, "Operation", "ValueError"), (app, "Operation", "HTTPError"),
                  (bad["id"], "Procedure", "StepValidationError"))

        served = requests.get(base_url + "/logs?n=4000", headers=AUTH, timeout=5)
        printed = self.stop_and_read_output()
        for where, text in {"stdout+stderr": printed, "GET /logs": served.text}.items():
            self.assertNotIn("Traceback", text, f"a traceback is in {where}")
            for sent in (FAKE_KEY, FAKE_ACTION, FAKE_TYPED):
                self.assertNotIn(sent, text, f"what a failed run was sent is in {where}")
            for ident, kind, exc in failed:
                self.assertRegex(text, rf"{kind} failed id={ident} \({exc}\)", where)
        self.assertEqual(len(re.findall(r"\[ERROR\] (?:Operation|Procedure) failed id=", printed)), 3)


if __name__ == "__main__":
    unittest.main()
