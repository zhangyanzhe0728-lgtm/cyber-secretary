"""三种助手共用的一次提醒验收。只预设合成模型的工具选择和触发时刻。"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from events import adapters


def check(runtime, session, *, prepare, submit, finish, click):
    """走工作台、真实工具桥和事件路由。每轮另核对实际的工具回执。"""
    cfg = runtime.config
    zone = 'Asia/Shanghai'
    slot = (datetime.now(ZoneInfo(zone)) + timedelta(days=1)).replace(
        hour=15, minute=0, second=0, microsecond=0)
    title = '给小林发报价单'
    target = dict(date=slot.date().isoformat(), time='15:00', zone=zone, missed='latest')
    before = cfg.read()
    total = cfg.mailbox.listing()['total']

    def decision(review, action, **fields):
        return click(op='setupDecision', action=action, id=review['id'], threadId=session.thread_id, **fields)

    def attempts(ident, name):
        with cfg.journal.db() as db:
            return [tuple(r) for r in db.execute(
                'SELECT state,detail FROM attempts WHERE id=? AND name=? ORDER BY rowid', (ident, name))]

    def propose(seq):
        prepare([('get_event_definition', dict(type='owner.message')),
                 ('inspect_setup', {}),
                 ('inspect_setup', dict(topic='reminder')),
                 ('propose_setup', dict(mode='schedule', baseRevision=cfg.read()['revision'],
                                        schedule=dict(target, title=title)))])
        ident = submit(seq, '明天下午三点提醒我给小林发报价单，只通知我本人。')
        finish(ident)
        assert attempts(ident, 'get_event_definition') == [('ok', '')]
        assert attempts(ident, 'inspect_setup') == [('ok', ''), ('ok', '')]
        expected = 'awaiting_confirmation' if seq == 1 else 'unchanged'
        assert attempts(ident, 'propose_setup') == [('ok', expected)]
        review = cfg.setup.visible(session)
        assert review['schedule']['title'] == title and review['schedule']['config'] == target
        return review

    def reschedule(review, when):
        snapshot = cfg.read()
        result = decision(review, 'reschedule', config=when)
        changed = cfg.setup.visible(session)
        assert changed['id'] == result['id'] != review['id']
        assert changed['state'] == 'ready' and changed['schedule']['config'] == when
        assert {r['matched'] for r in changed['samples']} == {True, False}
        assert cfg.read() == snapshot and cfg.mailbox.listing()['total'] == total
        return changed

    def confirm(review):
        assert not review['blockers'] and not review['external']
        saved = decision(review, 'apply')
        assert saved == decision(review, 'apply')
        assert saved['savedRevision'] == review['baseRevision'] + 1
        runtime.apply(cfg.read())
        result = cfg.setup.visible(session)
        assert result['state'] == 'saved' and result['schedule']['stage'] == 'waiting'
        return result

    initial = propose(1)
    assert initial['mode'] == 'create' and initial['state'] == 'ready'
    assert initial['schedule']['stage'] == 'draft' and not initial['schedule']['duplicate']
    assert all(cfg.read()[name] == before[name] for name in ('sources', 'subscriptions'))
    later = confirm(reschedule(initial, dict(target, time='16:00')))
    confirm(reschedule(later, target))
    doc = cfg.read()
    for name in ('sources', 'subscriptions'):
        assert doc[name][:-1] == before[name]
    source, sub = doc['sources'][-1], doc['subscriptions'][-1]
    assert source['kind'] == 'timer' and source['config'] == target
    assert sub['match'] == {'sourceId': source['id'], 'type': 'timer.tick'}
    assert sub['enabled'] and sub['delivery'] == 'internal'
    assert sub['tools'] == sub['autoTools'] == ['send_inbox_message'] and sub['noticePerEvent']
    same = propose(2)
    assert same['state'] == 'saved' and same['schedule']['duplicate']
    assert cfg.read() == doc and cfg.mailbox.listing()['total'] == total

    when = slot.astimezone(timezone.utc)
    assert not list(adapters.timer(source, None, when - timedelta(seconds=1)))
    event, = adapters.timer(source, None, when)
    assert event.data['slot'] == slot.isoformat() and event.data['schedule'] == title
    assert not list(adapters.timer(source, when.timestamp(), when + timedelta(days=7)))
    body = f"提醒你{title}。原定 {target['date']} {target['time']}（{zone}）。"
    send = ('send_inbox_message', dict(kind='notice', title=title, body=body,
            purpose='reminder', requestKey=event.id, caseKey=event.id))
    retry = (send[0], dict(send[1], requestKey='retry-after-timeout', caseKey=event.data['slot']))
    prepare([('get_event_definition', dict(type='timer.tick')), send, retry])
    for _ in range(2):
        assert cfg.journal.route(doc, event, runtime.event_handler) == ([sub['id']], 'queued')
    finish(event.id)
    assert attempts(event.id, 'get_event_definition') == [('ok', '')]
    assert attempts(event.id, 'send_inbox_message') == [('ok', 'sent'), ('ok', 'existing')]
    assert cfg.mailbox.listing()['total'] == total + 1
    result = cfg.setup.visible(session)['schedule']
    assert result['stage'] == 'delivered' and not result['editable'] and result['nextTick'] is None
    letter = cfg.mailbox.detail(result['letter'])
    assert letter['originEventId'] == event.id and letter['originSubscriptionId'] == sub['id']
    assert letter['title'] == title and letter['body'] == body and letter['caseKey'] == event.id
    print('通过 · 单次提醒、两次改时与确认、同一提醒不重复创建、重复投递和重复调用只收一封信', flush=True)
