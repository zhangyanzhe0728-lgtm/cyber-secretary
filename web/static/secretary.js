'use strict';
let agentRequestsSignature='';
let secretarySettingsLoaded=false, secretaryLoading=false;
let secretaryHistoryLoaded=false, secretaryHasOlder=false;
const refreshQueued=[];
let secretaryScrollToLatest=true;
let secretaryThreadId=null,secretaryRebuildState='idle',secretaryRebuildTarget=null;
const secretaryMessages=new Map(),questionAnswers=new Map();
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
function nativeProvider(key){
  return !key||connections.entries().some(p=>p.id===key&&p.nativeThreads);
}
function providerLabel(key){
  const provider=connections.entries().find(p=>p.id===key);
  return provider?connections.title(provider):key||'助手';
}
function agentFeedback(job,agentName,time){
  const data=job.event.data;
  const text=data.result==null?'':typeof data.result==='string'?data.result:JSON.stringify(data.result);
  const parts=renderReport(data.tool,text),body=parts.body,title=data.title||parts.title,conclusion=data.summary||parts.conclusion;
  const long=!!data.summary||text.length>320||text.split('\n').length>6;
  const preview=conclusion||parts.preview||text.trim();
  const excerpt=preview.length>260?preview.slice(0,260)+'…':preview;
  const openThread=data.threadId&&nativeProvider(job.provider)?'<a href="codex://threads/'+encodeURIComponent(data.threadId)+'">在 Codex 中打开 <span aria-hidden="true">↗</span></a>':'';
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
function answerText(job){
  return job.timeline?.filter(part=>part.type==='agentMessage'&&part.text).at(-1)?.text||job.answer||'';
}
function conversationRecord(job,stage){
  const event=job.event,data=event.data||{};
  const actor=data.operator||data.sender;
  const sender=actor?.name||actor?.id||'';
  const groupName=data.conversation?.name||data.conversation?.id||'';
  const source=config.sources.find(item=>item.id===event.sourceId)?.name||event.sourceId;
  const direct=event.type==='owner.message';
  const title=direct?'我':[sender,groupName||source].filter(Boolean).join(' · ');
  const text=Array.isArray(data.content)?data.content.filter(item=>item.type==='text').map(item=>item.text).join('\n'):data.text;
  const time=new Date(event.occurredAt||job.created_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
  const reaction=event.type==='dingtalk.message.reaction'?[
    ({add:'添加表情',remove:'撤销表情',delete:'撤销表情'})[data.operation]||'表情回应',
    data.reactionName||data.reactionText,'回应 '+(data.sender?.name||data.sender?.id||'原消息'),
    data.reply?('发送后 '+Math.round(data.reply.elapsedSeconds)+' 秒'):''].filter(Boolean).join(' · '):'';
  const incoming=reaction||text||[eventType(event.type)?.name||event.type,data.title||data.schedule,data.slot||data.url,data.state].filter(Boolean).join(' · ');
  const here=!job.provider||job.provider===conversation.provider;
  const quote=direct&&!here&&job.status==='completed'&&answerText(job)?
    '<button class="quiet quote-reply" data-quote="'+esc(job.sequence)+'">引用这条回复</button>':'';
  const redraft=direct&&job.status==='failed'?'<button data-owner-draft="'+esc(job.sequence)+'">填回输入框</button>':'';
  const needsReview=['failed','uncertain'].includes(job.status)&&!job.superseded;
  const resolve=(action,title)=>'<button data-secretary-job="'+esc(job.id)+'" data-job-action="'+action+
    '" data-job-turn="'+esc(job.turn_id||'')+'" data-job-status="'+esc(job.status)+
    '" data-job-version="'+esc(job.queue_version||0)+'">'+title+'</button>';
  const retry=job.status!=='failed'?'':job.unknownReceipt?cmd('核对交付回执','trace',job.id):nativeProvider(job.provider)?resolve('retry','重试'):
    firstUse.ready(connections.current())?resolve('retry','仅重试本次'):'<span class="muted">连接后可重试本次</span>';
  const actions=!needsReview?'':!here?
    '<button class="quiet" data-review-assistant="'+esc(job.provider)+'">切回 '+esc(job.assistantName)+' 处理</button>':
    '<div class="card-actions">'+redraft+retry+resolve('skip','已确认，跳过')+'</div>';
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
    '<div class="chat-message outgoing"><div class="chat-message-meta">'+(internal?'秘书处理':'秘书')+(job.assistantName?' · '+esc(job.assistantName):'')+' <span class="badge">'+esc(stage||(!here&&job.status==='running'?'后台处理中':secretaryStatusNames[job.status]||job.status))+'</span></div>'+
    conversationTimeline(job)+quote+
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
  const items=[...secretaryMessages.values()].sort(compareRecord);
  const list=$('#secretary-jobs');
  list.querySelector('.empty')?.remove();
  // 保留未变化的节点，让阅读位置、选中文本及展开的事件详情保持不变。
  let cursor=list.firstElementChild;
  for(const job of items){
    let row=document.getElementById('secretary-turn-'+job.sequence);
    const stage=job.status==='completed'&&setupReview?.eventId===job.id&&setupReview.state==='ready'
      ?(setupReview.mode==='ask'?'待回答':'待核对'):'';
    const signature=stage+String(job.provider===conversation.provider)+
      String(job.status==='failed'&&firstUse.ready(connections.current()))+JSON.stringify(job);
    if(!row){row=document.createElement('article');row.id='secretary-turn-'+job.sequence;row.className='chat-turn';}
    if(row.dataset.signature!==signature){
      row.classList.toggle('owner-turn',job.event.type==='owner.message');
      const expanded=new Set([...row.querySelectorAll('details[open]')].map(detail=>detail.dataset.detailId));
      row.innerHTML=conversationRecord(job,stage);row.dataset.signature=signature;
      for(const detail of row.querySelectorAll('details'))detail.open=expanded.has(detail.dataset.detailId);
    }
    row.dataset.sequence=job.sequence;
    if(cursor!==row)list.insertBefore(row,cursor);
    cursor=row.nextElementSibling;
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
// 各助手使用各自的原生会话与本机游标。仅浏览器合并展示记录。
const moreHistory=new Map(),inactiveHistory=new Map(),historyStart=new Map();
const recordFor=key=>secretaryMessages.get(key)||secretaryMessages.get(Number(key));
const compareRecord=(a,b)=>a.created_at.localeCompare(b.created_at)||a.localSequence-b.localSequence||
  String(a.provider).localeCompare(String(b.provider));
async function loadConversation(older=false,focus=null){
  const selection=conversation.selection,loaded=secretaryHistoryLoaded;
  const sources=conversation.providers.length?conversation.providers:[conversation];
  const pages=await Promise.all(sources.map(async provider=>{
    const id=provider.id||provider.provider;
    // 只复用本页已成功合并的停用档案。缺少标记、首次读取和向前翻页仍取历史。
    const revision=provider.modelApi&&provider.phase==='keyRequired'?provider.historyRevision:null;
    if(!older&&!focus&&loaded&&revision&&inactiveHistory.get(id)===revision)return;
    const items=[...secretaryMessages.values()].filter(item=>item.provider===id).sort((a,b)=>a.localSequence-b.localSequence);
    // 分页已明确指向某个助手，切换期间也能读取它的原有历史。提交仍严格校验选择标识。
    const params=new URLSearchParams(provider.id?{provider:id}:{selection});
    const batch=[];
    function collect(page){
      for(const item of page.items){
        const localSequence=item.sequence;
        const sequence=provider.nativeThreads?localSequence:id+':'+localSequence;
        batch.push({...item,localSequence,sequence,provider:id,assistantName:provider.modelApi?modelApi.label(provider):provider.name,textOnly:provider.textOnly});
      }
    }
    if(focus?.provider===id){
      params.set('watch',focus.sequence);
      const page=await api('secretary/history?'+params);
      collect(page);
      return {id,batch,revision,hasMore:moreHistory.get(id)};
    }
    if(focus)return;
    if(older){
      if(!moreHistory.get(id)||!items.length)return;
      params.set('before',historyStart.get(id)??items[0].localSequence);
    }else if(loaded&&items.length){
      // 尾部增量和未决行分开取，后台某条老消息失败也不会每两秒重读之后全部正文。
      const watch=items.slice(0,-1).filter(item=>['pending','running','failed','uncertain'].includes(item.status)||
        item.guidance?.some(g=>g.state==='sending')).map(item=>item.localSequence);
      for(let i=0;i<watch.length;i+=64){
        params.set('watch',watch.slice(i,i+64).join(','));
        collect(await api('secretary/history?'+params));
      }
      params.delete('watch');
      params.set('after',items.at(-1).localSequence);
    }
    let page;
    do{
      page=await api('secretary/history?'+params);
      collect(page);
      if(!params.has('after')||!page.hasMore||!page.items.length)break;
      params.set('after',page.items.at(-1).sequence+1);
    }while(true);
    return {id,batch,revision,hasMore:params.has('after')?moreHistory.get(id):page.hasMore};
  }));
  if(selection!==conversation.selection)return;
  if(!loaded){moreHistory.clear();inactiveHistory.clear();historyStart.clear()}
  for(const page of pages){
    if(!page)continue;
    moreHistory.set(page.id,page.hasMore);
    if(!focus&&page.batch.length&&(older||!historyStart.has(page.id)))historyStart.set(page.id,page.batch[0].localSequence);
    for(const item of page.batch)secretaryMessages.set(item.sequence,item);
    if(!older){
      if(page.revision)inactiveHistory.set(page.id,page.revision);
      else inactiveHistory.delete(page.id);
    }
  }
  secretaryHasOlder=[...moreHistory.values()].some(Boolean);
  renderConversation(older);secretaryHistoryLoaded=true;
}
const ownerText=$('#owner-text'),ownerSend=$('#owner-send');
const ownerSteer=$('#owner-steer'),ownerPriority=$('#owner-priority');
let sendingOwner=false,pendingOwner=null,ownerTurn=null,ownerBacklog=0,waitingApproval=false,draftTurn=null;
let composerRevision=null,reviewConnection=false,checkingReceipt=false;
function pendingSubmission(text){
  // 轮询切题不会改变原草稿。只在另一题重新编辑或选择后，才将同文视为新提交。
  if(pendingOwner?.text!==text)return null;
  if(questionAtEdit&&questionAtEdit!==pendingOwner.question)return null;
  return pendingOwner;
}
function answeringNextQuestion(){
  return pendingOwner?.edited&&!pendingOwner.restored&&pendingOwner.mode!=='steer'&&
    questionAtEdit&&questionAtEdit!==pendingOwner.question&&setupReview?.id===questionAtEdit&&setupReview.state==='ready';
}
function targetName(turn){
  return turn.preview||[sourceBy(turn.sourceId)?.name,eventType(turn.type)?.name||turn.type].filter(Boolean).join(' · ');
}
function paintOwnerReceipt(){
  const box=$('#owner-pending'),check=$('#owner-receipt'),end=$('#owner-forget');
  const receipt=connections.receipt();
  box.hidden=check.hidden=sendingOwner||!receipt;
  if(box.hidden)return;
  const {id,item}=receipt;
  const kind={queue:'普通消息',priority:'优先消息',steer:'本轮补充'}[item.mode];
  const title=providerLabel(id)+' · '+kind+'待核对';
  const note=item.reviewed?'请先查看原会话，避免重复提交。':
    item.restored?'已保留提交标识，核对时不会重发。':'只查上次记录，不会发送当前草稿。';
  const heading=$('#owner-pending-title'),hint=$('#owner-pending-note');
  if(heading.textContent!==title)heading.textContent=title;
  if(hint.textContent!==note)hint.textContent=note;
  const label=checkingReceipt?'核对中…':item.reviewed?'再核对一次':'核对发送结果';
  if(check.textContent!==label)check.textContent=label;
  check.disabled=end.disabled=checkingReceipt||connections.busy()||setupBusy||!!window.ownerSpeech?.busy();
  end.hidden=!item.reviewed||item===workflowExamples.receipt()&&item.unrecorded;
}
function updateComposer(){
  const enable=!conversation.textOnly&&!config.secretary?.enabled;
  const busy=ownerTurn||ownerBacklog||connections.running();
  const connecting=firstUse.sync();
  composerRevision=config.revision;
  window.ownerSpeech?.sync();
  const dictating=window.ownerSpeech?.busy();
  const blocked=connecting||sendingOwner||checkingReceipt||dictating||setupBusy||questionNeedsSync(setupReview)||workflowExamples.blocked()||
    !secretaryHistoryLoaded||!ownerText.value.trim()||['pending','running'].includes(secretaryRebuildState);
  const retry=pendingSubmission(ownerText.value.trim()),nextAnswer=answeringNextQuestion();
  ownerSteer.hidden=!!pendingOwner||!conversation.nativeThreads||enable||!ownerTurn||waitingApproval||!!questionDraft||workflowExamples.active();
  ownerPriority.hidden=!!pendingOwner||enable||!ownerBacklog||workflowExamples.active();
  ownerSteer.disabled=ownerPriority.disabled=ownerSend.disabled=blocked||!!pendingOwner&&!nextAnswer&&(!retry||retry.mode==='steer');
  paintOwnerReceipt();
  const direct=connections.current()?.modelApi;
  const limited=!direct&&firstUse.limited();
  ownerSend.formNoValidate=limited;
  if(limited)ownerSend.disabled=sendingOwner||checkingReceipt||dictating||firstUse.busy()||connections.busy();
  const enableTeam=enable&&team.multiple();
  ownerSend.querySelector('span').textContent=limited?'切换助手':checkingReceipt?'核对中…':sendingOwner?'发送中…':
    nextAnswer?'核对并发送回答':
    retry&&retry.mode!=='steer'?(enableTeam?'启用工作台并重试':enable?'启用并重试':retry.mode==='priority'?'重试优先消息':'重试发送'):
    enableTeam?'启用工作台并发送':enable?'启用并发送':busy?'排到队尾':'发送';
  ownerSend.title=limited?'选择可用的助手':nextAnswer?'确认上条已接收后，发送当前回答':pendingOwner?(ownerSend.disabled?'请先核对上次发送结果':'沿用上次发送的标识和排队方式'):
    enableTeam?'启用整个工作台并发送':enable?'确认启用后发送':busy?'作为新任务，排在所有等待中的消息后（Enter）':'发送（Enter）';
  const hint=$('#owner-hint');
  hint.textContent=direct?
    firstUse.limited()?(ownerText.value?'草稿尚未发送':'今日调用已暂停'):
    (conversation.textOnly?'仅对话 · ':'')+(direct.service==='custom'?'可能按量计费':'按 API 用量计费')+' · '+modelApi.count(conversation.modelUsage):
    !conversation.nativeThreads&&(enable||reviewConnection)?'使用 '+providerLabel(conversation.provider)+' 和已授权工具，可能消耗额度':
    enable?'发送前需确认启用 '+conversation.name:
    nextAnswer?'只核对上一条，当前回答单独发送':
    pendingOwner?(retry&&retry.mode!=='steer'?'重试沿用原标识和排队方式':'先核对上次结果，再发新消息'):
    busy?(ownerBacklog?ownerBacklog+' 条等待 · 优先消息排在普通消息前，':'')+'Enter 排到队尾':'Enter 发送，Shift + Enter 换行';
  if(enableTeam&&!limited)hint.prepend('将启用整个工作台的对话和自动任务。');
  if(direct?.service==='custom'&&connections.entries().some(p=>p.id!==conversation.provider&&p.shortName===connections.current().shortName)){
    const target=document.createElement('span');
    target.textContent=target.title=direct.base;
    hint.prepend(target);
  }
  workflowExamples.sync();
}
function growComposer(){
  ownerText.style.height='auto';
  ownerText.style.height=Math.min(180,Math.max(56,ownerText.scrollHeight))+'px';
  updateComposer();
}
ownerText.addEventListener('input',()=>{
  // 编辑后即使再次写成同文，核对旧消息也不能清空这份新稿。示例由独立的草稿对区分。
  if(pendingOwner&&!workflowExamples.receipt())pendingOwner.edited=true;
  syncQuestionDraft();
  if(!ownerText.value.trim())draftTurn=null;
  else if(!draftTurn&&ownerTurn)draftTurn=ownerTurn.turnId;
  showError('#owner-error',null);growComposer();
});
ownerText.addEventListener('keydown',event=>{
  if(event.key!=='Enter'||event.shiftKey||event.isComposing||event.keyCode===229)return;
  event.preventDefault();
  if(!event.repeat&&!ownerSend.disabled)$('#owner-form').requestSubmit();
});
$('#owner-form').onsubmit=event=>{
  event.preventDefault();
  sendOwner(pendingSubmission(ownerText.value.trim())?.mode==='priority'?'priority':'queue',event.submitter===ownerSend);
};
ownerSteer.onclick=()=>sendOwner('steer');
ownerPriority.onclick=()=>sendOwner('priority');
$('#owner-receipt').onclick=checkOwnerReceipt;
$('#owner-forget').onclick=()=>{
  const receipt=connections.receipt();
  if(!receipt?.item.reviewed||checkingReceipt||sendingOwner||$('#owner-forget').hidden)return;
  if(!confirm('结束核对不会撤回上次提交。再次发送可能重复处理，确定结束核对吗？'))return;
  connections.finishReceipt(receipt,false);
  showError('#owner-error',null);updateComposer();
};
function acceptActivation(sent,payload){
  if(payload.enable&&sent.enabled&&config.revision===payload.revision&&sent.revision===config.revision+1){
    config.secretary.enabled=true;config.revision=sent.revision;
    if(sent.automationProvider)config.automationProvider=sent.automationProvider;
    secretarySettingsLoaded=false;renderConnection();
  }
}
// 只读核对不经过发送逻辑。即使助手离线、队列清空或草稿已改，也只问原标识。
async function checkOwnerReceipt(){
  const receipt=connections.receipt();
  if(!receipt||sendingOwner||checkingReceipt||$('#owner-receipt').disabled)return;
  const {id,item}=receipt,steer=item.mode==='steer';
  checkingReceipt=true;showError('#owner-error',null);updateComposer();
  try{
    const sent=await ws('ownerReceipt',{requestKey:item.payload.requestKey});
    if(connections.receipt()?.item!==item)return;
    if(steer){
      if(sent.guidanceState==='rejected'){
        connections.finishReceipt(receipt,false);
        throw Error('原轮次未接收这条补充，没有另行排队。');
      }
      if(sent.guidanceState!=='accepted'){
        item.reviewed=sent.guidanceState!=='sending';
        throw Error('尚未确认原轮次收到补充，请在原会话核对。没有另行排队。');
      }
    }else if(sent.state!=='queued'&&!sent.jobStatus){
      item.reviewed=true;
      item.unrecorded=sent.state==='unknown';
      if(item.unrecorded&&item===workflowExamples.receipt()&&item.text!==ownerText.value.trim()&&
         confirm('未查到新需求入队。要用上次发送的原文替换当前编辑，准备按原标识重试吗？不会自动发送。')){
        ownerText.value=item.text;questionAtEdit=item.question;
      }
      throw Error(item.unrecorded?'未查到这条消息入队，仍无法确认提交结果。':'尚未确认入队，没有重发。请稍后再核对。');
    }
    if(id===conversation.provider&&!firstUse.ready(connections.current()))firstUse.retry();
    acceptActivation(sent,item.payload);
    connections.finishReceipt(receipt,true);
    // 原会话的任务可能已经落库，但收件记录仍在等待入队回执。
    const progress=sent.jobStatus==='completed'?'本轮已结束，请在会话中核对待确认事项':secretaryStatusNames[sent.jobStatus];
    const state=steer?'原轮次已接收补充':'原消息已接收'+(progress?' · '+progress:'');
    toast(providerLabel(id)+' · '+state+'，没有重发。');
    await refreshSecretary().catch(()=>toast('已收到回执，暂时无法刷新会话。',true));
  }catch(err){
    showError('#owner-error',err instanceof TypeError?Error('连接中断，请稍后再核对。没有重发。'):err);
  }finally{checkingReceipt=false;growComposer()}
}
async function sendOwner(mode,explicit=false){
  if(sendingOwner||checkingReceipt||window.ownerSpeech?.busy())return;
  if(firstUse.limited()){connections.openMenu(true);return}
  // 切页和保存配置可能早于轮询。过期的「发送」按钮不能替用户确认「启用并发送」。
  const revision=composerRevision,connection=firstUse.mode();
  updateComposer();
  if(ownerSend.disabled||revision!==config.revision||connection!==firstUse.mode())return;
  const text=ownerText.value.trim(),enable=!conversation.textOnly&&!config.secretary.enabled;
  const steer=mode==='steer',priority=mode==='priority';
  const old=pendingSubmission(text);
  if(!old&&mode==='queue'&&answeringNextQuestion()){
    // 新题可以和上一题同文。先只读核实旧请求，核对失败时同时保留回执和本题草稿。
    const question=questionAtEdit,selection=conversation.selection,thread=secretaryThreadId;
    ownerText.readOnly=true;
    try{await checkOwnerReceipt()}finally{ownerText.readOnly=false}
    if(pendingOwner||ownerSend.disabled||revision!==config.revision||connection!==firstUse.mode()||
       selection!==conversation.selection||thread!==secretaryThreadId||text!==ownerText.value.trim()||
       questionAtEdit!==question||setupReview?.id!==question||setupReview.state!=='ready')return;
  }
  if(pendingOwner&&(!old||old.mode!==mode||steer))return;
  if(!text||steer&&ownerSteer.hidden||priority&&!old&&ownerPriority.hidden)return;
  if(!connections.verifyDraft())return;
  if(enable&&!connection)return;
  if(enable&&dirty.has('secretary'))return showError('#owner-error',Error('请先保存或放弃秘书配置草稿，再启用秘书。'));
  const changed=steer&&draftTurn&&draftTurn!==ownerTurn.turnId;
  if(changed&&!confirm('原轮次已结束。要把补充说明另发给现在的任务“'+targetName(ownerTurn)+'”吗？'))return;
  // 按钮已明确标注「启用并发送」和费用。首次用 Enter 时仍需确认。
  if(enable&&!explicit&&!confirm((team.multiple()?'启用整个工作台的对话和自动任务':'启用秘书')+'并发送这条消息？消息将交给 '+providerLabel(conversation.provider)+' 处理，可能消耗额度。启用后可在「秘书配置」中停用。'))return;
  const payload={text,threadId:secretaryThreadId,revision:config.revision,requestKey:crypto.randomUUID()};
  if(conversation.providers.length)payload.selection=conversation.selection;
  if(!old&&questionDraft){
    if(steer||enable||setupReview?.id!==questionDraft.id||setupReview.state!=='ready'){
      showError('#owner-error',Error('问题已更新，未发送。请先清空选项，再按当前要求回答。'));
      return;
    }
    payload.answerTo=questionDraft.id;
  }
  if(steer)Object.assign(payload,{turnId:ownerTurn.turnId,jobId:ownerTurn.jobId});
  else {
    payload.enable=enable;
    const zone=Intl.DateTimeFormat().resolvedOptions().timeZone;
    if(zone)payload.zone=zone;
    if(firstUse.mode())payload.connection=firstUse.mode();
    if(priority)payload.priority=true;
  }
  // 同一方式重试沿用原标识。丢失回执时，不能把引导改投到后来开始的轮次。
  if(!old)pendingOwner={mode,text,payload,question:questionAtEdit};
  else old.reviewed=false;
  // 只有刚核对过、且服务没有请求和任务记录的需求允许暂存。再次发送或核对前作废旧结果。
  if(workflowExamples.receipt())pendingOwner.unrecorded=false;
  sendingOwner=true;ownerText.readOnly=true;updateComposer();showError('#owner-error',null);
  try{
    if(old&&['revision','enable','threadId','connection'].some(k=>old.payload[k]!==payload[k])){
      // 断线可能发生在请求发出之前。先读原凭据，无入队记录才允许按当前页面重试。
      const prior=await ws('ownerReceipt',{requestKey:old.payload.requestKey});
      if(!prior.jobStatus&&['unknown','pending','failed'].includes(prior.state)){
        if(old.payload.answerTo&&(setupReview?.id!==old.payload.answerTo||old.payload.threadId!==payload.threadId))
          throw Error('原问题已变化。请核对当前问题后重新回答。');
        if(!confirm('未查到这条消息入队。配置或会话已变化，确认按当前设置重试发送给 '+providerLabel(conversation.provider)+' 吗？'))return;
        const refreshed={...payload,requestKey:old.payload.requestKey};
        if(old.payload.answerTo)refreshed.answerTo=old.payload.answerTo;
        pendingOwner.payload=refreshed;
      }
    }
    const sent=await ws(steer?'steerTurn':'ownerMessage',pendingOwner.payload);
    if(steer){
      if(sent.state==='rejected'){
        pendingOwner=null;
        throw Error('原任务已结束或 Codex 不支持中途补充。草稿已保留，未加入队列。');
      }
      if(sent.state!=='accepted'||sent.turnId!==pendingOwner.payload.turnId)
        throw Error('暂时无法确认补充是否送达。请查看原会话，消息未加入队列。');
    }else{
      if(sent.state!=='queued')throw Error('请在事件记录中核对本次提交状态后再发送。');
      acceptActivation(sent,pendingOwner.payload);
    }
    pendingOwner=null;draftTurn=null;questionDraft=null;questionAtEdit=null;
    ownerText.value='';workflowExamples.accepted();
    if(!steer){setupReview=null;renderSetupReview()}
    actions.clear();secretaryScrollToLatest=true;
    if(steer)toast('当前任务已收到补充');
    else if(priority)toast('新任务已加入优先队列');
    await refreshSecretary().catch(()=>toast('已提交，暂时无法刷新会话，请稍后查看。',true));
  }catch(err){
    // 首次启用已落库但回包丢失时，其他助手也必须看到新的配置版本。保留原请求供独立核对。
    if(err instanceof TypeError&&enable&&!dirty.size){
      try{
        const latest=await api('config');
        if(!dirty.size&&latest.revision>config.revision){
          config=latest;secretarySettingsLoaded=toolsSettingsLoaded=false;render();
        }
      }catch{}
    }
    // 核对旧提交失败不代表原请求未入队。保留断线前使用的标识。
    if(!old&&err.status>=400&&err.status<500)pendingOwner=null;
    if(payload.connection&&err.status)firstUse.retry();
    showError('#owner-error',err instanceof TypeError?Error('连接中断，请先核对上次发送结果。'):err);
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
  connections.paintProcessor(true);
  secretarySettingsLoaded=true;
}
function resumeSecretaryRefresh(){
  if(!refreshQueued.length)return;
  const queued=refreshQueued.splice(0);
  action(()=>refreshSecretary().finally(()=>queued.forEach(resolve=>resolve())));
}
async function refreshSecretary(showLoading=false){
  if(secretaryLoading){
    if(showLoading)return new Promise(resolve=>refreshQueued.push(resolve));
    return;
  }
  secretaryLoading=true;
  const initial=!secretaryHistoryLoaded;
  $('#secretary-loading').hidden=!(initial||showLoading);
  $('#secretary-history').setAttribute('aria-busy','true');
  $('#secretary-refresh').disabled=true;
  if(initial)$('#secretary-state').textContent='加载中…';
  try{
    await ensureConfiguration();
    const beforeDecision=setupMutation;
    const state=await api('secretary/status?scope=conversation');
    // 试配或确认请求之前开始的轮询，不能恢复已经失效的卡片。
    if(beforeDecision!==setupMutation)return;
    if(state.conversation?.selection!==conversation.selection&&(sendingOwner||checkingReceipt||setupBusy))return;
    connections.adopt(state.conversation,state.runs);
    window.updatePhoneDraftCount?.(state.phoneDrafts);
    for(const provider of state.disconnected||[])firstUse.update(provider);
    const waiting=state.waitingProviders?.[0];
    $('#primary-waiting').hidden=!waiting;
    if(waiting){
      $('#review-primary').dataset.provider=waiting;
      $('#review-primary').textContent='切回 '+providerLabel(waiting)+' 处理';
    }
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
    $('#secretary-rebuild').hidden=!conversation.nativeThreads||!state.threadId;
    $('#secretary-rebuild').disabled=!state.threadId||rebuilding||state.state==='working'||!!state.requests.length;
    $('#secretary-rebuild').textContent=rebuilding?'正在归档并重建…':'归档并重建';
    if(['pending','running'].includes(previousRebuild)&&secretaryRebuildState==='completed')toast('旧会话已归档，新秘书会话已创建');
    if(secretaryRebuildState==='failed')showError('#secretary-status-error',new Error(state.rebuild.error));
    const archives=state.archives||[];
    $('#secretary-archives').hidden=!archives.length;
    $('#secretary-archive-list').innerHTML=archives.map(item=>'<p><a href="codex://threads/'+encodeURIComponent(item.thread_id)+'">'+esc(new Date(item.archived_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}))+' · 在 Codex 中打开</a></p>').join('');
    const labels={idle:'等待事件',working:'正在处理',error:'处理异常'};
    $('#secretary-state').textContent=state.requests.length?'等待确认':!conversation.textOnly&&!config.secretary?.enabled?'已停用':labels[state.state]||state.state;
    $('#thread-links').hidden=!state.threadId;
    $('#secretary-thread').textContent=state.threadId?'会话 ID：'+state.threadId:'';
    $('#secretary-desktop').hidden=!conversation.nativeThreads||!state.threadId;
    if(state.threadId&&conversation.nativeThreads)$('#secretary-desktop').href='codex://threads/'+encodeURIComponent(state.threadId);
    const statusError=state.rebuild?.error||state.error;
    showError('#secretary-status-error',statusError?new Error(statusError):null);
    $('#secretary-counts').textContent='待处理 '+(state.counts.pending||0)+' · 已完成 '+(state.counts.completed||0);
    await loadConversation();
    updateComposer();
    if(state.conversation?.selection!==conversation.selection)return;
    const panel=$('#secretary-requests');
    panel.hidden=conversation.textOnly;
    if(!conversation.textOnly){
      const scope=[conversation.provider,state.threadId,state.turnId];
      renderRequests(panel,scope,state.requests);
      questionAnswers.get(conversation.provider)?.main.clear();
    }
    await refreshAgentRequests();
    await updateActivity();
    refreshAttention();
  }catch(error){
    if(initial)$('#secretary-state').textContent='加载失败';
    showError('#secretary-status-error',error);
    throw error;
  }finally{
    secretaryLoading=false;
    $('#secretary-loading').hidden=true;
    $('#secretary-history').setAttribute('aria-busy','false');
    $('#secretary-refresh').disabled=false;
    resumeSecretaryRefresh();
  }
}
function renderOperation(box,request,task=null){
  const selection=conversation.selection;
  const p=request.params,meta=p?._meta,tool=meta?.tool_name;
  const isTool=(request.method==='workspace/toolApproval'&&tool)||request.method==='mcpServer/elicitation/request'&&p.mode==='form'&&
    p.serverName==='secretary_events'&&meta?.codex_approval_kind==='mcp_tool_call'&&tool&&
    p.requestedSchema?.type==='object'&&!Object.keys(p.requestedSchema.properties||{}).length;
  if(isTool){
    const args=meta.tool_params||{};
    const title=tool==='send_inbox_message'?'写入本机站内信':setupLabels[tool]||tool;
    box.innerHTML=`<h3>${esc(providerLabel(task?.provider||conversation.provider))} · 本次操作确认 · ${esc(title)}</h3>
      ${team.multiple()?'<small>负责秘书 · '+esc(team.name())+'</small>':''}
      <p>${esc(meta.tool_description||p.message)}</p>${pretty(args)}
      <span class="muted">仅对这次调用有效</span> `;
  }else{
    box.innerHTML=requestDetails(request);
    if(!['item/commandExecution/requestApproval','item/fileChange/requestApproval','item/permissions/requestApproval'].includes(request.method)){
      box.insertAdjacentHTML('beforeend','<p>请到原会话处理此请求。</p>');
      return;
    }
  }
  if(request.revoked)box.insertAdjacentHTML('beforeend','<p class="notice warn">授权已变更，请拒绝本次操作并重新核对。</p>');
  for(const [text,decision] of [['允许本次','accept'],['拒绝','decline']]){
    if(request.revoked&&decision==='accept')continue;
    const button=document.createElement('button');button.type='button';button.textContent=text;
    button.onclick=()=>action(async()=>{
      if(selection!==conversation.selection||!box.isConnected)throw Error('请求已变化，请重新核对。');
      const response=isTool?{threadId:p.threadId,turnId:p.turnId,tool,decision}:
        request.method==='item/permissions/requestApproval'?{permissions:decision==='accept'?p.permissions:{},scope:'turn'}:{decision};
      const buttons=box.querySelectorAll('button');
      buttons.forEach(b=>b.disabled=true);
      try{
        if(task){
          await api('agent-tasks/respond',{taskId:task.taskId,cycle:task.cycle,selection:conversation.selection,requestId:String(request.id),...(isTool?{response}:{decision})});
          await refreshAgentRequests(true);
        }else{
          await api('secretary/respond',{id:request.id,response,selection:conversation.selection});
          await refreshSecretary();
        }
        toast(decision==='accept'?'已允许本次操作，实际结果请看执行记录。':'已拒绝本次操作。');
        refreshAttention(true);
      }finally{buttons.forEach(b=>b.disabled=false)}
    });
    box.append(button);
  }
}
// 切换助手只在本页内存保留普通问题的回答，不缓存审批表单或敏感字段。
function stashQuestionAnswers(){
  // 某一面板尚未加载成功时，保留它上次切出的答案，等对应请求成功刷新后再清理。
  const saved=questionAnswers.get(conversation.provider)||{main:new Map(),tasks:new Map()};
  for(const [panel,answers] of [[$('#secretary-requests'),saved.main],[$('#agent-confirmations'),saved.tasks]]){
    for(const input of panel.querySelectorAll('[data-secret]'))input.value='';
    for(const row of panel.querySelectorAll('.secretary-request')){
      const values=[...row.querySelectorAll('textarea:not([data-secret])')].map(input=>input.value);
      if(row.requestKey&&values.some(Boolean))answers.set(row.requestKey,values);
    }
    panel.replaceChildren();panel.hidden=true;
  }
  if(saved.main.size||saved.tasks.size)questionAnswers.set(conversation.provider,saved);
  agentRequestsSignature='';
}

function renderRequests(panel,scope,requests,task=null){
  const saved=questionAnswers.get(conversation.provider);
  const drafts=task?saved?.tasks:saved?.main;
  const old=new Map([...panel.children].filter(row=>row.requestKey).map(row=>[row.requestKey,row]));
  const selected=conversation.selection;
  for(const request of requests){
    // 身份含助手、会话、接管周期、轮次和原始请求。另一问题或授权状态变化不替换此输入框。
    const key=JSON.stringify([scope,request]);
    if(old.delete(key))continue;
    const row=document.createElement('div');row.className='secretary-request';
    row.dataset.request=request.id;row.requestKey=key;
    if(request.method==='item/tool/requestUserInput'){
      if(!task)row.innerHTML=requestDetails(request);
      row.append(userQuestionForm(request,async values=>{
        if(selected!==conversation.selection||!row.isConnected)throw Error('请求已变化，请重新核对。');
        if(task){
          await api('agent-tasks/respond',{taskId:task.taskId,cycle:task.cycle,selection:selected,
            requestId:String(request.id),answers:values});
          await refreshAgentRequests(true);
        }else{
          const answers=Object.fromEntries(Object.entries(values).map(([k,value])=>[k,{answers:[value]}]));
          await api('secretary/respond',{id:request.id,response:{answers},selection:selected});await refreshSecretary();
        }
      }));
      const values=drafts?.get(key);
      if(values)row.querySelectorAll('textarea:not([data-secret])').forEach((input,i)=>{
        input.value=values[i]||'';input.dispatchEvent(new Event('input'));
      });
    }else renderOperation(row,request,task);
    panel.append(row);
  }
  for(const stale of old.values())stale.remove();
}
async function refreshAgentRequests(force=false){
  const selected=conversation.selection;
  const data=await api('agent-tasks?open=1&selection='+encodeURIComponent(selected));
  if(data.stale||selected!==conversation.selection)return;
  const tasks=data.filter(task=>(!task.provider||task.provider===conversation.provider)&&
      (task.requests.length||task.blockedReason==='delegation'||['failed','uncertain'].includes(task.status)));
  const signature=JSON.stringify(tasks);
  if(!force&&signature===agentRequestsSignature)return;
  agentRequestsSignature=signature;
  const panel=$('#agent-confirmations');
  // 保留仍有效的独立表单。另一事项结束或新增时不要移动焦点或清空未提交的回答。
  const previous=new Map([...panel.children].map(box=>[box.dataset.task,box]));
  panel.hidden=!tasks.length;
  for(const task of tasks){
    const prior=previous.get(task.taskId);
    const identity=JSON.stringify([selected,task]);
    if(prior?.taskSignature===identity){previous.delete(task.taskId);continue}
    const box=prior||document.createElement('article');
    previous.delete(task.taskId);
    box.className='agent-task';box.taskSignature=identity;
    Object.assign(box.dataset,{task:task.taskId,cycle:task.cycle,job:task.jobId,status:task.status,
      attempt:JSON.stringify([task.turnId,task.queueVersion])});
    const heading=document.createElement('div');
    const waiting=task.blockedReason==='delegation';
    const status=waiting?'授权待核对':({waiting:'等待确认',pending:'等待执行',running:'执行中',completed:'本轮完成',failed:'失败',uncertain:'结果待确认',skipped:'已跳过',stopped:'已停止'})[task.status]||task.status;
    heading.innerHTML='<div class="card-head"><strong>'+esc(task.title)+'</strong><span class="badge">'+esc(status)+'</span></div><div class="card-id">'+esc(task.taskId)+'</div>'+(task.threadId&&nativeProvider(task.provider)?'<a href="codex://threads/'+encodeURIComponent(task.threadId)+'">在 Codex 中打开</a>':'')+(task.error?'<p class="form-error">'+esc(task.error)+'</p>':'')+(waiting?cmd('查看事项详情','task',task.taskId):'')+'<details><summary>会话输出</summary><pre>'+esc(task.result||'暂无输出')+'</pre></details>';
    const detailsButton=document.createElement('button');detailsButton.type='button';detailsButton.className='quiet';detailsButton.dataset.runtime='';detailsButton.dataset.taskId=task.taskId;detailsButton.textContent='查看运行配置';
    const runtimeStatus=document.createElement('p');runtimeStatus.className='muted';runtimeStatus.textContent=configurationLabel(task.configuration);
    heading.append(runtimeStatus,detailsButton);
    if(prior)box.firstElementChild.replaceWith(heading);else box.prepend(heading);
    box.querySelector(':scope > .card-actions')?.remove();
    const scope=[conversation.provider,task.taskId,task.cycle,task.threadId,task.jobId,task.turnId,task.queueVersion];
    renderRequests(box,scope,task.requests,task);
    if(waiting){
      const controls=document.createElement('div');controls.className='card-actions';
      const key=JSON.stringify([task.taskId,task.jobId,{queueVersion:task.queueVersion}]);
      controls.innerHTML=cmd('取消本轮排队','stop',key,'danger');
      box.append(controls);
    }else if(['failed','uncertain'].includes(task.status)){
      const actions=document.createElement('div');actions.className='card-actions';
      for(const [label,actionName] of task.status==='failed'?[['重试','retry'],['跳过','skip']]:[['已核对原会话，跳过本轮','skip']]){
        const button=document.createElement('button');button.textContent=label;button.type='button';
        button.onclick=()=>action(async()=>{await api('agent-tasks/resolve',{taskId:task.taskId,jobId:task.jobId,action:actionName,
          status:task.status,turnId:task.turnId,queueVersion:task.queueVersion,cycle:task.cycle,selection:selected});
          await refreshAgentRequests(true);refreshAttention(true);});actions.append(button);
      }
      box.append(actions);
    }
    if(!prior)panel.append(box);
  }
  for(const stale of previous.values())stale.remove();
  const saved=questionAnswers.get(conversation.provider);
  if(saved?.main.size)saved.tasks.clear();
  else questionAnswers.delete(conversation.provider);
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
let secretaryEdits=0;
$('#secretary-form').addEventListener('input',()=>secretaryEdits++);
$('#secretary-form').onsubmit=event=>{
  event.preventDefault();
  if(event.target.querySelector('[type=submit]').disabled)return;
  const submitted=secretaryEdits;
  submit(event.target,'#secretary-error',async()=>{
    if(!secretarySettingsLoaded)throw new Error('配置仍在加载，请稍后保存');
    const next=structuredClone(config),form=event.target;
    const settings={...secretaryEditor.read(config.secretary),enabled:form.elements.enabled.checked,
      cwd:form.elements.cwd.disabled?config.secretary.cwd:form.elements.cwd.value,
      eventInstructions:form.elements.eventInstructions.value,mcpServers:structuredClone(config.secretary.mcpServers)};
    const previous=next.automationProvider||team.defaultProvider()||conversation.automationProvider;
    const enabling=settings.enabled&&!next.secretary.enabled;
    // 修改指令等字段不重写已有绑定。只有主动改选或首次启用且尚未绑定时才采用单选值。
    const choose=connections.processorEdited()||enabling&&!next.automationProvider;
    if((choose||enabling)&&conversation.providers.length){
      const target=choose?form.elements.automationProvider?.value:previous;
      const processor=connections.entries().find(p=>p.id===target&&!p.textOnly);
      if(!processor)throw Error('请先选择自动任务的执行助手。');
      if(processor.id!==previous||enabling){
        if(!firstUse.ready(processor))throw Error(processor.modelApi&&processor.quota==='limited'?
          '已达模型 API 每日上限，请先调整上限或次日再试。':'请先在上方连接 '+connections.title(processor)+'，再保存配置。');
        if(processor.id!==previous&&!confirm('将新触发的自动任务交给 '+connections.title(processor)+'？\n事件内容会发送给该助手配置的模型，可能消耗额度。已接收的任务、回报和审批继续由原助手处理。'))return;
      }
      if(choose)next.automationProvider=processor.id;
    }
    next.secretary=settings;
    await save(next);
    if(roleSession.roleId==='default'&&config.automationProvider)conversation.automationProvider=config.automationProvider;
    // 保存的是提交时的值。回包前新增的编辑仍是草稿。
    if(secretaryEdits!==submitted)return;
    clearDirty('secretary');
    secretarySettingsLoaded=false;
    await fillSecretarySettings();
  });
};
document.querySelector('[data-view="secretary"]').addEventListener('click',()=>action(async()=>{
  connections.load();
  await fillSecretarySettings();
  connections.paintProcessor();
  await loadCodexOptions();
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
  try{await loadConversation(true);}finally{
    secretaryLoading=false;$('#secretary-older').disabled=false;
    resumeSecretaryRefresh();
  }
});
setInterval(()=>{
  if(!$('#view-secretary-chat').hidden)refreshSecretary().catch(error=>showError('#secretary-status-error',error));
  else if(!$('#view-secretary').hidden&&conversation.modelUsage)connections.refreshSettings().catch(error=>showError('#conversation-error',error));
},2000);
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
    const job=recordFor(follow.dataset.followReport);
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
    const result=recordFor(copy.dataset.copyReport)?.event.data.result;
    action(async()=>{
      if(!navigator.clipboard||result==null)throw new Error('无法复制，请手动选择报告原文');
      await navigator.clipboard.writeText(typeof result==='string'?result:JSON.stringify(result));
      toast('已复制完整原文');
    });
    return;
  }
  const review=event.target.closest('[data-review-assistant]');
  if(review)return connections.review(review.dataset.reviewAssistant);
  const quote=event.target.closest('[data-quote]');
  if(quote){
    const job=recordFor(quote.dataset.quote);
    if(sendingOwner||checkingReceipt||!job||job.status!=='completed'||job.provider===conversation.provider)return;
    const prefix='「'+job.assistantName+'」'+answerText(job)+'\n';
    if(ownerText.value.startsWith(prefix))return;
    if(prefix.length+ownerText.value.length>ownerText.maxLength)return toast('回复过长，请选择部分文字引用。',true);
    if(pendingSubmission(ownerText.value.trim())||questionDraft)return toast('请先处理当前草稿。',true);
    ownerText.value=prefix+ownerText.value;
    ownerText.dispatchEvent(new Event('input'));ownerText.focus();
    return;
  }
  const draft=event.target.closest('[data-owner-draft]');
  if(draft){
    const job=recordFor(draft.dataset.ownerDraft);
    if(sendingOwner||checkingReceipt||job?.status!=='failed'||job.provider!==conversation.provider||job.event.type!=='owner.message'||pendingJobActions.has(job.id))return;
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
      questionDraft=null;
      draftTurn=null;
      ownerText.dispatchEvent(new Event('input'));
      ownerText.focus();
    });
    return;
  }
  const button=event.target.closest('[data-secretary-job]');if(!button)return;
  jobAction(button,button.dataset.secretaryJob,async()=>{
    await api('secretary/resolve',{id:button.dataset.secretaryJob,action:button.dataset.jobAction,
      selection:conversation.selection,status:button.dataset.jobStatus,
      ...(!conversation.nativeThreads?{turnId:button.dataset.jobTurn}:{queueVersion:Number(button.dataset.jobVersion)})});
    await refreshSecretary();
  });
});
