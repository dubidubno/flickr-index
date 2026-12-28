"""
AI-generated descriptions, stored in ai_descriptions.json as
{photo_id: {model_id: {"text": ..., "created": ..., ...}}}.
"""

import json
import os
from pathlib import Path

AI_DESCRIPTIONS_FILE = Path("ai_descriptions.json")


def load_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)  # atomic on POSIX


def load() -> dict:
    return load_json(AI_DESCRIPTIONS_FILE, {})


def save(descriptions: dict) -> None:
    save_json(AI_DESCRIPTIONS_FILE, descriptions)
