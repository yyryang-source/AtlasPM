"""Actual SQLite Gateway observations; explicitly marked deterministic fixtures."""
from contextlib import closing, redirect_stdout
import csv
import hashlib
import importlib.util
from datetime import UTC, datetime, timedelta
import io
import json
from math import prod
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.data import market_db
from atlaspm.research import industry_research as industry, intelligence
from atlaspm.research.reviewed_export import AVAILABILITY_FIELDS


@unittest.skipUnless(all(importlib.util.find_spec(m) for m in ("duckdb","pandas_market_calendars")),"calendar and lake extras required")
class IndustryResearchTests(unittest.TestCase):
    def setUp(self):
        root=TemporaryDirectory()
        self.addCleanup(root.cleanup)
        before=Path.cwd()
        os.chdir(root.name)
        self.addCleanup(os.chdir,before)
        Path("local_data").mkdir()
        self.symbols=["AAA","BBB","CCC","DDD"]
        self.calendar=industry._calendar(["2020-01","2020-02","2020-03","2020-04"])
        self.start,self.end=self.calendar[0][0],self.calendar[-1][0]
        self.cutoff=(datetime.fromtimestamp(self.calendar[-1][2]/1000,UTC)+timedelta(hours=1)).isoformat()
        self.classpath=Path("local_data/industry.csv")
        self.availpath=Path("local_data/availability.csv")
        self.evidencepath=Path("local_data/evidence.json")
        self.identity={s:f"conid:{i+1}" for i,s in enumerate(self.symbols)}
        self.classes=[dict(symbol=s,industry="Tech" if i<2 else "Health",start_date="2019-01-01",
            end_date="",security_id=self.identity[s],available_at="2018-12-01T00:00Z") for i,s in enumerate(self.symbols)]
        self.write_classes()
        self.availability=[]
        self.prices={}
        self.changes={s:[] for s in self.symbols}
        with closing(market_db.connect(market_db.DB_PATH)) as con,con:
            for j,s in enumerate(self.symbols):
                price=100+j
                for i,(day,_,close) in enumerate(self.calendar):
                    if i:
                        # Latest 21 sessions reverse the ranking of the prior 21.
                        trend=.003 if i>=len(self.calendar)-21 else -.002
                        change=(trend if j<2 else -trend)+(.0002 if j%2 else -.0002)
                        self.changes[s].append(change)
                        price*=1+change
                    self.prices[s,day]=price
                    con.execute("INSERT INTO equity_daily VALUES (?,?,?,?)",(s,day,price,"deterministic_test_fixture"))
                    stamp=datetime.fromtimestamp(close/1000,UTC)
                    self.availability.append(dict(symbol=s,trade_date=day,observed_at=stamp.isoformat(),
                        available_at=(stamp+timedelta(minutes=1)).isoformat(),decision_at=(stamp+timedelta(minutes=2)).isoformat()))
        self.write_availability()
        self.certify()

    def write_classes(self):
        with self.classpath.open("w",newline="") as h:
            writer=csv.DictWriter(h,fieldnames=["symbol","industry","start_date","end_date","security_id","available_at"])
            writer.writeheader();writer.writerows(self.classes)

    def write_availability(self):
        with self.availpath.open("w",newline="") as h:
            writer=csv.DictWriter(h,fieldnames=AVAILABILITY_FIELDS)
            writer.writeheader();writer.writerows(self.availability)

    def params(self,**changes):
        return {**dict(start=self.start,end=self.end,symbols=self.symbols,industry_csv=str(self.classpath),
            availability_csv=str(self.availpath),evidence=str(self.evidencepath),portfolio=None),**changes}

    def review(self,**changes):
        return industry.review(**self.params(**changes),as_of=self.cutoff)

    def certify(self,**changes):
        preview=self.review(evidence=None)
        self.assertEqual(preview["reason"],"EXACT_PRICE_VINTAGE_AND_IDENTITY_REVIEW_REQUIRED")
        evidence={"schema":industry.SCHEMA,**preview["observed_evidence"],"identity":self.identity,
            "universe_known_at":"2019-01-01T00:00Z","price_basis":"point_in_time_adjusted_close",
            "rights_reviewed":True,"pit_reviewed":True,"source_ref":"deterministic test review only",
            "data_origin":"deterministic_test_fixture","universe_scope":{"asset_type":"stock","currency":"USD",
                "calendar":"XNYS","classification_scheme":"fixture industry single level"},**changes}
        self.evidencepath.write_text(json.dumps(evidence))

    def test_numeric_strength_rotation_neutralization_and_concentration(self):
        before=hashlib.sha256(market_db.DB_PATH.read_bytes()).hexdigest()
        portfolio=dict(as_of=self.cutoff,weights={"conid:1":.3,"conid:2":.3,"conid:3":.1,"conid:4":.1},
            cash_weight=.2,industry_limit=.5,equity_only=True,reviewed=True,source_ref="fixture holdings valuation")
        out=self.review(portfolio=portfolio)
        self.assertEqual(out["status"],"DESCRIPTIVE_INDUSTRY_RESEARCH_COMPLETED")
        rows={r["industry"]:r for r in out["industries"]}
        for horizon in (5,21,63):
            expected=prod(1+(a+b)/2 for a,b in zip(self.changes["AAA"][-horizon:],self.changes["BBB"][-horizon:]))-1
            self.assertAlmostEqual(rows["Tech"]["returns"][str(horizon)]["value"],expected,12)
            self.assertAlmostEqual(rows["Tech"]["returns"][str(horizon)]["relative_to_universe"]["value"],expected,12)
        self.assertEqual(out["rotation"]["rank_change"],{"Health":-1,"Tech":1})
        self.assertEqual(rows["Tech"]["rank_21"],1)
        neutral=out["industry_neutral_momentum"]
        self.assertEqual(neutral["status"],"AVAILABLE")
        self.assertAlmostEqual(neutral["values"]["AAA"]+neutral["values"]["BBB"],0)
        self.assertAlmostEqual(neutral["values"]["CCC"]+neutral["values"]["DDD"],0)
        self.assertAlmostEqual(out["concentration"]["risky_sleeve_hhi"],.625)
        self.assertAlmostEqual(out["concentration"]["effective_industry_count"],1.6)
        self.assertEqual(out["concentration"]["exceeds_declared_limit"],["Tech"])
        for field in ("numeric_eligible","trade_authorized","point_in_time_verified","source_authenticity_verified"):
            self.assertFalse(out[field])
        self.assertEqual(out["capital_flows"]["status"],"UNAVAILABLE")
        self.assertEqual(out["volume_price_flow_proxy"]["status"],"UNAVAILABLE")
        json.dumps(out,allow_nan=False)
        self.assertEqual(hashlib.sha256(market_db.DB_PATH.read_bytes()).hexdigest(),before)

    def test_missing_inputs_and_exact_vintage_required(self):
        for changes,reason in (({"industry_csv":None},"DATED_CLASSIFICATION_AND_PRICE_AVAILABILITY_REQUIRED"),
                ({"industry_csv":"local_data/missing.csv"},"CLASSIFICATION_OR_AVAILABILITY_FILE_MISSING"),
                ({"evidence":None},"EXACT_PRICE_VINTAGE_AND_IDENTITY_REVIEW_REQUIRED"),
                ({"evidence":"local_data/missing.json"},"EXACT_PRICE_VINTAGE_AND_IDENTITY_REVIEW_REQUIRED")):
            with self.subTest(changes=changes):
                self.assertEqual(self.review(**changes)["reason"],reason)
        with closing(market_db.connect(market_db.DB_PATH)) as con,con:
            con.execute("UPDATE equity_daily SET adjusted_close=adjusted_close*1.001 WHERE symbol='AAA'")
        self.assertEqual(self.review()["reason"],"PRICE_VINTAGE_OR_CLASSIFICATION_EVIDENCE_CHANGED")

    def test_missing_price_is_not_survivor_reweighting(self):
        with closing(market_db.connect(market_db.DB_PATH)) as con,con:
            con.execute("DELETE FROM equity_daily WHERE symbol='AAA' AND trade_date=?",(self.calendar[20][0],))
        self.assertEqual(self.review()["reason"],"PRICE_SESSION_COVERAGE_INCOMPLETE")

    def test_classification_must_be_known_at_interval_start(self):
        self.classes[0]["available_at"]="2020-01-03T00:00Z"
        self.write_classes();self.certify()
        self.assertEqual(self.review()["reason"],"CLASSIFICATION_NOT_KNOWN_AT_HISTORICAL_CLOSE")
        self.classes[0]["available_at"]="2019-01-01T00:00Z"
        self.classes[0]["security_id"]="conid:99"
        self.write_classes();self.certify()
        self.assertEqual(self.review()["reason"],"HISTORICAL_SECURITY_IDENTITY_CHANGED")

    def test_historical_membership_change_uses_prior_close(self):
        # Swap two symbols for the final date; final return still uses old groups.
        prior=self.review()
        for i,new in ((0,"Health"),(2,"Tech")):
            old=self.classes[i]
            old["end_date"]=self.calendar[-2][0]
            self.classes.append({**old,"industry":new,"start_date":self.end,"end_date":""})
        self.write_classes();self.certify()
        out=self.review()
        self.assertEqual(out["classification_changes"],2)
        for old,new in zip(prior["industries"],out["industries"]):
            self.assertEqual(old["returns"],new["returns"])
            self.assertNotEqual(old["current_members"],new["current_members"])

    def test_missing_historical_mapping_and_small_group_are_explicit(self):
        self.classes[0]["start_date"]=self.calendar[1][0]
        self.write_classes();self.certify()
        self.assertEqual(self.review()["reason"],"HISTORICAL_CLASSIFICATION_COVERAGE_INCOMPLETE")
        self.classes[0]["start_date"]="2019-01-01"
        self.classes[0]["industry"]="Health"
        self.write_classes();self.certify()
        out=self.review()
        tech=next(r for r in out["industries"] if r["industry"]=="Tech")
        self.assertEqual(tech["returns"]["21"]["status"],"UNAVAILABLE")
        self.assertIsNone(tech["rank_21"])
        self.assertEqual(out["rotation"]["status"],"UNAVAILABLE")
        self.assertEqual(out["industry_neutral_momentum"]["status"],"UNAVAILABLE")

    def test_availability_bounds_and_universe_lookahead(self):
        self.certify(universe_known_at="2020-01-02T15:00Z")
        self.assertEqual(self.review()["reason"],"UNIVERSE_NOT_KNOWN_BEFORE_FIRST_SESSION")
        self.availability[0]["available_at"]="2019-01-01T00:00Z"
        self.write_availability()
        with self.assertRaisesRegex(ValueError,"LOOKAHEAD"):
            self.review()

    def test_evidence_cannot_relabel_fixture_or_identity(self):
        self.certify(data_origin="external_data")
        with self.assertRaisesRegex(ValueError,"FIXTURE_ORIGIN"):
            self.review()
        self.certify(identity={s:"conid:1" for s in self.symbols})
        with self.assertRaisesRegex(ValueError,"TYPED_FIXED_IDENTITY"):
            self.review()
        self.certify(pit_reviewed=False)
        with self.assertRaisesRegex(ValueError,"EVIDENCE_CONTRACT"):
            self.review()

    def test_portfolio_unknown_and_stale_do_not_hide_exposure(self):
        base=dict(as_of=self.cutoff,weights={"conid:99":1},cash_weight=0,industry_limit=.5,
            equity_only=True,reviewed=True,source_ref="test holdings review")
        self.assertEqual(self.review(portfolio=base)["concentration"]["reason"],"PORTFOLIO_HAS_UNCLASSIFIED_SECURITY")
        self.assertEqual(self.review(portfolio={**base,"as_of":"2020-01-01T00:00Z"})["concentration"]["reason"],"PORTFOLIO_WEIGHTS_STALE_OR_FUTURE")
        with self.assertRaisesRegex(ValueError,"WEIGHT_SUM"):
            self.review(portfolio={**base,"weights":{"conid:1":.5}})
        yesterday=(datetime.fromisoformat(self.cutoff)-timedelta(hours=23)).isoformat()
        self.assertEqual(self.review(portfolio={**base,"as_of":yesterday})["concentration"]["reason"],"PORTFOLIO_AND_CLASSIFICATION_DATES_DIFFER")
        cash=self.review(portfolio={**base,"weights":{},"cash_weight":1})["concentration"]
        self.assertEqual(cash["risky_sleeve_unavailable_reason"],"ALL_CASH_NO_RISKY_EQUITY_HOLDINGS")

    def test_common_universe_scope_and_missing_availability(self):
        self.certify(universe_scope={"asset_type":"etf","currency":"USD","calendar":"XNYS","classification_scheme":"fixture"})
        with self.assertRaisesRegex(ValueError,"COMMON_STOCK"):
            self.review()
        self.availability.pop()
        self.write_availability()
        self.assertEqual(self.review()["reason"],"PRICE_AVAILABILITY_COVERAGE_INCOMPLETE")

    def test_unified_cli_and_identity_bound_central_descriptive_review(self):
        from atlaspm.cli import main
        from atlaspm.framework import configuration
        task={"route":"industry","params":self.params()}
        Path("local_data/request.json").write_text(json.dumps({"route":"local_specialists","as_of":self.cutoff,"tasks":[task]}))
        Path("local_data/config.toml").write_text(configuration.EXAMPLE)
        stream=io.StringIO()
        with patch("atlaspm.framework.system_runtime._paused",return_value=False),redirect_stdout(stream):
            code=main(["system","research","--config","local_data/config.toml","--file","local_data/request.json"])
        self.assertEqual(code,0)
        result=json.loads(stream.getvalue())
        item=result["tasks"][0]
        self.assertEqual(item["status"],"LOCAL_REVIEW_COMPLETED")
        self.assertEqual(result["network_calls"],0)
        identity={"provider_id":"AAA","asset_type":"stock"}
        receipt=intelligence.specialist_decision_receipt(task,item,security_id="conid:1",identity=identity,as_of=self.cutoff)
        self.assertEqual((receipt["category"],receipt["action"]),("industry","NO_TRADE"))
        bindings=[{"kind":"price_move","subject":"conid:1","identity":identity,"task":task}]
        intelligence.validate_local_bindings(bindings)
        dossier=intelligence.joint_specialist_review(bindings,result,as_of=self.cutoff)["dossiers"][0]
        self.assertEqual(dossier["coverage"]["industry"],"descriptive_reviewed")
        self.assertEqual(dossier["numeric_count"],0)
        self.assertFalse(dossier["trade_authorized"])
        for sid,typ in (("conid:2","stock"),("conid:1","etf")):
            denied=intelligence.specialist_decision_receipt(task,item,security_id=sid,identity={**identity,"asset_type":typ},as_of=self.cutoff)
            self.assertEqual(denied["status"],"BLOCKED_NO_MATCHING_SPECIALIST_OUTPUT")
        task["params"]["evidence"]=None
        missing=intelligence.local_specialist_tasks([task],as_of=self.cutoff)["tasks"][0]
        self.assertEqual(intelligence.specialist_decision_receipt(task,missing,security_id="conid:1",identity=identity,as_of=self.cutoff)["status"],"BLOCKED_NO_MATCHING_SPECIALIST_OUTPUT")

    def test_bounded_schema_and_numerical_boundary(self):
        with self.assertRaisesRegex(ValueError,"UNIVERSE_BUDGET"):
            self.review(symbols=self.symbols*9)
        self.classes.append(dict(self.classes[0]))
        self.write_classes()
        with self.assertRaisesRegex(ValueError,"OVERLAPPING"):
            self.review()
        self.assertEqual(industry._rank({"a":1,"b":1,"c":0}),{"a":1,"b":1,"c":3})
        self.assertEqual(industry._window([-.9999999999999999]*63,63)["reason"],"NUMERICAL_RETURN_BOUNDARY")


class IndustryDependencyTests(unittest.TestCase):
    def test_missing_optional_dependency_is_structured_and_actionable(self):
        for absent in ("pandas_market_calendars","duckdb"):
            def load(name):
                if name==absent:
                    raise ModuleNotFoundError(name)
                return object()
            with self.subTest(absent=absent),patch.object(industry,"import_module",side_effect=load):
                task={"route":"industry","params":dict(start="2020-01-02",end="2020-01-03",
                    symbols=["AAA","BBB","CCC","DDD"],industry_csv="local_data/industry.csv",
                    availability_csv="local_data/availability.csv",evidence=None,portfolio=None)}
                report=intelligence.local_specialist_tasks([task],as_of="2020-01-04T00:00Z")["tasks"][0]["report"]
                self.assertEqual(report["status"],"UNAVAILABLE")
                self.assertEqual(report["missing_dependency"],absent)
                self.assertIn("calendar,lake",report["install_command"])


if __name__=="__main__":
    unittest.main()
