# flickr-index — notes for Claude

## Config framework
- **Dynaconf** with `settings.yaml` (non-secrets) + `.env` (secrets)
- Env var prefix: `FLICKR_INDEX_`
- See `config.py`

## Key files
- `main.py` — CLI entry point (`--force`, `--cron`, `--debug` flags)
- `flickr_client.py` — Flickr API wrapper (albums, photos, download)
- `generator.py` — Jinja2 HTML rendering (atomic writes via os.replace)
- `cleanup.py` — removes pages and images that are no longer part of the site
- `state.py` — incremental sync state (`.state.json`, gitignored)
- `templates/` — base.html, albums.html, album.html, photo.html, home.html
- `describe_all.py` — makes the AI descriptions shown on the photo pages (one model, all photos)
- `describer.py` — shared by the describe programs: prompts, parallel calls, saving; costs money, so never import it in `main.py`
- `describe_sample.py` — describes the same random photos with every AI model, for comparison
- `ai_review.py` — builds pages in `output/ai-review/` for comparing AI descriptions of all photos; not linked from the regular site
- `ai_client.py` — Anthropic and Hetzner vision calls
- `ai_descriptions.py` — reads and writes `ai_descriptions.json` (photo ID → model ID → result); no AI calls

## Photo sizes
- Thumbnail: size code `q` (150x150 square)
- Large: size code `b` (1024px longest edge)

## Output structure
```
output/
  index.html                      # homepage (3-card grid)
  photostream/index.html          # photo grid page 1
  photostream/page2.html
  albums/index.html               # album listing
  albums/<slug>/index.html        # album photo grid
  photos/<id>/index.html          # photo detail
```

## flickr_user_id setting
- Accepts either username or NSID — if username given, NSID is looked up via API and cached to nsid.json
- `photosets.getList` requires NSID (not username) — resolve_user_id() handles this automatically

## Flickr API quirks
- `datetaken` is local time with no timezone — use OffsetTimeOriginal from EXIF instead
- `primary_photo_extras` is NOT a valid parameter for `photosets.getList` (causes "User not found")
- Error 1 (User not found), 2, 100, 105, 111 are permanent — not retried
- `photos.search` extra for last update is `last_update` (underscore); returned field is `lastupdate` (no underscore)
- `lastupdate` changes on both image replacement and metadata edits (title, description, tags)
- `photosets.getList` returns `date_update` per album — used for album change detection

## Sync behaviour
- Logging: rotating `logs/sync.log` (1 MB × 8); `--cron` suppresses console; `--debug` enables DEBUG level
- Change detection: compares `lastupdate` (photos) and `date_update` (albums) against `.state.json` cache
- Incremental rendering: skips all HTML generation if no photos, albums or AI descriptions changed
- Every run removes pages and images of photos that are no longer public, old versions of replaced images, and pages of old albums. If more than 50 photos are missing it removes nothing and warns; `--remove-many` allows it
- Exit code 2 on unhandled exception; email summary sent if `notify_email_to` configured
- Email is HTML with key/value table; includes Rendered YES/NO, hostname, script path, timezone-aware timestamps

## SEO
- `lastmod` is when the content last changed: photos use the later of Flickr's `lastupdate` and the AI description's date, albums use `date_update`
- Photos whose Flickr title is only a camera file name, date or empty use the start of the AI description as page title (`page_title` in `generator.py`); the visible heading keeps the Flickr title
- Photo pages' meta description is the Flickr description; if that is under 80 characters the AI description is added (`photo_summary` in `generator.py`)
- Front page, photostream, album list and album pages have a description and canonical address, made in `generator.py`; an album's Flickr description is added unless it contains links
- Albums whose names give the same slug: the one with the lowest ID keeps it, the others get `-<album ID>` added (`assign_slugs` in `main.py`)

## Python environment
- Managed with **uv** (`pyproject.toml` + `uv.lock`); venv lives in `.venv/`
- Run with `uv run main.py [--force|--cron|--debug]`; add deps with `uv add <pkg>`
- Cron: `cd /path/to/flickr-index && uv run main.py --cron` (see `crontab.example`)

## AI descriptions
- Models and prices: `ai_models` in `settings.yaml`; Claude Fable is deliberately left out
- Keys: `FLICKR_INDEX_ANTHROPIC_API_KEY`, `FLICKR_INDEX_HETZNER_API_KEY` in `.env`
- Prompts: `prompts/caption_system.txt`, `prompts/caption_user.txt` (lines with only empty fields are dropped)
- Generation costs money, so it is only started by hand: never from `main.py` or cron. `describe_all.py` shows the cost, asks first and refuses to run without a terminal
- `ai_description_model` in `settings.yaml`: the model `describe_all.py` uses and the photo pages show. Empty = no AI descriptions
- Site data: `ai_descriptions.json` and `ai_prompts.json` (prompt texts by hash) in the project folder
- Comparison data: `sample.json`, `ai_descriptions.json` and `ai_prompts.json` in `ai-review/`; pages in `output/ai-review/`
- All of these are gitignored and must not be pushed to GitHub
- `describe_all.py` takes photos and albums from Flickr, images and locations from the last `main.py` run. Changed photos and old-prompt texts are only redone with `--update`
- Hetzner sends 429 for both the rate limit and the monthly cap, so a 429 left after retries stops the run
- `describe_all.py` compares Hetzner's model list with `ai_models_seen.json` (gitignored) on every run and reports new, newer, updated and removed models; it never switches by itself
- `describe_all.py` logs everything it shows to `logs/describe_all.log` (1 MB × 8), including why a photo failed
- Prices in `ai_models` exclude tax and must be updated by hand; Hetzner's API doesn't give them
- `describe_sample.py` rebuilds `output/ai-review/` after each run; its templates are `templates/review_*.html`
