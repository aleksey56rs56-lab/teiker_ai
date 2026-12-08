"""Погода через Open-Meteo: без ключа и регистрации, работает из РФ."""

import json
from datetime import date as _date

import aiohttp

GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

WEATHER_RU = {
    0: "ясно", 1: "в основном ясно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "изморозь", 51: "слабая морось", 53: "морось", 55: "сильная морось",
    56: "ледяная морось", 57: "сильная ледяная морось", 61: "слабый дождь", 63: "дождь",
    65: "сильный дождь", 66: "ледяной дождь", 67: "сильный ледяной дождь",
    71: "небольшой снег", 73: "снег", 75: "сильный снег", 77: "снежная крупа",
    80: "ливень", 81: "сильный ливень", 82: "очень сильный ливень",
    85: "снегопад", 86: "сильный снегопад", 95: "гроза", 96: "гроза с градом",
    99: "сильная гроза с градом",
}

CASE_ENDINGS = ("ами", "ями", "ого", "его", "ому", "ему", "ой", "ей", "ом", "ем",
                "ах", "ях", "ов", "ев", "ий", "ый", "ая", "яя", "ое", "ее",
                "а", "я", "у", "ю", "е", "ы", "и", "ь")


def _variants(city):
    city = city.strip().strip("«»\"'.,!?")
    parts = [p for p in city.split() if p]
    base = [city] + (parts if len(parts) > 1 else [])
    seen = []
    for item in base:
        seen.append(item)
        low = item.lower()
        for adj_end in ("ом", "ем", "ому", "ого", "ым", "им"):
            if low.endswith(adj_end) and len(item) - 2 >= 3:
                seen.append(item[:-2] + "ий")
                seen.append(item[:-2] + "ый")
        for end in CASE_ENDINGS:
            if low.endswith(end) and len(item) - len(end) >= 3:
                seen.append(item[: -len(end)])
    return list(dict.fromkeys(seen))


def _stem(word):
    low = word.lower()
    for end in CASE_ENDINGS:
        if low.endswith(end) and len(word) - len(end) >= 3:
            return word[: -len(end)]
    return word


async def _query(session, name):
    params = {"name": name, "count": 5, "language": "ru", "format": "json"}
    async with session.get(GEO_URL, params=params, timeout=aiohttp.ClientTimeout(total=20)) as r:
        if r.status != 200:
            return []
        data = await r.json()
    return (data.get("results") or [])[:5]


async def geocode(session, city):
    import re as _re

    city = city.strip().strip("«»\"\'.,!?")
    words = [w for w in _re.split(r"[\s\-]+", city) if w]
    stems = [st.lower() for st in (_stem(w) for w in words) if len(st) >= 3]

    queries = [city, city.replace("-", " ")]
    for word in words:
        queries.extend(_variants(word)[:2])
    queries = list(dict.fromkeys(q for q in queries if q))[:8]

    pool = {}
    for name in queries:
        for item in await _query(session, name):
            pool[(item.get("name"), item.get("country"), item.get("latitude"))] = item

    if not pool:
        return None

    def score(item):
        name = (item.get("name") or "").lower()
        hits = sum(1 for stem in stems if stem in name)
        return (
            -hits,
            0 if (item.get("country") or "") in ("Россия", "Russia") else 1,
            0 if name == city.lower() else 1,
        )

    best = min(pool.values(), key=score)
    return {
        "name": best.get("name"),
        "country": best.get("country"),
        "lat": best.get("latitude"),
        "lon": best.get("longitude"),
    }


async def weather_data(session, city):
    place = await geocode(session, city)
    if not place:
        return None, f"Не нашёл город «{city}». Напиши название без ошибки, например: «погода в Пскове»."

    params = {
        "latitude": place["lat"],
        "longitude": place["lon"],
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,precipitation",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": "auto",
        "forecast_days": 1,
    }
    async with session.get(FORECAST_URL, params=params, timeout=aiohttp.ClientTimeout(total=20)) as r:
        if r.status != 200:
            return None, f"Сервис погоды ответил ошибкой {r.status}."
        data = await r.json()

    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    if not cur:
        return None, "Сервис погоды не вернул данные."

    code = cur.get("weather_code")
    return {
        "city": place["name"],
        "country": place.get("country") or "",
        "temp": cur.get("temperature_2m"),
        "feels": cur.get("apparent_temperature"),
        "desc": WEATHER_RU.get(code, "без описания"),
        "wind": cur.get("wind_speed_10m"),
        "precip": cur.get("precipitation"),
        "tmax": (daily.get("temperature_2m_max") or [None])[0],
        "tmin": (daily.get("temperature_2m_min") or [None])[0],
        "prob": (daily.get("precipitation_probability_max") or [None])[0],
    }, None


WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


async def forecast_data(session, city, days=7):
    place = await geocode(session, city)
    if not place:
        return None, f"Не нашёл город «{city}». Напиши название без ошибки, например: «погода в Пскове»."

    days = max(1, min(int(days), 16))
    params = {
        "latitude": place["lat"],
        "longitude": place["lon"],
        "daily": ("weather_code,temperature_2m_max,temperature_2m_min,"
                  "precipitation_probability_max,precipitation_sum,wind_speed_10m_max"),
        "timezone": "auto",
        "forecast_days": days,
    }
    async with session.get(FORECAST_URL, params=params, timeout=aiohttp.ClientTimeout(total=20)) as r:
        if r.status != 200:
            return None, f"Сервис погоды ответил ошибкой {r.status}."
        data = await r.json()

    daily = data.get("daily") or {}
    times = daily.get("time") or []
    if not times:
        return None, "Сервис погоды не вернул данные."

    items = []
    for i, day in enumerate(times):
        def pick(key):
            arr = daily.get(key) or []
            return arr[i] if i < len(arr) else None
        items.append({
            "date": day,
            "code": pick("weather_code"),
            "tmax": pick("temperature_2m_max"),
            "tmin": pick("temperature_2m_min"),
            "prob": pick("precipitation_probability_max"),
            "precip": pick("precipitation_sum"),
            "wind": pick("wind_speed_10m_max"),
        })
    return {
        "city": place["name"],
        "country": place.get("country") or "",
        "days": items,
    }, None


def format_forecast(data, limit=None, start=0):
    items = (data.get("days") or [])[start:]
    if limit:
        items = items[:limit]
    if not items:
        return "Нет данных на эти дни."
    where = data["city"] + (f", {data['country']}" if data.get("country") else "")
    lines = [f"**{where}** — прогноз на {len(items)} дн.", ""]
    for item in items:
        wd = ""
        try:
            y, m, d = (int(x) for x in item["date"].split("-"))
            wd = WEEKDAYS[_date(y, m, d).weekday()] + " "
        except Exception:
            pass
        day = item["date"][8:10] + "." + item["date"][5:7]
        desc = WEATHER_RU.get(item.get("code"), "без описания")
        tmin, tmax = _num(item.get("tmin")), _num(item.get("tmax"))
        if item.get("tmin") is None:
            temp = f"до {tmax} °C"
        else:
            temp = f"от {tmin} до {tmax} °C"
        line = f"`{wd}{day}` — {temp}, {desc}"
        if item.get("prob") is not None:
            line += f", осадки {_num(item['prob'])}%"
        lines.append(line)
    return "\n".join(lines)


def _num(value, digits=0):
    if value is None:
        return "—"
    x = round(float(value), digits)
    if abs(x) < 0.5:
        x = 0.0
    text = f"{x:.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def format_weather(data):
    where = data["city"] + (f", {data['country']}" if data.get("country") else "")
    report = (
        f"**{where}** — сейчас {_num(data['temp'])} °C, ощущается как {_num(data['feels'])} °C, {data['desc']}.\n"
        f"Ветер {_num(data['wind'])} м/с, осадки за час {_num(data['precip'], 1)} мм.\n"
        f"Сегодня от {_num(data['tmin'])} до {_num(data['tmax'])} °C"
    )
    if data.get("prob") is not None:
        report += f", вероятность осадков до {_num(data['prob'])}%."
    else:
        report += "."
    return report


async def current_weather(session, city):
    data, error = await weather_data(session, city)
    if error:
        return None, error
    return format_weather(data), None
