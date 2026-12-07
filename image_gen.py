"""Генерация картинок через Cloudflare Workers AI (Flux Schnell)."""

import base64
import json
import os

import aiohttp

DEFAULT_IMAGE_MODEL = "@cf/black-forest-labs/flux-1-schnell"


def run_url(api_url, model):
    base = api_url.split("/ai/v1/")[0].rstrip("/")
    return f"{base}/ai/run/{model}"


def guess_ext(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:2] == b"\xff\xd8":
        return "jpg"
    if data[8:12] == b"WEBP":
        return "webp"
    return "png"


async def generate(session, api_url, api_key, prompt, steps=4, model=None):
    model = model or os.environ.get("IMAGE_MODEL", DEFAULT_IMAGE_MODEL)
    url = run_url(api_url, model)
    payload = {"prompt": prompt[:1500], "steps": max(1, min(int(steps), 8))}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    async with session.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=120)) as r:
        body = await r.read()
        if r.status != 200:
            text = body[:200].decode("utf-8", "ignore")
            return None, f"Ошибка генерации ({r.status}): {text}"
    try:
        data = json.loads(body)
        b64 = data["result"]["image"]
    except Exception:
        return None, "Модель не вернула изображение."
    if b64.startswith("data:"):
        b64 = b64.split(",", 1)[1]
    try:
        return base64.b64decode(b64), None
    except Exception:
        return None, "Не смог собрать картинку из ответа."
