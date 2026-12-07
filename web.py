"""Starlify Pay для кошелька Starlify: POST /pay/web/<действие>.
Кто это, решает подпись Telegram (initData) или сессия приложения, подтверждённая в боте (applink);
права проверяются на каждом действии."""
import json
from urllib.parse import parse_qs

import applink, balance, pay, projects

MAX_AGE = 86400      # для действий с деньгами вход старше суток не годится
NEED = {'project': ('owner', 'admin', 'viewer'), 'rename': ('owner',), 'mode': ('owner',), 'jar': ('owner', 'admin'),
        'quote': ('owner', 'admin'), 'withdraw': ('owner', 'admin'), 'invoice': ('owner', 'admin'), 'key': ('owner',),
        'add': ('owner',), 'remove': ('owner',), 'leave': ('admin', 'viewer')}

def user_of(init):
    u = pay.C.tg_user_from_init(init)
    if not u or not u.get('id'): return None
    try: fresh = pay.C.now() - int(parse_qs(init)['auth_date'][0]) <= MAX_AGE
    except (KeyError, ValueError, IndexError): return None
    return u if fresh else None

_hits = {}

def too_often(tg_id, limit=30, window=30):
    """Один человек не должен выбрать весь лимит запросов к блокчейну."""
    now = pay.C.now()
    recent = [t for t in _hits.get(tg_id, []) if now - t < window]
    _hits[tg_id] = recent + [now]
    return len(recent) >= limit

def handle(h, action):
    try:
        n = max(0, min(int(h.headers.get('Content-Length', '0')), 8192))
        d = json.loads(h.rfile.read(n) or b'{}')
        token = str(d.get('session', ''))[:100]
        if action == 'link_start':
            ip = (h.headers.get('X-Forwarded-For', '') or h.client_address[0]).split(',')[-1].strip()[:45]
            return pay._json(h, 200, applink.start(ip))
        if action == 'link_poll': return pay._json(h, 200, applink.poll(str(d.get('link', ''))[:32], str(d.get('secret', ''))[:100]))
        if action == 'logout':
            applink.logout(token); return pay._json(h, 200, {'ok': True})
        init = str(d.get('init', ''))[:4096]
        u = user_of(init) if init else applink.user_of(token)
        if not u: return pay._json(h, 401, {'error': 'Закрой кошелёк и открой заново из бота' if init else 'Подключи приложение к боту заново'})
        if too_often(u['id']): return pay._json(h, 429, {'error': 'Слишком часто, подожди полминуты'})
        if init:
            banned = pay.C.touch_user(u)
            if banned and banned[0]: return pay._json(h, 403, {'error': 'Доступ ограничен'})
        elif action in applink.BLOCKED: return pay._json(h, 403, {'error': 'Это действие доступно только в кошельке внутри Telegram'})
        if action == 'profile': return pay._json(h, 200, applink.profile(u))
        if action == 'burn_ask': return pay._json(h, 200, applink.burn_ask(u, d.get('symbol', ''), d.get('amount', '')))
        if action == 'burn_poll': return pay._json(h, 200, applink.burn_poll(u, str(d.get('id', ''))[:32]))
        pay._json(h, 200, run(u, action, d))
    except pay.PayError as e: pay._json(h, 400, {'error': str(e)})
    except Exception as e:
        pay.C.log('pay web error', action, repr(e)); pay._json(h, 500, {'error': 'Не получилось, попробуй ещё раз'})

def _list(u):
    return {'projects': [{'id': pid, 'name': name, 'role': projects.role(projects.get(pid), u['id'])} for pid, name in projects.mine(u['id'])]}

def _view(u, p):
    pid = p['id']; role = projects.role(p, u['id'])
    out = {'id': pid, 'name': p['name'], 'role': role, 'enabled': balance.enabled()}
    if balance.enabled():
        saved = balance.jar(pid)
        rows = pay.D.run('SELECT amount, status, dest, created FROM withdrawals WHERE project=? AND net=? ORDER BY created DESC LIMIT 10',
                         (pid, balance.NET), fetch=True)
        out.update(testnet=balance.TEST, available=balance.fmt(max(balance.total(pid) - saved, 0)), jar=balance.fmt(saved),
                   pending=bool(balance.pending(pid)), mode=balance._mode(pid),
                   address=balance.show_address(balance.pool_address()), comment=balance.deposit_comment(pid),
                   min=balance.fmt(balance.MIN_WITHDRAW), percent=balance.FEE_PERCENT, gas=balance.fmt(balance.GAS),
                   withdrawals=[{'amount': balance.fmt(a), 'status': s, 'dest': balance.show_address(d), 'at': c} for a, s, d, c in rows])
    invoices = pay.D.run(f'SELECT {pay.COLS} FROM invoices WHERE project=? ORDER BY created DESC LIMIT 10', (pid,), fetch=True)
    out['invoices'] = [{'amount': pay.human(i['units'], i['decimals']), 'currency': i['symbol'], 'status': i['status'],
                        'url': pay.page_url(i['id']), 'description': i['description'] or ''} for i in map(pay._row, invoices)]
    if role == 'owner':
        team = pay.D.run('SELECT tg_id, role FROM members WHERE project=?', (pid,), fetch=True)
        out['team'] = [{'user': t, 'name': pay.seller_name(t) or str(t), 'role': r} for t, r in team]
    return out

def run(u, action, d):
    if action == 'projects': return _list(u)
    if action == 'create':
        m = pay.ensure_merchant(u['id'])
        if not m: raise pay.PayError('Сначала привяжи кошелёк в боте')
        return _view(u, projects.create(u['id'], d.get('name'), m['wallet']))
    p = projects.get(str(d.get('id', '')))
    role = projects.role(p, u['id'])
    if action not in NEED: raise pay.PayError('Неизвестное действие')
    if role not in NEED[action]: raise pay.PayError('Нет доступа')
    pid = p['id']
    if action == 'rename':
        name = projects.clean_name(d.get('name'))
        if not name: raise pay.PayError('Пришли название')
        pay.D.run('UPDATE projects SET name=? WHERE id=?', (name, pid))
    elif action == 'invoice':
        inv = pay.create_invoice(projects.as_merchant(p), {'amount': d.get('amount'), 'currency': d.get('currency'),
                                 'description': d.get('description'), 'expires_in': 86400})
        return {'url': pay.page_url(inv['id'])}
    elif action == 'key': return {'key': projects.new_key(p)}
    elif action == 'add':
        found = projects.find_user(d.get('username'))
        if not found: raise pay.PayError('Не нашёл. Пусть человек сначала запустит бота')
        if d.get('role') not in ('admin', 'viewer'): raise pay.PayError('Выбери роль')
        if found[0] == p['owner']: raise pay.PayError('Это ты сам')
        if not projects.role(p, found[0]) and pay.D.one('SELECT count(*) FROM members WHERE project=?', (pid,))[0] >= projects.MAX_MEMBERS:
            raise pay.PayError('В команде нет мест')
        pay.D.run('DELETE FROM members WHERE project=? AND tg_id=?', (pid, found[0]))
        pay.D.run('INSERT INTO members (project, tg_id, role) VALUES (?,?,?)', (pid, found[0], d['role']))
        pay.C.send(found[0], f'👥 Тебя добавили в проект «{pay.H(p["name"])}», роль: {projects.ROLES[d["role"]]}.')
    elif action == 'remove':
        pay.D.run('DELETE FROM members WHERE project=? AND tg_id=?', (pid, int(d.get('user') or 0)))
    elif action == 'leave':
        pay.D.run('DELETE FROM members WHERE project=? AND tg_id=?', (pid, u['id'])); return _list(u)
    elif action in ('mode', 'jar', 'quote', 'withdraw'):
        if not balance.enabled(): raise pay.PayError('Балансы пока выключены')
        if action == 'mode':
            pay.D.run('UPDATE projects SET mode=? WHERE id=?', ('balance' if d.get('mode') == 'balance' else 'wallet', pid))
        elif action == 'jar':
            into = bool(d.get('into'))
            if not into and role != 'owner': raise pay.PayError('Достать из копилки может только владелец')
            balance.move_jar(pid, balance.parse_amount(d.get('amount')), into)
        else:
            dest = pay.C.parse_address(str(d.get('dest', '')))
            if not dest: raise pay.PayError('Проверь адрес')
            text = str(d.get('amount', '')).strip().lower()
            amount = None if text in ('все', 'всё', 'all') else balance.parse_amount(text)
            if action == 'quote':
                amount, receive, fee = balance.quote(pid, amount)
                return {'amount': balance.fmt(amount), 'receive': balance.fmt(receive), 'fee': balance.fmt(fee),
                        'gas': balance.fmt(balance.GAS), 'dest': balance.show_address(dest)}
            if amount is None: raise pay.PayError('Подтверди сумму заново')
            balance.request_withdraw(pid, u['id'], dest, amount)
            v = _view(u, projects.get(pid)); v['notice'] = 'Подтверди вывод кнопкой в чате с ботом'
            return v
    return _view(u, projects.get(pid))
