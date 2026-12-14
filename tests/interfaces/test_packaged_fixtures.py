"""Acceptance fixtures remain available outside a repository checkout."""
from contextlib import chdir
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from atlaspm.testing_fixtures import load, NAMES


class PackagedFixtureTests(unittest.TestCase):
    def test_fixed_catalog_marked_synthetic_and_independent_copies(self):
        for name in NAMES:
            value=load(name)
            self.assertTrue(value.get("synthetic_fixture") is True or value.get("_synthetic_fixture"))
        first=load()
        first["account"]["settled_cash"]=-1
        self.assertGreater(load()["account"]["settled_cash"],0)
        for name in ("../examples/portfolio.json","unknown.json"):
            with self.assertRaises(ValueError):
                load(name)

    def test_packaged_resources_match_documented_examples(self):
        root=Path(__file__).resolve().parents[2]
        for name in NAMES:
            self.assertEqual(load(name),json.loads((root/"examples"/name).read_text(encoding="utf-8")))

    def test_oms_resume_without_checkout_examples(self):
        from atlaspm.framework.autonomous_cycle import multiasset_fixture
        with TemporaryDirectory() as temp, chdir(temp):
            path=Path("local_data/acceptance.oms-fixture.json")
            first=multiasset_fixture(checkpoint=path,event_count=3)
            end=multiasset_fixture(checkpoint=path)
            same=multiasset_fixture(checkpoint=path)
            self.assertEqual(first["events"],3)
            self.assertEqual(end["report"]["decision"],"PAPER_REPLAY_COMPLETED")
            self.assertEqual(end["result_sha256"],same["result_sha256"])
            self.assertFalse(Path("examples").exists())

    @unittest.skipUnless(importlib.util.find_spec("pandas_market_calendars") and importlib.util.find_spec("scipy"), "optional portfolio/calendar dependencies")
    def test_offline_release_runs_from_empty_working_directory(self):
        from atlaspm.framework.orchestrator import offline_release
        with TemporaryDirectory() as temp, chdir(temp):
            result=offline_release()
            self.assertEqual(result["status"],"OFFLINE_FIXTURE_PASS")
            self.assertTrue(all(result["checks"].values()))
            self.assertFalse(Path("examples").exists())


if __name__=="__main__":
    unittest.main()
