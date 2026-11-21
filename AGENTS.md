# AGENTS.md — oslo-orchestrator

How to work here. The product direction is OSLO's (`osl-oc-agent/CLAUDE.md`);
this repo is its control plane for leased workloads.

## Commands

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
./scripts/run-tests.sh                      # the gate: all offline suites
./scripts/run-tests.sh --coverage --fail-under 60
./scripts/run-tests.sh --suite isolation    # one suite (names: --list)
python3 orchestrator/server.py              # needs ORCH_API_TOKEN
```

GitHub Actions is manual-only (the budget is spent); the local gate above is
what a merge needs.

## Layout

| Path | What |
|---|---|
| `orchestrator/server.py` | Flask app: pools, sessions, leases, relay, procedures |
| `orchestrator/{browser_pool,user_volumes,hibernate,relay,proxy_relay,state_store,runtimes,rules,procedures}.py` | One concern each |
| `orchestrator/providers/` | Alternative provisioners (OCI Compute) |
| `orchestrator/cloudphone_logging.py` | Labelled, redacting logs (`/logs`) |
| `tests/fixtures/` | Fake phones (`fake_control.py`, `fake_phone.py`), fake volumes, a `redroid-up.sh` stub; `phone/` holds test-only copies of phone-side modules |
| `docs/api/orchestrator.md` | API reference — update with any route change |

## Rules

- Test first. Every suite is offline; keep it that way (fakes, stubs, no Docker,
  no cloud).
- The HTTP API is a contract OSLO depends on (`src/orchestrator/providers/redroid.mjs`,
  `src/openclaw_tools/mobileio.mjs`). No incompatible change without a
  migration note and the OSLO change in the same release train.
- Isolation fails closed: another owner's lease is indistinguishable from a
  missing one. Tokens and tickets never appear in logs, errors or responses.
- Workload images and on-host agents belong in their own repos
  (redroid-cloud-phone, cuttlefish-cloud-phone). This repo only leases and relays.
- Creating cloud resources, changing prod config and deleting state need the
  Captain's explicit words.
