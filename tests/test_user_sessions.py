#!/usr/bin/env python3
"""Playwright-like session acquire/release on the orchestrator (mock runtime)."""

import unittest

from orchestrator import server as orch


class UserSessionTests(unittest.TestCase):
    def setUp(self):
        orch.ORCH_DEPLOY_MODE = "mock"
        orch.ORCH_MAX_INSTANCES = 2
        orch.ORCH_API_TOKEN = ""
        orch._instances.clear()
        orch._leases.clear()
        orch._user_sessions.clear()
        orch._ops.clear()
        self.client = orch.app.test_client()

    def test_acquire_renew_release(self):
        r = self.client.post("/sessions", json={"owner_user_id": "alice", "ttl_seconds": 30})
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        body = r.get_json()
        sess = body["session"]
        self.assertEqual(sess["owner_user_id"], "alice")
        self.assertEqual(sess["runtime"], "redroid")
        self.assertTrue(sess["instance_id"])

        r2 = self.client.post("/sessions", json={"owner_user_id": "alice", "ttl_seconds": 60})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["session"]["instance_id"], sess["instance_id"])

        listed = self.client.get("/sessions").get_json()
        self.assertEqual(listed["count"], 1)

        gone = self.client.delete("/sessions/alice")
        self.assertEqual(gone.status_code, 200)
        self.assertEqual(self.client.get("/sessions/alice").status_code, 404)

    def test_release_answers_yes_beside_the_session_it_released(self):
        """`released` is read as a yes or no (OSLO: `release.released === true`); the session is under `session`."""
        sess = self.client.post("/sessions", json={"owner_user_id": "alice", "ttl_seconds": 30}).get_json()["session"]
        body = self.client.delete("/sessions/alice").get_json()
        self.assertIs(body["released"], True)
        self.assertIs(body["success"], True)
        self.assertEqual(body["session"]["instance_id"], sess["instance_id"])
        self.assertEqual(body["session"]["lease_id"], sess["lease_id"])
        again = self.client.delete("/sessions/alice")
        self.assertEqual((again.status_code, again.get_json()), (404, {"error": "session not found"}))

    def test_second_owner_409_when_full(self):
        orch.ORCH_MAX_INSTANCES = 1
        first = self.client.post("/sessions", json={"owner_user_id": "alice", "ttl_seconds": 30})
        self.assertEqual(first.status_code, 201, first.get_data(as_text=True))
        second = self.client.post("/sessions", json={"owner_user_id": "bob", "ttl_seconds": 30})
        self.assertEqual(second.status_code, 409, second.get_data(as_text=True))

    def test_provision_second_phone(self):
        orch.ORCH_MAX_INSTANCES = 2
        a = self.client.post("/sessions", json={"owner_user_id": "alice", "ttl_seconds": 30})
        self.assertEqual(a.status_code, 201)
        b = self.client.post(
            "/sessions",
            json={"owner_user_id": "bob", "ttl_seconds": 30, "provision": True, "purpose": "play"},
        )
        self.assertEqual(b.status_code, 201, b.get_data(as_text=True))
        self.assertNotEqual(
            a.get_json()["session"]["instance_id"],
            b.get_json()["session"]["instance_id"],
        )
        self.assertEqual(b.get_json()["session"]["purpose"], "automation")
        health = self.client.get("/health").get_json()
        self.assertEqual(health["instances"], 2)
        self.assertEqual(health["sessions"], 2)
        self.assertEqual(health["runtime"], "mock")
        self.assertEqual(health["default_runtime"], "redroid")
        self.assertIn("pool", health)

    def test_owner_required(self):
        r = self.client.post("/sessions", json={})
        self.assertEqual(r.status_code, 400)


# Local Redroid provisioning: see tests/test_phone_scripts.py (runs a stub of
# redroid-up.sh; the real script and its own tests live in redroid-cloud-phone).


if __name__ == "__main__":
    unittest.main()
