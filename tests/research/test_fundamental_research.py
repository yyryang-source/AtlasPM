"""Deterministic SEC accounting, dated valuation and source-ingress contracts."""
from copy import deepcopy
from contextlib import chdir
from datetime import date, timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from atlaspm.data.api_gateway import Response
from atlaspm.research.alpha_fundamentals import extract, once, research, relative_valuation, main

CIK = "0000000001"
AS_OF = "2025-05-02T12:00:00+00:00"
PRETAX = "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"


def fixture():
    data = {"cik": 1, "facts": {"us-gaap": {}}}
    gaap = data["facts"]["us-gaap"]
    flows = {"Revenues": 1000, "NetIncomeLoss": 100, "OperatingIncomeLoss": 200,
             "NetCashProvidedByUsedInOperatingActivities": 200,
             "PaymentsToAcquirePropertyPlantAndEquipment": 50, "GrossProfit": 400,
             "IncomeTaxExpenseBenefit": 30, PRETAX: 150, "InterestExpense": 10,
             "DepreciationDepletionAndAmortization": 40}
    for tag, value in flows.items():
        rows = []
        for start, end, filed, accession, scale, form in (
            ("2023-01-01", "2023-12-31", "2025-02-01", "annual", .8, "10-K"),
            ("2024-01-01", "2024-12-31", "2025-02-01", "annual", 1., "10-K"),
            ("2024-01-01", "2024-03-31", "2025-05-01", "q1", .2, "10-Q"),
            ("2025-01-01", "2025-03-31", "2025-05-01", "q1", .3, "10-Q"),
        ):
            rows.append(dict(start=start, end=end, filed=filed, accn=accession, val=value*scale, form=form))
        gaap[tag] = {"units": {"USD": rows}}
    stocks = {"Assets": (800, 1000, 900, 1100), "StockholdersEquity": (400, 500, 450, 550),
              "Liabilities": (400, 500, 450, 550), "CashAndCashEquivalentsAtCarryingValue": (40, 50, 50, 60),
              "LongTermDebtCurrent": (10, 20, 10, 20), "LongTermDebtNoncurrent": (60, 70, 60, 70),
              "ShortTermBorrowings": (10, 10, 10, 10), "AssetsCurrent": (200, 250, 230, 270),
              "LiabilitiesCurrent": (100, 125, 115, 135)}
    for tag, values in stocks.items():
        gaap[tag] = {"units": {"USD": [dict(end=end, filed=filed, accn=accn, form=form, val=value)
            for value, (end, filed, accn, form) in zip(values, (
                ("2023-12-31", "2025-02-01", "annual", "10-K"),
                ("2024-12-31", "2025-02-01", "annual", "10-K"),
                ("2024-03-31", "2025-05-01", "q1", "10-Q"),
                ("2025-03-31", "2025-05-01", "q1", "10-Q"))) ]}}
    return data


def valuation():
    return {"symbol": "AAA", "cik": CIK, "security_id": "SYN:AAA", "currency": "USD",
            "identity_reviewed": True, "identity_source_ref": "fixture-identity", "common_equity_only": True,
            "price": {"value": 20, "as_of": "2025-05-01T20:00:00+00:00", "source_ref": "fixture-price", "reviewed": True, "basis": "unadjusted"},
            "shares": {"value": 10, "as_of": "2025-04-30T20:00:00+00:00", "source_ref": "fixture-shares", "reviewed": True,
                       "corporate_actions_reviewed": True, "all_common_classes_equivalent": True},
            "enterprise": {"debt": 100, "cash": 60, "preferred_equity": 0, "noncontrolling_interest": 0,
                           "as_of": "2025-03-31T20:00:00+00:00", "source_ref": "fixture-enterprise", "reviewed": True},
            "forward_eps": {"value": 5, "as_of": "2025-05-01T20:00:00+00:00", "source_ref": "fixture-forecast", "reviewed": True,
                            "security_id": "SYN:AAA", "currency": "USD", "basis": "diluted", "period_start": "2025-05-02", "period_end": "2026-05-01"},
            "industry": {"classification": "fixture-sector", "as_of": "2025-01-01T00:00:00+00:00", "source_ref": "fixture-sector-map", "reviewed": True}}


class FundamentalResearchTests(unittest.TestCase):
    def report(self, data=None, market=None):
        facts = extract(data or fixture(), cik=CIK, as_of=AS_OF)
        return research(facts, symbol="AAA", cik=CIK, as_of=AS_OF, valuation=market)

    def test_ttm_cumulative_bridge_and_average_capital_ratios(self):
        data = fixture()
        facts = extract(data, cik=CIK, as_of=AS_OF)
        ttm = facts["Revenues"]["ttm"]
        self.assertEqual(ttm["value"], 1100)
        self.assertEqual(ttm["method"], "annual_plus_ytd_minus_comparative_ytd")
        self.assertEqual((ttm["start"], ttm["end"]), ("2024-04-01", "2025-03-31"))
        report = self.report(data, valuation())
        m = report["periods"]["ttm"]["metrics"]
        for name, expected in {"gross_margin": .4, "net_margin": .1, "roe": .22, "roa": .11,
                               "free_cash_flow": 165, "pe": 200/110, "pb": 200/550,
                               "ps": 200/1100, "fcf_yield": 165/200,
                               "ev_to_ebitda": 240/264, "ev_to_sales": 240/1100,
                               "roic_accounting_proxy": 176/535, "debt_to_equity": 100/550,
                               "interest_coverage": 20}.items():
            with self.subTest(name=name):
                self.assertEqual(m[name]["status"], "AVAILABLE")
                self.assertAlmostEqual(m[name]["value"], expected)
        self.assertEqual(report["forward_pe"]["value"], 4)
        self.assertEqual(report["market_cap"], 200)
        self.assertEqual(report["enterprise_value"], 240)
        self.assertFalse(report["point_in_time_verified"])
        self.assertFalse(report["live_execution_enabled"])

    def test_filing_date_cutoff_and_later_restatement(self):
        data = fixture()
        row = deepcopy(data["facts"]["us-gaap"]["Revenues"]["units"]["USD"][-1])
        row.update(val=333, filed="2025-05-03", form="10-Q/A", accn="amended")
        data["facts"]["us-gaap"]["Revenues"]["units"]["USD"].append(row)
        for cutoff, expected in ((AS_OF, 300), ("2025-05-03T23:59:59+00:00", 300),
                                 ("2025-05-04T00:00:00+00:00", 333)):
            with self.subTest(cutoff=cutoff):
                facts = extract(data, cik=CIK, as_of=cutoff)
                self.assertEqual(facts["Revenues"]["quarter"]["value"], expected)

    def test_same_period_conflict_does_not_choose_arbitrary_value(self):
        data = fixture()
        rows = data["facts"]["us-gaap"]["Revenues"]["units"]["USD"]
        rows.append({**rows[-1], "val": 999})
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            extract(data, cik=CIK, as_of=AS_OF)

    def test_superseded_conflicting_vintage_is_order_independent(self):
        for reverse in (False, True):
            data = fixture()
            rows = data["facts"]["us-gaap"]["Revenues"]["units"]["USD"]
            original = rows[-1]
            rows.extend([{**original, "filed": "2025-04-20", "val": 200},
                         {**original, "filed": "2025-04-20", "val": 201}])
            if reverse:
                rows.reverse()
            self.assertEqual(extract(data, cik=CIK, as_of=AS_OF)["Revenues"]["quarter"]["value"], 300)

    def test_four_contiguous_quarters_and_no_gap_filling(self):
        rows = [dict(start=s, end=e, filed="2025-02-01", accn="annual", val=i+1, form="10-K")
                for i, (s, e) in enumerate((("2024-01-01", "2024-03-31"), ("2024-04-01", "2024-06-30"),
                                            ("2024-07-01", "2024-09-30"), ("2024-10-01", "2024-12-31")))]
        data = {"cik": 1, "facts": {"us-gaap": {"Revenues": {"units": {"USD": rows}}}}}
        self.assertEqual(extract(data, cik=CIK, as_of=AS_OF)["Revenues"]["ttm"]["value"], 10)
        rows.pop(1)
        self.assertNotIn("ttm", extract(data, cik=CIK, as_of=AS_OF)["Revenues"])

    def test_conflicting_ttm_constructions_are_unavailable(self):
        rows = [dict(start=s, end=e, filed="2025-02-01", accn="annual", val=1, form="10-K")
                for s, e in (("2024-01-01", "2024-03-31"), ("2024-04-01", "2024-06-30"),
                             ("2024-07-01", "2024-09-30"), ("2024-10-01", "2024-12-31"))]
        rows.append(dict(start="2024-01-01", end="2024-12-31", filed="2025-02-01", accn="annual", val=5, form="10-K"))
        data = {"cik": 1, "facts": {"us-gaap": {"Revenues": {"units": {"USD": rows}}}}}
        result = extract(data, cik=CIK, as_of=AS_OF)["Revenues"]
        self.assertNotIn("ttm", result)
        self.assertEqual(result["ttm_unavailable_reason"], "INCONSISTENT_TTM_METHODS")

    def test_ytd_cash_flow_not_misclassified_as_a_quarter(self):
        data = fixture()
        rows = data["facts"]["us-gaap"]["NetCashProvidedByUsedInOperatingActivities"]["units"]["USD"]
        for row in rows[-2:]:
            row["end"] = row["end"].replace("03-31", "06-30")
            row["filed"] = "2025-08-01"
            row["val"] *= 2
        facts = extract(data, cik=CIK, as_of="2025-08-02T00:00:00+00:00")
        cfo = facts["NetCashProvidedByUsedInOperatingActivities"]
        self.assertNotIn("quarter", cfo)
        self.assertEqual(cfo["ttm"]["value"], 240)

    def test_period_and_vintage_mismatch_blocks_ratios(self):
        data = fixture()
        data["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"][-1]["accn"] = "other"
        report = self.report(data)
        self.assertEqual(report["periods"]["quarter"]["metrics"]["net_margin"]["status"], "UNAVAILABLE")

    def test_missing_debt_component_is_not_assumed_zero(self):
        data = fixture()
        del data["facts"]["us-gaap"]["ShortTermBorrowings"]
        m = self.report(data)["periods"]["ttm"]["metrics"]
        for name in ("debt_to_equity", "debt_to_ebitda", "roic_accounting_proxy"):
            self.assertEqual(m[name]["status"], "UNAVAILABLE")

    def test_growth_and_loss_denominator_policy(self):
        report = self.report()
        annual = report["periods"]["annual"]["metrics"]
        self.assertAlmostEqual(annual["revenue_growth_yoy"]["value"], .25)
        self.assertAlmostEqual(report["periods"]["quarter"]["metrics"]["net_income_growth_yoy"]["value"], .5)
        data = fixture()
        for row in data["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]:
            row["val"] *= -1
        m = self.report(data, valuation())["periods"]["ttm"]["metrics"]
        self.assertEqual(m["pe"]["status"], "UNAVAILABLE")
        self.assertEqual(m["net_margin"]["value"], -.1)

    def test_no_valuation_and_no_forecast_are_explicitly_unavailable(self):
        report = self.report()
        for name in ("pe", "pb", "ps", "ev_to_ebitda", "fcf_yield"):
            self.assertEqual(report["periods"]["ttm"]["metrics"][name]["status"], "UNAVAILABLE")
        self.assertEqual(report["forward_pe"]["status"], "UNAVAILABLE")
        market = valuation()
        del market["forward_eps"]
        del market["enterprise"]
        report = self.report(market=market)
        self.assertEqual(report["forward_pe"]["status"], "UNAVAILABLE")
        self.assertEqual(report["periods"]["ttm"]["metrics"]["ev_to_sales"]["status"], "UNAVAILABLE")
        self.assertEqual(report["periods"]["ttm"]["metrics"]["pe"]["status"], "AVAILABLE")

    def test_unreviewed_adjusted_stale_future_and_wrong_identity_valuation_rejected(self):
        changes = [lambda v: v.update(identity_reviewed=False), lambda v: v.update(cik="0000000002"),
                   lambda v: v["price"].update(basis="adjusted"), lambda v: v["shares"].update(value=True),
                   lambda v: v["shares"].update(corporate_actions_reviewed=False),
                   lambda v: v["price"].update(as_of="2025-06-01T00:00:00+00:00"),
                   lambda v: v["price"].update(as_of="2024-06-01T00:00:00+00:00"),
                   lambda v: v["forward_eps"].update(period_start="2024-01-01"),
                   lambda v: v["enterprise"].pop("noncontrolling_interest")]
        for index, change in enumerate(changes):
            market = valuation()
            change(market)
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.report(market=market)

    def test_nonfinite_bool_and_oversize_sec_values_rejected(self):
        for value in (float("nan"), float("inf"), True, 10**500):
            data = fixture()
            data["facts"]["us-gaap"]["Revenues"]["units"]["USD"][-1]["val"] = value
            with self.subTest(value=str(value)[:20]), self.assertRaises(ValueError):
                extract(data, cik=CIK, as_of=AS_OF)

    def test_once_feeds_numeric_research_to_existing_inbox_with_bounded_context(self):
        captured = []
        response = Response("sec", "fixture-request", AS_OF, json.dumps(fixture()).encode())
        result = once(symbol="AAA", cik=CIK, gateway=SimpleNamespace(fetch=lambda *a: response),
                      writer=lambda **kwargs: captured.append(kwargs) or 1, valuation=valuation())
        self.assertEqual(result, 1)
        self.assertLessEqual(len(captured[0]["text"]), 24000)
        body = json.loads(captured[0]["text"])
        self.assertEqual(body["periods"]["ttm"]["metrics"]["free_cash_flow"]["value"], 165)
        self.assertEqual(body["source"]["request_id"], "fixture-request")
        self.assertFalse(body["source"]["point_in_time_verified"])
        self.assertEqual(captured[0]["symbols"], ["AAA"])
        self.assertLessEqual(captured[0]["ttl"], 5*86400)

    def test_repeated_fetch_deduplicates_unchanged_facts_independently_of_receipt_time(self):
        captured = []
        for stamp in (AS_OF, "2025-05-02T12:01:00+00:00"):
            response = Response("sec", "fixture-request-"+stamp, stamp, json.dumps(fixture()).encode())
            once(symbol="AAA", cik=CIK, gateway=SimpleNamespace(fetch=lambda *a: response),
                 writer=lambda **kwargs: captured.append(kwargs) or 1)
        self.assertEqual(captured[0]["source_revision"], captured[1]["source_revision"])
        self.assertNotEqual(captured[0]["received_at"], captured[1]["received_at"])

    def test_fetch_cli_connects_to_gateway_and_existing_inbox(self):
        response = Response("sec", "fixture-request", AS_OF, json.dumps(fixture()).encode())
        with TemporaryDirectory() as tmp, chdir(tmp), patch("sys.argv", ["fundamentals", "--fetch-sec", "--ingest",
                "--symbol", "AAA", "--cik", CIK, "--output", "local_data/report.json"]), \
                patch("atlaspm.research.alpha_fundamentals.DEFAULT_GATEWAY.fetch", return_value=response) as fetch, \
                patch("atlaspm.research.alpha_fundamentals.ingest", return_value=1) as writer:
            self.assertEqual(main(), 0)
            fetch.assert_called_once()
            writer.assert_called_once()
            report = json.loads(Path("local_data/report.json").read_text())
            self.assertEqual(report["inbox_evidence_added"], 1)
            self.assertEqual(report["source"]["provider"], "sec")

    def test_cli_reads_local_evidence_without_network_or_order_access(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)/"local_data"
            folder.mkdir()
            (folder/"facts.json").write_text(json.dumps(fixture()))
            out = subprocess.run([sys.executable, "-m", "atlaspm.research.alpha_fundamentals",
                "--companyfacts", "local_data/facts.json", "--symbol", "AAA", "--cik", CIK,
                "--as-of", AS_OF, "--output", "local_data/report.json"], cwd=tmp, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            report = json.loads((folder/"report.json").read_text())
            self.assertEqual(report["source"]["delivery"], "local_file_unverified")
            self.assertFalse(report["broker_order_submission_enabled"])
            self.assertIn("selected_facts", report)


class FundamentalComparisonTests(unittest.TestCase):
    def report(self):
        return research(extract(fixture(), cik=CIK, as_of=AS_OF), symbol="AAA", cik=CIK, as_of=AS_OF, valuation=valuation())

    def row(self, index, *, historical=False):
        day = date(2025, 4, 30)-timedelta(days=index) if historical else date(2025, 5, 1)
        return {"symbol": "AAA" if historical else f"P{index}", "cik": CIK if historical else str(index+2).zfill(10),
                "industry": "fixture-sector", "industry_as_of": "2025-01-01T00:00:00+00:00", "as_of": day.isoformat()+"T20:00:00+00:00",
                "reviewed": True, "source_ref": "fixture", "currency": "USD", "basis": "ttm_common_equity",
                "metrics": {"pe": index+1}, "valuation_inputs_sha256": "a"*64}

    def test_industry_median_and_historical_midrank(self):
        result = relative_valuation(self.report(), valuation=valuation(), peers=[self.row(i) for i in range(3)],
                                    history=[self.row(i, historical=True) for i in range(20)])
        pe = result["metrics"]["pe"]
        self.assertEqual(pe["peers"]["median"], 2)
        self.assertAlmostEqual(pe["peers"]["relative_to_median"], (200/110)/2-1)
        self.assertEqual(pe["history"]["midrank_percentile"], 1/20)

    def test_insufficient_wrong_industry_and_stale_peers_not_filled(self):
        peers = [self.row(i) for i in range(4)]
        peers[0]["industry"] = "other"
        peers[1]["as_of"] = "2025-01-02T20:00:00+00:00"
        result = relative_valuation(self.report(), valuation=valuation(), peers=peers)
        self.assertEqual(result["metrics"]["pe"]["peers"]["status"], "UNAVAILABLE")
        self.assertEqual(result["metrics"]["pe"]["peers"]["observations"], 2)

    def test_future_duplicate_and_wrong_historical_identity_rejected(self):
        future = self.row(0)
        future["as_of"] = "2026-01-01T00:00:00+00:00"
        for peers in ([future], [self.row(0), self.row(0)]):
            with self.assertRaises(ValueError):
                relative_valuation(self.report(), valuation=valuation(), peers=peers)
        with self.assertRaises(ValueError):
            relative_valuation(self.report(), valuation=valuation(), history=[self.row(0)])
