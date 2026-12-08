"""Starlify Pay: баланс проекта, копилка и вывод.

Один общий кошелёк сервиса (V4R2) для всех проектов, а сколько денег у каждого, считает база (таблица ledger).
Ключ кошелька выводится из PAY_MASTER_SEED и сети и нигде не хранится. Кто знает PAY_MASTER_SEED, тот
управляет всеми деньгами; без него их не достать. Сеть основная, PAY_BALANCE_NET=testnet включает тестовую.
Пополнение узнаётся по комментарию SPD-<номер проекта>.
"""
import base64, hashlib, hmac, os, re, secrets, threading
from decimal import Decimal, ROUND_DOWN

import requests

import pay, projects

SEED = os.environ.get('PAY_MASTER_SEED', '').strip()
NET = 'testnet' if os.environ.get('PAY_BALANCE_NET', '').strip().lower() == 'testnet' else 'mainnet'
TEST = NET == 'testnet'
NANO = 10 ** 9
MIN_WITHDRAW = NANO // 10          # 0.1 GRAM
FEE_PERCENT = 1                    # комиссия сервиса с вывода
GAS = 10_000_000                   # комиссия сети за вывод, списывается с проекта: 0.01 GRAM
# лимит меняется только на сервере: из Telegram его не поднять даже с угнанным аккаунтом
try: DAILY_LIMIT = max(0, int(float(os.environ.get('PAY_DAILY_LIMIT', '').strip() or 50) * NANO))
except ValueError: DAILY_LIMIT = 50 * NANO
TTL = 120                          # столько секунд сеть может принять подписанный вывод
WALLET_ID = 698983191
ACTS = ('bal', 'wd', 'wdok', 'jarin', 'jarout', 'mode', 'wds')
_lock = threading.Lock()
_drafts = {}                       # токен подтверждения -> черновик вывода

def enabled():
    return len(SEED) >= 32

def init():
    for col in ("mode TEXT DEFAULT 'wallet'", 'jar_test BIGINT DEFAULT 0', 'jar_main BIGINT DEFAULT 0'):
        try: pay.D.run(f'ALTER TABLE projects ADD COLUMN {col}')
        except Exception: pass
    pay.D.run("""CREATE TABLE IF NOT EXISTS withdrawals (id TEXT PRIMARY KEY, project TEXT, net TEXT, by_id BIGINT, dest TEXT,
                 amount BIGINT, fee BIGINT, seqno BIGINT, status TEXT, created BIGINT, valid_until BIGINT, active TEXT UNIQUE)""")
    # все движения денег проектов; ref не даёт зачесть одно и то же дважды
    pay.D.run('CREATE TABLE IF NOT EXISTS ledger (ref TEXT PRIMARY KEY, project TEXT, net TEXT, delta BIGINT, at BIGINT)')
    pay.D.run('CREATE TABLE IF NOT EXISTS pay_kv (k TEXT PRIMARY KEY, v BIGINT)')

# ---------------------------------------------------------------- общий кошелёк
def _signing_key():
    from nacl.signing import SigningKey
    if not enabled(): raise pay.PayError('Балансы выключены')
    return SigningKey(hmac.new(SEED.encode(), f'starlify-pay:pool:v1:{NET}'.encode(), hashlib.sha256).digest())

def _state_init(public_key):
    from pytoniq_core import Cell, begin_cell
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'wallet_v4r2.hex')) as f:
        code = Cell.one_from_boc(bytes.fromhex(f.read().strip()))
    data = begin_cell().store_uint(0, 32).store_uint(WALLET_ID, 32).store_bytes(public_key).store_bit(0).end_cell()
    return begin_cell().store_uint(0b00110, 5).store_ref(code).store_ref(data).end_cell()

def pool_address():
    return '0:' + _state_init(bytes(_signing_key().verify_key)).hash.hex()

def show_address(raw):
    """Адрес без отскока (UQ… / 0Q… в тестовой сети): на пустой кошелёк перевод не вернётся назад."""
    wc, _, h = raw.partition(':')
    body = bytes([0x51 | (0x80 if TEST else 0), int(wc) & 0xFF]) + bytes.fromhex(h)
    return base64.urlsafe_b64encode(body + pay.C._crc16(body)).decode()

def build(seqno, valid_until, transfers):
    """Подписанное внешнее сообщение. transfers: [(raw_адрес, нанотоны, комментарий)]"""
    from pytoniq_core import Address, begin_cell
    key = _signing_key()
    body = begin_cell().store_uint(WALLET_ID, 32).store_uint(valid_until, 32) \
        .store_uint(seqno, 32).store_uint(0, 8)
    for dest, amount, comment in transfers:
        note = begin_cell().store_uint(0, 32).store_bytes(comment.encode()).end_cell()
        message = (begin_cell().store_uint(0b0100, 4).store_uint(0, 2).store_address(Address(dest)).store_coins(amount)
                   .store_bit(0).store_coins(0).store_coins(0).store_uint(0, 64).store_uint(0, 32)
                   .store_bit(0).store_bit(1).store_ref(note).end_cell())
        body.store_uint(3, 8).store_ref(message)
    unsigned = body.end_cell()
    signature = key.sign(unsigned.hash).signature
    signed = begin_cell().store_bytes(signature).store_slice(unsigned.begin_parse()).end_cell()
    external = begin_cell().store_uint(0b10, 2).store_uint(0, 2).store_address(Address(pool_address())).store_coins(0)
    if seqno == 0:        # первый вывод одновременно разворачивает кошелёк
        external.store_bit(1).store_bit(1).store_ref(_state_init(bytes(key.verify_key)))
    else:
        external.store_bit(0)
    return external.store_bit(1).store_ref(signed).end_cell(), unsigned, signature

# ---------------------------------------------------------------- сеть
def _api(path):
    return pay.C.tonapi(path, True) if TEST else pay.C.tonapi(path)

def account(raw):
    """(баланс в нанотонах, seqno)"""
    a = _api(f'/v2/accounts/{raw}')
    seqno = int(_api(f'/v2/wallet/{raw}/seqno').get('seqno') or 0) if a.get('status') == 'active' else 0
    return int(a.get('balance') or 0), seqno

def broadcast(cell):
    host = 'https://testnet.tonapi.io' if TEST else 'https://tonapi.io'
    headers = {'Authorization': f'Bearer {pay.C.TONAPI_KEY}'} if pay.C.TONAPI_KEY else {}
    requests.post(host + '/v2/blockchain/message', json={'boc': base64.b64encode(cell.to_boc()).decode()},
                  headers=headers, timeout=20).raise_for_status()

# ---------------------------------------------------------------- деньги
def fmt(n): return pay.human(n, 9)

def parse_amount(text):
    try: d = Decimal(str(text).replace(',', '.').strip())
    except Exception: raise pay.PayError('Не понял сумму')
    if not d.is_finite() or d <= 0 or d > 10 ** 9: raise pay.PayError('Не понял сумму')
    return int(d.scaleb(9).to_integral_value(ROUND_DOWN))

def _jar_col(): return 'jar_test' if TEST else 'jar_main'
def jar(pid): return int(pay.D.one(f'SELECT COALESCE({_jar_col()},0) FROM projects WHERE id=?', (pid,))[0])
def total(pid): return int(pay.D.one('SELECT COALESCE(SUM(delta),0) FROM ledger WHERE project=? AND net=?', (pid, NET))[0])
def owed(): return int(pay.D.one('SELECT COALESCE(SUM(delta),0) FROM ledger WHERE net=?', (NET,))[0])
def available(pid): return total(pid) - jar(pid)
def pending(pid): return pay.D.one("SELECT id FROM withdrawals WHERE project=? AND net=? AND status='sent'", (pid, NET))
def deposit_comment(pid): return f'SPD-{pid}'

def credit(ref, pid, delta):
    """Записывает движение денег один раз. False — такое уже записано."""
    ref = f'{NET}:{ref}'
    if pay.D.one('SELECT 1 FROM ledger WHERE ref=?', (ref,)): return False
    try: pay.D.run('INSERT INTO ledger (ref, project, net, delta, at) VALUES (?,?,?,?,?)', (ref, pid, NET, int(delta), pay.C.now()))
    except Exception:
        if pay.D.one('SELECT 1 FROM ledger WHERE ref=?', (ref,)): return False
        raise
    return True

def move_jar(pid, amount, into):
    with _lock:
        have = jar(pid)
        if into:
            if amount > available(pid): raise pay.PayError(f'Свободно только {fmt(max(available(pid), 0))} GRAM')
        elif amount > have: raise pay.PayError(f'В копилке только {fmt(have)} GRAM')
        pay.D.run(f'UPDATE projects SET {_jar_col()}=? WHERE id=?', (have + amount if into else have - amount, pid))

# ---------------------------------------------------------------- пополнения
def bounced(event, wallet, sender):
    """Перевод отскочил назад тем же событием: денег на кошельке не осталось."""
    for a in event.get('actions', []):
        t = a.get('TonTransfer')
        if (t and str((t.get('sender') or {}).get('address', '')).lower() == wallet
                and str((t.get('recipient') or {}).get('address', '')).lower() == str(sender or '').lower()): return True
    return False

def incoming(event):
    """Переводы на общий кошелёк из события: [(номер_действия, сумма, комментарий, отправитель)]"""
    pool = pool_address(); out = []
    for i, a in enumerate(event.get('actions', [])):
        t = a.get('TonTransfer')
        if a.get('status') != 'ok' or not t or str((t.get('recipient') or {}).get('address', '')).lower() != pool: continue
        if str((t.get('sender') or {}).get('address', '')).lower() == pool: continue
        sender = (t.get('sender') or {}).get('address')
        if bounced(event, pool, sender): continue
        out.append((i, int(t.get('amount') or 0), str(t.get('comment') or '').strip(), sender))
    return out

def credit_deposit(event, only_project=None):
    """Зачисляет переводы из события. only_project — ручное зачисление админом, комментарий не нужен."""
    done = []
    for i, amount, comment, _ in incoming(event):
        m = re.fullmatch(r'SPD-([0-9a-f]{8})', comment, re.I)
        pid = only_project or (m.group(1).lower() if m else None)
        if comment.startswith('SP-'):        # оплата счёта зачисляется вместе со счётом
            inv = pay.get_invoice(comment[3:])
            if inv and inv['nofee'] and (inv['status'] == 'active' or inv['tx'] == event.get('event_id')): continue
        p = projects.get(pid) if pid else None
        if p and amount > 0 and credit(f'dep:{event.get("event_id")}:{i}', pid, amount):
            done.append((p, amount))
    return done

def scan():
    """Новые поступления на общий кошелёк, от последней просмотренной операции."""
    if not enabled(): return
    key = f'lt:{NET}'; row = pay.D.one('SELECT v FROM pay_kv WHERE k=?', (key,)); seen = int(row[0]) if row else 0
    events, before = [], ''
    for _ in range(20):
        page = _api(f'/v2/accounts/{pool_address()}/events?limit=100{before}').get('events', [])
        events += [e for e in page if int(e.get('lt') or 0) > seen]
        if len(page) < 100 or int(page[-1].get('lt') or 0) <= seen: break
        before = f'&before_lt={page[-1]["lt"]}'
    unfinished = [int(e.get('lt') or 0) for e in events if e.get('in_progress')]
    for event in reversed(events):
        if event.get('in_progress'): continue
        import checks
        checks.deposit(event)
        for p, amount in credit_deposit(event):
            pay.C.send(p['owner'], f'💰 Пополнение «{pay.H(p["name"])}»: {fmt(amount)} GRAM' + (' (тест)' if TEST else ''))
        for i, amount, comment, _ in incoming(event):      # деньги, которые никому не зачислились, не должны теряться молча
            inv = pay.get_invoice(comment[3:]) if comment.startswith('SP-') else None
            if inv and (inv['status'] == 'active' or inv['tx'] == event.get('event_id')): continue
            if amount >= NANO // 100 and not pay.D.one('SELECT 1 FROM ledger WHERE ref=?', (f'{NET}:dep:{event.get("event_id")}:{i}',)):
                _alert_admins(f'❓ Starlify Pay: перевод {fmt(amount)} GRAM не зачислен (комментарий «{pay.H(comment[:60])}»).\n'
                              f'Зачислить: <code>/spcredit {event.get("event_id")} номер_проекта</code>')
    done = [int(e.get('lt') or 0) for e in events if not e.get('in_progress')]
    newest = min(unfinished) - 1 if unfinished else max(done, default=seen)
    if newest > seen:
        if row: pay.D.run('UPDATE pay_kv SET v=? WHERE k=?', (newest, key))
        else: pay.D.run('INSERT INTO pay_kv (k, v) VALUES (?,?)', (key, newest))

# ---------------------------------------------------------------- вывод
def quote(pid, amount):
    """Проверяет сумму и возвращает (сумма, получит, комиссия). amount=None — вывести всё свободное."""
    free = available(pid) - GAS
    amount = free if amount is None else amount
    if amount < MIN_WITHDRAW: raise pay.PayError(f'Минимальный вывод {fmt(MIN_WITHDRAW)} GRAM, доступно {fmt(max(free, 0))}')
    if amount > free: raise pay.PayError(f'Доступно {fmt(max(free, 0))} GRAM (с учётом комиссии сети {fmt(GAS)})')
    check_limit(pid, amount)
    p = None if pid.startswith('chk:') else projects.get(pid)
    fee = 0 if p and pay.fee_free(p['owner']) else amount * FEE_PERCENT // 100
    return amount, amount - fee, fee

def spent_today(pid):
    """Всё, что проект вывел или выводит за последние 24 часа. Неудачные выводы не считаются."""
    return int(pay.D.one("SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE project=? AND net=? AND status!='failed' AND created>?",
                         (pid, NET, pay.C.now() - 86400))[0])

def check_limit(pid, amount):
    left = DAILY_LIMIT - spent_today(pid)
    if amount > left: raise pay.PayError(f'Дневной лимит вывода {fmt(DAILY_LIMIT)} GRAM, сегодня можно ещё {fmt(max(left, 0))}')

def _cancel(wid, pid, amount):
    credit(f'refund:{wid}', pid, amount + GAS)
    pay.D.run("UPDATE withdrawals SET status='failed', active=NULL WHERE id=?", (wid,))

def _alert_admins(text):
    for tg_id in pay.C.admin_ids(): pay.C.send(tg_id, text)

BUSY = 'Сейчас обрабатывается другой вывод, попробуй через пару минут'

def ensure_free():
    if pay.D.one('SELECT 1 FROM withdrawals WHERE active=?', (f'pool:{NET}',)): raise pay.PayError(BUSY)

def prepare(pid, by_id, dest, amount, net_amount, fee):
    """Списывает деньги и подписывает перевод. Вызывать только под _lock. Возвращает (номер, сообщение)."""
    wid = secrets.token_hex(8); until = pay.C.now() + TTL
    try:      # уникальное поле active: кошелёк один, поэтому и вывод в каждый момент один
        pay.D.run('INSERT INTO withdrawals (id, project, net, by_id, dest, amount, fee, seqno, status, created, valid_until, active) '
                  "VALUES (?,?,?,?,?,?,?,?,'sent',?,?,?)", (wid, pid, NET, by_id, dest, amount, fee, -1, pay.C.now(), until, f'pool:{NET}'))
    except Exception:
        raise pay.PayError(BUSY)
    try:
        credit(f'wd:{wid}', pid, -(amount + GAS))          # сначала списываем, потом отправляем
        # у чеков нет проекта, а значит и копилки
        if (total(pid) if pid.startswith('chk:') else available(pid)) < 0: raise pay.PayError('Недостаточно денег на балансе')
        chain, seqno = account(pool_address())
        if chain < owed() + amount + GAS:                  # на кошельке меньше, чем должны всем
            _alert_admins(f'🚨 Starlify Pay: на общем кошельке {fmt(chain)} GRAM, а должны {fmt(owed() + amount + GAS)}. Вывод остановлен.')
            raise pay.PayError('Вывод временно недоступен, администратор уже уведомлён')
        parts = [(dest, net_amount, f'SPW-{wid}')]
        fee_raw = pay.C.parse_address(pay.FEE_WALLET)
        if fee and fee_raw: parts.append((fee_raw, fee, f'SPF-{wid}'))
        cell = build(seqno, until, parts)[0]
        pay.D.run('UPDATE withdrawals SET seqno=? WHERE id=?', (seqno, wid))
    except Exception:
        _cancel(wid, pid, amount); raise
    return wid, cell

def send_signed(wid, cell):
    try: broadcast(cell)
    # неизвестно, дошло ли сообщение: оставляем вывод ожидающим, check() разберётся по сети
    except Exception as e: pay.C.log('withdraw broadcast', wid, repr(e))

def withdraw(pid, by_id, dest, amount):
    with _lock:
        p = projects.get(pid)
        if projects.role(p, by_id) not in ('owner', 'admin'): raise pay.PayError('Нет прав на вывод')
        owner = pay.C.db.one('SELECT banned FROM users WHERE tg_id=?', (p['owner'],))
        if (owner and owner[0]) or pay.C.is_banned_raw(dest): raise pay.PayError('Вывод заблокирован')
        if dest == pool_address(): raise pay.PayError('Это адрес самого сервиса')
        ensure_free()
        amount, net_amount, fee = quote(pid, amount)
        wid, cell = prepare(pid, by_id, dest, amount, net_amount, fee)
    send_signed(wid, cell)
    # владелец и админы сервиса узнают о выводе сразу, а не после подтверждения сети
    note = (f'🔔 Запрошен вывод{" (тест)" if TEST else ""}\n«{pay.H(p["name"])}»: {fmt(amount)} GRAM\nНа адрес <code>{show_address(dest)}</code>\n'
            f'Запросил: {pay.H(pay.seller_name(by_id) or str(by_id))}\nЕсли это не ты, сразу заверши чужие сеансы Telegram.')
    try:
        for who in {p['owner'], *pay.C.admin_ids()}: pay.C.send(who, note)
    except Exception as e: pay.C.log('withdraw notify', wid, repr(e))
    return wid

def check():
    """Подтверждает выводы по блокчейну. Сам ничего повторно не отправляет."""
    if not enabled(): return
    rows = pay.D.run("SELECT id, project, by_id, dest, amount, seqno, valid_until FROM withdrawals WHERE status='sent' AND net=?", (NET,), fetch=True)
    for wid, pid, by_id, dest, amount, seqno, until in rows:
        if seqno < 0:                 # бот остановился до отправки: в сеть ничего не ушло
            if pay.C.now() <= until: continue
            credit(f'wd:{wid}', pid, -(amount + GAS)); _cancel(wid, pid, amount); continue
        try:
            events = _api(f'/v2/accounts/{pool_address()}/events?limit=100').get('events', [])
            current = account(pool_address())[1]
        except Exception as e:
            pay.C.log('withdraw check', wid, repr(e)); continue
        sent = any(a.get('status') == 'ok' and (t := a.get('TonTransfer')) and str(t.get('comment') or '') == f'SPW-{wid}'
                   and str((t.get('recipient') or {}).get('address', '')).lower() == dest
                   for ev in events if not ev.get('in_progress') for a in ev.get('actions', []))
        status = 'done'
        if sent:
            pay.D.run("UPDATE withdrawals SET status='done', active=NULL WHERE id=?", (wid,)); note = '✅ Вывод выполнен'
        elif current <= seqno and pay.C.now() > until + 180:
            _cancel(wid, pid, amount); status = 'failed'; note = '✖️ Сеть не приняла вывод, деньги вернулись на баланс. Попробуй ещё раз'
        elif current > seqno and pay.C.now() > until + 600:
            pay.D.run("UPDATE withdrawals SET status='check', active=NULL WHERE id=?", (wid,)); status = 'check'
            note = '⚠️ Не вижу перевод. Деньги пока списаны, администратор проверит вручную'
            _alert_admins(f'🚨 Starlify Pay: проверь вывод {wid}, проект {pid}, {fmt(amount)} GRAM на {show_address(dest)}')
        else: continue
        if pid.startswith('chk:'):
            import checks
            checks.finished(pid[4:], by_id, amount, status); continue
        p = projects.get(pid)
        for who in {by_id, p['owner']}:     # владелец узнаёт о каждом выводе
            pay.C.send(who, f'{note}\n«{pay.H(p["name"])}»: {fmt(amount)} GRAM' + (' (тест)' if TEST else '')
                       + f'\nНа адрес <code>{show_address(dest)}</code>' + (f'\nЗапросил: {pay.H(pay.seller_name(by_id))}' if who != by_id else ''))

# ---------------------------------------------------------------- экраны бота
def _b(text, data): return pay.C.B(text, data)
def _back(pid): return [[_b('‹ К балансу', f'p:j:bal:{pid}')]]
def _mode(pid): return pay.D.one("SELECT COALESCE(mode,'wallet') FROM projects WHERE id=?", (pid,))[0]

def scr_balance(u, p):
    pid = p['id']; r = projects.role(p, u['id'])
    if not enabled():
        return '<b>Баланс проекта</b>\n\nПока выключен.', [[_b('‹ К проекту', f'p:j:o:{pid}')]]
    saved = jar(pid)
    text = (f'<b>Баланс «{pay.H(p["name"])}»</b>' + ('\n🧪 Тестовая сеть: монеты ничего не стоят, бесплатно в @testgiver_ton_bot' if TEST else '')
            + f'\n\nДоступно: <b>{fmt(max(total(pid) - saved, 0))} GRAM</b>\nВ копилке: {fmt(saved)} GRAM'
            + (f'\n⏳ Вывод обрабатывается' if pending(pid) else '')
            + f'\n\nПополнить — отправь GRAM на адрес сервиса:\n<code>{show_address(pool_address())}</code>'
            + f'\nс комментарием (обязательно):\n<code>{deposit_comment(pid)}</code>'
            + f'\n\nОплаты по счетам идут: {"на этот баланс (без комиссии)" if _mode(pid) == "balance" else "на кошелёк проекта"}'
            + f'\nВывод от {fmt(MIN_WITHDRAW)} GRAM, комиссия сервиса {FEE_PERCENT}% и комиссия сети {fmt(GAS)}.\nДеньги на балансе хранит сервис.')
    kb = []
    if r in ('owner', 'admin'): kb.append([_b('➖ Вывести', f'p:j:wd:{pid}'), _b('🐷 В копилку', f'p:j:jarin:{pid}')])
    if r == 'owner':
        kb.append([_b('🐷 Из копилки', f'p:j:jarout:{pid}')])
        kb.append([_b('Принимать на кошелёк' if _mode(pid) == 'balance' else 'Принимать на баланс', f'p:j:mode:{pid}')])
    kb.append([_b('📜 Выводы', f'p:j:wds:{pid}'), _b('🔄 Обновить', f'p:j:bal:{pid}')])
    return text, kb + [[_b('‹ К проекту', f'p:j:o:{pid}')]]

def callback(u, chat, mid, act, p, parts):
    """Права уже проверены в projects.callback."""
    pid = p['id']; show = pay.C.show
    if act == 'bal' or not enabled(): return show(chat, mid, *scr_balance(u, p))
    def ask(kind, text):
        pay.C.pending[chat] = {'t': kind, 'j': pid}; return show(chat, mid, text, _back(pid))
    if act == 'wd': return ask('pay_jwd', 'Пришли адрес и сумму через пробел. Вместо суммы можно написать «все».\n<code>UQ… 0.5</code>')
    if act == 'jarin': return ask('pay_jjin', 'Сколько GRAM отложить в копилку?')
    if act == 'jarout': return ask('pay_jjout', 'Сколько GRAM достать из копилки?')
    if act == 'mode':
        pay.D.run('UPDATE projects SET mode=? WHERE id=?', ('wallet' if _mode(pid) == 'balance' else 'balance', pid))
        return show(chat, mid, *scr_balance(u, p))
    if act == 'wds':
        rows = pay.D.run('SELECT amount, status, by_id, dest FROM withdrawals WHERE project=? AND net=? ORDER BY created DESC LIMIT 10', (pid, NET), fetch=True)
        names = {'sent': '⏳', 'done': '✅', 'failed': '✖️', 'check': '⚠️'}
        lines = [f'{names.get(s, "")} {fmt(a)} GRAM → {pay.C.short(show_address(d))} · {pay.H(pay.seller_name(b))}' for a, s, b, d in rows]
        return show(chat, mid, '<b>Последние выводы</b>\n\n' + ('\n'.join(lines) or 'Пока пусто.'), _back(pid))
    if act == 'wdok':
        draft = _drafts.pop(parts[2] if len(parts) > 2 else '', None)     # подтверждение одноразовое
        if not draft or draft['pid'] != pid or draft['by'] != u['id'] or draft['until'] < pay.C.now():
            return show(chat, mid, 'Подтверждение устарело, начни вывод заново.', _back(pid))
        try: withdraw(pid, u['id'], draft['dest'], draft['amount'])
        except pay.PayError as e: return show(chat, mid, pay.H(str(e)), _back(pid))
        except Exception as e:
            pay.C.log('withdraw error', repr(e)); return show(chat, mid, 'Не получилось, деньги на балансе. Попробуй позже.', _back(pid))
        return show(chat, mid, '⏳ Вывод отправлен. Напишу, когда сеть подтвердит.', _back(pid))

def on_input(u, chat, kind, text, p):
    pid = p['id']; send = pay.C.send
    if not enabled(): return send(chat, *scr_balance(u, p))
    try:
        if kind in ('pay_jjin', 'pay_jjout'):
            move_jar(pid, parse_amount(text), kind == 'pay_jjin')
            return send(chat, *scr_balance(u, p))
        parts = text.split()
        dest = pay.C.parse_address(parts[0]) if len(parts) == 2 else None
        if not dest: raise pay.PayError('Нужны адрес и сумма через пробел')
        if dest == pool_address(): raise pay.PayError('Это адрес самого сервиса')
        amount, receive, fee = quote(pid, None if parts[1].lower() in ('все', 'всё', 'all') else parse_amount(parts[1]))
    except pay.PayError as e: return send(chat, pay.H(str(e)), _back(pid))
    except Exception as e:
        pay.C.log('balance error', repr(e)); return send(chat, 'Сеть не отвечает, попробуй через минуту.', _back(pid))
    return send(chat, *_confirm_screen(pid, u['id'], dest, amount, receive, fee))

def request_withdraw(pid, uid, dest, amount):
    """Из мини-аппа деньги не уходят сразу: подтверждение приходит кнопкой в чат с ботом (второй канал)."""
    if dest == pool_address(): raise pay.PayError('Это адрес самого сервиса')
    amount, receive, fee = quote(pid, amount)
    pay.C.send(uid, *_confirm_screen(pid, uid, dest, amount, receive, fee))

def _confirm_screen(pid, uid, dest, amount, receive, fee):
    for k in [k for k, v in _drafts.items() if v['until'] < pay.C.now()]: _drafts.pop(k, None)
    token = secrets.token_hex(6)
    _drafts[token] = {'pid': pid, 'by': uid, 'dest': dest, 'amount': amount, 'until': pay.C.now() + 600}
    return ( f'<b>Проверь вывод</b>' + (' (тест)' if TEST else '') + f'\n\nАдрес: <code>{show_address(dest)}</code>\n'
                f'Списываю: {fmt(amount)} GRAM\n' + (f'Комиссия сервиса {FEE_PERCENT}%: {fmt(fee)} GRAM\n' if fee else 'Без комиссии сервиса\n') + f'Придёт: <b>{fmt(receive)} GRAM</b>\n'
                f'Комиссия сети {fmt(GAS)} GRAM спишется отдельно.', [[_b('✅ Подтвердить', f'p:j:wdok:{pid}:{token}')]] + _back(pid))
