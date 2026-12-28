'use strict';
const assert=require('node:assert/strict');
const plan=require('../examples/delivery.json');
module.exports=async({url,page,snap,get,errors})=>{
  const sub=plan.subscriptions[0],hit=plan.samples.find(s=>s.hits.includes(sub.id)).event;
  const miss=plan.samples.find(s=>!s.hits.length).event;
  const arrive=sample=>page.evaluate(({sourceId,data})=>
    ws('manualRequest',{sourceId,text:data.text,requestKey:crypto.randomUUID()}),sample);
  const open=async()=>{
    await require('./open_settings.cjs')(page);
    await page.click('nav [data-view=subscriptions]');
    await page.locator('#ss').selectOption(sub.match.sourceId);
    await page.locator('[data-op=checkSub][data-key="'+sub.id+'"][aria-expanded=false]').click();
  };
  const box=page.locator('#view-subscriptions .delivery-check:visible');
  const title=async text=>{
    try{await box.getByRole('heading',{name:text,exact:true}).waitFor()}
    catch(error){console.error(await box.allTextContents(),errors);throw error}
  };
  const refresh=()=>box.locator('[data-op=checkRefresh]').click();
  const fit=async(width,theme='light')=>{
    await page.setViewportSize({width,height:width<600?844:990});
    await page.emulateMedia({colorScheme:theme});
    await box.evaluate(el=>innerWidth<600?el.closest('article').scrollIntoView({block:'center'}):scrollTo(0,0));
    await page.waitForFunction(()=>document.documentElement.scrollWidth<=innerWidth+1);
    assert.ok(await box.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  };
  await page.goto(url);
  const object={keywords:'foo',pattern:'用户字段',kind:'example'};
  const description=await page.evaluate(value=>matchDescription('data.raw.metadata',value),object);
  assert.deepEqual(JSON.parse(description.text),object);
  assert.equal(description.how,'等于');
  const config=await get('config');
  await open();
  await title('这段时间没查到接收记录');
  await box.locator('[data-period]').selectOption('1');
  await title('这段时间没查到接收记录');
  assert.equal((await arrive(miss)).state,'unmatched');
  await refresh();
  await title('已收到，但没有匹配这条订阅');
  await box.locator('.check-conditions summary').click();
  assert.ok((await box.innerText()).includes(sub.match['data.text']));
  assert.ok(!(await box.innerText()).includes(miss.data.text));
  await fit(1366);
  await snap('delivery-miss');
  assert.equal((await arrive(hit)).state,'queued');
  const deadline=Date.now()+12000;
  while(true){
    const status=await page.evaluate(id=>ws('deliveryCheck',{subscriptionId:id,revision:config.revision}),sub.id);
    if(status.result==='authorize')break;
    assert.ok(Date.now()<deadline,JSON.stringify(status));
    await new Promise(resolve=>setTimeout(resolve,100));
  }
  await refresh();
  await title('正在等你确认');
  assert.equal(await box.locator('[data-event] option').count(),2);
  await box.locator('[data-event]').selectOption({index:1});
  await title('已收到，但没有匹配这条订阅');
  // 展开列表后又收到新消息。点旧列表第一项仍需核对用户看到的那一条。
  assert.equal((await arrive(miss)).state,'unmatched');
  await refresh();
  await title('已收到，但没有匹配这条订阅');
  await box.locator('[data-event]').selectOption({index:0});
  await title('正在等你确认');
  await fit(375,'dark');
  assert.ok(await box.locator('[data-event]').evaluate(el=>el.offsetWidth>el.closest('.delivery-check').clientWidth-4));
  await snap('delivery-phone');
  await fit(1366);
  await snap('delivery');
  await box.locator('[data-op=checkJob]').click();
  await page.waitForFunction(()=>document.activeElement?.classList.contains('secretary-request'));
  await page.locator('#secretary-requests button').filter({hasText:'允许本次'}).click();
  await page.waitForSelector('.chat-answer');
  await page.locator('#view-secretary-chat [data-op=checkEvent]').first().click();
  const modal=page.locator('#panel .delivery-check');
  await modal.getByText('已送达你的站内信',{exact:true}).waitFor();
  await modal.locator('[data-op=mailLink]').click();
  const mail=page.locator('#mail-detail');
  await mail.getByText(hit.data.text,{exact:true}).first().waitFor();
  await mail.locator('[data-op=checkEvent]').click();
  await modal.getByText('已送达你的站内信',{exact:true}).waitFor();
  await modal.locator('.check-records summary').click();
  assert.match(await modal.innerText(),/已写入站内信/);
  await modal.locator('[data-op=checkOrigin]').click();
  await title('已送达你的站内信');
  assert.equal(await box.locator('.check-quote').innerText(),hit.data.text);
  await box.locator('[data-op=checkLatest]').click();
  await title('已收到，但没有匹配这条订阅');
  await box.locator('[data-event]').selectOption({index:1});
  await title('已送达你的站内信');
  assert.equal((await get('config')).revision,config.revision);
  // 左页的默认记录在右页已获批。点击旧入口不能把新消息当作刚核对的消息。
  const previous=await arrive(hit);
  const check=id=>page.evaluate(id=>ws('deliveryCheck',{id}),id);
  const waitStatus=async(id,result)=>{
    const end=Date.now()+15000;
    while((await check(id)).result!==result){
      assert.ok(Date.now()<end,result);
      await new Promise(resolve=>setTimeout(resolve,100));
    }
  };
  await waitStatus(previous.id,'authorize');
  await box.locator('[data-op=checkLatest]').click();
  await title('正在等你确认');
  const other=await page.context().newPage();
  try{
    await other.goto(url);
    await other.locator('#secretary-requests button').filter({hasText:'允许本次'}).click();
    await waitStatus(previous.id,'inbox');
  }finally{await other.close()}
  const pending=await arrive(hit);
  await waitStatus(pending.id,'authorize');
  await box.locator('[data-op=checkJob]').click();
  await title('已送达你的站内信');
  assert.equal(await box.locator('[data-event]').inputValue(),previous.id);
  assert.equal((await check(pending.id)).result,'authorize');
  await box.locator('[data-op=checkLatest]').click();
  await title('正在等你确认');
  assert.equal(await box.locator('[data-event]').inputValue(),pending.id);
  // 另一个待确认请求排在历史首页之外。只打开原请求，不批准，不跳到最新一条。
  for(let i=0;i<31;i++)await arrive(hit);
  await page.reload();
  await open();
  await box.locator('[data-op=checkOlder]').click();
  await box.locator('[data-event]').selectOption(pending.id);
  await title('正在等你确认');
  await box.locator('[data-op=checkJob]').click();
  await page.waitForFunction(()=>document.activeElement?.classList.contains('secretary-request'));
  assert.equal((await page.evaluate(id=>ws('deliveryCheck',{id}),pending.id)).result,'authorize');
  assert.deepEqual(errors,[]);
  console.log('通过 · 配置样本、无记录、未匹配、切换记录、回原会话审批与原信核对');
};
