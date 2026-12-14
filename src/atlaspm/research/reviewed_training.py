"""Explicit operator-reviewed data admission for the existing numerical trainer.

An authenticated review authorizes one exact dataset, evidence set, code version
and training configuration. It is not independent source authentication, model
promotion, formal backtest admission or execution authority. No trust root is
configured automatically. HMAC follows the existing local governance workflow;
the reviewer must control a separate OS account/process from research workers.
"""
from __future__ import annotations

from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from atlaspm.data.market_db import private_path
from atlaspm.research.training_sequence import SEQUENCE_MODELS
from atlaspm.engine.contracts import timestamp
from atlaspm.research.training_registry import FLAGS, _connect, canonical, digest, local_path, register

SCHEMA="atlaspm_reviewed_training_admission_v1"
EVIDENCE_ROLES=frozenset({"data_rights","point_in_time","security_identity","corporate_actions","delistings","quality_review"})
CONFIG_DEFAULTS={"horizon":5,"minimum_train_sessions":20,"test_sessions":5,
    "embargo_sessions":1,"ridge_alpha":1.,"models":["ridge","historical_mean"],
    "seed":42,"array_budget_mib":64,"training_window_sessions":None,"entry_lag_sessions":0}
MAX_DATA_BYTES=32*1024*1024
MAX_EVIDENCE_BYTES=16*1024*1024
SHA=re.compile(r"[a-f0-9]{64}")
SID=re.compile(r"(?:conid:[1-9][0-9]{0,18}|ISIN:[A-Z]{2}[A-Z0-9]{10})")


@dataclass(frozen=True)
class AdmissionScope:
    schema: str
    trust_prefix: str
    purpose: str


TRAINING_SCOPE=AdmissionScope(SCHEMA,"ATLASPM_DATA", "training_only_no_model_promotion_or_execution")


def _identity(value):
    if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}",value):
        raise ValueError("DATA_REVIEW_IDENTITY_REQUIRED")
    return value


def _file(path,limit):
    candidate=Path(path).expanduser().absolute()
    if (Path.cwd()/"local_data").is_symlink() or any(p.is_symlink() for p in (candidate,*candidate.parents)):
        raise ValueError("DATA_REVIEW_SYMLINK_DENIED")
    p=private_path(candidate,exists=True)
    if p.is_symlink() or not p.is_file():
        raise ValueError("DATA_REVIEW_REGULAR_PRIVATE_FILE_REQUIRED")
    with p.open("rb") as handle:
        raw=handle.read(limit+1)
    if not raw or len(raw)>limit:
        raise ValueError("DATA_REVIEW_FILE_BUDGET")
    return raw,{"path":str(p),"sha256":hashlib.sha256(raw).hexdigest(),"bytes":len(raw)}


def _json(raw):
    def unique(pairs):
        out={}
        for key,value in pairs:
            if key in out:
                raise ValueError("DATA_REVIEW_DUPLICATE_JSON_KEY")
            out[key]=value
        return out
    return json.loads(raw,object_pairs_hook=unique,parse_constant=lambda _: (_ for _ in ()).throw(ValueError("NONFINITE_JSON")))


def _code_digest():
    root=Path(__file__).parent
    files=sorted(root.glob("training_*.py"))+[Path(__file__),root/"data_admission.py",root.parent/"engine"/"contracts.py"]
    return digest({str(p.relative_to(root.parent)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files})


def _dependency_versions(settings):
    from atlaspm.research.training_models import versions
    import platform
    deps={"python":platform.python_version(),**versions(settings["models"])}
    if set(settings["models"]).intersection(SEQUENCE_MODELS):
        from importlib.metadata import version,PackageNotFoundError
        try:
            deps["torch"]=version("torch")
        except PackageNotFoundError as exc:
            raise ValueError("SEQUENCE_MODEL_REQUIRES_PYTORCH") from exc
    return deps


def configuration(raw):
    from atlaspm.engine.contracts import finite
    from atlaspm.research.training_dataset import HORIZONS
    from atlaspm.research.training_models import MODELS,validate_parameters
    optional={"sequence_length","sequence_epochs","batch_size","device","parallelism","model_parameters","ensemble","monitoring"}
    if not isinstance(raw,dict) or set(raw)-set(CONFIG_DEFAULTS)-optional:
        raise ValueError("REVIEWED_TRAINING_CONFIG_FIELDS")
    result={**CONFIG_DEFAULTS,**raw}
    for field,lo,hi in (("minimum_train_sessions",2,5000),("test_sessions",1,1000),
                        ("embargo_sessions",1,252),("seed",0,2**31-1),("array_budget_mib",1,1024)):
        if type(result[field]) is not int or not lo<=result[field]<=hi:
            raise ValueError("REVIEWED_TRAINING_CONFIG_RANGE:"+field)
    if type(result["horizon"]) is not int or result["horizon"] not in HORIZONS:
        raise ValueError("REVIEWED_TRAINING_HORIZON")
    if type(result["entry_lag_sessions"]) is not int or result["entry_lag_sessions"] not in (0,1):
        raise ValueError("REVIEWED_TRAINING_ENTRY_LAG")
    window=result["training_window_sessions"]
    if window is not None and (type(window) is not int or not result["minimum_train_sessions"]<=window<=5000):
        raise ValueError("REVIEWED_TRAINING_WINDOW")
    result["ridge_alpha"]=finite(result["ridge_alpha"],"ridge_alpha",minimum=.000001)
    names=result["models"]
    if (not isinstance(names,list) or not 1<=len(names)<=len(MODELS+SEQUENCE_MODELS)
        or any(m not in MODELS+SEQUENCE_MODELS for m in names) or len(names)!=len(set(names))):
        raise ValueError("REVIEWED_TRAINING_UNKNOWN_OR_DUPLICATE_MODELS")
    if "model_parameters" in raw:
        params=raw["model_parameters"]
        if not isinstance(params,dict) or set(params)-set(names):
            raise ValueError("INVALID_MODEL_PARAMETER_MAPPING")
        result["model_parameters"]={k:validate_parameters(k,v) for k,v in params.items()}
    if set(names).intersection(SEQUENCE_MODELS):
        for key,lo,hi,default in (("sequence_length",2,252,None),("sequence_epochs",1,200,12),("batch_size",1,8192,64)):
            value=result.setdefault(key,default)
            if type(value) is not int or not lo<=value<=hi:
                raise ValueError("REVIEWED_TRAINING_CONFIG_RANGE:"+key)
        device=result.setdefault("device","cpu")
        if device not in ("cpu","cuda"):
            raise ValueError("REVIEWED_TRAINING_DEVICE")
        if "parallelism" in result or device=="cuda":
            from atlaspm.research.training_distributed import validate_parallelism
            validate_parallelism(result.get("parallelism"),device,result["batch_size"])
    elif (optional-{"model_parameters","monitoring","ensemble"}).intersection(raw):
        raise ValueError("REVIEWED_SEQUENCE_SETTINGS_REQUIRE_SEQUENCE_MODEL")
    for kind in ("ensemble","monitoring"):
        if kind not in raw:
            continue
        opts=raw[kind]
        ensemble=kind=="ensemble"
        extras={"temperature","reference_model"} if ensemble else {"coverage","baseline"}
        fields={"window_dates","minimum_dates","drift_ratio","minimum_improvement"}|extras
        if not isinstance(opts,dict) or set(opts)-fields or len(names)<2:
            raise ValueError("REVIEWED_TRAINING_COMPARISON_FIELDS")
        reference=opts.get("reference_model" if ensemble else "baseline","historical_mean")
        if reference not in names:
            raise ValueError("REVIEWED_TRAINING_COMPARISON_BASELINE")
        window,minimum=opts.get("window_dates",30),opts.get("minimum_dates",10)
        if type(window) is not int or type(minimum) is not int or not 2<=minimum<=window<=252:
            raise ValueError("REVIEWED_TRAINING_COMPARISON_WINDOW")
        ratio=finite(opts.get("drift_ratio",1.5),"drift_ratio")
        improvement=finite(opts.get("minimum_improvement",.05),"minimum_improvement")
        if ratio<=1 or not 0<=improvement<1:
            raise ValueError("REVIEWED_TRAINING_COMPARISON_THRESHOLDS")
        common=dict(window_dates=window,minimum_dates=minimum,drift_ratio=ratio,minimum_improvement=improvement)
        if ensemble:
            temperature=finite(opts.get("temperature",.01),"temperature",minimum=.000001)
            result[kind]=dict(**common,reference_model=reference,temperature=temperature)
        else:
            coverage=finite(opts.get("coverage",.9),"coverage")
            if not .5<coverage<1:
                raise ValueError("REVIEWED_TRAINING_COMPARISON_COVERAGE")
            result[kind]=dict(**common,baseline=reference,coverage=coverage)
    return result


def _fixture_source(value):
    """Reject explicit fixture labels. Missing labels never prove authenticity."""
    return isinstance(value, str) and any(tag in value.casefold() for tag in ("fixture", "synthetic"))


def _panel(payload):
    """Typed locally prepared panel; no conversion to SYN identities or sources."""
    fields={"mode","synthetic_fixture","data_origin","providers","feature_names","sessions"}
    if not isinstance(payload,dict) or set(payload)!=fields or payload["mode"]!="reviewed":
        raise ValueError("REVIEWED_PANEL_SCHEMA")
    origin=payload["data_origin"]
    if origin not in {"external_data","deterministic_test_fixture"} or payload["synthetic_fixture"] is not (origin=="deterministic_test_fixture"):
        raise ValueError("REVIEWED_PANEL_ORIGIN_MISMATCH")
    providers=payload["providers"]
    if (not isinstance(providers,list) or not 1<=len(providers)<=16 or len(set(providers))!=len(providers)
        or any(not isinstance(p,str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,63}",p) or p=="synthetic" for p in providers)):
        raise ValueError("REVIEWED_PANEL_PROVIDERS")
    if origin=="deterministic_test_fixture" and providers!=["deterministic_test_fixture"]:
        raise ValueError("REVIEWED_TEST_FIXTURE_SOURCE_REQUIRED")
    if origin=="external_data" and any(_fixture_source(p) for p in providers):
        raise ValueError("REVIEWED_PANEL_FIXTURE_CANNOT_BE_REAL")
    names=payload["feature_names"]
    if (not isinstance(names,list) or not 1<=len(names)<=128 or len(set(names))!=len(names)
        or any(not isinstance(n,str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}",n)
               or n.lower().startswith(("label","future","target")) for n in names)):
        raise ValueError("REVIEWED_PANEL_FEATURE_SCHEMA")
    sessions=payload["sessions"]
    if not isinstance(sessions,list) or not 1<=len(sessions)<=5000:
        raise ValueError("REVIEWED_PANEL_SESSION_BUDGET")
    count=0
    for session in sessions:
        if not isinstance(session,dict) or set(session)!={"date","close_at","assets"}:
            raise ValueError("REVIEWED_PANEL_SESSION_FIELDS")
        assets=session["assets"]
        if not isinstance(assets,list) or not 1<=len(assets)<=10000:
            raise ValueError("REVIEWED_PANEL_ASSET_BUDGET")
        count+=len(assets)
        if count>500000:
            raise ValueError("REVIEWED_PANEL_ROW_BUDGET")
        for row in assets:
            if (not isinstance(row,dict) or set(row)!={"security_id","source","observed_at","available_at","close","features"}
                or not isinstance(row["security_id"],str) or not SID.fullmatch(row["security_id"])
                or row["source"] not in providers):
                raise ValueError("REVIEWED_PANEL_TYPED_SECURITY_AND_SOURCE_REQUIRED")
    return names


def _tables(con):
    con.execute("""CREATE TABLE IF NOT EXISTS data_training_requests (
        request_id TEXT PRIMARY KEY,body_json TEXT NOT NULL) WITHOUT ROWID""")
    con.execute("""CREATE TABLE IF NOT EXISTS data_training_reviews (
        request_id TEXT NOT NULL,sequence INTEGER NOT NULL,body_json TEXT NOT NULL,
        signature TEXT NOT NULL,event_sha256 TEXT NOT NULL,
        PRIMARY KEY(request_id,sequence),FOREIGN KEY(request_id) REFERENCES data_training_requests(request_id)) WITHOUT ROWID""")


def request_admission(*,registry_path,dataset_path,config,evidence,requester):
    requester=_identity(requester)
    settings=configuration(config)
    raw,source=_file(dataset_path,MAX_DATA_BYTES)
    payload=_json(raw)
    _panel(payload)
    if not isinstance(evidence,dict) or set(evidence)!=EVIDENCE_ROLES:
        raise ValueError("SIX_DATA_REVIEW_EVIDENCE_CATEGORIES_REQUIRED")
    artifacts={role:_file(evidence[role],MAX_EVIDENCE_BYTES)[1] for role in sorted(evidence)}
    body={"schema":SCHEMA,"requester":requester,"dataset_file":source,"dataset_sha256":digest(payload),
          "config":settings,"config_sha256":digest(settings),"evidence":artifacts,
          "pipeline_code_sha256":_code_digest(),"dependency_versions":_dependency_versions(settings),
          "data_origin":payload["data_origin"],
          "purpose":"training_only_no_model_promotion_or_execution"}
    request_id=digest(body)
    with closing(_connect(local_path(registry_path))) as con,con:
        _tables(con)
        con.execute("INSERT OR IGNORE INTO data_training_requests VALUES (?,?)",(request_id,canonical(body)))
    return {**FLAGS,"request_id":request_id,"request":body,"state":"PENDING_INDEPENDENT_OPERATOR_REVIEW",
            "training_data_authorized":False,"source_authenticity_verified_by_software":False}


def _request(con,request_id,*,_scope=TRAINING_SCOPE):
    if not isinstance(request_id,str) or not SHA.fullmatch(request_id):
        raise ValueError("DATA_REVIEW_REQUEST_ID")
    row=con.execute("SELECT body_json FROM data_training_requests WHERE request_id=?",(request_id,)).fetchone()
    if row is None:
        raise ValueError("DATA_REVIEW_REQUEST_NOT_FOUND")
    body=_json(row[0])
    if digest(body)!=request_id or body.get("schema")!=_scope.schema or body.get("purpose")!=_scope.purpose or body.get("config_sha256")!=digest(body["config"]):
        raise ValueError("DATA_REVIEW_REQUEST_INTEGRITY")
    return body


def _trust(reviewer,*,_scope=TRAINING_SCOPE):
    configured=os.environ.get(_scope.trust_prefix+"_REVIEWER","")
    secret=os.environ.get(_scope.trust_prefix+"_REVIEW_KEY","")
    if reviewer!=configured or not SHA.fullmatch(secret):
        raise ValueError("DATA_REVIEW_TRUST_ROOT_NOT_CONFIGURED")
    return bytes.fromhex(secret)


def _signature(body,*,_scope=TRAINING_SCOPE):
    if body.get("schema")!=_scope.schema:
        raise ValueError("DATA_REVIEW_SCOPE_MISMATCH")
    return hmac.new(_trust(body["reviewer"],_scope=_scope),canonical(body).encode("utf-8"),hashlib.sha256).hexdigest()


def _reviews(con,request_id,request,*,_scope=TRAINING_SCOPE):
    previous=request_id
    events=[]
    for sequence,raw,signature,sha in con.execute("SELECT sequence,body_json,signature,event_sha256 FROM data_training_reviews WHERE request_id=? ORDER BY sequence",(request_id,)):
        body=_json(raw)
        if (sequence!=len(events)+1 or body.get("request_id")!=request_id
            or body.get("previous_event_sha256")!=previous or digest([body,signature])!=sha
            or body.get("reviewer")==request["requester"]
            or not isinstance(signature,str) or not hmac.compare_digest(_signature(body,_scope=_scope),signature)):
            raise ValueError("DATA_REVIEW_EVENT_INTEGRITY")
        action=body.get("decision")
        prior=events[-1]["body"]["decision"] if events else "REQUEST"
        if (prior,action) not in {("REQUEST","APPROVE"),("REQUEST","REJECT"),("APPROVE","REVOKE")}:
            raise ValueError("DATA_REVIEW_EVENT_TRANSITION")
        events.append({"body":body,"signature":signature,"event_sha256":sha})
        previous=sha
    return events


def review_template(*,registry_path,request_id,reviewer,decision,reason,valid_days=7,_scope=TRAINING_SCOPE):
    reviewer=_identity(reviewer)
    if decision not in {"APPROVE","REJECT","REVOKE"} or not isinstance(reason,str) or not 8<=len(reason)<=1000:
        raise ValueError("DATA_REVIEW_DECISION_AND_REASON_REQUIRED")
    if type(valid_days) is not int or not 1<=valid_days<=30:
        raise ValueError("DATA_REVIEW_MAX_30_DAY_VALIDITY")
    with closing(_connect(local_path(registry_path))) as con:
        _tables(con)
        request=_request(con,request_id,_scope=_scope)
        events=_reviews(con,request_id,request,_scope=_scope)
    now=datetime.now(UTC)
    return {"schema":_scope.schema,"request_id":request_id,"reviewer":reviewer,"decision":decision,"reason":reason,
            "issued_at":now.isoformat(),"expires_at":(now+timedelta(days=valid_days)).isoformat(),
            "previous_event_sha256":events[-1]["event_sha256"] if events else request_id,
            "accepted_evidence_roles":sorted(EVIDENCE_ROLES) if decision=="APPROVE" else []}


def record_review(*,registry_path,review,signature,_scope=TRAINING_SCOPE):
    fields={"schema","request_id","reviewer","decision","reason","issued_at","expires_at",
            "previous_event_sha256","accepted_evidence_roles"}
    if not isinstance(review,dict) or set(review)!=fields or review["schema"]!=_scope.schema:
        raise ValueError("DATA_REVIEW_SCHEMA")
    _identity(review["reviewer"])
    if not isinstance(review["reason"],str) or not 8<=len(review["reason"])<=1000:
        raise ValueError("DATA_REVIEW_REASON_REQUIRED")
    issued=timestamp(review["issued_at"],"issued_at")
    expires=timestamp(review["expires_at"],"expires_at")
    now=datetime.now(UTC)
    if not issued<=now<expires or expires-issued>timedelta(days=30):
        raise ValueError("DATA_REVIEW_EXPIRED_OR_FUTURE")
    if not isinstance(signature,str) or not SHA.fullmatch(signature) or not hmac.compare_digest(signature,_signature(review,_scope=_scope)):
        raise ValueError("DATA_REVIEW_SIGNATURE_INVALID")
    roles=sorted(EVIDENCE_ROLES) if review["decision"]=="APPROVE" else []
    if review["accepted_evidence_roles"]!=roles:
        raise ValueError("DATA_REVIEW_INCOMPLETE_EVIDENCE_ACCEPTANCE")
    with closing(_connect(local_path(registry_path))) as con,con:
        con.execute("BEGIN IMMEDIATE")
        _tables(con)
        request=_request(con,review["request_id"],_scope=_scope)
        if review["reviewer"]==request["requester"]:
            raise ValueError("DATA_REVIEW_SELF_APPROVAL_FORBIDDEN")
        events=_reviews(con,review["request_id"],request,_scope=_scope)
        sha=digest([review,signature])
        if events and events[-1]["event_sha256"]==sha:
            return {**FLAGS,"request_id":review["request_id"],"state":review["decision"],"event_sha256":sha,"reused":True}
        prior=events[-1]["body"]["decision"] if events else "REQUEST"
        predecessor=events[-1]["event_sha256"] if events else review["request_id"]
        if review["previous_event_sha256"]!=predecessor or (prior,review["decision"]) not in {("REQUEST","APPROVE"),("REQUEST","REJECT"),("APPROVE","REVOKE")}:
            raise ValueError("DATA_REVIEW_TRANSITION_OR_REVISION_CONFLICT")
        con.execute("INSERT INTO data_training_reviews VALUES (?,?,?,?,?)",
                    (review["request_id"],len(events)+1,canonical(review),signature,sha))
    return {**FLAGS,"request_id":review["request_id"],"state":review["decision"],"event_sha256":sha,"reused":False}


def _verified(registry_path,request_id,*,connection=None):
    manager=closing(_connect(local_path(registry_path))) if connection is None else nullcontext(connection)
    with manager as con:
        _tables(con)
        request=_request(con,request_id)
        events=_reviews(con,request_id,request)
    if not events or events[-1]["body"]["decision"]!="APPROVE":
        raise ValueError("INDEPENDENT_DATA_REVIEW_APPROVAL_REQUIRED")
    approval=events[-1]["body"]
    now=datetime.now(UTC)
    if not timestamp(approval["issued_at"],"issued")<=now<timestamp(approval["expires_at"],"expires"):
        raise ValueError("DATA_REVIEW_EXPIRED_OR_FUTURE")
    if approval["accepted_evidence_roles"]!=sorted(EVIDENCE_ROLES):
        raise ValueError("DATA_REVIEW_INCOMPLETE_EVIDENCE_ACCEPTANCE")
    if request["pipeline_code_sha256"]!=_code_digest():
        raise ValueError("DATA_REVIEW_PIPELINE_CHANGED")
    if request["dependency_versions"]!=_dependency_versions(request["config"]):
        raise ValueError("DATA_REVIEW_DEPENDENCIES_CHANGED")
    raw,source=_file(request["dataset_file"]["path"],MAX_DATA_BYTES)
    if source!=request["dataset_file"]:
        raise ValueError("DATA_REVIEW_DATASET_CHANGED")
    for artifact in request["evidence"].values():
        if _file(artifact["path"],MAX_EVIDENCE_BYTES)[1]!=artifact:
            raise ValueError("DATA_REVIEW_EVIDENCE_CHANGED")
    payload=_json(raw)
    if digest(payload)!=request["dataset_sha256"]:
        raise ValueError("DATA_REVIEW_DATASET_INTEGRITY")
    _panel(payload)
    return request,payload,events[-1]["event_sha256"]


def _sequence_checkpoint(path):
    # Workers only need the separate, locally scoped numerical checkpoint store.
    candidate=Path(path).with_suffix(".sequence.sqlite3")
    if candidate.is_symlink():
        raise ValueError("REVIEWED_CHECKPOINT_SYMLINK_DENIED")
    return str(local_path(candidate))


@dataclass(frozen=True)
class ReviewedContext:
    registry_path: Path
    request_id: str
    inference_window_sha256: str | None=None

    def verify_payload(self,payload):
        request,full,event=_verified(self.registry_path,self.request_id)
        expected=self.inference_window_sha256 or request["dataset_sha256"]
        if digest(payload)!=expected:
            raise ValueError("DATA_REVIEW_PAYLOAD_MISMATCH")
        if self.inference_window_sha256 is not None:
            length=request["config"].get("sequence_length",1)
            rows=payload["sessions"]
            if (len(rows)!=length or not any(
                    payload==dict(full,sessions=full["sessions"][i-length:i])
                    for i in range(length,len(full["sessions"])+1)
                    if full["sessions"][i-1]["date"]==rows[-1]["date"])):
                raise ValueError("DATA_REVIEW_INFERENCE_WINDOW_NOT_APPROVED")
        return request,event

    def validate_panel(self,payload,horizon,sequence_length):
        request,_=self.verify_payload(payload)
        if horizon!=request["config"]["horizon"] or sequence_length!=request["config"].get("sequence_length",1):
            raise ValueError("DATA_REVIEW_MODEL_HORIZON_OR_SEQUENCE_MISMATCH")
        return _panel(payload)

    def validate_kernel(self,payload,options):
        import inspect
        from atlaspm.research.training_engine import _train
        request,_=self.verify_payload(payload)
        defaults={k:v.default for k,v in inspect.signature(_train).parameters.items() if v.default is not inspect.Parameter.empty}
        expected={**defaults,**request["config"],"_reviewed_context":self,"model_artifact_path":str(self.registry_path)}
        if "sequence_length" in request["config"]:
            expected.update(checkpoint_path=_sequence_checkpoint(self.registry_path),epoch_checkpoint=True)
        for key in expected:
            if options[key]!=expected[key]:
                raise ValueError("DATA_REVIEW_UNAPPROVED_KERNEL_OPTION:"+key)
        if self.inference_window_sha256 is not None:
            raise ValueError("DATA_REVIEW_INFERENCE_CONTEXT_CANNOT_TRAIN")

    def validate_identity(self,item,sid):
        if not isinstance(sid,str) or not SID.fullmatch(sid) or item["source"]=="synthetic":
            raise ValueError("REVIEWED_TYPED_SECURITY_REQUIRED")


def train_reviewed(*,registry_path,request_id):
    """Only this path opens the reviewed-real adapter; plain train stays blocked."""
    from atlaspm.research.training_engine import _train
    path=local_path(registry_path)
    request,payload,event=_verified(path,request_id)
    context=ReviewedContext(path,request_id)
    # Preserve exact real identities and source tags through the same labels,
    # purged folds, feature normalization and estimator implementations.
    extra={"checkpoint_path":_sequence_checkpoint(path),"epoch_checkpoint":True} if "sequence_length" in request["config"] else {}
    result=_train(payload,**request["config"],model_artifact_path=str(path),_reviewed_context=context,**extra)
    context.verify_payload(payload)  # revocation/expiry/input mutation during fit fails closed
    result.update(version="reviewed_return_research_v1",data_origin=payload["data_origin"],training_data_authorized=True,
        real_data_training_performed=payload["data_origin"]=="external_data",
        admission_request_id=request_id,admission_event_sha256=event,
        source_authenticity_verified_by_software=False,approved_for_backtest=False,
        validation_required_before_model_promotion=True)
    run_id=register(path,{"admission_request_id":request_id,"admission_event_sha256":event,
                         "training_config":request["config"]},result,
                    _transaction_guard=lambda con: _verified(path,request_id,connection=con))
    return {**result,"research_run_id":run_id}


def predict_reviewed(*,registry_path,request_id,artifact_id,session_date):
    """Replay a reviewed held-out observation with a reviewed numeric artifact.

    Future/unreviewed observations need a new evidence review; this does not
    create a live prediction feed or production model promotion.
    """
    from atlaspm.research.training_artifacts import ModelArtifacts,predict_snapshot
    path=local_path(registry_path)
    request,payload,_=_verified(path,request_id)
    record=ModelArtifacts(path).load(artifact_id)
    if record.get("admission_request_id")!=request_id:
        raise ValueError("DATA_REVIEW_ARTIFACT_ADMISSION_MISMATCH")
    if record["model"] not in request["config"]["models"] or record["dataset_sha256"]!=request["dataset_sha256"]:
        raise ValueError("DATA_REVIEW_ARTIFACT_SCOPE_MISMATCH")
    stops=[i for i,s in enumerate(payload["sessions"],1) if s["date"]==session_date]
    length=request["config"].get("sequence_length",1)
    if len(stops)!=1 or stops[0]<length:
        raise ValueError("DATA_REVIEW_INFERENCE_SESSION_NOT_FOUND")
    window={**payload,"sessions":payload["sessions"][stops[0]-length:stops[0]]}
    context=replace(ReviewedContext(path,request_id),inference_window_sha256=digest(window))
    result=predict_snapshot(record,window,_reviewed_context=context)
    context.verify_payload(window)
    return {**result,"data_origin":payload["data_origin"],"admission_request_id":request_id,
            "inference_scope":"reviewed_dataset_observations_only","trade_authorized":False}


def status(*,registry_path,request_id):
    try:
        request,_,event=_verified(registry_path,request_id)
        return {**FLAGS,"request_id":request_id,"state":"ACTIVE_REVIEWED_TRAINING_ONLY",
                "event_sha256":event,"data_origin":request["data_origin"],"training_data_authorized":True,
                "source_authenticity_verified_by_software":False,"approved_for_backtest":False}
    except ValueError as exc:
        return {**FLAGS,"request_id":request_id,"state":"BLOCKED","reason":str(exc),"training_data_authorized":False}


def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry",default="local_data/research_registry.sqlite3")
    actions=parser.add_subparsers(dest="action",required=True)
    request=actions.add_parser("request")
    request.add_argument("--dataset",required=True,type=Path)
    request.add_argument("--config",required=True,type=Path)
    request.add_argument("--evidence",required=True,type=Path,help="JSON mapping six evidence roles to local_data paths")
    request.add_argument("--requester",required=True)
    template=actions.add_parser("review-template")
    template.add_argument("request_id")
    template.add_argument("--reviewer",required=True)
    template.add_argument("--decision",choices=("APPROVE","REJECT","REVOKE"),required=True)
    template.add_argument("--reason",required=True)
    template.add_argument("--valid-days",type=int,default=7)
    sign=actions.add_parser("sign-review",help="Reviewer-only: sign exact reviewed JSON using configured review key")
    sign.add_argument("--review",required=True,type=Path)
    apply=actions.add_parser("record-review")
    apply.add_argument("--review",required=True,type=Path)
    apply.add_argument("--signature-file",required=True,type=Path)
    for action in ("status","train"):
        cmd=actions.add_parser(action)
        cmd.add_argument("request_id")
    infer=actions.add_parser("predict")
    infer.add_argument("request_id")
    infer.add_argument("--artifact-id",required=True)
    infer.add_argument("--session-date",required=True)
    args=parser.parse_args()
    def read(path):
        return _json(_file(path,MAX_EVIDENCE_BYTES)[0])
    if args.action=="request":
        result=request_admission(registry_path=args.registry,dataset_path=args.dataset,
            config=read(args.config),evidence=read(args.evidence),requester=args.requester)
    elif args.action=="review-template":
        result=review_template(registry_path=args.registry,request_id=args.request_id,reviewer=args.reviewer,
                              decision=args.decision,reason=args.reason,valid_days=args.valid_days)
    elif args.action=="sign-review":
        review=read(args.review)
        # Signing is an explicit operator step. It creates no approval state.
        result={"request_id":review["request_id"],"signature":_signature(review)}
    elif args.action=="record-review":
        result=record_review(registry_path=args.registry,review=read(args.review),
                             signature=read(args.signature_file)["signature"])
    elif args.action=="status":
        result=status(registry_path=args.registry,request_id=args.request_id)
    elif args.action=="train":
        out=train_reviewed(registry_path=args.registry,request_id=args.request_id)
        result={k:v for k,v in out.items() if k!="predictions"}
    else:
        result=predict_reviewed(registry_path=args.registry,request_id=args.request_id,
                               artifact_id=args.artifact_id,session_date=args.session_date)
    print(json.dumps(result,indent=2,allow_nan=False))
    return 2 if result.get("state")=="BLOCKED" else 0


if __name__=="__main__":
    # Keep verified context identity canonical under `python -m` as well.
    from atlaspm.research.reviewed_training import main as canonical_main
    raise SystemExit(canonical_main())
