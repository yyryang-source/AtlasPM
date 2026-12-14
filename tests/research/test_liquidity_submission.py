"""Generated test inputs exercise unverified delivery admission, never live data."""
from contextlib import chdir, closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.cli import main
from atlaspm.data import microstructure
from atlaspm.data import hf_stock5m_security_master_v53 as master
from atlaspm.framework.system_runtime import setup
from atlaspm.research import alpha_inbox, liquidity_submission as submission
from atlaspm.research.financial_events import FLAGS, _digest
from atlaspm.research.liquidity_research import review
from atlaspm.research.unified_alpha_ai import context, decide, validate_output


class LiquiditySubmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = chdir(tmp.name)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        env = patch.dict(os.environ, {"ATLASPM_IBKR_MARKET_DATA_RIGHTS": "test-only-attestation",
            "ATLASPM_IBKR_MARKET_DATA_RIGHTS_RETENTION": "1", "ATLASPM_IBKR_LOCAL_AI_RIGHTS": "1"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        Path("local_data").mkdir()
        self.base = datetime.now(UTC)-timedelta(seconds=5)
        self.claims = []
        for family in ("test_a", "test_b"):
            path = Path("local_data")/(family+".txt")
            path.write_text("GENERATED TEST IDENTITY ONLY "+family)
            day = (self.base-timedelta(days=2)).date().isoformat()
            self.claims.append({"record_id": "test-listing", "record_type": "IDENTITY", "source_family": family,
                "source_url": "https://example.org/test/"+family, "evidence_path": str(path),
                "evidence_sha256": sha256(path.read_bytes()).hexdigest(), "known_date": day,
                "reviewer": "test-reviewer", "state": "ASSERTED",
                "payload": {"security_id": "conid:900001", "symbol": "AAA", "exchange": "XNAS",
                            "valid_from": day, "valid_to": None}})
        self.write_claims(self.claims)
        self.capture([self.event(1)])
        self.params = {"dataset": "depth_events", "stream_id": "test-stream", "symbol": "AAA",
                       "as_of": datetime.now(UTC).isoformat()}

    def write_claims(self, rows):
        path = Path("local_data/claims.jsonl")
        path.write_text("\n".join(json.dumps(row) for row in rows))
        master.ingest(path)

    def event(self, sequence, kind="snapshot", data=None):
        if data is None:
            data = {"bids": [{"price": 100, "size": 10, "venue": "TEST"}],
                    "asks": [{"price": 102, "size": 20, "venue": "TEST"}]}
        return {"sequence": sequence, "kind": kind, "event_at": None,
                "received_at": (self.base+timedelta(microseconds=sequence)).isoformat(), "data": data}

    def capture(self, events, **overrides):
        path = Path("local_data/test-delivery.jsonl")
        path.write_text("".join(json.dumps(event)+"\n" for event in events))
        spec = {"schema": "atlaspm_microstructure_delivery_v1", "provider": "ibkr", "synthetic_fixture": False,
            "security_id": "conid:900001", "conid": 900001, "asset_type": "stock", "currency": "USD",
            "quantity_unit": "shares", "price_unit": "currency_per_unit", "stream_id": "test-stream",
            "session_id": "test-capture", "stream_kind": "depth", "sequence_basis": "collector_local",
            "event_time_basis": "not_provided", "max_depth": 2,
            "input_sha256": sha256(path.read_bytes()).hexdigest(), "format": "jsonl", **overrides}
        manifest = Path("local_data/test-manifest.json")
        manifest.write_text(json.dumps(spec))
        return microstructure.ingest(path, manifest)

    def preview(self, **kwargs):
        return review(**{**self.params, **kwargs})

    def submit(self, *, report=None, **kwargs):
        report = report or self.preview()
        return submission.submit(**{**self.params, "security_id": "conid:900001",
                                    "expected_sha256": report["report_sha256"], **kwargs})

    def stored(self):
        if not alpha_inbox.PATH.exists():
            return []
        with closing(alpha_inbox.connect(alpha_inbox.PATH)) as con:
            return [json.loads(row[0]) for row in con.execute("SELECT body FROM evidence")]

    def test_actual_inbox_and_existing_decision_worker_consume_descriptive_observation(self):
        preview = self.preview()
        result = self.submit(report=preview)
        self.assertEqual(result["status"], "LIQUIDITY_OBSERVATION_SUBMITTED")
        self.assertFalse(result["inference_invoked"])
        self.assertEqual(result["central_decision_status"], "PENDING_EXISTING_ALPHA_INBOX_WORKER")
        observation = json.loads(self.stored()[0]["text"])
        self.assertEqual(observation["security_id"], "conid:900001")
        self.assertEqual(observation["identity_binding"]["symbol"], "AAA")
        self.assertEqual(len(observation["identity_binding"]["sources"]), 2)
        self.assertEqual(observation["observation_sha256"], preview["report_sha256"])
        self.assertIsNone(observation["expected_return"])
        self.assertFalse(observation["numeric_eligible"])
        calls = []
        def offline_no_trade(rows, **scope):
            def opener(request, **_):
                payload = json.loads(request.data)
                snapshot = json.loads(payload["prompt"].split("\n", 1)[1])
                calls.append(snapshot)
                self.assertEqual(snapshot["evidence"][0]["evidence_id"], result["evidence_id"])
                self.assertTrue(json.loads(snapshot["evidence"][0]["text"])["descriptive_only"])
                return io.BytesIO(json.dumps({"done": True, "model": scope["model"],
                    "response": '{"opportunities":[]}'}).encode())
            return decide(rows, **scope, opener=opener)
        decided = alpha_inbox.run_once(universe=["AAA"], model="test-only-model", inference=offline_no_trade)
        self.assertEqual(decided["status"], "NO_TRADE")
        self.assertEqual(len(calls), 1)
        with closing(alpha_inbox.connect(alpha_inbox.PATH)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 1)
        self.assertFalse(decided["live_execution_enabled"])

    def test_duplicates_and_new_cutoffs_do_not_renew_same_capture(self):
        first = self.submit()
        second = self.submit()
        self.params["as_of"] = datetime.now(UTC).isoformat()
        refreshed = self.submit()
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(second["inbox_rows_inserted"], 0)
        self.assertEqual(refreshed["evidence_id"], first["evidence_id"])
        self.assertEqual(refreshed["expires_at"], first["expires_at"])
        self.assertEqual(refreshed["observation_sha256"], first["observation_sha256"])

    def test_exact_report_hash_and_typed_identity_are_required(self):
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            self.submit(expected_sha256="0"*64)
        with self.assertRaisesRegex(ValueError, "IDENTITY_MISMATCH"):
            self.submit(security_id="conid:900002")
        with self.assertRaisesRegex(ValueError, "DATED_IDENTITY"):
            self.preview(symbol="BBB")
        self.assertEqual(self.stored(), [])

    def test_truncated_empty_and_invalid_books_cannot_be_submitted(self):
        self.capture([self.event(2)])
        self.params["as_of"] = datetime.now(UTC).isoformat()
        truncated = self.preview(limit=1)
        with self.assertRaisesRegex(ValueError, "COMPLETE_CLEAN"):
            self.submit(report=truncated, limit=1)
        empty = self.preview(after_id=2)
        with self.assertRaisesRegex(ValueError, "COMPLETE_CLEAN"):
            self.submit(report=empty, after_id=2)
        self.capture([self.event(3, "update", {"side": "ask", "position": 0, "price": 99, "size": 5, "venue": "TEST"})])
        self.params["as_of"] = datetime.now(UTC).isoformat()
        with self.assertRaisesRegex(ValueError, "COMPLETE_CLEAN"):
            self.submit()
        self.assertEqual(self.stored(), [])

    def test_fresh_preview_expires_before_submission_without_ttl_extension(self):
        report = self.preview()
        later = datetime.now(UTC)+timedelta(seconds=70)
        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return later if tz else later.replace(tzinfo=None)
        with patch.object(submission, "datetime", Later):
            with self.assertRaisesRegex(ValueError, "EXPIRED_OBSERVATION"):
                self.submit(report=report)
        self.assertEqual(self.stored(), [])

    def test_superseding_capture_blocks_old_hash_even_when_still_within_ttl(self):
        report = self.preview()
        self.capture([self.event(2, "disconnect", {"reason": "TEST_DISCONNECT"})])
        with self.assertRaisesRegex(ValueError, "SUPERSEDED"):
            self.submit(report=report)
        self.assertEqual(self.stored(), [])

    def test_queued_observation_superseded_before_worker_never_reaches_model(self):
        self.submit()
        self.assertEqual(len(context(self.stored(), as_of=datetime.now(UTC).isoformat(), universe=["AAA"])["evidence"]), 1)
        self.capture([self.event(2, "disconnect", {"reason": "TEST_DISCONNECT"})])
        with patch("atlaspm.research.unified_alpha_ai.build_opener", side_effect=AssertionError("No stale model input")):
            result = alpha_inbox.run_once(universe=["AAA"], model="test-only-model")
        self.assertEqual(result["status"], "NO_TRADE")
        with closing(alpha_inbox.connect(alpha_inbox.PATH)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 1)

    def test_update_during_inference_cannot_publish_candidate(self):
        self.submit()
        def interrupted_inference(rows, *, as_of, universe, **_):
            snapshot = context(rows, as_of=as_of, universe=universe)
            candidates = validate_output({"opportunities": [{"symbol": "AAA", "action": "LONG",
                "evidence_ids": [rows[0]["evidence_id"]], "reason": "TEST ONLY", "valid_seconds": 30}]}, snapshot)
            self.capture([self.event(2, "disconnect", {"reason": "TEST_DISCONNECT"})])
            return {**FLAGS, "status": "CANDIDATES", "opportunities": candidates}
        result = alpha_inbox.run_once(universe=["AAA"], model="test-only-model", inference=interrupted_inference)
        self.assertEqual(result["status"], "NO_TRADE")
        self.assertEqual(result["opportunities"], [])
        with closing(alpha_inbox.connect(alpha_inbox.PATH)) as con:
            self.assertEqual(json.loads(con.execute("SELECT body FROM decisions").fetchone()[0])["opportunities"], [])

    def cached_candidate(self):
        self.submit()
        def inference(rows, *, as_of, universe, **_):
            snapshot = context(rows, as_of=as_of, universe=universe)
            candidates = validate_output({"opportunities": [{"symbol": "AAA", "action": "LONG",
                "evidence_ids": [rows[0]["evidence_id"]], "reason": "TEST ONLY", "valid_seconds": 30}]}, snapshot)
            return {**FLAGS, "status": "CANDIDATES", "opportunities": candidates}
        result = alpha_inbox.run_once(universe=["AAA"], model="test-only-model", inference=inference)
        self.assertEqual(result["status"], "CANDIDATES")
        return result

    def test_disconnect_after_initial_context_cannot_escape_through_cache_hit(self):
        self.cached_candidate()
        changed = []
        def interleaved_context(rows, **kwargs):
            snapshot = context(rows, **kwargs)
            if rows and not changed:
                changed.append(True)
                self.capture([self.event(2, "disconnect", {"reason": "TEST_CONCURRENT_DISCONNECT"})])
            return snapshot
        with patch.object(alpha_inbox, "context", side_effect=interleaved_context):
            result = alpha_inbox.run_once(universe=["AAA"], model="test-only-model",
                inference=lambda *a, **kw: self.fail("Cache hit should not start new inference"))
        self.assertEqual(changed, [True])
        self.assertEqual(result["status"], "NO_TRADE")
        self.assertEqual(result["opportunities"], [])
        with closing(alpha_inbox.connect(alpha_inbox.PATH)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM worker_claims").fetchone()[0], 0)

    def test_candidate_expiring_after_cache_lookup_is_not_returned(self):
        candidate = self.cached_candidate()["opportunities"][0]
        started = datetime.now(UTC)
        finished = datetime.fromisoformat(candidate["expires_at"])+timedelta(microseconds=1)
        with patch.object(alpha_inbox, "datetime") as worker_clock, patch("atlaspm.research.unified_alpha_ai.datetime") as context_clock:
            worker_clock.now.side_effect = [started, finished]
            context_clock.now.return_value = finished
            result = alpha_inbox.run_once(universe=["AAA"], model="test-only-model",
                inference=lambda *a, **kw: self.fail("Cache hit should not start new inference"))
        self.assertEqual(result["status"], "NO_TRADE")
        self.assertEqual(result["opportunities"], [])

    def test_expired_observation_cannot_be_revived_by_historical_context(self):
        self.submit()
        rows = self.stored()
        old_cutoff = datetime.now(UTC).isoformat()
        later = datetime.now(UTC)+timedelta(seconds=70)
        with patch.object(submission, "datetime") as clock:
            clock.now.return_value = later
            snapshot = context(rows, as_of=old_cutoff, universe=["AAA"])
        self.assertEqual(snapshot["evidence"], [])
        self.assertEqual(snapshot["omitted"], 1)

    def test_relaxed_freshness_budget_cannot_renew_expired_inbox_receipt(self):
        first = self.submit()
        report = self.preview(max_age_seconds=120)
        later = datetime.now(UTC)+timedelta(seconds=70)
        with patch.object(submission, "datetime") as submission_clock, patch.object(alpha_inbox, "datetime") as inbox_clock:
            submission_clock.now.return_value = later
            inbox_clock.now.return_value = later
            result = self.submit(report=report, max_age_seconds=120)
        self.assertEqual(result["evidence_id"], first["evidence_id"])
        self.assertEqual(result["expires_at"], first["expires_at"])
        self.assertFalse(result["inbox_evidence_current"])
        self.assertEqual(result["central_decision_status"], "EXPIRED_WITHOUT_RENEWAL")
        self.assertEqual(len(self.stored()), 1)

    def test_identity_source_changes_after_enqueue_are_filtered(self):
        self.submit()
        Path(self.claims[0]["evidence_path"]).write_text("CHANGED TEST IDENTITY")
        self.assertEqual(context(self.stored(), as_of=datetime.now(UTC).isoformat(), universe=["AAA"])["evidence"], [])

    def test_identity_retraction_after_enqueue_is_filtered(self):
        self.submit()
        self.write_claims([{**row, "known_date": (self.base-timedelta(days=1)).date().isoformat(),
                            "state": "RETRACTED", "payload": None} for row in self.claims])
        self.assertEqual(context(self.stored(), as_of=datetime.now(UTC).isoformat(), universe=["AAA"])["evidence"], [])

    def test_context_recomputes_metrics_even_when_outer_evidence_digest_is_valid(self):
        self.submit()
        row = self.stored()[0]
        observation = json.loads(row["text"])
        observation["book_metrics"]["best_bid"] = 999
        row["text"] = json.dumps(observation)
        row["evidence_id"] = _digest({key: value for key, value in row.items() if key != "evidence_id"})
        self.assertEqual(context([row], as_of=datetime.now(UTC).isoformat(), universe=["AAA"])["evidence"], [])

    def test_duplicate_receipt_rejects_corrupt_existing_evidence(self):
        self.submit()
        with closing(alpha_inbox.connect(alpha_inbox.PATH)) as con, con:
            body = json.loads(con.execute("SELECT body FROM evidence").fetchone()[0])
            body["text"] = "CORRUPTED RECEIPT"
            con.execute("UPDATE evidence SET body=?", (json.dumps(body),))
        with self.assertRaisesRegex(ValueError, "RECEIPT_DIGEST_MISMATCH"):
            self.submit()

    def test_future_observation_cutoff_is_rejected(self):
        self.params["as_of"] = (datetime.now(UTC)+timedelta(seconds=10)).isoformat()
        with self.assertRaisesRegex(ValueError, "FUTURE_CUTOFF"):
            self.submit()
        self.assertEqual(self.stored(), [])

    def test_local_ai_and_retention_rights_are_required_and_rechecked_at_write(self):
        report = self.preview()
        with patch.dict(os.environ, {"ATLASPM_IBKR_LOCAL_AI_RIGHTS": "0"}):
            with self.assertRaisesRegex(ValueError, "Local AI"):
                self.submit(report=report)
        original = submission.local_rights
        def revoke(*args, **kwargs):
            result = original(*args, **kwargs)
            os.environ["ATLASPM_IBKR_MARKET_DATA_RIGHTS_RETENTION"] = "0"
            return result
        with patch.object(submission, "local_rights", side_effect=revoke):
            with self.assertRaisesRegex(ValueError, "retention"):
                self.submit(report=report)
        self.assertEqual(self.stored(), [])

    def test_revocation_after_submit_blocks_existing_worker_before_inference(self):
        self.submit()
        with patch.dict(os.environ, {"ATLASPM_IBKR_LOCAL_AI_RIGHTS": "0"}):
            with self.assertRaisesRegex(ValueError, "Local AI"):
                alpha_inbox.run_once(universe=["AAA"], model="test-only-model",
                    inference=lambda *a, **kw: self.fail("Revoked input reached inference"))

    def test_dated_identity_retraction_is_rejected(self):
        report = self.preview()
        rows = [{**row, "known_date": (self.base-timedelta(days=1)).date().isoformat(),
                 "state": "RETRACTED", "payload": None} for row in self.claims]
        self.write_claims(rows)
        with self.assertRaisesRegex(ValueError, "DATED_IDENTITY"):
            self.submit(report=report)
        self.assertEqual(self.stored(), [])

    def test_synthetic_and_option_delivery_remain_report_only(self):
        self.capture([self.event(1)], stream_id="synthetic-stream", provider="synthetic",
                     synthetic_fixture=True, security_id="SYN:BOOK")
        with self.assertRaisesRegex(ValueError, "RETAINED_EQUITY_IDENTITY"):
            self.preview(stream_id="synthetic-stream", as_of=datetime.now(UTC).isoformat())
        self.capture([self.event(1)], stream_id="option-stream", asset_type="option", quantity_unit="contracts")
        with self.assertRaisesRegex(ValueError, "RETAINED_EQUITY_IDENTITY"):
            self.preview(stream_id="option-stream", as_of=datetime.now(UTC).isoformat())

    def test_system_research_explicit_submit_uses_existing_inbox_without_model_call(self):
        setup()
        config = Path("local_data/atlaspm.toml")
        config.write_text(config.read_text().replace("ibkr = false", "ibkr = true"))
        request = Path("local_data/submit.json")
        request.write_text(json.dumps({"route": "microstructure_submit", **self.params,
            "security_id": "conid:900001", "expected_sha256": self.preview()["report_sha256"]}))
        out, error = io.StringIO(), io.StringIO()
        with patch("atlaspm.research.alpha_inbox.decide", side_effect=AssertionError("No automatic inference")), redirect_stdout(out), redirect_stderr(error):
            code = main(["system", "research", "--file", str(request)])
        self.assertEqual(code, 0, out.getvalue()+error.getvalue())
        self.assertEqual(json.loads(out.getvalue())["inbox_rows_inserted"], 1)


if __name__ == "__main__":
    unittest.main()
