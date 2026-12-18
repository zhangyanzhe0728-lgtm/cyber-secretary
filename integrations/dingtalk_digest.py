"""将订阅提供的短讯排成钉钉两行列表。网址仅限该订阅明确列出的 HTTPS 站点。"""
from datetime import datetime
import re
from urllib.parse import urlsplit, unquote
from zoneinfo import ZoneInfo


HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
LINK = re.compile(r'\[([^\[\]\r\n]+)\]\((https://[^\s()<>\\\[\]]+)\)')


def _literal(value, limit):
    if (not isinstance(value, str) or not 0 < len(value.strip()) <= limit
            or re.search(r'[\x00-\x1f<>@*#\[\]\\|｜\x60]|://', value)):
        raise ValueError(f'请填写不含链接和排版符号的纯文字，最多 {limit} 字')
    return value.strip()


def validate(target):
    _literal(target.get('title'), 32)
    hosts = target.get('linkHosts')
    if (not isinstance(hosts, list) or len(hosts) > 100
            or any(not isinstance(h, str) or not HOST.fullmatch(h) or len(h) > 253 for h in hosts)
            or len(set(hosts)) != len(hosts)):
        raise ValueError('请逐个配置不重复的公开官网域名，不含协议、端口、通配符和路径')


def _url(value, hosts):
    # 排除跟踪/跳转参数、用户信息、内网地址和 Markdown 定界符。
    url = urlsplit(value)
    if (not value.startswith('https://') or len(value) > 384 or url.netloc not in hosts
            or not HOST.fullmatch(url.netloc)
            or not re.fullmatch(r'https://[a-z0-9.-]+(?:/[a-zA-Z0-9._~%/+:-]*)?(?:\?lang=(?:zh|en))?(?:#[a-zA-Z0-9._~-]+)?', value)
            or re.search(r'[\x00-\x1f<>@\\\[\]()]|://|(?:^|/)(?:\.\.|redirect|jump|out)(?:/|$)',
                         unquote(url.path), re.I)):
        raise ValueError('链接须为允许域名下的 HTTPS 直达页，除 lang=zh/en 不含参数或跳转。无法核实时请省略网址。')
    return value


def validate_markdown(text, hosts=()):
    """CLI 可能上传 Markdown 引用的本地文件，发送前再次排除图片、HTML、裸链和提及。"""
    for match in LINK.finditer(text):
        _url(match[2], hosts)
    plain = LINK.sub('', text)
    if ('![' in text or any(c in plain for c in '[]<>@') or '://' in plain or '\\' in text
            or re.search(r'[\r\x00-\x08\x0b\x0c\x0e-\x1f]', text)):
        raise ValueError('文字通知不能附带图片、标签、裸链或提醒')


def render(content, target, occurred_at):
    """输入每条一行「名称｜主题｜摘要｜可选网址」，日期、编号、加粗和换行由本机生成。"""
    validate(target)
    stamp = datetime.fromisoformat(occurred_at)
    if not stamp.tzinfo:
        raise ValueError('缺少通知事件的时区')
    day = stamp.astimezone(ZoneInfo('Asia/Shanghai'))
    title = target['title'].strip()
    blocks = [f"**{title}**　{day.month}月{day.day}日 · 周{'一二三四五六日'[day.weekday()]}"]
    rows = [s.strip() for s in content.splitlines() if s.strip()]
    if not 1 <= len(rows) <= 8:
        raise ValueError('两行简报应有 1 到 8 条内容')
    for index, line in enumerate(rows, 1):
        fields = [field.strip() for field in re.split(r'[|｜]', line)]
        if len(fields) not in (3, 4):
            raise ValueError('每条一行，按 名称｜主题｜一句摘要｜可选网址 提交，不要标题、编号或 Markdown')
        name, tag, summary = (_literal(value, limit) for value, limit in zip(fields, (32, 10, 48)))
        url = fields[3] if len(fields) == 4 else ''
        label = f"[{name}]({_url(url, target['linkHosts'])})" if url else f'**{name}**'
        blocks.append(f'{index:02d}　{label}　{tag}  \n{summary}')
    text = '\n\n'.join(blocks)
    validate_markdown(text, target['linkHosts'])
    if len(LINK.sub(r'\1', text).replace('**', '')) > target.get('maxLength', 1800) or len(text) > 4000:
        raise ValueError('简报内容过长，请精简文字或减少条目')
    return text
