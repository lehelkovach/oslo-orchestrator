#!/usr/bin/env python3
"""Camera phones on demand (ORCH_CAMERA_PROVIDER=oci), over the HTTP API and the fake OCI SDK.

No network, no credentials, no real phone: the OCI world is the one of
tests/test_oci_compute_provider.py, the phone's Control API is `FakePhone`
(the ingest routes of cuttlefish-cloud-phone's docs/api/control-api.md), and
background work runs when a test says so.
"""

import base64
import logging
import os
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import requests

from orchestrator import camera_hosts as cam
from orchestrator import hibernate as hib
from orchestrator import server as orch
from orchestrator import spend
from orchestrator.providers import oci_compute as ocp
from tests.test_oci_compute_provider import (
    FAKE_COMPARTMENT, FAKE_IMAGE, FAKE_SUBNET, Clock, FakeInstance, FakeServiceError, healthy, make_provider,
)

ENV = {"ORCH_CAMERA_OCI_IMAGE_ID": FAKE_IMAGE, "ORCH_OCI_SUBNET_ID": FAKE_SUBNET,
       "ORCH_OCI_COMPARTMENT_ID": FAKE_COMPARTMENT, "ORCH_OCI_AVAILABILITY_DOMAIN": "fake:PHX-AD-1",
       "ORCH_CONTROL_API_TOKEN": "phone-token-of-the-tests"}
PUBLIC_IP = "203.0.113.7"
KEY_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")  # what the phone accepts
CLOUD_WORDS = re.compile(r"oci|oracle|host|capacity|budget|cost|\$|cap\b|limit|oslo-camera|instance", re.I)
HOUR = 3600.0


class Deferred:
    def __init__(self):
        self.jobs = []

    def __call__(self, fn, name):
        self.jobs.append(fn)

    def run(self):
        jobs, self.jobs = self.jobs, []
        for fn in jobs:
            fn()
        return len(jobs)


class FakePhone:
    """The accepted key, every key it was ever told, and whether a stream is arriving."""

    def __init__(self):
        self.key = "unset"
        self.told = []
        self.publishing = False
        self.error = None
        self.answer = {"success": True}

    def post(self, api_url, path, payload=None, instance=None):
        assert path == "/ingest/key", path
        if self.error:
            raise self.error
        key = payload["stream_key"]
        assert key is None or KEY_RE.fullmatch(key), "the phone answers 400 to such a key"
        self.told.append(key)
        self.key = key
        return self.answer

    def get(self, api_url, path, instance=None):
        assert path == "/ingest", path
        if self.error:
            raise self.error
        return {"success": True, "publishing": self.publishing, "facing": "back",
                "since": "2026-12-24T10:00:00Z" if self.publishing else None}


class Base(unittest.TestCase):
    MAX_HOSTS = 1
    LAUNCHES = 2

    def setUp(self):
        self._saved = {k: getattr(orch, k) for k in (
            "ORCH_CAMERA_PROVIDER", "ORCH_DEPLOY_MODE", "ORCH_API_TOKEN", "ORCH_MAX_INSTANCES", "ORCH_STATE_DB",
            "ORCH_PHONE_PROVIDER", "_control_post", "_control_get")}
        orch.ORCH_CAMERA_PROVIDER = "oci"
        orch.ORCH_DEPLOY_MODE = "mock"
        orch.ORCH_PHONE_PROVIDER = ""
        orch.ORCH_API_TOKEN = "test-orch-token"
        orch.ORCH_MAX_INSTANCES = 5
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, self.db)
        self.addCleanup(self._restore)
        self.world = {"public_ip": PUBLIC_IP, "private_ip": "10.0.1.50"}
        # The 10th of next month: after every real timestamp a record gets, and no test crosses a month end.
        self.clock = Clock(spend._next_month(time.time()) + 10 * 24 * HOUR)
        self.phone = FakePhone()
        orch._control_post, orch._control_get = self.phone.post, self.phone.get
        self.http = healthy
        self.boot()
        self.client = orch.app.test_client()

    def _restore(self):
        for k, v in self._saved.items():
            setattr(orch, k, v)
        orch.set_camera_hosts(None)
        orch.set_hibernator(None)
        orch.init_state(":memory:")

    def boot(self):
        """A process start over the same state file and the same cloud."""
        config = ocp.camera_config_from_env({**ENV, "ORCH_CAMERA_OCI_MAX_INSTANCES": str(self.MAX_HOSTS),
                                             "ORCH_CAMERA_OCI_MAX_LAUNCHES_PER_HOUR": str(self.LAUNCHES)})
        self.provider, _, _ = make_provider(world=self.world, clock=self.clock, config=config,
                                            http_get=lambda url, timeout: self.http(url, timeout))
        self.jobs = Deferred()
        orch.set_camera_hosts(None, self.provider)
        orch.init_state(self.db)
        hosts = orch._build_camera_hosts(clock=self.clock, spawn=self.jobs)
        orch.set_camera_hosts(hosts, self.provider)
        self.hosts = hosts
        self.h = hib.Hibernator(
            config={**hib.config_from_env({}), "manage_owned": True, "_hostname": "test-runner"},
            compute=self.provider.clients()["compute"], records=orch._hibernate_records, busy=orch._hibernate_busy,
            clock=self.clock, sleep=self.clock.sleep, http_get=lambda url, timeout: self.http(url, timeout),
            spawn=self.jobs, on_event=orch._camera_host_event, start_guard=orch._camera_start_guard)
        orch.set_hibernator(self.h)

    # ---- what a caller does
    def call(self, method, path, **kw):
        return self.client.open(path, method=method, headers={"Authorization": "Bearer test-orch-token"}, **kw)

    def ask(self, owner="alice", **more):
        return self.call("POST", "/sessions", json={"owner_user_id": owner, "purpose": "camera",
                                                    "ttl_seconds": 3600, **more})

    def lease(self, owner="alice"):
        """Ask until the phone is there, as OSLO does."""
        for _ in range(4):
            r = self.ask(owner)
            if r.status_code != 503:
                break
            self.jobs.run()
        self.assertIn(r.status_code, (200, 201), r.get_data(as_text=True))
        return r.get_json()["session"]

    def release(self, owner="alice"):
        return self.call("DELETE", f"/sessions/{owner}?purpose=camera")

    def expire(self, owner="alice"):
        inst = orch._phone_session(owner, "camera")[1]["instance_id"]
        orch._leases[inst]["expires_at"] = 1

    def idle_out(self):
        """The lease is over and the idle window passes: the hibernator stops the host."""
        self.h.tick()
        self.clock.now += 11 * 60
        self.h.tick()
        self.jobs.run()

    # ---- what the cloud saw
    @property
    def launches(self):
        return [d for c in self.world.get("computes", [self.world.get("compute")]) if c for d in c.launches]

    def state(self, ocid=None):
        ocid = ocid or next(iter(self.world["instances"]))
        return self.world["instances"][ocid].lifecycle_state

    def alerts(self, kind=None):
        return [a for a in self.call("GET", "/admin/alerts").get_json()["alerts"] if kind in (None, a["kind"])]

    def assertPlain(self, response, code, status="unavailable"):
        self.assertEqual(response.status_code, 503, response.get_data(as_text=True))
        body = response.get_json()
        self.assertEqual((body["status"], body["code"]), (status, code))
        self.assertNotRegex(" ".join(str(v) for k, v in body.items() if k != "instance_id"), CLOUD_WORDS)
        self.assertNotIn("host", body)
        return body


class CreateTests(Base):
    def test_a_request_with_no_host_answers_waking_and_a_retry_finds_the_phone(self):
        r = self.ask()
        body = self.assertPlain(r, "waking", "waking")
        self.assertRegex(body["error"], r"about \d+ min")
        self.assertGreater(body["eta_seconds"], 0)
        self.assertEqual(r.headers["Retry-After"], str(body["retry_after"]))
        self.assertEqual(self.launches, [], "the request itself did not wait for the cloud")
        self.jobs.run()
        r = self.ask()
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        ingest = r.get_json()["session"]["ingest"]
        key = ingest["stream_key"]
        self.assertRegex(key, KEY_RE)
        self.assertNotEqual(key, "cam")
        self.assertEqual(ingest, {"rtmp_url": f"rtmp://{PUBLIC_IP}/live/{key}", "server": f"rtmp://{PUBLIC_IP}/live",
                                  "stream_key": key, "rtmp_app": "live", "host": PUBLIC_IP})
        self.assertEqual(self.phone.key, key, "the phone was told before the caller")

    def test_the_machine_asked_for(self):
        self.lease()
        d = self.launches[0]
        self.assertEqual((d.shape, d.shape_config.ocpus, d.shape_config.memory_in_gbs),
                         ("VM.Standard.E5.Flex", 4.0, 32.0))
        self.assertTrue(d.create_vnic_details.assign_public_ip)
        self.assertFalse(hasattr(d.create_vnic_details, "nsg_ids"))
        self.assertEqual(d.freeform_tags["oslo-role"], "camera-phone")
        self.assertNotIn("alice", d.display_name)
        inst = orch._instances[orch._phone_session("alice", "camera")[1]["instance_id"]]
        self.assertEqual((inst["runtime"], inst["api_url"]), ("cuttlefish", "http://10.0.1.50:8080"))

    def test_retries_and_concurrent_requests_make_one_host(self):
        threads = [threading.Thread(target=self.ask, args=(o,)) for o in ["alice"] * 6 + ["bob"] * 6]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.ask()
        self.assertEqual(self.jobs.run(), 1)
        self.assertEqual(len(self.launches), 1)

    def test_a_failed_creation_is_said_once_and_may_be_tried_again_within_the_launch_cap(self):
        self.world["launch_error"] = FakeServiceError(500, "InternalError", "Out of host capacity.")
        self.ask()
        self.jobs.run()
        self.assertPlain(self.ask(), "start_failed")
        alert = self.alerts("launch_failed")[0]
        self.assertIn("no free capacity", alert["text"])
        self.assertPlain(self.ask(), "waking", "waking")  # the second try
        self.jobs.run()
        self.assertPlain(self.ask(), "start_failed")
        self.assertPlain(self.ask(), "no_phone_free")  # two launches this hour
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(len(self.alerts("launch_failed")), 2)
        self.assertEqual(len(self.alerts("hosts_cap")), 1)
        self.world["launch_error"] = None
        self.clock.now += HOUR
        self.lease()

    def test_a_new_host_that_never_answers_is_removed_and_not_charged_further(self):
        self.http = lambda url, timeout: (200, {"status": "degraded"})
        self.ask()
        self.jobs.run()
        self.assertPlain(self.ask(), "start_failed")
        self.assertEqual(self.state(), "TERMINATING")
        before = self.hosts.spend()["usd"]
        self.clock.now += 5 * HOUR
        self.hosts.tick()
        self.assertEqual(self.hosts.spend()["usd"], before)
        self.assertEqual(self.hosts.spend()["hosts"][0]["state"], "gone")

    def test_an_unfinished_host_that_cannot_be_removed_is_kept_counted_and_stopped(self):
        self.http = lambda url, timeout: (200, {"status": "degraded"})
        self.world["terminate_error"] = FakeServiceError(409, "IncorrectState", "busy")
        self.ask()
        self.jobs.run()
        self.assertPlain(self.ask(), "start_failed")
        self.assertIn("will be stopped when idle", self.alerts("launch_failed")[0]["text"])
        self.assertEqual(self.provider.caps()["live"], 1)
        self.assertPlain(self.ask(), "waking", "waking")  # running, but its phone has never answered
        self.jobs.run()
        self.assertPlain(self.ask(), "start_failed")
        self.idle_out()
        self.assertEqual(self.state(), "STOPPED")
        self.http = healthy
        self.lease()
        self.assertEqual(len(self.launches), 1, "the next request starts that one")

    def test_a_launch_whose_answer_was_lost_is_looked_for_before_the_next(self):
        compute = self.provider.clients()["compute"]
        real = compute.launch_instance

        def lost(details):
            real(details)
            raise ConnectionError("no answer")

        compute.launch_instance = lost
        self.ask()
        self.jobs.run()
        self.assertPlain(self.ask(), "start_failed")
        compute.launch_instance = real
        self.hosts.tick()
        self.lease()
        self.assertEqual(len(self.launches), 1)

    def test_provision_false_makes_nothing(self):
        self.assertPlain(self.ask(provision=False), "no_phone_free")
        self.assertEqual(self.jobs.run(), 0)

    def test_the_other_doors_do_not_make_or_hand_out_a_camera_host(self):
        self.assertEqual(self.call("POST", "/instances", json={"purpose": "camera"}).status_code, 409)
        inst = self.lease()["instance_id"]
        self.release()
        r = self.call("POST", f"/instances/{inst}/lease", json={"owner": "alice"})
        self.assertEqual((r.status_code, r.get_json()["code"]), (409, "use_sessions"))
        with self.assertRaises(RuntimeError):
            orch._get_or_create_instance(purpose="camera")
        self.assertEqual(len(self.launches), 1)


class ReuseTests(Base):
    def test_released_then_idle_the_host_is_stopped_not_terminated_and_started_again(self):
        first = self.lease()
        self.assertEqual(self.release().status_code, 200)
        self.idle_out()
        self.assertEqual(self.state(), "STOPPED")
        self.assertPlain(self.ask(), "waking", "waking")
        self.jobs.run()
        r = self.ask()
        again = r.get_json()["session"]
        self.assertEqual(again["instance_id"], first["instance_id"])
        self.assertEqual(again["saved_state"], "resumed")
        self.assertEqual(len(self.launches), 1)
        self.assertEqual([a for _, a in self.world["actions"]], ["SOFTSTOP", "START"])
        self.assertEqual(self.world["compute"].terminates, [])

    def test_a_phone_in_use_is_not_stopped(self):
        self.lease()
        for _ in range(5):
            self.clock.now += 20 * 60
            self.h.tick()
        self.assertEqual(self.jobs.run(), 0)
        self.assertEqual(self.state(), "RUNNING")

    def test_the_address_is_read_again_after_a_stop_and_start(self):
        self.lease()
        self.release()
        self.idle_out()
        self.world["public_ip"] = "203.0.113.99"
        self.assertEqual(self.lease()["ingest"]["server"], "rtmp://203.0.113.99/live")

    def test_a_host_protected_by_the_denylist_is_not_stopped(self):
        self.lease()
        self.release()
        self.h.config["denylist"] = ["oslo-camera"]
        self.idle_out()
        self.assertEqual(self.state(), "RUNNING")

    def test_a_failed_start_is_plain_for_the_person_and_exact_for_the_operator(self):
        self.lease()
        self.release()
        self.idle_out()
        self.world["action_errors"] = {"START": FakeServiceError(500, "InternalError", "Out of host capacity.")}
        self.ask()
        self.jobs.run()
        self.assertPlain(self.ask(), "start_failed")
        self.assertIsNone(orch._phone_session("alice", "camera")[1], "a phone that cannot start is not held")
        self.assertEqual(len(self.alerts("capacity")), 1)
        self.assertEqual(self.alerts("launch_failed"), [])

    def test_a_host_that_cannot_be_stopped_is_an_alert_once_a_day(self):
        self.lease()
        self.release()
        self.world["action_errors"] = {"SOFTSTOP": FakeServiceError(500, "InternalError", "boom")}
        for _ in range(3):
            self.idle_out()
        self.assertEqual(len(self.alerts("stop_failed")), 1)
        self.assertIn("0.184 an hour", self.alerts("stop_failed")[0]["text"])

    def test_a_host_deleted_outside_the_orchestrator_is_forgotten(self):
        self.lease()
        self.world["instances"].clear()
        self.hosts.tick()
        self.assertEqual(orch._instances, {})
        self.assertEqual(self.call("GET", "/sessions/alice?purpose=camera").status_code, 404)
        self.assertEqual(self.provider.caps()["live"], 0)

    def test_a_host_stopped_outside_the_orchestrator_is_started_for_the_next_lease(self):
        self.lease()
        self.release()
        next(iter(self.world["instances"].values())).lifecycle_state = "STOPPED"
        self.hosts.tick()
        self.assertPlain(self.ask(), "waking", "waking")
        self.jobs.run()
        self.assertEqual(self.ask().status_code, 200)

    def test_the_operator_can_delete_a_host(self):
        inst = self.lease()["instance_id"]
        told = len(self.phone.told)
        self.assertEqual(self.call("DELETE", f"/instances/{inst}").status_code, 200)
        self.assertEqual(self.state(), "TERMINATING")
        self.assertEqual((orch._instances, len(self.phone.told)), ({}, told))
        self.assertEqual(self.h.report("ocid1.instance.oc1.phx.fake1"), None)


class BootTests(Base):
    def stray(self, name="oslo-camera-stray", state="RUNNING", role="camera-phone"):
        ocid = f"ocid1.instance.oc1.phx.{name}"
        self.world.setdefault("instances", {})[ocid] = FakeInstance(
            id=ocid, display_name=name, lifecycle_state=state,
            freeform_tags={"oslo-role": role, "oslo-owner": "alice", "oslo-created": "2020-01-01T00:00:00Z"})
        return ocid

    def test_a_restart_never_terminates_a_camera_host_and_hands_an_unknown_one_to_nobody(self):
        ocid = self.stray()
        self.hosts.tick()
        self.assertEqual(self.provider.clients()["compute"].terminates, [])
        for owner in ("alice", "bob"):
            self.assertPlain(self.ask(owner), "no_phone_free")
        self.assertIn("no record of", self.alerts("hosts_cap")[0]["text"])
        self.idle_out()
        self.assertEqual(self.state(ocid), "STOPPED")
        self.boot()
        self.hosts.tick()
        self.assertPlain(self.ask(), "no_phone_free")

    def test_the_automation_clean_up_does_not_see_camera_hosts(self):
        self.stray()
        automation, world, _ = make_provider(world=self.world, clock=self.clock)
        self.assertEqual(automation.reconcile([]), {"adopted": [], "terminated": [], "kept": []})

    def test_a_creation_cut_off_by_a_restart_is_found_and_used(self):
        self.ask()
        name = next(iter(self.hosts._pending))
        self.boot()  # the thread died with the process; the cloud had made the machine
        self.stray(name=name)
        self.hosts.tick()
        self.assertPlain(self.ask(), "waking", "waking")  # it may still be starting: its /health is waited for
        self.assertEqual(self.lease()["name"], name)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.hosts._pending, {})

    def test_the_first_creation_waits_for_a_look_at_what_exists(self):
        self.world["list_error"] = FakeServiceError(401, "NotAuthenticated", "no")
        self.ask()
        self.jobs.run()
        self.assertPlain(self.ask(), "start_failed")
        self.assertEqual(self.launches, [], "nothing is made while the existing hosts are unknown")
        self.world["list_error"] = None
        self.lease()

    def test_a_restart_keeps_the_lease_and_its_host(self):
        first = self.lease()
        self.boot()
        self.hosts.tick()
        r = self.ask()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["session"], {**first, "expires_at": r.get_json()["session"]["expires_at"]})
        self.assertEqual(len(orch._instances), 1)


class KeyTests(Base):
    def test_renewing_a_live_lease_keeps_the_key_and_does_not_touch_the_phone(self):
        first = self.lease()
        self.assertEqual(len(self.phone.told), 1)
        for restart in (False, False, True, False):
            if restart:
                self.boot()  # setting a key cuts the stream, so a restart must not either
            r = self.ask()
            self.assertEqual(r.status_code, 200)
            again = r.get_json()
            self.assertFalse(again["created"])
            self.assertEqual(again["session"]["lease_id"], first["lease_id"])
            self.assertEqual(again["session"]["ingest"], first["ingest"])
            self.hosts.tick()
        self.assertEqual(self.phone.told, [first["ingest"]["stream_key"]])

    def test_release_stops_the_key_and_the_next_lease_gets_another(self):
        one = self.lease()["ingest"]["stream_key"]
        self.release()
        self.assertIsNone(self.phone.key)
        two = self.lease()["ingest"]["stream_key"]
        self.assertNotEqual(one, two)
        self.assertEqual(self.phone.told, [one, None, two])

    def test_expiry_stops_the_key(self):
        one = self.lease()["ingest"]["stream_key"]
        self.expire()
        orch._camera_tick()
        self.assertIsNone(self.phone.key)
        self.assertIsNone(orch._phone_session("alice", "camera")[1])
        self.assertNotEqual(self.lease()["ingest"]["stream_key"], one)

    def test_a_late_tick_does_not_end_the_lease_that_replaced_a_lapsed_one(self):
        old = self.lease()
        self.expire()
        new = self.lease()
        self.assertIsNone(orch._release_user_session("alice\x1fcamera", lease_id=old["lease_id"]))
        orch._camera_tick()
        self.assertEqual(self.phone.key, new["ingest"]["stream_key"])

    def test_a_phone_that_was_away_is_told_later(self):
        self.lease()
        self.phone.error = requests.exceptions.ConnectionError("away")
        self.assertEqual(self.release().status_code, 200)
        orch._camera_tick()
        self.phone.error = None
        self.boot()
        orch._camera_tick()
        self.assertIsNone(self.phone.key)
        told = len(self.phone.told)
        orch._camera_tick()
        self.assertEqual(len(self.phone.told), told)

    def test_no_key_no_session(self):
        self.ask()
        self.jobs.run()
        for broken in ("error", "answer", "address"):
            self.phone.error = requests.exceptions.ConnectionError("away") if broken == "error" else None
            self.phone.answer = {"success": False} if broken == "answer" else {"success": True}
            self.world["public_ip"] = None if broken == "address" else PUBLIC_IP
            if broken == "address":
                for inst in orch._instances.values():
                    inst["public_ip"] = None
            r = self.ask()
            self.assertPlain(r, "start_failed")
            self.assertIsNone(orch._phone_session("alice", "camera")[1])
            self.assertFalse(any(orch._is_lease_valid(i) for i in orch._instances))
        self.assertEqual(len(self.alerts("launch_failed")), 1)
        self.world["public_ip"] = PUBLIC_IP
        self.assertEqual(self.ask().status_code, 201)

    def test_a_lease_that_ends_while_its_key_is_being_set_gets_no_key(self):
        self.ask()
        self.jobs.run()
        post = self.phone.post

        def slow(api_url, path, payload=None, instance=None):
            if payload["stream_key"]:
                orch._user_sessions.clear()  # released by another request
                orch._leases.clear()
            return post(api_url, path, payload, instance)

        orch._control_post = slow
        self.assertPlain(self.ask(), "start_failed")
        orch._control_post = post
        orch._camera_tick()
        self.assertIsNone(self.phone.key)

    def test_the_key_is_in_the_holders_answers_and_nowhere_else(self):
        records = []
        handler = logging.Handler()
        handler.emit = lambda r: records.append(r.getMessage())
        root = logging.getLogger("orchestrator")
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        # The real Control API call, so its own log line is in the picture.
        real_post = requests.post

        class Resp:
            is_redirect, status_code = False, 200

            @staticmethod
            def raise_for_status():
                pass

            @staticmethod
            def json():
                return {"success": True}

        sent = []
        requests.post = lambda url, json=None, **kw: (sent.append(json), Resp)[1]
        self.addCleanup(setattr, requests, "post", real_post)
        orch._control_post = self._saved["_control_post"]
        key = self.lease()["ingest"]["stream_key"]
        self.assertEqual(sent, [{"stream_key": key}])
        self.assertEqual(self.call("GET", "/sessions/alice?purpose=camera").get_json()["ingest"]["stream_key"], key)
        self.assertEqual(self.call("GET", "/sessions/alice/ingest").get_json()["stream_key"], key)
        for path in ("/sessions", "/instances", "/logs?n=1000", "/admin/spend", "/admin/alerts", "/health", "/hosts",
                     "/pool"):
            self.assertNotIn(key, self.call("GET", path).get_data(as_text=True), path)
        self.assertNotIn(key, "\n".join(records))
        self.assertTrue(any("/ingest/key payload={'stream_key': '***'}" in line for line in records))
        with open(self.db, "rb") as f:
            stored = f.read()
        if os.path.exists(self.db + "-wal"):
            with open(self.db + "-wal", "rb") as f:
                stored += f.read()
        self.assertNotIn(key.encode(), stored)
        self.assertIn(b"nonce", stored)

    def test_the_relay_does_not_set_keys(self):
        self.ask()
        self.jobs.run()
        ticket = self.ask().get_json()["ticket"]
        for path in ("ingest/key", "ingest//key", "ingest/./key", "./config"):
            r = self.client.post(f"/relay/phone/{path}", headers={"Authorization": f"Bearer {ticket}"},
                                 json={"stream_key": "x" * 20})
            self.assertEqual((r.status_code, r.get_json()["code"]), (403, "path_denied"), path)


class IngestRouteTests(Base):
    def test_whether_a_stream_arrives(self):
        ingest = self.lease()["ingest"]
        r = self.call("GET", "/sessions/alice/ingest?purpose=camera")
        self.assertEqual(r.get_json(), {"success": True, "publishing": False, "since": None,
                                        "server": ingest["server"], "stream_key": ingest["stream_key"]})
        self.phone.publishing = True
        body = self.call("GET", "/sessions/alice/ingest?purpose=camera").get_json()
        self.assertEqual((body["publishing"], body["since"]), (True, "2026-12-24T10:00:00Z"))

    def test_somebody_elses_lease_looks_like_no_lease(self):
        missing = self.call("GET", "/sessions/nobody/ingest?purpose=camera")
        self.assertEqual((missing.status_code, missing.get_json()), (404, {"error": "session not found"}))
        self.lease("alice")
        self.call("POST", "/sessions", json={"owner_user_id": "bob"})  # an ordinary phone, no camera
        for owner in ("bob", "nobody", "alice%1Fcamera"):
            r = self.call("GET", f"/sessions/{owner}/ingest?purpose=camera")
            self.assertEqual((r.status_code, r.get_json()), (404, missing.get_json()), owner)
        self.expire("alice")
        r = self.call("GET", "/sessions/alice/ingest?purpose=camera")
        self.assertEqual((r.status_code, r.get_json()), (404, missing.get_json()))

    def test_a_phone_that_does_not_answer_is_json(self):
        self.lease()
        self.phone.error = requests.exceptions.ConnectionError("away")
        r = self.call("GET", "/sessions/alice/ingest")
        self.assertEqual((r.status_code, r.get_json()["code"]), (502, "upstream_unreachable"))

    def test_a_lease_whose_host_is_starting_says_waking(self):
        self.lease()
        self.release()
        self.idle_out()
        self.ask()
        self.assertPlain(self.call("GET", "/sessions/alice/ingest"), "waking", "waking")
        self.jobs.run()
        self.assertPlain(self.call("GET", "/sessions/alice/ingest"), "waking", "waking")

    def test_the_new_routes_need_the_token(self):
        for path in ("/sessions/alice/ingest", "/admin/spend", "/admin/alerts"):
            self.assertEqual(self.client.get(path).status_code, 401, path)
            ticket = {"Authorization": "Bearer ort_not-a-token"}
            self.assertEqual(self.client.get(path, headers=ticket).status_code, 401, path)


class IsolationTests(Base):
    MAX_HOSTS = 2

    def test_another_person_never_gets_a_phone_with_somebodys_state(self):
        a = self.lease("alice")
        self.release("alice")
        b = self.lease("bob")
        self.assertNotEqual(a["instance_id"], b["instance_id"])
        self.assertNotIn("alice", str(b))
        self.release("bob")
        self.assertPlain(self.ask("carol"), "no_phone_free")
        self.assertEqual(self.lease("alice")["instance_id"], a["instance_id"])
        self.assertEqual(self.lease("bob")["instance_id"], b["instance_id"])

    def test_a_new_host_is_kept_for_who_asked_for_it(self):
        self.ask("alice")
        self.jobs.run()
        self.assertPlain(self.ask("bob"), "waking", "waking")  # his own is made, hers is not taken
        self.assertEqual(self.lease("alice")["name"], self.launches[0].display_name)

    def test_a_camera_phone_is_a_second_lease_beside_the_ordinary_one(self):
        plain = self.call("POST", "/sessions", json={"owner_user_id": "alice"}).get_json()
        self.ask("alice")
        self.jobs.run()
        camera = self.ask("alice").get_json()
        self.assertNotEqual(plain["session"]["lease_id"], camera["session"]["lease_id"])
        self.assertTrue(orch._lease_check({"kind": "phone", "owner": "alice",
                                           "lease_id": plain["session"]["lease_id"]})[0])
        for body in (plain, camera):
            inst = orch._phone_instance_for({"owner": "alice", "lease_id": body["session"]["lease_id"]})
            self.assertEqual(inst["id"], body["session"]["instance_id"])
        minted = self.call("POST", "/tickets", json={"owner_user_id": "alice", "purpose": "camera"})
        self.assertEqual(minted.status_code, 201)
        foreign = self.call("POST", "/tickets", json={"owner_user_id": "bob",
                                                      "lease_id": camera["session"]["lease_id"]})
        self.assertEqual(foreign.status_code, 403)
        self.assertEqual(self.release("alice").get_json()["session"]["purpose"], "camera")
        self.assertEqual(self.release("alice").status_code, 404)
        self.assertEqual(self.call("GET", "/sessions/alice").get_json()["lease_id"], plain["session"]["lease_id"])

    def test_a_run_lands_on_the_phone_whose_lease_it_names(self):
        plain = self.call("POST", "/sessions", json={"owner_user_id": "alice"}).get_json()["session"]
        camera = self.lease("alice")
        for sess, purpose in ((plain, "automation"), (camera, "camera")):
            for named in ({"lease_id": sess["lease_id"]}, {"instance_id": sess["instance_id"]}, {}):
                run = {"owner_user_id": "alice", "purpose": purpose, **named}
                self.assertEqual(orch._phone_for_run(run)["id"], sess["instance_id"], (purpose, named))
            with self.assertRaises(orch.RunRefused):
                orch._phone_for_run({"owner_user_id": "bob", "purpose": purpose, "lease_id": sess["lease_id"]})

    def test_an_owner_id_cannot_name_somebodys_camera_session(self):
        self.lease("alice")
        r = self.call("POST", "/sessions", json={"owner_user_id": "alice\x1fcamera"})
        self.assertEqual(r.status_code, 400)
        for method in ("GET", "DELETE"):
            self.assertEqual(self.call(method, "/sessions/alice%1Fcamera").status_code, 404)
        self.assertEqual(self.call("POST", "/sessions/alice%1Fcamera/kill").status_code, 404)
        self.assertEqual(self.call("GET", "/sessions/alice?purpose=camera").status_code, 200)


class CameraByDefaultTests(Base):
    """ORCH_DEFAULT_PURPOSE=camera: a caller that names no purpose (OSLO's ordinary phone tools) gets the camera phone."""

    def setUp(self):
        env = patch.dict(os.environ, {"ORCH_DEFAULT_PURPOSE": "camera"})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()

    def plain(self, owner="alice"):
        return self.call("POST", "/sessions", json={"owner_user_id": owner, "ttl_seconds": 3600, "provision": False})

    def test_a_caller_that_names_nothing_gets_the_persons_camera_phone(self):
        camera = self.lease("alice")
        again = self.plain("alice")
        self.assertEqual(again.status_code, 200, again.get_data(as_text=True))
        body = again.get_json()
        self.assertEqual(body["session"]["lease_id"], camera["lease_id"])
        self.assertEqual(body["session"]["ingest"]["stream_key"], camera["ingest"]["stream_key"])
        self.assertEqual(self.phone.told, [camera["ingest"]["stream_key"]])  # the running stream is not cut
        self.assertTrue(body["ticket"] and body["relay"]["phone_api_url"])
        minted = self.call("POST", "/tickets", json={"owner_user_id": "alice"})
        self.assertEqual(minted.status_code, 201, minted.get_data(as_text=True))
        self.assertEqual(orch._tickets.check(minted.get_json()["ticket"], kind="phone")["lease_id"], camera["lease_id"])
        self.assertEqual(self.call("GET", "/sessions/alice").get_json()["lease_id"], camera["lease_id"])
        self.assertEqual(self.call("DELETE", "/sessions/alice").get_json()["session"]["purpose"], "camera")
        self.assertEqual(self.call("GET", "/sessions/alice?purpose=camera").status_code, 404)

    def test_no_ordinary_phone_is_made_beside_it(self):
        camera = self.lease("alice")
        asked = self.call("POST", "/sessions", json={"owner_user_id": "alice"})  # may make a phone: provision is on
        self.assertEqual(asked.get_json()["session"]["lease_id"], camera["lease_id"])
        self.assertEqual([i["purpose"] for i in orch._instances.values()], ["camera"])

    def test_a_caller_that_does_not_ask_for_a_new_host_gets_none(self):
        self.assertPlain(self.plain("alice"), "no_phone_free")
        self.assertEqual(self.launches, [])


class SpendTests(Base):
    def test_the_report(self):
        self.lease()
        self.clock.now += 2 * HOUR
        self.hosts.tick()
        out = self.call("GET", "/admin/spend").get_json()
        self.assertEqual(set(out), {"month", "usd", "limit_usd", "hosts"})
        self.assertRegex(out["month"], r"^\d{4}-\d\d$")
        self.assertEqual(out["limit_usd"], 20.0)
        host, = out["hosts"]
        self.assertEqual(set(host), {"name", "state", "in_use", "idle_seconds", "hours_month", "usd_month"})
        self.assertEqual((host["state"], host["in_use"]), ("running", True))
        self.assertNotIn("alice", str(out))
        self.assertNotIn("ocid1", str(out))

    def test_a_stopped_host_costs_no_running_time(self):
        self.lease()
        self.release()
        self.idle_out()
        self.hosts.tick()
        usd = self.hosts.meter.month_usd()
        self.assertGreater(usd, 0)
        self.clock.now += 30 * HOUR
        self.hosts.tick()
        self.assertAlmostEqual(self.hosts.meter.month_usd(), usd)
        self.assertEqual(self.hosts.spend()["hosts"][0]["state"], "stopped")

    def test_at_the_limit_nothing_is_made_or_started_but_a_phone_in_use_stays(self):
        self.lease()
        self.hosts.meter.config["month_usd"] = 0.0
        self.hosts.tick()
        self.assertEqual(len(self.alerts("spend_cap")), 1)
        self.assertEqual(self.ask().status_code, 200, "a live lease is renewed")
        self.release()
        self.idle_out()
        self.assertPlain(self.ask(), "no_phone_free")
        self.assertEqual(self.state(), "STOPPED")
        name = next(iter(self.world["instances"].values())).display_name
        self.assertPlain(self.call("POST", f"/hosts/{name}/wake", json={}), "no_phone_free")
        self.assertIsNone(orch._phone_session("alice", "camera")[1])
        self.assertPlain(self.ask("bob"), "no_phone_free")
        self.assertEqual(self.jobs.run(), 0)
        self.assertEqual(len(self.alerts("spend_cap")), 1)

    def test_at_the_limit_no_first_host_is_made(self):
        self.hosts.meter.config["month_usd"] = 0.0
        self.assertPlain(self.ask(), "no_phone_free")
        self.assertEqual(self.jobs.run(), 0)
        self.assertEqual(len(self.alerts("spend_cap")), 1)

    def test_a_long_lease_is_an_alert_once(self):
        self.lease()
        self.clock.now += 3.9 * HOUR
        self.hosts.tick()
        self.assertEqual(self.alerts("long_lease"), [])
        self.clock.now += 0.2 * HOUR
        self.hosts.tick()
        self.boot()
        self.hosts.tick()
        self.assertEqual(len(self.alerts("long_lease")), 1)

    def test_alerts_after_a_number(self):
        self.hosts.alerts.add("capacity", "one")
        self.hosts.alerts.add("capacity", "two")
        out = self.call("GET", "/admin/alerts?after=1").get_json()
        self.assertEqual(([a["text"] for a in out["alerts"]], out["last_seq"]), (["two"], 2))
        self.assertEqual(self.call("GET", "/admin/alerts?after=x").status_code, 400)


class ConfigTests(unittest.TestCase):
    def refusal(self, name="oci", db="/x/state.db", **env):
        return cam.config_refusal(name, db, {**ENV, **env})

    def test_refusals_at_start(self):
        self.assertIsNone(self.refusal())
        self.assertIsNone(self.refusal(name=""))
        self.assertIn("must be unset or 'oci'", self.refusal(name="aws"))
        self.assertIn("needs ORCH_CAMERA_OCI_IMAGE_ID", self.refusal(ORCH_CAMERA_OCI_IMAGE_ID=""))
        self.assertIn("ORCH_CAMERA_PROVIDER=oci", self.refusal(ORCH_CAMERA_OCI_IMAGE_ID=""))
        self.assertIn("Arm", self.refusal(ORCH_CAMERA_OCI_SHAPE="VM.Standard.A1.Flex"))
        self.assertIn("ORCH_CAMERA_OCI_OCPUS", self.refusal(ORCH_CAMERA_OCI_OCPUS="four"))
        self.assertIn("ORCH_STATE_DB", self.refusal(db=""))
        self.assertIn("hibernation", self.refusal(HIBERNATE="0"))
        self.assertIn("hibernation", self.refusal(ORCH_HIBERNATE_OCI_AUTH="config"))
        self.assertIn("NAME_PREFIX", self.refusal(ORCH_CAMERA_OCI_NAME_PREFIX="cloud-phone-orch-cam"))
        self.assertIn("ORCH_CAMERA_MONTH_USD", self.refusal(ORCH_CAMERA_MONTH_USD="-3"))

    def test_config_and_what_is_shared(self):
        cfg = ocp.camera_config_from_env({**ENV, "ORCH_OCI_OCPUS": "2", "ORCH_OCI_MAX_INSTANCES": "9",
                                          "ORCH_OCI_PROVIDER_AUTH": "instance_principal",
                                          "ORCH_CAMERA_OCI_SUBNET_ID": "ocid1.subnet.oc1.phx.public",
                                          "ORCH_CAMERA_OCI_NSG_IDS": "nsg-a, nsg-b"})
        self.assertEqual((cfg["subnet_id"], cfg["compartment_id"], cfg["auth"]),
                         ("ocid1.subnet.oc1.phx.public", FAKE_COMPARTMENT, "instance_principal"))
        self.assertEqual((cfg["shape"], cfg["ocpus"], cfg["memory_gb"]), ("VM.Standard.E5.Flex", 4.0, 32.0))
        self.assertEqual((cfg["max_instances"], cfg["max_launches_per_hour"]), (1, 2))
        self.assertEqual(cfg["nsg_ids"], ["nsg-a", "nsg-b"])
        provider, world, _ = make_provider(world={"public_ip": PUBLIC_IP}, config=cfg)
        self.assertEqual(provider.launch("a")["public_ip"], PUBLIC_IP)
        self.assertEqual(world["compute"].launches[0].create_vnic_details.nsg_ids, ["nsg-a", "nsg-b"])

    def test_a_new_host_gets_the_control_api_token_at_launch_and_it_is_not_logged(self):
        token = "phone-token-0123456789abcdef"
        cfg = ocp.camera_config_from_env({**ENV, "ORCH_CONTROL_API_TOKEN": token})
        provider, world, _ = make_provider(world={"public_ip": PUBLIC_IP}, config=cfg)
        with self.assertLogs("orchestrator.oci", "DEBUG") as logs:
            provider.launch("a")
        self.assertNotIn(token, "\n".join(logs.output) + repr(provider.config) + str(provider.__dict__))
        user_data = base64.b64decode(world["compute"].launches[0].metadata["user_data"]).decode()
        self.assertTrue(user_data.startswith("#cloud-config\n"))
        self.assertIn("path: /etc/cloud-phone/control-api.env", user_data)
        self.assertIn("permissions: '0600'", user_data)
        self.assertIn(f"      API_TOKEN={token}\n", user_data)

    def test_the_token_must_be_the_phones_own_and_fit_one_line(self):
        self.assertIn("ORCH_CONTROL_API_TOKEN", self.refusal(ORCH_CONTROL_API_TOKEN=""))
        for bad in ("short", "0123456789abcdef\nX: 1", "0123456789 abcdef"):
            why = self.refusal(ORCH_CONTROL_API_TOKEN=bad)
            self.assertIn("ORCH_CONTROL_API_TOKEN", why)
            self.assertNotIn(bad, why)
        self.assertIn("different", self.refusal(ORCH_API_TOKEN=ENV["ORCH_CONTROL_API_TOKEN"]))

    def test_an_automation_host_is_launched_as_before(self):
        provider, world, _ = make_provider()
        provider.launch("a")
        self.assertFalse(hasattr(world["compute"].launches[0], "metadata"))

    def test_a_host_without_a_public_address_is_not_a_camera_phone(self):
        provider, world, _ = make_provider(world={}, config=ocp.camera_config_from_env(ENV))
        with self.assertRaises(ocp.ProviderError) as ctx:
            provider.launch("a")
        self.assertIn("no public IP", str(ctx.exception))

    def test_unset_is_the_old_behaviour(self):
        orch._instances.clear()
        orch._user_sessions.clear()
        orch._leases.clear()
        orch._instance_tenancy.clear()
        client = orch.app.test_client()
        saved, orch.ORCH_API_TOKEN = orch.ORCH_API_TOKEN, ""
        self.addCleanup(setattr, orch, "ORCH_API_TOKEN", saved)
        self.addCleanup(orch._user_sessions.clear)
        self.addCleanup(orch._instances.clear)
        self.addCleanup(orch._leases.clear)
        self.assertEqual(orch.ORCH_CAMERA_PROVIDER, "")
        r = client.post("/sessions", json={"owner_user_id": "alice", "purpose": "camera"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.get_json()["session"]["ingest"]["stream_key"], "cam")
        self.assertIn("alice", orch._user_sessions)
        self.assertNotIn("camera_provider", client.get("/health").get_json())
        self.assertFalse(orch.hibernator().active)
        self.assertEqual(client.get("/admin/spend").get_json()["hosts"], [])


if __name__ == "__main__":
    unittest.main()
