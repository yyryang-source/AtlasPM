"""Synthetic session replay: cash by default, optional assumed margin. No broker permissions."""
from __future__ import annotations

import argparse
import json
from datetime import date
from math import floor, isclose
from pathlib import Path

from atlaspm.engine.contracts import finite, timestamp, validate_candidates
from atlaspm.execution.oms_controls import chain_audit_events, post_fill_risk_snapshot


def replay(payload, *, _reviewed_context=None):
    if _reviewed_context is not None:
        from atlaspm.research.reviewed_backtest import ReviewedReplayContext
        if type(_reviewed_context) is not ReviewedReplayContext:
            raise ValueError("REVIEWED_REPLAY_CONTEXT_REQUIRED")
        _reviewed_context.verify_payload(payload)
    elif payload.get("mode") != "synthetic" or payload.get("synthetic_fixture") is not True:
        raise ValueError("REAL_HISTORY_NOT_APPROVED")
    candidate_validator=validate_candidates if _reviewed_context is None else _reviewed_context.validate_candidates
    cash = initial = finite(payload["initial_cash"], "initial_cash", minimum=0.01)
    fee = finite(payload.get("fee_bps", 5), "fee_bps", minimum=0) / 10000
    slip = finite(payload.get("slippage_bps", 5), "slippage_bps", minimum=0) / 10000
    reserve = finite(payload.get("cash_reserve", .1), "cash_reserve", minimum=0)
    top = payload.get("top_k", 2)
    cadence = payload.get("rebalance_sessions", 5)
    lag = payload.get("settlement_sessions", 1)
    if fee + slip >= .1 or reserve >= 1:
        raise ValueError("INVALID_COST_OR_RESERVE")
    for value in (top, cadence, lag):
        if type(value) is not int or value < 1:
            raise ValueError("INVALID_INTEGER_CONFIGURATION")
    missing_policy=payload.get("missing_signal_policy","reject")
    if missing_policy not in ("reject","hold"):
        raise ValueError("INVALID_MISSING_SIGNAL_POLICY")
    margin=None
    if "margin_policy" in payload:
        from atlaspm.engine.replay_funding import MarginFunding
        margin=MarginFunding.from_policy(payload["margin_policy"])
        if reserve!=0 or payload.get("optimizer") is not None:
            raise ValueError("SYNTHETIC_MARGIN_REQUIRES_ZERO_RESERVE_AND_RANK_WEIGHTS")
        if payload.get("risk_policy") is None:
            raise ValueError("SYNTHETIC_MARGIN_REQUIRES_RISK_POLICY")
    reduction=payload.get("deleverage_policy")
    reduction_target=None
    if reduction is not None:
        if not margin or not isinstance(reduction,dict) or set(reduction)!={"target_gross"}:
            raise ValueError("DELEVERAGE_REQUIRES_SYNTHETIC_MARGIN")
        reduction_target=finite(reduction["target_gross"],"deleverage_target_gross",minimum=0)
    reducing=False
    reduction_audit=[]
    lifecycle=payload.get("position_lifecycle")
    position_scope=False
    trailing=None
    thesis_floor=None
    if lifecycle is not None:
        required={"stop_loss","take_profit","max_holding_sessions"}
        if (margin or not isinstance(lifecycle,dict) or not required<=set(lifecycle)
                or set(lifecycle)-required-{"exit_scope","trailing_stop","thesis_score_floor"}
                or payload.get("risk_policy") is None):
            raise ValueError("INVALID_CASH_POSITION_LIFECYCLE")
        stop=finite(lifecycle["stop_loss"],"stop_loss",minimum=.000001)
        profit=finite(lifecycle["take_profit"],"take_profit",minimum=.000001)
        max_hold=lifecycle["max_holding_sessions"]
        if stop>=1 or type(max_hold) is not int or not 1<=max_hold<=252:
            raise ValueError("INVALID_POSITION_EXIT_POLICY")
        scope=lifecycle.get("exit_scope","account")
        if scope not in ("account","position"):
            raise ValueError("INVALID_POSITION_EXIT_SCOPE")
        position_scope=scope=="position"
        if not position_scope and ("trailing_stop" in lifecycle or "thesis_score_floor" in lifecycle):
            raise ValueError("INDEPENDENT_POSITION_EXIT_SCOPE_REQUIRED")
        if "trailing_stop" in lifecycle:
            trailing=finite(lifecycle["trailing_stop"],"trailing_stop",minimum=.000001)
            if trailing>=1:
                raise ValueError("INVALID_TRAILING_STOP")
        if "thesis_score_floor" in lifecycle:
            thesis_floor=finite(lifecycle["thesis_score_floor"],"thesis_score_floor")
    entry_marks={}
    high_marks={}
    # A position exit remains latched for the remainder of the replay.
    position_exits={}
    lifecycle_audit=[]
    risk_policy=payload.get("risk_policy")
    risk_events=[]
    halted=False
    if risk_policy is not None:
        if not isinstance(risk_policy,dict) or set(risk_policy)-{"max_drawdown","max_gross_leverage","equity_shock","max_stress_loss_fraction"}:
            raise ValueError("INVALID_REPLAY_RISK_POLICY")
        drawdown_limit=finite(risk_policy.get("max_drawdown",.25),"max_drawdown",minimum=0)
        gross_limit=finite(risk_policy.get("max_gross_leverage",1.),"max_gross_leverage",minimum=0)
        shock=finite(risk_policy.get("equity_shock",.2),"equity_shock",minimum=0)
        stress_limit=finite(risk_policy.get("max_stress_loss_fraction",.25),"max_stress_loss_fraction",minimum=0)
        if not 0<drawdown_limit<=1 or not 0<gross_limit<=(margin.initial_gross_cap if margin else 1) or shock>1 or stress_limit>1:
            raise ValueError("INVALID_REPLAY_RISK_LIMIT")
        if margin and margin.target_gross>gross_limit:
            raise ValueError("MARGIN_TARGET_EXCEEDS_RISK_CAP")
        if reduction_target is not None and (reduction_target>=min(gross_limit,margin.target_gross)
                or reduction_target*shock>stress_limit):
            raise ValueError("DELEVERAGE_TARGET_MUST_REDUCE_RISK")
    sessions = payload["sessions"]
    if not isinstance(sessions, list) or len(sessions) < 2:
        raise ValueError("REQUIRES_TWO_SESSIONS")
    actions = None
    if any("events" in row for row in sessions):
        if _reviewed_context is None:
            raise ValueError("REVIEWED_EVENT_EVIDENCE_REQUIRED")
        from atlaspm.engine.replay_events import ActionLedger
        actions = ActionLedger(sessions)
    holdings, pending, curve, trades = {}, [], [], []
    targets = None
    history, allocations, orders = [], [], []
    policy = payload.get("execution_policy")
    if policy is not None:
        if not isinstance(policy, dict):
            raise ValueError("INVALID_EXECUTION_POLICY")
        from atlaspm.engine.replay_execution import execute_order
    prior_volume = {}
    def submit(s, side, qty, mark, budget, day):
        if s not in prior_volume:
            raise ValueError("MISSING_PRIOR_SESSION_VOLUME")
        order = execute_order(s, side, qty, mark, budget, prior_volume[s], policy,
                              fee, slip, f"{'SYN' if _reviewed_context is None else 'REVIEWED'}-{len(orders)+1}", str(day))
        if side == "BUY" and not margin and risk_policy is not None:
            unit = order["price"]*(1+fee)
            allowed = bounded_cash_quantity(order["filled"], mark, unit)
            if allowed < order["filled"]:
                # execute_order is pure. Do not append a candidate fill that
                # violates the independent account limit. Keep the original
                # requested quantity/impact and constrain its funding instead.
                order = execute_order(s, side, qty, mark, min(budget, allowed*unit), prior_volume[s], policy,
                                      fee, slip, order["order_id"], str(day))
                order["pretrade_risk_quantity_cap"] = allowed
        orders.append(order)
        return order
    optimizer = payload.get("optimizer")
    if optimizer is not None:
        if not isinstance(optimizer, dict):
            raise ValueError("OPTIMIZER_CONFIG_MUST_BE_OBJECT")
        from atlaspm.engine.replay_allocation import rolling_target
        optimizer = dict(optimizer)
        if "min_cash_fraction" in optimizer and optimizer["min_cash_fraction"] != reserve:
            raise ValueError("CASH_RESERVE_CONFIGURATION_MISMATCH")
        optimizer["min_cash_fraction"] = reserve
    prior_day = prior_close = None
    prior_prices = {}
    prior_holdings = {}
    prior_equity = peak = initial
    total_cost = 0.
    def liability():
        return margin.liability if margin else 0.
    def marked_gross(marks):
        return sum(q*marks[s] for s,q in holdings.items())
    def bounded_cash_quantity(qty, mark, unit):
        # Recompute after every prior sell/buy, including its actual costs.
        # G + q*p <= L*(E - q*(unit-p)), for gross and stress independently.
        # Sales and protective exits never pass through this admission gate.
        limit = min(gross_limit, stress_limit/shock) if shock else gross_limit
        gross = marked_gross(op)
        equity = cash+sum(v for _,v in pending)+gross
        capacity = max(0., limit*equity-gross)
        allowed = min(qty, max(0, floor(capacity/(mark+limit*(unit-mark)))))
        # Known transaction costs must also fit the remaining drawdown budget.
        # Recompute against the historical peak after earlier child fills;
        # even a zero-cost buy is refused if the account is already below it.
        drawdown_budget = equity-peak*(1-drawdown_limit)
        if drawdown_budget < 0:
            return 0
        cost = unit-mark
        if cost > 0:
            allowed = min(allowed, max(0, floor(drawdown_budget/cost)))
        return allowed
    for i, row in enumerate(sessions):
        day = date.fromisoformat(row["date"])
        opening = timestamp(row["open_at"], "open_at")
        closing = timestamp(row["close_at"], "close_at")
        if not opening < closing or opening.date() != day or closing.date() != day:
            raise ValueError("INVALID_SESSION_TIMESTAMPS")
        if prior_day is not None and (day <= prior_day or opening <= prior_close):
            raise ValueError("SESSION_ORDER_OR_DUPLICATE")
        if _reviewed_context is None and row.get("source") != "synthetic":
            raise ValueError("UNVERIFIED_MARK_SOURCE")
        op = {s: finite(v, "open", minimum=.000001) for s,v in row["open"].items()}
        cl = {s: finite(v, "close", minimum=.000001) for s,v in row["close"].items()}
        action_pnl = 0.
        if actions:
            action_pnl = actions.apply(row, holdings=holdings, prior_holdings=prior_holdings,
                prior_prices=prior_prices, prior_volume=prior_volume, entry_marks=entry_marks,
                high_marks=high_marks, targets=targets, pending=pending)
        if not op or set(op) != set(cl) or not set(holdings) <= set(op):
            raise ValueError("MISSING_MARK_OR_UNSUPPORTED_CORPORATE_ACTION")
        financing_today=margin.accrue((day-prior_day).days) if margin and prior_day is not None else 0.
        cash += sum(amount for due, amount in pending if due <= i)
        pending = [(due, amount) for due, amount in pending if due > i]
        if margin:
            cash=margin.repay(cash)
        opening_equity = cash + sum(v for _,v in pending) + marked_gross(op)-liability()
        if margin:
            if opening_equity<=0:
                raise ValueError("SYNTHETIC_MARGIN_INSOLVENCY_AT_OPEN")
            gross=marked_gross(op)
            breaches=[]
            if margin.snapshot(gross,opening_equity)["maintenance_breach"]:
                breaches.append("ASSUMED_MAINTENANCE_BREACH")
            if gross/opening_equity>gross_limit+1e-8:
                breaches.append("REPLAY_GROSS_LIMIT")
            if gross*shock/opening_equity>stress_limit+1e-8:
                breaches.append("REPLAY_STRESS_LIMIT")
            if 1-opening_equity/peak>drawdown_limit:
                breaches.append("REPLAY_DRAWDOWN_LIMIT")
            if breaches:
                recoverable={"REPLAY_GROSS_LIMIT","REPLAY_STRESS_LIMIT"}
                if reduction_target is not None and set(breaches)<=recoverable and not halted:
                    reducing=True
                else:
                    halted=True
                risk_events.append({"date":str(day),"timestamp":row["open_at"],
                    "kind":"SYNTHETIC_OPEN_MARGIN_RISK_CHECK","breaches":breaches,
                    "halt_latched":halted,"remaining_positions":dict(holdings),
                    **({"deleverage_latched":reducing} if reduction_target is not None else {})})
            if halted:
                targets=(str(prior_day),prior_close,{}) if holdings else None
        # Opt-in continuous cash lifecycle: recheck gap risk before any
        # new buy, rather than relying solely on the prior close.
        if lifecycle is not None:
            if opening_equity<=0:
                raise ValueError("NONPOSITIVE_OPENING_EQUITY")
            current_gross=marked_gross(op)/opening_equity
            gap_breach=(current_gross>gross_limit+1e-8 or
                        current_gross*shock>stress_limit+1e-8 or
                        1-opening_equity/peak>drawdown_limit)
            if gap_breach:
                halted=True
                lifecycle_audit.append({"date":str(day),"kind":"OPEN_RISK_HALT"})
            if halted:
                targets=(str(prior_day),prior_close,{}) if holdings else None
            elif targets is not None:
                target_gross=sum(targets[2].values())
                if target_gross>gross_limit+1e-8 or target_gross*shock>stress_limit+1e-8:
                    targets=None
                    lifecycle_audit.append({"date":str(day),"kind":"TARGET_RISK_BLOCK"})
        reduction_only=reducing and not halted
        reduction_desired=None
        if reduction_only:
            from atlaspm.engine.replay_funding import reduction_quantities
            k=slip+fee+(.05 if policy is not None else 0.)
            reduction_desired=reduction_quantities(holdings,op,equity=opening_equity,
                                target_gross=reduction_target,adverse_cost_ratio=k)
            targets=(str(prior_day),prior_close,{}) if holdings else None
        exit_only=position_scope and not halted and bool(set(position_exits)&set(holdings))
        if exit_only:
            targets=(str(prior_day),prior_close,{})
        cost_today = 0.
        if targets is not None:
            signal_day, signal_close, weights = targets
            if not signal_close < opening or not set(weights) <= set(op):
                raise ValueError("TARGET_NOT_AVAILABLE_OR_MISSING_EXECUTION_MARK")
            desired = {s: floor(opening_equity*w/op[s]) for s,w in weights.items()}
            if reduction_only:
                desired=reduction_desired
            if exit_only:
                # An exit is not a rebalance: preserve other quantities.
                desired={s:q for s,q in holdings.items() if s not in position_exits}
            for s in sorted(set(holdings) | set(desired)):
                qty = max(0, holdings.get(s,0)-desired.get(s,0))
                if qty:
                    if policy is not None:
                        order = submit(s, "SELL", qty, op[s], 0, day)
                        qty = order["filled"]
                        if not qty:
                            if position_scope and s in position_exits:
                                lifecycle_audit.append({"date":str(day),"symbol":s,
                                    "kind":"POSITION_EXIT_UNFILLED","remaining_shares":holdings[s],
                                    "trigger_date":position_exits[s]["date"]})
                            continue
                        cost = order["cost"]
                    else:
                        cost = qty*op[s]*(slip + (1-slip)*fee)
                    notional = qty*op[s]
                    pending.append((i+lag, notional-cost))
                    holdings[s] -= qty
                    if lifecycle is not None and not holdings[s]:
                        entry_marks.pop(s,None)
                        high_marks.pop(s,None)
                        if actions:
                            actions.income.pop(s, None)
                    if position_scope and s in position_exits:
                        lifecycle_audit.append({"date":str(day),"symbol":s,
                            "kind":"POSITION_EXIT_FILLED" if not holdings[s] else "POSITION_EXIT_PARTIAL",
                            "remaining_shares":holdings[s],"trigger_date":position_exits[s]["date"]})
                    cost_today += cost
                    trades.append(dict(date=str(day), signal_date=signal_day, symbol=s, side="SELL", shares=qty, reference_price=op[s], cost=cost))
            for s in sorted(desired):
                unit = op[s]*(1+slip)*(1+fee)
                budget=max(0,cash-opening_equity*reserve)
                if margin:
                    # Worst allowed execution impact is 500 bps, plus base slip/fee.
                    k=(1+slip+(.05 if policy is not None else 0))*(1+fee)-1
                    budget=margin.buy_budget(cash=cash,pending=sum(v for _,v in pending),
                        gross=marked_gross(op),equity=opening_equity-cost_today,
                        adverse_cost_ratio=k,gross_limit=gross_limit)
                qty = min(max(0, desired[s]-holdings.get(s,0)), max(0, floor(budget/unit)))
                if policy is not None:
                    requested = max(0, desired[s]-holdings.get(s,0))
                    if requested:
                        order = submit(s, "BUY", requested, op[s], budget, day)
                        qty = order["filled"]
                        unit = order["price"]*(1+fee)
                if not margin and risk_policy is not None and policy is None:
                    qty = bounded_cash_quantity(qty, op[s], unit)
                if qty:
                    cash=margin.pay_purchase(cash,qty*unit) if margin else cash-qty*unit
                    if lifecycle is not None:
                        old_qty=holdings.get(s,0)
                        if not old_qty:
                            entry_marks[s]=(i,op[s])
                            if position_scope:
                                high_marks[s]=op[s]
                        elif position_scope:
                            start,mark=entry_marks[s]
                            entry_marks[s]=(start,(old_qty*mark+qty*op[s])/(old_qty+qty))
                            if actions:
                                actions.income[s] = actions.income.get(s, 0.) * old_qty / (old_qty + qty)
                    holdings[s] = holdings.get(s,0)+qty
                    cost = qty*(unit-op[s])
                    cost_today += cost
                    trades.append(dict(date=str(day), signal_date=signal_day, symbol=s, side="BUY", shares=qty, reference_price=op[s], cost=cost))
            holdings = {s:q for s,q in holdings.items() if q}
            after = cash+sum(v for _,v in pending)+marked_gross(op)-liability()
            if cash < -1e-8 or not isclose(after, opening_equity-cost_today, abs_tol=1e-7):
                raise ValueError("LEDGER_RECONCILIATION_FAILED")
        if reduction_only:
            after=opening_equity-cost_today
            reduction_audit.append({"date":str(day),"opening_gross":sum(q*op[s] for s,q in prior_holdings.items()),
                "target_gross":reduction_target,"post_fill_gross_to_equity":marked_gross(op)/after,
                "target_met":marked_gross(op)<=reduction_target*after+1e-8,
                "remaining_positions":dict(holdings),"settled_repayment_only":True})
        targets = None
        overnight = sum(q*(op[s]-prior_prices[s]) for s,q in prior_holdings.items()) if i else 0.
        intraday = sum(q*(cl[s]-op[s]) for s,q in holdings.items())
        equity = cash+sum(v for _,v in pending)+marked_gross(cl)-liability()
        if margin and equity<=0:
            raise ValueError("SYNTHETIC_MARGIN_INSOLVENCY_AT_CLOSE")
        if not isclose(equity-prior_equity, overnight+intraday+action_pnl-cost_today-financing_today, abs_tol=1e-7):
            raise ValueError("DAILY_ATTRIBUTION_FAILED")
        peak = max(peak,equity)
        total_cost += cost_today
        curve.append(dict(date=str(day), equity=equity, settled_cash=cash,
                          unsettled_cash=sum(v for _,v in pending), holdings=dict(holdings),
                          daily_return=equity/prior_equity-1, drawdown=equity/peak-1,
                          overnight_pnl=overnight, intraday_pnl=intraday, trade_cost=cost_today))
        if actions and (row.get("events") or actions.receipts.get(i)):
            curve[-1].update(corporate_action_pnl=action_pnl, event_cash_settled=actions.receipts.get(i, []))
        if margin:
            curve[-1].update(financing_interest_today=financing_today,**margin.snapshot(marked_gross(cl),equity))
        if policy is not None:
            raw_volume = row.get("volume")
            if not isinstance(raw_volume, dict) or set(raw_volume) != set(cl):
                raise ValueError("MISSING_COMPLETED_SESSION_VOLUME")
            prior_volume = {s:finite(v,"volume",minimum=0) for s,v in raw_volume.items()}
        history.append((str(day), cl))
        observed_candidates=None
        if position_scope and thesis_floor is not None and not halted:
            raw=row.get("signals",[])
            observed_candidates=[] if raw==[] else candidate_validator(raw,as_of=closing,max_age_seconds=86400)
            if any(c.symbol not in cl for c in observed_candidates):
                raise ValueError("SIGNAL_MARK_MISSING")
        if risk_policy is not None:
            positions=[{"type":"equity","market_value":q*cl[s],"gross_notional":q*cl[s]}
                       for s,q in sorted(holdings.items())]
            snapshot=post_fill_risk_snapshot(positions,marked_net_liquidation=equity,
                settled_cash=cash,unsettled_payable=0.,margin_debt=margin.principal if margin else 0.,account_type="margin" if margin else "cash",
                max_gross_leverage=gross_limit,max_stress_loss_fraction=stress_limit,
                equity_decline_fraction=shock,treasury_decline_fraction=0.)
            breaches=list(snapshot["breaches"])
            if margin and margin.snapshot(marked_gross(cl),equity)["maintenance_breach"]:
                breaches.append("ASSUMED_MAINTENANCE_BREACH")
            if 1-equity/peak>drawdown_limit:
                breaches.append("REPLAY_DRAWDOWN_LIMIT")
            if lifecycle is not None:
                scores={c.symbol:c.score for c in observed_candidates or []}
                for symbol,(start,mark) in entry_marks.items():
                    if symbol not in holdings or (position_scope and symbol in position_exits):
                        continue
                    income = actions.income.get(symbol, 0.) if actions else 0.
                    change=(cl[symbol]+income)/mark-1
                    reason=("POSITION_STOP" if change<=-stop else "POSITION_TAKE_PROFIT" if change>=profit else
                            "POSITION_TIME_LIMIT" if i-start+1>=max_hold else None)
                    if position_scope:
                        high_marks[symbol]=max(high_marks[symbol],cl[symbol])
                        if reason is None and trailing is not None and cl[symbol]/high_marks[symbol]-1<=-trailing:
                            reason="POSITION_TRAILING_STOP"
                        if reason is None and thesis_floor is not None and not halted:
                            if symbol not in scores:
                                reason="POSITION_THESIS_MISSING"
                            elif scores[symbol]<=thesis_floor:
                                reason="POSITION_THESIS_INVALIDATED"
                    if reason:
                        event={"date":str(day),"symbol":symbol,"kind":reason,
                               "reference_mark":mark,"mark_return":change}
                        if position_scope:
                            position_exits[symbol]=event
                        else:
                            breaches.append(reason+":"+symbol)
                        lifecycle_audit.append(event)
                # Account-wide breaches still dominate all local exits.
            if breaches:
                recoverable={"POST_FILL_GROSS_LEVERAGE_EXCEEDS_BUDGET","POST_FILL_STRESS_LOSS_EXCEEDS_BUDGET"}
                if reduction_target is not None and set(breaches)<=recoverable and not halted:
                    reducing=True
                else:
                    halted=True
            risk_events.append({"date":str(day),"timestamp":row["close_at"],
                "kind":"SYNTHETIC_CLOSE_RISK_CHECK" if _reviewed_context is None else "REVIEWED_CLOSE_RISK_CHECK","breaches":breaches,
                "halt_latched":halted,"gross_to_equity":snapshot["gross_to_net_liquidation"],
                "stress_loss_fraction":snapshot["conservative_stress_loss_fraction"],
                "drawdown":equity/peak-1,"remaining_positions":dict(holdings),
                "next_open_action":"SELL_ONLY" if halted and holdings else "NO_NEW_RISK" if halted else
                    "DELEVERAGE_ONLY" if reducing else "NORMAL",
                **({"deleverage_latched":reducing} if reduction_target is not None else {})})
            if halted and holdings:
                # No new buys after a breach. Retry any residual shares next
                # open under the existing execution/participation constraints.
                targets=(str(day),closing,{})
        pending_position_exit=position_scope and bool(set(position_exits)&set(holdings))
        if pending_position_exit and not halted:
            targets=(str(day),closing,{})
        if (not halted and not reducing and not pending_position_exit and i % cadence == 0
                and not (missing_policy=="hold" and row.get("signals")==[])):
            candidates = (observed_candidates if observed_candidates is not None else
                          candidate_validator(row["signals"], as_of=closing, max_age_seconds=86400))
            if position_scope:
                candidates=[c for c in candidates if c.symbol not in position_exits
                            and (thesis_floor is None or c.score>thesis_floor)]
            if not all(c.symbol in cl for c in candidates):
                raise ValueError("SIGNAL_MARK_MISSING")
            chosen = sorted(candidates,key=lambda c:(-c.score,c.symbol))[:top]
            if not chosen:
                # No qualifying fresh entry. Do not synthesize zero targets.
                pass
            elif optimizer is None:
                targets = (str(day), closing, {c.symbol:(margin.target_gross if margin else 1-reserve)/len(chosen) for c in chosen})
            else:
                # Retain held names in the optimization universe; no silent discard.
                selected = [c for c in candidates if c in chosen or c.symbol in holdings]
                result = rolling_target(selected, history, holdings, cash,
                                        sum(v for _,v in pending), optimizer, as_of=closing.isoformat())
                if result is not None:
                    allocations.append(dict(signal_date=str(day), **result))
                    targets = (str(day), closing, result["weights"])
        prior_day, prior_close, prior_prices, prior_equity = day, closing, cl, equity
        prior_holdings = dict(holdings)
        if actions:
            prior_prices = dict(cl)
    risk_chain,risk_root=chain_audit_events(risk_events) if risk_policy is not None else ([],None)
    return dict(research_only=True, live_execution_enabled=False,
                approved_for_model_training=False, historical_security_identity_verified=False,
                broker_order_submission_enabled=False, execution_model="synthetic_next_open_assumed_margin" if margin else "synthetic_next_open_cash_only" if _reviewed_context is None else "reviewed_next_open_cash_simulation",
                curve=curve, trades=trades, allocations=allocations, orders=orders, total_cost=total_cost,
                total_return=prior_equity/initial-1, max_drawdown=min(p["drawdown"] for p in curve),
                unexecuted_final_signal=targets is not None,
                risk_halt_latched=halted,risk_audit=risk_chain,risk_audit_root=risk_root,
                remaining_positions_after_halt=dict(holdings) if halted else {},
                **({"position_lifecycle_audit":lifecycle_audit} if lifecycle is not None else {}),
                **({"position_exit_latches":position_exits,
                    "remaining_position_exits":{s:q for s,q in holdings.items() if s in position_exits},
                    "position_reentry_enabled":False} if position_scope else {}),
                **({"deleverage_latched":reducing,"deleverage_audit":reduction_audit,
                    "automatic_rerisk_enabled":False,"broker_margin_verified":False,
                    "remaining_deleverage_positions":dict(holdings) if reducing and not halted else {}}
                   if reduction_target is not None else {}),
                **(actions.report() if actions else {}),
                **(margin.totals() if margin else {}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(json.loads(args.file.read_text(encoding="utf-8"))), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
