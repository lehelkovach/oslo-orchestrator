# Run the orchestrator on Oracle Cloud (OCI)

How to run the orchestrator on an OCI host, let it launch phones as OCI
instances, and hibernate idle phone hosts. Building the phone hosts and their
golden images is each image repo's job:
[redroid-cloud-phone](https://github.com/lehelkovach/redroid-cloud-phone/blob/master/docs/deploy-oci.md)
and [cuttlefish-cloud-phone](https://github.com/lehelkovach/cuttlefish-cloud-phone).


## Run the orchestrator against OCI

On a host, install it as a systemd unit with persistent state:
`sudo ./scripts/install-orchestrator.sh [--with-oci] [--enable]` (system user
`cloudphone`, code and venv in `/opt/oslo-orchestrator`,
`/etc/cloud-phone/orchestrator.env` with a generated `ORCH_API_TOKEN`,
`/etc/cloud-phone/hibernate.env`, state in `/var/lib/cloud-phone-orchestrator`;
it starts only with `--enable`). For a one-off run from a machine that has the
`oci` CLI and the variables above:

```bash
export REDROID_GOLDEN_IMAGE_ID=<redroid image ocid>
export CUTTLEFISH_GOLDEN_IMAGE_ID=<cuttlefish image ocid>   # only for purpose=camera
export ORCH_API_TOKEN=<token for your agents>
export ORCH_CONTROL_API_TOKEN=<the API_TOKEN baked into the golden images>
export ORCH_PHONE_SCRIPTS_DIR=../redroid-cloud-phone/scripts   # deploy-from-golden.sh
ORCH_DEPLOY_MODE=oci python3 orchestrator/server.py
```

When a session needs a new phone, it runs
`scripts/deploy-from-golden.sh --platform <runtime> --image-id <ocid> --name <prefix>-<runtime>-<timestamp> --wait-check`,
reads `/tmp/instance-<name>.json` and uses `http://<public_ip>:8080` as that
phone's Control API. `DELETE /instances/<id>` terminates the VM with
`oci compute instance terminate` using `ORCH_OCI_PROFILE`, `ORCH_OCI_CONFIG`
and `ORCH_OCI_AUTH` (default `security_token`).

Pool limits: `ORCH_MAX_INSTANCES` (5), `ORCH_MAX_REDROID_INSTANCES` (3),
`ORCH_MAX_CUTTLEFISH_INSTANCES` (2). All state is in memory; if the
orchestrator restarts, it forgets the VMs it created, and they keep running
(and billing) until you terminate them yourself.

## Phones as OCI instances (`ORCH_PHONE_PROVIDER=oci`)

The path above shells out to `deploy-from-golden.sh` with an operator's CLI
credentials and gives every phone a public IP. The provider in
`orchestrator/providers/oci_compute.py` is the alternative for an
orchestrator that itself runs on OCI: it launches one `VM.Standard.A1.Flex`
instance per automation phone from a custom image, through the OCI Python
SDK, authenticated as the orchestrator instance (instance principal), on the
private subnet only. Default off; set `ORCH_PHONE_PROVIDER=oci` to turn it on.
It applies to automation (Redroid) phones in every `ORCH_DEPLOY_MODE`; camera
phones have their own switch ([below](#camera-phones-on-demand-orch_camera_provideroci)).

Prerequisites, all the founder's to do once (the OSLO repo's `deploy/oci/`
scripts do them step by step and are documented in its
`docs/OCI-PHONE-FLEET.md`):

1. A dynamic group matching the orchestrator instance and a policy letting it
   `manage instance-family`, `use virtual-network-family`, `use volume-family`,
   `read instance-images` and `inspect compartments` in the compartment,
   each `where request.instance.id = '<orchestrator instance OCID>'`.
2. A custom image of the configured GApps phone host:
   `oci compute image create --compartment-id <id> --instance-id <phone host id> --display-name cloud-phone-gapps-<date>`.
   The image is taken from the running boot volume; OCI documents it as
   consistent only when the instance is stopped first, so stop it for a
   clean image (the first boot from a running-instance image usually works,
   but a half-written `/data` cannot be ruled out). The phone's `API_TOKEN`
   is baked in, so `ORCH_CONTROL_API_TOKEN` must equal it.
   **Make the image from a phone with no Google account signed in.** The image
   copies `/data`, so an account on that phone would be on every phone started
   from the image, whoever leases it. The orchestrator asks each new phone
   (`GET /apps/play/status`) before its first owner gets it and refuses one
   that reports an account, or cannot answer, with `409 phone not clean`
   ([isolation.md](isolation.md#a-new-phone-must-not-bring-anybodys-google-account));
   `ORCH_IMAGE_ACCOUNT_GUARD=off` is for a host that serves one owner.
3. `pip install -r orchestrator/requirements-oci.txt` in the orchestrator's
   venv (the SDK is not in `requirements.txt`; nothing else needs it).
4. In `/etc/cloud-phone/orchestrator.env`: `ORCH_PHONE_PROVIDER=oci`,
   `ORCH_OCI_IMAGE_ID`, `ORCH_OCI_SUBNET_ID`, `ORCH_OCI_COMPARTMENT_ID`, and
   the caps if the defaults (2 phones, 4 launches an hour) are not wanted.
   `ORCH_STATE_DB` should be set, so a restart remembers which instances are
   its phones.

What happens on `POST /sessions` when no idle phone exists: both caps are
checked (no API call if either is hit, `429 oci_cap`); the launch is
recorded against the hourly budget; the instance is launched with freeform
tags `oslo-owner=<owner token>`, `oslo-role=phone`, `oslo-created=<UTC
time>`; the orchestrator waits for `RUNNING`, reads the private IP, waits for
`http://<ip>:8080/health` to answer `ok`; the session's `api_url` is that
address. If either wait gives up the instance is terminated and the refusal
says so. `DELETE /instances/<id>` terminates the instance and its boot
volume. At start-up the provider lists the compartment's `oslo-role=phone`
instances: those in the state DB are adopted, orphans older than
`ORCH_OCI_ORPHAN_TTL` (2 h) are terminated, younger ones are kept and counted
against the cap.

Saved state: an OCI phone keeps its owner's data on its own boot volume. The
owner's next lease gets the same instance (`"saved_state": "resumed"`); another
owner gets a newly launched one while the caps allow, and `409 phone not clean`
after that. Release, expiry and the kill switch terminate nothing. What removes
the data: `DELETE /instances/<id>`, and the start-up clean-up above when the
state DB does not know the phone, which is why `ORCH_STATE_DB` should be set.
There is no per-owner volume or size limit for OCI phones (block volumes are
not built), and each owner with saved state holds one instance of the cap.

Costs: an A1.Flex 2 OCPU / 12 GB phone is about USD 29 a month while it runs
(list price, us-phoenix-1, 2026-10; the boot volume adds about USD 2 for 50 GB)
and nothing once terminated. The caps bound the worst case: at the defaults
no bug can hold more than two phones or start more than four an hour.

On a developer machine without an instance principal the provider falls
back to `~/.oci/config` (`ORCH_OCI_CONFIG`, `ORCH_OCI_PROFILE`), and
`/health` says which was used under `phone_provider.auth`. The offline suite
`oci-provider` tests all of this against a fake SDK.

## Camera phones on demand (`ORCH_CAMERA_PROVIDER=oci`)

A camera phone (Cuttlefish, fed from OBS over RTMP) needs an x86 host with KVM;
an A1 host cannot run it, and an Arm shape is refused at start-up. With
`ORCH_CAMERA_PROVIDER=oci` the orchestrator creates such a host when somebody
asks for a camera phone, stops it when idle, starts it on the next request and
estimates what it costs. Code: `orchestrator/camera_hosts.py`,
`orchestrator/spend.py`, and the same `providers/oci_compute.py` and
`hibernate.py` as above. API:
[Camera phones on demand](api/orchestrator.md#camera-phones-on-demand). Tests:
suites `camera-hosts` and `spend` (fake OCI, fake phone). Run once against a
real OCI tenancy and a real phone on 2026-12-25: creating a host, the lease, the
relay and the refusal of a second owner worked; idle stop, the screen stream and
OBS video were not exercised
([report](../.AGENT/reports/2026-12-25-camera-host-real-run.md)).

### Setting it up

1. **IAM**, the owner's step: the policy of the section above for the
   orchestrator's dynamic group, in the camera hosts' compartment. The calls
   made:

   | Call | Permission |
   |---|---|
   | `LaunchInstance` | `INSTANCE_CREATE`, `INSTANCE_IMAGE_READ`, `SUBNET_ATTACH`, `VNIC_CREATE`, `VNIC_ATTACH`, and with a network security group `NETWORK_SECURITY_GROUP_UPDATE_MEMBERS` and `VNIC_ASSOCIATE_NETWORK_SECURITY_GROUP` |
   | `GetInstance`, `ListInstances` | `INSTANCE_READ`, `INSTANCE_INSPECT` |
   | `InstanceAction` (`START`, `SOFTSTOP`, `STOP`) | `INSTANCE_POWER_ACTIONS` |
   | `ListVnicAttachments`, `GetVnic` | `VNIC_ATTACHMENT_READ`, `VNIC_READ` |
   | `TerminateInstance` (a new host that never worked; `DELETE /instances/<id>`) | `INSTANCE_DELETE`, `VNIC_DELETE`, `VNIC_DETACH`, `SUBNET_DETACH` |
   | `ListAvailabilityDomains` (only with no availability domain set) | `COMPARTMENT_INSPECT` |

   In verbs: `manage instance-family`, `use virtual-network-family`,
   `use volume-family`, `read instance-images`, `inspect compartments`. The `LaunchInstance` row was
   compared with a search summary of OCI's Core Services policy reference on
   2026-12-24; the other rows are from memory. No row was checked by a real
   call. The verbs are the ones the automation provider documents.
2. **An x86 custom image** of a configured cuttlefish-cloud-phone host with the
   ingest routes (`GET /ingest`, `POST /ingest/key`) and **no** token in it: a
   new host is given `ORCH_CONTROL_API_TOKEN` through cloud-init at launch, in
   `/etc/cloud-phone/control-api.env`. It must be 16 or more characters and
   different from `ORCH_API_TOKEN`. Whoever may read instances in the
   compartment can read it there; the phone itself cannot reach the metadata
   address (the host's firewall refuses it).
3. **A public subnet**, because OBS publishes to the host's public address.
   Use a network security group (`ORCH_CAMERA_OCI_NSG_IDS`) that lets in TCP
   1935 from the people who stream and TCP 8080 (the Control API) **only from
   the orchestrator's private address**. Without one the subnet's security
   list decides. RTMP is not encrypted: the stream and its key can be read on
   the way.
4. In `/etc/cloud-phone/orchestrator.env`:

   | Variable | Default | |
   |---|---|---|
   | `ORCH_CAMERA_PROVIDER` | unset | `oci` turns this on |
   | `ORCH_CAMERA_OCI_IMAGE_ID` | required | |
   | `ORCH_CAMERA_OCI_COMPARTMENT_ID`, `_SUBNET_ID`, `_AVAILABILITY_DOMAIN`, `_PROVIDER_AUTH`, `_CONFIG`, `_PROFILE` | the shared `ORCH_OCI_…` | Where, and how to sign in |
   | `ORCH_CAMERA_OCI_NSG_IDS` | none | Comma-separated |
   | `ORCH_CAMERA_OCI_SHAPE`, `_OCPUS`, `_MEMORY_GB` | `VM.Standard.E5.Flex`, 4, 32 | |
   | `ORCH_CAMERA_OCI_MAX_INSTANCES` | 1 | Hosts that exist, stopped ones included |
   | `ORCH_CAMERA_OCI_MAX_LAUNCHES_PER_HOUR` | 2 | Creations tried, failures included |
   | `ORCH_CAMERA_OCI_RUNNING_TIMEOUT`, `_HEALTH_TIMEOUT` | 300, 900 s | Also what a start may take until the phone is healthy |
   | `ORCH_CAMERA_OCI_POLL_SECONDS`, `_PHONE_PORT`, `_NAME_PREFIX` | 5, 8080, `oslo-camera` | |
   | `ORCH_CAMERA_USD_PER_HOUR` | 0.184 | The rate of the estimate |
   | `ORCH_CAMERA_MONTH_USD` | 20 | The monthly limit of the estimate |
   | `ORCH_CAMERA_LONG_LEASE_HOURS` | 4 | |

   With `ORCH_DEFAULT_PURPOSE=camera` a caller that names no purpose gets the
   camera phone too ([Purpose and runtime](api/orchestrator.md#purpose-and-runtime)):
   OSLO's ordinary phone tools then drive the person's camera phone.

   `ORCH_STATE_DB` must be set and hibernation must not be off (`HIBERNATE=0`,
   or another `ORCH_HIBERNATE_OCI_AUTH`), or the orchestrator refuses to start.
   The camera hosts need no entry in `ORCH_HIBERNATE_ALLOWLIST`; the hard
   denylist and self-protection still apply to them. The idle window is
   `HIBERNATE_IDLE_MIN`, shared with the other hosts.

### What it does

- **Which host.** The person's live lease; then a host free for them: the one
  holding their phone state first, running before stopped; then a new one.
  A host that held one person's state is never given to another, so with the
  default cap of 1 **the camera phone serves the first person who used it**
  until the cap is raised or `DELETE /instances/<id>` removes the host.
- **Creation** runs in the background. A new instance that never becomes a
  healthy phone is terminated (nobody has used it). If that fails too it is
  kept, counted, and stopped when idle.
- **Restart.** Camera hosts carry the tag `oslo-role=camera-phone`. None is
  terminated at start-up. One the records do not know is kept, stopped when
  idle, counted against the cap and given to nobody, and an alert says so: whose
  state is on it cannot be told. Delete it in the OCI console if nobody needs it.
- **Stopped, not deleted.** The disk with the person's phone state stays and
  is billed while the host is stopped.

### The estimate

`GET /admin/spend` is an **estimate**: the time each host was seen running
times `ORCH_CAMERA_USD_PER_HOUR`, by UTC month. The default 0.184 is the list
price of 4 OCPU (4 × 0.03) and 32 GB (32 × 0.002) of E5.Flex as last known;
check it against your price list. Not included: boot volumes (also while
stopped), network traffic, taxes, free allowances. It survives restarts: time
the orchestrator was down counts if the host is found running, and at most 15
minutes of it if the host is found stopped. At the limit no host is created or
started; one in use is not cut off, so a long lease can go past it. The real
bill is in OCI's cost analysis; an OCI budget alert is a good second line.

## Hibernate idle phone hosts (`ORCH_HIBERNATE_ALLOWLIST`)

A running A1.Flex phone host bills all the time. A stopped one bills only its
boot volume (about USD 2 a month for 50 GB). The orchestrator therefore
stops the phone hosts it is told to manage after `HIBERNATE_IDLE_MIN` minutes
(default 10) with nobody on them. The next lease starts them again. The
orchestrator VM itself stays running all the time, because it is what does
the stopping and starting. Code: `orchestrator/hibernate.py`. Tests: suite
`hibernate` (fake OCI).

**Off by default.** With `ORCH_HIBERNATE_ALLOWLIST` empty, nothing happens
and no OCI call is made, unless camera phones on demand are on (above): then
the loop runs for the hosts the orchestrator created. `HIBERNATE=0` (or `ORCH_HIBERNATE=0`) turns it off
even when the allowlist is set.

### Setting it up

In `/etc/cloud-phone/hibernate.env` on the orchestrator VM (template:
`config/hibernate.env.example`, installed by `install-orchestrator.sh`; the
unit reads it after `orchestrator.env`):

```
ORCH_HIBERNATE_ALLOWLIST=cloud-phone-gapps-a1,cloud-phone-agent-6c58
ORCH_OCI_COMPARTMENT_ID=<compartment OCID>       # lets names resolve to instances
ORCH_SELF_OCID=<this orchestrator's instance OCID>
ORCH_HIBERNATE_HEALTH_URLS=cloud-phone-gapps-a1=http://<phone private ip>:8080
ORCH_HIBERNATE_DENYLIST=cloud-phone-agent-6c58   # extra names never touched (adds to the code's list)
HIBERNATE_IDLE_MIN=10
ORCH_HIBERNATE_OCI_AUTH=instance_principal       # the only accepted value
# optional: HIBERNATE_WAKE_TIMEOUT=240
```

Each allowlist entry is an instance OCID or an OCI display name. A name is
resolved through `ListInstances` in `ORCH_OCI_COMPARTMENT_ID`. Without a
compartment, a name can only match an orchestrator instance record. Only list
hosts that run nothing else: `cloud-phone-agent-6c58` is described as an
"agent worker" in OSLO's `docs/OCI-PHONE-FLEET.md`, so confirm it serves
nothing always-on before you add it.

**Hard denylist, in code, not config.** The following are never stopped or
started, even when allowlisted (`hibernate.PROTECTED_NAME_PATTERNS`):

- any display name containing `omnistream`;
- `ksg-main-eb91` (prod);
- any name starting with `cloud-phone-orch` (the orchestrator itself);
- `ORCH_SELF_OCID`, `ORCH_SELF_NAME`, and this machine's hostname;
- every entry of `ORCH_HIBERNATE_DENYLIST` (it adds; it cannot remove).

The live OCI display name is read and checked again right before every
SOFTSTOP, STOP and START.

**IAM.** Hibernation authenticates as the orchestrator's own instance and
nothing else (`ORCH_HIBERNATE_OCI_AUTH=instance_principal`, set by the unit;
no `~/.oci/config` fallback, even when the phone provider has one). The
`manage instance-family` grant from the provider policy above covers it when
the hosts are in that compartment; when hibernation is all the box does, use
the narrower policy below instead.

### Least-privilege IAM for the waker

*Documented, NOT applied.* Applying it is the owner's step (it changes the
tenancy's IAM). Placeholders in `<>`; no OCID belongs in this repo.

The OCI calls `orchestrator/hibernate.py` makes, and the permission each needs
(OCI Core Services policy reference):

| Call | Used for | Permission | Lowest verb on `instances` |
|---|---|---|---|
| `GetInstance` | read `lifecycle_state` and the live display name before every action | `INSTANCE_READ` | `read` |
| `ListInstances` | resolve an allowlist *name* in `ORCH_OCI_COMPARTMENT_ID` (not needed when the allowlist holds OCIDs) | `INSTANCE_READ` | `read` |
| `InstanceAction` (`SOFTSTOP`, `STOP`, `START`) | stop an idle host, start it on the next use | `INSTANCE_POWER_ACTIONS` | `use` |

Nothing else: no launch, terminate, image, network or volume call.

1. A dynamic group that matches only the waker (the orchestrator VM):

   ```
   Name: oslo-phone-waker
   Matching rule: ALL {instance.id = '<waker instance OCID>'}
   ```

2. A defined tag on each phone host it may stop and start (policies cannot
   condition on freeform tags): tag namespace `oslo`, key `hibernate`, value
   `yes` on `cloud-phone-gapps-a1` only. Restrict who may use the `oslo` tag
   namespace, since setting the tag grants the power action.

3. The policy, in the phones' compartment:

   ```
   Allow dynamic-group oslo-phone-waker to read instances in compartment <phones compartment> where request.permission = 'INSTANCE_READ'
   Allow dynamic-group oslo-phone-waker to use instances in compartment <phones compartment> where all {request.permission = 'INSTANCE_POWER_ACTIONS', target.resource.tag.oslo.hibernate = 'yes'}
   ```

   With OCIDs (not names) in `ORCH_HIBERNATE_ALLOWLIST`, no `ListInstances` is
   made, so the first statement can carry the tag condition too
   (`where all {request.permission = 'INSTANCE_READ', target.resource.tag.oslo.hibernate = 'yes'}`);
   a List call cannot be filtered by a target tag, so with names it cannot.

Why a tag and not the instance id: as of 2026-12-12 the Core Services policy
reference lists no `target.instance.id` variable for instances (its
instance-specific variables are `target.image.id` and
`target.boot-volume.kms-key.id`), and the general variables offer
`target.resource.tag`, `target.compartment.id` and `request.permission`, not a
target resource id. A dedicated compartment holding only the phone hosts is the
other way to scope it (then the tag condition can go). Check either with a
harmless call before relying on it: from the waker, `oci compute instance get`
on an untagged instance should be allowed (read) and `oci compute instance
action --action SOFTSTOP` on it refused (do this on a test instance, not
prod). The hard denylist in code stays the second line of defence either way.

### Behaviour

- **Idle.** A host is in use while any of these holds:
  - an orchestrator lease on it is valid;
  - a hold from `POST /hosts/<name>/wake` has not run out;
  - phone traffic (`/phones/<id>/…`) arrived within the window.

  `HIBERNATE_IDLE_MIN` minutes after the last of these, the loop (every
  `ORCH_HIBERNATE_TICK_SECONDS`, 60) checks for a lease once more and sends
  `SOFTSTOP`. If the host is not `STOPPED` after
  `ORCH_HIBERNATE_SOFTSTOP_TIMEOUT` (180 s), it sends `STOP`. If a lease
  arrives during the soft stop, the escalation is skipped and the host is
  started again once it has stopped. Nothing is ever terminated. A host seen
  for the first time, including after an orchestrator restart, gets a full
  idle window before it can be stopped.
- **Wake.** `POST /sessions`, `POST /instances/<id>/lease` and the
  `/phones/<id>/…` routes check the host's OCI `lifecycle_state`. That state
  comes from OCI, not memory, so this also works after an orchestrator
  restart. If the host is stopped or stopping, the orchestrator keeps the
  lease, starts the host in the background and answers:

  ```
  HTTP 503  Retry-After: 30
  {"success": false, "status": "waking", "code": "waking",
   "error": "Waking the cloud phone, about 2 min", "eta_seconds": 150,
   "retry_after": 30, "instance_id": "…", "host": "cloud-phone-gapps-a1"}
  ```

  The caller retries the same request, which renews the same lease, until it
  gets 2xx. The background wake does three things in order:
  1. sends `START`;
  2. waits for `RUNNING`;
  3. waits for the phone's `/health` to answer `ok`.

  All of it fits within `HIBERNATE_WAKE_TIMEOUT` (240 s). The ETA starts at
  `ORCH_HIBERNATE_WAKE_ETA` (150 s) and then follows the last real wake.
- **Capacity.** If `START` fails with "Out of host capacity", the
  orchestrator retries `ORCH_HIBERNATE_CAPACITY_RETRIES` (3) times. The
  backoff starts at `ORCH_HIBERNATE_CAPACITY_BACKOFF` (20 s) and doubles up
  to 120 s. If every retry fails, the next request gets
  `503 {"code": "oci_capacity", "error": "OCI has no free capacity to start
  the phone host … It is still stopped; try again later."}` once, and the
  request after that tries again. Other OCI errors give `oci_error`, a phone
  that never turned healthy gives `oci_unhealthy`, and neither is retried.
  A host that is running but unhealthy is still stopped by the idle loop
  later, so it does not keep billing.
- **Phones used directly.** When OSLO talks to a phone without an
  orchestrator session (`CLOUD_PHONE_API_URL`), it calls
  `POST /hosts/<name>/wake {"hold_seconds": N}` first, gets the same
  503 / 200 answers, and releases the hold with `DELETE /hosts/<name>/hold`.
  `GET /hosts` and `/health` → `hibernate` list each managed host's name,
  state, idle seconds and last error. OCIDs are never shown.

Costs while stopped: the boot volume only (about USD 2 a month for 50 GB).
The first lease after a stop waits roughly the ETA.

