"""Starlify Pay: баланс проекта, копилка и вывод.

У каждого проекта свой кошелёк V4R2. Ключ выводится из PAY_MASTER_SEED, сети и номера проекта и нигде
не хранится. Кто знает PAY_MASTER_SEED, тот управляет всеми балансами; без него деньги не достать.
Пока PAY_BALANCE_NET не равен mainnet, всё работает только в тестовой сети.
"""
import base64, hashlib, hmac, os, secrets, threading
from decimal import Decimal, ROUND_DOWN

import requests

import pay, projects

SEED = os.environ.get('PAY_MASTER_SEED', '').strip()
NET = 'mainnet' if os.environ.get('PAY_BALANCE_NET', '').strip().lower() == 'mainnet' else 'testnet'
TEST = NET == 'testnet'
NANO = 10 ** 9
MIN_WITHDRAW = NANO // 10          # 0.1 GRAM
FEE_PERCENT = 1                    # комиссия сервиса с вывода
GAS = 15_000_000                   # запас на комиссию сети: 0.015 GRAM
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

# ---------------------------------------------------------------- кошелёк проекта
def _signing_key(pid):
    from nacl.signing import SigningKey
    if not enabled(): raise pay.PayError('Балансы выключены')
    return SigningKey(hmac.new(SEED.encode(), f'starlify-pay:v1:{NET}:{pid}'.encode(), hashlib.sha256).digest())

def _state_init(public_key):
    from pytoniq_core import Cell, begin_cell
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'wallet_v4r2.hex')) as f:
        code = Cell.one_from_boc(bytes.fromhex(f.read().strip()))
    data = begin_cell().store_uint(0, 32).store_uint(WALLET_ID, 32).store_bytes(public_key).store_bit(0).end_cell()
    return begin_cell().store_uint(0b00110, 5).store_ref(code).store_ref(data).end_cell()

def raw_address(pid):
    return '0:' + _state_init(bytes(_signing_key(pid).verify_key)).hash.hex()

def show_address(raw):
    """Адрес без отскока (UQ… / 0Q… в тестовой сети): на пустой кошелёк перевод не вернётся назад."""
    wc, _, h = raw.partition(':')
    body = bytes([0x51 | (0x80 if TEST else 0), int(wc) & 0xFF]) + bytes.fromhex(h)
    return base64.urlsafe_b64encode(body + pay.C._crc16(body)).decode()

def build(pid, seqno, valid_until, transfers):
    """Подписанное внешнее сообщение. transfers: [(raw_адрес, нанотоны, комментарий)]"""
    from pytoniq_core import Address, begin_cell
    key = _signing_key(pid)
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
    external = begin_cell().store_uint(0b10, 2).store_uint(0, 2).store_address(Address(raw_address(pid))).store_coins(0)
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
def pending(pid): return pay.D.one('SELECT id FROM withdrawals WHERE active=?', (f'{pid}:{NET}',))

def move_jar(pid, amount, into):
    with _lock:
        if pending(pid): raise pay.PayError('Дождись завершения вывода')
        have = jar(pid)
        if into:
            free = account(raw_address(pid))[0] - have
            if amount > free: raise pay.PayError(f'Свободно только {fmt(max(free, 0))} GRAM')
        elif amount > have: raise pay.PayError(f'В копилке только {fmt(have)} GRAM')
        pay.D.run(f'UPDATE projects SET {_jar_col()}=? WHERE id=?', (have + amount if into else have - amount, pid))

def quote(pid, amount):
    """Проверяет сумму и возвращает (получит, комиссия). amount=None — вывести всё свободное."""
    free = account(raw_address(pid))[0] - jar(pid) - GAS
    amount = free if amount is None else amount
    if amount < MIN_WITHDRAW: raise pay.PayError(f'Минимальный вывод {fmt(MIN_WITHDRAW)} GRAM, доступно {fmt(max(free, 0))}')
    if amount > free: raise pay.PayError(f'Доступно {fmt(max(free, 0))} GRAM (с учётом комиссии сети)')
    fee = amount * FEE_PERCENT // 100
    return amount, amount - fee, fee

def withdraw(pid, by_id, dest, amount):
    with _lock:
        p = projects.get(pid)
        if projects.role(p, by_id) not in ('owner', 'admin'): raise pay.PayError('Нет прав на вывод')
        owner = pay.C.db.one('SELECT banned FROM users WHERE tg_id=?', (p['owner'],))
        if (owner and owner[0]) or pay.C.is_banned_raw(dest): raise pay.PayError('Вывод заблокирован')
        if pending(pid): raise pay.PayError('Предыдущий вывод ещё обрабатывается')
        amount, net_amount, fee = quote(pid, amount)
        seqno = account(raw_address(pid))[1]
        wid = secrets.token_hex(8); until = pay.C.now() + TTL
        parts = [(dest, net_amount, f'SPW-{wid}')]
        fee_raw = pay.C.parse_address(pay.FEE_WALLET)
        if fee and fee_raw: parts.append((fee_raw, fee, f'SPF-{wid}'))
        cell = build(pid, seqno, until, parts)[0]
        try:      # уникальное поле active не даёт начать второй вывод даже из другой копии бота
            pay.D.run('INSERT INTO withdrawals (id, project, net, by_id, dest, amount, fee, seqno, status, created, valid_until, active) '
                      "VALUES (?,?,?,?,?,?,?,?,'sent',?,?,?)", (wid, pid, NET, by_id, dest, amount, fee, seqno, pay.C.now(), until, f'{pid}:{NET}'))
        except Exception:
            raise pay.PayError('Предыдущий вывод ещё обрабатывается')
    try: broadcast(cell)
    # неизвестно, дошло ли сообщение: оставляем вывод ожидающим, check() разберётся по сети
    except Exception as e: pay.C.log('withdraw broadcast', wid, repr(e))
    return wid

def check():
    """Подтверждает выводы по блокчейну. Сам ничего повторно не отправляет."""
    if not enabled(): return
    rows = pay.D.run("SELECT id, project, by_id, dest, amount, fee, seqno, valid_until FROM withdrawals WHERE status='sent' AND net=?", (NET,), fetch=True)
    for wid, pid, by_id, dest, amount, fee, seqno, until in rows:
        try:
            raw = raw_address(pid)
            events = _api(f'/v2/accounts/{raw}/events?limit=30').get('events', [])
            current = account(raw)[1]
        except Exception as e:
            pay.C.log('withdraw check', wid, repr(e)); continue
        sent = any(a.get('status') == 'ok' and (t := a.get('TonTransfer')) and str(t.get('comment') or '') == f'SPW-{wid}'
                   and str((t.get('recipient') or {}).get('address', '')).lower() == dest
                   for ev in events if not ev.get('in_progress') for a in ev.get('actions', []))
        if sent: status, note = 'done', '✅ Вывод выполнен'
        elif current <= seqno and pay.C.now() > until + 60: status, note = 'failed', '✖️ Сеть не приняла вывод, деньги на балансе. Попробуй ещё раз'
        elif current > seqno and pay.C.now() > until + 600: status, note = 'check', '⚠️ Не вижу перевод. Проверь историю кошелька проекта перед новым выводом'
        else: continue
        pay.D.run('UPDATE withdrawals SET status=?, active=NULL WHERE id=?', (status, wid))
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
    raw = raw_address(pid)
    try: total = account(raw)[0]
    except Exception: return 'Не получилось узнать баланс, попробуй через минуту.', [[_b('🔄 Обновить', f'p:j:bal:{pid}')], [_b('‹ К проекту', f'p:j:o:{pid}')]]
    saved = jar(pid)
    text = (f'<b>Баланс «{pay.H(p["name"])}»</b>' + ('\n🧪 Тестовая сеть: монеты ничего не стоят, бесплатно в @testgiver_ton_bot' if TEST else '')
            + f'\n\nДоступно: <b>{fmt(max(total - saved, 0))} GRAM</b>\nВ копилке: {fmt(saved)} GRAM'
            + (f'\n⏳ Вывод обрабатывается' if pending(pid) else '')
            + f'\n\nПополнить — отправь GRAM на адрес проекта:\n<code>{show_address(raw)}</code>'
            + f'\n\nОплаты по счетам идут: {"на этот баланс (без комиссии)" if _mode(pid) == "balance" else "на кошелёк проекта"}'
            + f'\nВывод от {fmt(MIN_WITHDRAW)} GRAM, комиссия сервиса {FEE_PERCENT}% и комиссия сети.\nДеньги на балансе хранит сервис.')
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
        if dest == raw_address(pid): raise pay.PayError('Это адрес самого проекта')
        amount, receive, fee = quote(pid, None if parts[1].lower() in ('все', 'всё', 'all') else parse_amount(parts[1]))
    except pay.PayError as e: return send(chat, pay.H(str(e)), _back(pid))
    except Exception as e:
        pay.C.log('balance error', repr(e)); return send(chat, 'Сеть не отвечает, попробуй через минуту.', _back(pid))
    for k in [k for k, v in _drafts.items() if v['until'] < pay.C.now()]: _drafts.pop(k, None)
    token = secrets.token_hex(6)
    _drafts[token] = {'pid': pid, 'by': u['id'], 'dest': dest, 'amount': amount, 'until': pay.C.now() + 600}
    return send(chat, f'<b>Проверь вывод</b>' + (' (тест)' if TEST else '') + f'\n\nАдрес: <code>{show_address(dest)}</code>\n'
                f'Списываю: {fmt(amount)} GRAM\nКомиссия сервиса {FEE_PERCENT}%: {fmt(fee)} GRAM\nПридёт: <b>{fmt(receive)} GRAM</b>\n'
                'Комиссия сети спишется с баланса отдельно.', [[_b('✅ Подтвердить', f'p:j:wdok:{pid}:{token}')]] + _back(pid))
