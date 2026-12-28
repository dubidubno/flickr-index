"""
AI-generated descriptions, stored in ai_descriptions.json as
{photo_id: {model_id: {"text": ..., "created": ..., ...}}}.

Each description has a prompt_hash; the prompt texts are in ai_prompts.json by hash.
"""

import hashlib
import json
import os
from pathlib import Path

AI_DESCRIPTIONS_FILE = Path("ai_descriptions.json")
AI_PROMPTS_FILE = Path("ai_prompts.json")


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


def current_prompt() -> dict:
    """The prompt in prompts/, as {"system", "user"}. "user" is a template."""
    return {
        "system": Path("prompts/caption_system.txt").read_text(encoding="utf-8").strip(),
        "user": Path("prompts/caption_user.txt").read_text(encoding="utf-8"),
    }


def prompt_hash(prompt: dict) -> str:
    return hashlib.sha256(f"{prompt['system']}\0{prompt['user']}".encode()).hexdigest()[:8]


def load_prompts() -> dict:
    return load_json(AI_PROMPTS_FILE, {})


def remember_prompt(prompt: dict) -> str:
    """Save the prompt text so it can still be shown after prompts/ changes. Returns its hash."""
    key = prompt_hash(prompt)
    prompts = load_prompts()
    if key not in prompts:
        save_json(AI_PROMPTS_FILE, prompts | {key: prompt})
    return key
