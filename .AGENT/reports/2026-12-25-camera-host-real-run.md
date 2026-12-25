# Camera phones on demand: first run on a real OCI tenancy

- **Date:** 2026-12-25
- **Asked by:** the owner ("orchestrator needs to be able to create an OCI instance and then have that only accessible by user … right now I need that to work")
- **Question:** With `ORCH_CAMERA_PROVIDER=oci` and an instance principal, does the orchestrator create a real Cuttlefish host, lease it to one owner, relay phone calls to it and refuse another owner?
- **Scope:** oslo-orchestrator `dev` at `3b7dd46`, on a new A1.Flex host (1 OCPU, 6 GB, Ubuntu 24.04) in the same subnet as OSLO's server; one camera host created from the saved Cuttlefish image (E5.Flex, Android 17, `aosp_cf_x86_64_only_phone`); 08:28Z to 08:38Z.
- **Method:** ran a script on the orchestrator host at first boot that sends the requests OSLO sends (`POST /sessions`, `POST /tickets`, `/relay/phone/...`) and uploads its masked output; read that output, `/admin/spend`, `/admin/alerts`, `/hosts`, the service log and the OCI instance list.
- **Verdict:** Yes, on one run. The host was created, leased, driven through the relay (install from a link, open an app, read the screen, tap a label) and a second owner was refused. Idle stop and restart, the screen stream and video from OBS were not exercised in this run.
- **Follow-up:** `docs/deploy-oci.md` now links here; the open items are at the end.

## What was run

The orchestrator host set itself up from cloud-init: clone at `3b7dd46`,
`scripts/install-orchestrator.sh --with-oci`, `/etc/cloud-phone/orchestrator.env`
with `ORCH_DEPLOY_MODE=mock`, `ORCH_CAMERA_PROVIDER=oci`,
`ORCH_CAMERA_OCI_PROVIDER_AUTH=instance_principal`, `ORCH_DEFAULT_PURPOSE=camera`,
`ORCH_TICKET_TTL_SECONDS=3600`, the image, subnet, compartment, availability
domain and one network security group; `hibernate.env` with an empty allowlist,
`HIBERNATE_IDLE_MIN=60` and `ORCH_HIBERNATE_OCI_AUTH=instance_principal`. Its
own firewall lets port 8090 in from OSLO's server only.

Camera hosts are created in a compartment of their own. The network security
group lets TCP 1935 in from anywhere and TCP 8080 in from the orchestrator's
private address only.

The policy that was enough (dynamic group matching the orchestrator instance):

```
Allow dynamic-group <group> to manage instance-family in compartment id <phones>
Allow dynamic-group <group> to use volume-family in compartment id <phones>
Allow dynamic-group <group> to use virtual-network-family in compartment id <phones>
Allow dynamic-group <group> to read instance-images in tenancy
Allow dynamic-group <group> to use subnets in tenancy
Allow dynamic-group <group> to use vnics in tenancy
Allow dynamic-group <group> to use network-security-groups in tenancy
Allow dynamic-group <group> to inspect compartments in tenancy
```

The image and the subnet are in another compartment than the hosts, which is
why the last five statements are tenancy-wide. They were not narrowed.

## What was seen

| Step | Result |
|---|---|
| Instance principal, 2 s after the service was healthy | `list_instances` in the hosts' compartment answered (0 instances) |
| `POST /sessions {purpose: "camera"}`, no host exists | `503 waking`, "Starting a new cloud phone, about 7 min"; launch requested 1 s later, tagged `oslo-role=camera-phone` and `oslo-owner` |
| Same request repeated every 10 s | `201` after 6 min 24 s, with `ingest` (server and stream key), `relay` and a ticket |
| `POST /sessions` with no purpose and `provision: false` | `200`, `created: false`, the same host |
| `POST /tickets` with no purpose | `201` |
| `GET /relay/phone/health` | `200`, `adb_connected: true`, the phone's token accepted |
| `getprop ro.product.cpu.abilist`, release | `x86_64,arm64-v8a`, Android 17 |
| `GET /relay/phone/device/screenshot/base64` | 954,917 bytes |
| `GET /sessions/<owner>/ingest?purpose=camera` | `200`, `publishing: false` (nothing was streamed) |
| `POST /relay/phone/apps/install {url, sha256}` (a 12.8 MB APK) | `200`, `new_packages` names the app, 3 s |
| The same link with a wrong `sha256` | refused, `checksum_mismatch`, nothing installed |
| `POST /relay/phone/apps/<pkg>/start`, then `GET /device/ui` | the app's first screen (a permission dialog with its two buttons) |
| Settings, `POST /device/input {type: "tap_label"}` | the tapped page was shown on the next `GET /device/ui` |
| `POST /sessions` for another owner, `provision: false` | `503 no_phone_free` |
| `/hosts`, `/admin/spend`, `/admin/alerts` | one host `running`, `in_use`; USD 0.02 of the 20.00 limit; no alerts |

The masked output of the run is kept with the session that ran it; it holds no
address, owner name, ticket or key.

## Not observed

- Idle stop after the lease ends, and start on the next request (`HIBERNATE_IDLE_MIN`).
- `WS /relay/phone/stream` (screen frames and input).
- Video from OBS reaching this host's camera. An earlier test did that on a
  host started by hand from the same image, not through the orchestrator.
- OSLO itself: every request came from a script on the orchestrator host.
- The monthly limit, the launch-rate cap and the alerts they raise.
- A second run. One run is one run.

## Open items

- **6 min 24 s to the first lease.** The same image answered healthy 89 s after
  boot when started by hand. Where the rest goes (the token hand-over in
  `phone_user_data`, the readiness check, or a fixed wait) was not looked at.
- **OCI Run Command never delivered** a command to the Ubuntu 24.04 A1
  orchestrator host in 20 minutes, although its plugin reported `RUNNING` and
  the policy allowed it. The host was replaced by one that does everything from
  cloud-init. An orchestrator host therefore has no remote hand today except SSH.
- A ticket lives 3600 s here because OSLO's relay client does not yet ask for a
  new one when its ticket expires.
