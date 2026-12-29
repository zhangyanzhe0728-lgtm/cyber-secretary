'use strict';
// 检查、安装和授权不读取草稿，也不调用消息接口。每个助手只轮询自己的接入尝试。
const firstUse=(()=>{
  const connected=new Set(['chatgpt','apiKey','provider','ready']);
  const working=new Set(['checking','installing','authorizing','cancelling']);
  const account=$('#first-account'),primary=$('#first-action'),alternate=$('#first-alt');
  const progress=$('#first-progress'),later=$('#first-later'),dialog=$('#assistant-dialog');
  const buttons=$('#first-actions'),foot=$('#first-foot'),form=$('#owner-form');
  const phases={checking:'正在检测',missing:'未安装',login:'已安装 · 待登录',authorizing:'等待授权',
    apiKey:'API Key',provider:'自定义服务',chatgpt:'ChatGPT',ready:'已连接',unsupported:'需手动安装',
    timeout:'检测超时',loginFailed:'登录未完成',installFailed:'安装未完成',installing:'正在安装',
    cancelling:'正在取消',cancelUnknown:'待核对',restricted:'需要核对权限',launch:'启动失败',
    cancelled:'已取消',offline:'暂时离线'};
  const states=new Map(),pending=new Set(),timers=new Map(),probing=new Set(),checkedAt=new Map();
  let modalAttempt='',closeRequested=false;
  let scanning=false,started=false,modal=null,skipped=false,state={},lastContext='',mode=null;
  const access=p=>p?.modelApi?p:states.get(p?.id)||{phase:'checking'};
  const ready=p=>connected.has(access(p).phase)&&access(p).quota!=='limited';
  const busy=p=>scanning||!!modal||probing.has(p?.id);
  const detecting=()=>!!probing.size;
  function label(p,short=false){
    if(p?.modelApi)return modelApi.status(p);
    const {phase,plan,quota}=access(p);
    if(quota==='limited')return !short&&plan?'ChatGPT '+plan+' · 额度受限':'额度受限';
    if(phase==='chatgpt'){
      const title=plan?'ChatGPT '+plan:'已登录 ChatGPT';
      if(short)return plan||'已登录';
      return title+(quota==='available'?' · 额度可用':' · 额度未核实');
    }
    if(!short&&phase==='ready')return '已连接 · 套餐与额度未核实';
    if(!short&&phase==='apiKey')return 'API Key · 按量计费';
    return phases[phase]||'检测失败';
  }
  function next(p){
    const phase=access(p).phase;
    if(!p?.managed||access(p).quota==='limited')return 'check';
    if(['missing','installFailed'].includes(phase))return 'install';
    if(['login','loginFailed'].includes(phase))return 'login';
    return 'check';
  }
  function labelAction(p){
    if(p?.modelApi)return p.quota==='limited'?'调整上限':'更新密钥';
    if(probing.has(p.id))return '检测中…';
    if(access(p).phase==='unsupported'||!p.managed)return '查看安装说明';
    return {check:'重新检测',install:'安装并登录',login:'登录'}[next(p)];
  }
  async function request(p,action){
    const data={action};
    if(!p.nativeThreads)data.provider=p.id;
    if(!['check','status'].includes(action))data.attempt=access(p).attempt;
    try{return await api('secretary/first-use',data)}
    catch{return {phase:'offline'}}
  }
  function update(p){
    if(p?.phase&&!['idle','installed'].includes(p.phase)&&!probing.has(p.id)&&modal?.id!==p.id)
      remember(p,p);
  }
  function recommend(){
    if(conversation.automatic&&!modal&&!skipped&&!pendingOwner&&!sendingOwner&&!checkingReceipt&&
       !secretaryMessages.size&&!ownerText.value.trim()&&!connections.busy())
      return connections.choose(null,true);
  }
  function remember(p,result){
    states.set(p.id,result);
    if(result.phase==='ready')checkedAt.set(p.id,performance.now());
    else checkedAt.delete(p.id);
  }
  async function probe(p,result){
    probing.add(p.id);
    if(!result)result=await request(p,'check');
    while(working.has(result.phase)){
      states.set(p.id,result);
      await new Promise(resolve=>setTimeout(resolve,350));
      result=await request(p,'status');
    }
    remember(p,result);
    probing.delete(p.id);
    if(!scanning)updateComposer();
  }
  async function verify(p){
    if(p.modelApi)return p;
    if(!checkedAt.has(p.id)||performance.now()-checkedAt.get(p.id)>4000){
      const checking=probe(p);
      updateComposer();
      await checking;
    }
    checkedAt.delete(p.id);
    return access(p);
  }
  async function refresh(){
    if(busy()||detecting()||!connections.entries().length)return;
    started=true;scanning=true;skipped=false;
    const at=conversation.selection;
    const local=connections.entries().filter(p=>!p.modelApi);
    for(const p of local)states.set(p.id,{phase:'checking'});
    updateComposer();
    let remaining;
    try{
      // 不让慢启动或另一页未完成的授权挡住其他助手，迟到的检测也不能换走正在编辑的草稿。
      const grace=new Promise(resolve=>setTimeout(resolve,1800));
      const all=Promise.all(local.map(p=>probe(p)));
      await Promise.race([all,grace]);
      if(probing.size)remaining=all;
      if(at===conversation.selection)await recommend();
    }finally{
      scanning=false;updateComposer();
    }
    // 较晚的额度可能在推荐请求已发出、页面还未收到响应时返回。
    if(remaining){
      await remaining;
      await recommend();
      updateComposer();
    }
  }
  function close(){
    if(dialog.open)dialog.close();
    if(!modal)return;
    clearTimeout(timers.get(modal.id));
    modal=null;modalAttempt='';closeRequested=false;
    $('.compose-controls').prepend(account);
    $('.send-options').before(buttons);
    $('#chat-scope').before(progress);
    $('#owner-error').before(foot);
    updateComposer();
  }
  function dismiss(){
    if(!modal)return;
    if(pending.has(modal.id)){closeRequested=true;return}
    if(modalAttempt&&working.has(access(modal).phase))advance('cancel',true);
    else close();
  }
  async function advance(action,dismissing=false){
    const p=modal;
    if(!p||pending.has(p.id))return;
    clearTimeout(timers.get(p.id));
    pending.add(p.id);
    if(action!=='status')primary.disabled=alternate.disabled=true;
    if(action==='cancel')dismissing=true;
    const result=await request(p,action);
    pending.delete(p.id);
    if(modal!==p)return;
    const starting=action==='install'||action==='login';
    const foreign=starting?!result.started:modalAttempt?result.attempt!==modalAttempt:
      ['installing','authorizing','cancelling'].includes(result.phase);
    if(result.phase!=='offline'&&foreign){
      // 另一页已开始新尝试。旧弹窗只能观察，不能继续授权、取消或改投。
      remember(p,result);
      close();
      if(working.has(result.phase))await probe(p,result);
      return;
    }
    if(starting&&result.started)modalAttempt=result.attempt;
    remember(p,result);
    if(closeRequested){
      closeRequested=false;
      if(working.has(result.phase)&&!dismissing)return dismiss();
      dismissing=true;
    }
    if(working.has(result.phase)){
      timers.set(p.id,setTimeout(()=>advance('status',dismissing),result.phase==='checking'?250:550));
    }else if(result.phase==='cancelled'){
      if(dismissing){close();await probe(p);return}
      return advance('check');
    }else if(connected.has(result.phase)){
      close();
      if(dismissing)return;
      if(ready(p))await connections.choose(p);
      else connections.openMenu(true);
      return;
    }
    updateComposer();
  }
  function begin(p){
    if(p.modelApi)return modelApi.begin(p);
    if(busy(p))return;
    const action=next(p);
    if(!p.managed||access(p).phase==='unsupported'){
      if(p.installUrl)window.open(p.installUrl,'_blank','noopener,noreferrer');
      return;
    }
    modal=p;modalAttempt='';skipped=false;
    $('#assistant-status').append(account,progress,foot);
    $('#assistant-actions').append(buttons);
    updateComposer();
    dialog.showModal();
    advance(action);
  }
  dialog.oncancel=e=>{e.preventDefault();dismiss()};
  $('#assistant-close').onclick=dismiss;
  function button(node,label,action){
    node.hidden=!label;node.disabled=!!modal&&pending.has(modal.id)||!action;
    node.textContent=label||'';node.dataset.action=action||'';
  }
  function show(title,note,icon,foot,action,label,alt,altLabel){
    $('#first-heading').textContent=title;
    $('#first-note').textContent=note;
    $('#first-help').textContent=foot;
    for(const shape of account.querySelectorAll('[data-icon]'))
      shape.toggleAttribute('hidden',shape.dataset.icon!==icon);
    account.classList.toggle('first-error',icon==='alert');
    button(primary,label,action);
    button(alternate,altLabel,alt);
  }
  function render(phase,enable,p){
    const name=p.name;
    if(p.modelApi)return show('请更新 '+p.shortName+' 的密钥','该连接已暂停。','alert','','model','更新密钥');
    if(!p.nativeThreads){
      const hint=p.loginHint;
      switch(phase){
        case 'missing':return show('需要安装 '+name,'','download',hint,'install','安装并登录');
        case 'installing':return show('正在下载 '+name+' · '+(state.progress||0)+'%','','clock',hint,'cancel','取消安装');
        case 'login':return show('请登录 '+name,'','login',hint,'login','登录','check','我已登录');
        case 'authorizing':return show('请在官方页面完成授权','登录后将自动检测连接。','login',hint,'cancel','取消登录');
        case 'installFailed':return show('安装未完成','请检查网络和磁盘空间。','alert',hint,'install','重新下载','check','重新检测');
        case 'loginFailed':return show('登录未完成','可以重试或使用已登录的官方 CLI。','alert',hint,'login','重新登录','check','重新检测');
        case 'ready':return show('已连接 '+name, p.textOnly?'':'仅可使用工作台授权的工具。','done','');
        case 'cancelling':return show('正在取消','','clock','','','请稍候');
        case 'checking':return show('正在检测 '+name,'','clock','','','检测中…');
        case 'later':return show('秘书尚未连接','','clock','','check','继续设置');
        case 'cancelUnknown':return show('请关闭授权页后重新检测','未能确认授权是否取消。','alert','','check','重新检测');
        case 'unsupported':return show('当前系统需要手动安装','请参考连接设置中的官方安装说明。','alert','','check','重新检测');
        default:return show(label(p),'请检查本机 CLI 版本和连接。','alert',hint,'check','重新检测');
      }
    }
    const billing=enable?(team.multiple()?'发送后将启用整个工作台的对话和自动任务。':'发出第一条消息后将启用秘书。')+'可在「秘书配置」中停用。':'确认后发送给当前模型。';
    const loginHint='登录时会打开官方页面。';
    const retry='请检查网络或稍后重试。';
    switch(phase){
      case 'missing':
        return show('需要安装 Codex CLI','','download',loginHint,'install','安装并登录');
      case 'installing':{
        const n=state.progress;
        return show(n<100?'正在下载 Codex CLI · '+n+'%':'正在校验并安装 Codex CLI',
          '安装完成后将继续检查登录状态。','clock',loginHint,'cancel','取消安装');
      }
      case 'installFailed':
        return show('安装未完成','检查网络、磁盘空间及项目目录写入权限。','alert',
          '也可以手动安装 Codex CLI，再点「我已安装」。','install','重新下载','check','我已安装');
      case 'unsupported':
        return show('当前系统需要手动安装','请安装 Codex CLI，再重新检测。','alert',
          '一键安装支持 Windows x64、Apple 芯片和 Intel Mac。','check','重新检测');
      case 'login':
        return show('已找到 Codex，请登录','使用已有 ChatGPT 账号即可。','login',loginHint,
          'login','登录 ChatGPT ↗','check','我已登录');
      case 'authorizing':
        return show(state.opened?'请在浏览器中完成登录':'未能打开浏览器','授权完成后会自动检测登录状态。',
          'login','账号和验证码只在官方页面填写。','reopen','重新打开登录页','cancel','取消登录');
      case 'loginFailed':case 'timeout':
        return show(phase==='timeout'?'登录超时':'登录未完成','无需重新安装 Codex。','alert',
          '也可以在本机终端登录后重新检测。','login','重新登录','check','重新检测');
      case 'cancelling':
        return show('正在取消','当前操作结束后可以重新设置。','clock','','','请稍候');
      case 'cancelUnknown':
        return show('未能确认登录是否已取消','请关闭刚才的登录页，重新检测本机账号。','alert',
          '没有发送消息。','check','重新检测');
      case 'chatgpt':
        return show('已连接 ChatGPT','将使用当前账号的 Codex 额度，无需重复登录。','done',billing);
      case 'apiKey':
        return show('已识别现有 API Key','使用本机 Codex 配置，按 API 用量计费。','done',billing);
      case 'provider':
        return show('使用已配置的模型服务','沿用本机配置，费用和可用性由模型服务决定。','done',billing);
      case 'later':
        return show('秘书尚未连接','可以先浏览事件源和工具。','clock','没有发送消息。','check','继续设置');
      case 'checking':
        return show('正在检测 Codex','检查本机程序和登录状态。','clock','','','检测中…');
      case 'offline':
        return show('暂时无法连接工作台','确认本机工作台仍在运行。','alert',retry,'check','重新检测');
      default:
        return show('未能检测 Codex','请检查 Codex CLI 版本和本机配置。','alert',
          '如已手动更新，请重新检测。','check','重新检测');
    }
  }
  function sync(){
    const active=connections.current(),all=connections.entries();
    const first=secretaryHistoryLoaded&&!secretaryMessages.size;
    const enable=!config.secretary?.enabled&&!conversation.textOnly;
    const confirmation=!conversation.textOnly&&(enable||!secretaryThreadId||reviewConnection);
    const key=JSON.stringify([config.secretary?.modelProvider,config.secretary?.cwd]);
    if(secretaryHistoryLoaded&&all.length&&(!started||lastContext!==key)&&!busy()&&!detecting()){
      lastContext=key;refresh();
    }
    const available=all.filter(ready);
    const waiting=scanning||connections.busy()||!started||all.length>0&&all.every(p=>probing.has(p.id));
    const needChoice=first&&!waiting&&!skipped&&!pendingOwner&&!ownerText.value&&
      (!active||conversation.automatic&&!available.length);
    const simple=first&&!skipped&&$('#primary-waiting').hidden&&
      config.sources.every(s=>sourceSummaries[s.kind])&&config.subscriptions.every(s=>s.match.type==='owner.message');
    $('#view-secretary-chat').classList.toggle('first-screen',simple);
    form.classList.toggle('first-form',first);
    form.hidden=needChoice;
    $('#assistant-start').hidden=!needChoice;
    const selected=modal||active;
    state=access(selected);
    const phase=skipped&&!modal?'later':state.phase;
    const limited=access(active).quota==='limited';
    const canChat=ready(active)&&!waiting;
    const paid=confirmation&&['apiKey','provider'].includes(phase);
    const intervene=!canChat&&!limited;
    mode=confirmation&&canChat?access(active).phase:null;
    const inline=!modal&&active&&!needChoice&&!waiting&&(intervene||paid);
    const showStatus=!!modal||!!inline;
    account.hidden=!showStatus;
    foot.hidden=!showStatus&&!needChoice||!!selected?.modelApi;
    $('#first-help').hidden=!showStatus;
    buttons.hidden=!modal&&(!inline||!intervene||probing.has(selected?.id));
    progress.hidden=!showStatus||phase!=='installing';
    if(!progress.hidden){
      progress.value=state.progress||0;progress.setAttribute('aria-label',selected.name+' 下载进度');
    }
    later.hidden=!!modal||!!selected?.modelApi||skipped||!intervene||working.has(phase)&&!needChoice;
    if(selected)render(phase,enable,selected);
    if(modal){
      $('#assistant-title').textContent=modal.name;
      const stage=phase==='installing'||phase==='missing'||phase==='installFailed'?0:
        ['authorizing','login','loginFailed','timeout'].includes(phase)?1:2;
      [...$('.assistant-steps').children].forEach((li,i)=>{li.dataset.step=i<stage?'done':i===stage?'now':''});
      $('#assistant-close').disabled=phase==='cancelling';
    }
    $('#first-label').hidden=true;
    $('#quota-note').hidden=!limited;
    $('#model-adjust').hidden=!limited||!active?.modelApi;
    if(limited)$('#quota-reason').textContent=active.modelApi?'今日已达 '+conversation.modelUsage.limit+' 次请求上限，本机次日零点恢复。':active.name+' 额度受限。可切换助手或稍后重新检测。';
    $('#owner-hint').hidden=active?.modelApi?intervene:
      (first&&(!confirmation||active?.nativeThreads))||intervene||limited||conversation.textOnly;
    $('.send-options').hidden=intervene;
    $('#chat-capabilities').hidden=waiting||!!inline&&intervene||(!first&&(!conversation.textOnly||!!active?.modelApi));
    $('#chat-capabilities').textContent=first?'能做什么？':'发给 '+conversation.name;
    $('#scope-copy').textContent=(conversation.textOnly?'可以整理文字、总结纪要和起草回复。仅支持文字对话。':
      '可以整理文字、调用已授权工具，按你的需求试配自动任务。')+'不会自动转发其他助手的对话。';
    $('#start-setup').hidden=!first||!skipped;
    const preview=workflowExamples.intro(first&&(needChoice||skipped||inline&&intervene||limited),needChoice);
    $('#start-title').textContent=preview.choosing?'选择助手，继续配置':skipped?'先看看工作台':'欢迎使用赛博秘书';
    $('#start-caption').hidden=preview.choosing;
    $('#start-caption').textContent=skipped?'连接后再开始对话。':waiting?'正在检测助手…':
      needChoice?(preview.visible?'或直接连接助手':'选择一种方式开始'):
      active?'当前使用 '+active.shortName:'请从右上角选择助手';
    ownerText.placeholder=first?'告诉秘书你想做什么…':'给 '+conversation.name+' 发消息…';
    ownerText.title=active?.modelApi?connections.title(active):'';
    ownerText.setAttribute('aria-label','给 '+(ownerText.title||conversation.name)+' 的消息');
    connections.paint();
    return !canChat||!!modal;
  }
  for(const control of [primary,alternate])control.onclick=()=>{
    if(control.disabled||!control.dataset.action)return;
    showError('#owner-error',null);
    if(modal&&control.dataset.action==='cancel')dismiss();
    else if(modal)advance(control.dataset.action);
    else if(skipped||control.dataset.action==='check')refresh();
    else begin(connections.current());
  };
  later.onclick=()=>{skipped=true;updateComposer()};
  const simpleAction=p=>p.managed&&['missing','login'].includes(access(p).phase);
  return {sync,update,verify,simpleAction,mode:()=>mode,resume:()=>{skipped=false},begin,refresh,busy,detecting,ready,label,labelAction,limited:()=>access(connections.current()).quota==='limited',
    retry:()=>{started=false}};
})();
