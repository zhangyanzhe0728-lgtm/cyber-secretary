'use strict';
// 使用实际工作台页面和输入框。只模拟安装器响应与设备状态，不下载程序，也不重启工作台。
const assert=require('node:assert/strict');
const settings=require('./open_settings.cjs');

module.exports=async function({url,page,get,snap,errors}){
  page.setDefaultTimeout(20000);
  const version=url+'api/version', initial=await get('version');
  const headers={'X-Workspace-Instance':initial.instance};
  const state={...initial,desktop:true,paused:false,empty:false,previous:'0.15.0'};
  const target='99.0.0', pending='请先核对这份临时草稿';
  const calls=[],bad=[];
  let reviewed=0,attempts=0,restarts=0,discarded=0,release,inspections=0,holdProbe,damaged=false;
  await page.route(version,async route=>{
    const req=route.request();
    if(req.method()==='GET')return route.fulfill({headers,json:state});
    const {action,ticket}=req.postDataJSON();
    calls.push(action);
    if(action==='check'){
      if(damaged){
        damaged=false;
        state.downloaded=null;
        return route.fulfill({headers,status:400,json:{error:'安装内容未通过复核，请重新检查更新并下载。'}});
      }
      return route.fulfill({headers,json:{version:target,size:123456,downloaded:!!state.downloaded,ticket:'check-'+ ++reviewed}});
    }
    if(action==='install'){
      if(ticket!=='check-'+reviewed)bad.push(action);
      attempts++;
      if(attempts<=2)await new Promise(resolve=>{release=resolve});
      state.downloaded=target;
      return route.fulfill({headers,json:{ticket:'build-'+attempts}});
    }
    if(action==='activate'){
      if(ticket!=='build-'+attempts)bad.push(action);
      if(++restarts===1){
        state.phoneDraft={blocked:true};
        return route.fulfill({headers,status:400,json:{error:'仍有手机草稿待处理。'}});
      }
      return route.fulfill({headers,json:{switching:true}});
    }
    bad.push(action);
    return route.abort();
  });
  await page.route(url+'api/phone',async route=>{
    const data=route.request().postDataJSON();
    if(data.action==='maintenanceDrafts'){
      inspections++;
      const phoneDraft=state.phoneDraft||null;
      if(holdProbe)await holdProbe;
      return route.fulfill({headers,json:{phoneDraft}});
    }
    if(data.action==='dismiss'&&data.id==='sample'){
      discarded++;
      state.phoneDraft=null;
      return route.fulfill({headers,json:{ok:true}});
    }
    if(data.action!=='status')bad.push(data.action);
    const drafts=state.phoneDraft?.expiresAt?[{id:'sample',text:pending,deviceName:'测试手机',expiresAt:state.phoneDraft.expiresAt}]:[];
    return route.fulfill({headers,json:{roleId:'default',roleName:'我的秘书',port:8877,devices:[],pending:[],queries:[],targets:[],drafts}});
  });
  const button=name=>page.locator('[data-maintain="'+name+'"]');
  const open=async()=>{
    await settings(page);
    await page.click('nav [data-view=version]');
  };
  async function install(){
    await button('check').click();
    await button('install').waitFor();
    if(state.downloaded)assert.match(await button('install').textContent(),/确认更新并重启/);
    await button('install').click();
  }
  async function beginDownload(){
    // 看到实际下载请求后再离开页面，确保测到的是下载途中新增草稿和切页。
    const started=page.waitForRequest(r=>r.url()===version&&r.method()==='POST'&&r.postDataJSON().action==='install');
    await Promise.all([started,install()]);
  }
  async function finishDownload(){
    assert(release);
    release();
    release=null;
    await button('check').waitFor();
    assert.equal(await button('check').textContent(),'继续更新');
    assert.equal(restarts,0);
  }
  await page.goto(url);
  const ready=()=>page.waitForFunction(()=>secretaryHistoryLoaded&&!connections.busy()&&conversation.provider);
  await ready();
  await open();
  await beginDownload();
  await page.click('nav [data-view=secretary-chat]');
  await page.fill('#owner-text',pending);
  await open();
  await finishDownload();
  assert.match(await page.textContent('#version-panel'),/会话中还有草稿/);
  // 即使重新确认，也不应覆盖输入中途新增的内容。
  await install();
  await button('home').click();
  assert.equal(await page.inputValue('#owner-text'),pending);
  assert.equal(attempts,1);
  await page.fill('#owner-text','');

  // 已下载同一包，重启前曾离开又回来，必须再次明确确认。
  await open();
  await beginDownload();
  await page.click('nav [data-view=secretary-chat]');
  await open();
  await finishDownload();
  assert.match(await page.textContent('#version-panel'),/已离开更新页/);
  await page.reload();
  await ready();
  await button('check').waitFor();
  assert.equal(await button('check').textContent(),'继续更新');
  await install();
  await button('back').waitFor();
  assert.equal(restarts,1);
  assert(await button('check').isDisabled());
  assert(await button('askQuit').isDisabled());
  assert.equal(await button('drafts').count(),0);
  assert.match(await page.textContent('#version-panel'),/原秘书/);
  assert(!(await page.textContent('#version-panel')).includes(pending));
  assert.deepEqual(errors,[version+' 400']);
  errors.length=0;

  // 别的秘书或页面完成处理，停留在维护页也能自动解除阻塞。晚到的复查不能覆盖确认页。
  assert(await button('previous').isDisabled());
  state.phoneDraft=null;
  await page.locator('[data-maintain=check]:enabled').waitFor();
  assert(await button('previous').isEnabled());
  assert(await button('askQuit').isEnabled());
  assert(inspections>0);
  let releaseProbe;
  holdProbe=new Promise(resolve=>{releaseProbe=resolve});
  state.phoneDraft={blocked:true};
  const before=inspections;
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
  for(let n=0;n<100&&inspections===before;n++)await page.waitForTimeout(25);
  assert(inspections>before);
  await button('askQuit').click();
  await button('quit').waitFor();
  const checked=page.waitForResponse(r=>r.url()===url+'api/phone'&&r.request().postDataJSON()?.action==='maintenanceDrafts');
  releaseProbe();
  await checked;
  holdProbe=null;
  assert(await button('quit').isVisible());
  await button('back').click();
  await page.locator('[data-maintain=askQuit]:disabled').waitFor();

  // 当前页可见的截止时间临近，按服务器复查结果解锁，不能由客户端时钟自行解锁。
  state.phoneDraft={blocked:true,expiresAt:Date.now()+1000};
  await button('back').click();
  await button('drafts').waitFor();
  assert(await button('back').isVisible());
  state.phoneDraft=null;
  await page.locator('[data-maintain=check]:enabled').waitFor({timeout:3500});
  assert(await button('askQuit').isEnabled());

  // 只有在当前页面可处理的草稿才显示截止时间和入口。
  state.phoneDraft={blocked:true,expiresAt:Date.now()+120000};
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
  await button('drafts').waitFor();
  const by=await page.evaluate(at=>window.phoneDeadline(at),state.phoneDraft.expiresAt);
  assert((await page.textContent('#version-panel')).includes(by));
  for(const width of [320,1280]){
    await page.setViewportSize({width,height:825});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    await snap('maintenance-'+width);
  }
  await button('drafts').click();
  await page.locator('.phone-deadline').waitFor();
  assert((await page.textContent('.phone-deadline')).includes(by));
  page.once('dialog',d=>d.dismiss());
  await page.click('[data-device-op=dismiss]');
  await page.locator('#phone-close:enabled').waitFor();
  assert.equal(discarded,0);
  page.once('dialog',d=>d.accept());
  await page.click('[data-device-op=dismiss]');
  await page.locator('[data-device-op=dismiss]').waitFor({state:'detached'});
  await page.click('#phone-close');
  await button('drafts').waitFor({state:'detached'});
  assert.equal(discarded,1);
  assert.equal(restarts,1);
  assert(await button('check').isEnabled());
  damaged=true;
  await button('check').click();
  await page.getByText('安装内容未通过复核',{exact:false}).waitFor();
  assert.equal(await button('check').textContent(),'检查更新');
  assert.equal(await button('install').count(),0);
  assert.equal(restarts,1);
  assert.deepEqual(errors,[version+' 400']);
  errors.length=0;
  await install();
  await page.getByText('正在核对并重启',{exact:false}).waitFor();
  assert.equal(restarts,2);
  assert.equal(calls.filter(c=>c==='check').length,6);
  assert.deepEqual(bad,[]);
  assert.deepEqual(errors,[]);
  console.log('维护恢复通过 · 中途新增输入、离开又返回、重新确认、跨秘书阻塞、截止时间与明确放弃');
};
