# 选择事件源、工具、CLI 与 MCP

把“想让秘书做什么”拆成两件事。先确认事实从哪里来，再确认结果由什么操作产生。以 `guide.py catalog` 和当前工作台为准。即使你这个配置 Agent 有某个插件，常驻秘书也需要自己的接入和授权。

## 已有事件源

| 来源 | 事件和可用字段 | 配置要点 |
| --- | --- | --- |
| 内置本人对话 | `owner.message`，`data.text` | 首页直接发送。内置 `owner-chat-reply` 处理，在当前会话回复。可查询事件定义、核对配置并试配待确认的变更。不要给该事件绑定新订阅。 |
| 手动请求 | `manual.request`，`data.text` | 专用来源，`config` 为空对象。工作台从「秘书会话 → 发起请求」提交。发送方为同一请求保留 requestKey。 |
| 定时计划 | `timer.tick`，`data.schedule/slot/zone` | `time` 用 24 小时制，`zone` 用 IANA 时区。一次触发用 `date` 如 `2030-01-04`，按周重复用 `days` 如 `1,3,5`，两者只填一个。周一为 1。`missed` 取 `skip` 或 `latest`。只补发本次启用后的时段。 |
| GitLab | `gitlab.mr` 或 `gitlab.pipeline`，`data.project/number/url/state/sha/title` | HTTPS 实例根地址、项目全路径、`tokenEnv` 名称和 `feed`。两种 feed 分别为 `merge_requests`、`pipelines`。一个实例只监听一种。约每分钟轮询，首次从当前时刻开始。 |
| 钉钉 | `dingtalk.message.received` 或 `dingtalk.message.reaction` | 在页面选择账号、会话、发送人和是否仅 @我。消息看 `data.sender` 和 `data.content`，表情看 `data.operator`、`data.operation` 和 `data.reactionName`。表情只支持非“仅 @我”的群聊。 |
| 内置站内信 | `inbox.responded` | 只在本人主动提交回执时发布。优先按 `data.originSubscriptionId`、`data.purpose`、`data.action` 限定。仅支持内部处理和已注册本机工具。 |
| 内置 Agent 工具 | `agent.report` | 按 `data.tool` 等限定回报。用 `taskId/jobId/callerJobId` 追溯原事项，只投递给直接发起方。 |

列表字段缩写例如 `data.schedule/slot/zone` 表示 `data.schedule`、`data.slot`、`data.zone` 三个独立字段。对 GitLab 重试和版本判断，先核对上游能否给出所需事实。快速变化可能在两次轮询之间消失。若有严格的零遗漏需求，请评估上游推送、可回查历史和补偿机制。

## 匹配和试配

用 `guide.py catalog` 和「事件类型」核对可匹配字段。会话向导、命令行和工作台保存时共用字段类型与来源校验。消息片段数组 `data.content` 支持关键词和正则，自定义来源的同名字符串字段用精确匹配。明确声明为开放字典的字段允许按子键精确匹配，例如历史配置中的 `data.raw.text`。这类原始字段可能随外部系统变化，优先用已标准化的字段。

手工迁移旧规则时，请先用合成事件试配。若有未知字段，核对契约后修改对应条件。直接删除条件会扩大接收范围。检查委派链上各级模板的真实授权，停用的下级工具、未加载的内置能力和仅允许秘书直接调用的受限工具都会影响试配。

## 选择最小权限

- **只读规则**。秘书默认保留 `get_event_definition`，每轮按事件类型查询，命中订阅规则和权限以实际返回为准。
- **告知或征求反馈**。本机 `local` 放 `send_inbox_message`，订阅 `tools` 使用同名。`kind=notice` 只需知悉，`kind=action` 可回复。需要后续处理时另配回执订阅。以 messageId、状态和原信内容验收。
- **通知本人**。本机 `local` 放 `self_notice`，订阅 `tools` 仅放 `ext_local_self_notice`，`delivery=self`。在订阅中选自己的完整账号。正文排版和长度由订阅限制，无需接收私人单聊。
- **指定群通知**。本机 `local` 放 `group_notice`，调用名 `ext_local_group_notice`，交付选 `group`。在页面核实群来源、账号、群 ID、是否 @所有人和可选取证工具。默认不要 @所有人。不得从消息正文解析并替换授权目标。
- **原会话回复**。`reply_dingtalk_message` 和 `download_dingtalk_image` 属于可选内置工具。分别核对全局开关、会话授权和实际订阅。`ask` 在明确许可后按次处理，`internal` 禁止对外回复。自动原群引用回复使用 `origin`、特定 Agent 工具的群授权、当轮 `replyParts` 和 `reply_to_origin`。回报订阅也要核对交付上限。无原始授权不能借回报扩权。
- **委派**。独立上下文或独立权限才需要 Agent 模板。普通简单任务由秘书直接完成。新工具默认只读、无项目映射。需要反馈时，明确要求子任务完成后调用 `report_to_caller`，配置好接收订阅。`queued` 只表示排队。不要靠轮询猜测业务是否完成。

### 会话配置和本机审批

`inspect_setup` 和 `propose_setup` 是内置本人对话的专用工具，不能在「工具与授权」中转授给其他事件或子任务。模型直接提交的新来源限手动和定时。钉钉群来源由本人通过会话接入卡选择。要新增 GitLab 项目或外部服务时，先在接入页面由本人操作，回到会话继续。保存前由服务重新检查当前会话、最新消息、配置版本、目标与方案内容。

如何引导由「本人发来消息」的处理规则决定。补充场景知识或调整目录选项，先看[本机笔记和接入模板](guides/README.md)。普通订阅无需添加模板。新增接入能力时可参考 [DingTalkAccess](integrations/dingtalk_access.py) 和[来源绑定及样本](integrations/dingtalk_selection.py)，实现身份核验、目录依赖、来源范围与合成样本后，在 [SetupConnections](integrations/setup_connections.py) 注册适配器。

本机站内信仅在 `internal` 订阅、已启用的站内信工具、`tools` 和 `autoTools` 均明确许可时，才会为对应轮次配置自动审批。入队快照必须与当前订阅一致。修改、停用或撤销授权会使旧授权失效。此选项只涵盖本机信件，不能借此自动批准 MCP、命令或外部通知。

普通订阅的 `tools` 用于声明需求及试配，不能隔离所有同会话工具。`scoped=True` 的本地工具和 `subscriptionOnly=true` 的 Agent 模板才有对应的逐事件授权检查。HTTP MCP 启用后会话范围内可见。会话沙箱还受本机 Codex 配置影响，只读文件权限并不禁止已授权工具写入。需要互不信任的权限边界时使用独立账号和工作空间，不要共用一个秘书会话。

### 事项工具

若只需发提醒，仍用 `send_inbox_message`。需要按同一事项连续跟进时，可用[流程模板](guides/README.md#增加一个可试用的流程)声明 `caseBinding`、`delivery=internal` 和两项工具。每项工具的自动执行权限由订阅的 `autoTools` 决定，未授权的调用仍需按次审批。

1. `get_event_definition` 核对当前事件的处理规则。调用 `ext_local_read_case` 时，若命中了多个相关订阅，用 `subscriptionId` 明确一个。工具返回原信、上次结论和适用的证据。遇到 `duplicate` 或 `no_existing_case` 按订阅处理，不新发一封。
2. 需要写回时，用 `ext_local_update_case` 传本次取得的 `receipt`、`title`、`body` 和 `state`。状态有 `working`（待补充）、`attention`（待跟进或确认）、`done`（办结）。凭据限原事件、原订阅与核对时的配置版本，重新查询会替换旧凭据，最长一小时。工具成功时要核对 `messageId`、`version` 和 `status`。
3. `event` 用事件标识建信，`response` 只能跟进同一原订阅、用途和当前原信的本人回执。只有点当前版本的 `confirmLabel` 才能定稿，保留被确认的正文。`gitlab` 绑定已配置项目。可用 `startStates` 和 `finishStates` 限制新建和办结。取证不全、版本变化或实际授权撤销都不能用旧凭据办结。工具只校验可验证的边界，结论仍须满足订阅。

在原订阅的 `caseBinding` 中，可以为 `kind: "event"` 加上 `feedback`，最多三条不重复的简短建议，每条不超过 20 字，须与确认选项不同。按钮只填入反馈框。为 `kind: "gitlab"` 加上 `waitingFor` 可说明还在等谁或等什么，最多 24 字，页面会在前面加“等待”。这两个字段都可省略，不参与事件匹配、授权或办结判定。参见[文稿模板](guides/workflows/writing.json)和[流水线模板](guides/workflows/pipeline.json)。

## 要补什么依赖

### 模型 API

[连接步骤](README.md#只用模型-api)适用于提供 OpenAI 兼容 Chat Completions 接口的服务。工作台向基础地址追加 `/chat/completions`，通过 Bearer 密钥认证，发送非流式 JSON。正式任务要求服务支持系统消息、函数定义、结构化 `tool_calls`、工具结果回填及明确的结束原因。纯文本、截断输出或助手在正文中写出的操作说明都不会被执行。只有文字对话能力时可以单独保存为文字助手。

模型 API 助手当前只接收文字和结构化结果。提供新工具时，按[返回类型](sessions/tools.py)声明非文字内容。工作台按助手支持的类型筛选工具，图片工具不会出现在这类连接的调用清单中。每次请求与响应各限 2 MiB，过大的结果应由工具提取必要内容或分次查询。

自定义服务请使用 HTTPS。纯本机测试允许 `http://127.0.0.1:端口/v1` 或 IPv6 回环地址。不要填入凭据、查询参数、片段或完整的请求路径。工作台不读取环境代理，不跟随跳转，不自动向其他端点重试。常用兼容服务只需填写地址和模型 ID。若要提供新的默认选项，在[预设](sessions/model_store.py)中声明。服务协议存在差异时，在[模型适配器](sessions/model_protocol.py)中翻译并验证，业务场景仍沿用订阅、事件定义和已注册工具。

### 运行秘书的 Codex CLI

[首次会话](README.md#发出第一条消息)可自动检测本机程序。工作台会优先使用现有 CLI，再查项目内的 `.local/codex/`。项目内安装不会注册全局命令。用 `python -B -X utf8 guide.py doctor` 检查工作台能否找到程序。只有在使用系统安装时才需要核对终端 PATH。

**手动安装**　按 [官方说明](https://learn.chatgpt.com/docs/codex/cli) 操作。已有 npm 时，Windows 可用 `npm.cmd install -g @openai/codex`，macOS 可用 `npm install -g @openai/codex`。重开终端，用同一系统账号检查 `codex --version` 和 `codex app-server --help`。由本人完成工作台授权或 `codex login`，不要让用户把登录码发给你。若 PATH 发生变化，重启工作台再检测。

系统程序无法启动时，工作台会尝试已安装的项目内副本。重新安装时，缺少可执行文件的残留目录会保留在 `.local/codex/` 下带 `-incomplete-` 的目录中。重新检测使用独立进程，已打开的工作会话不会因此重启。

更新[一键安装版本](vendor/codex.py)时，逐平台核对上游 npm 包的版本、`dist.integrity`、字节数和解包布局。同步[第三方说明](THIRD_PARTY.md)，用新版本验证 `account/read`、登录取消、首次对话和会话锁。

可用 `python -B -X utf8 tests/probe_local.py` 检查 CLI 和本地 MCP 子进程。该脚本用临时 CODEX_HOME 与本机模拟响应验证协议，不使用真实业务数据。若宿主环境拦截子进程，先核对系统限制，不通过给秘书开放完全访问来解决安装问题。

### CodeBuddy Code

从「秘书会话」右上角选择 **CodeBuddy Code**，或按[腾讯官方安装说明](https://www.workbuddy.cn/docs/cli/installation)手动安装。先查看[软件许可和服务条款](THIRD_PARTY.md#命令行工具)。默认接入使用官方 CLI 提供的国内微信登录。使用其他登录方式时，可先在终端运行 `codebuddy` 完成官方授权，再回工作台重新检测。工作台需要能启动支持 [ACP](https://www.workbuddy.cn/docs/cli/acp) 的命令行版本。只安装 WorkBuddy 桌面端时请单独核实 CLI。

工作台先查系统命令、常用安装位置，再查 `.local/codebuddy/`。项目内安装不修改 PATH。更新[固定版本](vendor/codebuddy.py)时核实每个平台的归档名称、大小、SHA-256、文件布局和登录方式，运行[原生探针](tests/probe_codebuddy.py)。每轮通过独立的 MCP 进程使用工作台工具，支持配置、自动任务与委派回报。不会将工作目录交给 CLI，也不开放 CLI 内置的文件、终端工具或其他 MCP。登录检测不会发起业务轮次。对话和自动任务使用本机 CLI 的账号和模型。

### 新增助手

1. 按轮调用的助手按能力选择 `TextAssistant` 或 `ToolAssistant`，会话存储、排队和锁由工作台维护。可参照[模型 API](sessions/model_api.py)在本机验证后登记独立标识。对命令行程序，只做文字对话时继承 [TextCLI](sessions/agent_cli.py)，需要工具与自动任务时继承同文件的 `ToolCLI`。提供稳定的标识、显示名、检查、发送和取消能力。在 `registered()` 中注册一次。只支持手动安装的适配器提供官方说明链接和登录提示即可。
2. 可选安装器提供 `current_package` 和 `install`，使用[共用安装流程](vendor/native.py)，不要接受用户输入的下载命令。授权由官方程序完成，返回后重新核验。
3. 发送前调用一次 `before_send()`。只有确认取消才抛出 `Cancelled`，否则保留结果未知供本人核对。不要把命令行参数、工具凭据、另一助手的会话或错误原文交给模型。
4. 运行[多助手测试](tests/test_conversations.py)和自己的隔离探针。已在运行的目标和持久队列需要保留旧标识。工具助手复用 [ToolSession](sessions/tool_session.py) 与 [ToolTurn](sessions/tool_turn.py)。适配器只翻译协议并传递本轮 MCP 配置，在逐次许可请求中核对原生会话、调用标识、工具名与原始参数，调用 `tools.confirm`。不能限定工具来源或单次批准时请保留文字模式。再按[工具助手测试](tests/test_codebuddy_tasks.py)核对订阅撤权、失败恢复、旧消息权限和事项锁。

### GitLab 与钉钉

GitLab 使用 Python HTTPS 客户端，不需要安装 GitLab CLI。用户在可信环境单独配置最小只读权限的令牌。只在 `tokenEnv` 写变量名，服务进程需继承变量。不要把令牌拼入 URL。检查 `feed` 与事件契约是否相符，尤其注意流水线编号是字符串。

在「事件源」新增 GitLab，填 HTTPS 站点根地址、`组/项目`、令牌环境变量名和监听对象。代码评审用 `merge_requests`，失败排查用 `pipelines`。已有项目选错监听对象时请另建来源，避免改变正在运行的订阅。接入前核实项目访问和对执行助手共享数据的权限。仅把变量名存在配置中不会授予项目访问权。试配不联网验证 GitLab，首次运行应核对真实收件与授权结果。

- 合并请求只读 [GitLab 差异](https://docs.gitlab.com/api/merge_requests/#list-merge-request-diffs)，根据消息正文中唯一的完整链接或明确的 `!编号` 定位。文件过多、差异过长、疑似含敏感内容、无法核对完整性时会标记缺口。模板只做差异检查，不拉取项目、运行测试或合并代码。
- [流水线](https://docs.gitlab.com/api/pipelines/)按同一项目和编号关联，失败时最多列出十个[失败任务](https://docs.gitlab.com/api/jobs/)。默认不读取任务日志。明确授权后最多对两个任务提取有限的诊断摘要。过滤无法识别全部敏感信息，组织不允许时请保持默认。
- 在「事件订阅」编辑原订阅的授权，可直接取消日志读取。取消工具的自动授权会改为逐次确认。要重新开放日志，回到「秘书会话」选择范围并试配。核对期间如果配置发生变化，原来的核对凭据失效。

钉钉只在选用时安装。优先在[秘书会话](README.md#关注钉钉群消息)里提出监听需求，先核对企业授权和模型处理范围。工作台的[安装脚本](vendor/dingtalk/install.py)按平台选择 [CLI v1.0.71 官方发行包](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/releases/tag/v1.0.71)，支持 Windows x64、macOS Apple 芯片和 Intel x64。下载或校验失败时重试，不跳过校验。

- **授权和切换账号**　已有可识别的[本机账号](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/skills/multi/dingtalk-misc/references/profile.md)可以复用。每次按组织和用户核对身份。授权中断时可重试或在受信终端完成登录后重新连接。授权其他账号后重新选择范围。
- **找不到群或成员**　会话目录最多请求 10 页，每页 100 项，成员最多请求 10 页。可能受账号、权限和可见范围限制。先核对组织，再重新查询。人员清单不全时只选确认过的成员。“全部成员”也包括以后入群的成员。请勿用放宽范围代替查找。
- **没有收到提醒**　先确认本机服务运行、订阅启用、接收版本已应用，查看「事件源」连接状态和企业授权。等待一条满足成员、@我 和关键词条件的自然消息。事件记录可核对匹配与派单，站内信可核对实际送达。无需为验收向群里发送测试消息。
- **手动接入**　获得授权后，可在虚拟环境运行 `python -B -m vendor.dingtalk.install`。Windows 查看 `.\vendor\dingtalk\dws.exe --help`，macOS 查看 `./vendor/dingtalk/dws --help`。通过 `auth login` 登录，`profile list` 结果只在本机查看。工作台「事件源」里按实际 Profile 添加账号。接收和发送权限分开核对。

### 已有外部 MCP

[Context7 接入示例](CAPABILITIES.md#context7-接入示例) 包含公开地址和 Windows、Mac 的设置方法。

1. 确认服务归属和允许提交的数据。此入口支持 Streamable HTTP，HTTPS 或本机 HTTP。不能直接把 stdio 启动命令填进地址栏。需要本地 CLI 时参考下一节。
2. 由用户在运行服务的环境设置地址变量和可选 Bearer 令牌变量。只记变量名，例如 `DOCS_MCP_URL`、`DOCS_MCP_TOKEN`。更新后要让服务重新继承；重启前先检查在途任务。
3. 「工具与授权 → 添加工具 → 外部 MCP」输入服务标识和变量名，点「验证连接并发现工具」。仅展示标注 `readOnlyHint=true` 的工具。核对输入、输出和权限，逐项勾选。此声明来自服务方，不能代替对服务的信任。
4. 例如标识 `Docs` 的 `find_page`，公开调用名为 `ext_Docs_find_page`。按此名称填写订阅，先用获准的公开样本测试。服务定义改变会要求重新授权。方案文件如要带 `mcp`，每项写 `name/urlEnv/tokenEnv/enabled/tools`，其中 tools 保留发现返回的 `name/description/inputSchema`，不要编造。凭据与 URL 值均不进入方案。
5. 缺少读权限时停在该步。需要写操作时另建受控本机工具，明确目标和操作约束。不要伪装成只读调用。

### 只有 CLI 或 API

不要把任意 Shell 命令注册成工具。先核实来源、安装位置、版本、只读命令、认证方式、返回字段、超时和失败码。能结构化返回就不解析终端的彩色文本。用模拟输出建立正反例，再写小型、可复用的适配器。

- 读取型本机工具在 `integrations/` 定义固定输入契约和处理函数。在 [integrations/builtins.py](integrations/builtins.py) 的 `register()` 中注册。使用 `register_tool(definition, handler, contextual=True, scoped=True)` 时，处理函数签名为 `handler(context, args)`。从 `context.event` 和 `context.subscriptions` 核对真实范围。缺少授权时拒绝。默认公开名为 `ext_local_` 加注册名。
- 例如新增“按编号读取单条工单”的能力，固定受信程序路径和只读子命令，编号先按上游格式校验。以参数数组、`shell=False`、超时和必要的最小环境调用。限制返回大小，只取允许的字段，屏蔽凭据和错误原文。优先使用现有 SDK。写入工具还需幂等键、人工确认边界、回执和结果待核对处理。
- 如缺少触发事实，参考 [feeds.py](events/impl/feeds.py) 和 [registry.py](events/registry.py) 注册独立来源。设定字段、配置校验、轮询间隔、`subscription_required=True` 及稳定的 `make_event` 键。用 `validate_sample(source, event)` 校验命中样本是否在接收范围内。可能阻塞的轮询用 `isolated=True` 与通用定时器分开。不可在采集器中决定业务动作。覆盖分页失败、重启去重、无订阅暂停和错过时段。
- 代码变更后重启对应实例，复查 `guide.py catalog`、授权、正反样本、真实调用与撤权。改主题、项目、接收人和结束标准应当只需改配置。

## 委派模板片段

下面是草案中可选的两项，不能单独作为方案提交。在发起订阅的 `tools` 中填 `summarize_note`，另给 `agent-tools` 添加匹配 `agent.report` 和 `data.tool=summarize_note` 的回报订阅、规则及正反样本。回报只表示任务给出了结果，仍需秘书核实。

```json
{
  "agentTools": [{
    "id": "summaryAgent",
    "name": "summarize_note",
    "displayName": "提取要点",
    "enabled": true,
    "subscriptionOnly": true,
    "description": "提取委派文字中的明确行动项",
    "developerInstructions": "只处理本轮提供的文字。缺失信息写待补充。按委派要求回报。",
    "availableTools": []
  }],
  "availableTools": ["summaryAgent"]
}
```

授权时还要核实是否允许使用新会话和模型额度。`get_agent_result`、`send_agent_message` 用于跟进已委派任务，子任务不会自动生成回报。工作台续办和秘书跟进都沿原始委派、回报及实际子轮逐步核实。任一中间轮次要求仅内部处理，后续回报仍须内部处理。新委派不能借用其他事项的订阅授权。不要通过子任务代批权限。

## 委派事项的结束条件

`get_agent_result` 返回的 `status` 是单轮状态。`taskStatus=open` 表示整项仍在跟进，`confirmed` 表示已有完成凭据。查询、等待、回报、停止单轮都不会确认整项。

需要继续时，原调用方用 `send_agent_message` 传入新指示和独立请求键。结果不明时先核对。直接发起方在原委派轮或对应的最新回报轮，先查规则，再以 `get_agent_result` 核实已完成的最新一轮和业务结果。只有符合约定的全部结束条件时，才可调用 `complete_agent_task`，原样传回 `taskId/threadId/jobId/cycle`，用 `reason` 写明确认依据。`threadId` 是被委派会话。若子任务仍在收尾，先等它明确结束本轮。需要审批时由本人处理。没有授权、缺少证据、任务仍待跟进或本轮无法确认时，交给本人在「事项」里核对。

工作台会校验原发起身份、最新轮次和有效授权。确认后不能用旧消息静默重开。确实要继续时，由本人在事项详情重新接管原会话，再用原任务标识继续。若涉及多层委派，先确认下级事项，再确认上级。
