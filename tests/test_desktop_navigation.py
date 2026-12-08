import json
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).parents[1] / 'src/shaq_daily_oracle/desktop'


class DesktopNavigationTests(unittest.TestCase):
    def test_changing_work_surface_starts_at_top_without_scrolling_background_refresh(self):
        source = (ROOT / 'workbench.js').read_text()
        function = re.search(r'showPage=function\(page\)\{.*?\};', source, re.S).group()
        script = '''
const state={page:'history'},scrolls=[],nodes=new Map();
function q(key){if(!nodes.has(key))nodes.set(key,{classList:{add(){},remove(){}},setAttribute(){},removeAttribute(){}});return nodes.get(key)}
const qa=()=>[],renderPage=()=>{},window={scrollTo:(...args)=>scrolls.push(args)};
''' + function + '''
showPage('editor');const afterSwitch=scrolls.length;
showPage('editor');console.log(JSON.stringify({afterSwitch,afterRefresh:scrolls.length,title:q('#page-title').textContent}));
'''
        value = json.loads(subprocess.check_output(['node','-'],input=script,text=True))
        self.assertEqual(value, {'afterSwitch':1,'afterRefresh':1,'title':'修改方法'})

    def test_result_symbol_is_a_native_keyboard_action(self):
        script = (ROOT / 'accounts.js').read_text() + '\n' + (ROOT / 'review.js').read_text() + '''
const html=SHAQResults.dailyHtml([{batch_id:'sample',variant_key:'team/main',trade_date:'2026-09-09',predictions:[{symbol:'AAA',direction:'bullish'}]}]);
console.log(JSON.stringify(html));
'''
        html = json.loads(subprocess.check_output(['node','-'],input=script,text=True))
        self.assertRegex(html, r'<button[^>]+aria-label="查看 AAA 分析"[^>]*>AAA</button>')
