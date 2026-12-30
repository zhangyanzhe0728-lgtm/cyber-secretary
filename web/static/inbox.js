'use strict';
let refreshAttention,hasMailDraft;
(()=>{
const request=(action,args={})=>ws('inbox',{action,...args});
const narrow=()=>matchMedia('(max-width: 800px)').matches;
const pane=$('#view-inbox'),list=$('#mail-list'),detail=$('#mail-detail'),options=$('#mail-options');
const labels={all:'全部',pending:'待我处理',unread:'未读'};
const sections={mine:'待我处理',following:'跟进中',closed:'已结束'};
const filters={all:()=>true,pending:m=>m.section==='mine',unread:m=>m.unread};
const virtual=m=>m?.kind==='attention';
const who=m=>m?.roleId||m?.target?.roleId||'default';
const roleLabel=m=>team.multiple()&&m.reason!=='role-conflict'?team.name(who(m)):'';
let roleFilter='';
function displayOptions(m){
  if(m.kind!=='thread'||team.owner(m.originSubscriptionId)!==who(m))return {};
  const binding=subBy(m.originSubscriptionId)?.caseBinding;
  return binding?.purpose===m.purpose?binding:{};
}
function state(m){
  if(m.reason==='tracking'){
    const waiting=m.state==='attention'&&displayOptions(m).waitingFor;
    return waiting?'等待'+waiting:'跟进中';
  }
  return attention.state(m)||({
    notice:'通知',acknowledged:'已知悉',expired:'已到期',done:'已办结',submitted:'已提交',
    confirm:'等我确认',reply:'待回执',draft:'待核对',supplement:'待补充','check-result':'核对结果',
    'delivery-expired':'记录已过期','delivery-dismissed':'未投递','delivery-unmatched':'核对订阅',
    unverified:'待核实投递',checked:'交付已核对'
  })[m.reason]||'待核对';
}
const tag=m=>pill(state(m),m.section==='mine'?'mail-wait':m.kind==='notice'?'info':m.section==='closed'?'ok':'');
const day=stamp=>new Date(stamp).toLocaleDateString('zh-CN',{timeZone:'Asia/Shanghai'});
const time=stamp=>new Date(stamp).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false,timeZone:'Asia/Shanghai'});
const moment=stamp=>(day(stamp)===day(Date.now())?'今天':day(stamp))+' '+time(stamp);
let items=[],filter='all',letter=null,counts=null,selected='',target='',loading=false,editing=false,receipt=null;
hasMailDraft=()=>editing||busy;
let seq=0,busy=false,loadingLetter=false,loadedCounts=null,lastPoll=0;
const icon='<svg width="36" height="36" viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><rect x="3" y="6" width="26" height="20" rx="4"/><path d="m4 9 10 8q2 1.5 4 0l10-8"/></svg>';
function badges(next,notify=false){
  if(notify&&counts&&next.unread>counts.unread)toast('站内信有新消息 · 点击侧栏查看');
  counts=next;
  const n=next?.pending,unknown=n==null,summary=unknown?'暂时无法核对待办':n+' 件待我处理';
  const badge=$('#mail-count'),chat=$('#inbox');
  badge.textContent=unknown?'?':n;
  badge.hidden=n===0;
  badge.setAttribute('aria-label',summary);badge.title=summary;
  if(!unknown)$('#mail-dot').hidden=!next.unread;
  chat.textContent=unknown?'待办待核对':'待我处理 '+n;
  chat.classList.toggle('attention',unknown||n>0);
  pane.classList.toggle('mail-offline',unknown);
  $('#mail-error').hidden=!unknown;
}
function rowHtml(m){
  const other=virtual(m),title=other?attention.title(m):m.title;
  const summary=[roleLabel(m),other?attention.owner(m):'',state(m),m.unread?'未读':''].filter(Boolean).join(' · ');
  return `<button class="mail-row" data-op="${other?'mailAttention':'mailOpen'}" data-key="${esc(m.id)}" aria-pressed="${selected===m.id}">
    <strong>${m.unread?'<i aria-hidden="true"></i>':''}${esc(title)}</strong>
    <span class="mail-snip">${esc(summary)}</span>
    ${m.updated?`<time datetime="${esc(m.updated)}">${moment(m.updated)}</time>`:''}</button>`;
}
function renderList(){
  const shown=items.filter(filters[filter]);
  const tabs=Object.entries(labels).map(([id,name])=>
    `<button data-op="mailFilter" data-key="${id}" aria-pressed="${id===filter}">${name}${id==='unread'?'<span>'+items.filter(filters.unread).length+'</span>':''}</button>`).join('');
  if($('#mail-tabs').dataset.render!==tabs){$('#mail-tabs').innerHTML=tabs;$('#mail-tabs').dataset.render=tabs}
  const html=Object.entries(sections).map(([key,name])=>{
    const rows=shown.filter(m=>m.section===key);
    if(!rows.length&&(key!=='mine'||filter==='unread'||!items.length))return '';
    return `<section class="mail-section" data-section="${key}"><h2>${name}<span>${rows.length}</span></h2>
      ${rows.map(rowHtml).join('')||'<p class="mail-clear">现在没有需要你处理的事</p>'}</section>`;
  }).join('');
  list.innerHTML=html||`<div class="mail-empty">${icon}<strong>${filter==='unread'?'没有未读信件':filter==='pending'?'现在没有需要你处理的事':'暂无站内信'}</strong>
    <p>${items.length?'切换筛选查看其他记录':'秘书发来的通知、待办和需要核对的请求会出现在这里。'}</p></div>`;
  pane.classList.toggle('mail-blank',!items.length||(!shown.length&&!letter));
}
const resultLabel=r=>{
  if(r.canRetry&&r.processing==='skipped')return '本轮已跳过，原信尚未更新。核实后可重新投递。';
  if(r.processing==='uncertain')return '结果待核实，请先在秘书会话中核对本轮处理情况。';
  if(r.canRetry)return '已投递，尚无处理结果，请核实后再投递';
  if(r.delivery==='queued')return '已投递'+(r.processing?' · 秘书'+(stateNames[r.processing]||r.processing):'');
  return {unmatched:'已保存，未通知秘书',failed:'已保存，投递失败',held:'已保存，待处理冲突',saved:'已保存，等待投递',expired:'已保存，路由记录已过期'}[r.delivery]||'已保存';
};
function bodyText(value){
  // 先提取完整链接再转义，带多个查询参数的来源也能原样打开。
  return value.split(/(https?:\/\/[a-zA-Z0-9._~%/:?&=+#-]+)/g)
    .map((s,i)=>i%2?`<a href="${esc(s)}" rel="noreferrer noopener" target="_blank">${esc(s)}</a>`:esc(s)).join('');
}
function table(card){
  if(!card)return '';
  return `<h3>${esc(card.title)}</h3><div class="mail-card"><table>
  <thead><tr>${card.headers.map(h=>`<th>${esc(h)}</th>`).join('')}</tr></thead>
  <tbody>${card.rows.map(row=>`<tr>${row.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
function historyHtml(m,archived=false){
  const last=m.replies.at(-1);
  const editions=new Map(m.posts.filter(p=>p.response&&p.sequence).map(p=>[p.response,p.sequence]));
  const replies=m.replies.map(r=>{
    const description=r.action==='revise'?'已提交修改':r.action==='confirm'?'已确认当前版本':r.choice||'已提交回执';
    const edition=m.kind==='thread'?'第 '+esc(editions.get(r.id)||m.sequence)+' 版 · ':'';
    const canRetry=!archived&&r===last&&!r.unknownReceipt&&!['receipt','unverified','uncertain'].includes(m.reason)&&
      !['pending','running','uncertain'].includes(r.processing)&&
      (r.canRetry||['unmatched','failed'].includes(r.delivery));
    const label=resultLabel(archived?{...r,canRetry:false}:r);
    return {at:r.created,html:`<div class="mail-entry mine"><div class="mail-meta"><strong>我 · ${edition}${esc(description)}</strong><time>${moment(r.created)}</time></div>
      ${r.text?`<p class="mail-text">${esc(r.text)}</p>`:''}
      ${r.attachment?(r.available?cmd('查看截图','mailImage',r.id,'quiet'):'<small>截图已清理</small>'):''}
      <div class="line"><small>${esc(label)}</small>${canRetry?cmd('重新投递','mailRetry',r.id):''}${cmd('查看链路','mailTrace',r.eventId,'quiet')}</div></div>`};
  });
  const posts=m.posts.map(p=>({at:p.created,html:`<div class="mail-entry${p.sequence?' mail-thread-edition':''}" data-edition="${esc(p.sequence)}"><div class="mail-meta"><strong>秘书${p.sequence?' · 第 '+esc(p.sequence)+' 版 · '+esc(p.title):''}</strong><time>${moment(p.created)}</time></div><p class="mail-text">${esc(p.body)}</p></div>`}));
  return [...replies,...posts].sort((a,b)=>a.at.localeCompare(b.at)).map(r=>r.html).join('');
}
function threadHtml(m){
  const confirmed=m.state==='done'&&m.confirmLabel;
  const sequence=confirmed?m.sequence-1:m.sequence;
  const pending=m.state==='submitted'?m.replies.at(-1):null;
  const history=historyHtml({...m,replies:pending?m.replies.slice(0,-1):m.replies},true);
  return `<section class="mail-thread" data-thread-version="${esc(m.version)}" data-thread-state="${esc(m.state)}">
    <div class="mail-meta"><strong>第 ${esc(sequence)} 版${confirmed?' · 本人已确认':''}</strong><time>${moment(m.updated)}</time></div>
    <div class="mail-text mail-thread-body" data-edition="${esc(sequence)}">${bodyText(m.body)}</div>
    ${m.result?`<div class="mail-text mail-thread-result"><strong>办结说明</strong>　${esc(m.result)}</div>`:''}
    ${pending?historyHtml({...m,posts:[],replies:[pending]}):''}
    ${history?`<details id="mail-thread-history"><summary>处理记录</summary>${history}</details>`:''}
  </section>`;
}
function threadReply(m){
  if(!m.confirmLabel||m.state==='done'||m.state==='submitted')return '';
  const binding=displayOptions(m);
  const feedback=m.canConfirm&&binding.confirmLabel===m.confirmLabel?binding.feedback||[]:[];
  return `<form id="mail-compose">
    <label for="mail-note">${m.needsInfo?'补充信息':'反馈意见'}</label>
    <textarea id="mail-note" rows="3" maxlength="6000" placeholder="${m.needsInfo?'填写需要补充的内容':'有修改意见可以直接告诉秘书'}"></textarea>
    <div class="line">
      ${feedback.map(text=>`<button type="button" class="mail-suggestion" title="填入反馈意见">${esc(text)}</button>`).join('')}
      <button type="submit" disabled>提交反馈</button>
      ${m.canConfirm?`<button type="button" class="primary" id="mail-thread-confirm">${esc(m.confirmLabel)}</button>`:''}
    </div>
    <small>${m.canConfirm?'确认只对当前版本生效。有修改意见时，请先提交反馈。':'补充后，等秘书更新原信再确认。'}</small>
  </form>`;
}
function draftHtml(d){
  const editable=d.state==='active'||d.state==='rejected';
  const fields=d.fields.map(f=>{
    const value=d.values[f.name]||'';
    const input=f.options?`<select name="${esc(f.name)}" required>${option('','请选择',value)}${Object.entries(f.options).map(([k,v])=>option(k,v,value)).join('')}</select>`:
      `<input name="${esc(f.name)}" value="${esc(value)}" maxlength="200" placeholder="${esc(f.hint)}" required>`;
    return `<label>${esc(f.label)}${editable?input:`<b>${esc(f.options?.[value]||value||'—')}</b>`}</label>`;
  }).join('');
  const label={superseded:'已替换',confirmed:'已确认，等待处理',accepted:'已核对',rejected:'请更正',active:'请核对'}[d.state];
  const form=`<div class="mail-fields">${fields}</div>`;
  if(!editable)return `<details class="mail-archive" ${d.state==='confirmed'?'open':''}><summary>${esc(d.title)} · ${label} · ${moment(d.created)}</summary>${form}</details>`;
  return `<form id="mail-check" class="mail-check"><h3>${esc(d.title)}</h3>${form}
    <div class="line"><button class="primary" id="mail-confirm" type="submit">${esc(d.label)}</button>
    <small>修改后需重新核对</small></div></form>`;
}
function replyBox(m){
  if(m.kind==='notice')return m.state==='done'?'':cmd('我知道了','mailAck',m.id,'primary');
  if(m.drafts.some(d=>d.state==='confirmed'))return '<p class="mail-hint">已保存确认，实际结果以工具回执为准。</p>';
  const more=m.state==='done'||m.state==='draft'||m.state==='submitted';
  const form=`<form id="mail-compose">
    <label for="mail-note">回复这封信</label>
    <textarea id="mail-note" rows="3" maxlength="6000" placeholder="填写实际结果，或上传一张截图"></textarea>
    <input id="mail-file" type="file" accept="image/jpeg,image/png" hidden>
    <div id="mail-preview" hidden></div>
    <div class="line"><button type="submit" class="primary">提交回执</button><button type="button" id="mail-pick">＋ 上传截图</button>
    ${m.choices.map(c=>cmd(c,'mailChoice',c)).join('')}</div>
    <small>回执先保存在本机，匹配启用的订阅后才交给秘书。原图最多保留 7 天。</small>
  </form>`;
  return more?`<details id="mail-more"><summary>补交回执</summary>${form}</details>`:form;
}
function renderDetail(){
  const m=letter;
  pane.classList.toggle('has-letter',!!m);
  if(!m){
    detail.innerHTML='<div class="mail-empty">'+icon+'<p>选择左侧事项查看详情</p></div>';return;
  }
  const back='<button type="button" class="quiet mail-back" data-op="mailBack">← 返回列表</button>';
  if(virtual(m)){detail.innerHTML=back+attention.detail(m);return}
  const deadline=m.expiresAt?`<div class="mail-hint">${m.expired?'参考时段已结束，仍可补交实际结果。':'参考时段截至 '+moment(m.expiresAt)+'（上海时间），之后仍可补交回执。'}</div>`:'';
  const thread=m.kind==='thread';
  const body=thread?threadHtml(m):`<div class="mail-text">${bodyText(m.body)}</div>${table(m.card)}${deadline}
    ${historyHtml(m)}${m.drafts.map(draftHtml).join('')}`;
  const reply=thread?threadReply(m):replyBox(m);
  const sub=subBy(m.originSubscriptionId);
  const changed=team.multiple()&&sub&&sub.match.type!=='owner.message'&&team.owner(sub.id)!==who(m);
  const owner=roleLabel(m);
  detail.innerHTML=`${back}
    <div class="mail-meta"><div class="line">${pill(thread?'事项':m.kind==='notice'?'通知':'待办')}${owner?cmd(owner+' · 查看会话','teamJump',who(m),'quiet'):''}<small>${esc(m.source)}</small></div><time>${moment(m.created)}</time></div>
    <div class="mail-meta mail-title"><h2>${esc(m.title)}</h2>${tag(m)}</div>
    ${changed?`<p class="mail-hint">订阅已改由${esc(team.name(team.owner(sub.id)))}负责。这封信仍由${esc(owner)}跟进。</p>`:''}
    ${body}
    ${m.target?`<div class="line mail-review">${attention.link(m)}</div>`:''}
    ${reply?`<div class="mail-reply">${reply}</div>`:''}
    <footer class="line" data-mail-role="${esc(who(m))}">${cmd('送达记录','checkEvent',m.latestEventId||m.originEventId,'quiet')}
      ${cmd('查看来源 ↗','mailTrace',m.originEventId,'quiet')}
      ${m.relatedEventIds.map((v,i)=>cmd('关联事件 '+(i+1)+' ↗','mailTrace',v,'quiet')).join('')}
      ${cmd('原订阅','mailSource',m.originSubscriptionId,'quiet')}
      <details><summary>事项标识</summary><small>${esc(m.caseKey)}</small></details>
    </footer>`;
  bind(m);
}
async function resize(file){
  if(!['image/jpeg','image/png'].includes(file.type)||file.size>15*1024*1024)throw Error('请上传 15 MB 以内的 PNG 或 JPEG');
  const image=await createImageBitmap(file);
  try{
    const canvas=document.createElement('canvas');
    let ratio=Math.min(1,3000/Math.max(image.width,image.height));
    for(let i=0;i<5;i++){
      canvas.width=Math.max(1,Math.round(image.width*ratio));
      canvas.height=Math.max(1,Math.round(image.height*ratio));
      const ctx=canvas.getContext('2d');ctx.fillStyle='#fff';ctx.fillRect(0,0,canvas.width,canvas.height);
      ctx.drawImage(image,0,0,canvas.width,canvas.height);
      const data=canvas.toDataURL(i===0?'image/png':'image/jpeg',.93);
      if(data.length<925000)return data;
      if(i)ratio*=.8;
    }
    throw Error('请先裁剪需要识别的区域');
  }finally{image.close()}
}
function bind(m){
  const compose=$('#mail-compose'),form=$('#mail-check');
  let replyChanged=()=>false,correctionChanged=()=>false;
  const refreshEditing=()=>{editing=replyChanged()||correctionChanged()};
  if(compose&&m.kind==='thread'){
    const note=$('#mail-note'),feedback=compose.querySelector('button[type=submit]'),approve=$('#mail-thread-confirm');
    const update=()=>{
      editing=!!note.value;
      feedback.disabled=!note.value.trim();
      if(approve)approve.disabled=editing;
      compose.querySelectorAll('.mail-suggestion').forEach(button=>button.hidden=editing);
      feedback.hidden=!!approve&&!editing;
    };
    for(const button of compose.querySelectorAll('.mail-suggestion'))button.onclick=()=>{
      if(!note.value){note.value=button.textContent;update();note.focus()}
    };
    update();
    const send=content=>action(async()=>{
      if(!compose.isConnected||m.id!==selected)return;
      try{await submitReply({version:m.version,...content})}
      finally{if(compose.isConnected)update()}
    });
    note.oninput=update;
    compose.onsubmit=e=>{
      e.preventDefault();
      if(note.value.trim())send({text:note.value.trim()});
    };
    if(approve)approve.onclick=()=>{if(!note.value)send({choice:m.confirmLabel})};
    return;
  }
  if(compose){
    const preview=$('#mail-preview'),note=$('#mail-note'),file=$('#mail-file');
    let image='',reading=false;
    replyChanged=()=>!!note.value||!!image||reading;
    const clear=()=>{file.value='';preview.hidden=true;preview.replaceChildren();image='';refreshEditing()};
    $('#mail-pick').onclick=()=>file.click();
    note.oninput=refreshEditing;
    file.onchange=()=>action(async()=>{
      const upload=file.files[0];if(!upload)return;
      clear();reading=true;editing=true;
      try{
        const url=await resize(upload);
        if(selected!==m.id||!compose.isConnected)return;
        image=url.split(',')[1];preview.hidden=false;
        preview.innerHTML='<img alt="回执截图预览"><button class="quiet" type="button">移除图片</button>';
        preview.querySelector('img').src=url;preview.querySelector('button').onclick=clear;
      }finally{reading=false;if(compose.isConnected)refreshEditing()}
    });
    compose.onsubmit=e=>{e.preventDefault();action(async()=>{
      if(reading)throw Error('正在准备截图');
      if(!image&&!note.value.trim())throw Error('请填写文字、选择反馈选项或上传截图');
      await submitReply({text:note.value.trim(),image});
    })};
  }
  if(form){
    const draft=m.drafts.at(-1),button=$('#mail-confirm');
    const values=()=>Object.fromEntries(new FormData(form));
    correctionChanged=()=>Object.entries(values()).some(([k,v])=>draft.values[k]!==v);
    const changed=()=>draft.state==='rejected'||correctionChanged();
    const update=()=>{refreshEditing();button.textContent=changed()?'提交更正':draft.label};
    form.oninput=update;form.onchange=update;update();
    form.onsubmit=e=>{e.preventDefault();action(async()=>{
      if(!changed()&&!confirm('已核对本版本全部字段，确定'+draft.label+'？'))return;
      await submitReply(changed()?{action:'revise',draftId:draft.id,values:values()}:{action:'confirm',draftId:draft.id});
    })};
  }
}
function leave(){
  if(busy)return false;
  if(editing&&!confirm('放弃尚未提交的内容？'))return false;
  editing=false;receipt=null;return true;
}
async function submitReply(content){
  if(busy||!selected)return;
  if(!counts)throw Error('暂时无法核对待办，请刷新后再提交。');
  const id=selected,hash=JSON.stringify([id,content]);
  if(receipt?.hash!==hash)receipt={hash,key:crypto.randomUUID()};
  busy=true;
  const buttons=detail.querySelectorAll('button:enabled,input:enabled,textarea:enabled,select:enabled');buttons.forEach(el=>el.disabled=true);
  try{
    const out=await request('respond',{response:{id,...content,requestKey:receipt.key}});
    editing=false;receipt=null;
    toast(resultLabel(out));await load(id,false);
  }finally{buttons.forEach(el=>el.disabled=false);busy=false}
}
async function load(id=selected,mark=false,initial=false){
  const ticket=++seq;
  // 轮询不能抢走显式选择或覆盖刚开始编辑的反馈。
  loadingLetter=true;
  // 切信或打开未读版本后，重叠的刷新也要沿用旧详情的保护，直到最后一次加载结束。
  // 独立的同信只读刷新仍允许编辑。
  if(selected&&id!==selected)detail.inert=true;
  try{await loadLetter(ticket,id,mark,initial)}
  catch(error){if(ticket===seq)badges(null);throw error}
  finally{if(ticket===seq){loadingLetter=false;detail.inert=false}}
}
async function loadLetter(ticket,id,mark,initial){
  const [data,overall]=await Promise.all([request('list',roleFilter?{roleId:roleFilter}:{}),roleFilter?request('counts'):null]);
  if(ticket!==seq)return;
  // 待分配项及计数以同一次站内信查询为准。分工快照只补标题，避免复活另一页已处理的事项。
  const pending=data.items.filter(m=>m.reason==='role-conflict');
  const conflicts=()=>new Map(team.conflicts().map(c=>[c.id,c]));
  let byEvent=conflicts();
  if(pending.some(m=>!byEvent.has(m.target.event))||data.items.some(m=>!team.current(who(m)))){
    await team.refresh();
    if(ticket!==seq)return;
    byEvent=conflicts();
  }
  for(const m of pending){
    const record=byEvent.get(m.target.event);
    m.title=record?team.conflictTitle(record):'这次交给谁？';
  }
  if(id&&!data.items.some(item=>item.id===id)){
    if(mark)toast('这项记录已经变化，请核对最新列表。',true);
    id='';initial=false;mark=false;
  }
  if(initial&&!id&&!narrow())id=data.items.find(filters[filter])?.id||'';
  // 获取列表期间也可能已开始编辑，不能把尚未展示的新版标为已读。
  if(editing)return;
  const item=data.items.find(m=>m.id===id);
  // 同一封已读信只读刷新，不能顺带消费列表返回后才到达的新版。
  // open 会直接标已读，等待新正文时不能再以旧版本开始反馈。失败时由 load 恢复。
  const open=mark&&item&&!virtual(item)&&(id!==selected||item.unread);
  if(open)detail.inert=true;
  const m=!item?null:virtual(item)?item:await request(open?'open':'view',{id});
  if(ticket!==seq||editing&&(!mark||id!==selected))return;
  if(m&&!virtual(m)&&m.updated===item.updated){
    // 路由日志和各助手的处理状态由汇总补齐，不能把旧版的操作放到新正文上。
    if(m.state===item.state)Object.assign(m,{target:item.target,section:item.section,reason:item.reason});
    if(item.unread&&!m.unread){item.unread=false;data.unread=Math.max(0,data.unread-1)}
  }
  items=data.items;badges(overall||data);
  if(editing){renderList();return}
  const changed=selected!==id||JSON.stringify(letter)!==JSON.stringify(m);
  selected=id;letter=m;loadedCounts=counts;
  renderList();
  // 返回原信时，若内容未变，别在点入输入框与敲下第一个字之间替换表单。
  const keepFocus=!open&&detail.matches(':focus-within');
  if(changed||!detail.hasChildNodes()||busy||(mark||initial)&&!keepFocus)renderDetail();
  if(mark&&m&&!keepFocus){detail.inert=false;detail.focus({preventScroll:true});if(narrow())window.scrollTo(0,0)}
}
async function pulse(force=false){
  if(loading||loadingLetter||document.hidden||busy)return;
  if(force!==true&&Date.now()-lastPoll<1200)return;
  loading=true;lastPoll=Date.now();
  try{
    const before=loadedCounts,ticket=seq;
    const [next]=await Promise.all([request('counts'),team.pulse(force===true)]);
    if(ticket!==seq)return;
    const reconnecting=!counts;
    badges(next,true);
    if(!pane.hidden&&!editing&&!busy&&(reconnecting||next.revision!==before?.revision||
        next.changed!==before?.changed||next.total!==before?.total||next.unread!==before?.unread||
        next.pending!==before?.pending)){
      await load();
    }
  }catch{badges(null)}
  finally{loading=false}
}
refreshAttention=pulse;
$('#mail-role').onchange=e=>{
  if(!leave()){e.target.value=roleFilter;return}
  roleFilter=e.target.value;target='';
  action(()=>load('',false,true));
};
document.addEventListener('team-resolved',()=>action(()=>pane.hidden?pulse(true):load('',false,true)));
document.addEventListener('team-changed',()=>{
  if(!pane.hidden&&letter&&!editing&&!busy){renderList();renderDetail()}
});
document.addEventListener('assistant-changed',()=>{
  if(!pane.hidden&&letter?.target&&!editing&&!busy)renderDetail();
});
actions.showAttention=()=>{
  if(editing&&!busy)return navigate('inbox');
  if(!leave())return;
  roleFilter=$('#mail-role').value='';
  filter=counts?.pending?'pending':'all';selected='';target='';
  navigate('inbox');
};
function focusFeedback(){
  detail.querySelector('#mail-note,#mail-check input,#mail-check select')?.focus();
}
actions.mailOpen=id=>{
  if(busy)return;
  if(selected===id&&editing)return focusFeedback();
  if(selected===id||leave())return load(id,true);
};
actions.mailAttention=actions.mailOpen;
actions.mailReview=async id=>{
  if(!letter?.target||id!==selected||!leave())return;
  const expected=letter.target;
  busy=true;
  try{
    const next=await request('list');
    const item=next.items.find(row=>row.id===id);
    if(pane.hidden||id!==selected)return;
    if(!item||JSON.stringify(item.target)!==JSON.stringify(expected)){
      await load();
      throw Error('这项请求已经变化，请核对最新列表。');
    }
    if((expected.roleId||'default')!==roleSession.roleId)busy=false;
    await attention.review(expected);
  }finally{busy=false}
};
document.addEventListener('click',e=>{
  if(!options.contains(e.target)||e.target.closest('button'))options.open=false;
});
options.addEventListener('keydown',e=>{
  if(e.key==='Escape'){options.open=false;options.querySelector('summary').focus()}
});
actions.mailBack=()=>{if(leave())return load('')};
actions.mailFilter=name=>{if(!leave())return;filter=name;return load('')};
actions.mailRefresh=()=>{if(leave()){letter=null;return load(selected,false,true)}};
actions.mailAck=async id=>{await request('acknowledge',{id});await load(id);toast('已知悉')};
actions.mailChoice=choice=>{
  if(editing)throw Error('请先提交或清空正在编辑的内容');
  return submitReply({choice});
};
actions.mailRetry=async responseId=>{
  if(busy)return;
  const latest=letter?.replies.at(-1);
  if(latest?.id!==responseId)throw Error('回执已更新，请刷新后核对');
  if(latest.canRetry&&!confirm('上次投递尚无处理结果。请先核实处理记录，确认用同一回执重新匹配当前订阅？'))return;
  busy=true;
  try{
    const r=await request('redeliver',{id:selected,responseId,eventId:latest.eventId,attempt:latest.attempt,requestKey:crypto.randomUUID()});
    toast(resultLabel(r));await load();
  }finally{busy=false}
};
actions.mailImage=async responseId=>{
  const {mime,image}=await request('attachment',{id:selected,responseId});
  panel('回执截图','<img class="mail-photo" alt="已提交的回执截图">');
  $('#panel-body img').src='data:'+mime+';base64,'+image;
};
actions.mailTrace=async(id,b)=>{
  const role=b&&detail.contains(b)?who(letter):b?.closest('[data-event-role]')?.dataset.eventRole;
  if(role&&role!==roleSession.roleId)return team.switchTo(role,{trace:id});
  await updateActivity();await actions.trace(id)
};
actions.mailSource=async id=>{
  const m=letter;
  if(!m||virtual(m)||m.originSubscriptionId!==id)throw Error('信件已变化，请重新核对。');
  const active=()=>!pane.hidden&&!detail.inert&&selected===m.id&&letter?.id===m.id&&
    letter.originEventId===m.originEventId&&letter.originSubscriptionId===id&&who(letter)===who(m)&&!$('dialog[open]');
  if(!m.originEventId||!id||!m.roleId)throw Error('原信缺少订阅关联记录，无法核对原订阅。');
  const {event,letters}=await ws('deliveryCheck',{id:m.originEventId});
  if(!active())return false;
  if(event?.id!==m.originEventId||!letters?.some(row=>row.id===m.id&&row.subscription===id))
    throw Error('未找到原信的交付记录，无法核对原订阅。');
  return locateSubscriptions('inbox',[eventSubscription(event,id,m.roleId)],m.roleId,active,m.id);
};
actions.mailNotifications=async()=>{
  const prefs=await request('notifications');
  if(!prefs.available){
    panel('系统通知','<p>'+esc(prefs.issue)+' 工作台的未读提示仍然可用。</p>');
    return;
  }
  panel('系统通知',`<section class="mail-notifications">
    <label class="check"><input type="checkbox" role="switch" id="mail-notify" ${prefs.enabled?'checked':''}>新来信或信件更新时，用系统通知提醒我</label>
    <p>秘书服务运行时可接收提醒。通知会隐藏标题和正文。${prefs.opensMessage?'点击通知可打开对应信件。':'收到提醒后请在工作台中打开站内信。'}</p>
    <div class="line"><button type="button" id="mail-test" ${prefs.enabled?'':'disabled'}>发送测试通知</button>
    <span class="muted" role="status" id="mail-notify-status"></span></div>
  </section>`);
  const toggle=$('#mail-notify'),test=$('#mail-test'),status=$('#mail-notify-status'),error=$('#panel-error');
  error.textContent=prefs.issue;
  const update=async testing=>{
    toggle.disabled=test.disabled=true;
    status.textContent=testing?'正在发送…':'正在保存…';
    error.textContent='';
    try{
      const next=await (testing?request('testNotification'):request('notifications',{enabled:toggle.checked}));
      toggle.checked=next.enabled;
      status.textContent=testing?'已提交给系统，若未弹出请检查通知中心和勿扰模式。':next.enabled?'已开启':'已关闭，仍会显示站内提示。';
    }catch(e){
      if(!testing)toggle.checked=!toggle.checked;
      status.textContent='';
      if(status.isConnected)error.textContent=e.message;
    }finally{toggle.disabled=false;test.disabled=!toggle.checked}
  };
  toggle.onchange=()=>update(false);
  test.onclick=()=>update(true);
};
// 工作台进程串行播放提示。录音前等待已开始的声音停止，页面意外退出时服务端自动释放。
window.beginVoiceCapture=async onLost=>{
  const capture=(phase,token)=>request('announcementCapture',{phase,token});
  const {token}=await capture('begin');
  if(!token)return async()=>{};
  let ended=false,timer;
  const renew=async()=>{
    try{
      await capture('renew',token);
      if(!ended)timer=setTimeout(renew,15000);
    }catch{
      if(!ended)onLost?.();
    }
  };
  timer=setTimeout(renew,15000);
  return async()=>{
    if(ended)return;
    ended=true;
    clearTimeout(timer);
    await capture('end',token).catch(()=>{});
  };
};

$('#voice-announcements').onclick=()=>action(()=>window.openAnnouncementSettings());
actions.mailVoice=window.openAnnouncementSettings=async()=>{
  if(document.body.classList.contains('paused'))return toast('请先恢复工作台，再设置播报。',true);
  if($('#panel').open)return;
  let state=await request('announcements');
  if($('dialog[open]')||document.body.classList.contains('paused'))return;
  if(!state.available)return panel('语音播报','<p>'+esc(state.issue)+'</p>');
  const p=state.prefs, roles=Object.entries(state.names);
  panel('语音播报',`<section class="mail-voice">
    <div class="voice-row"><label class="check"><input id="announce-on" type="checkbox" role="switch" ${p.enabled?'checked':''}>本机播报站内信</label>
      <button type="button" id="announce-mute"></button></div>
    <p>仅播报通用提示，隐藏标题和正文。秘书服务运行期间，关闭浏览器也能收到语音提醒。</p>
    <div class="voice-example"><span id="announce-text"></span>
      <button type="button" id="announce-test">试听</button></div>
    <div class="voice-row voice-fields">
      <label>提醒范围<select id="announce-which">${option('all','所有新消息和更新',p.pendingOnly?'':'all')}${option('pending','仅待我处理',p.pendingOnly?'pending':'')}</select></label>
      <label>提示方式<select id="announce-style">${Object.entries(state.styles).map(([id,s])=>option(id,s.label,p.style)).join('')}</select></label>
    </div>
    <fieldset ${roles.length===1?'hidden':''}><legend>播报哪些秘书的来信</legend>
      <div class="voice-row">${roles.map(([id,name])=>`<label class="check"><input type="checkbox" name="announce-role" value="${esc(id)}" ${roles.length===1||p.roles.includes(id)?'checked':''}>${esc(name)}</label>`).join('')}</div>
    </fieldset>
    <label class="check"><input id="announce-quiet" type="checkbox" ${p.quiet?'checked':''}>设置勿扰时段（按电脑时间）</label>
    <div class="voice-row voice-fields" id="announce-hours">
      <label>开始<input type="time" id="announce-from" value="${esc(p.quiet?.[0]||'22:00')}"></label>
      <label>结束<input type="time" id="announce-to" value="${esc(p.quiet?.[1]||'08:00')}"></label>
    </div>
    <div class="voice-row voice-footer"><span role="status" id="announce-status"></span>
      <button type="button" id="announce-save" class="primary">保存设置</button></div>
  </section>`);
  const here=$('.mail-voice'), dialog=$('#panel'), error=$('#panel-error'), status=$('#announce-status');
  const mute=$('#announce-mute'), test=$('#announce-test'), save=$('#announce-save');
  const style=$('#announce-style'), which=$('#announce-which'), quiet=$('#announce-quiet');
  const visible=()=>here.isConnected&&dialog.open;
  let pending=false, dirty=false, stale=false, timer, seq=0, validation='';
  const render=()=>{
    const blocked=state.recording||state.quiet||state.prefs.muted;
    const label=state.recording?'口述中':state.prefs.muted?'已静音':state.quiet?'勿扰时段':
      state.playing?'正在准备或播放…':state.prefs.enabled?'已开启':'已关闭';
    status.textContent=dirty?'更改尚未保存':label;
    mute.textContent=state.prefs.muted?'解除静音':'立即静音';
    mute.disabled=pending||stale;
    test.textContent=state.playing?'停止播放':'试听';
    test.disabled=pending||!state.playing&&blocked;
    save.disabled=pending||stale||!dirty;
    $('#announce-hours').hidden=!quiet.checked;
    $('#announce-text').textContent=state.styles[style.value][which.value==='pending'?'pending':'progress'];
    here.querySelectorAll('input,select').forEach(el=>el.disabled=pending||stale);
  };
  const update=async(action,args,watch=false)=>{
    if(!visible()||pending)return;
    clearTimeout(timer);
    if(!watch){pending=true;validation='';error.textContent='';render()}
    const n=++seq;
    try{
      const next=await request(action,args);
      if(!visible()||seq!==n)return;
      if(action==='saveAnnouncements'){
        if(args.prefs.muted===state.prefs.muted)dirty=false;
      }else if(next.version!==state.version)stale=true;
      state=next;
      error.textContent=stale?'播报设置已变化，请重新打开核对。':validation||state.issue;
    }catch(e){
      if(visible()&&seq===n){
        if(!watch)validation=e.message;
        error.textContent=e.message;
      }
    }finally{
      if(visible()&&seq===n){
        pending=false;
        render();
        timer=setTimeout(()=>update('announcements',{},true),state.playing?600:4000);
      }
    }
  };
  here.onchange=()=>{
    dirty=true;
    if(validation){validation='';error.textContent=state.issue}
    render();
  };
  mute.onclick=()=>update('saveAnnouncements',{version:state.version,prefs:{...state.prefs,muted:!state.prefs.muted}});
  test.onclick=()=>state.playing?update('stopAnnouncements',{}):update('testAnnouncement',{style:style.value,kind:which.value==='all'?'progress':'pending'});
  save.onclick=()=>{
    const selected=[...here.querySelectorAll('[name="announce-role"]:checked')].map(c=>c.value);
    const prefs={enabled:$('#announce-on').checked,muted:state.prefs.muted,roles:selected,style:style.value,
      pendingOnly:which.value==='pending',quiet:quiet.checked?[$('#announce-from').value,$('#announce-to').value]:null};
    return update('saveAnnouncements',{version:state.version,prefs});
  };
  error.textContent=state.issue;
  render();
  timer=setTimeout(()=>update('announcements',{},true),state.playing?600:4000);
};
actions.mailRules=()=>filterBy('inbox',{source:config.sources.find(s=>s.kind==='inbox')?.id||'',type:'inbox.responded'});
let requestedEdition;
function locateEdition(id,edition){
  if(!edition||pane.hidden||selected!==id||letter?.id!==id)return;
  const entry=[...detail.querySelectorAll('[data-edition]')].find(el=>el.dataset.edition===edition);
  if(!entry)return toast('未找到对应版次，请核对原信的处理记录。',true);
  const history=entry.closest('details');
  if(history)history.open=true;
  entry.tabIndex=-1;
  entry.focus({preventScroll:true});
  entry.scrollIntoView({block:'center'});
}
actions.mailLink=(id,b,returning=false)=>{
  const edition=b?.closest('[data-mail-version]')?.dataset.mailVersion;
  // 从原订阅、交付记录或提交回执回到同一封信，保留正在编辑的版本、截图和反馈。
  if(id===selected&&letter?.id===id&&(returning||editing||busy||b?.closest('.delivery-check')&&!pane.hidden)){
    $('#panel').close();
    if(pane.hidden)navigate('inbox');
    locateEdition(id,edition);
    if(!edition&&editing)focusFeedback();
    return true;
  }
  if(!leave())return false;
  roleFilter=$('#mail-role').value='';
  requestedEdition=edition;
  $('#panel').close();target=id;filter='all';navigate('inbox');
  return true;
};
inputRenderers.set('inbox.responded',d=>[esc(d.title),esc(d.choice||d.text||
  (d.action==='confirm'?'已确认草稿':d.action==='revise'?'已提交更正':d.attachmentId?'已上传附件':'已回复')),
  cmd('查看原信','mailLink',d.messageId,'quiet')].join(' · '));
viewHandlers.set('inbox',()=>{
  if((editing||busy)&&!target)return;
  const id=target||selected,mark=!!target,edition=requestedEdition;
  target='';requestedEdition=undefined;
  action(async()=>{await load(id,mark,true);locateEdition(id,edition)});
});
const direct=()=>{
  const match=location.hash.match(/^#inbox(?:\/([a-f0-9]{32}))?$/);
  if(!match)return;
  if(match[1]&&!(match[1]===selected&&hasMailDraft())){
    if(!leave())return;
    roleFilter=$('#mail-role').value='';
    target=match[1];filter='all';
  }
  navigate('inbox');
};
window.addEventListener('DOMContentLoaded',direct);
window.addEventListener('hashchange',direct);
document.addEventListener('visibilitychange',()=>pulse(true));
pulse();setInterval(()=>{if(!$('#view-secretary-chat').hidden&&Date.now()-lastPoll<4000)return;pulse()},3000);
})();
