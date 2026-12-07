NAMES = {'bear': '🧸', 'мишка': '🧸', 'heart': '💝', 'сердце': '💝', 'gift': '🎁', 'подарок': '🎁', 'rose': '🌹', 'роза': '🌹',
         'cake': '🎂', 'торт': '🎂', 'flowers': '💐', 'цветы': '💐', 'rocket': '🚀', 'ракета': '🚀', 'champagne': '🍾', 'шампанское': '🍾',
         'cup': '🏆', 'кубок': '🏆', 'ring': '💍', 'кольцо': '💍', 'diamond': '💎', 'алмаз': '💎'}
USAGE = ('Выдать подарок: /gift bear 667676 С праздником!\n'
         'Сначала подарок (название или ID), потом кому (ID или @username), дальше подпись.')
TOPUPS = (50, 100, 500, 1000)

def parse(args):
    """'/gift' без команды → (подарок, получатель, подпись) или None. Порядок первых двух любой."""
    parts = args.split(maxsplit=2)
    if len(parts) < 2: return None
    a, b = parts[0], parts[1]
    is_gift = lambda x: x.lower() in NAMES or x in NAMES.values() or (x.isdigit() and len(x) >= 15)
    is_user = lambda x: x.startswith('@') or (x.isdigit() and 4 <= len(x) < 15)
    if is_gift(a) and is_user(b) and not is_gift(b): gift, user = a, b
    elif is_gift(b) and is_user(a) and not is_gift(a): gift, user = b, a
    else: return None
    return gift, user, (parts[2] if len(parts) > 2 else 'От Starlify')[:128]

def find(gifts, key):
    """Подарок из getAvailableGifts по ID или названию; из одинаковых берём самый дешёвый."""
    if key.isdigit(): hits = [g for g in gifts if str(g['id']) == key]
    else:
        e = NAMES.get(key.lower(), key)
        hits = [g for g in gifts if g['emoji'] == e]
    hits = [g for g in hits if g.get('left') != 0]
    return min(hits, key=lambda g: g['stars']) if hits else None

def listing(gifts):
    return '\n'.join(f"{g['emoji']} {g['stars']}⭐ <code>{g['id']}</code>" for g in sorted(gifts, key=lambda g: g['stars'])[:25] if g.get('left') != 0)
