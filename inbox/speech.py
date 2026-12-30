"""本机播放通用提示。固定系统命令，音频仅在内存中合成，停止仅影响本次播放。"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Event, Thread
import time


# 只从标准输入读 JSON 字符串。合成结束后等工作台再次核对信件和当前权限。
_WINDOWS = r"""
$ErrorActionPreference = 'Stop'
$message = [Console]::ReadLine() | ConvertFrom-Json
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType=WindowsRuntime]
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesisStream, Windows.Media.SpeechSynthesis, ContentType=WindowsRuntime]
$voice = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices |
    Where-Object { $_.Language -eq 'zh-CN' } | Select-Object -First 1
if (-not $voice) { exit 2 }
$synth = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::new()
$synth.Voice = $voice
$convert = [System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object { $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and
        $_.GetParameters().Count -eq 1 -and $_.GetGenericArguments().Length -eq 1 } | Select-Object -First 1
$async = $convert.MakeGenericMethod([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
$job = $async.Invoke($null, @($synth.SynthesizeTextToStreamAsync($message)))
if (-not $job.Wait(10000)) { exit 3 }
$stream = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($job.Result)
$audio = [System.IO.MemoryStream]::new()
$stream.CopyTo($audio)
$audio.Position = 0
$player = [System.Media.SoundPlayer]::new($audio)
$player.Load()
[Console]::WriteLine('ready')
if ([Console]::ReadLine() -eq 'play') { $player.PlaySync() }
$player.Dispose()
$audio.Dispose()
$stream.Dispose()
$synth.Dispose()
"""


def _wait(proc, stop, deadline, ready=None):
    while proc.poll() is None and (ready is None or not ready.is_set()):
        if stop.wait(.05):
            return False
        if time.monotonic() >= deadline:
            raise TimeoutError()
    if proc.returncode or ready is not None and not ready.is_set():
        raise OSError('语音服务不可用')
    return True


def _windows(text, stop, current):
    exe = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    with subprocess.Popen([str(exe), '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', _WINDOWS],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        ready = Event()

        def wait_for_signal():
            try:
                if proc.stdout.readline(32).strip() == b'ready':
                    ready.set()
            except (ValueError, OSError):
                pass  # 停止播放已关闭管道。

        try:
            Thread(target=wait_for_signal, daemon=True).start()
            proc.stdin.write(json.dumps(text).encode('ascii') + b'\n')
            proc.stdin.flush()
            if not _wait(proc, stop, time.monotonic() + 14, ready) or not current() or stop.is_set():
                return
            proc.stdin.write(b'play\n')
            proc.stdin.flush()
            _wait(proc, stop, time.monotonic() + 15)
        finally:
            if proc.poll() is None:
                proc.kill()


def _macos(text, stop, current):
    voices = subprocess.run(['/usr/bin/say', '-v', '?'], capture_output=True, stdin=subprocess.DEVNULL,
                            timeout=3, check=True).stdout.decode('utf-8')
    voice = re.search(r'^([^\r\n]+?)\s+zh[_-]CN\b', voices, re.M | re.I)
    if not voice:
        raise OSError('未找到本机中文语音')
    if stop.is_set() or not current():
        return
    with subprocess.Popen(['/usr/bin/say', '-v', voice[1].strip()], stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        try:
            proc.stdin.write(text.encode('utf-8'))
            proc.stdin.close()
            _wait(proc, stop, time.monotonic() + 15)
        finally:
            if proc.poll() is None:
                proc.kill()


def local_speaker():
    return {'win32': _windows, 'darwin': _macos}.get(sys.platform)
