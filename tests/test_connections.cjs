'use strict';
const assert=require('node:assert/strict');

module.exports=async({url,page,ctx,snap,get,errors})=>{
  const requests=[],stops=[],dialogs=[];
  page.setDefaultTimeout(14000);
  page.on('request',r=>{
    if(r.url()!==url+'api/workspace')return;
    const data=r.postDataJSON();
    if(data.op==='ownerMessage')requests.push(data);
    if(data.op==='stop')stops.push(data);
  });
  page.on('dialog',async d=>{dialogs.push(d.message());await d.dismiss()});
  const waitFor=provider=>page.waitForFunction(id=>!secretaryLoading&&!sendingOwner&&secretaryHistoryLoaded&&
    !connections.busy()&&!firstUse.busy()&&conversation.provider===id&&!document.querySelector('#view-secretary-chat').hidden,provider);
  const fits=async()=>assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  const select=async(id)=>{
    await page.click('#first-flag');
    await page.click('#assistant-list [data-assistant="'+id+'"]:enabled');
    await waitFor(id);
    assert.equal(await page.isVisible('dialog[open]'),false);
    assert.deepEqual(dialogs,[]);
  };
  const send=async text=>{
    await page.fill('#owner-text',text);
    await page.click('#owner-send:enabled');
    await page.waitForFunction(()=>!sendingOwner&&!ownerText.value);
  };
  const row=i=>page.locator('[id="secretary-turn-'+i+'"]');
  const stop=id=>page.locator('[data-interrupt="'+id+'"]:enabled');
  await page.goto(url);await waitFor('codex');
  await page.waitForFunction(()=>firstUse.mode()==='chatgpt');
  const original=await get('config');
  // 另一个助手在别的页面等授权。当前助手应很快可用，检测不能通知对方取消授权。
  let release;
  const stalled=new Promise(resolve=>{release=resolve});
  const access=url+'api/secretary/first-use';
  await page.route(access,async route=>{
    const data=route.request().postDataJSON();
    if(data.provider!=='codebuddy')return route.continue();
    if(data.action==='check')return route.fulfill({json:{phase:'authorizing',attempt:'example'}});
    assert.equal(data.action,'status');
    await stalled;
    return route.fulfill({json:{phase:'ready',attempt:'example'}});
  });
  await page.evaluate(()=>{firstUse.refresh()});
  await page.fill('#owner-text','草稿不发送');
  await page.waitForSelector('#owner-send:enabled',{timeout:6500});
  assert.ok(await page.evaluate(()=>firstUse.detecting()));
  assert.equal(requests.length,0);
  release();
  await page.waitForFunction(()=>!firstUse.detecting());
  await page.unroute(access);
  await page.fill('#owner-text','Codex 专用草稿');
  await page.click('#first-flag');await page.click('#chat-settings');
  await page.waitForSelector('#conversation-select:enabled');
  assert.equal(await page.locator('#conversation-choices button').count(),2);
  await page.click('#conversation-choices [data-assistant=codebuddy]');
  await snap('connections');
  const other=await ctx.newPage();
  other.on('pageerror',error=>errors.push(error.message));
  await other.goto(url);
  await other.waitForFunction(()=>secretaryHistoryLoaded&&!firstUse.busy()&&firstUse.mode()==='chatgpt');
  await other.fill('#owner-text','另一个标签页的私有草稿');
  await page.click('#conversation-select');await waitFor('codebuddy');
  await other.waitForFunction(()=>conversation.provider==='codebuddy');
  assert.equal(await other.inputValue('#owner-text'),'另一个标签页的私有草稿');
  const warned=other.waitForEvent('dialog',{timeout:6000}).then(async d=>{
    assert.match(d.message(),/当前助手已变化/);await d.dismiss();
  });
  await Promise.all([warned,other.click('#owner-send:enabled')]);
  await other.close();
  assert.equal(await page.inputValue('#owner-text'),'Codex 专用草稿');
  assert.equal(requests.length,0);
  assert.equal(await page.innerText('#start-caption'),'当前使用 CodeBuddy，右上角可切换');
  await page.click('#chat-capabilities');
  assert.match(await page.innerText('#chat-scope'),/仅支持文字对话/);
  assert.deepEqual(await get('config'),original);
  await send('帮我把这段纪要整理成待办。小林周三交初稿，小周周五核对数据。');
  await row('codebuddy:1').locator('.chat-answer').waitFor();
  assert.equal(requests[0].enable,false);assert.equal(requests[0].connection,undefined);
  assert.ok(requests[0].selection.startsWith('codebuddy:'));
  assert.equal(await row('codebuddy:1').locator('[data-runtime]').count(),0);
  await snap('buddy-first-response');
  await page.fill('#owner-text','换个说法');
  await select('codex');
  assert.equal(await page.inputValue('#owner-text'),'换个说法');
  await page.click('[data-quote]');
  assert.match(await page.inputValue('#owner-text'),/小林/);
  assert.equal(requests.length,1);
  assert.equal((await get('secretary/history')).items.length,0);
  await page.fill('#owner-text','');
  await select('codebuddy');await page.reload();await waitFor('codebuddy');
  await send('改成一句话');
  await row('codebuddy:2').locator('.chat-answer').waitFor();
  assert.match(await row('codebuddy:2').innerText(),/上次对话/);
  assert.deepEqual(await get('config'),original);
  await select('codex');
  await send('请帮我整理本周进展，写成一份简报。');
  await stop('codex').waitFor();
  await page.fill('#owner-text','停止测试');
  await select('codebuddy');
  assert.equal(stops.length,0);assert.equal(requests.length,3);
  assert.equal(await page.inputValue('#owner-text'),'停止测试');
  assert.ok(await stop('codex').isVisible());
  assert.match(await row(1).innerText(),/后台处理中/);
  assert.equal(await page.isVisible('#owner-steer'),false);
  await snap('background');
  await send('停止测试');
  await stop('codebuddy').waitFor();
  assert.equal(await page.locator('#owner-runs button').count(),2);
  await page.evaluate(()=>scrollTo(0,document.documentElement.scrollHeight));
  assert.ok((await page.locator('#first-flag').boundingBox()).y>=0);
  assert.equal(await page.locator('.owner-turn [data-op=stop]').count(),0);
  await snap('concurrent');
  for(const width of [390,320]){
    await page.setViewportSize({width,height:780});
    await fits();
    await snap('concurrent-'+width);
  }
  await stop('codex').click();
  await row(1).getByText('已停止',{exact:true}).first().waitFor();
  assert.equal(stops[0].provider,'codex');
  assert.ok(await stop('codebuddy').isVisible());
  await select('codex');
  await stop('codebuddy').click();
  await row('codebuddy:3').getByText('已停止',{exact:true}).first().waitFor();
  assert.equal(stops[1].provider,'codebuddy');
  assert.equal(await page.locator('#secretary-jobs article').count(),4);
  assert.deepEqual(dialogs,[]);
  assert.equal(requests.length,4);
  // 模拟服务已完成检测，页面 5.2 秒后才收到 ready。服务端的一次性结果此时已过期。
  await page.evaluate(async()=>{
    const original=window.fetch;
    window.fetch=async (path,init)=>{
      const response=await original(path,init);
      if(path==='/api/secretary/first-use'&&JSON.parse(init.body).provider==='codebuddy'&&
          (await response.clone().json()).phase==='ready')await new Promise(resolve=>setTimeout(resolve,5200));
      return response;
    };
    try{await firstUse.refresh()}finally{window.fetch=original}
  });
  // 工作台收到重新检测的指示后，等待时能随时选回原助手。
  const expired=page.waitForResponse(r=>{
    if(r.url()!==url+'api/workspace')return false;
    const data=r.request().postDataJSON();
    return data.op==='connections'&&data.action==='select'&&data.provider==='codebuddy';
  });
  let finish;
  const checking=new Promise(resolve=>{finish=resolve});
  await page.route(access,async route=>{
    const data=route.request().postDataJSON();
    if(data.action==='check'&&data.provider==='codebuddy')await checking;
    return route.continue();
  });
  await page.click('#first-flag');
  await page.click('#assistant-list [data-assistant=codebuddy]');
  assert.equal((await (await expired).json()).recheck,true);
  await page.waitForSelector('#conversation-name:has-text("CodeBuddy 连接中")');
  await fits();
  await page.click('#first-flag');
  await page.click('#assistant-list [data-assistant=codex]');
  await waitFor('codex');
  finish();
  await page.waitForFunction(()=>!firstUse.detecting());
  await page.unroute(access);
  assert.equal((await get('secretary/status?scope=conversation')).conversation.provider,'codex');
  assert.equal((await get('config')).revision,original.revision+1);
  assert.equal((await get('secretary/status')).threadId,'test-thread');
  await page.reload();await waitFor('codex');
  await row('codebuddy:1').locator('.chat-answer').waitFor();
  assert.equal(await page.locator('#secretary-jobs article').count(),4);
  console.log('助手切换、两页保护、主动引用、独立历史、双任务精确中断和窄屏通过');
};

module.exports.recovery=async({url,page,get,unsent})=>{
  const sent=[],steering=[],dialogs=[];
  page.setDefaultTimeout(14000);
  page.on('request',r=>{
    if(r.url()!==url+'api/workspace')return;
    const payload=r.postDataJSON();
    if(payload.op==='ownerMessage')sent.push(payload);
    if(payload.op==='steerTurn')steering.push(payload);
  });
  page.on('dialog',async d=>{
    dialogs.push(d.message());
    if(unsent&&d.message().includes('确认按当前设置重试'))await d.accept();else await d.dismiss();
  });
  const idle=()=>page.waitForFunction(()=>!secretaryLoading&&!connections.busy()&&!sendingOwner&&!firstUse.busy());
  const select=async id=>{
    await page.click('#first-flag');
    await page.click('#assistant-list [data-assistant="'+id+'"]:enabled');
    await page.waitForFunction(k=>conversation.provider===k,id);
    await idle();
  };
  const hold='请帮我整理本周进展，写成一份简报。';
  const send=async text=>{
    await page.fill('#owner-text',text);
    await page.click('#owner-send:enabled');
    await idle();
  };
  await page.goto(url);
  await page.waitForFunction(()=>firstUse.mode()==='chatgpt');
  await select('codebuddy');
  await page.evaluate(unsent=>{
    const original=window.fetch;
    window.fetch=async (path,init)=>{
      if(unsent&&path==='/api/workspace'&&JSON.parse(init.body).op==='ownerMessage'){
        window.fetch=original;window.beforeSend=JSON.parse(init.body);
        throw new TypeError('请求未到达服务');
      }
      const response=await original(path,init);
      if(path==='/api/workspace'&&JSON.parse(init.body).op==='ownerMessage'&&response.ok){
        window.fetch=original;
        throw new TypeError('模拟断线');
      }
      return response;
    };
  },unsent);
  await send('核对一条回执');
  await page.waitForSelector('#owner-receipt');
  if(unsent){
    await page.fill('#owner-text','新普通草稿');
    await select('codex');
    assert.equal(await page.inputValue('#owner-text'),'新普通草稿');
    await select('codebuddy');
    await page.fill('#owner-text','');
    await select('codex');
    await page.fill('#owner-text','另一条普通草稿');
    await select('codebuddy');
    assert.equal(await page.inputValue('#owner-text'),'另一条普通草稿');
    await page.fill('#owner-text','核对一条回执');
    await page.waitForSelector('#owner-receipt');
  }
  await select('codex');
  assert.equal(await page.inputValue('#owner-text'),'');
  await send(hold);
  await page.waitForSelector('[data-interrupt=codex]:enabled');
  assert.equal((await get('config')).revision,2);
  await select('codebuddy');
  assert.equal(await page.inputValue('#owner-text'),'核对一条回执');
  if(unsent){
    await page.click('#owner-receipt');
    await page.waitForSelector('#owner-error:has-text("未查到这条消息入队")');
    assert.equal((await get('secretary/history?provider=codebuddy')).items.length,0);
  }
  await page.click('#owner-send:enabled');
  await idle();
  if(unsent){
    assert.match(dialogs.pop(),/确认按当前设置重试/);
    const original=await page.evaluate(()=>window.beforeSend);
    assert.equal(original.requestKey,sent.at(-1).requestKey);
    assert.equal(original.revision,1);
    assert.equal(sent.at(-1).revision,2);
  }else assert.equal(sent[0].requestKey,sent[2].requestKey);
  assert.equal((await get('secretary/history?provider=codebuddy')).items.length,1);
  assert.equal(await page.inputValue('#owner-text'),'');
  await select('codex');
  const original=(await get('secretary/status')).activeTurn.turnId;
  await send(hold);
  await page.fill('#owner-text','只保留三点');
  await select('codebuddy');
  await page.click('[data-interrupt=codex]:enabled');
  await page.waitForFunction(turn=>document.querySelector('#secretary-turn-1').innerText.includes('已停止')&&
    document.querySelector('#secretary-turn-2').innerText.includes('后台处理中'),original);
  await select('codex');
  await page.waitForFunction(turn=>ownerTurn?.turnId&&ownerTurn.turnId!==turn,original);
  assert.equal(await page.inputValue('#owner-text'),'只保留三点');
  assert.deepEqual(dialogs,[]);
  await page.click('#owner-steer:enabled');
  assert.match(dialogs[0],/原轮次已结束/);
  assert.equal(steering.length,0);
  await page.click('[data-interrupt=codex]:enabled');
  await page.waitForFunction(()=>document.querySelector('#secretary-turn-2').innerText.includes('已停止'));
  console.log('跨助手丢回执重试、原轮次草稿保护通过');
};
