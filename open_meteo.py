"""Погода через Open-Meteo: без ключа и регистрации, работает из РФ."""

import json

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
    seen = [city]
    low = city.lower()
    for end in CASE_ENDINGS:
        if low.endswith(end) and len(city) - len(end) >= 3:
            seen.append(city[: -len(end)])
    return list(dict.fromkeys(seen))


async def geocode(session, city):
    best_ru = None
    best_ru_score = (9, 9)
    best_any = None
    best_any_score = (9, 9)
    for variant in _variants(city):
        params = {"name": variant, "count": 5, "language": "ru", "format": "json"}
        async with session.get(GEO_URL, params=params, timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status != 200:
                continue
            data = await r.json()
        for item in (data.get("results") or [])[:5]:
            name = (item.get("name") or "").lower()
            score = (
                0 if name == variant.lower() else 1,
                0 if name.startswith(variant.lower()) else 1,
            )
            if score < best_any_score:
                best_any, best_any_score = item, score
            if (item.get("country") or "") in ("Россия", "Russia") and score < best_ru_score:
                best_ru, best_ru_score = item, score
        if best_ru_score == (0, 0):
            break
    best = best_ru or best_any
    if not best:
        return None
    return {
        "name": best.get("name"),
        "country": best.get("country"),
        "lat": best.get("latitude"),
        "lon": best.get("longitude"),
    }


async def current_weather(session, city):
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

    def num(value, digits=0):
        if value is None:
            return "—"
        x = round(float(value), digits)
        if abs(x) < 0.5:
            x = 0.0
        text = f"{x:.{digits}f}"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text

    code = cur.get("weather_code")
    desc = WEATHER_RU.get(code, "без описания")
    temp = num(cur.get("temperature_2m"))
    feels = num(cur.get("apparent_temperature"))
    wind = num(cur.get("wind_speed_10m"))
    precip = num(cur.get("precipitation"), 1)
    tmax = num((daily.get("temperature_2m_max") or [None])[0])
    tmin = num((daily.get("temperature_2m_min") or [None])[0])
    prob = (daily.get("precipitation_probability_max") or [None])[0]

    where = place["name"] + (f", {place['country']}" if place.get("country") else "")
    return (
        f"**{where}** — сейчас {temp} °C, ощущается как {feels} °C, {desc}.\n"
        f"Ветер {wind} м/с, осадки за час {precip} мм.\n"
        f"Сегодня от {tmin} до {tmax} °C"
        + (f", вероятность осадков до {num(prob)}%." if prob is not None else ".")
    ), None
