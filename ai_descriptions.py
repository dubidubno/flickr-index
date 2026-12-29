"""
Reads and writes AI-generated descriptions and tags. Makes no AI calls.

ai_descriptions.json holds {photo_id: {model_id: {"text": ..., "created": ..., ...}}}.
ai_tags.json is the same, with a list of "tags" instead of "text".
Each result has a prompt_hash; the prompt texts are in ai_prompts.json by hash.

The site's files are in the project directory (PRODUCTION). The model comparison has
its own files in ai-review/ (REVIEW).
"""

import hashlib
import json
import os
import re
from pathlib import Path

PRODUCTION = Path(".")
REVIEW = Path("ai-review")

DESCRIPTIONS = "ai_descriptions.json"
TAGS = "ai_tags.json"
_PROMPTS = "ai_prompts.json"


def load_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)  # atomic on POSIX


def load(folder: Path, file: str = DESCRIPTIONS) -> dict:
    return load_json(folder / file, {})


def save(folder: Path, results: dict, file: str = DESCRIPTIONS) -> None:
    save_json(folder / file, results)


def for_site(model_id: str, file: str = DESCRIPTIONS) -> dict[str, dict]:
    """The results to show on the site, by photo ID. Empty if no model is chosen."""
    if not model_id:
        return {}
    return {pid: results[model_id] for pid, results in load(PRODUCTION, file).items() if model_id in results}


def tag_key(tag: str) -> str:
    """For comparing tags. Flickr removes case, spaces and signs too: "United Kingdom" -> "unitedkingdom"."""
    return re.sub(r"[\W_]+", "", tag).lower()


def current_prompt(system_file: str = "caption_system.txt") -> dict:
    """The prompt in prompts/, as {"system", "user"}. "user" is a template."""
    return {
        "system": (Path("prompts") / system_file).read_text(encoding="utf-8").strip(),
        "user": Path("prompts/caption_user.txt").read_text(encoding="utf-8"),
    }


def prompt_hash(prompt: dict) -> str:
    return hashlib.sha256(f"{prompt['system']}\0{prompt['user']}".encode()).hexdigest()[:8]


def load_prompts(folder: Path) -> dict:
    return load_json(folder / _PROMPTS, {})


def remember_prompt(folder: Path, prompt: dict) -> str:
    """Save the prompt text so it can still be shown after prompts/ changes. Returns its hash."""
    key = prompt_hash(prompt)
    prompts = load_prompts(folder)
    if key not in prompts:
        save_json(folder / _PROMPTS, prompts | {key: prompt})
    return key
