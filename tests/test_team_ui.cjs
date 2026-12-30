'use strict';
// 真工作台、临时目录和多个标签页。CLI、模型服务及凭据由现有本机测试替身提供。
const {chromium}=require('playwright-core');
const assert=require('node:assert/strict');
const {createHash}=require('node:crypto');
const {spawn}=require('node:child_process');
const {once}=require('node:events');
const fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const settings=require('./open_settings.cjs');
const plan=require('../examples/delivery.json');
const sub=plan.subscriptions[0],hit=plan.samples.find(s=>s.hits.includes(sub.id)).event;
const scratchRoot=fs.realpathSync(os.tmpdir());
const scratch=fs.mkdtempSync(path.join(scratchRoot,'secretary-team-ui-'));
const configPath=path.join(scratch,'config.json');
const errors=[];
let browser,child,page,staleManual=0;
async function start(){
  const env={...process.env,SECRETARY_UI_CONTROL:'stdin',SECRETARY_UI_FIRST:'both',SECRETARY_UI_DELIVERY:'1',
    SECRETARY_UI_MODEL:'1',SECRETARY_UI_TOOL_TASKS:'0',SECRETARY_UI_ATTENTION:'0',
    SECRETARY_UI_GUIDANCE:'0',SECRETARY_UI_WORKFLOWS:'0',SECRETARY_UI_REMINDERS:'0',SECRETARY_UI_GROUP_WATCH:'0'};
  child=spawn(process.env.PYTHON||'python',['-B','-X','utf8','-u','tests/ui_fixture.py','--port','0','--config',configPath],
    {cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe'],windowsHide:true,env});
  child.stderr.setEncoding('utf8');
  child.stderr.on('data',chunk=>{
    process.stderr.write(chunk);
    if(chunk.includes('Exception in thread'))errors.push('工作线程意外终止');
  });
  const connection=await new Promise((resolve,reject)=>{
    let output='';
    child.stdout.setEncoding('utf8');
    child.stdout.on('data',chunk=>{
      output+=chunk;
      const url=output.match(/http:\/\/127\.0\.0\.1:\d+\//)?.[0],port=output.match(/MODEL_PORT=(\d+)/)?.[1];
      if(url&&port)resolve({url,port});
    });
    child.on('error',reject);
    child.on('exit',()=>reject(Error('测试工作台未能启动')));
  });
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
  const ctx=await browser.newContext({viewport:{width:1366,height:900}});
  ctx.setDefaultTimeout(30000);
  ctx.on('response',r=>{
    if(r.status()===409&&r.url()===connection.url+'api/workspace'&&r.request().postDataJSON()?.op==='manualRequest')staleManual++;
    else if(r.status()>=400)errors.push(r.url()+' '+r.status());
  });
  await ctx.route('**/*',route=>{
    if(route.request().url().startsWith(connection.url))return route.continue();
    errors.push('预期仅访问本机测试服务');return route.abort();
  });
  ctx.on('page',p=>{
    p.on('pageerror',e=>errors.push(e.message));
    p.on('dialog',d=>d.accept());
  });
  return {ctx,...connection};
}
async function stop(){
  if(browser)await browser.close();
  if(child&&child.exitCode===null&&child.signalCode===null){
    const ended=once(child,'exit');
    child.stdin.end();
    const timeout=setTimeout(()=>child.kill(),20000);
    try{await ended}finally{clearTimeout(timeout)}
  }
  if(fs.realpathSync(scratch)===scratch&&path.dirname(scratch)===scratchRoot&&path.basename(scratch).startsWith('secretary-team-ui-'))
    fs.rmSync(scratch,{recursive:true,force:true,maxRetries:3});
}
async function fit(name,selector){
  for(const [width,colorScheme] of [[320,'light'],[390,'dark'],[1366,'light']]){
    await page.setViewportSize({width,height:width>400?900:770});
    await page.emulateMedia({colorScheme});
    const target=page.locator(selector);
    await target.waitFor();
    assert.ok(await target.evaluate(el=>document.documentElement.scrollWidth<=innerWidth+1&&el.scrollWidth<=el.clientWidth+1),
      name+' 宽度 '+width);
    if(process.env.UI_OUTPUT)await page.screenshot({path:path.join(process.env.UI_OUTPUT,`team-${name}-${width}.png`),animations:'disabled'});
  }
}
const ready=(p,role='default')=>p.waitForFunction(id=>document.readyState==='complete'&&roleSession.roleId===id&&team.current(id)&&
  secretaryHistoryLoaded&&!firstUse.detecting()&&!connections.busy()&&firstUse.ready(connections.current()),role);
const roleButton=id=>'#team-roster button[data-key="'+id+'"]';
const current=p=>p.evaluate(()=>roleSession.roleId);
async function switchRole(p,id,draft=''){
  await p.click(roleButton(id));await ready(p,id);
  assert.equal(await p.inputValue('#owner-text'),draft);
}
async function interruptedDrafts(role,first,second){
  // 分工列表已经可用，原助手状态却断线。重载、直接切走都必须保留尚未读出的普通草稿。
  const status='**/api/secretary/status?scope=conversation';
  const unavailable=route=>route.request().headers()['x-secretary-role']?route.fallback():route.abort('connectionfailed');
  await page.route(status,unavailable);
  try{
    await page.click(roleButton('default'));
    await page.locator('#secretary-status-error:not(:empty)').waitFor();
    assert.ok(!await page.isEditable('#owner-text'));
    await page.reload();
    await page.locator('#secretary-status-error:not(:empty)').waitFor();
    await switchRole(page,role,second);
  }finally{await page.unroute(status,unavailable)}
  await switchRole(page,'default',first);
  assert.equal(await page.evaluate(()=>conversation.provider),'codex');
  // 恢复后继续编辑。刷新时要保留修改后的草稿，不采用另一个标签页的助手。
  const revised=first+'，继续修改';
  await page.fill('#owner-text',revised);
  await page.reload();await ready(page);
  assert.equal(await page.evaluate(()=>conversation.provider),'codex');
  assert.equal(await page.inputValue('#owner-text'),revised);
  await page.fill('#owner-text',first);
  await switchRole(page,role,second);
}
async function provider(p,id){
  await p.click('#first-flag');
  await p.click('#assistant-list [data-assistant="'+id+'"]');
  await p.waitForFunction(key=>conversation.provider===key&&!connections.busy()&&!secretaryLoading,id);
}
async function independentRefresh(role,ordinary){
  // 让另一位助手的发信在浏览器端中断。刷新时不能持久化这条消息，也不能丢弃原助手的普通草稿。
  const service='**/api/workspace',status='**/api/secretary/status?scope=conversation';
  const lost='等待核对的内容不能写入浏览器存储';
  const offline=route=>route.abort('connectionfailed');
  const interrupt=route=>route.request().postDataJSON()?.op==='ownerMessage'?offline(route):route.fallback();
  await page.route(service,interrupt);
  try{
    await page.fill('#owner-text',lost);
    await page.click('#owner-send:enabled');
    await page.waitForFunction(text=>!sendingOwner&&pendingOwner?.text===text,lost);
    await assert.rejects(page.evaluate(()=>connections.roleDrafts()),/待核对/);
  }finally{await page.unroute(service,interrupt)}
  await page.route(status,offline);
  try{
    await page.reload();
    await page.locator('#secretary-status-error:not(:empty)').waitFor();
    const saved=await page.evaluate(()=>Object.values(sessionStorage).join(' '));
    assert.ok(!saved.includes(lost));
    assert.ok(saved.includes(ordinary));
  }finally{await page.unroute(status,offline)}
  await page.reload();await ready(page,role);
  assert.equal(await page.evaluate(()=>conversation.provider),'codebuddy');
  assert.equal(await page.inputValue('#owner-text'),'');
  // 原文和授权没有持久化。独立核对入口按此页原秘书、原助手恢复。
  assert.match(await page.innerText('#owner-pending-title'),/CodeBuddy/);
  assert.ok(!await page.evaluate(word=>JSON.stringify(sessionStorage).includes(word),lost));
  await page.click('#owner-receipt');
  await page.waitForSelector('#owner-error:has-text("未查到这条消息入队")');
  await page.click('#owner-forget');
  await page.waitForFunction(()=>!pendingOwner);
}
async function message(p,text){
  await p.fill('#owner-text',text);
  await p.click('#owner-send:enabled');
  await p.waitForFunction(body=>!sendingOwner&&messages().some(m=>m.event.data.text===body&&m.status==='completed'),text);
}
async function assign(id,role){
  await page.click('[data-op=teamAssign][data-key="'+id+'"]');
  await page.selectOption('#team-to',role);
  assert.ok(await page.isDisabled('#team-assign [type=submit]'));
  assert.match(await page.textContent('#team-consent'),/send_inbox_message/);
  await page.check('#team-allow');
  await page.click('#team-assign [type=submit]');
  await page.waitForSelector('#panel',{state:'hidden'});
  assert.equal(await page.evaluate(id=>team.owner(id),id),role);
}
async function relatedOrigin(url,role,id,origin){
  // 两条合成手动事件没有真实资源链接，在链路响应中补上服务端已单测的关联字段。
  const trace=url+'api/workspace';
  const link=async route=>{
    const body=route.request().postDataJSON();
    if(body.op!=='trace'||body.id!==id)return route.fallback();
    const response=await route.fetch(),json=await response.json();
    Object.assign(json.event,{origin,originRoleId:'default'});
    await route.fulfill({response,json});
  };
  const draft='查看关联来源后返回原会话';
  await page.fill('#owner-text',draft);
  await page.route(trace,link);
  try{await page.evaluate(id=>actions.trace(id),id)}finally{await page.unroute(trace,link)}
  await page.getByRole('button',{name:'查看关联来源'}).click();
  await ready(page);
  await page.locator('#panel').getByText(origin,{exact:true}).waitFor();
  await page.click('#panel [data-close=panel]');
  await switchRole(page,role,draft);
}
async function blockedAttention(roleId){
  // 撤权会保留原待执行轮次。用合成队列响应核对提醒、焦点和版本，不实际取消任务。
  const task={taskId:'child',title:'核对材料',cycle:1,provider:'codex',requests:[],jobId:'next',
    turnId:null,queueVersion:2,status:'pending',blockedReason:'delegation',error:'请检查原委派授权'};
  const target={roleId,kind:'task',task:task.taskId,job:task.jobId,cycle:1,provider:task.provider,status:task.status,
    attempt:createHash('sha256').update(JSON.stringify([task.turnId,task.queueVersion])).digest('hex')};
  const pattern='**/api/agent-tasks?open=1*';
  await page.route(pattern,async route=>route.fulfill({response:await route.fetch(),json:[task]}));
  try{
    await page.click('nav [data-view=inbox]');
    const text=await page.evaluate(async target=>{
      const html=attention.detail({id:'sample',reason:'delegation',section:'mine',target});
      await attention.review(target);return html;
    },target);
    assert.match(text,/授权待核对.*委派授权和回报凭据/s);
    const queue=page.locator('#agent-confirmations article[data-task="child"]');
    assert.ok(await queue.evaluate(el=>el===document.activeElement));
    assert.deepEqual(JSON.parse(await queue.locator('[data-op=stop]').getAttribute('data-key')),['child','next',{queueVersion:2}]);
    task.queueVersion++;
    await page.click('nav [data-view=inbox]');
    await assert.rejects(page.evaluate(t=>attention.review(t),target),/已经变化/);
  }finally{
    await page.unroute(pattern);
    await page.evaluate(()=>refreshAgentRequests(true));
  }
}
async function restorePreview(role,extra){
  await settings(page);await page.click('nav [data-view=subscriptions]');
  await assign(sub.id,role);await assign(extra.id,role);
  const history=await page.evaluate(async id=>{
    const next=structuredClone(config);
    next.subscriptions.find(s=>s.id===id).autoTools=['send_inbox_message'];
    await save(next);return config.revision;
  },sub.id);
  await assign(extra.id,'default');
  await page.evaluate(async id=>{
    const next=structuredClone(config);
    next.subscriptions=next.subscriptions.filter(s=>s.id!==id);
    next.subscriptions.push({...next.subscriptions.find(s=>s.id==='other-rule'),id:'later-rule',name:'后来新增的订阅'});
    next.secretary.developerInstructions='保留工作台当前设置';
    await save(next);
  },sub.id);
  const open=async()=>{
    await page.click('#history-link');
    await page.click('#panel [data-op=version][data-key="'+history+'"]');
    await page.waitForSelector('#restore-paused');
  };
  await open();
  const warning=await page.innerText('#restore-paused');
  assert.match(warning,/将停用 2 条订阅/);
  assert.match(warning,/当前没有这条订阅/);
  assert.match(warning,/负责秘书已变化/);
  assert.match(warning,/历史由第二位秘书负责，恢复后归我的秘书/);
  assert.match(await page.innerText('#panel-body'),/移除这些订阅及分工.*后来新增的订阅/s);
  await fit('restore','#panel');
  // 对比后配置再次更新，即使此标签页已读到新配置，也不能把旧预览套到新版本上。
  await page.evaluate(()=>save(structuredClone(config)));
  await page.click('#panel [data-op=restore]');
  await page.locator('#panel-error').filter({hasText:'重新对比'}).waitFor();
  await page.click('#panel [data-close=panel]');
  await open();
  const before=await page.evaluate(()=>config);
  const shown=await page.locator('#panel .diff').evaluateAll(rows=>rows.map(r=>[...r.children].map(e=>e.textContent)));
  const dialog=page.waitForEvent('dialog');
  await page.click('#panel [data-op=restore]');
  assert.match((await dialog).message(),/移除这些订阅及分工.*将停用 2 条订阅/s);
  await page.waitForSelector('#panel',{state:'hidden'});
  const actual=await page.evaluate(()=>config);
  assert.equal(actual.revision,before.revision+1);
  assert.ok(!actual.subscriptions.some(s=>s.id==='later-rule'));
  for(const key of ['secretary','team','automationProvider','agentTools','extensions'])assert.deepEqual(actual[key],before[key]);
  const restored=actual.subscriptions.filter(s=>[sub.id,extra.id].includes(s.id));
  assert.equal(restored.length,2);
  assert.ok(restored.every(s=>!s.enabled&&!s.autoTools));
  const expected=await page.evaluate(before=>{
    const a=flatten(before),b=flatten(config);
    return [...new Set([...Object.keys(a),...Object.keys(b)])].filter(k=>a[k]!==b[k]).map(k=>[k,a[k]??'—',b[k]??'—']);
  },before);
  assert.deepEqual(shown.sort(),expected.sort());
}
async function run(){
  const {ctx,url,port}=await start();
  const file='team-note.md',directory=path.join(scratch,'records');
  fs.mkdirSync(directory,{recursive:true});
  fs.writeFileSync(path.join(directory,file),'# 本机知识样本\n只分享这一份。');
  const saved=await (await ctx.request.get(url+'api/config')).json();
  const extra={...saved.subscriptions.find(s=>s.id===sub.id),id:'other-rule',name:'另一条合成订阅'};
  saved.subscriptions.push(extra);
  saved.eventHandlingRules??={};
  saved.eventHandlingRules[sub.match.type]=[{title:'原秘书专属规则',rules:['仅在原秘书的试配中显示。']}];
  const seeded=await ctx.request.post(url+'api/config',{headers:{'X-Event-Config':'1'},data:saved});
  assert.ok(seeded.ok(),await seeded.text());
  page=await ctx.newPage();
  const other=await ctx.newPage();
  await Promise.all([page.goto(url),other.goto(url)]);await Promise.all([ready(page),ready(other)]);
  assert.ok(await page.isHidden('#team-roster'));
  const arrive=event=>page.evaluate(({sourceId,data})=>ws('manualRequest',{sourceId,text:data.text,
    requestKey:crypto.randomUUID(),revision:config.revision}),event);
  const legacy=await arrive(plan.samples.find(s=>!s.hits.length).event);
  assert.equal(legacy.state,'unmatched');
  const first='留给第一位的草稿',second='另一份草稿';
  await page.fill('#owner-text',first);await page.click('#team-add');
  assert.match(await page.innerText('#team-editor'),/Codex 和受托助手.*授权的工具/);
  await page.fill('#team-name','我的秘书');assert.ok(await page.isDisabled('#team-save'));
  await page.fill('#team-name','协作秘书');await page.fill('#team-note','只记录要点。');
  assert.equal(await page.inputValue('#team-engine'),'codex');
  await page.selectOption('#team-take',sub.id);
  assert.ok(await page.isDisabled('#team-save'));
  await page.check('#team-allow');await fit('create','#panel');
  await page.selectOption('#team-take','');await page.click('#team-save');
  await page.waitForFunction(()=>document.readyState!=='loading'&&roleSession.roleId!=='default');
  const role=await current(page);
  await ready(page,role);
  assert.equal(await page.inputValue('#owner-text'),'');
  assert.equal(await page.evaluate(id=>team.owner(id),sub.id),'default');
  // 新增秘书会立即切走。原标签页还没重访过原秘书，另一页先改助手也不能改动它的草稿目标。
  await other.reload();await ready(other);
  await provider(other,'codebuddy');
  // 开启分工前的未命中事件没有单独的负责人记录，从新秘书查原链路仍应回到原秘书。
  await page.evaluate(id=>actions.checkEvent(id),legacy.id);
  await page.click('#panel .check-links [data-op=mailTrace]');
  await ready(page);
  assert.equal(await page.evaluate(()=>conversation.provider),'codex');
  assert.equal(await page.inputValue('#owner-text'),first);
  assert.equal(await other.evaluate(()=>conversation.provider),'codebuddy');
  await page.locator('#panel').getByText(legacy.id,{exact:true}).waitFor();
  await page.click('#panel [data-close=panel]');
  await switchRole(page,role);
  await blockedAttention(role);
  // 按后端的失效标识渲染五种审批，禁止保留旧的同意按钮。
  const revoked=await page.evaluate(()=>{
    const params={mode:'form',serverName:'secretary_events',requestedSchema:{type:'object',properties:{}},
      _meta:{codex_approval_kind:'mcp_tool_call',tool_name:'read_note'}};
    return ['workspace/toolApproval','mcpServer/elicitation/request','item/commandExecution/requestApproval',
      'item/fileChange/requestApproval','item/permissions/requestApproval'].map(method=>{
      const box=document.createElement('article'),request={method,id:'fixture',params};
      const task={provider:'codex',taskId:'child',cycle:1};
      renderRequests(box,['codex','child'],[request],task);
      renderRequests(box,['codex','child'],[{...request,revoked:true}],task);
      return {warning:box.textContent.includes('授权已变更'),actions:[...box.querySelectorAll('button')].map(b=>b.textContent)};
    });
  });
  for(const item of revoked)assert.deepEqual(item,{warning:true,actions:['拒绝']});
  await page.fill('#owner-text',second);
  await interruptedDrafts(role,first,second);
  await provider(other,'codex');
  assert.equal(await current(other),'default');
  assert.equal(await other.inputValue('#owner-text'),'');
  await fit('new','#view-secretary-chat');
  // 同一助手的不同秘书在两个标签中并行投递，检查各自的真实持久化历史。
  await other.reload();await ready(other);
  const left='甲页只处理第一份便笺',right='乙页只处理第二份便笺';
  await Promise.all([message(other,left),message(page,right)]);
  for(const [p,expected,forbidden] of [[other,left,right],[page,right,left]]){
    const feed=await p.innerText('#secretary-jobs');
    assert.ok(feed.includes(expected)&&!feed.includes(forbidden),feed);
  }
  // 状态先于历史加载，首次建会可能恰好落在两个请求之间。两边完成后核对真实服务和页面上的会话标识。
  const threads=await Promise.all([other,page].map(p=>p.evaluate(async()=>{
    await refreshSecretary(true);
    const state=await api('secretary/status?scope=conversation');
    return {actual:state.threadId,shown:secretaryThreadId,role:roleSession.roleId};
  })));
  assert.deepEqual(threads.map(t=>t.role),['default',role]);
  for(const thread of threads){
    assert.ok(thread.actual);
    assert.equal(thread.shown,thread.actual);
  }
  assert.notEqual(threads[0].actual,threads[1].actual);
  // 同一位秘书的不同标签页各自选择助手。另一页切换后，原页面的草稿和投递目标均不变。
  const mirror=await ctx.newPage();
  await mirror.goto(url);await ready(mirror);
  const pinned='甲页留在原助手',alternate='丙页交给另一助手';
  await other.fill('#owner-text',pinned);
  await provider(mirror,'codebuddy');
  await other.evaluate(()=>refreshSecretary(true));
  assert.equal(await other.evaluate(()=>conversation.provider),'codex');
  assert.equal(await other.inputValue('#owner-text'),pinned);
  // 切回原秘书时要续用这个标签页的助手，不能采用另一个标签页刚保存的偏好。
  await switchRole(other,role);await switchRole(other,'default',pinned);
  assert.equal(await other.evaluate(()=>conversation.provider),'codex');
  assert.equal(await mirror.evaluate(()=>conversation.provider),'codebuddy');
  await Promise.all([message(other,pinned),message(mirror,alternate)]);
  for(const [p,text,engine] of [[other,pinned,'codex'],[mirror,alternate,'codebuddy']]){
    assert.equal(await p.evaluate(text=>messages().find(m=>m.event.data.text===text)?.provider,text),engine);
  }
  await provider(mirror,'codex');await mirror.close();
  // 即使当前没有本地草稿，助手身份还没加载时也不能输入无归属的文字。
  const status='**/api/secretary/status?scope=conversation';
  const unavailable=route=>route.abort('connectionfailed');
  await page.route(status,unavailable);
  try{
    await page.reload();
    await page.locator('#secretary-status-error:not(:empty)').waitFor();
    assert.ok(!await page.isEditable('#owner-text'));
  }finally{await page.unroute(status,unavailable)}
  await page.reload();await ready(page,role);
  await page.fill('#owner-text','只给当前助手');
  await provider(page,'codebuddy');
  assert.equal(await page.inputValue('#owner-text'),'');
  await independentRefresh(role,'只给当前助手');
  await message(page,'切换助手后请单独整理。');
  await provider(page,'codex');
  assert.equal(await page.inputValue('#owner-text'),'只给当前助手');
  assert.equal(await other.evaluate(()=>conversation.provider),'codex');
  await page.fill('#owner-text','');
  await page.click('#team-edit');
  await page.fill('#team-name','第二位秘书');
  await page.check('#team-pause');
  await page.click('#team-save');
  await page.waitForSelector('#panel',{state:'hidden'});
  await page.getByRole('heading',{name:'第二位秘书 · 暂停接单'}).waitFor();
  await page.click('#team-edit');await page.uncheck('#team-pause');await page.click('#team-save');
  await page.waitForSelector('#panel',{state:'hidden'});
  assert.equal(await current(page),role);
  assert.ok((await page.innerText('#secretary-jobs')).includes(right));
  // 只共享一条合成 Markdown，撤回后重新打开验证。
  await settings(page);await page.click('nav [data-view=tools]');
  await page.click('[data-tools-view=access]');
  assert.match(await page.innerText('#team-tool-scope'),/第二位秘书/);
  assert.match(await page.innerText('#tool-access'),/所有秘书的授权上限/);
  await page.click('nav [data-view=secretary]');
  assert.match(await page.innerText('#secretary-enabled-label'),/整个工作台/);
  assert.match(await page.innerText('#automation-label'),/我的秘书/);
  await page.click('nav [data-view=records]');
  await page.click('[data-op=record][data-key="'+file+'"]');
  const share='#team-share input[value="'+role+'"]';
  assert.ok(!await page.isChecked(share));
  await page.check(share);await fit('share','#panel');
  await page.click('#team-share button');
  await page.waitForSelector('#team-share button:disabled');
  assert.ok(await page.isChecked(share));
  await page.uncheck(share);await page.click('#team-share button');
  await page.waitForSelector('#team-share button:disabled');
  assert.ok(!await page.isChecked(share));
  await page.click('#panel [data-close=panel]');
  await page.click('nav [data-view=subscriptions]');
  // 表单打开后，另一页移交订阅。旧版请求不能收件或丢草稿，重新核对后再发。
  await other.reload();await ready(other);
  await other.click('#manual-request');
  await other.selectOption('#manual-form [name=sourceId]',hit.sourceId);
  await other.fill('#manual-form textarea',hit.data.text);
  assert.doesNotMatch(await other.innerText('#manual-routing'),/第二位秘书/);
  await assign(sub.id,role);
  await other.click('#manual-form [type=submit]');
  await other.locator('#panel-error').filter({hasText:'本次未提交'}).waitFor();
  assert.equal(staleManual,1);
  assert.equal(await other.inputValue('#manual-form textarea'),hit.data.text);
  assert.match(await other.innerText('#manual-routing'),/第二位秘书/);
  assert.equal(await page.evaluate(async()=>(await ws('team')).conflicts.length),0);
  for(const [id,original] of [[sub.id,false],[extra.id,true]]){
    await page.click('[data-op=testSub][data-key="'+id+'"]');
    assert.equal((await page.textContent('#wizard')).includes('原秘书专属规则'),original);
    await page.click('#wizard [data-op=abandon]');
  }
  await page.selectOption('#sub-role',role);
  assert.equal(await page.locator('#subscription-list article').count(),1);
  await fit('subscriptions','#view-subscriptions');
  await page.selectOption('#sub-role','');
  await switchRole(page,'default',first);
  await other.click('#manual-form [type=submit]');
  await other.waitForSelector('#team-resolve');
  await other.click('#panel [data-close=panel]');
  const [conflict]=await page.evaluate(async()=>(await ws('team')).conflicts);
  const progress=()=>page.evaluate(id=>ws('deliveryCheck',{id}),conflict.id);
  assert.equal((await progress()).event.roleConflict,true);
  await page.click('nav [data-view=inbox]');
  const conflicts=page.locator('#mail-list .mail-row').filter({hasText:'待分配'});
  await conflicts.first().waitFor();
  assert.equal(await conflicts.count(),1);
  assert.equal(await page.locator('#mail-list [data-section=mine] button').count(),1);
  await conflicts.first().click();await page.click('#mail-detail [data-op=teamResolve]');
  await page.waitForSelector('#team-resolve');
  assert.equal(await page.locator('#team-resolve input:enabled').count(),2);
  assert.ok(await page.isDisabled('#team-confirm'));
  await page.check('#team-resolve input[value="'+role+'"]');
  assert.equal(await page.getAttribute('#team-resolve input:checked','data-provider'),'codex');
  await fit('conflict','#panel');
  const resolution=page.waitForRequest(r=>r.url()===url+'api/workspace'&&r.postDataJSON()?.action==='resolve');
  await page.click('#team-confirm');
  assert.equal((await resolution).postDataJSON().provider,'codex');
  await page.waitForSelector('#panel',{state:'hidden'});
  const approval=page.locator('#mail-list .mail-row').filter({hasText:'待授权'});
  await approval.first().waitFor();
  assert.equal((await progress()).job.link.roleId,role);
  await page.selectOption('#mail-role','default');await approval.first().waitFor({state:'hidden'});
  await page.selectOption('#mail-role',role);await approval.first().click();
  await page.click('#mail-detail [data-op=mailReview]');
  await ready(page,role);
  await page.waitForFunction(()=>document.activeElement?.classList.contains('secretary-request'));
  await page.locator('#secretary-requests button').filter({hasText:'允许本次'}).click();
  await page.getByText('已发往站内信。',{exact:true}).first().waitFor();
  const skipped=await page.evaluate(({id,subscriptionId})=>ws('deliveryCheck',{id,subscriptionId,revision:config.revision}),
    {id:conflict.id,subscriptionId:extra.id});
  assert.equal(skipped.result,'notSelected');
  assert.ok(!skipped.letters&&!skipped.job);
  await settings(page);await page.click('nav [data-view=subscriptions]');
  await page.click('[data-op=checkSub][data-key="'+extra.id+'"]');
  await page.locator('.delivery-check').getByText('命中这条订阅，本次未选用',{exact:true}).waitFor();
  assert.equal(await page.locator('.delivery-check:visible [data-op=mailLink]').count(),0);
  await page.click('nav [data-view=inbox]');
  await page.locator('#mail-list .mail-row').filter({hasText:'事件通知'}).first().click();
  await page.locator('#mail-detail').getByText(hit.data.text,{exact:true}).first().waitFor();
  await fit('inbox','#view-inbox');
  await switchRole(page,'default',first);
  await page.click('nav [data-view=inbox]');
  await page.locator('#mail-list .mail-row').filter({hasText:'事件通知'}).first().click();
  await page.click('#mail-detail [data-op=checkEvent]');
  await ready(page,role);
  await page.locator('#panel .delivery-check').getByText('已送达你的站内信',{exact:true}).waitFor();
  await page.click('#panel [data-close=panel]');
  // 在两次派单之间移交订阅，既有记录留给原秘书，失效候选不能再接单。
  const dismissed=await arrive(hit);
  assert.equal(dismissed.state,'held');
  await settings(page);await page.click('nav [data-view=subscriptions]');
  await assign(sub.id,'default');
  await page.click('nav [data-view=inbox]');
  await conflicts.first().click();
  await page.click('#mail-detail [data-op=teamResolve]');
  assert.ok(await page.isDisabled('#team-resolve input[value="'+role+'"]'));
  await page.click('#team-ignore');
  await page.waitForSelector('#panel',{state:'hidden'});
  await conflicts.first().waitFor({state:'hidden'});
  const ignored=await page.evaluate(id=>ws('trace',{id}),dismissed.id);
  assert.equal(ignored.event.state,'dismissed');
  assert.ok(!ignored.event.roleConflict);
  await page.locator('#mail-list .mail-row').filter({hasText:'事件通知'}).first().click();
  await page.locator('#mail-detail .mail-hint').filter({hasText:'仍由第二位秘书'}).waitFor();
  // 添加本机模型 API，按当前秘书单独使用。模型替身真实调用试配工具，方案需本人确认。
  await page.click('nav [data-view=secretary-chat]');
  await page.click('#first-flag');
  await page.click('#assistant-menu [data-model-open]');
  await page.selectOption('#model-service','custom');
  await page.fill('#model-custom','fixture');
  await page.fill('#model-base','http://127.0.0.1:'+port+'/v1');
  await page.fill('#model-secret','browser-fixture-only');
  await page.click('#model-test');await page.click('#model-save:enabled');
  await page.waitForFunction(()=>conversation.provider.startsWith('api_')&&!connections.busy()&&firstUse.mode()==='ready');
  await message(page,'每周五下午四点半提醒我写周报，只发站内信。');
  await page.waitForSelector('#setup-review [data-op=setupApply]');
  assert.match(await page.innerText('#setup-review'),/负责秘书 · 第二位秘书/);
  assert.equal(await page.evaluate(()=>config.subscriptions.length),saved.subscriptions.length);
  await page.click('#setup-review [data-op=setupApply]');
  await page.waitForFunction(n=>!setupBusy&&config.subscriptions.length>n,saved.subscriptions.length);
  const updated=await (await ctx.request.get(url+'api/config')).json();
  const added=updated.subscriptions.filter(s=>!saved.subscriptions.some(old=>old.id===s.id));
  assert.ok(added.length&&added.every(s=>updated.team.assignments[s.id]===role));
  assert.ok(!updated.team.assignments[sub.id]&&!updated.team.assignments[extra.id]);
  assert.equal(await other.evaluate(()=>conversation.provider),'codex');
  await relatedOrigin(url,role,conflict.id,legacy.id);
  await restorePreview(role,extra);
  assert.equal((await arrive(hit)).state,'unmatched');
  assert.equal(staleManual,1);
  assert.deepEqual(errors,[]);
  console.log('多秘书 · 三标签和草稿、三个助手、移交后核对、关联链路、配置恢复与停用、分配与撤权、知识共享、窄屏和深色模式通过');
}
run().catch(async e=>{
  console.error(e,errors);
  if(page&&!page.isClosed()){
    console.error(await page.locator('#panel-error,#owner-error,#secretary-status-error,#toast,#team-issue').allTextContents());
    if(process.env.UI_OUTPUT)await page.screenshot({path:path.join(process.env.UI_OUTPUT,'team-failure.png')});
  }
  process.exitCode=1;
}).finally(stop);
