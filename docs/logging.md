# Logging

Every line names the subsystem that produced it, so one unified log can be
filtered by origin instead of guessed at from message wording.

```text
2026-09-06 13:40:12.430 [CMD] [INFO ] commandlet tap backend=adb cmds=['input tap 640 360']
2026-09-06 13:40:12.431 [APM] [INFO ] w3c action=tap size=1280x720 payload={'actions': [...]}
2026-09-06 13:40:12.432 [VNC] [INFO ] viewport 1280x720 :5900 clients=0 frames=3 runtime=redroid
2026-09-06 13:40:12.433 [ADB] [DEBUG] ok ms=12 cmd=adb -s 127.0.0.1:5555 shell input tap 640 360
```

`LOG_FORMAT=json` switches to one JSON object per line for shipping.
`CLOUD_PHONE_VERBOSE=1` promotes the process
to DEBUG so ADB argv, Appium W3C payloads, and VNC frame ticks all show up.

Values under keys such as `password`, `token`, `authorization`, `secret` and
`api_key` are replaced with `***` when a payload is logged through `redact()`.
What a person typed or copied on a phone (keys `text`, `clipboard`) is logged
as its length, so the line still names the event:
`Control POST …/device/input payload={'type': 'text', 'text': '<12 chars>'}`.
Not every log call uses it; see [SECURITY.md](https://github.com/lehelkovach/redroid-cloud-phone/blob/master/SECURITY.md).

`redact()` also hides the two other ways text reaches a phone:

- **Key events** (keys `keycode`, `key`). A navigation key is logged by name:
  `{'type': 'key', 'keycode': 'ENTER'}` (`HOME`, `BACK`, `TAB`, `ENTER`, `DEL`,
  the D-pad, volume, `POWER`, `MENU`, `SEARCH`, `ESCAPE`, page and cursor
  moves, `APP_SWITCH`, `SLEEP`, `WAKEUP`; by number, or by name with or without
  `KEYCODE_`). Every other key (a letter, a digit, punctuation, a modifier, an
  unknown code) is logged as `{'type': 'key', 'keycode': '<key>'}`, so text
  typed one key at a time cannot be read back. The line and its time are
  still there, one per key.
- **Shell commands** (keys `command`, `cmd`: `adb/shell`, an `adb_shell` job,
  a procedure's `shell` step). Logged as the program and the length,
  `{'command': '<input, 31 chars>'}`, never the arguments. The program is the
  first word when it is a plain name or path of at most 32 characters;
  otherwise `<?, 31 chars>`. A command given as a list is `<input, 3 args>`.

Coordinates are logged as sent.

The procedure runner logs a failed step with the phone's (or a driver's) error
string, capped at 240 characters, with what that step sent (its text, command,
password, or a key given by name) replaced by `<redacted>` wherever the string
repeats it: `step 0 (type on mobile) failed: cannot type <redacted> into the
field`. A step that raises is logged the same way as one line with the
exception's class, without a traceback.

An operation or a procedure that fails before or outside a step (no phone, a
phone that answers an error, a step that is not valid) is one ERROR line with
its id and the exception's class, and no traceback:
`Operation failed id=<id> (ValueError); the reason is in its record, GET
/operations/<id>`, `Procedure failed id=<id> (StepValidationError); …`. A
traceback ends with the exception's message, which can repeat what the call
sent (text where a key code belongs, an unknown action, the phone's URL). The
record keeps the message, with the request's passwords replaced.

A call that `POST /operations` or `POST /procedures` refuses for the phone it
names is one WARNING line with the caller's own owner token and the code:
`Refused an operation for owner token=<token or -> code=phone_not_found; …`.
It never holds the instance, lease or owner that was named.

**Query strings.** The access log (werkzeug's request line) and the
`Control GET` line keep parameter names and hide values:
`"GET /relay/phone/ui/dump?text=[redacted]&n=[redacted] HTTP/1.1" 200`. Under
`/relay/` every query value is hidden. Elsewhere the values of `ticket`,
`text`, `clipboard`, `password`, `passwd`, `pwd`, `code`, `otp`, `pin`, `q`,
`query`, `search`, `command`, `cmd`, `key`, `keycode`, `token`, `secret`,
`api_key`, `authorization` and any name containing `password`, `token` or
`secret` are hidden; the rest are shown (`/phones/<id>/logs?type=ADB&n=5`).

The audit line of a call (`AUD`) names the verb only: `verb=POST adb/shell`,
`verb=POST phones/jobs`, `verb=input.key`.

## Labels

| Label | Origin |
|---|---|
| `SYS` | System / CLI |
| `API` | Control API |
| `ORC` | Orchestrator |
| `ADB` | adb commanders (`adb -s … shell …`) |
| `CMD` | UI commandlets (`/ui/command`, tap/swipe/text/key) |
| `APM` | Appium / W3C actions (`/appium/status`, `backend=appium`) |
| `VNC` | VNC / RFB viewports (`/vnc/status`, attach, frames) |
| `RDR` | Redroid container |
| `CVD` | Cuttlefish launch |
| `GAP` | GApps install |
| `NGX` | nginx-rtmp |
| `FFM` | FFmpeg bridge |
| `DKR` | Docker |
| `LCT` | Android logcat |
| `TST` | Test harness |

An unknown label degrades to `SYS` rather than corrupting the column.

## Settings

| Variable | Effect |
|---|---|
| `LOG_LEVEL` | `DEBUG`, `INFO` (default), `WARNING`, `ERROR` |
| `CLOUD_PHONE_VERBOSE` | `1` forces DEBUG and logs every ADB command at INFO |
| `LOG_FORMAT` | `text` (default) or `json` |
| `LOG_FILE` | Also write to this path. A bad path logs a warning; the service still starts. |
| `LOG_RING_SIZE` | Lines kept in memory for `GET /logs` (default 4000) |
| `ORCH_LOG_LEVEL` | Orchestrator level; falls back to `LOG_LEVEL` |

All settings, with their source lines, are in [configuration.md](https://github.com/lehelkovach/redroid-cloud-phone/blob/master/docs/configuration.md).

## Read recent lines over HTTP

Each process keeps the last `LOG_RING_SIZE` lines in memory.

```bash
# Control API (no token needed)
curl -s 'http://127.0.0.1:8080/logs?type=CMD,APM,VNC&n=100'

# Orchestrator: its own lines, and a phone's lines relayed (token needed)
curl -s 'http://127.0.0.1:8090/logs?type=ORC' -H "Authorization: Bearer $ORCH_API_TOKEN"
curl -s 'http://127.0.0.1:8090/phones/<id>/logs?type=ADB,CMD' -H "Authorization: Bearer $ORCH_API_TOKEN"
```

`type` is a comma-separated list of labels; `n` defaults to 200.

## Python

```python
from api.cloudphone_logging import configure

logger = configure("control_api", log_type="API")
logger.info("started")
logger.bind("ADB").debug("ok cmd=adb shell input tap 10 20")
logger.bind("CMD").info("commandlet tap")
logger.bind("APM").info("w3c action=tap")
logger.bind("VNC").info("viewport 1280x720 :5900")
```

## Shell

```bash
source "$(dirname "$0")/lib/log.sh"
LOG_TYPE=VNC
log_info "viewport attach 1280x720 :5900"
```

Shell logs go to **stderr** so `--json` stdout stays machine-readable.

The label list is duplicated in `api/cloudphone_logging.py` and
`scripts/lib/log.sh`; `tests/test_logging.py` fails if the two drift apart.

## Filtering

```bash
grep '\[APM\]' unified.log
grep -E '\[(CMD|VNC)\]' unified.log
grep -E '\[(WARN|ERROR)' unified.log
jq -r 'select(.type=="VNC")' < unified.jsonl
```
