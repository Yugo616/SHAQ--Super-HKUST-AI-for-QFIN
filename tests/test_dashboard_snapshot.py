import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_dashboard_verified_cache as fixtures
from shaq_daily_oracle.research_dashboard import ResearchDashboardIndex


class DashboardSnapshotTests(unittest.TestCase):
    def test_reopening_shows_last_view_without_scanning_source_files(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            batch, _ = fixtures.VerifiedDetailCacheTests().make_batch(root)
            first = ResearchDashboardIndex(batches_root=root/'batches', database=root/'index.sqlite3')
            expected = first.overview()
            reopened = ResearchDashboardIndex(batches_root=root/'batches', database=root/'index.sqlite3')
            with patch.object(reopened, 'rebuild', side_effect=AssertionError('startup must not scan')):
                actual = reopened.cached_overview()
            self.assertTrue(actual['loading'])
            self.assertTrue(actual['cached'])
            self.assertEqual(actual['daily_results'], expected['daily_results'])
            self.assertEqual(actual['virtual_accounts'], expected['virtual_accounts'])
            self.assertIsNone(actual['latest'])  # Do not duplicate prompts in the display snapshot.
            self.assertEqual(actual['batches'][0]['batch_id'], batch)

    def test_changed_evidence_is_still_checked_when_history_refreshes(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            _, evidence = fixtures.VerifiedDetailCacheTests().make_batch(root)
            view = ResearchDashboardIndex(batches_root=root/'batches', database=root/'index.sqlite3')
            view.overview()
            (evidence/'raw/market.json').write_text('{}')
            self.assertTrue(view.cached_overview()['cached'])
            refreshed = view.overview()
            self.assertFalse(refreshed['batches'][0]['source_valid'])
            self.assertEqual(refreshed['daily_results'][0]['status'], 'engineering_failure')

    def test_missing_or_corrupt_snapshot_returns_loading_state(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            view = ResearchDashboardIndex(batches_root=root/'batches', database=root/'index.sqlite3')
            self.assertEqual(view.cached_overview(), {'loading': True})
            view.overview()
            path = root/'index.overview.json'
            value = json.loads(path.read_text())
            value['dashboard']['daily_results'] = [{'invented': True}]
            path.write_text(json.dumps(value))
            self.assertEqual(view.cached_overview(), {'loading': True})

    def test_snapshot_write_failure_does_not_hide_verified_history(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            view = ResearchDashboardIndex(batches_root=root/'batches', database=root/'index.sqlite3')
            with patch('shaq_daily_oracle.settings._atomic_json', side_effect=OSError('disk full')):
                self.assertEqual(view.overview()['daily_results'], [])
