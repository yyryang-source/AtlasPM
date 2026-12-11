"""Execution schedules must reach the existing risk gate and fill ledger."""
import copy
import unittest
from datetime import datetime, timedelta, timezone

from atlaspm.execution.paper_oms import replay_paper_orders
from atlaspm.execution.oms_controls import verify_audit_chain
from atlaspm.testing_fixtures import load as load_fixture


class ExecutionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.ledger = load_fixture("institutional_batch_ledger.json")
        self.plan = load_fixture("institutional_batch_plan.json")
        self.leg = self.plan["legs"][0]
        # This local fixture explicitly permits a 1000-second static risk
        # snapshot. Production operators must supply their reviewed age bound.
        self.plan["policy"]["max_data_age_seconds"] = 1000
        self.ledger["max_mark_age_seconds"] = 1000
        self.at = datetime(2026, 11, 20, 21, tzinfo=timezone.utc)
        self.policy = {"type": "LIMIT", "start_at": self.at.isoformat(),
                       "end_at": (self.at + timedelta(minutes=10)).isoformat(),
                       "max_child_quantity": 100, "participation_rate": .1,
                       "impact_bps_at_full_participation": 0, "fee_per_unit": .1,
                       "max_quote_age_seconds": 5}
        self.leg["execution"] = self.policy
        self.journal = {"batch_id": self.plan["batch_id"], "account_id": self.plan["account_id"], "events": []}
        self.event("SUBMIT", 0)
        self.event("ACK", 0)

    def event(self, kind, seconds, **fields):
        sequence = len(self.journal["events"]) + 1
        row = {"event_id": f"POLICY-EVENT-{sequence}", "sequence": sequence,
               "timestamp": (self.at + timedelta(seconds=seconds)).isoformat(),
               "type": kind, "leg_id": self.leg["leg_id"], **fields}
        self.journal["events"].append(row)
        return row

    def quote(self, seconds, volume, *, bid=300.2, ask=300.3, last=300.25, size=100):
        q = {"quote_id": f"QUOTE-{seconds}", "identifier": "QQQ",
             "observed_at": (self.at + timedelta(seconds=seconds)).isoformat(),
             "bid": bid, "ask": ask, "last_price": last, "bid_size": size, "ask_size": size,
             "cumulative_volume": volume, "source": "synthetic", "source_evidence_sha256": "a" * 64}
        return self.event("MATCH", seconds, quote=q)

    def replay(self):
        self.plan["basket_preview"]["order_legs"] = copy.deepcopy(self.plan["legs"])
        return replay_paper_orders(self.ledger, self.plan, self.journal)

    def test_limit_matches_quote_and_reconciles_existing_ledger(self):
        self.quote(0, 1000)
        self.quote(10, 1040)
        self.quote(20, 1100)
        result = self.replay()
        order = result["orders"][0]
        self.assertEqual(order["status"], "FILLED")
        self.assertEqual(order["filled_quantity"], 10)
        self.assertEqual([x["quantity"] for x in result["fill_records"].values()], [4, 6])
        self.assertAlmostEqual(result["account_replay"]["net_liquidation_reconciliation_gap"], 0)
        self.assertAlmostEqual(result["account_replay"]["unsettled_receivable"], 3501)
        self.assertEqual(len(result["post_fill_risk_snapshots"]), 2)
        self.assertTrue(verify_audit_chain(result["audit_events"], result["audit_root_sha256"]))
        self.assertFalse(result["live_execution_enabled"])

    def test_twap_releases_integer_residual_by_slice(self):
        self.policy.update(type="TWAP", slices=3)
        self.quote(0, 1000)
        self.quote(10, 2000)
        self.quote(30, 3000)
        self.quote(200, 4000)
        self.quote(400, 5000)
        result = self.replay()
        self.assertEqual([x["quantity"] for x in result["fill_records"].values()], [3, 3, 4])
        self.assertEqual(result["orders"][0]["execution_state"]["child_fills"], 3)

    def test_vwap_uses_prior_profile_not_realized_future_volume(self):
        self.policy.update(type="VWAP", slices=3, volume_profile=[.1, .2, .7],
                           profile_available_at=(self.at - timedelta(days=1)).isoformat(),
                           profile_evidence_sha256="b" * 64)
        self.quote(0, 1000)
        self.quote(10, 2000)
        self.quote(200, 3000)
        prefix = self.replay()
        self.assertEqual([x["quantity"] for x in prefix["fill_records"].values()], [1, 2])
        self.quote(400, 1000000)
        result = self.replay()
        self.assertEqual([x["quantity"] for x in result["fill_records"].values()], [1, 2, 7])
        self.assertEqual(result["audit_events"][:len(prefix["audit_events"])], prefix["audit_events"])
        self.policy["profile_available_at"] = (self.at + timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "FUTURE_VOLUME_PROFILE"):
            self.replay()

    def test_stops_latch_and_stop_limit_can_remain_unfilled_after_gap(self):
        for kind in ("STOP", "STOP_LIMIT"):
            with self.subTest(kind=kind):
                self.setUp()
                self.policy.update(type=kind, stop_price=300.1)
                self.quote(0, 1000)
                self.quote(10, 1100, bid=300.1, ask=300.2, last=300.15)
                self.quote(20, 1200, bid=299.8, ask=299.9, last=299.85)
                result = self.replay()
                self.assertFalse(result["fill_records"])
                self.assertTrue(result["orders"][0]["execution_state"]["triggered"])
                self.quote(30, 1300, bid=300.2, ask=300.3, last=300.25)
                self.assertEqual(self.replay()["orders"][0]["status"], "FILLED")

    def test_market_order_is_still_subject_to_approved_price_protection(self):
        self.policy["type"] = "MARKET"
        self.quote(0, 1000)
        self.quote(10, 1100, bid=299.5, ask=299.6, last=299.55)
        self.assertFalse(self.replay()["fill_records"])
        self.quote(20, 1200)
        self.assertEqual(self.replay()["orders"][0]["status"], "FILLED")

    def test_bracket_exit_selects_once_and_cancels_other_exit(self):
        self.policy.update(type="BRACKET_EXIT", stop_price=300.1, take_profit_price=300.3)
        self.quote(0, 1000)
        self.quote(10, 1040, bid=300.4, ask=300.5, last=300.45)
        self.quote(20, 1200, bid=300.05, ask=300.1, last=300.08)
        result = self.replay()
        self.assertEqual(result["orders"][0]["filled_quantity"], 4)
        state = result["orders"][0]["execution_state"]
        self.assertEqual((state["selected_exit"], state["canceled_sibling"]), ("take_profit", "stop_loss"))
        self.quote(30, 1300, bid=300.4, ask=300.5, last=300.45)
        self.assertEqual(self.replay()["orders"][0]["status"], "FILLED")

    def test_amend_only_reduces_quantity_or_tightens_price(self):
        self.quote(0, 1000)
        self.quote(10, 1040)
        self.event("AMEND_REDUCE", 11, change={"quantity": 6, "limit_price": 300.1})
        self.quote(20, 1140)
        result = self.replay()
        self.assertEqual(result["orders"][0]["filled_quantity"], 6)
        self.assertEqual(result["orders"][0]["requested_quantity"], 6)
        self.journal["events"][4]["change"]["quantity"] = 11
        with self.assertRaisesRegex(ValueError, "REDUCED_RISK"):
            self.replay()

    def test_cancel_pending_can_fill_but_canceled_cannot(self):
        self.quote(0, 1000)
        self.event("CANCEL_REQUEST", 1)
        self.quote(2, 1040)
        self.event("CANCELED", 3)
        self.assertEqual(self.replay()["orders"][0]["filled_quantity"], 4)
        self.quote(4, 1100)
        with self.assertRaisesRegex(ValueError, "REQUIRES_OPEN_ORDER"):
            self.replay()

    def test_quote_cannot_create_liquidity_on_retries_or_without_volume(self):
        self.quote(0, 1000)
        match = self.quote(10, 1040)
        repeated = copy.deepcopy(match)
        repeated.update(event_id="RETRY", sequence=5)
        self.journal["events"].append(repeated)
        self.quote(20, 1040)
        self.assertEqual(self.replay()["orders"][0]["filled_quantity"], 4)
        repeated["quote"]["bid"] = 300.21
        with self.assertRaisesRegex(ValueError, "CONFLICTING_QUOTE"):
            self.replay()

    def test_duplicate_event_and_prefix_restart_are_exact(self):
        self.quote(0, 1000)
        last = self.quote(10, 1040)
        prefix = self.replay()
        self.journal["events"].append(copy.deepcopy(last))
        self.quote(20, 1100)
        result = self.replay()
        self.assertEqual(result["duplicate_events_ignored"], 1)
        self.assertEqual(result["audit_events"][:4], prefix["audit_events"])
        self.assertEqual(self.replay(), result)

    def test_no_future_stale_crossed_or_decreasing_volume_observations(self):
        for field, value, pattern in (("observed_at", (self.at + timedelta(seconds=11)).isoformat(), "FUTURE_OR_STALE"),
                                     ("observed_at", self.at.isoformat(), "FUTURE_OR_STALE"),
                                     ("bid", 301, "CROSSED"),
                                     ("cumulative_volume", 999, "VOLUME_DECREASED"),
                                     ("identifier", "OTHER", "IDENTITY"),
                                     ("source", "broker", "SYNTHETIC_SOURCE")):
            with self.subTest(field=field, value=value):
                self.setUp()
                self.quote(0, 1000)
                self.quote(10, 1100)["quote"][field] = value
                with self.assertRaisesRegex(ValueError, pattern):
                    self.replay()

    def test_price_impact_and_size_limit_use_supplied_liquidity(self):
        self.policy["impact_bps_at_full_participation"] = 10
        self.policy["max_child_quantity"] = 3
        self.quote(0, 1000)
        self.quote(10, 1100, size=2)
        result = self.replay()
        fill = next(iter(result["fill_records"].values()))
        self.assertEqual(fill["quantity"], 2)
        self.assertLess(fill["price"], 300.2)
        self.assertGreaterEqual(fill["price"], 300)
        estimate = result["audit_events"][-1]["execution_estimate"]
        self.assertGreater(estimate["estimated_impact_bps"], 0)
        self.assertIsNone(estimate["fill_probability"])

    def test_expiry_cancels_unfilled_remainder(self):
        self.quote(0, 1000)
        self.quote(10, 1040)
        self.quote(600, 1100)
        order = self.replay()["orders"][0]
        self.assertEqual((order["status"], order["filled_quantity"]), ("CANCELED", 4))

    def test_manual_fills_and_unapproved_risk_cannot_bypass_policy(self):
        self.event("FILL", 10, execution_id="FORGED", quantity=10, price=300.2, fee=1)
        with self.assertRaisesRegex(ValueError, "REQUIRES_MATCH_EVENT"):
            self.replay()
        self.plan["basket_preview"]["accepted"] = False
        with self.assertRaisesRegex(ValueError, "preflight is blocked"):
            self.replay()

    def test_shared_security_and_fee_budget_fail_closed(self):
        self.policy["fee_per_unit"] = .11
        with self.assertRaisesRegex(ValueError, "FEE_EXCEEDS"):
            self.replay()
        self.policy["fee_per_unit"] = .1
        other = copy.deepcopy(self.leg)
        other["leg_id"] = "DUPLICATE-SECURITY"
        self.plan["legs"].append(other)
        with self.assertRaisesRegex(ValueError, "SHARED_SECURITY_LIQUIDITY"):
            self.replay()

    def test_first_stop_cross_latches_without_liquidity(self):
        self.policy.update(type="STOP", stop_price=300.1)
        self.quote(0, 1000, bid=300.05, ask=300.1, last=300.08)
        self.quote(10, 1100)
        self.assertEqual(self.replay()["orders"][0]["status"], "FILLED")

    def test_pre_start_tape_never_becomes_in_window_capacity(self):
        self.policy["start_at"] = (self.at + timedelta(seconds=10)).isoformat()
        self.quote(0, 1000)
        self.quote(10, 100000)
        self.assertEqual(self.replay()["orders"][0]["filled_quantity"], 0)
        self.quote(11, 100010)
        self.assertEqual(self.replay()["orders"][0]["filled_quantity"], 1)

    def test_nonconsecutive_quote_id_is_immutable(self):
        first = self.quote(0, 1000)
        self.quote(10, 1040)
        third = self.quote(20, 1080)
        third["quote"]["quote_id"] = first["quote"]["quote_id"]
        with self.assertRaisesRegex(ValueError, "CONFLICTING_QUOTE_ID"):
            self.replay()

    def test_duplicate_old_quote_cannot_roll_back_portfolio_risk_marks(self):
        first = self.quote(0, 1000, bid=300.4, ask=300.5, last=300.45)
        self.quote(1, 1000, bid=299.6, ask=299.7, last=299.65)
        prefix = self.replay()
        self.event("MATCH", 2, quote=copy.deepcopy(first["quote"]))
        result = self.replay()
        self.assertEqual(result["execution_quote_risk_checks"], prefix["execution_quote_risk_checks"])
        self.assertEqual(result["audit_events"][-1]["execution_estimate"]["reason"], "QUOTE_ALREADY_CONSUMED")

    def test_old_ledger_and_price_anomalies_never_authorize_matching(self):
        self.quote(0, 1000)
        self.quote(10, 1100)
        self.plan["policy"]["max_data_age_seconds"] = 20
        with self.assertRaises(ValueError):
            self.replay()
        self.plan["policy"]["max_data_age_seconds"] = 1000
        self.journal["events"][-1]["quote"]["bid"] = .01
        with self.assertRaisesRegex(ValueError, "APPROVED_MARK_BAND"):
            self.replay()
        self.policy["start_at"] = (self.at - timedelta(days=1)).isoformat()
        self.policy["end_at"] = self.at.isoformat()
        with self.assertRaisesRegex(ValueError, "PRECEDES_LEDGER"):
            self.replay()

    def test_changed_quote_risk_vetoes_projected_child_before_execution(self):
        self.plan["legs"] = [self.leg]
        self.leg["action"] = "BUY_EQUITY"
        self.plan["policy"]["max_gross_leverage"] = 1.2982
        self.plan["risk_observation"]["pro_forma_gross_leverage"] = 1.2982
        self.plan["basket_preview"].update(net_liquidation_after=123949, margin_debt_after=50000)
        self.quote(0, 1000, bid=299.4, ask=300, last=299.6)
        self.quote(10, 1100, bid=299.4, ask=300, last=299.6)
        with self.assertRaisesRegex(ValueError, "CHILD_PRE_TRADE_RISK_BLOCKED"):
            self.replay()
        # A separately reviewed risk budget which contains this same exact
        # child is usable, so rejection is not an unconditional mock guard.
        self.plan["policy"]["max_gross_leverage"] = 1.3
        self.plan["risk_observation"]["pro_forma_gross_leverage"] = 1.3
        result = self.replay()
        self.assertEqual(result["orders"][0]["status"], "FILLED")
        self.assertFalse(result["post_fill_risk_breaches"])


if __name__ == "__main__":
    unittest.main()
