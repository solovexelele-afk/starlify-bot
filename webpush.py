"""Web Push: уведомление о входящем на телефон/компьютер, даже когда кошелёк закрыт.
Нужны переменные окружения VAPID_PUBLIC и VAPID_PRIVATE (создаются скриптом gen_vapid.py) и пакет pywebpush.
Без них модуль молча выключен. Подписка привязана к адресу, который публичен в сети, ключей и ПИН-кода тут нет."""
import json, os, threading

PUB = os.environ.get('VAPID_PUBLIC', '').strip()
PRIV = os.environ.get('VAPID_PRIVATE', '').strip().replace('\\n', '\n')
SUBJECT = os.environ.get('VAPID_SUBJECT', 'mailto:support@starlify.xyz')
try: from pywebpush import webpush, WebPushException
except Exception: webpush = None

_b = {}                                  # db, tonapi, incoming_from_event, fmt, parse_address, log

def enabled(): return bool(PUB and PRIV and webpush)

def _keys(db):
    """Ключи VAPID: из окружения, иначе создаются один раз и лежат в базе (приватный ключ наружу не отдаётся)."""
    global PUB, PRIV
    if PUB and PRIV: return
    import base64
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization as ser
    db.run('CREATE TABLE IF NOT EXISTS push_keys (id INTEGER PRIMARY KEY, pub TEXT, priv TEXT)')
    row = db.one('SELECT pub, priv FROM push_keys WHERE id=1')
    if not row:
        k = ec.generate_private_key(ec.SECP256R1())
        b = lambda x: base64.urlsafe_b64encode(x).rstrip(b'=').decode()
        pub = b(k.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint))
        priv = b(k.private_numbers().private_value.to_bytes(32, 'big'))
        db.run('INSERT INTO push_keys (id, pub, priv) VALUES (1,?,?)', (pub, priv))
        row = (pub, priv)
    PUB, PRIV = row

def setup(db, tonapi, incoming_from_event, fmt, parse_address, log):
    _b.update(db=db, tonapi=tonapi, inc=incoming_from_event, fmt=fmt, parse=parse_address, log=log)
    if webpush:
        try: _keys(db)
        except Exception as e: log('vapid keys error', repr(e))
    if not enabled(): return
    db.run('CREATE TABLE IF NOT EXISTS push_subs (endpoint TEXT PRIMARY KEY, raw TEXT, sub TEXT, last_lt BIGINT DEFAULT 0)')

def addresses():
    if not enabled(): return []
    return [r[0] for r in _b['db'].run('SELECT DISTINCT raw FROM push_subs', fetch=True)]

def subscribe(d):
    """d = {a: адрес, sub: PushSubscription.toJSON()}"""
    if not enabled(): return 503, {'error': 'push off'}
    raw = _b['parse'](str(d.get('a', '')))
    sub = d.get('sub') or {}
    ep = str(sub.get('endpoint', ''))
    keys = sub.get('keys') or {}
    if not raw or not ep.startswith('https://') or len(ep) > 600 or not keys.get('p256dh') or not keys.get('auth'):
        return 400, {'error': 'bad request'}
    db = _b['db']
    try:
        evs = _b['tonapi'](f'/v2/accounts/{raw}/events?limit=1').get('events', [])
        lt = int(evs[0]['lt']) if evs else 0
    except Exception: lt = 0
    db.run('DELETE FROM push_subs WHERE endpoint=?', (ep,))
    db.run('INSERT INTO push_subs (endpoint, raw, sub, last_lt) VALUES (?,?,?,?)',
           (ep, raw, json.dumps({'endpoint': ep, 'keys': {'p256dh': keys['p256dh'], 'auth': keys['auth']}}), lt))
    return 200, {'ok': True}

def unsubscribe(d):
    if enabled(): _b['db'].run('DELETE FROM push_subs WHERE endpoint=?', (str(d.get('endpoint', ''))[:600],))
    return 200, {'ok': True}

def _send(sub, payload):
    try:
        webpush(json.loads(sub), json.dumps(payload), vapid_private_key=PRIV, vapid_claims={'sub': SUBJECT}, ttl=3600)
        return True
    except WebPushException as e:
        code = getattr(getattr(e, 'response', None), 'status_code', 0)
        if code in (404, 410): return None          # подписка мертва
        _b['log']('push error', code)
    except Exception as e: _b['log']('push error', repr(e))
    return False

def check(raw):
    """Новые входящие на адрес -> push на каждую подписку этого адреса."""
    if not enabled(): return
    db = _b['db']
    rows = db.run('SELECT endpoint, sub, last_lt FROM push_subs WHERE raw=?', (raw,), fetch=True)
    if not rows: return
    since = min(r[2] for r in rows)
    evs = _b['tonapi'](f'/v2/accounts/{raw}/events?limit=20').get('events', [])
    new = sorted([e for e in evs if int(e['lt']) > since and not e.get('in_progress')], key=lambda e: int(e['lt']))
    for e in new:
        for item in _b['inc'](e, raw):
            if item.get('scam'): continue
            payload = {'title': f'+{_b["fmt"](item["amount"])} {item["sym"]}', 'body': 'Поступление на твой кошелёк Starlify',
                       'url': f'https://tonviewer.com/transaction/{e["event_id"]}'}
            for ep, sub, last in rows:
                if int(e['lt']) <= last: continue
                if _send(sub, payload) is None: db.run('DELETE FROM push_subs WHERE endpoint=?', (ep,))
    if new:
        top = max(int(e['lt']) for e in new)
        db.run('UPDATE push_subs SET last_lt=? WHERE raw=? AND last_lt<?', (top, raw, top))
