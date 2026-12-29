"""
Removes pages and images from the output directory that are no longer part of the site,
e.g. for photos that were deleted or made private on Flickr.

Only touches files the generator itself makes; anything else is left alone.
"""

import logging
import re
import shutil
from pathlib import Path

# More missing photos than this looks like an error at Flickr rather than something done on purpose
MAX_PHOTOS = 50

_IMAGE = re.compile(r"(\d+)_[0-9a-f]+_[a-z]\.(jpg|png|gif)")
_PAGE = re.compile(r"page(\d+)\.html")


class TooMany(Exception):
    """So many photos are missing that nothing was removed."""


def _extra_pages(folder: Path, total_pages: int) -> list[Path]:
    """page<N>.html files after the last page."""
    return [p for p in folder.glob("page*.html") if (m := _PAGE.fullmatch(p.name)) and int(m[1]) > total_pages]


def find(out: Path, photos: list[dict], album_pages: dict[str, int], photostream_pages: int) -> tuple[list[Path], set[str]]:
    """The files and folders to remove, and the IDs of the photos that are gone."""
    current = {p["id"] for p in photos}
    images = {Path(url).name for p in photos for url in (p["thumb_local"], p["large_local"]) if url}
    old: list[Path] = []
    gone: set[str] = set()

    for path in (out / "photos").glob("*"):
        if path.name.isdigit() and path.name not in current:
            old.append(path)
            gone.add(path.name)

    # Also removes the previous version of an image that was replaced on Flickr
    for path in (out / "photo-files").glob("*/*"):
        match = _IMAGE.fullmatch(path.name)
        if match and path.name not in images:
            old.append(path)
            if match[1] not in current:
                gone.add(match[1])

    for path in (out / "ai-review" / "photos").glob("*.html"):
        if path.stem.isdigit() and path.stem not in current:
            old.append(path)
            gone.add(path.stem)

    for path in (out / "albums").glob("*"):
        if path.is_dir():
            old += _extra_pages(path, album_pages[path.name]) if path.name in album_pages else [path]
    old += _extra_pages(out / "photostream", photostream_pages)
    return old, gone


def run(out: Path, photos: list[dict], album_pages: dict[str, int], photostream_pages: int, any_number: bool) -> int:
    """Remove what is no longer part of the site. Returns the number of files and folders removed."""
    old, gone = find(out, photos, album_pages, photostream_pages)
    if len(gone) > MAX_PHOTOS and not any_number:
        raise TooMany(f"{len(gone)} photos are no longer public on Flickr, which may be an error, so their pages and "
                      "images are still online. If it is right, run: uv run main.py --remove-many")
    for path in sorted(old):
        logging.info("Removing %s", path)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    return len(old)
