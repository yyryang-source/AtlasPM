"""Real portfolio/basket/OMS path for explicit synthetic unheld equity evidence."""
from copy import deepcopy
from datetime import timedelta
import importlib.util
import unittest

from atlaspm.engine.contracts import Account, timestamp
from atlaspm.engine.unified import _build_paper_inputs, run_unified_portfolio
from atlaspm.execution.equity_entry import SCHEMA, entry_digest, entry_portfolio_risk
from atlaspm.execution.institutional_batch import propose_multi_asset_batch
from atlaspm.execution.paper_oms import replay_paper_orders
from atlaspm.testing_fixtures import load


def fixture():
    payload = load("unified_portfolio_synthetic.json")
    payload["account"]["positions"] = payload["account"]["positions"][:1]
    payload["account"]["settled_cash"] += 10000
    entry = {"schema": SCHEMA, "synthetic_fixture": True, "identifier": "BBB", "security_id": "SYN:BBB",
             "sector": "Healthcare", "currency": "USD", "source": "synthetic", "mark_price": 100,
             "identity_available_at": "2026-11-20T20:00:00Z", "observed_at": payload["as_of"],
             "available_at": payload["as_of"], "identity_reference": "fixture-identity-BBB-v1",
             "mark_reference": "fixture-close-BBB-v1"}
    entry["evidence_sha256"] = entry_digest(entry)
    payload["new_positions"] = {"BBB": entry}
    return payload


class NewEquityEntryTests(unittest.TestCase):
    def setUp(self):
        self.payload = fixture()
        account = Account.from_payload(self.payload["account"])
        self.ledger, self.plan, self.journal, _ = _build_paper_inputs(
            account, timestamp(self.payload["as_of"], "as_of"),
            {"symbols": ["AAA", "BBB"], "weights": {"AAA": 1/3, "BBB": .1}},
            self.payload["constraints"], self.payload["paper"], .2, self.payload["new_positions"])
        self.leg = self.plan["legs"][0]
        self.assertEqual(self.leg["identifier"], "BBB")

    def buy_first(self):
        """Deliberately undo the adapter's sell-first ordering for negative replay."""
        self.plan["legs"].sort(key=lambda leg: leg["action"] != "BUY_EQUITY")
        self.leg = self.plan["legs"][0]
        actions = {leg["leg_id"]:leg["action"] for leg in self.plan["legs"]}
        self.journal["events"].sort(key=lambda event: actions[event["leg_id"]] != "BUY_EQUITY")
        at = timestamp(self.payload["as_of"], "as_of")
        for seq, event in enumerate(self.journal["events"], 1):
            event.update(sequence=seq, timestamp=(at+timedelta(seconds=seq)).isoformat())

    def rebind(self):
        self.plan["basket_preview"]["order_legs"] = deepcopy(self.plan["legs"])

    def replay(self):
        self.rebind()
        return replay_paper_orders(self.ledger, self.plan, self.journal)

    @unittest.skipUnless(importlib.util.find_spec("scipy"), "Optional portfolio optimizer required: pip install -e .[portfolio]")
    def test_optimizer_adapter_creates_only_actual_filled_inventory(self):
        original = deepcopy(self.payload)
        report = run_unified_portfolio(self.payload)
        self.assertEqual(report["decision"], "SYNTHETIC_PAPER_CLOSED_LOOP_COMPLETE", report)
        self.assertTrue(all(report["reconciliation_checks"].values()))
        self.assertEqual(self.payload, original)
        opening = report["institutional_ledger"]["accounts"][0]["positions"]
        self.assertFalse(any(p["identifier"] == "BBB" for p in opening))
        final = next(p for p in report["paper_oms"]["account_replay"]["positions"] if p["identifier"] == "BBB")
        self.assertEqual(final["security_id"], "SYN:BBB")
        self.assertEqual(final["entry_contract"], self.payload["new_positions"]["BBB"])
        fills = report["paper_oms"]["fill_records"].values()
        self.assertEqual(final["shares"], sum(f["quantity"] for f in fills if f.get("security_id") == "SYN:BBB"))
        self.assertFalse(report["live_execution_enabled"])
        self.assertFalse(report["broker_order_submission_enabled"])
        self.assertFalse(report["historical_security_identity_verified"])

    @unittest.skipUnless(importlib.util.find_spec("scipy"), "Optional portfolio optimizer required: pip install -e .[portfolio]")
    def test_reject_and_partial_fill_do_not_create_target_inventory(self):
        for fraction in (0, .5):
            with self.subTest(fraction=fraction):
                self.payload["paper"]["fill_fraction"] = fraction
                result = run_unified_portfolio(self.payload)
                self.assertEqual(result["decision"], "SYNTHETIC_PAPER_CLOSED_LOOP_COMPLETE", result)
                positions = {p["identifier"]: p["shares"] for p in result["paper_oms"]["account_replay"]["positions"]}
                if fraction == 0:
                    self.assertNotIn("BBB", positions)
                else:
                    leg = next(x for x in result["generated_order_intents"] if x["identifier"] == "BBB")
                    self.assertEqual(positions["BBB"], int(leg["shares"]*.5))

    def test_evidence_is_required_and_cannot_be_inferred_from_signal_alias(self):
        for mutation, reason in (
                (lambda p: p.pop("new_positions"), "OMS_UNHELD"),
                (lambda p: p["new_positions"]["BBB"].update(mark_price=101), "DIGEST"),
                (lambda p: p["new_positions"]["BBB"].update(security_id="conid:123"), "IDENTITY"),
                (lambda p: p["new_positions"]["BBB"].update(identifier="aaa"), "IDENTITY"),
                (lambda p: p["new_positions"]["BBB"].update(source="broker"), "IDENTITY"),
                (lambda p: p["new_positions"]["BBB"].update(synthetic_fixture=False), "CONTRACT")):
            with self.subTest(reason=reason):
                bad = deepcopy(self.payload); mutation(bad)
                report = run_unified_portfolio(bad)
                self.assertEqual(report["decision"], "BLOCK")
                self.assertIn(reason, report["block_reasons"][0])

    def test_rehashed_future_stale_boolean_or_mismatched_evidence_stays_blocked(self):
        for change in ({"observed_at": "2026-11-20T20:57:59Z"},
                       {"available_at": "2026-11-20T21:00:01Z"},
                       {"identity_available_at": "2026-11-20T21:00:01Z"},
                       {"mark_price": True}, {"sector": "Wrong"}, {"mark_reference": ""},
                       {"shares": 50}):
            with self.subTest(change=change):
                bad = deepcopy(self.payload); entry = bad["new_positions"]["BBB"]
                entry.update(change); entry["evidence_sha256"] = entry_digest(entry)
                self.assertEqual(run_unified_portfolio(bad)["decision"], "BLOCK")

    def test_scope_contract_binding_collisions_and_sell_of_unheld_are_denied(self):
        for mutate in (
                lambda: self.ledger.pop("synthetic_fixture"),
                lambda: self.plan.update(live_execution_enabled=True),
                lambda: self.plan.update(allow_margin_borrowing=True),
                lambda: self.leg.update(action="SELL_EQUITY"),
                lambda: self.plan["legs"].append({**deepcopy(self.leg), "leg_id": "DUP"})):
            with self.subTest(mutate=mutate):
                self.setUp(); mutate(); self.rebind()
                with self.assertRaises(ValueError):
                    propose_multi_asset_batch(self.ledger, self.plan)
        self.setUp()
        self.plan["basket_preview"]["order_legs"] = deepcopy(self.plan["legs"])
        self.leg["new_position"]["mark_reference"] = "another-fixture"
        self.leg["new_position"]["evidence_sha256"] = entry_digest(self.leg["new_position"])
        self.assertIn("BASKET_PREVIEW_NOT_BOUND_TO_EXACT_LEGS",
                      propose_multi_asset_batch(self.ledger, self.plan)["block_reasons"])

    def test_new_fill_revalidates_freshness_fees_and_actual_mark_price(self):
        for fields, reason in (({"timestamp": "2026-11-20T21:02:01Z"}, "STALE"),
                               ({"fee": 100}, "FEES_EXCEED"),
                               ({"price": 1}, "MARK_BAND"),
                               ({"quantity": .5}, "whole")):
            with self.subTest(fields=fields):
                self.setUp(); self.journal["events"][-1].update(fields)
                before = deepcopy((self.ledger, self.plan, self.journal))
                with self.assertRaisesRegex(ValueError, reason):
                    self.replay()
                self.assertEqual((self.ledger, self.plan, self.journal), before)

    def matches(self, bid=100, ask=100, quantity=30):
        at = timestamp(self.payload["as_of"], "as_of")
        self.leg["execution"] = {"type": "LIMIT", "start_at": at.isoformat(),
            "end_at": (at+timedelta(seconds=100)).isoformat(), "max_child_quantity": quantity,
            "participation_rate": .1, "impact_bps_at_full_participation": 0,
            "fee_per_unit": 0, "max_quote_age_seconds": 5}
        self.journal["events"] = self.journal["events"][:2]
        for seconds, volume in ((3, 1000), (4, 1000+quantity*10)):
            seq = len(self.journal["events"])+1
            self.journal["events"].append({"event_id": f"MATCH-{seq}", "sequence": seq,
                "timestamp": (at+timedelta(seconds=seconds)).isoformat(), "type": "MATCH",
                "leg_id": self.leg["leg_id"], "quote": {"quote_id": f"Q{seq}", "identifier": self.leg["identifier"],
                "observed_at": (at+timedelta(seconds=seconds)).isoformat(), "bid": bid, "ask": ask,
                "last_price": ask, "bid_size": 100, "ask_size": 100, "cumulative_volume": volume,
                "source": "synthetic", "source_evidence_sha256": "a"*64}})

    def test_match_volume_baseline_has_no_phantom_and_real_child_creates_position(self):
        self.matches()
        saved = self.journal["events"].pop()
        first = self.replay()
        self.assertFalse(first["fill_records"])
        self.assertFalse(any(p["identifier"] == "BBB" for p in first["account_replay"]["positions"]))
        self.journal["events"].append(saved)
        final = self.replay()
        self.assertEqual(next(p["shares"] for p in final["account_replay"]["positions"] if p["identifier"] == "BBB"), 30)
        self.assertEqual(final["execution_quote_risk_checks"][-1]["phase"], "PROPOSED_CHILD")
        self.assertAlmostEqual(final["account_replay"]["settled_cash"], 17000)
        self.assertAlmostEqual(final["account_replay"]["net_liquidation_reconciliation_gap"], 0)

    def test_direct_fill_independent_child_veto_includes_fees_before_inventory(self):
        # Basket totals are safe, but an early BUY before a risk-reducing SELL
        # must not borrow the sale's future risk reduction or unsettled cash.
        account = Account.from_payload(self.payload["account"])
        self.ledger, self.plan, self.journal, _ = _build_paper_inputs(
            account, timestamp(self.payload["as_of"], "as_of"),
            {"symbols": ["BBB", "AAA"], "weights": {"AAA": .1, "BBB": .4}},
            self.payload["constraints"], self.payload["paper"], .2, self.payload["new_positions"])
        self.buy_first()
        self.plan["policy"]["max_stress_loss_fraction"] = .11
        self.rebind()
        self.assertEqual(propose_multi_asset_batch(self.ledger, self.plan)["decision"], "ALLOW_PAPER_INTENT")
        original = deepcopy((self.ledger, self.plan, self.journal))
        with self.assertRaisesRegex(ValueError, "CHILD_PRE_TRADE_RISK_BLOCKED"):
            self.replay()
        self.assertEqual((self.ledger, self.plan, self.journal), original)


    def test_subunit_gross_cap_is_preserved_and_vetoes_temporary_exposure(self):
        account = Account.from_payload(self.payload["account"])
        constraints = {**self.payload["constraints"], "max_gross_exposure": .55}
        self.ledger, self.plan, self.journal, _ = _build_paper_inputs(
            account, timestamp(self.payload["as_of"], "as_of"),
            {"symbols": ["BBB", "AAA"], "weights": {"AAA": .1, "BBB": .4}},
            constraints, self.payload["paper"], .2, self.payload["new_positions"])
        self.leg = self.plan["legs"][0]
        self.buy_first()
        self.assertEqual(self.plan["policy"]["max_gross_leverage"], .55)
        self.rebind()
        self.assertEqual(propose_multi_asset_batch(self.ledger, self.plan)["decision"], "ALLOW_PAPER_INTENT")
        with self.assertRaisesRegex(ValueError, "CHILD_PRE_TRADE_RISK_BLOCKED"):
            self.replay()
        self.matches(quantity=120)
        with self.assertRaisesRegex(ValueError, "CHILD_PRE_TRADE_RISK_BLOCKED"):
            self.replay()

    def test_gross_policy_accepts_stricter_limits_but_rejects_invalid_values(self):
        self.plan["policy"]["max_gross_leverage"] = .5
        self.assertEqual(self.replay()["decision"], "PAPER_REPLAY_COMPLETED")
        for cap in (0, -.1, float("nan"), 4.001, True):
            with self.subTest(cap=cap):
                self.plan["policy"]["max_gross_leverage"] = cap
                with self.assertRaises(ValueError):
                    self.replay()

    def test_aged_entry_mark_exhausts_budget_at_actual_fill_and_fees_are_cumulative(self):
        contract = self.leg["new_position"]
        contract["observed_at"] = "2026-11-20T20:58:02Z"
        contract["evidence_sha256"] = entry_digest(contract)
        self.rebind()
        self.assertEqual(propose_multi_asset_batch(self.ledger, self.plan)["decision"], "ALLOW_PAPER_INTENT")
        with self.assertRaisesRegex(ValueError, "STALE"):
            self.replay()
        self.setUp()
        fill = self.journal["events"][-1]
        fill.update(quantity=15, fee=.75)
        partial = self.replay()
        self.assertEqual(next(p["shares"] for p in partial["account_replay"]["positions"] if p["identifier"] == "BBB"), 15)
        self.journal["events"].append({**fill, "event_id":"SECOND", "execution_id":"SECOND", "sequence":4,
                                       "timestamp":"2026-11-20T21:00:04Z", "fee":.5})
        with self.assertRaisesRegex(ValueError, "FEES_EXCEED_APPROVED_BUDGET"):
            self.replay()

    @unittest.skipUnless(importlib.util.find_spec("scipy"), "Optional portfolio optimizer required: pip install -e .[portfolio]")
    def test_all_cash_portfolio_and_duplicate_execution_do_not_invent_opening_holdings(self):
        self.payload["account"]["positions"] = []
        self.payload["account"]["settled_cash"] = 30000
        aaa = deepcopy(self.payload["new_positions"]["BBB"])
        aaa.update(identifier="AAA", security_id="SYN:AAA", sector="Technology",
                   identity_reference="fixture-AAA", mark_reference="fixture-mark-AAA")
        aaa["evidence_sha256"] = entry_digest(aaa)
        self.payload["new_positions"]["AAA"] = aaa
        self.payload["paper"]["duplicate_last_event"] = True
        result = run_unified_portfolio(self.payload)
        self.assertEqual(result["decision"], "SYNTHETIC_PAPER_CLOSED_LOOP_COMPLETE", result)
        self.assertEqual(result["institutional_ledger"]["accounts"][0]["positions"], [])
        self.assertEqual(result["paper_oms"]["duplicate_events_ignored"], 1)
        self.assertTrue(all(result["reconciliation_checks"].values()))

    def test_new_entry_cannot_redefine_held_identity_or_share_match_volume(self):
        self.leg["identifier"] = "AAA"
        self.rebind()
        with self.assertRaisesRegex(ValueError, "REDEFINE_EXISTING"):
            self.replay()
        self.setUp(); self.matches()
        self.plan["legs"].append({**deepcopy(self.leg), "leg_id":"DUPLICATE"})
        self.rebind()
        with self.assertRaisesRegex(ValueError, "SHARED_SECURITY_LIQUIDITY"):
            self.replay()

    def test_unsettled_proceeds_cannot_finance_a_new_entry(self):
        self.leg["shares"] = 250
        self.leg["fee"] = 0
        self.plan["legs"].append({"leg_id":"SELL-AAA", "action":"SELL_EQUITY", "identifier":"AAA",
                                  "shares":100, "limit_price":100, "fee":0})
        self.plan["basket_preview"].update(net_liquidation_after=30000, available_funds_after=5000)
        self.plan["risk_observation"].update(pro_forma_gross_leverage=.84, pro_forma_stress_loss_fraction=.168)
        self.rebind()
        report = propose_multi_asset_batch(self.ledger, self.plan)
        self.assertEqual(report["decision"], "BLOCK")
        self.assertIn("CASH_ACCOUNT_INSUFFICIENT_SETTLED_FUNDS", report["block_reasons"])
        with self.assertRaisesRegex(ValueError, "preflight is blocked"):
            self.replay()

    @unittest.skipUnless(importlib.util.find_spec("scipy"), "Optional portfolio optimizer required: pip install -e .[portfolio]")
    def test_cli_uses_same_new_identity_adapter(self):
        import contextlib
        import io
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from atlaspm.cli import main
        with TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()) as output:
            path = Path(root)/"entry.json"
            path.write_text(json.dumps(self.payload))
            code = main(["portfolio-engine", "--file", str(path)])
            self.assertEqual(code, 0)
            result = json.loads(output.getvalue())
        self.assertEqual(result["decision"], "SYNTHETIC_PAPER_CLOSED_LOOP_COMPLETE")
        self.assertTrue(any(p["identifier"] == "BBB" for p in result["paper_oms"]["account_replay"]["positions"]))


    def test_final_plan_legal_but_buy_prefix_name_sector_or_cash_limit_denies(self):
        cases = (("sector", .4, .1, 1, "NEW_EQUITY_SECTOR_WEIGHT_LIMIT"),
                 ("name", .2, .1, 100, "NEW_EQUITY_NAME_WEIGHT_LIMIT"),
                 ("cash", .1, .1, 100, "NEW_EQUITY_CASH_RESERVE_LIMIT"))
        for kind, new_weight, old_weight, fee, reason in cases:
            with self.subTest(kind=kind):
                self.setUp()
                constraints = deepcopy(self.payload["constraints"])
                if kind == "sector":
                    entry = self.payload["new_positions"]["BBB"]
                    entry["sector"] = "Technology"
                    entry["evidence_sha256"] = entry_digest(entry)
                elif kind == "name":
                    constraints["max_name_weight"] = .334
                else:
                    constraints["min_cash_fraction"] = .566
                self.ledger, self.plan, self.journal, _ = _build_paper_inputs(
                    Account.from_payload(self.payload["account"]), timestamp(self.payload["as_of"], "as_of"),
                    {"symbols": ["BBB", "AAA"], "weights": {"AAA": old_weight, "BBB": new_weight}},
                    constraints, {**self.payload["paper"], "fee_per_order":fee}, .2, self.payload["new_positions"])
                self.buy_first()
                self.rebind()
                self.assertEqual(propose_multi_asset_batch(self.ledger, self.plan)["decision"], "ALLOW_PAPER_INTENT")
                with self.assertRaisesRegex(ValueError, reason):
                    self.replay()
                if kind == "sector":
                    self.matches(quantity=120)
                    with self.assertRaisesRegex(ValueError, reason):
                        self.replay()

    def test_entry_limits_are_required_exact_and_bound_to_preview(self):
        for mutate in (
                lambda: self.plan.pop("entry_portfolio_limits"),
                lambda: self.plan["entry_portfolio_limits"]["equity_sectors"].pop("AAA"),
                lambda: self.plan["entry_portfolio_limits"]["equity_sectors"].update(BBB="Technology"),
                lambda: self.plan["entry_portfolio_limits"].update(max_name_weight=True),
                lambda: self.plan["entry_portfolio_limits"]["sector_limits"].update(Healthcare=1.01)):
            with self.subTest(mutate=mutate):
                self.setUp(); mutate()
                with self.assertRaises(ValueError):
                    self.replay()
        self.setUp()
        self.plan["entry_portfolio_limits"]["max_name_weight"] = .54
        report = propose_multi_asset_batch(self.ledger, self.plan)
        self.assertIn("NEW_EQUITY_PREVIEW_PORTFOLIO_LIMITS_NOT_BOUND", report["block_reasons"])

    def test_existing_held_reductions_remain_available_before_new_entry(self):
        entry = self.payload["new_positions"]["BBB"]
        entry["sector"] = "Technology"; entry["evidence_sha256"] = entry_digest(entry)
        self.ledger, self.plan, self.journal, _ = _build_paper_inputs(
            Account.from_payload(self.payload["account"]), timestamp(self.payload["as_of"], "as_of"),
            {"symbols": ["AAA", "BBB"], "weights": {"AAA": .1, "BBB": .4}},
            self.payload["constraints"], self.payload["paper"], .2, self.payload["new_positions"])
        result = self.replay()
        self.assertEqual(result["decision"], "PAPER_REPLAY_COMPLETED")
        check = result["execution_quote_risk_checks"][-1]["entry_portfolio_risk"]
        self.assertEqual(check["breaches"], [])
        self.assertLess(check["sector_weights"]["Technology"], .6)


    @unittest.skipUnless(importlib.util.find_spec("scipy"), "Optional portfolio optimizer required: pip install -e .[portfolio]")
    def test_existing_adapter_sells_first_without_increasing_strict_gross_cap(self):
        payload = load("unified_portfolio_synthetic.json")
        payload["constraints"].update(method="minimum_variance", min_cash_fraction=.05,
                                      max_gross_exposure=.785, max_name_weight=.555)
        result = run_unified_portfolio(payload)
        self.assertEqual(result["decision"], "SYNTHETIC_PAPER_CLOSED_LOOP_COMPLETE", result)
        self.assertEqual(result["generated_order_intents"][0]["action"], "SELL_EQUITY")
        self.assertGreater(result["paper_oms"]["account_replay"]["unsettled_receivable"], 0)
        self.assertTrue(all(p["gross_to_net_liquidation"] <= .785+1e-8
                            for p in result["paper_oms"]["post_fill_risk_snapshots"]))


    def test_protective_put_cannot_use_proposed_new_equity_as_opening_inventory(self):
        option = next(leg for leg in load("institutional_batch_plan.json")["legs"] if leg["action"] == "BUY_PUT")
        option.update(identifier="BBB-2027-01-15-P-100", underlying="BBB", multiplier=10, strike=100)
        self.plan["legs"].append(option)
        self.rebind()
        with self.assertRaisesRegex(ValueError, "Protective put requires underlying equity"):
            propose_multi_asset_batch(self.ledger, self.plan)


    def test_existing_equity_addition_in_entry_basket_has_same_child_limits(self):
        account = deepcopy(self.payload["account"])
        account["positions"].append({"symbol":"CCC", "sector":"Technology", "shares":100, "mark_price":100})
        account["settled_cash"] = 10000
        constraints = {**self.payload["constraints"], "max_gross_exposure":.9, "min_cash_fraction":.1,
                       "sector_limits":{"Technology":.75,"Healthcare":.6}}
        self.ledger, self.plan, self.journal, _ = _build_paper_inputs(
            Account.from_payload(account), timestamp(self.payload["as_of"], "as_of"),
            {"symbols":["AAA","BBB","CCC"], "weights":{"AAA":13000/30000,"BBB":.1,"CCC":0}},
            constraints, self.payload["paper"], .2, self.payload["new_positions"])
        safe = self.replay()
        self.assertEqual(safe["decision"], "PAPER_REPLAY_COMPLETED")
        self.buy_first(); self.rebind()
        self.assertEqual(self.leg["identifier"], "AAA")
        self.assertNotIn("new_position", self.leg)
        self.assertEqual(propose_multi_asset_batch(self.ledger, self.plan)["decision"], "ALLOW_PAPER_INTENT")
        with self.assertRaisesRegex(ValueError, "NEW_EQUITY_SECTOR_WEIGHT_LIMIT"):
            self.replay()
        self.matches(quantity=30)
        with self.assertRaisesRegex(ValueError, "NEW_EQUITY_SECTOR_WEIGHT_LIMIT"):
            self.replay()

    def test_unknown_delivery_sector_has_clear_closed_error(self):
        with self.assertRaisesRegex(ValueError, "NEW_EQUITY_PORTFOLIO_SECTOR_SCOPE_UNAVAILABLE:DELIVERED"):
            entry_portfolio_risk(self.plan["entry_portfolio_limits"],
                [{"type":"equity", "identifier":"DELIVERED", "market_value":100}],
                net_liquidation=30000, cash=20000, payable=0)


if __name__ == "__main__":
    unittest.main()
