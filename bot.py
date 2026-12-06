import asyncio
import json
import os
import time
from collections import defaultdict, deque
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

BASE = Path(__file__).resolve().parent
LOG = BASE / "bot.log"
CONVERSATIONS = defaultdict(lambda: deque(maxlen=12))
COOLDOWNS = {}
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
bot = commands.Bot(command_prefix="!", intents=intents)


async def ask_mistral(session, messages):
    payload = {
        "model": MODEL,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + messages,
        "temperature": 0.4,
        "max_tokens": 800,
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
    history = CONVERSATIONS[interaction.user.id]
    history.append({"role": "user", "content": вопрос})
    async with aiohttp.ClientSession() as session:
        answer, error = await ask_mistral(session, list(history))
    if error:
        history.pop()
        await interaction.followup.send(error)
        return
    history.append({"role": "assistant", "content": answer})
    await send_answer(interaction.followup, answer)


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
        "Можно просто упомянуть меня через @ в сообщении.",
        ephemeral=True,
    )


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    if bot.user in message.mentions:
        text = message.content
        for mention in (f"<@{bot.user.id}>", f"<@!{bot.user.id}>"):
            text = text.replace(mention, "")
        text = text.strip()
        if not text:
            await message.reply("Слушаю. Напиши вопрос или используй `/ask`.")
            return
        if not cooldown_ok(message.author.id):
            await message.reply("Не так быстро, подожди пару секунд.")
            return
        history = CONVERSATIONS[message.author.id]
        history.append({"role": "user", "content": text})
        async with message.channel.typing():
            async with aiohttp.ClientSession() as session:
                answer, error = await ask_mistral(session, list(history))
        if error:
            history.pop()
            await message.reply(error)
            return
        history.append({"role": "assistant", "content": answer})
        for chunk in split_text(answer):
            await message.reply(chunk)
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
