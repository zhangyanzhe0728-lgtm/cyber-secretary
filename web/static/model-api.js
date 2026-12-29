'use strict';
// 密钥只从独立的密码框直接交给本机接入接口。确认和取消仅使用本次检测标识。
const modelApi=(()=>{
  const dialog=$('#model-dialog'),body=$('#model-body'),service=$('#model-service'),model=$('#model-model');
  const custom=$('#model-custom'),base=$('#model-base'),secret=$('#model-secret'),options=$('#model-options');
  const limit=$('#model-limit'),changeLimit=$('#model-change-limit'),test=$('#model-test'),saveButton=$('#model-save');
  const result=$('#model-result'),edit=$('#model-edit'),closeButton=$('#model-close'),clear=$('#model-clear');
  const usageLimit=$('#usage-limit'),usageSave=$('#usage-save'),add=$('#usage-add');
  const call=(action,fields={})=>api('model-api',{action,...fields});
  const providers=()=>connections.entries().filter(p=>p.modelApi);
  const count=u=>'今日已用 '+u.used+' / '+u.limit+' 次';
  const customService=()=>service.value==='custom';
  const currentPreset=()=>session?.presets?.[service.value];
  const validLimit=input=>input.validity.valid&&Number.isInteger(input.valueAsNumber);
  let session=null,changing=false;
  const display=p=>p.modelApi.service==='custom'?p.modelApi.base:p.modelApi.model;
  const status=p=>p.phase==='keyRequired'?'需更新密钥':p.quota==='limited'?'已达上限':'已连接';
  const label=p=>p.name+(p.modelApi?.service==='custom'?' · '+p.modelApi.base:'');

  function error(message){
    showError('#model-error',message?Error(message):null);
    if(message)$('#model-error').scrollIntoView({block:'nearest'});
  }
  function erase(){
    secret.value='';
    clear.hidden=true;
  }
  function discard(s){
    if(!s.id)return;
    call('cancel',{id:s.id}).catch(()=>{}); // 失联时服务端仍会让凭据过期。
    s.id=s.ticket='';
    clearTimeout(s.timer);
  }
  // 旧窗口不能沿用另一页刚改过的投递目标、密钥版本或检测票据。
  function expired(s,conflict){
    if(s.stale)return true;
    const changed=s.selection!==conversation.selection||
      s.provider&&s.provider.attempt!==providers().find(p=>p.id===s.provider.id)?.attempt;
    if(!changed&&conflict?.status!==409)return false;
    s.stale=true;
    discard(s);erase();
    secret.disabled=test.disabled=saveButton.disabled=true;
    body.hidden=$('#model-footer').hidden=true;
    result.textContent='';
    closeButton.disabled=false;closeButton.focus({preventScroll:true});
    error((conflict?.message||'助手或密钥已变化。')+' 请关闭后重新打开连接窗口。');
    if(conflict)action(refreshSecretary);
    return true;
  }
  function close(){
    if(!session||session.committing)return;
    discard(session);session=null;
    erase();custom.value=base.value='';
    dialog.close();
  }
  closeButton.onclick=close;
  dialog.oncancel=e=>{e.preventDefault();close()};
  window.addEventListener('pagehide',()=>{
    erase();
    if(session)close();
  });

  function checkExisting(){
    const address=customService()?base.value.trim().replace(/\/+$/,''):currentPreset().base;
    const name=customService()?custom.value.trim():model.value;
    $('#model-existing').hidden=!!session.provider||!providers().some(({modelApi:p})=>
      p.service===service.value&&p.model===name&&p.base===address);
  }
  function render(){
    const s=session;
    if(!s||s.stale)return;
    const checked=!!s.ticket,locked=!!s.id||s.committing;
    const quota=s.usage,limitChanged=limit.valueAsNumber!==quota.limit;
    const available=Math.min(quota.limit,limit.valueAsNumber)-quota.used;
    const manual=customService();
    service.disabled=model.disabled=base.disabled=custom.disabled=locked||!!s.provider;
    secret.disabled=limit.disabled=locked;
    checkExisting();
    $('#model-privacy span').textContent=checked?
      (s.textOnly?'模型将收到消息和必要上下文。':'处理任务时模型会收到本轮消息、必要上下文和工具结果。'):
      '密钥由本机系统保管，不写入项目配置。';
    secret.placeholder=checked?'已验证，等待保存':s.testing?'正在验证…':'粘贴 API Key';
    clear.hidden=!secret.value||locked;
    closeButton.disabled=s.committing;
    $('#model-address').hidden=manual;
    $('#model-address span').textContent=currentPreset().base;
    $('#model-option-title').textContent=manual?'用量设置':'连接与用量设置';
    $('#model-option-limit').textContent=!validLimit(limit)?'请填写有效上限':(limitChanged?'保存后':'')+'每天最多 '+limit.valueAsNumber+' 次';
    $('#model-count').textContent='今日已用 '+quota.used+' 次。所有模型 API 共用。每次模型请求都计数，包括检测和回传工具结果，本机次日零点重置。';
    changeLimit.disabled=locked||!limitChanged||!validLimit(limit);
    changeLimit.hidden=locked||!limitChanged;
    saveButton.hidden=!checked;
    saveButton.disabled=s.committing;
    saveButton.textContent=s.committing?'保存中…':s.textOnly?'仅用于对话':'保存并使用';
    edit.hidden=!checked;edit.disabled=s.committing;
    edit.textContent=s.textOnly&&!s.provider?'换个模型':'重新编辑';
    test.hidden=checked;
    test.disabled=locked||!validLimit(limit)||available<3;
    test.textContent=s.testing?'检测中…':s.retry?'重新检测':'检测连接';
    const warn=available<3;
    body.setAttribute('aria-busy',String(!!s.testing||!!s.committing));
    $('#model-hint').textContent=checked?(quota.used>=limit.valueAsNumber?'检测后已达上限。保存后可在秘书配置调整。':s.textOnly?'':
        s.provider?'保存后继续使用原会话和授权。':'可在会话中配置并运行自动任务。'):
      s.testing?'仅发送测试样本，不会发送草稿。':
      !validLimit(limit)?'每日上限请填写 3 到 10000 之间的整数。':
      warn?'检测需预留 3 次请求，请先调高上限或次日再试。':
      '检测最多发出 3 次示例请求，可能计费。';
    result.className=checked&&s.textOnly?'model-warning':'';
    result.textContent=checked?(s.textOnly?'对话正常。工具调用未通过，暂时无法配置或运行自动任务。':
      '✓  对话正常　 ✓  工具调用通过'):'';
  }
  function setService(){
    const isCustom=customService();
    custom.hidden=$('#model-custom-base').hidden=!isCustom;
    model.hidden=isCustom;
    model.replaceChildren(...currentPreset().models.map(id=>new Option(id,id)));
    $('#model-model-label').htmlFor=isCustom?'model-custom':'model-model';
  }
  // 服务地址改变后不能将原密钥带到另一个接收方。
  function changedEndpoint(){
    const filled=!!secret.value;
    erase();render();
    if(filled)error('服务地址已变化，请确认后重新填写密钥。');
  }
  service.onchange=()=>{setService();changedEndpoint()};
  base.oninput=changedEndpoint;
  custom.oninput=model.onchange=checkExisting;
  secret.oninput=()=>{clear.hidden=!secret.value};
  clear.onclick=()=>{erase();secret.focus()};
  limit.oninput=render;
  edit.onclick=()=>{
    discard(session);erase();error('');render();
    (session.provider?secret:service).focus();
  };
  function refreshUsage(s,usage){
    if(!s||s!==session||s.stale)return;
    const modified=s.usage.limit!==limit.valueAsNumber;
    if(!modified)limit.value=usage.limit;
    s.usage=usage;
    if(usage.used+3>usage.limit)options.open=true;
    render();
  }
  async function open(provider=null){
    if(session||sendingOwner||checkingReceipt||setupBusy||connections.busy()||changing)
      return toast('正在核对当前操作，请稍后再试。',true);
    connections.openMenu(false);
    const s=session={provider,selection:conversation.selection,presets:null,usage:null,id:'',ticket:''};
    body.hidden=$('#model-footer').hidden=true;
    closeButton.disabled=false;
    options.open=false;
    result.className='';result.textContent='正在读取本机设置…';
    $('#model-title').textContent=provider?'更新模型密钥':'连接模型 API';
    $('#model-subtitle').textContent=provider?'保存后原任务将继续使用此连接，可能计费。':'用已有的 API Key 连接模型。';
    error('');erase();
    dialog.showModal();dialog.scrollTop=0;
    try{
      const info=await call('info');
      if(session!==s||s.stale)return;
      s.presets=info.presets;s.usage=info.usage;
      service.replaceChildren(...Object.entries(s.presets).map(([id,p])=>new Option(p.name,id)));
      const endpoint=provider?.modelApi;
      if(endpoint)service.value=endpoint.service;
      setService();
      if(endpoint&&!customService())model.value=endpoint.model;
      custom.value=endpoint?.model||'';
      base.value=endpoint?.base||'';
      limit.value=info.usage.limit;
      body.hidden=$('#model-footer').hidden=false;
      refreshUsage(s,info.usage);
      (provider?secret:service).focus({preventScroll:true});
    }catch(err){
      if(session!==s||s.stale)return;
      result.textContent='';error('模型设置读取失败，请关闭后重试。');
    }
  }
  async function detect(){
    const s=session;
    if(!s||s.id||s.committing||test.disabled||expired(s))return;
    if(customService()&&(!custom.reportValidity()||!base.reportValidity()))return;
    if(!secret.reportValidity())return;
    const id=crypto.randomUUID().replaceAll('-','');
    const modelId=customService()?custom.value.trim():model.value;
    const address=customService()?base.value.trim().replace(/\/+$/,''):currentPreset().base;
    if(customService())base.value=address;
    s.id=id;s.testing=true;
    const request=call('test',{id,selection:s.selection,service:service.value,base:address,model:modelId,
      secret:secret.value,limit:limit.valueAsNumber,previous:s.usage.limit,
      replace:s.provider?.id||'',version:s.provider?.attempt||''});
    erase();error('');render();
    try{
      const response=await request;
      if(session!==s||s.id!==id)return;
      s.testing=false;s.ticket=response.ticket;s.textOnly=response.textOnly;
      s.timer=setTimeout(()=>{
        if(session!==s||s.id!==id||s.committing)return;
        discard(s);s.retry=true;render();error('检测已过期，请重新输入密钥并检测。');
      },180000);
      refreshUsage(s,response.usage);
      saveButton.focus({preventScroll:true});
      $('#model-footer').scrollIntoView({block:'nearest'});
    }catch(err){
      if(session!==s||s.id!==id||expired(s,err))return;
      discard(s);s.testing=false;s.retry=true;render();
      error(err.status?err.message:'未收到检测结果，请核对今日用量后再试。');
      await reconcile(s);
    }
  }
  test.onclick=detect;
  async function reconcile(s){
    const id=s.id;
    try{
      const {usage}=await call('info');
      if(session===s&&s.id===id&&!s.committing)refreshUsage(s,usage);
    }catch{/* 保留原错误。 */}
    action(refreshSecretary);
  }
  saveButton.onclick=async()=>{
    const s=session;
    if(!s?.ticket||s.committing||expired(s))return;
    if(limit.valueAsNumber>s.usage.limit&&!raiseLimit(limit.valueAsNumber))return;
    s.committing=true;error('');render();
    let data;
    try{
      data=await call('save',{id:s.id,ticket:s.ticket,selection:s.selection});
    }catch(err){
      s.committing=false;
      if(expired(s,err))return;
      discard(s);s.retry=true;render();
      error(err.status?err.message:'尚未收到保存回执，请先关闭并核对已保存的连接。');
      await reconcile(s);
      return;
    }
    s.committing=false;s.id='';
    clearTimeout(s.timer);close();
    await action(()=>connections.modelSaved(data));
  };

  function usageButtons(){
    const valid=validLimit(usageLimit);
    usageLimit.setAttribute('aria-invalid',String(!valid));
    usageSave.disabled=changing||!valid||usageLimit.valueAsNumber===Number(usageLimit.dataset.previous);
    add.disabled=changing||!valid||usageLimit.valueAsNumber>=10000;
    usageLimit.disabled=changing;
  }
  function usageView(usage,reset=false){
    const section=$('#model-usage');
    section.hidden=!usage||!providers().length&&!usage.used;
    if(section.hidden)return;
    const current=usageLimit.valueAsNumber,previous=usageLimit.dataset.previous;
    if(reset||!previous||current===Number(previous)||current===usage.limit){
      usageLimit.value=usage.limit;
      usageLimit.dataset.previous=usage.limit;
    }
    section.classList.toggle('model-full',usage.used>=usage.limit);
    $('#usage-today').textContent=count(usage);
    usageButtons();
  }
  function paint(picked){
    if(session&&!session.committing)expired(session);
    const label=providers().length?'添加模型 API':'连接模型 API';
    for(const button of document.querySelectorAll('#conversation-settings [data-model-open],#assistant-menu [data-model-open]'))
      button.textContent=label;
    $('#model-update').hidden=!picked?.modelApi||picked.phase==='keyRequired'&&picked.quota!=='limited';
    $('#model-forget').hidden=!picked?.modelApi;
    $('#model-update').disabled=$('#model-forget').disabled=changing||connections.busy();
    usageView(conversation.modelUsage);
  }
  function adjust(){
    connections.openMenu(false);
    if($('#view-secretary').hidden)$('[data-view="secretary"]').click();
    usageLimit.focus();
    usageLimit.select();
    usageLimit.scrollIntoView({block:'center'});
  }
  function begin(p){
    if(p.quota==='limited')adjust();
    else open(p);
  }
  function raiseLimit(value){
    return confirm('将本机所有模型 API 的每日请求上限提高到 '+value+' 次？因达到上限暂停的队列可能继续执行并计费。');
  }
  async function setLimit(inDialog){
    const s=inDialog?session:null;
    if(changing||s?.id||s?.committing)return;
    const input=s?limit:usageLimit;
    if(!input.reportValidity())return;
    const desired=input.valueAsNumber,previous=s?s.usage.limit:Number(usageLimit.dataset.previous);
    if(desired===previous)return;
    if(desired>previous&&!raiseLimit(desired))return;
    changing=true;usageButtons();showError('#usage-error',null);
    if(s){s.committing=true;render();error('')}
    try{
      const {usage}=await call('limit',{limit:desired,previous});
      if(s)refreshUsage(s,usage);
      usageView(usage,true);
      if(!s)toast('每日请求上限已保存。');
    }catch(err){
      const message=err.status?err.message:'未收到保存回执，请刷新确认每日上限。';
      if(s)error(message);
      else showError('#usage-error',Error(message));
      // 保留他人已经保存的新上限，不能沿用旧页面的基准继续覆盖。
      if(err.status){
        try{
          const {usage}=await call('info');
          usageView(usage,true);
          if(s){limit.value=usage.limit;refreshUsage(s,usage)}
        }catch{/* 保留原错误。 */}
      }
    }finally{
      changing=false;usageButtons();
      if(s){s.committing=false;render();if(!$('#model-error').textContent)result.textContent='每日请求上限已保存。'}
      await action(()=>refreshSecretary(true));
    }
  }
  usageLimit.oninput=()=>{
    usageButtons();
    showError('#usage-error',validLimit(usageLimit)?null:Error('每日请求上限请填写 3 到 10000 之间的整数。'));
  };
  add.onclick=()=>{
    usageLimit.value=Math.min(10000,usageLimit.valueAsNumber+50);usageButtons();
    usageSave.focus({preventScroll:true});
  };
  changeLimit.onclick=()=>setLimit(true);
  usageSave.onclick=()=>setLimit(false);
  $('#model-adjust').onclick=adjust;
  document.addEventListener('click',event=>{
    if(event.target.closest('[data-model-open]'))open();
  });
  $('#model-update').onclick=()=>open(connections.picked());
  $('#model-forget').onclick=async()=>{
    const p=connections.picked();
    if(!p?.modelApi||changing)return;
    const question=p.inherited?'停止在这个工作台使用 '+label(p)+' 的旧版密钥？原工作台的密钥会保留。':'移除 '+label(p)+' 的本机密钥？';
    if(!confirm(question+'\n该连接将暂停调用，历史、排队任务和原绑定会保留。已发送的请求可能仍会计费。'))return;
    changing=true;paint(p);showError('#conversation-error',null);
    try{
      await call('forget',{provider:p.id,version:p.attempt});
      toast(p.inherited?'已停止引用原工作台密钥。':'密钥已移除。该连接已暂停。');
    }catch(err){
      showError('#conversation-error',err.status?err:Error('未收到移除回执，请刷新核对连接状态。'));
    }finally{
      changing=false;
      await action(()=>refreshSecretary(true));
      paint(connections.picked());
    }
  };
  return {begin,paint,status,label,display,count,active:()=>!!session||changing};
})();
