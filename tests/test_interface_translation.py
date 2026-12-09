"""Interface translation updates presentation without touching report or form data."""
import subprocess
from pathlib import Path
import unittest


ROOT = Path(__file__).parents[1]


class InterfaceTranslationTests(unittest.TestCase):
    def test_translation_templates_and_language_round_trip_preserve_dom_state(self):
        script = r'''
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
class Element {
  constructor(tag,attrs={},children=[]) {this.nodeType=1;this.tagName=tag.toUpperCase();this.attrs={...attrs};this.childNodes=children;for(const c of children)c.parentElement=this;}
  getAttribute(k){return Object.hasOwn(this.attrs,k)?this.attrs[k]:null;}
  setAttribute(k,v){this.attrs[k]=String(v);}
  hasAttribute(k){return Object.hasOwn(this.attrs,k);}
  closest(selector){for(let p=this;p;p=p.parentElement){if(p.attrs.translate==='no'||['SCRIPT','STYLE','TEXTAREA','PRE','CODE'].includes(p.tagName)||p.attrs.contenteditable==='true')return p;}return null;}
  get textContent(){return this.childNodes.map(c=>c.nodeValue??c.textContent).join('');}
  set textContent(value){this.childNodes=[{nodeType:3,nodeValue:value,parentElement:this}];}
  get value(){return this.attrs.value??this.textContent;}
}
const text=value=>({nodeType:3,nodeValue:value,parentElement:null});
const label=text('运行分析'),count=text('已选 2 个方法'),report=text('运行分析');
const button=new Element('button',{'aria-label':'运行分析'},[label]);
const note=new Element('p',{},[count]);
const original=new Element('p',{translate:'no'},[report]);
const input=new Element('input',{value:'运行分析',placeholder:'运行分析'});
const option=new Element('option',{},[text('运行分析')]);
const body=new Element('body',{},[button,note,original,input,option]);
const html=new Element('html',{},[body]);
let mutations,stored={};
const context={window:null,document:{documentElement:html,body,readyState:'complete',addEventListener(){}},
 localStorage:{getItem:k=>stored[k]??null,setItem:(k,v)=>stored[k]=v},
 MutationObserver:class {constructor(callback){mutations=callback;}observe(){}},
 SHAQ_LOCALES:{messages:{'运行分析':['執行分析','Analysis']},templates:[['已选 {count} 个方法','已選 {count} 個方法','{count} methods selected']]},
};context.window=context;
vm.createContext(context);vm.runInContext(fs.readFileSync('src/shaq_daily_oracle/desktop/i18n.js','utf8'),context);
const i18n=context.SHAQI18n;
assert.equal(i18n.text(' 运行分析 ','en'),' Analysis ');
assert.equal(i18n.text('已选 2 个方法','en'),'2 methods selected');
assert.equal(i18n.text('<script>raw</script>','en'),'<script>raw</script>');
assert.equal(i18n.text('Unknown source','en'),'Unknown source');
i18n.setLanguage('en');
assert.equal(label.nodeValue,'Analysis');assert.equal(count.nodeValue,'2 methods selected');
assert.equal(i18n.sourceText(button),'运行分析');
assert.equal(button.getAttribute('aria-label'),'Analysis');assert.equal(input.getAttribute('placeholder'),'Analysis');
assert.equal(report.nodeValue,'运行分析');assert.equal(input.value,'运行分析');assert.equal(option.value,'运行分析');
assert.equal(html.getAttribute('lang'),'en');
// Editing a module must mark its state without replacing localized label nodes.
button.dataset={};button.classList={add(){}};let changed;
context.renderEditor=()=>{};
context.q=selector=>selector==='.module-button.active'||selector==='[data-module="market-common-shock"]'?button:null;
context.qa=()=>[{addEventListener(type,callback){changed=callback;}}];
const workbench=fs.readFileSync('src/shaq_daily_oracle/desktop/workbench.js','utf8');
vm.runInContext(workbench.slice(workbench.indexOf('const renderEditableModules='),workbench.indexOf('const showOriginalCandidate=')),context);
context.renderEditor();changed();assert.equal(button.dataset.dirty,'true');
assert.equal(button.childNodes[0],label);
assert.equal(i18n.sourceText(button),'运行分析');
count.nodeValue='已选 3 个方法';mutations([{type:'characterData',target:count}]);
assert.equal(count.nodeValue,'3 methods selected');
i18n.setLanguage('zh-TW');assert.equal(label.nodeValue,'執行分析');assert.equal(count.nodeValue,'已選 3 個方法');
i18n.setLanguage('zh-CN');assert.equal(label.nodeValue,'运行分析');assert.equal(count.nodeValue,'已选 3 个方法');
assert.equal(button.getAttribute('aria-label'),'运行分析');assert.equal(body.childNodes[0],button);
assert.equal(body.childNodes[2],original);assert.equal(report.nodeValue,'运行分析');
assert.throws(()=>i18n.setLanguage('unsupported'));
'''
        result = subprocess.run(['node', '-'], input=script, text=True, cwd=ROOT,
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


    def test_catalog_translations_preserve_template_arguments(self):
        script = r'''const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const context={window:{}};vm.createContext(context);
vm.runInContext(fs.readFileSync('src/shaq_daily_oracle/desktop/locales.js','utf8'),context);
const {messages,templates}=context.window.SHAQ_LOCALES;
const fields=value=>[...new Set([...value.matchAll(/\{(\w+)\}/g)].map(x=>x[1]))].sort();
assert.ok(Object.keys(messages).length>0);
for(const [source,translations] of Object.entries(messages)){
 assert.equal(translations.length,2,source);
 for(const translated of translations){assert.ok(translated.trim(),source);assert.deepEqual(fields(translated),fields(source),source);}
}
for(const [source,...translations] of templates){
 assert.equal(translations.length,2,source);
 for(const translated of translations){assert.ok(translated.trim(),source);assert.deepEqual(fields(translated),fields(source),source);}
}
'''
        result = subprocess.run(['node', '-'], input=script, text=True, cwd=ROOT,
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
