'use strict';
// 从公开模板只读加载一次。示例历史与会话中的方案、连接、助手和收件箱无关。
const workflowExamples=(()=>{
  const dialog=$('#example-dialog'),tabs=$('#example-tabs'),content=$('#example-content');
  const panel=$('#example-intent'),swap=$('#intent-switch'),dismiss=$('#intent-dismiss');
  let items=[],example,path=[],openedFor;
  const pairs=new Map();
  let waiting=null; // 未选择助手，仅含公开模板，不存放本人文字。
  const pair=()=>pairs.get(conversation.provider);
  const active=()=>!!pair()?.active;
  // 一次性转入的草稿无法从公开模板重新取得，也不应另存到浏览器。
  window.addEventListener('beforeunload',event=>{
    if([...pairs.values()].some(d=>d.imported)){event.preventDefault();event.returnValue=''}
  });
  const step=()=>path[path.length-1];
  const intent=()=>path.slice().reverse().find(s=>s.intent)?.intent||example.intent;

  // 弹窗收起或草稿切换后，连续点按同一位置可能落在下层的发送、授权或安装按钮上。
  // 两次点击的目标不同，浏览器不一定把它们识别为双击。只拦截紧接着的原地点按。
  let lastPress=null;
  document.addEventListener('click',event=>{
    const prior=lastPress;
    lastPress=null;
    if(!event.detail&&!event.pointerType)return;
    const {timeStamp:time,clientX:x,clientY:y}=event;
    const target=event.target.closest('button');
    // 口述面板内部控制下一步按钮的启用时机。面板收起仍要防止误按下面的发送按钮。
    const speech=prior?.target?.dataset.speech&&target?.dataset.speech;
    if(!speech&&prior&&prior.target!==target&&time-prior.time<650&&Math.hypot(x-prior.x,y-prior.y)<16){
      event.preventDefault();event.stopImmediatePropagation();
      lastPress={time,x,y,target:prior.target};
      return;
    }
    if(event.target.closest('#example-use,#example-exit,#intent-switch,#intent-dismiss,#owner-receipt,#owner-forget,[data-device-op=take]')||
       event.target.closest('[data-speech=cancel],[data-speech=undo],[data-speech=stop]')||
       active()&&event.target.closest('#owner-send,#owner-priority'))lastPress={time,x,y,target};
  },true);
  function draw(){
    const current=step(),history=path.slice(0,-1);
    const saved=current.showLast&&history.slice().reverse().find(s=>s.keep);
    const result=saved||current;
    for(const button of tabs.children)button.setAttribute('aria-pressed',String(button.dataset.example===example.id));
    const actions=current.actions.map(a=>`<button type="button" data-next="${esc(a.to)}"
      class="${a.primary||current.actions.length===1?'suggested':''}">${esc(a.label)}</button>`).join('');
    content.innerHTML=`
      <div class="example-origin">
        <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M4 16a9 8.5 0 1 1 4 3l-5 2Z"/><path d="M8 11h1m2 0h1m2 0h1"/></svg>
        <div><small>${esc(current.source)}</small><p>${esc(current.event)}</p></div>
      </div>
      <section class="example-letter" aria-live="polite">
        <header><span>${current.surface?esc(current.surface):'<svg aria-hidden="true" width="17" height="17" viewBox="0 0 20 20" stroke="currentColor" fill="none" stroke-width="1.5"><rect x="2" y="4" width="16" height="12" rx="2"/><path d="m3 5 7 6 7-6"/></svg>示例站内信'} · ${esc(current.subject)}</span>
          <strong class="${actions?'pending':''}">${esc(current.status)}</strong></header>
        <div>
          ${saved&&actions?`<p class="example-revision">${esc(current.body)}</p>`:''}
          <h2 tabindex="-1">${esc(result.title)}</h2>
          <p class="example-body">${esc(result.body)}</p>
          <small>${esc(result.evidence)}</small>
          ${actions?`<div class="example-branches">${actions}</div>`:`<p class="example-finish">✓　${esc(current.note)}</p>`}
        </div>
      </section>
      ${actions?`<p class="example-note">${esc(current.note)}</p>`:''}
      ${history.length?`<div class="example-history"><details><summary>查看此前记录（${history.length}）</summary>
        <ol>${history.map(s=>`<li><strong>${esc(s.title)}</strong><p>${esc(s.body)}</p></li>`).join('')}</ol>
        </details><button type="button" class="quiet" id="example-back">← 上一步</button>
        <button type="button" class="quiet" id="example-reset">↺ 从头体验</button></div>`:''}`;
    content.querySelector('h2').focus({preventScroll:true});
    dialog.scrollTop=0;
    sync();
  }
  function select(item){
    if(!item)return;
    example=item;path=[item.demo[0]];
    draw();
  }
  function open(item){
    if(!items.length||dialog.open)return;
    if(!$('#assistant-menu').hidden)$('#first-flag').focus({preventScroll:true});
    connections.openMenu(false);
    openedFor=conversation.selection;
    dialog.showModal();
    if(!example||item&&example!==item)select(item||items[0]);
    else draw();
  }
  tabs.onclick=e=>{
    const button=e.target.closest('button[data-example]');
    if(button&&example.id!==button.dataset.example)select(items.find(t=>t.id===button.dataset.example));
  };
  content.onclick=e=>{
    const button=e.target.closest('button');
    if(!button||!content.contains(button))return;
    if(button.id==='example-reset')return select(example);
    if(button.id==='example-back'&&path.length>1)path.pop();
    else{
      const next=workflowTarget(example,step(),button.dataset.next);
      if(!next)return;
      path.push(next);
    }
    draw();
  };
  $('#example-exit').onclick=()=>dialog.close();
  $('#try-examples').onclick=$('#scope-examples').onclick=$('#more-examples').onclick=()=>open();
  $('#intent-return').onclick=()=>open(pair()?.example||waiting?.example);

  function intro(show,needChoice){
    const choosing=!!waiting&&needChoice;
    const visible=!!items.length&&!!show&&!waiting&&!pair();
    $('#example-intro').hidden=!visible;
    $('#start-caption').classList.toggle('example-divider',visible&&needChoice);
    return {visible,choosing};
  }
  function pendingDecision(){
    return waitingApproval||questionDraft||['ready','recheck'].includes(setupReview?.state)||
      !$('#primary-waiting').hidden||$('#agent-confirmations [data-status="waiting"]');
  }
  function busy(){
    if(!secretaryHistoryLoaded||connections.busy()||firstUse.busy()||modelApi.active()||
       sendingOwner||checkingReceipt||setupBusy||['pending','running'].includes(secretaryRebuildState))
      return '请等当前操作完成后再填入需求。';
    if(pendingOwner)return '请先核对上一条消息的发送结果。';
    if(pendingDecision())
      return '请先处理待答或待确认的事项，再使用新需求。';
    if(ownerTurn||ownerBacklog||connections.running())return '当前任务仍在处理，完成后再填入需求。';
    return '';
  }
  function reason(){
    if(openedFor!==conversation.selection)return '助手已变化，请退出示例核对后再试。';
    if(pair()?.saved)return '请先恢复或丢弃保留的原草稿，再填入新需求。';
    const draft=pair();
    if(draft&&(draft.example!==example||draft.intent!==intent()))return '本助手已有另一份需求，请先发送或取消它。';
    return busy();
  }
  // 填入后若轮询带来了待答或待批事项，不让新需求成为回答。保留原消息的核对与重试。
  const receipt=()=>active()&&pendingOwner?.mode==='queue'?pendingOwner:null;
  const blocked=()=>active()&&!pendingSubmission(ownerText.value.trim())&&
    !!(receipt()||conversation.textOnly||pendingDecision());
  const usable=()=>firstUse.ready(connections.current())&&!conversation.textOnly&&!firstUse.limited();
  function sync(){
    if(dialog.open){
      const message=reason();
      $('#example-reason').hidden=!message;
      $('#example-reason').textContent=message;
      $('#example-use').disabled=!!message;
    }
    const d=pair(),item=d?.example||d?.imported||waiting?.example;
    panel.hidden=!item;
    if(!item)return;
    const editing=active(),ready=usable();
    const blocked=busy();
    $('#intent-return').hidden=!!d?.saved||!!d?.imported;
    const uncertain=receipt()?.unrecorded||d?.pending;
    dismiss.disabled=!!d&&!!(pendingOwner&&!receipt()?.unrecorded||sendingOwner||checkingReceipt||connections.busy());
    dismiss.textContent=d?.saved?'丢弃原草稿':uncertain?'放弃重试':'取消新需求';
    if(d?.saved){
      $('#intent-title').textContent='原草稿已保留';
      $('#intent-text').hidden=false;
      $('#intent-text').textContent=d.other.text;
      $('#intent-hint').textContent=blocked||(ownerText.value?'输入框清空后可恢复原草稿。':'');
      swap.textContent='恢复原草稿';
      swap.hidden=false;swap.disabled=!!blocked||!!ownerText.value;
      return;
    }
    const title=editing?(d.imported?item.name:item.name+' · 新需求草稿'):
      ownerText.value?'新需求 · 原草稿保留在下方':'准备发送的需求';
    $('#intent-title').textContent=title;
    $('#intent-text').hidden=editing;
    $('#intent-text').textContent=editing?'':d?.other.text??waiting?.intent;
    $('#intent-hint').textContent=uncertain?
      (editing?'未查到入队记录。重试前请先核对会话。':'新需求的发送结果待核对，切回后可再查。'):
      blocked||(!ready?
      (conversation.textOnly?'当前助手仅支持文字。':firstUse.limited()?'当前助手额度受限。':'')+'请选择支持工具的助手。':
      editing?(d.imported?'请核对接收方和内容，点击发送后才会提交。':'发送后，秘书会先核对已有配置。'):'');
    swap.hidden=editing?!d.other.text&&!uncertain:!d?.pending&&!ready&&!$('#assistant-start').hidden;
    swap.disabled=editing?dismiss.disabled:!!blocked;
    swap.textContent=editing?(d.other.text?'返回原草稿':'暂存新需求'):
      d?.pending?'切回新需求':!ready?'选择助手':ownerText.value?'切到新需求':'填入需求';
  }
  function focus(){
    growComposer();
    if(active())ownerText.focus();
    else panel.scrollIntoView({block:'nearest'});
  }
  // 只有本人点选新需求或主动完成连接时才填入。后台检测、轮询和其他窗口的连接变化不能代填。
  function fill(replace=false){
    if(!waiting||pair()||busy()||!usable())return false;
    const offer={text:waiting.intent};
    const use=replace||!ownerText.value;
    pairs.set(conversation.provider,{...waiting,active:use,other:use?connections.takeDraft():offer});
    if(use)connections.restoreDraft(offer);
    waiting=null;
    return true;
  }
  function connected(selection){
    if(!waiting||selection!==conversation.selection||$('#view-secretary-chat').hidden||$('#timeline').hidden)return;
    if(fill())focus();
  }
  $('#example-use').onclick=()=>{
    if(!dialog.open||reason())return sync();
    dialog.close();
    // 只取当前路径上最近声明的公开需求。示例正文、选项文字和演示记录不拼进草稿。
    if(!pair())waiting={example,intent:intent()};
    $('#chat-scope').hidden=true;
    $('#chat-capabilities').setAttribute('aria-expanded','false');
    firstUse.resume();
    fill();focus();
  };
  swap.onclick=event=>{
    const d=pair();
    if(swap.disabled||!active()&&busy())return sync();
    if(d?.saved){
      if(ownerText.value)return sync();
      connections.restoreDraft(d.other);
      pairs.delete(conversation.provider);
    }else if(!active()&&!d?.pending&&!usable()){
      event.stopPropagation();
      connections.openMenu(true);$('#first-flag').focus();return;
    }else if(d){
      const original=connections.takeDraft();
      // 查无记录时允许取回原稿，原标识只随这份新需求暂存，不能用于别的消息。
      if(d.active&&receipt()?.unrecorded){
        d.pending=pendingOwner;pendingOwner=null;
      }else if(d.pending){
        pendingOwner=d.pending;delete d.pending;
        if('selection' in pendingOwner.payload)pendingOwner.payload.selection=conversation.selection;
      }
      showError('#owner-error',null);
      connections.restoreDraft(d.other);
      d.other=original;d.active=!d.active;
    }else if(!fill(true))return;
    growComposer();ownerText.focus();
  };
  dismiss.onclick=()=>{
    if(dismiss.disabled)return;
    const d=pair();
    if(d){
      const text=d.active?ownerText.value:d.other.text;
      if(receipt()?.unrecorded||d.pending){
        if(!confirm('放弃重试并丢弃这份新需求及其修改？这不会撤回已发出的请求，请核对会话，避免重复提交。'))return;
        if(d.active)pendingOwner=null;
        showError('#owner-error',null);
      }else if(d.saved){
        if(!confirm('丢弃这份保留的原草稿？'))return;
      }else if(d.imported){
        if(!confirm('这份转入的草稿尚未发送。丢弃后无法恢复，继续吗？'))return;
      }else if(text&&text!==d.intent&&!confirm('取消后会丢弃你对新需求的修改。继续吗？'))return;
      if(d.active)connections.restoreDraft(d.other);
      pairs.delete(conversation.provider);
    }else waiting=null;
    growComposer();
  };
  function accepted(id=conversation.provider){
    const d=pairs.get(id);
    if(!d?.active)return;
    // 已经发送或确认入队。不把另一条消息放回可直接发送的输入框，避免连点发送旧稿。
    if(d.other.text){d.saved=true;d.active=false}
    else pairs.delete(id);
  }
  // 其他入口转来的文字同样暂存原稿、绑定助手，复用待答保护和原请求回执。
  function importedDraft(name,text){
    if(waiting||pair())throw Error('请先处理当前保留的草稿。');
    const reason=busy();
    if(reason)throw Error(reason);
    if(!usable())throw Error('请先在目标会话连接可用的助手。');
    if(text===undefined)return true;
    pairs.set(conversation.provider,{imported:{name},intent:text,active:true,other:connections.takeDraft()});
    connections.restoreDraft({text});
    growComposer();
    return true;
  }
  window.addEventListener('DOMContentLoaded',async()=>{
    let data;
    try{data=await api('workflow-examples')}catch{return}
    if(!Array.isArray(data)||!data.length)return;
    items=data;
    tabs.innerHTML=items.map(t=>`<button type="button" data-example="${esc(t.id)}">${esc(t.name)}</button>`).join('');
    $('#example-lead').textContent='免登录，'+items[0].lead;
    $('#scope-examples').hidden=$('#more-examples').hidden=false;
    if(secretaryHistoryLoaded)updateComposer();
  });
  return {intro,sync,connected,active,blocked,receipt,accepted,importedDraft,bound:id=>pairs.has(id),
    savedReceipt:id=>pairs.get(id)?.pending,hasDraft:()=>!!waiting||pairs.size>0};
})();
