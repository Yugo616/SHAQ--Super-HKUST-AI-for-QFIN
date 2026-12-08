from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from shaq_daily_oracle.lab_service import LabService


class ResultRefreshTests(unittest.TestCase):
    def test_active_refresh_does_not_scan_history_again(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as name:
            service = self.service(Path(name))
            service.dashboard = SimpleNamespace(overview=Mock(side_effect=AssertionError('unnecessary scan')))
            with patch.object(service, 'result_refresh_status', return_value={'status': 'running', 'operation_id': 'busy'}):
                self.assertEqual(service.start_result_refresh()['status'], 'already_running')
            service.dashboard.overview.assert_not_called()

    def test_already_checked_days_do_not_trigger_full_history_scan(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); service = self.service(root)
            (root/'batches/LAB-2026-11-05-fixture').mkdir(parents=True)
            (root/'minute_refresh_attempts.json').write_text(json.dumps({
                '2026-11-05': {'last_app_open_date': '2026-12-08', 'scheduled_offsets': [5,15,30,60]}}))
            service.dashboard = SimpleNamespace(overview=Mock(side_effect=AssertionError('unnecessary scan')))
            with patch('shaq_daily_oracle.lab_service.datetime') as clock:
                clock.now.return_value = datetime(2026,12,8,8,30,tzinfo=ZoneInfo('America/New_York'))
                self.assertEqual(service.start_result_refresh()['status'], 'not_due')
            service.dashboard.overview.assert_not_called()

    def test_database_lock_schedules_retry_without_repeating_daily_labels(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as name:
            service = self.service(Path(name))
            with patch('shaq_daily_oracle.lab_service.refresh_research_labels', return_value={
                    'refreshed_batches': ['LAB-saved'], 'failures': []}) as labels, \
                    patch.object(LabService, '_refresh_minute_accounts', side_effect=[
                        sqlite3.OperationalError('database is locked'),
                        {'refreshed_dates': [], 'failures': []}]):
                service.start_result_refresh(manual=True)
                failed = self.wait_status(service, {'partial_failure'})
                self.assertIsNotNone(failed['next_retry_at'])
                service.start_result_refresh(manual=True, retry_failed_only=True)
                final = self.wait_status(service, {'complete'})
                self.assertEqual(labels.call_count, 1)
                self.assertEqual(final['result']['refreshed_batches'], ['LAB-saved'])

    def service(self, root: Path) -> LabService:
        self.assertTrue(hasattr(LabService, "start_result_refresh"),
                        "Lab service needs an asynchronous result refresh operation")
        service = LabService.__new__(LabService)
        service.paths = SimpleNamespace(
            research_root=root, batches_root=root / "batches",
        )
        service.settings = SimpleNamespace(load=lambda: {"data_profile": {
            "profile_id": "fixture", "universe_file": "unused.csv",
            "market_provider": "yfinance",
        }})
        return service

    def wait_status(self, service: LabService, expected: set[str]) -> dict:
        # Includes real fsync/status publication on shared native CI machines;
        # this is a bounded test wait, not an application timeout or retry rule.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            value = service.result_refresh_status()
            if value.get("status") in expected:
                # The receipt is written before the worker's finally releases
                # its lock. Do not remove a Windows fixture while it is owned.
                owned = getattr(service, '_owned_result_refresh', None)
                if owned and owned[0] == value.get('operation_id'):
                    owned[1].join(max(0, deadline - time.monotonic()))
                    self.assertFalse(owned[1].is_alive(), 'refresh fixture worker did not finish')
                return value
            time.sleep(0.01)
        owned = getattr(service, '_owned_result_refresh', None)
        if owned:
            owned[1].join(3)
        self.fail(f"refresh did not reach {expected}: {service.result_refresh_status()}")

    def test_manual_and_auto_refresh_are_single_flight_across_instances(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "batches").mkdir()
            entered, release = threading.Event(), threading.Event()

            def labels(**kwargs):
                entered.set()
                release.wait(2)
                return {"refreshed_batches": ["LAB-fixture"], "failures": []}

            first, second = self.service(root), self.service(root)
            with patch("shaq_daily_oracle.lab_service.refresh_research_labels", side_effect=labels), \
                    patch.object(LabService, "_refresh_minute_accounts", return_value={
                        "refreshed_dates": ["2026-09-09"], "failures": [],
                    }):
                started = first.start_result_refresh(manual=True)
                self.assertTrue(entered.wait(1))
                competing = second.start_result_refresh(manual=False)
                self.assertEqual(started["status"], "running")
                self.assertEqual(competing["status"], "already_running")
                self.assertEqual(started["operation_id"], competing["operation_id"])
                release.set()
                completed = self.wait_status(first, {"complete", "partial_failure", "failed"})
            self.assertEqual(completed["status"], "complete", completed)

    def test_auto_honors_fifteen_minute_cadence_but_manual_can_retry(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "batches").mkdir()
            service = self.service(root)
            receipt = root / "label_refresh_status.json"
            receipt.write_text(json.dumps({
                "status": "failed", "operation_id": "prior",
                "attempted_at": "2099-01-01T09:00:00-05:00",
            }), encoding="utf-8")
            self.assertEqual(service.start_result_refresh(manual=False)["status"], "not_due")
            with patch("shaq_daily_oracle.lab_service.refresh_research_labels", return_value={
                    "refreshed_batches": [], "failures": [{"batch_id": "LAB-x", "message": "offline"}],
                 }), patch.object(LabService, "_refresh_minute_accounts", return_value={
                    "refreshed_dates": [], "failures": [],
                 }):
                self.assertEqual(service.start_result_refresh(manual=True)["status"], "running")
                completed = self.wait_status(service, {"partial_failure", "failed"})
            self.assertEqual(completed["status"], "failed")
            self.assertEqual(completed["result"]["failures"][0]["message"], "offline")

    def test_desktop_bridge_exposes_async_refresh_without_model_arguments(self):
        from shaq_daily_oracle.desktop import DesktopBridge

        self.assertTrue(hasattr(DesktopBridge, "refresh_prices_and_results"),
                        "Desktop bridge must expose the manual refresh operation")
        bridge = DesktopBridge.__new__(DesktopBridge)
        bridge.lab = SimpleNamespace(start_result_refresh=lambda **kwargs: {
            "status": "running", "manual": kwargs["manual"],
        })
        value = bridge.refresh_prices_and_results()
        self.assertEqual(value, {"ok": True, "value": {"status": "running", "manual": True}})

    def test_stale_running_receipt_does_not_block_manual_retry(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "batches").mkdir()
            service = self.service(root)
            (root / "label_refresh_status.json").write_text(json.dumps({
                "status": "running", "operation_id": "crashed-process",
                "attempted_at": "2026-09-01T09:00:00-04:00",
            }), encoding="utf-8")
            with patch("shaq_daily_oracle.lab_service.refresh_research_labels", return_value={
                    "refreshed_batches": [], "failures": [],
                 }), patch.object(LabService, "_refresh_minute_accounts", return_value={
                    "refreshed_dates": [], "failures": [],
                 }):
                started = service.start_result_refresh(manual=True)
                self.assertEqual(started["status"], "running")
                self.assertNotEqual(started["operation_id"], "crashed-process")
                self.assertEqual(self.wait_status(service, {"complete"})["status"], "complete")

    def test_missing_daily_price_with_no_success_finishes_as_failed(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "batches").mkdir()
            service = self.service(root)
            missing = {"batch_id": "LAB-missing", "error_type": "MissingDailyPrice",
                       "message": "missing daily price: AAPL", "missing_symbols": ["AAPL"]}
            with patch("shaq_daily_oracle.lab_service.refresh_research_labels", return_value={
                    "refreshed_batches": [], "failures": [missing],
                 }), patch.object(LabService, "_refresh_minute_accounts", return_value={
                    "refreshed_dates": [], "failures": [],
                 }):
                service.start_result_refresh(manual=True)
                result = self.wait_status(service, {"complete", "partial_failure", "failed"})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_count"], 1)
        self.assertEqual(result["result"]["failures"][0]["missing_symbols"], ["AAPL"])


if __name__ == "__main__":
    unittest.main()
