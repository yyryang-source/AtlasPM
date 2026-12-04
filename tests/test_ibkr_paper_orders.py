from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from atlaspm.execution.ibkr_paper_orders import (
    PaperTransport, cancel, main, post_fill_risk, reconcile, submit, _paper_order_notional, _check_paper_batch,
)
from atlaspm.execution.close_drafts import draft_after_close
from atlaspm.execution.ibkr_next_day import next_day_review
from atlaspm.execution.market_close import prepare_close
from atlaspm.execution.paper_order_journal import PaperJournal
from atlaspm.execution.ibkr_gateway import GatewayHTTPError
from atlaspm.rebalance_workbench import Policy, RunStore, exchange_window


class PaperGateway:
    def __init__(self, account: str):
        self.account = account
        self.calls = []
        self.placement = [{"order_id": "151", "order_status": "Submitted"}]
        self.open_orders = []
        self.trades = []
        self.order_details = {}

    def get(self, endpoint):
        if endpoint == "/iserver/accounts":
            return {"accounts": [self.account], "isPaper": True, "selectedAccount": self.account}
        if endpoint == "/iserver/account/orders":
            return {"snapshot": True, "orders": self.open_orders}
        if endpoint == "/iserver/account/trades":
            return self.trades
        if endpoint.startswith("/iserver/account/order/status/"):
            self.calls.append(("status", endpoint))
            status = self.order_details.get(endpoint.rsplit("/", 1)[1], GatewayHTTPError(503))
            if isinstance(status, Exception):
                raise status
            return status
        raise AssertionError(endpoint)

    def place(self, account, ticket):
        self.calls.append(("place", account, ticket))
        if isinstance(self.placement, Exception):
            raise self.placement
        return self.placement

    def cancel(self, account, order_id):
        self.calls.append(("cancel", account, order_id))
        return {"msg": "Request was submitted", "order_id": order_id}


@unittest.skipUnless(importlib.util.find_spec("pandas_market_calendars"), "calendar extra required")
class PaperLifecycleTests(unittest.TestCase):
    def setUp(self):
        authorization = patch.dict(os.environ, {"ATLASPM_ALLOW_PAPER_ORDERS": "1"})
        authorization.start()
        self.addCleanup(authorization.stop)
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.journal = PaperJournal(Path(private.name) / "paper.sqlite3")
        self.time = datetime(2026, 11, 23, 15, tzinfo=timezone.utc)
        self.account = "DU1234567"
        self.gateway = PaperGateway(self.account)
        self.ref = "ATL-" + "b" * 40
        self.account_hash = hashlib.sha256(self.account.encode()).hexdigest()
        self.baseline = {"positions": {"XYZ": 3}, "open_orders": [], "settled_cash": 10000,
                         "available_cash": 10000, "total_cash": 10000}
        self.original = {"id": "a" * 64, "as_of": "2026-11-20"}
        leg = {"symbol": "XYZ", "commission": 1.0, "initial_margin": {"change": 0.0},
               "maintenance_margin": {"change": 0.0}, "ticket": {
            "quantity": 5, "price": 100.0, "conid": 99, "orderType": "LMT",
            "side": "BUY", "tif": "DAY", "cOID": self.ref, "outsideRTH": False,
        }}
        self.fresh = {"status": "review", "parent_id": self.original["id"], "execution_session": "2026-11-23",
                      "account_id_sha256": self.account_hash, "checks": [{"passed": True}],
                      "broker_estimates": [leg], "next_day_snapshot": self.baseline,
                      "next_day_quotes": {"XYZ": {"updated_epoch": self.time.timestamp()}},
                      "observed_at": self.time.isoformat()}
        self.reviewed = deepcopy(self.fresh) | {"id": "c" * 64, "status": "reviewed"}
        self.snapshot = {"is_paper": True, "positions": {"XYZ": 3}, "total_cash": 10000,
                         "captured_at": self.time.isoformat()}

    def submit(self):
        with patch("atlaspm.execution.ibkr_paper_orders.next_day_review", return_value=self.fresh):
            return submit(self.gateway, self.journal, self.reviewed, self.original, self.account, {}, now=self.time)

    def sync(self):
        with patch("atlaspm.execution.ibkr_paper_orders.collect_cash_equity_snapshot", return_value=self.snapshot):
            return reconcile(self.gateway, self.journal, self.reviewed["id"], self.account)

    def order(self, filled, status):
        return {"acct": self.account, "orderId": 151, "order_ref": self.ref, "conid": 99,
                "side": "BUY", "status": status, "filledQuantity": filled, "remainingQuantity": 5 - filled}

    def fill(self, qty, fee):
        return {"account": self.account, "conid": 99, "size": qty, "side": "B",
                "price": "99.90", "commission": fee, "order_ref": self.ref, "execution_id": "execution-a",
                "trade_time_r": int(self.time.timestamp() * 1000)}

    def terminal_order(self):
        return {"order_id": 151, "order_status": "Cancelled", "account": self.account, "conid": 99,
                "symbol": "XYZ", "side": "B", "currency": "USD", "sec_type": "STK", "tif": "DAY",
                "order_type": "LIMIT", "total_size": "5.0", "size": "2.0", "cum_fill": "3.0",
                "order_time": self.time.strftime("%y%m%d%H%M%S")}

    def test_submission_rejections_leave_no_journal_or_writes(self):
        with patch("atlaspm.execution.ibkr_paper_orders.next_day_review") as preview:
            for account in ("U1234567", "DU", "du123", "DU12X", "DU１２３", " DU123"):
                with self.subTest(account=account), self.assertRaisesRegex(ValueError, "DU account"):
                    submit(self.gateway, self.journal, self.reviewed, self.original, account, {}, now=self.time)
            for value in (None, "0", "true", " 1", "01"):
                with self.subTest(value=value), patch.dict(os.environ):
                    if value is None:
                        os.environ.pop("ATLASPM_ALLOW_PAPER_ORDERS", None)
                    else:
                        os.environ["ATLASPM_ALLOW_PAPER_ORDERS"] = value
                    with self.assertRaisesRegex(ValueError, "ATLASPM_ALLOW_PAPER_ORDERS"):
                        self.submit_direct()
            preview.assert_not_called()
        self.assertEqual(self.gateway.calls, [])
        self.assertIsNone(self.journal.get(self.reviewed["id"]))

    def submit_direct(self):
        return submit(self.gateway, self.journal, self.reviewed, self.original, self.account, {}, now=self.time)

    def test_whole_batch_is_rejected_before_any_order_or_claim(self):
        for quantities, prices, message in (
            ([1, 1001], [100, 1], "share limit"),
            ([1, 251], [100, 100], "order notional"),
            ([250]*4+[1], [100]*5, "batch notional"),
        ):
            with self.subTest(message=message):
                legs = []
                for i, (quantity, price) in enumerate(zip(quantities, prices)):
                    leg = deepcopy(self.fresh["broker_estimates"][0])
                    leg["symbol"] = f"TEST{i}"
                    leg["ticket"].update(quantity=quantity, price=price, cOID="ATL-"+f"{i:040x}",
                                         side="SELL" if i % 2 else "BUY")
                    legs.append(leg)
                with patch.dict(self.reviewed, {"broker_estimates": legs}), self.assertRaisesRegex(ValueError, message):
                    self.submit()
                self.assertIsNone(self.journal.get(self.reviewed["id"]))
                self.assertEqual(self.gateway.calls, [])

    def test_fresh_batch_rechecked_before_claim(self):
        self.fresh["broker_estimates"][0]["ticket"].update(quantity=1001, price=1)
        with patch("atlaspm.execution.ibkr_paper_orders._within_review", return_value=True):
            with self.assertRaisesRegex(ValueError, "share limit"):
                self.submit()
        self.assertIsNone(self.journal.get(self.reviewed["id"]))
        self.assertEqual(self.gateway.calls, [])

    def test_changed_fresh_over_limit_rejected_without_new_review_or_writes(self):
        original_leg = deepcopy(self.fresh["broker_estimates"][0])
        for changes, error in (({"quantity": 1001, "price": 1}, "share limit"),
                               ({"quantity": 1, "price": 25000.01}, "order notional")):
            leg = deepcopy(original_leg)
            leg["ticket"].update(changes)
            with self.subTest(error=error), patch.dict(self.fresh, {"broker_estimates": [leg]}):
                with self.assertRaisesRegex(ValueError, error):
                    self.submit()
                self.assertIsNone(self.journal.get(self.reviewed["id"]))
                self.assertEqual(self.gateway.calls, [])
        legs = []
        for i in range(5):
            leg = deepcopy(original_leg)
            leg["symbol"] = f"TEST{i}"
            leg["ticket"].update(quantity=1000 if i < 4 else 1, price=25,
                                 side="BUY" if i % 2 else "SELL", cOID="ATL-"+f"{i:040x}")
            legs.append(leg)
        with patch.dict(self.fresh, {"broker_estimates": legs}):
            with self.assertRaisesRegex(ValueError, "batch notional"):
                self.submit()
        self.assertIsNone(self.journal.get(self.reviewed["id"]))
        self.assertEqual(self.gateway.calls, [])

    def test_paper_session_rechecked_before_claim(self):
        with patch.object(self.gateway, "get", return_value={"accounts":[self.account],
                          "selectedAccount":self.account,"isPaper":False}):
            with self.assertRaisesRegex(ValueError, "Paper session"):
                self.submit()
        self.assertIsNone(self.journal.get(self.reviewed["id"]))
        self.assertEqual(self.gateway.calls, [])

    def test_disabled_submission_keeps_reconciliation_and_cancel_available(self):
        batch = self.submit()["batch"]
        self.gateway.open_orders = [self.order(0, "Submitted")]
        with patch.dict(os.environ, {"ATLASPM_ALLOW_PAPER_ORDERS": "0"}):
            self.assertEqual(self.sync()["status"], "pending")
            with patch("atlaspm.execution.ibkr_paper_orders.collect_cash_equity_snapshot", return_value=self.snapshot):
                self.assertEqual(cancel(self.gateway,self.journal,batch["id"],self.account,self.ref)["status"],"cancel_requested")

    def test_partial_fill_cancel_and_reconciliation_are_persisted(self):
        batch = self.submit()["batch"]
        self.assertEqual(batch["orders"][0]["state"], "working")
        self.assertEqual(self.gateway.calls[0][2], self.reviewed["broker_estimates"][0]["ticket"])
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.submit()
        self.gateway.open_orders = [self.order(3, "Submitted")]
        self.gateway.trades = [self.fill(3, "0.25")]
        self.snapshot.update(positions={"XYZ": 6}, total_cash=9700.05)
        self.assertEqual(self.sync()["status"], "pending")
        self.assertEqual(self.journal.get(batch["id"])["orders"][0]["state"], "partial")
        with patch("atlaspm.execution.ibkr_paper_orders.collect_cash_equity_snapshot", return_value=self.snapshot):
            self.assertEqual(cancel(self.gateway, self.journal, batch["id"], self.account, self.ref)["status"],
                             "cancel_requested")
            self.assertEqual(self.sync()["status"], "pending")
            self.assertEqual(self.journal.get(batch["id"])["orders"][0]["state"], "cancel_requested")
            with self.assertRaisesRegex(ValueError, "No matching working broker order"):
                cancel(self.gateway, self.journal, batch["id"], self.account, self.ref)
        self.gateway.open_orders = [self.order(3, "Cancelled")]
        self.assertEqual(self.sync()["status"], "matched")
        self.assertEqual(self.sync()["status"], "matched")
        read_back = PaperJournal(self.journal.path).get(batch["id"])
        self.assertEqual(len(read_back["fills"]), 1)
        self.assertEqual(read_back["orders"][0]["state"], "cancelled")
        self.assertEqual(read_back["reconciliation"]["cash_expected"], 9700.05)
        self.assertEqual([item[0] for item in self.gateway.calls], ["place", "cancel"])

    def test_reconcile_watch_can_start_while_gateway_is_unavailable(self):
        run_id = self.submit()["batch"]["id"]
        arguments = ["paper", "reconcile", "--run", run_id, "--account", self.account, "--watch"]
        responses = [ValueError("Gateway temporarily unavailable"), {"status": "pending"},
                     {"status": "matched", "position_differences": {}}]
        output = io.StringIO()
        with (patch("sys.argv", arguments), redirect_stdout(output),
              patch("atlaspm.execution.ibkr_paper_orders.PaperJournal", return_value=self.journal),
              patch("atlaspm.execution.ibkr_paper_orders.PaperTransport", return_value=self.gateway),
              patch("atlaspm.execution.ibkr_paper_orders.reconcile", side_effect=responses) as sync,
              patch("atlaspm.execution.ibkr_paper_orders.time.sleep") as wait):
            self.assertEqual(main(), 0)
        self.assertEqual(sync.call_count, 3)
        self.assertEqual(wait.call_count, 2)
        self.assertEqual([json.loads(line)["status"] for line in output.getvalue().splitlines()],
                         ["waiting_for_broker", "pending", "matched"])

    def test_readonly_recovery_distinguishes_missing_details_and_terminal_conflicts(self):
        from atlaspm.execution.ibkr_paper_orders import review_profile_recovery
        batch=self.submit()["batch"]
        def review():
            return review_profile_recovery(self.gateway,self.journal,self.account,
                {"snapshot":True,"orders":self.gateway.open_orders})
        self.gateway.open_orders=[self.order(3,"Cancelled")]
        result=review()
        self.assertEqual(result["orders_missing_execution_details"],1)
        self.assertIn("BROKER_EXECUTION_DETAILS_INCOMPLETE",result["block_reasons"])
        self.assertEqual(result["fill_conflict_count"],0)
        self.gateway.trades=[self.fill(4,"0.25")]
        result=review()
        self.assertEqual(result["fill_conflict_count"],1)
        self.assertIn("BROKER_FILL_EVIDENCE_CONFLICT",result["block_reasons"])
        self.gateway.trades=[self.fill(3,None)]
        result=review()
        self.assertEqual(result["orders_missing_execution_details"],0)
        self.assertEqual(result["missing_commission_count"],1)
        self.assertFalse(result["feedback_eligible_for_training"])
        self.assertFalse(result["journal_updated"])
        self.assertEqual(batch,self.journal.get(batch["id"]))
        self.assertEqual([c[0] for c in self.gateway.calls],["place"])

    def test_recovery_rejects_order_id_change_and_regressing_fill_total(self):
        from atlaspm.execution.ibkr_paper_orders import review_profile_recovery
        batch=self.submit()["batch"]
        self.gateway.open_orders=[self.order(3,"Submitted")]
        self.gateway.trades=[self.fill(3,"0.25")]
        self.snapshot.update(positions={"XYZ":6},total_cash=9700.05)
        self.sync()
        stored=self.journal.get(batch["id"])
        for row in (self.order(3,"Cancelled") | {"orderId":152},self.order(2,"Cancelled")):
            self.gateway.open_orders=[row]
            with self.assertRaisesRegex(ValueError,"conflict"):
                review_profile_recovery(self.gateway,self.journal,self.account,
                    {"snapshot":True,"orders":[row]})
        self.gateway.open_orders=[self.order(3,"Cancelled")]
        self.gateway.trades=[self.fill(3,"0.25"),self.fill(3,"0.25")]
        with self.assertRaisesRegex(ValueError,"Duplicate broker execution ID"):
            self.sync()
        self.assertEqual(stored,self.journal.get(batch["id"]))

    def test_missing_live_order_can_recover_cached_cancellation_and_partial_execution(self):
        batch_id = self.submit()["batch"]["id"]
        self.gateway.order_details["151"] = self.terminal_order()
        self.gateway.trades = [self.fill(3, "0.25")]
        self.snapshot.update(positions={"XYZ": 6}, total_cash=9700.05)
        report = self.sync()
        self.assertEqual(report["status"], "matched")
        self.assertEqual(report["observed_working_client_ids"], [])
        self.assertEqual(self.journal.get(batch_id)["orders"][0]["state"], "cancelled")
        self.assertEqual([call[0] for call in self.gateway.calls], ["place", "status", "status"])

    def test_reused_or_unavailable_single_order_status_leaves_journal_pending(self):
        batch_id = self.submit()["batch"]["id"]
        self.gateway.order_details["151"] = self.terminal_order() | {"order_time": "261122150000"}
        with self.assertRaisesRegex(ValueError, "conflicts with the journaled Paper ticket"):
            self.sync()
        self.gateway.order_details.clear()
        self.assertEqual(self.sync()["status"], "pending")
        self.assertEqual(self.journal.get(batch_id)["orders"][0]["state"], "working")

    def test_cancel_requires_a_working_order_seen_in_the_current_snapshot(self):
        batch_id = self.submit()["batch"]["id"]
        self.gateway.open_orders = [self.order(0, "Submitted")]
        self.assertEqual(self.sync()["observed_working_client_ids"], [self.ref])
        self.gateway.open_orders.clear()
        with (patch("atlaspm.execution.ibkr_paper_orders.collect_cash_equity_snapshot", return_value=self.snapshot),
              self.assertRaisesRegex(ValueError, "No matching working broker order")):
            cancel(self.gateway, self.journal, batch_id, self.account, self.ref)
        self.assertNotIn("cancel", [call[0] for call in self.gateway.calls])

    def test_timeout_recovers_from_trades_even_when_order_aged_out(self):
        self.gateway.placement = TimeoutError("lost broker connection")
        self.assertEqual(self.submit()["batch"]["orders"][0]["state"], "unknown")
        self.assertEqual(self.sync()["status"], "pending")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.submit()
        later_review = self.reviewed | {"id": "d" * 64, "execution_session": "2026-11-24"}
        later_draft = deepcopy(self.fresh)
        later_draft["broker_estimates"][0]["ticket"]["cOID"] = "ATL-" + "e" * 40
        with self.assertRaisesRegex(ValueError, "Resolve the ambiguous broker order"):
            self.journal.claim(later_review, later_draft)
        self.gateway.trades = [self.fill(5, None)]
        self.snapshot.update(positions={"XYZ": 8}, total_cash=9500.25)
        self.assertEqual(self.sync()["status"], "pending")
        self.gateway.trades[0]["commission"] = "0.25"
        self.assertEqual(self.sync()["status"], "matched")
        self.assertEqual(self.journal.get(self.reviewed["id"])["orders"][0]["state"], "filled")
        self.journal.claim(later_review, later_draft)
        self.assertEqual(len(self.gateway.calls), 1)

    def test_restart_stop_and_unmatched_prior_batch_block_new_submission(self):
        with patch("sys.argv", ["paper","stop","--account",self.account,"--reason","operator incident"]), \
                patch("atlaspm.execution.ibkr_paper_orders.PaperJournal",return_value=self.journal), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(main(),0)
        self.journal=PaperJournal(self.journal.path)
        with self.assertRaisesRegex(ValueError,"stopped by operator"):
            self.submit()
        self.assertEqual(self.gateway.calls,[])
        self.journal.control(self.account_hash,stopped=False,reason="initial review")
        batch=self.submit()["batch"]
        later=self.reviewed | {"id":"d"*64,"execution_session":"2026-11-24"}
        fresh=deepcopy(self.fresh)
        fresh["broker_estimates"][0]["ticket"]["cOID"]="ATL-"+"e"*40
        with self.assertRaisesRegex(ValueError,"Resolve the ambiguous broker order"):
            self.journal.claim(later,fresh)
        self.journal.control(self.account_hash,stopped=True,reason="disconnect")
        with self.assertRaisesRegex(ValueError,"Resolve the ambiguous broker order"):
            self.journal.control(self.account_hash,stopped=False,reason="premature resume")
        self.gateway.open_orders=[self.order(3,"Cancelled")]
        self.gateway.trades=[self.fill(3,"0.25")]
        self.assertEqual(self.sync()["status"],"mismatch")
        with self.assertRaisesRegex(ValueError,"matched broker reconciliation"):
            self.journal.control(self.account_hash,stopped=False,reason="premature resume")
        self.snapshot.update(positions={"XYZ":6},total_cash=9700.05)
        self.assertEqual(self.sync()["status"],"matched")
        self.journal.control(self.account_hash,stopped=False,reason="reconciled")
        self.journal.claim(later,fresh)
        self.journal.control(self.account_hash,stopped=True,reason="stop before next leg")
        with self.assertRaisesRegex(ValueError,"stopped by operator"):
            self.journal.transition(fresh["broker_estimates"][0]["ticket"]["cOID"],"sending",
                                    "intent",previous={"not_sent"})
        self.assertEqual(self.journal.get(batch["id"])["reconciliation"]["status"],"matched")
        self.assertEqual(len(self.gateway.calls),1)

    def test_stale_reconciliation_cannot_overwrite_new_execution_state(self):
        batch=self.submit()["batch"]
        self.gateway.open_orders=[self.order(3,"Submitted")]
        self.gateway.trades=[self.fill(3,"0.25")]
        self.snapshot.update(positions={"XYZ":6},total_cash=9700.05)
        self.assertEqual(self.sync()["status"],"pending")
        prior=self.journal.get(batch["id"])
        self.gateway.open_orders=[self.order(3,"Cancelled")]
        self.assertEqual(self.sync()["status"],"matched")
        with self.assertRaisesRegex(ValueError,"journal changed"):
            self.journal.save_reconciliation(batch["id"],{
                "status":"pending","observed_at":"2026-11-24T00:00:00Z"},expected_batch=prior)
        with self.assertRaisesRegex(ValueError,"journal changed"):
            self.journal.apply(batch["id"],[],[],expected_batch=prior)
        self.assertEqual(self.journal.get(batch["id"])["reconciliation"]["status"],"matched")

    def test_review_changes_and_official_reject_shape(self):
        self.fresh["broker_estimates"][0]["ticket"]["price"] = 102.0
        self.assertEqual(self.submit()["status"], "review_required")
        self.assertEqual(self.gateway.calls, [])
        self.fresh["broker_estimates"][0]["ticket"]["price"] = 100.0
        self.gateway.placement = {"error": "We cannot accept an order at the limit price you selected."}
        self.assertEqual(self.submit()["batch"]["orders"][0]["state"], "rejected")
        self.assertEqual(self.sync()["status"], "matched")

    def test_untraded_contract_change_requires_a_new_review(self):
        self.reviewed["next_day_contracts"] = {"XYZ": 99, "ABC": 1}
        self.fresh["next_day_contracts"] = {"XYZ": 99, "ABC": 2}
        self.assertEqual(self.submit()["status"], "review_required")
        self.assertEqual(self.gateway.calls, [])

    def test_approved_paper_transport_never_reaches_live_write(self):
        client = PaperTransport()
        live = {"accounts": [self.account], "selectedAccount": self.account, "isPaper": False}
        with patch.object(client, "get", return_value=live), patch.object(client, "_send_json") as network:
            with self.assertRaisesRegex(ValueError, "Paper session"):
                client.place(self.account, self.reviewed["broker_estimates"][0]["ticket"])
            with self.assertRaisesRegex(ValueError, "Paper session"):
                client.cancel(self.account, 151)
            network.assert_not_called()

    def test_id_reused_with_another_broker_reference_is_not_this_order(self):
        batch = self.submit()["batch"]
        self.gateway.open_orders = [self.order(0, "Submitted") | {"order_ref": "ANOTHER-STRATEGY"}]
        with self.assertRaisesRegex(ValueError, "identify different tickets"):
            self.sync()
        self.assertEqual(self.journal.get(batch["id"])["orders"][0]["state"], "working")

    def test_late_write_cannot_replace_a_newer_reconciliation(self):
        batch = self.submit()["batch"]
        newer = {"observed_at": "2026-11-23T15:03:00+00:00", "status": "matched"}
        older = {"observed_at": "2026-11-24T00:01:00+09:00", "status": "pending"}
        self.journal.save_reconciliation(batch["id"], newer)
        self.assertEqual(self.journal.save_reconciliation(batch["id"], older), newer)
        self.assertEqual(self.journal.get(batch["id"])["reconciliation"], newer)

    def test_paper_transport_sends_expected_http_paths_and_unchanged_ticket(self):
        client = PaperTransport()
        session = {"accounts": [self.account], "selectedAccount": self.account, "isPaper": True}
        ticket = self.reviewed["broker_estimates"][0]["ticket"]
        sent = []

        def response(request, *, timeout):
            endpoint = urlsplit(request.full_url)
            self.assertEqual(endpoint.scheme, "https")
            self.assertEqual(endpoint.hostname, "localhost")
            sent.append((request.method, endpoint.path, parse_qs(endpoint.query),
                         json.loads(request.data) if request.data else None))
            return io.BytesIO(json.dumps(session if endpoint.path.endswith("/accounts") else {}).encode())

        with patch.object(client.opener, "open", side_effect=response):
            client.stock_contracts(("XYZ", "ABC"))
            client.market_snapshot((99,))
            client.what_if(self.account, ticket)
            client.place(self.account, ticket)
            client.cancel(self.account, 151)
        account_path = f"/v1/api/iserver/account/{self.account}"
        self.assertEqual(sent, [
            ("GET", "/v1/api/trsrv/stocks", {"symbols": ["XYZ,ABC"]}, None),
            ("GET", "/v1/api/iserver/marketdata/snapshot", {"conids": ["99"], "fields": ["55,84,86,6509"]}, None),
            ("GET", "/v1/api/iserver/accounts", {}, None),
            ("POST", account_path + "/orders/whatif", {}, {"orders": [ticket]}),
            ("GET", "/v1/api/iserver/accounts", {}, None),
            ("POST", account_path + "/orders", {}, {"orders": [ticket]}),
            ("GET", "/v1/api/iserver/accounts", {}, None),
            ("DELETE", account_path + "/order/151", {}, None),
        ])

    def test_close_audit_to_paper_reconciliation_through_persisted_approvals(self):
        root = self.journal.path.parent
        directory = root / "market"
        day = date(2024, 11, 27)
        sessions, close = exchange_window(day)
        verified_at = close + timedelta(minutes=25)
        next_day = datetime(2024, 11, 29, 16, tzinfo=timezone.utc)
        manifest = root / "listings.csv"
        manifest.write_text("listing_symbol,provider_symbol,snapshot_utc\nXYZ,XYZ,2024-11-27T20:00:00Z\n",
                            encoding="utf-8")
        audit = prepare_close(
            directory, manifest, day=day, now=verified_at, symbols=("XYZ",), source="fixture",
            fetch=lambda *_: [(stamp, 65.0 + index * .1, 100.) for index, stamp in enumerate(sessions)],
        )
        store = RunStore(self.journal.path)

        class Gateway(PaperGateway):
            now = verified_at
            positions = 0
            cash = 10000

            def get(gateway, endpoint):
                account = gateway.account
                if endpoint == "/iserver/auth/status":
                    return {"authenticated": True, "connected": True}
                if endpoint == "/portfolio/accounts":
                    return [{"accountId": account, "tradingType": "CASH", "currency": "USD"}]
                if endpoint == f"/portfolio/{account}/ledger":
                    return {"USD": {"settledcash": 10000, "cashbalance": gateway.cash,
                                    "netliquidationvalue": 10000, "timestamp": gateway.now.timestamp()}}
                if endpoint == f"/portfolio2/{account}/positions":
                    return ([{"conid": 99, "position": gateway.positions, "currency": "USD",
                              "assetClass": "STK", "ticker": "XYZ"}] if gateway.positions else [])
                if endpoint == f"/iserver/account/{account}/summary":
                    return {"totalCashValue": gateway.cash, "availableFunds": gateway.cash}
                if endpoint == "/iserver/contract/99/info":
                    return {"con_id": 99, "instrument_type": "STK", "local_symbol": "XYZ", "currency": "USD"}
                return super().get(endpoint)

            def market_snapshot(gateway, conids):
                self.assertEqual(conids, (99,))
                return [{"conid": 99, "55": "XYZ", "84": "99.90", "86": "100.10",
                         "_updated": int(gateway.now.timestamp() * 1000), "6509": "R"}]

            def stock_contracts(gateway, symbols):
                self.assertEqual(symbols, ("XYZ",))
                return {"XYZ": [{"assetClass": "STK", "contracts": [{"conid": 99, "isUS": True}]}]}

            def what_if(gateway, account, ticket):
                margin = {"current": "0", "change": "0", "after": "0"}
                return {"amount": {"commission": "1 USD"}, "initial": margin, "maintenance": margin}

        gateway = Gateway(self.account)
        arguments = {"account_id": self.account, "policy": Policy(invested_fraction=.20), "now": verified_at,
                     "prepare_account_marks": lambda *_: self.fail("unexpected unsettled holdings")}
        close_record = draft_after_close(directory, audit, store, gateway, **arguments)
        self.assertEqual(close_record["status"], "review_available")
        close_id = close_record["run_id"]
        self.assertTrue(store.acknowledge(close_id, "Fixture close review"))
        original = store.get(close_id)
        gateway.now = next_day
        refreshed = next_day_review(gateway, original, self.account, {}, now=next_day)
        fresh_id = store.record_next_day(refreshed)
        self.assertTrue(store.acknowledge(fresh_id, "Fixture intraday review"))
        outcome = submit(gateway, self.journal, store.get(fresh_id), original, self.account, {}, now=next_day)
        ticket = outcome["batch"]["orders"][0]["ticket"]
        self.assertEqual(ticket["quantity"], 20)
        self.assertEqual(ticket["price"], 100.1)
        gateway.positions, gateway.cash = 20, 7998
        gateway.now = datetime.now(timezone.utc)
        gateway.open_orders = [self.order(5, "Filled") | {
            "order_ref": ticket["cOID"], "filledQuantity": 20, "remainingQuantity": 0,
        }]
        gateway.trades = [self.fill(20, "1.00") | {
            "order_ref": ticket["cOID"], "price": "100.05", "trade_time_r": int(next_day.timestamp() * 1000),
        }]
        reconciled = reconcile(gateway, self.journal, fresh_id, self.account, report=store.get(fresh_id))
        self.assertEqual(reconciled["status"], "matched")
        self.assertEqual(reconciled["post_fill_risk"]["status"], "ok")
        self.assertTrue(all(item["passed"] for item in reconciled["post_fill_risk"]["checks"]))
        self.assertEqual(self.journal.get(fresh_id)["reconciliation"]["post_fill_risk"]["status"], "ok")


class PostFillRiskTests(unittest.TestCase):
    def report(self, draft=None, policy=None):
        base = {"top": 4, "allocation": "equal", "invested_fraction": .60, "max_weight": .30,
                "turnover_limit": .75, "shock": .20, "max_stress_loss": .15, "fee_buffer_bps": 10}
        rows = [{"symbol": "XYZ", "side": "BUY", "shares": 20, "reference_close": 100.0,
                 "notional": 2002.0, "fee_buffer": 2.002, "limit_price": 100.1}] if draft is None else draft
        return {"policy": base if policy is None else policy, "draft": rows}

    def batch(self, orders=(), fills=()):
        return {"orders": list(orders), "fills": list(fills)}

    def order(self, state="working", side="BUY", quantity=20, price=100.1, symbol="XYZ", client_id="ATL-c"):
        return {"client_id": client_id, "symbol": symbol, "state": state,
                "ticket": {"side": side, "quantity": quantity, "price": price}}

    def snapshot(self, positions=None, cash=7998.0):
        return {"positions": {"XYZ": 20} if positions is None else dict(positions),
                "total_cash": cash, "captured_at": "2026-12-04T20:05:00+00:00"}

    def checks(self, result):
        return {item["name"]: item for item in result["checks"]}

    def test_matched_account_within_limits_is_ok(self):
        result = post_fill_risk(self.batch(), self.snapshot(), self.report())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["equity"], 10000.0)
        self.assertEqual(result["open_buy_notional"], 0.0)
        self.assertEqual(result["evaluated_at"], "2026-12-04T20:05:00+00:00")
        self.assertTrue(all(item["passed"] for item in result["checks"]))

    def test_observed_concentration_breach_is_reported(self):
        result = post_fill_risk(self.batch(), self.snapshot(positions={"XYZ": 50}, cash=4995.0), self.report())
        self.assertEqual(result["status"], "breach")
        checks = self.checks(result)
        self.assertFalse(checks["成交后单股集中度"]["passed"])
        self.assertTrue(checks["成交后总股票敞口"]["passed"])
        self.assertTrue(checks["成交后挂单敞口与现金"]["passed"])
        self.assertTrue(checks["成交后下跌压力测试"]["passed"])

    def test_open_buy_exposure_requires_observed_cash(self):
        fills = [{"client_id": "ATL-c", "symbol": "XYZ", "side": "BUY", "shares": 10,
                  "price": 100.05, "commission": .5}]
        batch = self.batch([self.order(state="partial")], fills)
        result = post_fill_risk(batch, self.snapshot(positions={"XYZ": 10}, cash=10.0), self.report())
        self.assertEqual(result["status"], "breach")
        self.assertFalse(self.checks(result)["成交后挂单敞口与现金"]["passed"])
        self.assertAlmostEqual(result["open_buy_notional"], 10 * 100.1)
        ok = post_fill_risk(self.batch([self.order(state="working", side="SELL", client_id="ATL-s")]),
                            self.snapshot(), self.report())
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["open_buy_notional"], 0.0)

    def test_missing_cash_or_marks_keeps_evaluation_honest(self):
        result = post_fill_risk(self.batch(), self.snapshot(cash=None), self.report())
        self.assertEqual(result["status"], "insufficient_data")
        self.assertEqual(result["checks"], [])
        result = post_fill_risk(self.batch(), self.snapshot(positions={"XYZ": 20, "ABC": 5}), self.report())
        self.assertEqual(result["status"], "insufficient_data")
        self.assertEqual(result["missing_marks"], ["ABC"])
        result = post_fill_risk(self.batch(), self.snapshot(), self.report(policy={}))
        self.assertEqual(result["status"], "insufficient_data")


class PaperSubmissionGuardTests(unittest.TestCase):
    def ticket(self, **changes):
        return dict(conid=99, orderType="LMT", side="BUY", tif="DAY",
                    quantity=1, price=100, cOID="ATL-"+"a"*40, outsideRTH=False) | changes

    def test_exact_limits_and_gross_batch(self):
        self.assertEqual(_paper_order_notional(self.ticket(quantity=1000, price=25)),25000)
        for ticket, error in ((self.ticket(quantity=1001,price=1),"share limit"),
                              (self.ticket(quantity=1,price=25000.01),"order notional")):
            with self.assertRaisesRegex(ValueError,error):
                _paper_order_notional(ticket)
        legs=[{"ticket": self.ticket(quantity=1000,price=25,side=side)} for side in ("BUY","SELL","BUY","SELL")]
        _check_paper_batch(legs)
        with self.assertRaisesRegex(ValueError,"batch notional"):
            _check_paper_batch(legs+[{"ticket":self.ticket(side="SELL",price=.01)}])

    def test_direct_place_guards_no_http(self):
        client=PaperTransport()
        with patch.object(client,"get") as session, patch.object(client,"_send_json") as network:
            with patch.dict(os.environ,{"ATLASPM_ALLOW_PAPER_ORDERS":"1"}):
                for account,ticket in (("U1234567",self.ticket()),("DU123",self.ticket(quantity=1001,price=1)),
                                       ("DU123",self.ticket(price=25000.01))):
                    with self.assertRaises(ValueError):
                        client.place(account,ticket)
            with patch.dict(os.environ,{"ATLASPM_ALLOW_PAPER_ORDERS":"0"}):
                with self.assertRaisesRegex(ValueError,"ATLASPM_ALLOW_PAPER_ORDERS"):
                    client.place("DU123",self.ticket())
            session.assert_not_called()
            network.assert_not_called()

    def test_direct_place_positive_boundary_and_live_session_denied(self):
        client=PaperTransport()
        paper={"accounts":["DU123"],"selectedAccount":"DU123","isPaper":True}
        ticket=self.ticket(quantity=1000,price=25)
        with patch.dict(os.environ,{"ATLASPM_ALLOW_PAPER_ORDERS":"1"}), \
             patch.object(client,"get",return_value=paper) as session, \
             patch.object(client,"_send_json",return_value=[]) as network:
            self.assertEqual(client.place("DU123",ticket),[])
            self.assertEqual(json.loads(network.call_args.args[0].data),{"orders":[ticket]})
            session.return_value=paper | {"isPaper":False}
            with self.assertRaisesRegex(ValueError,"Paper session"):
                client.place("DU123",ticket)
            network.assert_called_once()
