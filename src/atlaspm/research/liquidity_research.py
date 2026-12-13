"""Descriptive liquidity observations from retained, bounded gateway pages.

No inferred aggressor, depth outside the delivered levels, full tape volume,
price impact forecast, alpha score or executable price certification.
"""
from collections import Counter
from datetime import timedelta

from atlaspm.data import unified
from atlaspm.data.market_db import DB_PATH
from atlaspm.data.microstructure import FLAGS, time_us, iso_us, _integer
from atlaspm.research.research_contract import contract
from atlaspm.research.training_registry import digest


def review(*, dataset, stream_id, as_of, after_id=0, limit=1000,
           database=DB_PATH, max_age_seconds=60, symbol=None):
    _integer(max_age_seconds, "RESEARCH_AGE_LIMIT", 1, 3600)
    page = unified.read_microstructure(dataset, stream_id=stream_id, as_of=as_of,
                                      after_id=after_id, limit=limit, database=database)
    scope, events, book = page["scope"], page["events"], page["book"]
    cutoff = time_us(as_of)
    quality = Counter(q for event in events for q in event["quality"])
    trades = [e for e in events if e["kind"] == "trade"]
    size = sum(e["data"]["size"] for e in trades)
    trade_metrics = {"observed_trade_count": len(trades), "observed_quantity": size,
                     "observed_vwap": sum(e["data"]["price"]*e["data"]["size"] for e in trades)/size if size else None,
                     "quantity_unit": scope["quantity_unit"], "price_unit": scope["price_unit"],
                     "scope": "returned_page_only_not_complete_market_tape"}
    retained_levels = book["bids"]+book["asks"]
    oldest_level = min((level["received_at_us"] for level in retained_levels), default=None)
    age = (cutoff-oldest_level)/1000000 if oldest_level is not None else None
    usable = bool(events and book["book_valid"] and age is not None and 0 <= age <= max_age_seconds)
    book_metrics = None
    if usable:
        bid, ask = book["bids"][0]["price"], book["asks"][0]["price"]
        midpoint = (bid+ask)/2
        bid_size = sum(level["size"] for level in book["bids"])
        ask_size = sum(level["size"] for level in book["asks"])
        total = bid_size+ask_size
        book_metrics = {"best_bid": bid, "best_ask": ask, "midpoint": midpoint,
                        "spread": ask-bid, "spread_bps": (ask-bid)/midpoint*10000,
                        "delivered_bid_quantity": bid_size, "delivered_ask_quantity": ask_size,
                        "delivered_depth_imbalance": (bid_size-ask_size)/total if total else None,
                        "bid_levels": len(book["bids"]), "ask_levels": len(book["asks"]),
                        "quote_receipt_age_seconds": age, "quantity_unit": scope["quantity_unit"],
                        "price_unit": scope["price_unit"], "executable": False}
    evidence = {item["sha256"]: item for item in book.get("evidence", [])} if usable else {}
    for event in events:
        sha = event["input_sha256"]
        prior = evidence.get(sha)
        if prior is None or time_us(prior["received_at"]) < time_us(event["stored_at"]):
            evidence[sha] = {"sha256": sha, "received_at": event["stored_at"],
                             "available_at": None, "source": scope["provider"],
                             "rights_status": event["rights_status"]}
    if len(evidence) > 32:
        raise ValueError("LIQUIDITY_RESEARCH_EVIDENCE_BUDGET_REDUCE_LIMIT")
    research = None
    if evidence:
        research = contract({"security_id": scope["security_id"], "asset_type": scope["asset_type"],
            "category": "risk", "kind": "objective", "source": scope["provider"],
            "model_version": "retained_liquidity_v1", "evidence": list(evidence.values()),
            "generated_at": iso_us(cutoff), "expires_at": iso_us(cutoff+int(timedelta(hours=1).total_seconds()*1e6)),
            "horizon_days": 1, "expected_return": None, "uncertainty_radius": None,
            "risk_factors": ["Operator-delivered capture; entitlement and identity are not independently verified",
                             "Collector sequence does not establish exchange completeness or executable liquidity"],
            "invalidation": ["Gap, disconnect, crossed book, absent snapshot or expired receipt"],
            "synthetic_fixture": scope["synthetic_fixture"]}, as_of=as_of)
    identity = None
    if symbol is not None:
        from atlaspm.research.liquidity_submission import identity_binding
        if scope["synthetic_fixture"] or scope["asset_type"] not in {"stock", "etf"}:
            raise ValueError("LIQUIDITY_SUBMISSION_REQUIRES_RETAINED_EQUITY_IDENTITY")
        identity = identity_binding(symbol=symbol, security_id=scope["security_id"], as_of=as_of)
    report = {**FLAGS, "schema": "atlaspm_liquidity_research_v1", "status": "DESCRIPTIVE_LIQUIDITY_REVIEW" if events else "NO_VISIBLE_OBSERVATIONS",
            "security_id": scope["security_id"], "conid": scope["conid"], "stream_id": stream_id,
            "asset_type": scope["asset_type"], "symbol": symbol, "identity_binding": identity,
            "query": {"dataset": dataset, "after_id": after_id, "limit": limit, "max_age_seconds": max_age_seconds},
            "oldest_trade_received_at": min((event["received_at"] for event in trades), default=None),
            "as_of": iso_us(cutoff), "synthetic_fixture": scope["synthetic_fixture"],
            "data_origin": "synthetic_fixture" if scope["synthetic_fixture"] else "operator_delivered_not_authenticated_live_wire",
            "trade_metrics": trade_metrics, "book_metrics": book_metrics,
            "book_unavailable_reason": None if usable else "NO_FRESH_VALID_RECONSTRUCTED_BOOK",
            "quality_counts": dict(quality), "has_more": page["has_more"], "next_after_id": page["next_after_id"],
            "page_rows": len(events), "input_sha256": sorted(evidence), "research_contract": research,
            "coverage_verified": False, "source_event_time_verified": False,
            "exchange_sequence_available": False, "direction": None, "expected_return": None}
    return {**report, "report_sha256": digest(report)}
