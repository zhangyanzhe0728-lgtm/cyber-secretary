'use strict';
// 模拟同一工作台的 API 返回，真实响应交给 route.fetch() 保留服务端的标识。
module.exports=(route,fields)=>route.fulfill({
  ...fields,headers:{'X-Workspace-Instance':route.request().headers()['x-workspace-instance']}
});
