# 第三方组件

发布目录只含项目代码、文档和示例。第三方依赖由使用者在本机安装。各组件的许可与使用条款独立适用。

## Python 运行依赖

版本范围见 [requirements.txt](requirements.txt)。以下列出直接依赖和本次 Windows 验证环境的安装结果，其他系统、Python 版本或安装日期可能解析到不同版本。发布包不内置这些包或虚拟环境。

| 组件 | 用途 | 验证版本 | 包元数据中的许可 |
| --- | --- | --- | --- |
| [regex](https://pypi.org/project/regex/) | 限时正则匹配 | 2026.12.10 | Apache-2.0 AND CNRI-Python |
| [tzdata](https://pypi.org/project/tzdata/) | 时区数据 | 2026.6 | Apache-2.0 |
| [Pillow](https://pypi.org/project/pillow/) | 图片处理 | 13.0.0 | MIT-CMU |
| [HTTPX](https://pypi.org/project/httpx/) | GitLab 等 HTTP 请求 | 0.29.0 | BSD-3-Clause |
| [MCP Python SDK](https://pypi.org/project/mcp/) | 外部 MCP 接入 | 1.30.0 | MIT |

用项目解释器运行 `python -m pip list` 查看实际版本。直接与间接依赖的完整许可请核对所安装的发行包及其声明。

## 本机工具与服务

- [Codex CLI](https://learn.chatgpt.com/docs/codex/cli) 由使用者自行安装、登录。对话与原生会话测试需要该程序。
- 选择钉钉接入时，[安装器](vendor/dingtalk/install.py) 从[官方发行页](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/releases/tag/v1.0.71)获取对应平台的 CLI，按预置摘要校验。请保留下载包中的许可和声明。仓库不含该可执行文件。
- GitLab 与外部 MCP 的接入按需配置。请核对相应的服务条款、可用区域、数据范围和费用。
- [浏览器测试](tests/test_start.cjs) 另需 Node.js、Playwright Core 和兼容浏览器。它们不随项目分发。
