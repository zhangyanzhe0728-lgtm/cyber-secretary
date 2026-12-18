'use strict';
// 页面展示和工具入口的注册点，不参与事件路由。
const viewHandlers=new Map();
const localToolActions=new Map();
const inputRenderers=new Map();
const sourceSummaries={
  'owner-chat':{label:'本人对话',fields:{'接收事件':'本人发来消息','触发方式':'在秘书会话发送','交付方式':'仅会话内回复'}},
  'agent-tools':{label:'Agent 工具',fields:{'接收事件':'回复调用方','触发工具':'report_to_caller','接收方式':'内部投递'}},
  inbox:{label:'站内信',fields:{'接收事件':'收到回执','触发方式':'主人提交','接收方式':'本机投递'}}
};
function localName(id){return registry.tools.find(t=>t.name===id)?.publicName||'ext_local_'+id}
const deliveryTools=new Set(['reply_dingtalk_message','reply_to_origin']);
const isDelivery=tool=>deliveryTools.has(tool);
