"""接入引导只负责收集配置值。模板不能指定命令、凭据、个人标识或自行授予权限。"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

from events.routing import evaluate, conflict
from .setup_plan import compile_request


BUILTINS = Path(__file__).resolve().parents[1] / 'guides'
IDENT = re.compile(r'[a-zA-Z][a-zA-Z0-9_-]{0,47}')
MAX_SIZE = 64 * 1024


def _text(value, limit=100):
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value and value.isprintable()


def _identifier(value):
    return _text(value, 48) and IDENT.fullmatch(value) and value not in ('constructor', 'prototype', 'toString')


def _strings(values, limit, width=100):
    return (isinstance(values, list) and 0 < len(values) <= limit and all(_text(v, width) for v in values)
            and len(set(values)) == len(values))


def _check(valid, message='引导配置格式不正确，请检查问题和选项。'):
    if not valid:
        raise ValueError(message)


def _visible(field, values):
    return all(values.get(key) in allowed for key, allowed in field.get('when', {}).items())


def _combine(mode, filters):
    """只合并可直接展平的同类关键词条件，保留混合的“且”和“或”。"""
    if len(filters)==1:
        return filters[0]
    op = 'contains_' + mode
    if not all(f and (f['op']==op or len(f['keywords'])==1) for f in filters):
        return None
    return dict(op=op, keywords=[w for f in filters for w in f['keywords']])


def _match_identity(match, keyword_paths):
    """按运行层的比较方式识别同一筛选条件。手工编辑器可能把一组关键词分成多行。"""
    grouped = match.get('$groups', [])
    paths = (set(match)-{'sourceId','type','$groups'}) | {r['path'] for g in grouped for r in g['rows']}
    if not paths:
        return {k:v for k,v in match.items() if k!='$groups'}
    if len(paths)!=1 or not paths.issubset(keyword_paths):
        return match
    path, = paths

    def keywords(value):
        if isinstance(value, dict) and value.get('op') in ('contains_any','contains_all'):
            words = sorted({w.strip().casefold() for w in value['keywords']})
            return dict(op=value['op'], keywords=words)
        return None

    conditions = [keywords(match[path])] if path in match else []
    for group in grouped:
        conditions.append(_combine(group['mode'], [keywords(row['value']) for row in group['rows']]))
    combined = _combine('all', conditions)
    if not combined:
        return match
    words = sorted(set(combined['keywords']))
    op = 'contains_any' if len(words)==1 else combined['op']
    return {'sourceId': match['sourceId'], 'type': match['type'], path:dict(op=op, keywords=words)}


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _check(key not in result, '引导配置有重复字段。')
        result[key] = value
    return result


class Guide:
    """按声明顺序解释有限的字段类型。目录归属、来源能力和交付权限由服务复核。"""
    def __init__(self, ident, body, adapters):
        _check(isinstance(body, dict) and set(body)=={'name','description','connector','sections','subscription'})
        _check(_text(body['name']) and _text(body['description'], 600))
        _check(_identifier(body['connector']) and body['connector'] in adapters)
        self.id = ident
        self.connector = body['connector']
        self.adapter = adapters[self.connector]
        self.stamp = sha256(json.dumps(body, ensure_ascii=False).encode()).hexdigest()
        self.body = body
        self.fields, self.directories, self.options = {}, {}, {}
        self._validate()

    def _validate(self):
        sub = self.body['subscription']
        _check(isinstance(sub, dict) and set(sub)=={'name','match','delivery','tools','autoTools','rules'})
        _check(_text(sub['name']) and sub['match']=={'type':self.adapter.event_type})
        _check(sub['delivery']=='internal' and sub['tools'] in ([], ['send_inbox_message'])
               and sub['autoTools'] in ([], sub['tools']), '引导模板仅允许会话内处理或本人站内信。')
        _check(isinstance(sub['rules'], list) and 0 < len(sub['rules']) <= 12)
        for section in sub['rules']:
            _check(isinstance(section, dict) and set(section)=={'title','rules'}
                   and _text(section['title']) and _strings(section['rules'], 20, 1000))
        sections = self.body['sections']
        _check(isinstance(sections, list) and 1 <= len(sections) <= 8)
        matcher = False
        for part in sections:
            _check(isinstance(part, dict) and set(part)=={'title','question','fields'} and _text(part['title'], 24)
                   and _text(part['question'], 180) and isinstance(part['fields'], list) and part['fields'])
            for f in part['fields']:
                _check(isinstance(f, dict) and not f.keys()-{'name','label','hint','when','optional','options',
                       'default','directory','allLabel','match','rule'} and _identifier(f.get('name'))
                       and _text(f.get('label')) and _text(f.get('hint','-'), 200))
                key = f['name']
                _check(key not in self.fields and len(self.fields) < 24)
                _check(len({'options','directory','match','rule'} & f.keys())==1)
                _check(isinstance(f.get('when', {}), dict))
                for parent, allowed in f.get('when', {}).items():
                    _check(parent in self.options and _strings(allowed, 24)
                           and set(allowed)<=self.options[parent].keys(), '条件只能引用前面已有的选项。')
                if 'directory' in f:
                    role = f['directory']
                    _check(_identifier(role) and role in self.adapter.directories and role not in self.directories)
                    info = self.adapter.directories[role]
                    _check(set(info['parents']) <= self.directories.keys() and not f.get('when')
                           and 'optional' not in f, '目录范围必须显式选择，且先选择所依赖的上级。')
                    if info.get('multiple'):
                        _check(_text(f.get('allLabel')))
                    self.directories[role] = key
                elif 'options' in f:
                    _check(isinstance(f['options'], list) and 1 <= len(f['options']) <= 24)
                    choices = {}
                    for item in f['options']:
                        _check(isinstance(item, dict) and not item.keys()-{'id','label','source','rule'}
                               and _identifier(item.get('id')) and item['id'] not in choices
                               and _text(item.get('label')) and _text(item.get('rule','-'), 1000))
                        self.adapter.validate_options(item.get('source', {}))
                        choices[item['id']] = item
                    _check('default' not in f or _text(f['default']) and f['default'] in choices)
                    self.options[key] = choices
                elif 'match' in f:
                    match = f['match']
                    _check(not matcher and isinstance(match, dict) and set(match)=={'path','op'}
                           and match['path'] in self.adapter.keyword_paths and match['op'] in ('contains_any','contains_all'))
                    matcher = True
                else:
                    _check(f['rule'] is True and type(f.get('optional', False)) is bool)
                _check('optional' not in f or 'rule' in f)
                _check('default' not in f or 'options' in f)
                self.fields[key] = f
        _check(self.directories.keys()==self.adapter.directories.keys(), '请完整声明需要本人核对的目录范围。')

    def form(self):
        # 这里不给前端可提交的规则、来源选项、完整订阅或凭据。
        sections = deepcopy(self.body['sections'])
        for part in sections:
            for f in part['fields']:
                if 'options' in f:
                    f['options'] = [dict(id=c['id'], label=c['label']) for c in f['options']]
        return dict(id=self.id, sections=sections, directories=self.adapter.directories,
                    connection=self.adapter.presentation, name=self.body['name'],
                    delivery=_delivery(self.body['subscription']))

    def describe(self):
        fields = {}
        for key, f in self.fields.items():
            entry = dict(label=f['label'])
            if f.get('optional'):
                entry['optional'] = True
            if 'options' in f:
                entry['choices'] = {k: v['label'] for k,v in self.options[key].items()}
            elif 'directory' in f:
                info = self.adapter.directories[f['directory']]
                if not info['parents']:
                    continue
                entry['hint'] = '显示名数组' if info.get('multiple') else '显示名'
            elif 'match' in f:
                entry['hint'] = '关键词数组，单个词不含逗号或顿号'
                entry['match'] = f['match']['op']
            else:
                entry['hint'] = '补充要求'
            if 'when' in f:
                entry['when'] = f['when']
            fields[key] = entry
        return dict(name=self.body['name'], description=self.body['description'], connector=self.connector,
                    prefill=fields)

    def directory_form(self):
        """仅复用目录控件，接收选项由请求范围提供，不附加原引导的订阅。"""
        form = self.form()
        for section in form['sections']:
            section['fields'] = [f for f in section['fields'] if 'directory' in f]
        form['sections'] = [s for s in form['sections'] if s['fields']]
        form['delivery'] = '仅在最后启用流程时保存接收范围。'
        return form

    def collect(self, values, *, hints=False, directory_only=False):
        """提示只减少重复提问。实际方案必须包含并验证所有可见的必填项。"""
        _check(isinstance(values, dict) and values.keys() <= self.fields.keys(), '引导中存在未声明的选项。')
        source, directory, labels, rules, match = {}, {}, [], [], {}
        effective = {}
        for key, f in self.fields.items():
            if directory_only and 'directory' not in f:
                _check(key not in values, '只允许选择目录中的范围。')
                continue
            if not _visible(f, effective):
                _check(key not in values, '请核对筛选组合，不能给隐藏的问题传值。')
                continue
            if key not in values:
                if hints and 'default' in f:
                    effective[key] = f['default']
                _check(hints or f.get('optional'), '请补充「'+f['label']+'」。')
                continue
            value = values[key]
            effective[key] = value
            if 'directory' in f:
                role = f['directory']
                info = self.adapter.directories[role]
                if hints:
                    _check(info['parents'], '账号必须由本人选择。')
                if info.get('multiple'):
                    _check((not hints and value=='all') or _strings(value, 32, 100 if hints else 512),
                           '请明确选择全部或 1–32 个对象。')
                else:
                    _check(_text(value, 100 if hints else 512))
                directory[role] = value
                continue
            if 'options' in f:
                _check(_identifier(value) and value in self.options[key], '请核对「'+f['label']+'」的选项。')
                option = self.options[key][value]
                additions = option.get('source', {})
                _check(not source.keys() & additions.keys(), '接收条件不能重复设置。')
                source.update(additions)
                if 'rule' in option:
                    rules.append(option['rule'])
                labels.append(option['label'])
            elif 'match' in f:
                _check(_strings(value, 20, 60) and not any(any(c in word for c in ',，、') for word in value),
                       '请逐个填写 1–20 个关键词，单个词不含逗号或顿号，最多 60 字。')
                match[f['match']['path']] = dict(op=f['match']['op'], keywords=value)
                labels.append(('包含全部' if f['match']['op']=='contains_all' else '包含任一')+
                              '、'.join('「'+word+'」' for word in value))
            else:
                _check(_text(value, 500), '补充要求请写在一行内，最多 500 字。')
                rules.append(value)
                labels.append(value)
        return dict(source=source, directory=directory, labels=labels, rules=rules, match=match)

    def compile(self, base, values, scope):
        choice = self.collect(values)
        working = deepcopy(base)
        sub = deepcopy(self.body['subscription'])
        source = self.adapter.bind(working, scope, choice['source'])
        sub['match'].update(sourceId=source['id'], **choice['match'])
        match = _match_identity(sub['match'], self.adapter.keyword_paths)
        ident = 'sub-' + sha256(json.dumps(match, sort_keys=True).encode()).hexdigest()[:24]
        sub.update(id=ident, name=source['name']+' · '+sub['name'])
        if choice['rules']:
            sub['rules'].append(dict(title='本次要求', rules=choice['rules']))
        overlaps = []
        for old in working['subscriptions']:
            other = old['match']
            same_source = other['sourceId']==source['id'] and other['type']==match['type']
            if old['id']==ident or (same_source and _match_identity(other, self.adapter.keyword_paths)==match):
                raise ValueError('相同范围和条件已有订阅，请在事件订阅中查看、修改或恢复。')
            if not old['enabled'] or not same_source:
                continue
            if conflict([sub, old]) or ('send_inbox_message' in old.get('tools', [])
                    and 'send_inbox_message' in sub['tools'] and old.get('autoTools', [])!=sub['autoTools']):
                raise ValueError('同一来源已有交付或审批方式不同的订阅，可能冲突。请先在事件订阅中核对。')
            overlaps.append(old.get('name') or old['id'])
        samples, cases = self.adapter.samples(working, source, sub['match'])
        plan = []
        for event, hit in samples:
            # 旧订阅预期由原版本独立计算，新增订阅的预期来自合成样本，不能按试配结果改写。
            _, previous = evaluate(base, event)
            expected = [s['id'] for s in previous] + ([ident] if hit else [])
            plan.append(dict(event=event, hits=expected))
        candidate, review = compile_request(working, dict(mode='create', baseRevision=base['revision'],
                                           plan=dict(subscriptions=[sub], samples=plan)))
        steps = [part['title'] for part in self.body['sections'] if any(_visible(f, values) for f in part['fields'])]
        review.update(mode='guided', connector=self.connector, guide=self.id, cases=cases, selection=values,
                      steps=['连接'+self.adapter.presentation['name'], *steps, '试配确认'],
                      scope=scope['summary']+choice['labels'], intake=self.adapter.describe_source(source),
                      delivery=_delivery(sub),
                      overlaps=overlaps, title=sub['name'])
        return candidate, review


def _delivery(sub):
    if not sub['tools']:
        return '仅在秘书会话内处理，不向外发送。'
    if not sub['autoTools']:
        return '给本人写站内信，沿用会话审批设置，不向外发送。'
    return '自动给本人发站内信，不向外发送。'


class GuideLibrary:
    def __init__(self, config, adapters):
        self.local = config.path.parent / 'guides'
        self.adapters = adapters

    def load(self, name, stamp=None):
        _check(_identifier(name), '请选择可用的引导。')
        filename = name + '.json'
        try:
            path = self.local / filename
            _check(not self.local.is_symlink() and not path.is_symlink())
            if not path.exists():
                path = BUILTINS / filename
            _check(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_SIZE)
            body = json.loads(path.read_text('utf-8-sig'), object_pairs_hook=_pairs)
            guide = Guide(name, body, self.adapters)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise ValueError('引导已停用或配置有误，请检查本机引导文件。') from None
        _check(stamp is None or stamp==guide.stamp, '引导配置已变化，请重新发起试配。')
        return guide

    def catalog(self):
        result = {}
        files = {p.stem for folder in (BUILTINS, self.local) if not folder.is_symlink() and folder.is_dir()
                 for p in folder.glob('*.json') if _identifier(p.stem)}
        for name in sorted(files)[:32]:
            try:
                result[name] = self.load(name).describe()
            except ValueError:
                result[name] = dict(unavailable=True)
        return result
