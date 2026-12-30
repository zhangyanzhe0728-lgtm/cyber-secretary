/* 维护入口只调用本机服务。迁入凭据和已验证的更新位置由服务保管。 */
(()=>{
  const panel=$('#version-panel'), page=$('#view-version'), banner=$('#migration-paused')
  const launch=$('meta[name="workspace-instance"]')?.content
  const downloads='https://github.com/zhangyanzhe0728-lgtm/cyber-secretary/releases/latest'
  const link='<a href="'+downloads+'" target="_blank" rel="noopener noreferrer">GitHub 发行页 ↗</a>'
  const icons={
    update:'M3 11a9 9 0 0 1 15-6l3 3m0-6v6h-6M21 13a9 9 0 0 1-15 6l-3-3m0 6v-6h6',
    folder:'M3 19V5a1 1 0 0 1 1-1h6l3 3h7a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1Zm0-9h18',
    check:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-13 0 3 3 5-6',
    shield:'M12 2 4 5v6c0 5 3 8 8 11 5-3 8-6 8-11V5L12 2Zm-4 9 3 3 5-5'
  }
  const btn=(id,text,primary=false)=>'<button type="button" class="'+(primary?'primary':'quiet')+'" data-maintain="'+id+'">'+text+'</button>'
  const row=(title,text,button='')=>'<div class="version-row"><div><strong>'+esc(title)+'</strong><p>'+esc(text)+'</p></div>'+button+'</div>'
  const stat=s=>s.subscriptions+' 条订阅 · '+s.mail+' 封站内信 · '+s.todo+' 封未结信件（不含通知）'
  const history=s=>row(stat(s),'有消息的助手会话 '+s.sessions+' 个，共 '+s.jobs+' 条记录。受托事项 '+s.tasks+' 项。')
  const delivery={internal:'内部处理',origin:'回复原会话',ask:'发送前确认',self:'发送给本人',group:'发送到指定群'}
  const rule=s=>row(s.name,[s.target||delivery[s.delivery]||s.delivery,s.scope,s.tools.length?'授权工具 '+s.tools.join('、'):'',
    s.autoTools.length?'可自动调用 '+s.autoTools.join('、'):'',s.grants.length?'允许原群回复 '+s.grants.join('、'):''].filter(Boolean).join(' · '))
  let state, ticket='', busy=false, serial=0
  let connector=null,preparing=false
  let downloading=false,interrupted=false
  let draftTimer, draftRead=0
  function watchDrafts(immediate=false){
    clearTimeout(draftTimer)
    const read=++draftRead
    const check=panel.querySelector('[data-maintain=check]')
    if(!check||page.hidden||document.hidden||!state?.desktop||state.paused)return
    const id=serial, remaining=(state.phoneDraft?.expiresAt||0)-Date.now()
    const current=()=>read===draftRead&&id===serial&&check.isConnected&&!page.hidden&&!document.hidden&&!busy&&!preparing
    // 只查当前页面有权知道的阻塞状态。到期时间用于安排复查，不能代替服务端判断。
    draftTimer=setTimeout(async()=>{
      if(!current())return
      try{
        const {phoneDraft}=await api('phone',{action:'maintenanceDrafts'})
        if(!current())return
        if((phoneDraft===null||phoneDraft?.blocked===true)&&
          (!!phoneDraft!==!!state.phoneDraft||phoneDraft?.expiresAt!==state.phoneDraft?.expiresAt)){
          state.phoneDraft=phoneDraft
          return show()
        }
      }catch{} // 临时断线保留原状态，下一轮或手动刷新时继续核对。
      if(current())watchDrafts()
    },immediate?0:remaining>0?Math.min(5000,remaining+100):5000)
  }
  function render(icon,title,subtitle,rows='',actions='',warning='',extra=''){
    clearTimeout(draftTimer)
    panel.innerHTML='<div class="version-card"><div class="version-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="'+icons[icon]+'"/></svg></div>'+
      '<h2>'+esc(title)+'</h2><p>'+esc(subtitle)+'</p>'+
      (rows?'<div class="version-rows">'+rows+'</div>':'')+
      (warning?'<p class="version-warn">'+esc(warning)+'</p>':'')+
      (actions?'<div class="version-ops">'+actions+'</div>':'')+'</div>'+extra
  }
  function progress(text){
    clearTimeout(draftTimer)
    panel.innerHTML='<div class="version-card"><p class="version-busy" role="status">'+esc(text)+'</p><progress aria-label="'+esc(text)+'"></progress></div>'
  }
  function sync(data){
    state=data
    document.body.classList.toggle('paused',!!data.paused)
    banner.hidden=!data.paused||!page.hidden
    $('#use-previous').hidden=!data.desktop||!data.empty
  }
  function show(notice=''){
    ticket=''
    const s=state
    const footer='<div class="version-links">'+link+btn('askQuit','退出工作台')+'</div>'
    if(!s.desktop){
      render('update','赛博秘书 v'+s.version,'当前使用源码版。更新前请停机并备份整个 data 目录。',row('使用安装版','首次打开安装版时，可选择旧版文件夹迁入数据。',link))
      return
    }
    const results={
      updated:'更新完成',rolledBack:'已回到上一版',resumed:'已恢复原有设置',undone:'已返回迁入前的工作台',
      recovered:'启动检查未通过，已回到原工作台',unchanged:'数据核对未通过，本次未切换'
    }
    const failed=['recovered','unchanged'].includes(s.result)
    const reasons={
      program:'无法打开目标程序或工作目录。请检查文件是否完整以及目录权限。',
      start:'目标版本未能完成启动和数据核对。请检查安装包与数据兼容性。',
      records:'原记录有变化、仍在使用或未通过完整性检查。请核对原工作台和待处理事项。',
      disk:'复制备份失败。请检查可用空间和工作台所在目录的权限。'
    }
    const heading=results[s.result]||'赛博秘书 v'+s.version
    if(s.paused){
      const required=s.connections||[]
      const pending=required.find(item=>!item.verified)
      render('shield',failed?heading:'旧版数据已迁入',failed?reasons[s.reason]:'原文件夹保持不变。现在可以先查看站内信。',
        history(s.summary)+row('自动任务已暂停','原自动任务助手 · '+s.provider)+
          required.map(c=>row(c.name+' · '+(c.verified?'已核对':c.installed?'待核对':'需要安装'),c.accounts.join('、'))).join(''),
        btn('cancelImport','撤销迁入')+btn('mail','查看站内信')+
          (pending?btn('checkAccount','核对'+esc(pending.name),true):btn('review','核对并恢复',true)),
        failed?'工作台仍暂停。如旧版有新数据，请撤销后重新迁入。':'请保持旧版关闭，避免两份工作台重复处理。',footer)
      return
    }
    const note=s.downloaded?'当前版本 v'+s.version+' 仍在运行。处理完后可继续更新。':
      results[s.result]?'当前版本 v'+s.version+' · '+(failed?'原数据仍在使用。':'数据已核对。'):'只在你点击时检查更新。'
    const draft=s.phoneDraft
    const rows=(draft?(draft.expiresAt?
      row('手机草稿待处理','请在 '+window.phoneDeadline(draft.expiresAt)+' 前领取或放弃。',btn('drafts','查看草稿',true)+btn('back','刷新')):
      row('还有手机草稿待处理','请回到原秘书和原页面处理，完成后将自动复查。',btn('back','刷新',true))):'')+
      (s.downloaded?row('已下载 v'+s.downloaded,'继续时会重新核对版本和安装内容。',btn('check','继续更新',true)):
      row('当前版本 v'+s.version,'更新前自动备份程序和数据。',btn('check','检查更新',true)))+
      (s.empty?row('沿用旧版数据','从这台电脑的旧版文件夹迁入。',btn('choose','选择文件夹')):'')+
      (s.previous?row('上一版 v'+s.previous,'回退程序时保留最新记录。',btn('previous','回到上一版')):'')+
      row('本机数据',s.backup?'切换前的程序和数据已保留在本机。':'数据与程序分开保存。请勿删除工作台目录。',btn('location','查看位置'))
    render(failed?'shield':s.downloaded?'update':results[s.result]?'check':'update',s.downloaded?'已暂缓重启':heading,
           note,rows,results[s.result]||notice?btn('home','回到会话'):'',
           notice||(failed?reasons[s.reason]||'请核对本机工作台后再试。':''),footer)
    if(draft){
      for(const button of panel.querySelectorAll('[data-maintain=check],[data-maintain=previous],[data-maintain=choose],[data-maintain=askQuit]')){
        button.disabled=true
        button.title='请先处理手机草稿。'
      }
    }
    watchDrafts()
  }
  function failure(error,action){
    const message=error?.message||'本机服务未响应。'
    render('shield','暂时无法继续',message,'',btn('back','返回')+(action==='review'||action==='resume'?btn('connect','核对连接',true):
      action==='choose'||action==='import'?btn('choose','重新选择',true):btn('home','查看会话',true)))
    panel.querySelector('p').setAttribute('role','alert')
  }
  async function load(start){
    if(busy||preparing)return
    const id=++serial
    try{
      const data=await api('version')
      if(id!==serial)return
      if(data.instance!==launch)throw Error('工作台已重启，请刷新页面。')
      sync(data)
      if(!page.hidden)show()
      if(start&&data.paused&&!location.hash)navigate('version')
    }catch(e){if(!page.hidden&&id===serial)failure(e)}
  }
  function readyToLeave(){
    if(dirty.size||$('dialog[open] form'))throw Error('还有配置未保存，请先保存或放弃修改。')
    if(hasMailDraft())throw Error('站内信还有未提交的回复或截图，请先处理。')
    if(window.manualRequests?.hasPending())throw Error('还有手动请求或草稿待核对，请回到原请求处理。')
    if(connections.hasDraft()||workflowExamples.hasDraft()||team.hasDrafts())throw Error('会话中还有草稿，请检查各秘书、助手的输入框和暂存的示例。')
  }
  function protect(on){
    for(const node of document.querySelectorAll('#sidebar,.topline,main>section:not(#view-version)'))node.inert=on
  }
  async function reconnect(){
    progress('正在核对并重启，请保持此页面打开…')
    const deadline=Date.now()+180000
    while(Date.now()<deadline){
      await new Promise(resolve=>setTimeout(resolve,700))
      let next
      try{next=await api('version')}catch{continue}
      if(!next.desktop||!next.instance||next.instance===launch||next.directory!==state.directory)continue
      readyToLeave()
      historyReplace()
      location.reload()
      return
    }
    throw Error('重启时间较长。请稍后刷新或重新打开工作台，核对当前版本与数据。')
  }
  function historyReplace(){
    window.history.replaceState(null,'',location.pathname+location.search+'#version')
  }
  function checkAccount(error=''){
    const c=connector
    render('shield','核对'+c.name+'账号','只核对已启用配置所用的原账号。此时不会开始接收消息或发送通知。',
      row('原账号',c.accounts.join('、'))+'<label class="version-consent"><input type="checkbox" id="access-ok">'+esc(c.consent)+'</label>',
      btn('back','返回')+(c.installed?btn('loginAccount','重新授权'):'')+
      btn('authorizeAccount',c.installed?'核对原账号':'安装并核对',true),error)
    const ok=$('#access-ok')
    const sync=()=>panel.querySelectorAll('[data-maintain$="Account"]').forEach(b=>b.disabled=!ok.checked)
    ok.onchange=sync
    sync()
  }
  async function prepare(login){
    if(preparing||!connector||!$('#access-ok')?.checked)return
    const item=connector, id=++serial
    preparing=true
    try{
      const request=(action,fields={})=>api('version',{action,connector:item.id,...fields})
      let result=await request('prepareConnection',{login,consent:true})
      while(id===serial){
        if(result.stage==='ready'){preparing=false;await load();return}
        if(result.stage==='error'||result.stage==='initial'){
          item.installed=(await api('version')).connections.find(c=>c.id===item.id)?.installed
          if(id===serial)checkAccount(result.message||'请重新核对原账号。')
          return
        }
        const message={installing:'正在安装官方命令行工具…',authorizing:'请在官方页面完成授权…',checking:'正在核对原账号…'}
        render('shield',message[result.stage]||'正在准备连接…','自动任务保持暂停。','',btn('stopAccount','取消'))
        await new Promise(resolve=>setTimeout(resolve,900))
        if(id===serial)result=await request('connectionStatus')
      }
    }catch(e){if(id===serial)checkAccount(e.message)}
    finally{if(id===serial)preparing=false}
  }
  async function run(action){
    if(busy)return
    if(action==='checkAccount'){
      connector=state.connections.find(c=>!c.verified)
      if(connector)checkAccount()
      return
    }
    if(action==='loginAccount'||action==='authorizeAccount')return prepare(action==='loginAccount')
    if(action==='stopAccount'){
      ++serial;preparing=false
      try{await api('version',{action:'cancelConnection',connector:connector.id});await load()}catch(e){failure(e)}
      return
    }
    if(action==='back')return load()
    if(action==='drafts'){
      window.openPhoneSettings()
      $('#phone-panel').addEventListener('close',()=>{if(!page.hidden)load()},{once:true})
      return
    }
    if(action==='home')return navigate('secretary-chat')
    if(action==='mail')return navigate('inbox')
    if(action==='connect'){navigate('secretary-chat');$('#first-flag').focus();connections.openMenu(true);return}
    if(action==='askQuit'){
      render('shield','退出工作台？','退出后将停止接收新事件。下次双击启动程序即可继续。','',btn('back','取消')+btn('quit','确认退出',true))
      return
    }
    if(action==='location'){
      render('folder','本机工作台目录','请先退出工作台，再将整个目录备份到安全位置。',
        row('程序、数据和备份',state.directory)+row('当前数据目录',state.workspace),
        btn('back','返回')+btn('askQuit','退出工作台',true),'请勿把这个目录上传到公开仓库或发给其他人。')
      return
    }
    const steps={check:state.downloaded?'正在复核版本、安装内容和待处理事项…':'正在检查更新…',choose:'请在系统窗口中选择包含 main.py 和 data 的旧版文件夹…',
      previous:'正在核对上一版…',review:'正在核对原助手和队列…',install:state.downloaded?'正在复核安装内容…':'正在下载并校验更新包…',
      rollback:'正在核对原程序…',import:'正在复核旧版数据…',resume:'正在核对原有设置…',quit:'正在退出…',
      cancelImport:'正在核对迁入记录…',undo:'正在返回迁入前的工作台…'}
    const confirm=['import','install','rollback','resume','undo'].includes(action)
    busy=true
    serial++
    let switching=false
    try{
      if(confirm||action==='quit')readyToLeave()
      if((confirm&&action!=='install')||action==='quit')protect(true)
      downloading=action==='install'
      interrupted=false
      progress(steps[action])
      let result=await api('version',confirm?{action,ticket}:{action})
      if(action==='install'){
        // 下载期间允许继续工作，重启前同时复核页面草稿与服务队列。
        downloading=false
        readyToLeave()
        if(interrupted||page.hidden||document.hidden)throw Error('你已离开更新页。下载已完成，暂不重启。')
        protect(true)
        progress('正在复核安装内容和待处理事项…')
        result=await api('version',{action:'activate',ticket:result.ticket})
      }
      if(result.switching){
        switching=true
        if(action==='quit'){
          render('check','正在退出工作台','可以关闭此页。下次请使用启动程序打开。')
          return
        }
        return await reconnect()
      }
      ticket=result.ticket||''
      const cancel=btn('back','取消')
      if(result.cancelled)return show()
      if(action==='choose'){
        const s=result.summary
        render('folder','沿用旧版数据','复制到新的本机目录，保留原件。',
          row('已确认旧版停止运行',result.folder,btn('choose','重新选择'))+history(s),
          cancel+btn('import','确认迁入',true),'仅迁入你信任的工作台。迁入后先暂停自动任务，核对后再恢复。')
      }else if(action==='cancelImport'){
        render('folder','撤销这次迁入？','返回迁入前的空工作台。原文件夹和刚才迁入的副本都会保留，自动任务不会恢复。','',
          cancel+btn('undo','确认撤销并重启',true))
      }else if(action==='check'){
        state.downloaded=result.downloaded?result.version:null
        if(result.current)return render('check','已是最新版本','赛博秘书 v'+state.version,'',btn('back','返回')+btn('home','回到会话',true))
        render('update',result.downloaded?'继续更新到 v'+result.version+'？':'发现新版本 v'+result.version,
          result.downloaded?'已核对版本和安装内容，重启前会再次核对。':'下载大小约 '+Math.ceil(result.size/1048576)+' MB。',
          row('自动备份','保留当前版本 v'+state.version+' 和工作台数据。')+
          row('工作台将短暂重启','新版启动检查未通过时自动回到当前版本。'),
          btn('back','稍后再说')+btn('install',result.downloaded?'确认更新并重启':'更新并重启',true))
      }else if(action==='review'){
        const s=state.summary
        render('shield','恢复原有设置？','请核对订阅、工具权限和账号，确认旧版已退出。',
          row(state.provider,!s.enabled?'原秘书已停用，将保持停用。':result.identityChecked?'已检测当前登录账号，确认时将再次核对。':
            '已核对连接。该助手未返回账号标识，请在原应用或密钥设置中确认正在使用的账号。')+
          row(s.active+' 条订阅原本已开启','其余 '+(s.subscriptions-s.active)+' 条保持停用。')+
          (result.subscriptions||[]).map(rule).join(''),
          cancel+btn('resume','确认恢复',true),'恢复后将按原有设置接收事件，已授权的工具可能产生外部操作。')
      }else if(action==='previous'){
        render('shield','回到 v'+result.version+'？','先备份当前程序和数据，再用上一版检查最新记录。','',
          cancel+btn('rollback','确认回退并重启',true),'如果上一版无法读取最新数据，工作台将继续使用当前版本。')
      }
    }catch(error){
      protect(false)
      if(page.hidden)toast(error.message,true)
      if(!switching&&(confirm||action==='quit'||action==='check'&&state.downloaded)){
        // 只读复查上次下载和待领草稿。丢失响应、离开页面或被任务阻塞时均不重放安装请求。
        try{
          const data=await api('version')
          if(data.instance===launch&&(data.downloaded||data.phoneDraft||state.downloaded)){
            sync(data)
            return show(error.message)
          }
        }catch{}
      }
      failure(error,action)
    }
    finally{busy=false;downloading=false}
  }
  panel.addEventListener('click',event=>{
    const button=event.target.closest('button[data-maintain]')
    if(button){event.stopPropagation();run(button.dataset.maintain)}
  })
  $('#use-previous').onclick=()=>{navigate('version');run('choose')}
  banner.onclick=()=>navigate('version')
  viewHandlers.set('version',()=>{banner.hidden=true;load()})
  window.addEventListener('DOMContentLoaded',()=>{
    if(location.hash==='#version')navigate('version')
    else if(launch)load(true)
  })
  window.addEventListener('hashchange',()=>{if(location.hash==='#version')navigate('version')})
  document.addEventListener('visibilitychange',()=>{
    if(downloading&&document.hidden)interrupted=true
    watchDrafts(true)
  })
  new MutationObserver(changes=>{
    if(downloading&&changes.some(change=>change.oldValue===null))interrupted=true
    if(page.hidden)clearTimeout(draftTimer)
    banner.hidden=!state?.paused||!page.hidden
  }).observe(page,{attributes:true,attributeOldValue:true,attributeFilter:['hidden']})
})()
