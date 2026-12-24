# Phone providers

A **provider** answers one question: where does a new phone come from? The
orchestrator keeps everything else (leases, isolation between users, routing
a session's requests to its phone, volumes, hibernate). Keeping the provider
small is what lets the same orchestrator run on one OCI tenancy today and on
Kubernetes or AWS later without touching leases or routing.

## The contract

`orchestrator/providers/base.py`, class `PhoneProvider`:

| Operation | Returns | Rule |
|---|---|---|
| `caps()` | limits and current use, e.g. `max_instances`, `live`, `launches_last_hour` | Cheap, no side effects |
| `launch(owner, name=None)` | the new phone, with its Control API URL, once `/health` answers | Checks its own caps before any cloud call; a phone that never became healthy is destroyed |
| `terminate(instance_id)` | what was done | Idempotent |
| `list()` | phones this provider created that still exist | Only its own (tagged) phones |
| `reconcile(known_ids)` (optional) | `{"adopted", "terminated", "kept"}` | Boot-time clean-up of orphans; default does nothing |

Errors are `ProviderError(code, message, status)`. A provider never retries on
its own and never spends past its caps: a bug must not become a bill.

`ORCH_CAMERA_PROVIDER=oci` uses the `oci` provider a second time, with its own
configuration, for camera phones ([deploy-oci.md](deploy-oci.md#camera-phones-on-demand-orch_camera_provideroci)):
there `reconcile` terminates nothing.

Select one with `ORCH_PHONE_PROVIDER`. Unset, the orchestrator starts phones
itself (`redroid-up.sh` containers or golden-image VMs, see
[deploy-oci.md](deploy-oci.md)).

| Name | Status | What a phone is |
|---|---|---|
| `oci` | Implemented (`oci_compute.py`) | One `VM.Standard.A1.Flex` instance from a GApps phone image, instance-principal auth |
| `kubernetes` | Planned; refused with `501 provider_planned` | A Redroid pod (privileged, binder on the node); Cuttlefish through KubeVirt |
| `aws` | Planned; refused with `501 provider_planned` | An EC2 Graviton instance from an AMI of the phone host |

## Why not build on Kubernetes now

Kubernetes schedules containers well, but it does not do the part that is
hard here: one phone per user, never shared, state that follows the user,
and a relay that only that user's session can reach. That logic stays in the
orchestrator whatever runs underneath. At today's size (a handful of phones
on OCI A1) a cluster adds a control plane to run and pay for and gives
nothing back. When the fleet outgrows a few hosts, `kubernetes` becomes one
more provider behind this contract; the orchestrator's API, and therefore
OSLO, do not change.

Projects worth reusing rather than rewriting, when that day comes: KubeVirt
(VMs such as Cuttlefish on Kubernetes), Google's `cloud-android-orchestration`
(Cuttlefish host orchestration), and Selenium Grid / Appium for the idea of a
hub routing sessions to nodes.

## Adding a provider

1. Write `tests/test_<name>_provider.py` first with a fake SDK (see
   `tests/test_oci_compute_provider.py`): caps refuse before any API call, a
   failed launch is cleaned up, `list()` returns only tagged phones.
2. Subclass `PhoneProvider` in `orchestrator/providers/<name>.py`, set `name`,
   log every cloud call with the `ORC` label (never a key).
3. Register it in `provider_class()` and move it from `PLANNED` to
   `IMPLEMENTED`; add its variables to the configuration docs.
