"""Unified workstation setup, diagnostics and bounded research operation."""
from copy import deepcopy
from datetime import UTC, datetime
import json
from pathlib import Path

from atlaspm.framework import configuration
from atlaspm.framework.operations import ACTIONS

COMMANDS = {"system"}


def register_parsers(sub):
    from atlaspm.framework.system_runtime import routes
    p = sub.add_parser("system", help="Unified local setup, health and research runtime")
    p.add_argument("action", choices=tuple(routes()))
    p.add_argument("--config", default=str(configuration.DEFAULT_PATH))
    p.add_argument("--env-file", help="Ignored local .env file; OS environment takes precedence")
    p.add_argument("--allow-network", action="store_true",
                   help="Permit only configured read-only source polling in monitor")
    p.add_argument("--allow-local-ai", action="store_true",
                   help="Permit configured loopback model inference in monitor")
    p.add_argument("--file", type=Path, help="Bounded local_data JSON request for research/training/backtest/Paper")
    p.add_argument("--output", type=Path, help="Write report under ignored local_data")
    p.add_argument("--synthetic", action="store_true", help="Explicit synthetic train/backtest/Paper exercise")
    p.add_argument("--exploratory", action="store_true", help="Historical walk-forward without formal backtest approval")
    p.add_argument("--registry", default="local_data/research_registry.sqlite3")
    p.add_argument("--request-id", help="Exact independently approved training or backtest request; scope must match the action")
    p.add_argument("--as-of", help="Current-research observation cutoff; file requests carry their own cutoff")
    p.add_argument("--dedicated-session", action="store_true", help="Confirm exclusive IBKR Paper research session")
    p.add_argument("--cycles", type=int, help="Override bounded monitor or Paper cycle count")
    p.add_argument("--interval", type=int, help="Override monitor/Paper interval in seconds")


def _read(path, *, max_bytes=2 * 1024**2):
    from atlaspm.data.api_gateway import _strict_json
    from atlaspm.data.market_db import private_path
    if path is None:
        raise ValueError("SYSTEM_REQUEST_FILE_REQUIRED")
    with private_path(Path(path), exists=True).open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("SYSTEM_REQUEST_SIZE_LIMIT")
    return _strict_json(raw)


def _research(args):
    if args.file is None:
        from atlaspm.research.current_research import inspect
        return {**inspect(as_of=args.as_of or datetime.now(UTC).isoformat()), "exit_code": 0}
    request = _read(args.file)
    if request.get("route") in {"microstructure", "microstructure_submit"}:
        from atlaspm.research.liquidity_research import review
        from atlaspm.research.liquidity_submission import submit
        required = {"route", "dataset", "stream_id", "as_of"}
        optional = {"after_id", "limit", "database", "max_age_seconds", "symbol"}
        if request["route"] == "microstructure_submit":
            required |= {"symbol", "security_id", "expected_sha256"}
            optional |= {"inbox_path"}
        if not required <= set(request) or set(request) - required - optional:
            raise ValueError("SYSTEM_MICROSTRUCTURE_REQUEST_SCHEMA")
        operation = submit if request["route"] == "microstructure_submit" else review
        return {**operation(**{k: v for k, v in request.items() if k != "route"}), "exit_code": 0}
    if request.get("route") in {"training_panel", "backtest_panel"}:
        from atlaspm.research.reviewed_export import export_gateway_panel
        required = {"route", "source", "start", "end", "symbols", "features", "availability_csv", "output"}
        optional = {"max_rows", "memory", "threads"}
        if request["route"] == "backtest_panel":
            scope = request.get("backtest_scope")
            if not isinstance(scope, str) or not scope.strip() or request.get("source") != "hf":
                raise ValueError("SYSTEM_BACKTEST_HF_SCOPE_REQUIRED")
            required.add("backtest_scope")
        if not required <= set(request) or set(request) - required - optional:
            raise ValueError("SYSTEM_" + request["route"].upper() + "_REQUEST_SCHEMA")
        return {**export_gateway_panel(**{k: v for k, v in request.items() if k != "route"}), "exit_code": 0}
    if request.get("route") == "fundamentals":
        from atlaspm.research.alpha_fundamentals import extract, research
        required = {"route", "companyfacts", "symbol", "cik", "as_of"}
        optional = {"valuation", "peers", "valuation_history"}
        if not required <= set(request) or set(request) - required - optional:
            raise ValueError("SYSTEM_FUNDAMENTALS_REQUEST_SCHEMA")
        data = _read(request["companyfacts"], max_bytes=32 * 1024**2)
        facts = extract(data, cik=request["cik"], as_of=request["as_of"])
        result = research(facts, symbol=request["symbol"], cik=request["cik"], as_of=request["as_of"],
                         **{key: request[key] for key in optional if key in request})
        return {**result, "input_origin": "local_file_not_authenticated_sec_response", "exit_code": 0}
    if set(request) != {"route", "tasks", "as_of"} or request["route"] != "local_specialists":
        raise ValueError("SYSTEM_LOCAL_RESEARCH_REQUEST_SCHEMA")
    from atlaspm.research.intelligence import local_specialist_tasks
    result = local_specialist_tasks(request["tasks"], as_of=request["as_of"])
    blocked = sum(row["status"] != "LOCAL_REVIEW_COMPLETED" for row in result["tasks"])
    return {**result, "status": "LOCAL_RESEARCH_BLOCKED" if blocked else "LOCAL_RESEARCH_REVIEWED",
            "blocked_tasks": blocked, "exit_code": int(bool(blocked))}


def _train(args):
    if args.request_id:
        if args.synthetic or args.file is not None:
            raise ValueError("SYSTEM_REVIEWED_TRAINING_CANNOT_USE_FIXTURE_OR_OVERRIDE")
        from atlaspm.research.reviewed_training import train_reviewed
        result = train_reviewed(registry_path=args.registry, request_id=args.request_id)
        return {k: v for k, v in {**result, "status": "REVIEWED_TRAINING_COMPLETE", "exit_code": 0}.items()
                if k != "predictions"}
    if not args.synthetic:
        raise ValueError("SYSTEM_TRAINING_REQUIRES_SIGNED_REQUEST_OR_EXPLICIT_SYNTHETIC_MODE")
    if args.file is None:
        from atlaspm.framework.trained_cycle import run_trained_fixture
        from atlaspm.testing_fixtures import load
        result = run_trained_fixture(load(), registry_path=args.registry)
        return {**result, "exit_code": int(result["decision"] != "SYNTHETIC_TRAINED_EVENT_TO_FEEDBACK_COMPLETE")}
    request = _read(args.file)
    if set(request) != {"payload", "configuration"}:
        raise ValueError("SYSTEM_SYNTHETIC_TRAINING_REQUEST_SCHEMA")
    if not isinstance(request["payload"], dict) or request["payload"].get("mode") != "synthetic" or request["payload"].get("synthetic_fixture") is not True:
        raise ValueError("SYSTEM_SYNTHETIC_TRAINING_DATA_REQUIRED")
    from atlaspm.research.reviewed_training import configuration as training_config
    from atlaspm.research.training_engine import train
    from atlaspm.research.training_registry import register
    settings = training_config(request["configuration"])
    result = train(request["payload"], **settings, model_artifact_path=args.registry)
    run_id = register(Path(args.registry), settings, result)
    return {k: v for k, v in {**result, "research_run_id": run_id, "status": "SYNTHETIC_TRAINING_COMPLETE", "exit_code": 0}.items()
            if k != "predictions"}


def _backtest(args, config):
    if args.request_id:
        if args.synthetic or args.exploratory or args.file is not None:
            raise ValueError("SYSTEM_REVIEWED_BACKTEST_CANNOT_OVERRIDE_SIGNED_REQUEST")
        from atlaspm.research.reviewed_backtest import run_reviewed
        return {**run_reviewed(registry_path=args.registry, request_id=args.request_id), "exit_code": 0}
    if args.synthetic:
        from atlaspm.framework.continuous_simulation import continuous, synthetic_fixture
        request = _read(args.file) if args.file is not None else {"payload": synthetic_fixture(), "weights": {"m1": 2, "m2": 1}}
        if not {"payload", "weights"} <= set(request) or set(request) - {"payload", "weights", "horizon_days", "cost_fraction"}:
            raise ValueError("SYSTEM_SYNTHETIC_BACKTEST_REQUEST_SCHEMA")
        result = continuous(**request, checkpoint=config["paths"]["checkpoint"])
        return {**result, "status": "SYNTHETIC_BACKTEST_COMPLETE", "exit_code": 0}
    if not args.exploratory:
        raise ValueError("SYSTEM_FORMAL_BACKTEST_DATA_ADMISSION_REQUIRED")
    from atlaspm.engine.backtest import backtest_walk_forward
    from atlaspm.data.market_db import private_path
    request = _read(args.file)
    if set(request) != {"prices_file", "configuration"} or not isinstance(request["configuration"], dict):
        raise ValueError("SYSTEM_EXPLORATORY_BACKTEST_REQUEST_SCHEMA")
    allowed = {"lookback_days", "rebalance_days", "risk_aversion", "max_weight", "leverage", "annual_financing_rate",
               "fee_bps", "maintenance_fraction", "margin_policy"}
    if set(request["configuration"]) - allowed:
        raise ValueError("SYSTEM_EXPLORATORY_BACKTEST_CONFIGURATION")
    prices = private_path(Path(request["prices_file"]), exists=True)
    if prices.stat().st_size > 64 * 1024**2:
        raise ValueError("SYSTEM_EXPLORATORY_PRICE_FILE_LIMIT")
    result = backtest_walk_forward(prices, **request["configuration"])
    return {**result, "status": "EXPLORATORY_BACKTEST_COMPLETE", "approved_for_backtest": False,
            "data_certified": False, "live_execution_enabled": False, "exit_code": 0}


def _paper(args, config):
    if args.synthetic:
        from atlaspm.framework.autonomous_cycle import run_fixture
        from atlaspm.testing_fixtures import load
        result = run_fixture(_read(args.file) if args.file is not None else load())
        return {**result, "exit_code": int(result["decision"] != "SYNTHETIC_EVENT_TO_FLAT_COMPLETE")}
    if not args.allow_network or not args.dedicated_session:
        raise ValueError("SYSTEM_PAPER_READONLY_REQUIRES_NETWORK_AND_DEDICATED_SESSION")
    if config["runtime"]["cycles"] > 20 or config["runtime"]["interval_seconds"] < 65:
        raise ValueError("SYSTEM_PAPER_READONLY_REQUIRES_1_TO_20_CYCLES_AND_65_TO_300_SECOND_INTERVAL")
    from atlaspm.framework.orchestrator import validate_market_plan, paper_runtime_cycle, _runtime_interval
    from atlaspm.framework.system_runtime import WorkerLease
    plan = validate_market_plan(_read(args.file))
    state = {}
    with WorkerLease():
        for index in range(config["runtime"]["cycles"]):
            report = paper_runtime_cycle(plan, state=state)
            final_status = report["status"]
            if final_status != "PAPER_RUNTIME_CYCLE_COMPLETED":
                break
            if index + 1 < config["runtime"]["cycles"] and not _runtime_interval(config["runtime"]["interval_seconds"]):
                final_status = "PAUSED"
                break
    return {"status": final_status, "cycles_completed": index + 1, "last_cycle": report,
            "order_submission_enabled": False, "live_execution_enabled": False,
            "exit_code": int(final_status != "PAPER_RUNTIME_CYCLE_COMPLETED")}


def _validate_options(args):
    scopes = {"file": ACTIONS | {"research", "train", "backtest", "paper", "preflight"}, "synthetic": {"train", "backtest", "paper"},
              "exploratory": {"backtest"}, "request_id": {"train", "backtest"}, "as_of": {"research"},
              "dedicated_session": {"paper"}, "cycles": {"monitor", "paper", "observe"}, "interval": {"monitor", "paper", "observe"}}
    for key, actions in scopes.items():
        value = getattr(args, key, None)
        specified = value is not None and value is not False
        if specified and args.action not in actions:
            raise ValueError("SYSTEM_OPTION_OUTSIDE_ACTION_SCOPE:" + key)
    if args.synthetic and (args.exploratory or args.allow_network or args.allow_local_ai or args.dedicated_session):
        raise ValueError("SYSTEM_SYNTHETIC_MODE_FORBIDS_NETWORK_OR_SESSION_OPTINS")
    if args.file is not None and args.as_of:
        raise ValueError("SYSTEM_FILE_REQUEST_OWNS_AS_OF")
    if args.action == "train" or (args.action == "backtest" and args.request_id):
        from atlaspm.research.training_registry import local_path
        local_path(args.registry)
    if args.output:
        from atlaspm.data.market_db import private_path
        if args.action in ACTIONS | {"preflight"} or private_path(args.output).is_relative_to(
                private_path(Path("local_data/runs/system"))):
            raise ValueError("SYSTEM_RESERVED_OUTPUT")
        if private_path(args.output).suffix != ".json":
            raise ValueError("SYSTEM_REPORT_JSON_PATH_REQUIRED")
        if args.file is not None and private_path(args.output) == private_path(args.file):
            raise ValueError("SYSTEM_REPORT_CANNOT_OVERWRITE_REQUEST")


def _output(report, args):
    if args.output:
        from atlaspm.data.market_db import private_path
        from atlaspm.data.sec_download import _atomic_write
        output = private_path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(output, lambda handle: handle.write(json.dumps(report, allow_nan=False).encode()))
        return {**report, "written": str(args.output)}
    return report


def run(args):
    from atlaspm.framework import system_runtime as runtime
    from atlaspm.framework.orchestrator import set_control, offline_release
    _validate_options(args)
    if args.allow_network and args.action not in {"monitor", "start", "data-sync", "paper"}:
        raise ValueError("Network opt-in requires monitor, data-sync or read-only Paper")
    if args.allow_local_ai and args.action not in {"monitor", "start"}:
        raise ValueError("Local AI opt-in requires monitor")
    if args.action == "setup":
        return _output(runtime.setup(args.config), args)
    if args.action in {"stop", "takeover", "pause", "resume"}:
        from atlaspm.framework.operations import _audit
        from atlaspm.research.training_registry import digest
        action = "takeover" if args.action == "pause" else args.action
        if action == "resume":
            _audit(action, digest(action), "REQUESTED")
        report = set_control(action)
        _audit(args.action, digest(action), "APPLIED")
        return _output({**report, "status": args.action.upper(), "exit_code": 0}, args)
    if args.action == "status":
        return _output(runtime.status(), args)
    if args.action in {"observe", "metrics"}:
        from atlaspm.monitoring import service_metrics
        if args.action == "metrics":
            return _output(service_metrics.report(), args)
        return _output(service_metrics.observe(cycles=1 if args.cycles is None else args.cycles,
                                              interval=30 if args.interval is None else args.interval), args)
    if args.action in ACTIONS:
        from atlaspm.framework import operations
        if args.env_file:
            raise ValueError("OPERATION_USES_SERVICE_ENVIRONMENT_ONLY")
        return operations.run(args.action, _read(args.file), registry=args.registry, config_path=args.config)
    config = configuration.load(args.config)
    for option, field in (("cycles", "cycles"), ("interval", "interval_seconds")):
        if getattr(args, option, None) is not None:
            config["runtime"][field] = getattr(args, option)
    config = configuration.validate(config)
    if args.output and args.action in {"offline", "backtest"}:
        from atlaspm.data.market_db import private_path
        if private_path(args.output) == private_path(Path(config["paths"]["checkpoint"])):
            raise ValueError("SYSTEM_REPORT_CANNOT_OVERWRITE_CHECKPOINT")
    with configuration.environment(config, env_file=args.env_file):
        if args.action == "preflight":
            from atlaspm.framework.release_control import preflight
            return preflight(config, Path(args.config), _read(args.file) if args.file else None)
        if args.action == "doctor":
            return _output(runtime.doctor(config), args)
        if args.action == "recover":
            return _output(runtime.recover(), args)
        if args.action == "offline":
            report = offline_release(checkpoint=config["paths"]["checkpoint"])
            return _output({**report, "exit_code": int(report["status"] != "OFFLINE_FIXTURE_PASS")}, args)
        if args.action in {"research", "train", "backtest", "paper"}:
            if runtime._paused():
                report = {**runtime.FLAGS, "status": "PAUSED", "exit_code": 1}
            elif args.action == "research":
                report = _research(args)
            elif args.action == "train":
                report = _train(args)
            elif args.action == "backtest":
                report = _backtest(args, config)
            else:
                report = _paper(args, config)
        elif args.action == "data-sync":
            config = deepcopy(config)
            config["runtime"]["cycles"] = 1
            config["sources"]["queue"] = False
            config["local_ai"]["enabled"] = False
            report = runtime.monitor(config, allow_network=args.allow_network)
        elif args.action in {"start", "monitor"}:
            report = runtime.monitor(config, continuous=args.action == "start", allow_network=args.allow_network,
                                     allow_local_ai=args.allow_local_ai)
        else:
            raise ValueError("UNHANDLED_RUNTIME_ACTION")
        return _output(report, args)
