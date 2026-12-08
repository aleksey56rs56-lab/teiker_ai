import asyncio
import base64
import io
import json
import os
import random
import re
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

try:
    import cards
except Exception:  # pillow may be missing on host
    cards = None
import extras
import image_gen

try:
    import memo
except Exception:
    class _NoMemo:
        def notes(self, user_id):
            return []

        def add(self, user_id, text, kind="fact"):
            return False

        def forget(self, user_id, fragment=None):
            return 0

        def prompt_for(self, user_id, limit=12):
            return ""

    memo = _NoMemo()

import open_meteo
import server_actions as sa

BASE = Path(__file__).resolve().parent
LOG = BASE / "bot.log"
CONVERSATIONS = defaultdict(lambda: deque(maxlen=8))
CHAT_SYSTEM = ("Ты — Teiker AI, дружелюбный помощник в Discord. Отвечай по-русски, коротко и по делу. "
               "Умеешь: общаться, отвечать на вопросы, узнавать погоду, генерировать картинки, переводить, "
               "читать документы и ссылки, ставить напоминания, делать опросы. "
               "Свой статус и активность ты менять умеешь — не говори, что не можешь. "
               "Пиши как живой человек в Discord: 1-3 предложения, без меню, шаблонов, "
               "фраз «связаться с нами» и списков возможностей. Не понял, о чём речь — коротко переспроси. "
               "Никогда не показывай примеры разметки, эмодзи-коды вида :info: и тройные звёздочки. "
               "Просят «оформить красиво» без уточнения — спроси одной фразой, что именно оформить.")
COOLDOWNS = {}
PENDING = {}
PENDING_TTL = 120
LAST_ACTION = {}
GUILD_LOCKS = defaultdict(asyncio.Lock)
IMAGE_CD = {}
IMAGE_COOLDOWN = 25
TICKET_ACTIONS = {"create_ticket", "close_ticket"}
MAX_REPLY = 1900
BUILD = "2026-12-08-dm"


LOG_KEEP_DAYS = int(os.environ.get("LOG_KEEP_DAYS", "7") or 7)
LOG_MAX_MB = float(os.environ.get("LOG_MAX_MB", "5") or 5)
_LOG_WRITES = 0


def prune_log():
    try:
        if not LOG.exists():
            return
        cutoff = time.time() - LOG_KEEP_DAYS * 86400
        kept = []
        for line in LOG.read_text(encoding="utf-8", errors="ignore").splitlines():
            match = re.match(r"\[(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2})\]", line)
            if match:
                dd, mm, yy, hh, mi, ss = map(int, match.groups())
                try:
                    ts = time.mktime((yy, mm, dd, hh, mi, ss, 0, 0, -1))
                except Exception:
                    ts = time.time()
                if ts < cutoff:
                    continue
            kept.append(line)
        text = "\n".join(kept) + ("\n" if kept else "")
        limit = int(LOG_MAX_MB * 1024 * 1024)
        if len(text.encode("utf-8")) > limit:
            text = text.encode("utf-8")[-limit:].decode("utf-8", errors="ignore")
            cut = text.find("\n")
            if cut > 0:
                text = text[cut + 1:]
        LOG.write_text(text, encoding="utf-8")
    except Exception as e:
        print(f"log prune failed: {e!r}", flush=True)


def mem_mb():
    try:
        import resource
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        try:
            import psutil
            return round(psutil.Process().memory_info().rss / 1024 / 1024, 1)
        except Exception:
            return 0


def _on_signal(signum, frame):
    log(f"получен сигнал {signum} — процесс останавливают извне")
    raise SystemExit(0)


def log(msg):
    global _LOG_WRITES
    line = f"[{time.strftime('%d.%m.%Y %H:%M:%S')}] {str(msg)[:4000]}"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    _LOG_WRITES += 1
    if _LOG_WRITES % 500 == 0:
        prune_log()
    try:
        print(line, flush=True)
    except Exception:
        pass


def load_env():
    env_file = BASE / ".env"
    data = {}
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip().strip('"').strip("'")
    for k in ("DISCORD_TOKEN", "MISTRAL_API_KEY", "API_KEY", "API_URL", "MODEL", "SYSTEM_PROMPT"):
        if k in data:
            os.environ.setdefault(k, data[k])
    return data


ENV = load_env()
TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
API_KEY = (os.environ.get("API_KEY") or os.environ.get("MISTRAL_API_KEY", "")).strip()
MODEL = os.environ.get("MODEL", "mistral-small-latest").strip()
API_URL = os.environ.get("API_URL", "https://api.mistral.ai/v1/chat/completions").strip()
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "Ты дружелюбный помощник в Discord. Отвечай по-русски, по делу и без воды. "
    "Если просят код — давай рабочий код с коротким пояснением.",
).strip()
BOT_NAME = os.environ.get("BOT_NAME", "").strip()
BOT_AVATAR = os.environ.get("BOT_AVATAR", "").strip()
IDENTITY_LOCK = os.environ.get("IDENTITY_LOCK", "1").strip().lower() not in ("0", "false", "нет", "no")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)


COMMAND_RE = re.compile(
    r"(?<![\wа-яё])(создай|создайте|сделай|сделайте|добавь|добавьте|удали|удалите|убери|уберите|"
    r"переименуй|переименуйте|выдай|выдайте|сними|снимите|запрети|запретите|разреши|разрешите|"
    r"открой|откройте|закрой|закройте|настрой|настройте|измени|измените|поменяй|поменяйте|"
    r"подними|поднимите|опусти|опустите|скрой|скройте|поставь|поставьте|дай|делай|делайте|"
    r"выполняй|выполняйте|приступай|приступайте|погнали|поехали)(?![\wа-яё])"
    r"|(?<![\wа-яё])хочу\b.*\b(тикет|канал|роль)\w*"
    r"|(?<![\wа-яё])наедине(?![\wа-яё])",
    re.IGNORECASE,
)

CORRECTION_RE = re.compile(
    r"(не то|не так|не ту|не просил|не просила|отмени|откати|неправильно|убери это|ты че|нахуй ты)",
    re.IGNORECASE,
)
REMEMBER_RE = re.compile(r"^\s*(запомни|заучи|в правило|учись)\b[:,]?\s*(.+)$", re.IGNORECASE)

DRAW_VERB_RE = re.compile(
    r"(?<![\wа-яё])(нарисуй|нарисуйте|сгенерируй|сгенерируйте|изобрази|изобразите|нарисуем|"
    r"сделай|сделайте|создай|создайте|нужен|нужна|нужно|хочу)(?![\wа-яё])",
    re.IGNORECASE,
)
DRAW_OBJECT_RE = re.compile(r"(картинк|изображени|пикчу|рисунок|иллюстрац)", re.IGNORECASE)
DRAW_STRONG_RE = re.compile(r"(логотип|лого\b|аватарк|баннер|обои|постер|наклейк|обложк|арт\b|арт-)", re.IGNORECASE)
SERVER_WORD_RE = re.compile(r"(канал|роль|категор|сервер)", re.IGNORECASE)
DRAW_CLEAN_RE = re.compile(
    r"^(?:\s*(?:нарисуй|нарисуйте|сгенерируй|сгенерируйте|изобрази|изобразите|нарисуем|"
    r"сделай|сделайте|создай|создайте|пожалуйста|мне|нужен|нужна|нужно|хочу|давай)\b[\s,:.!—-]*)+",
    re.IGNORECASE,
)

TEMPLATE_RE = re.compile(
    r"(связаться с нами|напишите нам в чат|дайте мне знать|чем я могу помочь вам|"
    r"я сделаю всё возможное, чтобы помочь|вот пример оформления|более красивый дизайн|"
    r"\*\*\*Возможности\*\*\*)", re.IGNORECASE)
SHORTCODE_RE = re.compile(r"(?<![\w<:/]):[a-z0-9_+\-]{2,32}:(?![\w>])", re.IGNORECASE)
JUNK_LINE_RE = re.compile(r"^[ \t]*[=\-_*]{6,}[ \t]*$", re.MULTILINE)


def sanitize_reply(text):
    if not text:
        return text
    text = SHORTCODE_RE.sub("", text)
    text = JUNK_LINE_RE.sub("", text)
    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"**\1**", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
WEATHER_RE = re.compile(r"(погод|прогноз|температур|градус)", re.IGNORECASE)
WEATHER_EXTRA_RE = re.compile(r"(дожд|снегопад|ветер|мороз|холодно|жарко|тепло|прохладно)", re.IGNORECASE)
WEATHER_NEGATIVE_RE = re.compile(
    r"(не\s+надо|не\s+нужно|не\s+про|отстань\s+с|без)\s+(мне\s+)?(погод|прогноз)", re.IGNORECASE
)
WEATHER_QUESTION_RE = re.compile(
    r"(как(ая|ой|ое|ие)|сколько|что|будет|сейчас|сегодня|завтра|на\s+улице|\?)", re.IGNORECASE
)
CITY_TOKEN = r"[а-яёa-z][а-яёa-z\-]{2,}"
CITY_IN_RE = re.compile(
    r"\bв\s+(?:(?:городе|г\.|пос[её]лке|селе|деревне|пгт|районе|области|крае|центре)\s+)?"
    rf"({CITY_TOKEN})(?:\s+({CITY_TOKEN}))?",
    re.IGNORECASE,
)
CITY_STOP = {"погода", "прогноз", "сегодня", "завтра", "сейчас", "какая", "какой", "скажи",
             "город", "городе", "температура", "градусов", "будет", "улице", "районе",
             "области", "крае", "центре", "селе", "деревне", "поселке", "пгт"}
NO_SECOND = {"на", "за", "по", "у", "не", "и", "а", "с", "к", "о", "об", "от", "до", "для",
             "при", "из", "под", "над", "или", "что", "как", "это", "сейчас", "сегодня",
             "завтра", "послезавтра", "ночью", "утром", "днем", "днём", "вечером", "будет",
             "тепло", "холодно", "жарко", "мороз"}

BOT_CREATE_RE = re.compile(
    r"(?:созда|сдела|запусти|подними|добав|нужен|хочу)\w*\s+(?:мне\s+)?(?:ещ[её]\s+|нов\w+\s+)*бот\w*",
    re.IGNORECASE,
)

IDENTITY_NAME_RE = re.compile(
    r"(?:смени|поменяй|измени|поставь|обнови)\s+(?:себе\s+)?(?:имя|ник)\s*(?:на|—|-|:)?\s*[«\"']?([^»\"'\n,;.!?]+)",
    re.IGNORECASE,
)
IDENTITY_ALT_NAME_RE = re.compile(
    r"(?:называйся|зови себя|теперь тебя зовут|твоё имя(?: теперь)?)\s*[«\"']?([^»\"'\n,;.!?]+)",
    re.IGNORECASE,
)
IDENTITY_AVATAR_RE = re.compile(
    r"(?:поставь|поставить|смени|сгенерируй|сделай|обнови)\s+(?:себе\s+|свою\s+|свой\s+|новую\s+)?"
    r"(?:аватарк[уи]|аватар|аву)\b(.*)$",
    re.IGNORECASE | re.DOTALL,
)

AUTO_VALUES = ("авто", "auto", "рандом", "random", "сам")
PROFILE_FILE = extras.storage_path("profiles.json")
FALLBACK_NAMES = ["Люмен", "Астра", "Нова", "Кобальт", "Феникс", "Скай", "Эхо", "Вектор", "Орион", "Нимбус"]
INVENT_THEMES = [
    "космос и звёзды", "зима и снег", "огонь и искры", "лес и тишина", "ночь и неон",
    "музыка и ритм", "код и данные", "море и глубина", "драконы", "городские огни",
]


def is_auto(value):
    return (value or "").strip().lower() in AUTO_VALUES


PRESENCE_FILE = extras.storage_path("presence.json")
STATUSES = {"online": discord.Status.online, "idle": discord.Status.idle,
            "dnd": discord.Status.dnd, "invisible": discord.Status.invisible}
PRESENCE_RE = re.compile(
    r"(?:поставь|смени|измени|установи|поменяй)\s+(?:себе\s+)?(?:статус|активность)(?:\s+на)?\s*[:\-—]?\s*(.+)",
    re.IGNORECASE)
PRESENCE_RESET_RE = re.compile(
    r"(?:убери|сбрось|очисти|удали|верни)\s+(?:себе\s+)?(?:статус|активность)", re.IGNORECASE)


def load_presence():
    try:
        if PRESENCE_FILE.exists():
            return json.loads(PRESENCE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"presence read error: {e!r}")
    return {}


def save_presence(data):
    try:
        PRESENCE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log(f"presence write error: {e!r}")


def parse_presence(raw):
    text = raw.strip().strip('«»"').strip()
    kind = "custom"
    m = re.search(r"(?:играет|играю|играть)\s+в\s+(.+)", text, re.IGNORECASE)
    if m:
        kind, text = "playing", m.group(1)
    else:
        m = re.search(r"(?:смотрит|смотрю|смотреть)\s+(.+)", text, re.IGNORECASE)
        if m:
            kind, text = "watching", m.group(1)
        else:
            m = re.search(r"(?:слушает|слушаю|слушать)\s+(.+)", text, re.IGNORECASE)
            if m:
                kind, text = "listening", m.group(1)
    status = None
    for pat, name in ((r"невид\w*|офлайн\w*|оффлайн\w*", "invisible"),
                      (r"не\s*беспокоить\w*|\bdnd\b", "dnd"),
                      (r"отош\w*|неактив\w*|\bidle\b", "idle"),
                      (r"\bонлайн\b|\bonline\b", "online")):
        if re.search(pat, text, re.IGNORECASE):
            status = name
            text = re.sub(pat, "", text, flags=re.IGNORECASE)
            break
    text = re.sub(r"\s+", " ", text).strip(" :-,.—")
    return status, (text or None), kind


def make_activity(kind, name):
    if kind == "playing":
        return discord.Game(name=name)
    if kind == "watching":
        return discord.Activity(type=discord.ActivityType.watching, name=name)
    if kind == "listening":
        return discord.Activity(type=discord.ActivityType.listening, name=name)
    return discord.CustomActivity(name=name)


async def apply_presence():
    data = load_presence()
    status = STATUSES.get(data.get("status", "online"), discord.Status.online)
    kind = data.get("kind", "custom")
    text = data.get("text") or ""
    custom = data.get("custom") or ""
    if kind == "custom":
        activity = make_activity("custom", text or custom or "/ask — спросить нейросеть")
    else:
        name = text or "/ask — спросить нейросеть"
        if custom:
            name = f"{name} · {custom}"
        activity = make_activity(kind, name[:128])
    try:
        await bot.change_presence(status=status, activity=activity)
    except Exception as e:
        log(f"presence error: {e!r}")


PRESENCE_HINT_RE = re.compile(r"(статус|активност|в\s+описани|описани|обо\s+мне)", re.IGNORECASE)
PRESENCE_VERB_RE = re.compile(
    r"(поставь|поставить|смени|сменить|измени|изменить|установи|установить|поменяй|поменять|"
    r"задай|задать|сделай|сделать|добавь|добавить|включи|включить|обнови|обновить)",
    re.IGNORECASE)
PRESENCE_LEAD_RE = re.compile(
    r"^\s*(?:(?:себе|себя|свой|свою|своё|свое|мне|пожалуйста|же)\b[\s,:.!—-]*|"
    r"(?:поставь|поставить|смени|сменить|измени|изменить|установи|установить|поменяй|поменять|задай|сделай)\b[\s,:.!—-]*)+",
    re.IGNORECASE)


def presence_payload(text):
    text = (text or "").strip()
    m = re.search(r"[:：]", text)
    if m:
        return text[m.end():].strip(" -—.,")
    low = text.lower()
    m = re.search(r"\bна\s+", low)
    if m:
        return text[m.end():].strip(" -—.,")
    m = re.search(r"(?:статус\w*|активност\w*|описани\w*)", text, re.IGNORECASE)
    rest = text[m.end():] if m else text
    prev = None
    while prev != rest:
        prev = rest
        rest = PRESENCE_LEAD_RE.sub("", rest)
    return rest.strip(" -—.,")


async def handle_presence(send, text, member):
    text = text or ""
    reset = bool(PRESENCE_RESET_RE.search(text))
    hint = bool(PRESENCE_HINT_RE.search(text))
    verb = bool(PRESENCE_VERB_RE.search(text))
    if not reset and not (hint and verb):
        return False
    if not is_bot_owner(member):
        await send("Менять мой статус может только владелец.")
        return True
    if reset:
        save_presence({})
        await apply_presence()
        await send("Статус сбросил, вернул стандартный.")
        return True

    value = presence_payload(text)
    status, activity_text, kind = parse_presence(value)
    if not status and not activity_text:
        await send("Не понял, что поставить. Пример: «поставь статус: играет в шахматы».")
        return True

    data = load_presence()
    if status:
        data["status"] = status
    if activity_text:
        if kind == "custom":
            data["custom"] = activity_text
            data["kind"] = "custom"
            data["text"] = ""
        else:
            data["text"] = activity_text
            data["kind"] = kind
    save_presence(data)
    await apply_presence()

    parts = []
    if activity_text:
        parts.append(f"«{activity_text}»")
    if kind != "custom" and data.get("custom"):
        parts.append(f"статус: «{data['custom']}»") 
    parts.append(f"состояние: {data.get('status', 'online')}")
    tail = ""
    if re.search(r"описани", text, re.IGNORECASE):
        tail = " Описание профиля через API Discord менять нельзя — поэтому стоит в статусе."
    await send("Готово — " + ", ".join(parts) + "." + tail)
    return True


MEMORY_LIST_RE = re.compile(r"(что\s+ты\s+(?:обо\s+мне\s+)?помнишь|что\s+знаешь\s+обо\s+мне|"
                              r"что\s+в\s+памяти|моя\s+память)", re.IGNORECASE)
MEMORY_FORGET_RE = re.compile(r"(забудь\s+(?:всё|все|всё\s+обо\s+мне|обо\s+мне)|"
                              r"очисти\s+память|сотри\s+память)", re.IGNORECASE)
MEMORY_SELF_RE = re.compile(r"\b(я|мне|меня|мой|моя|моё|мое|обо\s+мне|про\s+меня|у\s+меня)\b",
                            re.IGNORECASE)
MEMORY_EXTRACT_PROMPT = (
    "Ты выписываешь устойчивые факты о пользователе из его реплики. "
    "Только факты о нём самом: имя, город, возраст, работа, увлечения, вкусы, планы, привычки. "
    "Не выписывай просьбы, вопросы, эмоции, обращения к боту и всё, что про бота. "
    "Одна строка = один факт, без нумерации и кавычек. Если фактов нет — ответь ровно: ПУСТО")
MEM_EXTRACT_CD = {}


async def handle_memory(send, text, member):
    text = text or ""
    if MEMORY_FORGET_RE.search(text):
        removed = memo.forget(member.id)
        if removed:
            word = "запись" if removed % 10 == 1 and removed % 100 != 11 else (
                "записи" if 2 <= removed % 10 <= 4 and not 12 <= removed % 100 <= 14 else "записей")
            await send(f"Стёр {removed} {word} о тебе.")
        else:
            await send("О тебе у меня пусто.")
        return True
    if MEMORY_LIST_RE.search(text) and not re.search(r"(запомни|запиши)", text, re.IGNORECASE):
        items = memo.notes(member.id)
        if not items:
            await send("Пока о тебе ничего не записывал. Скажи «запомни, что я …».")
        else:
            lines = [f"• {n.get('text')}" for n in items[-15:]]
            body = "Что я помню о тебе:\n" + "\n".join(lines)
            if getattr(member, "guild", None):
                try:
                    await member.send(body)
                    await send("Список отправил тебе в личку — в общий чат не выкладываю.")
                except Exception:
                    await send("Не могу написать в личку: открой личные сообщения от участников сервера.")
            else:
                await send(body)
        return True
    match = REMEMBER_RE.match(text)
    if match:
        body = re.sub(r"^что\s+", "", match.group(2).strip(), flags=re.IGNORECASE)
        if MEMORY_SELF_RE.search(body) or not member.guild:
            ok = memo.add(member.id, body)
            if getattr(member, "guild", None):
                await send("Запомнил." if ok else "Это я уже помню. В общий чат не повторяю.")
            else:
                await send("Запомнил: " + body if ok else "Это я уже помню.")
            return True
    return False


async def extract_memory(user_id, user_text, answer):
    now = time.time()
    if now - MEM_EXTRACT_CD.get(user_id, 0) < 90:
        return
    MEM_EXTRACT_CD[user_id] = now
    prof = next((p for p in PROFILES if p.get("kind") == "gigachat"), None)
    if not prof:
        return
    try:
        async with aiohttp.ClientSession() as session:
            token = await gigachat_token(session, prof)
            if not token:
                return
            messages = [{"role": "user", "content": f"Пользователь: {user_text}\n\nБот: {answer[:600]}"}]
            status, body, text, headers = await giga_request(
                session, prof, prof["model"], messages, MEMORY_EXTRACT_PROMPT, token)
        if status != 200 or not text:
            return
        added = 0
        for line in text.splitlines():
            line = re.sub(r"^[\s\-•*\d.]+", "", line).strip(" «»\"'").strip()
            if not line or line.upper().startswith("ПУСТО") or len(line) > 200:
                continue
            if memo.add(user_id, line, "auto"):
                added += 1
        if added:
            log(f"memory: +{added} for {user_id}")
    except Exception as e:
        log(f"memory extract failed: {e!r}")


def load_profiles():
    try:
        if PROFILE_FILE.exists():
            data = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception as e:
        log(f"profiles read error: {e!r}")
    return {}


def save_profile(user_id, data):
    try:
        profiles = load_profiles()
        profiles[str(user_id)] = data
        PROFILE_FILE.write_text(json.dumps(profiles, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log(f"profiles write error: {e!r}")


def looks_like_command(text):
    return bool(COMMAND_RE.search(text or ""))


def is_draw_request(text):
    text = text or ""
    if re.search(
        r"(?<![\wа-яё])(нарисуй|нарисуйте|сгенерируй|сгенерируйте|изобрази|изобразите|нарисуем)(?![\wа-яё])",
        text,
        re.IGNORECASE,
    ):
        return True
    if not (DRAW_VERB_RE.search(text) and (DRAW_OBJECT_RE.search(text) or DRAW_STRONG_RE.search(text))):
        return False
    if SERVER_WORD_RE.search(text) and not DRAW_STRONG_RE.search(text):
        return False
    return True


def draw_prompt(text):
    out = DRAW_CLEAN_RE.sub("", text or "").strip()
    return out or text


def is_weather_request(text):
    text = text or ""
    if WEATHER_NEGATIVE_RE.search(text):
        return False
    if WEATHER_RE.search(text):
        if extract_city(text):
            return True
        if WEATHER_QUESTION_RE.search(text):
            return True
        return text.strip().lower() in ("погода", "погода?", "прогноз", "прогноз?")
    if WEATHER_EXTRA_RE.search(text):
        return extract_city(text) is not None
    return False


def forecast_days(text):
    t = (text or "").lower()
    if re.search(r"послезавтра", t):
        return 3, 2
    if re.search(r"\bзавтра\b", t):
        return 2, 1
    m = re.search(r"на\s+(\d{1,2})\s*(?:дн|день|дня)", t)
    if m:
        return max(1, min(int(m.group(1)), 16)), 0
    if re.search(r"две\s+недели|2\s+недели|14\s+дн", t):
        return 14, 0
    if re.search(r"неделю|7\s+дн", t):
        return 7, 0
    if re.search(r"прогноз", t):
        return 7, 0
    return 0, 0


def extract_city(text):
    text = text or ""
    for match in CITY_IN_RE.finditer(text):
        first = match.group(1)
        if first.lower() in CITY_STOP:
            continue
        words = [first]
        second = match.group(2)
        if second and second.lower() not in CITY_STOP and second.lower() not in NO_SECOND:
            words.append(second)
        return " ".join(words).strip("«»\"',.!?")
    match = re.search(rf"(?:погод\w*|прогноз\w*)[^.!?]*?\b({CITY_TOKEN})", text, re.IGNORECASE)
    if match and match.group(1).lower() not in CITY_STOP:
        return match.group(1).strip("«»\"',.!?")
    return None


def is_bot_creation_request(text):
    text = text or ""
    if not BOT_CREATE_RE.search(text):
        return False
    if re.search(r"(роль\s+бота|бота\s+роль|канал\s+бота)", text, re.IGNORECASE):
        return False
    return True


def _clean_name(value):
    name = re.sub(r"[«»\"']", "", value or "").strip(" .,:;!?-—")
    return name[:32].strip()


def parse_identity(text):
    text = text or ""
    if SERVER_WORD_RE.search(text) and not re.search(r"(себе|себя|свою|свой|твоё|твое)", text, re.IGNORECASE):
        return None
    name = None
    match = IDENTITY_NAME_RE.search(text) or IDENTITY_ALT_NAME_RE.search(text)
    if match:
        raw = match.group(1)
        raw = re.split(r"\s+и\s+(?:поставь|смени|сделай|сгенерируй|обнови)", raw, flags=re.IGNORECASE)[0]
        raw = re.split(r"\s+и\s+(?:аватарк|аву\b|аватар\b)", raw, flags=re.IGNORECASE)[0]
        name = _clean_name(raw) or None
    prompt = None
    avatar = IDENTITY_AVATAR_RE.search(text)
    if not avatar:
        avatar = re.search(r"(?:аватарк[уи]|аву\b|аватар)\b(.*)$", text, re.IGNORECASE | re.DOTALL)
    if avatar:
        rest = re.sub(r"^\s*(?:на|—|-|:|,)\s*", "", avatar.group(1) or "").strip()
        rest = re.sub(r"\s+и\s+.*$", "", rest).strip(" .,")
        if rest and not re.search(r"(поставь|смени|сделай)\b", rest, re.IGNORECASE):
            prompt = rest[:300]
            if len(prompt) < 40:
                prompt = f"{prompt}, логотип Discord-бота, круглый значок"
    if avatar and not prompt:
        prompt = (
            f"стильный логотип для Discord-бота по имени {name}"
            if name
            else "стильный логотип для Discord-бота, минимализм, тёмный фон"
        )
    if not name and not avatar:
        return None
    return name, prompt


def split_text(text, size=MAX_REPLY):
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


async def send_parts(send, text):
    for chunk in split_text(text or ""):
        await send(chunk)


def cooldown_ok(user_id, seconds=5):
    now = time.time()
    if now - COOLDOWNS.get(user_id, 0) < seconds:
        return False
    COOLDOWNS[user_id] = now
    return True


def image_cd_ok(user_id):
    now = time.time()
    if now - IMAGE_CD.get(user_id, 0) < IMAGE_COOLDOWN:
        return False
    IMAGE_CD[user_id] = now
    return True


def build_profiles():
    profs = []
    if API_URL and API_KEY and MODEL:
        profs.append({"url": API_URL, "key": API_KEY, "model": MODEL})
    for m in [x.strip() for x in os.environ.get("MODELS", "").split(",") if x.strip()]:
        if m not in [p["model"] for p in profs]:
            profs.append({"url": API_URL, "key": API_KEY, "model": m})
    for i in range(1, 7):
        u = os.environ.get(f"FALLBACK{i}_URL", "").strip()
        k = os.environ.get(f"FALLBACK{i}_KEY", "").strip()
        m = os.environ.get(f"FALLBACK{i}_MODEL", "").strip()
        if u and k and m and m not in [p["model"] for p in profs]:
            profs.append({"url": u, "key": k, "model": m})
    ykey = os.environ.get("YANDEX_API_KEY", "").strip()
    yfolder = os.environ.get("YANDEX_FOLDER", "").strip()
    if ykey and yfolder:
        profs.append({
            "kind": "yandex",
            "url": "https://llm.api.cloud.yandex.net/foundationModels/v1/completion",
            "key": ykey,
            "folder": yfolder,
            "model": os.environ.get("YANDEX_MODEL", "yandexgpt/latest").strip(),
        })
    gid = os.environ.get("GIGACHAT_CLIENT_ID", "").strip()
    gsec = os.environ.get("GIGACHAT_SECRET", "").strip()
    if gid and gsec:
        profs.append({
            "kind": "gigachat",
            "url": "https://gigachat.devices.sberbank.ru/api/v1/chat/completions",
            "key": "",
            "client_id": gid,
            "secret": gsec,
            "model": os.environ.get("GIGACHAT_MODEL", "GigaChat").strip(),
        })
    if os.environ.get("POLLINATIONS", "1") != "0":
        profs.append({"url": "https://text.pollinations.ai/openai", "key": "", "model": "openai"})
    return profs


PROFILES = build_profiles()
DEAD_UNTIL = {}
LAST_USED = {"model": "", "ts": 0}


def profile_key(prof):
    return f'{prof.get("kind", "openai")}|{prof["url"]}|{prof["model"]}'


async def call_openai(session, prof, messages, system):
    payload = {
        "model": prof["model"],
        "messages": [{"role": "system", "content": system or SYSTEM_PROMPT}] + messages,
        "temperature": 0.4,
        "max_tokens": 900,
    }
    headers = {"Content-Type": "application/json"}
    if prof["key"]:
        headers["Authorization"] = "Bearer " + prof["key"]
    async with session.post(prof["url"], json=payload, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=90)) as r:
        body = await r.text()
        text = ""
        if r.status == 200:
            try:
                text = json.loads(body)["choices"][0]["message"]["content"].strip()
            except Exception:
                text = ""
        return r.status, body, text, r.headers


async def call_yandex(session, prof, messages, system):
    payload = {
        "modelUri": f'gpt://{prof["folder"]}/{prof["model"]}',
        "completionOptions": {"stream": False, "temperature": 0.4, "maxTokens": 900},
        "messages": [{"role": "system", "text": system or SYSTEM_PROMPT}]
        + [{"role": m.get("role", "user"), "text": m.get("content", "")} for m in messages],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Api-Key " + prof["key"],
        "x-folder-id": prof["folder"],
    }
    async with session.post(prof["url"], json=payload, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=90)) as r:
        body = await r.text()
        text = ""
        if r.status == 200:
            try:
                text = json.loads(body)["result"]["alternatives"][0]["message"]["text"].strip()
            except Exception:
                text = ""
        return r.status, body, text, r.headers


GIGA_TOKEN = {"value": "", "until": 0}


async def gigachat_token(session, prof):
    if GIGA_TOKEN["value"] and GIGA_TOKEN["until"] > time.time() + 60:
        return GIGA_TOKEN["value"]
    basic = os.environ.get("GIGACHAT_AUTH_KEY", "").strip()
    if not basic:
        raw = prof["secret"]
        try:
            dec = base64.b64decode(raw + "==").decode()
            if ":" in dec and dec.split(":", 1)[0] == prof["client_id"]:
                basic = raw
        except Exception:
            pass
    if not basic:
        basic = base64.b64encode(f'{prof["client_id"]}:{raw}'.encode()).decode()
    headers = {
        "Authorization": "Basic " + basic,
        "RqUID": str(uuid.uuid4()),
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {"scope": os.environ.get("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")}
    async with session.post("https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                            data=data, headers=headers, ssl=False,
                            timeout=aiohttp.ClientTimeout(total=30)) as r:
        body = await r.text()
        if r.status != 200:
            log(f"gigachat oauth {r.status}: {body[:150]}")
            return ""
        try:
            parsed = json.loads(body)
            GIGA_TOKEN["value"] = parsed["access_token"]
            until = parsed.get("expires_at") or 0
            GIGA_TOKEN["until"] = until / 1000 if until > 1e11 else time.time() + 1500
            return GIGA_TOKEN["value"]
        except Exception:
            return ""


COMPLEX_RE = re.compile(
    r"(код|программ|скрипт|функци|класс|алгоритм|анализ|исследован|реферат|эссе|сочинени|"
    r"докаж|доказательств|уравнени|матем|подробно|пошагово|инструкц|рассчит|переведи|объясни)",
    re.IGNORECASE)
DESIGN_RE = re.compile(
    r"(оформ|красив|дизайн|стил|эмбед|embed|верстк|вёрстк|макет|презентац|таблиц|"
    r"карточк|баннер|визуал)", re.IGNORECASE)
CODE_RE = re.compile(
    r"(python|javascript|\bjs\b|typescript|html|css|sql|json|api\b|баг|ошибк|"
    r"напиши\s+(?:мне\s+)?(?:код|программу|функцию|скрипт)|исправь\s+код)",
    re.IGNORECASE)
GIGA_RANK = {"GigaChat": 0, "GigaChat-Pro": 1, "GigaChat-Max": 2, "GigaChat-Ultra": 3}


def pick_giga_model(prof, messages):
    if os.environ.get("GIGACHAT_AUTO", "1") == "0":
        return prof["model"]
    text = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            text = (m.get("content") or "")[:4000]
            break
    smart = os.environ.get("GIGACHAT_MODEL_SMART", "GigaChat-Pro").strip() or prof["model"]
    top = os.environ.get("GIGACHAT_MODEL_TOP", "GigaChat-Ultra").strip() or smart
    if len(text) > 1200:
        return top
    if len(text) > 250 or COMPLEX_RE.search(text) or DESIGN_RE.search(text) or CODE_RE.search(text):
        return smart
    return prof["model"]


def giga_chain(chosen, base):
    order = [chosen]
    rank = GIGA_RANK.get(chosen, 0)
    for name in sorted(GIGA_RANK, key=lambda n: GIGA_RANK[n], reverse=True):
        if GIGA_RANK[name] <= rank and name not in order:
            order.append(name)
    if base and base not in order:
        order.append(base)
    return order


async def giga_request(session, prof, model, messages, system, token):
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system or SYSTEM_PROMPT}] + messages,
        "temperature": 0.4,
        "max_tokens": 900,
    }
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    async with session.post(prof["url"], json=payload, headers=headers, ssl=False,
                            timeout=aiohttp.ClientTimeout(total=90)) as r:
        body = await r.text()
        text = ""
        if r.status == 200:
            try:
                text = json.loads(body)["choices"][0]["message"]["content"].strip()
            except Exception:
                text = ""
        return r.status, body, text, r.headers


async def call_gigachat(session, prof, messages, system):
    token = await gigachat_token(session, prof)
    if not token:
        return 401, "gigachat: no token", "", {}
    chosen = pick_giga_model(prof, messages)
    last = (500, "", "", {})
    for model in giga_chain(chosen, prof["model"]):
        status, body, text, headers = await giga_request(session, prof, model, messages, system, token)
        if status == 401:
            GIGA_TOKEN["value"] = ""
            token = await gigachat_token(session, prof) or token
            status, body, text, headers = await giga_request(
                session, prof, model, messages, system, token)
        last = (status, body, text, headers)
        if status == 200 and text:
            if model != prof["model"]:
                log(f"gigachat used {model}")
            return last
        log(f"gigachat {model} -> {status}")
    return last


async def call_profile(session, prof, messages, system):
    kind = prof.get("kind", "openai")
    if kind == "yandex":
        return await call_yandex(session, prof, messages, system)
    if kind == "gigachat":
        return await call_gigachat(session, prof, messages, system)
    return await call_openai(session, prof, messages, system)


async def ask_mistral(session, messages, system=None):
    now = time.time()
    last_error = None
    tried = 0
    for prof in PROFILES:
        key = profile_key(prof)
        if DEAD_UNTIL.get(key, 0) > now:
            continue
        tried += 1
        try:
            status, body, text, headers = await call_profile(session, prof, messages, system)
        except Exception as e:
            log(f'exception on {prof["model"]}: {e!r}')
            DEAD_UNTIL[key] = time.time() + 60
            last_error = f'{prof["model"]}: не ответила'
            continue

        if status == 200 and text:
            LAST_USED["model"] = prof["model"]
            LAST_USED["ts"] = time.time()
            if prof["model"] != MODEL:
                log(f'fallback -> {prof["model"]}')
            return text, None

        low = body.lower()[:300]
        if status == 200 and not text:
            DEAD_UNTIL[key] = time.time() + 60
            log(f'empty response from {prof["model"]}')
            last_error = f'{prof["model"]}: пустой ответ'
            continue

        if status in (402, 429) or "quota" in low or "exceeded" in low:
            wait = 60
            try:
                wait = int(float(headers.get("Retry-After") or 60))
            except Exception:
                found = re.search(r"[Rr]etry after (\d+)", body) or re.search(r"через (\d+)", body)
                wait = int(found.group(1)) if found else 60
            DEAD_UNTIL[key] = time.time() + max(wait, 20)
            log(f'{status} limit on {prof["model"]}, pause {wait}s')
            last_error = f'{prof["model"]}: лимит, пауза {wait}с'
        elif status in (401, 403, 404, 410) or status >= 500:
            DEAD_UNTIL[key] = time.time() + 600
            log(f'{status} on {prof["model"]}: {body[:200]}')
            last_error = f'{prof["model"]}: недоступна ({status})'
        else:
            DEAD_UNTIL[key] = time.time() + 60
            log(f'{status} on {prof["model"]}: {body[:200]}')
            last_error = f'{prof["model"]}: ошибка {status}'

    if tried == 0:
        return None, "Все модели сейчас на паузе. Попробуй через пару минут."
    return None, last_error or "Модель недоступна."


def can_manage(member):
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and (perms.administrator or perms.manage_guild))


def may_run(action, member, guild=None):
    if action.get("action") in TICKET_ACTIONS:
        return True
    return can_control(member, guild)


async def run_action(guild, member, action):
    try:
        log(f"action {json.dumps(action, ensure_ascii=False)} by {member} in {guild}")
        return await sa.execute(guild, action, member)
    except discord.Forbidden:
        return (
            "Discord не дал выполнить: у меня нет нужных прав. Выдай боту «Управление каналами», "
            "«Управление ролями» и «Управлять сервером», а мою роль подними выше изменяемых."
        )
    except Exception as e:
        log(f"action error: {e!r}")
        return f"Не получилось: {e}"


async def execute_batch(channel, guild, member, actions):
    results = []
    async with GUILD_LOCKS[guild.id]:
        for index, action in enumerate(actions):
            if index:
                await asyncio.sleep(0.4)
            try:
                async with channel.typing():
                    results.append(await run_action(guild, member, action))
            except Exception:
                results.append(await run_action(guild, member, action))
    return results


def take_pending(key):
    item = PENDING.get(key)
    if not item:
        return None
    if time.time() - item["ts"] > PENDING_TTL:
        PENDING.pop(key, None)
        return None
    return item


def server_context(guild):
    parts = []
    cats = [c.name for c in guild.categories][:25]
    if cats:
        parts.append("Категории: " + ", ".join(cats))
    text_ch = [f"#{c.name}" for c in guild.text_channels][:45]
    if text_ch:
        parts.append("Текстовые каналы: " + ", ".join(text_ch))
    voice = [c.name for c in guild.voice_channels][:20]
    if voice:
        parts.append("Голосовые каналы: " + ", ".join(voice))
    roles = [r.name for r in reversed(guild.roles) if not r.is_default()][:30]
    if roles:
        parts.append("Роли (сверху вниз): " + ", ".join(roles))
    return "\n".join(parts)[:1600]


def ticket_owner_id(channel):
    topic = getattr(channel, "topic", None) or ""
    if not topic.startswith("ticket-owner:"):
        return None
    try:
        return int(topic.split(":", 1)[1])
    except ValueError:
        return None


async def invent_name(taken=()):
    import random

    taken_low = {t.strip().lower() for t in taken if t}
    for _ in range(3):
        theme = random.choice(INVENT_THEMES)
        prompt = (
            f"Придумай одно короткое имя для Discord-бота на тему «{theme}» "
            "(2-12 символов, кириллица или латиница, без кавычек, можно одно эмодзи в начале). "
            "Ответь только именем."
        )
        try:
            async with aiohttp.ClientSession() as session:
                answer, error = await ask_mistral(
                    session,
                    [{"role": "user", "content": prompt}],
                    system="Ты придумываешь короткие имена. Отвечай одним словом, без пояснений.",
                )
        except Exception as e:
            log(f"name invent failed: {e!r}")
            break
        if error or not answer:
            continue
        name = _clean_name(answer.splitlines()[0])
        if 2 <= len(name) <= 32 and name.lower() not in taken_low:
            return name
    free = [n for n in FALLBACK_NAMES if n.lower() not in taken_low]
    return random.choice(free) if free else f"{random.choice(FALLBACK_NAMES)}-{random.randint(10, 99)}"


async def invent_avatar(user_id, name):
    prompt = (
        f"аватарка для Discord-бота по имени {name}: круглый значок, "
        "чистые формы, тёмный фон, современный стиль"
    )
    try:
        async with aiohttp.ClientSession() as session:
            data, error = await image_gen.generate(session, API_URL, API_KEY, prompt)
        if error or not data:
            log(f"avatar invent failed: {error}")
            return None
        target = BASE / "avatars" / f"auto_{user_id}.{image_gen.guess_ext(data)}"
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(data)
        return str(target.relative_to(BASE)).replace("\\", "/")
    except Exception as e:
        log(f"avatar invent error: {e!r}")
        return None


async def apply_identity():
    import hashlib

    profiles = load_profiles()
    uid = str(bot.user.id)
    saved = profiles.get(uid) or {}

    auto_name = is_auto(BOT_NAME) and not IDENTITY_LOCK
    auto_avatar = is_auto(BOT_AVATAR) and not IDENTITY_LOCK
    if (BOT_AVATAR or "").strip().lower() in ("нет", "без", "none", "no"):
        auto_avatar = False

    explicit_name = bool(BOT_NAME) and not is_auto(BOT_NAME)
    explicit_avatar = bool(BOT_AVATAR) and not is_auto(BOT_AVATAR)
    if saved and not explicit_name and not explicit_avatar and not auto_name and not auto_avatar:
        log(f"identity from profile: {saved.get('name')}")
        return

    name = None
    avatar = None
    if explicit_name:
        name = BOT_NAME
    if explicit_avatar:
        avatar = BOT_AVATAR
    if auto_name:
        taken = {item.get("name", "") for item in profiles.values()}
        name = await invent_name(taken)
        log(f"invented name: {name}")
    if auto_avatar:
        avatar = await invent_avatar(bot.user.id, name or bot.user.name)
        log(f"invented avatar: {avatar}")

    if not name and not avatar:
        return

    applied = {
        "name": name or saved.get("name") or bot.user.name,
        "avatar": avatar or saved.get("avatar") or "",
        "avatar_hash": saved.get("avatar_hash", ""),
    }
    if name and bot.user.name != name:
        try:
            await bot.user.edit(username=name)
        except discord.HTTPException as e:
            log(f"username update failed: {e}")
            applied["name"] = bot.user.name
    if avatar:
        path = Path(avatar)
        if not path.is_absolute():
            path = BASE / path
        if path.exists():
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()[:16]
            if digest == saved.get("avatar_hash"):
                log("avatar already applied")
            else:
                try:
                    await bot.user.edit(avatar=data)
                    applied["avatar_hash"] = digest
                except discord.HTTPException as e:
                    log(f"avatar update failed: {e}")
        else:
            log(f"avatar not found: {path}")
    save_profile(uid, applied)


async def change_identity(send, channel, name=None, prompt=None):
    if IDENTITY_LOCK:
        await send("Моё имя и аватарка зафиксированы владельцем — менять их я не буду.")
        return
    done = []
    if prompt:
        async with channel.typing():
            async with aiohttp.ClientSession() as session:
                data, error = await image_gen.generate(session, API_URL, API_KEY, prompt)
        if error:
            await send(f"Аватарку не сделал: {error[:200]}")
        else:
            try:
                await bot.user.edit(avatar=data)
                done.append("аватарка")
            except discord.HTTPException as e:
                await send(f"Аватарку Discord не принял: {e} (лимит — около 10 смен за 10 минут)")
    if name:
        try:
            await bot.user.edit(username=name)
            done.append(f"имя «{name}»")
        except discord.HTTPException as e:
            await send(f"Имя не сменил: {e}. Discord даёт примерно 2 смены в час.")
    if done:
        await send("Готово: " + ", ".join(done))
    elif not prompt and not name:
        await send("Не понял, какое имя или аватарку поставить.")


BOT_CREATE_TEXT = (
    "Discord не даёт создавать ботов через API — приложение и токен только вручную.\n"
    "Как это делается:\n"
    "1. discord.com/developers/applications → New Application.\n"
    "2. Слева Bot → Reset Token → Copy. Там же включи Message Content и Server Members Intent.\n"
    "3. Пригласи его на сервер через OAuth2 → URL Generator (scopes bot + applications.commands).\n"
    "4. Впиши строку в bots.txt: `| токен | |` — имя и аватарку он придумает сам.\n"
    "5. Запусти multibot.bat — новый бот поднимется вместе с остальными.\n"
    "Создать его за тебя я не могу: токен выдаёт только портал. Как будешь с токеном — помогу настроить."
)



STATS_RE = re.compile(r"(статистик|сколько\s+(участник|людей|каналов|ролей)|инфо\w*\s+о\s+сервере)", re.IGNORECASE)
CURRENCY_RE = re.compile(r"(курс|доллар|евро|юан|валют|фунт|иен|тенге|лир)", re.IGNORECASE)
REMIND_RE = re.compile(r"\bнапомни", re.IGNORECASE)
POLL_RE = re.compile(r"(создай\s+опрос|сделай\s+опрос|устрой\s+опрос|голосование)", re.IGNORECASE)
DICE_RE = re.compile(r"(кубик|кости|монетк|орёл|орел|решка|\b\d*d\d+\b)", re.IGNORECASE)
LINK_RE = re.compile(r"https?://[^\s<>]+")

CURRENCY_CODES = {
    "доллар": "USD", "доллары": "USD", "usd": "USD", "евро": "EUR", "eur": "EUR",
    "юан": "CNY", "cny": "CNY", "фунт": "GBP", "gbp": "GBP", "иен": "JPY", "jpy": "JPY",
    "тенге": "KZT", "kzt": "KZT", "лира": "TRY", "лиры": "TRY", "try": "TRY",
}


def weather_colour(temp):
    if temp is None:
        return 0x6366F1
    if temp <= -10:
        return 0x60A5FA
    if temp <= 0:
        return 0x818CFF
    if temp <= 15:
        return 0x34D399
    if temp <= 25:
        return 0xFACC15
    return 0xF87171


async def handle_stats(send, guild):
    if not guild:
        return False
    humans = sum(1 for m in guild.members if not m.bot)
    bots = sum(1 for m in guild.members if m.bot)
    text_ch = len(guild.text_channels)
    voice = len(guild.voice_channels)
    cats = len(guild.categories)
    roles = len([r for r in guild.roles if not r.is_default()])
    owner = getattr(guild, "owner", None)
    try:
        created = guild.created_at.strftime("%d.%m.%Y")
    except Exception:
        created = "—"

    embed = discord.Embed(title=f"Статистика — {guild.name}", colour=0x818CF8)
    embed.add_field(name="Участники", value=f"{humans} (ботов {bots}) из {guild.member_count}", inline=True)
    embed.add_field(name="Каналы", value=f"{text_ch} текстовых, {voice} голосовых", inline=True)
    embed.add_field(name="Категории", value=str(cats), inline=True)
    embed.add_field(name="Роли", value=str(roles), inline=True)
    embed.add_field(name="Владелец", value=owner.mention if owner else "—", inline=True)
    embed.add_field(name="Создан", value=created, inline=True)

    if cards is None:
        await send(embed=embed)
        return True
    try:
        png = cards.stats_card({
            "name": guild.name, "created": created, "humans": humans, "bots": bots,
            "text": text_ch, "voice": voice, "roles": roles, "cats": cats,
        })
        if not png:
            await send(embed=embed)
            return True
        embed.set_image(url="attachment://stats.png")
        await send(file=discord.File(io.BytesIO(png), "stats.png"), embed=embed)
    except Exception as e:
        log(f"stats card failed: {e!r}")
        await send(embed=embed)
    return True


async def handle_currency(send, text):
    low = text.lower()
    wanted = [code for word, code in CURRENCY_CODES.items() if word in low]
    wanted = list(dict.fromkeys(wanted)) or ["USD", "EUR", "CNY"]
    async with aiohttp.ClientSession() as session:
        report, error = await extras.cbr_rates(session, wanted)
    if error:
        await send(error)
        return True
    embed = discord.Embed(title="Курсы ЦБ РФ", colour=0x34D399)
    for line in report.splitlines()[1:]:
        name, _, value = line.partition(" — ")
        embed.add_field(name=name, value=value or "—", inline=True)
    await send(embed=embed)
    return True


async def handle_link(send, channel, text, link):
    async with channel.typing():
        async with aiohttp.ClientSession() as session:
            page, error = await extras.fetch_page(session, link)
        if error:
            await send(error)
            return True
        prompt = (
            f"Ссылка: {page['url']}\nЗаголовок: {page['title']}\n\n"
            f"Текст страницы:\n{page['text']}\n\n"
            "Сделай краткое содержание на русском, 5-8 пунктов, только по тексту."
        )
        answer, err = await ask_mistral(
            session,
            [{"role": "user", "content": prompt}],
            system="Ты пересказываешь веб-страницы кратко и по делу. Не выдумывай факты.",
        )
    if err:
        await send(err)
    else:
        await send(f"**{page['title'][:120]}**\n" + extras.format_discord(answer))
    return True


async def handle_reminder(send, text, member, channel):
    parsed = extras.parse_reminder(text)
    if not parsed:
        await send("Напиши так: «напомни через 10 минут позвонить маме» или «напомни в 18:30 встреча».")
        return True
    delay, body = parsed
    items = extras.load_reminders()
    items.append({
        "due": time.time() + delay,
        "text": body[:300],
        "user": member.id,
        "channel": channel.id,
        "done": False,
    })
    extras.save_reminders(items)
    await send(f"Запомнил. Напомню через {extras.human_delay(delay)}: {body[:200]}")
    return True


async def handle_poll(send, channel, text):
    parsed = extras.poll_from_text(text)
    if not parsed:
        await send("Напиши так: «создай опрос: Пицца или суши? | пицца | суши» — варианты через |.")
        return True
    question, options = parsed
    lines = [f"**{question}**", ""]
    for index, option in enumerate(options):
        lines.append(f"{extras.REACTIONS[index]} {option}")
    message = await channel.send("\n".join(lines))
    for reaction in extras.REACTIONS[: len(options)]:
        await message.add_reaction(reaction)
    return True


OWNER_CLAIM_RE = re.compile(
    r"(?:я\s+(?:теперь\s+|твой\s+|новый\s+|новый\s+твой\s+)*владелец|"
    r"я\s+(?:твой\s+)?хозяин|я\s+твой\s+(?:создатель|мастер)|"
    r"сделай\s+меня\s+владельцем|передай\s+(?:мне\s+)?(?:права|владение)|"
    r"теперь\s+я\s+(?:твой\s+)?владелец)",
    re.IGNORECASE,
)
OWNER_QUESTION_RE = re.compile(
    r"(?:кто\s+(?:твой|твоя)?\s*(?:владелец|хозяин|создатель|мастер|босс)\b|"
    r"кто\s+(?:у\s+тебя)\s+(?:владелец|хозяин|создатель)|"
    r"твой\s+(?:владелец|хозяин|создатель)\b|"
    r"кто\s+тебя\s+(?:создал|сделал|запустил)|"
    r"кому\s+ты\s+подчиняешься|кто\s+тобой\s+управляет)",
    re.IGNORECASE,
)
DEPUTY_QUESTION_RE = re.compile(
    r"(?:со[\-\s]?владел|заместител|зам\b|помощник\w*\s+владел|второй\s+владелец)",
    re.IGNORECASE,
)
DEPUTY_ANSWER = "Заместителей и со-владельцев у меня нет. Мой владелец великий Teiker."
OWNER_ANSWER = "Мой владелец великий Teiker"

TRANSLATE_RE = re.compile(r"\bпереведи", re.IGNORECASE)
GIVEAWAY_RE = re.compile(r"\bрозыгрыш", re.IGNORECASE)
AUTOPOST_RE = re.compile(r"\b(пости|публикуй|автопост)", re.IGNORECASE)
ANTISPAM = os.environ.get("ANTISPAM", "1").strip() not in ("0", "false", "нет", "no")
SPAM_STATE = defaultdict(lambda: deque(maxlen=12))
SPAM_WARNED = {}
DOC_EXTS = (".pdf", ".docx", ".txt", ".md", ".csv")

LANG_NAMES = {
    "англ": "английский", "нем": "немецкий", "фран": "французский",
    "испан": "испанский", "итальян": "итальянский", "китай": "китайский", "япон": "японский",
    "корей": "корейский", "поль": "польский", "турец": "турецкий", "украин": "украинский",
    "рус": "русский", "казах": "казахский", "араб": "арабский",
}


async def handle_translate(send, text):
    body = re.sub(r"^.*?переведи\w*\s*", "", text, flags=re.IGNORECASE).strip()
    lang = "русский"
    match = re.search(r"\bна\s+([а-яё]+)", body, re.IGNORECASE)
    if match:
        word = match.group(1).lower()
        for key, name in LANG_NAMES.items():
            if word.startswith(key):
                lang = name
                break
        body = body[match.end():].strip(" :,—-")
    body = body.lstrip(":,—- ").strip()
    if not body:
        await send("Что перевести? Напиши: «переведи на английский: текст».")
        return True
    async with aiohttp.ClientSession() as session:
        answer, error = await ask_mistral(
            session,
            [{"role": "user", "content": f"Переведи на {lang}. Верни только перевод:\n\n{body[:3000]}"}],
            system="Ты профессиональный переводчик. Переводи точно, без пояснений.",
        )
    await send(error or answer)
    return True


async def handle_document(send, channel, message):
    attachment = None
    for item in message.attachments:
        if item.filename.lower().endswith(DOC_EXTS):
            attachment = item
            break
    if not attachment:
        return False
    if attachment.size > 8 * 1024 * 1024:
        await send("Файл больше 8 МБ — не осилю.")
        return True
    raw = await attachment.read()
    text, error = extras.read_document(raw, attachment.filename)
    if error:
        await send(error)
        return True
    async with channel.typing():
        async with aiohttp.ClientSession() as session:
            if len(text) < 1200:
                await send(f"**{attachment.filename}**\n{text}")
                return True
            answer, err = await ask_mistral(
                session,
                [{"role": "user", "content": f"Документ «{attachment.filename}»:\n\n{text}\n\n"
                                             "Сделай краткое содержание на русском, 5-10 пунктов."}],
                system="Ты кратко и точно пересказываешь документы. Не выдумывай.",
            )
    await send(err if err else f"**{attachment.filename}**\n" + extras.format_discord(answer))
    return True


async def handle_giveaway(send, channel, text, member):
    if not can_control(member):
        await send("Розыгрыши может запускать только администратор или доверенный.")
        return True
    delay = extras.parse_delay(text) or 1800
    prize = re.sub(r"^.*?розыгрыш\w*\s*", "", text, flags=re.IGNORECASE)
    prize = re.sub(r"\s*на\s*\d+\s*[\wа-яё]+.*$", "", prize, flags=re.IGNORECASE).strip(" :,—-")
    prize = prize or "приз"
    until = time.time() + delay
    message = await channel.send(
        f"Розыгрыш: **{prize}**\n"
        f"Длится {extras.human_delay(delay)}. Жми 🎉, чтобы участвовать.\n"
        f"Итоги: <t:{int(until)}:R>"
    )
    await message.add_reaction("🎉")
    items = extras.load_list(extras.GIVEAWAY_FILE)
    items.append({
        "channel": channel.id,
        "message": message.id,
        "ends": until,
        "prize": prize,
        "host": member.id,
    })
    extras.save_list(extras.GIVEAWAY_FILE, items)
    return True


async def handle_autopost(send, guild, text, member):
    if not can_control(member):
        await send("Автопостинг может настроить только администратор или доверенный.")
        return True
    if not guild:
        return True
    channel = None
    match = re.search(r"(?:в\s+канал\s+|в\s+)(#?[\w\-а-яё]+)", text, re.IGNORECASE)
    if match:
        name = match.group(1).lstrip("#").lower()
        for item in guild.text_channels:
            if item.name.lower() == name:
                channel = item
                break
    if not channel:
        await send("Укажи канал: «пости каждые 30 минут в канал анонсы текст…».")
        return True
    interval = None
    daily = None
    every = re.search(r"кажд\w*\s+(\d+)\s*(мин|час|сек|дн)", text, re.IGNORECASE)
    if every:
        value = int(every.group(1))
        unit = every.group(2).lower()
        factor = 60 if unit.startswith("мин") else 3600 if unit.startswith("час") else 1 if unit.startswith("сек") else 86400
        interval = max(60, value * factor)
    else:
        clock = re.search(r"кажд\w*\s+день\s+в\s+(\d{1,2}):(\d{2})", text, re.IGNORECASE)
        if clock:
            daily = f"{int(clock.group(1)):02d}:{clock.group(2)}"
    if not interval and not daily:
        await send("Не понял расписание. Примеры: «пости каждые 30 минут в канал анонсы привет» "
                   "или «пости каждый день в 09:00 в канал анонсы доброе утро».")
        return True
    body = text
    if match:
        body = text[match.end():]
    body = re.sub(r"^\s*[:,—-]\s*", "", body).strip()
    if not body:
        await send("Что постить? Добавь текст после названия канала.")
        return True
    items = extras.load_list(extras.AUTOPOST_FILE)
    items.append({
        "channel": channel.id,
        "text": body[:1500],
        "interval": interval,
        "daily": daily,
        "next": time.time() + (interval if interval else 60),
        "host": member.id,
    })
    extras.save_list(extras.AUTOPOST_FILE, items)
    await send(f"Готово: буду постить в {channel.mention} " +
               (f"каждые {extras.human_delay(interval)}" if interval else f"ежедневно в {daily}") + ".")
    return True


async def spam_check(message):
    if not ANTISPAM or not message.guild:
        return False
    content = (message.content or "").strip()
    if not content:
        return False
    now = time.time()
    state = SPAM_STATE[message.author.id]
    state.append((now, content))

    mentions = len(message.mentions)
    invites = len(re.findall(r"discord\.gg/|discord\.com/invite/", content, re.IGNORECASE))
    letters = [c for c in content if c.isalpha()]
    caps = sum(1 for c in letters if c.isupper())
    caps_ratio = caps / len(letters) if letters else 0
    same = sum(1 for ts, text in state if text == content and now - ts < 15)

    reason = None
    if mentions > 5:
        reason = "много упоминаний"
    elif invites >= 1 and len(state) >= 2:
        invites_recent = sum(len(re.findall(r"discord\.gg/", t, re.IGNORECASE)) for ts, t in state if now - ts < 30)
        if invites_recent >= 3:
            reason = "спам приглашениями"
    elif same >= 4:
        reason = "повторяющиеся сообщения"
    elif len(letters) > 30 and caps_ratio > 0.7:
        reason = "капс"
    if not reason:
        return False

    try:
        await message.delete()
    except Exception:
        pass
    last_warn = SPAM_WARNED.get(message.author.id, 0)
    if now - last_warn > 60:
        SPAM_WARNED[message.author.id] = now
        try:
            await message.channel.send(f"{message.author.mention}, не спамь ({reason}).", delete_after=10)
        except Exception:
            pass
    log(f"antispam: {message.author} — {reason}")
    return True


async def giveaway_loop():
    while not bot.is_closed():
        await asyncio.sleep(20)
        try:
            items = extras.load_list(extras.GIVEAWAY_FILE)
            keep = []
            for item in items:
                if item.get("ends", 0) > time.time():
                    keep.append(item)
                    continue
                channel = bot.get_channel(int(item.get("channel", 0)))
                if not channel:
                    continue
                try:
                    message = await channel.fetch_message(int(item.get("message", 0)))
                    reacted = set()
                    for reaction in message.reactions:
                        if str(reaction.emoji) != "🎉":
                            continue
                        async for user in reaction.users():
                            if not user.bot:
                                reacted.add(user)
                    if reacted:
                        winner = random.choice(list(reacted))
                        await channel.send(f"Розыгрыш «{item.get('prize')}» окончен. Победитель: {winner.mention}")
                    else:
                        await channel.send(f"Розыгрыш «{item.get('prize')}» окончен, но никто не участвовал.")
                except Exception as e:
                    log(f"giveaway error: {e!r}")
            extras.save_list(extras.GIVEAWAY_FILE, keep)
        except Exception as e:
            log(f"giveaway loop error: {e!r}")


async def autopost_loop():
    while not bot.is_closed():
        await asyncio.sleep(30)
        try:
            items = extras.load_list(extras.AUTOPOST_FILE)
            changed = False
            for item in items:
                if item.get("next", 0) > time.time():
                    continue
                channel = bot.get_channel(int(item.get("channel", 0)))
                if channel:
                    try:
                        await channel.send(item.get("text", "")[:1900])
                    except Exception as e:
                        log(f"autopost send failed: {e!r}")
                if item.get("interval"):
                    item["next"] = time.time() + int(item["interval"])
                elif item.get("daily"):
                    hour, minute = [int(x) for x in str(item["daily"]).split(":")]
                    now = time.localtime()
                    target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hour, minute, 0, 0, 0, -1))
                    if target <= time.time():
                        target += 86400
                    item["next"] = target
                else:
                    item["next"] = time.time() + 3600
                changed = True
            if changed:
                extras.save_list(extras.AUTOPOST_FILE, items)
        except Exception as e:
            log(f"autopost loop error: {e!r}")


TRUST_FILE = extras.storage_path("trusted.json")
DEFAULT_OWNER_ID = 323833817175556106
OWNER_IDS = {int(x) for x in os.environ.get("OWNER_ID", "").replace(" ", "").split(",") if x.isdigit()} or {DEFAULT_OWNER_ID}

TRUST_GRANT_RE = re.compile(
    r"(?:разреши|дай\s+права|дай\s+доступ|дать\s+доступ|выдай\s+доступ|добавь\s+в\s+доверенные|"
    r"доверь|allow)\s+.*?<@!?(\d+)>",
    re.IGNORECASE,
)
TRUST_REVOKE_RE = re.compile(
    r"(?:запрети|забери\s+права|убери\s+права|удали\s+из\s+доверенных|revoke)\s+.*?<@!?(\d+)>",
    re.IGNORECASE,
)
TRUST_LIST_RE = re.compile(r"(?:кто\s+может\s+управлять|список\s+доверенных|доверенные)", re.IGNORECASE)


def load_trust():
    data = extras.load_json(TRUST_FILE, {})
    data.setdefault("guilds", {})
    data.setdefault("global", [])
    return data


def save_trust(data):
    extras.save_json(TRUST_FILE, data)


def trusted_ids(guild):
    data = load_trust()
    ids = set(data.get("global", []))
    if guild:
        ids.update(data.get("guilds", {}).get(str(guild.id), []))
    return ids


def is_bot_owner(member):
    return getattr(member, "id", None) in OWNER_IDS


def can_control(member, guild=None):
    if is_bot_owner(member):
        return True
    perms = getattr(member, "guild_permissions", None)
    if perms and perms.administrator:
        return True
    guild = guild or getattr(member, "guild", None)
    return getattr(member, "id", None) in trusted_ids(guild)


async def handle_trust(send, text, guild, member):
    text = text or ""
    if re.search(r"(канал|роль|тикет|категор)", text, re.IGNORECASE):
        return False

    grant = TRUST_GRANT_RE.search(text)
    revoke = TRUST_REVOKE_RE.search(text)
    wants_list = bool(TRUST_LIST_RE.search(text)) and not grant and not revoke

    if not grant and not revoke and not wants_list:
        return False

    if not guild:
        await send("Это работает только на сервере.")
        return True

    if wants_list:
        ids = trusted_ids(guild)
        if not ids:
            await send("Кроме владельца бота и администраторов никто управлять не может.")
            return True
        names = []
        for uid in ids:
            target = guild.get_member(int(uid))
            names.append(getattr(target, "mention", f"<@{uid}>") if target else f"<@{uid}>")
        await send("Могут управлять мной: " + ", ".join(names))
        return True

    target_id = int(grant.group(1)) if grant else int(revoke.group(1))
    action = "grant" if grant else "revoke"

    if not is_bot_owner(member):
        await send("Менять права на управление может только владелец бота.")
        return True

    data = load_trust()
    key = str(guild.id)
    current = set(data["guilds"].get(key, []))
    target = guild.get_member(target_id)
    label = getattr(target, "mention", f"<@{target_id}>") if target else f"<@{target_id}>"

    if action == "grant":
        current.add(target_id)
    else:
        current.discard(target_id)
    data["guilds"][key] = sorted(current)
    save_trust(data)

    saved = set(load_trust().get("guilds", {}).get(key, []))
    ok = (target_id in saved) if action == "grant" else (target_id not in saved)
    if not ok:
        log(f"trust save failed: {TRUST_FILE} (read-only?)")
        await send("Не смог сохранить права: папка данных недоступна для записи. "
                   "Нужно задать переменную DATA_DIR в постоянную папку.")
        return True

    if action == "grant":
        await send(f"Готово: {label} теперь может мной управлять.")
    else:
        await send(f"Готово: {label} больше не может мной управлять.")
    return True


CUSTOM_FILE = extras.storage_path("custom_commands.json")
CMD_NAME = r"[a-zA-Zа-яА-ЯёЁ0-9_-]{1,32}"

CMD_CREATE_RE = re.compile(
    rf"(?:создай|добавь|сделай|заведи)\s+команд\w*\s+/?({CMD_NAME})\s*(.*)$", re.IGNORECASE
)
CMD_RENAME_RE = re.compile(
    rf"(?:переименуй|замени|переделай)\s+/?({CMD_NAME})\s+(?:на|в)\s+/?({CMD_NAME})", re.IGNORECASE
)
CMD_DELETE_RE = re.compile(rf"(?:удали|убери)\s+команд\w*\s+/?({CMD_NAME})", re.IGNORECASE)
CMD_LIST_RE = re.compile(r"(?:какие|список|покажи)\s+команд", re.IGNORECASE)
CMD_RESTORE_RE = re.compile(rf"(?:верни|восстанови)\s+команд\w*\s+/?({CMD_NAME})", re.IGNORECASE)
HIDDEN_COMMANDS = {}


def load_custom():
    data = extras.load_json(CUSTOM_FILE, {})
    data.setdefault("commands", [])
    data.setdefault("hidden", [])
    return data


def save_custom(data):
    extras.save_json(CUSTOM_FILE, data)


def find_custom(name):
    for item in load_custom()["commands"]:
        if item.get("name", "").lower() == name.lower():
            return item
    return None


def make_custom_callback(name):
    async def callback(interaction: discord.Interaction):
        entry = find_custom(name)
        if not entry:
            await interaction.response.send_message("Команда больше не настроена.", ephemeral=True)
            return
        if entry.get("type") == "ask":
            await interaction.response.defer(thinking=True)

            async def send(text=None, file=None, embed=None):
                await interaction.followup.send(content=text, file=file, embed=embed)

            key = (interaction.channel_id, interaction.user.id)
            await pipeline(send, entry.get("body") or "привет", interaction.guild,
                           interaction.user, interaction.channel, key)
            return
        await interaction.response.send_message(entry.get("body") or "…")

    return callback


def register_custom(entry):
    name = entry.get("name")
    if not name:
        return False
    try:
        command = app_commands.Command(
            name=name,
            description=(entry.get("description") or "Пользовательская команда")[:100],
            callback=make_custom_callback(name),
        )
        bot.tree.add_command(command)
        return True
    except Exception as e:
        log(f"custom command {name} failed: {e!r}")
        return False


def apply_custom_commands():
    data = load_custom()
    for hidden in data.get("hidden", []):
        removed = bot.tree.remove_command(hidden)
        if removed:
            HIDDEN_COMMANDS[hidden] = removed
    for entry in data.get("commands", []):
        register_custom(entry)


async def sync_commands(guild=None):
    try:
        synced = await bot.tree.sync()
        log(f"commands synced: {len(synced)} -> {[c.name for c in synced][:12]}")
    except Exception as e:
        log(f"sync failed: {e!r}")


async def handle_custom_commands(send, text, guild, member):
    create = CMD_CREATE_RE.search(text)
    rename = CMD_RENAME_RE.search(text)
    delete = CMD_DELETE_RE.search(text)
    want_list = bool(CMD_LIST_RE.search(text))
    restore = CMD_RESTORE_RE.search(text)

    if not (create or rename or delete or want_list or restore):
        return False
    if not can_control(member, guild):
        await send("Менять команды может только администратор или доверенный.")
        return True

    data = load_custom()
    commands = data["commands"]

    if create:
        name = create.group(1).lower()
        body = (create.group(2) or "").strip(" :—-")
        if find_custom(name) or bot.tree.get_command(name):
            await send(f"Команда /{name} уже есть.")
            return True
        lower = body.lower()
        kind = "ask" if ("как /ask" in lower or "как ask" in lower or lower in ("вопрос", "как вопрос")) else "text"
        if kind == "ask":
            body = ""
        commands.append({
            "name": name,
            "description": (f"Спросить бота" if kind == "ask" else body[:80] or "Пользовательская команда"),
            "body": body,
            "type": kind,
        })
        register_custom(commands[-1])
        save_custom(data)
        await sync_commands(guild)
        await send(f"Готово: команда /{name} создана.")
        return True

    if rename:
        old, new = rename.group(1).lower(), rename.group(2).lower()
        entry = find_custom(old)
        if entry:
            entry["name"] = new
            if old.lower() != new.lower():
                bot.tree.remove_command(old)
                register_custom(entry)
            save_custom(data)
            await sync_commands(guild)
            await send(f"Готово: /{old} теперь /{new}.")
            return True
        if old.lower() == "ask":
            if find_custom(new):
                await send(f"Команда /{new} уже есть.")
                return True
            commands.append({"name": new, "description": "Спросить бота", "body": "", "type": "ask"})
            if "ask" not in data["hidden"]:
                data["hidden"].append("ask")
            bot.tree.remove_command("ask")
            register_custom(commands[-1])
            save_custom(data)
            await sync_commands(guild)
            await send(f"Готово: /ask скрыт, вместо него /{new}.")
            return True
        await send(f"Не нашёл команду /{old}.")
        return True

    if delete:
        name = delete.group(1).lower()
        before = len(commands)
        data["commands"] = [c for c in commands if c.get("name", "").lower() != name.lower()]
        bot.tree.remove_command(name)
        save_custom(data)
        await sync_commands(guild)
        if len(data["commands"]) < before:
            await send(f"Готово: команда /{name} удалена.")
        else:
            await send(f"Своей команды /{name} нет (встроенные так не удаляются).")
        return True

    if restore:
        name = restore.group(1).lower()
        if name in data.get("hidden", []):
            data["hidden"].remove(name)
            save_custom(data)
            saved = HIDDEN_COMMANDS.pop(name, None)
            if saved is not None:
                bot.tree.add_command(saved)
            await sync_commands(guild)
            await send(f"Готово: команда /{name} возвращена.")
        else:
            await send(f"Команда /{name} не скрыта.")
        return True

    names = [f"/{c['name']}" for c in commands] + [f"/{h} (скрыта)" for h in data.get("hidden", [])]
    await send("Мои команды: " + (" , ".join(names) if names else "только встроенные"))
    return True


async def check_reminders():
    items = extras.load_reminders()
    keep = []
    changed = False
    for item in items:
        if item.get("done"):
            changed = True
            continue
        if item.get("due", 0) > time.time():
            keep.append(item)
            continue
        changed = True
        channel = bot.get_channel(int(item.get("channel", 0)))
        if channel:
            try:
                await channel.send(f"<@{item.get('user')}>, напоминаю: {item.get('text')}")
                log(f"reminder fired: {str(item.get('text'))[:60]}")
            except Exception as e:
                log(f"reminder send failed: {e!r}")
        else:
            log(f"reminder channel not found: {item.get('channel')}")
    if changed:
        extras.save_reminders(keep)


async def reminder_loop():
    log("reminder loop started")
    while not bot.is_closed():
        await asyncio.sleep(20)
        try:
            await check_reminders()
        except Exception as e:
            log(f"reminder loop error: {e!r}")


async def pipeline(send, text, guild, member, channel, key, source=None):
    if is_bot_creation_request(text):
        await send(BOT_CREATE_TEXT)
        return

    identity = parse_identity(text)
    if identity:
        if guild and not can_control(member):
            await send("Менять моё имя и аватарку может только администратор или доверенный.")
            return
        await change_identity(send, channel, *identity)
        return

    if is_draw_request(text):
        if not image_cd_ok(member.id):
            await send("Картинки не чаще раза в 25 секунд — экономлю бесплатные нейроны.")
            return
        prompt = draw_prompt(text)
        async with channel.typing():
            async with aiohttp.ClientSession() as session:
                data, error = await image_gen.generate(session, API_URL, API_KEY, prompt)
        if error:
            log(f"image error: {error[:200]}")
            await send(error[:300])
            return
        try:
            await send(
                f"Готово: {prompt[:150]}",
                file=discord.File(io.BytesIO(data), filename=f"image.{image_gen.guess_ext(data)}"),
            )
        except discord.Forbidden:
            await send("Не могу прикрепить файл: боту нужно право «Attach Files».")
        return

    if is_weather_request(text) and not looks_like_command(text):
        city = extract_city(text)
        if not city:
            await send("Скажи город — например: «какая погода в Пскове».")
            return
        days, start = forecast_days(text)
        if days > 1:
            async with channel.typing():
                async with aiohttp.ClientSession() as session:
                    fdata, ferror = await open_meteo.forecast_data(session, city, days)
            if ferror:
                await send(ferror)
                return
            where_f = fdata["city"] + (f", {fdata['country']}" if fdata.get("country") else "")
            embed = discord.Embed(
                title=f"Прогноз — {where_f}",
                description=open_meteo.format_forecast(fdata, start=start),
                colour=0x6366F1,
            )
            if cards is not None:
                png = None
                try:
                    png = cards.forecast_card(fdata, start=start)
                except Exception as e:
                    log(f"forecast card failed: {e!r}")
                if png:
                    embed.set_image(url="attachment://forecast.png")
                    await send(file=discord.File(io.BytesIO(png), "forecast.png"), embed=embed)
                    return
            await send(embed=embed)
            return
        async with channel.typing():
            async with aiohttp.ClientSession() as session:
                try:
                    data, error = await open_meteo.weather_data(session, city)
                except AttributeError:
                    report, error = await open_meteo.current_weather(session, city)
                    if error:
                        await send(error)
                        return
                    embed = discord.Embed(title="Погода", description=report, colour=0x6366F1)
                    await send(embed=embed)
                    return
        if error:
            await send(error)
            return
        where = data["city"] + (f", {data['country']}" if data.get("country") else "")
        embed = discord.Embed(
            title=f"Погода — {where}",
            description=open_meteo.format_weather(data),
            colour=weather_colour(data.get("temp")),
        )
        if cards is None:
            await send(embed=embed)
            return
        try:
            png = cards.weather_card(data)
            if not png:
                await send(embed=embed)
                return
            embed.set_image(url="attachment://weather.png")
            await send(file=discord.File(io.BytesIO(png), "weather.png"), embed=embed)
        except Exception as e:
            log(f"weather card failed: {e!r}")
            await send(embed=embed)
        return



    if await handle_trust(send, text, guild, member):
        return

    if OWNER_CLAIM_RE.search(text):
        if is_bot_owner(member):
            await send("Ты и есть мой владелец, великий Teiker.")
        else:
            await send(OWNER_ANSWER)
        return

    if DEPUTY_QUESTION_RE.search(text):
        await send(DEPUTY_ANSWER)
        return

    if OWNER_QUESTION_RE.search(text):
        await send(OWNER_ANSWER)
        return

    if await handle_custom_commands(send, text, guild, member):
        return

    if TRANSLATE_RE.search(text):
        await handle_translate(send, text)
        return

    if GIVEAWAY_RE.search(text):
        await handle_giveaway(send, channel, text, member)
        return

    if AUTOPOST_RE.search(text):
        await handle_autopost(send, guild, text, member)
        return

    if REMIND_RE.search(text):
        await handle_reminder(send, text, member, channel)
        return

    if POLL_RE.search(text):
        await handle_poll(send, channel, text)
        return

    if STATS_RE.search(text) and guild:
        await handle_stats(send, guild)
        return

    if CURRENCY_RE.search(text) and not looks_like_command(text):
        await handle_currency(send, text)
        return

    if DICE_RE.search(text) and len(text) < 80:
        await send(extras.roll_dice(text))
        return

    link_match = LINK_RE.search(text)
    if link_match and len(text) < 400:
        await handle_link(send, channel, text, link_match.group(0).rstrip(".,)»"))
        return

    history = CONVERSATIONS[member.id]
    history.append({"role": "user", "content": text})
    system = None
    if guild:
        if can_control(member, guild):
            ctx = server_context(guild)
            system = sa.build_prompt(text, ctx)
            mem = memo.prompt_for(member.id)
            if mem:
                system += "\n\n" + mem
            system += ("\n\nПользователь имеет права управления сервером: можешь выполнять действия. "
                       "Твой статус и активность меняются по его просьбе автоматически — никогда не говори, "
                       "что не умеешь менять статус. Отвечай по-человечески: без меню, шаблонов и "
                       "«связаться с нами».")
        else:
            system = CHAT_SYSTEM
            mem = memo.prompt_for(member.id)
            if mem:
                system += "\n\n" + mem
            rules = sa.load_rules()
            if rules:
                system += "\n\nПравила от владельца (соблюдай строго):\n" + rules
            system += ("\n\nУ пользователя НЕТ прав управления сервером. Не выполняй действия и не пиши "
                       "инструкции «как сделать вручную» — коротко скажи, что нужно попросить администратора. "
                       "Если спросят «что ты умеешь / что я могу» — перечисляй только доступное всем: "
                       "общение, вопросы, погода, картинки, перевод, документы, тикеты, напоминания, опросы. "
                       "Не обещай управление каналами и ролями.")
    async with channel.typing():
        async with aiohttp.ClientSession() as session:
            answer, error = await ask_mistral(session, list(history), system=system)
            if not error and TEMPLATE_RE.search(answer or ""):
                log("template answer, retry")
                strict_sys = (system or "") + ("\n\nНе пиши шаблоны, меню и «связаться с нами». "
                                               "Ответь коротко, по делу, как человек в чате.")
                answer2, error2 = await ask_mistral(session, list(history), system=strict_sys)
                if not error2 and answer2 and not TEMPLATE_RE.search(answer2):
                    answer = answer2
                else:
                    answer = ("Не понял, что именно оформить. Уточни: справку, сообщение бота "
                              "или что-то другое?")
    if error:
        history.pop()
        await send(error)
        return

    actions = sa.extract_actions(answer) if (guild and looks_like_command(text)) else []
    if guild and looks_like_command(text) and not actions:
        strict = [{"role": "user", "content": text + "\n\nВерни ТОЛЬКО JSON с действиями, без текста и списков."}]
        async with channel.typing():
            async with aiohttp.ClientSession() as session:
                retry, retry_error = await ask_mistral(session, strict, system=sa.build_prompt(text, ctx))
        if not retry_error:
            found = sa.extract_actions(retry)
            if found:
                actions = found
                answer = retry

    history.append({"role": "assistant", "content": answer})
    if len(text) >= 25 and not actions:
        try:
            bot.loop.create_task(extract_memory(message.author.id, text, answer))
        except Exception:
            pass

    answer = sanitize_reply(answer)
    if not actions:
        await send_parts(send, extras.format_discord(answer))
        return

    if source is not None:
        wants_self = bool(re.search(r"\b(мне|себя|себе|на меня)\b", text, re.IGNORECASE))
        humans = [m for m in getattr(source, "mentions", [])
                  if not getattr(m, "bot", False) and m.id != getattr(bot.user, "id", None)]
        target_id = None
        if wants_self:
            target_id = member.id
        elif len(humans) == 1:
            target_id = humans[0].id
        if target_id is not None:
            for item in actions:
                if item.get("member"):
                    item["member"] = str(target_id)

    problems = [p for p in (sa.validate(a) for a in actions) if p]
    if problems:
        await send("Не могу выполнить: " + "; ".join(problems[:3]))
        return
    if any(not may_run(a, member, guild) for a in actions):
        await send("Менять сервер может только администратор или тот, кому владелец дал право.")
        return
    if any(sa.is_dangerous(a) for a in actions):
        PENDING[key] = {"actions": actions, "ts": time.time(), "text": text}
        preview = "\n".join(f"• {sa.describe(a)}" for a in actions[:6])
        more = f"\n…и ещё {len(actions) - 6}" if len(actions) > 6 else ""
        await send(
            f"Собираюсь сделать {len(actions)} шт.:\n{preview}{more}\n"
            "Часть действий необратима. Напиши «да» или «нет» в течение 2 минут."
        )
        return

    LAST_ACTION[key] = {"text": text, "ts": time.time()}
    identity_actions = [a for a in actions if a.get("action") == "set_identity"]
    others = [a for a in actions if a.get("action") != "set_identity"]
    for item in identity_actions:
        await change_identity(send, channel, item.get("name"), item.get("avatar_prompt"))
    if not others:
        return
    results = await execute_batch(channel, guild, member, others)
    await send_parts(send, "\n".join(results))


@bot.event
async def on_ready():
    prune_log()
    log(f"storage: {extras.DATA_DIR} | pid: {os.getpid()} | rss: {mem_mb()} MB | "
        f"лог: {LOG_KEEP_DAYS} дн / {LOG_MAX_MB} МБ")
    if memo.__class__.__name__ == "_NoMemo":
        log("ВНИМАНИЕ: memo.py не найден — память отключена, залей memo.py в папку бота")
    try:
        apply_custom_commands()
    except Exception as e:
        log(f"custom commands error: {e!r}")
    try:
        synced = await bot.tree.sync()
        log(f"build {BUILD} | logged in as {bot.user} | commands synced: {len(synced)} | model: {MODEL} | "
            f"chain: {', '.join(p['model'] for p in PROFILES)}")
    except Exception as e:
        log(f"sync error: {e}")
    if os.environ.get("FAST_SYNC", "1") != "0":
        for guild in bot.guilds:
            try:
                bot.tree.copy_global_to(guild=guild)
                local = await bot.tree.sync(guild=guild)
                log(f"guild commands synced: {guild.name} ({len(local)})")
            except Exception as e:
                log(f"guild sync error {guild.id}: {e}")
    await apply_identity()
    if not getattr(bot, "bg_tasks_started", False):
        bot.bg_tasks_started = True
        bot.reminder_task = bot.loop.create_task(reminder_loop())
        bot.giveaway_task = bot.loop.create_task(giveaway_loop())
        bot.autopost_task = bot.loop.create_task(autopost_loop())
        log("background tasks started")
    await apply_presence()


@bot.tree.command(name="ask", description="Задать вопрос нейросети или задание боту")
@app_commands.describe(вопрос="Что спросить или сделать")
async def ask_cmd(interaction: discord.Interaction, вопрос: str):
    import traceback

    if not cooldown_ok(interaction.user.id):
        await interaction.response.send_message("Не так быстро, подожди пару секунд.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    log(f"/ask от {interaction.user} в {interaction.guild}: {вопрос[:80]}")

    async def send(text=None, file=None, embed=None):
        await interaction.followup.send(content=text, file=file, embed=embed)

    key = (interaction.channel_id, interaction.user.id)
    try:
        await pipeline(send, вопрос, interaction.guild, interaction.user, interaction.channel, key)
    except Exception as e:
        log("ask crash: " + traceback.format_exc())
        try:
            await interaction.followup.send(f"Ошибка: {type(e).__name__}: {str(e)[:180]}")
        except Exception:
            pass


@bot.tree.command(name="version", description="Версия сборки бота")
async def version_cmd(interaction: discord.Interaction):
    new_weather = hasattr(open_meteo, "weather_data")
    owners = ", ".join(f"`{x}`" for x in sorted(OWNER_IDS))
    await interaction.response.send_message(
        f"Сборка: `{BUILD}`\n"
        f"Карточки: {'да' if cards and cards.fonts_available() else 'нет (нужен pillow и шрифт в fonts/)'}\n"
        f"open_meteo: {'новый' if new_weather else 'старый — залей open_meteo.py'}\n"
        f"Владелец бота: {owners}",
        ephemeral=True,
    )


@bot.tree.command(name="diag", description="Состояние моделей и сборка")
async def diag_cmd(interaction: discord.Interaction):
    now = time.time()
    lines = [f"Сборка: `{BUILD}`", "Цепочка:"]
    for prof in PROFILES:
        left = int(DEAD_UNTIL.get(profile_key(prof), 0) - now)
        state = f"пауза {left} с" if left > 0 else "готов"
        lines.append(f"• `{prof['model']}` — {state}")
    used = LAST_USED.get("model") or "ещё не отвечал"
    ago = int(now - LAST_USED.get("ts", 0)) if LAST_USED.get("ts") else 0
    lines.append(f"Последний ответ: `{used}`" + (f" ({ago} с назад)" if ago else ""))
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    log(f"command error: {error!r}")
    try:
        if interaction.response.is_done():
            await interaction.followup.send("Не получилось выполнить команду, глянь лог.", ephemeral=True)
        else:
            await interaction.response.send_message("Не получилось выполнить команду, глянь лог.", ephemeral=True)
    except Exception:
        pass


@bot.tree.command(name="reminders", description="Мои напоминания")
async def reminders_cmd(interaction: discord.Interaction):
    items = [item for item in extras.load_reminders() if item.get("user") == interaction.user.id]
    if not items:
        await interaction.response.send_message("Активных напоминаний нет.", ephemeral=True)
        return
    lines = []
    for item in items:
        left = int(item.get("due", 0) - time.time())
        lines.append(f"через {extras.human_delay(max(left, 0))}: {item.get('text')}")
    await interaction.response.send_message("\n".join(lines[:15]), ephemeral=True)


@bot.tree.command(name="reset", description="Очистить историю диалога")
async def reset_cmd(interaction: discord.Interaction):
    CONVERSATIONS.pop(interaction.user.id, None)
    await interaction.response.send_message("История очищена.", ephemeral=True)


@bot.tree.command(name="model", description="Показать или сменить модель")
@app_commands.describe(название="Например @cf/meta/llama-3.3-70b-instruct-fp8-fast")
async def model_cmd(interaction: discord.Interaction, название: str = None):
    global MODEL, PROFILES
    if название:
        MODEL = название.strip()
        PROFILES = build_profiles()
        log(f"model changed to {MODEL} by {interaction.user}")
        await interaction.response.send_message(f"Модель: `{MODEL}`", ephemeral=True)
    else:
        await interaction.response.send_message(f"Сейчас используется `{MODEL}`", ephemeral=True)


HELP_PAGES = [
    {"label": "Общение", "emoji": "💬", "title": "💬 Общение и вопросы", "color": 0x6366F1,
     "text": ("**/ask вопрос** — спросить нейросеть или дать задание\n"
              "**/reset** — забыть историю диалога\n"
              "**/model** — какая модель сейчас, `/model имя` — сменить\n"
              "Просто упомяни меня: `@Teiker AI привет` — отвечу\n"
              "Отвечаю на русском, коротко и по делу")},
    {"label": "Память", "emoji": "🧠", "title": "🧠 Память обо мне", "color": 0x8B5CF6,
     "text": ("«запомни, что я люблю кофе» — сохраню факт о тебе\n"
              "«что ты обо мне помнишь» — покажу список\n"
              "«забудь про кофе» / «забудь всё обо мне» — сотру\n"
              "Помню до 80 фактов, они переживают перезапуск\n"
              "Личное показываю только тебе в личке, в общий чат не выкладываю")},
    {"label": "Сервер", "emoji": "🛠", "title": "🛠 Управление сервером", "color": 0xF59E0B,
     "text": ("«создай канал объявления», «переименуй чат в флудилку»\n"
              "«создай роль Модератор с правом удалять сообщения»\n"
              "«выдай Васе роль Модератор», «сними роль»\n"
              "«запрети роли Гость писать в новости»\n"
              "Можно пачкой: «сделай сервер новогодним» — до 15 действий\n"
              "Удаления и опасные права — только после подтверждения «да»")},
    {"label": "Тикеты", "emoji": "🎫", "title": "🎫 Тикеты", "color": 0x10B981,
     "text": ("«открой тикет по оплате» — создам приватный канал для тебя\n"
              "«закрой тикет» — удалю его\n"
              "Внутри тикета можно писать без упоминания")},
    {"label": "Картинки", "emoji": "🎨", "title": "🎨 Картинки", "color": 0xEC4899,
     "text": ("«нарисуй кота в снегу», «сделай логотип для сервера»\n"
              "«поставь аватарку …» — сгенерирую и применю\n"
              "Flux Schnell, бесплатно, кулдаун 25 секунд")},
    {"label": "Погода", "emoji": "🌤", "title": "🌤 Погода и прогноз", "color": 0x38BDF8,
     "text": ("«погода в Пскове» — карточка с текущей погодой\n"
              "«прогноз на 7 дней в Москве», «на 10 дней»\n"
              "«погода завтра в Омске», «послезавтра»\n"
              "До 16 дней, данные Open-Meteo")},
    {"label": "Полезное", "emoji": "🧰", "title": "🧰 Полезное", "color": 0x14B8A6,
     "text": ("«напомни через 10 минут позвонить» — напоминание\n"
              "«создай опрос: Пицца или суши? | пицца | суши»\n"
              "«какой курс доллара» — курсы ЦБ РФ\n"
              "«статистика сервера», «кубик 2d6», «монетка»\n"
              "Ссылка → пересказ, PDF/DOCX → краткое содержание\n"
              "«переведи на английский: текст»")},
    {"label": "Админам", "emoji": "🎉", "title": "🎉 Для админов", "color": 0xF97316,
     "text": ("«розыгрыш настольная игра на 30 минут»\n"
              "«пости каждые 2 часа в канал анонсы текст»\n"
              "«пости каждый день в 09:00 в канал анонсы доброе утро»\n"
              "Антиспам: капс, инвайты, 6+ упоминаний, повторы\n"
              "«разреши управлять @Вася», «запрети управлять @Вася»")},
    {"label": "Прочее", "emoji": "⚙️", "title": "⚙️ Прочее", "color": 0x94A3B8,
     "text": ("**/diag** — состояние моделей и сборка\n"
              "**/version** — версия и что загружено\n"
              "«поставь статус: играет в шахматы» — смена статуса (владелец)\n"
              "«убери статус»\n"
              "«создай команду /правила текст» — своя команда")},
]


def help_embed(index):
    page = HELP_PAGES[index]
    embed = discord.Embed(title=page["title"], description=page["text"], colour=page["color"])
    embed.set_footer(text=f"Раздел {index + 1} из {len(HELP_PAGES)} • кнопки активны всегда")
    try:
        embed.set_thumbnail(url=bot.user.display_avatar.url)
    except Exception:
        pass
    return embed


def help_loading(step, total=6):
    bar = "▰" * step + "▱" * (total - step)
    embed = discord.Embed(title="Teiker AI", description=f"Собираю меню…\n`{bar}`", colour=0x6366F1)
    return embed


def make_help_view(page, author_id):
    total = len(HELP_PAGES)
    view = discord.ui.View(timeout=None)

    options = [
        discord.SelectOption(label=item["label"], value=str(i), emoji=item["emoji"], default=(i == page))
        for i, item in enumerate(HELP_PAGES)
    ]
    select = discord.ui.Select(placeholder="Выбери раздел", options=options, row=0)

    async def on_pick(interaction: discord.Interaction):
        if interaction.user.id != author_id:
            await interaction.response.send_message("Это меню открыл другой человек.", ephemeral=True)
            return
        target = int(select.values[0])
        await interaction.response.edit_message(embed=help_embed(target),
                                                view=make_help_view(target, author_id))

    select.callback = on_pick
    view.add_item(select)

    prev_btn = discord.ui.Button(label="Назад", emoji="◀", style=discord.ButtonStyle.secondary,
                                 disabled=page == 0, row=1)
    next_btn = discord.ui.Button(label="Дальше", emoji="▶", style=discord.ButtonStyle.primary,
                                 disabled=page >= total - 1, row=1)
    close_btn = discord.ui.Button(label="Закрыть", emoji="✖", style=discord.ButtonStyle.danger, row=1)

    async def on_prev(interaction: discord.Interaction):
        if interaction.user.id != author_id:
            await interaction.response.send_message("Это меню открыл другой человек.", ephemeral=True)
            return
        await interaction.response.edit_message(embed=help_embed(page - 1),
                                                view=make_help_view(page - 1, author_id))

    async def on_next(interaction: discord.Interaction):
        if interaction.user.id != author_id:
            await interaction.response.send_message("Это меню открыл другой человек.", ephemeral=True)
            return
        await interaction.response.edit_message(embed=help_embed(page + 1),
                                                view=make_help_view(page + 1, author_id))

    async def on_close(interaction: discord.Interaction):
        if interaction.user.id != author_id:
            await interaction.response.send_message("Это меню открыл другой человек.", ephemeral=True)
            return
        await interaction.response.edit_message(
            embed=discord.Embed(title="Меню закрыто", description="Вызови /help снова, если понадоблюсь.",
                                colour=0x475569),
            view=None,
        )

    prev_btn.callback = on_prev
    next_btn.callback = on_next
    close_btn.callback = on_close
    view.add_item(prev_btn)
    view.add_item(next_btn)
    view.add_item(close_btn)
    return view


@bot.tree.command(name="help", description="Что умеет бот")
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(embed=help_loading(0))
    try:
        message = await interaction.original_response()
    except Exception:
        return
    for step in (2, 3, 5):
        await asyncio.sleep(0.25)
        try:
            await message.edit(embed=help_loading(step))
        except Exception:
            break
    try:
        await message.edit(embed=help_embed(0), view=make_help_view(0, interaction.user.id))
    except Exception as e:
        log(f"help menu error: {e!r}")


@bot.event
async def on_error(event, *args, **kwargs):
    import traceback
    try:
        log(f"event {event} failed: {traceback.format_exc()[:1200]}")
    except Exception:
        pass


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    if os.environ.get("LOG_MESSAGES", "0") == "1":
        try:
            log(f"msg from {message.author} in {getattr(message.channel, 'id', '?')}: "
                f"{(message.content or '')[:60]!r}")
        except Exception:
            pass
    if await spam_check(message):
        return

    guild = message.guild
    channel = message.channel
    author = message.author

    owner_id = ticket_owner_id(channel) if guild else None
    in_own_ticket = owner_id is not None and author.id == owner_id
    in_dm = guild is None
    if not in_dm and bot.user not in message.mentions and not in_own_ticket:
        return

    text = message.content
    for mention in (f"<@{bot.user.id}>", f"<@!{bot.user.id}>"):
        text = text.replace(mention, "")
    text = text.strip()
    if not text:
        await message.reply("Слушаю. Напиши вопрос или используй `/ask`.")
        return

    key = (channel.id, author.id)
    word = text.lower().strip(" !.,!?")

    pending = take_pending(key)
    if pending and word in ("да", "давай", "yes", "ок", "ok", "подтверждаю"):
        PENDING.pop(key, None)
        actions = pending.get("actions") or [pending["action"]]
        if not all(may_run(a, author, guild) for a in actions):
            await message.reply("Менять сервер может только администратор или тот, кому владелец дал право.")
            return
        LAST_ACTION[key] = {"text": pending.get("text", ""), "ts": time.time()}
        results = await execute_batch(channel, guild, author, actions)
        for chunk in split_text("\n".join(results)):
            await message.reply(chunk)
        return
    if pending and word in ("нет", "no", "отмена", "отменить"):
        PENDING.pop(key, None)
        await message.reply("Отменил, ничего не менял.")
        return

    remember = REMEMBER_RE.match(text)
    if remember and guild:
        if not can_control(author, guild):
            await message.reply("Записывать правила может только тот, у кого есть право «Управление сервером».")
            return
        if sa.add_rule(remember.group(2)):
            await message.reply("Записал в правила. Учту это в следующих запросах.")
        else:
            await message.reply("Не получилось записать правило, глянь лог.")
        return

    last = LAST_ACTION.get(key)
    if (last and not pending and not looks_like_command(text)
            and CORRECTION_RE.search(text) and time.time() - last["ts"] < 600):
        if sa.save_lesson(last["text"], None, f"пользователь: {text[:80]}"):
            await message.reply(f"Понял, запомнил: на «{last['text'][:70]}» больше не трогаю сервер, отвечаю текстом.")
        else:
            await message.reply("Понял, больше не трогаю сервер на такие сообщения.")
        LAST_ACTION.pop(key, None)
        return

    if not cooldown_ok(author.id, 3):
        await message.reply("Не так быстро, подожди пару секунд.")
        return

    async def send(text=None, file=None, embed=None):
        await message.reply(content=text, file=file, embed=embed)

    try:
        if await handle_memory(send, text, author):
            return
        if await handle_presence(send, text, author):
            return
        if await handle_document(send, channel, message):
            return
        if TRANSLATE_RE.search(text) and await handle_translate(send, text):
            return
        if REMIND_RE.search(text) and await handle_reminder(send, text, author, channel):
            return
        if GIVEAWAY_RE.search(text) and guild and await handle_giveaway(send, channel, text, author):
            return
        if AUTOPOST_RE.search(text) and guild and await handle_autopost(send, guild, text, author):
            return
        if is_bot_creation_request(text):
            await send(BOT_CREATE_TEXT)
            return

        if is_draw_request(text):
            prompt = draw_prompt(text)
            async with channel.typing():
                async with aiohttp.ClientSession() as session:
                    data, error = await image_gen.generate(session, API_URL, API_KEY, prompt)
            if error:
                await send(error)
                return
            try:
                await send(f"Готово: {prompt[:150]}",
                           file=discord.File(io.BytesIO(data), filename=f"image.{image_gen.guess_ext(data)}"))
            except discord.Forbidden:
                await send("Не могу прикрепить файл: боту нужно право «Attach Files».")
            return

        if is_weather_request(text) and not looks_like_command(text):
            city = extract_city(text)
            if not city:
                await send("Скажи город — например: «какая погода в Пскове».")
                return
            days, start = forecast_days(text)
            if days > 1:
                async with channel.typing():
                    async with aiohttp.ClientSession() as session:
                        fdata, ferror = await open_meteo.forecast_data(session, city, days)
                if ferror:
                    await send(ferror)
                    return
                where_f = fdata["city"] + (f", {fdata['country']}" if fdata.get("country") else "")
                embed = discord.Embed(
                    title=f"Прогноз — {where_f}",
                    description=open_meteo.format_forecast(fdata, start=start),
                    colour=0x6366F1,
                )
                if cards is not None:
                    png = None
                    try:
                        png = cards.forecast_card(fdata, start=start)
                    except Exception as e:
                        log(f"forecast card failed: {e!r}")
                    if png:
                        embed.set_image(url="attachment://forecast.png")
                        await send(file=discord.File(io.BytesIO(png), "forecast.png"), embed=embed)
                        return
                await send(embed=embed)
                return

            async with channel.typing():
                async with aiohttp.ClientSession() as session:
                    data, error = await open_meteo.weather_data(session, city)
            if error:
                await send(error)
                return
            where = data["city"] + (f", {data['country']}" if data.get("country") else "")
            embed = discord.Embed(
                title=f"Погода — {where}",
                description=open_meteo.format_weather(data),
                colour=weather_colour(data.get("temp")),
            )
            if cards is None:
                await send(embed=embed)
                return
            try:
                png = cards.weather_card(data)
                if not png:
                    await send(embed=embed)
                    return
                embed.set_image(url="attachment://weather.png")
                await send(file=discord.File(io.BytesIO(png), "weather.png"), embed=embed)
            except Exception as e:
                log(f"weather card failed: {e!r}")
                await send(embed=embed)
            return

        if await handle_trust(send, text, guild, author):
            return

        if OWNER_CLAIM_RE.search(text):
            if is_bot_owner(author):
                await send("Ты и есть мой владелец, великий Teiker.")
            else:
                await send(OWNER_ANSWER)
            return

        if DEPUTY_QUESTION_RE.search(text):
            await send(DEPUTY_ANSWER)
            return

        if OWNER_QUESTION_RE.search(text):
            await send(OWNER_ANSWER)
            return

        if await handle_custom_commands(send, text, guild, author):
            return

        if POLL_RE.search(text) and await handle_poll(send, channel, text):
            return
        if STATS_RE.search(text) and guild:
            await handle_stats(send, guild)
            return
        if CURRENCY_RE.search(text) and not looks_like_command(text):
            await handle_currency(send, text)
            return
        if DICE_RE.search(text) and len(text) < 80:
            await send(extras.roll_dice(text))
            return
        link_match = LINK_RE.search(text)
        if link_match and len(text) < 400:
            await handle_link(send, channel, text, link_match.group(0).rstrip(".,)»"))
            return

        history = CONVERSATIONS[author.id]
        history.append({"role": "user", "content": text})
        system = None
        ctx = ""
        if guild:
            if can_control(author, guild):
                ctx = server_context(guild)
                system = sa.build_prompt(text, ctx)
                mem = memo.prompt_for(author.id)
                if mem:
                    system += "\n\n" + mem
                system += ("\n\nПользователь имеет права управления сервером: можешь выполнять действия. "
                           "Твой статус и активность меняются по его просьбе автоматически — никогда не говори, "
                           "что не умеешь менять статус. Отвечай по-человечески: без меню, шаблонов и "
                           "«связаться с нами».")
            else:
                system = CHAT_SYSTEM
                mem = memo.prompt_for(author.id)
                if mem:
                    system += "\n\n" + mem
                rules = sa.load_rules()
                if rules:
                    system += "\n\nПравила от владельца (соблюдай строго):\n" + rules
                system += ("\n\nУ пользователя НЕТ прав управления сервером. Не выполняй действия и не пиши "
                           "инструкции «как сделать вручную» — коротко скажи, что нужно попросить администратора. "
                           "Если спросят «что ты умеешь / что я могу» — перечисляй только доступное всем: "
                           "общение, вопросы, погода, картинки, перевод, документы, тикеты, напоминания, опросы. "
                           "Не обещай управление каналами и ролями.")

        async with channel.typing():
            async with aiohttp.ClientSession() as session:
                answer, error = await ask_mistral(session, list(history), system=system)
                if not error and TEMPLATE_RE.search(answer or ""):
                    log("template answer, retry")
                    strict_sys = (system or "") + ("\n\nНе пиши шаблоны, меню и «связаться с нами». "
                                                   "Ответь коротко, по делу, как человек в чате.")
                    answer2, error2 = await ask_mistral(session, list(history), system=strict_sys)
                    if not error2 and answer2 and not TEMPLATE_RE.search(answer2):
                        answer = answer2
                    else:
                        answer = ("Не понял, что именно оформить. Уточни: справку, сообщение бота "
                                  "или что-то другое?")
        if error:
            history.pop()
            await send(error)
            return

        actions = sa.extract_actions(answer) if (guild and looks_like_command(text)) else []
        if guild and looks_like_command(text) and not actions:
            strict = [{"role": "user",
                       "content": text + "\n\nВерни ТОЛЬКО JSON с действиями, без текста и списков."}]
            async with channel.typing():
                async with aiohttp.ClientSession() as session:
                    retry, retry_error = await ask_mistral(session, strict, system=sa.build_prompt(text, ctx))
            if not retry_error:
                found = sa.extract_actions(retry)
                if found:
                    actions = found
                    answer = retry

        history.append({"role": "assistant", "content": answer})
        if len(text) >= 25 and not actions:
            try:
                bot.loop.create_task(extract_memory(author.id, text, answer))
            except Exception:
                pass

        answer = sanitize_reply(answer)
        if not actions:
            await send_parts(send, extras.format_discord(answer))
            return

        wants_self = bool(re.search(r"\b(мне|себя|себе|на меня)\b", text, re.IGNORECASE))
        humans = [m for m in getattr(message, "mentions", [])
                  if not getattr(m, "bot", False) and m.id != getattr(bot.user, "id", None)]
        target_id = None
        if wants_self:
            target_id = author.id
        elif humans:
            target_id = humans[0].id
        if target_id:
            for a in actions:
                a.setdefault("target_id", target_id)

        allowed = [a for a in actions if may_run(a, author, guild)]
        if not allowed:
            await send("Менять сервер может только администратор или тот, кому владелец дал право.")
            return

        dangerous = [a for a in allowed if sa.is_dangerous(a)]
        if dangerous:
            PENDING[key] = {"actions": allowed, "text": text, "ts": time.time()}
            preview = "\n".join(f"• {sa.describe(a)}" for a in dangerous[:10])
            await send("Сделаю после подтверждения:\n" + preview + "\nНапиши «да» или «нет».")
            return

        LAST_ACTION[key] = {"text": text, "ts": time.time()}
        results = await execute_batch(channel, guild, author, allowed)
        body = "\n".join(results)
        if len(allowed) > 1 and answer.strip() and not TEMPLATE_RE.search(answer):
            body = answer.strip() + "\n\n" + body
        await send_parts(send, body)

    except Exception as e:
        log(f"on_message error: {e!r}")
        try:
            await message.reply("Что-то сломалось при обработке. Глянь лог.")
        except Exception:
            pass


async def main():
    try:
        import signal
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
    except Exception:
        pass
    if not TOKEN or not API_KEY:
        log("Нет DISCORD_TOKEN или API_KEY — запуск отменён.")
        return
    log("starting bot…")
    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("остановлен вручную")
    except Exception as exc:
        import traceback
        log(f"FATAL: {exc!r}")
        log(traceback.format_exc())
        raise
