"""随项目提供的主动提交和轮询来源。"""
from datetime import datetime, timedelta, timezone
import os
import re
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..registry import Adapter, ENV_NAME, make_event, register_source


def validate_timer(c):
    try:
        ZoneInfo(c['zone'])
        datetime.strptime(c['time'], '%H:%M')
        if (c['missed'] not in ('skip', 'latest') or
                not re.fullmatch('[1-7](,[1-7])*', c['days'])):
            raise ValueError()
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError('请检查时区、时分和星期（1–7，逗号分隔）') from exc


def next_tick(config, now):
    zone = ZoneInfo(config['zone'])
    local = now.astimezone(zone)
    for i in range(15):
        date = local.date() + timedelta(days=i)
        if str(date.isoweekday()) in config['days'].split(','):
            slot = datetime.combine(date, datetime.strptime(config['time'], '%H:%M').time(), zone)
            if slot > local and datetime.fromtimestamp(slot.timestamp(), zone) == slot:
                return slot.isoformat()


def timer(source, cursor, now):
    c = source['config']
    zone = ZoneInfo(c['zone'])
    local = now.astimezone(zone)
    for i in range(8):
        date = local.date() - timedelta(days=i)
        if str(date.isoweekday()) not in c['days'].split(','):
            continue
        slot = datetime.combine(date, datetime.strptime(c['time'], '%H:%M').time(), zone)
        elapsed = now.timestamp() - slot.timestamp()
        if elapsed < 0 or datetime.fromtimestamp(slot.timestamp(), zone) != slot:
            continue
        if cursor and slot.timestamp() <= float(cursor):
            break
        if elapsed < 60 or (cursor and c['missed'] == 'latest'):
            stamp = slot.isoformat()
            yield make_event(source, 'timer.tick', stamp, stamp, now,
                             dict(schedule=source['name'], slot=stamp, zone=c['zone']))
        break


def validate_timer_sample(source, event):
    data, config = event['data'], source['config']
    if data.get('schedule',source['name'])!=source['name'] or data.get('zone',config['zone'])!=config['zone']:
        raise ValueError('定时样本的计划名称或时区与来源不符')
    if 'slot' in data:
        try:
            instant = datetime.fromisoformat(data['slot'])
            if instant.tzinfo and any(e.data['slot']==data['slot'] for e in timer(source,None,instant.astimezone(timezone.utc))):
                return
        except (TypeError, ValueError, OverflowError):
            pass
        raise ValueError('定时样本的 slot 必须是该计划实际能产生的带时区时间')


def validate_git_sample(source, event):
    if event['data'].get('project',source['config']['project'])!=source['config']['project']:
        raise ValueError('样本项目与 GitLab 来源不符')


def validate_git(c):
    url = urlparse(c['url'])
    if (url.scheme != 'https' or not url.hostname or url.username or url.query or url.fragment
            or url.path not in ('', '/') or not ENV_NAME.fullmatch(c['tokenEnv'])
            or not re.fullmatch(r'[\w.-]+(/[\w.-]+)+', c['project'])
            or '..' in c['project'] or c['feed'] not in ('merge_requests', 'pipelines')):
        raise ValueError('请填写 HTTPS 站点、组/项目和令牌环境变量名')


def gitlab(source, cursor, now):
    import httpx
    c = source['config']
    token = os.environ.get(c['tokenEnv'])
    if not token:
        raise ValueError('未设置 GitLab 令牌环境变量')
    base = c['url'].rstrip('/') + '/api/v4/projects/' + quote(c['project'], safe='') + '/' + c['feed']
    start = datetime.fromtimestamp(float(cursor or now.timestamp()) - (2 if cursor else 0), timezone.utc)
    params = dict(updated_after=start.isoformat(), order_by='updated_at', sort='asc', per_page=100)
    is_mr = c['feed'] == 'merge_requests'
    if is_mr:
        params['scope'] = 'all'
    for page in range(1, 101):
        res = httpx.get(base, headers={'PRIVATE-TOKEN': token}, params=dict(params, page=page),
                        timeout=10, follow_redirects=False)
        if res.status_code != 200:
            raise ValueError('GitLab 访问失败 HTTP ' + str(res.status_code))
        items = res.json()
        for item in items:
            stamp = item['updated_at']
            data = dict(project=c['project'], number=str(item['iid' if is_mr else 'id']),
                        url=item['web_url'], state=item['state' if is_mr else 'status'],
                        sha=item.get('sha') or '', title=item.get('title') or item.get('ref', ''))
            yield make_event(source, 'gitlab.mr' if is_mr else 'gitlab.pipeline',
                             [data['url'], data['sha'], data['state'], stamp], stamp, now, data)
        if not res.headers.get('x-next-page') and len(items) < 100:
            return
    raise ValueError('GitLab 结果超出分页上限，已保留游标')


git_fields = dict(project='项目', number='编号', url='链接', state='状态', sha='提交', title='标题或分支')

def register():
    register_source('manual', Adapter('手动请求', {}, {'manual.request': ('提交请求', dict(text='请求正文'))},
                                      lambda config: None, None, immutable=True))
    register_source('timer', Adapter('定时计划', dict(time=['触发时间', '09:00'], days=['星期一到日', '1,2,3,4,5'],
        zone=['时区', 'Asia/Shanghai'], missed=['错过的时段', ['skip', 'latest']]),
        {'timer.tick': ('定时触发', dict(schedule='计划', slot='计划时间', zone='时区'))}, validate_timer, timer, 10, subscription_required=True, next_run=next_tick,
        validate_sample=validate_timer_sample))
    register_source('gitlab', Adapter('GitLab', dict(url=['实例地址', 'https://gitlab.com'],
        project=['组/项目', ''], tokenEnv=['令牌环境变量', 'GITLAB_TOKEN'], feed=['监听对象', ['merge_requests', 'pipelines']]),
        {'gitlab.mr': ('合并请求更新', git_fields), 'gitlab.pipeline': ('流水线更新', git_fields)}, validate_git, gitlab, 60, subscription_required=True,
        isolated=True, validate_sample=validate_git_sample,
        type_filters={'gitlab.mr': {'feed':'merge_requests'}, 'gitlab.pipeline': {'feed':'pipelines'}}))
