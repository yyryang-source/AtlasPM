"""Existing store -> typed panel -> signed training, using marked fixtures only."""
from contextlib import closing
import csv
from datetime import UTC,datetime,timedelta
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.data import factor_db,market_db
from atlaspm.data import hf_stock5m_security_master_v53 as master
from atlaspm.research import reviewed_export as exporter
from atlaspm.research import reviewed_training as reviewed
from atlaspm.research.real_dataset_v6 import _calendar


@unittest.skipUnless(all(importlib.util.find_spec(n) for n in ("duckdb","pandas_market_calendars","numpy")),"lake/calendar/numeric extras required")
class ReviewedExportTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        before=Path.cwd()
        os.chdir(self.temp.name)
        self.addCleanup(os.chdir,before)
        Path("local_data").mkdir()
        self.output=Path("local_data/review/panel.json")
        self.receipt=Path("local_data/availability.csv")
        self.calendar=_calendar(["2020-01"])
        with closing(market_db.connect(market_db.DB_PATH)) as con,con:
            for i,(day,_,_) in enumerate(_calendar(["2019-12","2020-01"])):
                for j,symbol in enumerate(("AAA","BBB")):
                    con.execute("INSERT INTO equity_daily VALUES (?,?,?,?)",(symbol,day,100*(1+.001*(j+1))**i,"deterministic_test_fixture"))
        factor_db.build("2019-12",source="sqlite",memory="256MB",threads=1)
        factor_db.build("2020-01",source="sqlite",memory="256MB",threads=1)
        claims=[]
        for family in ("fixture_a","fixture_b"):
            evidence=Path("local_data")/(family+".txt")
            evidence.write_text("DETERMINISTIC TEST IDENTITY EVIDENCE "+family,encoding="utf-8")
            sha=hashlib.sha256(evidence.read_bytes()).hexdigest()
            for i,symbol in enumerate(("AAA","BBB")):
                claims.append({"record_id":"listing:"+symbol,"record_type":"IDENTITY","source_family":family,
                    "source_url":"https://example.org/fixture/"+family,"evidence_path":str(evidence),
                    "evidence_sha256":sha,"known_date":"2019-01-01","reviewer":"fixture-reviewer",
                    "state":"ASSERTED","payload":{"security_id":"conid:"+str(9000001+i),
                    "symbol":symbol,"exchange":"XNAS","valid_from":"2019-01-01","valid_to":None}})
        claimfile=Path("local_data/claims.jsonl")
        claimfile.write_text("\n".join(json.dumps(r) for r in claims),encoding="utf-8")
        master.ingest(claimfile)
        self.receipts=[]
        for day,_,close in self.calendar:
            stamp=datetime.fromtimestamp(close/1000,UTC)
            for symbol in ("AAA","BBB"):
                self.receipts.append({"symbol":symbol,"trade_date":day,"observed_at":stamp.isoformat(),
                    "available_at":(stamp+timedelta(minutes=1)).isoformat(),
                    "decision_at":(stamp+timedelta(minutes=2)).isoformat()})
        self.write_receipts()

    def write_receipts(self):
        with self.receipt.open("w",encoding="utf-8",newline="") as handle:
            out=csv.DictWriter(handle,fieldnames=exporter.AVAILABILITY_FIELDS)
            out.writeheader()
            out.writerows(self.receipts)

    def export(self,**kwargs):
        inputs={"source":"sqlite","start":self.calendar[0][0],"end":self.calendar[-1][0],
                "symbols":["AAA","BBB"],"features":["ret_1d","mom_5d"],"availability_csv":self.receipt,
                "output":self.output,"test_fixture":True}
        inputs.update(kwargs)
        return exporter.export_gateway_panel(**inputs)

    def test_actual_factor_gateway_identity_export_and_reviewed_model_training(self):
        report=self.export()
        self.assertEqual(report["rows"],len(self.calendar)*2)
        self.assertFalse(report["training_data_authorized"])
        self.assertEqual(report["data_origin"],"deterministic_test_fixture")
        before=self.output.read_bytes()
        self.assertEqual(report,self.export())
        self.assertEqual(self.output.read_bytes(),before)
        panel=json.loads(before)
        self.assertTrue(panel["synthetic_fixture"])
        self.assertEqual(panel["providers"],["deterministic_test_fixture"])
        self.assertEqual(panel["sessions"][0]["assets"][0]["security_id"],"conid:9000001")
        self.assertAlmostEqual(panel["sessions"][0]["assets"][0]["features"]["mom_5d"],1.001**5-1)
        for day in panel["sessions"]:
            for asset in day["assets"]:
                self.assertLess(asset["observed_at"],asset["available_at"])
                self.assertLess(asset["available_at"],day["close_at"])
        evidence={}
        for role in reviewed.EVIDENCE_ROLES:
            path=Path("local_data")/(role+".txt")
            path.write_text("Offline fixture review only: "+role,encoding="utf-8")
            evidence[role]=str(path)
        evidence["quality_review"]=str(self.output.with_suffix(".lineage.json"))
        db=Path("local_data/research.sqlite3")
        request=reviewed.request_admission(registry_path=db,dataset_path=self.output,config={
            "horizon":1,"minimum_train_sessions":5,"test_sessions":3,"models":["ridge"]},
            evidence=evidence,requester="fixture-requester")
        with patch.dict(os.environ,{"ATLASPM_DATA_REVIEWER":"fixture-reviewer","ATLASPM_DATA_REVIEW_KEY":"a"*64}):
            approval=reviewed.review_template(registry_path=db,request_id=request["request_id"],
                reviewer="fixture-reviewer",decision="APPROVE",reason="Only deterministic data-flow fixture validation")
            reviewed.record_review(registry_path=db,review=approval,signature=reviewed._signature(approval))
            fitted=reviewed.train_reviewed(registry_path=db,request_id=request["request_id"])
        self.assertGreater(fitted["metrics"]["ridge"]["samples"],0)
        self.assertFalse(fitted["real_data_training_performed"])
        self.assertTrue(all(row["security_id"].startswith("conid:") for row in fitted["predictions"]["ridge"]))

    def test_missing_and_future_availability_cannot_be_invented(self):
        self.receipts.pop()
        self.write_receipts()
        with self.assertRaisesRegex(ValueError,"MISSING_AVAILABILITY"):
            self.export()
        self.assertFalse(self.output.exists())
        self.receipts[0]["available_at"]="2099-01-01T21:00:00Z"
        self.write_receipts()
        with self.assertRaisesRegex(ValueError,"LOOKAHEAD"):
            self.export()

    def test_row_budget_and_overwrite_protection(self):
        with self.assertRaisesRegex(ValueError,"BUDGET"):
            self.export(max_rows=2)
        self.assertFalse(self.output.exists())
        self.output.parent.mkdir(parents=True)
        self.output.write_text("user data",encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"OVERWRITE"):
            self.export()
        self.assertEqual(self.output.read_text(),"user data")

    def test_changed_identity_primary_evidence_prevents_publication(self):
        original=exporter.unified.iter_batches
        def change(*args,**kwargs):
            yield from original(*args,**kwargs)
            if args[0].startswith("factors_"):
                Path("local_data/fixture_a.txt").write_text("tampered after source scan",encoding="utf-8")
        with patch.object(exporter.unified,"iter_batches",side_effect=change):
            with self.assertRaisesRegex(ValueError,"IDENTITY_EVIDENCE_CHANGED"):
                self.export()
        self.assertFalse(self.output.exists())

    def test_changed_factor_content_prevents_publication(self):
        original=exporter.unified.iter_batches
        path=factor_db._path("2020-01","sqlite","rth","factors")
        def change(*args,**kwargs):
            yield from original(*args,**kwargs)
            if args[0].startswith("factors_"):
                with path.open("ab") as handle:
                    handle.write(b"mutation")
        with patch.object(exporter.unified,"iter_batches",side_effect=change):
            with self.assertRaisesRegex(ValueError,"SOURCE_CHANGED"):
                self.export()
        self.assertFalse(self.output.exists())

    def test_duplicate_receipts_or_unknown_identity_refused(self):
        self.receipts.append(dict(self.receipts[0]))
        self.write_receipts()
        with self.assertRaisesRegex(ValueError,"DUPLICATE"):
            self.export()
        self.receipts.pop()
        self.write_receipts()
        original=exporter.unified.review_security
        def missing(*args,**kwargs):
            result=original(*args,**kwargs)
            return {**result,"members":[]}
        with patch.object(exporter.unified,"review_security",side_effect=missing):
            with self.assertRaisesRegex(ValueError,"MISSING_PRIOR_KNOWN_IDENTITY"):
                self.export()
        self.assertFalse(self.output.exists())

    def test_fixture_tagged_source_cannot_export_as_external_data(self):
        with self.assertRaisesRegex(ValueError,"FIXTURE_SOURCE_SCOPE"):
            self.export(test_fixture=False)
        self.assertFalse(self.output.exists())

    def test_sqlite_price_revision_invalidates_existing_factor_export(self):
        with closing(market_db.connect(market_db.DB_PATH)) as con,con:
            con.execute("UPDATE equity_daily SET adjusted_close=12345 WHERE symbol='AAA' AND trade_date=?",(self.calendar[0][0],))
        with self.assertRaisesRegex(ValueError,"SOURCE_PRICE_MISMATCH"):
            self.export()
        self.assertFalse(self.output.exists())
