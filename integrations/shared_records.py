"""知识只按本人逐条核对过的正文共享。助手无权遍历工作台文件。"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import secrets

from desktop.lease import plain

SCHEMA = """CREATE TABLE IF NOT EXISTS shared_records(
            path TEXT PRIMARY KEY, digest TEXT NOT NULL, roles TEXT NOT NULL, version TEXT NOT NULL)"""


def locate(directory, name):
    if (not isinstance(name, str) or not name or '\\' in name or ':' in name or '\0' in name
            or PureWindowsPath(name).drive or PurePosixPath(name).is_absolute()
            or any(k in ('', '.', '..') or k != k.strip().rstrip('.') for k in name.split('/'))
            or Path(name).suffix.lower() != '.md'):
        raise ValueError('仅可读取记录目录内的 Markdown 文件')
    root = directory / 'records'
    plain(root)
    file = root
    for part in name.split('/'):
        file /= part
        plain(file)
    if not file.is_file() or not file.resolve().is_relative_to(root.resolve()):
        raise ValueError('记录路径已变化')
    return file, plain(file)


def read(directory, name):
    file, expected = locate(directory, name)
    with file.open('rb') as stream:
        before = os.fstat(stream.fileno())
        if not os.path.samestat(before, expected) or not os.path.samestat(before, plain(file)):
            raise ValueError('请重新核对原记录')
        raw = stream.read()
        if not os.path.samestat(before, plain(file)):
            raise ValueError('记录已变化')
    return raw.decode('utf-8-sig', errors='replace'), hashlib.sha256(raw).hexdigest()


def version(name, fingerprint, entry):
    return hashlib.sha256(json.dumps([name, fingerprint, entry['version'] if entry else '']).encode()).hexdigest()


def describe(config, path):
    text, fingerprint = read(config.path.parent, path)
    with config.journal.db() as db:
        row = db.execute('SELECT * FROM shared_records WHERE path=?', (path,)).fetchone()
    return dict(text=text, version=version(path, fingerprint, row),
                roleIds=json.loads(row['roles']) if row and row['digest'] == fingerprint else [])


def share(config, doc, path, expected, role_ids):
    from configuration import ConfigurationConflict
    from sessions.roles import profiles
    allowed = {p['id'] for p in profiles(doc)}
    if (len(allowed) < 2 or not isinstance(role_ids, list)
            or any(not isinstance(rid, str) or rid not in allowed for rid in role_ids)
            or len(set(role_ids)) != len(role_ids)):
        raise ValueError('请选择有效的秘书')
    with config.journal.db() as db:
        db.execute('BEGIN IMMEDIATE')
        _, fingerprint = read(config.path.parent, path)
        row = db.execute('SELECT * FROM shared_records WHERE path=?', (path,)).fetchone()
        if expected != version(path, fingerprint, row):
            raise ConfigurationConflict('记录内容或共享范围已变化，请重新核对')
        db.execute('INSERT OR REPLACE INTO shared_records VALUES (?,?,?,?)',
                   (path, fingerprint, json.dumps(role_ids), secrets.token_hex(16)))


def visible(config, role_id, requested=None):
    """只从已授权目录取项。返回前在同一读事务核对内容，撤销与新读取互斥。"""
    with config.journal.db() as db:
        db.execute('BEGIN')
        result = []
        for row in db.execute('SELECT * FROM shared_records ORDER BY path'):
            name = row['path']
            if role_id not in json.loads(row['roles']) or requested is not None and requested != name:
                continue
            try:
                text, fingerprint = read(config.path.parent, name)
            except (ValueError, OSError):
                continue
            if row['digest'] != fingerprint:
                continue
            if requested is not None:
                return dict(path=name, text=text)
            result.append(name)
    if requested is not None:
        raise PermissionError('该记录不可用，请主人核对共享范围和当前内容')
    return result
