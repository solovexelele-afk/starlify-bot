"""Вход приложения Starlify Wallet в Starlify Pay без Telegram внутри.
Приложение получает код, человек подтверждает его кнопкой в боте, и сервер выдаёт приложению сессию.
Секретные фразы и ключи кошелька здесь не участвуют; в базе хранится только отпечаток сессии."""
import hashlib, hmac, secrets, threading

import pay

PENDING_TTL = 300
SESSION_TTL = 30 * 86400
BLOCKED = ('key', 'add', 'remove')     # ключи API и команду из приложения не трогаем, только из Telegram

_pending = {}
_lock = threading.Lock()

def _hash(text): return hashlib.sha256(text.encode()).hexdigest()

def init():
    pay.D.run('CREATE TABLE IF NOT EXISTS app_sessions (hash TEXT PRIMARY KEY, tg_id BIGINT, created BIGINT, expires BIGINT)')

def _clean():
    t = pay.C.now()
    for k in [k for k, v in _pending.items() if t - v['at'] > PENDING_TTL]: _pending.pop(k, None)

def start(ip):
    with _lock:
        _clean()
        if len(_pending) >= 500 or sum(v['ip'] == ip for v in _pending.values()) >= 5:
            raise pay.PayError('Слишком много попыток, подожди несколько минут')
        link, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
        used = {v['code'] for v in _pending.values()}
        code = None
        while code is None or code in used:    # 8 цифр и без повторов: опечатка не должна попасть в чужой вход
            n = f'{secrets.randbelow(10**8):08d}'; code = n[:4] + ' ' + n[4:]
        _pending[link] = {'secret': _hash(secret), 'code': code, 'ip': ip, 'at': pay.C.now(), 'user': None}
    return {'link': link, 'secret': secret, 'code': code}

def poll(link, secret):
    with _lock:
        _clean()
        p = _pending.get(link)
        if not p or not hmac.compare_digest(p['secret'], _hash(secret)): raise pay.PayError('Код устарел, начни заново')
        if not p['user']: return {'wait': True}
        _pending.pop(link)
    token, t = secrets.token_urlsafe(32), pay.C.now()
    pay.D.run('DELETE FROM app_sessions WHERE expires<?', (t,))
    pay.D.run('INSERT INTO app_sessions (hash, tg_id, created, expires) VALUES (?,?,?,?)', (_hash(token), p['user'], t, t + SESSION_TTL))
    return {'token': token}

def user_of(token):
    """Пользователь по сессии приложения или None. Заблокированные не проходят."""
    if not token: return None
    row = pay.D.one('SELECT tg_id FROM app_sessions WHERE hash=? AND expires>?', (_hash(token), pay.C.now()))
    if not row: return None
    u = pay.C.db.one('SELECT first_name, username, banned FROM users WHERE tg_id=?', (row[0],))
    if not u or u[2]: return None
    return {'id': row[0], 'first_name': u[0], 'username': u[1]}

def logout(token): pay.D.run('DELETE FROM app_sessions WHERE hash=?', (_hash(token),))

def profile(u):
    raws = pay.C.db.run('SELECT raw FROM addrs WHERE tg_id=? ORDER BY id', (u['id'],), fetch=True)
    return {'name': u.get('first_name') or '', 'username': u.get('username') or '', 'addresses': [r[0] for r in raws]}

# ---------------------------------------------------------------- сторона бота
_tries = {}

def by_code(tg_id, chat, text):
    """Человек прислал код из приложения. False — это не код, бот обрабатывает сообщение дальше."""
    t = pay.C.now()
    recent = [x for x in _tries.get(tg_id, []) if t - x < PENDING_TTL]
    if len(recent) >= 5: return False
    n = ''.join(c for c in text if c.isdigit())
    with _lock:
        _clean()
        link = next((k for k, v in _pending.items() if v['code'].replace(' ', '') == n and not v['user']), None)
    if not link:
        _tries[tg_id] = recent + [t]
        return False
    ask(chat, link)
    return True

def ask(chat, link):
    p = _pending.get(link)
    if not p or pay.C.now() - p['at'] > PENDING_TTL: return pay.C.send(chat, 'Код устарел. Нажми «Подключить» в приложении ещё раз.')
    pay.C.send(chat, f'📱 <b>Вход из приложения Starlify Wallet</b>\n\nКод: <code>{p["code"]}</code>\n\n'
                     'Подтверждай, только если ты сам сейчас нажал «Подключить» и на экране приложения тот же код. '
                     'Если ссылку тебе прислали — нажми «Отмена»: иначе чужой человек увидит твой Starlify Pay.',
               [[pay.C.B('✅ Это я', f'l:ok:{link}'), pay.C.B('Отмена', f'l:no:{link}')]])

def callback(u, chat, data):
    parts = data.split(':')
    if parts[1] == 'off':
        pay.D.run('DELETE FROM app_sessions WHERE tg_id=?', (u['id'],))
        return pay.C.send(chat, 'Все приложения отключены.')
    link = parts[2] if len(parts) > 2 else ''
    with _lock:
        p = _pending.get(link)
        if not p or p['user'] or pay.C.now() - p['at'] > PENDING_TTL: return pay.C.send(chat, 'Код уже не действует.')
        if parts[1] != 'ok':
            _pending.pop(link)
            return pay.C.send(chat, 'Вход отменён.')
        p['user'] = u['id']
    pay.C.send(chat, '✅ Приложение подключено на 30 дней. Выводы всё равно подтверждаются здесь кнопкой.',
               [[pay.C.B('Отключить все приложения', 'l:off')]])
