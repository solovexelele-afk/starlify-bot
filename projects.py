"""Starlify Pay: проекты и команда. У проекта свои ключи, вебхук, кошелёк и счета.
Роли: owner (всё), admin (счета и статистика; позже вывод), viewer (только смотрит)."""
import hashlib, re, secrets

import pay
import balance  # noqa: E402

ROLES = {'owner': 'владелец', 'admin': 'админ', 'viewer': 'наблюдатель'}
MAX_PROJECTS = 20
MAX_MEMBERS = 20
FIELDS = 'id, owner, name, wallet, key_hash, test_hash, webhook, secret'

def init():
    pay.D.run("""CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, owner BIGINT, name TEXT, wallet TEXT,
                 key_hash TEXT, test_hash TEXT, webhook TEXT, secret TEXT, created BIGINT)""")
    pay.D.run('CREATE TABLE IF NOT EXISTS members (project TEXT, tg_id BIGINT, role TEXT, UNIQUE (project, tg_id))')
    balance.init()
    import checks
    checks.init()

# ---------------------------------------------------------------- данные
def get(pid):
    r = pay.D.one(f'SELECT {FIELDS} FROM projects WHERE id=?', (str(pid),))
    return dict(zip(FIELDS.replace(' ', '').split(','), r)) if r else None

def role(p, tg_id):
    if not p: return None
    if p['owner'] == tg_id: return 'owner'
    r = pay.D.one('SELECT role FROM members WHERE project=? AND tg_id=?', (p['id'], tg_id))
    return r[0] if r else None

def mine(tg_id):
    return pay.D.run('SELECT id, name FROM projects WHERE owner=? OR id IN (SELECT project FROM members WHERE tg_id=?) '
                     'ORDER BY created', (tg_id, tg_id), fetch=True)

def clean_name(text):
    return re.sub(r'\s+', ' ', str(text or '')).strip()[:40]

def create(tg_id, name, wallet):
    name = clean_name(name)
    if not name: raise pay.PayError('Пришли название проекта')
    if pay.D.one('SELECT count(*) FROM projects WHERE owner=?', (tg_id,))[0] >= MAX_PROJECTS:
        raise pay.PayError(f'Не больше {MAX_PROJECTS} проектов')
    pid = secrets.token_hex(4)
    pay.D.run('INSERT INTO projects (id, owner, name, wallet, key_hash, test_hash, webhook, secret, created) VALUES (?,?,?,?,?,?,?,?,?)',
              (pid, tg_id, name, wallet, '', '', '', secrets.token_hex(24), pay.C.now()))
    return get(pid)

def new_key(p, test=False):
    key = f'{"SPPT" if test else "SPP"}_{p["id"]}:{secrets.token_urlsafe(30)}'
    pay.D.run(f'UPDATE projects SET {"test_hash" if test else "key_hash"}=? WHERE id=?',
              (hashlib.sha256(key.encode()).hexdigest(), p['id']))
    return key

def auth(key):
    """Ключ проекта -> тот же вид, что у основного аккаунта (для pay.api)."""
    m = re.fullmatch(r'(SPPT?)_([0-9a-f]{8}):[\w-]{20,80}', str(key or ''))
    if not m: return None
    p = get(m.group(2)); test = m.group(1) == 'SPPT'
    saved = p and p['test_hash' if test else 'key_hash']
    if not saved or not secrets.compare_digest(saved, hashlib.sha256(key.encode()).hexdigest()): return None
    return as_merchant(p, test)

def as_merchant(p, test=False):
    return {'tg_id': p['owner'], 'wallet': p['wallet'], 'webhook': p['webhook'], 'secret': p['secret'],
            'project': p['id'], 'test': test}

def find_user(text):
    """Только по @username и только тех, кто сам запускал бота. По адресу кошелька добавлять нельзя:
    в боте любой может «привязать» чужой адрес для слежения, это не доказывает владение."""
    name = str(text or '').strip().split('/')[-1].lstrip('@').lower()
    if not re.fullmatch(r'\w{4,32}', name): return None
    rows = pay.C.db.run('SELECT tg_id, first_name, username FROM users WHERE lower(username)=? ORDER BY last_seen DESC', (name,), fetch=True)
    return rows[0] if rows else None

# ---------------------------------------------------------------- экраны бота
def _b(text, data): return pay.C.B(text, data)
def _back(pid=None): return [[_b('‹ К проекту', f'p:j:o:{pid}')]] if pid else [[_b('‹ Проекты', 'p:j:list')]]

def scr_list(u):
    rows = mine(u['id'])
    text = ('<b>Проекты</b>\n\nУ каждого проекта свои ключи, вебхук, счета и команда.'
            + ('' if rows else '\n\nПока ни одного.'))
    kb = [[_b(f'📁 {name}', f'p:j:o:{pid}')] for pid, name in rows]
    return text, kb + [[_b('➕ Новый проект', 'p:j:new')], [_b('‹ Starlify Pay', 'p:home')]]

def scr_project(u, p):
    r = role(p, u['id'])
    cnt = dict(pay.D.run("SELECT status, count(*) FROM invoices WHERE project=? AND COALESCE(testnet,0)=0 GROUP BY status", (p['id'],), fetch=True))
    text = (f'<b>{pay.H(p["name"])}</b>\nТвоя роль: {ROLES[r]}\n\n'
            f'Кошелёк для оплат: <code>{pay.C.friendly(p["wallet"])}</code>\n'
            f'Счетов оплачено: {cnt.get("paid", 0)}, ждут оплаты: {cnt.get("active", 0)}')
    kb = []
    if r in ('owner', 'admin'): kb.append([_b('🧾 Выставить счёт', f'p:j:inv:{p["id"]}'), _b('🧪 Тестовый', f'p:j:tinv:{p["id"]}')])
    kb.append([_b('📜 Последние счета', f'p:j:hist:{p["id"]}')] + ([_b('💰 Баланс', f'p:j:bal:{p["id"]}')] if balance.enabled() else []))
    if r == 'owner':
        kb += [[_b('🔑 API-ключ', f'p:j:key:{p["id"]}'), _b('🧪 Тестовый ключ', f'p:j:tkey:{p["id"]}')],
               [_b('🔗 Вебхук', f'p:j:hook:{p["id"]}'), _b('👛 Кошелёк', f'p:j:wal:{p["id"]}')],
               [_b('👥 Команда', f'p:j:team:{p["id"]}'), _b('✏️ Переименовать', f'p:j:ren:{p["id"]}')]]
    else:
        kb.append([_b('🚪 Выйти из проекта', f'p:j:leave:{p["id"]}')])
    return text, kb + _back()

def scr_team(p):
    rows = pay.D.run('SELECT tg_id, role FROM members WHERE project=?', (p['id'],), fetch=True)
    lines = [f'• {pay.H(pay.seller_name(t) or str(t))}: {ROLES[r]}' for t, r in rows]
    text = (f'<b>Команда «{pay.H(p["name"])}»</b>\n\n' + ('\n'.join(lines) or 'Пока только ты.')
            + '\n\nАдмин выставляет счета и может выводить деньги с баланса, наблюдатель только смотрит. Ключи и вебхук видишь только ты.')
    kb = [[_b(f'✖️ Убрать {pay.seller_name(t) or t}', f'p:j:del:{p["id"]}:{t}')] for t, _ in rows]
    return text, kb + [[_b('➕ Добавить человека', f'p:j:add:{p["id"]}')]] + _back(p['id'])

def history(p):
    rows = pay.D.run(f'SELECT {pay.COLS} FROM invoices WHERE project=? ORDER BY created DESC LIMIT 10', (p['id'],), fetch=True)
    mark = {'paid': '✅', 'active': '⏳', 'expired': '✖️'}
    lines = [f'{mark.get(i["status"], "")} {pay.human(i["units"], i["decimals"])} {pay.H(i["symbol"])}'
             + (' · тест' if i['testnet'] else '') + (f' · {pay.H(i["description"][:40])}' if i['description'] else '')
             for i in map(pay._row, rows)]
    return f'<b>Счета «{pay.H(p["name"])}»</b>\n\n' + ('\n'.join(lines) or 'Пока пусто.')

# права на действия: всё, чего нет в списке, доступно любому участнику
NEED = {'inv': ('owner', 'admin'), 'tinv': ('owner', 'admin'), 'key': ('owner',), 'keyyes': ('owner',), 'tkey': ('owner',),
        'tkeyyes': ('owner',), 'hook': ('owner',), 'wal': ('owner',), 'setwal': ('owner',), 'team': ('owner',),
        'add': ('owner',), 'role': ('owner',), 'del': ('owner',), 'ren': ('owner',),
        'wd': ('owner', 'admin'), 'wdok': ('owner', 'admin'), 'jarin': ('owner', 'admin'), 'jarout': ('owner',), 'mode': ('owner',)}

def callback(u, chat, mid, data):
    """data: действие[:проект[:аргументы]]"""
    parts = data.split(':'); act = parts[0]; show = pay.C.show
    if act == 'list': return show(chat, mid, *scr_list(u))
    if act == 'new':
        if not pay.ensure_merchant(u['id']): return show(chat, mid, *pay.scr_pay(u))
        pay.C.pending[chat] = {'t': 'pay_jnew'}
        return show(chat, mid, 'Пришли название проекта.', _back())
    p = get(parts[1]) if len(parts) > 1 else None
    r = role(p, u['id'])
    if not r or r not in NEED.get(act, tuple(ROLES)): return show(chat, mid, *scr_list(u))
    pid = p['id']
    if act in balance.ACTS: return balance.callback(u, chat, mid, act, p, parts)
    ask = lambda kind, text: (pay.C.pending.__setitem__(chat, {'t': kind, 'j': pid}), show(chat, mid, text, _back(pid)))[1]
    if act == 'inv': return ask('pay_jinv', 'Сумма, валюта и описание, например:\n<code>5 GRAM за кофе</code>')
    if act == 'tinv': return ask('pay_jtinv', '🧪 Сумма в тестовых GRAM и описание:\n<code>0.05 GRAM проверка</code>')
    if act == 'ren': return ask('pay_jren', 'Пришли новое название.')
    if act == 'hook': return ask('pay_jhook', f'Пришли https-адрес вебхука или «-», чтобы убрать.\n\nСекрет подписи:\n<code>{p["secret"]}</code>')
    if act == 'add': return ask('pay_jadd', 'Пришли @username человека. Он должен хотя бы раз запустить этого бота.')
    if act == 'hist': return show(chat, mid, history(p), _back(pid))
    if act in ('key', 'tkey'):
        if p['test_hash' if act == 'tkey' else 'key_hash']:
            return show(chat, mid, 'Старый ключ перестанет работать. Создать новый?', [[_b('Да, создать', f'p:j:{act}yes:{pid}')]] + _back(pid))
        act += 'yes'
    if act in ('keyyes', 'tkeyyes'):
        key = new_key(p, act == 'tkeyyes')
        return show(chat, mid, f'🔑 <b>Ключ проекта</b>\n<code>{key}</code>\n\nСохрани сейчас: повторно не покажу. Держи только на сервере.', _back(pid))
    if act == 'wal':
        kb = [[_b(('✅ ' if raw == p['wallet'] else '') + pay.C.short(pay.C.friendly(raw)), f'p:j:setwal:{pid}:{i}')] for i, raw in pay.C.user_addrs(u['id'])]
        return show(chat, mid, 'На какой кошелёк принимать оплаты проекта?', kb + _back(pid))
    if act == 'setwal':
        raw = next((raw for i, raw in pay.C.user_addrs(u['id']) if str(i) == parts[-1]), None)
        if raw: pay.D.run('UPDATE projects SET wallet=? WHERE id=?', (raw, pid))
        return show(chat, mid, *scr_project(u, get(pid)))
    if act == 'role' and len(parts) == 4 and parts[3] in ('admin', 'viewer') and parts[2].isdigit():
        target = int(parts[2])
        full = pay.D.one('SELECT count(*) FROM members WHERE project=?', (pid,))[0] >= MAX_MEMBERS
        if target != p['owner'] and (role(p, target) or not full):
            pay.D.run('DELETE FROM members WHERE project=? AND tg_id=?', (pid, target))
            pay.D.run('INSERT INTO members (project, tg_id, role) VALUES (?,?,?)', (pid, target, parts[3]))
            pay.C.send(target, f'👥 Тебя добавили в проект «{pay.H(p["name"])}», роль: {ROLES[parts[3]]}.', [[_b('📁 Открыть', f'p:j:o:{pid}')]])
        return show(chat, mid, *scr_team(p))
    if act == 'del' and len(parts) == 3:
        pay.D.run('DELETE FROM members WHERE project=? AND tg_id=?', (pid, int(parts[2])))
        return show(chat, mid, *scr_team(p))
    if act == 'team': return show(chat, mid, *scr_team(p))
    if act == 'leave':
        pay.D.run('DELETE FROM members WHERE project=? AND tg_id=?', (pid, u['id']))
        return show(chat, mid, *scr_list(u))
    return show(chat, mid, *scr_project(u, p))

def on_input(u, chat, kind, text, pid=None):
    send = pay.C.send
    if kind == 'pay_jnew':
        m = pay.ensure_merchant(u['id'])
        if not m: return send(chat, *pay.scr_pay(u))
        try: p = create(u['id'], text, m['wallet'])
        except pay.PayError as e: return send(chat, pay.H(str(e)), _back())
        return send(chat, *scr_project(u, p))
    p = get(pid); r = role(p, u['id'])
    need = ('owner', 'admin') if kind in ('pay_jinv', 'pay_jtinv', 'pay_jwd', 'pay_jjin') else ('owner',)
    if r not in need: return send(chat, *scr_list(u))       # роль могли забрать, пока человек печатал
    if kind in ('pay_jwd', 'pay_jjin', 'pay_jjout'): return balance.on_input(u, chat, kind, text, p)
    if kind == 'pay_jren':
        name = clean_name(text)
        if name: pay.D.run('UPDATE projects SET name=? WHERE id=?', (name, pid))
        return send(chat, *scr_project(u, get(pid)))
    if kind == 'pay_jhook':
        url = '' if text == '-' else text
        if url and not pay.safe_hook(url): return send(chat, 'Нужен открытый адрес, который начинается с https://', _back(pid))
        pay.D.run('UPDATE projects SET webhook=? WHERE id=?', (url, pid))
        return send(chat, 'Вебхук сохранён ✅' if url else 'Вебхук убран', _back(pid))
    if kind == 'pay_jadd':
        found = find_user(text)
        if not found: return send(chat, 'Не нашёл. Пусть человек запустит бота, потом пришли его @username ещё раз.', _back(pid))
        tg_id, first, name = found
        if tg_id == p['owner']: return send(chat, 'Это ты сам.', _back(pid))
        return send(chat, f'{pay.H(first or "")} @{pay.H(name)}\nКакую роль дать?',
                    [[_b('Админ', f'p:j:role:{pid}:{tg_id}:admin'), _b('Наблюдатель', f'p:j:role:{pid}:{tg_id}:viewer')]] + _back(pid))
    return pay.make_invoice(chat, as_merchant(p, kind == 'pay_jtinv'), text, _back(pid))
