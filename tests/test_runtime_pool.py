#!/usr/bin/env python3
"""Orchestrator runtime pool: Redroid default, Cuttlefish on camera purpose."""

import json
import os
import unittest
from unittest.mock import MagicMock, patch

from orchestrator import server as orch
from orchestrator.runtimes import (
    PURPOSE_AUTOMATION,
    PURPOSE_CAMERA,
    RUNTIME_CUTTLEFISH,
    RUNTIME_REDROID,
    default_purpose_refusal,
    resolve_purpose,
    runtime_for_purpose,
)


class PurposeMappingTests(unittest.TestCase):
    def test_default_is_automation_redroid(self):
        self.assertEqual(resolve_purpose(), PURPOSE_AUTOMATION)
        self.assertEqual(runtime_for_purpose(), RUNTIME_REDROID)
        self.assertEqual(resolve_purpose(""), PURPOSE_AUTOMATION)
        self.assertEqual(resolve_purpose("play"), PURPOSE_AUTOMATION)

    def test_camera_aliases(self):
        for alias in ("camera", "ingest", "stream", "rtmp", "webrtc"):
            self.assertEqual(resolve_purpose(alias), PURPOSE_CAMERA)
            self.assertEqual(runtime_for_purpose(alias), RUNTIME_CUTTLEFISH)

    def test_runtime_overrides_purpose(self):
        self.assertEqual(resolve_purpose("automation", runtime="cuttlefish"), PURPOSE_CAMERA)
        self.assertEqual(resolve_purpose("camera", runtime="redroid"), PURPOSE_AUTOMATION)

    def test_unknown_purpose_rejected(self):
        with self.assertRaises(ValueError):
            resolve_purpose("toaster")


class DefaultPurposeTests(unittest.TestCase):
    """ORCH_DEFAULT_PURPOSE: what a request that names no purpose means."""

    def test_unset_means_automation(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ORCH_DEFAULT_PURPOSE", None)
            self.assertEqual(resolve_purpose(), PURPOSE_AUTOMATION)
            self.assertEqual(resolve_purpose("default"), PURPOSE_AUTOMATION)
            self.assertIsNone(default_purpose_refusal())

    def test_camera_default_covers_only_requests_that_name_nothing(self):
        with patch.dict(os.environ, {"ORCH_DEFAULT_PURPOSE": " Camera "}):
            for nothing in (None, "", "default"):
                self.assertEqual(resolve_purpose(nothing), PURPOSE_CAMERA)
                self.assertEqual(runtime_for_purpose(nothing), RUNTIME_CUTTLEFISH)
            self.assertEqual(resolve_purpose("automation"), PURPOSE_AUTOMATION)
            self.assertEqual(resolve_purpose("phone"), PURPOSE_AUTOMATION)
            self.assertEqual(resolve_purpose(None, runtime="redroid"), PURPOSE_AUTOMATION)
            self.assertIsNone(default_purpose_refusal())

    def test_a_value_that_is_no_purpose_is_refused_at_start_and_not_used(self):
        for bad in ("toaster", "default", "browser"):
            with patch.dict(os.environ, {"ORCH_DEFAULT_PURPOSE": bad}):
                self.assertIn("ORCH_DEFAULT_PURPOSE", default_purpose_refusal())
                self.assertEqual(resolve_purpose(), PURPOSE_AUTOMATION)


class CameraByDefaultTests(unittest.TestCase):
    """With ORCH_DEFAULT_PURPOSE=camera a caller that names no purpose leases, reads and releases the camera phone."""

    def setUp(self):
        self._env = patch.dict(os.environ, {"ORCH_DEFAULT_PURPOSE": "camera"})
        self._env.start()
        for store in (orch._instances, orch._leases, orch._user_sessions, orch._ops):
            store.clear()
        orch.ORCH_DEPLOY_MODE = "mock"
        orch.ORCH_API_TOKEN = ""
        orch.ORCH_MAX_INSTANCES = 5
        orch.ORCH_MAX_REDROID_INSTANCES = 3
        orch.ORCH_MAX_CUTTLEFISH_INSTANCES = 2
        orch.ORCH_MOCK_API_URL = "http://127.0.0.1:8080"
        orch.ORCH_MOCK_CAMERA_API_URL = ""
        self.client = orch.app.test_client()

    def tearDown(self):
        self._env.stop()
        for store in (orch._instances, orch._leases, orch._user_sessions, orch._ops):
            store.clear()

    def test_a_session_without_a_purpose_is_the_camera_phone(self):
        made = self.client.post("/sessions", json={"owner_user_id": "alice"})
        self.assertEqual(made.status_code, 201)
        sess = made.get_json()["session"]
        self.assertEqual((sess["purpose"], sess["runtime"]), (PURPOSE_CAMERA, RUNTIME_CUTTLEFISH))
        self.assertTrue(sess["ingest"]["rtmp_url"].startswith("rtmp://"))
        # The same lease, whether the caller names the camera or nothing.
        again = self.client.post("/sessions", json={"owner_user_id": "alice", "purpose": "camera"}).get_json()
        self.assertFalse(again["created"])
        self.assertEqual(again["session"]["instance_id"], sess["instance_id"])
        read = self.client.get("/sessions/alice")
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.get_json()["instance_id"], sess["instance_id"])

    def test_a_ticket_without_a_purpose_is_for_the_camera_phone(self):
        sess = self.client.post("/sessions", json={"owner_user_id": "alice"}).get_json()["session"]
        minted = self.client.post("/tickets", json={"owner_user_id": "alice"})
        self.assertEqual(minted.status_code, 201, minted.get_json())
        self.assertEqual(orch._tickets.check(minted.get_json()["ticket"], kind="phone")["lease_id"], sess["lease_id"])

    def test_health_says_what_the_default_is(self):
        body = self.client.get("/health").get_json()
        self.assertEqual((body["default_purpose"], body["default_runtime"]), (PURPOSE_CAMERA, RUNTIME_CUTTLEFISH))

    def test_release_without_a_purpose_releases_the_camera_phone(self):
        sess = self.client.post("/sessions", json={"owner_user_id": "alice"}).get_json()["session"]
        gone = self.client.delete("/sessions/alice")
        self.assertEqual(gone.status_code, 200)
        self.assertFalse(orch._is_lease_valid(sess["instance_id"]))
        self.assertEqual(self.client.get("/sessions/alice").status_code, 404)


class RuntimePoolTests(unittest.TestCase):
    def setUp(self):
        orch._instances.clear()
        orch._leases.clear()
        orch._user_sessions.clear()
        orch._ops.clear()
        orch.ORCH_DEPLOY_MODE = "mock"
        orch.ORCH_API_TOKEN = ""
        orch.ORCH_MAX_INSTANCES = 5
        orch.ORCH_MAX_REDROID_INSTANCES = 3
        orch.ORCH_MAX_CUTTLEFISH_INSTANCES = 2
        orch.ORCH_MOCK_API_URL = "http://127.0.0.1:8080"
        orch.ORCH_MOCK_CAMERA_API_URL = ""
        orch.ORCH_REDROID_GOLDEN_IMAGE_ID = "ocid1.image.redroid"
        orch.ORCH_CUTTLEFISH_GOLDEN_IMAGE_ID = "ocid1.image.cuttlefish"
        self.client = orch.app.test_client()

    def tearDown(self):
        orch._instances.clear()
        orch._leases.clear()
        orch._user_sessions.clear()

    def test_default_instance_is_redroid_automation(self):
        resp = self.client.post("/instances")
        self.assertEqual(resp.status_code, 201)
        body = resp.get_json()
        self.assertEqual(body["runtime"], RUNTIME_REDROID)
        self.assertEqual(body["purpose"], PURPOSE_AUTOMATION)
        self.assertTrue(body["gapps"])

    def test_camera_instance_is_cuttlefish_and_separate_pool(self):
        auto = self.client.post("/instances").get_json()
        cam = self.client.post("/instances", json={"purpose": "camera"}).get_json()
        self.assertEqual(cam["runtime"], RUNTIME_CUTTLEFISH)
        self.assertEqual(cam["purpose"], PURPOSE_CAMERA)
        self.assertFalse(cam["gapps"])
        self.assertNotEqual(auto["id"], cam["id"])
        pool = self.client.get("/pool").get_json()["pool"]
        self.assertEqual(pool["automation"]["total"], 1)
        self.assertEqual(pool["camera"]["total"], 1)

    def test_second_automation_reuses_idle_redroid(self):
        first = orch._provision_instance()
        reused = orch._get_or_create_instance(purpose="automation")
        self.assertEqual(first["id"], reused["id"])
        self.assertEqual(len(orch._instances), 1)

    def test_camera_does_not_reuse_redroid(self):
        phone = orch._provision_instance(purpose="automation")
        cam = orch._get_or_create_instance(purpose="camera")
        self.assertNotEqual(phone["id"], cam["id"])
        self.assertEqual(cam["runtime"], RUNTIME_CUTTLEFISH)
        self.assertEqual(len(orch._instances), 2)

    def test_leased_redroid_is_not_reused(self):
        first = orch._provision_instance()
        orch._set_lease(first["id"], "alice", 300)
        second = orch._get_or_create_instance(purpose="automation")
        self.assertNotEqual(first["id"], second["id"])

    def test_session_default_is_redroid(self):
        resp = self.client.post("/sessions", json={"owner_user_id": "alice"})
        self.assertIn(resp.status_code, (200, 201))
        sess = resp.get_json()["session"]
        self.assertEqual(sess["runtime"], RUNTIME_REDROID)
        self.assertEqual(sess["purpose"], PURPOSE_AUTOMATION)

    def test_session_renews_same_owner(self):
        first = self.client.post("/sessions", json={"owner_user_id": "alice"}).get_json()
        second = self.client.post("/sessions", json={"owner_user_id": "alice"}).get_json()
        self.assertFalse(second["created"])
        self.assertEqual(first["session"]["instance_id"], second["session"]["instance_id"])

    def test_session_purpose_switch_releases_phone_and_takes_camera(self):
        auto = self.client.post("/sessions", json={"owner_user_id": "alice"}).get_json()["session"]
        cam = self.client.post(
            "/sessions", json={"owner_user_id": "alice", "purpose": "camera"}
        ).get_json()["session"]
        self.assertEqual(cam["runtime"], RUNTIME_CUTTLEFISH)
        self.assertNotEqual(auto["instance_id"], cam["instance_id"])
        self.assertFalse(orch._is_lease_valid(auto["instance_id"]))

    def test_redroid_pool_limit(self):
        orch.ORCH_MAX_REDROID_INSTANCES = 1
        orch._provision_instance(purpose="automation")
        with self.assertRaises(RuntimeError):
            orch._provision_instance(purpose="automation")
        cam = orch._provision_instance(purpose="camera")
        self.assertEqual(cam["runtime"], RUNTIME_CUTTLEFISH)

    def test_health_reports_default_runtime_and_pool(self):
        self.client.post("/instances")
        body = self.client.get("/health").get_json()
        self.assertEqual(body["default_runtime"], RUNTIME_REDROID)
        self.assertEqual(body["default_purpose"], PURPOSE_AUTOMATION)
        self.assertEqual(body["pool"]["automation"]["total"], 1)
        self.assertEqual(body["pool"]["camera"]["total"], 0)

    def test_mock_camera_uses_separate_api_url(self):
        orch.ORCH_MOCK_API_URL = "http://127.0.0.1:18080"
        orch.ORCH_MOCK_CAMERA_API_URL = "http://127.0.0.1:18081"
        phone = orch._provision_instance(purpose="automation")
        cam = orch._provision_instance(purpose="camera")
        self.assertEqual(phone["api_url"], "http://127.0.0.1:18080")
        self.assertEqual(cam["api_url"], "http://127.0.0.1:18081")

    def test_oci_automation_passes_redroid_platform(self):
        orch.ORCH_DEPLOY_MODE = "oci"
        info = MagicMock()
        info.exists.return_value = True
        info.read_text.return_value = json.dumps({
            "public_ip": "10.0.1.50",
            "instance_ocid": "ocid1.instance.redroid",
        })
        with patch("orchestrator.server.subprocess.check_call") as call, \
             patch("orchestrator.server.Path", return_value=info):
            inst = orch._provision_instance(purpose="automation")
        cmd = call.call_args[0][0]
        self.assertIn("--platform", cmd)
        self.assertEqual(cmd[cmd.index("--platform") + 1], "redroid")
        self.assertIn("ocid1.image.redroid", cmd)
        self.assertEqual(inst["runtime"], RUNTIME_REDROID)
        self.assertEqual(inst["instance_ocid"], "ocid1.instance.redroid")

    def test_oci_camera_passes_cuttlefish_platform(self):
        orch.ORCH_DEPLOY_MODE = "oci"
        info = MagicMock()
        info.exists.return_value = True
        info.read_text.return_value = json.dumps({
            "public_ip": "10.0.1.51",
            "instance_ocid": "ocid1.instance.cvd",
        })
        with patch("orchestrator.server.subprocess.check_call") as call, \
             patch("orchestrator.server.Path", return_value=info):
            inst = orch._provision_instance(purpose="stream")
        cmd = call.call_args[0][0]
        self.assertEqual(cmd[cmd.index("--platform") + 1], "cuttlefish")
        self.assertIn("ocid1.image.cuttlefish", cmd)
        self.assertEqual(inst["runtime"], RUNTIME_CUTTLEFISH)


# Script smoke tests (redroid-up.sh, install/deploy dry runs, the cloud-phone CLI)
# live with those scripts in redroid-cloud-phone.


if __name__ == "__main__":
    unittest.main()
