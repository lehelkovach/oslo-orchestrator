# Multi-user isolation: browsers, phones, tickets and the relay

Two owners must never share a browser, a profile, a proxy exit or a phone, and
neither may reach the other's container. This page explains how the
orchestrator enforces that, how to run it, and what it does not do.

## The model

The orchestrator leases **phones** (Redroid automation, Cuttlefish camera) and
**browsers** (the `chrome` pool) per owner, and it is the **router** for every
command and byte between an OSLO session and its container:

```
OSLO session ──ticket──▶ orchestrator relay ──▶ that owner's browser / phone
                         (owner + lease check,       (loopback / private net,
                          rate limit, audit,          never published)
                          kill switch)
```

- A lease is refused across owners, never silently reassigned. A full pool
  answers `409 at_capacity`; it never evicts somebody else.
- Every lease has an explicit `expires_at`. An expired lease is reaped: its
  browser stops and its tickets die. Its profile stays.
- Releasing a browser stops it and keeps the profile, so the owner's sessions
  survive. Deleting a profile is its own call (`DELETE /profiles/<owner>`),
  needs `{"confirm": "<owner>"}`, and is refused while the owner holds a lease.
- Callers never see a container address. `POST /sessions` returns a
  **ticket** and relay URLs; the internal DevTools port and URL stay inside.

## Tickets

A ticket (`ort_…`) is a short-lived bearer bound to one owner and one lease.

- Minted on `POST /sessions` and `POST /tickets` (orchestrator token required).
  `POST /tickets` only mints for the caller's **own** current lease; naming
  another owner's `lease_id` is `403`.
- Lifetime `ORCH_TICKET_TTL_SECONDS` (default 300, max 3600), never longer
  than the lease.
- Revocable: `POST /tickets/revoke {ticket | ticket_id}`. Releasing a lease
  revokes all its tickets. `POST /sessions/<owner>/kill` revokes them and drops
  every open stream for that lease at once (the kill switch).
- Stored as SHA-256 digests, so the state database never holds a usable
  bearer, and a revocation survives a restart.
- Presented as `X-Orch-Ticket: <ticket>`, or `Authorization: Bearer <ticket>`,
  or `?ticket=` for browser WebSockets that cannot set headers (the Watch
  page). The access log redacts `ticket=` values, and every other query value
  under `/relay/`.

## The relay

| Route | For | Notes |
|---|---|---|
| `WS /relay/cdp/<lease_id>` | the owner's browser (DevTools) | Playwright `connectOverCDP(url, {headers: {"X-Orch-Ticket": t}})`. The Watch screencast travels on this socket. The path's lease must equal the ticket's. |
| `GET/POST/PUT/DELETE /relay/phone/<path>` | the owner's phone Control API | `<path>` is the Control API path (`device/input`, `device/screenshot/base64`, `ui/command`, `adb/install`, …). `config`, `..` and `://` are refused. JSON bodies and file uploads (`multipart/form-data`, raw bytes) are forwarded, up to `ORCH_RELAY_MAX_BODY_MB` (default 256; `413 body_too_large` above it). A redirect from the phone is refused (`502 upstream_redirect`). Install routes wait `ORCH_INSTALL_TIMEOUT`, every other call `ORCH_API_TIMEOUT`. |
| `WS /relay/phone/stream` | the phone's screen and input (Watch / take-over) | Frames out at `ORCH_PHONE_FPS`; `{type, x, y, x1, y1, x2, y2, text, keycode, duration}` input events in, nothing else. |

On every message the relay checks the ticket is live and the lease is still
held by the ticket's owner, applies the per-lease rate limit
(`ORCH_RELAY_RATE`/`ORCH_RELAY_BURST`; a CDP command over the limit gets a
CDP error reply, an HTTP call gets `429`), and writes one audit line per
command (`AUD` label):

```
relay owner=<owner token> lease=<lease id> kind=cdp verb=Page.navigate ms=1.84 ok=true
```

Never payloads, URLs, cookies or keystrokes. The owner appears as its owner
token (`<slug>-<8 hex>`), the same token OSLO uses for cookie jars.

The container is resolved from the ticket only. An `instance_id`, `api_url`,
`adb_connect` or `X-Cloud-Phone-Adb` in a relayed request is ignored, and the
caller's headers are never forwarded, with one exception: the `Content-Type`
of a body that is not JSON, which the phone needs to read an uploaded file.
The relay holds a forwarded body in memory, so `ORCH_RELAY_MAX_BODY_MB` is
also the most memory one upload can take. A body whose declared length is
over the limit is answered `413` without being read by the relay; the server
then reads and discards what the client is still sending, so a client in the
middle of an upload reads the `413` instead of a connection reset. That
discarding is the development server's (werkzeug), not the relay's: it gives
up when nothing arrives for 10 ms at the moment it has discarded an exact
multiple of 10,000,000 bytes, and an upload that stalls there is cut off.

The orchestrator never follows a redirect answered by a phone. A `301`, `302`,
`303`, `307` or `308` with a `Location` would move the call, its body and the
`X-Cloud-Phone-Adb` header to an address the phone chose, or to a path the
relay refuses (`config`). On `/relay/phone/*` the caller gets
`502 {"code": "upstream_redirect"}` and the audit line says `ok=false`; a
stream frame becomes `{"error": "frame unavailable"}` and stream input is
audited `ok=false`; the `/phones/<id>/*` routes answer the same `502`. The
health waits (wake from hibernation, OCI provisioning) read a redirect as "not
healthy". The refusal and the log name the status, never the `Location`.

Text typed on a phone is never written to the log. The take-over stream, the
`/phones/<id>/*` routes, operations and procedures log an input event as its
type and the length of its text (`'text': '<12 chars>'`); `/relay/phone/*`
logs no body at all. The same holds for the other ways text reaches a phone:
a key event is logged by name only when it is a navigation key and as `<key>`
otherwise, a shell command as its program and length (`<input, 31 chars>`),
and query values on `/relay/*` are hidden in the access log, names kept. See
[logging.md](logging.md).

A stored operation or procedure (`GET /operations/<id>`, `GET /procedures/<id>`,
and the record in memory) never holds the request's password or typed text. The
request body is stored as the log would show it, from the moment it is queued:
a password as `***`, typed text and a login's user name as a length, a shell
command as its program and length, a key as above. The run works from the body
it was handed, which is gone when the run ends. What a phone answered is
stored as the phone sent it, with one exception: the request's password values
are replaced by `<redacted>` wherever a phone's answer or an error string
repeats them. Typed text that a phone repeats in its own answer (a `read` of
the screen, an error string) stays in the record.

The `/phones/<id>/*` routes write the same audit line as the relay, one per
call: `relay owner=<the phone's leaseholder, or -> lease=<its lease, or ->
kind=phone verb=POST phones/input ms=… ok=…`. A phone that answers an error or
something that is not JSON, refuses the connection or does not answer in
`ORCH_API_TIMEOUT` gets a JSON answer with a code (`upstream_error`,
`upstream_unreachable`, `upstream_timeout`, `upstream_auth`), `ok=false` in the
audit line and one ERROR line naming the instance, the verb and the code;
never the phone's body, what was sent, or a traceback. An operation or a
procedure that fails is one ERROR line too, with its id and the exception's
class (`Operation failed id=<id> (HTTPError)`); the reason is in its record.

### Containers accept the orchestrator only

- **Browsers**: DevTools listens on `127.0.0.1:<port>` on the orchestrator
  host (`local` runtime) or is published as `-p 127.0.0.1:<port>:9222`
  (`docker` runtime). Nothing off the host can reach it, and only the
  orchestrator holds the address.
- **Phones**: the Control API already requires `API_TOKEN`, which only the
  orchestrator holds (`ORCH_CONTROL_API_TOKEN`). Put phones on a private
  network and allow TCP 8080 from the orchestrator host only (OCI security
  list / NSG). Then set `ORCH_REQUIRE_TICKETS=1` so the old unticketed
  `/phones/<id>/*` routes (which route by a caller-supplied instance id) answer
  `403`. That flag is off by default because OSLO's current direct route uses
  them.

### Latency (measured 2026-10-30, loopback, `scripts/relay-latency.py`)

| Path | Direct p50 | Relayed p50 | Added |
|---|---|---|---|
| CDP round trip, real Chromium (`Browser.getVersion`, n=300) | 0.16 ms | 0.25 ms | +0.09 ms |
| CDP round trip, fake DevTools (n=300) | 0.11 ms | 0.34 ms | +0.23 ms |
| Browser screen frame, real Chromium (`Page.captureScreenshot`, n=30) | 36.0 ms | 35.0 ms | within noise |
| Phone frame over HTTP relay (n=300) | 2.3 ms | 5.2 ms | +2.9 ms |

A pure relay costs well under a millisecond per CDP message on one host; the
screenshot itself dominates a Watch frame. The HTTP phone path pays one extra
loopback HTTP request per call. Across hosts, add one network hop (OSLO to
orchestrator) to every message. If that ever makes CDP chatter too slow, the
later option is a short-lived signed **direct** ticket the browser container
verifies itself; it is not built.

## Browsers (the `chrome` pool)

`POST /sessions {"owner_user_id": "...", "purpose": "browser", "ttl_seconds": 3600, "proxy": {"id": "...", "upstream": "http://user:pass@host:port"}}`
(`purpose` may be `browser`, `web`, `chrome`; or `runtime: "chrome"`).

Each lease gets:

- **A profile directory** `ORCH_PROFILE_ROOT/<owner token>`, mode 0700 (the
  root too), created on first lease and reused on every later one. A symlinked
  or non-directory profile is refused. Only this directory is mounted into the
  owner's container.
- **An internal DevTools port** from `ORCH_CHROME_CDP_PORT_BASE`, never
  returned.
- **A proxy id and upstream** from the request (on the OSLO side, from the
  owner's own vault or connector). No upstream means `egress: "direct"`. An
  upstream with credentials gets a **per-lease authenticating relay** on
  `ORCH_CHROME_RELAY_BIND` (Chrome cannot send proxy credentials itself); the
  credential lives in memory only and dies with the lease. The database stores
  the upstream with the userinfo removed. Asking to change a lease's proxy is
  refused; release first (cookies travel with the exit that earned them).

Runtimes (`ORCH_CHROME_RUNTIME`): `mock` (no process; default with
`ORCH_DEPLOY_MODE=mock`), `local` (one Chromium per lease, `ORCH_CHROME_BIN`),
`docker` (one container per lease from `ORCH_CHROME_IMAGE` on
`ORCH_CHROME_NETWORK`, `--cap-drop ALL`, `no-new-privileges`).

**Slots.** An owner may hold several browsers at once, one per `slot`
(`POST /sessions {"slot": "swarm-1"}`), each its own runtime: profile
`ORCH_PROFILE_ROOT/<owner token>.slot-<slot>` (a sibling of the main profile,
so it is never mounted into the main browser's container), its own DevTools
port, its own lease and tickets, container `orch-chrome-<owner token>.<slot>`.
`main` is the default and the browser of before. The cap
`ORCH_BROWSER_SLOTS_PER_OWNER` (default 1) is the founder's switch; over it the
orchestrator answers `429 slots_exhausted`. A slot is still the owner's: the
same owner token, the same cross-owner refusals, the same relay. With
`ORCH_BROWSER_PROFILE=volume` the slots of one owner share that owner's one
encrypted profile volume (`<mount>/slots/<slot>`); it closes when the last slot
is released.

## Persistence

`ORCH_STATE_DB` names a SQLite file (0600). Instances, phone leases and
sessions, tenancy records, browser sessions and ticket digests are written
through on every change and reloaded at start, so after a restart every lease
maps to the same owner, revoked tickets stay revoked and the profile
directories are found again. Unset, state is in memory (the old behaviour) and
the orchestrator logs a warning. Proxy credentials and bearer tokens are never
written: after a restart an owner's next acquire supplies its upstream again.
Operations and procedure results are still in memory.

## Start-up policy and the systemd unit

- `ORCH_HOST` defaults to `127.0.0.1`. A wildcard (`0.0.0.0`, `::`) or public
  address is refused unless `ORCH_ALLOW_PUBLIC_BIND=1`. Private addresses
  (10/8, 172.16/12, 192.168/16, 100.64/10, link-local, fc00::/7) are accepted.
- No `ORCH_API_TOKEN` means the process exits with status 2, unless it binds
  loopback and `ORCH_ALLOW_NO_TOKEN=1` (local development).
- `systemd/cloud-phone-orchestrator.service` runs it as `cloudphone`, loopback,
  `ORCH_STATE_DB` and `ORCH_PROFILE_ROOT` under
  `/var/lib/cloud-phone-orchestrator` (0700), the token from
  `/etc/cloud-phone/orchestrator.env` (template:
  `config/orchestrator.env.example`). Installing it is a manual step.

**Upgrade note.** The old default bind was `0.0.0.0` with no token required.
An orchestrator started the old way (`python3 orchestrator/server.py` with no
`ORCH_HOST`/`ORCH_API_TOKEN`) now refuses to start. Set `ORCH_API_TOKEN` and
`ORCH_HOST` (the host's private address) before upgrading a running one.

## Encryption at rest for profiles

`ORCH_PROFILE_ENCRYPTION` makes the orchestrator **verify** encryption before
it creates or reuses a profile, and refuse (`503 profile_not_encrypted`) if
the check fails:

| Mode | Set up by the operator | Checked | Protects against | Does not protect against |
|---|---|---|---|---|
| `none` (default) | nothing | nothing (reported in `/health`) | — | anything at rest |
| `luks` | put `ORCH_PROFILE_ROOT` on a LUKS (dm-crypt) volume, e.g. a block volume formatted with `cryptsetup luksFormat`, opened at boot | the mount holding the root is a `dm-*` device whose `dm/uuid` starts with `CRYPT-` | a stolen disk, a detached block volume, a boot-volume snapshot | anyone on the running host with the service's or root's rights (the volume is open) |
| `fscrypt` | `fscrypt encrypt` the profile root; subdirectories inherit the policy | `fscrypt status <root>` says it is encrypted | as LUKS, per directory tree, on ext4/f2fs without repartitioning | the same, while the protector is unlocked |

Not done, said plainly:

- **No per-owner keys** with these two modes: both use one key for the whole
  profile root. Per-owner keys are what `ORCH_BROWSER_PROFILE=volume` adds;
  see [Per-owner volumes](#per-owner-volumes-phone-data-and-browser-profiles).
- **Nothing is encrypted by the orchestrator itself**, and nothing is set up
  automatically. The tests exercise the checks with fake `mountinfo`, sysfs and
  `fscrypt` output; no real LUKS volume or fscrypt policy was created here.
- A compromised orchestrator host can read every open profile. Isolation here
  is between tenants of one trusted host, not against its operator.

## Saved state: where an owner's data lives

What an owner did on a phone (a sign-in, installed apps, their data) is Android's
`/data`. Where that is kept, and so what "the same owner gets it back" and
"nobody else sees it" rest on, depends on how the orchestrator starts phones:

| How phones start | Where the owner's data is | The same owner, next lease | Another owner | Size limit | What deletes it |
|---|---|---|---|---|---|
| `mock` | Nowhere: a record that points at `ORCH_MOCK_API_URL`. Every record points at the same address, so mock mode isolates records, not data. | The same record | Another record, or `409` when the pool is full | None | `DELETE /instances/<id>` forgets the record |
| `redroid`, `ORCH_PHONE_DATA=instance` (default) | The container's own Docker volume | The same container | Another container when the pool has room, else `409 phone not clean` | None: it grows on the host disk | `DELETE /instances/<id>` (`redroid-up.sh --down`) |
| `redroid` or `mock`, `ORCH_PHONE_DATA=per_user` | The owner's encrypted volume ([below](#per-owner-volumes-phone-data-and-browser-profiles)) | Their volume is mounted as `/data`, on whichever phone is free | Their own volume, even on the phone the first owner just used | `ORCH_QUOTA_PHONE_GB` (8), the size of the image | `DELETE /volumes/<owner>/phone-data` with `{"confirm": "<owner>"}`, refused while leased |
| `oci` (golden-image VMs) | The VM's boot volume | The same VM | Another VM when the pool has room, else `409 phone not clean` | The boot volume | `DELETE /instances/<id>` terminates the VM |
| `ORCH_PHONE_PROVIDER=oci` | The VM's boot volume | The same VM | A newly launched VM within the caps, else `409 phone not clean` | The boot volume | `DELETE /instances/<id>` (terminates with the boot volume); the boot-time clean-up of orphans, see below |

Rules that hold in every row:

- **The owner comes back to their own data.** An idle phone that still holds the
  owner's state is chosen before any other idle phone. The lease says
  `"saved_state": "resumed"`; a lease that starts on nothing of the owner's says
  `"new"`. This is what the orchestrator's records say (the owner's volume
  existed, or the phone's last tenant was this owner and no reset was recorded
  since); the orchestrator does not read the phone.
- **Another owner never gets that data.** A phone that carries another tenant's
  state is skipped; without a clean or new one the answer is
  `409 phone not clean`, which names nobody. The raw `POST /instances/<id>/lease`
  makes the same refusal. Recording a reset clears it (`record_reset` in
  `server.py`), and the only code that records one is the switch of `/data` to
  another owner's volume under `per_user`. With per-instance data there is no
  wipe: delete the instance and let a new one be provisioned.
- **Nothing deletes saved state on release, expiry or the kill switch.** Release
  and expiry stop the container (per-user volumes) and close the volume; the
  kill switch only ends tickets and streams. Deleting a phone
  (`DELETE /instances/<id>`) releases the session on it and closes its owner's
  volume, which stays. Deleting a volume is its own confirmed call.

### A new phone must not bring anybody's Google account

Phones for several owners start from one image: a golden image, the image named
by `ORCH_OCI_IMAGE_ID`, a container image. If that image was made from a phone
with a Google account signed in, every phone started from it has that account.
The image is made in the phone repository or by an operator
([deploy-oci.md](deploy-oci.md)), where this orchestrator cannot look, so it
checks at the other end: before a phone it started in `redroid` or `oci` mode or
through the OCI provider goes to an owner who has nothing on it (a new phone, or
one reset since its last tenant), it asks the phone's
`GET /apps/play/status`, which reports whether a Google account is signed in,
never which. Signed in, or no usable answer: `409 phone not clean`, no lease,
nothing recorded for that owner, and an ERROR line that says what to do (rebuild
the image from a phone with no account, then delete the instance). The phone is
not terminated. The answer of a clean phone is kept on its record as
`image_check: {at, google_account: false, gapps_ready}`.

- An owner returning to their own phone is not asked: their own sign-in is
  supposed to be there.
- A phone on a hibernated host is started first (`503 waking`, no lease) and
  asked on the caller's retry.
- Not asked: mock records (also when `ORCH_MOCK_API_URL` points at a real phone),
  camera phones, and phones on a per-owner volume (the image's `/data` is not
  used).
- `ORCH_IMAGE_ACCOUNT_GUARD=off` (also `0`, `false`, `no`) turns it off, for a
  host that serves one owner whose image deliberately carries their sign-in, or
  for phones whose Control API has no `/apps/play/status`. Any other value
  leaves it on.
- The check knows about Google accounts only. Sign-ins inside other apps, and
  files left in an image, are not looked for.
- It rests on the tenancy record. Without `ORCH_STATE_DB` a restart forgets who
  a phone belongs to, and the owner's own signed-in phone is then refused like
  any other phone that arrives with an account.

Not built, said plainly:

- No size limit per owner outside `per_user` volumes, and none at all for
  `ORCH_PHONE_PROVIDER=oci`, which cannot be combined with `per_user`.
- With `ORCH_PHONE_PROVIDER=oci`, a phone the restarted orchestrator does not
  know (no `ORCH_STATE_DB`, or a lost one) and that is older than
  `ORCH_OCI_ORPHAN_TTL` is terminated at start-up with its boot volume, and its
  owner's data with it. That clean-up is a cost guard; set `ORCH_STATE_DB`.
- A run made with no owner (`POST /operations` or `POST /procedures` without
  `owner_user_id`) leaves no tenancy record: what it typed on a phone that was
  nobody's goes to the next owner who leases that phone. See
  [below](#operations-and-procedures-whose-phone-a-run-may-use).

## Operations and procedures: whose phone a run may use

`POST /operations` and `POST /procedures` make a phone do things: taps, typed
text, a login with a password. Until 2026-12-22 they chose the phone with no
owner, lease or tenancy check: a call could name any instance, and a call that
named nothing took whichever phone was idle, whoever's state was on it. The
rule now:

| The call names | It runs on | Otherwise |
|---|---|---|
| an owner (`owner_user_id`; also `owner`, `user_id`, as on `POST /sessions`) | the phone that owner holds a lease on (`POST /sessions`, or the raw `POST /instances/<id>/lease`) | `409 {"code": "no_lease"}`: lease first |
| an owner and `instance_id` or `lease_id` (the `lease_id` of the owner's phone session) | that phone, if it is leased to that owner | `404 {"code": "phone_not_found"}` |
| no owner, and `instance_id` | that phone, if it is nobody's: not leased, and no owner's state on it (never leased, or reset since) | `404 {"code": "phone_not_found"}` |
| no owner, and `lease_id` | nothing: a lease is an owner's | `404 {"code": "phone_not_found"}` |
| no owner and no phone | an idle phone that is nobody's, else a new one | the run fails when the pool has no room (`status: "failed"`) |

- **Another owner's phone reads like no phone.** Naming an instance or a lease
  that is leased to someone else, or that still carries someone else's state,
  gets the same `404` body as naming one that does not exist. The answer and
  the log line (`Refused an operation for owner token=<the caller's owner
  token, or -> code=phone_not_found`) name the caller's own owner and the
  code, never the instance, lease, owner or address that was named.
- **A refused call leaves nothing behind.** The refusal is the answer to the
  `POST`; nothing is queued, no record is stored, no phone is started. A
  queued run looks again when it starts, so a lease that ended in between
  ends the run as `failed` with nothing sent to a phone.
- **An owner's idle phone is not used without a lease**, by that owner
  either: an owner who released their phone leases it again first (and gets
  the same phone back, see [Saved state](#saved-state-where-an-owners-data-lives)).
- **An address in the body steers nothing.** `api_url` and `adb_connect` in
  the request are not read.
- **The record of a run made for an owner is read by naming that owner**:
  `GET /operations/<id>?owner_user_id=<owner>` (the same for `/procedures`).
  Without the owner, or with another one, the answer is the `404` of a run
  that does not exist. The record carries `owner_user_id`. A run made with no
  owner is read by its id alone, as before.

What this is and is not:

- The owner in the body is the caller's statement of whom it is acting for,
  like the owner on `POST /sessions`. The orchestrator token is still the
  only credential on these routes. The rule keeps a call made for one owner
  off another owner's phone; it does not stop a holder of the orchestrator
  token from naming the other owner. A ticket is the per-owner credential,
  and these two routes do not take one.
- A run with no owner still works on a phone that is nobody's, because that is
  what every caller sent before this rule. It records no tenancy, so what it
  leaves on the phone is there for the next owner who leases it. Making such
  a run mark the phone as used, or refusing runs with no owner, is not done.
- A procedure that only has `web`, `chrome` or `console` steps still needs a
  phone under the rule above, as it did before; those surfaces are reached
  through one driver URL for every owner and are not isolated per owner here.
- `POST /procedures/validate` with an `instance_id` checks the steps and sends
  nothing to the phone. It does not check whose the phone is: it answers
  `404 instance not found` only for an id that does not exist, and it counts
  as activity for hibernation (a hibernated host is started).
- The `/phones/<id>/*` routes still route by a caller-supplied instance id
  unless `ORCH_REQUIRE_TICKETS=1` (above).

## Per-owner volumes: phone /data and browser profiles

Off by default. Two flags move each owner's storage onto volumes that belong
to the **owner**, not to a container or an instance:

| Flag | Default | On |
|---|---|---|
| `ORCH_PHONE_DATA` | `instance` (one Docker volume per container, shared over time by whoever leases it, guarded by the tenancy check) | `per_user`: the owner's `phone-data` volume is bind-mounted as the Redroid container's `/data` for the lease |
| `ORCH_BROWSER_PROFILE` | `dir` (`ORCH_PROFILE_ROOT/<owner token>`) | `volume`: the owner's `browser-profile` volume is the Chrome profile |

Each volume (`orchestrator/user_volumes.py`) is:

- **The owner's.** `ORCH_VOLUME_ROOT/<owner token>/<kind>.img`, mounted at
  `<kind>.mnt` while leased (root, owner directory and mount point 0700, image
  0600). The owner token is the one used everywhere else; owners that would
  map outside the root, symlinked or hard-linked paths are refused.
- **Size-limited.** A sparse image of the owner's quota with ext4 inside: when
  the quota is full the owner gets `ENOSPC`, and the host file never grows past
  the quota. Defaults `ORCH_QUOTA_PHONE_GB=8`, `ORCH_QUOTA_BROWSER_GB=1`;
  per-owner overrides in `ORCH_VOLUME_QUOTA_FILE` (JSON, keyed by owner id or
  owner token, values in GiB: `{"avery-example": {"phone-data": 16}}`). An
  override applies when the image is created; growing an existing image is not
  built.
- **Encrypted with a key per owner.** LUKS2 (aes-xts, cryptsetup defaults).
  The key is HKDF-SHA256(master, info=`orch-volume:<owner token>:<kind>`), so
  every owner and every kind has its own key and owner B's key cannot open
  owner A's image. It reaches cryptsetup on stdin (`--key-file=-`), never in
  argv, the environment, the state database, a log line or `/health`. An
  already-open volume is handed out only after the requesting owner's key is
  checked against its header again.
- **Never handed to another owner.** A new owner's first lease creates a new
  image. On a phone, switching an instance's `/data` from one owner's volume to
  another's (or away from its per-instance volume) is recorded as a reset, and
  the tenancy guard still runs as a second check; if the switch did not happen,
  the lease is refused (`409 phone not clean`).
- **Opened only while leased.** Release and expiry stop the container, unmount
  the volume and close it (`umount`, `cryptsetup close`, `losetup -d`). The
  image stays. Deleting it is its own call (`DELETE /volumes/<owner>/<kind>`,
  or `DELETE /profiles/<owner>` for the browser volume), needs
  `{"confirm": "<owner>"}`, is refused while leased, and wipes the LUKS
  keyslots (`luksErase`) before removing the file.

The PBKDF is PBKDF2 at its minimum on purpose: the passphrase is a 512-bit
derived key, not something a person typed, and the argon2id default would cost
about 1 GiB of memory and a second or two on every lease.

### Host guard and usage alerts

- A new image is refused with **`507 host_disk_low`** when the free space on
  `ORCH_VOLUME_ROOT`'s filesystem, minus what every existing image may still
  claim (images count as fully allocated though they are sparse), minus the new
  image, would drop below `ORCH_HOST_MIN_FREE_GB` (default 10). Reopening an
  existing volume is not refused: its size is already counted.
- `GET /health` gains `volumes: {enabled, phone_data, browser_profile, root,
  host_free_gb, host_uncommitted_gb, min_free_gb}`, with no owner in it.
- `GET /volumes/<owner>` (orchestrator token) returns that owner's
  `used_bytes`, `used_pct` and `limit_bytes` per kind; closed volumes report the
  reading taken when they were closed.
- A warning is logged once when a volume crosses 80 % and once at 95 %
  (`volume usage crossed 80% token=<owner token> kind=…`); falling back under a
  level re-arms it. A sampler thread (`ORCH_VOLUME_SAMPLE_SECONDS`, default
  300) measures open volumes and reaps lapsed phone and browser leases.

### Enabling

The orchestrator must be able to run `losetup`, `cryptsetup`, `mkfs.ext4`,
`mount` and `umount`, **as root, in the host's mount namespace**. The shipped
systemd unit runs as `cloudphone` with `NoNewPrivileges`, `ProtectSystem`,
`ProtectHome` and `PrivateTmp`, and so cannot: a volume mounted in a private
namespace is invisible to dockerd, which would bind the empty directory beneath
it and let Android write `/data` unencrypted onto the host disk. The
orchestrator refuses to start with the flags on when its mount namespace is
not PID 1's (or it cannot tell) and a container runtime is in use. A narrow
privileged helper is the intended fix and is not built; until then this is for
a host where the orchestrator runs as root without those sandbox options.

1. Install `cryptsetup` (`cryptsetup-bin` is enough) and check `dm_crypt` and
   loop devices are available (`grep device-mapper /proc/misc`, `ls /dev/loop-control`).
2. Create the master key, readable by the service user only, and back it up
   offline. Losing it loses every owner's data:
   `sudo install -m 0600 /dev/null /etc/cloud-phone/volume-master.key && sudo sh -c 'head -c 64 /dev/urandom > /etc/cloud-phone/volume-master.key'`.
   The orchestrator refuses a key file that is a link, readable by group or
   others, or shorter than 32 bytes. Never print it or put it in the
   environment file.
3. Set `ORCH_VOLUME_ROOT` (default `/var/lib/cloud-phone-orchestrator/volumes`),
   `ORCH_VOLUME_MASTER_KEY_FILE`, and optionally the quota variables.
4. Turn on `ORCH_BROWSER_PROFILE=volume` first (browsers restart cleanly; old
   profiles under `ORCH_PROFILE_ROOT` are not migrated, so owners sign in
   again). Then `ORCH_PHONE_DATA=per_user`, which needs
   `ORCH_DEPLOY_MODE=redroid` (an `oci` phone keeps `/data` on its own VM; the
   orchestrator refuses to start with that combination). Existing phone
   instances are switched to the leasing owner's volume on their next lease;
   their per-instance volume is removed by `redroid-up.sh --down`.
5. Unknown flag values, a missing or loose key file, or a relative root stop
   the process at start with exit status 2.

With `ORCH_PHONE_DATA=per_user` the raw `POST /instances/<id>/lease` answers
`409 use_sessions`: phones are leased through `POST /sessions`, which mounts
the volume. Camera (Cuttlefish) leases are unchanged.

### Rolling back

1. Release every lease (or wait for expiry) so every volume is closed.
2. Phones: `DELETE /instances/<id>` every Redroid instance that ran with
   per-user volumes, then set `ORCH_PHONE_DATA=instance`. With the flag off,
   an instance that last ran on a per-user volume is refused (`409 phone not
   clean`, "delete and reprovision"), because its tenancy record no longer
   describes its per-instance `/data`.
3. Browsers: set `ORCH_BROWSER_PROFILE=dir`; owners get (or reuse) a
   directory under `ORCH_PROFILE_ROOT`.
4. The images stay under `ORCH_VOLUME_ROOT` until deleted with
   `DELETE /volumes/<owner>/<kind>` (works with the flags off). Keep the master
   key until they are gone.

### What it does not protect against

- **Anyone with root on the running host** while a volume is open: an open
  volume is a decrypted block device (`/dev/mapper/orchv-…`).
- **A privileged container.** The Redroid containers run `privileged: true`,
  which exposes the host's device nodes, including every open owner's
  decrypted `/dev/dm-*`. Per-owner keys protect volumes at rest and closed
  volumes; between open volumes on one host, isolation still rests on the
  container boundary. Dropping `privileged` (a separate experiment) matters
  more once several owners' volumes are open at once.
- The master key is one secret on the host: whoever reads it can derive every
  owner's key. It is not a per-owner secret held by the owner.

## Tests

`tests/test_isolation.py` (units) and `tests/test_isolation_gate.py` (the
two-owner gate through a live orchestrator in mock mode, a real-process
restart, an optional real-Chromium check, and a negative control that proves
the detector fires on a shared browser). Both run in `./scripts/run-tests.sh`.

Operations and procedures: `tests/test_operations_owner.py` (suite
`operations-owner`): owner B naming owner A's instance, A's lease or nothing;
an idle phone that carries A's state, with and without room in the pool; A's
own call; a lease that ended before a queued run started; who reads a run's
record; that no answer, log line or audit line of a refusal holds A's owner id,
owner token, lease, ticket, instance or address; a caller that names no
owner; and the gap above, pinned. Mock phones behind a recording stub.

Saved state: `tests/test_saved_state.py` (suite `saved-state`): the same owner
finds a marker again after a release and a new lease, another owner does not and
sees no trace of the first, `phone not clean` until a reset, the Google-account
check on new phones, the size limit, and that release, expiry, the kill switch,
a restart and deleting a phone delete no volume. Per-owner volumes against the
fake host (which keeps a file table per image), local Redroid with a recorded
`redroid-up.sh`, the OCI provider against the fake OCI client. No real phone,
image or cloud volume.

Per-owner volumes: `tests/test_user_volumes.py` (command sequences, keys,
paths, quotas, host guard, alerts and the server wiring, against a fake host
in `tests/fixtures/fake_volumes.py`), `PerUserVolumeGate` and its negative
control in `tests/test_isolation_gate.py`, and
`tests/test_user_volumes_real.py`, which runs only with
`ORCH_REAL_VOLUME_TEST=1` as root and skips each part the host cannot do (the
full LUKS open needs device-mapper).
