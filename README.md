# oslo-orchestrator

Hands out isolated, per-owner workloads (Android phones and browsers today)
from pools, leases them to one owner at a time, and relays every call to them
behind authentication. It is the control plane OSLO uses for mobile and browser
I/O, and it runs on its own: anything that speaks HTTP can lease a phone or a
browser from it.

It does not contain the workloads themselves. Each workload type comes from its
own repository, which builds the image and the small agent that runs on it:

| Workload | Repository | What a host runs | Pool / purpose |
|---|---|---|---|
| Android phone with Google Play | [redroid-cloud-phone](https://github.com/lehelkovach/redroid-cloud-phone) | Redroid container + Control API on :8080 | `automation` (default) |
| Android phone with a live camera/mic from OBS | [cuttlefish-cloud-phone](https://github.com/lehelkovach/cuttlefish-cloud-phone) | Cuttlefish VM + RTMP ingest + Control API on :8080 | `camera` |
| Chromium browser | (built in: `ORCH_CHROME_RUNTIME=docker`) | One container per owner and slot, CDP relayed | `chrome` |

```text
  OSLO / your agent
        |  HTTP, Bearer ORCH_API_TOKEN  (or a short-lived /relay ticket)
        v
  oslo-orchestrator :8090
   pools, leases, sessions, tenancy, per-owner volumes, hibernate/wake, relay
        |                         |                          |
        v                         v                          v
  Redroid host :8080        Cuttlefish host :8080      Chromium container (CDP)
```

## What it does

- **Pools and leases.** Separate pools per purpose with their own limits; one
  phone per owner; TTLs; `POST /sessions` to get one, `DELETE` to give it back.
- **Isolation.** A phone that served one owner is not leased to another until a
  reset is recorded; its owner gets it back with their data, and the lease
  says so (`saved_state`). A new phone whose image carries a Google account is
  refused. Per-owner, size-limited, encrypted volumes for phone
  `/data` and browser profiles. Another owner's lease looks like a missing one.
- **Relay.** Calls reach a phone or browser only through the orchestrator, with
  the caller's token or a short-lived ticket, rate-limited, redacted in logs.
- **Provisioning.** `mock` (no machines), `redroid` (local containers through
  `redroid-up.sh`), `oci` (VMs from golden images through
  `deploy-from-golden.sh`), or the OCI Compute provider (`ORCH_PHONE_PROVIDER=oci`).
- **Hibernate and wake.** Stop idle phone hosts; start them on the next lease.
- **Procedures.** Multi-step runs against a leased phone (moving to OSLO; see
  the roadmap).

API reference: [docs/api/orchestrator.md](docs/api/orchestrator.md).
Isolation model: [docs/isolation.md](docs/isolation.md).

## Quickstart (mock mode, no machines)

```bash
git clone https://github.com/lehelkovach/oslo-orchestrator.git
cd oslo-orchestrator
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
./scripts/run-tests.sh                       # offline: fake phones, fake OCI

export ORCH_API_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
ORCH_DEPLOY_MODE=mock python3 orchestrator/server.py
```

```bash
curl -s -X POST http://127.0.0.1:8090/sessions \
  -H "Authorization: Bearer $ORCH_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"owner_user_id":"alice"}'
```

Mock instances point at `http://127.0.0.1:8080`. Start a real phone's Control
API there (see redroid-cloud-phone's quickstart) and the relay routes work
against it.

## Phone scripts

The `redroid` and `oci` deploy modes run two scripts from a
redroid-cloud-phone checkout: `redroid-up.sh` and `deploy-from-golden.sh`.

| Variable | Default |
|---|---|
| `ORCH_PHONE_SCRIPTS_DIR` | `../redroid-cloud-phone/scripts` (a sibling clone) |
| `ORCH_REDROID_UP_SCRIPT` | `$ORCH_PHONE_SCRIPTS_DIR/redroid-up.sh` |
| `ORCH_DEPLOY_SCRIPT` | `$ORCH_PHONE_SCRIPTS_DIR/deploy-from-golden.sh` |

`mock` mode and the OCI Compute provider need neither.

## Deploy

Install `systemd/cloud-phone-orchestrator.service` and fill
`/etc/cloud-phone/orchestrator.env` from
[config/orchestrator.env.example](config/orchestrator.env.example). It refuses
to start without `ORCH_API_TOKEN` and refuses a public bind unless told
otherwise. Moving a host that ran the orchestrator from redroid-cloud-phone:
[docs/MIGRATION.md](docs/MIGRATION.md).

## Roadmap

1. **Same API, new home** (this release). The code moved here from
   redroid-cloud-phone with its history; `/sessions` and every route behave as
   before.
2. **Select by capability, not by runtime.** Hosts report what they can do
   (`play`, `camera`, `browser`); callers ask for capabilities. A Redroid image
   that gains a camera then serves camera requests with no caller change.
3. **One provider interface** (`capacity / spawn / probe / stop`, the shape
   OSLO's `src/orchestrator/providers` already uses) for every workload: Redroid,
   Cuttlefish, browser containers, Linux desktops, Windows VMs.
4. **Thin relay.** Phone-specific routes (`/phones/*/input`, `ui`, `screenshot`,
   `appium`, `vnc`) become plain relays to the host's own agent; `/procedures`
   moves to OSLO, which owns procedures.

## License

MIT. See [LICENSE](LICENSE).
