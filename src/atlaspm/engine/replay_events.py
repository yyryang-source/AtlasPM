"""Dated, independently evidenced events for the reviewed cash replay kernel.

An entitlement uses shares held through the preceding close. No unadjusted
mark is rewritten in the input history or future action used to select a name.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from math import gcd

from atlaspm.data.hf_stock5m_security_master_v53 import SYMBOL, TOKEN
from atlaspm.engine.contracts import finite, timestamp
from atlaspm.execution.oms_controls import chain_audit_events

TERMINAL = frozenset({"DELISTING", "CASH_MERGER"})
_BASE = {"event_id", "security_id", "kind", "effective_date", "available_at"}
_CASH = {"currency", "cash_per_share", "cash_available_at"}
_FIELDS = {
    "LISTING": set(),
    "TICKER_CHANGE": {"old_symbol", "new_symbol"},
    "SPLIT": {"new_shares", "old_shares"},
    "CASH_DIVIDEND": _CASH,
    "CASH_MERGER": _CASH,
    "DELISTING": _CASH,
}


def event_role(event):
    return "delistings" if event["kind"] in TERMINAL else "corporate_actions"


def _terms(event, opening):
    kind = event["kind"]
    cash = _CASH if kind == "SPLIT" and "cash_per_share" in event else set()
    if not isinstance(kind, str) or kind not in _FIELDS or set(event) != _BASE | _FIELDS[kind] | cash:
        raise ValueError("REVIEWED_EVENT_UNSUPPORTED_TERMS")
    if timestamp(event["available_at"], "event.available_at") >= opening:
        raise ValueError("REVIEWED_EVENT_NOT_KNOWN_BEFORE_OPEN")
    if kind == "SPLIT":
        new, old = event["new_shares"], event["old_shares"]
        if (any(type(n) is not int or not 1 <= n <= 100000 for n in (new, old))
                or new == old or gcd(new, old) != 1 or (old == 1 and cash)):
            raise ValueError("REVIEWED_EVENT_INVALID_SPLIT_RATIO")
    if "cash_per_share" in event:
        amount = finite(event["cash_per_share"], "cash_per_share", minimum=0)
        if (amount > 1e9 or (amount == 0 and kind != "DELISTING") or event["currency"] != "USD"
                or timestamp(event["cash_available_at"], "event.cash_available_at") < opening):
            raise ValueError("REVIEWED_EVENT_INVALID_CASH_TERMS")


def validate_events(payload):
    """Require every day to match the exact listing history, including exits."""
    events = payload.get("events", [])
    ids = set(payload["sectors"])
    sessions = payload["sessions"]
    if not isinstance(events, list) or len(events) > len(ids) * len(sessions):
        raise ValueError("REVIEWED_EVENT_BUDGET")
    openings = {row["date"]: timestamp(row["open_at"], "open_at") for row in sessions}
    seen, listings = set(), set()
    by_day = defaultdict(dict)
    for event in events:
        if not isinstance(event, dict) or not _BASE <= event.keys():
            raise ValueError("REVIEWED_EVENT_SCHEMA")
        key, sid, day = event["event_id"], event["security_id"], event["effective_date"]
        if (not isinstance(key, str) or not TOKEN.fullmatch(key) or key in seen
                or not isinstance(sid, str) or sid not in ids
                or not isinstance(day, str) or day not in openings or sid in by_day[day]):
            raise ValueError("REVIEWED_EVENT_DUPLICATE_OR_OUT_OF_SCOPE")
        _terms(event, openings[day])
        if event["kind"] == "LISTING":
            if sid in listings or day == sessions[0]["date"]:
                raise ValueError("REVIEWED_EVENT_DUPLICATE_OR_INITIAL_LISTING")
            listings.add(sid)
        seen.add(key)
        by_day[day][sid] = event

    active = ids - listings
    aliases = {}
    named = any("symbol" in a for row in sessions for a in row["assets"])
    for row in sessions:
        for sid, event in by_day[row["date"]].items():
            kind = event["kind"]
            if kind == "LISTING":
                active.add(sid)
            elif sid not in active:
                raise ValueError("REVIEWED_EVENT_OUTSIDE_LISTING_LIFETIME")
            elif kind in TERMINAL:
                if row is sessions[0]:
                    raise ValueError("REVIEWED_EVENT_MISSING_LAST_TRADE")
                active.remove(sid)
            elif kind == "TICKER_CHANGE":
                if (sid not in aliases or event["old_symbol"] != aliases[sid]
                        or event["new_symbol"] == aliases[sid]):
                    raise ValueError("REVIEWED_EVENT_RENAME_HISTORY")
                aliases[sid] = event["new_symbol"]
        assets = row["assets"]
        if len(assets) != len(active) or {a["security_id"] for a in assets} != active:
            raise ValueError("REVIEWED_BACKTEST_FIXED_UNIVERSE_COVERAGE_OR_EVENT_MISMATCH")
        if named:
            symbols = set()
            for asset in assets:
                sid, symbol = asset["security_id"], asset.get("symbol")
                if (not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol) or symbol in symbols
                        or aliases.setdefault(sid, symbol) != symbol):
                    raise ValueError("REVIEWED_EVENT_TICKER_IDENTITY_CONFLICT")
                symbols.add(symbol)


class ActionLedger:
    """Apply only today's terms before the open, using the kernel's cash queue."""

    def __init__(self, sessions):
        self.openings = [timestamp(s["open_at"], "open_at") for s in sessions]
        self.days = [s["date"] for s in sessions]
        self.audit = []
        self.income = {}  # Per remaining share, used for economic stop returns.
        self.receipts = defaultdict(list)

    def apply(self, row, *, holdings, prior_holdings, prior_prices, prior_volume,
              entry_marks, high_marks, targets, pending):
        pnl = 0.
        for event in row.get("events", []):
            kind, sid = event["kind"], event["security_id"]
            qty = holdings.get(sid, 0)
            amount = effect = 0.
            record = {**event, "shares_before": qty}
            if kind == "SPLIT":
                new, old = event["new_shares"], event["old_shares"]
                ratio = new / old
                if sid in prior_volume:
                    prior_volume[sid] = finite(prior_volume[sid] * ratio, "split_volume")
                if qty:
                    shares, remainder = divmod(qty * new, old)
                    if shares > 2**53 - 1:
                        raise ValueError("REVIEWED_EVENT_SHARE_PRECISION")
                    if remainder and "cash_per_share" not in event:
                        raise ValueError("REVIEWED_EVENT_FRACTIONAL_CASH_TERMS_REQUIRED")
                    amount = remainder / old * event.get("cash_per_share", 0.)
                    # Only adjust copies of the previous close and holding for
                    # attribution. A fraction sold for cash has its own P&L.
                    prior_prices[sid] /= ratio
                    effect = amount - remainder / old * prior_prices[sid]
                    if shares:
                        holdings[sid] = prior_holdings[sid] = shares
                        start, reference = entry_marks[sid]
                        entry_marks[sid] = (start, reference / ratio)
                        high_marks[sid] /= ratio
                        self.income[sid] = self.income.get(sid, 0.) / ratio
                    else:
                        self._remove(sid, holdings, prior_holdings, entry_marks, high_marks)
            elif kind == "CASH_DIVIDEND" and qty:
                amount = effect = qty * event["cash_per_share"]
                self.income[sid] = self.income.get(sid, 0.) + event["cash_per_share"]
            elif kind in TERMINAL:
                if qty:
                    amount = qty * event["cash_per_share"]
                    effect = amount - qty * prior_prices[sid]
                    self._remove(sid, holdings, prior_holdings, entry_marks, high_marks)
                if targets is not None and sid in targets[2]:
                    record["cancelled_target_weight"] = targets[2].pop(sid)
            if amount:
                due = bisect_left(self.openings, timestamp(event["cash_available_at"], "cash_available_at"))
                pending.append((due, amount))
                self.receipts[due].append({"event_id": event["event_id"], "amount": amount})
                record["settlement_open"] = self.days[due] if due < len(self.days) else None
            pnl += effect
            self.audit.append({**record, "shares_after": holdings.get(sid, 0),
                               "cash_entitlement": amount, "action_pnl": effect})
        return pnl

    def _remove(self, sid, holdings, prior_holdings, entry_marks, high_marks):
        for state in (holdings, prior_holdings, entry_marks, high_marks, self.income):
            state.pop(sid, None)

    def report(self):
        chain, root = chain_audit_events(self.audit)
        return {"event_audit": chain, "event_audit_root": root,
                "outstanding_event_cash": self.receipts.get(len(self.days), [])}
