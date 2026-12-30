"""直连模型的助手。复用按轮会话、工具授权和锁，不持有业务配置。"""
from dataclasses import asdict
import time

from .agent_cli import ConnectionIssue, RejectedRequest, ToolAssistant, TextAssistant
from .model_protocol import Completion, converse
from .model_store import valid_id


class ModelAccess:
    """常规刷新与切换只读本机状态，不试发模型请求。"""
    def __init__(self, engine, stopping):
        self.engine = engine
        self.stopping = stopping

    @property
    def generation(self):
        return self.engine.status()['version']

    def handle(self, data):
        if set(data) != {'action'} or data['action'] not in ('status', 'check'):
            raise ValueError('请使用模型 API 连接设置')
        return self.describe(self.engine.status())

    @staticmethod
    def describe(state):
        ready = state['ready']
        return dict(phase='ready' if ready else 'keyRequired', disconnected=not ready,
                    **({'inherited': True} if state.get('inherited') else {}),
                    quota='limited' if state['used'] >= state['limit'] else 'available',
                    attempt=str(state['version']))

    def check_now(self):
        return self.handle({'action': 'check'})

    def check_for_resume(self):
        """由本人核对迁入时验证原凭据可取，不向模型提交业务或测试请求。"""
        state = self.engine.status()
        if state['ready']:
            try:
                self.engine.store.read_key(self.engine.endpoint, self.engine.key, state['version'])
            except ConnectionIssue:
                return dict(phase='keyRequired', disconnected=True)
        return self.describe(state)

    def consume_check(self, attempt):
        return not self.stopping.is_set() and self.check_now()['attempt'] == attempt

    def connection_lost(self, generation, phase):
        if phase == 'keyRequired':
            self.engine.store.unavailable(self.engine.key, generation)

    def close(self):
        pass


class Model:
    def __init__(self, store, key, endpoint):
        self.store, self.key, self.endpoint = store, key, endpoint
        self.short_label = endpoint.name
        self.label = endpoint.name if endpoint.name == endpoint.model else endpoint.name + ' · ' + endpoint.model

    def status(self):
        return self.store.status(self.key)

    def profile(self):
        return dict(modelApi=asdict(self.endpoint))

    def installed(self):
        return self.status()['ready']

    def paused(self):
        state = self.status()
        return not state['ready'] or state['used'] >= state['limit']

    def access(self, stopping):
        return ModelAccess(self, stopping)

    def _run(self, prompt, before_send, cancel, deadline, tools=None):
        state = self.status()
        if not state['ready']:
            raise ConnectionIssue('keyRequired')

        def reserve():
            self.store.reserve(self.key, state['version'])
            # 回填前可能等待用量库。恢复后再次确认本轮仍然生效。
            if tools is not None and tools.started:
                authorize()
                try:
                    tools.guard()
                except PermissionError:
                    raise ConnectionIssue('restricted') from None
                tools.check_submission(follow_up=True)

        def authorize(issue=ConnectionIssue):
            current = self.status()
            if not current['ready'] or current['version'] != state['version']:
                raise issue('keyRequired')

        def submit(charge):
            before_send(charge)
            # 队列事务可能等待读者释放锁。提交完成后再核对，绝不把过期凭据交给网络层。
            authorize(RejectedRequest)
            # 凭据检查也可能等待账本解锁。首个请求还没出站，停用时可保留在原队列。
            if tools is not None:
                if not tools.workspace_enabled:
                    raise RejectedRequest('disabled')
                tools.check_submission()

        try:
            secret = self.store.read_key(self.endpoint, self.key, state['version'])
            client = Completion(self.endpoint, secret, cancel, deadline, reserve, submit)
            return converse(client, prompt, tools, authorize)
        except ConnectionIssue as exc:
            # 构造提示期间用户可能更新了密钥。鉴权失败只作用于实际读取的版本。
            exc.generation = state['version']
            raise


class ToolModel(Model, ToolAssistant):
    output_types = ('text',)

    def run_turn(self, prompt, before_send, cancel, timeout, tools):
        return self._run(prompt, before_send, cancel, tools.deadline, tools)


class TextModel(Model, TextAssistant):
    def complete(self, prompt, before_send, cancel):
        return self._run(prompt, before_send, cancel, time.monotonic() + 120)


def adapter(store, key, endpoint):
    if valid_id(key):
        return ToolModel(store, key, endpoint)
    if valid_id(key, text=True):
        return TextModel(store, key, endpoint)
    raise ValueError('模型连接标识无效')
