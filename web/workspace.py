"""工作空间的只读投影、试配以及用户显式操作。"""
from contextlib import closing
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
import json
import re
import regex
import sqlite3

from events import adapters
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE, has_active_automations
from events.routing import conflict
from integrations.external import invoke
from inbox import api as inbox_api
from .attention import overview
from .delivery import delivery_check, task_origin
from sessions.dispatch import dispatch, mask
from integrations.dingtalk_images import verified_download
from configuration import ConfigurationConflict, validate_config, assess_sample, missing_tools
from sessions import codex, turn_control
from sessions.first_use import READY, needs_confirmation
from sessions.text_session import require_lookup


def records(directory, data):
    root = (directory / 'records').resolve()
    if root.parent != directory.resolve():
        raise ValueError('记录目录不可用')
    if data.get('path'):
        path = (root / data['path']).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() != '.md' or not path.is_file():
            raise ValueError('仅可读取记录目录内的 Markdown 文件')
        return {'text':path.read_text('utf-8-sig',errors='replace')}
    with closing(sqlite3.connect(directory / 'records-index.sqlite3',timeout=8)) as db, db:
        # 一些 Python 发行包的 SQLite 缺少 FTS5/trigram，仍允许按子串搜索。
        try:
            db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(path,stamp UNINDEXED,day UNINDEXED,body,tokenize="trigram")')
            full_text = True
        except sqlite3.OperationalError as exc:
            if not any(key in str(exc).lower() for key in ('fts5', 'tokenizer', 'trigram')):
                raise
            db.execute('CREATE TEMP TABLE docs(path TEXT, stamp TEXT, day TEXT, body TEXT)')
            full_text = False
        db.execute('BEGIN IMMEDIATE')
        if data.get('rebuild'):
            db.execute('DELETE FROM docs')
        previous = dict(db.execute('SELECT path,stamp FROM docs'))
        for path in root.rglob('*.md'):
            if not path.is_file() or not path.resolve().is_relative_to(root):
                continue
            name, stat = path.relative_to(root).as_posix(), path.stat()
            if previous.pop(name,None) == str(stat.st_mtime_ns):
                continue
            body = path.read_text('utf-8-sig',errors='replace')
            day = re.search(r'\d{4}-\d\d-\d\d',name)
            db.execute('DELETE FROM docs WHERE path=?',(name,))
            db.execute('INSERT INTO docs VALUES(?,?,?,?)',(name,str(stat.st_mtime_ns),
                day[0] if day else datetime.fromtimestamp(stat.st_mtime).date().isoformat(),body))
        db.executemany('DELETE FROM docs WHERE path=?',[(k,) for k in previous])
        where, params = ['day BETWEEN ? AND ?'],[data.get('from') or '', data.get('to') or '9999']
        for term in (data.get('q','').strip(), data.get('project','').strip()):
            if full_text and len(term)>=3:
                where.append('docs MATCH ?')
                params.append('"' + term.replace('"','""') + '"')
            elif term:
                where.append('instr(lower(path || body),lower(?))')
                params.append(term)
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute('SELECT path,day,substr(body,1,170) AS preview FROM docs WHERE '+
            ' AND '.join(where)+' ORDER BY day DESC,path LIMIT 200',params)]


def task_rounds(agents, task):
    ident = task['id']
    cached = agents.closed_rounds.get(ident)
    if task['confirmed'] and cached and cached[0]==task['cycle']:
        return cached[1]
    path = agents.directory / ident / 'secretary.sqlite3'
    if not path.is_file():
        return []
    rounds = []
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        version = 'queue_version' if any(r[1]=='queue_version' for r in db.execute('PRAGMA table_info(jobs)')) else '0'
        for job_id,raw,status,stamp,turn,index in db.execute(
                'SELECT id,event,status,created_at,turn_id,' + version + ' FROM jobs ORDER BY rowid'):
            event = json.loads(raw)
            if event['type']=='agent.message':
                origin = event['data'].get('callerJobId', task['caller_job_id'] if not rounds else None)
                rounds.append(dict(id=job_id,status=status,origin=origin,at=stamp,turnId=turn,queueVersion=index))
    if task['confirmed']:
        agents.closed_rounds[ident] = (task['cycle'],rounds)
    return rounds


def activity(config, secretary, agents, closed_limit=100):
    journal = config.journal
    with journal.db() as db:
        rows = [dict(r) for r in db.execute("""SELECT id,source,type,revision,state,received,error,origin,relation,matches
          FROM inbox WHERE state!='expired' ORDER BY rowid DESC LIMIT 500""")]
        reports = {}
        for row in db.execute('SELECT r.id,r.task,r.job,i.state FROM reports r JOIN inbox i ON i.id=r.id ORDER BY i.rowid DESC LIMIT 500'):
            reports.setdefault(row['task'], []).append(dict(row))
    jobs = {}
    chats = getattr(secretary, 'conversations', None)
    for session in chats.sessions.values() if chats else [secretary]:
        batch = {}
        with session.db() as db:
            for row in db.execute('SELECT id,status,event,created_at FROM jobs ORDER BY rowid DESC LIMIT 500'):
                event = json.loads(row['event'])
                info = event['data']
                batch[row['id']] = dict(provider=getattr(session, 'provider', None), status=row['status'], type=event['type'], source=event['sourceId'],
                    sender=(info.get('operator') or info.get('sender') or {}).get('name'), conversation=(info.get('conversation') or {}).get('name'),
                    project=info.get('project'), task=info.get('taskId'), job=info.get('jobId'),
                    origin=info.get('callerJobId') or info.get('originEventId'), at=row['created_at'], receipts=[])
        # 回执与当前展示的秘书轮次同范围。历史事项不唤醒会话，也不反复加载旧配置与回答。
        if batch:
            with journal.db() as db:
                for ident,part,detail,_ in journal.receipt_rows(db, batch):
                    info=json.loads(detail)
                    if info.get('error'):
                        info['error']=mask(info['error'])
                    batch[ident]['receipts'].append(dict(part=part, **info))
        jobs.update(batch)
    if type(closed_limit) is not int or not 1<=closed_limit<=2**31-1:
        raise ValueError('请指定有效的已完成事项数量')
    with agents.db() as db:
        rows_by_id = db.execute("""SELECT t.id,t.cycle,t.project,t.title,t.caller_job_id,json_extract(t.settings,'$._provider') AS provider,c.receipt IS NOT NULL AS confirmed
             FROM tasks t LEFT JOIN task_completions c ON c.task_id=t.id AND c.cycle=t.cycle
             ORDER BY t.rowid DESC""").fetchall()
    tasks, closed, more = [], 0, False
    referenced = {v['task'] for v in jobs.values() if v['task']}
    for row in rows_by_id:
        ident = row['id']
        if row['confirmed']:
            closed += 1
            if closed>closed_limit and ident not in referenced and row['caller_job_id'] not in jobs:
                more = True
                continue
        rounds = task_rounds(agents,row)
        if row['confirmed']:
            status = rounds[-1]['status'] if rounds else 'completed'
            state, connection = 'confirmed','released'
        else:
            detail = agents.snapshot(agents.task(ident), read_only=True)
            status, state, connection = detail['status'], detail['taskStatus'], detail['connection']
        tasks.append(dict(taskId=ident,provider=row['provider'] or getattr(secretary,'provider',None),project=row['project'],title=row['title'],status=status,
                          taskStatus=state,connection=connection,reports=reports.get(ident,[]),rounds=rounds))
        for item in rounds:
            if item['origin'] in jobs and jobs[item['origin']]['type']!='agent.report':
                jobs[item['origin']].update(project=row['project'],task=ident,job=item['id'])
    return dict(events=rows,jobs=jobs,tasks=tasks,moreClosed=more)


def detail(journal, ident, secretary, agents=None):
    with journal.db() as db:
        item = db.execute("""SELECT trace,id,source,type,revision,state,received,error,origin,target
                             FROM inbox WHERE id=?""",(ident,)).fetchone()
        event = dict(item) if item else {}
        receipts, version = journal.delivery_view(db, ident)
        for info in receipts:
            if info.get('error'):
                info['error'] = mask(info['error'])
        data = dict(trace=json.loads(event.pop('trace')) if event else [],
            lookups=[dict(at=r['at'],revision=r['revision'],value=json.loads(r['value']))
                     for r in db.execute('SELECT * FROM lookups WHERE id=?',(ident,))],
            calls=[dict(r) for r in db.execute('SELECT name,state,at,detail FROM attempts WHERE id=?',(ident,))])
    if event:
        target = event.pop('target') or 'secretary'
        chats = getattr(secretary, 'conversations', None)
        session = chats.sessions.get(target[5:]) if chats and target.startswith('chat/') else secretary
        if event['type'] == 'agent.report' and target != 'secretary' and not target.startswith('chat/'):
            # 下级回报的来源是上级事项内的局部轮次，先定位到事件日志中的原消息。
            event['origin'] = task_origin(agents, target, event['origin'])
            session = None
        status = None
        if session:
            with session.db() as db:
                status = db.execute('SELECT status FROM jobs WHERE id=?', (ident,)).fetchone()
        data.update(event=event)
        if status or receipts:
            data['job'] = dict(type=event['type'], status=status[0] if status else None, receipts=receipts,
                               receiptVersion=version)
    return data


def timer_sample(config, data):
    """从来源本身取样。停用或刚创建的订阅还没有采集器状态。"""
    doc = config.read()
    if data.get('revision') != doc['revision']:
        raise ConfigurationConflict('来源配置已更新，请重新加载后试配')
    source = next((s for s in doc['sources'] if s['id']==data.get('sourceId') and s['kind']=='timer'), None)
    if not source:
        raise ValueError('未找到该定时来源')
    settings = source['config']
    once = adapters.once_slot(settings)
    stamp = once.isoformat() if once else adapters.next_tick(settings, datetime.now(timezone.utc))
    if not stamp:
        raise ValueError('未找到有效的计划时段，请检查来源配置')
    return dict(slot=stamp)


def simulate(config, data):
    doc = config.read()
    sub, sample = data['subscription'], data['sample']
    doc['subscriptions'] = [s for s in doc['subscriptions'] if s['id'] != sub['id']] + [dict(sub,enabled=True)]
    validate_config(doc)
    trace, matches = assess_sample(doc, sample)
    missing = missing_tools(doc, sub)
    highlights = []
    for group in sub['match'].get('$groups',[]):
        for row in group['rows']:
            v = row['value']
            if row['path']!='data.content' or not isinstance(v,dict) or not v.get('op'):
                continue
            pattern = v['pattern'] if v['op']=='regex' else '(?i)'+'|'.join(regex.escape(k.strip()) for k in v['keywords'])
            for item in sample['data'].get('content',[])[:10]:
                if not isinstance(item,dict) or item.get('type')!='text':
                    continue
                text = str(item.get('text',''))[:1500]
                spans = []
                try:
                    for match in regex.finditer(pattern,text,timeout=.03):
                        if match.end()>match.start():
                            spans.append(match.span())
                        if len(spans)>=30:
                            break
                except TimeoutError:
                    raise ValueError('正则匹配超时，请简化表达式')
                highlights.append(dict(text=text,spans=spans))
    return dict(trace=trace,highlights=highlights,conflict=conflict(matches),missing=sorted(missing),
                hit=any(s['id']==sub['id'] for s in matches))


def owner_message(data, config, secretary):
    """只接收本页的文本。目标、事件类型和授权均由工作台确定。"""
    steering = data['op']=='steerTurn'
    base = {'op', 'requestKey', 'text', 'threadId', 'revision'}
    if 'selection' in data and hasattr(secretary, 'conversations'):
        base.add('selection')
    if steering:
        if set(data) != base | {'jobId','turnId'}:
            raise ValueError('引导只接受当前目标和消息正文')
    elif (set(data)-{'priority', 'connection', 'answerTo', 'zone'} != base | {'enable'}
          or 'answerTo' in data and (not isinstance(data['answerTo'],str)
                                      or not re.fullmatch('[a-f0-9]{64}', data['answerTo']) or data.get('enable'))
          or type(data.get('priority',False)) is not bool
          or 'connection' in data and data['connection'] not in (*READY, 'ready')):
        raise ValueError('对话请求字段无效，请重新加载页面')
    key, text = data['requestKey'], data['text']
    if not isinstance(key, str) or not re.fullmatch('[a-zA-Z0-9_-]{8,80}', key):
        raise ValueError('消息标识无效')
    if not isinstance(text, str) or not text.strip() or len(text) > 8000 or '\x00' in text:
        raise ValueError('请输入 1–8000 字的消息')
    if type(data['revision']) is not int or (not steering and type(data['enable']) is not bool):
        raise ValueError('配置版本或启用标识无效')
    now = datetime.now(timezone.utc)
    content = dict(text=text.strip())
    if 'zone' in data:
        zone = data['zone']
        if not isinstance(zone, str) or not re.fullmatch(r'[A-Za-z0-9_+/-]{1,100}', zone):
            raise ValueError('请检查发送时区')
        try:
            content['zone'] = ZoneInfo(zone).key
        except (ZoneInfoNotFoundError, ValueError):
            # 浏览器时区库可能更新。旧工作台仍能收消息，必要时由秘书询问。
            pass
    if data.get('priority'):
        content['priority']=True
    event = adapters.make_event(CHAT_SOURCE, OWNER_MESSAGE, key, now.isoformat(), now, content)
    if steering:
        chats = getattr(secretary, 'conversations', None)
        if chats and chats.current(data.get('selection', chats.primary_key)) is not secretary:
            raise ValueError('当前助手仅支持独立排队消息')
        return turn_control.steer(secretary, config, event.id, dict(data,text=content['text']))
    receipt = _enqueue_owner(data, config, secretary, event, checked=False)
    if receipt is not None:
        return receipt
    # 原生登录检查可能等待进程。放开全部写锁，随后复核原版本、会话、积压与去重。
    secretary.first_use.require_ready(data.get('connection'))
    return _enqueue_owner(data, config, secretary, event, checked=True)


def _enqueue_owner(data, config, secretary, event, *, checked):
    journal = config.journal
    condition = (dict(answerTo=data['answerTo'], threadId=data['threadId'])
                 if 'answerTo' in data else None)
    # 与正常投递保持相同加锁顺序。在核对目标与入队之间，禁止归档或切换配置。
    with journal.lock:
        chats = getattr(secretary, 'conversations', None)
        session = chats.current(data.get('selection', chats.primary_key)) if chats else secretary
        with session.lock, config.lock:
            return _admit(data, config, secretary, session, event, condition, checked)


def _admit(data, config, primary, session, event, condition, checked):
    journal = config.journal
    chats = getattr(primary, 'conversations', None)
    native = session is primary
    target = getattr(session, 'target', 'secretary')
    with journal.db() as db:
        prior = db.execute('SELECT state,payload,target FROM inbox WHERE id=?', (event.id,)).fetchone()
    if prior and prior['target'] != target:
        raise ValueError('同一事件标识不能更换目标或提交内容')
    with primary.db() as db:
        if db.execute('SELECT 1 FROM turn_guidance WHERE id=?',(event.id,)).fetchone():
            raise ValueError('消息已作为本轮引导提交，不能再次入队')
    with session.db() as db:
        delivered = db.execute('SELECT 1 FROM jobs WHERE id=?', (event.id,)).fetchone()
    doc = config.read()
    if not native and session.engine.text_only:
        if data['enable'] or 'answerTo' in data or 'connection' in data:
            raise ValueError('纯对话不能启用其他助手或回答其他会话的问题')
        if prior and (delivered or prior['state'] not in ('pending', 'failed')):
            # 原投递已落库时仅核对不可变的目标及正文，配置更新或撤权不能使回执丢失。
            matches, state = journal.route(doc, event, session.enqueue, target)
            return dict(id=event.id, state=state, matches=matches, revision=doc['revision'],
                        enabled=doc['secretary']['enabled'])
        if data['revision'] != doc['revision'] or data['threadId'] != session.thread_id:
            raise ConfigurationConflict('当前配置或会话已变化，请核对后再发')
        require_lookup(doc)
        state = session.first_use.handle({'action': 'status'})
        if state.get('quota') == 'limited':
            raise ValueError('已达到每日上限，请先核对用量')
        phase = state['phase']
        if phase not in ('idle', 'ready', 'checking'):
            raise ValueError('原助手尚未连接，请先完成登录并重新检测')
        with session.lock, session.db() as db:
            if session.error or session.stopping.is_set():
                raise ValueError('会话暂不可用，请检查连接设置')
            if (db.execute("SELECT 1 FROM jobs WHERE status='uncertain' LIMIT 1").fetchone()
                    and not db.execute('SELECT 1 FROM jobs WHERE id=?', (event.id,)).fetchone()):
                raise ValueError('请先核对上一条消息的结果，再发送')
            chats.remember()
            matches, state = journal.route(doc, event, session.enqueue, target)
        return dict(id=event.id, state=state, matches=matches, revision=doc['revision'],
                    enabled=doc['secretary']['enabled'])
    # 响应丢失后即使已建会或用户已停用，也只返回原凭据，绝不重新启用。
    if not prior or (prior['state'] in ('pending', 'failed') and not delivered):
        if prior:
            payload = json.loads(prior['payload'])
            if payload['data'] != event.data or payload.get('_condition') != condition:
                raise ValueError('同一事件标识不能更换目标或提交内容')
            original = session.meta('connection:' + event.id)
            if original and original != data.get('connection', original):
                raise ValueError('重试原消息不能更换连接方式，请先核对原消息')
        if data['revision'] != doc['revision']:
            raise ConfigurationConflict('配置已更新，请保留草稿并重新加载页面核对')
        if (session.rebuild_state['state'] in ('pending', 'running')
                or data['threadId'] != session.thread_id):
            raise ConfigurationConflict('当前秘书会话已变化，请核对会话后再发')
        if 'answerTo' in data:
            config.setup.check_question(session, data)
        settings = doc['secretary']
        require_lookup(doc)
        with session.db() as db:
            waiting = {r[0] for r in db.execute(
                "SELECT DISTINCT status FROM jobs WHERE status IN ('pending','running','uncertain')")}
        if 'uncertain' in waiting:
            raise ValueError('请先在待确认中核实上一条消息的结果，再发送')
        if not settings['enabled']:
            if not data['enable']:
                raise ValueError('秘书已停用，请先确认启用')
            backlog = chats.backlog() if chats else {}
            if waiting or has_active_automations(doc) or any(backlog.get(k) for k in ('pending', 'running', 'uncertain')):
                raise ValueError('还有已启用的订阅或积压任务，请先在秘书配置中核对并启用秘书')
        if not native:
            state = session.first_use.handle({'action': 'status'})
            if state.get('quota') == 'limited':
                raise ValueError('已达到每日上限，请先核对用量')
            phase = state['phase']
            if phase != 'ready' or not session.engine.installed() or session.error or session.stopping.is_set():
                raise ValueError('原助手尚未连接，请先登录并重新检测')
            if 'connection' in data and data['connection'] != 'ready':
                raise ValueError('请核对原助手的连接方式')
            if (not settings['enabled'] or not session.meta('toolsConfirmed')) and not data.get('connection'):
                raise ValueError('请先确认在本助手中启用工作台工具')
        elif data.get('connection') == 'ready':
            raise ValueError('请重新检测并确认 Codex 连接方式')
        elif not checked:
            confirm = not settings['enabled'] or needs_confirmation(
                session.thread_id, waiting, session.meta('reviewConnection'), session.meta('pendingConnection'))
            if confirm and not data.get('connection'):
                raise ValueError('请重新检测并确认 Codex 连接方式，再发送')
            codex.codex_command()
            if data.get('connection'):
                return None
        if not settings['enabled']:
            if chats and 'automationProvider' not in doc:
                doc['automationProvider'] = session.provider if chats.initial_processor(doc) else chats.primary_key
            settings['enabled'] = True
            doc = config.save(doc)
        if not native:
            session.meta('toolsConfirmed', '1')
        elif not prior:
            # 建会期间的追加消息可能优先出队。投递前逐条绑定，失败重投不得覆盖原确认。
            session.bind_connection(event.id, data.get('connection'))
    if chats:
        chats.remember()
    matches, state = journal.route(doc, event, session.enqueue, target, condition=condition)
    return dict(id=event.id, state=state, matches=matches, revision=doc['revision'],
                enabled=doc['secretary']['enabled'], **({'automationProvider': doc['automationProvider']}
                if 'automationProvider' in doc else {}))


def workspace(data, config, secretary, agents, messenger):
    method = data['op']
    chats = getattr(secretary, 'conversations', None)
    if method == 'connections' and chats:
        return chats.configure(data)
    if method=='taskDetail':
        task=agents.task(data['taskId'])
        info=agents.snapshot(task,read_only=True)
        info['rounds']=task_rounds(agents,dict(task,confirmed=bool(task['completion'])))
        if task['caller_id'] != 'secretary':
            info['rounds'] = [dict(r, origin=task_origin(agents, task['caller_id'], r['origin']))
                              for r in info['rounds']]
        return info
    if method in ('confirmTask','reopenTask'):
        from sessions import task_lifecycle
        fn=task_lifecycle.confirm if method=='confirmTask' else task_lifecycle.reopen
        if hasattr(agents, 'for_task'):
            agents = agents.for_task(agents.task(data['taskId']))
        return fn(agents,{k:v for k,v in data.items() if k!='op'})
    journal = config.journal
    if method == 'inbox':
        if data.get('action') in ('list', 'counts'):
            return overview(config, secretary, agents, data['action']=='counts')
        if data.get('action') in ('respond', 'redeliver'):
            # 取配置、落盘回执和入队之间，不能插入一次改变原处理规则的确认。
            with journal.lock:
                return inbox_api.handle(config, secretary, data)
        return inbox_api.handle(config, secretary, data)
    if method in ('setupDecision', 'setupConnection'):
        data = dict(data)
        selection = data.pop('assistantSelection', None)
        if chats:
            with chats.lock:
                secretary = chats.for_thread(data.get('threadId'))
                if chats.current(selection if selection is not None else chats.selection) is not secretary:
                    raise ConfigurationConflict('请回到原助手核对配置')
    if chats and method in ('continueReport', 'retryDelivery'):
        agents = agents.for_secretary(chats.for_job(data['id']))
    if method == 'setupDecision':
        return config.setup.decide(secretary, data)
    if method == 'setupConnection':
        return config.setup.connections.handle(secretary, data)
    if method == 'ownerReceipt':
        # 断线后可能已经退出登录。只核对原标识，绝不调用路由、重新启用或再次投递。
        key = data.get('requestKey')
        if set(data) != {'op', 'requestKey'} or not isinstance(key, str) or not re.fullmatch('[a-zA-Z0-9_-]{8,80}', key):
            raise ValueError('消息标识无效')
        now = datetime.now(timezone.utc)
        event = adapters.make_event(CHAT_SOURCE, OWNER_MESSAGE, key, now.isoformat(), now, {})
        with journal.lock, secretary.lock, journal.db() as db:
            row = db.execute('SELECT state FROM inbox WHERE id=? AND source=? AND type=?',
                             (event.id, event.sourceId, event.type)).fetchone()
            target = chats.for_job(event.id) if chats else secretary
            with target.db() as jobs:
                job = jobs.execute('SELECT status FROM jobs WHERE id=?',(event.id,)).fetchone()
            doc = config.read()
        return dict(id=event.id, state=row['state'] if row else 'unknown', revision=doc['revision'],
                    enabled=doc['secretary']['enabled'], jobStatus=job['status'] if job else None,
                    **({'automationProvider': doc['automationProvider']} if 'automationProvider' in doc else {}))
    if method in ('ownerMessage','steerTurn'):
        return owner_message(data, config, secretary)
    if method == 'manualRequest':
        key, text = data.get('requestKey'), data.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise ValueError('请求内容应为 1–8000 字')
        with journal.lock:
            doc = config.read()
            source = next((s for s in doc['sources'] if s['kind'] == 'manual' and s['id'] == data.get('sourceId')), None)
            if not source or not isinstance(key, str) or not re.fullmatch('[a-zA-Z0-9_-]{8,80}', key):
                raise ValueError('请选择有效的手动来源并提供请求标识')
            now = datetime.now(timezone.utc)
            event = adapters.make_event(source, 'manual.request', key, now.isoformat(), now, dict(text=text.strip()))
            matches, state = journal.route(doc, event, secretary.enqueue)
        return dict(id=event.id, state=state, matches=matches)
    if method == 'catalog':
        return dict(sources={k:dict(label=a.label, settings=a.settings, alternateSettings=a.alternate_settings)
                             for k,a in adapters.sources.items()},
                    tools=[d for d, _ in adapters.tools.values() if not d.get('ownerOnly')],
                    ownerTools=[d for d, _ in adapters.tools.values() if d.get('ownerOnly')])
    if method == 'continueReport':
        return agents.continue_report(data['id'], data['message'])
    if method == 'versions':
        with journal.db() as db:
            return [dict(r) for r in db.execute('SELECT revision,at FROM versions ORDER BY revision DESC LIMIT 80')]
    if method == 'version':
        return journal.revision(int(data['revision']))
    if method == 'records':
        return records(config.path.parent,data)
    if method == 'discover':
        return invoke(data['provider'])
    if method == 'timerSample':
        return timer_sample(config,data)
    if method == 'simulate':
        return simulate(config,data)
    if method == 'activity':
        return activity(config,secretary,agents,data.get('closedLimit',100))
    if method == 'deliveryCheck':
        return delivery_check(config, secretary, data, agents)
    if method == 'trace':
        return dict(detail(journal,data['id'],secretary,agents), letters=config.mailbox.links(data['id']))
    if method == 'acknowledgeDelivery':
        if set(data) != {'op','id','version'} or not isinstance(data['id'], str):
            raise ValueError('需要核对原事件及当前交付记录')
        journal.acknowledge_delivery(data['id'], data['version'])
        return {'ok': True}
    if method in ('image','sample'):
        session = chats.for_job(data['id']) if chats else secretary
        with session.db() as db:
            row = db.execute('SELECT event FROM jobs WHERE id=?',(data['id'],)).fetchone()
        if not row:
            raise ValueError('未找到原始事件')
        event = json.loads(row[0])
        if method == 'sample':
            payload = event['data']
            for key in ('raw','quote','replyParts'):
                payload.pop(key,None)
            for c in payload.get('content', []):
                if isinstance(c,dict) and c.get('text'):
                    c['text'] = mask(c['text'])
            if 'result' in payload:
                payload['result'] = mask(payload['result'])
            return event
        args = dict(sourceId=event['sourceId'], conversationId=event['data']['conversation']['id'],
                    messageId=data['messageId'],mediaId=data['mediaId'])
        return verified_download(config,event,args)
    if method == 'resolve':
        if data.get('action') == 'retry':
            journal.check_delivery(data['id'])
        with journal.db() as db:
            report = db.execute("SELECT 1 FROM inbox WHERE type='agent.report' AND id=?",(data['id'],)).fetchone()
        if report:
            agents.recover_report(data['id'])
        else:
            journal.recover(secretary.enqueue,data['id'],data['action'])
        return {'ok':True}
    if method == 'retryDelivery':
        return messenger.reply_origin({'reportId':data['id']}, agents, retry=True)
    if method in ('stop','resume'):
        if method == 'stop' and data.get('task'):
            target = agents.session(agents.task(data['task']))
            if set(data) == {'op','id','task','queueVersion'}:
                if not target.cancel_queued(data['id'], data['queueVersion']):
                    raise ConfigurationConflict('这次排队已结束，请刷新后核对当前任务')
                return dict(status='stopped')
            if (set(data) != {'op','id','task','turnId'} or
                    not isinstance(data['turnId'], str) or not data['turnId']):
                raise ValueError('请指定要中断的事项轮次')
            return dict(status=target.interrupt(data['id'], data['turnId']))
        if method == 'stop' and ('provider' in data or 'turnId' in data):
            if (not chats or set(data) != {'op','id','provider','turnId'}
                    or not all(isinstance(data[k], str) and data[k] for k in ('provider', 'turnId', 'id'))):
                raise ValueError('请指定要中断的原始轮次')
            target = chats.for_job(data['id'])
            if target is not chats.session(data['provider']):
                raise ConfigurationConflict('消息与助手不匹配，请刷新会话')
            return dict(status=target.interrupt(data['id'], data['turnId']))
        target = agents.session(agents.task(data['task'])) if data.get('task') else secretary
        if method == 'stop':
            if target is secretary and chats:
                target = chats.for_job(data['id'])
                # 旧页没有轮次和排队版本，仅允许取消首次排队，绝不兜底为中断运行中的轮次。
                if not target.cancel_queued(data['id'], data.get('queueVersion', 0)):
                    raise ConfigurationConflict('这次排队已结束，请刷新后核对当前任务')
                return dict(status='stopped')
            return dict(status=target.interrupt(data['id']))
        if target.turn_id or target.requests:
            raise ValueError('会话仍在执行或等待确认')
        if not hasattr(target, 'maintain_thread'):
            raise ValueError('此助手由工作台在收到任务时连接，请核对原消息后重试')
        target.maintain_thread(target.settings())
        return {'ok':True}
    raise ValueError('不支持的操作')
