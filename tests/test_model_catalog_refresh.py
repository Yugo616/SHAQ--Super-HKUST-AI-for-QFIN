import json
import subprocess
import unittest
from pathlib import Path


DESKTOP = Path(__file__).parents[1] / 'src/shaq_daily_oracle/desktop'


class ModelCatalogRefreshTests(unittest.TestCase):
    def node(self, body, *, workbench=False):
        source = 'globalThis.window=globalThis;\n' + (DESKTOP / 'connections.js').read_text()
        if workbench:
            source += '\n' + (DESKTOP / 'workbench.js').read_text().split('const formalState=')[0]
            source += '\nglobalThis.qa=()=>[];'
        run = subprocess.run(['node', '-'], input=source + '\n' + body,
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_missing_saved_model_explains_why_selection_is_empty(self):
        result = self.node('''(async()=>{
const picker=SHAQConnections.modelPicker(async()=>({models:[{id:'new',label:'New'}]}),()=>{});
await picker.load({profile_id:'p',protocol:'codex-cli',model:'retired'});
console.log(JSON.stringify(picker.value));})();''')
        self.assertEqual(result['model'], '')
        self.assertIn('retired', result.get('message', ''))
        self.assertEqual([m['id'] for m in result['models']], ['new'])

    def test_unconfigured_connections_remain_reachable_without_changing_run_choice(self):
        result = self.node('''(async()=>{
const opened=[],nodes={};
globalThis.q=id=>nodes[id]||={isConnected:true,value:'',innerHTML:'',elements:{protocol:{options:[]}},
 classList:{remove(name){opened.push([id,name])}},scrollIntoView(){}};
const buttons=[['connect-codex','codex-cli','连接 Codex'],['connect-claude','claude-code','连接 Claude Code'],
 ['show-api-form','','连接 API']].map(([id,protocol,label])=>({id,dataset:{protocol},querySelector:()=>({textContent:label})}));
globalThis.qa=selector=>selector==='.connection-choice'?buttons:[];
q('#model-form').elements.protocol.options=[{value:'openai-responses'},{value:'anthropic-messages'}];
q('#connect-claude').click=()=>opened.push('claude');q('#show-api-form').click=()=>opened.push('api');
globalThis.esc=v=>v;globalThis.state={data:{settings:{model_profiles:[{profile_id:'mine',protocol:'codex-cli',model:'known'}]}}};
let calls=0;globalThis.api=async()=>{calls++;return {models:[{id:'known',label:'Known'}]}};
const choice={profile_id:'mine',model:'known'};await bindAnalysisModel('#profile','#model','#status','#refresh',choice);
const options=q('#profile').innerHTML;
q('#profile').value='';q('#profile').selectedOptions=[{dataset:{connectionAction:'connect-claude'}}];q('#profile').onchange();
q('#profile').value='';q('#profile').selectedOptions=[{dataset:{connectionAction:'show-api-form'}}];q('#profile').onchange();
console.log(JSON.stringify({options,opened,choice,selected:q('#profile').value,model:q('#model').value,calls}));})();''', workbench=True)
        self.assertIn('data-connection-action="connect-claude"', result['options'])
        self.assertIn('data-connection-action="show-api-form"', result['options'])
        self.assertNotIn('data-connection-action="connect-codex"', result['options'])
        self.assertEqual(result['choice'], {'profile_id': 'mine', 'model': 'known'})
        self.assertEqual(result['selected'], 'mine')
        self.assertEqual(result['model'], 'known')
        self.assertEqual(result['calls'], 1)
        self.assertIn('claude', result['opened'])
        self.assertIn('api', result['opened'])

    def test_saved_connections_use_their_catalog_without_duplicate_setup_entries(self):
        result = self.node('''(async()=>{
const nodes={};globalThis.q=id=>nodes[id]||={isConnected:true,value:'',innerHTML:'',elements:{protocol:{options:[]}}};
const buttons=[['connect-codex','codex-cli'],['connect-claude','claude-code'],['show-api-form','']]
 .map(([id,protocol])=>({id,dataset:{protocol},querySelector:()=>({textContent:id})}));
globalThis.qa=selector=>selector==='.connection-choice'?buttons:[];
q('#model-form').elements.protocol.options=[{value:'openai-responses'}];
globalThis.esc=v=>v;globalThis.state={data:{settings:{model_profiles:[
 {profile_id:'code',protocol:'codex-cli',model:'c'}, {profile_id:'claude',protocol:'claude-code',model:'a'},
 {profile_id:'api',protocol:'openai-responses',model:'b'}]}}};
const calls=[];globalThis.api=async(name,protocol)=>{calls.push([name,protocol]);return {models:[{id:'a',label:'A'}]}};
const choice={profile_id:'claude',model:'a'};await bindAnalysisModel('#profile','#model','#status','#refresh',choice);
console.log(JSON.stringify({options:q('#profile').innerHTML,choice,calls}));})();''', workbench=True)
        self.assertNotIn('data-connection-action=', result['options'])
        self.assertEqual(result['choice'], {'profile_id': 'claude', 'model': 'a'})
        self.assertEqual(result['calls'], [['list_local_models', 'claude-code']])

    def test_quiet_refresh_keeps_options_and_accepts_new_models(self):
        result = self.node('''(async()=>{
let release,call=0;const shown=[];
const picker=SHAQConnections.modelPicker(()=>++call===1?Promise.resolve({models:[{id:'old',label:'Old'}]}):
 new Promise(resolve=>release=resolve),v=>shown.push(v));
const profile={profile_id:'p',protocol:'codex-cli',model:'old'};
await picker.load(profile);const refresh=picker.load(profile,'old',{quiet:true});
const during=picker.value;release({models:[{id:'old',label:'Old'},{id:'new',label:'New'}]});await refresh;
console.log(JSON.stringify({during,after:picker.value}));})();''')
        self.assertEqual(result['during']['model'], 'old')
        self.assertEqual(result['during']['models'], [{'id': 'old', 'label': 'Old'}])
        self.assertEqual(result['after']['model'], 'old')
        self.assertEqual([m['id'] for m in result['after']['models']], ['old', 'new'])

    def test_user_choice_during_background_sync_is_not_overwritten(self):
        result = self.node('''(async()=>{
let release,call=0;const models=[{id:'a',label:'A'},{id:'b',label:'B'}];
const picker=SHAQConnections.modelPicker(()=>++call===1?Promise.resolve({models}):new Promise(r=>release=r),()=>{});
const profile={profile_id:'p',protocol:'codex-cli',model:'a'};await picker.load(profile);
const refresh=picker.load(profile,'a',{quiet:true});picker.choose('b');release({models});await refresh;
console.log(JSON.stringify(picker.value));})();''')
        self.assertEqual(result['model'], 'b')

    def test_quiet_outage_retains_verified_unsaved_choice_and_recovers(self):
        result = self.node('''(async()=>{
let call=0;const models=[{id:'saved',label:'Saved'},{id:'chosen',label:'Chosen'}];
const picker=SHAQConnections.modelPicker(async()=>{if(++call===2)throw Error('offline');return {models}},()=>{});
const profile={profile_id:'p',protocol:'claude-code',model:'saved'};await picker.load(profile);picker.choose('chosen');
await picker.load(profile,'chosen',{quiet:true});const offline=picker.value;
await picker.load(profile,'chosen',{quiet:true});console.log(JSON.stringify({offline,after:picker.value}));})();''')
        self.assertEqual(result['offline']['model'], 'chosen')
        self.assertIn('offline', result['offline']['message'])
        self.assertEqual(result['after']['model'], 'chosen')
        self.assertFalse(result['after'].get('message'))

    def test_quiet_refresh_does_not_reuse_another_connections_catalog(self):
        result = self.node('''(async()=>{
let call=0;const picker=SHAQConnections.modelPicker(async()=>{if(++call>1)throw Error('offline');
 return {models:[{id:'codex-only',label:'Codex'}]}},()=>{});
await picker.load({profile_id:'same',protocol:'codex-cli',model:'codex-only'});
await picker.load({profile_id:'same',protocol:'claude-code',model:''},'codex-only',{quiet:true});
console.log(JSON.stringify(picker.value));})();''')
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['models'], [])
        self.assertEqual(result['model'], '')

    def test_quiet_model_removal_clears_selection_without_substitution(self):
        result = self.node('''(async()=>{
let call=0;const picker=SHAQConnections.modelPicker(async()=>({models:++call===1?
 [{id:'a',label:'A'}]:[{id:'b',label:'B'}]}),()=>{});
const profile={profile_id:'p',protocol:'codex-cli',model:'a'};await picker.load(profile);
await picker.load(profile,'a',{quiet:true});console.log(JSON.stringify(picker.value));})();''')
        self.assertEqual(result['model'], '')
        self.assertIn('a', result.get('message', ''))

    def test_window_activation_and_network_recovery_sync_without_timers(self):
        result = self.node('''(async()=>{
globalThis.window=new EventTarget();globalThis.document=new EventTarget();document.hidden=false;
let count=0;globalThis.q=id=>id==='#run-model'?{refreshCatalog:async()=>{count++}}:null;
globalThis.setInterval=()=>{throw Error('polling is not allowed')};
bindModelCatalogSync();bindModelCatalogSync();
window.dispatchEvent(new Event('focus'));window.dispatchEvent(new Event('online'));
document.hidden=true;document.dispatchEvent(new Event('visibilitychange'));
document.hidden=false;document.dispatchEvent(new Event('visibilitychange'));
await Promise.resolve();console.log(JSON.stringify({count}));})();''', workbench=True)
        self.assertEqual(result['count'], 3)

    def test_selector_refresh_is_single_flight_and_does_not_rebuild_unchanged_options(self):
        result = self.node('''(async()=>{
let writes=0,release,calls=0;const nodes={};
globalThis.q=id=>nodes[id]||=(id==='#model'?{isConnected:true,value:'',_html:'',
 get innerHTML(){return this._html},set innerHTML(v){writes++;this._html=v}}:{value:'',innerHTML:''});
globalThis.state={data:{settings:{model_profiles:[{profile_id:'p',protocol:'codex-cli',model:'a'}]}}};
globalThis.esc=v=>v;const models=[{id:'a',label:'A'}];
globalThis.api=()=>{calls++;return calls===1?Promise.resolve({models}):new Promise(r=>release=r)};
const choice={profile_id:'p',model:'a'};await bindAnalysisModel('#profile','#model','#status','#refresh',choice);
const initialWrites=writes;const first=q('#model').refreshCatalog();const second=q('#model').refreshCatalog();
const during={value:q('#model').value,disabled:q('#model').disabled};release({models});await Promise.all([first,second]);
console.log(JSON.stringify({calls,during,writes: writes-initialWrites,choice}));})();''', workbench=True)
        self.assertEqual(result['calls'], 2)
        self.assertEqual(result['during'], {'value': 'a', 'disabled': False})
        self.assertEqual(result['writes'], 0)
        self.assertEqual(result['choice'], {'profile_id': 'p', 'model': 'a'})

    def test_preserved_panel_uses_current_connection_and_rejects_old_pending_result(self):
        result = self.node('''(async()=>{
const nodes={};globalThis.q=id=>nodes[id]||={isConnected:true,value:'',innerHTML:''};
globalThis.state={data:{settings:{model_profiles:[{profile_id:'p',protocol:'codex-cli',model:'old'}]}}};
globalThis.esc=v=>v;const calls=[];let release;
globalThis.api=async(name,protocol)=>{calls.push(protocol);if(calls.length===2)return new Promise(r=>release=r);
 return {models:[{id:protocol==='codex-cli'?'old':'new',label:'Model'}]}};
const choice={profile_id:'p',model:'old'};await bindAnalysisModel('#profile','#model','#status','#refresh',choice);
const old=q('#model').refreshCatalog();
state.data.settings.model_profiles=[{profile_id:'p',protocol:'claude-code',model:'new'}];
const current=q('#model').refreshCatalog();await Promise.resolve();
release({models:[{id:'old',label:'Old'}]});await Promise.all([old,current]);
console.log(JSON.stringify({calls,options:q('#model').innerHTML,choice}));})();''', workbench=True)
        self.assertEqual(result['calls'], ['codex-cli', 'codex-cli', 'claude-code'])
        self.assertIn('value="new"', result['options'])
        self.assertNotIn('value="old"', result['options'])
        self.assertEqual(result['choice']['model'], '')

    def test_visible_local_setup_syncs_current_models_without_overwriting_draft(self):
        result = self.node('''(async()=>{
globalThis.window=new EventTarget();globalThis.document=new EventTarget();document.hidden=false;
const nodes={};globalThis.q=id=>nodes[id]||={value:'',innerHTML:'',textContent:'',dataset:{},
 classList:{contains:()=>false,toggle(){},add(){},remove(){}},elements:{model:{value:''}}};
globalThis.qa=()=>[];globalThis.esc=v=>v;globalThis.state={data:{settings:{model_profiles:[]}}};
const calls=[];globalThis.api=async(name)=>{calls.push(name);return {models:[{id:calls.length===1?'old':'new',label:'Model'}]}};
await connectLocalModel('claude-code');q('#local-model-form').elements.model.value='editing-draft';
bindModelCatalogSync();window.dispatchEvent(new Event('online'));
await new Promise(resolve=>setImmediate(resolve));
console.log(JSON.stringify({calls,options:q('#local-model-options').innerHTML,draft:q('#local-model-form').elements.model.value}));})();''', workbench=True)
        self.assertEqual(result['calls'], ['list_local_models', 'list_local_models'])
        self.assertIn('value="new"', result['options'])
        self.assertEqual(result['draft'], 'editing-draft')

    def test_local_setup_marks_failed_refresh_and_clears_notice_after_recovery(self):
        result = self.node('''(async()=>{
const nodes={};globalThis.q=id=>nodes[id]||={value:'',innerHTML:'',textContent:'',dataset:{},
 classList:{toggle(){},add(){},remove(){}},elements:{model:{value:''}}};
globalThis.qa=()=>[];globalThis.esc=v=>v;globalThis.state={data:{settings:{model_profiles:[]}}};
let calls=0;globalThis.api=async()=>{if(++calls===2)throw Error('offline');return {models:[{id:'known',label:'Known'}]}};
await connectLocalModel('codex-cli');q('#local-model-form').elements.model.value='draft';
await refreshLocalModelCatalog({quiet:true});const failure=q('#model-status').textContent;
await refreshLocalModelCatalog({quiet:true});console.log(JSON.stringify({failure,
 after:q('#model-status').textContent,options:q('#local-model-options').innerHTML,draft:q('#local-model-form').elements.model.value}));})();''')
        self.assertIn('offline', result['failure'])
        self.assertNotIn('offline', result['after'])
        self.assertIn('value="known"', result['options'])
        self.assertEqual(result['draft'], 'draft')


if __name__ == '__main__':
    unittest.main()
