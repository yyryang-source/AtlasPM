"""Historical outcome inference is descriptive; the existing OMS still owns fills."""
from contextlib import chdir
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from atlaspm.research import passive_fill as fill
from atlaspm.research.training_registry import digest

# Release discovery adds tests/ to sys.path, while targeted unittest runs
# import tests.research as a package from the checkout root.
if __package__ == "research":
    from quant import test_order_algorithms as algorithms_fixture
else:
    from tests.quant import test_order_algorithms as algorithms_fixture


def fixture():
    at=datetime(2026,11,20,21,tzinfo=UTC)
    first=at-timedelta(days=160)
    scope=dict(security_id="SYN:QQQ",identifier="QQQ",venue="XNAS",currency="USD",protocol="unchanged_passive_until_horizon")
    def pretrade(stamp):
        return dict(submitted_at=stamp.isoformat(),side="SELL",regime="normal",regime_available_at=stamp.isoformat(),
            horizon_seconds=600,quantity=10,limit_price=300,tick_size=.01,bid=299.99,ask=300,
            quote_at=stamp.isoformat(),quote_available_at=stamp.isoformat())
    rows=[]
    for i in range(150):
        stamp=first+timedelta(days=i)
        quantity=10 if i%10<6 else 5 if i%10==6 else 0
        rows.append({**pretrade(stamp),"order_id":f"fixture-order-{i}",
            "observed_until":(stamp+timedelta(seconds=600)).isoformat(),
            "available_at":(stamp+timedelta(seconds=601)).isoformat(),"filled_quantity":quantity,
            "terminal_status":"FILLED" if quantity==10 else "REJECTED" if i%10==7 else "EXPIRED",
            "amended_or_canceled":False,"source_ref":"synthetic complete submitted-order fixture"})
    history=dict(schema=fill.SCHEMA,origin="synthetic",scope=scope,scope_known_at=first.isoformat(),
        coverage_start_at=first.isoformat(),coverage_end_at=(at-timedelta(days=1)).isoformat(),orders=rows)
    request=dict(schema=fill.SCHEMA,origin="synthetic",scope=scope,as_of=at.isoformat(),
        training_start_at=first.isoformat(),training_end_at=(first+timedelta(days=100)).isoformat(),
        validation_start_at=(first+timedelta(days=100)).isoformat(),
        validation_end_at=(first+timedelta(days=150)).isoformat(),query=pretrade(at))
    review=dict(schema=fill.SCHEMA,origin="synthetic",history_sha256=digest(history),reviewed_at=at.isoformat(),
        reviewer="synthetic-reviewer",rights_reviewed=True,complete_submitted_cohort_reviewed=True,
        source_ref="synthetic fixture only, complete submitted cohort")
    return history,request,review


class PassiveFillTests(unittest.TestCase):
    def setUp(self):
        self.history,self.request,self.review=fixture()

    def estimate(self):
        self.review["history_sha256"]=digest(self.history)
        return fill.estimate(self.history,self.request,review=self.review,history_sha256=digest(self.history))

    def test_known_rate_interval_denominator_and_heldout_validation(self):
        result=self.estimate()
        self.assertEqual(result["status"],"EMPIRICAL_DIAGNOSTIC_AVAILABLE")
        self.assertEqual(result["fill_probability"],.6)
        self.assertAlmostEqual(result["interval_95"][0],.5020025867910618)
        self.assertAlmostEqual(result["interval_95"][1],.6905987135675411)
        self.assertEqual(result["training"],dict(submitted_orders=100,full_fills=60,not_fully_filled=40,
            zero_fills=30,partial_fills=10,rejected=10,rate=.6,wilson_95=result["interval_95"]))
        self.assertEqual(result["validation"]["submitted_orders"],50)
        self.assertAlmostEqual(result["calibration"]["heldout_brier_score"],.24)
        self.assertFalse(result["calibration"]["validation_used_to_refit"])
        self.assertFalse(result["trade_authorized"])
        self.assertFalse(result["source_authenticity_verified"])

    def test_empty_and_unreviewed_history_preserve_none(self):
        for history,review,reason in ((None,None,"NO_REVIEWED_ORDER_HISTORY"),
            (self.history,None,"EXACT_HISTORY_COMPLETE_COHORT_REVIEW_REQUIRED")):
            result=fill.estimate(history,self.request,review=review)
            self.assertEqual(result["reason"],reason)
            self.assertIsNone(result["fill_probability"])

    def test_later_validation_cannot_refit_an_inaccurate_training_rate(self):
        for row in self.history["orders"][100:]:
            row.update(filled_quantity=0,terminal_status="EXPIRED")
        result=self.estimate()
        self.assertEqual(result["reason"],"LATER_WINDOW_VALIDATION_MISCALIBRATED")
        self.assertEqual(result["training"]["rate"],.6)
        self.assertEqual(result["validation"]["rate"],0)
        self.assertIsNone(result["fill_probability"])

    def test_exact_quantity_horizon_regime_side_and_price_position_matching(self):
        cases=({"quantity":11},{"horizon_seconds":601},{"regime":"volatile"},
               {"side":"BUY","limit_price":299.99},{"limit_price":300.01},
               {"bid":299.98})
        for change in cases:
            with self.subTest(change=change):
                _,self.request,_=fixture();self.request["query"].update(change)
                result=self.estimate()
                self.assertEqual(result["reason"],"INSUFFICIENT_MATCHED_COMPLETE_TRAINING_OR_VALIDATION_ORDERS")
                self.assertEqual(result["excluded"]["scope_mismatch"],150)
                self.assertIsNone(result["fill_probability"])
        for field,value in (("venue","XNYS"),("security_id","SYN:OTHER")):
            _,self.request,_=fixture()
            self.request["scope"]={**self.request["scope"],field:value}
            if field=="security_id":
                self.request["scope"]["identifier"]="OTHER"
            self.assertEqual(self.estimate()["reason"],"HISTORY_ORIGIN_OR_SCOPE_MISMATCH")

    def test_lookahead_and_incomplete_horizon_are_not_no_fill_labels(self):
        self.history["orders"][0]["observed_until"]=self.history["orders"][0]["submitted_at"]
        self.assertEqual(self.estimate()["reason"],"ORDER_HORIZON_INCOMPLETE_OR_FUTURE_OUTCOME")
        self.setUp()
        row=self.history["orders"][0]
        row["observed_until"]=row["available_at"]
        self.assertEqual(self.estimate()["reason"],"ORDER_HORIZON_INCOMPLETE_OR_FUTURE_OUTCOME")
        self.setUp()
        self.history["orders"][0]["regime_available_at"]=self.request["as_of"]
        with self.assertRaisesRegex(ValueError,"PRETRADE_FEATURE_LOOKAHEAD"):
            self.estimate()
        self.setUp()
        self.history["orders"][0]["available_at"]="2027-01-01T00:00Z"
        self.assertEqual(self.estimate()["reason"],"ORDER_HORIZON_INCOMPLETE_OR_FUTURE_OUTCOME")

    def test_training_outcome_availability_is_purged_at_split(self):
        self.history["orders"][99]["available_at"]=(datetime.fromisoformat(self.request["training_end_at"])+timedelta(seconds=1)).isoformat()
        result=self.estimate()
        self.assertEqual(result["training"]["submitted_orders"],99)
        self.assertEqual(result["excluded"]["outside_complete_split_windows"],1)
        self.assertIsNone(result["fill_probability"])

    def test_early_cancellations_duplicates_and_dense_clusters_fail_closed(self):
        self.history["orders"][0]["amended_or_canceled"]=True
        self.assertEqual(self.estimate()["reason"],"CANCELED_OR_AMENDED_COHORT_REQUIRES_SEPARATE_PROTOCOL")
        self.setUp();self.history["orders"].append(deepcopy(self.history["orders"][0]))
        with self.assertRaisesRegex(ValueError,"DUPLICATE_ORDER"):
            self.estimate()
        self.history["orders"][-1]["order_id"]="another-order-same-day"
        self.assertEqual(self.estimate()["reason"],"MULTIPLE_MATCHED_ORDERS_PER_UTC_DAY_UNSUPPORTED")

    def test_review_hash_rights_completeness_and_origin_are_bound(self):
        for change in ({"history_sha256":"a"*64},{"rights_reviewed":False},{"complete_submitted_cohort_reviewed":False},
                       {"reviewed_at":"2027-01-01T00:00Z"},{"reviewed_at":"2025-01-01T00:00Z"}):
            with self.subTest(change=change):
                result=fill.estimate(self.history,self.request,review={**self.review,**change},history_sha256=digest(self.history))
                self.assertEqual(result["reason"],"HISTORY_REVIEW_RIGHTS_HASH_OR_COHORT_MISMATCH")
        self.request["origin"]="operator_reviewed"
        with self.assertRaisesRegex(ValueError,"ORIGIN_TYPED_IDENTITY"):
            self.estimate()
        for value in (self.request,self.history):
            value["origin"]="operator_reviewed";value["scope"]["security_id"]="conid:123"
        self.review["origin"]="operator_reviewed"
        result=self.estimate()
        self.assertEqual(result["status"],"EMPIRICAL_DIAGNOSTIC_AVAILABLE")
        self.assertEqual(result["origin"],"operator_reviewed")
        self.assertFalse(result["source_authenticity_verified"])

    def test_stale_validation_malformed_split_and_nonpassive_queries(self):
        self.request["validation_end_at"]=(datetime.fromisoformat(self.request["as_of"])-timedelta(days=31)).isoformat()
        self.assertEqual(self.estimate()["reason"],"VALIDATION_WINDOW_STALE")
        self.setUp();self.request["training_end_at"]=self.request["as_of"]
        with self.assertRaisesRegex(ValueError,"TEMPORAL_SPLIT"):
            self.estimate()
        self.setUp();self.request["query"]["limit_price"]=299.99
        with self.assertRaisesRegex(ValueError,"PASSIVE"):
            self.estimate()
        self.request["query"]["limit_price"]=300.005
        with self.assertRaisesRegex(ValueError,"ALIGN_TO_TICK"):
            self.estimate()

    def test_zero_or_all_fills_have_noncollapsed_intervals(self):
        for successes in (0,100):
            low,high=fill.wilson(successes,100)
            self.assertGreater(high-low,.03)
            self.assertLessEqual(low,successes/100)
            self.assertGreaterEqual(high,successes/100)

    def test_boolean_numeric_outcomes_and_row_budgets_are_rejected(self):
        self.request["query"]["quantity"]=True
        with self.assertRaisesRegex(ValueError,"WHOLE_QUANTITY"):
            self.estimate()
        self.setUp();self.history["orders"][0]["terminal_status"]="EXPIRED"
        with self.assertRaisesRegex(ValueError,"TERMINAL_OUTCOME"):
            self.estimate()
        self.setUp();self.history["orders"]*=67
        with self.assertRaisesRegex(ValueError,"ROW_BUDGET"):
            self.estimate()

    def simulation(self):
        engine=algorithms_fixture.ExecutionPolicyTests();engine.setUp()
        engine.quote(0,1000,bid=299.99,ask=300,last=300)
        engine.quote(10,1100,bid=300,ask=300.01,last=300)
        return engine.replay(),engine.leg

    def test_real_oms_report_join_is_read_only_and_default_model_stays_none(self):
        simulation,leg=self.simulation()
        before=deepcopy(simulation)
        diagnostic=self.estimate()
        joined=fill.attach_to_simulation(simulation,leg,diagnostic)
        self.assertEqual(joined["simulation_report"],before)
        self.assertEqual(simulation,before)
        self.assertEqual(joined["simulation_sha256"],digest(before))
        self.assertEqual(joined["passive_fill_diagnostics"][0]["diagnostic"]["fill_probability"],.6)
        fills=[e["execution_estimate"] for e in simulation["audit_events"] if e.get("execution_estimate",{}).get("filled")]
        self.assertTrue(fills)
        self.assertTrue(all(e["fill_probability"] is None for e in fills))
        missing=fill.estimate(None,self.request)
        self.assertIsNone(fill.attach_to_simulation(simulation,leg,missing)["passive_fill_diagnostics"][0]["diagnostic"]["fill_probability"])

    def test_join_rejects_tampering_wrong_quote_or_order_and_external_identity(self):
        simulation,leg=self.simulation()
        bad=deepcopy(simulation);bad["audit_events"][0]["event_id"]="tampered"
        with self.assertRaisesRegex(ValueError,"SELF_CONSISTENT"):
            fill.attach_to_simulation(bad,leg,self.estimate())
        with self.assertRaisesRegex(ValueError,"EXACT_SYNTHETIC"):
            fill.attach_to_simulation(simulation,{**leg,"shares":11,"fee":2},self.estimate())
        diagnostic=self.estimate();diagnostic["query"]["bid"]=299.98
        with self.assertRaisesRegex(ValueError,"INITIAL_QUOTE"):
            fill.attach_to_simulation(simulation,leg,diagnostic)
        diagnostic=self.estimate();diagnostic["origin"]="operator_reviewed"
        with self.assertRaisesRegex(ValueError,"EXACT_SYNTHETIC"):
            fill.attach_to_simulation(simulation,leg,diagnostic)

    def test_join_rejects_even_a_no_op_accepted_amendment(self):
        engine=algorithms_fixture.ExecutionPolicyTests();engine.setUp()
        engine.quote(0,1000,bid=299.99,ask=300,last=300)
        engine.event("AMEND_REDUCE",1,change={"quantity":engine.leg["shares"],"limit_price":engine.leg["limit_price"]})
        simulation=engine.replay()
        with self.assertRaisesRegex(ValueError,"PROTOCOL_MISMATCH"):
            fill.attach_to_simulation(simulation,engine.leg,self.estimate())

    def test_bounded_file_cli_end_to_end_and_no_overwrite(self):
        simulation,leg=self.simulation()
        with TemporaryDirectory() as root,chdir(root):
            folder=Path("local_data");folder.mkdir()
            for name,value in (("history",self.history),("request",self.request),("simulation",simulation),("leg",leg)):
                (folder/(name+".json")).write_text(json.dumps(value))
            self.review["history_sha256"]=hashlib.sha256((folder/"history.json").read_bytes()).hexdigest()
            (folder/"review.json").write_text(json.dumps(self.review))
            before={p.name:p.read_bytes() for p in folder.iterdir()}
            cmd=[sys.executable,"-m","atlaspm.research.passive_fill"]
            for name in ("history","request","review","simulation","leg","output"):
                cmd.extend(["--"+name,str(folder/(name+".json"))])
            result=subprocess.run(cmd,capture_output=True,text=True,check=False)
            self.assertEqual(result.returncode,0,result.stderr+result.stdout)
            report=json.loads((folder/"output.json").read_text())
            self.assertEqual(report["simulation_report"],simulation)
            self.assertEqual(report["passive_fill_diagnostics"][0]["diagnostic"]["fill_probability"],.6)
            for name,body in before.items():
                self.assertEqual((folder/name).read_bytes(),body)
            self.assertEqual(subprocess.run(cmd,capture_output=True,check=False).returncode,2)
            (folder/"history.json").write_text("{}")
            self.assertEqual(subprocess.run(cmd[:-1]+[str(folder/"invalid.json")],capture_output=True,check=False).returncode,2)


if __name__=="__main__":
    unittest.main()
