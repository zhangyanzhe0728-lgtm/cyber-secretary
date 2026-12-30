# 桌面发行包

日常使用请看[快速开始](../README.md#快速开始)。本页供构建、核验与发布使用。

## 验证已下载的包

从[发行页](https://github.com/zhangyanzhe0728-lgtm/cyber-secretary/releases)下载 ZIP 和**同一版**的 `updates.json`。使用一份已信任的源码和装有 `cryptography` 的 Python 3.12，在项目根目录运行下列命令。校验脚本只读取归档和清单。公钥位于 [desktop/releases.py](../desktop/releases.py)。

```sh
python -I -B distribution/check.py windows-x64 cyber-secretary-0.16.0-windows-x64.zip updates.json
```

Mac 选择 `macos-arm64` 或 `macos-x64` 并对应替换文件名。签名只能证明清单由持有项目私钥的一方签发。请同时核对所需的版本。安装版检查更新还会拒绝等于或早于当前版本的远程清单。公开发行包没有平台开发者签名或 Apple 公证。

## 在目标机构建

在干净的 Git 检出中使用 Python 3.12。Mac 需要系统编译工具。构建会下载[固定版运行时](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215)、许可文件和锁定的依赖，并核对哈希。输出目录需要有空间存放临时解释器、归档和测试副本。请使用新的输出目录。

Intel Mac 构建机还需要 Rust 和 Homebrew 的 `openssl@3`。上游不再提供 Intel 预编译包，构建脚本从 [macos.txt](macos.txt) 允许的源码[静态编译 cryptography](https://cryptography.io/en/latest/installation/#building-cryptography-on-macos)，使用[固定版构建依赖](macos-intel-build.txt)。测试会检查此模块没有链接构建机专用路径。使用发行包的电脑无需这些构建工具。

```sh
python -I -B -X utf8 distribution/build.py --output packages
python -I -B -X utf8 distribution/verify.py packages/cyber-secretary-0.16.0-windows-x64.zip
```

- [构建清单](build.py)只收录选定的 Git 程序文件和构建时单独准备的 Python。开发机的 `data`、工具和虚拟环境不进入包内。请核对工作树与目标提交一致，禁止在装有真实资料的目录上做发布测试。
- [三平台构建](../.github/workflows/desktop.yml)可手动运行，或在推送 `build/v*` 分支后运行。只上传短期构建产物，工作流没有发布权限和签名密钥。请核对工作流的提交、平台和制品摘要。
- [安装包验收](verify.py)执行受信任的构建产物。它验证解包、运行库、独占、旧页面、示例、合成迁入、重启暂停、恢复及最新数据回退。使用临时目录、回环随机端口、同版本程序和合成记录。Finder、系统安全提示、真实账号授权和在线模型需另行验证。
- [桌面回归](../tests/test_desktop.py)覆盖拒绝链接、数据库未合并写入、空间不足、重复实例、任务与确认、更新完整性和启动失败恢复。运行 `python -B -m unittest discover -s tests -p test_desktop.py`。测试签名用临时密钥。
- 变更协议或数据格式时，先验证旧启动器能安全拒绝不兼容版本。本版运行时目录固定为 Python 3.12，跨协议变更须提供单独的迁移方式。

## 发布清单

版本取 [desktop.VERSION](../desktop/__init__.py)，使用相同提交构建三份 ZIP。发布物另含 `SHA256SUMS` 和 `updates.json`。后者顶层为 `release` 和 `signature` 两个字段。

- `release` 含 `repository`、`version`、`protocol`、`files`。仓库取 `desktop.REPOSITORY`，版本为不带 v 的三段数字，协议为整数 1。每个平台在 `files` 中对应 `file`、`size`（字节）、`sha256`（小写十六进制）。
- 对 `json.dumps(release, separators=(',', ':'), sort_keys=True).encode('ascii')` 进行 Ed25519 签名，十六进制写入 `signature`。只在可信环境中签名。私钥与源代码、构建环境和发行物分开保管。分支项目必须更换仓库标识及公钥。
- 发布前用 `check.py` 逐包核验。发布后对照公开标签、主分支、清单与公开下载哈希。未通过签名或完整性检查的包不得安装。
