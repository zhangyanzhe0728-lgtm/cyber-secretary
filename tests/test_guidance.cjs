'use strict';
const mockReply=require('./fixture_response.cjs');
// 浏览器和工作台、目录选择、入队、草案都走真实代码。仅模型、CLI 与外部账号由夹具提供。
const assert=require('node:assert/strict');
module.exports=async({url,page,snap,get,errors,buddy})=>{
  const ready=(target)=>target.waitForFunction(mode=>firstUse.mode()===mode,buddy?'ready':'chatgpt');
  const shot=snap;
  snap=name=>shot((buddy?'cb-guide-':'')+name);
  const card=page.locator('#setup-review'),input=page.locator('#owner-text');
  const selections=card.locator('.answer-choices button');
  const button=key=>card.locator('[data-op="guideStep"][data-key="'+key+'"]');
  const idle=()=>page.waitForFunction(()=>!setupBusy&&!sendingOwner&&!checkingReceipt);
  const switchTo=async id=>{
    await page.click('#first-flag');
    await page.click('#assistant-list [data-assistant="'+id+'"]:enabled');
    await page.waitForFunction(k=>conversation.provider===k&&!secretaryLoading&&!connections.busy(),id);
  };
  const send=async text=>{
    await idle();
    if(text)await input.fill(text);
    await page.click('#owner-send');
    await idle();
  };
  const fit=async width=>{
    await page.setViewportSize({width,height:width<600?844:900});
    await card.scrollIntoViewIfNeeded();
    await page.waitForFunction(()=>document.documentElement.scrollWidth<=innerWidth+1);
    assert.ok(await card.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  };
  const posts=[],receipts=[];
  page.on('request',req=>{
    if(req.url()===url+'api/workspace'&&req.method()==='POST'){
      const body=req.postDataJSON();
      if(body.op==='ownerMessage')posts.push(body);
      if(body.op==='ownerReceipt')receipts.push(body);
    }
  });
  page.on('pageerror',e=>console.error(e.message));
  try{
    page.setDefaultTimeout(12000);
    await page.goto(url);
    await ready(page);
    const other=await page.context().newPage();
    other.setDefaultTimeout(12000);
    other.on('pageerror',e=>errors.push(e.message));
    await other.goto(url);
    await ready(other);
    await other.fill('#owner-text','保留跨页草稿');
    page.once('dialog',d=>d.accept());
    await send('帮我盯着项目协作群里程诺的消息，发站内信给我。');
    await selections.first().waitFor();
    const initial=await get('config');
    assert.equal(initial.subscriptions.length,1);
    const sync='#setup-review [data-op=setupReload]';
    await other.waitForSelector(sync);
    assert.equal(await other.locator('#setup-review .answer-choices').count(),0);
    assert.ok(await other.isDisabled('#owner-send'));
    await other.click(sync);
    await other.waitForSelector('#setup-review .answer-choices');
    await other.waitForFunction(()=>!document.querySelector('#owner-send').disabled);
    assert.equal(await other.inputValue('#owner-text'),'保留跨页草稿');
    assert.equal(await other.innerText('#owner-send'),'发送');
    await other.close();
    await page.bringToFront();
    assert.equal(await selections.count(),3);
    assert.equal(await page.locator('.owner-turn .outgoing .badge').first().innerText(),'待回答');
    assert.equal(await card.locator('[data-op="setupApply"]').count(),0);
    await snap('01-select');
    await page.reload();
    await selections.first().waitFor();
    await selections.nth(1).click();
    assert.equal(await input.inputValue(),'含关键词');
    await selections.first().click();
    assert.equal(await input.inputValue(),'仅 @我');
    assert.equal(await card.locator('[aria-pressed=true]').count(),1);
    assert.equal(posts.length,1);
    await page.setViewportSize({width:1366,height:1060});
    await page.waitForFunction(()=>document.querySelector('#first-flag').dataset.tone==='ready');
    await snap('02-answer');
    await fit(390);
    await snap('03-answer-small');
    await send();
    await page.check('#guide-agree');
    assert.equal(posts.length,2);
    assert.match(posts[1].answerTo,/^[a-f0-9]{64}$/);
    assert.equal(posts[1].text,'仅 @我');
    await button('authorize').click();
    await page.selectOption('#guide-account',{index:1});
    await page.selectOption('#guide-group','c-101');
    await card.locator('[data-op="guideChoice"][data-key="u-01"]').click();
    assert.equal(await page.locator('#guide-action').count(),0);
    assert.equal(await card.locator('.guide-steps li').count(),3);
    assert.match(await card.innerText(),/仅 @我.*发站内信提醒我/);
    assert.match(await button('next').textContent(),/试配/);
    await fit(1366);
    await snap('04-scope');
    await button('next').click();
    await card.locator('.guide-cases').waitFor();
    const preview=(await get('secretary/status')).setupReview;
    assert.deepEqual(preview.selection.senders,['u-01']);
    assert.ok(preview.sources[0].conversations[0].onlyAtMe);
    assert.equal(preview.selection.action,'notice');
    assert.deepEqual(await get('config'),initial);
    await snap('05-preview');
    await button('edit').click();
    await page.waitForSelector('#guide-condition');
    assert.equal(await page.inputValue('#guide-action'),'notice');
    await page.selectOption('#guide-condition','both');
    await page.fill('#guide-keywords','交付');
    await button('next').click();
    await card.locator('.guide-cases').waitFor();
    assert.match(await card.innerText(),/交付/);
    await card.locator('[data-op=setupCancel]').click();
    if(buddy){
      await idle();
      assert.equal(initial.automationProvider,'codebuddy');
      await send('每次给你会议纪要时，帮我整理。');
      await selections.first().waitFor();
      await selections.nth(1).click();
      await selections.nth(2).click();
      await send('负责人、截止时间，缺失的标为待确认');
      const choose=card.locator('[data-op=setupAskInbox]');
      await choose.first().waitFor();
      assert.equal(await choose.count(),2);
      await choose.last().click();
      await card.locator('[data-op=setupAutoInbox]').waitFor();
      const proposal=await page.evaluate(()=>setupReview.subscriptions);
      assert.deepEqual(proposal.map(s=>s.autoTools),[['send_inbox_message'],[]]);
      assert.deepEqual(await get('config'),initial);
      await fit(390);
      await snap('06-permissions');
      await card.locator('[data-op=setupCancel]').click();
      await idle();
      await send('帮我自动调节台灯的亮度。');
      await page.waitForSelector('.chat-answer:has-text("台灯")');
      assert.deepEqual(await get('config'),initial);
      assert.deepEqual((await get('secretary/history?provider=codex')).items,[]);
      console.log('仅有 CodeBuddy 的跨页提问、授权预填、按订阅调整确认、未知场景建议通过');
      return;
    }
    await idle();

    await send('每次给你会议纪要时，帮我整理。');
    await selections.first().waitFor();
    await input.fill('保留我的草稿');
    await switchTo('codebuddy');
    assert.equal(await input.inputValue(),'保留我的草稿');
    await switchTo('codex');
    await input.fill('');
    await selections.first().click();await selections.first().click();
    await switchTo('codebuddy');
    await input.fill('保留我的草稿');
    await switchTo('codex');
    assert.equal(await input.inputValue(),'保留我的草稿');
    await selections.nth(1).click();
    assert.equal(await input.inputValue(),'保留我的草稿');
    await page.waitForSelector('#toast',{state:'hidden'});
    await input.fill('');
    await selections.nth(1).click();
    await selections.nth(2).click();
    await selections.first().click();
    await selections.first().click();
    assert.equal(await input.inputValue(),'负责人、截止时间');
    await switchTo('codebuddy');
    assert.equal(await input.inputValue(),'');
    await switchTo('codex');
    assert.equal(await input.inputValue(),'负责人、截止时间');
    await fit(320);
    await snap('06-multi-small');
    await fit(1366);
    await snap('07-multi');
    await input.press('End');
    await input.pressSequentially('，缺失的标为待确认');
    await selections.first().click();
    assert.equal(await input.inputValue(),'负责人、截止时间，缺失的标为待确认');
    assert.equal(posts.length,3);
    await send();
    await card.locator('[data-op=setupApply]').waitFor();
    assert.deepEqual(await get('config'),initial);
    assert.ok(posts[3].answerTo);
    await card.locator('[data-op=setupCancel]').click();
    await idle();

    await send('帮我自动调节台灯的亮度。');
    await page.locator('.chat-answer').filter({hasText:'没有能控制台灯的工具'}).waitFor();
    assert.equal(await card.count(),0);
    await snap('08-advice');
    // 提交已经入队但回执丢失。下一题可以选择相同文字，必须更换标识和回答目标。
    const answer=async pick=>{
      await input.fill('');
      if(pick)await selections.first().click();
      else await input.fill('按照建议');
    };
    const second=card.getByText('再确认后续提醒的频率？');
    const statusUrl=url+'api/secretary/status?scope=conversation';
    const startPair=async(pick,slow=false)=>{
      await send('帮我确定两个偏好');
      await card.getByText('先确认第一次提醒的时间？').waitFor();
      if(slow==='history'){
        await page.evaluate(()=>{
          const original=window.fetch,first=setupReview.id;
          delete window.releaseHistory;
          window.fetch=async(path,init)=>{
            // 排除两道题之间的短暂空状态，精确模拟新题已生成、页面仍等待对应历史的时刻。
            if(path==='/api/secretary/status?scope=conversation'){
              let response=await original(path,init);
              for(let n=0;n<100&&response.ok&&!(await response.clone().json()).setupReview;n++){
                await new Promise(resolve=>setTimeout(resolve,30));
                response=await original(path,init);
              }
              return response;
            }
            if(path.startsWith('/api/secretary/history')&&setupReview?.mode==='ask'&&setupReview.id!==first){
              window.fetch=original;
              await new Promise(resolve=>{window.releaseHistory=resolve});
            }
            return original(path,init);
          };
        });
      }else if(slow){
        const frozen=await get('secretary/status?scope=conversation');
        await page.route(statusUrl,route=>mockReply(route,{json:frozen}));
      }
      await answer(pick);
      await page.evaluate(()=>{
        const original=window.fetch;
        window.fetch=async(path,init)=>{
          const response=await original(path,init);
          if(path==='/api/workspace'&&JSON.parse(init.body).op==='ownerMessage'){
            window.fetch=original;
            if(response.ok&&(await response.clone().json()).state==='queued')throw new TypeError('模拟断线');
          }
          return response;
        };
      });
      await send();
      await page.waitForSelector('#owner-error');
      if(slow==='history')await page.waitForFunction(()=>!!window.releaseHistory);
      else if(!slow)await second.waitFor();
      assert.equal(await input.inputValue(),'按照建议');
    };
    let pairs=0;
    for(const [from,to] of [[true,true],[false,false],[true,false],[false,true]]){
      await startPair(from);
      const count=posts.length,previousKey=posts.at(-1).requestKey;
      await answer(to);
      if(!pairs){
        // 核对本身也可能断线。不能丢下原标识去发送新题，或把新回答覆盖为原题。
        await page.evaluate(()=>{
          const original=window.fetch;
          window.fetch=async(path,init)=>{
            if(path==='/api/workspace'&&JSON.parse(init.body).op==='ownerReceipt'){
              window.fetch=original;
              throw new TypeError('模拟核对中断');
            }
            return original(path,init);
          };
        });
        await send();
        await page.waitForSelector('#owner-error:has-text("没有重发")');
        assert.equal(posts.length,count);
        assert.equal(await input.inputValue(),'按照建议');
        assert.equal(await page.evaluate(()=>pendingOwner.payload.requestKey),previousKey);
        assert.equal(await page.evaluate(()=>questionDraft.id===setupReview.id),true);
      }
      if(!from&&!to){
        await switchTo('codebuddy');
        assert.equal(await input.inputValue(),'');
        await switchTo('codex');
        await second.waitFor();
        assert.equal(await input.inputValue(),'按照建议');
        assert.equal(await page.evaluate(()=>questionAtEdit===setupReview.id),true);
      }
      const checked=receipts.length;
      await send();
      await page.locator('.chat-answer').filter({hasText:'已收到两次选择'}).nth(pairs++).waitFor();
      assert.equal(posts.length,count+1);
      assert.deepEqual(receipts.slice(checked),[{op:'ownerReceipt',requestKey:previousKey}]);
      assert.ok(!await page.isVisible('#owner-pending'));
      const previous=posts.at(-2),latest=posts.at(-1);
      assert.equal(latest.text,previous.text);
      assert.notEqual(latest.requestKey,previous.requestKey);
      assert.equal(!!previous.answerTo,from);
      assert.equal(!!latest.answerTo,to);
      if(from&&to)assert.notEqual(latest.answerTo,previous.answerTo);
      assert.equal(await card.count(),0);
    }
    // 仍显示原问题时，点选改手写或手写改点选，都只取回原消息回执。
    for(const pick of [true,false]){
      await startPair(pick,true);
      await answer(!pick);
      await send();
      await page.unroute(statusUrl);
      await second.waitFor();
      assert.deepEqual(posts.at(-1),posts.at(-2));
    }
    // 状态已更新，历史还在加载。用户看到原题，手写重试仍取回原回执。
    await startPair(true,'history');
    await card.getByText('先确认第一次提醒的时间？').waitFor();
    await answer(false);
    await send();
    assert.deepEqual(posts.at(-1),posts.at(-2));
    await page.evaluate(()=>window.releaseHistory());
    await second.waitFor();
    // 新题已经出现。全选重写时浏览器可以不经过空输入，不能沿用已经提交的旧题。
    await startPair(true);
    await input.press('ControlOrMeta+a');
    await input.pressSequentially('按照建议');
    assert.equal(await input.inputValue(),'按照建议');
    await send();
    await page.locator('.chat-answer').filter({hasText:'已收到两次选择'}).nth(pairs++).waitFor();
    assert.notEqual(posts.at(-1).requestKey,posts.at(-2).requestKey);
    assert.equal(posts.at(-1).answerTo,undefined);
    await startPair(true);
    await send();
    await second.waitFor();
    assert.deepEqual(posts.at(-1),posts.at(-2));
    assert.equal(await input.inputValue(),'');
    await send('询问格式');
    const native=page.locator('#secretary-requests form');
    await native.waitFor({state:'attached'});
    if(!await native.isVisible())await page.click('#inbox');
    await native.locator('.answer-choices button').first().click();
    assert.equal(await native.locator('textarea').first().inputValue(),'要点');
    await native.locator('textarea').first().fill('要点，最多三项');
    await native.locator('textarea').nth(1).fill('仅内部使用');
    const privateAnswer=native.locator('textarea[data-secret]');
    await privateAnswer.fill('切换时要清空');
    await switchTo('codebuddy');
    assert.ok(!await native.isVisible());
    assert.equal(await input.inputValue(),'');
    await page.click('#review-primary');
    await native.waitFor();
    assert.equal(await native.locator('textarea').first().inputValue(),'要点，最多三项');
    assert.equal(await native.locator('textarea').nth(1).inputValue(),'仅内部使用');
    assert.equal(await privateAnswer.inputValue(),'');
    await privateAnswer.fill('本机处理');
    await snap('09-native');
    await native.locator('[type=submit]').click();
    await native.waitFor({state:'detached'});
    await page.waitForFunction(()=>document.querySelector('#secretary-jobs').textContent.includes('已收到格式要求'));
    assert.deepEqual(await get('config'),initial);
    await send('帮我确定两个偏好');
    await selections.first().waitFor();
    await input.fill('帮我自动调节台灯的亮度。');
    const saved=await page.request.post(url+'api/config',{data:initial,headers:{'X-Event-Config':'1'}});
    assert.ok(saved.ok());
    await page.waitForSelector(sync);
    assert.ok(await page.isDisabled('#owner-send'));
    await page.click(sync);
    await card.getByText('问题已关闭',{exact:false}).waitFor();
    assert.equal(await input.inputValue(),'帮我自动调节台灯的亮度。');
    await send();
    await page.locator('.chat-answer').filter({hasText:'没有能控制台灯的工具'}).nth(1).waitFor();
    assert.equal(posts.at(-1).revision,initial.revision+1);
    assert.equal(posts.at(-1).answerTo,undefined);
    assert.deepEqual(errors,[]);
    console.log('引导单选、多选、手写、草稿保护、确认范围、跳过已答、修改、仅建议、原生选项、断线重试和跨页同步通过');
  }catch(error){
    await snap('error');
    console.error(errors,await page.locator('body').innerText().then(t=>t.slice(-750)));
    throw error;
  }
};
