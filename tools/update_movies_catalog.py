#!/usr/bin/env python3
"""Update the permanent Prince movies + foreign-series catalog.

v1.66 — Adam's rule: every movie/series that ever appears in the
app stays FOREVER; it only shifts to older pages (newest first).
The Prince trending list ROTATES, so the app used to lose movies
the moment they left trending ("The Invite" vanished this way).
This file (movies-catalog.json at the repo root) is the permanent
record: the GitHub Action runs this script every 6h, it merges
Prince trending pages 0-9 into the file, and the app merges the
file into its local catalog on every refresh.

Contract (fixed):
  {"updated_at": "<ISO-8601>", "movies": [
      {"subjectId", "title", "releaseDate", "duration", "genre",
       "cover": {"url": "..."}, "imdbRatingValue", "subjectType",
       "firstSeenMs"}, ...]}
  - sorted by firstSeenMs DESC (newest first)
  - deduped by subjectId (an id already in the file KEEPS its
    original firstSeenMs — it does NOT jump back to page 1)
  - NO cap, ever. If the file ever grows too big for the phone,
    the next step is a local database, NOT silent dropping.

Usage:
  python3 tools/update_movies_catalog.py [--catalog PATH]
      [--posters PATH] [--pages N]
  --catalog PATH   catalog file (default: movies-catalog.json next
                   to the repo root, i.e. one level up from tools/)
  --posters PATH   movie-posting.json state file (Adam's posted
                   movies: movie_id + posted_at). Each id is
                   fetched via /api/info and seeded with
                   firstSeenMs = posted_at. Only used for the
                   initial seed — the scheduled Action does not
                   pass it (the catalog already holds those ids).
  --pages N        trending pages to merge, 0..N-1 (default 10)

Writes the file ONLY when the merged content changed. Exit 0
when nothing changed or the merge succeeded; exit 1 only when
no trending page could be fetched AND no catalog exists yet
(nothing to build from), or the output cannot be written.
Individual page/info failures are logged and skipped — a
flaky Prince is not a reason to wipe the catalog.
"""

import json
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://movieapi.princetechn.com"
DEFAULT_PAGES = 10
UA = {"User-Agent": "CineReels-catalog-bot/1.0 (+https://cinereelsapp.github.io/)"}


def log(msg):
    print("[catalog] " + msg, flush=True)


def fetch_json(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if r.status != 200:
            raise urllib.error.HTTPError(url, r.status, "non-200", None, None)
        return json.loads(r.read().decode("utf-8"))


def fetch_trending_page(page):
    """One trending page -> list of raw subject dicts (both types)."""
    data = fetch_json(BASE + "/api/trending?page=%d" % page)
    results = data.get("results") or {}
    return results.get("subjectList") or []


def fetch_info(subject_id):
    """One /api/info lookup -> raw subject dict, or None."""
    data = fetch_json(BASE + "/api/info/" + subject_id)
    results = data.get("results") or {}
    return results.get("subject")


def to_entry(raw):
    """Raw Prince subject -> catalog entry (no firstSeenMs yet)."""
    if not raw:
        return None
    sid = str(raw.get("subjectId") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not sid or not title:
        return None
    cover = raw.get("cover") or {}
    url = ""
    if isinstance(cover, dict):
        url = str(cover.get("url") or "")
    elif isinstance(cover, str):
        url = cover
    try:
        stype = int(raw.get("subjectType") or 1)
    except (TypeError, ValueError):
        stype = 1
    try:
        duration = int(raw.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    rating = raw.get("imdbRatingValue")
    if rating is None:
        rating = ""
    return {
        "subjectId": sid,
        "title": title,
        "releaseDate": str(raw.get("releaseDate") or ""),
        "duration": duration,
        "genre": str(raw.get("genre") or ""),
        "cover": {"url": url},
        "imdbRatingValue": rating,
        "subjectType": stype,
    }


def parse_posted_at(value):
    """ISO-8601 with offset (e.g. 2026-11-27T08:30:00+02:00) -> ms."""
    if not value:
        return 0
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def main(argv):
    catalog_path = None
    posters_path = None
    pages = DEFAULT_PAGES
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--catalog" and i + 1 < len(argv):
            catalog_path = Path(argv[i + 1])
            i += 2
        elif a == "--posters" and i + 1 < len(argv):
            posters_path = Path(argv[i + 1])
            i += 2
        elif a == "--pages" and i + 1 < len(argv):
            pages = int(argv[i + 1])
            i += 2
        else:
            print("unknown arg: " + a, file=sys.stderr)
            return 2

    root = Path(__file__).resolve().parent.parent
    if catalog_path is None:
        catalog_path = root / "movies-catalog.json"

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

    # --- poster seeds first (their posted_at is the true first-seen) ---
    seeded = 0
    failed_info = 0
    if posters_path is not None:
        try:
            state = json.loads(posters_path.read_text(encoding="utf-8"))
            posted = state.get("posted") or []
        except Exception as e:
            log("WARNING: could not read posters file %s (%s) — skipping"
                % (posters_path, e))
            posted = []
        for p in posted:
            mid = str(p.get("movie_id") or "").strip()
            if not mid:
                continue
            if mid in existing:
                continue
            try:
                entry = to_entry(fetch_info(mid))
            except Exception as e:
                log("WARNING: /api/info %s failed (%s) — skipped" % (mid, e))
                failed_info += 1
                continue
            if entry is None:
                log("WARNING: /api/info %s returned no subject — skipped"
                    % mid)
                failed_info += 1
                continue
            merge(entry, parse_posted_at(p.get("posted_at")) or now_ms)
            seeded += 1
            time.sleep(0.2)  # be polite to Prince
        log("poster seeds: %d added, %d failed" % (seeded, failed_info))

    # --- trending pages 0..pages-1 (movies AND foreign series) ---
    fetched = 0
    failed_pages = 0
    for page in range(pages):
        try:
            subjects = fetch_trending_page(page)
        except Exception as e:
            log("WARNING: trending page %d failed (%s) — skipped"
                % (page, e))
            failed_pages += 1
            continue
        for raw in subjects:
            entry = to_entry(raw)
            if entry is None:
                continue
            merge(entry, now_ms)
            fetched += 1
        time.sleep(0.2)
    log("trending: %d items from %d/%d pages (%d failed)"
        % (fetched, pages - failed_pages, pages, failed_pages))

    if fetched == 0 and failed_pages == pages and not existing:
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
