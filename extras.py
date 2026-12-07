"""Дополнительные умения бота: курсы ЦБ, чтение ссылок, напоминания, опросы."""

import json
import random
import re
import time
import urllib.parse
from pathlib import Path

import aiohttp

BASE = Path(__file__).resolve().parent


def _data_dir():
    import os

    env = os.environ.get("DATA_DIR")
    candidates = []
    if env:
        candidates.append(Path(env))
    if os.name != "nt":
        candidates.append(Path("/app/data"))
    candidates.append(BASE / "data")
    candidates.append(BASE)
    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return path
        except Exception:
            continue
    return BASE


DATA_DIR = _data_dir()


def storage_path(name):
    return DATA_DIR / name


REMIND_FILE = storage_path("reminders.json")
GIVEAWAY_FILE = storage_path("giveaways.json")
AUTOPOST_FILE = storage_path("autoposts.json")

CBR_URL = "https://www.cbr-xml-daily.ru/daily_json.js"

CBR_NAMES = {
    "USD": "доллар", "EUR": "евро", "CNY": "юань", "GBP": "фунт",
    "JPY": "иена", "KZT": "тенге", "BYN": "белорусский рубль", "TRY": "лира",
    "UAH": "гривна", "AMD": "драм", "GEL": "лари", "AED": "дирхам",
}


async def cbr_rates(session, codes=None):
    async with session.get(CBR_URL, timeout=aiohttp.ClientTimeout(total=25)) as r:
        if r.status != 200:
            return None, f"Сервис курсов не ответил (код {r.status})."
        try:
            data = await r.json(content_type=None)
        except Exception:
            return None, "Не смог разобрать ответ сервиса курсов."
    valute = data.get("Valute") or {}
    day = str(data.get("Date") or "")[:10]
    if day:
        year, month, day_num = day.split("-")
        day = f"{day_num}.{month}.{year}"
    lines = []
    for code, info in valute.items():
        if codes and code not in codes:
            continue
        try:
            value = float(info.get("Value")) / float(info.get("Nominal") or 1)
        except (TypeError, ValueError):
            continue
        name = CBR_NAMES.get(code, info.get("Name") or code)
        lines.append(f"{name} ({code}) — {value:.2f} ₽")
    if not lines:
        return None, "Не нашёл курсы в ответе."
    head = f"Курсы ЦБ РФ на {day}:" if day else "Курсы ЦБ РФ:"
    return head + "\n" + "\n".join(lines), None


def _clean_html(html):
    html = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?is)<br\s*/?>", "\n", html)
    html = re.sub(r"(?is)</(p|div|li|h[1-6])>", "\n", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
                .replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'"))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


async def fetch_page(session, url, limit=6000):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as r:
        if r.status != 200:
            return None, f"Сайт ответил кодом {r.status}."
        ctype = r.headers.get("Content-Type", "")
        if "text" not in ctype and "html" not in ctype:
            return None, f"По ссылке не текстовая страница ({ctype or 'без типа'})."
        raw = await r.read()
    charset = "utf-8"
    match = re.search(r"charset=([\w-]+)", ctype, re.IGNORECASE)
    if match:
        charset = match.group(1)
    else:
        head = raw[:2000].decode("ascii", "ignore")
        match = re.search(r'charset=["\']?([\w-]+)', head, re.IGNORECASE)
        if match:
            charset = match.group(1)
        elif "windows-1251" in head.lower():
            charset = "windows-1251"
    try:
        html = raw.decode(charset, "ignore")
    except LookupError:
        html = raw.decode("utf-8", "ignore")
    title_match = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    title = _clean_html(title_match.group(1)) if title_match else url
    text = _clean_html(html)[:limit]
    return {"url": url, "title": title, "text": text}, None


def load_reminders():
    try:
        if REMIND_FILE.exists():
            data = json.loads(REMIND_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


def save_reminders(items):
    try:
        REMIND_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def parse_delay(text):
    text = (text or "").lower()
    match = re.search(r"(\d+)\s*(сек|мин|час|дн|день|недел)", text)
    if match:
        value = int(match.group(1))
        unit = match.group(2)
        factor = 1
        if unit.startswith("мин"):
            factor = 60
        elif unit.startswith("час"):
            factor = 3600
        elif unit.startswith(("дн", "день")):
            factor = 86400
        elif unit.startswith("недел"):
            factor = 604800
        return value * factor
    match = re.search(r"\bв\s+(\d{1,2}):(\d{2})\b", text)
    if match:
        now = time.localtime()
        hour, minute = int(match.group(1)), int(match.group(2))
        target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hour, minute, 0, 0, 0, -1))
        if target <= time.time():
            target += 86400
        return int(target - time.time())
    return None


def parse_reminder(text):
    text = text or ""
    delay = parse_delay(text)
    if not delay:
        return None
    body = re.sub(r"^.*?напомни\w*\s*(мне\s*)?(через\s*)?\d+\s*[\wа-яё]*(\s+|$)", "", text, flags=re.IGNORECASE).strip()
    body = re.sub(r"^.*?\bв\s+\d{1,2}:\d{2}\s*", "", body, flags=re.IGNORECASE).strip()
    body = re.sub(r"^(что|о|про|насчёт|насчет)\s+", "", body, flags=re.IGNORECASE).strip(" .,:;-")
    return delay, (body or "напоминание")


def human_delay(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} сек"
    if seconds < 3600:
        return f"{seconds // 60} мин"
    if seconds < 86400:
        return f"{seconds // 3600} ч"
    return f"{seconds // 86400} дн"


def poll_from_text(text):
    text = text or ""
    body = re.sub(r"^.*?(опрос|голосован\w*)\s*[:\-—]?\s*", "", text, flags=re.IGNORECASE).strip()
    if not body:
        return None
    parts = [p.strip() for p in re.split(r"[|/;]|,(?=\s*\S)", body) if p.strip()]
    question = parts[0]
    options = parts[1:6]
    if not options:
        return None
    return question, options


REACTIONS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]


def roll_dice(text):
    text = (text or "").lower()
    if "монет" in text or "орёл" in text or "орел" in text or "решка" in text:
        return "Монетка: " + random.choice(["орёл", "решка"])
    match = re.search(r"(\d+)\s*[dд]\s*(\d+)", text)
    if match:
        count = min(int(match.group(1)), 10)
        sides = max(2, min(int(match.group(2)), 100))
        rolls = [random.randint(1, sides) for _ in range(count)]
        return f"Кубики {count}d{sides}: {rolls} (сумма {sum(rolls)})"
    match = re.search(r"(\d+)\s*(?:кубик|кост)", text)
    count = min(int(match.group(1)), 10) if match else 1
    rolls = [random.randint(1, 6) for _ in range(count)]
    if count == 1:
        return f"Кубик: {rolls[0]}"
    return f"Кубики: {rolls} (сумма {sum(rolls)})"


def load_list(path):
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


def save_list(path, items):
    try:
        path.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def read_document(raw, filename, limit=18000):
    """Текст из PDF/DOCX/TXT. Возвращает (текст, ошибка)."""
    import io

    name = (filename or "").lower()
    try:
        if name.endswith(".pdf"):
            from PyPDF2 import PdfReader

            reader = PdfReader(io.BytesIO(raw))
            chunks = []
            for page in reader.pages[:40]:
                try:
                    chunks.append(page.extract_text() or "")
                except Exception:
                    continue
            text = "\n".join(chunks)
        elif name.endswith(".docx"):
            import docx

            document = docx.Document(io.BytesIO(raw))
            parts = [p.text for p in document.paragraphs if p.text.strip()]
            for table in document.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text.strip() for cell in row.cells))
            text = "\n".join(parts)
        elif name.endswith((".txt", ".md", ".csv", ".log")):
            text = raw.decode("utf-8", "ignore")
        else:
            return None, f"Формат {name or 'без расширения'} не поддерживаю. Умею PDF, DOCX, TXT."
    except Exception as e:
        return None, f"Не смог прочитать файл: {e}"
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text:
        return None, "В файле нет текста (возможно, это скан или картинки)."
    return text[:limit], None


def format_discord(text):
    """Приводит markdown модели к тому, что Discord реально красиво показывает."""
    if not text:
        return text
    lines = text.replace("\r\n", "\n").split("\n")
    out = []
    table = []

    def flush_table():
        if not table:
            return
        rows = [row for row in table if row.strip()]
        clean = []
        for row in rows:
            cells = [c.strip() for c in row.strip().strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            clean.append(cells)
        if clean:
            width = len(clean[0]) if clean else 0
            widths = [0] * width
            for cells in clean:
                for i, cell in enumerate(cells[:width]):
                    widths[i] = max(widths[i], len(cell))
            block = []
            for cells in clean:
                block.append(" | ".join((cells[i] if i < len(cells) else "").ljust(widths[i])
                                         for i in range(width)))
            out.append("```\n" + "\n".join(block) + "\n```")
        table.clear()

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            table.append(line)
            continue
        flush_table()
        if re.match(r"^#{1,6}\s+", stripped):
            title = re.sub(r"^#{1,6}\s+", "", stripped).strip()
            out.append(f"**{title}**")
        elif stripped in ("---", "***", "___"):
            out.append("—" * 12)
        else:
            out.append(line.rstrip())
    flush_table()

    text = "\n".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def load_json(path, default=None):
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, (dict, list)) else (default if default is not None else {})
    except Exception:
        pass
    return default if default is not None else {}


def save_json(path, data):
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
