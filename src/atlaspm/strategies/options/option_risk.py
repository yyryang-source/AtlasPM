"""Option quote IV/Greeks diagnostics on explicit, bounded scenario inputs.

American CRR requires a reviewed dividend-free window. No inferred dividend
or rate, executable pricing, broker margin, or certified data.
"""
from __future__ import annotations

from datetime import timedelta
from math import erfc, exp, log, pi, sqrt
from atlaspm.engine.contracts import finite
from atlaspm.data.option_history import option_timestamp
from atlaspm.research.training_registry import FLAGS


def _normal(x):
    return .5*erfc(-x/sqrt(2.))


def european(right,spot,strike,years,rate,dividend,volatility):
    if right not in ("call","put"):
        raise ValueError("OPTION_RISK_RIGHT")
    s=finite(spot,"spot",minimum=.000001)
    k=finite(strike,"strike",minimum=.000001)
    t=finite(years,"years",minimum=1/365/24/60)
    r=finite(rate,"rate")
    q=finite(dividend,"dividend",minimum=0)
    v=finite(volatility,"volatility",minimum=.00001)
    if t>10 or abs(r)>1 or q>1 or v>5 or max(s,k)>1e9:
        raise ValueError("OPTION_RISK_SCENARIO_BOUNDS")
    root=sqrt(t)
    ds=exp(-q*t)
    dk=exp(-r*t)
    d1=(log(s/k)+(r-q+.5*v*v)*t)/(v*root)
    d2=d1-v*root
    pdf=exp(-.5*d1*d1)/sqrt(2*pi)
    sign=1 if right=="call" else -1
    price=max(0.,sign*(s*ds*_normal(sign*d1)-k*dk*_normal(sign*d2)))
    delta=sign*ds*_normal(sign*d1)
    gamma=ds*pdf/(s*v*root)
    vega=s*ds*pdf*root/100
    theta=(-s*ds*pdf*v/(2*root)-sign*r*k*dk*_normal(sign*d2)
           +sign*q*s*ds*_normal(sign*d1))/365
    rho=sign*k*t*dk*_normal(sign*d2)/100
    return {"price_per_share":price,"delta":delta,"gamma":gamma,
            "vega_per_vol_point":vega,"theta_per_calendar_day":theta,"rho_per_rate_point":rho}


def implied_volatility(right,price,spot,strike,years,rate,dividend):
    price=finite(price,"quote_price",minimum=0)
    args=(right,spot,strike,years,rate,dividend)
    lo,hi=.00001,5.
    low=european(*args,lo)["price_per_share"]
    high=european(*args,hi)["price_per_share"]
    # No IV identified on a boundary or in a numerically flat price region.
    tol=max(1e-10,1e-10*max(spot,strike))
    if not low+tol<price<high-tol:
        return None
    for _ in range(64):
        mid=(lo+hi)/2
        if european(*args,mid)["price_per_share"]<price:
            lo=mid
        else:
            hi=mid
    result=(lo+hi)/2
    if abs(european(*args,result)["price_per_share"]-price)>tol:
        return None
    return result


AMERICAN_STEPS = (64, 128, 256, 512)
MAX_AMERICAN_CONTRACTS = 8


def _american_inputs(right, spot, strike, years, rate, volatility, steps):
    # Reuse the European scalar/domain validation, without assigning a
    # continuous yield to a stock whose cash dividends are unknown.
    european(right, spot, strike, years, rate, 0, volatility)
    if type(steps) is not int or steps not in AMERICAN_STEPS or years > 5:
        raise ValueError("AMERICAN_TREE_COMPUTE_OR_MATURITY_BOUND")


def _crr(right, spot, strike, years, rate, volatility, steps):
    dt = years / steps
    jump = volatility * sqrt(dt)
    up, down = exp(jump), exp(-jump)
    probability = (exp(rate * dt) - down) / (up - down)
    if not 0 < probability < 1:
        raise ValueError("AMERICAN_TREE_PROBABILITY_OUTSIDE_BOUNDS")
    discount = exp(-rate * dt)
    sign = 1 if right == "call" else -1
    # One layer only: O(steps) memory, O(steps**2) node work. Log-space
    # construction avoids cumulative multiplication error across layers.
    try:
        import numpy as np
    except ModuleNotFoundError as exc:
        if exc.name != "numpy":
            raise
        # The core installation has no numerical extras. Apply the exact
        # same bounded recurrence with Python scalars, keeping all evidence,
        # probability, maturity and step-count restrictions unchanged.
        # A recombining lattice has only 2*N+1 distinct stock prices.
        # At layer k the log-price offsets are -k, -k+2, ..., k.
        exercise = [sign * (spot * exp(jump * offset) - strike)
                    for offset in range(-steps, steps + 1)]
        values = [max(payoff, 0.) for payoff in exercise[::2]]
        continuation = 0.
        for layer in range(steps - 1, -1, -1):
            if layer == 0:
                continuation = discount * (probability * values[1] + (1 - probability) * values[0])
            first = steps - layer
            values = [max(discount * (probability * values[i + 1] + (1 - probability) * values[i]),
                          exercise[first + 2 * i]) for i in range(layer + 1)]
        return values[0], continuation
    offsets = np.arange(-steps, steps + 1)
    exercise = sign * (spot * np.exp(jump * offsets) - strike)
    values = np.maximum(exercise[::2], 0.)
    continuation = 0.
    for layer in range(steps - 1, -1, -1):
        values = discount * (probability * values[1:] + (1 - probability) * values[:-1])
        if layer == 0:
            continuation = float(values[0])
        intrinsic = exercise[steps - layer:steps + layer + 1:2]
        np.maximum(values, intrinsic, out=values)
    return float(values[0]), continuation


def american_price(right, spot, strike, years, rate, volatility, *, steps=256):
    """CRR American scenario price assuming explicitly zero cash dividends.

    This numerical primitive grants no dividend-data validity. review_chain
    owns the dated evidence gate. Averaging adjacent even/odd trees reduces
    strike-grid oscillation; early exercise is compared at every node.
    """
    _american_inputs(right, spot, strike, years, rate, volatility, steps)
    first = _crr(right, spot, strike, years, rate, volatility, steps)[0]
    second = _crr(right, spot, strike, years, rate, volatility, steps + 1)[0]
    return (first + second) / 2


def american(right, spot, strike, years, rate, volatility, *, steps=256):
    """Finite-bump Greeks of the same CRR price, with explicit bump units."""
    price = american_price(right, spot, strike, years, rate, volatility, steps=steps)
    def value(s=spot, t=years, r=rate, v=volatility):
        return american_price(right, s, strike, t, r, v, steps=steps)
    # Span at least two lattice intervals for a useful gamma rather than a
    # derivative of the piecewise-linear strike grid at an arbitrary point.
    ds = spot * max(.005, min(.1, 2 * volatility * sqrt(years / steps)))
    dv = min(.001, volatility / 4, (5 - volatility) / 2)
    dr = min(.0001, (1 - abs(rate)) / 2)
    dt = min(1 / 365, (years - 1 / 365 / 24 / 60) / 2)
    if min(dv, dr, dt) <= 0:
        raise ValueError("AMERICAN_GREEKS_BOUNDARY_UNAVAILABLE")
    upper, lower = value(s=spot + ds), value(s=spot - ds)
    eu = european(right, spot, strike, years, rate, 0, volatility)["price_per_share"]
    continuation = _crr(right, spot, strike, years, rate, volatility, steps)[1]
    intrinsic = max((spot - strike) * (1 if right == "call" else -1), 0.)
    return {"price_per_share": price, "delta": (upper-lower)/(2*ds),
        "gamma": (upper-2*price+lower)/(ds*ds),
        "vega_per_vol_point": (value(v=volatility+dv)-value(v=volatility-dv))/(2*dv)/100,
        "rho_per_rate_point": (value(r=rate+dr)-value(r=rate-dr))/(2*dr)/100,
        "theta_per_calendar_day": (value(t=years-dt)-price)/dt/365,
        "early_exercise_now_in_model": intrinsic > 0 and intrinsic >= continuation,
        "early_exercise_premium_estimate": max(0., price-eu),
        "finite_difference_bumps": {"spot": ds, "volatility": dv, "rate": dr, "years": dt},
        "tree_steps": steps, "tree_adjacent_price_gap": abs(
            _crr(right, spot, strike, years, rate, volatility, steps)[0] -
            _crr(right, spot, strike, years, rate, volatility, steps+1)[0])}


def american_implied_volatility(right, price, spot, strike, years, rate, *, steps=256):
    """Bounded monotone bisection; flat intrinsic regions have no identified IV."""
    price = finite(price, "quote_price", minimum=0)
    _american_inputs(right, spot, strike, years, rate, .2, steps)
    # CRR probabilities must remain strictly inside (0,1), including the
    # rate bump later used by Greeks. Never clamp an invalid probability.
    low = minimum_vol = max(.0001, (abs(rate)+.0001)*sqrt(years/steps)*1.01)
    high = 5.
    f = lambda vol: american_price(right, spot, strike, years, rate, vol, steps=steps)
    tolerance = max(1e-7, max(spot, strike)*1e-8)
    lower, upper = f(low), f(high)
    if not lower+tolerance < price < upper-tolerance:
        return None
    for _ in range(40):
        middle = (low+high)/2
        if f(middle) < price:
            low = middle
        else:
            high = middle
    result = (low+high)/2
    bump = min(.001, (result-minimum_vol)/2, (5-result)/2)
    if abs(f(result)-price) > tolerance or f(result+bump)-f(result-bump) <= tolerance:
        return None
    return result


def _american_dividend_gate(evidence, underlying, cutoff, expiry, dividend):
    if evidence is None:
        return "AMERICAN_DIVIDEND_EVIDENCE_REQUIRED"
    fields = {"underlying", "as_of", "coverage_start", "coverage_end", "cash_dividends", "reviewed", "source_ref"}
    if (not isinstance(evidence, dict) or set(evidence) != fields or evidence["underlying"] != underlying
        or evidence["reviewed"] is not True or not isinstance(evidence["source_ref"], str)
        or not 8 <= len(evidence["source_ref"]) <= 1000):
        raise ValueError("AMERICAN_DIVIDEND_EVIDENCE_CONTRACT")
    available = option_timestamp(evidence["as_of"])
    start, end = (option_timestamp(evidence[k]) for k in ("coverage_start", "coverage_end"))
    if not start <= cutoff < expiry <= end or not timedelta(0) <= cutoff-available <= timedelta(days=7):
        return "AMERICAN_DIVIDEND_EVIDENCE_STALE_OR_INCOMPLETE"
    rows = evidence["cash_dividends"]
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("AMERICAN_DIVIDEND_SCHEDULE_CONTRACT")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"ex_at", "amount_per_share"}:
            raise ValueError("AMERICAN_DIVIDEND_SCHEDULE_CONTRACT")
        at = option_timestamp(row["ex_at"])
        finite(row["amount_per_share"], "cash_dividend", minimum=.000001)
        if not start < at <= end or at in seen:
            raise ValueError("AMERICAN_DIVIDEND_SCHEDULE_CONTRACT")
        seen.add(at)
    if any(cutoff < at <= expiry for at in seen):
        return "AMERICAN_DISCRETE_CASH_DIVIDENDS_NOT_MODELED"
    if dividend != 0:
        return "AMERICAN_CONTINUOUS_DIVIDEND_PROXY_NOT_SUPPORTED"
    return None


def review_chain(history,contract_ids,*,as_of,spot,spot_available_at,rate,dividend,
                 max_age_seconds=300,spot_shock=-.1,volatility_shock=.1,
                 american_dividend_evidence=None,american_steps=256):
    cutoff=option_timestamp(as_of)
    available=option_timestamp(spot_available_at)
    if type(max_age_seconds) is not int or not 1<=max_age_seconds<=3600:
        raise ValueError("OPTION_RISK_QUOTE_AGE")
    if available>cutoff or (cutoff-available).total_seconds()>max_age_seconds:
        raise ValueError("OPTION_RISK_SPOT_LOOKAHEAD_OR_STALE")
    if (not isinstance(contract_ids,(list,tuple)) or not 1<=len(contract_ids)<=128
            or any(not isinstance(k,str) or not k for k in contract_ids)
            or len(set(contract_ids))!=len(contract_ids)):
        raise ValueError("OPTION_RISK_CONTRACT_BUDGET")
    # One explicit common underlying spot, not different symbols using a
    # single mark. Rates/dividend are declared scenarios, not market facts.
    for k in contract_ids:
        history._require_contract(k)
    underlying={history.contracts[k].underlying for k in contract_ids}
    if len(underlying)!=1:
        raise ValueError("OPTION_RISK_COMMON_UNDERLYING_REQUIRED")
    if type(american_steps) is not int or american_steps not in AMERICAN_STEPS:
        raise ValueError("AMERICAN_TREE_COMPUTE_OR_MATURITY_BOUND")
    if sum(history.contracts[k].exercise_style == "american" for k in contract_ids) > MAX_AMERICAN_CONTRACTS:
        raise ValueError("AMERICAN_CHAIN_COMPUTE_BUDGET")
    spot=finite(spot,"spot",minimum=.000001)
    rate=finite(rate,"rate")
    dividend=finite(dividend,"dividend",minimum=0)
    ss=finite(spot_shock,"spot_shock")
    vs=finite(volatility_shock,"volatility_shock")
    if not -.95<=ss<=2 or not -1<=vs<=2 or abs(rate)>1 or dividend>1 or spot>1e9:
        raise ValueError("OPTION_RISK_SCENARIO_BOUNDS")
    rows=[]
    for key in sorted(contract_ids):
        c=history.contracts[key]
        row={"contract_id":key,"right":c.right,"strike":c.strike,
             "expiration_at":c.expiration_at.isoformat(),"multiplier":c.multiplier}
        years=(c.expiration_at-cutoff).total_seconds()/(365*86400)
        is_american = c.exercise_style == "american"
        dividend_issue = (_american_dividend_gate(american_dividend_evidence,c.underlying,cutoff,
                           c.expiration_at,dividend) if is_american and cutoff < c.expiration_at else None)
        if cutoff>c.last_trade_at or not 1/365/24/60<=years<=(5 if is_american else 10):
            row["status"]="OUTSIDE_MODELED_TRADABLE_WINDOW"
        elif dividend_issue:
            row["status"] = dividend_issue
        else:
            try:
                quote=history.quote_at(key,cutoff,timedelta(seconds=max_age_seconds))
            except ValueError:
                row["status"]="FRESH_QUOTE_REQUIRED"
            else:
                row.update(quote_at=quote.at.isoformat(),bid=quote.bid,ask=quote.ask)
                if quote.bid<=0 or not quote.bid_size or not quote.ask_size:
                    row["status"]="TWO_SIDED_QUOTE_REQUIRED"
                else:
                    args=(spot,c.strike,years,rate,dividend)
                    solver = (lambda value: american_implied_volatility(c.right,value,spot,c.strike,
                              years,rate,steps=american_steps)) if is_american else lambda value: implied_volatility(c.right,value,*args)
                    try:
                        ivs={name:solver(value) for name,value in
                             (("bid",quote.bid),("mid",(quote.bid+quote.ask)/2),("ask",quote.ask))}
                    except ValueError:
                        row["status"]="AMERICAN_NUMERICAL_BOUNDARY_UNAVAILABLE"
                        rows.append(row)
                        continue
                    row["implied_volatility"]=ivs
                    if any(v is None for v in ivs.values()):
                        row["status"]="IV_NOT_IDENTIFIED_IN_MODEL_BOUNDS"
                    else:
                        vol=ivs["mid"]
                        try:
                            model=(american(c.right,spot,c.strike,years,rate,vol,steps=american_steps)
                                   if is_american else european(c.right,*args,vol))
                        except ValueError:
                            row["status"]="AMERICAN_NUMERICAL_BOUNDARY_UNAVAILABLE"
                            rows.append(row)
                            continue
                        greek_names = {"delta","gamma","vega_per_vol_point","theta_per_calendar_day","rho_per_rate_point"}
                        row["greeks_per_share"]={k:v for k,v in model.items() if k in greek_names or k == "price_per_share"}
                        row["greeks_per_contract"]={k:c.multiplier*v for k,v in model.items() if k in greek_names}
                        if is_american:
                            row["american_model"]={k:v for k,v in model.items() if k not in greek_names and k != "price_per_share"}
                        shocked_vol=vol+vs
                        if not .00001<=shocked_vol<=5 or not .000001<=spot*(1+ss)<=1e9:
                            row["status"]="STRESS_OUTSIDE_MODEL_BOUNDS"
                        else:
                            try:
                                shocked=(american_price(c.right,spot*(1+ss),c.strike,years,rate,shocked_vol,steps=american_steps)
                                    if is_american else european(c.right,spot*(1+ss),c.strike,years,rate,dividend,shocked_vol)["price_per_share"])
                            except ValueError:
                                row["status"]="STRESS_OUTSIDE_MODEL_BOUNDS"
                                rows.append(row)
                                continue
                            row["scenario_pnl_per_long_contract"]=(shocked-
                                                                    model["price_per_share"])*c.multiplier
                            row["status"]="AMERICAN_CRR_MODEL_DIAGNOSTIC" if is_american else "EUROPEAN_MODEL_DIAGNOSTIC"
        rows.append(row)
    return {"schema":"atlaspm_option_risk_v2",**FLAGS,
            "underlying":next(iter(underlying)),"as_of":cutoff.isoformat(),
            "declared_spot":spot,"spot_available_at":available.isoformat(),
            "declared_continuous_rate":rate,"declared_continuous_dividend_yield":dividend,
            "spot_shock":ss,"volatility_absolute_shock":vs,"contracts":rows,
            "all_contracts_modeled":all(r["status"] in {"EUROPEAN_MODEL_DIAGNOSTIC","AMERICAN_CRR_MODEL_DIAGNOSTIC"} for r in rows),
            "approved_for_backtest":False,"quote_basis_verified":False,
            "american_dividend_evidence":american_dividend_evidence,"source_authenticity_verified":False,
            "warning":"European BSM or dividend-free American CRR scenarios. No discrete cash dividend model, smile fit, observed rate verification, executable prices or exercise instructions. Dividend evidence is operator reviewed, not independently certified."}


def review_files(*, contracts, quotes, settlements, request, as_of=None):
    """Bounded local inputs shared by module CLI and unified research router."""
    import hashlib
    from pathlib import Path
    from atlaspm.data.api_gateway import _strict_json
    from atlaspm.data.market_db import private_path
    from atlaspm.data.option_history import OptionHistory
    inputs = {"contracts": contracts, "quotes": quotes, "settlements": settlements, "request": request}
    sources = {}
    limits = {}
    for name, limit in (("contracts", 2*1024**2), ("quotes", 16*1024**2),
                        ("settlements", 2*1024**2), ("request", 1024**2)):
        path = private_path(inputs[name], exists=True)
        with path.open("rb") as handle:
            raw = handle.read(limit+1)
        if not raw or len(raw) > limit:
            raise ValueError("OPTION_RESEARCH_FILE_BUDGET:"+name)
        sources[name] = {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}
        limits[name] = limit
        if name == "request":
            request = _strict_json(raw)
    if not isinstance(request, dict) or "contract_ids" not in request:
        raise ValueError("OPTION_RESEARCH_REQUEST_SCHEMA")
    if as_of is not None and option_timestamp(request["as_of"]) != option_timestamp(as_of):
        raise ValueError("OPTION_RESEARCH_CUTOFF_MISMATCH")
    history = OptionHistory(*(Path(sources[n]["path"]) for n in ("contracts", "quotes", "settlements")))
    for name, source in sources.items():
        with Path(source["path"]).open("rb") as handle:
            after = handle.read(limits[name]+1)
        if hashlib.sha256(after).hexdigest() != source["sha256"]:
            raise ValueError("OPTION_RESEARCH_SOURCE_CHANGED")
    report = review_chain(history, **request)
    report.update(source_files=sources, data_origin="local_operator_supplied_unverified")
    return report


def main(argv=None):
    """Private local files -> existing chain reader -> numerical research report."""
    import argparse
    import json
    from pathlib import Path
    from atlaspm.data.market_db import private_path
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("contracts", "quotes", "settlements", "request", "output"):
        parser.add_argument("--"+name, type=Path, required=True)
    args = parser.parse_args(argv)
    output = private_path(args.output)
    if output.exists():
        raise FileExistsError("OPTION_RESEARCH_OUTPUT_EXISTS")
    report = review_files(**{n: getattr(args,n) for n in ("contracts","quotes","settlements","request")})
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, allow_nan=False)
        handle.write("\n")
    print(json.dumps({"status": "LOCAL_OPTION_RESEARCH_COMPLETED", "output": str(output),
                      "all_contracts_modeled": report["all_contracts_modeled"], **FLAGS}, sort_keys=True))


if __name__ == "__main__":
    main()
