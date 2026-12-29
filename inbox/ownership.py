"""原信的处理目标只取服务端路由，不接受工具参数、订阅当前分工或来信正文。"""
from sessions.roles import DEFAULT, target_role


def sender(config, origin):
    """业务工具在调用前已核验本轮身份。兼容单秘书时期直接生成的本机信件。"""
    journal = getattr(config, 'journal', None)
    if journal is None:
        return None
    try:
        return journal.target_for(origin)
    except ValueError:
        if 'team' in config.read():
            raise PermissionError('请先核对发信事件的原秘书和助手') from None
        return None


def record(db, ident, target):
    if target:
        db.execute('INSERT INTO letter_targets(letter,role_id,target) VALUES (?,?,?)',
                   (ident, target_role(target), target))


def original(box, db, message, *, required=True):
    """旧版信件只属于原秘书，助手仍能从已过期事件的投递记录找回。"""
    row = db.execute('SELECT role_id,target FROM letter_targets WHERE letter=?', (message['id'],)).fetchone()
    if row:
        if (target_role(row['target']) != row['role_id']
                or box.config.journal.target_for(message['origin']) != row['target']):
            raise ValueError('原信的处理目标与所属秘书不一致，请核对原记录')
        return row['target']
    journal = getattr(box.config, 'journal', None)
    if journal:
        try:
            target = journal.target_for(message['origin'])
        except ValueError:
            if required:
                raise ValueError('未找到原信的处理目标，请核对原记录') from None
        else:
            if target_role(target) != DEFAULT:
                raise ValueError('原信缺少所属秘书的记录，请核对原记录')
            return target
    return None


def check(box, db, message, target):
    expected = original(box, db, message, required=bool(target and target_role(target) != DEFAULT))
    if expected and target != expected:
        raise PermissionError('本轮不能访问该事项，请在原秘书和原助手核对')


def check_request(box, db, prior, target):
    """幂等命中也只能向原处理目标返回凭据。"""
    if prior:
        message = db.execute('SELECT id,origin FROM letters WHERE id=?', (prior['letter'],)).fetchone()
        if not message:
            raise ValueError('未找到原信，请核对原记录')
        check(box, db, message, target)
