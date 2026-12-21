"""随项目提供的主动提交和轮询来源。"""
from datetime import datetime, timedelta, timezone
import os
import re
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..registry import Adapter, ENV_NAME, make_event, register_source


def once_slot(config):
    """按计划的当地时间解析一次性时刻。遇到夏令时缺口或双重时刻，请用户重新指定。"""
    if 'date' not in config:
        return None
    try:
        value = config['date'] + 'T' + config['time']
        if 'days' in config or not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}', value):
            raise ValueError()
        zone = ZoneInfo(config['zone'])
        slot = datetime.fromisoformat(value).replace(tzinfo=zone)
        checked = slot.astimezone(timezone.utc).astimezone(zone)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError('请填写有效日期 YYYY-MM-DD、时间 HH:MM 和时区') from exc
    if checked != slot or slot.utcoffset() != slot.replace(fold=1).utcoffset():
        raise ValueError('所选时间在该时区不存在或出现两次，请换一个时间')
    return slot


def validate_timer(c):
    if 'date' in c:
        once_slot(c)
        if c.get('missed') not in ('skip', 'latest'):
            raise ValueError('请选择错过时段的处理方式')
        return
    try:
        ZoneInfo(c['zone'])
        datetime.strptime(c['time'], '%H:%M')
        if (c['missed'] not in ('skip', 'latest') or
                not re.fullmatch('[1-7](,[1-7])*', c['days'])):
            raise ValueError()
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError('请检查时区、时分和星期（1–7，逗号分隔）') from exc


def next_tick(config, now):
    if slot := once_slot(config):
        return slot.isoformat() if slot.timestamp() > now.timestamp() else None
    upcoming = _weekly_slot(config, now, 1)
    return upcoming.isoformat() if upcoming else None


def weekly_slot(config, now):
    """按计划当地日期取当前或最近一次有效的周时段，供采集和核对投递共用。"""
    return _weekly_slot(config, now, -1)


def _weekly_slot(config, now, direction):
    zone = ZoneInfo(config['zone'])
    local = now.astimezone(zone)
    days = config['days'].split(',')
    clock = datetime.strptime(config['time'], '%H:%M').time()
    # 夏令时跳过一个时段时，继续查找相邻一周。重复时段只取第一次。
    for i in range(15):
        date = local.date() + timedelta(days=i * direction)
        if str(date.isoweekday()) not in days:
            continue
        slot = datetime.combine(date, clock, zone)
        if ((slot.timestamp() > now.timestamp()) == (direction > 0)
                and datetime.fromtimestamp(slot.timestamp(), zone) == slot):
            return slot


def timer(source, cursor, now):
    c = source['config']
    if slot := once_slot(c):
        # 单次计划已在保存时核对未来时间。关机可能早于首次采集，补发无需已有游标。
        elapsed = now.timestamp() - slot.timestamp()
        if (elapsed >= 0 and (cursor is None or float(cursor) < slot.timestamp())
                and (elapsed < 60 or c['missed'] == 'latest')):
            yield tick(source, slot, now)
        return
    slot = weekly_slot(c, now)
    if slot and (cursor is None or slot.timestamp() > float(cursor)):
        if now.timestamp() - slot.timestamp() < 60 or (cursor is not None and c['missed'] == 'latest'):
            yield tick(source, slot, now)


def tick(source, slot, now):
    stamp = slot.isoformat()
    return make_event(source, 'timer.tick', stamp, stamp, now,
                      dict(schedule=source['name'], slot=stamp, zone=source['config']['zone']))


def validate_timer_sample(source, event):
    data, config = event['data'], source['config']
    if data.get('schedule',source['name'])!=source['name'] or data.get('zone',config['zone'])!=config['zone']:
        raise ValueError('定时样本的计划名称或时区与来源不符')
    if 'date' in config and 'slot' not in data:
        raise ValueError('单次计划样本需要包含实际时段 slot')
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
        validate_sample=validate_timer_sample, one_shot_at=once_slot,
        alternate_settings=dict(date=['指定日期', ''], time=['触发时间', '09:00'],
                                zone=['时区', 'Asia/Shanghai'], missed=['错过的时段', ['latest', 'skip']])))
    register_source('gitlab', Adapter('GitLab', dict(url=['实例地址', 'https://gitlab.com'],
        project=['组/项目', ''], tokenEnv=['令牌环境变量', 'GITLAB_TOKEN'], feed=['监听对象', ['merge_requests', 'pipelines']]),
        {'gitlab.mr': ('合并请求更新', git_fields), 'gitlab.pipeline': ('流水线更新', git_fields)}, validate_git, gitlab, 60, subscription_required=True,
        isolated=True, validate_sample=validate_git_sample,
        type_filters={'gitlab.mr': {'feed':'merge_requests'}, 'gitlab.pipeline': {'feed':'pipelines'}}))
