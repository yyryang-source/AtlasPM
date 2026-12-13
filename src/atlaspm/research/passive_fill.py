"""Bounded, time-separated empirical full-fill diagnostics, never matching.

No order or fill is created by a probability. Complete submitted-order cohorts
include zero fills, partial fills and rejects. Operator attestations and unsigned
hashes do not authenticate historical outcomes or establish independence.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from math import sqrt
from pathlib import Path
import re
from statistics import NormalDist

from atlaspm.data.market_db import private_path
from atlaspm.engine.contracts import finite_number, timestamp
from atlaspm.execution.oms_controls import verify_audit_chain
from atlaspm.execution.order_algorithms import validate_execution_policy
from atlaspm.research.reviewed_training import _file, _json
from atlaspm.research.training_registry import FLAGS, digest

SCHEMA = "atlaspm_passive_fill_v1"
MIN_TRAIN, MIN_VALIDATION = 100, 50
MAX_ROWS = 10000
_PRETRADE = {"submitted_at", "side", "regime", "regime_available_at", "horizon_seconds",
             "quantity", "limit_price", "tick_size", "bid", "ask", "quote_at", "quote_available_at"}
_OUTCOME = {"order_id", "observed_until", "available_at", "filled_quantity", "terminal_status",
            "amended_or_canceled", "source_ref"}


def _exact(value, fields, reason):
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError(reason)
    return value


def _text(value, reason, maximum=160):
    if not isinstance(value, str) or not value.strip() or len(value)>maximum:
        raise ValueError(reason)
    return value


def _integer(value, reason, low=1, high=1000000):
    if type(value) is not int or not low<=value<=high:
        raise ValueError(reason)
    return value


def _scope(value, origin):
    _exact(value,{"security_id","identifier","venue","currency","protocol"},"FILL_SCOPE_FIELDS")
    if (origin not in {"synthetic","operator_reviewed"} or value["currency"]!="USD"
            or value["protocol"]!="unchanged_passive_until_horizon"
            or not isinstance(value["identifier"],str) or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}",value["identifier"])
            or not isinstance(value["venue"],str) or not re.fullmatch(r"[A-Z0-9]{4}",value["venue"])):
        raise ValueError("FILL_SCOPE_IDENTITY_VENUE_OR_PROTOCOL")
    sid=value["security_id"]
    if (not isinstance(sid,str) or (sid!="SYN:"+value["identifier"] if origin=="synthetic"
            else re.fullmatch(r"(?:conid:[1-9][0-9]{0,19}|ISIN:[A-Z]{2}[A-Z0-9]{9}[0-9])",sid) is None)):
        raise ValueError("FILL_ORIGIN_TYPED_IDENTITY_MISMATCH")


def _pretrade(row):
    submitted=timestamp(row["submitted_at"],"submitted_at")
    quote=timestamp(row["quote_at"],"quote_at")
    available=timestamp(row["quote_available_at"],"quote_available_at")
    regime=timestamp(row["regime_available_at"],"regime_available_at")
    if not quote<=available<=submitted or not 0<=(submitted-quote).total_seconds()<=5 or regime>submitted:
        raise ValueError("FILL_PRETRADE_FEATURE_LOOKAHEAD_OR_STALE_QUOTE")
    if row["side"] not in {"BUY","SELL"}:
        raise ValueError("FILL_SIDE")
    _text(row["regime"],"FILL_EXPLICIT_REGIME_REQUIRED",80)
    horizon=_integer(row["horizon_seconds"],"FILL_HORIZON",high=3600)
    quantity=_integer(row["quantity"],"FILL_WHOLE_QUANTITY")
    prices={k:finite_number(row[k],k,minimum=0,maximum=1000000,strict_minimum=True,invalid_message="FILL_INVALID_PRICE:"+k)
            for k in ("bid","ask","limit_price","tick_size")}
    tick=Decimal(str(prices["tick_size"]))
    ticks={k:Decimal(str(v))/tick for k,v in prices.items() if k!="tick_size"}
    if any(abs(v-v.to_integral_value())>Decimal("0.00000001") for v in ticks.values()):
        raise ValueError("FILL_PRICES_MUST_ALIGN_TO_TICK")
    bid,ask,limit=(int(ticks[k].to_integral_value()) for k in ("bid","ask","limit_price"))
    offset=bid-limit if row["side"]=="BUY" else limit-ask
    if not 1<=ask-bid<=100 or not 0<=offset<=100:
        raise ValueError("FILL_REQUIRES_PASSIVE_AT_OR_BEHIND_SAME_SIDE_TOUCH")
    key=(row["side"],row["regime"],horizon,quantity,prices["tick_size"],offset,ask-bid)
    return submitted,submitted+timedelta(seconds=horizon),key


def wilson(successes, count):
    """Two-sided 95% Wilson score interval; no normal/Wald endpoint collapse."""
    _integer(count,"FILL_SAMPLE_COUNT",high=MAX_ROWS)
    _integer(successes,"FILL_SUCCESS_COUNT",low=0,high=count)
    p=successes/count
    z=NormalDist().inv_cdf(.975)
    denominator=1+z*z/count
    center=(p+z*z/(2*count))/denominator
    half=z*sqrt(p*(1-p)/count+z*z/(4*count*count))/denominator
    return [max(0.,center-half),min(1.,center+half)]


def _stats(rows):
    successes=sum(row["filled_quantity"]==row["quantity"] for row in rows)
    count=len(rows)
    return {"submitted_orders":count,"full_fills":successes,"not_fully_filled":count-successes,
            "zero_fills":sum(row["filled_quantity"]==0 for row in rows),
            "partial_fills":sum(0<row["filled_quantity"]<row["quantity"] for row in rows),
            "rejected":sum(row["terminal_status"]=="REJECTED" for row in rows),
            "rate":successes/count if count else None,"wilson_95":wilson(successes,count) if count else None}


def estimate(history, request, *, review=None, history_sha256=None):
    """Fit a fixed cohort frequency and validate it on a later untouched window."""
    _exact(request,{"schema","origin","scope","as_of","training_start_at","training_end_at",
                    "validation_start_at","validation_end_at","query"},"FILL_REQUEST_FIELDS")
    if request["schema"]!=SCHEMA:
        raise ValueError("FILL_REQUEST_SCHEMA")
    _scope(request["scope"],request["origin"])
    query=_exact(request["query"],_PRETRADE,"FILL_QUERY_FIELDS")
    at=timestamp(request["as_of"],"as_of")
    submitted,_,query_key=_pretrade(query)
    train_start,train_end,valid_start,valid_end=(timestamp(request[k],k) for k in
        ("training_start_at","training_end_at","validation_start_at","validation_end_at"))
    if (at>datetime.now(UTC) or submitted!=at or not train_start<train_end<=valid_start<valid_end<at
            or (at-train_start).total_seconds()>730*86400):
        raise ValueError("FILL_TEMPORAL_SPLIT_OR_QUERY_CUTOFF")
    result={"schema":SCHEMA,**FLAGS,"origin":request["origin"],"as_of":at.isoformat(),
            "scope":deepcopy(request["scope"]),"request_sha256":digest(request),
            "query":deepcopy(query),"fill_probability":None,"interval_95":None,
            "target":"full_requested_quantity_filled_by_horizon",
            "trade_authorized":False,"numeric_alpha_eligible":False,
            "source_authenticity_verified":False,"statistical_independence_verified":False,
            "out_of_sample_split_precommitted":False,"matching_effect":"NONE"}
    def missing(reason):
        return {**result,"status":"UNAVAILABLE","reason":reason}
    if history is None:
        return missing("NO_REVIEWED_ORDER_HISTORY")
    if (at-valid_end).total_seconds()>30*86400:
        return missing("VALIDATION_WINDOW_STALE")
    _exact(history,{"schema","origin","scope","scope_known_at","coverage_start_at","coverage_end_at","orders"},"FILL_HISTORY_FIELDS")
    if history["schema"]!=SCHEMA or history["origin"]!=request["origin"] or history["scope"]!=request["scope"]:
        return missing("HISTORY_ORIGIN_OR_SCOPE_MISMATCH")
    covered_start=timestamp(history["coverage_start_at"],"coverage_start_at")
    covered_end=timestamp(history["coverage_end_at"],"coverage_end_at")
    if not timestamp(history["scope_known_at"],"scope_known_at")<=covered_start<=train_start<valid_end<=covered_end<=at:
        return missing("HISTORY_SCOPE_OR_COHORT_COVERAGE_NOT_KNOWN")
    if review is None:
        return missing("EXACT_HISTORY_COMPLETE_COHORT_REVIEW_REQUIRED")
    _exact(review,{"schema","origin","history_sha256","reviewed_at","reviewer","rights_reviewed",
                   "complete_submitted_cohort_reviewed","source_ref"},"FILL_REVIEW_FIELDS")
    if (review["schema"]!=SCHEMA or review["origin"]!=history["origin"]
            or review["history_sha256"]!=history_sha256 or not isinstance(history_sha256,str)
            or not re.fullmatch("[0-9a-f]{64}",history_sha256) or review["rights_reviewed"] is not True
            or review["complete_submitted_cohort_reviewed"] is not True
            or not covered_end<=timestamp(review["reviewed_at"],"reviewed_at")<=at):
        return missing("HISTORY_REVIEW_RIGHTS_HASH_OR_COHORT_MISMATCH")
    _text(review["reviewer"],"FILL_REVIEWER_REQUIRED")
    _text(review["source_ref"],"FILL_REVIEW_SOURCE_REQUIRED",1000)
    rows=history["orders"]
    if not isinstance(rows,list) or not 1<=len(rows)<=MAX_ROWS:
        raise ValueError("FILL_HISTORY_ROW_BUDGET")
    train,validation=[],[]
    ids=set()
    counts={"scope_mismatch":0,"outside_complete_split_windows":0}
    matched_dates=set()
    for row in rows:
        _exact(row,_PRETRADE|_OUTCOME,"FILL_ORDER_FIELDS")
        oid=_text(row["order_id"],"FILL_ORDER_ID_REQUIRED")
        if oid in ids:
            raise ValueError("FILL_DUPLICATE_ORDER_ID")
        ids.add(oid)
        start,end,key=_pretrade(row)
        observed=timestamp(row["observed_until"],"observed_until")
        available=timestamp(row["available_at"],"available_at")
        if not covered_start<=start<end==observed<=available<=covered_end:
            return missing("ORDER_HORIZON_INCOMPLETE_OR_FUTURE_OUTCOME")
        if row["amended_or_canceled"] is not False:
            return missing("CANCELED_OR_AMENDED_COHORT_REQUIRES_SEPARATE_PROTOCOL")
        filled=_integer(row["filled_quantity"],"FILL_OUTCOME_QUANTITY",low=0,high=row["quantity"])
        status=row["terminal_status"]
        if (status not in {"FILLED","EXPIRED","REJECTED"} or (status=="FILLED")!=(filled==row["quantity"])
                or status=="REJECTED" and filled!=0):
            raise ValueError("FILL_TERMINAL_OUTCOME_MISMATCH")
        _text(row["source_ref"],"FILL_ORDER_SOURCE_REQUIRED",1000)
        if key!=query_key:
            counts["scope_mismatch"]+=1
            continue
        # Avoid falsely precise intervals from dense, correlated order bursts.
        # Never select the winner of a cluster: this bounded model refuses it.
        day=start.date().isoformat()
        target=train if train_start<=start and available<=train_end else validation if valid_start<=start and available<=valid_end else None
        if target is None:
            counts["outside_complete_split_windows"]+=1
            continue
        if day in matched_dates:
            return missing("MULTIPLE_MATCHED_ORDERS_PER_UTC_DAY_UNSUPPORTED")
        matched_dates.add(day)
        target.append(row)
    result.update(training=_stats(train),validation=_stats(validation),excluded=counts,
                  history_sha256=history_sha256,review_sha256=digest(review),
                  minimum_training_orders=MIN_TRAIN,minimum_validation_orders=MIN_VALIDATION)
    if len(train)<MIN_TRAIN or len(validation)<MIN_VALIDATION:
        return missing("INSUFFICIENT_MATCHED_COMPLETE_TRAINING_OR_VALIDATION_ORDERS")
    fitted,held=result["training"],result["validation"]
    gap=abs(fitted["rate"]-held["rate"])
    overlap=max(fitted["wilson_95"][0],held["wilson_95"][0])<=min(fitted["wilson_95"][1],held["wilson_95"][1])
    result["calibration"]={"absolute_rate_gap":gap,"maximum_allowed_gap":.15,"wilson_intervals_overlap":overlap,
        "heldout_brier_score":(held["full_fills"]*(1-fitted["rate"])**2+held["not_fully_filled"]*fitted["rate"]**2)/len(validation),
        "validation_used_to_refit":False,"independent_calibration_certified":False}
    if gap>.15+1e-12 or not overlap:
        return missing("LATER_WINDOW_VALIDATION_MISCALIBRATED")
    return {**result,"status":"EMPIRICAL_DIAGNOSTIC_AVAILABLE","reason":None,
            "fill_probability":fitted["rate"],"interval_95":fitted["wilson_95"]}


def attach_to_simulation(simulation, leg, diagnostic):
    """Read-only sidecar join to the actual OMS audit, without a second matcher."""
    if (not isinstance(simulation,dict) or simulation.get("method")!="offline_event_replayed_paper_oms"
            or simulation.get("live_execution_enabled") is not False
            or simulation.get("approved_synthetic_preflight") is not True
            or not verify_audit_chain(simulation.get("audit_events",[]),simulation.get("audit_root_sha256"))):
        raise ValueError("FILL_JOIN_REQUIRES_SELF_CONSISTENT_OFFLINE_OMS_REPORT")
    policy=validate_execution_policy(leg)
    query=diagnostic["query"]
    start,end,_=_pretrade(query)
    if (policy is None or policy["type"]!="LIMIT" or diagnostic["origin"]!="synthetic"
            or diagnostic["scope"]["security_id"]!="SYN:"+leg["identifier"]
            or diagnostic["scope"]["identifier"]!=leg["identifier"]
            or leg["action"]!={"BUY":"BUY_EQUITY","SELL":"SELL_EQUITY"}[query["side"]]
            or leg["shares"]!=query["quantity"] or leg["limit_price"]!=query["limit_price"]
            or timestamp(policy["start_at"],"start_at")!=start or timestamp(policy["end_at"],"end_at")!=end):
        raise ValueError("FILL_JOIN_EXACT_SYNTHETIC_PASSIVE_LIMIT_SCOPE_REQUIRED")
    orders=[o for o in simulation["orders"] if o["leg_id"]==leg["leg_id"]]
    events=[e for e in simulation["audit_events"] if e["leg_id"]==leg["leg_id"]]
    if (len(orders)!=1 or orders[0].get("execution_state",{}).get("policy")!=policy
            or orders[0]["action"]!=leg["action"] or orders[0]["requested_quantity"]!=leg["shares"]
            or orders[0]["execution_state"]["effective_limit"]!=leg["limit_price"]
            or not any(e["type"]=="SUBMIT" and timestamp(e["timestamp"],"submitted_at")==start for e in events)
            or any(e["source_event"]["type"] in {"AMEND_REDUCE","CANCEL_REQUEST","CANCELED"} for e in events)):
        raise ValueError("FILL_JOIN_ORDER_BINDING_OR_PROTOCOL_MISMATCH")
    quotes=[e["source_event"]["quote"] for e in events if e["source_event"]["type"]=="MATCH"]
    if (not quotes or quotes[0]["identifier"]!=leg["identifier"]
            or timestamp(quotes[0]["observed_at"],"quote_at")!=timestamp(query["quote_at"],"quote_at")
            or any(quotes[0][key]!=query[key] for key in ("bid","ask"))):
        raise ValueError("FILL_JOIN_INITIAL_QUOTE_MISMATCH")
    # Existing simulator has no venue/regime fields. Keep this explicitly an
    # operator-associated diagnostic; never claim exchange/queue authentication.
    return {"schema":SCHEMA+"_simulation_join",**FLAGS,"simulation_sha256":digest(simulation),
            "simulation_report":deepcopy(simulation),"passive_fill_diagnostics":[{"leg_id":leg["leg_id"],
                "diagnostic":deepcopy(diagnostic),"venue_regime_association":"operator_supplied_not_verified"}],
            "original_matching_results_unchanged":True,"trade_authorized":False}


def review_files(*, request, history=None, review=None, simulation=None, leg=None):
    """Bounded immutable-byte reads. This function writes no stores or files."""
    sources={}
    values={}
    for name,path,limit in (("request",request,1024**2),("history",history,16*1024**2),
                            ("review",review,1024**2),("simulation",simulation,16*1024**2),("leg",leg,1024**2)):
        if path is None:
            values[name]=None
        else:
            raw,sources[name]=_file(path,limit)
            values[name]=_json(raw)
    diagnostic=estimate(values["history"],values["request"],review=values["review"],
                        history_sha256=sources.get("history",{}).get("sha256"))
    diagnostic["source_files"]=sources
    if (simulation is None)!=(leg is None):
        raise ValueError("FILL_JOIN_REQUIRES_BOTH_SIMULATION_AND_LEG")
    return attach_to_simulation(values["simulation"],values["leg"],diagnostic) if simulation is not None else diagnostic


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("request","history","review","simulation","leg","output"):
        parser.add_argument("--"+name,type=Path,required=name in {"request","output"})
    args=parser.parse_args(argv)
    try:
        candidate=args.output.expanduser().absolute()
        if any(p.is_symlink() for p in (candidate,*candidate.parents)):
            raise ValueError("FILL_OUTPUT_SYMLINK_DENIED")
        output=private_path(candidate)
        if output.exists():
            raise ValueError("FILL_OUTPUT_ALREADY_EXISTS")
        result=review_files(**{k:getattr(args,k) for k in ("request","history","review","simulation","leg")})
        output.parent.mkdir(parents=True,exist_ok=True)
        with output.open("x",encoding="utf-8") as handle:
            json.dump(result,handle,indent=2,allow_nan=False)
            handle.write("\n")
    except (ValueError,TypeError,KeyError,OSError,RecursionError) as exc:
        reason=str(exc) if isinstance(exc,ValueError) and str(exc).startswith("FILL_") else "INVALID_OR_INACCESSIBLE_PASSIVE_FILL_INPUT"
        print(json.dumps({"status":"UNAVAILABLE","reason":reason,**FLAGS}))
        return 2
    print(json.dumps({"status":"LOCAL_PASSIVE_FILL_REVIEW_COMPLETED","output":str(output),**FLAGS}))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
