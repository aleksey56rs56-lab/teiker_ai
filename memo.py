"""Долговременная память о собеседниках."""

import json
import time

import extras

FILE = extras.storage_path("memory.json")
MAX_NOTES = 80
IN_PROMPT = 12


def _log(msg):
    path = extras.storage_path("memo.log")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%d.%m.%Y %H:%M:%S')}] memo: {msg}\n")
        if path.stat().st_size > 1024 * 1024:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[-1000:]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def load():
    try:
        if FILE.exists():
            return json.loads(FILE.read_text(encoding="utf-8"))
    except Exception as e:
        _log(f"read error {e!r}")
    return {}


def save(data):
    extras.save_json(FILE, data)


def notes(user_id):
    rec = load().get(str(user_id)) or {}
    return rec.get("notes") or []


def add(user_id, text, kind="fact"):
    text = " ".join((text or "").split())[:300]
    if len(text) < 3:
        return False
    data = load()
    rec = data.setdefault(str(user_id), {"notes": [], "updated": 0})
    existing = {n.get("text", "").lower() for n in rec["notes"]}
    if text.lower() in existing:
        return False
    rec["notes"].append({"text": text, "kind": kind, "ts": int(time.time())})
    rec["notes"] = rec["notes"][-MAX_NOTES:]
    rec["updated"] = int(time.time())
    save(data)
    return True


def forget(user_id, fragment=None):
    data = load()
    rec = data.get(str(user_id))
    if not rec:
        return 0
    if fragment:
        before = len(rec["notes"])
        rec["notes"] = [n for n in rec["notes"] if fragment.lower() not in n.get("text", "").lower()]
        removed = before - len(rec["notes"])
    else:
        removed = len(rec["notes"])
        rec["notes"] = []
    save(data)
    return removed


def prompt_for(user_id, limit=IN_PROMPT):
    items = notes(user_id)[-limit:]
    if not items:
        return ""
    lines = "\n".join(f"- {n.get('text')}" for n in items)
    return ("Что ты знаешь о собеседнике (используй естественно, не перечисляй списком, "
            "если он сам не спросил):\n" + lines)
