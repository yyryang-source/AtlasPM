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

    def replay_source(self, *, omit_slot=None, minutes=5, shares=5000., strict=True, exit_day=None):
        import duckdb
        from atlaspm.data import hf_stock5m as hf
        path=hf.output_path("2020-01")
        path.parent.mkdir(parents=True,exist_ok=True)
        with closing(duckdb.connect()) as con:
            con.execute("CREATE TABLE sessions(d DATE, o BIGINT, c BIGINT)")
            con.executemany("INSERT INTO sessions VALUES (?,?,?)",self.calendar)
            con.execute(f"""COPY (
                SELECT symbol,d AS trade_date_et,o+n*300000 AS timestamp_ms,
                    CASE WHEN n=0 THEN 100.0 ELSE 101.0 END::DOUBLE AS open,
                    104::DOUBLE AS high,99::DOUBLE AS low,
                    CASE WHEN symbol='AAA' THEN 103.0 ELSE 101.5 END::DOUBLE AS close,
                    ({shares}+n)::DOUBLE AS volume_shares,{minutes}::BIGINT AS source_minute_bars,
                    {minutes}::BIGINT AS unique_source_minutes
                FROM sessions CROSS JOIN (VALUES ('AAA'),('BBB')) t(symbol)
                CROSS JOIN range(78) b(n) WHERE n <> {omit_slot if omit_slot is not None else -1}
                    AND (symbol <> 'AAA' OR d < DATE '{exit_day or "2020-02-01"}')
            ) TO '{hf._quote(path)}' (FORMAT PARQUET)""")
        factor_db.build("2020-01",source="hf",memory="256MB",threads=1,strict_calendar=strict)
        lineage=exporter.unified_pipeline.factor_preflight("2020-01","2020-01")
        self.assertTrue(lineage["structural_preflight_passed"],lineage)
        self.scope_path=Path("local_data/replay-scope.json")
        self.scope={"start":self.calendar[0][0],"end":self.calendar[-1][0],
            "data_origin":"deterministic_test_fixture","factor_lineage_id":lineage["evidence_id"],
            "symbol_to_security_id":{"AAA":"conid:9000001","BBB":"conid:9000002"},
            "sectors":{"conid:9000001":"A","conid:9000002":"B"},
            "universe_known_at":"2019-12-31T18:00:00Z","price_adjustment":"unadjusted",
            "volume_unit":"shares","backtest_rights_reviewed":True,"source_reference":"TEST FIXTURE ONLY"}

    def replay_export(self, **override):
        self.scope_path.write_text(json.dumps({**self.scope,**override}),encoding="utf-8")
        return self.export(source="hf",features=["intraday_return"],backtest_scope=self.scope_path)

    def test_complete_gateway_to_independent_review_and_execution(self):
        from atlaspm.research import reviewed_backtest as replay
        self.replay_source()
        report=self.replay_export()
        self.assertEqual(report["regular_session_bars"],2*78*len(self.calendar))
        self.assertFalse(report["formal_backtest_authorized"])
        self.assertFalse(report["point_in_time_verified"])
        self.assertEqual(report["source_price_adjustment"],"UNVERIFIED_HF_RAW")
        self.assertEqual(report,self.replay_export())
        panel=json.loads(self.output.read_bytes())
        self.assertEqual(panel["mode"],"reviewed_backtest")
        self.assertEqual(panel["sessions"][0]["open_at"],"2020-01-02T14:30:00+00:00")
        first=panel["sessions"][0]["assets"][0]
        self.assertEqual((first["open"],first["close"],first["volume"]),(100.,103.,sum(range(5000,5078))))
        evidence={}
        for role in reviewed.EVIDENCE_ROLES:
            path=Path("local_data")/(role+".json")
            path.write_text(json.dumps({"role":role,"start":self.scope["start"],"end":self.scope["end"],
                "security_ids":sorted(panel["sectors"]),"assertion":"no_events_in_exact_scope",
                "events":[],"source_reference":"TEST FIXTURE ONLY"}),encoding="utf-8")
            evidence[role]=str(path)
        evidence["quality_review"]=str(self.output.with_suffix(".lineage.json"))
        evidence["data_rights"]=str(self.scope_path)
        db=Path("local_data/registry.sqlite3")
        request=replay.request_admission(registry_path=db,dataset_path=self.output,evidence=evidence,
            requester="fixture-researcher",config={"score_feature":"intraday_return","top_k":1})
        key=request["request_id"]
        with self.assertRaisesRegex(ValueError,"APPROVAL_REQUIRED"):
            replay.run_reviewed(registry_path=db,request_id=key)
        with patch.dict(os.environ,{"ATLASPM_BACKTEST_REVIEWER":"fixture-reviewer","ATLASPM_BACKTEST_REVIEW_KEY":"c"*64}):
            approval=replay.review_template(registry_path=db,request_id=key,reviewer="fixture-reviewer",
                decision="APPROVE",reason="Deterministic replay fixture validation only")
            replay.record_review(registry_path=db,review=approval,signature=replay.sign_review(approval))
            result=replay.run_reviewed(registry_path=db,request_id=key)
            self.assertFalse(result["real_data_backtest_performed"])
            trades=result["simulation"]["trades"]
            self.assertTrue(trades)
            self.assertEqual({t["symbol"] for t in trades},{"conid:9000001"})
            self.assertTrue(all(t["signal_date"]<t["date"] for t in trades))
            self.scope_path.write_text("{}",encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"EVIDENCE_CHANGED"):
                replay.run_reviewed(registry_path=db,request_id=key)

    def action_claims(self, *, exit_day=None):
        day = exit_day or "2020-01-07"
        payload = {"kind": "CASH_EXIT" if exit_day else "CASH_DIVIDEND", "effective_date": day,
                   "security_id": "conid:9000001", "value": "90" if exit_day else "1.25",
                   "currency": "USD", "successor_id": None, "new_symbol": None}
        claims = []
        for line in Path("local_data/claims.jsonl").read_text().splitlines():
            row = json.loads(line)
            if row["record_id"] != "listing:AAA":
                continue
            row["known_date"] = "2019-12-15"
            if exit_day:
                row["payload"]["valid_to"] = day
                claims.append(row)
            claims.append({**row, "record_id": "event:AAA", "record_type": "ACTION", "payload": payload})
        path = Path("local_data/actions.jsonl")
        path.write_text("\n".join(json.dumps(r) for r in claims), encoding="utf-8")
        master.ingest(path)
        return {"kind": "CASH_MERGER" if exit_day else "CASH_DIVIDEND", "event_id": "event:AAA",
                "available_at": "2020-01-06T20:00:00Z", "effective_date": day,
                "security_id": "conid:9000001", "cash_per_share": float(payload["value"]),
                "currency": "USD", "cash_available_at": "2020-01-13T12:00:00Z"}

    def test_gateway_requires_all_visible_actions_and_exact_terms(self):
        self.replay_source()
        event = self.action_claims()
        with self.assertRaisesRegex(ValueError, "UNDECLARED_OR_CONFLICTING_ACTION"):
            self.replay_export()
        with self.assertRaisesRegex(ValueError, "ACTION_LEDGER_TERMS"):
            self.replay_export(events=[{**event, "cash_per_share": .1}])
        self.assertFalse(self.output.exists())
        report = self.replay_export(events=[event])
        self.assertEqual(report["event_count"], 1)
        self.assertEqual(report["inactive_symbol_sessions"], 0)
        self.assertEqual(json.loads(self.output.read_bytes())["events"], [event])

    def test_gateway_missing_event_is_not_inferred_from_scope(self):
        self.replay_source()
        with self.assertRaisesRegex(ValueError, "MISSING_OR_RETRACTED_ACTION"):
            self.replay_export(events=[{"kind": "SPLIT", "event_id": "not-in-ledger",
                "security_id": "conid:9000001", "effective_date": "2020-01-07",
                "available_at": "2020-01-06T21:45:00Z", "new_shares": 2, "old_shares": 1}])
        self.assertFalse(self.output.exists())

    def test_gateway_delisted_prices_stop_and_signed_replay_settles_exit(self):
        from atlaspm.research import reviewed_backtest as replay

        day = "2020-01-07"
        self.replay_source(exit_day=day)
        self.receipts = [r for r in self.receipts if r["symbol"] != "AAA" or r["trade_date"] < day]
        self.write_receipts()
        event = self.action_claims(exit_day=day)
        self.scope["events"] = [event]
        report = self.replay_export()
        self.assertEqual(report["regular_session_bars"], len(self.receipts) * 78)
        self.assertEqual(report["missing_selected_symbol_sessions"], 0)
        self.assertEqual(report["inactive_symbol_sessions"], len(self.calendar) - 3)
        data = json.loads(self.output.read_bytes())
        self.assertEqual([a["symbol"] for a in data["sessions"][3]["assets"]], ["BBB"])
        evidence = {}
        for role in reviewed.EVIDENCE_ROLES:
            items = [event] if role == "delistings" else []
            path = Path("local_data") / (role + ".json")
            path.write_text(json.dumps({"role": role, "start": self.scope["start"], "end": self.scope["end"],
                "security_ids": sorted(data["sectors"]), "source_reference": "DETERMINISTIC FIXTURE ONLY",
                "assertion": "complete_events_in_exact_scope" if items else "no_events_in_exact_scope",
                "events": items}), encoding="utf-8")
            evidence[role] = str(path)
        evidence["quality_review"] = str(self.output.with_suffix(".lineage.json"))
        evidence["data_rights"] = str(self.scope_path)
        db = Path("local_data/registry.sqlite3")
        request = replay.request_admission(registry_path=db, dataset_path=self.output, evidence=evidence,
            requester="fixture-researcher", config={"score_feature": "intraday_return", "top_k": 1})
        with patch.dict(os.environ, {"ATLASPM_BACKTEST_REVIEWER": "fixture-reviewer", "ATLASPM_BACKTEST_REVIEW_KEY": "c"*64}):
            approval = replay.review_template(registry_path=db, request_id=request["request_id"],
                reviewer="fixture-reviewer", decision="APPROVE", reason="Deterministic gateway event fixture only")
            replay.record_review(registry_path=db, review=approval, signature=replay.sign_review(approval))
            sim = replay.run_reviewed(registry_path=db, request_id=request["request_id"])["simulation"]
        self.assertEqual(sim["curve"][3]["holdings"], {})
        self.assertGreater(sim["event_audit"][0]["cash_entitlement"], 0)
        self.assertEqual(sim["event_audit"][0]["settlement_open"], "2020-01-13")

    def test_scope_and_ledger_must_match_historical_execution_basis(self):
        with self.assertRaisesRegex(ValueError,"HF_FIXED_UNIVERSE"):
            self.export(backtest_scope=Path("local_data/no.json"))
        self.replay_source()
        for name,value,reason in [
                ("price_adjustment","adjusted","PRICE_BASIS"),("data_origin","external_data","PRICE_BASIS"),
                ("factor_lineage_id","0"*64,"STRICT_FACTOR"),("backtest_rights_reviewed",1,"PRICE_BASIS"),
                ("start","2020-01-01","PRICE_BASIS"),("volume_unit","lots","PRICE_BASIS"),
                ("universe_known_at","2020-01-02T14:30:00Z","PRIOR_KNOWN"),
                ("universe_known_at","2019-01-01T14:30:00Z","PRIOR_IDENTITY"),
                ("symbol_to_security_id",{"AAA":"conid:9000002","BBB":"conid:9000001"},"IDENTITY_MISMATCH")]:
            with self.subTest(name=name,value=value),self.assertRaisesRegex(ValueError,reason):
                self.replay_export(**{name:value})
        self.assertFalse(self.output.exists())

    def test_legacy_factor_history_is_not_replay_evidence(self):
        self.replay_source(strict=False)
        with self.assertRaisesRegex(ValueError,"STRICT_FACTOR"):
            self.replay_export()

    def test_absent_or_incomplete_source_minutes_cannot_make_a_session(self):
        self.replay_source(omit_slot=5)
        with self.assertRaisesRegex(ValueError,"MISSING_OR_UNEXPECTED_BAR"):
            self.replay_export()
        self.assertFalse(self.output.exists())

    def test_incomplete_minute_bucket_is_not_a_session_open(self):
        self.replay_source(minutes=4)
        with self.assertRaisesRegex(ValueError,"PARTIAL_FIVE"):
            self.replay_export()

    def test_fractional_share_count_is_not_coerced_to_integer(self):
        self.replay_source(shares=500.5)
        with self.assertRaisesRegex(ValueError,"SHARE_VOLUME"):
            self.replay_export()

    def test_hf_fixture_evidence_cannot_be_relabeled_as_external(self):
        self.replay_source()
        self.scope.update(data_origin="external_data",source_reference="price-records-2020-01")
        self.scope_path.write_text(json.dumps(self.scope),encoding="utf-8")
        for scope in (None,self.scope_path):
            with self.subTest(scope=scope), self.assertRaisesRegex(ValueError,"FIXTURE_IDENTITY"):
                self.export(source="hf",features=["intraday_return"],test_fixture=False,backtest_scope=scope)
        self.assertFalse(self.output.exists())

    def test_zero_volume_opening_price_cannot_become_an_execution_mark(self):
        self.replay_source(shares=0)
        with self.assertRaisesRegex(ValueError,"ZERO_VOLUME_EXECUTION_MARK"):
            self.replay_export()

    def test_factor_value_changed_even_with_new_hash_does_not_pass_recompute(self):
        import duckdb
        from atlaspm.data import hf_stock5m as hf
        self.replay_source()
        dest=factor_db._path("2020-01","hf","rth","factors")
        with closing(duckdb.connect()) as db:
            db.execute(f"CREATE TABLE revised AS SELECT * FROM read_parquet('{hf._quote(dest)}',hive_partitioning=false)")
            db.execute("UPDATE revised SET intraday_return=.25")
            db.execute(f"COPY revised TO '{hf._quote(dest)}' (FORMAT PARQUET)")
        lineage=exporter.unified_pipeline.factor_preflight("2020-01","2020-01")
        self.assertTrue(lineage["structural_preflight_passed"])
        with self.assertRaisesRegex(ValueError,"FACTOR_RECOMPUTE_MISMATCH"):
            self.replay_export(factor_lineage_id=lineage["evidence_id"])
        self.assertFalse(self.output.exists())
