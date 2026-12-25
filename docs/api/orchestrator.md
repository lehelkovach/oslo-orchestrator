# Orchestrator API reference

The orchestrator (`orchestrator/server.py`) keeps a pool of phones, gives each
user one phone at a time, relays calls to the phone's Control API and runs
procedures. Start it with `python3 orchestrator/server.py`, or install
`systemd/cloud-phone-orchestrator.service`. It also leases per-owner browsers
(the `chrome` pool) and is the authenticated relay for every browser and phone
command: see [isolation.md](../isolation.md).

Base URL: `http://<host>:8090` (`ORCH_HOST`, `ORCH_PORT`; default
`127.0.0.1:8090`). A wildcard or public bind, or a missing `ORCH_API_TOKEN`,
makes it refuse to start (see isolation.md for the overrides).

**State.** With `ORCH_STATE_DB` set, instances, leases, phone and browser
sessions, tenancy and ticket digests persist across restarts. Without it they
are in memory. Operations and procedure results are always in memory. VMs it
created in `oci` mode keep running either way.

## Authentication and health

The orchestrator has two tokens, one for each direction:

| Variable | Direction | Meaning |
|---|---|---|
| `ORCH_API_TOKEN` | Inbound | What callers of the orchestrator must send |
| `ORCH_CONTROL_API_TOKEN` | Outbound | What the orchestrator sends to phones. Must equal the phones' `API_TOKEN`. Falls back to `ORCH_API_TOKEN`. |

Every endpoint except `GET /health` and `/relay/*` needs
`Authorization: Bearer <ORCH_API_TOKEN>`. `/relay/*` takes a session ticket
instead (below). A rejected call gets `401` with
`code: "auth_required"` or `"auth_invalid"`, in the same shape as the Control
API.

`GET /health` is open and reports whether *your* token would be accepted:

```json
{"status": "ok", "auth": {"required": true, "presented": true, "ok": true},
 "default_purpose": "automation", "default_runtime": "redroid",
 "deploy_mode": "mock", "runtime": "mock",
 "instances": 1, "sessions": 1, "max_instances": 5,
 "phone_provider": {"name": "builtin"}, "pool": {...}}
```

`status` is `ok` or `unauthorized`. With `ORCH_PHONE_PROVIDER=oci`,
`phone_provider` is `{"name": "oci", "live", "max_instances",
"launches_last_hour", "max_launches_per_hour", "auth"}` (`auth` is
`instance_principal` or `config`, never a credential).

Before running an operation or a procedure on a phone, the orchestrator calls
that phone's `/health`. If the phone reports that the orchestrator's token is
rejected, the run fails before the first step with an error naming
`ORCH_CONTROL_API_TOKEN`. A `401`/`403` from a phone during a relay raises the
same error.

JSON endpoints need `Content-Type: application/json`.

## Purpose and runtime

Requests that create or pick a phone accept `purpose` or `runtime`:

| Value | Resolves to |
|---|---|
| no value, `default` | `ORCH_DEFAULT_PURPOSE`: `automation` when unset |
| `automation`, `play`, `mobile`, `phone`, `gapps`, `redroid` | `automation` on Redroid |
| `camera`, `ingest`, `stream`, `rtmp`, `webrtc`, `cuttlefish`, `video`, `mic` | `camera` on Cuttlefish |
| `runtime: "redroid"` / `"cuttlefish"` | Wins over `purpose` |

Anything else is a `400`. The two pools never share instances.

`ORCH_DEFAULT_PURPOSE=camera` is for an orchestrator whose only phones are
camera phones: a caller that names no purpose (`POST /sessions`, `GET` and
`DELETE /sessions/<owner>`, `POST /tickets`, `POST /sessions/<owner>/kill`,
operations and procedures) then means the person's camera phone, the same
lease `purpose: "camera"` names, and no ordinary phone is made beside it. A
caller that says `automation` still gets the ordinary pool. A value that is
neither purpose stops the orchestrator at start-up. `GET /health` reports
`default_purpose` and `default_runtime`.

## Sessions (one phone per user)

### `POST /sessions`

```json
{"owner_user_id": "alice", "purpose": "automation", "ttl_seconds": 3600, "provision": true}
```

`owner` and `user_id` are accepted as aliases for `owner_user_id`; `ttl` for
`ttl_seconds` (minimum 10). With `provision: false` it only reuses an idle
instance.

The orchestrator renews the user's existing session if it is still valid and
for the same runtime. Otherwise it picks an idle instance of the right
runtime, or provisions one, and leases it to the user.

```json
{"success": true, "created": true, "session": {
  "owner_user_id": "alice", "instance_id": "...", "api_url": "http://127.0.0.1:8080",
  "adb_connect": "127.0.0.1:5555", "runtime": "redroid", "purpose": "automation",
  "ttl_seconds": 3600, "name": "...", "gapps": true, "ingest": null, "saved_state": "new"}}
```

`201` when a session was created, `200` when renewed.

`saved_state` says what the lease started on: `"resumed"` when the owner's
earlier data is behind it (their own volume already existed, or this phone last
served them and was not reset since), `"new"` when nothing of theirs is. It is
what the orchestrator's records say, not a reading of the phone. A renewal
keeps the value the lease got when it was created
([isolation.md](../isolation.md#saved-state-where-an-owners-data-lives)). For `camera` sessions,
`ingest` tells you where to publish:

```json
"ingest": {"rtmp_url": "rtmp://<host>/live/cam", "server": "rtmp://<host>/live", "rtmp_app": "live", "stream_key": "cam", "host": "<host>"}
```

The host is taken from the instance's `api_url`. With `ORCH_CAMERA_PROVIDER=oci`
the host is the camera host's public address and the key belongs to the lease:
see [Camera phones on demand](#camera-phones-on-demand).

Errors: `400` for a missing owner or bad purpose; `409` when the phone is in
use, the pool or instance limit is reached, or the phone is "not clean" (see
below); `500` for other failures (for example a failed deploy).

With `ORCH_PHONE_PROVIDER=oci` a provisioning refusal carries a `code`:
`429 oci_cap` (one of the two hard caps, with `live`, `max_instances`,
`launches_last_hour`, `max_launches_per_hour` in the body; no OCI call was
made), `502 oci_error` (an OCI service error, with `service_code` and
`service_status`; never retried), `504 oci_timeout` / `504 oci_unhealthy` (the
instance did not reach `RUNNING`, or its Control API never answered
`/health`; the body's `terminated` says whether the instance was then
terminated), `500 oci_auth` / `oci_config` / `oci_sdk_missing`.

**Tenant isolation.** An instance remembers the last owner who leased it. It
is refused to a different owner unless a reset was recorded after that use.
An owner who comes back gets the phone that holds their data, before any other
idle one. A different owner gets another phone: an idle one nobody's data is
on, or a new one when the pool has room. Without room they get
`409 phone not clean`. No endpoint records a reset yet, so with per-instance
data a phone serves only its first owner until it is deleted
(`DELETE /instances/<id>`); with `ORCH_PHONE_DATA=per_user` the phone is
reused and each owner's data is their own volume.

**New phones and Google accounts.** A phone the orchestrator started from an
image (`redroid` or `oci` mode, or `ORCH_PHONE_PROVIDER=oci`) is asked
`GET /apps/play/status` before an owner who has nothing on it gets it. If it
reports a signed-in Google account, or cannot answer, the lease is refused with
`409 phone not clean` (the sign-in came with the image and belongs to somebody
else) and no lease is taken. If its host is hibernated the answer is the usual
`503 waking` and the phone is asked on the retry. `ORCH_IMAGE_ACCOUNT_GUARD=off`
turns the check off. Mock records and phones on a per-owner volume are not
asked.

### Other session endpoints

| Method and path | Response |
|---|---|
| `GET /sessions` | `{"count", "sessions": [...]}` |
| `GET /sessions/<owner_user_id>` | The session, or `404` if missing or expired |
| `DELETE /sessions/<owner_user_id>` | Releases the lease: `{"success": true, "released": true, "session": {...}}`. `released` is a yes or no; the session that was released is under `session`. Before 2026-12-22 `released` held the session object. The phone's data is not wiped. |

### `GET /pool`

```json
{"success": true, "pool": {
  "automation": {"runtime": "redroid", "total": 1, "leased": 1, "idle": 0, "max": 3},
  "camera": {"runtime": "cuttlefish", "total": 0, "leased": 0, "idle": 0, "max": 2}}}
```

## Instances

| Method and path | Body | Response |
|---|---|---|
| `GET /instances` | | List of instance records |
| `POST /instances` | `{"purpose"}` or `{"runtime"}` | `201` with the new record; `400` bad purpose; `409` when a limit is reached or a golden image ID is missing |
| `DELETE /instances/<id>` | | `redroid` mode: runs `redroid-up.sh --down` (deletes the container's data). `oci` mode: terminates the VM. `mock`: forgets it. A `provider: "oci"` instance: terminates the Compute instance with its boot volume (`502 oci_error` with the service code if OCI refuses; the record then stays). A session on the instance is released first (its lease, tickets and streams end); with `ORCH_PHONE_DATA=per_user` the owner's volume is closed and kept. |
| `POST /instances/<id>/lease` | `{"owner": "default", "ttl_seconds": 300}` | `{"success", "instance_id", "owner", "ttl_seconds"}`; `409` if leased by another owner (the same owner renews); `409 {"code": "phone_not_clean"}` if the instance carries another owner's data, or is a new phone whose image carries a Google account; `400` if TTL < 10; `503 waking` while a hibernated host starts |
| `DELETE /instances/<id>/lease` | | `{"success", "instance_id"}` |

An instance record contains `id`, `name`, `api_url`, `adb_connect`, `mode`,
`runtime`, `purpose`, `gapps`, `instance_ocid`, `created_at`, `last_used`,
and depending on mode `container`, `image`, `public_ip`, `golden_image`; a
phone from `ORCH_PHONE_PROVIDER=oci` also carries `provider: "oci"`,
`private_ip`, `shape` and `owner_tag`, and its `api_url` is
`http://<private_ip>:8080`.

How instances are provisioned depends on `ORCH_DEPLOY_MODE`:

| Mode | Automation (Redroid) | Camera (Cuttlefish) |
|---|---|---|
| `mock` | Record pointing at `ORCH_MOCK_API_URL` | Record pointing at `ORCH_MOCK_CAMERA_API_URL` or `ORCH_MOCK_API_URL` |
| `redroid` | `redroid-up.sh` container on the next ADB port; Control API `ORCH_REDROID_API_URL` | OCI VM from `CUTTLEFISH_GOLDEN_IMAGE_ID` (required) |
| `oci` | OCI VM from `REDROID_GOLDEN_IMAGE_ID` | OCI VM from `CUTTLEFISH_GOLDEN_IMAGE_ID` |

`ORCH_CAMERA_PROVIDER=oci` overrides the camera column in every mode
([Camera phones on demand](#camera-phones-on-demand)).

`ORCH_PHONE_PROVIDER=oci` overrides the automation column in every mode: one
OCI Compute instance per phone from `ORCH_OCI_IMAGE_ID`, through the SDK with
an instance principal, capped by `ORCH_OCI_MAX_INSTANCES` and
`ORCH_OCI_MAX_LAUNCHES_PER_HOUR` ([deploy-oci.md](../deploy-oci.md#phones-as-oci-instances-orch_phone_provideroci)).

## Camera phones on demand

With `ORCH_CAMERA_PROVIDER=oci` a `purpose: "camera"` session is served by x86
cloud hosts the orchestrator creates, stops when idle and starts again
([deploy-oci.md](../deploy-oci.md#camera-phones-on-demand-orch_camera_provideroci)).
Unset, camera sessions behave as described above.

A camera phone is a **second lease beside the owner's ordinary phone**: leasing
or releasing one leaves the other alone. `GET` and `DELETE /sessions/<owner>`,
`POST /tickets` and `POST /sessions/<owner>/kill` mean the camera one when the
call says `purpose=camera`, otherwise the ordinary one.

`POST /sessions {"owner_user_id", "purpose": "camera", "ttl_seconds"}`:

| Answer | When |
|---|---|
| `201` / `200` with the session | Leased / renewed. `ingest` is `{"rtmp_url": "rtmp://<public ip>/live/<key>", "server": "rtmp://<public ip>/live", "stream_key": "<key>", "rtmp_app": "live", "host": "<public ip>"}` |
| `503 {"status": "waking", "code": "waking", "eta_seconds", "retry_after", "error"}` | A stopped host is starting or a new one is being created, in the background. Repeat the request. |
| `503 {"status": "unavailable", "code": "no_phone_free", "error": "No cloud phone is free right now. Try again later."}` | A cap (hosts, creations an hour, the monthly estimate) is reached, or every host holds another person's phone state. |
| `503 {"status": "unavailable", "code": "start_failed", "error": "The cloud phone could not be started. Try again in a few minutes."}` | A creation or start failed, or the phone did not take its stream key. A failure is said once; the next request tries again within the caps. No lease is held. |

None of these answers names a host, a cloud provider, a cost or a cap. The
reason is in `GET /admin/alerts` and the log.

**The stream key** is random for each lease (40 hex characters) and set on the
phone (`POST /ingest/key`) before the session is answered; if that fails there
is no session. **Renewing a live lease returns the same key and does not call
the phone**, because setting a key ends the running stream. That holds across
an orchestrator restart too, unless `ORCH_API_TOKEN` was changed: the key is
derived from it and a nonce in the state store, so the store never holds the
key itself, and after such a change the next renewal sets and returns a new
key. After release or expiry the phone accepts no key; a phone that cannot be
told at that moment is told on a later pass (every minute). The key is only in
the answers of `POST /sessions`, `GET /sessions/<owner>?purpose=camera` and the
route below, never in `GET /sessions`, `/admin/*` or a log line.

`POST /instances` and `POST /instances/<id>/lease` refuse camera hosts (`409`),
operations and procedures do not pick one without an `instance_id`, and
`/relay/phone/ingest/key` is `403 path_denied`.

| Method and path | Response |
|---|---|
| `GET /sessions/<owner>/ingest?purpose=camera` | For the holder of a live camera lease: `{"success": true, "publishing": bool, "since": "<UTC>" or null, "server", "stream_key"}`. `404 {"error": "session not found"}` for anybody else, whoever holds one. `503 waking` while the leased host starts. A phone that does not answer: the `502` / `504` codes of [Relay to a phone](#relay-to-a-phone). |
| `GET /admin/spend` | `{"month": "2026-12", "usd", "limit_usd", "hosts": [{"name", "state", "in_use", "idle_seconds", "hours_month", "usd_month"}]}`. **An estimate**, not a bill: running time seen, times `ORCH_CAMERA_USD_PER_HOUR`. `state` is the host's hibernation state, `creating`, or `gone` for one deleted this month. |
| `GET /admin/alerts?after=<seq>` | `{"alerts": [{"seq", "at", "kind", "severity", "text"}], "last_seq"}`, oldest first; the newest 500 are kept. `severity` is `warning`, `error` or `critical`. If `last_seq` is lower than the caller's own number, the state store was replaced: start again from 0. `400` if `after` is not a number. |

Alert kinds: `spend_warn` (50 % and 80 % of the monthly limit) and `spend_cap`
(100 %), each once a month for a given limit; `hosts_cap` (a request was
refused for a cap, or a camera host without a record was found);
`launch_failed` (a creation or start failed, or a phone refused its key);
`capacity` (the cloud had no capacity to start a stopped host); `stop_failed`
(an idle host is still running); `long_lease` (one lease over
`ORCH_CAMERA_LONG_LEASE_HOURS`, once). They are for the operator: OSLO mails
them to the admin address and shows none to a user.

`GET /health` has `camera_provider: {"name", "live", "max_instances",
"launches_last_hour", "max_launches_per_hour", "creating"}`.

## Hibernated hosts

With `ORCH_HIBERNATE_ALLOWLIST` set, phone hosts on it are stopped when idle
and started again on demand ([deploy-oci.md](../deploy-oci.md#hibernate-idle-phone-hosts-orch_hibernate_allowlist)).
`POST /sessions`, `POST /instances/<id>/lease` and `/phones/<id>/…` on a
stopped host keep the lease and answer
`503 {"status": "waking", "code": "waking", "eta_seconds", "retry_after", "error": "Waking the cloud phone, about N min"}`
with a `Retry-After` header. Retry the same request until it is 2xx. A
failed wake is answered once with its own code: `oci_capacity` (503),
`oci_error` (502), `oci_timeout` / `oci_unhealthy` (504) or `oci_gone` (410).

| Method and path | Body | Response |
|---|---|---|
| `GET /hosts` | | `{"enabled", "active", "idle_minutes", "hosts": [{"name", "state", "idle_seconds", "held", "error", "code"}]}` |
| `POST /hosts/<name>/wake` | `{"hold_seconds": 3600, "owner"}` | `200 {"status": "ready"}` or the `503 waking` / failure answers above; `404 not_managed` for a host that is not allowlisted or is protected. A hold keeps the host from being stopped until it runs out. |
| `DELETE /hosts/<name>/hold` | | Ends the hold; the idle window starts then |

`/health` carries the same report under `hibernate`.

## Relay to a phone

These forward to the instance's Control API with `ORCH_CONTROL_API_TOKEN` and
the instance's ADB serial in `X-Cloud-Phone-Adb`. They return the Control
API's JSON. `404` if the instance is unknown. A phone that fails is answered
with JSON `{"code", "error"}`, never the phone's body:

| The phone | Answer |
|---|---|
| answers an error status (4xx, 5xx) | `502 upstream_error`, with `upstream_status` |
| answers something that is not JSON | `502 upstream_error` |
| rejects the orchestrator's token (`401`, `403`) | `502 upstream_auth` |
| refuses the connection | `502 upstream_unreachable` |
| does not answer within `ORCH_API_TIMEOUT` | `504 upstream_timeout`, with `timeout_seconds` |
| answers a redirect (`301`, `302`, `303`, `307`, `308` with a `Location`) | `502 upstream_redirect`; the redirect is not followed |

Before 2026-12-22 the first five were a `500` HTML page. Each call writes one
audit line (`verb=GET phones/health`, `ok=true` or `false`) and a failure one
ERROR line: see [isolation.md](../isolation.md).

Each call to a phone waits `ORCH_API_TIMEOUT` seconds (default 30). The
Control API's install routes (`POST adb/install`, `POST apps/install`,
`POST apps/play/install`) answer only when the install is over, so they wait
`ORCH_INSTALL_TIMEOUT` seconds instead (default 660: the Control API gives
`adb install` 120 s, `apps/install` 300 s after its downloads and a waited
Play install 600 s). Connecting to the phone still gets `ORCH_API_TIMEOUT`.

| Method and path | Control API call |
|---|---|
| `GET /phones/<id>/status` | `GET /status` |
| `GET /phones/<id>/health` | `GET /health` |
| `POST /phones/<id>/input` | `POST /device/input` (body passed through, `type` defaults to `tap`) |
| `GET /phones/<id>/screenshot` | `GET /device/screenshot/base64` |
| `POST /phones/<id>/jobs` | `POST /jobs` (returns `202`) |
| `GET /phones/<id>/jobs/<job_id>` | `GET /jobs/<job_id>` |
| `POST /phones/<id>/ui` | `POST /ui/command` |
| `GET /phones/<id>/appium` | `GET /appium/status` |
| `GET /phones/<id>/vnc` | `GET /vnc/status` |
| `GET /phones/<id>/logs` | `GET /logs` (query string passed through) |

The relays do not check that the caller holds a lease on the instance.

## Operations (older step runner)

### `POST /operations`

Either a login:

```json
{"operation": "login", "app_package": "com.example.app",
 "login": {"username": "...", "password": "...",
           "password_tap": {"x": 540, "y": 900}, "submit_tap": {"x": 540, "y": 1100}}}
```

or explicit steps with actions `start_app` (`package`), `input_text` (`text`),
`key` (`keycode`, default 66), `tap` (`x`, `y`), `sleep_ms` (`duration`):

```json
{"steps": [{"action": "start_app", "package": "com.example.app"},
           {"action": "sleep_ms", "duration": 800},
           {"action": "tap", "x": 540, "y": 900}],
 "purpose": "automation", "instance_id": "optional"}
```

Returns `202 {"operation_id", "status": "queued"}`. Poll
`GET /operations/<op_id>` for `status` (`queued`, `running`, `done`,
`failed`), `result` and `error`.

**Whose phone it runs on** (the same for `POST /procedures`; full description
in [isolation.md](../isolation.md#operations-and-procedures-whose-phone-a-run-may-use)).
Optional fields: `owner_user_id` (also `owner`, `user_id`), `instance_id`,
`lease_id`.

| The body names | The run is on | Refusal |
|---|---|---|
| `owner_user_id` | the phone leased to that owner | `409 {"error": "no phone is leased to this owner; lease one with POST /sessions", "code": "no_lease"}` |
| `owner_user_id` and `instance_id` and/or `lease_id` | that phone, if it is leased to that owner | `404 {"error": "phone not found", "code": "phone_not_found"}` |
| `instance_id` and no owner | that phone, if it is not leased and carries no owner's state | the same `404` |
| `lease_id` and no owner | | the same `404` |
| none of them | an idle phone that carries no owner's state, else a new one | none; the run is `failed` if the pool is full |

A phone that is another owner's is answered exactly like one that does not
exist. A refused call is not queued and stores nothing. An owner,
`instance_id` or `lease_id` that is not a string is
`400 {"error": "<field> must be a string"}`. Before 2026-12-22 an
`instance_id` was used whoever held it, an unknown one was `202` and then a
`failed` operation, and the owner fields were ignored. A caller that runs on a
leased phone must now name the owner who holds the lease.

The record of a run made for an owner carries `owner_user_id` and is read
with it: `GET /operations/<op_id>?owner_user_id=<owner>`. Without it, or with
another owner, the answer is `404 {"error": "operation not found"}`, as for an
id that does not exist. A run made with no owner is read by its id alone.

The stored operation never holds the request's password or typed text, while
it runs or after. `payload` is the request body as the log would show it: a
password as `"***"`, `text` and the login's `username` as `"<12 chars>"`, a
key code as a navigation key's name (`"ENTER"`) or `"<key>"`, a shell
`command` as `"<input, 31 chars>"`. `result.steps` (the steps that ran) is
masked the same way. `result.results` (what the phone answered) and `error`
are kept, with the request's password values replaced by `"<redacted>"` if
they repeat them. Before 2026-12-22 the record held the request body as sent,
including the password.

## Procedures

The newer step runner, with one action vocabulary across surfaces. Full
description: [procedures.md](../procedures.md).

| Method and path | Body | Response |
|---|---|---|
| `GET /procedures/surfaces` | | `{"surfaces": {"mobile": [...], ...}, "actions": [...], "sensitive": [...]}` |
| `POST /procedures/validate` | `{"steps", "surface", "approve", "instance_id"}` | `{"valid": true, "steps", "count"}`; `400 {"valid": false, "error"}`; `200 {"valid": false, "needs_approval": true}` |
| `POST /procedures` | `{"steps", "surface": "mobile", "sync": false, "approve": false, "owner_user_id", "instance_id", "lease_id", "purpose", "runtime"}` or a login shortcut `{"app_package" or "url", "login": {"username", "password", "password_label"}}` | `202 {"procedure_id", "status": "queued"}`, or with `sync: true` the finished record. `404 phone_not_found` and `409 no_lease` as for [`POST /operations`](#post-operations): the phone is chosen by the same rule |
| `GET /procedures/<id>` | `?owner_user_id=` for a run made for an owner | The record; `404 {"error": "procedure not found"}` for an unknown id, and for a run made for an owner that the call does not name |

A procedure record:

```json
{"id": "...", "kind": "procedure", "status": "done", "error": null,
 "payload": {...},
 "result": {"instance": {...}, "status": "done", "failed_index": null,
            "steps": [{"index": 0, "action": "tap", "surface": "mobile",
                       "status": "ok", "duration_ms": 3, "result": {...}}]}}
```

`status` is `queued`, `running`, `done`, `failed` or `needs_approval`.
`payload` is masked as for an operation (above), in the answer to a `sync`
`POST` too. Each step's `result` and `error`, and the record's `error`, are
what the phone or driver answered, with the request's password values
replaced by `"<redacted>"`.

## Logs

`GET /logs?type=ORC,CMD&n=200` returns the orchestrator's own recent log
lines, in the same format as the Control API's `/logs`. Unlike the Control
API, this endpoint requires the token. Text typed on a phone is logged as its
length (`'text': '<12 chars>'`), never as the text; a key as a navigation
key's name or `<key>`; a shell command as its program and length: see
[logging.md](../logging.md).

## Browsers, tickets and the relay

Full description in [isolation.md](../isolation.md).

### `POST /sessions` with `purpose: "browser"`

```json
{"owner_user_id": "slack:U0EXAMPLE", "purpose": "browser", "ttl_seconds": 3600,
 "proxy": {"id": "owner-resi", "upstream": "http://user:pass@proxy.example:8000"},
 "lease_id": "bl-... (optional: renew this lease; another owner's is 403)",
 "slot": "main (optional, ^[a-z0-9_-]{1,32}$: one more browser of this owner under this name)"}
```

A **slot** is one of the owner's browsers: its own Chrome, profile and
DevTools port, still that owner's. `main` (the default) is the browser every
caller had before slots and renews as before. The session carries `slot` and
`isolation_key` (`<owner token>/<slot>`). `ORCH_BROWSER_SLOTS_PER_OWNER`
(default 1) caps the slots one owner holds: over it, `429 slots_exhausted`
with `cap` and the held `slots` in the body. The pool limit
`ORCH_MAX_CHROME_INSTANCES` still applies on top (`409 at_capacity`).

`201` (new) / `200` (renewed):

```json
{"success": true, "created": true,
 "session": {"lease_id": "bl-…", "owner_user_id": "…", "owner_token": "slack-U0EXAMPLE-1a2b3c4d",
             "purpose": "browser", "runtime": "chrome", "chrome_runtime": "docker",
             "profile_dir": "/var/lib/cloud-phone-orchestrator/profiles/slack-U0EXAMPLE-1a2b3c4d",
             "proxy_id": "owner-resi", "proxy_upstream": "http://proxy.example:8000", "egress": "owner",
             "acquired_at": 0, "expires_at": 0, "ttl_seconds": 3600, "renewals": 0},
 "ticket": "ort_…", "ticket_id": "…", "ticket_expires_at": 0,
 "relay": {"cdp_ws_url": "ws://<orchestrator>/relay/cdp/bl-…"}}
```

Refusals: `400 owner_required`, `400 bad_slot`, `403 forbidden` (another owner's lease),
`409 at_capacity`, `409 proxy_changed`, `429 slots_exhausted`, `503 profile_not_encrypted`.

`GET /sessions/<owner>?purpose=browser` and `DELETE /sessions/<owner>?purpose=browser`
read and release it. Release keeps the profile and answers
`{"success": true, "released": true, "session": {...}, "profile_kept": true}`;
before 2026-12-22 the browser session was under `released`. Both
take `&slot=<slot>` or `&lease_id=<id>` (body or query) to name one of the
owner's slots; the default is `main`. Releasing one slot never touches
another; another owner's lease id is `403`. `/tickets` and
`POST /sessions/<owner>/kill` take `slot` / `lease_id` the same way.
`GET /sessions` lists `browser_sessions` next to the phone `sessions`, each
with its `slot`.

A phone `POST /sessions` now also returns `ticket`, `ticket_id`,
`ticket_expires_at` and `relay: {phone_api_url, phone_stream_url}`, and the
session carries a `lease_id` and `expires_at`.

### Tickets

| Endpoint | Body | Result |
|---|---|---|
| `POST /tickets` | `{owner_user_id, purpose?, lease_id?, ttl_seconds?}` | A fresh ticket for that owner's own current lease. `403` for another owner's `lease_id`, `404` if the owner holds none. |
| `POST /tickets/revoke` | `{ticket}` or `{ticket_id}` | `{revoked: bool}` |
| `POST /sessions/<owner>/kill` | `{purpose?}` | Kill switch: revokes every ticket for the lease and drops its open streams. `{tickets_revoked, streams_dropped}` |

### Profiles

| Endpoint | Notes |
|---|---|
| `GET /profiles/<owner>` | `{owner_token, profile_dir, exists, mode}` |
| `DELETE /profiles/<owner>` | Body `{"confirm": "<owner>"}` (`400` otherwise). `409 lease_active` while leased. |

With `ORCH_BROWSER_PROFILE=volume`, `GET /profiles/<owner>` returns
`{owner_token, profile_dir (the mount point), exists, volume: true}` and
`DELETE /profiles/<owner>` deletes the owner's browser-profile volume.

### Per-owner volumes

On when `ORCH_PHONE_DATA=per_user` or `ORCH_BROWSER_PROFILE=volume`
([isolation.md](../isolation.md#per-owner-volumes-phone-data-and-browser-profiles)).

| Endpoint | Notes |
|---|---|
| `GET /volumes/<owner>` | That owner only: `{owner_token, volumes: {"phone-data": {exists, open, limit_bytes, size_bytes, used_bytes, used_pct}, "browser-profile": {…}}}` (the kinds whose flag is on). `404 volumes_disabled` with both flags off. |
| `DELETE /volumes/<owner>/<kind>` | `kind` is `phone-data` or `browser-profile` (`404` otherwise). Body `{"confirm": "<owner>"}` (`400` otherwise). `409 lease_active` while leased. Wipes the LUKS keyslots, then removes the image. `{deleted, kind}` |

A phone session leased with `ORCH_PHONE_DATA=per_user` carries
`"data": {"source": "user_volume", "kind": "phone-data", "owner_token": "…"}`.
New refusals on `POST /sessions` (phone or browser): `507 host_disk_low`,
`503 volume_key_missing` / `volume_key_insecure`, `403 volume_key_mismatch`,
`501 per_user_unsupported` (phones outside `redroid` mode), `500
volume_command_failed`. `POST /instances/<id>/lease` answers `409
use_sessions` while `ORCH_PHONE_DATA=per_user`.

`GET /health` has `volumes: {enabled, phone_data, browser_profile, root,
host_free_gb, host_uncommitted_gb, min_free_gb}` (no owners, no key material).

### Relay (ticket auth, no orchestrator token)

| Route | Notes |
|---|---|
| `WS /relay/cdp/<lease_id>` | DevTools of the ticket's browser. Close codes: 4401 ticket, 4410 killed, 4502 browser gone. Over the rate limit a command gets `{"id": n, "error": {"code": -32000, "message": "rate limited by orchestrator relay"}}`. |
| `GET/POST/PUT/DELETE /relay/phone/<path>` | Control API of the ticket's phone; `429` over the rate limit; `config`, `ingest/key`, `.`, `..` and `://` in the path refused (`403 path_denied`). A `POST`/`PUT` body is forwarded: JSON parsed and re-sent as JSON; any other body (an app file as `multipart/form-data` to `adb/install`, `application/octet-stream`) byte for byte with the caller's `Content-Type`. A body over `ORCH_RELAY_MAX_BODY_MB` (default 256) is `413 body_too_large` with `limit_bytes` and is not forwarded. No other caller header is forwarded. A redirect from the phone is not followed: `502 upstream_redirect`. A phone that does not answer in `ORCH_API_TIMEOUT` is `502 upstream_unreachable`; the install routes (`POST adb/install`, `apps/install`, `apps/play/install`) wait `ORCH_INSTALL_TIMEOUT` and then answer `504 upstream_timeout` with `timeout_seconds` and an `error` saying the phone may still be installing (check its app list before sending the install again). |
| `WS /relay/phone/stream` | Screen frames `{"type": "frame", "seq": n, "frame": {...}}` out; input events in: `{type, x, y, x1, y1, x2, y2, text, keycode, duration}` go to the phone's `POST /device/input`, any other field is dropped. A swipe is `{type: "swipe", x1, y1, x2, y2, duration}`. |

With `ORCH_REQUIRE_TICKETS=1` the older `/phones/<instance_id>/*` routes
answer `403 tickets_required`.
