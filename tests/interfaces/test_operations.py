"""Actual store snapshots, service controls, detached signatures and failed transitions."""
from contextlib import chdir, closing, redirect_stderr
from datetime import UTC, datetime, timedelta
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.cli import main, build_parser
from atlaspm.commands import runtime_cli
from atlaspm.framework import configuration, operations, release_control as release, system_runtime as runtime
from atlaspm.framework.orchestrator import set_control
from atlaspm.research.training_registry import canonical, digest


class LocalTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(chdir(directory.name))
        runtime.setup()
        self.parser = build_parser()

    def run_action(self, action, request=None):
        args = ["system", action]
        if request is not None:
            p = Path("local_data/operation.json")
            p.write_text(json.dumps(request), encoding="utf-8")
            args.extend(["--file", str(p)])
        return runtime_cli.run(self.parser.parse_args(args))


class MaintenanceTests(LocalTest):
    def test_corrupted_active_market_db_can_restore_into_an_isolated_slot(self):
        request = dict(scope="market", identifier="safe1", retention_reviewed=True)
        first = self.run_action("backup", request)["result"]
        verified = self.run_action("verify-backup", request)["result"]
        self.assertEqual(first["sha256"], verified["sha256"])
        runtime.DB_PATH.write_bytes(b"damaged")
        restored = self.run_action("restore", dict(request, destination="copy1"))["result"]
        self.assertEqual(restored["sha256"], first["sha256"])
        self.assertEqual(runtime.DB_PATH.read_bytes(), b"damaged")
        self.assertFalse(restored["active_database_replaced"])
        self.assertEqual(operations.audit_summary()["entries"], 6)

    def test_snapshot_tamper_and_scope_substitution(self):
        request = dict(scope="market", identifier="safe2", retention_reviewed=True)
        backup = self.run_action("backup", request)["result"]
        with self.assertRaisesRegex(ValueError, "SCOPE_MISMATCH"):
            self.run_action("verify-backup", dict(request, scope="research_registry"))
        (Path(backup["folder"]) / backup["file"]).write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            self.run_action("restore", dict(request, destination="safe3"))
        self.assertEqual(operations.audit_summary()["latest"][-1]["status"], "FAILED")

    def test_queue_recovery_requires_pause_and_retention(self):
        self.run_action("resume")
        request = dict(scope="queue", identifier="safe", retention_reviewed=True)
        with self.assertRaisesRegex(ValueError, "PAUSED"):
            self.run_action("backup", request)
        self.run_action("pause")
        with self.assertRaisesRegex(ValueError, "RETENTION"):
            self.run_action("backup", dict(request, retention_reviewed=1))
        self.run_action("backup", request)
        self.run_action("verify-backup", request)
        self.run_action("restore", dict(request, destination="new"))
        self.assertTrue(runtime._paused())

    def test_locked_worker_blocks_maintenance(self):
        with runtime.WorkerLease(), self.assertRaisesRegex(ValueError, "ALREADY_RUNNING"):
            self.run_action("backup", dict(scope="market", identifier="m", retention_reviewed=True))

    def test_service_pauses_resumes_and_stops_without_releasing_lease(self):
        config = configuration.validate({"runtime": {"interval_seconds": 1}})
        calls, states, now = [], [], [0.]
        def task():
            calls.append(now[0])
            set_control("takeover" if len(calls) == 1 else "stop")
            return {"status": "TESTED"}
        def wait(t):
            now[0] += t
            states.append(runtime.status()["status"])
            with self.assertRaisesRegex(ValueError, "ALREADY_RUNNING"), runtime.WorkerLease():
                self.fail()
            if states[-1] == "PAUSED":
                set_control("resume")
            if len(states) > 3:
                self.fail()
        result = runtime.monitor(config, tasks={"local": (1, task)}, continuous=True,
                                 sleep=wait, clock=lambda: now[0])
        self.assertEqual(result["status"], "STOPPED")
        self.assertEqual(states, ["PAUSED"])
        self.assertEqual(result["services"]["local"]["attempts"], 2)
        self.assertGreaterEqual(result["services"]["local"]["latency_ms"], 0.)
        self.assertFalse(result["broker_side_effects"])

    def test_service_does_not_self_resume(self):
        self.run_action("stop")
        report = self.run_action("start")
        self.assertEqual(report["status"], "STOPPED")
        self.assertEqual(report["cycles_completed"], 0)

    def test_broken_audit_chain_detected_without_opening_gates(self):
        self.run_action("pause")
        with closing(sqlite3.connect(operations.AUDIT)) as db, db:
            db.execute("UPDATE operations SET status='other'")
        with self.assertRaisesRegex(ValueError, "AUDIT_CHAIN_BROKEN"):
            self.run_action("status")
        self.assertTrue(runtime._paused())

    def test_certification_never_issues_its_own_review(self):
        for scope in ("training", "backtest"):
            result = self.run_action("certify-data", {"scope": scope, "request_id": "a" * 64})
            self.assertEqual(result["exit_code"], 1)
            self.assertFalse(result["scope_authorized"])
            self.assertFalse(result["live_data_certified"])

    def test_production_preflight_distinct_from_doctor(self):
        report = self.run_action("preflight")
        self.assertEqual(report["status"], "PRODUCTION_BLOCKED")
        self.assertFalse(any(report["gates"].values()))
        self.assertEqual(len(report["gates"]), 12)
        self.assertIn("SIGNED_RELEASE_EVIDENCE_REQUIRED", report["blockers"])

    def test_env_cannot_inject_release_anchor(self):
        Path(".env").write_text("ATLASPM_RELEASE_TRUST=local_data/user.json", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "NOT_ALLOWED"):
            configuration.read_environment(".env")

    def test_credential_and_signature_never_echoed_in_failure(self):
        stderr = io.StringIO()
        raw = "secret-should-not-be-printed"
        with redirect_stderr(stderr):
            self.assertEqual(main(["system", "approve", "--file", "local_data/" + raw]), 2)
        self.assertNotIn(raw, stderr.getvalue())
        self.assertEqual(json.loads(stderr.getvalue())["exit_code"], 2)


@unittest.skipUnless(importlib.util.find_spec("cryptography"), "operations extra")
class SignedConfigurationTests(LocalTest):
    def setUp(self):
        super().setUp()
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.key = Ed25519PrivateKey.generate()
        self.trust = Path.cwd() / "test-trust.json"
        self.policy = {"keys": {"operations": self.key.public_key().public_bytes_raw().hex()},
                       "commit": "1" * 40, "package_sha256": release.package_digest(), "revoked": []}
        self.set_trust()
        self.enterContext(patch.dict(os.environ, {"ATLASPM_RELEASE_TRUST": str(self.trust)}))
        self.original = configuration.DEFAULT_PATH.read_bytes()
        self.new = self.original.replace(b"cycles = 10", b"cycles = 24")
        self.run_action("stop")

    def set_trust(self):
        self.trust.write_text(json.dumps(self.policy), encoding="utf-8")
        self.trust.chmod(0o600)

    def request(self, action="deploy", age=0, candidate=None):
        p = Path("local_data/candidate.toml")
        p.write_bytes(candidate if candidate is not None else self.new)
        issued = datetime.now(UTC) - timedelta(days=age)
        body = {"action": action, "commit": self.policy["commit"], "issued_at": issued.isoformat(),
                "expires_at": (issued + timedelta(hours=1)).isoformat(),
                "package_sha256": self.policy["package_sha256"],
                "current_sha256": hashlib.sha256(configuration.DEFAULT_PATH.read_bytes()).hexdigest(),
                "candidate_sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        data = canonical({"domain": "atlaspm/v1", "role": "operations", "body": body}).encode()
        return {"body": body, "signatures": {"operations": self.key.sign(data).hex()}, "candidate": str(p)}

    def test_real_deploy_and_rollback_require_distinct_signatures(self):
        request = self.request()
        with self.assertRaisesRegex(ValueError, "PRIOR_OPERATIONS"):
            self.run_action("deploy", request)
        self.run_action("approve", request)
        with self.assertRaisesRegex(ValueError, "WRONG_OPERATION"):
            self.run_action("rollback", request)
        self.run_action("deploy", request)
        self.assertEqual(configuration.load()["runtime"]["cycles"], 24)
        undo = self.request("rollback", candidate=self.original)
        self.run_action("approve", undo)
        self.run_action("rollback", undo)
        self.assertEqual(configuration.DEFAULT_PATH.read_bytes(), self.original)
        self.assertTrue(runtime._paused())
        Path(request["candidate"]).write_bytes(self.new)
        with self.assertRaisesRegex(ValueError, "CONSUMED"):
            self.run_action("approve", request)

    def test_recheck_revocation_after_approval(self):
        request = self.request()
        self.run_action("approve", request)
        self.policy["revoked"] = [digest(request["body"])]
        self.set_trust()
        with self.assertRaisesRegex(ValueError, "REVOKED"):
            self.run_action("deploy", request)
        self.assertEqual(configuration.DEFAULT_PATH.read_bytes(), self.original)

    def test_tamper_expiry_role_and_resumption_block_activation(self):
        with self.assertRaisesRegex(ValueError, "NOT_CURRENT"):
            self.run_action("approve", self.request(age=2))
        request = self.request()
        self.run_action("approve", request)
        Path(request["candidate"]).write_bytes(b"version = 1")
        with self.assertRaisesRegex(ValueError, "STALE_OR_CHANGED"):
            self.run_action("deploy", request)
        request = self.request()
        request["signatures"]["operations"] = "0" * 128
        with self.assertRaisesRegex(ValueError, "SIGNATURE_INVALID"):
            self.run_action("approve", request)
        self.run_action("resume")
        with self.assertRaisesRegex(ValueError, "PAUSED"):
            self.run_action("approve", self.request())

    def test_single_key_cannot_approve_other_roles(self):
        self.policy["keys"]["security"] = self.policy["keys"]["operations"]
        self.set_trust()
        with self.assertRaisesRegex(ValueError, "KEY_SEPARATION"):
            self.run_action("approve", self.request())
