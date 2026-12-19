'use strict';
let runtimeSelection='',runtimeJob='',runtimeProvider='',runtimeSequence=0;
const configurationNames={perTurn:'每轮按当前配置执行',applied:'会话配置已应用',pending:'会话配置待应用',error:'会话配置应用异常',disabled:'会话已停用',notCreated:'尚未创建会话'};
function configurationLabel(state){return configurationNames[state?.state]||'会话配置状态未知';}
function runtimeSection(title,value){
  const section=document.createElement('details');section.className='runtime-section';
  const summary=document.createElement('summary');summary.textContent=title;
  const pre=document.createElement('pre');pre.textContent=typeof value==='string'?value:JSON.stringify(value,null,2);
  section.append(summary,pre);return section;
}
async function loadRuntime(){
  const sequence=++runtimeSequence,panel=$('#runtime-content');panel.textContent='正在加载运行配置…';
  try{
    const query=new URLSearchParams();if(runtimeSelection)query.set('taskId',runtimeSelection);if(runtimeJob)query.set('jobId',runtimeJob);
    if(runtimeProvider&&!runtimeSelection&&!runtimeJob)query.set('provider',runtimeProvider);
    const detail=await api('session-runtime?'+query);
    if(sequence!==runtimeSequence)return;
    panel.replaceChildren();
    const status=document.createElement('p');status.textContent=configurationLabel(detail.configuration);panel.append(status);
    const note=document.createElement('p');note.className='muted';note.textContent=detail.provider?'由 '+detail.startup.transport+' 处理。模型与账号沿用本机 CLI，工具按轮授权。':'这里只展示本应用提交的参数。null 使用 Codex 默认值。凭证环境值已隐藏。';panel.append(note);
    if(detail.creationSettings){
      const change=document.createElement('p');change.textContent='已有任务保留创建时的会话设置。'+(detail.templateDifferences.length?'与当前模板不同的字段：'+detail.templateDifferences.join('、'):'与当前模板的会话设置一致。');panel.append(change);
      panel.append(runtimeSection('创建时的配置快照',detail.creationSettings));
    }
    panel.append(runtimeSection('当前待应用配置与来源', {version:detail.configuration,savedSettings:detail.savedSettings,startup:detail.startup}));
    if(!detail.startup?.ephemeral)panel.append(runtimeSection('最近一次应用成功的请求',detail.lastApplied||'尚无记录。'));
    panel.append(runtimeSection('本次执行请求',detail.execution?.request||'本次或历史轮次尚无请求快照，不用当前配置冒充。'));
    panel.append(runtimeSection('下次提交的会话参数',detail.nextRequest));
    panel.append(runtimeSection('当前完整工具定义',detail.tools));
    panel.append(runtimeSection('当前指令与身份',detail.instructions));
    panel.append(runtimeSection('固定运行规则与超时',detail.rules));
  }catch(error){if(sequence===runtimeSequence)panel.textContent='加载失败：'+error.message;}
}
async function openRuntime(taskId='',jobId='',provider=''){
  runtimeSelection=taskId;runtimeJob=jobId;runtimeProvider=provider||conversation.provider;
  const select=$('#runtime-session');select.replaceChildren(new Option('秘书会话',''));
  $('#runtime-dialog').showModal();
  $('#runtime-content').textContent='正在加载运行配置…';
  try{
    const tasks=await api('agent-tasks');
    for(const task of tasks)select.add(new Option(task.title+' · '+task.taskId,task.taskId));
    select.value=taskId;
    await loadRuntime();
  }catch(error){$('#runtime-content').textContent='加载失败：'+error.message;}
}
$('#runtime-session').onchange=()=>{runtimeSelection=$('#runtime-session').value;runtimeJob='';loadRuntime();};
$('#runtime-refresh').onclick=()=>loadRuntime();
document.addEventListener('click',event=>{
  const button=event.target.closest('[data-runtime]');if(button)openRuntime(button.dataset.taskId||'',button.dataset.jobId||'',button.dataset.provider||'');
});
