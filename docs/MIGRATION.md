# Moving the orchestrator out of redroid-cloud-phone

Until this repository existed, the orchestrator lived in
`redroid-cloud-phone/orchestrator/`. It moved here with its git history. The
HTTP API is unchanged, so callers (OSLO's `LiveMobileEnv` and
`RedroidProvider`, scripts) need no change.

## What changed

| Before (redroid-cloud-phone) | Now (oslo-orchestrator) |
|---|---|
| `api/cloudphone_logging.py` | `orchestrator/cloudphone_logging.py` (the orchestrator's own copy) |
| Phone scripts found next to the orchestrator | Found through `ORCH_PHONE_SCRIPTS_DIR` (default `../redroid-cloud-phone/scripts`) |
| `./cloud-phone orchestrator-run` | `python3 orchestrator/server.py` |
| `./cloud-phone test` | `./scripts/run-tests.sh` |
| Unit `WorkingDirectory=/opt/redroid-cloud-phone` | `/opt/oslo-orchestrator` |

Unchanged on purpose: the unit name `cloud-phone-orchestrator`, the state
directory `/var/lib/cloud-phone-orchestrator`, the env file
`/etc/cloud-phone/orchestrator.env`, every `ORCH_*` variable, port 8090.

## Moving a running host

Run on the orchestrator host. Nothing here deletes data; the state DB stays
where it is.

```bash
# 1. New checkout and venv next to the old one
sudo git clone https://github.com/lehelkovach/oslo-orchestrator.git /opt/oslo-orchestrator
sudo python3 -m venv /opt/oslo-orchestrator/venv
sudo /opt/oslo-orchestrator/venv/bin/pip install -r /opt/oslo-orchestrator/orchestrator/requirements.txt
# OCI Compute provider only:
#   sudo /opt/oslo-orchestrator/venv/bin/pip install -r /opt/oslo-orchestrator/orchestrator/requirements-oci.txt

# 2. Point at the phone scripts if this host uses redroid or oci deploy mode
#    (the unit already sets ORCH_PHONE_SCRIPTS_DIR=/opt/redroid-cloud-phone/scripts)

# 3. Swap the unit, restart, check
sudo install -m 0644 /opt/oslo-orchestrator/systemd/cloud-phone-orchestrator.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl restart cloud-phone-orchestrator
curl -s http://127.0.0.1:8090/health
```

Roll back by reinstalling the old unit from `/opt/redroid-cloud-phone/systemd/`
and restarting: the state DB and env file are shared, so either checkout can
run against them.

Follow-ups in OSLO: `.github/workflows/phone-lab-ops.yml` looks for the code in
`/opt/redroid-cloud-phone` and `/opt/cloud-phone-orchestrator`; add
`/opt/oslo-orchestrator`.
