"""Shared, exact synthetic identity/mark contract for an unheld long equity.

The content hash detects mutation; it authenticates no provider or broker.
Evidence is supplied explicitly, never inferred from a symbol or model signal.
A validated template has zero inventory and is NOT an account position.
"""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import re
from typing import Any, Mapping

from atlaspm.engine.contracts import finite, object_map, timestamp
from atlaspm.execution.oms_controls import canonical_bytes

SCHEMA = "atlaspm_synthetic_equity_entry_v1"
FIELDS = {"schema", "synthetic_fixture", "identifier", "security_id", "sector", "currency",
          "source", "identity_available_at", "observed_at", "available_at", "mark_price",
          "identity_reference", "mark_reference", "evidence_sha256"}


def entry_digest(contract: Mapping[str, Any]) -> str:
    """Unsigned content integrity only; callers must still validate every field."""
    return sha256(canonical_bytes({k: v for k, v in contract.items() if k != "evidence_sha256"})).hexdigest()


def validate_entry(contract: Any, *, identifier: str, as_of: Any,
                   max_age_seconds: float) -> dict[str, Any]:
    data = deepcopy(object_map(contract, "new_position"))
    if set(data) != FIELDS or data["schema"] != SCHEMA or data["synthetic_fixture"] is not True:
        raise ValueError("NEW_EQUITY_EXPLICIT_SYNTHETIC_CONTRACT_REQUIRED")
    if (not isinstance(identifier, str) or re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", identifier) is None
            or data["identifier"] != identifier or data["security_id"] != f"SYN:{identifier}"
            or data["source"] != "synthetic" or data["currency"] != "USD"):
        raise ValueError("NEW_EQUITY_EXACT_SYNTHETIC_IDENTITY_REQUIRED")
    for field in ("sector", "identity_reference", "mark_reference"):
        if not isinstance(data[field], str) or not data[field].strip() or len(data[field]) > 256:
            raise ValueError("NEW_EQUITY_IDENTITY_AND_MARK_EVIDENCE_REQUIRED")
    if data["evidence_sha256"] != entry_digest(data):
        raise ValueError("NEW_EQUITY_EVIDENCE_DIGEST_MISMATCH")
    price = finite(data["mark_price"], "new_position.mark_price", minimum=0.000001)
    identity_at = timestamp(data["identity_available_at"], "identity_available_at")
    observed = timestamp(data["observed_at"], "observed_at")
    available = timestamp(data["available_at"], "available_at")
    at = timestamp(as_of, "new_position.as_of") if isinstance(as_of, str) else as_of
    age = (at - observed).total_seconds()
    if not identity_at <= observed <= available <= at or age > max_age_seconds:
        raise ValueError("NEW_EQUITY_MARK_STALE_OR_FUTURE")
    return {"type": "equity", "identifier": identifier, "shares": 0,
            "mark_price": price, "mark_source": "synthetic", "mark_age_seconds": age,
            "security_id": data["security_id"], "sector": data["sector"], "entry_contract": data}


def validate_entry_scope(ledger: Mapping[str, Any], plan: Mapping[str, Any], account: Mapping[str, Any]) -> None:
    for document in (ledger, plan):
        if document.get("mode") != "synthetic" or document.get("synthetic_fixture") is not True:
            raise ValueError("NEW_EQUITY_REQUIRES_EXPLICIT_OFFLINE_SYNTHETIC_SCOPE")
        if document.get("live_execution_enabled", False) is not False or document.get("broker_order_submission_enabled", False) is not False:
            raise ValueError("NEW_EQUITY_LIVE_AUTHORITY_FORBIDDEN")
    if account["account_type"] != "cash" or plan.get("allow_margin_borrowing", False) is not False:
        raise ValueError("NEW_EQUITY_CASH_ONLY_NO_BORROWING")


def validate_entry_portfolio_limits(value: Any, *, equity_sectors: Mapping[str, str | None]) -> dict[str, Any]:
    """Bind explicit existing/new equity sector assignments to the new-entry plan."""
    limits = deepcopy(object_map(value, "entry_portfolio_limits"))
    if set(limits) != {"max_name_weight", "min_cash_fraction", "sector_limits", "equity_sectors"}:
        raise ValueError("NEW_EQUITY_PORTFOLIO_LIMITS_CONTRACT")
    sectors = object_map(limits["equity_sectors"], "equity_sectors")
    if set(sectors) != set(equity_sectors) or any(
            not isinstance(s, str) or not s.strip() or len(s) > 256 for s in sectors.values()):
        raise ValueError("NEW_EQUITY_PORTFOLIO_SECTOR_SCOPE")
    if any(sector is not None and sectors[symbol] != sector for symbol, sector in equity_sectors.items()):
        raise ValueError("NEW_EQUITY_PORTFOLIO_SECTOR_IDENTITY_MISMATCH")
    for field in ("max_name_weight", "min_cash_fraction"):
        limit = finite(limits[field], field, minimum=0)
        if limit > 1 or field == "max_name_weight" and limit == 0:
            raise ValueError("NEW_EQUITY_INVALID_PORTFOLIO_LIMIT")
    caps = object_map(limits["sector_limits"], "sector_limits")
    for sector, cap in caps.items():
        if not isinstance(sector, str) or not sector.strip() or len(sector) > 256 or finite(cap, "sector_limit", minimum=0) > 1:
            raise ValueError("NEW_EQUITY_INVALID_SECTOR_LIMIT")
    return limits


def entry_portfolio_risk(limits: Mapping[str, Any], positions: list[dict[str, Any]], *,
                         net_liquidation: float, cash: float, payable: float) -> dict[str, Any]:
    """Evaluate actual projected marked exposure and spendable cash after fees."""
    if net_liquidation <= 0:
        return {"breaches": ["NEW_EQUITY_NONPOSITIVE_EQUITY"]}
    names, sectors = {}, {}
    for position in positions:
        if position["type"] != "equity":
            continue
        symbol, value = position["identifier"], position["market_value"]
        names[symbol] = names.get(symbol, 0) + value/net_liquidation
        if symbol not in limits["equity_sectors"]:
            raise ValueError("NEW_EQUITY_PORTFOLIO_SECTOR_SCOPE_UNAVAILABLE:" + symbol)
        sector = limits["equity_sectors"][symbol]
        sectors[sector] = sectors.get(sector, 0) + value/net_liquidation
    reserve = (cash-payable)/net_liquidation
    breaches = []
    if any(w > limits["max_name_weight"] + 1e-8 for w in names.values()):
        breaches.append("NEW_EQUITY_NAME_WEIGHT_LIMIT")
    if any(w > limits["sector_limits"].get(s, 1) + 1e-8 for s, w in sectors.items()):
        breaches.append("NEW_EQUITY_SECTOR_WEIGHT_LIMIT")
    if reserve < limits["min_cash_fraction"] - 1e-8:
        breaches.append("NEW_EQUITY_CASH_RESERVE_LIMIT")
    return {"name_weights": names, "sector_weights": sectors,
            "spendable_cash_fraction": reserve, "breaches": breaches}
