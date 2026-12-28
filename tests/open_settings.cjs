'use strict';
// 和本人一样通过侧栏展开工作台设置。已有配置草稿在切换时仍由原编辑器管理。
module.exports=async page=>{
  if(!await page.isVisible('#sidebar'))await page.click('#menu');
  if(!await page.isVisible('#workspace-settings nav'))await page.click('#workspace-settings summary');
};
