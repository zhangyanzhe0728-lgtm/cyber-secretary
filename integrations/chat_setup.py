"""本人会话专用的配置工具和确认凭据。模型能试配，保存只走工作台确认入口。"""
from contextlib import nullcontext
from hashlib import sha256
from datetime import datetime
from zoneinfo import ZoneInfo
import json
from pathlib import Path
import secrets
import unicodedata

from events import adapters
from events.registry import ToolRefused
from events.impl.chat import CHAT_SOURCE, CHAT_SUBSCRIPTION, OWNER_MESSAGE, SETUP_TOOLS
from events.catalog import event_types
from guide import doctor
from .setup_plan import (CONNECTORS, LOCAL, PROTECTED, compile_request, public_tools,
                         safe_source, safe_subscription)
from .setup_connections import SetupConnections
from . import setup_knowledge, setup_schedule, workflow_sources, workflows
from . import shared_records, setup_roles
from sessions.roles import DEFAULT, role_of

EXAMPLES = ('guide','weekly','minutes','pipeline')
INSPECT, PROPOSE = SETUP_TOOLS
# 本轮未写配置的试配和只读复用卡均随新提案或追加引导失效，已实际保存的方案除外。
OPEN_PREVIEW = "(state='ready' OR (state='saved' AND saved=revision AND json_extract(preview,'$.reused')=1))"


def register():
    def add(name, label, description, fields, required=()):
        tool = dict(type='function', name=name, displayName=label, description=description,
                    readOnlyHint=name==INSPECT, ownerOnly=True, inputSchema=dict(type='object',
                    properties=fields, required=list(required), additionalProperties=False))
        adapters.register_tool(tool, inspect_setup if name==INSPECT else propose_setup,
                               contextual=True, scoped=True, public_name=name)
    add(INSPECT, '查看配置能力', '仅供 owner.message 配置向导。查询当前版本、接入、工具、最近方案状态和配置格式，不读取聊天记录或凭据。'
        '不传参数返回配置概况、knowledge 场景目录和 connectionGuides 接入选项。topic 取场景正文，example=guide 取能力及 CLI/MCP 资料。'
        '其他 example 取合成样例，subscriptionId 取已有业务规则。record 仅可取 sharedRecords 中本人共享给本秘书的单条资料。资料只提供参考，不代表授权。', dict(
            example=dict(type='string',enum=list(EXAMPLES)), subscriptionId=dict(type='string'),
            record=dict(type='string', description='sharedRecords 中的完整标识，单独传入'),
            topic=dict(type='string', description='knowledge 返回的条目标识，单独传入')))
    add(PROPOSE, '提问或展示方案', '仅供 owner.message。使用 inspect_setup 返回的版本。create 新增或 update 修改，传完整增量 plan。'
        '仅给本人发定时站内信时，优先用 mode=schedule 和 schedule，参考 topic=reminder。单次必须填 date，不能改成每周。'
        'mode=workflow 展示可试用的内置流程目录，或用 workflow 指定 inspect_setup 返回的标识并按需用 answers 预填普通选项。只传用户明确的偏好，不能传原文。部分模板会直接试配，仍需本人确认。'
        'pause 传业务订阅 ids。connect 可以传 guide 引用现有引导，或只传 connector 打开手动接入。'
        'prefill 接受选项标识和显示名。ask 传 question、options 和可选的 multiple，只展示可编辑的回答建议。'
        '一次只展示一张卡。所有模式均不保存配置或执行样本。', dict(
            baseRevision=dict(type='integer'), mode=dict(type='string',enum=['create','update','pause','connect','ask','schedule','workflow']),
            workflow=dict(type='string'), answers=dict(type='object'),
            schedule=setup_schedule.SCHEDULE_SCHEMA,
            question=dict(type='string',description='一个简短问题，最多 160 字，不收集凭据'),
            options=dict(type='array',items=dict(type='string'),description='2–6 个简短且不同的纯文本回答，每项最多 60 字'),
            multiple=dict(type='boolean',description='是否允许多选，默认单选'),
            connector=dict(type='string',enum=list(CONNECTORS)), ids=dict(type='array',items=dict(type='string')),
            guide=dict(type='string'), prefill=dict(type='object'),
            plan=dict(type='object', properties={
                key:dict(type='array',items=dict(type='string' if key=='local' else 'object'))
                for key in ('sources','local','subscriptions','samples')},
                additionalProperties=False, required=['subscriptions','samples'])), ['baseRevision','mode'])


def _check(context, tool):
    event = context.event or {}
    if (not context.thread_id or context.task or event.get('type')!=OWNER_MESSAGE
            or event.get('sourceId')!=CHAT_SOURCE['id'] or len(context.subscriptions)!=1
            or context.subscriptions[0]!=CHAT_SUBSCRIPTION or tool not in CHAT_SUBSCRIPTION['tools']):
        raise PermissionError('仅允许当前秘书在本人对话轮次内协助配置')
    with context.config.journal.db() as db:
        lookup = db.execute("""SELECT 1 FROM lookups WHERE id=? AND json_extract(value,'$.type')=?""",
                            (event['id'], OWNER_MESSAGE)).fetchone()
    if not lookup:
        raise PermissionError('请先用 get_event_definition 查询本轮 owner.message 规则')
    doc = context.config.read()
    if not doc['secretary']['enabled'] or CHAT_SUBSCRIPTION not in doc['subscriptions']:
        raise PermissionError('本轮配置权限已停用')
    return doc


def _message_time(event):
    info = dict(sentAt=event['occurredAt'])
    if zone := event['data'].get('zone'):
        info.update(zone=zone, sentLocal=datetime.fromisoformat(info['sentAt']).astimezone(ZoneInfo(zone)).isoformat())
    return info


def inspect_setup(context, args):
    if (not isinstance(args,dict) or set(args)-{'example','subscriptionId','topic','record'}
            or ('example' in args and args['example'] not in EXAMPLES)):
        raise ValueError('请指定有效的 example、subscriptionId 或 topic')
    doc = _check(context, INSPECT)
    scoped = 'team' in doc
    rid = role_of(context.owner_session)
    doc = setup_roles.inspect_document(context, doc)
    if 'record' in args:
        if not scoped or len(args) != 1 or not isinstance(args['record'], str):
            raise PermissionError('请单独查询已共享的记录')
        return shared_records.visible(context.config, rid, args['record'])
    if 'topic' in args:
        if len(args)!=1:
            raise ValueError('场景正文请单独查询')
        return setup_knowledge.reference(context.config, args['topic'], rid == DEFAULT)
    subscriptions = [s for s in doc['subscriptions'] if s['id']!=PROTECTED]
    state = doctor()
    if args.get('example')=='guide':
        if 'subscriptionId' in args:
            raise ValueError('能力说明和单条订阅请分别查询')
        # 简介仅给本人会话按需读取。无配置正文、账号标识、地址变量值或最近一次试配内容。
        return dict(guide=(Path(__file__).resolve().parents[1]/'CAPABILITIES.md').read_text('utf-8'),
                    baseRevision=doc['revision'], workflows=workflows.catalog(context.config),
                    sourceKinds=sorted({s['kind'] for s in doc['sources'] if s['kind'] not in ('owner-chat','agent-tools')}),
                    dingtalkInstalled=state['dingtalkFound'], dingtalkAccountConfigured=bool(doc['dingtalk']['accounts']),
                    mcpToolCount=sum(len(p['tools']) for p in doc.get('extensions',{}).get('mcp',[]) if p['enabled']),
                    enabledSubscriptionCount=sum(1 for s in subscriptions if s['enabled']),
                    knowledge=setup_knowledge.catalog(context.config, rid == DEFAULT),
                    note='仅代表已配置，未验证登录、授权和连通性。')
    chats = getattr(context.owner_session, 'conversations', None)
    clock = dict(_message_time(context.event), localNow=datetime.now().astimezone().isoformat(timespec='seconds'))
    result = dict(baseRevision=doc['revision'], appliedRevision=context.config.setup.applied_revision(),
        clock=clock,
        environment={**{k:state[k] for k in ('system','codexFound','dingtalkFound','recordsSearch')},
                     'assistantsFound': state.get('assistantsFound', {}),
                     'conversationProvider': getattr(context.owner_session, 'provider', None),
                     'automationProvider': chats.processor(doc).provider if chats else doc.get('automationProvider')},
        sources=[safe_source(s) for s in doc['sources'] if s['kind']!=CHAT_SOURCE['kind']],
        accounts=[dict(id=a['id'], name=a['name']) for a in doc['dingtalk']['accounts']],
        subscriptions=[dict(id=s['id'],name=s.get('name'),enabled=s['enabled'],source=s['match']['sourceId'],
                            type=s['match']['type'],delivery=s.get('delivery','ask')) for s in subscriptions],
        events=[dict(type=e['type'],source=e['sourceKind'],name=e['name'],filter=e.get('sourceFilter',{}),
                     fields={f['path']:f['values'] or f['kind'] for f in e['fields']
                             if f['matchable'] and f['path'].startswith('data.')})
                for e in event_types() if e['type']!=OWNER_MESSAGE],
        enabledTools=sorted(public_tools(doc)), optionalScopedTools=list(LOCAL),
        recent=context.config.setup.recent(context.thread_id, context.owner_session),
        connectionGuides=context.config.setup.connections.library.catalog(),
        workflows=workflows.catalog(context.config),
        knowledge=setup_knowledge.catalog(context.config, rid == DEFAULT),
        format={
            'workflow': 'mode=workflow 展示可用流程。指定 workflow=标识，answers 可预填已明确的普通文本和选项值。接入和授权留给本人。',
            'examples': list(EXAMPLES),
            'plan': 'create/update 接受增量 plan。subscriptions 和 samples 必填，sources 可省略。已有来源引用 sourceId。每个样本含 event={sourceId,type,data} 和 hits=[预期命中的所有订阅 ID]。',
            'sources': '可新增 manual（config 为空对象）、timer（config 示例如下）。已有项目或接入通过 sourceId 引用。',
            'timer': {'time':'16:30','days':'1,2,3,4,5','zone':'Asia/Shanghai','missed':'skip'},
            'schedule': '仅提醒本人时用 mode=schedule，传 schedule={title,time,zone,date 或 days,missed}。date 指定一日，days 按星期重复。按 clock.sentAt 与指定时区理解相对日期。查 topic=reminder 了解默认值和改期。',
            'subscription': 'id、name、match、delivery、tools、rules。match 含 sourceId、type 和字段条件。rules 每组含 title 和单行字符串列表 rules。update 沿用原 id，不传 enabled。pause 只传 ids。',
            'delivery': 'internal 为内部处理。本人站内信工具 send_inbox_message 可用 autoTools 指定是否自动写入。self 绑定 selfTarget.accountId 和 ext_local_self_notice，group 绑定 groupTarget 和 ext_local_group_notice。不可提供 profile 或修改已授权目标。',
            'connect': 'guide 使用 connectionGuides 内可用的标识，prefill 按字段名传 choices 的标识或所示类型。目录值仅作显示名提示。connector 单独使用时展示手动接入入口。',
        })
    if scoped:
        result['sharedRecords'] = shared_records.visible(context.config, rid)
    if 'example' in args:
        path = Path(__file__).resolve().parents[1]/'examples'/(args['example']+'.json')
        result['example'] = json.loads(path.read_text('utf-8'))
    if 'subscriptionId' in args:
        sub = next((s for s in subscriptions if s['id']==args['subscriptionId']), None)
        if not sub:
            raise ValueError('业务订阅不存在，请先查看摘要')
        result['selected'] = safe_subscription(sub)
    return result


def propose_setup(context, args):
    doc = _check(context, PROPOSE)
    setup_roles.check_request(context, doc, args)
    return context.config.setup.preview(context.owner_session, context.thread_id, context.event['id'], doc, args)


def _question(request, revision):
    """只存可见文本。回答经过本人消息入口，不扩大权限，也不能交给确认保存接口。"""
    def brief(value, limit):
        return (isinstance(value, str) and value==value.strip() and 0 < len(value)<=limit
                and not any(unicodedata.category(c) in {'Cc','Cf','Cs','Zl','Zp'} for c in value))

    choices = request.get('options')
    multiple = request.get('multiple', False)
    if (request.keys()-{'mode','baseRevision','question','options','multiple'}
            or type(request.get('baseRevision')) is not int or request['baseRevision']!=revision
            or type(multiple) is not bool or not brief(request.get('question'),160)
            or not isinstance(choices,list) or not 2<=len(choices)<=6
            or not all(brief(v,60) for v in choices) or len(set(choices))!=len(choices)):
        raise ValueError('请核对当前版本、一个简短问题和 2–6 个不同的纯文本选项。')
    return dict(mode='ask', question=request['question'], options=choices, multiple=multiple)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',',':'))


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


class SetupReviews:
    """每个会话保留最近一张确认卡，跨重启按配置版本与内容摘要复核。"""
    def __init__(self, config):
        self.config = config
        self.applied_revision = lambda: None
        self.connections = SetupConnections(self)
        with config.journal.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS setup_reviews(
                thread TEXT PRIMARY KEY, event TEXT, id TEXT UNIQUE, revision INTEGER,
                request TEXT, preview TEXT, expected TEXT, state TEXT, saved INTEGER)""")

    def pending_threads(self):
        """找出可能仍待本人处理的卡。具体有效性继续由 visible 核对。"""
        with self.config.journal.db() as db:
            return {row[0] for row in db.execute(
                "SELECT thread FROM setup_reviews WHERE state IN ('ready','saving','recheck')")}

    def attention(self, secretary):
        """不调用 _load 的写入恢复，不读取试配内容。实际决定仍须在原会话逐项复核。"""
        with secretary.lock, self.config.lock:
            if not secretary.thread_id or secretary.rebuild_state['state'] in ('pending', 'running'):
                return None
            with self.config.journal.db() as db:
                row = db.execute("""SELECT id,event,state,revision,json_extract(preview,'$.mode') AS mode
                    FROM setup_reviews WHERE thread=? AND state IN ('ready','recheck','saving')""",
                    (secretary.thread_id,)).fetchone()
            if not row or self._owner_version(secretary, row['event'], 'completed') is None:
                return None
            # 中断在保存前，可由原卡片重新核对。已发布的版本留待原会话恢复凭据。
            current = self.config.published_revision
            if row['state'] == 'saving' and current != row['revision']:
                return None
            if current != row['revision'] and row['mode'] != 'connect':
                return None
            return dict(id=row['id'], event=row['event'], question=row['mode']=='ask')

    def _load(self, thread):
        with self.config.journal.db() as db:
            row = db.execute('SELECT * FROM setup_reviews WHERE thread=?',(thread,)).fetchone()
        if not row:
            return None
        item = dict(row)
        if item['state']=='stopping':
            # 暂停前的原卡仍指向已保存版本。只有完整写入目标版本才显示已暂停。
            current = self.config.read()
            version = item['saved'] + 1
            if current['revision'] == item['saved']:
                self._state(item, 'saved', item['saved'])
            elif digest(self.config.journal.revision(version)) == item['expected']:
                preview = json.loads(item['preview'])
                preview['stopped'] = True
                for sub in preview['subscriptions']:
                    sub['enabled'] = False
                item.update(state='saved', saved=version, preview=canonical(preview))
                with self.config.journal.db() as db:
                    db.execute("UPDATE setup_reviews SET state='saved', saved=?, preview=? WHERE id=?",
                               (version, item['preview'], item['id']))
            else:
                self._state(item, 'stale')
        if item['state']=='saving':
            # 进程可能在原子替换配置后、写入确认记录前退出。
            current = self.config.read()
            if current['revision']==item['revision']:
                self._state(item,'ready')
            else:
                version = item['revision']+1
                saved = self.config.journal.revision(version)
                if digest(saved)==item['expected']:
                    self._state(item,'saved',version)
                else:
                    self._state(item,'stale')
        return item

    def _state(self, item, state, saved=None):
        with self.config.journal.db() as db:
            db.execute('UPDATE setup_reviews SET state=?,saved=? WHERE id=?',(state,saved,item['id']))
        item.update(state=state,saved=saved)

    def pending_card(self, thread, event):
        with self.config.journal.db() as db:
            row=db.execute(f"SELECT id FROM setup_reviews WHERE thread=? AND event=? AND {OPEN_PREVIEW}",
                           (thread,event)).fetchone()
        return row['id'] if row else None

    def expire_card(self, ident):
        # 收到补充说明后，先前试配的方案需重新核对，保留其内容供后续修订。
        with self.config.journal.db() as db:
            db.execute(f"UPDATE setup_reviews SET state='stale' WHERE id=? AND {OPEN_PREVIEW}", (ident,))

    def recent(self, thread, secretary=None):
        with self.config.lock:
            item = self._load(thread)
            if not item:
                return None
            if ('team' in self.config.published_snapshot()
                    and self.config.journal.target_for(item['event']) != getattr(secretary, 'target', None)):
                return None
            status = item['state']
            if status=='ready' and self.config.read()['revision']!=item['revision']:
                status='stale'
            result = dict(status=status, baseRevision=item['revision'], savedRevision=item['saved'])
            if status in ('ready','stale'):
                request = json.loads(item['request'])
                # 已核对的账号和成员只在本人工作台显示，模型不能复用目录选择。
                if request.get('mode') == 'prepareWorkflow' or 'sourceLink' in request:
                    result['previousRequest'] = dict(mode='workflow', workflow=request.get('workflow')
                                                       or request['sourceLink']['workflow'])
                elif request.get('mode') == 'guided':
                    result['previousRequest'] = dict(mode='connect', guide=request['guide'])
                else:
                    result['previousRequest'] = request
                # 对话历史可能只保留文字。补问跨午夜时还需要原问题的日期与时区。
                if request.get('mode')=='ask' and secretary is not None:
                    with secretary.db() as db:
                        origin = self._question_origin(db, item['event'])
                        original = db.execute('SELECT event FROM jobs WHERE id=?', (origin,)).fetchone()
                    if original:
                        result['questionClock'] = _message_time(json.loads(original['event']))
                        earlier = json.loads(item['preview']).get('earlierQuestionClocks', [])
                        if earlier and earlier[-1] == result['questionClock']:
                            earlier.pop()
                        if earlier:
                            result['earlierQuestionClocks'] = earlier
                result['note'] = ('上一轮提问。选项仅供表达需求，不能视为授权。' if request.get('mode')=='ask'
                                  else '仅供修订。新的主人消息会取代上一轮确认入口。')
            return result

    @staticmethod
    def _owner_version(secretary, event, status):
        # 原始发送顺序决定确认权。优先排队只能改变执行顺序，不能让较早的请求覆盖新意图。
        with secretary.db() as db:
            latest = db.execute("""SELECT id,status,turn_id FROM jobs WHERE json_extract(event,'$.type')=?
                                   ORDER BY rowid DESC LIMIT 1""", (OWNER_MESSAGE,)).fetchone()
            if not latest or latest['id'] != event or latest['status'] != status:
                return None
            changes = db.execute("""SELECT max(rowid),sum(state IN ('sending','unknown'))
                                   FROM turn_guidance WHERE job_id=? AND state!='rejected'""", (event,)).fetchone()
        return None if changes[1] else (latest['turn_id'], changes[0])

    def preview(self, secretary, thread, event, doc, request):
        expired = dict(status='superseded', note='已有更新的消息或补充，未创建确认卡。请按本轮规则核对最新要求。')
        # 同一轮后一次试配失败或没有变更时，不留下前一次的可执行按钮。
        earlier = []
        with secretary.lock, self.config.lock:
            version = self._owner_version(secretary, event, 'running')
            if version is None or secretary.thread_id != thread:
                return expired
            if isinstance(request, dict) and request.get('mode')=='ask':
                # 先保留连续追问的时间线索。同轮重试只继承时间，不恢复旧的确认入口。
                item = self._load(thread)
                if item and item['event']==event:
                    earlier = json.loads(item['preview']).get('earlierQuestionClocks', [])
                elif item:
                    previous = self.recent(thread, secretary)
                    if previous and previous.get('questionClock'):
                        earlier = previous.get('earlierQuestionClocks', []) + [previous['questionClock']]
            with self.config.journal.db() as db:
                db.execute(f"DELETE FROM setup_reviews WHERE thread=? AND event=? AND {OPEN_PREVIEW}",
                           (thread, event))
        if len(canonical(request).encode())>128*1024:
            raise ValueError('方案过大，请分成独立事项试配')
        if isinstance(request,dict) and request.get('mode')=='ask':
            candidate, review = None, _question(request, doc['revision'])
            if earlier:
                review['earlierQuestionClocks'] = earlier[-7:]
        elif isinstance(request, dict) and request.get('mode') == 'workflow':
            request, candidate, review = workflows.preview(self.config, doc, request)
        elif isinstance(request, dict) and 'guide' in request:
            candidate, review = self.connections.open(doc, request)
        else:
            candidate, review = compile_request(doc, request, config=self.config)
        setup_roles.bind(self.config, doc, candidate, review, event)
        duplicate = bool(review.get('schedule', {}).get('duplicate') or review.get('reused'))
        if candidate==doc and not duplicate:
            return dict(status='unchanged', revision=doc['revision'], note='配置已相同，无需再次保存')
        if duplicate and candidate!=doc:
            raise ValueError('原有计划或权限已变化，请核对原订阅')
        expected = digest(dict(candidate, revision=doc['revision']+1)) if candidate else ''
        ident = digest([thread, event, version, request, expected, review.get('stamp')])
        with secretary.lock, self.config.lock:
            if secretary.thread_id != thread or version != self._owner_version(secretary, event, 'running'):
                return expired
            if self.config.read()['revision']!=doc['revision']:
                raise ToolRefused('试配期间版本已变化，未保存配置，请重新检查')
            existing = self._load(thread)
            if existing and existing['id']==ident and existing['state'] in ('saved','cancelled'):
                return dict(status=existing['state'], savedRevision=existing['saved'])
            with self.config.journal.db() as db:
                db.execute('INSERT OR REPLACE INTO setup_reviews VALUES(?,?,?,?,?,?,?,?,?)',
                           (thread,event,ident,doc['revision'],canonical(request),canonical(review),expected,
                            'saved' if duplicate else 'ready', doc['revision'] if duplicate else None))
        if review.get('reused'):
            entry = next(s for s in review['sources'] if s['kind'] == 'manual')
            return dict(status='unchanged', duplicate=True, revision=doc['revision'], entry=entry['name'],
                        note='已有相同规则，未修改配置。可在「发起请求」选择原入口，仅提交新内容。')
        if duplicate:
            return dict(status='unchanged', duplicate=True, revision=doc['revision'],
                        note='已有相同提醒，没有新增或修改。请核对原计划的时间和送达状态。')
        if not candidate:
            if review['mode'] == 'workflow':
                return dict(status='workflow_preview', workflow=review['workflow'],
                            note='本人可查看虚构示例、选择接入并试配。尚未授权、保存或执行业务。')
            if review['mode']=='ask':
                return dict(status='awaiting_answer', note='本轮结束后显示问题，回答会作为新的本人消息送达。尚未创建配置。')
            if review.get('guide'):
                return dict(status='connection_required', guide=review['guide'],
                            note='本人可在会话卡内补齐信息并试配。尚未授权或保存。')
            return dict(status='connection_required', connector=request['connector'], note='本轮结束后显示手动接入入口，尚未授权或保存。')
        return dict(status='blocked' if review['blockers'] else 'awaiting_confirmation',
                    **({'schedule':review['schedule']} if review.get('schedule') else {}),
                    baseRevision=doc['revision'], tests=len(review['samples']),
                    subscriptions=[s['id'] for s in review['subscriptions']], additions=review['additions'],
                    external=review['external'], blockers=review['blockers'],
                    note='已在会话展示，尚未保存。实际交付需要单独验证。')

    def visible(self, secretary):
        with secretary.lock, self.config.lock:
            if not secretary.thread_id:
                return None
            item = self._load(secretary.thread_id)
            if not item or self._owner_version(secretary, item['event'], 'completed') is None:
                return None
            review = json.loads(item['preview'])
            state = item['state']
            doc = self.config.read()
            current = doc['revision']
            if state=='ready' and current!=item['revision']:
                state = 'recheck' if review['mode']=='connect' else 'stale'
                if review['mode'] == 'workflow' and doc['secretary']['enabled']:
                    review['canRefreshSources'] = True
            if state=='saved' and review.get('workflows') and current!=item['saved']:
                state = 'stale'
            progress = self.connections.decorate(item, state, current, review)
            schedule = review.get('schedule')
            if schedule:
                if state=='saved' and current!=item['saved']:
                    state = 'stale'
                if state=='saved':
                    sid = review['subscriptions'][0]['id']
                    if not any(s['id']==sid and s['enabled'] for s in doc['subscriptions']):
                        schedule.update(stage='cancelled', editable=False, nextTick=None)
                elif state=='ready' and setup_schedule.expired(schedule['config']):
                    schedule.update(stage='expired', nextTick=None)
                elif state!='ready':
                    schedule.update(editable=False)
            if (state == 'saved' and current == item['saved'] and review['mode'] in ('create', 'update')
                    and not review.get('stopped') and len(review['subscriptions']) == 1):
                progress = True
            if state == 'saved' and review.get('workflows') and not progress:
                review['appliedRevision'] = self.applied_revision()
        if progress:
            if schedule:
                if schedule['stage']!='cancelled':
                    schedule.update(setup_schedule.observed(self.config, secretary, review))
            else:
                review['progress'] = self.connections.progress(secretary, review['subscriptions'][0], current)
            # 进度和应用版本随同一张卡返回，避免页面尚未轮询到新版本时先显示送达。
            review['appliedRevision'] = self.applied_revision()
            with secretary.lock, self.config.lock:
                latest = self._load(item['thread'])
                if (not latest or item['thread']!=secretary.thread_id or latest['id']!=item['id']
                        or current!=self.config.read()['revision']
                        or self._owner_version(secretary, item['event'], 'completed') is None):
                    return None
        return dict(id=item['id'], eventId=item['event'], state=state, baseRevision=item['revision'],
                    savedRevision=item['saved'], currentRevision=current, **review)

    def _current(self, secretary, args):
        """调用者按顺序持有会话锁、配置锁。耗时操作返回后需再次核对。"""
        from configuration import ConfigurationConflict
        thread = secretary.thread_id
        if not thread or thread!=args.get('threadId') or secretary.rebuild_state['state'] in ('pending','running'):
            raise ConfigurationConflict('秘书会话已变化，不能确认旧方案')
        item = self._load(thread)
        if not item or item['id']!=args.get('id'):
            raise ConfigurationConflict('方案已更新，请查看最新一条')
        return item

    def _active(self, secretary, item, *, state='ready'):
        from configuration import ConfigurationConflict
        if self._owner_version(secretary, item['event'], 'completed') is None:
            raise ConfigurationConflict('请等本轮完成后确认最新提案')
        base = self.config.read()
        revision = item['saved'] if state=='saved' else item['revision']
        if item['state']!=state or revision!=base['revision'] or not base['secretary']['enabled']:
            raise ConfigurationConflict('配置已变化，请在本会话重新试配')
        return base

    @staticmethod
    def _question_origin(db, event):
        anchor = db.execute("SELECT value FROM meta WHERE key='question_origin'").fetchone()
        if anchor:
            previous, answer, first = json.loads(anchor[0])
            if event in (previous, answer):
                return first
        return event

    def check_question(self, secretary, args, *, receipt=None):
        """在本人消息入队锁内校验选项所对应的问题，避免旧页面回答了另一轮。"""
        item = self._current(secretary, dict(threadId=args['threadId'], id=args['answerTo']))
        self._active(secretary, item)
        if json.loads(item['request']).get('mode')!='ask':
            raise ValueError('只能回复当前会话中的问题')
        if receipt:
            # 仅对明确绑定问题的答案，随本轮入队原子保存最初消息编号。不会把内容或确认权带给下一轮。
            db, answer = receipt
            data = [item['event'], answer, self._question_origin(db, item['event'])]
            db.execute("INSERT OR REPLACE INTO meta VALUES ('question_origin',?)", (canonical(data),))

    def replace(self, item, base, request, candidate, review, *, reused=False):
        """切换接入、试配、修改与暂停时轮换凭据，旧选项卡无法确认新方案。"""
        setup_roles.bind(self.config, base, candidate, review, item['event'])
        expected = digest(dict(candidate, revision=base['revision']+1)) if candidate else ''
        ident = secrets.token_hex(32)
        with self.config.journal.db() as db:
            db.execute("""UPDATE setup_reviews SET id=?, revision=?, request=?, preview=?, expected=?,
                          state=?, saved=? WHERE id=?""",
                       (ident, base['revision'], canonical(request), canonical(review), expected,
                        'saved' if reused else 'ready', base['revision'] if reused else None, item['id']))
        return ident

    @staticmethod
    def _remember_saved(item, before, review):
        # 只保留最近一次已生效的方案，放弃修改不撤销原任务，也不积累嵌套历史。
        if item['state'] == 'saved':
            before.pop('_resume', None)
            review['_resume'] = {k:item[k] for k in ('revision','request','expected','saved')}
            review['_resume']['preview'] = canonical(before)
        elif '_resume' in before:
            review['_resume'] = before['_resume']

    def _revise_schedule(self, secretary, item, args):
        from configuration import ConfigurationConflict
        before = json.loads(item['preview'])
        if 'schedule' not in before or item['state'] not in ('saved','ready'):
            raise ConfigurationConflict('请先核对当前计划')
        saved = item['state']=='saved'
        base = self._active(secretary, item, state=item['state'])
        sid = before['subscriptions'][0]['id']
        if saved:
            enabled = any(s['id']==sid and s['enabled'] for s in base['subscriptions'])
            if not enabled and args['action']=='stopSchedule':
                return dict(state='saved', savedRevision=item['saved'])
            if not enabled or not setup_schedule.observed(self.config, secretary, before)['editable']:
                raise ConfigurationConflict('原计划已停用或时间已到，请核对执行结果')
        if args['action']=='stopSchedule':
            if not saved:
                raise ValueError('尚未保存的计划请直接放弃')
            pause = dict(mode='pause', baseRevision=base['revision'], ids=[sid])
            updated, _ = compile_request(base, pause)
            setup_roles.bind(self.config, base, updated, before, item['event'])
            revision = self.config.save(updated)['revision']
            self._state(item, 'saved', revision)
            return dict(state='saved', savedRevision=revision)

        if args['action']=='reschedule':
            values = setup_schedule.retime(before, args['config'], saved)
        else:
            if saved or args.get('subscriptionId',sid)!=sid:
                raise ValueError('只能调整待确认计划的站内信权限')
            values = setup_schedule.retime(before, before['schedule']['config'], False)
            values['autoInbox'] = args['action']=='autoInbox'
        request = dict(baseRevision=base['revision'], mode='schedule', schedule=values)
        candidate, review = compile_request(base, request)
        if candidate==base or review['schedule']['duplicate']:
            raise ValueError('与已有的提醒相同，无需重复设置')
        self._remember_saved(item, before, review)
        return dict(id=self.replace(item, base, request, candidate, review))

    def _workflow(self, secretary, item, args):
        from configuration import ConfigurationConflict
        before = json.loads(item['preview'])
        if not before.get('workflows'):
            raise ValueError('请选择本轮提供的流程')
        if args['action'] == 'stopWorkflow':
            base = self._active(secretary, item, state='saved')
            if before.get('stopped'):
                return dict(state='saved', stopped=True, savedRevision=item['saved'])
            ids = [s['id'] for s in before['subscriptions']]
            candidate, _ = compile_request(base, dict(baseRevision=base['revision'], mode='pause', ids=ids))
            setup_roles.bind(self.config, base, candidate, before, item['event'])
            expected = digest(dict(candidate, revision=base['revision']+1))
            with self.config.journal.db() as db:
                db.execute("UPDATE setup_reviews SET state='stopping', expected=? WHERE id=?", (expected, item['id']))
            self.config.save(candidate)
            item = self._load(item['thread'])
            return dict(id=item['id'], state=item['state'], stopped=True, savedRevision=item['saved'])
        selected = next((w for w in before['workflows'] if w['id']==args['workflow']), None)
        revising = (item['state']=='saved' and selected and selected.get('reusable')
                    and before.get('workflow') == selected['id'])
        if not selected or before.get('stopped') and not revising:
            raise ConfigurationConflict('流程已变化，请重新选择')
        base = self._active(secretary, item, state='saved' if revising else 'ready')
        request = dict(mode='prepareWorkflow', workflow=selected['id'], answers=args['answers'],
                       stamp=selected['stamp'], baseRevision=base['revision'])
        previous = json.loads(item['request'])
        link = previous.get('sourceLink')
        if (link and isinstance(args['answers'], dict)
                and args['answers'].get(link['field']) == link['sourceId']):
            request['sourceLink'] = link
        candidate, review = workflow_sources.compile_card(self.connections, base, request)
        if candidate == base and not review.get('reused'):
            raise ValueError('此范围已经启用，未覆盖原有配置。请在事件订阅中调整规则或自动授权')
        if selected.get('reusable') and not review.get('reused'):
            self._remember_saved(item, before, review)
        ident = self.replace(item, base, request, candidate, review, reused=review.get('reused', False))
        if review.get('reused'):
            return dict(id=ident, state='saved', savedRevision=base['revision'])
        return dict(id=ident)

    def _check_workflow_queue(self, secretary, review, base, candidate):
        """修改偏好前，检查原入口或回执是否还在等待投递或处理。保留原任务的完整授权校验。"""
        from configuration import ConfigurationConflict
        if not review.get('previous') or not any(w.get('reusable') for w in review.get('workflows', [])):
            return
        ids = [s['id'] for s in review['previous']]
        if review.get('resuming'):
            # 只恢复原订阅（包括关联的起始订阅）才能让原任务继续重试。
            # 比较整个候选配置，改规则、改权限或改来源时仍按下方保护在途任务。
            restored = [dict(s, enabled=True) if s['id'] in ids else s for s in base['subscriptions']]
            if candidate == dict(base, subscriptions=restored):
                return
        busy = ConfigurationConflict('这个入口还有请求或回复未处理完。请在原助手核对，失败的任务可重试或确认跳过，再回来修改。')
        # 投递锁内已阻止新提交。重启时，回复可能已落盘但尚未进入路由日志。
        with self.config.mailbox.db() as db:
            if db.execute("""SELECT 1 FROM letters l
                         JOIN responses r ON r.rowid=(SELECT max(rowid) FROM responses WHERE letter=l.id)
                         JOIN outbox o ON o.rowid=(SELECT max(rowid) FROM outbox WHERE response=r.id)
                         WHERE l.subscription IN (SELECT value FROM json_each(?))
                         AND l.state='submitted' AND o.state IN ('saved','failed') LIMIT 1""",
                          (canonical(ids),)).fetchone():
                raise busy
        chats = getattr(secretary, 'conversations', None)
        # 移交只改变新事项。旧秘书的未结任务仍依赖原规则，只核对队列标识和状态。
        sessions = chats.all_sessions() if chats else (secretary,)
        with self.config.journal.db() as journal:
            # 分开查询以复用各个状态的部分索引。暂停接单的事件还没有会话任务。
            if journal.execute("""SELECT 1 FROM (
                                   SELECT matches FROM inbox WHERE state IN ('pending','failed')
                                   UNION ALL SELECT matches FROM inbox WHERE state IN ('held','failed')
                                   UNION ALL SELECT matches FROM inbox WHERE state='paused'
                               ) i, json_each(i.matches) m
                               WHERE m.value IN (SELECT value FROM json_each(?)) LIMIT 1""", (canonical(ids),)).fetchone():
                raise busy
            # 只查未完成任务的标识，分批用主键找命中项，不加载正文或遍历全部历史。
            for session in sessions:
                with session.db() as db:
                    rows = db.execute("""SELECT id,status FROM jobs
                                      WHERE status IN ('pending','running','uncertain','failed')
                                      AND rowid >= coalesce((SELECT CAST(value AS INTEGER) FROM meta
                                                             WHERE key='historyStart'), 0)""")
                    while batch := rows.fetchmany(256):
                        matched = {row[0] for row in journal.execute("""SELECT i.id FROM inbox i, json_each(i.matches) m
                                     WHERE i.id IN (SELECT value FROM json_each(?))
                                     AND m.value IN (SELECT value FROM json_each(?))""",
                                     (canonical([row[0] for row in batch]), canonical(ids)))}
                        failed = [key for key, state in batch if key in matched and state=='failed']
                        if matched - self.config.mailbox.superseded(failed):
                            raise busy

    def decide(self, secretary, args):
        from configuration import ConfigurationConflict
        fields = {'op','action','id','threadId'}
        if args.get('action') in ('autoInbox', 'askInbox') and isinstance(args.get('subscriptionId'), str):
            fields.add('subscriptionId')
        if args.get('action')=='reschedule':
            fields.add('config')
        if args.get('action')=='prepareWorkflow':
            fields.update(('workflow','answers'))
        if (set(args)!=fields or args['action'] not in ('apply','cancel','autoInbox','askInbox','reschedule','stopSchedule','prepareWorkflow','stopWorkflow')
                or not isinstance(args['id'],str) or not args['id']):
            raise ValueError('确认仅接收原方案标识和操作，不接受客户端改写内容')
        with secretary.lock, self.config.lock:
            item = self._current(secretary, args)
            if args['action'] in ('prepareWorkflow','stopWorkflow'):
                return self._workflow(secretary, item, args)
            if (args['action'] in ('reschedule','stopSchedule') or
                    args['action'] in ('autoInbox','askInbox') and json.loads(item['request']).get('mode')=='schedule'):
                return self._revise_schedule(secretary, item, args)
            if item['state'] in ('saved','cancelled'):
                return dict(state=item['state'], savedRevision=item['saved'])
            if args['action']=='cancel':
                if self._owner_version(secretary, item['event'], 'completed') is None:
                    raise ConfigurationConflict('请等本轮完成后确认最新提案')
                self.connections.cancel(item['id'])
                resumed = self.connections.resume(item)
                if resumed:
                    return resumed
                self._state(item,'cancelled')
                return dict(state='cancelled')
            self._active(secretary, item)
            request = json.loads(item['request'])
            if args['action'] in ('autoInbox', 'askInbox'):
                # 在原草案上只切换单个内部订阅的站内信授权。重新试配并换凭据，仍需另行确认。
                subs = request.get('plan', {}).get('subscriptions', [])
                if 'subscriptionId' in args:
                    subs = [s for s in subs if s['id'] == args['subscriptionId']]
                if (request.get('mode', 'create') not in ('create', 'update') or len(subs) != 1
                        or subs[0].get('delivery') != 'internal'
                        or 'send_inbox_message' not in subs[0].get('tools', [])):
                    raise ValueError('请在原订阅中核对授权范围')
                sub = subs[0]
                prior = next((s for s in json.loads(item['preview'])['subscriptions'] if s['id'] == sub['id']), None)
                if not prior:
                    raise ConfigurationConflict('试配内容已变化，请重新核对')
                sub['autoTools'] = [t for t in prior.get('autoTools', []) if t != 'send_inbox_message']
                if args['action'] == 'autoInbox':
                    sub['autoTools'].append('send_inbox_message')
                base = self._active(secretary, item)
                candidate, review = compile_request(base, request, config=self.config)
                if candidate == base:
                    raise ValueError('调整后的配置与当前版本相同')
                return dict(id=self.replace(item, base, request, candidate, review))
            if request.get('mode')=='ask':
                raise ValueError('问题不能确认或保存，请在秘书会话中回答。')
            if request.get('mode')=='connect':
                raise ValueError('请先完成接入和试配。')
            if request.get('mode')=='workflow':
                raise ValueError('示例不能保存，请先选择范围并试配。')
        # 查询外部目录不占用会话或配置锁。只接受本机已生成的选择，不从确认请求取配置。
        verified = self.connections.verify(request) if request.get('mode')=='guided' else None
        if request.get('mode') == 'prepareWorkflow' and 'sourceLink' in request:
            workflow_sources.verify(self.connections, request['sourceLink'])
        gate = self.config.journal.lock if request.get('mode') == 'prepareWorkflow' else nullcontext()
        with gate, secretary.lock, self.config.lock:
            item = self._current(secretary, args)
            if item['state'] in ('saved','cancelled'):
                return dict(state=item['state'], savedRevision=item['saved'])
            base = self._active(secretary, item)
            if verified is not None:
                candidate, review = self.connections.compile(base, request, verified)
            elif request.get('mode')=='prepareWorkflow':
                candidate, review = workflow_sources.compile_card(self.connections, base, request)
            else:
                candidate, review = compile_request(base, request, config=self.config)
            before = json.loads(item['preview'])
            if not candidate or review.get('blockers') or before.get('blockers'):
                raise ValueError('请先完成所需接入或本机检查，再让秘书重新试配')
            setup_roles.bind(self.config, base, candidate, review, item['event'])
            if (digest(dict(candidate,revision=base['revision']+1))!=item['expected']
                    or verified is not None and before['scope'] != review['scope']):
                raise ConfigurationConflict('试配内容已变化，需重新确认')
            self._check_workflow_queue(secretary, review, base, candidate)
            self._state(item,'saving')
            saved = (self.config.save(candidate, team_change=True) if 'team' in base
                     else self.config.save(candidate))
            self._state(item,'saved',saved['revision'])
            self.connections.cancel(item['id'])
            return dict(state='saved', savedRevision=saved['revision'])
