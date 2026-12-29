'use strict';
// 待办摘要只负责导航。核对原表单的身份、版本和参数之后，由本人提交。
const attention=(()=>{
  const descriptions={
    'role-conflict':['待分配','这次交给谁？','多条订阅指向不同秘书或助手。请选择本次由谁处理，或忽略这次事件。'],
    authorize:['待授权','有一项操作需要你授权','回到原会话查看具体操作和参数，再决定是否允许本次操作。'],
    revoked:['授权已变更','这项操作的授权已变化','当前无法批准。可回到原会话拒绝本次请求，核对订阅和工具权限后再安排。'],
    delegation:['授权待核对','有一轮任务暂时无法执行','请在原事项核对委派授权和回报凭据。恢复后会继续排队，也可取消待执行的这一轮。'],
    answer:['待回答','有一个问题等你回答','回到原会话查看问题，补充信息后再继续。'],
    question:['待回答','秘书需要你补充信息','在原会话选择选项，或直接告诉秘书你的想法。'],
    setup:['待核对','核对配置方案','回到原会话核对配置、接入和授权范围。'],
    running:['处理中','正在处理，等待执行结果','已提交的操作仍在处理中，实际结果以原记录为准。'],
    failed:['处理失败','有一次处理失败','先查看失败原因和已有结果，再决定下一步。'],
    uncertain:['结果待核对','这次操作的结果还不确定','可能已经执行。请核对原会话和交付记录，避免重复操作。'],
    'delivery-held':['待解决冲突','投递范围有冲突','在事件链路中核对订阅，再选择仅内部处理或忽略。'],
    'delivery-failed':['投递失败','有一条事件投递失败','请先核对原事件和队列，确认未处理后再恢复投递。'],
    receipt:['交付待核对','交付结果需要核对','请核对每一条交付回执。结果不明时先查看原目标，避免重复发送。']
  };
  const owner=m=>m.target.provider?providerLabel(m.target.provider):'事件记录';
  const title=m=>m.reason==='role-conflict'?m.title:(m.target.task?'受托事项 · ':'')+descriptions[m.reason][1];
  const state=m=>descriptions[m.reason]?.[0];
  const hint=m=>descriptions[m.reason]?.[2];
  function link(m){
    const t=m.target;
    if(!t)return '';
    if(m.reason==='role-conflict')return cmd('分配本次事项','teamResolve',t.event,'primary');
    if((t.roleId||'default')!==roleSession.roleId)return cmd('切到'+team.name(t.roleId||'default')+'核对','mailReview',m.id,'primary');
    const trace=m.reason==='receipt'&&t.kind==='job'?cmd('查看交付回执','mailTrace',t.event,'quiet'):'';
    const label=t.kind==='trace'?'查看事件链路':m.reason==='running'?'查看处理进度':
      (t.provider===conversation.provider?'在 ':'切到 ')+owner(m)+' 核对';
    return cmd(label,'mailReview',m.id,'primary')+trace;
  }
  function detail(m){
    const switching=m.reason!=='running'&&m.target.provider&&m.target.provider!==conversation.provider;
    const role=team.multiple()&&m.reason!=='role-conflict'?team.name(m.target.roleId||'default')+' · ':'';
    return `<div class="mail-meta"><small>${esc(role+owner(m))}</small>${pill(state(m),m.section==='mine'?'mail-wait':'')}</div>
      <h2>${esc(title(m))}</h2><p class="mail-text">${esc(hint(m))}</p>
      ${switching?'<p class="mail-hint">切换只影响新消息，原任务继续由原助手处理。</p>':''}
      <div class="line">${link(m)}</div>`;
  }
  async function token(value){
    const bytes=new TextEncoder().encode(JSON.stringify(value));
    const raw=await crypto.subtle.digest('SHA-256',bytes);
    return [...new Uint8Array(raw)].map(b=>b.toString(16).padStart(2,'0')).join('');
  }
  async function locate(t){
    // 从一次收件定位时，请求号还要属于同一事件、同一次执行。新会话可能复用原请求号。
    if(t.kind==='request'&&t.event){
      if(!messages().some(j=>j.provider===t.provider&&j.id===t.event))await loadConversation(false,t);
      const job=messages().find(j=>j.provider===t.provider&&j.id===t.event&&j.localSequence===t.sequence);
      if(!job||job.status!=='running'||await token([job.turn_id,job.queue_version])!==t.attempt)return;
    }
    if(t.kind==='request'||t.kind==='task'){
      const root=t.task?[...document.querySelectorAll('#agent-confirmations article')].find(a=>
        a.dataset.task===t.task&&a.dataset.cycle===String(t.cycle)):$('#secretary-requests');
      if(!root||root.hidden)return;
      if(t.kind==='task'){
        if(root.dataset.job===t.job&&root.dataset.status===t.status&&
            await token(JSON.parse(root.dataset.attempt))===t.attempt)return root;
        return;
      }
      for(const row of root.querySelectorAll('.secretary-request')){
        if(await token(row.dataset.request)===t.token)return row;
      }
      return;
    }
    // 只补读指定的旧轮次，保留各助手原有的向前翻页游标。
    if(!messages().some(j=>j.provider===t.provider&&j.id===t.event))await loadConversation(false,t);
    const job=messages().find(j=>j.provider===t.provider&&j.id===t.event&&j.localSequence===t.sequence);
    if(!job)return;
    if(t.kind==='setup'){
      if(setupReview?.eventId===t.event&&await token(setupReview.id)===t.token&&
          ['ready','recheck'].includes(setupReview.state))return setupCard;
    }else if(job.status===t.status&&await token([job.turn_id,job.queue_version])===t.attempt){
      return document.getElementById('secretary-turn-'+job.sequence);
    }
  }
  async function review(t,origin=null,switched=false){
    if((t.roleId||'default')!==roleSession.roleId){
      if(switched)throw Error('原秘书已变化，请重新核对。');
      return team.switchTo(t.roleId||'default',{review:t});
    }
    if(t.kind==='trace')return actions.mailTrace(t.event);
    if(connections.busy()||sendingOwner||checkingReceipt||setupBusy)throw Error('正在核对当前操作，请稍后再试。');
    if(!connections.entries().some(p=>p.id===t.provider))await refreshSecretary(true);
    if(!connections.entries().some(p=>p.id===t.provider))throw Error('暂时无法找到原助手，请检查连接设置。');
    const follow=t.kind==='job'&&t.status==='running';
    if(!follow&&conversation.provider!==t.provider)await connections.review(t.provider);
    else await refreshSecretary(true);
    if((!follow&&conversation.provider!==t.provider)||connections.busy())throw Error('无法切到原助手，请刷新后核对。');
    if(origin){
      if(!origin.isConnected||origin.closest('[hidden],dialog:not([open])'))return;
      origin.closest('dialog')?.close();
    }else if(!switched&&$('#view-inbox').hidden)return;
    actions.clear();navigate('secretary-chat');
    const row=await locate(t);
    if($('#view-secretary-chat').hidden)return;
    if(!row?.isConnected||(!follow&&conversation.provider!==t.provider)||row.closest('[hidden]'))
      throw Error('这项请求已经变化，请在站内信重新核对。');
    // 焦点留在说明容器，避免回车误触授权、重试或跳过。
    row.tabIndex=-1;
    row.focus({preventScroll:true});
    row.scrollIntoView({block:'center'});
  }
  return {link,title,detail,state,owner,review};
})();
