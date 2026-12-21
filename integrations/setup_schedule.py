"""把简短的定时请求展开成普通来源、订阅和试配样本。没有独立的调度或发送通道。"""
from copy import deepcopy
from datetime import datetime, timezone
from functools import cache
from hashlib import sha256
from importlib.resources import files
import json
from pathlib import Path
import re
import unicodedata

from events import adapters
from events.impl import feeds

INBOX = 'send_inbox_message'
TEMPLATE = Path(__file__).resolve().parents[1] / 'guides' / 'templates' / 'reminder.json'
SCHEDULE_SCHEMA = dict(type='object', additionalProperties=False, required=['title', 'time', 'zone'],
    properties=dict(
        title=dict(type='string', description='仅提醒本人，写明具体事项，不含时间和指令，最多 120 字'),
        date=dict(type='string', description='一次性指定 YYYY-MM-DD，与 days 二选一'),
        days=dict(type='string', description='每周重复用 1 至 7 表示周一至周日，多个用逗号分隔'),
        time=dict(type='string', description='当地时间 HH:MM'), zone=dict(type='string', description='IANA 时区'),
        missed=dict(type='string', enum=['latest', 'skip'], description='工作台错过时补最近一次或跳过'),
        subscriptionId=dict(type='string', description='仅在修改已有提醒时传入原订阅 ID'),
        autoInbox=dict(type='boolean', description='自动写本人站内信。修改时默认沿用原授权')))


def _key(title):
    return ' '.join(unicodedata.normalize('NFKC', title).casefold().split())


def _settings(values):
    result = {k:v for k,v in values.items() if k not in ('title', 'subscriptionId', 'autoInbox')}
    result.setdefault('missed', 'latest' if 'date' in result else 'skip')
    if (not adapters.sources['timer'].accepts_fields(result)
            or not all(isinstance(v, str) and 0 < len(v) <= 500 for v in result.values())
            or not re.fullmatch('[0-9]{2}:[0-9]{2}', result['time'])):
        raise ValueError('请提供时间 HH:MM、时区，以及单次日期或重复星期，两者只填一项')
    feeds.validate_timer(result)
    if 'days' in result:
        result['days'] = ','.join(sorted(set(result['days'].split(','))))
    return result


@cache
def _zone_links():
    """只合并时区数据库声明的等价名称，不能用今天的偏移量判断夏令时。"""
    try:
        text = (files('tzdata.zoneinfo') / 'tzdata.zi').read_text('utf-8')
    except (ImportError, OSError):
        return {}
    links = {}
    for line in text.splitlines():
        if line.startswith(('L ', 'Link ')):
            _, target, name, *_ = line.split()
            links[name] = target
    return links


def _next_weekdays(cfg, now):
    # 分星期比较各自下一次真实时刻。两个时区当前重合，不代表全年都相同。
    slots = (feeds.next_tick(dict(cfg, days=day), now) for day in set(cfg['days'].split(',')))
    return {datetime.fromisoformat(slot).timestamp() for slot in slots if slot}


def _same_time(first, second):
    if 'date' in first and 'date' in second:
        return feeds.once_slot(first).timestamp() == feeds.once_slot(second).timestamp()
    if 'date' in first or 'date' in second:
        once, weekly = (first, second) if 'date' in first else (second, first)
        slot = feeds.once_slot(once)
        if slot > datetime.now(timezone.utc):
            overlap = feeds.weekly_slot(weekly, slot)
            if overlap and overlap.timestamp() == slot.timestamp():
                raise ValueError('该时刻已有同一事项的提醒，单次与每周计划重合，请核对原提醒')
        return False
    zones = _zone_links()
    if zones.get(first['zone'], first['zone']) != zones.get(second['zone'], second['zone']):
        now = datetime.now(timezone.utc)
        if _next_weekdays(first, now) & _next_weekdays(second, now):
            raise ValueError('同一事项在两个时区的下次提醒重合，请核对原计划的星期和时区')
        return False
    if first['time'].zfill(5) != second['time'].zfill(5):
        return False
    left, right = set(first['days'].split(',')), set(second['days'].split(','))
    if left != right and left & right:
        raise ValueError('已有相同时刻的提醒覆盖部分星期，请修改原提醒或只选未设置的星期')
    return left == right


def _original(doc, sub, source):
    """只调整独立、内部、单用途的计划，绝不改写已有规则或其他订阅的来源。"""
    if (not source or source['kind'] != 'timer' or not source['id'].startswith('schedule-')
            or sub['id'] != 'notify-' + source['id'] or sub.get('name') != source['name']
            or sub['match'] != dict(sourceId=source['id'], type='timer.tick')
            or sub.get('delivery') != 'internal' or sub.get('tools') != [INBOX]
            or sub.get('grants') or set(sub) - {'id','name','enabled','match','delivery','tools',
                                                'autoTools','rules','grants','noticePerEvent'}
            or sum(s['match']['sourceId']==source['id'] for s in doc['subscriptions']) != 1):
        raise ValueError('已有计划有其他规则或共用来源，请核对原订阅，不重复创建')
    if INBOX not in doc.get('extensions', {}).get('local', []):
        raise ValueError('站内信工具已停用，请先在工具与授权中核对')


def _new(base, title, cfg):
    try:
        template = json.loads(TEMPLATE.read_text('utf-8'))
        rules, once = template['rules'], template['noticePerEvent']
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError('未能读取计划模板，请核对内置规则') from exc
    # 同一版本重试得到相同标识，后续重新建立的独立计划不复用已结束计划的游标。
    value = json.dumps([base['revision'], _key(title), cfg], sort_keys=True)
    sid = 'schedule-' + sha256(value.encode()).hexdigest()[:24]
    source = dict(kind='timer', id=sid, name=title, config=cfg)
    sub = dict(id='notify-' + sid, name=title, match=dict(sourceId=sid, type='timer.tick'),
               delivery='internal', tools=[INBOX], autoTools=[INBOX], rules=rules, noticePerEvent=once)
    return source, sub


def expand(base, values):
    if (not isinstance(values, dict) or set(values) - SCHEDULE_SCHEMA['properties'].keys()
            or not isinstance(values.get('title'), str)
            or 'autoInbox' in values and type(values['autoInbox']) is not bool):
        raise ValueError('请按 schedule 的字段提供提醒内容和时间，不能指定外部目标或工具')
    title = values['title'].strip()
    if (not 1 <= len(title) <= 120 or any(unicodedata.category(c).startswith('C') for c in title)):
        raise ValueError('提醒内容需要 1–120 字单行文字')
    cfg = _settings(values)
    subs = {s['id']:s for s in base['subscriptions']}
    sources = {o['id']:o for o in base['sources']}
    target = values.get('subscriptionId')
    if 'subscriptionId' in values and (not isinstance(target,str) or target not in subs):
        raise ValueError('请先核对原提醒的订阅标识')
    duplicate = False
    for s in subs.values():
        other = sources[s['match']['sourceId']]
        if (s['id'] == target or other['kind'] != 'timer' or not s['enabled']
                or _key(other['name']) != _key(title) or not _same_time(other['config'], cfg)):
            continue
        if target:
            raise ValueError('该时间已有同一事项，请核对原提醒')
        target, duplicate = s['id'], True
    if target:
        old = subs[target]
        original = sources[old['match']['sourceId']]
        _original(base, old, original)
        if _key(original['name']) != _key(title) or not old['enabled']:
            raise ValueError('修改时间只能使用同一事项的启用中订阅')
        if duplicate:
            cfg = original['config']
        elif ('date' in cfg) != ('date' in original['config']):
            raise ValueError('更改重复方式请另建计划，核对后停用原计划')
        elif (prior := feeds.once_slot(original['config'])) and prior<=datetime.now(timezone.utc):
            raise ValueError('原提醒时间已到，请先核对执行结果，再安排新的计划')
        if 'missed' not in values:
            cfg = dict(cfg, missed=original['config']['missed'])
        source = dict(original, config=cfg)
        sub = {k:deepcopy(v) for k,v in old.items() if k not in ('enabled','grants')}
    else:
        source, sub = _new(base, title, cfg)
    if not duplicate and 'autoInbox' in values:
        sub['autoTools'] = [INBOX] if values['autoInbox'] else []
    slot = feeds.next_tick(cfg, datetime.now(timezone.utc))
    if not slot and not duplicate:
        raise ValueError('提醒时间已到，请改为未来的时间并重新试配')
    slot = slot or feeds.once_slot(cfg).isoformat()
    data = dict(schedule=source['name'], slot=slot, zone=cfg['zone'])
    hit = dict(sourceId=source['id'], type='timer.tick', data=data)
    other = 'other-' + source['id']
    while other in sources:
        other = 'other-' + other
    plan = dict(sources=[source], subscriptions=[sub], local=[INBOX], samples=[
        dict(event=hit, hits=[sub['id']]), dict(event=dict(hit, sourceId=other), hits=[])])
    return plan, 'update' if target else 'create', duplicate


def describe(review, duplicate):
    source = review['sources'][0]
    return dict(title=source['name'], config=source['config'], nextTick=source['nextTick'],
                duplicate=duplicate, stage='draft', editable=True, letter=None)


def expired(cfg):
    slot = feeds.once_slot(cfg)
    return bool(slot and slot<=datetime.now(timezone.utc))


def retime(review, values, saved):
    schedule = review['schedule']
    old = schedule['config']
    if (not isinstance(values,dict) or values.keys()!=old.keys() or values['zone']!=old['zone']):
        raise ValueError('只能调整原计划的日期或星期、时间和错过策略')
    sub = review['subscriptions'][0]
    result = dict(values, title=schedule['title'], autoInbox=INBOX in sub.get('autoTools', []))
    if saved or review['mode']=='update':
        result['subscriptionId'] = sub['id']
    return result


def observed(config, secretary, review):
    """按启用期间应触发的时段核对投递。订阅与事件必须同时匹配，不能借用上周的信。"""
    source, sub = review['sources'][0], review['subscriptions'][0]
    cfg = source['config']
    now = datetime.now(timezone.utc)
    key = adapters.cursor_key(source)
    single = feeds.once_slot(cfg)
    # 游标在收件提交后才推进。先读游标，避免并发收件被误认为跳过。
    cursor = config.journal.cursor(key)
    if not single and cursor and cursor > now.timestamp():
        now = datetime.fromtimestamp(cursor, timezone.utc)
    result = dict(stage='waiting', nextTick=feeds.next_tick(cfg, now), letter=None, editable=True)
    slot = single or feeds.weekly_slot(cfg, now)
    if not single:
        start = config.journal.active_since(key)
        if not slot or start is not None and slot.timestamp() <= start:
            return result
        result['lastSlot'] = slot.isoformat()
    event = feeds.tick(source, slot, slot)
    with config.journal.db() as db:
        # 过期记录会清空 matches，仍可用原订阅和事件号核对信件。
        record = db.execute('SELECT id,state FROM inbox WHERE id=? AND source=? AND type=?',
                            (event.id, source['id'], event.type)).fetchone()
    if not record:
        if cursor is not None and cursor >= slot.timestamp():
            result.update(stage='skipped' if cfg['missed']=='skip' else 'ended', editable=not single)
        elif slot <= now:
            result.update(stage='pending', editable=not single)
        return result
    if single:
        result.update(editable=False, nextTick=None)
    with config.mailbox.db() as db:
        letter = db.execute('SELECT id FROM letters WHERE subscription=? AND origin=? ORDER BY rowid DESC LIMIT 1',
                            (sub['id'], record['id'])).fetchone()
    if letter:
        return dict(result, stage='delivered', letter=letter['id'])
    if record['state']!='queued':
        return dict(result, stage={'failed':'failed', 'dismissed':'stopped', 'expired':'ended',
                                   'unmatched':'ended'}.get(record['state'],'pending'))
    if hasattr(secretary, 'conversations'):
        secretary = secretary.conversations.for_job(record['id'])
    with secretary.db() as db:
        job = db.execute('SELECT status FROM jobs WHERE id=?', (record['id'],)).fetchone()
    status = job['status'] if job else None
    stage = {'completed':'uncertain', 'uncertain':'uncertain', 'failed':'failed', 'stopped':'stopped',
             'skipped':'stopped', 'pending':'queued', 'running':'queued'}.get(status,'pending')
    return dict(result, stage=stage)
