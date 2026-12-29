'use strict';
let agentToolDrafts=[],editingAgentTool=null;
let toolsSettingsLoaded=false;
const agentEditor=new SessionSettingsForm($('#agent-session-settings'),'agent');
async function fillToolsSettings(){
  if(toolsSettingsLoaded)return;
  if(!config.secretary)await ensureConfiguration();
  if(!secretaryToolDefinitions)secretaryToolDefinitions=await api('secretary/tools');
  await loadSessionCatalog();
  if(toolsSettingsLoaded)return;
  renderSecretaryTools(config.secretary.mcpServers);
  agentToolDrafts=structuredClone(config.agentTools||[]);
  renderAgentTools();
  toolsSettingsLoaded=true;
  updateToolStatus();
}
const agentControlNames=[...automaticToolChoices.map(t=>t.id),'report_to_caller'];
function toolCard(definition,label){
  const row=document.createElement('div');row.className='secretary-tool';row.dataset.toolName=definition.name;
  row.innerHTML='<div class="secretary-tool-heading"><div class="tool-name-group"><label class="check"><input data-tool-enabled type="checkbox"><span data-tool-label>'+esc(label)+'</span></label><button type="button" class="quiet tool-name" data-tool-toggle aria-expanded="false">▸ '+esc(definition.name)+'</button></div><div class="tool-status"></div><div class="agent-tool-actions"></div></div><div class="secretary-tool-body" hidden><div data-tool-identity></div><label>工具说明<textarea data-tool-description rows="3"></textarea></label><div class="card-id">输入参数</div><div class="tool-parameters-scroll"><table class="tool-parameters"><colgroup><col class="parameter-name"><col class="parameter-type"><col class="parameter-required"><col></colgroup><thead><tr><th>字段</th><th>类型</th><th>必填</th><th>说明</th></tr></thead><tbody>'+Object.entries(definition.inputSchema.properties).map(([name,field])=>'<tr><td>'+esc(name)+'</td><td>'+esc(field.type)+'</td><td>'+(definition.inputSchema.required.includes(name)?'是':'否')+'</td><td>'+esc(field.description||'')+'</td></tr>').join('')+'</tbody></table></div><div data-tool-footer></div></div>';
  const toggle=row.querySelector('[data-tool-toggle]'),body=row.querySelector('.secretary-tool-body');
  const complete=document.createElement('details');complete.className='runtime-section';complete.innerHTML='<summary>完整工具定义（含系统调用约定）</summary><pre data-full-definition></pre>';
  body.append(complete);
  const showDefinition=()=>{row.querySelector('[data-full-definition]').textContent=JSON.stringify({...definition,description:row.querySelector('[data-tool-description]').value},null,2);};
  complete.ontoggle=()=>{if(complete.open&&!row.dataset.agent)showDefinition();};
  row.querySelector('[data-tool-description]').addEventListener('input',()=>{if(!row.dataset.agent)showDefinition();});
  toggle.onclick=()=>{body.hidden=!body.hidden;toggle.setAttribute('aria-expanded',String(!body.hidden));toggle.textContent=(body.hidden?'▸ ':'▾ ')+row.dataset.toolName;};
  return row;
}
function renderSecretaryTools(servers){
  const panel=$('#secretary-tools');panel.replaceChildren();
  const labels=Object.fromEntries([...builtinToolChoices,...automaticToolChoices].map(tool=>[tool.id,tool.displayName]));
  labels.report_to_caller='回报发起方';
  for(const definition of secretaryToolDefinitions){
    const configured=servers.events.tools.find(tool=>tool.name===definition.name);
    const row=toolCard(definition,labels[definition.name]||definition.name);
    const fixed=agentControlNames.includes(definition.name);
    row.querySelector('[data-tool-enabled]').checked=fixed||!!servers.events.enabled&&!!configured;
    row.querySelector('[data-tool-enabled]').disabled=fixed;
    row.querySelector('[data-tool-description]').value=configured?.description??definition.description;
    row.querySelector('[data-tool-description]').readOnly=fixed;

    if(fixed){
      row.querySelector('[data-tool-enabled]').hidden=true;
      row.classList.add('fixed-tool');
    }
    if(definition.name==='get_event_definition'){
      row.querySelector('[data-tool-footer]').innerHTML='<button type="button" class="quiet">查看事件类型 →</button>';
      row.querySelector('[data-tool-footer] button').onclick=()=>navigate('event-types');
    }
    panel.append(row);
  }
}
function readSecretaryTools(){
  const tools=[];
  for(const row of $('#secretary-tools').children){
    if(agentControlNames.includes(row.dataset.toolName)||!row.querySelector('[data-tool-enabled]').checked)continue;
    const definition=secretaryToolDefinitions.find(tool=>tool.name===row.dataset.toolName);
    const description=row.querySelector('[data-tool-description]').value.trim();
    if(!description)throw new Error('工具说明不能为空');
    tools.push({...structuredClone(definition),description});
  }
  const events={enabled:tools.length>0,tools};
  return {events};
}
$('#tools-form').onsubmit=event=>{
  event.preventDefault();if(!dirty.has('tools'))return;
  submit(event.target,'#tools-error',async()=>{
    if(!toolsSettingsLoaded)throw new Error('配置仍在加载，请稍后保存');
    const next=structuredClone(config);
    next.secretary.mcpServers=readSecretaryTools();
    next.agentTools=structuredClone(agentToolDrafts);
    const ids=new Set(next.agentTools.map(tool=>tool.id));
    const builtinIds=new Set(builtinToolChoices.map(tool=>tool.id));
    next.secretary.availableTools=next.secretary.availableTools.filter(id=>builtinIds.has(id)||ids.has(id));
    await save(next);clearDirty('tools');action(()=>renderToolsIndex());
    if(secretarySettingsLoaded)secretaryEditor.renderAvailableTools(secretaryEditor.selectedTools().filter(id=>builtinIds.has(id)||ids.has(id)),[...builtinToolChoices,...config.agentTools]);
  });
};
function renderAgentTools(){
  const panel=$('#agent-tools');panel.replaceChildren();
  for(const tool of agentToolDrafts){
    const definition={name:tool.name,inputSchema:{required:[],properties:{}}};
    const row=toolCard(definition,tool.displayName);
    row.dataset.agent='true';row.dataset.toolId=tool.id;
    let definitionSequence=0,definitionTimer;
    async function refreshDefinition(){
      const sequence=++definitionSequence;
      row.querySelector('[data-full-definition]').textContent='正在加载当前表单的工具定义…';
      try{
        const actual=await api('agent-tools/definition',structuredClone(tool));
        if(sequence!==definitionSequence||!row.isConnected)return;
        row.querySelector('[data-full-definition]').textContent=JSON.stringify(actual,null,2);
        row.querySelector('tbody').innerHTML=Object.entries(actual.inputSchema.properties).map(([name,field])=>'<tr><td>'+esc(name)+'</td><td>'+esc(field.type)+'</td><td>'+(actual.inputSchema.required.includes(name)?'是':'否')+'</td><td>'+esc(field.description)+(field.enum?'；可选：'+field.enum.map(esc).join('、'):'')+'</td></tr>').join('');
      }catch(error){if(sequence===definitionSequence){row.querySelector('[data-full-definition]').textContent='预览失败：'+error.message;row.querySelector('tbody').innerHTML='<tr><td colspan="4">'+esc(error.message)+'</td></tr>';}}
    }
    row.addEventListener('input',()=>{definitionSequence++;clearTimeout(definitionTimer);row.querySelector('[data-full-definition]').textContent='配置已修改，正在更新预览…';definitionTimer=setTimeout(refreshDefinition,250);});
    row.querySelector('.agent-tool-actions').innerHTML='<button type="button" data-agent-config>Agent 配置</button><button type="button" class="quiet danger" data-remove>移除</button>';
    row.querySelector('[data-tool-enabled]').checked=tool.enabled;
    row.querySelector('[data-tool-enabled]').onchange=event=>tool.enabled=event.target.checked;
    row.querySelector('[data-tool-identity]').innerHTML='<div class="form-grid"><label>显示名称<input data-display-name required></label><label>调用名称<input data-call-name required pattern="[a-zA-Z][a-zA-Z0-9_-]{0,63}"></label></div>';
    row.querySelector('[data-tool-identity]').insertAdjacentHTML('beforeend','<small>'+esc(tool.id)+cmd('复制标识','copy',tool.id,'quiet')+'</small>');
    row.querySelector('[data-tool-identity]').insertAdjacentHTML('beforeend','<label class="check"><input type="checkbox" data-subscription-only>仅允许在选用了此工具的订阅中发起或继续任务</label>');
    const restricted=row.querySelector('[data-subscription-only]');
    restricted.checked=!!tool.subscriptionOnly;
    restricted.onchange=()=>{tool.subscriptionOnly=restricted.checked};
    row.querySelector('[data-display-name]').value=tool.displayName;
    row.querySelector('[data-display-name]').oninput=event=>{tool.displayName=event.target.value;row.querySelector('[data-tool-label]').textContent=tool.displayName;};
    row.querySelector('[data-call-name]').value=tool.name;
    row.querySelector('[data-call-name]').oninput=event=>{tool.name=event.target.value;row.dataset.toolName=tool.name;row.querySelector('[data-tool-toggle]').textContent='▾ '+tool.name;};
    row.querySelector('[data-tool-description]').value=tool.description;
    row.querySelector('[data-tool-description]').oninput=event=>tool.description=event.target.value;
    row.querySelector('[data-tool-footer]').innerHTML='<p class="agent-tool-meta">执行 Agent 按任务要求调用 report_to_caller，命中已启用的「回复调用方」订阅后投递。</p>';
    row.querySelector('[data-agent-config]').onclick=()=>action(()=>editAgentTool(tool));
    row.querySelector('[data-remove]').onclick=()=>{
      if(agentToolDrafts.some(item=>item.id!==tool.id&&(item.availableTools||[]).includes(tool.id))){showError('#tools-error',new Error('此工具已被其他 Agent 引用，请先在 Agent 配置中移除引用'));return;}
      if(!confirm('移除工具 '+tool.displayName+'？保存后生效。'))return;markDirty('tools');agentToolDrafts=agentToolDrafts.filter(item=>item.id!==tool.id);renderAgentTools();
    };
    panel.append(row);
    refreshDefinition();
  }
  $('#agent-group').hidden=!agentToolDrafts.length;
  updateToolStatus();
}
function addAgentProject(project={id:'',cwd:''}){
  const row=document.createElement('div');row.className='agent-project';
  row.innerHTML='<label>项目名称<input data-project-id required></label><label>工作目录<input data-project-cwd required></label><button type="button" class="quiet">移除</button>';
  row.querySelector('[data-project-id]').value=project.id;
  row.querySelector('[data-project-cwd]').value=project.cwd;
  row.querySelector('button').onclick=()=>row.remove();
  $('#agent-projects').append(row);
}
function agentLocalChoices(){
  return registry.tools.filter(t=>t.readOnlyHint===true&&(!t.subscriptionOnly||t.delegable)).map(t=>({
    id:localName(t.name),displayName:t.displayName||t.name,enabled:!!config.extensions?.local?.includes(t.name)
  }));
}
async function editAgentTool(tool){
  await Promise.all([loadSessionCatalog(),registryReady]);
  editingAgentTool=tool?.id||null;
  const form=$('#agent-tool-form');form.reset();showError('#agent-tool-error',null);
  $('#agent-tool-title').textContent=tool?'Agent 配置 · '+tool.displayName:'添加工具';
  $('#agent-tool-common').hidden=!!tool;
  const values=tool||{...structuredClone(sessionDefaults),displayName:'',name:'agent_'+crypto.randomUUID().slice(0,8),description:''};
  for(const [key,value] of Object.entries(values))if(form.elements[key])form.elements[key].value=value;
  $('#agent-projects').replaceChildren();
  for(const project of tool?.projects||[])addAgentProject(project);
  agentEditor.fill(values,[...builtinToolChoices,...agentLocalChoices(),...agentToolDrafts]);
  const processor=connections.entries().find(p=>p.id===agentEditor.provider);
  $('#agent-scope').textContent=processor&&!processor.nativeThreads?
    '新任务随发起方使用 '+processor.shortName+'，在临时目录中执行。可用工具以工作台授权为准。':'委派使用发起方的助手。修改模板只影响新建的任务。';
  $('#agent-tool-dialog').showModal();
  loadCodexOptions().catch(()=>{});
}
$('#add-agent-tool').onclick=()=>panel('添加工具',`<div class="tiles add-types">
  <button type="button" data-op="addAgent"><strong>Agent 工具</strong><small>创建执行任务的 Agent，配置指令和可用工具。</small></button>
  <button type="button" data-op="provider" data-key=""><strong>外部 MCP</strong><small>连接已有服务，选择要授权给秘书的只读工具。</small></button>
</div>`);
$('#add-agent-project').onclick=()=>addAgentProject();
$('#agent-tool-form').onsubmit=event=>{
  event.preventDefault();showError('#agent-tool-error',null);
  try{
    const form=event.target,tool={id:editingAgentTool||'agent_'+crypto.randomUUID().replaceAll('-',''),enabled:true};
    for(const key of ['displayName','name','description'])tool[key]=form.elements[key].value.trim();
    Object.assign(tool,agentEditor.read());
    if([...builtinToolChoices.map(item=>item.id),...agentControlNames,'reply_to_origin',...registry.tools.map(t=>localName(t.name))].includes(tool.name)||agentToolDrafts.some(item=>item.id!==tool.id&&item.name===tool.name))throw new Error('调用名称不能重复');
    tool.projects=Array.from($('#agent-projects').children).map(row=>({id:row.querySelector('[data-project-id]').value.trim(),cwd:row.querySelector('[data-project-cwd]').value.trim()}));
    if(new Set(tool.projects.map(item=>item.id)).size!==tool.projects.length)throw new Error('项目名称不能重复');
    if(editingAgentTool){
      const previous=agentToolDrafts.find(item=>item.id===editingAgentTool);
      tool.enabled=previous.enabled;
      if(previous.subscriptionOnly)tool.subscriptionOnly=true;
      agentToolDrafts=agentToolDrafts.map(item=>item.id===editingAgentTool?tool:item);
    }
    else agentToolDrafts.push(tool);
    markDirty('tools');renderAgentTools();$('#agent-tool-dialog').close();toast('已更新，请保存工具配置');
  }catch(error){showError('#agent-tool-error',error);}
};

let toolsView='list', scopedTools=null, loadedTools=null, checkingTools=false, healthRequest=0;
function loadBadge(name){
  if(checkingTools)return pill('检查中');
  if(scopedTools)return scopedTools.has(name)?pill('按轮加载','ok'):pill('未配置');
  if(!loadedTools)return pill('加载待核实','warn');
  return loadedTools.has(name)?pill('秘书已加载','ok'):pill('未加载');
}
function toolPresentation(){
  const cfg=config.secretary, events=cfg.mcpServers.events;
  const builtins=builtinToolChoices.map(t=>({...t,name:t.id,enabled:events.enabled&&events.tools.some(d=>d.name===t.id)}));
  const tools=[...builtins,...config.agentTools];
  const active=tools.filter(t=>t.enabled&&cfg.availableTools.includes(t.id));
  const scopes=config.subscriptions.flatMap(s=>(s.grants||[]).map((grant,index)=>({grant,sub:s,index})));
  for(const sub of config.subscriptions)if(sub.groupTarget)scopes.push({grant:sub.groupTarget,sub,index:'group'});
  for(const sub of config.subscriptions)if(sub.selfTarget)scopes.push({grant:sub.selfTarget,sub,index:'self'});
  for(const sub of config.subscriptions)if(sub.caseBinding){
    for(const tool of sub.tools)scopes.push({grant:tool,sub,index:'case'});
  }
  return {tools,active,scopes};
}
function toolPermission(enabled,off='未授权'){
  return team.multiple()?(enabled?'工作台已允许':off):(enabled?'已授权秘书':off);
}
function updateToolStatus(){
  if(!config.secretary)return;
  const {tools,active,scopes}=toolPresentation();
  for(const row of document.querySelectorAll('#tools-form .secretary-tool')){
    const name=row.dataset.toolName;
    const tool=tools.find(t=>t.id===(row.dataset.toolId||name));
    const allowed=tool&&config.secretary.availableTools.includes(tool.id);
    const checked=row.querySelector('[data-tool-enabled]').checked;
    const status=row.querySelector('.tool-status');
    if(!row.dataset.agent&&agentControlNames.includes(name)){
      status.innerHTML=name==='report_to_caller'?pill('仅工具 Agent'):pill('固定启用')+loadBadge(name);
      continue;
    }
    const changed=!tool||tool.enabled!==checked||tool.name!==name;
    status.innerHTML=(changed?pill('未保存','warn'):'')+pill(checked?'已启用':'已停用')+
      pill(toolPermission(allowed,team.multiple()?'工作台未允许':'秘书未授权'))+(tool?.name===name?loadBadge(name):'');
  }
  const scoped=scopes.some(({sub,index})=>Number.isInteger(index)&&sub.enabled);
  const ready=active.some(t=>t.name==='reply_dingtalk_message');
  $('#scoped-tools').innerHTML=`<div class="tool-line"><div><strong>引用回复原群</strong><small>reply_to_origin</small></div>
    <div class="tool-status">${pill(!scoped?'无有效授权':ready?'仅限预授权范围':'需启用并授权钉钉回复消息')}${loadBadge('reply_to_origin')}</div>
    ${cmd('查看授权','viewAccess','','quiet')}</div>`;
}
function extensionList(){
  const providers=config.extensions?.mcp||[],locals=config.extensions?.local||[];
  const content=providers.map((p,i)=>`<section class="tool-group"><header class="line"><h2>${esc(p.name)} ${pill('MCP')}</h2>
    ${cmd('编辑服务','provider',i)}${cmd('移除','removeProvider',i,'danger')}</header>
    ${p.tools.map(t=>`<div class="tool-line"><details><summary>${esc(t.name)}</summary><p>${esc(t.description)}</p>${pretty(t.inputSchema)}</details>
      <div class="tool-status">${pill('只读')}${pill(toolPermission(p.enabled,'未启用'))}${loadBadge('ext_'+p.name+'_'+t.name)}</div></div>`).join('')||'<small>尚未选择工具</small>'}</section>`).join('');
  const local=registry.tools.map(t=>`<div class="tool-line"><details><summary><strong>${esc(t.displayName||t.name)}</strong></summary>
    <small>${esc(localName(t.name))}</small><p>${esc(t.description)}</p>${pretty(t.inputSchema)}</details>
    <div class="tool-status">${t.readOnlyHint?pill('只读'):''}${pill(toolPermission(locals.includes(t.name)))}${loadBadge(localName(t.name))}${t.subscriptionOnly?pill('需订阅授权'):''}</div>
    <div class="line">${localToolActions.get(t.name)?.(locals.includes(t.name))||''}
    ${cmd(locals.includes(t.name)?'撤销授权':'授权秘书','localTool',t.name)}</div></div>`).join('');
  const owner=(registry.ownerTools||[]).map(t=>`<div class="tool-line"><details><summary><strong>${esc(t.displayName)}</strong></summary><small>${esc(t.publicName)}</small><p>${esc(t.description)}</p></details>
    <div class="tool-status">${pill('仅本人会话')}${loadBadge(t.publicName)}</div></div>`).join('');
  $('#extension-tools').innerHTML=(owner?`<section class="tool-group"><h2>会话配置助手</h2>${owner}</section>`:'')+content+(local?`<section class="tool-group"><h2>本地工具</h2>${local}</section>`:'');
}
function renderToolAccess(){
  const {tools,scopes}=toolPresentation();
  const accessRow=(title,details,scope,buttons)=>`<div class="tool-line"><div><strong>${esc(title)}</strong><small>${esc(details)}</small></div><div class="tool-status">${scope}</div><div class="line">${buttons}</div></div>`;
  const principal=(name,settings,action,description='会话可调用的工具')=>{
    const selected=[...tools,...agentLocalChoices()].filter(t=>(settings.availableTools||[]).includes(t.id));
    return accessRow(name,settings.enabled===false?'已停用':description,
      selected.map(t=>pill(t.displayName+(t.enabled?'':' · 总开关已关闭'))).join('')||'仅固定工具',action);
  };
  const secretary=principal(team.multiple()?'工作台':'秘书',config.secretary,cmd('秘书配置','editPrincipal',''),
    team.multiple()?'所有秘书的授权上限':'会话可调用的工具');
  const actual=scopedTools||loadedTools;
  const names=new Map([...tools,...agentLocalChoices()].map(t=>[t.name||t.id,t.displayName]));
  const scope=team.multiple()?accessRow(team.name(),scopedTools?'自动任务按轮加载':'自动任务助手已加载',
    checkingTools?'正在核对…':!actual?'暂未核实':([...actual].map(t=>pill(names.get(t)||t)).join('')||'暂无工具'),
    cmd('分工设置','teamEdit')):'';
  const agents=config.agentTools.map(t=>principal(t.displayName,t,cmd('Agent 配置','editPrincipal',t.id))).join('');
  const rules=scopes.map(({sub,grant,index})=>{
    const label=(team.multiple()?team.name(team.owner(sub.id))+' · ':'')+(sub.name||sub.id);
    if(index==='case'){
      const enabled=(config.extensions?.local||[]).some(name=>localName(name)===grant);
      const state=!sub.enabled?'订阅停用':!enabled?'工具未授权':'';
      return accessRow(caseTools[grant],label,
        pill(caseApproval(sub,grant),!state&&sub.autoTools?.includes(grant)?'ok':'')+(state?pill(state,'warn'):''),
        cmd('调整授权','caseAccess',sub.id));
    }
    if(index==='group'||index==='self')return accessRow(index==='self'?'本人通知 · '+selfLabel(grant):'群通知 · '+noticeLabel(grant),label,
      pill('每个事件一条')+pill(sub.enabled?'预授权':'订阅停用',sub.enabled?'ok':''),
      cmd('查看订阅','editSub',sub.id)+cmd('撤销','revoke',JSON.stringify([sub.id,index]),'danger'));
    const source=sourceBy(sub.match.sourceId);
    const group=source?.config.conversations?.find(c=>c.id===grant.conversationId);
    const account=config.dingtalk.accounts.find(a=>a.id===grant.accountId);
    const tool=tools.find(t=>t.name===grant.tool);
    return accessRow((tool?.displayName||grant.tool)+' → '+(group?.name||grant.conversationId),
      [source?.name,accountName(account)||grant.accountId,label].filter(Boolean).join(' · '),
      pill('引用回复原消息')+pill(sub.enabled?'预授权':'订阅停用',sub.enabled?'ok':''),
      cmd('查看订阅','editSub',sub.id)+cmd('撤销','revoke',JSON.stringify([sub.id,index]),'danger'));
  }).join('');
  const external=(config.extensions?.mcp||[]).map((p,i)=>accessRow(p.name+' · MCP',
    p.enabled?'秘书 · 只读':'服务已停用',p.tools.map(t=>pill(t.name)).join('')||'未选工具',cmd('编辑授权','provider',i))).join('')+
    (config.extensions?.local||[]).map(name=>accessRow(registry.tools.find(t=>t.name===name)?.displayName||name,'秘书 · 本地工具',pill('已授权'),cmd('撤销','localTool',name,'danger'))).join('');
  $('#tool-access').innerHTML=`<section class="tool-group"><h2>会话授权</h2>${scope}${secretary}${agents}
    <small>Agent 结果查询和对话固定启用，回报发起方仅工具 Agent 可用。</small></section>
    <section class="tool-group" id="grant-scopes"><h2>订阅授权 ${pill(scopes.length+' 项')}</h2>${rules||'<small>暂无预授权，可在事件订阅的「工具与授权」中配置。</small>'}</section>
    ${external?'<section class="tool-group"><h2>扩展授权</h2>'+external+'</section>':''}`;
}
function switchTools(view){
  toolsView=view;
  $('#tools-form').hidden=view!=='list'||!toolsSettingsLoaded;
  $('#tool-access').hidden=view!=='access'||!config.secretary;
  for(const b of document.querySelectorAll('[data-tools-view]'))b.setAttribute('aria-pressed',b.dataset.toolsView===view);
  if(view==='access'&&config.secretary)renderToolAccess();
}
async function renderToolsIndex(view=toolsView){
  const seq=++healthRequest;
  const notice=$('#tools-loading');
  notice.hidden=toolsSettingsLoaded;
  notice.textContent='正在读取工具配置…';
  switchTools(view);
  try{await fillToolsSettings();await registryReady}
  catch(err){if(seq===healthRequest){notice.textContent=err.message;notice.hidden=false}return}
  if(seq!==healthRequest)return;
  notice.hidden=true;
  switchTools(toolsView);
  checkingTools=true;
  updateToolStatus();
  extensionList();
  let status;
  try{status=await api('secretary/tools-status')}catch{status=null}
  if(seq!==healthRequest)return;
  scopedTools=status?.state==='configured'?new Set(status.tools.map(t=>t.name)):null;
  const server=status?.servers?.find(s=>s.name==='secretary_events');
  loadedTools=server?.tools?new Set(Array.isArray(server.tools)?server.tools.map(t=>typeof t==='string'?t:t.name):Object.keys(server.tools)):null;
  checkingTools=false;
  updateToolStatus();
  if(team.multiple()&&toolsView==='access')renderToolAccess();
  extensionList();
}
$('#tools-form').addEventListener('change',e=>{
  if(e.target.matches('[data-tool-enabled],[data-call-name]'))updateToolStatus();
});
$('#tool-tabs').onclick=e=>{
  const button=e.target.closest('[data-tools-view]');
  if(button)switchTools(button.dataset.toolsView);
};
