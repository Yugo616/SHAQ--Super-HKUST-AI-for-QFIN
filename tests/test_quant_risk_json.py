import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT.parent/'src/shaq_daily_oracle/quant_risk_json.py'
SPEC = importlib.util.spec_from_file_location('quant_risk_json_under_test', SOURCE)
API = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(API)
predict_risk = API.predict_risk


def seal(model):
    unsigned = {key:value for key,value in model.items() if key != 'model_sha256'}
    model['model_sha256'] = hashlib.sha256(json.dumps(unsigned, sort_keys=True, separators=(',', ':'),
                                                     ensure_ascii=False).encode()).hexdigest()
    return model


class JsonInferenceTests(unittest.TestCase):
    def setUp(self):
        self.model = seal(dict(schema_version=1, feature_order=['a','b','c','d','e','f'],
            fit_last_date='2023-12-29', tail_probability=.95, tail_calibration=2.0,
            transform=dict(low=[-10.]*6, high=[10.]*6, center=[0.]*6, scale=[1.]*6, output_dtype='float32'),
            input_contract=dict(minimum_completed_history_sessions=60, missing_features='reject'),
            tree_info=[dict(tree_index=0, tree_structure=dict(split_feature=0, threshold=1.0,
                decision_type='<=', missing_type='None', default_left=True,
                left_child=dict(leaf_value=1.25), right_child=dict(leaf_value=2.5)))]))
        self.inputs = dict(forecast_date='2026-07-01', features=dict(a=1.00000001,b=0.,c=0.,d=0.,e=0.,f=0.),
                           sigma=.02, completed_history_sessions=60, latest_completed_session_date='2026-06-30',
                           expected_previous_session_date='2026-06-30', history_has_missing_sessions=False)

    def run_cli(self, raw, model=None, *, stdout=False, env=None):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);model_path=root/'model.json';inputs=root/'input.jsonl';output=root/'output.jsonl'
            model_path.write_text(json.dumps(self.model if model is None else model,ensure_ascii=False),encoding='utf-8')
            inputs.write_bytes(raw.encode('utf-8') if isinstance(raw,str) else raw)
            command=[sys.executable,'-S',str(SOURCE),'--model',str(model_path),'--inputs',str(inputs)]
            if not stdout:command+=['--output',str(output)]
            run=subprocess.run(command,capture_output=True,text=True,encoding='utf-8',env=env)
            text=run.stdout if stdout else output.read_text(encoding='utf-8') if output.exists() else None
            return run,text

    def test_bad_json_is_a_result_without_losing_other_rows(self):
        good=json.dumps(dict(symbol='AAA',inputs=self.inputs))
        raw=good+'\n\n{bad private-source-token}\n'+good+'\n'
        run,text=self.run_cli(raw)
        self.assertEqual(run.returncode,0,run.stderr)
        rows=[json.loads(line) for line in text.splitlines()]
        self.assertEqual([r['row_index'] for r in rows],[1,3,4])
        self.assertEqual([r['status'] for r in rows],['available','unavailable','available'])
        self.assertEqual(rows[1]['reason'],'invalid_json')
        self.assertEqual(rows[0]['absolute_return_quantile'],.05)
        self.assertEqual(rows[2]['absolute_return_quantile'],.05)
        self.assertNotIn('private-source-token',text+run.stderr)

    def test_input_errors_have_safe_identity_and_fixed_reasons(self):
        missing=copy.deepcopy(self.inputs);del missing['features']['b']
        invalid_date=dict(self.inputs,forecast_date='private-date-token')
        records=[dict(symbol='BAD',request_id='request-1',candidate_id=123,inputs=missing,note='private-note'),
                 dict(symbol={'secret':'private-identity'},forecast_id='forecast-2',inputs=invalid_date),
                 None,dict(symbol='BAD-SHAPE',inputs=[]),dict(symbol='GOOD',inputs=self.inputs)]
        run,text=self.run_cli('\n'.join(json.dumps(r) for r in records)+'\n')
        self.assertEqual(run.returncode,0,run.stderr)
        rows=[json.loads(line) for line in text.splitlines()]
        self.assertEqual([r['status'] for r in rows],['unavailable']*4+['available'])
        self.assertTrue(all(r['reason']=='invalid_input' for r in rows[:4]))
        self.assertEqual(rows[0]['request_id'],'request-1')
        self.assertNotIn('candidate_id',rows[0]);self.assertNotIn('symbol',rows[1])
        self.assertEqual(rows[1]['forecast_id'],'forecast-2')
        self.assertNotIn('private-',text+run.stderr)
        self.assertTrue(all('features' not in r and 'inputs' not in r and 'note' not in r for r in rows))

    def test_bad_encoding_is_isolated_and_unicode_identity_survives_c_locale(self):
        good=json.dumps(dict(symbol='股票甲',candidate_id='候选甲',inputs=self.inputs),ensure_ascii=False).encode('utf-8')
        env=dict(os.environ,LC_ALL='C',PYTHONUTF8='0',PYTHONCOERCECLOCALE='0')
        run,text=self.run_cli(good+b'\n\xff\n'+good+b'\n',stdout=True,env=env)
        self.assertEqual(run.returncode,0,run.stderr)
        rows=[json.loads(line) for line in text.splitlines()]
        self.assertEqual(rows[1]['reason'],'invalid_encoding')
        self.assertEqual(rows[0]['symbol'],'股票甲');self.assertEqual(rows[2]['candidate_id'],'候选甲')

    def test_bad_unvisited_model_branch_is_a_global_failure(self):
        model=copy.deepcopy(self.model)
        model['tree_info'][0]['tree_structure']['right_child']['leaf_value']='invalid leaf'
        run,text=self.run_cli(json.dumps(self.inputs)+'\n',seal(model))
        self.assertNotEqual(run.returncode,0)
        self.assertIsNone(text)
        self.assertEqual(run.stdout,'')

    def test_complete_model_contract_is_validated_before_inputs(self):
        mutations=[
            lambda m:m['transform']['scale'].__setitem__(0,0.),
            lambda m:m['transform']['low'].__setitem__(0,20.),
            lambda m:m['transform']['center'].__setitem__(0,float('nan')),
            lambda m:m['input_contract'].__setitem__('minimum_completed_history_sessions',0),
            lambda m:m['input_contract'].__setitem__('minimum_completed_history_sessions',True),
            lambda m:m.__setitem__('tail_probability',1.),
            lambda m:m.__setitem__('fit_last_date','invalid date'),
            lambda m:m['feature_order'].__setitem__(0,[]),
            lambda m:m['tree_info'][0]['tree_structure'].__setitem__('split_feature',True),
            lambda m:m['tree_info'][0]['tree_structure'].__setitem__('split_feature',6),
            lambda m:m['tree_info'][0]['tree_structure'].__setitem__('right_child',None),
            lambda m:m['tree_info'][0]['tree_structure'].__setitem__('decision_type','=='),
            lambda m:m['tree_info'][0]['tree_structure'].__setitem__('threshold',float('inf')),
            lambda m:m['tree_info'][0]['tree_structure']['left_child'].__setitem__('split_feature',0),
            lambda m:m['tree_info'].append(dict(tree_structure=dict(leaf_value='bad later tree'))),
        ]
        for index,mutate in enumerate(mutations):
            with self.subTest(index=index):
                model=copy.deepcopy(self.model);mutate(model)
                with self.assertRaises(ValueError):API.validate_model(seal(model))

    def test_batch_validates_model_once_and_public_prediction_still_validates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);model=root/'model.json';inputs=root/'input.jsonl';output=root/'output.jsonl'
            model.write_text(json.dumps(self.model),encoding='utf-8')
            inputs.write_text((json.dumps(self.inputs)+'\n')*3,encoding='utf-8')
            argv=['risk-cli','--model',str(model),'--inputs',str(inputs),'--output',str(output)]
            with patch.object(API,'validate_model',wraps=API.validate_model) as validate,patch('sys.argv',argv):
                API.main()
                self.assertEqual(validate.call_count,1)
                API.predict_risk(self.model,self.inputs)
                self.assertEqual(validate.call_count,2)

    def test_invalid_model_is_rejected_before_opening_missing_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);model_path=root/'model.json';output=root/'output.jsonl'
            model=copy.deepcopy(self.model);model['input_contract']['minimum_completed_history_sessions']=0
            model_path.write_text(json.dumps(seal(model)),encoding='utf-8')
            argv=['risk-cli','--model',str(model_path),'--inputs',str(root/'missing.jsonl'),'--output',str(output)]
            with patch('sys.argv',argv),self.assertRaisesRegex(ValueError,'Minimum completed-session history'):
                API.main()
            self.assertFalse(output.exists())

    def test_file_errors_are_global_and_create_no_unavailable_prediction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);model=root/'model.json';inputs=root/'input.jsonl';output=root/'output.jsonl'
            model.write_text(json.dumps(self.model),encoding='utf-8')
            command=[sys.executable,'-S',str(SOURCE),'--model',str(model),'--inputs',str(inputs),'--output',str(output)]
            missing=subprocess.run(command,capture_output=True,text=True)
            self.assertNotEqual(missing.returncode,0);self.assertFalse(output.exists())
            inputs.write_text(json.dumps(self.inputs)+'\n',encoding='utf-8');output.mkdir()
            unwritable=subprocess.run(command,capture_output=True,text=True)
            self.assertNotEqual(unwritable.returncode,0);self.assertEqual(list(output.iterdir()),[])

    def test_float32_rounding_precedes_continuous_tree_decisions(self):
        result = predict_risk(self.model, self.inputs)
        self.assertEqual(result.get('tail_quantile_standardized'), 2.5)
        self.assertEqual(result.get('absolute_return_quantile'), .05)

    def test_missing_features_and_twenty_day_history_are_rejected(self):
        missing = copy.deepcopy(self.inputs)
        del missing['features']['b']
        short = {**self.inputs, 'completed_history_sessions':20}
        stale = {**self.inputs, 'latest_completed_session_date':'2026-06-29'}
        for value in (missing, short, stale):
            with self.assertRaises(ValueError):
                predict_risk(self.model, value)

    def test_fit_cutoff_and_corrupted_model_are_rejected(self):
        with self.assertRaises(ValueError):
            predict_risk(self.model, {**self.inputs,'forecast_date':'2023-12-29'})
        corrupted = copy.deepcopy(self.model)
        corrupted['tree_info'][0]['tree_structure']['left_child']['leaf_value'] = 100.
        with self.assertRaises(ValueError):
            predict_risk(corrupted, self.inputs)

    def test_feature_order_is_bound_to_artifact_not_a_fixed_count(self):
        model=copy.deepcopy(self.model);model['feature_order'].pop()
        for key in ('low','high','center','scale'):model['transform'][key].pop()
        inputs=copy.deepcopy(self.inputs);inputs['features'].pop('f')
        self.assertEqual(predict_risk(seal(model),inputs)['absolute_return_quantile'],.05)

    def test_standard_library_cli_and_output_immutability(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);model=root/'model.json';inputs=root/'inputs.jsonl';output=root/'output.jsonl'
            actual_model=seal(dict(self.model,metadata={'description':'盘前风险模型'}))
            model.write_text(json.dumps(actual_model,ensure_ascii=False),encoding='utf-8')
            inputs.write_text(json.dumps(dict(self.inputs,note='历史输入'),ensure_ascii=False)+'\n',encoding='utf-8')
            source=ROOT.parent/'src/shaq_daily_oracle/quant_risk_json.py'
            command=[sys.executable,'-S',str(source),'--model',str(model),'--inputs',str(inputs),'--output',str(output)]
            env=dict(os.environ,LC_ALL='C',PYTHONUTF8='0',PYTHONCOERCECLOCALE='0')
            first=subprocess.run(command,capture_output=True,text=True,env=env)
            self.assertEqual(first.returncode,0,first.stderr)
            self.assertEqual(json.loads(output.read_text())['absolute_return_quantile'],.05)
            self.assertEqual(subprocess.run(command,capture_output=True).returncode,0)
            output.write_text('existing result')
            self.assertNotEqual(subprocess.run(command,capture_output=True).returncode,0)
            self.assertEqual(output.read_text(),'existing result')


if __name__=='__main__':unittest.main()
