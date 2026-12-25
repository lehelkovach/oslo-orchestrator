"""Map orchestrator purpose to the guest Android runtime.

Automation / Play / mobile IO uses Redroid with GApps.
Streamed camera / mic ingest uses Cuttlefish with nginx-rtmp.

Do not bake Play into Cuttlefish, and do not attach virtual cameras to Redroid.

A request that names no purpose means `ORCH_DEFAULT_PURPOSE` (`automation` when
unset). An orchestrator whose only phones are camera phones sets it to `camera`,
so a caller that knows nothing of purposes still gets, reads and releases one.
"""

import os

PURPOSE_AUTOMATION = "automation"
PURPOSE_CAMERA = "camera"
RUNTIME_REDROID = "redroid"
RUNTIME_CUTTLEFISH = "cuttlefish"

AUTOMATION_ALIASES = {
    "automation",
    "play",
    "mobile",
    "phone",
    "gapps",
    "redroid",
}
# What a caller sends when it names nothing: resolved by default_purpose().
UNNAMED = {None, "", "default"}
CAMERA_ALIASES = {
    "camera",
    "ingest",
    "stream",
    "rtmp",
    "webrtc",
    "cuttlefish",
    "video",
    "mic",
}


def _norm(value):
    if value is None:
        return None
    return str(value).strip().lower()


def _configured_default(env=None):
    """(purpose or None, the raw value): ORCH_DEFAULT_PURPOSE as one of the two purposes."""
    raw = _norm((os.environ if env is None else env).get("ORCH_DEFAULT_PURPOSE"))
    if raw in AUTOMATION_ALIASES:
        return PURPOSE_AUTOMATION, raw
    if raw in CAMERA_ALIASES:
        return PURPOSE_CAMERA, raw
    return None, raw


def default_purpose(env=None):
    """What a request that names no purpose means. A value that is no purpose is never used."""
    return _configured_default(env)[0] or PURPOSE_AUTOMATION


def default_purpose_refusal(env=None):
    """Why ORCH_DEFAULT_PURPOSE cannot be served as configured, or None. Checked at start-up."""
    purpose, raw = _configured_default(env)
    if purpose or not raw:
        return None
    return f"ORCH_DEFAULT_PURPOSE must be unset, 'automation' or 'camera' (got {raw!r})"


def resolve_purpose(purpose=None, runtime=None):
    """Return 'automation' or 'camera'. Runtime wins if both are set; no purpose means default_purpose()."""
    runtime_key = _norm(runtime)
    if runtime_key:
        if runtime_key in {RUNTIME_REDROID, "mock-redroid"}:
            return PURPOSE_AUTOMATION
        if runtime_key in {RUNTIME_CUTTLEFISH, "oci", "mock-cuttlefish"}:
            return PURPOSE_CAMERA
        raise ValueError(f"Unsupported runtime: {runtime}")

    purpose_key = _norm(purpose)
    if purpose_key in UNNAMED:
        return default_purpose()
    if purpose_key in AUTOMATION_ALIASES:
        return PURPOSE_AUTOMATION
    if purpose_key in CAMERA_ALIASES:
        return PURPOSE_CAMERA
    raise ValueError(
        f"Unsupported purpose: {purpose!r}. Use automation (Redroid/GApps) "
        "or camera (Cuttlefish ingest)."
    )


def runtime_for_purpose(purpose=None, runtime=None):
    resolved = resolve_purpose(purpose, runtime)
    if resolved == PURPOSE_CAMERA:
        return RUNTIME_CUTTLEFISH
    return RUNTIME_REDROID


# Browsers are a third pool, kept out of resolve_purpose on purpose: every
# phone code path calls that and must never receive "browser".
PURPOSE_BROWSER = "browser"
RUNTIME_CHROME = "chrome"
BROWSER_ALIASES = {"browser", "web", "chrome", "chromium"}


def is_browser_request(purpose=None, runtime=None):
    """True when a request asks for the chrome pool rather than a phone."""
    if _norm(runtime) in {RUNTIME_CHROME, "chromium", "mock-chrome"}:
        return True
    if _norm(runtime):
        return False
    return _norm(purpose) in BROWSER_ALIASES
