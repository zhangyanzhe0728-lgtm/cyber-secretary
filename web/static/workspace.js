'use strict';
const ws=(op,params={})=>api('workspace',{op,...params});
const newId=prefix=>prefix+'-'+crypto.randomUUID().slice(0,12);
const option=(v,t,current)=>`<option value="${esc(v)}" ${v===current?'selected':''}>${esc(t)}</option>`;
const pill=(v,tone='')=>`<span class="badge ${tone}">${esc(v)}</span>`;
const cmd=(label,name,value='',cls='')=>`<button type="button" class="${cls}" data-op="${esc(name)}" data-key="${esc(value)}">${esc(label)}</button>`;
const empty=t=>`<div class="empty">${esc(t)}</div>`;
const pretty=value=>`<pre>${esc(JSON.stringify(value,null,2))}</pre>`;
const friendly=stamp=>stamp?new Date(stamp).toLocaleString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'}):'暂无收件';
const sourceBy=id=>config.sources.find(s=>s.id===id);
const subBy=id=>config.subscriptions.find(s=>s.id===id);
const actions={};
actions.startSource=async()=>{navigate('sources');await pickSource()};
actions.goChat=()=>{navigate('secretary-chat');$('#owner-text').focus()};
let registry={sources:{},tools:[]};
const registryReady=ws('catalog').then(result=>{registry=result;renderSourceTabs();renderSources()}).catch(e=>toast(e.message,true));
const dirty=new Set(), draftNames={secretary:'秘书配置',tools:'工具配置',subscriptions:'订阅'};
function markDirty(name){dirty.add(name);showDraft()}
function clearDirty(name){dirty.delete(name);showDraft()}
function showDraft(){
  $('#draft').hidden=!dirty.size;
  $('#tools-form>.dialog-actions').hidden=!dirty.has('tools');
  $('#draft').innerHTML=[...dirty].map(k=>cmd(draftNames[k]+' · 未保存','draft',k)).join('');
}
function panel(title,body){
  $('#panel-title').textContent=title;$('#panel-body').innerHTML=body;$('#panel-error').textContent='';
  if(!$('#panel').open)$('#panel').showModal();
  $('#panel').scrollTop=0;
}
function workspaceEnter(view){
  team.paintSelected(view);
  if($('#workspace-settings').querySelector('button.active'))$('#workspace-settings').open=true;
  if(viewHandlers.has(view)||viewHandlers.has(location.hash.slice(1)))history.replaceState(null,'',location.pathname+location.search+(viewHandlers.has(view)?'#'+view:''));
  document.body.classList.remove('expanded');
  window.scrollTo(0,0);
  if(view==='records')action(()=>searchRecords());
  viewHandlers.get(view)?.();
  if(view==='event-types')renderEventTypes('active');
  if(view==='tools')action(()=>renderToolsIndex('list'));
  if(view==='subscriptions')renderSubscriptions();
  if(view==='secretary-chat'){
    switchTab('feed');secretaryScrollToLatest=true;renderConversation();
    if(secretaryHistoryLoaded)updateComposer();
  }
}
$('#menu').onclick=()=>document.body.classList.toggle('expanded');
document.addEventListener('keydown',e=>{
  if(e.key==='Escape')document.body.classList.remove('expanded');
  if((e.ctrlKey||e.metaKey)&&!e.shiftKey&&!e.altKey&&e.key.toLowerCase()==='s'){
    e.preventDefault();
    // 仅保存当前页的配置草稿。弹窗、审批、启用和发送操作必须明确提交。
    if(e.repeat||$('dialog[open]'))return;
    for(const name of ['secretary','tools']){
      const form=$('#'+name+'-form');
      if(dirty.has(name)&&form.getClientRects().length){form.requestSubmit();break}
    }
  }
});
for(const name of ['secretary','tools']){
  const form=$('#'+name+'-form');
  form.addEventListener('input',()=>markDirty(name));
  form.querySelector('.dialog-actions').insertAdjacentHTML('afterbegin',cmd('放弃更改','discard',name));
}
window.addEventListener('beforeunload',event=>{if(dirty.size||$('dialog[open] form')){event.preventDefault();event.returnValue=''}});
actions.draft=name=>name==='subscriptions'?openWizard():$('button[data-view="'+name+'"]').click();
actions.discard=async name=>{
  if(dirty.has(name)&&!confirm('放弃未保存的'+draftNames[name]+'？'))return;
  if(name==='tools'){toolsSettingsLoaded=false;await renderToolsIndex('list');if(!toolsSettingsLoaded)return}
  else {secretarySettingsLoaded=false;await fillSecretarySettings()}
  clearDirty(name);
};
document.addEventListener('click',async e=>{
  const b=e.target.closest('[data-op]');
  const g=e.target.closest('.event-rule-section');
  if(g){
    if(e.target.hasAttribute('data-clone'))addEventRuleSection({title:g.querySelector('input').value,rules:g.querySelector('textarea').value.split('\n')});
    if(e.target.dataset.move==='-1')g.previousElementSibling?.before(g);
    if(e.target.dataset.move==='1')g.nextElementSibling?.after(g);
  }
  if(!b||b.disabled)return;
  b.disabled=true;
  try{await actions[b.dataset.op](b.dataset.key,b)}
  catch(err){
    const target=$('#wizard').open?$('#wizard-error'):$('#panel').open?$('#panel-error'):null;
    if(target){target.textContent=err.message;target.scrollIntoView({block:'nearest'})}
    else toast(err.message,true);
  }finally{b.disabled=false}
});
$('#reload').onclick=()=>action(async()=>{
  if(dirty.size&&!confirm('重新加载会丢弃所有未保存的改动，继续吗？'))return;
  config=await api('config');dirty.clear();draft=null;showDraft();
  secretarySettingsLoaded=toolsSettingsLoaded=false;render();await refreshStatus();toast('已读取 v'+config.revision);
});
function renderSourceTabs(){
  const kinds={'':'全部',dingtalk:'钉钉聊天',...Object.fromEntries(Object.entries(sourceSummaries).map(([k,v])=>[k,v.label])),...Object.fromEntries(Object.entries(registry.sources).map(([k,v])=>[k,v.label]))};
  $('#source-tabs').innerHTML=Object.entries(kinds).map(([k,name])=>`<button role="tab" aria-selected="${sourceKind===k}" class="${sourceKind===k?'active':''}" data-source-kind="${esc(k)}">${esc(name)}　${config.sources.filter(s=>!k||s.kind===k).length}</button>`).join('');
}
function renderSources(){
  $('#manual-request').hidden=!config.sources.some(s=>s.kind==='manual');
  const sources=config.sources.filter(s=>!sourceKind||s.kind===sourceKind);
  $('#source-total').textContent=sources.length;$('#source-count').textContent=config.sources.length;
  $('#dingtalk-actions').hidden=!!sourceKind&&sourceKind!=='dingtalk';
  const html=sources.map(s=>{
    const c=s.config, builtin=sourceSummaries[s.kind], conn=status.sources[s.id];
    const subs=config.subscriptions.filter(t=>t.match.sourceId===s.id);
    const fields=s.kind==='manual'?{'接收事件':'提交请求','触发方式':'手动提交','入口':'秘书会话'}:builtin?builtin.fields:s.kind==='dingtalk'?
      {'接收会话':c.conversations.map(x=>x.name||x.id).join('、'),'账号':accountName(config.dingtalk.accounts.find(a=>a.id===c.accountId)),'接收方式':'实时推送'+(conn?.channels?.user_im_message_reaction_group?' · 表情回应'+({connected:'正常',error:'异常'}[conn.channels.user_im_message_reaction_group]||'连接中'):'')}:
      s.kind==='timer'?schedules.details(c):
      Object.fromEntries(Object.entries(c).map(([k,v])=>[registry.sources[s.kind]?.settings[k]?.[0]||k,v]));
    return `<article class="sheet" data-source-id="${esc(s.id)}"><header><div><h2>${esc(s.name)}</h2><small>${esc(s.id)}${cmd('复制标识','copy',s.id,'quiet')}</small></div>
    ${pill(builtin?'内置':s.kind==='manual'?'手动请求':s.kind==='timer'&&schedules.finished(s)?'已结束':conn?.state==='connected'?'连接正常':conn?.state==='paused'?'订阅已暂停':conn?.state==='error'?'连接异常':'连接中',conn?.error?'error':'ok')}</header>
    <div class="columns">${Object.entries(fields).map(([k,v])=>`<div><small>${esc(k)}</small>${esc(v)}</div>`).join('')}</div>
    ${conn?.error?`<p class="form-error">${esc(conn.error)}</p>`:''}
    <footer><small>${subs.filter(t=>t.enabled).length} / ${subs.length} 条订阅启用　最近接收 ${friendly(conn?.lastEventAt)}${conn?.lastPollAt?'　最近成功检查 '+friendly(conn.lastPollAt):''}${conn?.nextTick?'　下次触发 '+esc(conn.nextTick):''}</small><div class="line">
    ${s.kind==='manual'?cmd('发起请求','manual',s.id,'primary'):''}${cmd('查看订阅','related',s.id)}${s.kind==='owner-chat'?cmd('去对话','goChat'):cmd('新建订阅','newSub',s.id)}${cmd('最近事件','sourceLog',s.id)}
    ${builtin?'':cmd('编辑','source',s.id)+`<button class="danger" data-delete-source="${esc(s.id)}">删除</button>`}</div></footer></article>`;
  }).join('')||empty('暂无对应来源');
  if($('#source-list').dataset.html!==html){$('#source-list').innerHTML=html;$('#source-list').dataset.html=html}
}
async function pickSource(){
  await registryReady;
  panel('添加事件源',`<div class="tiles">${cmd('钉钉聊天','kind','dingtalk')}${Object.entries(registry.sources).map(([k,v])=>cmd(v.label,'kind',k)).join('')}</div>`);
}
function openSource(id,kind=sourceBy(id)?.kind,defaults={}){
  $('#panel').close();
  if(kind==='dingtalk'){sourceKind='';editSource(id);return}
  const schema=registry.sources[kind],source=sourceBy(id),version=config.revision;
  const fields=kind==='timer'?schedules.sourceFields(schema,source?.config||defaults):Object.entries(schema.settings).map(([key,[label,def]])=>{
    const value=source?.config[key]??defaults[key]??def;
    return `<label>${esc(label)}${Array.isArray(def)?`<select name="${key}">${def.map(v=>option(v,({skip:'跳过',latest:'只补最近一次',merge_requests:'合并请求',pipelines:'流水线'})[v]||v,value)).join('')}</select>`:`<input name="${key}" type="${key==='time'?'time':'text'}" value="${esc(value)}" required>`}</label>`;
  }).join('');
  panel((source?'编辑':'添加')+' · '+schema.label,`<form id="adapter-form"><label>来源名称<input name="name" required value="${esc(source?.name||'')}"></label>${fields}<div class="dialog-actions"><button class="primary">保存来源</button></div></form>`);
  const form=$('#adapter-form');
  if(kind==='timer')schedules.bindSource(form,schema);
  form.onsubmit=e=>{
    e.preventDefault();
    if(config.revision!==version){$('#panel-error').textContent='配置已变化，请重新打开来源后再编辑。';return}
    const {name,...settings}=Object.fromEntries(new FormData(form));
    const timer=kind==='timer'?schedules.readFields(form,source?.config):null;
    if(kind==='timer'&&!timer)return;
    const next=structuredClone(config),item={id:id||newId(kind),kind,name,config:timer||settings};
    if(id)next.sources[next.sources.findIndex(x=>x.id===id)]=item;else next.sources.push(item);
    save(next).then(()=>{$('#panel').close();if(!$('#view-event-types').hidden)renderEventTypes('active')}).catch(err=>$('#panel-error').textContent=err.message);
  };
}
actions.copy=async id=>{await navigator.clipboard.writeText(id);toast('已复制标识')};
actions.source=id=>openSource(id);actions.kind=kind=>openSource(null,kind);
actions.connectType=async type=>{
  await registryReady;
  const item=eventType(type);
  if(!item)throw Error('找不到该事件类型');
  openSource(null,item.sourceKind,item.sourceFilter||{});
};
actions.example=async type=>{
  const source=config.sources.find(s=>supportsEvent(s,eventType(type)));
  const slot=source?.kind==='timer'?await timerSlot(source):undefined;
  panel('事件样本 · '+eventType(type).name,pretty(example(type,source,[],slot)));
};
async function searchRecords(rebuild=false){
  const rows=await ws('records',{...Object.fromEntries(new FormData($('#find'))),rebuild});
  $('#results').innerHTML=rows.map(r=>`<article class="sheet"><header><h2>${esc(r.path)}</h2>${pill(r.day)}</header><p>${esc(r.preview)}</p>${cmd('查看原文','record',r.path)}</article>`).join('')||empty('没有符合条件的 Markdown 记录');
}
$('#find').onsubmit=e=>{e.preventDefault();action(()=>searchRecords())};
$('#reindex').onclick=()=>action(()=>searchRecords(true));
// 仅从当前会话明确引用的 Markdown 路径建立关联，不凭关键字猜测所属事项。
function linkedRecords(task){
  const paths=new Set();
  for(const job of messages()){
    if(activity.jobs[job.id]?.task!==task.taskId)continue;
    const text=[job.answer,...(job.timeline||[]).map(item=>item.text)].filter(Boolean).join('\n').replaceAll('\\','/');
    for(const m of text.matchAll(/\/records\/([^\n<>"`)\]]+?\.md)\b/gi)){
      if(!m[1].split('/').includes('..'))paths.add(m[1]);
    }
  }
  return [...paths];
}
actions.record=async path=>{
  const r=await ws('records',{path});
  const links=activity.tasks.filter(t=>linkedRecords(t).includes(path)).map(t=>cmd('关联事项 · '+t.title,'task',t.taskId));
  panel(path,links.join('')+`<div class="prose">${markdown(r.text)}</div><details><summary>原文</summary><pre>${esc(r.text)}</pre></details>`+team.scopeMarkup(r));
  team.bindScope(r,path);
};
function markdown(text){
  const html=esc(text).replace(/^#{1,5} (.+)$/gm,'<h3>$1</h3>').replace(/\*\*([^*\n]+)\*\*/g,'<strong>$1</strong>').replace(/`([^`\n]+)`/g,'<code>$1</code>');
  return html.replace(/\[([^\]\n]+)\]\(([^)\n]+)\)/g,(raw,label,url)=>{
    if(/^https?:\/\/[^\s<>"']+$/i.test(url))return `<a href="${url}" rel="noreferrer" target="_blank">${label} ↗</a>`;
    const name=url.replaceAll('\\','/').split('/records/').at(-1);
    if(/\.md$/i.test(name)&&!name.includes('..'))return `<button class="quiet" data-op="record" data-key="${name}">${label} ↗</button>`;
    return raw;
  });
}
function flatten(x,p='',out={}){
  if(x&&typeof x==='object'&&Object.keys(x).length)for(const [k,v] of Object.entries(x))flatten(v,p?p+'.'+k:k,out);
  else out[p]=JSON.stringify(x);
  return out;
}
actions.version=async(id,button)=>{
  const baseRevision=config.revision;
  const {document:next,paused}=await ws('version',{revision:id,baseRevision});
  if(button&&(!button.isConnected||!$('#panel').open))return;
  if(baseRevision!==config.revision)throw Error('配置已更新，请重新对比。');
  const a=flatten(config),b=flatten(next);
  const keys=[...new Set([...Object.keys(a),...Object.keys(b)])].filter(k=>a[k]!==b[k]);
  const note='保留当前秘书、助手、工具和扩展设置。同一订阅沿用当前分工。自动发送站内信、本人通知、群通知和原群回复需重新授权。';
  const live=new Set(next.subscriptions.map(s=>s.id));
  const removed=config.subscriptions.filter(s=>!live.has(s.id));
  const removal=removed.length?`此版本不含 ${removed.length} 条现有订阅，将移除这些订阅及分工。`:'';
  const warning=paused.length?`将停用 ${paused.length} 条订阅，请先核对负责秘书、处理范围和授权，再逐条启用。`:'';
  const affected=paused.map(s=>`<li><strong>${esc(s.name)}</strong> · ${esc(s.reason)}<br>历史由${esc(s.previous)}负责，恢复后归${esc(s.current)}，保持停用。</li>`).join('');
  panel(`恢复 v${id} 的业务配置 · 当前 v${baseRevision} → 拟保存 v${next.revision}`,`<p>${note}</p>`+
    (removal?`<div class="notice warn">${removal}<ul>${removed.map(s=>`<li>${esc(s.name||s.id)}</li>`).join('')}</ul></div>`:'')+
    (warning?`<div class="notice warn" id="restore-paused">${warning}<ul>${affected}</ul></div>`:'')+
    keys.map(k=>`<div class="diff"><small>${esc(k)}</small><del>${esc(a[k]??'—')}</del><ins>${esc(b[k]??'—')}</ins></div>`).join('')+
    cmd('恢复为新版本','restore',id,'primary'));
  // 保存用当前版本和完整分工做并发校验。后端会移除已删除订阅的分工，并递增版本号。
  const body={...next,revision:baseRevision};
  if(config.team)body.team=structuredClone(config.team);
  $('#panel-body [data-op=restore]').plan={body,confirmation:[removal,warning,note,'确认按预览保存新版本？不会重放历史事件。'].filter(Boolean).join('\n')};
};
actions.restore=async(id,button)=>{
  if(dirty.size)throw Error('请先处理页面草稿');
  const plan=button?.plan;
  if(plan?.body.revision!==config.revision)throw Error('配置已更新，请重新对比。');
  if(!confirm(plan.confirmation))return;
  await save(plan.body);toolsSettingsLoaded=secretarySettingsLoaded=false;
  if(button.isConnected&&$('#panel').open){$('#panel').close();navigate('subscriptions')}
};
$('#history-link').onclick=()=>action(async()=>{
  const rows=await ws('versions');
  panel('配置历史',rows.map(r=>`<div class="line history-row"><strong>v${r.revision}</strong><small>${friendly(r.at+'Z')}</small>${r.revision===config.revision?pill('当前'):cmd('对比与恢复','version',r.revision)}</div>`).join(''));
});

function extensionNames(){
  return [...(config.extensions?.mcp||[]).filter(p=>p.enabled).flatMap(p=>p.tools.map(t=>'ext_'+p.name+'_'+t.name)),...(config.extensions?.local||[]).map(localName)];
}
actions.toolHealth=()=>renderToolsIndex();
actions.viewAccess=()=>{switchTools('access');$('#grant-scopes').scrollIntoView({block:'nearest'})};
actions.addAgent=async()=>{await fillToolsSettings();$('#panel').close();await editAgentTool(null)};
actions.editPrincipal=async id=>{
  if(!id){$('[data-view="secretary"]').click();return}
  await fillToolsSettings();
  const tool=agentToolDrafts.find(t=>t.id===id);
  if(!tool)throw Error('工具已从草稿中移除，请先处理未保存的修改');
  switchTools('list');
  await editAgentTool(tool);
};
function revokeNotice(s){
  delete s.groupTarget;delete s.selfTarget;s.delivery='internal';s.tools=s.tools.filter(t=>t!==noticeTool&&t!==selfNoticeTool);
}
actions.revoke=async key=>{
  const [id,i]=JSON.parse(key);
  const next=structuredClone(config),s=next.subscriptions.find(t=>t.id===id);
  if((i==='group'&&s?.groupTarget)||(i==='self'&&s?.selfTarget)){
    const target=i==='self'?selfLabel(s.selfTarget):noticeLabel(s.groupTarget);
    if(!confirm('撤销 '+target+' 的自动通知授权？订阅将改为仅内部处理。'))return;
    revokeNotice(s);await save(next);await renderToolsIndex();return;
  }
  const grant=s?.grants?.[i];
  if(!grant)throw Error('授权已变更，请刷新');
  const group=sourceBy(s.match.sourceId)?.config.conversations?.find(c=>c.id===grant.conversationId);
  if(!confirm('撤销「'+(s.name||id)+'」中 '+grant.tool+' 对「'+(group?.name||grant.conversationId)+'」的回复授权？'+
    (s.grants.length===1&&s.delivery==='origin'?'本订阅将改为仅内部处理。':'')+'未发送的分条将重新核验权限。'))return;
  s.grants.splice(i,1);
  if(!s.grants.length&&s.delivery==='origin')s.delivery='internal';
  await save(next);await renderToolsIndex();
};
actions.localTool=async key=>{
  const next=structuredClone(config);next.extensions??={};const list=next.extensions.local??=[];
  if(list.includes(key)){if(!confirm('撤销秘书及已授权 Agent 对 '+key+' 的调用权限？'))return;list.splice(list.indexOf(key),1)}else list.push(key);
  await save(next);
  if(secretarySettingsLoaded)secretaryEditor.renderAvailableTools(secretaryEditor.selectedTools(),[...builtinToolChoices,...config.agentTools]);
  await renderToolsIndex();
};
actions.removeProvider=async i=>{
  if(!confirm('移除此服务并立即撤销工具授权？'))return;
  const next=structuredClone(config);next.extensions.mcp.splice(i,1);await save(next);await renderToolsIndex();
};
actions.provider=i=>{
  const p=config.extensions?.mcp?.[i]||{name:'',urlEnv:'',tokenEnv:'',enabled:false,tools:[]};
  let found=[...p.tools], revision=0;
  panel(i===''?'接入 MCP 服务':'编辑 MCP 服务',`<form id="provider"><label>服务标识<input name="name" pattern="[a-zA-Z][a-zA-Z0-9]{0,11}" required value="${esc(p.name)}"></label>
  <label>服务地址环境变量<input name="urlEnv" required placeholder="REPORT_MCP_URL" value="${esc(p.urlEnv)}"></label>
  <label>令牌环境变量（可选）<input name="tokenEnv" placeholder="REPORT_MCP_TOKEN" value="${esc(p.tokenEnv)}"></label>
  <p>只连接受信任服务。仅读取声明只读的工具，选择后授权秘书调用。只读声明由服务提供。</p>
  <button type="button" id="probe">验证连接并发现工具</button><div id="found"></div>
  <label class="check"><input type="checkbox" id="provider-on">启用所选工具</label>
  <div class="dialog-actions"><button class="primary">保存</button></div></form>`);
  const form=$('#provider'),on=$('#provider-on'),list=$('#found'),probe=$('#probe');
  const provider=()=>({...Object.fromEntries(new FormData(form)),enabled:on.checked,tools:found.filter((_,j)=>list.querySelector('#found-'+j)?.checked)});
  function choices(selected){
    list.innerHTML=found.map((t,j)=>`<label class="check"><input type="checkbox" id="found-${j}" ${selected.some(old=>JSON.stringify(old)===JSON.stringify(t))?'checked':''}>${esc(t.name+' · '+t.description)}</label>`).join('')||'未选择只读工具';
  }
  on.checked=p.enabled;
  if(found.length)choices(found);
  form.oninput=e=>{
    if(!e.target.name)return;
    revision++;found=[];list.replaceChildren();on.checked=false;
  };
  probe.onclick=async()=>{
    if(!form.reportValidity())return;
    const seq=++revision,before=provider();
    probe.disabled=true;probe.textContent='正在连接…';
    try{
      const tools=await ws('discover',{provider:before});
      if(seq!==revision||!form.isConnected)return;
      found=tools;choices(before.tools);
      if(!found.length)list.textContent='连接正常，未发现声明只读的工具';
      $('#panel-error').textContent='';
    }catch(e){if(seq===revision&&form.isConnected)$('#panel-error').textContent=e.message}
    finally{probe.disabled=false;probe.textContent='验证连接并发现工具'}
  };
  form.onsubmit=async e=>{
    e.preventDefault();
    if(probe.disabled)return;
    const next=structuredClone(config),item=provider();
    if(item.enabled&&!item.tools.length){$('#panel-error').textContent='请先验证并选择工具';return}
    next.extensions??={};const providers=next.extensions.mcp??=[];
    if(i==='')providers.push(item);else providers[i]=item;
    try{await save(next);$('#panel').close();await renderToolsIndex()}catch(err){$('#panel-error').textContent=err.message}
  };
};

const manualExamples=new Map();
actions.manual=sourceId=>{
  // 展示和提交必须来自同一份配置。侧栏轮询取得的新分工不能偷偷改掉接收方。
  let doc={...config};
  const sources=doc.sources.filter(s=>s.kind==='manual');
  if(!sources.length)throw Error('请先添加手动请求来源');
  panel('发起请求',`<form id="manual-form">
    <label>事件来源<select name="sourceId">${sources.map(s=>option(s.id,s.name,sourceId)).join('')}</select></label>
    <small id="manual-routing"></small>
    <div class="line" id="manual-examples"></div>
    <label>请求内容<textarea name="text" required maxlength="8000" rows="6" placeholder="说明目标、范围和需要的结果"></textarea></label>
    <div class="dialog-actions"><button type="submit" class="primary">提交给秘书</button></div>
  </form>`);
  const form=$('#manual-form'),source=form.elements.sourceId,input=form.elements.text,send=form.querySelector('button');
  let previous='',key='',busy=false;
  const active=()=>form.isConnected&&$('#panel').open;
  const role=id=>doc.team?.roles.find(r=>r.id===id);
  function update(){
    const subs=doc.subscriptions.filter(s=>s.enabled&&s.match.sourceId===source.value&&s.match.type==='manual.request');
    $('#manual-routing').textContent=subs.length?'启用的订阅 · '+subs.map(s=>{
      const r=role(Object.hasOwn(doc.team?.assignments||{},s.id)?doc.team.assignments[s.id]:'default');
      const target=r?r.name+' · '+providerLabel(r.automationProvider)+' · ':'';
      return (s.name||s.id)+'（'+target+policies[s.delivery||'ask']+'）';
    }).join('、'):'暂无启用的订阅';
    send.disabled=!subs.length;
    const examples=$('#manual-examples');
    examples.replaceChildren();
    for(const name of new Set(subs.flatMap(s=>s.tools||[]))){
      for(const [label,text] of Object.entries(manualExamples.get(name)||{})){
        const btn=document.createElement('button');
        btn.type='button';btn.textContent=label;
        btn.onclick=()=>{
          if(input.value.trim()&&!confirm('用示例替换当前内容？'))return;
          input.value=text;input.focus();
        };
        examples.append(btn);
      }
    }
  }
  source.onchange=update;update();input.focus();
  form.onsubmit=async e=>{
    e.preventDefault();
    if(busy||send.disabled)return;
    const text=input.value.trim(),sourceId=source.value,identity=JSON.stringify([sourceId,text]);
    if(!text){$('#panel-error').textContent='请填写请求内容';return}
    if(identity!==previous){previous=identity;key=crypto.randomUUID()}
    busy=true;form.inert=true;$('#panel-error').textContent='';
    try{
      let result;
      try{
        result=await ws('manualRequest',{sourceId,text,requestKey:key,revision:doc.revision});
      }catch(err){
        if(err.status!==409||!active())throw err;
        doc=await team.reloadConfiguration();
        if(!active())return;
        source.innerHTML=doc.sources.filter(s=>s.kind==='manual').map(s=>option(s.id,s.name,sourceId)).join('');
        source.value=sourceId;
        update();
        $('#panel-error').textContent=source.value?'分工或配置已变化，本次未提交。请核对最新订阅和接收方后再提交。':'原来源已变化，本次未提交。请重新选择来源。';
        return;
      }
      if(!active()){toast('请求已提交，请查看事件记录');return}
      if(result.state==='unmatched')throw Error('未命中启用的订阅，请检查匹配条件。');
      if(result.roleConflict){
        $('#panel').close();
        if(dirty.size||doc.revision!==config.revision)return toast('请求已接收，请在站内信中核对分配。');
        return await actions.teamResolve(result.id);
      }
      const recipient=role(result.roleId)?.name;
      if(result.state==='paused'){$('#panel').close();toast((recipient||'负责秘书')+'已暂停接单，等待恢复后处理。');return}
      if(result.state==='held')throw Error('订阅的交付范围冲突，请在事件记录中处理。');
      if(result.state!=='queued')throw Error('请求状态已变化，请查看事件记录。');
      $('#panel').close();toast(recipient?'请求已交给'+recipient+'，等待处理。':'请求已入队');
      if(!result.roleId||result.roleId===roleSession.roleId){navigate('secretary-chat');await refreshSecretary()}
    }catch(err){
      if(form.isConnected&&$('#panel').open)$('#panel-error').textContent=err.message;
      else toast(err.message,true);
    }finally{
      busy=false;form.inert=false;
    }
  };
};
