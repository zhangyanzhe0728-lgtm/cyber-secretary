'use strict';
let draft=null,subFilter={source:'',type:''},subBack=null;
const policies={ask:'按次确认',origin:'引用回复原群',internal:'仅内部处理',group:'预授权指定群通知',self:'仅通知钉钉本人'};
const noticeTool='ext_local_group_notice';
const selfNoticeTool='ext_local_self_notice';
const caseTools={ext_local_read_case:'核对当前事项',ext_local_update_case:'更新本人站内信'};
function caseApproval(sub,name){
  return sub.autoTools?.includes(name)?'自动':'按次确认';
}
function caseAuthorizations(sub){
  return sub.tools.map(name=>caseTools[name]+' · '+caseApproval(sub,name)).join('，');
}
function selfLabel(t){
  const account=config.dingtalk.accounts.find(a=>a.id===t?.accountId&&a.profile===t.profile);
  return account?account.name+' → 我（本人单聊）':'未绑定有效本人账号';
}
function noticeTargets(){
  return config.sources.filter(s=>s.kind==='dingtalk').flatMap(s=>{
    const a=config.dingtalk.accounts.find(a=>a.id===s.config.accountId);
    return s.config.conversations.filter(c=>c.type==='group').map(c=>({
      label:a.name+' → '+c.name,sourceId:s.id,accountId:a.id,profile:a.profile,conversationId:c.id
    }));
  });
}
function targetIndex(t,targets){
  return targets.findIndex(x=>['sourceId','accountId','profile','conversationId'].every(k=>x[k]===t?.[k]));
}
function noticeLabel(t){
  const targets=noticeTargets();
  const reporter=config.agentTools.find(a=>a.name===t?.reportAgent);
  return (targets[targetIndex(t,targets)]?.label||'未绑定有效群聊')+(t?.atAll?' · @所有人':'')+
    (t?.reportAgent?' · 等待 '+(reporter?.displayName||t.reportAgent)+' 回报':'');
}
function matchDescription(path,v){
  if(v?.op==='between')return {how:'介于',text:v.min+' 至 '+v.max};
  if(path==='data.content'){
    if(v?.op==='regex')return {how:'符合正则',text:v.pattern};
    if(['contains_any','contains_all'].includes(v?.op)&&Array.isArray(v.keywords))
      return {how:v.op==='contains_any'?'包含任一':'同时包含',text:v.keywords.join('、')};
  }
  return {how:'等于',text:JSON.stringify(v)};
}
// 使用收件时实际选中的订阅，不能从当前配置或信件中的来源名称反推。
function eventSubscription(event,id,roleId){
  if(!event?.revision||!event.source||!event.type||!roleId||event.roleId!==roleId||
      ['historical','expired'].includes(event.state)||!Array.isArray(event.matches)||!event.matches.includes(id))
    throw Error('原事件的订阅或负责秘书缺少可核对的记录。');
  return {id,source:event.source,type:event.type};
}
// 重绘时重新核对当前配置。分工已更新、配置尚未同步时，不能继续操作旧规则。
function linkedSubscriptions({refs,roleId,revision}){
  if(revision>config.revision)return {list:[],stale:true,issue:dirty.size?
    '配置已变化，请先处理未保存的配置，再核对原订阅。':'配置已变化，请重新核对原订阅。'};
  const list=[],issues=new Set();
  for(const ref of refs){
    const s=subBy(ref.id);
    if(!s)issues.add('原订阅已删除或不可用。');
    else if(!team.current(roleId)||team.owner(s.id)!==roleId)issues.add('原订阅的负责秘书已变更。');
    else if(s.match.type==='owner.message'||ref.source!==s.match.sourceId||ref.type!==s.match.type)
      issues.add('原订阅的来源或事件已变化。');
    else list.push(s);
  }
  return {list,issue:[...issues].join('')};
}
async function locateSubscriptions(view,refs,roleId,active,mailId){
  const state=await team.refresh(true);
  if(!active())return false;
  if(state.revision!==config.revision){
    if(dirty.size)throw Error('请先处理未保存的配置，再同步最新订阅。');
    await team.reloadConfiguration();
    if(!active())return false;
    if(state.revision!==config.revision)throw Error('配置已变化，请重新核对原订阅。');
  }
  const link={refs,roleId,revision:state.revision}, {list,issue}=linkedSubscriptions(link);
  if(!list.length)throw Error(issue||'找不到关联的订阅。');
  $('#panel').close();
  filterBy(view,{link},mailId);
  $('#subscription-list [data-linked-sub]')?.focus({preventScroll:true});
  return true;
}
function renderSubscriptions(){
  $('#subscription-count').textContent=config.subscriptions.length;
  const linked=subFilter.link&&linkedSubscriptions(subFilter.link);
  const list=linked?.list||config.subscriptions.filter(s=>(!subFilter.source||subFilter.source===s.match.sourceId)&&(!subFilter.type||s.match.type===subFilter.type)&&
    (!subFilter.roleId||s.match.type!=='owner.message'&&team.owner(s.id)===subFilter.roleId));
  $('#subscription-total').textContent=list.length;
  const back=subBack?.mailId?'← 返回原信':subBack?.v==='secretary-chat'?'← 返回会话':'← 返回';
  const filters=linked?pill(subBack?.mailId?'原信对应的订阅':'关联订阅','info')+
    (linked.stale?cmd('重新核对','refreshLinked','','quiet'):cmd('查看全部订阅','allSubs','','quiet')):
    `<select aria-label="筛选来源" id="ss">${option('','全部来源')}${config.sources.map(s=>option(s.id,s.name,subFilter.source)).join('')}</select>
    <select aria-label="筛选事件" id="st">${option('','全部类型')}${eventTypes.filter(t=>config.sources.some(s=>supportsEvent(s,t))||config.subscriptions.some(s=>s.match.type===t.type)).map(t=>option(t.type,t.name,subFilter.type)).join('')}</select>`;
  $('#sub-filter').innerHTML=(subBack?cmd(back,'backSub'):'')+filters+(draft?cmd('继续编辑草稿','draft','subscriptions'):'')+
    (linked?.issue?`<span role="status">${esc(linked.issue)}</span>`:'');
  if(!linked){
    $('#ss').onchange=e=>{subFilter.source=e.target.value;renderSubscriptions()};
    $('#st').onchange=e=>{subFilter.type=e.target.value;renderSubscriptions()};
  }
  if(!linked&&team.multiple()){
    $('#sub-filter').insertAdjacentHTML('beforeend',`<select id="sub-role" aria-label="按负责秘书筛选">${team.options(subFilter.roleId||'',true)}</select>`);
    $('#sub-role').onchange=e=>{subFilter.roleId=e.target.value;renderSubscriptions()};
  }
  $('#subscription-list').innerHTML=list.map(s=>{
    const m=s.match,groups=asGroups(m);
    if(m.type==='owner.message')return `<article class="sheet"><header><div>
      <h2>${esc(s.name)}　${pill('内置')}</h2><small>本人对话　→　本人发来消息</small></div>
      <div class="line">${cmd('去对话','goChat')}${cmd('最近事件','sourceLog',m.sourceId)}</div></header>
      <p>只在你从秘书会话发送消息时触发。可以问答、澄清需求和试配方案。配置改动由本人在会话中确认后生效。</p></article>`;
    const source=sourceBy(m.sourceId);
    const role=team.owner(s.id);
    const assign=team.multiple()?cmd('负责秘书 · '+team.name(role)+(team.current(role)?.paused?' · 暂停接单':'')+' ›','teamAssign',s.id,'team-keeper'):'';
    const schedule=source?.kind==='timer'?`<small>${esc(schedules.summary(source.config))}</small>`:'';
    const enabled=schedule&&s.enabled?`<span data-timer-id="${esc(source.id)}" class="badge ok">${schedules.subscriptionState(source)}</span>`:pill(s.enabled?'已启用':'已停用',s.enabled?'ok':'');
    const marker=linked?`data-linked-sub="${esc(s.id)}" tabindex="-1" ${list.length===1?'aria-current="true"':''}`:'';
    return `<article class="sheet" ${marker}><header><div><h2>${esc(s.name||s.id)}　${enabled}</h2><small>${esc(source?.name)}　→　${esc(eventType(m.type)?.name)}</small>${schedule}</div>
    <div class="line">${assign}<button type="button" class="delivery-toggle" data-op="checkSub" data-key="${esc(s.id)}" aria-expanded="false">为什么没收到？</button>${cmd('编辑','editSub',s.id)}${cmd('试配','testSub',s.id)}${cmd('复制','copySub',s.id)}</div></header>
    <section class="delivery-check" aria-label="核对收件和交付" hidden></section>
    <div class="columns"><div><small>匹配条件</small>${groups.length?groups.map(g=>esc(g.rows.map(r=>
      (eventType(m.type).fields.find(f=>f.path===r.path)?.name||r.path)+' '+matchDescription(r.path,r.value).text
    ).join(g.mode==='all'?' 且 ':' 或 '))).join('<br>且 '):'接收该来源的全部此类事件'}</div>
    <div><small>业务规则 · ${s.rules?.length||0} 组</small>${esc(s.rules?.map(g=>g.title).join(' · ')||'遵循事件通用规则')}</div>
    <div><small>工具与交付</small>${esc(s.caseBinding?caseAuthorizations(s):s.tools?.join('、')||'会话可用工具')} · ${esc(policies[s.delivery||'ask'])}
    ${s.caseBinding?caseLogs(s.caseBinding)+caseScope(s.caseBinding):''}
    ${s.autoTools?.includes('send_inbox_message')?'<br>'+pill('站内信可自动发送'):''}
    ${s.groupTarget?'<br>'+pill(noticeLabel(s.groupTarget)):''}
    ${s.selfTarget?'<br>'+pill(selfLabel(s.selfTarget)):''}
    ${s.grants?.length?'<br>'+pill([...new Set(s.grants.map(g=>g.tool))].join('、')+' 原群预授权')+' · '+(s.replyMode==='single'?'合并为一条':'逐条发送'):''}</div></div>
    <footer><small>${esc(s.id)} ${cmd('复制标识','copy',s.id,'quiet')} ${cmd('配置历史','history','','quiet')}</small><div class="line">${cmd(s.enabled?'停用':'启用','toggleSub',s.id)}
    <button class="danger" data-delete-subscription="${esc(s.id)}">删除</button></div></footer></article>`;
  }).join('')||empty('当前范围内暂无订阅')+(subFilter.roleId?cmd('从全部订阅中分配','teamRules'):'');
}
actions.history=()=>$('#history-link').click();
function filterBy(v,filter,mailId){
  subBack={v,filter:subFilter.link?{}:subFilter,mailId};
  subFilter=filter;navigate('subscriptions');
}
actions.allSubs=()=>{subFilter={};renderSubscriptions()};
actions.refreshLinked=()=>team.refresh(true);
$('nav [data-view="subscriptions"]').addEventListener('click',()=>{
  if(subFilter.link){subBack=null;actions.allSubs()}
});
actions.related=id=>filterBy('sources',{source:id});
actions.byType=type=>filterBy('event-types',{type});
actions.backSub=()=>{
  const back=subBack;
  if(back.mailId&&actions.mailLink(back.mailId,null,true)===false)return;
  subBack=null;subFilter=back.filter;renderSubscriptions();
  if(!back.mailId)navigate(back.v);
};
function asGroups(match){
  const flat=Object.entries(match).filter(([k])=>!['sourceId','type','$groups'].includes(k)).map(([path,value])=>({path,value}));
  return structuredClone([...(flat.length?[{mode:'all',rows:flat}]:[]),...(match.$groups||[])]);
}
function exampleChat(chats,actor,groups){
  // 会话和成员必须来自同一接收范围。保留条件组，不能把两个「任选」分支拼到一起。
  const fields=['data.conversation.id','data.conversation.name','data.conversation.type',actor];
  const checks=groups.flatMap(group=>{
    const any=group.mode==='any',rows=group.rows.filter(r=>fields.includes(r.path)&&r.value);
    if(!rows.length||(any&&rows.length<group.rows.length))return [];
    return [{any,rows}];
  });
  const people=groups.flatMap(g=>g.rows.filter(r=>r.path===actor&&r.value).map(r=>r.value));
  for(const chat of chats){
    const members=chat.senders?.length?chat.senders.map(s=>s.id):people.length?people:[null];
    for(const person of members){
      const values=[chat.id,chat.name||chat.id,chat.type,person];
      const fits=r=>values[fields.indexOf(r.path)]===r.value;
      if(checks.every(g=>g.any?g.rows.some(fits):g.rows.every(fits)))return {chat,person};
    }
  }
  return {chat:chats[0],person:chats[0]?.senders?.[0]?.id};
}
async function timerSlot(source){
  const result=await ws('timerSample',{sourceId:source.id,revision:config.revision});
  return result.slot;
}
function example(type,source,groups=[],slot){
  const chats=eligibleChats(source,eventType(type));
  const actor=type==='dingtalk.message.reaction'?'data.operator.id':'data.sender.id';
  const {chat:c,person}=exampleChat(chats,actor,groups);
  const data=type==='dingtalk.message.received'?{conversation:c?{type:c.type,name:c.name||c.id,id:c.id}:{type:'group',id:'sample',name:'示例群'},messageId:'example',sender:{id:person||'sample',name:'示例成员'},content:[{type:'text',text:'请整理今天的会议纪要和会议总结'}]}:
    type==='dingtalk.message.reaction'?{
      conversation:{type:'group',name:c?.name||c?.id||'示例群',id:c?.id||'sample'},messageId:'response',
      operator:{id:person||'member',name:'回应人'},sender:{id:'author',name:'消息作者'},
      operation:'add',reactionName:'OK',reactionText:'👌',originEventId:'sample-root',
      reply:{requestKey:'reply:sample-root',requestPrefix:'reply',originalSenderId:'member',replyToMessageId:'original',
        sentAt:new Date(Date.now()-15000).toISOString(),elapsedSeconds:15},raw:{}}:
    type==='agent.report'?{tool:config.agentTools[0]?.name||'example',project:config.agentTools[0]?.projects[0]?.id||'',result:'示例结果'}:
    type==='timer.tick'?{schedule:source?.name,zone:source?.config.zone,slot}:
    type==='owner.message'?{text:'帮我把刚才的讨论整理成三条要点。'}:
    type==='inbox.responded'?{messageId:'example',responseId:'reply',originEventId:'origin',originSubscriptionId:'example',caseKey:'case',title:'事项反馈',purpose:'example',action:'reply',text:'已处理',choice:'',attachmentId:'',draftId:'',confirmationId:''}:
    Object.fromEntries((eventType(type)?.fields||[]).filter(f=>f.path.startsWith('data.')).map(f=>[f.path.slice(5),source?.config?.[f.path.slice(5)]||f.name]));
  const at=slot||new Date().toISOString();
  return {id:'sample',type,sourceId:source?.id||'',occurredAt:at,receivedAt:at,data};
}
function subscriptionExample(d,positive=true){
  const e=example(d.match.type,sourceBy(d.match.sourceId),d.groups,d.sampleSlot);
  const reaction=d.match.type==='dingtalk.message.reaction';
  const actor=reaction?'data.operator.id':'data.sender.id';
  const used=new Set();
  for(const group of d.groups||[]){
    for(const {path,value} of group.rows){
      if(used.has(path)||!path.startsWith('data.'))continue;
      const parts=path.split('.'),key=parts.pop();
      const parent=parts.reduce((obj,k)=>obj&&Object.hasOwn(obj,k)?obj[k]:null,e);
      if(!parent||!Object.hasOwn(parent,key))continue;
      const actual=parent[key];
      if(group.mode==='any'&&value!==actual&&
         (path.startsWith('data.conversation.')||path===actor))continue;
      if(value?.op==='between'){
        parent[key]=Math.min(value.max,Math.max(value.min,actual));
      }else if(typeof value==='number'||typeof value==='string'&&value){
        parent[key]=value;
      }else continue;
      used.add(path);
    }
  }
  if(reaction){
    const data=e.data;
    data.reply.requestKey=data.reply.requestPrefix+':'+data.originEventId;
    data.reply.sentAt=new Date(Date.parse(e.occurredAt)-data.reply.elapsedSeconds*1000).toISOString();
  }
  if(!positive){
    // 只改来源即可构造明确的反例，不伪造实际接收范围之外的会话成员。
    e.sourceId='other-sample';
    while(config.sources.some(s=>s.id===e.sourceId))e.sourceId+='-other';
  }
  return e;
}
function changeSource(id,type){
  type=type||eventTypes.find(t=>supportsEvent(sourceBy(id),t))?.type;
  const key=JSON.stringify([id,type]);
  draft.sections[key]??={match:{sourceId:id,type},groups:[],rules:[],tools:[],grants:[],delivery:eventType(type)?.restricted?'internal':'ask',replyMode:'single'};
  draft.current=draft.sections[key];draft.sample=null;draft.autoSample=true;draft.test=null;
}
function subscriptionInputs(){
  // 样本取自来源，打开试配本身没有修改订阅。
  const {sampleSlot,sampleRevision,...fields}=draft.current;
  return JSON.stringify([draft.name,draft.noticePerEvent,fields]);
}
function begin(id,source,copy=false,step=0){
  if(draft&&!confirm('替换当前未保存的订阅草稿？'))return;
  const s=id?structuredClone(subBy(id)):null;
  draft={original:JSON.stringify(s),id:copy||!s?newId('sub'):s.id, name:s?(s.name||s.id)+(copy?' · 副本':''):'',step,revision:config.revision,
    enabled:!copy&&!!s?.enabled,sections:{},existing:!!s&&!copy};
  const chosen=s?.match.sourceId||source||subFilter.source;
  changeSource(chosen&&sourceBy(chosen)?.kind!=='owner-chat'?chosen:config.sources.find(x=>x.kind!=='owner-chat')?.id,s?.match.type);
  if(s?.groupTarget&&!copy)draft.current.groupTarget=s.groupTarget;
  if(s?.selfTarget&&!copy)draft.current.selfTarget=s.selfTarget;
  if(s)Object.assign(draft.current,{groups:asGroups(s.match),rules:s.rules||[],tools:s.tools||[],grants:copy?[]:s.grants||[],delivery:eventType(s.match.type)?.restricted?'internal':copy?'ask':s.delivery||'ask',replyMode:s.replyMode||(s.delivery==='origin'||s.grants?.length?'parts':'single')});
  if(!copy&&s?.autoTools?.includes('send_inbox_message'))draft.current.autoInbox=true;
  if(!copy&&s?.noticePerEvent)draft.noticePerEvent=true;
  if(!copy&&s?.caseBinding)Object.assign(draft.current,{caseBinding:s.caseBinding,autoTools:s.autoTools||[],revokeLogs:false});
  if(copy)draft.current.tools=draft.current.tools.filter(t=>t!==selfNoticeTool&&t!==noticeTool&&!Object.hasOwn(caseTools,t));
  if(draft.existing)draft.initialInputs=subscriptionInputs();
  markDirty('subscriptions');openWizard();
}
actions.editSub=id=>begin(id);actions.copySub=id=>begin(id,null,true);actions.testSub=id=>begin(id,null,false,3);
actions.caseAccess=id=>{if(subBy(id)?.caseBinding)begin(id,null,false,2)};
actions.newSub=id=>begin(null,id);
actions.toggleSub=async id=>{
  if(!subBy(id).enabled){begin(id,null,false,3);return}
  const next=structuredClone(config);next.subscriptions.find(s=>s.id===id).enabled=false;
  await save(next);
};
$('#add-subscription').onclick=()=>draft?openWizard():begin();
function stepOne(d,source){
  return `<label>订阅名称<input id="subname" value="${esc(draft.name)}" required placeholder="例如 研发群会议纪要"></label>
  <div class="form-grid"><label>事件源<select id="origin" ${d.caseBinding?'disabled':''}>${config.sources.filter(s=>s.kind!=='owner-chat').map(s=>option(s.id,s.name+' · '+s.id,d.match.sourceId)).join('')}</select></label>
  <label>事件类型<select id="etype" ${d.caseBinding?'disabled':''}>${eventTypes.filter(t=>supportsEvent(source,t)||t.type===d.match.type).map(t=>option(t.type,t.name,d.match.type)).join('')}</select></label></div>
  <div class="line">${d.caseBinding?'如需更换来源或事件，请回到秘书会话重新核对授权。':cmd('＋ 添加来源','supplement','sources')}<small>${esc(draft.id)}</small></div>
  ${scopeNotice(d,source)}`;
}
function scopeNotice(d,s){
  const scope=eligibleChats(s,eventType(d.match.type)).map(c=>(c.name||c.id)+(c.onlyAtMe?' · 仅 @我':'')+(c.senders?.length?' · '+c.senders.length+' 人':'')).join('、')||s?.name;
  return `<p class="notice ${d.groups.length?'':'warn'}">${d.groups.length?'接收范围':'无附加条件，将接收以下范围的全部同类事件'}　${esc(scope)}</p>`;
}
function rowEditor(d,row,i,j){
  const fields=eventType(d.match.type).fields.filter(f=>f.matchable&&!f.path.includes('[]'));
  const field=fields.find(f=>f.path===row.path);
  const v=row.value,path=row.path,source=sourceBy(d.match.sourceId);
  const member=source.kind==='dingtalk'&&['data.sender.id','data.operator.id','data.reply.originalSenderId'].includes(path);
  let editor='';
  const choices=path==='data.conversation.id'?eligibleChats(source,eventType(d.match.type)).map(c=>[c.id,c.name||c.id]):
    path==='data.originSubscriptionId'?config.subscriptions.filter(t=>!['inbox.responded','owner.message'].includes(t.match.type)).map(t=>[t.id,t.name||t.id]):
    path==='data.tool'?config.agentTools.map(t=>[t.name,t.displayName]):path==='data.project'&&source.kind==='agent-tools'?[...new Set(config.agentTools.flatMap(t=>t.projects.map(p=>p.id)))].map(t=>[t,t]):
    (field?.values||[]).map(t=>[t,t]);
  if(field?.kind==='array'&&path==='data.content'&&['contains_any','contains_all','regex'].includes(v?.op)){
    editor=`<select aria-label="匹配模式" data-bind="op">${Object.entries({contains_any:'包含任一',contains_all:'全部包含',regex:'正则表达式',json:'高级 JSON'}).map(([k,l])=>option(k,l,v.op)).join('')}</select>`;
    editor+=v.op==='regex'?`<input aria-label="正则表达式" data-bind="pattern" value="${esc(v.pattern)}" placeholder="例如 纪要|会议总结" required>`:
      `<div><input data-bind="words" aria-label="关键词" value="${esc(v.keywords.join('，'))}" placeholder="逗号分隔多个关键词" required><div class="tokens">${v.keywords.map(x=>pill(x)).join('')}</div></div>`;
  }else if(field?.kind==='number'){
    const between=v?.op==='between',mode=between?'between':'equal';
    editor='<select aria-label="数值匹配" data-bind="numeric">'+option('equal','等于',mode)+option('between','区间（含边界）',mode)+'</select>';
    const number=(key,title,x)=>'<input aria-label="'+title+'" placeholder="'+title+'" type="number" step="any" data-bind="'+key+'" value="'+esc(x)+'" required>';
    editor+=between?number('min','最小值',v.min)+number('max','最大值',v.max):number('value','期望值',v);
  }else if(choices.length){
    editor=`<select data-bind="value" aria-label="匹配值">${option('','请选择',v)}${choices.map(([id,label])=>option(id,label,v)).join('')}${v&&!choices.some(x=>x[0]===v)?option(v,v,v):''}</select>`;
  }else if(field?.kind==='object'||field?.kind==='array'){
    editor=(field.kind==='array'&&path==='data.content'?`<select aria-label="匹配模式" data-bind="op"><option value="json">高级 JSON</option><option value="contains_any">包含任一</option><option value="contains_all">全部包含</option><option value="regex">正则表达式</option></select>`:'')+`<details open><summary>高级 JSON</summary><textarea aria-label="JSON" data-bind="json">${esc(JSON.stringify(v))}</textarea></details>`;
  }else{
    editor=`<input aria-label="期望值" data-bind="value" value="${esc(v)}" required placeholder="${member?'成员 ID 或选择成员':'期望值'}">`+
      (member?cmd('搜索成员','members',i+','+j):'');
  }
  return `<div class="clause" data-i="${i}" data-j="${j}"><select aria-label="条件字段" data-bind="field">${fields.map(f=>option(f.path,f.name,path)).join('')}</select>${editor}${cmd('移除','removeRow',i+','+j,'quiet')}</div>`;
}
function stepTwo(d){
  const filters=d.caseBinding?.originSubscriptionId?`<h3>匹配条件</h3>
    <p>仅处理原事项的本人反馈。${esc(setupConditions(JSON.parse(draft.original).match))}</p>`:
    `<div class="line"><h3>匹配条件</h3>${cmd('＋ 添加条件组','group')}</div>
    ${d.groups.map((g,i)=>`${i?'<small>且</small>':''}<div class="box"><div class="line"><select aria-label="组内条件" data-mode="${i}">${option('all','全部满足',g.mode)}${option('any','满足任一',g.mode)}</select>${cmd('＋ 添加条件','row',i)}</div>${g.rows.map((row,j)=>rowEditor(d,row,i,j)).join('')}</div>`).join('')||scopeNotice(d,sourceBy(d.match.sourceId))}`;
  return `${filters}
  <div class="line"><h3>业务规则</h3>${cmd('＋ 添加规则组','rule')}</div>
  ${d.rules.map((g,i)=>`<div class="box"><div class="line"><input required aria-label="规则标题" data-title="${i}" placeholder="规则标题" value="${esc(g.title)}">${cmd('上移','up',i)}${cmd('复制','clone',i)}${cmd('删除','delRule',i)}</div>
  <textarea required aria-label="规则正文" data-lines="${i}" rows="5" placeholder="每行一条，写明受托人、执行要求与回报方式">${esc(g.rules.join('\n'))}</textarea></div>`).join('')}
  <details><summary>查看通用规则</summary>${pretty(currentEventRules(eventType(d.match.type),team.owner(draft.id)))}</details>`;
}
function caseLogs(binding){
  if(typeof binding?.includeLogs!=='boolean')return '';
  return `<div data-log-scope>${binding.includeLogs?'可读取失败任务的脱敏日志摘要':'不读取任务日志'}</div>`;
}
function editedBinding(d,binding=d.caseBinding){
  // 范围以原订阅为上限。只在用户明确撤销时生成一份更窄的授权。
  return binding?.includeLogs===true&&d.revokeLogs?{...binding,includeLogs:false}:binding;
}
function caseScope(binding){
  const origin=subBy(binding.originSubscriptionId),source=sourceBy(binding.sourceId);
  const labels=[source&&source.name+' · '+source.config.project,origin&&'仅限原订阅「'+origin.name+'」的回复',
    binding.includeLogs?'包含日志片段':'',binding.confirmLabel?'本人确认「'+binding.confirmLabel+'」':'',
    binding.startStates?.length?'开始状态 '+binding.startStates.join('、'):'',
    binding.finishStates?.length?'结束状态 '+binding.finishStates.join('、'):''].filter(Boolean);
  return `<details><summary>事项授权范围</summary>${esc(labels.join(' · '))}${pretty(binding)}</details>`;
}
function stepThree(d,source){
  if(d.caseBinding)return `<h3>${esc(draft.name)} · 自动授权</h3>
    <p>仅在本订阅范围内自动调用勾选的工具。取消勾选后改为按次确认。</p>
    ${d.tools.map(name=>`<label class="check"><input type="checkbox" data-case-auto="${esc(name)}"
      ${d.autoTools.includes(name)?'checked':''}>${esc(caseTools[name])}</label>`).join('')}
    ${d.caseBinding.includeLogs===true?`<h3>读取范围</h3>
      <label class="check"><input type="checkbox" data-case-logs ${d.revokeLogs?'':'checked'}>允许读取失败任务的脱敏日志摘要</label>
      <p class="muted">取消勾选并保存即可撤销日志权限，自动授权设置保持不变。</p>`:caseLogs(d.caseBinding)}
    ${caseScope(editedBinding(d))}
    <p class="muted">${esc(policies[d.delivery])}。若要更换来源或扩大读取范围，请在秘书会话重新试配。</p>`;
  const labels=Object.fromEntries([...builtinToolChoices,...config.agentTools].map(t=>[t.name||t.id,t.displayName]));
  for(const tool of registry.tools)labels[localName(tool.name)]=tool.displayName||tool.name;
  const limited=eventType(d.match.type)?.restricted;
  const tools=d.delivery==='self'?[selfNoticeTool]:(limited?registry.tools.map(t=>localName(t.name)):[...builtinToolChoices.map(t=>t.id),...config.agentTools.map(t=>t.name),...extensionNames(),...d.tools]).filter(t=>t!==selfNoticeTool&&!Object.hasOwn(caseTools,t));
  const account=config.dingtalk.accounts.find(a=>a.id===source.config.accountId);
  const grantable=source.kind==='dingtalk'&&!eventType(d.match.type)?.conversationScope;
  const canNotify=!limited&&!eventType(d.match.type)?.conversationScope&&d.match.type!=='agent.report';
  const targets=noticeTargets(),target=d.groupTarget;
  const readers=registry.tools.filter(t=>t.readOnlyHint&&d.tools.includes(localName(t.name)));
  const reporters=config.agentTools.filter(a=>d.tools.includes(a.name)&&a.subscriptionOnly&&a.sandbox==='read-only'
    &&a.availableTools.length===1&&readers.some(t=>t.delegable&&a.availableTools[0]===localName(t.name)));
  const grants=(grantable?d.tools:[]).filter(t=>config.agentTools.some(a=>a.name===t)).flatMap(tool=>(source.config.conversations||[]).filter(c=>c.type==='group').map(c=>{
    const grant={tool,accountId:account.id,profile:account.profile,conversationId:c.id};
    return `<label class="check"><input type="checkbox" data-grant="${esc(JSON.stringify(grant))}" ${d.grants.some(g=>g.tool===tool&&g.conversationId===c.id)?'checked':''}>${esc(tool+' · '+account.name+' → '+c.name)}</label>`;
  }));
  return `<h3>本业务需要的工具</h3><p class="muted">${limited?'仅限已选择并在工具页授权的本机工具。回执不继承原订阅权限。':'用于核对秘书权限，受限工具须同时获得订阅授权。'}</p>
  <div class="tiles">${[...new Set(tools)].map(t=>`<label class="check"><input type="checkbox" data-needed="${esc(t)}" ${d.tools.includes(t)?'checked':''}>${esc(labels[t]||t)}${labels[t]?' <small>'+esc(t)+'</small>':''}</label>`).join('')}</div>
  ${cmd('管理工具与授权','supplement','tools')}${cmd('设置秘书可用工具','supplement','secretary')}
  <label>结果交付<select id="delivery">${Object.entries(policies).filter(([k])=>limited?k==='internal':['group','self'].includes(k)?canNotify:k!=='origin'||grantable).map(([k,v])=>option(k,v,d.delivery)).join('')}</select></label>
  ${d.delivery==='internal'&&d.tools.includes('send_inbox_message')?`<label class="check"><input type="checkbox" id="auto-inbox" ${d.autoInbox?'checked':''}>允许本订阅自动写入本机站内信，免逐次确认</label>
    ${draft.noticePerEvent&&d.match.type!=='inbox.responded'?'<small>每个事件最多发送一封站内通知。</small>':''}`:''}
  ${d.delivery==='self'?`<div class="box"><p>每个事件只能发一条到所选账号自己的钉钉单聊。发送时核对本人，无法确认就停止。</p>
    <label>本人账号<select id="self-account" required><option value="">请选择钉钉账号</option>
    ${config.dingtalk.accounts.map(a=>option(a.id,a.name,d.selfTarget?.accountId)).join('')}</select></label>
    <label>正文格式<select id="self-format" ${d.selfTarget?'':'disabled'}>${option('text','纯文本',d.selfTarget?.format||'text')}${option('markdown','Markdown 文字排版（无图片和链接）',d.selfTarget?.format)}${option('digest','两行简报 · 名称可附链接',d.selfTarget?.format)}</select></label>
    <label class="check"><input type="checkbox" id="self-no-emoji" ${d.selfTarget?.noEmoji?'checked':''} ${d.selfTarget?'':'disabled'}>禁止表情</label>
    <label>正文最多字数<input id="self-limit" type="number" min="1" max="1800" value="${d.selfTarget?.maxLength??1800}" ${d.selfTarget?'':'disabled'}></label>
    ${d.selfTarget?.format==='digest'?`<label>简报标题<input id="digest-title" required maxlength="32" value="${esc(d.selfTarget.title)}"></label>
      <label>允许链接的域名<textarea id="digest-hosts" rows="4" placeholder="每行一个完整域名，留空则不允许链接">${esc(d.selfTarget.linkHosts.join('\n'))}</textarea></label>
      <p class="muted">每条按「名称｜主题｜摘要｜可选的 HTTPS 网址」提交。自动排成两行，只显示名称，不显示长网址。不接收图片或其他收件人。</p>`
    :`<label>必填栏目<input id="notice-sections" placeholder="多个标题用顿号分隔" value="${esc((d.selfTarget?.requiredSections||[]).join('、'))}" ${d.selfTarget?'':'disabled'}></label>`}
    </div>`:''}
  ${d.delivery==='group'?`<div class="box">
    <p>每个命中事件可自动发一条纯文本通知。可指定只读 Agent 取证，秘书收到对应回报后才能发群。</p>
    <label>通知到<select id="notice-target" required><option value="">请选择账号和群</option>${targets.map((x,i)=>option(i,x.label,targetIndex(target,targets))).join('')}</select></label>
    <label class="check"><input type="checkbox" id="notice-all" ${target?.atAll?'checked':''}>@所有人</label>
    <label>发送前必须调用<select id="notice-reader">${option('','无',target?.evidenceTool)}${readers.map(t=>option(localName(t.name),t.displayName||t.name,target?.evidenceTool)).join('')}</select></label>
    <label>取证执行者<select id="notice-agent">${option('','秘书直接取证',target?.reportAgent)}
      ${reporters.map(t=>option(t.name,t.displayName+(t.enabled?'':'（已停用）'),target?.reportAgent)).join('')}</select></label>
    <p class="muted">可选已勾选、仅限订阅并且只授权了上述取证工具的只读 Agent。</p>
    <label>回报和群消息必填栏目<input id="notice-sections" placeholder="多个标题用顿号分隔" value="${esc((target?.requiredSections||[]).join('、'))}" ${target?'':'disabled'}></label>
    </div>`:''}
  ${grantable&&d.delivery!=='internal'&&d.delivery!=='group'&&(grants.length||d.delivery==='origin')?`
  <div class="box"><h3>按工具预授权原群回复</h3>
  <p class="muted">仅勾选的 Agent 可免逐条确认，限其最终正文引用本轮原群消息。${d.delivery==='ask'?'其他回复仍按次确认。':'其他回复不允许发送。'}</p>
  ${grants.join('')||'<p>请先选择执行 Agent 和群聊来源。</p>'}
  <label>原群回复方式<select id="reply-mode">${option('single','合并为一条消息，段落间空一行',d.replyMode)}${option('parts','按 Agent 返回的正文逐条发送',d.replyMode)}</select></label></div>`:''}`;
}
function stepFour(d,source){
  draft.sample??=JSON.stringify(subscriptionExample(d),null,2);
  const role=team.multiple()?`<p>负责秘书 · ${esc(team.name(team.owner(draft.id)))}　保存后可在订阅列表调整分工。</p>`:'';
  return role+scopeNotice(d,source)+caseLogs(editedBinding(d))+`<div class="line">${cmd('示例','sample','yes')}${cmd('其他来源反例','sample','no')}${cmd('最近同类事件','sample','last')}${cmd('运行试配','simulate','','primary')}</div>
  <textarea id="sample" aria-label="试配样本" rows="8">${esc(draft.sample)}</textarea>
  <small>仅本地匹配，不调用模型、创建任务或发送消息。反例只检验来源隔离。要核对筛选条件，请在示例中改一个字段再试配。</small>
  <div id="test-result"></div><details><summary>查看本次生效规则</summary>${pretty([...currentEventRules(eventType(d.match.type),team.owner(draft.id)),...d.rules])}</details>`;
}
function openWizard(){
  if(!draft)return;
  const d=draft.current,i=draft.step,source=sourceBy(d.match.sourceId);
  const dialog=$('#wizard');
  const needsSlot=i===3&&source?.kind==='timer'&&d.sampleRevision!==config.revision;
  dialog.innerHTML=`<form><div class="dialog-heading"><h2 id="wizard-title">${draft.existing?'编辑':'新建'}订阅</h2>${cmd('保留草稿并关闭','keep')}</div>
  <div class="steps">${['来源与事件','条件与规则','工具与授权','样本试配'].map((label,n)=>cmd((n+1)+'　'+label,'step',n,n===i?'on':'')).join('')}</div>
  <div class="wizard-inner">${needsSlot?'<p>正在读取计划时段…</p>':[stepOne,stepTwo,stepThree,stepFour][i](d,source)}</div>
  <div class="form-error" id="wizard-error" role="alert"></div>
  <div class="dialog-actions">${cmd('放弃','abandon','','quiet')}${i?cmd('上一步','step',i-1):''}
  ${i===3?cmd('保存并停用','saveOff'):''}<button class="primary" ${needsSlot?'disabled':''}>${i===3?'保存并启用':'下一步'}</button></div></form>`;
  const form=dialog.querySelector('form');
  if(needsSlot){
    const revision=config.revision;
    form.onsubmit=e=>e.preventDefault();
    timerSlot(source).then(slot=>{
      if(!form.isConnected||!dialog.open||draft?.current!==d)return;
      if(draft.autoSample)draft.sample=null;
      d.sampleSlot=slot;d.sampleRevision=revision;openWizard();
    }).catch(error=>{if(form.isConnected)$('#wizard-error').textContent=error.message});
  }else form.onsubmit=e=>{e.preventDefault();Promise.resolve(i===3?finish(true):actions.step(i+1)).catch(err=>$('#wizard-error').textContent=err.message)};
  if(!dialog.open)dialog.showModal();
  dialog.scrollTop=0;
}

const current=()=>draft.current;
function firstRow(path){
  const fields=eventType(current().match.type).fields.filter(f=>f.matchable);
  path??=fields.find(f=>f.path==='data.content'||f.path==='data.tool')?.path||fields[0].path;
  const richText=path==='data.content'&&fields.find(f=>f.path===path)?.kind==='array';
  return {path,value:richText?{op:'contains_any',keywords:[]}:''};
}
function updateDraft(e){
  const el=e.target,v=el.value,k=el.dataset,d=current();
  if(el.id==='subname')draft.name=v;
  if(el.id==='sample'){draft.sample=v;draft.autoSample=false}
  if(el.id==='self-limit'&&d.selfTarget)d.selfTarget.maxLength=Number(el.value);
  if(el.id==='digest-title'&&d.selfTarget)d.selfTarget.title=el.value.trim();
  if(el.id==='digest-hosts'&&d.selfTarget)d.selfTarget.linkHosts=el.value.toLowerCase().split(/[\s,，、]+/).filter(Boolean);
  if(el.id==='notice-sections'&&(d.groupTarget||d.selfTarget)){
    const sections=v.split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
    const target=d.groupTarget||d.selfTarget;
    if(sections.length)target.requiredSections=sections;else delete target.requiredSections;
  }
  if(k.title!==undefined)d.rules[k.title].title=v;
  if(k.lines!==undefined)d.rules[k.lines].rules=v.split('\n');
  if(k.bind){
    const {i,j}=el.closest('.clause').dataset,row=d.groups[i].rows[j];
    if(k.bind==='value')row.value=el.type==='number'&&v!==''?el.valueAsNumber:v;
    if(k.bind==='min'||k.bind==='max')row.value[k.bind]=v===''?'':el.valueAsNumber;
    if(k.bind==='words'){
      row.value.keywords=[...new Set(v.split(/[,，、\n]/).map(w=>w.trim()).filter(Boolean))];
      el.nextElementSibling.innerHTML=row.value.keywords.map(w=>pill(w)).join('');
    }
    if(k.bind==='pattern')row.value.pattern=v;
    if(k.bind==='json'){
      try{row.value=JSON.parse(v);el.setCustomValidity('')}catch{el.setCustomValidity('请输入有效 JSON')}
    }
  }
}
$('#wizard').oninput=updateDraft;
$('#wizard').onchange=e=>{
  const el=e.target,v=el.value,k=el.dataset,d=current();
  if(el.id==='origin')changeSource(v);
  else if(el.id==='etype')changeSource(d.match.sourceId,v);
  else if(k.mode!==undefined)d.groups[k.mode].mode=v;
  else if(k.bind==='field'||k.bind==='op'||k.bind==='numeric'){
    const {i,j}=el.closest('.clause').dataset;
    if(k.bind==='field')d.groups[i].rows[j]=firstRow(v);
    else if(k.bind==='numeric'){
      const row=d.groups[i].rows[j];
      row.value=v==='between'?{op:v,min:row.value||0,max:''}:row.value.min;
    }
    else {
      const row=d.groups[i].rows[j];
      row.value=v==='regex'?{op:v,pattern:''}:v==='json'?[]:{op:v,keywords:row.value?.keywords||[]};
    }
  }else if(k.needed!==undefined){
    d.tools=[...$('#wizard').querySelectorAll('[data-needed]:checked')].map(c=>c.dataset.needed);
    d.grants=d.grants.filter(g=>d.tools.includes(g.tool));
    if(!d.tools.includes('send_inbox_message'))d.autoInbox=false;
  }else if(k.caseLogs!==undefined&&d.caseBinding?.includeLogs===true){
    d.revokeLogs=!el.checked;
  }else if(d.caseBinding&&k.caseAuto){
    d.autoTools=[...$('#wizard').querySelectorAll('[data-case-auto]:checked')].map(c=>c.dataset.caseAuto);
    return;
  }else if(el.id==='auto-inbox'){
    d.autoInbox=el.checked;
  }else if(el.id==='delivery'){
    d.delivery=v;
    if(v!=='internal')d.autoInbox=false;
    if(v==='internal'||v==='group'||v==='self')d.grants=[];
    if(v==='self')d.tools=[selfNoticeTool];
    else{delete d.selfTarget;d.tools=d.tools.filter(t=>t!==selfNoticeTool)}
    if(v==='group'&&!d.tools.includes(noticeTool))d.tools.push(noticeTool);
    if(v!=='group'){delete d.groupTarget;d.tools=d.tools.filter(t=>t!==noticeTool)}
  }
  else if(el.id==='self-account'){
    const account=config.dingtalk.accounts.find(a=>a.id===v);
    if(account)d.selfTarget={...d.selfTarget,accountId:v,profile:account.profile};
    else delete d.selfTarget;
  }
  else if(el.id==='self-format'&&d.selfTarget){
    d.selfTarget.format=v;
    if(v==='digest'){delete d.selfTarget.requiredSections;d.selfTarget.title='';d.selfTarget.linkHosts=[]}
    else{delete d.selfTarget.title;delete d.selfTarget.linkHosts}
  }
  else if(el.id==='self-no-emoji'&&d.selfTarget){d.selfTarget.noEmoji=el.checked;return}
  else if(el.id==='notice-target'){
    if(!v)delete d.groupTarget;
    else{const {label,...target}=noticeTargets()[+v];d.groupTarget={evidenceTool:'',...d.groupTarget,...target,atAll:false}}
  }
  else if(el.id==='notice-all'||el.id==='notice-reader'||el.id==='notice-agent'){
    if(!d.groupTarget){el.checked=false;el.value='';$('#wizard-error').textContent='请先选择账号和群';return}
    if(el.id==='notice-all')d.groupTarget.atAll=el.checked;
    else if(el.id==='notice-reader')d.groupTarget.evidenceTool=v;
    else if(v)d.groupTarget.reportAgent=v;else delete d.groupTarget.reportAgent;
    return;
  }
  else if(el.id==='reply-mode'){d.replyMode=v;return}
  else if(k.grant){
    d.grants=[...$('#wizard').querySelectorAll('[data-grant]:checked')].map(c=>JSON.parse(c.dataset.grant));return;
  }else return;
  openWizard();
};
actions.step=async n=>{
  if(+n>draft.step&&!$('#wizard form').reportValidity())return;
  draft.step=+n;openWizard();
};
actions.keep=()=>{$('#wizard').close();renderSubscriptions()};
actions.saveOff=(_,button)=>{
  if(draft?.step===3&&$('#wizard').open&&button.form===$('#wizard form')&&button.form.reportValidity())
    return finish(false);
};
actions.abandon=()=>{if(confirm('确认放弃本次订阅修改？')){draft=null;clearDirty('subscriptions');actions.keep()}};
actions.supplement=view=>{actions.keep();$('button[data-view="'+view+'"]').click()};
actions.group=()=>{current().groups.push({mode:'all',rows:[firstRow()]});openWizard()};
actions.row=i=>{current().groups[i].rows.push(firstRow());openWizard()};
actions.removeRow=key=>{const [i,j]=key.split(',');const gs=current().groups;gs[i].rows.splice(j,1);if(!gs[i].rows.length)gs.splice(i,1);openWizard()};
actions.rule=()=>{current().rules.push({title:'',rules:[]});openWizard();$('#wizard [data-title]:last-of-type')?.focus()};
actions.up=i=>{const r=current().rules;if(+i)r.splice(i-1,0,r.splice(i,1)[0]);openWizard()};
actions.clone=i=>{current().rules.splice(+i+1,0,structuredClone(current().rules[i]));openWizard()};
actions.delRule=i=>{if(confirm('删除「'+current().rules[i].title+'」？'))current().rules.splice(i,1);openWizard()};
actions.members=async (key,b)=>{
  const s=sourceBy(current().match.sourceId);
  const members=await Promise.all(eligibleChats(s,eventType(current().match.type)).filter(c=>c.type==='group').map(c=>api('dingtalk/members?accountId='+encodeURIComponent(s.config.accountId)+'&conversationId='+encodeURIComponent(c.id))));
  const list=members.flatMap(m=>m.items||m.members||m);
  const input=b.previousElementSibling,inputList=document.createElement('datalist');inputList.id=newId('people');
  inputList.innerHTML=list.map(m=>option(m.id,m.name)).join('');
  input.after(inputList);input.setAttribute('list',inputList.id);input.focus();input.showPicker?.();b.remove();
};
actions.sample=async v=>{
  const m=current().match;
  let event=subscriptionExample(current(),v==='yes');
  if(v==='last'){
    const job=[...secretaryMessages.values()].reverse().find(j=>j.event.sourceId===m.sourceId&&j.event.type===m.type);
    if(!job)throw Error('暂无已加载的同类事件');
    event=await ws('sample',{id:job.id});
  }
  draft.autoSample=v==='yes';
  draft.sample=JSON.stringify(event,null,2);openWizard();
};
function assemble(enabled){
  // 在途任务会逐项核对原订阅。无改动时保留缺省字段、空数组和规则原文。
  if(draft.existing&&draft.initialInputs===subscriptionInputs())
    return {...JSON.parse(draft.original),enabled};
  const {match,groups,rules,tools,delivery,grants,replyMode}=structuredClone(current());
  const sub={match,id:draft.id,name:draft.name.trim(),enabled,rules,tools,delivery,grants};
  if(delivery==='self'){
    if(!current().selfTarget)throw Error('请在工具与授权中选择本人账号');
    sub.selfTarget=structuredClone(current().selfTarget);
  }
  if(delivery==='group'){
    if(!current().groupTarget)throw Error('请在工具与授权中选择目标群');
    sub.groupTarget=structuredClone(current().groupTarget);
  }
  if(delivery==='internal'&&tools.includes('send_inbox_message')){
    if(current().autoInbox)sub.autoTools=['send_inbox_message'];
    if(draft.noticePerEvent&&match.type!=='inbox.responded')sub.noticePerEvent=true;
  }
  if(delivery==='origin'||grants.length)sub.replyMode=replyMode;
  if(groups.some(g=>g.rows.some(row=>row.value===''||(row.value?.op==='between'&&(row.value.min===''||row.value.max==='')))))throw Error('条件值不能为空，请返回条件与规则');
  if(!draft.name.trim())throw Error('请先填写订阅名称');
  rules.forEach(g=>g.rules=g.rules.map(l=>l.trim()).filter(Boolean));
  if(groups.length)match.$groups=groups;
  if(draft.existing){
    const old=JSON.parse(draft.original);
    if(old.caseBinding){
      if(match.sourceId!==old.match.sourceId||match.type!==old.match.type)throw Error('来源或事件变化，请在秘书会话重新试配。');
      const result={...old,name:sub.name,enabled,rules,caseBinding:editedBinding(current(),old.caseBinding),
        match:JSON.stringify(groups)===JSON.stringify(asGroups(old.match))?old.match:match};
      if(current().autoTools.length||old.autoTools)result.autoTools=[...current().autoTools];
      return result;
    }
    if(JSON.stringify(groups)===JSON.stringify(asGroups(old.match))&&match.sourceId===old.match.sourceId&&match.type===old.match.type)
      sub.match=old.match;
  }
  return sub;
}
function traceMarkup(trace){
  return trace.map(s=>`<div class="box"><strong>${esc(s.name)}</strong>　${pill(!s.enabled?'已停用':s.hit?'命中':'未命中',s.hit?'ok':'')}
  ${s.groups.map(g=>`<p>${g.mode==='any'?'任一':'全部'}　${g.checks.map(c=>pill((c.hit?'✓ ':'× ')+c.path,c.hit?'ok':'error')).join(' ')}</p>`).join('')}</div>`).join('')||empty('无对应来源和类型的订阅');
}
actions.simulate=async()=>{
  const sample=JSON.parse(draft.sample);
  const result=await ws('simulate',{subscription:assemble(true),sample});
  const hits=(result.highlights||[]).map(({text,spans})=>{
    const chars=[...text];let last=0;
    const marked=spans.map(([start,end])=>{const line=esc(chars.slice(last,start).join(''))+'<mark>'+esc(chars.slice(start,end).join(''))+'</mark>';last=end;return line});
    return '<p>'+marked.join('')+esc(chars.slice(last).join(''))+'</p>';
  }).join('');
  $('#test-result').innerHTML=`<h3>${result.hit?'本订阅命中':'本订阅未命中'}</h3>${result.conflict?pill('交付范围冲突 · 挂起等待确认','error'):''}
    ${result.missing.length?pill('缺少工具授权 '+result.missing.join('、'),'error'):''}${hits}${traceMarkup(result.trace)}`;
  return result;
};
async function finish(enabled){
  const sub=assemble(enabled);
  if(enabled){
    const result=await actions.simulate();
    if(result.missing.length)throw Error('请先补齐工具权限，或保存并停用');
    const grantCount=sub.grants?.length||0;
    if(sub.delivery==='origin'&&!grantCount)throw Error('请明确原群授权');
    if(sub.selfTarget&&!confirm('确认授权每个命中事件仅通知 '+selfLabel(sub.selfTarget)+'？'))return;
    if(sub.groupTarget&&!confirm('确认授权每个命中事件自动发送一条通知到 '+noticeLabel(sub.groupTarget)+'？'))return;
    const restored=sub.caseBinding?(sub.autoTools||[]).filter(t=>!subBy(sub.id)?.autoTools?.includes(t)||(subBy(sub.id)?.enabled===false)):[];
    if((!current().groups.length||!result.hit||result.conflict||grantCount||restored.length)&&!confirm(
       [!current().groups.length?'将接收「'+sourceBy(sub.match.sourceId).name+'」范围内的全部同类事件':'',!result.hit?'样本未命中':'',result.conflict?'多订阅交付冲突将挂起':'',grantCount?'原群预授权 '+grantCount+' 项':'',
         restored.length?'允许本订阅自动调用「'+restored.map(t=>caseTools[t]).join('、')+'」':'','确认启用？'].filter(Boolean).join('\n')))return;
  }
  const next=structuredClone(config);
  if(draft.existing){
    const index=next.subscriptions.findIndex(s=>s.id===draft.id);
    if(index<0||JSON.stringify(next.subscriptions[index])!==draft.original)throw Error('原订阅已变更，请重新打开');
    next.subscriptions[index]=sub;
  }else next.subscriptions.push(sub);
  await save(next);draft=null;clearDirty('subscriptions');$('#wizard').close();subFilter={};renderSubscriptions();navigate('subscriptions');
}
