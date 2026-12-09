import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime

from shaq_daily_oracle.minute_settlements import MinuteStore
from test_minute_settlements import records


class MinuteObservationIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.days = ['2026-09-09', '2026-09-10', '2026-09-11', '2026-09-14']
        writer = MinuteStore(self.root)
        self.expected = {}
        for day in self.days:
            self.expected[day] = writer.observe(day, ['AAA'], records(day), provider='yfinance',
                observed_at=datetime.fromisoformat(day+'T16:10:00-04:00'))
        self.store = MinuteStore(self.root)

    def test_different_dates_do_not_reparse_all_unchanged_observations(self):
        reads = []
        original = Path.read_text
        def read(path, *args, **kwargs):
            if path.parent.name == 'observations': reads.append(path)
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', read):
            actual = {day: self.store.snapshot(day, ['AAA']) for day in self.days}
        self.assertEqual(actual, self.expected)
        # One complete verification, then only the receipts for each requested day.
        self.assertEqual(len(reads), len(self.days) * 2)
        for path in set(reads): self.assertEqual(reads.count(path), 2)

    def test_unrelated_tampering_still_invalidates_the_verified_index(self):
        self.store.snapshot(self.days[0], ['AAA'])
        path = next(p for p in self.root.glob('*/observations/*.json')
                    if json.loads(p.read_text())['trade_date'] == self.days[-1])
        before = path.stat()
        path.write_bytes(path.read_bytes().replace(b'100', b'200'))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            self.store.snapshot(self.days[1], ['AAA'])

    def test_observation_change_during_indexing_is_retried_without_publishing_cache(self):
        original = Path.read_text
        changed = False
        def read(path, *args, **kwargs):
            nonlocal changed
            content = original(path, *args, **kwargs)
            if path.parent.name == 'observations' and not changed:
                changed = True
                before = path.stat()
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000))
            return content
        with patch.object(Path, 'read_text', read):
            with self.assertRaisesRegex(ValueError, 'changed during verification'):
                self.store.snapshot(self.days[0], ['AAA'])
        self.assertEqual(self.store.snapshot(self.days[0], ['AAA']), self.expected[self.days[0]])


if __name__ == '__main__': unittest.main()
