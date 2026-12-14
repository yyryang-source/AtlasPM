"""Bounded industry research from existing prices and dated operator evidence.

No inferred classifications, flows, security identity, or new data store.
The reviewed observations remain descriptive and confer no admission.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import csv
from datetime import UTC, datetime
import io
from importlib import import_module
from math import isfinite, prod, sqrt
from pathlib import Path
from statistics import fmean, stdev

from atlaspm.data import factor_db, factor_v3, unified
from atlaspm.engine.contracts import finite, timestamp
from atlaspm.research.real_dataset_v6 import _calendar
from atlaspm.research.reviewed_export import _availability, _months
from atlaspm.research.reviewed_training import _file, _json, SID
from atlaspm.research.training_registry import FLAGS, digest

SCHEMA = "atlaspm_industry_research_v1"
HORIZONS = (5, 21, 63)
MAX_ROWS = 32 * 253


def _missing(reason):
    return {"status": "UNAVAILABLE", "reason": reason}


def _value(value):
    return {"status": "AVAILABLE", "value": value}


def _rank(values):
    # Competition ranks, preserving actual ties instead of ticker tie-breaking.
    return {key: 1+sum(other > value for other in values.values()) for key, value in values.items()}


def _window(series, count, *, offset=0):
    stop = len(series)-offset
    selected = series[stop-count:stop] if stop >= count else []
    if len(selected) != count or any(v is None for v in selected):
        return _missing("INSUFFICIENT_SESSIONS_OR_INDUSTRY_MEMBERS")
    growth = prod(1+v for v in selected)
    if not isfinite(growth) or growth <= 0:
        return _missing("NUMERICAL_RETURN_BOUNDARY")
    return {**_value(growth-1), "growth_factor":growth}


def _concentration(portfolio, identity, classes, *, as_of, observation_date):
    if portfolio is None:
        return _missing("REVIEWED_PORTFOLIO_WEIGHTS_REQUIRED")
    fields = {"as_of", "weights", "cash_weight", "industry_limit", "equity_only", "reviewed", "source_ref"}
    if (not isinstance(portfolio, dict) or set(portfolio) != fields or portfolio["reviewed"] is not True
        or portfolio["equity_only"] is not True or not isinstance(portfolio["weights"], dict)
        or not isinstance(portfolio["source_ref"], str) or not 8 <= len(portfolio["source_ref"]) <= 1000):
        raise ValueError("INDUSTRY_PORTFOLIO_CONTRACT")
    observed = timestamp(portfolio["as_of"], "portfolio.as_of")
    age = (as_of-observed).total_seconds()
    if not 0 <= age <= 86400:
        return _missing("PORTFOLIO_WEIGHTS_STALE_OR_FUTURE")
    if observed.date().isoformat() != observation_date:
        return _missing("PORTFOLIO_AND_CLASSIFICATION_DATES_DIFFER")
    inverse = {sid:sym for sym,sid in identity.items()}
    if not set(portfolio["weights"]) <= set(inverse):
        return _missing("PORTFOLIO_HAS_UNCLASSIFIED_SECURITY")
    weights = {sid:finite(w, "portfolio_weight", minimum=0) for sid,w in portfolio["weights"].items()}
    cash = finite(portfolio["cash_weight"], "cash_weight", minimum=0)
    limit = finite(portfolio["industry_limit"], "industry_limit", minimum=.000001)
    if limit > 1 or abs(sum(weights.values())+cash-1) > 1e-8:
        raise ValueError("INDUSTRY_PORTFOLIO_WEIGHT_SUM_OR_LIMIT")
    groups = defaultdict(float)
    for sid, weight in weights.items():
        groups[classes[inverse[sid]]] += weight
    risky = sum(weights.values())
    hhi = sum((w/risky)**2 for w in groups.values()) if risky else None
    return {"status":"AVAILABLE", "account_weights_by_industry":dict(sorted(groups.items())),
        "cash_weight":cash, "risky_sleeve_hhi":hhi, "effective_industry_count":1/hhi if hhi else None,
        "risky_sleeve_unavailable_reason":"ALL_CASH_NO_RISKY_EQUITY_HOLDINGS" if not risky else None,
        "largest_account_industry_weight":max(groups.values(),default=0),
        "declared_industry_limit":limit, "exceeds_declared_limit":sorted(g for g,w in groups.items() if w > limit),
        "portfolio_sha256":digest(portfolio), "not_a_pretrade_risk_approval":True}


def review(*, start, end, symbols, industry_csv, availability_csv, evidence, portfolio, as_of):
    cutoff = timestamp(as_of, "as_of")
    first, last = unified._day(start), unified._day(end)
    if (cutoff > datetime.now(UTC) or not first <= last or (last-first).days > 366
        or not isinstance(symbols,list) or not 4 <= len(symbols) <= 32 or len(set(symbols)) != len(symbols)
        or any(not isinstance(s,str) or not factor_v3.SYMBOL.fullmatch(s) for s in symbols)):
        raise ValueError("INDUSTRY_DATE_OR_UNIVERSE_BUDGET")
    symbols = sorted(symbols)
    report = {"schema":SCHEMA, **FLAGS, "as_of":cutoff.isoformat(), "symbols":symbols,
        "source_scope":{"dataset":"equity_daily","start":start,"end":end},
        "numeric_eligible":False, "external_ai_allowed":False, "trade_authorized":False,
        "point_in_time_verified":False, "source_authenticity_verified":False,
        "capital_flows":_missing("NO_OBSERVED_FUND_CREATIONS_REDEMPTIONS_OR_HOLDINGS_FLOWS"),
        "volume_price_flow_proxy":_missing("DAILY_PRICE_DATA_CONTAINS_NO_VOLUME_OR_SIGNED_FLOW"),
        "market_representativeness_verified":False}
    def unavailable(reason):
        return {**report, **_missing(reason)}
    if industry_csv is None or availability_csv is None:
        return unavailable("DATED_CLASSIFICATION_AND_PRICE_AVAILABILITY_REQUIRED")
    for module in ("pandas_market_calendars","duckdb"):
        try:
            import_module(module)
        except ImportError:
            return {**unavailable("INDUSTRY_OPTIONAL_DEPENDENCY_REQUIRED"),
                    "missing_dependency":module,"install_command":"pip install -e '.[calendar,lake]'"}
    calendar_rows = [(d,o,c) for d,o,c in _calendar(_months(first,last)) if start <= d <= end]
    if not 2 <= len(calendar_rows) <= 253 or calendar_rows[-1][0] != end:
        return unavailable("COMPLETE_BOUNDED_NYSE_SESSIONS_REQUIRED")
    calendar = {d:c for d,_,c in calendar_rows}
    if datetime.fromtimestamp(calendar[end]/1000, UTC) > cutoff:
        return unavailable("LAST_SESSION_NOT_YET_OBSERVED")
    try:
        if not all(unified.private_path(Path(p)).is_file() for p in (industry_csv,availability_csv)):
            return unavailable("CLASSIFICATION_OR_AVAILABILITY_FILE_MISSING")
        raw, classification_receipt = _file(industry_csv,4*1024**2)
        availability, availability_receipt = _availability(availability_csv,
            symbols=set(symbols), calendar=calendar, max_rows=MAX_ROWS)
    except OSError:
        return unavailable("CLASSIFICATION_OR_AVAILABILITY_FILE_MISSING")
    fields = {"symbol","industry","start_date","end_date","security_id","available_at"}
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if set(reader.fieldnames or ()) != fields or len(reader.fieldnames) != len(fields):
        return unavailable("CLASSIFICATION_IDENTITY_AND_AVAILABLE_AT_COLUMNS_REQUIRED")
    dated = defaultdict(list)
    for i, row in enumerate(reader):
        if i >= 1000 or set(row) != fields:
            raise ValueError("INDUSTRY_CLASSIFICATION_ROW_BUDGET_OR_SCHEMA")
        sym, group = row["symbol"], row["industry"]
        begin, finish = unified._day(row["start_date"]).isoformat(), unified._day(row["end_date"] or "9999-12-31").isoformat()
        if (sym not in symbols or not isinstance(row["security_id"],str) or not SID.fullmatch(row["security_id"])
            or not group or len(group)>80 or group != group.strip() or begin>finish):
            raise ValueError("INDUSTRY_CLASSIFICATION_IDENTITY_SCOPE")
        if any(begin <= b and a <= finish for a,b,*_ in dated[sym]):
            raise ValueError("INDUSTRY_CLASSIFICATION_OVERLAPPING_DATES")
        dated[sym].append((begin,finish,group,row["security_id"],timestamp(row["available_at"],"classification.available_at")))
    expected = {(s,d) for s in symbols for d in calendar}
    if set(availability) != expected:
        return unavailable("PRICE_AVAILABILITY_COVERAGE_INCOMPLETE")
    if any(timestamp(r["decision_at"],"decision_at") > cutoff for r in availability.values()):
        return unavailable("PRICE_OBSERVATION_NOT_AVAILABLE_AT_CUTOFF")
    prices, sources = {}, {}
    try:
        with closing(unified.iter_batches("equity_daily",start=start,end=end,symbols=symbols,
                columns=["adjusted_close"],purpose="exploratory",batch_size=256)) as batches:
            for batch in batches:
                for sym,day,price,source in batch.rows:
                    key = (sym,str(day))
                    if key in prices or len(prices) >= MAX_ROWS:
                        return unavailable("AMBIGUOUS_OR_EXCESS_PRICE_ROWS")
                    if sym in sources and sources[sym] != source:
                        return unavailable("MIXED_PRICE_VINTAGES_OR_PROVIDERS")
                    sources[sym] = source
                    prices[key] = finite(float(price),"adjusted_close",minimum=.000001)
    except (unified.DataUnavailable,unified.DataQualityError):
        return unavailable("PRICE_GATEWAY_DATA_UNAVAILABLE_OR_INVALID")
    if set(prices) != expected:
        return unavailable("PRICE_SESSION_COVERAGE_INCOMPLETE")
    observed_hash = digest([[sym,day,prices[sym,day],sources[sym]] for sym,day in sorted(prices)])
    report["observed_evidence"] = {"price_rows_sha256":observed_hash,
        "classification_sha256":classification_receipt["sha256"], "availability_sha256":availability_receipt["sha256"]}
    if evidence is None:
        return unavailable("EXACT_PRICE_VINTAGE_AND_IDENTITY_REVIEW_REQUIRED")
    if not unified.private_path(Path(evidence)).is_file():
        return unavailable("EXACT_PRICE_VINTAGE_AND_IDENTITY_REVIEW_REQUIRED")
    body, receipt = _file(evidence,1024**2)
    reviewed = _json(body)
    required = {"schema","price_rows_sha256","classification_sha256","availability_sha256",
        "universe_known_at","identity","price_basis","rights_reviewed","pit_reviewed","source_ref","data_origin","universe_scope"}
    if (set(reviewed) != required or reviewed["schema"] != SCHEMA or reviewed["rights_reviewed"] is not True
        or reviewed["pit_reviewed"] is not True or reviewed["price_basis"] != "point_in_time_adjusted_close"
        or not isinstance(reviewed["source_ref"],str) or not 8 <= len(reviewed["source_ref"]) <= 1000):
        raise ValueError("INDUSTRY_REVIEW_EVIDENCE_CONTRACT")
    scope = reviewed["universe_scope"]
    if (not isinstance(scope,dict) or set(scope)!={"asset_type","currency","calendar","classification_scheme"}
        or scope["asset_type"]!="stock" or scope["currency"]!="USD" or scope["calendar"]!="XNYS"
        or not isinstance(scope["classification_scheme"],str) or not 1<=len(scope["classification_scheme"])<=80):
        raise ValueError("INDUSTRY_COMMON_STOCK_CURRENCY_CALENDAR_TAXONOMY_REQUIRED")
    if any(reviewed[k] != v for k,v in report["observed_evidence"].items()):
        return unavailable("PRICE_VINTAGE_OR_CLASSIFICATION_EVIDENCE_CHANGED")
    if timestamp(reviewed["universe_known_at"],"universe_known_at") >= datetime.fromtimestamp(calendar_rows[0][1]/1000,UTC):
        return unavailable("UNIVERSE_NOT_KNOWN_BEFORE_FIRST_SESSION")
    identity = reviewed["identity"]
    if (not isinstance(identity,dict) or set(identity) != set(symbols)
        or any(not isinstance(sid,str) or not SID.fullmatch(sid) for sid in identity.values())
        or len(set(identity.values())) != len(symbols)):
        raise ValueError("INDUSTRY_TYPED_FIXED_IDENTITY_REQUIRED")
    fixture = [any(t in source.lower() for t in ("fixture","synthetic")) for source in sources.values()]
    if reviewed["data_origin"] not in {"external_data","deterministic_test_fixture"} or any(
            f != (reviewed["data_origin"] == "deterministic_test_fixture") for f in fixture):
        raise ValueError("INDUSTRY_FIXTURE_ORIGIN_MISMATCH")
    classes = {}
    for sym,day in sorted(expected):
        found = [r for r in dated[sym] if r[0] <= day <= r[1]]
        if len(found) != 1:
            return unavailable("HISTORICAL_CLASSIFICATION_COVERAGE_INCOMPLETE")
        _,_,group,sid,available = found[0]
        if sid != identity[sym]:
            return unavailable("HISTORICAL_SECURITY_IDENTITY_CHANGED")
        if available > datetime.fromtimestamp(calendar[day]/1000,UTC):
            return unavailable("CLASSIFICATION_NOT_KNOWN_AT_HISTORICAL_CLOSE")
        classes[sym,day] = group
    dates = list(calendar)
    groups = sorted(set(classes.values()))
    if len(groups) < 2:
        return unavailable("AT_LEAST_TWO_INDUSTRIES_REQUIRED")
    series = {g:[] for g in groups}
    counts = {g:[] for g in groups}
    benchmark, latest_changes = [], {}
    for before,day in zip(dates,dates[1:]):
        changes = {s:prices[s,day]/prices[s,before]-1 for s in symbols}
        if any(not -1 < value < 100 for value in changes.values()):
            return unavailable("EXTREME_RETURN_REQUIRES_CORPORATE_ACTION_REVIEW")
        benchmark.append(fmean(changes.values()))
        for group in groups:
            members = [s for s in symbols if classes[s,before] == group]
            counts[group].append(len(members))
            series[group].append(fmean(changes[s] for s in members) if len(members) >= 2 else None)
        latest_changes = changes
    rows = []
    for group in groups:
        strength = {str(h):_window(series[group],h) for h in HORIZONS}
        for h,item in strength.items():
            if item["status"] == "AVAILABLE":
                baseline = _window(benchmark,int(h))
                relative = item["growth_factor"]/baseline["growth_factor"]-1 if baseline["status"] == "AVAILABLE" else float("inf")
                item["relative_to_universe"] = _value(relative) if isfinite(relative) else _missing("NUMERICAL_RETURN_BOUNDARY")
        current_members = [s for s in symbols if classes[s,end] == group]
        usable = series[group][-21:]
        vol = _value(stdev(usable)*sqrt(252)) if len(usable) == 21 and None not in usable else _missing("INSUFFICIENT_21_SESSION_INDUSTRY_RETURNS")
        rows.append({"industry":group,"current_members":current_members,"returns":strength,
            "prior_21_session_return":_window(series[group],21,offset=21),"annualized_volatility_21":vol,
            "latest_constituent_count":counts[group][-1],"minimum_constituents":min(counts[group]),
            "current_member_daily_breadth":_value(fmean(latest_changes[s] > 0 for s in current_members)) if len(current_members) >= 2 else _missing("FEWER_THAN_TWO_CURRENT_MEMBERS")})
    current = {r["industry"]:r["returns"]["21"]["value"] for r in rows if r["returns"]["21"]["status"] == "AVAILABLE"}
    prior = {r["industry"]:r["prior_21_session_return"]["value"] for r in rows if r["prior_21_session_return"]["status"] == "AVAILABLE"}
    ranks = _rank(current)
    comparable = set(current)&set(prior)
    rotation = _missing("TWO_COMPLETE_NONOVERLAPPING_21_SESSION_WINDOWS_REQUIRED")
    if len(comparable) >= 2:
        now_rank, old_rank = (_rank({g:v for g,v in scope.items() if g in comparable}) for scope in (current,prior))
        rotation = {"status":"AVAILABLE","scope":sorted(comparable),"rank_change":{g:old_rank[g]-now_rank[g] for g in sorted(comparable)},
                    "interpretation":"positive means improved retrospective rank; not observed capital flow"}
    for row in rows:
        row["rank_21"] = ranks.get(row["industry"])
    neutralized = _missing("AT_LEAST_22_PRICE_SESSIONS_REQUIRED")
    if len(dates) >= 22:
        # Reuse V3 winsorization, industry demeaning and cross-sectional z-score.
        with closing(factor_db._db("64MB",1)) as con:
            con.execute("CREATE TEMP TABLE v3_base(symbol VARCHAR,trade_date DATE,industry VARCHAR,mom_21d DOUBLE)")
            con.executemany("INSERT INTO v3_base VALUES (?,?,?,?)",[(s,end,classes[s,end],prices[s,end]/prices[s,dates[-22]]-1) for s in symbols])
            factor_v3._normalize(con,{"factors":["mom_21d"],"winsor_tail":.01,"min_group_size":2,
                "min_symbols":4,"neutralize_industry":True,"start":end,"end":end,"holdout_start":None})
            values = {s:z for s,z in con.execute("SELECT symbol,z_mom_21d FROM v3_norm ORDER BY symbol").fetchall()}
        neutralized = {"status":"AVAILABLE" if all(v is not None for v in values.values()) else "UNAVAILABLE",
            "reason":None if all(v is not None for v in values.values()) else "CONSTANT_OR_SMALL_INDUSTRY_CROSS_SECTION",
            "values":values,"method":"existing_factor_v3_industry_demean_then_global_z","winsor_tail":.01}
    report.update(status="DESCRIPTIVE_INDUSTRY_RESEARCH_COMPLETED",data_origin=reviewed["data_origin"],
        evidence_sha256=receipt["sha256"],identity=identity,universe_scope=scope,industries=rows,rotation=rotation,
        industry_neutral_momentum=neutralized,
        concentration=_concentration(portfolio,identity,{s:classes[s,end] for s in symbols},as_of=cutoff,observation_date=end),
        method="prior_close_membership_daily_equal_weight_supplied_universe_v1",
        classification_changes=sum(classes[s,a] != classes[s,b] for s in symbols for a,b in zip(dates,dates[1:])),
        signal_block_reason="RETROSPECTIVE_INDUSTRY_DIAGNOSTICS_NOT_CALIBRATED_RETURNS")
    return report
