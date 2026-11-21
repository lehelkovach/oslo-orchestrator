"""The orchestrator finds phone scripts in the phone repo, not next to itself.

Phone images (Redroid, Cuttlefish) live in their own repositories. The
orchestrator still starts local Redroid containers with `redroid-up.sh` and OCI
hosts with `deploy-from-golden.sh`, so it needs to know where a checkout of
those scripts is. One setting says where (ORCH_PHONE_SCRIPTS_DIR, default a
sibling clone of redroid-cloud-phone); the per-script variables still win.

The provisioning test runs a stub that speaks redroid-up.sh's `--json`
contract, so it checks the orchestrator's side of the contract without Docker
and without the phone repo.
"""
import os
import unittest
from pathlib import Path

from orchestrator import server as orch

FIXTURE_BIN = Path(__file__).resolve().parent / "fixtures" / "bin"


class PhoneScriptPathTests(unittest.TestCase):
    def test_default_is_a_sibling_redroid_checkout(self):
        here = Path("/srv/oslo-orchestrator/orchestrator/server.py")
        paths = orch._phone_script_paths({}, here)
        self.assertEqual(paths["dir"], "/srv/redroid-cloud-phone/scripts")
        self.assertEqual(paths["redroid_up"], "/srv/redroid-cloud-phone/scripts/redroid-up.sh")
        self.assertEqual(paths["deploy"], "/srv/redroid-cloud-phone/scripts/deploy-from-golden.sh")

    def test_scripts_dir_moves_both(self):
        paths = orch._phone_script_paths({"ORCH_PHONE_SCRIPTS_DIR": "/opt/cloud-phone-scripts"},
                                         Path("/x/orchestrator/server.py"))
        self.assertEqual(paths["redroid_up"], "/opt/cloud-phone-scripts/redroid-up.sh")
        self.assertEqual(paths["deploy"], "/opt/cloud-phone-scripts/deploy-from-golden.sh")

    def test_per_script_variables_win(self):
        env = {
            "ORCH_PHONE_SCRIPTS_DIR": "/opt/cloud-phone-scripts",
            "ORCH_REDROID_UP_SCRIPT": "/usr/local/bin/redroid-up",
            "ORCH_DEPLOY_SCRIPT": "/usr/local/bin/deploy-golden",
        }
        paths = orch._phone_script_paths(env, Path("/x/orchestrator/server.py"))
        self.assertEqual(paths["redroid_up"], "/usr/local/bin/redroid-up")
        self.assertEqual(paths["deploy"], "/usr/local/bin/deploy-golden")


class LocalRedroidProvisionContractTests(unittest.TestCase):
    """redroid mode runs the configured script and reads its last JSON line."""

    def setUp(self):
        self._saved = (orch.ORCH_DEPLOY_MODE, orch.ORCH_MAX_INSTANCES, orch.ORCH_API_TOKEN,
                       orch.ORCH_REDROID_UP_SCRIPT)
        orch.ORCH_DEPLOY_MODE = "redroid"
        orch.ORCH_MAX_INSTANCES = 3
        orch.ORCH_API_TOKEN = ""
        orch.ORCH_REDROID_UP_SCRIPT = str(FIXTURE_BIN / "redroid-up.sh")
        orch._instances.clear()
        orch._leases.clear()
        orch._user_sessions.clear()
        self._prev_dry = os.environ.pop("ORCH_REDROID_DRY_RUN", None)

    def tearDown(self):
        (orch.ORCH_DEPLOY_MODE, orch.ORCH_MAX_INSTANCES, orch.ORCH_API_TOKEN,
         orch.ORCH_REDROID_UP_SCRIPT) = self._saved
        orch._instances.clear()
        if self._prev_dry is not None:
            os.environ["ORCH_REDROID_DRY_RUN"] = self._prev_dry

    def test_provision_uses_script_output(self):
        inst = orch._provision_instance()
        self.assertEqual(inst["runtime"], "redroid")
        self.assertEqual(inst["mode"], "redroid")
        self.assertTrue(inst["adb_connect"].startswith("127.0.0.1:"))
        self.assertEqual(inst.get("image"), "stub/redroid:test")
        self.assertEqual(inst.get("container"), inst["name"])


if __name__ == "__main__":
    unittest.main()
