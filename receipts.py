"""Квитанция картинкой об исходящем переводе. Нужен шрифт с русскими буквами: fonts/DejaVuSans.ttf.
Без него png() возвращает None, и бот присылает обычное текстовое уведомление."""
import io, os, time

FONT = os.environ.get('RECEIPT_FONT') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fonts', 'DejaVuSans.ttf')
W = 1080
BG, INK, MUTE, LINE = (255, 255, 255), (29, 29, 31), (110, 110, 115), (232, 232, 237)

def _wrap(d, text, font, width):
    """Перенос по словам; длинный адрес режется по буквам."""
    lines, line = [], ''
    for word in str(text).split():
        probe = f'{line} {word}'.strip()
        if d.textlength(probe, font=font) <= width: line = probe; continue
        if line: lines.append(line)
        line = ''
        for ch in word:
            if d.textlength(line + ch, font=font) > width: lines.append(line); line = ''
            line += ch
    return lines + [line] if line else lines

def png(amount, rows, when):
    """amount — строка суммы с валютой; rows — [(подпись, значение)], пустые значения пропускаются."""
    if not os.path.exists(FONT): return None
    from PIL import Image, ImageDraw, ImageFont
    F = lambda n: ImageFont.truetype(FONT, n)
    probe = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    big = 84
    while big > 40 and probe.textlength(amount, font=F(big)) > W - 128: big -= 4
    rows = [('Дата', time.strftime('%d.%m.%Y %H:%M UTC', time.gmtime(when)))] + [r for r in rows if r[1]]
    blocks = [(label, _wrap(probe, value, F(34), W - 128)[:6]) for label, value in rows]
    height = 360 + sum(78 + 46 * len(v) for _, v in blocks) + 90
    im = Image.new('RGB', (W, height), BG); d = ImageDraw.Draw(im)
    d.text((W / 2, 80), 'Starlify Wallet', font=F(34), fill=MUTE, anchor='mm')
    d.text((W / 2, 175), amount, font=F(big), fill=INK, anchor='mm')
    d.text((W / 2, 265), 'Квитанция о переводе', font=F(34), fill=MUTE, anchor='mm')
    y = 330
    for label, lines in blocks:
        d.line([(64, y), (W - 64, y)], fill=LINE, width=2)
        d.text((64, y + 22), label, font=F(26), fill=MUTE)
        for i, line in enumerate(lines): d.text((64, y + 62 + 46 * i), line, font=F(34), fill=INK)
        y += 78 + 46 * len(lines)
    d.text((W / 2, y + 45), 'Проверить: tonviewer.com по номеру транзакции', font=F(24), fill=MUTE, anchor='mm')
    out = io.BytesIO(); im.save(out, 'PNG'); return out.getvalue()
