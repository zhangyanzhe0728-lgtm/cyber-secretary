'use strict';
let tab='feed',activity={jobs:{},tasks:[],events:[]},filter={source:'',sender:'',project:'',state:''};
let closedLimit=100;
const stateNames={...secretaryStatusNames,open:'未确认完成',confirmed:'已确认完成',ok:'调用成功',declined:'已拒绝',historical:'旧版已入队',queued:'已入队',held:'交付冲突',paused:'暂停接单',linked:'已关联',unmatched:'未匹配',dismissed:'已忽略',stopped:'已停止',waiting:'待确认',sent:'已发送',delivered:'已送达',success:'成功',unknown:'待核对',rejected:'被拒绝',interrupting:'中断请求已提交'};
const stateTag=s=>pill(stateNames[s]||s,['failed','uncertain','unknown','rejected','held'].includes(s)?'error':['sent','delivered','completed'].includes(s)?'ok':'');
function delivery(receipts=[]){
  if(!receipts.length)return '';
  const problems=receipts.filter(r=>!['sent','success','delivered'].includes(r.status));
  if(!problems.length)return pill('已发送 '+receipts.length+' 条','ok');
  const pending=problems.filter(r=>!r.reviewedAt);
  const show=pending.length?pending:problems;
  const label=show.some(r=>r.status==='unknown')?(pending.length?'发送待核对':'结果未知'):
    show.some(r=>r.errorCode==='430104')?'钉钉限流':'回复失败';
  const prefix=problems.length<receipts.length?'部分发送 · ':'';
  return pill(prefix+label+(pending.length?'':' · 已核对'),'error');
}
const taskBy=id=>activity.tasks.find(t=>t.taskId===id);
function taskLabel(t){
  if(t.taskStatus==='confirmed')return '已确认完成';
  return t.status==='completed'?'本轮结束，事项未完':stateNames[t.status]||t.status;
}
function taskBadge(t){
  return pill(taskLabel(t),t.taskStatus==='confirmed'?'ok':['failed','uncertain'].includes(t.status)?'error':'');
}
function taskConnection(t){
  return {connected:'秘书保持连接',released:'已释放会话',restoring:'等待恢复连接',pending:'等待创建会话'}[t.connection]||'待核对';
}
const messages=()=>[...secretaryMessages.values()];
function renderFilters(){
  $('#filters').hidden=tab==='feed'&&messages().every(j=>j.event.type==='owner.message')&&!Object.values(filter).some(Boolean);
  const sources=config.sources.map(s=>[s.id,s.name]);
  const values=k=>[...new Set([...Object.values(activity.jobs),...activity.tasks].map(s=>s[k]).filter(Boolean))].map(v=>[v,v]);
  const states=Object.entries(stateNames).filter(([k])=>!['ok','declined'].includes(k)&&(tab==='tasks'||!['open','confirmed'].includes(k)))
    .map(([k,v])=>[k,tab==='tasks'&&k==='completed'?'本轮结束':v]);
  const fields=[['source','全部来源',sources],['sender','全部人员',values('sender')],['project','全部项目',values('project')],['state','全部状态',states]];
  const html=fields.map(([k,label,options])=>`<select aria-label="${label}" data-filter="${k}">${option('',label)}${options.map(([id,t])=>option(id,t,filter[k])).join('')}</select>`).join('')+cmd('清除','clear','','quiet');
  if($('#filters').dataset.html!==html){$('#filters').innerHTML=html;$('#filters').dataset.html=html}
}
$('#filters').onchange=e=>{filter[e.target.dataset.filter]=e.target.value;applyFeed()};
actions.clear=()=>{filter={source:'',sender:'',project:'',state:''};applyFeed()};
$('#tabs').onclick=e=>{if(e.target.dataset.tab)switchTab(e.target.dataset.tab)};
function switchTab(next){
  tab=next;
  if(next!=='tasks'&&['open','confirmed'].includes(filter.state))filter.state='';
  for(const b of $('#tabs').children)b.classList.toggle('on',b.dataset.tab===tab);
  $('#other-feed').hidden=tab==='feed';$('#timeline').hidden=tab!=='feed';
  applyFeed();
  if(tab==='feed')$('#secretary-jobs article:not([hidden]):last-of-type')?.scrollIntoView({block:'end'});
  else window.scrollTo(0,0);
}
function matches(info,status){
  return (!filter.source||filter.source===info?.source)&&(!filter.project||filter.project===info?.project)&&(!filter.sender||filter.sender===info?.sender)&&
    (!filter.state||filter.state===status||filter.state===info?.status||info?.receipts?.some(r=>r.status===filter.state));
}
function applyFeed(){
  renderFilters();
  if(tab==='feed'){
    for(const job of messages()){
      const row=document.getElementById('secretary-turn-'+job.sequence);
      if(!row)continue;
      const meta=activity.jobs[job.id],task=taskBy(meta?.task);
      row.hidden=!matches(meta||{source:job.event.sourceId},job.status);
      let line=row.querySelector('.turn-info');
      if(!line){
        line=document.createElement('div');line.className='line turn-info';
        if(job.event.type==='owner.message')row.append(line);else row.prepend(line);
      }
      const round=task?.rounds.find(r=>r.id===meta?.job);
      const report=round&&Object.values(activity.jobs).find(x=>x.type==='agent.report'&&x.task===meta.task&&x.job===round.id);
      const warning=job.timeline?.some(t=>['failed','declined'].includes(t.status)&&isDelivery(t.tool));
      const queued=job.status==='pending';
      const control=queued?{queueVersion:job.queue_version}:
        job.status==='running'&&job.turn_id&&job.event.type!=='owner.message'?{provider:job.provider,turnId:job.turn_id}:null;
      const html=(job.event.type==='owner.message'?'':pill('秘书 · '+(stateNames[job.status]||job.status)))+
        (task?cmd('事项 · '+taskLabel(task),'task',task.taskId):'')+
        (delivery(meta?.receipts)||delivery(report?.receipts)||(warning?pill('回复失败','error'):''))
        +(job.event.type==='owner.message'&&!job.textOnly?'<button class="quiet" data-runtime data-job-id="'+esc(job.id)+'">执行配置</button>':'')
        +(job.event.type==='owner.message'?'':cmd('为什么没收到？','checkEvent',job.id,'quiet'))
        +cmd('查看链路','trace',job.id,'quiet')+(control?cmd(queued?'取消排队':'停止本轮','stop',JSON.stringify(['',job.id,control]),'danger'):'');
      if(line.dataset.html!==html){line.dataset.html=html;line.innerHTML=html}
    }
    return;
  }
  let html='';
  if(tab==='tasks'){
    html=activity.tasks.filter(t=>t.rounds.some(r=>matches({...activity.jobs[r.origin],project:t.project,status:t.taskStatus},t.status))||(!t.rounds.length&&matches(t,t.taskStatus))).map(t=>`<article class="sheet">
    <header><h2>${esc(t.title)}</h2>${taskBadge(t)}</header><footer><small>${esc(t.project||'独立目录')}　${t.rounds.length} 轮　${taskConnection(t)}　${friendly(t.rounds.at(-1)?.at)}</small>${cmd('查看事项','task',t.taskId)}</footer></article>`).join('');
    if(activity.moreClosed)html+=cmd('加载更早的已完成事项','moreClosed');
  }else{
    html=activity.events.filter(e=>matches({...activity.jobs[e.id],source:e.source},e.state)).map(e=>`<article class="logline">
    <div><strong>${esc(eventType(e.type)?.name||e.type)}</strong> · ${esc(sourceBy(e.source)?.name||e.source)}<small>${friendly(e.received)}　${e.revision?'v'+e.revision:'历史记录'}　${esc(activity.jobs[e.id]?.sender||'')}</small></div>
    ${e.roleConflict?pill('待分配','warn'):stateTag(e.state)}${activity.jobs[e.id]?stateTag(activity.jobs[e.id].status):''}${delivery(activity.jobs[e.id]?.receipts)}${cmd('查看链路','trace',e.id)}</article>`).join('');
    html=`<p class="muted">最近 500 条接收记录 · 明细保留 90 天。未收件时请检查来源连接与接收范围。</p>`+(html||empty('暂无匹配的收件记录'));
  }
  if($('#other-feed').dataset.html!==html){$('#other-feed').dataset.html=html;$('#other-feed').innerHTML=html||empty('暂无相关事项')}
}
actions.moreClosed=async()=>{closedLimit+=100;await updateActivity()};
async function updateActivity(){
  activity=await ws('activity',{closedLimit});
  applyFeed();
}
$('#inbox').onclick=()=>actions.showAttention();
actions.sourceLog=id=>{navigate('secretary-chat');filter={source:id};switchTab('log')};
function receiptList(j,id){
  if(!j?.receipts?.length)return '<small>暂无发送回执</small>';
  const last=j.receipts.at(-1);
  const canRetry=j.type==='agent.report'&&['completed','failed'].includes(j.status)&&!j.receipts.some(r=>r.status==='unknown')&&
    !last.historical&&last.requestKey?.startsWith('origin:')&&['rejected','failed'].includes(last.status);
  const check=j.receiptVersion?cmd('我已核对，不再提醒','acknowledgeDelivery',JSON.stringify([id,j.receiptVersion]),'quiet'):'';
  return `<div class="box">${delivery(j.receipts)}${j.receipts.map((r,i)=>`<p>${r.historical?'历史明细已清理':'第 '+(i+1)+' 条'}　${r.status==='unknown'&&r.reviewedAt?pill('结果未知','error'):stateTag(r.status)}${r.reviewedAt?' · 已核对':''}${r.atAll?' · @所有人':''}　${esc(r.error||r.notice||r.messageId||'')}${r.errorCode==='430104'&&r.notice?`<br><small>${esc(r.notice)}</small>`:''}</p>`).join('')}
    ${canRetry?cmd('重试未发送的回复','retryDelivery',id):''}${check}</div>`;
}
actions.acknowledgeDelivery=async key=>{
  const [id,version]=JSON.parse(key);
  if(!confirm('已核对这组交付记录？只关闭本次交付提醒，原始结果会保留。不会重新发送或结束任务。'))return;
  await ws('acknowledgeDelivery',{id,version});
  await refreshAttention(true);
  await updateActivity();
  await actions.trace(id);
};
actions.task=async id=>{
  const row=taskBy(id);
  const t={...row,...await ws('taskDetail',{taskId:id})};
  const key=JSON.stringify({taskId:id,cycle:t.cycle,threadId:t.threadId,jobId:t.jobId});
  const confirmed=t.completion;
  const ready=['completed','stopped','skipped'].includes(t.status);
  const management=confirmed?
    `<p>${esc(friendly(confirmed.confirmedAt))} · ${confirmed.confirmedBy==='owner'?'本人确认':'直接发起方确认'}</p><p>${esc(confirmed.reason)}</p>
      ${t.threadId?cmd('重新接管原会话','reopenTask',key):''}`:
    `<p>${ready?'本轮已结束。还有问题或需要等反馈时，保留此事项即可。':'本轮尚未核实结束。处理完在途任务和待确认请求后，再核对整项是否完成。'}</p>
      ${t.connection==='restoring'?'原会话如被其他客户端占用，请先在那里关闭。工作台会自动重试。 ':''}
      ${ready?cmd('确认完成并释放会话','confirmTask',key):''}`;
  const references = linkedRecords(t);
  const rounds=t.rounds.map((r,i)=>{
    const j=activity.jobs[r.origin];
    const control=r.status==='pending'?{queueVersion:r.queueVersion}:
      r.status==='running'&&r.turnId?{turnId:r.turnId}:null;
    const reports=Object.entries(activity.jobs).filter(([,v])=>v.type==='agent.report'&&v.task===id&&v.job===r.id);
    return `<div class="box"><div class="line"><h3>第 ${i+1} 轮</h3>${r.status==='completed'?pill('本轮结束'):stateTag(r.status)}<small>${friendly(r.at)}</small></div>
    ${j?.conversation?'<small>'+esc(j.conversation)+'</small> ':''}${r.origin?cmd('原消息 · '+(j?.sender||j?.conversation||'查看'),'trace',r.origin)+cmd('为什么没收到？','checkEvent',r.origin,'quiet'):'旧记录未保存原消息'}
    ${control?cmd('停止本轮','stop',JSON.stringify([id,r.id,control]),'danger'):''}
    ${(t.reports||[]).filter(p=>p.job===r.id&&!activity.jobs[p.id]).map(p=>cmd('回报 · '+(stateNames[p.state]||p.state),'trace',p.id)).join('')}${reports.map(([key,x])=>`<div>${cmd('子任务回报','trace',key)}　秘书 ${stateTag(x.status)}${receiptList(x,key)}</div>`).join('')||'<small>暂无投递到秘书的回报</small>'}</div>`;
  }).join('');
  panel('事项详情',`<h2>${esc(t.title)}</h2><p>${esc(t.error||'')}</p><div class="line">${taskBadge(t)} ${pill(t.project||'独立工作目录')} ${pill(taskConnection(t))}
  ${t.threadId&&nativeProvider(t.provider)?`<a href="codex://threads/${encodeURIComponent(t.threadId)}">在 Codex 中打开 ↗</a>`:''}
  ${cmd('刷新状态','task',id,'quiet')}</div>
  ${t.requests?.some(request=>request.revoked)?'<p class="notice warn">本事项有操作的授权已变更，请回到 '+esc(providerLabel(t.provider))+' 的待确认请求中拒绝该操作。</p>':''}
  ${t.result?`<details class="latest-task-result"><summary>查看最新一轮结果</summary><pre>${esc(t.result)}</pre></details>`:''}
  <div class="box task-control">${management}</div>
  ${references.length?'<h3>关联记录</h3>'+references.map(path=>cmd(path,'record',path)).join(''):''}`+rounds);
};
async function changeTask(op,key){
  const done=op==='confirmTask', binding=JSON.parse(key);
  if(!confirm(done?'已核对最新结果，确认整项结束并释放会话？历史会保留，今后可以重新接管。':
    '重新接管原会话并维持连接？不会重新执行已经处理过的轮次。'))return;
  await ws(op,binding);
  await updateActivity();
  await actions.task(binding.taskId);
  toast(done?'已确认完成，原会话已释放':'已请求重新接管，正在核对连接');
}
actions.confirmTask=key=>changeTask('confirmTask',key);
actions.reopenTask=key=>changeTask('reopenTask',key);
actions.trace=async id=>{
  const d=await ws('trace',{id}),row=d.event||activity.events.find(e=>e.id===id);
  const j=d.job?{...activity.jobs[id],...d.job}:activity.jobs[id];
  const msg=messages().find(m=>m.id===id);
  panel('事件链路',`<p>${esc(sourceBy(row?.source||j?.source)?.name)}　${esc(j?.sender||'')}　${friendly(row?.received||j?.at)}</p>
    <small>${esc(id)}</small>
    ${(d.letters||[]).map(m=>cmd('站内信 · '+m.title,'mailLink',m.id,'quiet')).join('')}
    <div class="line">${row?.revision?(row.roleConflict?pill('待分配','warn'):stateTag(row.state))+pill('收件 v'+row.revision):pill('历史记录 · 无匹配快照')}${j?.status?pill('秘书 · '+stateNames[j.status]):''}${taskBy(j?.task)?cmd('关联事项','task',j.task):''}
    ${row?.origin?`<span data-event-role="${esc(row.originRoleId)}">${cmd('查看关联来源','mailTrace',row.origin)}</span>`:''}${row?.revision?cmd('核对交付','checkEvent',id):''}</div>
    ${row?.roleConflict?cmd('分配本次事项','teamResolve',id,'primary'):
      row?.state==='held'?`<p class="notice warn">多条订阅的外发范围冲突。仅内部处理将禁用本次对外回复。</p>${cmd('仅内部处理','resolve',JSON.stringify([id,'internal']))}${cmd('忽略','resolve',JSON.stringify([id,'dismiss']))}`:''}
    ${row?.state==='failed'?esc(row.error)+(j?.receipts?.some(r=>r.status==='unknown')?'':cmd('重试入队','resolve',JSON.stringify([id,'retry']))):''}
    ${msg||row?.data?`<details ${row?.roleConflict?'open':''}><summary>原始内容</summary>${pretty({...msg?.event.data,...row?.data,raw:undefined})}</details>`:''}
    <h3>匹配与投递</h3>${row?.revision?traceMarkup(d.trace):'<small>旧版未保存匹配快照</small>'}
    <h3>实际读取的规则</h3>${d.lookups.map(l=>`<details><summary>v${l.revision} · ${esc(l.value.type)} · ${friendly(l.at+'Z')}</summary>${pretty(l.value)}</details>`).join('')||'<small>无查询记录</small>'}
    <h3>工具调用</h3>${d.calls.map(c=>`<p>${esc(c.name)}　${stateTag(c.state)}　${esc(c.detail)}</p>`).join('')||'<small>无调用记录</small>'}
    <h3>交付回执</h3>${receiptList(j,id)}`);
};
actions.retryDelivery=async id=>{
  const receipt=activity.jobs[id]?.receipts?.at(-1);
  if(receipt?.retryAt>Date.now()/1000)return toast(receipt.notice);
  if(!confirm('已核对原会话没有收到这条消息？将按原目标、原文和原去重标识重试。'))return;
  await ws('retryDelivery',{id});await updateActivity();await actions.trace(id);
};
actions.resolve=async key=>{
  const [id,action]=JSON.parse(key),receipt=await ws('resolve',{id,action});
  $('#panel').close();
  if(receipt.result==='paused')toast('已改为仅内部处理，等待秘书恢复接单。');
  await updateActivity();
};
actions.stop=async key=>{
  const [task,id,control]=JSON.parse(key),related=activity.tasks.filter(t=>t.rounds.some(r=>r.origin===id));
  const question=control?.queueVersion!=null?'取消这条排队中的消息？':'停止指定轮次？已完成的外部操作无法撤销。';
  if(!confirm(question+(related.length?'以下子任务需单独停止。\n'+related.map(t=>t.title).join('\n'):'')))return;
  const res=await ws('stop',task?{task,id,...control}:{id,...control});
  $('#panel').close();toast(stateNames[res.status]);await updateActivity();
};

function displayInput(job,text){
  const d=job.event.data;
  if(inputRenderers.has(job.event.type))return inputRenderers.get(job.event.type)(d,text);
  const quote=d.quote?.content||d.quote?.text;
  const format=(content,messageId)=>esc(content).replace(/\[图片消息\]\(mediaId=([^\s()]+)\)/g,(_,mediaId)=>cmd('查看图片','image',JSON.stringify([job.id,messageId,mediaId])));
  return (quote?`<blockquote>${format(typeof quote==='string'?quote:JSON.stringify(quote),d.replyToMessageId||d.quote?.message_id||d.quote?.messageId)}</blockquote>`:'')+format(text,d.messageId);
}
actions.image=async key=>{
  const [id,messageId,mediaId]=JSON.parse(key);panel('消息图片','正在读取原图…');
  try{
    const img=await ws('image',{id,messageId,mediaId});
    const node=new Image();node.alt='钉钉原图';node.src='data:'+img.mimeType+';base64,'+img.data;$('#panel-body').replaceChildren(node);
  }catch(err){$('#panel-body').textContent='图片不可用 · '+err.message}
};
function requestDetails(request){
  const p=request.params;
  return `<h3>${request.method.includes('UserInput')?'业务提问':'本次操作确认'}</h3><p>${esc(p.reason||p.command||p.cwd||'')}</p>
  ${p.reason&&p.command?`<pre>${esc(p.command)}</pre>`:''}${p.permissions?pretty(p.permissions):''}<details><summary>请求详情</summary>${pretty(p)}</details>`;
}
