"""Карточки-картинки для погоды и статистики сервера (Pillow)."""

import io
from datetime import date as _date
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_DIR = Path(__file__).resolve().parent / "fonts"

FONT_CANDIDATES = {
    "bold": [
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ],
    "regular": [
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ],
}

W, H = 920, 420
BG_TOP = (15, 23, 42)
BG_BOTTOM = (30, 41, 59)
TEXT = (248, 250, 252)
MUTED = (148, 163, 184)


def _font(size, bold=False):
    paths = []
    if FONT_DIR.exists():
        paths.extend(sorted(str(p) for p in FONT_DIR.glob("*.ttf")))
        paths.extend(sorted(str(p) for p in FONT_DIR.glob("*.otf")))
    paths.extend(FONT_CANDIDATES["bold" if bold else "regular"])
    for path in paths:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return None


def fonts_available():
    return bool(_font(20, True)) and bool(_font(20, False))


def _gradient(width, height, top, bottom):
    base = Image.new("RGB", (width, height), top)
    draw = ImageDraw.Draw(base)
    for y in range(height):
        ratio = y / max(height - 1, 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * ratio) for i in range(3))
        draw.line([(0, y), (width, y)], fill=color)
    return base


def _accent(temp):
    if temp is None:
        return (99, 102, 241)
    if temp <= -10:
        return (96, 165, 250)
    if temp <= 0:
        return (129, 178, 255)
    if temp <= 15:
        return (52, 211, 153)
    if temp <= 25:
        return (250, 204, 21)
    return (248, 113, 113)


def _temp_text(value):
    if value is None:
        return "—"
    return f"{round(float(value))}"


def weather_card(data):
    if not fonts_available():
        return None
    image = _gradient(W, H, BG_TOP, BG_BOTTOM)
    draw = ImageDraw.Draw(image)
    accent = _accent(data.get("temp"))

    draw.rounded_rectangle([28, 28, W - 28, H - 28], radius=28, outline=accent, width=3)

    big = _font(132, True)
    city_font = _font(46, True)
    mid = _font(26, True)
    small = _font(22)
    label = _font(18)

    city = data.get("city") or "—"
    country = data.get("country") or ""
    draw.text((64, 62), city, font=city_font, fill=TEXT)
    if country:
        draw.text((64, 118), country, font=small, fill=MUTED)
    draw.text((64, 158), (data.get("desc") or "").capitalize(), font=mid, fill=TEXT)

    temp = _temp_text(data.get("temp"))
    temp_bbox = draw.textbbox((0, 0), temp + "°", font=big)
    draw.text((W - 90 - (temp_bbox[2] - temp_bbox[0]), 70), temp + "°", font=big, fill=accent)

    feels = _temp_text(data.get("feels"))
    draw.text((W - 90 - 150, 225), f"ощущается {feels}°", font=small, fill=MUTED)

    chips = [
        ("Ветер", f"{_temp_text(data.get('wind'))} м/с"),
        ("Осадки", f"{_temp_text(data.get('precip'))} мм"),
        ("Днём", f"{_temp_text(data.get('tmax'))}°"),
        ("Ночью", f"{_temp_text(data.get('tmin'))}°"),
    ]
    if data.get("prob") is not None:
        chips.append(("Осадки %", f"{_temp_text(data.get('prob'))}%"))

    x = 64
    y = H - 120
    for title, value in chips:
        width = 150 if len(chips) <= 4 else 128
        draw.rounded_rectangle([x, y, x + width, y + 70], radius=16, fill=(51, 65, 85))
        draw.text((x + 14, y + 10), title, font=label, fill=MUTED)
        draw.text((x + 14, y + 32), value, font=mid, fill=TEXT)
        x += width + 14

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def stats_card(data):
    if not fonts_available():
        return None
    image = _gradient(W, H, BG_TOP, BG_BOTTOM)
    draw = ImageDraw.Draw(image)
    accent = (129, 140, 248)
    draw.rounded_rectangle([28, 28, W - 28, H - 28], radius=28, outline=accent, width=3)

    title_font = _font(42, True)
    value_font = _font(40, True)
    label_font = _font(20)
    small = _font(22)

    draw.text((64, 58), data.get("name", "Сервер")[:28], font=title_font, fill=TEXT)
    draw.text((64, 112), f"создан {data.get('created', '—')}", font=small, fill=MUTED)

    cells = [
        ("Участники", str(data.get("humans", 0))),
        ("Боты", str(data.get("bots", 0))),
        ("Текст", str(data.get("text", 0))),
        ("Голос", str(data.get("voice", 0))),
        ("Роли", str(data.get("roles", 0))),
        ("Категории", str(data.get("cats", 0))),
    ]
    x0, y0 = 64, 170
    step = (W - 128) / 3
    for index, (label_text, value) in enumerate(cells):
        col = index % 3
        row = index // 3
        x = int(x0 + col * step)
        y = y0 + row * 110
        draw.rounded_rectangle([x, y, x + int(step) - 20, y + 92], radius=18, fill=(51, 65, 85))
        draw.text((x + 18, y + 14), label_text, font=label_font, fill=MUTED)
        draw.text((x + 18, y + 40), value, font=value_font, fill=TEXT)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()

def _right(draw, x, y, text, font, fill):
    box = draw.textbbox((0, 0), text, font=font)
    draw.text((x - (box[2] - box[0]), y), text, font=font, fill=fill)


def forecast_card(data, start=0, limit=None):
    if not fonts_available():
        return None
    items = (data.get("days") or [])[start:]
    if limit:
        items = items[:limit]
    if not items:
        return None

    try:
        import open_meteo as _om
        ru = _om.WEATHER_RU
    except Exception:
        ru = {}

    row_h = 66
    height = 150 + row_h * len(items) + 34
    image = _gradient(W, height, BG_TOP, BG_BOTTOM)
    draw = ImageDraw.Draw(image)
    accent = (129, 140, 248)
    draw.rounded_rectangle([28, 28, W - 28, height - 28], radius=28, outline=accent, width=3)

    title_font = _font(40, True)
    sub_font = _font(20)
    date_font = _font(24, True)
    desc_font = _font(20)
    temp_font = _font(24, True)
    prob_font = _font(20)

    city = data.get("city") or "—"
    country = data.get("country") or ""
    draw.text((64, 52), city, font=title_font, fill=TEXT)
    sub = f"{country} · прогноз на {len(items)} дн." if country else f"прогноз на {len(items)} дн."
    draw.text((64, 100), sub, font=sub_font, fill=MUTED)

    weekdays = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
    y = 148
    for index, item in enumerate(items):
        if index % 2 == 0:
            draw.rounded_rectangle([48, y - 6, W - 48, y + row_h - 18], radius=14, fill=(30, 41, 59))

        raw = item.get("date") or ""
        wd = ""
        try:
            yy, mm, dd = (int(v) for v in raw.split("-"))
            wd = weekdays[_date(yy, mm, dd).weekday()]
        except Exception:
            pass
        day = raw[8:10] + "." + raw[5:7] if len(raw) >= 10 else raw
        draw.text((70, y + 4), f"{wd} {day}".strip(), font=date_font, fill=TEXT)

        desc = (ru.get(item.get("code")) or "").capitalize()
        draw.text((250, y + 8), desc[:34], font=desc_font, fill=MUTED)

        tmin, tmax = _temp_text(item.get("tmin")), _temp_text(item.get("tmax"))
        if item.get("tmin") is None:
            temp = f"до {tmax}°"
        else:
            temp = f"{tmin}° / {tmax}°"
        _right(draw, 800, y + 4, temp, temp_font, _accent(item.get("tmax")))

        if item.get("prob") is not None:
            _right(draw, W - 66, y + 8, f"{_temp_text(item.get('prob'))}%", prob_font, MUTED)

        y += row_h

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()
