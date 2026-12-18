'use strict';
let agentRequestsSignature='';
let secretarySettingsLoaded=false, secretaryRequestSignature='', secretaryLoading=false;
let secretaryHistoryLoaded=false, secretaryHasOlder=false;
let secretaryScrollToLatest=true;
let secretaryThreadId=null,secretaryRebuildState='idle',secretaryRebuildTarget=null;
const secretaryMessages=new Map();
const secretaryStatusNames={pending:'待处理',running:'处理中',completed:'已完成',failed:'失败',uncertain:'结果待确认',skipped:'已跳过',stopped:'已停止'};
let secretaryToolDefinitions=null;
function conversationSteps(steps=[]){
  if(!steps.length)return '';
  const names={commandExecution:'执行命令',fileChange:'修改文件',webSearch:'搜索网页'};
  const states={inProgress:'执行中',completed:'已完成',failed:'失败',declined:'已拒绝'};
  return '<div class="chat-process">'+steps.map(step=>{
    const name=step.tool||names[step.type]||'调用工具';
    return '<details data-detail-id="'+esc(step.id)+'"><summary>'+esc(name)+' <span>'+esc(states[step.status]||step.status)+'</span></summary><pre>'+esc(JSON.stringify(step,null,2))+'</pre></details>';
  }).join('')+'</div>';
}
function agentFeedback(job,agentName,time){
  const data=job.event.data;
  const text=data.result==null?'':typeof data.result==='string'?data.result:JSON.stringify(data.result);
  const parts=renderReport(data.tool,text),body=parts.body,title=data.title||parts.title,conclusion=data.summary||parts.conclusion;
  const long=!!data.summary||text.length>320||text.split('\n').length>6;
  const preview=conclusion||parts.preview||text.trim();
  const excerpt=preview.length>260?preview.slice(0,260)+'…':preview;
  const openThread=data.threadId?'<a href="codex://threads/'+encodeURIComponent(data.threadId)+'">在 Codex 中打开 <span aria-hidden="true">↗</span></a>':'';
  const follow=job.event.type==='agent.report'&&job.status==='completed'&&config.agentTools?.some(t=>t.enabled&&t.subscriptionOnly&&t.name===data.tool)
    ?'<button type="button" data-follow-report="'+esc(job.sequence)+'">继续处理</button>':'';
  const icon='<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9zM14 3v6h6M8 13h8M8 17h5"/></svg>';
  return '<section class="chat-message outgoing agent-feedback">'+
    '<div class="report-head">'+icon+'<strong>'+(job.event.type==='agent.report'?'Agent 回报':'Agent 动态')+'</strong>'+
    '<span class="report-source">'+esc([agentName,data.project].filter(Boolean).join(' · '))+'</span><time>'+esc(time)+'</time></div>'+
    (title&&(data.title||long&&conclusion)?'<h3 class="report-title">'+esc(title)+'</h3>':'')+
    (text?'<div class="report-preview">'+(long&&conclusion?'<b>结论</b>':'')+(long?esc(excerpt):body)+'</div>':'')+
    (data.error?'<p class="form-error">'+esc(data.error)+'</p>':'')+
    (!text&&!data.error?'<div class="chat-placeholder">'+esc(data.status==='waiting'?'等待确认':'本轮执行已结束')+'</div>':'')+
    '<div class="report-footer">'+
    (long?'<details class="report-details" data-detail-id="report"><summary><span>展开完整报告</span><span>收起完整报告</span></summary><div class="report-body">'+body+'</div></details>':'')+
    (text||openThread||follow?'<div class="report-actions">'+follow+(text?'<button type="button" data-copy-report="'+esc(job.sequence)+'">复制原文</button>':'')+openThread+'</div>':'')+
    '</div></section>';
}
function conversationRecord(job){
  const event=job.event,data=event.data||{};
  const actor=data.operator||data.sender;
  const sender=actor?.name||actor?.id||'';
  const conversation=data.conversation?.name||data.conversation?.id||'';
  const source=config.sources.find(item=>item.id===event.sourceId)?.name||event.sourceId;
  const direct=event.type==='owner.message';
  const title=direct?'我':[sender,conversation||source].filter(Boolean).join(' · ');
  const text=Array.isArray(data.content)?data.content.filter(item=>item.type==='text').map(item=>item.text).join('\n'):data.text;
  const time=new Date(event.occurredAt||job.created_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
  const reaction=event.type==='dingtalk.message.reaction'?[
    ({add:'添加表情',remove:'撤销表情',delete:'撤销表情'})[data.operation]||'表情回应',
    data.reactionName||data.reactionText,'回应 '+(data.sender?.name||data.sender?.id||'原消息'),
    data.reply?('发送后 '+Math.round(data.reply.elapsedSeconds)+' 秒'):''].filter(Boolean).join(' · '):'';
  const incoming=reaction||text||[eventType(event.type)?.name||event.type,data.title||data.schedule,data.slot||data.url,data.state].filter(Boolean).join(' · ');
  const redraft=direct&&job.status==='failed'?'<button data-owner-draft="'+esc(job.sequence)+'">填回输入框</button>':'';
  const actions=['failed','uncertain'].includes(job.status)?'<div class="card-actions">'+redraft+(job.status==='failed'?'<button data-secretary-job="'+esc(job.id)+'" data-job-action="retry">重试</button>':'')+'<button data-secretary-job="'+esc(job.id)+'" data-job-action="skip">已确认，跳过</button></div>':'';
  const internal=['agent.task.updated','agent.report'].includes(event.type);
  const agentName=config.agentTools?.find(tool=>tool.name===data.tool)?.displayName||data.tool||'Agent';
  const input=direct?
    '<div class="chat-message incoming"><div class="chat-message-meta">我 · '+(data.priority?'优先 · ':'')+esc(time)+'</div><div class="chat-bubble">'+esc(data.text)+'</div></div>':
    internal?agentFeedback(job,agentName,time):
    '<div class="chat-message incoming"><div class="chat-message-meta">'+esc(title)+' · '+esc(time)+'</div><div class="chat-bubble">'+(typeof displayInput==='function'?displayInput(job,incoming):esc(incoming))+'</div><details class="chat-event" data-detail-id="event"><summary>事件详情</summary><pre>'+esc(JSON.stringify(event,null,2))+'</pre></details></div>';
  const receipts={sending:'发送中',accepted:'本轮已接收',unknown:'送达待核对',rejected:'本轮未接收'};
  const guidance=(job.guidance||[]).map(g=>'<div class="chat-message incoming guidance">'+
    '<div class="chat-message-meta">我 · 补充当前任务 · '+esc(receipts[g.state]||g.state)+' · '+esc(formatTime(g.createdAt))+'</div>'+
    '<div class="chat-bubble">'+esc(g.text)+'</div></div>').join('');
  const contents=input+guidance+
    '<div class="chat-message outgoing"><div class="chat-message-meta">'+(internal?'秘书处理':'秘书')+' <span class="badge">'+esc(secretaryStatusNames[job.status]||job.status)+'</span></div>'+
    conversationTimeline(job)+
    (job.error?'<p class="form-error">'+esc(job.error)+'</p>':'')+actions+
    (direct?'':'<button class="quiet execution-config-link" data-runtime data-job-id="'+esc(job.id)+'">本次执行配置</button>')+'</div>';
  return contents;
}
function conversationTimeline(job){
  if(job.timeline?.length){
    const entries=job.timeline.map(item=>item.type==='agentMessage'
      ?(item.text?'<div class="chat-answer">'+(typeof markdown==='function'?markdown(item.text):esc(item.text))+'</div>':'')
      :conversationSteps([item]));
    const last=job.timeline.at(-1);
    if((typeof markdown==='function'||job.event.type==='agent.report')&&job.status==='completed'&&entries.length>1&&last.type==='agentMessage'&&last.text){
      const failed=job.timeline.filter(item=>['failed','declined'].includes(item.status));
      const warning=failed.some(item=>isDelivery(item.tool))?'钉钉回复有失败记录':failed.length?'有 '+failed.length+' 项操作失败或被拒绝':'';
      return '<details class="report-process" data-detail-id="report-process"><summary>处理过程'+
        (warning?' <span class="badge error">'+warning+'</span>':'')+'</summary>'+entries.slice(0,-1).join('')+'</details>'+entries.at(-1);
    }
    return entries.join('');
  }
  // 未能恢复的旧记录没有交错顺序，集中保留在折叠区，不伪造时间线。
  return (job.answer?'<div class="chat-answer">'+(typeof markdown==='function'?markdown(job.answer):esc(job.answer))+'</div>':'<div class="chat-placeholder">'+esc(({pending:'等待处理…',running:'正在思考…',skipped:'已跳过',stopped:'已停止'})[job.status]||'暂未收到回复')+'</div>')+
    (job.steps?.length?'<details data-detail-id="legacy-process"><summary>历史执行记录</summary>'+conversationSteps(job.steps)+'</details>':'');
}
function renderConversation(prepend=false){
  const panel=document.scrollingElement,oldHeight=panel.scrollHeight,oldTop=panel.scrollTop;
  const visible=!$('#view-secretary-chat').hidden&&!$('#timeline').hidden;
  const followBottom=oldHeight-panel.clientHeight-oldTop<70;
  const items=[...secretaryMessages.values()].sort((a,b)=>a.sequence-b.sequence);
  const list=$('#secretary-jobs');
  list.querySelector('.empty')?.remove();
  // 保留未变化的节点，让阅读位置、选中文本及展开的事件详情保持不变。
  for(const job of items){
    let row=document.getElementById('secretary-turn-'+job.sequence);
    const signature=JSON.stringify(job);
    if(!row){row=document.createElement('article');row.id='secretary-turn-'+job.sequence;row.className='chat-turn';}
    if(row.dataset.signature!==signature){
      row.classList.toggle('owner-turn',job.event.type==='owner.message');
      const expanded=new Set([...row.querySelectorAll('details[open]')].map(detail=>detail.dataset.detailId));
      row.innerHTML=conversationRecord(job);row.dataset.signature=signature;
      for(const detail of row.querySelectorAll('details'))detail.open=expanded.has(detail.dataset.detailId);
    }
    if(!row.parentNode){
      const next=[...list.children].find(node=>Number(node.dataset.sequence)>job.sequence);
      row.dataset.sequence=job.sequence;list.insertBefore(row,next||null);
    }
  }
  renderSetupReview();
  const empty=!items.length;
  $('#timeline').classList.toggle('empty-chat',empty);
  $('#view-secretary-chat').classList.toggle('fresh-chat',empty);
  $('#secretary-history').hidden=empty;
  $('#chat-info').hidden=empty;
  $('#timeline').classList.toggle('only-chat',!empty&&items.every(j=>j.event.type==='owner.message'));
  $('#start-guide').hidden=!empty;
  $('#start-setup').hidden=!empty||config.sources.some(s=>!sourceSummaries[s.kind]);
  $('#secretary-older').hidden=!secretaryHasOlder;
  if(visible){
    if(typeof applyFeed==='function')applyFeed();
    if(prepend)panel.scrollTop=oldTop+panel.scrollHeight-oldHeight;
    else if(secretaryScrollToLatest){
      list.lastElementChild?.scrollIntoView({block:'end'});
      secretaryScrollToLatest=false;
    }
    else if(followBottom&&panel.scrollHeight!==oldHeight)panel.scrollTop=panel.scrollHeight;
  }
}
async function loadConversation(older=false){
  const items=[...secretaryMessages.values()].sort((a,b)=>a.sequence-b.sequence);
  let path='secretary/history';
  if(older&&items.length)path+='?before='+items[0].sequence;
  else if(secretaryHistoryLoaded&&items.length){
    const active=items.find(item=>['pending','running','failed','uncertain'].includes(item.status)||
      item.guidance?.some(g=>g.state==='sending'));
    path+='?after='+(active||items.at(-1)).sequence;
  }
  let page=await api(path);
  if(older||!secretaryHistoryLoaded)secretaryHasOlder=page.hasMore;
  for(const item of page.items)secretaryMessages.set(item.sequence,item);
  if(!older&&secretaryHistoryLoaded&&items.length){
    while(page.hasMore){
      page=await api('secretary/history?after='+(page.items.at(-1).sequence+1));
      for(const item of page.items)secretaryMessages.set(item.sequence,item);
    }
  }
  renderConversation(older);secretaryHistoryLoaded=true;
}
const ownerText=$('#owner-text'),ownerSend=$('#owner-send');
const ownerSteer=$('#owner-steer'),ownerPriority=$('#owner-priority');
let sendingOwner=false,pendingOwner=null,ownerTurn=null,ownerBacklog=0,waitingApproval=false,draftTurn=null;
let composerRevision=null,reviewConnection=false,checkingReceipt=false;
function targetName(turn){
  return turn.preview||[sourceBy(turn.sourceId)?.name,eventType(turn.type)?.name||turn.type].filter(Boolean).join(' · ');
}
function updateComposer(){
  const enable=!config.secretary?.enabled;
  const busy=ownerTurn||ownerBacklog;
  const connecting=firstUse.sync();
  composerRevision=config.revision;
  const blocked=connecting||sendingOwner||checkingReceipt||setupBusy||!secretaryHistoryLoaded||!ownerText.value.trim()||['pending','running'].includes(secretaryRebuildState);
  const target=$('#owner-target');
  target.hidden=enable||!ownerTurn;
  if(!target.hidden)target.textContent=(waitingApproval?'等待确认 · ':'正在处理 · ')+targetName(ownerTurn);
  ownerSteer.hidden=enable||!ownerTurn||waitingApproval;
  ownerPriority.hidden=enable||!ownerBacklog;
  ownerSteer.disabled=ownerPriority.disabled=ownerSend.disabled=blocked;
  $('#owner-receipt').hidden=!(connecting&&pendingOwner?.mode==='queue'&&pendingOwner.text===ownerText.value.trim());
  $('#owner-receipt').disabled=sendingOwner||checkingReceipt;
  ownerSend.querySelector('span').textContent=checkingReceipt?'核对中…':sendingOwner?'发送中…':enable?'启用并发送':busy?'排到队尾':'发送';
  ownerSend.title=enable?'确认启用后发送':busy?'作为新任务，排在所有等待中的消息后（Enter）':'发送（Enter）';
  $('#owner-hint').textContent=enable?'发送前需确认启用 Codex':
    busy?(ownerBacklog?ownerBacklog+' 条等待 · 优先消息排在普通消息前，':'')+'Enter 排到队尾':'Enter 发送，Shift + Enter 换行';
}
function growComposer(){
  ownerText.style.height='auto';
  ownerText.style.height=Math.min(180,Math.max(56,ownerText.scrollHeight))+'px';
  updateComposer();
}
ownerText.addEventListener('input',()=>{
  if(!ownerText.value.trim())draftTurn=null;
  else if(!draftTurn&&ownerTurn)draftTurn=ownerTurn.turnId;
  showError('#owner-error',null);growComposer();
});
ownerText.addEventListener('keydown',event=>{
  if(event.key!=='Enter'||event.shiftKey||event.isComposing||event.keyCode===229)return;
  event.preventDefault();
  if(!event.repeat&&!ownerSend.disabled)$('#owner-form').requestSubmit();
});
$('#owner-form').onsubmit=event=>{event.preventDefault();sendOwner('queue',event.submitter===ownerSend)};
ownerSteer.onclick=()=>sendOwner('steer');
ownerPriority.onclick=()=>sendOwner('priority');
$('#owner-receipt').onclick=()=>sendOwner('queue',false,true);
function acceptActivation(sent,payload){
  if(payload.enable&&sent.enabled&&config.revision===payload.revision&&sent.revision===config.revision+1){
    config.secretary.enabled=true;config.revision=sent.revision;
    secretarySettingsLoaded=false;renderConnection();
  }
}
async function sendOwner(mode,explicit=false,receiptOnly=false){
  if(sendingOwner||checkingReceipt)return;
  // 切页和保存配置可能早于轮询。过期的「发送」按钮不能替用户确认「启用并发送」。
  const revision=composerRevision,connection=firstUse.mode();
  updateComposer();
  if(!receiptOnly&&(ownerSend.disabled||revision!==config.revision||connection!==firstUse.mode()))return;
  const text=ownerText.value.trim(),enable=!config.secretary.enabled;
  const steer=mode==='steer',priority=mode==='priority';
  if(!text||(steer&&ownerSteer.hidden)||(priority&&ownerPriority.hidden))return;
  const old=pendingOwner?.text===text?pendingOwner:null;
  if(receiptOnly&&old?.mode!=='queue')return;
  if(!receiptOnly&&enable&&!connection)return;
  if(!receiptOnly&&enable&&dirty.has('secretary'))return showError('#owner-error',Error('请先保存或放弃秘书配置草稿，再启用秘书。'));
  const changed=steer&&((draftTurn&&draftTurn!==ownerTurn.turnId)||
    (old?.mode==='steer'&&old.payload.turnId!==ownerTurn.turnId));
  if(changed&&!confirm('原轮次已结束。要把补充说明另发给现在的任务“'+targetName(ownerTurn)+'”吗？'))return;
  // 按钮已明确标注「启用并发送」和费用。首次用 Enter 时仍需确认。
  if(enable&&!explicit&&!receiptOnly&&!confirm('启用秘书并发送这条消息？消息将交给本机 Codex 所配置的模型处理，可能消耗额度。启用后可在「秘书配置」中停用。'))return;
  if(old&&old.mode!==mode) {
    if(!confirm('上一条消息的结果尚未核实。更换发送方式可能重复执行，仍要另发一条吗？'))return;
  }
  const retry=old&&old.mode===mode&&!changed;
  const payload={text,threadId:secretaryThreadId,revision:config.revision,requestKey:crypto.randomUUID()};
  if(steer)Object.assign(payload,{turnId:ownerTurn.turnId,jobId:ownerTurn.jobId});
  else {
    payload.enable=enable;
    if(firstUse.mode())payload.connection=firstUse.mode();
    if(priority)payload.priority=true;
  }
  // 同一方式重试沿用原标识。丢失回执时，不能把引导改投到后来开始的轮次。
  if(!retry)pendingOwner={mode,text,payload};
  sendingOwner=true;ownerText.readOnly=true;updateComposer();showError('#owner-error',null);
  try{
    const sent=receiptOnly?await ws('ownerReceipt',{requestKey:old.payload.requestKey}):
      await ws(steer?'steerTurn':'ownerMessage',pendingOwner.payload);
    if(steer){
      if(sent.state==='rejected'){
        pendingOwner=null;
        throw Error('原任务已结束或 Codex 不支持中途补充。草稿已保留，未加入队列。');
      }
      if(sent.state!=='accepted'||sent.turnId!==pendingOwner.payload.turnId)
        throw Error('暂时无法确认补充是否送达。请查看原会话，消息未加入队列。');
    }else{
      if(receiptOnly&&sent.state!=='queued')throw Error('尚未确认入队，没有重发。请稍后再核对。');
      if(sent.state!=='queued')throw Error('请在事件记录中核对本次提交状态后再发送。');
      if(receiptOnly)toast('已确认原消息入队，没有重复发送');
      acceptActivation(sent,pendingOwner.payload);
    }
    pendingOwner=null;draftTurn=null;ownerText.value='';
    if(!steer){setupReview=null;renderSetupReview()}
    actions.clear();secretaryScrollToLatest=true;
    if(steer)toast('当前任务已收到补充');
    else if(priority)toast('新任务已加入优先队列');
    await refreshSecretary().catch(()=>toast('已提交，暂时无法刷新会话，请稍后查看。',true));
  }catch(err){
    if(!receiptOnly&&err.status>=400&&err.status<500)pendingOwner=null;
    if(!receiptOnly&&payload.connection&&err.status)firstUse.retry();
    showError('#owner-error',err instanceof TypeError?Error('连接中断，请先查看会话。用原方式重试相同内容会沿用消息标识。'):err);
  }finally{
    sendingOwner=false;ownerText.readOnly=false;growComposer();
    if(!$('#timeline').hidden&&!$('#view-secretary-chat').hidden)ownerText.focus({preventScroll:true});
  }
}
let secretaryEditor;
async function fillSecretarySettings(){
  if(!config.secretary||secretarySettingsLoaded)return;
  await loadSessionCatalog();
  if(secretarySettingsLoaded)return;
  const form=$('#secretary-form');
  form.elements.enabled.checked=config.secretary.enabled;
  form.elements.cwd.value=config.secretary.cwd;
  form.elements.eventInstructions.value=config.secretary.eventInstructions;
  secretaryEditor.fill(config.secretary,[...builtinToolChoices,...(config.agentTools||[])]);
  secretarySettingsLoaded=true;
}
async function refreshSecretary(showLoading=false){
  if(secretaryLoading)return;
  secretaryLoading=true;
  const initial=!secretaryHistoryLoaded;
  $('#secretary-loading').hidden=!(initial||showLoading);
  $('#secretary-history').setAttribute('aria-busy','true');
  $('#secretary-refresh').disabled=true;
  if(initial)$('#secretary-state').textContent='加载中…';
  try{
    await ensureConfiguration();
    const state=await api('secretary/status');
    if(!setupBusy)setupReview=state.setupReview||null;
    if(secretaryThreadId&&state.threadId!==secretaryThreadId){
      secretaryMessages.clear();secretaryHistoryLoaded=false;secretaryHasOlder=false;secretaryScrollToLatest=true;
      $('#secretary-jobs').replaceChildren();
    }
    secretaryThreadId=state.threadId;
    reviewConnection=!!state.reviewConnection;
    ownerTurn=state.activeTurn||null;
    ownerBacklog=state.counts.pending||0;
    waitingApproval=!!state.requests.length;
    $('#secretary-configuration-state').textContent=configurationLabel(state.configuration);
    const previousRebuild=secretaryRebuildState;
    secretaryRebuildState=state.rebuild?.state||'idle';
    const rebuilding=['pending','running'].includes(secretaryRebuildState);
    $('#secretary-rebuild').hidden=!state.threadId;
    $('#secretary-rebuild').disabled=!state.threadId||rebuilding||state.state==='working'||!!state.requests.length;
    $('#secretary-rebuild').textContent=rebuilding?'正在归档并重建…':'归档并重建';
    if(['pending','running'].includes(previousRebuild)&&secretaryRebuildState==='completed')toast('旧会话已归档，新秘书会话已创建');
    if(secretaryRebuildState==='failed')showError('#secretary-status-error',new Error(state.rebuild.error));
    const archives=state.archives||[];
    $('#secretary-archives').hidden=!archives.length;
    $('#secretary-archive-list').innerHTML=archives.map(item=>'<p><a href="codex://threads/'+encodeURIComponent(item.thread_id)+'">'+esc(new Date(item.archived_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}))+' · 在 Codex 中打开</a></p>').join('');
    const labels={idle:'等待事件',working:'正在处理',error:'处理异常'};
    $('#secretary-state').textContent=state.requests.length?'等待确认':!config.secretary?.enabled?'已停用':labels[state.state]||state.state;
    $('#thread-links').hidden=!state.threadId;
    $('#secretary-thread').textContent=state.threadId?'会话 ID：'+state.threadId:'';
    $('#secretary-desktop').hidden=!state.threadId;
    if(state.threadId)$('#secretary-desktop').href='codex://threads/'+encodeURIComponent(state.threadId);
    const statusError=state.rebuild?.error||state.error;
    showError('#secretary-status-error',statusError?new Error(statusError):null);
    $('#secretary-counts').textContent='待处理 '+(state.counts.pending||0)+' · 已完成 '+(state.counts.completed||0);
    await loadConversation();
    updateComposer();
    const signature=JSON.stringify(state.requests);
    if(signature!==secretaryRequestSignature){
      secretaryRequestSignature=signature;
      $('#secretary-requests').replaceChildren();
      for(const request of state.requests)renderSecretaryRequest(request);
    }
    await refreshAgentRequests();
    await updateActivity();
  }catch(error){
    if(initial)$('#secretary-state').textContent='加载失败';
    showError('#secretary-status-error',error);
    throw error;
  }finally{
    secretaryLoading=false;
    $('#secretary-loading').hidden=true;
    $('#secretary-history').setAttribute('aria-busy','false');
    $('#secretary-refresh').disabled=false;
  }
}
function renderOperation(box,request,task=null){
  const p=request.params,meta=p?._meta,tool=meta?.tool_name;
  const isTool=request.method==='mcpServer/elicitation/request'&&p.mode==='form'&&
    p.serverName==='secretary_events'&&meta?.codex_approval_kind==='mcp_tool_call'&&tool&&
    p.requestedSchema?.type==='object'&&!Object.keys(p.requestedSchema.properties||{}).length;
  if(isTool){
    const args=meta.tool_params||{};
    const title=tool==='send_inbox_message'?'写入本机站内信':setupLabels[tool]||tool;
    box.innerHTML=`<h3>本次操作确认 · ${esc(title)}</h3>
      <p>${esc(meta.tool_description||p.message)}</p>${pretty(args)}
      <span class="muted">仅对这次调用有效</span> `;
  }else{
    box.innerHTML=requestDetails(request);
    if(!['item/commandExecution/requestApproval','item/fileChange/requestApproval','item/permissions/requestApproval'].includes(request.method)){
      box.insertAdjacentHTML('beforeend','<p>请到原会话处理此请求。</p>');
      return;
    }
  }
  for(const [text,decision] of [['允许本次','accept'],['拒绝','decline']]){
    const button=document.createElement('button');button.type='button';button.textContent=text;
    button.onclick=()=>action(async()=>{
      const response=isTool?{threadId:p.threadId,turnId:p.turnId,tool,decision}:
        request.method==='item/permissions/requestApproval'?{permissions:decision==='accept'?p.permissions:{},scope:'turn'}:{decision};
      const buttons=box.querySelectorAll('button');
      buttons.forEach(b=>b.disabled=true);
      try{
        if(task){
          await api('agent-tasks/respond',{taskId:task.taskId,requestId:String(request.id),...(isTool?{response}:{decision})});
          await refreshAgentRequests(true);
        }else{
          await api('secretary/respond',{id:request.id,response});
          await refreshSecretary();
        }
      }finally{buttons.forEach(b=>b.disabled=false)}
    });
    box.append(button);
  }
}
function renderSecretaryRequest(request){
  const box=document.createElement('div');box.className='secretary-request';
  if(request.method==='item/tool/requestUserInput'){
    box.innerHTML=requestDetails(request);
    const form=document.createElement('form');
    form.innerHTML=request.params.questions.map(q=>`<label>${esc(q.question||q.id)}<textarea data-id="${esc(q.id)}" required rows="2"></textarea></label>`).join('')+'<button>提交回答</button>';
    form.onsubmit=e=>{e.preventDefault();action(async()=>{
      const answers=Object.fromEntries([...form.querySelectorAll('textarea')].map(n=>[n.dataset.id,{answers:[n.value]}]));
      await api('secretary/respond',{id:request.id,response:{answers}});await refreshSecretary();
    })};
    box.append(form);
  }else renderOperation(box,request);
  $('#secretary-requests').append(box);
}
async function refreshAgentRequests(force=false){
  const tasks=(await api('agent-tasks?open=1')).filter(task=>task.requests.length||['failed','uncertain'].includes(task.status));
  const signature=JSON.stringify(tasks);
  if(!force&&$('#agent-confirmations').contains(document.activeElement))return;
  if(signature===agentRequestsSignature)return;
  agentRequestsSignature=signature;
  const panel=$('#agent-confirmations');panel.replaceChildren();
  panel.hidden=!tasks.length;
  if(!tasks.length)return;
  for(const task of tasks){
    const box=document.createElement('article');box.className='agent-task';
    box.innerHTML='<div class="card-head"><strong>'+esc(task.title)+'</strong><span class="badge">'+esc(({waiting:'等待确认',pending:'等待执行',running:'执行中',completed:'本轮完成',failed:'失败',uncertain:'结果待确认',skipped:'已跳过',stopped:'已停止'})[task.status]||task.status)+'</span></div><div class="card-id">'+esc(task.taskId)+'</div>'+(task.threadId?'<a href="codex://threads/'+encodeURIComponent(task.threadId)+'">在 Codex 中打开</a>':'')+(task.error?'<p class="form-error">'+esc(task.error)+'</p>':'')+'<details><summary>会话输出</summary><pre>'+esc(task.result||'暂无输出')+'</pre></details>';
    const detailsButton=document.createElement('button');detailsButton.type='button';detailsButton.className='quiet';detailsButton.dataset.runtime='';detailsButton.dataset.taskId=task.taskId;detailsButton.textContent='查看运行配置';
    const runtimeStatus=document.createElement('p');runtimeStatus.className='muted';runtimeStatus.textContent=configurationLabel(task.configuration);
    box.append(runtimeStatus,detailsButton);
    for(const request of task.requests){
      const question=document.createElement('div');question.className='secretary-request';
      const isQuestion=request.method==='item/tool/requestUserInput';
      if(isQuestion){
        const form=document.createElement('form');
        for(const q of request.params.questions||[]){
          const label=document.createElement('label');label.textContent=q.question||q.header||q.id;
          const input=document.createElement('textarea');input.dataset.questionId=q.id;input.required=true;input.rows=2;label.append(input);form.append(label);
        }
        const button=document.createElement('button');button.textContent='提交回答';button.type='submit';form.append(button);
        form.onsubmit=event=>{event.preventDefault();action(async()=>{button.disabled=true;try{const answers=Object.fromEntries(Array.from(form.querySelectorAll('textarea')).map(input=>[input.dataset.questionId,input.value]));await api('agent-tasks/respond',{taskId:task.taskId,requestId:String(request.id),answers});await refreshAgentRequests(true);}finally{button.disabled=false;}});};
        question.append(form);
      }else renderOperation(question,request,task);
      box.append(question);
    }
    if(['failed','uncertain'].includes(task.status)){
      const actions=document.createElement('div');actions.className='card-actions';
      for(const [label,actionName] of task.status==='failed'?[['重试','retry'],['跳过','skip']]:[['已核对原会话，跳过本轮','skip']]){
        const button=document.createElement('button');button.textContent=label;button.type='button';
        button.onclick=()=>action(async()=>{await api('agent-tasks/resolve',{taskId:task.taskId,jobId:task.jobId,action:actionName});await refreshAgentRequests(true);});actions.append(button);
      }
      box.append(actions);
    }
    panel.append(box);
  }
}
secretaryEditor = new SessionSettingsForm($('#secretary-session-settings'),'secretary');
$('#secretary-rebuild').onclick=()=>{
  secretaryRebuildTarget=secretaryThreadId;
  showError('#secretary-rebuild-error',null);
  $('#secretary-rebuild-dialog').showModal();
};
$('#secretary-rebuild-form').onsubmit=event=>{
  event.preventDefault();submit(event.target,'#secretary-rebuild-error',async()=>{
    await api('secretary/rebuild',{threadId:secretaryRebuildTarget});
    secretaryRebuildState='pending';
    $('#secretary-rebuild').disabled=true;
    $('#secretary-rebuild').textContent='正在归档并重建…';
    $('#secretary-rebuild-dialog').close();
    await refreshSecretary();
  });
};
$('#secretary-form').onsubmit=event=>{
  event.preventDefault();submit(event.target,'#secretary-error',async()=>{
    if(!secretarySettingsLoaded)throw new Error('配置仍在加载，请稍后保存');
    const next=structuredClone(config),form=event.target;
    const settings={...secretaryEditor.read(),enabled:form.elements.enabled.checked,cwd:form.elements.cwd.value,
      eventInstructions:form.elements.eventInstructions.value,mcpServers:structuredClone(config.secretary.mcpServers)};
    next.secretary=settings;await save(next);clearDirty('secretary');
  });
};
document.querySelector('[data-view="secretary"]').addEventListener('click',()=>action(async()=>{
  await fillSecretarySettings();await loadCodexOptions();
}));
document.querySelector('[data-view="secretary-chat"]').addEventListener('click',()=>{
  secretaryScrollToLatest=true;
  $('#secretary-jobs').lastElementChild?.scrollIntoView({block:'end'});
  action(refreshSecretary);
});
$('#secretary-refresh').onclick=()=>action(()=>refreshSecretary(true));
$('#secretary-older').onclick=()=>action(async()=>{
  if(secretaryLoading)return;
  secretaryLoading=true;$('#secretary-older').disabled=true;
  try{await loadConversation(true);}finally{secretaryLoading=false;$('#secretary-older').disabled=false;}
});
setInterval(()=>{if(!$('#view-secretary-chat').hidden)refreshSecretary().catch(error=>showError('#secretary-status-error',error));},2000);
window.addEventListener('DOMContentLoaded',()=>refreshSecretary().catch(()=>{}));

// 同一卡片的核对、重试和跳过不能并发，即使轮询期间重新绘制了卡片。
const pendingJobActions=new Set();
function jobAction(control,id,run){
  if(pendingJobActions.has(id))return;
  pendingJobActions.add(id);
  const buttons=control.closest('.card-actions').querySelectorAll('button');
  for(const button of buttons)button.disabled=true;
  action(async()=>{
    try{await run()}
    finally{
      pendingJobActions.delete(id);
      for(const button of buttons)button.disabled=false;
    }
  });
}
$('#secretary-jobs').addEventListener('click',event=>{
  const follow=event.target.closest('[data-follow-report]');
  if(follow){
    const job=secretaryMessages.get(Number(follow.dataset.followReport));
    if(!job)return;
    const data=job.event.data;
    panel('继续处理 · '+(data.project||data.tool),`<form id="follow-report">
      <strong>${esc(data.title||data.tool)}</strong><p>${esc(data.summary||String(data.result).slice(0,300))}</p>
      <label>给原 Agent 的指示<textarea name="message" required rows="5" maxlength="4000" placeholder="请写明本轮允许的操作、范围和限制"></textarea></label>
      <p class="muted">仅提交给该任务。写明的操作可能实际执行，请先核实报告和目标版本。</p>
      <button type="submit" class="primary">确认并继续</button></form>`);
    $('#follow-report').onsubmit=async e=>{
      e.preventDefault();
      const form=e.currentTarget,button=form.querySelector('button');
      button.disabled=true;
      try{
        const result=await ws('continueReport',{id:job.id,message:form.elements.message.value.trim()});
        $('#panel').close();toast(result.duplicate?'本次指示已提交':'已提交给原任务');
      }catch(err){$('#panel-error').textContent=err.message;button.disabled=false}
    };
    return;
  }
  const copy=event.target.closest('[data-copy-report]');
  if(copy){
    const result=secretaryMessages.get(Number(copy.dataset.copyReport))?.event.data.result;
    action(async()=>{
      if(!navigator.clipboard||result==null)throw new Error('无法复制，请手动选择报告原文');
      await navigator.clipboard.writeText(typeof result==='string'?result:JSON.stringify(result));
      toast('已复制完整原文');
    });
    return;
  }
  const draft=event.target.closest('[data-owner-draft]');
  if(draft){
    const job=secretaryMessages.get(Number(draft.dataset.ownerDraft));
    if(sendingOwner||checkingReceipt||job?.status!=='failed'||job.event.type!=='owner.message'||pendingJobActions.has(job.id))return;
    if(ownerText.value.trim()&&!confirm('要用这条消息替换当前草稿吗？'))return;
    jobAction(draft,job.id,async()=>{
      const text=job.event.data.text,old=pendingOwner,initial=ownerText.value;
      if(old?.text===text){
        // 断线留下的同文请求可能已入队。只在回执与这张失败卡完全一致时重新生成标识。
        checkingReceipt=true;updateComposer();
        try{
          const sent=await ws('ownerReceipt',{requestKey:old.payload.requestKey});
          if(pendingOwner!==old||ownerText.value!==initial)return;
          const current=secretaryMessages.get(job.sequence);
          if(current?.id!==job.id||current.status!=='failed'||sent.id!==job.id||sent.state!=='queued'||sent.jobStatus!=='failed')
            throw Error('还有同文消息的结果需要核对，已保留原草稿。');
          acceptActivation(sent,old.payload);
          pendingOwner=null;
        }finally{
          checkingReceipt=false;updateComposer();
        }
      }
      ownerText.value=text;
      draftTurn=null;
      ownerText.dispatchEvent(new Event('input'));
      ownerText.focus();
    });
    return;
  }
  const button=event.target.closest('[data-secretary-job]');if(!button)return;
  jobAction(button,button.dataset.secretaryJob,async()=>{
    await api('secretary/resolve',{id:button.dataset.secretaryJob,action:button.dataset.jobAction});
    await refreshSecretary();
  });
});
