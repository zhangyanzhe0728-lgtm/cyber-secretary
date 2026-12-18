"""本机工作台读写信件。只接受主人页面的操作，不对工具桥开放。"""
from .storage import field, one


TERMINAL = {'completed','failed','stopped','interrupted'}


def handle(config, secretary, args):
    box = config.mailbox
    op = args.get('action')
    if op in ('list', 'counts'):
        return box.listing(op=='counts')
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
            with secretary.db() as db, config.journal.db() as journal:
                for entry in result['replies']:
                    trace = journal.execute('SELECT state FROM inbox WHERE id=?', (entry['eventId'],)).fetchone()
                    if trace:
                        entry['delivery'] = trace[0]
                    job = db.execute('SELECT status FROM jobs WHERE id=?', (entry['eventId'],)).fetchone()
                    if job:
                        entry['processing'] = job[0]
                        entry['canRetry'] = job[0] in TERMINAL and result['state']=='submitted'
        return result
    if op=='attachment':
        with box.db() as db:
            row = one(db, 'SELECT attachment FROM responses WHERE letter=? AND id=?',
                      field(args.get('id')), field(args.get('responseId')))
            return box.attachment(db, row['attachment'])
    if op=='respond':
        return box.submit(args['response'], secretary.enqueue)
    if op=='redeliver':
        def unhandled(ident):
            with secretary.db() as db:
                row = db.execute('SELECT status FROM jobs WHERE id=?', (ident,)).fetchone()
            return row and row[0] in TERMINAL
        return box.redeliver(args, secretary.enqueue, unhandled=unhandled)
    raise ValueError('未知站内信操作')
