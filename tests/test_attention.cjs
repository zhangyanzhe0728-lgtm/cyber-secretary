'use strict';
const mockReply=require('./fixture_response.cjs');
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path');
module.exports=async({url,page,snap,get,errors,scratch})=>{
  page.setDefaultTimeout(18000);
  const badge=n=>page.waitForFunction(n=>document.querySelector('#mail-count').textContent===String(n),n);
  const menu=async provider=>{
    await page.click('#first-flag');
    await page.click('#assistant-list [data-assistant='+provider+']');
    await page.waitForFunction(provider=>conversation.provider===provider&&!connections.busy(),provider);
  };
  const rows=page.locator('#mail-list .mail-row');
  const detail=page.locator('#mail-detail');
  const tab=async name=>{
    const selector='[data-op=mailFilter][data-key='+name+']';
    await page.click(selector);await page.waitForSelector(selector+'[aria-pressed=true]');
  };
  const open=async()=>{
    await page.click('nav [data-view=inbox]');
    await rows.first().waitFor();
  };
  const check=async name=>{
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),name);
    await snap(name);
  };
  const allowed=[];
  page.on('request',r=>{if(r.url().endsWith('/secretary/respond'))allowed.push(r.postDataJSON())});
  try{
    await page.goto(url);
    await page.waitForFunction(()=>conversation.provider==='codex'&&!firstUse.detecting()&&!connections.busy());
    await badge(1);
    assert.equal(await page.isVisible('nav [data-view=secretary]'),false);
    await page.evaluate(()=>{location.hash='inbox/'+'fedc'.repeat(8)});
    await rows.first().waitFor();
    assert.equal(await page.locator('#mail-list .mail-row i').count(),3);
    await detail.getByText('选择左侧事项查看详情').waitFor();
    await page.click('nav [data-view=secretary-chat]');
    await open();
    await page.locator('#toast').waitFor({state:'hidden'});
    await detail.getByText('周四分享会通知',{exact:true}).first().waitFor();
    assert.equal(await rows.count(),3);
    assert.equal(await page.locator('#mail-list [data-section=following] button').count(),2);
    await check('attention-inbox');
    for(let n=0;n<3;n++){
      await rows.nth(n).click();
      await page.waitForFunction(n=>document.querySelectorAll('#mail-list .mail-row i').length===2-n,n);
    }
    await page.locator('#mail-dot').waitFor({state:'hidden'});
    await badge(1);
    await tab('unread');
    assert.equal(await rows.count(),0);
    await tab('pending');assert.equal(await rows.count(),1);
    await rows.first().click();
    await detail.locator('#mail-thread-confirm').waitFor();
    await page.setViewportSize({width:375,height:800});
    await check('attention-mobile');
    await page.click('[data-op=mailBack]');
    await rows.first().waitFor();
    await check('attention-mobile-list');
    await page.setViewportSize({width:1366,height:900});
    await tab('all');
    let block=true;
    await page.route('**/api/workspace',r=>{
      const d=r.request().postDataJSON();
      if(block&&d.op==='inbox'&&d.action==='counts')return mockReply(r,{json:null});
      return r.continue();
    });
    await badge('?');
    assert.equal(await page.isVisible('#mail-error'),true);
    assert.equal(await page.locator('.mail-section h2 span:visible').count(),0);
    block=false;await badge(1);
    await page.click('nav [data-view=secretary-chat]');
    // 第二个事项出现又消失，不能抹掉第一项尚未提交的输入或替用户回答。
    const task=id=>({taskId:id,title:'核对材料',provider:'codex',cycle:1,status:'waiting',
      requests:[{id:'req-'+id,method:'item/tool/requestUserInput',params:{questions:[
        {id:'q',question:'请补充材料'},{id:'private',question:'敏感问题',isSecret:true}]}}]});
    let waiting=[task('A')];
    const refresh=()=>page.evaluate(()=>refreshAgentRequests(true));
    const pattern='**/api/agent-tasks?open=1*';
    let stale=false;
    await page.route(pattern,r=>mockReply(r,{json:stale?{stale:true}:waiting}));
    await refresh();
    const field='#agent-confirmations [data-task=A] [data-request=req-A] textarea';
    const answer=page.locator(field+':not([data-secret])');
    const secret=page.locator(field+'[data-secret]');
    await secret.fill('合成输入');
    await answer.fill('留在原事项的回答');
    const another={...task('A'),configuration:{state:'applied'},requests:[...task('A').requests,...task('C').requests]};
    for(const set of [[task('B'),task('A')],[task('A')],[another],[task('A')]]){
      waiting=set;await refresh();
      assert.equal(await answer.inputValue(),'留在原事项的回答');
      assert.equal(await answer.evaluate(el=>el===document.activeElement),true);
    }
    // 主会话的一项工具授权失效，不得丢掉另一份仍然有效的回答。
    let revoked=false;
    const status='**/api/secretary/status?scope=conversation';
    await page.route(status,async r=>{
      const res=await r.fetch(),body=await res.json();
      if(body.conversation.provider==='codex')body.requests=[...task('A').requests,{id:'other',method:'workspace/toolApproval',revoked,
        params:{_meta:{tool_name:'example',tool_params:{}}}}];
      await r.fulfill({response:res,json:body});
    });
    await page.evaluate(()=>refreshSecretary(true));
    const main=page.locator('#secretary-requests [data-request=req-A] textarea:not([data-secret])');
    await main.fill('主会话回答');
    revoked=true;await page.evaluate(()=>refreshSecretary(true));
    await page.locator('#secretary-requests').getByText(/授权已变更/).waitFor();
    assert.equal(await main.inputValue(),'主会话回答');
    assert.equal(await main.evaluate(el=>el===document.activeElement),true);
    // 两处请求号相同。主会话先恢复而任务接口仍过期，重复切换后分别恢复，敏感字段始终清空。
    await menu('codebuddy');assert.equal(await answer.count(),0);
    assert.equal(await main.count(),0);
    stale=true;await menu('codex');await refresh();
    assert.equal(await main.inputValue(),'主会话回答');
    await menu('codebuddy');stale=false;
    await menu('codex');
    assert.equal(await main.inputValue(),'主会话回答');
    assert.equal(await answer.inputValue(),'留在原事项的回答');
    assert.equal(await secret.inputValue(),'');
    waiting=[{...task('A'),cycle:2}];await refresh();
    assert.equal(await answer.inputValue(),'');
    waiting=[];await refresh();await page.unroute(pattern);
    assert.equal(await answer.count(),0);
    await page.unroute(status);await page.evaluate(()=>refreshSecretary(true));
    assert.equal(await main.count(),0);
    await menu('codebuddy');
    await page.fill('#owner-text','每周五下午四点半提醒我写周报，只发站内信。');
    await page.click('#owner-send:enabled');
    const card=page.locator('#setup-review');
    await card.locator('[data-op=setupAskInbox]').waitFor();
    await badge(2);
    await card.locator('[data-op=setupAskInbox]').click();
    await card.locator('[data-op=setupAutoInbox]').waitFor();
    await card.locator('[data-op=setupApply]').click();
    const req=page.locator('#secretary-requests .secretary-request');
    await req.waitFor();
    await menu('codex');
    await badge(2);
    assert.equal(await req.isVisible(),false);
    await page.click('#inbox');
    const review=page.locator('#mail-list [data-op=mailAttention]');
    await review.filter({hasText:'待授权'}).click();
    await detail.locator('[data-op=mailReview]').waitFor();
    assert.match(await detail.innerText(),/切到 CodeBuddy 核对/);
    assert.doesNotMatch(await detail.innerText(),/请整理本周|send_inbox_message/);
    assert.equal(await detail.getByRole('button',{name:'允许本次'}).count(),0);
    assert.equal(await review.count(),1);
    await check('attention-review');
    await page.emulateMedia({colorScheme:'dark'});await check('attention-dark');
    await page.emulateMedia({colorScheme:'light'});
    await detail.locator('[data-op=mailReview]').click();
    await req.waitFor();
    await page.waitForFunction(()=>document.activeElement.matches('.secretary-request'));
    assert.equal(await page.evaluate(()=>conversation.provider),'codebuddy');
    assert.equal(allowed.length,0);
    assert.equal((await get('secretary/history?provider=codex')).items.length,0);
    await req.getByText('允许本次',{exact:true}).click();
    await badge(1);
    assert.equal(allowed.length,1);
    await menu('codex');
    await open();await tab('all');
    await review.filter({hasText:'处理中'}).click();
    assert.equal(await rows.filter({hasText:'周报提醒'}).count(),0);
    await detail.getByRole('button',{name:'查看处理进度'}).click();
    await page.waitForFunction(()=>document.activeElement.id.startsWith('secretary-turn-'));
    assert.equal(await page.evaluate(()=>conversation.provider),'codex');
    await open();
    fs.writeFileSync(path.join(scratch,'allow-delivery'),'ok');
    const result=rows.filter({hasText:'周报提醒'});
    await result.waitFor();await result.click();
    await detail.getByText('请整理本周工作并写周报。',{exact:true}).first().waitFor();
    await badge(2);
    await review.filter({hasText:'交付待核对'}).click();
    await detail.getByRole('button',{name:'查看事件链路'}).click();
    const panel=page.locator('#panel');
    const checked=panel.getByText('我已核对，不再提醒',{exact:true});
    await checked.waitFor();
    await panel.locator('[data-op=checkEvent]').click();
    await panel.getByText('暂时无法确认是否送达',{exact:true}).waitFor();
    assert.doesNotMatch(await panel.innerText(),/重新发送|重试入队|重试未发送/);
    await panel.locator('.check-links [data-op=mailTrace]').click();
    await checked.waitFor();
    assert.match(await panel.innerText(),/第 4 条[^\n]*合成记录 4/);
    assert.doesNotMatch(await panel.innerText(),/重试入队|重试未发送/);
    page.once('dialog',d=>d.dismiss());await checked.click();
    assert.equal(await checked.isVisible(),true);
    page.once('dialog',d=>d.accept());await checked.click();
    await checked.waitFor({state:'detached'});
    assert.match(await panel.innerText(),/结果未知 · 已核对/);
    assert.doesNotMatch(await panel.innerText(),/发送待核对|待核对 · 已核对/);
    for(const status of ['failed','rejected','unknown']){
      const mixed=await page.evaluate(status=>delivery([{status:'sent'},{status:'unknown',reviewedAt:'T'},{status}]),status);
      assert.match(mixed,status==='unknown'?/发送待核对/:/回复失败/);
      assert.doesNotMatch(mixed,/已核对/);
    }
    await page.keyboard.press('Escape');
    await badge(1);
    await review.waitFor({state:'detached'});
    await result.click();
    assert.equal(await result.evaluate(el=>el.closest('section').dataset.section),'closed');
    assert.equal((await get('config')).automationProvider,'codebuddy');
    assert.equal(allowed.length,1);
    await check('attention-delivered');
    assert.deepEqual(errors,[]);
    console.log('统一待办 · 旧信、已读、断线、跨助手授权、处理中、实际回执、手机与深色模式通过');
  }catch(error){
    console.error('当前界面',await page.locator('main').innerText().then(s=>s.slice(-480)),errors);
    console.error(await page.locator('#toast').textContent());
    await snap('attention-failure');throw error;
  }
};
