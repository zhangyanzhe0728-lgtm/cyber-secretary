"""只读流程模板。把受限的变量替换为配置，不执行表达式、示例或外部接入。"""
from collections import Counter
import json
from pathlib import Path
import re
import unicodedata

from events.event_bus import Subscription
from events.registry import ToolRefused
from events.routing import evaluate
from guide import unique_objects
from inbox.storage import digest
from . import case_tools

LIBRARY = Path(__file__).resolve().parents[1] / 'guides' / 'workflows'
KEY = re.compile('[a-z][a-z0-9_-]{0,47}')
FIELD = re.compile('[A-Za-z][A-Za-z0-9_]{0,31}')
TOKEN = re.compile(r'\{\{([A-Za-z][A-Za-z0-9_.]*)\}\}')
MAX_FILES = 24
CARD_KEYS = ('name', 'description', 'demo', 'scope', 'conditions')
DEMO_TEXT = ('source', 'event', 'subject', 'title', 'body', 'evidence', 'status', 'note')


def _plain(value, limit=120):
    return (isinstance(value, str) and value and value == value.strip() and len(value) <= limit
            and not any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value))


def _paths(root, priority=()):
    try:
        if root.is_symlink() or root.resolve() != root.absolute() or not root.is_dir():
            return {}
        result = {key: root / (key + '.json') for key in priority
                  if (root / (key + '.json')).exists() or (root / (key + '.json')).is_symlink()}
        for i, path in enumerate(root.iterdir()):
            if i >= 128:
                break
            if path.suffix == '.json' and KEY.fullmatch(path.stem):
                result[path.stem] = path
        return result
    except (OSError, RuntimeError):
        return {}


def _invalid_number(value):
    raise ValueError('流程模板不接受非有限数值')


def _document(path):
    try:
        if path.is_symlink() or not path.is_file() or path.resolve() != path.absolute():
            return None
        with path.open('rb') as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            return None
        doc = json.loads(data.decode('utf-8-sig'), object_pairs_hook=unique_objects, parse_constant=_invalid_number)
        if (not isinstance(doc, dict) or doc.get('enabled', True) is not True
                or not _plain(doc.get('name'), 40) or not _plain(doc.get('description'), 240)
                or type(doc.get('order', 100)) is not int or not isinstance(doc.get('plan'), dict)):
            return None
        _validate_display(doc)
        return doc
    except (KeyError, OSError, RuntimeError, UnicodeError, ValueError, TypeError, AttributeError):
        return None


def _validate_display(doc):
    def require(ok):
        if not ok:
            raise ValueError('流程字段或示例不完整')

    for key in ('conditions', 'scope'):
        require(isinstance(doc[key], list) and 1 <= len(doc[key]) <= 12 and all(_plain(v, 420) for v in doc[key]))
    require(isinstance(doc['demo'], list) and 1 <= len(doc['demo']) <= 16)
    ids = {item['id'] for item in doc['demo']}
    require(len(ids) == len(doc['demo']) and all(KEY.fullmatch(i) for i in ids))
    for item in doc['demo']:
        require(all(_plain(item[key], 500) for key in DEMO_TEXT))
        require(isinstance(item['actions'], list) and len(item['actions']) <= 6
                and all(_plain(a['label'], 60) and a['to'] in ids for a in item['actions']))
    fields = doc['fields']
    require(isinstance(fields, list) and 1 <= len(fields) <= 10)
    names = {f['name'] for f in fields}
    require(len(names) == len(fields) and not names.intersection({'id', 'inbox', 'constructor', 'prototype'}))
    require(isinstance(doc['identity'], list) and set(doc['identity']) <= names)
    if 'reuse' in doc:
        # 每份此类模板只保留一个手动入口。不能把用户正文、自由文本或授权用作偏好。
        spec = doc['reuse']
        require(not doc['identity'] and isinstance(spec, dict) and not spec.keys() - {'previousEntries'})
        aliases = spec.get('previousEntries', [])
        require(isinstance(aliases, list) and len(aliases) <= 12 and all(
            isinstance(a, dict) and set(a) == {'id','name'} and _plain(a['id']) and _plain(a['name']) for a in aliases))
        sources = doc['plan'].get('sources')
        require(isinstance(sources, list) and len(sources) == 1 and sources[0]['kind'] == 'manual'
                and _plain(sources[0]['name']) and '{{' not in sources[0]['name'])
        subscriptions = doc['plan']['subscriptions']
        require(isinstance(subscriptions, list) and subscriptions)
        # 偏好只能改变展示和处理规则，不能改变入口、匹配条件、工具、授权或事项绑定。
        require(all(re.fullmatch(r'\{\{id\}\}(?:-[a-z0-9_-]+)?', item['id']) for item in sources + subscriptions))
        fixed = [sources, [{k: v for k, v in sub.items() if k not in ('name', 'rules')} for sub in subscriptions]]
        require(set(TOKEN.findall(json.dumps(fixed))) <= {'id', 'inbox'})
        require(any(s['caseBinding']['kind'] == 'event' for s in subscriptions))
        require(all((s['caseBinding']['kind'] == 'event' and s['match']['sourceId'] == sources[0]['id'])
                    or (s['caseBinding']['kind'] == 'response' and s['match']['sourceId'] == '{{inbox}}')
                    for s in subscriptions))
        require(all(f['kind'] == 'select' and not any('setting' in o for o in f['options']) for f in fields))
    else:
        require(doc['identity'])
    for f in fields:
        require(FIELD.fullmatch(f['name']) and _plain(f['label'], 60))
        for key in ('hint', 'placeholder', 'default'):
            if key in f:
                require(_plain(f[key], 240))
        if f['kind'] == 'source':
            require(f['connector'] in ('dingtalk', 'gitlab') and 'default' not in f)
            if 'guide' in f:
                require(KEY.fullmatch(f['guide']) and isinstance(f.get('sourceOptions'), dict))
            if 'sourceOptions' in f:
                require(f['connector'] == 'dingtalk' and isinstance(f['sourceOptions'], dict)
                        and set(f['sourceOptions']) == {'onlyAtMe'} and type(f['sourceOptions']['onlyAtMe']) is bool)
            if f['connector'] == 'gitlab':
                require(f['feed'] in ('merge_requests', 'pipelines'))
        elif f['kind'] == 'select':
            choices = f['options']
            require(isinstance(choices, list) and 1 <= len(choices) <= 16)
            require(all(_plain(o['value'], 60) and _plain(o['label'], 100)
                        and type(o.get('setting', '')) in (str, bool) for o in choices))
            values = {o['value'] for o in choices}
            require(len(values) == len(choices) and f.get('default', choices[0]['value']) in values)
        else:
            require(f['kind'] == 'text')


def _example(doc):
    """只投影公开模板中的演示字段。可选的展示配置出错不影响正式试配。"""
    spec = doc.get('preview')
    if (not isinstance(spec, dict) or type(spec.get('order')) is not int
            or not _plain(spec.get('lead'), 60) or not _plain(spec.get('intent'), 360)):
        return None
    steps = {}
    for item in doc['demo']:
        view = item.get('preview', {})
        if not isinstance(view, dict) or any(type(view.get(k, False)) is not bool for k in ('keep', 'showLast')):
            return None
        if view.get('keep') and view.get('showLast'):
            return None  # 引用上一步成果的提示不能再成为后续步骤的成果。
        if any(k in view and not _plain(view[k], limit) for k, limit in (('surface', 24), ('intent', 360))):
            return None
        actions = []
        for action in item['actions']:
            opts = action.get('preview', {})
            if not isinstance(opts, dict) or type(opts.get('primary', False)) is not bool:
                return None
            label = opts.get('label', action['label'])
            if not _plain(label, 60):
                return None
            actions.append(dict(label=label, to=action['to'], primary=opts.get('primary', False)))
        if sum(a['primary'] for a in actions) > 1:
            return None
        actions.sort(key=lambda a: not a['primary'])
        steps[item['id']] = dict(id=item['id'], **{k: item[k] for k in DEMO_TEXT}, actions=actions,
                                 **{k: view[k] for k in ('surface','intent') if k in view},
                                 keep=view.get('keep', False), showLast=view.get('showLast', False))

    # 每条分支都能结束。合流时分别验证有、无保留内容的路径。
    seen, visiting = set(), set()

    def visit(key, has_result):
        if key in visiting:
            return False
        if (key, has_result) in seen:
            return True
        step = steps[key]
        if step['showLast'] and not has_result:
            return False
        visiting.add(key)
        if not all(visit(a['to'], has_result or step['keep']) for a in step['actions']):
            return False
        visiting.remove(key)
        seen.add((key, has_result))
        return True

    if not visit(next(iter(steps)), False) or len({key for key, _ in seen}) != len(steps):
        return None
    return dict(name=doc['name'], lead=spec['lead'], intent=spec['intent'], demo=list(steps.values()))


def examples():
    """免登录展示不合并本机覆盖，不查询来源、权限、会话或试配记录。"""
    items = []
    for key, path in _paths(LIBRARY).items():
        doc = _document(path)
        if doc and (example := _example(doc)):
            items.append((doc['preview']['order'], key, example))
    return [dict(id=key, **example) for _, key, example in sorted(items)[:MAX_FILES]]


def library(config):
    builtin = _paths(LIBRARY)
    local = _paths(config.path.parent / 'guides' / 'workflows', builtin) if config is not None else {}
    items = []
    for key, path in (builtin | local).items():
        if (doc := _document(path)) is not None:
            # 首次体验专用字段不进入工具、试配卡或方案校验值，升级后保留原有确认边界。
            doc.pop('preview', None)
            for step in doc['demo']:
                step.pop('preview', None)
                for action in step['actions']:
                    action.pop('preview', None)
            items.append((key, doc))
    items.sort(key=lambda p: (p[0] not in builtin, p[1].get('order', 100), p[0]))
    return dict(items[:MAX_FILES])


def catalog(config):
    return [dict(id=key, name=doc['name'], description=doc['description'],
                 fields=[dict(name=f['name'], label=f['label'],
                              **({'choices': {o['value']: o['label'] for o in f['options']}}
                                 if f['kind'] == 'select' else {})) for f in doc['fields']])
            for key, doc in library(config).items()]


def _sources(base, spec):
    for source in base['sources']:
        if source['kind'] != spec['connector']:
            continue
        c = source['config']
        if source['kind'] == 'gitlab':
            if c['feed'] != spec['feed']:
                continue
            label = f"{source['name']} · {c['url'].rstrip('/')}/{c['project']}"
            extra = dict(project=c['project'], url=c['url'].rstrip('/'))
        else:
            chats = c['conversations']
            if len(chats) != 1 or chats[0]['type'] != 'group':
                continue
            chat = chats[0]
            if chat.get('onlyAtMe', False) != spec.get('sourceOptions', {}).get('onlyAtMe', True):
                continue
            senders = chat.get('senders', [])
            actor = senders[0]['id'] if senders else 'example-sender'
            names = '、'.join((m.get('name') or m['id']) for m in senders) if senders else '所有成员（含新成员）'
            channel = '仅 @我' if chat.get('onlyAtMe') else '包括未 @我'
            account = next((a.get('name') for a in base['dingtalk']['accounts'] if a['id'] == c['accountId']), None)
            label = f"{account or c['accountId']} / {chat.get('name') or chat['id']} · {channel} · {names}"
            extra = dict(conversation=chat['id'], chatName=chat.get('name') or chat['id'], sender=actor)
        yield source['id'], dict(label=label, name=source['name'], **extra)


def display(base, key, doc):
    fields = []
    for f in doc['fields']:
        item = {k: f[k] for k in ('name','label','kind','default','placeholder','hint','connector','feed','guide') if k in f}
        if f['kind'] == 'source':
            rows = list(_sources(base, f))
            labels = Counter(data['label'] for _, data in rows)
            item.update(kind='select', options=[dict(value=v, label=data['label'] +
                        (' (' + v + ')' if labels[data['label']] > 1 else '')) for v, data in rows])
        elif f['kind'] == 'select':
            item['options'] = [dict(value=o['value'], label=o['label']) for o in f['options']]
            if any('setting' in o for o in f['options']):
                item['sensitive'] = True
        fields.append(item)
    card = dict(id=key, fields=fields, stamp=digest(doc), **{k: doc[k] for k in CARD_KEYS})
    if 'reuse' in doc:
        card['reusable'] = True
    return card


def _values(base, doc, answers, *, prefill=False):
    if not isinstance(answers, dict) or answers.keys() - {f['name'] for f in doc['fields']}:
        raise ValueError('请只填写原流程的字段')
    values = {}
    for f in doc['fields']:
        name = f['name']
        if prefill and (name not in answers or f['kind'] == 'source'):
            continue
        value = answers.get(name, f.get('default'))
        if not _plain(value, 500 if f['kind'] == 'source' else 120):
            raise ValueError('请核对「' + f['label'] + '」')
        values[name] = value
        if f['kind'] == 'source':
            extra = dict(_sources(base, f)).get(value)
            if not extra:
                raise ValueError('请先接入并选择允许的「' + f['label'] + '」')
        elif f['kind'] == 'select':
            chosen = next((o for o in f['options'] if o['value'] == value), None)
            if not chosen:
                raise ValueError('请重新选择「' + f['label'] + '」')
            extra = {k:chosen[k] for k in ('label', 'setting') if k in chosen}
        else:
            extra = {}
        values.update({name+'.'+k: v for k,v in extra.items()})
    return values


def open_card(config, base, request):
    if (set(request) - {'mode','baseRevision','workflow','answers'} or
            type(request.get('baseRevision')) is not int or request['baseRevision'] != base['revision']):
        raise ValueError('请使用当前配置版本和有效流程标识')
    key = request.get('workflow', '')
    docs = library(config)
    if not docs or not isinstance(key, str) or key and key not in docs:
        raise ValueError('暂无对应流程，请检查本机流程目录')
    answers = request.get('answers', {})
    if not key and answers:
        raise ValueError('请先选择流程再填写信息')
    values = _values(base, docs[key], answers, prefill=True) if key else {}
    # 模型可预填普通偏好。来源与读取范围必须由本人在工作台选择。
    prefill = {f['name']:values[f['name']] for f in docs[key]['fields']
               if f['name'] in values and
               not any('setting' in o for o in f.get('options', []))} if key else {}
    cards = [display(base, name, doc) for name, doc in docs.items()]
    if len(json.dumps(cards, ensure_ascii=False).encode()) > 384000:
        raise ValueError('流程示例过多，请精简本机模板')
    return None, dict(mode='workflow', workflows=cards, workflow=key, answers=prefill, stamp=digest(cards))


def preview(config, base, request):
    """只在指定模板、有限选项全部明确时，直接展示试配结果，仍由本人确认。"""
    try:
        _, card = open_card(config, base, request)
    except ValueError:
        raise ToolRefused('当前版本、流程或选项不匹配，请重新核对流程目录。未保存配置。') from None
    selected = next((w for w in card['workflows'] if w['id'] == card['workflow']), None)
    if not selected or not selected.get('reusable') or len(card['answers']) != len(selected['fields']):
        return request, None, card
    prepared = dict(mode='prepareWorkflow', workflow=selected['id'], stamp=selected['stamp'],
                    answers=card['answers'], baseRevision=base['revision'])
    try:
        candidate, review = compile_card(config, base, prepared)
    except ToolRefused:
        raise
    except ValueError:
        # 这里只编译本地模板。已知校验失败可回报给助手，不暴露本机规则或把任务挂为结果不明。
        raise ToolRefused('流程试配未通过，请在事件订阅中核对现有配置及授权。未保存配置。') from None
    return prepared, candidate, review


def _expand(item, values):
    if isinstance(item, list):
        return [_expand(v, values) for v in item]
    if isinstance(item, dict):
        return {k: _expand(v, values) for k,v in item.items()}
    if isinstance(item, str):
        # 只替换值，不改键、不二次插值，不从字串推断 JSON 类型。
        if m := TOKEN.fullmatch(item):
            return values[m[1]]
        return TOKEN.sub(lambda m: str(values[m[1]]), item)
    return item


def _choices(sub):
    """只从必需的字面条件提取可确定的取值。正则或不同字段间的“或”不作为互斥依据。"""
    choices = {}
    for mode, rows in Subscription(sub['id'], sub['match'], None).groups:
        if mode == 'any':
            if len({p for p, _ in rows}) != 1 or not all(isinstance(v, str) for _, v in rows):
                continue
            groups = [(rows[0][0], {v for _, v in rows})]
        else:
            groups = [(p, {v}) for p, v in rows if isinstance(v, str)]
        for path, allowed in groups:
            choices[path] = choices.get(path, allowed) & allowed
    return choices


def _samples(doc, base, values):
    # 从同一原订阅的已保存条件构造示例。这里产生的值不能参与权限、规则或预期命中的展开。
    defaults = doc.get('sampleDefaults', {})
    if not isinstance(defaults, dict) or len(defaults) > 16:
        raise ValueError('样例默认值配置无效')
    previous = next((s for s in base['subscriptions'] if s['id'] == values['id']), None)
    choices = _choices(previous) if previous else {}
    variables = dict(values)
    for path, default in defaults.items():
        if not re.fullmatch(r'data\.[A-Za-z][A-Za-z0-9_]{0,47}', path) or not _plain(default, 256):
            raise ValueError('样例默认值需要事件字段和示例文字')
        variables['sample.'+path] = min(choices.get(path, ()), default=default)
    return [{k: _expand(v, variables if k == 'event' else values) for k,v in sample.items()}
            for sample in doc['plan']['samples']]


def _prefix(key, identity):
    return 'wf-' + key + '-' + digest([key, identity])[:16]


def _check_aliases(primary, name, spec, current, old=None):
    from configuration import manual_name
    aliases = spec.get('previousEntries', [])
    ids = {a['id'] for a in aliases}
    names = {manual_name(a['name']) for a in aliases} | {manual_name(name)}

    def conflicts(entries):
        reserved = names | {manual_name(entries.get(primary, name))}
        return {sid for sid, label in entries.items() if sid != primary
                and (sid in ids or manual_name(label) in reserved)}

    prior = conflicts(old) if old and primary in old else set()
    if conflicts(current) - prior:
        raise ToolRefused('已有手动入口使用相同名称或旧版标识，请先核对原订阅，未创建第二个入口。')


def check_previous_entries(config, old, current):
    """已有可复用入口时，普通创建、导入和改名也不能引入模板声明的旧入口。"""
    if len(current) < 2 or not any(sid.startswith('wf-') for sid in current):
        return
    for key, doc in library(config).items():
        if 'reuse' not in doc:
            continue
        source, = doc['plan']['sources']
        primary = source['id'].replace('{{id}}', _prefix(key, []))
        if primary in current:
            _check_aliases(primary, source['name'], doc['reuse'], current, old)


def compile_card(config, base, request):
    """试配和最终确认都从相同本地模板展开，客户端不能提供规则、工具或目标权限。"""
    from .setup_plan import _build, _review
    key = request['workflow']
    doc = library(config).get(key)
    if not doc or digest(doc) != request.get('stamp'):
        raise ValueError('流程模板已变化，请重新向秘书说明需求')
    values = _values(base, doc, request['answers'])
    answers = {f['name']: values[f['name']] for f in doc['fields']}
    values['id'] = _prefix(key, [(name, values[name]) for name in doc['identity']])
    values['inbox'] = next(s['id'] for s in base['sources'] if s['kind'] == 'inbox')
    try:
        plan = _expand({k:v for k,v in doc['plan'].items() if k != 'samples'}, values)
        plan['samples'] = _samples(doc, base, values)
        if 'reuse' in doc:
            _check_entry(base, plan, doc['reuse'])
        sources = {answers[f['name']] for f in doc['fields'] if f['kind'] == 'source'}
        mode, notes, retained = _bind(base, plan, values['id'], sources)
        if 'reuse' in doc and retained:
            raise ToolRefused('原入口已有自定义规则，请在事件订阅中核对，未修改任何偏好。')
        candidate, proposed, tools = _build(base, plan, mode, bindings=True, config=config)
        review = _review(base, candidate, proposed, tools, mode)
        for previous in review['previousSources']:
            updated = next(s for s in review['sources'] if s['id'] == previous['id'])
            if previous['name'] != updated['name']:
                notes.append('确认后会将入口「' + previous['name'] + '」改名为「' + updated['name'] + '」。')
        review['external'] = notes + review['external']
        if 'reuse' in doc:
            review['reused'] = candidate == base
            review['resuming'] = any(not s['enabled'] for s in review['previous'])
        if retained:
            # 编辑页保留这次的输入。试配和已启用的摘要不能把未采用的偏好当成实际规则。
            review['retainedFields'] = [f['name'] for f in doc['fields'] if f['name'] not in doc['identity']
                                        and f['kind'] != 'source' and not any('setting' in o for o in f.get('options', []))]
    except (KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise ValueError('流程配置格式无效，请检查变量、样本和订阅') from None
    # 保持已确认订阅的规则。重复使用相同模板不能隐式重置用户修改。
    review.update(workflow=key, workflows=[display(base, key, doc)], answers=answers, stamp=digest(doc))
    return candidate, review


def _check_entry(base, plan, spec):
    """只允许覆盖模板自己生成的同一组订阅。额外条件可能导致新请求或确认被忽略。"""
    source, = plan['sources']
    existing = next((s for s in base['sources'] if s['id'] == source['id']), None)
    planned = {s['id']:s for s in plan['subscriptions']}
    current = {s['id']:s for s in base['subscriptions']}
    _check_aliases(source['id'], source['name'], spec,
                   {s['id']:s['name'] for s in base['sources'] if s['kind']=='manual'})
    if existing:
        if existing['kind'] != 'manual' or not planned.keys() <= current.keys():
            raise ToolRefused('此入口已有其他配置，请先在事件订阅中核对原入口。')
        if any(_constraints(sub) != _constraints(current[key]) for key, sub in planned.items()):
            raise ToolRefused('原入口已有不同的筛选条件，可能忽略部分请求或回复，请在事件订阅中核对。')
        source['name'] = existing['name']
    elif planned.keys() & current.keys():
        raise ToolRefused('订阅与既有配置冲突，请先核对原入口。')
    for other in base['subscriptions']:
        if other['id'] in planned or not other['enabled']:
            continue
        for sub in plan['subscriptions']:
            if any(other['match'][k] != sub['match'][k] for k in ('sourceId','type')):
                continue
            previous, new = _choices(other), _choices(sub)
            if not any(previous[k].isdisjoint(new[k]) for k in previous.keys() & new.keys()):
                raise ToolRefused('可能与已有订阅重复处理，请先核对原订阅。')


def _constraints(sub):
    """编辑器把平铺条件移入 all 组。保留已有的额外限制，不扩大接收范围。"""
    result = set()
    for mode, rows in Subscription(sub['id'], sub['match'], None).groups:
        terms = {digest(row) for row in rows}
        if mode == 'all' or len(terms) == 1:
            result.update(terms)
        else:
            result.add(digest(sorted(terms)))
    return result


def _restore(sub, old, notes):
    """核对本次模板与历史配置，只更新仍由模板管理的字段。摘要不提供任何执行权限。"""
    def without(obj, keys):
        return {k:v for k,v in obj.items() if k not in keys}
    editable = ('enabled','grants','rules','name','autoTools','caseBinding','match','workflowDefaults')
    display = ('waitingFor', 'feedback')
    editable_binding = ('scope', 'includeLogs', *display)
    previous, binding = old.get('caseBinding', {}), sub['caseBinding']
    if (without(old, editable) != without(sub, editable) or old.get('grants')
            or without(previous, editable_binding) != without(binding, editable_binding)
            or not _constraints(sub) <= _constraints(old)):
        raise ValueError('已有订阅的条件不同，请先在事件订阅中核对。可直接在原订阅的授权页关闭日志读取。')
    name = old.get('name') or old['id']
    # 展示提示不改变匹配和授权。保留当前订阅已设置的提示，兼容没有这些字段的旧模板。
    for key in display:
        if key in previous:
            binding[key] = previous[key]
    if old['match'] != sub['match']:
        notes.append('「' + name + '」保留已保存的筛选条件。')
        sub['match'] = old['match']
    moved = previous.get('scope') != binding.get('scope')
    if moved:
        notes.append('「' + name + '」的来源已变化，请重新核对以下接收范围和项目。')
    if previous.get('includeLogs') != binding.get('includeLogs'):
        change = '允许读取有限的脱敏日志摘要' if binding.get('includeLogs') else '取消读取任务日志'
        notes.append('「' + name + '」将' + change + '。')
    original = old.get('workflowDefaults', {})
    retained = False
    for field, label in (('name','名称'), ('rules','处理规则')):
        if old.get(field) == sub.get(field):
            continue
        if original.get(field) == digest(old.get(field)):
            notes.append('「' + name + '」将按本次选择更新' + label + '。')
            continue
        if field == 'rules':
            if moved and original.get(field) != sub['workflowDefaults'][field]:
                raise ValueError('来源和自定义规则同时有变化。请保留原来源，另用新来源试配，避免沿用不适用的规则。')
            retained = True
        notes.append('「' + name + '」保留自定义' + label + '。请在事件订阅中调整。')
        sub[field] = old.get(field) or (old['id'] if field == 'name' else [])
        sub['workflowDefaults'][field] = original.get(field, sub['workflowDefaults'][field])
    if 'autoTools' in old:
        sub['autoTools'] = old['autoTools']
    else:
        sub.pop('autoTools', None)
    return retained


def _check_overlap(sub, existing):
    """以来源、用途和必要条件查重。只跑单个示例可能漏掉另一个编号或提交。"""
    binding = sub['caseBinding']
    if binding['kind'] != 'gitlab':
        return
    choices = _choices(sub)
    for other in existing:
        target = other.get('caseBinding', {})
        if (not other['enabled'] or other['id'] == sub['id'] or target.get('kind') != 'gitlab'
                or target['sourceId'] != binding['sourceId'] or target['purpose'] != binding['purpose']):
            continue
        previous = _choices(other)
        if any(choices[k].isdisjoint(previous[k]) for k in choices.keys() & previous.keys()):
            continue
        name = other.get('name') or other['id']
        access = '可读取脱敏日志摘要' if target.get('includeLogs') else '不读取任务日志'
        raise ValueError(f'可能与原订阅「{name}」重叠（{access}）。请先核对原订阅的条件和授权，避免重复处理。')


def _bind(base, plan, prefix, sources):
    if not isinstance(plan, dict) or plan.keys() - {'subscriptions','samples','sources'}:
        raise ValueError('流程只接受来源、订阅和试配样本')
    def owned(name):
        return name == prefix or name.startswith(prefix + '-')
    if any(s['kind'] != 'manual' or not owned(s['id']) for s in plan.get('sources', [])):
        raise ValueError('流程仅可新增专用手动入口')
    existing = {s['id']: s for s in base['subscriptions']}
    active = set()
    notes = []
    retained = False
    for sub in plan['subscriptions']:
        if (not owned(sub['id']) or sub['delivery'] != 'internal' or 'caseBinding' not in sub
                or set(sub.get('tools', [])) != set(case_tools.NAMES)):
            raise ValueError('流程需要专用订阅标识和内部事项工具')
        binding = sub['caseBinding']
        if binding['kind'] == 'gitlab':
            if binding['sourceId'] not in sources or sub['match']['sourceId'] not in sources:
                raise ValueError('必须由本人选择项目和事件来源')
            binding['scope'] = case_tools.scope(base, sub)
        elif binding['kind'] == 'event' and not owned(sub['match']['sourceId']):
            raise ValueError('请使用当前方案内的专用入口')
        elif binding['kind'] == 'response' and not owned(binding['originSubscriptionId']):
            raise ValueError('请引用本流程的原信订阅')
        sub['workflowDefaults'] = {k: digest(sub[k]) for k in ('name','rules')}
        old = existing.get(sub['id'])
        if old:
            retained |= _restore(sub, old, notes)
            active.add(sub['id'])
    if active and active != {s['id'] for s in plan['subscriptions']}:
        raise ValueError('此范围内的流程只有部分订阅，请先核对原配置')
    combined = [s for s in base['subscriptions'] if s['id'] not in active]
    combined.extend(dict(s, enabled=True) for s in plan['subscriptions'])
    for sub in plan['subscriptions']:
        _check_overlap(sub, combined)
    # 不改变模板声明的正反例。仅合并同一来源上与本方案无关的既有命中。
    for sample in plan['samples']:
        _, matches = evaluate(base, sample['event'])
        sample['hits'] += [s['id'] for s in matches if s['id'] not in active]
    return ('update' if active else 'create'), notes, retained
