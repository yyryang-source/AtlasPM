"""Release lock rejects nonportable sources and missing integrity metadata."""
from copy import deepcopy
from pathlib import Path
import runpy
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[2]
verify_lock = runpy.run_path(str(ROOT / "scripts/maintenance/verify_locked_install.py"))["verify_lock"]


class DependencyLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))

    def sample(self):
        return {"package": [deepcopy(next(p for p in self.lock["package"] if p["name"] == "numpy"))]}

    def test_committed_lock_has_hashed_artifacts_and_platform_specific_torch(self):
        versions = verify_lock(self.lock)
        self.assertIn("atlaspm", versions)
        torch = [p for p in self.lock["package"] if p["name"] == "torch"]
        self.assertEqual({p["source"]["registry"] for p in torch},
                         {"https://pypi.org/simple", "https://download.pytorch.org/whl/cpu"})
        self.assertTrue(any(p["version"].endswith("+cpu") for p in torch))

    def test_external_local_source_or_private_index_is_rejected(self):
        for source in ({"directory": "/developer/private/library"},
                       {"registry": "https://private.example/simple"},
                       {"git": "https://example.test/unreviewed.git"}):
            with self.subTest(source=source):
                lock = self.sample()
                lock["package"][0]["source"] = source
                with self.assertRaisesRegex(ValueError, "LOCK_EXTERNAL_SOURCE_FORBIDDEN"):
                    verify_lock(lock)

    def test_missing_or_invalid_artifact_hash_is_rejected(self):
        for digest in ("", "sha256:short", "md5:" + "0" * 32):
            with self.subTest(digest=digest):
                lock = self.sample()
                lock["package"][0]["wheels"][0]["hash"] = digest
                with self.assertRaisesRegex(ValueError, "LOCK_ARTIFACT_HASH_REQUIRED"):
                    verify_lock(lock)

    def test_artifact_credentials_and_unapproved_hosts_are_rejected(self):
        for url in ("https://token@files.pythonhosted.org/package.whl",
                    "https://unreviewed.example/package.whl",
                    "http://files.pythonhosted.org/package.whl"):
            with self.subTest(url=url):
                lock = self.sample()
                lock["package"][0]["wheels"][0]["url"] = url
                with self.assertRaisesRegex(ValueError, "LOCK_ARTIFACT_URL_FORBIDDEN"):
                    verify_lock(lock)

    def test_application_source_must_remain_checkout_relative(self):
        lock = {"package": [deepcopy(next(p for p in self.lock["package"] if p["name"] == "atlaspm"))]}
        lock["package"][0]["source"] = {"editable": "/developer/private/checkout"}
        with self.assertRaisesRegex(ValueError, "LOCK_PROJECT_MUST_BE_RELATIVE"):
            verify_lock(lock)


if __name__ == "__main__":
    unittest.main()
