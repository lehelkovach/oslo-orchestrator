# Changelog

## Unreleased

- The orchestrator moves here from `redroid-cloud-phone/orchestrator/`, with
  its git history. HTTP API, `ORCH_*` variables, unit name and state paths are
  unchanged. See [docs/MIGRATION.md](docs/MIGRATION.md).
- `ORCH_PHONE_SCRIPTS_DIR` (default `../redroid-cloud-phone/scripts`) says where
  `redroid-up.sh` and `deploy-from-golden.sh` are; `ORCH_REDROID_UP_SCRIPT` and
  `ORCH_DEPLOY_SCRIPT` still override it.
- The logging module is now `orchestrator/cloudphone_logging.py`.
- Tests: local Redroid provisioning runs against a `redroid-up.sh` stub;
  `test_ingest_endpoints` and `test_tenant_isolation` (pytest-style, never run
  by the old runner) now run in the gate. Smoke tests of phone scripts stay in
  redroid-cloud-phone.

History before the move: redroid-cloud-phone's `CHANGELOG.md`.
