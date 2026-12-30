"""本机工作台读写信件。只接受主人页面的操作，不对工具桥开放。"""
from .storage import digest, field, letter, one
from .listing import classify


TERMINAL = {'completed','failed','stopped','interrupted'}


def _retryable(status, kind):
    # 结果未知时必须先在原助手核实。版本信的确认仍绑定原稿，跳过该轮后可显式重投。
    return status in TERMINAL or (kind == 'thread' and status == 'skipped')


def handle(config, secretary, args):
    box = config.mailbox
    chats = getattr(secretary, 'conversations', None)

    def status(ident):
        if chats:
            # 本机已保存但尚未成功路由的回执没有会话。保留详情和原信重试入口。
            with config.journal.db() as db:
                if not db.execute('SELECT 1 FROM inbox WHERE id=?', (ident,)).fetchone():
                    return None
        session = chats.for_job(ident, any_role=True) if chats else secretary
        with session.db() as db:
            return db.execute('SELECT status,turn_id,queue_version FROM jobs WHERE id=?', (ident,)).fetchone()

    op = args.get('action')
    if op in ('announcements', 'saveAnnouncements', 'testAnnouncement', 'stopAnnouncements',
              'announcementCapture'):
        if not box.notifications:
            if op == 'announcementCapture':
                return {}  # 未接入本机播报的系统仍可单独口述。
            if op == 'announcements':
                return dict(available=False, issue='当前系统不支持本机播报。')
            raise ValueError('当前系统不支持本机播报')
        voice = box.notifications.announcements
        return voice.capture(args) if op == 'announcementCapture' else voice.handle(args)
    if op in ('notifications', 'testNotification'):
        if not box.notifications:
            if op == 'notifications' and 'enabled' not in args:
                return dict(available=False, enabled=False, issue='当前服务未接入系统通知。')
            raise ValueError('当前服务未接入系统通知')
        if op == 'testNotification':
            return box.notifications.test()
        return box.notifications.settings(enabled=args.get('enabled'))
    if op in ('view','open','acknowledge'):
        result = box.detail(args.get('id'), mark=op=='open', acknowledge=op=='acknowledge')
        if result['replies']:
            with config.journal.db() as journal:
                for entry in result['replies']:
                    trace = journal.execute('SELECT state FROM inbox WHERE id=?', (entry['eventId'],)).fetchone()
                    if trace:
                        entry['delivery'] = trace[0]
                    entry['unknownReceipt'] = config.journal.uncertain_receipt(journal, entry['eventId'])
                    job = status(entry['eventId'])
                    if job:
                        entry['processing'] = job[0]
                        entry['attempt'] = digest([entry['eventId'], *job])
                        entry['canRetry'] = (entry is result['replies'][-1] and result['state'] == 'submitted'
                                             and not entry['unknownReceipt'] and entry['delivery'] == 'queued'
                                             and _retryable(job[0], result['kind']))
        current = result['replies'][-1] if result['replies'] else {}
        result['section'], result['reason'] = classify(result, current.get('delivery'), current.get('processing'))
        if result['state']=='submitted' and current.get('unknownReceipt'):
            result.update(section='mine', reason='receipt')
        return result
    if op=='attachment':
        with box.db() as db:
            row = one(db, 'SELECT attachment FROM responses WHERE letter=? AND id=?',
                      field(args.get('id')), field(args.get('responseId')))
            return box.attachment(db, row['attachment'])
    if op=='respond':
        return box.submit(args['response'], secretary.enqueue)
    if op=='redeliver':
        field(args.get('eventId'))
        with box.db() as db:
            kind = letter(db, args.get('id'))['kind']
        def unhandled(ident):
            row = status(ident)
            if args.get('attempt') != (digest([ident, *row]) if row else None):
                raise ValueError('原助手已经更新处理结果，请刷新原信后再核对')
            return row and _retryable(row[0], kind)
        return box.redeliver(args, secretary.enqueue, unhandled=unhandled)
    raise ValueError('未知站内信操作')
