import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from shaq_daily_oracle.quant_risk_json import predict_risk

ROOT = Path(__file__).resolve().parent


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
