#!/usr/bin/env python3
"""The phone-provider adapter interface: one small contract every provisioner meets.

OCI Compute is the only implementation today. Kubernetes and AWS are named as
planned so a config asking for them fails with a clear message, not a crash.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orchestrator.providers import base  # noqa: E402
from orchestrator.providers.oci_compute import OciComputeProvider, ProviderError  # noqa: E402


class ProviderInterfaceTests(unittest.TestCase):
    def test_contract_names_the_four_operations(self):
        self.assertEqual(set(base.PhoneProvider.__abstractmethods__),
                         {"caps", "launch", "terminate", "list"})

    def test_oci_provider_meets_the_contract(self):
        self.assertTrue(issubclass(OciComputeProvider, base.PhoneProvider))
        self.assertEqual(OciComputeProvider.name, "oci")

    def test_an_incomplete_provider_cannot_be_built(self):
        class Half(base.PhoneProvider):
            name = "half"

            def caps(self):
                return {}

        with self.assertRaises(TypeError):
            Half()

    def test_reconcile_defaults_to_nothing_to_do(self):
        class Tiny(base.PhoneProvider):
            name = "tiny"

            def caps(self):
                return {}

            def launch(self, owner, name=None):
                return {}

            def terminate(self, instance_id):
                return {}

            def list(self):
                return []

        self.assertEqual(Tiny().reconcile(["a"]), {"adopted": [], "terminated": [], "kept": []})

    def test_registry_resolves_oci_and_refuses_planned_and_unknown(self):
        self.assertIs(base.provider_class("oci"), OciComputeProvider)
        for planned in ("kubernetes", "aws"):
            with self.assertRaises(ProviderError) as ctx:
                base.provider_class(planned)
            self.assertIn("planned", str(ctx.exception))
        with self.assertRaises(ProviderError) as ctx:
            base.provider_class("nope")
        self.assertIn("unknown", str(ctx.exception))

    def test_providers_doc_lists_the_contract(self):
        text = (ROOT / "docs" / "providers.md").read_text()
        for word in ("caps", "launch", "terminate", "list", "reconcile", "Kubernetes", "AWS"):
            self.assertIn(word, text)


if __name__ == "__main__":
    unittest.main()
