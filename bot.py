"""Starlify bot: Mini App кошелька, уведомления о поступлениях и админка.

Переменные окружения:
  TELEGRAM_BOT_TOKEN  — токен из @BotFather (задаётся в Render вручную)
  DATABASE_URL        — Postgres (на Render); без неё используется локальный SQLite
  PAY_DATABASE_URL    — отдельный Postgres для Starlify Pay (необязательно)
  ADMIN_USERNAMES     — логины админов через запятую, без @ (закрепляются за ID при первом запуске)
  ADMIN_IDS           — числовые Telegram ID админов (необязательно, надёжнее имён)
  PAY_DAILY_LIMIT     — сколько GRAM проект может вывести за сутки (по умолчанию 50)
  WALLET_URL          — адрес кошелька Starlify (Mini App)
  TONAPI_KEY          — необязательно: ключ TonAPI, снимает лимит 1 запрос/сек
  RENDER_EXTERNAL_URL — подставляет Render; нужен для вебхука Telegram
Команда админки: /admin
"""
import base64, hashlib, html, io, json, os, re, sqlite3, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

import requests

TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
DB_URL = os.environ.get('DATABASE_URL', '').strip()
ADMINS = {u.strip().lstrip('@').lower() for u in os.environ.get('ADMIN_USERNAMES', '').split(',') if u.strip()}
ADMIN_IDS = {int(x) for x in os.environ.get('ADMIN_IDS', '').replace(' ', '').split(',') if x.isdigit()}   # если задан, имена не учитываются
WALLET_URL = os.environ.get('WALLET_URL', 'https://vexelele-wallet.onrender.com/')
TONAPI_KEY = os.environ.get('TONAPI_KEY', '').strip()
PUBLIC_URL = os.environ.get('RENDER_EXTERNAL_URL', '').rstrip('/')
PORT = int(os.environ.get('PORT', '10000'))
DRY_RUN = os.environ.get('DRY_RUN') == '1'
WEBHOOK_SECRET = hashlib.sha256(('starlify:' + TOKEN).encode()).hexdigest()[:32] if TOKEN else ''
SITE = 'https://starlify.xyz'
# Mini App остаётся на старом адресе (WALLET_URL): кошельки в Telegram привязаны к нему и после смены адреса пропали бы
ALLOWED_ORIGINS = {'https://vexelele-wallet.onrender.com', SITE, 'https://www.starlify.xyz',
                   'https://appassets.androidplatform.net', 'http://127.0.0.1:47615', 'http://localhost:5173', 'http://127.0.0.1:5173'}
MAX_ADDRS = 5
PAGE = 8
H = html.escape

def log(*a): print(time.strftime('%H:%M:%S'), *a, flush=True)
def now(): return int(time.time())

# ================================================================ база данных
class DB:
    def __init__(self):
        self.pg = DB_URL.startswith('postgres')
        self.lock = threading.Lock()
        if self.pg:
            import psycopg2
            self.conn = psycopg2.connect(DB_URL); self.conn.autocommit = True
        else:
            self.conn = sqlite3.connect(os.environ.get('SQLITE_PATH', 'starlify.db'), check_same_thread=False)
        auto = 'BIGSERIAL' if self.pg else 'INTEGER'
        self.run("""CREATE TABLE IF NOT EXISTS users (tg_id BIGINT PRIMARY KEY, username TEXT, first_name TEXT,
                    joined BIGINT, last_seen BIGINT, banned INTEGER DEFAULT 0, ban_reason TEXT)""")
        self.run(f"""CREATE TABLE IF NOT EXISTS addrs (id {auto} PRIMARY KEY, tg_id BIGINT, raw TEXT, last_lt BIGINT DEFAULT 0,
                    UNIQUE (tg_id, raw))""")
        self.run("""CREATE TABLE IF NOT EXISTS admin_ids (username TEXT PRIMARY KEY, tg_id BIGINT)""")
        self.run("""CREATE TABLE IF NOT EXISTS banned_addrs (raw TEXT PRIMARY KEY, reason TEXT, at BIGINT)""")
        self.run("""CREATE TABLE IF NOT EXISTS daily (day TEXT PRIMARY KEY, notifications INTEGER DEFAULT 0)""")
        self.run(f"""CREATE TABLE IF NOT EXISTS alerts (id {auto} PRIMARY KEY, tg_id BIGINT, price REAL, above INTEGER)""")
        # адреса, которые человек сам удалил: из Mini App их заново не привязываем
        self.run("""CREATE TABLE IF NOT EXISTS unlinked (tg_id BIGINT, raw TEXT, UNIQUE (tg_id, raw))""")
        # кошельки, которые открывали Starlify Wallet (отмечаются при каждом открытии)
        self.run("""CREATE TABLE IF NOT EXISTS wallets (raw TEXT PRIMARY KEY, net TEXT, ver TEXT, src TEXT, tg_id BIGINT,
                    first_seen BIGINT, last_seen BIGINT, opens INTEGER DEFAULT 0)""")
        # журнал входов: каждое открытие кошелька (устройство, IP, баланс, время)
        self.run(f"""CREATE TABLE IF NOT EXISTS logins (id {auto} PRIMARY KEY, raw TEXT, net TEXT, src TEXT,
                    device TEXT, ip TEXT, tg_id BIGINT, bal REAL, at BIGINT)""")
        try: self.run('CREATE INDEX IF NOT EXISTS idx_logins_raw ON logins (raw, id)')
        except Exception: pass
        for col, ddl in (('notify', 'INTEGER DEFAULT 1'), ('scam_alerts', 'INTEGER DEFAULT 0'), ('min_ton', 'REAL DEFAULT 0'), ('out_alerts', 'INTEGER DEFAULT 1'), ('entered', 'INTEGER DEFAULT 0'), ('lang', 'TEXT')):
            try: self.run(f'ALTER TABLE users ADD COLUMN {col} {ddl}')
            except Exception: pass
        for col, ddl in (('device', 'TEXT'), ('ip', 'TEXT'), ('bal', 'REAL')):
            try: self.run(f'ALTER TABLE wallets ADD COLUMN {col} {ddl}')
            except Exception: pass

    def run(self, sql, args=(), fetch=False):
        if self.pg: sql = sql.replace('?', '%s')
        with self.lock:
            if self.pg and self.conn.closed:       # Neon закрывает простаивающие соединения
                import psycopg2
                self.conn = psycopg2.connect(getattr(self, 'url', DB_URL)); self.conn.autocommit = True
            cur = self.conn.cursor()
            try:
                cur.execute(sql, args)
                rows = cur.fetchall() if fetch else None
                if not self.pg: self.conn.commit()
                return rows
            finally: cur.close()

    def one(self, sql, args=()):
        r = self.run(sql, args, fetch=True); return r[0] if r else None

def open_db(url):
    """Отдельная база без таблиц бота (для Starlify Pay)."""
    d = DB.__new__(DB)
    d.pg = url.startswith('postgres'); d.lock = threading.Lock(); d.url = url
    if d.pg:
        import psycopg2
        d.conn = psycopg2.connect(url); d.conn.autocommit = True
    else:
        d.conn = sqlite3.connect(url, check_same_thread=False)
    return d

db = None

def tg_user_from_init(init):
    """Проверить подпись initData из Telegram Mini App и вернуть пользователя (или None)"""
    if not init or not TOKEN: return None
    try:
        import hmac
        pairs = dict(x.split('=', 1) for x in init.split('&') if '=' in x)
        from urllib.parse import unquote
        pairs = {k: unquote(v) for k, v in pairs.items()}
        got = pairs.pop('hash', '')
        check = '\n'.join(f'{k}={pairs[k]}' for k in sorted(pairs))
        secret = hmac.new(b'WebAppData', TOKEN.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), got): return None
        if now() - int(pairs.get('auth_date', 0)) > 7 * 86400: return None
        return json.loads(pairs.get('user', 'null'))
    except Exception: return None

def wallet_seen(raw, net='mainnet', ver='', src='web', tg_user=None, device='', ip='', bal=None):
    t = now(); tg_id = None
    if tg_user and tg_user.get('id'):
        tg_id = int(tg_user['id']); touch_user(tg_user)
    # перезагрузка страницы не считается новым входом: обновляем запись, если то же устройство заходило < 5 минут назад
    last = db.one('SELECT id, at FROM logins WHERE raw=? AND device=? ORDER BY id DESC LIMIT 1', (raw, device))
    fresh = not (last and t - (last[1] or 0) < 300)
    if fresh:
        db.run('INSERT INTO logins (raw, net, src, device, ip, tg_id, bal, at) VALUES (?,?,?,?,?,?,?,?)', (raw, net, src, device, ip, tg_id, bal, t))
        db.run('DELETE FROM logins WHERE raw=? AND id NOT IN (SELECT id FROM logins WHERE raw=? ORDER BY id DESC LIMIT 40)', (raw, raw))
    elif last:
        db.run('UPDATE logins SET at=?, ip=?, bal=?, src=? WHERE id=?', (t, ip, bal, src, last[0]))
    if db.one('SELECT raw FROM wallets WHERE raw=?', (raw,)):
        db.run("UPDATE wallets SET last_seen=?, opens=opens+?, net=?, ver=COALESCE(NULLIF(?, ''), ver), src=?, "
               'tg_id=COALESCE(?, tg_id), device=?, ip=?, bal=? WHERE raw=?',
               (t, 1 if fresh else 0, net, ver, src, tg_id, device, ip, bal, raw))
    else:
        db.run('INSERT INTO wallets (raw, net, ver, src, tg_id, first_seen, last_seen, opens, device, ip, bal) VALUES (?,?,?,?,?,?,?,1,?,?,?)',
               (raw, net, ver, src, tg_id, t, t, device, ip, bal))

def bump_notifications(n=1):
    d = time.strftime('%Y-%m-%d')
    if db.one('SELECT day FROM daily WHERE day=?', (d,)): db.run('UPDATE daily SET notifications=notifications+? WHERE day=?', (n, d))
    else: db.run('INSERT INTO daily (day, notifications) VALUES (?,?)', (d, n))

# ================================================================ адреса TON
def _crc16(data: bytes) -> bytes:
    reg = 0
    for b in data:
        reg ^= b << 8
        for _ in range(8):
            reg = ((reg << 1) ^ 0x1021) if reg & 0x8000 else (reg << 1)
            reg &= 0xFFFF
    return reg.to_bytes(2, 'big')

def parse_address(s: str):
    s = (s or '').strip()
    if ':' in s:
        wc, _, h = s.partition(':')
        if wc in ('0', '-1') and len(h) == 64 and all(c in '0123456789abcdefABCDEF' for c in h): return f'{wc}:{h.lower()}'
        return None
    if len(s) != 48: return None
    try: b = base64.urlsafe_b64decode(s.replace('+', '-').replace('/', '_') + '==')
    except Exception: return None
    if len(b) != 36 or _crc16(b[:34]) != b[34:]: return None
    wc = b[1] - 256 if b[1] > 127 else b[1]
    return f'{wc}:{b[2:34].hex()}'

def friendly(raw: str) -> str:
    wc, _, h = raw.partition(':')
    body = bytes([0x51, int(wc) & 0xFF]) + bytes.fromhex(h)
    return base64.urlsafe_b64encode(body + _crc16(body)).decode()

def short(a: str) -> str: return a[:6] + '…' + a[-6:] if len(a) > 14 else a

def fmt(v: float, maxd=None) -> str:
    a = abs(v)
    d = maxd if maxd is not None else (2 if a >= 100 else 4 if a >= 1 else 6 if a >= 0.0001 else 9)
    s = f'{v:,.{d}f}'
    if '.' in s: s = s.rstrip('0').rstrip('.')
    return s.replace(',', ' ').replace('.', ',')

# ================================================================ TonAPI
_last_call = 0.0
_tapi_lock = threading.Lock()
def tonapi(path, testnet=False):
    global _last_call
    headers = {'Authorization': f'Bearer {TONAPI_KEY}'} if TONAPI_KEY else {}
    for attempt in range(4):
        with _tapi_lock:
            wait = (0.15 if TONAPI_KEY else 1.1) - (time.time() - _last_call)
            if wait > 0: time.sleep(wait)
            _last_call = time.time()
        r = requests.get(('https://testnet.tonapi.io' if testnet else 'https://tonapi.io') + path, headers=headers, timeout=20)
        if r.status_code == 429: time.sleep(1.5 * (attempt + 1)); continue
        r.raise_for_status(); return r.json()
    raise RuntimeError('TonAPI перегружен')

_rate = {'usd': 0.0, 'uah': 0.0, 'ch': '', 'at': 0}
def _refresh_rate():
    if time.time() - _rate['at'] <= 300: return
    try:
        ton = tonapi('/v2/rates?tokens=ton&currencies=usd,uah')['rates']['TON']
        _rate['usd'] = float(ton['prices']['USD'])
        _rate['uah'] = float(ton['prices'].get('UAH') or 0)
        _rate['ch'] = str((ton.get('diff_24h') or {}).get('USD') or '').replace(' ', '')
        _rate['at'] = time.time()
    except Exception: pass
def ton_usd():
    _refresh_rate(); return _rate['usd']
def ton_rates():
    _refresh_rate(); return _rate

def usd(v): return f'≈ ${fmt(v, 2)}' if v >= 0.01 else ''

def balance_of(raw):
    acc = tonapi(f'/v2/accounts/{raw}')
    jets = tonapi(f'/v2/accounts/{raw}/jettons?currencies=usd').get('balances', [])
    ton = int(acc.get('balance', 0)) / 1e9
    rows, total = [], ton * ton_usd()
    for j in jets:
        if j.get('balance') in (None, '0') or (j.get('jetton') or {}).get('verification') == 'blacklist': continue
        d = int(j['jetton'].get('decimals', 9)); amt = int(j['balance']) / 10 ** d
        price = ((j.get('price') or {}).get('prices') or {}).get('USD') or 0
        total += amt * price
        rows.append((j['jetton'].get('symbol') or '?', amt, amt * price))
    return ton, rows, total

def incoming_from_event(ev, raw):
    out = []
    for a in ev.get('actions', []):
        if a.get('status') != 'ok': continue
        t = a.get('TonTransfer') or a.get('JettonTransfer')
        if not t or (t.get('recipient') or {}).get('address', '').lower() != raw: continue
        if a.get('TonTransfer'):
            amount, sym, price = int(t['amount']) / 1e9, 'TON', ton_usd()
        else:
            j = t.get('jetton') or {}
            amount, sym = int(t['amount']) / 10 ** int(j.get('decimals', 9)), j.get('symbol') or 'токенов'
            price = 1.0 if sym in ('USD₮', 'USDT', 'jUSDT') else 0.0
        sender = t.get('sender') or {}
        out.append({'amount': amount, 'sym': sym, 'usd': amount * price, 'ton': sym == 'TON',
                    'from': sender.get('name') or (friendly(sender['address']) if sender.get('address') else '—'),
                    'comment': t.get('comment') or '', 'scam': bool(ev.get('is_scam') or sender.get('is_scam'))})
    return out

def latest_lt(raw):
    evs = tonapi(f'/v2/accounts/{raw}/events?limit=1').get('events', [])
    return int(evs[0]['lt']) if evs else 0

# ================================================================ Telegram
def tg(method, **params):
    if DRY_RUN:
        log('[DRY]', method, json.dumps(params, ensure_ascii=False)[:600]); return {'ok': True, 'result': {'message_id': 1}}
    try:
        r = requests.post(f'https://api.telegram.org/bot{TOKEN}/{method}', json=params, timeout=20)
        data = r.json()
    except Exception as e:
        log('tg error', method, e); return {'ok': False}
    if not data.get('ok') and 'message is not modified' not in str(data.get('description')): log('tg error', method, data.get('description'))
    return data

def send(chat, text, kb=None):
    text, kb = localize(chat, text, kb)
    p = {'chat_id': chat, 'text': text, 'parse_mode': 'HTML', 'disable_web_page_preview': True}
    if kb: p['reply_markup'] = {'inline_keyboard': kb}
    return tg('sendMessage', **p)

def show(chat, msg_id, text, kb=None):
    """Обновить экран в том же сообщении (если можно), иначе прислать новое"""
    if msg_id:
        ru = (text, kb); text, kb = localize(chat, text, kb)
        p = {'chat_id': chat, 'message_id': msg_id, 'text': text, 'parse_mode': 'HTML', 'disable_web_page_preview': True}
        if kb: p['reply_markup'] = {'inline_keyboard': kb}
        r = tg('editMessageText', **p)
        if r.get('ok') or 'not modified' in str(r.get('description')): return r
        text, kb = ru
        tg('deleteMessage', chat_id=chat, message_id=msg_id)
    return send(chat, text, kb)

def B(text, data): return {'text': text, 'callback_data': data}
WALLET = {'text': '💼 Открыть кошелёк', 'web_app': {'url': WALLET_URL}, 'style': 'primary'}
def is_admin(u):
    """Админ — это числовой Telegram ID. Имя из ADMIN_USERNAMES только один раз закрепляет за собой ID:
    кто позже займёт освободившийся @username, админом не станет."""
    uid = u.get('id')
    if not uid: return False
    if ADMIN_IDS: return uid in ADMIN_IDS
    name = (u.get('username') or '').lower()
    bound = dict(db.run('SELECT username, tg_id FROM admin_ids', fetch=True))
    if name in ADMINS and name not in bound:
        try: db.run('INSERT INTO admin_ids (username, tg_id) VALUES (?,?)', (name, uid)); bound[name] = uid
        except Exception: return False
    return any(bound[n] == uid for n in ADMINS if n in bound)

def admin_ids():
    if ADMIN_IDS: return sorted(ADMIN_IDS)
    bind_admins()
    bound = dict(db.run('SELECT username, tg_id FROM admin_ids', fetch=True))
    return sorted({bound[n] for n in ADMINS if n in bound})

def bind_admins():
    """При запуске закрепляет админов за теми, кто пользовался ботом под этим именем раньше всех."""
    for name in ADMINS:
        r = db.one('SELECT tg_id FROM users WHERE lower(username)=? ORDER BY joined LIMIT 1', (name,))
        if r: is_admin({'id': r[0], 'username': name})

# ================================================================ пользователи
def touch_user(u):
    t = now()
    if db.one('SELECT tg_id FROM users WHERE tg_id=?', (u['id'],)):
        db.run('UPDATE users SET username=?, first_name=?, last_seen=? WHERE tg_id=?', (u.get('username'), u.get('first_name'), t, u['id']))
    else:
        db.run('INSERT INTO users (tg_id, username, first_name, joined, last_seen, banned, notify, scam_alerts, min_ton) VALUES (?,?,?,?,?,0,1,0,0)',
               (u['id'], u.get('username'), u.get('first_name'), t, t))
    code = u.get('language_code')
    if code: db.run('UPDATE users SET lang=? WHERE tg_id=? AND lang IS NULL', ('ru' if code[:2] in ('ru', 'uk', 'be', 'kk') else 'en', u['id']))
    return db.one('SELECT banned, ban_reason FROM users WHERE tg_id=?', (u['id'],))

def settings(tg_id):
    r = db.one('SELECT notify, scam_alerts, min_ton FROM users WHERE tg_id=?', (tg_id,))
    return {'notify': (r[0] if r else 1) != 0, 'scam': (r[1] if r else 0) != 0, 'min_ton': float(r[2] or 0) if r else 0.0}

def user_addrs(tg_id):
    return db.run('SELECT id, raw FROM addrs WHERE tg_id=? ORDER BY id', (tg_id,), fetch=True)

def find_user(token):
    token = (token or '').strip().lstrip('@')
    if not token: return None
    if token.lstrip('-').isdigit(): return db.one('SELECT tg_id, username, first_name, banned, ban_reason, joined, last_seen FROM users WHERE tg_id=?', (int(token),))
    return db.one('SELECT tg_id, username, first_name, banned, ban_reason, joined, last_seen FROM users WHERE lower(username)=?', (token.lower(),))

import pay
import applink
import gifts
import checks
import receipts
import webpush

pending = {}   # chat -> {'t': 'bc'|'msg'|'find'|'reason'|'add', ...}

# ---------------------------------------------------------------- экраны пользователя
def scr_home(u):
    if locked(u): return scr_gate()
    a = user_addrs(u['id'])
    text = ('<b>Starlify Wallet</b>\n\n' + ('Напишу о каждом поступлении.' if a else
            'Открой кошелёк: адрес подключится сам, и я буду писать о поступлениях.'))
    kb = [[WALLET], [B('Получить', 'm:recv'), B('История', 'm:hist')],
          [B('Курс TON', 'm:price'), B('Starlify Pay', 'p:home')], [B('Ещё', 'm:more')]]
    return text, kb

def scr_more(u):
    kb = [[B('Баланс', 'm:bal'), B('Мои адреса', 'm:addrs')],
          [B('Уведомления', 'm:set'), B('Сигнал о цене', 'm:alerts')],
          [B('Запросить сумму', 'm:req'), B('Скачать', 'm:dl')],
          [B('Помощь', 'm:help'), B('Разработчику', 'm:fb')],
          [{'text': 'Сайт', 'url': SITE}, B('Язык: русский', 's:lang')]]
    if is_admin(u): kb.append([B('Админка', 'ad:home')])
    kb.append([B('‹ Назад', 'm:home')])
    return '<b>Ещё</b>', kb

def scr_download():
    text = ('📥 <b>Скачать Starlify Wallet</b>\n\n'
            'Android и Windows ставятся из файла, расширение — для Chrome и Edge.\n\n'
            '<b>iPhone:</b> открой starlify.xyz в Safari → «Поделиться» → «На экран „Домой“».\n\n'
            '24 слова вводи только в самом кошельке и никому не отправляй.')
    def link(t, path=''): return {'text': t, 'url': SITE + path}
    return text, [[link('🤖 Android (APK)', '/downloads/Starlify-Wallet.apk')],
                  [link('🖥 Windows (EXE)', '/downloads/Starlify-Wallet.exe')],
                  [link('🧩 Расширение', '/downloads/Starlify-Wallet-extension.zip')],
                  [link('🌐 Веб-версия')], [B('‹ Назад', 'm:home')]]

def scr_price():
    r = ton_rates()
    if not r['usd']: return '📈 <b>Курс TON</b>\n\nНе удалось получить курс, попробуй через минуту.', [[B('🔄 Обновить', 'm:price'), B('‹ Назад', 'm:home')]]
    ch = r.get('ch') or ''
    text = ('📈 <b>Курс TON</b>\n\n'
            f'1 TON = <b>${fmt(r["usd"], 4)}</b>' + (f'  ({H(ch)} за 24ч)' if ch else '') + '\n'
            + (f'1 TON ≈ {fmt(r["uah"], 2)} ₴\n' if r.get('uah') else '')
            + '\n💱 Пересчёт: напиши «10 ton», «50 usd» или «100 грн».')
    return text, [[B('🔄 Обновить', 'm:price'), B('‹ Назад', 'm:home')]]

def convert(text):
    m = re.match(r'^([0-9]+[.,]?[0-9]*)\s*(ton|тон|gram|грам|usd|\$|долл\w*|uah|грн|₴)\.?$', (text or '').strip(), re.I)
    if not m: return None
    val = float(m.group(1).replace(',', '.')); unit = m.group(2).lower()
    r = ton_rates(); up = r['usd']; hp = r['uah']
    if not up or val <= 0: return None
    if unit in ('ton', 'тон', 'gram', 'грам'):
        out = f'{fmt(val)} TON ≈ <b>${fmt(val * up, 2)}</b>' + (f' ≈ {fmt(val * hp, 2)} ₴' if hp else '')
    elif unit in ('uah', 'грн', '₴'):
        if not hp: return None
        t = val / hp; out = f'{fmt(val, 2)} ₴ ≈ <b>{fmt(t)} TON</b> ≈ ${fmt(t * up, 2)}'
    else:
        t = val / up; out = f'${fmt(val, 2)} ≈ <b>{fmt(t)} TON</b>' + (f' ≈ {fmt(t * hp, 2)} ₴' if hp else '')
    return '💱 ' + out

# ---------------------------------------------------------------- история и сигналы о цене
MAX_ALERTS = 5

def history_text(raw):
    lines = []
    for e in tonapi(f'/v2/accounts/{raw}/events?limit=20').get('events', []):
        for a in e.get('actions', []):
            ton = a.get('type') == 'TonTransfer'
            t = a.get('TonTransfer') if ton else a.get('JettonTransfer')
            if not t or e.get('is_scam'): continue
            inc = ((t.get('recipient') or {}).get('address') or '').lower() == raw
            jet = t.get('jetton') or {}
            amount = int(t.get('amount') or 0) / 10 ** (9 if ton else int(jet.get('decimals', 9)))
            sym = 'TON' if ton else str(jet.get('symbol', ''))
            other = ((t.get('sender' if inc else 'recipient') or {}).get('address') or '')
            when = time.strftime('%d.%m %H:%M', time.gmtime(e.get('timestamp', 0)))
            lines.append(f'{"🟢 +" if inc else "⚪️ −"}{fmt(amount)} {H(sym)} · {when}'
                         + (f'\n     {"от" if inc else "кому"} {short(friendly(other))}' if ':' in other else ''))
        if len(lines) >= 10: break
    head = f'🧾 <b>Последние операции</b>\n<code>{short(friendly(raw))}</code>\n\n'
    return head + ('\n'.join(lines[:10]) + '\n\nВремя по UTC' if lines else 'Переводов пока нет')

def scr_history(u, aid=None):
    a = user_addrs(u['id'])
    if not a: return scr_addrs(u)
    cur, raw = next(((i, r) for i, r in a if str(i) == str(aid)), a[0])
    try: text = history_text(raw)
    except Exception: text = 'Не удалось загрузить историю, попробуй через минуту'
    kb = [[B(f'{"• " if i == cur else ""}{short(friendly(r))}', f'a:hist:{i}')] for i, r in a] if len(a) > 1 else []
    kb.append([B('🔄 Обновить', f'a:hist:{cur}'), B('‹ Назад', 'm:home')])
    return text, kb

def scr_alerts(u):
    rows = db.run('SELECT id, price, above FROM alerts WHERE tg_id=? ORDER BY price', (u['id'],), fetch=True)
    now_price = ton_usd()
    text = '🎯 <b>Сигналы о цене TON</b>\n\n' + (f'Сейчас: <b>${fmt(now_price, 4)}</b>\n\n' if now_price else '')
    text += 'Напишу один раз, когда цена дойдёт до твоей отметки.' if rows else 'Сигналов пока нет.'
    kb = [[B(f'{"📈 выше" if above else "📉 ниже"} ${fmt(p, 4)}  ✕', f'al:del:{i}')] for i, p, above in rows]
    if len(rows) < MAX_ALERTS: kb.append([dict(B('➕ Новый сигнал', 'al:add'), style='success')])
    kb.append([B('‹ Назад', 'm:home')])
    return text, kb

def add_alert(u, chat, text):
    try: price = float(text.strip().lstrip('$').replace(',', '.'))
    except ValueError: price = 0
    cur = ton_usd()
    if not (0 < price < 1e6) or not cur:
        return send(chat, 'Пришли цену в долларах числом, например 2.5', [[B('‹ Назад', 'm:alerts')]])
    if db.one('SELECT count(*) FROM alerts WHERE tg_id=?', (u['id'],))[0] >= MAX_ALERTS:
        return send(chat, f'Можно до {MAX_ALERTS} сигналов', [[B('‹ Назад', 'm:alerts')]])
    db.run('INSERT INTO alerts (tg_id, price, above) VALUES (?,?,?)', (u['id'], price, 1 if price > cur else 0))
    t, kb = scr_alerts(u); return send(chat, t, kb)

def check_alerts():
    cur = ton_usd()
    if not cur or time.time() - _rate['at'] > 600: return 0
    rows = db.run('SELECT a.id, a.tg_id, a.price FROM alerts a JOIN users u ON u.tg_id=a.tg_id WHERE u.banned=0 '
                  'AND ((a.above=1 AND a.price<=?) OR (a.above=0 AND a.price>=?))', (cur, cur), fetch=True)
    for i, tg_id, price in rows:
        db.run('DELETE FROM alerts WHERE id=?', (i,))
        send(tg_id, f'🎯 <b>TON дошёл до ${fmt(price, 4)}</b>\nСейчас: ${fmt(cur, 4)}', [[WALLET], [B('🎯 Сигналы', 'm:alerts')]])
    return len(rows)

# ---------------------------------------------------------------- получение: QR и запрос оплаты
def qr_png(data):
    import segno
    buf = io.BytesIO()
    segno.make(data, error='m').save(buf, kind='png', scale=10, border=3)
    return buf.getvalue()

def send_photo(chat, png, caption, kb=None):
    caption, kb = localize(chat, caption, kb)
    p = {'chat_id': chat, 'caption': caption, 'parse_mode': 'HTML'}
    if kb: p['reply_markup'] = json.dumps({'inline_keyboard': kb})
    if DRY_RUN: log('[DRY] sendPhoto', caption[:200]); return {'ok': True}
    try: return requests.post(f'https://api.telegram.org/bot{TOKEN}/sendPhoto', data=p, files={'photo': ('qr.png', png)}, timeout=30).json()
    except Exception as e:
        log('tg error sendPhoto', e); return {'ok': False}

def receive(u, chat, aid=None):
    a = user_addrs(u['id'])
    if not a: t, kb = scr_addrs(u); return send(chat, t, kb)
    cur, raw = next(((i, r) for i, r in a if str(i) == str(aid)), a[0])
    fa = friendly(raw)
    kb = [[B(short(friendly(r)), f'a:recv:{i}')] for i, r in a if i != cur]
    kb.append([B('💸 Запросить сумму', f'a:req:{cur}'), B('‹ В меню', 'm:home')])
    return send_photo(chat, qr_png(f'ton://transfer/{fa}'), f'📤 <b>Получить TON</b>\n<code>{fa}</code>\n\nНажми на адрес, чтобы скопировать', kb)

def payment_request(u, chat, raw, text):
    parts = text.split(maxsplit=1)
    try: amount = float(parts[0].replace(',', '.'))
    except (ValueError, IndexError): amount = 0
    if not 0 < amount < 1e9: return send(chat, 'Пришли сумму в TON числом, после неё можно написать комментарий. Пример: 5 за кофе', [[B('‹ В меню', 'm:home')]])
    note = parts[1][:100] if len(parts) > 1 else ''
    query = f'amount={int(round(amount * 1e9))}' + (f'&text={quote(note)}' if note else '')
    link = f'https://app.tonkeeper.com/transfer/{friendly(raw)}?{query}'
    send(chat, f'💸 <b>Запрос {fmt(amount)} TON</b>' + (f'\n«{H(note)}»' if note else '') +
         f'\n\nПерешли это сообщение тому, кто платит.\n\nАдрес: <code>{friendly(raw)}</code>\nСсылка для кошелька: <code>ton://transfer/{friendly(raw)}?{query}</code>',
         [[{'text': '💳 Оплатить (Tonkeeper)', 'url': link}]])

def outgoing_from_event(ev, raw):
    out = []
    for a in ev.get('actions', []):
        if a.get('status') != 'ok': continue
        t = a.get('TonTransfer') or a.get('JettonTransfer')
        if not t or (t.get('sender') or {}).get('address', '').lower() != raw: continue
        ton = bool(a.get('TonTransfer'))
        j = t.get('jetton') or {}
        amount = int(t['amount']) / 10 ** (9 if ton else int(j.get('decimals', 9)))
        to = t.get('recipient') or {}
        out.append({'amount': amount, 'sym': 'TON' if ton else j.get('symbol') or 'токенов', 'ton': ton,
                    'comment': str(t.get('comment') or ''), 'to_raw': str(to.get('address') or '').lower(),
                    'to': to.get('name') or (friendly(to['address']) if to.get('address') else '—')})
    return out

# ---------------------------------------------------------------- английский язык
EN = [
 ('Бот открывается после входа в кошелёк.', 'The bot unlocks after you sign in to the wallet.'),
 ('1. Нажми «Открыть кошелёк»', '1. Tap “Open wallet”'), ('2. Создай кошелёк или войди в свой', '2. Create a wallet or import yours'),
 ('3. Вернись сюда: всё заработает само', '3. Come back here: everything starts working'),
 ('24 слова боту присылать не нужно', 'Never send your 24 words to the bot'), ('Я вошёл', 'I signed in'),
 ('Открой кошелёк кнопкой ниже: адрес подключится сам, и я буду писать о каждом поступлении', 'Open the wallet with the button below: it connects by itself and I will report every incoming transfer'),
 ('— кошелёк из Telegram подключается сам; другой адрес просто пришли сообщением', '— the Telegram wallet connects by itself; send any other address as a message'),
 ('Открой кошелёк или пришли его адрес', 'Open the wallet or send its address'),
 ('Открой кошелёк, и он подключится сам. Или пришли любой адрес сообщением.', 'Open the wallet and it will connect by itself. Or send any address.'),
 ('Баланс, история и уведомления уже работают, ничего привязывать не нужно', 'Balance, history and notifications already work, nothing to link'),
 ('Кошелёк подключён', 'Wallet connected'),
 ('TON-кошелёк прямо в Telegram: TON, USDT, NFT, обмен и подключение к сайтам.', 'A TON wallet right in Telegram: TON, USDT, NFT, swaps and site connections.'),
 ('Привяжи адрес кошелька, и я буду писать о каждом поступлении', 'Link a wallet address and I will notify you about every incoming transfer'),
 ('и пишу о каждом поступлении', 'and report every incoming transfer'), ('Слежу за', 'Watching'), ('адресами', 'addresses'), ('адресом', 'address'),
 ('Открыть кошелёк', 'Open wallet'), ('Курс TON', 'TON price'), ('Баланс', 'Balance'), ('Мои адреса', 'My addresses'), ('История', 'History'),
 ('Сигнал о цене', 'Price alert'), ('Уведомления', 'Notifications'), ('Скачать Starlify Wallet', 'Download Starlify Wallet'), ('Скачать', 'Download'), ('Сайт', 'Website'),
 ('Разработчику', 'Developer'), ('Помощь', 'Help'), ('Админка', 'Admin'), ('Получить TON', 'Receive TON'), ('Получить', 'Receive'), ('Язык: русский', 'Language: English'),
 ('Android и Windows ставятся из файла, расширение — для Chrome и Edge.', 'Android and Windows are installed from a file, the extension is for Chrome and Edge.'),
 ('открой starlify.xyz в Safari → «Поделиться» → «На экран „Домой“».', 'open starlify.xyz in Safari → Share → Add to Home Screen.'),
 ('24 слова вводи только в самом кошельке и никому не отправляй.', 'Enter your 24 words only inside the wallet and never send them to anyone.'),
 ('Расширение', 'Extension'), ('Веб-версия', 'Web version'),
 ('Не удалось получить курс, попробуй через минуту.', 'Could not get the price, try again in a minute.'),
 ('Пересчёт: напиши «10 ton», «50 usd» или «100 грн».', 'Converter: type “10 ton”, “50 usd” or “100 uah”.'), ('за 24ч', '24h'),
 ('Последние операции', 'Recent activity'), ('Время по UTC', 'Time is UTC'), ('Переводов пока нет', 'No transfers yet'),
 ('Не удалось загрузить историю, попробуй через минуту', 'Could not load history, try again in a minute'), ('\n     от ', '\n     from '), ('\n     кому ', '\n     to '),
 ('Сигналы о цене TON', 'TON price alerts'), ('Сейчас:', 'Now:'), ('Напишу один раз, когда цена дойдёт до твоей отметки.', 'I will message you once when the price reaches your mark.'),
 ('Сигналов пока нет.', 'No alerts yet.'), ('Новый сигнал', 'New alert'), ('Сигналы', 'Alerts'), ('выше', 'above'), ('ниже', 'below'), ('TON дошёл до', 'TON reached'),
 ('Пришли цену TON в долларах, например 2.5', 'Send a TON price in dollars, for example 2.5'), ('Пришли цену в долларах числом, например 2.5', 'Send the price in dollars as a number, for example 2.5'),
 ('Сигнал удалён', 'Alert removed'),
 ('Нажми на адрес, чтобы скопировать', 'Tap the address to copy'), ('Запросить сумму', 'Request amount'),
 ('Пришли сумму в TON числом, после неё можно написать комментарий. Пример: 5 за кофе', 'Send the amount in TON, optionally followed by a comment. Example: 5 coffee'),
 ('Перешли это сообщение тому, кто платит.', 'Forward this message to the payer.'), ('Ссылка для кошелька:', 'Wallet link:'), ('Адрес:', 'Address:'),
 ('Оплатить', 'Pay'), ('Запрос', 'Request'),
 ('Отправлено разработчику ✅ Ответ придёт сюда же.', 'Sent to the developer ✅ The reply will arrive here.'),
 ('Разработчик пока недоступен, попробуй позже.', 'The developer is unavailable, try later.'),
 ('Напиши сообщение — оно уйдёт разработчику (вопрос, идея или проблема).', 'Write a message to the developer (question, idea or problem).'),
 ('Адресов пока нет.', 'No addresses yet.'), ('Нажми «Привязать адрес» или просто пришли адрес кошелька сообщением.', 'Tap “Link address” or just send a wallet address.'),
 ('Открой кошелёк или пришли его адрес', 'Link a wallet address first'), ('Привязать адрес', 'Link address'), ('Привязать ещё', 'Link another'),
 ('Не удалось получить баланс, попробуй через минуту', 'Could not get the balance, try again in a minute'), ('Итого:', 'Total:'),
 ('Загружаю баланс…', 'Loading balance…'), ('Загружаю историю…', 'Loading history…'), ('Адрес удалён', 'Address removed'),
 ('Пришли адрес TON-кошелька одним сообщением', 'Send a TON wallet address in one message'),
 ('Этот адрес уже привязан', 'This address is already linked'), ('Адрес привязан', 'Address linked'),
 ('Напишу, как только на него придут TON или токены', 'I will notify you when TON or tokens arrive'),
 ('Можно привязать до', 'You can link up to'), ('Удали лишний в «Мои адреса»', 'Remove one in “My addresses”'), ('Можно до', 'Up to'), ('сигналов', 'alerts'),
 ('Это не адрес TON. Он начинается с UQ или EQ и состоит из 48 символов', 'This is not a TON address. It starts with UQ or EQ and has 48 characters'),
 ('Не понял 🙂 Пришли адрес, сумму («10 ton») или выбери действие:', 'I did not get that 🙂 Send an address, an amount (“10 ton”) or choose:'),
 ('Поступления:', 'Incoming:'), ('Исходящие:', 'Outgoing:'), ('включены', 'on'), ('выключены', 'off'), ('Мелкие суммы TON:', 'Small TON amounts:'),
 ('Скам-переводы:', 'Scam transfers:'), ('показывать с пометкой', 'show with a mark'), ('не присылать', 'do not send'),
 ('Выключить', 'Turn off'), ('Включить', 'Turn on'), ('Порог:', 'Threshold:'), ('Скам: показывать', 'Scam: show'), ('Скам: скрывать', 'Scam: hide'),
 ('от 0,01 TON', 'from 0.01 TON'), ('от 0,1 TON', 'from 0.1 TON'), ('от 1 TON', 'from 1 TON'),
 ('— Starlify Wallet прямо в Telegram (кнопка «Кошелёк» внизу тоже его открывает)', '— Starlify Wallet inside Telegram (the menu button opens it too)'),
 ('— кошелёк из Telegram подключается сам; другой адрес просто пришли сообщением', '— send a TON address and I will report incoming transfers'),
 ('— TON и токены на привязанных адресах', '— TON and tokens on linked addresses'),
 ('— цена в $ и ₴; напиши «10 ton» или «50 usd» для пересчёта', '— price in $ and ₴; type “10 ton” or “50 usd” to convert'),
 ('— включить, выключить, порог мелких сумм, скам', '— on, off, threshold, scam, outgoing'),
 ('— приложения для Android и Windows, расширение, инструкция для iPhone', '— apps for Android and Windows, extension, iPhone guide'),
 ('— последние переводы по привязанным адресам', '— recent transfers on linked addresses'),
 ('— напишу, когда TON дойдёт до твоей отметки', '— a message when TON reaches your mark'),
 ('— QR-код адреса и запрос оплаты', '— address QR code and payment request'),
 ('— отправить вопрос или идею, ответ придёт сюда', '— send a question or idea, the reply arrives here'),
 ('Я вижу только публичный адрес. Секретные фразы и ПИН-коды никогда не спрашиваю', 'I only see your public address and never ask for secret words or PIN codes'),
 ('Похоже на скам', 'Looks like a scam'), ('не переходи по ссылкам из комментария', 'do not open links from the comment'),
 ('Отправлено с твоего кошелька', 'Sent from your wallet'), ('Если это не ты, срочно переведи деньги на новый кошелёк', 'If it was not you, move your funds to a new wallet now'),
 ('Кошелёк:', 'Wallet:'), ('Транзакция', 'Transaction'), ('кому ', 'to '), ('\nот ', '\nfrom '),
 ('Доступ к боту ограничен.', 'Access to the bot is restricted.'), ('Доступ ограничен', 'Access restricted'), ('Причина:', 'Reason:'),
 ('Исходящие: выключить', 'Outgoing: turn off'), ('Исходящие: включить', 'Outgoing: turn on'), ('День', 'Day'), ('Неделя', 'Week'), ('Месяц', 'Month'), ('Обновить', 'Refresh'), ('Отмена', 'Cancel'), ('В меню', 'Menu'), ('Назад', 'Back'), ('все', 'all'),
]
EN += [('Starlify Pay: приём оплат', 'Starlify Pay: accept payments'), ('счета и API для приёма платежей', 'invoices and a payments API'), ('Приём платежей и API', 'Payments and API'), ('Принимай GRAM, USDT и токены в своём боте или на сайте. Деньги приходят прямо на твой кошелёк, комиссия 0,1%.', 'Accept GRAM, USDT and tokens in your bot or website. Money goes straight to your wallet, 0.1% fee.'), ('Сначала привяжи кошелёк: на него будут приходить оплаты.', 'Link a wallet first: payments will arrive there.'), ('API-ключ: ', 'API key: '), ('ещё не создан', 'not created yet'), ('создан', 'created'), ('Вебхук сохранён', 'Webhook saved'), ('Вебхук убран', 'Webhook removed'), ('Вебхук', 'Webhook'), ('не задан', 'not set'), ('Счетов оплачено', 'Invoices paid'), ('ждут оплаты', 'awaiting payment'), ('Выставить счёт', 'Create invoice'), ('Новый ключ', 'New key'), ('Создать ключ', 'Create key'), ('Сменить кошелёк', 'Change wallet'), ('Документация', 'Docs'), ('Пришли сумму, валюту и описание. Примеры:', 'Send amount, currency and description. Examples:'), ('за кофе', 'for coffee'), ('подписка', 'subscription'), ('Старый ключ перестанет работать. Создать новый?', 'The old key will stop working. Create a new one?'), ('Да, создать', 'Yes, create'), ('Сохрани его сейчас: повторно не покажу. Никому не передавай и не вставляй в код сайта, только на сервер.', 'Save it now: it will not be shown again. Keep it on your server only.'), ('После копирования удали это сообщение.', 'Delete this message after copying.'), ('API-ключ', 'API key'), ('Пришли https-адрес для уведомлений об оплате или «-», чтобы убрать.', 'Send an https URL for payment notifications, or «-» to remove.'), ('Секрет для проверки подписи:', 'Signature secret:'), ('На какой кошелёк принимать оплаты? Уже выставленные счета не изменятся.', 'Which wallet should receive payments? Existing invoices will not change.'), ('Нужен открытый адрес, который начинается с https://', 'A public https:// URL is required'), ('Счёт не найден', 'Invoice not found'), ('Счёт оплачен', 'Invoice paid'), ('Счёт на', 'Invoice for'), ('Действует 24 часа. Перешли ссылку покупателю:', 'Valid for 24 hours. Send this link to the buyer:'), ('Открыть страницу оплаты', 'Open payment page'), ('Статус: ', 'Status: '), ('ждёт оплаты', 'awaiting payment'), ('оплачен', 'paid'), ('просрочен', 'expired'), ('Оплатить', 'Pay'), ('Не получилось', 'Failed'), ('Пример:', 'Example:')]
EN += [('Оплатить из Starlify', 'Pay with Starlify'), ('Другим кошельком', 'Other wallet')]
EN += [('Тестовый ключ', 'Test key'), ('Тестовый счёт', 'Test invoice')]
EN += [
 ('У каждого проекта свои ключи, вебхук, счета и команда.', 'Each project has its own keys, webhook, invoices and team.'), ('Пока ни одного.', 'None yet.'),
 ('Новый проект', 'New project'), ('Пришли название проекта.', 'Send the project name.'), ('Проекты', 'Projects'), ('Твоя роль: ', 'Your role: '),
 ('Кошелёк для оплат: ', 'Payment wallet: '), ('Счетов оплачено: ', 'Invoices paid: '), ('ждут оплаты: ', 'awaiting payment: '),
 ('Последние счета', 'Recent invoices'), ('Выйти из проекта', 'Leave project'), ('К проекту', 'Back to project'), ('Тестовый', 'Test'),
 ('Команда', 'Team'), ('Переименовать', 'Rename'), ('владелец', 'owner'), ('наблюдатель', 'viewer'), ('Наблюдатель', 'Viewer'),
 ('Админ выставляет счета и может выводить деньги с баланса, наблюдатель только смотрит. Ключи и вебхук видишь только ты.', 'Admins create invoices and can withdraw from the balance, viewers only look. Keys and webhook are visible to you only.'),
 ('Пока только ты.', 'Only you so far.'), ('Добавить человека', 'Add a person'), ('Какую роль дать?', 'Which role?'), ('Убрать', 'Remove'), ('Админ', 'Admin'), ('админ', 'admin'),
 ('Пришли новое название.', 'Send the new name.'), ('Пришли @username человека. Он должен хотя бы раз запустить этого бота.', 'Send their @username. They must have started this bot at least once.'),
 ('Доступно: ', 'Available: '), ('В копилку', 'To savings'), ('Из копилки', 'From savings'), ('В копилке: ', 'Savings: '), ('Вывод обрабатывается', 'Withdrawal in progress'),
 ('Пополнить — отправь GRAM на адрес проекта:', 'To top up, send GRAM to the project address:'), ('Оплаты по счетам идут: ', 'Invoice payments go: '),
 ('на этот баланс (без комиссии)', 'to this balance (no fee)'), ('на кошелёк проекта', 'to the project wallet'), ('Деньги на балансе хранит сервис.', 'Balance funds are held by the service.'),
 ('Тестовая сеть: монеты ничего не стоят, бесплатно в @testgiver_ton_bot', 'Testnet: coins are worthless, free at @testgiver_ton_bot'),
 ('Принимать на кошелёк', 'Receive to wallet'), ('Принимать на баланс', 'Receive to balance'), ('К балансу', 'Back to balance'), ('Баланс', 'Balance'),
 ('Вывести', 'Withdraw'), ('Выводы', 'Withdrawals'), ('Проверь вывод', 'Check the withdrawal'), ('Списываю: ', 'Debit: '), ('Придёт: ', 'You receive: '),
 ('Комиссия сети спишется с баланса отдельно.', 'The network fee is taken from the balance separately.'), ('Подтвердить', 'Confirm'),
 ('Пришли адрес и сумму через пробел. Вместо суммы можно написать «все».', 'Send the address and amount separated by a space. You can write “all” as the amount.'),
 ('Сколько GRAM отложить в копилку?', 'How much GRAM to put into savings?'), ('Сколько GRAM достать из копилки?', 'How much GRAM to take from savings?'),
]
EN += [('Вывод от ', 'Withdrawals from '), (', комиссия сервиса ', ', service fee '), (' и комиссия сети.', ' plus the network fee.')]
EN += [('Напишу о каждом поступлении.', 'I will message you about every incoming payment.'),
       ('Открой кошелёк: адрес подключится сам, и я буду писать о поступлениях.', 'Open the wallet: the address connects itself and I will tell you about incoming payments.'),
       ('Ещё</b>', 'More</b>'), ('Ещё', 'More'), ('Удалить', 'Delete'), ('Без комиссии сервиса', 'No service fee')]
EN.sort(key=lambda p: -len(p[0]))

def en(text):
    for a, b in EN:
        if a == 'все': text = re.sub(r'\bвсе\b', b, text)
        else: text = text.replace(a, b)
    return text

def en_kb(kb):
    return [[dict(b, text=en(b['text'])) for b in row] for row in kb] if kb else kb

def lang_of(tg_id):
    r = db.one('SELECT lang FROM users WHERE tg_id=?', (tg_id,))
    return (r[0] if r else None) or 'ru'

# монета называется Gram (с июня 2026), сеть по-прежнему TON; текст в «кавычках» (комментарии) не трогаем
def gram(text):
    parts = re.split(r'(«[^»]*»)', text)
    return ''.join(p if p.startswith('«') else re.sub(r'(?<!сети )(?<!network )\bTON\b(?!\s?Connect| network|-|\.[a-z])', 'GRAM', p) for p in parts)

DECOR = re.compile(r'(?m)^((?:<b>)?)(?:💼|💰|📈|📉|📋|🧾|🎯|⚙|📤|📥|💸|🌐|✍|❓|🛠|🔄|➕|🔔|🔕|💱|🤖|🖥|🧩|💳|🎁|👥|↩|🔒|💎|✉)\ufe0f?[ \u00a0]*(?=\S)')

def plain(text): return DECOR.sub(r'\1', text)

def localize(chat, text, kb):
    if lang_of(chat) == 'en': text, kb = en(text), en_kb(kb)
    return plain(gram(text)), [[dict(b, text=plain(gram(b['text']))) for b in row] for row in kb] if kb else kb

# ---------------------------------------------------------------- картинки: шапка меню и график цены
BG, INK, MUTE, LINE = (14, 15, 18), (242, 242, 242), (138, 140, 150), (38, 40, 46)
UP, DOWN = (48, 209, 88), (255, 69, 58)
LOGO_S = [(465,295),(572,295),(572,335),(469,335),(469,380),(535,380),(572,416),(572,470),(535,505),(428,505),(428,465),(531,465),(531,420),(465,420),(428,384),(428,331)]
PERIODS = {1: '24h', 7: '7 days', 30: '30 days'}

def _png(im):
    buf = io.BytesIO(); im.save(buf, 'PNG'); return buf.getvalue()

_banner = None
def banner_png():
    global _banner
    if _banner: return _banner
    from PIL import Image, ImageDraw, ImageFont
    k = 3
    im = Image.new('RGB', (1280 * k, 520 * k), BG); d = ImageDraw.Draw(im)
    def P(pts): return [(((x - 500) * 0.95 + 640) * k, ((y - 400) * 0.95 + 190) * k) for x, y in pts]
    d.polygon(P(LOGO_S), fill=INK)
    d.polygon(P([(584,282),(610,282),(610,308),(584,308)]), fill=MUTE)
    d.text((640 * k, 375 * k), 'Starlify Wallet', font=ImageFont.load_default(size=76 * k), fill=INK, anchor='mm')
    d.text((640 * k, 450 * k), 'starlify.xyz', font=ImageFont.load_default(size=34 * k), fill=MUTE, anchor='mm')
    _banner = _png(im.resize((1280, 520), Image.LANCZOS)); return _banner

_cards = {}
def home_card(u):
    """Картинка главного экрана с настоящим балансом. Нет адресов или сети — None, тогда обычная шапка."""
    a = user_addrs(u['id'])
    if not a: return None
    lang = lang_of(u['id']); key = (u['id'], lang, tuple(r for _, r in a))
    c = _cards.get(key)
    if c and time.time() - c[0] < 60: return c[1]
    rows = [balance_of(r) for _, r in a]
    ton, total = sum(x[0] for x in rows), sum(x[2] for x in rows)
    r = ton_rates()
    png = card_png(total, ton, r.get('usd'), str(r.get('ch') or ''), lang == 'en')
    if len(_cards) > 500: _cards.clear()
    _cards[key] = (time.time(), png); return png

def card_png(total, ton, price, change, english):
    from PIL import Image, ImageDraw, ImageFont
    k = 2; W, H_ = 1280, 640
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fonts', 'DejaVuSans.ttf')
    def F(size): return ImageFont.truetype(path, size * k)
    im = Image.new('RGB', (W * k, H_ * k), BG); d = ImageDraw.Draw(im)
    def text(x, y, s, size, fill=INK, anchor='ls'): d.text((x * k, y * k), s, font=F(size), fill=fill, anchor=anchor)
    d.polygon([(((x - 428) * .3 + 80) * k, ((y - 282) * .3 + 66) * k) for x, y in LOGO_S], fill=INK)
    text(158, 118, 'Starlify Wallet', 38)
    text(80, 270, 'Total balance' if english else 'Общий баланс', 36, MUTE)
    big = '$' + fmt(total, 2)
    text(76, 410, big, 132 if len(big) < 11 else 96)
    text(80, 480, f'{fmt(ton)} GRAM', 40, MUTE)
    d.line([(80 * k, 535 * k), ((W - 80) * k, 535 * k)], fill=LINE, width=2 * k)
    if price:
        text(80, 595, ('Gram price' if english else 'Курс Gram') + f'  ${fmt(price, 4)}', 34, MUTE)
        if change: text(W - 80, 595, change, 34, DOWN if change.startswith(('-', '−')) else UP, 'rs')
    return _png(im.resize((W, H_), Image.LANCZOS))

_charts = {}
def chart_points(days):
    c = _charts.get(days)
    if c and time.time() - c[0] < 300: return c[1]
    end = now()
    pts = tonapi(f'/v2/rates/chart?token=ton&currency=usd&start_date={end - days * 86400}&end_date={end}&points_count=120')['points']
    pts = sorted((int(t), float(p)) for t, p in pts)
    _charts[days] = (time.time(), pts); return pts

def chart_png(pts, days):
    from PIL import Image, ImageDraw, ImageFont
    k = 2; W, H_ = 1280, 720
    im = Image.new('RGB', (W * k, H_ * k), BG); d = ImageDraw.Draw(im)
    F = lambda n: ImageFont.load_default(size=n * k)
    prices = [p for _, p in pts]; lo, hi = min(prices), max(prices); span = (hi - lo) or hi * 0.01 or 1
    change = (prices[-1] / prices[0] - 1) * 100 if prices[0] else 0
    color = UP if change >= 0 else DOWN
    d.text((60 * k, 50 * k), 'GRAM / USD', font=F(32), fill=MUTE)
    d.text((60 * k, 100 * k), f'${prices[-1]:,.4f}', font=F(76), fill=INK)
    d.text(((W - 60) * k, 60 * k), f'{change:+.2f}%', font=F(48), fill=color, anchor='ra')
    d.text(((W - 60) * k, 125 * k), PERIODS[days], font=F(30), fill=MUTE, anchor='ra')
    x0, x1, y0, y1 = 60, 1110, 240, 650
    for i in range(3):
        y = y0 + (y1 - y0) * i / 2
        d.line([(x0 * k, y * k), (x1 * k, y * k)], fill=LINE, width=k)
        d.text(((x1 + 20) * k, y * k), f'{hi - span * i / 2:.3f}', font=F(24), fill=MUTE, anchor='lm')
    t0, t1 = pts[0][0], pts[-1][0]
    xy = [((x0 + (x1 - x0) * (t - t0) / ((t1 - t0) or 1)) * k, (y1 - (y1 - y0) * (p - lo) / span) * k) for t, p in pts]
    d.line(xy, fill=color, width=4 * k, joint='curve')
    r = 7 * k; x, y = xy[-1]; d.ellipse([x - r, y - r, x + r, y + r], fill=color)
    return _png(im.resize((W, H_), Image.LANCZOS))

def drop(chat, mid):
    if mid: tg('deleteMessage', chat_id=chat, message_id=mid)

def show_home(u, chat, mid=None):
    t, kb = scr_home(u)
    try:
        png = None
        if not locked(u):
            try: png = home_card(u)
            except Exception as e: log('card error', repr(e))
        if send_photo(chat, png or banner_png(), t, kb).get('ok'): return drop(chat, mid)
    except Exception as e: log('banner error', repr(e))
    return show(chat, mid, t, kb)

def show_price(chat, mid=None, days=1):
    t, kb = scr_price()
    kb = [[B(('• ' if d == days else '') + n, f'c:{d}') for d, n in ((1, 'День'), (7, 'Неделя'), (30, 'Месяц'))]] + kb
    try:
        pts = chart_points(days)
        if len(pts) > 1 and send_photo(chat, chart_png(pts, days), t, kb).get('ok'): return drop(chat, mid)
    except Exception as e: log('chart error', repr(e))
    return show(chat, mid, t, kb)

# ---------------------------------------------------------------- вход через Mini App
_link_lock = threading.Lock()

def auto_link(tg_id, raw):
    """Кошелёк открыт в Telegram (подпись initData проверена): привязываем адрес без вопросов"""
    with _link_lock:
        a = [r for _, r in user_addrs(tg_id)]
        if raw in a or len(a) >= MAX_ADDRS: return False
        if db.one('SELECT raw FROM unlinked WHERE tg_id=? AND raw=?', (tg_id, raw)): return False
        if db.one('SELECT banned FROM users WHERE tg_id=? AND banned=1', (tg_id,)): return False
        # временная отметка «сейчас»: старые переводы не присылаются, пока не узнаем точную
        db.run('INSERT INTO addrs (tg_id, raw, last_lt) VALUES (?,?,?)', (tg_id, raw, 2 ** 62))
    try: lt = latest_lt(raw)
    except Exception: lt = 0
    db.run('UPDATE addrs SET last_lt=? WHERE tg_id=? AND raw=?', (lt, tg_id, raw))
    send(tg_id, f'✅ Кошелёк подключён\n<code>{friendly(raw)}</code>\n\nБаланс, история и уведомления уже работают, ничего привязывать не нужно',
         [[B('💰 Баланс', 'm:bal'), B('🧾 История', 'm:hist')], [B('‹ В меню', 'm:home')]])
    return True

# ---------------------------------------------------------------- бот открывается после входа в кошелёк
def locked(u):
    if is_admin(u): return False
    r = db.one('SELECT entered FROM users WHERE tg_id=?', (u['id'],))
    return not (r and r[0])

def scr_gate():
    text = ('<b>Starlify Wallet</b>\n\n🔒 Бот открывается после входа в кошелёк.\n\n'
            '1. Нажми «Открыть кошелёк»\n2. Создай кошелёк или войди в свой\n3. Вернись сюда: всё заработает само\n\n'
            '24 слова боту присылать не нужно')
    return text, [[WALLET], [dict(B('🔄 Я вошёл', 'm:home'), style='success')],
                  [B('❓ Помощь', 'm:help'), B('✍️ Разработчику', 'm:fb')], [B('Язык: русский', 's:lang')]]

def enter(tg_id, raw, mainnet=True):
    """Вызывается, когда кошелёк открыт в Telegram с верной подписью"""
    with _link_lock:
        r = db.one('SELECT entered FROM users WHERE tg_id=?', (tg_id,))
        first = not (r and r[0])
        if first: db.run('UPDATE users SET entered=1 WHERE tg_id=?', (tg_id,))
    linked = auto_link(tg_id, raw) if mainnet else False
    if first and not linked: show_home({'id': tg_id}, tg_id)

def feedback_send(u, chat, text):
    who = (u.get('first_name') or '—') + (f' @{u["username"]}' if u.get('username') else '')
    ids = admin_ids()
    for aid in ids:
        send(aid, f'✉️ <b>Сообщение разработчику</b>\nОт {H(who)} <code>{u["id"]}</code>\n\n{H(text)}', [[B('↩️ Ответить', f'ad:reply:{u["id"]}')]])
    send(chat, 'Отправлено разработчику ✅ Ответ придёт сюда же.' if ids else 'Разработчик пока недоступен, попробуй позже.', [[B('‹ В меню', 'm:home')]])

def scr_addrs(u):
    a = user_addrs(u['id'])
    if not a: return 'Адресов пока нет.\n\nОткрой кошелёк, и он подключится сам. Или пришли любой адрес сообщением.', [[WALLET], [dict(B('➕ Привязать адрес', 'm:add'), style='success')], [B('‹ Назад', 'm:home')]]
    text = '<b>Мои адреса</b>\n\n' + '\n'.join(f'{i + 1}. <code>{friendly(r)}</code>' for i, (_, r) in enumerate(a))
    kb = [[B(f'{i + 1}. {short(friendly(r))}', f'a:bal:{aid}'), dict(B('Удалить', f'a:del:{aid}'), style='danger')] for i, (aid, r) in enumerate(a)]
    if len(a) < MAX_ADDRS: kb.append([dict(B('➕ Привязать ещё', 'm:add'), style='success')])
    kb.append([B('‹ Назад', 'm:home')])
    return text, kb

def balance_text(raw):
    ton, jets, total = balance_of(raw)
    lines = [f'<b>{short(friendly(raw))}</b>', f'• {fmt(ton)} TON {usd(ton * ton_usd())}']
    lines += [f'• {fmt(amt)} {H(sym)} {usd(v)}' for sym, amt, v in jets[:8]]
    lines.append(f'Итого: <b>${fmt(total, 2)}</b>')
    return '\n'.join(lines)

def scr_balance(u, aid=None):
    a = user_addrs(u['id'])
    if aid: a = [x for x in a if str(x[0]) == str(aid)]
    if not a: return 'Открой кошелёк или пришли его адрес', [[dict(B('➕ Привязать адрес', 'm:add'), style='success')], [B('‹ Назад', 'm:home')]]
    try: body = '\n\n'.join(balance_text(r) for _, r in a)
    except Exception: body = 'Не удалось получить баланс, попробуй через минуту'
    return '<b>Баланс</b>\n\n' + body, [[WALLET], [B('🔄 Обновить', f'a:bal:{aid}' if aid else 'm:bal'), B('‹ Назад', 'm:home')]]

def scr_settings(u):
    s = settings(u['id'])
    out = (db.one('SELECT out_alerts FROM users WHERE tg_id=?', (u['id'],))[0]) != 0
    mins = {0: 'все', 0.01: 'от 0,01 TON', 0.1: 'от 0,1 TON', 1: 'от 1 TON'}
    text = ('<b>Уведомления</b>\n\n'
            f'Поступления: {"включены ✅" if s["notify"] else "выключены 🔕"}\n'
            f'Исходящие: {"включены ✅" if out else "выключены 🔕"}\n'
            f'Мелкие суммы TON: {mins.get(s["min_ton"], "все")}\n'
            f'Скам-переводы: {"показывать с пометкой ⚠️" if s["scam"] else "не присылать"}')
    kb = [[B('🔕 Выключить' if s['notify'] else '🔔 Включить', 's:notify')],
          [B('Исходящие: выключить' if out else 'Исходящие: включить', 's:out')],
          [B('Порог: ' + mins.get(s['min_ton'], 'все'), 's:min')],
          [B('Скам: ' + ('показывать' if s['scam'] else 'скрывать'), 's:scam')], [B('‹ Назад', 'm:home')]]
    return text, kb

HELP = ('<b>Помощь</b>\n\n'
        '💼 <b>Открыть кошелёк</b> — Starlify Wallet прямо в Telegram (кнопка «Кошелёк» внизу тоже его открывает)\n'
        '➕ <b>Привязать адрес</b> — кошелёк из Telegram подключается сам; другой адрес просто пришли сообщением\n'
        '💰 <b>Баланс</b> — TON и токены на привязанных адресах\n'
        '📈 <b>Курс TON</b> — цена в $ и ₴; напиши «10 ton» или «50 usd» для пересчёта\n'
        '⚙️ <b>Уведомления</b> — включить, выключить, порог мелких сумм, скам\n'
        '📥 <b>Скачать</b> — приложения для Android и Windows, расширение, инструкция для iPhone (/download)\n'
        '🧾 <b>История</b> — последние переводы по привязанным адресам (/history)\n'
        '🎯 <b>Сигнал о цене</b> — напишу, когда TON дойдёт до твоей отметки (/alert)\n'
        '📤 <b>Получить</b> — QR-код адреса и запрос оплаты (/receive)\n'
        '🧾 <b>Starlify Pay</b> — счета и API для приёма платежей (/pay)\n'
        '🎁 <b>Чеки</b> — отправь GRAM ссылкой: <code>/check 1.5</code>\n'
        '✍️ <b>Разработчику</b> — отправить вопрос или идею, ответ придёт сюда\n\n'
        'Я вижу только публичный адрес. Секретные фразы и ПИН-коды никогда не спрашиваю')

def link_address(u, chat, raw, msg_id=None):
    a = [r for _, r in user_addrs(u['id'])]
    if raw in a: return show(chat, msg_id, 'Этот адрес уже привязан ✅', [[B('📋 Мои адреса', 'm:addrs')]])
    if len(a) >= MAX_ADDRS: return show(chat, msg_id, f'Можно привязать до {MAX_ADDRS} адресов. Удали лишний в «Мои адреса»', [[B('📋 Мои адреса', 'm:addrs')]])
    try: lt = latest_lt(raw)
    except Exception: lt = 0
    db.run('DELETE FROM unlinked WHERE tg_id=? AND raw=?', (u['id'], raw))
    db.run('INSERT INTO addrs (tg_id, raw, last_lt) VALUES (?,?,?)', (u['id'], raw, lt))
    send(chat, f'✅ Адрес привязан\n<code>{friendly(raw)}</code>\n\nНапишу, как только на него придут TON или токены 🔔',
         [[WALLET], [B('💰 Баланс', 'm:bal'), B('📋 Мои адреса', 'm:addrs')]])

# ---------------------------------------------------------------- обработка сообщений
def on_message(m):
    if m['chat'].get('type') != 'private': return
    u = m.get('from') or {}; chat = m['chat']['id']
    banned = touch_user(u); admin = is_admin(u)
    if banned and banned[0] and not admin:
        send(chat, '⛔ Доступ к боту ограничен.' + (f'\nПричина: {H(banned[1])}' if banned[1] else '')); return
    text = (m.get('text') or '').strip()
    sp = m.get('successful_payment')
    if sp and str(sp.get('invoice_payload', '')).startswith('giftfund:'): return gifts.paid(chat, sp)
    if admin and text.split()[:1] == ['/gift']: pending.pop(chat, None); return gifts.command(chat, text[5:].strip())
    st = pending.get(chat)
    if text == '/start pay' and not locked(u): pending.pop(chat, None); return send(chat, *pay.scr_pay(u))   # кнопка с сайта
    inv = re.fullmatch(r'/start inv_([0-9a-f]{16})', text)
    if inv: pending.pop(chat, None); return pay.show_invoice(chat, inv.group(1))   # платить можно и без привязки кошелька
    app_link = re.fullmatch(r'/start link_([0-9a-f]{16})', text)
    if app_link: pending.pop(chat, None); return applink.ask(chat, app_link.group(1))
    if text == '/app': pending.pop(chat, None); return send(chat, '📱 Нажми «Подключить» в приложении Starlify Wallet и пришли сюда код из 8 цифр.')
    if re.fullmatch(r'\d{4}[ -]?\d{4}', text) and applink.by_code(u['id'], chat, text): pending.pop(chat, None); return
    if locked(u) and not (text.split()[:1] == ['/help'] or (st and st['t'] == 'fb' and not text.startswith('/'))):
        pending.pop(chat, None); return show_home(u, chat)
    chk = re.fullmatch(r'/start chk_([0-9a-f]{16})', text)
    if chk: pending.pop(chat, None); return checks.show(chat, u['id'], chk.group(1))
    if st and text and not text.startswith('/'):
        if admin and st['t'] in ('bc', 'msg', 'find', 'reason', 'wreason', 'adreply'): return admin_input(chat, u, st, text)
        if st['t'] == 'fb': pending.pop(chat, None); return feedback_send(u, chat, text)
        if st['t'].startswith('pay_'):
            pending.pop(chat, None); return pay.on_input(u, chat, st['t'], text, st)
        if st['t'] == 'req':
            pending.pop(chat, None); return payment_request(u, chat, st['raw'], text)
        if st['t'] == 'alert':
            pending.pop(chat, None); return add_alert(u, chat, text)
        if st['t'] == 'add':
            pending.pop(chat, None)
            raw = parse_address(text)
            return link_address(u, chat, raw) if raw else send(chat, 'Это не адрес TON. Он начинается с UQ или EQ и состоит из 48 символов', [[B('‹ В меню', 'm:home')]])
    pending.pop(chat, None)
    cmd = text.split()[0].lower() if text else ''
    if cmd in ('/start', '/menu'): return show_home(u, chat)
    if cmd == '/help': return send(chat, HELP, [[B('‹ В меню', 'm:home')]])
    if cmd == '/price': return show_price(chat)
    if cmd == '/history': t, kb = scr_history(u); return send(chat, t, kb)
    if cmd == '/alert': t, kb = scr_alerts(u); return send(chat, t, kb)
    if cmd == '/receive': return receive(u, chat)
    if cmd == '/pay': return send(chat, *pay.scr_pay(u))
    if cmd == '/check': return checks.command(u, chat, text.split()[1:])
    if cmd == '/spcredit' and is_admin(u): return pay.balance_credit(chat, text.split()[1:])
    if cmd == '/download': t, kb = scr_download(); return send(chat, t, kb)
    if cmd == '/balance': t, kb = scr_balance(u); return send(chat, t, kb)
    if cmd == '/list': t, kb = scr_addrs(u); return send(chat, t, kb)
    if cmd == '/admin':
        if admin: t, kb = adm_home(); return send(chat, t, kb)
        return send(chat, 'Эта команда только для администраторов')
    if admin and cmd in ('/ban', '/unban', '/user', '/banaddr', '/unbanaddr', '/broadcast'): return admin_command(chat, u, text)
    raw = parse_address(text)
    if raw: return link_address(u, chat, raw)
    conv = convert(text)
    if conv: return send(chat, conv, [[B('📈 Курс TON', 'm:price'), B('‹ В меню', 'm:home')]])
    t, kb = scr_home(u); send(chat, 'Не понял 🙂 Пришли адрес, сумму («10 ton») или выбери действие:', kb)

def on_callback(cq):
    u = cq.get('from') or {}; msg = cq.get('message') or {}; chat = msg.get('chat', {}).get('id'); mid = msg.get('message_id')
    data = cq.get('data', '')
    banned = touch_user(u); admin = is_admin(u)
    if banned and banned[0] and not admin:
        tg('answerCallbackQuery', callback_query_id=cq['id'], text='Доступ ограничен', show_alert=True); return
    if data.startswith('ad:'):
        tg('answerCallbackQuery', callback_query_id=cq['id'])
        if admin: admin_callback(chat, mid, u, data)
        return
    note = None
    if data.startswith('g:'):
        tg('answerCallbackQuery', callback_query_id=cq['id'])
        if admin: gifts.callback(chat, data)
        return
    if data.startswith('l:'):
        tg('answerCallbackQuery', callback_query_id=cq['id'])
        return applink.callback(u, chat, data)
    if locked(u) and data not in ('m:home', 'm:help', 'm:fb', 's:lang'): data = 'm:home'
    if data.startswith('p:'): return pay.callback(cq, u, chat, mid, data)
    if data.startswith('k:'):
        tg('answerCallbackQuery', callback_query_id=cq['id']); pending.pop(chat, None)
        return checks.callback(u, chat, mid, data)
    if data in ('m:home', 'm:price') or data.startswith('c:'):
        tg('answerCallbackQuery', callback_query_id=cq['id'])
        pending.pop(chat, None)
        if data == 'm:home': return show_home(u, chat, mid)
        days = int(data[2:]) if data[2:] in ('1', '7', '30') and data.startswith('c:') else 1
        return show_price(chat, mid, days)
    if data == 'm:home': t, kb = scr_home(u)
    elif data == 'm:more': t, kb = scr_more(u)
    elif data == 'm:addrs': t, kb = scr_addrs(u)
    elif data == 'm:help': t, kb = HELP, [[B('‹ В меню', 'm:home')]]
    elif data == 'm:set': t, kb = scr_settings(u)
    elif data == 'm:price': t, kb = scr_price()
    elif data == 'm:dl': t, kb = scr_download()
    elif data == 'm:recv' or data.startswith('a:recv:'):
        tg('answerCallbackQuery', callback_query_id=cq['id'])
        return receive(u, chat, data.split(':')[2] if data.startswith('a:') else None)
    elif data == 'm:req' or data.startswith('a:req:'):
        a = user_addrs(u['id'])
        if not a: t, kb = scr_addrs(u)
        else:
            aid = data.split(':')[2] if data.startswith('a:') else ''
            pending[chat] = {'t': 'req', 'raw': next((r for i, r in a if str(i) == aid), a[0][1])}
            t, kb = 'Пришли сумму в TON числом, после неё можно написать комментарий. Пример: 5 за кофе', [[B('Отмена', 'm:home')]]
            tg('answerCallbackQuery', callback_query_id=cq['id'])
            return send(chat, t, kb)
    elif data == 's:out':
        db.run('UPDATE users SET out_alerts=1-COALESCE(out_alerts,1) WHERE tg_id=?', (u['id'],)); t, kb = scr_settings(u)
    elif data == 's:lang':
        db.run('UPDATE users SET lang=? WHERE tg_id=?', ('ru' if lang_of(u['id']) == 'en' else 'en', u['id'])); t, kb = scr_gate() if locked(u) else scr_more(u)
    elif data == 'm:alerts': pending.pop(chat, None); t, kb = scr_alerts(u)
    elif data == 'al:add':
        pending[chat] = {'t': 'alert'}
        t, kb = 'Пришли цену TON в долларах, например 2.5', [[B('Отмена', 'm:alerts')]]
    elif data.startswith('al:del:'):
        db.run('DELETE FROM alerts WHERE id=? AND tg_id=?', (int(data.split(':')[2]), u['id'])); t, kb = scr_alerts(u); note = 'Сигнал удалён'
    elif data == 'm:hist' or data.startswith('a:hist:'):
        tg('answerCallbackQuery', callback_query_id=cq['id'], text=en('Загружаю историю…') if lang_of(u['id']) == 'en' else 'Загружаю историю…'); note = 'answered'
        t, kb = scr_history(u, data.split(':')[2] if data.startswith('a:hist:') else None)
    elif data == 'm:fb':
        pending[chat] = {'t': 'fb'}
        t, kb = 'Напиши сообщение — оно уйдёт разработчику (вопрос, идея или проблема).', [[B('Отмена', 'm:home')]]
    elif data == 'm:add':
        pending[chat] = {'t': 'add'}
        t, kb = 'Пришли адрес TON-кошелька одним сообщением (UQ… или EQ…)', [[B('Отмена', 'm:home')]]
    elif data == 'm:bal' or data.startswith('a:bal:'):
        tg('answerCallbackQuery', callback_query_id=cq['id'], text=en('Загружаю баланс…') if lang_of(u['id']) == 'en' else 'Загружаю баланс…'); note = 'answered'
        aid = data.split(':')[2] if data.startswith('a:bal:') and data.split(':')[2] not in ('', 'None') else None
        t, kb = scr_balance(u, aid)
    elif data.startswith('a:del:'):
        aid = int(data.split(':')[2])
        gone = db.one('SELECT raw FROM addrs WHERE id=? AND tg_id=?', (aid, u['id']))
        if gone and not db.one('SELECT raw FROM unlinked WHERE tg_id=? AND raw=?', (u['id'], gone[0])):
            db.run('INSERT INTO unlinked (tg_id, raw) VALUES (?,?)', (u['id'], gone[0]))
        db.run('DELETE FROM addrs WHERE id=? AND tg_id=?', (aid, u['id'])); t, kb = scr_addrs(u); note = 'Адрес удалён'
    elif data == 's:notify':
        db.run('UPDATE users SET notify=? WHERE tg_id=?', (0 if settings(u['id'])['notify'] else 1, u['id'])); t, kb = scr_settings(u)
    elif data == 's:scam':
        db.run('UPDATE users SET scam_alerts=? WHERE tg_id=?', (0 if settings(u['id'])['scam'] else 1, u['id'])); t, kb = scr_settings(u)
    elif data == 's:min':
        steps = [0, 0.01, 0.1, 1]; cur = settings(u['id'])['min_ton']
        nxt = steps[(steps.index(cur) + 1) % len(steps)] if cur in steps else 0
        db.run('UPDATE users SET min_ton=? WHERE tg_id=?', (nxt, u['id'])); t, kb = scr_settings(u)
    else: t, kb = scr_home(u)
    if note != 'answered': tg('answerCallbackQuery', callback_query_id=cq['id'], **({'text': en(note) if lang_of(u['id']) == 'en' else note} if note else {}))
    show(chat, mid, t, kb)

# ================================================================ админка
def adm_home():
    n = db.one('SELECT count(*) FROM users')[0]
    day = db.one('SELECT count(*) FROM users WHERE last_seen>?', (now() - 86400,))[0]
    return (f'🛠 <b>Админка Starlify</b>\n\nПользователей: <b>{n}</b> · активны за сутки: <b>{day}</b>\n\nВыбери действие:',
            [[B('📊 Статистика', 'ad:stats'), B('👥 Пользователи', 'ad:users:0')],
             [B('💼 Кошельки', 'ad:wl:0'), B('🔎 Найти', 'ad:find')],
             [B('🚫 Забаненные', 'ad:banned')],
             [B('📣 Рассылка', 'ad:bc')], [B('‹ В меню', 'm:home')]])

def adm_stats():
    q = lambda sql, a=(): db.one(sql, a)[0]
    t = now()
    notif_today = db.one('SELECT notifications FROM daily WHERE day=?', (time.strftime('%Y-%m-%d'),))
    text = ('📊 <b>Статистика</b>\n\n'
            f'Пользователей: <b>{q("SELECT count(*) FROM users")}</b>\n'
            f'Новых за сутки: {q("SELECT count(*) FROM users WHERE joined>?", (t - 86400,))} · за неделю: {q("SELECT count(*) FROM users WHERE joined>?", (t - 7 * 86400,))}\n'
            f'Активны за сутки: {q("SELECT count(*) FROM users WHERE last_seen>?", (t - 86400,))}\n'
            f'Кошельков Starlify: {q("SELECT count(*) FROM wallets")} · открывали за сутки: {q("SELECT count(*) FROM wallets WHERE last_seen>?", (t - 86400,))}\n'
            f'Привязано адресов в боте: {q("SELECT count(*) FROM addrs")}\n'
            f'Уведомлений сегодня: {notif_today[0] if notif_today else 0}\n'
            f'Выключили уведомления: {q("SELECT count(*) FROM users WHERE notify=0")}\n'
            f'Забанено: {q("SELECT count(*) FROM users WHERE banned=1")} · заблокировано адресов: {q("SELECT count(*) FROM banned_addrs")}')
    return text, [[B('🔄 Обновить', 'ad:stats'), B('‹ Админка', 'ad:home')]]

def adm_wallets(page):
    total = db.one('SELECT count(*) FROM wallets')[0]
    day = db.one('SELECT count(*) FROM wallets WHERE last_seen>?', (now() - 86400,))[0]
    rows = db.run('SELECT w.raw, w.net, u.username, w.last_seen, (SELECT count(*) FROM banned_addrs b WHERE b.raw=w.raw) '
                  'FROM wallets w LEFT JOIN users u ON u.tg_id=w.tg_id ORDER BY w.last_seen DESC LIMIT ? OFFSET ?', (PAGE, page * PAGE), fetch=True)
    kb = [[B(('🚫 ' if r[4] else '') + short(friendly(r[0])) + (' · test' if r[1] == 'testnet' else '') + (f' · @{r[2]}' if r[2] else '')
             + ' · ' + time.strftime('%d.%m', time.localtime(r[3] or 0)), f'ad:w:{friendly(r[0])}')] for r in rows]
    nav = []
    if page > 0: nav.append(B('‹', f'ad:wl:{page - 1}'))
    if (page + 1) * PAGE < total: nav.append(B('›', f'ad:wl:{page + 1}'))
    if nav: kb.append(nav)
    kb.append([B('‹ Админка', 'ad:home')])
    text = (f'💼 <b>Кошельки Starlify</b> · {total}\nОткрывали за сутки: {day}\nСтраница {page + 1} из {max(1, -(-total // PAGE))}\n\n'
            'Здесь все адреса, которые открывали кошелёк (сайт, приложение или Mini App). Нажми на кошелёк, чтобы открыть карточку и забанить')
    return text, kb

SRC_NAME = {'tg': 'Mini App в Telegram', 'app': 'приложение', 'web': 'сайт'}

def adm_wallet(raw):
    w = db.one('SELECT net, ver, src, tg_id, first_seen, last_seen, opens, device, ip, bal FROM wallets WHERE raw=?', (raw,))
    ban = db.one('SELECT reason, at FROM banned_addrs WHERE raw=?', (raw,))
    owners = db.run('SELECT DISTINCT u.tg_id, u.username, u.first_name FROM users u WHERE u.tg_id IN (SELECT tg_id FROM addrs WHERE raw=?) OR u.tg_id=?',
                    (raw, w[3] if w and w[3] else -1), fetch=True)
    fa = friendly(raw)
    lines = [f'💼 <b>Кошелёк</b>\n<code>{fa}</code>']
    if w:
        lines.append(f'Сеть: {w[0]} · версия: {w[1] or "—"} · откуда: {SRC_NAME.get(w[2], w[2] or "—")}\n'
                     f'Устройство: {H(w[7] or "—")}' + (f' · IP {H(w[8])}' if w[8] else '') + '\n'
                     f'Первый вход: {time.strftime("%d.%m.%Y %H:%M", time.localtime(w[4] or 0))}\n'
                     f'Последний: {time.strftime("%d.%m.%Y %H:%M", time.localtime(w[5] or 0))} · входов: {w[6]}')
    else: lines.append('В кошельке Starlify этот адрес не открывали')
    if not w or w[0] != 'testnet':
        try:
            ton, jets, total = balance_of(raw)
            lines.append(f'Баланс: {fmt(ton)} TON' + ''.join(f', {fmt(a)} {H(s)}' for s, a, _ in jets[:3]) + f' · ${fmt(total, 2)}')
        except Exception: lines.append('Баланс: не удалось получить')
    lines.append('Telegram: ' + (', '.join(f'{H(o[2] or "—")}' + (f' @{H(o[1])}' if o[1] else '') + f' <code>{o[0]}</code>' for o in owners) or 'не связан'))
    lines.append('Статус: ' + (f'🚫 забанен' + (f' — {H(ban[0])}' if ban and ban[0] else '') if ban else '✅ активен'))
    kb = [[B('✅ Разбанить', f'ad:wunban:{fa}') if ban else B('🚫 Забанить кошелёк', f'ad:wban:{fa}')]]
    if w: kb.append([B('📜 История входов', f'ad:lg:{fa}:0')])
    kb.append([{'text': '🔍 Tonviewer', 'url': f'https://tonviewer.com/{fa}'}])
    kb += [[B(f'👤 {(o[2] or str(o[0]))[:20]}', f'ad:u:{o[0]}')] for o in owners[:3]]
    kb.append([B('‹ Кошельки', 'ad:wl:0'), B('‹ Админка', 'ad:home')])
    return '\n'.join(lines), kb

def adm_logins(raw, page):
    fa = friendly(raw)
    total = db.one('SELECT count(*) FROM logins WHERE raw=?', (raw,))[0]
    rows = db.run('SELECT at, device, ip, src, bal FROM logins WHERE raw=? ORDER BY id DESC LIMIT ? OFFSET ?', (raw, PAGE, page * PAGE), fetch=True)
    lines = [f'📜 <b>История входов</b>\n<code>{short(fa)}</code> · всего {total}\n']
    for at, dev, ip, src, bal in rows:
        lines.append(f'• {time.strftime("%d.%m.%Y %H:%M", time.localtime(at or 0))} · {H(dev or "—")} · {SRC_NAME.get(src, src or "—")}'
                     + (f' · {fmt(bal)} TON' if bal is not None else '') + (f'\n  IP {H(ip)}' if ip else ''))
    nav = []
    if page > 0: nav.append(B('‹', f'ad:lg:{fa}:{page - 1}'))
    if (page + 1) * PAGE < total: nav.append(B('›', f'ad:lg:{fa}:{page + 1}'))
    kb = ([nav] if nav else []) + [[B('‹ Кошелёк', f'ad:w:{fa}'), B('‹ Админка', 'ad:home')]]
    return ('\n'.join(lines) if rows else '📜 Входов пока нет'), kb

def ban_wallet(raw, reason=''):
    db.run('DELETE FROM banned_addrs WHERE raw=?', (raw,))
    db.run('INSERT INTO banned_addrs (raw, reason, at) VALUES (?,?,?)', (raw, reason or None, now()))

def who(r): return f'{H(r[2] or "—")}' + (f' @{H(r[1])}' if r[1] else '')

def adm_users(page):
    total = db.one('SELECT count(*) FROM users')[0]
    rows = db.run('SELECT tg_id, username, first_name, banned FROM users ORDER BY joined DESC LIMIT ? OFFSET ?', (PAGE, page * PAGE), fetch=True)
    kb = [[B(('🚫 ' if r[3] else '') + (r[2] or str(r[0]))[:20] + (f' @{r[1]}' if r[1] else ''), f'ad:u:{r[0]}')] for r in rows]
    nav = []
    if page > 0: nav.append(B('‹', f'ad:users:{page - 1}'))
    if (page + 1) * PAGE < total: nav.append(B('›', f'ad:users:{page + 1}'))
    if nav: kb.append(nav)
    kb.append([B('‹ Админка', 'ad:home')])
    return f'👥 <b>Пользователи</b> · {total}\nСтраница {page + 1} из {max(1, -(-total // PAGE))}', kb

def adm_card(tg_id):
    r = find_user(str(tg_id))
    if not r: return 'Пользователь не найден', [[B('‹ Админка', 'ad:home')]]
    tgid, username, first_name, banned, reason, joined, last_seen = r
    a = user_addrs(tgid); s = settings(tgid)
    seen = {x for _, x in a}
    a = a + [(None, w[0]) for w in db.run('SELECT raw FROM wallets WHERE tg_id=?', (tgid,), fetch=True) if w[0] not in seen]
    text = (f'👤 <b>{H(first_name or "—")}</b>' + (f' @{H(username)}' if username else '') + f'\nid: <code>{tgid}</code>\n'
            f'С нами с {time.strftime("%d.%m.%Y", time.localtime(joined or 0))} · был {time.strftime("%d.%m %H:%M", time.localtime(last_seen or 0))}\n'
            f'Статус: {"🚫 забанен" + (" — " + H(reason) if reason else "") if banned else "✅ активен"}\n'
            f'Уведомления: {"вкл" if s["notify"] else "выкл"}\n\n<b>Адреса</b>\n' + ('\n'.join(f'<code>{friendly(x)}</code>' for _, x in a) or '—'))
    kb = [[B('✅ Разбанить', f'ad:unban:{tgid}') if banned else B('🚫 Забанить', f'ad:ban:{tgid}'), B('✉️ Написать', f'ad:msg:{tgid}')],
          *[[B(f'💼 {short(friendly(x))}', f'ad:w:{friendly(x)}')] for _, x in a[:5]],
          [B('‹ Пользователи', 'ad:users:0')]]
    return text, kb

def adm_banned():
    rows = db.run('SELECT tg_id, username, first_name, ban_reason FROM users WHERE banned=1 ORDER BY last_seen DESC LIMIT 20', fetch=True)
    ad = db.run('SELECT raw, reason FROM banned_addrs ORDER BY at DESC LIMIT 20', fetch=True)
    text = '🚫 <b>Забаненные</b>\n\n' + ('\n'.join(f'• {who(r)} <code>{r[0]}</code>' + (f' — {H(r[3])}' if r[3] else '') for r in rows) or 'Никого') \
           + '\n\n<b>Заблокированные адреса</b>\n' + ('\n'.join(f'• <code>{short(friendly(r[0]))}</code>' + (f' — {H(r[1])}' if r[1] else '') for r in ad) or '—') \
           + '\n\nЗаблокировать адрес: /banaddr адрес причина'
    kb = [[B(f'✅ {(r[2] or str(r[0]))[:18]}', f'ad:unban:{r[0]}')] for r in rows[:10]] \
         + [[B(f'💼 {short(friendly(r[0]))}', f'ad:w:{friendly(r[0])}')] for r in ad[:10]] + [[B('‹ Админка', 'ad:home')]]
    return text, kb

def do_ban(admin_chat, tg_id, reason=''):
    db.run('UPDATE users SET banned=1, ban_reason=? WHERE tg_id=?', (reason or None, tg_id))
    send(tg_id, '⛔ Доступ к боту ограничен.' + (f'\nПричина: {H(reason)}' if reason else ''))

def do_unban(tg_id):
    db.run('UPDATE users SET banned=0, ban_reason=NULL WHERE tg_id=?', (tg_id,))
    send(tg_id, '✅ Доступ к боту восстановлен', [[WALLET]])

def admin_callback(chat, mid, u, data):
    parts = data.split(':')
    if data == 'ad:home': t, kb = adm_home()
    elif data == 'ad:stats': t, kb = adm_stats()
    elif parts[1] == 'users': t, kb = adm_users(int(parts[2]))
    elif parts[1] == 'u': t, kb = adm_card(int(parts[2]))
    elif data == 'ad:banned': t, kb = adm_banned()
    elif parts[1] == 'wl': t, kb = adm_wallets(int(parts[2]))
    elif parts[1] == 'lg':
        raw = parse_address(parts[2])
        t, kb = adm_logins(raw, int(parts[3])) if raw else ('Неверный адрес', [[B('‹ Админка', 'ad:home')]])
    elif parts[1] in ('w', 'wban', 'wbanok', 'wunban'):
        raw = parse_address(parts[2])
        if not raw: t, kb = 'Неверный адрес', [[B('‹ Админка', 'ad:home')]]
        elif parts[1] == 'w': t, kb = adm_wallet(raw)
        elif parts[1] == 'wban':
            pending[chat] = {'t': 'wreason', 'raw': raw}
            t, kb = f'Бан кошелька <code>{friendly(raw)}</code>\n\nНапиши причину одним сообщением или нажми «Без причины»', \
                    [[B('Без причины', f'ad:wbanok:{parts[2]}'), B('Отмена', f'ad:w:{parts[2]}')]]
        elif parts[1] == 'wbanok': pending.pop(chat, None); ban_wallet(raw); t, kb = adm_wallet(raw)
        else: db.run('DELETE FROM banned_addrs WHERE raw=?', (raw,)); t, kb = adm_wallet(raw)
    elif parts[1] == 'ban':
        pending[chat] = {'t': 'reason', 'target': int(parts[2])}
        t, kb = 'Напиши причину бана одним сообщением или нажми «Без причины»', [[B('Без причины', f'ad:banok:{parts[2]}'), B('Отмена', f'ad:u:{parts[2]}')]]
    elif parts[1] == 'banok':
        pending.pop(chat, None); do_ban(chat, int(parts[2])); t, kb = adm_card(int(parts[2]))
    elif parts[1] == 'unban': do_unban(int(parts[2])); t, kb = adm_card(int(parts[2]))
    elif parts[1] == 'msg':
        pending[chat] = {'t': 'msg', 'target': int(parts[2])}
        t, kb = 'Напиши сообщение для пользователя. Оно придёт от имени бота', [[B('Отмена', f'ad:u:{parts[2]}')]]
    elif parts[1] == 'reply':
        pending[chat] = {'t': 'adreply', 'target': int(parts[2])}
        t, kb = 'Напиши ответ — он уйдёт пользователю от имени разработчика', [[B('Отмена', f'ad:u:{parts[2]}')]]
    elif data == 'ad:find':
        pending[chat] = {'t': 'find'}; t, kb = 'Пришли @логин, id или адрес кошелька', [[B('Отмена', 'ad:home')]]
    elif data == 'ad:bc':
        pending[chat] = {'t': 'bc'}; t, kb = 'Пришли текст рассылки одним сообщением. Можно с эмодзи и переносами строк', [[B('Отмена', 'ad:home')]]
    elif data == 'ad:bc_go':
        st = pending.pop(chat, None)
        if not st or not st.get('text'): t, kb = 'Нет текста рассылки', [[B('‹ Админка', 'ad:home')]]
        else:
            threading.Thread(target=do_broadcast, args=(chat, st['text'], st.get('btn')), daemon=True).start()
            t, kb = '📣 Рассылка запущена, пришлю отчёт', [[B('‹ Админка', 'ad:home')]]
    elif data == 'ad:bc_btn':
        st = pending.get(chat) or {}; st['btn'] = not st.get('btn'); pending[chat] = st; return admin_bc_preview(chat, mid, st)
    elif data == 'ad:bc_no': pending.pop(chat, None); t, kb = adm_home()
    else: t, kb = adm_home()
    show(chat, mid, t, kb)

def admin_bc_preview(chat, mid, st):
    n = db.one('SELECT count(*) FROM users WHERE banned=0')[0]
    t = f'📣 <b>Предпросмотр</b> · получателей: {n}\n\n{H(st["text"])}' + ('\n\n[кнопка «Открыть кошелёк»]' if st.get('btn') else '')
    kb = [[B('✅ Отправить всем', 'ad:bc_go')], [B(('✓ ' if st.get('btn') else '') + 'Кнопка «Открыть кошелёк»', 'ad:bc_btn')], [B('Отмена', 'ad:bc_no')]]
    show(chat, mid, t, kb)

def admin_input(chat, u, st, text):
    if st['t'] == 'bc':
        st['text'] = text; pending[chat] = st; return admin_bc_preview(chat, None, st)
    pending.pop(chat, None)
    if st['t'] == 'msg':
        r = send(st['target'], f'✉️ <b>Сообщение от Starlify</b>\n\n{H(text)}')
        t, kb = adm_card(st['target'])
        return send(chat, ('✅ Отправлено\n\n' if r.get('ok') else '⚠️ Не доставлено (пользователь заблокировал бота?)\n\n') + t, kb)
    if st['t'] == 'adreply':
        r = send(st['target'], f'✉️ <b>Ответ разработчика</b>\n\n{H(text)}')
        return send(chat, '✅ Ответ отправлен' if r.get('ok') else '⚠️ Не доставлено (пользователь остановил бота?)')
    if st['t'] == 'wreason':
        ban_wallet(st['raw'], text.strip()); t, kb = adm_wallet(st['raw']); return send(chat, t, kb)
    if st['t'] == 'reason':
        do_ban(chat, st['target'], text.strip()); t, kb = adm_card(st['target']); return send(chat, t, kb)
    if st['t'] == 'find':
        raw = parse_address(text)
        if raw: t, kb = adm_wallet(raw); return send(chat, t, kb)
        r = find_user(text)
        if not r: return send(chat, 'Не нашёл. Пришли @логин, id или адрес', [[B('🔎 Ещё раз', 'ad:find'), B('‹ Админка', 'ad:home')]])
        t, kb = adm_card(r[0]); return send(chat, t, kb)

def admin_command(chat, u, text):
    cmd, _, arg = text.partition(' ')
    if cmd == '/broadcast':
        pending[chat] = {'t': 'bc'}; return send(chat, 'Пришли текст рассылки одним сообщением', [[B('Отмена', 'ad:home')]])
    if cmd in ('/ban', '/unban', '/user'):
        who_, _, reason = arg.strip().partition(' ')
        r = find_user(who_)
        if not r: return send(chat, 'Не нашёл. Нужен @логин или id')
        if cmd == '/ban': do_ban(chat, r[0], reason.strip())
        elif cmd == '/unban': do_unban(r[0])
        t, kb = adm_card(r[0]); return send(chat, t, kb)
    if cmd in ('/banaddr', '/unbanaddr'):
        a, _, reason = arg.strip().partition(' ')
        raw = parse_address(a)
        if not raw: return send(chat, 'Неверный адрес')
        db.run('DELETE FROM banned_addrs WHERE raw=?', (raw,))
        if cmd == '/banaddr':
            db.run('INSERT INTO banned_addrs (raw, reason, at) VALUES (?,?,?)', (raw, reason.strip(), now()))
            return send(chat, f'🚫 Адрес заблокирован в кошельке\n<code>{friendly(raw)}</code>')
        return send(chat, f'✅ Адрес разблокирован\n<code>{friendly(raw)}</code>')

def do_broadcast(admin_chat, text, btn):
    ids = [r[0] for r in db.run('SELECT tg_id FROM users WHERE banned=0', fetch=True)]
    ok = 0
    for i in ids:
        if send(i, H(text), [[WALLET]] if btn else None).get('ok'): ok += 1
        time.sleep(0.05)
    send(admin_chat, f'📣 Рассылка завершена: доставлено {ok} из {len(ids)}', [[B('‹ Админка', 'ad:home')]])

# ================================================================ наблюдение за кошельками
def is_banned_raw(raw):
    if db.one('SELECT raw FROM banned_addrs WHERE raw=?', (raw,)): return True
    return bool(db.one('SELECT a.raw FROM addrs a JOIN users u ON u.tg_id=a.tg_id WHERE a.raw=? AND u.banned=1', (raw,)))

def notification_text(item, raw):
    head = ('⚠️ <b>Похоже на скам</b> — не переходи по ссылкам из комментария\n' if item['scam'] else '')
    return (head + f'💎 <b>+{fmt(item["amount"])} {H(item["sym"])}</b> {usd(item["usd"])}\n'
            f'от {H(short(item["from"]))}\n' + (f'💬 «{H(item["comment"][:200])}»\n' if item['comment'] else '') +
            f'\nКошелёк: <code>{short(friendly(raw))}</code>')

def send_receipt(tg_id, text, kb, item, raw, event):
    """Исходящий перевод с квитанцией. Комиссия сервиса и любые сбои — обычным сообщением."""
    try:
        if item['to_raw'] != parse_address(pay.FEE_WALLET):
            png = receipts.png(f'{fmt(item["amount"])} {gram(item["sym"])}',
                               [('Отправитель', friendly(raw)), ('Получатель', friendly(item['to_raw']) if item['to_raw'] else item['to']),
                                ('Комментарий', item['comment'][:200]), ('Транзакция', event['event_id'])],
                               int(event.get('timestamp') or now()))
            if png:
                r = send_photo(tg_id, png, text, kb)
                if r.get('ok'): return r
    except Exception as e: log('receipt error', repr(e))
    return send(tg_id, text, kb)

def check_address(raw):
    rows = db.run('SELECT a.tg_id, a.last_lt, u.notify, u.scam_alerts, u.min_ton FROM addrs a JOIN users u ON u.tg_id=a.tg_id '
                  'WHERE a.raw=? AND u.banned=0', (raw,), fetch=True)
    if not rows: return 0
    since = min(r[1] for r in rows)
    evs = tonapi(f'/v2/accounts/{raw}/events?limit=20').get('events', [])
    new = sorted([e for e in evs if int(e['lt']) > since and not e.get('in_progress')], key=lambda e: int(e['lt']))
    sent = 0
    for e in new:
        for item in outgoing_from_event(e, raw):
            text = (f'🔺 <b>−{fmt(item["amount"])} {H(item["sym"])}</b>\nОтправлено с твоего кошелька\nкому {H(short(item["to"]))}\n'
                    f'\nКошелёк: <code>{short(friendly(raw))}</code>\nЕсли это не ты, срочно переведи деньги на новый кошелёк')
            for row in rows:
                tg_id, last, notify = row[:3]
                on = db.one('SELECT out_alerts FROM users WHERE tg_id=?', (tg_id,))[0] != 0
                if int(e['lt']) <= last or not notify or not on or e.get('is_scam'): continue
                kb = [[{'text': '🔍 Транзакция', 'url': f'https://tonviewer.com/transaction/{e["event_id"]}'}]]
                if send_receipt(tg_id, text, kb, item, raw, e).get('ok'): sent += 1
        for item in incoming_from_event(e, raw):
            kb = [[WALLET], [{'text': '🔍 Транзакция', 'url': f'https://tonviewer.com/transaction/{e["event_id"]}'}]]
            for tg_id, last, notify, scam_ok, min_ton in rows:
                if int(e['lt']) <= last or not notify: continue
                if item['scam'] and not scam_ok: continue
                if item['ton'] and item['amount'] < float(min_ton or 0): continue
                if send(tg_id, notification_text(item, raw), kb).get('ok'): sent += 1
    if new:
        top = max(int(e['lt']) for e in new)
        db.run('UPDATE addrs SET last_lt=? WHERE raw=? AND last_lt<?', (top, raw, top))
    if sent: bump_notifications(sent)
    return sent

def watcher():
    while True:
        try:
            for (raw,) in db.run('SELECT DISTINCT a.raw FROM addrs a JOIN users u ON u.tg_id=a.tg_id WHERE u.banned=0', fetch=True):
                try: check_address(raw)
                except Exception as e: log('watch error', short(raw), e)
            for raw in webpush.addresses():
                try: webpush.check(raw)
                except Exception as e: log('push watch error', short(raw), e)
        except Exception as e: log('watcher loop error', e)
        try: check_alerts()
        except Exception as e: log('alerts error', e)
        time.sleep(15)

def keepalive():
    while PUBLIC_URL:
        time.sleep(600)
        try: requests.get(PUBLIC_URL + '/health', timeout=20)
        except Exception: pass

# ================================================================ HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code); self.send_header('Content-Type', 'application/json')
        origin = self.headers.get('Origin', '')
        if origin in ALLOWED_ORIGINS: self.send_header('Access-Control-Allow-Origin', origin)
        self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if pay.handle(self, False): return
        u = urlparse(self.path)
        if u.path == '/health': return self._json(200, {'ok': True, 'token': bool(TOKEN), 'db': 'postgres' if db.pg else 'sqlite'})
        if u.path == '/api/push/key': return self._json(200, {'key': webpush.PUB if webpush.enabled() else ''})
        if u.path == '/api/check':
            raw = parse_address((parse_qs(u.query).get('a') or [''])[0])
            if not raw: return self._json(400, {'error': 'bad address'})
            return self._json(200, {'banned': is_banned_raw(raw)})
        self._json(404, {'error': 'not found'})
    def do_POST(self):
        if pay.handle(self, True): return
        if self.path in ('/api/push/sub', '/api/push/unsub'):
            n = min(int(self.headers.get('Content-Length', '0')), 4096)
            try: d = json.loads(self.rfile.read(n) or b'{}')
            except Exception: d = {}
            code, obj = (webpush.subscribe if self.path.endswith('/sub') else webpush.unsubscribe)(d)
            return self._json(code, obj)
        if self.path == '/api/check':
            # кошелёк отмечается при открытии: {a, net, ver, src, dev, bal, init}; body text/plain, чтобы обойтись без preflight
            n = min(int(self.headers.get('Content-Length', '0')), 8192)
            try: d = json.loads(self.rfile.read(n) or b'{}')
            except Exception: d = {}
            raw = parse_address(str(d.get('a', '')))
            if not raw: return self._json(400, {'error': 'bad address'})
            net = 'testnet' if d.get('net') == 'testnet' else 'mainnet'
            ip = (self.headers.get('X-Forwarded-For', '') or self.client_address[0]).split(',')[-1].strip()[:45]   # последний адрес добавил прокси, первый может подделать клиент
            bal = d.get('bal'); bal = round(float(bal), 9) if isinstance(bal, (int, float)) else None
            tg_user = tg_user_from_init(str(d.get('init', ''))[:4096])
            try:
                wallet_seen(raw, net, str(d.get('ver', ''))[:8], str(d.get('src', 'web'))[:8],
                            tg_user, str(d.get('dev', ''))[:48], ip, bal)
                if tg_user and tg_user.get('id'):
                    threading.Thread(target=enter, args=(int(tg_user['id']), raw, net == 'mainnet'), daemon=True).start()
            except Exception as e: log('wallet_seen error', repr(e))
            return self._json(200, {'banned': is_banned_raw(raw)})
        if not TOKEN or self.path != f'/tg/{WEBHOOK_SECRET}' or self.headers.get('X-Telegram-Bot-Api-Secret-Token') != WEBHOOK_SECRET:
            return self._json(403, {'error': 'forbidden'})
        n = int(self.headers.get('Content-Length', '0'))
        try: upd = json.loads(self.rfile.read(n) or b'{}')
        except Exception: upd = {}
        self._json(200, {'ok': True})
        try:
            if 'message' in upd: on_message(upd['message'])
            elif 'callback_query' in upd: on_callback(upd['callback_query'])
            elif 'pre_checkout_query' in upd: gifts.pre_checkout(upd['pre_checkout_query'])
        except Exception as e: log('update error', repr(e))

def setup_telegram():
    r = tg('setWebhook', url=f'{PUBLIC_URL}/tg/{WEBHOOK_SECRET}', secret_token=WEBHOOK_SECRET, allowed_updates=['message', 'callback_query', 'pre_checkout_query'])
    log('webhook:', r.get('ok'), r.get('description', ''))
    tg('setChatMenuButton', menu_button={'type': 'web_app', 'text': 'Кошелёк', 'web_app': {'url': WALLET_URL}})
    tg('setMyCommands', commands=[{'command': 'start', 'description': 'Меню'}, {'command': 'app', 'description': 'Подключить приложение'}, {'command': 'balance', 'description': 'Баланс'},
                                  {'command': 'price', 'description': 'Курс GRAM'}, {'command': 'list', 'description': 'Мои адреса'},
                                  {'command': 'download', 'description': 'Скачать кошелёк'},
                                  {'command': 'history', 'description': 'История операций'},
                                  {'command': 'receive', 'description': 'QR-код и адрес'},
                                  {'command': 'alert', 'description': 'Сигнал о цене GRAM'},
                                  {'command': 'pay', 'description': 'Приём платежей и API'},
                                  {'command': 'check', 'description': 'Чеки: отправить GRAM ссылкой'},
                                  {'command': 'help', 'description': 'Помощь'}])
    tg('setMyDescription', description='Официальный бот Starlify Wallet: TON-кошелёк в Telegram, уведомления о поступлениях, курс TON и ссылки на приложения.\n\nСайт: starlify.xyz')
    tg('setMyShortDescription', short_description='TON-кошелёк и уведомления о поступлениях')

def main():
    global db
    db = DB()
    pay.init(sys.modules[__name__])
    applink.init()
    gifts.init(sys.modules[__name__])
    webpush.setup(db, tonapi, incoming_from_event, fmt, parse_address, log)
    bind_admins()
    log('db:', 'postgres' if db.pg else 'sqlite (временная, задай DATABASE_URL)', '| admins:', ', '.join(ADMINS) or '—')
    if TOKEN and PUBLIC_URL and not DRY_RUN: setup_telegram()
    elif not TOKEN: log('TELEGRAM_BOT_TOKEN не задан: бот ждёт токен (задай его в настройках Render)')
    if TOKEN:
        threading.Thread(target=watcher, daemon=True).start()
        threading.Thread(target=pay.watcher, daemon=True).start()
    threading.Thread(target=keepalive, daemon=True).start()
    log('http on', PORT)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()

if __name__ == '__main__':
    main()
