'use strict';
// node tests/test_start.cjs --workflows --manual-receipt [--codebuddy | --model-api]
const assert=require('node:assert/strict');
module.exports=async({page,url,get,snap,prefix,click,source,errors})=>{
  const text='例会在周三上午，帮我拟份通知',draft='这行留给下一件事，暂不发送';
  const review=page.locator('#manual-review'),home=page.locator('#manual-receipt');
  const close=async()=>{await page.click('#panel [data-close=panel]');await page.waitForSelector('#panel',{state:'hidden'})};
  const submit=async body=>{
    await page.fill('#manual-form textarea',body);
    await page.click('#manual-form button[type=submit]');
  };
  const letters=async()=>page.evaluate(async()=>(await ws('inbox',{action:'list'})).items.filter(i=>!i.target));
  const wait=async n=>{
    for(let attempt=0;attempt<100;attempt++){
      const items=await letters();
      if(items.length===n)return items;
      assert(items.length<n,'不应产生多余的原信');
      await page.waitForTimeout(200);
    }
    assert.fail('未收到预期的原信');
  };
  const posted=[],checks=[];
  let drop='after';
  await page.route(url+'api/workspace',async route=>{
    const data=route.request().postDataJSON();
    if(data.op==='manualReceipt'){
      assert.deepEqual(Object.keys(data).sort(),['op','requestKey','sourceId']);
      checks.push(data.requestKey);
    }
    if(data.op!=='manualRequest')return route.fallback();
    const lose=drop;drop='';
    posted.push(data);
    if(lose==='before')return route.abort('failed');
    if(!lose)return route.fallback();
    const response=await route.fetch();
    assert.equal(response.status(),200);
    await route.abort('failed');
  });
  await click('workflowManual');
  const processor=await page.evaluate(()=>providerLabel(config.automationProvider||team.defaultProvider()));
  assert((await page.innerText('#manual-routing')).includes(processor));
  await submit(text);
  await review.locator('[data-manual=check]:enabled').waitFor();
  await close();
  await page.fill('#owner-text',draft);
  await home.locator('[data-manual=check]:enabled').waitFor();
  assert(!await page.evaluate(t=>Object.values(sessionStorage).some(v=>v.includes(t)),text));
  await snap(prefix+'lost');
  const [letter]=await wait(1);
  await page.click('#manual-request');
  assert.equal(await page.locator('#manual-form').count(),0);
  await review.locator('[data-manual=check]').click();
  await review.locator('[data-manual=letter]').waitFor();
  await close();
  await page.setViewportSize({width:360,height:740});
  await page.emulateMedia({colorScheme:'dark'});
  await home.scrollIntoViewIfNeeded();
  assert(await home.evaluate(e=>e.scrollWidth<=e.clientWidth+1&&document.documentElement.scrollWidth<=innerWidth+1));
  await snap(prefix+'found');
  await home.locator('[data-manual=letter]').click();
  await page.waitForFunction(id=>document.querySelector('#mail-detail').innerText.includes('周三上午')&&
    document.querySelector('#mail-list [data-key="'+id+'"]'),letter.id);
  assert.deepEqual(checks,[posted[0].requestKey]);
  assert(!await page.evaluate(k=>Object.values(sessionStorage).some(v=>v.includes(k)),posted[0].requestKey));
  assert.equal(posted.length,1);
  assert.equal((await letters()).length,1);
  await page.setViewportSize({width:1366,height:900});
  await page.emulateMedia({colorScheme:'light'});
  await page.click('nav [data-view=secretary-chat]');
  assert.equal(await page.inputValue('#owner-text'),draft);
  assert(await page.evaluate(()=>!window.manualRequests.hasPending()));
  await home.locator('[data-manual=dismiss]').click();
  await page.fill('#owner-text','');

  // 相同正文允许明确新发。请求在到达服务前丢失，重试只能使用原标识。
  drop='before';
  await page.click('#manual-request');
  await submit(text);
  await review.locator('[data-manual=check]:enabled').click();
  await review.locator('[data-manual=retry]').waitFor();
  assert.equal(posted.length,2);
  assert.notEqual(posted[1].requestKey,posted[0].requestKey);
  assert.equal((await letters()).length,1);
  await review.locator('[data-manual=retry]').click();
  await page.waitForFunction(()=>!window.manualRequests.hasPending());
  assert.deepEqual(posted[2],posted[1]);
  await review.locator('[data-manual=dismiss]').click();
  await wait(2);

  // 工作台刷新只保留原秘书的核对标识，不恢复敏感正文，也绝不因页面加载而重发。
  drop='after';
  await page.click('#manual-request');
  await submit('例会在周四下午，请拟一份内部通知');
  await review.locator('[data-manual=check]:enabled').waitFor();
  await close();await wait(3);
  await page.reload();
  await home.locator('[data-manual=check]').click();
  await home.locator('[data-manual=letter]').waitFor();
  assert.equal(checks.at(-1),posted[3].requestKey);
  assert.equal(posted.length,4);
  await home.locator('[data-manual=dismiss]').click();

  // 通用入口仅在唯一可选来源时预选，明确选择的暂停入口不可自动替换。
  const doc=await get('config');
  const other='second-example';
  doc.sources.push({kind:'manual',id:other,name:'另一份示例',config:{}});
  doc.subscriptions.push({id:'second-example-sub',name:'核对材料',enabled:true,tools:[],delivery:'internal',
    match:{sourceId:other,type:'manual.request'},rules:[{title:'处理',rules:['只核对本次合成材料。']}]});
  await page.evaluate(next=>save(next),doc);
  await page.click('#manual-request');
  assert.equal(await page.inputValue('#manual-form select'),'');
  assert(await page.isDisabled('#manual-form button[type=submit]'));
  await close();
  const next=await get('config');
  next.subscriptions.filter(s=>s.match.sourceId===source).forEach(s=>s.enabled=false);
  await page.evaluate(value=>save(value),next);
  await page.click('#manual-request');
  assert.equal(await page.inputValue('#manual-form select'),other);
  assert(!await page.isDisabled('#manual-form button[type=submit]'));
  await close();
  await page.evaluate(id=>actions.manual(id),source);
  assert.equal(await page.inputValue('#manual-form select'),source);
  assert(await page.isDisabled('#manual-form button[type=submit]'));
  await close();
  assert.equal(posted.length,4);

  // 受理前断线，分工改变。确认时展示新接收方，只按原标识重试一次。
  const change=data=>page.evaluate(async data=>ws('team',{...data,revision:(await api('config')).revision}),data);
  const provider=await page.evaluate(()=>conversation.provider);
  const {savedId}=await change({action:'save',roleId:'',automationProvider:provider,name:'核对秘书',
    instructions:'',paused:false});
  const assign=roleId=>change({action:'assign',roleId,subscriptionId:'second-example-sub',allow:true});
  await page.evaluate(async()=>{await team.refresh(true);await team.reloadConfiguration()});
  drop='before';
  await page.click('#manual-request');
  await submit('分工变化前没有送达');
  await review.locator('[data-manual=check]:enabled').click();
  await review.locator('[data-manual=retry]').waitFor();
  await assign(savedId);
  const prompts=[];
  page.on('dialog',d=>prompts.push(d.message()));
  await review.locator('[data-manual=retry]').click();
  await page.waitForFunction(()=>!window.manualRequests.hasPending());
  const recipient=await page.evaluate(id=>providerLabel(id),provider);
  assert(prompts.some(m=>m.includes('配置已变化')&&m.includes('核对秘书')&&m.includes(recipient)));
  assert.equal(posted[5].requestKey,posted[4].requestKey);
  assert(posted[5].revision>posted[4].revision);
  await review.locator('[data-manual=dismiss]').click();

  // 本人从甲提交、乙收件。改派后仍按原归属跳转，只移交查询所需的标识。
  await page.evaluate(async()=>{await team.refresh(true);await team.reloadConfiguration()});
  drop='after';
  const secret='不可移交正文的合成材料';
  await page.click('#manual-request');
  await submit(secret);
  await review.locator('[data-manual=check]:enabled').waitFor();
  await assign('default');
  const response=page.waitForResponse(r=>r.url()===url+'api/workspace'&&r.request().postDataJSON()?.op==='manualReceipt');
  await review.locator('[data-manual=check]').click();
  const denied=await response;
  assert.equal(denied.status(),403);
  assert.equal(errors.shift(),url+'api/workspace 403');
  assert.deepEqual(Object.keys(await denied.json()).sort(),['error','originalRole']);
  await review.locator('[data-manual=switch]').click();
  await page.waitForFunction(id=>typeof roleSession!=='undefined'&&roleSession.roleId===id,savedId);
  await home.locator('[data-manual=check]').waitFor();
  assert(!await page.evaluate(t=>Object.values(sessionStorage).some(v=>v.includes(t)),secret));
  assert(!(await home.textContent()).includes(secret));
  await home.locator('[data-manual=check]').click();
  await page.waitForFunction(()=>!window.manualRequests.hasPending());
  assert.equal(checks.at(-1),posted[6].requestKey);
  assert.equal(posted.length,7);
  await home.locator('[data-manual=dismiss]').click();

  // 已收件的交付范围冲突需由本人处理，不能在原表单再次按新标识派单。
  const conflict=await get('config');
  const sub=conflict.subscriptions.find(s=>s.id==='second-example-sub');
  conflict.subscriptions.push({...sub,id:'ask-before-delivery',name:'另一条交付要求',delivery:'ask'});
  await page.evaluate(value=>save(value),conflict);
  await page.click('#manual-request');
  await submit('仅提交一次的交付冲突');
  await review.getByText('已收件，等待核对').waitFor();
  assert.equal(await page.locator('#manual-form,[data-manual=retry]').count(),0);
  await review.locator('[data-manual=check]').click();
  await review.locator('[data-manual=switch]').waitFor();
  assert.equal(errors.shift(),url+'api/workspace 403');
  assert.equal(posted.length,8);
};
