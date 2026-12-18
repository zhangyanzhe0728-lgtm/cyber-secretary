"""钉钉接入的账号、会话、回复授权校验。仅检查配置，不连接 CLI。"""

from events import EventBus
from events.impl.dingtalk import DingTalkAccount, DingTalkSource
from .dingtalk import DingTalkReceiver


def validate_accounts(dingtalk):
    if not isinstance(dingtalk, dict) or set(dingtalk) != {'global', 'accounts'}:
        raise ValueError('钉钉配置需要 global 和 accounts')
    global_config = dingtalk['global']
    if not isinstance(global_config, dict) or set(global_config) != {'reconnectSeconds'}:
        raise ValueError('钉钉全局配置需要 reconnectSeconds')
    interval = global_config['reconnectSeconds']
    if type(interval) not in (int, float) or not 1 <= interval <= 300:
        raise ValueError('重连间隔必须在 1–300 秒之间')
    if not isinstance(dingtalk['accounts'], list):
        raise ValueError('钉钉账号必须为数组')
    accounts = {}
    for entry in dingtalk['accounts']:
        if not isinstance(entry, dict) or set(entry) != {'id', 'name', 'profile'}:
            raise ValueError('账号需要 id、name、profile')
        if any(not isinstance(value, str) or not value.strip() for value in entry.values()):
            raise ValueError('账号 ID、名称和 Profile 不能为空')
        if entry['id'] in accounts:
            raise ValueError('账号 ID 重复')
        accounts[entry['id']] = DingTalkAccount(**entry)
    return accounts


def validate_source(source, settings, accounts):
    global_config = settings['global']
    config = source['config']
    if not isinstance(config, dict) or set(config) != {'accountId', 'conversations'}:
        raise ValueError('钉钉来源包含不支持的配置字段')
    if not isinstance(config.get('accountId'), str) or config['accountId'] not in accounts:
        raise ValueError('聊天必须选择有效账号；删除账号前请先删除关联聊天来源')
    if not isinstance(config['conversations'], list) or not config['conversations']:
        raise ValueError('请至少选择一个聊天会话')
    conversation_ids = set()
    for conversation in config['conversations']:
        DingTalkReceiver(DingTalkSource(id=source['id'], name=source['name'], config=config),
                         EventBus(), accounts[config['accountId']], global_config, conversation)
        if conversation['id'] in conversation_ids:
            raise ValueError('同一来源不能重复选择会话')
        conversation_ids.add(conversation['id'])


def validate_channels(document):
    sources = document['sources']
    known_groups = {(s['id'], s['config']['accountId'], c['id']) for s in sources if s['kind'] == 'dingtalk'
                    for c in s['config']['conversations'] if c['type'] == 'group'}
    return known_groups


def validate_scope(subscription, source, scope):
    if not any(c['type'] == scope and not c.get('onlyAtMe')
               for c in source['config']['conversations']):
        raise ValueError('消息表情回应需要选择可接收群消息的群聊，不能选择单聊或仅 @我')
    if subscription.get('delivery') == 'origin' or subscription.get('grants'):
        raise ValueError('表情回应不继承原群预授权，请选择按次确认或仅内部处理')


def validate_grants(subscription, source, groups, accounts, agent_tools):
    tools = subscription.get('tools', [])
    grants = subscription.get('grants', [])
    if subscription.get('replyMode', 'parts') not in ('single', 'parts'):
        raise ValueError('原群回复方式无效')
    for grant in grants:
        if (not isinstance(grant, dict) or set(grant) != {'accountId','conversationId','tool','profile'}
                or not all(isinstance(value, str) and value for value in grant.values())
                or subscription.get('delivery') not in ('origin', 'ask')
                or (source['id'],grant['accountId'],grant['conversationId']) not in groups
                or accounts[grant['accountId']].profile != grant['profile']
                or grant['tool'] not in tools or grant['tool'] not in agent_tools):
            raise ValueError('请先撤销已变更的原群或工具授权')
