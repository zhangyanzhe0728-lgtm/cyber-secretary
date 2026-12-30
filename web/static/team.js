'use strict';
// 工作台由本人统一管理。分工只改变新事项的接收方，不转交旧会话、回信或待确认。
const team=(()=>{
  const {roleId,key}=roleSession;
  const draftPrefix=key+'.draft.',draftKey=draftPrefix+roleId,jumpKey=key+'.jump';
  let state={roles:[],assignments:{},conflicts:[]},serial=0,changing=false,updated=0;
  const current=(id=roleId)=>state.roles.find(r=>r.id===id);
  const name=(id=roleId)=>current(id)?.name||config.team?.roles.find(r=>r.id===id)?.name||(id==='default'?'我的秘书':'原秘书');
  const multiple=()=>state.roles.length>1||roleId!=='default'||config.team?.roles?.length>1;
  function owner(id){
    const assignments=(state.revision??-1)>=config.revision?state.assignments:config.team?.assignments||{};
    return Object.hasOwn(assignments,id)?assignments[id]:'default';
  }
  const movable=()=>config.subscriptions.filter(s=>s.match.type!=='owner.message');
  function conflictTitle(record){
    const match=record.candidates.flatMap(c=>c.expired?[]:c.subscriptions).map(subBy).find(Boolean)?.match;
    if(match&&sourceBy(match.sourceId)&&eventType(match.type))return sourceBy(match.sourceId).name+' · '+eventType(match.type).name;
    return record.label||'这次交给谁？';
  }
  const guard=()=>{
    if(dirty.size)throw Error('请先保存或放弃未提交的配置。');
    if(sendingOwner||checkingReceipt||connections.busy()||setupBusy)throw Error('正在核对当前操作，请稍后再试。');
  };
  // 先确认接收方，再允许编辑，避免首次加载失败时产生归属不明的文字。
  ownerText.readOnly=true;
  function takeDrafts(){
    if(changing)return []; // 旧页面迟到的状态不能取走刚为重载保存的文字。
    try{
      const raw=sessionStorage.getItem(draftKey);
      if(!raw)return [];
      const drafts=JSON.parse(raw).filter(([id,d])=>typeof id==='string'&&typeof d?.text==='string');
      sessionStorage.removeItem(draftKey);
      return drafts;
    }catch{return []}finally{ownerText.readOnly=false}
  }
  function keepDrafts(drafts){
    if(drafts===null)return;
    if(drafts.length)sessionStorage.setItem(draftKey,JSON.stringify(drafts));
    else sessionStorage.removeItem(draftKey);
  }
  function hasDrafts(){
    try{return Object.keys(sessionStorage).some(k=>k.startsWith(draftPrefix))}catch{return false}
  }
  window.addEventListener('pagehide',event=>{
    if(changing||event.persisted)return;
    // 单秘书也需保留原页面标识，供领取回执丢失时重试。此标识不含正文。
    try{
      sessionStorage.setItem(key+'.resume',roleSession.tabId);
      connections.saveReceipts();
      if(!multiple()&&!hasDrafts())return;
      keepDrafts(connections.roleDrafts({refresh:true}));
    }catch{}
  });
  function switchTo(id,jump=null){
    if(changing)return;
    if(!current(id))throw Error('这位秘书已变化，请刷新后重新核对。');
    if(id===roleId){navigate('secretary-chat');return}
    guard();
    if(window.manualRequests?.preventSwitch(id))throw Error('请先核对上次手动提交的结果。');
    if(hasMailDraft())throw Error('请先处理站内信中尚未提交的内容。');
    const drafts=connections.roleDrafts();
    try{
      keepDrafts(drafts);
      if(jump)sessionStorage.setItem(jumpKey,JSON.stringify({...jump,roleId:id}));
      else sessionStorage.removeItem(jumpKey);
      sessionStorage.setItem(key+'.resume',roleSession.tabId);
      window.manualRequests?.transfer(id);
      sessionStorage.setItem(key,id);
    }catch{throw Error('无法在此标签页保留秘书和草稿，请检查浏览器存储权限。')}
    changing=true;
    $('#panel').close();
    history.replaceState(null,'',location.pathname+location.search);
    location.reload();
  }
  function takeJump(){
    try{
      const data=JSON.parse(sessionStorage.getItem(jumpKey));
      sessionStorage.removeItem(jumpKey);
      if(data?.roleId===roleId)return data;
    }catch{}
  }
  const avatar=r=>`<span class="team-avatar" aria-hidden="true">${esc([...r.name][0])}</span>`;
  const summary=r=>[r.paused?'暂停接单':'',r.running?'处理中 '+r.running:'',r.waiting?'待处理 '+r.waiting:''].filter(Boolean).join(' · ')||'空闲';
  const options=(selected,all=false)=>(all?option('','全部秘书',selected):'')+state.roles.map(r=>option(r.id,r.name,selected)).join('');
  function paintSelected(view){
    const onChat=view==='secretary-chat';
    if(multiple())$('#sidebar [data-view="secretary-chat"]').classList.remove('active');
    for(const b of document.querySelectorAll('#team-roster button')){
      const active=onChat&&b.dataset.key===roleId;
      b.classList.toggle('active',active);
      if(active)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current');
    }
  }
  function apply(data){
    if(data?.current!==roleId||!data?.roles?.some(r=>r.id===roleId))throw Error('本页秘书与工作台不一致，请刷新后核对。');
    const changed=JSON.stringify([state.roles.map(r=>[r.id,r.name,r.paused]),state.assignments])!==
      JSON.stringify([data.roles.map(r=>[r.id,r.name,r.paused]),data.assignments]);
    state=data;updated=Date.now();
    const many=multiple(),r=current(),roster=$('#team-roster');
    document.body.classList.toggle('team-mode',many);
    $('#team-add').hidden=false;
    $('#team-edit').hidden=roster.hidden=$('#team-settings').hidden=$('#mail-role').hidden=!many;
    $('#view-secretary-chat .heading h1').textContent=many?r.name+(r.paused?' · 暂停接单':''):'秘书会话';
    $('#team-settings span').textContent=r.name+' · '+summary(r);
    $('#automation-label').textContent=many?name('default')+'的自动任务助手':'执行助手';
    $('#conversation-heading').textContent=many?r.name+'的会话助手':'会话助手';
    $('#secretary-enabled-label').textContent=many?'启用整个工作台的秘书对话和自动任务':'启用秘书，处理对话和自动任务';
    $('#team-tool-scope').hidden=!many;
    $('#team-tool-scope').textContent='工具开关对整个工作台生效。加载状态来自'+r.name+'的自动任务助手，实际调用还需符合本次订阅和授权。';
    const html=many?state.roles.map(x=>`<button type="button" data-op="teamSelect" data-key="${esc(x.id)}">
      ${avatar(x)}<span><strong>${esc(x.name)}</strong><small>${esc(summary(x))}</small></span>${x.running?'<i aria-label="工作中"></i>':''}</button>`).join(''):'';
    if(roster.dataset.render!==html){
      const focused=roster.contains(document.activeElement)&&document.activeElement.dataset.key;
      roster.innerHTML=html;roster.dataset.render=html;
      paintSelected($('#view-secretary-chat').hidden?'':'secretary-chat');
      if(focused)[...roster.children].find(b=>b.dataset.key===focused)?.focus({preventScroll:true});
    }
    const notice=$('#team-sub-alert');
    notice.hidden=!state.conflicts.length;
    const message=notice.hidden?'':`<span>${state.conflicts.length} 件新事项待分配</span>${cmd('去分配','teamResolve',state.conflicts[0].id,'quiet')}`;
    if(notice.dataset.render!==message){notice.innerHTML=message;notice.dataset.render=message}
    const stale=subFilter.link&&data.revision>config.revision;
    if(stale)subFilter.link.revision=data.revision;
    if((changed||stale)&&!$('#view-subscriptions').hidden)renderSubscriptions();
    if(changed){
      $('#mail-role').innerHTML=options($('#mail-role').value,true);
      if(!$('#view-event-types').hidden)renderEventTypes();
      if(!$('#view-tools').hidden&&!$('#tool-access').hidden)renderToolAccess();
      document.dispatchEvent(new Event('team-changed'));
    }
    return data;
  }
  let reading;
  function refresh(fresh=false){
    if(reading&&!fresh)return reading;
    const ticket=++serial;
    reading=ws('team').then(async data=>{
      if(ticket!==serial)return state;
      apply(data);
      // 删除或改源也会更新版本，即使分工未变。单独保护正在编辑的配置草稿。
      if(subFilter.link&&!$('#view-subscriptions').hidden&&data.revision>config.revision&&!dirty.size)
        await reloadConfiguration();
      return state;
    }).finally(()=>{if(ticket===serial)reading=null});
    return reading;
  }
  function pulse(force=false){
    // 待办数由站内信单独更新。只为侧栏的忙闲状态定期读分工，操作前仍查最新版本。
    if(state.revision>=config.revision&&state.revision>=status.appliedRevision&&
       (!multiple()||!force&&Date.now()-updated<5000))return;
    return refresh();
  }
  async function snapshot(){
    await ensureConfiguration();
    const data=await refresh(true);
    if(data.revision!==config.revision)throw Error('配置已更新，请刷新页面核对最新分工。');
    return data;
  }
  async function reloadConfiguration(){
    const latest=await api('config');
    if(!dirty.size&&latest.revision>config.revision){
      config=latest;
      secretarySettingsLoaded=toolsSettingsLoaded=false;
      render();renderConnection();
      if(!$('#view-secretary').hidden)await fillSecretarySettings();
      if(secretaryHistoryLoaded)updateComposer();
    }
    return latest;
  }
  async function write(revision,payload){
    guard();
    if(revision!==config.revision||revision!==state.revision)throw Error('配置已更新，请刷新页面核对最新分工。');
    const next=await ws('team',{...payload,revision});
    serial++;reading=null;
    apply(next);
    if(next.revision!==config.revision)await reloadConfiguration();
    return next;
  }
  function formHandler(form,fn){
    form.onsubmit=async event=>{
      event.preventDefault();
      if(form.inert||event.submitter?.disabled)return;
      const error=$('#panel-error');
      error.textContent='';
      form.inert=true;
      try{await fn(event.submitter)}
      catch(e){
        if(!form.isConnected||!$('#panel').open)return toast(e.message,true);
        error.textContent=e.message;error.scrollIntoView({block:'nearest'});
      }finally{form.inert=false}
    };
  }
  const cancel='<button type="button" class="quiet" data-close="panel">取消</button>';
  function access(sub){
    const source=sourceBy(sub.match.sourceId),account=config.dingtalk.accounts.find(a=>a.id===source?.config.accountId);
    const names=account?[accountName(account),...(source.config.conversations||[]).map(c=>c.name||c.id)].join(' · '):'';
    const labels=Object.fromEntries([...builtinToolChoices,...config.agentTools].map(t=>[t.name||t.id,t.displayName]));
    for(const tool of registry.tools)labels[localName(tool.name)]=tool.displayName||tool.name;
    const tools=sub.tools?.map(t=>[labels[t]||t,sub.autoTools?.includes(t)?'自动':''].filter(Boolean).join(' · ')).join('、');
    const rights=[policies[sub.delivery||'ask'],sub.groupTarget&&noticeLabel(sub.groupTarget),sub.selfTarget&&selfLabel(sub.selfTarget),
      sub.grants?.length?'原群预授权 · '+[...new Set(sub.grants.map(g=>g.tool))].join('、'):''].filter(Boolean);
    return `<div class="team-access">
      <strong>${esc(sub.name||sub.id)}</strong>
      <small>${esc([source?.name,eventType(sub.match.type)?.name||sub.match.type,names].filter(Boolean).join(' · '))}</small>
      <p>工具　${esc(tools||'按会话可用范围')}<br>交付　${esc(rights.join(' · '))}</p>
      <details><summary>核对条件、规则和授权明细</summary>${pretty(sub)}</details>
      <small>只移交新事项。已有事项和回信仍由「${esc(name(owner(sub.id)))}」跟进。</small>
      <label class="team-choice"><input type="checkbox" id="team-allow" required>我确认仅按这条订阅的范围授权</label>
    </div>`;
  }
  function engineList(selected){
    return connections.entries().filter(p=>!p.textOnly).map(p=>
      option(p.id,connections.title(p)+' · '+firstUse.label(p,true),selected)).join('');
  }
  function validateProvider(key,original){
    if(original&&key===original)return;
    const p=connections.entries().find(p=>p.id===key&&!p.textOnly);
    if(!p||!firstUse.ready(p))throw Error('请先在会话右上角连接可用的助手。');
    if(original&&!confirm('仅以后新开的事项由 '+connections.title(p)+' 处理，可能消耗该账号额度。确认修改吗？'))return false;
  }
  async function edit(id='',subId=''){
    guard();
    const {revision}=await snapshot(),r=id?current(id):null;
    if(id&&!r)throw Error('未找到这位秘书，请刷新后核对。');
    const usable=connections.entries().filter(p=>!p.textOnly&&firstUse.ready(p));
    const original=r?.automationProvider;
    const selected=original||usable.find(p=>p.id===conversation.provider)?.id||usable[0]?.id||conversation.provider;
    const list=movable();
    const owned=list.filter(s=>owner(s.id)===id).map(s=>s.name||s.id);
    const settings=`<div class="team-between"><div><strong>负责的订阅</strong><small>${esc(owned.join('、')||'暂无订阅')}</small></div>${cmd('调整分工 →','teamRules',id,'quiet')}</div>
      <label class="team-choice"><input type="checkbox" id="team-pause" ${r?.paused?'checked':''}><span>暂停接收新任务
      <small>原事项继续跟进。新事项等待恢复接单。</small></span></label>`;
    const add=`<label>接手已有订阅（选填）<select id="team-take">${option('','暂不接手，只开启对话',subId)}
      ${list.map(s=>option(s.id,(s.name||s.id)+' · '+name(owner(s.id)),subId)).join('')}</select></label><div id="team-consent"></div>`;
    panel(r?'分工设置':'添加秘书',`<form class="team-form" id="team-editor">
      <p class="muted">${r?'更换自动任务助手只影响新事项。原事项仍由原助手跟进。':'可以共用助手，会话、草稿和权限各自独立。多秘书模式下，Codex 和受托助手只能通过工作台已授权的工具操作。'}</p>
      <div class="form-grid">
      <label>秘书名称<input type="text" autocomplete="off" maxlength="32" id="team-name" required value="${esc(r?.name||'')}" placeholder="给这位秘书取个名字"></label>
      <label>${r?'自动任务助手':'默认助手'}<select id="team-engine" required>${engineList(selected)}</select></label>
      </div>
      <label>工作偏好（选填）<textarea id="team-note" maxlength="2000" rows="3" placeholder="说明你的工作习惯和要求">${esc(r?.instructions||'')}</textarea></label>
      ${r?settings:add}
      <div id="team-issue" role="status" class="form-error"></div>
      <footer>${cancel}<button type="submit" id="team-save" class="primary"></button></footer></form>`);
    const form=$('#team-editor'),input=$('#team-name'),pick=$('#team-engine'),take=$('#team-take'),save=$('#team-save');
    const review=()=>{
      const normalize=text=>text.trim().normalize('NFKC').toLowerCase();
      const entered=normalize(input.value),duplicate=state.roles.some(x=>x.id!==id&&normalize(x.name)===entered);
      const p=connections.entries().find(x=>x.id===pick.value);
      const issue=duplicate?'已有这个名字，换一个方便区分。':
        (!p||pick.value!==original&&!firstUse.ready(p))?'请先在会话右上角连接可用的助手。':'';
      $('#team-issue').textContent=issue;
      save.textContent=r?'保存设置':take.value?'创建并接手订阅':'创建秘书';
      save.disabled=!!issue||!entered||!!take?.value&&!$('#team-allow')?.checked;
    };
    if(take){
      const refreshAccess=()=>{
        $('#team-consent').innerHTML=take.value?access(subBy(take.value)):'';
        review();
      };
      take.onchange=refreshAccess;
      pick.onchange=refreshAccess;
      refreshAccess();
    }
    form.oninput=review;review();input.focus();
    const initial=JSON.stringify([input.value,pick.value,$('#team-note').value,$('#team-pause')?.checked]);
    form.changed=()=>initial!==JSON.stringify([input.value,pick.value,$('#team-note').value,$('#team-pause')?.checked]);
    formHandler(form,async()=>{
      review();
      if(save.disabled||validateProvider(pick.value,original)===false)return;
      const request={action:'save',roleId:id,name:input.value.trim(),automationProvider:pick.value,instructions:$('#team-note').value.trim(),paused:!!$('#team-pause')?.checked};
      if(take?.value)Object.assign(request,{subscriptionId:take.value,allow:$('#team-allow').checked});
      const result=await write(revision,request);
      if(!form.isConnected||!$('#panel').open)return;
      $('#panel').close();
      if(!r&&result.savedId)switchTo(result.savedId);
      else toast('分工设置已保存');
    });
  }
  async function assign(id){
    guard();
    const {revision}=await snapshot(),sub=movable().find(s=>s.id===id);
    if(!sub)throw Error('这条订阅已变化，请刷新后核对。');
    const prior=owner(id);
    panel('分配订阅',`<form class="team-form" id="team-assign">
      <div><strong>${esc(sub.name||id)}</strong><small>当前由${esc(name(prior))}负责</small></div>
      <label>负责秘书<select id="team-to">${options(prior)}</select></label>
      <div id="team-engine-note" class="muted"></div>
      <div id="team-consent"></div>
      <footer>${cmd('＋ 添加秘书','teamAdd',id,'quiet')}<button type="submit" class="primary" disabled>确认分配</button></footer>
    </form>`);
    const form=$('#team-assign'),pick=$('#team-to'),save=form.querySelector('[type=submit]');
    const review=()=>{
      const r=current(pick.value);
      $('#team-engine-note').textContent='新任务使用 '+providerLabel(r.automationProvider)+(r.paused?' · 暂停接单':'');
      $('#team-consent').innerHTML=pick.value===prior?'':access(sub);
      save.disabled=true;
    };
    pick.onchange=review;review();
    form.oninput=()=>save.disabled=pick.value===prior||!$('#team-allow')?.checked;
    formHandler(form,async()=>{
      if(pick.value===prior||!$('#team-allow')?.checked)return;
      await write(revision,{action:'assign',subscriptionId:id,roleId:pick.value,allow:true});
      if(form.isConnected)$('#panel').close();
      toast('已调整分工。原事项留在原秘书。');
    });
  }
  function scopeMarkup(record){
    if(!Array.isArray(record.roleIds)||!multiple())return '';
    return `<form id="team-share" class="team-form">
      <div><strong>允许哪些秘书读取这条记录？</strong><small>未选中时仅你可见。不会共享其他记录和聊天。</small></div>
      <div class="team-options">${state.roles.map(r=>`<label class="team-choice"><input type="checkbox" value="${esc(r.id)}" ${record.roleIds.includes(r.id)?'checked':''}>
      ${avatar(r)}<span>${esc(r.name)}</span></label>`).join('')}</div>
      <footer><small>取消共享会停止后续读取，已发出的内容无法收回。</small><button type="submit" class="primary" disabled>保存范围</button></footer></form>`;
  }
  function bindScope(record,path){
    const form=$('#team-share');
    if(!form)return;
    const revision=state.revision,save=form.querySelector('button');
    const ids=()=>[...form.querySelectorAll(':checked')].map(input=>input.value);
    form.oninput=()=>save.disabled=ids().length===record.roleIds.length&&ids().every(id=>record.roleIds.includes(id));
    formHandler(form,async()=>{
      if(save.disabled)return;
      await write(revision,{action:'share',path,version:record.version,roleIds:ids()});
      if(form.isConnected)await actions.record(path);
      toast('已保存这条记录的共享范围。');
    });
  }
  async function resolve(id){
    guard();
    const {revision,conflicts}=await snapshot();
    const record=conflicts.find(c=>c.id===id);
    if(!record)throw Error('这项分配已经变化，请刷新站内信核对。');
    const rows=record.candidates.map(candidate=>{
      const r=current(candidate.roleId);
      const names=candidate.subscriptions.map(k=>subBy(k)?.name||k);
      const unavailable=!r||candidate.expired;
      const scope=[names.join('、'),providerLabel(candidate.provider),unavailable?'订阅已变化，本次不能再选':''].filter(Boolean).join(' · ');
      return `<label class="team-choice"><input type="radio" name="team-owner" value="${esc(candidate.roleId)}" data-provider="${esc(candidate.provider)}" ${unavailable?'disabled':''}>
        ${r?avatar(r):''}<span><strong>${esc(name(candidate.roleId))}${r?.paused?' · 暂停接单':''}</strong>
        <small>${esc(scope)}</small></span></label>`;
    }).join('');
    panel('这次交给谁？',`<form id="team-resolve" class="team-form">
      <div><strong>${esc(conflictTitle(record))}</strong><small>${record.received?esc(friendly(record.received))+' · ':''}同一事件涉及不同秘书或助手，尚未派单。</small>${cmd('查看原始事件','trace',id,'quiet')}</div>
      <div class="team-options" role="radiogroup" aria-label="选择本次负责秘书">${rows}</div>
      <p class="muted">仅处理这一次，原订阅和授权不变。</p>
      <footer><button type="submit" id="team-confirm" class="primary" disabled>确认分配</button><button type="submit" id="team-ignore" class="quiet">忽略本次</button></footer>
    </form>`);
    const form=$('#team-resolve'),save=$('#team-confirm');
    form.oninput=()=>{
      const chosen=form.querySelector(':checked');
      save.disabled=!chosen;
      save.textContent=chosen?'交给'+name(chosen.value)+' · '+providerLabel(chosen.dataset.provider):'确认分配';
    };
    formHandler(form,async sender=>{
      const ignore=sender?.id==='team-ignore';
      const chosen=form.querySelector(':checked');
      if(ignore?!confirm('忽略这次事件，不会影响以后的订阅。确定忽略？'):!chosen||chosen.disabled)return;
      if(!state.conflicts.some(item=>item.id===id&&item.version===record.version))throw Error('这项分配已变化，请刷新站内信核对。');
      const choice=ignore?{roleId:''}:{roleId:chosen.value,provider:chosen.dataset.provider};
      const data=await write(revision,{action:'resolve',id,version:record.version,...choice});
      if(form.isConnected)$('#panel').close();
      document.dispatchEvent(new Event('team-resolved'));
      toast(({queued:'已交给所选秘书，等待处理。',paused:'已分配，等待秘书恢复接单。',held:'已分配，仍需核对交付冲突。',dismissed:'已忽略这次事件。'})[data.result]||'请在事件记录中核对分配结果。');
    });
  }
  actions.teamSelect=id=>switchTo(id);
  actions.teamAdd=id=>edit('',id);
  actions.teamEdit=()=>edit(roleId);
  actions.teamSettings=id=>edit(id||roleId);
  actions.teamAssign=assign;
  actions.teamResolve=resolve;
  actions.teamRules=id=>{
    if($('#panel').open&&$('#team-editor')?.changed()&&!confirm('放弃未保存的分工设置，查看订阅？'))return;
    $('#panel').close();
    subFilter={roleId:id};subBack=null;
    navigate('subscriptions');
  };
  actions.teamJump=id=>switchTo(id);
  window.addEventListener('DOMContentLoaded',()=>action(async()=>{
    await ensureConfiguration();
    await refresh();
    const jump=takeJump();
    if(!jump)return;
    await refreshSecretary(true);
    if(jump.review)await attention.review(jump.review,null,true);
    if(jump.trace)await actions.mailTrace(jump.trace);
    if(jump.check)await actions.checkEvent(jump.check);
    if(jump.task)await actions.task(jump.task);
  }));
  return {multiple,name,owner,options,paintSelected,current,switchTo,scopeMarkup,bindScope,takeDrafts,hasDrafts,refresh,pulse,conflictTitle,changing:()=>changing,
    reloadConfiguration,defaultProvider:()=>current('default')?.automationProvider,conflicts:()=>state.conflicts};
})();
