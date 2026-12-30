'use strict';
// 卡片只取自工作台保存的结构化方案，模型回复中的文本、HTML 和链接不能创建确认操作。
let setupReview=null,setupBusy=false,setupMutation=0;
const setupRenderers=new Map();
const setupCard=document.createElement('section');
setupCard.id='setup-review';
setupCard.setAttribute('aria-label','会话配置方案');
const setupLabels={complete_agent_task:'确认事项完成并释放会话',send_inbox_message:'发送站内信',ext_local_group_notice:'钉钉群通知',ext_local_self_notice:'钉钉本人通知',
  self_notice:'钉钉本人通知',group_notice:'钉钉群通知',get_event_definition:'查询事件规则',
  ...caseTools};
function setupSource(source){
  if(!source)return '已接入来源';
  const cfg=source.config;
  if(source.kind==='timer')return schedules.summary(cfg);
  if(source.kind==='manual')return '手动发起「'+source.name+'」';
  if(source.kind==='gitlab')return source.name+' · '+source.project;
  if(source.kind==='dingtalk')return source.name+' · '+source.conversations.map(c=>c.name||c.id).join('、');
  return source.name;
}
function setupConditions(match){
  const desc=eventType(match.type);
  return asGroups(match).map(group=>{
    const rows=group.rows.map(({path,value})=>{
      const label=desc?.fields.find(f=>f.path===path)?.name||path;
      const condition=value?.op==='between'?value.min+' 至 '+value.max:
        value?.op==='regex'?'匹配 '+value.pattern:
        Array.isArray(value?.keywords)?(value.op==='contains_all'?'包含全部 ':'包含任一 ')+value.keywords.join('、'):
        '等于 '+JSON.stringify(value);
      return label+' '+condition;
    });
    return rows.length===1?rows[0]:'（'+rows.join(group.mode==='all'?' 且 ':' 或 ')+'）';
  }).join(' 且 ');
}
function setupEntry(s,review){
  const source=review.sources.find(o=>o.id===s.match.sourceId);
  const tools=(s.tools||[]).map(name=>setupLabels[name]||name).join('、');
  const delivery=policies[s.delivery||'ask'];
  const trigger=[setupSource(source)];
  if(!['manual','timer'].includes(source?.kind))trigger.push(eventType(s.match.type)?.name||s.match.type);
  const conditions=setupConditions(s.match);
  const inbox=s.tools?.includes('send_inbox_message')
    ?(s.autoTools?.includes('send_inbox_message')?'本订阅可自动写入，无需逐次确认':(nativeProvider(conversation.automationProvider)?'写入时沿用会话审批设置':'每次写入先征得你的同意')):'';
  const grant=s.caseBinding?caseAuthorizations(s):inbox&&review.additions.includes('send_inbox_message')?'启用站内信工具，'+inbox:inbox;
  const canAdjust=inbox&&s.delivery==='internal'&&!review.blockers.length;
  const adjust=canAdjust?(s.autoTools?.includes('send_inbox_message')?
    cmd(nativeProvider(conversation.automationProvider)?'使用会话审批':'改为每次确认','setupAskInbox',review.id,'quiet'):
    cmd('改为自动发送','setupAutoInbox',review.id,'quiet')):'';
  const previous=review.previous?.find(p=>p.id===s.id);
  const mode=previous?(previous.enabled?'调整':'恢复'):'新增';
  return `<div class="setup-entry" data-subscription="${esc(s.id)}"><h3>${esc(s.name||s.id)} ${pill(mode)}</h3>
    <div class="setup-kv"><span>触发</span><span>${esc(trigger.join(' · '))}</span>
    ${conditions?'<span>筛选</span><span>'+esc(conditions)+'</span>':''}
    <span>交付</span><span>${esc([tools||'在会话中回复',delivery].join(' · '))}</span>
    ${grant?'<span>授权</span><span>'+esc(grant)+' '+adjust+'</span>':''}</div></div>`;
}
function setupEvidence(review){
  const specs=review.subscriptions.map(s=>`<h4>${esc(s.name||s.id)}</h4>
    ${s.rules.map(section=>`<b>${esc(section.title)}</b><ul>${section.rules.map(r=>`<li>${esc(r)}</li>`).join('')}</ul>`).join('')}
    <details><summary>事件、条件和目标</summary>${pretty({match:s.match,tools:s.tools,autoTools:s.autoTools||[],delivery:s.delivery,selfTarget:s.selfTarget,groupTarget:s.groupTarget,caseBinding:s.caseBinding})}</details>`).join('');
  const tests=review.samples.map((sample,i)=>{
    const outcome=sample.matched?'命中':'忽略';
    const why=sample.unmatchedFields.length?'不满足 '+sample.unmatchedFields.join('、'):
      !sample.matched?'其他来源或不匹配':'符合条件';
    return `<details><summary>样本 ${i+1} · ${outcome} · ${esc(why)}</summary>${pretty({event:sample.event,hits:sample.hits})}</details>`;
  }).join('');
  const times=review.sources.filter(s=>s.nextTick).map(s=>`<p>${esc(s.name)} · 试配时预计下次触发 ${esc(s.nextTick.replace('T',' '))}</p>`).join('');
  const previous=review.previous?.length?`<details><summary>变更前的配置</summary>${pretty({sources:review.previousSources,subscriptions:review.previous})}</details>`:'';
  return `<details class="setup-evidence"><summary>查看完整规则与试配样本</summary>
    ${times}${specs}${previous}${tests}<p>已验证匹配和工具配置。样本没有执行，实际任务需在触发后核对。</p></details>`;
}
function questionNeedsSync(r){
  return r?.mode==='ask'&&config.revision<r.currentRevision;
}
function processorText(){
  const key=conversation.automationProvider;
  return [team.multiple()?'负责秘书 · '+team.name():'',key?'执行助手 · '+providerLabel(key):''].filter(Boolean).join('　');
}
function setupBody(r){
  if(r.mode==='ask'){
    if(questionNeedsSync(r))return `<div class="setup-end">配置有更新，请先同步再继续。${cmd('同步配置','setupReload')}</div>`;
    if(r.state!=='ready')return '<div class="setup-end">问题已关闭，可以直接在会话里继续。</div>';
    return `<div class="question-options"><div class="setup-head">${r.multiple?'可多选':'单选'} · 也可以直接输入回答</div>
      <h3>${esc(r.question)}</h3></div>`;
  }
  const renderer=setupRenderers.get(r.schedule?'schedule':r.guide?'guide':r.workflows?.length?'workflow':r.connector);
  if(renderer&&['ready','saved'].includes(r.state))return renderer(r);
  const names=r.subscriptions?.map(s=>s.name||s.id).join('、');
  const pause=r.mode==='pause';
  if(r.state==='cancelled')return '<div class="setup-end">已放弃方案，现有配置保持不变。</div>';
  if(r.state==='saved'){
    const version=r.savedRevision;
    const text=config.revision>version?'有更新的配置，请以当前版本为准':
      status.appliedRevision===version?'事件接收已应用 v'+version:'已保存 v'+version+'，等待事件接收服务应用';
    const active=status.appliedRevision===version&&r.currentRevision===version;
    const letter=r.progress?.letter;
    const delivery=letter?(r.progress.later?'后续站内信已送达':'站内信已送达'):r.progress?.event?
      ({failed:'处理失败',uncertain:'结果待核实',stopped:'本次已停止'}[r.progress.job]||'已收到匹配事件，请核对执行记录'):'等待首次触发';
    return `<div class="setup-end"><div><strong>${esc(names)} · ${pause?'已暂停':active?'已启用':'已保存'}</strong>
      <p>${esc(text)}。${pause?'已入队的任务可能继续运行，已暂停订阅的工具授权不再生效。全局工具设置和其他订阅不变。':active&&r.progress?esc(processorText()+' · '+delivery):'实际执行和交付请在触发后查看事件记录。'}</p>
      ${letter?cmd('查看站内信','mailLink',letter):''}
      </div>${cmd('查看订阅','setupSubs')}</div>`;
  }
  if(r.state==='stale'||r.state==='recheck'){
    const reload=config.revision<r.currentRevision;
    if(r.canRefreshSources===true&&!reload)return `<div class="setup-end">
      来源或配置有变化，请重新选择范围。${cmd('重新加载来源','workflowRefresh',r.id)}</div>`;
    if(r.mode==='workflow'&&r.canRefreshSources!==true)return '<div class="setup-end">原方案已失效，请在会话中重新说明需求。</div>';
    if(r.reused&&r.savedRevision===r.currentRevision)return `<div class="setup-end">原方案已失效，已有配置保持不变。${cmd('查看订阅','setupSubs')}</div>`;
    if(r.workflows?.length&&r.savedRevision)return `<div class="setup-end">配置有更新，请核对当前订阅。${cmd('查看订阅','setupSubs')}</div>`;
    return `<div class="setup-end">原方案需要重新核对。${reload?'请先同步，再告诉秘书继续试配。':'请在这里告诉秘书继续核对并试配。'}
      ${reload?cmd('同步配置','setupReload'):''}</div>`;
  }
  const dismiss=cmd('放弃','setupCancel',r.id,'quiet');
  if(r.mode==='connect'){
    const [label,hint]={
      gitlab:['连接 GitLab','在本机填写实例、项目和令牌环境变量名。请勿在会话中发送令牌。'],
      mcp:['接入 MCP','在本机核对服务、地址环境变量和允许读取的工具。'],
      dingtalk:['接入钉钉','需要本机钉钉 CLI 和本人登录。请先添加账号，再选择要接收的聊天。'],
      tools:['检查工具授权','核实需要的工具及访问范围，仅开放必要权限。'],
      subscriptions:['核对订阅授权','请在订阅编辑器中核对真实目标和授权范围。']
    }[r.connector];
    return `<div class="setup-head">需要你完成接入</div><p>${esc(hint)}完成后回到这里说“已接入”，我会接着检查。</p><div class="line">${cmd(label,'setupConnect',r.connector,'primary')}${dismiss}</div>`;
  }
  const ok=r.samples.filter(s=>s.matched).length;
  const counts='命中 '+ok+' · 忽略 '+(r.samples.length-ok);
  const added=r.additions.filter(n=>n!=='send_inbox_message');
  const changes=added.length?`<p class="setup-add">新增工具「${esc(added.map(n=>setupLabels[n]||n).join('、'))}」</p>`:'';
  const detail=pause?`<h3>${esc(names)}</h3><p>暂停后，这些订阅将停止接收新事件，也不再提供工具授权。已入队的任务可能继续运行。全局工具设置和其他订阅不变。</p>
     <details><summary>核对订阅</summary>${pretty(r.subscriptions)}</details>`:
    r.subscriptions.map(s=>setupEntry(s,r)).join('')+changes+
    `<div class="setup-tests"><span>✓　试配通过</span>${esc(counts)}</div>${setupEvidence(r)}`;
  return `<div class="setup-head"><span>${pause?'暂停订阅':'配置方案'}</span>${pill(r.blockers.length?'待补充':'待确认')}</div>
    ${detail}
    ${!pause?'<p class="muted">'+esc(processorText())+'</p>':team.multiple()?'<p class="muted">负责秘书 · '+esc(team.name())+'</p>':''}
    ${r.external.map(text=>`<p class="setup-risk">${esc(text)}</p>`).join('')}
    ${r.blockers.map(text=>`<p class="form-error">${esc(text)}</p>`).join('')}
    <div class="setup-actions"><small>${r.blockers.length?'补齐后请重新试配':'要修改，直接在下方告诉秘书'}</small>
    ${dismiss}${r.blockers.length?'':cmd(pause?'确认暂停':r.external.length?'确认授权并启用':'保存并启用','setupApply',r.id,'primary')}</div>`;
}
function renderSetupReview(){
  const r=setupReview;
  if(!r){setupCard.remove();return}
  const job=[...secretaryMessages.values()].find(item=>item.provider===conversation.provider&&item.id===r.eventId&&item.event.type==='owner.message');
  const row=job&&document.getElementById('secretary-turn-'+job.sequence);
  if(!row){setupCard.remove();return}
  const channel=r.mode==='guided'?status.sources?.[r.subscriptions[0].match.sourceId]?.state:null;
  const signature=JSON.stringify([r.id,r.state,r.savedRevision,r.currentRevision,config.revision,r.appliedRevision,
    r.state==='saved'&&status.appliedRevision,r.access,r.progress,channel,r.schedule,
    r.stopped,r.canRefreshSources,team.multiple()&&team.name(),conversation.automationProvider]);
  if(setupCard.dataset.signature!==signature){
    setupCard.innerHTML=setupBody(r);
    if(r.mode==='ask')showQuestion(r);
    setupCard.dataset.signature=signature;
    setupCard.className=r.state==='ready'||(r.mode==='guided'||r.schedule||r.workflows?.length)&&r.state==='saved'?'setup-open':'setup-closed';
  }
  if(setupCard.parentNode!==row)row.insertBefore(setupCard,row.querySelector('.turn-info'));
}
// 改变屏幕方向或收起详情后，保持刚才看到的确认按钮在输入框上方。
function fitSetupActions(growth=0){
  const actions=setupCard.querySelector('.setup-actions');
  if(!actions||!actions.offsetHeight||setupCard.querySelector('details[open]'))return;
  const box=actions.getBoundingClientRect(),limit=$('#chat-dock').getBoundingClientRect().top;
  if(box.top<Math.min(innerHeight,limit+growth)&&box.bottom>limit)window.scrollBy(0,box.bottom-limit+12);
}
window.addEventListener('resize',()=>fitSetupActions());
setupCard.addEventListener('toggle',()=>fitSetupActions(),true);
// 连接状态和草稿提示可能稍后加载。只保护原本可见的操作，保留阅读历史时的位置。
if(typeof ResizeObserver!=='undefined'){
  const dock=$('#chat-dock');
  let height=dock.offsetHeight;
  new ResizeObserver(()=>{
    const previous=height;
    height=dock.offsetHeight;
    if(previous&&height>previous)fitSetupActions(height-previous);
  }).observe(dock,{box:'border-box'});
}
actions.setupReload=()=>$('#reload').click();
actions.setupSubs=()=>{
  const review=setupReview;
  if(!review?.subscriptions?.length)throw Error('找不到原方案，请在事件订阅中核对。');
  const refs=review.subscriptions.map(s=>({id:s.id,source:s.match.sourceId,type:s.match.type}));
  return locateSubscriptions('secretary-chat',refs,roleSession.roleId,()=>
    !$('#view-secretary-chat').hidden&&review.id===setupReview?.id&&!$('dialog[open]'));
};
actions.setupConnect=async key=>{
  if(setupReview?.state!=='ready'||key!==setupReview.connector)return;
  return openSetupConnection(key);
};
async function openSetupConnection(key,defaults={}){
  if(key==='mcp')return actions.provider('');
  if(key==='tools'||key==='subscriptions')return navigate(key);
  if(key==='dingtalk'&&!config.dingtalk.accounts.length)return document.querySelector('[data-open-accounts]').click();
  const r=setupReview?.id;
  await registryReady;
  if(r===setupReview?.id&&setupReview?.state==='ready')openSource(null,key,defaults);
}
async function decideSetup(id,action,subscriptionId,scheduleConfig,workflow){
  if(setupBusy||sendingOwner||checkingReceipt||setupReview?.id!==id)return;
  const stopping=action==='stopWorkflow';
  const recheck=action==='prepareWorkflow'&&setupReview.workflows?.some(w=>w.id===workflow?.id&&w.reusable);
  const savedAction=stopping||recheck||action==='reschedule'||action==='stopSchedule';
  const editable=recheck||(stopping?setupReview.workflows?.length&&!setupReview.stopped:setupReview.schedule?.editable);
  if(setupReview.state!=='ready'&&!(savedAction&&setupReview.state==='saved'&&editable))return;
  if(stopping&&setupReview.state!=='saved')return;
  const saving=action==='apply'||action==='stopSchedule'||stopping;
  if(saving&&ownerText.value.trim())throw Error('你还有未发送的消息，请先发送修改意见，或清空输入后再确认。');
  if(saving&&dirty.size)throw Error('请先处理页面上未保存的配置草稿，再核对方案。');
  if(action==='apply'&&setupReview.mode!=='guided'&&setupReview.external?.length&&
    !confirm('请核对以下访问与交付范围。确认保存并启用？\n\n'+setupReview.external.join('\n')))return;
  const threadId=secretaryThreadId,selection=conversation.selection;
  const active=()=>setupReview?.id===id&&threadId===secretaryThreadId&&selection===conversation.selection;
  const fields=setupCard.querySelector('fieldset.schedule-fields,fieldset.workflow-fields');
  if(fields)fields.disabled=true;
  setupMutation++;setupBusy=true;updateComposer();
  try{
    const result=await ws('setupDecision',{id,action,threadId,assistantSelection:selection,subscriptionId,config:scheduleConfig,
      workflow:workflow?.id,answers:workflow?.answers});
    if(active()){
      // 变更方案后重读后端核对的范围、应用版本和送达凭据。
      if(setupReview.schedule||setupReview.workflows?.length||result.id&&result.id!==id){
        const latest=await api('secretary/status?scope=conversation');
        if(active()&&latest.threadId===threadId&&latest.conversation?.selection===selection)
          setupReview=latest.setupReview||null;
      }
      else Object.assign(setupReview,result);
    }
    renderSetupReview();
    if(result.state==='saved'){
      const latest=await api('config');
      if(!dirty.size&&latest.revision>=config.revision){
        config=latest;secretarySettingsLoaded=toolsSettingsLoaded=false;
        if(team.multiple())await team.refresh();
        render();
      }
      await refreshStatus();
    }
  }catch(err){
    toast('请核对方案状态。'+err.message,true);
  }finally{
    if(fields)fields.disabled=false;
    setupMutation++;setupBusy=false;updateComposer();
    await refreshSecretary();
  }
}
actions.setupAskInbox=(id,b)=>decideSetup(id,'askInbox',b.closest('[data-subscription]').dataset.subscription);
actions.setupAutoInbox=(id,b)=>decideSetup(id,'autoInbox',b.closest('[data-subscription]').dataset.subscription);
actions.setupCancel=id=>decideSetup(id,'cancel');
actions.setupApply=id=>decideSetup(id,'apply');
