"""Packaged synthetic acceptance data, never a production data fallback."""
from importlib.resources import files
import json

NAMES = frozenset({"unified_portfolio_synthetic.json", "institutional_batch_ledger.json",
                   "institutional_batch_plan.json", "paper_oms_events.json"})


def load(name="unified_portfolio_synthetic.json"):
    if name not in NAMES:
        raise ValueError("UNKNOWN_PACKAGED_SYNTHETIC_FIXTURE")
    raw = files(__package__).joinpath(name).read_bytes()
    if len(raw) > 1024 * 1024:
        raise ValueError("PACKAGED_FIXTURE_SIZE_LIMIT")
    data = json.loads(raw)
    if not isinstance(data, dict) or not (data.get("synthetic_fixture") is True or data.get("_synthetic_fixture")):
        raise ValueError("PACKAGED_SYNTHETIC_MARKER_REQUIRED")
    return data


def cash_entry():
    """Packaged two-stock universe with zero opening inventory and dated marks."""
    from atlaspm.execution.equity_entry import SCHEMA, entry_digest
    payload = load()
    payload["account"].update(positions=[], settled_cash=30000)
    payload["new_positions"] = {}
    for symbol, sector in (("AAA", "Technology"), ("BBB", "Healthcare")):
        record = {"schema": SCHEMA, "synthetic_fixture": True, "identifier": symbol,
                  "security_id": "SYN:"+symbol, "sector": sector, "currency": "USD",
                  "source": "synthetic", "mark_price": 100, "observed_at": payload["as_of"],
                  "available_at": payload["as_of"], "identity_available_at": "2026-11-20T20:00:00Z",
                  "identity_reference": "fixture-identity-"+symbol, "mark_reference": "fixture-close-"+symbol}
        record["evidence_sha256"] = entry_digest(record)
        payload["new_positions"][symbol] = record
    return payload
