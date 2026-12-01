"""Чеки: оплатил GRAM на кошелёк сервиса, получатель забрал по ссылке.

Деньги чека лежат в той же таблице ledger под номером chk:<id>, выплата идёт тем же механизмом, что и вывод.
Состояние не хранится отдельно, а выводится из ledger и withdrawals, поэтому разойтись с деньгами не может.
Включается переменной CHECKS=1 (создание). Забрать уже оплаченный чек можно всегда.
"""
import os, re, secrets

import balance, pay

def _env_amount(name, default):
    try: return int(float(os.environ.get(name, '').strip() or default) * balance.NANO)
    except ValueError: return int(default * balance.NANO)

ON = os.environ.get('CHECKS', '').strip() == '1'
MIN = balance.MIN_WITHDRAW
MAX = _env_amount('CHECK_MAX', 10)       # потолок одного чека, GRAM

def enabled():
    return ON and balance.enabled()

def init():
    pay.D.run('CREATE TABLE IF NOT EXISTS checks (id TEXT PRIMARY KEY, net TEXT, creator BIGINT, amount BIGINT, created BIGINT)')

def get(cid):
    r = pay.D.one('SELECT id, creator, amount FROM checks WHERE id=? AND net=?', (cid, balance.NET))
    return dict(zip(('id', 'creator', 'amount'), r)) if r else None

def _pid(cid): return f'chk:{cid}'

def state(cid):
    """new — не оплачен, active — можно забрать, paying — отправляется, done — получен, check — разбирает админ"""
    r = pay.D.one("SELECT status FROM withdrawals WHERE project=? AND net=? AND status!='failed'", (_pid(cid), balance.NET))
    if r: return {'sent': 'paying'}.get(r[0], r[0])
    return 'active' if balance.total(_pid(cid)) > 0 else 'new'

def create(tg_id, amount):
    if not enabled(): raise pay.PayError('Чеки пока выключены')
    if not MIN <= amount <= MAX: raise pay.PayError(f'Сумма чека от {balance.fmt(MIN)} до {balance.fmt(MAX)} GRAM')
    since = pay.C.now() - 86400
    if pay.D.one('SELECT COUNT(*) FROM checks WHERE creator=? AND created>?', (tg_id, since))[0] >= 20:
        raise pay.PayError('Не больше 20 чеков в сутки')
    cid = secrets.token_hex(8)
    pay.D.run('INSERT INTO checks (id, net, creator, amount, created) VALUES (?,?,?,?,?)', (cid, balance.NET, tg_id, amount, pay.C.now()))
    return get(cid)

def deposit(event):
    """Перевод с комментарием SPC-<id> на всю сумму (плюс комиссия сети) активирует чек.
    Всё остальное остаётся незачисленным, и админ получает об этом сообщение."""
    for i, amount, comment, _ in balance.incoming(event):
        m = re.fullmatch(r'SPC-([0-9a-f]{16})', comment, re.I)
        c = get(m.group(1).lower()) if m else None
        if not c or amount < c['amount'] + balance.GAS or state(c['id']) != 'new': continue
        if balance.credit(f'dep:{event.get("event_id")}:{i}', _pid(c['id']), amount):
            pay.C.send(c['creator'], *_card(c, c['creator']))

def claim(tg_id, cid):
    """Отправляет чек на привязанный кошелёк. Создатель этим же действием забирает деньги назад."""
    c = get(cid)
    if not c: raise pay.PayError('Чек не найден')
    addrs = pay.C.user_addrs(tg_id)
    if not addrs: raise pay.PayError('Сначала привяжи кошелёк в боте')
    dest = addrs[0][1]
    owner = pay.C.db.one('SELECT banned FROM users WHERE tg_id=?', (c['creator'],))
    if (owner and owner[0]) or pay.C.is_banned_raw(dest): raise pay.PayError('Чек заблокирован')
    pid = _pid(cid)
    with balance._lock:      # под замком: два получателя не заберут один чек
        if state(cid) != 'active': raise pay.PayError('Чек уже получен или ещё не оплачен')
        balance.ensure_free()
        amount = balance.total(pid) - balance.GAS
        wid, cell = balance.prepare(pid, tg_id, dest, amount, amount, 0)
    balance.send_signed(wid, cell)
    return dest

def finished(cid, by_id, amount, status):
    """Вызывается из balance.check(), когда сеть ответила."""
    c = get(cid)
    if not c: return
    value = f'{balance.fmt(amount)} GRAM'
    if status == 'done':
        pay.C.send(by_id, f'✅ Чек на {value} зачислен на кошелёк')
        if by_id != c['creator']: pay.C.send(c['creator'], f'🎁 Твой чек на {value} получил {pay.H(pay.seller_name(by_id) or str(by_id))}')
    elif status == 'failed':
        pay.C.send(by_id, f'✖️ Сеть не приняла перевод по чеку на {value}. Открой чек и попробуй ещё раз')
    else:
        pay.C.send(by_id, f'⚠️ Не вижу перевод по чеку на {value}, администратор проверит вручную')

# ---------------------------------------------------------------- экраны бота
def _b(text, data): return pay.C.B(text, data)

def link(cid): return f'https://t.me/{pay.BOT_NAME}?start=chk_{cid}'

def _card(c, tg_id):
    cid = c['id']; st = state(cid); mine = tg_id == c['creator']
    title = f'<b>Чек на {balance.fmt(c["amount"])} GRAM</b>' + (' (тест)' if balance.TEST else '')
    menu = [_b('‹ В меню', 'm:home')]
    if st == 'new':
        if not mine: return title + '\n\nЧек ещё не оплачен.', [menu]
        total = c['amount'] + balance.GAS
        address, comment = balance.show_address(balance.pool_address()), balance_comment(cid)
        url = f'https://app.tonkeeper.com/transfer/{address}?amount={total}&text={comment}'
        return (title + f'\n\nОтправь <b>{balance.fmt(total)} GRAM</b> (с комиссией сети) на адрес:\n<code>{address}</code>\n'
                f'с комментарием (обязательно):\n<code>{comment}</code>\n\nПосле оплаты пришлю ссылку для получателя.',
                [[{'text': '💼 Оплатить через Starlify', 'web_app': {'url': pay.wallet_link(cid)}, 'style': 'success'}],
                 [{'text': 'Оплатить в Tonkeeper', 'url': url}], [_b('🔄 Проверить', f'k:o:{cid}')], menu])
    if st == 'active':
        if mine:
            return (title + f'\n\n✅ Оплачен. Отправь ссылку получателю, забрать может любой, у кого она есть:\n<code>{link(cid)}</code>',
                    [[_b('↩️ Вернуть себе', f'k:g:{cid}')], menu])
        return title + '\n\nДеньги придут на твой привязанный кошелёк.', [[_b('🎁 Получить', f'k:g:{cid}')], menu]
    return title + '\n\n' + {'paying': '⏳ Отправляется', 'done': '✅ Уже получен'}.get(st, '⚠️ На проверке'), [menu]

def info(cid):
    """Неоплаченный чек в виде счёта для кошелька (GET /pay/info/<id>)."""
    c = get(cid) if balance.enabled() else None
    if not c: return None
    return {'testnet': balance.TEST, 'status': 'active' if state(cid) == 'new' else 'paid', 'expires': pay.C.now() + 3600,
            'currency': 'GRAM', 'asset': 'TON', 'decimals': 9, 'main': str(c['amount'] + balance.GAS), 'fee': '0', 'fee_to': '',
            'to': balance.show_address(balance.pool_address()), 'comment': balance_comment(cid),
            'description': f'Чек на {balance.fmt(c["amount"])} GRAM (с комиссией сети)', 'seller': ''}

def balance_comment(cid): return f'SPC-{cid}'

def show(chat, tg_id, cid, mid=None):
    c = get(cid)
    if not c: return pay.C.send(chat, 'Чек не найден')
    return pay.C.show(chat, mid, *_card(c, tg_id)) if mid else pay.C.send(chat, *_card(c, tg_id))

def command(u, chat, args):
    """/check 1.5 — создать чек, /check — мои чеки"""
    menu = [[_b('‹ В меню', 'm:home')]]
    try:
        if args: return show(chat, u['id'], create(u['id'], balance.parse_amount(args[0]))['id'])
    except pay.PayError as e: return pay.C.send(chat, pay.H(str(e)), menu)
    if not balance.enabled(): return pay.C.send(chat, 'Чеки пока выключены', menu)
    rows = pay.D.run('SELECT id, amount FROM checks WHERE creator=? AND net=? ORDER BY created DESC LIMIT 10',
                     (u['id'], balance.NET), fetch=True)
    marks = {'new': 'не оплачен', 'active': 'ждёт получателя', 'paying': '⏳', 'done': '✅', 'check': '⚠️'}
    kb = [[_b(f'{balance.fmt(a)} GRAM · {marks.get(state(i), "")}', f'k:o:{i}')] for i, a in rows]
    return pay.C.send(chat, '<b>Чеки</b>\n\nСоздать: <code>/check 1.5</code>\nДеньги до получения хранит сервис.', kb + menu)

def callback(u, chat, mid, data):
    """k:o:<id> — открыть, k:g:<id> — забрать"""
    m = re.fullmatch(r'k:([og]):([0-9a-f]{16})', data)
    if not m: return
    act, cid = m.groups()
    if act == 'o': return show(chat, u['id'], cid, mid)
    menu = [[_b('🔄 Открыть чек', f'k:o:{cid}')], [_b('‹ В меню', 'm:home')]]
    try: claim(u['id'], cid)
    except pay.PayError as e: return pay.C.show(chat, mid, pay.H(str(e)), menu)
    except Exception as e:
        pay.C.log('check claim', cid, repr(e)); return pay.C.show(chat, mid, 'Не получилось, чек цел. Попробуй позже.', menu)
    return pay.C.show(chat, mid, '⏳ Отправил. Напишу, когда сеть подтвердит.', menu)
