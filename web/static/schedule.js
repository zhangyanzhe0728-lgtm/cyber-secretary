'use strict';
// 定时来源与助手给出的单项定时方案共用字段。日历日期属于计划时区，不随查看者的电脑时区偏移。
const schedules=(()=>{
  const weekday='一二三四五六日';
  const zone=c=>c.zone==='Asia/Shanghai'?'北京时间':c.zone;
  const formatTime=value=>value&&value.split(':').map(p=>p.padStart(2,'0')).join(':');
  const uniqueDays=value=>[...new Set(value.split(','))].sort();
  const missed=c=>c.missed==='latest'?(c.date?'下次启动补发一次':'只补最近一次'):'跳过这次';
  function day(c){
    if(c.date){
      const [y,m,d]=c.date.split('-');
      const dow=new Date(c.date+'T00:00Z').getUTCDay();
      return y+' 年 '+Number(m)+' 月 '+Number(d)+' 日 周'+'日一二三四五六'[dow];
    }
    const days=uniqueDays(c.days);
    return days.length===7?'每天':'每周'+days.map(i=>weekday[Number(i)-1]).join('、');
  }
  const summary=c=>day(c)+' '+c.time+'（'+zone(c)+'） · 错过时'+missed(c);
  const details=c=>({'触发日期':day(c)+(c.date?' · 仅一次':''),'触发时间':c.time+' · '+zone(c),'错过时段':missed(c)});
  function finished(source){
    const c=source.config,conn=status.sources[source.id];
    return c.date&&status.appliedRevision===config.revision&&conn?.state==='connected'&&conn.finished&&
      conn.oneShotAt?.startsWith(c.date+'T'+c.time+':');
  }
  const subscriptionState=s=>finished(s)?'本次计划已结束':'已启用';
  const grid=(c,once,allowMode)=>{
    const days=c.days?.split(',')||[];
    const time=formatTime(c.time);
    const date=`<label data-once ${once?'':'hidden'}>触发日期<input type="date" name="date" value="${esc(c.date||'')}" required ${once?'':'disabled'}></label>`;
    const week=`<fieldset class="schedule-week" data-week ${once?'hidden disabled':''}><legend>每周</legend>
      <div>${[...weekday].map((name,i)=>`<label><input type="checkbox" name="days" value="${i+1}" ${days.includes(String(i+1))?'checked':''}>周${name}</label>`).join('')}</div></fieldset>`;
    return `<fieldset class="schedule-fields">
      ${allowMode?`<label>触发方式<select data-frequency>${option('weekly','按周重复',once?'':'weekly')}${option('once','指定日期，仅一次',once?'once':'')}</select></label>`:''}
      ${allowMode||once?date:''}${allowMode||!once?week:''}
      <label>触发时间${allowMode?'':' · '+esc(zone(c))}<input type="time" name="time" required value="${esc(time)}"></label>
      ${allowMode?`<label>时区<input name="zone" required value="${esc(c.zone)}" placeholder="Asia/Shanghai"></label>`:''}
      <label>工作台未运行时<select name="missed">${option('latest',allowMode?'只补最近一次':'下次启动时补发一次',c.missed)}${option('skip','跳过这次',c.missed)}</select></label>
    </fieldset>`;
  };
  function sourceFields(schema,c){
    const once=!!c.date;
    const fields=once?schema.alternateSettings:schema.settings;
    const settings={time:fields.time[1],days:schema.settings.days[1],zone:fields.zone[1],missed:fields.missed[1][0],...c};
    return grid(settings,once,true);
  }
  function bindSource(form,schema){
    const mode=form.querySelector('[data-frequency]');
    const defaults={weekly:schema.settings.missed[1][0],once:schema.alternateSettings.missed[1][0]};
    let before=mode.value;
    mode.onchange=()=>{
      const once=mode.value==='once';
      defaults[before]=form.elements.missed.value;
      before=mode.value;
      form.elements.missed.value=defaults[before];
      form.querySelector('[data-once]').hidden=form.elements.date.disabled=!once;
      const group=form.querySelector('[data-week]');
      group.hidden=group.disabled=once;
      $('#panel-error').textContent='';
    };
  }
  function readFields(form,original){
    if(!form.reportValidity())return;
    const values=new FormData(form);
    const c={time:values.get('time'),missed:values.get('missed'),zone:values.get('zone')?.trim()??original?.zone};
    if(values.has('date'))c.date=values.get('date');
    else{
      const days=values.getAll('days');
      if(!days.length){
        const first=form.querySelector('[name=days]');
        first.setCustomValidity('请至少选择一天。');first.reportValidity();first.setCustomValidity('');
        return;
      }
      c.days=days.join(',');
      // 旧周期来源可能用一位小时或自定义星期顺序。等价重存不应重置采集游标。
      if(original?.days){
        if(formatTime(original.time)===c.time)c.time=original.time;
        if(uniqueDays(original.days).join(',')===c.days)c.days=original.days;
      }
    }
    return c;
  }

  const drafts=new Map();
  const draftKey=()=>conversation.provider;
  function activeDraft(r){
    const d=drafts.get(draftKey());
    if(!d)return;
    if(d.id===r.id&&d.threadId===secretaryThreadId&&r.schedule.editable)return d;
    drafts.delete(draftKey());
  }
  function redraw(){
    delete setupCard.dataset.signature;
    renderSetupReview();
    const first=setupCard.querySelector('.schedule-fields input:not(:disabled),[data-op=scheduleBack]');
    first?.focus({preventScroll:true});
    if(first)setupCard.scrollIntoView({block:'nearest'});
  }
  function interactive(id){
    return !setupBusy&&!sendingOwner&&!checkingReceipt&&setupReview?.id===id&&setupReview.schedule?.editable&&
      ['ready','saved'].includes(setupReview.state);
  }
  function change(id,stop){
    if(!interactive(id)||stop&&setupReview.state!=='saved')return;
    drafts.set(draftKey(),{id,threadId:secretaryThreadId,stop,config:{...setupReview.schedule.config}});
    redraw();
  }
  actions.scheduleEdit=id=>change(id,false);
  actions.scheduleStop=id=>change(id,true);
  actions.scheduleBack=id=>{
    if(!interactive(id))return;
    drafts.delete(draftKey());redraw();
  };
  actions.scheduleConfirm=id=>{
    if(!interactive(id)||!activeDraft(setupReview)?.stop)return;
    return decideSetup(id,'stopSchedule');
  };
  function capture(form){
    const d=activeDraft(setupReview);
    if(!d||d.stop||!form)return;
    const vals=new FormData(form);
    d.config.time=vals.get('time');d.config.missed=vals.get('missed');
    if(vals.has('date'))d.config.date=vals.get('date');
    else d.config.days=vals.getAll('days').join(',');
  }
  setupCard.addEventListener('input',e=>{
    const form=e.target.closest('form.schedule-edit');
    if(form&&interactive(form.dataset.review))capture(form);
  });
  setupCard.addEventListener('submit',e=>{
    const form=e.target.closest('form.schedule-edit');
    if(!form)return;
    e.preventDefault();
    const id=form.dataset.review;
    if(!interactive(id)||!activeDraft(setupReview))return;
    const c=readFields(form,setupReview.schedule.config);
    if(c)action(()=>decideSetup(id,'reschedule',undefined,c));
  });
  function edit(r,d){
    const back=cmd('返回','scheduleBack',r.id);
    if(d.stop)return `<div class="schedule-card">
      <h3>${d.config.date?'取消这次提醒':'停止后续提醒'}？</h3>
      <p>${esc(r.schedule.title)} · ${esc(summary(d.config))}</p><small>已排队任务可能继续运行，尚未发出的站内信将失去授权，已有信件保留。</small>
      <div class="setup-actions">${cmd('保留提醒','scheduleBack',r.id)}${cmd('确认取消','scheduleConfirm',r.id,'danger')}</div></div>`;
    return `<form class="schedule-card schedule-edit" data-review="${esc(r.id)}">
      <h3>修改时间 · ${esc(r.schedule.title)}</h3>
      ${grid(d.config,'date' in d.config,false)}
      <div class="setup-actions">${back}<button type="submit" class="primary">重新试配</button></div>
    </form>`;
  }
  function heading(r){
    const {title,config:c,nextTick,lastSlot}=r.schedule;
    const date=c.date||(lastSlot||nextTick)?.split('T')[0];
    const cal=date?`<div class="schedule-date" aria-hidden="true"><span>${Number(date.slice(5,7))} 月</span><b>${Number(date.slice(8,10))}</b></div>`:'';
    return `<div class="schedule-head">${cal}<div><h3>${esc(title)} ${pill(c.date?'仅一次':'重复提醒')}</h3>
        <div class="schedule-when">${esc(day(c))} <strong>${esc(c.time)}</strong> <small>${esc(zone(c))}</small></div></div></div>`;
  }
  function preview(r){
    const {config:c,editable,stage}=r.schedule;
    const s=r.subscriptions[0];
    const auto=s.autoTools?.includes('send_inbox_message');
    const grant=auto?'自动发到本人站内信':nativeProvider(conversation.automationProvider)?'本人站内信 · 沿用会话审批':'本人站内信 · 逐次确认';
    const ok=!r.blockers.length&&stage!=='expired';
    const label=r.mode==='update'?'确认修改':'确认提醒';
    return `<div class="schedule-card">
      ${heading(r)}
      <div class="schedule-meta"><span>${esc(grant)}</span><span>错过时${esc(missed(c))}</span></div>
      <small>${r.additions.includes('send_inbox_message')?'启用站内信工具 · ':''}${esc(processorText())} · 自动任务可能消耗模型用量</small>
      <details class="schedule-review"><summary>试配结果与权限</summary>
      ${setupEntry(s,r)}${setupEvidence(r)}</details>
      ${r.external.map(text=>`<p class="setup-risk">${esc(text)}</p>`).join('')}
      ${r.blockers.map(text=>`<p class="form-error">${esc(text)}</p>`).join('')}
      ${stage==='expired'?'<p class="form-error">提醒时间已过，请重新指定时间。</p>':''}
      <div class="setup-actions">${cmd(r.mode==='update'?'放弃修改':'放弃','setupCancel',r.id,'quiet')}
        ${editable?cmd('修改时间','scheduleEdit',r.id):''}${ok?cmd(label,'setupApply',r.id,'primary'):''}
      </div></div>`;
  }
  function saved(r){
    const {stage,letter,duplicate,config:c,nextTick,lastSlot,editable}=r.schedule;
    const current=r.currentRevision===r.savedRevision&&config.revision<=r.currentRevision;
    const applied=current&&(r.appliedRevision??status.appliedRevision)===r.savedRevision;
    const statusText={waiting:'等待触发',queued:'已入队，等待送达',delivered:letter?'站内信已送达':'送达待核实',
      skipped:'已错过，按设置跳过',cancelled:'已取消',failed:'处理失败',stopped:'本次已停止',uncertain:'结果待核实',
      pending:'已到时间，等待处理',expired:'时间已过',ended:'已结束，请核对站内信'};
    const label=!current?'配置有更新，请核对当前订阅':!applied?'已保存，等待生效':statusText[stage]||'请核对执行记录';
    const manage=editable&&current;
    const hit=['queued','delivered'].includes(stage);
    const time=stamp=>esc(stamp.slice(0,16).replace('T',' '));
    const repeating=!c.date&&applied&&stage!=='cancelled';
    const last=repeating&&lastSlot?`<small>本次时段 ${time(lastSlot)}</small>`:'';
    const next=repeating&&nextTick?`<small>下次触发 ${time(nextTick)}</small>`:'';
    const link=letter?cmd('查看站内信','mailLink',letter,'primary'):'';
    return `<div class="schedule-card">
      ${duplicate&&current&&stage!=='cancelled'?'<p>已有相同提醒，保留了原计划。错过时'+esc(missed(c))+'。</p>':''}
      ${heading(r)}
      ${last}
      ${applied&&(stage==='waiting'||stage==='queued'||stage==='delivered'&&letter)?
        `<div class="schedule-steps" role="status"><span class="done">已设置</span><i></i>
          <span class="${hit?'done':''}">${hit?'已触发':'等待触发'}</span><i></i>
          <span class="${stage==='delivered'?'done':''}">${stage==='delivered'?'站内信已送达':'等待送达'}</span></div>`:
        `<p role="status">${esc(label)}</p>`}
      ${next}
      <div class="setup-actions">
        ${manage?cmd(c.date?'取消提醒':'停止重复','scheduleStop',r.id,'quiet danger')+cmd('修改时间','scheduleEdit',r.id):cmd('查看订阅','setupSubs')}
        ${link}
      </div>
    </div>`;
  }
  setupRenderers.set('schedule',r=>{
    const draft=activeDraft(r);
    if(draft)return edit(r,draft);
    return r.state==='saved'?saved(r):preview(r);
  });
  return {summary,details,finished,subscriptionState,sourceFields,bindSource,readFields};
})();
