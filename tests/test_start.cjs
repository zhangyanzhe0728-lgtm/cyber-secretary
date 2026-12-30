'use strict';
const mockReply=require('./fixture_response.cjs');
const assert=require('node:assert/strict');
const {chromium}=require('playwright-core');
const {spawn}=require('node:child_process');
const path=require('node:path');
const fs=require('node:fs');
const os=require('node:os');
const {once}=require('node:events');

async function start(){
  const root=path.resolve(__dirname,'..');
  const tmpRoot=fs.realpathSync(os.tmpdir());
  const scratch=fs.mkdtempSync(path.join(tmpRoot,'starter-ui-'));
  const python=process.env.PYTHON||'python';
  const groups=process.argv.includes('--group-watch'),guidance=process.argv.includes('--guidance');
  const buddy=process.argv.includes('--codebuddy');
  const originLinks=process.argv.includes('--origin-links');
  const attention=originLinks||process.argv.includes('--attention');
  const delivery=originLinks||process.argv.includes('--delivery');
  const direct=process.argv.includes('--model-api');
  const reminders=process.argv.includes('--reminders');
  const workflows=process.argv.includes('--workflows');
  const examples=process.argv.includes('--examples');
  const dictation=process.argv.includes('--dictation');
  let modelPort;
  const chatReceipt=process.argv.includes('--chat-receipt');
  const unsent=process.argv.includes('--unsent');
  const recovery=unsent||process.argv.includes('--recovery');
  const connections=recovery||chatReceipt&&!direct||process.argv.includes('--connections');
  const first=process.argv.find(arg=>arg.startsWith('--first='))?.slice(8)||'';
  const child=spawn(python,['-B','-X','utf8','-u','tests/ui_fixture.py','--port','0','--config',path.join(scratch,'config.json')],
    {cwd:root,stdio:['pipe','pipe','inherit'],windowsHide:true,env:{...process.env,
      SECRETARY_UI_CONTROL:'stdin',
      CYBER_SECRETARY_ASR_WORKSPACE:'',CYBER_SECRETARY_ASR_KEY:'',
      SECRETARY_UI_CONNECTIONS:connections?'1':'0',SECRETARY_UI_FIRST:direct?'empty':buddy?'codebuddy':reminders||workflows||attention||delivery||dictation?'both':first,
      SECRETARY_UI_DELIVERY:delivery?'1':'0',
      SECRETARY_UI_ATTENTION:attention?'1':'0',
      SECRETARY_UI_REMINDERS:reminders?'1':'0',
      SECRETARY_UI_WORKFLOWS:workflows?'1':'0',
      SECRETARY_UI_TOOL_TASKS:buddy||direct||attention?'1':'0',SECRETARY_UI_MODEL:direct?'1':'0',
      SECRETARY_UI_GROUP_WATCH:groups||guidance?'1':'0',SECRETARY_UI_GUIDANCE:guidance?'1':'0'}});
  let browser;
  try{
    const url=await new Promise((resolve,reject)=>{
      let output='';
      child.stdout.setEncoding('utf8');
      child.stdout.on('data',chunk=>{
        output+=chunk;
        const result=output.match(/http:\/\/127\.0\.0\.1:\d+\//);
        if(result){
          if(direct)modelPort=Number(output.match(/MODEL_PORT=(\d+)/)?.[1]);
          resolve(result[0]);
        }
      });
      child.on('error',reject);
      child.on('exit',()=>reject(Error('工作台未能启动')));
    });
    browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
    const ctx=await browser.newContext({viewport:{width:1366,height:900},permissions:[]});
    const page=await ctx.newPage();
    const errors=[];
    page.on('pageerror',e=>{errors.push(e.message);console.error(e.message)});
    page.on('response',r=>{if(r.status()>=400)errors.push(r.url()+' '+r.status())});
    page.on('request',r=>{if(!r.url().startsWith(url))errors.push(r.url())});
    page.setDefaultTimeout(6000);
    const snap=async filename=>{
      if(process.env.UI_OUTPUT)await page.screenshot({path:path.join(process.env.UI_OUTPUT,filename+'.png'),fullPage:false,animations:'disabled'});
    };
    const get=async route=>(await ctx.request.get(url+'api/'+route)).json();
    if(process.argv.includes('--maintenance')){
      await require('./test_maintenance_resume.cjs')({url,page,snap,get,errors});
      return;
    }
    if(chatReceipt){
      await require('./test_chat_receipt.cjs')({url,page,snap,get,modelPort});
      assert.deepEqual(errors,[]);
      return;
    }
    if(dictation){
      await require('./test_dictation.cjs')({url,page,snap,get,errors,modelPort});
      return;
    }
    if(originLinks){
      await require('./test_origin_links.cjs')({url,page,snap,get,errors});
      return;
    }
    if(delivery){
      await require('./test_delivery.cjs')({url,page,snap,get,errors});
      return;
    }
    if(examples){
      await require('./test_examples.cjs')({url,page,snap,get,errors,first,guidance,modelPort});
      return;
    }
    if(attention){
      await require('./test_attention.cjs')({url,page,snap,get,errors,scratch});
      return;
    }
    if(workflows){
      await require('./test_workflows.cjs')({url,page,snap,get,errors,buddy,scratch,modelPort});
      return;
    }
    if(reminders){
      await require('./test_reminders.cjs')({url,page,snap,get,errors,buddy,scratch,modelPort});
      return;
    }
    if(direct){
      assert.ok(modelPort);
      await require('./test_model_api.cjs')({url,page,snap,get,errors,modelPort});
      return;
    }
    if(first){
      const cx='当前使用 Codex',cb='当前使用 CodeBuddy';
      const states={empty:['codex','或直接连接助手'],both:['codex',cx],
        codebuddy:['codebuddy',cb],login:['codebuddy','或直接连接助手'],codexOnly:['codex',cx],
        buddyOnly:['codebuddy',cb],limited:['codebuddy',cb]};
      if(first==='slow'){
        // 只有无人编辑、没有手动选择的新工作台，才能采用较晚确认的可用套餐。
        for(const editing of [false,true]){
          await page.goto(url);
          await page.waitForFunction(()=>conversation.provider==='codebuddy'&&firstUse.detecting()&&!connections.busy());
          if(editing)await page.fill('#owner-text','保持接收方');
          await page.waitForFunction(()=>!firstUse.detecting()&&!connections.busy()&&!secretaryLoading);
          assert.equal(await page.evaluate(()=>conversation.provider),editing?'codebuddy':'codex');
        }
        // 第一轮推荐回包时，刚好已经检测到另一个助手的可用额度。
        await page.addInitScript(()=>{
          const original=window.fetch;
          window.recommendations=0;
          window.fetch=async (path,init)=>{
            const response=await original(path,init);
            if(path==='/api/workspace'){
              const data=JSON.parse(init.body);
              if(data.op==='connections'&&data.action==='recommend'&&++window.recommendations===1)
                while(firstUse.detecting())await new Promise(resolve=>setTimeout(resolve,25));
            }
            return response;
          };
        });
        await page.reload();
        await page.waitForFunction(()=>conversation.provider==='codex'&&!conversation.textOnly&&
          !firstUse.detecting()&&!connections.busy()&&firstUse.mode()==='chatgpt'&&
          document.querySelector('#start-caption').textContent==='当前使用 Codex',null,{timeout:12000});
        assert.equal(await page.evaluate(()=>window.recommendations),2);
        assert.deepEqual(errors,[]);
        console.log('慢连接的推荐与编辑保护通过');
        return;
      }
      const [id,expected]=states[first];
      await page.goto(url);
      await page.waitForFunction(t=>secretaryHistoryLoaded&&document.querySelector('#start-caption').textContent===t,expected);
      assert.equal((await get('secretary/status?scope=conversation')).conversation.provider,id);
      assert.equal(await page.inputValue('#owner-text'),'');
      assert.equal(await page.isVisible('#owner-send'),!['empty','login'].includes(first));
      assert.equal((await get('config')).secretary.enabled,false);
      await snap('first-'+first);
      await page.emulateMedia({colorScheme:'dark'});await snap('first-'+first+'-dark');
      const access=url+'api/secretary/first-use';
      if(first==='empty'){
        // 模拟另一页正在等待 Codex 授权。刷新后也要能独立安装另一个助手。
        await page.route(access,route=>route.request().postDataJSON().provider?route.continue():
          mockReply(route,{json:{phase:'authorizing',attempt:'other'}}));
        await page.reload();
        await page.waitForSelector('#assistant-start [data-assistant=codebuddy]:enabled');
        assert.ok(await page.isDisabled('#assistant-start [data-assistant=codex]'));
        await page.unroute(access);
        await page.waitForSelector('#assistant-start [data-assistant=codex]:enabled');
      }
      if(first==='empty'||first==='login'){
        assert.ok(await page.isVisible('#assistant-start [data-model-open]'));
        const before=await get('config');
        const pick=page.locator('#assistant-start [data-assistant=codebuddy]');
        assert.match(await pick.innerText(),first==='empty'?/安装并登录/:/对话与自动任务.*\n登录/);
        assert.match(await page.innerText('#assistant-start [data-assistant=codex]'),/安装并登录/);
        if(first==='login'){
          await page.click('#first-flag');
          await page.click('#chat-settings');
          await page.click('#conversation-choices [data-assistant=codebuddy]');
          assert.equal(await page.innerText('#conversation-select'),'登录');
          await page.click('#conversation-select');
        }else await pick.click();
        if(first==='empty'){
          await page.waitForSelector('#first-progress:visible');
          await snap('buddy-install');
        }
        await page.waitForSelector('#assistant-dialog[open] #first-heading:has-text("请在官方页面完成授权")');
        await snap('buddy-auth');
        await page.waitForFunction(t=>conversation.provider==='codebuddy'&&document.querySelector('#start-caption').textContent===t,cb);
        assert.ok(await page.isVisible('#owner-text'));
        assert.deepEqual(await get('config'),before);
        assert.deepEqual((await get('secretary/history')).items,[]);
      }
      if(first==='codexOnly'){
        // 取消和授权回执交错，或另一页在旧弹窗还开着时重新授权。
        for(const replaced of [true,false]){
          await page.fill('#owner-text','保留给原助手');
          const commands=[];
          await page.route(access,async route=>{
            const payload=route.request().postDataJSON();
            if(payload.provider!=='codebuddy')return route.continue();
            commands.push(payload.action);
            if(payload.action==='login')return mockReply(route,{json:{phase:'authorizing',attempt:'old',started:true}});
            if(payload.action==='cancel'){
              assert.equal(payload.attempt,'old');
              return mockReply(route,{json:{phase:'ready',attempt:'old'}});
            }
            return mockReply(route,{json:replaced?{phase:'ready',attempt:'other'}:{phase:'authorizing',attempt:'old'}});
          });
          await page.click('#first-flag');
          await page.click('#assistant-list [data-assistant=codebuddy]');
          await page.waitForSelector('#assistant-dialog[open] #first-heading:has-text("请在官方页面完成授权")');
          if(!replaced)await page.click('#first-action:enabled');
          await page.waitForSelector('#assistant-dialog[open]',{state:'detached'});
          await page.waitForFunction(()=>!connections.busy()&&!secretaryLoading);
          assert.equal(commands.includes('cancel'),!replaced);
          assert.equal(await page.inputValue('#owner-text'),'保留给原助手');
          assert.equal((await get('secretary/status?scope=conversation')).conversation.provider,'codex');
          await page.unroute(access);
          await page.evaluate(()=>firstUse.refresh());
        }
        await page.fill('#owner-text','');
      }
      await page.click('#first-flag');
      if(first==='both'){
        assert.match(await page.innerText('#assistant-menu'),/ChatGPT Plus · 额度可用/);
        assert.match(await page.innerText('#assistant-menu'),/套餐与额度未核实/);
      }
      if(first==='limited')assert.match(await page.innerText('#assistant-menu'),/额度受限/);
      await snap('menu-'+first);
      for(const width of [390,320]){
        await page.setViewportSize({width,height:780});
        assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
        const rect=await page.locator('#assistant-menu').boundingBox();
        assert.ok(rect.x>=0&&rect.x+rect.width<=width+1);
        if(width===320)await snap('menu-small-'+first);
      }
      await page.click('#chat-settings');await page.waitForSelector('#conversation-select:enabled');
      await snap('settings-'+first);
      if(first==='both'){
        // 未启用时也能固定执行助手，第一次从另一家发消息不得覆盖显式选择。
        await page.setViewportSize({width:1366,height:900});
        await page.click('#conversation-choices [data-assistant=codebuddy]');
        await page.click('#conversation-select');
        await page.waitForFunction(()=>conversation.provider==='codebuddy'&&!connections.busy()&&firstUse.mode()==='ready');
        await require('./open_settings.cjs')(page);
        await page.click('nav [data-view=secretary]');
        await page.waitForSelector('#automation-choices input[value=codebuddy]:checked');
        await page.check('#automation-choices input[value=codex]');
        await page.click('#secretary-form [type=submit]');
        await page.waitForFunction(()=>config.automationProvider==='codex'&&!config.secretary.enabled);
        assert.equal((await get('config')).automationProvider,'codex');
        await page.click('nav [data-view=secretary-chat]');
        await page.fill('#owner-text','核对本次对话的助手');
        await page.click('#owner-send:enabled');
        await page.waitForFunction(()=>config.secretary.enabled);
        assert.equal((await get('config')).automationProvider,'codex');
        assert.equal((await get('secretary/history?provider=codebuddy')).items.length,1);
      }
      assert.deepEqual(errors,[]);
      console.log('新工作台首屏通过',first);
      return;
    }
    if(buddy&&!groups&&!guidance){
      await require('./test_codebuddy.cjs')({url,page,snap,get,errors});
      assert.deepEqual(errors,[]);
      return;
    }
    if(connections){
      const scenario=require('./test_connections.cjs');
      await (recovery?scenario.recovery:scenario)({url,page,ctx,snap,get,errors,unsent});
      assert.deepEqual(errors,[]);
      return;
    }
    if(guidance){
      await require('./test_guidance.cjs')({url,page,snap,get,errors,buddy});
      assert.deepEqual(errors,[]);
      return;
    }
    if(groups){
      await require('./test_group_watch.cjs')({url,page,snap,get,errors,buddy});
      assert.deepEqual(errors,[]);
      return;
    }
    const heading=text=>page.waitForFunction(t=>document.querySelector('#first-heading')?.textContent===t,text);
    const draft='每周五下午四点提醒我写周报，只发站内信。';
    const setupRequests=[];
    page.on('request',r=>{
      if(r.url()===url+'api/secretary/first-use')setupRequests.push(r.postDataJSON());
    });
    const accessURL=url+'api/secretary/first-use';
    const phase=value=>route=>mockReply(route,{json:{phase:value,attempt:'demo'}});
    await page.route(accessURL,phase('apiKey'));
    await page.goto(url);
    await heading('已识别现有 API Key');
    assert.match(await page.innerText('#first-note'),/按 API 用量计费/);
    assert.ok(!await page.isVisible('#first-action'));
    await page.fill('#owner-text',draft);
    assert.equal(await page.innerText('#owner-send'),'启用并发送');
    assert.equal((await get('config')).secretary.enabled,false);
    await page.unroute(accessURL);
    await page.goto(url);
    await page.waitForSelector('#start-guide');
    await heading('需要安装 Codex CLI');
    assert.equal(await page.innerText('#first-note'),'');
    assert.equal(await page.innerText('#first-help'),'登录时会打开官方页面。');
    assert.ok(!await page.isVisible('#owner-send'));
    await snap('first');
    assert.ok(setupRequests.every(r=>['check','status'].includes(r.action)));
    await page.emulateMedia({colorScheme:'dark'});
    await snap('first-dark');
    await page.setViewportSize({width:320,height:760});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    await page.click('#first-later');
    await heading('秘书尚未连接');
    await page.fill('#owner-text',draft);
    await page.press('#owner-text','Enter');
    assert.ok(setupRequests.every(r=>['check','status'].includes(r.action)));
    await page.setViewportSize({width:390,height:844});
    await page.click('[data-op=startSource]');
    await page.waitForSelector('#view-sources:not([hidden])');
    await page.waitForSelector('[data-op=kind][data-key=manual]');
    await page.click('#panel [data-close=panel]');
    await page.setViewportSize({width:1366,height:900});
    await page.click('nav [data-view="secretary-chat"]');
    await page.setViewportSize({width:320,height:760});
    assert.equal(await page.inputValue('#owner-text'),draft);
    await page.click('#first-action');
    await heading('需要安装 Codex CLI');
    await page.click('#first-action');
    await page.waitForSelector('#first-progress');
    assert.equal(await page.locator('#first-progress').getAttribute('value'),'46');
    await snap('install-mobile');
    await page.click('#first-action');
    await heading('需要安装 Codex CLI');
    await page.click('#first-action');
    await heading('安装未完成');
    await page.emulateMedia({colorScheme:'light'});
    await page.setViewportSize({width:1366,height:900});
    await page.click('#first-action');
    await heading('请在浏览器中完成登录');
    await snap('authorizing');
    await page.click('#first-alt');
    await heading('已找到 Codex，请登录');
    await page.click('#first-action');
    await heading('请在浏览器中完成登录');
    await page.click('#first-action');
    await heading('已连接 ChatGPT');
    assert.equal(await page.inputValue('#owner-text'),draft);
    await page.waitForSelector('#owner-send:enabled');
    assert.ok(await page.isEnabled('#owner-send'));
    assert.ok(setupRequests.every(r=>Object.keys(r).every(k=>['action','attempt','provider'].includes(k))));
    assert.equal(setupRequests.filter(r=>r.action==='install').length,3);
    assert.equal((await get('config')).secretary.enabled,false);
    assert.deepEqual((await get('secretary/history')).items,[]);
    await page.fill('#owner-text','');
    await page.reload();
    await heading('已连接 ChatGPT');
    await page.waitForFunction(()=>document.querySelector('#secretary-state').textContent==='已停用');
    assert.equal((await get('config')).revision,1);
    assert.equal((await get('secretary/status')).threadId,null);
    await snap('desktop');
    assert.equal(await page.locator('#start-scenario,[data-op=copyGuide]').count(),0);
    assert.equal(await page.locator('#owner-send').isDisabled(),true);
    assert.equal((await get('config')).subscriptions[0].match.type,'owner.message');
    assert.equal(await page.locator('#start-examples,[data-op=toolGuide],#tool-guide').count(),0);
    assert.deepEqual((await get('secretary/status')).jobs,[]);
    await page.setViewportSize({width:390,height:844});
    await snap('mobile');
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    await page.setViewportSize({width:1366,height:900});
    await require('./open_settings.cjs')(page);
    for(const view of ['subscriptions','event-types','tools','secretary','records','inbox','secretary-chat']){
      await page.click('nav [data-view="'+view+'"]');
      await page.waitForSelector('#view-'+view+':not([hidden])');
      assert.ok(!await page.isVisible('#toast.toast-error'),await page.locator('#toast').textContent());
    }
    assert.equal((await get('config')).revision,1);
    assert.equal((await get('secretary/status')).threadId,null);
    const samples=await page.evaluate(()=>{
      const source={kind:'dingtalk',id:'demo-chats',config:{conversations:['a','b'].map(id=>({
        type:'group',id,name:'群 '+id,senders:[{id:'member-'+id,name:'示例'}]
      }))}};
      config.sources.push(source);
      try{
        return ['dingtalk.message.received','dingtalk.message.reaction'].map(type=>{
          const path=type==='dingtalk.message.received'?'data.sender.id':'data.operator.id';
          const b={mode:'all',rows:[{path:'data.conversation.id',value:'b'}]};
          const members={mode:'any',rows:[{path,value:'member-b'},{path,value:'member-a'}]};
          const combined={mode:'any',rows:[{path,value:'member-b'},{path:'data.conversation.id',value:'a'}]};
          return [[b],[members],[members,b],[combined]].map(groups=>{
            const draft={match:{sourceId:source.id,type},groups};
            const data=subscriptionExample(draft).data;
            const other=subscriptionExample(draft,false);
            if(other.sourceId===source.id||other.data.conversation.id!==data.conversation.id||
               (other.data.operator||other.data.sender).id!==(data.operator||data.sender).id)throw Error('反例来源或成员错误');
            return [data.conversation.id,data.conversation.name,(data.operator||data.sender).id];
          });
        });
      }finally{config.sources.pop()}
    });
    const a=['a','群 a','member-a'],b=['b','群 b','member-b'];
    assert.deepEqual(samples,[[b,a,b,a],[b,a,b,a]]);
    const visibleAnswer=await page.evaluate(()=>{
      const text='会议纪要已备好。项目经理没有回复采购询价，需今天跟进。';
      const node=document.createElement('div');
      node.innerHTML=conversationRecord({id:'sample',event:{type:'manual.request',sourceId:'manual',
        data:{text:'整理纪要'},occurredAt:new Date().toISOString()},timeline:[{type:'agentMessage',text}],status:'completed',answer:text});
      const answer=node.querySelector('.chat-answer');
      return answer?.textContent.includes(text)&&!answer.closest('details');
    });
    assert.equal(visibleAnswer,true);
    await page.fill('#owner-text','能帮我写周报吗？');
    await page.dispatchEvent('#owner-text','keydown',{key:'Enter',isComposing:true});
    await page.press('#owner-text','Shift+Enter');
    assert.ok((await page.inputValue('#owner-text')).includes('\n'));
    page.once('dialog',d=>d.dismiss());
    await page.press('#owner-text','Enter');
    assert.equal((await get('config')).secretary.enabled,false);
    assert.ok((await page.inputValue('#owner-text')).includes('周报'));
    const posted=[];
    page.on('request',r=>{
      if(r.url()===url+'api/workspace'&&r.postDataJSON().op==='ownerMessage')posted.push(r.postDataJSON());
    });
    // 原提交与同标识重试都丢失回执，随后模拟本机退出登录。
    await page.evaluate(()=>{
      const original=window.fetch;
      let drop=2;
      window.fetch=async (path,init)=>{
        const response=await original(path,init);
        if(drop&&path==='/api/workspace'&&JSON.parse(init.body).op==='ownerMessage'&&response.ok){
          drop--;
          throw new TypeError('模拟断线');
        }
        return response;
      };
    });
    await page.click('#owner-send');
    await page.waitForSelector('#owner-error');
    assert.ok((await page.inputValue('#owner-text')).includes('周报'));
    // 首次入队后，轮询会把输入框从欢迎页移至会话底部。布局切换时鼠标按下和松开可能落在不同元素。
    await page.waitForSelector('.owner-turn .chat-answer',{timeout:20000});
    await Promise.all([
      page.waitForRequest(r=>r.url()===url+'api/workspace'&&r.postDataJSON().op==='ownerMessage'),
      page.click('#owner-send:enabled')
    ]);
    await page.waitForFunction(()=>!sendingOwner&&!document.querySelector('#owner-error').hidden);
    await page.route(accessURL,phase('login'));
    await page.evaluate(()=>{firstUse.retry();updateComposer()});
    await page.waitForSelector('#owner-receipt');
    assert.ok(!await page.isVisible('#owner-send'));
    await page.unroute(accessURL);
    await page.click('#owner-receipt');
    await page.waitForFunction(()=>!sendingOwner&&pendingOwner===null);
    assert.equal(posted.length,2);
    await page.waitForSelector('.owner-turn .chat-answer');
    await page.waitForFunction(()=>!document.querySelector('#owner-text').value);
    assert.equal(posted[0].requestKey,posted[1].requestKey);
    assert.equal(posted[0].connection,'chatgpt');
    assert.equal((await get('secretary/history')).items.length,1);
    assert.equal(await page.locator('.owner-turn').count(),1);
    assert.ok((await page.locator('.owner-turn .chat-answer').innerText()).includes('下周'));
    assert.equal((await get('config')).revision,2);
    await page.waitForFunction(()=>document.querySelector('#connection').textContent==='事件接收配置已应用');
    await page.waitForFunction(()=>document.querySelector('#secretary-counts').textContent.includes('已完成 1'));
    await page.locator('#owner-text').blur();
    await snap('conversation');
    await page.fill('#owner-text','分成三点');
    await page.waitForSelector('#owner-send:enabled');
    await page.press('#owner-text','Enter');
    await page.waitForSelector('#secretary-turn-2 .chat-answer');
    assert.equal(posted[2].threadId,'test-thread');
    assert.equal(posted[2].enable,false);
    assert.equal((await get('secretary/history')).items.length,2);
    await page.click('[data-tab=log]');
    await page.waitForSelector('.logline');
    assert.equal(await page.locator('#owner-form').isVisible(),false);
    assert.ok((await page.locator('#other-feed').innerText()).includes('本人发来消息'));
    await page.click('[data-tab=feed]');
    await page.setViewportSize({width:390,height:844});
    await page.waitForFunction(()=>document.querySelector('#secretary-counts').textContent.includes('已完成 2'));
    await page.locator('#owner-text').scrollIntoViewIfNeeded();
    await snap('conversation-mobile');
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    await page.reload();
    await page.waitForSelector('#secretary-turn-2 .chat-answer');
    assert.equal(await page.locator('.owner-turn').count(),2);
    await page.setViewportSize({width:1366,height:900});
    const send=async (message,seq)=>{
      await page.fill('#owner-text',message);
      await page.click('#owner-send');
      await page.waitForSelector('#secretary-turn-'+seq+' .chat-answer');
    };
    await send('你能做什么？',3);
    assert.match(await page.innerText('#secretary-turn-3 .chat-answer'),/会议纪要/);
    assert.ok(!await page.locator('#setup-review').count());
    assert.ok(!await page.locator('#owner-steer').isVisible());
    assert.ok(!await page.locator('#owner-priority').isVisible());
    await snap('capabilities');
    await page.fill('#owner-text','请帮我整理本周进展，写成一份简报。');
    await page.click('#owner-send');
    await page.waitForSelector('#owner-steer');
    // 会话刷新时先显示补充按钮，发送结束后才恢复输入框和队列文案。
    await page.waitForSelector('#owner-text:not([readonly])');
    assert.match(await page.innerText('#owner-runs'),/本周进展/);
    assert.equal(await page.innerText('#owner-send span'),'排到队尾');
    assert.ok(!await page.locator('#owner-priority').isVisible());
    const target=(await get('secretary/status')).activeTurn;
    await page.fill('#owner-text','之后帮我整理一份会议提纲。');
    await page.press('#owner-text','Enter');
    await page.waitForSelector('#owner-priority');
    await page.fill('#owner-text','本轮只保留三点，重点写交付情况。');
    assert.equal(await page.innerText('#owner-steer'),'补充当前任务');
    assert.equal(await page.innerText('#owner-priority'),'优先排队');
    assert.match(await page.innerText('#owner-hint'),/优先消息排在普通消息前，Enter 排到队尾/);
    await snap('steer');
    await page.setViewportSize({width:390,height:844});
    await page.locator('#owner-text').scrollIntoViewIfNeeded();
    await snap('steer-mobile');
    await page.setViewportSize({width:320,height:680});
    assert.equal(await page.evaluate(()=>new Set(Array.from(document.querySelectorAll('.send-options button'),b=>b.offsetTop)).size),1);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    await page.setViewportSize({width:390,height:844});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    await page.fill('#owner-text','先给我一份明天的会议议程模板。');
    await page.click('#owner-priority');
    await page.waitForFunction(()=>document.querySelector('#owner-hint').textContent.includes('2 条等待'));
    const waiting=await get('secretary/history');
    assert.equal(waiting.items.at(-1).event.data.priority,true);
    assert.equal(waiting.items.at(-2).status,'pending');
    assert.equal((await get('secretary/status')).activeTurn.turnId,target.turnId);
    await page.fill('#owner-text','本轮只保留三点，重点写交付情况。');
    await page.click('#owner-steer');
    await page.waitForSelector('#secretary-turn-6 .chat-answer');
    await page.waitForSelector('#secretary-turn-4 .guidance');
    assert.match(await page.innerText('#secretary-turn-4 .guidance'),/本轮已接收/);
    assert.equal((await get('secretary/history')).items.length,6);
    assert.equal((await get('secretary/history')).items[3].turn_id,target.turnId);
    assert.equal(await page.inputValue('#owner-text'),'');
    await page.reload();
    await page.waitForSelector('#secretary-turn-4 .guidance');
    assert.match(await page.innerText('#secretary-turn-4 .guidance'),/只保留三点/);
    assert.ok(await page.locator('#owner-steer').isHidden());
    await page.setViewportSize({width:1366,height:900});
    await send('每周提醒我写周报',7);
    assert.equal(await page.locator('#setup-review').count(),0);
    await send('周五下午四点半，按你说的办',8);
    await page.waitForSelector('#secretary-turn-8 [data-op=setupApply]');
    assert.equal((await get('config')).revision,2);
    assert.match(await page.innerText('#setup-review'),/每周五 16:30/);
    await page.reload();
    await page.waitForSelector('#secretary-turn-8 [data-op=setupApply]');
    await page.click('.setup-evidence>summary');
    assert.match(await page.innerText('.setup-evidence'),/样本 2 · 忽略/);
    await page.click('.setup-evidence>summary');
    await page.setViewportSize({width:390,height:844});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    await page.waitForFunction(()=>{
      const button=document.querySelector('[data-op=setupApply]').getBoundingClientRect();
      return button.bottom<=document.querySelector('#owner-form').getBoundingClientRect().top&&button.top>0;
    });
    await snap('setup-mobile');
    // 底部连接提示在窄屏异步增高，不能遮住原先可见的确认按钮。
    for(const growth of [44,120]){
      await page.evaluate(extra=>{
        const dock=document.querySelector('#chat-dock'),actions=document.querySelector('.setup-actions');
        window.scrollBy(0,actions.getBoundingClientRect().bottom-dock.getBoundingClientRect().top+4);
        dock.style.paddingBottom=(parseFloat(getComputedStyle(dock).paddingBottom)+extra)+'px';
      },growth);
      await page.waitForFunction(()=>document.querySelector('[data-op=setupApply]').getBoundingClientRect().bottom<=
        document.querySelector('#chat-dock').getBoundingClientRect().top);
      await page.evaluate(()=>document.querySelector('#chat-dock').style.removeProperty('padding-bottom'));
    }
    // 正在阅读配置内容时，原先就在输入区后面的操作行不应抢走阅读位置。
    const reading=await page.evaluate(async()=>{
      const dock=document.querySelector('#chat-dock'),actions=document.querySelector('.setup-actions');
      const painted=()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>done())));
      await painted();
      const padding=parseFloat(getComputedStyle(dock).paddingBottom);
      window.scrollBy(0,actions.getBoundingClientRect().top-dock.getBoundingClientRect().top-65);
      await painted();
      const top=actions.getBoundingClientRect().top,limit=dock.getBoundingClientRect().top;
      const before=window.scrollY,covered=top>=limit&&top<innerHeight;
      dock.style.paddingBottom=(padding+44)+'px';
      await painted();
      const grown=window.scrollY;
      dock.style.removeProperty('padding-bottom');
      await painted();
      return {covered,before,grown,top,limit,after:window.scrollY};
    });
    assert.ok(reading.covered&&Math.abs(reading.grown-reading.before)<=1&&
      Math.abs(reading.after-reading.before)<=1,JSON.stringify(reading));
    await page.setViewportSize({width:1366,height:900});
    await send('改成周四，其他不变',9);
    await page.waitForSelector('#secretary-turn-9 [data-op=setupApply]');
    assert.match(await page.innerText('#setup-review'),/每周四 16:30/);
    assert.equal(await page.locator('[data-op=setupApply]').count(),1);
    await page.click('[data-op=setupCancel]');
    await page.waitForSelector('#setup-review.setup-closed');
    assert.equal((await get('config')).revision,2);
    await send('每周五 16:30 提醒我写周报。用北京时间，只发站内信，错过跳过。',10);
    await page.waitForSelector('#secretary-turn-10 [data-op=setupApply]');
    await page.waitForFunction(()=>document.querySelector('#secretary-counts').textContent.includes('已完成 10'));
    await page.locator('#owner-text').blur();
    await page.evaluate(()=>window.scrollTo(0,document.documentElement.scrollHeight));
    await snap('setup');
    await page.click('[data-op=setupApply]');
    await page.waitForFunction(()=>document.querySelector('#setup-review')?.textContent.includes('已应用 v3'));
    const live=await get('config');
    assert.equal(live.revision,3);
    assert.equal(live.subscriptions.at(-1).id,'weekly-reminder');
    assert.equal(live.sources.at(-1).config.time,'16:30');
    assert.deepEqual(live.extensions.local,['send_inbox_message']);
    await snap('applied');
    await send('暂停周报提醒',11);
    await page.waitForSelector('#secretary-turn-11 [data-op=setupApply]');
    await page.click('[data-op=setupApply]');
    await page.waitForFunction(()=>document.querySelector('#setup-review')?.textContent.includes('已应用 v4'));
    assert.equal((await get('config')).subscriptions.at(-1).enabled,false);
    await send('帮我接入 GitLab',12);
    await page.click('[data-op=setupConnect]');
    await page.waitForSelector('#adapter-form input[name=tokenEnv]');
    await page.click('#panel [data-close=panel]');
    await require('./open_settings.cjs')(page);
    await page.click('nav [data-view=sources]');
    await page.click('#add-source');
    await page.click('[data-op=kind][data-key=manual]');
    await page.fill('#adapter-form input[name=name]','临时手动来源');
    await page.click('#adapter-form .primary');
    await page.waitForSelector('#panel:not([open])',{state:'attached'});
    const saved=await get('config');
    assert.equal(saved.revision,5);
    assert.equal(saved.sources.at(-1).kind,'manual');
    await page.click('nav [data-view=secretary-chat]');
    await page.click('#manual-request');
    assert.equal(await page.locator('#manual-form .primary').isDisabled(),true);
    await page.click('#panel [data-close=panel]');
    // 临时工作台中授权一个合成任务，页面和接口仍走实际委派、逐次审批与确认流程。
    const template=(await get('session-settings')).defaults;
    saved.agentTools.push({...template,id:'verifyNote',name:'inspect_note',displayName:'项目核对',
      description:'核对合成清单',projects:[],enabled:true,subscriptionOnly:true});
    saved.secretary.availableTools.push('verifyNote');
    saved.subscriptions.push({id:'check-doc',name:'核对清单',enabled:true,delivery:'internal',
      match:{sourceId:saved.sources.at(-1).id,type:'manual.request'},tools:['inspect_note','send_inbox_message']});
    const registered=await ctx.request.post(url+'api/config',{headers:{'X-Event-Config':'1'},data:saved});
    assert.equal(registered.status(),200);
    await page.reload();
    await page.waitForSelector('#secretary-turn-12 .chat-answer');
    await page.click('#manual-request');
    await page.fill('#manual-form [name=text]','请核对交付清单');
    // 保存快捷键不得提交手动请求，Windows 与 macOS 分别覆盖。
    for(const key of ['Control+s','Meta+s']){
      await page.press('#manual-form [name=text]',key);
      assert.ok(await page.locator('#manual-form').isVisible());
      assert.equal((await get('secretary/history')).items.length,12);
    }
    await page.click('#manual-form .primary');
    await page.waitForSelector('#secretary-requests button');
    assert.ok(await page.locator('#owner-steer').isHidden());
    assert.match(await page.innerText('#secretary-requests'),/写入本机站内信/);
    await require('./open_settings.cjs')(page);
    await page.click('nav [data-view=subscriptions]');
    await page.click('[data-op=checkSub][data-key=check-doc]');
    await page.getByText('正在等你确认',{exact:true}).waitFor();
    await page.click('.delivery-check [data-op=checkJob]');
    await page.waitForFunction(()=>document.activeElement?.classList.contains('secretary-request'));
    await page.locator('#secretary-requests button').filter({hasText:'允许本次'}).click();
    await page.waitForSelector('#secretary-turn-13 .chat-answer');
    await page.click('[data-tab=tasks]');
    await page.waitForSelector('[data-op=task]');
    assert.match(await page.innerText('#other-feed'),/本轮结束，事项未完/);
    await page.click('#other-feed [data-op=task]');
    await page.click('.latest-task-result>summary');
    assert.match(await page.innerText('.latest-task-result'),/需要补一份材料/);
    await snap('task-open');
    page.once('dialog',d=>d.dismiss());
    await page.click('[data-op=confirmTask]');
    assert.equal((await get('agent-tasks'))[0].taskStatus,'open');
    page.once('dialog',d=>d.accept());
    await page.click('[data-op=confirmTask]');
    await page.waitForSelector('[data-op=reopenTask]');
    assert.match(await page.innerText('#panel-body'),/已释放会话/);
    const ended=(await get('agent-tasks'))[0];
    assert.equal(ended.taskStatus,'confirmed');
    assert.equal(ended.completion.confirmedBy,'owner');
    await snap('task-confirmed');
    page.once('dialog',d=>d.accept());
    await page.click('[data-op=reopenTask]');
    await page.waitForSelector('[data-op=confirmTask]');
    const reopened=(await get('agent-tasks'))[0];
    assert.equal(reopened.taskStatus,'open');
    assert.equal(reopened.threadId,ended.threadId);
    assert.equal(reopened.cycle,ended.cycle+1);
    await page.reload();
    await page.waitForSelector('#secretary-turn-13 .chat-answer');
    await page.fill('#owner-text','保留草稿，不能自动重新启用。');
    const beforeDisable=posted.length;
    await page.evaluate(()=>{
      const job={id:'synthetic',sequence:999,provider:'codex',localSequence:999,status:'failed',event:{type:'owner.message',
        occurredAt:new Date().toISOString(),data:{text:'换一种连接方式后重新确认。'}}};
      const row=document.createElement('div');
      row.innerHTML=conversationRecord(job);
      document.querySelector('#secretary-jobs').append(row);
      secretaryMessages.set(job.sequence,job);
      document.querySelector('#owner-text').value='';
      row.querySelector('[data-owner-draft]').click();
      row.remove();
      secretaryMessages.delete(job.sequence);
    });
    assert.equal(await page.inputValue('#owner-text'),'换一种连接方式后重新确认。');
    await page.fill('#owner-text','保留草稿，不能自动重新启用。');
    // 注入配置已保存、发送区尚未重绘的一个事件循环，验证提交入口本身也会拦截。
    await page.evaluate(async()=>{
      const next=structuredClone(config);
      next.secretary.enabled=false;
      config=await api('config',next);
      document.querySelector('#owner-send').click();
    });
    await heading('已连接 ChatGPT');
    assert.equal(await page.innerText('#owner-send'),'启用并发送');
    assert.equal(posted.length,beforeDisable);
    assert.equal((await get('config')).secretary.enabled,false);
    assert.equal(await page.inputValue('#owner-text'),'保留草稿，不能自动重新启用。');
    // 入队回执丢失且模型提交失败。只有回执对应同一失败任务才能换用新标识。
    await page.route(accessURL,phase('apiKey'));
    const fresh=[];
    const resolved=[];
    await page.route(url+'api/secretary/resolve',route=>{
      resolved.push(route.request().postDataJSON());
      return mockReply(route,{json:{}});
    });
    let completeLookup;
    const lookupBlocked=new Promise(resolve=>{completeLookup=resolve});
    await page.route(url+'api/workspace',async route=>{
      const input=route.request().postDataJSON();
      if(input.op==='ownerReceipt'){
        const id=input.requestKey==='failed-key'?'failed-job':'other-job';
        if(id==='failed-job')await lookupBlocked;
        return mockReply(route,{json:{id,state:'queued',jobStatus:'failed'}});
      }
      if(input.op==='ownerMessage'){
        fresh.push(input);
        return mockReply(route,{json:{state:'queued'}});
      }
      return route.continue();
    });
    await page.evaluate(()=>{firstUse.retry();updateComposer()});
    await heading('已识别现有 API Key');
    const retryFailed=key=>page.evaluate(requestKey=>{
      const text='请使用新确认的方式发送。';
      const job={id:'failed-job',sequence:999,provider:'codex',localSequence:999,status:'failed',event:{type:'owner.message',
        occurredAt:new Date().toISOString(),data:{text}}};
      ownerText.value='';
      pendingOwner={text,mode:'queue',payload:{text,requestKey,connection:'chatgpt',enable:true}};
      document.querySelector('#synthetic-card')?.remove();
      const row=document.createElement('div');
      row.id='synthetic-card';
      row.innerHTML=conversationRecord(job);
      document.querySelector('#secretary-jobs').append(row);
      secretaryMessages.set(job.sequence,job);
      row.querySelector('[data-owner-draft]').click();
    },key);
    await retryFailed('other-key');
    await page.waitForFunction(()=>document.querySelector('#toast').textContent.includes('同文消息'));
    assert.equal(await page.evaluate(()=>pendingOwner.payload.requestKey),'other-key');
    await retryFailed('failed-key');
    await page.waitForFunction(()=>checkingReceipt);
    assert.equal(await page.evaluate(()=>{
      const controls=[...document.querySelectorAll('#synthetic-card [data-secretary-job]')];
      for(const button of controls)button.click();
      return controls.filter(button=>button.disabled).length;
    }),2);
    await page.fill('#owner-text','请使用新确认的方式发送。');
    assert.ok(await page.isDisabled('#owner-send'));
    await page.press('#owner-text','Enter');
    assert.equal(fresh.length,0);
    // 手工改稿后核对结果不能覆盖，恢复最初内容后再核对同一任务。
    completeLookup();
    await page.waitForFunction(()=>!checkingReceipt);
    assert.equal(await page.evaluate(()=>pendingOwner.payload.requestKey),'failed-key');
    assert.deepEqual(resolved,[]);
    await retryFailed('failed-key');
    await page.waitForFunction(()=>pendingOwner===null&&ownerText.value.includes('新确认'));
    await page.evaluate(()=>{secretaryMessages.delete(999);document.querySelector('#synthetic-card')?.remove()});
    await page.click('#owner-send');
    await page.waitForFunction(()=>!sendingOwner&&ownerText.value==='');
    assert.equal(fresh.length,1);
    assert.notEqual(fresh[0].requestKey,'failed-key');
    assert.equal(fresh[0].connection,'apiKey');
    assert.deepEqual(errors,[]);
    console.log('首次安装、取消、下载重试、登录、复用 API Key、草稿保留、停用后重新确认、能力简介、补充当前任务、优先排队、默认排队、对话、断线重试、只读核对回执、历史、窄屏、试配改动、放弃、启用、暂停、接入、单次审批与事项确认、重新接管通过');
  }finally{
    if(browser)await browser.close();
    if(child.exitCode===null&&child.signalCode===null){
      const ended=once(child,'exit');
      // Windows 虚拟环境可能有一层启动器。让持有数据库的解释器自己退出。
      child.stdin.end();
      const fallback=setTimeout(()=>child.kill(),20000);
      await ended;
      clearTimeout(fallback);
    }
    if(fs.realpathSync(scratch)===scratch&&path.dirname(scratch)===tmpRoot&&path.basename(scratch).startsWith('starter-ui-'))
      fs.rmSync(scratch,{recursive:true,force:true,maxRetries:3});
  }
}
start().catch(err=>{console.error(err);process.exitCode=1});
