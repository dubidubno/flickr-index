"""
Build web pages for comparing the AI descriptions of every photo.

Writes to ai-review/ in the output directory, so the pages go online with the
regular site, which doesn't link to them.

Usage:
    uv run ai_review.py
"""

import logging
import os
import sys
from pathlib import Path

import main as sync  # also changes to the project directory
import ai_descriptions
import flickr_client
import generator
from config import settings

REVIEW_DIR = Path(settings.output_dir) / "ai-review"


def image_name(raw: dict) -> str:
    """Path of the large image below photo-files/."""
    return f"{sync._hash_dir(raw['id'])}/{raw['id']}_{raw['secret']}_b.jpg"


def local_image(raw: dict) -> Path:
    return Path(settings.output_dir) / "photo-files" / image_name(raw)


def cost(model: dict, tokens_in: int, tokens_out: int) -> float:
    return (tokens_in * model["price_in"] + tokens_out * model["price_out"]) / 1_000_000


def summarise(models: list[dict], photo_ids: list[str], store: dict) -> list[dict]:
    """Totals and averages per model over the given photos."""
    rows = []
    for model in models:
        done = [store[pid][model["id"]] for pid in photo_ids if model["id"] in store.get(pid, {})]
        n = len(done)
        rows.append({
            "id": model["id"],
            "currency": model.get("currency", ""),
            "count": n,
            "cost": sum(cost(model, d["input_tokens"], d["output_tokens"]) for d in done) if "price_in" in model else None,
            "seconds": sum(d["seconds"] for d in done) / n if n else 0,
            "words": sum(len(d["text"].split()) for d in done) / n if n else 0,
        })
    return rows


def all_models(store: dict) -> list[dict]:
    """Configured models, then any others that have stored descriptions."""
    models = [dict(m) for m in settings.get("ai_models", [])]
    configured = {m["id"] for m in models}
    others = {model_id for results in store.values() for model_id in results} - configured
    return models + [{"id": model_id} for model_id in sorted(others)]


def used_prompts(store: dict) -> list[dict]:
    """The prompts behind the stored descriptions, most recently used first."""
    results = [d for models in store.values() for d in models.values()]
    current = ai_descriptions.current_prompt()
    if ai_descriptions.prompt_hash(current) in {d["prompt_hash"] for d in results}:
        ai_descriptions.remember_prompt(current)  # covers results made before texts were saved
    texts = ai_descriptions.load_prompts()

    used: dict[str, dict] = {}
    for d in sorted(results, key=lambda d: d["created"], reverse=True):
        key = d["prompt_hash"]
        used.setdefault(key, {"hash": key, "count": 0, "last_used": d["created"][:10], "text": texts.get(key)})
        used[key]["count"] += 1
    return list(used.values())


def _photo(raw: dict, store: dict, models: list[dict]) -> dict:
    pid = raw["id"]
    results = store.get(pid, {})
    has_image = local_image(raw).exists()
    thumb = raw.get("url_q", "")
    thumb_name = f"{sync._hash_dir(pid)}/{os.path.basename(thumb)}"
    has_thumb = bool(thumb) and (Path(settings.output_dir) / "photo-files" / thumb_name).exists()
    remote = f"https://live.staticflickr.com/{raw['server']}/{pid}_{raw['secret']}_b.jpg"
    return {
        "id": pid,
        "title": raw.get("title", "").strip() or "Untitled",
        "date": "" if str(raw.get("datetakenunknown", "0")) != "0" else raw.get("datetaken", ""),
        "tags": raw.get("tags", "").split(),
        "flickr_description": raw["description"]["_content"].strip(),
        "flickr_url": f"https://www.flickr.com/photos/{raw['owner']}/{pid}/",
        # Image paths are relative to ai-review/. Photos that main.py hasn't downloaded yet are shown straight from Flickr
        "image": f"../photo-files/{image_name(raw)}" if has_image else remote,
        "thumb": f"../photo-files/{thumb_name}" if has_thumb else thumb,
        "count": len(results),
        "results": [{
            "model": m["id"],
            "result": results.get(m["id"]),
            "outdated": m["id"] in results and results[m["id"]].get("photo_lastupdate") != raw.get("lastupdate"),
        } for m in models],
    }


def build() -> None:
    user_id = sync.resolve_user_id()
    if not user_id:
        sys.exit("flickr_user_id not set — run: uv run main.py --get-nsid <username>")

    store = ai_descriptions.load()
    models = all_models(store)
    logging.info("Fetching photo list from Flickr...")
    raw_photos = flickr_client.get_public_photos(flickr_client.get_api(), user_id)

    photos = [_photo(raw, store, models) for raw in raw_photos]
    photos.sort(key=lambda p: not p["count"])  # described photos first, otherwise newest first

    prompts = used_prompts(store)
    env = generator._env()
    page = env.get_template("review_photo.html")
    for i, photo in enumerate(photos):
        generator._write(REVIEW_DIR / "photos" / f"{photo['id']}.html", page.render(
            photo=photo,
            number=i + 1,
            total=len(photos),
            several_prompts=len(prompts) > 1,
            prev=photos[i - 1]["id"] if i else None,
            next=photos[i + 1]["id"] if i + 1 < len(photos) else None,
        ))
    generator._write(REVIEW_DIR / "index.html", env.get_template("review_index.html").render(
        photos=photos,
        described=sum(1 for p in photos if p["count"]),
        model_count=len(models),
        prompts=prompts,
        summary=summarise(models, [p["id"] for p in photos], store),
    ))

    # Remove pages for photos that are no longer public
    current = {p["id"] for p in photos}
    for path in (REVIEW_DIR / "photos").glob("*.html"):
        if path.stem not in current:
            path.unlink()

    logging.info("%d photos, %d with AI descriptions: %s",
                 len(photos), sum(1 for p in photos if p["count"]), (REVIEW_DIR / "index.html").resolve())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)-8s %(message)s")
    logging.getLogger("flickrapi").setLevel(logging.WARNING)
    build()
