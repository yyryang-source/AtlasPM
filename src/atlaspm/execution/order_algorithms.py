"""Bounded equity execution policies used by the existing paper OMS.

MATCH consumes one explicitly synthetic point-in-time quote. It estimates one
child fill; the OMS remains the only accounting/risk/state-machine authority.
No network, broker route, trained fill-probability claim or future volume use.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_FLOOR
from math import sqrt
from hashlib import sha256
import json
import re

from atlaspm.engine.contracts import finite_number, object_map, timestamp


KINDS = frozenset({"LIMIT", "MARKET", "STOP", "STOP_LIMIT", "TWAP", "VWAP", "BRACKET_EXIT"})
_BASE = {"type", "start_at", "end_at", "max_child_quantity", "participation_rate",
         "impact_bps_at_full_participation", "fee_per_unit", "max_quote_age_seconds"}


def _value(value, field, low=0, high=1e12, positive=False):
    return finite_number(value, field, minimum=low, maximum=high, strict_minimum=positive,
                         invalid_message=f"EXECUTION_INVALID_{field}")


def _whole(value, field, low=1, high=1_000_000):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"EXECUTION_INTEGER_{field}")
    return value


def validate_execution_policy(leg):
    """Validate optional policy, including dated ex-ante VWAP volume weights."""
    if "execution" not in leg:
        return None
    if leg.get("action") not in {"BUY_EQUITY", "SELL_EQUITY"}:
        raise ValueError("EXECUTION_POLICY_REQUIRES_EQUITY_LEG")
    policy = object_map(leg["execution"], "execution")
    kind = policy.get("type")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("EXECUTION_UNKNOWN_TYPE")
    fields = set(_BASE)
    if kind in {"STOP", "STOP_LIMIT", "BRACKET_EXIT"}:
        fields.add("stop_price")
    if kind == "BRACKET_EXIT":
        fields.add("take_profit_price")
    if kind in {"TWAP", "VWAP"}:
        fields.add("slices")
    if kind == "VWAP":
        fields.update({"volume_profile", "profile_available_at", "profile_evidence_sha256"})
    if set(policy) != fields:
        raise ValueError("EXECUTION_POLICY_FIELDS")
    start = timestamp(policy["start_at"], "execution.start_at")
    end = timestamp(policy["end_at"], "execution.end_at")
    if not 0 < (end - start).total_seconds() <= 86400:
        raise ValueError("EXECUTION_WINDOW_MUST_BE_WITHIN_ONE_DAY")
    _whole(policy["max_child_quantity"], "max_child_quantity")
    _value(policy["participation_rate"], "participation_rate", high=1, positive=True)
    _value(policy["impact_bps_at_full_participation"], "impact_bps", high=500)
    _value(policy["fee_per_unit"], "fee_per_unit", high=100)
    _value(policy["max_quote_age_seconds"], "max_quote_age_seconds", high=60, positive=True)
    cap = _value(leg.get("limit_price"), "limit_price", positive=True)
    shares = _whole(leg.get("shares"), "shares")
    fee = _value(leg.get("fee", 0), "approved_fee")
    if Decimal(str(policy["fee_per_unit"])) * shares > Decimal(str(fee)):
        raise ValueError("EXECUTION_FEE_EXCEEDS_APPROVED_BUDGET")
    if "stop_price" in policy:
        stop = _value(policy["stop_price"], "stop_price", positive=True)
        if (leg["action"] == "BUY_EQUITY" and stop > cap
                or leg["action"] == "SELL_EQUITY" and stop < cap):
            raise ValueError("EXECUTION_STOP_OUTSIDE_PRICE_PROTECTION")
    if kind == "BRACKET_EXIT":
        target = _value(policy["take_profit_price"], "take_profit_price", positive=True)
        if leg["action"] != "SELL_EQUITY" or target <= stop:
            raise ValueError("EXECUTION_BRACKET_REQUIRES_LONG_EXIT_AND_ORDERED_PRICES")
    if "slices" in policy:
        count = _whole(policy["slices"], "slices", high=1000)
    if kind == "VWAP":
        weights = policy["volume_profile"]
        if not isinstance(weights, list) or len(weights) != count:
            raise ValueError("EXECUTION_VOLUME_PROFILE_LENGTH")
        values = [_value(w, "profile_weight", high=1) for w in weights]
        if abs(sum(values) - 1) > 1e-10:
            raise ValueError("EXECUTION_VOLUME_PROFILE_MUST_SUM_TO_ONE")
        if timestamp(policy["profile_available_at"], "profile_available_at") > start:
            raise ValueError("EXECUTION_FUTURE_VOLUME_PROFILE")
        digest = policy["profile_evidence_sha256"]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("EXECUTION_VOLUME_PROFILE_EVIDENCE_REQUIRED")
    return dict(policy)


def initial_execution_state(leg):
    policy = validate_execution_policy(leg)
    if policy is None:
        return None
    return {"policy": policy, "triggered": False, "selected_exit": None,
            "last_quote_at": None, "last_cumulative_volume": None,
            "last_quote_id": None, "last_quote": None, "observations": 0,
            "child_fills": 0, "effective_limit": leg["limit_price"],
            "max_quantity": leg["shares"], "canceled_sibling": None,
            "in_window_baseline": False, "quote_digests": {}}


def reduce_execution_order(leg, order, change):
    """An accepted reduction/tighter limit cannot increase the approved risk."""
    execution = order.get("execution_state")
    if execution is None or set(change) != {"quantity", "limit_price"}:
        raise ValueError("EXECUTION_AMEND_CONTRACT")
    quantity = _whole(change["quantity"], "amended_quantity")
    price = _value(change["limit_price"], "amended_limit", positive=True)
    prior = execution["effective_limit"]
    if (quantity > execution["max_quantity"] or quantity <= order["filled_quantity"]
            or leg["action"] == "BUY_EQUITY" and price > prior
            or leg["action"] == "SELL_EQUITY" and price < prior):
        raise ValueError("EXECUTION_AMEND_REQUIRES_REDUCED_RISK")
    execution["max_quantity"] = quantity
    execution["effective_limit"] = price
    order["requested_quantity"] = quantity


def match_execution_order(leg, order, quote, at: datetime):
    """Return a conservative synthetic taker fill, or an explicit no-fill reason.

    Each quote must have a strictly later observation time. Reusing an identical
    quote produces no additional liquidity, even under another event ID. Displayed
    contra size and incremental observed tape volume bound every child. Resting
    queue fills are not invented. Schedules use only ex-ante weights and time.
    """
    state = order.get("execution_state")
    if state is None:
        raise ValueError("EXECUTION_MATCH_REQUIRES_POLICY")
    policy = state["policy"]
    q = object_map(quote, "quote")
    expected = {"quote_id", "identifier", "observed_at", "bid", "ask", "bid_size", "ask_size",
                "last_price", "cumulative_volume", "source", "source_evidence_sha256"}
    if set(q) != expected or q["identifier"] != leg["identifier"] or q["source"] != "synthetic":
        raise ValueError("EXECUTION_QUOTE_IDENTITY_OR_SYNTHETIC_SOURCE")
    if not isinstance(q["quote_id"], str) or not 1 <= len(q["quote_id"]) <= 160:
        raise ValueError("EXECUTION_QUOTE_ID_REQUIRED")
    if not isinstance(q["source_evidence_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", q["source_evidence_sha256"]):
        raise ValueError("EXECUTION_QUOTE_EVIDENCE_REQUIRED")
    observed = timestamp(q["observed_at"], "quote.observed_at")
    age = (at - observed).total_seconds()
    if not 0 <= age <= policy["max_quote_age_seconds"]:
        raise ValueError("EXECUTION_QUOTE_FUTURE_OR_STALE")
    bid = _value(q["bid"], "bid", positive=True)
    ask = _value(q["ask"], "ask", positive=True)
    last = _value(q["last_price"], "last_price", positive=True)
    if ask < bid:
        raise ValueError("EXECUTION_CROSSED_QUOTE")
    _whole(q["bid_size"], "bid_size", low=0, high=1_000_000_000)
    _whole(q["ask_size"], "ask_size", low=0, high=1_000_000_000)
    volume = _whole(q["cumulative_volume"], "cumulative_volume", low=0, high=10**12)
    quote_digest = sha256(json.dumps(q, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    if q["quote_id"] in state["quote_digests"]:
        if quote_digest != state["quote_digests"][q["quote_id"]]:
            raise ValueError("EXECUTION_CONFLICTING_QUOTE_ID")
        return {"filled": False, "reason": "QUOTE_ALREADY_CONSUMED"}
    if state["last_quote_at"] is not None:
        if observed <= timestamp(state["last_quote_at"], "prior_quote"):
            raise ValueError("EXECUTION_NONMONOTONIC_QUOTE")
        if volume < state["last_cumulative_volume"]:
            raise ValueError("EXECUTION_CUMULATIVE_VOLUME_DECREASED")
    start = timestamp(policy["start_at"], "start_at")
    end = timestamp(policy["end_at"], "end_at")
    previous_volume = state["last_cumulative_volume"]
    if len(state["quote_digests"]) >= 10000:
        raise ValueError("EXECUTION_QUOTE_BUDGET_EXHAUSTED")
    state["quote_digests"][q["quote_id"]] = quote_digest
    state.update(last_quote_at=observed.isoformat(), last_cumulative_volume=volume,
                 last_quote_id=q["quote_id"], last_quote=dict(q), observations=state["observations"] + 1)
    if observed < start or at < start:
        return {"filled": False, "reason": "BEFORE_START"}
    if at >= end:
        return {"filled": False, "reason": "WINDOW_EXPIRED"}
    buy = leg["action"] == "BUY_EQUITY"
    kind = policy["type"]
    if kind in {"STOP", "STOP_LIMIT", "BRACKET_EXIT"}:
        crossed = last >= policy["stop_price"] if buy else last <= policy["stop_price"]
        if crossed:
            state["triggered"] = True
        if kind != "BRACKET_EXIT" and not state["triggered"]:
            # A dormant stop still observes volume, but never consumes the
            # tape from before its execution window on a later trigger.
            state["in_window_baseline"] = True
            return {"filled": False, "reason": "STOP_NOT_TRIGGERED"}
    if not state["in_window_baseline"] or previous_volume is None:
        state["in_window_baseline"] = True
        return {"filled": False, "reason": "VOLUME_BASELINE_REQUIRED"}
    volume_delta = volume - previous_volume
    branch = state["selected_exit"]
    if kind == "BRACKET_EXIT":
        if branch is None:
            branch = "stop_loss" if state["triggered"] else "take_profit" if bid >= policy["take_profit_price"] else None
        if branch is None:
            return {"filled": False, "reason": "BRACKET_NOT_TRIGGERED"}
        if branch == "take_profit" and bid < policy["take_profit_price"]:
            return {"filled": False, "reason": "TAKE_PROFIT_NOT_MARKETABLE"}
    target = state["max_quantity"]
    slice_index = None
    if kind in {"TWAP", "VWAP"}:
        fraction = (at - start).total_seconds() / (end - start).total_seconds()
        slice_index = min(policy["slices"] - 1, int(fraction * policy["slices"]))
        weights = ([Decimal(1) / policy["slices"]] * policy["slices"] if kind == "TWAP"
                   else [Decimal(str(x)) for x in policy["volume_profile"]])
        # Last slice releases the exact residual; floating point never creates shares.
        if slice_index != policy["slices"] - 1:
            target = int((Decimal(target) * sum(weights[:slice_index+1])).to_integral_value(rounding=ROUND_FLOOR))
    released = max(0, target - int(order["filled_quantity"]))
    capacity = int((Decimal(volume_delta) * Decimal(str(policy["participation_rate"]))).to_integral_value(rounding=ROUND_FLOOR))
    quantity = min(released, capacity, policy["max_child_quantity"], q["ask_size" if buy else "bid_size"])
    if quantity <= 0:
        return {"filled": False, "reason": "SCHEDULE_OR_LIQUIDITY_CAPACITY_ZERO", "slice_index": slice_index}
    impact = policy["impact_bps_at_full_participation"] / 10000 * sqrt(quantity / volume_delta)
    touch = ask if buy else bid
    price = touch * (1 + impact if buy else 1 - impact)
    limit = state["effective_limit"]
    if kind == "BRACKET_EXIT" and branch == "take_profit":
        limit = max(limit, policy["take_profit_price"])
    if buy and price > limit or not buy and price < limit:
        return {"filled": False, "reason": "PRICE_PROTECTION", "estimated_impact_bps": impact * 10000}
    fee = float(Decimal(quantity) * Decimal(str(policy["fee_per_unit"])))
    if state["child_fills"] >= 1000:
        raise ValueError("EXECUTION_CHILD_BUDGET_EXHAUSTED")
    state["child_fills"] += 1
    if kind == "BRACKET_EXIT":
        state["selected_exit"] = branch
        state["canceled_sibling"] = "take_profit" if branch == "stop_loss" else "stop_loss"
    midpoint = (bid + ask) / 2
    return {"filled": True, "quantity": quantity, "price": price, "fee": fee,
            "slice_index": slice_index, "child_index": state["child_fills"],
            "selected_exit": state["selected_exit"], "observed_volume_delta": volume_delta,
            "estimated_impact_bps": impact * 10000,
            "estimated_slippage_bps_from_mid": abs(price / midpoint - 1) * 10000,
            "capacity_fill_fraction": quantity / released,
            "fill_probability": None, "fill_probability_status": "NO_CALIBRATED_MODEL",
            "source_authenticity_verified": False}
