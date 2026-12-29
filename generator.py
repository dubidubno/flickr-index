"""
HTML generator — renders Jinja2 templates into the output directory.
"""

import html
import os
import re
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from config import settings


def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader("templates"),
        autoescape=select_autoescape(["html"]),
    )


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)  # atomic on POSIX


def _base_path() -> str:
    return settings.get("base_path", "").rstrip("/")


def _author() -> str:
    return settings.get("author", settings.site_title)


def _site_url() -> str:
    return settings.get("site_url", "").rstrip("/")


def _generated_at() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _count(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}"


def album_summary(album: dict, page: int = 1, total_pages: int = 1) -> str:
    """The album's description for search engines."""
    summary = f"{album['title']}: {_count(album['photos_count'], 'photo')} by {_author()}"
    if page > 1:
        summary += f", page {page} of {total_pages}"
    own = " ".join(album["description"].split())
    # Descriptions with links make little sense as plain text
    if own and own != album["title"] and "<" not in own and "http" not in own:
        summary += f". {own}"
    return textwrap.shorten(summary, 160, placeholder="…")


def render_albums(albums: list[dict]) -> None:
    out = Path(settings.output_dir)
    env = _env()
    page_html = env.get_template("albums.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        canonical=f"{_site_url()}{_base_path()}/albums/",
        description=f"All {_count(len(albums), 'photo album')} by {_author()}",
        albums=albums,
    )
    _write(out / "albums" / "index.html", page_html)


def render_album(album: dict, photos: list[dict], page: int, total_pages: int) -> None:
    out = Path(settings.output_dir)
    env = _env()
    slug = album["slug"]
    file_name = "" if page == 1 else f"page{page}.html"
    page_html = env.get_template("album.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        canonical=f"{_site_url()}{_base_path()}/albums/{slug}/{file_name}",
        description=album_summary(album, page, total_pages),
        album=album,
        photos=photos,
        page=page,
        total_pages=total_pages,
    )
    _write(out / "albums" / slug / (file_name or "index.html"), page_html)


def render_photostream_page(photos: list[dict], page: int, total_pages: int, photo_count: int) -> None:
    out = Path(settings.output_dir)
    env = _env()
    file_name = "" if page == 1 else f"page{page}.html"
    description = f"All {_count(photo_count, 'photo')} by {_author()}, newest first"
    if page > 1:
        description += f", page {page} of {total_pages}"
    page_html = env.get_template("photostream.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        canonical=f"{_site_url()}{_base_path()}/photostream/{file_name}",
        description=description,
        photos=photos,
        page=page,
        total_pages=total_pages,
    )
    _write(out / "photostream" / (file_name or "index.html"), page_html)


def render_home(most_recent_photo: dict, albums: list[dict], photo_count: int) -> None:
    out = Path(settings.output_dir)
    env = _env()
    page_html = env.get_template("home.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        canonical=f"{_site_url()}{_base_path()}/",
        description=f"{_count(photo_count, 'photo')} in {_count(len(albums), 'album')} by {_author()}",
        most_recent_photo=most_recent_photo,
        albums=albums,
    )
    _write(out / "index.html", page_html)


# Flickr titles that don't name the photo: camera file names (IMG_2793, _MG_4094, 1O3A1571-Pano),
# a date and time (20140724_125656), or only signs (_-5)
_NOT_A_NAME = re.compile(
    r"_?(IMG|MG|DSC|DSCF|DSCN|MVI|PXL|I1A|1[O0]\dA|P(?=\d{4}))[-_]?\d+.*|\d{8}[-_]\d{6}.*|[\W_]*\d{0,3}",
    re.IGNORECASE,
)
_TITLE_LENGTH = 60  # search engines cut off longer titles
# Words a shortened title shouldn't end with
_LOOSE_ENDS = set("a an the and or of in on at to by with from for near over under behind beside between into its his her "
                  "their is are as that which while through above below before against along across around".split())


def page_title(photo: dict) -> str:
    """The title for search engines and link previews: the Flickr title, or the AI description if that isn't a name."""
    title = photo["title"].strip()
    text = photo["ai_description"].rstrip(".")
    if not _NOT_A_NAME.fullmatch(title):
        return title
    if not text:
        return title or "Untitled photo"
    if len(text) <= _TITLE_LENGTH:
        return text
    words = text[:_TITLE_LENGTH].rsplit(" ", 1)[0].split()
    while len(words) > 1 and words[-1].lower().strip(",;:") in _LOOSE_ENDS:
        words.pop()
    return " ".join(words).rstrip(",;:") + "…"


_SHORT_DESCRIPTION = 80  # search engines show about 160 characters, so there is room for the AI text as well


def photo_summary(photo: dict) -> str:
    """The description for search engines and link previews: the Flickr one, followed by the AI one if there is room."""
    own = " ".join(html.unescape(re.sub(r"<[^>]+>", "", photo["description"])).split())
    ai = photo["ai_description"]
    if not own or not ai:
        return own or ai
    if len(own) >= _SHORT_DESCRIPTION:
        return own
    return f"{own}{'' if own[-1] in '.!?…:' else '.'} {ai}"


def render_photo(photo: dict, album: dict | None) -> None:
    out = Path(settings.output_dir)
    env = _env()
    page_url = f"{_site_url()}{_base_path()}/photos/{photo['id']}/"
    page_html = env.get_template("photo.html").render(
        page_title=page_title(photo),
        summary=photo_summary(photo),
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        site_url=_site_url(),
        page_url=page_url,
        photo=photo,
        album=album,
    )
    _write(out / "photos" / photo["id"] / "index.html", page_html)


def render_sitemap(photos: list[dict], albums: list[dict]) -> None:
    base = f"{_site_url()}{_base_path()}"
    albums_changed = max((a["lastmod"] for a in albums), default="")
    site_changed = max([albums_changed] + [p["lastmod"] for p in photos])

    def url(loc: str, lastmod: str) -> str:
        """lastmod is when the page's content last changed, so search engines know what to visit again."""
        return f"  <url><loc>{loc}</loc>" + (f"<lastmod>{lastmod}</lastmod>" if lastmod else "") + "</url>\n"

    lines = ['<?xml version="1.0" encoding="UTF-8"?>\n']
    lines.append('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n')
    lines.append(url(f"{base}/", site_changed))
    lines.append(url(f"{base}/albums/", albums_changed))
    for album in albums:
        lines.append(url(f"{base}/albums/{album['slug']}/", album["lastmod"]))
    for photo in photos:
        lines.append(url(f"{base}/photos/{photo['id']}/", photo["lastmod"]))
    lines.append("</urlset>\n")

    _write(Path(settings.output_dir) / "sitemap.xml", "".join(lines))


def render_robots_txt() -> None:
    content = "User-agent: *\nAllow: /\n"
    _write(Path(settings.output_dir) / "robots.txt", content)
