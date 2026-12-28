'use strict';
// 引导只渲染当前卡片声明的问题和能力。目录、匹配、规则和权限由服务核验。
const replaceSetupConnection=(()=>{
let draft=null;
const node=id=>setupCard.querySelector('#guide-'+id);
const option=(key,label,value)=>`<option value="${esc(key)}"${key===value?' selected':''}>${esc(label)}</option>`;
const button=(action,label,primary=false,disabled=false)=>`<button type="button" data-op="guideStep" data-key="${esc(action)}" class="${primary?'primary':'quiet'}"${disabled?' disabled':''}>${esc(label)}</button>`;
const splitWords=value=>[...new Set(value.split(/[，,、\n]/).map(w=>w.trim()).filter(Boolean))];
const current=d=>d&&d===draft&&setupReview?.id===d.id&&setupReview.state==='ready';
const request=(r,action,params={})=>ws('setupConnection',{threadId:secretaryThreadId,assistantSelection:conversation.selection,id:r.id,action,...params});
const fields=d=>d.form.sections.flatMap(part=>part.fields);
const visible=(d,f)=>Object.entries(f.when||{}).every(([key,list])=>list.includes(d.values[key]));
const parts=d=>d.form.sections.map(p=>({...p,fields:p.fields.filter(f=>!d.folded.has(f.name))}))
  .filter(p=>p.fields.some(f=>visible(d,f)));
const directory=(d,f)=>d.form.directories[f.directory];
const directoryField=(d,role)=>fields(d).find(f=>f.directory===role);
function draw(focus=false){
  if(!setupReview)return;
  delete setupCard.dataset.signature;
  renderSetupReview();
  if(focus)requestAnimationFrame(()=>{
    if(!setupCard.isConnected||!setupCard.offsetHeight)return;
    const top=$('#activity-bar').getBoundingClientRect().bottom+12;
    const rect=setupCard.getBoundingClientRect();
    if(rect.top<top||rect.bottom>innerHeight-8)window.scrollBy(0,rect.top-Math.max(top,(top+innerHeight-rect.height)/2));
    setupCard.querySelector('h3')?.focus({preventScroll:true});
  });
}
function frame(steps,index,title,body,footer,error='',busy=false){
  const progress=steps.map((label,i)=>`<li${i===index?' aria-current="step"':i<index?' class="done"':''}>${esc(label)}</li>`).join('');
  return `<div class="guide"><ol class="guide-steps" aria-label="配置进度">${progress}</ol>
    <h3 tabindex="-1">${esc(title)}</h3>
    <fieldset${busy?' disabled':''}>${body}
    ${error?`<p class="guide-error" role="alert">${esc(error)}</p>`:''}
    <div class="setup-actions">${footer}</div></fieldset></div>`;
}
function fresh(r){
  // 字段名来自模板，不能把原型上的 valueOf 等当成用户选择或已加载目录。
  const values=Object.assign(Object.create(null),r.restore);
  const search=Object.create(null),defaults=Object.assign(Object.create(null),r.prefill);
  const d={id:r.id,session:r.access.session,form:r.form,values,search,defaults,index:0,agreed:r.access.stage!=='initial',
    epoch:0,lists:Object.create(null),busy:false,loading:'',error:'',restore:!!r.restore,folded:new Set()};
  for(const f of fields(d)){
    if(f.directory){
      if(typeof defaults[f.name]==='string')search[f.name]=defaults[f.name];
    }else if(values[f.name]===undefined){
      const value=defaults[f.name]??f.default;
      if(value!==undefined&&visible(d,f))values[f.name]=value;
      // 只有明确预填且不依赖可变答案的字段可以收起。默认值、真实目录和修改模式仍需核对。
      if(!r.editing&&!r.restore&&defaults[f.name]!==undefined&&visible(d,f)
        &&Object.keys(f.when||{}).every(k=>d.folded.has(k)))d.folded.add(f.name);
    }
  }
  for(const part of d.form.sections){
    const shown=part.fields.filter(f=>visible(d,f));
    if(shown.some(f=>d.folded.has(f.name))&&shown.every(f=>d.folded.has(f.name)||f.optional)){
      for(const f of shown)if(f.optional&&Object.keys(f.when||{}).every(k=>d.folded.has(k)))d.folded.add(f.name);
    }
  }
  return d;
}
function auth(r,d,steps){
  const access=r.access,c=d.form.connection;
  const title={installing:'正在安装'+c.name+' CLI',checking:'正在检查登录状态',authorizing:'等待'+c.name+'授权'}[access.stage];
  if(title){
    const hint=access.stage==='authorizing'?'请在官方页面完成授权，完成后这里会自动继续。':
      access.stage==='installing'?'正在下载并校验官方安装包。':'正在核对本机已登录的账号。';
    return frame(steps,0,title,`<p role="status">${hint}</p>`,button('stop',access.stage==='authorizing'?'取消授权':'停止后续步骤'));
  }
  const label=access.installed?'连接'+c.name:'安装并授权'+c.name;
  const prompt=access.installed?'已有登录可直接使用，未登录时打开官方授权页。':'安装官方 CLI，已有登录可直接使用。';
  return frame(steps,0,c.title,`<p>${esc(prompt+c.scope)}</p>
    <label class="guide-consent"><input id="guide-agree" type="checkbox"${d.agreed?' checked':''}>
    <span>${esc(c.consent)}</span></label>`,
    cmd('放弃','setupCancel',r.id,'quiet')+cmd('手动接入','setupConnect',r.connector,'quiet')+
    (access.stage==='error'&&access.installed?button('login','重新授权',false,!d.agreed):'')+
    button('authorize',access.stage==='error'?'重试':label,true,!d.agreed),d.error||access.message,d.busy);
}
function matching(d,f){
  const text=d.search[f.name]?.trim().toLowerCase()||'';
  return (d.lists[f.name]?.items||[]).filter(v=>!text||v.label.toLowerCase().includes(text)||v.id.toLowerCase().includes(text));
}
function options(d,f){
  const rows=matching(d,f);
  const note=d.loading===f.name?'正在查询…':!d.lists[f.name]?'请先选择上级':rows.length?'请选择':'未找到可选项';
  return option('',note,d.values[f.name])+rows.map(v=>option(v.id,v.label,d.values[f.name])).join('');
}
function chips(d,f){
  const value=d.values[f.name],chosen=Array.isArray(value)?value:[];
  const items=d.lists[f.name].items;
  const remaining=matching(d,f).filter(v=>!chosen.includes(v.id));
  const hints=d.defaults[f.name]||[];
  // 仅将同名结果排到前面。含同名成员时仍由本人按真实标识选择。
  const suggested=new Set(remaining.filter(v=>hints.some(name=>v.label===name||v.label.startsWith(name+' · '))));
  const rest=[...suggested,...remaining.filter(v=>!suggested.has(v))];
  const chip=(key,label,on)=>`<button type="button" data-op="guideChoice" data-name="${f.name}" data-key="${esc(key)}" aria-pressed="${on}">${on?'✓ ':''}${esc(label)}</button>`;
  return chip('',f.allLabel,value==='all')+[...items.filter(v=>chosen.includes(v.id)),...rest.slice(0,20)]
    .map(v=>chip(v.id,v.label,chosen.includes(v.id))).join('')+
    (rest.length>20?'<span>请搜索其他选项</span>':!rest.length&&d.search[f.name]?'<span>没有更多匹配项</span>':'');
}
function renderDirectory(d,f){
  const key=f.name,list=d.lists[key],many=directory(d,f).multiple;
  const hint=d.defaults[key];
  const search=list&&(list.items.length>10||d.search[key]!==undefined)?`<label class="guide-search">搜索<input data-search="${key}" aria-label="搜索${esc(f.label)}" type="search" placeholder="按名称或 ID 搜索" value="${esc(d.search[key])}"></label>`:'';
  const warning=list&&!list.complete?`<p class="guide-warning">只取得部分目录。${many?esc('“'+f.allLabel+'”也包含未列出或以后新增的对象。'):'找不到时请核对账号或可见范围。'}</p>`:'';
  if(!many)return `<div><label>${esc(f.label)}<select id="guide-${key}" data-field="${key}"${!list?' disabled':''}>${options(d,f)}</select></label>${search}${warning}</div>`;
  if(!list)return d.loading===key?'<p role="status">正在核对可选范围…</p>':'';
  return `<div class="guide-full"><div class="guide-name">${esc(f.label)} · ${list.items.length} 项可见</div>
    ${Array.isArray(hint)?`<p>你提到「${esc(hint.join('、'))}」，请核对后选择。</p>`:''}
    ${search}<div class="guide-choices" id="guide-${key}">${chips(d,f)}</div>${warning}</div>`;
}
function renderField(d,f){
  if(f.directory)return renderDirectory(d,f);
  const value=d.values[f.name],attrs=`id="guide-${f.name}" data-field="${f.name}"`;
  if(f.options)return `<label>${esc(f.label)}<select ${attrs}>${f.default?'':option('','请选择',value)}${f.options.map(v=>option(v.id,v.label,value)).join('')}</select></label>`;
  const text=Array.isArray(value)?value.join('、'):value;
  return `<label class="guide-full">${esc(f.label)}<input type="text" ${attrs} value="${esc(text)}" placeholder="${esc(f.hint)}" maxlength="${f.match?1220:500}"></label>`;
}
function ready(d,part){
  return part.fields.every(f=>{
    if(!visible(d,f)||f.optional)return true;
    const value=d.values[f.name];
    if(f.directory&&!d.lists[f.name])return false;
    return Array.isArray(value)?!!value.length:!!value;
  });
}
function labels(d,part){
  const out=[];
  for(const f of fields(d)){
    const key=f.name,value=d.values[key];
    if(!value||!visible(d,f)||part.fields.includes(f))continue;
    if(f.directory){
      if(value==='all')out.push(f.allLabel);
      else out.push(...(d.lists[key]?.items||[]).filter(row=>Array.isArray(value)?value.includes(row.id):value===row.id).map(row=>row.label));
    }else if(f.options)out.push(f.options.find(x=>x.id===value)?.label);
    else out.push(f.label+' · '+(Array.isArray(value)?value.join('、'):value));
  }
  return out.filter(Boolean).join(' / ');
}
function questions(r,d,steps){
  const pages=parts(d),part=pages[d.index],last=d.index===pages.length-1;
  const context=labels(d,part);
  const body=`${context?`<div class="guide-summary"><span>${esc(context)}</span>${d.folded.size?button('expand','修改已填信息'):''}</div>`:''}
    <div class="guide-grid">${part.fields.filter(f=>visible(d,f)).map(f=>renderField(d,f)).join('')}</div>
    ${last?`<p>${esc(d.form.delivery)}</p>`:''}
    ${d.retry?button('retry','重新查询'):''}`;
  return frame(steps,d.index+1,part.question,body,
    (d.index?button('back','上一步'):button('login','授权其他账号')+button('stop','返回授权'))+
    button('next',d.busy?'正在核对范围…':!last?'下一步 →':r.sourceOnly?'使用此范围':'用示例试配 →',true,!!d.loading||!ready(d,part)),d.error,d.busy);
}

function clearChildren(d,role){
  for(const f of fields(d)){
    if(!f.directory||!directory(d,f).parents.includes(role))continue;
    delete d.values[f.name];delete d.lists[f.name];delete d.search[f.name];
  }
}
function directoryRequests(d){
  // 只查询已走到的步骤。调整原方案时会复查所有已选目录。
  const pages=d.restore?parts(d):parts(d).slice(0,d.index+1);
  const roles=pages.flatMap(part=>part.fields).filter(f=>f.directory);
  for(const f of roles){
    if(d.lists[f.name])continue;
    const parents=directory(d,f).parents;
    if(!parents.length)continue;
    const values=Object.fromEntries(parents.map(role=>[role,d.values[directoryField(d,role).name]]));
    if(Object.values(values).every(Boolean))return {f,parents:values};
  }
}
async function load(d){
  const epoch=++d.epoch;
  d.retry=false;d.error='';d.loading='';
  try{
    for(let pending; (pending=directoryRequests(d));){
      const {f,parents}=pending;
      d.loading=f.name;draw();
      const data=await request(d,'lookup',{directory:f.directory,parents});
      if(!current(d)||epoch!==d.epoch)return;
      d.lists[f.name]=data;
      const value=d.values[f.name],existing=Array.isArray(value)?value:[value];
      if(value&&value!=='all'&&existing.some(v=>!data.items.some(row=>row.id===v))){
        delete d.values[f.name];clearChildren(d,f.directory);d.restore=false;d.index=0;
        d.error='可选范围已变化，请重新选择。';break;
      }
      if(!data.items.length){d.retry=true;d.error='未查询到可选项，请核对账号或授权范围。';break}
    }
    if(d.restore){
      const pages=parts(d),incomplete=pages.findIndex(p=>!ready(d,p));
      d.index=incomplete===-1?pages.length-1:incomplete;
      d.restore=false;
    }
  }catch(err){
    if(current(d)&&epoch===d.epoch){d.error=err.message;d.retry=true;d.restore=false;d.index=0}
  }finally{
    if(current(d)&&epoch===d.epoch){d.loading='';draw()}
  }
}
function preview(r){
  const cases=r.cases.map(s=>`<li class="${s.hit?'guide-hit':''}"><strong>${s.hit?'✓ 命中':'– 忽略'}</strong>
      <span>${esc(s.label)} · ${esc(s.text)}${s.reason?'（'+esc(s.reason)+'）':''}</span></li>`).join('');
  const body=`<p>${esc(r.scope.join(' / '))}</p><p>${esc(processorText())}</p><ul class="guide-cases" aria-label="示例试配结果">${cases}</ul>
    <p>${esc(r.intake)}以上为虚构示例。启用后，接收的事件在本机留存，只有命中订阅的事件交给模型处理。${esc(r.delivery)}</p>
    ${r.overlaps.length?`<p class="guide-warning">同一来源还有「${esc(r.overlaps.join('、'))}」，可能同时命中，请核对已有订阅。</p>`:''}
    ${setupEvidence(r)}${r.blockers.map(x=>`<p class="guide-error">${esc(x)}</p>`).join('')}`;
  return frame([],0,'确认接收范围',body,cmd('放弃','setupCancel',r.id,'quiet')+
    button('edit','调整规则')+(r.blockers.length?'':cmd('确认并启用','setupApply',r.id,'primary')));
}
function saved(r){
  const {progress:p,savedRevision:version}=r;
  if(r.currentRevision!==version||config.revision>version)return `<div class="guide"><h3>${esc(r.title)} · 配置已更新</h3><p>请查看当前订阅，核对启用状态。</p>${cmd('查看订阅','setupSubs')}</div>`;
  const synced=status.appliedRevision===version;
  const applied=synced||r.appliedRevision===version;
  const state=status.sources?.[r.subscriptions[0].match.sourceId]?.state;
  const channel={connected:'已连接',error:'连接异常，请检查登录和权限',paused:'接收已暂停',reconnecting:'正在重新连接'}[state]||'正在连接';
  const event=p?.event,letter=p?.letter;
  const delivery=event==='held'?'有冲突，请查看事件记录':event==='failed'?'投递失败，请查看事件记录':event?'已收到首条匹配消息':'等待首条匹配消息';
  const job={failed:'处理失败',uncertain:'结果待核实',skipped:'已跳过',stopped:'已停止'}[p?.job];
  const receipt=letter?(p.later?'后续消息的站内信已送达':'站内信已送达'):'尚未确认站内信送达';
  return `<div class="guide"><h3 tabindex="-1">${esc(r.title)} · ${applied?'已启用':'已保存'}</h3>
    <p class="guide-summary">${esc(r.scope.join(' / '))} · ${esc(processorText())}</p>
    <ol class="guide-progress"><li>${applied?'配置已应用'+(synced?' · '+channel:''):'等待接收服务应用配置'}</li>
    <li>${delivery}${job?' · '+job:''}</li>${r.subscriptions[0].tools.includes('send_inbox_message')?`<li>${receipt}</li>`:''}</ol>
    <div class="setup-actions">${button('pause','暂停监听')}${cmd('查看订阅','setupSubs')}${letter?cmd('查看站内信','mailLink',letter,'primary'):''}</div></div>`;
}
setupRenderers.set('guide',r=>{
  if(r.mode==='guided')return r.state==='saved'?saved(r):preview(r);
  if(!draft||draft.id!==r.id||draft.session!==r.access.session)draft=fresh(r);
  const d=draft,steps=['连接'+d.form.connection.name,...parts(d).map(p=>p.title)];
  if(!r.sourceOnly)steps.push('试配确认');
  if(r.access.stage!=='ready')return auth(r,d,steps);
  const root=fields(d).find(f=>f.directory&&!directory(d,f).parents.length);
  if(!d.lists[root.name]){
    const items=r.access.items.map(row=>row.id===r.access.selected&&r.access.items.length>1
      ?{...row,label:row.label+'（本次授权）'}:row);
    d.agreed=true;
    d.lists[root.name]={items,complete:true};
    if(d.values[root.name]&&!items.some(x=>x.id===d.values[root.name])){
      delete d.values[root.name];d.restore=false;clearChildren(d,root.directory);
      d.error='登录身份已变化，请重新选择。';
    }
    if(items.length===1&&!d.error)d.values[root.name]=items[0].id;
    if(d.values[root.name]&&!d.error)queueMicrotask(()=>{if(current(d))load(d)});
  }
  return questions(r,d,steps);
});

setupCard.addEventListener('change',e=>{
  const d=draft,t=e.target;
  if(!current(d)||setupBusy||d.busy)return;
  if(t.type==='checkbox'&&t.id==='guide-agree'){
    d.agreed=t.checked;
    for(const b of setupCard.querySelectorAll('[data-key="authorize"],[data-key="login"]'))b.disabled=!d.agreed;
    return;
  }
  if(t.tagName!=='SELECT'||!t.dataset.field)return;
  const f=fields(d).find(f=>f.name===t.dataset.field);
  const replacing=!!d.values[f.name];
  d.values[f.name]=t.value;d.error='';d.restore=false;
  if(f.directory){if(replacing)clearChildren(d,f.directory);load(d)}
  else{
    for(const child of fields(d)){
      if(!visible(d,child))delete d.values[child.name];
      else if(d.values[child.name]===undefined&&child.default)d.values[child.name]=child.default;
    }
    draw();node(f.name)?.focus({preventScroll:true});
  }
});
setupCard.addEventListener('input',e=>{
  const d=draft,t=e.target;
  if(!current(d)||setupBusy||d.busy||t.tagName!=='INPUT')return;
  const key=t.dataset.field||t.dataset.search;
  if(!key)return;
  const f=fields(d).find(f=>f.name===key);
  if(t.dataset.search){
    d.search[key]=t.value;
    if(directory(d,f).multiple)node(key).innerHTML=chips(d,f);
    else{
      if(d.values[key]){
        delete d.values[key];clearChildren(d,f.directory);d.loading='';++d.epoch;draw();
        setupCard.querySelector(`[data-search="${key}"]`)?.focus();
      }else node(key).innerHTML=options(d,f);
    }
    return;
  }
  const value=f.match?splitWords(t.value):t.value.trim();
  if(value.length)d.values[key]=value;
  else delete d.values[key];
  setupCard.querySelector('[data-key="next"]').disabled=!ready(d,parts(d)[d.index])||!!d.loading;
});
actions.guideChoice=(id,b)=>{
  const d=draft,key=b.dataset.name;
  if(!current(d)||setupBusy||d.loading||d.busy)return;
  d.error='';
  const chosen=Array.isArray(d.values[key])?d.values[key]:[];
  if(!id)d.values[key]='all';
  else if(chosen.includes(id))d.values[key]=chosen.filter(value=>value!==id);
  else if(chosen.length<32)d.values[key]=[...chosen,id];
  else d.error='最多选择 32 项。';
  draw();[...node(key).querySelectorAll('button')].find(el=>el.dataset.key===id)?.focus({preventScroll:true});
};
async function replace(r,action,params={}){
  if(setupBusy||sendingOwner||checkingReceipt||setupReview?.id!==r.id)return;
  if(ownerText.value.trim()&&action!=='edit')throw Error('请先处理输入框里的草稿，再继续配置。');
  if(dirty.size)throw Error('请先处理页面上未保存的配置。');
  const thread=secretaryThreadId,selection=conversation.selection;
  setupMutation++;setupBusy=true;updateComposer();
  const d=draft;
  if(action==='preview'){d.busy=true;draw()}
  try{
    const changed=await request(r,action,params);
    const data=await api('secretary/status?scope=conversation');
    if(data.threadId!==thread||thread!==secretaryThreadId||selection!==conversation.selection||
      data.setupReview?.id!==changed.id)throw Error('会话已变化，请核对最新方案。');
    setupReview=data.setupReview;
    draw(true);
  }catch(err){
    if(action==='preview'&&current(d))d.error=err.message;
    else throw err;
  }finally{
    if(current(d)&&d.busy){d.busy=false;draw(true)}
    setupMutation++;setupBusy=false;updateComposer();
    await refreshSecretary();
  }
}
actions.guideStep=async action=>{
  if(setupBusy||sendingOwner||!setupReview?.guide)return;
  const r=setupReview,d=draft;
  if(action==='edit'||action==='pause')return replace(r,action);
  if(!current(d)||d.busy)return;
  d.error='';
  if(['authorize','login','stop'].includes(action)){
    if(action!=='stop'&&!d.agreed)return;
    ++d.epoch;
    setupBusy=true;updateComposer();
    try{
      const access=await request(r,action,action==='stop'?{}:{consent:true});
      if(current(d)){
        r.access=access;
        draft=fresh(r);
        draw(true);
      }
    }finally{setupBusy=false;updateComposer();await refreshSecretary()}
    return;
  }
  if(r.access.stage!=='ready')return;
  if(action==='expand'&&!d.loading){
    const previous=d.folded;
    d.folded=new Set();
    const pages=parts(d);
    d.index=pages.findIndex(p=>!ready(d,p)||p.fields.some(f=>previous.has(f.name)));
    if(d.index<0)d.index=0;
    draw(true);
    if(directoryRequests(d))await load(d);
    return;
  }
  if(action==='retry'){
    for(const f of fields(d))if(f.directory&&directory(d,f).parents.length)delete d.lists[f.name];
    await load(d);return;
  }
  if(action==='back'&&d.index>0){d.index--;draw(true);return}
  const pages=parts(d);
  if(d.loading||action!=='next'||!ready(d,pages[d.index]))return;
  if(d.index<pages.length-1){
    d.index++;draw(true);
    if(directoryRequests(d))await load(d);
    return;
  }
  const selection=Object.fromEntries(fields(d).filter(f=>visible(d,f)&&d.values[f.name]!==undefined)
    .map(f=>[f.name,d.values[f.name]]));
  await replace(r,'preview',{selection});
};
return replace;
})();
