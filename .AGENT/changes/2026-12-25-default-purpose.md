# A default purpose for requests that name none

- **Date:** 2026-12-25
- **What changed:** `ORCH_DEFAULT_PURPOSE` (`automation` when unset, or `camera`) says what a request without a `purpose` means. With `camera`, `POST /sessions`, `GET` and `DELETE /sessions/<owner>`, `POST /tickets` and the kill switch mean the person's camera phone when the caller names nothing, and no ordinary phone is made beside it. `GET /health` reports the default in force (`default_purpose`, `default_runtime`); a value that is neither purpose stops the orchestrator at start-up.
- **Why:** the owner, 2026-12-25: OSLO should run a Cuttlefish phone for his account and drive it (open apps, install an app from a link, press a button). OSLO's ordinary phone tools name no purpose, so on an orchestrator that only has camera phones they were given a mock phone beside the real one.
- **Verified by:** `tests/test_runtime_pool.py` (`DefaultPurposeTests`, `CameraByDefaultTests`) and `tests/test_camera_hosts.py` (`CameraByDefaultTests`: the same lease and stream key as `purpose: "camera"`, the phone not told a new key, a ticket for that lease, read and release, no ordinary instance, no new host when the caller does not ask for one), against the fake cloud and fake phone. Not verified: a real OSLO driving a real phone through it.
- **User or operator action:** none unless wanted: set `ORCH_DEFAULT_PURPOSE=camera` in `/etc/cloud-phone/orchestrator.env` on an orchestrator that only serves camera phones, and restart it.
- **Visible to users:** no
