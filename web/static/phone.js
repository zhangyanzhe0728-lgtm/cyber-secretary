'use strict';
// 仅在本机工作台管理当前秘书的设备。手机没有管理接口，也不使用本人会话协议。
(()=>{
  const {roleId}=roleSession;
  const request=(action,body={})=>api('phone',{action,...body});
  const find=id=>document.getElementById('phone-'+id);
  const dialog=document.createElement('dialog');
  dialog.id='phone-panel';
  dialog.setAttribute('aria-labelledby','phone-title');
  dialog.innerHTML=`
    <div class="dialog-heading">
      <h2 id="phone-title">配对手机</h2>
      <button type="button" id="phone-refresh" class="quiet">刷新</button>
      <button type="button" id="phone-close" class="close" aria-label="关闭设备管理">×</button>
    </div>
    <div id="phone-error" class="form-error" role="alert"></div>
    <div id="phone-message" role="status"></div>
    <div id="phone-content" hidden>
      <div id="phone-drafts"></div>
      <div id="phone-pending"></div>
      <div id="phone-devices"></div>
      <div id="phone-invitation" hidden></div>
      <details id="phone-connect">
        <summary>连接新手机</summary>
        <p>把专用端口 <strong id="phone-port"></strong> 接入自己的私网 HTTPS 地址。不要转发工作台端口或公开到互联网。</p>
        <label>私网 HTTPS 地址
          <input id="phone-origin" type="url" placeholder="https://…" autocomplete="off" spellcheck="false">
        </label>
        <div class="line">
          <button type="button" id="phone-invite" class="primary">生成配对链接</button>
          <button type="button" id="phone-local" class="quiet">仅在本机试用</button>
        </div>
      </details>
      <details id="phone-options">
        <summary>添加只读查询</summary>
        <p id="phone-no-target">先启用一条业务订阅。暂时只能发送草稿。</p>
        <div id="phone-query-form" hidden>
          <p>只允许查询所选订阅最近一件事的状态，不含聊天或私信。启用后仍需为设备单独授权。</p>
          <label>事项订阅<select id="phone-target"></select></label>
          <label>查询名称<input id="phone-query-name" maxlength="48" autocomplete="off"></label>
          <label>允许的查询短语<input id="phone-phrases" maxlength="500" autocomplete="off"></label>
          <small>填写 1 至 5 条，用 | 分隔。其他文字只交给电脑核对。</small>
          <button type="button" id="phone-save-query" class="primary">保存并启用查询</button>
          <small>可到「事件订阅」停用。</small>
        </div>
      </details>
      <details id="phone-bridge">
        <summary>连接 Qwen Audio Agent</summary>
        <p>先按项目的 AGENT_SETUP.md 启用本机 MCP 工具，再发起配对。只接收待核对的草稿。</p>
        <button type="button" id="phone-connect-bridge">发起本机配对</button>
      </details>
    </div>`;
  document.body.append(dialog);
  const countButton=document.createElement('button');
  countButton.type='button';countButton.id='phone-incoming';countButton.hidden=true;
  $('#owner-form').before(countButton);
  let info=null,invitation=null,opened=false,busy=false,reading=false,serial=0,lastRead=0;
  // 本页已完成转入但清理回执可能丢失。刷新后仍只允许清理，不把已丢弃的输入重新打开。
  const importedKey=roleSession.key+'.phoneImported.'+roleId+'.'+roleSession.tabId;
  const imported=new Set();
  try{
    const ids=JSON.parse(sessionStorage.getItem(importedKey));
    if(Array.isArray(ids))for(const id of ids)if(typeof id==='string'&&/^[a-f0-9]{32}$/.test(id))imported.add(id);
  }catch{}
  function saveImported(){
    try{
      if(imported.size)sessionStorage.setItem(importedKey,JSON.stringify([...imported]));
      else sessionStorage.removeItem(importedKey);
    }catch{} // 临时存储被禁用时仅在本页内去重。这里不保存正文或设备信息。
  }
  function cleared(id){
    if(imported.delete(id))saveImported();
  }
  let connectionError=false;
  let lastPending='',lastDrafts='',lastDevices='',lastTargets='';

  function message(text){find('message').textContent=text}
  function report(error){
    const el=find('error');
    connectionError=error instanceof TypeError||error?.status>=500;
    el.textContent=connectionError?'暂时无法连接工作台。请点刷新核对，避免重复操作。':error?.message||'';
    if(error)el.scrollIntoView({block:'nearest'});
  }
  function badge(total){
    countButton.textContent=total+' 条手机草稿待核对 →';
    countButton.hidden=!total;
  }
  window.updatePhoneDraftCount=n=>{
    if(!opened&&!busy&&Number.isSafeInteger(n))badge(n);
  };
  function showList(id,title,html){
    const holder=find(id);
    holder.hidden=!html;
    holder.innerHTML=html?'<h3>'+title+'</h3>'+html:'';
  }
  const button=(action,id,label,style='',disabled=false)=>
    `<button type="button" class="${style}" data-device-op="${action}" data-id="${esc(id)}"${disabled?' disabled':''}>${label}</button>`;

  function destination(text){
    return {roleId,provider:conversation.provider,selection:conversation.selection,text};
  }
  window.phoneDeadline=at=>new Date(at).toLocaleString('zh-CN',
    {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
  function paintDrafts(){
    const drafts=info.drafts;
    let reason='';
    if(drafts.length){
      try{window.canOpenPhoneDraft(destination())}
      catch(error){reason=error.message||'请先连接会话助手。'}
    }
    const signature=JSON.stringify([drafts,[...imported],info.roleName,conversation.provider,conversation.name,reason]);
    if(signature===lastDrafts)return;
    lastDrafts=signature;
    showList('drafts','待本人核对',drafts.map(d=>imported.has(d.id)?`
      <article class="phone-card">
        <strong>已转入会话，等待清理暂存</strong>
        <small>不会再次转入或发送消息。</small>
        <div class="line">${button('ackTake',d.id,'清理暂存','quiet')}</div>
      </article>`:`
      <article class="phone-card">
        <strong><bdi>${esc(d.deviceName)}</bdi> · ${d.taken?'已领取，等待转入':'未发送'}</strong>
        <p class="phone-text" dir="auto">${esc(d.text)}</p>
        <small>${reason?esc(reason):'转到'+esc(info.roleName)+' · '+esc(conversation.name)+'，由你确认发送。'}</small>
        ${Number.isSafeInteger(d.expiresAt)?'<small class="phone-deadline">请在 '+esc(window.phoneDeadline(d.expiresAt))+' 前处理，解除配对后会失效。</small>':''}
        <div class="line">
          ${reason?button('chat',d.id,'回到会话','primary'):button('take',d.id,'转到会话','primary')}
          ${button('dismiss',d.id,'放弃草稿','quiet')}
        </div>
      </article>`).join(''));
  }
  function paintPending(){
    const signature=JSON.stringify([info.revision,info.queries,info.asr,info.pending]);
    if(lastPending===signature)return;
    const previous=new Set([...find('pending').querySelectorAll('[data-id]')].map(b=>b.dataset.id));
    lastPending=signature;
    const options=info.queries.map(q=>option(q.id,q.name,'')).join('');
    const rows=info.pending.map(p=>{
      const scopes=p.bridge?'<p>Qwen Audio Agent · 仅可交草稿</p>':`
        <label>可用范围<select data-query><option value="">只交草稿</option>${options}</select></label>
        ${info.queryEnabled?'':'<small>秘书尚未启用。要查询进度，请先在工作台启用秘书。</small>'}
        <small data-scope></small>
        <small data-phrases></small>
        <label class="check" data-play hidden><input type="checkbox" data-announce>手机在前台时播报本次查询的通用提示</label>
        ${info.asr?'<label class="check"><input type="checkbox" data-cloud>允许用户逐次同意后使用通义转写，可能产生费用</label>':''}`;
      return `<article class="phone-card">
        <strong>允许「<bdi>${esc(p.name)}</bdi>」连接${esc(info.roleName)}吗？</strong>
        <div class="phone-code" dir="ltr">${esc(p.code)}</div>
        <label class="check"><input type="checkbox" data-match>两端配对码一致</label>
        ${scopes}
        <div class="line">
          ${button('approve',p.id,'确认配对','primary',true)}
          ${button('reject',p.id,'拒绝','quiet')}
        </div>
      </article>`;
    });
    showList('pending','等待确认',rows.join(''));
    if(info.pending.some(p=>!previous.has(p.id))){
      forgetInvite();
      find('pending').scrollIntoView({block:'nearest'});
      message('请核对两端显示的配对码。');
    }
  }
  function paintDevices(){
    const signature=JSON.stringify([info.devices,info.queries]);
    if(signature===lastDevices)return;
    lastDevices=signature;
    const rows=info.devices.map(d=>{
      const allowed=d.queryId?info.queries.find(q=>q.id===d.queryId)?.name||'查询需重新授权':'只交草稿';
      const scope=d.invalid?(typeof d.invalid==='string'?d.invalid:'授权已失效，请解除后重新配对。'):
        [d.bridge?'Qwen Audio Agent':'',allowed,d.announce?'前台播报':'',d.cloud?'可申请通义转写':''].filter(Boolean).join(' · ');
      return `<article class="phone-card phone-device">
        <div><strong><bdi>${esc(d.name)}</bdi></strong><small${d.invalid?' class="phone-invalid"':''}>${esc(scope)}</small></div>
        ${button('revoke',d.id,'解除配对','danger')}
      </article>`;
    });
    showList('devices','已配对',rows.length?rows.join('')+'<small>配对最长 12 小时。重启工作台或更改权限后需重新配对，原任务由原秘书继续处理。</small>':'');
  }
  function paintTargets(){
    const targets=info.targets||[];
    const signature=JSON.stringify([info.revision,targets]);
    if(signature===lastTargets)return;
    lastTargets=signature;
    find('no-target').hidden=!!targets.length;
    find('query-form').hidden=!targets.length;
    find('target').innerHTML='<option value="">请选择订阅</option>'+targets.map(t=>option(t.id,t.name,'')).join('');
  }
  function paint(data){
    if(data.roleId!==roleId)throw Error('配对的秘书已变化，请重新打开工作台。');
    if(connectionError)report();
    const first=!info;
    info=data;
    for(const id of imported)if(!info.drafts.some(d=>d.id===id))cleared(id);
    find('title').textContent=info.roleName+' · 配对设备';
    find('port').textContent='127.0.0.1:'+info.port;
    if(first){
      const origin=info.origin||'';
      find('origin').value=origin.startsWith('https://')?origin:'';
      find('connect').open=!(info.devices.length||info.drafts.length||info.pending.length);
    }
    find('content').hidden=false;
    paintDrafts();paintPending();paintDevices();paintTargets();
    badge(info.drafts.length);
  }
  async function refresh(){
    const ticket=++serial;
    const data=await request('status');
    if(ticket===serial&&opened)paint(data);
  }
  async function change(fn){
    if(!opened||busy)return;
    serial++;
    busy=true;
    find('content').inert=true;
    find('refresh').disabled=find('close').disabled=true;
    report();message('');
    try{
      await fn();
      if(dialog.open)await refresh();
    }catch(error){report(error)}
    finally{
      busy=false;
      find('content').inert=false;
      find('refresh').disabled=find('close').disabled=false;
    }
  }

  function forgetInvite(){
    if(!invitation)return;
    clearTimeout(invitation.timer);
    invitation=null;
    find('invitation').replaceChildren();
    find('invitation').hidden=true;
  }
  function cancelInvite(){
    const id=invitation?.id;
    forgetInvite();
    return id?request('cancel',{id}):Promise.resolve();
  }
  async function invite(origin){
    await cancelInvite();
    const data=await request('invite',{origin});
    const card=find('invitation');
    const seconds=Math.max(1,Math.min(180,data.expiresIn));
    invitation={id:data.id,timer:setTimeout(()=>{
      forgetInvite();message('配对邀请已到期，如需连接请重新生成。');
    },seconds*1000)};
    card.hidden=false;
    const cancel='<button id="phone-cancel" type="button" class="quiet">撤销邀请</button>';
    if(data.bridge){
      card.innerHTML=`<strong>在 Qwen Audio Agent 中说「连接赛博秘书」</strong>
        <p>调用 voice_connect 后，回来核对两端的配对码。邀请在 ${seconds} 秒内有效。</p>${cancel}`;
    }else{
      const local=origin.startsWith('http://127.0.0.1:');
      const qr=!local&&/^data:image\/png;base64,[a-zA-Z0-9+/=]+$/.test(data.qr||'');
      card.innerHTML=`<strong>${local?'仅在这台电脑的新标签页中试用':qr?'请用本人的手机扫码':'请在本人手机上打开链接'}</strong>
        <p>链接限用一次，${seconds} 秒内有效，请勿公开。</p>
        ${qr?'<img width="180" height="180" alt="手机配对二维码">':''}
        <input id="phone-url" aria-label="一次性配对链接" autocomplete="off" readonly>
        <div class="line"><button type="button" id="phone-copy">复制链接</button>${cancel}</div>`;
      if(qr)card.querySelector('img').src=data.qr;
      find('url').value=data.url;
      find('copy').onclick=async()=>{
        const field=find('url');
        try{
          await navigator.clipboard.writeText(field.value);
          if(field.isConnected)message('已复制链接，请勿转发给他人。');
        }catch{
          if(field.isConnected){field.select();message('请手动复制已选中的链接。')}
        }
      };
    }
    find('cancel').onclick=()=>change(cancelInvite);
    card.scrollIntoView({block:'nearest'});
  }
  find('invite').onclick=()=>change(async()=>{
    const origin=find('origin').value.trim();
    if(!/^https:\/\//i.test(origin))throw Error('请填入语音入口的私网 HTTPS 地址，或选择仅在本机试用。');
    await invite(origin);
  });
  find('local').onclick=()=>change(()=>invite('http://127.0.0.1:'+info.port));
  find('connect-bridge').onclick=()=>change(()=>invite('qwen'));
  find('pending').onchange=event=>{
    const card=event.target.closest('article');
    if(!card)return;
    card.querySelector('[data-device-op=approve]').disabled=!card.querySelector('[data-match]').checked;
    if(event.target.matches('[data-query]')){
      const choice=info.queries.find(q=>q.id===event.target.value);
      card.querySelector('[data-scope]').textContent=choice?.scope||'';
      card.querySelector('[data-phrases]').textContent=choice?'允许的短语 · '+choice.phrases.join('、'):'';
      card.querySelector('[data-play]').hidden=!choice;
      card.querySelector('[data-announce]').checked=false;
    }
  };
  find('save-query').onclick=()=>change(async()=>{
    if(dirty.size)throw Error('请先保存或放弃尚未提交的配置。');
    if(config.revision!==info.revision)throw Error('配置已变化，请刷新工作台核对后重试。');
    const targetId=find('target').value,name=find('query-name').value.trim(),phrases=find('phrases').value.trim();
    if(!targetId||!name||!phrases)throw Error('请选择事项订阅并填写名称和短语。');
    if(phrases.split('|').length>5||phrases.split('|').some(p=>!p.trim()))throw Error('请用 | 分隔 1 至 5 条短语。');
    await request('addQuery',{revision:info.revision,targetId,name,phrases});
    find('target').value=find('query-name').value=find('phrases').value='';
    find('options').open=false;
    message(info.queryEnabled?'已启用查询。配对时可选择这个范围。':'查询已保存。请先启用秘书，再授权手机查询。');
    await team.reloadConfiguration();
    await team.refresh(true);
  });

  function removeDraft(id){
    info.drafts=info.drafts.filter(d=>d.id!==id);
    badge(info.drafts.length);
    paintDrafts();
  }
  // take 只预留给当前页。转入确认与撤销由服务端排序，收到明确许可后才改动输入框。
  async function take(id){
    const draft=info.drafts.find(d=>d.id===id);
    if(!draft||imported.has(id))return;
    const data=destination(draft.text);
    window.canOpenPhoneDraft(data);
    try{
      const held=await request('take',{id});
      if(held.id!==id||held.text!==draft.text)throw Error('这份草稿已变化，请刷新核对。');
      window.canOpenPhoneDraft(data);
      const result=await request('finishTake',{id,awaitImport:true});
      if(result.ok!==true||result.id!==id)throw Error('未能核实转入许可，请刷新核对。');
    }catch(error){
      if(error.status===409){
        removeDraft(id);
        throw Error('草稿已失效、撤回或由其他页面领取，未转入会话。');
      }
      throw error;
    }
    if(!window.openPhoneDraft(data))throw Error('请在当前会话重新打开草稿。');
    imported.add(id);
    saveImported();
    removeDraft(id);
    dialog.close();
    navigate('secretary-chat');
    $('#owner-text').focus();
    try{
      await request('ackTake',{id});
      cleared(id);
    }catch(error){
      if(error.status===409)cleared(id);
      else toast('草稿已转入会话，未发送。请在配对设备中刷新并核对暂存。',true);
    }
  }
  async function apply(op,id,card){
    if(op==='chat'){
      dialog.close();
      navigate('secretary-chat');
      return;
    }
    if(op==='take')return take(id);
    if(op==='ackTake'&&imported.has(id)){
      await request('ackTake',{id});
      cleared(id);
      message('已清理暂存。');
      return;
    }
    if(op==='dismiss'){
      if(!confirm('放弃这份手机草稿？它不会发送，放弃后无法恢复。'))return;
      await request('dismiss',{id});
      message('已放弃草稿，未发送消息。');
      return;
    }
    if(op==='approve'){
      const pending=info.pending.find(p=>p.id===id);
      if(!pending||!card.querySelector('[data-match]').checked)return;
      const queryId=pending.bridge?'':card.querySelector('[data-query]').value;
      const announce=!!queryId&&card.querySelector('[data-announce]').checked;
      const cloud=!pending.bridge&&!!card.querySelector('[data-cloud]')?.checked;
      await request('approve',{id,code:pending.code,revision:info.revision,queryId,announce,cloud});
      message('已配对，权限仅对当前秘书生效。');
    }else if(op==='revoke'||op==='reject'){
      if(op==='revoke'&&!confirm('解除后，这台设备无法继续查询或提交，尚未确认转入的草稿将失效。已确认的转入和已接收的任务不受影响。'))return;
      await request('revoke',{id});
      message(op==='reject'?'已拒绝配对。':'已解除配对。');
    }
  }
  dialog.addEventListener('click',event=>{
    const button=event.target.closest('[data-device-op]');
    if(!button||button.disabled)return;
    change(()=>apply(button.dataset.deviceOp,button.dataset.id,button.closest('article')));
  });

  function open(){
    if(opened)return;
    if(status.paused){toast('迁入工作台仍在暂停，请先核对恢复。',true);return}
    window.ownerSpeech?.cancel();
    opened=true;info=null;lastRead=Date.now();
    lastDrafts=lastPending=lastTargets=lastDevices='';
    find('title').textContent='配对设备';
    find('content').hidden=true;
    find('options').open=find('bridge').open=false;
    find('query-name').value=find('phrases').value='';
    dialog.showModal();
    change(async()=>{});
  }
  window.openPhoneSettings=open;
  find('settings').onclick=countButton.onclick=open;
  find('refresh').onclick=()=>change(async()=>{});
  find('close').onclick=()=>dialog.close();
  dialog.addEventListener('cancel',event=>{if(busy)event.preventDefault()});
  dialog.addEventListener('close',()=>{
    opened=false;info=null;serial++;
    lastDrafts=lastPending=lastDevices=lastTargets='';
    for(const id of ['pending','drafts','devices'])find(id).replaceChildren();
    cancelInvite().catch(()=>toast('暂时无法核对撤销结果，邀请到期后自动失效。',true));
  });
  document.addEventListener('assistant-changed',()=>{if(opened&&info)paintDrafts()});

  async function poll(){
    if(!opened||reading||busy||document.hidden||status.paused||document.body.classList.contains('paused'))return;
    if(Date.now()-lastRead<3000)return;
    const previous=serial;
    reading=true;lastRead=Date.now();
    try{
      await refresh();
    }catch(error){
      if(opened&&previous+1===serial)report(error);
    }finally{reading=false}
  }
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){lastRead=0;poll()}});
  setInterval(poll,1000);
})();
