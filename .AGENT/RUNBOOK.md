# Agent Runbook

Short, stable operational notes that do not belong in `AGENTS.md`. Policy and the steps of
a job are in `AGENTS.md`; release commands are in `.AGENT/changes/README.md`; active work
belongs in an issue or pull request. Never write a secret's value here, only its name.

## Project notes

- How to run the project: `python3 orchestrator/server.py` (needs `ORCH_PHONE_SCRIPTS_DIR` pointing at a redroid-cloud-phone checkout's `scripts/` for real phones)
- How to run its tests: `./scripts/run-tests.sh --coverage --fail-under 80` (the gate); one suite with `--suite NAME`;
  `--list` names them.
- Where the running product's logs or records are: OCI A1 host `cloud-phone-orch-6c58` (production still runs the copy from redroid-cloud-phone until the owner approves the move). Read
  `GET /health`, `GET /logs?type=ORC` and `GET /phones/<id>/logs` (needs `ORCH_API_TOKEN`); `journalctl -u cloud-phone-orchestrator`.
- Accounts and secrets it needs, by name: `ORCH_API_TOKEN`, `ORCH_CONTROL_API_TOKEN` (the phones' `API_TOKEN`), OCI instance principal or API key

## Reading logs

```bash
curl -s "http://<host>:<port>/logs?type=API,ADB&n=200" -H "Authorization: Bearer $TOKEN"
sudo journalctl -u <unit> --since "15 min ago" --no-pager
LOG_LEVEL=DEBUG ...   # or CLOUD_PHONE_VERBOSE=1 for every ADB command at INFO
```

Levels and labels: `docs/logging.md`.
