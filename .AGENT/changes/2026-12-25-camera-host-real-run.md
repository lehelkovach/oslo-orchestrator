# Camera phones on demand were run once on a real tenancy

- **Date:** 2026-12-25
- **What changed:** documents only. `docs/deploy-oci.md` no longer says camera phones on demand were never tried for real; `.AGENT/reports/2026-12-25-camera-host-real-run.md` records the one run, the policy that was enough, and what was not exercised. `AGENTS.md` names the host that serves camera phones.
- **Why:** the owner asked for OSLO to run a Cuttlefish phone for his account through the orchestrator; the first real run is evidence the deploy guide should point at.
- **Verified by:** the run in the report (a script on the orchestrator host sending OSLO's requests). Not verified: idle stop and restart, the screen stream, OBS video through this host, OSLO itself.
- **User or operator action:** none
- **Visible to users:** no
