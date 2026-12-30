'use strict';
// 电脑和已配对页面共用。只填输入框，不能选择目标、提交任务或批准操作。
(()=>{
  const language='zh-CN',seconds=20,rate=16000;
  const audioError='录音未能完成，请检查麦克风权限，或改用打字。';
  const unsupported='此浏览器暂不支持中文本机识别。可以使用系统听写或打字。';
  const microphone='<svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="8.5" y="2" width="7" height="12" rx="3.5"/><path d="M5 10a7 7 0 0 0 14 0M12 17v5M9 22h6"/></svg>';
  function pack(samples){
    const data=new ArrayBuffer(44+samples.length*2),view=new DataView(data);
    const word=(offset,text)=>[...text].forEach((c,i)=>view.setUint8(offset+i,c.charCodeAt(0)));
    const u32=(offset,value)=>view.setUint32(offset,value,true);
    const u16=(offset,value)=>view.setUint16(offset,value,true);
    word(0,'RIFF');u32(4,data.byteLength-8);word(8,'WAVEfmt ');u32(16,16);u16(20,1);u16(22,1);
    u32(24,rate);u32(28,2*rate);u16(32,2);u16(34,16);word(36,'data');u32(40,data.byteLength-44);
    samples.forEach((v,i)=>view.setInt16(44+i*2,Math.round(Math.max(-1,Math.min(1,v))*32767),true));
    let binary='';
    const bytes=new Uint8Array(data);
    for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
    return btoa(binary);
  }
  function stopTracks(stream){stream?.getTracks().forEach(track=>track.stop())}
  window.createDictation=function({host,textarea,trigger,cloud,beginCapture,canStart=()=>true,
                                    target=()=>'',onBusy=()=>{},onText=()=>{}}){
    let session=null,prepared=false,undo=null,writing=false,destroyed=false,spoken=false;
    let releasing=Promise.resolve();
    const Recognition=window.SpeechRecognition||window.webkitSpeechRecognition;
    const canRecord=()=>window.isSecureContext&&navigator.mediaDevices?.getUserMedia&&
      window.MediaRecorder&&window.OfflineAudioContext;
    const hasCloud=()=>cloud&&canRecord();
    host.classList.add('speech-input');
    let lastPress=-Infinity;
    function pressed(event){
      if(event.detail||event.pointerType)lastPress=performance.now();
    }
    function button(action,label,fn,primary=false){
      const node=document.createElement('button');
      node.type='button';node.dataset.speech=action;node.textContent=label;
      if(primary)node.className='speech-main';
      // 同一位置会从“说完了”变成“同意并转写”或“重说”，防止一次连击额外授权。
      const guard=500-(performance.now()-lastPress);
      if(guard>0&&['start','record','submit','redo'].includes(action)){
        node.disabled=true;
        setTimeout(()=>{node.disabled=false},guard);
      }
      node.onclick=event=>{pressed(event);fn()};
      return node;
    }
    function mic(node){
      node.innerHTML=microphone;
      node.append(document.createTextNode('口述'));
      node.dataset.speech='mic';
      node.onclick=event=>{pressed(event);open()};
      return node;
    }
    function panel(title,message,actions,kind=''){
      const focused=host.contains(document.activeElement)||trigger===document.activeElement;
      const hint=document.createElement('div'),line=document.createElement('div');
      const strong=document.createElement('strong'),note=document.createElement('span');
      hint.setAttribute('role',kind==='error'?'alert':'status');
      strong.textContent=title;note.textContent=message;
      hint.append(strong,note);line.className='speech-actions';line.append(...actions);
      host.replaceChildren(hint,line);host.dataset.speechState=kind;
      host.hidden=false;
      if(trigger)trigger.hidden=true;
      // 连续按 Enter 不能从上一步直接同意上传。
      if(focused)actions[0]?.focus({preventScroll:true});
      return note;
    }
    function idle(){
      if(undo&&textarea.value===undo.value){
        panel('口述草稿',undo.cutoff?'已达到时长上限，请核对内容是否完整。':'可修改，尚未发送。',[
          button('undo','取消口述',restore),button('redo','重说',()=>open(true))
        ],'review');
      }else{
        undo=null;host.replaceChildren();host.dataset.speechState='idle';
        if(trigger){trigger.hidden=false;host.hidden=true}
        else{host.hidden=false;host.append(mic(button('mic','')))}
      }
    }
    function current(s){
      return s===session&&!destroyed&&!document.hidden&&host.isConnected&&textarea.isConnected&&
        !textarea.disabled&&!textarea.readOnly&&textarea.value===s.original&&target()===s.key&&canStart();
    }
    function valid(s){
      if(current(s))return true;
      if(s===session)cancel();
      return false;
    }
    function captureDone(s){
      stopTracks(s.stream);s.stream=null;
      if(s.capture){
        // 即使准备期间已取消或超时，迟到的录音保护仍归原操作，收到后只释放一次。
        // 释放回包丢失不能一直挡住重试。超时后仍由服务端裁定互斥，迟到的清理继续执行。
        releasing=new Promise(resolve=>{
          const timer=setTimeout(resolve,5000);
          const finished=()=>{clearTimeout(timer);resolve()};
          s.capture.then(unlock=>unlock?.()).then(finished,finished);
        });
        s.capture=null;
      }
      clearTimeout(s.timer);
    }
    function end(){
      const s=session;
      if(!s)return;
      session=null;
      if(s.asr){
        s.asr.onresult=s.asr.onerror=s.asr.onend=s.asr.onstart=null;
        try{s.asr.abort()}catch{}
      }
      if(s.recorder){
        s.recorder.onstop=s.recorder.onerror=s.recorder.ondataavailable=s.recorder.onstart=null;
        try{if(s.recorder.state!=='inactive')s.recorder.stop()}catch{}
      }
      s.chunks=[];s.wav=null;
      captureDone(s);
      onBusy(false);
    }
    function cancel(){end();idle()}
    function reset(){undo=null;spoken=false;cancel()}
    function error(s,message){
      if(s&&s!==session)return;
      end();
      panel('未写入草稿',message,[button('close','返回',cancel)],'error');
    }
    function delay(s,fn,ms){
      clearTimeout(s.timer);
      s.timer=setTimeout(()=>{if(valid(s))fn()},ms);
    }
    function setText(text){
      writing=true;
      try{
        textarea.value=text;
        textarea.dispatchEvent(new Event('input',{bubbles:true}));
        onText(text);
      }finally{writing=false}
      idle();
      textarea.focus({preventScroll:true});
    }
    function restore(){
      if(!undo||textarea.value!==undo.value||textarea.readOnly||textarea.disabled||!canStart())return;
      const before=undo.before;
      spoken=undo.retained;
      undo=null;setText(before);
    }
    function finish(s,result){
      if(!valid(s))return;
      const text=typeof result==='string'?result.replace(/\r\n?/g,'\n').trim():'';
      if(!text||text.includes('\0'))return error(s,'没有听清，请重说或打字。');
      const value=s.before+(s.before&&!/\s$/.test(s.before)?'\n':'')+text;
      if(textarea.maxLength>=0&&value.length>textarea.maxLength)
        return error(s,'合并后超出输入框字数上限，请缩短口述。原稿已保留。');
      end();
      spoken=true;
      undo={value,before:s.before,retained:s.retained,cutoff:s.cutoff};
      setText(value);
    }
    const back=()=>button('cancel','取消',cancel);
    function recording(s,stop){
      if(!valid(s))return;
      const note=panel('正在听你说','最长 20 秒',[back(),button('stop','说完了',()=>{
        if(valid(s))stop();
      },true)],'listening');
      // 编码器会补齐最后一帧，留出余量。超长录音在转换时整段拒绝，不能静默截取。
      delay(s,()=>{s.cutoff=true;stop()},seconds*1000-(s.recorder?500:0));
      return note;
    }
    async function acquire(s){
      if(!valid(s))return false;
      panel('正在准备麦克风','请允许麦克风访问。',[back()]);
      delay(s,()=>error(s,audioError),30000);
      if(beginCapture){
        // 同一个输入框重试前等上一段完成清理。等待期间切换助手或取消，不能再申请录音。
        s.capture=releasing.then(()=>valid(s)?beginCapture(()=>error(s,'口述已停止，请重新核对播报状态。')):null);
        try{await s.capture}
        catch{error(s,'正在切换播报状态，请稍后重试。');return false}
        if(!valid(s))return false;
      }
      return true;
    }
    async function local(s){
      if(!await acquire(s)||!valid(s))return;
      try{
        const recognizer=s.asr=new Recognition();
        if(!('processLocally' in recognizer))return error(s,unsupported);
        recognizer.processLocally=true;
        if(recognizer.processLocally!==true)return error(s,unsupported);
        recognizer.lang=language;recognizer.continuous=true;recognizer.interimResults=true;
        let transcript='',hint;
        recognizer.onresult=e=>{
          if(!valid(s))return;
          let final='',live='';
          for(const result of Array.from(e.results)){
            if(result.isFinal)final+=result[0].transcript;
            live+=result[0].transcript;
          }
          transcript=final;
          if(hint)hint.textContent=live.slice(-90);
        };
        recognizer.onstart=()=>{hint=recording(s,()=>{
          panel('正在整理口述','请稍候。',[back()]);
          delay(s,()=>error(s,'未取得完整结果，请重说。'),5000);
          try{recognizer.stop()}catch{error(s,audioError)}
        })};
        recognizer.onend=()=>finish(s,transcript);
        recognizer.onerror=e=>{
          if(session!==s)return;
          if(e.error!=='no-speech')prepared=false;
          error(s,e.error==='no-speech'?'没有听清，请重说或打字。':
            e.error==='language-not-supported'?unsupported:audioError);
        };
        recognizer.start();
      }catch{if(s===session)prepared=false;error(s,audioError)}
    }
    async function upload(s){
      if(!valid(s)||!s.wav)return;
      const wav=s.wav;
      s.wav=null;
      panel('通义正在转写','录音已提交。停止等待不会撤回本次请求。',[button('cancel','停止等待',cancel)]);
      delay(s,()=>error(s,'转写超时，录音没有重发。'),40000);
      try{
        const data=await cloud({action:'transcribe',consent:true,wav});
        finish(s,data.text);
      }catch{error(s,'转写未完成，录音没有重发。请检查通义设置或改用打字。')}
    }
    async function convert(s){
      if(!valid(s))return;
      captureDone(s);
      delay(s,()=>error(s,audioError),15000);
      try{
        const buffer=await new Blob(s.chunks).arrayBuffer();
        s.chunks=[];
        if(!valid(s))return;
        const pcm=await new OfflineAudioContext(1,1,rate).decodeAudioData(buffer);
        if(!valid(s))return;
        if(pcm.sampleRate!==rate||!pcm.length||pcm.length>seconds*rate)return error(s,'录音长度不符，请缩短后重说。');
        s.wav=pack(pcm.getChannelData(0));
        panel('将录音交给通义转写？','仅发送这段约 '+Math.ceil(pcm.duration)+' 秒的录音到阿里云通义（北京），可能按量计费。不会发送草稿和聊天记录。',[
          back(),button('submit','同意并转写',()=>upload(s),true)
        ]);
        delay(s,cancel,90000);
      }catch{error(s,audioError)}
    }
    async function record(s){
      if(!await acquire(s)||!valid(s))return;
      try{
        const stream=await navigator.mediaDevices.getUserMedia({audio:true,video:false});
        if(!valid(s)){stopTracks(stream);return}
        s.stream=stream;
        const recorder=s.recorder=new MediaRecorder(stream);
        recorder.ondataavailable=e=>{if(session===s)s.chunks.push(e.data)};
        recorder.onerror=()=>error(s,audioError);
        recorder.onstop=()=>convert(s);
        recorder.onstart=()=>recording(s,()=>{
          panel('正在准备录音','录音尚未上传。',[back()]);
          delay(s,()=>error(s,audioError),5000);
          try{recorder.stop()}catch{error(s,audioError)}
        });
        recorder.start();
      }catch{error(s,audioError)}
    }
    async function checkCloud(s){
      if(!valid(s))return;
      panel('正在核对通义设置','尚未开始录音。',[back()]);
      delay(s,()=>error(s,'未能连接工作台，请稍后重试。'),10000);
      try{
        const {available}=await cloud({action:'status'});
        if(!valid(s))return;
        clearTimeout(s.timer);
        if(available!==true)return error(s,'此工作台未配置通义语音识别，请使用系统听写或打字。');
        panel('使用通义语音识别','录音结束后由你确认是否交给阿里云通义（北京）转写，可能按量计费。',[
          back(),button('record','开始录音',()=>record(s),true)
        ]);
      }catch{error(s,'无法核对通义设置，请使用系统听写或打字。')}
    }
    async function prepare(s,install=false){
      if(!valid(s))return;
      const config={langs:[language],processLocally:true};
      panel(install?'正在准备中文语音包':'正在检测本机识别','尚未使用麦克风。',[back()]);
      delay(s,()=>error(s,'没有取得本机识别状态，请稍后再试。'),install?120000:12000);
      let state='unavailable';
      try{
        if(window.isSecureContext&&Recognition?.available&&'processLocally' in Recognition.prototype){
          if(install)await Recognition.install(config);
          if(!valid(s))return;
          state=await Recognition.available(config);
        }
      }catch{}
      if(!valid(s))return;
      clearTimeout(s.timer);
      const ready=state==='available';
      const actions=[back()];
      if(hasCloud())actions.push(button('cloud','改用通义',()=>checkCloud(s)));
      let note=unsupported;
      if(ready){
        note='中文语音留在本机，识别后可修改。';
        // 检测和下载语音包不代表允许打开麦克风。本页首次开始需要本人明确点选。
        actions.push(button('start','开始口述',()=>{if(valid(s)){prepared=true;local(s)}},true));
      }else if(['downloadable','downloading'].includes(state)&&Recognition.install){
        note=install?'中文语音包尚未就绪，请稍后再试。':'浏览器可能需要下载中文语音包，录音留在本机。';
        actions.push(button('prepare','启用本机识别',()=>prepare(s,true),true));
      }
      panel(ready?'本机识别已就绪':'启用口述',note,actions);
    }
    function open(again=false){
      if(session||destroyed)return;
      if(!canStart()||textarea.disabled||textarea.readOnly)
        return error(null,'请先核对当前会话、草稿和待确认事项。');
      const redo=again&&undo?.value===textarea.value;
      const s=session={original:textarea.value,before:redo?undo.before:textarea.value,
        retained:redo?undo.retained:spoken,key:target(),chunks:[]};
      onBusy(true);
      if(prepared)local(s);
      else prepare(s);
    }
    function input(){
      if(writing)return;
      if(!textarea.value)spoken=false;
      if(session||undo||host.dataset.speechState==='error'){undo=null;cancel()}
    }
    function sync(){
      if(session)valid(session);
      if(!textarea.value)spoken=false;
      if(undo&&undo.value!==textarea.value){undo=null;idle()}
    }
    // 仅随已有草稿附带字符位置和来源标记。撤销追加口述后，旧口述仍归原助手。
    function draft(){
      if(!spoken||!textarea.value)return null;
      return undo?.value===textarea.value?
        {start:undo.before.length,retained:!!undo.retained,cutoff:!!undo.cutoff}:{start:-1};
    }
    function resume(meta){
      end();undo=null;
      const start=meta?.start;
      spoken=!!textarea.value&&Number.isInteger(start)&&start>=-1&&start<textarea.value.length;
      if(spoken&&start>=0)undo={value:textarea.value,before:textarea.value.slice(0,start),
        retained:!!meta.retained,cutoff:!!meta.cutoff};
      idle();
    }
    function hide(){if(document.hidden)cancel()}
    function escape(e){if(e.key==='Escape'&&session)cancel()}
    function destroy(){
      destroyed=true;end();undo=null;
      textarea.removeEventListener('input',input);
      document.removeEventListener('visibilitychange',hide);
      document.removeEventListener('keydown',escape);
      window.removeEventListener('pagehide',cancel);
      if(trigger){trigger.onclick=null;trigger.hidden=true}
      host.replaceChildren();host.hidden=true;
    }
    textarea.addEventListener('input',input);
    document.addEventListener('visibilitychange',hide);
    document.addEventListener('keydown',escape);
    window.addEventListener('pagehide',cancel);
    if(trigger)mic(trigger);
    idle();
    return {cancel,reset,destroy,busy:()=>!!session,sync,draft,resume};
  };
})();
