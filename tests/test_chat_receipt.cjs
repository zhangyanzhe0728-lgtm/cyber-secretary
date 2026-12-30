'use strict';
// node tests/test_start.cjs --chat-receipt [--model-api]
// 临时工作台，模拟助手。只在浏览器拦截一次请求或响应，使用真实队列和只读回执。
const assert=require('node:assert/strict');

module.exports=async({url,page,snap,get,modelPort})=>{
  page.setDefaultTimeout(25000);
  const sent=[],checks=[],field=page.locator('#owner-text'),hold='请帮我整理本周进展，写成一份简报。';
  page.on('request',r=>{
    if(r.url()!==url+'api/workspace')return;
    const data=r.postDataJSON();
    if(['ownerMessage','steerTurn'].includes(data.op))sent.push(data);
    if(data.op==='ownerReceipt')checks.push(data);
  });
  let leave=false;
  page.on('dialog',dialog=>dialog.type()==='beforeunload'||leave?dialog.accept():dialog.dismiss());
  await page.addInitScript(()=>{window.storageAtLoad=JSON.stringify(sessionStorage)});
  const ready=()=>page.waitForFunction(()=>secretaryHistoryLoaded&&!secretaryLoading&&!sendingOwner&&
    !checkingReceipt&&!connections.busy()&&!firstUse.busy()&&firstUse.ready(connections.current()));
  const send=async(text,button='owner-send')=>{
    await field.fill(text);await page.click('#'+button+':enabled');
    await page.waitForFunction(()=>!sendingOwner);
  };
  const fault=({op='ownerMessage',before=false}={})=>page.evaluate(({op,before})=>{
    const original=window.fetch;
    window.fetch=async(path,init)=>{
      if(path!=='/api/workspace'||JSON.parse(init.body).op!==op)return original(path,init);
      window.fetch=original;
      window.faultKey=JSON.parse(init.body).requestKey;
      if(!before){
        const response=await original(path,init);
        if(!response.ok)return response;
      }
      throw new TypeError('模拟连接中断');
    };
  },{op,before});
  const check=async(finished=true)=>{
    const before=sent.length,n=checks.length;
    await page.click('#owner-receipt:enabled');
    await page.waitForFunction(()=>!checkingReceipt);
    assert.equal(checks.length,n+1);
    assert.deepEqual(checks.at(-1),{op:'ownerReceipt',requestKey:await page.evaluate(()=>window.faultKey)});
    assert.equal(sent.length,before);
    assert.equal(await page.isVisible('#owner-pending'),!finished);
  };
  const blocked=()=>page.evaluate(()=>!window.dispatchEvent(new Event('beforeunload',{cancelable:true})));
  const first=async body=>{
    await fault();
    await send(body);
    await page.waitForSelector('#owner-receipt');
    await field.fill('编辑中的第二件事');
    assert.ok(await blocked());
    assert.ok(await page.isDisabled('#owner-send'));
    await check();
    assert.equal(await field.inputValue(),'编辑中的第二件事');
    await field.fill('');
    assert.ok(!await blocked());
    assert.equal(sent.length,1);
  };
  await page.goto(url);
  if(modelPort){
    await page.click('#assistant-start [data-model-open]');
    await page.selectOption('#model-service','custom');
    await page.fill('#model-custom','fixture');
    await page.fill('#model-base','http://127.0.0.1:'+modelPort+'/v1');
    await page.fill('#model-secret','browser-fixture-only');await page.click('#model-test');
    await page.click('#model-save:enabled');
    await page.waitForFunction(()=>conversation.provider.startsWith('api_')&&firstUse.mode()==='ready');
    await ready();await first('每周五下午四点半提醒我写周报，只发站内信。');
    await page.locator('#setup-review [data-op=setupApply]').waitFor();
    assert.equal((await get('config')).subscriptions.length,1);
    console.log('模型 API 回执只读，保留新稿和待确认方案通过');
    return;
  }
  const pick=async id=>{
    await page.click('#first-flag');await page.click('#assistant-list [data-assistant="'+id+'"]:enabled');
    await page.waitForFunction(id=>conversation.provider===id,id);await ready();
  };
  await ready();await first('整理一份待办');
  // 改写后又手工输入相同正文，不能把新稿当作待核对的旧稿清除。
  await fault();await send('同文也可以是新稿');
  await page.waitForFunction(()=>[...secretaryMessages.values()].some(
    job=>job.event.data.text==='同文也可以是新稿'&&job.status==='completed'));
  await page.evaluate(()=>{
    const original=window.fetch;
    window.fetch=async(path,init)=>{
      const response=await original(path,init);
      if(path==='/api/workspace'&&JSON.parse(init.body).op==='ownerReceipt'){
        window.fetch=original;
        await new Promise(resolve=>{window.resumeCheck=resolve});
        // 保留真实任务状态，仅模拟收件记录的入队回执写回中断。
        return Response.json({...await response.json(),state:'pending'},{headers:response.headers});
      }
      return response;
    };
  });
  const checking=check();
  await page.waitForFunction(()=>!!window.resumeCheck);
  await field.fill('');await field.fill('同文也可以是新稿');
  assert.ok(await page.isDisabled('#owner-send'));
  await page.evaluate(()=>window.resumeCheck());await checking;
  const message=await page.textContent('#toast');
  assert.match(message,/已接收.*本轮已结束.*待确认/);
  assert.doesNotMatch(message,/已完成/);
  assert.equal(await field.inputValue(),'同文也可以是新稿');
  await field.fill('');
  // 优先消息的入队回执丢失，积压消失后仍然有独立的核对入口。
  await send(hold);await page.waitForSelector('#owner-steer');
  await send('等一下整理记录。');await page.waitForSelector('#owner-priority');
  await fault();await send('优先核对数据。','owner-priority');
  const priority=sent.at(-1);
  assert.ok(priority.priority);
  await page.click('[data-interrupt=codex]:enabled');
  await page.waitForFunction(()=>!ownerTurn&&!ownerBacklog&&!connections.running());
  await field.fill('');
  assert.match(await page.innerText('#owner-pending-title'),/优先消息/);
  assert.ok(await blocked());
  for(const width of [320,390,1280]){
    await page.setViewportSize({width,height:760});
    await page.locator('#owner-pending').evaluate(b=>b.scrollIntoView({block:'center'}));
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1&&
      [...document.querySelectorAll('#owner-pending button:not([hidden]),#owner-text')].every(b=>{
        const box=b.getBoundingClientRect();
        return box.left>=0&&box.right<=innerWidth+1&&box.top>=0&&box.bottom<=innerHeight+1;
      })));
    if(width!==390)await snap('receipt-'+width);
  }
  await field.fill('保留优先消息后的新稿');await check();
  assert.equal(await field.inputValue(),'保留优先消息后的新稿');
  assert.equal(sent.filter(p=>p.priority).length,1);
  // 尚未到达服务端的优先请求，队列已经清空时仍须沿用原标识和优先级。
  await send(hold);await page.waitForSelector('#owner-steer');
  await send('等候提交。');await page.waitForSelector('#owner-priority');
  await fault({before:true});await send('保持优先级。','owner-priority');
  await page.click('[data-interrupt=codex]:enabled');
  await page.waitForFunction(()=>!ownerTurn&&!ownerBacklog&&!connections.running());
  await check(false);
  assert.match(await page.innerText('#owner-send'),/重试优先消息/);
  await page.click('#owner-send');await ready();
  assert.equal(sent.at(-1).requestKey,await page.evaluate(()=>window.faultKey));
  assert.ok(sent.at(-1).priority);
  // 原轮次已结束的补充，只核对原生回执，不能重开任务。
  await send(hold);await page.waitForSelector('#owner-steer');
  await fault({op:'steerTurn'});await send('本轮只保留三点','owner-steer');
  await page.waitForSelector('.guidance');
  assert.ok(await page.isDisabled('#owner-send'));
  await check();
  assert.equal(await field.inputValue(),'');
  assert.equal(sent.filter(p=>p.op==='steerTurn').length,1);
  // 切到另一位助手后，回执仍准确指向原助手，不能清掉当前助手输入。
  await pick('codebuddy');await fault();await send('换助手后核对');
  await pick('codex');await field.fill('Codex 留在这里');
  assert.match(await page.innerText('#owner-pending-title'),/CodeBuddy/);
  await check();
  assert.equal(await field.inputValue(),'Codex 留在这里');
  await field.fill('');await pick('codebuddy');
  assert.equal(await field.inputValue(),'');
  // 受理前断线，刷新后仅有回执标识。查无记录不能默认为未发送或自动重试。
  await fault({before:true});await send('不能写入标签页的内容');
  const key=await page.evaluate(()=>window.faultKey);
  const count=sent.length;
  await page.reload();await ready();
  const storage=await page.evaluate(()=>storageAtLoad);
  assert.ok(storage.includes(key)&&!storage.includes('不能写入标签页的内容'));
  await page.evaluate(k=>{window.faultKey=k},key);
  assert.equal(await field.inputValue(),'');
  await field.fill('下一条草稿');await check(false);
  assert.match(await page.innerText('#owner-error'),/仍无法确认/);
  await page.click('#owner-forget');assert.ok(await page.isVisible('#owner-receipt'));
  leave=true;await page.click('#owner-forget');await page.locator('#owner-pending').waitFor({state:'hidden'});
  assert.equal(sent.length,count);
  assert.equal(await field.inputValue(),'下一条草稿');
  assert.ok(await blocked());
  assert.equal((await get('secretary/history?provider=codebuddy')).items.length,1);
  console.log('普通消息、优先队列清空、原生补充、跨助手、同文编辑、离开保护、刷新后只读核对与明确结束通过');
};
