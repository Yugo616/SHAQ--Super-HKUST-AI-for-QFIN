import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import test_research_batch as fixtures
from shaq_daily_oracle.hashing import sha256_payload
from shaq_daily_oracle.lab_service import LabService
from shaq_daily_oracle.minute_settlements import MINUTE_NAMESPACE, MinuteStore, settlement_due_dates
from shaq_daily_oracle.research_batch import ResearchBatchRunner, freeze_evidence_bundle, load_frozen_evidence
from shaq_daily_oracle.research_dashboard import ResearchDashboardIndex


class SettlementCheckCacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.batches = self.root / 'batches'
        self.batches.mkdir()
        self.source = self.batches / 'LAB-2026-11-05-test' / 'labels.json'
        self.source.parent.mkdir()
        self.source.write_text('{"revision":1}')
        self.rows = [{'trade_date': '2026-11-05', 'minute': {'status': 'final'},
                      'labels': {'AAA': {'status': 'final'}}}]

    def dashboard(self):
        dashboard = ResearchDashboardIndex(batches_root=self.batches, database=self.root / 'index.sqlite')
        dashboard.overview = Mock(return_value={'daily_results': self.rows})
        dashboard.account_rows = Mock(side_effect=lambda rows: rows)
        return dashboard

    def test_another_worker_reuses_only_unchanged_verified_due_metadata(self):
        first = self.dashboard()
        self.assertEqual(first.settlement_check_rows(), self.rows)
        second = self.dashboard()
        second.overview.side_effect = AssertionError('idle wake repeated the full overview')
        self.assertEqual(second.settlement_check_rows(), self.rows)
        second.overview.assert_not_called()

    def test_same_size_edit_with_restored_mtime_requires_full_validation(self):
        self.dashboard().settlement_check_rows()
        before = self.source.stat()
        self.source.write_text('{"revision":2}')
        os.utime(self.source, ns=(before.st_atime_ns, before.st_mtime_ns))
        second = self.dashboard()
        second.settlement_check_rows()
        second.overview.assert_called_once()

    def test_new_result_minute_exception_or_identity_invalidates_check(self):
        for folder in ['batches/LAB-2026-11-06-new',
                       'minute_observations_v1/hash/observations', 'entry_exceptions',
                       'model_identity_links', 'model_annotations', 'hidden_history']:
            with self.subTest(folder=folder):
                self.dashboard().settlement_check_rows()
                path = self.root / folder / 'new.json'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{}')
                changed = self.dashboard()
                changed.settlement_check_rows()
                changed.overview.assert_called_once()

    def test_invalid_evidence_cannot_leave_an_empty_cached_decision(self):
        dashboard = self.dashboard()
        dashboard.overview.return_value = {'daily_results': [],
                                          'batches': [{'source_valid': False}]}
        self.assertEqual(dashboard.settlement_check_rows(), [])
        self.assertFalse(dashboard.database.with_suffix('.settlement-check.json').exists())

    def test_tampered_cache_never_suppresses_a_refresh(self):
        dashboard = self.dashboard()
        dashboard.settlement_check_rows()
        path = dashboard.database.with_suffix('.settlement-check.json')
        saved = json.loads(path.read_text())
        saved['rows'] = []
        path.write_text(json.dumps(saved))
        dashboard.settlement_check_rows()
        self.assertEqual(dashboard.overview.call_count, 2)

    def test_sources_changing_during_validation_are_not_cached(self):
        dashboard = self.dashboard()
        def validate():
            self.source.write_text('{"revision":2}')
            return {'daily_results': self.rows}
        dashboard.overview.side_effect = validate
        dashboard.settlement_check_rows()
        self.assertFalse(dashboard.database.with_suffix('.settlement-check.json').exists())

    def test_check_does_not_consume_a_retry_or_store_financial_results(self):
        self.rows[0]['balance'] = 12345
        dashboard = self.dashboard()
        rows = dashboard.settlement_check_rows()
        self.assertNotIn('balance', rows[0])
        self.assertFalse((self.root / 'minute_refresh_attempts.json').exists())
        dashboard.overview.assert_called_once()


class SettlementCheckRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.day = '2026-09-04'
        self.now = datetime(2026, 12, 8, 18, tzinfo=ZoneInfo('America/New_York'))
        fixture = fixtures.ResearchBatchTests()
        registry = fixture.registry(self.root)
        runner = ResearchBatchRunner(batches_root=self.root/'batches', cache_root=self.root/'cache',
                                    registry=registry, integration_policy=fixture.policy())
        self.batch_ids, evidence_roots = [], []
        for name, as_of, completed in [('old', '08:49:00', '08:55:00'),
                                      ('new', '08:49:01', '09:05:00')]:
            def freeze(**kwargs):
                kwargs['as_of_et'] = f'{self.day}T{as_of}-04:00'
                return freeze_evidence_bundle(**kwargs)

            with patch.object(fixtures, 'freeze_evidence_bundle', side_effect=freeze):
                staged = fixture.evidence(self.root/name)
            destination = self.root/'evidence'/staged.manifest['evidence_hash']
            destination.parent.mkdir(parents=True, exist_ok=True)
            staged.root.replace(destination)
            with patch('shaq_daily_oracle.research_batch.datetime', wraps=datetime) as clock:
                clock.now.return_value = datetime.fromisoformat(f'{self.day}T{completed}-04:00')
                result = runner.run(evidence=load_frozen_evidence(destination),
                                    variants=[fixture.main_variant(registry)],
                                    profile=fixture.profile(), secret='test', caller=fixtures.FakeModel())
            self.batch_ids.append(result['status']['batch_id'])
            evidence_roots.append(destination)

        self.dashboard = ResearchDashboardIndex(batches_root=self.root/'batches',
                                               database=self.root/'index.sqlite')
        rows = self.dashboard.overview()['daily_results']
        older = next(row for row in rows if row['batch_id'] == self.batch_ids[0])
        self.assertTrue(older['can_delete'])
        self.new_batch = self.root/'batches'/self.batch_ids[1]
        self.raw_evidence = evidence_roots[1]/'raw/market.json'
        labels = {'labels': {'AAPL': {'status': 'final', 'actual_direction': 'bullish',
                                      'official_unadjusted_open': 100,
                                      'official_unadjusted_close': 110}}}
        (self.new_batch/'labels.json').write_text(
            json.dumps(dict(labels, labels_sha256=sha256_payload(labels))), encoding='utf-8')
        records = {'AAPL': [{'timestamp': f'{self.day}T{time}-04:00', 'open': price, 'volume': 1000}
                            for time, price in [('09:31:00', 100), ('15:55:00', 110)]]}
        store = MinuteStore(self.root/MINUTE_NAMESPACE)
        for time in ['16:10:00', '16:20:00']:
            store.observe(self.day, ['AAPL'], records, provider='yfinance',
                          observed_at=datetime.fromisoformat(f'{self.day}T{time}-04:00'))
        self.dashboard.delete_history_result(older['batch_id'], older['variant_key'],
                                             older['variant_result_sha256'])
        self.assertEqual(self.due(self.dashboard.settlement_check_rows()), [])

    def due(self, rows):
        return settlement_due_dates(rows, self.now, {}, app_open=True)

    def test_changed_newer_evidence_cannot_suppress_hidden_predecessor_retry(self):
        before = self.raw_evidence.stat()
        self.raw_evidence.write_bytes(self.raw_evidence.read_bytes().replace(b'0.01', b'0.02'))
        os.utime(self.raw_evidence, ns=(before.st_atime_ns, before.st_mtime_ns))
        # Only the new result had final labels. Losing its verification makes
        # the older result visible again, with its original missing labels.
        live = self.dashboard.account_rows(self.dashboard.overview()['daily_results'])
        self.assertEqual([row['batch_id'] for row in live], [self.batch_ids[0]])
        self.assertEqual(self.due(live), [self.day])
        self.assertEqual(self.due(self.dashboard.settlement_check_rows()), [self.day])

    def test_removed_dependency_and_restoration_recheck_hidden_predecessor(self):
        dependencies = [self.raw_evidence,
                        next((self.new_batch/'skills').glob('*.json')),
                        next((self.new_batch/'model_calls').glob('*.json'))]
        for dependency in dependencies:
            with self.subTest(dependency=dependency.relative_to(self.root).as_posix()):
                self.assertEqual(self.due(self.dashboard.settlement_check_rows()), [])
                original = dependency.read_bytes()
                dependency.unlink()
                try:
                    reopened = ResearchDashboardIndex(batches_root=self.root/'batches',
                                                      database=self.root/'index.sqlite')
                    self.assertEqual(self.due(reopened.settlement_check_rows()), [self.day])
                finally:
                    dependency.write_bytes(original)
                self.assertEqual(self.due(self.dashboard.settlement_check_rows()), [])

    def test_false_positive_candidate_preserves_restored_batch_automatic_retry(self):
        # Keep one unhidden pending batch. Its raw evidence is intentionally
        # outside the candidate cache key, so losing it can leave a false due.
        shutil.rmtree(self.new_batch)
        for marker in (self.root/'hidden_history').glob('*.json'):
            marker.unlink()
        self.assertEqual(self.due(self.dashboard.settlement_check_rows()), [self.day])
        manifest = json.loads((self.root/'batches'/self.batch_ids[0]/'batch_manifest.json').read_text())
        raw = self.root/'evidence'/manifest['batch_identity']['evidence_hash']/'raw/market.json'
        original = raw.read_bytes()
        raw.unlink()
        self.assertEqual(self.due(self.dashboard.settlement_check_rows()), [self.day])

        service = LabService.__new__(LabService)
        service.paths = SimpleNamespace(research_root=self.root, batches_root=self.root/'batches')
        service.settings = SimpleNamespace(load=lambda: {'data_profile': {
            'profile_id': 'fixture', 'universe_file': 'unused.csv', 'market_provider': 'yfinance',
        }})
        service.dashboard = self.dashboard

        def history(symbols, *, interval, **kwargs):
            if interval == '1d':
                records = [{'timestamp': f'{self.day}T16:00:00-04:00', 'open': 100, 'close': 110}]
            else:
                self.assertEqual(interval, '1m')
                records = [{'timestamp': f'{self.day}T{time}-04:00', 'open': price, 'volume': 1000}
                           for time, price in [('09:31:00', 100), ('15:55:00', 110)]]
            return {symbol: records for symbol in symbols}

        provider = Mock()
        provider.history.side_effect = provider.fresh_history.side_effect = history
        with patch('shaq_daily_oracle.lab_service.datetime', wraps=datetime) as clock, \
                patch('shaq_daily_oracle.research_labels.datetime', wraps=datetime) as label_clock, \
                patch('shaq_daily_oracle.minute_settlements.datetime', wraps=datetime) as minute_clock, \
                patch('shaq_daily_oracle.lab_service._RefreshMarket', return_value=provider):
            clock.now.return_value = label_clock.now.return_value = minute_clock.now.return_value = self.now
            invalid = service.start_result_refresh()
            if invalid['status'] == 'running':
                # Also finish the real worker on the unfixed implementation,
                # so the red test cannot race its temporary-directory cleanup.
                service.wait_result_refresh(invalid['operation_id'], timeout=15)
                self.assertFalse(service._owned_result_refresh[1].is_alive())
            with self.subTest(state='invalid evidence'):
                self.assertEqual(invalid['status'], 'not_due')
                self.assertFalse((self.root/'minute_refresh_attempts.json').exists())
                provider.history.assert_not_called()
                provider.fresh_history.assert_not_called()

            raw.write_bytes(original)
            restored = service.start_result_refresh()
            with self.subTest(state='restored evidence'):
                self.assertEqual(restored['status'], 'running')
                result = service.wait_result_refresh(restored['operation_id'], timeout=15)
                self.assertFalse(service._owned_result_refresh[1].is_alive())
                self.assertEqual(result['status'], 'complete', result)
                self.assertEqual(result['result']['refreshed_batches'], [self.batch_ids[0]])
                self.assertEqual(result['result']['minute_settlement']['refreshed_dates'], [self.day])
                attempts = json.loads((self.root/'minute_refresh_attempts.json').read_text())
                self.assertEqual(attempts[self.day]['last_app_open_date'], self.now.date().isoformat())


if __name__ == '__main__':
    unittest.main()
