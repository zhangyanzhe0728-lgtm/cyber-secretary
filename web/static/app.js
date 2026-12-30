'use strict';
const $=selector=>document.querySelector(selector);
const esc=value=>String(value??'').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
let eventTypes=[];
const eventType=type=>eventTypes.find(item=>item.type===type);
let config={revision:0,dingtalk:{global:{reconnectSeconds:5},accounts:[]},sources:[],subscriptions:[]}, status={appliedRevision:0,sources:{}};
let editingSource=null, editingSubscription=null, deleting=null, loadingStatus=false, toastTimer;
let editingAccount=null;
let accountNicknames={};
const accountName=account=>accountNicknames[account?.profile]||account?.name||'';
async function refreshAccountNames(){
  accountNicknames=await api('dingtalk/account-nicknames');
  renderDingTalkSettings();renderSources();
}
let conversationRequest=0, conversationOptions=[], selectedConversations=new Map();
let conversationPage=1, conversationPages=1, conversationTotal=0, conversationQuery='', conversationsLoading=false;
let sourceKind='';
// 同一个实例中，标签页各自选择秘书。整页生命周期固定请求身份，旧请求不能跟随切换。
const roleSession=(()=>{
  const instance=document.querySelector('meta[name="workspace-instance"]')?.content||'';
  const key='secretary.tab.'+instance;
  let roleId,tabId;
  try{
    roleId=sessionStorage.getItem(key);
    // 工作台重载时保留本页的助手选择和草稿领取资格。新开和复制的页面分配独立标识。
    const resume=sessionStorage.getItem(key+'.resume');
    sessionStorage.removeItem(key+'.resume');
    if(performance.getEntriesByType('navigation')[0]?.type==='reload'&&/^[a-f0-9]{32}$/.test(resume))tabId=resume;
  }catch{}
  if(!roleId)roleId='default';
  return Object.freeze({key,roleId,tabId:tabId||crypto.randomUUID().replaceAll('-','')});
})();
async function api(path,body){
  const instance=document.querySelector('meta[name="workspace-instance"]')?.content;
  // 旧版不认识实例标识。新版页面也使用独立的写入协议标记，旧服务会拒绝它。
  const headers={'Content-Type':'application/json','X-Event-Config':instance?'2':'1'};
  if(instance)headers['X-Workspace-Instance']=instance;
  headers['X-Secretary-Tab']=roleSession.tabId;
  if(roleSession.roleId!=='default')headers['X-Secretary-Role']=roleSession.roleId;
  const response=await fetch('/api/'+path,body===undefined?{headers}:{method:'POST',headers,body:JSON.stringify(body)});
  if(instance&&(path!=='version'||body!==undefined)&&response.headers.get('X-Workspace-Instance')!==instance)
    throw new Error('工作台已重启，请刷新页面再继续。');
  const result=await response.json();
  if(!response.ok)throw Object.assign(new Error(result.error||'请求失败'),{
    status:response.status,originalRole:result.originalRole
  });
  return result;
}
function toast(message,error=false){clearTimeout(toastTimer);$('#toast').textContent=message;$('#toast').className=error?'toast-error':'';$('#toast').hidden=false;toastTimer=setTimeout(()=>$('#toast').hidden=true,5000);}
async function action(fn){try{await fn();}catch(error){toast(error.message,true);}}
function showError(selector,error){$(selector).textContent=error?error.message:'';$(selector).hidden=!error;}
function navigate(view){document.querySelectorAll('main>section').forEach(section=>section.hidden=section.id!=='view-'+view);document.querySelectorAll('nav button[data-view]').forEach(button=>button.classList.toggle('active',button.dataset.view===view));$('#breadcrumb').textContent=({sources:'事件源','event-types':'事件类型',subscriptions:'事件订阅','secretary-chat':'秘书会话',secretary:'秘书配置',tools:'工具与授权',records:'知识记录',inbox:'站内信',version:'版本与更新'})[view];workspaceEnter(view);}
function formatTime(value){return value?new Date(value).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'尚未检查';}
function renderConnection(){
  if(status.paused){
    $('#connection').textContent='迁入后已暂停接收';
    $('#connection').className='connection pending';
    return;
  }
  const pending=status.appliedRevision!==config.revision;
  const failed=Object.values(status.sources).some(source=>source.state==='error');
  $('#connection').textContent=status.appliedRevision>config.revision?'配置有更新 · 请刷新页面':pending?'配置已保存 · 事件接收待应用':failed?'事件接收配置已应用 · 接收异常':'事件接收配置已应用';
  $('#connection').className='connection'+(failed?' error':'')+(pending?' pending':'');
}
function renderDingTalkSettings(){
  document.querySelectorAll('[data-reconnect-seconds]').forEach(element=>element.textContent=config.dingtalk.global.reconnectSeconds);
  const select=$('#source-form').elements.accountId;
  if(select){
    const selected=select.value;
    select.innerHTML='<option value="">选择账号</option>'+config.dingtalk.accounts.map(account=>'<option value="'+esc(account.id)+'">'+esc(accountName(account))+'</option>').join('');
    select.value=config.dingtalk.accounts.some(account=>account.id===selected)?selected:'';
  }
  $('#account-list').innerHTML=config.dingtalk.accounts.map(account=>{
    const count=config.sources.filter(source=>source.kind==='dingtalk'&&source.config.accountId===account.id).reduce((total,source)=>total+source.config.conversations.length,0);
    return '<div class="account-entry"><div class="account-info"><div class="card-head"><strong>'+esc(accountName(account))+'</strong><span class="muted">'+count+' 个聊天</span></div><div class="card-id">'+esc(account.profile)+'</div></div><div class="card-actions"><button data-edit-account="'+esc(account.id)+'">编辑</button><button class="danger" data-delete-account="'+esc(account.id)+'">删除</button></div></div>';
  }).join('')||'<div class="empty">暂无账号</div>';
}
function render(){renderEventTypes();renderSourceTabs();renderSources();renderSubscriptions();renderConnection();renderDingTalkSettings();}
async function refreshStatus(){
  if(loadingStatus)return;
  loadingStatus=true;
  try{
    status=await api('status');renderSources();renderConnection();
    for(const badge of document.querySelectorAll('#subscription-list [data-timer-id]')){
      const timer=sourceBy(badge.dataset.timerId);
      if(timer)badge.textContent=schedules.subscriptionState(timer);
    }
  }
  finally{loadingStatus=false;}
}
async function save(next){
  config=await api('config',next);
  showDraft();
  render();
  if(secretaryHistoryLoaded)updateComposer();
  toast('已保存 v'+config.revision+' · 新配置在下次处理时应用');
  refreshStatus().catch(()=>{});
}
function renderSourceConfig(settings={}){
  conversationRequest++;
  const kind=$('#source-form').elements.kind.value;
  $('#source-config').replaceChildren($('#'+kind+'-config').content.cloneNode(true));
  renderDingTalkSettings();
  for(const input of $('#source-config').querySelectorAll('[name]')){
    input.value=settings[input.name]??'';
  }
  selectedConversations=new Map((settings.conversations||[]).map(item=>[item.id,{...item}]));
  $('#conversation-discovery').open=true;
  conversationOptions=[];
  conversationPage=1;conversationPages=1;conversationTotal=0;conversationQuery='';
  renderConversationOptions();
  loadConversations();
}
function readSourceConfig(){
  if(!selectedConversations.size)throw new Error('请至少选择一个聊天会话');
  return {accountId:$('#source-form').elements.accountId.value,conversations:[...selectedConversations.values()]};
}
function renderConversationOptions(){
  const results=$('#conversation-results');
  if(!results)return;
  results.innerHTML=conversationOptions.map(item=>'<label class="conversation-row"><input type="checkbox" data-conversation="'+esc(item.id)+'" '+(selectedConversations.has(item.id)?'checked':'')+' aria-label="选择'+esc(item.name)+'"><span class="conversation-info"><span>'+esc(item.name)+'</span><span class="card-id">'+esc(item.id)+'</span></span><span class="badge">'+(item.type==='direct'?'单聊':'群聊')+'</span></label>').join('');
  $('#conversation-page').textContent='共 '+conversationTotal+' 个 · '+conversationPage+' / '+conversationPages+' 页';
  $('#conversation-prev').disabled=conversationsLoading||conversationPage<=1;
  $('#conversation-next').disabled=conversationsLoading||conversationPage>=conversationPages;
  renderConversationSelection();
}
function renderConversationSelection(){
  $('#conversation-results').querySelectorAll('[data-conversation]').forEach(input=>input.checked=selectedConversations.has(input.dataset.conversation));
  $('#selected-count').textContent=selectedConversations.size;
  const list=$('#selected-conversations');
  for(const row of [...list.children])if(!selectedConversations.has(row.dataset.chat))row.remove();
  for(const item of selectedConversations.values()){
    if([...list.children].some(row=>row.dataset.chat===item.id))continue;
    const row=document.createElement('div');
    row.className='selected-conversation';
    row.dataset.chat=item.id;
    row.innerHTML='<div class="card-head"><span>'+(item.type==='direct'?'单聊':'群聊')+' · '+esc(item.name)+'</span><button type="button" data-remove-conversation="'+esc(item.id)+'" aria-label="移除'+esc(item.name)+'">移除</button></div>';
    if(item.type==='group')setupSenders(row,item);
    list.append(row);
  }
  if(!selectedConversations.size)list.innerHTML='<span class="muted">尚未选择</span>';
}
function setupSenders(row,item){
  const picker=document.createElement('details');
  picker.className='sender-picker';
  picker.innerHTML=`
    <summary>发送人 <span class="muted"></span></summary>
    <div class="conversation-search">
      <input type="search" placeholder="搜索成员名称或 ID" aria-label="查询发送人">
      <button type="button" data-query>查询</button>
      <button type="button" data-refresh>刷新成员</button>
    </div>
    <label class="check"><input type="checkbox" data-all>全选</label>
    <div class="sender-options"></div>
    <div role="status" class="muted"></div>
    <div class="conversation-pagination"><span class="muted"></span>
      <button type="button" data-prev>上一页</button><button type="button" data-next>下一页</button>
    </div>`;
  row.append(picker);
  row.insertAdjacentHTML('beforeend','<label class="check"><input type="checkbox" data-only-at-me="'+esc(item.id)+'" '+(item.onlyAtMe?'checked':'')+'>仅接收 @ 当前账号的消息</label>');
  const find=selector=>picker.querySelector(selector);
  const search=find('input[type=search]'), all=find('[data-all]'), options=find('.sender-options');
  const selected=new Map((item.senders||[]).map(member=>[member.id,member]));
  let members=[], matches=[], page=1, loaded=false, loading=false, complete=false, error='';
  function updateSelection(){
    if(selected.size)item.senders=[...selected.values()];
    else delete item.senders;
    const names=[...selected.values()].map(member=>member.name);
    find('summary span').textContent=names.length>2?'已选 '+names.length+' 人':names.join('、')||'所有人';
    const count=matches.filter(member=>selected.has(member.id)).length;
    all.checked=matches.length>0&&count===matches.length;
    all.indeterminate=count>0&&count<matches.length;
    all.disabled=!matches.length||loading||!complete;
    for(const input of options.querySelectorAll('input'))input.checked=selected.has(input.value);
  }
  function render(){
    const query=search.value.trim().toLowerCase();
    const directory=new Map(members.map(member=>[member.id,member]));
    for(const [id,member] of selected)if(!directory.has(id))directory.set(id,member);
    matches=[...directory.values()].filter(member=>member.name.toLowerCase().includes(query)||member.id.toLowerCase().includes(query));
    const pages=Math.max(1,Math.ceil(matches.length/10));
    page=Math.min(page,pages);
    const names=new Set(), duplicates=new Set();
    for(const {name} of directory.values()){
      if(names.has(name))duplicates.add(name);
      names.add(name);
    }
    options.innerHTML=matches.slice((page-1)*10,page*10).map(member=>
      '<label class="check"><input type="checkbox" value="'+esc(member.id)+'">'+esc(member.name)+(duplicates.has(member.name)?' · '+esc(member.id.slice(-6)):'')+'</label>').join('');
    options.scrollTop=0;
    find('[role=status]').textContent=loading?'正在加载…':error||(!complete?'仅查到部分群成员':matches.length?'':'未找到成员');
    find('.conversation-pagination span').textContent='共 '+matches.length+' 人 · '+page+' / '+pages+' 页';
    find('[data-prev]').disabled=page<=1;
    find('[data-next]').disabled=page>=pages;
    find('[data-refresh]').disabled=loading;
    updateSelection();
  }
  async function refresh(){
    if(loading)return;
    loading=true;error='';render();
    const accountId=$('#source-form').elements.accountId.value;
    try{
      const result=await api('dingtalk/members?'+new URLSearchParams({accountId,conversationId:item.id}));
      members=result.members;complete=result.complete;loaded=true;
    }catch(exc){error=exc.message;complete=false;}
    loading=false;render();
  }
  picker.ontoggle=()=>{if(picker.open&&!loaded)refresh();};
  find('[data-refresh]').onclick=refresh;
  const query=()=>{page=1;render();};
  search.oninput=query;
  search.onkeydown=event=>{if(event.key==='Enter'){event.preventDefault();query();}};
  find('[data-query]').onclick=query;
  find('[data-prev]').onclick=()=>{page--;render();};
  find('[data-next]').onclick=()=>{page++;render();};
  all.onchange=()=>{
    for(const member of matches){
      if(all.checked)selected.set(member.id,member);
      else selected.delete(member.id);
    }
    updateSelection();
  };
  options.onchange=event=>{
    const member=matches.find(member=>member.id===event.target.value);
    if(event.target.checked)selected.set(member.id,member);
    else selected.delete(member.id);
    updateSelection();
  };
  updateSelection();
}
async function loadConversations(query='',page=1){
  const request=++conversationRequest;
  const accountId=$('#source-form').elements.accountId.value;
  const message=$('#conversation-status');
  conversationQuery=query;conversationOptions=[];conversationsLoading=!!accountId;
  conversationPage=page;
  if(!accountId){conversationTotal=0;conversationPages=1;}
  renderConversationOptions();
  if(!accountId){message.textContent='先选择账号';return;}
  message.textContent='正在查询…';
  try{
    const result=await api('dingtalk/conversations?'+new URLSearchParams({accountId,q:query,page}));
    if(request!==conversationRequest||$('#source-form').elements.accountId.value!==accountId)return;
    conversationOptions=result.conversations;
    conversationPage=result.page;conversationPages=result.pageCount;conversationTotal=result.total;
    conversationsLoading=false;
    renderConversationOptions();
    message.textContent=(result.total?'':'未找到会话')+(result.complete?'':(result.total?'':' · ')+'仅查到部分会话');
  }catch(error){
    if(request===conversationRequest){conversationOptions=[];conversationTotal=0;conversationPage=1;conversationPages=1;conversationsLoading=false;renderConversationOptions();message.textContent=error.message;}
  }
}
function editSource(id){
  editingSource=id;
  const source=config.sources.find(s=>s.id===id);
  const form=$('#source-form');
  form.reset();showError('#source-error',null);
  form.elements.id.value=source?.id||newId('source');
  form.elements.id.readOnly=true;
  form.elements.name.value=source?.name||'';
  form.elements.kind.value=source?.kind||sourceKind||form.elements.kind.options[0].value;
  renderSourceConfig(source?.config||{accountId:config.dingtalk.accounts.length===1?config.dingtalk.accounts[0].id:''});
  $('#source-title').textContent=source?'编辑事件源':'添加事件源';
  $('#source-dialog').showModal();
}
function editAccount(id){
  editingAccount=id;
  const account=config.dingtalk.accounts.find(account=>account.id===id);
  const form=$('#account-form');
  form.reset();showError('#account-error',null);
  for(const key of ['id','name','profile'])form.elements[key].value=account?.[key]||'';
  if(!account)form.elements.id.value=newId('account');
  form.elements.id.readOnly=true;
  $('#account-title').textContent=account?'编辑账号':'添加账号';
  $('#account-dialog').showModal();
}
function currentEventRules(item,role=roleSession.roleId){
  return role==='default'?(config.eventHandlingRules?.[item.type]??item.handlingRules):item.handlingRules;
}
function renderEventHandling(item){
  const sections=currentEventRules(item).map(({title,rules})=>'<h3>'+esc(title)+'</h3><ul>'+rules.map(rule=>'<li>'+esc(rule)+'</li>').join('')+'</ul>').join('');
  const scope=team.multiple()?' · '+esc(team.name()):'';
  return '<details class="event-schema event-handling"><summary>处理规则'+scope+'</summary>'+(sections||'<p class="muted">暂无处理规则</p>')+'</details>';
}
let eventRulesDraft=null;
function addEventRuleSection(section={title:'',rules:[]}){
  const group=document.createElement('div');
  group.className='event-rule-section';
  group.innerHTML='<label>规则组标题<input data-rule-title maxlength="100" required></label><label>规则正文<textarea data-rule-lines rows="4" required></textarea></label><button type="button" data-remove-event-rule-section class="quiet">移除规则组</button>';
  group.querySelector('[data-rule-title]').value=section.title;
  group.querySelector('[data-rule-lines]').value=section.rules.join('\n');
  group.insertAdjacentHTML('beforeend','<button type="button" data-move="-1">上移</button><button type="button" data-move="1">下移</button><button type="button" data-clone>复制</button>');
  $('#event-rule-sections').append(group);
}
function editEventRules(type){
  const item=eventType(type);
  eventRulesDraft={type,revision:config.revision};
  $('#event-rules-title').textContent='编辑处理规则 · '+item.name+(team.multiple()?' · 仅对'+team.name('default')+'生效':'');
  $('#event-rule-sections').replaceChildren();
  currentEventRules(item,'default').forEach(addEventRuleSection);
  showError('#event-rules-error',null);
  $('#event-rules-dialog').showModal();
}
function eligibleChats(source,item){
  return (source?.config?.conversations||[]).filter(c=>!item?.conversationScope||
    (c.type===item.conversationScope&&!c.onlyAtMe));
}
function supportsEvent(source,item){
  return source?.kind===item.sourceKind&&(!item.conversationScope||eligibleChats(source,item).length>0)&&
    Object.entries(item.sourceFilter||{}).every(([key,v])=>source.config[key]===v);
}
let typeScope='active';
$('#type-tabs').onclick=e=>{
  const button=e.target.closest('[data-types]');
  if(button)renderEventTypes(button.dataset.types);
};
function renderEventTypes(scope=typeScope){
  typeScope=scope;
  const connected=eventTypes.filter(item=>config.sources.some(source=>supportsEvent(source,item)));
  $('#event-type-count').textContent=connected.length;
  for(const b of $('#type-tabs').children){
    b.setAttribute('aria-pressed',b.dataset.types===scope);
    b.querySelector('span').textContent=b.dataset.types==='active'?connected.length:eventTypes.length-connected.length;
  }
  const active=scope==='active';
  const kinds={string:'文本',number:'数字',boolean:'布尔',object:'对象',array:'数组'};
  $('#event-type-list').innerHTML=eventTypes.filter(item=>connected.includes(item)===active).map(item=>{
    const count=config.subscriptions.filter(s=>s.match.type===item.type).length;
    const edit=team.multiple()?'编辑'+team.name('default')+'的处理规则':'编辑处理规则';
    const actions=active?`<button type="button" data-edit-event-rules="${esc(item.type)}">${esc(edit)}</button>${cmd(count+' 条订阅','byType',item.type)}`:cmd('接入事件源','connectType',item.type,'primary');
    return `<article class="sheet type-item" data-type="${esc(item.type)}">
      <header><div><h2>${esc(item.name)} ${pill(item.sourceName)}</h2><small>${esc(item.type)}</small></div>
      <div class="line">${cmd('示例','example',item.type,'quiet')}${actions}</div></header>
      ${renderEventHandling(item)}`+'<details class="event-schema"><summary>数据结构</summary><div class="schema-scroll"><table><thead><tr><th>字段</th><th>名称</th><th>类型</th><th>约束</th><th>说明</th></tr></thead><tbody>'+item.fields.map(field=>'<tr><td><code>'+esc(field.path)+'</code></td><td>'+esc(field.name)+'</td><td>'+kinds[field.kind]+'</td><td>'+esc([field.required?'必填':'可选',field.nullable?'允许空值':'',field.values.length?'取值：'+field.values.join(' / '):''].filter(Boolean).join(' · '))+'</td><td>'+esc(field.description||'')+'</td></tr>').join('')+'</tbody></table></div></details></article>';
  }).join('')||empty(active?'暂无已接入的事件类型':'已接入全部事件类型');
}
async function submit(form,errorSelector,fn){
  const button=form.querySelector('[type="submit"]');
  button.disabled=true;showError(errorSelector,null);
  try{await fn();}
  catch(error){showError(errorSelector,error);}
  finally{button.disabled=false;}
}
$('#source-form').onsubmit=event=>{
  event.preventDefault();
  submit(event.target,'#source-error',async()=>{
    const f=event.target.elements;
    const source={id:f.id.value.trim(),name:f.name.value.trim(),kind:f.kind.value,config:readSourceConfig()};
    if(!editingSource&&config.sources.some(s=>s.id===source.id))throw new Error('来源 ID 已存在');
    await save({...config,sources:editingSource?config.sources.map(s=>s.id===editingSource?source:s):[...config.sources,source]});
    $('#source-dialog').close();
    if(!$('#view-event-types').hidden)renderEventTypes('active');
  });
};
$('#global-form').onsubmit=event=>{
  event.preventDefault();
  submit(event.target,'#global-error',async()=>{
    const next=structuredClone(config);
    next.dingtalk.global.reconnectSeconds=Number(event.target.elements.reconnectSeconds.value);
    await save(next);$('#global-dialog').close();
  });
};
$('#account-form').onsubmit=event=>{
  event.preventDefault();
  submit(event.target,'#account-error',async()=>{
    const f=event.target.elements;
    const account={id:f.id.value.trim(),name:f.name.value.trim(),profile:f.profile.value.trim()};
    const next=structuredClone(config);
    if(!editingAccount&&next.dingtalk.accounts.some(item=>item.id===account.id))throw new Error('账号 ID 已存在');
    next.dingtalk.accounts=editingAccount?next.dingtalk.accounts.map(item=>item.id===editingAccount?account:item):[...next.dingtalk.accounts,account];
    await save(next);
    refreshAccountNames().catch(()=>{});
    if(!editingAccount&&$('#source-dialog').open){
      const select=$('#source-form').elements.accountId;
      select.value=account.id;select.dispatchEvent(new Event('change',{bubbles:true}));
    }
    $('#account-dialog').close();
  });
};
function deleteItem(kind,id){
  if(kind==='source'&&config.subscriptions.some(s=>s.match.sourceId===id)){toast('请先删除关联订阅，再删除该事件源。',true);return;}
  if(kind==='account'&&config.sources.some(s=>s.kind==='dingtalk'&&s.config.accountId===id)){toast('请先移除关联聊天来源，再删除该账号。',true);return;}
  deleting={kind,id};showError('#delete-error',null);
  $('#delete-message').textContent='删除'+({source:'来源',subscription:'订阅',account:'账号'}[kind])+'「'+id+'」？';
  $('#delete-dialog').showModal();
}
$('#confirm-delete').onclick=async()=>{
  const button=$('#confirm-delete');button.disabled=true;
  try{
    const next=structuredClone(config);
    if(deleting.kind==='account')next.dingtalk.accounts=next.dingtalk.accounts.filter(item=>item.id!==deleting.id);
    else{const field=deleting.kind==='source'?'sources':'subscriptions';next[field]=next[field].filter(item=>item.id!==deleting.id);}
    await save(next);$('#delete-dialog').close();
  }
  catch(error){showError('#delete-error',error);}
  finally{button.disabled=false;}
};
document.addEventListener('click',event=>{
  const button=event.target.closest('button');if(!button)return;
  action(async()=>{
    if(button.dataset.view)navigate(button.dataset.view);
    if(button.id==='search-conversations')loadConversations($('#conversation-query').value.trim());
    if(button.id==='conversation-prev')loadConversations(conversationQuery,conversationPage-1);
    if(button.id==='conversation-next')loadConversations(conversationQuery,conversationPage+1);
    if(button.dataset.removeConversation){selectedConversations.delete(button.dataset.removeConversation);renderConversationSelection();}
    if(button.hasAttribute('data-open-global')){
      $('#global-form').elements.reconnectSeconds.value=config.dingtalk.global.reconnectSeconds;
      showError('#global-error',null);$('#global-dialog').showModal();
    }
    if(button.hasAttribute('data-open-accounts')){renderDingTalkSettings();$('#accounts-dialog').showModal();}
    if(button.dataset.editAccount)editAccount(button.dataset.editAccount);
    if(button.dataset.deleteAccount)deleteItem('account',button.dataset.deleteAccount);
    if(button.hasAttribute('data-source-kind')){sourceKind=button.dataset.sourceKind;renderSourceTabs();renderSources();}
    if(button.dataset.close)$('#'+button.dataset.close).close();
    if(button.dataset.editSource)openSource(button.dataset.editSource);
    if(button.dataset.editEventRules)editEventRules(button.dataset.editEventRules);
    if(button.id==='add-event-rule-section')addEventRuleSection();
    if(button.id==='restore-event-rules'){
      if(!confirm('将现有规则替换为以下默认值，保存后生效。\n'+JSON.stringify(eventType(eventRulesDraft.type).handlingRules,null,2)))return;
      $('#event-rule-sections').replaceChildren();
      eventType(eventRulesDraft.type).handlingRules.forEach(addEventRuleSection);
    }
    if(button.hasAttribute('data-remove-event-rule-section')&&confirm('移除这个规则组？保存后生效。'))button.closest('.event-rule-section').remove();
    if(button.hasAttribute('data-remove-condition'))button.closest('.condition-row').remove();
    if(button.dataset.deleteSource)deleteItem('source',button.dataset.deleteSource);
    if(button.dataset.deleteSubscription)deleteItem('subscription',button.dataset.deleteSubscription);
  });
});
$('#event-rules-form').onsubmit=event=>{
  event.preventDefault();
  submit(event.currentTarget,'#event-rules-error',async()=>{
    const {type,revision}=eventRulesDraft;
    const next=structuredClone(config);
    next.revision=revision;
    next.eventHandlingRules??={};
    const sections=[...$('#event-rule-sections').children].map(group=>({
      title:group.querySelector('[data-rule-title]').value.trim(),
      rules:group.querySelector('[data-rule-lines]').value.split('\n').map(line=>line.trim()).filter(Boolean),
    }));
    if(JSON.stringify(sections)===JSON.stringify(eventType(type).handlingRules))delete next.eventHandlingRules[type];
    else next.eventHandlingRules[type]=sections;
    await save(next);
    $('#event-rules-dialog').close();
  });
};

$('#source-config').addEventListener('change',event=>{
  if(event.target.name==='accountId'){
    selectedConversations.clear();conversationOptions=[];renderConversationOptions();
    $('#conversation-discovery').open=true;
    $('#conversation-query').value='';loadConversations();
  }
  if(event.target.hasAttribute('data-conversation')){
    const id=event.target.dataset.conversation;
    if(event.target.checked)selectedConversations.set(id,{...conversationOptions.find(item=>item.id===id)});
    else selectedConversations.delete(id);
    renderConversationSelection();
  }
  if(event.target.hasAttribute('data-only-at-me')){
    const item=selectedConversations.get(event.target.dataset.onlyAtMe);
    if(event.target.checked)item.onlyAtMe=true;
    else delete item.onlyAtMe;
  }
});
$('#source-config').addEventListener('keydown',event=>{
  if(event.target.id==='conversation-query'&&event.key==='Enter'){event.preventDefault();loadConversations(event.target.value.trim());}
});
$('#source-dialog').addEventListener('close',()=>conversationRequest++);
$('#add-source').onclick=()=>pickSource();
$('#add-account').onclick=()=>editAccount(null);
$('#source-tabs').onkeydown=event=>{
  const tabs=Array.from($('#source-tabs').children);
  const index=tabs.indexOf(event.target);
  if(index<0||!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
  event.preventDefault();
  const next=event.key==='Home'?0:event.key==='End'?tabs.length-1:(index+(event.key==='ArrowRight'?1:-1)+tabs.length)%tabs.length;
  tabs[next].click();tabs[next].focus();
};
$('#source-form').elements.kind.onchange=()=>renderSourceConfig();
let initialConfiguration=null;
function ensureConfiguration(){
  return initialConfiguration||=(async()=>{
    try{[config,eventTypes]=await Promise.all([api('config'),api('event-types')]);render();refreshAccountNames().catch(()=>{});}
    catch(error){initialConfiguration=null;throw error;}
  })();
}
window.addEventListener('DOMContentLoaded',()=>action(async()=>{await ensureConfiguration();await refreshStatus()}));
setInterval(()=>refreshStatus().catch(()=>{$('#connection').textContent='本地服务未连接';$('#connection').className='connection error';}),3000);
