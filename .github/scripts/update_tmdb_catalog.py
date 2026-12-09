#!/usr/bin/env python3
"""Update the permanent TMDB movies + TV catalog — GitHub Actions version.

Runs inside the cinereels-videos repo on a daily schedule
(.github/workflows/tmdb-catalog-refresh.yml). It fetches TMDB
trending (movies + TV, 3 pages each) and merges the results into
tmdb-catalog.json at the repo root, then the workflow commits the
file with GITHUB_TOKEN. No approval tap, no Muse run needed.

The TMDB API key comes from the repository secret TMDB_API_KEY
(Settings -> Secrets and variables -> Actions). The key is NEVER
in this file, in the workflow file, or in any log line — the script
reads os.environ["TMDB_API_KEY"] and only ever logs endpoint paths,
never query strings.

Contract (fixed — same outer shape as movies-catalog.json):
  {"updated_at": "<ISO-8601>", "movies": [
      {"subjectId": "tmdb:<tmdbId>", "title", "releaseDate",
       "duration": 0, "genre": "Action,Drama",
       "cover": {"url": "https://image.tmdb.org/t/p/w500/..."},
       "imdbRatingValue": "7.8", "subjectType": 1|2,
       "tmdbId": 438631, "source": "tmdb", "firstSeenMs"}, ...]}
  - sorted by firstSeenMs DESC (newest first)
  - deduped by subjectId (an id already in the file KEEPS its
    original firstSeenMs — it does NOT jump back to page 1)
  - NO cap, ever. Same as the Prince catalog: if the file ever
    grows too big for the phone, the next step is a local
    database, NOT silent dropping.
  - entries without a poster are skipped (the grid shows posters;
    a poster-less entry would be a blank card).

Usage:
  python3 .github/scripts/update_tmdb_catalog.py [--catalog PATH] [--pages N]
  --catalog PATH   catalog file (default: tmdb-catalog.json in the
                   repo root, i.e. two levels up from this file's
                   parent — pass it explicitly in the workflow)
  --pages N        trending pages to merge, 1..N (default 3,
                   movies AND TV)

Writes the file ONLY when the merged content changed. Exit 0
when nothing changed or the merge succeeded; exit 1 only when
no trending page could be fetched AND no catalog exists yet
(nothing to build from), when the API key is missing, or when
the output cannot be written. Individual page failures are
logged and skipped — a flaky TMDB is not a reason to wipe the
catalog.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://api.themoviedb.org/3"
POSTER_BASE = "https://image.tmdb.org/t/p/w500"
DEFAULT_PAGES = 3


def log(msg):
    print("[tmdb-catalog] " + msg, flush=True)


def api_get(path, params):
    """GET one TMDB endpoint. Never logs the key or the full URL."""
    key = os.environ.get("TMDB_API_KEY", "").strip()
    if not key:
        raise RuntimeError("TMDB_API_KEY is not set (add it as a "
                           "repository secret: TMDB_API_KEY)")
    query = dict(params or {})
    query["api_key"] = key
    url = BASE + path + "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError("%s -> HTTP %d" % (path, e.code))
    except urllib.error.URLError as e:
        raise RuntimeError("%s -> %s" % (path, e.reason))


def genre_map(kind):
    """TMDB genre id -> name for movies or tv."""
    data = api_get("/genre/" + kind + "/list", {"language": "en-US"})
    return {int(g["id"]): g["name"] for g in data.get("genres") or []}


def to_entry(raw, subject_type, genres):
    """One TMDB trending result -> catalog entry (no firstSeenMs yet)."""
    if not raw:
        return None
    try:
        tid = int(raw.get("id") or 0)
    except (TypeError, ValueError):
        return None
    if tid <= 0:
        return None
    title = str(raw.get("title") or raw.get("name") or "").strip()
    if not title:
        return None
    poster = str(raw.get("poster_path") or "")
    if not poster:
        return None  # no poster -> blank card in the grid; skip
    names = []
    for gid in raw.get("genre_ids") or []:
        try:
            name = genres.get(int(gid))
        except (TypeError, ValueError):
            name = None
        if name and name not in names:
            names.append(name)
    try:
        vote = float(raw.get("vote_average") or 0)
    except (TypeError, ValueError):
        vote = 0
    rating = ("%.1f" % vote) if vote > 0 else ""
    return {
        "subjectId": "tmdb:%d" % tid,
        "title": title,
        "releaseDate": str(raw.get("release_date")
                           or raw.get("first_air_date") or ""),
        "duration": 0,
        "genre": ",".join(names),
        "cover": {"url": POSTER_BASE + poster},
        "imdbRatingValue": rating,
        "subjectType": subject_type,
        "tmdbId": tid,
        "source": "tmdb",
    }


def main(argv):
    catalog_path = None
    pages = DEFAULT_PAGES
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--catalog" and i + 1 < len(argv):
            catalog_path = Path(argv[i + 1])
            i += 2
        elif a == "--pages" and i + 1 < len(argv):
            pages = int(argv[i + 1])
            i += 2
        else:
            print("unknown arg: " + a, file=sys.stderr)
            return 2

    if catalog_path is None:
        root = Path(__file__).resolve().parent.parent.parent
        catalog_path = root / "tmdb-catalog.json"

    # --- existing catalog (the permanent record) ---
    existing = {}
    if catalog_path.exists():
        try:
            data = json.loads(catalog_path.read_text(encoding="utf-8"))
            for m in data.get("movies") or []:
                sid = str(m.get("subjectId") or "")
                if sid and sid not in existing:
                    existing[sid] = m
            log("loaded %d entries from %s" % (len(existing), catalog_path))
        except Exception as e:
            log("WARNING: could not read existing catalog (%s) — "
                "starting empty" % e)
    now_ms = int(time.time() * 1000)
    added = 0

    def merge(entry, first_seen_ms):
        nonlocal added
        sid = entry["subjectId"]
        if sid in existing:
            return  # keeps its original firstSeenMs
        entry["firstSeenMs"] = first_seen_ms
        existing[sid] = entry
        added += 1

    # --- genre maps (one call each) ---
    try:
        movie_genres = genre_map("movie")
        tv_genres = genre_map("tv")
        log("genres: %d movie, %d tv" % (len(movie_genres), len(tv_genres)))
    except Exception as e:
        log("ERROR: genre lists failed (%s)" % e)
        if not existing:
            return 1
        movie_genres, tv_genres = {}, {}

    # --- trending movies pages 1..pages, then trending TV ---
    fetched = 0
    failed_pages = 0
    skipped_no_poster = 0
    for kind, path, stype, genres in (
            ("movie", "/trending/movie/day", 1, movie_genres),
            ("tv", "/trending/tv/day", 2, tv_genres)):
        for page in range(1, pages + 1):
            try:
                data = api_get(path, {"language": "en-US", "page": page})
            except Exception as e:
                log("WARNING: %s trending page %d failed (%s) — skipped"
                    % (kind, page, e))
                failed_pages += 1
                continue
            results = data.get("results") or []
            for raw in results:
                if not raw.get("poster_path"):
                    skipped_no_poster += 1
                    continue
                entry = to_entry(raw, stype, genres)
                if entry is None:
                    continue
                merge(entry, now_ms)
                fetched += 1
            time.sleep(0.2)  # be polite to TMDB
    log("trending: %d items from %d pages (%d failed, %d skipped "
        "no-poster)" % (fetched, 2 * pages - failed_pages,
                        failed_pages, skipped_no_poster))

    if fetched == 0 and failed_pages == 2 * pages and not existing:
        log("ERROR: no trending page fetched and no catalog exists")
        return 1

    movies = list(existing.values())
    # Stable sorts, last one wins: newest firstSeenMs first;
    # ties break by newest release date, then subjectId.
    movies.sort(key=lambda e: e["subjectId"])
    movies.sort(key=lambda e: e.get("releaseDate") or "", reverse=True)
    movies.sort(key=lambda e: e["firstSeenMs"], reverse=True)

    out = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "movies": movies,
    }
    new_text = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
    old_text = ""
    if catalog_path.exists():
        old_text = catalog_path.read_text(encoding="utf-8")
    if new_text == old_text:
        log("no change — %d entries, file untouched" % len(movies))
        return 0
    catalog_path.write_text(new_text, encoding="utf-8")
    types = {}
    for m in movies:
        types[m.get("subjectType")] = types.get(m.get("subjectType"), 0) + 1
    log("wrote %s: %d entries (%d new this run), by type %s"
        % (catalog_path, len(movies), added, types))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
