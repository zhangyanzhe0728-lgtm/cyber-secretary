"""本机接入能力与通用引导卡之间的边界。由本人查询目录、试配和修改。"""
import json
import secrets

from .dingtalk_access import DingTalkAccess
from .setup_guides import GuideLibrary
from .setup_plan import case_scope, compile_request, delivery_summary, safe_source


class SetupConnections:
    def __init__(self, reviews):
        self.reviews = reviews
        self.config = reviews.config
        self.adapters = {'dingtalk': DingTalkAccess()}
        self.library = GuideLibrary(self.config, self.adapters)

    def cancel(self, owner):
        for adapter in self.adapters.values():
            adapter.cancel(owner)

    def close(self):
        for adapter in self.adapters.values():
            adapter.close()

    def required(self, doc):
        """由接入适配器自行声明已启用配置依赖的账号，避免维护页面解释业务规则。"""
        for key, adapter in self.adapters.items():
            if hasattr(adapter, 'resume_accounts') and (accounts := adapter.resume_accounts(doc)):
                yield key, adapter, accounts

    @staticmethod
    def resume_plan(doc):
        import os
        subscriptions = [s for s in doc['subscriptions'] if s['enabled'] and s['match']['type'] != 'owner.message']
        source_ids = {s['match']['sourceId'] for s in subscriptions}
        source_ids.update(s.get('caseBinding', {}).get('sourceId') for s in subscriptions)
        for source in doc['sources']:
            if source['id'] in source_ids and safe_source(source).get('credentialPresent') is False:
                raise ValueError('工作台未读到「' + source['name'] + '」所需的令牌环境变量，请在本机配置后重启。')
        tools = {tool for s in subscriptions for tool in s.get('tools', [])}
        for provider in doc.get('extensions', {}).get('mcp', []):
            if (provider['enabled'] and any('ext_'+provider['name']+'_'+t['name'] in tools for t in provider['tools'])
                    and any(k and not os.getenv(k) for k in (provider['urlEnv'], provider['tokenEnv']))):
                raise ValueError('请先配置 MCP 服务「' + provider['name'] + '」的环境变量并重新启动。')
        sources = {s['id']: s for s in doc['sources']}
        return [dict(name=s.get('name') or s['id'], delivery=s.get('delivery', 'ask'),
                     target=delivery_summary(doc, s), scope=''.join(case_scope(sources, s)),
                     tools=s.get('tools', []), autoTools=s.get('autoTools', []),
                     grants=[g['tool'] + '（'+g['conversationId']+'）' for g in s.get('grants', [])]) for s in subscriptions]

    def _valid(self, secretary, args, guide):
        from configuration import ConfigurationConflict
        with secretary.lock, self.config.lock:
            try:
                item = self.reviews._current(secretary, args)
                self.reviews._active(secretary, item)
                self.library.load(guide.id, guide.stamp)
                return True
            except (ConfigurationConflict, ValueError):
                guide.adapter.cancel(args['id'])
                return False

    def open(self, base, request):
        if (request.get('mode')!='connect' or request.keys()-{'baseRevision','mode','guide','connector','prefill'}
                or type(request.get('baseRevision')) is not int or request['baseRevision']!=base['revision']):
            raise ValueError('请使用当前版本、mode=connect、guide 和可选的 prefill。')
        guide = self.library.load(request.get('guide'))
        if request.get('connector', guide.connector)!=guide.connector:
            raise ValueError('所选引导与接入类型不一致。')
        prefill = request.get('prefill', {})
        guide.collect(prefill, hints=True)
        return None, dict(mode='connect', connector=guide.connector, guide=guide.id,
                          stamp=guide.stamp, form=guide.form(), prefill=prefill)

    def verify(self, request):
        guide = self.library.load(request['guide'], request['stamp'])
        choice = guide.collect(request['selection'])
        return guide.adapter.verify(choice['directory'])

    def compile(self, base, request, verified):
        guide = self.library.load(request['guide'], request['stamp'])
        return guide.compile(base, request['selection'], verified)

    def decorate(self, item, state, current, review):
        review.pop('_resume', None)
        if review.get('guide') and state=='ready' and review['mode']=='connect':
            review['access'] = self.adapters[review['connector']].status(item['id'])
            # 只有同一次授权下的“调整规则”可恢复目录。切换登录或服务重启后只保留非目录答案。
            session = review.pop('restoreSession', None)
            review['editing'] = 'restore' in review
            if 'restore' in review and (not session or session!=review['access'].get('session')):
                previous = review.pop('restore')
                review['prefill'] = {f['name']:previous[f['name']] for part in review['form']['sections']
                                     for f in part['fields'] if 'directory' not in f and f['name'] in previous}
        return state=='saved' and review['mode']=='guided' and item['saved']==current

    def progress(self, secretary, sub, revision):
        """只核对当前来源、版本和订阅的首条命中与首封信。不要把后续来信归到首条事件。"""
        match = sub['match']
        params = (match['sourceId'], revision, match['type'], sub['id'])
        where = """i.source=? AND i.revision=? AND i.type=? AND i.matches<>'[]'
                   AND EXISTS (SELECT 1 FROM json_each(i.matches) WHERE value=?)"""
        with self.config.journal.db() as db:
            first = db.execute('SELECT i.id,i.state FROM inbox i WHERE '+where+' ORDER BY i.rowid LIMIT 1',
                               params).fetchone()
            if not first:
                return dict(event=None, letter=None)
            letter = None
            if 'send_inbox_message' in sub.get('tools', []):
                db.execute('ATTACH DATABASE ? AS mail', (str(self.config.mailbox.path),))
                letter = db.execute("""SELECT l.id,l.origin FROM mail.letters l JOIN inbox i ON i.id=l.origin
                                     WHERE l.subscription=? AND """+where+' ORDER BY l.rowid LIMIT 1',
                                    (sub['id'], *params)).fetchone()
        result = dict(event=first['state'], letter=letter['id'] if letter else None)
        if letter and first['id']!=letter['origin']:
            result['later'] = True
        if hasattr(secretary, 'conversations'):
            secretary = secretary.conversations.for_job(first['id'])
        with secretary.db() as db:
            job = db.execute('SELECT status FROM jobs WHERE id=?', (first['id'],)).fetchone()
        if job:
            result['job'] = job['status']
        return result

    def _change(self, owner, item, base, review, action):
        if action=='edit':
            request = dict(mode='connect', guide=review['guide'], baseRevision=base['revision'])
            candidate, updated = self.open(base, request)
            if updated['stamp']==review['stamp']:
                updated['restore'] = review['selection']
                updated['restoreSession'] = self.adapters[review['connector']].status(owner).get('session')
        else:
            request = dict(mode='pause', ids=[review['subscriptions'][0]['id']], baseRevision=base['revision'])
            candidate, updated = compile_request(base, request)
            updated['_resume'] = {k:item[k] for k in ('revision','request','preview','expected','saved')}
        ident = self.reviews.replace(item, base, request, candidate, updated)
        self.adapters[review['connector']].transfer(owner, ident)
        return dict(id=ident)

    def resume(self, item):
        previous = json.loads(item['preview']).get('_resume')
        if not previous:
            return None
        ident = secrets.token_hex(32)
        with self.config.journal.db() as db:
            db.execute("""UPDATE setup_reviews SET id=?,revision=?,request=?,preview=?,expected=?,state='saved',
                          saved=? WHERE id=?""", (ident, previous['revision'], previous['request'], previous['preview'],
                                                previous['expected'], previous['saved'], item['id']))
        return dict(id=ident, state='saved', savedRevision=previous['saved'])

    def handle(self, secretary, args):
        from . import workflow_sources, workflows
        fields = {k: v for k,v in args.items() if k not in ('op','action','id','threadId')}
        action, owner = args.get('action'), args.get('id')
        reviews = self.reviews
        with secretary.lock, self.config.lock:
            item = reviews._current(secretary, args)
            review = json.loads(item['preview'])
            if action == 'refreshSources' and not fields and review['mode'] == 'workflow':
                base = self.config.read()
                if (item['state'] != 'ready' or item['revision'] == base['revision'] or not base['secretary']['enabled']
                        or reviews._owner_version(secretary, item['event'], 'completed') is None):
                    raise ValueError('只能刷新尚未试配且来源已变化的流程卡')
                request = dict(mode='workflow', baseRevision=base['revision'], workflow=review['workflow'])
                _, updated = workflows.open_card(self.config, base, request)
                return dict(id=reviews.replace(item, base, request, None, updated))
            base = reviews._active(secretary, item, state='saved' if action=='pause' else 'ready')
            if action == 'selectSource':
                return workflow_sources.select(self, item, base, review, fields)
            if not review.get('guide'):
                raise ValueError('当前卡片没有可用的接入引导。')
            if review['mode']=='guided' and not fields and action in ('edit','pause'):
                return self._change(owner, item, base, review, action)
            if review['mode']!='connect':
                raise ValueError('请返回修改后再试配。')
            adapter = self.adapters[review['connector']]
            if action in ('stop','status'):
                # 即使引导文件已经替换或删除，也要能停止原卡的任务。
                return adapter.query(owner, action, fields, active=None)
            guide = self.library.load(review['guide'], review['stamp'])
            if action in ('authorize','login'):
                # 这里只启动异步任务或读取进度，目录查询在锁外执行。
                return adapter.query(owner, action, fields, active=lambda: self._valid(secretary, args, guide))
            if action=='preview' and set(fields)=={'selection'}:
                selection = fields['selection']
                parents = guide.collect(selection, directory_only=review.get('sourceOnly', False))['directory']
                request = dict(mode='guided', connector=guide.connector, guide=guide.id, stamp=guide.stamp,
                               baseRevision=base['revision'], selection=selection)
            elif action=='lookup' and set(fields)=={'directory','parents'}:
                role, parents = fields['directory'], fields['parents']
                if (not isinstance(role, str) or role not in guide.directories or not isinstance(parents, dict)
                        or set(parents)!=set(adapter.directories[role]['parents'])
                        or not all(isinstance(v, str) and 0<len(v)<=512 for v in parents.values())):
                    raise ValueError('请按引导选择对应的上级范围。')
            else:
                raise ValueError('请按引导提交目录选择或试配。')
            adapter.check(owner, parents)
            access = adapter.session(owner)

        if action=='preview':
            verified = adapter.verify(parents)
            if review.get('sourceOnly'):
                request, updated = workflow_sources.draft(self, base, item, selection, verified)
                candidate = None
            else:
                candidate, updated = guide.compile(base, selection, verified)
                updated['stamp'] = guide.stamp
        else:
            response = adapter.lookup(owner, role, parents)

        with secretary.lock, self.config.lock:
            current = reviews._current(secretary, args)
            reviews._active(secretary, current)
            if access!=adapter.session(owner):
                raise ValueError('登录状态已变化，请重新选择。')
            adapter.check(owner, parents)
            if action!='preview':
                return response
            self.library.load(guide.id, guide.stamp)
            ident = reviews.replace(current, base, request, candidate, updated)
            if review.get('sourceOnly'):
                adapter.cancel(owner)
            else:
                adapter.transfer(owner, ident)
            return dict(id=ident)
