'use strict';
// 同一工作台的两位秘书。使用真实配置和信箱，替换声音、系统通知和助手进程。
const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const {once}=require('node:events');
const path=require('node:path');
const {chromium}=require('playwright-core');
const fixture=String.raw`
from pathlib import Path
import runpy, sys, tempfile
from unittest.mock import patch
sys.path.insert(0,'tests')
def play(text, stop, current):
    if current():
        stop.wait(8)
with tempfile.TemporaryDirectory() as root, patch('main.notification_sender', return_value=lambda *_: ''), \
        patch('inbox.announcements.local_speaker', return_value=play):
    sys.argv = ['tests/ui_fixture.py','--port','0','--config',str(Path(root)/'config.json')]
    runpy.run_path('tests/ui_fixture.py', run_name='__main__')
`;
const child=spawn(process.env.PYTHON||'python',['-B','-X','utf8','-u','-c',fixture],{
  cwd:path.resolve(__dirname,'..'),windowsHide:true,stdio:['pipe','pipe','inherit'],
  env:{...process.env,SECRETARY_UI_CONTROL:'stdin',SECRETARY_UI_FIRST:'both'}
});
let browser;
const errors=[];
async function run(){
  const url=await new Promise((resolve,reject)=>{
    let output='';
    child.stdout.on('data',chunk=>{
      output+=chunk;
      const match=output.match(/http:\/\/127\.0\.0\.1:\d+\//);
      if(match)resolve(match[0]);
    });
    child.on('error',reject);
    child.on('exit',()=>reject(Error('工作台启动失败')));
  });
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
  const ctx=await browser.newContext({viewport:{width:1366,height:885}});
  ctx.setDefaultTimeout(16000);
  ctx.on('page',p=>p.on('pageerror',e=>errors.push(e.message)));
  await ctx.route('**/*',route=>route.request().url().startsWith(url)?route.continue():route.abort());
  const p=await ctx.newPage();
  await p.goto(url);
  await p.waitForFunction(()=>team.current()&&!firstUse.detecting()&&secretaryHistoryLoaded);
  await p.fill('#owner-text','不会被新设置覆盖');
  await p.click('#team-add');
  await p.fill('#team-name','协作秘书');
  await p.click('#team-save');
  await p.waitForFunction(()=>document.readyState!=='loading'&&roleSession.roleId!=='default'&&team.current());
  await p.click('#workspace-settings summary');
  await p.click('[data-view="secretary"]');
  const entry=p.locator('#voice-announcements');
  await entry.waitFor();
  for(const width of [320,1366]){
    await p.setViewportSize({width,height:885});
    await entry.scrollIntoViewIfNeeded();
    if(process.env.UI_OUTPUT)await p.screenshot({path:path.join(process.env.UI_OUTPUT,'settings-'+width+'.png')});
    assert.ok(await entry.evaluate(el=>el.getBoundingClientRect().right<=innerWidth+1),'配置入口溢出');
  }
  await p.waitForFunction(()=>secretarySettingsLoaded);
  const enabled=p.locator('#secretary-form [name=enabled]');
  const before=await enabled.isChecked();
  await enabled.setChecked(!before);
  assert.ok(await p.evaluate(()=>dirty.has('secretary')));
  await p.evaluate(async()=>{
    document.body.classList.add('paused');
    try{await window.openAnnouncementSettings()}finally{document.body.classList.remove('paused')}
  });
  assert.ok(!await p.isVisible('#announce-on'));
  await p.click('#voice-announcements');
  await p.waitForSelector('#announce-on');
  const roles=p.locator('[name="announce-role"]');
  assert.equal(await roles.count(),2);
  assert.ok(await roles.nth(0).isChecked());
  assert.ok(!await roles.nth(1).isChecked());
  assert.ok(!await p.isChecked('#announce-on'));
  await p.click('#announce-test');
  await p.waitForFunction(()=>document.querySelector('#announce-test').textContent==='停止播放');
  await p.click('#announce-test');
  await p.waitForFunction(()=>document.querySelector('#announce-test').textContent==='试听');
  await p.check('#announce-on');
  await roles.nth(1).check();
  await p.selectOption('#announce-which','pending');
  await p.selectOption('#announce-style','brief');
  await p.check('#announce-quiet');
  for(const [width,colorScheme] of [[320,'light'],[390,'dark'],[1366,'light']]){
    await p.setViewportSize({width,height:width>400?885:760});
    await p.emulateMedia({colorScheme});
    // 主题切换时背景有过渡动画，避免截到上个主题的中间色。
    if(process.env.UI_OUTPUT)await p.screenshot({path:path.join(process.env.UI_OUTPUT,'announcements-'+width+'.png'),animations:'disabled'});
    assert.ok(await p.locator('#panel').evaluate(el=>el.scrollWidth<=el.clientWidth+1&&el.getBoundingClientRect().right<=innerWidth+1),width+' 溢出');
  }
  assert.equal(await p.innerText('#announce-text'),require('../inbox/announcements.json').brief.pending);
  await p.fill('#announce-from','23:15');
  await p.click('#announce-save');
  await p.waitForFunction(()=>!document.querySelector('#announce-mute').disabled&&document.querySelector('#announce-save').disabled);
  await p.click('#announce-mute');
  await p.waitForFunction(()=>document.querySelector('#announce-mute').textContent==='解除静音');
  assert.ok(await p.isDisabled('#announce-test'));
  await p.click('#panel [data-close="panel"]');
  assert.ok(await p.evaluate(()=>dirty.has('secretary')));
  assert.equal(await enabled.isChecked(),!before);
  await p.evaluate(()=>navigate('inbox'));
  await p.click('#mail-options summary');
  await p.click('[data-op="mailVoice"]');
  assert.ok(await p.isChecked('#announce-on'));
  assert.ok(await roles.nth(1).isChecked());
  assert.equal(await p.inputValue('#announce-from'),'23:15');
  await p.click('#announce-mute');
  await p.waitForFunction(()=>document.querySelector('#announce-mute').textContent==='立即静音');
  await p.uncheck('#announce-quiet');
  await p.click('#announce-save');
  await p.waitForFunction(()=>!document.querySelector('#announce-mute').disabled&&document.querySelector('#announce-save').disabled);
  await p.click('#announce-test');
  await p.waitForFunction(()=>document.querySelector('#announce-test').textContent==='停止播放');
  const voice=await p.evaluate(async()=>{
    const release=await window.beginVoiceCapture();
    try{return await ws('inbox',{action:'announcements'})}finally{await release()}
  });
  assert.ok(voice.recording&&!voice.playing);
  assert.equal((await p.evaluate(()=>ws('inbox',{action:'announcements'}))).recording,false);
  assert.deepEqual(errors,[]);
  console.log('电脑播报设置、双秘书权限、试听与口述互斥、静音、移动布局通过');
}
run().catch(e=>{console.error(e,errors);process.exitCode=1}).finally(async()=>{
  if(browser)await browser.close();
  if(child.exitCode===null&&child.signalCode===null){
    const ended=once(child,'exit');
    child.stdin.end();
    const timeout=setTimeout(()=>child.kill(),18000);
    try{await ended}finally{clearTimeout(timeout)}
  }
});
