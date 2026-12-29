"""模型连接与本机每日计数。SQLite 只记录非敏感元数据，密钥单独保管。"""
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256
import json
import re
import secrets
import sqlite3
import sys
import threading
from urllib.parse import urlsplit

from .agent_cli import ConnectionIssue


PRESETS = {
    'deepseek': dict(name='DeepSeek', base='https://api.deepseek.com',
                     models=['deepseek-flash', 'deepseek-v4-pro']),
    'bailian': dict(name='阿里云百炼 · 北京', base='https://dashscope.aliyuncs.com/compatible-mode/v1',
                    models=['qwen-plus', 'qwen-flash']),
    'custom': dict(name='自定义（OpenAI 兼容）', base='', models=[]),
}
DEFAULT_LIMIT = 100


def valid_id(key, text=False):
    return isinstance(key, str) and bool(re.fullmatch(('text_' if text else 'api_') + '[a-f0-9]{24}', key))


def check_limit(value):
    if type(value) is not int or not 3 <= value <= 10000:
        raise ValueError('每日请求上限请填写 3 到 10000 之间的整数')
    return value


def check_secret(value):
    if not isinstance(value, str) or not re.fullmatch(r'[^"\\]{6,1024}', value) or not re.fullmatch('[!-~]+', value):
        raise ValueError('请检查 API Key 是否完整，不能包含空格或换行')
    return value


@dataclass(frozen=True)
class Endpoint:
    service: str
    base: str
    model: str

    def __post_init__(self):
        if not isinstance(self.service, str) or self.service not in PRESETS:
            raise ValueError('请选择模型服务')
        preset = PRESETS[self.service]
        if not isinstance(self.model, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}', self.model):
            raise ValueError('请填写服务商提供的模型 ID')
        if self.service != 'custom' and (self.base != preset['base'] or self.model not in preset['models']):
            raise ValueError('预设服务地址或模型不匹配，请切换到自定义')
        # 不允许 URL 携带凭据、参数或片段。明文只支持本机回环，便于自建模型。
        try:
            if (not isinstance(self.base, str) or len(self.base) > 512 or
                    not re.fullmatch(r'https?://[a-zA-Z0-9.\-:\[\]]+(?:/[a-zA-Z0-9._~-]+)*', self.base)):
                raise ValueError
            url = urlsplit(self.base)
            if (not url.hostname or url.port == 0 or url.netloc.endswith(':') or
                    any(segment in ('.', '..') for segment in url.path.split('/')) or
                    (url.scheme != 'https' and url.hostname not in ('127.0.0.1', '::1'))):
                raise ValueError
        except ValueError:
            raise ValueError('请填写 HTTPS 基础地址，不含密钥、查询参数或结尾斜线。本机可用 http://127.0.0.1') from None
        if self.base.endswith('/chat/completions'):
            raise ValueError('基础地址请去掉末尾的 /chat/completions')

    @property
    def name(self):
        return self.model if self.service == 'custom' else PRESETS[self.service]['name'].split(' · ')[0]

    def target(self, key, slot=1):
        # 密钥与原来的服务、模型及连接绑定。单独修改本机元数据不会把旧密钥发往其他地址。
        value = json.dumps(asdict(self), sort_keys=True).encode()
        target = 'CyberSecretary.Model.' + key + '.' + sha256(value).hexdigest()[:24]
        return target if slot == 1 else f'{target}.v{slot}'


class SystemVault:
    """显式选择系统后端。没有系统支持、被拒绝或钥匙串锁定时不退回文件。"""
    @staticmethod
    def _access(target, action, secret=None):
        try:
            if sys.platform == 'win32':
                import win32cred as win
                import pywintypes
                if action == 'read':
                    return check_secret(win.CredRead(target, win.CRED_TYPE_GENERIC)['CredentialBlob'].decode('utf-16-le'))
                if action == 'write':
                    return win.CredWrite(dict(TargetName=target, Type=win.CRED_TYPE_GENERIC,
                                              UserName='cyber-secretary', CredentialBlob=secret,
                                              Persist=win.CRED_PERSIST_LOCAL_MACHINE))
                try:
                    return win.CredDelete(target, win.CRED_TYPE_GENERIC)
                except pywintypes.error as exc:
                    if exc.winerror != 1168:  # 系统中已无此项。
                        raise
                    return
            if sys.platform == 'darwin':
                from keyring.backends.macOS import Keyring
                store = Keyring()
                if action == 'read':
                    return check_secret(store.get_password(target, 'cyber-secretary'))
                if action == 'write':
                    return store.set_password(target, 'cyber-secretary', secret)
                if store.get_password(target, 'cyber-secretary') is not None:
                    store.delete_password(target, 'cyber-secretary')
                return
        except Exception:
            pass
        raise ConnectionIssue('keyRequired')

    def read(self, target):
        return self._access(target, 'read')

    def write(self, target, secret):
        self._access(target, 'write', check_secret(secret))

    def forget(self, target):
        self._access(target, 'delete')


class ModelStore:
    def __init__(self, path, vault=None):
        self.path = path
        self.vault = vault or SystemVault()
        self._initialized = False
        self._credentials = defaultdict(threading.Lock)

    @contextmanager
    def db(self, *, write=False):
        db = sqlite3.connect(self.path)
        try:
            with db:
                initialize = not self._initialized
                if write or initialize:
                    db.execute('BEGIN IMMEDIATE')
                if initialize:
                    db.execute('''CREATE TABLE IF NOT EXISTS profiles (
                        id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, ready INTEGER NOT NULL,
                        version INTEGER NOT NULL, slot INTEGER DEFAULT 1)''')
                    columns = {row[1] for row in db.execute('PRAGMA table_info(profiles)')}
                    if 'slot' not in columns:
                        db.execute('ALTER TABLE profiles ADD COLUMN slot INTEGER DEFAULT 1')
                    if 'credential_id' not in columns:
                        db.execute('ALTER TABLE profiles ADD COLUMN credential_id TEXT')
                        db.execute('UPDATE profiles SET credential_id=id')
                    if 'creating_queue' not in columns:
                        db.execute('ALTER TABLE profiles ADD COLUMN creating_queue INTEGER NOT NULL DEFAULT 0')
                    db.execute('CREATE TABLE IF NOT EXISTS retired (target TEXT PRIMARY KEY)')
                    db.execute('CREATE TABLE IF NOT EXISTS daily (day TEXT PRIMARY KEY, used INTEGER NOT NULL)')
                    db.execute('CREATE TABLE IF NOT EXISTS limits (id INTEGER PRIMARY KEY, cap INTEGER NOT NULL)')
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage'").fetchone():
                        db.execute('INSERT OR IGNORE INTO daily SELECT day,used FROM usage')
                        db.execute('INSERT OR IGNORE INTO limits SELECT id,cap FROM usage')
                        db.execute('DROP TABLE usage')
                    db.execute('INSERT OR IGNORE INTO limits VALUES(1,?)', (DEFAULT_LIMIT,))
                yield db
            self._initialized = True
        finally:
            db.close()

    @staticmethod
    def today():
        return date.today().isoformat()

    def profiles(self):
        if not self.path.exists():
            return {}
        with self.db(write=True) as db:
            return {key: Endpoint(**json.loads(value)) for key, value in
                    db.execute('SELECT id,endpoint FROM profiles ORDER BY rowid')}

    def inherit(self):
        """只在首次迁入的副本执行。已有槽位只读，不复制密钥，也不接管旧版的删除队列。"""
        if self.path.exists():
            with self.db(write=True) as db:
                db.execute('UPDATE profiles SET credential_id=NULL')
                db.execute('DELETE FROM retired')

    def preparing(self, key):
        with self.db() as db:
            return bool(db.execute('SELECT 1 FROM profiles WHERE id=? AND creating_queue=1', (key,)).fetchone())

    def queue_ready(self, key):
        # 首次建库成功、尚未对外发布会话时持久化。只允许恢复从未接过任务的空队列。
        with self.db(write=True) as db:
            db.execute('UPDATE profiles SET creating_queue=0 WHERE id=? AND creating_queue=1', (key,))

    def usage(self, db=None):
        if db is None:
            if not self.path.exists():
                return dict(day=self.today(), used=0, limit=DEFAULT_LIMIT)
            with self.db() as handle:
                return self.usage(handle)
        today = self.today()
        used, cap = db.execute('''SELECT COALESCE(daily.used,0),limits.cap FROM limits
                                  LEFT JOIN daily ON daily.day=? WHERE limits.id=1''', (today,)).fetchone()
        return dict(day=today, used=used, limit=cap)

    def snapshot(self):
        """列表只读一次账本。不触碰系统凭据，也不逐个打开连接库。"""
        if not self.path.exists():
            return self.usage(), {}
        with self.db() as db:
            usage = self.usage(db)
            return usage, {key: dict(usage, ready=bool(ready), version=version,
                                     **({'inherited': True} if inherited else {}))
                           for key, ready, version, inherited in db.execute(
                               'SELECT id,ready,version,credential_id IS NULL AND slot IS NOT NULL FROM profiles')}

    def status(self, key):
        with self.db() as db:
            # 出站前只取一个快照。分两次查询会让等待读取用量的请求沿用已撤销的凭据版本。
            day = self.today()
            ready, version, used, cap = db.execute(
                '''SELECT p.ready,p.version,COALESCE(d.used,0),l.cap FROM profiles p
                   JOIN limits l ON l.id=1 LEFT JOIN daily d ON d.day=? WHERE p.id=?''',
                (day, key)).fetchone()
            return dict(day=day, used=used, limit=cap, ready=bool(ready), version=version)

    def reserve(self, key=None, version=None, cap=None):
        # 所有连接、测试和并行子任务使用同一账本。出站之前扣一次，失败也不退回。
        with self.db(write=True) as db:
            if key and not db.execute('SELECT 1 FROM profiles WHERE id=? AND ready=1 AND version=?',
                                      (key, version)).fetchone():
                raise ConnectionIssue('keyRequired')
            usage = self.usage(db)
            if usage['used'] >= min(usage['limit'], cap or usage['limit']):
                raise ConnectionIssue('modelLimit')
            db.execute('''INSERT INTO daily VALUES(?,1) ON CONFLICT(day)
                          DO UPDATE SET used=used+1''', (usage['day'],))

    def set_limit(self, limit, previous):
        with self.db(write=True) as db:
            if not db.execute('UPDATE limits SET cap=? WHERE id=1 AND cap=?',
                              (check_limit(limit), check_limit(previous))).rowcount:
                raise ValueError('上限已变化，请刷新后重新核对')
            return self.usage(db)

    @staticmethod
    def _capacity(db, replace):
        count, = db.execute('SELECT count(*) FROM profiles WHERE ready=1 AND id<>?', (replace,)).fetchone()
        if count >= 12:
            raise ValueError('最多可用 12 个模型连接，请先移除闲置连接的密钥以释放名额')

    def check_capacity(self, replace=''):
        if self.path.exists():
            with self.db() as db:
                self._capacity(db, replace)

    def read_key(self, endpoint, key, version):
        with self._credentials[key]:
            with self.db() as db:
                row = db.execute('SELECT slot,credential_id FROM profiles WHERE id=? AND ready=1 AND version=?',
                                 (key, version)).fetchone()
            if not row or row[0] is None:
                raise ConnectionIssue('keyRequired')
            return self.vault.read(endpoint.target(row[1] or key, row[0]))

    @contextmanager
    def _edit(self, key):
        # 跨进程串行化系统凭据变更。即使钥匙串等待确认，事件、日用量及其他连接的读取也不被锁住。
        with self._credentials[key], closing(sqlite3.connect(self.path.with_suffix('.credentials.lock'), timeout=0)) as lease:
            try:
                lease.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError:
                raise ValueError('其他连接正在更新密钥，请稍后重试') from None
            yield

    def _cleanup(self, required=''):
        # 只在用户显式操作凭据时清理。中途退出、系统拒绝、删除回执丢失都可在下次继续。
        failed = False
        try:
            with self.db() as db:
                targets = list(db.execute('SELECT target FROM retired'))
            for (target,) in targets:
                if not re.fullmatch(r'CyberSecretary\.Model\.(?:api|text)_[a-f0-9]{24}\.[a-f0-9]{24}(?:\.v[0-9]+)?', target):
                    continue
                try:
                    self.vault.forget(target)
                except ConnectionIssue:
                    failed |= bool(required and target.startswith('CyberSecretary.Model.' + required + '.'))
                    continue
                with self.db(write=True) as db:
                    db.execute('DELETE FROM retired WHERE target=?', (target,))
        except sqlite3.Error:
            failed = bool(required)
        if failed:
            raise ValueError('连接已暂停，系统凭据未确认移除，请检查系统凭据库后再试')

    def save(self, endpoint, secret, text_only, limit, previous, *, replace='', version=None):
        key = replace or ('text_' if text_only else 'api_') + secrets.token_hex(12)
        if not valid_id(key, text_only):
            raise ValueError('原连接能力已变化，请新建连接')
        value = json.dumps(asdict(endpoint), sort_keys=True)
        check_limit(limit)
        check_secret(secret)

        def validate(db):
            if self.usage(db)['limit'] != check_limit(previous):
                raise ValueError('上限已变化，请刷新后重新核对')
            self._capacity(db, replace)
            if replace:
                row = db.execute('SELECT slot,credential_id FROM profiles WHERE id=? AND endpoint=? AND version=?',
                                 (key, value, version)).fetchone()
                if not row:
                    raise ValueError('连接已变化，更新密钥时不能更换服务或模型')
                return row
            if db.execute('SELECT 1 FROM profiles WHERE id=?', (key,)).fetchone():
                raise ValueError('连接标识已存在，请重新检测')
            return None, key

        with self._edit(key):
            with self.db(write=True) as db:
                _, original = validate(db)
                slot = version + 1 if replace else 1
                # 同一条会话保留原 provider 标识，首次更新继承的密钥时另取随机凭据标识。
                owner = original or ('text_' if text_only else 'api_') + secrets.token_hex(12)
                target = endpoint.target(owner, slot)
                # 落盘登记后才写凭据。提交前退出时，旧版本仍然指向原槽位。
                db.execute('INSERT OR IGNORE INTO retired VALUES(?)', (target,))
            try:
                self.vault.write(target, secret)
                with self.db(write=True) as db:
                    old_slot, original = validate(db)
                    if replace:
                        db.execute('UPDATE profiles SET ready=1,version=version+1,slot=?,credential_id=? WHERE id=?',
                                   (slot, owner, key))
                        if old_slot is not None and original:
                            db.execute('INSERT OR IGNORE INTO retired VALUES(?)', (endpoint.target(original, old_slot),))
                    else:
                        db.execute('INSERT INTO profiles(id,endpoint,ready,version,credential_id,creating_queue) VALUES(?,?,1,1,?,1)',
                                   (key, value, owner))
                    db.execute('DELETE FROM retired WHERE target=?', (target,))
                    db.execute('UPDATE limits SET cap=? WHERE id=1', (limit,))
            finally:
                self._cleanup()
        return key

    def unavailable(self, key, version, forget=None):
        if not forget:
            # 鉴权失败只停用，保留原槽位以便本人稍后更新或移除。
            with self.db(write=True) as db:
                db.execute('UPDATE profiles SET ready=0,version=version+1 WHERE id=? AND version=?',
                           (key, version))
            return
        with self._edit(key):
            with self.db(write=True) as db:
                row = db.execute('SELECT slot,credential_id FROM profiles WHERE id=? AND version=?', (key, version)).fetchone()
                if not row:
                    raise ValueError('该连接已变化，请重新核对')
                if row[0] is not None and row[1]:
                    db.execute('INSERT OR IGNORE INTO retired VALUES(?)', (forget.target(row[1], row[0]),))
                db.execute('UPDATE profiles SET ready=0,version=version+1,slot=NULL WHERE id=?', (key,))
            self._cleanup(required=row[1] or key)
