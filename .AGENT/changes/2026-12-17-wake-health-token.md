# A sleeping phone that requires a token wakes

- **Date:** 2026-12-17
- **What changed:** The wake's health wait now sends `ORCH_CONTROL_API_TOKEN` to the phone's `/health`, as every other call to a phone does (`orchestrator/server.py` `_hibernate_http_get`). When a waking phone refuses that token, one ERROR line says so and names the variable.
- **Why:** A Control API with `API_TOKEN` set answers a caller without the token `200 {"status": "unauthorized"}`, and it refuses to start beyond loopback without a token. The wake read `/health` with no token and waited for `ok` or `healthy`, so on a real phone every wake ended `504 oci_unhealthy` after `HIBERNATE_WAKE_TIMEOUT` while the phone was up, and OSLO told the user the phone "could not be woken". Found by running this server, a phone repo's Control API and OSLO as separate processes on one machine (osl-oc-agent `scripts/mobile_stack_local_e2e.mjs`, step C: three wake rows failed against 4a7fce8 and pass with this change).
- **Verified by:** `tests/test_hibernate.py` `WakeHealthPresentsTheControlToken` (written first, seen failing with `oci_unhealthy`); the full gate `./scripts/run-tests.sh --coverage --fail-under 80`; the OSLO stack run named above (a fake adb and a fake OCI SDK on loopback). Not verified: a real OCI host, a real phone.
- **User or operator action:** none (`ORCH_CONTROL_API_TOKEN` must already equal the phones' `API_TOKEN`)
- **Visible to users:** yes
