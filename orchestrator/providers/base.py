"""The phone-provider adapter: the one contract every provisioner meets.

A provider answers "where does a new phone come from". The orchestrator above
it keeps leases, isolation and routing; a provider only creates, lists and
destroys machines and says what it can do. Keep the contract small: four
operations and an optional boot-time reconcile. docs/providers.md has the
design and the plan for Kubernetes and AWS.

Implemented: `oci` (OCI Compute, one VM per phone).
Planned, refused with a clear error until written: `kubernetes`, `aws`.
"""

from __future__ import annotations

import abc
import logging

logger = logging.getLogger("orchestrator.providers")


class ProviderError(RuntimeError):
    """A refused or failed provider call. `status` is the HTTP status to answer with."""

    def __init__(self, code, message, status=502, **extra):
        super().__init__(message)
        self.code = code
        self.status = status
        self.extra = extra


class PhoneProvider(abc.ABC):
    """Contract for a source of phones (VMs, pods, cloud instances).

    Every method returns plain JSON-able dicts so the orchestrator can log and
    answer with them. Errors are `ProviderError` with an HTTP status; a
    provider never retries on its own and never spends past its own caps.
    """

    #: Short name used in `ORCH_PHONE_PROVIDER`.
    name: str = ""

    @abc.abstractmethod
    def caps(self) -> dict:
        """Limits and current use, e.g. {"max_instances", "live", "launches_last_hour"}."""

    @abc.abstractmethod
    def launch(self, owner, name=None) -> dict:
        """Create one phone for `owner`; return at least {"instance_ocid" or id, "api_url"} once healthy."""

    @abc.abstractmethod
    def terminate(self, instance_id) -> dict:
        """Destroy the phone; idempotent."""

    @abc.abstractmethod
    def list(self) -> list:
        """Phones this provider created and that still exist."""

    def reconcile(self, known_ids, now=None) -> dict:
        """Boot-time: adopt known phones, clean up orphans. Default: nothing to do."""
        return {"adopted": [], "terminated": [], "kept": []}


IMPLEMENTED = ("oci",)
PLANNED = ("kubernetes", "aws")


def provider_class(name):
    """Resolve `ORCH_PHONE_PROVIDER` to a class, or raise a ProviderError that says why not."""
    key = (name or "").strip().lower()
    if key == "oci":
        try:
            from orchestrator.providers.oci_compute import OciComputeProvider
        except ImportError:  # run as `python3 orchestrator/server.py`
            from providers.oci_compute import OciComputeProvider  # type: ignore
        return OciComputeProvider
    if key in PLANNED:
        logger.warning("provider %r requested but only planned (implemented: %s)", key, ", ".join(IMPLEMENTED))
        raise ProviderError("provider_planned", f"provider {key!r} is planned, not implemented yet "
                            f"(implemented: {', '.join(IMPLEMENTED)})", 501)
    logger.error("unknown provider %r", key)
    raise ProviderError("provider_unknown", f"unknown provider {key!r} (implemented: {', '.join(IMPLEMENTED)}; "
                        f"planned: {', '.join(PLANNED)})", 400)
