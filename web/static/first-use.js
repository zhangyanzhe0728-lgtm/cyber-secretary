'use strict';
// 复用本人消息表单。接入请求只携带操作名与本次尝试标识，不读写消息正文。
const firstUse=(()=>{
  const ready=new Set(['chatgpt','apiKey','provider']);
  const busy=new Set(['checking','installing','authorizing','cancelling']);
  const canSkip=new Set(['missing','login','timeout','installFailed','loginFailed','cancelUnknown','checkFailed','unsupported','offline']);
  const account=$('#first-account'),primary=$('#first-action'),alternate=$('#first-alt');
  const progress=$('#first-progress'),later=$('#first-later');
  const idle={phase:'checking'};
  let state=idle,context='',timer=0,serial=0,skipped=false,pending=false,painted='';

  function reset(key){
    clearTimeout(timer);serial++;
    state=idle;context=key;skipped=false;pending=false;painted='';
  }
  async function request(action){
    const id=++serial;
    clearTimeout(timer);
    const data={action};
    if(!['check','status'].includes(action))data.attempt=state.attempt;
    if(action!=='status'){
      pending=true;painted='';primary.disabled=alternate.disabled=later.disabled=true;
    }
    try{
      const result=await api('secretary/first-use',data);
      if(id!==serial)return;
      state=result;
      if(state.phase==='cancelled')return request('check');
      if(busy.has(state.phase))timer=setTimeout(()=>request('status'),state.phase==='checking'?220:650);
    }catch{
      if(id!==serial)return;
      state={phase:'offline'};
    }
    pending=false;
    updateComposer();
  }
  function button(node,label,action){
    node.hidden=!label;node.disabled=pending||!action;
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
  function render(phase,enable){
    const billing=enable?'发出第一条消息后将启用秘书。可在「秘书配置」中停用。':'确认后发送给当前模型。';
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
    const empty=!secretaryThreadId&&!secretaryMessages.size;
    const enable=!config.secretary?.enabled;
    const visible=secretaryHistoryLoaded&&(enable||empty||reviewConnection);
    const key=visible?JSON.stringify([config.revision,secretaryThreadId,reviewConnection]):'';
    if(key!==context){
      reset(key);
      if(visible)request('check');
    }
    const phase=skipped?'later':state.phase;
    const active=visible&&!ready.has(phase);
    // 输入、历史轮询不会反复改写读屏区域。只按接入状态刷新。
    const signature=JSON.stringify([visible,empty,enable,phase,pending,state.progress,state.opened]);
    if(signature===painted)return active;
    painted=signature;
    const simple=visible&&empty&&enable&&!skipped&&config.sources.every(s=>sourceSummaries[s.kind])
      &&config.subscriptions.every(s=>s.match.type==='owner.message');
    $('#view-secretary-chat').classList.toggle('first-screen',simple);
    $('#owner-form').classList.toggle('first-form',visible);
    $('#first-label').hidden=!(visible&&empty);
    account.hidden=$('#first-foot').hidden=!visible;
    $('#owner-hint').hidden=visible;
    $('#first-actions').hidden=!active;
    $('.send-options').hidden=active;
    progress.hidden=!(visible&&phase==='installing');
    if(!progress.hidden)progress.value=state.progress;
    later.hidden=!canSkip.has(phase);
    later.disabled=pending;
    if(visible)render(phase,enable);
    $('#first-flag').textContent=ready.has(phase)?'已连接 · 待启用':
      phase==='authorizing'?'等待授权':busy.has(phase)?'正在准备':'尚未启用';
    $('#start-title').textContent=skipped?'先看看工作台':active?'欢迎使用赛博秘书':'有什么可以帮你？';
    $('#start-caption').textContent=skipped?'连接后再开始对话。':
      active?'先写下想做的事，连接后再由你发送。':'说说你想做的事，我会和你一起理清需求。';
    ownerText.placeholder=visible&&empty?'告诉秘书你想做什么…':'给秘书发消息…';
    return active;
  }
  for(const control of [primary,alternate])control.onclick=()=>{
    if(pending||!control.dataset.action)return;
    skipped=false;
    showError('#owner-error',null);
    request(control.dataset.action);
  };
  later.onclick=()=>{skipped=true;updateComposer()};
  return {sync, mode:()=>context&&ready.has(state.phase)?state.phase:null,
    retry:()=>{if(context)reset('')}};
})();
