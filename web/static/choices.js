'use strict';
// 本人对话和原生提问复用纯文本选择器。选项只填入可编辑文本，不触发提交。
function choiceList(question,items,multiple,input,onPick=()=>{},initial=[]){
  const group=document.createElement('div');
  group.className='answer-choices';
  group.setAttribute('role','group');
  group.setAttribute('aria-label',question);
  let selected=initial;
  const value=ids=>ids.map(i=>items[i].label).join('、');
  const sync=()=>{
    if(input.value!==value(selected))selected=[];
    [...group.children].forEach((b,i)=>b.setAttribute('aria-pressed',String(selected.includes(i))));
  };
  items.forEach((item,i)=>{
    const button=document.createElement('button');
    button.type='button';
    button.textContent=item.label;
    if(item.description){
      const detail=document.createElement('small');
      detail.textContent=item.description;
      button.append(detail);
    }
    button.onclick=()=>{
      if(input.disabled||input.readOnly)return;
      if(input.value.trim()&&input.value!==value(selected)){
        toast('已保留你的回答。清空输入框后可以重新选择。',true);
        return;
      }
      const ids=selected.includes(i)?selected.filter(k=>k!==i):multiple?[...selected,i]:[i];
      if(onPick(ids)===false)return;
      selected=ids;
      input.value=value(ids);
      input.dispatchEvent(new Event('input',{bubbles:true}));
      sync();
      if(!multiple)input.focus({preventScroll:true});
    };
    group.append(button);
  });
  group.sync=sync;
  sync();
  return group;
}

// 点选才给服务端带 answerTo。手写仍是普通消息，本页记录编辑时看到的问题以便断线重试。
let questionDraft=null,questionAtEdit=null;
function showQuestion(r){
  const box=setupCard.querySelector('.question-options');
  if(!box)return;
  box.dataset.questionId=r.id;
  const picked=questionDraft?.id===r.id?questionDraft.picked:[];
  const list=choiceList(r.question,r.options.map(label=>({label})),r.multiple,ownerText,ids=>{
    if(setupReview?.id!==r.id||setupReview.state!=='ready'||setupBusy||sendingOwner||checkingReceipt)return false;
    if(workflowExamples.active()){
      toast('请先返回原草稿或取消新需求，再回答当前问题。',true);
      return false;
    }
    questionDraft=ids.length?{id:r.id,picked:ids}:null;
    draftTurn=null;
  },picked);
  box.append(list);
}
function syncQuestionDraft(){
  // 状态和历史分两次返回。取实际显示的问题，只有输入时才更新，避免轮询把旧稿移到下一题。
  const visible=setupCard.isConnected&&setupCard.querySelector('.question-options')?.dataset.questionId;
  if(!ownerText.value.trim()||(visible&&questionDraft?.id!==visible))questionDraft=null;
  questionAtEdit=workflowExamples.active()?null:visible||null;
  setupCard.querySelector('.question-options .answer-choices')?.sync();
}

function userQuestionForm(request,send){
  const form=document.createElement('form');
  const answers=[];
  for(const q of request.params.questions||[]){
    const text=q.question||q.header||q.id;
    const field=document.createElement('fieldset'),legend=document.createElement('legend');
    field.className='request-question';
    legend.textContent=text;
    field.append(legend);
    const input=document.createElement('textarea');
    input.required=true;input.rows=2;
    input.setAttribute('aria-label',text);
    input.placeholder='输入回答';
    if(q.isSecret){
      input.dataset.secret='true';input.autocomplete='off';
      input.placeholder='请勿提交凭据，可说明需要在本机授权。';
    }else if(Array.isArray(q.options)&&q.options.length){
      const list=choiceList(text,q.options,false,input);
      input.addEventListener('input',list.sync);
      input.placeholder='选择一项，或输入自己的回答';
      field.append(list);
    }
    field.append(input);
    form.append(field);
    answers.push([q.id,input]);
  }
  const button=document.createElement('button');
  button.type='submit';
  button.textContent='提交回答';
  form.append(button);
  form.onsubmit=e=>{
    e.preventDefault();
    if(button.disabled||form.closest('[hidden]'))return;
    action(async()=>{
      button.disabled=true;
      try{await send(Object.fromEntries(answers.map(([key,input])=>[key,input.value])))}
      finally{button.disabled=false}
    });
  };
  return form;
}
