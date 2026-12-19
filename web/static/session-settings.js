'use strict';
let codexModels=[],codexSettingChoices=null,sessionDefaults=null,sessionCatalogPromise=null,runtimeRules={},localRules={};
const sessionEditors=[];
const builtinToolChoices=[{id:'get_event_definition',displayName:'事件定义查询'},{id:'reply_dingtalk_message',displayName:'钉钉回复消息'},{id:'download_dingtalk_image',displayName:'钉钉图片下载'}];
const automaticToolChoices=[{id:'get_agent_result',displayName:'Agent 结果查询'},{id:'send_agent_message',displayName:'Agent 对话'},{id:'complete_agent_task',displayName:'确认事项完成'}];
const outputFieldTypes={string:'文本',number:'数字',integer:'整数',boolean:'是 / 否','array:string':'文本列表','array:number':'数字列表','array:integer':'整数列表','array:boolean':'是 / 否列表'};
async function loadSessionCatalog(){
  if(!sessionCatalogPromise)sessionCatalogPromise=api('session-settings').then(result=>{
    // 新建会话使用统一默认值；已保存的配置仍由 fill 原样载入。
    sessionDefaults=result.defaults;runtimeRules=result.rules;localRules=result.localRules||{};
    codexSettingChoices=result.fields;
  }).catch(error=>{sessionCatalogPromise=null;throw error;});
  await sessionCatalogPromise;
}
async function loadCodexOptions(){
  if(!config.secretary?.enabled)return;
  const native=connections.entries().find(p=>p.nativeThreads);
  if(connections.entries().length&&(!native||!firstUse.ready(native)))return;
  const result=await api('secretary/options');codexModels=result.models;
  $('#codex-models').innerHTML=[...new Set(codexModels.map(item=>item.model))].map(model=>'<option value="'+esc(model)+'"></option>').join('');
  for(const editor of sessionEditors){editor.renderCodexEfforts();editor.renderCodexTiers();}
}
function buildOutputSchema(fields){
  if(!fields.length)throw new Error('请至少添加一个输出字段');
  const entries=[],names=new Set();
  for(const field of fields){
    const name=field.name.trim();
    if(!name)throw new Error('输出字段名称不能为空');
    if(names.has(name))throw new Error('输出字段名称不能重复：'+name);
    if(!Object.hasOwn(outputFieldTypes,field.type))throw new Error('不支持的字段类型');
    names.add(name);
    const [type,itemType]=field.type.split(':');
    const schema={type:field.required?type:[type,'null']};
    if(itemType)schema.items={type:itemType};
    if(field.description.trim())schema.description=field.description.trim();
    entries.push([name,schema]);
  }
  // Codex 的严格结构化输出要求字段全部列入 required，可空字段以 null 表达。
  return {type:'object',properties:Object.fromEntries(entries),required:[...names],additionalProperties:false};
}
function outputSchemaFields(schema){
  if(!schema||schema.type!=='object'||!schema.properties||Array.isArray(schema.properties))return null;
  const fields=[];
  for(const [name,value] of Object.entries(schema.properties)){
    if(!value||typeof value!=='object')return null;
    const types=Array.isArray(value.type)?value.type:[value.type];
    const type=types.find(item=>item!=='null');
    const fieldType=type==='array'?'array:'+value.items?.type:type;
    if(!Object.hasOwn(outputFieldTypes,fieldType))return null;
    fields.push({name,type:fieldType,required:!types.includes('null'),description:value.description||''});
  }
  const canonical=value=>JSON.stringify(value&&typeof value==='object'?(Array.isArray(value)?value.map(item=>JSON.parse(canonical(item))):Object.fromEntries(Object.keys(value).sort().map(key=>[key,JSON.parse(canonical(value[key]))]))):value);
  try{return canonical(buildOutputSchema(fields))===canonical(schema)?fields:null;}catch{return null;}
}
function parseConfigValue(field,value){
  if(field.values&&!Object.hasOwn(field.values,value))throw new Error('请选择有效的配置值');
  if(field.type==='integer'){
    const number=Number(value);
    if(!value.trim()||!Number.isSafeInteger(number)||number<(field.min??0))throw new Error(field.name+' 必须是大于等于 '+(field.min??0)+' 的有效整数');
    return number;
  }
  return value;
}
class SessionSettingsForm {
  constructor(root,kind){
    this.kind=kind;
    this.root=root;this.form=root.closest('form');this.originalOutputSchema=null;
    this.instructionPreviewSequence=0;
    root.append($('#session-settings-template').content.cloneNode(true));
    this.$('[data-role="context"]').append($('#'+kind+'-context-template').content.cloneNode(true));
    if(kind==='secretary'){
      this.$('[data-role="instruction-label"]').textContent='秘书指令';
      this.$('[data-role="event-convention"]').append($('#secretary-event-template').content.cloneNode(true));
    }
    this.form.elements.model.addEventListener('input',()=>{this.renderCodexEfforts('');this.renderCodexTiers('');});
    // 增减配置项的按钮不产生原生 input 事件，也需要保留这些草稿。
    root.addEventListener('click',event=>{
      if(event.target.closest('.advanced-item button'))root.dispatchEvent(new Event('input',{bubbles:true}));
    },true);
    this.$('[data-role="add-codex-setting"]').onclick=()=>this.addCodexSetting();
    this.$('[data-role="add-output-field"]').onclick=()=>this.addOutputField();
    this.$('[data-role="instruction-preview"]').ontoggle=()=>{
      if(this.$('[data-role="instruction-preview"]').open)this.refreshInstructionPreview();
    };
    this.$('[data-role="refresh-instructions"]').onclick=()=>this.refreshInstructionPreview();
    this.root.addEventListener('input',event=>{
      if(['developerInstructions','eventInstructions','baseInstructions'].includes(event.target.name)){
        this.instructionPreviewSequence++;
        this.$('[data-role="instruction-preview-state"]').textContent='指令已修改，请刷新预览';
        this.$('[data-role="instruction-preview-content"]').hidden=true;
      }
    });
    this.$('[data-role="output-format"]').onchange=()=>{
      if(this.$('[data-role="output-format"]').value==='fields'&&!this.$('[data-role="output-fields"]').children.length)this.addOutputField();
      this.showOutputFormat();
    };
    sessionEditors.push(this);
  }
  $(selector){return this.root.querySelector(selector);}
  async refreshInstructionPreview(){
    const sequence=++this.instructionPreviewSequence;
    const state=this.$('[data-role="instruction-preview-state"]'),content=this.$('[data-role="instruction-preview-content"]');
    state.textContent='正在加载指令…';content.hidden=true;
    try{
      const fields=Object.fromEntries(['developerInstructions','baseInstructions','eventInstructions'].map(name=>[name,this.form.elements[name]?.value||'']));
      const result=await api('session-instructions/preview',{kind:this.kind,fields,provider:this.provider});
      if(sequence!==this.instructionPreviewSequence)return;
      this.$('[data-role="preview-base"]').textContent=result.baseInstructions||'使用助手默认基础指令';
      this.$('[data-role="preview-developer"]').textContent=result.developerInstructions||'未配置';
      this.$('[data-role="preview-identity"]').textContent=result.identityInstructions||'会话创建后确定';
      state.textContent='当前表单预览';content.hidden=false;
    }catch(error){if(sequence===this.instructionPreviewSequence)state.textContent='预览失败：'+error.message;}
  }
  setProvider(choice){
    const native=choice?.nativeThreads!==false;
    const provider=choice?.id;
    const rules=this.$('[data-role="runtime-rules"]');
    if(this.provider===provider&&rules.childElementCount)return;
    this.provider=provider;
    this.native=native;
    const sections=['model','modelProvider','sandbox'].map(name=>this.$('[name="'+name+'"]').closest('.form-grid'));
    sections.push(this.$('[name="approvalsReviewer"]').closest('label'),this.$('[data-role="context"]'),
      ...this.root.querySelectorAll('.advanced-item:not([data-role="base-instructions-panel"])'));
    for(const section of sections){
      section.hidden=!native;
      for(const field of section.querySelectorAll('input,textarea,select'))field.disabled=!native;
    }
    this.$('[data-runtime]').dataset.provider=provider||'';
    rules.replaceChildren(...Object.entries(native?runtimeRules:localRules).map(([k,v])=>runtimeSection(k,v)));
    if(this.$('[data-role="instruction-preview"]').open)this.refreshInstructionPreview();
  }
  fill(settings,choices){
    this.saved=structuredClone(settings);
    this.instructionPreviewSequence++;
    this.$('[data-role="instruction-preview-content"]').hidden=true;
    this.$('[data-role="instruction-preview-state"]').textContent='';
    for(const input of this.root.querySelectorAll('[data-session-field]')){
      const value=settings[input.name];
      if(input.tagName==='SELECT'&&value&&![...input.options].some(option=>option.value===value))input.add(new Option(value,value));
      input.value=value??'';
    }
    this.loadAdvancedSettings(settings);
    this.renderAvailableTools(settings.availableTools,choices);
    this.renderCodexEfforts(settings.effort);this.renderCodexTiers(settings.serviceTier);
    this.$('[data-role="runtime-rules"]').replaceChildren();
    const id=config.automationProvider||conversation.automationProvider;
    this.setProvider(connections.entries().find(p=>p.id===id)||connections.current());
  }
  renderAvailableTools(selected,choices){
    const panel=this.$('[data-role="available-tools"]');panel.replaceChildren();
    const all=[...choices];
    for(const id of selected)if(!all.some(item=>item.id===id))all.push({id,displayName:id+'（已移除）'});
    for(const tool of all){
      const label=document.createElement('label');label.className='check';
      label.innerHTML='<input type="checkbox" value="'+esc(tool.id)+'">'+esc(tool.displayName);
      const globalTool=config.secretary?.mcpServers?.events;
      const disabled=builtinToolChoices.some(item=>item.id===tool.id)
        ?!globalTool?.enabled||!globalTool.tools.some(item=>item.name===tool.id)
        :!tool.enabled;
      if(disabled){const hint=document.createElement('span');hint.className='badge';hint.textContent='全局未启用';label.append(hint);}
      const check=label.querySelector('input');
      check.checked=selected.includes(tool.id);panel.append(label);
    }
    for(const tool of [...automaticToolChoices,...(this.kind==='agent'?[{id:'report_to_caller',displayName:'回报发起方'}]:[])]){
      const item=document.createElement('span');item.className='check';
      item.title=tool.id;
      item.innerHTML=esc(tool.displayName)+' <span class="badge">自动启用</span>';
      panel.append(item);
    }
    if(this.kind==='secretary'){
      for(const name of config.extensions?.local||[]){
        const local=registry.tools.find(t=>t.name===name);
        const item=document.createElement('span');item.className='check';
        item.title=localName(name);
        item.innerHTML=esc(local?.displayName||name)+' <span class="badge ok">本地工具 · '+(local?.subscriptionOnly?'限授权订阅':'已授权')+'</span>';
        panel.append(item);
      }
    }
  }
  read(saved=this.saved){
    const settings={};
    for(const input of this.root.querySelectorAll('[data-session-field]'))
      settings[input.name]=input.disabled?saved[input.name]:input.type==='number'?Number(input.value):input.value;
    settings.availableTools=this.selectedTools();
    // 切换期间暂存尚未填完的原生参数。保存其他助手时原样保留已生效的值。
    const advanced=this.native?this.readAdvancedSettings():{config:saved.config,outputSchema:saved.outputSchema};
    return {...settings,...advanced};
  }
  selectedTools(){return [...this.$('[data-role="available-tools"]').querySelectorAll('input:checked')].map(input=>input.value);}
  syncCodexSettingChoices(){
    const choices=[...this.$('[data-role=\"codex-settings\"]').children].map(row=>row.querySelector('select'));
    const selected=new Set(choices.map(choice=>choice.value).filter(Boolean));
    for(const choice of choices){
      for(const option of choice.options)option.disabled=!!option.value&&option.value!==choice.value&&selected.has(option.value);
    }
    this.$('[data-role=\"add-codex-setting\"]').disabled=choices.some(choice=>!choice.value)||Object.keys(codexSettingChoices).every(key=>selected.has(key));
  }
  addCodexSetting(key='',value=''){
    const row=document.createElement('div');row.className='codex-setting-row';
    row.innerHTML='<select aria-label="配置项"><option value="">选择配置项</option>'+Object.entries(codexSettingChoices).map(([key,item])=>'<option value="'+esc(key)+'">'+esc(item.name)+'</option>').join('')+'</select><div class="setting-value"></div><button type="button" class="quiet" aria-label="删除配置">移除</button>';
    const choice=row.querySelector('select'),editor=row.querySelector('.setting-value');
    if(key&&!Object.hasOwn(codexSettingChoices,key))choice.add(new Option(key+'（不在支持列表）',key));
    choice.value=key;
    function render(currentValue=''){
      const spec=codexSettingChoices[choice.value];
      if(!spec){editor.textContent=choice.value?'此配置项不受支持，请移除或重新选择':'';return;}
      if(spec.values){
        editor.innerHTML='<select aria-label="配置值">'+Object.entries(spec.values).map(([value,name])=>'<option value="'+esc(value)+'">'+esc(name)+'</option>').join('')+'</select>';
        if(Object.hasOwn(spec.values,currentValue))editor.firstElementChild.value=currentValue;
      }else{
        editor.innerHTML=spec.multiline?'<textarea aria-label="配置值" rows="3"></textarea>':'<input aria-label="配置值" type="'+(spec.type==='integer'?'number':'text')+'">';
        const input=editor.firstElementChild;input.value=currentValue;
        if(spec.type==='integer'){input.min=spec.min??0;input.step=1;input.max=Number.MAX_SAFE_INTEGER;input.required=true;}
      }
    }
    render(value);choice.onchange=()=>{render();this.syncCodexSettingChoices();};row.querySelector('button').onclick=()=>{row.remove();this.syncCodexSettingChoices();};
    this.$('[data-role=\"codex-settings\"]').append(row);
    this.syncCodexSettingChoices();
  }
  addOutputField(field={name:'',type:'string',required:true,description:''}){
    const row=document.createElement('div');row.className='output-field-row';
    row.innerHTML='<div class="output-field-main"><input data-field-name aria-label="字段名称" placeholder="字段名称，例如 summary"><select data-field-type aria-label="字段类型">'+Object.entries(outputFieldTypes).map(([type,name])=>'<option value="'+type+'">'+name+'</option>').join('')+'</select><label class="check" title="取消必填时，字段允许返回 null"><input data-field-required type="checkbox">必填</label><button type="button" class="quiet" aria-label="删除字段">移除</button></div><input data-field-description aria-label="字段说明" placeholder="字段说明，例如：用一句话概括消息内容">';
    row.querySelector('[data-field-name]').value=field.name;row.querySelector('[data-field-type]').value=field.type;
    row.querySelector('[data-field-required]').checked=field.required;row.querySelector('[data-field-description]').value=field.description;
    row.querySelector('button').onclick=()=>row.remove();this.$('[data-role=\"output-fields\"]').append(row);
  }
  showOutputFormat(){
    const mode=this.$('[data-role=\"output-format\"]').value;
    this.$('[data-role=\"output-fields-panel\"]').hidden=mode!=='fields';this.$('[data-role=\"output-custom-panel\"]').hidden=mode!=='custom';
  }
  loadAdvancedSettings(settings){
    this.$('[data-role=\"codex-settings\"]').replaceChildren();
    for(const [key,value] of Object.entries(settings.config))this.addCodexSetting(key,value);
    this.syncCodexSettingChoices();
    this.$('[data-role=\"base-instructions-panel\"]').open=!!settings.baseInstructions.trim();
    this.originalOutputSchema=structuredClone(settings.outputSchema);this.$('[data-role=\"output-fields\"]').replaceChildren();
    const fields=outputSchemaFields(this.originalOutputSchema),mode=this.$('[data-role=\"output-format\"]');
    for(const option of [...mode.options])if(option.value==='custom')option.remove();
    if(this.originalOutputSchema===null)mode.value='text';
    else if(fields){fields.forEach(field=>this.addOutputField(field));mode.value='fields';}
    else{
      if(![...mode.options].some(option=>option.value==='custom'))mode.add(new Option('已有自定义结构','custom'));
      mode.value='custom';this.$('[data-role=\"output-custom-schema\"]').textContent=JSON.stringify(this.originalOutputSchema,null,2);
    }
    this.showOutputFormat();
  }
  readAdvancedSettings(){
    const entries=[],keys=new Set();
    for(const row of this.$('[data-role=\"codex-settings\"]').children){
      const choice=row.querySelector('select').value;
      const key=choice;
      if(!key||!Object.hasOwn(codexSettingChoices,key))throw new Error('请从列表选择支持的配置项');
      if(keys.has(key))throw new Error('配置项重复：'+key);
      keys.add(key);
      const value=parseConfigValue(codexSettingChoices[key],row.querySelector('.setting-value').firstElementChild.value);
      entries.push([key,value]);
    }
    const fields=[...this.$('[data-role=\"output-fields\"]').children].map(row=>({name:row.querySelector('[data-field-name]').value,type:row.querySelector('[data-field-type]').value,required:row.querySelector('[data-field-required]').checked,description:row.querySelector('[data-field-description]').value}));
    const mode=this.$('[data-role=\"output-format\"]').value;
    return {config:Object.fromEntries(entries),outputSchema:mode==='text'?null:mode==='custom'?structuredClone(this.originalOutputSchema):buildOutputSchema(fields)};
  }

  selectedCodexModel(){
    const value=this.form.elements.model.value;
    return value?codexModels.find(item=>item.model===value):codexModels.find(item=>item.isDefault);
  }
  renderCodexTiers(selected){
    const input=this.form.elements.serviceTier;
    const value=selected??input.value,tiers=this.selectedCodexModel()?.serviceTiers||[];
    const names={priority:'快速',fast:'快速',ultrafast:'极速',flex:'弹性'};
    input.innerHTML='<option value="">默认</option>'+tiers.map(tier=>'<option value="'+esc(tier.id)+'" title="'+esc(tier.description)+'">'+esc(names[tier.id]||tier.name)+'</option>').join('');
    // 保留已有自定义值，不在刷新页面时修改用户的配置。
    if(value&&!tiers.some(tier=>tier.id===value))input.add(new Option((names[value]||value)+'（已配置）',value));
    input.value=value;
  }
  renderCodexEfforts(selected){
    const form=this.form;
    const model=this.selectedCodexModel();
    const options=model?.supportedReasoningEfforts||[];
    const value=selected??form.elements.effort.value;
    const names={low:'低',medium:'中',high:'高',xhigh:'更高',max:'最高',ultra:'Ultra'};
    form.elements.effort.innerHTML='<option value="">默认</option>'+options.map(item=>'<option value="'+esc(item.reasoningEffort)+'">'+esc(names[item.reasoningEffort]||item.reasoningEffort)+'</option>').join('');
    if(value&&!options.some(item=>item.reasoningEffort===value))form.elements.effort.add(new Option(value,value));
    form.elements.effort.value=value;
  }
}
