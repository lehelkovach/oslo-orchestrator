# Phone-provider adapter interface

- **Date:** 2026-12-17
- **What changed:** `orchestrator/providers/base.py` defines `PhoneProvider` (caps, launch, terminate, list, optional reconcile) and `provider_class()`; the OCI Compute provider implements it. `kubernetes` and `aws` are named as planned and refused with `501 provider_planned`. `docs/providers.md` explains the contract and why Kubernetes waits.
- **Why:** The owner asked for one generalized adapter layer for orchestration back ends, OCI now and Kubernetes or AWS later, kept simple.
- **Verified by:** `tests/test_provider_interface.py` (written first) and the full gate `./scripts/run-tests.sh --coverage --fail-under 80`. No behaviour change for `ORCH_PHONE_PROVIDER` unset or `oci`.
- **User or operator action:** none
- **Visible to users:** no
