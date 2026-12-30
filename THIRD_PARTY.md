# 第三方组件

赛博秘书的 [MIT 许可证](LICENSE) 仅适用于本项目自己的作品。第三方软件保留各自的许可。使用模型或企业服务时，仍需遵守相应的服务条款、账号权限和组织的数据处理要求。

## 命令行工具

源码和桌面安装包均提供本项目编写的接入代码与安装器。以下 CLI 由用户另行安装或在工作台中按需下载，不随发行包分发。

| 工具 | 版本 | 上游许可与声明 |
| --- | --- | --- |
| [OpenAI Codex CLI](https://github.com/openai/codex) | 优先使用本机版本。一键安装固定为 [0.179.0](https://github.com/openai/codex/releases/tag/rust-v0.179.0) | [Apache-2.0](https://github.com/openai/codex/blob/rust-v0.179.0/LICENSE) · [NOTICE](https://github.com/openai/codex/blob/rust-v0.179.0/NOTICE) |
| [腾讯 CodeBuddy Code](https://www.workbuddy.cn/docs/cli/installation) | 优先使用本机版本。一键安装固定为 2.191.3 | [腾讯云代码助手软件许可及服务协议](https://cloud.tencent.com/document/product/301/106125) · [国际版服务协议](https://www.codebuddy.cn/document/term) |
| [DingTalk Workspace CLI（dws）](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli) | 可选，安装脚本固定为 v1.0.71 | [Apache-2.0](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/LICENSE) · [NOTICE](https://raw.githubusercontent.com/DingTalk-Real-AI/dingtalk-workspace-cli/v1.0.71/NOTICE) |

- **Codex CLI** 仅在本人点击安装时，由[安装器](vendor/codex.py)从 npm 官方仓库下载 OpenAI 发布的 [@openai/codex](https://www.npmjs.com/package/@openai/codex) 对应平台包。安装器核对大小和预置 SHA-512 摘要，将原包内程序、资源和随附许可保存在本机。安装版使用工作台的 `tools/codex/`，源码版使用 `.local/codex/`。也可自行[安装并登录](https://learn.chatgpt.com/docs/codex/cli)。[会话模块](sessions/codex.py) 通过标准输入输出调用本机的 [Codex App Server](https://learn.chatgpt.com/docs/app-server)。表中许可对应 [Codex 开源组件](https://learn.chatgpt.com/docs/open-source)。请按实际安装版本核对随附声明。客户端和云服务另有使用条款，模型访问和用量取决于用户的账号。
- **CodeBuddy Code** 由[安装器](vendor/codebuddy.py)在本人选择安装后从腾讯的官方发行地址下载独立版，核对字节数和预置 [SHA-256](https://acc-1258344699.cos.accelerate.myqcloud.com/@tencent-ai/codebuddy-code/releases/download/2.191.3/checksums.txt)，将原包文件保留在安装版工作台的 `tools/codebuddy/` 或源码版的 `.local/codebuddy/`。适配器使用官方公开的 [ACP 接口](https://www.workbuddy.cn/docs/cli/acp)与用户本机程序通信，授权、登录凭据和模型访问由该程序处理。对话、工具调用和自动任务均使用本人配置的模型服务，可能消耗账号额度。工作台的工具服务由本项目提供。安装前请阅读所用地区、账号和版本的适用条款。本项目不提供腾讯账号、服务或程序的再分发授权。
- **钉钉 CLI** 仅在用户在会话卡或迁入核对页选择安装，或手动运行[安装脚本](vendor/dingtalk/install.py)时从[上游发行页](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/releases/tag/v1.0.71)下载。脚本校验 SHA-256，将程序及原包的 `LICENSE`、`NOTICE` 保存在安装版工作台的 `tools/dingtalk/` 或源码版的 `vendor/dingtalk/`。[授权和目录](integrations/dingtalk_access.py)与[消息接入](integrations/dingtalk.py)调用该程序。访问企业数据须先取得[企业管理员授权](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.71/README_zh.md)。将消息或附件交给模型前，另请核对[数据去向](SECURITY.md#数据去向)和组织规定。

分享时建议直接转发仓库链接。若另行打包分发，先核实具体发行物和依赖是否允许再分发。对于上述 Apache-2.0 组件，请随包提供适用的许可文本，保留相关版权和 `NOTICE` 声明，并在修改过的上游文件中标明改动。参见 [Apache-2.0 第 4 条](https://www.apache.org/licenses/LICENSE-2.0)。

## 模型服务

模型 API 直连通过 HTTPX 发送请求。项目不分发模型权重、账号、密钥或厂商 SDK。服务账号、模型权限、费用与数据处理条款由所选服务提供方规定。仅向允许接收相应事件和工具结果的地址提交数据。

- [DeepSeek 接入文档](https://api-docs.deepseek.com/zh-cn/)和[工具调用说明](https://api-docs.deepseek.com/zh-cn/guides/tool_calls/)。
- [阿里云百炼端点列表](https://help.aliyun.com/zh/model-studio/base-url)、[密钥与地域](https://help.aliyun.com/zh/model-studio/get-api-key)和[工具调用说明](https://help.aliyun.com/zh/model-studio/qwen-function-calling)。
- 自定义服务采用 Chat Completions 格式。接口兼容不代表模型能力、数据策略或计费规则相同。

## Python 运行依赖

源码版启动时按 [requirements.txt](requirements.txt) 安装运行依赖。安装版随包提供 [CPython 3.12.16](https://docs.python.org/3.12/license.html)，来自 [python-build-standalone 20261215](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215)。保留 Python 及上游库的许可声明，见运行时的 `python/LICENSE.txt`（如有）和 `python/third-party-notices/`。上游许可目录包含多个平台的说明，实际组件以包内文件为准。

随包的直接与间接依赖按 [Windows](distribution/windows.txt) 或 [macOS](distribution/macos.txt) 锁定版本和哈希，保留各包 `.dist-info` 等目录下的许可、版权及声明文件。macOS 的运行时位于应用包的 `Contents/Resources/`。下表列出主要依赖。

| 组件 | 用途 | 验证版本 | 包元数据中的许可 |
| --- | --- | --- | --- |
| [regex](https://pypi.org/project/regex/) | 限时正则匹配 | 2026.12.31 | Apache-2.0 AND CNRI-Python |
| [tzdata](https://pypi.org/project/tzdata/) | 时区数据 | 2026.6 | Apache-2.0 |
| [Pillow](https://pypi.org/project/pillow/) | 图片处理 | 13.0.0 | MIT-CMU |
| [Segno](https://pypi.org/project/segno/1.6.6/) | 本机生成一次性配对二维码 | 1.6.6 | BSD-3-Clause，发行包保留 `segno-1.6.6.dist-info/licenses/LICENSE` |
| [HTTPX](https://pypi.org/project/httpx/) | 模型、GitLab 等 HTTP 请求 | 0.29.0 | BSD-3-Clause |
| [pywin32](https://pypi.org/project/pywin32/) | 仅 Windows，系统凭据管理器 | 312 | PSF，另见 [Win32 扩展许可](https://github.com/mhammond/pywin32/blob/main/win32/License.txt) |
| [keyring](https://keyring.readthedocs.io/en/latest/) | 仅 macOS，系统钥匙串 | 25.7.0 | [MIT](https://github.com/jaraco/keyring/blob/main/pyproject.toml) |
| [cryptography](https://github.com/pyca/cryptography) | 安装版更新签名验证 | 51.0.1 | [Apache-2.0 或 BSD-3-Clause](https://github.com/pyca/cryptography/blob/main/LICENSE) |
| [MCP Python SDK](https://pypi.org/project/mcp/) | 外部 MCP 接入 | 1.30.0 | MIT |

Intel Mac 发行包的 cryptography 扩展从上游同版源码构建，静态链接 [OpenSSL 3](https://www.openssl.org/)（[Apache-2.0](https://github.com/openssl/openssl/blob/openssl-3.0/LICENSE.txt)）。包内附 `python/third-party-notices/LICENSE.openssl-3.txt`。仅构建时使用的工具列在 [macos-intel-build.txt](distribution/macos-intel-build.txt)。

用项目解释器运行 `python -m pip list` 查看实际版本。直接与间接依赖的完整许可请核对所安装的发行包及其声明。

## 其他工具与服务

- 浏览器本机识别与系统中文语音取决于用户的操作系统、浏览器和语言包。这些组件不随本项目分发。
- [通义语音识别](https://help.aliyun.com/zh/model-studio/qwen-asr-api-reference)和 [Qwen Audio Agent](https://github.com/QwenAudio/qwen-audio-agent/tree/v2.3.0) 是相互独立的可选接入。项目只提供请求适配和本机 MCP 工具，未打包它们的程序、模型、音色或账号。启用前请核对服务协议、计费和[语音助手的隐私说明](https://github.com/QwenAudio/qwen-audio-agent/blob/v2.3.0/PRIVACY.md)。本项目与上述提供方没有隶属关系。

- GitLab 与外部 MCP 的接入按需配置。请核对相应的服务条款、可用区域、数据范围和费用。
- [浏览器测试](tests/test_start.cjs) 另需 Node.js、Playwright Core 和兼容浏览器。它们不随项目分发。
