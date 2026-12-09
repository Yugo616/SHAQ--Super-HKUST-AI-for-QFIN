const state={data:null,page:'run',selectedBatch:null,editorDocument:null,githubDevice:null,runSelections:null,replay:null,replayGeneration:0};
const q=s=>document.querySelector(s),qa=s=>[...document.querySelectorAll(s)];
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const api=async(name,...args)=>{const fn=window.pywebview?.api?.[name];if(!fn)throw new Error('桌面服务尚未连接');const saved=window.SHAQUpdateExit?.beforeSave(name,args);const r=await fn(...args);if(!r?.ok){const error=new Error(r?.error||'操作失败');if(r?.diagnostic)error.diagnostic=r.diagnostic;throw error}window.SHAQUpdateExit?.afterSave(saved);return r.value};
const dir=v=>({bullish:'看涨',bearish:'看跌',neutral:'中性',unavailable:'无数据',not_applicable:'今日不适用'}[v]||v||'—');
function notice(text,bad=false){const n=q('#notice');n.textContent=text;n.className='notice '+(bad?'bad':'');setTimeout(()=>n.classList.add('hidden'),6500)}
function refreshStatusText(value={}){const status=value.status||'idle',retry=value.next_retry_at?` · 将于 ${String(value.next_retry_at).slice(11,16)} 重试失败项`:'';
  const failures=[...(value.result?.failures||[]),...(value.result?.minute_settlement?.failures||[]),...(value.result?.stage_failures||[])];
  const raw=String(value.error||failures[0]?.message||'请重试失败项');
  const reason=/database.*locked|SQLITE_BUSY|SQLITE_LOCKED/i.test(raw)?'本地数据暂时被占用，已保存结果不受影响':
    /target minutes unavailable|missing.*minute|minute.*missing/i.test(raw)?'缺少目标分钟行情，已保存结果不受影响':
    /offline|connect|network|timeout|timed out/i.test(raw)&&!/[\u3400-\u9fff]/.test(raw)?'行情网络连接暂未完成':
    /[\u3400-\u9fff]/.test(raw)?raw.replace(/\s+/g,' ').slice(0,120):'暂未完成，请重试；详细原因可在技术详情查看';
  if(status==='running'||status==='already_running')return ({setup:'正在准备价格更新',daily_labels:'正在核验开收盘价格',minute_settlement:'正在获取成交分钟并核对余额'}[value.stage]||'正在更新价格与成绩…');
  if(status==='interrupted')return '上次价格更新已中断；已有成绩保留，可重新更新。';
  if(status==='complete')return '价格与成绩更新完成';
  if(status==='partial_failure')return `价格与成绩：${Number(value.failure_count||0)} 项暂未更新 · ${reason}${retry}`;
  if(status==='failed')return `价格与成绩：${reason}${retry}`;return ''}
function metric(label,value,note=''){return `<div class="metric"><span>${esc(label)}</span><strong>${esc(value)}</strong>${note?`<small>${esc(note)}</small>`:''}</div>`}
function versionKey(v){return `${v.author||'team'}/${v.version_id}`}
function selectedVersions(){return qa('.version-check:checked').map(box=>({author:box.dataset.author,version_id:box.dataset.version}))}
function rememberSelections(){state.runSelections=new Set(selectedVersions().map(v=>`${v.author}/${v.version_id}`))}

function renderRun(){const versions=state.data.versions||[],jobs=state.data.jobs||[],profiles=state.data.settings.model_profiles||[];if(state.runSelections===null)state.runSelections=new Set(versions.filter(v=>v.version_id==='main').map(versionKey));const checks=versions.map(v=>`<label class="version-card"><input class="version-check" type="checkbox" data-author="${esc(v.author||'team')}" data-version="${esc(v.version_id)}" ${state.runSelections.has(versionKey(v))?'checked':''}><div><b>${esc(v.label)}</b><span>${v.version_id==='main'?'只读基准方法':esc(v.description||'团队方法版本')}</span><small>${esc((v.source_commit_sha||v.version_sha256||'').slice(0,12))}</small></div></label>`).join('');const profileOptions=profiles.map(p=>`<option value="${esc(p.profile_id)}" ${p.profile_id===state.data.settings.active_model_profile_id?'selected':''}>${esc(p.profile_id)} · ${esc(p.model)}</option>`).join('');const jobRows=jobs.slice(0,4).map(j=>`<div class="job ${esc(j.status)}"><i></i><div><b>${esc(j.message)}</b><span>${esc(j.job_id)}${j.batch_id?' · '+esc(j.batch_id):''}</span></div><em>${esc(j.status)}</em></div>`).join('')||'<div class="empty">暂无运行记录</div>';q('#run').innerHTML=`<div class="hero"><div><p class="eyebrow">方法对照</p><h2>运行分析</h2><p>各方法使用相同候选、数据与模型，结果保存在本机。</p></div><div class="zero-order">0<small>允许订单</small></div></div><div class="grid-main"><div class="card"><div class="section-head"><div><h3>选择版本</h3><p>选择本次运行的方法。</p></div><button class="secondary" id="select-all">全选</button></div><div class="version-list">${checks||'<div class="empty">尚无可运行版本</div>'}</div></div><div class="card run-panel"><h3>运行配置</h3><label>模型配置<select id="run-profile">${profileOptions||'<option>请先添加模型</option>'}</select></label><div id="estimate" class="estimate">选择方法后估算调用次数。</div><button class="primary large" id="start-batch" ${profiles.length?'':'disabled'}>开始分析</button><p>缺少合格数据的领域不参与判断。</p></div></div><div class="card"><h3>本机任务</h3><div class="jobs">${jobRows}</div></div>`;q('#select-all').onclick=()=>{const all=qa('.version-check');const on=all.some(x=>!x.checked);all.forEach(x=>x.checked=on);rememberSelections();estimate()};qa('.version-check').forEach(x=>x.onchange=()=>{rememberSelections();estimate()});q('#run-profile').onchange=estimate;q('#start-batch').onclick=startBatch;estimate()}
async function estimate(){const target=q('#estimate');if(!target)return;const items=selectedVersions();if(!items.length){target.textContent='至少选择一个版本。';return}try{const v=await api('estimate_shadow_batch',items,q('#run-profile')?.value||'',q('#run-model')?.value||'');target.innerHTML=`<b>${v.selected_versions} 个版本</b> · 最多 ${v.maximum_unique_model_calls} 次独特调用 · 模型超时上限约 ${v.maximum_model_wait_minutes} 分钟<br><span>主要可用：${esc(v.available_domains.join('、'))}</span><br><span>受限：${esc([...v.limited_domains,...v.unavailable_domains].join('；'))}</span><br><small>${esc(v.note)}</small>`}catch(e){target.textContent=e.message}}
async function startBatch(){if(q('#run-model')&&(!q('#run-model').value||q('#run-model').disabled)){notice('请选择当前连接的分析模型',true);return}const items=selectedVersions();if(!items.length){notice('请至少选择一个版本',true);return}try{const job=await api('start_shadow_batch',items,q('#run-profile').value,q('#run-model')?.value||'');notice(job.message||'批量任务已开始');await load()}catch(e){notice(e.message,true)}}

function renderEditor(){const versions=state.data.versions||[],skills=Object.keys(state.data.skill_explanations||{}),vopts=versions.map(v=>`<option value="${esc(versionKey(v))}">${esc(v.label)}</option>`).join(''),sopts=skills.map(s=>`<option value="${esc(s)}">${esc((state.data.skill_explanations||{})[s])}</option>`).join('');q('#editor').innerHTML=`<div class="editor-toolbar"><label>查看版本<select id="edit-version">${vopts}</select></label><label>专业领域<select id="edit-skill">${sopts}</select></label><button class="secondary" id="load-skill">查看方法</button></div><div class="card package-intro"><h2 id="skill-title">选择一个领域</h2><p id="skill-explanation">编辑分析方法、研究依据与角色设置。</p></div><div class="editor-tabs"><button class="tab active" data-editor-tab="method">分析方法</button><button class="tab" data-editor-tab="foundations">研究依据</button><button class="tab" data-editor-tab="agent">角色与呈现</button></div><div class="editor-panel card" data-editor-panel="method"><p class="eyebrow">分析方法 · SKILL.md</p><textarea id="skill-method" spellcheck="false" placeholder="选择领域后显示分析方法"></textarea></div><div class="editor-panel card hidden" data-editor-panel="foundations"><p class="eyebrow">研究依据 · references/foundations.md</p><textarea id="skill-foundations" spellcheck="false" placeholder="选择领域后显示研究来源与采用理由"></textarea></div><div class="editor-panel card hidden" data-editor-panel="agent"><p class="eyebrow">角色与呈现 · agents/openai.yaml</p><div class="form-grid compact-form"><label class="wide">显示名称<input id="agent-display-name"></label><label class="wide">一句话职责<input id="agent-description"></label><label class="wide">默认任务提示<textarea id="agent-prompt" rows="6"></textarea></label><p class="wide inline-status" id="agent-policy">系统调用规则由程序锁定。</p></div></div><div class="editor-grid package-footer"><div class="card"><label>草稿版本名<input id="draft-id" placeholder="例如 event-gap-01"></label><button class="primary" id="save-draft">保存修改</button></div><div class="card skill-diff"><b id="diff-title">与基准方法的差异</b><pre id="skill-diff">选择版本后显示逐行差异</pre></div></div><div class="card decision-editor"><div class="section-head"><div><p class="eyebrow">高级 · 决策规则</p><h3>候选发布规则</h3><p>使用已保存的六领域结论，测试通过后保存到当前方法。</p></div><span class="status" id="decision-test-status">等待测试</span></div><div class="editor-tabs"><button class="tab active" data-decision-tab="code">规则代码</button><button class="tab" data-decision-tab="cases">固定测试</button></div><div data-decision-panel="code"><textarea id="decision-script" spellcheck="false"></textarea></div><div class="hidden" data-decision-panel="cases"><textarea id="decision-cases" spellcheck="false"></textarea></div><div class="section-head"><button class="secondary" id="test-decision">运行固定测试</button><button class="primary" id="save-decision">测试并保存到同一草稿</button></div><pre id="decision-diff">与基准决策规则一致</pre></div>`;q('#load-skill').onclick=loadSkill;q('#save-draft').onclick=saveDraft;q('#test-decision').onclick=()=>saveDecision(false);q('#save-decision').onclick=()=>saveDecision(true);qa('[data-editor-tab]').forEach(button=>button.onclick=()=>{qa('[data-editor-tab]').forEach(x=>x.classList.toggle('active',x===button));qa('[data-editor-panel]').forEach(x=>x.classList.toggle('hidden',x.dataset.editorPanel!==button.dataset.editorTab))});qa('[data-decision-tab]').forEach(button=>button.onclick=()=>{qa('[data-decision-tab]').forEach(x=>x.classList.toggle('active',x===button));qa('[data-decision-panel]').forEach(x=>x.classList.toggle('hidden',x.dataset.decisionPanel!==button.dataset.decisionTab))});loadSkill()}
async function loadSkill(){try{const [author,version_id]=q('#edit-version').value.split('/'),[doc,decision]=await Promise.all([api('get_skill_document',version_id,author,q('#edit-skill').value),api('get_decision_document',version_id,author)]),pkg=doc.package;state.editorDocument=doc;q('#skill-method').value=pkg.method;q('#skill-foundations').value=pkg.foundations;q('#agent-display-name').value=pkg.agent_profile.display_name;q('#agent-description').value=pkg.agent_profile.short_description;q('#agent-prompt').value=pkg.agent_profile.default_prompt;q('#agent-policy').textContent=pkg.agent_profile.allow_implicit_invocation?'这是唯一可由总控隐式调用的入口。':'该领域只由每日研究总控调用。';q('#skill-title').textContent=pkg.agent_profile.display_name;q('#skill-explanation').textContent=doc.chinese_explanation;q('#diff-title').textContent=`与基准方法的差异 · ${doc.changed_lines} 行变化`;q('#skill-diff').textContent=doc.diff_from_main||'与 main 完全一致';q('#decision-script').value=decision.script;q('#decision-cases').value=decision.cases;q('#decision-diff').textContent=decision.diff_from_main||'与基准决策规则一致';q('#decision-test-status').textContent=`${decision.test_receipt.case_count} 项测试通过`;q('#decision-test-status').classList.add('ok')}catch(e){notice(e.message,true)}}
async function saveDraft(){if(!state.data.settings.github_login){notice('请先在系统设置里登录GitHub',true);return}const id=q('#draft-id').value.trim();if(!id){notice('请填写草稿版本名',true);return}try{const profile={display_name:q('#agent-display-name').value.trim(),short_description:q('#agent-description').value.trim(),default_prompt:q('#agent-prompt').value.trim(),allow_implicit_invocation:state.editorDocument.package.agent_profile.allow_implicit_invocation};await api('save_skill_package_draft',q('#edit-skill').value,q('#skill-method').value,q('#skill-foundations').value,profile,id);await load(false);notice('完整领域包已保存到本机草稿；可继续改其他领域后一起上传。')}catch(e){notice(e.message,true)}}
async function saveDecision(save){if(save&&!state.data.settings.github_login){notice('请先在系统设置里登录GitHub',true);return}const id=q('#draft-id').value.trim();if(save&&!id){notice('请填写草稿版本名',true);return}try{const v=save?await api('save_decision_draft',q('#decision-script').value,q('#decision-cases').value,id):await api('test_decision',q('#decision-script').value,q('#decision-cases').value);q('#decision-test-status').textContent=`${v.test_receipt.case_count} 项测试通过`;q('#decision-test-status').classList.add('ok');if(save){await load(false);notice('决策规则与固定测试已保存到同一草稿。')}else notice('决策规则测试通过。')}catch(e){q('#decision-test-status').textContent='测试失败';q('#decision-test-status').classList.remove('ok');notice(e.message,true)}}

function renderUpload(){const s=state.data.settings,drafts=state.data.drafts||[],allowed=s.github_upload_allowed===true;const options=drafts.map(d=>`<option value="${esc(d.draft_id)}">${esc(d.draft_id)} · ${esc(Object.keys(d.skill_hashes||{}).map(x=>x.split('/')[1]).filter((x,i,a)=>a.indexOf(x)===i).join('、'))}</option>`).join('');q('#upload').innerHTML=`<div class="card upload-single"><h2>上传方法版本</h2><p>上传所选草稿中的方法、研究依据与角色设置。</p><label>选择本地草稿<select id="upload-id">${options||'<option value="">还没有本地草稿</option>'}</select></label><label>修改说明<textarea id="upload-description" rows="4" placeholder="说明本次修改的内容与依据"></textarea></label><button class="primary" id="upload-button" ${allowed&&drafts.length?'':'disabled'}>上传版本</button><p class="inline-status">${allowed?'可上传':'当前账号仅可下载团队版本。'}</p></div>`;q('#upload-button').onclick=async()=>{try{const v=await api('upload_skill_draft',q('#upload-id').value,q('#upload-description').value.trim());notice(`已上传到 ${v.branch} · ${v.commit_sha.slice(0,12)}`);await load();showPage('upload')}catch(e){notice(e.message,true)}}}

function renderUpdates(){q('#updates').innerHTML=`<div class="card"><div class="section-head"><div><h3>团队方法版本</h3><p>查看并下载团队方法版本。</p></div><button class="primary" id="check-updates">检查 GitHub</button></div><div id="update-list" class="update-list"><div class="empty">尚未检查团队更新</div></div></div>`;q('#check-updates').onclick=checkUpdates}
async function checkUpdates(){const box=q('#update-list');box.innerHTML='<div class="empty">正在读取版本列表…</div>';try{const rows=await api('check_team_updates');box.innerHTML=rows.map(r=>`<article class="update"><div><b>${esc(r.author)} · ${esc(r.version_id)}</b><p>${esc(r.description)}</p><span>${esc((r.changed_domains||[]).join('、'))} · ${esc(r.created_at)}</span></div><button class="${r.installed?'secondary':'primary'} install-version" data-branch="${esc(r.branch)}" data-author="${esc(r.author)}" data-version="${esc(r.version_id)}" ${r.installed?'disabled':''}>${r.installed?'已下载':'下载版本'}</button></article>`).join('')||'<div class="empty">暂无新版本</div>';qa('.install-version').forEach(b=>b.onclick=async()=>{try{await api('install_team_version',b.dataset.branch,b.dataset.author,b.dataset.version);notice('版本已校验并下载到本地');await load();showPage('updates');checkUpdates()}catch(e){notice(e.message,true)}})}catch(e){box.innerHTML=`<div class="empty bad-text">${esc(e.message)}</div>`}}

const money=v=>v===null||v===undefined?'—':`${Number(v)>=0?'+':''}$${Number(v).toFixed(2)}`;
const replayStatus=s=>({provisional:'初步',final:'已复核',pending:'等待结果',empty:'空榜',engineering_failure:'工程失败'}[s]||s);
function renderHistory(){const d=state.data.dashboard,rows=d.daily_results||[],finalRows=rows.filter(r=>r.status==='final'),correct=finalRows.reduce((n,r)=>n+Number(r.correct||0),0),incorrect=finalRows.reduce((n,r)=>n+Number(r.incorrect||0),0);const table=rows.map(r=>`<tr class="clickable" data-batch="${esc(r.batch_id)}" data-variant-key="${esc(r.variant_key)}"><td>${esc(r.trade_date)}</td><td>${esc(r.label)}</td><td>${(r.predictions||[]).map(p=>`${esc(p.symbol)} ${dir(p.direction)}`).join('、')||'空榜'}</td><td>${r.status==='final'?`${r.correct} / ${r.incorrect}`:'—'}</td><td>${money(r.daily_pnl)}</td><td>${money(r.cumulative_pnl)}</td><td><span class="status ${r.status==='final'||r.status==='empty'?'ok':r.status==='engineering_failure'?'bad':''}">${replayStatus(r.status)}</span></td></tr>`).join('')||'<tr><td colspan="7">尚无本地研究记录</td></tr>';q('#history').innerHTML=`<div class="metrics">${metric('已核验方向',correct+incorrect,correct+incorrect?`${correct} 正确 · ${incorrect} 错误`:'尚无结果')}${metric('研究回放','每只固定 1 股','官方未复权开盘→收盘')}${metric('交易成本','$0.00','研究回放，不是富途成交')}</div><div class="card"><div class="section-head"><div><h2>每日版本结果</h2><p>一行就是“一个交易日 × 一个 Skill 版本”。点击任意一行，查看当天从筛选到六域判断的完整过程。</p></div></div><table class="table result-table"><thead><tr><th>日期</th><th>版本</th><th>最终结果</th><th>正确 / 错误</th><th>当日回放</th><th>累计回放</th><th>状态</th></tr></thead><tbody>${table}</tbody></table></div>`;qa('[data-batch]').forEach(row=>row.onclick=()=>loadBatch(row.dataset.batch,row.dataset.variantKey))}
function renderData(){
  const data=state.data.data_status||{};
  const labels={fresh:'已采集',collected:'已采集',historical:'历史记录',not_applicable:'无当日事件',partial_failure:'部分失败',
    not_run:'待采集',limited:'部分可用',versioned:'版本快照',unavailable:'未提供',provider_error:'接口故障'};
  const rows=(data.items||[]).map(item=>`<tr>
    <td><strong>${esc(item.name)}</strong>${item.note?`<details class="data-note"><summary>说明</summary><p>${esc(item.note)}</p></details>`:''}</td>
    <td class="data-source">${dataSource(item.source)}</td>
    <td class="data-time">${dataTimestamp(item.updated_at)}</td>
    <td>${esc(item.coverage||'—')}</td>
    <td class="data-state"><span class="status ${['fresh','collected','versioned'].includes(item.status)?'ok':item.status==='provider_error'?'bad':''}">${esc(Object.hasOwn(labels,item.status)?labels[item.status]:item.status||'—')}</span></td>
  </tr>`).join('');
  q('#data').innerHTML=`<div class="table-scroll data-table-scroll"><table class="table data-table" aria-label="数据来源与更新时间">
    <colgroup><col class="data-name-col"><col class="data-source-col"><col class="data-time-col"><col><col class="data-state-col"></colgroup>
    <thead><tr><th scope="col">数据</th><th scope="col">来源</th><th scope="col">更新时间（美东）</th><th scope="col">覆盖范围</th><th scope="col">状态</th></tr></thead>
    <tbody>${rows||'<tr><td colspan="5">暂无采集记录</td></tr>'}</tbody></table></div>`;
}
function dataTimestamp(value){
  const raw=String(value||'');
  if(!raw)return '—';
  const date=new Date(raw);
  if(!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/i.test(raw)||!Number.isFinite(date.getTime()))return esc(raw);
  const wall=new Date(raw.slice(0,19)+'Z');
  if(!Number.isFinite(wall.getTime())||wall.toISOString().slice(0,19)!==raw.slice(0,19))return esc(raw);
  const parts=Object.fromEntries(new Intl.DateTimeFormat('en-CA',{
    timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit',
    hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23',
  }).formatToParts(date).map(part=>[part.type,part.value]));
  return `<time datetime="${esc(raw)}" title="${esc(raw)}"><span>${parts.year}-${parts.month}-${parts.day}</span><span>${parts.hour}:${parts.minute}:${parts.second}</span></time>`;
}
function dataSource(value){
  const raw=String(value||'');
  const names={'yfinance':'Yahoo Finance','yfinance + OCC':'Yahoo Finance / OCC',
    'sec-edgar':'SEC EDGAR','financedatabase':'FinanceDatabase',
    'non_authoritative_reconciliation':'非官方成分核对',
    'alpaca-iex-delayed-sip-session-liquidity-v2':'Alpaca IEX / SIP'};
  let label=Object.hasOwn(names,raw)?names[raw]:raw;
  try{const url=new URL(raw);if(['https:','http:'].includes(url.protocol))label=url.hostname}catch{}
  if(label!==raw)return `<details class="data-source-detail"><summary>${esc(label)}</summary><span translate="no">${esc(raw)}</span></details>`;
  return `<span title="${esc(raw)}">${esc(label||'—')}</span>`;
}
async function loadBatch(id,key,symbol,quiet=false){
  const modal=q('#replay-modal'),target=q('#batch-detail');
  const request=(loadBatch.request||0)+1;loadBatch.request=request;
  const previousReplay=state.replay,previousGeneration=state.replayGeneration||0;
  const cache=typeof SHAQReplayCache==='undefined'?null:SHAQReplayCache;
  const cached=cache?.peek(id);
  if(!quiet){state.replay=null;state.replayGeneration=(state.replayGeneration||0)+1;}
  if(!quiet&&!cached){target.innerHTML='<section class="card operation-loading" role="status"><b>正在准备已保存的详情…</b><progress aria-label="正在读取已保存的分析"></progress><p>正在读取本地报告。</p></section>';target.scrollTop=0;}
  const invalidateReplay=()=>{loadBatch.request=(loadBatch.request||0)+1;state.replay=null;state.replayGeneration=(state.replayGeneration||0)+1};
  modal.oncancel=invalidateReplay;modal.onclose=invalidateReplay;
  q('#replay-close').onclick=()=>{invalidateReplay();modal.close()};
  if(!modal.open)modal.showModal();
  try{
    const saved=cached||(cache?await cache.get(id):await api('get_shadow_batch',id));
    const accounts=state.data?.dashboard?.virtual_accounts;
    const batch=accounts?{...saved,virtual_accounts:{...accounts,results:(accounts.results||[]).filter(row=>row.batch_id===id)}}:saved;
    if(loadBatch.request!==request||!modal.open)return;
    if(quiet&&(state.replay!==previousReplay||(state.replayGeneration||0)!==previousGeneration))return;
    if(quiet&&JSON.stringify(state.selectedBatch)===JSON.stringify(batch))return;
    const restore=quiet?preserveReadingView(target):()=>{};
    renderBatch(batch,key,symbol);
    restore();
    if(!quiet)target.scrollTop=0;
  }catch(e){
    if(loadBatch.request!==request||!modal.open)return;
    if(!quiet){
      target.innerHTML='<section class="card"><p>无法加载详情：'+esc(e.message)+'</p><button class="secondary" id="retry-replay">重新加载</button></section>';
      q('#retry-replay').onclick=()=>loadBatch(id,key,symbol);
    }
    else notice('详情更新失败，保留已显示报告：'+e.message,true);
  }
}
function screeningReason(c){const method=c.selection_method==='premarket_stock_minus_sector_absolute_residual'?'盘前走势与本行业差距较大':'盘前资料不足，按上一交易日相对行业变化筛选';const figures=[c.premarket_return!==null&&c.premarket_return!==undefined?`盘前 ${(Number(c.premarket_return)*100).toFixed(2)}%`:null,c.sector_premarket_return!==null&&c.sector_premarket_return!==undefined?`行业 ${(Number(c.sector_premarket_return)*100).toFixed(2)}%`:null,c.captured_primary_event?'已捕获公司一手事件':null].filter(Boolean);return `${method}${figures.length?' · '+figures.join(' · '):''}`}
function renderBatch(batch,initialKey){const target=q('#batch-detail');if(!target)return;const variants=Object.entries(batch.variants||{}),key=initialKey&&batch.variants[initialKey]?initialKey:variants[0]?.[0],v=batch.variants?.[key],labels=batch.labels?.labels||{},candidates=batch.evidence?.candidates||[];if(!v){target.innerHTML='<div class="card empty">该次运行没有可查看的完整版本结果。</div>';return}state.selectedBatch=batch;const caption=SHAQRunCaption.describe({...batch,completed_at_et:v.completed_at_et});const candidateButtons=candidates.map(c=>`<button class="candidate-button" data-variant="${esc(key)}" data-symbol="${esc(c.symbol)}">${esc(c.symbol)}<small>${v.integration_audit?.[c.symbol]?.published?'已发布':'候选'} · ${esc(screeningReason(c))}</small></button>`).join('');target.innerHTML=`<div class="card batch-head"><h2>${esc(caption.title)} · ${esc(v.variant?.label||key)}</h2><div class="run-completion">${esc(caption.completion)}</div><p>模型：${esc(batch.model_calls?.[0]?.response_model||'已记录模型')} · 所有版本使用同一份盘前冻结资料。</p><div class="pills">${(v.predictions||[]).map(p=>`<span class="pill ${p.direction}">${esc(p.symbol)} · ${dir(p.direction)}</span>`).join('')||'<span class="pill neutral">空榜</span>'}</div></div><div class="card"><h3>如何筛出候选</h3><div class="candidate-mini">${candidateButtons}</div></div><div id="candidate-analysis"></div>`;const first=candidates.find(c=>v.integration_audit?.[c.symbol])||candidates[0];if(first)window.showCandidate(batch.batch_id,key,first.symbol)}
window.showCandidate=function(batchId,key,symbol){const batch=state.selectedBatch,v=batch?.variants?.[key];if(!v)return;state.replay={batchId,key,symbol};const candidate=(batch.evidence?.candidates||[]).find(row=>row.symbol===symbol)||{},reports=v.reports_by_symbol?.[symbol]||[],audit=v.integration_audit?.[symbol]||{},prediction=(v.predictions||[]).find(row=>row.symbol===symbol),catalog=Object.fromEntries((batch.evidence?.catalog||[]).map(row=>[row.evidence_id,row])),used=[...new Set(reports.flatMap(r=>r.evidence_ids||[]))],label=batch.labels?.labels?.[symbol]||{},direction=prediction?.direction;const pnl=label.status==='final'&&direction?(direction==='bearish'?Number(label.official_unadjusted_open)-Number(label.official_unadjusted_close):Number(label.official_unadjusted_close)-Number(label.official_unadjusted_open)):null;const checked=label.last_checked_at_et?`最近检查 ${label.last_checked_at_et.replace('T',' ').slice(0,22)}`:'尚未取得收盘价';const eligible=label.earliest_eligible_confirmation_trading_day?`最早可确认交易日 ${label.earliest_eligible_confirmation_trading_day}`:'';const after=label.status==='final'?`已跨交易日复核：官方未复权开盘 $${Number(label.official_unadjusted_open).toFixed(2)}，收盘 $${Number(label.official_unadjusted_close).toFixed(2)}；实际${dir(label.actual_direction)}。${audit.published?`该票一股方向回放 ${money(pnl)}。`:'未发布，不计入方向回放。'} ${checked}`:(label.corrections||[]).length?`价格修订，等待重新跨交易日复核。${eligible}；${checked}`:label.official_unadjusted_close!=null?`暂定结果，等待跨交易日复核。${eligible}；${checked}`:`等待收盘或正在获取缺失价格。${eligible}；${checked}`;q('#candidate-analysis').innerHTML=`<div class="card"><div class="section-head"><div><p class="eyebrow">${esc(screeningReason(candidate))}</p><h2>${esc(symbol)} · ${audit.published?`发布${dir(direction)}`:'未入选'}</h2></div><span class="status ${audit.published?'ok':''}">${esc((audit.rejection_reasons||[]).join('；')||'通过程序门禁')}</span></div><div class="domains">${reports.map(r=>`<article class="domain"><h4>${esc(r.domain)} · ${dir(r.verdict)}</h4><p><b>支持理由：</b><span translate="no">${esc(r.thesis)}</span></p><p class="counter"><b>反方证据：</b><span translate="no">${esc(r.antithesis)}</span></p><p><b>信息缺口：</b><span translate="${r.unknowns?.length?'no':'yes'}">${esc((r.unknowns||[]).join('；')||'无')}</span></p><p><b>失效条件：</b><span translate="${r.invalidation?.length?'no':'yes'}">${esc((r.invalidation||[]).join('；')||'未列明')}</span></p></article>`).join('')}</div><div class="adversary"><b>反方审查：</b><span translate="no">${esc(v.adversary_by_symbol?.[symbol]?.strongest_countercase||'—')}</span></div><div class="adversary"><b>决策规则：</b><span translate="no">${esc(audit.decision_reason||(audit.rejection_reasons||[]).join('；')||'通过')}</span></div><div class="aftermarket"><b>盘后成绩（盘前分析当时不可见）</b><p>${esc(after)}</p></div><details><summary>技术核验：来源、哈希与模型记录</summary>${used.map(id=>{const e=catalog[id]||{};return `<p><b>${esc(id)}</b> · ${esc(e.provider||'未知来源')}<br><small><span translate="no">${esc(e.source_uri||'')}</span><br>采集 ${esc(e.captured_at||'—')} · ${esc((e.raw_sha256||'').slice(0,12))}</small></p>`}).join('')||'<p>该候选没有引用合格证据。</p>'}</details></div>`;qa('#batch-detail .candidate-button').forEach(button=>{button.classList.toggle('active',button.dataset.symbol===symbol);button.onclick=()=>window.showCandidate(batchId,key,button.dataset.symbol)})}

const renderBatchWithDefaultCandidate=renderBatch;
renderBatch=function(batch,key,symbol){renderBatchWithDefaultCandidate(batch,key);if(symbol)window.showCandidate(batch.batch_id,key,symbol)};

function renderSettings(){const s=state.data.settings,g=s.github||{},d=s.data_profile||{},profiles=s.model_profiles||[],mac=state.data.operator_mode.platform_supported,ready=s.research_readiness||{};q('#settings').innerHTML=`<div class="grid-2"><div class="card"><h3>团队 GitHub</h3><p>${s.github_login?`已登录：${esc(s.github_login)} · ${s.github_upload_allowed?'可上传':'只读'}`:'尚未登录'}</p><p>${esc(g.owner)}/${esc(g.repository)}</p><button class="primary" id="github-login">${s.github_login?'重新登录 GitHub':'登录 GitHub'}</button></div><div class="card"><h3>分析模型</h3>${profiles.map(p=>`<p><b>${esc(p.profile_id)}</b> · ${esc(p.protocol)} · ${esc(p.model)} · ${s.model_secret_saved?.[p.profile_id]?'已连接':'需要重新连接'}</p>`).join('')||'<p>尚未添加模型。</p>'}<button class="secondary" id="open-setup">添加或更换模型</button></div></div><div class="card"><h3>研究数据</h3><form id="data-form" class="form-grid compact-form"><label class="wide">SEC团队身份<input name="sec_identity" value="${esc(s.sec_identity||'')}" required></label><label>行情<select name="market_provider"><option value="yfinance" ${d.market_provider==='yfinance'?'selected':''}>yfinance</option><option value="openbb-rest" ${d.market_provider==='openbb-rest'?'selected':''}>OpenBB REST</option></select></label><label>资料<select name="metadata_provider"><option value="financedatabase" ${d.metadata_provider==='financedatabase'?'selected':''}>FinanceDatabase</option><option value="openbb-rest" ${d.metadata_provider==='openbb-rest'?'selected':''}>OpenBB REST</option></select></label><label>公告<select name="event_provider"><option value="sec-edgar" ${d.event_provider==='sec-edgar'?'selected':''}>SEC EDGAR</option><option value="openbb-rest" ${d.event_provider==='openbb-rest'?'selected':''}>OpenBB REST</option></select></label><label class="wide">OpenBB地址（选用时填写）<input name="openbb_base_url" value="${esc(d.openbb_base_url||'')}" placeholder="https://your-openbb-server"></label><label class="wide">OpenBB API密钥（可选）<input type="password" name="openbb_api_key" autocomplete="new-password" placeholder="${s.openbb_secret_saved?'已安全保存；留空不修改':'仅保存在系统凭据库'}"></label><button class="secondary wide" type="submit">保存数据配置</button></form><p class="inline-status">环境检查：${ready.status==='ready'?`${esc(ready.universe_members)}只PIT股票 · 本地目录可写`:'需要重新检查'}</p><button class="secondary" id="check-research-settings">检查数据与本地空间</button>${mac?'<button class="secondary" id="check-operator">检查独立Mac操作员模式</button>':''}</div>`;q('#github-login').onclick=startGithubLogin;q('#open-setup').onclick=()=>q('#setup').classList.remove('hidden');q('#data-form').onsubmit=saveDataSettings;q('#check-research-settings').onclick=checkResearchEnvironment;if(q('#check-operator'))q('#check-operator').onclick=checkOperator}
async function checkOperator(){try{const v=await api('check_operator_mode');state.data.operator_mode=v;q('#operator-nav').classList.toggle('hidden',!v.safety_ready);notice(v.safety_ready?'Mac操作员安全检查通过':'Mac操作员尚未通过独立安全检查',!v.safety_ready)}catch(e){notice(e.message,true)}}
function renderOperator(){q('#operator').innerHTML=`<div class="hero operator"><div><p class="eyebrow">MAC ONLY · SEPARATE IDENTITY</p><h2>富途操作员模式与研究工作台隔离</h2><p>这里沿用原正式预测冻结、订单幂等和模拟账户隔离。研究批次不能自动进入交易。</p></div></div><div class="card"><h3>为什么分开</h3><p>Windows与普通Mac永远只做研究；只有本机Mac完成OpenD和模拟账户检查后，才可启动旧操作员服务。</p><button class="secondary" id="operator-run">开始 / 恢复Mac模拟值守</button></div>`;q('#operator-run').onclick=async()=>{try{await api('run_today');notice('Mac操作员任务已启动或恢复')}catch(e){notice(e.message,true)}}}

function renderGithubSetup(){const s=state.data.settings,g=s.github||{};q('#github-setup').innerHTML=`<p>${s.github_login?`已登录 ${esc(s.github_login)}`:`团队仓库：${esc(g.owner)}/${esc(g.repository)}`}</p><button class="primary" id="setup-github-login">${s.github_login?'重新登录 GitHub':'登录 GitHub'}</button><p class="inline-status" id="github-status"></p>`;q('#setup-github-login').onclick=startGithubLogin}
async function startGithubLogin(){try{const d=await api('begin_github_login');state.githubDevice=d;q('#github-status')&&(q('#github-status').textContent=`代码 ${d.user_code}，请在浏览器确认。`);await api('open_external_url',d.verification_uri);pollGithub()}catch(e){notice(e.message,true)}}
async function pollGithub(){if(!state.githubDevice)return;try{const r=await api('complete_github_login',state.githubDevice.device_code);if(r.status==='authorized'){state.githubDevice=null;notice(`GitHub已登录：${r.user.login}`);await load();return}if(['authorization_'+'pen'+'ding','slow_down'].includes(r.status)){setTimeout(pollGithub,(r.interval||state.githubDevice.interval||5)*1000);return}notice(`GitHub登录未完成：${r.status}`,true)}catch(e){notice(e.message,true)}}
async function checkResearchEnvironment(){const target=q('#environment-status');try{target&&(target.textContent='正在检查股票池和本地研究目录…');const saved=await api('check_research_environment');await load(false);const ready=saved.research_readiness;target&&(target.textContent=`检查通过：${ready.universe_members}只PIT股票，本地目录可写。`);if(saved.setup_complete){q('#setup').classList.add('hidden');notice('环境检查通过')}else{q('#setup').classList.remove('hidden');target&&(target.textContent+=' 还需完成GitHub登录和模型配置。')}}catch(err){target&&(target.textContent=err.message);notice(err.message,true)}}
async function saveDataSettings(e){e.preventDefault();const x=Object.fromEntries(new FormData(e.target).entries());try{await api('save_lab_setup',{sec_identity:x.sec_identity,openbb_api_key:x.openbb_api_key,data_profile:{market_provider:x.market_provider,metadata_provider:x.metadata_provider,event_provider:x.event_provider,openbb_base_url:x.openbb_base_url.trim()}});e.target.elements.openbb_api_key.value='';await api('check_research_environment');notice('数据配置和本地空间检查通过；密钥输入已清空');await load(false)}catch(err){notice(err.message,true)}}
function applyProtocolPreset(){const form=q('#model-form'),protocol=form.elements.protocol.value,relay=q('#relay-url-field'),context=q('#relay-context-field');relay.classList.toggle('hidden',protocol!=='openai-chat-completions');context.classList.toggle('hidden',protocol!=='openai-chat-completions');form.elements.relay_base_url.required=protocol==='openai-chat-completions';if(protocol==='anthropic-messages'){form.elements.base_url.value='https://api.anthropic.com';form.elements.auth_style.value='x-api-key';form.elements.output_mode.value='strict';form.elements.model.placeholder='例如 claude-sonnet-4-5'}else if(protocol==='openai-responses'){form.elements.base_url.value='https://api.openai.com/v1';form.elements.auth_style.value='bearer';form.elements.output_mode.value='strict';form.elements.model.placeholder='例如 gpt-5-mini'}else{form.elements.base_url.value=form.elements.relay_base_url.value.trim();form.elements.auth_style.value='bearer';form.elements.output_mode.value='local_validated';form.elements.model.placeholder='填写中转服务提供的模型名'}}
function bindSetup() {
  renderGithubSetup();bindModelConnections();
  renderDataConnections();
  const language=q('#interface-language');
  if(language){
    language.value=window.SHAQI18n?.language||'zh-CN';
    language.onchange=async()=>{
      const previous=window.SHAQI18n.language,focused=document.activeElement===language;language.disabled=true;
      try{
        const saved=await api('save_interface_language',language.value);
        state.data.settings.ui_language=saved.ui_language;
        window.SHAQI18n.setLanguage(saved.ui_language);
      }catch(error){language.value=previous;notice(error.message,true);}
      finally{language.disabled=false;if(focused&&document.activeElement===document.body)language.focus({preventScroll:true});}
    };
  }
  const researchForm=q('#research-form');
  researchForm.elements.sec_identity.value=state.data.settings.sec_identity||'';
  researchForm.onsubmit=async event=>{
    event.preventDefault();
    try {
      await api('save_lab_setup',{sec_identity:new FormData(event.target).get('sec_identity')});
      await load(false);q('#setup').classList.remove('hidden');
      q('#research-status').textContent='身份已保存。请完成环境检查。';
    } catch(error) {q('#research-status').textContent=error.message;}
  };
  q('#check-research-environment').onclick=checkResearchEnvironment;
  applyProtocolPreset();
}
function showPage(page){state.page=page;qa('.page,.nav').forEach(e=>e.classList.remove('active'));q('#'+page).classList.add('active');q(`.nav[data-page="${page}"]`).classList.add('active');q('#page-title').textContent={run:'运行分析',editor:'编辑方法',upload:'上传方法版本',updates:'检查团队更新',history:'历史与比较',data:'数据状态',settings:'系统设置',operator:'Mac 操作员'}[page];renderPage()}
function renderDataConnections(){
  const s=state.data.settings,d=s.data_profile||{},host=q('#data-connections');
  if(!host||q('#supplemental-data-form'))return;
  const active=d.alpaca_premarket_enabled||d.alpaca_orderflow_enabled;
  const tested=!!s.alpaca_connection?.checked_at;
  const connectionError=s.alpaca_connection?.access_error||(active&&!s.alpaca_credentials_saved);
  const section=document.createElement('div');section.className='data-connection-list';
  section.innerHTML=`<section class="data-connection-row"><div><strong>期权持仓资料 · OCC</strong><p>查看各合约的持仓量。免费，无需注册。</p></div><span>${d.occ_open_interest_enabled?'已启用':'未启用'}</span><button type="button" class="secondary" id="toggle-occ">${d.occ_open_interest_enabled?'停用':'启用'}</button></section>
    <section class="data-connection-row"><div><strong>盘前成交量与买卖报价 · Alpaca</strong><p>补充延迟成交量；IEX 报价不足时自动使用延迟全市场报价。当天覆盖以运行结果为准。</p></div><span id="alpaca-connection-badge">${connectionError?'需要重新连接':active?(tested?'已连接':'已保存，待测试'):'未连接'}</span><button type="button" class="secondary" id="show-alpaca">${s.alpaca_credentials_saved?'检查／修改连接':'连接 Alpaca'}</button></section>
    <form id="supplemental-data-form" class="form-grid compact-form hidden">
    <div class="wide"><p>1. 在 Alpaca 免费注册，进入控制台生成 API 密钥。</p><button type="button" class="text-button" id="open-alpaca">打开 Alpaca 控制台</button><p>2. 将控制台的两项密钥填到下面，然后测试连接。</p></div>
    <label>Key ID<input name="alpaca_key_id" type="password" autocomplete="new-password" placeholder="${s.alpaca_credentials_saved?'已保存；两项均留空可重新测试':'粘贴 Key ID'}"></label>
    <label>Secret Key<input name="alpaca_secret_key" type="password" autocomplete="new-password" placeholder="${s.alpaca_credentials_saved?'更换密钥时，两项都要填写':'粘贴 Secret Key'}"></label>
    <p class="wide">保存一次，以后自动使用，不再弹系统密码框。仅存本机，用于读取行情，不下单。</p>
    <div class="wide data-connection-actions"><button type="submit" class="primary">测试并连接</button>${active?'<button type="button" class="secondary" id="disable-alpaca">停用 Alpaca 数据</button>':''}</div></form>
    <section class="data-connection-row"><div><strong>历史期权报价 · Market Data</strong><p>免费历史买卖报价，盘前通常为前两个交易日；不替代实时报价或主动开仓方向。</p></div><span>${d.marketdata_options_enabled&&s.marketdata_token_saved?'已连接':'未连接'}</span><button type="button" class="secondary" id="show-marketdata">${s.marketdata_token_saved?'检查／修改连接':'连接 Market Data'}</button></section>
    <form id="marketdata-form" class="form-grid compact-form hidden"><div class="wide"><p>注册 Free Forever 免费账户。Token 只保存在本机，不上传团队仓库。</p><button type="button" class="text-button" id="open-marketdata">打开免费账户页面</button></div><label class="wide">Token<input type="password" name="marketdata_token" autocomplete="new-password" placeholder="${s.marketdata_token_saved?'已保存；留空可重新测试':'粘贴 Token'}"></label><div class="wide data-connection-actions"><button type="submit" class="primary">测试并连接</button>${d.marketdata_options_enabled?'<button type="button" class="secondary" id="disable-marketdata">停用历史期权报价</button>':''}</div></form>
    <p class="inline-status" role="status" id="supplemental-data-status"></p>`;
  host.append(section);
  q('#show-alpaca').onclick=()=>q('#supplemental-data-form').classList.toggle('hidden');
  q('#open-alpaca').onclick=async()=>{try{await api('open_external_url','https://app.alpaca.markets')}catch(error){q('#supplemental-data-status').textContent=error.message}};
  const refresh=async message=>{await api('check_research_environment');await load(false);host.replaceChildren();renderDataConnections();q('#supplemental-data-status').textContent=message};
  q('#show-marketdata').onclick=()=>q('#marketdata-form').classList.toggle('hidden');
  q('#open-marketdata').onclick=async()=>{try{await api('open_external_url','https://www.marketdata.app/pricing/')}catch(error){q('#supplemental-data-status').textContent=error.message}};
  q('#marketdata-form').onsubmit=async event=>{
    event.preventDefault();const form=event.target,button=form.querySelector('[type="submit"]');button.disabled=true;
    q('#supplemental-data-status').textContent='正在验证历史期权报价…';
    try{await api('save_lab_setup',{data_connection_action:'connect_marketdata',marketdata_token:new FormData(form).get('marketdata_token')});form.elements.marketdata_token.value='';await refresh('历史期权报价已连接。运行时保留实际报价日期。')}
    catch(error){q('#supplemental-data-status').textContent=error.message}
    finally{button.disabled=false}
  };
  if(q('#disable-marketdata'))q('#disable-marketdata').onclick=async event=>{
    event.target.disabled=true;try{await api('save_lab_setup',{data_connection_action:'disable_marketdata'});await refresh('历史期权报价已停用。')}
    catch(error){q('#supplemental-data-status').textContent=error.message;event.target.disabled=false}
  };
  q('#toggle-occ').onclick=async event=>{
    event.target.disabled=true;
    try{await api('save_lab_setup',{data_profile:{occ_open_interest_enabled:!d.occ_open_interest_enabled}});await refresh(d.occ_open_interest_enabled?'OCC 已停用。':'OCC 已启用，无需填写密钥。')}
    catch(error){q('#supplemental-data-status').textContent=error.message;event.target.disabled=false}
  };
  if(q('#disable-alpaca'))q('#disable-alpaca').onclick=async event=>{
    event.target.disabled=true;
    try{await api('save_lab_setup',{data_connection_action:'disable_alpaca'});await refresh('Alpaca 数据已停用，已保存密钥保留。')}
    catch(error){q('#supplemental-data-status').textContent=error.message;event.target.disabled=false}
  };
  q('#supplemental-data-form').onsubmit=async event=>{
    event.preventDefault();const form=event.target,button=form.querySelector('[type="submit"]');button.disabled=true;
    q('#supplemental-data-status').textContent='正在测试成交量和买卖盘连接…';
    const value=new FormData(form);
    try{
      const saved=await api('save_lab_setup',{data_connection_action:'connect_alpaca',alpaca_key_id:value.get('alpaca_key_id'),alpaca_secret_key:value.get('alpaca_secret_key')});
      form.elements.alpaca_key_id.value='';form.elements.alpaca_secret_key.value='';
      const feeds=saved.alpaca_connection?.feeds||{};
      await refresh(dataConnectionSummary(feeds));
    }catch(error){q('#supplemental-data-status').textContent=error.message;
      q('#alpaca-connection-badge').textContent='连接测试失败';
    }finally{button.disabled=false;}
  };
}
function dataConnectionSummary(feeds={}){
  const labels={sip:'盘前成交量',iex:'IEX 报价',sip_quotes:'延迟 SIP 报价'};
  return Object.entries(feeds).map(([key,row])=>`${labels[key]||'补充数据'}：${row.message||(row.status==='available'?'已连接':'未连接')}`).join('；');
}
function renderPage(){({run:renderRun,editor:renderEditor,upload:renderUpload,updates:renderUpdates,history:renderHistory,data:renderData,settings:renderSettings,operator:renderOperator}[state.page]||renderRun)();if(state.page==='settings')renderDataConnections()}
function render(pageChanged=true,settingsChanged=true){const settings=state.data.settings,needsSetup=Array.isArray(settings.setup_required_fields)?settings.setup_required_fields.length>0:!settings.setup_complete;q('#operator-nav').classList.toggle('hidden',!state.data.operator_mode.safety_ready);q('#service-text').textContent=settings.setup_complete?'本地服务已连接':needsSetup?'请完成连接设置':'连接已保存 · 数据配置待检查';q('#service-dot').className='dot '+(settings.setup_complete?'ok':'');const status=state.data.result_refresh||{};q('#refresh-status').textContent=refreshStatusText(status);q('#refresh-button').disabled=['running','already_running'].includes(status.status);renderRefreshControls(status);if(pageChanged)renderPage();if(settingsChanged)bindSetup();if(needsSetup)q('#setup').classList.remove('hidden')}
async function load(showError=true){
  if(load.pending){load.again=true;return load.pending;}
  load.pending=loadState(showError).finally(()=>{
    load.pending=null;
    if(load.again){load.again=false;void load(false);}
  });
  return load.pending;
}
async function loadState(showError=true,method='get_lab_state'){
  const request=(load.request||0)+1;load.request=request;
  const activityRevision=state.activityRevision;
  const replay=q('#replay-modal')?.open?state.replay:null,replayGeneration=state.replayGeneration||0;
  try{
    const value=await api(method);if(load.request!==request)return;
    // Lightweight progress can advance while the history files are verified.
    // Keep that live state without discarding the completed history response.
    if(state.activityRevision!==activityRevision&&state.data){
      value.jobs=state.data.jobs;value.result_refresh=state.data.result_refresh;
      value.formal_operator=state.data.formal_operator;
      value.clock={...value.clock,...state.data.clock};
    }
    // Read user-owned view state after the asynchronous response, not before it.
    const pageScroll=window.scrollY||0,restore=preserveReadingView(q('#'+state.page));
    const restoreSetup=preserveReadingView(q('#setup'));
    const pageChanged=pageSnapshot(state.data,state.page)!==pageSnapshot(value,state.page);
    const settingsChanged=JSON.stringify(state.data?.settings)!==JSON.stringify(value.settings);
    state.data=value;window.SHAQI18n?.initialize(value.settings?.ui_language);
    render(pageChanged,settingsChanged);restore();restoreSetup();
    if(!value.dashboard?.loading&&typeof SHAQReplayCache!=='undefined')void SHAQReplayCache.warm(value.dashboard);
    if(typeof refreshRunProgress==='function')refreshRunProgress();
    window.scrollTo?.(0,pageScroll);
    if(replay&&state.replay===replay&&state.replayGeneration===replayGeneration&&q('#replay-modal')?.open){
      await loadBatch(replay.batchId,replay.key,replay.symbol,true);
    }
    return true;
  }catch(e){
    if(load.request===request){
      if(state.data?.dashboard?.loading){
        state.data.dashboard={...state.data.dashboard,loading:false,load_error:true};
        if(state.page==='history')renderPage();
      }
      if(showError)notice(e.message,true);
    }
    return false;
  }
}
function pageSnapshot(data,page){
  if(!data)return '';
  if(page==='history'){
    const {generated_at_et,...dashboard}=data.dashboard||{};
    return JSON.stringify([dashboard,data.versions]);
  }
  if(page==='run'){
    const {et,local,...clock}=data.clock||{};
    return JSON.stringify([data.settings,data.versions,data.formal_operator,clock]);
  }
  return JSON.stringify([data.settings,data.versions,data.drafts,data.data_status]);
}
function renderRefreshControls(status){
  const bar=q('#refresh-progress');
  if(bar){bar.hidden=!['running','already_running'].includes(status.status);bar.max=status.total_stages||3;bar.value=(status.completed_stages||[]).length;}
  const detail=q('#refresh-diagnostic');
  if(detail?.classList){
    const failed=Number(status.failure_count)>0||['failed','partial_failure','interrupted'].includes(status.status);
    detail.classList.toggle('hidden',!failed);
    const diagnostic={scope:'result_refresh',status:status.status,operation_id:status.operation_id,
      occurred_at:status.completed_at||status.attempted_at,next_retry_at:status.next_retry_at,
      impact:'仅影响价格与账户更新，不改变研究结论',error_type:status.error_type,error:status.error,
      failures:[...(status.result?.failures||[]),...(status.result?.minute_settlement?.failures||[]),...(status.result?.stage_failures||[])]};
    q('#refresh-diagnostic-text').textContent=JSON.stringify(diagnostic,null,2);
    q('#copy-refresh-diagnostic').onclick=async()=>{
      const text=q('#refresh-diagnostic-text').textContent;
      try{
        if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(text);
        else{const field=document.createElement('textarea');field.value=text;detail.append(field);field.select();
          const copied=document.execCommand('copy');field.remove();if(!copied)throw new Error('请展开技术详情后选中文字复制。');}
        notice('诊断信息已复制');
      }catch(error){notice(error.message,true)}
    };
  }
  if(typeof document!=='undefined')document.querySelectorAll('[data-retry-minute-date]').forEach(control=>{
    control.disabled=['running','already_running'].includes(status.status);
    control.textContent=control.disabled?'正在更新行情…':'补取缺失行情';
  });
  let button=q('#retry-failed-results');
  if(!button){button=document.createElement('button');button.id='retry-failed-results';button.className='secondary';button.textContent='重试失败项';q('#refresh-button').insertAdjacentElement('afterend',button);}
  button.hidden=!(Number(status.failure_count)>0||['failed','partial_failure'].includes(status.status));
  button.disabled=['running','already_running'].includes(status.status);
  button.onclick=async()=>{button.disabled=true;try{await api('retry_failed_results');await load(false)}catch(error){notice(error.message,true)}finally{button.disabled=['running','already_running'].includes(state.data?.result_refresh?.status)}};
}
function preserveReadingView(root){
  if(!root)return ()=>{};
  // Semantic identities survive inserted progress rows and refreshed reports.
  const identity=element=>{
    if(element.id)return '#'+element.id;
    const parts=[];
    for(let node=element;node&&node!==root;node=node.parentElement){
      const data=node.dataset||{};
      const key=data.viewKey||data.progressJob||data.researchSection||data.batch||data.accountBatch||(data.version?`${data.author||'team'}/${data.version}`:null);
      if(node.id)parts.push('#'+node.id);
      else if(key)parts.push(node.tagName+':'+key);
      else if(node.tagName==='DETAILS'){
        const summary=node.querySelector?.(':scope > summary');
        const text=(typeof window!=='undefined'&&window.SHAQI18n?.sourceText(summary))||summary?.textContent||'';
        parts.push('details:'+text.trim());
      }
      else if(node.name)parts.push(node.tagName+':'+node.name);
    }
    return parts.join('/');
  };
  const elements=()=>[...(root.querySelectorAll?.('details,input,select,textarea,[data-view-scroll],.account-scroll,pre')||[])]
    .filter(element=>element.id!=='interface-language');
  const active=typeof document!=='undefined'?document.activeElement:null;
  const saved=new Map(elements().map(element=>[identity(element),{
    open:element.tagName==='DETAILS'?element.open:undefined,
    value:['INPUT','SELECT','TEXTAREA'].includes(element.tagName)?element.value:undefined,
    checked:['checkbox','radio'].includes(element.type)?element.checked:undefined,
    top:element.scrollTop,left:element.scrollLeft,focused:element===active,
    start:element.selectionStart,end:element.selectionEnd,
  }]));
  const top=root.scrollTop,left=root.scrollLeft;
  return ()=>{
    for(const element of elements()){
      const value=saved.get(identity(element));if(!value)continue;
      if(value.open!==undefined)element.open=value.open;
      if(value.value!==undefined){
        if(element.tagName!=='SELECT'||[...(element.options||[])].some(option=>option.value===value.value))element.value=value.value;
      }
      if(value.checked!==undefined)element.checked=value.checked;
      if(value.focused){element.focus?.({preventScroll:true});if(value.start!=null)element.setSelectionRange?.(value.start,value.end);}
      element.scrollTop=value.top;element.scrollLeft=value.left;
    }
    root.scrollTop=top;root.scrollLeft=left;
  };
}
function applyDesktopActivity(value){
    if(!state.data)return;
    if(!value.changed||value.revision===state.activityRevision){
      if(typeof SHAQProgress!=='undefined')SHAQProgress.updateClocks(state.data.jobs||[],value.observed_at);
      return;
    }
    const previous=state.data.jobs||[], oldRefresh=state.data.result_refresh;
    const pageScroll=window.scrollY||0,restore=preserveReadingView(q('#'+state.page));
    state.activityRevision=value.revision;
    state.data.jobs=value.jobs;state.data.result_refresh=value.result_refresh;
    if(value.formal_operator)state.data.formal_operator=value.formal_operator;
    state.data.clock={...state.data.clock,...value.clock,et:value.observed_at};
    if(typeof updateRunClockStatus==='function')updateRunClockStatus();
    render(false,false);
    if(typeof refreshRunProgress==='function')refreshRunProgress();
    if(typeof refreshFormalProgress==='function')refreshFormalProgress();
    restore();window.scrollTo?.(0,pageScroll);
    // Show live work before the slower immutable-history verification.
    const terminal=job=>!['queued','running'].includes(job.status);
    const finished=value.jobs.some(job=>terminal(job)&&!previous.some(old=>old.job_id===job.job_id&&old.status===job.status));
    if(finished||(['complete','partial_failure','failed'].includes(value.result_refresh.status)&&
       JSON.stringify(oldRefresh)!==JSON.stringify(value.result_refresh)))void load(false);
}
async function pollDesktopActivity(){
  if(!state.data||pollDesktopActivity.busy)return;
  pollDesktopActivity.busy=true;
  const revision=state.activityRevision||'';
  try{
    const value=await api('get_lab_activity',revision);
    if((state.activityRevision||'')===revision)applyDesktopActivity(value);
  }catch(error){
    // A reconnect read keeps the current report visible on temporary failure.
    const target=q('#activity-status');if(target)target.textContent='进度同步暂未完成，稍后自动重试。';
  }finally{pollDesktopActivity.busy=false}
}
function tickLocalClock(now=new Date()){
  const element=q('#local-clock');
  if(element)element.textContent='本地 '+now.toLocaleTimeString('zh-CN',{hour12:false});
  if(typeof state!=='undefined'&&state.data&&typeof SHAQProgress!=='undefined')SHAQProgress.updateClocks(state.data.jobs||[],now.toISOString());
}
async function checkResultRefreshDue(){
  // Due checks also verify history. Do not queue another full scan while
  // loading the page or while the previous automatic check is still running.
  if(!state.data||state.data.dashboard?.loading||load.pending||checkResultRefreshDue.pending)return;
  checkResultRefreshDue.pending=true;
  try{await api('check_result_refresh_due')}catch(error){}
  finally{checkResultRefreshDue.pending=false}
}
async function startDesktop(){
  if(await loadState(true,'get_lab_bootstrap_state')){
    if(typeof bindModelCatalogSync==='function')bindModelCatalogSync();
    await api('confirm_desktop_ready');
    void load(false).then(ready=>{if(ready)void checkResultRefreshDue();});
  }
}
qa('.nav').forEach(b=>b.onclick=()=>showPage(b.dataset.page));q('#refresh-button').onclick=async()=>{try{const value=await api('refresh_prices_and_results');state.data.result_refresh=value;render(false,false);await load(false)}catch(e){notice(e.message,true)}};window.addEventListener('pywebviewready',()=>startDesktop().catch(e=>notice(e.message,true)));setInterval(()=>void checkResultRefreshDue(),60*1000);
window.addEventListener('shaq:activity',event=>applyDesktopActivity(event.detail));
window.addEventListener('shaq:activity-status',event=>{const target=q('#activity-status');if(target)target.textContent=event.detail.connected?'':'进度连接恢复中，分析继续运行。';});
setInterval(()=>tickLocalClock(),1000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){tickLocalClock();void pollDesktopActivity();}});
