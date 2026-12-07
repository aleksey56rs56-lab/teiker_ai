"""Мульти-бот: запускает несколько ботов из bots.txt в отдельных процессах.

Формат строки bots.txt (поля через |, пустые можно пропускать):
    имя | токен | аватарка | системный промпт
Пример:
    Астра | MTIz... | avatars/astra.png | Ты Астра, отвечаешь коротко и по делу
    Бот-модератор | MTQ1... | | Следи за порядком, не груби

Имя и аватарку бот выставит сам при старте (у Discord на это лимиты, обновляется не мгновенно).
Кавычки вокруг токена не нужны. Строки с # игнорируются.
"""

import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "bots.txt"
LOGS = BASE / "logs"
PYTHON = BASE / "venv" / "Scripts" / "python.exe"
if not PYTHON.exists():
    PYTHON = Path(sys.executable)
MAX_RESTARTS = 8
SUPERVISOR_TICK = 15


def read_config():
    if not CONFIG.exists():
        CONFIG.write_text(
            "# имя | токен | аватарка | системный промпт\n"
            "# Пример:\n"
            "# Астра | ВСТАВЬ_ТОКЕН_ЗДЕСЬ | avatars/astra.png | Ты Астра\n",
            encoding="utf-8",
        )
        return []
    bots = []
    seen = set()
    for raw in CONFIG.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        while len(parts) < 4:
            parts.append("")
        name, token, avatar, prompt = parts[:4]
        if not token:
            print(f"пропуск строки без токена: {name or line[:20]}")
            continue
        if token in seen:
            print(f"пропуск дубля токена: {name}")
            continue
        seen.add(token)
        bots.append({"name": name, "token": token, "avatar": avatar, "prompt": prompt})
    return bots


def build_env(bot_cfg):
    env = os.environ.copy()
    env["DISCORD_TOKEN"] = bot_cfg["token"]
    env["BOT_NAME"] = bot_cfg["name"] or "авто"
    env["BOT_AVATAR"] = bot_cfg["avatar"] or "авто"
    if bot_cfg["prompt"]:
        env["SYSTEM_PROMPT"] = bot_cfg["prompt"]
    else:
        env.pop("SYSTEM_PROMPT", None)
    return env


def start(bot_cfg):
    LOGS.mkdir(exist_ok=True)
    display = bot_cfg["name"] or "bot-" + bot_cfg["token"][-4:]
    safe = re.sub(r"[^\w\-]+", "_", display, flags=re.UNICODE) or "bot"
    log_path = LOGS / f"{safe}.log"
    env = build_env(bot_cfg)
    handle = open(log_path, "a", encoding="utf-8")
    handle.write(f"\n=== {datetime.now():%d.%m.%Y %H:%M:%S} запуск {display} ===\n")
    handle.flush()
    proc = subprocess.Popen(
        [str(PYTHON), str(BASE / "bot.py")],
        cwd=str(BASE),
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
    )
    return proc, handle, log_path


def main():
    bots = read_config()
    if not bots:
        print(f"Нет ботов. Заполни {CONFIG} по шаблону:\n    имя | токен | аватарка | промпт")
        input("Enter — выход")
        return
    running = {}
    restarts = {}
    for cfg in bots:
        proc, handle, path = start(cfg)
        running[cfg["name"]] = {"cfg": cfg, "proc": proc, "handle": handle, "path": path}
        print(f"запущен: {cfg['name']} (pid {proc.pid}) → {path.name}")
    print("\nCtrl+C — остановить все. Логи в папке logs.\n")
    try:
        while True:
            time.sleep(SUPERVISOR_TICK)
            for name, item in list(running.items()):
                code = item["proc"].poll()
                if code is None:
                    continue
                item["handle"].close()
                count = restarts.get(name, 0) + 1
                if count > MAX_RESTARTS:
                    print(f"{name}: упал {count} раз, больше не перезапускаю (см. logs)")
                    running.pop(name, None)
                    continue
                if code != 0:
                    print(f"{name}: процесс завершился с кодом {code}, перезапуск {count}/{MAX_RESTARTS}")
                else:
                    print(f"{name}: остановлен, перезапуск {count}/{MAX_RESTARTS}")
                restarts[name] = count
                time.sleep(2)
                proc, handle, path = start(item["cfg"])
                item.update({"proc": proc, "handle": handle, "path": path})
    except KeyboardInterrupt:
        print("\nОстанавливаю всех…")
        for name, item in running.items():
            try:
                item["proc"].terminate()
            except Exception:
                pass
        for name, item in running.items():
            try:
                item["proc"].wait(timeout=10)
            except Exception:
                item["proc"].kill()
            try:
                item["handle"].close()
            except Exception:
                pass
        print("Готово.")


if __name__ == "__main__":
    main()
