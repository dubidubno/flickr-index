"""
HTML generator — renders Jinja2 templates into the output directory.
"""

import os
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


def render_albums(albums: list[dict]) -> None:
    out = Path(settings.output_dir)
    env = _env()
    html = env.get_template("albums.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        albums=albums,
    )
    _write(out / "albums" / "index.html", html)


def render_album(album: dict, photos: list[dict], page: int, total_pages: int) -> None:
    out = Path(settings.output_dir)
    env = _env()
    html = env.get_template("album.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        album=album,
        photos=photos,
        page=page,
        total_pages=total_pages,
    )
    slug = album["slug"]
    if page == 1:
        _write(out / "albums" / slug / "index.html", html)
    else:
        _write(out / "albums" / slug / f"page{page}.html", html)


def render_photostream_page(photos: list[dict], page: int, total_pages: int) -> None:
    out = Path(settings.output_dir)
    env = _env()
    html = env.get_template("photostream.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        photos=photos,
        page=page,
        total_pages=total_pages,
    )
    if page == 1:
        _write(out / "photostream" / "index.html", html)
    else:
        _write(out / "photostream" / f"page{page}.html", html)


def render_home(most_recent_photo: dict, albums: list[dict]) -> None:
    out = Path(settings.output_dir)
    env = _env()
    html = env.get_template("home.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        most_recent_photo=most_recent_photo,
        albums=albums,
    )
    _write(out / "index.html", html)


def render_photo(photo: dict, album: dict | None) -> None:
    out = Path(settings.output_dir)
    env = _env()
    page_url = f"{_site_url()}{_base_path()}/photos/{photo['id']}/"
    html = env.get_template("photo.html").render(
        site_title=settings.site_title,
        author=_author(),
        base_path=_base_path(),
        generated_at=_generated_at(),
        site_url=_site_url(),
        page_url=page_url,
        photo=photo,
        album=album,
    )
    _write(out / "photos" / photo["id"] / "index.html", html)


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
