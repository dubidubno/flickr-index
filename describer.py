"""
Sends photos to AI models and saves each result at once.
Shared by ai_job.py (the site) and describe_sample.py (model comparison).

This costs money. main.py must never import it.
"""

import logging
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import main as sync  # also changes to the project directory
import ai_client
import ai_descriptions
import flickr_client
from config import settings

PRICE_NOTE = "Token prices must be updated manually"

# Average tokens per photo in the GLM 5.3 Flash test, for cost estimates. Claude uses far fewer output tokens
EST_INPUT, EST_OUTPUT = 1350, 1150

_WORKERS = 5
_MAX_FAILURES_IN_A_ROW = 10

# Titles that are only a camera filename (IMG_2793, _MG_4094) say nothing about the photo
_CAMERA_TITLE = re.compile(r"_?(IMG|MG|DSC|DSCF|DSCN|P|MVI|PXL|I1A)[-_]?\d+.*", re.IGNORECASE)


def image_name(raw: dict) -> str:
    """Path of the large image below photo-files/."""
    return f"{sync._hash_dir(raw['id'])}/{raw['id']}_{raw['secret']}_b.jpg"


def local_image(raw: dict) -> Path:
    return Path(settings.output_dir) / "photo-files" / image_name(raw)


def cost(model: dict, tokens_in: int, tokens_out: int) -> float:
    return (tokens_in * model["price_in"] + tokens_out * model["price_out"]) / 1_000_000


def albums_by_photo(flickr, user_id: str, photo_ids: set[str]) -> dict[str, list[str]]:
    """The album titles of each of the given photos."""
    albums: dict[str, list[str]] = {}
    for album in flickr_client.get_albums(flickr, user_id):
        for photo in flickr_client.get_album_photos(flickr, album["id"], user_id):
            if photo["id"] in photo_ids:
                albums.setdefault(photo["id"], []).append(album["title"]["_content"])
    return albums


def build_context(raw: dict, albums: list[str], location: dict) -> dict:
    """The values for prompts/caption_user.txt. Empty string means unknown."""
    title = raw.get("title", "").strip()
    date = raw.get("datetaken", "").partition(" ")[0]
    if str(raw.get("datetakenunknown", "0")) != "0":
        date = ""
    elif str(raw.get("datetakengranularity", "0")) != "0":
        date = date[:4]  # only the month or year is known
    return {
        "album": "; ".join(albums),
        "date": date,
        "location": ", ".join(location[k] for k in ("locality", "county", "region", "country") if location.get(k)),
        "title": "" if _CAMERA_TITLE.fullmatch(title) else title,
        "tags": ", ".join(raw.get("tags", "").split()),
    }


def render_prompt(template: str, context: dict) -> str:
    """Fill in the template, dropping lines whose values are all empty."""
    lines = []
    for line in template.splitlines():
        fields = re.findall(r"\{(\w+)\}", line)
        if fields and not any(context[f] for f in fields):
            continue
        lines.append(re.sub(r"\{(\w+)\}", lambda m: context[m[1]], line))
    return "\n".join(lines).strip() or "No details are known about this photo."


def usable_models(models: list[dict]) -> list[dict]:
    """Drop models without an API key, and Hetzner models that Hetzner doesn't offer."""
    usable = []
    offered = None
    for model in models:
        provider = model["provider"]
        if not ai_client.has_key(provider):
            logging.error("Skipping %s: FLICKR_INDEX_%s_API_KEY is not set in .env", model["id"], provider.upper())
            continue
        if provider == "hetzner":
            if offered is None:
                try:
                    offered = ai_client.list_hetzner_models()
                except ai_client.ModelUnavailable as exc:
                    logging.error("Could not get Hetzner's model list. Check the connection, and FLICKR_INDEX_HETZNER_API_KEY in .env: %s", exc)
                    offered = []
            if not offered:
                logging.error("Skipping %s", model["id"])
                continue
            if model["id"] not in offered:
                logging.error("Skipping %s: not offered by Hetzner. Available: %s",
                              model["id"], ", ".join(offered))
                continue
        usable.append(model)
    return usable


def run(todo: list[tuple[dict, dict]], store: dict, prompt: dict, folder: Path,
        file: str = ai_descriptions.DESCRIPTIONS, parse: Callable[[dict], dict] | None = None) -> list[dict]:
    """
    Describe each (photo, model) pair, saving every result at once. Returns the new results.

    A photo has "id", "image", "context" and optionally "extra", which is saved with the result.
    parse can turn the AI's answer into something else; it raises DescribeError if the answer is unusable.
    """
    prompt_hash = ai_descriptions.remember_prompt(folder, prompt)
    stopped: set[str] = set()  # models that get no more calls
    in_a_row: dict[str, int] = {}
    done = []

    def work(photo: dict, model: dict) -> dict | None:
        if model["id"] in stopped:
            return None
        result = ai_client.describe(
            model["provider"], model["id"], Path(photo["image"]),
            prompt["system"], render_prompt(prompt["user"], photo["context"]),
        )
        return parse(result) if parse else result

    def stop(model_id: str, reason: str) -> None:
        if model_id not in stopped:
            stopped.add(model_id)
            logging.error("Stopping %s: %s", model_id, reason)

    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        futures = {pool.submit(work, photo, model): (photo, model) for photo, model in todo}
        try:
            for i, future in enumerate(as_completed(futures), 1):
                photo, model = futures[future]
                mid = model["id"]
                try:
                    result = future.result()
                except ai_client.ModelUnavailable as exc:
                    stop(mid, str(exc))
                    continue
                except (ai_client.DescribeError, OSError) as exc:  # OSError: image can't be read
                    logging.warning("[%d/%d] %s %s failed: %s", i, len(todo), photo["id"], mid, exc)
                    in_a_row[mid] = in_a_row.get(mid, 0) + 1
                    if in_a_row[mid] >= _MAX_FAILURES_IN_A_ROW:
                        stop(mid, f"{in_a_row[mid]} failures in a row, the last one: {exc}")
                    continue
                if result is None:
                    continue
                in_a_row[mid] = 0
                store.setdefault(photo["id"], {})[mid] = {
                    **result,
                    "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "prompt_hash": prompt_hash,
                    **photo.get("extra", {}),
                }
                ai_descriptions.save(folder, store, file)
                done.append(result)
                logging.info("[%d/%d] %s %s: %s", i, len(todo), photo["id"], mid,
                             result["text"] if "text" in result else ", ".join(result["tags"]))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return done
