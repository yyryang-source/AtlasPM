"""Current SEC reported accounting facts for the single local alpha context.

Deterministic fiscal-period/TTM research; no certification or order authority.
"""
from datetime import date, timedelta
from math import isfinite
import json

from atlaspm.data.api_gateway import DEFAULT_GATEWAY
from atlaspm.data.sec_fundamental_history import reported_periods, _REVENUE, _DA
from atlaspm.research.alpha_inbox import ingest
from atlaspm.research.financial_events import _digest, _time

TAGS = {
    "RevenueFromContractWithCustomerExcludingAssessedTax":"USD",
    "Revenues":"USD", "SalesRevenueNet":"USD",
    "NetIncomeLoss":"USD", "OperatingIncomeLoss":"USD",
    "NetCashProvidedByUsedInOperatingActivities":"USD",
    "PaymentsToAcquirePropertyPlantAndEquipment":"USD",
    "Assets":"USD", "Liabilities":"USD", "StockholdersEquity":"USD",
    "CashAndCashEquivalentsAtCarryingValue":"USD",
    "LongTermDebtNoncurrent":"USD", "EarningsPerShareDiluted":"USD/shares",
    "GrossProfit":"USD", "CostOfRevenue":"USD", "CostOfGoodsAndServicesSold":"USD",
    "IncomeTaxExpenseBenefit":"USD", "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest":"USD",
    "InterestExpense":"USD", "LongTermDebtCurrent":"USD", "ShortTermBorrowings":"USD",
    "AssetsCurrent":"USD", "LiabilitiesCurrent":"USD", "InventoryNet":"USD",
    **{tag: "USD" for tag in _DA},
}
STOCKS = {"Assets","Liabilities","StockholdersEquity",
          "CashAndCashEquivalentsAtCarryingValue","LongTermDebtNoncurrent",
          "LongTermDebtCurrent", "ShortTermBorrowings", "AssetsCurrent", "LiabilitiesCurrent", "InventoryNet"}


def _days(item):
    return (date.fromisoformat(item["end"]) - date.fromisoformat(item["start"])).days + 1


def _combine(parts, *, start, end, method):
    value = sum(weight * item["value"] for weight, item in parts)
    if not isfinite(value):
        raise ValueError("Nonfinite derived accounting fact")
    accessions = {item["accession"] for _, item in parts}
    return {"value": value, "unit": parts[0][1]["unit"], "start": start, "end": end,
            "filed": max(item["filed"] for _, item in parts), "form": "DERIVED",
            "accession": next(iter(accessions)) if len(accessions) == 1 else None,
            "method": method, "components": [{"weight": weight, **item} for weight, item in parts]}


def _ttm(periods):
    annuals = [r for r in periods if 350 <= _days(r) <= 380]
    candidates = [{**r, "method": "reported_annual"} for r in annuals]
    quarters = [r for r in periods if 70 <= _days(r) <= 110]
    # Exactly adjacent quarters; never fill missing fiscal quarters or add YTD values.
    for last in quarters:
        chain = [last]
        while len(chain) < 4:
            needed = (date.fromisoformat(chain[0]["start"]) - timedelta(days=1)).isoformat()
            previous = [r for r in quarters if r["end"] == needed]
            if len(previous) != 1:
                break
            chain.insert(0, previous[0])
        if len(chain) == 4 and 350 <= (date.fromisoformat(last["end"]) - date.fromisoformat(chain[0]["start"])).days + 1 <= 380:
            candidates.append(_combine([(1, r) for r in chain], start=chain[0]["start"],
                                       end=last["end"], method="four_contiguous_quarters"))
    # Cash-flow reports are often YTD. The comparative YTD must be from the
    # same filing as current YTD, so inconsistent restatements are not mixed.
    for current in (r for r in periods if 70 <= _days(r) <= 300):
        for annual in annuals:
            if date.fromisoformat(current["start"]) != date.fromisoformat(annual["end"]) + timedelta(days=1):
                continue
            priors = [r for r in periods if r["start"] == annual["start"]
                      and abs(_days(current) - _days(r)) <= 7
                      and 350 <= (date.fromisoformat(current["end"]) - date.fromisoformat(r["end"])).days <= 380
                      and current["accession"] is not None and r["accession"] == current["accession"]]
            if len(priors) == 1:
                prior = priors[0]
                candidates.append(_combine([(1, annual), (1, current), (-1, prior)],
                    start=(date.fromisoformat(prior["end"]) + timedelta(days=1)).isoformat(),
                    end=current["end"], method="annual_plus_ytd_minus_comparative_ytd"))
    by_period = {}
    for item in candidates:
        key = (item["start"], item["end"])
        previous = by_period.get(key)
        if previous and abs(previous["value"] - item["value"]) > max(1e-8, abs(item["value"]) * 1e-9):
            # Do not select an apparently convenient TTM when source methods disagree.
            by_period[key] = {**item, "ambiguous": True}
        elif previous is None:
            by_period[key] = item
    return list(by_period.values())


def extract(data, *, cik, as_of):
    history = reported_periods(data, cik=cik, as_of=as_of, tags=TAGS, instant_tags=STOCKS)
    result = {}
    cutoff = _time(as_of).date()
    for tag, rows in history.items():
        buckets = {"history": rows}
        if tag in STOCKS:
            buckets["instant"] = rows[-1]
        else:
            for bucket, limits in (("quarter", (70, 110)), ("annual", (350, 380))):
                selected = [r for r in rows if limits[0] <= _days(r) <= limits[1]]
                if selected:
                    buckets[bucket] = max(selected, key=lambda r: (r["end"], r["filed"]))
            if TAGS[tag] == "USD":
                trailing = sorted(_ttm(rows), key=lambda r: (r["end"], r["filed"]))
                buckets["ttm_history"] = [r for r in trailing if not r.get("ambiguous")]
                if trailing:
                    if trailing[-1].get("ambiguous"):
                        buckets["ttm_unavailable_reason"] = "INCONSISTENT_TTM_METHODS"
                    else:
                        buckets["ttm"] = trailing[-1]
        # Keep history for growth/opening balances, but never call an old period current.
        for key in ("instant", "quarter", "annual", "ttm"):
            if key in buckets and (cutoff - date.fromisoformat(buckets[key]["end"])).days > 550:
                del buckets[key]
        result[tag] = buckets
    return result


def ratios(facts):
    """Same-period descriptive ratios; never combine incompatible reporting periods."""
    output = {}
    def fact(tag, bucket):
        return facts.get(tag, {}).get(bucket)
    def match(a, b, *, instant=False):
        return (a is not None and b is not None and a["end"] == b["end"]
                and (instant or a["start"] == b["start"])
                and a["accession"] is not None and a["accession"] == b["accession"]
                and a["unit"] == b["unit"] == "USD")
    def divide(a, b):
        if b <= 0:
            return None
        value = a / b
        return value if isfinite(value) else None
    for bucket in ("quarter", "annual"):
        net = fact("NetIncomeLoss", bucket)
        operating = fact("OperatingIncomeLoss", bucket)
        revenues = [fact(tag,bucket) for tag in (
            "RevenueFromContractWithCustomerExcludingAssessedTax","Revenues","SalesRevenueNet")]
        revenues = [r for r in revenues if r is not None]
        revenue = revenues[0] if revenues and all(r["value"] == revenues[0]["value"]
                    and match(r,revenues[0]) for r in revenues) else None
        cfo = fact("NetCashProvidedByUsedInOperatingActivities",bucket)
        capex = fact("PaymentsToAcquirePropertyPlantAndEquipment",bucket)
        assets = fact("Assets","instant")
        equity = fact("StockholdersEquity","instant")
        liabilities = fact("Liabilities","instant")
        metrics = {}
        if match(net,revenue):
            metrics["net_margin"] = divide(net["value"],revenue["value"])
        if match(operating,revenue):
            metrics["operating_margin"] = divide(operating["value"],revenue["value"])
        if match(cfo,capex) and capex["value"] >= 0:
            metrics["free_cash_flow"] = cfo["value"] - capex["value"]
        if match(cfo,net):
            metrics["operating_cash_flow_to_net_income"] = divide(cfo["value"],net["value"])
        if bucket == "annual" and match(net,assets,instant=True):
            metrics["net_income_to_ending_assets"] = divide(net["value"],assets["value"])
        if bucket == "annual" and match(net,equity,instant=True):
            metrics["net_income_to_ending_equity"] = divide(net["value"],equity["value"])
        if match(liabilities,assets,instant=True):
            metrics["liabilities_to_assets"] = divide(liabilities["value"],assets["value"])
        output[bucket] = {k:v for k,v in metrics.items() if v is not None and isfinite(v)}
    return output


def _number(value, name, *, nonnegative=False, positive=False):
    if (type(value) not in {int, float} or not -1e30 <= value <= 1e30 or not isfinite(value)
            or (nonnegative and value < 0) or (positive and value <= 0)):
        raise ValueError("Invalid fundamental numeric input: " + name)
    return value


def _valuation_context(value, *, symbol, cik, as_of):
    """An operator-reviewed evidence contract, not independent certification."""
    if value is None:
        return None
    required = {"symbol", "cik", "security_id", "currency", "identity_reviewed", "identity_source_ref",
                "common_equity_only", "price", "shares"}
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - {"enterprise", "forward_eps", "industry"}:
        raise ValueError("Invalid valuation evidence schema")
    if (value["symbol"] != symbol or value["cik"] != cik or value["currency"] != "USD"
            or value["identity_reviewed"] is not True or value["common_equity_only"] is not True
            or not isinstance(value["security_id"], str) or not 1 <= len(value["security_id"]) <= 128
            or not isinstance(value["identity_source_ref"], str) or not 1 <= len(value["identity_source_ref"]) <= 256):
        raise ValueError("Reviewed common-equity valuation identity required")
    cutoff = _time(as_of)
    for name, extra in (("price", {"basis"}), ("shares", {"corporate_actions_reviewed", "all_common_classes_equivalent"})):
        row = value[name]
        if (not isinstance(row, dict) or set(row) != {"value", "as_of", "source_ref", "reviewed"} | extra
                or row["reviewed"] is not True or not isinstance(row["source_ref"], str)
                or not 1 <= len(row["source_ref"]) <= 256):
            raise ValueError("Invalid reviewed " + name + " evidence")
        _number(row["value"], name, positive=True)
        stamp = _time(row["as_of"])
        if stamp > cutoff or (cutoff-stamp).total_seconds() > (5 if name == "price" else 120)*86400:
            raise ValueError("Future or stale valuation " + name)
    if (value["price"]["basis"] != "unadjusted" or value["shares"]["corporate_actions_reviewed"] is not True
            or value["shares"]["all_common_classes_equivalent"] is not True
            or _time(value["shares"]["as_of"]) > _time(value["price"]["as_of"])):
        raise ValueError("Unadjusted price and action-reconciled equivalent common shares required")
    if "enterprise" in value:
        row = value["enterprise"]
        amounts = {"debt", "cash", "preferred_equity", "noncontrolling_interest"}
        if (not isinstance(row, dict) or set(row) != amounts | {"as_of", "source_ref", "reviewed"}
                or row["reviewed"] is not True or not isinstance(row["source_ref"], str)
                or not 1 <= len(row["source_ref"]) <= 256):
            raise ValueError("Complete enterprise adjustments required")
        for field in amounts:
            _number(row[field], field, nonnegative=True)
        stamp = _time(row["as_of"])
        if stamp > cutoff or (cutoff-stamp).days > 180:
            raise ValueError("Future or stale enterprise evidence")
    if "forward_eps" in value:
        row = value["forward_eps"]
        if (not isinstance(row, dict) or set(row) != {"value", "as_of", "source_ref", "reviewed", "security_id", "currency", "basis", "period_start", "period_end"}
                or row["reviewed"] is not True or row["security_id"] != value["security_id"]
                or row["currency"] != "USD" or row["basis"] != "diluted"
                or not isinstance(row["source_ref"], str) or not 1 <= len(row["source_ref"]) <= 256):
            raise ValueError("Reviewed diluted EPS forecast required")
        _number(row["value"], "forward EPS")
        start, end = date.fromisoformat(row["period_start"]), date.fromisoformat(row["period_end"])
        stamp = _time(row["as_of"])
        if (stamp > cutoff or (cutoff-stamp).days > 90 or not cutoff.date() <= start <= cutoff.date()+timedelta(days=31)
                or not 350 <= (end-start).days+1 <= 380):
            raise ValueError("Forward EPS must cover reviewed next twelve months")
    if "industry" in value:
        row = value["industry"]
        if (not isinstance(row, dict) or set(row) != {"classification", "as_of", "source_ref", "reviewed"}
                or row["reviewed"] is not True or not isinstance(row["classification"], str)
                or not 1 <= len(row["classification"]) <= 128 or not isinstance(row["source_ref"], str)
                or not 1 <= len(row["source_ref"]) <= 256 or _time(row["as_of"]) > cutoff):
            raise ValueError("Reviewed historical industry classification required")
    return value


def research(facts, *, symbol, cik, as_of, valuation=None, peers=None, valuation_history=None):
    """Calculate comparable accounting ratios and explicitly unavailable metrics.

    FCF here is operating cash flow less cash PP&E capex, not FCFF/FCFE.
    ROIC is a disclosed accounting proxy using the effective tax rate and
    average (complete reported borrowing + equity - cash).
    """
    import re
    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", symbol)
            or not isinstance(cik, str) or not re.fullmatch(r"[0-9]{10}", cik) or int(cik) == 0):
        raise ValueError("Reviewed symbol and CIK required")
    _time(as_of)
    market = _valuation_context(valuation, symbol=symbol, cik=cik, as_of=as_of)
    market_cap = market["price"]["value"] * market["shares"]["value"] if market else None
    ev = None
    if market and "enterprise" in market:
        e = market["enterprise"]
        ev = market_cap + e["debt"] + e["preferred_equity"] + e["noncontrolling_interest"] - e["cash"]
    output = {}
    for bucket in ("quarter", "annual", "ttm"):
        revenue_candidates = [facts.get(tag, {}).get(bucket) for tag in _REVENUE[:3]]
        anchors = [r for r in revenue_candidates if r is not None]
        if not anchors:
            anchors = [facts.get("NetIncomeLoss", {}).get(bucket)]
            anchors = [r for r in anchors if r is not None]
        anchor = max(anchors, key=lambda r: (r["end"], r["filed"])) if anchors else None
        period = (anchor["start"], anchor["end"]) if anchor else None
        def signature(row):
            return sorted((r["start"], r["end"], r["filed"], r["accession"] or "", r.get("weight", 1))
                          for r in row.get("components", [row]))
        def get(tags, *, on=None):
            names = (tags,) if isinstance(tags, str) else tags
            candidates = []
            for tag in names:
                if on is not None:
                    candidates.extend(r for r in facts.get(tag, {}).get("history", [])
                                      if r["start"] is None and r["end"] == on
                                      and (r["value"] >= 0 or tag == "StockholdersEquity"))
                else:
                    row = facts.get(tag, {}).get(bucket)
                    if row and period == (row["start"], row["end"]) and signature(row) == signature(anchor):
                        candidates.append(row)
            if not candidates or any(r["accession"] is None and not r.get("components") for r in candidates):
                return None
            if any(r["value"] != candidates[0]["value"] for r in candidates):
                return None
            return candidates[0]["value"]
        values = {}
        def emit(name, operands, operation, *, reason="MISSING_OR_INCOMPARABLE_REPORTED_INPUT", valid=True):
            if not valid or any(v is None for v in operands):
                values[name] = {"status": "UNAVAILABLE", "reason": reason}
                return
            try:
                result = operation(*operands)
            except (ZeroDivisionError, OverflowError):
                result = None
            values[name] = ({"status": "AVAILABLE", "value": result} if result is not None and isfinite(result)
                            else {"status": "UNAVAILABLE", "reason": "NONPOSITIVE_DENOMINATOR_OR_NONFINITE_RESULT"})
        def ratio(a, b):
            return a/b if b > 0 else None
        end = period[1] if period else ""
        opening = (date.fromisoformat(period[0])-timedelta(days=1)).isoformat() if period else ""
        revenue, net, operating = get(_REVENUE[:3]), get("NetIncomeLoss"), get("OperatingIncomeLoss")
        cfo, capex = get("NetCashProvidedByUsedInOperatingActivities"), get("PaymentsToAcquirePropertyPlantAndEquipment")
        gross = get("GrossProfit")
        cost = get(("CostOfRevenue", "CostOfGoodsAndServicesSold"))
        if gross is None and revenue is not None and cost is not None and cost >= 0:
            gross = revenue-cost
        assets, equity = get("Assets", on=end), get("StockholdersEquity", on=end)
        prior_assets, prior_equity = get("Assets", on=opening), get("StockholdersEquity", on=opening)
        debt_parts = [get(tag, on=end) for tag in ("LongTermDebtCurrent", "LongTermDebtNoncurrent", "ShortTermBorrowings")]
        old_debt = [get(tag, on=opening) for tag in ("LongTermDebtCurrent", "LongTermDebtNoncurrent", "ShortTermBorrowings")]
        debt = sum(debt_parts) if all(v is not None and v >= 0 for v in debt_parts) else None
        prior_debt = sum(old_debt) if all(v is not None and v >= 0 for v in old_debt) else None
        cash, prior_cash = get("CashAndCashEquivalentsAtCarryingValue", on=end), get("CashAndCashEquivalentsAtCarryingValue", on=opening)
        da = get(_DA)
        ebitda = operating+da if operating is not None and da is not None and da >= 0 else None
        fcf = cfo-capex if cfo is not None and capex is not None and capex >= 0 else None
        emit("gross_margin", [gross, revenue], ratio)
        emit("operating_margin", [operating, revenue], ratio)
        emit("net_margin", [net, revenue], ratio)
        emit("free_cash_flow", [fcf], lambda x: x)
        emit("operating_cash_flow_to_net_income", [cfo, net], ratio)
        emit("accruals_to_average_assets", [net, cfo, assets, prior_assets], lambda n, c, a, p: ratio(n-c, (a+p)/2))
        for name, closing, beginning in (("roe", equity, prior_equity), ("roa", assets, prior_assets)):
            emit(name, [net, closing, beginning], lambda n, c, p: ratio(n, (c+p)/2),
                 valid=bucket != "quarter", reason="ANNUAL_OR_TTM_AND_OPENING_BALANCE_REQUIRED")
        tax = get("IncomeTaxExpenseBenefit")
        pretax = get("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest")
        tax_rate = tax/pretax if tax is not None and pretax is not None and pretax > 0 and 0 <= tax <= pretax else None
        emit("roic_accounting_proxy", [operating, tax_rate, equity, debt, cash, prior_equity, prior_debt, prior_cash],
             lambda op, t, e, d, c, pe, pd, pc: ratio(op*(1-t), ((e+d-c)+(pe+pd-pc))/2),
             valid=bucket != "quarter", reason="COMPLETE_CAPITAL_BALANCES_AND_VALID_EFFECTIVE_TAX_RATE_REQUIRED")
        emit("debt_to_equity", [debt, equity], ratio, reason="COMPLETE_REPORTED_DEBT_AND_EQUITY_REQUIRED")
        emit("liabilities_to_assets", [get("Liabilities", on=end), assets], ratio)
        emit("current_ratio", [get("AssetsCurrent", on=end), get("LiabilitiesCurrent", on=end)], ratio)
        emit("cash_ratio", [cash, get("LiabilitiesCurrent", on=end)], ratio)
        emit("interest_coverage", [operating, get("InterestExpense")], ratio)
        emit("operating_cash_flow_to_debt", [cfo, debt], ratio, reason="COMPLETE_REPORTED_DEBT_AND_COMPARABLE_CASH_FLOW_REQUIRED")
        emit("debt_to_ebitda", [debt, ebitda], ratio, valid=bucket != "quarter", reason="ANNUAL_OR_TTM_REQUIRED")
        for name, tags, current in (("revenue_growth_yoy", _REVENUE[:3], revenue), ("net_income_growth_yoy", ("NetIncomeLoss",), net)):
            priors = []
            if period:
                for tag in tags:
                    for row in facts.get(tag, {}).get("ttm_history" if bucket == "ttm" else "history", []):
                        if (row["start"] is not None and abs(_days(row)-_days(anchor)) <= 7
                                and all(r["accession"] is not None for r in row.get("components", [row]))
                                and 350 <= (date.fromisoformat(end)-date.fromisoformat(row["end"])).days <= 380):
                            priors.append(row["value"])
            prior = priors[0] if priors and all(v == priors[0] for v in priors) else None
            emit(name, [current, prior], lambda c, p: c/p-1 if p > 0 else None)
        annual = bucket in {"annual", "ttm"}
        emit("pe", [market_cap, net], ratio, valid=annual, reason="VERIFIED_COMMON_EQUITY_VALUATION_AND_ANNUAL_OR_TTM_REQUIRED")
        emit("pb", [market_cap, equity], ratio, reason="VERIFIED_COMMON_EQUITY_VALUATION_REQUIRED")
        emit("ps", [market_cap, revenue], ratio, valid=annual, reason="VERIFIED_VALUATION_AND_ANNUAL_OR_TTM_REQUIRED")
        emit("fcf_yield", [fcf, market_cap], ratio, valid=annual, reason="VERIFIED_VALUATION_AND_ANNUAL_OR_TTM_REQUIRED")
        emit("ev_to_sales", [ev, revenue], ratio, valid=annual, reason="COMPLETE_REVIEWED_ENTERPRISE_ADJUSTMENTS_REQUIRED")
        emit("ev_to_ebitda", [ev, ebitda], ratio, valid=annual, reason="COMPLETE_REVIEWED_ENTERPRISE_ADJUSTMENTS_REQUIRED")
        output[bucket] = {"period_start": period[0] if period else None, "period_end": end or None, "metrics": values}
    forecast = market.get("forward_eps") if market else None
    forward = market["price"]["value"]/forecast["value"] if forecast and forecast["value"] > 0 else None
    report = {"schema": "atlaspm_fundamental_research_v1", "symbol": symbol, "cik": cik, "as_of": as_of,
            "status": "RESEARCH_ONLY", "facts_sha256": _digest(facts),
            "valuation_sha256": _digest(market) if market else None,
            "market_cap": market_cap, "enterprise_value": ev,
            "forward_pe": {"status": "AVAILABLE", "value": forward} if forward is not None else {
                "status": "UNAVAILABLE", "reason": "REVIEWED_POSITIVE_NEXT_TWELVE_MONTH_DILUTED_EPS_REQUIRED"},
            "periods": output, "publication_time_verified": False, "point_in_time_verified": False,
            "approved_for_model_training": False, "approved_for_backtest": False,
            "live_execution_enabled": False, "broker_order_submission_enabled": False}
    report["comparisons"] = relative_valuation(report, valuation=market, peers=peers, history=valuation_history)
    report["filing_lineage"] = [{"accession": accession, "filed": filed, "form": form}
        for accession, filed, form in sorted({(row["accession"] or "", row["filed"], row["form"])
            for definition in facts.values() for row in definition.get("history", [])})]
    report["period_issues"] = {tag: definition["ttm_unavailable_reason"] for tag, definition in facts.items()
                               if "ttm_unavailable_reason" in definition}
    return report


VALUATION_METRICS = ("pe", "pb", "ps", "ev_to_sales", "ev_to_ebitda", "fcf_yield")


def relative_valuation(report, *, valuation=None, peers=None, history=None):
    """Dated, reviewed comparisons; no inferred industry membership or history."""
    from statistics import median
    import re
    cutoff = _time(report["as_of"])
    industry = valuation.get("industry") if valuation else None
    validated = {}
    fields = {"symbol", "cik", "industry", "industry_as_of", "as_of", "reviewed", "source_ref",
              "currency", "basis", "metrics", "valuation_inputs_sha256"}
    for name, rows in (("peers", peers), ("history", history)):
        if rows is None:
            rows = []
        if not isinstance(rows, list) or len(rows) > 2000:
            raise ValueError("Invalid fundamental comparison budget")
        seen, accepted = set(), []
        for row in rows:
            if (not isinstance(row, dict) or set(row) != fields or row["reviewed"] is not True
                    or row["currency"] != "USD" or row["basis"] != "ttm_common_equity"
                    or not isinstance(row["symbol"], str) or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", row["symbol"])
                    or not isinstance(row["cik"], str) or not re.fullmatch(r"[0-9]{10}", row["cik"])
                    or not isinstance(row["industry"], str) or not 1 <= len(row["industry"]) <= 128
                    or not isinstance(row["source_ref"], str) or not 1 <= len(row["source_ref"]) <= 256
                    or not isinstance(row["valuation_inputs_sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", row["valuation_inputs_sha256"])
                    or not isinstance(row["metrics"], dict) or not row["metrics"]
                    or set(row["metrics"]) - set(VALUATION_METRICS)):
                raise ValueError("Invalid reviewed valuation comparison")
            stamp = _time(row["as_of"])
            if stamp > cutoff or _time(row["industry_as_of"]) > stamp:
                raise ValueError("Future valuation or industry evidence")
            for metric, value in row["metrics"].items():
                _number(value, metric)
            key = row["cik"] if name == "peers" else stamp.date().isoformat()
            if key in seen:
                raise ValueError("Duplicate comparison issuer or historical day")
            seen.add(key)
            if name == "history":
                if (row["symbol"], row["cik"]) != (report["symbol"], report["cik"]):
                    raise ValueError("Historical valuation identity mismatch")
                if stamp == cutoff:
                    continue
            elif (row["cik"] == report["cik"] or (cutoff-stamp).days > 31
                  or industry is None or row["industry"] != industry["classification"]):
                continue
            accepted.append(row)
        validated[name] = accepted
    result = {}
    for metric in VALUATION_METRICS:
        current = report["periods"]["ttm"]["metrics"][metric]
        detail = {}
        for name, minimum in (("peers", 3), ("history", 20)):
            values = [row["metrics"][metric] for row in validated[name] if metric in row["metrics"]
                      and (metric == "fcf_yield" or row["metrics"][metric] > 0)]
            if current["status"] != "AVAILABLE" or len(values) < minimum:
                detail[name] = {"status": "UNAVAILABLE", "reason": "CURRENT_VALUATION_OR_SUFFICIENT_COMPARABLE_OBSERVATIONS_REQUIRED",
                                "observations": len(values), "required": minimum}
                continue
            value = current["value"]
            center = median(values)
            detail[name] = {"status": "AVAILABLE", "observations": len(values), "median": center,
                            "midrank_percentile": (sum(x < value for x in values)+.5*sum(x == value for x in values))/len(values)}
            if name == "peers":
                detail[name]["relative_to_median"] = value/center-1 if center != 0 else None
        result[metric] = detail
    return {"basis": "ttm_common_equity", "industry": industry["classification"] if industry else None,
            "inputs_sha256": _digest(validated), "metrics": result,
            "review_status": "operator_reviewed_not_independently_certified"}


def once(*, symbol, cik, gateway=DEFAULT_GATEWAY, writer=ingest, valuation=None, peers=None, valuation_history=None):
    import re
    if not isinstance(cik,str) or not re.fullmatch(r"[0-9]{10}",cik) or int(cik)==0:
        raise ValueError("Reviewed nonzero CIK required")
    response=gateway.fetch("sec",f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json")
    facts=extract(response.data(),cik=cik,as_of=response.fetched_at)
    if not facts:
        return 0
    evidence = research(facts, symbol=symbol, cik=cik, as_of=response.fetched_at, valuation=valuation,
                        peers=peers, valuation_history=valuation_history)
    evidence["source"] = response.evidence()
    evidence["same_period_ratios"] = ratios(facts)
    ttl = 2592000
    if valuation is not None:
        ttl = min(ttl, int((_time(valuation["price"]["as_of"])+timedelta(days=5)-_time(response.fetched_at)).total_seconds()))
        if ttl <= 0:
            raise ValueError("Valuation evidence already expired at ingestion")
    # Receipt timestamps must not make each poll look like a new accounting
    # revision. Weekly renewal keeps unchanged facts available within their
    # 30-day retention without accumulating one copy per polling minute.
    revision = _digest([symbol, cik, facts, valuation, peers, valuation_history,
                        _time(response.fetched_at).date().toordinal() // 7])
    return writer(provider="sec",text=json.dumps(evidence,sort_keys=True,allow_nan=False),
                  symbols=[symbol],received_at=response.fetched_at,ttl=ttl,
                  source_revision=revision)


def main():
    from argparse import ArgumentParser
    from pathlib import Path
    from atlaspm.data.api_gateway import _strict_json
    from atlaspm.data.market_db import private_path
    parser = ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--companyfacts", type=Path)
    source.add_argument("--fetch-sec", action="store_true", help="Fetch current official CompanyFacts through existing gateway")
    parser.add_argument("--ingest", action="store_true", help="Feed fetched SEC numerical research to the existing local AI inbox")
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--cik", required=True)
    parser.add_argument("--as-of", help="Offset-aware research cutoff; same-day filings excluded")
    parser.add_argument("--valuation", type=Path)
    parser.add_argument("--peers", type=Path)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    def read(path, limit, *, collection=False):
        with private_path(path, exists=True).open("rb") as handle:
            raw = handle.read(limit+1)
        if len(raw) > limit:
            raise ValueError("Fundamental input exceeds byte budget")
        # Wrap lists to retain duplicate-key/nonfinite JSON rejection.
        parsed = _strict_json(b'{"rows":'+raw+b'}')["rows"] if collection else _strict_json(raw)
        return parsed
    if args.fetch_sec and args.as_of or not args.fetch_sec and not args.as_of:
        parser.error("Local files require --as-of; --fetch-sec uses its actual receipt timestamp")
    if args.ingest and not args.fetch_sec:
        parser.error("Unverified local files cannot enter the SEC provider inbox")
    kwargs = {"valuation": read(args.valuation, 65536) if args.valuation else None,
              "peers": read(args.peers, 4*1024**2, collection=True) if args.peers else None,
              "valuation_history": read(args.history, 4*1024**2, collection=True) if args.history else None}
    if args.fetch_sec:
        captured = []
        def writer(**item):
            captured.append(json.loads(item["text"]))
            return ingest(**item) if args.ingest else 0
        added = once(symbol=args.symbol, cik=args.cik, writer=writer, **kwargs)
        if not captured:
            raise ValueError("No eligible reported SEC facts")
        report = captured[0]
        report["inbox_evidence_added"] = added
    else:
        data = read(args.companyfacts, 32*1024**2)
        facts = extract(data, cik=args.cik, as_of=args.as_of)
        report = research(facts, symbol=args.symbol, cik=args.cik, as_of=args.as_of, **kwargs)
        report["source"] = {"delivery": "local_file_unverified", "companyfacts_sha256": _digest(data)}
        report["selected_facts"] = facts
    destination = private_path(args.output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2)
    print(json.dumps({"status": "RESEARCH_ONLY", "output": str(args.output), "live_execution_enabled": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
