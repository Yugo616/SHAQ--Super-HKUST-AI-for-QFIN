"""Every report view preserves original evidence and generated wording across locales."""
import json
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import unittest


class OriginalTextParser(HTMLParser):
    def __init__(self, html, original):
        super().__init__(convert_charrefs=True)
        self.stack, self.original, self.protected, self.unprotected = [], original, 0, 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag not in {'br', 'input', 'img', 'hr', 'col', 'meta', 'link'}:
            self.stack.append((tag, dict(attrs).get('translate') == 'no'))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                self.stack = self.stack[:index]
                break

    def handle_data(self, value):
        if self.original in value:
            if any(protected for _, protected in self.stack):
                self.protected += 1
            else:
                self.unprotected += 1


class OriginalReportMarkupTests(unittest.TestCase):
    def test_recovered_synthesis_operator_and_comparison_reports_keep_original_text(self):
        script = r'''
const fs=require('node:fs'),vm=require('node:vm');
const original='需求：弱；供给：稳定';
const row={symbol:'AAA',domain:'market',direction:'neutral',verdict:'neutral',thesis:original,
 antithesis:original,resolution:original,comparison:original,unknowns:[original],invalidation:[original]};
const batch={variants:{v:{predictions:[],synthesis:{decisions:[row]}}},evidence:{},
 candidate_recoveries:{v:{reports_by_symbol:{AAA:[row]},adversary_by_symbol:{AAA:{strongest_countercase:original}}}}};
const esc=v=>String(v??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const wb=fs.readFileSync('src/shaq_daily_oracle/desktop/workbench.js','utf8');
const review=fs.readFileSync('src/shaq_daily_oracle/desktop/review.js','utf8');
const comparison=fs.readFileSync('src/shaq_daily_oracle/desktop/comparison.js','utf8');
const outputs={};
const context={window:{showCandidate(){}},state:{selectedBatch:batch},document:{createElement:()=>({})},
 esc,dir:x=>x,moduleName:x=>x,qa:()=>[],notice:error=>{throw Error(error)},SHAQResults:{outcome:()=>({})}};
vm.createContext(context);
context.q=()=>({before:section=>{outputs.synthesis=section.innerHTML}});
vm.runInContext(wb.slice(wb.indexOf('const showCandidateBeforeSynthesis='),wb.indexOf('const renderBatchWithResearchProgress=')),context);
context.window.showCandidate('b','v','AAA');
const area={},adversary={},target={insertAdjacentHTML(){}};
context.window.showCandidate=()=>{};
context.q=selector=>({'#candidate-analysis .domains':area,'#candidate-analysis .adversary':adversary,'#candidate-analysis':target}[selector]||null);
vm.runInContext(review.slice(review.indexOf('const beforeCandidate='),review.indexOf('  renderHistory=function(){')),context);
context.window.showCandidate('b','v','AAA');outputs.recovered=area.innerHTML+(adversary.innerHTML||adversary.textContent);
const formal={},detail={},selector={value:'AAA'};
context.q=name=>({'#formal-detail':detail,'#formal-analysis':formal,'#formal-symbol':selector}[name]);
context.api=async()=>({trade_date:'2026-12-09',predictions:[],orders:[],reports_by_symbol:{AAA:[row]}});
vm.runInContext(wb.split('\n').find(line=>line.startsWith('async function showFormalRun(')),context);
vm.runInContext(comparison.slice(0,comparison.indexOf('async function showRunComparison(')),context);
outputs.comparison=vm.runInContext('SHAQComparison.html',context)({left:{},right:{},stocks:[{symbol:'AAA',left_reason:{decision_reason:original},right_reason:{decision_reason:original}}]});
(async()=>{await context.showFormalRun('run');outputs.formal=formal.innerHTML;console.log(JSON.stringify({original,outputs}))})()
 .catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run(['node', '-'], input=script, text=True,
                                cwd=Path(__file__).parents[1], capture_output=True, check=True)
        value = json.loads(result.stdout)
        for name, html in value['outputs'].items():
            with self.subTest(view=name):
                parsed = OriginalTextParser(html, value['original'])
                self.assertGreater(parsed.protected, 0)
                self.assertEqual(parsed.unprotected, 0)


if __name__ == '__main__':
    unittest.main()
