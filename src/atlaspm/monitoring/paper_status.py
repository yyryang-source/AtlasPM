"""Operational Paper status monitoring: close task, Gateway session, orders, reconciliation and follow-ups.

Reads only persisted state from ``local_data/rebalance/workbench.sqlite3`` plus an optional
live Gateway probe. Failures name the affected account hash or run ID, unverifiable balances
and orders are marked with their state and observation time, and end-of-day open orders or
reconciliation differences are listed as follow-ups that require an explicit owner.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path

from atlaspm.execution.ibkr_gateway import DEFAULT_GATEWAY_URL, GatewayHTTPError, require_private_output
from atlaspm.execution.ibkr_paper_orders import PAPER_ACCOUNT_PATTERN, PaperTransport
from atlaspm.execution.paper_order_journal import PaperJournal
from atlaspm.rebalance_workbench import RunStore, _json


TERMINAL = {"filled", "cancelled", "rejected", "expired"}
UNCERTAIN = {"unknown", "confirmation_required", "cancel_unknown"}
RUN_STATES = {"review": "待审核", "reviewed": "已审核", "blocked": "已拦截"}


def probe_gateway(url: str, account: str, ca_file: str | None = None) -> dict:
    """Observe the Gateway session and Paper account selection; never sends orders."""
    probed_at = datetime.now(timezone.utc).isoformat()
    try:
        transport = PaperTransport(url, ca_file=ca_file)
        auth = transport.get("/iserver/auth/status")
        session = transport.get("/iserver/accounts")
    except (OSError, ValueError, GatewayHTTPError) as exc:
        return {"state": "failure", "error": str(exc), "probed_at": probed_at}
    accounts = session.get("accounts") or []
    healthy = (auth.get("authenticated") is True and auth.get("connected") is True
               and session.get("isPaper") is True and account in accounts)
    return {"state": "ok" if healthy else "failure", "authenticated": auth.get("authenticated"),
            "connected": auth.get("connected"), "is_paper": session.get("isPaper"),
            "account_selected": account in accounts, "probed_at": probed_at}


def _session_closed(session: str, now: datetime) -> bool:
    day = date.fromisoformat(session)
    if now.date() != day:
        return now.date() > day
    try:
        from atlaspm.rebalance_workbench import exchange_window
        _, close = exchange_window(day)
    except ImportError:
        return False
    return now >= close


def paper_status_report(snapshot: dict, runs: list[dict], probe: dict | None = None,
                        *, now: datetime | None = None) -> dict:
    """Aggregate persisted Paper state into one monitoring report with explicit follow-ups."""
    observed = now or datetime.now(timezone.utc)
    failures: list[dict] = []
    unverifiable: list[dict] = []
    followups: list[dict] = []

    latest = runs[0] if runs else None  # RunStore.list() sorts by created DESC
    if latest is None:
        close_task = {"state": "missing", "run": None, "status": None, "created": None}
    else:
        close_task = {"state": "failure" if latest["status"] == "blocked" else
                      ("attention" if latest["status"] == "review" else "ok"),
                      "run": latest["id"], "status": RUN_STATES.get(latest["status"], latest["status"]),
                      "created": latest["created"]}
        if latest["status"] == "blocked":
            failures.append({"scope": "run", "account": None, "run": latest["id"],
                             "problem": "收盘任务被拦截，需要重新审核数据来源", "observed_at": latest["created"]})
    market_coverage = {"state": close_task["state"],
                       "detail": "收盘审计通过即覆盖已验证" if latest is not None else "尚无收盘任务记录"}

    gateway = probe if probe is not None else {"state": "unprobed", "detail": "未执行在线探测；仅报告持久化状态"}
    if gateway.get("state") == "failure":
        failures.append({"scope": "account", "account": gateway.get("account"), "run": None,
                         "problem": "Gateway 会话异常：" + gateway.get("error", "认证、连接或 Paper 账户校验未通过"),
                         "observed_at": gateway.get("probed_at")})

    for batch in snapshot["batches"]:
        account = batch["account_hash"][:12]
        owner = batch["followups"][-1]["owner"] if batch["followups"] else None
        closed = _session_closed(batch["session"], observed)
        for order in batch["orders"]:
            if order["state"] in TERMINAL | {"not_sent"}:
                continue
            mark = {"kind": "order", "client_id": order["client_id"], "symbol": order["symbol"],
                    "state": order["state"], "observed_at": order["last_event_at"] or batch["created_at"]}
            if order["state"] in UNCERTAIN:
                unverifiable.append(mark | {"run": batch["id"], "account": account})
                failures.append({"scope": "account", "account": account, "run": batch["id"],
                                 "problem": f"订单 {order['client_id'][:20]} 状态无法核实（{order['state']}）",
                                 "observed_at": mark["observed_at"]})
            if closed:
                followups.append({"run": batch["id"], "account": account, "kind": "open_order",
                                  "detail": f"{order['symbol']} {order['client_id'][:20]} 仍为 {order['state']}",
                                  "observed_at": mark["observed_at"], "owner": owner})
        reconciliation = batch["reconciliation"]
        if reconciliation is None:
            if any(order["state"] != "not_sent" for order in batch["orders"]):
                failures.append({"scope": "account", "account": account, "run": batch["id"],
                                 "problem": "已提交批次尚未开始对账", "observed_at": batch["created_at"]})
            continue
        if reconciliation["status"] == "matched":
            continue
        if reconciliation.get("cash_observed") is None or not reconciliation.get("fills_confirmed", False):
            unverifiable.append({"kind": "balance", "run": batch["id"], "account": account,
                                 "state": reconciliation["status"],
                                 "observed_at": reconciliation["observed_at"]})
        if reconciliation["status"] == "mismatch":
            followups.append({"run": batch["id"], "account": account, "kind": "reconciliation_difference",
                              "detail": json.dumps({"持仓差异": reconciliation["position_differences"],
                                                    "现金差额": reconciliation["cash_difference"]},
                                                   ensure_ascii=False),
                              "observed_at": reconciliation["observed_at"], "owner": owner})
            failures.append({"scope": "account", "account": account, "run": batch["id"],
                             "problem": "对账差异未消除", "observed_at": reconciliation["observed_at"]})
        elif reconciliation["status"] == "pending" and closed:
            followups.append({"run": batch["id"], "account": account, "kind": "reconciliation_difference",
                              "detail": "日终对账仍为 pending", "observed_at": reconciliation["observed_at"],
                              "owner": owner})

    if failures:
        state = "failure"
    elif followups or unverifiable or close_task["state"] == "attention":
        state = "attention"
    else:
        state = "ok"
    return {"generated_at": observed.isoformat(), "state": state, "close_task": close_task,
            "market_coverage": market_coverage, "gateway_session": gateway,
            "stopped_accounts": sorted(key[:12] for key, control in snapshot["controls"].items()
                                       if control["stopped"]),
            "failures": failures, "unverifiable": unverifiable, "followups": followups,
            "followups_unassigned": sum(1 for item in followups if not item["owner"])}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("report", "assign"))
    parser.add_argument("--db", type=Path, default=Path("local_data/rebalance/workbench.sqlite3"))
    parser.add_argument("--probe", action="store_true", help="Observe the live Gateway session")
    parser.add_argument("--account", help="DU Paper account required for the Gateway probe")
    parser.add_argument("--url", default=DEFAULT_GATEWAY_URL)
    parser.add_argument("--ca-file")
    parser.add_argument("--batch", help="Paper batch (run) ID receiving a follow-up owner")
    parser.add_argument("--owner", help="Explicit follow-up owner, 1 to 64 characters")
    parser.add_argument("--note", help="Optional follow-up note, at most 256 characters")
    parser.add_argument("--output", type=Path, help="Optional monitoring report under local_data")
    args = parser.parse_args()
    journal = PaperJournal(args.db)
    try:
        if args.action == "assign":
            if not args.batch or not args.owner:
                raise ValueError("Follow-up assignment requires --batch and --owner")
            result: dict = journal.followup(args.batch, args.owner, args.note)
            exit_code = 0
        else:
            probe = None
            if args.probe:
                if not args.account or not PAPER_ACCOUNT_PATTERN.fullmatch(args.account):
                    raise ValueError("Gateway probe requires a DU Paper account")
                probe = probe_gateway(args.url, args.account, ca_file=args.ca_file)
                probe["account"] = hashlib.sha256(args.account.encode()).hexdigest()[:12]
            result = paper_status_report(journal.status_snapshot(), RunStore(args.db).list(), probe)
            exit_code = 1 if result["state"] == "failure" else 0
        if args.output:
            output = require_private_output(args.output)
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("x", encoding="utf-8") as handle:
                handle.write(_json(result) + "\n")
        print(_json(result))
        return exit_code
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(_json({"status": "blocked", "error": str(exc)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
