@echo off
setlocal
pushd "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" goto ready
echo Creating a local Python environment...
py -3 -c "import sys,venv; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 (
  py -3 -m venv .venv || goto failed
) else (
  python -c "import sys,venv; sys.exit(sys.version_info < (3,11))" || goto failed
  python -m venv .venv || goto failed
)
:ready
set "PY=.venv\Scripts\python.exe"
"%PY%" -B -X utf8 -c "import sys; sys.exit(sys.version_info < (3,11))" || goto failed
"%PY%" -B -X utf8 -c "import sys,pathlib; a=pathlib.Path('requirements.txt'); b=pathlib.Path('.venv/installed.txt'); sys.exit(0 if b.is_file() and a.read_bytes()==b.read_bytes() else 1)"
if errorlevel 1 (
  "%PY%" -m pip install --disable-pip-version-check -r requirements.txt || goto failed
  copy /y requirements.txt .venv\installed.txt >nul || goto failed
)
if /I "%~1"=="--check" (
  "%PY%" -B -X utf8 guide.py doctor || goto failed
  "%PY%" -B -X utf8 guide.py check examples/minutes.json || goto failed
) else (
  "%PY%" -B -X utf8 main.py --open || goto failed
)
popd
exit /b 0
:failed
echo Check Python 3.11+, the package index and the local port. See README.md.
if /I not "%~1"=="--check" pause
popd
exit /b 1
