# Agent conventions from agent-repo-boilerplate

- **Date:** 2026-12-17
- **What changed:** AGENTS.md now follows agent-repo-boilerplate 2.1 (authority, definition of done, logs, outcome check, handoff) with this repository's commands, layout and rules kept; `.AGENT/` holds the runbook, change notes, handoffs and reports.
- **Why:** The owner's standard for every repository, so people and agents find the same rules in the same place.
- **Verified by:** `python3 .AGENT/scripts/check.py` (PASS); `./scripts/run-tests.sh --coverage --fail-under 80`. No code changed.
- **User or operator action:** none
- **Visible to users:** no
