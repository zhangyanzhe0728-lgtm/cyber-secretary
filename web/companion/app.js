'use strict';
// 此脚本在加载其余资源前移除短时邀请。手机页只访问独立语音入口。
(()=>{
  let invite=new URLSearchParams(location.hash.slice(1)).get('pair');
  if(location.hash)history.replaceState(null,'',location.pathname);
  const storageKey='secretary.voice.session';
  let token='',requestId='',queryRequest=false,muted=false;
  try{
    if(invite!==null)sessionStorage.removeItem(storageKey);
    else{
      const saved=JSON.parse(sessionStorage.getItem(storageKey));
      if(typeof saved?.token==='string'){
        token=saved.token;
        if(typeof saved.requestId==='string')requestId=saved.requestId;
        queryRequest=!!requestId&&saved.queryRequest===true;
        muted=saved.muted===true;
      }
    }
  }catch{} // 禁止存储时只保持在当前页面的内存中。
  document.addEventListener('DOMContentLoaded',start,{once:true});

  function start(){
    const $=id=>document.getElementById(id);
    let stage='',profile=null,prepared=null,receiptState='',voice=null,speaking=null;
    let expiry=0,changing=false,polling=false,lastCheck=0,cueFor='',version=0,generation=0;
    const finished=['done','expired','closed'];

    function persist(){
      try{
        if(token)sessionStorage.setItem(storageKey,JSON.stringify({token,requestId,queryRequest,muted}));
        else sessionStorage.removeItem(storageKey);
      }catch{
        $('session').textContent='关闭或刷新此页会断开连接。';
      }
    }
    function controls(){
      const recording=voice?.busy();
      $('pair').disabled=changing||!$('name').value.trim()||!invite;
      $('text').readOnly=changing;
      $('prepare').disabled=changing||recording||!$('text').value.trim();
      for(const id of ['confirm','edit','check','another','withdraw','reconnect'])$(id).disabled=changing;
      for(const button of $('phrases').children)button.disabled=changing||recording;
      $('speech').inert=changing;
    }
    function connected(){
      $('connection').textContent=({offline:'未连接',join:'未配对',pending:'等待确认',retry:'已断开'})[stage]||'已连接';
    }
    function show(name){
      if(stage!==name)window.scrollTo(0,0);
      if(stage==='editor'&&name!=='editor')voice?.reset();
      if(name!=='review'){prepared=null;clearTimeout(expiry)}
      stage=name;
      for(const section of document.querySelectorAll('main>section'))section.hidden=section.id!==name;
      connected();
      $('session').hidden=!token;
      $('error').textContent='';
      $('cue').hidden=!profile?.announce||!['review','editor','result'].includes(name);
      lastCheck=Date.now();
      controls();
    }
    function clear(){
      version++;generation++;token='';requestId='';invite=null;profile=null;
      muted=false;queryRequest=false;
      stopVoice();voice?.destroy();voice=null;
      $('text').value='';
      for(const id of ['code','target','label','hint','request-code','preview-label','preview-text','query','phrases'])$(id).replaceChildren();
      for(const heading of document.querySelectorAll('.role'))heading.textContent='';
      persist();
      show('offline');
    }
    async function call(action,body={}){
      if(action!=='pair'&&!token)throw Error('请重新配对。');
      const auth=token,original=generation,ticket=version,controller=new AbortController();
      const timeout=setTimeout(()=>controller.abort(),action==='transcribe'?35000:12000);
      try{
        const headers={'Content-Type':'application/json','X-Voice-Client':'1'};
        if(auth)headers.Authorization='Bearer '+auth;
        const response=await fetch('/api/mobile',{
          method:'POST',cache:'no-store',redirect:'error',credentials:'omit',referrerPolicy:'no-referrer',
          headers,body:JSON.stringify({...body,action}),signal:controller.signal
        });
        if(original!==generation)throw Error();
        if((response.status===401||response.status===403)&&token===auth){
          clear();
          $('error').textContent='配对已失效，请在电脑上重新连接。';
          throw Error('配对已失效。');
        }
        const data=await response.json();
        if(original!==generation)throw Error();
        if(!response.ok)throw Object.assign(Error(data.error||'请求未完成，请重新核对。'),{status:response.status});
        if(ticket===version&&$('connection').textContent==='待重连'){$('error').textContent='';connected()}
        return data;
      }catch(error){
        // 断线后允许按原编号查询，不补播失联期间的结果。旧请求不能影响新查询。
        if(original===generation&&body.requestId===requestId&&['confirm','receipt'].includes(action))stopVoice();
        if(error.status)throw error;
        throw Object.assign(Error('连接中断，请核对电脑工作台和网络。'),{offline:true});
      }finally{clearTimeout(timeout)}
    }
    async function perform(fn){
      if(changing)return;
      const ticket=++version;
      changing=true;
      $('error').textContent='';
      controls();
      try{await fn()}
      catch(error){
        if(ticket===version){
          $('error').textContent=error.message;
          if(error.offline)$('connection').textContent='待重连';
        }
      }
      finally{changing=false;controls()}
    }

    // 仅合成一次性的通用提示，不朗读查询结果。离开前台后不补播。
    function localVoice(){
      return window.speechSynthesis?.getVoices().find(v=>v.localService&&/^zh(?:-|_|$)/i.test(v.lang));
    }
    function voiceControl(){
      $('stop').hidden=!speaking;
      $('mute').textContent=muted?'取消静音':'静音';
      $('playback').textContent=muted?'本机提示已静音':speaking?'正在播放提示':localVoice()?'前台播报已开启':'未找到本机中文声音';
    }
    function stopVoice(){
      cueFor='';
      if(speaking){speaking=null;window.speechSynthesis.cancel()}
      voiceControl();
    }
    async function cue(id){
      const speaker=localVoice();
      const allowed=()=>cueFor===id&&requestId===id&&profile?.announce&&stage==='result'&&
        navigator.onLine!==false&&!document.hidden&&!voice?.busy()&&!muted&&!speaking&&speaker&&!window.speechSynthesis.speaking;
      if(!allowed()){cueFor='';return}
      try{
        const {text}=await call('cue',{requestId:id});
        if(!allowed()||!text)return;
        const current=new SpeechSynthesisUtterance(text);
        current.voice=speaker;current.lang=speaker.lang;
        current.onend=current.onerror=()=>{
          if(speaking===current){speaking=null;voiceControl()}
        };
        speaking=current;
        window.speechSynthesis.speak(current);
        voiceControl();
      }catch{if(token&&cueFor===id)$('playback').textContent='未能播放提示，结果仍可查看。'}
      finally{if(cueFor===id)cueFor=''}
    }
    $('mute').onclick=()=>{muted=!muted;stopVoice();persist()};
    $('stop').onclick=stopVoice;
    window.speechSynthesis?.addEventListener?.('voiceschanged',voiceControl);

    function attachVoice(cloud){
      const options={
        host:$('speech'),textarea:$('text'),canStart:()=>!changing&&stage==='editor'&&!document.hidden,
        onBusy:busy=>{if(busy)stopVoice();controls()},
        onText:controls
      };
      if(cloud)options.cloud=async data=>{
        if(data.action==='status')return {available:!!profile?.cloud};
        if(!profile?.cloud||!data.consent||!token||document.hidden)throw Error('当前无法提交语音。');
        return call('transcribe',{consent:true,wav:data.wav});
      };
      voice=window.createDictation(options);
    }
    function setup(data){
      if(data.phase==='waiting'){
        $('target').textContent=data.roleName;
        $('code').textContent=data.code;
        show('pending');
        return;
      }
      if(data.phase!=='ready'||!data.roleName)throw Error('尚未取得配对信息，请重新连接。');
      const changed=JSON.stringify(profile)!==JSON.stringify(data);
      if(!changed)return;
      if(profile&&profile.roleName!==data.roleName){clear();return}
      const reset=profile!==null;
      if(reset){voice?.destroy();stopVoice()}
      profile=data;
      $('code').textContent='';
      for(const node of document.querySelectorAll('.role'))node.textContent=data.roleName;
      $('scope').textContent=data.query?'可直接查询已授权事项，其他消息交给电脑核对。':'只交草稿。需要你在电脑上确认发送。';
      $('allowed').hidden=!data.query;
      $('query').textContent=data.query?.name||'';
      $('phrases').replaceChildren();
      for(const phrase of data.query?.phrases||[]){
        const button=document.createElement('button');
        button.type='button';button.textContent=phrase;
        button.onclick=()=>{
          if($('text').value.trim()&&!confirm('替换当前输入内容？'))return;
          voice?.reset();
          $('text').value=phrase;
          $('text').focus();
          controls();
        };
        $('phrases').append(button);
      }
      attachVoice(data.cloud);
      voiceControl();
      if(requestId)result({state:'check'});
      else show('editor');
    }
    async function connect(){
      try{
        const current=await call('status');
        setup(current);
        // 之前可能只取到了相同的设备状态，原回执在下一次请求时才断线。
        if(token&&current.phase==='ready'&&requestId)await receipt();
      }catch(error){
        if(token)show('retry');
        throw error;
      }
    }
    $('name').oninput=controls;
    $('pair').onclick=()=>perform(async()=>{
      if(!invite)return;
      const data=await call('pair',{invite,name:$('name').value.trim()});
      invite=null;token=data.token;persist();
      setup({...data,phase:'waiting'});
    });
    $('reconnect').onclick=()=>perform(connect);
    $('text').oninput=controls;
    function edit(){
      stopVoice();
      $('allowed').open=false;
      show('editor');
      $('text').focus();
    }
    function leaveResult(){
      // “再说一条”不会启动新请求，也必须让原回执的轮询过期。
      version++;
      requestId='';queryRequest=false;persist();edit();
    }
    $('edit').onclick=edit;
    // 长文字让页面重新排版时，原位置的第二次点按可能落在刚出现的确认按钮上。
    let reviewTap=null;
    $('prepare').addEventListener('click',event=>{
      reviewTap=event.detail||event.pointerType?{time:event.timeStamp,x:event.clientX,y:event.clientY}:null;
    },true);
    $('confirm').addEventListener('click',event=>{
      if(!reviewTap||(!event.detail&&!event.pointerType))return;
      const prior=reviewTap;
      if(event.timeStamp-prior.time<650&&Math.hypot(event.clientX-prior.x,event.clientY-prior.y)<16){
        event.preventDefault();event.stopImmediatePropagation();
        reviewTap.time=event.timeStamp;
      }
    },true);
    $('prepare').onclick=()=>perform(async()=>{
      const text=$('text').value.trim();
      if(!text||text.length>800||voice?.busy()||requestId)return;
      const preview=await call('prepare',{text});
      if(!token||text!==$('text').value.trim()||!preview.requestId||preview.roleName!==profile.roleName||
          !['query','draft'].includes(preview.kind)||preview.text!==text||!preview.label)
        throw Error('核对内容已变化，请重新核对。');
      prepared=preview;
      const query=preview.kind==='query';
      $('instruction').textContent=query?'确认这次查询':'交给电脑核对';
      $('preview-label').textContent=preview.label;
      $('preview-text').textContent=preview.text;
      $('safety').textContent=query?'仅查询上面列出的对象，不执行其他操作。':'这一步只提交草稿。电脑确认发送后，秘书才会收到。';
      $('confirm').textContent=query?'确认查询':'提交草稿';
      show('review');
      expiry=setTimeout(()=>{
        if(prepared!==preview||requestId)return;
        show('editor');$('error').textContent='已超过确认时间，请重新核对。';
      },preview.expiresIn*1000);
    });

    const labels={draft:'草稿已交电脑',queued:'已排队',running:'查询中',done:'查询结果',check:'发送结果待核对',
      expired:'原编号已过期',pending:'等待确认结果',taken:'电脑已领取草稿',closed:'电脑已处理草稿'};
    function result(data){
      const state=Object.hasOwn(labels,data?.state)?data.state:'check';
      receiptState=state;
      $('state').textContent=labels[state];
      const showCode=queryRequest&&/^[a-f0-9]{32}$/.test(requestId);
      $('request-code').hidden=!showCode;
      $('request-code').textContent=showCode?'本次查询短号　'+requestId.slice(0,8):'';
      $('label').textContent=data.label||'';
      $('hint').textContent=data.hint||'';
      $('receipt').hidden=!data.label&&!data.hint;
      const uncertain=['pending','check'].includes(state);
      const by=Number.isSafeInteger(data.expiresAt)?'在 '+new Date(data.expiresAt).toLocaleString('zh-CN',
        {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false})+' 前':'尽快';
      $('receipt-note').textContent=uncertain?'可以按原编号核对，不会重复发送。仍不确定时请查看电脑。':
        state==='draft'?'请'+by+'用电脑领取草稿，核对后再发送。解除配对后会失效。':
        state==='taken'?'请'+by+'回到原工作台页面核对草稿。领取后不能从手机撤回。':
        state==='closed'?'打开或放弃草稿都不会自动派单。':'';
      $('withdraw').hidden=state!=='draft';
      $('check').hidden=finished.includes(state);
      $('check').textContent=uncertain?'核对是否送达':'查进度';
      $('another').hidden=!finished.includes(state)&&!['draft','taken','check'].includes(state);
      $('another').textContent=state==='check'?'在电脑核对后另写一条':'再说一条';
      show('result');
      if(state==='done'&&cueFor)cue(requestId);
    }
    async function receipt(){
      const id=requestId;
      const data=await call('receipt',{requestId:id});
      if(token&&requestId===id)result(data);
    }
    $('confirm').onclick=()=>perform(async()=>{
      if(!prepared||requestId)return;
      if($('text').value.trim()!==prepared.text){edit();throw Error('内容改变，请重新核对。')}
      // 在发送之前保留原编号。丢失回执或整页重载后只核对，不能再发一次。
      const label=prepared.label;
      requestId=prepared.requestId;
      queryRequest=prepared.kind==='query';
      if(queryRequest&&profile.announce&&!muted&&!document.hidden&&navigator.onLine!==false)cueFor=requestId;
      persist();clearTimeout(expiry);
      try{
        const data=await call('confirm',{requestId});
        if(token)result(data);
      }catch(error){
        if(token)result({state:'check',label});
        throw error;
      }
    });
    $('check').onclick=()=>perform(receipt);
    $('withdraw').onclick=()=>perform(async()=>{
      try{
        const reply=await call('withdraw',{requestId});
        if(!reply.ok)throw Error('请核对状态。');
        leaveResult();
      }catch(error){
        if(token)result({state:'check'});
        throw error;
      }
    });
    $('another').onclick=()=>{
      if(receiptState==='draft'){
        if(!confirm('这份草稿仍在电脑上等待领取。继续后不能再从手机撤回，另写一条吗？'))return;
      }else if(receiptState==='check'){
        if(!confirm('请先在电脑核对是否送达。继续后将不再跟踪原编号，避免重复发送。另写一条吗？'))return;
      }else if(receiptState!=='taken'&&!finished.includes(receiptState))return;
      $('text').value='';
      leaveResult();
    };

    async function poll(){
      if(!token||stage==='retry'||document.hidden||polling||changing)return;
      const checking=stage==='result'&&!finished.includes(receiptState);
      if(Date.now()-lastCheck<(checking||stage==='pending'?3000:10000))return;
      const current=version,id=requestId,scene=stage;
      const active=()=>token&&current===version&&id===requestId&&scene===stage;
      polling=true;
      try{
        const data=await call(checking?'receipt':'status',checking?{requestId}:{});
        if(active()){
          if(checking)result(data);else setup(data);
        }
      }catch{
        if(active()){
          $('error').textContent='暂时无法核对连接，请检查网络。';
          $('connection').textContent='待重连';
        }
      }finally{polling=false;if(active())lastCheck=Date.now()}
    }
    function suspend(){voice?.cancel();stopVoice()}
    document.addEventListener('visibilitychange',()=>{
      if(document.hidden)suspend();
      else{lastCheck=0;poll()}
    });
    window.addEventListener('pagehide',suspend);
    window.addEventListener('offline',stopVoice);
    // 在同一标签页打开另一份配对链接时，浏览器可能只更新 fragment。
    window.addEventListener('hashchange',()=>{
      const next=new URLSearchParams(location.hash.slice(1)).get('pair');
      history.replaceState(null,'',location.pathname);
      if(!next||!window.isSecureContext)return;
      clear();
      invite=next;
      show('join');
    });
    setInterval(poll,1000);
    if(!window.isSecureContext){
      clear();$('error').textContent='请使用工作台生成的安全链接。';
    }else if(invite)show('join');
    else if(token)perform(connect);
    else show('offline');
  }
})();
