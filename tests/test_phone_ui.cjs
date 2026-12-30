'use strict';
// 在隔离的 Chrome 上加载真实手机页面。仅模拟手机入口、语音设备和网络故障。
const assert=require('node:assert/strict');
const path=require('node:path');
const {chromium}=require('playwright-core');
const origin='https://voice.example.invalid';
const assets={
  '/':'companion/index.html','/app.js':'companion/app.js','/style.css':'companion/style.css',
  '/speech.js':'static/speech.js','/dictation.css':'static/dictation.css'
};
const phrase='查本次校对进度';
const sample='只提交草稿，a <script>1</script> & b。';
const name='校对秘书';
const cue='你有一条新进展，请查看站内信。';
const problems=[];
let page,ready=false,revoked=false,issued=0,confirms=0,permission=false;
let latest,disconnect=false,lostReceipt=false,delay=false,narrations=0,pairs=0,prepared=0,uploads=0,cloud=false;
let holdReceipt=null;
async function route(request){
  const http=request.request(),url=new URL(http.url());
  if(url.origin!==origin)return unexpected(request);
  if(Object.hasOwn(assets,url.pathname)&&http.method()==='GET'){
    return request.fulfill({path:path.resolve(__dirname,'../web',assets[url.pathname])});
  }
  if(url.pathname!=='/api/mobile'||http.method()!=='POST')return unexpected(request);
  const data=http.postDataJSON(),headers=http.headers();
  const ok=json=>request.fulfill({json});
  if(headers['x-voice-client']!=='1'||headers.cookie||headers.referer)return unexpected(request);
  if(data.action==='pair'){
    if(headers.authorization||!data.invite||!data.name)return unexpected(request);
    ++pairs;
    return ok({token:'fixture',roleName:name,code:'803625'});
  }
  if(headers.authorization!=='Bearer fixture')return unexpected(request);
  if(revoked)return request.fulfill({status:401,json:{error:'失效'}});
  switch(data.action){
    case 'status':return ok({phase:ready?'ready':'waiting',roleName:name,code:'803625',cloud,announce:permission,
      query:permission?{name:'校对进展',phrases:[phrase]}:null});
    case 'transcribe':
      if(!cloud||data.consent!==true||!data.wav||Object.keys(data).length!==3)return unexpected(request);
      ++uploads;
      return ok({text:'本次转写'});
    case 'prepare':
      ++prepared;
      if(!data.text)return unexpected(request);
      latest={requestId:(++issued).toString(16).padStart(8,'0')+'a'.repeat(24),
        kind:permission&&data.text===phrase?'query':'draft',text:data.text,
        roleName:name,label:data.text===phrase?'校对订阅 · 上一件事 #ab1234cd':'交给电脑核对',expiresIn:120};
      return ok(latest);
    case 'confirm':
      if(data.requestId!==latest.requestId||data.text)return unexpected(request);
      ++confirms;
      latest.state=latest.kind==='draft'?'draft':delay?'queued':'done';
      if(disconnect){disconnect=false;return request.abort('connectionclosed')}
      return ok({state:latest.state,label:latest.label,hint:'查询详情仅显示，不应朗读'});
    case 'receipt':
      if(data.requestId!==latest?.requestId)return unexpected(request);
      if(holdReceipt)await holdReceipt;
      if(lostReceipt){lostReceipt=false;return request.abort('connectionclosed')}
      return ok({state:latest.state,label:latest.label,hint:'按原编号核对'});
    case 'withdraw':
      if(data.requestId!==latest?.requestId||latest.state!=='draft')return unexpected(request);
      return ok({ok:true});
    case 'cue':
      ++narrations;
      if(!permission||latest.state!=='done'||data.requestId!==latest.requestId)return unexpected(request);
      return ok({text:cue});
    default:return unexpected(request);
  }
}
function unexpected(request){
  problems.push('发生未预期的服务请求或消息格式');
  return request.abort();
}
function voiceFixture(){
  window.played=[];
  window.captures=0;
  navigator.mediaDevices.getUserMedia=async()=>{
    window.captures++;
    return {getTracks:()=>[{stop(){window.captures--}}]};
  };
  // 替身仅提供一秒合成静音，不会请求操作系统麦克风。
  window.MediaRecorder=class{
    start(){this.state='recording';this.onstart()}
    stop(){this.state='inactive';this.ondataavailable?.({data:new Blob()});this.onstop?.()}
  };
  window.OfflineAudioContext=class{
    constructor(channels,length,rate){this.rate=rate}
    async decodeAudioData(){
      return {length:this.rate,sampleRate:this.rate,duration:1,getChannelData:()=>new Float32Array(this.rate)};
    }
  };
  const speech=new EventTarget();
  speech.getVoices=()=>[{lang:'zh-CN',localService:false},{lang:'zh-CN',localService:true}];
  speech.speak=msg=>{window.played.push([msg.voice.localService,msg.text]);speech.speaking=true};
  speech.cancel=()=>{speech.speaking=false};
  Object.defineProperty(window,'speechSynthesis',{value:speech});
  Object.defineProperty(window,'SpeechSynthesisUtterance',{value:class{constructor(text){this.text=text}}});
  window.SpeechRecognition=class{
    static async available(){return 'available'}
    get processLocally(){return this.local}
    set processLocally(v){this.local=v}
    start(){
      if(!this.processLocally)throw Error('模拟识别只能在本机执行');
      this.onstart();
      this.onresult({results:[Object.assign([{transcript:'模拟口述内容'}],{isFinal:true})]});
    }
    stop(){this.onend()}
    abort(){}
  };
}
const click=id=>page.click('#'+id);
const shown=id=>page.locator('#'+id).waitFor();
const speech=id=>page.click('[data-speech="'+id+'"]');
const state=text=>page.waitForFunction(want=>document.querySelector('#state').textContent===want,text);
async function assertShortCode(){
  assert.equal(await page.textContent('#request-code'),'本次查询短号　'+latest.requestId.slice(0,8));
  assert(await page.isVisible('#request-code'));
  assert(!await page.locator('#result').evaluate((el,id)=>el.innerText.includes(id),latest.requestId));
}
async function lateReceipt(){
  await click('another');
  await page.fill('#text','第一份草稿');
  await click('prepare');await click('confirm');await state('草稿已交电脑');
  assert(!await page.isVisible('#request-code'));
  let release;
  holdReceipt=new Promise(resolve=>release=resolve);
  const isReceipt=r=>r.method()==='POST'&&r.postDataJSON()?.action==='receipt';
  const sent=page.waitForRequest(isReceipt);
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
  await sent;
  await click('another');await shown('editor');
  await page.fill('#text','第二份草稿');
  const received=page.waitForResponse(r=>isReceipt(r.request()));
  holdReceipt=null;release();
  await (await received).finished();
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  assert(await page.isVisible('#editor'));
  assert.equal(await page.inputValue('#text'),'第二份草稿');
}
async function fit(label){
  for(const [width,colorScheme] of [[320,'light'],[390,'dark'],[720,'light']]){
    await page.setViewportSize({width,height:765});
    await page.emulateMedia({colorScheme});
    const errors=await page.evaluate(()=>[...document.querySelectorAll('body,section,button,.sheet,main')]
      .filter(el=>el.clientWidth>0&&el.scrollWidth>el.clientWidth+1).map(el=>el.id||el.tagName));
    assert.deepEqual(errors,[],label+' 发生横向溢出 '+width);
    if(process.env.UI_OUTPUT)await page.screenshot({path:path.join(process.env.UI_OUTPUT,'phone-'+label+'-'+width+'.png'),fullPage:true});
  }
}
async function run(browser){
  const context=await browser.newContext({hasTouch:true});
  await context.route('**/*',route);
  await context.addInitScript(voiceFixture);
  page=await context.newPage();
  page.setDefaultTimeout(9000);
  page.on('pageerror',()=>problems.push('手机页面脚本异常'));
  page.on('dialog',dialog=>dialog.accept());
  await page.goto(origin+'/');
  await shown('offline');
  await page.goto(origin+'/?connect#pair=example');
  await shown('join');
  assert.equal(await page.evaluate(()=>location.hash),'');
  await fit('pair');
  await click('pair');
  await shown('pending');
  assert.equal(await page.textContent('#code'),'803625');
  await fit('compare');
  ready=true;
  await shown('editor');
  await speech('mic');await speech('start');
  assert.equal(await page.locator('[data-speech=cloud]').count(),0);
  assert(await page.isDisabled('#prepare'));
  await fit('listen');
  await speech('stop');
  assert.equal(await page.inputValue('#text'),'模拟口述内容');
  assert.equal(prepared,0);
  await speech('undo');
  await page.fill('#text',sample);
  await click('prepare');
  await shown('review');
  assert.equal(await page.textContent('#preview-text'),sample);
  assert.equal(await page.locator('#preview-text script').count(),0);
  assert.equal(confirms,0);
  await click('edit');
  await page.fill('#text',sample+'修改');
  await click('prepare');
  assert.equal(prepared,2);
  await click('confirm');await state('草稿已交电脑');
  assert(!await page.isVisible('#request-code'));
  assert.equal(confirms,1);
  assert(!await page.evaluate(text=>JSON.stringify(sessionStorage).includes(text),sample));
  await click('withdraw');await shown('editor');
  assert.equal(await page.inputValue('#text'),sample+'修改');
  permission=true;cloud=true;
  await page.reload();await shown('editor');
  assert(await page.isVisible('#session'));
  await speech('mic');await speech('cloud');
  assert.equal(await page.evaluate(()=>window.captures),0);
  await speech('record');await speech('stop');
  await page.locator('[data-speech=submit]').waitFor();
  assert.equal(await page.evaluate(()=>window.captures),0);
  assert.equal(uploads,0);
  await speech('submit');
  await page.waitForFunction(()=>document.querySelector('#text').value==='本次转写');
  assert.equal(uploads,1);
  assert.equal(prepared,2);
  await speech('undo');
  await page.click('#allowed summary');
  await fit('editable');
  await page.click('#phrases button');
  await click('prepare');await shown('review');
  await fit('preview');
  disconnect=true;
  await click('confirm');await state('发送结果待核对');
  await assertShortCode();
  assert.equal(confirms,2);
  await fit('disconnect');
  lostReceipt=true;
  await page.reload();await shown('retry');
  assert.equal(confirms,2);
  await click('reconnect');await state('查询结果');
  await assertShortCode();
  assert.equal(confirms,2);
  assert.equal(narrations,0); // 刷新不会补播
  await click('another');await page.fill('#text',phrase);
  await click('prepare');await click('confirm');await state('查询结果');
  await shown('stop');
  assert.deepEqual(await page.evaluate(()=>window.played),[[true,cue]]);
  await click('stop');
  assert.equal(await page.evaluate(()=>speechSynthesis.speaking),false);
  await click('another');await click('mute');
  assert.equal(await page.textContent('#playback'),'本机提示已静音');
  await page.reload();await shown('editor');
  assert.equal(await page.textContent('#playback'),'本机提示已静音');
  await page.fill('#text',phrase);await click('prepare');await click('confirm');await state('查询结果');
  assert.equal(narrations,1);
  await click('another');await click('mute');
  delay=true;
  await page.fill('#text',phrase);await click('prepare');await click('confirm');await state('已排队');
  assert(!await page.isVisible('#another'));
  assert.equal(narrations,1);
  await page.evaluate(()=>{
    Object.defineProperty(document,'hidden',{configurable:true,value:true});
    document.dispatchEvent(new Event('visibilitychange'));
  });
  latest.state='done';
  await page.evaluate(()=>{
    delete document.hidden;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await state('查询结果');
  assert.equal(narrations,1);
  for(const interruption of ['offline','receipt','confirm']){
    await click('another');
    await page.fill('#text',phrase);await click('prepare');
    disconnect=interruption==='confirm';
    await click('confirm');await state(interruption==='confirm'?'发送结果待核对':'已排队');
    await assertShortCode();
    if(interruption==='offline'){
      await context.setOffline(true);
      await page.waitForFunction(()=>!navigator.onLine);
    }else if(interruption==='receipt'){
      lostReceipt=true;await click('check');
      await page.waitForFunction(()=>document.getElementById('connection').textContent==='待重连');
    }
    latest.state='done';
    if(interruption==='offline'){
      await context.setOffline(false);
      await page.waitForFunction(()=>navigator.onLine);
    }
    await click('check');await state('查询结果');
    assert.equal(narrations,1);
  }
  await lateReceipt();
  assert.deepEqual(await page.evaluate(()=>window.played),[]);
  assert.equal(narrations,1);
  await click('mute');
  await page.fill('#text',phrase);await click('prepare');await shown('review');
  // 在同一标签页使用另一份配对链接，旧草稿、凭据和待确认内容都不能沿用。
  await page.evaluate(()=>{location.hash='pair=second'});
  await shown('join');
  assert.equal(await page.evaluate(()=>location.hash),'');
  assert.equal(await page.inputValue('#text'),'');
  assert.equal(await page.evaluate(()=>sessionStorage.length),0);
  await click('pair');await shown('editor');
  assert.equal(await page.textContent('#playback'),'前台播报已开启');
  await page.fill('#text',phrase);await click('prepare');
  revoked=true;await click('confirm');await shown('offline');
  assert.equal(await page.evaluate(()=>sessionStorage.length),0);
  assert.equal(await page.inputValue('#text'),'');
  assert.equal(await page.textContent('#preview-text'),'');
  assert.equal(pairs,2);
  assert.deepEqual(problems,[]);
  console.log('手机页面交互通过，覆盖配对、口述、转写同意、草稿与撤回、旧回执、查询短号、断线核对、前台播报、静音恢复与撤权。');
}
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true,args:['--mute-audio']});
  try{await run(browser)}finally{await browser.close()}
})().catch(error=>{
  console.error('手机交互测试失败',error.name,error.stack?.match(/test_phone_ui\.cjs:\d+:\d+/)?.[0]);
  process.exitCode=1;
});
