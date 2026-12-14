"""Real resident sampler plus deterministic holiday and failure-window coverage."""
from contextlib import chdir
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from atlaspm.framework import system_runtime
from atlaspm.framework.orchestrator import set_control
from atlaspm.monitoring import service_metrics as metrics


class ObservationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(chdir(directory.name))

    def test_missing_worker_is_not_measured_as_success(self):
        metrics.observe(cycles=1, interval=1)
        report = metrics.report()
        self.assertEqual(report["healthy"], 0)
        self.assertFalse(report["production_runtime_validated"])
        self.assertNotIn("rss_bytes", report["metrics"])

    def test_invalid_sampling_bounds(self):
        for n, sec in ((0, 1), (True, 1), (10, 61), (86401, 1)):
            with self.assertRaises(ValueError):
                metrics.observe(cycles=n, interval=sec)
        self.assertFalse(metrics.STORE.exists())

    @unittest.skipUnless(find_spec("psutil") and find_spec("pandas_market_calendars"), "operations and calendar")
    def test_real_resident_sampling_observes_death_and_persists(self):
        system_runtime.setup()
        worker = subprocess.Popen([sys.executable, "-m", "atlaspm.cli", "system", "start"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 45
            while not Path(system_runtime.HEARTBEAT).is_file():
                self.assertIsNone(worker.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.1)
            self.assertTrue(metrics.observe(cycles=1, interval=1)["last_healthy"])
            worker.kill()
            worker.wait(timeout=10)
            self.assertFalse(metrics.observe(cycles=1, interval=1)["last_healthy"])
            result = metrics.report()
            self.assertEqual(result["samples"], 2)
            self.assertEqual(result["healthy"], 1)
            self.assertGreater(result["metrics"]["rss_bytes"]["max"], 0)
            self.assertIn("queue", result["sampled_service_ms"])
        finally:
            if worker.poll() is None:
                set_control("stop")
                worker.wait(timeout=10)

    @unittest.skipUnless(find_spec("pandas_market_calendars"), "optional calendar")
    def test_five_full_sessions_holiday_and_breaks(self):
        start, end = datetime(2025, 11, 24, tzinfo=UTC), datetime(2025, 12, 2, tzinfo=UTC)
        windows = metrics._sessions(start, end)
        self.assertEqual(len(windows), 5)
        self.assertEqual(windows[3][1] - windows[3][0], timedelta(hours=3, minutes=30))
        rows = []
        for opening, closing in windows:
            while opening <= closing:
                rows.append({"at": opening.isoformat(), "healthy": True})
                opening += timedelta(seconds=60)
        self.assertEqual(metrics.coverage(rows)["longest_consecutive_sessions"], 5)
        self.assertEqual(metrics.coverage(rows[1:])["longest_consecutive_sessions"], 4)
        self.assertEqual(metrics.coverage(rows[:-1])["longest_consecutive_sessions"], 4)
        rows[500]["healthy"] = False
        self.assertEqual(metrics.coverage(rows)["longest_consecutive_sessions"], 3)
        rows.pop(500)
        self.assertEqual(metrics.coverage(rows)["longest_consecutive_sessions"], 3)

    def test_clock_rewind_rejected(self):
        row = {"at": datetime.now(UTC).isoformat(), "healthy": True}
        with self.assertRaisesRegex(ValueError, "TIME_RANGE"):
            metrics.coverage([row, row])

    def test_percentiles_use_nearest_rank(self):
        self.assertEqual(metrics._stats(list(range(1, 101))),
                         {"n": 100, "p50": 50, "p95": 95, "p99": 99, "max": 100})
        self.assertIsNone(metrics._stats([]))
