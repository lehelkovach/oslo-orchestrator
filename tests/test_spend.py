#!/usr/bin/env python3
"""The camera hosts' estimated spend and the operator's alerts (orchestrator/spend.py). No clock but a fake one."""

import os
import tempfile
import unittest
from datetime import datetime, timezone

from orchestrator import spend
from orchestrator.state_store import StateStore

HOUR = 3600.0


def at(*parts):
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Base(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(at(2026, 12, 10))
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, self.path)
        self.boot()

    def boot(self, **config):
        """A process start: everything it knows comes from the state file."""
        store = StateStore(self.path)
        self.addCleanup(store.close)
        self.store = store

        def persist(namespace, key, value):
            store.delete(namespace, key) if value is None else store.put(namespace, key, value)

        self.alerts = spend.AlertBook(persist=persist, clock=self.clock)
        self.alerts.load(store.load("alerts"))
        self.meter = spend.SpendMeter({"usd_per_hour": 1.0, "month_usd": 20.0, "long_lease_hours": 4, **config},
                                      alerts=self.alerts, persist=persist, clock=self.clock)
        self.meter.load(store.load("spend"))

    def hours(self, host="h1", month=None):
        return self.meter.hosts(month)[host]["hours"]


class MeterTests(Base):
    def test_only_running_time_counts(self):
        self.meter.running("h1", "cam-1")
        self.clock.now += 2 * HOUR
        self.meter.running("h1")
        self.clock.now += 0.1 * HOUR
        self.meter.stopped("h1")
        self.clock.now += 50 * HOUR
        self.meter.stopped("h1")
        self.assertAlmostEqual(self.hours(), 2.1)
        self.meter.running("h1")
        self.clock.now += HOUR
        self.assertAlmostEqual(self.hours(), 3.1, msg="time since the last observation is in the reading")
        self.assertAlmostEqual(self.meter.month_usd(), 3.1)

    def test_observing_twice_counts_once(self):
        self.meter.running("h1")
        self.clock.now += HOUR
        self.assertAlmostEqual(self.meter.month_usd(), self.meter.month_usd())
        self.meter.running("h1")
        self.meter.running("h1")
        self.assertAlmostEqual(self.hours(), 1)

    def test_a_restart_loses_nothing_and_counts_nothing_twice(self):
        self.meter.running("h1", "cam-1")
        self.clock.now += HOUR
        self.meter.running("h1")
        self.clock.now += 5 * HOUR  # the orchestrator was down, the host ran on
        self.boot()
        self.assertAlmostEqual(self.hours(), 6)
        self.meter.running("h1")
        self.boot()
        self.meter.running("h1")
        self.assertAlmostEqual(self.hours(), 6)

    def test_a_host_found_stopped_after_downtime_is_not_charged_for_all_of_it(self):
        self.meter.running("h1")
        self.clock.now += 48 * HOUR
        self.boot()
        self.meter.stopped("h1")
        self.assertAlmostEqual(self.hours(), spend.STOP_GAP_MAX / HOUR)

    def test_a_host_whose_state_cannot_be_read_goes_on_as_it_was(self):
        self.meter.running("h1")
        self.meter.running("h2")
        self.meter.stopped("h2")
        for _ in range(3):
            self.clock.now += HOUR
            self.meter.still("h1")
            self.meter.still("h2")
        self.meter.stopped("h1")
        self.assertAlmostEqual(self.hours(), 3)
        self.assertAlmostEqual(self.hours("h2"), 0)

    def test_a_clock_set_back_does_not_count_time_twice(self):
        self.meter.running("h1")
        self.clock.now += HOUR
        self.meter.running("h1")
        self.clock.now -= HOUR
        self.meter.running("h1")
        self.clock.now += HOUR
        self.meter.running("h1")
        self.assertAlmostEqual(self.hours(), 1)

    def test_time_is_split_at_the_utc_month(self):
        self.clock.now = at(2026, 12, 31, 22)
        self.meter.running("h1")
        self.clock.now = at(2027, 1, 1, 3)
        self.meter.running("h1")
        self.assertAlmostEqual(self.hours(month="2026-12"), 2)
        self.assertAlmostEqual(self.hours(month="2027-01"), 3)
        self.assertAlmostEqual(self.meter.month_usd(), 3)
        self.assertEqual([m for m, _ in spend.split_by_month(at(2026, 11, 30), at(2027, 1, 2))],
                         ["2026-11", "2026-12", "2027-01"])


class ThresholdTests(Base):
    def kinds(self):
        return [a["kind"] for a in self.alerts.after(0)["alerts"]]

    def test_each_threshold_once_a_month_also_across_restarts(self):
        self.meter.running("h1", "cam-1")
        self.clock.now += 9.9 * HOUR
        self.meter.check()
        self.assertEqual(self.kinds(), [])
        self.clock.now += 0.11 * HOUR
        for _ in range(3):
            self.meter.check()
        self.assertEqual(self.kinds(), ["spend_warn"])
        text = self.alerts.after(0)["alerts"][0]["text"]
        self.assertIn("estimated $10.01 of the $20.00", text)
        self.boot()
        self.clock.now += 6 * HOUR
        self.meter.check()
        self.assertEqual(self.kinds(), ["spend_warn", "spend_warn"])
        self.assertFalse(self.meter.capped())
        self.clock.now += 4 * HOUR
        self.assertTrue(self.meter.capped())
        self.meter.check()
        self.boot()
        self.meter.check()
        self.assertEqual(self.kinds(), ["spend_warn", "spend_warn", "spend_cap"])

    def test_a_new_month_starts_at_zero(self):
        self.meter.running("h1")
        self.clock.now += 25 * HOUR
        self.meter.running("h1")
        self.meter.stopped("h1")
        self.assertTrue(self.meter.capped())
        self.clock.now = at(2027, 1, 1)
        self.assertFalse(self.meter.capped())
        self.assertEqual(self.meter.month_usd(), 0)

    def test_a_higher_limit_warns_again(self):
        self.meter.running("h1")
        self.clock.now += 20.1 * HOUR
        self.meter.check()
        self.boot(month_usd=40.0)
        self.assertFalse(self.meter.capped())
        self.meter.check()
        self.assertEqual(self.kinds(), ["spend_warn", "spend_warn", "spend_cap", "spend_warn"])

    def test_config(self):
        cfg = spend.config_from_env({})
        self.assertEqual(cfg, {"usd_per_hour": 0.184, "month_usd": 20.0, "long_lease_hours": 4.0})
        for bad in ("lots", "-1", "inf", "nan"):
            with self.assertRaises(spend.SpendConfigError):
                spend.config_from_env({"ORCH_CAMERA_MONTH_USD": bad})


class AlertBookTests(Base):
    def test_numbered_and_read_after_a_number(self):
        self.alerts.add("capacity", "one\nline")
        self.alerts.add("hosts_cap", "two", key="k")
        self.assertIsNone(self.alerts.add("hosts_cap", "two again", key="k"))
        out = self.alerts.after(1)
        self.assertEqual(out["last_seq"], 2)
        self.assertEqual([a["text"] for a in out["alerts"]], ["two"])
        self.assertEqual(set(out["alerts"][0]), {"seq", "at", "kind", "severity", "text"})
        self.assertEqual(self.alerts.after(0)["alerts"][0]["text"], "one line")
        self.assertEqual(self.alerts.after(2), {"alerts": [], "last_seq": 2})
        self.boot()
        self.assertEqual(self.alerts.add("capacity", "three")["seq"], 3)

    def test_unknown_kind_is_a_bug(self):
        with self.assertRaises(ValueError):
            self.alerts.add("surprise", "x")

    def test_old_alerts_go_but_a_spend_threshold_stays_said(self):
        self.alerts.add("spend_warn", "50%", key="spend:2026-12:50:20")
        for i in range(spend.KEEP_ALERTS + 20):
            self.alerts.add("capacity", str(i))
        rows = self.alerts.after(0)
        self.assertEqual(len(rows["alerts"]), spend.KEEP_ALERTS)
        self.assertEqual(rows["last_seq"], spend.KEEP_ALERTS + 21)
        self.assertIsNone(self.alerts.add("spend_warn", "50%", key="spend:2026-12:50:20"))
        self.assertEqual(len(self.store.load("alerts")), spend.KEEP_ALERTS)


if __name__ == "__main__":
    unittest.main()
