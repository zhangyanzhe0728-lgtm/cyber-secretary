"""各接入声明可以跨来源识别的资源及版本。只提取引用，不判断如何处理。"""
import re

_MERGE_REQUEST = re.compile(r'https?://[\w.:-]+/[\w./-]+/-/merge_requests/\d+')


def _chat(data):
    content = ' '.join(c.get('text', '') for c in data.get('content', []) if c.get('type') == 'text')
    return sorted(set(_MERGE_REQUEST.findall(content))), None


def _change(data):
    return sorted(set(_MERGE_REQUEST.findall(data.get('url', '')))), data.get('sha')


resolvers = {'dingtalk.message.received': _chat, 'gitlab.mr': _change}


def resource_links(event):
    resolve = resolvers.get(event['type'])
    return resolve(event['data']) if resolve else ([], None)
