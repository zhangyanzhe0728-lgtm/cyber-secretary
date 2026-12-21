"""从当前事件解析唯一 GitLab 资源。只查询已绑定项目，不接受模型指定的站点、编号或令牌。"""
import asyncio
from datetime import datetime
from hashlib import sha256
import json
import os
import re
from urllib.parse import quote, urlsplit

from events.impl.dingtalk import MESSAGE_RECEIVED
from events.impl.feeds import validate_git
from events.registry import ToolRefused

_NUMBER = re.compile('[1-9][0-9]{0,18}')
_SHA = re.compile('[0-9a-f]{40}(?:[0-9a-f]{24})?')
_LINK = re.compile(r'[a-z][a-z0-9+.-]{0,15}://[^\s<>【】《》。，、；！？（）()\[\]"\']+', re.I)
_INVALID = '请在本条正文明确指定已绑定项目的唯一合并请求链接或 !编号'
_CHANGED = 'GitLab 资源版本或状态已变化，请按最新事实重新核对'
_LIMIT = 24 * 1024
_PAGE = 50


def _digest(*parts):
    return sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _binding(source):
    try:
        c = source['config']
        validate_git(c)
        site = urlsplit(c['url'])
        # 沿用轮询的站点契约，另外拒绝含转义符、空白、用户信息或歧义端口的域名。
        if (source['kind'] == 'gitlab' and source['id'] and len(c['project']) <= 512 and len(site.netloc) <= 255
                and '.' not in c['project'].split('/') and site.port != 0
                and re.fullmatch(r'https://(?:[\w.-]+|\[[\da-fA-F:]+\])(?::[0-9]{1,5})?/?',
                                 c['url'], re.I | re.ASCII)):
            return c, 'https://' + site.netloc.lower()
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    raise ValueError('请先核对 GitLab 来源配置')


def _number_in_message(data, prefix, project):
    # 只看提取后的本条文本，不解析 raw、附件或被引用的历史消息。
    parts = data.get('content')
    if not isinstance(parts, list) or len(parts) > 100:
        raise ToolRefused(_INVALID)
    content = [p.get('text') for p in parts if isinstance(p, dict) and p.get('type') == 'text']
    if any(not isinstance(s, str) for s in content) or sum(map(len, content)) > 16000:
        raise ToolRefused(_INVALID)
    text = ' '.join(line for p in content for line in p.splitlines() if not line.lstrip().startswith('>'))
    found = set()
    for m in _LINK.finditer(text):
        link = m.group().rstrip('.,;')
        hit = re.fullmatch(re.escape(prefix) + r'([0-9]+)(?:/diffs)?/?(?:#[a-zA-Z0-9_-]+)?', link)
        if not hit:
            raise ToolRefused(_INVALID)
        found.add(hit[1])
    text = _LINK.sub(' ', text)
    # 同文其他项目、残缺链接、歧义编号均不能成为读取当前项目的依据。
    if ('://' in text or 'merge_requests/' in text or text.count('!') > 16 or
            re.search(r'(?<![\w.-])[\w.-]+/[\w.-]+\s+!', text)):
        raise ToolRefused(_INVALID)
    for m in re.finditer(r'!([0-9]+)', text):
        before, after = text[:m.start()], text[m.end():]
        qualifier = re.search(r'(?<![\w./!@-])[\w./!@-]+$', before, re.ASCII)
        if (qualifier and qualifier.group() != project) or re.match(r'[a-zA-Z0-9_/!-]|\.[0-9]', after):
            raise ToolRefused(_INVALID)
        found.add(m[1])
    if len(found) != 1:
        raise ToolRefused(_INVALID)
    return found.pop()


def resolve(source, event):
    """无网络的绑定核对。键包含站点、项目、资源种类与编号，跨版本稳定。"""
    cfg, host = _binding(source)
    mr = cfg['feed'] == 'merge_requests'
    prefix = host + '/' + cfg['project'] + '/-/' + cfg['feed'] + '/'
    data = event.get('data') if isinstance(event, dict) else None
    if not isinstance(data, dict):
        raise ValueError('缺少原始事件')
    if event.get('type') == MESSAGE_RECEIVED and mr:
        number = _number_in_message(data, prefix, cfg['project'])
    else:
        number = data.get('number')
        if (event.get('sourceId') != source['id']
                or event.get('type') != ('gitlab.mr' if mr else 'gitlab.pipeline')
                or data.get('project') != cfg['project'] or not isinstance(number, str)
                or data.get('url') != prefix + number or not isinstance(data.get('sha'), str)
                or not _SHA.fullmatch(data['sha']) or not isinstance(data.get('state'), str)
                or not re.fullmatch('[a-z_]{1,48}', data['state'])
                or not mr and (not isinstance(data.get('title'), str) or not data['title'])):
            raise ValueError('GitLab 来源、项目与事件标识不一致')
    if not _NUMBER.fullmatch(number):
        raise ToolRefused('GitLab 资源编号无效')
    return dict(kind='merge_request' if mr else 'pipeline', number=number, project=cfg['project'],
                key=_digest(prefix, number), url=prefix+number)


class _Unavailable(ToolRefused):
    """次要证据缺失时保留已经核实的部分。"""


async def _get(client, path, *, params=None, trace=False):
    limit = 256 * 1024 if trace else 1024 * 1024
    async with client.stream('GET', path, params=params) as res:
        if res.status_code != 200:
            raise _Unavailable('GitLab 访问失败 HTTP ' + str(res.status_code))
        if res.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            raise _Unavailable('GitLab 返回了不支持的压缩格式')
        body = bytearray()
        async for part in res.aiter_bytes():
            if len(body) + len(part) > limit:
                raise _Unavailable('GitLab 响应超出本次读取上限')
            body.extend(part)
        if trace:
            return body.decode('utf-8', 'replace')
        try:
            data = json.loads(body.decode('utf-8'))
        except (UnicodeError, ValueError, RecursionError):
            raise _Unavailable('GitLab 响应格式无效') from None
        more = res.headers.get('x-next-page') or 'rel="next"' in res.headers.get('link','')
        return data, bool(more)


def _positive(value):
    return type(value) is int and 0 < value < 10**19


def _timestamp(value):
    try:
        return isinstance(value, str) and len(value) <= 64 and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


async def _metadata(client, path, ref, event):
    item, _ = await _get(client, path)
    mr = ref['kind'] == 'merge_request'
    if (not isinstance(item, dict) or not _positive(item.get('project_id'))
            or item.get('web_url') != ref['url']
            or mr and item.get('target_project_id', item['project_id']) != item['project_id']
            or str(item.get('iid' if mr else 'id')) != ref['number']):
        raise ToolRefused('GitLab 返回的项目或资源与授权目标不符')
    sha = item.get('sha')
    state = item.get('state' if mr else 'status')
    if (not isinstance(sha, str) or not _SHA.fullmatch(sha) or not isinstance(state, str)
            or not re.fullmatch('[a-z_]{1,48}', state)):
        raise ToolRefused('缺少可核对的提交和状态')
    data = event['data']
    if event['type'] != MESSAGE_RECEIVED and (sha != data['sha'] or state != data['state']):
        raise ToolRefused(_CHANGED)
    result = dict(ref, sha=sha, state=state, projectId=item['project_id'])
    if mr:
        refs = item.get('diff_refs') or {}
        if not isinstance(refs, dict) or refs.get('head_sha', sha) != sha:
            raise ToolRefused(_CHANGED)
        result['refs'] = {k:refs[k] for k in ('base_sha','start_sha','head_sha')
                          if isinstance(refs.get(k),str) and _SHA.fullmatch(refs[k])}
        count = str(item.get('changes_count'))
        result['fileCount'] = int(count) if re.fullmatch('[0-9]{1,8}', count) else None
        revision = [item.get('source_branch'), item.get('target_branch')]
        for key, branch in zip(('sourceBranch', 'targetBranch'), revision):
            if isinstance(branch, str) and 0 < len(branch) <= 255:
                result[key] = branch
    else:
        if (not isinstance(item.get('ref'), str) or not item['ref'] or item['ref'] != data.get('title')
                or len(item['ref']) > 255 or not _timestamp(item.get('updated_at'))):
            raise ToolRefused('流水线分支或更新时间无法核对')
        actual = 'tag' if item.get('tag') is True else 'branch' if item.get('tag') is False else None
        if ref.get('refType') and actual != ref['refType']:
            raise ToolRefused('流水线的分支或标签类型与授权不符，未读取任务或日志')
        result.update(ref=item['ref'], refType=actual)
        revision = item['updated_at']
    result['version'] = _digest(result, revision)
    return result


# 疑似包含凭据的差异不交给模型。诊断日志采用更窄的白名单，仅提取已知错误种类和短数值。
_SENSITIVE = re.compile(
    r'(?i)(?:authorization|bearer\s|cookie|token|passw(?:or)?d|private[_ -]?key|api[_ -]?key|secret|'
    r'glpat-|gh[pousr]_|sk-[A-Za-z0-9_-]{12}|AKIA[A-Z0-9]{16}|://[^/\s]+@|'
    r'[A-Za-z0-9_+=/-]{48,})')
_PRIVATE_FILE = re.compile(r'(?i)(?:^|/)(?:\.env(?:\.|$)|credentials(?:\.|$)|id_(?:rsa|ed25519)|'
                           r'[^/]*\.(?:pem|key|p12|pfx|jks)$)')


def _complete_patch(patch):
    """核对每段统一差异的行数。GitLab 未标注截断时也不能把半段代码当作完整证据。"""
    old = new = 0
    changed = False
    for line in patch.removesuffix('\n').split('\n'):
        header = re.match(r'^@@ -[0-9]+(?:,([0-9]{1,9}))? \+[0-9]+(?:,([0-9]{1,9}))? @@', line)
        if header:
            if old or new:
                return False
            old, new = (int(n or 1) for n in header.groups())
        elif line.startswith(('+', '-', ' ')):
            old -= line[0] != '+'
            new -= line[0] != '-'
            changed |= line[0] != ' '
        elif not line.startswith('\\ No newline at end of file'):
            return False
    return changed and not old and not new


def _files(entries, result, token):
    files, missing = result['files'], result['limitations']
    if not entries or len(entries) != result['fileCount'] or len(result['refs']) != 3:
        missing.append('缺少完整的差异基准或文件清单')
    budget = 16000
    seen = set()
    for item in entries:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k]
                                                 for k in ('old_path', 'new_path')):
            raise ToolRefused('差异文件名无法核对')
        old, new = item['old_path'], item['new_path']
        if new in seen or max(len(new), len(old)) > 512:
            missing.append('差异文件名重复或过长')
            break
        seen.add(new)
        patch = item.get('diff')
        if (item.get('too_large') or item.get('collapsed') or not isinstance(patch, str)
                or not patch.strip() or 'GIT binary patch' in patch or 'Binary files ' in patch
                or len(patch) <= budget and not _complete_patch(patch)):
            patch = ''
            if '部分差异缺失、折叠或超限' not in missing:
                missing.append('部分差异缺失、折叠或超限')
        if (any(_PRIVATE_FILE.search(p) for p in (old,new))
                or token in patch or _SENSITIVE.search(patch)):
            patch = ''
            if '部分文件或差异因敏感信息已隐藏' not in missing:
                missing.append('部分文件或差异因敏感信息已隐藏')
        entry = dict(oldPath=old, path=new, diff=patch)
        size = len(json.dumps(entry, ensure_ascii=False).encode())
        if size > budget:
            missing.append('差异超过本轮长度限制，只返回可容纳的部分')
            if budget > 1024:
                entry.update(diff=patch[:budget//8], truncated=True)
                files.append(entry)
            break
        budget -= size
        files.append(entry)


_DIAGNOSTIC = re.compile(
    r'(?i)\b(?:AssertionError|TypeError|ReferenceError|SyntaxError|ModuleNotFoundError|'
    r'ImportError|KeyError|ValueError|IndexError|AttributeError|TimeoutError|MemoryError|'
    r'segmentation fault|out of memory|timed out|command not found|no such file or directory|'
    r'error TS[0-9]{3,5}|assert -?[0-9]{1,6} (?:!=|==) -?[0-9]{1,6}|'
    r'(?:exit (?:code|status)|expected|received|actual) ?[:=]? ?-?[0-9]{1,6}(?:\.[0-9]{1,3})?)(?!\w)')


def _diagnostics(trace, token):
    safe = []
    for line in trace.splitlines():
        if len(line) > 1024:
            continue
        line = ' '.join(re.sub(r'\x1b\[[0-9;]*m', '', line).split())
        if token in line or _SENSITIVE.search(line) or line.startswith('$'):
            continue
        for match in _DIAGNOSTIC.finditer(line):
            text = match[0].strip()
            if text not in safe:
                safe.append(text)
            if len(safe) == 8:
                return safe
    return safe


async def _jobs(client, base, entries, result, logs, token):
    if not entries:
        result['limitations'].append('流水线失败，但没有可核对的失败任务')
    prefix = result['url'].rsplit('pipelines/', 1)[0] + 'jobs/'
    seen = set()
    for job in entries:
        pipe = job.get('pipeline') if isinstance(job, dict) else None
        if (not isinstance(pipe, dict) or not _positive(job.get('id')) or job.get('status') != 'failed'
                or job['id'] in seen or job.get('ref',result['ref']) != result['ref']
                or 'web_url' in job and job['web_url'] != prefix + str(job['id'])
                or not _positive(pipe.get('project_id')) or pipe['project_id'] != result['projectId']
                or str(pipe.get('id')) != result['number']
                or pipe.get('sha') != result['sha'] or pipe.get('ref') != result['ref']
                or not all(isinstance(job.get(k),str) and 0 < len(job[k]) <= 160 for k in ('stage','name'))):
            raise ToolRefused('失败任务与授权流水线不符')
        seen.add(job['id'])
        record = dict(id=job['id'], name=job['name'], stage=job['stage'], status='failed')
        if type(job.get('allow_failure')) is bool:
            record['allowFailure'] = job['allow_failure']
        result['jobs'].append(record)
    if not logs:
        return
    for record in result['jobs'][:2]:
        try:
            trace = await _get(client, base+'/jobs/'+str(record['id'])+'/trace', trace=True)
            record['diagnostics'] = _diagnostics(trace, token)
        except _Unavailable:
            record['diagnostics'] = []
        if not record['diagnostics']:
            result['limitations'].append('任务 '+str(record['id'])+' 没有可用的脱敏日志片段')
    if len(entries) > 2:
        result['limitations'].append('仅提取前两个失败任务的脱敏片段')


async def _fetch(client, source, event, ref, logs, token, version):
    cfg, host = _binding(source)
    base = host + '/api/v4/projects/' + quote(cfg['project'], safe='')
    path = base + '/' + cfg['feed'] + '/' + ref['number']
    result = await _metadata(client, path, ref, event)
    if version is not None:
        if result['version'] != version:
            raise ToolRefused(_CHANGED)
        return True
    mr = ref['kind'] == 'merge_request'
    result.update(limitations=[], **({'files':[]} if mr else {'jobs':[]}))
    if mr or result['state'] == 'failed':
        params = dict(per_page=_PAGE)
        if not mr:
            params.update({'scope[]':'failed', 'include_retried':'false'})
        try:
            items, more = await _get(client, path+('/diffs' if mr else '/jobs'), params=params)
            if not isinstance(items, list):
                raise ToolRefused('无法核对 GitLab 返回的清单')
            if more or len(items) > _PAGE or len(items) == _PAGE and (not mr or result['fileCount'] != _PAGE):
                result['limitations'].append('仅核对首批文件或任务，完整范围待确认')
            if mr:
                _files(items[:_PAGE], result, token)
            else:
                await _jobs(client, base, items[:10], result, logs, token)
                if len(items) > 10:
                    result['limitations'].append('仅列出前十个失败任务')
        except _Unavailable as exc:
            result['limitations'].append(str(exc))
        # 防止翻页、抓取内容时已切换到了不同的提交或重试结果。
        if result['version'] != (await _metadata(client, path, ref, event))['version']:
            raise ToolRefused(_CHANGED)
    result['complete'] = not result['limitations']
    encoded = json.dumps(result, ensure_ascii=False)
    if json.dumps(token)[1:-1] in encoded or len(encoded.encode()) > _LIMIT:
        raise ToolRefused('GitLab 结果包含敏感信息或超出长度限制')
    return result


def _client(token, *, transport=None):
    import httpx
    return httpx.AsyncClient(headers={'PRIVATE-TOKEN':token, 'Accept-Encoding':'identity'},
                             timeout=7, follow_redirects=False, trust_env=False, transport=transport)


async def _query(source, event, ref, logs, token, version, guard):
    import httpx

    async def before_request(_):
        guard()

    try:
        async with asyncio.timeout(24), _client(token) as client:
            if guard is not None:
                # 每次出站前核对同一授权，包括读取任务清单后的每份日志。配置锁不跨网络。
                client.event_hooks['request'].append(before_request)
            return await _fetch(client, source, event, ref, logs, token, version)
    except PermissionError:
        raise
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL):
        raise ToolRefused('GitLab 读取失败，请核对连接与项目权限') from None
    except (OSError, UnicodeError, RecursionError):
        raise ValueError('GitLab 读取失败，请核对连接与项目权限') from None


def _read(source, event, logs, version, ref_type, guard):
    ref = resolve(source, event)
    if ref_type is not None:
        if ref['kind'] != 'pipeline' or ref_type not in ('branch', 'tag'):
            raise ValueError('只允许为流水线指定分支或标签类型')
        ref['refType'] = ref_type
    if type(logs) is not bool or (logs and ref['kind'] != 'pipeline'):
        raise ValueError('仅授权的流水线可查询任务日志')
    token = os.environ.get(source['config']['tokenEnv'], '')
    if not re.fullmatch('[!-~]{1,1024}', token):
        raise ToolRefused('GitLab 令牌环境变量未设置或格式无效')
    return asyncio.run(_query(source, event, ref, logs, token, version, guard))


def read(source, event, *, logs=False, ref_type=None, guard=None):
    """读取当前事件的证据。complete 仅表示本次授权范围内未发现缺口，不代表业务结论。"""
    return _read(source, event, logs, None, ref_type, guard)


def verify(source, event, version, *, ref_type=None, guard=None):
    """写回前复核同一资源和版本，不再次读取代码差异或日志。"""
    if not isinstance(version, str) or not re.fullmatch('[0-9a-f]{64}', version):
        raise ValueError('请提供有效的资源版本')
    return _read(source, event, False, version, ref_type, guard)
