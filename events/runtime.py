"""共享生命周期。实时来源管理自己的连接，运行层只负责版本、路由和工作线程。"""
import sys
import sqlite3
import threading

from .event_bus import EventBus
from .routing import DurableBus
from .adapters import Poller


class EventRuntime:
    def __init__(self, config, event_handler=None, *, streams=(), services=()):
        self.config = config
        self.event_handler = event_handler or (lambda event: None)
        self.streams = tuple(streams)
        self.services = tuple(services)
        self.applied_revision = 0
        self.journal = getattr(config, 'journal', None)
        self.poller = Poller(config, self.journal) if self.journal else None
        self.error = ''

    def snapshot(self):
        states = {}
        for stream in self.streams:
            states.update(stream.snapshot())
        if self.error:
            for state in states.values():
                state.update(state='error', error=self.error)
        if self.poller:
            states.update({key:dict(value) for key, value in self.poller.states.copy().items()})
            for sid, stamp in self.journal.latest().items():
                states.setdefault(sid, {'state':'connected', 'error':''})['lastEventAt'] = stamp
        return {'appliedRevision': self.applied_revision, 'sources': states}

    def apply(self, document):
        bus = (DurableBus(self.config, self.event_handler, document) if self.journal else
               EventBus.from_subscriptions(document['subscriptions'], self.event_handler))
        for stream in self.streams:
            stream.apply(document, bus)
        self.applied_revision = document['revision']

    def run(self, stopping):
        workers = []
        try:
            if self.journal:
                self.journal.recover(self.event_handler)
                workers.append(threading.Thread(target=self.poller.run, daemon=True,
                    args=(stopping, DurableBus(self.config, self.event_handler))))
            for service in self.services:
                workers.append(threading.Thread(target=service, daemon=True, args=(stopping, self.event_handler)))
            for worker in workers:
                worker.start()
            while not stopping.is_set():
                try:
                    document = self.config.read()
                except (OSError, sqlite3.Error):
                    self.error = '配置版本尚未写入，等待重试'
                    stopping.wait(1)
                    continue
                self.error = ''
                if document['revision'] != self.applied_revision:
                    self.apply(document)
                if not self.streams:
                    stopping.wait(.2)
                for stream in self.streams:
                    stream.step(.2 / len(self.streams))
        except Exception as exc:
            self.error = str(exc)
            print(f'实时接收运行失败：{exc}', file=sys.stderr, flush=True)
        finally:
            for stream in self.streams:
                stream.close()
            for worker in workers:
                if worker.is_alive() and stopping.is_set():
                    worker.join(timeout=2)
