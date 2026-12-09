"""Data presentation preserves facts while formatting times and untrusted text."""
import json
import os
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import unittest


class DataMarkup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.times, self.text, self.tags, self.rows = [], [], [], 0
        self.current_time = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag == 'tr':
            self.rows += 1
        if tag == 'time':
            self.current_time = {'attrs': dict(attrs), 'text': []}

    def handle_data(self, value):
        self.text.append(value)
        if self.current_time is not None:
            self.current_time['text'].append(value)

    def handle_endtag(self, tag):
        if tag == 'time' and self.current_time is not None:
            self.times.append(self.current_time)
            self.current_time = None


class DataViewTests(unittest.TestCase):
    def render(self, items):
        source = (Path(__file__).parents[1] / 'src/shaq_daily_oracle/desktop/app.js').read_text()
        functions = source[source.index('function renderData()'):source.index('async function loadBatch(')]
        script = '''
const target={innerHTML:''}, q=()=>target;
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const state={data:{data_status:{items:ITEMS}}};
''' .replace('ITEMS', json.dumps(items)) + functions + '\nrenderData();process.stdout.write(target.innerHTML);'
        result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True,
                                env={**os.environ, 'TZ': 'Pacific/Honolulu'}, check=True)
        return DataMarkup(result.stdout)

    def test_timestamps_use_new_york_time_across_dst_and_retain_original(self):
        stamps = ['2026-12-08T13:58:30Z', '2026-07-09T12:58:30Z']
        view = self.render([{'name': str(i), 'updated_at': stamp} for i, stamp in enumerate(stamps)])
        self.assertEqual([t['attrs']['datetime'] for t in view.times], stamps)
        self.assertEqual([' '.join(t['text']) for t in view.times],
                         ['2026-12-08 08:58:30', '2026-07-09 08:58:30'])

    def test_missing_or_unzoned_times_are_not_assigned_an_invented_timezone(self):
        view = self.render([{'name': 'missing', 'updated_at': None},
                            {'name': 'invalid', 'updated_at': 'not a timestamp'},
                            {'name': 'overflow', 'updated_at': '2026-02-31T08:58:30Z'},
                            {'name': 'local', 'updated_at': '2026-12-08T08:58:30'}])
        self.assertEqual(view.times, [])
        self.assertIn('not a timestamp', view.text)
        self.assertIn('2026-02-31T08:58:30Z', view.text)
        self.assertIn('2026-12-08T08:58:30', view.text)
        self.assertIn('—', view.text)

    def test_all_rows_notes_and_statuses_survive_with_html_escaped(self):
        hostile = '<img src=x onerror="alert(1)">'
        items = [{'name': f'股票-{i}', 'source': hostile, 'note': hostile,
                  'coverage': f'覆盖-{i}', 'status': 'historical' if i % 2 else 'provider_error'}
                 for i in range(40)]
        view = self.render(items)
        self.assertEqual(view.rows, len(items) + 1)
        self.assertNotIn('img', view.tags)
        self.assertNotIn('script', view.tags)
        for item in items:
            self.assertIn(item['name'], view.text)
            self.assertIn(item['coverage'], view.text)
        self.assertEqual(view.text.count(hostile), len(items) * 2)
        self.assertEqual(view.text.count('历史记录'), 20)
        self.assertEqual(view.text.count('接口故障'), 20)

    def test_public_source_collection_status_uses_the_same_label_as_market_data(self):
        view = self.render([{'name': '行情', 'status': 'fresh'},
                            {'name': '公开利率', 'status': 'collected'}])
        self.assertEqual(view.text.count('已采集'), 2)
        self.assertNotIn('collected', view.text)


if __name__ == '__main__':
    unittest.main()
