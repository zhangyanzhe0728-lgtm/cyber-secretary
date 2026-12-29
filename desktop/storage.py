"""只迁入用户选择的已停机工作台。新旧目录不合并，不原地修复旧库。"""
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import time

from .lease import exclusive, legacy_queue, LOCK, plain


def atomic_json(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(value, out, ensure_ascii=False, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        # Windows 读者短暂持有不允许删除的句柄时，原子替换会返回拒绝访问。
        # 有界重试同一已同步临时文件，绝不删除或截断原指针。
        for attempt in range(9):
            try:
                os.replace(name, path)
                break
            except PermissionError:
                if os.name != 'nt' or attempt == 8:
                    raise
                time.sleep(.025 * (attempt + 1))
        if os.name == 'posix':
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def database(path, *, live=False):
    plain(path)
    options = '?mode=ro' if live else '?mode=ro&immutable=1'
    db = sqlite3.connect(path.as_uri() + options, uri=True, timeout=1 if live else 0)
    db.execute('PRAGMA trusted_schema=OFF')
    return closing(db)


def managed_db(rel):
    return (rel.as_posix() in ('secretary.sqlite3', 'agents/tasks.sqlite3', 'config.journal.sqlite3',
                               'config.models.sqlite3', 'config.mail.sqlite3', 'dingtalk-messages.sqlite3',
                               'records-index.sqlite3')
            or len(rel.parts) == 3 and rel.parts[0] in ('conversations', 'agents')
            and rel.name == 'secretary.sqlite3')


def sidecar(rel):
    for suffix in ('-wal', '-shm', '-journal'):
        if len(rel.name) > len(suffix) and rel.name.endswith(suffix) and managed_db(rel.with_name(rel.name[:-len(suffix)])):
            return suffix
    return None


def transient_lock(rel):
    # SQLite 的写租约会在 BEGIN IMMEDIATE 和关闭时临时创建、删除自己的 journal。
    # 这些文件由新进程重建，不能当成工作记录，也不能把租约复制给新工作台。
    if len(rel.parts) == 3 and rel.parts[0] in ('conversations', 'agents'):
        name = 'secretary.lock'
    elif len(rel.parts) == 1:
        name = 'config.models.credentials.lock'
    else:
        return False
    return rel.name in (name, name+'-journal', name+'-wal', name+'-shm')


def inventory(root):
    """不遍历联接、其他挂载点或特殊文件。只有停机后才允许复制工作台快照。"""
    device = plain(root).st_dev
    files = {}
    stack = [root]
    while stack:
        for path in stack.pop().iterdir():
            st = plain(path)
            if st.st_dev != device:
                raise ValueError('数据跨越多个磁盘，请先核对原工作台。')
            relative = path.relative_to(root)
            if stat.S_ISDIR(st.st_mode):
                stack.append(path)
                files[relative] = None
            elif relative.as_posix() not in (LOCK, '.managed') and not transient_lock(relative):
                auxiliary = sidecar(relative)
                if auxiliary in ('-wal', '-journal') and st.st_size:
                    raise ValueError('数据库仍有未合并的写入，请先用原工作台正常启动并退出。')
                if not auxiliary:
                    files[relative] = (st.st_size, st.st_mtime_ns, st.st_ino)
    return files


def validate_workspace(root):
    """在任何 SQLite 连接之前检查程序将直接写入的文件和子目录，避免跟随链接。"""
    plain(root)
    for path in root.iterdir():
        plain(path)
        if path.name in ('agents', 'conversations'):
            for entry in path.iterdir():
                if stat.S_ISDIR(plain(entry).st_mode):
                    for item in entry.iterdir():
                        plain(item)


def _early_history(db):
    """早期单会话只有这七列，没有 meta、分工或独立助手目录。"""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return (tables == {'jobs'} and [r[1] for r in db.execute('PRAGMA table_info(jobs)')] ==
            ['id', 'event', 'status', 'answer', 'error', 'turn_id', 'created_at'])


def check_new_config(path):
    """缺失配置和版本库，或改用错误文件名时，不能接管已有目录。"""
    root = path.parent
    if not root.exists():
        return
    used = any(p.name in ('conversations', 'agents', 'dingtalk-messages.sqlite3', 'records-index.sqlite3')
               or p.name.endswith(('.mail.sqlite3', '.models.sqlite3', '.journal.sqlite3')) for p in root.iterdir())
    if not used and os.path.lexists(root / 'secretary.sqlite3'):
        with database(root / 'secretary.sqlite3', live=True) as db:
            used = not _early_history(db)
            if not used:
                verify_queue_owner(db, 'secretary', legacy=True)
    if used:
        raise ValueError('工作台已有历史，不能新建配置或事件库。请核对配置文件名并恢复完整备份')


def verify_queue_owner(db, target, *, legacy=False, initializing=False):
    """认领前只接受原版默认队列，或从未发布且没有任何用户记录的新连接。"""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    metadata = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('secretaryTarget','taskOwner')")) if 'meta' in tables else {}
    if 'taskOwner' in metadata or ('jobs' in tables and db.execute(
            'SELECT 1 FROM jobs WHERE id=? LIMIT 1', (hashlib.sha256(b'initial').hexdigest(),)).fetchone()):
        raise ValueError('秘书会话目录中出现受托事项库，请恢复完整工作台')
    if 'secretaryTarget' in metadata:
        if metadata['secretaryTarget'] != target:
            raise ValueError('历史队列与原秘书或执行助手不一致，请核对备份')
    elif not initializing and (not legacy or ('meta' not in tables and (target != 'secretary' or not _early_history(db)))):
        raise ValueError('历史会话缺少归属标识，请核对工作台备份')
    if initializing:
        # 归属正确也不能重启未发布连接中的旧任务。只允许空表和新会话的初始化元数据。
        old_model = legacy and re.fullmatch(r'chat/(?:api|text)_[a-f0-9]{24}', target)
        for table in tables:
            if table == 'meta' and 'secretaryTarget' in metadata:
                if db.execute("""SELECT 1 FROM meta WHERE key NOT IN
                              ('secretaryTarget','threadId','ownerSelection','toolQueue') LIMIT 1""").fetchone():
                    raise ValueError('未完成初始化的会话已含记录，不能自动认领')
            elif table == 'meta' and old_model and 'jobs' in tables:
                # v0.14 的本地会话可在 queue_ready 前留下随机标识，但不能有历史或原生线程。
                values = dict(db.execute('SELECT key,value FROM meta'))
                if values and (set(values) - {'threadId', 'toolQueue'} or values.get('toolQueue', '1') != '1'
                               or not re.fullmatch('chat-[a-f0-9]{32}', str(values.get('threadId')))):
                    raise ValueError('未完成初始化的会话已含记录，不能自动认领')
            elif not table.startswith('sqlite_') and db.execute(
                    'SELECT 1 FROM "' + table.replace('"', '""') + '" LIMIT 1').fetchone():
                raise ValueError('未完成初始化的会话已含记录，不能自动认领')
    if 'jobs' not in tables and not initializing:
        raise ValueError('历史会话记录缺失，请核对工作台备份')


def check_detached_roles(root, roles, *, live):
    """创建中断可留下空目录。旧配置不能使其他秘书的真实历史从工作台中消失。"""
    for queue in (root / 'conversations').glob('*~*/secretary.sqlite3'):
        key = queue.parent.name
        if key.partition('~')[0] not in roles:
            with database(queue, live=live) as db:
                verify_queue_owner(db, 'chat/' + key, initializing=True)


def validate_history(root, *, live=False, config_path=None):
    """缺少历史库时不能让构造函数创建空表，特别是会重新补发首次请求的受托会话。"""
    validate_workspace(root)
    path = config_path or root / 'config.json'
    plain(path)
    cfg = json.loads(path.read_text('utf-8'))
    ledger = path.with_suffix('.journal.sqlite3')
    for location, table in ((ledger, 'versions'), (path.with_suffix('.mail.sqlite3'), 'letters'),
                            (root / 'dingtalk-messages.sqlite3', 'replies')):
        with database(location, live=live) as db:
            if not db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() and table == 'versions' and 'team' in cfg:
                raise ValueError('工作台分工缺少原版本记录，请核对完整备份')
    for rel, target in (('secretary.sqlite3', 'secretary'),
                        ('conversations/codebuddy/secretary.sqlite3', 'chat/codebuddy')):
        with database(root / rel, live=live) as db:
            verify_queue_owner(db, target, legacy='team' not in cfg)
    models = path.with_suffix('.models.sqlite3')
    profiles, creating = set(), set()
    if models.exists():
        with database(models, live=live) as db:
            profiles = {row[0] for row in db.execute('SELECT id FROM profiles')}
            if 'creating_queue' in {r[1] for r in db.execute('PRAGMA table_info(profiles)')}:
                creating = {row[0] for row in db.execute('SELECT id FROM profiles WHERE creating_queue=1')}
    def model(key):
        return isinstance(key, str) and re.fullmatch(r'(api|text)_[a-f0-9]{24}', key)

    queues = {p.name for p in (root / 'conversations').iterdir() if model(p.name)}
    children = {p.name.partition('~')[2] for p in (root / 'conversations').glob('*~*')
                if model(p.name.partition('~')[2])}
    provider = cfg.get('automationProvider')
    if ((queues | children) - profiles or profiles - queues - creating or (model(provider) and provider not in profiles - creating)
            or any(not model(key) for key in profiles)):
        raise ValueError('模型连接与历史会话不一致，请核对原工作台。')
    for key in profiles - creating:
        with database(root / 'conversations' / key / 'secretary.sqlite3', live=live) as db:
            verify_queue_owner(db, 'chat/' + key, legacy='team' not in cfg)
    roles = {'default'}
    if 'team' in cfg:
        from sessions.roles import validate_team, target_for
        from sessions.agent_cli import registered
        validate_team(cfg)
        roles = {item['id'] for item in cfg['team']['roles']}
        assistants = {cli.key for cli in registered()} | (profiles - creating)
        if any(item['automationProvider'] not in assistants for item in cfg['team']['roles']):
            raise ValueError('缺少原秘书的自动任务连接，请核对备份')
        for rid in roles - {'default'}:
            for key in assistants:
                target = target_for(rid, key)
                with database(root / 'conversations' / target[5:] / 'secretary.sqlite3', live=live) as db:
                    verify_queue_owner(db, target)
        with database(ledger, live=live) as db:
            for rid, in db.execute('SELECT DISTINCT role FROM event_roles WHERE role IS NOT NULL'):
                if rid not in roles:
                    raise ValueError('分工记录引用了缺失的秘书，请核对工作台')
    check_detached_roles(root, roles, live=live)
    validate_assignments(root, live=live, valid_provider=lambda key: not model(key) or key in profiles - creating,
                         valid_role=roles.__contains__, legacy='team' not in cfg)


def _legacy_initial(db, tables, occupied, settings, initial):
    """v0.14 先写本地线程及首条消息，再清除创建标记，最后才启用工作线程。"""
    if ('_role' in settings or not initial or not all(isinstance(value, str) and value for value in initial)
            or tables != {'meta', 'jobs', 'archives', 'turn_guidance'} or occupied - {'meta', 'jobs'}):
        return False
    provider = settings.get('_provider')
    if provider is None:
        if 'meta' in occupied:  # 原生 Codex 在启动前不会有线程。
            return False
    else:
        meta = dict(db.execute('SELECT key,value FROM meta'))
        if (not isinstance(provider, str) or not re.fullmatch('codebuddy|api_[a-f0-9]{24}', provider)
                or set(meta) != {'threadId'} or not re.fullmatch('chat-[a-f0-9]{32}', str(meta['threadId']))):
            return False
    if 'jobs' not in occupied:
        return True
    jobs = db.execute('''SELECT id,status,turn_id,queue_version,answer,error,steps,timeline,execution_config,event
                         FROM jobs LIMIT 2''').fetchall()
    key = hashlib.sha256(b'initial').hexdigest()
    if len(jobs) != 1 or jobs[0][:-1] != (key, 'pending', None, 0, '', '', '[]', '[]', None):
        return False
    event = json.loads(jobs[0][-1])
    stamp = event.get('occurredAt') if isinstance(event, dict) else None
    data = dict(message=initial[0], callerJobId=initial[1], taskCycle=1)
    if settings.get('_subscriptionOnly'):
        data['subscriptionRequest'] = True
    # 不从不完整的工作台推断其他授权信息。正文、来源、派单和轮次均须与事项索引一致。
    expected = dict(id=key, type='agent.message', sourceId='secretary', occurredAt=stamp, receivedAt=stamp, data=data)
    return (isinstance(stamp, str) and bool(stamp)
            and json.dumps(event, sort_keys=True) == json.dumps(expected, sort_keys=True))


def verify_task_owner(db, ident, settings, *, creating=False, initial=None):
    """持久队列必须与事项及其原秘书、原助手一起恢复。旧版只存在默认秘书。"""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    metadata = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('secretaryTarget','taskOwner')")) if 'meta' in tables else {}
    if 'secretaryTarget' in metadata:
        raise ValueError('受托事项不能使用秘书会话目录')
    expected = [ident, settings.get('_role', 'default'), settings.get('_provider')]
    if 'taskOwner' in metadata:
        if json.loads(metadata['taskOwner']) != expected:
            raise ValueError('受托队列与原事项、秘书或助手不匹配，请核对工作台备份')
    elif creating:
        # 首次建库中断时可能只留下空文件或部分空表，不能把已有线程认领为新事项。
        occupied = {table for table in tables if not table.startswith('sqlite_') and db.execute(
            'SELECT 1 FROM "' + table.replace('"', '""') + '" LIMIT 1').fetchone()}
        if not occupied:
            return None
        if not _legacy_initial(db, tables, occupied, settings, initial):
            raise ValueError('未完成初始化的受托会话已含记录，不能自动认领')
    elif '_role' in settings:
        raise ValueError('受托队列缺少原秘书的归属记录，请核对工作台备份')
    if not {'meta', 'jobs'} <= tables:
        raise ValueError('受托事项缺少原始请求，已阻止自动重发。')
    if creating and db.execute("SELECT 1 FROM jobs WHERE id<>? OR status<>'pending' LIMIT 1",
                               (hashlib.sha256(b'initial').hexdigest(),)).fetchone():
        raise ValueError('未完成初始化的受托队列已有其他轮次或执行记录，请核对工作台备份')
    return expected


def validate_assignments(root, *, live=False, valid_provider=None, valid_role=None, legacy=True):
    """启动任何会话前先核对受托队列。源码用户的配置文件名可以自定。"""
    with database(root / 'agents' / 'tasks.sqlite3', live=live) as db:
        new_tasks = set()
        columns = {r[1] for r in db.execute('PRAGMA table_info(tasks)')}
        if 'creating_queue' in columns:
            new_tasks = {row[0] for row in db.execute('SELECT id FROM tasks WHERE creating_queue=1')}
        caller = 't.caller_id' if 'caller_id' in columns else "'secretary'"
        origin = 't.caller_job_id' if 'caller_job_id' in columns else 'NULL'
        tasks = list(db.execute(f'''SELECT t.id,t.message,t.settings,t.cycle,c.receipt,{caller},{origin} FROM tasks t
                      LEFT JOIN task_completions c ON c.task_id=t.id AND c.cycle=t.cycle'''))
    settings_by_id = {row[0]:json.loads(row[2]) for row in tasks}
    for ident, message, _, cycle, receipt, caller, origin in tasks:
        settings = settings_by_id[ident]
        role, provider = settings.get('_role', 'default'), settings.get('_provider')
        if (not re.fullmatch('[a-f0-9]{32}', ident) or (valid_provider and not valid_provider(provider))
                or not isinstance(role, str) or not re.fullmatch('default|r[a-f0-9]{16}', role)
                or (valid_role and not valid_role(role))):
            raise ValueError('受托事项的会话标识或连接不完整，请先核对原工作台。')
        if caller != 'secretary':
            parent = settings_by_id.get(caller)
            if (parent is None or caller == ident or parent.get('_role', 'default') != role
                    or parent.get('_provider') != provider):
                raise ValueError('下级事项与原秘书或助手不一致，请核对工作台备份')
        creating = ident in new_tasks and cycle == 1 and receipt is None
        path = root / 'agents' / ident / 'secretary.sqlite3'
        if creating and not os.path.lexists(path):
            continue
        with database(path, live=live) as db:
            initial = (message, origin) if creating and legacy else None
            if verify_task_owner(db, ident, settings, creating=creating, initial=initial) is None:
                continue
            job = db.execute('SELECT event FROM jobs WHERE id=?',
                             (hashlib.sha256(b'initial').hexdigest(),)).fetchone()
            if creating and not job:
                continue  # 原事项已绑定，尚未入队，也未启动工作线程。
            if not job or json.loads(job[0])['data']['message'] != message:
                raise ValueError('受托事项缺少原始请求，已阻止自动重发。')
            if receipt is not None:
                proof = json.loads(receipt)
                last = db.execute('SELECT id,status FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()
                thread = db.execute("SELECT value FROM meta WHERE key='threadId'").fetchone()
                stopped_early = (not thread and proof.get('confirmedBy') == 'owner'
                                 and last[1] in ('stopped', 'skipped') and proof.get('threadId') is None)
                if (proof.get('taskId') != ident or proof.get('cycle') != cycle or 'threadId' not in proof
                        or (not stopped_early and (not thread or thread[0] != proof['threadId']))
                        or last[0] != proof.get('jobId') or last[1] not in ('completed','stopped','skipped')):
                    raise ValueError('受托事项的完成凭据与会话不一致，请核对原工作台。')


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def summary(root, *, live=False):
    plain(root / 'config.json')
    cfg = json.loads((root / 'config.json').read_text('utf-8'))
    rules = [s for s in cfg['subscriptions'] if s['match']['type'] != 'owner.message']
    with database(root / 'config.journal.sqlite3', live=live) as db:
        row = db.execute('SELECT revision,document FROM versions ORDER BY revision DESC LIMIT 1').fetchone()
        if not row or row[0] != cfg['revision'] or json.loads(row[1]) != cfg:
            raise ValueError('配置与版本记录不一致，请先回原工作台核对。')
        events = db.execute('SELECT COUNT(*) FROM inbox').fetchone()[0]
    with database(root / 'config.mail.sqlite3', live=live) as db:
        mail, todo = db.execute("SELECT COUNT(*), COUNT(*) FILTER(WHERE kind!='notice' AND state!='done') FROM letters").fetchone()
    with database(root / 'agents' / 'tasks.sqlite3', live=live) as db:
        tasks = db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]
    jobs = sessions = 0
    for path in [root / 'secretary.sqlite3', *sorted(root.glob('conversations/*/secretary.sqlite3'))]:
        with database(path, live=live) as db:
            amount = db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
            sessions += bool(amount)
            jobs += amount
    return dict(subscriptions=len(rules), active=sum(bool(s['enabled']) for s in rules),
                enabled=cfg['secretary']['enabled'], mail=mail, todo=todo, tasks=tasks, jobs=jobs,
                sessions=sessions, events=events, revision=cfg['revision'])


@contextmanager
def legacy(root):
    """v0.13 的工具队列即使未登录也持有此 SQLite 写租约。缺少该凭据时不猜是否停机。"""
    if root.name != 'data' or not (root.parent / 'main.py').is_file() or os.path.lexists(root / '.managed'):
        raise ValueError('请选择旧版源码工作台的文件夹，不能选择安装版或备份。')
    if not (root / 'config.json').is_file():
        raise ValueError('没有找到旧版 data/config.json，请选择包含 data 的文件夹。')
    plain(root)
    with (exclusive(root) if (root / LOCK).exists() else nullcontext()):
        with legacy_queue(root, required=True):
            yield


def inspect_old(folder, home):
    if not folder.is_absolute() or str(folder).startswith(('\\\\', '//')):
        raise ValueError('请选择本机文件夹。')
    plain(folder)
    root = folder.resolve() / 'data'
    if root.is_relative_to(home) or home.is_relative_to(root):
        raise ValueError('不能把当前工作台或其上级目录作为来源。')
    with legacy(root):
        files = inventory(root)
        revision = fingerprint(files)
        check_idle(root)
        return dict(root=str(root), version=revision, summary=summary(root))


def fingerprint(files):
    return hashlib.sha256(repr(sorted((str(k), v) for k, v in files.items())).encode()).hexdigest()


@contextmanager
def origin_lease(state):
    source = Path(state['legacy'])
    with legacy(source):
        if fingerprint(inventory(source)) != state['legacyVersion']:
            raise ValueError('原工作台已变化。请返回并撤销迁入，再重新选择旧版。')
        check_idle(source)
        yield


def check_origin(state):
    with origin_lease(state):
        pass


def ensure_empty(root, *, live=False):
    info = summary(root, live=live)
    with database(root / 'config.mail.sqlite3', live=live) as db:
        preferences = db.execute('SELECT 1 FROM preferences LIMIT 1').fetchone()
    if (info['revision'] != 1 or info['enabled'] or preferences
            or any(info[k] for k in ('subscriptions', 'jobs', 'events', 'mail', 'tasks'))
            or any((root / path).exists() for path in ('records', 'guides', 'config.models.sqlite3'))):
        raise ValueError('当前工作台已有数据，不能迁入或合并。原文件保持不变。')


def check_idle(root, *, live=False):
    """服务停止后再查一次。队列、委派和确认卡均不得在切换间隙被中断。"""
    with database(root / 'config.journal.sqlite3', live=live) as db:
        if db.execute("SELECT 1 FROM inbox WHERE state='pending' LIMIT 1").fetchone():
            raise ValueError('还有正在投递的事件，请稍后重试。')
        if db.execute("""SELECT 1 FROM receipts WHERE json_extract(detail,'$.status')='unknown'
                         AND COALESCE(json_extract(detail,'$.reviewedAt'),'')='' LIMIT 1""").fetchone():
            raise ValueError('有外部操作的结果待核对，请先查看站内信。')
        # 只考虑当前版本的有效确认卡。换会话、已发新请求或已过期的历史卡不能永久锁住升级。
        pending = dict(db.execute("""SELECT thread,event FROM setup_reviews
                       WHERE state IN ('ready','saving','recheck') AND
                       (revision=(SELECT MAX(revision) FROM versions)
                        OR (state!='saving' AND json_extract(preview,'$.mode')='connect'))"""))
    for path in [root / 'secretary.sqlite3', *root.glob('conversations/*/secretary.sqlite3'),
                 *root.glob('agents/*/secretary.sqlite3')]:
        with database(path, live=live) as db:
            if db.execute("SELECT 1 FROM jobs WHERE status IN ('pending','running','uncertain') LIMIT 1").fetchone():
                raise ValueError('还有排队、执行中或结果待核对的消息，请先在原会话处理。')
            if pending:
                thread = db.execute("SELECT value FROM meta WHERE key='threadId'").fetchone()
                if thread and thread[0] in pending:
                    latest = db.execute("""SELECT id,status FROM jobs WHERE json_extract(event,'$.type')='owner.message'
                                           ORDER BY rowid DESC LIMIT 1""").fetchone()
                    if latest == (pending[thread[0]], 'completed'):
                        raise ValueError('有待确认的配置，请先回到原会话处理。')
    with database(root / 'agents' / 'tasks.sqlite3', live=live) as db:
        if db.execute('''SELECT 1 FROM tasks t LEFT JOIN task_completions c
                         ON t.id=c.task_id AND t.cycle=c.cycle WHERE c.receipt IS NULL LIMIT 1''').fetchone():
            raise ValueError('受托事项仍未确认完成，请先回到原会话核对。')
    validate_history(root, live=live)


def snapshot(source, dest, expected=None):
    """目标始终是新目录。中断仅留下未激活的副本。"""
    files = inventory(source)
    if expected and fingerprint(files) != expected:
        raise ValueError('旧工作台数据已变化，请重新选择并核对。')
    check_idle(source)
    before = summary(source)
    size = sum(v[0] for v in files.values() if v)
    if shutil.disk_usage(dest.parent).free < size + (32 << 20):
        raise ValueError('本机空间不足，尚未切换数据。')
    dest.mkdir(mode=0o700)
    (dest / '.managed').touch(mode=0o600)
    for rel, meta in files.items():
        original, copy = source / rel, dest / rel
        attributes = plain(original)
        if meta is None:
            copy.mkdir(mode=0o700)
            continue
        if original.resolve() != original:
            raise ValueError('迁移时发现路径变化，请核对原目录。')
        with original.open('rb') as inp, copy.open('xb') as out:
            shutil.copyfileobj(inp, out, 1 << 20)
            out.flush()
            if os.name == 'posix':
                os.fchmod(out.fileno(), attributes.st_mode & 0o700)
            os.utime(copy, ns=(attributes.st_atime_ns, attributes.st_mtime_ns))
            os.fsync(out.fileno())
        if digest(original) != digest(copy):
            raise ValueError('副本校验未通过，已保留原目录。')
        if managed_db(rel):
            with database(copy) as db:
                if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise ValueError('数据完整性检查失败，请核对原工作台。')
    if inventory(source) != files or before != summary(dest):
        raise ValueError('数据复制期间有变化，请重新核对。')
    return before
