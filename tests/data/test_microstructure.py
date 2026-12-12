"""Synthetic-only delivery tests exercise actual SQLite, gateway and CLI paths."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, closing, redirect_stdout, redirect_stderr
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.cli import main
from atlaspm.data import market_db, microstructure as m, unified
from atlaspm.data.infrastructure import inspect
from atlaspm.research.liquidity_research import review


class MicrostructureTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        ctx = chdir(temp.name)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        Path("local_data").mkdir()
        self.base = datetime.now(UTC)-timedelta(seconds=10)
        self.spec = {"schema": "atlaspm_microstructure_delivery_v1", "provider": "synthetic",
            "synthetic_fixture": True, "security_id": "SYN:BOOK", "conid": 123,
            "asset_type": "stock", "currency": "USD", "quantity_unit": "shares",
            "price_unit": "currency_per_unit", "stream_id": "test-book", "session_id": "capture-1",
            "stream_kind": "depth", "sequence_basis": "collector_local", "event_time_basis": "not_provided",
            "max_depth": 2, "input_sha256": "0"*64, "format": "jsonl"}
        with closing(market_db.connect(market_db.DB_PATH)) as con:
            con.execute("INSERT INTO equity_daily VALUES ('KEEP','2025-01-01',100,'synthetic')")
            con.commit()

    def cutoff(self):
        return (datetime.now(UTC)+timedelta(seconds=1)).isoformat()

    def level(self, price, size=10):
        return {"price": price, "size": size, "venue": "TEST"}

    def event(self, sequence, kind="snapshot", data=None):
        if data is None:
            data = {"bids": [self.level(100), self.level(99)], "asks": [self.level(102), self.level(103)]}
        return {"sequence": sequence, "kind": kind, "event_at": None,
                "received_at": (self.base+timedelta(microseconds=sequence)).isoformat(), "data": data}

    def files(self, events, *, name="capture", spec=None, fmt="jsonl"):
        spec = deepcopy(spec or self.spec)
        spec["format"] = fmt
        data = Path("local_data")/(name+"."+fmt)
        if fmt == "jsonl":
            data.write_text("".join(json.dumps(e)+"\n" for e in events), encoding="utf-8")
        else:
            with data.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=("sequence", "event_at", "received_at", "kind", "data"))
                writer.writeheader()
                for event in events:
                    writer.writerow({**event, "data": json.dumps(event["data"])})
        spec["input_sha256"] = sha256(data.read_bytes()).hexdigest()
        manifest = Path("local_data")/(name+".manifest.json")
        manifest.write_text(json.dumps(spec), encoding="utf-8")
        return data, manifest

    def load(self, events, **kwargs):
        return m.ingest(*self.files(events, **kwargs))

    def query(self, **kwargs):
        return unified.read_microstructure("depth_events", stream_id="test-book", as_of=self.cutoff(), **kwargs)

    def count(self):
        with closing(market_db.connect(market_db.DB_PATH)) as con:
            return con.execute("SELECT COUNT(*) FROM microstructure_events").fetchone()[0]

    def test_snapshot_positional_updates_delete_and_truncation(self):
        self.load([self.event(1), self.event(2, "insert", {"side": "bid", "position": 0, **self.level(101)}),
                   self.event(3, "update", {"side": "ask", "position": 0, **self.level(102.5, 20)}),
                   self.event(4, "delete", {"side": "bid", "position": 1})])
        result = self.query()
        self.assertTrue(result["book"]["book_valid"])
        self.assertEqual([x["price"] for x in result["book"]["bids"]], [101])
        self.assertEqual(result["book"]["asks"][0]["size"], 20)
        self.assertIsNone(result["events"][0]["event_at"])
        self.assertFalse(result["live_wire_connected"])
        self.assertFalse(result["point_in_time_verified"])

    def test_duplicate_delivery_and_overlapping_chunks_are_idempotent(self):
        files = self.files([self.event(1), self.event(2, "delete", {"side": "bid", "position": 1})])
        first = m.ingest(*files)
        self.assertEqual(m.ingest(*files)["status"], "DELIVERY_ALREADY_RETAINED")
        overlap = self.load([self.event(2, "delete", {"side": "bid", "position": 1}), self.event(3)], name="next")
        self.assertEqual((overlap["rows_inserted"], overlap["duplicates"]), (1, 1))
        self.assertEqual(first["rows_inserted"], 2)
        self.assertEqual(self.count(), 3)

    def test_concurrent_same_delivery_is_duplicate_safe(self):
        files = self.files([self.event(1)])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: m.ingest(*files), range(2)))
        self.assertEqual(sum(r["rows_inserted"] for r in results), 1)
        self.assertEqual(self.count(), 1)

    def test_sequence_conflict_rolls_back_new_preceding_row(self):
        self.load([self.event(1)])
        conflict = self.event(1)
        conflict["data"]["bids"][0]["size"] = 999
        with self.assertRaisesRegex(ValueError, "CONTENT_CONFLICT"):
            self.load([self.event(2), conflict], name="bad")
        self.assertEqual(self.count(), 1)

    def test_gap_and_disconnect_require_new_snapshot(self):
        delta = {"side": "bid", "position": 0, **self.level(101)}
        self.load([self.event(1), self.event(3, "update", delta)])
        page = self.query()
        self.assertFalse(page["book"]["book_valid"])
        self.assertEqual(page["events"][-1]["quality"], ["SEQUENCE_GAP", "REQUIRES_BASELINE"])
        self.load([self.event(4)], name="resync")
        self.assertTrue(self.query()["book"]["book_valid"])
        self.load([self.event(5, "disconnect", {"reason": "transport_lost"}), self.event(6, "insert", delta)], name="lost")
        self.assertFalse(self.query()["book"]["book_valid"])
        self.load([self.event(7, "reset", {"reason": "IBKR_317"}), self.event(8)], name="recovered")
        self.assertTrue(self.query()["book"]["book_valid"])

    def test_crossed_book_and_bad_position_do_not_expose_book_metrics(self):
        self.load([self.event(1), self.event(2, "update", {"side": "ask", "position": 0, **self.level(99)})])
        report = review(dataset="depth_events", stream_id="test-book", as_of=self.cutoff())
        self.assertIsNone(report["book_metrics"])
        self.assertEqual(report["quality_counts"]["CROSSED_BOOK"], 1)
        self.assertFalse(report["numeric_eligible"])
        self.load([self.event(3), self.event(4, "delete", {"side": "bid", "position": 1}),
                   self.event(5, "delete", {"side": "bid", "position": 1})], name="position")
        self.assertFalse(self.query()["book"]["book_valid"])

    def test_negative_or_nonfinite_prices_are_rejected_atomically(self):
        for price in (-1, float("nan")):
            bad = self.event(2)
            bad["data"]["asks"][0]["price"] = price
            with self.assertRaises(ValueError):
                self.load([self.event(1), bad])
            self.assertEqual(self.count(), 0)

    def test_receipt_regression_and_future_receipt_are_rejected(self):
        for value in (self.base.isoformat(), (datetime.now(UTC)+timedelta(hours=1)).isoformat()):
            bad = self.event(2)
            bad["received_at"] = value
            with self.assertRaisesRegex(ValueError, "RECEIPT"):
                self.load([self.event(1), bad])
            self.assertEqual(self.count(), 0)

    def test_scope_cannot_change_identity_session_or_sequence_basis(self):
        self.load([self.event(1)])
        for key, value in (("conid", 456), ("session_id", "different"), ("sequence_basis", "exchange")):
            spec = {**self.spec, key: value}
            with self.assertRaises(ValueError):
                self.load([self.event(2)], name="wrong", spec=spec)
        self.assertEqual(self.count(), 1)

    def test_import_time_cutoff_blocks_backdated_file_availability(self):
        self.load([self.event(1)])
        old = (self.base+timedelta(seconds=1)).isoformat()
        page = unified.read_microstructure("depth_events", stream_id="test-book", as_of=old)
        self.assertEqual(page["events"], [])
        self.assertFalse(page["book"]["book_valid"])
        with self.assertRaises(unified.AdmissionDenied):
            self.query(purpose="training")
        with self.assertRaisesRegex(unified.DataUnavailable, "read_microstructure"):
            list(unified.iter_batches("depth_events", start="2025-01-01", end="2025-01-02", purpose="exploratory"))

    def test_incremental_pages_reconstruct_at_page_end_and_label_delta_baseline(self):
        self.load([self.event(1), self.event(2, "delete", {"side": "bid", "position": 1}), self.event(3)])
        first = self.query(limit=1)
        second = self.query(after_id=first["next_after_id"], limit=1)
        self.assertTrue(first["has_more"])
        self.assertTrue(second["events_require_prior_baseline"])
        self.assertEqual(len(second["book"]["bids"]), 1)
        self.assertEqual(second["book"]["at_event_id"], second["events"][0]["id"])
        self.assertEqual(second["book"]["replayed_rows"], 2)

    def test_csv_trades_produce_observed_vwap_and_keep_fixture_provenance(self):
        spec = {**self.spec, "stream_id": "trades", "stream_kind": "ticks", "event_time_basis": "source_reported"}
        rows = [self.event(i, "trade", {"price": price, "size": size, "venue": "TEST", "trade_type": "Last"})
                for i, price, size in ((1, 100, 10), (2, 102, 30))]
        for event in rows:
            event["event_at"] = self.base.isoformat()
        self.load(rows, spec=spec, fmt="csv")
        report = review(dataset="trade_ticks", stream_id="trades", as_of=self.cutoff())
        self.assertEqual(report["trade_metrics"]["observed_vwap"], 101.5)
        self.assertEqual(report["trade_metrics"]["observed_quantity"], 40)
        self.assertTrue(report["synthetic_fixture"])
        self.assertFalse(report["research_contract"]["numeric_eligible"])
        self.assertFalse(report["research_contract"]["data_complete"])

    def test_row_storage_and_wal_budgets_preserve_existing_data(self):
        files = self.files([self.event(1), self.event(2)])
        for limits in ({"max_rows": 1}, {"max_stored_rows": 1}, {"max_bytes": 10}, {"max_database_bytes": 1024**2}):
            with self.subTest(limits=limits), self.assertRaisesRegex(ValueError, "BUDGET"):
                m.ingest(*files, **limits)
            self.assertEqual(self.count(), 0)
        with patch.object(m, "_disk_bytes", return_value=512*1024**2):
            with self.assertRaisesRegex(ValueError, "DATABASE_BYTE_BUDGET"):
                m.ingest(*files)
        with closing(market_db.connect(market_db.DB_PATH)) as con:
            self.assertEqual(con.execute("SELECT adjusted_close FROM equity_daily WHERE symbol='KEEP'").fetchone(), (100.0,))

    def test_changed_file_and_wrong_hash_roll_back(self):
        files = self.files([self.event(1)])
        # The manifest and both before/after reads would see the original.
        # Simulate a producer briefly presenting different, valid rows to the
        # parser. Those rows must never be published under the original hash.
        original_bytes = files[0].read_bytes()
        alternate = original_bytes.replace(b'"size": 10', b'"size": 77')
        self.assertNotEqual(alternate, original_bytes)
        open_file = Path.open
        capture_path = files[0].resolve()
        reads = 0

        def capture_version(path, *args, **kwargs):
            nonlocal reads
            if path.resolve() == capture_path and args == ("rb",):
                reads += 1
                if reads == 2:
                    return io.BytesIO(alternate)
            return open_file(path, *args, **kwargs)

        with patch.object(Path, "open", capture_version):
            with self.assertRaisesRegex(ValueError, "CHANGED_DURING_IMPORT"):
                m.ingest(*files)
        with closing(market_db.connect(market_db.DB_PATH)) as con:
            for table in ("microstructure_events", "microstructure_deliveries", "microstructure_streams"):
                self.assertEqual(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(files[0].read_bytes(), original_bytes)
        files[0].write_text("{}\n")
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            m.ingest(*files)

    def test_operator_rights_and_retention_required_without_independent_entitlement_claim(self):
        spec = {**self.spec, "provider": "ibkr", "synthetic_fixture": False, "security_id": "conid:123"}
        files = self.files([self.event(1)], spec=spec)
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "RIGHTS"):
                m.ingest(*files)
        env = {"ATLASPM_IBKR_MARKET_DATA_RIGHTS": "test-reference", "ATLASPM_IBKR_MARKET_DATA_RIGHTS_RETENTION": "1"}
        with patch.dict("os.environ", env, clear=True):
            result = m.ingest(*files)
            self.assertEqual(result["rights_status"], "operator_attested_not_independently_verified")
            self.assertFalse(self.query()["identity_independently_verified"])
        with patch.dict("os.environ", {**env, "ATLASPM_IBKR_MARKET_DATA_RIGHTS": "other"}, clear=True):
            with self.assertRaisesRegex(ValueError, "RIGHTS_SCOPE_CHANGED"):
                self.query()

    def test_main_cli_import_query_and_system_research_are_connected(self):
        from atlaspm.framework.system_runtime import setup
        setup()
        files = self.files([self.event(1)])
        def invoke(args):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(args)
            self.assertEqual(code, 0, stdout.getvalue()+stderr.getvalue())
            return json.loads(stdout.getvalue())
        loaded = invoke(["market-db", "microstructure-import", "--file", str(files[0]), "--manifest", str(files[1])])
        self.assertEqual(loaded["rows_inserted"], 1)
        page = invoke(["market-db", "microstructure-query", "--dataset", "depth_events", "--stream-id", "test-book", "--as-of", self.cutoff()])
        self.assertTrue(page["book"]["book_valid"])
        request = Path("local_data/liquidity-request.json")
        request.write_text(json.dumps({"route": "microstructure", "dataset": "depth_events", "stream_id": "test-book", "as_of": self.cutoff()}))
        result = invoke(["system", "research", "--file", str(request)])
        self.assertEqual(result["book_metrics"]["spread"], 2)
        self.assertFalse(result["live_execution_enabled"])
        self.assertIn("microstructure", invoke(["system", "status"])["routes"]["research"]["file_routes"])
        inventory = {row["dataset"]: row for row in inspect()["datasets"]}
        self.assertEqual(inventory["depth_events"]["status"], "TABLE_SCHEMA_PRESENT")

    def test_zero_quantity_best_level_has_no_liquidity_metrics(self):
        snapshot = self.event(1)
        snapshot["data"]["bids"][0]["size"] = 0
        self.load([snapshot])
        page = self.query()
        self.assertFalse(page["book"]["book_valid"])
        self.assertIn("EMPTY_SIZE_BEST_LEVEL", page["events"][0]["quality"])
        result = review(dataset="depth_events", stream_id="test-book", as_of=self.cutoff())
        self.assertIsNone(result["book_metrics"])
        self.assertFalse(result["numeric_eligible"])

    def test_sql_shadow_column_corruption_cannot_bypass_query_or_replay(self):
        self.load([self.event(1)])
        for column, bad in (("sequence", 99), ("event_at_us", 1), ("received_at_us", 1),
                            ("stored_at_us", 1), ("source", "wrong")):
            with self.subTest(column=column):
                with closing(market_db.connect(market_db.DB_PATH)) as con:
                    original = con.execute(f"SELECT {column} FROM microstructure_events WHERE id=1").fetchone()[0]
                    con.execute(f"UPDATE microstructure_events SET {column}=? WHERE id=1", (bad,))
                    con.commit()
                with self.assertRaisesRegex(ValueError, "COLUMNS_MISMATCH"):
                    self.query()
                # Empty next page still reconstructs its preceding snapshot.
                with self.assertRaisesRegex(ValueError, "COLUMNS_MISMATCH"):
                    self.query(after_id=1)
                with closing(market_db.connect(market_db.DB_PATH)) as con:
                    con.execute(f"UPDATE microstructure_events SET {column}=? WHERE id=1", (original,))
                    con.commit()

    def test_reconstructed_metrics_include_snapshot_lineage_outside_delta_page(self):
        baseline = self.load([self.event(1)])
        self.load([self.event(2, "update", {"side": "bid", "position": 0, **self.level(101)})], name="delta")
        result = review(dataset="depth_events", stream_id="test-book", as_of=self.cutoff(), after_id=1)
        self.assertEqual(result["page_rows"], 1)
        self.assertEqual(result["book_metrics"]["spread"], 1)
        self.assertIn(baseline["input_sha256"], result["input_sha256"])
        self.assertEqual(len(result["research_contract"]["contract"]["evidence"]), 2)

    def test_fresh_delta_does_not_refresh_untouched_stale_levels(self):
        old = self.event(1)
        old["received_at"] = (self.base-timedelta(seconds=120)).isoformat()
        self.load([old, self.event(2, "update", {"side": "bid", "position": 0, **self.level(101)})])
        self.assertTrue(self.query()["book"]["book_valid"])
        result = review(dataset="depth_events", stream_id="test-book", as_of=self.cutoff(), max_age_seconds=60)
        self.assertIsNone(result["book_metrics"])

    def test_unknown_source_time_and_identity_cannot_be_relabelled_as_verified(self):
        spec = {**self.spec, "provider": "ibkr", "synthetic_fixture": False, "security_id": "conid:123"}
        with self.assertRaisesRegex(ValueError, "SOURCE_EVENT_TIME_UNAVAILABLE"):
            m.manifest({**spec, "event_time_basis": "source_reported"})
        with self.assertRaisesRegex(ValueError, "CONID_IDENTITY_MISMATCH"):
            m.manifest({**spec, "security_id": "conid:456"})
        with self.assertRaisesRegex(ValueError, "FIXTURE_SCOPE"):
            m.manifest({**spec, "synthetic_fixture": True})

    def test_read_does_not_accept_changed_delivery_identity(self):
        self.load([self.event(1)])
        with closing(market_db.connect(market_db.DB_PATH)) as con:
            value = con.execute("SELECT manifest_json FROM microstructure_deliveries").fetchone()[0]
            manifest = json.loads(value)
            manifest["session_id"] = "different-session"
            con.execute("UPDATE microstructure_deliveries SET manifest_json=?", (json.dumps(manifest),))
            con.commit()
        with self.assertRaisesRegex(ValueError, "DELIVERY_SCOPE_MISMATCH"):
            self.query()


if __name__ == "__main__":
    unittest.main()
