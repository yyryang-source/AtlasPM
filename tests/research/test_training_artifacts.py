import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from atlaspm.research.training_artifacts import ModelArtifacts,predict_snapshot
from atlaspm.research.training_engine import train
from .test_training_engine import fixture


@unittest.skipUnless(find_spec("numpy"),"numpy required")
class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.cwd=Path.cwd()
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir,self.cwd)
        os.chdir(self.tmp.name)
        self.path="local_data/models.sqlite3"
        self.payload=fixture()

    def verify_model(self,models,length):
        out=train(self.payload,minimum_train_sessions=10,test_sessions=20,models=models,
                  sequence_length=length,sequence_epochs=2,model_artifact_path=self.path)
        store=ModelArtifacts(self.path)
        first=out["folds"][0]
        day=first["test_start"]
        i=next(i for i,r in enumerate(self.payload["sessions"]) if r["date"]==day)
        for name,key in first["model_artifact_ids"].items():
            record=store.load(key)
            n=record["sequence_length"]
            window={**self.payload,"sessions":self.payload["sessions"][i-n+1:i+1]}
            replay=predict_snapshot(record,window)
            from atlaspm.research.intelligence import predict_local_artifact
            routed=predict_local_artifact(self.path,key,window)
            self.assertEqual(replay['predictions'],routed['predictions'])
            self.assertEqual(routed['artifact_id'],key)
            self.assertFalse(routed['approved_for_backtest'])
            expected={r["security_id"]:r["prediction"] for r in out["predictions"][name] if r["date"]==day}
            self.assertFalse(replay["live_execution_enabled"])
            self.assertFalse(record["model_registry_admission"])
            self.assertEqual(set(expected),{r["security_id"] for r in replay["predictions"]})
            for row in replay["predictions"]:
                self.assertAlmostEqual(row["prediction"],expected[row["security_id"]],places=6)
        return out,store

    def test_tabular_snapshot_preserves_panel_window(self):
        self.verify_model(['ridge','historical_mean'],3)

    def test_linear_roundtrip_and_tamper(self):
        out,store=self.verify_model(["ridge","historical_mean"],1)
        key=out["folds"][0]["model_artifact_ids"]["ridge"]
        record=store.load(key)
        from datetime import date,timedelta
        from atlaspm.research.intelligence import artifact_decision
        day=record["test_start"]
        session=next(s for s in self.payload["sessions"] if s["date"]==day)
        window={**self.payload,"sessions":[session]}
        expected=predict_snapshot(record,window)["predictions"][0]
        dates=[(date.fromisoformat(day)+timedelta(days=i+1)).isoformat() for i in range(record["horizon"])]
        decision=artifact_decision([{"artifact_db":self.path,"artifact_id":key,"payload":window}],
            security_id=expected["security_id"],as_of=session["close_at"],future_session_dates=dates,
            weights={key:1},cost_fraction=0)
        self.assertEqual(decision["forecasts"][0]["prediction"],expected["prediction"])
        self.assertFalse(decision["forecasts"][0]["numeric_eligible"])
        self.assertEqual(decision["decision"]["candidates"][0]["action"],"NO_TRADE")
        self.assertFalse(decision["trade_authorized"])
        with self.assertRaisesRegex(ValueError,"ARTIFACT_LOOKAHEAD"):
            predict_snapshot(record,{**self.payload,"sessions":self.payload["sessions"][:1]})
        with closing(sqlite3.connect(store.path)) as con,con:
            con.execute("UPDATE model_artifacts SET payload='{}' WHERE artifact_id=?",(key,))
        with self.assertRaisesRegex(ValueError,"ARTIFACT_INTEGRITY_FAILURE"):
            store.load(key)

    def test_resume_artifact_references(self):
        options=dict(minimum_train_sessions=10,models=["ridge"],model_artifact_path=self.path,
                     checkpoint_path="local_data/checkpoints.sqlite3")
        a=train(self.payload,**options)
        b=train(self.payload,**options)
        self.assertEqual(a["folds"],b["folds"])
        self.assertEqual(b["resumed_folds"],len(a["folds"]))

    @unittest.skipUnless(all(find_spec(m) for m in ("sklearn","lightgbm","xgboost","catboost")),"research-ml required")
    def test_optional_model_roundtrip(self):
        self.verify_model(["elastic_net","random_forest","mlp","lightgbm","xgboost","catboost"],1)

    @unittest.skipUnless(find_spec("torch"),"torch required")
    def test_sequence_roundtrip(self):
        import torch
        from unittest.mock import patch
        original = torch.nn.TransformerEncoder.forward
        observed = []
        def bounded(module, *args, **kwargs):
            observed.append(torch.get_num_threads())
            self.assertEqual(observed[-1], 1)
            return original(module, *args, **kwargs)
        previous = torch.get_num_threads()
        try:
            torch.set_num_threads(2)
            with patch.object(torch.nn.TransformerEncoder, "forward", bounded):
                self.verify_model(["lstm","gru","transformer"],3)
            self.assertTrue(observed)
            self.assertEqual(torch.get_num_threads(), 2)
        finally:
            torch.set_num_threads(previous)
