"""Signed admission contract fixtures; these are never claimed as real data."""
from contextlib import closing
from copy import deepcopy
from datetime import UTC,datetime,timedelta
import importlib.util
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atlaspm.research import reviewed_training as rt
from atlaspm.research.training_artifacts import ModelArtifacts,predict_snapshot
from atlaspm.research.training_benchmark import sessions
from atlaspm.research.training_engine import train
from atlaspm.research.training_registry import FLAGS,digest,load


@unittest.skipUnless(importlib.util.find_spec("numpy"),"portfolio numeric dependency required")
class ReviewedAdmissionTests(unittest.TestCase):
    def setUp(self):
        Path("local_data").mkdir(exist_ok=True)
        self.tmp=TemporaryDirectory(prefix="reviewed-admission-test-",dir="local_data")
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.db=self.root/"registry.sqlite3"
        self.data=self.root/"fixture.json"
        self.panel={"mode":"reviewed","synthetic_fixture":True,"data_origin":"deterministic_test_fixture",
                    "providers":["deterministic_test_fixture"],"feature_names":["momentum","variation"],
                    "sessions":list(sessions(40,4))}
        for session in self.panel["sessions"]:
            for number,asset in enumerate(session["assets"]):
                asset["security_id"]="conid:"+str(9000001+number)
                asset["source"]="deterministic_test_fixture"
        self.data.write_text(json.dumps(self.panel),encoding="utf-8")
        self.evidence={}
        for role in rt.EVIDENCE_ROLES:
            file=self.root/(role+".txt")
            file.write_text("DETERMINISTIC SOFTWARE TEST FIXTURE ONLY: "+role,encoding="utf-8")
            self.evidence[role]=str(file)
        self.config={"horizon":1,"minimum_train_sessions":8,"test_sessions":5,"models":["ridge","historical_mean"]}
        self.env=patch.dict("os.environ",{"ATLASPM_DATA_REVIEWER":"fixture-reviewer", "ATLASPM_DATA_REVIEW_KEY":"a"*64})
        self.env.start()
        self.addCleanup(self.env.stop)

    def request(self):
        return rt.request_admission(registry_path=self.db,dataset_path=self.data,
                                    config=self.config,evidence=self.evidence,requester="fixture-requester")["request_id"]

    def approve(self,key):
        review=rt.review_template(registry_path=self.db,request_id=key,reviewer="fixture-reviewer",
                                 decision="APPROVE",reason="Reviewed offline contract fixture, not actual market data")
        rt.record_review(registry_path=self.db,review=review,signature=rt._signature(review))
        return review

    def test_actual_shared_kernel_and_artifact_inference_keep_typed_identity_and_fixture_origin(self):
        key=self.request()
        self.assertEqual(rt.status(registry_path=self.db,request_id=key)["state"],"BLOCKED")
        with self.assertRaisesRegex(ValueError,"APPROVAL_REQUIRED"):
            rt.train_reviewed(registry_path=self.db,request_id=key)
        self.approve(key)
        result=rt.train_reviewed(registry_path=self.db,request_id=key)
        self.assertTrue(result["training_data_authorized"])
        self.assertFalse(result["real_data_training_performed"])
        self.assertEqual(result["data_origin"],"deterministic_test_fixture")
        self.assertFalse(result["source_authenticity_verified_by_software"])
        self.assertTrue(all(result[k] is v for k,v in FLAGS.items()))
        self.assertFalse(result["approved_for_backtest"])
        self.assertGreater(result["metrics"]["ridge"]["samples"],0)
        self.assertTrue(all(r["security_id"].startswith("conid:") for r in result["predictions"]["ridge"]))
        self.assertEqual(load(self.db,result["research_run_id"])["report"]["admission_request_id"],key)
        fold=result["folds"][-1]
        artifact=fold["model_artifact_ids"]["ridge"]
        prediction=rt.predict_reviewed(registry_path=self.db,request_id=key,artifact_id=artifact,session_date=fold["test_start"])
        expected={r["security_id"]:r["prediction"] for r in result["predictions"]["ridge"] if r["date"]==fold["test_start"]}
        for row in prediction["predictions"]:
            self.assertAlmostEqual(row["prediction"],expected[row["security_id"]])
        record=ModelArtifacts(self.db).load(artifact)
        with self.assertRaisesRegex(ValueError,"ACTIVE_DATA_ADMISSION"):
            predict_snapshot(record,self.panel)
        with self.assertRaisesRegex(ValueError,"REAL_TRAINING_DATA_NOT_APPROVED"):
            train(self.panel)
        repeated=rt.train_reviewed(registry_path=self.db,request_id=key)
        self.assertEqual(result["research_run_id"],repeated["research_run_id"])

    @unittest.skipUnless(importlib.util.find_spec("torch"),"research-deep extra")
    def test_reviewed_distributed_training_replay_maturity_and_revocation(self):
        self.config.update(models=["historical_mean","gru"],sequence_length=4,batch_size=7,
                           test_sessions=40,sequence_epochs=2,device="cpu",
                           ensemble={"window_dates":6,"minimum_dates":3},
                           monitoring={"window_dates":6,"minimum_dates":3},
                           parallelism={"workers":2,"timeout_seconds":120,"cuda_memory_mib":0})
        key=self.request()
        with self.assertRaisesRegex(ValueError,"APPROVAL_REQUIRED"):
            rt.train_reviewed(registry_path=self.db,request_id=key)
        self.approve(key)
        result=rt.train_reviewed(registry_path=self.db,request_id=key)
        self.assertFalse(result["model_registry_admission"])
        self.assertFalse(result["live_execution_enabled"])
        self.assertFalse(result["monitoring"]["automatic_promotion_enabled"])
        self.assertEqual(result["ensemble_weight_history"][0]["matured_dates"],0)
        self.assertEqual(result["ensemble_weight_history"][0]["weights"]["historical_mean"],1.)
        self.assertEqual(len(result["folds"]),1)
        fold=result["folds"][0]
        self.assertEqual(len(fold["model_settings"]["gru"]["ranks"]),2)
        for name,artifact in fold["model_artifact_ids"].items():
            predicted=rt.predict_reviewed(registry_path=self.db,request_id=key,artifact_id=artifact,
                                         session_date=fold["test_start"])
            expected={r["security_id"]:r["prediction"] for r in result["predictions"][name]
                      if r["date"]==fold["test_start"]}
            for row in predicted["predictions"]:
                self.assertAlmostEqual(row["prediction"],expected[row["security_id"]],places=6)
        resumed=rt.train_reviewed(registry_path=self.db,request_id=key)
        self.assertEqual(resumed["resumed_folds"],1)
        self.assertEqual(result["predictions"],resumed["predictions"])
        revoked=rt.review_template(registry_path=self.db,request_id=key,reviewer="fixture-reviewer",
                                   decision="REVOKE",reason="End of signed sequence test")
        rt.record_review(registry_path=self.db,review=revoked,signature=rt._signature(revoked))
        with self.assertRaisesRegex(ValueError,"APPROVAL_REQUIRED"):
            rt.train_reviewed(registry_path=self.db,request_id=key)
        with self.assertRaisesRegex(ValueError,"APPROVAL_REQUIRED"):
            rt.predict_reviewed(registry_path=self.db,request_id=key,artifact_id=fold["model_artifact_ids"]["gru"],
                                session_date=fold["test_start"])

    @unittest.skipUnless(importlib.util.find_spec("torch"),"research-deep extra")
    def test_changing_request_prevents_reuse_of_prior_checkpoint_or_reordered_sequence(self):
        self.config.update(models=["lstm","transformer"],sequence_length=3,test_sessions=50,sequence_epochs=1)
        first=self.request()
        self.approve(first)
        result=rt.train_reviewed(registry_path=self.db,request_id=first)
        fold=result["folds"][0]
        for name,artifact in fold["model_artifact_ids"].items():
            predictions=rt.predict_reviewed(registry_path=self.db,request_id=first,artifact_id=artifact,
                                            session_date=fold["test_start"])
            self.assertEqual(len(predictions["predictions"]),4)
            with self.assertRaisesRegex(ValueError,"SESSION_NOT_FOUND"):
                rt.predict_reviewed(registry_path=self.db,request_id=first,artifact_id=artifact,
                                    session_date=self.panel["sessions"][0]["date"])
        wrong={**self.panel,"sessions":self.panel["sessions"][:3][::-1]}
        with self.assertRaisesRegex(ValueError,"WINDOW_NOT_APPROVED"):
            rt.ReviewedContext(self.db,first,digest(wrong)).verify_payload(wrong)
        quality=Path(self.evidence["quality_review"])
        quality.write_text("Updated independent fixture evidence",encoding="utf-8")
        second=self.request()
        self.approve(second)
        current=rt.train_reviewed(registry_path=self.db,request_id=second)
        self.assertNotEqual(result["checkpoint_run_id"],current["checkpoint_run_id"])
        self.assertEqual(current["resumed_folds"],0)
        with self.assertRaisesRegex(ValueError,"ADMISSION_MISMATCH"):
            rt.predict_reviewed(registry_path=self.db,request_id=second,
                                artifact_id=fold["model_artifact_ids"]["lstm"],session_date=fold["test_start"])

    def test_trust_root_signature_and_self_approval_rejected(self):
        key=self.request()
        review=rt.review_template(registry_path=self.db,request_id=key,reviewer="fixture-reviewer",
                                 decision="APPROVE",reason="explicit offline fixture review")
        with patch.dict("os.environ",{"ATLASPM_DATA_REVIEW_KEY":""}):
            with self.assertRaisesRegex(ValueError,"TRUST_ROOT"):
                rt.record_review(registry_path=self.db,review=review,signature="0"*64)
        with self.assertRaisesRegex(ValueError,"SIGNATURE_INVALID"):
            rt.record_review(registry_path=self.db,review=review,signature="0"*64)
        with patch.dict("os.environ",{"ATLASPM_DATA_REVIEWER":"fixture-requester"}):
            review["reviewer"]="fixture-requester"
            with self.assertRaisesRegex(ValueError,"SELF_APPROVAL"):
                rt.record_review(registry_path=self.db,review=review,signature=rt._signature(review))

    def test_expiry_revocation_and_chain_integrity_fail_closed(self):
        key=self.request()
        review=self.approve(key)
        future=datetime.fromisoformat(review["expires_at"])+timedelta(seconds=1)
        with patch.object(rt,"datetime") as clock:
            clock.now.return_value=future
            self.assertIn("EXPIRED",rt.status(registry_path=self.db,request_id=key)["reason"])
        revoked=rt.review_template(registry_path=self.db,request_id=key,reviewer="fixture-reviewer",
                                   decision="REVOKE",reason="Fixture authorization revoked after validation")
        rt.record_review(registry_path=self.db,review=revoked,signature=rt._signature(revoked))
        with self.assertRaisesRegex(ValueError,"APPROVAL_REQUIRED"):
            rt.train_reviewed(registry_path=self.db,request_id=key)
        with closing(sqlite3.connect(self.db)) as con,con:
            con.execute("UPDATE data_training_reviews SET event_sha256=? WHERE sequence=1",("0"*64,))
        self.assertIn("INTEGRITY",rt.status(registry_path=self.db,request_id=key)["reason"])

    def test_exact_data_evidence_and_config_binding(self):
        key=self.request()
        self.approve(key)
        self.data.write_text(self.data.read_text()+"\n",encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"DATASET_CHANGED"):
            rt.train_reviewed(registry_path=self.db,request_id=key)
        self.data.write_text(json.dumps(self.panel),encoding="utf-8")
        evidence=Path(self.evidence["data_rights"])
        evidence.write_text("Changed rights evidence",encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"EVIDENCE_CHANGED"):
            rt.train_reviewed(registry_path=self.db,request_id=key)

    def test_kernel_cannot_change_reviewed_horizon_or_model_configuration(self):
        key=self.request()
        self.approve(key)
        from atlaspm.research.training_engine import _train
        context=rt.ReviewedContext(self.db.resolve(),key)
        with self.assertRaisesRegex(ValueError,"UNAPPROVED_KERNEL_OPTION"):
            _train(self.panel,models=["ridge"],model_artifact_path=str(self.db.resolve()),_reviewed_context=context)
        with self.assertRaisesRegex(ValueError,"REAL_TRAINING_DATA_NOT_APPROVED"):
            train(self.panel,_reviewed_context=context)

    def test_malformed_or_synthetic_identity_and_source_mismatch_rejected(self):
        original=deepcopy(self.panel)
        cases=[("security_id","SYN:AAA"),("source","synthetic"),("source","unreviewed_provider")]
        for field,value in cases:
            with self.subTest(field=field,value=value):
                self.panel=deepcopy(original)
                self.panel["sessions"][0]["assets"][0][field]=value
                self.data.write_text(json.dumps(self.panel),encoding="utf-8")
                with self.assertRaisesRegex(ValueError,"TYPED_SECURITY"):
                    self.request()
        self.panel=deepcopy(original)
        self.panel["data_origin"]="external_data"
        self.data.write_text(json.dumps(self.panel),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"ORIGIN_MISMATCH"):
            self.request()

    def test_valid_review_does_not_override_point_in_time_validation(self):
        self.panel["sessions"][2]["assets"][0]["available_at"]="2099-01-01T21:00:00Z"
        self.data.write_text(json.dumps(self.panel),encoding="utf-8")
        key=self.request()
        self.approve(key)
        with self.assertRaisesRegex(ValueError,"FEATURE_LOOKAHEAD"):
            rt.train_reviewed(registry_path=self.db,request_id=key)

    def test_revoke_during_fit_prevents_publishing_result(self):
        key=self.request()
        self.approve(key)
        from atlaspm.research.training_engine import _predict_tabular_fold
        fired=[]
        def revoke(*args,**kwargs):
            if not fired:
                fired.append(True)
                review=rt.review_template(registry_path=self.db,request_id=key,reviewer="fixture-reviewer",
                    decision="REVOKE",reason="Revoked while offline fixture fitting was in progress")
                rt.record_review(registry_path=self.db,review=review,signature=rt._signature(review))
            return _predict_tabular_fold(*args,**kwargs)
        with patch("atlaspm.research.training_engine._predict_tabular_fold",side_effect=revoke):
            with self.assertRaisesRegex(ValueError,"APPROVAL_REQUIRED"):
                rt.train_reviewed(registry_path=self.db,request_id=key)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM research_runs").fetchone()[0],0)

    def test_review_future_expiry_and_omitted_evidence_cannot_authorize(self):
        key=self.request()
        review=rt.review_template(registry_path=self.db,request_id=key,reviewer="fixture-reviewer",
                                 decision="APPROVE",reason="explicit offline fixture review")
        review["issued_at"]=(datetime.now(UTC)+timedelta(days=1)).isoformat()
        with self.assertRaisesRegex(ValueError,"FUTURE"):
            rt.record_review(registry_path=self.db,review=review,signature=rt._signature(review))
        review["issued_at"]=datetime.now(UTC).isoformat()
        review["accepted_evidence_roles"]=[]
        with self.assertRaisesRegex(ValueError,"EVIDENCE_ACCEPTANCE"):
            rt.record_review(registry_path=self.db,review=review,signature=rt._signature(review))
        self.evidence.pop("delistings")
        with self.assertRaisesRegex(ValueError,"SIX_DATA_REVIEW"):
            self.request()

    def test_request_and_approval_are_idempotent_without_duplicate_events(self):
        key=self.request()
        self.assertEqual(key,self.request())
        review=self.approve(key)
        repeated=rt.record_review(registry_path=self.db,review=review,signature=rt._signature(review))
        self.assertTrue(repeated["reused"])
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM data_training_reviews").fetchone()[0],1)
        with patch.object(rt,"_code_digest",return_value=digest("different code")):
            self.assertIn("PIPELINE_CHANGED",rt.status(registry_path=self.db,request_id=key)["reason"])

    def test_cli_request_review_and_training_entry(self):
        config=self.root/"config.json"
        config.write_text(json.dumps(self.config),encoding="utf-8")
        evidence=self.root/"evidence.json"
        evidence.write_text(json.dumps(self.evidence),encoding="utf-8")
        def run(*args):
            output=io.StringIO()
            with patch("sys.argv",["reviewed_training","--registry",str(self.db),*args]),redirect_stdout(output):
                code=rt.main()
            return code,json.loads(output.getvalue())
        _,request=run("request","--dataset",str(self.data),"--config",str(config),"--evidence",str(evidence),"--requester","fixture-requester")
        key=request["request_id"]
        code,status=run("status",key)
        self.assertEqual(code,2)
        self.assertEqual(status["state"],"BLOCKED")
        _,review=run("review-template",key,"--reviewer","fixture-reviewer","--decision","APPROVE","--reason","Offline deterministic fixture review only")
        approval=self.root/"approval.json"
        approval.write_text(json.dumps(review),encoding="utf-8")
        _,signature=run("sign-review","--review",str(approval))
        sig=self.root/"signature.json"
        sig.write_text(json.dumps(signature),encoding="utf-8")
        _,record=run("record-review","--review",str(approval),"--signature-file",str(sig))
        self.assertEqual(record["state"],"APPROVE")
        code,report=run("train",key)
        self.assertEqual(code,0)
        self.assertFalse(report["real_data_training_performed"])
        self.assertGreater(report["metrics"]["ridge"]["samples"],0)
        self.assertNotIn("predictions",report)

    def test_real_module_cli_preserves_context_identity_for_training_and_inference(self):
        key=self.request()
        self.approve(key)
        def invoke(*action):
            result=subprocess.run([sys.executable,"-m","atlaspm.research.reviewed_training",
                "--registry",str(self.db),*action],capture_output=True,text=True,timeout=30,check=False)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        report=invoke("train",key)
        self.assertTrue(report["training_data_authorized"])
        self.assertFalse(report["real_data_training_performed"])
        fold=report["folds"][-1]
        predicted=invoke("predict",key,"--artifact-id",fold["model_artifact_ids"]["ridge"],"--session-date",fold["test_start"])
        self.assertGreater(len(predicted["predictions"]),0)
        self.assertFalse(predicted["trade_authorized"])

    def test_revocation_at_final_publication_is_checked_under_registry_transaction(self):
        key=self.request()
        self.approve(key)
        original=rt.register
        def revoke_then_publish(*args,**kwargs):
            review=rt.review_template(registry_path=self.db,request_id=key,reviewer="fixture-reviewer",
                decision="REVOKE",reason="Revoked at the final publication boundary")
            rt.record_review(registry_path=self.db,review=review,signature=rt._signature(review))
            return original(*args,**kwargs)
        with patch.object(rt,"register",side_effect=revoke_then_publish):
            with self.assertRaisesRegex(ValueError,"APPROVAL_REQUIRED"):
                rt.train_reviewed(registry_path=self.db,request_id=key)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM research_runs").fetchone()[0],0)
