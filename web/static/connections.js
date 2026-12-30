'use strict';
// 助手选择只决定下一次投递。消息、审批和中断由其原始的会话处理。
let conversation={selection:'codex',provider:'codex',name:'Codex',textOnly:false,nativeThreads:true,providers:[]};
const connections=(()=>{
  const choices=$('#conversation-choices'),select=$('#conversation-select'),check=$('#conversation-check');
  const picker=$('#assistant-picker'),flag=$('#first-flag'),menu=$('#assistant-menu');
  const stored=new Map(),stopping=new Set();
  let picked='',switching=false,expected='',savedRuns=[],loaded=false,externalDraft=false,preparing=null;
  const entries=()=>conversation.providers||[];
  const current=()=>entries().find(item=>item.id===conversation.provider);
  const pickedEntry=()=>entries().find(p=>p.id===picked);
  const title=p=>p.modelApi?modelApi.label(p):p.shortName;
  const capability=p=>p.textOnly?'仅对话':'对话与自动任务';
  function row(p,where){
    const selected=p.id===(where==='settings'?picked:conversation.provider);
    const ready=firstUse.ready(p),status=firstUse.label(p);
    const action=firstUse.labelAction(p);
    const summary=p.modelApi?[modelApi.display(p),capability(p),ready?'':status].filter(Boolean).join(' · '):
      where==='start'&&firstUse.simpleAction(p)?capability(p):[status,capability(p)].join(' · ');
    const next=where==='settings'?'':ready?selected?'✓':'›':action;
    const icon=p.modelApi?'<rect x="5" y="5" width="14" height="14" rx="3"/><path d="M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3M9 12h6m-3-3v6"/>':!p.nativeThreads?'<path d="M7 7 2 12l5 5M17 7l5 5-5 5M15 3 9 21"/>':
      '<rect x="2" y="3" width="20" height="18" rx="4"/><path d="m7 9 3 3-3 3m6 0h4"/>';
    return '<button type="button" data-assistant="'+esc(p.id)+'"'+(p.modelApi?' data-api':'')+
      (where==='settings'?' aria-pressed="'+selected+'"':ready&&selected?' aria-current="true"':'')+
      (switching||firstUse.busy(p)?' disabled':'')+'>'+
      (where==='settings'?'':'<span class="assistant-mark" aria-hidden="true"><svg viewBox="0 0 24 24">'+icon+'</svg></span>')+
      '<span><strong>'+esc(p.modelApi?p.shortName:p.name)+'</strong><small>'+esc(summary)+'</small></span>'+
      (next?'<span class="assistant-next">'+esc(next)+'</span>':'')+'</button>';
  }
  function paintList(box,where){
    let html=entries().map(p=>row(p,where)).join('');
    if(where==='start')html+='<button type="button" data-model-open>'+
      '<span class="assistant-mark" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M8 8V3m8 5V3M5 8h14M7 8v4a5 5 0 0 0 10 0V8m-5 9v1a3 3 0 0 1-3 3H6"/></svg></span>'+
      '<span><strong>模型 API</strong><small>用已有的 API Key</small></span><span class="assistant-next">直接连接</span></button>';
    if(box.dataset.render===html)return;
    const focused=box.contains(document.activeElement)?document.activeElement.dataset.assistant:null;
    box.innerHTML=html;box.dataset.render=html;
    if(focused)[...box.children].find(b=>b.dataset.assistant===focused)?.focus({preventScroll:true});
  }
  function paint(){
    const active=current(),usable=entries().some(p=>firstUse.ready(p));
    const vague=!active||(!usable&&conversation.automatic&&!secretaryMessages.size);
    const waiting=firstUse.busy(),plan=$('#assistant-plan');
    picker.hidden=!entries().length;
    flag.disabled=switching||!entries().length;
    const name=preparing?preparing.entry.shortName+' 连接中…':vague?(waiting?'正在检测':'选择助手'):active.modelApi?active.shortName:active.name;
    $('#conversation-name').textContent=name;
    plan.textContent=preparing||vague?'':active.modelApi&&firstUse.ready(active)?
      modelApi.display(active):firstUse.label(active,true);
    plan.hidden=!plan.textContent;
    flag.dataset.tone=vague||preparing?'idle':firstUse.ready(active)?'ready':'warn';
    flag.title=!preparing&&!vague&&active.modelApi?title(active):'';
    flag.setAttribute('aria-label',[flag.title||name,flag.title&&firstUse.ready(active)?'':plan.textContent,'切换助手'].filter(Boolean).join('，'));
    paintList($('#assistant-list'),'menu');
    $('#assistant-refresh').disabled=waiting||switching||firstUse.detecting();
    $('#assistant-refresh').textContent=entries().some(p=>p.modelApi)?'刷新状态':'重新检测';
    const processor=entries().find(p=>p.id===conversation.automationProvider);
    $('#assistant-hint').textContent=(config.secretary?.enabled&&processor?'自动任务由 '+title(processor)+' 处理。':'')+
      (savedRuns.length?'切换只影响新消息，原任务继续处理。':'不会自动转发其他助手的对话。');
    if(!$('#view-secretary').hidden)paintProcessor();
    if(!$('#assistant-start').hidden)paintList($('#assistant-start'),'start');
    if(!entries().some(p=>p.id===picked))picked=active?.id||entries()[0]?.id;
    const entry=pickedEntry();
    if(!entry)return;
    paintList(choices,'settings');
    const same=entry===active,ready=firstUse.ready(entry);
    check.disabled=waiting||switching||firstUse.detecting();
    select.disabled=firstUse.busy(entry)||switching;
    check.hidden=!!entry.modelApi;
    modelApi.paint(entry);
    select.textContent=waiting?'正在检测…':!ready?firstUse.labelAction(entry):same?'进入会话':'切换并返回会话';
    $('#conversation-current').textContent=active?'当前使用 '+title(active):'请选择助手';
    const note=$('#conversation-note');
    let html='<p>切换只影响新消息。已接收的任务、审批和授权仍由原助手处理。</p>';
    if(entry.modelApi)html+='<p>服务地址 · '+esc(entry.modelApi.base)+'</p>';
    if(entry.textOnly)html+='<p>仅支持文字对话，不执行工具或自动任务。'+esc(entry.loginHint)+'</p>';
    if(entry.installUrl&&!ready)html+='<a href="'+esc(entry.installUrl)+'" target="_blank" rel="noopener noreferrer">官方安装说明 ↗</a>';
    if(note.dataset.render!==html){note.innerHTML=html;note.dataset.render=html}
  }
  let processorEdited=false;
  function paintProcessor(reset=false){
    if(reset)processorEdited=false;
    const all=entries().filter(p=>!p.textOnly),box=$('#automation-choices');
    if(!all.length)return;
    const configured=!!config.automationProvider||config.secretary?.enabled||!conversation.initialProcessor;
    // 连接轮询和配置重载可能先后返回。表单始终以这次要提交的配置版本为准。
    const saved=config.automationProvider||team.defaultProvider()||conversation.automationProvider;
    const original=all.find(p=>p.id===saved);
    const selected=(processorEdited&&box.querySelector(':checked')?.value)||(!configured&&firstUse.ready(current())&&!current().textOnly?current().id:saved);
    const choice=all.find(p=>p.id===selected)||original;
    if(!choice)return;
    const html=all.map(p=>'<label class="processor-choice"><input type="radio" name="automationProvider" value="'+esc(p.id)+'" '+(p.modelApi?'data-api ':'')+
      (choice===p?'checked':'')+'><span>'+esc(title(p))+'</span><small>'+esc(firstUse.label(p,true))+'</small></label>').join('');
    if(box.dataset.render!==html||box.querySelector(':checked')?.value!==choice.id){
      const focused=box.contains(document.activeElement);box.innerHTML=html;box.dataset.render=html;
      if(focused)box.querySelector(':checked')?.focus();
    }
    const mismatch=roleSession.roleId==='default'&&config.automationProvider&&conversation.automationProvider&&saved!==conversation.automationProvider;
    $('#automation-current').textContent=mismatch?'执行助手有变，请刷新核对':
      configured&&original?'当前使用 '+title(original):'首次启用时确定';
    $('#automation-note').textContent=(configured&&selected!==saved?'保存后，新触发的事件会交给 '+title(choice)+' 处理，可能消耗该账号额度。':'右上角切换对话不会更改这里。')+
      '已接收的任务、审批和回报仍归原助手。';
    $('#session-scope').textContent=choice.nativeThreads?'指令、超时和工作台工具由助手共用。下方原生参数仅适用于 '+choice.shortName+'。':
      choice.modelApi?'模型 API 使用当前连接的模型和密钥，仅可使用工作台授权的工具。':
      choice.shortName+' 使用本机 CLI 的账号和模型，只接收工作台授权的工具。';
    secretaryEditor.setProvider(choice);
  }
  $('#automation-choices').addEventListener('change',()=>{processorEdited=true;paintProcessor()});
  function openMenu(open){
    menu.hidden=!open;
    flag.setAttribute('aria-expanded',String(open));
    if(open)paint();
  }
  function returnToChat(){
    openMenu(false);
    navigate('secretary-chat');
    action(()=>refreshSecretary(true));
  }
  async function choose(entry,automatic=false,review=false){
    if(switching||modelApi.active()||!entry&&!automatic)return;
    openMenu(false);
    const settings=!$('#view-secretary').hidden;
    const errorBox=settings?'#conversation-error':'#owner-error';
    if(sendingOwner||checkingReceipt||setupBusy)
      return showError(errorBox,Error('正在核对当前操作，请稍后切换。'));
    if(preparing){
      preparing=null;updateComposer();
      if(entry===current()&&!settings)return;
    }
    if(!automatic&&!review&&!firstUse.ready(entry))return firstUse.begin(entry);
    const previous=conversation.selection;
    let selected;
    // 检测结果可能已由另一页使用。只主动复查一次，等待期间仍可选回原助手。
    for(let n=0;n<2;n++){
      let proof={};
      if(!automatic&&!review&&!entry.nativeThreads){
        // 连接较慢时允许随时选回原助手，不让等待中的检测替用户保存偏好。
        const intent=preparing={entry};
        const status=await firstUse.verify(entry);
        if(preparing!==intent)return;
        preparing=null;
        if(previous!==conversation.selection||!firstUse.ready(entry)){
          updateComposer();
          if(previous===conversation.selection)showError(errorBox,Error('连接状态已变化，请核对后重新连接。'));
          return;
        }
        proof={verified:status.attempt||''};
      }
      switching=true;
      showError(errorBox,null);updateComposer();
      try{
        const data=await ws('connections',automatic?{action:'recommend',selection:previous}:
          {action:review?'review':'select',provider:entry.id,selection:previous,...proof});
        if(data.recheck){
          if(entry.modelApi){
            await refreshSecretary(true);
            throw Error('连接状态已变化，请核对后重新选择助手。');
          }
          if(!n&&previous===conversation.selection)continue;
          throw Error('连接检测结果已过期，请重新选择助手。');
        }
        if(!automatic){
          const checked=data.providers.find(p=>p.id===entry.id);
          firstUse.update(checked);
          if(data.current!==entry.id)throw Error('连接状态已变化，请核对后重新连接。');
        }
        if(!automatic&&data.selection!==previous)expected=data.selection;
        if(!automatic)firstUse.resume();
        if(!automatic&&settings&&!$('#view-secretary').hidden)navigate('secretary-chat');
        if(automatic&&data.selection===previous)return;
        await refreshSecretary(true);
        if(!automatic&&!review)selected=data.selection;
        return;
      }catch(error){
        showError(errorBox,error);
        if(error.status===409)action(refreshSecretary);
        return;
      }finally{
        switching=false;updateComposer();
        if(selected)workflowExamples.connected(selected);
      }
    }
  }
  async function modelSaved(data){
    switching=true;
    if(conversation.selection!==data.selection)expected=data.selection;
    firstUse.resume();
    try{
      if(!$('#view-secretary').hidden)navigate('secretary-chat');
      await refreshSecretary(true);
      if(conversation.selection!==data.selection)toast('已保存模型连接，请核对右上角当前助手。',true);
    }finally{
      switching=false;
      if(expected===data.selection)expected='';
      updateComposer();
      workflowExamples.connected(data.selection);
    }
  }
  function takeDraft(){
    return {text:ownerText.value,draftTurn,questionDraft,questionAtEdit,externalDraft,spoken:window.ownerSpeech?.draft()};
  }
  function restoreDraft(d){
    ownerText.value=d?.text||'';draftTurn=d?.draftTurn||null;
    questionDraft=d?.questionDraft||null;questionAtEdit=d?.questionAtEdit||null;
    externalDraft=!!d?.externalDraft;
    window.ownerSpeech?.resume(d?.spoken);
  }
  // 普通输入和待核对标识分开保管。恢复的标识只能查询，不能构造重试请求。
  const receiptKey=roleSession.key+'.receipts.'+roleSession.tabId+'.'+roleSession.roleId;
  function waitingForReceipts(){
    if(loaded)return false;
    try{return !!sessionStorage.getItem(receiptKey)}catch{return false}
  }
  function saveReceipts(){
    if(!loaded)return;
    const refs=[];
    for(const {id} of entries()){
      const pending=id===conversation.provider?pendingOwner:stored.get(id)?.pendingOwner;
      for(const item of [pending,pending?.prior,workflowExamples.savedReceipt(id)]){
        if(item?.payload?.requestKey)refs.push([id,item.mode,item.payload.requestKey]);
      }
    }
    if(refs.length)sessionStorage.setItem(receiptKey,JSON.stringify(refs));
    else sessionStorage.removeItem(receiptKey);
  }
  function takeReceipts(next){
    try{
      const refs=JSON.parse(sessionStorage.getItem(receiptKey)||'[]');
      sessionStorage.removeItem(receiptKey);
      if(!Array.isArray(refs))return;
      for(const row of refs){
        if(!Array.isArray(row))continue;
        const [id,mode,requestKey]=row;
        if(!next.providers.some(p=>p.id===id)||!['queue','priority','steer'].includes(mode)||
           typeof requestKey!=='string'||!/^[a-zA-Z0-9_-]{8,80}$/.test(requestKey))continue;
        const draft=stored.get(id)||{};
        const item={mode,payload:{requestKey},restored:true};
        // 同一助手可能还有一份由用户暂存的示例重试。
        if(draft.pendingOwner)draft.pendingOwner.prior=item;
        else draft.pendingOwner=item;
        stored.set(id,draft);
      }
    }catch{} // 浏览器禁用临时存储时仍允许当页核对。
  }
  function receipt(){
    if(pendingOwner)return {id:conversation.provider,item:pendingOwner};
    for(const [id,d] of stored)if(d.pendingOwner)return {id,item:d.pendingOwner};
    return null;
  }
  function finishReceipt({id,item},accepted){
    const here=id===conversation.provider,d=here?takeDraft():stored.get(id);
    if((here?pendingOwner:d?.pendingOwner)!==item)return;
    const clear=accepted&&!item.edited&&item.text&&d.text?.trim()===item.text&&
      (!d.questionAtEdit||d.questionAtEdit===item.question);
    if(here){
      pendingOwner=item.prior||null;
      if(clear)restoreDraft();
    }else if(clear||!d.text){
      if(item.prior)stored.set(id,{pendingOwner:item.prior});
      else stored.delete(id);
    }else d.pendingOwner=item.prior||null;
    if(clear)workflowExamples.accepted(id);
  }
  // 切换秘书时仅保留各助手的普通输入。问题、审批、示例和待核对正文不写进浏览器存储。
  function roleDrafts({refresh=false}={}){
    if(window.ownerSpeech?.busy())window.ownerSpeech.cancel();
    if(!loaded&&ownerText.value)throw Error('正在加载会话，草稿已保留，请稍后再切换。');
    const drafts=new Map(stored);
    if(loaded)drafts.set(conversation.provider,{...takeDraft(),pendingOwner});
    const sensitive=d=>d.pendingOwner||d.questionDraft||d.text&&d.questionAtEdit;
    if(!refresh&&(waitingForReceipts()||workflowExamples.hasDraft()||[...drafts.values()].some(sensitive)||
      [...questionAnswers.values()].some(d=>d.main.size||d.tasks.size)||
      [...document.querySelectorAll('.secretary-request textarea')].some(input=>input.value)))
      throw Error('有待核对的发送结果、问题回答或示例草稿，请先处理后再切换秘书。');
    // 首次状态还未返回时，本页无法判断原来有哪些助手草稿。
    if(!loaded)return null;
    // 刷新不能像主动切换一样拦截。每位助手独立筛选，保留其他助手的普通草稿。
    return [...drafts].filter(([id,d])=>d.text&&!sensitive(d)&&!workflowExamples.bound(id))
      .map(([id,d])=>[id,{text:d.text,draftTurn:d.draftTurn,externalDraft:d.externalDraft,
        ...(d.spoken?{spoken:d.spoken}:{})}]);
  }
  function adopt(next,runs=[]){
    if(!next)return;
    const changed=conversation.selection!==next.selection;
    if(!loaded){
      for(const [id,d] of team.takeDrafts())stored.set(id,d);
      takeReceipts(next);
      const own=stored.get(next.provider);
      if(own){
        if(!ownerText.value)restoreDraft(own);
        pendingOwner=own.pendingOwner||null;
        stored.delete(next.provider);
      }
    }
    if(loaded&&changed){
      const different=conversation.provider!==next.provider;
      if(different){
        // 普通草稿留在输入框。与审批、旧轮次或丢失回执绑定的草稿仅在原助手恢复。
        const own=stored.get(next.provider);
        // 上一条待核对时，保留手写回答的问题标识，切回不能误认成上一题的同文重试。
        const bound=team.multiple()||questionDraft||pendingSubmission(ownerText.value.trim())||
          pendingOwner&&questionAtEdit&&ownerText.value.trim()||
          window.ownerSpeech?.draft()!=null||workflowExamples.bound(conversation.provider);
        // 已改写的普通草稿可以随用户切换。旧回执单独保存，不用空白覆盖新稿。
        const resume=own?.text||workflowExamples.bound(next.provider);
        const keep=bound||resume&&ownerText.value;
        if(keep||pendingOwner){
          stored.set(conversation.provider,{pendingOwner,...(keep?takeDraft():{})});
        }
        if(bound||resume)restoreDraft(own);
        else{
          questionDraft=null;questionAtEdit=null;
          externalDraft=!!ownerText.value&&expected!==next.selection;
        }
        pendingOwner=own?.pendingOwner||null;
        if(pendingOwner)pendingOwner.payload.selection=next.selection;
        stored.delete(next.provider);
      }else if(pendingOwner)pendingOwner.payload.selection=next.selection;
      setupReview=null;setupCard.remove();delete setupCard.dataset.signature;
      stashQuestionAnswers();
      secretaryThreadId=null;ownerTurn=null;ownerBacklog=0;
      showError('#owner-error',externalDraft?Error('当前助手已变化，请核对草稿接收方。'):null);
      $('#chat-scope').hidden=true;$('#chat-capabilities').setAttribute('aria-expanded','false');
      ownerText.style.height='auto';
    }
    if(changed||expected===next.selection)expected='';
    if(loaded&&conversation.primaryThreadId&&conversation.primaryThreadId!==next.primaryThreadId){
      secretaryMessages.clear();secretaryHistoryLoaded=false;secretaryHasOlder=false;
      $('#secretary-jobs').replaceChildren();secretaryScrollToLatest=true;
    }
    conversation=next;loaded=true;
    if(changed)document.dispatchEvent(new Event('assistant-changed'));
    if(changed||!picked)picked=next.provider;
    $('#chat-info .runtime-status')?.toggleAttribute('hidden',next.textOnly);
    savedRuns=runs;paintRuns();
  }
  let refreshing=false;
  async function refreshSettings(){
    // 配置页只核对连接状态和用量。回到会话时再按原游标增量读历史和审批。
    const snapshot=conversation,before=config;
    const skip=()=>$('#view-secretary').hidden||secretaryLoading||switching||preparing||sendingOwner||checkingReceipt||setupBusy;
    if(refreshing||skip())return;
    refreshing=true;
    try{
      const {current:provider,...state}=await ws('connections',{action:'list'});
      if(skip()||snapshot!==conversation||before!==config)return;
      const selected=state.providers.find(p=>p.id===provider);
      if(!selected)return;
      const {name,textOnly,nativeThreads}=selected;
      adopt({...conversation,...state,provider,name,textOnly,nativeThreads},savedRuns);
      paint();
    }finally{refreshing=false}
  }
  function paintRuns(){
    const box=$('#owner-runs');
    const key=run=>JSON.stringify([run.jobId,run.turnId]);
    for(const k of stopping)if(!savedRuns.some(run=>key(run)===k))stopping.delete(k);
    box.hidden=!savedRuns.length;
    const signature=JSON.stringify([savedRuns,conversation.provider,[...stopping]]);
    if(box.dataset.render===signature)return;
    box.dataset.render=signature;
    box.replaceChildren();
    for(const run of savedRuns){
      const row=document.createElement('div'),title=document.createElement('strong');
      const state=document.createElement('span'),button=document.createElement('button');
      const background=run.provider!==conversation.provider;
      const provider=entries().find(p=>p.id===run.provider);
      const label=(provider?.modelApi?modelApi.label(provider):run.name)+' · '+(run.preview||eventType(run.type)?.name||'当前任务');
      title.textContent=title.title=label;
      state.textContent=stopping.has(key(run))?'中断中…':background?'后台处理中':'处理中';
      button.type='button';button.className='interrupt-turn';
      button.textContent='中断本轮';button.dataset.interrupt=run.provider;
      button.setAttribute('aria-label','中断本轮，'+label);
      button.disabled=!run.turnId||stopping.has(key(run));
      button.onclick=async()=>{
        if(button.disabled)return;
        stopping.add(key(run));paintRuns();
        try{
          const result=await ws('stop',{provider:run.provider,id:run.jobId,turnId:run.turnId});
          if(result.status!=='interrupting')throw Error('尚未确认中断，请刷新核对。');
        }catch(error){
          stopping.delete(key(run));paintRuns();showError('#owner-error',error);
        }
        action(refreshSecretary);
      };
      row.append(title,state,button);box.append(row);
    }
  }
  $('#review-primary').onclick=()=>choose(entries().find(p=>p.id===$('#review-primary').dataset.provider),false,true);
  flag.onclick=()=>openMenu(menu.hidden);
  document.addEventListener('click',e=>{if(!picker.contains(e.target))openMenu(false)});
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape'&&!menu.hidden){openMenu(false);flag.focus()}
  });
  picker.addEventListener('focusout',e=>{if(e.relatedTarget&&!picker.contains(e.relatedTarget))openMenu(false)});
  $('#assistant-refresh').onclick=()=>firstUse.refresh();
  for(const area of [$('#assistant-start'),$('#assistant-list'),choices])area.onclick=e=>{
    const button=e.target.closest('button[data-assistant]');
    if(!button||button.disabled)return;
    const key=button.dataset.assistant;
    if(area===choices){picked=key;paint();return}
    choose(entries().find(p=>p.id===key));
  };
  $('#chat-capabilities').onclick=()=>{
    const scope=$('#chat-scope');scope.hidden=!scope.hidden;
    $('#chat-capabilities').setAttribute('aria-expanded',String(!scope.hidden));
  };
  $('#chat-settings').onclick=()=>{openMenu(false);$('[data-view="secretary"]').click()};
  $('#return-chat').onclick=returnToChat;
  check.onclick=()=>firstUse.refresh();
  select.onclick=()=>choose(entries().find(p=>p.id===picked));
  function verifyDraft(){
    if(externalDraft&&!confirm('当前助手已变化。确认将这份草稿发送给 '+providerLabel(conversation.provider)+' 吗？'))return false;
    externalDraft=false;return true;
  }
  ownerText.addEventListener('input',()=>{if(!ownerText.value)externalDraft=false});
  function hasDraft(){
    return !!pendingOwner||waitingForReceipts()||sendingOwner||checkingReceipt||!!window.ownerSpeech?.busy()||!!ownerText.value.trim()||
      [...stored.values()].some(d=>d.text?.trim()||d.pendingOwner)||
      [...questionAnswers.values()].some(d=>d.main.size||d.tasks.size)||
      [...document.querySelectorAll('.secretary-request textarea')].some(input=>input.value.trim());
  }
  return {adopt,paint,paintProcessor,refreshSettings,modelSaved,picked:pickedEntry,title,processorEdited:()=>processorEdited,choose,current,entries,openMenu,verifyDraft,takeDraft,restoreDraft,roleDrafts,
    receipt,finishReceipt,saveReceipts,guardUnload:()=>!team.changing()&&(hasDraft()||workflowExamples.hasDraft()),
    hasDraft:()=>hasDraft()||switching||!!preparing||!!expected,
    review:id=>choose(entries().find(p=>p.id===id),false,true),
    busy:()=>switching||!!preparing||!!expected,running:()=>savedRuns.some(r=>r.provider===conversation.provider),
    load:()=>{picked=conversation.provider;paint()}};
})();
