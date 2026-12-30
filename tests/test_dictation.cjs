'use strict';
// node tests/test_start.cjs --dictation  可另加 --codebuddy 或 --model-api
// 真实输入框、会话、队列与工作台。使用合成语音事件，测试不启用真实麦克风或云服务。
const assert=require('node:assert/strict');
const mockReply=require('./fixture_response.cjs');

module.exports=async({url,page,snap,get,errors,modelPort})=>{
  page.setDefaultTimeout(18000);
  const messages=[],receipts=[],asr=[],activity=[];
  page.on('request',r=>{
    if(r.url()===url+'api/workspace'){
      const body=r.postDataJSON();
      if(['ownerMessage','steerTurn'].includes(body.op))messages.push(body);
      if(body.op==='ownerReceipt')receipts.push(body);
      if(body.action==='announcementCapture')activity.push(body.phase);
    }
  });
  await page.addInitScript(()=>{
    const fixture=window.voiceFixture={starts:0,recorders:0,aborts:0,tracks:0,state:'downloadable'};
    class LocalOnly{
      static async available({processLocally,langs}){
        if(!processLocally||langs[0]!=='zh-CN')throw Error('错误的语音探测');
        return fixture.state;
      }
      static async install({processLocally}){
        if(!processLocally)throw Error('只允许本机');
        if(!fixture.missing)fixture.state='available';
        return !fixture.missing;
      }
      start(){
        if(this.processLocally!==true||this.lang!=='zh-CN')throw Error('不允许浏览器在线识别');
        fixture.starts++;
        fixture.asr=this;
        const result=this.onresult,done=this.onend;
        fixture.deliver=(text,final=true)=>result({results:[Object.assign([{transcript:text}],{isFinal:final})]});
        fixture.late=()=>{fixture.deliver('迟到的转写');done()};
        if(!fixture.timeout)this.onstart();
      }
      stop(){this.onend()}
      abort(){fixture.aborts++}
    }
    LocalOnly.prototype.processLocally=false;
    window.SpeechRecognition=window.webkitSpeechRecognition=LocalOnly;
    const later=window.setTimeout;
    window.setTimeout=(fn,ms,...args)=>{
      if(fixture.timeout&&ms===30000)fixture.expire=()=>fn(...args);
      return later(fn,ms,...args);
    };
    // 云端流程在确认前只录音。合成 WAV 通过浏览器的解码和重采样过程。
    navigator.mediaDevices.getUserMedia=async()=>{
      fixture.tracks++;
      return {getTracks:()=>[{stop:()=>{fixture.tracks--}}]};
    };
    window.MediaRecorder=class{
      start(){this.state='recording';fixture.recorders++;this.onstart()}
      stop(){
        this.state='inactive';
        const bytes=new Uint8Array(16044),view=new DataView(bytes.buffer);
        const put=(n,s)=>bytes.set(new TextEncoder().encode(s),n);
        put(0,'RIFF');put(8,'WAVEfmt ');put(36,'data');
        for(const [n,v] of [[4,16036],[16,16],[24,8000],[28,16000],[40,16000]])view.setUint32(n,v,true);
        for(const [n,v] of [[20,1],[22,1],[32,2],[34,16]])view.setUint16(n,v,true);
        this.ondataavailable?.({data:new Blob([bytes])});
        this.onstop?.();
      }
    };
  });
  const selector=a=>'#owner-voice-panel [data-speech="'+a+'"]';
  const click=a=>page.click(selector(a));
  const wait=a=>page.waitForSelector(selector(a));
  const waitIdle=()=>page.waitForFunction(()=>!connections.busy()&&!firstUse.busy()&&!firstUse.detecting()&&
    !secretaryLoading&&!sendingOwner&&secretaryHistoryLoaded&&team.current()&&firstUse.ready(connections.current()));
  const mic=()=>page.click('#owner-mic');
  const input=page.locator('#owner-text');
  const value=()=>input.inputValue();
  const checkDraft=body=>page.evaluate(data=>{
    try{return window.openPhoneDraft({roleId:roleSession.roleId,provider:conversation.provider,
      selection:conversation.selection,...data})}
    catch(e){return e.message}
  },body);
  const say=(text,final=true)=>page.evaluate(({text,final})=>voiceFixture.deliver(text,final),{text,final});
  const select=async provider=>{
    await page.click('#first-flag');
    await page.click('#assistant-list [data-assistant="'+provider+'"]:enabled');
    await page.waitForFunction(id=>conversation.provider===id,provider);
    await waitIdle();
  };
  const layout=async name=>{
    for(const [width,colorScheme] of [[320,'dark'],[390,'light'],[1366,'light']]){
      await page.setViewportSize({width,height:width>500?900:790});
      await page.emulateMedia({colorScheme});
      assert.ok(await page.evaluate(()=>{
        const box=document.querySelector('#owner-form');
        return document.documentElement.scrollWidth<=innerWidth+1&&box.scrollWidth<=box.clientWidth+1;
      }),name+' '+width);
      if(width!==390)await snap('dictation-'+name+'-'+width);
    }
  };
  try{
    await page.goto(url);
    await page.evaluate(()=>{
      const begin=window.beginVoiceCapture;
      voiceFixture.releases=voiceFixture.begins=0;
      window.beginVoiceCapture=async fn=>{
        voiceFixture.begins++;
        voiceFixture.lost=fn;
        const release=await begin(fn);
        if(voiceFixture.deferBegin){
          voiceFixture.deferBegin=false;
          await new Promise(resolve=>{voiceFixture.finishBegin=resolve});
        }
        return async()=>{
          voiceFixture.releases++;
          const defer=voiceFixture.deferEnd;
          voiceFixture.deferEnd=false;
          await release();
          if(defer)await new Promise(resolve=>{voiceFixture.finishEnd=resolve});
        };
      };
    });
    if(modelPort){
      await page.click('#assistant-start [data-model-open]');
      await page.selectOption('#model-service:enabled','custom');
      await page.fill('#model-custom','fixture');
      await page.fill('#model-base','http://127.0.0.1:'+modelPort+'/v1');
      await page.fill('#model-secret','browser-fixture-only');
      await page.click('#model-test');await page.click('#model-save:enabled');
      await page.waitForFunction(()=>conversation.provider.startsWith('api_'));
    }
    await waitIdle();
    const provider=await page.evaluate(()=>conversation.provider);
    assert.equal(await page.evaluate(()=>voiceFixture.starts),0);
    assert.deepEqual(await page.evaluate(()=>api('transcribe',{action:'status'})),{available:false});
    await input.fill('原稿');
    await mic();await wait('prepare');await layout('first');
    await page.evaluate(()=>voiceFixture.missing=true);
    await click('prepare');await wait('prepare');
    assert.match(await page.innerText('#owner-voice-panel'),/尚未就绪/);
    assert.equal(await page.evaluate(()=>voiceFixture.starts),0);
    await page.evaluate(()=>voiceFixture.missing=false);
    await click('prepare');await wait('start');
    await click('cancel');await mic();await wait('start');
    assert.equal(await page.evaluate(()=>voiceFixture.starts),0);
    await click('start');await wait('stop');
    assert.match(await checkDraft({text:'录音中不能插入'}),/核对/);
    await say('中间稿',false);assert.equal(await value(),'原稿');
    assert.ok(await page.isDisabled('#owner-send'));
    await input.press('Enter');assert.deepEqual(messages,[]);
    await layout('recording');await click('cancel');
    await page.evaluate(()=>voiceFixture.late());
    assert.equal(await value(),'原稿');
    await mic();await wait('stop');await say('锁失效不得写入');
    await page.evaluate(()=>{voiceFixture.lost();voiceFixture.late()});
    await wait('close');await click('close');
    assert.equal(await value(),'原稿');
    assert.equal(await page.evaluate(()=>voiceFixture.releases),2);
    await mic();await wait('stop');
    await page.evaluate(()=>{
      Object.defineProperty(document,'hidden',{configurable:true,value:true});
      document.dispatchEvent(new Event('visibilitychange'));
      delete document.hidden;
      voiceFixture.late();
    });
    assert.equal(await value(),'原稿');assert.equal(await page.evaluate(()=>ownerSpeech.busy()),false);
    await mic();await wait('stop');await say('新内容');await click('stop');
    assert.equal(await value(),'原稿\n新内容');
    await layout('review');await click('redo');await wait('stop');
    await say('另一段');await click('stop');
    assert.equal(await value(),'原稿\n另一段');
    await click('undo');assert.equal(await value(),'原稿');
    await mic();await wait('stop');
    await page.evaluate(()=>voiceFixture.asr.onerror({error:'not-allowed'}));
    await wait('close');assert.equal(await value(),'原稿');await click('close');
    // 已在服务端取得录音保护，浏览器还没收到结果就超时。立即重试必须等上次释放。
    await page.evaluate(()=>{voiceFixture.timeout=voiceFixture.deferBegin=true});
    await mic();await click('start');
    await page.waitForFunction(()=>!!voiceFixture.finishBegin);
    await page.evaluate(()=>voiceFixture.expire());
    await wait('close');await click('close');
    await page.evaluate(()=>{voiceFixture.timeout=false;voiceFixture.late()});
    assert.equal(await value(),'原稿');
    const attempts=await page.evaluate(()=>voiceFixture.begins);
    await mic();
    assert.equal(await page.evaluate(()=>voiceFixture.begins),attempts,'上次录音保护尚未释放');
    await click('cancel');
    await mic();
    assert.equal(await page.evaluate(()=>voiceFixture.begins),attempts);
    await page.evaluate(()=>voiceFixture.finishBegin());
    await wait('stop');
    assert.equal(await page.evaluate(()=>voiceFixture.begins),attempts+1);
    assert.equal(await page.evaluate(()=>voiceFixture.releases),attempts);
    // 服务已释放，页面迟迟没有收到回包。仍可重新取得保护，旧回包不能结束新录音。
    await page.evaluate(()=>{voiceFixture.deferEnd=true});
    await say('超'.repeat(8001));await click('stop');
    await wait('close');assert.equal(await value(),'原稿');await click('close');
    await page.waitForFunction(()=>!!voiceFixture.finishEnd);
    await mic();await wait('stop');
    await page.evaluate(()=>voiceFixture.finishEnd());
    assert.equal(await page.evaluate(()=>voiceFixture.begins),attempts+2);
    await say('临时',false);
    await page.click('[data-view="inbox"]');await page.waitForFunction(()=>!ownerSpeech.busy());
    await page.evaluate(()=>voiceFixture.late());await page.click('[data-view="secretary-chat"]');
    await waitIdle();assert.equal(await value(),'原稿');
    // 已调用识别器但始终没有开始回调。超时后到达的转写不能写入草稿。
    const starts=await page.evaluate(()=>{voiceFixture.timeout=true;return voiceFixture.starts});
    await mic();
    await page.waitForFunction(n=>voiceFixture.starts===n+1,starts);
    await page.evaluate(()=>{voiceFixture.expire();voiceFixture.timeout=false;voiceFixture.late()});
    await wait('close');await click('close');
    assert.equal(await value(),'原稿');
    if(provider==='codex'){
      // 单秘书模式也要绑定口述稿，切换后不能转发给另一助手。
      await mic();await wait('stop');await say('只留在原助手');await click('stop');
      await select('codebuddy');assert.equal(await value(),'');
      await mic();await wait('stop');
      await select('codex');await page.evaluate(()=>voiceFixture.late());
      assert.equal(await value(),'原稿\n只留在原助手');await click('undo');
      // 编辑已识别的文字后再补充、取消，旧口述依然只能在原助手恢复。
      await mic();await wait('stop');await say('修改前');await click('stop');
      await input.fill('修改后的口述');await mic();await wait('stop');await say('新增');await click('stop');
      await click('undo');await select('codebuddy');assert.equal(await value(),'');
      await select('codex');assert.equal(await value(),'修改后的口述');
      await input.fill('');await input.fill('原稿');
    }
    assert.match(await checkDraft({roleId:'other',text:'错的目标'}),/秘书或会话助手/);
    assert.match(await checkDraft({provider:'other',text:'错的助手'}),/秘书或会话助手/);
    assert.match(await checkDraft({selection:'other',text:'失效的会话'}),/秘书或会话助手/);
    assert.equal(await page.evaluate(()=>{
      const prior=waitingApproval;
      try{
        waitingApproval=true;
        canOpenPhoneDraft({roleId:roleSession.roleId,provider:conversation.provider,
          selection:conversation.selection,text:'审批期间不能插入'});
        return false;
      }catch(e){return /待答或待确认/.test(e.message)}
      finally{waitingApproval=prior}
    }),true);
    assert.equal(await value(),'原稿');
    assert.equal(await checkDraft({text:'我的手机草稿'}),true);
    assert.equal(await value(),'我的手机草稿');
    assert.match(await page.innerText('#intent-title'),/手机草稿/);
    assert.ok(await page.isHidden('#intent-return'));
    assert.match(await checkDraft({text:'不能覆盖保留稿'}),/保留的草稿/);
    await assert.rejects(page.evaluate(()=>connections.roleDrafts()),/待核对/);
    assert.deepEqual(await page.evaluate(()=>connections.roleDrafts({refresh:true})),[]);
    assert.equal(await page.evaluate(()=>window.dispatchEvent(new Event('beforeunload',{cancelable:true}))),false);
    page.once('dialog',dialog=>dialog.dismiss());
    await page.click('#intent-dismiss');assert.equal(await value(),'我的手机草稿');
    page.once('dialog',dialog=>dialog.accept());
    await page.click('#intent-dismiss');assert.equal(await value(),'原稿');
    assert.deepEqual(messages,[]);
    // 本机识别不可用时不会自行录音或提交。模拟工作台提供单独的可选通义识别。
    await page.evaluate(()=>{voiceFixture.asr=null;voiceFixture.state='unavailable'});
    await mic();await wait('stop');await page.evaluate(()=>voiceFixture.asr.onerror({error:'language-not-supported'}));
    await click('close');
    await page.route(url+'api/transcribe',route=>{
      const data=route.request().postDataJSON();asr.push(data);
      return mockReply(route,{json:data.action==='status'?{available:true}:{text:'模拟的云端文字'}});
    });
    await mic();await wait('cloud');assert.deepEqual(asr,[]);
    await click('cloud');await wait('record');
    assert.equal(await page.evaluate(()=>voiceFixture.recorders),0);
    await click('record');await wait('stop');await click('stop');await wait('submit');
    assert.equal(await page.evaluate(()=>voiceFixture.tracks),0);
    assert.deepEqual(asr,[{action:'status'}]);
    await layout('consent');await click('cancel');assert.equal(await value(),'原稿');
    await mic();await click('cloud');await click('record');await click('stop');await click('submit');
    await wait('undo');assert.equal(await value(),'原稿\n模拟的云端文字');
    assert.equal(asr.length,3);assert.equal(asr[2].consent,true);
    assert.deepEqual(Object.keys(asr[2]).sort(),['action','consent','wav']);
    const buffer=Buffer.from(asr[2].wav,'base64');
    assert.equal(buffer.readUInt32LE(24),16000);assert.equal(buffer.readUInt16LE(22),1);
    assert.equal(asr.filter(body=>body.action==='transcribe').length,1);
    await click('undo');await input.fill('');
    if(provider==='codex'){
      // 创建另一秘书并切回。只保存已定稿的文字，正在识别的片段不能进入浏览器存储。
      await page.evaluate(()=>voiceFixture.state='available');
      await mic();await click('start');await wait('stop');await say('第一位的口述');await click('stop');
      await page.click('#team-add');await page.fill('#team-name','协作秘书');await page.click('#team-save');
      await page.waitForFunction(()=>document.readyState!=='loading'&&roleSession.roleId!=='default');
      await waitIdle();assert.equal(await value(),'');
      await page.evaluate(()=>voiceFixture.state='available');
      await mic();await click('start');await wait('stop');await say('第二位的临时内容');
      await page.click('#team-roster button[data-key=default]');
      await page.waitForFunction(()=>document.readyState!=='loading'&&roleSession.roleId==='default');
      await waitIdle();assert.equal(await value(),'第一位的口述');
      assert.doesNotMatch(await page.evaluate(()=>Object.values(sessionStorage).join(' ')),/第二位的临时内容/);
      await click('undo');assert.equal(await value(),'');
    }
    // 明确点击发送后才实际进入本人会话。三种执行助手使用相同链路。
    await page.evaluate(()=>voiceFixture.state='available');
    await mic();await click('start');await wait('stop');
    const text='每周五 16:30 提醒我写周报。用北京时间，只发站内信，错过跳过。';
    await say(text);await click('stop');await wait('undo');
    assert.deepEqual(messages,[]);
    assert.equal((await get('config')).secretary.enabled,false);
    // 真实入队后丢失回执，只按原请求查询，不能自动重发或收到第二份草稿。
    await page.evaluate(()=>{
      const original=window.fetch;
      window.fetch=async(path,init)=>{
        const response=await original(path,init);
        if(path==='/api/workspace'&&JSON.parse(init.body).op==='ownerMessage'&&response.ok){
          window.fetch=original;
          voiceFixture.received=await response.json();
          throw new TypeError('回执中断');
        }
        return response;
      };
    });
    await page.click('#owner-send:enabled');
    await page.waitForSelector('#owner-receipt:visible');
    assert.equal(await page.evaluate(()=>voiceFixture.received.state),'queued');
    assert.match(await checkDraft({text:'待收件核对'}),/核对/);
    assert.equal(await value(),text);
    await page.click('#owner-receipt:enabled');
    await page.waitForFunction(()=>!sendingOwner&&!!setupReview&&ownerText.value==='');
    assert.equal(messages.length,1);assert.equal(messages[0].text,text);
    assert.equal(messages[0].op,'ownerMessage');
    assert.deepEqual(receipts.map(r=>r.requestKey),[messages[0].requestKey]);
    assert.equal(await page.evaluate(()=>conversation.provider),provider);
    assert.ok(await page.isHidden('#owner-voice-panel'));
    assert.equal((await get('config')).subscriptions.length,1);
    assert.equal(await page.evaluate(()=>voiceFixture.tracks),0);
    assert.ok(activity.includes('begin'));
    assert.deepEqual(errors,[]);
    console.log('口述、切换、原稿恢复、转写同意及实际排队试配通过',modelPort?'模型 API':provider);
  }catch(error){
    await snap('dictation-failure');
    console.error(await page.evaluate(()=>({
      phase:document.querySelector('#owner-voice-panel')?.textContent,
      owner:document.querySelector('#owner-error')?.textContent
    })),errors);
    throw error;
  }
};
