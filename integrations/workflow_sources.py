"""复用已登记的目录授权。业务模板引用目录表单，不继承其订阅或交付配置。"""
from copy import deepcopy
import json

from . import workflows


def _field(connections, link):
    doc = workflows.library(connections.config).get(link['workflow'])
    if not doc or workflows.digest(doc) != link['stamp']:
        raise ValueError('流程模板已变化，请重新选择')
    spec = next((f for f in doc['fields'] if f['name'] == link['field']), None)
    if not spec or spec['kind'] != 'source' or not spec.get('guide'):
        raise ValueError('此字段没有可用的接入引导')
    guide = connections.library.load(spec['guide'], link.get('guideStamp'))
    if guide.connector != spec['connector']:
        raise ValueError('接入引导与来源类型不同')
    guide.adapter.validate_options(spec['sourceOptions'])
    return doc, spec, guide


def select(connections, item, base, review, fields):
    if (not review.get('workflows') or review['mode'] not in ('workflow', 'create', 'update')
            or set(fields) != {'workflow', 'field'}):
        raise ValueError('请从流程卡选择接入范围')
    card = next((w for w in review['workflows'] if w['id'] == fields['workflow']), None)
    if not card:
        raise ValueError('请选择当前卡片中的流程')
    link = dict(workflow=card['id'], stamp=card['stamp'], field=fields['field'])
    _, spec, guide = _field(connections, link)
    if card['id'] == review.get('workflow'):
        link['prefs'] = {f['name']: review['answers'][f['name']] for f in card['fields']
                         if not f.get('connector') and not f.get('sensitive') and f['name'] in review['answers']}
    link['guideStamp'] = guide.stamp
    request = dict(mode='connect', guide=guide.id, sourceLink=link, baseRevision=base['revision'])
    updated = dict(mode='connect', sourceOnly=True, connector=guide.connector, guide=guide.id,
                   stamp=guide.stamp, form=guide.directory_form(), prefill={})
    updated['form']['name'] = spec['label']
    return dict(id=connections.reviews.replace(item, base, request, None, updated))


def draft(connections, base, item, selection, verified):
    link = json.loads(item['request'])['sourceLink']
    doc, spec, guide = _field(connections, link)
    working = deepcopy(base)
    source = guide.adapter.bind(working, verified, spec['sourceOptions'])
    if source['id'] not in dict(workflows._sources(working, spec)):
        raise ValueError('所选范围不适用于当前流程')
    link.update(selection=selection, verified=verified, sourceId=source['id'])
    card = workflows.display(working, link['workflow'], doc)
    request = dict(mode='workflow', workflow=card['id'], sourceLink=link, baseRevision=base['revision'])
    review = dict(mode='workflow', workflows=[card], workflow=card['id'], stamp=workflows.digest([card]),
                  answers={**link.get('prefs', {}), spec['name']: source['id']})
    return request, review


def verify(connections, link):
    _, _, guide = _field(connections, link)
    directory = guide.collect(link['selection'], directory_only=True)['directory']
    if guide.adapter.verify(directory) != link['verified']:
        raise ValueError('账号、群或成员已变化，请重新选择接收范围')


def compile_card(connections, base, request):
    link = request.get('sourceLink')
    if link:
        _, spec, guide = _field(connections, link)
        if (link['workflow'] != request['workflow'] or not isinstance(request['answers'], dict)
                or request['answers'].get(spec['name']) != link['sourceId']):
            raise ValueError('请使用刚才已核对的接收范围，或重新选择')
        base = deepcopy(base)
        source = guide.adapter.bind(base, link['verified'], spec['sourceOptions'])
        if source['id'] != link['sourceId']:
            raise ValueError('绑定来源已变化，请重新选择')
    candidate, review = workflows.compile_card(connections.config, base, request)
    if link:
        if not any(s['match']['sourceId'] == source['id'] for s in review['subscriptions']):
            raise ValueError('来源未用于所选流程')
        review['external'].insert(0, '连接' + guide.adapter.presentation['name'] + '账号 ' + link['verified']['summary'][0])
    return candidate, review
