'use strict';
// 电脑转写在本页核对。不改本人消息的接收者、队列、审批或订阅。
(()=>{
  const form=$('#owner-form'),trigger=$('#owner-mic');
  const available=()=>!status.paused&&!document.body.classList.contains('paused')&&
    secretaryHistoryLoaded&&!sendingOwner&&!checkingReceipt&&!pendingOwner&&!setupBusy&&
    !questionDraft&&!connections.busy()&&!firstUse.busy()&&!['pending','running'].includes(secretaryRebuildState);
  const target=()=>JSON.stringify([roleSession.roleId,conversation.provider,conversation.selection,
    secretaryThreadId,setupReview?.id,waitingApproval,workflowExamples.active()]);
  const input=window.ownerSpeech=window.createDictation({
    host:$('#owner-voice-panel'),trigger,textarea:ownerText,target,
    canStart:()=>available()&&!ownerText.closest('[hidden]')&&!document.querySelector('dialog[open]'),
    cloud:data=>api('transcribe',data),
    beginCapture:onLost=>window.beginVoiceCapture(onLost),
    onBusy:()=>{if(secretaryHistoryLoaded)updateComposer()}
  });
  document.addEventListener('assistant-changed',()=>input.sync());
  const leave=new MutationObserver(()=>{if(input.busy())input.sync()});
  leave.observe(document.body,{attributes:true,attributeFilter:['class']});
  for(const node of [form,$('#timeline'),$('#view-secretary-chat'),...document.querySelectorAll('dialog')])
    leave.observe(node,{attributes:true,attributeFilter:['hidden','open']});

  // 手机草稿由本人在原秘书和助手处打开。领取前后均检查，不能把新需求当作待答或审批。
  function take({roleId,provider,selection,text},apply){
    if(roleId!==roleSession.roleId||provider!==conversation.provider||selection!==conversation.selection)
      throw Error('秘书或会话助手已变化，请切回原会话核对。');
    if(input.busy()||!available()||ownerText.readOnly||!team.current()||team.current().paused)
      throw Error('请先核对原会话、口述和待处理事项，再接收这份草稿。');
    if((apply||text!==undefined)&&(typeof text!=='string'||!text.trim()||
        text.includes('\0')||text.length>ownerText.maxLength))
      throw Error('草稿内容为空或长度不符。');
    const name='手机草稿 · '+team.name()+' · '+providerLabel(provider);
    return workflowExamples.importedDraft(name,apply?text:undefined);
  }
  window.canOpenPhoneDraft=data=>take(data,false);
  window.openPhoneDraft=data=>take(data,true);
})();
