import asyncio
import io
import json
import os
import re
import time
from collections import defaultdict, deque
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

import image_gen
import server_actions as sa

BASE = Path(__file__).resolve().parent
LOG = BASE / "bot.log"
CONVERSATIONS = defaultdict(lambda: deque(maxlen=12))
COOLDOWNS = {}
PENDING = {}
PENDING_TTL = 120
TICKET_ACTIONS = {"create_ticket", "close_ticket"}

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


def looks_like_command(text):
    return bool(COMMAND_RE.search(text or ""))


CORRECTION_RE = re.compile(
    r"(не то|не так|не ту|не просил|не просила|отмени|откати|неправильно|убери это|ты че|нахуй ты)",
    re.IGNORECASE,
)
REMEMBER_RE = re.compile(r"^\s*(запомни|заучи|в правило|учись)\b[:,]?\s*(.+)$", re.IGNORECASE)
LAST_ACTION = {}
GUILD_LOCKS = defaultdict(asyncio.Lock)
IMAGE_CD = {}
IMAGE_COOLDOWN = 25

DRAW_VERB_RE = re.compile(
    r"(?<![\wа-яё])(нарисуй|нарисуйте|сгенерируй|сгенерируйте|изобрази|изобразите|нарисуем|"
    r"сделай|сделайте|создай|создайте|нужен|нужна|нужно|хочу)(?![\wа-яё])",
    re.IGNORECASE,
)
DRAW_OBJECT_RE = re.compile(
    r"(картинк|изображени|пикчу|рисунок|иллюстрац)",
    re.IGNORECASE,
)
DRAW_STRONG_RE = re.compile(
    r"(логотип|лого\b|аватарк|баннер|обои|постер|наклейк|обложк|арт\b|арт-)",
    re.IGNORECASE,
)
SERVER_WORD_RE = re.compile(r"(канал|роль|категор|сервер)", re.IGNORECASE)
DRAW_CLEAN_RE = re.compile(
    r"^(?:\s*(?:нарисуй|нарисуйте|сгенерируй|сгенерируйте|изобрази|изобразите|нарисуем|"
    r"сделай|сделайте|создай|создайте|пожалуйста|мне|нужен|нужна|нужно|хочу|давай)\b[\s,:.!—-]*)+",
    re.IGNORECASE,
)


def is_draw_request(text):
    text = text or ""
    if re.search(r"(?<![\wа-яё])(нарисуй|нарисуйте|сгенерируй|сгенерируйте|изобрази|изобразите|нарисуем)(?![\wа-яё])",
                 text, re.IGNORECASE):
        return True
    if not (DRAW_VERB_RE.search(text) and (DRAW_OBJECT_RE.search(text) or DRAW_STRONG_RE.search(text))):
        return False
    if SERVER_WORD_RE.search(text) and not DRAW_STRONG_RE.search(text):
        return False
    return True


def draw_prompt(text):
    result = text
    for _ in range(4):
        cleaned = DRAW_CLEAN_RE.sub("", result).strip()
        if cleaned == result:
            break
        result = cleaned
    return result or text

MAX_REPLY = 1900


def log(msg):
    line = f"[{time.strftime('%d.%m.%Y %H:%M:%S')}] {msg}\n"
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line)
    print(line.strip())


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

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)


async def ask_mistral(session, messages, system=None):
    payload = {
        "model": MODEL,
        "messages": [{"role": "system", "content": system or SYSTEM_PROMPT}] + messages,
        "temperature": 0.4,
        "max_tokens": 1500,
    }
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    async with session.post(API_URL, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=90)) as r:
        body = await r.text()
        if r.status == 429:
            return None, "Лимит запросов исчерпан. Попробуй через минуту."
        if r.status != 200:
            log(f"api {r.status} [{API_URL}] model={MODEL}: {body[:300]}")
            return None, f"Ошибка API ({r.status}): {body[:200]}"
        data = json.loads(body)
    try:
        return data["choices"][0]["message"]["content"].strip(), None
    except Exception:
        log(f"bad response: {body[:300]}")
        return None, "Модель вернула пустой ответ."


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


async def send_answer(target, text):
    for chunk in split_text(text):
        await target.send(chunk)


def cooldown_ok(user_id, seconds=5):
    now = time.time()
    if now - COOLDOWNS.get(user_id, 0) < seconds:
        return False
    COOLDOWNS[user_id] = now
    return True


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        log(f"logged in as {bot.user} | commands synced: {len(synced)} | model: {MODEL} | url: {API_URL}")
    except Exception as e:
        log(f"sync error: {e}")
    await bot.change_presence(activity=discord.CustomActivity(name="/ask — спросить нейросеть"))


@bot.tree.command(name="ask", description="Задать вопрос нейросети")
@app_commands.describe(вопрос="Что спросить")
async def ask_cmd(interaction: discord.Interaction, вопрос: str):
    if not cooldown_ok(interaction.user.id):
        await interaction.response.send_message("Не так быстро, подожди пару секунд.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)

    async def send(text, file=None):
        await (interaction.followup.send(text, file=file) if file else interaction.followup.send(text))

    key = (interaction.channel_id, interaction.user.id)
    await pipeline(send, вопрос, interaction.guild, interaction.user, interaction.channel, key)


@bot.tree.command(name="reset", description="Очистить историю диалога")
async def reset_cmd(interaction: discord.Interaction):
    CONVERSATIONS.pop(interaction.user.id, None)
    await interaction.response.send_message("История очищена.", ephemeral=True)


@bot.tree.command(name="model", description="Показать или сменить модель")
@app_commands.describe(название="Например mistral-small-latest или open-mistral-nemo")
async def model_cmd(interaction: discord.Interaction, название: str = None):
    global MODEL
    if название:
        MODEL = название.strip()
        log(f"model changed to {MODEL} by {interaction.user}")
        await interaction.response.send_message(f"Модель: `{MODEL}`", ephemeral=True)
    else:
        await interaction.response.send_message(f"Сейчас используется `{MODEL}`", ephemeral=True)


@bot.tree.command(name="help", description="Что умеет бот")
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**Команды**\n"
        "`/ask вопрос` — спросить нейросеть\n"
        "`/reset` — забыть историю диалога\n"
        "`/model` — текущая модель, `/model название` — сменить\n"
        "Можно просто упомянуть меня через @ в сообщении.\n\n"
        "**Управление сервером** (нужно право «Управление сервером»)\n"
        "Напиши через @ обычным текстом: «создай роль Модератор с правом удалять сообщения», "
        "«создай канал объявления», «переименуй канал чат в флудилку», «выдай Васе роль Модератор», "
        "«поставь тему канала общий и слоумод 10 секунд», «запрети роли Гость писать в новости». "
        "Можно пачкой: «сделай сервер новогодним». "
        "Удаление каналов и ролей, права администратора и модерации — только после подтверждения «да».\n\n"
        "**Тикеты** (доступно всем)\n"
        "«открой тикет по оплате» — создам приватный канал, который видишь только ты и я. "
        "«закрой тикет» — удалю его.\n\n"
        "**Картинки** (доступно всем)\n"
        "«нарисуй кота в снегу» — пришлю картинку (Flux Schnell, бесплатно).\n\n"
        "**Обучение**\n"
        "«запомни: не создавай роль без слова создай» — правило попадёт в промпт.\n"
        "Если я сделал лишнее и ты напишешь «я не просил» — запомню, что на такую фразу действовать нельзя.",
        ephemeral=True,
    )


def can_manage(member):
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and (perms.administrator or perms.manage_guild))


def may_run(action, member):
    if action.get("action") in TICKET_ACTIONS:
        return True
    return can_manage(member)


async def run_action(guild, member, action):
    try:
        log(f"action {json.dumps(action, ensure_ascii=False)} by {member} in {guild}")
        return await sa.execute(guild, action, member)
    except discord.Forbidden:
        return ("Discord не дал выполнить: у меня нет нужных прав. Выдай боту «Управление каналами», "
                "«Управление ролями» и «Управлять сервером», а мою роль подними выше изменяемых.")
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


def image_cd_ok(user_id):
    now = time.time()
    if now - IMAGE_CD.get(user_id, 0) < IMAGE_COOLDOWN:
        return False
    IMAGE_CD[user_id] = now
    return True


async def send_parts(send, text):
    for chunk in split_text(text or ""):
        await send(chunk)


async def pipeline(send, text, guild, member, channel, key):
    """Общая логика: картинка → модель → действия → ответ. send(text, file=None)."""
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
            await send(f"Готово: {prompt[:150]}",
                       file=discord.File(io.BytesIO(data), filename=f"image.{image_gen.guess_ext(data)}"))
        except discord.Forbidden:
            await send("Не могу прикрепить файл: боту нужно право «Attach Files».")
        return

    history = CONVERSATIONS[member.id]
    history.append({"role": "user", "content": text})
    ctx = server_context(guild) if guild else ""
    system = sa.build_prompt(text, ctx) if guild else None
    async with channel.typing():
        async with aiohttp.ClientSession() as session:
            answer, error = await ask_mistral(session, list(history), system=system)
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

    if not actions:
        await send_parts(send, answer)
        return

    problems = [p for p in (sa.validate(a) for a in actions) if p]
    if problems:
        await send("Не могу выполнить: " + "; ".join(problems[:3]))
        return
    if any(not may_run(a, member) for a in actions):
        await send("Менять сервер может только тот, у кого есть право «Управление сервером».")
        return
    if any(sa.is_dangerous(a) for a in actions):
        PENDING[key] = {"actions": actions, "ts": time.time(), "text": text}
        preview = "\n".join(f"• {sa.describe(a)}" for a in actions[:6])
        more = f"\n…и ещё {len(actions) - 6}" if len(actions) > 6 else ""
        await send(f"Собираюсь сделать {len(actions)} шт.:\n{preview}{more}\n"
                   "Часть действий необратима. Напиши «да» или «нет» в течение 2 минут.")
        return

    LAST_ACTION[key] = {"text": text, "ts": time.time()}
    results = await execute_batch(channel, guild, member, actions)
    await send_parts(send, "\n".join(results))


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


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    owner_id = ticket_owner_id(message.channel) if message.guild else None
    in_own_ticket = owner_id is not None and message.author.id == owner_id
    if bot.user in message.mentions or in_own_ticket:
        text = message.content
        for mention in (f"<@{bot.user.id}>", f"<@!{bot.user.id}>"):
            text = text.replace(mention, "")
        text = text.strip()
        if not text:
            await message.reply("Слушаю. Напиши вопрос или используй `/ask`.")
            return
        key = (message.channel.id, message.author.id)
        word = text.lower().strip(" !.,!?")
        pending = take_pending(key)
        if pending and word in ("да", "давай", "yes", "ок", "ok", "подтверждаю"):
            PENDING.pop(key, None)
            actions = pending.get("actions") or [pending["action"]]
            if not all(may_run(a, message.author) for a in actions):
                await message.reply("Менять сервер может только тот, у кого есть право «Управление сервером».")
                return
            LAST_ACTION[key] = {"text": pending.get("text", ""), "ts": time.time()}
            results = await execute_batch(message.channel, message.guild, message.author, actions)
            for chunk in split_text("\n".join(results)):
                await message.reply(chunk)
            return
        if pending and word in ("нет", "no", "отмена", "отменить"):
            PENDING.pop(key, None)
            await message.reply("Отменил, ничего не менял.")
            return

        remember = REMEMBER_RE.match(text)
        if remember and message.guild:
            if not can_manage(message.author):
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
                await message.reply(
                    f"Понял, запомнил: на «{last['text'][:70]}» больше не трогаю сервер, отвечаю текстом."
                )
            else:
                await message.reply("Понял, больше не трогаю сервер на такие сообщения.")
            LAST_ACTION.pop(key, None)
            return

        if not cooldown_ok(message.author.id):
            await message.reply("Не так быстро, подожди пару секунд.")
            return

        async def send(text, file=None):
            await (message.reply(text, file=file) if file else message.reply(text))

        await pipeline(send, text, message.guild, message.author, message.channel, key)
        return
    await bot.process_commands(message)


async def main():
    if not TOKEN or not API_KEY:
        log("Нет DISCORD_TOKEN или MISTRAL_API_KEY в .env — запуск отменён.")
        return
    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("stopped")
