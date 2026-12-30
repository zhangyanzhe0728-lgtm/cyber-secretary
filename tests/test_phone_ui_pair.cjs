'use strict';
// 两个隔离浏览器上下文仅连接临时目录中的真工作台与独立设备入口。助手沿用离线替身。
const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const {once}=require('node:events');
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),net=require('node:net');
const {chromium}=require('playwright-core');
const settings=require('./open_settings.cjs');
const plan=require('../examples/delivery.json');
const subscription=plan.subscriptions[0];
const hit=plan.samples.find(s=>s.hits.includes(subscription.id)).event;
const scratchRoot=fs.realpathSync(os.tmpdir());
const scratch=fs.mkdtempSync(path.join(scratchRoot,'secretary-pair-ui-'));
const issues=[];
let browser,child,desk,phone,startup,modelPort,bridgePort,stage='启动',messages=0,confirmations=0;
async function start(){
  const sockets=[net.createServer(),net.createServer()];
  const ports=await Promise.all(sockets.map(async socket=>{
    socket.listen(0,'127.0.0.1');
    await once(socket,'listening');
    return socket.address().port;
  }));
  await Promise.all(sockets.map(socket=>new Promise(resolve=>socket.close(resolve))));
  const port=ports[0];
  bridgePort=ports[1];
  const system=Object.fromEntries(Object.entries(process.env).filter(([k])=>!/^(CYBER_SECRETARY_|SECRETARY_UI_)/i.test(k)));
  const env={...system,CYBER_SECRETARY_PHONE_PORT:String(port),CYBER_SECRETARY_QWEN_PORT:String(bridgePort),
    SECRETARY_UI_FIRST:'both',SECRETARY_UI_DELIVERY:'1',SECRETARY_UI_CONTROL:'stdin',SECRETARY_UI_MODEL:'1'};
  child=spawn(process.env.PYTHON||'python',['-B','-X','utf8','-u','tests/ui_fixture.py','--port','0',
    '--config',path.join(scratch,'config.json')],{cwd:path.resolve(__dirname,'..'),windowsHide:true,
    env,stdio:['pipe','pipe','pipe']});
  child.stderr.setEncoding('utf8');
  child.stderr.on('data',chunk=>{
    if(chunk.includes('Exception in thread')||chunk.includes('Traceback'))issues.push('工作台异常');
  });
  const desktop=await new Promise((resolve,reject)=>{
    let output='';
    startup=setTimeout(()=>reject(Error()),25000);
    child.stdout.setEncoding('utf8');
    child.stdout.on('data',chunk=>{
      output=(output+chunk).slice(-2048);
      const url=output.match(/http:\/\/127\.0\.0\.1:\d+\//)?.[0];
      modelPort=output.match(/MODEL_PORT=(\d+)/)?.[1];
      if(url&&modelPort)resolve(url);
    });
    child.on('error',reject);
    child.on('exit',()=>reject(Error()));
  });
  clearTimeout(startup);
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true,args:['--mute-audio']});
  const device='http://127.0.0.1:'+port+'/';
  async function tab(base,width){
    const ctx=await browser.newContext({viewport:{width,height:820}});
    await ctx.route('**/*',route=>{
      const request=route.request(),url=request.url();
      if(!url.startsWith(base)){issues.push('非预期来源');return route.abort()}
      if(url===desktop+'api/workspace'&&request.postDataJSON()?.op==='ownerMessage')messages++;
      if(url===device+'api/mobile'&&request.postDataJSON()?.action==='confirm')confirmations++;
      return route.continue();
    });
    const page=await ctx.newPage();
    page.setDefaultTimeout(25000);
    page.on('pageerror',()=>issues.push('页面脚本异常'));
    page.on('dialog',d=>d.accept());
    return page;
  }
  desk=await tab(desktop,1366);
  phone=await tab(device,390);
  await desk.goto(desktop);
  await ready('default');
  return device;
}
async function stop(){
  clearTimeout(startup);
  if(browser)await browser.close();
  if(child&&child.exitCode===null&&child.signalCode===null){
    const ended=once(child,'exit');
    child.stdin.end();
    const timer=setTimeout(()=>child.kill(),15000);
    try{await ended}finally{clearTimeout(timer)}
  }
  if(fs.realpathSync(scratch)===scratch&&path.dirname(scratch)===scratchRoot&&
    path.basename(scratch).startsWith('secretary-pair-ui-'))
    fs.rmSync(scratch,{recursive:true,force:true,maxRetries:3});
}
function ready(role,page=desk){
  return page.waitForFunction(id=>document.readyState!=='loading'&&team.current()&&
    roleSession.roleId===id&&secretaryHistoryLoaded&&!firstUse.detecting()&&
    !connections.busy()&&firstUse.ready(connections.current()),role);
}
async function switchRole(role){
  await desk.click('#team-roster button[data-key="'+role+'"]');
  await ready(role);
}
async function selectProvider(provider){
  await desk.click('#first-flag');
  if(provider==='api_'){
    await desk.click('#assistant-menu [data-model-open]');
    await desk.selectOption('#model-service','custom');
    await desk.fill('#model-custom','fixture');
    await desk.fill('#model-base','http://127.0.0.1:'+modelPort+'/v1');
    await desk.fill('#model-secret','browser-fixture-only');
    await desk.click('#model-test');
    await desk.click('#model-save:enabled');
  }else await desk.click('#assistant-list [data-assistant="'+provider+'"]');
  try{
    await desk.waitForFunction(key=>conversation.provider.startsWith(key)&&!connections.busy()&&
      !secretaryLoading&&firstUse.ready(connections.current()),provider);
  }catch(error){
    stage+=await desk.evaluate(key=>JSON.stringify({
      selected:conversation.provider.startsWith(key),busy:connections.busy(),loading:secretaryLoading,
      ready:firstUse.ready(connections.current()),editing:modelApi.active(),mode:firstUse.mode()
    }),provider);
    throw error;
  }
}
async function manage(page=desk){
  await settings(page);
  await page.click('nav [data-view=secretary]');
  await page.click('#phone-settings');
  await page.locator('#phone-content').waitFor();
}
async function fit(name){
  // 跳过所有显示配对码和一次性链接的页面。
  assert.equal(await desk.locator('#phone-url,.phone-code').count(),0);
  for(const [width,colorScheme] of [[320,'dark'],[1366,'light']]){
    await desk.setViewportSize({width,height:820});
    await desk.emulateMedia({colorScheme});
    assert(await desk.locator('#phone-panel').evaluate(el=>
      el.scrollWidth<=el.clientWidth+1&&document.documentElement.scrollWidth<=innerWidth+1));
    if(process.env.UI_OUTPUT)await desk.screenshot({path:path.join(process.env.UI_OUTPUT,'desktop-'+name+'-'+width+'.png'),animations:'disabled'});
  }
}
async function transfer(provider){
  stage='切换助手 '+provider;
  await selectProvider(provider);
  const text='保留该助手的手机草稿 '+provider;
  await phone.click('#another');
  await phone.fill('#text',text);
  await phone.click('#prepare');
  await phone.click('#confirm');
  await phone.locator('#withdraw').waitFor();
  if(provider==='api_'){
    // 模拟已选模型暂时不可用。不能先领走一份无法放入当前会话的草稿。
    await desk.evaluate(()=>{window.savedReady=firstUse.ready;firstUse.ready=()=>false});
  }
  await manage();
  if(provider==='api_'){
    await desk.locator('[data-device-op=chat]').waitFor();
    assert.equal(await desk.locator('[data-device-op=take]').count(),0);
    assert((await desk.textContent('#phone-drafts small')).includes('会话'));
    assert(await phone.isVisible('#withdraw'));
    await desk.evaluate(()=>{firstUse.ready=window.savedReady;delete window.savedReady});
    await desk.click('#phone-refresh');
  }
  let dropped=false;
  const dropCleanup=route=>{
    if(route.request().postDataJSON()?.action==='ackTake'&&!dropped){
      dropped=true;
      return route.abort('connectionfailed');
    }
    return route.fallback();
  };
  if(provider==='codebuddy')await desk.route('**/api/phone',dropCleanup);
  await desk.click('[data-device-op=take]');
  await desk.locator('#intent-dismiss').waitFor();
  assert.equal(await desk.inputValue('#owner-text'),text);
  assert(await desk.evaluate(key=>conversation.provider.startsWith(key),provider));
  await desk.click('#intent-dismiss');
  assert.equal(await desk.inputValue('#owner-text'),'');
  if(provider==='codebuddy'){
    stage='只清理已转入的暂存，不能第二次转入';
    await manage();
    assert(dropped);
    await desk.unroute('**/api/phone',dropCleanup);
    assert.equal(await desk.locator('[data-device-op=take]').count(),0);
    const tab=await desk.evaluate(()=>roleSession.tabId);
    const saved=await desk.evaluate(()=>JSON.parse(sessionStorage.getItem(
      roleSession.key+'.phoneImported.'+roleSession.roleId+'.'+roleSession.tabId)));
    assert.equal(saved.length,1);
    assert.match(saved[0],/^[a-f0-9]{32}$/);
    assert(!await desk.evaluate(t=>JSON.stringify(sessionStorage).includes(t),text));
    await desk.reload();
    await ready('default');
    assert.equal(await desk.evaluate(()=>roleSession.tabId),tab);
    await manage();
    await desk.locator('[data-device-op=ackTake]').waitFor();
    assert.equal(await desk.locator('[data-device-op=take],.phone-text').count(),0);
    await desk.click('[data-device-op=ackTake]');
    await desk.locator('[data-device-op=ackTake]').waitFor({state:'detached'});
    assert(!await desk.evaluate(id=>JSON.stringify(sessionStorage).includes(id),saved[0]));
    await desk.click('#phone-close');
    await desk.click('nav [data-view=secretary-chat]');
    assert.equal(await desk.inputValue('#owner-text'),'');
  }
  await phone.waitForFunction(()=>document.querySelector('#state').textContent==='电脑已处理草稿');
  assert.equal(messages,0);
}
async function compareTargets(){
  stage='按配置选择事项';
  const arrive=()=>desk.evaluate(({sourceId,data})=>ws('manualRequest',{sourceId,text:data.text,
    requestKey:crypto.randomUUID(),revision:config.revision}),hit);
  const first=await arrive();
  assert.equal(first.state,'queued');
  await phone.click('#another');
  await phone.click('#allowed summary');
  await phone.locator('#phrases button').first().click();
  await phone.click('#prepare');
  await phone.locator('#review').waitFor();
  assert.equal(await phone.textContent('#confirm'),'确认查询');
  const preview=await phone.textContent('#preview-label');
  assert(preview.includes(first.id.slice(0,8)));
  stage='同一订阅到来新事项后重新核对';
  const second=await arrive();
  assert.equal(second.state,'queued');
  assert.equal(await phone.textContent('#preview-label'),preview);
  await phone.click('#edit');
  await phone.click('#prepare');
  await phone.locator('#review').waitFor();
  assert((await phone.textContent('#preview-label')).includes(second.id.slice(0,8)));
  await phone.click('#edit');
  assert.equal(confirmations,3);
}
async function loseTakeResponse(original,text,action='take'){
  stage='模拟领取回执丢失，原工作台可以继续核对 '+action;
  await desk.evaluate(action=>{
    window.takeConfirmed=false;
    const originalFetch=window.fetch;
    window.fetch=async(...args)=>{
      const response=await originalFetch(...args);
      if(String(args[0]).endsWith('/api/phone')&&JSON.parse(args[1].body).action===action&&response.ok){
        window.fetch=originalFetch;
        const data=await response.json();
        window.takeConfirmed=action==='take'?typeof data.text==='string':data.ok===true;
        throw new TypeError('模拟草稿领取回执中断');
      }
      return response;
    };
  },action);
  await desk.click('[data-device-op=take]');
  await desk.locator('#phone-error:not(:empty)').waitFor();
  assert.equal(await desk.evaluate(()=>window.takeConfirmed),true,await desk.textContent('#phone-error'));
  assert.equal(await desk.inputValue('#owner-text'),original);
  await desk.click('#phone-refresh');
  await desk.getByText('已领取，等待转入',{exact:false}).waitFor();
  assert.equal(await desk.textContent('.phone-text'),text);
  assert.equal(messages,0);
}
async function revokeWhileTaking(original){
  stage='同一秘书的另一标签页解除配对，旧领取响应不能转入会话';
  await phone.click('#prepare');
  await phone.click('#confirm');
  await phone.locator('#withdraw').waitFor();
  await desk.locator('[data-device-op=take]').waitFor();
  await desk.evaluate(()=>{
    const originalFetch=window.fetch;
    window.fetch=async(...args)=>{
      const response=await originalFetch(...args);
      if(String(args[0]).endsWith('/api/phone')&&JSON.parse(args[1].body).action==='take'&&response.ok){
        window.fetch=originalFetch;
        await new Promise(resolve=>{window.releaseTake=resolve});
      }
      return response;
    };
  });
  await desk.click('[data-device-op=take]');
  await desk.waitForFunction(()=>typeof window.releaseTake==='function');
  const other=await desk.context().newPage();
  other.on('dialog',d=>d.accept());
  try{
    await other.goto(new URL('/',desk.url()).href);
    await ready('default',other);
    assert.notEqual(await desk.evaluate(()=>roleSession.tabId),await other.evaluate(()=>roleSession.tabId));
    await manage(other);
    assert(!await other.isVisible('#phone-drafts'));
    await other.click('[data-device-op=revoke]');
    await other.locator('[data-device-op=revoke]').waitFor({state:'detached'});
  }finally{
    await other.close();
  }
  const denied=desk.waitForResponse(r=>r.url().endsWith('/api/phone')&&r.request().postDataJSON()?.action==='finishTake');
  await desk.evaluate(()=>window.releaseTake());
  assert.equal((await denied).status(),409);
  await desk.locator('#phone-error:not(:empty)').waitFor();
  assert.match(await desk.textContent('#phone-error'),/已失效.*未转入/);
  assert.equal(await desk.inputValue('#owner-text'),original);
  assert(!await desk.isVisible('#intent-dismiss'));
  assert(!await desk.isVisible('#phone-drafts'));
  await desk.click('#phone-refresh');
  await desk.locator('[data-device-op=revoke]').waitFor({state:'detached'});
  assert(!await desk.isVisible('#phone-drafts'));
}
async function singleReload(){
  stage='单秘书领取后整页刷新';
  assert.equal(await desk.evaluate(()=>team.multiple()),false);
  const tabId=await desk.evaluate(()=>roleSession.tabId);
  const text='只靠领取凭据取回，不写入浏览器存储';
  await manage();
  await desk.click('#phone-local');
  await phone.goto(await desk.inputValue('#phone-url'));
  await phone.click('#pair');
  await desk.check('[data-match]');
  await desk.click('[data-device-op=approve]');
  await phone.fill('#text',text);
  await phone.click('#prepare');
  await phone.click('#confirm');
  await phone.locator('#withdraw').waitFor();
  await desk.locator('[data-device-op=take]').waitFor();
  await loseTakeResponse('',text);
  await phone.waitForFunction(()=>document.querySelector('#state').textContent==='电脑已领取草稿');
  assert(!await phone.isVisible('#withdraw'));
  await phone.click('#another');
  await phone.locator('#editor').waitFor();
  assert.equal(await phone.inputValue('#text'),'');
  await desk.reload();
  await ready('default');
  assert.equal(await desk.evaluate(()=>roleSession.tabId),tabId);
  assert(!await desk.evaluate(word=>JSON.stringify(sessionStorage).includes(word),text));
  await manage();
  assert.equal(await desk.textContent('.phone-text'),text);
  await desk.click('[data-device-op=dismiss]');
  await desk.locator('[data-device-op=take]').waitFor({state:'detached'});
  await desk.click('#phone-close');
  await desk.click('nav [data-view=secretary-chat]');
  const original='解除配对不能覆盖这份原稿';
  await desk.fill('#owner-text',original);
  await manage();
  await phone.fill('#text','另一标签页解配后不能转入这份内容');
  await revokeWhileTaking(original);
  await phone.locator('#offline').waitFor();
  await phone.goto('about:blank');
  await desk.click('#phone-close');
  await desk.click('nav [data-view=secretary-chat]');
  assert.equal(await desk.inputValue('#owner-text'),original);
  await desk.fill('#owner-text','');
  assert.equal(messages,0);
  assert.equal(confirmations,2);
  confirmations=0;
}
async function run(){
  const device=await start();
  await singleReload();
  const original='电脑上已有的草稿',text='这段文字只填入原会话 <img> & 不派单';
  stage='建立隔离秘书';
  await desk.click('#team-add');
  await desk.fill('#team-name','另一位秘书');
  await desk.fill('#team-note','用于验证各自独立的设备。');
  await desk.click('#team-save');
  await desk.waitForFunction(()=>document.readyState!=='loading'&&roleSession.roleId!=='default');
  const other=await desk.evaluate(()=>roleSession.roleId);
  await ready(other);
  await switchRole('default');
  stage='打开设备管理';
  await desk.fill('#owner-text',original);
  await manage();
  await fit('pair');
  stage='本机桥接邀请与撤销';
  await desk.click('#phone-bridge summary');
  await desk.click('#phone-connect-bridge');
  await desk.locator('#phone-cancel').waitFor();
  assert.equal(await desk.locator('#phone-url').count(),0);
  await desk.click('#phone-cancel');
  await desk.click('#phone-connect-bridge');
  await desk.locator('#phone-cancel').waitFor();
  // 独立本机端口模拟 MCP 的配对握手。此测试没有安装、启动或登录 Qwen。
  const bridge=await desk.request.post('http://127.0.0.1:'+bridgePort+'/api/bridge',
    {headers:{'X-Voice-Bridge':'1'},data:{action:'pair'},maxRedirects:0});
  assert(bridge.ok());
  await desk.locator('[data-match]').waitFor();
  assert((await bridge.json()).code===(await desk.textContent('.phone-code')));
  assert.equal(await desk.locator('[data-query],[data-announce],[data-cloud]').count(),0);
  await desk.check('[data-match]');
  await desk.click('[data-device-op=approve]');
  await desk.locator('[data-device-op=revoke]').waitFor();
  assert((await desk.textContent('#phone-devices')).includes('只交草稿'));
  await desk.click('[data-device-op=revoke]');
  await desk.locator('[data-device-op=revoke]').waitFor({state:'detached'});
  await desk.click('#phone-bridge summary');
  stage='私网二维码';
  await desk.fill('#phone-origin','https://voice.example.invalid');
  await desk.click('#phone-invite');
  await desk.locator('#phone-url').waitFor();
  if(await desk.locator('#phone-invitation img').count()){
    await desk.waitForFunction(()=>document.querySelector('#phone-invitation img')?.naturalWidth>0);
  }else assert(!process.env.SECRETARY_TEST_REQUIRE_QR);
  await desk.click('#phone-cancel');
  stage='从已启用订阅添加只读查询';
  await desk.click('#phone-options summary');
  await desk.selectOption('#phone-target',subscription.id);
  await desk.fill('#phone-query-name','状态查询');
  await desk.fill('#phone-phrases','核对进展|查看最近进度');
  await desk.click('#phone-save-query');
  await desk.waitForFunction(()=>!document.querySelector('#phone-options').open&&
    !document.querySelector('#phone-refresh').disabled);
  await desk.click('#phone-local');
  stage='真实浏览器端口配对';
  const url=await desk.inputValue('#phone-url');
  assert(url.startsWith(device+'#pair='));
  await phone.goto(url);
  await phone.locator('#pair').waitFor();
  assert(await phone.evaluate(()=>!location.hash));
  await phone.fill('#name','设备 <校对>');
  await phone.click('#pair');
  await phone.locator('#pending').waitFor();
  await desk.locator('[data-match]').waitFor();
  assert((await phone.textContent('#code'))===(await desk.textContent('.phone-code')));
  assert.equal(await desk.locator('#phone-url').count(),0);
  assert(await desk.isDisabled('[data-device-op=approve]'));
  assert.equal(await desk.inputValue('[data-query]'),'');
  await desk.selectOption('[data-query]',{label:'状态查询'});
  const readOnly=await desk.inputValue('[data-query]');
  const scope=await desk.textContent('[data-scope]');
  assert(scope.includes(subscription.id)&&scope.includes(subscription.name));
  assert((await desk.textContent('[data-phrases]')).includes('核对进展'));
  assert(!await desk.isChecked('[data-announce]'));
  await desk.check('[data-match]');
  await desk.click('[data-device-op=approve]');
  await phone.locator('#editor').waitFor();
  stage='核对配置与授权';
  await phone.click('#allowed summary');
  assert.deepEqual(await phone.locator('#phrases button').allTextContents(),['核对进展','查看最近进度']);
  assert(!await phone.isVisible('#cue'));
  await desk.click('#phone-close');
  await desk.click('nav [data-view=secretary-chat]');
  stage='核对草稿';
  await phone.fill('#text',text);
  await phone.click('#prepare');
  await phone.locator('#review').waitFor();
  assert.equal(confirmations,0);
  assert.equal(await phone.textContent('#confirm'),'提交草稿');
  await phone.click('#confirm');
  await phone.locator('#withdraw').waitFor();
  assert.equal(confirmations,1);
  stage='其他秘书不展示设备和待领草稿';
  await switchRole(other);
  await manage();
  assert(!await desk.isVisible('#phone-devices'));
  assert(!await desk.isVisible('#phone-drafts'));
  assert(!await desk.isVisible('#phone-incoming'));
  await desk.click('#phone-options summary');
  assert(await desk.isVisible('#phone-no-target'));
  await desk.click('#phone-close');
  await switchRole('default');
  stage='会话内提醒';
  const phoneRoute='**/api/phone';
  const disconnect=route=>route.request().postDataJSON()?.action==='status'?route.abort('connectionfailed'):route.fallback();
  await desk.route(phoneRoute,disconnect);
  await desk.click('#phone-incoming');
  await desk.locator('#phone-error:not(:empty)').waitFor();
  assert((await desk.textContent('#phone-error')).includes('刷新'));
  assert(await phone.isVisible('#withdraw'));
  await desk.unroute(phoneRoute,disconnect);
  await desk.click('#phone-refresh');
  await desk.locator('[data-device-op=take]').waitFor();
  assert.equal(await desk.textContent('.phone-text'),text);
  assert.equal(await desk.locator('.phone-text img').count(),0);
  const deadline=(await desk.textContent('.phone-deadline')).match(/请在 (.+?) 前处理/);
  assert(deadline&&(await phone.textContent('#receipt-note')).includes('请在 '+deadline[1]+' 前用电脑领取'));
  await fit('draft');
  await loseTakeResponse(original,text);
  await loseTakeResponse(original,text,'finishTake');
  stage='领取草稿，保留原稿';
  await desk.click('[data-device-op=take]');
  await desk.locator('#intent-dismiss').waitFor();
  assert.equal(await desk.inputValue('#owner-text'),text);
  await desk.click('#intent-dismiss');
  assert.equal(await desk.inputValue('#owner-text'),original);
  await phone.waitForFunction(()=>document.querySelector('#state').textContent==='电脑已处理草稿');
  assert.equal(await phone.textContent('#state'),'电脑已处理草稿');
  assert.equal(messages,0);
  await transfer('codebuddy');
  await transfer('api_');
  await selectProvider('codex');
  assert.equal(await desk.inputValue('#owner-text'),original);
  await compareTargets();
  stage='停用查询，原授权失效';
  await settings(desk);
  await desk.click('nav [data-view=subscriptions]');
  await desk.click('[data-op=toggleSub][data-key="'+readOnly+'"]');
  await desk.waitForFunction(id=>!subBy(id).enabled,readOnly);
  await phone.locator('#offline').waitFor();
  assert.equal(await phone.evaluate(()=>sessionStorage.length),0);
  assert.equal(await phone.inputValue('#text'),'');
  await manage();
  await desk.locator('.phone-invalid').waitFor();
  await desk.click('[data-device-op=revoke]');
  await desk.locator('[data-device-op=revoke]').waitFor({state:'detached'});
  stage='仅草稿配对与主动解除';
  if(!await desk.isVisible('#phone-local'))await desk.click('#phone-connect summary');
  await desk.click('#phone-local');
  await phone.goto(await desk.inputValue('#phone-url'));
  await phone.click('#pair');
  await desk.check('[data-match]');
  await desk.click('[data-device-op=approve]');
  await phone.locator('#editor').waitFor();
  assert(!await phone.isVisible('#allowed'));
  await phone.fill('#text','撤销后应清空这份内容');
  await desk.click('[data-device-op=revoke]');
  await desk.locator('[data-device-op=revoke]').waitFor({state:'detached'});
  await phone.locator('#offline').waitFor();
  assert.equal(await phone.evaluate(()=>sessionStorage.length),0);
  assert.equal(await phone.inputValue('#text'),'');
  assert.equal(confirmations,3);
  assert.equal(messages,0);
  assert.deepEqual(issues,[]);
  console.log('电脑与手机独立入口联调通过，覆盖授权、秘书隔离、三种助手接收草稿、原稿恢复、原事项核对和解除配对。');
}
run().catch(error=>{
  // 不打印含配对链接的浏览器操作或网络日志。
  console.error('配对测试失败',stage,error.name,error.stack?.match(/test_phone_ui_pair\.cjs:\d+:\d+/)?.[0]);
  process.exitCode=1;
}).finally(stop);
