# 参与开发

先读 [架构原则](ARCHITECTURE.md) 和 [Agent 协作说明](AGENTS.md)。提交前用三句话说明事实来自哪里、工具如何核实授权和结果、订阅如何决定处理与结束。更换群、人员、时间或判断条件时优先调整配置。示例使用虚构名称和数据，不要写入初始配置。

## 本机验证

从干净目录按 [启动说明](README.md#启动工作台) 运行检查，随后执行完整自动化测试。

Windows PowerShell

```powershell
.\start.cmd --check
.\.venv\Scripts\python.exe -B -X utf8 -m unittest discover -s tests -q
```

macOS 终端

```bash
bash ./start.command --check
./.venv/bin/python -B -X utf8 -m unittest discover -s tests -q
```

涉及页面、原生 Codex 或会话锁时，再按 [架构验收](ARCHITECTURE.md#验收) 运行对应的可选测试，注明操作系统和验证范围。测试用临时目录，禁止依赖私有账号、真实群聊或历史数据库。

## 桌面安装包

参见[构建和验收](distribution/README.md)。发布前用临时工作台验证程序包、数据迁入、停机抢占、回退和三个助手。不得提交本机运行数据、安装后的工具、凭据或签名私钥。

## 提交前

- 写清用户场景、预期和实际结果。新增行为提供命中和忽略样本，核对重试、授权撤销与失败边界。
- 说明是否影响已有配置、如何暂停或恢复。区分试配、模拟模型和真实交付。
- 检查 `git diff --cached --stat` 和 `git diff --cached --check`。逐项核对新文件。排除运行数据、凭据、缓存、个人目录、日志和第三方可执行文件。
- 有安全影响的报告请先看 [安全与隐私](SECURITY.md)。
