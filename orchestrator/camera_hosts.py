"""Camera phones on demand: which host a person gets, making one when there is none, and its stream key.

On with `ORCH_CAMERA_PROVIDER=oci`. A camera phone (Cuttlefish, fed by OBS over
RTMP) runs on an x86 cloud host that costs money while it runs, so:

- **Order.** The person's own live lease (server.py renews it), then the host
  that holds their state, then an idle running host, then a stopped one (the
  Hibernator starts it), then a new one within the caps.
- **New hosts are made in the background.** The request answers `waking` at
  once and a retry finds the host. One creation per person at a time, and
  creations count against the host cap, so concurrent requests cannot make two.
- **Hosts are stopped when idle, never terminated** by anything here. The two
  exceptions are not idle hosts: a new instance that never became a working
  phone (the provider's rule 3; nobody has used it) and `DELETE /instances/<id>`.
  A host found at boot that the records do not know is kept, stopped, counted
  against the cap and handed to nobody: whose state is on it is unknown.
- **A stream key per lease.** Set on the phone before the session is answered,
  replaced by none when the lease ends. If it cannot be set there is no session.
- **What a person is told** never names the cloud, a host, a cost or a cap. The
  reasons go to the alerts (spend.py) and the log.

Everything outside (provider, hibernator, phone calls, records, clock, thread
spawner) is injected, so the tests run without network or credentials.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time

try:
    from orchestrator import hibernate as hib
    from orchestrator.providers import oci_compute as ocp
    from orchestrator.spend import SpendConfigError, config_from_env as spend_config
    from orchestrator.spend import month_of
except ImportError:  # run as `python3 orchestrator/server.py`
    import hibernate as hib  # type: ignore
    from providers import oci_compute as ocp  # type: ignore
    from spend import SpendConfigError, config_from_env as spend_config  # type: ignore
    from spend import month_of  # type: ignore

logger = logging.getLogger("orchestrator.camera")

PROVIDER = "oci-camera"  # `provider` on the instance records made here
NO_PHONE = "No cloud phone is free right now. Try again later."
START_FAILED = "The cloud phone could not be started. Try again in a few minutes."
CREATE_ETA = 420
RESERVED_SECONDS = 900


class NotReady(RuntimeError):
    """No session now. `res` is the answer: `waking`, or `unavailable` with a sentence a person may read."""

    def __init__(self, res):
        super().__init__(res["message"])
        self.res = res


def no_phone():
    return {"status": "unavailable", "code": "no_phone_free", "http_status": 503, "message": NO_PHONE}


def start_failed():
    return {"status": "unavailable", "code": "start_failed", "http_status": 503, "message": START_FAILED}


def config_refusal(name, state_db, env=None):
    """Why ORCH_CAMERA_PROVIDER cannot be served as configured, or None."""
    env = os.environ if env is None else env
    name = (name or "").strip().lower()
    if not name:
        return None
    if name != "oci":
        return f"ORCH_CAMERA_PROVIDER must be unset or 'oci' (got {name!r})"
    try:
        config = ocp.camera_config_from_env(env)
        why = ocp.validate(config)
        spend_config(env)
    except (ocp.ProviderError, SpendConfigError) as exc:
        return str(exc)
    if why:
        return why
    token = config["control_token"].reveal()
    if not ocp.token_ok(token):
        return ("ORCH_CAMERA_PROVIDER=oci needs ORCH_CONTROL_API_TOKEN, 16 or more letters, digits or ._~+/=-: "
                "a new camera host is given it as its Control API token")
    if token == (env.get("ORCH_API_TOKEN") or "").strip():
        return ("ORCH_CONTROL_API_TOKEN must be different from ORCH_API_TOKEN: camera hosts are given the first, "
                "and the second opens this orchestrator")
    if not state_db or state_db == ":memory:":
        return ("ORCH_CAMERA_PROVIDER=oci needs ORCH_STATE_DB: without it a restart forgets whose state is on "
                "which camera host and what the month has cost")
    hibernation = hib.config_from_env(env)
    if not hibernation["enabled"] or hibernation["oci_auth"] != hib.OCI_AUTH:
        return ("ORCH_CAMERA_PROVIDER=oci needs hibernation on (HIBERNATE not 0, ORCH_HIBERNATE_OCI_AUTH="
                f"{hib.OCI_AUTH}): it is what stops an idle camera host")
    if hib.is_protected(config["name_prefix"], config=hibernation):
        return ("ORCH_CAMERA_OCI_NAME_PREFIX matches a name that is never stopped or started; "
                "a camera host with it would run all month")
    return None


def derive_key(secret, nonce):
    """The lease's stream key. Derived, so the state store never holds a key that works."""
    return hmac.new(secret.encode(), f"camera-ingest:{nonce}".encode(), hashlib.sha256).hexdigest()[:40]


def _digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _default_spawn(fn, name):
    threading.Thread(target=fn, name=name, daemon=True).start()


class CameraHosts:
    def __init__(self, *, provider, hibernator, meter, alerts, records, add_record, save_record, drop_record,
                 leased, leasable, holds_state, full, control_post, persist, key_secret,
                 clock=time.time, spawn=None):
        self._provider = provider            # () -> OciComputeProvider
        self._hibernator = hibernator        # () -> Hibernator
        self.meter = meter
        self.alerts = alerts
        self._records = records              # () -> every instance record
        self._add_record = add_record        # (launch record, **extra) -> instance record
        self._save_record = save_record      # (instance record)
        self._drop_record = drop_record      # (instance record): it no longer exists
        self._leased = leased                # (instance id) -> bool
        self._leasable = leasable            # (instance id, owner) -> bool: the tenancy guard
        self._holds_state = holds_state      # (instance id, owner) -> bool
        self._full = full                    # () -> bool: the orchestrator's own instance limit
        self._control_post = control_post    # (instance record, path, payload) -> dict
        self._persist = persist
        self._key_secret = key_secret        # () -> str
        self._clock = clock
        self._spawn = spawn or _default_spawn
        #: Held while a host is chosen and leased, so two requests cannot take or make the same one.
        self.lock = threading.RLock()
        self._creating = {}    # owner -> {"name", "started", "ocid"}
        self._failed = set()   # owners whose creation failed and who have not been told
        self._reserved = {}    # instance id -> (owner, until): a new host is for who asked for it
        self._pending = {}     # host name -> row: creations this or an earlier process began
        self._keys = {}        # instance id -> {"lease_id", "nonce", "digest", "set", "set_at"} | {"clear": True}
        self._key_locks = {}
        self._reconciled = False
        self._last_create_seconds = None

    def load(self, rows):
        """Refill from the state store's "camera" namespace."""
        with self.lock:
            rows = rows or {}
            self._keys = {k[4:]: v for k, v in rows.items() if k.startswith("key:")}
            self._pending = {k[9:]: v for k, v in rows.items() if k.startswith("creating:")}
            self._creating.clear()
            self._failed.clear()
            self._reserved.clear()
            self._reconciled = False

    @staticmethod
    def is_mine(inst):
        return bool(inst) and inst.get("provider") == PROVIDER

    def _mine(self):
        return [r for r in self._records() if self.is_mine(r)]

    # ------------------------------------------------------------- choosing
    def _reserved_for_other(self, instance_id, owner):
        holder, until = self._reserved.get(instance_id, (owner, 0))
        return holder != owner and self._clock() < until

    def pick(self, owner, provision=True):
        """A host `owner` may lease now, or NotReady. Call with `lock` held and take the lease before letting go."""
        now = self._clock()
        with self.lock:
            free = [r for r in self._mine()
                    if r.get("api_url") and not r.get("quarantined") and not self._leased(r["id"])
                    and not self._reserved_for_other(r["id"], owner)
                    and self._leasable(r["id"], owner)]
            if owner in self._failed:
                self._failed.discard(owner)  # said once; the next request tries again
                raise NotReady(start_failed())
            hibernator = self._hibernator()
            free.sort(key=lambda r: (not self._holds_state(r["id"], owner), hibernator.is_asleep(r)))
            if free:
                self._reserved.pop(free[0]["id"], None)
                return free[0]
            if owner in self._creating:
                raise NotReady(self._creating_body(self._creating[owner]))
            if not provision:
                raise NotReady(no_phone())
            self._create(owner)
            raise NotReady(self._creating_body(self._creating.get(owner) or {"started": now}))

    # ------------------------------------------------------------- creating
    def _creating_body(self, creation):
        est = self._last_create_seconds or CREATE_ETA
        eta = int(max(10, creation["started"] + est - self._clock()))
        return {"status": "waking", "code": "waking", "http_status": 503, "eta_seconds": eta,
                "retry_after": int(min(30, max(5, eta // 4))),
                "message": f"Starting a new cloud phone, about {max(1, round(eta / 60))} min"}

    def _day(self):
        return int(self._clock() // 86400)

    def _create(self, owner):
        """Start a creation in the background, or raise NotReady when a cap says no."""
        if self.meter.capped():
            self.meter.check()
            raise NotReady(no_phone())
        try:
            caps = self._provider().caps()
        except ocp.ProviderError as exc:
            self._launch_alert(exc.code)
            raise NotReady(start_failed()) from exc
        most = caps["max_instances"]
        have = max(len(self._mine()), caps["live"]) + sum(1 for c in self._creating.values() if not c.get("ocid"))
        if self._full():
            self.alerts.add("hosts_cap", "A camera phone was asked for and not created: the orchestrator's own limit "
                            "on phones of every kind is reached (ORCH_MAX_INSTANCES).",
                            key=f"all_cap:{self._day()}")
            raise NotReady(no_phone())
        if have >= most:
            self.alerts.add("hosts_cap", f"A camera phone was asked for and none was free: {have} of {most} camera "
                            "hosts exist, each in use or holding another person's phone state. Raise "
                            "ORCH_CAMERA_OCI_MAX_INSTANCES or delete a host nobody needs.",
                            key=f"hosts_cap:{most}:{self._day()}")
            raise NotReady(no_phone())
        if caps["launches_last_hour"] >= caps["max_launches_per_hour"]:
            self.alerts.add("hosts_cap", "A camera phone was asked for and not created: "
                            f"{caps['launches_last_hour']} of {caps['max_launches_per_hour']} creations an hour are "
                            "used (ORCH_CAMERA_OCI_MAX_LAUNCHES_PER_HOUR).",
                            key=f"launch_cap:{int(self._clock() // 3600)}")
            raise NotReady(no_phone())
        # The name says nothing about the person: it is in alerts and in the cloud console.
        name = f"{self._provider().config['name_prefix']}-{secrets.token_hex(3)}"
        creation = {"name": name, "started": self._clock(), "ocid": None}
        self._creating[owner] = creation
        self._pending[name] = {"at": creation["started"]}
        self._persist("camera", f"creating:{name}", self._pending[name])
        logger.info("camera: creating host %s (%d of %d exist)", name, have, most)
        self._spawn(lambda: self._run_create(owner, creation), f"camera-create-{name}")

    def _run_create(self, owner, creation):
        name = creation["name"]
        accepted = {}

        def on_accepted(record):
            accepted["record"] = record
            creation["ocid"] = record["instance_ocid"]
            self.meter.running(record["instance_ocid"], name)  # it costs money from here

        try:
            if not self._reconciled and not self.reconcile():
                raise ocp.ProviderError("oci_unreadable", "the existing camera hosts could not be listed", 502)
            record = self._provider().launch(owner, name=name, on_accepted=on_accepted)
        except Exception as exc:  # noqa: BLE001 - every failure is reported the same way
            self._create_failed(owner, creation, accepted.get("record"), exc)
            return
        with self.lock:
            inst = self._add_record(record)
            self._reserved[inst["id"]] = (owner, self._clock() + RESERVED_SECONDS)
            self._last_create_seconds = self._clock() - creation["started"]
            self._creating.pop(owner, None)
            self._forget_pending(name)
        self.meter.check()
        logger.info("camera: host %s ready after %.0fs", name, self._last_create_seconds)

    def _forget_pending(self, name):
        if self._pending.pop(name, None) is not None:
            self._persist("camera", f"creating:{name}", None)

    def _create_failed(self, owner, creation, record, exc):
        extra = getattr(exc, "extra", None) or {}
        reason = extra.get("service_code") or getattr(exc, "code", None) or type(exc).__name__
        if hib._is_capacity(exc):
            reason = "the cloud has no free capacity for this machine type"
        logger.error("camera: creating host %s failed: %s", creation["name"], exc)
        left = ""
        with self.lock:
            if record is not None and extra.get("terminated"):
                self.meter.stopped(record["instance_ocid"], gone=True)
                self._forget_pending(creation["name"])
            elif record is not None:
                # It exists and costs money. Looked after like any other host: stopped when idle,
                # and started again for the next request. Nobody has used it.
                self._add_record(record, unproven=True)
                self._forget_pending(creation["name"])
                left = " The unfinished host still exists; it will be stopped when idle."
            elif isinstance(exc, ocp.ProviderError):
                self._forget_pending(creation["name"])
            else:
                # No answer to the launch call: the cloud may have made it. Look before the next one.
                self._reconciled = False
            self._creating.pop(owner, None)
            self._failed.add(owner)
        self._launch_alert(reason, left)

    def _launch_alert(self, reason, more=""):
        self.alerts.add("launch_failed", f"A new camera phone could not be created ({reason}).{more}",
                        severity="error")

    # ------------------------------------------------------------ reconcile
    def _addressed(self, ocid):
        """The launch-record fields that come from the host's addresses."""
        found = self._provider().addresses(ocid)
        port = self._provider().config["api_port"]
        return {"private_ip": found["private_ip"], "public_ip": found["public_ip"],
                "api_url": f"http://{found['private_ip']}:{port}" if found["private_ip"] else ""}

    def reconcile(self):
        """Compare the records with what exists in the cloud. Terminates nothing. True when it could look."""
        with self.lock:
            known = [r["instance_ocid"] for r in self._mine() if r.get("instance_ocid")]
        try:
            result = self._provider().reconcile(known)
        except Exception as exc:  # noqa: BLE001 - tried again on the next tick
            logger.error("camera: listing the camera hosts failed: %s", exc)
            return False
        for ocid in result["kept"]:
            item = self._provider().live(ocid) or {}
            name = item.get("name")
            try:
                where = self._addressed(ocid)
            except Exception as exc:  # noqa: BLE001 - filled in by a later tick
                logger.warning("camera: no address for host %s yet: %s", name, exc)
                where = {"api_url": ""}
            with self.lock:
                if any(c["name"] == name for c in self._creating.values()) or \
                        any(r.get("instance_ocid") == ocid for r in self._mine()):
                    continue
                # A creation this orchestrator began and did not see the end of was never leased.
                clean = name in self._pending
                self._add_record({"instance_ocid": ocid, "name": name, **where},
                                 **({"unproven": True} if clean else {"quarantined": True}))
                self._forget_pending(name)
            if not clean:
                logger.error("camera: host %s is not in the records; kept, handed to nobody", name)
                self.alerts.add("hosts_cap", f"A camera host this orchestrator has no record of was found ({name}). "
                                "It counts against the host limit, is stopped when idle and is handed to nobody, "
                                "because whose phone state is on it is not known. Delete it if nobody needs it.",
                                key=f"unknown_host:{ocid}")
        with self.lock:
            active = {c["name"] for c in self._creating.values()}
            for name in [n for n in self._pending if n not in active]:
                self._forget_pending(name)
            self._reconciled = True
        logger.info("camera: reconcile known=%d other=%d terminated=0", len(result["adopted"]), len(result["kept"]))
        return True

    # ----------------------------------------------------------- stream key
    def _key_lock(self, instance_id):
        with self.lock:
            return self._key_locks.setdefault(instance_id, threading.Lock())

    def _put_key(self, instance_id, row):
        if row is None:
            self._keys.pop(instance_id, None)
        else:
            self._keys[instance_id] = row
        self._persist("camera", f"key:{instance_id}", row)

    def current_key(self, inst, lease_id):
        """The key this lease was given, or None when it has none (yet)."""
        row = self._keys.get(inst["id"]) or {}
        if not row.get("set") or not lease_id or row.get("lease_id") != lease_id:
            return None
        key = derive_key(self._key_secret(), row["nonce"])
        # A changed ORCH_API_TOKEN derives another key than the phone accepts.
        return key if hmac.compare_digest(_digest(key), row["digest"]) else None

    def _tell_phone(self, inst, key):
        body = self._control_post(inst, "/ingest/key", {"stream_key": key})
        if not isinstance(body, dict) or body.get("success") is not True:
            raise RuntimeError("the phone did not confirm the stream key")

    def ensure_key(self, inst, lease_id, still_leased):
        """The lease's stream key, set on the phone first if it is not. NotReady when it cannot be set."""
        with self._key_lock(inst["id"]):
            key = self.current_key(inst, lease_id)
            if key:
                return key
            nonce = secrets.token_hex(16)
            key = derive_key(self._key_secret(), nonce)
            row = {"lease_id": lease_id, "nonce": nonce, "digest": _digest(key), "set": False}
            try:
                self._refresh_public_ip(inst)
                if not still_leased():
                    raise RuntimeError("the lease ended")
                self._put_key(inst["id"], row)
                self._tell_phone(inst, key)
                if not still_leased():
                    raise RuntimeError("the lease ended while the stream key was being set")
            except Exception as exc:  # noqa: BLE001 - no key, no session
                logger.error("camera: no stream key on host %s, so no session (%s). Check the phone's Control API "
                             "(POST /ingest/key) and ORCH_CONTROL_API_TOKEN", inst.get("name"), type(exc).__name__)
                self._put_key(inst["id"], {"clear": True})  # the phone may have taken it
                self._hibernator().recheck(inst.get("instance_ocid"))
                self.alerts.add("launch_failed", f"Camera host {inst.get('name')} runs but its stream key could not "
                                f"be set ({type(exc).__name__}), so nobody was given the phone.", severity="error",
                                key=f"key_failed:{inst['id']}:{int(self._clock() // 3600)}")
                raise NotReady(start_failed()) from exc
            self._put_key(inst["id"], {**row, "set": True, "set_at": self._clock()})
            logger.info("camera: stream key set on host %s", inst.get("name"))
            return key

    def _refresh_public_ip(self, inst):
        """The address OBS is told is read again for each lease: a stop and start may have changed it."""
        try:
            ip = self._provider().addresses(inst["instance_ocid"])["public_ip"]
        except Exception as exc:  # noqa: BLE001 - the recorded one is the best there is
            logger.warning("camera: could not read the public address of %s (%s); using the recorded one",
                           inst.get("name"), type(exc).__name__)
            ip = inst.get("public_ip")
        if not ip:
            raise RuntimeError("the host has no public address")
        if ip != inst.get("public_ip"):
            inst["public_ip"] = ip
            self._save_record(inst)

    def end_key(self, inst, lease_id):
        """The lease ended: the phone accepts no key until the next one. Retried by the tick if the phone is away."""
        with self._key_lock(inst["id"]):
            row = self._keys.get(inst["id"])
            if row is None or row.get("clear") or row.get("lease_id") != lease_id:
                return
            self._put_key(inst["id"], {"clear": True})
            self._clear_now(inst)

    def _clear_now(self, inst):
        if self._hibernator().is_asleep(inst):
            return  # a stopped phone accepts nothing, and the next lease replaces the key
        try:
            self._tell_phone(inst, None)
        except Exception as exc:  # noqa: BLE001 - kept as pending
            logger.warning("camera: host %s did not drop its stream key (%s); trying again", inst.get("name"),
                           type(exc).__name__)
            return
        self._put_key(inst["id"], None)
        logger.info("camera: stream key cleared on host %s", inst.get("name"))

    # ------------------------------------------------- hibernator callbacks
    def start_guard(self, host):
        """Hibernator, before it starts a host: at the monthly limit no camera host is started."""
        if not any(r.get("instance_ocid") == host["ocid"] for r in self._mine()) or not self.meter.capped():
            return None
        self.meter.check()
        return no_phone()

    def on_host_event(self, kind, host, code=None):
        ocid, name = host["ocid"], host.get("name")
        if not any(r.get("instance_ocid") == ocid for r in self._mine()):
            return
        if kind == "started":
            self.meter.running(ocid, name)
        elif kind == "awake":
            for inst in self._mine():
                if inst.get("instance_ocid") == ocid and inst.pop("unproven", None):
                    self._save_record(inst)
        elif kind == "stopped":
            self.meter.stopped(ocid)
        elif kind == "stop_failed":
            self.alerts.add("stop_failed", f"Idle camera host {name} could not be stopped ({code}). It still costs "
                            f"about ${self.meter.config['usd_per_hour']:.3f} an hour; stopping it is tried again.",
                            severity="critical", key=f"stop_failed:{ocid}:{self._day()}")
        elif kind == "wake_failed" and code == "oci_capacity":
            self.alerts.add("capacity", f"The cloud has no free capacity to start camera host {name}. It is still "
                            "stopped.", key=f"capacity:{ocid}:{int(self._clock() // 3600)}")
        elif kind == "wake_failed":
            self.alerts.add("launch_failed", f"Camera host {name} could not be started ({code}).", severity="error",
                            key=f"wake_failed:{ocid}:{int(self._clock() // 3600)}")

    # ----------------------------------------------------------------- tick
    def tick(self):
        """One pass: read each host's state, add up the time, finish pending work, raise what is due."""
        if not self._reconciled:
            self.reconcile()
        hibernator = self._hibernator()
        for inst in self._mine():
            ocid = inst["instance_ocid"]
            try:
                state = self._provider().lifecycle(ocid)
            except Exception as exc:  # noqa: BLE001 - unknown is not stopped
                logger.warning("camera: could not read the state of %s: %s", inst.get("name"), exc)
                self.meter.still(ocid)
                continue
            if state in ocp.TERMINAL_STATES:
                logger.warning("camera: host %s is %s; its record is removed", inst.get("name"), state)
                self.removed(inst)
                self._drop_record(inst)
                continue
            if state == "STOPPED":
                if (hibernator.report(ocid) or {}).get("state") != "waking":
                    self.meter.stopped(ocid)
                    hibernator.saw(ocid, state)
            else:
                self.meter.running(ocid, inst.get("name"))
            if not inst.get("api_url"):
                self._fill_address(inst)
            self._tick_key(inst)
        self.meter.check()

    def _fill_address(self, inst):
        try:
            inst.update(self._addressed(inst["instance_ocid"]))
            self._save_record(inst)
        except Exception as exc:  # noqa: BLE001 - next tick
            logger.warning("camera: no address for host %s yet: %s", inst.get("name"), exc)

    def _tick_key(self, inst):
        row = self._keys.get(inst["id"]) or {}
        leased = self._leased(inst["id"])
        if row.get("clear") and not leased:
            with self._key_lock(inst["id"]):
                if (self._keys.get(inst["id"]) or {}).get("clear") and not self._leased(inst["id"]):
                    self._clear_now(inst)
        elif row.get("set") and leased:
            hours = (self._clock() - row["set_at"]) / 3600.0
            if hours >= self.meter.config["long_lease_hours"]:
                self.alerts.add("long_lease", f"One person has had camera host {inst.get('name')} for {hours:.1f} "
                                f"hours on one lease, an estimated ${hours * self.meter.config['usd_per_hour']:.2f}. "
                                "It is not cut off.", key=f"long_lease:{row['lease_id']}")

    def removed(self, inst):
        """The host no longer exists (or is being deleted): forget it everywhere here."""
        ocid = inst.get("instance_ocid")
        with self._key_lock(inst["id"]):
            self._put_key(inst["id"], None)
        self.meter.stopped(ocid, gone=True)
        self._provider().forget(ocid)
        self._hibernator().forget(ocid)

    # --------------------------------------------------------------- report
    def spend(self):
        records = {r["instance_ocid"]: r for r in self._mine()}
        used = self.meter.hosts()
        hosts = []
        for ocid in [*records, *(o for o in used if o not in records)]:
            cost = used.get(ocid) or {"name": None, "gone": False, "running": False, "hours": 0.0, "usd": 0.0}
            rec = records.get(ocid)
            if rec is None and cost["gone"] and not cost["hours"]:
                continue  # deleted, and it cost nothing this month
            seen = (self._hibernator().report(ocid) if rec else None) or {}
            state = seen.get("state") or "unknown"
            if rec is None:
                state = "gone" if cost["gone"] else "creating"
            elif state == "unknown":
                state = "running" if cost["running"] else "stopped"
            hosts.append({"name": (rec or cost).get("name"), "state": state,
                          "in_use": bool(rec and self._leased(rec["id"])),
                          "idle_seconds": seen.get("idle_seconds", 0),
                          "hours_month": round(cost["hours"], 2), "usd_month": round(cost["usd"], 2)})
        return {"month": month_of(self._clock()), "usd": round(self.meter.month_usd(), 2),
                "limit_usd": self.meter.config["month_usd"], "hosts": hosts}

    def health(self):
        """For the open `/health`: counts only."""
        return {"name": "oci", **self._provider().caps(), "creating": len(self._creating)}
