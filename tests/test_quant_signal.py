import copy
from importlib.util import find_spec
import unittest

import numpy as np

from shaq_daily_oracle.quant_signal import fit_edge, forecast_view, combine_views, risk_matrix, allocate_views, settle_targets


CFG = {
    'calibration': dict(minimum_dates=2, prior_mean=0., prior_mean_scale=.25,
        variance_prior_degrees=5., variance_prior_scale=1., hac_lags=2, lower_bound_z=1.),
    'risk': dict(minimum_history=3, minimum_aligned_history=3, correlation_shrinkage=.5,
        daily_vol_limit=.005, adverse_sigma_multiple=3., adverse_loss_limit=.02,
        risk_aversion=10., legacy_risk_fraction=.002, stock_limit=.1),
    'cost': dict(commission_each_side=.0005, slippage_each_side=.0005,
        commission_minimum_each_side=.35, short_borrow_annual_rate_assumption=.03,
        borrow_day_basis=365.),
    'solver':'CLARABEL', 'solver_tolerance':1e-6, 'minimum_weight':1e-6,
}


def sample(i, value=.5, method='a', profile='m'):
    return dict(id=str(i), trade_date=f'2026-01-{i:02d}', method=method, profile=profile,
        direction=1, sigma=.02, realized_return=.02*value,
        exit_at=f'2026-01-{i:02d}T15:55:00-05:00',
        captured_at=f'2026-01-{i:02d}T18:00:00-05:00', label_valid=True)


def view(symbol='A', direction=1):
    return dict(symbol=symbol, direction=direction, sigma=.02, expected_return=.01*direction,
        uncertainty=.001, profile='m', method='a',
        history={'2025-12-29':.01,'2025-12-30':-.02,'2025-12-31':.02},
        prediction_ids=[symbol], status='calibrated')


class SignalPolicyTests(unittest.TestCase):
    def test_future_labels_and_other_models_never_enter_fit(self):
        rows=[sample(2),sample(3)]
        at='2026-01-05T09:00:00-05:00'
        expected=fit_edge(rows,'a','m',at,CFG,'captured')
        poison=[sample(5,1000),sample(6,-1000),sample(1,1000,profile='other'),sample(1,1000,method='b')]
        self.assertEqual(expected,fit_edge(rows+poison,'a','m',at,CFG,'captured'))

    def test_retroactively_captured_labels_are_excluded_operationally(self):
        rows=[sample(2),sample(3)]
        rows[1]['captured_at']='2026-02-01T00:00:00-05:00'
        at='2026-01-05T09:00:00-05:00'
        self.assertEqual(fit_edge(rows,'a','m',at,CFG,'captured')['dates'],1)
        self.assertEqual(fit_edge(rows,'a','m',at,CFG,'market')['dates'],2)

    def test_same_day_rows_do_not_inflate_effective_dates(self):
        rows=[sample(2),sample(3,1.)]
        fit=fit_edge(rows,'a','m','2026-01-05T09:00:00-05:00',CFG,'captured')
        many=rows+[dict(rows[0],id='duplicate-'+str(i)) for i in range(100)]
        repeat=fit_edge(many,'a','m','2026-01-05T09:00:00-05:00',CFG,'captured')
        for key in ('dates','mean','posterior_mean','posterior_sd'):
            self.assertAlmostEqual(fit[key],repeat[key])

    def test_negative_edge_does_not_reverse_ai(self):
        fit=fit_edge([sample(2,-1),sample(3,-1)],'a','m','2026-01-05T09:00:00-05:00',CFG,'captured')
        v=forecast_view(dict(symbol='A',direction=-1,sigma=.02,history={},method='a',profile='m',id='1'),fit)
        self.assertEqual(v['expected_return'],0.)
        self.assertEqual(v['direction'],-1)

    def test_combination_deduplicates_and_nets_opposing_forecasts(self):
        a=view();b=dict(view(),method='b')
        same=combine_views([a,b],['a','b'])
        self.assertEqual(len(same),1)
        self.assertAlmostEqual(same[0]['expected_return'],.01)
        b.update(direction=-1,expected_return=-.01)
        opposite=combine_views([a,b],['a','b'])
        self.assertEqual(opposite[0]['expected_return'],0.)
        self.assertEqual(opposite[0]['direction'],0)

    def test_missing_alignment_uses_adverse_joint_risk(self):
        a=view();b=view('B',-1);b['history']={'2025-12-01':.01}
        cov,info=risk_matrix([a,b],CFG)
        w=np.array([.1,-.1])
        self.assertEqual(info['method'],'adverse_joint_fallback')
        self.assertAlmostEqual(float(w@cov@w),(.1*.02+.1*.02)**2)

    @unittest.skipUnless(find_spec("cvxpy"), "optional quant-research solver")
    def test_optimizer_respects_stock_gross_and_correlated_limits(self):
        assets=[view(str(i)) for i in range(6)]
        result=allocate_views(assets,CFG,.5,1.,'shrunk_signal')
        w=np.array(result['weights']);cov,_=risk_matrix(assets,CFG)
        self.assertTrue((w>=-1e-6).all())
        self.assertLessEqual(abs(w).sum(),.5+1e-6)
        self.assertLessEqual(max(abs(w)),.1+1e-6)
        self.assertLessEqual(float(w@cov@w)**.5,.005+1e-6)

    @unittest.skipUnless(find_spec("cvxpy"), "optional quant-research solver")
    def test_fee_dominated_signal_stays_cash(self):
        a=view();a['expected_return']=.0001
        result=allocate_views([a],CFG,.5,1.,'shrunk_signal')
        self.assertAlmostEqual(sum(abs(x) for x in result['weights']),0.,places=5)

    def test_settlement_is_independent_of_future_exit_for_quantity(self):
        targets=[dict(view(),weight=.1)]
        prices={'A':dict(entry=100.,exit=110.,entry_valid=True,exit_valid=True)}
        one=settle_targets(targets,prices,10000.,CFG,1.,check_edge=False)
        prices['A']['exit']=1.
        two=settle_targets(targets,prices,10000.,CFG,1.,check_edge=False)
        self.assertEqual(one['trades'][0]['quantity'],two['trades'][0]['quantity'])
        self.assertAlmostEqual(one['closing_equity'],10000+one['net_pnl'])

    def test_missing_entry_isolated_missing_exit_unresolved(self):
        targets=[dict(view('A'),weight=.1),dict(view('B'),weight=.1)]
        prices={'A':dict(entry=None,exit=None,entry_valid=False,exit_valid=False),
                'B':dict(entry=100.,exit=105.,entry_valid=True,exit_valid=True)}
        result=settle_targets(targets,prices,10000.,CFG,1.,check_edge=False)
        self.assertEqual(result['trades'][0]['status'],'missing_entry')
        self.assertEqual(result['trades'][1]['status'],'closed')
        prices['B'].update(exit=None,exit_valid=False)
        result=settle_targets(targets,prices,10000.,CFG,1.,check_edge=False)
        self.assertIsNone(result['net_pnl'])
        self.assertEqual(result['status'],'unresolved_exit')

    @unittest.skipUnless(find_spec("cvxpy"), "optional quant-research solver")
    def test_lost_hedge_and_fee_filtered_legs_recheck_actual_risk(self):
        assets=[view('A'),view('B',-1),view('C',-1)]
        for a in assets:a['sigma']=.1
        assets[0]['expected_return']=.02
        for a in assets[1:]:a['expected_return']=-.0001
        allocation=allocate_views(assets,CFG,.3,1.,'shrunk_signal')
        targets=[dict(a,weight=w) for a,w in zip(assets,allocation['weights'])]
        for missing in (True,False):
            prices={a['symbol']:dict(entry=10.,exit=10.,entry_valid=(i==0 or not missing),exit_valid=True)
                    for i,a in enumerate(assets)}
            result=settle_targets(targets,prices,10000.,CFG,1.,check_edge=True)
            cov,_=risk_matrix(assets,CFG)
            w=np.array([np.sign(t['weight'])*t['quantity']*10/10000 for t in result['trades']])
            self.assertLessEqual(float(w@cov@w)**.5,.005+1e-6)
            self.assertTrue(result['execution_risk_audit']['passed'])


if __name__=='__main__':unittest.main()
