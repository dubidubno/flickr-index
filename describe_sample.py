"""
Describe a random sample of photos with every configured AI model, for comparison.

All models get the same photos. The sample is kept in sample.json and results in
ai_descriptions.json, so an interrupted run resumes where it stopped. The comparison
pages in output/ai-review/ are rebuilt at the end (see ai_review.py).

Usage:
    uv run describe_sample.py --dry-run        # show photos, prompts and cost; no AI calls
    uv run describe_sample.py --count 1        # try one photo per model
    uv run describe_sample.py                  # 50 photos (tops up a smaller sample)
    uv run describe_sample.py --model glm      # only models whose ID contains "glm"
    uv run describe_sample.py --new-sample     # draw new photos
    uv run describe_sample.py --redo           # replace existing descriptions
    uv run describe_sample.py --list-models    # list the model IDs Hetzner offers
"""

import argparse
import hashlib
import logging
import random
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import main as sync  # also changes to the project directory
import ai_client
import ai_descriptions
import ai_review
import flickr_client
import state
from ai_review import cost, local_image, summarise
from config import settings

SAMPLE_FILE = Path("sample.json")

# Titles that are only a camera filename (IMG_2793, _MG_4094) say nothing about the photo
_CAMERA_TITLE = re.compile(r"_?(IMG|MG|DSC|DSCF|DSCN|P|MVI|PXL|I1A)[-_]?\d+.*", re.IGNORECASE)

# Rough tokens per photo, only used for the --dry-run estimate
_EST_INPUT, _EST_OUTPUT = 1350, 200


def build_context(raw: dict, albums: list[str], location: dict) -> dict:
    """The values for prompts/caption_user.txt. Empty string means unknown."""
    title = raw.get("title", "").strip()
    date, _, time = raw.get("datetaken", "").partition(" ")
    if str(raw.get("datetakenunknown", "0")) != "0":
        date = time = ""
    elif str(raw.get("datetakengranularity", "0")) != "0":
        time = ""  # only the month or year is known
        date = date[:4]
    return {
        "album": "; ".join(albums),
        "date": date,
        "time": time[:5],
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


def draw_photos(count: int, exclude: set[str]) -> list[dict]:
    """Pick random photos with no Flickr description, with the context for their prompts."""
    user_id = sync.resolve_user_id()
    if not user_id:
        sys.exit("flickr_user_id not set — run: uv run main.py --get-nsid <username>")
    flickr = flickr_client.get_api()

    logging.info("Fetching photo list from Flickr...")
    eligible = [
        raw for raw in flickr_client.get_public_photos(flickr, user_id)
        if raw["id"] not in exclude
        and not raw["description"]["_content"].strip()
        and local_image(raw).exists()
    ]
    if len(eligible) < count:
        logging.warning("Only %d eligible photos, wanted %d", len(eligible), count)
    chosen = random.sample(eligible, min(count, len(eligible)))
    logging.info("Picked %d of %d photos without a description", len(chosen), len(eligible))

    logging.info("Fetching albums...")
    ids = {raw["id"] for raw in chosen}
    albums: dict[str, list[str]] = {}
    for album in flickr_client.get_albums(flickr, user_id):
        for photo in flickr_client.get_album_photos(flickr, album["id"], user_id):
            if photo["id"] in ids:
                albums.setdefault(photo["id"], []).append(album["title"]["_content"])

    synced = state.load()["photos"]
    photos = []
    for raw in chosen:
        pid = raw["id"]
        location = synced.get(pid, {}).get("location")
        if location is None:
            location = flickr_client.get_location(flickr, pid)
        photos.append({
            "id": pid,
            "image": str(local_image(raw)),
            "url": f"https://www.flickr.com/photos/{raw['owner']}/{pid}/",
            "lastupdate": raw.get("lastupdate", ""),
            "context": build_context(raw, albums.get(pid, []), location),
        })
    return photos


def get_sample(count: int, new: bool, described: set[str]) -> list[dict]:
    """Load the saved sample, topping it up to `count` photos if needed."""
    sample = [] if new else ai_descriptions.load_json(SAMPLE_FILE, [])
    if len(sample) < count:
        sample += draw_photos(count - len(sample), described | {p["id"] for p in sample})
        ai_descriptions.save_json(SAMPLE_FILE, sample)
    return sample[:count]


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
                    logging.error("Could not list Hetzner's models: %s", exc)
                    offered = []
            if model["id"] not in offered:
                logging.error("Skipping %s: not offered by Hetzner. Available: %s",
                              model["id"], ", ".join(offered) or "unknown")
                continue
        usable.append(model)
    return usable


def run(models: list[dict], sample: list[dict], store: dict, system: str, template: str, redo: bool) -> int:
    """Describe every missing photo/model pair, saving each result at once. Returns the failure count."""
    prompt_hash = hashlib.sha256(f"{system}\0{template}".encode()).hexdigest()[:8]
    todo = [
        (photo, model) for photo in sample for model in models
        if redo or model["id"] not in store.get(photo["id"], {})
    ]
    logging.info("%d descriptions to make, %d already done", len(todo), len(sample) * len(models) - len(todo))

    unavailable: set[str] = set()

    def work(photo: dict, model: dict) -> dict | None:
        if model["id"] in unavailable:
            return None
        return ai_client.describe(
            model["provider"], model["id"], Path(photo["image"]),
            system, render_prompt(template, photo["context"]),
        )

    failures = 0
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = {pool.submit(work, photo, model): (photo, model) for photo, model in todo}
        try:
            for i, future in enumerate(as_completed(futures), 1):
                photo, model = futures[future]
                try:
                    result = future.result()
                except ai_client.ModelUnavailable as exc:
                    failures += 1
                    if model["id"] not in unavailable:
                        unavailable.add(model["id"])
                        logging.error("Giving up on %s: %s", model["id"], exc)
                    continue
                except ai_client.DescribeError as exc:
                    failures += 1
                    logging.warning("[%d/%d] %s %s failed: %s", i, len(todo), photo["id"], model["id"], exc)
                    continue
                if result is None:
                    failures += 1
                    continue
                store.setdefault(photo["id"], {})[model["id"]] = {
                    **result,
                    "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "prompt_hash": prompt_hash,
                    "photo_lastupdate": photo["lastupdate"],
                }
                ai_descriptions.save(store)
                logging.info("[%d/%d] %s %s: %s", i, len(todo), photo["id"], model["id"], result["text"])
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return failures


def dry_run(models: list[dict], sample: list[dict], store: dict, template: str, redo: bool) -> None:
    for photo in sample:
        print(f"\n{photo['id']}  {photo['image']}\n{photo['url']}")
        print(render_prompt(template, photo["context"]))
    print("\nEstimated cost of what is left to do:")
    for model in models:
        n = sum(redo or model["id"] not in store.get(p["id"], {}) for p in sample)
        estimate = cost(model, n * _EST_INPUT, n * _EST_OUTPUT)
        key = "" if ai_client.has_key(model["provider"]) else "  (no API key set)"
        print(f"  {model['id']:<28} {n:>3} photos  {estimate:.3f} {model['currency']}{key}")


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description="Describe a random photo sample with every AI model")
    parser.add_argument("--count", type=positive_int, default=50, help="Number of photos (default 50)")
    parser.add_argument("--model", metavar="TEXT", help="Only use models whose ID contains TEXT")
    parser.add_argument("--dry-run", action="store_true", help="Pick photos and show prompts and cost, without AI calls")
    parser.add_argument("--new-sample", action="store_true", help="Draw new photos instead of reusing sample.json")
    parser.add_argument("--redo", action="store_true", help="Replace existing descriptions")
    parser.add_argument("--list-models", action="store_true", help="List the model IDs Hetzner offers, then exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)-8s %(message)s")
    for name in ("httpx", "httpx2", "flickrapi"):
        logging.getLogger(name).setLevel(logging.WARNING)

    if args.list_models:
        if not ai_client.has_key("hetzner"):
            sys.exit("FLICKR_INDEX_HETZNER_API_KEY is not set in .env")
        try:
            print("\n".join(ai_client.list_hetzner_models()))
        except ai_client.ModelUnavailable as exc:
            sys.exit(f"Could not list Hetzner's models: {exc}")
        return

    models = [dict(m) for m in settings.get("ai_models", [])]
    models = [m for m in models if not args.model or args.model.lower() in m["id"].lower()]
    if not models:
        sys.exit("No matching models in ai_models in settings.yaml")

    system = Path("prompts/caption_system.txt").read_text(encoding="utf-8").strip()
    template = Path("prompts/caption_user.txt").read_text(encoding="utf-8")
    store = ai_descriptions.load()

    if not args.dry_run:
        wanted = len(models)
        models = usable_models(models)
        if not models:
            sys.exit(1)

    sample = get_sample(args.count, args.new_sample, set(store))

    if args.dry_run:
        dry_run(models, sample, store, template, args.redo)
        return

    failures = run(models, sample, store, system, template, args.redo)
    for row in summarise(models, [p["id"] for p in sample], store):
        logging.info("%s: %d/%d done, %.3f %s, %.1fs and %.0f words on average",
                     row["id"], row["count"], len(sample), row["cost"], row["currency"], row["seconds"], row["words"])
    ai_review.build()
    if failures:
        logging.warning("%d failed — run again to retry them", failures)
    if failures or len(models) < wanted:
        sys.exit(1)


if __name__ == "__main__":
    main()
