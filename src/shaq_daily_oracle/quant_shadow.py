"""Explicit, offline quantitative shadow entrypoint; never opens an account."""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
import math
from pathlib import Path

from .hashing import sha256_payload
from .market_calendar import market_session
from .quant_signal import fit_edge, forecast_view, combine_views, allocate_views, linear_cost, stamp


def validate_config(cfg):
    try:
        methods=cfg['original_methods']
        if not methods or len(methods)!=len(set(methods)):raise ValueError()
        for section in ('calibration','risk','cost'):
            for key,value in cfg[section].items():
                if isinstance(value,(int,float)) and (not math.isfinite(value) or value<0):raise ValueError()
        for key in ('prior_mean_scale','variance_prior_degrees','variance_prior_scale'):
            if cfg['calibration'][key]<=0:raise ValueError()
        if cfg['calibration']['minimum_dates']<2 or cfg['risk']['minimum_history']<2:raise ValueError()
        if not 0<=cfg['risk']['correlation_shrinkage']<=1:raise ValueError()
        for key in ('daily_vol_limit','adverse_loss_limit','stock_limit'):
            if not 0<cfg['risk'][key]<=1:raise ValueError()
        if cfg['cost']['borrow_day_basis']<=0:raise ValueError()
        runtime=cfg['runtime']
        if runtime['arm'] not in ('shrunk_signal','uncertainty_aware'):raise ValueError()
        if runtime['gross_limit'] not in cfg['risk']['gross_limits'] or not 0<runtime['gross_limit']<=1:raise ValueError()
        if runtime['cost_multiplier'] not in cfg['cost']['multipliers'] or runtime['cost_multiplier']<=0:raise ValueError()
        if cfg['cost']['slippage_each_side']*runtime['cost_multiplier']>=1:raise ValueError()
        for key in ('entry_offset_minutes','exit_offset_minutes'):
            offset=cfg['execution_clock'][key]
            if isinstance(offset,bool) or not isinstance(offset,int) or offset<0:raise ValueError()
    except (KeyError,TypeError,ValueError) as exc:
        raise ValueError('invalid quantitative configuration') from exc


def validate_forecast(row,session_date,decision,deadline,cfg):
    if not isinstance(row,dict):return 'malformed_forecast_input'
    if any(not isinstance(row.get(key),str) or not row[key] for key in ('id','symbol','method','method_identity','model_profile')):
        return 'missing_original_identity'
    if any(name in row for name in ('realized_return','daily_outcome_label','minute_targets','future_close','net_pnl')):
        return 'current_outcome_in_forecast_input'
    if row.get('method') not in cfg['original_methods']:return 'unknown_original_method'
    if row.get('direction') not in ('bullish','bearish'):return 'invalid_direction'
    if row.get('source_eligible') is not True:return 'original_source_ineligible'
    try:
        completed=stamp(row['completed_at_et'])
        if completed>decision or completed>=deadline:return 'forecast_unavailable_at_decision'
        if stamp(row['evidence_as_of_et'])>completed:return 'evidence_after_original_decision'
        if not row['method_identity'] or not row['model_profile'] or len(row['source_result_sha256'])!=64:
            return 'missing_original_identity'
        risk=row['risk_sizing'];observations=risk['observations'];n=cfg['risk']['minimum_history']
        if risk['lookback']!=n or risk['observation_count']!=n or len(observations)!=n:
            return 'insufficient_frozen_risk_history'
        if sha256_payload(observations)!=risk['inputs_sha256']:return 'risk_history_hash_mismatch'
        frozen_at=stamp(risk['frozen_at_et'])
        if frozen_at>completed:return 'risk_history_after_original_decision'
        dates=[];returns=[]
        for item in observations:
            day=date.fromisoformat(item['date'])
            historical_session=market_session(day)
            if day>=session_date or historical_session is None:return 'invalid_risk_history_date'
            if historical_session.market_close>frozen_at:return 'risk_observation_after_freeze'
            opening,closing=item['open'],item['close']
            if any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x) or x<=0 for x in (opening,closing)):
                return 'invalid_risk_history_price'
            value=closing/opening-1
            if not math.isclose(value,item['return_value'],rel_tol=1e-10,abs_tol=1e-12):return 'risk_return_mismatch'
            dates.append(item['date']);returns.append(value)
        if len(set(dates))!=n or risk['latest_observation_date']!=max(dates):return 'invalid_risk_history_dates'
        mean=math.fsum(returns)/n;sigma=math.sqrt(math.fsum((r-mean)**2 for r in returns)/(n-1))
        if sigma<=0 or not math.isclose(sigma,risk['sigma'],rel_tol=1e-10,abs_tol=1e-12):return 'risk_scale_mismatch'
    except (KeyError,TypeError,ValueError,OverflowError):
        return 'malformed_forecast_input'
    return None


def valid_training_samples(samples,decision,cfg):
    accepted=[];rejected=[];counts={}
    for row in samples:
        if isinstance(row,dict) and isinstance(row.get('id'),str):
            counts[row['id']]=counts.get(row['id'],0)+1
    for row in samples:
        reason=None
        try:
            if not isinstance(row,dict):raise ValueError()
            if not isinstance(row['id'],str) or not row['id'] or counts[row['id']]!=1:
                raise ValueError()
            if row['method'] not in cfg['original_methods'] or not isinstance(row['profile'],str) or not row['profile']:
                raise ValueError()
            day=date.fromisoformat(row['trade_date']);session=market_session(day)
            if session is None:raise ValueError()
            entry_at=stamp(row['entry_at']);exit_at=stamp(row['exit_at']);captured=stamp(row['captured_at'])
            if (entry_at!=session.market_open+timedelta(minutes=cfg['execution_clock']['entry_offset_minutes'])
                or exit_at!=session.market_close-timedelta(minutes=cfg['execution_clock']['exit_offset_minutes'])
                or entry_at>=exit_at):
                reason='training_horizon_mismatch'
            elif captured<exit_at:reason='outcome_captured_before_exit'
            elif day>=decision.date() or captured>=decision:reason='label_unavailable_at_decision'
            elif (row['label_valid'] is not True or row['direction'] not in (-1,1)
                  or isinstance(row['sigma'],bool) or not math.isfinite(row['sigma']) or row['sigma']<=0
                  or isinstance(row['realized_return'],bool) or not math.isfinite(row['realized_return']) or row['realized_return']<=-1):
                reason='invalid_training_observation'
        except (KeyError,TypeError,ValueError,OverflowError):reason='malformed_training_observation'
        if reason:
            rejected.append(dict(id=row.get('id') if isinstance(row,dict) else None,reason=reason))
        else:accepted.append(row)
    return accepted,rejected


def portfolio(scope,views,cfg):
    runtime=cfg['runtime'];arm=runtime['arm'];cost=linear_cost(views,cfg,runtime['cost_multiplier'])
    edges=[v['direction']*v['expected_return']-(cfg['calibration']['lower_bound_z']*v['uncertainty'] if arm=='uncertainty_aware' else 0.) for v in views]
    if not views or all(edge<=fee for edge,fee in zip(edges,cost)):
        allocation=dict(weights=[0.]*len(views),gross=0.,status='no_cost_adjusted_edge',predicted_vol=0.,adverse_loss=0.)
    else:
        try:
            allocation=allocate_views(views,cfg,runtime['gross_limit'],runtime['cost_multiplier'],arm)
        except ImportError as exc:
            if exc.name!='cvxpy':raise
            allocation=dict(weights=[0.]*len(views),gross=0.,status='optional_solver_unavailable')
    active=any(abs(w)>cfg['minimum_weight'] for w in allocation['weights'])
    return dict(scope=scope,action='paper_targets' if active else 'hold_cash',views=views,allocation=allocation,
        execution_status='requires_entry_prices_and_integer_risk_audit' if active else 'no_entry',
        original_forecasts_preserved=True)


def build_packet(snapshot,cfg):
    validate_config(cfg)
    if snapshot.get('schema')!=1:raise ValueError('unsupported snapshot schema')
    session_date=date.fromisoformat(snapshot['session_date']);session=market_session(session_date)
    if session is None:raise ValueError('snapshot is not an exchange session')
    decision=stamp(snapshot['as_of_et']).astimezone(session.market_open.tzinfo)
    if decision>=session.market_open:raise ValueError('shadow decision must precede market open')
    if decision.date()!=session_date:raise ValueError('decision/session date mismatch')
    entry_at=session.market_open+timedelta(minutes=cfg['execution_clock']['entry_offset_minutes'])
    exit_at=session.market_close-timedelta(minutes=cfg['execution_clock']['exit_offset_minutes'])
    if entry_at>=exit_at:raise ValueError('invalid execution clock for session')
    forecasts=snapshot['forecasts'];counts={}
    if not isinstance(forecasts,list) or not isinstance(snapshot['calibration_samples'],list):
        raise ValueError('forecast and calibration inputs must be lists')
    training,training_rejections=valid_training_samples(snapshot['calibration_samples'],decision,cfg)
    for row in forecasts:
        if not isinstance(row,dict) or not all(isinstance(row.get(k),str) for k in ('method','symbol')):continue
        key=(row.get('method'),row.get('symbol'));counts[key]=counts.get(key,0)+1
    accepted=[];rejected=[];views=[]
    for row in forecasts:
        reason=validate_forecast(row,session_date,decision,session.market_open,cfg)
        if isinstance(row,dict) and all(isinstance(row.get(k),str) for k in ('method','symbol')) and counts[(row['method'],row['symbol'])]>1:
            reason='duplicate_method_symbol'
        if reason:
            record=row if isinstance(row,dict) else {}
            rejected.append(dict(id=record.get('id'),symbol=record.get('symbol'),method=record.get('method'),reason=reason));continue
        risk=row['risk_sizing'];profile=row['method_identity']+'|'+row['model_profile']
        prediction=dict(id=row['id'],symbol=row['symbol'],method=row['method'],profile=profile,
            direction=1 if row['direction']=='bullish' else -1,sigma=risk['sigma'],frozen_at=risk['frozen_at_et'],
            history={item['date']:item['return_value'] for item in risk['observations']})
        fit=fit_edge(training,row['method'],profile,decision.isoformat(),cfg,'captured')
        views.append(forecast_view(prediction,fit));accepted.append(dict(id=row['id'],symbol=row['symbol'],
            method=row['method'],method_identity=row['method_identity'],model_profile=row['model_profile'],
            direction=row['direction'],source_result_sha256=row['source_result_sha256']))
    portfolios=[portfolio(method,[v for v in views if v['method']==method],cfg) for method in cfg['original_methods']]
    portfolios.append(portfolio('equal_method_combination',combine_views(views,cfg['original_methods']),cfg))
    return dict(schema=1,mode='shadow',session_date=snapshot['session_date'],as_of_et=snapshot['as_of_et'],
        snapshot_sha256=sha256_payload(snapshot),configuration_sha256=sha256_payload(cfg),
        accepted_forecasts=len(accepted),forecasts=accepted,rejected_forecasts=rejected,portfolios=portfolios,
        calibration_observations=len(training),calibration_rejections=training_rejections,
        label_clock='captured',risk_history_horizon=cfg['risk']['input_horizon'],
        source_horizon=dict(cfg['execution_clock'],entry_at=entry_at.isoformat(),exit_at=exit_at.isoformat()),
        production_promoted=False,orders_sent=0)


def load_snapshot(path):
    envelope=json.loads(path.read_text(encoding='utf-8'))
    if sha256_payload(envelope['payload'])!=envelope['sha256']:raise ValueError('snapshot identity mismatch')
    return envelope['payload']


def save_packet(path,packet):
    encoded=json.dumps(packet,ensure_ascii=False,indent=2,allow_nan=False)+'\n'
    path.parent.mkdir(parents=True,exist_ok=True)
    try:
        with path.open('x',encoding='utf-8') as handle:handle.write(encoded)
    except FileExistsError:
        if path.read_text(encoding='utf-8')!=encoded:raise ValueError('shadow outputs are immutable; choose a new output path')


def main(argv=None):
    parser=argparse.ArgumentParser(description='SHAQ quantitative shadow decisions; no broker or account writes')
    parser.add_argument('--snapshot',type=Path,required=True)
    parser.add_argument('--protocol',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args(argv)
    try:
        cfg=json.loads(args.protocol.read_text(encoding='utf-8'));packet=build_packet(load_snapshot(args.snapshot),cfg)
        save_packet(args.output,packet)
    except (ValueError,KeyError,TypeError,OSError) as exc:
        parser.exit(2,str(exc)+'\n')
    print(json.dumps(dict(status='shadow_decision_saved',accepted_forecasts=packet['accepted_forecasts'],
                         rejected_forecasts=len(packet['rejected_forecasts']),orders_sent=0),ensure_ascii=False))
    return 0


if __name__=='__main__':raise SystemExit(main())
