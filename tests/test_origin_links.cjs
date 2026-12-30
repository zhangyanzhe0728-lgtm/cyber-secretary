'use strict';
// node tests/test_start.cjs --origin-links。复用真实临时工作台和本机模拟助手，不发送外部消息。
const assert=require('node:assert/strict');
const plan=require('../examples/delivery.json');
const mockReply=require('./fixture_response.cjs');

module.exports=async({url,page,snap,get,errors})=>{
  page.setDefaultTimeout(15000);
  page.setDefaultNavigationTimeout(60000);
  const editor=page.context().request;
  const save=async doc=>{
    const response=await editor.post(url+'api/config',{headers:{'X-Event-Config':'1'},data:doc});
    assert.ok(response.ok(),await response.text());
  };
  const seed=await get('config'),id=plan.subscriptions[0].id;
  // 同名、同来源和同事件类型。仅原规则命中，列表顺序不能决定点击后的选择。
  const other=structuredClone(seed.subscriptions.find(s=>s.id===id));
  other.id='test-draft';
  other.match['data.text']='另一份通知';
  seed.subscriptions.unshift(other);
  await save(seed);
  await page.goto(url);
  await page.waitForFunction(()=>team.current()&&secretaryHistoryLoaded&&!firstUse.detecting());
  const hit=plan.samples.find(s=>s.hits.includes(id)).event;
  const sent=await page.evaluate(event=>ws('manualRequest',{sourceId:event.sourceId,text:event.data.text,
    revision:config.revision,requestKey:crypto.randomUUID()}),hit);
  assert.deepEqual(sent.matches,[id]);
  await page.locator('#secretary-requests button').filter({hasText:'允许本次'}).click();
  await page.getByText('已发往站内信。',{exact:true}).first().waitFor();
  const letters=await page.evaluate(async()=>(await ws('inbox',{action:'list'})).items);
  const notice=letters.find(m=>m.originEventId===sent.id);
  const draft=letters.find(m=>m.originSubscriptionId===other.id);
  assert.ok(notice&&draft);
  const open=m=>page.locator('#mail-list [data-key="'+m.id+'"]').click();
  const origin=page.locator('#mail-detail [data-op=mailSource]');
  const focused=page.locator('#subscription-list article[aria-current=true]');
  const back=page.locator('#sub-filter [data-op=backSub]');
  const changed=async reason=>{
    await page.evaluate(()=>team.refresh(true));
    assert.equal(await page.locator('#subscription-list [data-linked-sub],#subscription-list [data-op=editSub]').count(),0);
    assert.match(await page.innerText('#sub-filter'),reason);
  };
  const refused=async reason=>{
    await origin.click();
    await page.locator('#mail-detail [data-op=mailSource]:enabled').waitFor();
    await page.locator('#toast').filter({hasText:reason}).waitFor();
    assert.ok(await page.isVisible('#view-inbox'));
  };
  const focus=async expected=>{
    await origin.click();
    await focused.waitFor();
    assert.equal(await focused.getAttribute('data-linked-sub'),expected);
    assert.equal(await page.locator('#subscription-list article').count(),1);
    assert.equal(await page.evaluate(()=>document.activeElement.dataset.linkedSub),expected);
    assert.match(await back.innerText(),/返回原信/);
  };
  await page.click('nav [data-view=inbox]');
  await open(notice);
  await page.locator('#mail-detail [data-key="'+id+'"]').waitFor();
  await focus(id);
  await snap('origin-exact');
  // 另一页只改订阅，分工不变。不得让已打开的页面继续操作被删除的规则。
  const initial=await get('config'),rule=initial.subscriptions.find(s=>s.id===id);
  initial.subscriptions=initial.subscriptions.filter(s=>s.id!==id);
  await save(initial);
  await changed(/原订阅已删除/);
  await back.click();
  await page.locator('#mail-detail [data-key="'+id+'"]').waitFor();
  // 重用原标识和名称，但来源已改变。原信仍须以收件时的实际来源为准。
  const replaced=await get('config');
  replaced.sources.push({id:'different-source',kind:'manual',name:'另一来源',config:{}});
  replaced.subscriptions.push({...rule,match:{...rule.match,sourceId:'different-source'}});
  await save(replaced);
  await refused('原订阅的来源或事件已变化');
  const restored=await get('config');
  restored.subscriptions=restored.subscriptions.map(s=>s.id===id?rule:s);
  await save(restored);
  await focus(id);
  // 保留本页配置草稿。发现版本差异后先撤下过期入口，不能用远端配置替换草稿。
  await focused.locator('[data-op=editSub]').click();
  await page.fill('#subname','尚未提交的订阅名称');
  await page.click('#wizard [data-op=keep]');
  const moved=await get('config');
  moved.subscriptions.find(s=>s.id===id).match.sourceId='different-source';
  await save(moved);
  await changed(/未保存的配置/);
  await page.click('#sub-filter [data-op=draft]');
  assert.equal(await page.inputValue('#subname'),'尚未提交的订阅名称');
  page.once('dialog',d=>d.accept());
  await page.click('#wizard [data-op=abandon]');
  await page.click('#sub-filter [data-op=refreshLinked]');
  await page.locator('#sub-filter').filter({hasText:'来源或事件已变化'}).waitFor();
  assert.equal(await focused.count(),0);
  await back.click();
  // 从另一封原信开始编辑。在同一封信之间来回切换不能丢失原稿，也不能后台提交。
  await open(draft);
  const input=page.locator('#mail-note'),text='这段反馈只留在原信输入框';
  await input.fill(text);
  await open(draft);
  assert.equal(await input.inputValue(),text);
  // 旧信夹具只写了正文，未写收件记录。即使有同标识订阅，也不能猜测原规则。
  await refused('无法核对原订阅');
  const event={id:draft.originEventId,source:other.match.sourceId,type:other.match.type,
    roleId:draft.roleId,revision:seed.revision+1,matches:[other.id]};
  const receipt={id:draft.id,subscription:other.id};
  // 仅为此旧信补充合成的只读核对响应。分工和下方的配置变更仍通过实际服务。
  await page.route(url+'api/workspace',route=>{
    const data=route.request().postDataJSON();
    return data.op==='deliveryCheck'&&data.id===draft.originEventId?
      mockReply(route,{status:200,json:{event,letters:[receipt]}}):route.fallback();
  });
  event.matches=[id];
  await refused('缺少可核对的记录');
  event.matches=[other.id];event.roleId='another';
  await refused('缺少可核对的记录');
  event.roleId=draft.roleId;event.type='inbox.responded';
  await refused('来源或事件已变化');
  event.type=other.match.type;
  await page.setViewportSize({width:360,height:780});
  await focus(other.id);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  await snap('origin-mobile');
  await back.click();
  assert.equal(await input.inputValue(),text);
  await page.evaluate(id=>actions.mailLink(id),draft.id);
  assert.equal(await input.inputValue(),text);
  const dialog=page.waitForEvent('dialog');
  const attempt=page.evaluate(id=>actions.mailLink(id),notice.id);
  const question=await dialog;
  assert.match(question.message(),/放弃尚未提交/);
  await question.dismiss();
  assert.equal(await attempt,false);
  assert.equal(await input.inputValue(),text);
  assert.ok(await page.evaluate(text=>![...Object.values(localStorage),...Object.values(sessionStorage)]
    .some(value=>value.includes(text)),text));
  await page.setViewportSize({width:1366,height:900});
  // 另一标签页改变分工，原信仍属于原秘书，禁止据新分工在旧信上操作新的规则。
  const admin=await page.context().newPage();
  await admin.goto(url);
  await admin.waitForFunction(()=>team.current()&&secretaryHistoryLoaded&&!firstUse.detecting());
  const assign=data=>admin.evaluate(async data=>ws('team',{revision:(await api('config')).revision,...data}),data);
  const {savedId,roles}=await assign({action:'save',roleId:'',automationProvider:'codex',name:'第二位秘书',
    instructions:'',paused:false});
  // 原秘书换执行助手不改变既有归属，也不能清掉原稿。
  const {name,instructions,paused}=roles.find(r=>r.id==='default');
  await assign({action:'save',roleId:'default',name,instructions,paused,automationProvider:'codebuddy'});
  await focus(other.id);
  await back.click();
  assert.equal(await input.inputValue(),text);
  await assign({action:'assign',roleId:savedId,subscriptionId:other.id,allow:true});
  await origin.click();
  await page.locator('#toast').filter({hasText:'负责秘书已变更'}).waitFor();
  assert.ok(await page.isVisible('#view-inbox'));
  assert.equal(await input.inputValue(),text);
  assert.equal(await page.evaluate(()=>roleSession.roleId),'default');
  await assign({action:'assign',roleId:'default',subscriptionId:other.id,allow:true});
  await focus(other.id);
  // 已打开后发生改派，重绘时不能继续展示原来的编辑入口。
  await assign({action:'assign',roleId:savedId,subscriptionId:other.id,allow:true});
  await changed(/负责秘书已变更/);
  await back.click();
  assert.equal(await input.inputValue(),text);
  await assign({action:'assign',roleId:'default',subscriptionId:other.id,allow:true});
  const doc=await get('config');
  doc.subscriptions=doc.subscriptions.filter(s=>s.id!==other.id);
  await save(doc);
  await origin.click();
  await page.locator('#toast').filter({hasText:'原订阅已删除'}).waitFor();
  assert.equal(await input.inputValue(),text);
  assert.ok(await page.isVisible('#view-inbox'));
  assert.equal((await page.evaluate(id=>ws('inbox',{action:'view',id}),draft.id)).replies.length,0);
  assert.deepEqual(errors,[]);
  console.log('原订阅定位通过，同名、缺记录、改源、配置与反馈草稿、窄屏、改派和删除均已核对。');
};

// --workflows 共享的真实双页回归。第二页提交后工作台更新同一封信，第一页仍在编辑第一版。
module.exports.feedbackInOtherTab=async({page,url,id,suggestion})=>{
  const second=await page.context().newPage();
  const current=()=>page.evaluate(id=>ws('inbox',{action:'view',id}),id);
  const input=page.locator('#mail-note'),row=page.locator('#mail-list [data-key="'+id+'"]');
  const version=()=>page.locator('[data-thread-version]').getAttribute('data-thread-version');
  const first=await version();
  try{
    await second.goto(url);
    await second.waitForFunction(()=>team.current()&&secretaryHistoryLoaded);
    await second.evaluate(id=>actions.mailLink(id),id);
    await second.fill('#mail-note','改到下午');
    await second.click('#mail-compose button[type=submit]');
    await second.locator('[data-thread-state=working]').waitFor();
  }finally{await second.close()}
  const next=await current();
  assert.notEqual(next.version,first);
  assert.equal(next.unread,true);
  await row.click();
  assert.equal(await page.evaluate(()=>document.activeElement.id),'mail-note');
  assert.equal(await input.inputValue(),suggestion);
  assert.equal(await version(),first);
  assert.equal((await current()).unread,true);
  // 在浏览器发出读取请求时尝试聚焦旧详情。列表行替换表明新一轮刷新已完成。
  const canFocus=()=>input.evaluate(el=>{el.focus();return el===document.activeElement});
  const focusDuringView=async button=>{
    let focused;
    const reading=r=>r.url()===url+'api/workspace'&&r.postDataJSON()?.action==='view'&&r.postDataJSON()?.id===id;
    const intercept=async route=>{
      if(reading(route.request()))focused=await canFocus();
      await route.fallback();
    };
    await page.route(url+'api/workspace',intercept);
    try{
      const previous=await row.elementHandle();
      await Promise.all([page.waitForResponse(r=>reading(r.request())),button.click()]);
      await page.waitForFunction(node=>!node.isConnected,previous);
      return focused;
    }finally{await page.unroute(url+'api/workspace',intercept)}
  };
  await input.fill('');
  // 让浏览器原样发送 open。只延后交付真实响应，覆盖已读但尚未展示新正文的间隔。
  await page.evaluate(id=>{
    const send=window.fetch;
    window.fetch=async(path,init)=>{
      const response=await send(path,init);
      const request=path==='/api/workspace'&&init?.body&&JSON.parse(init.body);
      if(request?.action==='open'&&request.id===id){
        window.fetch=send;
        await new Promise(resolve=>{window.resumeMailOpen=resolve});
      }
      return response;
    };
  },id);
  await row.click();
  await page.waitForFunction(()=>!!window.resumeMailOpen);
  try{
    assert.equal((await current()).unread,false);
    assert.equal(await version(),first);
    assert.equal(await canFocus(),false);
    assert.equal(await focusDuringView(page.locator('#view-inbox [data-op=mailRefresh]')),false);
  }finally{
    await page.evaluate(()=>{window.resumeMailOpen();delete window.resumeMailOpen});
  }
  await page.locator('[data-thread-version="'+next.version+'"]').waitFor();
  assert.equal(await page.locator('.mail-thread-body').innerText(),next.body);
  assert.equal((await current()).unread,false);
  // 第二版由反馈订阅写入。“原订阅”仍应定位首封信的规则，返回时展示最新正文。
  assert.notEqual(next.originEventId,next.latestEventId);
  await page.click('#mail-detail [data-op=mailSource]');
  assert.equal(await page.locator('#view-subscriptions:visible [aria-current=true][data-linked-sub]').getAttribute('data-linked-sub'),
    next.originSubscriptionId);
  // 同版只读刷新保住刚点入的输入框，首个按键不能丢失。
  assert.equal(await focusDuringView(page.locator('#sub-filter [data-op=backSub]')),true);
  await page.locator('#view-inbox:visible [data-thread-version="'+next.version+'"]').waitFor();
  await page.keyboard.type('XYZ');
  assert.equal(await input.inputValue(),'XYZ');
  await input.fill('');
};
