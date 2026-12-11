"""Existing long-asset reductions share OMS accounting, preflight and settlement."""
from copy import deepcopy
import unittest

from atlaspm.execution.institutional_batch import propose_multi_asset_batch
from atlaspm.execution.paper_oms import replay_paper_orders
from atlaspm.testing_fixtures import load


class MultiassetExitTests(unittest.TestCase):
    def setUp(self):
        self.ledger = load("institutional_batch_ledger.json")
        self.plan = load("institutional_batch_plan.json")
        self.account = next(a for a in self.ledger["accounts"] if a["account_id"] == self.plan["account_id"])
        self.treasury = next(p for p in self.account["positions"] if p["type"] == "treasury")
        self.treasury["collateral"] = {"status": "INELIGIBLE", "source": "broker", "encumbrance_status": "UNENCUMBERED"}
        self.option = {"type": "option", "identifier": "SYN-QQQ-PUT", "underlying": "QQQ", "right": "put",
                       "strike": 280, "expiration_date": "2027-01-15", "contracts": 2, "multiplier": 100,
                       "mark_premium": 5, "mark_source": "synthetic", "mark_age_seconds": 10}
        self.account["positions"].append(self.option)
        self.account["broker_reported_net_liquidation"] += 1000
        self.plan["broker_snapshot"]["net_liquidation"] += 1000
        self.plan["legs"] = [
            {"leg_id": "EXIT-PUT", "action": "SELL_OPTION", "identifier": self.option["identifier"],
             "contracts": 2, "limit_premium": 5, "trading_permission": True, "fee": 1},
            {"leg_id": "EXIT-UST", "action": "SELL_TREASURY", "identifier": self.treasury["identifier"],
             "face_value": 1000, "dirty_price_per_100": 97.9, "fee": 2}]
        self.plan["basket_preview"].update(margin_debt_after=50000, net_liquidation_after=124947)
        self.journal = {"batch_id": self.plan["batch_id"], "account_id": self.plan["account_id"], "events": []}
        for leg in self.plan["legs"]:
            self.event(leg["leg_id"], "SUBMIT")
            self.event(leg["leg_id"], "ACK")

    def event(self, leg, kind, *, next_day=False, **fields):
        seq = len(self.journal["events"]) + 1
        stamp = "2026-11-23T14:00:00Z" if next_day else f"2026-11-20T21:00:{seq:02d}Z"
        item = dict(leg_id=leg, type=kind, event_id=f"EXIT-EVENT-{seq}", sequence=seq, timestamp=stamp, **fields)
        self.journal["events"].append(item)
        return item

    def bind(self):
        self.plan["basket_preview"]["order_legs"] = deepcopy(self.plan["legs"])

    def replay(self):
        self.bind()
        return replay_paper_orders(self.ledger, self.plan, self.journal)

    def fills(self):
        self.event("EXIT-PUT", "FILL", execution_id="PUT-1", quantity=1, price=5, fee=.5)
        self.event("EXIT-UST", "FILL", execution_id="UST-1", quantity=400, price=97.9, fee=1)
        self.event("EXIT-PUT", "FILL", execution_id="PUT-2", quantity=1, price=5, fee=.5)
        self.event("EXIT-UST", "FILL", execution_id="UST-2", quantity=600, price=97.9, fee=1)

    def test_partial_closes_and_later_settlement_preserve_cash_and_debt(self):
        opening_cash = self.account["settled_cash"]
        self.fills()
        before = self.replay()
        self.assertEqual(before["orders"][0]["status"], "FILLED")
        self.assertEqual(before["orders"][1]["status"], "FILLED")
        after = before["account_replay"]
        self.assertAlmostEqual(after["settled_cash"], opening_cash)
        self.assertAlmostEqual(after["unsettled_receivable"], 2476)
        self.assertAlmostEqual(after["marked_net_liquidation"], 124947)
        self.assertEqual(after["margin_debt"], 50000)
        self.assertFalse(any(p["type"] == "option" for p in after["positions"]))
        self.assertEqual(next(p["face_value"] for p in after["positions"] if p["type"] == "treasury"), 99000)
        self.assertAlmostEqual(after["net_liquidation_reconciliation_gap"], 0)
        for execution, leg in (("PUT-1", "EXIT-PUT"), ("PUT-2", "EXIT-PUT"), ("UST-1", "EXIT-UST"), ("UST-2", "EXIT-UST")):
            self.event(leg, "SETTLE_SALE", next_day=True, execution_id=execution)
        settled = self.replay()["account_replay"]
        self.assertAlmostEqual(settled["settled_cash"], opening_cash + 1976)
        self.assertAlmostEqual(settled["unsettled_receivable"], 500)
        self.assertAlmostEqual(settled["marked_net_liquidation"], after["marked_net_liquidation"])
        self.assertFalse(before["live_execution_enabled"])

    def test_full_treasury_close_removes_zero_face_without_inventing_collateral(self):
        self.plan["legs"][1]["face_value"] = 100000
        self.event("EXIT-UST", "FILL", execution_id="UST-FULL", quantity=100000, price=97.9, fee=2)
        result = self.replay()
        self.assertFalse(any(p["type"] == "treasury" for p in result["account_replay"]["positions"]))
        self.assertEqual(result["account_replay"]["broker_recognized_treasury_credit_report_only"], 0)
        self.assertAlmostEqual(result["account_replay"]["net_liquidation_reconciliation_gap"], 0)

    def test_existing_long_call_exit_uses_its_actual_multiplier(self):
        self.option["right"] = "call"
        self.option["multiplier"] = 10
        self.account["broker_reported_net_liquidation"] -= 900
        self.plan["broker_snapshot"]["net_liquidation"] -= 900
        self.plan["basket_preview"]["net_liquidation_after"] -= 900
        self.fills()
        result = self.replay()
        self.assertEqual(result["fill_records"]["PUT-1"]["net_sale_receivable"], 49.5)

    def test_short_options_oversells_and_fractional_contracts_are_rejected(self):
        for field, value in (("contracts", 3), ("contracts", .5)):
            with self.subTest(value=value):
                self.plan["legs"][0][field] = value
                self.bind()
                with self.assertRaises(ValueError):
                    propose_multi_asset_batch(self.ledger, self.plan)
        self.plan["legs"][0]["contracts"] = 2
        self.option["contracts"] = -2
        with self.assertRaises(ValueError):
            self.replay()

    def test_unknown_or_pledged_collateral_cannot_be_released(self):
        for collateral in ({"status": "UNKNOWN"}, {"status": "INELIGIBLE"},
                           {"status": "INELIGIBLE", "source": "broker", "encumbrance_status": "ENCUMBERED"},
                           {"status": "ELIGIBLE", "source": "broker", "broker_recognized_value": 90000}):
            with self.subTest(collateral=collateral):
                self.treasury["collateral"] = collateral
                self.bind()
                report = propose_multi_asset_batch(self.ledger, self.plan)
                self.assertIn("TREASURY_EXIT_REQUIRES_EXPLICIT_UNENCUMBERED_POSITION", report["block_reasons"])
                with self.assertRaisesRegex(ValueError, "preflight is blocked"):
                    self.replay()

    def test_option_permission_and_posttrade_risk_still_have_veto(self):
        self.plan["legs"][0]["trading_permission"] = False
        self.bind()
        self.assertIn("OPTIONS_PERMISSION_MISSING", propose_multi_asset_batch(self.ledger, self.plan)["block_reasons"])
        self.plan["legs"][0]["trading_permission"] = True
        self.plan["risk_observation"]["pro_forma_stress_loss_fraction"] = .41
        self.bind()
        self.assertIn("OPTION_EXIT_POSTTRADE_RISK_BUDGET_EXCEEDED", propose_multi_asset_batch(self.ledger, self.plan)["block_reasons"])

    def test_price_fee_and_expiry_limits_apply_before_fill_accounting(self):
        for leg, fields, message in (
            ("EXIT-PUT", {"quantity": 1, "price": 4.9, "fee": .5}, "OPTION_EXIT_LIMIT"),
            ("EXIT-UST", {"quantity": 1000, "price": 97.8, "fee": 2}, "TREASURY_EXIT_LIMIT"),
            ("EXIT-PUT", {"quantity": 1, "price": 50, "fee": .5}, "FILL_OUTSIDE_APPROVED_MARK_BAND"),
            ("EXIT-UST", {"quantity": 1000, "price": 979, "fee": 2}, "FILL_OUTSIDE_APPROVED_MARK_BAND"),
            ("EXIT-PUT", {"quantity": 1, "price": 5, "fee": 1.1}, "FEES_EXCEED")):
            with self.subTest(leg=leg, fields=fields):
                saved = deepcopy(self.journal)
                self.event(leg, "FILL", execution_id="BAD", **fields)
                with self.assertRaisesRegex(ValueError, message):
                    self.replay()
                self.journal = saved
        row = self.event("EXIT-PUT", "FILL", execution_id="EXPIRED", quantity=1, price=5, fee=.5)
        row["timestamp"] = "2027-01-15T21:00:00Z"
        with self.assertRaisesRegex(ValueError, "EXPIRY_REQUIRES_LIFECYCLE"):
            self.replay()

    def test_duplicate_fills_and_prefix_restart_are_exact(self):
        self.fills()
        full = self.replay()
        original = deepcopy(self.journal)
        self.journal["events"] = self.journal["events"][:6]
        prefix = self.replay()
        self.assertEqual(prefix["orders"][0]["filled_quantity"], 1)
        self.journal = original
        self.journal["events"].append(deepcopy(self.journal["events"][-1]))
        repeated = self.replay()
        self.assertEqual(repeated["account_replay"], full["account_replay"])
        self.assertEqual(repeated["audit_root_sha256"], full["audit_root_sha256"])

    def test_order_cannot_precede_ledger_and_new_fill_cannot_use_old_snapshot(self):
        self.journal["events"][0]["timestamp"] = "2026-11-19T21:00:00Z"
        with self.assertRaisesRegex(ValueError, "PRECEDES_LEDGER_VALUATION"):
            self.replay()
        self.journal["events"][0]["timestamp"] = "2026-11-20T21:00:01Z"
        fill = self.event("EXIT-PUT", "FILL", execution_id="OLD", quantity=1, price=5, fee=.5)
        # The 40-second-old account snapshot exhausts the 60-second policy at +20s.
        fill["timestamp"] = "2026-11-20T21:00:20Z"
        self.replay()
        fill["timestamp"] = "2026-11-20T21:00:21Z"
        with self.assertRaisesRegex(ValueError, "RISK_SNAPSHOT_STALE_OR_FUTURE"):
            self.replay()

    def test_legacy_direct_fills_also_enforce_accumulated_snapshot_age(self):
        plan = load("institutional_batch_plan.json")
        ledger = load("institutional_batch_ledger.json")
        journal = load("paper_oms_events.json")
        journal["events"] = journal["events"][:3]
        journal["events"][-1]["timestamp"] = "2026-11-20T21:00:21Z"
        with self.assertRaisesRegex(ValueError, "RISK_SNAPSHOT_STALE_OR_FUTURE"):
            replay_paper_orders(ledger, plan, journal)

    def test_treasury_sale_cannot_rewrite_intervening_coupon_entitlement(self):
        self.event("EXIT-UST", "FILL", execution_id="LATE", quantity=1000, price=97.9, fee=2,
                   next_day=True)
        with self.assertRaisesRegex(ValueError, "REQUIRES_OPENING_DATE"):
            self.replay()

    def test_new_put_quote_also_ages_after_batch_preflight(self):
        plan = load("institutional_batch_plan.json")
        ledger = load("institutional_batch_ledger.json")
        journal = load("paper_oms_events.json")
        plan["legs"][2]["quote_age_seconds"] = 59
        plan["basket_preview"]["order_legs"] = deepcopy(plan["legs"])
        journal["events"] = [e for e in journal["events"] if e["leg_id"] == "BUY-QQQ-PUT"]
        with self.assertRaisesRegex(ValueError, "RISK_SNAPSHOT_STALE_OR_FUTURE"):
            replay_paper_orders(ledger, plan, journal)

    def test_option_exit_cannot_sell_a_new_contract_from_the_same_plan(self):
        buy = load("institutional_batch_plan.json")["legs"][2]
        sell = dict(self.plan["legs"][0], identifier=buy["identifier"], contracts=1)
        self.plan["legs"] = [buy, sell]
        self.bind()
        with self.assertRaisesRegex(ValueError, "REQUIRES_EXISTING_LONG_CONTRACTS"):
            propose_multi_asset_batch(self.ledger, self.plan)

    def test_explicit_unencumbered_state_is_not_a_ledger_risk_override(self):
        self.account["broker_reported_net_liquidation"] += 1
        self.bind()
        report = propose_multi_asset_batch(self.ledger, self.plan)
        self.assertIn("LEDGER_NOT_READY_FOR_RISK_REVIEW", report["block_reasons"])
        with self.assertRaisesRegex(ValueError, "preflight is blocked"):
            self.replay()


if __name__ == "__main__":
    unittest.main()
