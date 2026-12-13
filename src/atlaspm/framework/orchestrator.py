"""Local autonomous review control using the existing financial event queue.

No automatic network, model training, order calls or background process.
A bounded foreground worker can be invoked by an operator's local scheduler.
"""
from __future__ import annotations
from datetime import UTC,datetime
from atlaspm.research import event_queue
from atlaspm.research.financial_events import FLAGS,_time
from atlaspm.research.training_registry import digest


def market_phase(as_of):
    """Official-calendar package schedule, including holidays and early closes."""
    import pandas_market_calendars as mcal
    from zoneinfo import ZoneInfo
    now=_time(as_of)
    day=now.astimezone(ZoneInfo("America/New_York")).date()
    schedule=mcal.get_calendar("NYSE").schedule(start_date=day,end_date=day)
    if schedule.empty:
        return "closed"
    opening=schedule.iloc[0]["market_open"].to_pydatetime()
    closing=schedule.iloc[0]["market_close"].to_pydatetime()
    if now<opening:
        return "pre_market"
    if now<closing:
        return "market"
    return "post_market"


def status(*, path=event_queue.PATH):
    items=event_queue._read_state(path)
    control=items.get(event_queue.CONTROL_KEY,{})
    counts={}
    topics={}
    blocked=0
    local_statuses={}
    local_completed={}
    local_decisions={}
    events_without_local_receipts=0
    joint_dossier_count=0
    dossier_category_counts={}
    for key,item in items.items():
        if key!=event_queue.CONTROL_KEY:
            state=item["state"]
            counts[state]=counts.get(state,0)+1
            report=item.get("report") or {}
            for task in report.get("specialist_tasks",[]):
                topic=task["topic"]
                topics[topic]=topics.get(topic,0)+1
            blocked+=len(report.get("blocked_specialist_tasks",[]))
            dossiers=report.get("joint_specialist_dossiers",[])
            joint_dossier_count+=len(dossiers)
            for dossier in dossiers:
                for category,state in dossier["coverage"].items():
                    if state=="descriptive_reviewed":
                        dossier_category_counts[category]=dossier_category_counts.get(category,0)+1
            receipts=report.get("local_specialist_receipts",[])
            if state=="completed" and not receipts:
                events_without_local_receipts+=1
            for receipt in receipts:
                outcome=receipt["status"]
                decision=receipt.get("decision_receipt",{}).get("status","NOT_ROUTED")
                local_decisions[decision]=local_decisions.get(decision,0)+1
                local_statuses[outcome]=local_statuses.get(outcome,0)+1
                if outcome=="LOCAL_REVIEW_COMPLETED":
                    route=receipt["route"]
                    local_completed[route]=local_completed.get(route,0)+1
    local_blocked=sum(n for outcome,n in local_statuses.items() if outcome.startswith("BLOCKED"))
    return {**FLAGS,"control":control,"queue_counts":counts,
            "research_topic_counts":topics,"research_topic_counts_scope":"event_metadata_only",
            "blocked_research_tasks":blocked+local_blocked,
            "blocked_metadata_tasks":blocked,"blocked_local_specialist_tasks":local_blocked,
            "local_specialist_status_counts":local_statuses,
            "local_specialist_completed_by_route":local_completed,
            "local_specialist_decision_status_counts":local_decisions,
            "completed_events_without_local_receipts":events_without_local_receipts,
            "joint_specialist_dossier_count":joint_dossier_count,
            "joint_dossier_descriptive_category_counts":dossier_category_counts,
            "joint_dossier_scope":"stored_event_reviews_not_current_certified_coverage",
            "professional_research_coverage_verified":False,
            "network_tasks_enabled":False,"formal_training_enabled":False,
            "broker_tasks_enabled":False,"max_concurrency":1}


def set_control(action, *, path=event_queue.PATH):
    """Explicit local operator action; resume never grants broker permissions."""
    if action not in {"stop","takeover","resume"}:
        raise ValueError("INVALID_SYSTEM_CONTROL")
    def change(items):
        old=items.get(event_queue.CONTROL_KEY,{})
        items[event_queue.CONTROL_KEY]={**old,"stopped":action=="stop",
            "manual_takeover":action=="takeover","operator_action":action,
            "changed_at":datetime.now(UTC).isoformat()}
        return {**FLAGS,"control":items[event_queue.CONTROL_KEY]}
    return event_queue._transaction(path,change)


def tick(*, as_of, holdings=(),limit=20,path=event_queue.PATH,local_bindings=None):
    cutoff=_time(as_of)
    if cutoff>datetime.now(UTC):
        raise ValueError("FUTURE_SYSTEM_TICK")
    phase=market_phase(as_of)
    # One distinct tick per minute. Same tick cannot duplicate local reviews.
    minute=cutoff.replace(second=0,microsecond=0)
    schedule={"phase":phase,"tick_id":digest([minute.isoformat(),phase])}
    result=event_queue.drain(as_of=as_of,holdings=holdings,limit=limit,path=path,schedule=schedule,local_bindings=local_bindings)
    return {**FLAGS,"phase":phase,"tick":schedule["tick_id"],"review":result,
            "scheduled_tasks":{"financial_event_review":result["status"],
                "market_data":"DISABLED_REAL_CONNECTION_UNVERIFIED",
                "external_ai":"DISABLED_OPERATOR_TASK_REQUIRED",
                "investment_execution":"DISABLED","formal_training":"DISABLED"},
            "broker_side_effects":False}


def validate_market_plan(plan):
    """Explicit reviewed candidate universe; no inferred ETF/stock subtype."""
    import re
    from math import isfinite
    if not isinstance(plan, dict) or set(plan) != {
        "assets", "available_lines", "selection", "move_threshold", "enqueue_events"
    }:
        raise ValueError("MARKET_PLAN_SCHEMA")
    assets = plan["assets"]
    if (not isinstance(assets, dict) or not 1 <= len(assets) <= 8
            or any(not isinstance(s, str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", s)
                   or kind not in {"stock", "etf"} for s, kind in assets.items())):
        raise ValueError("MARKET_PLAN_REVIEWED_UNIVERSE_REQUIRED")
    lines, threshold = plan["available_lines"], plan["move_threshold"]
    if (type(lines) is not int or not 1 <= lines <= 5
            or plan["selection"] not in {"reviewed_rotation", "local_daily_rank"}
            or type(threshold) not in {int, float} or not isfinite(threshold)
            or not .005 <= threshold <= .25 or type(plan["enqueue_events"]) is not bool):
        raise ValueError("MARKET_PLAN_POLICY")
    return {**plan, "assets": dict(assets)}


def market_research_cycle(plan, *, state, path=event_queue.PATH, portfolio_review=False,
                          runtime_review=False):
    """One explicit network-enabled Paper research cycle, outside offline tick.

    State is bounded process-local metadata only. The existing probe owns
    verified TLS, pacing, SSO, reservation locking and release. No orders.
    """
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from atlaspm.data.provider_policy import local_rights
    from atlaspm.execution.ibkr_market_data import run_symbol_probe
    from atlaspm.research.intelligence import local_specialist_tasks

    plan = validate_market_plan(plan)
    if type(runtime_review) is not bool or (runtime_review and not portfolio_review):
        raise ValueError("INVALID_RUNTIME_REVIEW_FLAG")
    if type(portfolio_review) is not bool:
        raise ValueError("INVALID_PORTFOLIO_REVIEW_FLAG")
    local_rights("ibkr", retention=plan["enqueue_events"])
    control = event_queue._read_state(path).get(event_queue.CONTROL_KEY, {})
    if control.get("stopped") or control.get("manual_takeover"):
        return {**FLAGS, "status": "PAUSED", "market_network_calls_started": False}
    now = datetime.now(UTC)
    phase = market_phase(now.isoformat())
    if phase != "market":
        return {**FLAGS, "status": "MARKET_CLOSED", "phase": phase,
                "market_network_calls_started": False}
    assets = plan["assets"]
    if plan["selection"] == "local_daily_rank":
        day = now.astimezone(ZoneInfo("America/New_York")).date()
        rank_key = digest([day.isoformat(), sorted(assets)])
        if state.get("rank_key") != rank_key:
            # Use prior-day exploratory daily observations, never today's
            # partial daily close. Existing reader owns all data checks.
            end = day - timedelta(days=1)
            start = end - timedelta(days=365)
            ranked = local_specialist_tasks([{"route": "technical_local", "params": {
                "start": start.isoformat(), "end": end.isoformat(),
                "symbols": sorted(assets)}}], as_of=now.isoformat())["tasks"][0]
            if ranked["status"] != "LOCAL_REVIEW_COMPLETED":
                return {**FLAGS, "status": "BLOCKED_LOCAL_RANKING",
                        "market_network_calls_started": False}
            names = [row["symbol"] for row in ranked["report"]["technical_screen"]["ranked"]]
            if not names or len(set(names)) != len(names) or any(s not in assets for s in names):
                raise ValueError("MARKET_RANK_SCOPE")
            state.update(rank_key=rank_key, ranked=names, cursor=0)
        ordered = state["ranked"]
    else:
        ordered = sorted(assets)
    count = min(plan["available_lines"], len(ordered))
    cursor = state.get("cursor", 0) % len(ordered)
    chosen = [ordered[(cursor+i) % len(ordered)] for i in range(count)]
    # Recheck operator control after optional local ranking and before I/O.
    control = event_queue._read_state(path).get(event_queue.CONTROL_KEY, {})
    if control.get("stopped") or control.get("manual_takeover"):
        return {**FLAGS, "status": "PAUSED", "market_network_calls_started": False}
    seen = state.setdefault("seen", {})
    probe = run_symbol_probe(chosen, available_lines=plan["available_lines"],
                             dedicated_session=True, polls=2, include_history=True,
                             research_assets={s: assets[s] for s in chosen},
                             research_seen=seen, event_threshold=plan["move_threshold"],
                             **({"portfolio_review":True} if portfolio_review else {}),
                             **({"runtime_review":True} if runtime_review else {}))
    # The probe does not persist restricted market data. Event retention is a
    # separately opted-in path through the existing bounded queue.
    candidates = probe.pop("research_event_candidates", [])
    control = event_queue._read_state(path).get(event_queue.CONTROL_KEY, {})
    if control.get("stopped") or control.get("manual_takeover"):
        return {**FLAGS, "status": "PAUSED_AFTER_PROBE", "market_network_calls_started": True,
                "release_confirmed": probe["release_confirmed"]}
    added = 0
    review = None
    if plan["enqueue_events"] and candidates:
        from atlaspm.research.financial_events import normalize
        events = [normalize(item["event"], received_at=item["received_at"]) for item in candidates]
        added = event_queue.enqueue(events, path=path)["added"]
    if plan["enqueue_events"]:
        review = tick(as_of=datetime.now(UTC).isoformat(), limit=20, path=path)["review"]
    state["cursor"] = (cursor+count) % len(ordered)
    return {**FLAGS, "status": "MARKET_RESEARCH_CYCLE_COMPLETED",
            "market_network_calls_started": True, "selection": plan["selection"],
            "universe_count": len(assets), "eligible_universe_count": len(ordered),
            "selected_symbols": chosen, "probe": probe,
            "event_candidate_count": len(candidates), "events_added": added,
            "event_review": review, "event_retention_enabled": plan["enqueue_events"],
            "trade_authorized": False, "portfolio_mark_eligible": False}


def _runtime_paused(path):
    control = event_queue._read_state(path).get(event_queue.CONTROL_KEY,{})
    return bool(control.get("stopped") or control.get("manual_takeover"))


def paper_runtime_cycle(plan, *, state, path=event_queue.PATH):
    """Bounded foreground monitoring, not an order or training scheduler.

    During regular trading hours reuse the same market probe and authenticated
    account context. Outside hours use account-only checks, no quote requests.
    Known risk blocks remain observable; structural failures stop the worker.
    """
    from atlaspm.execution.ibkr_whatif import profile_preview_check
    plan = validate_market_plan(plan)
    if _runtime_paused(path):
        return {**FLAGS,"status":"PAUSED","trade_authorized":False}
    phase = market_phase(datetime.now(UTC).isoformat())
    if phase=="market":
        result = market_research_cycle(plan,state=state,path=path,portfolio_review=True,runtime_review=True)
        if result["status"]!="MARKET_RESEARCH_CYCLE_COMPLETED":
            return result
        probe = result["probe"]
        runtime = probe.get("runtime_review",{})
        portfolio_ok = probe.get("portfolio_review",{}).get("status")=="PAPER_PORTFOLIO_REVIEW_COMPLETED"
        mode = "MARKET_AND_ACCOUNT"
    else:
        if _runtime_paused(path):
            return {**FLAGS,"status":"PAUSED","trade_authorized":False}
        runtime = profile_preview_check(runtime_review=True)
        result = None
        portfolio_ok = True
        mode = "ACCOUNT_ONLY"
    if _runtime_paused(path):
        return {**FLAGS,"status":"PAUSED_AFTER_REVIEW","trade_authorized":False}
    ok = (portfolio_ok
          and runtime.get("status") in {"PAPER_RUNTIME_SNAPSHOT_REVIEWED","PAPER_PREFLIGHT_CHECK_COMPLETED"}
          and runtime.get("position_monitor",{}).get("status")=="PAPER_POSITION_MONITOR_COMPLETED"
          and runtime.get("recovery_review",{}).get("status")=="PAPER_RECOVERY_REVIEW_COMPLETED")
    return {**FLAGS,"status":"PAPER_RUNTIME_CYCLE_COMPLETED" if ok else "PAPER_RUNTIME_CYCLE_BLOCKED",
            "phase":phase,"mode":mode,"runtime_review":runtime,
            **({"market_research":result} if result is not None else {}),
            "trade_authorized":False,"training_started":False,
            "automatic_broker_orders_enabled":False}


def _runtime_interval(seconds, *, path=event_queue.PATH):
    """Check local operator control during sleep, not only at the next tick."""
    import time
    deadline = time.monotonic()+seconds
    while True:
        if _runtime_paused(path):
            return False
        left = deadline-time.monotonic()
        if left<=0:
            return True
        time.sleep(min(1.,left))


def learning_review(streams, *, as_of_date, window_dates=30, minimum_dates=10):
    """Local evaluation only: existing chronological ensemble and monitor.

    No training job is started and no registry champion is modified.
    Outcome labels at/after the cutoff are masked before model evaluation.
    """
    from datetime import date
    from atlaspm.research.signal_fusion import historical_diagnostics,matured_correlations
    from atlaspm.research.training_autonomy import review_schedule
    cutoff=date.fromisoformat(as_of_date)
    if (not isinstance(streams,dict) or not 2<=len(streams)<=8 or
        any(not isinstance(rows,list) or len(rows)>10000 for rows in streams.values())):
        raise ValueError("BOUNDED_LEARNING_REVIEW_REQUIRED")
    clean={}
    for name,rows in streams.items():
        clean[name]=[{**r,"actual":r["actual"] if date.fromisoformat(r["label_end_date"])<cutoff else None}
                     for r in rows if date.fromisoformat(r["date"])<=cutoff]
    result=historical_diagnostics(clean,window_dates=window_dates,minimum_dates=minimum_dates)
    correlations=matured_correlations(clean,as_of_date=as_of_date,minimum_dates=minimum_dates)
    return {**FLAGS,"as_of_date":as_of_date,"diagnostics":result,"correlations":correlations,
            "retrain_task":"INDEPENDENT_SYNTHETIC_RESEARCH_REVIEW_REQUIRED",
            "retrain_review_requests":review_schedule(result["monitor"],holdout_start=min(r["date"] for rows in clean.values() for r in rows)),
            "training_started":False,"model_promoted":False}


def offline_release(*, checkpoint="local_data/runs/offline_rc.continuous.json"):
    """One reproducible, credential-free integration acceptance entry.

    Built-in synthetic fixture only. Isolated fixture event queue (same
    implementation), existing persistent simulation checkpoint. No real
    data/model inference or real execution. A pause blocks new work between
    stages, but cannot interrupt an in-progress atomic local calculation.
    """
    import tempfile
    from pathlib import Path
    from time import perf_counter,process_time
    from atlaspm.data.market_db import private_path
    from atlaspm.framework.continuous_simulation import continuous,synthetic_fixture
    from atlaspm.framework.autonomous_cycle import run_fixture,multiasset_fixture,settlement_fixture
    from atlaspm.monitoring.api_management import inventory
    from atlaspm.research.intelligence import model_inventory,offline_model_responses,offline_joint_research
    from atlaspm.execution.oms_controls import verify_audit_chain

    start,cpu=perf_counter(),process_time()
    checks={}
    def paused():
        control=status()["control"]
        return control.get("stopped") or control.get("manual_takeover")
    def result(state,**details):
        return {**FLAGS,"status":state,"mode":"synthetic_offline_acceptance",
                "checks":checks,"network_calls":0,"broker_side_effects":False,
                "wall_seconds":perf_counter()-start,"cpu_seconds":process_time()-cpu,
                "production_performance_verified":False,**details}
    if paused():
        return result("PAUSED")
    providers=inventory()
    models=model_inventory()
    checks["credential_free_inventory"]=all(row["connection_verified"] is False for row in providers)
    data=synthetic_fixture()
    weights={"m1":2,"m2":1}
    root=private_path(Path("local_data/runs"))
    root.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="offline-fixture-",dir=root) as temp:
        queue_path=Path(temp)/"events.json"
        count=0
        for session in data["sessions"]:
            if paused():
                return result("PAUSED")
            events=session["events"]
            added=event_queue.enqueue(events,path=queue_path)
            count+=added["added"]
            checks["event_dedup"]=event_queue.enqueue(events,path=queue_path)["added"]==0 and checks.get("event_dedup",True)
            out=tick(as_of=session["close_at"],limit=100,path=queue_path)
            checks["event_review"]=out["review"]["completed"]==len(events) and checks.get("event_review",True)
            checks["tick_idempotent"]=tick(as_of=session["close_at"],path=queue_path)["review"]["status"]=="DUPLICATE_TICK" and checks.get("tick_idempotent",True)
        checks["event_count"]=count>0
        checks["calendar"]=market_phase(data["sessions"][0]["close_at"])=="post_market"
    if paused():
        return result("PAUSED")
    model_report=offline_model_responses()
    checks["three_model_schema_fixtures"]=len(model_report["models"])==3 and all(
        m["findings"]>0 and m["actual_provider_call"] is False for m in model_report["models"])
    from atlaspm.research.financial_events import KINDS,normalize
    first=data["sessions"][0]
    stamp=first["close_at"]
    events=[e for e in first["events"] if "SYN:AAA" in e["subjects"]]
    for kind in KINDS:
        events.append(normalize({"provider":"synthetic","source_id":"SYN:joint:"+kind,"kind":kind,
            "subjects":["SYN:AAA"],"published_at":stamp,"first_available_at":stamp,"effective_at":None,
            "evidence_sha256":digest(["joint",kind]),"delivery":"file","expiry_seconds":3600},received_at=stamp))
    joint=offline_joint_research(events,[r for r in first["research"] if r["security_id"]=="SYN:AAA"],
                                 as_of=stamp,security_id="SYN:AAA",weights=weights)
    checks["joint_all_topics"]=joint["complete_topic_coverage"] and all(v=="available" for v in joint["coverage"].values())
    checks["joint_fixture_routing"]=len(joint["model_reports"])==3 and all(
        not r["actual_provider_call"] for r in joint["model_reports"])
    checks["joint_decision"]=joint["decision"]["candidates"][0]["action"]=="BUY" and not joint["trade_authorized"]
    # First run validates full prefix, second run proves identical restart.
    sim=continuous(data,weights=weights,checkpoint=checkpoint)
    repeated=continuous(data,weights=weights,checkpoint=checkpoint)
    checks["restart_identical"]=repeated["checkpoint_reused"] and sim["result_sha256"]==repeated["result_sha256"]
    replay=sim["simulation"]
    checks["continuous_flat_settled"]=sim["flat_and_settled"]
    checks["continuous_orders_audited"]=bool(replay["orders"]) and all(
        verify_audit_chain(order["events"],order["audit_root_sha256"]) for order in replay["orders"])
    checks["risk_exit"]=replay["risk_halt_latched"] and any(
        e["kind"]=="POSITION_STOP" for e in replay["position_lifecycle_audit"])
    checks["continuous_attribution"]=abs(replay["curve"][-1]["equity"]-data["initial_cash"]-
        sum(row["overnight_pnl"]+row["intraday_pnl"]-row["trade_cost"] for row in replay["curve"]))<.01
    if paused():
        return result("PAUSED")
    from atlaspm.testing_fixtures import load as load_fixture, cash_entry
    from atlaspm.framework.trained_cycle import run_trained_fixture
    single=run_fixture(load_fixture())
    checks["existing_oms_flat"]=single["decision"]=="SYNTHETIC_EVENT_TO_FLAT_COMPLETE"
    checks["existing_oms_attribution"]=single.get("attribution",{}).get("reconciled") is True
    with tempfile.TemporaryDirectory(prefix="offline-oms-",dir=root) as temp:
        # Isolate the exercise from the operator's persistent model registry.
        empty=cash_entry()
        trained=run_trained_fixture(empty,registry_path=Path(temp)/"cash-entry.sqlite3")
        passed=trained["decision"]=="SYNTHETIC_TRAINED_EVENT_TO_FEEDBACK_COMPLETE"
        checks["trained_cash_entry"]=passed
        if not passed:
            return result("OFFLINE_FIXTURE_FAIL",trained_cycle_decision=trained["decision"])
        cycle=trained["cycle"]
        portfolio=cycle["entry"]["portfolio"]
        entry_oms=portfolio["paper_oms"]
        fills=list(entry_oms["fill_records"].values())
        exit_oms=cycle["exit_oms"]
        final=exit_oms["account_replay"]
        expected={item["security_id"]:item["evidence_sha256"] for item in empty["new_positions"].values()}
        checks["cash_entry_fill_evidence"]=(
            not portfolio["institutional_ledger"]["accounts"][0]["positions"]
            and {f.get("security_id"):f.get("entry_evidence_sha256") for f in fills}==expected
            and all(f["action"]=="BUY_EQUITY" and f["quantity"]>0 for f in fills)
            and all(portfolio["reconciliation_checks"].values()))
        proposed=[r for r in entry_oms["execution_quote_risk_checks"] if r["phase"]=="PROPOSED_CHILD"]
        checks["cash_entry_child_limits"]=len(proposed)==len(fills) and all(
            not r["breaches"] and not r["entry_portfolio_risk"]["breaches"] for r in proposed)
        checks["trained_exit_reconciled"]=(not final["positions"] and final["unsettled_receivable"]==0
            and final["unsettled_payable"]==0 and cycle["attribution"]["reconciled"]
            and all(verify_audit_chain(o["audit_events"],o["audit_root_sha256"]) for o in (entry_oms,exit_oms)))
        learning_report=trained["learning"]
        checks["trained_matured_feedback"]=(
            {e["security_id"] for e in learning_report["prediction_errors"]}==set(expected)
            and abs(learning_report["matured_portfolio_feedback"]["ending_equity"]-final["opening_net_liquidation"])<.01
            and not learning_report["automatic_retraining"] and not learning_report["model_promoted"]
            and not trained["broker_side_effects"])
        if paused():
            return result("PAUSED")
        journal_path=Path(temp)/"mixed.oms-fixture.json"
        partial=multiasset_fixture(checkpoint=journal_path,event_count=3)
        mixed=multiasset_fixture(checkpoint=journal_path)
        again=multiasset_fixture(checkpoint=journal_path)
        checks["multiasset_partial_recovery"]=any(
            0<order["filled_quantity"]<order["requested_quantity"] for order in partial["report"]["orders"])
        checks["multiasset_checkpoint_identical"]=again["checkpoint_reused"] and again["result_sha256"]==mixed["result_sha256"]
        mixed_report=mixed["report"]
        checks["multiasset_reconciled"]=mixed_report["decision"]=="PAPER_REPLAY_COMPLETED" and abs(
            mixed_report["account_replay"]["net_liquidation_reconciliation_gap"])<.01 and all(
            order["status"]=="FILLED" for order in mixed_report["orders"])
        checks["multiasset_risk_audit"]=verify_audit_chain(mixed_report["audit_events"],mixed_report["audit_root_sha256"])
        for scenario in ("cancel","unknown"):
            path=Path(temp)/(scenario+".oms-fixture.json")
            pending=multiasset_fixture(checkpoint=path,event_count=4,scenario=scenario)
            final=multiasset_fixture(checkpoint=path,scenario=scenario)
            order=final["report"]["orders"][0]
            checks["cancel_recovery_"+scenario]=(pending["report"]["orders"][0]["status"]=="CANCEL_REQUESTED" and
                order["status"]==("CANCELED" if scenario=="cancel" else "UNKNOWN") and order["filled_quantity"]==4 and
                abs(final["report"]["account_replay"]["net_liquidation_reconciliation_gap"])<.01 and
                (scenario!="unknown" or final["report"]["decision"]=="HALT_RECONCILIATION"))

    if paused():
        return result("PAUSED")
    settlement=settlement_fixture()
    checks.update(settlement["checks"])
    if paused():
        return result("PAUSED")
    # Link fixed prediction observations to actual synthetic next-close
    # outcomes only after their label dates. Baseline uses past returns.
    streams={m:[] for m in ("historical_mean","m1","m2")}
    sessions=data["sessions"]
    for idx,session in enumerate(sessions[:-1]):
        after=sessions[idx+1]
        by_symbol={}
        for row in session["research"]:
            by_symbol.setdefault(row["security_id"],{})[row["model_version"]]=row["expected_return"]
        for sid,values in sorted(by_symbol.items()):
            if set(values)!={"m1","m2"}:
                continue
            sym=sid[4:]
            past=[sessions[j]["close"][sym]/sessions[j-1]["close"][sym]-1 for j in range(1,idx+1)]
            values["historical_mean"]=sum(past)/len(past) if past else 0.
            base={"date":session["date"],"security_id":sid,"label_end_date":after["date"],
                  "actual":after["close"][sym]/session["close"][sym]-1}
            for model,prediction in values.items():
                streams[model].append({**base,"prediction":prediction})
    learning=learning_review(streams,as_of_date=sessions[-1]["date"],window_dates=3,minimum_dates=2)
    checks["learning_no_promotion"]=learning["model_promoted"] is False and learning["training_started"] is False
    checks["learning_outcome_links"]=all(streams.values())
    return result("OFFLINE_FIXTURE_PASS" if all(checks.values()) else "OFFLINE_FIXTURE_FAIL",
                  providers=providers,model_inventory=models,model_fixture=model_report,
                  synthetic_simulation={"sessions":sim["sessions"],"orders":len(replay["orders"]),
                      "flat_and_settled":sim["flat_and_settled"],"ending_equity":replay["curve"][-1]["equity"],
                      "total_cost":replay["total_cost"],"result_sha256":sim["result_sha256"]},
                  single_cycle_decision=single["decision"],learning=learning,settlement_fixture=settlement,
                  trained_cash_cycle={"decision":trained["decision"],"opening_positions":0,"entry_fills":len(fills),
                      "exit_orders":len(exit_oms["orders"]),"prediction_errors":len(learning_report["prediction_errors"]),
                      "model_artifacts":[m["artifact_id"] for m in trained["models"]],
                      "ephemeral_registry":True,"synthetic_fixture":True,"model_promoted":False},
                  joint_fixture={"coverage":joint["coverage"],"model_reports":joint["model_reports"],"model_outputs_are_fixtures":True},
                  work_counts={"queued_event_revisions":count,"joint_event_revisions":len(events),
                               "replay_sessions":sim["sessions"],"mixed_journal_events":mixed["events"]},
                  mixed_asset_fixture={"decision":mixed_report["decision"],"orders":len(mixed_report["orders"]),
                                       "result_sha256":mixed["result_sha256"],"broker_verified":False},
                  historical_data_certified=False,real_api_connected=False,
                  release_candidate_approved=False)


def main():
    import argparse,json,time
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("status","run","stop","takeover","resume","offline","research","model-review","multiasset-optimize","model-review-request","model-review-decision","model-review-status","market-research","paper-runtime"))
    parser.add_argument("--cycles",type=int,default=1)
    parser.add_argument("--interval",type=int,default=60)
    parser.add_argument("--checkpoint",default="local_data/runs/offline_rc.continuous.json")
    parser.add_argument("--file",help="Local research task JSON under local_data")
    parser.add_argument("--portfolio-review",action="store_true",
                        help="market-research: read-only actual account/decision integration")
    parser.add_argument("--dedicated-session",action="store_true",
                        help="Confirm exclusive local session ownership for paper-runtime")
    args=parser.parse_args()
    if not 1<=args.cycles<=100 or not 1<=args.interval<=300:
        parser.error("Invalid worker bounds")
    if args.portfolio_review and args.action!="market-research":
        parser.error("--portfolio-review requires market-research")
    if args.dedicated_session and args.action!="paper-runtime":
        parser.error("--dedicated-session is scoped to paper-runtime")
    if args.action=="paper-runtime":
        from pathlib import Path
        from atlaspm.data.market_db import private_path
        from atlaspm.execution.ibkr_whatif import ProfileCheckError
        from atlaspm.execution.ibkr_gateway import GatewayHTTPError
        if not args.file or not args.dedicated_session or args.interval<65 or args.cycles>20:
            parser.error("paper-runtime requires --file, --dedicated-session, 1..20 cycles, 65..300 second interval")
        with private_path(Path(args.file),exists=True).open("rb") as handle:
            raw=handle.read(16385)
        if len(raw)>16384:
            raise ValueError("MARKET_PLAN_FILE_LIMIT")
        plan=validate_market_plan(json.loads(raw))
        state={}
        try:
            for i in range(args.cycles):
                result=paper_runtime_cycle(plan,state=state)
                print(json.dumps({"cycle":i+1,**result},allow_nan=False),flush=True)
                if result["status"]!="PAPER_RUNTIME_CYCLE_COMPLETED":
                    return 0 if result["status"].startswith("PAUSED") else 1
                if i+1<args.cycles and not _runtime_interval(args.interval):
                    print(json.dumps({**FLAGS,"status":"PAUSED"}),flush=True)
                    return 0
        except KeyboardInterrupt:
            print(json.dumps({**FLAGS,"status":"STOPPED_BY_OPERATOR"}),flush=True)
        except (OSError,ValueError,TypeError,KeyError,OverflowError) as exc:
            reason=(f"HTTP_{exc.status}" if isinstance(exc,GatewayHTTPError) else
                    exc.reason if isinstance(exc,ProfileCheckError) else type(exc).__name__)
            print(json.dumps({**FLAGS,"status":"PAPER_RUNTIME_BLOCKED","reason":reason,
                              **({"stage":exc.stage} if isinstance(exc,ProfileCheckError) else {})}),flush=True)
            return 1
        return 0
    if args.action=="market-research":
        from pathlib import Path
        from atlaspm.data.market_db import private_path
        from atlaspm.data.provider_policy import local_rights
        if not args.file or args.interval < 65 or args.cycles > 20:
            parser.error("market-research requires --file, 1..20 cycles, 65..300 second interval")
        with private_path(Path(args.file), exists=True).open("rb") as handle:
            raw = handle.read(16385)
        if len(raw) > 16384:
            raise ValueError("MARKET_PLAN_FILE_LIMIT")
        plan = validate_market_plan(json.loads(raw))
        local_rights("ibkr", retention=plan["enqueue_events"])
        state = {}
        try:
            for i in range(args.cycles):
                result = market_research_cycle(plan, state=state, portfolio_review=args.portfolio_review)
                print(json.dumps({"cycle": i+1, **result}, allow_nan=False), flush=True)
                if result["status"] != "MARKET_RESEARCH_CYCLE_COMPLETED":
                    return 1 if result["status"].startswith("BLOCKED") else 0
                if i+1 < args.cycles:
                    time.sleep(args.interval)
        except KeyboardInterrupt:
            print(json.dumps({**FLAGS, "status": "STOPPED_BY_OPERATOR"}), flush=True)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            from atlaspm.execution.ibkr_gateway import GatewayHTTPError
            reason = f"HTTP_{exc.status} at {exc.endpoint}" if isinstance(exc, GatewayHTTPError) else type(exc).__name__
            print(json.dumps({**FLAGS, "status": "MARKET_RESEARCH_BLOCKED", "reason": reason}), flush=True)
            return 1
        return 0
    if args.action=="multiasset-optimize":
        from pathlib import Path
        from atlaspm.data.market_db import private_path
        from atlaspm.engine.allocation import optimize_multiasset
        if not args.file:
            parser.error("multiasset-optimize requires --file")
        with private_path(Path(args.file),exists=True).open("rb") as handle:
            raw=handle.read(2*1024*1024+1)
        if len(raw)>2*1024*1024:
            raise ValueError("MULTIASSET_INPUT_LIMIT")
        data=json.loads(raw)
        if set(data)!={"ledger","context","market","limits"}:
            raise ValueError("MULTIASSET_OPTIMIZATION_CONTRACT")
        out=optimize_multiasset(**data)
        print(json.dumps(out,indent=2,allow_nan=False))
        return 0 if out["status"]=="NO_CHANGE" else 1
    if args.action in {"model-review-request","model-review-decision","model-review-status"}:
        from pathlib import Path
        from atlaspm.data.market_db import private_path
        from atlaspm.research.alpha_lifecycle import request_review,decide_review,review_status
        if not args.file:
            parser.error("model governance requires --file")
        with private_path(Path(args.file),exists=True).open("rb") as handle:
            raw=handle.read(65537)
        if len(raw)>65536:
            raise ValueError("MODEL_REVIEW_FILE_LIMIT")
        data=json.loads(raw)
        action={"model-review-request":request_review,"model-review-decision":decide_review,
                "model-review-status":review_status}[args.action]
        print(json.dumps(action(**data),indent=2,allow_nan=False))
        return 0
    if args.action=="model-review":
        from pathlib import Path
        from atlaspm.data.market_db import private_path
        from atlaspm.research.alpha_lifecycle import compare_versions
        if not args.file:
            parser.error("model-review requires --file")
        path=private_path(Path(args.file),exists=True)
        with path.open("rb") as handle:
            raw=handle.read(65537)
        if len(raw)>65536:
            raise ValueError("MODEL_REVIEW_FILE_LIMIT")
        data=json.loads(raw)
        if set(data)!={"path","champion","challenger"}:
            raise ValueError("MODEL_REVIEW_CONTRACT")
        print(json.dumps(compare_versions(**data),indent=2,allow_nan=False))
        return 0
    if args.action=="research":
        from pathlib import Path
        from atlaspm.data.market_db import private_path
        from atlaspm.research.intelligence import local_specialist_tasks
        if not args.file:
            parser.error("research requires --file")
        control=status()["control"]
        if control.get("stopped") or control.get("manual_takeover"):
            print(json.dumps({**FLAGS,"status":"PAUSED"}))
            return 1
        path=private_path(Path(args.file),exists=True)
        with path.open("rb") as handle:
            raw=handle.read(2*1024*1024+1)
        if len(raw)>2*1024*1024:
            raise ValueError("LOCAL_RESEARCH_FILE_LIMIT")
        data=json.loads(raw)
        out=local_specialist_tasks(data["tasks"],as_of=data["as_of"])
        out["tasks"]=[{k:v for k,v in row.items() if k!="report"} for row in out["tasks"]]
        blocked=sum(row["status"]!="LOCAL_REVIEW_COMPLETED" for row in out["tasks"])
        out["status"]="LOCAL_RESEARCH_BLOCKED" if blocked else "LOCAL_RESEARCH_REVIEWED"
        out["blocked_tasks"]=blocked
        print(json.dumps(out,indent=2,allow_nan=False))
        return 1 if blocked else 0
    if args.action=="offline":
        out=offline_release(checkpoint=args.checkpoint)
        print(json.dumps(out,indent=2,allow_nan=False))
        return 0 if out["status"]=="OFFLINE_FIXTURE_PASS" else 1
    if args.action=="status":
        print(json.dumps(status(),indent=2))
    elif args.action!="run":
        print(json.dumps(set_control(args.action),indent=2))
    else:
        bindings=[]
        if args.file:
            from pathlib import Path
            from atlaspm.data.market_db import private_path
            from atlaspm.research.intelligence import validate_local_bindings
            with private_path(Path(args.file),exists=True).open("rb") as handle:
                raw=handle.read(65537)
            if len(raw)>65536:
                raise ValueError("LOCAL_BINDINGS_FILE_LIMIT")
            bindings=validate_local_bindings(json.loads(raw))
        for i in range(args.cycles):
            result=tick(as_of=datetime.now(UTC).isoformat(),local_bindings=bindings)
            print(json.dumps(result))
            if result["review"]["status"]=="PAUSED":
                break
            if i+1<args.cycles:
                time.sleep(args.interval)


if __name__=="__main__":
    raise SystemExit(main())
