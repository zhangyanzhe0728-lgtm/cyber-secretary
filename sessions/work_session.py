"""具备工作台工具的会话共用收件、回报、指令、授权范围和展示约定。"""
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import json

from .instructions import instruction_bundle
from .log import SessionLog
from .roles import role_config, role_of


class WorkspaceSession(SessionLog):
    def check_input(self, job):
        """配对设备只在本次授权存续期间可查询，重启、撤权或改派后不再提交。"""
        from events.impl.voice import REQUEST
        if self.identity_task_id == 'secretary' and REQUEST in job['event']:
            self.check_event(json.loads(job['event']))

    def check_event(self, event):
        from events.impl.voice import REQUEST
        if self.identity_task_id == 'secretary' and event.get('type') == REQUEST:
            portal = getattr(self.config, 'voice', None)
            if not portal:
                raise PermissionError('本次设备授权已结束，请重新配对')
            portal.check_job(role_of(self), self.target, event)

    def delegation_current(self, job):
        if self.identity_task_id == 'secretary':
            return True
        manager = getattr(self, 'agent_manager', None)
        return manager is not None and manager.can_submit(self, job)

    def enqueue(self, event, *, condition=None):
        value = asdict(event)
        with self.lock, self.config.lock if condition is not None else nullcontext(), self.db() as db:
            if condition is not None:
                # 恢复与首次投递共用校验。任务已写入但路由回执丢失时，只补原回执。
                if db.execute('SELECT 1 FROM jobs WHERE id=?', (event.id,)).fetchone():
                    return
                from configuration import ConfigurationConflict
                from events.routing import DeliveryExpired
                try:
                    self.config.setup.check_question(self, condition, receipt=(db, event.id))
                except ConfigurationConflict as exc:
                    raise DeliveryExpired('原问题已失效，回答未入队') from exc
            db.execute('INSERT OR IGNORE INTO jobs (id,event,status,created_at) VALUES (?,?,?,?)',
                       (event.id, json.dumps(value, ensure_ascii=False), 'pending', datetime.now(timezone.utc).isoformat()))
        self.notify_work()

    def enqueue_report(self, event, expected_thread_id):
        """只响应显式回报调用；目标绑定与入队去重使用同一锁和事务。"""
        value = asdict(event)
        with self.lock, self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT event FROM jobs WHERE id=?', (event.id,)).fetchone()
            if existing:
                previous = json.loads(existing['event'])['data']
                if any(previous.get(key) != value['data'].get(key) for key in ('taskId', 'targetThreadId', 'result')):
                    raise ValueError('相同 requestKey 不能用于不同回报')
                return False
            if self.thread_id != expected_thread_id or self.rebuild_state['state'] in ('pending', 'running'):
                raise ValueError('发起会话已变化或正在归档，回报未入队，不会发送到新会话')
            if db.execute('SELECT 1 FROM archives WHERE thread_id=?', (expected_thread_id,)).fetchone():
                raise ValueError('发起会话已归档，回报未入队')
            db.execute('INSERT INTO jobs (id,event,status,created_at) VALUES (?,?,?,?)',
                       (event.id, json.dumps(value, ensure_ascii=False), 'pending', datetime.now(timezone.utc).isoformat()))
        self.notify_work()
        return True

    def settings(self):
        document = self.config.read()
        if self.identity_task_id == 'secretary':
            document = role_config(document, role_of(self))
        settings = deepcopy(document['secretary'])
        if self.agent_bridge:
            settings['_agentTools'] = [tool for tool in document.get('agentTools', [])
                                       if tool['id'] in settings.get('availableTools', settings.get('_availableTools', []))]
            events = settings['mcpServers']['events']
            if self.identity_task_id == 'secretary':
                from integrations.external import exposed
                ext = [d for d,_ in exposed(document)]
                if ext:
                    events['_extensions'] = ext
                if any(s.get('grants') and s['enabled'] for s in document.get('subscriptions', [])):
                    events['_origin'] = True
                if any(s.get('delivery') == 'group' and s['enabled'] for s in document.get('subscriptions', [])):
                    events['_groupNotice'] = True
                if any(s.get('delivery') == 'self' and s['enabled'] for s in document.get('subscriptions', [])):
                    events['_selfNotice'] = True
            events['tools'] = [tool for tool in events['tools'] if tool['name'] in settings.get('availableTools', settings.get('_availableTools', []))]
        return settings

    def prompt(self, job):
        return json.dumps(json.loads(job['event']), ensure_ascii=False, separators=(',', ':'))

    def instruction_preview(self, settings=None):
        return instruction_bundle(settings or self.settings(), self.thread_id, self.identity_task_id,
                                  getattr(self, 'caller_context', None), bool(self.agent_bridge))
