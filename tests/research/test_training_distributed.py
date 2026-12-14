"""Real single-host Gloo collectives, local checkpoint recovery and resource limits."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.research.reviewed_training import configuration
from atlaspm.research.training_checkpoint import EpochStore, FoldStore
from atlaspm.research.training_distributed import _environment, fit_parallel, validate_parallelism
from atlaspm.research.training_sequence import fit_sequence

SPEC = {"workers": 2, "timeout_seconds": 120, "cuda_memory_mib": 0}


class SignedResourceTests(unittest.TestCase):
    def test_worker_allowlist_excludes_reviewer_and_provider_environment(self):
        with patch.dict(os.environ, ATLASPM_DATA_REVIEW_KEY="never-forward", OPENAI_API_KEY="never-forward",
                        PYTHONPATH="never-forward", CUDA_VISIBLE_DEVICES="2,3"):
            for device in ("cuda", "cpu"):
                env = _environment(device)
                self.assertNotIn("never-forward", env.values())
                self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "2,3" if device == "cuda" else "")
                self.assertEqual(env["OMP_NUM_THREADS"], "1")

    def test_bounds_include_tail_and_gpu_budgets(self):
        for extra in ({"workers": True}, {"workers": 0}, {"workers": 9}, {"workers": 4},
                      {"timeout_seconds": 1}, {"cuda_memory_mib": 1}, {"address": "external"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate_parallelism({**SPEC, **extra}, "cpu", 3)
        for bad in (None, SPEC, {**SPEC, "cuda_memory_mib": True}, {**SPEC, "cuda_memory_mib": -1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_parallelism(bad, "cuda", 8)
        validate_parallelism({**SPEC, "workers": 8, "cuda_memory_mib": 4096}, "cuda", 64)

    def test_review_limits_and_ensemble_reference(self):
        for cfg in ({"models": ["gru"]}, {"models": ["transformer"], "sequence_length": 1},
                    {"models": ["lstm"], "sequence_length": 2, "device": "cuda"},
                    {"models": ["ridge"], "parallelism": SPEC},
                    {"models": ["historical_mean", "ridge"], "ensemble": {"minimum_label_fraction": .4}},
                    {"models": ["ridge", "random_forest"], "monitoring": {}},
                    {"models": ["historical_mean", "ridge"], "monitoring": {"coverage": 1.}},
                    {"models": ["mlp"], "model_parameters": {"mlp": {"max_iter": 100000}}},
                    {"models": ["mlp"], "model_parameters": {"mlp": {"custom": "parameter"}}}):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                configuration(cfg)


@unittest.skipUnless(importlib.util.find_spec("torch") and importlib.util.find_spec("numpy"), "research-deep extra")
class ParallelSequenceTests(unittest.TestCase):
    def setUp(self):
        import numpy as np
        Path("local_data").mkdir(exist_ok=True)
        self.tmp = TemporaryDirectory(dir="local_data")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        rng = np.random.default_rng(2026)
        # Uneven global batch and a final single observation force a zero-weight rank.
        self.args = ("gru", rng.random((15, 4, 3)), rng.random((15,)), rng.random((9, 4, 3)), 7)
        self.opts = dict(device="cpu", batch_size=7, mixed_precision=False, capture_weights=None)

    def test_gloo_epoch_recovery_matches_single_process_with_uneven_batches(self):
        import numpy as np
        store = EpochStore(FoldStore(self.root/"resume.sqlite3", {"test": "recovery"}), 0, "gru")
        expected, ref = fit_sequence(*self.args, **self.opts, epochs=3)
        _, initial = fit_parallel(*self.args, **self.opts, epochs=1, parallelism=SPEC, epoch_store=store)
        self.assertEqual(initial["resumed_epochs"], 0)
        actual, info = fit_parallel(*self.args, **self.opts, epochs=3, parallelism=SPEC, epoch_store=store)
        self.assertEqual(info["resumed_epochs"], 1)
        self.assertEqual(store.load()["completed_epochs"], 3)
        self.assertEqual([rank["backend"] for rank in info["ranks"]], ["gloo", "gloo"])
        self.assertEqual([rank["training_rows"] for rank in info["ranks"]], [18, 12])
        self.assertEqual([rank["prediction_rows"] for rank in info["ranks"]], [5, 4])
        np.testing.assert_allclose(actual, expected, atol=1e-6, rtol=1e-5)
        np.testing.assert_allclose(info["epoch_losses"], ref["epoch_losses"], atol=1e-6, rtol=1e-5)

    def test_nonfinite_label_aborts_workers_without_committing_epoch(self):
        store = EpochStore(FoldStore(self.root/"reject.sqlite3", {"test": "nonfinite"}), 0, "gru")
        self.args[2][0] = float("nan")
        with self.assertRaisesRegex(ValueError, "PARALLEL_WORKER_FAILED"):
            fit_parallel(*self.args, **self.opts, epochs=2, parallelism=SPEC, epoch_store=store)
        self.assertIsNone(store.load())


class GpuImageInputTests(unittest.TestCase):
    """Exercise staging and hashing only. These files are never installed as wheels."""

    def setUp(self):
        import hashlib
        script = Path(__file__).resolve().parents[2] / "scripts/maintenance/deploy_gpu_training.py"
        spec = importlib.util.spec_from_file_location("deploy_gpu_training", script)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wheels = Path(self.tmp.name) / "wheels"
        self.wheels.mkdir()
        self.base = "nvcr.io/nvidia/pytorch@sha256:" + "a"*64
        lines = []
        for name in ("atlaspm", "numpy", "torch"):
            filename = f"{name}-1.0.0-py3-none-any.whl"
            contents = ("hash checks only " + name).encode()
            (self.wheels / filename).write_bytes(contents)
            lines.append(hashlib.sha256(contents).hexdigest()+"  "+filename)
        self.raw = ("\n".join(lines)+"\n").encode()
        self.manifest = self.wheels / "SHA256SUMS"
        self.manifest.write_bytes(self.raw)
        self.options = dict(wheelhouse=self.wheels, manifest_sha256=hashlib.sha256(self.raw).hexdigest(),
                            base_image=self.base, devices="0,1", cuda_memory_mib=4096,
                            expect_device="B300", verify_inputs_only=True)

    def test_stages_only_approved_files_and_never_claims_hardware_test(self):
        (self.wheels / "unrelated.file").write_bytes(b"private")
        report = self.module.deploy(**self.options)
        self.assertEqual(report["status"], "INPUT_HASHES_VERIFIED")
        self.assertFalse(report["gpu_test_executed"])
        self.assertEqual(set(report["packages"]), {"atlaspm", "torch", "numpy"})
        context = Path(self.tmp.name) / "context"
        context.mkdir()
        self.module.prepare_context(self.wheels, self.options["manifest_sha256"], self.base, context)
        self.assertFalse((context / "wheels" / "unrelated.file").exists())
        recipe = (context / "Dockerfile").read_text()
        for required in ("--no-index", "--no-deps", "--require-hashes", "USER 65532:65532"):
            self.assertIn(required, recipe)

    def test_refuses_wrong_digest_tampered_or_external_inputs(self):
        import hashlib
        for override in ({"devices": "1,1"}, {"devices": "-1"}, {"expect_device": ""},
                         {"base_image": "nvcr.io/nvidia/pytorch:latest"}, {"manifest_sha256": "b"*64}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.module.deploy(**{**self.options, **override})
        (self.wheels / "torch-1.0.0-py3-none-any.whl").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "GPU_WHEEL_HASH_MISMATCH"):
            self.module.deploy(**self.options)
        bad = self.raw.replace(b"atlaspm-", b"../atlaspm-")
        self.manifest.write_bytes(bad)
        with self.assertRaisesRegex(ValueError, "GPU_WHEEL_MANIFEST_SYNTAX"):
            self.module.deploy(**{**self.options, "manifest_sha256": hashlib.sha256(bad).hexdigest()})
