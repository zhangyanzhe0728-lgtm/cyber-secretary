'use strict';
// 站内配置卡和首次体验只能沿当前步骤声明的选项前进。两处分别保管历史。
function workflowTarget(w,step,key){
  return step.actions.some(a=>a.to===key)&&w.demo.find(s=>s.id===key);
}
// 示例、字段、权限和分支都由会话方案提供。演示期间仅切换本地视图。
(()=>{
  let draft=null;
  const selected=(r,d)=>r.workflows.find(w=>w.id===d.selected);
  const stage=(w,d)=>w.demo.find(s=>s.id===d.at)||w.demo[0];
  const cancel=r=>cmd('放弃','setupCancel',r.id,'quiet');
  const current=r=>r.currentRevision===r.savedRevision&&config.revision<=r.savedRevision;
  const applied=r=>current(r)&&(r.appliedRevision??status.appliedRevision)===r.savedRevision;
  const sync=r=>r.currentRevision>config.revision;
  const interactive=(r,button)=>!setupBusy&&!sendingOwner&&!checkingReceipt&&draft&&
    draft.id===r?.id&&draft.thread===secretaryThreadId&&setupCard.contains(button)&&
    button.closest('[data-workflow-id]')?.dataset.workflowId===r.id;
  function redraw(){
    delete setupCard.dataset.signature;
    renderSetupReview();
    setupCard.querySelector('h3')?.focus({preventScroll:true});
    setupCard.scrollIntoView({block:'nearest'});
  }
  function values(r,w){
    return Object.fromEntries(w.fields.map(f=>{
      const value=r.workflow===w.id?r.answers?.[f.name]:null;
      return [f.name,typeof value==='string'?value:f.default||''];
    }));
  }
  function demo(r,w,d){
    const step=stage(w,d);
    const tabs=r.workflows.map(t=>`<button type="button" data-op="workflowExample" data-key="${esc(t.id)}"
      aria-pressed="${t.id===w.id}">${esc(t.name)}</button>`).join('');
    const next=step.actions.map(a=>cmd(a.label,'workflowNext',a.to)).join('');
    const history=d.history.map(s=>`<li><strong>${esc(s.title)}</strong><p>${esc(s.body)}</p></li>`).join('');
    return `<div class="workflow-tabs" role="group" aria-label="体验示例">${tabs}</div>
      <p>${esc(w.description)}</p>
      <section class="workflow-example" aria-live="polite">
        <div class="workflow-event"><small>示例事件 · ${esc(step.source)}</small><p>${esc(step.event)}</p></div>
        <div class="workflow-result">
          <small>${esc(step.subject)}</small>
          <div class="workflow-heading"><h3 tabindex="-1">${esc(step.title)}</h3>${pill(step.status)}</div>
          <p>${esc(step.body)}</p>
          ${step.evidence?`<small>${esc(step.evidence)}</small>`:''}
          ${history?`<details><summary>查看此前记录</summary><ol>${history}</ol></details>`:''}
        </div>
      </section>
      ${step.note?`<p class="muted">${esc(step.note)}</p>`:''}
      <div class="workflow-actions">${next?'<small>模拟后续事件</small>'+next:''}
        ${history?cmd('从头体验','workflowRestart',r.id,'quiet'):''}</div>
      <div class="setup-actions"><small>仅演示，不会触发任务</small>
        ${cancel(r)}${cmd('配置'+w.name,'workflowEdit',r.id,'primary')}</div>`;
  }
  function scope(w){
    const list=items=>`<ul>${items.map(item=>`<li>${esc(item)}</li>`).join('')}</ul>`;
    return `<div class="workflow-scope"><strong>授权范围</strong>${list(w.scope)}</div>
      <details><summary>处理与结束条件</summary>${list(w.conditions)}</details>`;
  }
  function field(f,value,prerequisite){
    const hint=f.hint?`<small>${esc(f.hint)}</small>`:'';
    if(f.kind==='select'&&!f.options.length){
      const connect=f.connector&&!(prerequisite&&f.guide)?cmd(f.guide?'选择接收范围':'添加来源','workflowConnect',f.name):'';
      return `<div class="workflow-missing"><strong>${esc(f.label)}</strong>${connect}
        <small>暂无可选来源。${esc(f.hint||'')}</small></div>`;
    }
    const name=esc(f.name),placeholder=f.placeholder||'';
    const input=f.kind==='select'?`<select name="${name}" required>${option('',placeholder||'请选择',value)}
      ${f.options.map(o=>option(o.value,o.label,value)).join('')}</select>`:
      `<input name="${name}" required value="${esc(value)}" placeholder="${esc(placeholder)}">`;
    const label=`<label>${esc(f.label)}${input}${hint}</label>`;
    return f.guide&&!prerequisite?
      `<div class="workflow-choice">${label}${cmd('选择其他范围','workflowConnect',f.name,'quiet')}</div>`:label;
  }
  function edit(r,w,d){
    const missing=w.fields.filter(f=>f.kind==='select'&&!f.options.length);
    const manual=missing.find(f=>!f.guide);
    const back=r.mode==='workflow'?cmd('查看示例','workflowBack',r.id):cmd('返回试配结果','workflowBack',r.id);
    return `<form class="workflow-form">
      <h3 tabindex="-1">配置${esc(w.name)}</h3><p>${esc(w.description)}</p>
      ${manual?`<p class="muted">请先添加 ${esc(manual.label)}，保存后回到这里重新加载来源${missing.some(f=>f.guide)?'，再选择接收范围':''}。</p>`:''}
      <div class="workflow-inputs">${w.fields.map(f=>field(f,d.answers[f.name],manual)).join('')}</div>
      ${scope(w)}
      <div class="setup-actions">${cancel(r)}${back}
        ${missing.length?'':'<button type="submit" class="primary">用示例检查</button>'}</div>
    </form>`;
  }
  function summary(r,w){
    return `<dl class="workflow-summary">${w.fields.map(f=>{
      const value=r.answers[f.name];
      const label=r.retainedFields?.includes(f.name)?'沿用自定义规则':f.options?.find(o=>o.value===value)?.label||value;
      return `<dt>${esc(f.label)}</dt><dd>${esc(label)}</dd>`;
    }).join('')}</dl>`;
  }
  function preferences(r,w){
    return w.fields.map(f=>`<div class="workflow-prefs" role="group" aria-label="${esc(f.label)}">
      <strong>${esc(f.label)}</strong>
      ${f.options.map(o=>`<button type="button" data-op="workflowChoice" data-field="${esc(f.name)}"
        data-key="${esc(o.value)}" aria-pressed="${o.value===r.answers[f.name]}">${esc(o.label)}</button>`).join('')}
    </div>`).join('');
  }
  function trial(r,w){
    const ok=r.samples.filter(s=>s.matched).length;
    const manual=w.reusable&&r.sources.find(s=>s.kind==='manual');
    const paused=r.resuming?r.previous.filter(s=>!s.enabled):[];
    const status=r.blockers.length?'待补充':!paused.length?'待确认':paused.length===r.previous.length?'已暂停':'部分暂停';
    const apply=r.resuming?'确认恢复':r.mode==='update'?'确认修改':manual?'保存并启用':'确认启用';
    const details=`<details><summary>核对 ${r.subscriptions.length} 项订阅</summary>${r.subscriptions.map(s=>setupEntry(s,r)).join('')}</details>${setupEvidence(r)}`;
    const notice=r.external.length?`<div class="setup-risk workflow-access"><strong>${esc(processorText())}</strong>
      <ul>${r.external.map(text=>`<li>${esc(text)}</li>`).join('')}</ul></div>`:
      `<p class="muted">${esc(processorText())} · 自动任务可能消耗模型用量</p>`;
    return `<div class="workflow-heading"><h3 tabindex="-1">${esc(manual?'手动提交 · '+manual.name:w.name)}</h3>${pill(status)}</div>
      ${paused.length?`<p>确认后恢复「${paused.map(s=>esc(s.name||s.id)).join('」「')}」。</p>`:''}
      ${manual?preferences(r,w):summary(r,w)}${scope(w)}
      ${manual?`<details><summary>示例检查 · 命中 ${ok}，忽略 ${r.samples.length-ok}</summary>${details}</details>`:
      `<div class="setup-tests"><span>示例检查</span>命中 ${ok} · 忽略 ${r.samples.length-ok}</div>${details}`}
      ${notice}
      ${r.blockers.map(text=>`<p class="form-error">${esc(text)}</p>`).join('')}
      <div class="setup-actions">${manual?cmd('暂不保存','setupCancel',r.id,'quiet'):cancel(r)+cmd('调整范围','workflowEdit',r.id)}
        ${r.blockers.length?'':cmd(apply,'setupApply',r.id,'primary')}</div>`;
  }
  function saved(r,w,d){
    const live=current(r)&&!r.stopped;
    if(d.stop&&live)return `<h3 tabindex="-1">暂停${esc(w.name)}？</h3>
      <p>以下订阅将停止接收新事件，已入队的任务可能继续运行。已有站内信会保留。</p>
      <ul>${r.subscriptions.map(s=>`<li>${esc(s.name||s.id)}</li>`).join('')}</ul>
      <div class="setup-actions">${cmd('继续使用','workflowBack',r.id)}${cmd('确认暂停','workflowStop',r.id,'danger')}</div>`;
    const text=!current(r)?'配置有更新，请核对当前订阅':!applied(r)?'已保存，等待生效':r.stopped?'已暂停':r.reused?'沿用已有规则':'已启用';
    const manual=live&&applied(r)&&r.sources.find(s=>s.kind==='manual');
    const reusable=w.reusable&&current(r)&&applied(r);
    const hint=manual&&reusable?`下次在「发起请求」选择「${manual.name}」，只提交新内容。结果发到本人站内信。`:
      manual?'提交请求后，可在站内信查看进展。':'有新事件时，可在站内信查看进展。';
    return `<div class="workflow-heading"><h3 tabindex="-1">${esc(w.name)}</h3><span role="status">${esc(text)}</span></div>
      ${reusable&&d.adjust&&live?preferences(r,w):summary(r,w)}
      ${live?`<p class="muted">${esc(processorText())} · ${esc(hint)}</p>`:''}
      <div class="setup-actions">${live?cmd('暂停','workflowPause',r.id,'quiet'):''}${cmd('查看订阅','setupSubs')}
      ${reusable?(live?cmd(d.adjust?'收起偏好':'调整偏好','workflowAdjust',r.id):cmd('核对并恢复','workflowResume',r.id,'primary')):''}
      ${manual?cmd(reusable?'提交新内容':'提交请求','workflowManual',r.id,'primary'):''}</div>`;
  }
  setupRenderers.set('workflow',r=>{
    if(!draft||draft.id!==r.id||draft.thread!==secretaryThreadId){
      const returning=r.mode==='workflow'&&draft?.thread===secretaryThreadId&&draft.event===r.eventId&&draft.page==='edit';
      const w=r.workflows.find(item=>item.id===(r.workflow||(returning&&draft.selected)))||r.workflows[0];
      const answers=values(r,w);
      // 同一次操作保留普通偏好。来源与权限选项只接受重新核对后的值。
      if(returning&&w.id===draft.selected){
        for(const f of w.fields){
          const value=draft.answers[f.name];
          if(!f.connector&&f.sensitive!==true&&typeof value==='string'&&
            (f.kind==='text'||f.options.some(o=>o.value===value)))answers[f.name]=value;
        }
      }
      draft={id:r.id,event:r.eventId,thread:secretaryThreadId,selected:w.id,history:[],answers,
        page:r.mode!=='workflow'?'trial':r.workflow||returning?'edit':'demo'};
    }
    const d=draft,w=selected(r,d);
    if(sync(r))return `<div class="setup-end">配置已更新，请先同步，再核对范围。${cmd('同步配置','setupReload')}</div>`;
    if(r.state==='ready'&&r.currentRevision<config.revision)return '<p role="status">正在核对最新来源…</p>';
    const body=r.state==='saved'?saved(r,w,d):d.page==='demo'?demo(r,w,d):d.page==='edit'?edit(r,w,d):trial(r,w);
    return `<fieldset class="workflow-fields" data-workflow-id="${esc(r.id)}">${body}</fieldset>`;
  });
  function bind(name,page,fn){
    actions[name]=(key,b)=>{
      const r=setupReview,d=draft;
      if(!interactive(r,b)||(r.state==='saved'?'saved':d.page)!==page)return;
      return fn(r,selected(r,d),d,key);
    };
  }
  bind('workflowExample','demo',(r,w,d,key)=>{
    const target=r.workflows.find(item=>item.id===key);
    if(!target||target===w)return;
    Object.assign(d,{selected:key,at:null,history:[],answers:values(r,target)});redraw();
  });
  bind('workflowNext','demo',(r,w,d,key)=>{
    const step=stage(w,d);
    if(!workflowTarget(w,step,key))return;
    d.history.push(step);d.at=key;redraw();
  });
  bind('workflowRestart','demo',(r,w,d)=>{
    d.at=null;d.history=[];
    if(w.reusable)d.answers=values(r,w);
    redraw();
  });
  actions.workflowEdit=(id,b)=>{
    if(!interactive(setupReview,b)||setupReview.state!=='ready'||setupReview.id!==id)return;
    // 仅在本人从演示进入配置时带入有效的普通选项，仍须单独试配和确认。
    const w=selected(setupReview,draft);
    if(w.reusable&&draft.page==='demo'){
      for(const step of [...draft.history,stage(w,draft)]){
        for(const field of w.fields){
          const value=step.answers?.[field.name];
          if(field.options.some(o=>o.value===value))draft.answers[field.name]=value;
        }
      }
    }
    draft.page='edit';redraw();
  };
  actions.workflowBack=(id,b)=>{
    if(!interactive(setupReview,b)||setupReview.id!==id)return;
    draft.page=setupReview.mode==='workflow'?'demo':'trial';
    draft.stop=false;redraw();
  };
  bind('workflowConnect','edit',(r,w,d,key)=>{
    const f=w.fields.find(item=>item.name===key);
    if(r.state!=='ready'||!f?.connector||!f.guide&&f.options?.length)return;
    if(f.guide)return replaceSetupConnection(r,'selectSource',{workflow:w.id,field:f.name});
    return openSetupConnection(f.connector,f.feed?{feed:f.feed}:{});
  });
  actions.workflowRefresh=(id,b)=>{
    const r=setupReview;
    if(r?.id!==id||r.mode!=='workflow'||r.canRefreshSources!==true||r.state!=='stale'||sync(r)||!setupCard.contains(b))return;
    return replaceSetupConnection(r,'refreshSources');
  };
  setupCard.addEventListener('input',e=>{
    if(e.target.closest('.workflow-form')&&interactive(setupReview,e.target))draft.answers[e.target.name]=e.target.value;
  });
  setupCard.addEventListener('submit',e=>{
    const form=e.target.closest('.workflow-form');
    if(!form)return;
    e.preventDefault();
    const r=setupReview;
    if(!interactive(r,form)||r.state!=='ready'||draft.page!=='edit'||sync(r))return;
    const w=selected(r,draft),answers=Object.fromEntries(new FormData(form));
    for(const f of w.fields){
      if(!answers[f.name]?.trim()){
        form.elements.namedItem(f.name)?.focus();toast('请填写'+f.label,true);return;
      }
      answers[f.name]=answers[f.name].trim();
    }
    action(()=>decideSetup(r.id,'prepareWorkflow',undefined,undefined,{id:w.id,answers}));
  });
  bind('workflowPause','saved',(r,w,d)=>{
    if(current(r)&&!r.stopped){d.stop=true;redraw()}
  });
  bind('workflowAdjust','saved',(r,w,d)=>{
    if(w.reusable&&applied(r)&&!r.stopped){d.adjust=!d.adjust;redraw()}
  });
  bind('workflowResume','saved',(r,w)=>{
    if(w.reusable&&applied(r)&&r.stopped)
      return decideSetup(r.id,'prepareWorkflow',undefined,undefined,{id:w.id,answers:r.answers});
  });
  // 选项变化只重新试配。旧卡不能确认新答案，模板、权限和样本由服务端重新核对。
  actions.workflowChoice=(key,b)=>{
    const r=setupReview;
    if(!interactive(r,b)||sync(r)||r.state==='saved'&&(!draft.adjust||r.stopped||!applied(r)))return;
    const w=selected(r,draft),name=b.dataset.field;
    const f=w?.fields.find(v=>v.name===name);
    if(!w?.reusable||w.id!==r.workflow||!f?.options?.some(o=>o.value===key)||r.answers[name]===key)return;
    return decideSetup(r.id,'prepareWorkflow',undefined,undefined,{id:w.id,answers:{...r.answers,[name]:key}});
  };
  bind('workflowStop','saved',(r,w,d)=>{
    if(d.stop&&current(r)&&!r.stopped)return decideSetup(r.id,'stopWorkflow');
  });
  bind('workflowManual','saved',r=>{
    const source=r.sources.find(s=>s.kind==='manual');
    if(!applied(r)||r.stopped||!source||sourceBy(source.id)?.kind!=='manual'||config.revision!==r.savedRevision)
      throw Error('请先同步配置，再查看当前订阅。');
    actions.manual(source.id);
  });
})();
