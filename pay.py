"""Starlify Pay: счета и API для приёма платежей. Деньги идут напрямую на кошелёк продавца, бот их не хранит."""
import base64, hashlib, hmac, io, ipaddress, json, os, re, secrets, socket, threading, time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse, parse_qs, quote

import requests

C = None                      # модуль бота: db, tg, send, tonapi и т.д.
D = None                      # база Starlify Pay: PAY_DATABASE_URL или общая база бота
H = None
PAY_URL = os.environ.get('PAY_URL', 'https://starlify.xyz').rstrip('/')   # /pay/* на сайте проксируется на бота (Rewrite в Render)
FEE_PERMILLE = 1              # комиссия сервиса 0,1% (входит в сумму счёта)
FEE_WALLET = os.environ.get('PAY_FEE_WALLET', 'UQCqz9N-5BpN-QUTCuBxgBZDY9ScgcaB-PvTDRPvjqxTHubf').strip()
MIN_TON_FEE = 1_000_000       # меньше 0,001 GRAM отдельным переводом не шлём
USDT = '0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe'
MAX_ACTIVE = 500
BOT_NAME = 'StarlifyWalletBot'
_created = {}                 # tg_id -> [время] — ограничение частоты
_meta = {'TON': ('GRAM', 9)}
_lock = threading.Lock()

class PayError(Exception): pass

import projects  # noqa: E402  (использует этот модуль)
import balance   # noqa: E402
import web       # noqa: E402

def init(core):
    global C, H, D
    C, H = core, core.H
    url = os.environ.get('PAY_DATABASE_URL', '').strip()
    D = C.open_db(url) if url else C.db
    D.run("""CREATE TABLE IF NOT EXISTS merchants (tg_id BIGINT PRIMARY KEY, key_hash TEXT, wallet TEXT, webhook TEXT,
                secret TEXT, created BIGINT)""")
    D.run("""CREATE TABLE IF NOT EXISTS invoices (id TEXT PRIMARY KEY, tg_id BIGINT, wallet TEXT, asset TEXT, symbol TEXT,
                decimals INTEGER, units TEXT, description TEXT, payload TEXT, success_url TEXT, status TEXT, created BIGINT,
                expires BIGINT, paid_at BIGINT, payer TEXT, tx TEXT, hook_state INTEGER DEFAULT 0, hook_tries INTEGER DEFAULT 0,
                hook_next BIGINT DEFAULT 0)""")
    for table, col in (('merchants', 'test_hash TEXT'), ('invoices', 'testnet INTEGER DEFAULT 0')):
        try: D.run(f'ALTER TABLE {table} ADD COLUMN {col}')
        except Exception: pass      # колонка уже есть
    try: D.run("ALTER TABLE invoices ADD COLUMN project TEXT DEFAULT ''")
    except Exception: pass
    try: D.run('ALTER TABLE invoices ADD COLUMN nofee INTEGER DEFAULT 0')
    except Exception: pass
    try: D.run('ALTER TABLE invoices ADD COLUMN free INTEGER DEFAULT 0')
    except Exception: pass
    projects.init()
    if D is not C.db: move_data()

def move_data():
    """Разовый перенос продавцов и счетов из общей базы в новую, пока новая пуста."""
    for table, cols in (('merchants', 'tg_id, key_hash, wallet, webhook, secret, created, test_hash'),
                        ('invoices', 'id, tg_id, wallet, asset, symbol, decimals, units, description, payload, success_url, status, '
                                     'created, expires, paid_at, payer, tx, hook_state, hook_tries, hook_next, testnet, project')):
        if D.one(f'SELECT count(*) FROM {table}')[0]: continue
        try: rows = C.db.run(f'SELECT {cols} FROM {table}', fetch=True)
        except Exception: continue          # в старой базе таблицы ещё нет
        marks = ','.join('?' * len(cols.split(',')))
        for r in rows: D.run(f'INSERT INTO {table} ({cols}) VALUES ({marks})', tuple(r))
        C.log('pay: перенесено в новую базу', table, len(rows))

# ---------------------------------------------------------------- суммы и валюты
def asset_info(currency):
    c = str(currency or 'GRAM').strip()
    if c.upper() in ('GRAM', 'TON'): return 'TON', 'GRAM', 9
    raw = USDT if c.upper() in ('USDT', 'USD₮') else C.parse_address(c)
    if not raw: raise PayError('UNKNOWN_CURRENCY: GRAM, USDT или адрес токена')
    if raw not in _meta:
        try: j = C.tonapi(f'/v2/jettons/{raw}')
        except Exception: raise PayError('UNKNOWN_CURRENCY: такой токен не найден')
        if j.get('verification') == 'blacklist': raise PayError('CURRENCY_BLOCKED: токен в списке мошеннических')
        m = j.get('metadata') or {}
        sym = re.sub(r'[^\w₮$.-]', '', str(m.get('symbol') or 'TOKEN'))[:12] or 'TOKEN'
        if raw != USDT and sym.upper() in ('GRAM', 'TON', 'USDT', 'USD₮') and j.get('verification') != 'whitelist': sym += '?'
        _meta[raw] = ('USDT' if raw == USDT else sym, int(m.get('decimals', 9)))
    return (raw,) + _meta[raw]

def to_units(amount, dec):
    try: d = Decimal(str(amount).replace(',', '.').strip())
    except InvalidOperation: raise PayError('BAD_AMOUNT')
    if not d.is_finite() or d <= 0 or d >= Decimal('1e15'): raise PayError('BAD_AMOUNT')
    u = d.scaleb(dec)
    if u != u.to_integral_value(): raise PayError(f'BAD_AMOUNT: не больше {dec} знаков после точки')
    return int(u)

def human(units, dec):
    s = format(Decimal(int(units)).scaleb(-dec), 'f')
    return s.rstrip('0').rstrip('.') if '.' in s else s

def fee_units(units, asset):
    f = units * FEE_PERMILLE // 1000
    if not C.parse_address(FEE_WALLET) or (asset == 'TON' and f < MIN_TON_FEE): return 0
    return f

def fee_of(inv):
    """На баланс проекта поступления без комиссии: она берётся при выводе."""
    return 0 if inv['nofee'] or inv.get('free') else fee_units(int(inv['units']), inv['asset'])

def fee_free(tg_id, wallet=''):
    """Свои проекты сервис не облагает: комиссия ушла бы на тот же кошелёк отдельным переводом и съела бы газ."""
    try: own = tg_id in C.admin_ids()
    except Exception: own = False
    fee = C.parse_address(FEE_WALLET)
    return own or bool(fee and wallet and C.parse_address(wallet) == fee)

# ---------------------------------------------------------------- счета
COLS = 'id, tg_id, wallet, asset, symbol, decimals, units, description, payload, success_url, status, created, expires, paid_at, payer, tx, testnet, project, nofee, free'
def _row(r): return dict(zip(COLS.replace(' ', '').split(','), r)) if r else None
def get_invoice(iid): return _row(D.one(f'SELECT {COLS} FROM invoices WHERE id=?', (str(iid),)))
def page_url(iid): return f'{PAY_URL}/pay/i/{iid}'
def comment(iid): return 'SP-' + iid

def public(inv):
    u = int(inv['units']); d = inv['decimals']
    return {'testnet': bool(inv['testnet']), 'invoice_id': inv['id'], 'status': inv['status'], 'amount': human(u, d), 'currency': inv['symbol'],
            'token_address': None if inv['asset'] == 'TON' else C.friendly(inv['asset']),
            'fee': human(fee_of(inv), d), 'description': inv['description'] or '', 'payload': inv['payload'] or '',
            'created_at': inv['created'], 'expires_at': inv['expires'], 'paid_at': inv['paid_at'],
            'payer': C.friendly(inv['payer']) if inv['payer'] else None, 'tx_id': inv['tx'],
            'pay_url': page_url(inv['id']), 'bot_url': f'https://t.me/{BOT_NAME}?start=inv_{inv["id"]}'}

def merchant(tg_id):
    r = D.one('SELECT tg_id, key_hash, wallet, webhook, secret, test_hash FROM merchants WHERE tg_id=?', (tg_id,))
    return dict(zip(('tg_id', 'key_hash', 'wallet', 'webhook', 'secret', 'test_hash'), r)) if r else None

def ensure_merchant(tg_id):
    m = merchant(tg_id)
    if m: return m
    a = C.user_addrs(tg_id)
    if not a: return None
    D.run('INSERT INTO merchants (tg_id, key_hash, wallet, webhook, secret, created) VALUES (?,?,?,?,?,?)',
             (tg_id, '', a[0][1], '', secrets.token_hex(24), C.now()))
    return merchant(tg_id)

def new_key(tg_id, test=False):
    key = f'{"SPT" if test else "SP"}_{tg_id}:{secrets.token_urlsafe(30)}'
    D.run(f'UPDATE merchants SET {"test_hash" if test else "key_hash"}=? WHERE tg_id=?', (hashlib.sha256(key.encode()).hexdigest(), tg_id))
    return key

def auth(key):
    mc = projects.auth(key) if str(key or '').startswith('SPP') else account_auth(key)
    if not mc: return None
    u = C.db.one('SELECT banned FROM users WHERE tg_id=?', (mc['tg_id'],))
    if (u and u[0]) or C.is_banned_raw(mc['wallet']): return None
    return mc

def account_auth(key):
    m = re.fullmatch(r'(SPT?)_(\d{1,18}):[\w-]{20,80}', str(key or ''))
    if not m: return None
    mc = merchant(int(m.group(2)))
    test = m.group(1) == 'SPT'                      # тестовый ключ видит только тестовые счета
    saved = mc and mc['test_hash' if test else 'key_hash']
    if not saved or not hmac.compare_digest(saved, hashlib.sha256(key.encode()).hexdigest()): return None
    mc['test'] = test
    return mc

def create_invoice(mc, p):
    asset, sym, dec = asset_info(p.get('currency') or p.get('asset'))
    test = 1 if mc.get('test') else 0
    if test and asset != 'TON': raise PayError('TEST_ONLY_GRAM: в тестовой сети принимается только GRAM')
    units = to_units(p.get('amount'), dec)
    try: ttl = int(p.get('expires_in') or 3600)
    except (ValueError, TypeError): raise PayError('BAD_EXPIRES_IN')
    ttl = max(60, min(ttl, 30 * 86400))
    url = str(p.get('success_url') or '')[:500]
    if url and not re.match(r'https://[^\s"<>]+$', url): raise PayError('BAD_SUCCESS_URL: нужен адрес https://')
    t = C.now()
    with _lock:
        recent = [x for x in _created.get(mc['tg_id'], []) if t - x < 60]
        if len(recent) >= 60: raise PayError('TOO_MANY_REQUESTS: не больше 60 счетов в минуту')
        _created[mc['tg_id']] = recent + [t]
    if D.one("SELECT count(*) FROM invoices WHERE tg_id=? AND status='active'", (mc['tg_id'],))[0] >= MAX_ACTIVE:
        raise PayError('TOO_MANY_ACTIVE_INVOICES')
    iid = secrets.token_hex(8)
    wallet, nofee = mc['wallet'], 0
    pid = mc.get('project')
    if pid and asset == 'TON' and balance.enabled() and bool(test) == balance.TEST and balance._mode(pid) == 'balance':
        wallet, nofee = balance.pool_address(), 1
    D.run('INSERT INTO invoices (id, tg_id, wallet, asset, symbol, decimals, units, description, payload, success_url, status, created, expires, testnet, project, nofee, free) '
             "VALUES (?,?,?,?,?,?,?,?,?,?,'active',?,?,?,?,?,?)",
             (iid, mc['tg_id'], wallet, asset, sym, dec, str(units), str(p.get('description') or '')[:300],
              str(p.get('payload') or '')[:1000], url, t, t + ttl, test, mc.get('project', ''), nofee, int(fee_free(mc['tg_id'], mc['wallet']))))
    return get_invoice(iid)

# ---------------------------------------------------------------- проверка оплаты в блокчейне
def match(inv, events):
    """Найти перевод по комментарию. Принимаем сумму за вычетом комиссии: она уходит отдельным переводом."""
    need = int(inv['units']) - fee_of(inv)
    for ev in events:
        if ev.get('in_progress') or int(ev.get('timestamp') or 0) < inv['created'] - 60 or int(ev.get('timestamp') or 0) > inv['expires']: continue
        for a in ev.get('actions', []):
            if a.get('status') != 'ok': continue
            if inv['asset'] == 'TON': t = a.get('TonTransfer')
            else:
                t = a.get('JettonTransfer')
                # сверяем адрес токена, а не название: подделать название может кто угодно
                if t and str((t.get('jetton') or {}).get('address', '')).lower() != inv['asset']: t = None
            if not t or str((t.get('recipient') or {}).get('address', '')).lower() != inv['wallet']: continue
            if str(t.get('comment') or '').strip() != comment(inv['id']) or int(t.get('amount') or 0) < need: continue
            if inv['nofee'] and balance.bounced(ev, inv['wallet'], (t.get('sender') or {}).get('address')): continue
            return (t.get('sender') or {}).get('address'), ev.get('event_id'), int(t.get('amount') or 0)
    return None

def check_payments():
    wallets = D.run("SELECT DISTINCT wallet, testnet FROM invoices WHERE status='active'", fetch=True)
    paid = 0
    for w, test in wallets:
        path = f'/v2/accounts/{w}/events?limit=100'
        try: events = (C.tonapi(path, True) if test else C.tonapi(path)).get('events', [])
        except Exception as e: C.log('pay watch error', C.short(w), e); continue
        rows = D.run(f"SELECT {COLS} FROM invoices WHERE wallet=? AND testnet=? AND status='active'", (w, test or 0), fetch=True)
        for inv in map(_row, rows):
            hit = match(inv, events)
            if hit:
                if inv['nofee'] and inv['project']:     # деньги пришли на общий кошелёк: записываем проекту
                    if not balance.enabled() or bool(inv['testnet']) != balance.TEST: continue
                    balance.credit(f'inv:{inv["id"]}', inv['project'], hit[2])
                D.run("UPDATE invoices SET status='paid', paid_at=?, payer=?, tx=?, hook_state=1, hook_next=0 WHERE id=? AND status='active'",
                         (C.now(), (hit[0] or '').lower(), hit[1], inv['id']))
                paid += 1
                C.send(inv['tg_id'], f'✅ <b>{"Тестовый счёт" if inv["testnet"] else "Счёт"} оплачен</b>\n{human(inv["units"], inv["decimals"])} {H(inv["symbol"])}'
                       + (f'\n«{H(inv["description"])}»' if inv['description'] else '') + f'\nID: <code>{inv["id"]}</code>')
            elif C.now() > inv['expires'] + 600:      # запас на задержку индексации
                D.run("UPDATE invoices SET status='expired' WHERE id=? AND status='active'", (inv['id'],))
    return paid

# ---------------------------------------------------------------- вебхуки
def safe_hook(url):
    """Только https на публичный адрес: сервер не должен стучаться во внутреннюю сеть."""
    try:
        u = urlparse(url)
        if u.scheme != 'https' or not u.hostname or u.username or len(url) > 500: return False
        ips = {i[4][0] for i in socket.getaddrinfo(u.hostname, u.port or 443, proto=socket.IPPROTO_TCP)}
        return bool(ips) and all(ipaddress.ip_address(i).is_global for i in ips)
    except Exception: return False

def sign(secret, body): return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

def send_hooks():
    rows = D.run(f'SELECT {COLS}, hook_tries FROM invoices WHERE hook_state=1 AND hook_next<=? LIMIT 20', (C.now(),), fetch=True)
    for r in rows:
        inv, tries = _row(r[:-1]), r[-1] or 0
        mc = projects.get(inv['project']) if inv['project'] else merchant(inv['tg_id'])
        if not mc or not mc['webhook']:
            D.run('UPDATE invoices SET hook_state=0 WHERE id=?', (inv['id'],)); continue
        body = json.dumps({'update_type': 'invoice_paid', 'sent_at': C.now(), 'invoice': public(inv)}, ensure_ascii=False).encode()
        ok = False
        if safe_hook(mc['webhook']):
            try:
                res = requests.post(mc['webhook'], data=body, timeout=8, allow_redirects=False,
                                    headers={'Content-Type': 'application/json', 'X-Starlify-Signature': sign(mc['secret'], body)})
                ok = 200 <= res.status_code < 300
            except Exception: pass
        if ok: D.run('UPDATE invoices SET hook_state=2 WHERE id=?', (inv['id'],))
        else:
            wait = [30, 120, 600, 3600, 21600, 86400]
            if tries >= len(wait): D.run('UPDATE invoices SET hook_state=3 WHERE id=?', (inv['id'],))
            else: D.run('UPDATE invoices SET hook_tries=?, hook_next=? WHERE id=?', (tries + 1, C.now() + wait[tries], inv['id']))

def watcher():
    while True:
        try: check_payments()
        except Exception as e: C.log('pay error', repr(e))
        try: send_hooks()
        except Exception as e: C.log('hook error', repr(e))
        try: balance.scan()
        except Exception as e: C.log('deposit error', repr(e))
        try: balance.check()
        except Exception as e: C.log('withdraw error', repr(e))
        time.sleep(6)

# ---------------------------------------------------------------- HTTP
def _out(h, code, body, ctype):
    h.send_response(code); h.send_header('Content-Type', ctype); h.send_header('Content-Length', str(len(body)))
    h.send_header('Cache-Control', 'no-store'); h.send_header('X-Content-Type-Options', 'nosniff')
    if ctype == 'application/json': h.send_header('Access-Control-Allow-Origin', '*')
    h.end_headers(); h.wfile.write(body)

def _json(h, code, obj): _out(h, code, json.dumps(obj, ensure_ascii=False).encode(), 'application/json')

def api(h, method, params):
    mc = auth(h.headers.get('Starlify-Pay-API-Token'))
    if not mc: return _json(h, 401, {'ok': False, 'error': 'UNAUTHORIZED'})
    try:
        if method == 'getMe': res = {'merchant_id': mc['tg_id'], 'wallet': C.friendly(mc['wallet']), 'fee_percent': FEE_PERMILLE / 10, 'project_id': mc.get('project') or None}
        elif method == 'createInvoice': res = public(create_invoice(mc, params))
        elif method == 'getInvoice':
            inv = get_invoice(params.get('invoice_id'))
            if (not inv or inv['tg_id'] != mc['tg_id'] or bool(inv['testnet']) != mc['test']
                    or (inv['project'] or '') != mc.get('project', '')): raise PayError('INVOICE_NOT_FOUND')
            res = public(inv)
        elif method == 'getInvoices':
            st = params.get('status'); n = max(1, min(int(params.get('count') or 100), 500))
            sql, args = f'SELECT {COLS} FROM invoices WHERE tg_id=? AND COALESCE(testnet,0)=? AND COALESCE(project,\'\')=?', [mc['tg_id'], int(mc['test']), mc.get('project', '')]
            if st in ('active', 'paid', 'expired'): sql += ' AND status=?'; args.append(st)
            res = {'items': [public(_row(r)) for r in D.run(sql + ' ORDER BY created DESC LIMIT ?', args + [n], fetch=True)]}
        else: return _json(h, 404, {'ok': False, 'error': 'METHOD_NOT_FOUND'})
    except PayError as e: return _json(h, 400, {'ok': False, 'error': str(e)})
    except Exception as e:
        C.log('pay api error', repr(e)); return _json(h, 500, {'ok': False, 'error': 'INTERNAL'})
    _json(h, 200, {'ok': True, 'result': res})

def handle(h, post):
    """True, если запрос относится к /pay"""
    u = urlparse(h.path)
    if not u.path.startswith('/pay/'): return False
    parts = u.path[5:].split('/')
    if post and parts[0] == 'web' and len(parts) == 2:
        web.handle(h, parts[1]); return True
    if parts[0] == 'api' and len(parts) == 2:
        params = {k: v[0] for k, v in parse_qs(u.query).items()}
        if post:
            try:
                n = max(0, min(int(h.headers.get('Content-Length', '0')), 16384)); raw = h.rfile.read(n)
                body = json.loads(raw) if raw.lstrip()[:1] == b'{' else {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                params.update(body)
            except Exception: _json(h, 400, {'ok': False, 'error': 'BAD_BODY'}); return True
        api(h, parts[1], params); return True
    if post: _json(h, 404, {'ok': False}); return True
    if parts == ['manifest.json']:
        _json(h, 200, {'url': PAY_URL, 'name': 'Starlify Pay', 'iconUrl': 'https://starlify.xyz/icon-192.png'}); return True
    if parts == ['docs']: _out(h, 200, docs_page().encode(), 'text/html; charset=utf-8'); return True
    inv = get_invoice(parts[1]) if len(parts) == 2 else None
    if not inv and len(parts) == 2 and parts[0] in ('info', 'status'):
        import checks
        c = checks.info(parts[1])
        if c: _json(h, 200, c if parts[0] == 'info' else {'status': c['status']}); return True
    if inv and parts[0] == 'i': _out(h, 200, invoice_page(inv).encode(), 'text/html; charset=utf-8')
    elif inv and parts[0] == 'info': _json(h, 200, info(inv))
    elif inv and parts[0] == 'status': _json(h, 200, {'status': inv['status']})
    elif inv and parts[0] == 'jwallet' and inv['asset'] != 'TON':
        owner = C.parse_address((parse_qs(u.query).get('owner') or [''])[0])
        try:
            j = C.tonapi(f'/v2/accounts/{owner}/jettons/{inv["asset"]}')
            if int(j.get('balance') or 0) < int(inv['units']): raise ValueError
            _json(h, 200, {'wallet': j['wallet_address']['address']})
        except Exception: _json(h, 400, {'error': 'На кошельке не хватает ' + inv['symbol']})
    else: _out(h, 404, b'Not found', 'text/plain')
    return True

# ---------------------------------------------------------------- страницы

def seller_name(tg_id):
    r = C.db.one('SELECT username, first_name FROM users WHERE tg_id=?', (tg_id,))
    return ('@' + r[0]) if r and r[0] else (r[1] if r else '') or ''

def seller_of(inv):
    p = projects.get(inv['project']) if inv['project'] else None
    return p['name'] + ' · ' + seller_name(inv['tg_id']) if p else seller_name(inv['tg_id'])

def info(inv):
    u = int(inv['units']); fee = fee_of(inv)
    status = 'expired' if inv['status'] == 'active' and C.now() > inv['expires'] else inv['status']
    return {'testnet': bool(inv['testnet']), 'status': status, 'expires': inv['expires'], 'currency': inv['symbol'], 'asset': inv['asset'], 'decimals': inv['decimals'],
            'main': str(u - fee), 'fee': str(fee), 'fee_to': FEE_WALLET, 'to': C.friendly(inv['wallet']), 'comment': comment(inv['id']),
            'description': inv['description'] or '', 'seller': seller_of(inv)}

def wallet_link(iid): return f'{C.WALLET_URL}?invoice={iid}'

def invoice_page(inv):
    import segno
    p = public(inv); u = int(inv['units']); fee = fee_of(inv); to = C.friendly(inv['wallet'])
    amount = f'{p["amount"]} {p["currency"]}'
    seller = seller_of(inv)
    test = bool(inv['testnet'])
    done = inv['status'] == 'paid'
    open_ = inv['status'] == 'active' and C.now() <= inv['expires']
    fact = lambda k, v, i='': f'<div><dt>{k}</dt><dd{i}>{v}</dd></div>'
    head = (f'<header><img src="https://starlify.xyz/emblem-96.png" alt="" width="28" height="28">Starlify Pay</header>'
            + ('<p class="warn">Тестовая сеть. Плати только монетами из @testgiver_ton_bot.</p>' if test else '')
            + f'<h1>{H(p["amount"])} <small>{H(p["currency"])}</small></h1>'
            + (f'<p class="what">{H(inv["description"])}</p>' if inv['description'] else ''))
    facts = fact('Получатель', H(seller)) if seller else ''
    if fee: facts += fact('Комиссия 0,1%, уже в сумме', f'{H(p["fee"])} {H(p["currency"])}')
    if not open_:
        body = head + '<dl>' + facts + fact('Статус', 'Оплачен' if done else 'Срок истёк') + '</dl>' + (
            f'<div class="act"><a class="btn" href="{H(inv["success_url"])}">Вернуться в магазин</a></div>' if done and inv['success_url'] else '')
        return _html('Счёт', body, INV_CSS)
    q = f'amount={u}&text={comment(inv["id"])}' + ('' if inv['asset'] == 'TON' else f'&jetton={C.friendly(inv["asset"])}')
    link = f'ton://transfer/{to}?{q}'
    buf = io.BytesIO(); segno.make(link, error='m').save(buf, kind='png', scale=6, border=2)
    qr = base64.b64encode(buf.getvalue()).decode()
    row = lambda k, v: f'<div class="copy"><div><span>{k}</span><code>{H(v)}</code></div><button data-c="{H(v)}">Копировать</button></div>'
    body = head + '<dl>' + facts + fact('Действует', '', ' id="left"') + '</dl>' + \
        '<details><summary>Перевести вручную</summary>' + \
        row('Сумма', p['amount']) + row('Адрес', to) + row('Комментарий, обязательно', comment(inv['id'])) + \
        (row('Токен', p['token_address']) if p['token_address'] else '') + \
        f'<img class="qr" src="data:image/png;base64,{qr}" alt="QR для оплаты">' + \
        ('' if test else f'<a class="link" href="{H(link)}">Открыть в приложении кошелька</a>') + '</details>' + \
        f'<div class="act"><p id="msg" role="status"></p><a class="btn" href="{H(wallet_link(inv["id"]))}">Оплатить в Starlify</a>' + \
        '<button class="btn ghost" id="pay">Другой кошелёк</button><button class="link" id="off" hidden>Отключить кошелёк</button></div>'
    data = {'id': inv['id'], 'asset': inv['asset'], 'to': to, 'main': str(u - fee), 'fee': str(fee),
            'feeTo': FEE_WALLET, 'comment': comment(inv['id']), 'expires': inv['expires'], 'manifest': PAY_URL + '/pay/manifest.json',
            'wallet': C.WALLET_URL, 'network': '-3' if test else '-239', 'label': f'Оплатить {amount}'}
    js = json.dumps(data).replace('<', '\\u003c')
    return _html('Оплата ' + amount, body + SCRIPTS + f'<script>const D={js};{PAY_JS}</script>', INV_CSS)

# документация в том же виде, что и страница оплаты: тёмный фон, тонкие разделители, без карточек
DOCS_CSS = """*{box-sizing:border-box;margin:0}body{background:#141415;color:#ededed;font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
main{max-width:720px;margin:0 auto;padding:20px 20px 56px}header{display:flex;align-items:center;gap:10px;font-weight:600}
h1{font-size:36px;line-height:1.15;font-weight:600;letter-spacing:-.02em;margin:40px 0 12px}h2{font-size:20px;font-weight:600;margin:0 0 12px}
.card{padding:28px 0;border-top:1px solid #29292c}.card:first-of-type{border-top:0;padding-top:0}p{color:#c7c7cc;margin:0 0 12px}p b{color:#ededed;font-weight:600}
a{color:#ededed;text-decoration:underline;text-decoration-color:#5a5a60;text-underline-offset:3px}
code{font:13px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;color:#ededed;background:#232325;border-radius:6px;padding:2px 6px;overflow-wrap:anywhere}
pre{overflow:auto;background:#1c1c1e;border:1px solid #29292c;border-radius:12px;padding:14px 16px;margin:0 0 20px;font:13px/1.55 ui-monospace,SFMono-Regular,Consolas,monospace;color:#d8d8dc}
h2+pre{margin-top:4px}pre+h2{margin-top:8px}"""

INV_CSS = """*{box-sizing:border-box;margin:0}body{background:#141415;color:#ededed;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;font-variant-numeric:tabular-nums}
main{max-width:420px;min-height:100vh;min-height:100dvh;margin:0 auto;padding:20px 20px 24px;display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:10px;font-weight:600}h1{font-size:48px;line-height:1.1;font-weight:600;letter-spacing:-.03em;margin-top:48px;overflow-wrap:anywhere}
h1 small{font-size:22px;font-weight:500;letter-spacing:0;color:#85858b}.what{color:#a1a1a6;margin-top:8px;overflow-wrap:anywhere}.warn{margin-top:16px;color:#f5c451}
dl{margin-top:32px}dl div{display:flex;justify-content:space-between;gap:16px;padding:14px 0;border-top:1px solid #29292c}dt{color:#85858b}dd{text-align:right;overflow-wrap:anywhere}
details{border-top:1px solid #29292c;border-bottom:1px solid #29292c}summary{cursor:pointer;padding:14px 0;list-style:none;display:flex;justify-content:space-between}
summary::-webkit-details-marker{display:none}summary::after{content:"+";color:#85858b}details[open] summary::after{content:"\\2212"}
.copy{display:flex;justify-content:space-between;align-items:center;gap:16px;padding:10px 0}.copy span{display:block;font-size:13px;color:#85858b}code{font-size:13px;overflow-wrap:anywhere}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer}.copy button{color:#a1a1a6;font-size:13px;padding:8px 0}
.qr{display:block;width:180px;margin:12px auto;border-radius:8px}.link{display:block;width:100%;text-align:center;color:#a1a1a6;padding:12px 0;text-decoration:none;font-size:14px}[hidden]{display:none}
.act{margin-top:auto;padding-top:24px}#msg{text-align:center;color:#a1a1a6;font-size:14px;margin-bottom:12px}#msg:empty{display:none}
.btn{display:block;width:100%;min-height:52px;line-height:50px;text-align:center;text-decoration:none;font-weight:600;border-radius:14px;border:1px solid #ededed;background:#ededed;color:#141415}
.btn+.btn{margin-top:8px}.btn.ghost{background:none;color:#ededed;border-color:#3a3a3e;overflow:hidden}.btn:disabled{opacity:.5}"""

PAY_JS = r"""
const $=s=>document.querySelector(s), msg=t=>$('#msg').textContent=t;
document.querySelectorAll('button[data-c]').forEach(b=>b.onclick=()=>navigator.clipboard.writeText(b.dataset.c).then(()=>b.textContent='Готово'));
const tick=()=>{const s=D.expires-Math.floor(Date.now()/1000);$('#left').textContent=s>0?'ещё '+(s>3600?Math.floor(s/3600)+' ч ':'')+Math.floor(s%3600/60)+' мин':'срок истёк'};tick();setInterval(tick,15000);
setInterval(()=>fetch('/pay/status/'+D.id).then(r=>r.json()).then(r=>{if(r.status!=='active')location.reload()}).catch(()=>{}),5000);
const ui=new TON_CONNECT_UI.TonConnectUI({manifestUrl:D.manifest});
ui.uiOptions={walletsListConfiguration:{includeWallets:[{appName:'starlify',name:'Starlify',imageUrl:D.wallet+'icon-192.png',aboutUrl:'https://starlify.xyz',universalLink:D.wallet,bridgeUrl:'https://bridge.tonapi.io/bridge',platforms:['ios','android','windows','linux','macos','chrome']}]}};
const label=w=>{$('#pay').disabled=false;$('#pay').textContent=w?D.label:'Другой кошелёк';$('#off').hidden=!w};
ui.onStatusChange(label);$('#off').onclick=()=>ui.disconnect();
const b64=async c=>TonWeb.utils.bytesToBase64(await c.toBoc({idx:false}));
const text=()=>{const c=new TonWeb.boc.Cell();c.bits.writeUint(0,32);c.bits.writeString(D.comment);return c};
async function messages(){
  const parts=[[D.to,D.main,true]];if(D.fee!=='0')parts.push([D.feeTo,D.fee,false]);
  if(D.asset==='TON')return Promise.all(parts.map(async([to,v,main])=>({address:to,amount:v,...(main?{payload:await b64(text())}:{})})));
  const r=await fetch('/pay/jwallet/'+D.id+'?owner='+ui.account.address),j=await r.json();if(!r.ok)throw new Error(j.error);
  const jw=new TonWeb.utils.Address(j.wallet).toString(true,true,true);
  return Promise.all(parts.map(async([to,v,main])=>{const c=new TonWeb.boc.Cell();
    c.bits.writeUint(0x0f8a7ea5,32);c.bits.writeUint(0,64);c.bits.writeCoins(new TonWeb.utils.BN(v));
    c.bits.writeAddress(new TonWeb.utils.Address(to));c.bits.writeAddress(new TonWeb.utils.Address(ui.account.address));
    c.bits.writeBit(0);c.bits.writeCoins(new TonWeb.utils.BN(1));
    if(main){c.bits.writeBit(1);c.refs.push(text())}else c.bits.writeBit(0);
    return{address:jw,amount:'50000000',payload:await b64(c)}}));
}
$('#pay').onclick=async()=>{if(!ui.connected)return ui.openModal();$('#pay').disabled=true;msg('');
  try{await ui.sendTransaction({validUntil:Math.min(D.expires,Math.floor(Date.now()/1000)+600),network:D.network,messages:await messages()});msg('Отправлено. Жду подтверждения сети…');$('#pay').textContent='Проверяю оплату…'}
  catch(e){$('#pay').disabled=false;msg(/reject|cancel|abort/i.test(e.message)?'Оплата отменена':e.message||'Не получилось')}};
"""

SCRIPTS = ('<script src="https://cdn.jsdelivr.net/npm/tonweb@0.0.66/dist/tonweb.js" integrity="sha384-KZ9iM9JqTC8JCLaVPv/PkC5yCO2FJ4qykQ6jhXY565xW86rtPEZgqcLfEWMtqQmT" crossorigin="anonymous"></script><script src="https://cdn.jsdelivr.net/npm/@tonconnect/ui@2.0.9/dist/tonconnect-ui.min.js" integrity="sha384-ej0rYqvkb978ljOWDi1iAt5spb5B7sRdf1g8Hii30vS72XLjxoCPCmx5seE7s05g" crossorigin="anonymous"></script>')

def _html(title, body, css):
    return (f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>{H(title)}</title><style>{css}</style></head><body><main>{body}</main></body></html>')

def docs_page():
    base = PAY_URL + '/pay/api'
    py = f'''import requests
API = "{base}"
HEAD = {{"Starlify-Pay-API-Token": "ТВОЙ_КЛЮЧ"}}

r = requests.post(API + "/createInvoice", headers=HEAD,
    json={{"amount": "5", "currency": "GRAM", "description": "Подписка", "payload": "user-42"}}).json()
inv = r["result"]
print(inv["pay_url"])   # отправь покупателю

r = requests.get(API + "/getInvoice", headers=HEAD, params={{"invoice_id": inv["invoice_id"]}}).json()
print(r["result"]["status"])   # active / paid / expired'''
    js = f'''const r = await fetch("{base}/createInvoice", {{
  method: "POST",
  headers: {{ "Starlify-Pay-API-Token": process.env.STARLIFY_KEY, "Content-Type": "application/json" }},
  body: JSON.stringify({{ amount: "2.5", currency: "USDT", success_url: "https://example.com/thanks" }})
}});
const {{ result }} = await r.json();   // result.pay_url'''
    hook = '''import hmac, hashlib
def check(body: bytes, header: str, secret: str) -> bool:
    return hmac.compare_digest(hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(), header)
# body — сырое тело запроса, header — X-Starlify-Signature'''
    pre = lambda t: f'<pre>{H(t)}</pre>'
    body = ('<header><img src="https://starlify.xyz/emblem-96.png" alt="" width="28" height="28">Starlify Pay · API</header>'
            '<div class="card"><h1>Приём платежей</h1><p>Приём GRAM, USDT и других токенов сети TON в твоём боте или на сайте. Деньги приходят прямо на твой кошелёк. '
            'Комиссия 0,1% входит в сумму счёта и уходит отдельным переводом при оплате кнопкой.</p>'
            f'<p>Ключ: команда /pay в боте <a href="https://t.me/{BOT_NAME}">@{BOT_NAME}</a>. Держи его только на своём сервере.</p></div>'
            f'<div class="card"><h2>Методы</h2><p>Адрес: <code>{H(base)}/МЕТОД</code>, заголовок <code>Starlify-Pay-API-Token</code>.</p>'
            '<p><b>createInvoice</b>: amount (строка), currency (GRAM, USDT или адрес токена), description, payload, expires_in (секунды, по умолчанию 3600), success_url</p>'
            '<p><b>Проекты</b>: в /pay → «Проекты» у каждого свой ключ <code>SPP_…</code>, вебхук и счета.</p><p><b>Тестовая сеть</b>: ключ <code>SPT_…</code> из /pay → «Тестовый ключ». Только GRAM, монеты бесплатно в @testgiver_ton_bot, в ответах <code>testnet: true</code>. Не выдавай настоящий товар за тестовые счета.</p>'
            '<p><b>getInvoice</b>: invoice_id<br><b>getInvoices</b>: status, count<br><b>getMe</b></p></div>'
            f'<div class="card"><h2>Python</h2>{pre(py)}<h2>JavaScript</h2>{pre(js)}</div>'
            '<div class="card"><h2>Вебхук</h2><p>Укажи https-адрес в /pay. После оплаты придёт POST с <code>update_type: "invoice_paid"</code> и объектом <code>invoice</code>. '
            'Ответь кодом 200, иначе повторим до 6 раз за сутки. Один счёт может прийти дважды: выдавай товар один раз по invoice_id.</p>'
            f'{pre(hook)}</div>')
    return _html('Starlify Pay: документация', body, DOCS_CSS)

# ---------------------------------------------------------------- бот
def scr_pay(u):
    m = ensure_merchant(u['id'])
    if not m:
        return '<b>Starlify Pay</b>\n\nСначала привяжи кошелёк: на него будут приходить оплаты.', [[C.B('➕ Привязать адрес', 'm:add')], [C.B('📁 Проекты', 'p:j:list')], [C.B('‹ В меню', 'm:home')]]
    cnt = dict(D.run('SELECT status, count(*) FROM invoices WHERE tg_id=? GROUP BY status', (u['id'],), fetch=True))
    text = ('<b>Starlify Pay</b>\n\nПринимай GRAM, USDT и токены в своём боте или на сайте. Деньги приходят прямо на твой кошелёк, комиссия 0,1%.\n\n'
            f'Кошелёк: <code>{C.friendly(m["wallet"])}</code>\nAPI-ключ: {"создан" if m["key_hash"] else "ещё не создан"}\n'
            f'Вебхук: {H(m["webhook"]) if m["webhook"] else "не задан"}\nСчетов оплачено: {cnt.get("paid", 0)}, ждут оплаты: {cnt.get("active", 0)}')
    kb = [[C.B('📁 Проекты', 'p:j:list')], [C.B('🧾 Выставить счёт', 'p:inv')], [C.B('🔑 Новый ключ' if m['key_hash'] else '🔑 Создать ключ', 'p:key'), C.B('🔗 Вебхук', 'p:hook')]]
    kb.append([C.B('🧪 Тестовый ключ', 'p:tkey'), C.B('🧪 Тестовый счёт', 'p:tinv')])
    if len(C.user_addrs(u['id'])) > 1: kb.append([C.B('👛 Сменить кошелёк', 'p:wal')])
    kb.append([{'text': '📖 Документация', 'url': PAY_URL + '/pay/docs'}, C.B('‹ В меню', 'm:home')])
    return text, kb

BACK = lambda: [[C.B('‹ Starlify Pay', 'p:home')]]

def show_invoice(chat, iid):
    inv = get_invoice(iid)
    if not inv: return C.send(chat, 'Счёт не найден', [[C.B('‹ В меню', 'm:home')]])
    # после срока перевод уже не засчитается, поэтому кнопки оплаты не показываем
    if inv['status'] == 'active' and C.now() > inv['expires']: inv['status'] = 'expired'
    p = public(inv)
    st = {'active': 'ждёт оплаты', 'paid': 'оплачен ✅', 'expired': 'просрочен'}[inv['status']]
    kb = [[{'text': '💼 Оплатить из Starlify', 'web_app': {'url': wallet_link(iid)}, 'style': 'success'}],
          [{'text': '🔗 Другим кошельком', 'web_app': {'url': p['pay_url']}}]] if inv['status'] == 'active' else []
    return C.send(chat, f'🧾 <b>Счёт на {p["amount"]} {H(p["currency"])}</b>' + (f'\n«{H(p["description"])}»' if p['description'] else '') + f'\nСтатус: {st}', kb or None)

def callback(cq, u, chat, mid, data):
    C.tg('answerCallbackQuery', callback_query_id=cq['id'])
    C.pending.pop(chat, None)
    if data.startswith('p:j:'): return projects.callback(u, chat, mid, data[4:])
    m = ensure_merchant(u['id'])
    if not m or data == 'p:home': return C.show(chat, mid, *scr_pay(u))
    if data == 'p:inv':
        C.pending[chat] = {'t': 'pay_inv'}
        return C.show(chat, mid, 'Пришли сумму, валюту и описание. Примеры:\n<code>5 GRAM за кофе</code>\n<code>2.5 USDT подписка</code>', BACK())
    if data == 'p:key':
        if m['key_hash']:
            return C.show(chat, mid, 'Старый ключ перестанет работать. Создать новый?', [[C.B('Да, создать', 'p:keyyes')]] + BACK())
        data = 'p:keyyes'
    if data == 'p:keyyes':
        key = new_key(u['id'])
        return C.show(chat, mid, f'🔑 <b>API-ключ</b>\n<code>{key}</code>\n\nСохрани его сейчас: повторно не покажу. Никому не передавай и не вставляй в код сайта, только на сервер.\nПосле копирования удали это сообщение.', BACK())
    if data == 'p:tinv':
        C.pending[chat] = {'t': 'pay_test'}
        return C.show(chat, mid, '🧪 Тестовый счёт. Пришли сумму в тестовых GRAM и описание, например:\n<code>0.05 GRAM проверка</code>', BACK())
    if data == 'p:tkey' and m['test_hash']:
        return C.show(chat, mid, 'Старый тестовый ключ перестанет работать. Создать новый?', [[C.B('Да, создать', 'p:tkeyyes')]] + BACK())
    if data in ('p:tkey', 'p:tkeyyes'):
        key = new_key(u['id'], True)
        return C.show(chat, mid, f'🧪 <b>Тестовый ключ</b>\n<code>{key}</code>\n\nРаботает только с тестовыми монетами (@testgiver_ton_bot). Сохрани сейчас: повторно не покажу.', BACK())
    if data == 'p:hook':
        C.pending[chat] = {'t': 'pay_hook'}
        return C.show(chat, mid, f'Пришли https-адрес для уведомлений об оплате или «-», чтобы убрать.\n\nСекрет для проверки подписи:\n<code>{m["secret"]}</code>', BACK())
    if data == 'p:wal':
        kb = [[C.B(('✅ ' if r == m['wallet'] else '') + C.short(C.friendly(r)), f'p:w:{i}')] for i, r in C.user_addrs(u['id'])]
        return C.show(chat, mid, 'На какой кошелёк принимать оплаты? Уже выставленные счета не изменятся.', kb + BACK())
    if data.startswith('p:w:'):
        r = next((r for i, r in C.user_addrs(u['id']) if str(i) == data[4:]), None)
        if r: D.run('UPDATE merchants SET wallet=? WHERE tg_id=?', (r, u['id']))
    return C.show(chat, mid, *scr_pay(u))

def on_input(u, chat, kind, text, state=None):
    if kind.startswith('pay_j'): return projects.on_input(u, chat, kind, text, (state or {}).get('j'))
    m = ensure_merchant(u['id'])
    if not m: return C.send(chat, *scr_pay(u))
    if kind == 'pay_hook':
        url = '' if text == '-' else text
        if url and not safe_hook(url): return C.send(chat, 'Нужен открытый адрес, который начинается с https://', BACK())
        D.run('UPDATE merchants SET webhook=? WHERE tg_id=?', (url, u['id']))
        return C.send(chat, 'Вебхук сохранён ✅' if url else 'Вебхук убран', BACK())
    return make_invoice(chat, dict(m, test=kind == 'pay_test'), text, BACK())

def balance_credit(chat, args):
    """Админ зачисляет перевод без правильного комментария: /spcredit <event_id> <номер проекта>."""
    if len(args) != 2 or not re.fullmatch(r'[0-9a-f]{64}', args[0]) or not projects.get(args[1]) or not balance.enabled():
        return C.send(chat, 'Формат: <code>/spcredit ID_события номер_проекта</code>')
    try: event = C.tonapi(f'/v2/events/{args[0]}', True) if balance.TEST else C.tonapi(f'/v2/events/{args[0]}')
    except Exception: return C.send(chat, 'Событие не найдено')
    if event.get('in_progress'): return C.send(chat, 'Перевод ещё не завершён')
    done = balance.credit_deposit(event, args[1])
    return C.send(chat, f'Зачислено: {balance.fmt(sum(a for _, a in done))} GRAM' if done else 'Нечего зачислять: уже учтено или перевод не на кошелёк сервиса')

def make_invoice(chat, mc, text, back):
    parts = text.split(maxsplit=2) or ['']
    try:
        inv = create_invoice(mc, {'amount': parts[0], 'currency': parts[1] if len(parts) > 1 else 'GRAM',
                                 'description': parts[2] if len(parts) > 2 else '', 'expires_in': 86400})
    except PayError as e: return C.send(chat, f'Не получилось: {H(str(e))}\nПример: <code>5 GRAM за кофе</code>', back)
    p = public(inv)
    return C.send(chat, f'🧾 <b>Счёт на {p["amount"]} {H(p["currency"])}</b>\nДействует 24 часа. Перешли ссылку покупателю:\n{p["bot_url"]}',
                  [[{'text': 'Открыть страницу оплаты', 'url': p['pay_url']}]] + back)
