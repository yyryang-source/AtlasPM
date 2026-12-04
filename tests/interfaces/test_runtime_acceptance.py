"""Run the actual runtime acceptance script in an isolated process."""
import json
from pathlib import Path
import subprocess
import sys
import unittest


class RuntimeAcceptanceTests(unittest.TestCase):
    def test_accelerated_endurance_crash_recovery_and_fixture_isolation(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, str(root / "scripts/maintenance/verify_runtime.py"),
                                 "--cycles", "4", "--accelerated"], cwd=root,
                                capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "OFFLINE_RUNTIME_ACCEPTANCE_PASS")
        self.assertTrue(all(report["checks"].values()))
        self.assertEqual(report["metrics"]["inbox_records"], 4)
        self.assertEqual(report["metrics"]["queue_records"], 5)
        self.assertEqual(report["network_calls"], 0)
        self.assertFalse(report["production_soak_certified"])

    def test_invalid_runtime_endurance_budget_is_rejected(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, str(root / "scripts/maintenance/verify_runtime.py"),
                                 "--cycles", "100000"], cwd=root, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RUNTIME_ACCEPTANCE_BOUNDS", result.stderr)


if __name__ == "__main__":
    unittest.main()
