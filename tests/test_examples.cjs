'use strict';
const mockReply=require('./fixture_response.cjs');
// node tests/test_start.cjs --examples --first=empty | --first=login | --first=both [--guidance] | --model-api
const assert=require('node:assert/strict');
module.exports=async({url,page,snap,get,errors,first,guidance,modelPort})=>{
  page.setDefaultTimeout(20000);
  const samples=await get('workflow-examples'),[item]=samples;
  const posts=[],requests=[];
  const field=page.locator('#owner-text');
  const samplePath=url+'api/workflow-examples';
  const idle=()=>page.waitForFunction(()=>secretaryHistoryLoaded&&!connections.busy()&&!firstUse.busy()&&
    !firstUse.detecting()&&!sendingOwner&&!checkingReceipt&&!secretaryLoading);
  const use=()=>page.click('#example-use:enabled');
  const open=async()=>{
    if(await page.isVisible('#try-examples'))await page.click('#try-examples');
    else{
      if(!await page.isVisible('#scope-examples'))await page.click('#chat-capabilities');
      await page.click('#scope-examples');
    }
    await page.waitForSelector('#example-dialog[open]');
  };
  const pick=async id=>{
    await page.click('#first-flag');
    await page.click('#assistant-list [data-assistant="'+id+'"]');
    await page.waitForFunction(id=>conversation.provider===id&&!connections.busy(),id);
    await idle();
  };
  const fit=async(width,theme)=>{
    await page.setViewportSize({width,height:width<600?740:840});
    await page.emulateMedia({colorScheme:theme});
    assert.ok(await page.evaluate(()=>{
      const dialog=document.querySelector('#example-dialog');
      return document.documentElement.scrollWidth<=innerWidth+1&&(!dialog.open||dialog.scrollWidth<=dialog.clientWidth+1);
    }));
  };
  const snapshot=()=>page.evaluate(()=>({
    provider:conversation.provider,selection:conversation.selection,mode:firstUse.mode(),
    inbox:document.querySelector('#mail-count').textContent,hidden:document.querySelector('#mail-count').hidden,
    unread:!document.querySelector('#mail-dot').hidden,count:document.querySelector('#inbox').textContent,
    jobs:secretaryMessages.size, draft:ownerText.value, review:setupReview, turn:ownerTurn,
    question:questionDraft, receipt:pendingOwner, revision:config.revision
  }));
  const choice=key=>page.locator('#example-tabs [data-example="'+key+'"]');
  const next=key=>page.locator('#example-content [data-next="'+key+'"]');
  const body=()=>page.innerText('#example-dialog .example-body');
  const snapshotRequests=()=>{
    assert.deepEqual(requests.filter(r=>r.url===samplePath).map(r=>r.method),['GET']);
    // 允许工作台原有的只读轮询，示例切换不另外访问助手、接入、方案和消息接口。
    assert.deepEqual(posts.filter(p=>p.op!=='activity'&&!(p.op==='inbox'&&p.action==='counts')),[]);
  };
  page.on('request',r=>{
    requests.push({url:r.url(),method:r.method()});
    if(r.method()==='POST')posts.push(r.postDataJSON());
  });
  try{
    await page.goto(url);
    await idle();
    await page.waitForSelector('#more-examples:not([hidden])',{state:'attached'});
    await page.waitForFunction(()=>document.querySelector('#mail-count').textContent==='0');
    posts.length=0;
    const before=await snapshot(),base=await get('config');
    if(first==='empty'){
      assert.equal(await page.locator('#assistant-start button').count(),3);
      await fit(1240,'light');await snap('start');
      await page.focus('#try-examples');await page.keyboard.press('Enter');
      await page.waitForSelector('#example-dialog[open]');
      await snap('demo');
      assert.equal(await body(),item.demo[0].body);
      await next('ask').focus();await page.keyboard.press('Space');
      await next('place').click();
      assert.equal(await body(),item.demo.find(s=>s.id==='place').body);
      await page.click('#example-back');
      assert.equal(await body(),item.demo.find(s=>s.id==='ask').body);
      await page.keyboard.press('Escape');
      assert.equal(await page.evaluate(()=>document.activeElement.id),'try-examples');
      await open();await next('place').click();await next('stale').click();
      assert.equal(await body(),item.demo.find(s=>s.id==='place').body);
      assert.ok((await page.innerText('.example-revision')).includes('旧的确认'));
      await snap('stale');
      await next('done').click();await snap('done');
      await page.click('.example-history summary');
      assert.equal(await page.locator('.example-history li').count(),4);
      await page.click('#example-reset');
      for(const [width,theme] of [[1240,'light'],[320,'dark']]){
        await fit(width,theme);await snap('demo-'+theme);
        const totals=[];
        for(const doc of samples){
          await choice(doc.id).click();
          const branches=[];
          const walk=(step,route=[],saved=null)=>{
            if(step.keep)saved=step;
            if(!step.actions.length)branches.push(route);
            for(const a of step.actions){
              const to=doc.demo.find(s=>s.id===a.to);
              walk(to,[...route,{action:a,step:to,result:to.showLast?saved:to}],saved);
            }
          };
          walk(doc.demo[0]);
          totals.push(branches.length);
          for(const branch of branches){
            assert.equal(await body(),doc.demo[0].body);
            for(const link of branch){
              const button=next(link.action.to);
              assert.equal(await button.innerText(),link.action.label);
              await button.click();
              assert.equal(await body(),link.result.body);
              assert.equal(await page.innerText('.example-letter header strong'),link.step.status);
              assert.equal(await page.innerText('.example-origin p'),link.step.event);
              assert.ok(await page.evaluate(()=>{
                const box=document.querySelector('#example-dialog');
                return box.scrollWidth<=box.clientWidth+1;
              }));
            }
            await page.click('#example-reset');
          }
        }
        assert.deepEqual(totals,[5,4,4,4]);
      }
      await page.click('#example-exit');
      await fit(320,'dark');await snap('start-dark-narrow');
      await idle();assert.deepEqual(await snapshot(),before);
      assert.deepEqual(await get('config'),base);snapshotRequests();
      await page.click('#first-later');await open();
      await choice(item.id).click();await next('short').click();await use();
      await snap('choose-narrow');
      assert.equal(await page.innerText('#intent-text'),item.intent);
      assert.equal(await field.inputValue(),'');
      await page.click('#intent-return');
      assert.equal(await body(),item.demo.find(s=>s.id==='short').body);
      await use();await page.click('#intent-dismiss');snapshotRequests();
      const reusable=samples.find(s=>s.id==='minutes');
      const grouped=reusable.demo.find(s=>s.id==='group');
      await open();await choice(reusable.id).click();
      assert.ok((await page.innerText('.example-letter header')).includes(reusable.demo[0].surface));
      await next(grouped.id).click();await next('people').click();
      await snap('reuse-choice');
      await next('second-group').click();await next('fixed-group').click();await next('done').click();
      await use();
      assert.equal(await page.innerText('#intent-text'),grouped.intent);
      assert.doesNotMatch(grouped.intent,/小林|小许|发布会|周五/);
      await page.click('#intent-return');await page.click('#example-reset');await use();
      assert.equal(await page.innerText('#intent-text'),reusable.intent);
      await page.click('#intent-dismiss');snapshotRequests();
      await fit(1152,'light');
      // 模板响应变化后直接更换分支、样式和需求，标记作为普通文字。
      const a={...item.demo[0],id:'a',title:'借还 <设备>',body:'<button data-op="manual">点击</button>',
        actions:[{label:'归还相机',to:'b',primary:true}]};
      const b={...a,id:'b',body:'已归还',actions:[]};
      const custom={id:'equipment',name:'设备借还',lead:'TryReviewProductionDeploymentComplianceNotificationsInGitLab',intent:'我想登记器材。',demo:[a,b]};
      let response=[custom,...samples];
      await page.route(samplePath,r=>mockReply(r,{json:response}));
      await page.reload();await idle();await page.waitForSelector('#try-examples');
      await fit(320,'light');await open();
      assert.equal(await page.textContent('#example-lead'),'免登录，'+custom.lead);
      assert.equal(await body(),a.body);assert.equal(await page.locator('#example-dialog [data-op]').count(),0);
      await next('b').click();assert.equal(await body(),b.body);await use();
      assert.equal(await page.innerText('#intent-text'),custom.intent);
      response=[];await page.reload();await idle();
      assert.equal(await page.isVisible('#try-examples'),false);
      assert.ok(await page.isVisible('#assistant-start [data-model-open]'));
      await page.unroute(samplePath);
      await page.route(samplePath,r=>r.abort());
      await page.reload();await idle();
      assert.equal(await page.isVisible('#try-examples'),false);
      await page.click('#assistant-start [data-model-open]');await page.keyboard.press('Escape');
    }else if(first==='both'){
      assert.equal(await page.isVisible('#try-examples'),false);
      const reusable=samples.find(s=>s.id==='minutes');
      await open();await choice(reusable.id).click();await next('group').click();await use();
      const original=reusable.demo.find(s=>s.id==='group').intent;
      assert.equal(await field.inputValue(),original);
      await field.fill(original+' 请不要外发。');
      await page.click('#intent-return');await page.click('#example-reset');
      assert.ok(await page.isDisabled('#example-use'));
      await next('group').click();
      assert.ok(await page.isEnabled('#example-use'));
      await page.keyboard.press('Escape');
      assert.equal(await field.inputValue(),original+' 请不要外发。');
      page.once('dialog',d=>d.accept());
      await page.click('#intent-dismiss');snapshotRequests();
      await open();await choice(item.id).click();await page.keyboard.press('Escape');
      await page.setViewportSize({width:1000,height:644});
      await open();
      // 弹窗和发送按钮在这个尺寸有重叠。连续点按不应穿过刚关闭的弹窗。
      await page.dblclick('#example-use:enabled',{delay:40});
      await idle();
      assert.equal(await field.inputValue(),item.intent);snapshotRequests();
      await page.click('#intent-dismiss');
      await fit(1366,'light');
      const draft='保留这条本人草稿。  ',edited=guidance?'帮我确定两个偏好':item.intent+' 请只在本机使用。';
      await field.fill(draft);
      await open();await use();await snap('conflict');
      assert.equal(await field.inputValue(),draft);
      assert.equal(await page.innerText('#intent-text'),item.intent);
      await page.click('#intent-switch');assert.equal(await field.inputValue(),item.intent);
      await field.fill(edited);
      await page.evaluate(()=>{
        waitingApproval=true;updateComposer();
        if(!ownerSend.disabled)throw Error('审批到达后应保留需求待处理');
        waitingApproval=false;updateComposer();
      });
      await page.click('#intent-switch');assert.equal(await field.inputValue(),draft);
      await page.click('#intent-switch');assert.equal(await field.inputValue(),edited);
      await page.click('#intent-return');await next('ask').click();await page.keyboard.press('Escape');
      assert.equal(await field.inputValue(),edited);
      assert.deepEqual(await get('config'),base);snapshotRequests();
      await pick('codebuddy');
      assert.equal(await field.inputValue(),'');
      assert.ok(!await page.isVisible('#example-intent'));
      await field.fill('另一份草稿');
      await pick('codex');assert.equal(await field.inputValue(),edited);
      await pick('codebuddy');assert.equal(await field.inputValue(),'另一份草稿');
      await pick('codex');assert.equal(await field.inputValue(),edited);
      if(!guidance){
        // 请求尚未到达服务就断线。允许暂存并取回旧稿，核对和放弃都不能产生提交。
        const failBeforeSend=()=>page.evaluate(()=>{
          const original=window.fetch;
          window.fetch=async (path,init)=>{
            if(path==='/api/workspace'&&JSON.parse(init.body).op==='ownerMessage'){
              window.fetch=original;
              window.missingKey=JSON.parse(init.body).requestKey;
              throw new TypeError('模拟发送前断线');
            }
            return original(path,init);
          };
        });
        await failBeforeSend();
        await page.click('#owner-send:enabled');
        await page.waitForSelector('#owner-receipt:visible');
        assert.ok(await page.isDisabled('#intent-dismiss'));
        await field.fill('未发出的编辑');
        page.once('dialog',d=>d.dismiss());
        await page.click('#owner-receipt:enabled');await idle();
        await page.click('#intent-switch:enabled');
        assert.equal(await field.inputValue(),draft);
        assert.ok(!await page.isVisible('#owner-receipt'));
        await pick('codebuddy');await pick('codex');
        await page.click('#intent-switch:enabled');
        assert.equal(await field.inputValue(),'未发出的编辑');
        assert.ok(await page.isVisible('#owner-receipt'));
        assert.equal(await page.evaluate(()=>pendingOwner.payload.requestKey===window.missingKey),true);
        page.once('dialog',d=>d.dismiss());
        await page.click('#intent-dismiss:enabled');
        assert.equal(await field.inputValue(),'未发出的编辑');
        page.once('dialog',d=>d.accept());
        await page.click('#intent-dismiss:enabled');
        assert.equal(await field.inputValue(),draft);
        assert.equal(await page.evaluate(()=>pendingOwner),null);
        assert.equal((await get('secretary/history?provider=codex')).items.length,0);
        await open();await use();await page.click('#intent-switch:enabled');
        await field.fill(edited);
        await failBeforeSend();
        await page.click('#owner-send:enabled');
        await page.waitForSelector('#owner-receipt:visible');
        await field.fill('');
        page.once('dialog',d=>d.accept());
        await page.click('#owner-receipt:enabled');await idle();
        assert.equal(await field.inputValue(),edited);
        assert.equal(posts.filter(p=>p.op==='ownerMessage').length,0);
      }
      // 在真实入队后模拟回执丢失。只能核对，不能把新需求当下一条或覆盖原稿。
      await page.evaluate(()=>{
        const fetchOnce=window.fetch;
        window.fetch=async (path,init)=>{
          const response=await fetchOnce(path,init);
          if(path==='/api/workspace'&&JSON.parse(init.body).op==='ownerMessage'&&response.ok){
            window.fetch=fetchOnce;
            window.lostReceipt=await response.json();
            throw new TypeError('模拟已入队但回执丢失');
          }
          return response;
        };
      });
      await page.click('#owner-send:enabled');
      await page.waitForSelector('#owner-receipt:visible');
      assert.equal(await page.evaluate(()=>window.lostReceipt.state),'queued');
      if(!guidance)assert.equal(posts.find(p=>p.op==='ownerMessage').requestKey,await page.evaluate(()=>window.missingKey));
      assert.equal(await field.inputValue(),edited);
      assert.ok(await page.isDisabled('#intent-switch'));
      await page.click('#intent-return');assert.ok(await page.isDisabled('#example-use'));
      await page.keyboard.press('Escape');
      if(guidance)await page.waitForSelector('#setup-review .question-options');
      await field.fill(edited+'！');
      assert.ok(await page.isVisible('#owner-receipt'));
      assert.ok(await page.isDisabled('#owner-send'));
      if(guidance)await field.fill(edited);
      await page.click('#owner-receipt:enabled');await idle();
      if(guidance){
        assert.equal(await field.inputValue(),'');
        assert.equal(await page.textContent('#intent-text'),draft);
        assert.ok(await page.isDisabled('#intent-switch'));
        await page.locator('#setup-review .answer-choices button').first().click();
        assert.ok((await field.inputValue()).length);
        assert.ok(await page.evaluate(()=>!!questionDraft));
      }else{
        assert.equal(await field.inputValue(),edited+'！');
        await page.click('#intent-switch:enabled');
        assert.equal(await field.inputValue(),draft);
        page.once('dialog',d=>d.accept());
        await page.click('#intent-dismiss');
        assert.ok(!await page.isVisible('#example-intent'));
      }
      assert.deepEqual(posts.filter(p=>p.op==='ownerMessage').map(p=>p.text),[edited]);
      const turns=(await get('secretary/history?provider=codex')).items;
      assert.equal(turns.length,1);assert.equal(turns[0].event.data.text,edited);
      await page.click('#first-flag');await page.focus('#more-examples');
      await page.keyboard.press('Enter');await page.keyboard.press('Escape');
      assert.equal(await page.evaluate(()=>document.activeElement.id),'first-flag');
      if(!guidance){
        assert.equal(await field.inputValue(),draft);
        await page.click('#first-flag');await page.click('#more-examples');await use();
        await page.click('#intent-switch:enabled');
        const box=await page.locator('#owner-send').boundingBox();
        await page.click('#owner-send:enabled');
        await idle();
        await page.mouse.click(box.x+box.width/2,box.y+box.height/2,{clickCount:2});
        await idle();
        assert.equal(await field.inputValue(),'');
        assert.ok(await page.isDisabled('#owner-send'));
        assert.deepEqual(posts.filter(p=>p.op==='ownerMessage').map(p=>p.text),[edited,item.intent]);
        assert.equal((await get('secretary/history?provider=codex')).items.length,2);
        await page.click('#intent-switch:enabled');
        assert.equal(await field.inputValue(),draft);
      }
    }else if(first==='login'){
      await open();await use();
      await page.click('#assistant-start [data-assistant=codebuddy]');
      await page.waitForSelector('#assistant-dialog[open] #first-heading:has-text("请在官方页面完成授权")');
      await page.keyboard.press('Escape');
      // CLI 可能只能确认本机等待已停止，不能替用户确认浏览器授权结果。
      await page.waitForFunction(()=>!document.querySelector('#assistant-dialog').open||
        document.querySelector('#first-heading').textContent.includes('关闭授权页'));
      if(await page.isVisible('#assistant-dialog'))await page.click('#assistant-close');
      await page.waitForSelector('#assistant-dialog',{state:'hidden'});
      await idle();
      assert.equal(await field.inputValue(),'');
      assert.equal(await page.innerText('#intent-text'),item.intent);
      if(await page.isVisible('#assistant-start'))await page.click('#assistant-start [data-assistant=codebuddy]');
      else await page.click('#intent-switch:visible');
      await page.waitForFunction(()=>!document.querySelector('#assistant-dialog').open||
        !document.querySelector('#first-action').disabled&&document.querySelector('#first-action').dataset.action==='login');
      if(await page.isVisible('#assistant-dialog'))await page.click('#first-action:enabled');
      await page.waitForFunction(text=>ownerText.value===text,item.intent);
      assert.deepEqual(await get('config'),base);
      assert.deepEqual(posts.filter(p=>p.op==='ownerMessage'),[]);
    }else if(modelPort){
      await open();await use();await snap('choose');
      await page.click('#assistant-start [data-model-open]');
      await page.selectOption('#model-service:enabled','custom');
      await page.fill('#model-custom','fixture');await page.fill('#model-base','http://127.0.0.1:'+modelPort+'/v1');
      await page.fill('#model-secret','browser-fixture-only');
      await page.click('#model-test');await page.click('#model-save:enabled');
      await page.waitForFunction(text=>ownerText.value===text&&!connections.busy(),item.intent);
      assert.ok((await get('config')).secretary.enabled===false);
      assert.deepEqual(posts.filter(p=>p.op==='ownerMessage'),[]);
      await snap('draft-api');
      await page.click('#intent-dismiss');await idle();
      await fit(320,'dark');await open();await fit(320,'dark');
      await page.keyboard.press('Escape');
      assert.equal(await field.inputValue(),'');
      // 以合成会话状态检查文字助手、额度与待答的保护。服务回包由原有连接测试单独覆盖。
      await page.evaluate(()=>{
        const saved=conversation;
        conversation={...conversation,textOnly:true};
        updateComposer();
        document.querySelector('#scope-examples').click();
        document.querySelector('#example-use').click();
        if(ownerText.value||!document.querySelector('#intent-hint').textContent.includes('仅支持文字'))throw Error('text only');
        document.querySelector('#intent-dismiss').click();
        conversation=saved;
        const p=connections.current(),quota=p.quota;
        p.quota='limited';updateComposer();
        document.querySelector('#try-examples').click();document.querySelector('#example-use').click();
        if(ownerText.value||!document.querySelector('#intent-hint').textContent.includes('额度受限'))throw Error('quota');
        document.querySelector('#intent-switch').click();
        if(document.querySelector('#assistant-menu').hidden)throw Error('switch assistant menu');
        connections.openMenu(false);
        document.querySelector('#intent-dismiss').click();
        p.quota=quota;
        for(const key of ['answer','approval','unknown','running','review']){
          ownerText.value='原问题的回答';
          if(key==='answer')questionDraft={id:'prior',picked:[0]};
          if(key==='approval')waitingApproval=true;
          if(key==='unknown')pendingOwner={text:'其他待核实消息',mode:'queue'};
          if(key==='running')ownerTurn={turnId:'busy'};
          if(key==='review')setupReview={state:'ready'};
          document.querySelector('#scope-examples').click();
          if(!document.querySelector('#example-use').disabled||ownerText.value!=='原问题的回答')throw Error(key);
          document.querySelector('#example-exit').click();
          questionDraft=pendingOwner=ownerTurn=setupReview=null;waitingApproval=false;
        }
        updateComposer();
      });
    }else throw Error('指定 --first=empty、--first=both、--first=login 或 --model-api');
    assert.deepEqual(errors,[]);
    console.log('示例体验通过',first||'模型 API');
  }catch(err){
    await snap('failure');
    console.error(await page.locator('main').innerText().then(t=>t.slice(-540)),errors);
    throw err;
  }
};
