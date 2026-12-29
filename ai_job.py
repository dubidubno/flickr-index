"""
Runs one AI model over all public photos and saves an answer for each, for the photo pages.
Shared by describe_all.py (descriptions) and ai_tags.py (tags), which each define a Job.

This costs money, so it is only run by hand: it shows the estimated cost, asks before it
starts, and refuses to run outside a terminal. main.py must never import it.

Results are saved one by one, so an interrupted run resumes where it stopped.

Each run also checks Hetzner's model list and tells you about new models, and if the model
in use has been updated, removed or has a newer version. It never switches model by itself.

Everything shown on screen is also written to the program's log file.
"""

import argparse
import hashlib
import json
import logging
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import NoReturn

import main as sync  # also changes to the project directory
import ai_client
import ai_descriptions
import flickr_client
import state
from config import settings
from describer import (
    EST_INPUT, EST_OUTPUT, PRICE_NOTE, albums_by_photo, build_context, cost, image_name, local_image, run, usable_models,
)

FOLDER = ai_descriptions.PRODUCTION
SEEN_MODELS_FILE = Path("ai_models_seen.json")  # Hetzner's model list at the previous run

_file_log = logging.getLogger("ai_job.file")  # writes to the log file only


@dataclass(frozen=True)
class Job:
    """What one program asks the AI for, and the words it uses on screen."""
    program: str        # "describe_all.py"; the log file has the same name
    model_setting: str  # name of the setting with the model ID
    data_file: str      # where the results are saved
    system_prompt: str  # file in prompts/
    one: str            # "an AI description"
    many: str           # "descriptions"
    verb: str           # "describe"
    done: str           # "described"
    parse: Callable[[dict], dict] | None = None  # turns the AI's answer into what is saved

    @property
    def log_file(self) -> Path:
        return Path("logs") / Path(self.program).with_suffix(".log")


def setup_logging(log_file: Path) -> None:
    """Log messages go to the screen and the log file (1 MB × 8 backups)."""
    log_file.parent.mkdir(exist_ok=True)
    to_file = RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=8, encoding="utf-8")
    to_file.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(message)s", "%Y-%m-%dT%H:%M:%S"))
    to_screen = logging.StreamHandler()
    to_screen.setFormatter(logging.Formatter("%(levelname)-8s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[to_screen, to_file])
    for name in ("httpx", "httpx2", "flickrapi"):
        logging.getLogger(name).setLevel(logging.WARNING)
    _file_log.addHandler(to_file)
    _file_log.propagate = False


def say(text: str) -> None:
    """Print plain text, and write it to the log file."""
    print(text)
    for line in text.strip().splitlines():
        _file_log.info(line)


def fail(text: str) -> NoReturn:
    _file_log.error(text)
    sys.exit(text)


def chosen_model(setting: str) -> dict:
    model_id = settings.get(setting, "")
    if not model_id:
        fail(f'{setting} is not set in settings.yaml, e.g. {setting}: "zai-org/GLM-5.3-Flash"')
    for model in settings.get("ai_models", []):
        if model["id"] == model_id:
            return dict(model)
    fail(f"{setting} is {model_id}, which is not in ai_models in settings.yaml")


def _version(model_id: str) -> tuple[str, tuple[int, ...]]:
    """Split off the version: "zai-org/GLM-5.3-Flash" -> ("zai-org/glm-#-flash", (5, 3))."""
    match = re.search(r"\d+(\.\d+)*", model_id)
    if not match:
        return model_id.lower(), ()
    family = model_id[:match.start()] + "#" + model_id[match.end():]
    return family.lower(), tuple(int(n) for n in match[0].split("."))


def check_models(model: dict) -> None:
    """Report what has changed in Hetzner's model list. Stops if the model in use is gone."""
    if model["provider"] != "hetzner" or not ai_client.has_key("hetzner"):
        return
    try:
        offered = ai_client.hetzner_models()
    except ai_client.ModelUnavailable as exc:
        logging.warning("Could not check Hetzner's models: %s", exc)
        return
    seen = ai_descriptions.load_json(SEEN_MODELS_FILE, {})
    mid = model["id"]

    # Hetzner lists some models under several names; show those on one line
    new: dict[str, list[str]] = {}
    for name in sorted(offered.keys() - seen.keys()) if seen else []:
        new.setdefault(offered[name]["root"] or name, []).append(name)
    for names in new.values():
        say(f"NEW MODEL at Hetzner: {' = '.join(names)}")

    family, version = _version(mid)
    for name in sorted(offered):
        other_family, other_version = _version(name)
        if other_family == family and other_version > version:
            say(f"NEWER VERSION of the model you use: {name} (you use {mid})")

    if mid in offered and mid in seen:
        if offered[mid]["root"] != seen[mid]["root"]:
            say(f"UPDATED: Hetzner has replaced {mid} ({seen[mid]['root']} -> {offered[mid]['root']})")
        elif offered[mid]["created"] != seen[mid]["created"]:
            say(f"POSSIBLY UPDATED: {mid} has a new date at Hetzner, but the same model file")

    ai_descriptions.save_json(SEEN_MODELS_FILE, offered)
    if mid not in offered:
        fail(f"{mid} is no longer offered by Hetzner. Available: {', '.join(sorted(offered))}")


def input_hash(raw: dict, context: dict) -> str:
    """Changes when the image or the details sent to the AI change."""
    return hashlib.sha256(json.dumps([image_name(raw), context], sort_keys=True).encode()).hexdigest()[:16]


def get_photos() -> list[dict]:
    """All public photos, newest first. Uses Flickr, and the images and locations main.py has saved."""
    user_id = sync.resolve_user_id()
    if not user_id:
        fail("flickr_user_id not set — run: uv run main.py --get-nsid <username>")
    flickr = flickr_client.get_api()
    say("Fetching photos and albums from Flickr...")
    raw_photos = flickr_client.get_public_photos(flickr, user_id)
    albums = albums_by_photo(flickr, user_id, {raw["id"] for raw in raw_photos})
    synced = state.load()["photos"]

    photos = []
    for raw in raw_photos:
        pid = raw["id"]
        # Sorted, so rearranging the albums on Flickr doesn't count as a change
        context = build_context(raw, sorted(albums.get(pid, [])), synced.get(pid, {}).get("location") or {})
        photos.append({
            "id": pid,
            "image": str(local_image(raw)),
            "downloaded": pid in synced and local_image(raw).exists(),
            "context": context,
            "extra": {"input_hash": input_hash(raw, context)},
        })
    return photos


def estimate(model: dict, count: int, store: dict) -> float:
    """Expected cost, from the average tokens of the results made so far."""
    done = [results[model["id"]] for results in store.values() if model["id"] in results]
    if done:
        tokens_in = sum(d["input_tokens"] for d in done) / len(done)
        tokens_out = sum(d["output_tokens"] for d in done) / len(done)
    else:
        tokens_in, tokens_out = EST_INPUT, EST_OUTPUT
    return cost(model, count * tokens_in, count * tokens_out)


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(job: Job) -> None:
    parser = argparse.ArgumentParser(
        description=f"{job.verb.capitalize()} all public photos with AI. Costs money; asks before it starts")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be done and the cost, without AI calls")
    parser.add_argument("--limit", type=positive_int, metavar="N", help=f"{job.verb.capitalize()} at most N photos, newest first")
    parser.add_argument("--update", action="store_true", help=f"Also redo changed photos and {job.many} from an older prompt")
    args = parser.parse_args()

    setup_logging(job.log_file)
    _file_log.info("START %s", " ".join(sys.argv[1:]))
    try:
        _run(job, args)
    except Exception:
        _file_log.exception("Stopped by an unexpected error")
        raise


def _run(job: Job, args: argparse.Namespace) -> None:
    if not args.dry_run and not sys.stdin.isatty():
        fail(f"{job.program} costs money and only runs in a terminal, where you can confirm the cost")
    if Path("sample.json").exists():
        fail("Files from the model comparison are still in the project folder. Move them first:\n"
             "  mkdir -p ai-review && mv sample.json ai_descriptions*.json ai_prompts.json ai-review/")

    model = chosen_model(job.model_setting)
    check_models(model)
    if not args.dry_run and not usable_models([model]):
        sys.exit(1)

    prompt = ai_descriptions.current_prompt(job.system_prompt)
    prompt_hash = ai_descriptions.prompt_hash(prompt)
    store = ai_descriptions.load(FOLDER, job.data_file)
    photos = get_photos()

    missing, changed, old_prompt, not_downloaded = [], [], [], []
    for photo in photos:
        result = store.get(photo["id"], {}).get(model["id"])
        if not photo["downloaded"]:
            not_downloaded.append(photo)
        elif result is None:
            missing.append(photo)
        elif result.get("input_hash") != photo["extra"]["input_hash"]:
            changed.append(photo)
        elif result["prompt_hash"] != prompt_hash:
            old_prompt.append(photo)

    redo = "" if args.update else " (redo with --update)"
    say(f"\n{len(photos)} public photos, {len(missing)} without {job.one}")
    if changed:
        say(f"{len(changed)} changed since they were {job.done}{redo}")
    if old_prompt:
        say(f"{len(old_prompt)} {job.done} with an older prompt{redo}")
    if not_downloaded:
        say(f"{len(not_downloaded)} skipped because main.py has not downloaded them yet")

    todo = missing + (changed + old_prompt if args.update else [])
    todo = todo[:args.limit]
    if not todo:
        say("Nothing to do.")
        return

    currency = model["currency"]
    say(f"\n{len(todo)} photos to {job.verb} with {model['id']}")
    say(f"Price in settings.yaml: {model['price_in']:.2f} {currency} in / {model['price_out']:.2f} {currency} out "
        "per million tokens + tax")
    say(PRICE_NOTE)
    say(f"Estimated cost: {estimate(model, len(todo), store):.3f} {currency} + tax")
    if args.dry_run:
        return

    try:
        answer = input("Continue? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    _file_log.info("Continue? [y/N] %s", answer)
    if answer.strip().lower() not in ("y", "yes"):
        say("\nStopped. Nothing was sent to the AI.")
        return

    try:
        done = run([(photo, model) for photo in todo], store, prompt, FOLDER, job.data_file, job.parse)
    except KeyboardInterrupt:
        say(f"\nStopped. Finished {job.many} are saved; run the same command again to continue.")
        sys.exit(130)

    spent = cost(model, sum(d["input_tokens"] for d in done), sum(d["output_tokens"] for d in done))
    say(f"\n{len(done)} {job.done}, {len(todo) - len(done)} not. "
        f"Cost of the saved {job.many}: {spent:.3f} {currency} + tax")
    if done:
        say("They appear on the site at the next sync, or now with: uv run main.py")
    if len(done) < len(todo):
        say("Run the same command again to try the rest.")
        sys.exit(1)
