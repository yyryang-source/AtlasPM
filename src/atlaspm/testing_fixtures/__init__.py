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
