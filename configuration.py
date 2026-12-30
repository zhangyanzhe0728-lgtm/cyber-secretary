"""页面配置的校验与 JSON 文件保存。"""

from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from datetime import datetime, timezone
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path
import threading
import unicodedata

from desktop.lease import source_lease, plain
from events import EventBus, adapters
from events.routing import Journal, evaluate
from events.registry import ToolRefused, validate_hit_sample
from events.impl.chat import CHAT_SOURCE, CHAT_SUBSCRIPTION, OWNER_MESSAGE, SETUP_TOOLS
from events.impl.voice import validate_subscription as validate_voice_subscription
from events.impl.inbox import INBOX_SOURCE
from events.impl.agent import AGENT_SOURCE
from events.catalog import event_types, validate_conditions, validate_event_handling
from integrations import dingtalk_config, dingtalk_notices, case_tools
from sessions.codex import (PREVIOUS_SECRETARY_INSTRUCTIONS, SECRETARY_INSTRUCTIONS,
                            defaults as secretary_defaults, validate_settings)
from sessions.tool_config import validate_agent_tools, BUILTIN_TOOL_NAMES
from sessions.roles import assigned, profile, profiles, target_for, validate_team


class ConfigurationConflict(ValueError):
    pass


class ConfigurationPending(OSError):
    """配置文件已替换，等待版本库恢复后再领取任务。"""


def validate_config(document: dict) -> dict:
    if not isinstance(document, dict) or set(document) - {'eventHandlingRules','extensions','automationProvider','team'} != {'revision', 'dingtalk', 'sources', 'subscriptions', 'secretary', 'agentTools'}:
        raise ValueError('配置需要 revision、dingtalk、sources、subscriptions、secretary、agentTools，请刷新页面后重试')
    if 'automationProvider' in document:
        from sessions.agent_cli import registered
        from sessions.model_store import valid_id
        if (not valid_id(document['automationProvider']) and
                document['automationProvider'] not in [cli.key for cli in registered() if not cli.text_only]):
            raise ValueError('请选择支持自动任务的助手')
    validate_settings(document['secretary'])
    validate_event_handling(document.get('eventHandlingRules', {}))
    validate_agent_tools(document['agentTools'])
    if set(document['secretary']['availableTools']) - {tool['id'] for tool in document['agentTools']} - BUILTIN_TOOL_NAMES:
        raise ValueError('秘书可用工具引用了不存在的工具，请先移除引用')
    if type(document['revision']) is not int or document['revision'] < 1:
        raise ValueError('配置版本无效')
    sources, subscriptions = document['sources'], document['subscriptions']
    if not isinstance(sources, list) or not isinstance(subscriptions, list):
        raise ValueError('来源和订阅必须为数组')
    accounts = dingtalk_config.validate_accounts(document['dingtalk'])
    source_ids = set()
    builtin = {s['kind']: s for s in (AGENT_SOURCE, INBOX_SOURCE, CHAT_SOURCE)}
    seen_builtin = set()
    for source in sources:
        if not isinstance(source, dict) or set(source) != {'id', 'name', 'kind', 'config'}:
            raise ValueError('来源需要 id、name、kind、config')
        if any(not isinstance(source[key], str) or not source[key].strip() for key in ('id', 'name')):
            raise ValueError('来源 ID 和名称不能为空')
        if source['id'] in source_ids:
            raise ValueError('来源 ID 重复')
        source_ids.add(source['id'])
        if not isinstance(source['kind'], str):
            raise ValueError('来源类型需要字符串')
        if source['kind'] in builtin:
            kind = source['kind']
            if source != {**builtin[kind], 'id': source['id']} or kind in seen_builtin:
                raise ValueError(builtin[kind]['name'] + '是唯一的内置事件源，不能编辑或复制')
            seen_builtin.add(kind)
            continue
        if source['kind'] in adapters.sources:
            adapter = adapters.sources[source['kind']]
            cfg = source['config']
            if (not isinstance(cfg, dict) or not adapter.accepts_fields(cfg)
                    or any(not isinstance(v, str) or not v.strip() or len(v)>500 for v in cfg.values())):
                raise ValueError('请补全来源配置')
            adapter.validate(cfg)
            continue
        if source['kind'] == 'dingtalk':
            dingtalk_config.validate_source(source, document['dingtalk'], accounts)
            continue
        raise ValueError('未知事件源类型')
    known_groups = dingtalk_config.validate_channels(document)
    agent_names = {t['name'] for t in document['agentTools']}
    if AGENT_SOURCE['kind'] not in seen_builtin:
        raise ValueError('必须保留唯一的 Agent 工具事件源')
    if INBOX_SOURCE['kind'] not in seen_builtin:
        raise ValueError('必须保留唯一的站内信事件源')
    if CHAT_SOURCE not in sources or CHAT_SUBSCRIPTION not in subscriptions:
        raise ValueError('必须保留本人对话的内置来源和回复规则')
    bus = EventBus()
    types = {item['type']:item for item in event_types()}
    local_tools = {item['publicName'] for item, _ in adapters.tools.values()}
    local_readers = {item['publicName'] for item, _ in adapters.tools.values()
                     if item.get('readOnlyHint') is True and not item.get('ownerOnly')}
    automatic = {item['publicName'] for item, _ in adapters.tools.values()
                 if item.get('allowSubscriptionApproval') and item.get('subscriptionOnly') and item.get('local')}
    for subscription in subscriptions:
        if not isinstance(subscription, dict) or set(subscription) - {'name','tools','rules','delivery','grants','replyMode','groupTarget','selfTarget','autoTools','noticePerEvent','caseBinding','workflowDefaults'} != {'id', 'enabled', 'match'}:
            raise ValueError('订阅需要 id、enabled、match')
        if 'workflowDefaults' in subscription:
            defaults = subscription['workflowDefaults']
            if ('caseBinding' not in subscription or not isinstance(defaults,dict)
                    or set(defaults) != {'name','rules'} or
                    not all(isinstance(v,str) and re.fullmatch('[0-9a-f]{64}', v) for v in defaults.values())):
                raise ValueError('流程原有名称和规则的摘要无效')
        if type(subscription['enabled']) is not bool:
            raise ValueError('订阅启用状态必须为布尔值')
        match = subscription['match']
        bus.subscribe(subscription['id'], match, lambda event: None)
        if not isinstance(match.get('sourceId'), str) or match['sourceId'] not in source_ids:
            raise ValueError('订阅必须选择有效来源；删除来源前请先删除关联订阅')
        source = next(source for source in sources if source['id'] == match['sourceId'])
        item = types.get(match.get('type')) if isinstance(match.get('type'), str) else None
        if (not item or item['sourceKind'] != source['kind'] or
                any(source['config'].get(key) != value for key, value in item.get('sourceFilter', {}).items())):
            raise ValueError('所选事件源不支持此事件类型')
        validate_conditions(match, item)
        if match['type'] == OWNER_MESSAGE and subscription != CHAT_SUBSCRIPTION:
            raise ValueError('本人对话仅使用内置回复规则，不能额外订阅或授权')
        if item.get('conversationScope'):
            dingtalk_config.validate_scope(subscription, source, item['conversationScope'])
        if not isinstance(subscription.get('name',''), str) or subscription.get('delivery','ask') not in ('internal','ask','origin','group','self'):
            raise ValueError('订阅名称或交付范围无效')
        validate_event_handling({match['type']: subscription.get('rules',[])})
        tools = subscription.get('tools', [])
        grants = subscription.get('grants', [])
        if not isinstance(tools, list) or any(not isinstance(t,str) for t in tools) or not isinstance(grants,list):
            raise ValueError('授权列表无效')
        auto = subscription.get('autoTools', [])
        if (type(subscription.get('noticePerEvent', False)) is not bool or
                subscription.get('noticePerEvent') and (subscription.get('delivery') != 'internal'
                or 'send_inbox_message' not in tools or match['type']=='inbox.responded')):
            raise ValueError('按事件限发一封通知仅适用于内部发送新站内信')
        if (not isinstance(auto, list) or not all(isinstance(t,str) for t in auto)
                or set(auto) - automatic.intersection(tools) or len(set(auto)) != len(auto)
                or (auto and subscription.get('delivery') != 'internal')):
            raise ValueError('只能为内部处理的订阅预授权明确允许的本机工具')
        if match['type'] != OWNER_MESSAGE and set(tools).intersection(SETUP_TOOLS):
            raise ValueError('配置助手工具只能用于内置本人对话')
        if item.get('restricted') and (subscription.get('delivery') != 'internal' or grants):
            raise ValueError('该事件仅限内部处理，不能绑定外发授权')
        if item.get('restricted') and set(tools) - local_tools:
            raise ValueError('该事件只能选择已注册的本机工具')
        validate_voice_subscription(subscription)
        dingtalk_notices.validate(subscription, known_groups, accounts, local_readers, document['agentTools'])
        if grants or 'replyMode' in subscription:
            dingtalk_config.validate_grants(subscription, source, known_groups, accounts, agent_names)
    for subscription in subscriptions:
        case_tools.validate(document, subscription)
    from integrations.external import validate_extensions
    validate_extensions(document.get('extensions',{}))
    validate_team(document)
    json.dumps(document, allow_nan=False)
    return document


def assess_sample(doc, sample):
    """只验证命中的事实是否可能来自该来源，允许其他来源作为反例。"""
    if not isinstance(sample,dict) or not isinstance(sample.get('data'),dict):
        raise ValueError('样本需包含 data 对象')
    if not all(isinstance(sample.get(key), str) and sample[key] for key in ('sourceId', 'type')):
        raise ValueError('样本需提供来源和事件类型')
    trace, matches = evaluate(doc, sample)
    if matches:
        validate_hit_sample(doc, sample)
    return trace, matches


def missing_tools(doc, sub):
    """声明需求不能授予权限。试配只检查装配情况，不调用工具。"""
    missing, unsupported = _tool_gaps(doc, sub)
    return missing | unsupported


def _tool_gaps(doc, sub):
    """分开记录未授权和执行助手无法接收的输出，切换助手时仅检查后者。"""
    from integrations.external import exposed, agent_extensions, local_agent_names
    from sessions.model_store import valid_id
    from sessions.tools import tool_output
    outputs = None
    if valid_id(profile(doc, assigned(doc, sub['id']))['automationProvider']):
        from sessions.model_api import ToolModel
        outputs = ToolModel.output_types
    missing, unsupported = set(), set()

    def check(required, allowed, reachable=True):
        missing.update(required - allowed)
        if reachable and outputs is not None:
            unsupported.update(name for name in required & allowed if tool_output(name) not in outputs)

    available = doc['secretary']['availableTools']
    events = doc['secretary']['mcpServers']['events']
    names = {t['name'] for t in events['tools'] if t['name'] in available and events['enabled']}
    names.update(t['name'] for t in doc['agentTools'] if t['enabled'] and t['id'] in available)
    names.update(t['name'] for t,_ in exposed(doc))
    direct = set(sub.get('tools', [])) | {'get_event_definition'}
    if sub.get('delivery') == 'origin' or sub.get('grants'):
        direct.add('reply_dingtalk_message')
    check(direct, names)
    # 委派只看各自模板的授权。下级工具不必同时授权给秘书，但必须启用且可供上级调用。
    agents = {a['id']: a for a in doc.get('agentTools', [])}
    builtin = {t['name'] for t in events['tools'] if events['enabled']}
    local_names = local_agent_names()
    pending = [(a, a['name'] in names) for a in agents.values() if a['name'] in direct]
    seen = set()
    while pending:
        agent, reachable = pending.pop()
        scope = (agent['id'], reachable)
        if scope in seen:
            continue
        seen.add(scope)
        required = set(agent['availableTools'])
        local = required & local_names
        check(local, {d['name'] for d,_ in agent_extensions(doc, agent['id'], local)}, reachable)
        check(required & BUILTIN_TOOL_NAMES, builtin, reachable)
        for ident in required & agents.keys():
            child = agents[ident]
            if not child['enabled'] or child.get('subscriptionOnly'):
                missing.add(child['name'])
            else:
                check({child['name']}, {child['name']}, reachable)
                pending.append((child, reachable))
    return missing, unsupported


def _check_enabled_outputs(previous, document):
    """只阻止新产生的能力冲突。允许打开旧配置、关闭秘书、暂停或逐项修复。"""
    unchanged = previous['secretary']['enabled'] or not document['secretary']['enabled']
    old = {s['id']: s for s in previous['subscriptions'] if s['enabled']} if unchanged else {}
    for sub in document['subscriptions']:
        if not sub['enabled']:
            continue
        unsupported = _tool_gaps(document, sub)[1]
        if (unsupported and sub['id'] in old and assigned(previous, sub['id']) == assigned(document, sub['id'])
                and profile(previous, assigned(previous, sub['id']))['automationProvider']
                == profile(document, assigned(document, sub['id']))['automationProvider']):
            unsupported -= _tool_gaps(previous, old[sub['id']])[1]
        if unsupported:
            tools = '、'.join(sorted(unsupported))
            raise ConfigurationConflict(f"订阅「{sub.get('name') or sub['id']}」需要 {tools}。"
                                        "当前自动任务助手不支持该工具的返回类型，请更换执行助手或暂停该订阅。")


def manual_name(name):
    return unicodedata.normalize('NFKC', name).strip().casefold()


def check_manual_changes(previous, document, config=None):
    """手动提交按名称选入口。阻止新建或改名引入歧义，旧配置仍能打开、暂停和修复。"""
    old = {s['id']:s['name'] for s in previous['sources'] if s['kind'] == 'manual'}
    used, changed = set(), set()
    for source in document['sources']:
        if source['kind'] != 'manual':
            continue
        key = manual_name(source['name'])
        if old.get(source['id']) != source['name']:
            changed.add(key)
        if key in used and key in changed:
            raise ToolRefused('已有手动入口使用此名称，请先核对原订阅，未创建第二个入口。')
        used.add(key)
    if changed:
        from integrations.workflows import check_previous_entries
        check_previous_entries(config, old, {s['id']:s['name'] for s in document['sources'] if s['kind']=='manual'})


def check_schedule_changes(previous, document):
    """只在创建、改期或新增启用范围时检查时效。历史单次计划仍可读取、停用。"""
    old = {source['id']: source for source in previous['sources']}
    enabled = {(s['id'], s['match']['sourceId']) for s in previous['subscriptions'] if s['enabled']}
    activated = {s['match']['sourceId'] for s in document['subscriptions'] if s['enabled']
                 and (s['id'], s['match']['sourceId']) not in enabled}
    now = datetime.now(timezone.utc)
    for source in document['sources']:
        adapter = adapters.sources.get(source['kind'])
        if not adapter or not adapter.one_shot_at:
            continue
        sid, cfg = source['id'], source['config']
        prior = old.get(sid)
        if (prior and prior['kind'] == source['kind'] and prior['config'] == cfg
                and sid not in activated):
            continue
        slot = adapter.one_shot_at(cfg)
        if slot and slot <= now:
            raise ValueError(f"「{source['name']}」的时间已到，请改为未来的时间并重新试配")
    return now.timestamp()


def initial_config():
    return {'revision': 1, 'dingtalk': {'global': {'reconnectSeconds': 5}, 'accounts': []},
            'sources': deepcopy([AGENT_SOURCE, INBOX_SOURCE, CHAT_SOURCE]),
            'subscriptions': [deepcopy(CHAT_SUBSCRIPTION)],
            'secretary': secretary_defaults(), 'agentTools': [], 'extensions': {'local': [], 'mcp': []}}


class ConfigStore:
    """保存前校验，原子替换文件，并防止旧页面覆盖新配置。"""

    def __init__(self, path: Path, *, leased=False):
        if os.path.lexists(path):
            plain(path)
        self.path = path.resolve()
        if not leased and os.path.lexists(self.path.parent / '.managed'):
            raise ValueError('该数据目录由安装版管理，请通过原工作台操作。')
        self.lock = threading.RLock()
        self._mail_lock = threading.RLock()
        self._pending_version = None
        # 运行服务持有整段生命周期的目录锁，单独调用时只在打开和写入期间持锁。
        self.queue_leases = {}
        self._leased = True
        with nullcontext() if leased else source_lease(self.path.parent):
            # 配置工具可以在同一目录离线试读多个版本。只有运行服务会接管共用的任务和会话库。
            if leased and not os.path.lexists(self.path.with_suffix('.journal.sqlite3')):
                from desktop.storage import check_new_config
                check_new_config(self.path)
            self._load()
        self._leased = leased

    def _load(self):
        ledger = self.path.with_suffix('.journal.sqlite3')
        if not self.path.exists():
            if os.path.lexists(ledger):
                raise ValueError('原配置缺失，已保留原事件库，请恢复完整配置')
            self.path.parent.mkdir(parents=True, exist_ok=True)
            initial = initial_config()
            with self.path.open('x', encoding='utf-8') as output:
                json.dump(initial, output, ensure_ascii=False, indent=2)
        raw = self.path.read_bytes()
        self._disk_version = sha256(raw).digest()
        document = json.loads(raw.decode('utf-8'))
        if isinstance(document, dict) and 'team' in document:
            from desktop.storage import database
            if not ledger.exists():
                raise ValueError('分工记录与原事件库不完整，请恢复完整工作台')
            with database(ledger, live=True) as db:
                if not db.execute('SELECT 1 FROM versions LIMIT 1').fetchone():
                    raise ValueError('原事件库缺少版本记录，请恢复完整工作台')
        self.journal = Journal(ledger)
        with self.journal.db() as db:
            last = db.execute('SELECT revision, document FROM versions ORDER BY revision DESC LIMIT 1').fetchone()
        if last and isinstance(document, dict):
            previous = json.loads(last['document'])
            if ('team' in previous or 'team' in document) and previous != document:
                # 文件原子替换和版本落库之间可能退出，只允许恢复连续的下一版。
                if (document.get('revision') != last['revision'] + 1
                        or not {r['id'] for r in profiles(previous)} <= {r['id'] for r in profiles(document)}
                        or 'team' in previous and 'team' not in document):
                    raise ValueError('配置和分工记录不一致，不能覆盖旧队列或自动重建')
        from integrations.shared_records import SCHEMA
        with self.journal.db() as db:
            db.execute(SCHEMA)
        self.journal.needs_binding = case_tools.needs_binding
        self.journal.continuation = lambda event, doc, matched: self.mailbox.continuation(event, doc, matched)
        self.journal.case_keys = lambda event, doc, matched: self.mailbox.case_keys(event, doc, matched)
        self.journal.current = self.published_snapshot
        from integrations.chat_setup import SetupReviews
        self.setup = SetupReviews(self)
        # 只升级内置项和完全相同的旧默认指令。保留自定义内容和历史版本，不更改启用状态。
        upgrade = (isinstance(document, dict) and isinstance(document.get('sources'), list)
                   and isinstance(document.get('subscriptions'), list)
                   and all(isinstance(s, dict) and s.get('kind') != CHAT_SOURCE['kind'] for s in document['sources']))
        legacy = dict(CHAT_SUBSCRIPTION, tools=[])
        old_chat = (isinstance(document, dict) and isinstance(document.get('subscriptions'), list)
                    and legacy in document['subscriptions'] and CHAT_SOURCE in document.get('sources', []))
        old_prompt = (isinstance(document, dict) and isinstance(document.get('secretary'), dict)
                      and document['secretary'].get('developerInstructions') == PREVIOUS_SECRETARY_INSTRUCTIONS)
        if upgrade or old_chat or old_prompt:
            previous = deepcopy(document)
            if old_prompt:
                document['secretary']['developerInstructions'] = SECRETARY_INSTRUCTIONS
            if upgrade:
                document['sources'].append(deepcopy(CHAT_SOURCE))
                document['subscriptions'].append(deepcopy(CHAT_SUBSCRIPTION))
            elif old_chat:
                document['subscriptions'][document['subscriptions'].index(legacy)] = deepcopy(CHAT_SUBSCRIPTION)
        self._document = validate_config(document)
        self.agent_source_id = next(source['id'] for source in document['sources']
                                    if source['kind'] == AGENT_SOURCE['kind'])
        self.inbox_source_id = next(source['id'] for source in document['sources']
                                    if source['kind'] == INBOX_SOURCE['kind'])
        if upgrade or old_chat or old_prompt:
            self.journal.remember(previous)
            self.save(document)
        else:
            self.journal.remember(document, effective_at=self.path.stat().st_mtime)

    @property
    def mailbox(self):
        from inbox.service import Mailbox
        with self._mail_lock:
            if not hasattr(self, '_mailbox'):
                self._mailbox = Mailbox(self)
            return self._mailbox

    @property
    def secretary_enabled(self) -> bool:
        # save 在写入成功后整体替换快照。出站前只取这个开关，避免等待配置锁或复制整份配置。
        return self._pending_version is None and self._document['secretary']['enabled']

    @property
    def published_revision(self):
        """纯查询不触发配置写入恢复。遇到未提交的版本，留待工作台重新核对。"""
        with self.lock:
            if self._pending_version is not None:
                raise ConfigurationPending('配置版本尚未写入，等待重试')
            return self._document['revision']

    def published_snapshot(self):
        """核对界面上的有效请求，不重试任何待保存版本。"""
        with self.lock:
            if self._pending_version is not None:
                raise ConfigurationPending('配置版本尚未写入，等待重试')
            return deepcopy(self._document)

    def _finish_version(self, published=None):
        """文件已替换时，先补齐同一版本及采集起点，才能读取、接收事件或继续保存。"""
        version = published or self._pending_version
        if version is not None:
            document, effective_at = version
            try:
                self.journal.remember(document, previous=self._document, effective_at=effective_at)
            except (OSError, sqlite3.Error):
                self._pending_version = version
                raise
            self._document = document
            self._pending_version = None

    def read(self) -> dict:
        with self.lock:
            if self._pending_version is not None:
                try:
                    self._finish_version()
                except (OSError, sqlite3.Error) as exc:
                    # 与会话库写失败区分。各读取方都不能按尚未提交或已撤销的授权工作。
                    raise ConfigurationPending('配置版本尚未写入，等待重试') from exc
            return deepcopy(self._document)

    def save(self, document: dict, *, team_change=False) -> dict:
        document = deepcopy(document)
        with self.lock, (nullcontext() if self._leased else source_lease(self.path.parent, owned=self.queue_leases)):
            plain(self.path)
            if sha256(self.path.read_bytes()).digest() != self._disk_version:
                raise ConfigurationConflict('配置文件已被其他工作台修改，请重新打开后再编辑')
            self._finish_version()
            if isinstance(document, dict) and not team_change:
                if ('team' in document) != ('team' in self._document) or document.get('team') != self._document.get('team'):
                    raise ConfigurationConflict('秘书分工已变化，请刷新后从分工设置操作')
                if 'team' in document and isinstance(document.get('subscriptions'), list):
                    team = document['team']
                    team['roles'][0]['automationProvider'] = document.get('automationProvider', 'codex')
                    live = [s.get('id') for s in document['subscriptions'] if isinstance(s, dict)]
                    team['assignments'] = {s: r for s, r in team['assignments'].items() if s in live}
            validate_config(document)
            if team_change and not {r['id'] for r in profiles(self._document)} <= {r['id'] for r in profiles(document)}:
                raise ConfigurationConflict('不能删除已有秘书或丢弃历史')
            from sessions.model_store import valid_id
            old = {r['id']: r['automationProvider'] for r in profiles(self._document)}
            for role in profiles(document):
                provider = role['automationProvider']
                if (valid_id(provider) and provider != old.get(role['id'])
                        and target_for(role['id'], provider) not in self.journal.secretary_targets):
                    raise ConfigurationConflict('请先在工作台验证模型的工具调用能力')
            if document['revision'] != self._document['revision']:
                raise ConfigurationConflict('配置已被其他页面修改，请重新加载后再编辑')
            if any(valid_id(role['automationProvider']) for role in profiles(document)):
                _check_enabled_outputs(self._document, document)
            if not any(source['kind'] == AGENT_SOURCE['kind'] and source['id'] == self.agent_source_id
                       for source in document['sources']):
                raise ValueError('不能修改内置事件源 ID')
            if not any(s['kind'] == INBOX_SOURCE['kind'] and s['id'] == self.inbox_source_id
                       for s in document['sources']):
                raise ValueError('不能修改内置事件源 ID')
            check_manual_changes(self._document, document, self)
            effective_at = check_schedule_changes(self._document, document)
            document['revision'] += 1
            raw = (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
            fd, name = tempfile.mkstemp(dir=self.path.parent, prefix='.config-', suffix='.tmp')
            temporary = Path(name)
            try:
                with os.fdopen(fd, 'wb') as output:
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self.path)
                self._disk_version = sha256(raw).digest()
            finally:
                temporary.unlink(missing_ok=True)
            self._finish_version((document, effective_at))
            return deepcopy(document)
