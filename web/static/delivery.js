'use strict';
// 只有打开时才查询。诊断只解释结构化记录，操作交还原订阅、原会话或原信。
(()=>{
  const checks=new WeakMap();
  const periods=[[1,'最近 1 小时'],[24,'最近 24 小时'],[168,'最近 7 天'],[720,'最近 30 天'],[2160,'最近 90 天']];
  const resultText={
    empty:['这段时间没查到接收记录','无法判断上游是否发过。可以扩大时段，或查看事件源的接收范围。'],
    offline:['事件源当前未连接','这个时段没有接收记录。当前连接状态无法证明当时是否发过，请先检查事件源。'],
    paused:['订阅当前已暂停','这个时段没有接收记录。核对启用时间与接收范围，恢复后再看新消息。'],
    missing:['找不到原事件','请检查原事项。记录缺失时无法判断是否交付。'],
    historical:['没有完整的历史记录','当时的匹配快照未保存或已过期。不能用现在的订阅反推当时的结果。'],
    absent:['收到时没有这条对应订阅','当时没有记录到这条订阅匹配此来源和事件类型。请核对订阅生效时间。'],
    disabled:['收到时订阅已停用','这条订阅没有触发处理。当前的启用状态不会改变过去的记录。'],
    miss:['已收到，但没有匹配这条订阅','可以查看当时的条件，和当前配置对照。'],
    notSelected:['命中这条订阅，本次未选用','本次处理没有使用这条订阅。请在原事件中核对实际处理和交付回执。'],
    unmatched:['没有匹配到已启用的订阅','事件已保存，没有投递给助手。可在处理记录里核对当时的匹配结果。'],
    held:['多条订阅的交付范围有冲突','尚未入队。请在事件链路中确认仅内部处理或忽略。'],
    roleConflict:['等待分配负责秘书','同一事件涉及不同秘书或助手，目前尚未派单。'],
    rolePaused:['负责秘书已暂停接单','这件事尚未入队。恢复接单后仍交给原秘书。'],
    linked:['事件已关联','请查看原始记录，关联本身不能证明交付。'],
    dismissed:['本次投递已取消','已忽略或投递前提已失效，请查看事件链路。'],
    routing:['已接收，正在等待投递','暂时没有入队凭据。稍后刷新，避免重复提交。'],
    routeFailed:['未能确认入队','投递发生异常。请先核对原队列和事件链路，避免重复提交。'],
    queued:['还在排队','原助手还没开始处理。可以查看原任务，或稍后刷新进度。'],
    running:['助手正在处理','请在原任务里查看进度。任务结束后仍需核对交付结果。'],
    authorize:['正在等你确认','原会话中有一项操作等待授权。请先核对具体内容和范围。'],
    revoked:['原操作的权限已变化','暂时不能批准。请回原会话核对请求，再检查订阅和工具授权。'],
    answer:['有个问题等你回答','请回原会话补充信息，助手才能继续处理。'],
    failed:['助手处理失败','请查看原任务中的失败原因。已经执行的操作不会自动撤销。'],
    toolFailed:['最近一次工具调用失败','本轮已结束，未查到交付凭据。请核对原任务中的工具结果。'],
    declined:['最近一次操作未获批准','这次操作已拒绝，未查到交付凭据。可以回到原任务核对。'],
    partial:['只查到部分发送回执','有些分条还没有回执。请先核对原目标，避免重复发送已送达的部分。'],
    shared:['这条事件有发送回执','多条订阅共用一次处理，无法单独确认这条订阅是否已交付。请核对原目标。'],
    stopped:['这次处理已停止','停止不会撤销此前已经执行的操作。请核对处理记录。'],
    skipped:['这次处理已跳过','请先核对原任务和已执行的操作。'],
    uncertain:['任务结果还不确定','操作可能已经执行。请核对原会话和交付目标，避免重复操作。'],
    deliveryFailed:['有交付未成功','请逐条核对回执，已经送达的部分无需重复发送。'],
    unknown:['暂时无法确认是否送达','发送结果不明确，消息可能已经送达。请先核对原目标，避免重复发送。'],
    inbox:['已送达你的站内信','可以打开原信核对内容。'],
    sent:['已有发送成功的回执','请到原目标核对。发送成功不代表对方已读。'],
    finished:['本轮已结束，没查到交付凭据','规则可能只要求在会话内处理。请核对原任务和当时的规则，不能据此认定发送失败。'],
    unverified:['暂时无法确认处理结果','请先核对原助手和事件链路，避免重复提交。']
  };
  function condition(c,type){
    const label=eventType(type)?.fields?.find(f=>f.path===c.path)?.name||c.path,v=c.expected;
    if(v===undefined)return label;
    const {how,text}=matchDescription(c.path,v);
    return label+' '+how+'「'+(typeof v==='string'?v:text)+'」';
  }
  function criteria(e){
    const sub=e?.subscription;
    if(!sub)return '';
    const groups=sub.groups.map(g=>{
      const rows=g.checks.filter(c=>!['type','sourceId'].includes(c.path));
      if(!rows.length)return '';
      return '<div class="check-group"><b>'+ (g.mode==='any'?'满足任一项':'满足全部条件')+'</b>'+
        rows.map(c=>'<div class="'+(c.hit?'':'not-hit')+'">'+(c.hit?'✓ ':'× ')+esc(condition(c,e.type))+'</div>').join('')+'</div>';
    }).join('');
    return '<details class="check-conditions"><summary>查看当时的条件 · v'+esc(e.revision)+'</summary>'+
      '<p>'+esc(sub.name)+(sub.enabled?' · 已启用':' · 已停用')+'</p>'+(groups||'接收该来源的全部此类事件')+'</details>';
  }
  function path(info){
    const {event:e,result:r,job:j,letters=[],receipts=[]}=info;
    if(!e||r==='historical'||e.state==='expired'||!e.revision)return '';
    const step=(label,cls='')=>'<li class="'+cls+'"><b aria-hidden="true">'+(cls==='passed'?'✓':cls?'!':'–')+'</b>'+esc(label)+'</li>';
    const matched=r==='notSelected'||e.matches.length>0&&!['miss','unmatched','absent','disabled'].includes(r);
    const waiting={queued:'排队中',authorize:'等你确认',answer:'等你回答',revoked:'授权变更',running:'处理中',held:'有冲突',roleConflict:'待分配',rolePaused:'已暂停',
      notSelected:'未选用',routeFailed:'投递异常',routing:'待投递',unverified:'待核对',failed:'处理失败',uncertain:'结果未知',stopped:'已停止',skipped:'已跳过',dismissed:'已取消',linked:'已关联'};
    const phase=waiting[r]||({running:'处理中',completed:'本轮结束',pending:'排队中',failed:'处理失败',uncertain:'结果未知'})[j?.status]||'待核对';
    const delivered=letters.length||receipts.some(m=>['success','delivered','sent'].includes(m.status));
    const trouble=receipts.some(m=>!['success','delivered','sent'].includes(m.status));
    const last=r==='unknown'?'送达未知':trouble?'交付异常':r==='shared'?'待核对':
      r==='partial'?'部分有回执':r==='declined'?'未获批准':delivered?(letters.length?'已写信':'有回执'):
      !matched||r==='notSelected'?'未触发':['queued','running','routing','authorize','answer'].includes(r)?'待交付':'无凭据';
    return '<ol class="check-path" aria-label="处理进度">'+step('已接收','passed')+
      step(matched?'已匹配':r==='disabled'?'已停用':'未匹配',matched?'passed':'current')+
      (matched?step(phase,waiting[r]?'current':j?.status==='completed'?'passed':''):step('未处理'))+
      step(last,trouble||['finished','shared','toolFailed','partial','declined'].includes(r)?'current':delivered?'passed':'')+'</ol>';
  }
  function edition(letter){
    return letter.confirmed?'第 '+(letter.seq-1)+' 版 · 本人已确认':'第 '+letter.seq+' 版';
  }
  function records(info){
    const {event:e,job:j,attempt,lookup,receipts=[],letters=[],reports=[]}=info;
    if(!e)return '';
    const row=(at,text)=>'<li>'+(at?'<time>'+esc(friendly(at))+'</time>':'')+'<span>'+esc(text)+'</span></li>';
    const lines=[row(e.received,'收件 · '+(info.result==='notSelected'?'本次未选用这条订阅':e.roleConflict?'待分配':e.state==='expired'?'明细已过期':stateNames[e.state]||e.state))];
    if(j)lines.push(row(j.at,providerLabel(j.provider)+' 入队 · '+(stateNames[j.status]||j.status)+(j.archived?' · 已归档':'')));
    if(lookup)lines.push(row(lookup+'Z','已读取本轮规则'));
    if(attempt)lines.push(row(attempt.at+'Z','最近一次实际调用 · '+(stateNames[attempt.state]||attempt.state)));
    if(j?.lastTool==='declined')lines.push(row(null,'最近一次操作未获批准'));
    for(const l of letters)lines.push(row(l.created,l.seq==null?'已在原信追加内容':l.seq?'站内信 · '+edition(l):'已写入站内信'));
    for(const receipt of receipts)lines.push(row(receipt.at,'发送回执'+(receipt.total?' '+receipt.part+'/'+receipt.total:'')+
      ' · '+(receipt.status==='unknown'?'结果未知':stateNames[receipt.status]||'待核对')+(receipt.checked?' · 已人工核对':'')));
    const links=cmd('完整事件链路','mailTrace',e.id,'quiet')+reports.map((id,i)=>cmd('回报记录 '+(i+1),'checkEvent',id,'quiet')).join('');
    return '<details class="check-records"><summary>处理记录</summary><ul class="check-history">'+lines.join('')+'</ul><div class="line">'+links+'</div></details>';
  }
  function next(info,sub){
    const {event:e,job:j,result:r,letters=[],reports=[]}=info;
    const actions=[];
    const add=(text,name,id,version)=>{
      const button=cmd(text,name,id,actions.length?'quiet':'primary');
      actions.push(version?'<span data-mail-version="'+esc(version)+'">'+button+'</span>':button);
    };
    if(['offline','empty','paused','missing'].includes(r)&&sub)add('查看事件源','checkSource',sub.match.sourceId);
    if(r==='roleConflict')add('分配本次事项','teamResolve',e.id);
    if(r==='rolePaused')add('查看分工设置','teamSettings',e.roleId);
    if(['held','routeFailed','unmatched','unknown','partial','deliveryFailed','historical','linked','unverified'].includes(r))add('核对事件链路','mailTrace',e.id);
    const fromLetter=!$('#view-inbox').hidden&&!sub;
    const showLetters=()=>letters.forEach((l,i)=>add('打开站内信'+(letters.length>1?' '+(i+1):'')+
      (l.seq?' · '+edition(l):''),'mailLink',l.id,l.seq-(l.confirmed?1:0)));
    if(r==='inbox'&&!fromLetter)showLetters();
    if(j?.link?.provider){
      const change=j.provider!==conversation.provider&&(j.request||j.status!=='running');
      const label=({authorize:'去确认',revoked:'核对授权',answer:'去回答'})[r]||'查看原任务';
      add(e.roleId&&e.roleId!==roleSession.roleId?'切到'+team.name(e.roleId)+'核对':
        change?'切到 '+providerLabel(j.provider)+' 核对':label,'checkJob',e.id);
    }
    if(j?.task)add('查看上级事项',e.roleId&&e.roleId!==roleSession.roleId?'checkTask':'task',j.task);
    if(r!=='inbox'||fromLetter)showLetters();
    if(!sub&&e){
      for(const key of e.matches){
        const rule=subBy(key);
        if(rule&&rule.match.sourceId===e.source&&rule.match.type===e.type&&e.type!=='owner.message')
          add(e.matches.length===1?'查看原订阅':'查看订阅 · '+(rule.name||key),'checkOrigin',key);
      }
    }
    if(!actions.length&&reports.length)add('查看关联回报','checkEvent',reports[0]);
    if(!actions.length&&e&&!e.subscription)add('查看事件链路','mailTrace',e.id);
    return '<div class="line check-links">'+actions.join('')+'</div>';
  }
  function controls(state,info){
    const refresh=cmd('↻ 刷新进度','checkRefresh','','quiet');
    const {items,more,sub,hours}=state;
    const period=sub?'<select aria-label="核对时段" data-period>'+periods.map(([h,t])=>option(h,t,hours)).join('')+'</select>':'';
    const records=items.length>1?'<select aria-label="选择接收记录" data-event>'+items.map((m,i)=>option(m.id,
      friendly(m.received)+' · '+(i+1),info.event?.id)).join('')+'</select>':'';
    return '<div class="line check-tools"><div class="line">'+period+records+(more?cmd('更早记录','checkOlder','','quiet'):'')+
      (state.before||sub&&state.id?cmd('回到最近','checkLatest','','quiet'):'')+'</div>'+refresh+'</div>';
  }
  function render(state,info,live){
    const {event:e,job:j}=info,sub=state.sub,preview=j?.preview;
    if(e?.roleConflict&&info.result==='held')info.result='roleConflict';
    if(e?.state==='paused'&&(!sub||e.matches.includes(sub.id)))info.result='rolePaused';
    const source=sourceBy(sub?.match.sourceId||e?.source);
    const conn=source&&live?.appliedRevision===state.revision?live.sources?.[source.id]:null;
    if(info.result==='empty'&&!state.before){
      if(!sub.enabled)info.result='paused';
      else if(['error','disconnected','offline','paused'].includes(conn?.state))info.result='offline';
    }
    const [title,hint]=resultText[info.result],hit=e?.subscription;
    const fail=hit?.enabled&&!hit.hit&&hit.groups.find(g=>!g.hit)?.checks.find(c=>!c.hit);
    const note=fail?'未通过的条件：'+condition(fail,e.type)+'。':hint;
    const first=e?[source?.name||e.source, eventType(e.type)?.name||e.type,e.roleId&&team.multiple()?team.name(e.roleId):'',preview?.conversation,preview?.sender,
      friendly(e.received)].filter(Boolean).join(' · '):conn?.lastEventAt?'该来源最近一次接收 '+friendly(conn.lastEventAt):'';
    const quoted=preview?.text?'<div class="check-quote">'+esc(preview.text)+'</div>':'';
    const summaries=[];
    if(e?.matches.length>1&&!['shared','notSelected'].includes(info.result))summaries.push('同一事件命中 '+e.matches.length+' 条订阅。处理进度和外发回执属于整次事件。');
    if(info.letters?.length&&info.result!=='inbox')summaries.push('已有站内信写入记录，请先查看原信。');
    if(info.reports?.length)summaries.push('另有关联回报，交付结果请在对应回报中核对。');
    if(info.result==='empty'&&state.before)return controls(state,info)+'<p>所选时段没有更早的记录。</p>';
    return controls(state,info)+(first?'<p class="check-context">'+esc(first)+'</p>':'')+quoted+path(info)+
      '<div role="status"><h3>'+esc(title)+'</h3><p class="check-why">'+esc(note)+'</p></div>'+
      next(info,sub)+summaries.map(t=>'<p class="check-fallback">'+esc(t)+'</p>').join('')+criteria(e)+records(info);
  }
  function visible(box){
    return box.isConnected&&!box.closest('[hidden],dialog:not([open])');
  }
  async function refresh(box,options={}){
    const prev=checks.get(box),state={...prev,...options};
    checks.set(box,state);
    const {id,sub,hours,before,revision}=state;
    const args=sub?{subscriptionId:sub.id,revision}:{};
    const expanded=box.querySelector('.check-records[open]')&&prev.info?.event?.id;
    box.innerHTML='<small role="status">正在核对记录…</small>';
    try{
      const info=await ws('deliveryCheck',{...args,...(id?{id}:{hours,before})});
      if(info.items){state.items=info.items;state.more=info.more}
      const live=info.result==='empty'?await api('status'):null;
      if(checks.get(box)!==state||!visible(box))return;
      state.info=info;
      box.dataset.eventRole=info.event?.roleId||'';
      box.innerHTML=render(state,info,live);
      if(expanded&&expanded===info.event?.id&&box.querySelector('.check-records'))box.querySelector('.check-records').open=true;
      if(options.focus)box.querySelector(options.focus)?.focus({preventScroll:true});
    }catch(error){
      if(checks.get(box)!==state||!visible(box))return;
      box.innerHTML='<p role="alert">'+esc(error.message||'暂时无法核对记录')+'</p>'+cmd('重新核对','checkRefresh');
    }
  }
  function start(box,sub,id){
    return refresh(box,{sub,id,hours:24,before:undefined,revision:config.revision,items:[],more:false});
  }
  const host=b=>b.closest('.delivery-check');
  actions.checkSub=(id,b)=>{
    const box=b.closest('article').querySelector('.delivery-check');
    box.hidden=!box.hidden;
    b.setAttribute('aria-expanded',String(!box.hidden));
    if(box.hidden){checks.delete(box);box.replaceChildren();return}
    return start(box,subBy(id));
  };
  actions.checkEvent=(id,b)=>{
    const role=b?.closest('[data-mail-role]')?.dataset.mailRole;
    if(role&&role!==roleSession.roleId)return team.switchTo(role,{check:id});
    panel('核对交付','<section class="delivery-check" aria-label="处理和交付记录"></section>');
    return start($('#panel-body .delivery-check'),null,id);
  };
  actions.checkTask=(id,b)=>team.switchTo(host(b).dataset.eventRole,{task:id});
  actions.checkOrigin=async(key,b)=>{
    const panel=host(b),e=checks.get(panel).info.event;
    const ref=eventSubscription(e,key,e.roleId);
    const from=$('main>section:not([hidden])').id.slice(5);
    const active=()=>visible(panel)&&checks.get(panel)?.info?.event===e;
    if(!await locateSubscriptions(from,[ref],e.roleId,active))return;
    const rule=subBy(key);
    const button=[...document.querySelectorAll('#subscription-list [data-op=checkSub]')].find(el=>el.dataset.key===key);
    if(!button)return;
    const box=button.closest('article').querySelector('.delivery-check');
    box.hidden=false;
    button.setAttribute('aria-expanded','true');
    await start(box,rule,e.id);
    if(visible(box)){
      button.focus({preventScroll:true});
      button.closest('article').scrollIntoView({block:'start'});
    }
  };
  actions.checkRefresh=(_,b)=>refresh(host(b),{focus:'[data-op="checkRefresh"]'});
  actions.checkOlder=(_,b)=>{
    const box=host(b);
    return refresh(box,{id:null,before:checks.get(box).items.at(-1).id,focus:'[data-event]'});
  };
  actions.checkLatest=(_,b)=>refresh(host(b),{id:null,before:undefined,focus:'[data-period]'});
  document.addEventListener('change',e=>{
    const b=e.target,box=host(b);
    if(!box)return;
    if(b.matches('[data-period]'))refresh(box,{hours:Number(b.value),id:null,before:undefined,focus:'[data-period]'});
    if(b.matches('[data-event]'))refresh(box,{id:b.value,focus:'[data-event]'});
  });
  actions.checkSource=id=>{
    sourceKind='';renderSourceTabs();renderSources();navigate('sources');
    const row=[...document.querySelectorAll('#source-list [data-source-id]')].find(a=>a.dataset.sourceId===id);
    row?.scrollIntoView({block:'center'});
    row?.querySelector('button')?.focus({preventScroll:true});
  };
  actions.checkJob=async(id,b)=>{
    const box=host(b),state=checks.get(box),target=state.info.job.link;
    const scope=state.sub?{subscriptionId:state.sub.id,revision:state.revision}:{};
    const current=await ws('deliveryCheck',{id,...scope});
    if(!visible(b)||checks.get(box)!==state)return;
    if(current.result!==state.info.result||JSON.stringify(current.job?.link)!==JSON.stringify(target)){
      await refresh(box,{id});
      throw Error('原任务已更新，请核对最新进度。');
    }
    await attention.review(target,b);
  };
})();
