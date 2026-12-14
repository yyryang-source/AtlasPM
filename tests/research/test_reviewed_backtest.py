"""Actual replay/admission tests; all prices and review evidence are fixtures."""
from contextlib import closing, redirect_stdout
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import importlib
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.research import reviewed_backtest as rb, reviewed_training as rt
from atlaspm.research.training_registry import FLAGS, load


@unittest.skipUnless(importlib.util.find_spec("pandas_market_calendars"), "calendar extra required")
class ReviewedBacktestTests(unittest.TestCase):
    def setUp(self):
        Path("local_data").mkdir(exist_ok=True)
        self.tmp = TemporaryDirectory(prefix="reviewed-backtest-fixture-", dir="local_data")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root/"registry.sqlite3"
        self.data = self.root/"replay.json"
        self.panel = {"mode": "reviewed_backtest", "synthetic_fixture": True, "data_origin": "deterministic_test_fixture",
            "providers": ["deterministic_test_fixture"], "feature_names": ["momentum"], "price_adjustment": "unadjusted",
            "universe_known_at": "2019-12-31T16:00:00-05:00", "sectors": {"conid:9001": "fixture", "ISIN:US0000000001": "fixture"}, "sessions": []}
        for i, day in enumerate(("2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07", "2020-01-08", "2020-01-09", "2020-01-10", "2020-01-13")):
            close = day+"T16:00:00-05:00"
            assets = [{"security_id": sid, "source": "deterministic_test_fixture", "observed_at": close, "available_at": close,
                       "open": price, "close": price+1, "volume": 1000000, "features": {"momentum": score}}
                      for sid, price, score in (("conid:9001", 100+2*i, 2.), ("ISIN:US0000000001", 50+i, 1.))]
            self.panel["sessions"].append({"date": day, "open_at": day+"T09:30:00-05:00", "close_at": close, "assets": assets})
        self.config = {"score_feature": "momentum", "initial_cash": 1000., "top_k": 1, "rebalance_sessions": 1,
            "position_lifecycle": {"stop_loss": .1, "take_profit": .3, "max_holding_sessions": 2, "exit_scope": "position"}}
        self.evidence = {}
        for role in rt.EVIDENCE_ROLES:
            target = self.root/(role+".json")
            target.write_text(json.dumps({"fixture": "DETERMINISTIC TEST EVIDENCE ONLY", "role": role}), encoding="utf-8")
            self.evidence[role] = str(target)
        self.save()
        self.env = patch.dict("os.environ", {"ATLASPM_BACKTEST_REVIEWER": "fixture-backtest-reviewer", "ATLASPM_BACKTEST_REVIEW_KEY": "b"*64,
            "ATLASPM_DATA_REVIEWER": "fixture-training-reviewer", "ATLASPM_DATA_REVIEW_KEY": "a"*64})
        self.env.start()
        self.addCleanup(self.env.stop)

    def save(self):
        self.data.write_text(json.dumps(self.panel), encoding="utf-8")
        for role in ("corporate_actions", "delistings"):
            Path(self.evidence[role]).write_text(json.dumps({"role": role, "start": self.panel["sessions"][0]["date"],
                "end": self.panel["sessions"][-1]["date"], "security_ids": sorted(self.panel["sectors"]),
                "assertion": "no_events_in_exact_scope", "events": [], "source_reference": "DETERMINISTIC FIXTURE ONLY, NOT VENDOR CERTIFICATION"}), encoding="utf-8")

    def request(self):
        return rb.request_admission(registry_path=self.db, dataset_path=self.data, config=self.config,
                                    evidence=self.evidence, requester="fixture-researcher")["request_id"]

    def review(self, key, decision="APPROVE"):
        body = rb.review_template(registry_path=self.db, request_id=key, reviewer="fixture-backtest-reviewer", decision=decision,
                                  reason="Reviewed deterministic software fixture only, not external evidence")
        rb.record_review(registry_path=self.db, review=body, signature=rb.sign_review(body))
        return body

    def flat_prices(self):
        self.config.update(fee_bps=0, slippage_bps=0,
            execution_policy={"max_participation": .01, "impact_bps_at_full_participation": 0, "fill_fraction": 1.})
        self.config["position_lifecycle"]["max_holding_sessions"] = 20
        for session in self.panel["sessions"]:
            for asset in session["assets"]:
                asset.update(open=100, close=100)
        return self.panel["sessions"]

    def action(self, kind, index=2, **terms):
        day = self.panel["sessions"][index]["date"]
        event = {"kind": kind, "security_id": "conid:9001", "event_id": kind + "-" + day, "effective_date": day,
                 "available_at": day+"T09:29:59-05:00", **terms}
        if "cash_per_share" in event:
            event.setdefault("currency", "USD")
            event.setdefault("cash_available_at", self.panel["sessions"][4]["open_at"])
        self.panel.setdefault("events", []).append(event)
        return event

    def save_actions(self):
        self.save()
        for role in ("corporate_actions", "delistings"):
            selected = [e for e in self.panel["events"]
                        if (e["kind"] in {"DELISTING", "CASH_MERGER"}) == (role == "delistings")]
            if selected:
                path = Path(self.evidence[role])
                body = json.loads(path.read_text())
                body.update(assertion="complete_events_in_exact_scope", events=selected)
                path.write_text(json.dumps(body), encoding="utf-8")

    def replay_actions(self):
        self.save_actions()
        key = self.request()
        self.review(key)
        return rb.run_reviewed(registry_path=self.db, request_id=key)

    def test_split_adjusts_quantity_lifecycle_and_prior_volume_without_manufacturing_return(self):
        from atlaspm.execution.oms_controls import verify_audit_chain
        sessions = self.flat_prices()
        self.action("SPLIT", new_shares=2, old_shares=1)
        for row in sessions[2:]:
            row["assets"][0].update(open=50, close=50)
        sessions[1]["assets"][0].update(volume=100, features={"momentum": 0})
        out = self.replay_actions()
        sim = out["simulation"]
        self.assertTrue(verify_audit_chain(sim["event_audit"], sim["event_audit_root"]))
        self.assertEqual(sim["event_audit"][0]["shares_after"], 18)
        self.assertEqual(sim["orders"][1]["prior_volume"], 200)
        self.assertEqual(sim["orders"][1]["filled"], 2)
        self.assertEqual(sim["curve"][2]["holdings"]["conid:9001"], 16)
        self.assertEqual(sim["position_exit_latches"], {})
        self.assertEqual(sim["total_return"], 0)
        self.assertEqual(out["performance"]["benchmark_total_return"], 0)
        self.assertEqual(out["performance"]["liquidity"]["partial_orders"], 1)

    def test_reverse_split_requires_explicit_fraction_price_and_preserves_unpaid_cash(self):
        sessions = self.flat_prices()
        self.config["rebalance_sessions"] = 20
        action = self.action("SPLIT", new_shares=1, old_shares=2)
        for row in sessions[2:]:
            row["assets"][0].update(open=200, close=200)
        with self.assertRaisesRegex(ValueError, "FRACTIONAL_CASH_TERMS"):
            self.replay_actions()
        action.update(cash_per_share=180, currency="USD", cash_available_at=sessions[-1]["close_at"])
        out = self.replay_actions()
        sim = out["simulation"]
        self.assertEqual(sim["curve"][-1]["holdings"], {"conid:9001": 4})
        self.assertEqual(sim["curve"][-1]["equity"], 990)
        self.assertEqual(sim["curve"][-1]["settled_cash"], 100)
        self.assertEqual(out["performance"]["pnl"]["corporate_actions"], -10)
        self.assertEqual(sim["outstanding_event_cash"], [{"event_id": action["event_id"], "amount": 90.}])

    def test_dividend_entitlement_lag_and_exit_reference_use_previous_close_shares(self):
        sessions = self.flat_prices()
        self.action("CASH_DIVIDEND", cash_per_share=15, cash_available_at=sessions[3]["close_at"])
        for row in sessions[2:]:
            row["assets"][0].update(open=85, close=85)
        out = self.replay_actions()
        sim = out["simulation"]
        ex = sim["curve"][2]
        self.assertEqual(ex["overnight_pnl"], -135)
        self.assertEqual(ex["corporate_action_pnl"], 135)
        self.assertEqual(ex["unsettled_cash"], 135)
        self.assertEqual(sim["curve"][3]["settled_cash"], 100)
        self.assertEqual(sim["curve"][4]["event_cash_settled"][0]["amount"], 135)
        self.assertEqual(sim["trades"][1]["date"], sessions[4]["date"])
        self.assertEqual(sim["position_exit_latches"], {})
        self.assertEqual(sim["total_return"], 0)
        self.assertEqual(out["performance"]["benchmark_total_return"], 0)

    def test_ex_date_buyer_has_no_entitlement(self):
        self.flat_prices()
        self.action("CASH_DIVIDEND", 1, cash_per_share=1)
        out = self.replay_actions()
        self.assertEqual(out["simulation"]["event_audit"][0]["cash_entitlement"], 0)
        self.assertAlmostEqual(out["performance"]["benchmark_total_return"], .005)

    def test_cash_merger_expires_target_and_settles_without_order_or_early_use(self):
        sessions = self.flat_prices()
        self.action("CASH_MERGER", cash_per_share=80)
        for row in sessions[2:]:
            row["assets"].pop(0)
        out = self.replay_actions()
        sim = out["simulation"]
        self.assertEqual(sim["curve"][2]["holdings"], {})
        self.assertEqual(sim["event_audit"][0]["cancelled_target_weight"], .9)
        self.assertEqual(sim["curve"][2]["equity"], 820)
        self.assertEqual(sim["curve"][2]["unsettled_cash"], 720)
        self.assertEqual(sim["trades"][1]["symbol"], "ISIN:US0000000001")
        self.assertEqual(sim["trades"][1]["date"], sessions[4]["date"])
        self.assertEqual(sim["curve"][4]["unsettled_cash"], 0)
        self.assertAlmostEqual(out["performance"]["benchmark_total_return"], -.1)

    def test_delisting_writeoff_triggers_halt_before_new_buys(self):
        sessions = self.flat_prices()
        self.action("DELISTING", cash_per_share=0)
        for row in sessions[2:]:
            row["assets"].pop(0)
        sim = self.replay_actions()["simulation"]
        self.assertTrue(sim["risk_halt_latched"])
        self.assertEqual(sim["curve"][2]["corporate_action_pnl"], -900)
        self.assertEqual(sim["curve"][2]["equity"], 100)
        self.assertEqual(len(sim["orders"]), 1)
        self.assertEqual(sim["position_lifecycle_audit"][0]["kind"], "OPEN_RISK_HALT")

    def test_listing_is_ranked_only_after_first_observed_close(self):
        sessions = self.flat_prices()
        self.action("LISTING")
        for row in sessions[:2]:
            row["assets"].pop(0)
        out = self.replay_actions()
        sim = out["simulation"]
        self.assertEqual(sim["trades"][0]["symbol"], "ISIN:US0000000001")
        first = next(o for o in sim["orders"] if o["symbol"] == "conid:9001")
        self.assertEqual(first["date"], sessions[3]["date"])
        self.assertEqual(out["performance"]["benchmark_total_return"], 0)

    def test_ticker_change_keeps_one_position_and_rejects_collisions(self):
        sessions = self.flat_prices()
        event = self.action("TICKER_CHANGE", old_symbol="OLD", new_symbol="NEW")
        for i, row in enumerate(sessions):
            row["assets"][0].update(symbol="OLD" if i < 2 else "NEW")
            row["assets"][1].update(symbol="OTHER")
        sim = self.replay_actions()["simulation"]
        self.assertEqual(len(sim["trades"]), 1)
        self.assertEqual(sim["curve"][-1]["holdings"], {"conid:9001": 9})
        sessions[2]["assets"][1]["symbol"] = "NEW"
        with self.assertRaisesRegex(ValueError, "IDENTITY_CONFLICT"):
            rb._dataset(self.panel, self.config)
        event["old_symbol"] = "WRONG"
        with self.assertRaisesRegex(ValueError, "RENAME_HISTORY"):
            rb._dataset(self.panel, self.config)

    def test_actions_require_exact_independent_coverage_and_signature_at_publication(self):
        from atlaspm.engine.replay import replay
        self.flat_prices()
        self.action("CASH_DIVIDEND", cash_per_share=1.)
        self.save()
        with self.assertRaisesRegex(ValueError, "EVENT_EVIDENCE_MISMATCH"):
            self.request()
        self.save_actions()
        path = Path(self.evidence["corporate_actions"])
        original = path.read_bytes()
        changed = json.loads(original)
        changed["events"][0]["cash_per_share"] = True
        path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "EVENT_EVIDENCE_MISMATCH"):
            self.request()
        path.write_bytes(original)
        key = self.request()
        self.review(key)
        kernel = rb._kernel_payload(self.panel, rb.configuration(self.config))
        kernel["sessions"][2]["events"][0]["cash_per_share"] = 5
        with self.assertRaisesRegex(ValueError, "PAYLOAD_MISMATCH"):
            replay(kernel, _reviewed_context=rb.ReviewedReplayContext(self.db, key))
        path.write_bytes(original+b" ")
        with self.assertRaisesRegex(ValueError, "EVIDENCE_CHANGED"):
            rb.run_reviewed(registry_path=self.db, request_id=key)

    def test_action_schema_causality_and_coverage_reject_ambiguous_history(self):
        sessions = self.flat_prices()
        event = self.action("CASH_DIVIDEND", cash_per_share=1)
        original = dict(event)
        for changes, reason in [
            ({"effective_date": "2020-01-04"}, "OUT_OF_SCOPE"),
            ({"available_at": sessions[2]["open_at"]}, "NOT_KNOWN"),
            ({"cash_available_at": sessions[1]["close_at"]}, "CASH_TERMS"),
            ({"cash_per_share": False}, "finite number"),
            ({"currency": "EUR"}, "CASH_TERMS"),
            ({"kind": "STOCK_MERGER"}, "UNSUPPORTED_TERMS"),
            ({"kind": "DELISTING"}, "COVERAGE"),
            ({"unrecognized": 1}, "UNSUPPORTED_TERMS"),
            ({"security_id": "conid:555"}, "OUT_OF_SCOPE"),
        ]:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                self.panel["events"][0] = {**original, **changes}
                rb._dataset(self.panel, self.config)
        self.panel["events"] = [original, {**original, "event_id": "conflict"}]
        with self.assertRaisesRegex(ValueError, "DUPLICATE"):
            rb._dataset(self.panel, self.config)

    def test_dynamic_history_pre_event_prefix_matches_shorter_separately_signed_interval(self):
        sessions = self.flat_prices()
        self.action("DELISTING", 4, cash_per_share=0)
        for row in sessions[4:]:
            row["assets"].pop(0)
        full = self.replay_actions()["simulation"]
        self.panel.pop("events")
        self.panel["sessions"] = sessions[:4]
        self.save()
        key = self.request()
        self.review(key)
        shorter = rb.run_reviewed(registry_path=self.db, request_id=key)["simulation"]
        self.assertEqual(full["curve"][:4], shorter["curve"])
        self.assertEqual(full["risk_audit"][:4], shorter["risk_audit"])

    def test_tail_loss_needs_twenty_returns_and_report_reconciles_to_equity(self):
        import pandas_market_calendars as calendars
        sessions = self.flat_prices()
        for day in calendars.get_calendar("NYSE").schedule("2020-01-14", "2020-01-31").index:
            row = deepcopy(sessions[-1])
            d = day.date().isoformat()
            row.update(date=d, open_at=d+"T09:30:00-05:00", close_at=d+"T16:00:00-05:00")
            for asset in row["assets"]:
                asset.update(observed_at=row["close_at"], available_at=row["close_at"])
            sessions.append(row)
        self.action("CASH_DIVIDEND", cash_per_share=1)
        sessions[5]["assets"][0]["close"] = 95
        out = self.replay_actions()
        perf = out["performance"]
        self.assertEqual(perf["historical_tail_95"]["historical_days"], 20)
        self.assertAlmostEqual(perf["historical_tail_95"]["daily_var_fraction"], 45/1009)
        self.assertAlmostEqual(perf["historical_tail_95"]["daily_expected_shortfall_fraction"], 45/1009)
        self.assertAlmostEqual(sum(perf["pnl"].values()), out["simulation"]["curve"][-1]["equity"]-1000)
        self.assertAlmostEqual(perf["total_return"], out["simulation"]["total_return"])

    def test_actual_replay_costs_settlement_exits_and_registry_keep_origin_and_identity(self):
        key = self.request()
        self.assertFalse(rb.status(registry_path=self.db, request_id=key)["formal_backtest_authorized"])
        with self.assertRaisesRegex(ValueError, "APPROVAL_REQUIRED"):
            rb.run_reviewed(registry_path=self.db, request_id=key)
        self.review(key)
        out = rb.run_reviewed(registry_path=self.db, request_id=key)
        self.assertTrue(out["formal_backtest_authorized"])
        self.assertFalse(out["real_data_backtest_performed"])
        self.assertFalse(out["strategy"]["model_inference_performed"])
        self.assertTrue(all(out[k] is v for k, v in FLAGS.items()))
        self.assertEqual(out["data_origin"], "deterministic_test_fixture")
        sim = out["simulation"]
        self.assertEqual(sim["execution_model"], "reviewed_next_open_cash_simulation")
        self.assertGreater(sim["total_cost"], 0)
        self.assertEqual({t["side"] for t in sim["trades"]}, {"BUY", "SELL"})
        self.assertTrue(all(t["signal_date"] < t["date"] for t in sim["trades"]))
        self.assertTrue(all(t["symbol"] in self.panel["sectors"] for t in sim["trades"]))
        self.assertTrue(all(o["order_id"].startswith("REVIEWED-") for o in sim["orders"]))
        self.assertTrue(any(r["unsettled_cash"] > 0 for r in sim["curve"]))
        self.assertEqual(sim["curve"][-1]["holdings"], {})
        self.assertEqual(sim["curve"][-1]["unsettled_cash"], 0.)
        self.assertAlmostEqual(sim["curve"][-1]["equity"]-1000,
            sum(r["overnight_pnl"]+r["intraday_pnl"]-r["trade_cost"] for r in sim["curve"]))
        self.assertEqual(load(self.db, out["research_run_id"])["kind"], "experiment")
        self.assertEqual(rb.run_reviewed(registry_path=self.db, request_id=key)["research_run_id"], out["research_run_id"])

    def test_reviewed_cash_child_fills_respect_cost_adjusted_risk_limits(self):
        for session in self.panel["sessions"]:
            for asset in session["assets"]:
                asset.update(open=10., close=10.)
        self.config.update(initial_cash=10000., fee_bps=100., slippage_bps=100.,
            risk_policy={"max_drawdown":.25,"max_gross_leverage":.9,"equity_shock":.2,"max_stress_loss_fraction":.18},
            execution_policy={"max_participation":.25,"impact_bps_at_full_participation":500.,"fill_fraction":1.})
        self.save()
        key=self.request()
        self.review(key)
        sim=rb.run_reviewed(registry_path=self.db,request_id=key)["simulation"]
        self.assertGreater(sim["total_cost"],0)
        self.assertTrue(any(t["side"]=="BUY" for t in sim["trades"]))
        self.assertTrue(any(t["side"]=="SELL" for t in sim["trades"]))
        self.assertFalse(sim["risk_halt_latched"])
        self.assertTrue(all(not e["breaches"] and e["gross_to_equity"]<=.9+1e-9
                            and e["stress_loss_fraction"]<=.18+1e-9 for e in sim["risk_audit"]))
        self.assertEqual(sim["curve"][-1]["holdings"],{})

    def test_reviewed_buy_costs_cannot_breach_drawdown_before_close_check(self):
        for session in self.panel["sessions"]:
            for asset in session["assets"]:
                asset.update(open=10., close=10.)
        self.config.update(initial_cash=10000.,fee_bps=100.,slippage_bps=100.,
            risk_policy={"max_drawdown":.001,"max_gross_leverage":.9,"equity_shock":.2,"max_stress_loss_fraction":.18})
        self.save()
        key=self.request()
        self.review(key)
        result=rb.run_reviewed(registry_path=self.db,request_id=key)["simulation"]
        buys=[t for t in result["trades"] if t["side"]=="BUY"]
        self.assertGreater(len(buys),0)
        self.assertLessEqual(sum(t["cost"] for t in buys),10.+1e-9)
        self.assertGreaterEqual(result["curve"][1]["equity"],9990.-1e-9)
        self.assertNotIn("REPLAY_DRAWDOWN_LIMIT",result["risk_audit"][1]["breaches"])
        self.assertTrue(any(t["side"]=="SELL" for t in result["trades"]))
        self.assertEqual(result["curve"][-1]["holdings"],{})

    def test_training_and_backtest_scope_and_signing_keys_do_not_cross_authorize(self):
        key = self.request()
        self.review(key)
        self.assertFalse(rt.status(registry_path=self.db, request_id=key)["training_data_authorized"])
        with self.assertRaisesRegex(ValueError, "INTEGRITY"):
            rt.train_reviewed(registry_path=self.db, request_id=key)
        data = rb._dataset(self.panel, rb.configuration(self.config))
        path = self.root/"training.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        trainkey = rt.request_admission(registry_path=self.db, dataset_path=path, config={"horizon": 1}, evidence=self.evidence, requester="fixture-researcher")["request_id"]
        review = rt.review_template(registry_path=self.db, request_id=trainkey, reviewer="fixture-training-reviewer", decision="APPROVE", reason="Independent training fixture approval only")
        rt.record_review(registry_path=self.db, review=review, signature=rt._signature(review))
        with self.assertRaisesRegex(ValueError, "SCOPE_MISMATCH"):
            rb.sign_review(review)
        with self.assertRaisesRegex(ValueError, "INTEGRITY"):
            rb.run_reviewed(registry_path=self.db, request_id=trainkey)

    def test_key_signature_self_approval_and_incomplete_evidence_rejected(self):
        key = self.request()
        body = rb.review_template(registry_path=self.db, request_id=key, reviewer="fixture-backtest-reviewer", decision="APPROVE", reason="Offline explicit review fixture only")
        with patch.dict("os.environ", {"ATLASPM_BACKTEST_REVIEW_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "TRUST_ROOT"):
                rb.sign_review(body)
        with self.assertRaisesRegex(ValueError, "SIGNATURE_INVALID"):
            rb.record_review(registry_path=self.db, review=body, signature="a"*64)
        body["reviewer"] = "fixture-researcher"
        with patch.dict("os.environ", {"ATLASPM_BACKTEST_REVIEWER": "fixture-researcher"}):
            with self.assertRaisesRegex(ValueError, "SELF_APPROVAL"):
                rb.record_review(registry_path=self.db, review=body, signature=rb.sign_review(body))
        body["reviewer"] = "fixture-backtest-reviewer"
        body["accepted_evidence_roles"] = ["data_rights"]
        with self.assertRaisesRegex(ValueError, "INCOMPLETE_EVIDENCE"):
            rb.record_review(registry_path=self.db, review=body, signature=rb.sign_review(body))

    def test_expiry_revocation_and_tampered_chain_fail_closed(self):
        key = self.request()
        self.review(key)
        with patch.object(rb, "datetime") as clock:
            clock.now.return_value = datetime.now(UTC)+timedelta(days=31)
            with self.assertRaisesRegex(ValueError, "EXPIRED"):
                rb.run_reviewed(registry_path=self.db, request_id=key)
        self.review(key, "REVOKE")
        with self.assertRaisesRegex(ValueError, "APPROVAL_REQUIRED"):
            rb.run_reviewed(registry_path=self.db, request_id=key)
        with self.assertRaisesRegex(ValueError, "TRANSITION"):
            self.review(key)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE data_training_reviews SET signature=? WHERE sequence=1", ("a"*64,))
        self.assertEqual(rb.status(registry_path=self.db, request_id=key)["reason"], "DATA_REVIEW_EVENT_INTEGRITY")

    def test_exact_dataset_evidence_code_and_kernel_configuration_binding(self):
        key = self.request()
        self.review(key)
        raw = self.data.read_bytes()
        self.panel["sessions"][0]["assets"][0]["close"] += 1
        self.save()
        with self.assertRaisesRegex(ValueError, "DATASET_CHANGED"):
            rb.run_reviewed(registry_path=self.db, request_id=key)
        self.data.write_bytes(raw)
        with patch.object(rb, "_code_digest", return_value="a"*64):
            with self.assertRaisesRegex(ValueError, "CODE_OR_DEPENDENCIES_CHANGED"):
                rb.run_reviewed(registry_path=self.db, request_id=key)
        request, data, _ = rb._verified(self.db, key)
        kernel = rb._kernel_payload(data, request["config"])
        kernel["fee_bps"] = 0
        from atlaspm.engine.replay import replay
        with self.assertRaisesRegex(ValueError, "PAYLOAD_MISMATCH"):
            replay(kernel, _reviewed_context=rb.ReviewedReplayContext(self.db, key))
        Path(self.evidence["data_rights"]).write_text("altered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "EVIDENCE_CHANGED"):
            rb.run_reviewed(registry_path=self.db, request_id=key)

    def test_events_missing_event_coverage_and_adjusted_prices_are_rejected(self):
        for role in ("corporate_actions", "delistings"):
            path = Path(self.evidence[role])
            body = json.loads(path.read_text())
            for field, value in (("events", [{"type": "SPLIT", "date": "2020-01-06"}]), ("end", "2020-01-09"), ("security_ids", ["conid:9001"])):
                path.write_text(json.dumps({**body, field: value}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "EVENT_FREE_EVIDENCE_REQUIRED"):
                    self.request()
            self.save()
        self.panel["price_adjustment"] = "split_adjusted"
        self.save()
        with self.assertRaisesRegex(ValueError, "UNADJUSTED"):
            self.request()

    def test_future_features_unknown_universe_missing_session_and_synthetic_id_rejected(self):
        original = deepcopy(self.panel)
        changes = [(lambda p: p["sessions"][0]["assets"][0].update(available_at="2020-01-03T16:00:00-05:00"), "POINT_IN_TIME"),
                   (lambda p: p.update(universe_known_at=p["sessions"][0]["open_at"]), "PRIOR_KNOWN"),
                   (lambda p: p["sessions"].pop(2), "SESSION_COVERAGE"),
                   (lambda p: p["sessions"][0]["assets"][0].update(security_id="SYN:AAA"), "TYPED_SECURITY")]
        for change, message in changes:
            with self.subTest(message=message):
                self.panel = deepcopy(original)
                change(self.panel)
                self.save()
                with self.assertRaisesRegex(ValueError, message):
                    self.request()

    def test_public_replay_stays_closed_and_sources_keep_original_provider(self):
        from atlaspm.engine.replay import replay
        settings = rb.configuration(self.config)
        kernel = rb._kernel_payload(self.panel, settings)
        self.assertEqual(set(kernel["sessions"][0]["source"].values()), {"deterministic_test_fixture"})
        with self.assertRaisesRegex(ValueError, "REAL_HISTORY_NOT_APPROVED"):
            replay(kernel)
        for forbidden in ("optimizer", "margin_policy", "score_model_artifact"):
            with self.assertRaisesRegex(ValueError, "CONFIG_FIELDS"):
                rb.configuration({**self.config, forbidden: {}})
        self.panel.update(data_origin="external_data", synthetic_fixture=False)
        self.save()
        with self.assertRaisesRegex(ValueError, "FIXTURE_CANNOT_BE_REAL"):
            self.request()

    def test_future_history_and_unverified_context_cannot_open_replay(self):
        from atlaspm.engine.replay import replay
        kernel=rb._kernel_payload(self.panel,rb.configuration(self.config))
        class FakeContext:
            def verify_payload(self,payload):
                raise AssertionError("unverified context must not be invoked")
            def validate_candidates(self,*args,**kwargs):
                raise AssertionError("unverified context must not be invoked")
        with self.assertRaisesRegex(ValueError,"CONTEXT_REQUIRED"):
            replay(kernel,_reviewed_context=FakeContext())
        class SubclassedContext(rb.ReviewedReplayContext):
            def verify_payload(self,payload):
                raise AssertionError("subclassed context must not be invoked")
        with self.assertRaisesRegex(ValueError,"CONTEXT_REQUIRED"):
            replay(kernel,_reviewed_context=SubclassedContext(self.db,"a"*64))
        for index,session in enumerate(self.panel["sessions"]):
            day=f"2030-01-{index+2:02d}"
            session.update(date=day,open_at=day+"T09:30:00-05:00",close_at=day+"T16:00:00-05:00")
            for asset in session["assets"]:
                asset.update(observed_at=session["close_at"],available_at=session["close_at"])
        self.save()
        with patch.object(rb,"datetime") as clock:
            clock.now.return_value=datetime(2026,12,5,tzinfo=UTC)
            with self.assertRaisesRegex(ValueError,"HISTORY_NOT_YET_OBSERVED"):
                self.request()
        # Even the current historical date is unavailable before that day's
        # actual closing observation and decision cutoff.
        self.panel["sessions"]=self.panel["sessions"][:2]
        self.save()
        with patch.object(rb,"datetime") as clock:
            clock.now.return_value=datetime(2030,1,3,15,tzinfo=UTC)
            with self.assertRaisesRegex(ValueError,"HISTORY_NOT_YET_OBSERVED"):
                self.request()

    def test_prefix_invariance_with_independently_reviewed_shorter_scope(self):
        key = self.request()
        self.review(key)
        full = rb.run_reviewed(registry_path=self.db, request_id=key)
        self.panel["sessions"] = self.panel["sessions"][:4]
        self.save()
        key = self.request()
        self.review(key)
        short = rb.run_reviewed(registry_path=self.db, request_id=key)
        self.assertEqual(full["simulation"]["curve"][:4], short["simulation"]["curve"])

    def test_revocation_during_replay_prevents_result_publication(self):
        module = importlib.import_module("atlaspm.engine.replay")
        original = module.replay
        key = self.request()
        self.review(key)
        def revoked(*args, **kwargs):
            result = original(*args, **kwargs)
            self.review(key, "REVOKE")
            return result
        with patch.object(module, "replay", side_effect=revoked):
            with self.assertRaisesRegex(ValueError, "APPROVAL_REQUIRED"):
                rb.run_reviewed(registry_path=self.db, request_id=key)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM research_runs").fetchone()[0], 0)

    def test_revocation_at_transaction_boundary_prevents_publication(self):
        key = self.request()
        self.review(key)
        original = rb.register
        def revoked(*args, **kwargs):
            self.review(key, "REVOKE")
            return original(*args, **kwargs)
        with patch.object(rb, "register", side_effect=revoked):
            with self.assertRaisesRegex(ValueError, "APPROVAL_REQUIRED"):
                rb.run_reviewed(registry_path=self.db, request_id=key)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM research_runs").fetchone()[0], 0)

    def test_cli_approval_and_unified_backtest_route(self):
        from atlaspm.commands import runtime_cli
        from argparse import Namespace
        def run(*args):
            stream = io.StringIO()
            with patch("sys.argv", ["reviewed_backtest", "--registry", str(self.db), *args]), redirect_stdout(stream):
                code = rb.main()
            return code, json.loads(stream.getvalue())
        config, evidence = self.root/"config.json", self.root/"evidence.json"
        config.write_text(json.dumps(self.config), encoding="utf-8")
        evidence.write_text(json.dumps(self.evidence), encoding="utf-8")
        _, requested = run("request", "--dataset", str(self.data), "--config", str(config), "--evidence", str(evidence), "--requester", "fixture-researcher")
        key = requested["request_id"]
        _, review = run("review-template", key, "--reviewer", "fixture-backtest-reviewer", "--decision", "APPROVE", "--reason", "Offline backtest fixture review only")
        review_path = self.root/"review.json"
        review_path.write_text(json.dumps(review), encoding="utf-8")
        _, signature = run("sign-review", "--review", str(review_path))
        sig_path = self.root/"signature.json"
        sig_path.write_text(json.dumps(signature), encoding="utf-8")
        run("record-review", "--review", str(review_path), "--signature-file", str(sig_path))
        code, out = run("run", key)
        self.assertEqual(code, 0)
        args = Namespace(request_id=key, registry=self.db, synthetic=False, exploratory=False, file=None)
        routed = runtime_cli._backtest(args, {})
        self.assertEqual(routed["research_run_id"], out["research_run_id"])
        from atlaspm.cli import main as cli_main
        from atlaspm.framework import configuration
        config_path = self.root/"atlaspm.toml"
        config_path.write_text(configuration.EXAMPLE, encoding="utf-8")
        stream = io.StringIO()
        with patch("atlaspm.framework.system_runtime._paused", return_value=False), redirect_stdout(stream):
            code = cli_main(["system", "backtest", "--config", str(config_path), "--registry", str(self.db), "--request-id", key])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stream.getvalue())["research_run_id"], out["research_run_id"])
        process = subprocess.run([sys.executable,"-m","atlaspm.research.reviewed_backtest",
            "--registry",str(self.db),"run",key],capture_output=True,text=True,timeout=30,check=False)
        self.assertEqual(process.returncode,0,process.stderr)
        self.assertEqual(json.loads(process.stdout)["research_run_id"],out["research_run_id"])
        for option in ("synthetic", "exploratory", "file"):
            with self.subTest(option=option):
                overridden = Namespace(**vars(args))
                setattr(overridden, option, True)
                with self.assertRaisesRegex(ValueError, "CANNOT_OVERRIDE"):
                    runtime_cli._backtest(overridden, {})


if __name__ == "__main__":
    unittest.main()
