"""Descriptive replay performance with explicit, path-specific benchmarks."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from math import sqrt, prod
from statistics import fmean, stdev
from copy import deepcopy

from atlaspm.engine.contracts import finite
from atlaspm.engine.replay import replay
from atlaspm.engine.allocation import METHODS


def metrics(returns, benchmark):
    if not returns or len(returns) != len(benchmark):
        raise ValueError("UNALIGNED_PERFORMANCE_SERIES")
    n = len(returns)
    growth = prod(1+r for r in returns)
    vol = stdev(returns)*sqrt(252) if n > 1 else 0.
    active = [r-b for r,b in zip(returns,benchmark)]
    tracking = stdev(active)*sqrt(252) if n > 1 else 0.
    mean, bm = fmean(returns), fmean(benchmark)
    variance = sum((b-bm)**2 for b in benchmark)
    beta = sum((r-mean)*(b-bm) for r,b in zip(returns,benchmark))/variance if variance else None
    wealth = peak = 1.
    drawdown = 0.
    for r in returns:
        wealth *= 1+r
        peak = max(wealth,peak)
        drawdown = min(drawdown,wealth/peak-1)
    downside = sqrt(fmean(min(0.,r)**2 for r in returns)*252)
    cagr = growth**(252/n)-1
    return dict(observations=n,total_return=growth-1,cagr=cagr,
                annual_volatility=vol,sharpe_zero_rf=mean*252/vol if vol else None,
                sortino_zero_target=mean*252/downside if downside else None,
                max_drawdown=drawdown,calmar=cagr/abs(drawdown) if drawdown else None,
                beta=beta,alpha_annual_arithmetic=(mean-beta*bm)*252 if beta is not None else None,
                tracking_error=tracking,information_ratio=fmean(active)*252/tracking if tracking else None,
                benchmark_total_return=prod(1+b for b in benchmark)-1)


def _basket_return(before, today):
    """Daily reset to equal shares of capital in prior-close constituents."""
    from atlaspm.engine.replay_events import TERMINAL

    actions = {e["security_id"]: e for e in today.get("events", [])}
    returns = []
    for sid, prior in before["close"].items():
        event = actions.get(sid, {})
        kind = event.get("kind")
        if kind in TERMINAL:
            value = event["cash_per_share"]
        else:
            value = today["close"][sid]
            if kind == "SPLIT":
                value *= event["new_shares"] / event["old_shares"]
            elif kind == "CASH_DIVIDEND":
                value += event["cash_per_share"]
        returns.append(value / prior - 1)
    return fmean(returns)


def reviewed_performance(kernel, result):
    """Measure the signed run only. Nothing here participates in selection."""
    from atlaspm.risk.tail_risk import historical_daily_expected_shortfall

    rows, curve = kernel["sessions"], result["curve"]
    if [r["date"] for r in rows] != [r["date"] for r in curve]:
        raise ValueError("REPLAY_DATE_ALIGNMENT_FAILED")
    returns = [r["daily_return"] for r in curve[1:]]
    benchmark = [_basket_return(a, b) for a, b in zip(rows, rows[1:])]
    tail = {"historical_days": len(returns), "minimum_days": 20,
            "daily_var_fraction": None, "daily_expected_shortfall_fraction": None}
    if len(returns) >= 20:
        tail.update(historical_daily_expected_shortfall([[r] for r in returns], [1.]))
        tail["daily_var_fraction"] = max(0., -sorted(returns)[tail["tail_days"] - 1])
    orders = result["orders"]
    requested = sum(order["requested"] for order in orders)
    filled = sum(order["filled"] for order in orders)
    notionals = sum(trade["reference_price"] * trade["shares"] for trade in result["trades"])
    return {
        **metrics(returns, benchmark),
        "annualization_sessions": 252,
        "benchmark": "prior_close_equal_weight_daily_reset_fractional_gross_total_return",
        "benchmark_daily_returns": benchmark,
        "historical_tail_95": tail,
        "two_way_turnover_over_mean_equity": notionals / fmean(p["equity"] for p in curve),
        "transaction_costs": result["total_cost"],
        "pnl": {"overnight": sum(p["overnight_pnl"] for p in curve),
                "intraday": sum(p["intraday_pnl"] for p in curve),
                "corporate_actions": sum(p.get("corporate_action_pnl", 0.) for p in curve),
                "costs": -result["total_cost"]},
        "stress": {"equity_shock": kernel["risk_policy"]["equity_shock"],
                   "max_close_loss_fraction": max(e["stress_loss_fraction"] for e in result["risk_audit"])},
        "liquidity": {"requested_shares": requested, "filled_shares": filled,
                      "fill_fraction": filled / requested if requested else None,
                      "prior_volume_limit": kernel["execution_policy"]["max_participation"],
                      "peak_fill_participation": max((o["filled"] / o["prior_volume"] for o in orders
                                                      if o["prior_volume"]), default=None),
                      "unfilled_orders": sum(o["filled"] == 0 for o in orders),
                      "partial_orders": sum(0 < o["filled"] < o["requested"] for o in orders),
                      "market_capacity_verified": False},
    }


def compare(payload, methods=None):
    if payload.get("mode") != "synthetic" or payload.get("synthetic_fixture") is not True:
        raise ValueError("REAL_HISTORY_NOT_APPROVED")
    unavailable = {}
    if methods is None:
        # BL requires explicit market weights and dated views; never invent
        # these inputs merely to populate a default comparison table.
        eligible = set(METHODS)
        if not isinstance(payload.get("optimizer"),dict) or "black_litterman" not in payload["optimizer"]:
            eligible.remove("black_litterman")
            unavailable["black_litterman"] = "BL_SPECIFICATION_REQUIRED"
        methods = sorted(eligible)
    else:
        methods = list(methods)
    if not methods or len(set(methods)) != len(methods) or not set(methods)<=METHODS:
        raise ValueError("INVALID_COMPARISON_METHODS")
    if not isinstance(payload.get("optimizer"),dict):
        raise ValueError("COMPARISON_REQUIRES_COMMON_OPTIMIZER_CONFIG")
    runs = {}
    for method in methods:
        config = deepcopy(payload)
        config["optimizer"]["method"] = method
        runs[method] = replay(config)
    # One common evaluation interval after the first signal for every method.
    first_signals = {r["allocations"][0]["signal_date"] for r in runs.values() if r["allocations"]}
    if any(not r["allocations"] for r in runs.values()) or len(first_signals)!=1:
        raise ValueError("NO_COMMON_WARMUP_END")
    sessions = payload["sessions"]
    start = next(i for i,s in enumerate(sessions) if s["date"]==next(iter(first_signals)))
    if len(sessions)-start < 3:
        raise ValueError("REQUIRES_TWO_POST_WARMUP_RETURNS")
    # Benchmark prices must be supplied for each aligned session. Equal-weight
    # is a fixed initial basket, buy-and-hold, not a daily rebalanced strategy.
    basket = payload.get("benchmark_basket")
    if not isinstance(basket,list) or not basket or len(set(basket))!=len(basket):
        raise ValueError("EXPLICIT_UNIQUE_BENCHMARK_BASKET_REQUIRED")
    prices = []
    for row in sessions[start:]:
        marks = row.get("benchmark_close")
        if not isinstance(marks,dict) or set(marks)!={"SPY","QQQ"} or not set(basket)<=set(row["close"]):
            raise ValueError("BENCHMARK_MARK_COVERAGE_MISMATCH")
        prices.append({**{k:finite(v,k,minimum=.000001) for k,v in marks.items()},
                       "basket": {s:finite(row["close"][s],s,minimum=.000001) for s in basket}})
    levels = {"SPY":[p["SPY"]/prices[0]["SPY"] for p in prices],
              "QQQ":[p["QQQ"]/prices[0]["QQQ"] for p in prices],
              "equal_weight":[fmean(p["basket"][s]/prices[0]["basket"][s] for s in basket) for p in prices]}
    daily = {k:[b/a-1 for a,b in zip(v,v[1:])] for k,v in levels.items()}
    results = {}
    curves = {}
    for method,run in runs.items():
        curve=run["curve"][start:]
        if [p["date"] for p in curve]!=[s["date"] for s in sessions[start:]]:
            raise ValueError("REPLAY_DATE_ALIGNMENT_FAILED")
        returns=[p["daily_return"] for p in curve[1:]]
        trades=[t for t in run["trades"] if t["date"]>curve[0]["date"]]
        turnover=sum(t["shares"]*t["reference_price"] for t in trades)/curve[0]["equity"]
        results[method]={**metrics(returns,daily["SPY"]),
                         "gross_notional_over_start_equity":turnover,
                         "trade_cost":sum(t["cost"] for t in trades),"trade_count":len(trades)}
        curves[method]=[p["equity"]/curve[0]["equity"] for p in curve]
    return dict(research_only=True,approved_for_model_training=False,live_execution_enabled=False,
                broker_order_submission_enabled=False,historical_security_identity_verified=False,
                classification="SYNTHETIC_PRICE_ONLY_BENCHMARKS",
                dates=[s["date"] for s in sessions[start:]],strategies=results,
                unavailable_methods=unavailable,
                benchmarks={k:metrics(v,daily["SPY"]) for k,v in daily.items()},
                strategy_equity_indices=curves,benchmark_equity_indices=levels,
                benchmark_assumption="frictionless fractional buy-and-hold from signal close; no dividends")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file",required=True,type=Path)
    parser.add_argument("--methods",nargs="+",choices=sorted(METHODS))
    args=parser.parse_args()
    print(json.dumps(compare(json.loads(args.file.read_text(encoding="utf-8")),args.methods),indent=2,allow_nan=False))


if __name__=="__main__":
    main()
