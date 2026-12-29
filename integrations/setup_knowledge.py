"""会话按需查阅的场景笔记。纯文本，不解释指令、不执行示例。"""
from heapq import nsmallest
from os import scandir
from pathlib import Path
import re


LIBRARY = Path(__file__).resolve().parents[1] / 'guides' / 'knowledge'
MAX_BYTES = 16 * 1024
MAX_TOPICS = 32
MAX_FILES = 128
TOPIC = re.compile(r'[a-z][a-z0-9_-]{0,47}')


def _files(folder, builtins=()):
    try:
        if folder.is_dir() and folder.resolve()==folder.absolute():
            with scandir(folder) as entries:
                names = (entry.name[:-3] for entry in entries
                         if entry.name.endswith('.md') and TOPIC.fullmatch(entry.name[:-3]))
                keys = nsmallest(MAX_FILES, names, key=lambda k: (k not in builtins, k))
                return {key: folder/(key+'.md') for key in keys}
    except (OSError, RuntimeError):
        pass
    return {}


def _documents(config, local_enabled=True):
    # 从指定资料目录枚举文件，没有从模型传入的路径。只取本机覆盖或内置的同名条目。
    local = config.path.parent / 'guides' / 'knowledge'
    builtins = _files(LIBRARY)
    # 内置主题优先，按同名本机内容覆盖。只有成功解析的笔记才占目录名额。
    files = builtins | _files(local, builtins) if local_enabled else builtins
    count = 0
    for topic, path in files.items():
        try:
            if path.is_symlink() or not path.is_file() or path.resolve()!=path.absolute():
                continue
            with path.open('rb') as stream:
                data = stream.read(MAX_BYTES+1)
            if len(data)>MAX_BYTES or b'\x00' in data:
                continue
            text = data.decode('utf-8-sig').strip()
            title, _, body = text.partition('\n')
            if title.startswith('# ') and 0 < len(title[2:].strip()) <= 100 and body.strip():
                yield topic, title[2:].strip(), text
                count += 1
                if count>=MAX_TOPICS:
                    return
        except (OSError, RuntimeError, UnicodeError):
            continue


def catalog(config, local_enabled=True):
    return {key: title for key, title, _ in _documents(config, local_enabled)}


def reference(config, topic, local_enabled=True):
    if isinstance(topic, str) and TOPIC.fullmatch(topic):
        for key, _, text in _documents(config, local_enabled):
            if key==topic:
                return dict(topic=key, reference=text)
    raise ValueError('该场景资料不可用，请核对 knowledge 目录。')
