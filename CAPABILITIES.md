# 秘书能帮你做什么

可以直接问问题、整理文字，也可以用一句话描述想交给秘书的日常任务。秘书会问清关键条件，用样本试配，等你确认后再启用。

需要分工时，点「秘书会话」旁的 **＋** 添加秘书。可以让一位整理纪要，另一位跟进项目进展。每位秘书都有自己的对话和任务，在「事件订阅」选择由谁负责。多个秘书同时匹配时，由你分配这一次。详见[分工示例](README.md#一个人用多位秘书)。

## 从简单的事开始

想试连续跟进的工作，可以说“给我看看内置流程”。先按 `workflows` 目录中当前可用的条目举例，体验时用 `mode=workflow` 展示配置卡。只看示例不会启用订阅。

- “我交一份草稿，帮我整理成通知。我直接在原信里改到定稿。”只需本机手动入口，确认时保留稿件原文。
- “群里有人明确请我评审代码时，帮我审到问题清零。”需要已授权的钉钉群、GitLab 项目和明确的合并请求。只读差异，只发站内信。
- “帮我查一下主分支流水线为什么失败，重试通过也告诉我。”核对失败环节，默认不读日志。只跟进同一条流水线。

- “明天下午三点提醒我把报价单发给小林。”秘书核对日期和时区，确认后只给本人发一次站内信。时间没定就先补问，已有相同提醒时复用原计划。工作台关闭时可以选下次启动补发或跳过。
- “每周五下午四点半提醒我写周报，只发站内信。”
- “帮我把这次会议纪要整理成待办。”可以再说“改按负责人分组”。满意后说“以后也这样整理”，按[会议待办](guides/knowledge/minutes.md)核对是否已有入口。确认保存后只交新纪要，在同一封站内信里补充和核对。
- “钉钉项目群有人 @我 时，把需要我处理的事发到站内信，不要在群里回复。”可在本会话引导授权，选择组织、群和发言人，用虚构消息检查 @我 和关键词，再由本人确认启用。支持提醒、提炼待办或起草回复，结果只发本人站内信。
- “GitLab 流水线失败时，发给我项目名和链接。成功时不用提醒。”需要接入对应项目。

已有任务也可以直接说“把周报提醒改到五点”或“暂停周报提醒”。示例只表示支持这种配置，当前可用范围以本机接入、授权和订阅状态为准。

## 需要时再接入

- [模型 API](README.md#只用模型-api) 可直接接入 [DeepSeek](https://api-docs.deepseek.com/zh-cn/)、[阿里云百炼](https://help.aliyun.com/zh/model-studio/base-url)或兼容的 Chat Completions 接口。本人在右上角连接，验证工具调用后即可配置、执行和委派。密钥只填在专用连接窗口。
- [Codex CLI](https://learn.chatgpt.com/docs/codex/cli) 用于对话和自动任务。周报提醒和会议待办无需额外接入。
- [CodeBuddy Code](https://www.workbuddy.cn/docs/cli/installation) 可单独用于对话、配置、工作台工具、自动任务和委派。右上角切换对话助手，在「秘书配置」选择自动任务助手。两边的聊天内容不会自动互传。
- [钉钉 CLI](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/releases/tag/v1.0.71) 用于接收消息。取得企业授权后在会话里按需安装并登录。手动接入见[扩展手册](EXTENDING.md#gitlab-与钉钉)。
- [GitLab 访问令牌](https://docs.gitlab.com/user/profile/personal_access_tokens/) 用于内置 GitLab 事件源。按项目授予必要的读取权限，无需另装 CLI。
- [Context7 MCP](https://context7.com/docs/installation) 可查公开开发文档。服务地址为 `https://mcp.context7.com/mcp`。例如“建一个文档查询入口，我提交库名和问题时，帮我找一个最小用法示例”。

密钥只在本机受信任的终端或应用里设置。查询公共服务时请勿提交私有代码或内部文档。

### Context7 接入示例

例如 [Context7](https://context7.com/docs/installation) 可查询公开开发文档。启动工作台前，在项目目录的同一个终端设置地址。本次设置只对该终端和它启动的进程生效。

| 终端 | 设置地址 | 随后启动 |
| --- | --- | --- |
| Windows PowerShell | `$env:DOCS_MCP_URL='https://mcp.context7.com/mcp'` | `.\start.cmd` |
| Mac 终端 | `export DOCS_MCP_URL='https://mcp.context7.com/mcp'` | `bash ./start.command` |

在「工具与授权 → 添加工具 → 外部 MCP」填写服务标识 `Docs`、服务地址环境变量 `DOCS_MCP_URL`。点击「验证连接并发现工具」，按需选 `resolve-library-id` 和 `query-docs`。如使用密钥，另设令牌环境变量。请勿向公共服务提交内部代码、私人文档或凭据。
