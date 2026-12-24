"""What the camera hosts have cost this month, and the alerts about them.

An ESTIMATE, not a bill: the running time this orchestrator saw, times one
configured hourly rate. It leaves out disks, network traffic, taxes and any
free allowance, and it never asks the cloud's billing service.

`SpendMeter` keeps one row per host in the state store ("spend"): seconds and
dollars by UTC month, and `counted_until`, the moment up to which its running
time has been added. Each observation adds the time since then, so a restart
neither loses the time the orchestrator was down nor counts any of it twice.

`AlertBook` keeps numbered one-line alerts ("alerts") for the operator. OSLO
polls them (`GET /admin/alerts?after=<seq>`) and mails them to the admin
address; nothing here is ever shown to the person using a phone. An alert with
a `key` is raised once per key, across restarts too.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger("orchestrator.spend")

KINDS = ("spend_warn", "spend_cap", "hosts_cap", "launch_failed", "stop_failed", "long_lease", "capacity")
WARN_AT = (50, 80)  # percent of the monthly limit
KEEP_ALERTS = 500
# A host found stopped after a gap (the orchestrator was down) stopped at an
# unknown moment in it. At most this much of the gap is counted: longer than a
# stop takes, so a stop that was under way when the orchestrator went down is
# counted in full, and days of downtime are not.
STOP_GAP_MAX = 900.0


class SpendConfigError(ValueError):
    pass


def _number(env, name, default):
    raw = (env.get(name) or "").strip()
    try:
        value = float(raw) if raw else float(default)
    except ValueError as exc:
        raise SpendConfigError(f"{name} must be a number (got {raw!r})") from exc
    if not 0 <= value < float("inf"):
        raise SpendConfigError(f"{name} must be zero or more (got {raw!r})")
    return value


def config_from_env(env=None):
    env = os.environ if env is None else env
    return {
        "usd_per_hour": _number(env, "ORCH_CAMERA_USD_PER_HOUR", 0.184),
        "month_usd": _number(env, "ORCH_CAMERA_MONTH_USD", 20),
        "long_lease_hours": _number(env, "ORCH_CAMERA_LONG_LEASE_HOURS", 4),
    }


def _utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def month_of(ts):
    return _utc(ts).strftime("%Y-%m")


def _next_month(ts):
    d = _utc(ts)
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return datetime(year, month, 1, tzinfo=timezone.utc).timestamp()


def split_by_month(start, end):
    """[(month, seconds)] covering start..end, cut at each UTC month boundary."""
    out = []
    while start < end:
        cut = min(end, _next_month(start))
        out.append((month_of(start), cut - start))
        start = cut
    return out


class AlertBook:
    def __init__(self, persist=None, clock=time.time):
        self._persist = persist or (lambda namespace, key, value: None)
        self._clock = clock
        self._lock = threading.Lock()
        self._rows = {}

    def load(self, rows):
        with self._lock:
            self._rows = {int(seq): row for seq, row in (rows or {}).items()}

    def add(self, kind, text, severity="warning", key=None):
        """Raise one alert. None when `key` was already raised."""
        if kind not in KINDS:
            raise ValueError(f"unknown alert kind: {kind}")
        with self._lock:
            if key is not None and any(r.get("key") == key for r in self._rows.values()):
                return None
            seq = max(self._rows, default=0) + 1
            row = {"seq": seq, "at": _utc(self._clock()).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "kind": kind, "severity": severity, "text": " ".join(str(text).split()), "key": key}
            self._rows[seq] = row
            self._persist("alerts", f"{seq:010d}", row)
            # Spend rows stay: their keys are what keeps a threshold to once a month.
            old = [s for s, r in sorted(self._rows.items()) if not str(r.get("key") or "").startswith("spend:")]
            for gone in old[:max(0, len(self._rows) - KEEP_ALERTS)]:
                if gone != seq:
                    self._rows.pop(gone)
                    self._persist("alerts", f"{gone:010d}", None)
        logger.warning("alert %d %s (%s): %s", seq, kind, severity, row["text"])
        return row

    def after(self, seq=0):
        with self._lock:
            rows = [{k: r[k] for k in ("seq", "at", "kind", "severity", "text")}
                    for s, r in sorted(self._rows.items()) if s > seq]
            return {"alerts": rows, "last_seq": max(self._rows, default=0)}


class SpendMeter:
    def __init__(self, config=None, alerts=None, persist=None, clock=time.time):
        self.config = dict(config_from_env() if config is None else config)
        self.alerts = alerts or AlertBook(clock=clock)
        self._persist = persist or (lambda namespace, key, value: None)
        self._clock = clock
        self._lock = threading.RLock()
        self._rows = {}

    def load(self, rows):
        with self._lock:
            self._rows = dict(rows or {})

    # ---------------------------------------------------------- observations
    def _add(self, months, start, end):
        for month, seconds in split_by_month(start, end):
            entry = months.setdefault(month, {"seconds": 0.0, "usd": 0.0})
            entry["seconds"] += seconds
            entry["usd"] += seconds / 3600.0 * self.config["usd_per_hour"]

    def running(self, host_id, name=None):
        """The host costs money now. Adds the time since the last observation, if it was running then."""
        now = self._clock()
        with self._lock:
            row = self._rows.setdefault(host_id, {"name": name, "months": {}, "counted_until": None})
            row["name"] = name or row.get("name")
            row.pop("gone", None)
            since = row.get("counted_until")
            if since is not None:
                self._add(row["months"], since, now)
                now = max(now, since)  # a clock set back must not count the same time again
            row["counted_until"] = now
            self._persist("spend", host_id, row)

    def still(self, host_id):
        """Its state could not be read: it goes on being what it was."""
        with self._lock:
            if (self._rows.get(host_id) or {}).get("counted_until") is not None:
                self.running(host_id)

    def stopped(self, host_id, gone=False):
        """The host no longer costs running time (`gone`: it no longer exists)."""
        now = self._clock()
        with self._lock:
            row = self._rows.get(host_id)
            if row is None or (row.get("counted_until") is None and bool(row.get("gone")) == gone):
                return
            since = row.get("counted_until")
            if since is not None:
                self._add(row["months"], since, min(now, since + STOP_GAP_MAX))
            row["counted_until"] = None
            if gone:
                row["gone"] = True
            self._persist("spend", host_id, row)

    # -------------------------------------------------------------- reading
    def hosts(self, month=None):
        """{host_id: {"name", "gone", "running", "hours", "usd"}} for one month, up to this moment."""
        now = self._clock()
        month = month or month_of(now)
        out = {}
        with self._lock:
            for host_id, row in self._rows.items():
                months = {m: dict(v) for m, v in row["months"].items()}
                if row.get("counted_until") is not None:
                    self._add(months, row["counted_until"], now)
                used = months.get(month) or {"seconds": 0.0, "usd": 0.0}
                out[host_id] = {"name": row.get("name"), "gone": bool(row.get("gone")),
                                "running": row.get("counted_until") is not None,
                                "hours": used["seconds"] / 3600.0, "usd": used["usd"]}
        return out

    def month_usd(self):
        return sum(h["usd"] for h in self.hosts().values())

    def capped(self):
        """Is this month's estimate at the limit? Then nothing new may be created or started."""
        return self.month_usd() >= self.config["month_usd"]

    def check(self):
        """Raise the threshold alerts this month's estimate has reached, each once a month."""
        hosts = self.hosts()
        usd = sum(h["usd"] for h in hosts.values())
        hours = sum(h["hours"] for h in hosts.values())
        limit = self.config["month_usd"]
        month = month_of(self._clock())
        spent = (f"camera phones have cost an estimated ${usd:.2f} of the ${limit:.2f} limit for {month} "
                 f"({hours:.1f} hours running)")
        for pct in WARN_AT:
            if usd >= limit * pct / 100.0:
                # The limit is part of the key: raising it mid-month starts its warnings afresh.
                self.alerts.add("spend_warn", f"{pct}% reached: {spent}.", key=f"spend:{month}:{pct}:{limit:g}")
        if usd >= limit:
            self.alerts.add("spend_cap", f"Limit reached: {spent}. No camera phone will be created or started until "
                            "next month or a higher ORCH_CAMERA_MONTH_USD. A phone in use is not cut off.",
                            severity="critical", key=f"spend:{month}:100:{limit:g}")
        return usd
