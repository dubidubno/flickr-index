"""
flickr-index — generate static HTML pages from your public Flickr photos.

Usage:
    python main.py                    # full sync (skips already-downloaded files)
    python main.py --force            # re-download everything, re-fetch EXIF/location
    python main.py --remove-many      # allow removing more than 50 photos from the site
    python main.py --cron             # suppress console output (log to file only)
    python main.py --debug            # verbose DEBUG output
    python main.py --test-api-connection
    python main.py --get-nsid <username>
"""

import argparse
import hashlib
import json
import logging
import math
import os
import smtplib
import socket
import sys
import traceback
from datetime import datetime, timezone
from email.message import EmailMessage
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse

# Always run from the directory where main.py lives
os.chdir(Path(__file__).parent)

from slugify import slugify

import ai_descriptions
import cleanup
import flickr_client
import generator
import state
from config import settings


def setup_logging(cron: bool, debug: bool) -> logging.Logger:
    level = logging.DEBUG if debug else logging.INFO
    fmt = "%(asctime)s %(levelname)-8s %(message)s"
    datefmt = "%Y-%m-%dT%H:%M:%S"

    log = logging.getLogger()
    log.setLevel(level)

    # Always log to file with rotation (1 MB × 8 backups)
    Path("logs").mkdir(exist_ok=True)
    fh = RotatingFileHandler("logs/sync.log", maxBytes=1_000_000, backupCount=8, encoding="utf-8")
    fh.setFormatter(logging.Formatter(fmt, datefmt))
    log.addHandler(fh)

    # Suppress noisy flickrapi internal call logging
    logging.getLogger("flickrapi").setLevel(logging.WARNING)

    # Console handler — suppressed in --cron mode
    if not cron:
        ch = logging.StreamHandler()
        ch.setFormatter(logging.Formatter(fmt, datefmt))
        log.addHandler(ch)

    return log


def _summary_to_html(summary: str) -> str:
    rows = []
    for line in summary.strip().splitlines():
        if ": " in line:
            key, _, value = line.partition(": ")
            rows.append(
                f"<tr><td style='padding:2px 16px 2px 0;color:#666;white-space:nowrap'>{key}</td>"
                f"<td style='padding:2px 0'>{value}</td></tr>"
            )
        elif line.strip():
            rows.append(
                f"<tr><td colspan='2' style='padding:6px 0;font-family:monospace;font-size:12px'>{line}</td></tr>"
            )
    return (
        "<html><body style='font-family:sans-serif;font-size:14px'>"
        "<table style='border:none;border-collapse:collapse'>"
        + "".join(rows)
        + "</table></body></html>"
    )


def send_email(success: bool, summary: str, settings) -> None:
    to_addr = settings.get("notify_email_to", "")
    if not to_addr:
        return
    from_addr = settings.get("notify_email_from", "")
    smtp_host = settings.get("notify_smtp_host", "localhost")
    smtp_port = int(settings.get("notify_smtp_port", 25))

    subject = f"[flickr-index] {'OK' if success else 'FAILED'} — {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z')}"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(summary)
    msg.add_alternative(_summary_to_html(summary), subtype="html")

    try:
        with smtplib.SMTP(smtp_host, smtp_port) as s:
            s.send_message(msg)
        logging.info("Email notification sent to %s", to_addr)
    except Exception as exc:
        logging.warning("Failed to send email: %s", exc)


def _photo_filename(url: str) -> str:
    return os.path.basename(urlparse(url).path)


def _hash_dir(photo_id: str) -> str:
    return hashlib.md5(photo_id.encode()).hexdigest()[:2]


def _ai_hash(photos: list[dict]) -> str:
    """Changes when any AI description or tag on the site changes. Empty if there are none."""
    texts = sorted([p["id"], p["ai_description"], *p["ai_tags"]] for p in photos if p["ai_description"] or p["ai_tags"])
    return hashlib.sha256(json.dumps(texts).encode()).hexdigest() if texts else ""


def _utc_date(timestamp) -> str:
    """YYYY-MM-DD from Flickr's seconds since 1970. Empty if unknown."""
    return datetime.fromtimestamp(int(timestamp), timezone.utc).strftime("%Y-%m-%d") if timestamp else ""


def assign_slugs(albums: list[dict]) -> None:
    """Give every album its own address. If several share a name, the oldest keeps the plain one."""
    taken = set()
    for album in sorted(albums, key=lambda a: int(a["id"])):
        slug = slugify(album["title"])
        if not slug or slug in taken:
            slug = f"{slug}-{album['id']}".lstrip("-")
        taken.add(slug)
        album["slug"] = slug


def build_album_meta(raw: dict, photos_by_id: dict) -> dict:
    primary_id = raw["primary"]
    primary_photo = photos_by_id.get(primary_id)
    if primary_photo:
        thumb_url = primary_photo["thumb_url"]
        thumb_local = primary_photo["thumb_local"]
    else:
        thumb_url = ""
        thumb_local = None
    return {
        "id": raw["id"],
        "owner": raw.get("owner", ""),
        "title": raw["title"]["_content"],
        "description": raw["description"]["_content"],
        "lastmod": _utc_date(raw.get("date_update")),
        "photos_count": int(raw["photos"]),
        "thumb_url": thumb_url,
        "thumb_local": thumb_local,
    }


def build_photo_meta(raw: dict, flickr, st: dict, force: bool) -> dict:
    tags_raw = raw.get("tags", "")
    tags = [t.strip() for t in tags_raw.split() if t.strip()] if isinstance(tags_raw, str) else []

    pid = raw["id"]
    thumb_url = raw.get("url_q", "")
    large_url = (
        raw.get("url_b")
        or f"https://live.staticflickr.com/{raw['server']}/{raw['id']}_{raw['secret']}_b.jpg"
    )
    hash_dir = _hash_dir(pid)
    thumb_local = f"/photo-files/{hash_dir}/{_photo_filename(thumb_url)}" if thumb_url else ""
    large_local = f"/photo-files/{hash_dir}/{_photo_filename(large_url)}"

    # Detect if photo was updated on Flickr since last sync
    cached = st["photos"].get(pid, {})
    lastupdate = raw.get("lastupdate", "")
    updated = lastupdate and lastupdate != cached.get("lastupdate")

    if force or updated or "exif" not in cached:
        exif = flickr_client.get_exif(flickr, pid)
        cached["exif"] = exif
        state.mark_photo(st, pid, cached)
    else:
        exif = cached["exif"]

    if force or updated or "location" not in cached:
        location = flickr_client.get_location(flickr, pid)
        cached["location"] = location
        state.mark_photo(st, pid, cached)
    else:
        location = cached["location"]

    if lastupdate:
        cached["lastupdate"] = lastupdate
        state.mark_photo(st, pid, cached)

    license_id = str(raw.get("license", "0"))
    license_name, license_url = flickr_client.LICENSES.get(license_id, ("Unknown", None))

    tz_offset = exif.pop("_tz_offset", "")
    date_taken = raw.get("datetaken", "")
    date_taken_iso = date_taken.replace(" ", "T") + tz_offset if date_taken else ""

    return {
        "id": pid,
        "title": raw.get("title", pid),
        "description": raw.get("description", {}).get("_content", "") if isinstance(raw.get("description"), dict) else raw.get("description", ""),
        "date_taken": date_taken,
        "date_taken_iso": date_taken_iso,
        "tags": tags,
        "owner": raw.get("owner", ""),
        "thumb_url": thumb_url,
        "large_url": large_url,
        "thumb_local": thumb_local,
        "large_local": large_local,
        "exif": exif,
        "location": location,
        "license_name": license_name,
        "license_url": license_url,
        "updated": updated,
        "lastmod": _utc_date(lastupdate),
    }


def download_photos(flickr, photos: list[dict], st: dict, force: bool) -> None:
    out = Path(settings.output_dir)
    for i, photo in enumerate(photos, 1):
        pid = photo["id"]
        thumb_dest = out / "photo-files" / _hash_dir(pid) / _photo_filename(photo["thumb_url"]) if photo["thumb_url"] else None
        large_dest = out / "photo-files" / _hash_dir(pid) / _photo_filename(photo["large_url"])

        thumb_needed = thumb_dest and (force or photo.get("updated") or not thumb_dest.exists())
        large_needed = force or photo.get("updated") or not large_dest.exists()

        if not thumb_needed and not large_needed:
            continue

        logging.info("download [%d/%d] %s: %s", i, len(photos), pid, photo["title"])

        if photo["thumb_url"] and thumb_needed:
            flickr_client.download_photo(photo["thumb_url"], thumb_dest)
        if photo["large_url"] and large_needed:
            flickr_client.download_photo(photo["large_url"], large_dest)

        cached = st["photos"].get(pid, {})
        cached["title"] = photo["title"]
        state.mark_photo(st, pid, cached)


NSID_FILE = Path("nsid.json")


def resolve_user_id() -> str | None:
    configured = settings.get("flickr_user_id", "")

    # Already an NSID
    if configured and "@" in configured:
        return configured

    # Username configured — check nsid.json cache first
    username = configured or None
    if NSID_FILE.exists():
        data = json.loads(NSID_FILE.read_text())
        if not username or data.get("username") == username:
            return data.get("nsid")

    # Look up via API
    if username:
        logging.info("Looking up NSID for username '%s'...", username)
        flickr = flickr_client.get_api()
        try:
            resp = flickr_client._api_call(flickr.people.findByUsername, username=username)
        except Exception as exc:
            logging.error("Error looking up NSID: %s", exc)
            return None
        nsid = resp["user"]["nsid"]
        NSID_FILE.write_text(json.dumps({"username": username, "nsid": nsid}, indent=2))
        logging.info("NSID: %s (saved to %s)", nsid, NSID_FILE)
        return nsid

    return None


def get_nsid(username: str) -> None:
    flickr = flickr_client.get_api()
    try:
        resp = flickr_client._api_call(flickr.people.findByUsername, username=username)
    except Exception as exc:
        logging.error("Error: %s", exc)
        sys.exit(1)

    nsid = resp["user"]["nsid"]
    data = {"username": username, "nsid": nsid}
    NSID_FILE.write_text(json.dumps(data, indent=2))
    print(f"Username : {username}")
    print(f"NSID     : {nsid}")
    print(f"Saved to : {NSID_FILE}")
    print(f"\nAdd to settings.yaml:\n  flickr_user_id: \"{nsid}\"")


def test_api_connection():
    print("Checking config...")
    ok = True
    if not settings.get("api_key"):
        print("  FAIL: FLICKR_INDEX_API_KEY not set in .env")
        ok = False
    else:
        print("  OK:   API key present")

    user_id = resolve_user_id()
    if not user_id:
        print("  WARN: flickr_user_id not set — run --get-nsid <username>")
    else:
        print(f"  OK:   flickr_user_id = {user_id}")

    if not ok:
        sys.exit(1)

    print("Contacting Flickr API...")
    try:
        flickr = flickr_client.get_api()
        resp = flickr_client._api_call(flickr.test.echo, foo="bar")
        if resp.get("stat") == "ok":
            print("  OK:   flickr.test.echo succeeded")
        else:
            print(f"  FAIL: unexpected response: {resp}")
            sys.exit(1)
    except Exception as exc:
        print(f"  FAIL: {exc}")
        sys.exit(1)

    user_id = resolve_user_id()
    if user_id:
        print(f"Fetching user info for {user_id}...")
        try:
            resp = flickr_client._api_call(flickr.people.getInfo, user_id=user_id)
            username = resp["person"]["username"]["_content"]
            photos_count = resp["person"]["photos"]["count"]["_content"]
            print(f"  OK:   user '{username}', {photos_count} public photos")
        except Exception as exc:
            print(f"  FAIL: {exc}")
            sys.exit(1)

    print("\nAll checks passed.")


def main():
    parser = argparse.ArgumentParser(description="Generate static Flickr photo pages")
    parser.add_argument("--force", action="store_true", help="Re-download all photos, re-fetch EXIF/location")
    parser.add_argument("--force-render", action="store_true", help="Re-render all HTML pages without re-downloading")
    parser.add_argument("--remove-many", action="store_true", help=f"Allow removing more than {cleanup.MAX_PHOTOS} photos that are no longer public")
    parser.add_argument("--cron", action="store_true", help="Suppress console output (log to file only)")
    parser.add_argument("--debug", action="store_true", help="Set log level to DEBUG")
    parser.add_argument("--authenticate", action="store_true", help="Run Flickr OAuth flow and store token, then exit")
    parser.add_argument("--test-api-connection", action="store_true", help="Verify config and API connectivity, then exit")
    parser.add_argument("--get-nsid", metavar="USERNAME", help="Look up Flickr NSID for a username and save to nsid.json")
    args = parser.parse_args()

    setup_logging(cron=args.cron, debug=args.debug)
    logging.info("START -----------------------------------------------")

    if args.authenticate:
        flickr_client.authenticate()
        return

    if args.test_api_connection:
        test_api_connection()
        return

    if args.get_nsid:
        get_nsid(args.get_nsid)
        return

    user_id = resolve_user_id()
    if not user_id:
        logging.error("flickr_user_id not set — run: python main.py --get-nsid <username>")
        sys.exit(1)

    if not settings.api_key:
        logging.error("FLICKR_INDEX_API_KEY is not set in .env")
        sys.exit(1)

    run_start = datetime.now().astimezone()
    warnings_count = [0]

    # Patch logging to count warnings
    original_warning = logging.warning
    def counting_warning(msg, *args, **kwargs):
        warnings_count[0] += 1
        original_warning(msg, *args, **kwargs)
    logging.warning = counting_warning

    footer = f"\nHost: {socket.gethostname()}\nScript: {Path(__file__).resolve()}"
    summary_lines = [f"Run: {run_start.strftime('%Y-%m-%dT%H:%M:%S %Z')}"]

    try:
        st = state.load()
        flickr = flickr_client.get_api()

        if not flickr.token_valid(perms="read"):
            logging.error("Not authenticated — run: python main.py --authenticate")
            sys.exit(1)

        per_page = settings.photos_per_page

        logging.info("Fetching public photostream...")
        raw_photos = flickr_client.get_public_photos(flickr, user_id)
        logging.info("%d public photos found", len(raw_photos))

        known_ids = set(st["photos"].keys())
        photos = []
        for i, raw in enumerate(raw_photos, 1):
            logging.info("[%d/%d] %s", i, len(raw_photos), raw.get("title", raw["id"]))
            photo = build_photo_meta(raw, flickr, st, args.force)
            photos.append(photo)
            if i % 10 == 0:
                state.save(st)

        gone_ids = known_ids - {p["id"] for p in photos}  # deleted or made private on Flickr
        any_changes = args.force or args.force_render or bool(gone_ids) or any(
            p["updated"] or p["id"] not in known_ids for p in photos
        )

        # AI texts and tags are only read here; describe_all.py and ai_tags.py make them, and only by hand
        ai_results = ai_descriptions.for_site(settings.get("ai_description_model", ""))
        tag_results = ai_descriptions.for_site(settings.get("ai_tags_model", ""), ai_descriptions.TAGS)
        for photo in photos:
            result = ai_results.get(photo["id"])
            photo["ai_description"] = result["text"] if result else ""
            if result:
                photo["lastmod"] = max(photo["lastmod"], result["created"][:10])
            tagged = tag_results.get(photo["id"])
            own = {ai_descriptions.tag_key(tag) for tag in photo["tags"]}
            photo["ai_tags"] = [t for t in tagged["tags"] if ai_descriptions.tag_key(t) not in own] if tagged else []
            if photo["ai_tags"]:
                photo["lastmod"] = max(photo["lastmod"], tagged["created"][:10])
        ai_hash = _ai_hash(photos)
        if ai_hash != st.get("ai_descriptions_hash", ""):
            logging.info("AI descriptions or tags have changed")
            any_changes = True

        logging.info("Downloading images...")
        download_photos(flickr, photos, st, args.force)

        state.save(st)

        photos_by_id = {p["id"]: p for p in photos}

        logging.info("Fetching albums...")
        raw_albums = flickr_client.get_albums(flickr, user_id)

        known_album_ids = set(st["albums"].keys())
        for raw_album in raw_albums:
            aid = raw_album["id"]
            date_update = raw_album.get("date_update", "")
            if aid not in known_album_ids or date_update != st["albums"].get(aid, {}).get("date_update"):
                any_changes = True
        if set(raw_album["id"] for raw_album in raw_albums) != known_album_ids:
            any_changes = True
        # Replaced as a whole, so albums deleted on Flickr are forgotten
        st["albums"] = {a["id"]: {"date_update": a.get("date_update", "")} for a in raw_albums}

        photo_to_album = {}
        albums_meta = []
        photos_by_album = {}
        album_pages_by_slug = {}
        for raw_album in raw_albums:
            album = build_album_meta(raw_album, photos_by_id)
            raw_album_photos = flickr_client.get_album_photos(flickr, raw_album["id"], user_id)
            album_photos = [photos_by_id[p["id"]] for p in raw_album_photos if p["id"] in photos_by_id]
            album["photos_count"] = len(album_photos)
            if not album["thumb_url"] and album_photos:
                album["thumb_url"] = album_photos[0]["thumb_url"]
                album["thumb_local"] = album_photos[0]["thumb_local"]
            if not album_photos:
                logging.debug("Skipping album '%s' — no public photos", album["title"])
                continue
            albums_meta.append(album)
            photos_by_album[album["id"]] = album_photos
            for p in album_photos:
                photo_to_album.setdefault(p["id"], album)

        assign_slugs(albums_meta)
        for album in albums_meta:
            album_photos = photos_by_album[album["id"]]
            album_pages = max(1, math.ceil(len(album_photos) / per_page))
            album_pages_by_slug[album["slug"]] = album_pages
            if any_changes:
                for page in range(1, album_pages + 1):
                    s = (page - 1) * per_page
                    logging.debug("  %s page %d/%d", album["title"], page, album_pages)
                    generator.render_album(album, album_photos[s:s + per_page], page, album_pages)

        if not any_changes:
            logging.info("No changes detected — skipping rendering")
        else:
            generator.render_albums(albums_meta)
            generator.render_home(photos[0], albums_meta, len(photos))

            logging.info("Rendering photostream pages...")
            total_pages = max(1, math.ceil(len(photos) / per_page))
            for page in range(1, total_pages + 1):
                slice_start = (page - 1) * per_page
                page_photos = photos[slice_start: slice_start + per_page]
                logging.debug("  page %d/%d", page, total_pages)
                generator.render_photostream_page(page_photos, page, total_pages, len(photos))

            logging.info("Rendering photo detail pages...")
            for i, photo in enumerate(photos, 1):
                logging.debug("[%d/%d] %s", i, len(photos), photo["title"])
                generator.render_photo(photo, album=photo_to_album.get(photo["id"]))

            generator.render_sitemap(photos, albums_meta)
            generator.render_robots_txt()

        # Only after rendering, so a failed run tries again
        st["ai_descriptions_hash"] = ai_hash
        for pid in gone_ids:
            del st["photos"][pid]
        state.save(st)

        removal_problem = ""
        removed = 0
        try:
            removed = cleanup.run(
                Path(settings.output_dir), photos, album_pages_by_slug, math.ceil(len(photos) / per_page), args.remove_many,
            )
        except cleanup.TooMany as exc:
            removal_problem = str(exc)
            logging.warning("%s", exc)

        duration = datetime.now().astimezone() - run_start
        total_secs = int(duration.total_seconds())
        duration_str = f"{total_secs // 60}m {total_secs % 60}s"

        total_pages = max(1, math.ceil(len(photos) / per_page))
        logging.info(
            "Done. %d photos, %d albums, %d pages. Output in '%s/'. Duration: %s",
            len(photos), len(albums_meta), total_pages, settings.output_dir, duration_str,
        )

        summary_lines += [
            "Status: OK",
            f"Rendered: {'YES' if any_changes else 'NO'}",
            f"Photos: {len(photos)}",
            f"Albums: {len(albums_meta)}",
            f"Pages: {total_pages}",
            f"Duration: {duration_str}",
            f"Removed files and folders: {removed}",
            f"Warnings: {warnings_count[0]}",
        ]
        if removal_problem:
            summary_lines.append(f"NOT REMOVED: {removal_problem}")
        send_email(success=True, summary="\n".join(summary_lines) + footer, settings=settings)

    except Exception:
        duration = datetime.now().astimezone() - run_start
        total_secs = int(duration.total_seconds())
        duration_str = f"{total_secs // 60}m {total_secs % 60}s"
        tb = traceback.format_exc()
        logging.exception("Sync failed with unhandled exception")
        summary_lines += [
            "Status: FAILED",
            f"Duration: {duration_str}",
            f"Warnings: {warnings_count[0]}",
            "",
            tb,
        ]
        send_email(success=False, summary="\n".join(summary_lines) + footer, settings=settings)
        sys.exit(2)
    finally:
        logging.warning = original_warning


if __name__ == "__main__":
    main()
