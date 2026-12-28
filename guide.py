"""给配置 Agent 的增量配置入口。离线检查不创建工作台、写配置或调用任何服务。"""
import argparse
from copy import deepcopy
from http.client import HTTPConnection, HTTPException
from importlib import metadata
import json
from pathlib import Path
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / 'data' / 'config.json'


def doctor():
    packages = {}
    platform_packages = {'win32': ['pywin32'], 'darwin': ['keyring']}
    for name in ['regex', 'tzdata', 'Pillow', 'httpx', 'mcp'] + platform_packages.get(sys.platform, []):
        try:
            packages[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            packages[name] = None
    with sqlite3.connect(':memory:') as conn:
        try:
            conn.execute('''SELECT unixepoch(), json_extract('{"ok":1}', '$.ok')''')
            sqlite_core = True
        except sqlite3.Error:
            sqlite_core = False
        try:
            conn.execute("CREATE VIRTUAL TABLE docs USING fts5(body, tokenize='trigram')")
            search = True
        except sqlite3.Error:
            search = False
    assistants = {}
    if sys.version_info >= (3, 11) and packages['regex']:
        try:
            from sessions.agent_cli import registered
            for engine in registered():
                assistants[engine.key] = engine.installed()
        except (ImportError, RuntimeError, OSError):
            pass
    from vendor.dingtalk import installed
    return dict(system=sys.platform, sqlite=sqlite3.sqlite_version, sqliteCore=sqlite_core,
                python=sys.version.split()[0], pythonSupported=sys.version_info >= (3, 11),
                packages=packages, recordsSearch=search, assistantsFound=assistants,
                codexFound=assistants.get('codex',False), dingtalkFound=installed(),
                note='仅检查本机安装情况，未验证登录、网络、模型或外部授权。')


def catalog():
    from events import adapters
    from events.catalog import event_types
    from sessions.config import session_defaults
    from sessions.tools import TOOL_DEFINITIONS
    from integrations import external  # 注册本地工具
    return dict(sources={k: a.settings for k, a in adapters.sources.items()},
                alternateSettings={k:a.alternate_settings for k,a in adapters.sources.items() if a.alternate_settings},
                events=[dict(type=t['type'], source=t['sourceKind'], filters=t.get('sourceFilter', {}),
                             restricted=t.get('restricted', False),
                             fields=[f['path'] for f in t['fields'] if f['matchable']]) for t in event_types()],
                builtin=[t['name'] for t in TOOL_DEFINITIONS], agentDefaults=session_defaults(),
                local=[t for t, _ in adapters.tools.values() if not t.get('ownerOnly')],
                ownerOnly=[t['publicName'] for t, _ in adapters.tools.values() if t.get('ownerOnly')])


class Local:
    """直连本机，不跟随跳转，不向其他工作台写入。"""
    def __init__(self, port):
        if not 1 <= port <= 65535:
            raise ValueError('端口无效')
        self.port = port
        info = self.request('starter')
        if info.get('format') != 1 or Path(info['configPath']) != DEFAULT_CONFIG.resolve():
            raise ValueError('该服务不属于当前目录的默认工作台，请核对目录和端口')
        self.path = DEFAULT_CONFIG

    def request(self, route, document=None):
        conn = HTTPConnection('127.0.0.1', self.port, timeout=45 if route == 'config' and document else 8)
        try:
            data = None if document is None else json.dumps(document, ensure_ascii=False, allow_nan=False).encode()
            conn.request('GET' if data is None else 'POST', '/api/' + route, body=data,
                         headers={'Content-Type': 'application/json', 'X-Event-Config': '1'})
            response = conn.getresponse()
            if response.status == 409 and route == 'config':
                raise ValueError('配置版本或助手连接状态已变化，请核对工作台中的当前版本和所选助手的登录状态')
            if response.status != 200:
                raise ValueError(f'{route} HTTP {response.status}。请核对服务版本、目录与最新配置，勿盲目重试')
            return json.load(response)
        finally:
            conn.close()

    def status(self):
        doc = self.request('config')
        state = self.request('secretary/status')
        tools = self.request('secretary/tools-status')
        status = self.request('status')
        return dict(revision=doc['revision'], appliedRevision=status['appliedRevision'],
                    automationProvider=state.get('automationProvider', doc.get('automationProvider')),
                    enabled=doc['secretary']['enabled'], jobs=state['counts'], toolsStatus=tools['state'],
                    sources=[dict(id=s['id'], kind=s['kind'],
                                  state=status['sources'].get(s['id'], {}).get('state')) for s in doc['sources']],
                    subscriptions=[dict(id=s['id'], enabled=s['enabled'], type=s['match']['type'],
                                        source=s['match']['sourceId'], delivery=s.get('delivery', 'ask'))
                                   for s in doc['subscriptions']],
                    agents=[a['name'] for a in doc['agentTools'] if a['enabled']],
                    local=doc.get('extensions', {}).get('local', []),
                    mcp=[p['name'] for p in doc.get('extensions', {}).get('mcp', []) if p['enabled']])

    def save(self, original, candidate):
        from configuration import validate_config
        validate_config(candidate)
        rev = original['revision']
        if original != candidate:
            saved = self.request('config', candidate)
            rev += 1
            if saved != dict(candidate, revision=rev) or self.request('config') != saved:
                raise ValueError('保存结果与预期不一致，请检查配置历史')
        end = time.monotonic() + 6
        while self.request('status')['appliedRevision'] != rev:
            if time.monotonic() > end:
                raise ValueError(f'已保存 v{rev}，事件接收尚未确认应用，请检查状态，不要重复写入')
            time.sleep(.15)
        return dict(changed=original != candidate, appliedRevision=rev,
                    note='已核对配置及接收版本。请另行核实工具加载、实际处理和交付结果。')


def unique_objects(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('JSON 包含重复键，请修正后重试')
        result[key] = value
    return result


def append_items(current, items, key='id', *, resume=False):
    known = {item[key]: item for item in current}
    seen = set()
    for item in items:
        ident = item[key]
        if ident in seen:
            raise ValueError(f'方案中标识重复：{ident}')
        seen.add(ident)
        old = known.get(ident)
        if old is None:
            current.append(deepcopy(item))
        elif old == item:
            continue
        elif resume and dict(old, enabled=True) == item:
            old['enabled'] = True
        else:
            raise ValueError(f'同名配置内容不同，未覆盖：{ident}。请复用已有引用或从工作台修改')


def prepare(base, plan, *, config=None):
    """构建拟启用的完整配置。工具选择沿用运行层的注册名和配置校验。"""
    from configuration import check_manual_changes, validate_config
    from sessions.tools import TOOL_DEFINITIONS
    from sessions.config import session_defaults
    keys = {'accounts', 'sources', 'subscriptions', 'samples', 'local', 'mcp', 'agentTools', 'availableTools'}
    if (not isinstance(plan, dict) or plan.keys() - keys or not plan.get('subscriptions')
            or not plan.get('samples') or not all(isinstance(v, list) for v in plan.values())):
        raise ValueError('方案必须包含订阅和样本，各项均为数组，请查看 examples')
    doc = deepcopy(base)
    append_items(doc['dingtalk']['accounts'], plan.get('accounts', []))
    append_items(doc['sources'], plan.get('sources', []))
    agents = [{**session_defaults(), 'projects': [], **a} for a in plan.get('agentTools', [])]
    append_items(doc['agentTools'], agents)
    ext = doc.setdefault('extensions', {})
    append_items(ext.setdefault('mcp', []), plan.get('mcp', []), 'name')
    for key in plan.get('local', []):
        if key not in ext.setdefault('local', []):
            ext['local'].append(key)
    secretary = doc['secretary']
    for key in plan.get('availableTools', []):
        if key not in secretary['availableTools']:
            secretary['availableTools'].append(key)
        builtin = next((t for t in TOOL_DEFINITIONS if t['name'] == key), None)
        events = secretary['mcpServers']['events']
        if builtin and not any(t['name'] == key for t in events['tools']):
            events['tools'].append(deepcopy(builtin))
    subscriptions = plan['subscriptions']
    for sub in subscriptions:
        if 'enabled' in sub or not sub.get('rules') or not sub.get('delivery'):
            raise ValueError('方案订阅必须显式提供 rules 和 delivery，启停由配置助手管理')
    append_items(doc['subscriptions'], [dict(s, enabled=True) for s in subscriptions], resume=True)
    validate_config(doc)
    check_manual_changes(base, doc, config)
    return doc

def inspect_plan(doc, plan):
    from events.routing import conflict
    from configuration import assess_sample, missing_tools
    targets = {sub['id']: sub for sub in doc['subscriptions']
               if sub['id'] in {s['id'] for s in plan['subscriptions']}}
    coverage = {key: set() for key in targets}
    missing = {key: sorted(missing_tools(doc, sub)) for key, sub in targets.items()}
    checks = []
    for i, sample in enumerate(plan['samples'], 1):
        event, want = sample['event'], sample['hits']
        if not isinstance(event.get('data'), dict) or not isinstance(want, list):
            raise ValueError(f'样本 {i} 缺少 data 对象或 hits 列表')
        _, matches = assess_sample(doc, event)
        hits = sorted(s['id'] for s in matches)
        if hits != sorted(want) or conflict(matches):
            raise ValueError(f'样本 {i} 命中不符或交付冲突，实际命中 {hits}')
        for key, sub in targets.items():
            match = sub['match']
            if event['type'] != match['type']:
                continue
            if key not in hits:
                coverage[key].add(False)
                continue
            if missing[key]:
                raise ValueError(f'订阅 {key} 试配失败，缺少工具 {missing[key]}')
            coverage[key].add(True)
        checks.append(dict(sample=i, hits=hits))
    for key, covered in coverage.items():
        if covered != {True, False}:
            raise ValueError(f'请为 {key} 提供相同事件类型的命中和不命中样本')
    return dict(baseRevision=doc['revision'], samples=checks,
                subscriptions=[dict(id=s['id'], source=s['match']['sourceId'], type=s['match']['type'],
                                    delivery=s['delivery'], tools=s.get('tools', []),
                                    autoTools=s.get('autoTools', [])) for s in targets.values()],
                local=plan.get('local', []), availableTools=plan.get('availableTools', []),
                mcp=[p['name'] for p in plan.get('mcp', [])],
                agents=[a['name'] for a in plan.get('agentTools', [])],
                secretaryEnabled=doc['secretary']['enabled'],
                note='本地匹配和静态工具检查通过。未验证身份、网络、模型或真实执行。')


def execute(args):
    if args.action == 'doctor':
        return doctor()
    if args.action == 'catalog':
        return catalog()
    from configuration import check_schedule_changes, initial_config
    from events.impl.chat import CHAT_SUBSCRIPTION, has_active_automations
    server = Local(args.port) if args.port is not None else None
    if args.action == 'inspect':
        return server.status()
    base = server.request('config') if server else initial_config()
    if args.action in ('apply', 'pause') and args.revision != base['revision']:
        raise ValueError('版本已变化，请重新 inspect 并在线试配')
    if args.action == 'pause':
        candidate = deepcopy(base)
        selected = set(args.ids)
        if CHAT_SUBSCRIPTION['id'] in selected:
            raise ValueError('内置对话仅由本人发送触发。如需停用秘书，请在秘书配置中操作')
        if selected - {s['id'] for s in candidate['subscriptions']}:
            raise ValueError('订阅不存在，未改动配置')
        for sub in candidate['subscriptions']:
            if sub['id'] in selected:
                sub['enabled'] = False
        return dict(server.save(base, candidate), paused=sorted(selected),
                    caution='暂停不删除记录、撤销全局权限或终止已入队的任务。')
    plan = json.loads(args.plan.read_text('utf-8-sig'), object_pairs_hook=unique_objects)
    candidate = prepare(base, plan, config=server)
    check_schedule_changes(base, candidate)
    # 首次启用显式选择的助手也必须参与试配。保存前仍核对原工作台、权限和连接状态。
    requested = getattr(args, 'assistant', None)
    if requested is not None:
        candidate['automationProvider'] = requested
    result = inspect_plan(candidate, plan)
    if args.action == 'check':
        return dict(result, mode='live-preview' if server else 'offline-preview')
    if not base['secretary']['enabled']:
        if not args.start_secretary:
            raise ValueError('秘书尚未启用，确认登录、授权和在途任务后才能加 --start-secretary')
        state = server.request('secretary/status')
        jobs = state['counts']
        if any(jobs.get(k) for k in ('pending', 'running', 'uncertain')) or has_active_automations(base):
            raise ValueError('已有启用订阅或积压任务，请从工作台核对并单独启用秘书')
        candidate['secretary']['enabled'] = True
    from sessions.agent_cli import registered
    from vendor.dingtalk import installed
    if requested is not None:
        if not args.start_secretary or base['secretary']['enabled']:
            raise ValueError('只在首次启用时指定执行助手。切换已有执行助手请在秘书配置中确认')
        if not state.get('initialProcessor') and requested != state.get('automationProvider'):
            raise ValueError('工作台已使用过其他执行助手，请在秘书配置中核对并切换')
        if base.get('automationProvider', requested) != requested:
            raise ValueError('已指定其他执行助手，请在秘书配置中核对')
    provider = candidate.get('automationProvider')
    engine = next((cli for cli in registered() if (cli.key == provider if provider else cli.primary_queue)), None)
    if engine:
        if engine.text_only or not engine.installed():
            raise ValueError('请先在秘书配置中选择并安装自动任务助手')
    else:
        # 连接在工作台验证，配置助手只核对已登记的能力，不读取或探测密钥。
        choices = server.request('secretary/status?scope=conversation')['conversation']['providers']
        if not any(p['id'] == provider and p.get('modelApi') and not p['textOnly']
                   and p.get('phase') == 'ready' and p.get('quota') != 'limited' for p in choices):
            raise ValueError('请在工作台验证模型的工具调用能力并核对每日上限')
    dingtalk_ids = {s['id'] for s in candidate['sources'] if s['kind'] == 'dingtalk'}
    uses_dingtalk = (plan.get('accounts') or any(s['id'] in dingtalk_ids for s in plan.get('sources', []))
                     or any(s['match']['sourceId'] in dingtalk_ids or s.get('delivery') in ('self', 'group', 'origin')
                            for s in plan['subscriptions']))
    if uses_dingtalk and not installed():
        raise ValueError('请先安装并登录钉钉 CLI')
    return dict(server.save(base, candidate), subscriptions=list(s['id'] for s in plan['subscriptions']))


def main():
    parser = argparse.ArgumentParser(description='增量配置。先离线试配，再核对目标工作台和授权。')
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('doctor', help='只检查本机依赖')
    sub.add_parser('catalog', help='列出事件契约及注册工具')
    for name, help_text in [('inspect', '查看工作台摘要'), ('check', '试配，无端口时使用空配置'),
                            ('apply', '明确批准后启用方案'), ('pause', '暂停指定订阅')]:
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument('--port', type=int, required=name != 'check')
        if name in ('check', 'apply'):
            cmd.add_argument('plan', type=Path)
        if name in ('apply', 'pause'):
            cmd.add_argument('--revision', type=int, required=True)
        if name == 'apply':
            cmd.add_argument('--activate', action='store_true', required=True, help='已确认启用方案及所列权限')
            cmd.add_argument('--start-secretary', action='store_true', help='同时启用此前停用的秘书')
            cmd.add_argument('--assistant', help='首次启用时指定已连接的自动任务助手，例如 codebuddy')
        if name == 'pause':
            cmd.add_argument('ids', nargs='+')
    try:
        print(json.dumps(execute(parser.parse_args()), ensure_ascii=False, indent=2))
    except (OSError, HTTPException, RuntimeError, ValueError, KeyError, TypeError, AttributeError, ImportError) as exc:
        parser.exit(1, f'未确认完成。{exc}\n若已请求保存，请先 inspect 并核对配置历史。\n')


if __name__ == '__main__':
    main()
