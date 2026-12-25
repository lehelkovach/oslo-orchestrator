# Agent Instructions for oslo-orchestrator

<!-- Length budget: 1000 words, enforced by .AGENT/scripts/check.py. Keep this line. -->

Control plane for cloud phones: Redroid and Cuttlefish pools, per-user leases and isolation, request routing, volumes, hibernate, OCI provisioning. OSLO calls it (`CLOUD_PHONE_ORCH_URL`). The phones are redroid-cloud-phone and cuttlefish-cloud-phone. People: [README.md](README.md). Commands and logs:
[.AGENT/RUNBOOK.md](.AGENT/RUNBOOK.md). Product direction:
OSLO's `CLAUDE.md` (osl-oc-agent).

## Commands

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
./scripts/run-tests.sh --coverage --fail-under 80   # the gate
./scripts/run-tests.sh --suite isolation    # one suite (--list)
python3 orchestrator/server.py              # needs ORCH_API_TOKEN
```

Actions CI is manual-only; merges need the local gate.

## Layout

| Path | What |
|---|---|
| `orchestrator/server.py` | Flask: pools, sessions, leases, relay, procedures |
| `orchestrator/{browser_pool,user_volumes,hibernate,camera_hosts,spend,relay,proxy_relay,state_store,runtimes,rules,procedures}.py` | One concern each |
| `orchestrator/providers/` | Provisioners (OCI Compute) |
| `orchestrator/cloudphone_logging.py` | Labelled, redacting logs (`/logs`) |
| `tests/fixtures/` | Fake phones and volumes, a `redroid-up.sh` stub; `phone/`: copies of phone-side modules |
| `docs/api/orchestrator.md` | API reference; update with any route change |

## Start of every job

- Read this file, any more specific `AGENTS.md` below it, the task, and any handoff or
  report that concerns it. Resume from these files, not from memory.
- Check the branch and working tree. Preserve work that is not yours.
- Branches: work on a task branch, merge into `dev`, release `dev` into `main`.

## Authority

May do without asking:

- create branches, commit, push task branches, and open pull requests into `dev`;
- merge into `dev`, and from `dev` into `main`, when the gate below is green on the
  exact commit (the owner's standing order, 2026-12-02);
- run the offline suites and read-only live checks (`/health`, `/logs`).

Always needs the owner's own words (quoted, never inferred from an ambiguous reply):

- sending, posting or publishing anything in the owner's or the organization's name;
- spending money: purchases, paid services, new cloud resources;
- deleting data or rewriting shared history (removing your own finished handoff is not
  deleting data; see Handoff); deleting branches;
- changing production, its configuration, secrets or access;
- creating, resizing, stopping or terminating OCI instances, and IAM or network changes;
- pointing OSLO production (`CLOUD_PHONE_ORCH_URL`) at a different orchestrator;
- releasing or wiping a user's volume.

If unsure, treat an action as the second kind. Record a standing permission here with
its date.

- 2026-12-24: "Oslo can requisition a container in a OCI to host, through the
  orchestrator, a cuttlefish cloud phone, and ... the orchestrator will manage, what's
  idle, being used". Only this: the orchestrator creates, starts and stops its own camera
  hosts, within its caps.

## Definition of done

1. A failing test first, then the change, then that test passing.
2. The gate is green on the exact commit being merged. When other branches are open,
   combine them first on an integration branch
   (not the main branch) and run it there too.
3. The claim in the pull request is what the tests show and nothing more. Say what was
   not verified (live rungs need a host).
4. A measurement is reported with its size and method, never rounded up.

## Logs

- Every new code path logs: Python through `cloudphone_logging` (`configure(name, log_type=LABEL)`),
  shell through `scripts/lib/log.sh` (`log_info`, `log_error`, ...), with a label from
  `docs/logging.md`. Errors log at ERROR with what failed and the next step; routine
  steps at INFO; per-call detail at DEBUG.
- Read logs at runtime, not only in tests: `GET /logs?type=LABEL,LABEL&n=200` on the
  running service, then the systemd journal. Android's own logs stay in `adb logcat`;
  do not re-log them.
- Never log a token, key, stream key or personal data; name a secret only by its
  variable.

## Rules for this repository

- Test first. Every suite is offline; keep it that way (fakes, stubs, no Docker,
  no cloud).
- The HTTP API is a contract OSLO depends on (`src/orchestrator/providers/redroid.mjs`,
  `src/openclaw_tools/mobileio.mjs`). No incompatible change without a
  migration note and the OSLO change in the same release train.
- Isolation fails closed: tokens and tickets never appear in logs, errors or
  responses.
- Phone images and their install scripts live in the phone repositories; this
  repository calls them through `ORCH_PHONE_SCRIPTS_DIR` and the Control API.
  Never copy a phone script in here.
- A user's private phone, volume or log is indistinguishable from a missing one
  to every other user; every new route gets an isolation test.

## Evidence and honesty

- Write each audit, diagnosis, measurement or review to
  `.AGENT/reports/YYYY-MM-DD-<slug>.md` and add it to the index in
  `.AGENT/reports/README.md` in the same change.
- Illustrative numbers are labelled so; a target is not a result.
- Keep observed facts, inferences and what someone said apart; say which one a
  conclusion rests on.

## Outcome check

- Where it runs: OCI A1 hosts `cloud-phone-orch-6c58` (old redroid-cloud-phone copy, until the owner approves the move) and `oslo-orchestrator-2` (camera phones)
- What to read there: `GET /health`, `GET /logs?type=ORC` and `GET /phones/<id>/logs` (needs `ORCH_API_TOKEN`); `journalctl -u cloud-phone-orchestrator`
- How often: after every deploy, and daily while a pilot uses phones

A user-facing change is done when its effect is seen there, or its note says it was not
checked.

## Handoff

- Add one change note when the change works: copy `.AGENT/changes/CHANGE-TEMPLATE.md` to
  `.AGENT/changes/YYYY-MM-DD-<slug>.md`. Release steps are in `.AGENT/changes/README.md`.
- The task record is the issue or pull request; without a tracker, it is the branch and
  its change note.
- Unfinished work goes in a handoff: copy `.AGENT/handoffs/HANDOFF-TEMPLATE.md` to
  `.AGENT/handoffs/<task>.md`, commit it on the task's branch, and name that branch
  in the issue or your message to the next person. Find open work with
  `python3 .AGENT/scripts/check.py --handoffs`.
- Once the change note records the result, remove the handoff in a commit on its branch.
- A session ends with its work committed and pushed. A branch may end with failing tests
  only if a handoff names the failing test.
- Before finishing, run `python3 .AGENT/scripts/check.py`.

## Safety

Never print or commit secrets or personal data; name a secret only by its variable.
