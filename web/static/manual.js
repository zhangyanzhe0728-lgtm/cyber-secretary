'use strict';
// 手动提交与会话草稿互不占用。只在原工作台、原秘书、原标签页找回待核对标识。
window.manualRequests=(()=>{
  const keyFor=id=>roleSession.key+'.manual.'+id+'.'+roleSession.tabId;
  const storageKey=keyFor(roleSession.roleId);
  const card=$('#manual-receipt'),dialog=$('#panel');
  let pending=restore(),busy='',error='',receipt=null,originalRole='';
  function restore(){
    try{
      const saved=JSON.parse(sessionStorage.getItem(storageKey));
      if(typeof saved?.sourceId==='string'&&/^[a-f0-9-]{36}$/.test(saved.requestKey)&&Number.isSafeInteger(saved.at))
        return {sourceId:saved.sourceId,requestKey:saved.requestKey,at:saved.at};
    }catch{}
    return null;
  }
  function reference(){
    const {sourceId,requestKey,at}=pending;
    return JSON.stringify({sourceId,requestKey,at});
  }
  function store(){
    try{
      if(unresolved())sessionStorage.setItem(storageKey,reference());
      else sessionStorage.removeItem(storageKey);
    }catch{} // 禁止浏览器存储时仅在本页内保留。
  }
  const reviewing=()=>dialog.open&&$('#manual-review');
  const unresolved=()=>pending&&(!receipt||receipt.state==='unknown');
  const hasPending=()=>!!(busy||unresolved());
  const preventSwitch=id=>!!busy||!!unresolved()&&(!originalRole||id!==originalRole);
  // 只有服务器按原事件确认的负责人可接续查询。原稿、授权和重试参数均不跨秘书。
  function transfer(id){
    if(!pending||!originalRole||originalRole!==id||busy)return;
    const key=keyFor(id),ref=reference(),saved=sessionStorage.getItem(key);
    if(saved&&saved!==ref)throw Error('原秘书还有另一笔提交待核对。');
    sessionStorage.setItem(key,ref);
    window.addEventListener('pagehide',()=>{
      if(team.changing())sessionStorage.removeItem(storageKey);
    },{once:true});
  }
  function forget(){
    if(busy||!pending)return;
    if(unresolved()&&!confirm('还不能确认秘书是否收到。结束核对不会撤回原请求，重新提交可能重复处理。仍要结束核对吗？'))return;
    pending=null;receipt=null;error='';originalRole='';store();
    if(reviewing())dialog.close();
    paint();
  }
  function summary(){
    if(busy==='send')return ['正在提交','关闭窗口后仍可查看本次提交。'];
    if(busy==='check')return ['正在核对','只查原记录，不会再次提交。'];
    if(busy==='prepare')return ['正在核对配置','请核对原来源和接收方后再试。'];
    if(originalRole)return ['请切到'+team.name(originalRole)+'核对','只带上提交标识。原信和任务进度在负责秘书处查看。'];
    if(!receipt)return ['提交结果待核对','刚才没有收到回执。先看看秘书有没有收到，不会重发。'];
    if(receipt.letters?.length)return ['已找到原信','秘书已写入站内信。请打开原信查看进展或确认结果。'];
    if(receipt.jobStatus==='uncertain')return ['已收件，执行结果待核对','请在原秘书的待确认中核对，不要重复提交。'];
    if(receipt.jobStatus==='completed')return ['本轮处理已结束','暂未查到对应的站内信，可到事件记录查看处理情况。'];
    if(receipt.jobStatus==='running')return ['秘书正在处理','稍后可以再查一次，或到站内信查看。'];
    if(receipt.jobStatus==='pending')return ['已收到，正在排队','暂时还没有原信，无需重复提交。'];
    if(receipt.jobStatus)return ['已收到，请核对处理进度','请到事件记录查看本次处理状态。'];
    switch(receipt.state){
      case 'unknown':return ['暂未查到收件记录',pending.text?'请求可能还在途中。稍后再核对，或按原标识重试。':'请求可能还在途中。刷新后只保留提交标识，请稍后再核对。'];
      case 'unmatched':return ['已收件，未派单','提交时没有命中启用的订阅。请核对订阅条件。'];
      case 'dismissed':return ['已忽略','本次提交无需再分配。'];
      case 'expired':return ['已过期','本次提交已过期，无需再分配。'];
      case 'paused':return ['已收到，等待恢复接单','负责秘书已暂停接单，无需重新提交。'];
      case 'held':return ['已收件，等待核对',receipt.roleConflict?'请在站内信确认由哪位秘书处理。':'请在事件记录中核对交付范围。'];
      case 'queued':return ['已收到，正在排队','无需重复提交，稍后可在站内信查看。'];
      default:return ['已收件，请核对投递状态','请在事件记录中查看原因，不要另发同一请求。'];
    }
  }
  function paint(){
    const inside=reviewing();
    card.hidden=!pending||!!inside;
    card.replaceChildren();
    if(!pending)return;
    const host=inside||card;
    const [title,note]=summary(),known=!unresolved(),links=receipt?.letters||[];
    const source=sourceBy(pending.sourceId);
    const label=source?.name||pending.sourceId;
    const time=new Date(pending.at).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
    host.innerHTML=`<div class="manual-result">
      <div role="status"><strong>${esc(title)}</strong><p>${esc(note)}</p></div>
      <details><summary>查看提交详情</summary><p>${esc(label)} · ${esc(time)}</p>
        ${pending.text?`<p class="manual-original">${esc(pending.text)}</p>`:''}</details>
      ${error?`<p class="form-error" role="alert">${esc(error)}</p>`:''}
      <div class="line"></div></div>`;
    const line=host.querySelector('.line');
    function button(label,run,kind,cls=''){
      const b=document.createElement('button');
      b.type='button';b.textContent=label;b.className=cls;b.dataset.manual=kind;
      b.onclick=()=>action(()=>run(b));b.disabled=!!busy;
      line.append(b);
    }
    if(!busy)button(known?'知道了':'结束核对',forget,'dismiss','quiet');
    if(receipt?.state==='unknown'&&pending.text)
      button('按原请求重试',retry,'retry');
    button(busy==='check'?'核对中…':receipt||originalRole?'重新核对':'核对提交结果',check,'check',links.length||originalRole?'':'primary');
    if(originalRole)button('切到'+team.name(originalRole)+'核对 →',()=>team.switchTo(originalRole),'switch','primary');
    links.forEach((link,index)=>button(links.length===1?'查看原信 →':'查看原信 '+(index+1),b=>{
      if(link.seq)b.dataset.mailVersion=String(link.seq);
      actions.mailLink(link.id,b);
    },'letter','primary'));
  }
  async function check(){
    if(busy||!pending)return;
    busy='check';error='';originalRole='';paint();
    const {sourceId,requestKey}=pending;
    try{
      receipt=await ws('manualReceipt',{sourceId,requestKey});
      store();
    }catch(err){
      if(receipt?.state==='unknown')receipt=null;
      if(err.status===403&&typeof err.originalRole==='string'&&err.originalRole!==roleSession.roleId){
        receipt=null;originalRole=err.originalRole;store();
      }else error=err.status?err.message:'暂时连不上工作台，请稍后再核对。';
    }finally{busy='';paint()}
  }
  const rules=(doc,id)=>doc.subscriptions.filter(s=>s.enabled&&s.match.sourceId===id&&s.match.type==='manual.request');
  const role=(doc,id)=>doc.team?.roles.find(r=>r.id===id);
  function routing(doc,subs){
    return subs.map(s=>{
      const r=role(doc,Object.hasOwn(doc.team?.assignments||{},s.id)?doc.team.assignments[s.id]:'default');
      // 单秘书也要按自动任务配置核对接收助手。当前聊天助手可以不同。
      const provider=r?.automationProvider||doc.automationProvider||team.defaultProvider();
      const target=(r?r.name+' · ':'')+providerLabel(provider);
      return (s.name||s.id)+'（'+target+' · '+policies[s.delivery||'ask']+'）';
    }).join('、');
  }
  async function retry(){
    if(!pending?.text||receipt?.state!=='unknown'||busy)return;
    busy='prepare';error='';paint();
    let retry;
    try{
      const doc=await team.reloadConfiguration();
      if(!doc.team&&!doc.automationProvider){
        const current=await team.refresh(true);
        if(current.revision!==doc.revision||!team.defaultProvider()){
          error='暂时无法核对最新接收助手，未重试。';return;
        }
      }
      const source=doc.sources.find(s=>s.id===pending.sourceId&&s.kind==='manual');
      const subs=source&&rules(doc,source.id);
      if(!subs?.length){
        error=source?'原来源已无启用的订阅，未重试。':'原来源已移除，未重试。';
        return;
      }
      const changed=doc.revision!==pending.revision;
      const prompt=changed?'配置已变化，请核对最新分工。\n'+source.name+' · '+routing(doc,subs)+'\n':'';
      if(confirm(prompt+'用原来的来源、内容和提交标识再试一次？'))
        retry={...pending,revision:doc.revision};
    }catch(err){error=err.status?err.message:'无法核对最新配置，未重试。'}
    finally{busy='';paint()}
    if(retry)return submit(retry);
  }
  // 弹窗可以随时关闭，迟到的结果不得关闭别的弹窗或修改新草稿。
  async function submit(request,view){
    if(busy)return;
    pending=request;receipt=null;originalRole='';busy='send';error='';store();paint();
    const {sourceId,text,requestKey,revision}=request;
    let result;
    try{
      result=await ws('manualRequest',{sourceId,text,requestKey,revision});
    }catch(err){
      if(err.status===409&&view?.active()){
        pending=null;store();
        return await view.stale(sourceId);
      }
      error=err.status?err.message:'';
      if(view?.active())review();
      return;
    }finally{busy='';paint()}
    if(!view?.active()||!result.roleConflict&&!['paused','queued'].includes(result.state)){
      receipt=result;store();
      if(view?.active())review();
      else paint();
      return;
    }
    pending=null;store();paint();
    if(result.roleConflict){
      dialog.close();
      if(dirty.size||revision!==config.revision)return toast('请求已接收，请在站内信中核对分配。');
      return await actions.teamResolve(result.id);
    }
    const recipient=role(view.doc,result.roleId)?.name;
    if(result.state==='paused'){dialog.close();toast((recipient||'负责秘书')+'已暂停接单，等待恢复后处理。');return}
    dialog.close();toast(recipient?'请求已交给'+recipient+'，等待处理。':'请求已入队');
    if(!result.roleId||result.roleId===roleSession.roleId){navigate('secretary-chat');await refreshSecretary()}
  }
  function review(){
    panel('上次提交','<div id="manual-review"></div>');
    paint();
  }
  actions.manual=sourceId=>{
    if(pending)return review();
    // 按打开时的配置展示和提交。轮询不得悄悄改变原来源或接收方。
    let doc={...config};
    const sources=()=>doc.sources.filter(s=>s.kind==='manual');
    if(!sources().length)throw Error('请先添加手动请求来源');
    panel('发起请求',`<form id="manual-form">
      <label>事件来源<select name="sourceId" required></select></label>
      <small id="manual-routing"></small>
      <label>请求内容<textarea name="text" required maxlength="8000" rows="6" placeholder="说明目标、范围和需要的结果"></textarea></label>
      <div class="dialog-actions"><button type="submit" class="primary">提交给秘书</button></div>
    </form>`);
    const form=$('#manual-form'),source=form.elements.sourceId,input=form.elements.text,send=form.querySelector('button');
    const active=()=>form.isConnected&&dialog.open;
    function update(){
      const subs=rules(doc,source.value);
      $('#manual-routing').textContent=subs.length?'启用的订阅 · '+routing(doc,subs):
        source.value?'该来源暂无启用的订阅。':'请选择要提交的来源。';
      send.disabled=!subs.length;
    }
    function list(expected,initial=false){
      const all=sources(),available=all.filter(s=>rules(doc,s.id).length);
      const selected=expected||(initial&&available.length===1?available[0].id:'');
      source.innerHTML=option('',available.length?'请选择来源':'暂无可用来源',selected)+
        all.map(s=>option(s.id,s.name+(rules(doc,s.id).length?'':' · 暂无启用订阅'),selected)).join('');
      source.value=selected;
      update();
    }
    async function stale(id){
      doc=await team.reloadConfiguration();
      if(!active())return;
      list(id);
      $('#panel-error').textContent=source.value?'分工或配置已变化，本次未提交。请核对最新订阅和接收方后再提交。':'原来源已变化，本次未提交。请重新选择来源。';
    }
    source.onchange=update;list(sourceId,true);
    (source.value?input:source).focus();
    form.onsubmit=async event=>{
      event.preventDefault();
      if(pending||busy||send.disabled)return;
      const text=input.value.trim();
      if(!text){$('#panel-error').textContent='请填写请求内容';return}
      form.inert=true;$('#panel-error').textContent='';
      try{
        await submit({sourceId:source.value,text,requestKey:crypto.randomUUID(),revision:doc.revision,at:Date.now()},
                     {active,doc,stale});
      }catch(err){
        if(active())$('#panel-error').textContent=err.message;
        else toast(err.message,true);
      }finally{form.inert=false}
    };
  };
  dialog.addEventListener('close',paint);
  document.addEventListener('DOMContentLoaded',paint);
  return {hasPending,preventSwitch,transfer};
})();
