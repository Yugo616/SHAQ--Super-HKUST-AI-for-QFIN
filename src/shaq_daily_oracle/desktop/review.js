// Display only: prices and predictions are read from their saved records.
const SHAQRunCaption=(()=>{
  function describe(row={},timeZone=Intl.DateTimeFormat().resolvedOptions().timeZone){
    const raw=String(row.trade_date||row.manifest?.trade_date||row.evidence?.as_of_et||'');
    const day=/^(\d{4})-(\d{2})-(\d{2})/.exec(raw);
    const title=day?`${day[1]}年${Number(day[2])}月${Number(day[3])}日运行`:'运行日期未记录';
    const stamp=row.completed_at_et;
    if(stamp&&/(Z|[+-]\d{2}:\d{2})$/.test(stamp)){
      const date=new Date(stamp);
      if(Number.isFinite(date.getTime())){
        const parts=Object.fromEntries(new Intl.DateTimeFormat('zh-CN',{timeZone,
          year:'numeric',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',
          second:'2-digit',hourCycle:'h23'}).formatToParts(date).map(p=>[p.type,p.value]));
        return {title,completion:`结束于 ${parts.year}年${parts.month}月${parts.day}日 ${parts.hour}:${parts.minute}:${parts.second}（本机时间）`};
      }
    }
    return {title,completion:['running','queued'].includes(row.status)?'运行中':
      ['engineering_failure','failed','partial_failure'].includes(row.status)?'未完成':'结束时间未记录'};
  }
  return {describe};
})();
const SHAQResults=(()=>{
  const esc=value=>SHAQAccounts.escape(value),usd=value=>SHAQAccounts.usd(value);
  const direction=value=>({bullish:'看涨',bearish:'看跌',neutral:'中性'}[value]||'—');
  function outcome(label={},prediction={}){
    const price=value=>typeof value==='number'&&Number.isFinite(value)&&value>0?value:null;
    const opening=price(label.official_unadjusted_open),closing=price(label.official_unadjusted_close);
    const ready=['provisional','final'].includes(label.status)&&opening!==null&&closing!==null;
    const change=ready?(closing/opening-1)*100:null;
    const actual=ready?(closing>opening?'bullish':closing<opening?'bearish':'neutral'):null;
    return {opening,closing,change,correct:actual&&['bullish','bearish','neutral'].includes(prediction.direction)?actual===prediction.direction:null};
  }
  function dailyHtml(rows,accounts=[],versions=[]){
    const signed=value=>value==null?'—':`${value>=0?'+':'-'}${usd(Math.abs(value))}`;
    const body=rows.flatMap(row=>{
      const predictions=row.predictions?.length?row.predictions:[{}];
      const account=accounts.find(value=>value.batch_id===row.batch_id&&value.variant_key===row.variant_key);
      const meta=SHAQAccounts.historyIdentity(row,versions),model=SHAQAccounts.modelCaption([],row.model);
      const caption=SHAQRunCaption.describe(row);
      const phase=row.status==='engineering_failure'?'运行失败':row.superseded_by?'已被当日更新结果替代':row.score_eligible===false?'过时结果，仅供参考':row.status==='empty'?'空榜':'已正常运行';
      const complete=['final','provisional','empty'].includes(account?.status);
      const total=complete?signed(account.net_pnl):'—';
      const retry=account?.reconciliation_pending?'<span>上次结算 · 待重新核对</span> <button class="text-button" data-reconcile-results>重新核对</button>':['unavailable','incomplete','error'].includes(account?.status)?` <button class="text-button" data-retry-minute-date="${esc(row.trade_date)}">补取缺失行情</button>`:'';
      const remove=row.can_delete?`<button class="text-button" data-delete-history="${esc(row.batch_id)}" data-delete-variant="${esc(row.variant_key)}" data-delete-hash="${esc(row.variant_result_sha256)}">删除</button>`:'';
      const header=`<tr class="result-group" data-comparison-group="true" data-batch="${esc(row.batch_id)}" data-variant-key="${esc(row.variant_key)}"><td colspan="9"><div class="result-group-heading"><span class="result-group-choice"></span><b>${esc(caption.title)} · ${esc(meta.method_name)}</b><span class="run-completion">${esc(caption.completion)}</span><span>${esc(model?model+' · ':'')}${esc(phase)}</span><span class="result-group-total">当日合计 ${total} · 余额 ${usd(account?.account_balance)}</span>${retry}${remove}</div></td></tr>`;
      return [header,...predictions.map(prediction=>{
        const value=outcome(row.labels?.[prediction.symbol],prediction);
        const trade=account?.trades?.find(item=>item.symbol===prediction.symbol);
        const missing=trade?.status==='unavailable_entry'||trade?.status==='open_incomplete';
        const pnl=trade?.status==='closed'?signed(trade.net_pnl):missing?'缺少行情':!prediction.symbol&&row.status==='empty'?'无交易':'—';
        const exception=trade?.entry_exception?` <small>本次使用${esc(trade.entry_reference_at_et?.slice(11,16)||'替代分钟')}</small>`:'';
        return `<tr class="clickable" data-batch="${esc(row.batch_id)}" data-variant-key="${esc(row.variant_key)}" data-result-symbol="${esc(prediction.symbol||'')}"><td></td><td></td><td><button type="button" class="text-button result-open" aria-label="查看 ${esc(prediction.symbol||'本次')} 分析">${esc(prediction.symbol||'查看分析')}</button>${exception}</td><td>${direction(prediction.direction)}</td><td>${usd(value.opening)}</td><td>${usd(value.closing)}</td><td>${value.change===null?'—':value.change.toFixed(2)+'%'}</td><td>${value.correct===null?'—':value.correct?'正确':'错误'}</td><td>${pnl}</td></tr>`;
      })];
    }).join('');
    return `<div class="account-scroll"><table class="table result-table"><thead><tr><th></th><th></th><th>股票</th><th>预测方向</th><th>开盘价</th><th>收盘价</th><th>开收涨跌幅</th><th>对错</th><th>本股净盈亏</th></tr></thead><tbody>${body||'<tr><td colspan="9">尚无本地研究记录</td></tr>'}</tbody></table></div>`;
  }
  return {dailyHtml,outcome};
})();

// Cache only verified, saved reports. No model or market-data acquisition here.
const SHAQReplayCache=(()=>{
  function create(read){
    const entries=new Map(),revisions=new Map();let warming=null;
    const peek=id=>{const entry=entries.get(id);return entry?.revision===revisions.get(id)?entry?.value:null};
    async function get(id){
      const revision=revisions.get(id),previous=entries.get(id);
      if(previous&&previous.revision===revision&&previous.value)return previous.value;
      if(previous&&previous.revision===revision&&previous.promise)return previous.promise;
      const entry={revision};entries.set(id,entry);
      entry.promise=Promise.resolve().then(()=>read(id)).then(value=>{
        if(revisions.get(id)!==revision)return get(id);
        // A failed or running batch may gain results when it is resumed.
        // Share its in-flight read, but do not freeze the incomplete response.
        if(value?.status?.all_variants_completed!==false)entry.value=value;
        return value;
      }).catch(error=>{entry.error=error;throw error}).finally(()=>{entry.promise=null});
      return entry.promise;
    }
    async function warm(dashboard={}){
      const rows=dashboard.daily_results||[],ids=[...new Set(rows.map(row=>row.batch_id))];
      for(const id of ids)revisions.set(id,JSON.stringify([
        rows.filter(row=>row.batch_id===id),
        (dashboard.batches||[]).find(row=>row.batch_id===id),
        (dashboard.virtual_accounts?.results||[]).filter(row=>row.batch_id===id)]));
      for(const id of revisions.keys())if(!ids.includes(id)){revisions.delete(id);entries.delete(id)}
      if(warming)return warming;
      warming=(async()=>{
        // Sequential reads keep background preparation from saturating disk/bridge.
        for(const id of revisions.keys()){
          const entry=entries.get(id);
          if(entry?.revision===revisions.get(id)&&(entry.value||entry.error))continue;
          try{await get(id)}catch(_){/* Click permits a retry; never cache fake content. */}
        }
      })();
      try{await warming}finally{warming=null}
    }
    return {get,peek,warm};
  }
  const cache=create(id=>api('get_shadow_batch',id,false));
  return {create,...cache};
})();

if(typeof document!=='undefined'){
  const beforeBatch=renderBatch;
  renderBatch=function(batch,key,symbol){
    beforeBatch(batch,key,symbol);
    const selected=key&&batch.variants?.[key]?key:Object.keys(batch.variants||{})[0];
    const modelLine=q('#batch-detail .batch-head > p:not(.eyebrow)');
    if(modelLine){
      const name=batch.model_display?.[selected]?.name||SHAQAccounts.modelCaption(batch.model_calls||[],batch.variants?.[selected]?.model_name);
      modelLine.textContent=name?`运行模型：${name}`:'';
      modelLine.hidden=!name;
    }
    const selector=q('#compare-version');if(!selector)return;
    selector.onchange=async()=>{
      const target=q('#version-comparison');
      if(!selector.value){target.comparisonRequest=null;target.innerHTML='';return;}
      await showRunComparison({batch_id:batch.batch_id,variant_key:selected},
        {batch_id:batch.batch_id,variant_key:selector.value},target);
    };
  };
  const beforeCandidate=window.showCandidate;
  window.showCandidate=function(batchId,key,symbol){
    beforeCandidate(batchId,key,symbol);
    const batch=state.selectedBatch,variant=batch?.variants?.[key];
    const recovered=batch?.candidate_recoveries?.[key];
    const recoveredReports=recovered?.reports_by_symbol?.[symbol];
    if(recoveredReports){
      const area=q('#candidate-analysis .domains');
      if(area)area.innerHTML=recoveredReports.map(r=>`<article class="domain"><h4>${esc(moduleName(r.domain))} · ${dir(r.verdict)}</h4><p><b>支持理由：</b><span translate="${r.thesis?'no':'yes'}">${esc(r.thesis)}</span></p><p><b>反方：</b><span translate="${r.antithesis?'no':'yes'}">${esc(r.antithesis)}</span></p><p><b>未知：</b><span translate="${r.unknowns?.length?'no':'yes'}">${esc((r.unknowns||[]).join('；')||'无')}</span></p><p><b>失效条件：</b><span translate="${r.invalidation?.length?'no':'yes'}">${esc((r.invalidation||[]).join('；')||'无')}</span></p></article>`).join('');
      const review=q('#candidate-analysis .adversary');
      if(review)review.innerHTML='<b>补充反方审查：</b><span translate="no">'+esc(recovered.adversary_by_symbol?.[symbol]?.strongest_countercase||'—')+'</span>';
      const title=q('#candidate-analysis h2');if(title)title.textContent=symbol+' · 分析已补齐，原发布结果保持不变';
      const catalog=Object.fromEntries((batch.evidence?.catalog||[]).map(row=>[row.evidence_id,row]));
      const ids=[...new Set(recoveredReports.flatMap(row=>row.evidence_ids||[]))];
      q('#candidate-analysis')?.insertAdjacentHTML('beforeend',`<details><summary>补充分析引用依据</summary>${ids.map(id=>{const e=catalog[id]||{};return `<p>${esc(id)} · ${esc(e.provider||'')}<br><span translate="no">${esc(e.source_uri||'')}</span><br>${esc(e.captured_at||'')} · ${esc(e.raw_sha256||'')}</p>`}).join('')}</details>`);
    }
    const prediction=variant?.predictions?.find(row=>row.symbol===symbol)||{};
    const value=SHAQResults.outcome(batch?.labels?.labels?.[symbol],prediction);
    const panel=q('#candidate-analysis .aftermarket');
    const day=batch?.virtual_accounts?.results?.find(row=>row.variant_key===key);
    const trade=day?.trades?.find(row=>row.symbol===symbol);
    const clock=value=>value?String(value).slice(11,16)+' ET':'时间未记录';
    if(panel)panel.innerHTML=`<b>盘后方向成绩</b><div class="replay-price-grid"><section><b>官方开盘 → 收盘</b><p>开盘 ${SHAQAccounts.usd(value.opening)} · 收盘 ${SHAQAccounts.usd(value.closing)}</p><p>开收涨跌幅 ${value.change===null?'—':value.change.toFixed(2)+'%'} · ${value.correct===null?'—':value.correct?'正确':'错误'}</p></section><section><b>模拟开仓 → 平仓</b>${trade?`<p>${esc(clock(trade.entry_reference_at_et||day.entry_reference_at_et))} 参考价 ${SHAQAccounts.usd(trade.entry_reference_open)} · 模拟成交价 ${SHAQAccounts.usd(trade.entry_price)}</p><p>${esc(clock(trade.exit_reference_at_et||day.exit_reference_at_et))} 参考价 ${SHAQAccounts.usd(trade.exit_reference_open)} · 模拟成交价 ${SHAQAccounts.usd(trade.exit_price)}</p><p>${esc(trade.quantity??'—')} 股 · 净盈亏 ${SHAQAccounts.usd(trade.status==='closed'?trade.net_pnl:null)}</p>`:'<p>尚无模拟成交记录</p>'}</section></div>`;
    qa('#candidate-analysis .domain h4').forEach((heading,index)=>{const report=(recoveredReports||variant?.reports_by_symbol?.[symbol])?.[index];if(report)heading.textContent=moduleName(report.domain)+' · '+dir(report.verdict)});
  };

  renderHistory=function(){
    const dashboard=state.data.dashboard;
    if(!dashboard.cached&&(dashboard.loading||dashboard.load_error)){
      const failed=state.data.dashboard.load_error;
      q('#history').innerHTML=`<section class="sheet" role="status"><p>${failed?'历史记录暂未载入，请重试。':'正在读取历史记录…'}</p>${failed?'<button class="secondary" id="retry-history">重试</button>':''}</section>`;
      if(failed)q('#retry-history').onclick=()=>{state.data.dashboard={loading:true};renderHistory();void load();};
      return;
    }
    const all=state.data.dashboard.daily_results||[],versions=state.data.versions||[];
    const accounts=state.data.dashboard.balance_preview||state.data.dashboard.virtual_accounts||{},filters=wb.filters;
    const identities=new Map(all.map(row=>{const meta=historyIdentity(row);return [meta.filter_key,meta.method_name]}));
    const models=[...new Set(all.map(row=>row.model||'未记录模型'))];
    const rows=all.filter(row=>(!filters.from||row.trade_date>=filters.from)&&(!filters.to||row.trade_date<=filters.to)&&(!filters.version||historyIdentity(row).filter_key===filters.version)&&(!filters.model||(row.model||'未记录模型')===filters.model));
    q('#history').innerHTML=`<div class="history-filters"><label>开始日期<input id="history-from" type="date" value="${esc(filters.from||'')}"></label><label>结束日期<input id="history-to" type="date" value="${esc(filters.to||'')}"></label><label>版本<select id="history-version"><option value="">全部版本</option>${[...identities].map(([key,name])=>`<option value="${esc(key)}"${filters.version===key?' selected':''}>${esc(name)}</option>`).join('')}</select></label><label>模型<select id="history-model"><option value="">全部模型</option>${models.map(model=>`<option${filters.model===model?' selected':''}>${esc(model)}</option>`).join('')}</select></label></div><section class="sheet balance-overview">${SHAQAccounts.compactOverviewHtml(accounts,versions,filters,all)}</section><section class="sheet"><h2>每日结果</h2>${SHAQResults.dailyHtml(rows,accounts.results||[],versions)}</section>`;
    for(const [id,key] of [['history-from','from'],['history-to','to'],['history-version','version'],['history-model','model']])q('#'+id).onchange=event=>{filters[key]=event.target.value;renderHistory()};
    const jobs=state.data.jobs||[], unfinished=new Map();
    for(const job of jobs)if(job.batch_id&&['failed','partial_failure'].includes(job.status)&&
      !jobs.some(other=>other.batch_id===job.batch_id&&['complete','running','queued'].includes(other.status)))unfinished.set(job.batch_id,job);
    if(unfinished.size)q('#history').innerHTML+=`<details class="sheet" data-view-key="unfinished-history"><summary>未完成分析（${unfinished.size}）</summary>${[...unfinished.values()].map(job=>`<p>${esc(SHAQProgress.etDay(job.started_at_et)||'日期未记录')} <button class="secondary" data-history-resume="${esc(job.batch_id)}">继续未完成分析</button></p>`).join('')}</details>`;
    qa('[data-history-resume]').forEach(button=>button.onclick=async()=>{
      button.disabled=true;button.textContent='正在恢复…';try{await resumeOriginalBatch(button.dataset.historyResume)}catch(error){notice(SHAQProgress.failureText(error),true)}finally{button.disabled=false}
    });
    qa('[data-result-symbol]').forEach(row=>row.onclick=()=>loadBatch(row.dataset.batch,row.dataset.variantKey,row.dataset.resultSymbol||undefined));
    qa('[data-delete-history]').forEach(button=>button.onclick=async event=>{
      event.stopPropagation();
      const row=all.find(r=>r.batch_id===button.dataset.deleteHistory&&r.variant_key===button.dataset.deleteVariant);
      if(!row)return;
      const caption=SHAQRunCaption.describe(row),name=SHAQAccounts.historyIdentity(row,versions).method_name;
      const confirmation=`删除这次旧结果？\n${caption.title} · ${name}\n${caption.completion}\n当天有效结果和余额不受影响。`;
      if(!confirm(window.SHAQI18n?.text(confirmation)||confirmation))return;
      button.disabled=true;
      try{await api('delete_history_result',row.batch_id,row.variant_key,button.dataset.deleteHash);await load(false)}
      catch(error){notice(error.message,true);button.disabled=false}
    });
    qa('[data-retry-minute-date]').forEach(button=>{
      button.disabled=['running','already_running'].includes(state.data.result_refresh?.status);
      button.onclick=async event=>{event.stopPropagation();button.disabled=true;button.textContent='正在补取…';try{await api('retry_missing_minutes',button.dataset.retryMinuteDate);await load(false)}catch(error){notice(error.message,true);button.disabled=false;button.textContent='补取缺失行情'}};
    });
    qa('[data-reconcile-results]').forEach(button=>button.onclick=async event=>{
      event.stopPropagation();button.disabled=true;
      try{await api('refresh_prices_and_results');await load(false)}
      catch(error){notice(error.message,true)}finally{button.disabled=false}
    });
    addHistoryComparisonControls();
    if(dashboard.cached){
      const status=document.createElement('div');status.className='history-cache-status';status.setAttribute('role','status');
      status.textContent=dashboard.load_error?'显示上次载入的记录，本次更新未成功。':'显示上次载入的记录，正在更新…';
      if(dashboard.load_error){
        const retry=document.createElement('button');retry.className='text-button';retry.textContent='重试';
        retry.onclick=()=>{dashboard.loading=true;dashboard.load_error=false;renderHistory();void load();};status.appendChild(retry);
      }
      q('#history').prepend(status);
      qa('[data-delete-history],[data-retry-minute-date],[data-reconcile-results]').forEach(button=>button.disabled=true);
    }
    // Stock rows share one frozen version record. Offer that record once,
    // while keeping different batches of the same version independently selectable.
    const comparisonRecords=new Set();
    qa('#history .compare-record').forEach(input=>{
      const key=input.dataset.comparisonKey;
      if(comparisonRecords.has(key))input.remove();else comparisonRecords.add(key);
    });
  };
}
