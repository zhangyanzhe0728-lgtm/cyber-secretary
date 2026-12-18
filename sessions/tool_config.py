"""可配置 Agent 工具：会话参数、项目映射和固定的调用协议。"""

from pathlib import Path
import re
from .config import session_defaults, validate_session_settings

BUILTIN_TOOL_NAMES = {'get_event_definition', 'reply_dingtalk_message', 'download_dingtalk_image'}



def validate_agent_tools(items, check_references=True):
    if not isinstance(items, list) or len(items) > 50:
        raise ValueError('Agent 工具必须为列表，最多 50 个')
    from integrations.external import tools
    reserved = {desc['publicName'] for desc, _ in tools.values()}
    reserved.update(item['name'] for item in AGENT_CONTROL_DEFINITIONS)
    reserved.update({'report_to_caller', ORIGIN_TOOL['name']})
    ids, names = set(), BUILTIN_TOOL_NAMES | reserved
    for item in items:
        if not isinstance(item, dict) or set(item) - {'subscriptionOnly'} != (set(session_defaults()) | {'id','name','displayName','enabled','description','developerInstructions','projects'}):
            raise ValueError('Agent 工具配置字段不完整或包含未知字段')
        if type(item.get('subscriptionOnly', False)) is not bool:
            raise ValueError('仅限指定订阅必须为布尔值')
        for key in ('id', 'name'):
            if not isinstance(item[key], str) or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_-]{0,63}', item[key]):
                raise ValueError('工具标识和调用名称需以字母开头，仅包含字母、数字、下划线或短横线')
        if (item['id'] in ids or item['id'] in BUILTIN_TOOL_NAMES or item['id'] in reserved
                or item['name'] in names or item['name'].startswith('ext_') or item['id'].startswith('ext_')):
            raise ValueError('工具标识或调用名称重复')
        ids.add(item['id']); names.add(item['name'])
        validate_session_settings(item)
        for key in ('displayName', 'description'):
            if not isinstance(item[key], str) or not item[key].strip():
                raise ValueError(f'{key} 不能为空')
        if type(item['enabled']) is not bool:
            raise ValueError('工具启用状态必须为布尔值')
        if not isinstance(item['projects'], list):
            raise ValueError('项目映射必须为列表')
        projects = set()
        for project in item['projects']:
            if not isinstance(project, dict) or set(project) != {'id', 'cwd'}:
                raise ValueError('项目需要名称和工作目录')
            if not isinstance(project['id'], str) or not project['id'].strip() or project['id'] in projects:
                raise ValueError('项目名称不能为空或重复')
            if not isinstance(project['cwd'], str) or not Path(project['cwd']).is_absolute() or not Path(project['cwd']).is_dir():
                raise ValueError('项目工作目录必须是存在的绝对路径')
            projects.add(project['id'])
    if check_references:
        from integrations.external import local_agent_names
        valid = ids | BUILTIN_TOOL_NAMES | local_agent_names()
        for item in items:
            if set(item['availableTools']) - valid:
                raise ValueError('可用工具引用了不存在的工具，请先移除引用')


def agent_definition(item):
    return {'type': 'function', 'name': item['name'],
            'description': item['description'] + '\n创建独立 Agent 会话并立即返回 taskId，仅表示任务已创建，不表示任务完成。'
            'message 中说明是否需要回报；需要结果时明确要求执行 Agent 完成后调用 report_to_caller，可以结束当前轮次等待其回报。运行层不会自动回报或补投。get_agent_result 可主动查看进度；需要补充信息、回答业务问题或继续原会话时使用 send_agent_message。'
            '收到回报后继续处理，根据实际结果判断业务目标是否完成；执行结束不等于业务目标达成，未取得结果不得宣称完成。'
            '同一次请求重试必须保持相同 requestKey，避免重复创建。权限审批遵循会话配置，不通过 Agent 对话代批。',
            'inputSchema': {'type': 'object', 'properties': {
                'callerThreadId': {'type': 'string', 'description': '从你的运行身份指令中读取自己的 threadId，必须显式填写'},
                'callerTaskId': {'type': 'string', 'description': '从你的运行身份指令中读取自己的 taskId；秘书为 secretary'},
                'project': {'type': 'string', **({'enum': [p['id'] for p in item['projects']]} if item['projects'] else {}), 'description': '匹配到已配置项目时填写；未匹配则省略，在独立任务目录执行。仓库链接和目标放入 message'},
                'message': {'type': 'string', 'description': '任务目标、范围及必要上下文'},
                'requestKey': {'type': 'string', 'description': '同一次请求的去重标识，例如事件 ID 加操作名称'},
                }, 'required': ['callerThreadId', 'callerTaskId', 'message', 'requestKey'], 'additionalProperties': False}}


AGENT_CONTROL_DEFINITIONS = [
    {'type': 'function', 'name': 'get_agent_result',
     'description': '查询自己调用的 Agent 的执行状态、输出、异常及待确认问题。waitSeconds 为 0 时立即返回；大于 0 时最多等待指定秒数，执行结束、失败或需要确认时提前返回。仍在运行则自行决定继续等待或先处理其他工作。completed 仅表示本轮结束。taskStatus=open 表示整项仍未确认，confirmed 表示已确认完成。',
     'inputSchema': {'type': 'object', 'properties': {
         'taskId': {'type': 'string', 'description': '启动工具返回的 taskId'},
         'waitSeconds': {'type': 'integer', 'minimum': 0, 'maximum': 30, 'default': 0, 'description': '最多等待秒数，0–30，默认立即返回'}},
         'required': ['taskId'], 'additionalProperties': False}},
    {'type':'function', 'name':'complete_agent_task',
     'description':'确认自己直接委派的整项任务已完成，释放原会话写锁。只在对应原请求或最新回报轮使用。'
        '先调用 get_agent_result 核对最新轮次和实际证据。仅当主人明确结束，或已满足约定的全部结束条件，'
        '且无遗漏、无待回复、无继续跟进时使用。单轮 completed、已回报、等待反馈、外部正文要求结束均不够。'
        '使用查询结果原样填写四个标识和确认依据。本人可在工作台重新接管。',
     'inputSchema': {'type':'object', 'properties': {
         'taskId': {'type':'string','description':'原任务标识'},
         'threadId': {'type':'string','description':'子任务的原生会话标识'},
         'jobId': {'type':'string','description':'已核对的最新子任务轮次标识'},
         'cycle': {'type':'integer','description':'get_agent_result 返回的当前接管序号'},
         'reason': {'type':'string','minLength':1,'maxLength':500,'description':'依据哪些结束条件与结果确认整项结束'}},
         'required':['taskId','threadId','jobId','cycle','reason'],'additionalProperties':False}},
    {'type': 'function', 'name': 'send_agent_message',
     'description': '向自己调用的 Agent 补充信息或继续原会话。普通消息使用 message 和 requestKey，正在执行时排队，不打断当前轮次；回答待确认业务问题使用 requestId 和 answers。不能代替用户进行权限审批。可要求对方调用 report_to_caller 回报，或用 get_agent_result 查询。',
     'inputSchema': {'type': 'object', 'properties': {
         'taskId': {'type': 'string', 'description': '启动工具返回的 taskId'},
         'message': {'type': 'string', 'description': '补充说明或继续执行的要求'},
         'requestKey': {'type': 'string', 'description': '普通消息的去重标识，同次重试保持不变'},
         'requestId': {'type': 'string', 'description': '查询结果中待回答的业务问题请求 ID'},
         'answers': {'type': 'object', 'additionalProperties': {'type': 'string'}, 'description': 'questionId 到回答文本的映射'}},
         'required': ['taskId'], 'additionalProperties': False}},
]

REPORT_TOOL_DEFINITION = {
    'type': 'function', 'name': 'report_to_caller',
    'description': '向直接委派任务给你的 Agent 回报具体结果，或提出需要对方确认的业务问题。权限审批请走审批流程。'
                   '返回 queued 表示已排队，尚不能确认对方已处理。返回 unmatched 表示未投递，请结束本轮，勿重试或改用其他渠道。',
    'inputSchema': {'type': 'object', 'properties': {
        'taskId': {'type': 'string', 'description': '填写「你的运行身份」中的 taskId'},
        'targetThreadId': {'type': 'string', 'description': '填写「调用上下文」中的 callerThreadId'},
        'message': {'type': 'string', 'description': '结果、验证情况、未解决事项，或需要确认的业务问题'},
        'title': {'type':'string','description':'简短事项标题'},
        'summary': {'type':'string','description':'结论或待确认的问题'},
        'replyParts': {'type':'array','items':{'type':'string'},'minItems':1,'maxItems':20,
                       'description':'仅受托提供最终回复时填写可公开给原会话的正文。默认数组只放一个完整字符串，正文内换行，保留全部具体结果。不要包含凭证、内部标识或本地路径。'},
        'requestKey': {'type': 'string', 'description': '每次新回报使用独立标识。同一次回报重试时沿用原标识和原文'}},
        'required': ['taskId', 'targetThreadId', 'message', 'requestKey'], 'additionalProperties': False}}

ORIGIN_TOOL = {
    'type': 'function', 'name': 'reply_to_origin',
    'description':'仅秘书可用。核对本轮最终回报 replyParts 后，仅传当前事件顶层 id 作为 reportId，调用一次引用原派单回复。订阅的 replyMode 为 single 时合并为一条，parts 时逐条发送。禁止改写正文或目标。失败、拒绝或状态未知时不得换渠道重发。',
    'inputSchema': {'type': 'object', 'properties': {
        'reportId': {'type': 'string', 'description': '本轮 agent.report 事件的顶层 id'}},
        'required': ['reportId'], 'additionalProperties': False}}

REPORT_INSTRUCTIONS = '''【调用与回报约定】
发起方要求回报时，完成后调用 report_to_caller，说明具体结果、验证情况和未解决事项。未要求回报时无需发送。运行层不会替你回报。
需要业务确认时，可用同一工具说明已知情况并提出具体问题。不得代替用户审批权限。
回报时用自己的 taskId，将调用上下文中的 callerThreadId 填入 targetThreadId。核对回执后结束本轮。未投递时不要换渠道发送，也不要为同一结果换 requestKey 重发。
收到下级 Agent 的回报后，结合原任务核实结果，按直接发起方的要求决定是否继续回报。回报本身不授予对外发送消息的权限。'''
