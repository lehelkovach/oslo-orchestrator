#!/usr/bin/env python3
"""Rung CPL2: saved state that is private to its owner.

What an owner did on a phone (sign-in, apps, data) must still be there after a
release and a new lease, and no other owner may ever see it. These tests say
where that state lives for each way the orchestrator starts phones, and pin
the rules around it:

  per-owner volumes (ORCH_PHONE_DATA=per_user; mock, and local Redroid with a
      fake container runtime): the owner's encrypted volume is the phone's /data.
      The fake host (tests/fixtures/fake_volumes.py) holds a file per image, so a
      marker written through one lease can be looked for through the next.
  per-instance data (the default): the state stays on the phone, so "the same
      data" is "the same instance", and the tenancy guard is what keeps it from
      the next owner.
  ORCH_PHONE_PROVIDER=oci (fake OCI client from tests/test_oci_compute_provider.py):
      the state is on the phone VM's boot volume, so "the same data" is "the same
      instance OCID, never terminated".

No phone, no container, no cloud call, no network: the one phone question asked
here (`GET /apps/play/status`) is answered by a stub. Fake owners and keys only.
"""

import inspect
import json
import os
import time
import unittest
from unittest import mock

from orchestrator import browser_pool as bp
from orchestrator import server as orch
from orchestrator import user_volumes as uv
from orchestrator.cloudphone_logging import clear_logs, recent_logs
from tests import test_oci_compute_provider as toci
from tests import test_user_volumes as tuv
from tests.fixtures.fake_volumes import GIB

OWNER_A = "avery-example"
OWNER_B = "contoso-labs"
MARKER = "signed-in.marker"
MARKER_BYTES = b"fake sign-in of the first owner"


class PhoneAnswers:
    """Stands in for `server._control_get`: what a phone says about itself, and who asked."""

    def __init__(self, google_account=False, gapps_ready=True, error=None):
        self.google_account = google_account
        self.gapps_ready = gapps_ready
        self.error = error
        self.calls = []

    def __call__(self, api_url, path, instance=None):
        self.calls.append((api_url, path, (instance or {}).get("id")))
        if self.error is not None:
            raise self.error
        return {"success": True, "gapps": {"ready": self.gapps_ready},
                "google_account": self.google_account, "ready": self.gapps_ready and self.google_account}

    def asked(self):
        return [c for c in self.calls if c[1].strip("/") == "apps/play/status"]


class Base(tuv.ServerBase):
    """The orchestrator in mock mode behind Flask's test client, with a fake volume host."""

    EXTRA = ("ORCH_PHONE_PROVIDER", "ORCH_IMAGE_ACCOUNT_GUARD", "ORCH_CONTROL_API_TOKEN")

    def setUp(self):
        super().setUp()
        self.extra = {k: getattr(orch, k) for k in self.EXTRA if hasattr(orch, k)}
        orch.ORCH_PHONE_PROVIDER = ""
        self._real_cmd = orch._phone_container_cmd
        self._real_get = orch._control_get
        orch._audit.lines.clear()

    def tearDown(self):
        orch._phone_container_cmd = self._real_cmd
        orch._control_get = self._real_get
        for k, v in self.extra.items():
            setattr(orch, k, v)
        super().tearDown()

    def session(self, resp):
        self.assertIn(resp.status_code, (200, 201), resp.get_data(as_text=True))
        return resp.get_json()["session"]

    def fake_containers(self):
        """Local Redroid without Docker: record every redroid-up.sh call instead of running it."""
        calls = []

        def run(argv):
            calls.append(list(argv))
            name = argv[argv.index("--name") + 1]
            return json.dumps({"name": name, "adb_connect": "127.0.0.1:5555", "image": "stub/redroid:test"}) + "\n"

        orch._phone_container_cmd = run
        orch.ORCH_DEPLOY_MODE = "redroid"
        return calls

    @staticmethod
    def data_dirs(calls):
        return [c[c.index("--data-dir") + 1] for c in calls if "--data-dir" in c]

    def traces_of(self, owner):
        """Every string that would name `owner` or their volume to somebody else."""
        p = self.vm.paths(owner, uv.KIND_PHONE)
        return (owner, bp.owner_token(owner), p["dir"], p["image"], p["mount"], p["mapper"])

    def assert_no_trace(self, owner, text, where):
        for needle in self.traces_of(owner):
            self.assertNotIn(needle, text, f"{where} names the other owner or their volume")


# ---------------------------------------------------------------------------
# What the code reading said about today, as tests
# ---------------------------------------------------------------------------

class WhatExistsToday(Base):
    def test_per_owner_volumes_are_off_unless_asked_for(self):
        self.assertIn('os.environ.get("ORCH_PHONE_DATA", "instance")', inspect.getsource(orch))
        self.assertEqual(self.saved["ORCH_PHONE_DATA"], os.environ.get("ORCH_PHONE_DATA", "instance"))
        orch.ORCH_PHONE_DATA = self.saved["ORCH_PHONE_DATA"]
        self.assertEqual(orch._phone_per_user(), os.environ.get("ORCH_PHONE_DATA", "instance") == "per_user")

    def test_per_owner_volumes_cannot_be_used_with_oci_phones(self):
        orch.ORCH_PHONE_DATA = "per_user"
        orch.ORCH_DEPLOY_MODE = "oci"
        self.assertIn("oci phones keep /data on their own VM", orch.volume_config_refusal())
        r = self.phone(OWNER_A)  # and if it were started anyway, the lease is refused
        self.assertEqual((r.status_code, r.get_json()["code"]), (501, "per_user_unsupported"))
        self.assertEqual(self.host.calls, [], "no volume was touched")
        orch.ORCH_DEPLOY_MODE = "mock"
        orch.ORCH_PHONE_PROVIDER = "oci"
        self.assertIn("does not combine with ORCH_PHONE_DATA=per_user", orch.provider_config_refusal())


# ---------------------------------------------------------------------------
# 1. The same owner comes back to their data
# ---------------------------------------------------------------------------

class SameOwnerPerUserVolume(Base):
    def setUp(self):
        super().setUp()
        orch.ORCH_PHONE_DATA = "per_user"
        orch.ORCH_BROWSER_PROFILE = "dir"

    def test_marker_is_there_after_release_and_a_new_lease_and_the_lease_says_resumed(self):
        mount = self.vm.paths(OWNER_A, uv.KIND_PHONE)["mount"]
        first = self.session(self.phone(OWNER_A))
        self.assertEqual(first.get("saved_state"), "new", "a first lease starts on an empty volume and says so")
        self.host.write_file(mount, MARKER, MARKER_BYTES)

        self.assertEqual(self.release(OWNER_A).status_code, 200)
        with self.assertRaises(FileNotFoundError, msg="a released owner's data is closed, not left mounted"):
            self.host.read_file(mount, MARKER)

        again = self.session(self.phone(OWNER_A))
        self.assertEqual(self.host.read_file(mount, MARKER), MARKER_BYTES, "the owner's data did not come back")
        self.assertEqual(again.get("saved_state"), "resumed")
        renewed = self.session(self.phone(OWNER_A))
        self.assertEqual(renewed.get("saved_state"), "resumed", "a renewal keeps what the lease said")

    def test_local_redroid_container_is_started_on_the_owners_volume_both_times(self):
        calls = self.fake_containers()
        phone = PhoneAnswers(error=AssertionError("a phone on its owner's own volume is not asked about the image"))
        orch._control_get = phone
        mount = self.vm.paths(OWNER_A, uv.KIND_PHONE)["mount"]
        first = self.session(self.phone(OWNER_A))
        self.host.write_file(self.data_dirs(calls)[-1], MARKER, MARKER_BYTES)  # the container writes /data
        self.release(OWNER_A)
        again = self.session(self.phone(OWNER_A))
        self.assertEqual(self.data_dirs(calls), [mount, mount], "the container's /data is the owner's mount, twice")
        self.assertEqual(self.host.read_file(self.data_dirs(calls)[-1], MARKER), MARKER_BYTES)
        self.assertEqual((first.get("saved_state"), again.get("saved_state")), ("new", "resumed"))
        self.assertEqual(phone.calls, [])


class SameOwnerPerInstanceData(Base):
    def setUp(self):
        super().setUp()
        orch.ORCH_PHONE_DATA = "instance"

    def test_owner_gets_their_own_phone_back_even_when_another_idle_phone_is_listed_first(self):
        a = self.session(self.phone(OWNER_A))
        b = self.session(self.phone(OWNER_B))
        self.assertNotEqual(a["instance_id"], b["instance_id"])
        self.assertEqual((a.get("saved_state"), b.get("saved_state")), ("new", "new"))
        self.release(OWNER_A)
        self.release(OWNER_B)
        # A's phone was registered first, so it is the first idle one the pool lists.
        b_again = self.phone(OWNER_B)
        self.assertEqual(b_again.status_code, 201, b_again.get_data(as_text=True))
        self.assertEqual(b_again.get_json()["session"]["instance_id"], b["instance_id"],
                         "B's data is on B's phone; that is the phone B must get")
        self.assertEqual(b_again.get_json()["session"].get("saved_state"), "resumed")
        a_again = self.session(self.phone(OWNER_A))
        self.assertEqual(a_again["instance_id"], a["instance_id"])
        self.assertEqual(a_again.get("saved_state"), "resumed")


    def test_local_redroid_containers_each_owner_returns_to_their_own(self):
        calls = self.fake_containers()
        phone = PhoneAnswers(google_account=False)
        orch._control_get = phone
        a = self.session(self.phone(OWNER_A))
        b = self.session(self.phone(OWNER_B))
        self.assertNotEqual(a["name"], b["name"], "two owners, two containers")
        started = len(calls)
        self.release(OWNER_A)
        self.release(OWNER_B)
        self.assertEqual(self.session(self.phone(OWNER_B))["instance_id"], b["instance_id"])
        again = self.session(self.phone(OWNER_A))
        self.assertEqual((again["instance_id"], again.get("saved_state")), (a["instance_id"], "resumed"))
        self.assertEqual(len(calls), started, "no container was started, stopped or removed in between")
        self.assertEqual(len(phone.asked()), 2, "each new container was asked once, before its first owner")


class OciBase(unittest.TestCase):
    """ORCH_PHONE_PROVIDER=oci against the fake OCI client; the phone's own answers are stubbed."""

    MAX = 2

    def setUp(self):
        self.saved = {k: getattr(orch, k) for k in (
            "ORCH_DEPLOY_MODE", "ORCH_API_TOKEN", "ORCH_MAX_INSTANCES", "ORCH_MAX_REDROID_INSTANCES",
            "ORCH_PHONE_DATA", "ORCH_PHONE_PROVIDER")}
        self.guard = getattr(orch, "ORCH_IMAGE_ACCOUNT_GUARD", None)
        self._clear()
        orch.ORCH_DEPLOY_MODE = "mock"
        orch.ORCH_API_TOKEN = ""
        orch.ORCH_MAX_INSTANCES = 5
        orch.ORCH_MAX_REDROID_INSTANCES = 3
        orch.ORCH_PHONE_DATA = "instance"
        orch.ORCH_PHONE_PROVIDER = "oci"
        self.provider, self.world, self.clock = toci.make_provider(config=toci.base_config(max_instances=self.MAX))
        orch.set_oci_provider(self.provider)
        self._real_get = orch._control_get
        self.phone = PhoneAnswers(google_account=False)
        orch._control_get = self.phone
        self.client = orch.app.test_client()

    def tearDown(self):
        orch._control_get = self._real_get
        orch.set_oci_provider(None)
        for k, v in self.saved.items():
            setattr(orch, k, v)
        if self.guard is not None:
            orch.ORCH_IMAGE_ACCOUNT_GUARD = self.guard
        self._clear()

    @staticmethod
    def _clear():
        for d in (orch._instances, orch._leases, orch._instance_tenancy, orch._user_sessions):
            d.clear()
        orch._tickets.clear()

    def lease(self, owner, ttl=600):
        return self.client.post("/sessions", json={"owner_user_id": owner, "ttl_seconds": ttl})

    def ocid(self, resp):
        self.assertIn(resp.status_code, (200, 201), resp.get_data(as_text=True))
        return orch._instances[resp.get_json()["session"]["instance_id"]]["instance_ocid"]

    def compute(self):
        return self.world["compute"]


class OciPhoneSavedState(OciBase):
    """With the OCI provider the owner's state is on the phone VM's boot volume."""

    # 1 ---------------------------------------------------------------------
    def test_owner_returns_to_the_same_vm_which_was_never_terminated(self):
        first = self.lease(OWNER_A)
        vm = self.ocid(first)
        self.assertEqual(first.get_json()["session"].get("saved_state"), "new")
        self.assertEqual(self.client.delete(f"/sessions/{OWNER_A}").status_code, 200)
        again = self.lease(OWNER_A)
        self.assertEqual(self.ocid(again), vm, "the owner's data is on that VM's boot volume")
        self.assertEqual(again.get_json()["session"].get("saved_state"), "resumed")
        self.assertEqual(len(self.compute().launches), 1, "no second phone was launched")
        self.assertEqual(self.compute().terminates, [])

    # 2 ---------------------------------------------------------------------
    def test_another_owner_gets_a_newly_launched_phone_not_the_first_owners(self):
        a = self.lease(OWNER_A)
        vm_a = self.ocid(a)
        self.client.delete(f"/sessions/{OWNER_A}")
        b = self.lease(OWNER_B)
        self.assertEqual(b.status_code, 201, b.get_data(as_text=True))
        self.assertNotEqual(self.ocid(b), vm_a)
        self.assertEqual(b.get_json()["session"].get("saved_state"), "new")
        self.assertEqual([d.freeform_tags["oslo-owner"] for d in self.compute().launches], [OWNER_A, OWNER_B])
        text = b.get_data(as_text=True)
        for needle in (OWNER_A, bp.owner_token(OWNER_A), vm_a):
            self.assertNotIn(needle, text, "B's lease names A or A's phone")
        self.assertEqual(self.compute().terminates, [])

    # 3 ---------------------------------------------------------------------
    def test_at_the_cap_the_first_owners_phone_is_refused_to_another_owner(self):
        self.provider.config["max_instances"] = 1
        a = self.lease(OWNER_A)
        vm_a = self.ocid(a)
        self.client.delete(f"/sessions/{OWNER_A}")
        b = self.lease(OWNER_B)
        self.assertEqual(b.status_code, 409, b.get_data(as_text=True))
        self.assertIn("not clean", b.get_json()["error"])
        for needle in (OWNER_A, bp.owner_token(OWNER_A), vm_a):
            self.assertNotIn(needle, b.get_data(as_text=True))
        self.assertEqual(len(self.compute().launches), 1)
        self.assertEqual(self.compute().terminates, [], "refusing B does not wipe A")
        self.assertEqual(self.ocid(self.lease(OWNER_A)), vm_a, "A still gets their phone")

    # 6 ---------------------------------------------------------------------
    def test_release_expiry_and_kill_terminate_nothing(self):
        first = self.lease(OWNER_A)
        vm = self.ocid(first)
        iid = first.get_json()["session"]["instance_id"]
        self.assertEqual(self.client.post(f"/sessions/{OWNER_A}/kill").status_code, 200)
        orch._leases[iid]["expires_at"] = time.time() - 1
        self.assertEqual(self.client.get(f"/sessions/{OWNER_A}").status_code, 404, "the lease expired")
        self.assertEqual(self.ocid(self.lease(OWNER_A)), vm)
        self.assertEqual(self.client.delete(f"/sessions/{OWNER_A}").status_code, 200)
        self.assertEqual(self.compute().terminates, [])
        self.assertIn(iid, orch._instances)
        self.assertEqual(self.world["instances"][vm].lifecycle_state, "RUNNING")


    def test_known_gap_a_restart_that_forgot_the_phone_terminates_it_with_the_owners_state(self):
        """Not release, expiry or kill: the boot-time orphan clean-up (a cost guard).

        With ORCH_STATE_DB unset or lost, a restarted orchestrator does not know
        its phones; one older than ORCH_OCI_ORPHAN_TTL is terminated, boot volume
        and all. Pinned as it is today; changing it is the owner's decision.
        """
        vm = self.ocid(self.lease(OWNER_A))
        self.client.delete(f"/sessions/{OWNER_A}")
        self._clear()  # the restart: nothing was persisted
        self.clock.now += self.provider.config["orphan_ttl"] + 1
        result = orch.reconcile_oci_phones()
        self.assertEqual(result["terminated"], [vm])
        self.assertEqual(self.compute().terminates, [(vm, False)], "preserve_boot_volume=False: the data goes too")


# ---------------------------------------------------------------------------
# 2. Another owner gets a phone without that data, and no trace of the first
# ---------------------------------------------------------------------------

class AnotherOwnerPerUserVolume(Base):
    def setUp(self):
        super().setUp()
        orch.ORCH_PHONE_DATA = "per_user"
        orch.ORCH_BROWSER_PROFILE = "dir"
        orch.ORCH_MAX_REDROID_INSTANCES = 1
        orch.ORCH_MAX_INSTANCES = 1

    def test_same_phone_another_owner_empty_volume_and_no_trace_of_the_first(self):
        calls = self.fake_containers()
        a = self.session(self.phone(OWNER_A))
        mount_a = self.vm.paths(OWNER_A, uv.KIND_PHONE)["mount"]
        self.host.write_file(mount_a, MARKER, MARKER_BYTES)
        self.release(OWNER_A)

        clear_logs()
        rb = self.phone(OWNER_B)
        b = self.session(rb)
        self.assertEqual(b["instance_id"], a["instance_id"], "one phone in the pool: B is on the phone A used")
        self.assertEqual(b.get("saved_state"), "new")
        data_dir_b = self.data_dirs(calls)[-1]
        self.assertEqual(data_dir_b, self.vm.paths(OWNER_B, uv.KIND_PHONE)["mount"])
        self.assertEqual(self.host.list_files(data_dir_b), [], "B's /data starts empty")
        with self.assertRaises(FileNotFoundError, msg="A's volume is closed while B has the phone"):
            self.host.read_file(mount_a, MARKER)

        # One relayed call on B's ticket, so the audit trail has a line for this lease.
        answer = mock.Mock(status_code=200, content=b"{}", headers={}, is_redirect=False)
        with mock.patch.object(orch.requests, "request", return_value=answer):
            r = self.client.get("/relay/phone/health", headers={"X-Orch-Ticket": rb.get_json()["ticket"]})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        audit = [l for l in orch._audit.lines if l["lease"] == b["lease_id"]]
        self.assertEqual([l["owner"] for l in audit], [bp.owner_token(OWNER_B)])

        self.assert_no_trace(OWNER_A, rb.get_data(as_text=True), "B's lease")
        self.assert_no_trace(OWNER_A, json.dumps(list(orch._audit.lines)), "the audit trail")
        during = recent_logs(n=4000)
        self.assertTrue(during, "nothing was logged for B's lease")
        self.assert_no_trace(OWNER_A, json.dumps(during), "the log written while B leased")

        # A comes back later: the marker is where A left it.
        self.release(OWNER_B)
        self.session(self.phone(OWNER_A))
        self.assertEqual(self.host.read_file(mount_a, MARKER), MARKER_BYTES)

    def test_refusals_to_another_owner_do_not_name_the_first(self):
        self.session(self.phone(OWNER_A))
        busy = self.phone(OWNER_B)
        self.assertEqual(busy.status_code, 409)
        self.assert_no_trace(OWNER_A, busy.get_data(as_text=True), "the 'in use' refusal")
        self.release(OWNER_A)
        real = orch._attach_phone_data
        orch._attach_phone_data = lambda inst, token, mount: None  # the switch of /data silently did nothing
        try:
            dirty = self.phone(OWNER_B)
        finally:
            orch._attach_phone_data = real
        self.assertEqual(dirty.status_code, 409)
        self.assertIn("not clean", dirty.get_json()["error"])
        self.assert_no_trace(OWNER_A, dirty.get_data(as_text=True), "the 'not clean' refusal")


class AnotherOwnerPerInstanceData(Base):
    def setUp(self):
        super().setUp()
        orch.ORCH_PHONE_DATA = "instance"

    def test_with_room_in_the_pool_another_owner_gets_a_different_phone(self):
        a = self.session(self.phone(OWNER_A))
        self.release(OWNER_A)
        rb = self.phone(OWNER_B)
        self.assertEqual(rb.status_code, 201, rb.get_data(as_text=True))
        b = rb.get_json()["session"]
        self.assertNotEqual(b["instance_id"], a["instance_id"], "A's data is on A's phone; B must not get it")
        self.assertEqual(b.get("saved_state"), "new")
        for needle in (OWNER_A, bp.owner_token(OWNER_A), a["instance_id"]):
            self.assertNotIn(needle, rb.get_data(as_text=True))

    # 3 ---------------------------------------------------------------------
    def test_without_room_not_clean_refuses_until_a_reset_is_recorded(self):
        orch.ORCH_MAX_REDROID_INSTANCES = 1
        orch.ORCH_MAX_INSTANCES = 1
        a = self.session(self.phone(OWNER_A))
        self.release(OWNER_A)
        refused = self.phone(OWNER_B)
        self.assertEqual(refused.status_code, 409, refused.get_data(as_text=True))
        self.assertIn("not clean", refused.get_json()["error"])
        for needle in (OWNER_A, bp.owner_token(OWNER_A)):
            self.assertNotIn(needle, refused.get_data(as_text=True))
        self.assertNotIn(OWNER_B, orch._user_sessions)
        self.assertFalse(orch._is_lease_valid(a["instance_id"]), "a refusal takes no lease")

        time.sleep(0.01)
        orch.record_reset(a["instance_id"])  # what a completed wipe records; no route does this yet
        b = self.session(self.phone(OWNER_B))
        self.assertEqual(b["instance_id"], a["instance_id"])
        self.assertEqual(b.get("saved_state"), "new")
        self.release(OWNER_B)
        back = self.phone(OWNER_A)
        self.assertEqual(back.status_code, 409, "the reset does not give the phone back to its earlier owner")
        self.assertIn("not clean", back.get_json()["error"])

    def test_raw_instance_lease_cannot_hand_the_phone_to_another_owner_either(self):
        a = self.session(self.phone(OWNER_A))
        self.release(OWNER_A)
        url = f"/instances/{a['instance_id']}/lease"
        raw = self.client.post(url, json={"owner": OWNER_B, "ttl_seconds": 60}, headers=self.auth)
        self.assertEqual(raw.status_code, 409, raw.get_data(as_text=True))
        self.assertIn("not clean", raw.get_json()["error"])
        for needle in (OWNER_A, bp.owner_token(OWNER_A)):
            self.assertNotIn(needle, raw.get_data(as_text=True))
        self.assertFalse(orch._is_lease_valid(a["instance_id"]), "the refusal takes no lease")
        self.assertEqual(orch._instance_tenancy[a["instance_id"]]["last_owner"], OWNER_A)
        own = self.client.post(url, json={"owner": OWNER_A, "ttl_seconds": 60}, headers=self.auth)
        self.assertEqual(own.status_code, 200, "the phone's own tenant may still lease it this way")

    def test_deleting_the_instance_is_the_built_way_to_clear_not_clean(self):
        orch.ORCH_MAX_REDROID_INSTANCES = 1
        orch.ORCH_MAX_INSTANCES = 1
        a = self.session(self.phone(OWNER_A))
        self.release(OWNER_A)
        self.assertEqual(self.phone(OWNER_B).status_code, 409)
        gone = self.client.delete(f"/instances/{a['instance_id']}", headers=self.auth)
        self.assertEqual(gone.status_code, 200, gone.get_data(as_text=True))
        b = self.session(self.phone(OWNER_B))
        self.assertNotEqual(b["instance_id"], a["instance_id"], "B's phone is a new one")
        self.assertEqual(b.get("saved_state"), "new")


# ---------------------------------------------------------------------------
# 4. A phone started from a shared image carries nobody's account
# ---------------------------------------------------------------------------

class ImageAccountGuard(Base):
    """A new phone is asked `GET /apps/play/status` before its first owner gets it.

    The route is the phone's (redroid-cloud-phone, docs/api/control-api.md): it
    reports whether a Google account is signed in, never which.
    """

    def setUp(self):
        super().setUp()
        orch.ORCH_PHONE_DATA = "instance"
        orch.ORCH_DEPLOY_MODE = "oci"  # phones from a golden image

    def golden_phone(self):
        return orch._create_instance_record("http://10.0.9.9:8080", "phone-from-golden", runtime="redroid",
                                            purpose="automation", extra={"golden_image": "ocid1.image.oc1..fake"})

    def test_new_phone_whose_image_carries_a_google_account_is_refused(self):
        inst = self.golden_phone()
        phone = PhoneAnswers(google_account=True)
        orch._control_get = phone
        r = self.phone(OWNER_A)
        self.assertEqual(r.status_code, 409, r.get_data(as_text=True))
        self.assertIn("not clean", r.get_json()["error"])
        self.assertIn("image", r.get_json()["error"])
        self.assertEqual(len(phone.asked()), 1)
        self.assertEqual(orch._user_sessions, {})
        self.assertFalse(orch._is_lease_valid(inst["id"]))
        self.assertNotIn(inst["id"], orch._instance_tenancy, "a refused owner leaves no tenancy behind")
        again = self.phone(OWNER_B)
        self.assertEqual(again.status_code, 409, "and it is refused to every owner, not only the first")

    def test_new_phone_without_an_account_is_handed_over_and_the_answer_is_kept(self):
        inst = self.golden_phone()
        phone = PhoneAnswers(google_account=False, gapps_ready=True)
        orch._control_get = phone
        sess = self.session(self.phone(OWNER_A))
        self.assertEqual(sess["instance_id"], inst["id"])
        self.assertEqual(len(phone.asked()), 1)
        check = orch._instances[inst["id"]].get("image_check") or {}
        self.assertEqual((check.get("google_account"), check.get("gapps_ready")), (False, True))

    def test_owner_returning_to_the_phone_they_signed_in_on_is_not_asked_or_refused(self):
        self.golden_phone()
        phone = PhoneAnswers(google_account=False)
        orch._control_get = phone
        self.session(self.phone(OWNER_A))
        phone.google_account = True  # A signed in to Google on their phone
        self.session(self.phone(OWNER_A))  # renewal
        self.release(OWNER_A)
        back = self.session(self.phone(OWNER_A))
        self.assertEqual(back.get("saved_state"), "resumed")
        self.assertEqual(len(phone.asked()), 1, "only the first hand-over of a phone asks")

    def test_raw_instance_lease_is_guarded_too(self):
        inst = self.golden_phone()
        phone = PhoneAnswers(google_account=True)
        orch._control_get = phone
        url = f"/instances/{inst['id']}/lease"
        raw = self.client.post(url, json={"owner": OWNER_A, "ttl_seconds": 60}, headers=self.auth)
        self.assertEqual(raw.status_code, 409, raw.get_data(as_text=True))
        self.assertIn("image", raw.get_json()["error"])
        self.assertFalse(orch._is_lease_valid(inst["id"]))
        phone.google_account = False
        ok = self.client.post(url, json={"owner": OWNER_A, "ttl_seconds": 60}, headers=self.auth)
        self.assertEqual(ok.status_code, 200, ok.get_data(as_text=True))
        self.assertEqual(self.client.post(url, json={"owner": OWNER_A, "ttl_seconds": 60},
                                          headers=self.auth).status_code, 200)
        self.assertEqual(len(phone.asked()), 2, "the renewal by the same owner does not ask again")

    def test_phone_on_a_hibernated_host_is_woken_first_and_asked_when_it_is_up(self):
        from orchestrator import hibernate as hib
        from tests import test_hibernate as thib
        clock = thib.Clock()
        deferred = thib.Deferred()
        compute = thib.FakeCompute({thib.PHONE: ("phone-from-golden", "STOPPED")}, clock)
        orch.set_hibernator(hib.Hibernator(
            config=thib.config(), compute=compute, records=orch._hibernate_records, busy=orch._hibernate_busy,
            clock=clock, sleep=clock.sleep, http_get=thib.healthy_http(), spawn=deferred))
        self.addCleanup(orch.set_hibernator, None)
        inst = orch._create_instance_record("http://10.0.9.9:8080", "phone-from-golden", runtime="redroid",
                                            purpose="automation", extra={"instance_ocid": thib.PHONE})
        phone = PhoneAnswers(google_account=True)
        orch._control_get = phone
        r = self.phone(OWNER_A)
        self.assertEqual((r.status_code, r.get_json().get("code")), (503, "waking"), r.get_data(as_text=True))
        self.assertEqual(phone.calls, [], "a stopped phone cannot answer; it is not asked")
        self.assertFalse(orch._is_lease_valid(inst["id"]), "no lease before the phone could be asked")
        self.assertEqual(deferred.run(), 1, "the wake was started")
        self.assertEqual(compute.acted(thib.PHONE), ["START"])
        r = self.phone(OWNER_A)
        self.assertEqual(r.status_code, 409, r.get_data(as_text=True))
        self.assertIn("image", r.get_json()["error"])
        phone.google_account = False
        self.session(self.phone(OWNER_A))
        self.assertEqual(len(phone.asked()), 2)

    def test_phone_that_cannot_say_is_refused(self):
        self.golden_phone()
        orch._control_get = PhoneAnswers(error=RuntimeError("404 Client Error: Not Found"))
        r = self.phone(OWNER_A)
        self.assertEqual(r.status_code, 409, r.get_data(as_text=True))
        self.assertIn("not clean", r.get_json()["error"])
        self.assertIn("could not", r.get_json()["error"])
        self.assertEqual(orch._user_sessions, {})

    def test_guard_can_be_turned_off_and_then_no_phone_is_asked(self):
        self.golden_phone()
        orch.ORCH_IMAGE_ACCOUNT_GUARD = "off"
        phone = PhoneAnswers(google_account=True)
        orch._control_get = phone
        self.session(self.phone(OWNER_A))
        self.assertEqual(phone.calls, [])

    def test_camera_phones_are_not_asked(self):
        orch._create_instance_record("http://10.0.9.8:8080", "camera-from-golden", runtime="cuttlefish",
                                     purpose="camera", extra={"golden_image": "ocid1.image.oc1..fakecam"})
        phone = PhoneAnswers(error=AssertionError("a camera phone has no Google apps to ask about"))
        orch._control_get = phone
        r = self.client.post("/sessions", json={"owner_user_id": OWNER_A, "purpose": "camera"}, headers=self.auth)
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        self.assertEqual(phone.calls, [])

    def test_mock_records_have_no_phone_to_ask(self):
        orch.ORCH_DEPLOY_MODE = "mock"
        phone = PhoneAnswers(error=AssertionError("a mock record was asked"))
        orch._control_get = phone
        self.session(self.phone(OWNER_A))
        self.assertEqual(phone.calls, [])

    def test_an_unknown_setting_leaves_the_guard_on(self):
        self.golden_phone()
        orch.ORCH_IMAGE_ACCOUNT_GUARD = "maybe"
        orch._control_get = PhoneAnswers(google_account=True)
        self.assertEqual(self.phone(OWNER_A).status_code, 409)


class ImageAccountGuardOci(OciBase):
    """The same guard on a phone launched by the OCI provider from ORCH_OCI_IMAGE_ID."""

    def test_launched_phone_whose_image_carries_an_account_is_refused_and_left_for_the_operator(self):
        self.phone.google_account = True
        r = self.lease(OWNER_A)
        self.assertEqual(r.status_code, 409, r.get_data(as_text=True))
        self.assertIn("image", r.get_json()["error"])
        self.assertEqual(orch._user_sessions, {})
        self.assertEqual(self.compute().terminates, [], "the orchestrator does not terminate it by itself")
        self.assertEqual(self.phone.asked()[0][0], "http://10.0.1.200:8080")
        self.assertEqual(len(self.compute().launches), 1)
        r2 = self.lease(OWNER_B)
        self.assertEqual(r2.status_code, 409)
        self.assertEqual(len(self.compute().launches), 1,
                         "the refused phone is offered again; no second launch from the same image")


# ---------------------------------------------------------------------------
# 5. A size limit per owner
# ---------------------------------------------------------------------------

class SizeLimit(Base):
    def test_default_limit_is_the_size_of_the_owners_volume(self):
        orch.ORCH_PHONE_DATA = "per_user"
        self.assertEqual(orch.ORCH_QUOTA_PHONE_GB, 8.0, "the default when ORCH_QUOTA_PHONE_GB is unset")
        self.assertEqual(inspect.signature(uv.VolumeManager.__init__).parameters["phone_quota_gb"].default, 8.0)
        self.session(self.phone(OWNER_A))
        p = self.vm.paths(OWNER_A, uv.KIND_PHONE)
        self.assertEqual(os.path.getsize(p["image"]), 8 * GIB, "the image cannot hold more than the limit")
        body = self.client.get(f"/volumes/{OWNER_A}", headers=self.auth).get_json()
        self.assertEqual(body["volumes"]["phone-data"]["limit_bytes"], 8 * GIB)
        self.host.used[p["mount"]] = 9 * GIB  # the phone tries to keep more than the limit
        full = self.client.get(f"/volumes/{OWNER_A}", headers=self.auth).get_json()["volumes"]["phone-data"]
        self.assertEqual((full["used_bytes"], full["used_pct"]), (8 * GIB, 100.0))

    def test_configured_limit_applies_to_a_new_owner(self):
        orch.ORCH_PHONE_DATA = "per_user"
        orch.set_volume_manager(self.manager(phone_quota_gb=2))
        self.session(self.phone(OWNER_B))
        image = orch.volume_manager().paths(OWNER_B, uv.KIND_PHONE)["image"]
        self.assertEqual(os.path.getsize(image), 2 * GIB)

    def test_refusal_says_so_when_the_host_cannot_hold_another_owners_limit(self):
        orch.ORCH_PHONE_DATA = "per_user"
        self.session(self.phone(OWNER_A))
        self.host.host_free = 12 * GIB  # 12 free - 8 for B < the 10 GiB floor
        r = self.phone(OWNER_B)
        self.assertEqual((r.status_code, r.get_json()["code"]), (507, "host_disk_low"))
        self.assertIn("low on disk space", r.get_json()["error"])
        self.assertFalse(os.path.exists(self.vm.paths(OWNER_B, uv.KIND_PHONE)["image"]))
        self.assert_no_trace(OWNER_A, r.get_data(as_text=True), "the refusal")

    def test_per_instance_phones_have_no_per_owner_limit_to_report(self):
        orch.ORCH_PHONE_DATA = "instance"
        orch.ORCH_BROWSER_PROFILE = "dir"
        self.session(self.phone(OWNER_A))
        r = self.client.get(f"/volumes/{OWNER_A}", headers=self.auth)
        self.assertEqual((r.status_code, r.get_json()["code"]), (404, "volumes_disabled"))


# ---------------------------------------------------------------------------
# 6. Nothing deletes an owner's volume unless that is what was asked
# ---------------------------------------------------------------------------

class NothingDeletesImplicitly(Base):
    def setUp(self):
        super().setUp()
        orch.ORCH_PHONE_DATA = "per_user"
        orch.ORCH_BROWSER_PROFILE = "dir"
        self.p = self.vm.paths(OWNER_A, uv.KIND_PHONE)

    def lease_with_marker(self):
        sess = self.session(self.phone(OWNER_A, ttl=600))
        self.host.write_file(self.p["mount"], MARKER, MARKER_BYTES)
        return sess

    def assert_volume_kept(self, when):
        self.assertTrue(os.path.isfile(self.p["image"]), f"{when}: the image file is gone")
        self.assertIn(self.p["image"], self.host.headers, f"{when}: the LUKS header was erased")
        self.assertEqual(self.host.files[self.p["image"]], {MARKER: MARKER_BYTES}, f"{when}: the data changed")
        destructive = [argv for argv in self.host.commands()
                       if argv[:2] in (("cryptsetup", "luksErase"),) or argv[0] == "mkfs.ext4"]
        self.assertEqual(len(destructive), 1, f"{when}: only the one mkfs of the first lease may run: {destructive}")

    def test_release_keeps_it(self):
        self.lease_with_marker()
        self.assertEqual(self.release(OWNER_A).status_code, 200)
        self.assert_volume_kept("after release")
        self.assertFalse(self.host.is_mounted(self.p["mount"]))

    def test_expiry_keeps_it(self):
        sess = self.lease_with_marker()
        orch._leases[sess["instance_id"]]["expires_at"] = time.time() - 1
        orch._volume_tick()
        self.assertNotIn(OWNER_A, orch._user_sessions)
        self.assert_volume_kept("after expiry")
        self.assertFalse(self.host.is_mounted(self.p["mount"]))

    def test_kill_switch_keeps_it(self):
        self.lease_with_marker()
        r = self.client.post(f"/sessions/{OWNER_A}/kill", headers=self.auth)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assert_volume_kept("after the kill switch")
        self.release(OWNER_A)
        self.assert_volume_kept("after the kill switch and a release")

    def test_another_owner_taking_the_phone_keeps_it(self):
        orch.ORCH_MAX_REDROID_INSTANCES = 1
        orch.ORCH_MAX_INSTANCES = 1
        self.lease_with_marker()
        self.release(OWNER_A)
        self.session(self.phone(OWNER_B))
        self.assertTrue(os.path.isfile(self.p["image"]))
        self.assertEqual(self.host.files[self.p["image"]], {MARKER: MARKER_BYTES})
        self.assertEqual([a for a in self.host.commands() if a[:2] == ("cryptsetup", "luksErase")], [])

    def test_restart_keeps_it(self):
        db = os.path.join(self.tmp, "state.sqlite3")
        orch.init_state(db)
        self.lease_with_marker()
        self._clear()
        orch.init_state(db)
        self.assert_volume_kept("after a restart")

    def test_deleting_the_phone_closes_the_owners_volume_and_keeps_it(self):
        sess = self.lease_with_marker()
        r = self.client.delete(f"/instances/{sess['instance_id']}", headers=self.auth)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assert_volume_kept("after DELETE /instances/<id>")
        self.assertFalse(self.host.is_mounted(self.p["mount"]),
                         "the phone is gone; its owner's volume must not stay open")
        self.assertFalse(self.host.mapper_exists(self.p["mapper"]))
        again = self.session(self.phone(OWNER_A))
        self.assertEqual(again.get("saved_state"), "resumed")
        self.assertEqual(self.host.read_file(self.p["mount"], MARKER), MARKER_BYTES)

    def test_delete_needs_the_owner_named_and_no_lease(self):
        self.lease_with_marker()
        url = f"/volumes/{OWNER_A}/phone-data"
        self.assertEqual(self.client.delete(url, headers=self.auth).status_code, 400)
        self.assertEqual(self.client.delete(url, json={"confirm": OWNER_B}, headers=self.auth).status_code, 400)
        self.assertEqual(self.client.delete(url, json={"confirm": OWNER_A}, headers=self.auth).status_code, 409)
        self.assertEqual(self.client.delete(url, json={"confirm": OWNER_A}).status_code, 401)
        self.assert_volume_kept("after four refused deletes")
        self.release(OWNER_A)
        done = self.client.delete(url, json={"confirm": OWNER_A}, headers=self.auth)
        self.assertEqual((done.status_code, done.get_json()["deleted"]), (200, True))
        self.assertFalse(os.path.exists(self.p["image"]))

    def test_only_the_two_delete_routes_can_reach_a_volume_delete(self):
        callers = set()
        for name, fn in inspect.getmembers(orch, inspect.isfunction):
            if fn.__module__ != orch.__name__:
                continue
            src = inspect.getsource(fn)
            if ".delete_volume(" in src or ".delete_token(" in src or "luksErase" in src:
                callers.add(name)
        self.assertEqual(callers, {"delete_volume", "delete_profile"})
        erasers = {name for name, fn in inspect.getmembers(uv.VolumeManager, inspect.isfunction)
                   if "luksErase" in inspect.getsource(fn)}
        self.assertEqual(erasers, {"delete_token"})


if __name__ == "__main__":
    unittest.main()
