"""Option research numerics, dated dividend gates and normalized quote fixtures."""
from contextlib import chdir, redirect_stdout
import copy
import io
import json
import sys
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.strategies.options import option_risk as risk
from atlaspm.data.option_history import OptionHistory


class OptionRiskTests(unittest.TestCase):
    def test_known_price_parity_and_greeks(self):
        call=risk.european("call",100,100,1,.05,0,.2)
        put=risk.european("put",100,100,1,.05,0,.2)
        self.assertAlmostEqual(call["price_per_share"],10.450583572,places=7)
        self.assertAlmostEqual(put["price_per_share"],5.573526022,places=7)
        self.assertAlmostEqual(call["delta"]-put["delta"],1.)
        self.assertAlmostEqual(call["gamma"],put["gamma"])
        up=risk.european("call",100,100,1,.05,0,.20001)["price_per_share"]
        down=risk.european("call",100,100,1,.05,0,.19999)["price_per_share"]
        self.assertAlmostEqual(call["vega_per_vol_point"],(up-down)/.00002/100,places=6)

    def test_iv_roundtrip_and_no_boundary_extrapolation(self):
        for right in ("call","put"):
            p=risk.european(right,100,110,.5,.03,.01,.4)["price_per_share"]
            self.assertAlmostEqual(risk.implied_volatility(right,p,100,110,.5,.03,.01),.4)
        self.assertIsNone(risk.implied_volatility("call",150,100,100,1,.05,0))
        self.assertIsNone(risk.implied_volatility("put",0,100,100,1,.05,0))

    def history(self,root):
        def write(name,body):
            p=Path(root)/name
            p.write_text(body,encoding="utf-8")
            return p
        terms=write("terms.csv","contract_id,underlying,right,strike,last_trade_at,expiration_at,multiplier,exercise_style,settlement_type,exercise_threshold_usd\n"
            "C,ABC,call,100,2025-01-02T20:59Z,2025-01-02T21:00Z,100,european,cash,1\n"
            "A,ABC,put,100,2025-01-02T20:59Z,2025-01-02T21:00Z,100,american,physical,1\n"
            "M,ABC,call,100,2025-01-02T20:59Z,2025-01-02T21:00Z,100,european,cash,1\n")
        quotes=write("quotes.csv","contract_id,quote_at,bid,ask,bid_size,ask_size\n"
            "C,2024-01-02T20:59Z,10,11,5,5\nC,2024-01-02T21:01Z,15,16,5,5\n")
        settlement=write("settlement.csv","contract_id,reference_at,available_at,cash_at,settlement_value\n")
        return OptionHistory(terms,quotes,settlement)

    def test_quote_cutoff_and_unsupported_contracts(self):
        with TemporaryDirectory() as folder:
            h=self.history(folder)
            q=risk.review_chain(h,["C","A","M"],as_of="2024-01-02T21:00Z",
                 spot=100,spot_available_at="2024-01-02T21:00Z",rate=.05,dividend=0)
        rows={r["contract_id"]:r for r in q["contracts"]}
        self.assertEqual(rows["C"]["status"],"EUROPEAN_MODEL_DIAGNOSTIC")
        self.assertEqual(rows["C"]["ask"],11)
        self.assertEqual(rows["A"]["status"],"AMERICAN_DIVIDEND_EVIDENCE_REQUIRED")
        self.assertEqual(rows["M"]["status"],"FRESH_QUOTE_REQUIRED")
        self.assertAlmostEqual(rows["C"]["greeks_per_contract"]["delta"],
                               100*rows["C"]["greeks_per_share"]["delta"])
        self.assertFalse(q["approved_for_model_training"])
        self.assertFalse(q["all_contracts_modeled"])

    def test_stale_and_future_spot_rejected(self):
        with TemporaryDirectory() as folder:
            h=self.history(folder)
            for stamp in ("2024-01-02T21:01Z","2024-01-02T20:00Z"):
                with self.assertRaisesRegex(ValueError,"SPOT_LOOKAHEAD_OR_STALE"):
                    risk.review_chain(h,["C"],as_of="2024-01-02T21:00Z",
                        spot=100,spot_available_at=stamp,rate=.05,dividend=0)

    def test_reject_invalid_model_inputs(self):
        for args in (("other",100,100,1,.05,0,.2),("call",100,100,0,.05,0,.2),
                     ("call",100,100,1,.05,0,6),("call",float("nan"),100,1,.05,0,.2)):
            with self.assertRaises(ValueError):
                risk.european(*args)


class AmericanRiskTests(unittest.TestCase):
    history = OptionRiskTests.history
    def evidence(self):
        return {"underlying":"ABC", "as_of":"2024-01-02T20:00Z",
            "coverage_start":"2024-01-02T20:00Z", "coverage_end":"2025-01-02T21:00Z",
            "cash_dividends":[], "reviewed":True, "source_ref":"operator-reviewed:issuer-dividend-record"}

    def review(self, history, **changes):
        request={"as_of":"2024-01-02T21:00Z", "spot":100,
            "spot_available_at":"2024-01-02T21:00Z", "rate":.05, "dividend":0,
            "american_dividend_evidence":self.evidence(), "american_steps":128}
        return risk.review_chain(history,["A"],**{**request,**changes})

    def american_history(self, root):
        self.history(root)
        with (Path(root)/"quotes.csv").open("a") as handle:
            handle.write("A,2024-01-02T20:59Z,6.0,6.2,5,5\n")
        return OptionHistory(*(Path(root)/f for f in ("terms.csv","quotes.csv","settlement.csv")))

    def test_core_without_numpy_preserves_tree_prices_greeks_and_iv(self):
        cases = (("call", 100, 100, .5, .03, .35),
                 ("put", 80, 100, 1, .1, .2),
                 ("call", 100, 100, .5, -.03, .35))
        for args in cases:
            with self.subTest(args=args):
                expected = risk.american(*args, steps=128)
                expected_iv = risk.american_implied_volatility(args[0], expected["price_per_share"], *args[1:5], steps=128)
                with patch.dict(sys.modules, {"numpy": None}):
                    actual = risk.american(*args, steps=128)
                    iv = risk.american_implied_volatility(args[0], actual["price_per_share"], *args[1:5], steps=128)
                for key in ("price_per_share", "delta", "gamma", "vega_per_vol_point",
                            "rho_per_rate_point", "theta_per_calendar_day"):
                    self.assertAlmostEqual(actual[key], expected[key], places=9, msg=key)
                self.assertEqual(actual["early_exercise_now_in_model"], expected["early_exercise_now_in_model"])
                self.assertEqual(iv is None, expected_iv is None)
                if expected_iv is not None:
                    self.assertAlmostEqual(iv, expected_iv, places=9)
                    self.assertAlmostEqual(iv, args[5], places=6)
        with patch.dict(sys.modules, {"numpy": None}):
            with self.assertRaisesRegex(ValueError, "PROBABILITY_OUTSIDE_BOUNDS"):
                risk.american_price("put", 100, 100, 1, .5, .0001)

    def test_no_dividend_call_matches_independent_european_oracle(self):
        # Nonnegative rate and no dividends: early exercise adds no value.
        oracle=risk.european("call",100,100,1,.05,0,.2)
        model=risk.american("call",100,100,1,.05,.2,steps=512)
        for key,tolerance in (("price_per_share",.003),("delta",.001),
            ("gamma",.0003),("vega_per_vol_point",.001),
            ("rho_per_rate_point",.001),("theta_per_calendar_day",.0001)):
            self.assertAlmostEqual(model[key],oracle[key],delta=tolerance,msg=key)
        self.assertFalse(model["early_exercise_now_in_model"])
        iv=risk.american_implied_volatility("call",oracle["price_per_share"],100,100,1,.05)
        self.assertAlmostEqual(iv,.2,delta=.0001)

    def test_put_early_exercise_and_deep_itm_analytic_boundary(self):
        model=risk.american("put",100,100,1,.05,.2)
        self.assertGreater(model["price_per_share"],risk.european("put",100,100,1,.05,0,.2)["price_per_share"]+.4)
        self.assertAlmostEqual(model["price_per_share"],risk.american_price("put",100,100,1,.05,.2,steps=512),delta=.005)
        # Immediate exercise fixes the price and its sensitivities exactly.
        deep=risk.american("put",20,100,1,.1,.2)
        self.assertEqual(deep["price_per_share"],80)
        self.assertTrue(deep["early_exercise_now_in_model"])
        self.assertAlmostEqual(deep["delta"],-1)
        for k in ("gamma","vega_per_vol_point","rho_per_rate_point","theta_per_calendar_day"):
            self.assertAlmostEqual(deep[k],0,msg=k)
        self.assertIsNone(risk.american_implied_volatility("put",80,20,100,1,.1))
        self.assertIsNone(risk.american_implied_volatility("put",79,20,100,1,.1))
        self.assertIsNone(risk.american_implied_volatility("call",150,100,100,1,.05))

    def test_american_iv_put_and_negative_rate_call(self):
        for right,rate in (("put",.05),("call",-.03)):
            price=risk.american_price(right,100,100,.5,rate,.35,steps=128)
            iv=risk.american_implied_volatility(right,price,100,100,.5,rate,steps=128)
            self.assertAlmostEqual(iv,.35,places=6)
        # At zero rate/no dividends, either style shares the European value.
        put=risk.american_price("put",100,105,.75,0,.3,steps=512)
        self.assertAlmostEqual(put,risk.european("put",100,105,.75,0,0,.3)["price_per_share"],delta=.015)

    def test_compute_scalar_and_expiry_bounds_fail_closed(self):
        for steps in (True,0,100,1024):
            with self.assertRaises(ValueError):
                risk.american_price("put",100,100,1,.05,.2,steps=steps)
        for years in (0,6):
            with self.assertRaises(ValueError):
                risk.american_price("put",100,100,years,.05,.2)
        with self.assertRaisesRegex(ValueError,"PROBABILITY_OUTSIDE_BOUNDS"):
            risk.american_price("put",100,100,1,.5,.0001)
        with self.assertRaisesRegex(ValueError,"GREEKS_BOUNDARY"):
            risk.american("put",100,100,1/365/24/60,.05,.2)
        self.assertAlmostEqual(risk.american_price("put",80,100,1/365/24/60,.05,.2),20,places=6)

    def test_chain_computes_numeric_research_with_no_permission_changes(self):
        with TemporaryDirectory() as root:
            history=self.american_history(root)
            report=self.review(history)
        row=report["contracts"][0]
        self.assertEqual(row["status"],"AMERICAN_CRR_MODEL_DIAGNOSTIC")
        self.assertTrue(report["all_contracts_modeled"])
        self.assertLess(row["implied_volatility"]["bid"],row["implied_volatility"]["ask"])
        self.assertTrue(all(isfinite(x) for x in row["greeks_per_share"].values()))
        self.assertAlmostEqual(row["greeks_per_contract"]["delta"],100*row["greeks_per_share"]["delta"])
        self.assertIn("tree_adjacent_price_gap",row["american_model"])
        for key in ("live_execution_enabled","approved_for_backtest","approved_for_model_training",
                    "broker_order_submission_enabled","source_authenticity_verified"):
            self.assertFalse(report[key],key)

    def test_dividend_availability_identity_and_cash_amounts(self):
        variants=[(None,"EVIDENCE_REQUIRED"),
            ({"as_of":"2024-01-02T21:01Z"},"STALE_OR_INCOMPLETE"),
            ({"as_of":"2023-12-20T00:00Z"},"STALE_OR_INCOMPLETE"),
            ({"coverage_end":"2024-12-31T00:00Z"},"STALE_OR_INCOMPLETE"),
            ({"cash_dividends":[{"ex_at":"2024-06-01T13:30Z","amount_per_share":1.}]},"CASH_DIVIDENDS_NOT_MODELED")]
        with TemporaryDirectory() as root:
            history=self.american_history(root)
            for fields,status in variants:
                evidence=None if fields is None else {**self.evidence(),**fields}
                report=self.review(history,american_dividend_evidence=evidence)
                self.assertIn(status,report["contracts"][0]["status"])
                self.assertNotIn("greeks_per_share",report["contracts"][0])
            self.assertIn("CONTINUOUS_DIVIDEND_PROXY",self.review(history,dividend=.01)["contracts"][0]["status"])
            for fields in ({"underlying":"OTHER"},{"reviewed":False},
                           {"cash_dividends":[{"ex_at":"2024-06-01T13:30Z","amount_per_share":True}]}):
                with self.assertRaises(ValueError):
                    self.review(history,american_dividend_evidence={**self.evidence(),**fields})

    def test_chain_expired_contract_and_contract_budget(self):
        with TemporaryDirectory() as root:
            history=self.american_history(root)
            report=self.review(history,as_of="2025-01-02T21:00Z",spot_available_at="2025-01-02T21:00Z")
            self.assertEqual(report["contracts"][0]["status"],"OUTSIDE_MODELED_TRADABLE_WINDOW")
            for i in range(9):
                history.contracts[str(i)]=copy.copy(history.contracts["A"])
            with self.assertRaisesRegex(ValueError,"CHAIN_COMPUTE_BUDGET"):
                risk.review_chain(history,list(map(str,range(9))),as_of="2024-01-02T21:00Z",spot=100,
                    spot_available_at="2024-01-02T21:00Z",rate=.05,dividend=0)

    def test_local_cli_calls_existing_chain_and_preserves_output(self):
        with TemporaryDirectory() as root, chdir(root), redirect_stdout(io.StringIO()):
            folder=Path("local_data")
            folder.mkdir()
            self.american_history(folder)
            request={"contract_ids":["A"],"as_of":"2024-01-02T21:00Z","spot":100,
                "spot_available_at":"2024-01-02T21:00Z","rate":.05,"dividend":0,
                "american_dividend_evidence":self.evidence(),"american_steps":64}
            (folder/"request.json").write_text(json.dumps(request))
            argv=[]
            for flag,name in (("contracts","terms.csv"),("quotes","quotes.csv"),
                ("settlements","settlement.csv"),("request","request.json"),("output","report.json")):
                argv.extend(["--"+flag,str(folder/name)])
            risk.main(argv)
            output=json.loads((folder/"report.json").read_text())
            self.assertEqual(output["contracts"][0]["status"],"AMERICAN_CRR_MODEL_DIAGNOSTIC")
            self.assertEqual(len(output["source_files"]["quotes"]["sha256"]),64)
            with self.assertRaises(FileExistsError):
                risk.main(argv)

    def routed_task(self, folder):
        self.american_history(folder)
        request={"contract_ids":["A"],"as_of":"2024-01-02T21:00Z","spot":100,
            "spot_available_at":"2024-01-02T21:00Z","rate":.05,"dividend":0,
            "american_dividend_evidence":self.evidence(),"american_steps":64}
        (folder/"risk.json").write_text(json.dumps(request))
        return {"route":"option_chain","params":{"contracts":str(folder/"terms.csv"),
            "quotes":str(folder/"quotes.csv"),"settlements":str(folder/"settlement.csv"),
            "request":str(folder/"risk.json"),"rights_reviewed":True}}

    def test_unified_cli_and_central_descriptive_contract_use_actual_chain(self):
        from atlaspm.cli import main as cli_main
        from atlaspm.framework import configuration
        from atlaspm.research import intelligence as intel
        with TemporaryDirectory() as root, chdir(root):
            folder=Path("local_data")
            folder.mkdir()
            task=self.routed_task(folder)
            stamp="2024-01-02T21:00Z"
            (folder/"system.json").write_text(json.dumps({"route":"local_specialists","as_of":stamp,"tasks":[task]}))
            (folder/"atlaspm.toml").write_text(configuration.EXAMPLE)
            stream=io.StringIO()
            with patch("atlaspm.framework.system_runtime._paused",return_value=False),redirect_stdout(stream):
                code=cli_main(["system","research","--config",str(folder/"atlaspm.toml"),"--file",str(folder/"system.json")])
            self.assertEqual(code,0)
            results=json.loads(stream.getvalue())
            item=results["tasks"][0]
            self.assertEqual(item["status"],"LOCAL_REVIEW_COMPLETED")
            self.assertEqual(item["report"]["contracts"][0]["status"],"AMERICAN_CRR_MODEL_DIAGNOSTIC")
            self.assertEqual(results["network_calls"],0)
            identity={"provider_id":"ABC","asset_type":"stock"}
            receipt=intel.specialist_decision_receipt(task,item,security_id="conid:1",identity=identity,as_of=stamp)
            self.assertEqual((receipt["category"],receipt["action"]),("options","NO_TRADE"))
            self.assertFalse(receipt["numeric_eligible"])
            bindings=[{"kind":"position_risk","subject":"conid:1","identity":identity,"task":task}]
            joint=intel.joint_specialist_review(bindings,results,as_of=stamp)
            dossier=joint["dossiers"][0]
            self.assertEqual(dossier["coverage"]["options"],"descriptive_reviewed")
            self.assertEqual(dossier["numeric_count"],0)
            self.assertFalse(dossier["trade_authorized"])
            wrong=intel.specialist_decision_receipt(task,item,security_id="conid:2",
                identity={"provider_id":"WRONG","asset_type":"option"},as_of=stamp)
            self.assertEqual(wrong["status"],"BLOCKED_NO_MATCHING_SPECIALIST_OUTPUT")
            exact=intel.specialist_decision_receipt(task,item,security_id="conid:2",
                identity={"provider_id":"A","asset_type":"option"},as_of=stamp)
            self.assertEqual(exact["action"],"NO_TRADE")

    def test_routed_missing_evidence_cutoff_and_rights_do_not_create_coverage(self):
        from atlaspm.research import intelligence as intel
        with TemporaryDirectory() as root, chdir(root):
            folder=Path("local_data")
            folder.mkdir()
            task=self.routed_task(folder)
            stamp="2024-01-02T21:00Z"
            denied=copy.deepcopy(task)
            denied["params"]["rights_reviewed"]=False
            for item,cutoff in ((denied,stamp),(task,"2024-01-02T21:01Z")):
                result=intel.local_specialist_tasks([item],as_of=cutoff)
                self.assertEqual(result["tasks"][0]["status"],"BLOCKED_INPUT_RIGHTS_OR_DEPENDENCY")
            request=json.loads((folder/"risk.json").read_text())
            request.pop("american_dividend_evidence")
            (folder/"risk.json").write_text(json.dumps(request))
            item=intel.local_specialist_tasks([task],as_of=stamp)["tasks"][0]
            self.assertEqual(item["report"]["contracts"][0]["status"],"AMERICAN_DIVIDEND_EVIDENCE_REQUIRED")
            receipt=intel.specialist_decision_receipt(task,item,security_id="conid:1",
                identity={"provider_id":"ABC","asset_type":"stock"},as_of=stamp)
            self.assertEqual(receipt["status"],"BLOCKED_NO_MATCHING_SPECIALIST_OUTPUT")
