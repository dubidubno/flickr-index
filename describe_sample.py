"""
Describe a random sample of photos with every configured AI model, for comparison.

All models get the same photos. The sample and the results are kept in ai-review/, apart
from the site's own descriptions, so an interrupted run resumes where it stopped. The
comparison pages in output/ai-review/ are rebuilt at the end (see ai_review.py).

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
import logging
import random
import sys

import main as sync  # also changes to the project directory
import ai_client
import ai_descriptions
import ai_review
import flickr_client
import state
from ai_review import summarise
from config import settings
from describer import (
    EST_INPUT, EST_OUTPUT, PRICE_NOTE, albums_by_photo, build_context, cost, local_image, render_prompt, run, usable_models,
)

SAMPLE_FILE = ai_descriptions.REVIEW / "sample.json"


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
    albums = albums_by_photo(flickr, user_id, {raw["id"] for raw in chosen})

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


def dry_run(models: list[dict], sample: list[dict], store: dict, template: str, redo: bool) -> None:
    for photo in sample:
        print(f"\n{photo['id']}  {photo['image']}\n{photo['url']}")
        print(render_prompt(template, photo["context"]))
    print(f"\nEstimated cost of what is left to do (too high for Claude). {PRICE_NOTE}")
    for model in models:
        n = sum(redo or model["id"] not in store.get(p["id"], {}) for p in sample)
        estimate = cost(model, n * EST_INPUT, n * EST_OUTPUT)
        key = "" if ai_client.has_key(model["provider"]) else "  (no API key set)"
        print(f"  {model['id']:<28} {n:>3} photos  {estimate:.3f} {model['currency']} + tax{key}")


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

    prompt = ai_descriptions.current_prompt()
    store = ai_descriptions.load(ai_descriptions.REVIEW)

    if not args.dry_run:
        wanted = len(models)
        models = usable_models(models)
        if not models:
            sys.exit(1)

    sample = get_sample(args.count, args.new_sample, set(store))

    if args.dry_run:
        dry_run(models, sample, store, prompt["user"], args.redo)
        return

    todo = [
        ({**photo, "extra": {"photo_lastupdate": photo["lastupdate"]}}, model)
        for photo in sample for model in models
        if args.redo or model["id"] not in store.get(photo["id"], {})
    ]
    logging.info("%d descriptions to make, %d already done", len(todo), len(sample) * len(models) - len(todo))
    failures = len(todo) - len(run(todo, store, prompt, ai_descriptions.REVIEW))
    for row in summarise(models, [p["id"] for p in sample], store):
        logging.info("%s: %d/%d done, %.3f %s + tax, %.1fs and %.0f words on average",
                     row["id"], row["count"], len(sample), row["cost"], row["currency"], row["seconds"], row["words"])
    ai_review.build()
    if failures:
        logging.warning("%d failed — run again to retry them", failures)
    if failures or len(models) < wanted:
        sys.exit(1)


if __name__ == "__main__":
    main()
