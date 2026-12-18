"""完全合成的多组织目录。隔离真实命令，包括安装、授权和消息通道。"""
from contextlib import ExitStack
from unittest.mock import patch


class Directory:
    def __init__(self):
        self.installed = True
        self.logged_in = True
        self.login_result = True
        self.calls = []
        self.alias = '示例工作室'
        self.left = False
        self.partial = False
        self.mismatch = False

    def run(self, args, account=None):
        identity = account.profile if account else None
        self.calls.append((args[0], args[1], identity))
        if args[:2] == ['profile', 'list']:
            choices = [dict(corpId='demo', userId='a', profile='demo:a', corpName=self.alias, userName='小林'),
                       dict(corpId='second', userId='b', profile='second:b', corpName='云帆工作室', userName='小林')]
            return dict(success=True, profiles=choices if self.logged_in else [])
        assert self.logged_in and identity in ('demo:a', 'second:b')
        first = identity == 'demo:a'
        if args[:2] == ['auth', 'status']:
            org, uid = identity.split(':')
            return dict(success=True, authenticated=True, corp_id='changed' if self.mismatch else org, user_id=uid)
        if args[:2] == ['chat', 'list-all-conversations']:
            groups = [dict(openConversationId='c-101', singleChat=False, title='项目协作群', memberCount=32),
                      dict(openConversationId='c-202', singleChat=False, title='项目协作群', memberCount=8),
                      dict(openConversationId='private', singleChat=True, title='不可见单聊')]
            if not first:
                groups = [dict(openConversationId='c-303', singleChat=False, title='设计评审群')]
            return dict(success=True, result=dict(conversationList=groups),
                        paging=dict(sourceExhausted=not self.partial))
        if args[:2] == ['chat', '+chat-members-list']:
            group = args[args.index('--conversation-id') + 1]
            assert group in (('c-101','c-202') if first else ('c-303',))
            people = [('u-01', '程诺'), ('u-02', '陈晨'), ('u-03', '赵岚'), ('u-04', '陈晨')]
            if self.left:
                people = people[1:]
            if group != 'c-101':
                people = [('u-05', '许晨')]
            return dict(users=[dict(openDingtalkId=k, memberGroupNick=v) for k,v in people], complete=not self.partial)
        raise AssertionError(args[:2])

    def install(self):
        self.calls.append('install')
        self.installed = True

    def login(self, stop, active):
        self.calls.append('login')
        self.logged_in = self.login_result
        return 'demo:a' if self.login_result else None

    def mocks(self):
        stack = ExitStack()
        for module in ('integrations.dingtalk_access', 'integrations.dingtalk'):
            stack.enter_context(patch(module + '.run_cli', self.run))
        for module in ('integrations.dingtalk_access', 'integrations.setup_plan'):
            stack.enter_context(patch(module + '.installed', lambda: self.installed))
        stack.enter_context(patch('integrations.dingtalk_access.install', self.install))
        stack.enter_context(patch('integrations.dingtalk_access._login', self.login))
        stack.enter_context(patch('integrations.dingtalk.DingTalkStream.start', self.start))
        return stack

    def start(self):
        self.calls.append('stream')


def alternative_guide():
    """直接读取发给用户的第二份 JSON，不为测试改写任何步骤。"""
    import json
    from integrations.setup_guides import BUILTINS
    return json.loads((BUILTINS / 'examples' / 'digest.json').read_text('utf-8'))
