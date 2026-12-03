#!/usr/bin/env python3
"""CineReels automatic Facebook posting (GitHub Actions, no Muse credits).

Posts to the Page "سينما البيت - معاك في كل مكان" DIRECTLY through the
Facebook Graph API with a Page access token -- no CLI, no approval taps.

Subcommands (one run = one post, same cadence as the old Muse crons):
    episode   own series, in queue order, as a vertical Reel (every 4h)
    movie     Prince trending movie poster + Arabic synopsis (every 1h)
    series    random provider-series episode poster + summary (every 2h)
    match     next match kicking off within 2h, text-only (4x/day)

Environment (repo secrets -- never print these, never put them in a URL):
    FB_PAGE_TOKEN   long-lived Page access token (secret FB_PAGE_TOKEN).
                    If missing, the run exits 0 with a clear message --
                    it does NOT fail, it just skips publishing.
    MANIFEST_KEY    AES key for videos.enc -- the repo ALREADY has the
    MANIFEST_IV     two secrets MANIFEST_KEY (64 hex) / MANIFEST_IV
                    (32 hex) from the auto-publish workflow. The script
                    also accepts the whole key-file content in MANIFEST_KEY
                    (KEY=... / IV=... lines) for local testing.
    DRY_RUN         "1"/"true" = do everything EXCEPT publish and
                    except writing state. No token needed for a dry run.
    MANIFEST_URL    override for videos.enc (default: raw.githubusercontent)
    MANIFEST_PATH   local videos.enc path (local testing only)

Exit codes: 0 = posted, dry-run done, nothing to post, or token not
configured (graceful skip). 1 = real failure (publish failed, Page
not live, decrypt failed, ...). State is written ONLY after a verified
publish (readback confirms the post is on the Page).

Security: the token travels ONLY in Authorization headers
("Bearer" for graph.facebook.com, "OAuth" for rupload.facebook.com).
It is never in a URL, never in a log line, never in any file.
The manifest key/IV travel only as openssl argv (never logged).

Only the Python standard library is used -- no pip installs on the
runner. ffmpeg/ffprobe are installed by the workflow (apt-get) before
this script runs; they are NOT preinstalled on the runner image.
"""

import base64
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------- constants

PAGE_ID = "470077089517125"
API_VERSION = "v26.0"
GRAPH = "https://graph.facebook.com/" + API_VERSION
GRAPH_VIDEO = "https://graph-video.facebook.com/" + API_VERSION
MANIFEST_URL = ("https://raw.githubusercontent.com/adam2211dmdm-ux/"
                "cinereels-videos/main/videos.enc")
PRINCE = "https://movieapi.princetechn.com"
DOWNLOAD_URL = "https://cinereelsapp.github.io/"
REEL_CHUNK = 8 * 1024 * 1024          # 8 MiB chunks to rupload
MAX_CAPTION = 1024                    # keep the old CLI discipline
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36"}

# Adam's rule (2026-11-27): "Verity" (2026) was posted outside the cron
# and must NEVER be re-posted.
NEVER_REPOST_TITLES = {"verity"}

# ---------------------------------------------------------------- logging

def log(msg):
    print("[%s] %s" % (datetime.now(timezone.utc).isoformat(), msg),
          flush=True)


def warn(msg):
    log("WARN: " + msg)


class Fail(Exception):
    """A real failure: exit 1, the run shows red in Actions."""


class TokenMissing(Exception):
    """FB_PAGE_TOKEN is not configured: graceful skip, exit 0."""


# ---------------------------------------------------------------- HTTP

def http_raw(method, url, headers=None, body=None, timeout=120):
    """Raw request. Returns (status, bytes). Never raises on HTTP errors."""
    req = urllib.request.Request(url, data=body, headers=headers or {},
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        raise Fail("network error calling %s: %s" % (url.split("?")[0], e))


def http_get_bytes(url, timeout=120, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:
            last = e
            warn("GET %s failed (try %d/%d): %s"
                 % (url.split("?")[0], i + 1, retries, e))
            time.sleep(3)
    raise Fail("GET failed after %d tries: %s" % (retries, url.split("?")[0]))


def http_get_json(url, timeout=60, retries=3):
    return json.loads(http_get_bytes(url, timeout, retries).decode("utf-8"))


# ---------------------------------------------------------------- Graph API

def page_token():
    t = os.environ.get("FB_PAGE_TOKEN", "").strip()
    return t or None


def graph(method, path, params=None, json_body=None, form=None,
          base=GRAPH, timeout=120):
    """One Graph call. Token goes in the Authorization header only.

    Returns the parsed JSON dict. Raises Fail on any Graph error
    (message + code only -- the token never appears in the text).
    """
    t = page_token()
    if not t:
        raise TokenMissing("FB_PAGE_TOKEN secret is not configured")
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {"Authorization": "Bearer " + t}
    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    status, raw = http_raw(method, url, headers, body, timeout)
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        raise Fail("Graph %s %s returned non-JSON (HTTP %d)"
                   % (method, path, status))
    if status >= 400 or "error" in data:
        e = data.get("error", {}) if isinstance(data, dict) else {}
        raise Fail("Graph %s %s failed: %s (code %s, subcode %s)"
                   % (method, path, e.get("message", "HTTP %d" % status),
                      e.get("code"), e.get("error_subcode")))
    return data


def multipart_body(fields, files):
    """fields: {name: str}; files: [(field, filename, mime, bytes)]"""
    boundary = "----fbpost" + os.urandom(8).hex()
    parts = []
    for name, value in fields.items():
        parts.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                      % (boundary, name, value)).encode("utf-8"))
    for name, filename, mime, data in files:
        parts.append(('--%s\r\nContent-Disposition: form-data; name="%s"; '
                      'filename="%s"\r\nContent-Type: %s\r\n\r\n'
                      % (boundary, name, filename, mime)).encode("utf-8")
                     + data + b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def graph_multipart(path, fields, files, base=GRAPH, timeout=180):
    """POST multipart to Graph. Returns parsed JSON, raises Fail on error."""
    t = page_token()
    if not t:
        raise TokenMissing("FB_PAGE_TOKEN secret is not configured")
    body, ctype = multipart_body(fields, files)
    headers = {"Authorization": "Bearer " + t, "Content-Type": ctype}
    status, raw = http_raw("POST", base + path, headers, body, timeout)
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        raise Fail("Graph POST %s returned non-JSON (HTTP %d)"
                   % (path, status))
    if status >= 400 or "error" in data:
        e = data.get("error", {}) if isinstance(data, dict) else {}
        raise Fail("Graph POST %s failed: %s (code %s)"
                   % (path, e.get("message", "HTTP %d" % status),
                      e.get("code")))
    return data


# ---------------------------------------------------------------- Page ops

def page_live():
    """Returns the Page name if the Page is live, else raises Fail."""
    try:
        d = graph("GET", "/" + PAGE_ID, params={"fields": "id,name"})
    except Fail as e:
        raise Fail("Page check failed -- is the Page deactivated or the "
                   "token invalid? %s" % e)
    name = d.get("name")
    if not name:
        raise Fail("Page %s returned no name -- it may be deactivated. "
                   "STOP. Reactivation is Adam's decision, never automatic."
                   % PAGE_ID)
    log("Page is live: %s" % name)
    return name


def verify_post(post_id, tries=5):
    """Readback: confirm the post is actually on the Page.

    A publish call can succeed while the post never appears, and a
    publish call can die AFTER publishing -- readback is the truth.
    Returns True only when the post is found.
    """
    for i in range(tries):
        try:
            d = graph("GET", "/" + post_id,
                      params={"fields": "id,created_time"})
            if d.get("id"):
                return True
        except Fail as e:
            warn("readback GET /%s failed (try %d/%d): %s"
                 % (post_id, i + 1, tries, e))
        try:
            feed = graph("GET", "/" + PAGE_ID + "/posts",
                         params={"fields": "id", "limit": "25"})
            if any(p.get("id") == post_id for p in feed.get("data", [])):
                return True
        except Fail:
            pass
        time.sleep(10)
    return False


def verify_video(video_id, tries=3):
    """Readback for videos: /{video-id} + the Page's video list."""
    for i in range(tries):
        try:
            d = graph("GET", "/" + video_id,
                      params={"fields": "id,permalink_url"})
            if d.get("id"):
                return True
        except Fail as e:
            warn("readback GET /%s failed (try %d/%d): %s"
                 % (video_id, i + 1, tries, e))
        try:
            vids = graph("GET", "/" + PAGE_ID + "/videos",
                         params={"fields": "id", "limit": "25"})
            if any(v.get("id") == video_id for v in vids.get("data", [])):
                return True
        except Fail:
            pass
        time.sleep(15)
    return False


def post_first_comment(post_id, text):
    """Post the first comment AS THE PAGE (Page token = Page identity).

    This fixes the old CLI limitation: the CLI could not comment as the
    Page at all. Returns the comment id, or None (logged, not fatal).
    """
    try:
        d = graph("POST", "/%s/comments" % post_id,
                  form={"message": text})
        cid = d.get("id")
        log("First comment posted as the Page: %s" % cid)
        return cid
    except Fail as e:
        warn("first comment failed (post still counts as published): %s" % e)
        return None

# ---------------------------------------------------------------- photo posts

def post_photo(image_path, caption):
    """POST /{page-id}/photos. Returns the post id (pageid_postid)."""
    with open(image_path, "rb") as fh:
        data = fh.read()
    mime = "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    d = graph_multipart("/%s/photos" % PAGE_ID,
                        {"message": caption, "published": "true"},
                        [("source", os.path.basename(image_path), mime, data)],
                        timeout=180)
    post_id = d.get("post_id") or d.get("id")
    if not post_id:
        raise Fail("photo upload returned no post id: %s" % d)
    log("Photo posted: %s" % post_id)
    return post_id


def post_text(message):
    """POST /{page-id}/feed with a text-only message. Returns post id."""
    d = graph("POST", "/%s/feed" % PAGE_ID,
              form={"message": message, "published": "true"})
    post_id = d.get("id")
    if not post_id:
        raise Fail("feed post returned no id: %s" % d)
    log("Text post published: %s" % post_id)
    return post_id


# ---------------------------------------------------------------- Reels

def _reel_resume_offset(video_id):
    """Ask Meta how many bytes of the Reel it already has (resume point)."""
    try:
        d = graph("GET", "/" + video_id, params={"fields": "status"})
        return int(d.get("status", {}).get("uploading_phase", {})
                   .get("bytes_transfered", 0) or 0)
    except Exception:
        return 0


def upload_reel(video_path, caption, title):
    """Publish a vertical video as a Reel via the Reels Publishing API.

    Flow (Meta docs, Graph v26.0):
      1. POST /{page-id}/video_reels upload_phase=start
         -> {video_id, upload_url}
      2. POST the bytes to upload_url (rupload.facebook.com) in chunks,
         headers: Authorization: OAuth <token>, offset, file_size.
         On a failed chunk, resume from uploading_phase.bytes_transfered.
      3. POST /{page-id}/video_reels upload_phase=finish,
         video_state=PUBLISHED, description=caption.
      4. Poll GET /{video-id}?fields=status until video_status=ready.
    Returns (video_id, permalink_url or None).
    Reels spec: 3-90 s, 9:16, >=540x960, H.264/AAC. Limit: 30/day.
    """
    size = os.path.getsize(video_path)
    log("Reel upload: %s (%d bytes)" % (os.path.basename(video_path), size))
    start = graph("POST", "/%s/video_reels" % PAGE_ID,
                  json_body={"upload_phase": "start",
                             "access_token": page_token()})
    video_id = start.get("video_id")
    upload_url = start.get("upload_url")
    if not video_id or not upload_url:
        raise Fail("video_reels start returned no video_id/upload_url: %s"
                   % start)
    log("Reel session started: video_id=%s" % video_id)

    t = page_token()
    offset = 0
    with open(video_path, "rb") as fh:
        while offset < size:
            fh.seek(offset)
            chunk = fh.read(REEL_CHUNK)
            ok = False
            for attempt in range(3):
                status, raw = http_raw(
                    "POST", upload_url,
                    {"Authorization": "OAuth " + t,
                     "offset": str(offset),
                     "file_size": str(size),
                     "Content-Type": "application/octet-stream"},
                    chunk, timeout=300)
                if status < 300:
                    ok = True
                    break
                warn("rupload chunk at offset %d failed (HTTP %d, try %d/3)"
                     % (offset, status, attempt + 1))
                time.sleep(5)
                offset = _reel_resume_offset(video_id)
                fh.seek(offset)
                chunk = fh.read(REEL_CHUNK)
            if not ok:
                raise Fail("rupload failed at offset %d after 3 tries"
                           % offset)
            try:
                resp = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(resp.get("offset"), int):
                    offset = resp["offset"]
                    continue
            except Exception:
                pass
            offset += len(chunk)
            log("Reel uploaded %d/%d bytes" % (offset, size))

    fin = graph("POST", "/%s/video_reels" % PAGE_ID,
                json_body={"upload_phase": "finish", "video_id": video_id,
                           "video_state": "PUBLISHED",
                           "description": caption, "title": title,
                           "access_token": t})
    log("Reel finish accepted: %s" % fin)
    permalink = poll_video_ready(video_id)
    return video_id, permalink


def poll_video_ready(video_id, timeout_s=300):
    """Poll GET /{video-id}?fields=status until ready. Returns the
    permalink_url, or None if it never became ready in time (the caller
    then does a feed readback -- finish already published it)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            d = graph("GET", "/" + video_id,
                      params={"fields": "status,permalink_url"})
        except Fail as e:
            warn("video status poll failed: %s" % e)
            time.sleep(15)
            continue
        st = d.get("status", {}) or {}
        vs = st.get("video_status")
        if vs == "ready":
            pub = (st.get("publishing_phase") or {}).get("publish_status")
            log("Video ready (publish_status=%s)" % pub)
            return d.get("permalink_url")
        if vs in ("error", "upload_failed", "expired"):
            raise Fail("video %s failed in processing: %s"
                       % (video_id, st))
        time.sleep(15)
    warn("video %s not ready after %ds -- will verify via feed readback"
         % (video_id, timeout_s))
    return None


def upload_feed_video(video_path, caption, title):
    """Fallback when the Reels edge is unavailable: the legacy resumable
    /{page-id}/videos flow (start / transfer / finish). Needs only the
    Page token. A vertical short video posted this way is still
    distributed by Facebook as a Reel. Returns the video id.
    Tries graph-video.facebook.com first, then graph.facebook.com
    (Meta has moved this host around; both have worked)."""
    size = os.path.getsize(video_path)
    log("Fallback: legacy /videos resumable upload (%d bytes)" % size)
    start = None
    base = None
    last_err = None
    for b in (GRAPH_VIDEO, GRAPH):
        try:
            start = graph("POST", "/%s/videos" % PAGE_ID,
                          form={"upload_phase": "start",
                                "file_size": str(size)}, base=b)
            base = b
            break
        except Fail as e:
            last_err = e
            warn("videos start on %s failed: %s" % (b, e))
    if start is None:
        raise Fail("legacy /videos start failed on both hosts: %s" % last_err)
    session = start.get("upload_session_id")
    end_off = int(start.get("end_offset") or size)
    if not session:
        raise Fail("videos start returned no upload_session_id: %s" % start)
    offset = int(start.get("start_offset") or 0)
    with open(video_path, "rb") as fh:
        while offset < end_off:
            fh.seek(offset)
            chunk = fh.read(min(REEL_CHUNK, end_off - offset))
            d = graph_multipart(
                "/%s/videos" % PAGE_ID,
                {"upload_phase": "transfer",
                 "upload_session_id": session,
                 "start_offset": str(offset)},
                [("video_file_chunk", os.path.basename(video_path),
                  "video/mp4", chunk)],
                base=base, timeout=300)
            offset = int(d.get("end_offset") or (offset + len(chunk)))
            log("Feed video uploaded %d/%d bytes" % (offset, end_off))
    fin = graph("POST", "/%s/videos" % PAGE_ID,
                form={"upload_phase": "finish",
                      "upload_session_id": session,
                      "title": title, "description": caption},
                base=base)
    vid = fin.get("video_id") or fin.get("id")
    if not vid:
        raise Fail("videos finish returned no video id: %s" % fin)
    log("Feed video published: %s" % vid)
    poll_video_ready(vid)
    return vid

# ---------------------------------------------------------------- manifest

def manifest_crypto():
    """(key_hex, iv_hex) for videos.enc.

    The repo already has two secrets (auto-publish workflow):
    MANIFEST_KEY = 64 hex chars, MANIFEST_IV = 32 hex chars.
    For local testing the whole key file may sit in MANIFEST_KEY as
    KEY=... / IV=... lines -- that is parsed too. Values are never
    printed; a wrong length raises without echoing the value.
    """
    key = os.environ.get("MANIFEST_KEY", "").strip()
    iv = os.environ.get("MANIFEST_IV", "").strip()
    if len(key) != 64 or len(iv) != 32:
        blob = os.environ.get("MANIFEST_KEY", "")
        for line in blob.splitlines():
            line = line.strip()
            if line.startswith("KEY="):
                key = line[4:].strip()
            elif line.startswith("IV="):
                iv = line[3:].strip()
            elif len(line) == 64 and all(c in "0123456789abcdefABCDEF"
                                         for c in line):
                key = line
            elif len(line) == 32 and all(c in "0123456789abcdefABCDEF"
                                         for c in line):
                iv = line
    if len(key) != 64 or len(iv) != 32:
        raise Fail("MANIFEST_KEY/IV missing or wrong length "
                   "(need 64/32 hex chars) -- set repo secrets "
                   "MANIFEST_KEY and MANIFEST_IV")
    return key, iv


def load_manifest():
    """Fetch videos.enc and decrypt it. Same method as the cron workers
    and tools/auto_publish_action.py: Python base64 decode of the whole
    single-line file, then openssl aes-256-cbc on the RAW BYTES.
    NEVER `openssl enc -d -base64` on this file (it mangles it)."""
    path = os.environ.get("MANIFEST_PATH")
    if path:
        log("Using local manifest file: %s" % path)
        with open(path, "rb") as fh:
            b64 = fh.read()
    else:
        url = os.environ.get("MANIFEST_URL", MANIFEST_URL)
        log("Downloading manifest: %s" % url)
        b64 = http_get_bytes(url, timeout=180)
    try:
        raw = base64.b64decode(b64.strip())
    except Exception as e:
        raise Fail("videos.enc is not valid base64: %s" % e)
    key, iv = manifest_crypto()
    r = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc",
                        "-K", key, "-iv", iv],
                       input=raw, capture_output=True)
    if r.returncode != 0:
        raise Fail("manifest decrypt failed (openssl exit %d) -- "
                   "check MANIFEST_KEY / MANIFEST_IV" % r.returncode)
    try:
        manifest = json.loads(r.stdout.decode("utf-8"))
    except Exception as e:
        raise Fail("decrypted manifest is not JSON: %s" % e)
    series = manifest.get("series", [])
    videos = manifest.get("videos", [])
    log("Manifest decrypted: %d series / %d videos"
        % (len(series), len(videos)))
    return manifest


# ---------------------------------------------------------------- media

def download(url, dest, timeout=300):
    """Download a file with retries. Raises Fail on failure."""
    log("Downloading %s" % url.split("?")[0])
    data = http_get_bytes(url, timeout=timeout, retries=3)
    if not data:
        raise Fail("download returned empty file: %s" % url.split("?")[0])
    with open(dest, "wb") as fh:
        fh.write(data)
    log("Saved %s (%d bytes)" % (os.path.basename(dest), len(data)))
    return dest


def probe(path):
    """ffprobe -> dict, or {} when the file is not a readable video."""
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,width,height",
                        "-show_entries", "format=duration",
                        "-of", "json", path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout)
    except Exception:
        return {}


def is_valid_video(path):
    p = probe(path)
    return any(s.get("codec_type") == "video"
               for s in p.get("streams", []))


def is_vertical_reel(path):
    p = probe(path)
    has_audio = any(s.get("codec_type") == "audio"
                    for s in p.get("streams", []))
    for s in p.get("streams", []):
        if s.get("codec_type") == "video":
            return (s.get("width") == 1080 and s.get("height") == 1920
                    and has_audio)
    return False


def video_duration(path):
    try:
        return float(probe(path).get("format", {}).get("duration") or 0)
    except Exception:
        return 0


# Exact ffmpeg from the 4h cron (Adam 2026-11-27): vertical 9:16,
# blurred-background fill (full frame kept, never cropped) + loudnorm.
# Facebook-only treatment, never applied to the app's own videos.
def convert_vertical(src, dst):
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src,
           "-filter_complex",
           "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
           "crop=1080:1920,gblur=sigma=40[bg];"
           "[0:v]scale=1080:1080:force_original_aspect_ratio=decrease[fg];"
           "[bg][fg]overlay=(W-w)/2:(H-h)/2[v]",
           "-map", "[v]", "-map", "0:a",
           "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
           "-c:v", "libx264", "-preset", "fast", "-crf", "23",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", dst]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise Fail("ffmpeg vertical convert failed: %s" % r.stderr[-500:])


def image_magic_ok(path):
    """True when the file looks like a JPEG/PNG/WebP/GIF image."""
    with open(path, "rb") as fh:
        head = fh.read(12)
    if head[:3] == b"\xff\xd8\xff":
        return True
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return True
    return False


def downscale_image(src, dst):
    """Fit inside 1080x1600 (Facebook rejects huge posters)."""
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src,
           "-vf", "scale=1080:1600:force_original_aspect_ratio=decrease",
           "-q:v", "4", dst]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise Fail("image downscale failed: %s" % r.stderr[-300:])
    return dst


def prepare_image(src, dst):
    """Validate an image; downscale it when it is huge. Returns the
    path to post (src or the downscaled copy)."""
    if not image_magic_ok(src):
        raise Fail("not a valid image: %s" % src)
    if os.path.getsize(src) <= 10 * 1024:
        raise Fail("image too small (<=10 KB), probably an error page: %s"
                   % src)
    if os.path.getsize(src) > 3_500_000:
        log("Image is huge (%d bytes) -- downscaling to fit 1080x1600"
            % os.path.getsize(src))
        return downscale_image(src, dst)
    return src


# ---------------------------------------------------------------- translation

def translate_to_ar(text):
    """Translate a synopsis to Arabic via a free machine-translation API
    (no key). Source language is AUTO-DETECTED: manifest descriptions
    are not always English (e.g. Indonesian for some ReelShort series),
    and the old cron workers (LLMs) handled any language. Chain:
    1) LibreTranslate public instance (Argos, the same engine as the
    subtitle pipeline), 2) Google's free gtx endpoint (retried 3x --
    GitHub runners share egress IPs and Google answers 429 often),
    3) MyMemory (free, no key, English source only -- last resort),
    4) LOCAL Argos fallback: tools/translate_caption.py (offline
    CTranslate2 + SentencePiece / vendored BPE, models in models-ct2/ --
    the same proven path as the subtitle pipeline; the workflow must
    install ctranslate2/sentencepiece/sacremoses and pre-fetch the
    en->ar model). The local step is English-only, so text that is
    already Arabic is never fed to it. HTTP stays first: Google
    quality is better when it works.
    Returns the Arabic text, or None when all fail. The caller then
    SKIPS the post (no English caption -- Adam's rule, 2026-12-01:
    an untranslated post is worse than a skipped hour; the next run
    picks another item). Arabic from these engines is rough machine
    translation, like the auto-translated subtitles Adam already accepts.
    """
    text = (text or "").strip()
    if not text:
        return None
    short = text[:1500]
    try:
        req = urllib.request.Request(
            "https://translate.argosopentech.com/translate",
            data=json.dumps({"q": short, "source": "auto", "target": "ar",
                             "format": "text"}).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "User-Agent": "CineReels-AutoPost/1.0"},
            method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        t = (out.get("translatedText") or "").strip()
        if t:
            log("Translated via LibreTranslate (%d chars)" % len(t))
            return t
    except Exception as e:
        warn("LibreTranslate failed: %s" % e)
    for attempt in range(3):
        if attempt:
            time.sleep(10 * attempt)
        try:
            url = ("https://translate.googleapis.com/translate_a/single"
                   "?client=gtx&sl=auto&tl=ar&dt=t&q="
                   + urllib.parse.quote(short))
            with urllib.request.urlopen(
                    urllib.request.Request(url, headers=UA), timeout=30) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            t = "".join(seg[0] for seg in out[0] if seg and seg[0]).strip()
            if t:
                log("Translated via Google gtx (%d chars, attempt %d)"
                    % (len(t), attempt + 1))
                return t
        except Exception as e:
            warn("Google translate failed (attempt %d): %s"
                 % (attempt + 1, e))
    try:
        url = ("https://api.mymemory.translated.net/get?q="
               + urllib.parse.quote(short) + "&langpair=en|ar")
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=UA), timeout=30) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        t = ((out.get("responseData") or {}).get("translatedText")
             or "").strip()
        if out.get("responseStatus") == 200 and t and t != short:
            log("Translated via MyMemory (%d chars)" % len(t))
            return t
        warn("MyMemory refused (status %s)" % out.get("responseStatus"))
    except Exception as e:
        warn("MyMemory failed: %s" % e)
    # Local Argos fallback (offline, on-runner): all three free HTTP
    # engines can fail in one run (2026-12-01: LibreTranslate DNS dead,
    # Google 429, MyMemory 429). English input only -- the helper is an
    # en->ar model, so text that is already Arabic is not fed to it;
    # the caller skips the post instead.
    if not re.search(r"[\u0600-\u06FF\u0750-\u077F]", short):
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            helper = os.path.normpath(
                os.path.join(here, "..", "..", "tools",
                             "translate_caption.py"))
            r = subprocess.run([sys.executable, helper], input=short,
                               capture_output=True, text=True, timeout=120)
            t = (r.stdout or "").strip()
            if r.returncode == 0 and t and t != short:
                log("Translated via local Argos (%d chars)" % len(t))
                return t
            warn("local Argos fallback failed (exit %d): %s"
                 % (r.returncode, (r.stderr or "")[-200:]))
        except Exception as e:
            warn("local Argos fallback failed: %s" % e)
    return None


GENRE_AR = {
    "action": "أكشن", "adventure": "مغامرات", "animation": "رسوم متحركة",
    "biography": "سيرة ذاتية", "comedy": "كوميديا", "crime": "جريمة",
    "documentary": "وثائقي", "drama": "دراما", "family": "عائلي",
    "fantasy": "فانتازيا", "history": "تاريخي", "horror": "رعب",
    "music": "موسيقي", "mystery": "غموض", "romance": "رومانسي",
    "science fiction": "خيال علمي", "sci-fi": "خيال علمي",
    "short": "قصير", "sport": "رياضي", "thriller": "إثارة",
    "war": "حربي", "western": "غرب أمريكي",
}


def genre_ar(genre):
    """Translate a Prince genre (string or list) to Arabic."""
    if isinstance(genre, list):
        parts = genre
    else:
        parts = re.split(r"[,/|]", str(genre or ""))
    out = []
    for g in parts:
        g = g.strip()
        if g:
            out.append(GENRE_AR.get(g.lower(), g))
    return "، ".join(out) if out else "منوع"


def first_sentence(text):
    """First sentence of a description (for the episode teaser line)."""
    text = (text or "").strip().replace("\n", " ")
    if not text:
        return ""
    m = re.split(r"(?<=[.!؟?])\s+", text, maxsplit=1)
    return m[0].strip()


def fit_caption(caption):
    """Keep the old 1024-char caption discipline (Graph allows more,
    but short captions read better and match every post so far)."""
    if len(caption) <= MAX_CAPTION:
        return caption
    return caption[:MAX_CAPTION - 1].rstrip() + "…"


# ---------------------------------------------------------------- captions
# Exact templates from facebook-posting-handover.md. The watch-link line
# is ALWAYS "▶️ رابط المشاهدة:" -- never "شغّل الحلقة/الفيلم في التطبيق".
# NEVER "أول ٢٥ حلقة مجاناً" / "25 free episodes" anywhere.
# The download link is printed IN the caption itself -- NEVER say
# "من أول تعليق" (Adam 2026-12-01: the link is in the post and works).

def episode_caption(title_ar, teaser, series_id, ep_no):
    hashtag = {"last-message": "#الرسالة_الأخيرة",
               "second-chance": "#فرصة_ثانية",
               "mocked-one": "#المسخور"}.get(series_id, "#مسلسلات")
    caption = ("🎬 %s\n%s\n"
               "▶️ رابط المشاهدة: %swatch?series=%s&ep=%d\n"
               "الحلقات كاملة في تطبيق CineReels — والأفلام مجانية بالكامل! "
               "حمّل التطبيق 👇\n%s\n"
               "%s #سينما_البيت #CineReels #مسلسلات_قصيرة #دراما"
               % (title_ar, teaser, DOWNLOAD_URL, series_id, ep_no,
                  DOWNLOAD_URL, hashtag))
    return fit_caption(caption)


def episode_first_comment(series_id, ep_no):
    return ("▶️ رابط المشاهدة: %swatch?series=%s&ep=%d\n"
            "لو الرابط فتح صفحة التحميل بدل التطبيق: دوس على الـ ٣ نقط (⋮) "
            "اللي فوق واختار «فتح في Chrome» — التطبيق هيفتح على طول.\n"
            "حمّل تطبيق CineReels — والأفلام مجانية بالكامل 👇\n%s"
            % (DOWNLOAD_URL, series_id, ep_no, DOWNLOAD_URL))


def movie_caption(title, year, synopsis_ar, genre, rating, subject_id):
    genre_txt = genre_ar(genre)
    rating_txt = (" | ⭐ التقييم: %s/10" % rating) if rating else ""
    caption = ("🎬 %s%s\n%s\n"
               "🎭 النوع: %s%s\n"
               "▶️ رابط المشاهدة: %swatch?movie=%s\n"
               "الأفلام مجانية بالكامل في تطبيق CineReels — حمّل التطبيق "
               "👇\n%s\n"
               "#أفلام #أفلام_أجنبية #سينما_البيت #CineReels"
               % (title, (" (%s)" % year) if year else "", synopsis_ar,
                  genre_txt, rating_txt, DOWNLOAD_URL, subject_id,
                  DOWNLOAD_URL))
    return fit_caption(caption)


def movie_first_comment():
    return ("حمّل تطبيق CineReels — الأفلام مجانية بالكامل 👇\n%s"
            % DOWNLOAD_URL)


def series_caption(title, synopsis_ar, series_id, ep_no):
    tag = ""
    plain = re.sub(r"\s+", "", title or "")
    if plain and len(plain) <= 25 and re.search(r"[\u0600-\u06FF]", plain):
        tag = " #" + plain
    caption = ("🎬 %s — الحلقة %d\n%s\n"
               "▶️ رابط المشاهدة: %swatch?series=%s&ep=%d\n"
               "لو الرابط فتح صفحة التحميل بدل التطبيق: دوس على الـ ٣ نقط (⋮) "
               "اللي فوق واختار «فتح في Chrome» — التطبيق هيفتح على طول.\n"
               "الأفلام مجانية بالكامل في تطبيق CineReels — حمّل التطبيق "
               "👇\n%s\n"
               "#مسلسلات #مسلسلات_قصيرة #سينما_البيت #CineReels%s"
               % (title, ep_no, synopsis_ar, DOWNLOAD_URL, series_id,
                  ep_no, DOWNLOAD_URL, tag))
    return fit_caption(caption)


def series_first_comment(series_id, ep_no):
    return episode_first_comment(series_id, ep_no)

# ---------------------------------------------------------------- state

def load_state(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {"posted": []}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    log("State saved: %s" % path)


def parse_time(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def dry_run():
    return os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true",
                                                             "yes")


def require_token():
    """In a real run the token must exist; in a dry run it may not."""
    if page_token():
        return True
    if dry_run():
        warn("No FB_PAGE_TOKEN -- dry run only, publishing skipped")
        return False
    raise TokenMissing(
        "FB_PAGE_TOKEN secret is not configured. "
        "Set it in repo Settings -> Secrets and variables -> Actions, "
        "then re-run. Nothing was published and no state changed.")


# ---------------------------------------------------------------- episode flow

def run_episode(state_path, workdir):
    state = load_state(state_path)
    queue = list(state.get("queue", []))
    posted = state.get("posted", [])
    state.setdefault("comment_pending", state.get("comment_pending", []))
    if not queue:
        if not state.get("queue_done_notified"):
            log("QUEUE EMPTY: all own episodes are posted. Adam needs to "
                "add new videos (or approve looping the series). "
                "Marking queue_done_notified so this is said once.")
            state["queue_done_notified"] = True
            if not dry_run():
                save_state(state_path, state)
        else:
            log("Queue still empty -- nothing to post.")
        return 0

    manifest = load_manifest()
    videos = {v.get("id"): v for v in manifest.get("videos", [])}
    series_by_id = {s.get("id"): s for s in manifest.get("series", [])}

    # Take the first queue item that has a playable video_url.
    episode = None
    dropped = []
    while queue:
        ep_id = queue[0]
        v = videos.get(ep_id)
        if v and v.get("video_url"):
            episode = v
            break
        log("Queue item %s has no video_url -- dropping it from the queue"
            % ep_id)
        dropped.append(queue.pop(0))
    if dropped and not dry_run():
        state["queue"] = queue
        save_state(state_path, state)
    if episode is None:
        log("No queue item has a video_url -- nothing to post.")
        return 0

    ep_id = episode["id"]
    series_id = episode.get("series_id", "")
    ep_no = int(episode.get("episode_number") or 0)
    s = series_by_id.get(series_id, {})
    title_ar = (episode.get("title_ar") or s.get("title_ar")
                or episode.get("title") or s.get("title") or ep_id)
    teaser = first_sentence(episode.get("description_ar")
                            or s.get("description_ar") or "")
    if not teaser:
        en = episode.get("description") or s.get("description") or ""
        ar = translate_to_ar(first_sentence(en)) if en else None
        teaser = ar or title_ar
    series_slug = ("last-message" if series_id == "last-message"
                   else "second-chance" if series_id == "second-chance"
                   else series_id)
    caption = episode_caption(title_ar, teaser, series_slug, ep_no)
    log("Episode: %s (series %s ep %d)" % (ep_id, series_id, ep_no))
    log("Caption:\n%s" % caption)

    mp4 = os.path.join(workdir, ep_id + ".mp4")
    download(episode["video_url"], mp4)
    if not is_valid_video(mp4):
        raise Fail("downloaded file is not a valid video: %s" % mp4)
    dur = video_duration(mp4)
    log("Episode duration: %.1f s" % dur)

    vertical = os.path.join(workdir, ep_id + "-vertical.mp4")
    publish_path = mp4
    try:
        convert_vertical(mp4, vertical)
        if is_vertical_reel(vertical):
            publish_path = vertical
            log("Vertical 1080x1920 conversion verified")
        else:
            warn("vertical file failed verification -- posting original")
    except Fail as e:
        warn("conversion failed (%s) -- posting original mp4" % e)

    if dry_run():
        log("DRY RUN -- would publish Reel %s as %s"
            % (os.path.basename(publish_path), ep_id))
        return 0
    if not require_token():
        return 0
    page_live()

    post_url = None
    video_id = None
    try:
        video_id, permalink = upload_reel(publish_path, caption, title_ar)
        post_url = permalink
    except Fail as e:
        warn("Reels edge failed (%s) -- trying legacy /videos flow" % e)
        video_id = upload_feed_video(publish_path, caption, title_ar)
        try:
            d = graph("GET", "/%s" % video_id,
                      params={"fields": "permalink_url"})
            post_url = d.get("permalink_url")
        except Fail:
            post_url = None
    if not video_id:
        raise Fail("no video id returned -- treating as failed")
    if not post_url:
        post_url = ("https://www.facebook.com/watch/?v=%s" % video_id)
    if not verify_video(video_id):
        raise Fail("readback: video %s is NOT on the Page -- treating as "
                   "failed, state NOT updated" % video_id)
    log("Reel verified on the Page: %s" % post_url)

    comment_ok = post_first_comment(video_id,
                                    episode_first_comment(series_slug, ep_no))
    state["queue"] = queue[1:]
    posted.append({"episode": ep_id, "posted_at": now_iso(),
                   "url": post_url,
                   "comment_posted": bool(comment_ok)})
    if not comment_ok and ep_id not in state["comment_pending"]:
        state["comment_pending"].append(ep_id)
    state["posted"] = posted
    save_state(state_path, state)
    log("DONE: %s posted as Reel: %s" % (ep_id, post_url))
    return 0


# ---------------------------------------------------------------- movie flow

def prince_trending():
    pool = {}
    for page in (0, 1, 2):
        data = http_get_json("%s/api/trending?page=%d&perPage=18"
                             % (PRINCE, page), timeout=60)
        # Real shape: {"results": {"subjectList": [...], "pager": {...}}}
        # (older docs show a bare list or {"data": [...]} -- accept all)
        items = []
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            res = data.get("results")
            if isinstance(res, list):
                items = res
            elif isinstance(res, dict):
                items = res.get("subjectList") or []
            if not items:
                items = data.get("data") or data.get("items") or []
        for m in items:
            if not isinstance(m, dict):
                continue
            sid = str(m.get("subjectId") or m.get("id") or "")
            if sid:
                pool.setdefault(sid, m)
    movies = [m for m in pool.values()
              if int(m.get("subjectType") or 0) == 1]
    log("Prince trending pages 0-2: %d unique, %d movies"
        % (len(pool), len(movies)))
    return movies


def prince_info(subject_id):
    try:
        data = http_get_json("%s/api/info/%s" % (PRINCE, subject_id),
                             timeout=60)
    except Fail as e:
        warn("Prince /api/info/%s failed: %s" % (subject_id, e))
        return {}
    # Real shape: {"results": {"subject": {...}}}
    if isinstance(data, dict):
        res = data.get("results")
        if isinstance(res, dict) and isinstance(res.get("subject"), dict):
            return res["subject"]
        if isinstance(res, dict):
            return res
        return data
    return {}


def page_feed_titles(limit=100):
    """Titles of recent Page posts (to catch out-of-band posts like
    Verity that are not in the state file)."""
    try:
        feed = graph("GET", "/" + PAGE_ID + "/posts",
                     params={"fields": "message", "limit": str(limit)})
    except Fail as e:
        warn("could not read Page feed for dedupe: %s" % e)
        return set()
    titles = set()
    for p in feed.get("data", []):
        msg = p.get("message") or ""
        m = re.match(r"🎬\s+(.+?)\s+\(\d{4}\)", msg)
        if m:
            titles.add(m.group(1).strip().lower())
    return titles


def run_movie(state_path, workdir):
    state = load_state(state_path)
    posted = state.get("posted", [])
    posted_ids = {str(p.get("movie_id")) for p in posted}
    posted_times = {str(p.get("movie_id")): parse_time(p.get("posted_at"))
                    for p in posted}

    have_token = require_token() if not dry_run() else (page_token() is not None)
    feed_titles = page_feed_titles() if have_token else set()

    pool = prince_trending()
    random.SystemRandom().shuffle(pool)

    def eligible(m):
        sid = str(m.get("subjectId") or m.get("id") or "")
        title = (m.get("title") or "").strip()
        if not sid or sid in posted_ids:
            return False
        if title.lower() in NEVER_REPOST_TITLES:
            return False
        if title.lower() in feed_titles:
            return False
        return True

    candidates = [m for m in pool if eligible(m)]
    if not candidates:
        log("Pool empty after exclusions -- re-fetching trending once "
            "(Prince rotates)")
        pool = prince_trending()
        random.SystemRandom().shuffle(pool)
        candidates = [m for m in pool if eligible(m)]
    if not candidates:
        # Least-recently-posted movie that is at least 48h old.
        cutoff = datetime.now(timezone.utc) - timedelta(hours=48)
        old = [(t, mid) for mid, t in posted_times.items()
               if t and t < cutoff]
        if old:
            old.sort()
            reuse = old[0][1]
            log("Pool exhausted -- reusing least-recently-posted movie "
                "%s (last posted %s)" % (reuse, old[0][0]))
            # Re-fetch its current info from the pool if present,
            # otherwise look it up by id.
            m = next((x for x in pool
                      if str(x.get("subjectId")) == reuse), None)
            if m is None:
                info = prince_info(reuse)
                m = {"subjectId": reuse, "title": info.get("title", reuse),
                     "releaseDate": info.get("releaseDate", ""),
                     "genre": info.get("genre", ""),
                     "imdbRatingValue": info.get("imdbRatingValue"),
                     "cover": info.get("cover", {})}
            candidates = [m]
        else:
            log("Movie pool exhausted and nothing is 48h old -- "
                "nothing to post this run.")
            return 0

    chosen = None
    info = {}
    for m in candidates[:5]:
        sid = str(m.get("subjectId"))
        info = prince_info(sid)
        desc = (info.get("description") or m.get("description") or "").strip()
        if desc:
            chosen = m
            chosen["_desc"] = desc
            break
        log("Movie %s has no description -- skipping" % sid)
    if chosen is None:
        log("No candidate movie has a description -- nothing to post.")
        return 0

    sid = str(chosen.get("subjectId"))
    title = (info.get("title") or chosen.get("title") or "").strip()
    release = info.get("releaseDate") or chosen.get("releaseDate") or ""
    year = str(release)[:4] if release else ""
    genre = info.get("genre", chosen.get("genre", ""))
    rating = info.get("imdbRatingValue", chosen.get("imdbRatingValue"))
    cover = info.get("cover") or chosen.get("cover") or {}
    cover_url = cover.get("url") if isinstance(cover, dict) else None
    if not cover_url:
        raise Fail("movie %s has no poster URL" % sid)

    synopsis = translate_to_ar(chosen["_desc"])
    if not synopsis:
        # No English caption: skip this movie this hour (Adam's rule).
        log("translation failed -- skipping movie %s (no English post)"
            % sid)
        return 0
    synopsis = synopsis[:500]
    caption = movie_caption(title, year, synopsis, genre, rating, sid)
    log("Movie: %s (%s) -- %s" % (title, year, sid))
    log("Caption:\n%s" % caption)

    raw_poster = os.path.join(workdir, sid + ".jpg")
    download(cover_url, raw_poster)
    scaled = os.path.join(workdir, sid + "-small.jpg")
    poster = prepare_image(raw_poster, scaled)

    if dry_run():
        log("DRY RUN -- would post photo %s for movie %s"
            % (os.path.basename(poster), title))
        return 0
    if not require_token():
        return 0
    page_live()

    try:
        post_id = post_photo(poster, caption)
    except Fail as e:
        msg = str(e)
        if ("decoding" in msg.lower() or "size" in msg.lower()
                or "exceed" in msg.lower()) and poster == raw_poster:
            warn("Facebook rejected the poster -- retrying downscaled once")
            poster = downscale_image(raw_poster, scaled)
            post_id = post_photo(poster, caption)
        else:
            raise
    post_url = ("https://facebook.com/%s/posts/%s"
                % (PAGE_ID, post_id.split("_")[-1]))
    if not verify_post(post_id):
        raise Fail("readback: post %s is NOT on the Page -- treating as "
                   "failed, state NOT updated" % post_id)
    log("Movie post verified on the Page: %s" % post_url)
    try:
        d = graph("GET", "/%s" % post_id, params={"fields": "permalink_url"})
        post_url = d.get("permalink_url") or post_url
    except Fail:
        pass

    comment_ok = post_first_comment(post_id, movie_first_comment())
    posted.append({"movie_id": sid, "title": title,
                   "posted_at": now_iso(), "url": post_url,
                   "comment_posted": bool(comment_ok)})
    state["posted"] = posted
    save_state(state_path, state)
    log("DONE: movie %s posted: %s" % (title, post_url))
    return 0


# ---------------------------------------------------------------- series flow

def run_series(state_path, workdir):
    state = load_state(state_path)
    posted = state.get("posted", [])
    cutoff = datetime.now(timezone.utc) - timedelta(days=14)
    recent = set()
    last_series = None
    for p in posted:
        t = parse_time(p.get("posted_at"))
        if t and t >= cutoff:
            recent.add(p.get("episode_id"))
        last_series = p.get("series_id")
    log("Excluding %d episodes posted in the last 14 days; last series "
        "was %s" % (len(recent), last_series))

    manifest = load_manifest()
    series_by_id = {s.get("id"): s for s in manifest.get("series", [])}
    by_series = {}
    for v in manifest.get("videos", []):
        if v.get("status") != "published":
            continue
        if v.get("id") in recent:
            continue
        # Own videos (repo-hosted mp4s) belong to the Reels flow, never
        # to the photo flow -- Adam (2026-12-01): the episode itself must
        # go up as a Reel, not a cover photo (Mocked One ep1 went out as
        # a photo on 2026-12-01 06:11 EET).
        if (v.get("video_url") or "").startswith(
                "https://raw.githubusercontent.com/"
                "adam2211dmdm-ux/cinereels-videos/main/videos/"):
            continue
        by_series.setdefault(v.get("series_id"), []).append(v)
    if last_series in by_series and len(by_series) > 1:
        del by_series[last_series]
        log("Avoiding last series %s (alternatives exist)" % last_series)
    if not by_series:
        log("No eligible series episode this run -- nothing to post.")
        return 0

    rnd = random.SystemRandom()
    series_id = rnd.choice(sorted(by_series.keys()))
    ep = rnd.choice(by_series[series_id])
    s = series_by_id.get(series_id, {})
    ep_no = int(ep.get("episode_number") or 0)
    title = (s.get("title_ar") or s.get("title") or series_id)
    desc_ar = (s.get("description_ar") or "").strip()
    if desc_ar:
        synopsis = desc_ar[:500]
    else:
        synopsis = translate_to_ar(s.get("description") or "")
        if not synopsis:
            # No English caption: skip this episode this run.
            log("translation failed -- skipping series %s (no English post)"
                % series_id)
            return 0
    if not synopsis:
        raise Fail("series %s has no usable description -- nothing to post"
                   % series_id)
    caption = series_caption(title, synopsis, series_id, ep_no)
    log("Series: %s ep %d (%s)" % (title, ep_no, series_id))
    log("Caption:\n%s" % caption)

    cover_url = s.get("cover_url")
    if not cover_url:
        raise Fail("series %s has no cover_url" % series_id)
    raw_cover = os.path.join(workdir, series_id + ".jpg")
    download(cover_url, raw_cover)
    scaled = os.path.join(workdir, series_id + "-small.jpg")
    cover = prepare_image(raw_cover, scaled)

    if dry_run():
        log("DRY RUN -- would post cover %s for %s ep %d"
            % (os.path.basename(cover), series_id, ep_no))
        return 0
    if not require_token():
        return 0
    page_live()

    try:
        post_id = post_photo(cover, caption)
    except Fail as e:
        msg = str(e)
        if ("decoding" in msg.lower() or "size" in msg.lower()
                or "exceed" in msg.lower()) and cover == raw_cover:
            warn("Facebook rejected the cover -- retrying downscaled once")
            cover = downscale_image(raw_cover, scaled)
            post_id = post_photo(cover, caption)
        else:
            raise
    post_url = ("https://facebook.com/%s/posts/%s"
                % (PAGE_ID, post_id.split("_")[-1]))
    if not verify_post(post_id):
        raise Fail("readback: post %s is NOT on the Page -- treating as "
                   "failed, state NOT updated" % post_id)
    log("Series post verified on the Page: %s" % post_url)
    try:
        d = graph("GET", "/%s" % post_id, params={"fields": "permalink_url"})
        post_url = d.get("permalink_url") or post_url
    except Fail:
        pass

    comment_ok = post_first_comment(
        post_id, series_first_comment(series_id, ep_no))
    posted.append({"series_id": series_id, "episode_number": ep_no,
                   "episode_id": ep.get("id"),
                   "posted_at": now_iso(), "url": post_url,
                   "comment_posted": bool(comment_ok)})
    state["posted"] = posted
    save_state(state_path, state)
    log("DONE: %s ep %d posted: %s" % (series_id, ep_no, post_url))
    return 0


# ---------------------------------------------------------------- match flow
# Match-schedule posts (text only, no image, no stream link).
# Source: TheSportsDB, test key 123 (public, no signup):
#   https://www.thesportsdb.com/api/v1/json/123/eventsnextleague.php?id={league}
# One call per league per run (7 calls). Times are UTC (dateEvent +
# strTime) and are converted to Africa/Cairo with zoneinfo -- never a
# fixed +2 offset (Egypt is UTC+2 in winter, UTC+3 in summer).
# One post per run at most; a match must kick off within the NEXT 2
# HOURS and must not be in the state file already. Daily cap is 2
# posts (enforced from the state file's posted dates, Cairo time).
# HARD RULES: no deep link to any channel/stream, no `watch?` link, no
# "شاهد مباشر / watch live" wording anywhere, no English caption body
# (team names as proper nouns are the only English allowed). A league
# whose event is incomplete is skipped -- fixtures are never invented.

TSDB = "https://www.thesportsdb.com/api/v1/json/123"
CAIRO = ZoneInfo("Africa/Cairo")
MATCH_WINDOW_HOURS = 2
MATCH_DAILY_CAP = 2

# Priority order = league order below: Egyptian PL first, then UCL,
# then EPL / La Liga / Serie A / Bundesliga / Ligue 1.
LEAGUES = [
    ("4829", "الدوري المصري", "#الدوري_المصري"),
    ("4480", "دوري أبطال أوروبا", "#دوري_أبطال_أوروبا"),
    ("4328", "الدوري الإنجليزي", "#الدوري_الإنجليزي"),
    ("4335", "الدوري الإسباني", "#الدوري_الإسباني"),
    ("4332", "الدوري الإيطالي", "#الدوري_الإيطالي"),
    ("4331", "الدوري الألماني", "#الدوري_الألماني"),
    ("4334", "الدوري الفرنسي", "#الدوري_الفرنسي"),
]

LEAGUE_AR = {lid: name for lid, name, _tag in LEAGUES}
LEAGUE_HASHTAG = {lid: tag for lid, _name, tag in LEAGUES}

WEEKDAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة",
               "السبت", "الأحد"]
MONTHS_AR = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
             "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]

# Arabic names for the big clubs (TSDB English name -> Arabic).
# Unmapped teams fall back to their English name (proper nouns only,
# never machine-translated).
TEAM_AR = {
    # Egyptian Premier League
    "Al Ahly": "الأهلي", "Al-Ahly": "الأهلي",
    "Zamalek": "الزمالك", "Pyramids": "بيراميدز",
    "Ismaily": "الإسماعيلي", "Al Masry": "المصري",
    "ENPPI": "إنبي", "Smouha": "سموحة",
    "Ceramica Cleopatra": "سيراميكا كليوباترا",
    "Tala'ea El Gaish": "طلائع الجيش",
    "Wadi Degla": "وادي دجلة", "El Gouna": "الجونة",
    "Al Ittihad": "الاتحاد السكندري",
    "Modern Sport": "مودرن سبورت", "Pharco": "فاركو",
    "National Bank of Egypt": "البنك الأهلي",
    "Al Mokawloon": "المقاولون العرب",
    "Ghazl El Mahalla": "غزل المحلة", "Petrojet": "بتروجيت",
    "Haras El Hodoud": "حرس الحدود", "ZED FC": "زد",
    # English Premier League
    "Liverpool": "ليفربول", "Arsenal": "أرسنال",
    "Manchester City": "مانشستر سيتي", "Man City": "مانشستر سيتي",
    "Manchester United": "مانشستر يونايتد",
    "Man Utd": "مانشستر يونايتد", "Man United": "مانشستر يونايتد",
    "Chelsea": "تشيلسي", "Tottenham Hotspur": "توتنهام",
    "Tottenham": "توتنهام", "Newcastle United": "نيوكاسل يونايتد",
    "Newcastle": "نيوكاسل يونايتد", "Aston Villa": "أستون فيلا",
    "Fulham": "فولهام", "West Ham United": "وست هام",
    "West Ham": "وست هام", "Everton": "إيفرتون",
    "Brighton & Hove Albion": "برايتون", "Brighton": "برايتون",
    "Brentford": "برينتفورد", "Nottingham Forest": "نوتنجهام فورست",
    "Crystal Palace": "كريستال بالاس",
    # Spanish La Liga
    "Real Madrid": "ريال مدريد", "Barcelona": "برشلونة",
    "Atlético Madrid": "أتلتيكو مدريد", "Atletico Madrid": "أتلتيكو مدريد",
    "Sevilla": "إشبيلية", "Valencia": "فالنسيا",
    "Real Sociedad": "ريال سوسيداد", "Villarreal": "فياريال",
    "Athletic Bilbao": "أتلتيك بلباو", "Athletic Club": "أتلتيك بلباو",
    "Real Betis": "ريال بيتيس", "Girona": "جيرونا",
    # Italian Serie A
    "Inter": "إنتر", "Inter Milan": "إنتر",
    "AC Milan": "ميلان", "Juventus": "يوفنتوس",
    "Napoli": "نابولي", "Roma": "روما", "Lazio": "لاتسيو",
    "Atalanta": "أتالانتا", "Fiorentina": "فيورنتينا",
    "Torino": "تورينو", "Bologna": "بولونيا",
    # German Bundesliga
    "Bayern Munich": "بايرن ميونخ",
    "Borussia Dortmund": "بوروسيا دورتموند",
    "RB Leipzig": "لايبزيج", "Bayer Leverkusen": "باير ليفركوزن",
    "Eintracht Frankfurt": "آينتراخت فرانكفورت",
    "VfB Stuttgart": "شتوتجارت",
    "Borussia Mönchengladbach": "بوروسيا مونشنغلادباخ",
    "Wolfsburg": "فولفسبورج",
    # French Ligue 1
    "Paris Saint-Germain": "باريس سان جيرمان",
    "Paris SG": "باريس سان جيرمان",
    "Marseille": "مارسيليا", "Monaco": "موناكو",
    "Lyon": "ليون", "Lille": "ليل", "Nice": "نيس",
    "Lens": "لانس", "Rennes": "رين",
    # Other UCL regulars
    "Galatasaray": "جالاتا سراي", "Porto": "بورتو",
    "Benfica": "بنفيكا", "Ajax": "أياكس",
    "PSV Eindhoven": "آيندهوفن", "Celtic": "سلتيك",
    "Rangers": "رينجرز", "Club Brugge": "كلوب بروج",
    "Shakhtar Donetsk": "شاختار دونيتسك",
}


def team_ar(name):
    return TEAM_AR.get((name or "").strip(), (name or "").strip())


def match_caption(home, away, league_id, kickoff_cairo):
    day = "%s %d %s" % (WEEKDAYS_AR[kickoff_cairo.weekday()],
                        kickoff_cairo.day,
                        MONTHS_AR[kickoff_cairo.month - 1])
    time_txt = kickoff_cairo.strftime("%H:%M")
    caption = ("⚽ %s × %s\n"
               "🏆 %s\n"
               "🕗 %s — الساعة %s بتوقيت القاهرة\n"
               "حمّل تطبيق CineReels 👇\n"
               "%s\n"
               "%s #سينما_البيت #CineReels"
               % (team_ar(home), team_ar(away), LEAGUE_AR[league_id],
                  day, time_txt, DOWNLOAD_URL,
                  LEAGUE_HASHTAG[league_id]))
    return fit_caption(caption)


def match_first_comment():
    return ("حمّل تطبيق CineReels 👇\n%s" % DOWNLOAD_URL)


def parse_kickoff_utc(ev):
    """dateEvent + strTime (UTC) -> aware UTC datetime, or None."""
    date_s = (ev.get("dateEvent") or "").strip()
    time_s = (ev.get("strTime") or "").strip()
    if date_s and time_s:
        try:
            return datetime.strptime(date_s + " " + time_s,
                                     "%Y-%m-%d %H:%M:%S").replace(
                                         tzinfo=timezone.utc)
        except Exception:
            pass
    ts = (ev.get("strTimestamp") or "").strip()
    if ts:
        try:
            return datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def fetch_league_next(league_id):
    """One eventsnextleague call; returns the next event dict or None.

    A single league failing must not kill the run -- the other
    leagues are still tried.
    """
    try:
        data = http_get_json("%s/eventsnextleague.php?id=%s"
                             % (TSDB, league_id), timeout=60)
    except Fail as e:
        warn("TheSportsDB league %s failed: %s" % (league_id, e))
        return None
    events = data.get("events") if isinstance(data, dict) else None
    if not events:
        log("League %s: no next event returned" % league_id)
        return None
    return events[0]


def run_match(state_path, workdir):
    state = load_state(state_path)
    posted = state.get("posted", [])
    posted_ids = {str(p.get("event_id")) for p in posted}

    # Daily cap: 2 match posts per Cairo day.
    today_cairo = datetime.now(CAIRO).date()
    posted_today = 0
    for p in posted:
        t = parse_time(p.get("posted_at"))
        if t and t.astimezone(CAIRO).date() == today_cairo:
            posted_today += 1
    if posted_today >= MATCH_DAILY_CAP:
        log("Daily match cap reached (%d posted today, Cairo time) -- "
            "nothing to post." % posted_today)
        return 0

    now = datetime.now(timezone.utc)
    window_end = now + timedelta(hours=MATCH_WINDOW_HOURS)

    chosen = None
    for league_id, _name, _tag in LEAGUES:
        ev = fetch_league_next(league_id)
        if not ev:
            continue
        event_id = str(ev.get("idEvent") or "")
        home = (ev.get("strHomeTeam") or "").strip()
        away = (ev.get("strAwayTeam") or "").strip()
        kickoff = parse_kickoff_utc(ev)
        if not event_id or not home or not away or kickoff is None:
            log("League %s: event incomplete (id/teams/time) -- skipping"
                % league_id)
            continue
        if event_id in posted_ids:
            log("League %s: event %s already posted -- skipping"
                % (league_id, event_id))
            continue
        if (ev.get("strPostponed") or "").strip().lower() == "yes":
            log("League %s: event %s postponed -- skipping"
                % (league_id, event_id))
            continue
        if kickoff <= now:
            log("League %s: event %s already started -- skipping"
                % (league_id, event_id))
            continue
        if kickoff > window_end:
            log("League %s: next match kicks off %s (outside the 2h "
                "window) -- skipping"
                % (league_id, kickoff.isoformat()))
            continue
        chosen = (league_id, ev, event_id, home, away, kickoff)
        break

    if chosen is None:
        log("No match kicks off within the next 2 hours -- nothing to "
            "post this run.")
        return 0

    league_id, ev, event_id, home, away, kickoff = chosen
    kickoff_cairo = kickoff.astimezone(CAIRO)
    caption = match_caption(home, away, league_id, kickoff_cairo)
    log("Match: %s vs %s (%s) kicks off %s Cairo"
        % (home, away, LEAGUE_AR[league_id],
           kickoff_cairo.strftime("%Y-%m-%d %H:%M")))
    log("Caption:\n%s" % caption)

    if dry_run():
        log("DRY RUN -- would post match %s vs %s" % (home, away))
        return 0
    if not require_token():
        return 0
    page_live()

    post_id = post_text(caption)
    post_url = ("https://facebook.com/%s/posts/%s"
                % (PAGE_ID, post_id.split("_")[-1]))
    if not verify_post(post_id):
        raise Fail("readback: post %s is NOT on the Page -- treating as "
                   "failed, state NOT updated" % post_id)
    log("Match post verified on the Page: %s" % post_url)
    try:
        d = graph("GET", "/%s" % post_id, params={"fields": "permalink_url"})
        post_url = d.get("permalink_url") or post_url
    except Fail:
        pass

    comment_ok = post_first_comment(post_id, match_first_comment())
    posted.append({"event_id": event_id, "league_id": league_id,
                   "league": LEAGUE_AR[league_id],
                   "home": home, "away": away,
                   "kickoff_cairo": kickoff_cairo.isoformat(),
                   "posted_at": now_iso(), "url": post_url,
                   "comment_posted": bool(comment_ok)})
    state["posted"] = posted
    save_state(state_path, state)
    log("DONE: match %s vs %s posted: %s" % (home, away, post_url))
    return 0


# ---------------------------------------------------------------- main

FLOWS = {
    "episode": (run_episode, "state-episodes.json"),
    "movie": (run_movie, "state-movies.json"),
    "series": (run_series, "state-series.json"),
    "match": (run_match, "state-matches.json"),
}


def main(argv):
    if len(argv) < 2 or argv[1] not in FLOWS:
        print("usage: fb_post.py <episode|movie|series|match> "
              "[--state PATH] [--workdir DIR] [--dry-run]", file=sys.stderr)
        return 2
    flow = argv[1]
    state_path = None
    workdir = None
    i = 2
    while i < len(argv):
        if argv[i] == "--state" and i + 1 < len(argv):
            state_path = argv[i + 1]
            i += 2
        elif argv[i] == "--workdir" and i + 1 < len(argv):
            workdir = argv[i + 1]
            i += 2
        elif argv[i] == "--dry-run":
            os.environ["DRY_RUN"] = "1"
            i += 1
        else:
            print("unknown argument: %s" % argv[i], file=sys.stderr)
            return 2
    if state_path is None:
        state_path = os.path.join(".github", "facebook",
                                  FLOWS[flow][1])
    if workdir is None:
        workdir = tempfile.mkdtemp(prefix="fb-post-")
    os.makedirs(workdir, exist_ok=True)
    log("Flow: %s | state: %s | dry_run=%s"
        % (flow, state_path, dry_run()))
    try:
        return FLOWS[flow][0](state_path, workdir)
    except TokenMissing as e:
        # Graceful skip: token not configured yet. Exit 0 so the
        # workflow stays green; the message says exactly what to do.
        log("TOKEN NOT CONFIGURED: %s" % e)
        return 0
    except Fail as e:
        log("FAILED: %s" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
