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
key = (os.environ.get("API_KEY") or os.environ.get("MISTRAL_API_KEY", "")).strip()
url = os.environ.get("API_URL", "https://api.mistral.ai/v1/chat/completions").strip()
model = os.environ.get("MODEL", "mistral-small-latest").strip()
token = os.environ.get("DISCORD_TOKEN", "").strip()

print("API-ключ:", "есть" if key else "НЕТ")
print("Токен Discord:", "есть" if token else "НЕТ")
print("URL:", url)
print("Модель:", model)

if not key:
    sys.exit(1)

payload = {
    "model": model,
    "messages": [{"role": "user", "content": "Ответь одним словом: работает?"}],
    "max_tokens": 20,
}
req = urllib.request.Request(
    url,
    data=json.dumps(payload).encode("utf-8"),
    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
)
try:
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.loads(r.read().decode("utf-8"))
    text = data["choices"][0]["message"]["content"].strip()
    print("Ответ модели:", text)
    print("OK — связка работает.")
except urllib.error.HTTPError as e:
    body = e.read().decode("utf-8", "ignore")
    print(f"Ошибка HTTP {e.code}: {body[:400]}")
    if e.code == 401:
        print("Ключ неверный или без нужных прав.")
    elif e.code == 402:
        print("Провайдер требует оплату — смени провайдера или модель.")
    elif e.code == 404:
        print("Модель или URL не найдены — проверь MODEL и API_URL.")
    elif e.code == 429:
        print("Лимит запросов — попробуй позже.")
except Exception as e:
    print("Нет связи с API:", e)

image_model = os.environ.get("IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell").strip()
base = url.split("/ai/v1/")[0].rstrip("/")
img_url = f"{base}/ai/run/{image_model}"
print("Модель картинок:", image_model)
img_payload = {"prompt": "новогодняя ёлка, минимализм", "steps": 2}
img_req = urllib.request.Request(
    img_url,
    data=json.dumps(img_payload).encode("utf-8"),
    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
)
try:
    with urllib.request.urlopen(img_req, timeout=120) as r:
        data = json.loads(r.read().decode("utf-8"))
    b64 = (data.get("result") or {}).get("image") or ""
    print("Картинка:", "OK, base64 " + str(len(b64)) + " симв." if b64 else "пусто")
except urllib.error.HTTPError as e:
    print(f"Картинки: ошибка HTTP {e.code}: {e.read().decode('utf-8', 'ignore')[:200]}")
except Exception as e:
    print("Картинки: нет связи:", e)
