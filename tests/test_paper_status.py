"""Paper 状态监控：持久化状态聚合、Gateway 探测、无法核实标记与跟进人分派。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import chdir
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from atlaspm.execution.paper_order_journal import PaperJournal
from atlaspm.monitoring.paper_status import main, paper_status_report, probe_gateway

ACCOUNT = "a" * 64
NOW = datetime(2024, 12, 2, 22, 0, tzinfo=timezone.utc)


def order(client_id="c1", symbol="ABC", state="filled", last_event_at="2024-11-29T21:00:00+00:00"):
    return {"client_id": client_id, "symbol": symbol, "state": state, "order_id": None,
            "broker_filled": None, "last_event_at": last_event_at}


def reconciliation(status="matched", cash_observed=100, fills_confirmed=True,
                   observed_at="2024-11-29T21:30:00+00:00"):
    return {"status": status, "observed_at": observed_at, "cash_observed": cash_observed,
            "fills_confirmed": fills_confirmed, "position_differences": {}, "cash_difference": 0}


def batch(orders=(), reconciliation_record=None, followups=(), session="2024-11-29", run="run-1"):
    return {"id": run, "account_hash": ACCOUNT, "session": session,
            "created_at": "2024-11-29T20:00:00+00:00", "orders": list(orders),
            "reconciliation": reconciliation_record, "followups": list(followups)}


def reviewed_run(run="close-1", status="reviewed", created="2024-11-29T20:00:00+00:00"):
    return {"id": run, "as_of": "2024-11-29", "status": status, "created": created, "reviewed": None}


class PaperStatusReportTests(unittest.TestCase):
    def test_matched_batch_and_reviewed_run_report_ok(self):
        report = paper_status_report(
            {"batches": [batch(orders=[order()], reconciliation_record=reconciliation())], "controls": {}},
            [reviewed_run()], now=NOW)
        self.assertEqual("ok", report["state"])
        self.assertEqual("ok", report["close_task"]["state"])
        self.assertEqual("close-1", report["close_task"]["run"])
        self.assertEqual([], report["failures"])
        self.assertEqual([], report["unverifiable"])
        self.assertEqual([], report["followups"])
        self.assertEqual("unprobed", report["gateway_session"]["state"])

    def test_gateway_probe_failure_names_the_affected_account(self):
        probe = {"state": "failure", "error": "Gateway 未连接", "account": ACCOUNT[:12],
                 "probed_at": "2024-12-02T21:00:00+00:00"}
        report = paper_status_report({"batches": [], "controls": {}}, [reviewed_run()], probe, now=NOW)
        self.assertEqual("failure", report["state"])
        entry = report["failures"][0]
        self.assertEqual("account", entry["scope"])
        self.assertEqual(ACCOUNT[:12], entry["account"])
        self.assertIn("Gateway 未连接", entry["problem"])

    def test_unknown_order_is_marked_with_state_and_time_and_fails(self):
        report = paper_status_report(
            {"batches": [batch(orders=[order(state="unknown")], reconciliation_record=None)], "controls": {}},
            [reviewed_run()], now=NOW)
        self.assertEqual("failure", report["state"])
        marked = report["unverifiable"][0]
        self.assertEqual("order", marked["kind"])
        self.assertEqual("unknown", marked["state"])
        self.assertEqual("2024-11-29T21:00:00+00:00", marked["observed_at"])
        self.assertEqual("run-1", marked["run"])
        self.assertIn("无法核实", report["failures"][0]["problem"])
        # 已提交但未对账也是故障
        self.assertTrue(any("尚未开始对账" in item["problem"] for item in report["failures"]))

    def test_mismatch_balance_is_unverifiable_and_handed_to_a_followup(self):
        record = reconciliation(status="mismatch", cash_observed=1, fills_confirmed=False)
        record["position_differences"] = {"ABC": {"expected": "10", "broker": "0"}}
        record["cash_difference"] = 5
        report = paper_status_report(
            {"batches": [batch(orders=[order(state="filled")], reconciliation_record=record)], "controls": {}},
            [reviewed_run()], now=NOW)
        self.assertEqual("failure", report["state"])
        balance = report["unverifiable"][0]
        self.assertEqual("balance", balance["kind"])
        self.assertEqual("mismatch", balance["state"])
        self.assertEqual(record["observed_at"], balance["observed_at"])
        item = report["followups"][0]
        self.assertEqual("reconciliation_difference", item["kind"])
        self.assertIsNone(item["owner"])
        self.assertEqual(1, report["followups_unassigned"])
        self.assertIn("持仓差异", item["detail"])

    def test_end_of_day_open_order_requires_an_explicit_owner(self):
        open_batch = batch(orders=[order(state="working", last_event_at=None)],
                           reconciliation_record=reconciliation(status="pending", cash_observed=None,
                                                                fills_confirmed=False))
        report = paper_status_report({"batches": [open_batch], "controls": {}}, [reviewed_run()], now=NOW)
        self.assertEqual("attention", report["state"])
        kinds = [item["kind"] for item in report["followups"]]
        self.assertEqual(["open_order", "reconciliation_difference"], kinds)
        self.assertEqual(2, report["followups_unassigned"])
        # pending 且现金不可见 → 余额标记为无法核实
        self.assertEqual("balance", report["unverifiable"][0]["kind"])
        # 分派跟进人后不再计入未分派
        assigned = batch(orders=[order(state="working", last_event_at=None)],
                         reconciliation_record=reconciliation(status="pending", cash_observed=None,
                                                              fills_confirmed=False),
                         followups=[{"created_at": "2024-11-29T22:00:00+00:00", "owner": "张三", "note": None}])
        report = paper_status_report({"batches": [assigned], "controls": {}}, [reviewed_run()], now=NOW)
        self.assertEqual("张三", report["followups"][0]["owner"])
        self.assertEqual(0, report["followups_unassigned"])

    def test_blocked_close_run_and_stopped_account_are_reported(self):
        report = paper_status_report(
            {"batches": [], "controls": {ACCOUNT: {"stopped": True, "last_event": None}}},
            [reviewed_run(status="blocked")], now=NOW)
        self.assertEqual("failure", report["state"])
        self.assertEqual("failure", report["close_task"]["state"])
        entry = report["failures"][0]
        self.assertEqual("run", entry["scope"])
        self.assertEqual("close-1", entry["run"])
        self.assertEqual([ACCOUNT[:12]], report["stopped_accounts"])

    def test_open_session_working_order_is_not_a_followup_yet(self):
        today = datetime(2024, 11, 29, 15, 0, tzinfo=timezone.utc)
        report = paper_status_report(
            {"batches": [batch(orders=[order(state="working")],
                               reconciliation_record=reconciliation())], "controls": {}},
            [reviewed_run()], now=today)
        self.assertEqual([], report["followups"])
        self.assertEqual("ok", report["state"])


class ProbeGatewayTests(unittest.TestCase):
    def test_probe_failure_is_reported_without_raising(self):
        with patch("atlaspm.monitoring.paper_status.PaperTransport") as transport:
            transport.return_value.get.side_effect = OSError("connection refused")
            probe = probe_gateway("https://127.0.0.1:1", "DU123")
        self.assertEqual("failure", probe["state"])
        self.assertIn("connection refused", probe["error"])

    def test_healthy_paper_session_is_ok(self):
        responses = {"/iserver/auth/status": {"authenticated": True, "connected": True},
                     "/iserver/accounts": {"isPaper": True, "accounts": ["DU123"]}}
        with patch("atlaspm.monitoring.paper_status.PaperTransport") as transport:
            transport.return_value.get.side_effect = responses.get
            probe = probe_gateway("https://127.0.0.1:1", "DU123")
        self.assertEqual("ok", probe["state"])
        self.assertTrue(probe["account_selected"])


class JournalStatusSnapshotTests(unittest.TestCase):
    def claim(self, journal, run="run-1"):
        journal.claim({"id": run, "account_id_sha256": ACCOUNT, "execution_session": "2024-11-29"},
                      {"observed_at": "2024-11-29T20:00:00+00:00",
                       "next_day_snapshot": {"cash": {"amount": "100"}},
                       "broker_estimates": [{"symbol": "ABC", "ticket": {"cOID": "c1", "quantity": 10}}]})

    def test_followup_assignment_persists_and_validates(self):
        with tempfile.TemporaryDirectory() as workdir:
            journal = PaperJournal(Path(workdir) / "workbench.sqlite3")
            self.claim(journal)
            record = journal.followup("run-1", " 张三 ", "日终挂单跟进")
            self.assertEqual("张三", record["owner"])
            snapshot = journal.status_snapshot()
            self.assertEqual([("张三", "日终挂单跟进")],
                             [(item["owner"], item["note"]) for item in snapshot["batches"][0]["followups"]])
            self.assertEqual([("c1", "ABC", "not_sent", None)],
                             [(o["client_id"], o["symbol"], o["state"], o["last_event_at"])
                              for o in snapshot["batches"][0]["orders"]])
            with self.assertRaisesRegex(ValueError, "explicit owner"):
                journal.followup("run-1", "  ")
            with self.assertRaisesRegex(ValueError, "batch not found"):
                journal.followup("missing", "张三")
            with self.assertRaisesRegex(ValueError, "256 characters"):
                journal.followup("run-1", "张三", "x" * 257)

    def test_control_state_appears_in_snapshot(self):
        with tempfile.TemporaryDirectory() as workdir:
            journal = PaperJournal(Path(workdir) / "workbench.sqlite3")
            self.claim(journal)
            journal.control(ACCOUNT, stopped=True, reason="监控演练")
            snapshot = journal.status_snapshot()
            self.assertTrue(snapshot["controls"][ACCOUNT]["stopped"])
            self.assertEqual("监控演练", snapshot["controls"][ACCOUNT]["last_event"]["reason"])
            report = paper_status_report(snapshot, [reviewed_run()], now=NOW)
            self.assertEqual([ACCOUNT[:12]], report["stopped_accounts"])


class CliTests(unittest.TestCase):
    def run_cli(self, argv):
        with patch.object(sys, "argv", ["paper_status", *argv]), patch("sys.stdout", new_callable=StringIO) as out:
            code = main()
        return code, json.loads(out.getvalue())

    def test_report_on_empty_journal_is_ok(self):
        with tempfile.TemporaryDirectory() as workdir:
            code, payload = self.run_cli(["report", "--db", str(Path(workdir) / "workbench.sqlite3")])
        self.assertEqual(0, code)
        self.assertEqual("ok", payload["state"])
        self.assertEqual("missing", payload["close_task"]["state"])

    def test_probe_requires_du_account(self):
        with tempfile.TemporaryDirectory() as workdir:
            code, payload = self.run_cli(["report", "--probe", "--account", "U1",
                                          "--db", str(Path(workdir) / "workbench.sqlite3")])
        self.assertEqual(2, code)
        self.assertEqual("blocked", payload["status"])

    def test_assign_requires_batch_and_owner(self):
        with tempfile.TemporaryDirectory() as workdir:
            code, payload = self.run_cli(["assign", "--batch", "run-1",
                                          "--db", str(Path(workdir) / "workbench.sqlite3")])
        self.assertEqual(2, code)
        self.assertEqual("blocked", payload["status"])

    def test_assign_then_report_shows_owner(self):
        with tempfile.TemporaryDirectory() as workdir, chdir(workdir):
            db = str(Path(workdir) / "workbench.sqlite3")
            journal = PaperJournal(Path(db))
            journal.claim({"id": "run-1", "account_id_sha256": ACCOUNT, "execution_session": "2024-11-29"},
                          {"observed_at": "2024-11-29T20:00:00+00:00",
                           "next_day_snapshot": {"cash": {"amount": "100"}},
                           "broker_estimates": [{"symbol": "ABC", "ticket": {"cOID": "c1", "quantity": 10}}]})
            code, payload = self.run_cli(["assign", "--batch", "run-1", "--owner", "李四", "--db", db])
            self.assertEqual(0, code)
            self.assertEqual("李四", payload["owner"])
            output = Path(workdir) / "local_data" / "status.json"
            code, payload = self.run_cli(["report", "--db", db, "--output", str(output)])
            self.assertEqual(0, code)
            # not_sent 订单不构成跟进；状态 ok
            self.assertEqual("ok", payload["state"])
            self.assertTrue(output.exists())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(payload["generated_at"], saved["generated_at"])


if __name__ == "__main__":
    unittest.main()
