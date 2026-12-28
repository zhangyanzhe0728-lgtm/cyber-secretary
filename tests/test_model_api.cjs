'use strict';
// 使用隔离的工作台和本机 HTTP 样本服务。仅检测模型交互和系统凭据使用替身。
const assert=require('node:assert/strict');

module.exports=async({url,page,snap,get,errors,modelPort})=>{
  const key='browser-fixture-only';
  const base='http://127.0.0.1:'+modelPort+'/v1';
  const clicks=[];
  page.setDefaultTimeout(30000);
  page.on('dialog',dialog=>dialog.accept());
  page.on('request',req=>{
    if(req.method()!=='POST')return;
    const body=req.postDataJSON();
    if(req.url()===url+'api/model-api')clicks.push(body.action);
    if(JSON.stringify(body).includes(key))assert.ok(req.url()===url+'api/model-api'&&body.action==='test');
  });
  const state=async()=>(await get('secretary/status?scope=conversation')).conversation;
  const authorize=async()=>{
    await page.fill('#model-secret',key);
    await page.click('#model-test');
    await page.waitForSelector('#model-save:enabled');
    assert.equal(await page.inputValue('#model-secret'),'');
    assert.match(await page.innerText('#model-result'),/工具调用通过/);
    await page.click('#model-save');
    await page.waitForSelector('#model-dialog',{state:'hidden'});
  };
  try{
    await page.goto(url);
    await page.waitForSelector('#assistant-start [data-model-open]');
    await snap('api-first');
    await page.click('#assistant-start [data-model-open]');
    await page.waitForSelector('#model-service:enabled');
    assert.equal(await page.inputValue('#model-model'),'deepseek-flash');
    await snap('api-form');
    await page.fill('#model-secret',key);
    await page.selectOption('#model-service','bailian');
    assert.equal(await page.inputValue('#model-secret'),'');
    assert.equal(await page.inputValue('#model-model'),'qwen-plus');
    await page.selectOption('#model-service','custom');
    await page.fill('#model-custom','fixture');
    await page.fill('#model-base',base);
    for(const width of [390,320,1366]){
      await page.setViewportSize({width,height:width<400?720:900});
      assert.ok(await page.evaluate(()=>{
        const dialog=document.querySelector('#model-dialog');
        const box=dialog.getBoundingClientRect();
        return box.x>=0&&box.right<=innerWidth+1&&dialog.scrollWidth<=dialog.clientWidth+1;
      }));
      if(width===390)await snap('api-small');
    }
    await authorize();
    await page.waitForFunction(()=>conversation.provider.startsWith('api_')&&!connections.busy()&&firstUse.mode()==='ready');
    const first=await state();
    assert.equal(first.modelUsage.used,3);
    assert.equal((await get('config')).secretary.enabled,false);
    assert.equal(first.providers.length,3);
    assert.equal((await get('secretary/history?provider='+first.provider)).items.length,0);
    assert.equal(await page.innerText('#start-caption'),'当前使用 fixture');
    await page.fill('#owner-text','每周五下午四点半提醒我写周报，只发站内信。');
    await page.click('#first-flag');
    await page.click('#assistant-menu [data-model-open]');
    await page.waitForSelector('#model-service:enabled');
    await page.fill('#model-secret',key);
    await page.keyboard.press('Escape');
    assert.equal(await page.inputValue('#model-secret'),'');
    assert.match(await page.inputValue('#owner-text'),/周报/);
    await snap('api-draft');
    await page.click('#owner-send:enabled');
    await page.waitForSelector('#setup-review [data-op=setupApply]');
    const before=await get('config');
    assert.equal(before.automationProvider,first.provider);
    assert.equal(before.subscriptions.length,1);
    await snap('api-proposal');
    await page.click('#setup-review [data-op=setupApply]');
    let events;
    const deadline=Date.now()+45000;
    do{
      events=(await get('secretary/history')).items;
      if(events.length===2&&events.every(r=>r.status==='completed'))break;
      if(Date.now()>deadline)throw Error('自动任务未完成 '+JSON.stringify(events.map(r=>[r.status,r.error])));
      await new Promise(resolve=>setTimeout(resolve,450));
    }while(true);
    const sent=events[1].timeline.filter(s=>s.tool==='send_inbox_message');
    assert.deepEqual(sent.map(s=>s.result.status),['sent','existing']);
    assert.equal(sent[0].result.messageId,sent[1].result.messageId);
    await page.click('nav [data-view=inbox]');
    await page.click('#mail-list [data-op=mailOpen]');
    await page.waitForSelector('#mail-detail:has-text("请整理本周进展")');
    assert.equal(await page.locator('#mail-list .mail-row').count(),1);
    await snap('api-delivered');
    assert.equal((await state()).modelUsage.used,11);
    await page.reload();
    await page.waitForFunction(()=>connections.current()?.modelApi&&!connections.busy());
    await require('./open_settings.cjs')(page);
    await page.click('nav [data-view=secretary]');
    await page.waitForSelector('#automation-choices input[value="'+first.provider+'"]:checked');
    // 已重载配置，但会话快照和单选框可能尚未更新。只改指令必须保留配置里的助手。
    await page.waitForFunction(()=>secretarySettingsLoaded);
    await page.fill('#secretary-form [name=developerInstructions]','仅更改秘书指令。');
    const baseline=await page.evaluate(()=>{
      conversation.automationProvider='codex';
      connections.paintProcessor();
      const form=document.querySelector('#secretary-form'),selected=form.elements.automationProvider.value;
      form.elements.automationProvider.value='codex'; // 模拟滞后的页面值，没有主动改选事件。
      const revision=config.revision;
      form.requestSubmit();
      return {selected,revision,label:document.querySelector('#automation-current').textContent};
    });
    assert.equal(baseline.label,'执行助手有变，请刷新核对');
    assert.equal(baseline.selected,first.provider);
    await page.waitForFunction(n=>config.revision>n&&!dirty.has('secretary')&&secretarySettingsLoaded,baseline.revision);
    assert.equal((await get('config')).automationProvider,first.provider);
    assert.ok(await page.isChecked('#automation-choices input[value="'+first.provider+'"]'));
    await page.fill('#usage-limit','11');
    await page.click('#usage-save');
    await page.waitForFunction(()=>conversation.modelUsage.limit===11&&!firstUse.ready(connections.current()));
    await snap('api-capped');
    // 第二页停在配置页并保留未保存的输入。跨页刷新只读连接，不轮询会话正文。
    const peer=await page.context().newPage();
    peer.on('pageerror',e=>errors.push(e.message));
    await peer.goto(url);
    await peer.waitForFunction(()=>connections.current()?.modelApi&&!secretaryLoading&&!connections.busy());
    await require('./open_settings.cjs')(peer);
    await peer.click('nav [data-view=secretary]');
    await peer.waitForFunction(()=>secretarySettingsLoaded&&!secretaryLoading);
    let histories=0,modelHistories=0;
    peer.on('request',req=>{
      if(!req.url().startsWith(url+'api/secretary/history'))return;
      histories++;
      if(new URL(req.url()).searchParams.get('provider')===first.provider)modelHistories++;
    });
    await peer.fill('#usage-limit','31');
    await peer.check('#automation-choices input[value=codex]');
    await page.fill('#usage-limit','30');
    await page.click('#usage-save');
    await page.waitForFunction(()=>conversation.modelUsage.limit===30&&firstUse.ready(connections.current()));
    await peer.waitForFunction(()=>conversation.modelUsage.limit===30);
    assert.equal(await peer.inputValue('#usage-limit'),'31');
    assert.ok(await peer.isChecked('#automation-choices input[value=codex]'));
    await peer.click('#model-update:enabled');
    await peer.fill('#model-secret',key);
    await page.click('#model-forget:enabled');
    await page.waitForFunction(()=>connections.current()?.phase==='keyRequired');
    await peer.waitForSelector('#model-error:has-text("重新打开")');
    assert.equal(await peer.inputValue('#model-secret'),'');
    assert.ok(await peer.isDisabled('#model-test'));
    assert.equal(histories,0);
    await peer.click('#model-close');
    await peer.click('#return-chat');
    await peer.waitForFunction(()=>!secretaryLoading&&secretaryMessages.size===2);
    assert.ok(modelHistories>0);
    const afterRemoval=modelHistories;
    await peer.evaluate(()=>refreshSecretary(true));
    assert.equal(modelHistories,afterRemoval);
    await peer.close();
    await page.click('#conversation-select:enabled');
    await page.waitForSelector('#model-secret:enabled');
    assert.ok(await page.isDisabled('#model-base'));
    await authorize();
    await page.waitForFunction(()=>firstUse.ready(connections.current()));
    const last=await state();
    assert.equal(first.provider,last.provider);
    assert.equal(last.modelUsage.used,14);
    assert.equal((await get('secretary/history')).items.length,2);
    assert.equal(clicks.filter(x=>x==='test').length,2);
    assert.equal(clicks.filter(x=>x==='save').length,2);
    assert.doesNotMatch(await page.content(),new RegExp(key));
    // 仅替换页面上的接收端，模拟另一页切到同名模型，拒绝确认后不得发送草稿。
    const other=base+'-other';
    page.removeAllListeners('dialog');
    let prompted='';
    page.on('dialog',d=>{prompted=d.message();return d.dismiss()});
    const declined=await page.evaluate(address=>{
      const p=connections.current(),twin={...p,id:'api_'+'0'.repeat(24),modelApi:{...p.modelApi,base:address}};
      ownerText.value='旧页面的草稿';
      connections.adopt({...conversation,selection:'other',provider:twin.id,providers:[...connections.entries(),twin]});
      updateComposer();
      return !connections.verifyDraft()&&ownerText.value==='旧页面的草稿'&&
        document.querySelector('#first-flag').title.includes(address)&&document.querySelector('#owner-hint').textContent.includes(address);
    },other);
    assert.ok(declined&&prompted.includes(other));
    assert.deepEqual(errors,[]);
    console.log('仅模型 API 首次连接、检测、选择、配置确认、定时、站内信收件、上限、密钥移除与恢复通过');
  }catch(error){
    await snap('api-failure');
    console.error(String(error),errors,(await page.innerText('body')).slice(-800));
    throw error;
  }
};
