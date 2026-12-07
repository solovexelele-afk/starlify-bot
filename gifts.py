"""Подарки Telegram от имени бота: /gift (только админы) и пополнение звёздного баланса бота."""
import secrets, threading

import gifts_common as G

C = None
_pending = {}
_lock = threading.Lock()

def init(core):
    global C
    C = core

def _gifts():
    r = C.tg('getAvailableGifts')
    return [{'id': g['id'], 'emoji': g['sticker'].get('emoji', '🎁'), 'stars': g['star_count'], 'left': g.get('remaining_count')}
            for g in (r.get('result') or {}).get('gifts', [])]

def _balance():
    r = C.tg('getMyStarBalance')
    return (r.get('result') or {}).get('amount', '?')

def _topup_kb(): return [[C.B(f'+{n} ⭐', f'g:top:{n}') for n in G.TOPUPS]]

def command(chat, args):
    if not args:
        return C.send(chat, f'🎁 Баланс бота: <b>{_balance()} ⭐</b>\n\n{G.USAGE}\n\n{G.listing(_gifts())}', _topup_kb())
    x = G.parse(args)
    if not x: return C.send(chat, G.USAGE)
    key, who, text = x
    gift = G.find(_gifts(), key)
    if not gift: return C.send(chat, 'Такого подарка сейчас нет. Напиши /gift, чтобы увидеть список.')
    if who.startswith('@'):
        row = C.db.one('SELECT tg_id FROM users WHERE lower(username)=?', (who[1:].lower(),))
        if not row: return C.send(chat, 'Не нашёл такого @username. Пришли числовой ID.')
        uid = row[0]
    else: uid = int(who)
    key = secrets.token_hex(8)
    with _lock: _pending[key] = {'admin': chat, 'user': uid, 'gift': gift, 'text': text}
    have = _balance(); lack = _lack(gift['stars'], have)
    ask = f'Отправить {gift["emoji"]} за {gift["stars"]} ⭐ пользователю <code>{uid}</code>?\nПодпись: {C.H(text)}\nБаланс бота: {have} ⭐'
    kb = [[C.B('✅ Отправить', f'g:ok:{key}'), C.B('Отмена', f'g:no:{key}')]]
    if lack:
        ask += f'\n\nНе хватает {lack} ⭐. Пополни, потом нажми «Отправить».'
        kb.insert(0, [C.B(f'Пополнить на {lack} ⭐', f'g:top:{lack}')])
    C.send(chat, ask, kb)

def _lack(price, have): return max(price - have, 0) if isinstance(have, int) else 0

def callback(chat, data):
    """Вызывается только для админов."""
    _, act, arg = data.split(':', 2)
    if act == 'top':
        n = int(arg)
        if not 1 <= n <= 10000: return
        return C.tg('sendInvoice', chat_id=chat, title='Баланс бота', description=f'Пополнить баланс бота на {n} ⭐ для подарков',
                    payload=f'giftfund:{n}', currency='XTR', prices=[{'label': f'{n} звёзд', 'amount': n}])
    if act == 'ok':
        with _lock: p = _pending.get(arg)
        lack = _lack(p['gift']['stars'], _balance()) if p else 0
        if lack: return C.send(chat, f'Не хватает {lack} ⭐. Пополни и нажми «Отправить» ещё раз.', [[C.B(f'Пополнить на {lack} ⭐', f'g:top:{lack}')]])
    with _lock: p = _pending.pop(arg, None)       # второе нажатие уже ничего не найдёт
    if not p or p['admin'] != chat: return C.send(chat, 'Запрос уже не действует.')
    if act != 'ok': return C.send(chat, 'Отменено.')
    r = C.tg('sendGift', user_id=p['user'], gift_id=p['gift']['id'], text=p['text'])
    if r.get('ok'): return C.send(chat, f'✅ Подарок отправлен. Баланс бота: {_balance()} ⭐')
    why = r.get('description') or 'нет ответа от Telegram, проверь баланс перед повтором'
    C.send(chat, f'Не получилось: {C.H(why)}', _topup_kb() if 'BALANCE' in why.upper() else None)

def pre_checkout(q):
    ok = str(q.get('invoice_payload', '')).startswith('giftfund:')
    p = {'pre_checkout_query_id': q['id'], 'ok': ok}
    if not ok: p['error_message'] = 'Этот счёт больше не действует'
    C.tg('answerPreCheckoutQuery', **p)

def paid(chat, sp):
    C.send(chat, f'⭐ Баланс бота пополнен на {sp.get("total_amount")}. Сейчас: {_balance()} ⭐')
