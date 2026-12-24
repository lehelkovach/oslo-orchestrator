"""Labeled logging shared by the Control API, orchestrator, and shell scripts.

Every line carries the subsystem that produced it:

    2026-09-06 13:30:12.430 [CMD] [INFO ] commandlet tap backend=adb input tap 640 360
    2026-09-06 13:30:12.431 [APM] [INFO ] session create requested url=http://127.0.0.1:4723
    2026-09-06 13:30:12.432 [VNC] [INFO ] viewport 1280x720 :5900 clients=0

`LOG_FORMAT=json` emits one JSON object per line. Labels stay in sync with
`scripts/lib/log.sh`; `tests/test_logging.py` fails if the two drift.

`CLOUD_PHONE_VERBOSE=1` promotes the process to DEBUG so ADB argv, Appium W3C
payloads, and VNC frame ticks all show up.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from urllib.parse import unquote_plus

# Subsystem labels. Three letters so text logs stay column-aligned.
TYPES = {
    "SYS": "system / CLI",
    "API": "control API",
    "ORC": "orchestrator",
    "ADB": "adb commanders",
    "CMD": "UI commandlets (tap/swipe/text/key)",
    "APM": "Appium / W3C actions",
    "VNC": "VNC / RFB viewports",
    "RDR": "redroid container",
    "CVD": "cuttlefish launch",
    "GAP": "gapps install",
    "NGX": "nginx-rtmp",
    "FFM": "ffmpeg bridge",
    "DKR": "docker",
    "LCT": "android logcat",
    "TST": "test harness",
    "AUD": "relay audit (owner, lease, verb, ms, ok; never payloads)",
}

DEFAULT_TYPE = "SYS"
_TS_FORMAT = "%Y-%m-%d %H:%M:%S"
_SECRET_KEYS = {
    "password", "passwd", "token", "api_token", "auth_token",
    "authorization", "secret", "api_key",
    "stream_key",  # who holds it can publish into somebody's phone camera
}

# Keys whose value is what a person typed or copied on a phone (a password as
# often as not). Logged as a length, never as the value.
_TYPED_KEYS = {"text", "clipboard"}

# A shell command (`adb/shell`, an `adb_shell` job, a procedure's `shell` step)
# can carry typed text or a password in its arguments. Logged as its first
# word, when that looks like a program name, and its length.
_COMMAND_KEYS = {"command", "cmd"}
_PROGRAM = re.compile(r"[A-Za-z0-9_./-]{1,32}\Z")

# Key events. A key on this list moves around the phone and is logged by name.
# Every other key (a letter, a digit, a modifier, an unknown code) may be part
# of typed text and is logged as `<key>`.
_KEY_KEYS = {"keycode", "key"}
_NAVIGATION_KEYS = {
    3: "HOME", 4: "BACK", 19: "DPAD_UP", 20: "DPAD_DOWN", 21: "DPAD_LEFT", 22: "DPAD_RIGHT", 23: "DPAD_CENTER",
    24: "VOLUME_UP", 25: "VOLUME_DOWN", 26: "POWER", 61: "TAB", 66: "ENTER", 67: "DEL", 82: "MENU", 84: "SEARCH",
    92: "PAGE_UP", 93: "PAGE_DOWN", 111: "ESCAPE", 112: "FORWARD_DEL", 122: "MOVE_HOME", 123: "MOVE_END",
    160: "NUMPAD_ENTER", 164: "VOLUME_MUTE", 187: "APP_SWITCH", 223: "SLEEP", 224: "WAKEUP",
}
_NAVIGATION_NAMES = set(_NAVIGATION_KEYS.values())

# Query parameters whose value is hidden in a logged request line or URL.
_MASKED_PARAMS = _SECRET_KEYS | _TYPED_KEYS | _COMMAND_KEYS | _KEY_KEYS | {
    "ticket", "pwd", "code", "otp", "pin", "q", "query", "search",
}
# A query string: up to ` HTTP/1.1` in a request line (the access log decodes quotes and non-ASCII spaces, and
# a malformed request line can hold a raw space), else up to the next ASCII whitespace.
_QUERY = re.compile(r"(?P<path>[^ \t\r\n?]*)\?(?P<query>[^\t\r\n]*?(?= HTTP/\d)|[^ \t\r\n]*)")

_RING = deque(maxlen=int(os.environ.get("LOG_RING_SIZE", "4000")))
_RING_LOCK = threading.Lock()


def normalize_type(value):
    """Unknown labels degrade to SYS rather than corrupting the column."""
    label = str(value or "").strip().upper()
    return label if label in TYPES else DEFAULT_TYPE


def verbose_enabled():
    flag = os.environ.get("CLOUD_PHONE_VERBOSE", "").strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    return (os.environ.get("LOG_LEVEL") or "").strip().upper() == "DEBUG"


def resolved_level(level=None):
    if level:
        return str(level).strip().upper()
    if os.environ.get("CLOUD_PHONE_VERBOSE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return "DEBUG"
    return (os.environ.get("LOG_LEVEL", "INFO")).strip().upper()


def _timestamp(created):
    return f"{time.strftime(_TS_FORMAT, time.localtime(created))}.{int(created % 1 * 1000):03d}"


def _is_secret_key(lowered):
    return lowered in _SECRET_KEYS or "password" in lowered


def _key_label(value):
    """A navigation key by name (`ENTER`); `<key>` for anything else."""
    if isinstance(value, bool):
        return "<key>"
    if isinstance(value, int):
        return _NAVIGATION_KEYS.get(value, "<key>")
    if isinstance(value, str):
        name = value.strip().upper()
        if name.isascii() and name.isdigit():
            return _NAVIGATION_KEYS.get(int(name), "<key>")
        if name.startswith("KEYCODE_"):
            name = name[len("KEYCODE_"):]
        if name in _NAVIGATION_NAMES:
            return name
    return "<key>"


def _command_label(value):
    """`<input, 31 chars>`: the program and the length of a shell command, never its arguments."""
    if isinstance(value, (list, tuple)):
        first, size = (str(value[0]) if value else ""), f"{len(value)} args"
    else:
        text = str(value)
        first, size = (text.split() or [""])[0], f"{len(text)} chars"
    return f"<{first if _PROGRAM.match(first) else '?'}, {size}>"


def redact(value):
    """Drop secrets from verbose log payloads. Never print passwords, tokens or typed text.

    Typed text (`text`, `clipboard`) keeps its length, so a line
    still says what kind of event it was: `{'type': 'text', 'text': '<12 chars>'}`.
    A shell command keeps its program and length (`'command': '<input, 31 chars>'`).
    A key event names a navigation key (`'keycode': 'ENTER'`) and shows any
    other key as `'<key>'`.
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if _is_secret_key(lowered):
                out[key] = "***"
            elif item is None:
                out[key] = None
            elif lowered in _TYPED_KEYS:
                out[key] = f"<{len(str(item))} chars>"
            elif lowered in _COMMAND_KEYS:
                out[key] = _command_label(item)
            elif lowered in _KEY_KEYS:
                out[key] = _key_label(item)
            else:
                out[key] = redact(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


def sent_values(value, secrets_only=False):
    """The strings in `value` that `redact()` hides, for `scrub()` to find where they are echoed.

    A password or token, typed text, a shell command and a key given by a
    name that is not a navigation key. With `secrets_only`, passwords and
    tokens alone. A numeric key code is left out: replacing "66" wherever it
    appears would damage a message and hide nothing.
    """
    found = set()
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).lower()
            if isinstance(item, (dict, list, tuple)):
                found |= sent_values(item, secrets_only)
                continue
            # Narrower than redact(): `password_label` names a field on the screen, it is not a password.
            secret = lowered in _SECRET_KEYS or lowered.endswith(("password", "passwd"))
            if item is None or isinstance(item, bool) or not str(item):
                continue
            if lowered in _KEY_KEYS and (str(item).isdigit() or _key_label(item) != "<key>"):
                continue
            if secret or (not secrets_only and lowered in _TYPED_KEYS | _COMMAND_KEYS | _KEY_KEYS):
                found.add(str(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found |= sent_values(item, secrets_only)
    return found


def scrub(value, hidden, marker="<redacted>"):
    """`value` with every string of `hidden` replaced by `marker`, wherever it appears in a string."""
    if not hidden:
        return value
    if isinstance(value, str):
        for item in sorted(hidden, key=len, reverse=True):
            value = value.replace(item, marker)
        return value
    if isinstance(value, dict):
        return {(scrub(key, hidden, marker) if isinstance(key, str) else key): scrub(item, hidden, marker)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item, hidden, marker) for item in value]
    return value


def mask_query(text):
    """Hide query-string values in a logged request line or URL; the parameter names stay.

    Anywhere: the values of free-text and secret parameters (`text`,
    `password`, `clipboard`, `code`, `q`, `ticket`, ...), with the name read
    as the server reads it (decoded, any case). Under `/relay/`: every value,
    because there the query is the owner's and goes to the phone as it is.
    """
    if not isinstance(text, str) or "?" not in text:
        return text

    def one(match):
        every = "/relay/" in match.group("path")
        pairs = []
        for pair in match.group("query").split("&"):
            name, equals, _ = pair.partition("=")
            lowered = unquote_plus(name).lower()
            if equals and (every or " " in pair or lowered in _MASKED_PARAMS
                           or any(word in lowered for word in ("password", "token", "secret"))):
                pair = f"{name}=[redacted]"
            pairs.append(pair)
        return f"{match.group('path')}?{'&'.join(pairs)}"

    return _QUERY.sub(one, text)


def truncate(text, limit=240):
    text = "" if text is None else str(text).replace("\n", "\\n")
    if len(text) <= limit:
        return text
    return text[:limit] + f"...({len(text)} chars)"


class LabeledFormatter(logging.Formatter):
    """TIMESTAMP [TYPE] [LEVEL] MESSAGE"""

    def __init__(self, default_type=DEFAULT_TYPE):
        super().__init__()
        self.default_type = normalize_type(default_type)

    def record_type(self, record):
        return normalize_type(getattr(record, "log_type", self.default_type))

    def format(self, record):
        line = "{ts} [{type}] [{level:<5}] {msg}".format(
            ts=_timestamp(record.created),
            type=self.record_type(record),
            level=record.levelname,
            msg=record.getMessage(),
        )
        if record.exc_info:
            line = f"{line}\n{self.formatException(record.exc_info)}"
        return line


class JsonFormatter(LabeledFormatter):
    """One JSON object per line, same fields as the text form."""

    def format(self, record):
        payload = {
            "ts": _timestamp(record.created),
            "type": self.record_type(record),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in getattr(record, "log_fields", {}).items():
            payload.setdefault(key, value)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class RingHandler(logging.Handler):
    """In-process ring so GET /logs and tests can read the same verbose stream."""

    def emit(self, record):
        item = {
            "ts": _timestamp(record.created),
            "type": normalize_type(getattr(record, "log_type", DEFAULT_TYPE)),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        with _RING_LOCK:
            _RING.append(item)


def recent_logs(log_type=None, n=200):
    with _RING_LOCK:
        items = list(_RING)
    if log_type:
        wanted = {normalize_type(part) for part in str(log_type).split(",") if part.strip()}
        items = [item for item in items if item["type"] in wanted]
    return items[-int(n):]


def clear_logs():
    with _RING_LOCK:
        _RING.clear()


class TypeAdapter(logging.LoggerAdapter):
    """Stamps every call from one subsystem with its label."""

    def process(self, msg, kwargs):
        extra = dict(kwargs.get("extra") or {})
        extra.setdefault("log_type", self.extra.get("log_type", DEFAULT_TYPE))
        kwargs["extra"] = extra
        return msg, kwargs

    def bind(self, log_type):
        return TypeAdapter(self.logger, {"log_type": normalize_type(log_type)})


def build_formatter(log_format=None, default_type=DEFAULT_TYPE):
    fmt = (log_format or os.environ.get("LOG_FORMAT", "text")).strip().lower()
    if fmt == "json":
        return JsonFormatter(default_type)
    return LabeledFormatter(default_type)


def configure(name, log_type=DEFAULT_TYPE, level=None, stream=None, log_file=None):
    """Configure and return a label-stamped logger for one subsystem."""
    log_type = normalize_type(log_type)
    level_name = resolved_level(level)
    resolved = getattr(logging, level_name, logging.INFO)

    logger = logging.getLogger(name)
    logger.setLevel(resolved)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)

    formatter = build_formatter(default_type=log_type)
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    ring = RingHandler()
    ring.setFormatter(formatter)
    logger.addHandler(ring)

    path = log_file or os.environ.get("LOG_FILE", "")
    if path:
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            file_handler = logging.FileHandler(path)
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except OSError as exc:
            logger.warning("cannot open LOG_FILE %s: %s", path, exc)

    return TypeAdapter(logger, {"log_type": log_type})
