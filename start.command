#!/bin/bash
# macOS 自带的 Bash 可直接运行。所有路径都以解压的目录为准。
set -eu
cd "$(dirname "$0")"
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
export PYTHONUTF8=1

py=.venv/bin/python
check_python() {
    "$1" -B -c 'import sys, sqlite3, venv
if sys.version_info < (3, 11):
    sys.exit(1)
sqlite3.connect(":memory:").execute("SELECT unixepoch()")' >/dev/null 2>&1
}

if [ ! -x "$py" ]; then
    launcher=""
    for candidate in python3 python3.12 python3.13 python3.14 python3.11; do
        if command -v "$candidate" >/dev/null 2>&1 && check_python "$candidate"; then
            launcher=$candidate
            break
        fi
    done
    if [ -z "$launcher" ]; then
        echo "请先安装 Python 3.11 或更高版本，需含 venv 和 SQLite 3.38+。推荐 Python 3.12。" >&2
        exit 1
    fi
    echo "正在创建项目虚拟环境…"
    "$launcher" -m venv .venv
fi
if ! check_python "$py"; then
    echo "当前 .venv 不可用。请在 Mac 上用新的项目副本和 Python 3.11+ 创建本机环境。" >&2
    exit 1
fi
if ! cmp -s requirements.txt .venv/installed.txt; then
    "$py" -m pip install --disable-pip-version-check -r requirements.txt
    cp requirements.txt .venv/installed.txt
fi
if [ "${1:-}" = "--check" ]; then
    "$py" -B -X utf8 guide.py doctor
    exec "$py" -B -X utf8 guide.py check examples/minutes.json
fi
exec "$py" -B -X utf8 main.py --open "$@"
