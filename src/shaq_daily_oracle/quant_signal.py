"""Causal calibration and paper-only allocation of immutable SHAQ forecasts.

This module has no file, network, broker, or account-store side effects. Model
opinions and portfolio actions stay separate. Configuration supplies every risk
preference; no instrument or historical-date exceptions are accepted.
"""
from collections import defaultdict
from datetime import datetime
import math

import numpy as np


def stamp(value):
    value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        raise ValueError('timezone-aware timestamp required')
    return value


def fit_edge(samples, method, profile, decision_at, config, clock):
    """One uncertain mean per original method/profile, with date-equal weight.

    A zero-mean Gaussian prior shrinks the estimated normalized directional
    return. The sampling variance is regularized and inflated for positive
    serial dependence. This is a working statistical model, not a confidence
    coverage theorem for a short dependent financial sample.
    """
    if clock not in ('captured', 'market'):
        raise ValueError('unknown label clock')
    decision = stamp(decision_at)
    cfg = config['calibration']
    grouped = defaultdict(list)
    ids = []
    seen = set()
    for row in samples:
        if row['method'] != method or row['profile'] != profile or not row['label_valid']:
            continue
        if row['trade_date'] >= decision.date().isoformat():
            continue
        available = row.get('captured_at') if clock == 'captured' else row.get('exit_at')
        if not available or stamp(available) >= decision or stamp(row['exit_at']) >= decision:
            continue
        if row['id'] in seen:
            raise ValueError('duplicate training record identity')
        seen.add(row['id'])
        sigma, realized = row.get('sigma'), row.get('realized_return')
        if sigma is None or realized is None or not math.isfinite(sigma) or sigma <= 0 or not math.isfinite(realized):
            continue
        value = row['direction'] * realized / sigma
        if row['direction'] not in (-1, 1):
            raise ValueError('invalid original direction')
        grouped[row['trade_date']].append(value)
        ids.append(row['id'])
    days = sorted(grouped)
    y = np.array([math.fsum(grouped[day])/len(grouped[day]) for day in days])
    n = len(y)
    result = dict(status='insufficient_history', method=method, profile=profile,
        decision_at=decision_at, clock=clock, dates=n, observations=len(ids),
        training_ids=sorted(ids), first_date=days[0] if days else None,
        last_date=days[-1] if days else None, mean=float(y.mean()) if n else None,
        posterior_mean=0., posterior_sd=cfg['prior_mean_scale'])
    if n < cfg['minimum_dates']:
        return result
    residual = y-y.mean()
    raw_var = float(residual@residual/max(1, n-1))
    regularized = (cfg['variance_prior_degrees']*cfg['variance_prior_scale']**2
                   + float(residual@residual))/(cfg['variance_prior_degrees']+n-1)
    # HAC is over consecutive signal-bearing dates, not independent stock rows.
    # Only positive inflation is used; sparse dates and short samples remain an
    # explicit approximation, never a claim of effective IID observations.
    long_run = raw_var
    lags = min(int(cfg['hac_lags']), n-1)
    for lag in range(1, lags+1):
        long_run += 2*(1-lag/(lags+1))*float(residual[lag:]@residual[:-lag])/n
    inflation = max(1., long_run/raw_var) if raw_var > 0 else 1.
    mean_variance = regularized*inflation/n
    prior_variance = cfg['prior_mean_scale']**2
    posterior_variance = 1/(1/prior_variance+1/mean_variance)
    posterior_mean = posterior_variance*(cfg['prior_mean']/prior_variance+float(y.mean())/mean_variance)
    result.update(status='calibrated', posterior_mean=posterior_mean,
        posterior_sd=math.sqrt(posterior_variance), sampling_mean_variance=mean_variance,
        hac_inflation=inflation)
    return result


def forecast_view(prediction, fit):
    sigma = prediction['sigma']
    if not math.isfinite(sigma) or sigma <= 0:
        raise ValueError('valid frozen risk scale required')
    mu = max(0., fit['posterior_mean'])*sigma if fit['status'] == 'calibrated' else 0.
    return dict(symbol=prediction['symbol'], direction=prediction['direction'], sigma=sigma,
        expected_return=prediction['direction']*mu, uncertainty=sigma*fit['posterior_sd'],
        history=prediction['history'], method=prediction['method'], profile=prediction['profile'],
        prediction_ids=[prediction['id']], status=fit['status'], fit=fit,
        frozen_at=prediction.get('frozen_at'))


def combine_views(views, methods):
    """Fixed method weights; shared evidence is not treated as independent."""
    grouped = defaultdict(list)
    for view in views:
        if view['method'] not in methods:
            raise ValueError('unrecognized method in combination')
        grouped[view['symbol']].append(view)
    combined = []
    for symbol, items in sorted(grouped.items()):
        if len({item['method'] for item in items}) != len(items):
            raise ValueError('duplicate method/symbol view')
        mu = math.fsum(item['expected_return'] for item in items)/len(methods)
        vote = math.fsum(item['direction'] for item in items)/len(methods)
        direction = int(np.sign(mu if mu else vote))
        # Latest already-frozen valid history supplies a coherent covariance
        # input; the largest supplied sigma is retained conservatively.
        source = max(items, key=lambda item: item.get('frozen_at') or '')
        combined.append(dict(symbol=symbol, direction=direction,
            sigma=max(item['sigma'] for item in items), expected_return=mu,
            uncertainty=math.fsum(item['uncertainty'] for item in items)/len(methods),
            history=source['history'], method='research_equal_method_combination',
            profile='original_profiles_preserved_in_components', fixed_direction_vote=vote,
            prediction_ids=sorted({key for item in items for key in item['prediction_ids']}),
            components=[dict(method=item['method'], profile=item['profile'],
                             expected_return=item['expected_return'], status=item['status']) for item in items],
            status='calibrated' if any(item['status']=='calibrated' for item in items) else 'insufficient_history'))
    return combined


def risk_matrix(views, config):
    cfg = config['risk']
    sigma = np.array([view['sigma'] for view in views], dtype=float)
    if not np.isfinite(sigma).all() or (sigma<=0).any():
        raise ValueError('invalid risk scale')
    dates = sorted(set.intersection(*(set(view['history']) for view in views))) if views else []
    if len(dates) >= cfg['minimum_aligned_history']:
        history = np.array([[view['history'][day] for view in views] for day in dates], dtype=float)
        if not np.isfinite(history).all():
            raise ValueError('nonfinite risk history')
        std = history.std(axis=0, ddof=1)
        if (std>0).all():
            z=(history-history.mean(axis=0))/std
            corr=z.T@z/(len(history)-1)
            alpha=cfg['correlation_shrinkage']
            corr=(1-alpha)*corr+alpha*np.eye(len(views))
            return corr*np.outer(sigma,sigma), dict(method='fixed_shrunk_correlation',dates=dates)
    adverse=np.array([view['direction'] for view in views])*sigma
    return np.outer(adverse,adverse), dict(method='adverse_joint_fallback',dates=dates)


def linear_cost(views, config, multiplier):
    cfg=config['cost']
    base=2*(cfg['commission_each_side']+cfg['slippage_each_side'])*multiplier
    borrow=cfg['short_borrow_annual_rate_assumption']/cfg['borrow_day_basis']*multiplier
    return np.array([base+(borrow if view['direction']<0 else 0.) for view in views])


def allocate_views(views, config, gross_limit, multiplier, arm):
    if arm not in ('risk_budget','shrunk_signal','uncertainty_aware'):
        raise ValueError('unknown allocation arm')
    if not views:
        return dict(weights=[],status='no_eligible_forecasts',gross=0.,predicted_vol=0.,adverse_loss=0.)
    import cvxpy as cp
    risk=config['risk']; direction=np.array([view['direction'] for view in views])
    sigma=np.array([view['sigma'] for view in views]); cov, provenance=risk_matrix(views,config)
    cost=linear_cost(views,config,multiplier)
    edge=np.array([view['expected_return'] for view in views])*direction
    if arm=='uncertainty_aware':
        edge-=config['calibration']['lower_bound_z']*np.array([view['uncertainty'] for view in views])
    if arm=='risk_budget':
        votes=np.array([abs(view.get('fixed_direction_vote',view['direction'])) for view in views])
        direction=np.array([int(np.sign(view.get('fixed_direction_vote',view['direction']))) for view in views])
        absolute=np.minimum(risk['stock_limit'],risk['legacy_risk_fraction']/sigma)*votes
        absolute*=min(1.,gross_limit/absolute.sum()) if absolute.sum() else 1.
        value=direction*absolute
        status='reference_risk_budget'
    else:
        u=cp.Variable(len(views),nonneg=True); w=cp.multiply(direction,u)
        variance=cp.quad_form(w,cp.psd_wrap(cov))
        constraints=[u<=risk['stock_limit'],cp.sum(u)<=gross_limit,
                     variance<=risk['daily_vol_limit']**2,
                     risk['adverse_sigma_multiple']*(sigma@u)<=risk['adverse_loss_limit']]
        for i in np.where(direction==0)[0]:constraints.append(u[i]==0)
        problem=cp.Problem(cp.Maximize((edge-cost)@u-risk['risk_aversion']*variance),constraints)
        problem.solve(solver=config['solver'])
        if problem.status!='optimal' or u.value is None:
            raise ValueError('allocation did not solve: '+str(problem.status))
        absolute=np.maximum(0.,np.asarray(u.value));absolute[absolute<config['minimum_weight']]=0.
        value=absolute*direction
        status=problem.status
        tol=config['solver_tolerance']
        if (absolute.sum()>gross_limit+tol or absolute.max()>risk['stock_limit']+tol
            or math.sqrt(max(0.,float(value@cov@value)))>risk['daily_vol_limit']+tol
            or risk['adverse_sigma_multiple']*(sigma@absolute)>risk['adverse_loss_limit']+tol):
            raise ValueError('independent constraint verification failed')
    return dict(weights=value.tolist(),status=status,gross=float(abs(value).sum()),
        predicted_vol=math.sqrt(max(0.,float(value@cov@value))),
        adverse_loss=float(risk['adverse_sigma_multiple']*(sigma@abs(value))),
        risk_provenance=provenance, decision_edge=edge.tolist(), linear_cost=cost.tolist())


def fees(quantity, entry, exit_price, direction, config, multiplier):
    cfg=config['cost']; slip=cfg['slippage_each_side']*multiplier
    entry_fill=entry*(1+direction*slip);exit_fill=exit_price*(1-direction*slip)
    commission=(max(cfg['commission_minimum_each_side']*multiplier,quantity*entry_fill*cfg['commission_each_side']*multiplier)
                +max(cfg['commission_minimum_each_side']*multiplier,quantity*exit_fill*cfg['commission_each_side']*multiplier))
    slippage=quantity*(entry+exit_price)*slip
    borrow=quantity*entry*cfg['short_borrow_annual_rate_assumption']/cfg['borrow_day_basis']*multiplier if direction<0 else 0.
    return dict(commission=commission,slippage=slippage,borrow=borrow,total=commission+slippage+borrow)


def plan_integer_targets(targets, prices, equity, config, multiplier, *, check_edge=True):
    """Plan fills using entry information only, including risk after lost legs."""
    trades=[];cfg=config['cost']
    for target in targets:
        symbol=target['symbol']; weight=target['weight']; direction=int(np.sign(weight))
        trade=dict(symbol=symbol,weight=weight,quantity=0,status='cash',gross_pnl=0.,net_pnl=0.,costs=0.)
        if not direction:
            trades.append(trade);continue
        price=prices.get(symbol,{})
        if not price.get('entry_valid'):
            trade['status']='missing_entry';trades.append(trade);continue
        entry=price['entry'];budget=equity*abs(weight)
        if not math.isfinite(entry) or entry<=0:raise ValueError('invalid entry price')
        quantity=math.floor(budget/(entry*(1+multiplier*(cfg['slippage_each_side']+cfg['commission_each_side']))))
        while quantity>0:
            entry_fee=max(cfg['commission_minimum_each_side']*multiplier,
                          quantity*entry*(1+direction*cfg['slippage_each_side']*multiplier)*cfg['commission_each_side']*multiplier)
            if quantity*entry*(1+cfg['slippage_each_side']*multiplier)+entry_fee<=budget:break
            quantity-=1
        if quantity<=0:
            trade['status']='below_one_share';trades.append(trade);continue
        trade.update(quantity=quantity,entry=entry,status='ready',initial_quantity=quantity)
        trades.append(trade)
    risk=config['risk'];tol=config['solver_tolerance']
    risk_views=[dict(t,direction=int(np.sign(t['weight']))) for t in targets]
    cov,provenance=risk_matrix(risk_views,config) if targets else (np.zeros((0,0)),{})
    sigma=np.array([t['sigma'] for t in targets])
    iterations=0
    while True:
        iterations+=1
        for target,trade in zip(targets,trades):
            q=trade['quantity']
            if q<=0:continue
            direction=int(np.sign(trade['weight']));entry=trade['entry']
            expected_cost=fees(q,entry,entry,direction,config,multiplier)['total']
            expected_gross=direction*target.get('decision_expected_return',target['expected_return'])*q*entry
            trade.update(expected_gross=expected_gross,expected_cost=expected_cost)
            if check_edge and expected_gross<=expected_cost:
                trade.update(status='edge_below_integer_cost',quantity=0)
        w=np.array([np.sign(t['weight'])*t['quantity']*t.get('entry',0.)/equity for t in trades])
        volatility=math.sqrt(max(0.,float(w@cov@w)))
        adverse=float(risk['adverse_sigma_multiple']*(sigma@abs(w)))
        if not check_edge or (volatility<=risk['daily_vol_limit']+tol and adverse<=risk['adverse_loss_limit']+tol):
            break
        factor=min(1.,risk['daily_vol_limit']/volatility if volatility else 1.,
                   risk['adverse_loss_limit']/adverse if adverse else 1.)
        before=sum(t['quantity'] for t in trades)
        for trade in trades:
            trade['quantity']=math.floor(trade['quantity']*factor)
            if trade['quantity']==0 and trade['status']=='ready':trade['status']='below_risk_budget'
        if sum(t['quantity'] for t in trades)>=before:raise ValueError('risk correction failed to make progress')
        # Integer downsizing can make a previously economic ticket dominated by
        # its fixed fee. Recheck costs, then joint risk, until no leg changes.
    audit=dict(applied=check_edge,passed=bool(volatility<=risk['daily_vol_limit']+tol and adverse<=risk['adverse_loss_limit']+tol),
        predicted_vol=volatility,adverse_loss=adverse,filled_gross=float(abs(w).sum()),
        iterations=iterations,risk_provenance=provenance)
    for trade in trades:
        trade['risk_quantity_reduction']=max(0,trade.get('initial_quantity',0)-trade['quantity'])
    return trades,audit


def settle_targets(targets, prices, equity, config, multiplier, *, check_edge=True):
    """Integer endpoint paper replay; unavailable exit is never a zero return."""
    trades,audit=plan_integer_targets(targets,prices,equity,config,multiplier,check_edge=check_edge)
    unresolved=False;total_notional=0.
    for trade in trades:
        quantity=trade['quantity']
        if quantity<=0:continue
        direction=int(np.sign(trade['weight']));entry=trade['entry'];price=prices[trade['symbol']]
        total_notional+=quantity*entry
        if not price.get('exit_valid'):
            trade.update(status='unresolved_exit',gross_pnl=None,net_pnl=None,costs=None)
            unresolved=True;continue
        exit_price=price['exit']
        if not math.isfinite(exit_price) or exit_price<=0:raise ValueError('invalid exit price')
        charges=fees(quantity,entry,exit_price,direction,config,multiplier)
        gross=direction*quantity*(exit_price-entry)
        trade.update(status='closed',exit=exit_price,gross_pnl=gross,net_pnl=gross-charges['total'],costs=charges['total'],fee_detail=charges)
    closed=[trade for trade in trades if trade['status']=='closed']
    partial=math.fsum(trade['net_pnl'] for trade in closed)
    return dict(status='unresolved_exit' if unresolved else 'settled',opening_equity=equity,
        closing_equity=None if unresolved else equity+partial,net_pnl=None if unresolved else partial,
        closed_trade_net_pnl=partial,gross_pnl=math.fsum(trade['gross_pnl'] for trade in closed),
        costs=math.fsum(trade['costs'] for trade in closed),filled_gross=total_notional/equity,
        execution_risk_audit=audit,trades=trades)
