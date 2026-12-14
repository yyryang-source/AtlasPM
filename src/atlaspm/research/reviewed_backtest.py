"""Independently reviewed, bounded cash-equity historical replay.

A backtest permit is separate from training and execution permissions. Reviews
share the existing research registry but use their own schema and trust root.
No external data is authenticated automatically; fills remain a simulation.
"""
from __future__ import annotations

from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
import hashlib
from importlib.metadata import version
from pathlib import Path
import platform

from atlaspm.engine.contracts import Candidate, finite, timestamp
from atlaspm.engine.replay_events import event_role, validate_events
from atlaspm.research import reviewed_training as admission
from atlaspm.research.training_registry import FLAGS, _connect, canonical, digest, local_path, register

SCHEMA = "atlaspm_reviewed_backtest_admission_v1"
SCOPE = admission.AdmissionScope(SCHEMA, "ATLASPM_BACKTEST", "historical_cash_replay_only_no_training_or_execution")
MAX_SESSIONS = 260
CONFIG_DEFAULTS = {"initial_cash": 100000., "fee_bps": 5., "slippage_bps": 5.,
    "cash_reserve": .1, "top_k": 2, "rebalance_sessions": 5, "settlement_sessions": 1,
    "score_direction": 1, "risk_policy": {"max_drawdown": .25, "max_gross_leverage": 1.,
        "equity_shock": .2, "max_stress_loss_fraction": .25},
    "execution_policy": {"max_participation": .01, "impact_bps_at_full_participation": 50., "fill_fraction": 1.},
    "position_lifecycle": {"stop_loss": .1, "take_profit": .3, "max_holding_sessions": 20, "exit_scope": "position"}}


def configuration(raw):
    if not isinstance(raw, dict) or "score_feature" not in raw or set(raw) - set(CONFIG_DEFAULTS) - {"score_feature"}:
        raise ValueError("REVIEWED_BACKTEST_CONFIG_FIELDS")
    result = {**CONFIG_DEFAULTS, **raw}
    for name, lo, hi in (("initial_cash", 1., 1e9), ("fee_bps", 0., 100.),
                         ("slippage_bps", 0., 100.), ("cash_reserve", .01, .99)):
        value = finite(result[name], name, minimum=lo)
        if value > hi:
            raise ValueError("REVIEWED_BACKTEST_CONFIG_RANGE:" + name)
        result[name] = value
    for name, lo, hi in (("top_k", 1, 20), ("rebalance_sessions", 1, 252), ("settlement_sessions", 1, 5)):
        if type(result[name]) is not int or not lo <= result[name] <= hi:
            raise ValueError("REVIEWED_BACKTEST_CONFIG_RANGE:" + name)
    if type(result["score_direction"]) is not int or result["score_direction"] not in (-1, 1):
        raise ValueError("REVIEWED_BACKTEST_SCORE_DIRECTION")
    bounds = {"risk_policy": {"max_drawdown": (.000001, 1.), "max_gross_leverage": (.000001, 1.),
            "equity_shock": (0., 1.), "max_stress_loss_fraction": (0., 1.)},
        "execution_policy": {"max_participation": (.000001, .25),
            "impact_bps_at_full_participation": (0., 500.), "fill_fraction": (0., 1.)},
        "position_lifecycle": {"stop_loss": (.000001, .99), "take_profit": (.000001, 100.)}}
    for policy, fields in bounds.items():
        supplied = result[policy]
        if not isinstance(supplied, dict) or set(supplied) != set(CONFIG_DEFAULTS[policy]):
            raise ValueError("REVIEWED_BACKTEST_POLICY_FIELDS:" + policy)
        result[policy] = dict(supplied)
        for key, (lo, hi) in fields.items():
            value = finite(supplied[key], key, minimum=lo)
            if value > hi:
                raise ValueError("REVIEWED_BACKTEST_POLICY_RANGE:" + key)
            result[policy][key] = value
    lifecycle = result["position_lifecycle"]
    if lifecycle["exit_scope"] != "position" or type(lifecycle["max_holding_sessions"]) is not int or not 1 <= lifecycle["max_holding_sessions"] <= 252:
        raise ValueError("REVIEWED_BACKTEST_POSITION_EXITS_REQUIRED")
    return result


def _dataset(payload, config):
    fields = {"mode", "synthetic_fixture", "data_origin", "providers", "feature_names", "sessions",
              "universe_known_at", "sectors", "price_adjustment"}
    if not isinstance(payload, dict) or set(payload) - {"events"} != fields or payload["mode"] != "reviewed_backtest":
        raise ValueError("REVIEWED_BACKTEST_DATASET_SCHEMA")
    sessions = payload["sessions"]
    if not isinstance(sessions, list) or not 2 <= len(sessions) <= MAX_SESSIONS:
        raise ValueError("REVIEWED_BACKTEST_SESSION_BUDGET")
    first, last = date.fromisoformat(sessions[0]["date"]), date.fromisoformat(sessions[-1]["date"])
    now = datetime.now(UTC)
    if last > now.date():
        raise ValueError("REVIEWED_BACKTEST_HISTORY_NOT_YET_OBSERVED")
    if not 0 < (last-first).days <= 366 or payload["price_adjustment"] != "unadjusted":
        raise ValueError("REVIEWED_BACKTEST_UNADJUSTED_BOUNDED_SCOPE_REQUIRED")
    # Validate the existing typed panel contract without renaming identities or
    # sources. The replay-only extension adds actual opening marks and volume.
    panel = {k: payload[k] for k in ("synthetic_fixture", "data_origin", "providers", "feature_names")}
    panel.update(mode="reviewed", sessions=[])
    for row in sessions:
        if not isinstance(row, dict) or set(row) != {"date", "open_at", "close_at", "assets"} or not isinstance(row["assets"], list):
            raise ValueError("REVIEWED_BACKTEST_SESSION_FIELDS")
        assets = []
        for asset in row["assets"]:
            if not isinstance(asset, dict) or set(asset) - {"symbol"} != {"security_id", "source", "observed_at", "available_at", "open", "close", "volume", "features"}:
                raise ValueError("REVIEWED_BACKTEST_ASSET_FIELDS")
            assets.append({k: v for k, v in asset.items() if k not in {"open", "volume", "symbol"}})
        panel["sessions"].append({"date": row["date"], "close_at": row["close_at"], "assets": assets})
    admission._panel(panel)
    if not isinstance(config["score_feature"], str) or config["score_feature"] not in payload["feature_names"]:
        raise ValueError("REVIEWED_BACKTEST_SCORE_FEATURE_REQUIRED")
    sectors = payload["sectors"]
    if (not isinstance(sectors, dict) or not 2 <= len(sectors) <= 20
        or any(not admission.SID.fullmatch(sid) or not isinstance(s, str) or not 1 <= len(s.strip()) <= 80 for sid, s in sectors.items())
        or config["top_k"] > len(sectors)):
        raise ValueError("REVIEWED_BACKTEST_FIXED_TYPED_UNIVERSE_REQUIRED")
    import pandas_market_calendars as calendars
    calendar = calendars.get_calendar("NYSE").schedule(start_date=first, end_date=last)
    expected = [(str(day.date()), row.market_open.to_pydatetime(), row.market_close.to_pydatetime())
                for day, row in calendar.iterrows()]
    if [s["date"] for s in sessions] != [d for d, _, _ in expected]:
        raise ValueError("REVIEWED_BACKTEST_EXACT_SESSION_COVERAGE_REQUIRED")
    if timestamp(payload["universe_known_at"], "universe_known_at") >= expected[0][1]:
        raise ValueError("REVIEWED_BACKTEST_UNIVERSE_NOT_PRIOR_KNOWN")
    for session, (_, opening, closing) in zip(sessions, expected, strict=True):
        decision = timestamp(session["close_at"], "decision_at")
        if decision > now or closing > now:
            raise ValueError("REVIEWED_BACKTEST_HISTORY_NOT_YET_OBSERVED")
        if (timestamp(session["open_at"], "open_at") != opening or not 0 <= (decision-closing).total_seconds() <= 4*3600
            or decision.date() != closing.date()):
            raise ValueError("REVIEWED_BACKTEST_SESSION_CLOCK_MISMATCH")
        assets = session["assets"]
        for asset in assets:
            if (timestamp(asset["observed_at"], "observed_at") != closing
                or not closing <= timestamp(asset["available_at"], "available_at") <= decision):
                raise ValueError("REVIEWED_BACKTEST_POINT_IN_TIME_VIOLATION")
            for key in ("open", "close", "volume"):
                finite(asset[key], key, minimum=0 if key == "volume" else .000001)
            if not isinstance(asset["features"], dict) or set(asset["features"]) != set(payload["feature_names"]):
                raise ValueError("REVIEWED_BACKTEST_FEATURE_SCHEMA")
            for name, value in asset["features"].items():
                finite(value, name)
    validate_events(payload)
    return panel


def _event_evidence(evidence, payload):
    for role in ("corporate_actions", "delistings"):
        raw, source = admission._file(evidence[role]["path"], admission.MAX_EVIDENCE_BYTES)
        if source != evidence[role]:
            raise ValueError("DATA_REVIEW_EVIDENCE_CHANGED")
        body = admission._json(raw)
        events = [e for e in payload.get("events", []) if event_role(e) == role]
        expected = {"role": role, "start": payload["sessions"][0]["date"], "end": payload["sessions"][-1]["date"],
                    "security_ids": sorted(payload["sectors"]),
                    "assertion": "complete_events_in_exact_scope" if events else "no_events_in_exact_scope",
                    "events": events}
        if (not isinstance(body, dict) or set(body) != set(expected) | {"source_reference"}
            or digest({k: body[k] for k in expected}) != digest(expected)
            or not isinstance(body["source_reference"], str) or not 8 <= len(body["source_reference"].strip()) <= 1000):
            reason = "EVENT_EVIDENCE_MISMATCH" if events else "EVENT_FREE_EVIDENCE_REQUIRED"
            raise ValueError("REVIEWED_BACKTEST_" + reason + ":" + role)
        if payload["data_origin"] == "external_data" and admission._fixture_source(body["source_reference"]):
            raise ValueError("REVIEWED_BACKTEST_FIXTURE_EVIDENCE_CANNOT_BE_REAL:" + role)


def _code_digest():
    root = Path(__file__).parents[1]
    names = ["research/reviewed_backtest.py", "research/reviewed_training.py", "research/training_registry.py",
             "data/market_db.py", "engine/replay.py", "engine/contracts.py", "engine/replay_execution.py",
             "data/hf_stock5m_security_master_v53.py", "engine/replay_events.py",
             "engine/replay_performance.py", "risk/tail_risk.py", "execution/oms_controls.py"]
    return digest({name: hashlib.sha256((root/name).read_bytes()).hexdigest() for name in names})


def _dependencies():
    return {"python": platform.python_version(), **{name: version(name) for name in ("pandas", "numpy", "pandas_market_calendars", "tzdata")}}


def request_admission(*, registry_path, dataset_path, config, evidence, requester):
    requester = admission._identity(requester)
    settings = configuration(config)
    raw, source = admission._file(dataset_path, admission.MAX_DATA_BYTES)
    payload = admission._json(raw)
    _dataset(payload, settings)
    if not isinstance(evidence, dict) or set(evidence) != admission.EVIDENCE_ROLES:
        raise ValueError("SIX_DATA_REVIEW_EVIDENCE_CATEGORIES_REQUIRED")
    artifacts = {role: admission._file(evidence[role], admission.MAX_EVIDENCE_BYTES)[1] for role in sorted(evidence)}
    _event_evidence(artifacts, payload)
    body = {"schema": SCHEMA, "purpose": SCOPE.purpose, "requester": requester, "dataset_file": source,
        "dataset_sha256": digest(payload), "config": settings, "config_sha256": digest(settings), "evidence": artifacts,
        "pipeline_code_sha256": _code_digest(), "dependency_versions": _dependencies(), "data_origin": payload["data_origin"]}
    key = digest(body)
    with closing(_connect(local_path(registry_path))) as con, con:
        admission._tables(con)
        con.execute("INSERT OR IGNORE INTO data_training_requests VALUES (?,?)", (key, canonical(body)))
    return {**FLAGS, "request_id": key, "request": body, "state": "PENDING_INDEPENDENT_BACKTEST_REVIEW",
            "formal_backtest_authorized": False, "source_authenticity_verified_by_software": False}


def review_template(**kwargs):
    return admission.review_template(**kwargs, _scope=SCOPE)


def sign_review(review):
    return admission._signature(review, _scope=SCOPE)


def record_review(**kwargs):
    return admission.record_review(**kwargs, _scope=SCOPE)


def _verified(registry_path, request_id, *, connection=None):
    manager = closing(_connect(local_path(registry_path))) if connection is None else nullcontext(connection)
    with manager as con:
        admission._tables(con)
        request = admission._request(con, request_id, _scope=SCOPE)
        events = admission._reviews(con, request_id, request, _scope=SCOPE)
    if not events or events[-1]["body"]["decision"] != "APPROVE":
        raise ValueError("INDEPENDENT_BACKTEST_REVIEW_APPROVAL_REQUIRED")
    approval = events[-1]["body"]
    if not timestamp(approval["issued_at"], "issued") <= datetime.now(UTC) < timestamp(approval["expires_at"], "expires"):
        raise ValueError("DATA_REVIEW_EXPIRED_OR_FUTURE")
    if approval["accepted_evidence_roles"] != sorted(admission.EVIDENCE_ROLES):
        raise ValueError("DATA_REVIEW_INCOMPLETE_EVIDENCE_ACCEPTANCE")
    if request["pipeline_code_sha256"] != _code_digest() or request["dependency_versions"] != _dependencies():
        raise ValueError("BACKTEST_REVIEW_CODE_OR_DEPENDENCIES_CHANGED")
    raw, source = admission._file(request["dataset_file"]["path"], admission.MAX_DATA_BYTES)
    if source != request["dataset_file"]:
        raise ValueError("DATA_REVIEW_DATASET_CHANGED")
    for artifact in request["evidence"].values():
        if admission._file(artifact["path"], admission.MAX_EVIDENCE_BYTES)[1] != artifact:
            raise ValueError("DATA_REVIEW_EVIDENCE_CHANGED")
    payload = admission._json(raw)
    if digest(payload) != request["dataset_sha256"]:
        raise ValueError("DATA_REVIEW_DATASET_INTEGRITY")
    _dataset(payload, request["config"])
    _event_evidence(request["evidence"], payload)
    return request, payload, events[-1]["event_sha256"]


def _kernel_payload(payload, config):
    sessions = []
    feature = config["score_feature"]
    strategy = "reviewed_factor_" + digest(config)
    events = {}
    for event in payload.get("events", []):
        events.setdefault(event["effective_date"], []).append(event)
    for session in payload["sessions"]:
        assets = session["assets"]
        ranked = sorted(assets, key=lambda a: (-config["score_direction"]*a["features"][feature], a["security_id"]))
        signals = [{"symbol": a["security_id"], "security_id": a["security_id"],
            "sector": payload["sectors"][a["security_id"]], "model_version": strategy,
            "factor_score": config["score_direction"]*a["features"][feature], "model_rank": rank}
            for rank, a in enumerate(ranked, 1)]
        sessions.append({"date": session["date"], "open_at": session["open_at"], "close_at": session["close_at"],
            "source": {a["security_id"]: a["source"] for a in assets}, "open": {a["security_id"]: a["open"] for a in assets},
            "close": {a["security_id"]: a["close"] for a in assets}, "volume": {a["security_id"]: a["volume"] for a in assets},
            "signals": signals})
        if session["date"] in events:
            sessions[-1]["events"] = sorted(events[session["date"]], key=lambda e: e["security_id"])
    return {"mode": "reviewed_backtest", "synthetic_fixture": payload["synthetic_fixture"], "sessions": sessions,
            **{k: v for k, v in config.items() if k not in {"score_feature", "score_direction"}}}


@dataclass(frozen=True)
class ReviewedReplayContext:
    registry_path: Path
    request_id: str

    def verify_payload(self, payload):
        request, data, _ = _verified(self.registry_path, self.request_id)
        if digest(payload) != digest(_kernel_payload(data, request["config"])):
            raise ValueError("BACKTEST_REVIEW_KERNEL_PAYLOAD_MISMATCH")

    def validate_candidates(self, raw, *, as_of, max_age_seconds):
        # The entire kernel payload was compared with a fresh deterministic
        # derivation of the signed dataset/config at entry. Avoid database reads
        # per session; active permission is checked again before publication.
        if max_age_seconds != 86400 or not 1 <= len(raw) <= 20:
            raise ValueError("BACKTEST_REVIEW_SIGNAL_SCOPE")
        return [Candidate(r["symbol"], r["security_id"], r["sector"], r["factor_score"], r["model_rank"], r["model_version"]) for r in raw]


def run_reviewed(*, registry_path, request_id):
    from atlaspm.engine.replay import replay
    from atlaspm.engine.replay_performance import reviewed_performance
    path = local_path(registry_path)
    request, payload, event = _verified(path, request_id)
    context = ReviewedReplayContext(path, request_id)
    kernel = _kernel_payload(payload, request["config"])
    result = replay(kernel, _reviewed_context=context)
    context.verify_payload(kernel)
    report = {**FLAGS, "version": "reviewed_cash_backtest_v1", "status": "REVIEWED_BACKTEST_COMPLETE",
        "dataset_sha256": request["dataset_sha256"], "data_origin": payload["data_origin"],
        "providers": payload["providers"], "security_ids": sorted(payload["sectors"]),
        "admission_request_id": request_id, "admission_event_sha256": event,
        "formal_backtest_authorized": True, "approved_for_backtest": True, "training_data_authorized": False,
        "real_data_backtest_performed": payload["data_origin"] == "external_data", "source_authenticity_verified_by_software": False,
        "strategy": {"kind": "fixed_factor_rank", "feature": request["config"]["score_feature"], "model_inference_performed": False},
        "execution_assumption": "next_open_cash_equity_simulation_with_prior_session_volume_limits",
        "scope": ("exact_reviewed_interval_and_dated_universe_with_evidenced_events" if payload.get("events")
                  else "exact_reviewed_interval_and_fixed_prior_known_universe_no_corporate_actions_or_delistings"),
        "performance": reviewed_performance(kernel, result),
        "simulation": result, "broker_side_effects": False, "production_model_approved": False}
    run_id = register(path, {"admission_request_id": request_id, "admission_event_sha256": event,
                            "backtest_config": request["config"]}, report, kind="experiment",
                      _transaction_guard=lambda con: _verified(path, request_id, connection=con))
    return {**report, "research_run_id": run_id}


def status(*, registry_path, request_id):
    try:
        request, _, event = _verified(registry_path, request_id)
        return {**FLAGS, "request_id": request_id, "state": "ACTIVE_REVIEWED_BACKTEST_ONLY", "formal_backtest_authorized": True,
                "training_data_authorized": False, "data_origin": request["data_origin"], "event_sha256": event}
    except ValueError as exc:
        return {**FLAGS, "request_id": request_id, "state": "BLOCKED", "formal_backtest_authorized": False, "reason": str(exc)}


def main():
    import argparse
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default="local_data/research_registry.sqlite3")
    actions = parser.add_subparsers(dest="action", required=True)
    request = actions.add_parser("request")
    for option in ("dataset", "config", "evidence"):
        request.add_argument("--" + option, required=True, type=Path)
    request.add_argument("--requester", required=True)
    template = actions.add_parser("review-template")
    template.add_argument("request_id")
    template.add_argument("--reviewer", required=True)
    template.add_argument("--decision", choices=("APPROVE", "REJECT", "REVOKE"), required=True)
    template.add_argument("--reason", required=True)
    template.add_argument("--valid-days", type=int, default=7)
    sign = actions.add_parser("sign-review")
    sign.add_argument("--review", required=True, type=Path)
    apply = actions.add_parser("record-review")
    apply.add_argument("--review", required=True, type=Path)
    apply.add_argument("--signature-file", required=True, type=Path)
    for name in ("status", "run"):
        actions.add_parser(name).add_argument("request_id")
    args = parser.parse_args()
    def read(path):
        return admission._json(admission._file(path, admission.MAX_EVIDENCE_BYTES)[0])
    if args.action == "request":
        result = request_admission(registry_path=args.registry, dataset_path=args.dataset, config=read(args.config),
                                   evidence=read(args.evidence), requester=args.requester)
    elif args.action == "review-template":
        result = review_template(registry_path=args.registry, request_id=args.request_id, reviewer=args.reviewer,
                                 decision=args.decision, reason=args.reason, valid_days=args.valid_days)
    elif args.action == "sign-review":
        review = read(args.review)
        result = {"request_id": review["request_id"], "signature": sign_review(review)}
    elif args.action == "record-review":
        result = record_review(registry_path=args.registry, review=read(args.review), signature=read(args.signature_file)["signature"])
    elif args.action == "status":
        result = status(registry_path=args.registry, request_id=args.request_id)
    else:
        result = run_reviewed(registry_path=args.registry, request_id=args.request_id)
    print(json.dumps(result, indent=2, allow_nan=False))
    return 2 if result.get("state") == "BLOCKED" else 0


if __name__ == "__main__":
    # Keep verified context identity canonical under `python -m` as well.
    from atlaspm.research.reviewed_backtest import main as canonical_main
    raise SystemExit(canonical_main())
