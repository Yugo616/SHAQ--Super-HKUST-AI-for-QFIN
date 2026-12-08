import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from shaq_daily_oracle.desktop import DesktopBridge
from shaq_daily_oracle.lab_service import LabService


class DesktopBootstrapTests(unittest.TestCase):
    def test_home_state_survives_unavailable_history_without_showing_empty_results(self):
        with tempfile.TemporaryDirectory() as folder:
            service = LabService.__new__(LabService)
            service.paths = SimpleNamespace(research_root=Path(folder))
            service.settings = SimpleNamespace(public_settings=lambda: {'setup_complete': True})
            service.registry = SimpleNamespace(list_drafts=lambda **kw: [],
                selectable_versions=lambda: [{'author': 'team', 'version_id': 'method'}])
            def unavailable(): raise OSError('history temporarily unavailable')
            service.history_linked_versions = unavailable
            service.dashboard = SimpleNamespace(overview=unavailable, cached_overview=lambda: {'loading': True})
            service.data_status = lambda: {'status': 'available'}
            service.job_statuses = lambda **kwargs: []
            service.result_refresh_status = lambda: {'status': 'idle'}
            with patch('shaq_daily_oracle.lab_service.today_collection_status', return_value={'today_started': False}):
                state = service.state(include_history=False)
                with self.assertRaisesRegex(OSError, 'history temporarily unavailable'):
                    service.state()
            self.assertTrue(state['settings']['setup_complete'])
            self.assertEqual(state['versions'][0]['version_id'], 'method')
            self.assertEqual(state['dashboard'], {'loading': True})
            self.assertFalse(state['clock']['today_started'])

    def test_native_fixture_also_uses_the_bootstrap_contract(self):
        from shaq_daily_oracle.desktop import _bind_gui_smoke_fixture
        bridge = SimpleNamespace()
        fixture = {'dashboard': {'daily_results': [{'batch_id': 'fixture'}]}}
        _bind_gui_smoke_fixture(bridge, fixture, {})
        self.assertEqual(bridge.get_lab_bootstrap_state(), {'ok': True, 'value': fixture})

    def test_bootstrap_bridge_keeps_the_same_result_and_operator_contract(self):
        bridge = DesktopBridge.__new__(DesktopBridge)
        bridge.operator_status = {'safety_ready': False}
        bridge.paths = SimpleNamespace()
        calls = []
        bridge.lab = SimpleNamespace(state=lambda **kw: calls.append(kw) or {'dashboard': {'loading': True}})
        bridge._result = lambda action: {'ok': True, 'value': action()}
        with patch('shaq_daily_oracle.operator_control.status', return_value={'enabled': False}):
            result = bridge.get_lab_bootstrap_state()
        self.assertEqual(calls, [{'include_history': False}])
        self.assertEqual(result, {'ok': True, 'value': {'dashboard': {'loading': True},
            'operator_mode': {'safety_ready': False}, 'formal_operator': {'enabled': False}}})

    def test_native_ready_does_not_wait_for_full_history(self):
        import quickjs
        source = (Path(__file__).resolve().parents[1]/'src/shaq_daily_oracle/desktop/app.js').read_text()
        start = source.index('async function startDesktop()')
        function = source[start:source.index("qa('.nav')", start)]
        js = quickjs.Context()
        js.eval('''
            const events=[];
            async function loadState(showError,method){events.push(method); return true;}
            function load(){events.push('full_history');return new Promise(()=>{});}
            async function api(name){events.push(name);return {};}
            let ready=false;
        ''')
        js.eval(function+';startDesktop().then(()=>{ready=true});')
        while js.execute_pending_job(): pass
        self.assertTrue(js.eval('ready'), 'The initial page is blocked by the full history request')
        self.assertEqual(json.loads(js.eval('JSON.stringify(events)')),
            ['get_lab_bootstrap_state', 'confirm_desktop_ready', 'full_history'])

    def test_background_history_failure_can_recover_without_losing_the_workbench(self):
        import quickjs
        source = (Path(__file__).resolve().parents[1]/'src/shaq_daily_oracle/desktop/app.js').read_text()
        function = source[source.index('async function loadState('):source.index('function pageSnapshot(')]
        js = quickjs.Context()
        js.eval('''
            const state={page:'history',data:{settings:{setup_complete:true},
                dashboard:{loading:true,cached:true,daily_results:[{batch_id:'cached'}]}}};
            function load(){};
            function q(){return null;}
            const window={scrollY:0,scrollTo:()=>{}};
            let fail=true,rendered=0,warmed=0;
            async function api(){if(fail)throw Error('unavailable');return {settings:{setup_complete:true},dashboard:{daily_results:[{batch_id:'saved'}]}};}
            function renderPage(){rendered++;}
            function render(){rendered++;}
            function notice(){};
            function preserveReadingView(){return ()=>{};}
            function pageSnapshot(value){return JSON.stringify(value);}
            const SHAQReplayCache={warm:()=>{warmed++;}};
        ''')
        js.eval(function+';loadState(false);')
        while js.execute_pending_job(): pass
        self.assertTrue(js.eval('state.data.settings.setup_complete'))
        self.assertEqual(json.loads(js.eval('JSON.stringify(state.data.dashboard)')),
                         {'loading': False, 'load_error': True, 'cached': True,
                          'daily_results': [{'batch_id': 'cached'}]})
        self.assertEqual(js.eval('warmed'), 0)
        js.eval('fail=false;loadState();')
        while js.execute_pending_job(): pass
        self.assertEqual(json.loads(js.eval('JSON.stringify(state.data.dashboard.daily_results)')),
                         [{'batch_id': 'saved'}])
        self.assertEqual(js.eval('warmed'), 1)
        # A later transient failure must keep already verified results visible.
        js.eval('fail=true;loadState(false);')
        while js.execute_pending_job(): pass
        self.assertEqual(js.eval('state.data.dashboard.daily_results[0].batch_id'), 'saved')

    def test_history_loading_and_retry_do_not_present_an_empty_account(self):
        import quickjs
        source = (Path(__file__).resolve().parents[1]/'src/shaq_daily_oracle/desktop/review.js').read_text()
        start = source.index('renderHistory=function(){')
        function = source[start:source.index('\n  };', start)+5]
        js = quickjs.Context()
        js.eval('''
            const state={data:{dashboard:{loading:true}}};
            const nodes={};
            function q(id){return nodes[id]||(nodes[id]={});}
            let requests=0;
            function load(){requests++;return Promise.resolve();}
        ''')
        js.eval(function+';renderHistory();')
        self.assertIn('正在读取历史记录', js.eval("q('#history').innerHTML"))
        self.assertNotIn('尚无', js.eval("q('#history').innerHTML"))
        js.eval('state.data.dashboard={load_error:true};renderHistory();')
        self.assertIn('重试', js.eval("q('#history').innerHTML"))
        js.eval("q('#retry-history').onclick();")
        self.assertTrue(js.eval('state.data.dashboard.loading'))
        self.assertEqual(js.eval('requests'), 1)
        self.assertIn('正在读取历史记录', js.eval("q('#history').innerHTML"))

    def test_automatic_refresh_waits_for_history_and_never_overlaps_itself(self):
        import quickjs
        source = (Path(__file__).resolve().parents[1]/'src/shaq_daily_oracle/desktop/app.js').read_text()
        start = source.index('async function checkResultRefreshDue()')
        function = source[start:source.index('async function startDesktop()', start)]
        js = quickjs.Context()
        js.eval('''
            const state={data:{dashboard:{loading:true}}};
            function load(){};
            let calls=0,finish;
            function api(){calls++;return new Promise(resolve=>{finish=resolve;});}
        ''')
        js.eval(function+';checkResultRefreshDue();')
        while js.execute_pending_job(): pass
        self.assertEqual(js.eval('calls'), 0)
        js.eval('state.data.dashboard={};load.pending=true;checkResultRefreshDue();')
        while js.execute_pending_job(): pass
        self.assertEqual(js.eval('calls'), 0)
        js.eval('load.pending=null;checkResultRefreshDue();checkResultRefreshDue();')
        while js.execute_pending_job(): pass
        self.assertEqual(js.eval('calls'), 1, 'A slow due check must not accumulate one scan every minute')
        js.eval('finish({});')
        while js.execute_pending_job(): pass
        js.eval('checkResultRefreshDue();')
        while js.execute_pending_job(): pass
        self.assertEqual(js.eval('calls'), 2, 'Later automatic checks must resume normally')

    def test_automatic_refresh_failure_does_not_disable_future_checks(self):
        import quickjs
        source = (Path(__file__).resolve().parents[1]/'src/shaq_daily_oracle/desktop/app.js').read_text()
        start = source.index('async function checkResultRefreshDue()')
        function = source[start:source.index('async function startDesktop()', start)]
        js = quickjs.Context()
        js.eval('''
            const state={data:{dashboard:{}}};
            function load(){};
            let calls=0;
            async function api(){calls++;throw Error('temporary failure');}
        ''')
        js.eval(function+';checkResultRefreshDue();')
        while js.execute_pending_job(): pass
        js.eval('checkResultRefreshDue();')
        while js.execute_pending_job(): pass
        self.assertEqual(js.eval('calls'), 2)

    def test_actual_periodic_timer_does_not_accumulate_slow_history_scans(self):
        import quickjs
        source = (Path(__file__).resolve().parents[1]/'src/shaq_daily_oracle/desktop/app.js').read_text()
        start = source.index('async function checkResultRefreshDue()')
        function = source[start:source.index('async function startDesktop()', start)]
        tail = source[source.index("qa('.nav').forEach"):]
        js = quickjs.Context()
        js.eval('''
            const state={data:{dashboard:{}}},timers=[];
            function load(){};
            function qa(){return [];}
            function q(){return {};}
            const window={addEventListener:()=>{}},document={addEventListener:()=>{}};
            function setInterval(fn,delay){timers.push({fn,delay});}
            let calls=0;
            function api(){calls++;return new Promise(()=>{});}
        ''')
        js.eval(function+tail)
        js.eval('for(let minute=0;minute<10;minute++)timers.find(timer=>timer.delay===60000).fn();')
        while js.execute_pending_job(): pass
        self.assertEqual(js.eval('calls'), 1)


if __name__ == '__main__': unittest.main()
