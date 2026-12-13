"""Unified CLI routes call existing business paths without opening admission."""
from contextlib import chdir, redirect_stdout, redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.cli import main
from atlaspm.framework import system_runtime


class SystemRouteTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = chdir(temp.name)
        self.directory.__enter__()
        self.addCleanup(self.directory.__exit__, None, None, None)
        system_runtime.setup()

    def invoke(self, *args, expected=0):
        out, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(errors):
            code = main(["system", *args])
        self.assertEqual(code, expected, errors.getvalue() + out.getvalue())
        return json.loads(out.getvalue()) if out.getvalue().strip() else errors.getvalue()

    def write(self, name, data):
        path = Path("local_data") / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def test_read_only_routes_and_output_do_not_claim_connections(self):
        report = self.invoke("research")
        self.assertEqual(report["schema"], "atlaspm_current_research_v1")
        self.assertFalse(report["current_provider_connection_verified"])
        status = self.invoke("status", "--output", "local_data/status.json")
        self.assertTrue({"research", "train", "backtest", "paper", "data-sync"} <= set(status["routes"]))
        self.assertTrue(Path("local_data/status.json").is_file())
        self.assertFalse(status["routes"]["paper"]["order_submission"])

    def test_local_fundamentals_are_marked_unverified_and_not_ingested(self):
        data = self.write("companyfacts.json", {"cik": 1, "facts": {"us-gaap": {}}})
        request = self.write("research.json", {"route": "fundamentals", "companyfacts": data,
            "symbol": "AAA", "cik": "0000000001", "as_of": "2025-01-01T00:00:00Z"})
        with patch("atlaspm.research.alpha_inbox.ingest", side_effect=AssertionError("local data promoted")):
            report = self.invoke("research", "--file", request)
        self.assertEqual(report["schema"], "atlaspm_fundamental_research_v1")
        self.assertEqual(report["input_origin"], "local_file_not_authenticated_sec_response")
        self.assertFalse(report["live_execution_enabled"])

    def test_data_sync_calls_only_configured_sources_once_without_ai(self):
        path = Path("local_data/atlaspm.toml")
        text = path.read_text(encoding="utf-8").replace("treasury = false", "treasury = true")
        path.write_text(text, encoding="utf-8")
        with patch("atlaspm.research.alpha_sources.treasury_once", return_value=2) as source:
            self.invoke("data-sync", expected=2)
            source.assert_not_called()
            report = self.invoke("data-sync", "--allow-network")
        source.assert_called_once_with()
        self.assertEqual(report["cycles_completed"], 1)
        self.assertEqual(set(report["services"]), {"treasury"})
        self.assertFalse(report["local_ai_enabled"])

    def test_source_panel_export_retains_review_requirement_and_blocks_fixture_override(self):
        data = {"route": "training_panel", "source": "sqlite", "start": "2024-01-01",
                "end": "2024-02-01", "symbols": ["AAA"], "features": ["mom_5d"],
                "availability_csv": "local_data/receipts.csv", "output": "local_data/panel.json"}
        path = self.write("export.json", data)
        with patch("atlaspm.research.reviewed_export.export_gateway_panel", return_value={
                "status": "REVIEWED_PANEL_PREPARED_APPROVAL_REQUIRED", "training_data_authorized": False}) as export:
            result = self.invoke("research", "--file", path)
            self.write("export.json", {**data, "test_fixture": False})
            self.invoke("research", "--file", path, expected=2)
        export.assert_called_once_with(**{k: v for k, v in data.items() if k != "route"})
        self.assertFalse(result["training_data_authorized"])

    def test_backtest_panel_cannot_downgrade_to_training_or_override_origin(self):
        data = {"route": "backtest_panel", "source": "hf", "start": "2020-01-02", "end": "2020-01-31",
                "symbols": ["AAA", "BBB"], "features": ["intraday_return"],
                "availability_csv": "local_data/receipts.csv", "output": "local_data/panel.json",
                "backtest_scope": "local_data/replay_scope.json"}
        self.assertIn("backtest_panel", self.invoke("status")["routes"]["research"]["file_routes"])
        with patch("atlaspm.research.reviewed_export.export_gateway_panel", return_value={
                "status": "BACKTEST_PANEL_PREPARED_APPROVAL_REQUIRED", "formal_backtest_authorized": False}) as export:
            result = self.invoke("research", "--file", self.write("export.json", data))
            for bad in ({"source": "sqlite"}, {"test_fixture": True}, {"route": "training_panel"},
                        {"backtest_scope": None}, {"backtest_scope": ""}, {"approved_for_backtest": True}):
                self.invoke("research", "--file", self.write("export.json", {**data, **bad}), expected=2)
        export.assert_called_once_with(**{k: v for k, v in data.items() if k != "route"})
        self.assertFalse(result["formal_backtest_authorized"])

    def test_exploratory_backtest_uses_existing_walk_forward_and_preserves_formal_gate(self):
        root = Path(__file__).resolve().parents[2]
        prices = Path("local_data/prices.csv")
        prices.write_text((root / "examples/synthetic_prices.csv").read_text(), encoding="utf-8")
        request = self.write("backtest.json", {"prices_file": str(prices),
            "configuration": {"lookback_days": 40, "rebalance_days": 20}})
        self.invoke("backtest", "--file", request, expected=2)
        result = self.invoke("backtest", "--exploratory", "--file", request)
        self.assertEqual(result["status"], "EXPLORATORY_BACKTEST_COMPLETE")
        self.assertIn("strategy", result)
        self.assertFalse(result["approved_for_backtest"])

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "optional numerical training dependency")
    def test_explicit_synthetic_request_trains_and_registers_existing_artifacts(self):
        from atlaspm.research.training_benchmark import sessions
        payload = {"mode": "synthetic", "synthetic_fixture": True,
                   "feature_names": ["momentum", "variation"], "sessions": list(sessions(32, 4))}
        path = self.write("training.json", {"payload": payload, "configuration": {
            "horizon": 1, "minimum_train_sessions": 5, "test_sessions": 3, "array_budget_mib": 1}})
        result = self.invoke("train", "--synthetic", "--file", path)
        self.assertEqual(result["status"], "SYNTHETIC_TRAINING_COMPLETE")
        self.assertEqual(len(result["research_run_id"]), 64)
        self.assertFalse(result["approved_for_model_training"])

    def test_reviewed_training_keeps_exact_request_and_blocks_implicit_admission(self):
        with patch("atlaspm.research.reviewed_training.train_reviewed", return_value={
            "training_data_authorized": True, "live_execution_enabled": False,
            "research_run_id": "r", "predictions": []}) as train:
            self.invoke("train", expected=2)
            train.assert_not_called()
            result = self.invoke("train", "--request-id", "a" * 64, "--registry", "local_data/custom.sqlite3")
            self.invoke("train", "--request-id", "a" * 64, "--synthetic", expected=2)
        train.assert_called_once_with(registry_path="local_data/custom.sqlite3", request_id="a" * 64)
        self.assertEqual(result["status"], "REVIEWED_TRAINING_COMPLETE")
        self.assertNotIn("predictions", result)
        self.assertFalse(result["live_execution_enabled"])

    def test_true_reviewed_training_cannot_run_with_missing_approval(self):
        error = self.invoke("train", "--request-id", "b" * 64, expected=2)
        self.assertIn("AtlasPM error:", error)
        self.assertNotIn("REVIEWED_TRAINING_COMPLETE", error)

    @unittest.skipUnless(importlib.util.find_spec("numpy") and importlib.util.find_spec("scipy"), "optional portfolio dependencies")
    def test_synthetic_training_replay_and_paper_are_actual_connected_paths(self):
        trained = self.invoke("train", "--synthetic")
        self.assertEqual(trained["decision"], "SYNTHETIC_TRAINED_EVENT_TO_FEEDBACK_COMPLETE")
        self.assertTrue(trained["trained_model_used"])
        self.assertTrue(Path("local_data/research_registry.sqlite3").is_file())
        backtest = self.invoke("backtest", "--synthetic")
        self.assertEqual(backtest["status"], "SYNTHETIC_BACKTEST_COMPLETE")
        self.assertTrue(backtest["simulation"]["orders"])
        paper = self.invoke("paper", "--synthetic")
        self.assertEqual(paper["decision"], "SYNTHETIC_EVENT_TO_FLAT_COMPLETE")
        self.assertTrue(paper["attribution"]["reconciled"])
        self.assertFalse(paper["broker_side_effects"])

    @unittest.skipUnless(importlib.util.find_spec("scipy"), "optional portfolio optimizer")
    def test_explicit_cash_only_paper_reaches_entry_settlement_and_risk_refusal(self):
        from atlaspm.testing_fixtures import cash_entry
        payload = cash_entry()
        path = self.write("entry.json", payload)
        report = self.invoke("paper", "--synthetic", "--file", path)
        self.assertEqual(report["decision"], "SYNTHETIC_EVENT_TO_FLAT_COMPLETE")
        self.assertFalse(report["broker_side_effects"])
        self.assertEqual(report["exit_oms"]["account_replay"]["positions"], [])
        self.assertEqual(len(report["entry"]["portfolio"]["paper_oms"]["fill_records"]), 2)
        payload["new_positions"]["AAA"]["mark_price"] = 200
        self.write("entry.json", payload)
        blocked = self.invoke("paper", "--synthetic", "--file", path, expected=1)
        self.assertEqual(blocked["decision"], "ENTRY_BLOCKED")
        self.assertIn("DIGEST", blocked["reason"])

    def test_formal_backtest_and_broker_defaults_stay_closed(self):
        with patch("atlaspm.framework.orchestrator.paper_runtime_cycle", side_effect=AssertionError("broker called")):
            self.invoke("paper", expected=2)
            self.invoke("paper", "--allow-network", expected=2)
        self.invoke("backtest", expected=2)
        for args in (("paper", "--synthetic", "--allow-network"),
                     ("train", "--synthetic", "--exploratory"),
                     ("doctor", "--cycles", "0"), ("research", "--output", "outside.json"),
                     ("research", "--file", "local_data/request.json", "--output", "local_data/request.json"),
                     ("backtest", "--synthetic", "--output", "local_data/runs/system.continuous.json")):
            self.invoke(*args, expected=2)

    def test_explicit_read_only_paper_reuses_existing_dedicated_runtime(self):
        plan = self.write("market.json", {"assets": {"AAA": "stock"}, "available_lines": 1,
            "selection": "reviewed_rotation", "move_threshold": .01, "enqueue_events": False})
        with patch("atlaspm.framework.orchestrator.paper_runtime_cycle", return_value={
                "status": "PAPER_RUNTIME_CYCLE_COMPLETED", "trade_authorized": False}) as cycle:
            result = self.invoke("paper", "--file", plan, "--allow-network", "--dedicated-session",
                                 "--cycles", "1", "--interval", "65")
        self.assertEqual(cycle.call_count, 1)
        self.assertFalse(result["order_submission_enabled"])
        self.assertEqual(result["cycles_completed"], 1)

    def test_pause_blocks_business_routes_and_resume_does_not_grant_permissions(self):
        self.invoke("takeover")
        for action in ("research", "train", "backtest", "paper"):
            report = self.invoke(action, expected=1)
            self.assertEqual(report["status"], "PAUSED")
        resumed = self.invoke("resume")
        self.assertFalse(resumed["live_execution_enabled"])


if __name__ == "__main__":
    unittest.main()
