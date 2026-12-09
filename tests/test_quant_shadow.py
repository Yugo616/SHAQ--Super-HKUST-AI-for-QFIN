import copy
from datetime import date,timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shaq_daily_oracle.hashing import sha256_payload
from shaq_daily_oracle.quant_shadow import build_packet, load_snapshot, save_packet


def config():
    cfg=json.loads((Path(__file__).resolve().parents[1]/'research/protocols/quant_shadow.json').read_text(encoding='utf-8'))
    cfg['original_methods']=['method-a','method-b']
    cfg['risk']['minimum_history']=3;cfg['risk']['minimum_aligned_history']=3
    cfg['calibration']['minimum_dates']=2
    return cfg


def forecast(symbol='AAA',method='method-a'):
    observations=[dict(date=d,open=100.,close=p,return_value=p/100.-1) for d,p in
        [('2026-12-01',101.),('2026-12-02',99.),('2026-12-03',102.)]]
    values=[r['return_value'] for r in observations];mean=sum(values)/len(values)
    sigma=(sum((x-mean)**2 for x in values)/(len(values)-1))**.5
    return dict(id=method+':'+symbol,symbol=symbol,method=method,method_identity='identity-'+method,
        model_profile='model-v1',direction='bullish',source_eligible=True,
        evidence_as_of_et='2026-12-04T08:00:00-05:00',completed_at_et='2026-12-04T08:30:00-05:00',
        source_result_sha256='a'*64,risk_sizing=dict(sigma=sigma,lookback=3,observation_count=3,
            observations=observations,inputs_sha256=sha256_payload(observations),
            latest_observation_date='2026-12-03',frozen_at_et='2026-12-04T08:20:00-05:00'))


def snapshot():
    return dict(schema=1,session_date='2026-12-04',as_of_et='2026-12-04T09:00:00-05:00',
                forecasts=[forecast(),forecast('BBB','method-b')],calibration_samples=[])


class QuantShadowTests(unittest.TestCase):
    def test_cash_decision_still_preserves_forecasts_and_reasons(self):
        value=build_packet(snapshot(),config())
        self.assertEqual(value['mode'],'shadow')
        self.assertEqual(value['orders_sent'],0)
        self.assertEqual(value['accepted_forecasts'],2)
        self.assertEqual(len(value['portfolios']),3)
        self.assertTrue(all(p['action']=='hold_cash' for p in value['portfolios']))
        self.assertTrue(all(v['status']=='insufficient_history' for p in value['portfolios'] for v in p['views']))

    def test_bad_stock_does_not_block_other_forecast(self):
        request=snapshot();request['forecasts'][0]['risk_sizing']['observations'][0]['close']=300.
        value=build_packet(request,config())
        self.assertEqual(value['accepted_forecasts'],1)
        self.assertEqual(value['rejected_forecasts'][0]['id'],'method-a:AAA')
        self.assertEqual(value['rejected_forecasts'][0]['reason'],'risk_history_hash_mismatch')

    def test_malformed_forecasts_and_history_are_isolated(self):
        request=snapshot();request['forecasts'][0].pop('id')
        request['forecasts'].append(None);request['calibration_samples']=[None,{'id':'broken'}]
        value=build_packet(request,config())
        self.assertEqual(value['accepted_forecasts'],1)
        self.assertEqual(len(value['rejected_forecasts']),2)
        self.assertEqual(len(value['calibration_rejections']),2)

    def test_unhashable_bad_identity_is_isolated(self):
        request=snapshot();request['forecasts'][0]['symbol']=[]
        request['calibration_samples']=[{'id':[]}]
        value=build_packet(request,config())
        self.assertEqual(value['accepted_forecasts'],1)
        self.assertEqual(len(value['calibration_rejections']),1)

    def test_history_must_have_closed_before_original_freeze(self):
        request=snapshot();row=request['forecasts'][0]
        row['evidence_as_of_et']='2026-12-03T08:00:00-05:00'
        row['completed_at_et']='2026-12-03T08:30:00-05:00'
        row['risk_sizing']['frozen_at_et']='2026-12-03T08:20:00-05:00'
        value=build_packet(request,config())
        self.assertEqual(value['accepted_forecasts'],1)
        self.assertEqual(value['rejected_forecasts'][0]['reason'],'risk_observation_after_freeze')

    def test_late_forecast_excluded_without_hiding_other_method(self):
        request=snapshot();request['forecasts'][0]['completed_at_et']='2026-12-04T09:31:00-05:00'
        value=build_packet(request,config())
        self.assertEqual(value['accepted_forecasts'],1)
        self.assertEqual(value['rejected_forecasts'][0]['reason'],'forecast_unavailable_at_decision')

    def test_current_outcome_cannot_enter_forecast_contract(self):
        request=snapshot();request['forecasts'][0]['realized_return']=.9
        value=build_packet(request,config())
        self.assertEqual(value['accepted_forecasts'],1)
        self.assertEqual(value['rejected_forecasts'][0]['reason'],'current_outcome_in_forecast_input')

    def test_same_stock_is_one_position_in_combined_policy(self):
        request=snapshot();request['forecasts'][1]=forecast('AAA','method-b')
        value=build_packet(request,config())
        self.assertEqual(len(value['portfolios'][-1]['views']),1)
        self.assertEqual(len(value['portfolios'][-1]['views'][0]['prediction_ids']),2)

    def test_future_label_does_not_change_packet(self):
        request=snapshot();expected=build_packet(request,config())
        request['calibration_samples']=[dict(id='future',method='method-a',profile='identity-method-a|model-v1',
            trade_date='2026-12-03',direction=1,sigma=.02,realized_return=100.,label_valid=True,
            entry_at='2026-12-03T09:31:00-05:00',exit_at='2026-12-03T15:55:00-05:00',captured_at='2026-12-05T18:00:00-05:00')]
        actual=build_packet(request,config())
        self.assertEqual(actual['portfolios'],expected['portfolios'])

    def test_training_entry_and_exit_share_the_configured_horizon(self):
        request=snapshot();request['calibration_samples']=[dict(id='past',method='method-a',profile='identity-method-a|model-v1',
            trade_date='2026-12-02',direction=1,sigma=.02,realized_return=.01,label_valid=True,
            entry_at='2026-12-02T09:31:00-05:00',exit_at='2026-12-02T15:55:00-05:00',captured_at='2026-12-02T18:00:00-05:00')]
        self.assertEqual(build_packet(request,config())['calibration_observations'],1)
        cfg=config();cfg['execution_clock']['entry_offset_minutes']=90
        packet=build_packet(request,cfg)
        self.assertEqual(packet['calibration_observations'],0)
        self.assertEqual(packet['calibration_rejections'][0]['reason'],'training_horizon_mismatch')
        self.assertEqual(packet['source_horizon']['entry_at'],'2026-12-04T11:00:00-05:00')

    def test_invalid_config_is_not_silently_accepted(self):
        cfg=config();cfg['cost']['commission_each_side']=-.1
        with self.assertRaisesRegex(ValueError,'configuration'):
            build_packet(snapshot(),cfg)

    def test_missing_optional_solver_preserves_other_analysis(self):
        request=snapshot()
        request['calibration_samples']=[dict(id='past-'+str(day),method='method-a',profile='identity-method-a|model-v1',
            trade_date=f'2026-12-0{day}',direction=1,sigma=.02,realized_return=.3,label_valid=True,
            entry_at=f'2026-12-0{day}T09:31:00-05:00',exit_at=f'2026-12-0{day}T15:55:00-05:00',
            captured_at=f'2026-12-0{day}T18:00:00-05:00') for day in (1,2)]
        missing=ModuleNotFoundError('optional solver',name='cvxpy')
        with patch('shaq_daily_oracle.quant_shadow.allocate_views',side_effect=missing):
            packet=build_packet(request,config())
        self.assertEqual(packet['accepted_forecasts'],2)
        self.assertEqual(packet['portfolios'][0]['allocation']['status'],'optional_solver_unavailable')
        self.assertEqual(packet['portfolios'][1]['allocation']['status'],'no_cost_adjusted_edge')

    def test_input_identity_and_immutable_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);data=snapshot();envelope=dict(payload=data,sha256=sha256_payload(data))
            path=root/'input.json';path.write_text(json.dumps(envelope))
            self.assertEqual(load_snapshot(path),data)
            envelope['payload']['session_date']='2026-12-05';path.write_text(json.dumps(envelope))
            with self.assertRaisesRegex(ValueError,'identity'):load_snapshot(path)
            out=root/'output.json';save_packet(out,{'ok':1});save_packet(out,{'ok':1})
            with self.assertRaisesRegex(ValueError,'immutable'):save_packet(out,{'ok':2})
            self.assertEqual(json.loads(out.read_text()),{'ok':1})


if __name__=='__main__':unittest.main()
