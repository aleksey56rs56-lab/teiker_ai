import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent


def load_env():
    env_file = BASE / ".env"
    if not env_file.exists():
        print("Нет файла .env — скопируй .env.example в .env и заполни.")
        sys.exit(1)
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env()
key = os.environ.get("MISTRAL_API_KEY", "").strip()
model = os.environ.get("MODEL", "mistral-small-latest").strip()
token = os.environ.get("DISCORD_TOKEN", "").strip()

print("Ключ Mistral:", "есть" if key else "НЕТ")
print("Токен Discord:", "есть" if token else "НЕТ")
print("Модель:", model)

if not key:
    sys.exit(1)

payload = {
    "model": model,
    "messages": [{"role": "user", "content": "Ответь одним словом: работает?"}],
    "max_tokens": 20,
}
req = urllib.request.Request(
    "https://api.mistral.ai/v1/chat/completions",
    data=json.dumps(payload).encode("utf-8"),
    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
)
try:
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode("utf-8"))
    print("Ответ модели:", data["choices"][0]["message"]["content"].strip())
    print("OK — ключ рабочий.")
except urllib.error.HTTPError as e:
    body = e.read().decode("utf-8", "ignore")
    print(f"Ошибка HTTP {e.code}: {body[:300]}")
    if e.code == 401:
        print("Ключ неверный или удалён.")
    elif e.code == 404:
        print("Модель недоступна на твоём тарифе — попробуй open-mistral-nemo.")
    elif e.code == 429:
        print("Лимит запросов — попробуй позже.")
except Exception as e:
    print("Нет связи с API:", e)
