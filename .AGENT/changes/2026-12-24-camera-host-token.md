# A new camera host gets its Control API token at launch

- **Date:** 2026-12-24
- **What changed:** launching a camera host passes `ORCH_CONTROL_API_TOKEN` in cloud-init user data, written to `/etc/cloud-phone/control-api.env` (0600). With `ORCH_CAMERA_PROVIDER=oci` the orchestrator refuses to start when that token is missing, malformed or the same as `ORCH_API_TOKEN`. Automation hosts are launched as before.
- **Why:** the token had to be baked into the machine image, where every copy of the image carries it and a new token means a new image.
- **Verified by:** `tests/test_camera_hosts.py` (fake OCI SDK). Not verified: a real launch by the orchestrator.
- **User or operator action:** set `ORCH_CONTROL_API_TOKEN` to its own value before turning camera hosts on.
- **Visible to users:** no
