'use strict';
// 领域报告只做展示，不从任务状态推断业务结论。
const reportRenderers=new Map();
function renderReport(tool,text){
  const parts=reportRenderers.get(tool)?.(text);
  if(parts)return parts;
  return {body:typeof markdown==='function'?markdown(text):esc(text)};
}
