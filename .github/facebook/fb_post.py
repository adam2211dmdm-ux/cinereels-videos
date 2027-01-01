#!/usr/bin/env python3
"""CineReels automatic Facebook posting (GitHub Actions, no Muse credits).

Posts to the Page "سينما البيت - معاك في كل مكان" DIRECTLY through the
Facebook Graph API with a Page access token -- no CLI, no approval taps.

Subcommands (one run = one post, same cadence as the old Muse crons):
    episode   own series, in queue order, as a vertical Reel (every 4h)
    movie     Prince trending movie poster + Arabic synopsis (every 1h)
    series    random provider-series episode poster + summary (every 2h)
    match     next match kicking off within 15 min, photo graphic
              (1080x1080 match-day design) or text-only fallback
              (4x/day)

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

The script itself is standard library only, EXCEPT the match
graphic (Pillow -- pip wheels bundle libraqm, so PIL shapes Arabic
natively; arabic_reshaper + python-bidi are only a fallback when
raqm is unavailable), installed by the workflow before this script
runs; without Pillow the match post falls back to text-only.
ffmpeg/ffprobe are installed by the
workflow (apt-get) before this script runs; they are NOT
preinstalled on the runner image.
"""

import base64
import io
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


STATE_RAW_URL = ("https://raw.githubusercontent.com/adam2211dmdm-ux/"
                 "cinereels-videos/main/.github/facebook/state-matches.json")


def already_posted_live(event_id):
    """True if the LIVE state file (GitHub raw) already records this
    event as posted. Fail-open: any fetch/parse error returns False
    so a transient outage never blocks a post. This catches a
    concurrent workflow run that posted the same match after this
    run read its local state (Gaish posted twice, 2026-12-08)."""
    try:
        data = http_get_json(STATE_RAW_URL, timeout=15, retries=1)
        posted = data.get("posted") or []
        return any(str(p.get("event_id")) == str(event_id)
                   for p in posted)
    except Exception as e:
        warn("Live state check failed (%s) -- proceeding on local "
             "state" % e)
        return False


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


# Reach rescue (Adam 2026-12-08): the Page posted ~28 times a day
# and every recent post had 0 reactions/comments; 7-day views fell
# 64% (5,687 -> 2,040). Photo flows now post only in daytime
# (10:00-23:00 Cairo) and under a daily cap, so the Page stops
# flooding the feed. Matches (time-bound) and أفلام 2026 (already
# 12:00/19:00) are untouched; episode Reels are untouched too.
POSTING_HOURS = (10, 23)  # Cairo hours: 10:00 up to but not 23:00
MOVIE_DAILY_CAP = 4
SERIES_DAILY_CAP = 2


def posting_gate(state_path, cap, label):
    """True if this photo flow may post now: daytime Cairo AND fewer
    than `cap` posts already today (Cairo date, from the state file).
    Logs the reason and returns False otherwise (exit 0, no post)."""
    now_cairo = datetime.now(CAIRO)
    if not (POSTING_HOURS[0] <= now_cairo.hour < POSTING_HOURS[1]):
        log("%s: outside posting hours (Cairo %s) -- nothing to post "
            "this run." % (label, now_cairo.strftime("%H:%M")))
        return False
    state = load_state(state_path)
    today = now_cairo.date()
    posted_today = 0
    for p in state.get("posted", []):
        t = parse_time(p.get("posted_at"))
        if t and t.astimezone(CAIRO).date() == today:
            posted_today += 1
    if posted_today >= cap:
        log("%s: daily cap reached (%d posted today, Cairo time) -- "
            "nothing to post this run." % (label, posted_today))
        return False
    return True


def run_movie(state_path, workdir):
    if not posting_gate(state_path, MOVIE_DAILY_CAP, "Movie"):
        return 0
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
    # No poster URL is not fatal -- the post goes out text-only (same
    # fallback as a dead poster URL below).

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

    # A dead poster URL must not kill the whole run (2026-12-04: series
    # العراف failed on a 404 archive.org cover) -- fall back to a
    # text-only post with the same caption.
    poster = None
    raw_poster = os.path.join(workdir, sid + ".jpg")
    scaled = os.path.join(workdir, sid + "-small.jpg")
    if cover_url:
        try:
            download(cover_url, raw_poster)
            poster = prepare_image(raw_poster, scaled)
        except Fail as e:
            warn("Poster unusable for movie %s (%s) -- posting text-only"
                 % (sid, e))
    else:
        warn("Movie %s has no poster URL -- posting text-only" % sid)

    if dry_run():
        if poster:
            log("DRY RUN -- would post photo %s for movie %s"
                % (os.path.basename(poster), title))
        else:
            log("DRY RUN -- would post text-only for movie %s" % title)
        return 0
    if not require_token():
        return 0
    page_live()

    if poster:
        try:
            post_id = post_photo(poster, caption)
        except Fail as e:
            msg = str(e)
            if ("decoding" in msg.lower() or "size" in msg.lower()
                    or "exceed" in msg.lower()) and poster == raw_poster:
                warn("Facebook rejected the poster -- retrying downscaled "
                     "once")
                poster = downscale_image(raw_poster, scaled)
                post_id = post_photo(poster, caption)
            else:
                raise
    else:
        log("Posting text-only (no usable poster)")
        post_id = post_text(caption)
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
                   "poster": "photo" if poster else "text",
                   "comment_posted": bool(comment_ok)})
    state["posted"] = posted
    save_state(state_path, state)
    log("DONE: movie %s posted: %s" % (title, post_url))
    return 0


# ---------------------------------------------------------------- 2026 movies flow
# Adam (2026-12-05, screenshot of the app's "أفلام 2026" grid): posts
# for the NEW 2026 Arabic movies in the app -- 7 Dogs first -- 2/day,
# each with its own movie deep link (watch?movie=tmdb:<id>) + the
# download link, same as the hourly movie posts. Source is TMDB
# (Prince has no 7 Dogs -- search returns 0; the app's 2026 grid is
# the TMDB second source, v1.67). The list is BAKED in tmdb2026.json
# next to this script (TMDB discover 2026, Arabic, by popularity,
# 40 films) so no TMDB key is needed at post time: title AR/EN,
# poster URL, full overview, genres, rating are all in the file.

def load_tmdb2026():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "tmdb2026.json")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def movie2026_caption(title, year, synopsis_ar, genre, rating, tmdb_id):
    genre_txt = genre_ar(genre)
    rating_txt = (" | ⭐ التقييم: %s/10" % rating) if rating else ""
    plain = re.sub(r"\s+", "", title or "")
    tag = ""
    if plain and len(plain) <= 25 and re.search(r"[\u0600-\u06FF]", plain):
        tag = " #" + plain
    caption = ("🎬 %s%s\n%s\n"
               "🎭 النوع: %s%s\n"
               "▶️ رابط المشاهدة: %swatch?movie=tmdb:%s\n"
               "الأفلام مجانية بالكامل في تطبيق CineReels — حمّل التطبيق "
               "👇\n%s\n"
               "#أفلام #أفلام_عربية #أفلام_2026 #سينما_البيت #CineReels%s"
               % (title, (" (%s)" % year) if year else "", synopsis_ar,
                  genre_txt, rating_txt, DOWNLOAD_URL, tmdb_id,
                  DOWNLOAD_URL, tag))
    return fit_caption(caption)


def run_movie2026(state_path, workdir):
    state = load_state(state_path)
    posted = state.get("posted", [])
    posted_ids = {str(p.get("movie_id")) for p in posted}
    posted_times = {str(p.get("movie_id")): parse_time(p.get("posted_at"))
                    for p in posted}

    have_token = bool(page_token())
    feed_titles = page_feed_titles() if have_token else set()

    pool = load_tmdb2026()  # popularity order -- 7 Dogs first
    log("TMDB 2026 list: %d movies" % len(pool))

    def eligible(m):
        sid = "tmdb:%s" % m.get("id")
        title = (m.get("title_ar") or "").strip()
        if not sid or sid in posted_ids:
            return False
        if title.lower() in NEVER_REPOST_TITLES:
            return False
        if title.lower() in feed_titles:
            return False
        if not m.get("poster"):
            return False
        return True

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
            m = next((x for x in pool
                      if "tmdb:%s" % x.get("id") == reuse), None)
            candidates = [m] if m else []
        else:
            log("2026 pool exhausted and nothing is 48h old -- "
                "nothing to post this run.")
            return 0
    if not candidates:
        log("2026 pool exhausted -- nothing to post this run.")
        return 0

    chosen = None
    synopsis = None
    for m in candidates[:5]:
        syn = translate_to_ar(m.get("overview") or "")
        if syn:
            chosen = m
            synopsis = syn
            break
        log("Movie tmdb:%s has no translation -- skipping" % m.get("id"))
    if chosen is None:
        log("No candidate 2026 movie has a translation -- nothing to post.")
        return 0

    sid = "tmdb:%s" % chosen.get("id")
    title = (chosen.get("title_ar") or chosen.get("title_en") or "").strip()
    year = chosen.get("year") or "2026"
    genre = chosen.get("genres") or []
    rating = chosen.get("rating")
    if rating is not None:
        try:
            rating = round(float(rating), 1)
        except (TypeError, ValueError):
            rating = None
    synopsis = synopsis[:500]
    caption = movie2026_caption(title, year, synopsis, genre, rating,
                                chosen.get("id"))
    log("2026 movie: %s (%s) -- %s" % (title, year, sid))
    log("Caption:\n%s" % caption)

    poster = None
    raw_poster = os.path.join(workdir, sid.replace(":", "-") + ".jpg")
    scaled = os.path.join(workdir, sid.replace(":", "-") + "-small.jpg")
    cover_url = chosen.get("poster")
    if cover_url:
        try:
            download(cover_url, raw_poster)
            poster = prepare_image(raw_poster, scaled)
        except Fail as e:
            warn("Poster unusable for movie %s (%s) -- posting text-only"
                 % (sid, e))
    else:
        warn("Movie %s has no poster URL -- posting text-only" % sid)

    if dry_run():
        if poster:
            log("DRY RUN -- would post photo %s for movie %s"
                % (os.path.basename(poster), title))
        else:
            log("DRY RUN -- would post text-only for movie %s" % title)
        return 0
    if not require_token():
        return 0
    page_live()

    if poster:
        try:
            post_id = post_photo(poster, caption)
        except Fail as e:
            msg = str(e)
            if ("decoding" in msg.lower() or "size" in msg.lower()
                    or "exceed" in msg.lower()) and poster == raw_poster:
                warn("Facebook rejected the poster -- retrying downscaled "
                     "once")
                poster = downscale_image(raw_poster, scaled)
                post_id = post_photo(poster, caption)
            else:
                raise
    else:
        log("Posting text-only (no usable poster)")
        post_id = post_text(caption)
    post_url = ("https://facebook.com/%s/posts/%s"
                % (PAGE_ID, post_id.split("_")[-1]))
    if not verify_post(post_id):
        raise Fail("readback: post %s is NOT on the Page -- treating as "
                   "failed, state NOT updated" % post_id)
    log("2026 movie post verified on the Page: %s" % post_url)
    try:
        d = graph("GET", "/%s" % post_id, params={"fields": "permalink_url"})
        post_url = d.get("permalink_url") or post_url
    except Fail:
        pass

    comment_ok = post_first_comment(post_id, movie_first_comment())
    posted.append({"movie_id": sid, "title": title,
                   "posted_at": now_iso(), "url": post_url,
                   "poster": "photo" if poster else "text",
                   "comment_posted": bool(comment_ok)})
    state["posted"] = posted
    save_state(state_path, state)
    log("DONE: 2026 movie %s posted: %s" % (title, post_url))
    return 0


# ---------------------------------------------------------------- series flow

def run_series(state_path, workdir):
    if not posting_gate(state_path, SERIES_DAILY_CAP, "Series"):
        return 0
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

    # A dead cover URL must not kill the whole run (2026-12-04: series
    # العراف failed on a 404 archive.org cover) -- fall back to a
    # text-only post with the same caption.
    cover_url = s.get("cover_url")
    cover = None
    raw_cover = os.path.join(workdir, series_id + ".jpg")
    scaled = os.path.join(workdir, series_id + "-small.jpg")
    if cover_url:
        try:
            download(cover_url, raw_cover)
            cover = prepare_image(raw_cover, scaled)
        except Fail as e:
            warn("Cover unusable for series %s (%s) -- posting text-only"
                 % (series_id, e))
    else:
        warn("Series %s has no cover_url -- posting text-only" % series_id)

    if dry_run():
        if cover:
            log("DRY RUN -- would post cover %s for %s ep %d"
                % (os.path.basename(cover), series_id, ep_no))
        else:
            log("DRY RUN -- would post text-only for %s ep %d"
                % (series_id, ep_no))
        return 0
    if not require_token():
        return 0
    page_live()

    if cover:
        try:
            post_id = post_photo(cover, caption)
        except Fail as e:
            msg = str(e)
            if ("decoding" in msg.lower() or "size" in msg.lower()
                    or "exceed" in msg.lower()) and cover == raw_cover:
                warn("Facebook rejected the cover -- retrying downscaled "
                     "once")
                cover = downscale_image(raw_cover, scaled)
                post_id = post_photo(cover, caption)
            else:
                raise
    else:
        log("Posting text-only (no usable cover)")
        post_id = post_text(caption)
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
                   "cover": "photo" if cover else "text",
                   "comment_posted": bool(comment_ok)})
    state["posted"] = posted
    save_state(state_path, state)
    log("DONE: %s ep %d posted: %s" % (series_id, ep_no, post_url))
    return 0


# ---------------------------------------------------------------- match flow
# Match-schedule posts: a 1080x1080 match-day graphic (team badges
# + VS + Arabic names + competition + EET kickoff + CineReels brand)
# posted as a photo; any graphic failure falls back to the v1
# text-only post. Broadcaster name as text in the caption (Adam
# 2026-12-07); a channel deep link ONLY when the exact channel is
# verified -- beIN numbers from the broadcaster's own published
# schedule for that specific match (BEIN_CHANNEL_OVERRIDES), and
# ON Sport as the FIXED channel for every Egyptian PL match (the
# app carries it as "اون سبورت", verified live 2026-12-08).
# Never guessed. No "watch live" wording. Caption is Arabic
# throughout.
# Source: TheSportsDB, test key 123 (public, no signup):
#   https://www.thesportsdb.com/api/v1/json/123/eventsnextleague.php?id={league}
# One call per league per run (7 calls). Times are UTC (dateEvent +
# strTime) and are converted to Africa/Cairo with zoneinfo -- never a
# fixed +2 offset (Egypt is UTC+2 in winter, UTC+3 in summer).
# One post per run at most; a match must kick off within 15 minutes
# before OR up to 15 minutes after now (grace, Adam 2026-12-08)
# and must not be in the state file already. Daily cap is 3
# posts (Adam 2026-12-06: raised from 2 after Lazio took Horoya's
# slot on 2026-12-06; enforced from the state file's posted dates,
# Cairo time).
# HARD RULES: a channel deep link ONLY when the exact channel is
# verified -- beIN numbers per specific match (BEIN_CHANNEL_OVERRIDES),
# ON Sport fixed for Egyptian PL -- never guessed, never a
# bare league name as a channel. No "شاهد مباشر / watch live"
# wording anywhere, no English caption body (team names as proper
# nouns are the only English allowed). A league whose event is
# incomplete is skipped -- fixtures are never invented.

TSDB = "https://www.thesportsdb.com/api/v1/json/123"
CAIRO = ZoneInfo("Africa/Cairo")
# Posts go out from 15 minutes before kickoff until 15 minutes
# after it (Adam 2026-12-08: "كل حاجه تنزل معاك 15 دقيقه من بعد
# بدايه الماتش") -- the workflow runs every 15 minutes, so the
# first run inside the window posts the match, and a late run
# (scheduler delay, source hiccup) still posts it within the
# 15-minute grace after kickoff.
MATCH_WINDOW_HOURS = 0.25
# Grace after kickoff: a match that started up to 15 minutes ago
# still posts (Adam 2026-12-08). Beyond that it is skipped.
MATCH_GRACE_HOURS = 0.25
MATCH_DAILY_CAP = 3

# Priority order = league order below: Egyptian PL first, then CAF
# Champions League, then UCL, then EPL / La Liga / Serie A /
# Bundesliga / Ligue 1.
LEAGUES = [
    ("4829", "الدوري المصري", "#الدوري_المصري"),
    ("4720", "دوري أبطال أفريقيا", "#دوري_أبطال_أفريقيا"),
    ("4480", "دوري أبطال أوروبا", "#دوري_أبطال_أوروبا"),
    ("4328", "الدوري الإنجليزي", "#الدوري_الإنجليزي"),
    ("4335", "الدوري الإسباني", "#الدوري_الإسباني"),
    ("4332", "الدوري الإيطالي", "#الدوري_الإيطالي"),
    ("4331", "الدوري الألماني", "#الدوري_الألماني"),
    ("4334", "الدوري الفرنسي", "#الدوري_الفرنسي"),
]

LEAGUE_AR = {lid: name for lid, name, _tag in LEAGUES}
LEAGUE_HASHTAG = {lid: tag for lid, _name, tag in LEAGUES}
# English hashtag per league (for the match-caption hashtag block).
LEAGUE_HASHTAG_EN = {
    "4829": "#EgyptianLeague",
    "4720": "#CAFChampionsLeague",
    "4480": "#ChampionsLeague",
    "4328": "#PremierLeague",
    "4335": "#LaLiga",
    "4332": "#SerieA",
    "4331": "#Bundesliga",
    "4334": "#Ligue1",
}

WEEKDAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة",
               "السبت", "الأحد"]
MONTHS_AR = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
             "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]

# Arabic names for the big clubs (TSDB English name -> Arabic).
# Unmapped teams fall back to their English name (proper nouns only,
# never machine-translated).
# Broadcaster per league (MENA rights holder). TheSportsDB does not
# carry it (strTVStation is empty for all 8 leagues, verified
# 2026-12-05). Serie A is StarzPlay, NOT beIN (verified 2026-12-07
# from Masrawy -- the Dec 5 beIN mapping was wrong).
BROADCASTER_AR = {
    "4829": "ON Time Sports",
    "4720": "beIN Sports",
    "4480": "beIN Sports",
    "4328": "beIN Sports",
    "4335": "beIN Sports",
    "4332": "StarzPlay",
    "4331": "beIN Sports",
    "4334": "beIN Sports",
}


# Exact beIN channel numbers, verified from beIN's own published
# schedule for a SPECIFIC match -- never guessed. Keyed by (home,
# away) as TheSportsDB spells them (both accent spellings where
# they vary). Only matches listed here get a channel deep link in
# the caption (Adam 2026-12-07).
BEIN_CHANNEL_OVERRIDES = {
    ("Sevilla", "Málaga"): 4,
    ("Sevilla", "Malaga"): 4,
}


def match_broadcaster(league_id, home, away):
    """(broadcaster name, channel slug or None) for a match.

    The slug is set only when the exact channel is verified:
    beIN numbers per specific match (BEIN_CHANNEL_OVERRIDES), and
    ON Sport as the FIXED channel for every Egyptian PL match.
    Otherwise the caption carries the broadcaster name as text
    only, and no link.
    """
    name = BROADCASTER_AR.get(league_id, "")
    slug = None
    # Egyptian PL airs on ON Time Sports, which IS in the app as
    # "اون سبورت" (Adam 2026-12-08 screenshot; verified live from
    # the sports package: item "اون سبورت", id 3952). The slug is
    # the channel name, percent-encoded -- the app matches it by
    # name after norm() (spaces dropped), so "اونسبورت" ==
    # "اون سبورت" and the link opens the main ON Sport channel.
    if league_id == "4829":
        slug = "%D8%A7%D9%88%D9%86%D8%B3%D8%A8%D9%88%D8%B1%D8%AA"
    num = BEIN_CHANNEL_OVERRIDES.get(((home or "").strip(),
                                      (away or "").strip()))
    if num and name.startswith("beIN"):
        name = "beIN Sports %d" % num
        slug = "bein%d" % num
    return name, slug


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
    "Al Ittihad Alexandria": "الاتحاد السكندري",
    "El Qanah": "القناة",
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
    "Málaga": "مالقا", "Malaga": "مالقا",
    "Real Sociedad": "ريال سوسيداد", "Villarreal": "فياريال",
    "Athletic Bilbao": "أتلتيك بلباو", "Athletic Club": "أتلتيك بلباو",
    "Real Betis": "ريال بيتيس", "Girona": "جيرونا",
    # Italian Serie A
    "Inter": "إنتر", "Inter Milan": "إنتر",
    "AC Milan": "ميلان", "Juventus": "يوفنتوس",
    "Napoli": "نابولي", "Roma": "روما", "Lazio": "لاتسيو",
    "Atalanta": "أتالانتا", "Fiorentina": "فيورنتينا",
    "Venezia": "فينيزيا", "Sassuolo": "ساسولو",
    "Cagliari": "كالياري",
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
    # CAF Champions League
    "MC Alger": "مولودية الجزائر",
    "Mamelodi Sundowns": "ماميلودي صنداونز",
    "TP Mazembe": "تي بي مازيمبي",
    "Orlando Pirates": "أورلاندو بايرتس",
    "RS Berkane": "نهضة بركان",
}


# Adam 2027-01-01: ONLY these six teams' matches are posted --
# Al Ahly, Pyramids, Zamalek, Barcelona, Real Madrid, Bayern Munich.
# Any other match is ignored, whatever the league. (This narrows the
# Adam 2026-12-09 rule, under which Al Ahly/Zamalek/Pyramids merely
# outranked other matches that could still post.)
ALLOWED_TEAMS = ("al ahly", "pyramids", "zamalek",
                 "barcelona", "real madrid", "bayern munich")
# Within the allowed six, the Egyptian three still rank first
# (Adam 2026-12-09), then Barcelona/Real Madrid/Bayern Munich,
# then league order, then earliest kickoff.
PRIORITY_TEAMS = ("al ahly", "zamalek", "pyramids")


def _team_in(name, teams):
    """True if `name` is one of `teams` (TheSportsDB spellings,
    case-insensitive; accepts variants that start with the team
    name, e.g. 'Al Ahly SC', and an 'FC ' prefix, e.g.
    'FC Barcelona')."""
    n = (name or "").strip().lower().replace("-", " ")
    if n.startswith("fc "):
        n = n[3:].strip()
    return any(n == t or n.startswith(t + " ") for t in teams)


def is_allowed_team(home, away):
    """True if either team is one of Adam's six allowed teams."""
    return _team_in(home, ALLOWED_TEAMS) or _team_in(away, ALLOWED_TEAMS)


def is_priority_team(home, away):
    """True if either team is Al Ahly, Zamalek or Pyramids."""
    return _team_in(home, PRIORITY_TEAMS) or _team_in(away, PRIORITY_TEAMS)


def team_ar(name):
    return TEAM_AR.get((name or "").strip(), (name or "").strip())


def _hashtag_en(name):
    """English team name -> hashtag: spaces/apostrophes/punctuation
    removed (e.g. "Real Madrid" -> "#RealMadrid")."""
    t = "".join(ch for ch in (name or "").strip() if ch.isalnum())
    return "#" + t if t else ""


def _hashtag_ar(name):
    """Arabic team name -> hashtag: spaces become underscores, any
    other illegal character is stripped (e.g. "ريال مدريد" ->
    "#ريال_مدريد")."""
    t = (name or "").strip().replace(" ", "_")
    t = "".join(ch for ch in t if ch.isalnum() or ch == "_")
    t = re.sub("_+", "_", t).strip("_")
    return "#" + t if t else ""


def build_match_hashtags(home, away, league_id):
    """~10-12 hashtags for a match post, deduplicated, no spaces
    inside any tag, no empty tags. Order: teams (AR then EN), league
    (AR then EN), generic, brand. A team with no Arabic entry in the
    map gets only its English hashtag -- an Arabic name is never
    invented."""
    tags = []
    seen = set()

    def add(tag):
        if tag and tag != "#" and tag not in seen:
            seen.add(tag)
            tags.append(tag)

    home_ar = TEAM_AR.get((home or "").strip())
    away_ar = TEAM_AR.get((away or "").strip())
    if home_ar:
        add(_hashtag_ar(home_ar))
    if away_ar:
        add(_hashtag_ar(away_ar))
    add(_hashtag_en(home))
    add(_hashtag_en(away))
    add(LEAGUE_HASHTAG.get(league_id, ""))
    add(LEAGUE_HASHTAG_EN.get(league_id, ""))
    for g in ("#مباريات_اليوم", "#مباراة_اليوم", "#كرة_القدم"):
        add(g)
    add("#سينما_البيت")
    add("#CineReels")
    return " ".join(tags)


def _format_time_12h(dt):
    """Egyptian 12-hour clock: 0 -> 12:00 صباحاً, 1-11 -> H:MM صباحاً,
    12 -> 12:MM ظهراً, 13-23 -> H-12:MM مساءً. Single source of truth
    for the kickoff time in the caption AND the graphic date line."""
    h = dt.hour
    m = dt.minute
    if h == 0:
        return "12:%02d صباحاً" % m
    if h < 12:
        return "%d:%02d صباحاً" % (h, m)
    if h == 12:
        return "12:%02d ظهراً" % m
    return "%d:%02d مساءً" % (h - 12, m)


def _format_time_12h_short(dt):
    """Short 12-hour clock for the Style C time box: '10:00 م',
    '2:30 م', '9:00 ص', '12:00 ظ' (noon), '12:00 ص' (midnight).
    Never 24-hour."""
    h = dt.hour
    m = dt.minute
    if h == 0:
        return "12:%02d ص" % m
    if h < 12:
        return "%d:%02d ص" % (h, m)
    if h == 12:
        return "12:%02d ظ" % m
    return "%d:%02d م" % (h - 12, m)


def match_caption(home, away, league_id, kickoff_cairo):
    day = "%s %d %s" % (WEEKDAYS_AR[kickoff_cairo.weekday()],
                        kickoff_cairo.day,
                        MONTHS_AR[kickoff_cairo.month - 1])
    time_txt = _format_time_12h(kickoff_cairo)
    broadcaster, chan_slug = match_broadcaster(league_id, home, away)
    broadcaster_line = ("📺 القناة الناقلة: %s\n" % broadcaster) \
        if broadcaster else ""
    link_line = ("▶️ رابط المشاهدة: %swatch?channel=%s\n"
                 % (DOWNLOAD_URL, chan_slug)) if chan_slug else ""
    caption = ("⚽ %s × %s\n"
               "🏆 %s\n"
               "🕗 %s — الساعة %s بتوقيت القاهرة\n"
               "%s%s"
               "حمّل تطبيق CineReels 👇\n"
               "%s\n"
               "%s"
               % (team_ar(home), team_ar(away), LEAGUE_AR[league_id],
                  day, time_txt, broadcaster_line, link_line,
                  DOWNLOAD_URL,
                  build_match_hashtags(home, away, league_id)))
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


def fetch_league_today(league_id):
    """All of today's (Cairo date) events for a league via eventsday.

    eventsnextleague returns only ONE event per league, so a league's
    second match the same day is invisible to it (Fiorentina vs
    Cagliari, 2026-12-07). A single league failing must not kill the
    run -- the other leagues are still tried.
    """
    today = datetime.now(CAIRO).date().isoformat()
    try:
        data = http_get_json("%s/eventsday.php?d=%s&l=%s"
                             % (TSDB, today, league_id), timeout=60)
    except Fail as e:
        warn("TheSportsDB league %s eventsday failed: %s" % (league_id, e))
        return []
    events = data.get("events") if isinstance(data, dict) else None
    return [e for e in (events or []) if isinstance(e, dict)]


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

    # Daily cap: 3 match posts per Cairo day (Adam 2026-12-06).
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
    window_start = now - timedelta(hours=MATCH_GRACE_HOURS)

    # Collect every in-window, unposted match across all leagues --
    # but ONLY matches involving one of Adam's six allowed teams
    # (2027-01-01); every other match is skipped below. Then pick by
    # priority: Ahly/Pyramids/Zamalek first, then
    # Barcelona/Real Madrid/Bayern Munich, then league order, then
    # earliest kickoff.
    eligible = []
    for league_idx, (league_id, _name, _tag) in enumerate(LEAGUES):
        # Candidates = today's events (eventsday) + the next event
        # (eventsnextleague), deduped by idEvent, earliest kickoff
        # first. eventsnextleague alone returns only ONE event per
        # league, so a league's second match the same day would be
        # invisible (Fiorentina, 2026-12-07).
        cands = {}
        nxt = fetch_league_next(league_id)
        if nxt:
            cands[str(nxt.get("idEvent") or "")] = nxt
        for ev in fetch_league_today(league_id):
            cands.setdefault(str(ev.get("idEvent") or ""), ev)
        ordered = sorted(
            cands.values(),
            key=lambda e: parse_kickoff_utc(e) or
            datetime.max.replace(tzinfo=timezone.utc))
        for ev in ordered:
            event_id = str(ev.get("idEvent") or "")
            home = (ev.get("strHomeTeam") or "").strip()
            away = (ev.get("strAwayTeam") or "").strip()
            kickoff = parse_kickoff_utc(ev)
            if not event_id or not home or not away or kickoff is None:
                log("League %s: event incomplete (id/teams/time) -- skipping"
                    % league_id)
                continue
            if not is_allowed_team(home, away):
                log("League %s: %s vs %s -- not one of Adam's six "
                    "allowed teams (2027-01-01), skipping"
                    % (league_id, home, away))
                continue
            if event_id in posted_ids:
                log("League %s: event %s already posted -- skipping"
                    % (league_id, event_id))
                continue
            if (ev.get("strPostponed") or "").strip().lower() == "yes":
                log("League %s: event %s postponed -- skipping"
                    % (league_id, event_id))
                continue
            if kickoff < window_start:
                log("League %s: event %s started more than 15 minutes "
                    "ago -- skipping" % (league_id, event_id))
                continue
            if kickoff > window_end:
                log("League %s: match %s kicks off %s (outside the "
                    "15-minute window) -- skipping"
                    % (league_id, event_id, kickoff.isoformat()))
                continue
            eligible.append((league_idx, league_id, ev, event_id,
                             home, away, kickoff))

    if not eligible:
        log("No match within 15 minutes either side of kickoff -- "
            "nothing to post this run.")
        return 0

    eligible.sort(key=lambda c: (
        0 if is_priority_team(c[4], c[5]) else 1, c[0], c[6]))
    _li, league_id, ev, event_id, home, away, kickoff = eligible[0]
    chosen = (league_id, ev, event_id, home, away, kickoff)
    if len(eligible) > 1:
        log("Picked %s vs %s over %d other in-window match(es)"
            % (home, away, len(eligible) - 1))
    kickoff_cairo = kickoff.astimezone(CAIRO)
    caption = match_caption(home, away, league_id, kickoff_cairo)
    log("Match: %s vs %s (%s) kicks off %s Cairo"
        % (home, away, LEAGUE_AR[league_id],
           kickoff_cairo.strftime("%Y-%m-%d %H:%M")))
    log("Caption:\n%s" % caption)

    graphic_path = None
    try:
        graphic_path = build_match_graphic(ev, home, away, league_id,
                                           kickoff_cairo, workdir)
    except Exception as e:
        warn("Match graphic failed (%s) -- falling back to text-only"
             % e)
        graphic_path = None

    if dry_run():
        if graphic_path:
            log("DRY RUN -- would post match %s vs %s WITH graphic %s"
                % (home, away, graphic_path))
        else:
            log("DRY RUN -- would post match %s vs %s (text-only, no "
                "graphic)" % (home, away))
        return 0
    if not require_token():
        return 0
    page_live()

    # Fresh check against the LIVE state file: a concurrent run may
    # have posted this match after this run read its local state
    # (Gaish posted twice, 2026-12-08). Skip instead of duplicating.
    if already_posted_live(event_id):
        log("Match %s vs %s already posted (live state) -- skipping "
            "duplicate" % (home, away))
        return 0

    if graphic_path:
        post_id = post_photo(graphic_path, caption)
    else:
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
                   "graphic": bool(graphic_path),
                   "comment_posted": bool(comment_ok)})
    state["posted"] = posted
    save_state(state_path, state)
    log("DONE: match %s vs %s posted: %s" % (home, away, post_url))
    return 0


# ---------------------------------------------------------------- match graphic
# Match-day graphic (1080x1080).
# Four styles: "A" stadium (dark + gold, glow, beams, 'مباراة اليوم'
# label, gold kickoff pill), "B" team colours (dark, split-tinted
# background + coloured glow rings), "C" match card (LIGHT background,
# league badge on top, split-colour bar with the 12-hour time in a
# box, details line, giant team names + player cutouts) and "D" poster
# (TALL 1080x1350, STADIUM PHOTO background, BOLD SOLID split
# team-colour panels, TWO large stacked player cutouts per team, big
# badges + VS at the bottom, match info in the centre); the live style
# is
# _GRAPHIC_STYLE_DEFAULT (one line to switch). Style D loads its
# background from stadium-bg-tall.jpg next to the script (uploaded to
# the repo as .github/facebook/stadium-bg-tall.jpg; falls back to the
# old stadium-bg.jpg, then to a dark gradient) and falls back to a
# dark gradient when no file is found.
# Badges come from TheSportsDB (lookupteam.php -> strBadge);
# if a badge is missing/unreadable, a gold circle with the team's
# initials is used.
# Any failure anywhere in this section returns None/False and the run
# falls back to the v1 text-only post -- the graphic NEVER kills a run.
# Needs Pillow (installed by the workflow); without it
# compose_match_graphic() returns False. Arabic is drawn with PIL's
# native raqm shaping (direction='rtl', language='ar') on the LOGICAL
# string -- never pre-shape it: reshaper+bidi output fed to a raqm
# Pillow gets bidi-ordered a second time and renders flipped. The
# reshaper+bidi path is only a fallback when raqm is unavailable.
# Arabic fonts: Noto Naskh/Sans Arabic on the runner (apt
# fonts-noto-core), else downloaded once from the noto-fonts repo.

GRAPHIC_SIZE = 1080
# Style D (TALL poster) canvas: 1080x1350 (4:5 portrait) -- the
# tallest Facebook shows fully in the feed; taller gets cropped in
# the feed preview. Styles A/B/C stay 1080x1080.
GRAPHIC_TALL_W = 1080
GRAPHIC_TALL_H = 1350
_GRAPHIC_GOLD = (212, 175, 55)
_GRAPHIC_BG_TOP = (15, 15, 15)
_GRAPHIC_BG_BOT = (30, 28, 24)
_GRAPHIC_WHITE = (245, 245, 245)
_GRAPHIC_GREY = (210, 210, 210)
_GRAPHIC_CIRCLE = (28, 28, 28)

_GRAPHIC_AR_BOLD_PATHS = [
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
]
_GRAPHIC_AR_PATHS = [
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
]
# Date line font: prefer Sans Arabic -- Naskh has NO glyph for "-" / "—"
# (both map to .notdef) while Sans Arabic renders them.
_GRAPHIC_AR_SANS_PATHS = [
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
]
_GRAPHIC_LATIN_BOLD_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
]
_GRAPHIC_FONT_DOWNLOAD_URL = (
    "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/"
    "NotoSansArabic/NotoSansArabic-Bold.ttf")


def _graphic_has_deps():
    """Pillow only -- the graphic needs nothing else when raqm is
    available (pip Pillow wheels bundle libraqm)."""
    try:
        import PIL  # noqa: F401
        return True
    except Exception:
        return False


def _graphic_has_raqm():
    """True when this Pillow shapes Arabic natively (libraqm)."""
    try:
        from PIL import features
        return bool(features.check("raqm"))
    except Exception:
        return False


def _graphic_font_path(candidates, workdir, download_fallback=False):
    """First existing font path, else (optionally) download the Arabic
    bold font once into workdir. Returns a path or None."""
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    if download_fallback:
        dest = os.path.join(workdir, "NotoSansArabic-Bold.ttf")
        if os.path.isfile(dest) and os.path.getsize(dest) > 10000:
            return dest
        try:
            raw = http_get_bytes(_GRAPHIC_FONT_DOWNLOAD_URL, timeout=60,
                                 retries=2)
            if raw and len(raw) > 10000:
                with open(dest, "wb") as fh:
                    fh.write(raw)
                return dest
        except Exception as e:
            warn("Arabic font download failed: %s" % e)
    return None


def _graphic_shape_ar(text):
    """FALLBACK ONLY (no raqm): reshape + bidi-order Arabic into visual
    order for a Pillow without shaping, which then draws it plain
    left-to-right. NEVER use this when raqm is available -- raqm would
    apply the bidi algorithm a second time and the text renders
    flipped ("العربي متشقلب")."""
    import arabic_reshaper
    from bidi.algorithm import get_display
    return get_display(arabic_reshaper.reshape(text))


def _graphic_ar_text(text, use_raqm):
    """Return (draw_text, direction, language) for one Arabic string:
    the logical string + native raqm shaping when available, else the
    reshaper fallback (visual order, drawn plain)."""
    if use_raqm:
        return text, "rtl", "ar"
    return _graphic_shape_ar(text), None, None


def _graphic_name_font(draw, text, ar_bold, latin_bold, max_size, max_width,
                       use_raqm, min_size=20):
    """(draw_text, font, direction, language) for a team name.

    The Arabic font has no Latin glyphs, so a team with no Arabic
    entry in TEAM_AR (its name stays English) drawn with it renders
    as tofu boxes. Pick the font by script: a name with Arabic
    letters -> Arabic font with RTL shaping; a Latin-only name ->
    Latin font, plain LTR.
    """
    if any("\u0600" <= ch <= "\u06ff" or "\u0750" <= ch <= "\u077f"
           or "\ufb50" <= ch <= "\ufdff" or "\ufe70" <= ch <= "\ufeff"
           for ch in (text or "")):
        t, t_dir, t_lang = _graphic_ar_text(text, use_raqm)
        f = _graphic_fit_font(draw, t, ar_bold, max_size, max_width,
                              min_size=min_size, direction=t_dir,
                              language=t_lang)
        return t, f, t_dir, t_lang
    f = _graphic_fit_font(draw, text, latin_bold, max_size, max_width,
                          min_size=min_size)
    return text, f, None, None


def _graphic_fit_font(draw, text, font_path, max_size, max_width,
                      min_size=20, direction=None, language=None):
    """Largest font size whose shaped width fits max_width. direction /
    language must match the draw call, so the measured width is the
    drawn width (matters for RTL text with digits)."""
    from PIL import ImageFont
    size = max_size
    while size > min_size:
        f = ImageFont.truetype(font_path, size)
        if draw.textlength(text, font=f, direction=direction,
                           language=language) <= max_width:
            return f
        size -= 2
    return ImageFont.truetype(font_path, min_size)


def _graphic_initials(name, short):
    s = (short or "").strip()
    if s:
        return s.upper()[:3]
    parts = [p for p in (name or "").split() if p]
    return "".join(p[0] for p in parts[:2]).upper() or "?"


_GRAPHIC_STYLE_DEFAULT = "A"  # live style: "A" stadium, "B" team colours, "C" match card


def _graphic_parse_hex(s):
    """'#RRGGBB' -> (r, g, b) or None."""
    if not s:
        return None
    s = str(s).strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) != 6:
        return None
    try:
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _graphic_pick_team_colour(c1, c2, c3):
    """First genuinely colourful team colour from TheSportsDB
    (strColour1/2/3). Colour1 is usually the kit (often white) and
    black/white/grey carry no identity on a dark graphic, so they are
    skipped; None when nothing usable (caller falls back to gold)."""
    for raw in (c1, c2, c3):
        rgb = _graphic_parse_hex(raw)
        if not rgb:
            continue
        if min(rgb) >= 235:  # near-white
            continue
        if max(rgb) <= 30:  # near-black: invisible on dark
            continue
        if max(rgb) - min(rgb) < 40:  # grey: no identity
            continue
        return rgb
    return None


def _graphic_darken(rgb, factor):
    """Blend an RGB colour toward black (factor 0.0-1.0 keeps that much)."""
    return tuple(max(0, min(255, int(c * factor))) for c in rgb)


def _graphic_luminance(rgb):
    r, g, b = rgb
    return (0.299 * r + 0.587 * g + 0.114 * b) / 255.0


def _graphic_glow(img, cx, cy, radius, colour, max_alpha):
    """Composite a soft radial glow of `colour` onto RGBA img."""
    from PIL import Image, ImageDraw
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    steps = 24
    for i in range(steps, 0, -1):
        r = radius * i / steps
        a = int(max_alpha * (1.0 - i / steps) ** 1.6)
        if a <= 0:
            continue
        od.ellipse([cx - r, cy - r, cx + r, cy + r], fill=colour + (a,))
    return Image.alpha_composite(img, overlay)


def _graphic_vignette(img):
    """Darken the corners/edges so the centre pops (subtle)."""
    from PIL import Image, ImageOps
    w, h = img.size
    grad = Image.radial_gradient("L").resize((w, h))
    mask = ImageOps.invert(grad)  # 0 centre, 255 corners
    black = Image.new("RGBA", (w, h), (0, 0, 0, 150))
    dark = Image.composite(black, Image.new("RGBA", (w, h), (0, 0, 0, 0)),
                           mask)
    return Image.alpha_composite(img, dark)


def _graphic_beams(img):
    """Very subtle diagonal gold light beams from the top edge."""
    from PIL import Image, ImageDraw
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    w, h = img.size
    for (x0, x1, alpha) in ((120, 260, 14), (420, 500, 10),
                            (580, 660, 10), (820, 960, 14)):
        od.polygon([(x0, 0), (x1, 0), (x1 + 220, h), (x0 - 60, h)],
                   fill=_GRAPHIC_GOLD + (alpha,))
    return Image.alpha_composite(img, overlay)


def _graphic_pill(d, cx, cy, text, font, fill, text_fill, pad_x=30,
                  pad_y=13, direction=None, language=None):
    """Rounded pill with centred text. direction/language must match the
    text (RTL Arabic) so the measured width is the drawn width."""
    w = d.textlength(text, font=font, direction=direction,
                     language=language) + 2 * pad_x
    h = font.size + 2 * pad_y
    box = [cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2]
    d.rounded_rectangle(box, radius=h / 2, fill=fill)
    d.text((cx, cy), text, font=font, fill=text_fill, anchor="mm",
           direction=direction, language=language)
    return box


def _graphic_split_date(date_line):
    """'الخميس 3 ديسمبر — الساعة 10:00 مساءً بتوقيت القاهرة' ->
    ('الخميس 3 ديسمبر', '10:00 مساءً'); (date_line, None) when the
    line does not follow that shape (caller draws it whole)."""
    line = date_line or ""
    if "الساعة " in line:
        head, tail = line.split("الساعة ", 1)
        date_part = head.replace("\u2014", "").strip()
        time_part = tail.replace("بتوقيت القاهرة", "").strip()
        if date_part and time_part:
            return date_part, time_part
    return line.strip(), None


def compose_match_graphic(home_ar, away_ar, home_badge, away_badge,
                          home_short, away_short, league_ar, date_line,
                          out_path, workdir, style="A",
                          home_colour=None, away_colour=None,
                          league_badge=None, details_line=None,
                          time_short=None, home_cutout=None,
                          away_cutout=None, home_cutouts=None,
                          away_cutouts=None):
    """Render the match-day graphic. Styles A/B/C are 1080x1080;
    style 'D' (poster) is TALL 1080x1350. badge args are raw image
    bytes or None (initials fallback). style 'A' (stadium: glow,
    beams, 'مباراة اليوم' label, gold kickoff pill), 'B' (team
    colours: split-tinted background + coloured glow rings), 'C'
    (match card: light background, league badge on top, split-colour
    bar with the 12-hour time in a box, details line, giant team
    names + player cutouts) or 'D' (TALL poster: stadium photo
    background, BOLD SOLID split team-colour panels, TWO large
    stacked player cutouts per team, big badges + VS at the bottom,
    match info in the centre).
    home_colour / away_colour are RGB tuples (or None) from the team
    lookup -- for style 'D' they are the panel specs from
    _graphic_panel_spec (light white panel when the kit is white);
    league_badge / details_line / time_short / home_cutout /
    away_cutout are only used by style 'C' (all optional -- the card
    degrades cleanly when any is missing); home_cutouts / away_cutouts
    (lists of raw cutout bytes, up to 2 each) are only used by style
    'D'. Style D loads stadium-bg-tall.jpg from the script's own
    directory (falls back to stadium-bg.jpg, then a dark gradient)
    and never fails the graphic for a missing background file.
    Arabic is drawn with PIL's native raqm shaping (direction='rtl',
    language='ar') on the LOGICAL string -- never pre-shape it (see
    _graphic_shape_ar). Returns True on success."""
    if style == "D":
        return _graphic_compose_d(
            home_ar, away_ar, home_badge, away_badge,
            home_short, away_short, league_ar, date_line,
            out_path, workdir, home_colour, away_colour,
            league_badge, details_line, time_short,
            home_cutouts, away_cutouts)
    if style == "C":
        return _graphic_compose_c(
            home_ar, away_ar, home_badge, away_badge,
            home_short, away_short, league_ar, date_line,
            out_path, workdir, home_colour, away_colour,
            league_badge, details_line, time_short,
            home_cutout, away_cutout)
    if not _graphic_has_deps():
        warn("Graphic deps missing (Pillow) -- text-only fallback")
        return False
    use_raqm = _graphic_has_raqm()
    if not use_raqm:
        # No native shaping: the reshaper fallback is required.
        try:
            import arabic_reshaper  # noqa: F401
            import bidi  # noqa: F401
        except Exception:
            warn("No raqm and no arabic_reshaper/python-bidi -- "
                 "text-only fallback")
            return False
    from PIL import Image, ImageDraw, ImageFont
    ar_bold = _graphic_font_path(_GRAPHIC_AR_BOLD_PATHS, workdir,
                                 download_fallback=True)
    ar_reg = _graphic_font_path(_GRAPHIC_AR_PATHS, workdir)
    ar_sans = _graphic_font_path(_GRAPHIC_AR_SANS_PATHS, workdir)
    latin_bold = _graphic_font_path(_GRAPHIC_LATIN_BOLD_PATHS, workdir)
    if not ar_bold or not latin_bold:
        warn("No Arabic/Latin font found for the graphic -- text-only "
             "fallback")
        return False
    if not ar_reg:
        ar_reg = ar_bold
    if not ar_sans:
        ar_sans = ar_reg
    try:
        W = H = GRAPHIC_SIZE
        cx_home, cx_away, cy = 262, 818, 440
        ring_home = home_colour if (style == "B" and home_colour) \
            else _GRAPHIC_GOLD
        ring_away = away_colour if (style == "B" and away_colour) \
            else _GRAPHIC_GOLD
        circle_r = 180 if style == "B" else 185
        badge_px = 330 if style == "B" else 340

        # --- background: vertical gradient (+ split team tint, style B).
        top = (10, 10, 12) if style == "A" else _GRAPHIC_BG_TOP
        bot = (34, 28, 18) if style == "A" else _GRAPHIC_BG_BOT
        grad = Image.new("RGB", (1, H))
        for y in range(H):
            t = y / float(H - 1)
            grad.putpixel((0, y), tuple(
                int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
        img = grad.resize((W, H)).convert("RGBA")
        if style == "B" and (home_colour or away_colour):
            tint = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            td = ImageDraw.Draw(tint)
            if home_colour:
                td.rectangle([0, 0, W // 2, H],
                             fill=_graphic_darken(home_colour, 0.45) + (72,))
            if away_colour:
                td.rectangle([W // 2, 0, W, H],
                             fill=_graphic_darken(away_colour, 0.45) + (72,))
            img = Image.alpha_composite(img, tint)
        img = _graphic_vignette(img)
        if style == "A":
            img = _graphic_beams(img)
            img = _graphic_glow(img, cx_home, cy, 290, _GRAPHIC_GOLD, 64)
            img = _graphic_glow(img, cx_away, cy, 290, _GRAPHIC_GOLD, 64)
        else:
            if home_colour:
                img = _graphic_glow(img, cx_home, cy, 270, home_colour, 85)
            if away_colour:
                img = _graphic_glow(img, cx_away, cy, 270, away_colour, 85)
        d = ImageDraw.Draw(img, "RGBA")

        d.rounded_rectangle([22, 22, W - 22, H - 22], radius=28,
                            outline=_GRAPHIC_GOLD + (200,), width=3)

        # Top: competition (+ 'مباراة اليوم' label, style A). Logical
        # string + native raqm shaping (or the reshaper fallback).
        comp, comp_dir, comp_lang = _graphic_ar_text(league_ar, use_raqm)
        if style == "A":
            lab, lab_dir, lab_lang = _graphic_ar_text("مباراة اليوم",
                                                      use_raqm)
            f_lab = _graphic_fit_font(d, lab, ar_bold, 36, 520,
                                      direction=lab_dir, language=lab_lang)
            _graphic_pill(d, W // 2, 64, lab, f_lab, _GRAPHIC_GOLD,
                          (15, 15, 15), pad_x=32, pad_y=11,
                          direction=lab_dir, language=lab_lang)
            comp_y, comp_size, div_y = 134, 52, 198
        else:
            comp_y, comp_size, div_y = 92, 50, 158
        f_comp = _graphic_fit_font(d, comp, ar_bold, comp_size, 800,
                                   direction=comp_dir, language=comp_lang)
        d.text((W // 2, comp_y), comp, font=f_comp, fill=_GRAPHIC_GOLD,
               anchor="ma", direction=comp_dir, language=comp_lang)
        d.line([(W // 2 - 90, div_y), (W // 2 + 90, div_y)],
               fill=_GRAPHIC_GOLD + (220,), width=3)

        # Badge circles (team-colour rings, style B) + VS in a
        # gold-ringed circle.
        for cx, ring in ((cx_home, ring_home), (cx_away, ring_away)):
            d.ellipse([cx - circle_r, cy - circle_r,
                       cx + circle_r, cy + circle_r],
                      fill=_GRAPHIC_CIRCLE, outline=ring,
                      width=6 if style == "B" else 5)
        d.ellipse([W // 2 - 80, cy - 80, W // 2 + 80, cy + 80],
                  fill=(18, 18, 18), outline=_GRAPHIC_GOLD, width=5)
        f_vs = ImageFont.truetype(latin_bold, 88)
        d.text((W // 2, cy), "VS", font=f_vs, fill=_GRAPHIC_GOLD,
               anchor="mm")

        for cx, raw, name, short, colour in (
                (cx_home, home_badge, home_ar, home_short, home_colour),
                (cx_away, away_badge, away_ar, away_short, away_colour)):
            ok = False
            if raw:
                try:
                    badge = Image.open(io.BytesIO(raw)).convert("RGBA")
                    badge.thumbnail((badge_px, badge_px), Image.LANCZOS)
                    img.paste(badge,
                              (cx - badge.width // 2,
                               cy - badge.height // 2), badge)
                    ok = True
                except Exception:
                    ok = False
            if not ok:
                fill_c = colour if (style == "B" and colour) \
                    else _GRAPHIC_GOLD
                txt_c = (15, 15, 15) \
                    if _graphic_luminance(fill_c) > 0.5 else _GRAPHIC_WHITE
                d.ellipse([cx - 150, cy - 150, cx + 150, cy + 150],
                          fill=fill_c)
                init = _graphic_initials(name, short)
                f_init = _graphic_fit_font(d, init, latin_bold, 92, 260)
                d.text((cx, cy), init, font=f_init, fill=txt_c,
                       anchor="mm")

        # Team names under the badges (+ team-colour bar, style B).
        for cx, name, colour in ((cx_home, home_ar, home_colour),
                                 (cx_away, away_ar, away_colour)):
            t, f, t_dir, t_lang = _graphic_name_font(
                d, name, ar_bold, latin_bold, 62, 440, use_raqm)
            d.text((cx, 672), t, font=f, fill=_GRAPHIC_WHITE, anchor="ma",
                   direction=t_dir, language=t_lang)
            if style == "B" and colour:
                d.rounded_rectangle([cx - 45, 742, cx + 45, 748],
                                    radius=3, fill=colour)

        # Date + kickoff: the date on its own line, the 12-hour time in
        # a gold pill ("الساعة 10:00 مساءً"). Falls back to the full
        # date line when it does not follow the expected shape.
        date_part, time_part = _graphic_split_date(date_line)
        if time_part:
            dp, dp_dir, dp_lang = _graphic_ar_text(date_part, use_raqm)
            f_dp = _graphic_fit_font(d, dp, ar_sans, 40, 900,
                                     direction=dp_dir, language=dp_lang)
            d.text((W // 2, 770), dp, font=f_dp, fill=_GRAPHIC_GREY,
                   anchor="ma", direction=dp_dir, language=dp_lang)
            pill_txt = "الساعة " + time_part
            pt, pt_dir, pt_lang = _graphic_ar_text(pill_txt, use_raqm)
            f_pt = _graphic_fit_font(d, pt, ar_bold, 40, 900,
                                     direction=pt_dir, language=pt_lang)
            _graphic_pill(d, W // 2, 868, pt, f_pt, _GRAPHIC_GOLD,
                          (15, 15, 15), pad_x=32, pad_y=13,
                          direction=pt_dir, language=pt_lang)
        else:
            dl, dl_dir, dl_lang = _graphic_ar_text(
                date_line.replace("\u2014", "-"), use_raqm)
            f_dl = _graphic_fit_font(d, dl, ar_sans, 40, 900,
                                     direction=dl_dir, language=dl_lang)
            d.text((W // 2, 800), dl, font=f_dl, fill=_GRAPHIC_GREY,
                   anchor="ma", direction=dl_dir, language=dl_lang)

        # Brand.
        d.line([(W // 2 - 110, 912), (W // 2 + 110, 912)],
               fill=_GRAPHIC_GOLD + (220,), width=3)
        f_brand = ImageFont.truetype(latin_bold, 56)
        d.text((W // 2, 968), "CineReels", font=f_brand,
               fill=_GRAPHIC_GOLD, anchor="ma")

        img.convert("RGB").save(out_path, "PNG")
        return True
    except Exception as e:
        warn("compose_match_graphic failed: %s" % e)
        return False


def _graphic_round_ar(str_round):
    """TheSportsDB strRound -> Arabic ('Matchweek 1' -> 'الجولة 1').
    Unknown patterns are returned as-is; '' when missing (the caller
    omits the part from the details line)."""
    s = (str_round or "").strip()
    if not s:
        return ""
    m = re.match(r"(?i)matchweek\s*(\d+)$", s)
    if m:
        return "الجولة %s" % m.group(1)
    m = re.match(r"(?i)round\s*(\d+)$", s)
    if m:
        return "الجولة %s" % m.group(1)
    m = re.match(r"(?i)regular season\s*-\s*(\d+)$", s)
    if m:
        return "الجولة %s" % m.group(1)
    m = re.match(r"(?i)group stage\s*-\s*(\d+)$", s)
    if m:
        return "دور المجموعات - الجولة %s" % m.group(1)
    if re.match(r"(?i)group stage$", s):
        return "دور المجموعات"
    m = re.match(r"(?i)round of (\d+)$", s)
    if m:
        return "دور الـ%s" % m.group(1)
    low = s.lower()
    if "quarter" in low:
        return "ربع النهائي"
    if "semi" in low:
        return "نصف النهائي"
    if low in ("final", "the final"):
        return "النهائي"
    if "3rd place" in low or "third place" in low:
        return "مباراة المركز الثالث"
    return s


def _graphic_band_colour(rgb, fallback):
    """Team colour darkened until white text reads on it (luminance
    <= 0.5); the neutral fallback when no colour was found."""
    if not rgb:
        return fallback
    c = rgb
    for _ in range(8):
        if _graphic_luminance(c) <= 0.5:
            return c
        c = _graphic_darken(c, 0.8)
    return c


def _graphic_panel_spec(colour1, colour):
    """Style D panel colour (TALL poster): a near-white kit colour
    (strColour1) becomes a LIGHT panel -- as in the reference poster
    (Real Madrid white); otherwise the picked team colour darkened
    until white text reads; neutral dark slate when nothing usable.
    The composer draws the info text on a dark chip and the league
    badge on a white chip, so both read on a light panel too."""
    if colour1 and min(colour1) >= 235:
        return (243, 243, 243)
    return _graphic_band_colour(colour, (28, 39, 51))


def fetch_league_badge(league_id):
    """lookupleague.php -> league badge bytes or None. Any failure
    returns None -- the composer falls back to the Arabic league
    name header."""
    if not league_id:
        return None
    try:
        data = http_get_json("%s/lookupleague.php?id=%s"
                             % (TSDB, league_id), timeout=30)
    except Fail as e:
        warn("League lookup %s failed: %s" % (league_id, e))
        return None
    leagues = data.get("leagues") if isinstance(data, dict) else None
    if not leagues:
        return None
    url = ((leagues[0] or {}).get("strBadge") or "").strip()
    if not url:
        return None
    try:
        raw = http_get_bytes(url, timeout=30, retries=2)
    except Fail as e:
        warn("League badge download %s failed: %s" % (league_id, e))
        return None
    if not raw or len(raw) < 200:
        return None
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        im.verify()
    except Exception:
        return None
    return raw


def fetch_team_cutout(team_id):
    """lookup_all_players.php -> (cutout bytes, player name) of the
    FIRST player with a usable strCutout, or (None, None). Any
    failure returns (None, None) -- the composer skips the player
    cleanly and enlarges that side's giant letters instead. A cutout
    that turns out fully opaque (not a real transparent cutout) is
    rejected and the next player is tried. Never invents a player."""
    if not team_id:
        return None, None
    try:
        data = http_get_json("%s/lookup_all_players.php?id=%s"
                             % (TSDB, team_id), timeout=60)
    except Fail as e:
        warn("Roster lookup %s failed: %s" % (team_id, e))
        return None, None
    players = data.get("player") if isinstance(data, dict) else None
    if not players:
        return None, None
    for p in players:
        p = p or {}
        url = (p.get("strCutout") or "").strip()
        if not url:
            continue
        name = (p.get("strPlayer") or "").strip()
        try:
            raw = http_get_bytes(url, timeout=30, retries=2)
        except Fail as e:
            warn("Cutout download for %s failed: %s" % (name, e))
            continue
        if not raw or len(raw) < 200:
            continue
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(raw)).convert("RGBA")
            if im.getchannel("A").getextrema()[0] >= 250:
                warn("Cutout for %s is opaque, not transparent -- "
                     "skipping" % name)
                continue
        except Exception:
            continue
        return raw, name
    return None, None


def fetch_team_cutouts(team_id, count=2):
    """lookup_all_players.php -> ([cutout bytes], [player names]) of
    the FIRST `count` players with a usable strCutout (same validation
    as fetch_team_cutout: transparent PNG only, opaque images
    rejected, next player tried). Returns ([], []) on any failure --
    the composer skips missing players cleanly (1 cutout = larger
    single player, 0 = big badge on that side). Never invents a
    player."""
    if not team_id:
        return [], []
    try:
        data = http_get_json("%s/lookup_all_players.php?id=%s"
                             % (TSDB, team_id), timeout=60)
    except Fail as e:
        warn("Roster lookup %s failed: %s" % (team_id, e))
        return [], []
    players = data.get("player") if isinstance(data, dict) else None
    if not players:
        return [], []
    raws, names = [], []
    for p in players:
        if len(raws) >= count:
            break
        p = p or {}
        url = (p.get("strCutout") or "").strip()
        if not url:
            continue
        name = (p.get("strPlayer") or "").strip()
        try:
            raw = http_get_bytes(url, timeout=30, retries=2)
        except Fail as e:
            warn("Cutout download for %s failed: %s" % (name, e))
            continue
        if not raw or len(raw) < 200:
            continue
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(raw)).convert("RGBA")
            if im.getchannel("A").getextrema()[0] >= 250:
                warn("Cutout for %s is opaque, not transparent -- "
                     "skipping" % name)
                continue
        except Exception:
            continue
        raws.append(raw)
        names.append(name)
    return raws, names


def _graphic_stadium_bg_tall():
    """Stadium photo background for the TALL Style D poster:
    stadium-bg-tall.jpg (1152x2048 portrait) next to this script, in
    the repo at .github/facebook/stadium-bg-tall.jpg next to
    fb_post.py. Bottom-aligned crop keeps the pitch (the photo shows
    mainly at the bottom, below the panels). Falls back to the old
    landscape stadium-bg.jpg (centre-cropped to portrait), then to
    None (caller falls back to a dark gradient -- the graphic NEVER
    fails for a missing file). Returns a 1080x1350 RGB image."""
    from PIL import Image
    here = os.path.dirname(os.path.abspath(__file__))
    tall = os.path.join(here, "stadium-bg-tall.jpg")
    try:
        if os.path.isfile(tall):
            im = Image.open(tall).convert("RGB")
            w, h = im.size
            # Resize to width 1080, then bottom-crop to 1350 (keeps
            # the pitch at the bottom of the frame).
            nw = GRAPHIC_TALL_W
            nh = int(round(h * nw / float(w)))
            im = im.resize((nw, nh), Image.LANCZOS)
            if nh > GRAPHIC_TALL_H:
                im = im.crop((0, nh - GRAPHIC_TALL_H, nw, nh))
            return im
        old = os.path.join(here, "stadium-bg.jpg")
        if os.path.isfile(old):
            im = Image.open(old).convert("RGB")
            w, h = im.size
            # Landscape -> portrait: centre-crop a 4:5 slice, then
            # resize to the tall canvas.
            cw = int(round(h * GRAPHIC_TALL_W / float(GRAPHIC_TALL_H)))
            left = (w - cw) // 2
            im = im.crop((left, 0, left + cw, h))
            return im.resize((GRAPHIC_TALL_W, GRAPHIC_TALL_H),
                             Image.LANCZOS)
    except Exception as e:
        warn("stadium background unreadable (%s) -- dark gradient "
             "fallback" % e)
    warn("no stadium background found next to the script -- dark "
         "gradient fallback")
    return None


def _graphic_stadium_bg():
    """Stadium photo background for style 'D': stadium-bg.jpg next to
    this script (in the repo it sits at .github/facebook/ next to
    fb_post.py, so the workflow runner has it). Centre-cropped to
    1080x1080. Returns a PIL RGB image or None (caller falls back to
    a dark gradient -- the graphic NEVER fails for a missing file)."""
    try:
        from PIL import Image
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "stadium-bg.jpg")
        if not os.path.isfile(path):
            warn("stadium-bg.jpg not found next to the script -- "
                 "dark gradient fallback")
            return None
        im = Image.open(path).convert("RGB")
        w, h = im.size
        side = min(w, h)
        left = (w - side) // 2
        im = im.crop((left, 0, left + side, side))
        return im.resize((GRAPHIC_SIZE, GRAPHIC_SIZE), Image.LANCZOS)
    except Exception as e:
        warn("stadium-bg.jpg unreadable (%s) -- dark gradient "
             "fallback" % e)
        return None


def _graphic_draw_details_c(d, cx, baseline_y, details_line, ar_font,
                            latin_font, fill, use_raqm):
    """Draw the Style C details line ('date | round | venue') centred
    on the given baseline. Arabic parts use the Arabic font; the Latin
    venue (a proper noun) and the ' | ' separators use the Latin font
    -- Noto Sans Arabic has no Latin glyphs, so a mixed line drawn in
    one font renders the venue as tofu boxes. Parts are laid out
    right-to-left (the date is rightmost, the venue leftmost)."""
    parts = [p.strip() for p in (details_line or "").split(" | ")
             if p.strip()]
    if not parts:
        return
    segs = []
    for p in parts:
        if any("a" <= ch <= "z" or "A" <= ch <= "Z" for ch in p):
            segs.append((p, latin_font, None, None))
        else:
            t, t_dir, t_lang = _graphic_ar_text(p, use_raqm)
            segs.append((t, ar_font, t_dir, t_lang))
    sep = " | "
    sep_w = d.textlength(sep, font=latin_font)
    widths = [d.textlength(t, font=f, direction=td, language=tl)
              for (t, f, td, tl) in segs]
    total = sum(widths) + sep_w * (len(segs) - 1)
    x = cx + total / 2.0  # right edge of the line (RTL flow)
    for i, (t, f, td, tl) in enumerate(segs):
        d.text((x, baseline_y), t, font=f, fill=fill, anchor="rs",
               direction=td, language=tl)
        x -= widths[i]
        if i < len(segs) - 1:
            d.text((x, baseline_y), sep, font=latin_font, fill=fill,
                   anchor="rs")
            x -= sep_w


def _graphic_compose_c(home_ar, away_ar, home_badge, away_badge,
                       home_short, away_short, league_ar, date_line,
                       out_path, workdir, home_colour, away_colour,
                       league_badge, details_line, time_short,
                       home_cutout, away_cutout):
    """Style 'C' -- 'match card' (LIGHT background, modelled on the
    reference match card Adam sent): league badge/name on top, a
    split-colour bar [badge][home name][time box][away name][badge],
    details line (weekday | round | stadium), giant team names in
    team colours behind each side, best-effort player cutouts in
    front, CineReels brand at the bottom. Any failure returns False
    (caller falls back to the text-only post). Arabic is drawn with
    PIL's native raqm shaping on the LOGICAL string (see
    _graphic_shape_ar)."""
    if not _graphic_has_deps():
        warn("Graphic deps missing (Pillow) -- text-only fallback")
        return False
    use_raqm = _graphic_has_raqm()
    if not use_raqm:
        try:
            import arabic_reshaper  # noqa: F401
            import bidi  # noqa: F401
        except Exception:
            warn("No raqm and no arabic_reshaper/python-bidi -- "
                 "text-only fallback")
            return False
    from PIL import Image, ImageDraw, ImageFont
    ar_bold = _graphic_font_path(_GRAPHIC_AR_BOLD_PATHS, workdir,
                                 download_fallback=True)
    ar_reg = _graphic_font_path(_GRAPHIC_AR_PATHS, workdir)
    ar_sans = _graphic_font_path(_GRAPHIC_AR_SANS_PATHS, workdir)
    latin_bold = _graphic_font_path(_GRAPHIC_LATIN_BOLD_PATHS, workdir)
    if not ar_bold or not latin_bold:
        warn("No Arabic/Latin font found for the graphic -- text-only "
             "fallback")
        return False
    if not ar_reg:
        ar_reg = ar_bold
    if not ar_sans:
        ar_sans = ar_reg
    try:
        W = H = GRAPHIC_SIZE
        dark = (26, 26, 26)
        deep_gold = (176, 138, 30)

        # Light background: warm off-white gradient + subtle border
        # (the card sits on Facebook's white feed, so it needs a
        # frame).
        top = (251, 249, 244)
        bot = (241, 236, 226)
        grad = Image.new("RGB", (1, H))
        for y in range(H):
            t = y / float(H - 1)
            grad.putpixel((0, y), tuple(
                int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
        img = grad.resize((W, H)).convert("RGBA")
        d = ImageDraw.Draw(img, "RGBA")
        d.rounded_rectangle([22, 22, W - 22, H - 22], radius=28,
                            outline=(196, 186, 160, 255), width=3)

        # --- header: league badge, else the Arabic league name.
        header_ok = False
        if league_badge:
            try:
                lg = Image.open(io.BytesIO(league_badge)).convert("RGBA")
                lg.thumbnail((420, 120), Image.LANCZOS)
                img.paste(lg, (W // 2 - lg.width // 2,
                               96 - lg.height // 2), lg)
                header_ok = True
            except Exception:
                header_ok = False
        if not header_ok:
            t, t_dir, t_lang = _graphic_ar_text(league_ar, use_raqm)
            f = _graphic_fit_font(d, t, ar_bold, 48, 800,
                                  direction=t_dir, language=t_lang)
            d.text((W // 2, 96), t, font=f, fill=dark, anchor="ma",
                   direction=t_dir, language=t_lang)
            d.line([(W // 2 - 90, 142), (W // 2 + 90, 142)],
                   fill=deep_gold + (220,), width=3)

        # --- bar: split team colours, badges at the ends, names +
        # 12-hour time box in the middle.
        bar_y0, bar_y1, bar_x0, bar_x1 = 195, 305, 45, 1035
        bar_cy = (bar_y0 + bar_y1) // 2
        home_band = _graphic_band_colour(home_colour, (28, 39, 51))
        away_band = _graphic_band_colour(away_colour, (35, 39, 46))
        bar = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        bd = ImageDraw.Draw(bar)
        bd.rectangle([bar_x0, bar_y0, W // 2, bar_y1], fill=home_band)
        bd.rectangle([W // 2, bar_y0, bar_x1, bar_y1], fill=away_band)
        mask = Image.new("L", (W, H), 0)
        md = ImageDraw.Draw(mask)
        md.rounded_rectangle([bar_x0, bar_y0, bar_x1, bar_y1],
                             radius=24, fill=255)
        img.paste(bar, (0, 0), mask)
        d = ImageDraw.Draw(img, "RGBA")

        # Badges at the bar ends (initials circle when missing).
        for cx, raw, name, short in (
                (115, home_badge, home_ar, home_short),
                (965, away_badge, away_ar, away_short)):
            ok = False
            if raw:
                try:
                    badge = Image.open(io.BytesIO(raw)).convert("RGBA")
                    badge.thumbnail((150, 150), Image.LANCZOS)
                    img.paste(badge,
                              (cx - badge.width // 2,
                               bar_cy - badge.height // 2), badge)
                    ok = True
                except Exception:
                    ok = False
            if not ok:
                d.ellipse([cx - 72, bar_cy - 72, cx + 72, bar_cy + 72],
                          fill=_GRAPHIC_GOLD, outline=(255, 255, 255),
                          width=3)
                init = _graphic_initials(name, short)
                f_init = _graphic_fit_font(d, init, latin_bold, 64, 120)
                d.text((cx, bar_cy), init, font=f_init, fill=(15, 15, 15),
                       anchor="mm")

        # Team names inside the bar (white on the dark band).
        for cx, name in ((325, home_ar), (755, away_ar)):
            t, f, t_dir, t_lang = _graphic_name_font(
                d, name, ar_bold, latin_bold, 46, 240, use_raqm)
            d.text((cx, bar_cy), t, font=f, fill=(255, 255, 255),
                   anchor="mm", direction=t_dir, language=t_lang)

        # 12-hour time in a white box in the middle of the bar.
        if time_short:
            bt, bt_dir, bt_lang = _graphic_ar_text(time_short, use_raqm)
            f_bt = _graphic_fit_font(d, bt, ar_bold, 40, 300,
                                     direction=bt_dir, language=bt_lang)
            _graphic_pill(d, W // 2, bar_cy, bt, f_bt, (255, 255, 255),
                          (28, 39, 51), pad_x=30, pad_y=12,
                          direction=bt_dir, language=bt_lang)

        # Details line: weekday | round | stadium (missing parts
        # already omitted by the caller -- never an empty slot).
        # Mixed Arabic + Latin venue: the Arabic font has no Latin
        # glyphs, so the line is drawn in segments (see helper).
        if details_line:
            latin_reg = _graphic_font_path(
                ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"],
                workdir) or latin_bold
            f_det_ar = ImageFont.truetype(ar_sans, 34)
            f_det_lat = ImageFont.truetype(latin_reg, 34)
            _graphic_draw_details_c(d, W // 2, 362, details_line,
                                    f_det_ar, f_det_lat, (74, 74, 72),
                                    use_raqm)

        # Giant background names (team colour, low opacity), one per
        # side, behind the players. Arabic is horizontal -- it cannot
        # stack vertically like the reference's Latin letters, so a
        # long Arabic name that shrinks too far falls back to the
        # Latin short code (TOT/FUL) as the giant text.
        giant = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(giant)
        for cx, name, short, colour, has_player in (
                (270, home_ar, home_short, home_colour, bool(home_cutout)),
                (810, away_ar, away_short, away_colour,
                 bool(away_cutout))):
            col = colour if colour else _GRAPHIC_GOLD
            max_size = 180 if has_player else 210
            # Stay inside the card border (22px inset): the halves are
            # 0..540 / 540..1080, so the text must not span them fully.
            max_w = 470 if has_player else 490
            t, f, t_dir, t_lang = _graphic_name_font(
                gd, name, ar_bold, latin_bold, max_size, max_w, use_raqm,
                min_size=40)
            if f.size < 70 and short:
                t, t_dir, t_lang = short.upper(), None, None
                f = _graphic_fit_font(gd, t, latin_bold, 260, max_w,
                                      min_size=40)
            gd.text((cx, 640), t, font=f, fill=col + (56,),
                    anchor="mm", direction=t_dir, language=t_lang)
        img = Image.alpha_composite(img, giant)
        d = ImageDraw.Draw(img, "RGBA")

        # Player cutouts in front of the giant names (best effort --
        # skipped cleanly when a team has none).
        for cx, raw in ((270, home_cutout), (810, away_cutout)):
            if not raw:
                continue
            try:
                pl = Image.open(io.BytesIO(raw)).convert("RGBA")
                pl.thumbnail((380, 580), Image.LANCZOS)
                img.paste(pl, (cx - pl.width // 2, 985 - pl.height), pl)
            except Exception:
                continue

        # Brand.
        d.line([(W // 2 - 110, 1000), (W // 2 + 110, 1000)],
               fill=deep_gold + (220,), width=3)
        f_brand = ImageFont.truetype(latin_bold, 40)
        d.text((W // 2, 1030), "CineReels", font=f_brand,
               fill=deep_gold, anchor="mm")

        img.convert("RGB").save(out_path, "PNG")
        return True
    except Exception as e:
        warn("compose_match_graphic (style C) failed: %s" % e)
        return False


def _graphic_text_shadow(d, pos, text, font, fill, anchor="ma",
                         direction=None, language=None):
    """Text over a photo: dark offset copy first, then the real fill
    (keeps white/gold text readable on a busy background)."""
    x, y = pos
    d.text((x + 2, y + 2), text, font=font, fill=(0, 0, 0, 170),
           anchor=anchor, direction=direction, language=language)
    d.text((x, y), text, font=font, fill=fill, anchor=anchor,
           direction=direction, language=language)


def _graphic_compose_d(home_ar, away_ar, home_badge, away_badge,
                       home_short, away_short, league_ar, date_line,
                       out_path, workdir, home_colour, away_colour,
                       league_badge, details_line, time_short,
                       home_cutouts, away_cutouts):
    """Style 'D' -- 'poster' (TALL 1080x1350, modelled on the
    Chelsea vs Real Madrid UCL quarter-final poster Adam sent --
    'انا عايز زي كدا بالظبط'): STADIUM PHOTO background (tall
    portrait photo), BOLD SOLID split team-colour panels (near-solid,
    sharp diagonal seam -- the photo shows mainly at the bottom),
    TWO large stacked player cutouts per team, big badges +
    stylised VS at the bottom centre over the pitch, match info in
    the centre (league badge, round, weekday/date, 12-hour time
    pill) on a dark chip so it reads on any panel colour (including
    a LIGHT white panel, e.g. Real Madrid). NO giant background team
    names in this reference -- the panels + players + badges carry
    the design. Cutouts are studio shots, not action photos -- the
    LAYOUT (two stacked, large) is what matches the reference. Any
    failure returns False (caller falls back to the text-only post).
    Arabic is drawn with PIL's native raqm shaping on the LOGICAL
    string (see _graphic_shape_ar)."""
    if not _graphic_has_deps():
        warn("Graphic deps missing (Pillow) -- text-only fallback")
        return False
    use_raqm = _graphic_has_raqm()
    if not use_raqm:
        try:
            import arabic_reshaper  # noqa: F401
            import bidi  # noqa: F401
        except Exception:
            warn("No raqm and no arabic_reshaper/python-bidi -- "
                 "text-only fallback")
            return False
    from PIL import Image, ImageDraw, ImageFont
    ar_bold = _graphic_font_path(_GRAPHIC_AR_BOLD_PATHS, workdir,
                                 download_fallback=True)
    ar_reg = _graphic_font_path(_GRAPHIC_AR_PATHS, workdir)
    ar_sans = _graphic_font_path(_GRAPHIC_AR_SANS_PATHS, workdir)
    latin_bold = _graphic_font_path(_GRAPHIC_LATIN_BOLD_PATHS, workdir)
    if not ar_bold or not latin_bold:
        warn("No Arabic/Latin font found for the graphic -- text-only "
             "fallback")
        return False
    if not ar_reg:
        ar_reg = ar_bold
    if not ar_sans:
        ar_sans = ar_reg
    try:
        W, H = GRAPHIC_TALL_W, GRAPHIC_TALL_H
        dark = (26, 26, 26)

        # --- background: TALL stadium photo (or dark gradient
        # fallback), lightly muted so the poster elements pop. The
        # photo shows mainly at the bottom (pitch), below the
        # near-solid panels.
        bg = _graphic_stadium_bg_tall()
        if bg is None:
            top = (12, 12, 14)
            bot = (28, 26, 22)
            grad = Image.new("RGB", (1, H))
            for y in range(H):
                t = y / float(H - 1)
                grad.putpixel((0, y), tuple(
                    int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
            img = grad.resize((W, H)).convert("RGBA")
        else:
            img = bg.convert("RGBA")
        shade = Image.new("RGBA", (W, H), (0, 0, 0, 40))
        img = Image.alpha_composite(img, shade)

        # --- split team-colour panels (diagonal seam), BOLD SOLID
        # (near-opaque, like the reference -- the photo shows only
        # faintly behind them); neutral slate when a team has no
        # usable colour. Panels cover the upper ~75% (down to
        # y=1010); below that the stadium photo (pitch) shows.
        # home_colour / away_colour here are the Style D panel
        # specs from build_match_graphic (light white panel when
        # the kit colour is white).
        home_panel = home_colour if home_colour else (28, 39, 51)
        away_panel = away_colour if away_colour else (35, 39, 46)
        panels = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        pd = ImageDraw.Draw(panels)
        pd.polygon([(0, 0), (640, 0), (470, 1010), (0, 1010)],
                   fill=home_panel + (235,))
        pd.polygon([(640, 0), (W, 0), (W, 1010), (470, 1010)],
                   fill=away_panel + (235,))
        img = Image.alpha_composite(img, panels)
        img = _graphic_vignette(img)
        d = ImageDraw.Draw(img, "RGBA")

        # --- league badge, top centre: on a WHITE chip so it reads
        # on any panel colour (bold blue, red, or a light white
        # panel); Arabic league name fallback on a dark chip.
        header_ok = False
        if league_badge:
            try:
                lg = Image.open(io.BytesIO(league_badge)).convert("RGBA")
                lg.thumbnail((300, 85), Image.LANCZOS)
                chip_w = lg.width + 36
                chip_h = lg.height + 24
                d.rounded_rectangle(
                    [W // 2 - chip_w // 2, 102 - chip_h // 2,
                     W // 2 + chip_w // 2, 102 + chip_h // 2],
                    radius=18, fill=(255, 255, 255, 255))
                img.paste(lg, (W // 2 - lg.width // 2,
                               102 - lg.height // 2), lg)
                header_ok = True
            except Exception:
                header_ok = False
        if not header_ok:
            t, t_dir, t_lang = _graphic_ar_text(league_ar, use_raqm)
            f = _graphic_fit_font(d, t, ar_bold, 44, 700,
                                  direction=t_dir, language=t_lang)
            tw = d.textlength(t, font=f, direction=t_dir,
                              language=t_lang)
            d.rounded_rectangle(
                [W // 2 - tw / 2 - 28, 102 - 34,
                 W // 2 + tw / 2 + 28, 102 + 34],
                radius=18, fill=(10, 10, 10, 175))
            _graphic_text_shadow(d, (W // 2, 102), t, f, _GRAPHIC_WHITE,
                                 anchor="ma", direction=t_dir,
                                 language=t_lang)

        # --- players: TWO large stacked cutouts per team (upper
        # behind, lower in front, staggered) -- the extra height of
        # the tall canvas makes them bigger than the square poster.
        # 1 cutout = larger single player; 0 = big badge in the
        # player zone.
        for side_cx, raws, name, short, raw_badge in (
                (240, home_cutouts or [], home_ar, home_short,
                 home_badge),
                (840, away_cutouts or [], away_ar, away_short,
                 away_badge)):
            cuts = [r for r in (raws or []) if r][:2]
            if len(cuts) >= 2:
                slots = ((side_cx - 25, 700, (350, 520)),
                         (side_cx + 25, 1010, (350, 520)))
                for (cx, bottom, box), raw in zip(slots, cuts):
                    try:
                        pl = Image.open(io.BytesIO(raw)).convert("RGBA")
                        pl.thumbnail(box, Image.LANCZOS)
                        img.paste(pl, (cx - pl.width // 2,
                                       bottom - pl.height), pl)
                    except Exception:
                        continue
            elif len(cuts) == 1:
                try:
                    pl = Image.open(io.BytesIO(cuts[0])).convert("RGBA")
                    pl.thumbnail((430, 640), Image.LANCZOS)
                    img.paste(pl, (side_cx - pl.width // 2,
                                   1010 - pl.height), pl)
                except Exception:
                    pass
            else:
                # No cutout on this side: big badge in the player
                # zone (initials circle when the badge is missing).
                d.ellipse([side_cx - 170, 470, side_cx + 170, 810],
                          fill=(10, 10, 10, 140),
                          outline=_GRAPHIC_GOLD, width=4)
                ok = False
                if raw_badge:
                    try:
                        badge = Image.open(
                            io.BytesIO(raw_badge)).convert("RGBA")
                        badge.thumbnail((300, 300), Image.LANCZOS)
                        img.paste(badge,
                                  (side_cx - badge.width // 2,
                                   640 - badge.height // 2), badge)
                        ok = True
                    except Exception:
                        ok = False
                if not ok:
                    d.ellipse([side_cx - 140, 500, side_cx + 140, 780],
                              fill=_GRAPHIC_GOLD)
                    init = _graphic_initials(name, short)
                    f_init = _graphic_fit_font(d, init, latin_bold, 84,
                                               220)
                    d.text((side_cx, 640), init, font=f_init,
                           fill=(15, 15, 15), anchor="mm")

        # --- match info, centre column (league badge is already at
        # the top): round + weekday/date stacked, 12-hour time in a
        # white pill -- all on a DARK chip so the white text reads on
        # ANY panel colour (bold blue/red or a light white panel).
        # details_line is "round | date" or just "date"; missing
        # parts were already omitted by the caller.
        info_lines = [p.strip() for p in (details_line or "").split(
            " | ") if p.strip()]
        pill_txt = time_short
        if not pill_txt:
            _dp, tp = _graphic_split_date(date_line)
            pill_txt = tp
        d.rounded_rectangle([370, 250, 710, 480], radius=24,
                            fill=(8, 8, 8, 175))
        line_y0 = 305 if len(info_lines) == 2 else 320
        for i, line in enumerate(info_lines):
            t, t_dir, t_lang = _graphic_ar_text(line, use_raqm)
            f = _graphic_fit_font(d, t, ar_bold, 40, 300,
                                  direction=t_dir, language=t_lang)
            _graphic_text_shadow(d, (W // 2, line_y0 + i * 56), t, f,
                                 _GRAPHIC_WHITE, anchor="ma",
                                 direction=t_dir, language=t_lang)
        if pill_txt:
            pt, pt_dir, pt_lang = _graphic_ar_text(pill_txt, use_raqm)
            f_pt = _graphic_fit_font(d, pt, ar_bold, 44, 300,
                                     direction=pt_dir, language=pt_lang)
            _graphic_pill(d, W // 2, 432 if len(info_lines) == 2 else 412,
                          pt, f_pt, (255, 255, 255), (28, 39, 51),
                          pad_x=30, pad_y=12, direction=pt_dir,
                          language=pt_lang)

        # --- big badges at the bottom centre + stylised VS between
        # them, over the pitch (dark circle backing + gold ring so
        # they read on the photo).
        for cx, raw, name, short in (
                (385, home_badge, home_ar, home_short),
                (695, away_badge, away_ar, away_short)):
            d.ellipse([cx - 125, 1025, cx + 125, 1275],
                      fill=(10, 10, 10, 150), outline=_GRAPHIC_GOLD,
                      width=4)
            ok = False
            if raw:
                try:
                    badge = Image.open(io.BytesIO(raw)).convert("RGBA")
                    badge.thumbnail((240, 240), Image.LANCZOS)
                    img.paste(badge,
                              (cx - badge.width // 2,
                               1150 - badge.height // 2), badge)
                    ok = True
                except Exception:
                    ok = False
            if not ok:
                d.ellipse([cx - 105, 1045, cx + 105, 1255],
                          fill=_GRAPHIC_GOLD)
                init = _graphic_initials(name, short)
                f_init = _graphic_fit_font(d, init, latin_bold, 80, 200)
                d.text((cx, 1150), init, font=f_init, fill=(15, 15, 15),
                       anchor="mm")
        f_vs = ImageFont.truetype(latin_bold, 80)
        _graphic_text_shadow(d, (W // 2, 1150), "VS", f_vs, _GRAPHIC_GOLD,
                             anchor="mm")

        # Brand, small at the very bottom.
        f_brand = ImageFont.truetype(latin_bold, 32)
        _graphic_text_shadow(d, (W // 2, 1318), "CineReels", f_brand,
                             _GRAPHIC_GOLD, anchor="mm")

        img.convert("RGB").save(out_path, "PNG")
        return True
    except Exception as e:
        warn("compose_match_graphic (style D) failed: %s" % e)
        return False


def fetch_team_badge(team_id):
    """lookupteam.php -> (badge bytes or None, short name or '',
    team colour RGB tuple or None, kit colour RGB tuple or None).

    The 4th value is the parsed strColour1 (the kit colour, which
    _graphic_pick_team_colour may have skipped as white/black/grey)
    -- Style D's panel spec needs it: a near-white kit means a LIGHT
    panel, as in the reference (Real Madrid white).

    Any failure returns (None, '', colour, None) -- the graphic falls
    back to the initials circle for that team (and to gold when no
    colour)."""

    if not team_id:
        return None, "", None, None
    try:
        data = http_get_json("%s/lookupteam.php?id=%s" % (TSDB, team_id),
                             timeout=30)
    except Fail as e:
        warn("Team lookup %s failed: %s" % (team_id, e))
        return None, "", None, None
    teams = data.get("teams") if isinstance(data, dict) else None
    if not teams:
        return None, "", None, None
    team = teams[0] or {}
    short = (team.get("strTeamShort") or "").strip()
    colour = _graphic_pick_team_colour(team.get("strColour1"),
                                       team.get("strColour2"),
                                       team.get("strColour3"))
    colour1 = _graphic_parse_hex(team.get("strColour1"))
    url = (team.get("strBadge") or "").strip()
    if not url:
        return None, short, colour, colour1
    try:
        raw = http_get_bytes(url, timeout=30, retries=2)
    except Fail as e:
        warn("Badge download for team %s failed: %s" % (team_id, e))
        return None, short, colour, colour1
    if not raw or len(raw) < 200:
        return None, short, colour, colour1
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        im.verify()
    except Exception:
        return None, short, colour, colour1
    return raw, short, colour, colour1


def build_match_graphic(ev, home, away, league_id, kickoff_cairo, workdir,
                        style=_GRAPHIC_STYLE_DEFAULT):
    """Fetch both badges (and team colours) and compose the graphic.
    style 'A' (stadium, default), 'B' (team colours), 'C' (match
    card) or 'D' (poster). Style C additionally fetches the league
    badge, the details line (weekday | round | stadium) and a player
    cutout per team. Style D additionally fetches the league badge,
    the details line (round | weekday) and up to TWO player cutouts
    per team. Returns the PNG path or None (caller falls back to the
    text-only post)."""
    if not _graphic_has_deps():
        return None
    home_badge, home_short, home_colour, home_colour1 = \
        fetch_team_badge(ev.get("idHomeTeam"))
    away_badge, away_short, away_colour, away_colour1 = \
        fetch_team_badge(ev.get("idAwayTeam"))
    if style == "D":
        # TALL poster panels: a near-white kit colour means a LIGHT
        # panel (Real Madrid white, as in the reference); otherwise
        # the team colour darkened until white text reads.
        home_colour = _graphic_panel_spec(home_colour1, home_colour)
        away_colour = _graphic_panel_spec(away_colour1, away_colour)
    day = "%s %d %s" % (WEEKDAYS_AR[kickoff_cairo.weekday()],
                        kickoff_cairo.day,
                        MONTHS_AR[kickoff_cairo.month - 1])
    date_line = ("%s — الساعة %s بتوقيت القاهرة"
                 % (day, _format_time_12h(kickoff_cairo)))
    league_badge = details_line = time_short = None
    home_cutout = away_cutout = None
    if style == "C":
        league_badge = fetch_league_badge(league_id)
        date_part, _tp = _graphic_split_date(date_line)
        round_ar = _graphic_round_ar(ev.get("strRound"))
        venue = (ev.get("strVenue") or "").strip()
        if venue and "stadium" not in venue.lower():
            venue = "ستاد " + venue
        parts = [p for p in (date_part, round_ar, venue) if p]
        details_line = " | ".join(parts)
        time_short = _format_time_12h_short(kickoff_cairo)
        home_cutout, home_player = fetch_team_cutout(
            ev.get("idHomeTeam"))
        away_cutout, away_player = fetch_team_cutout(
            ev.get("idAwayTeam"))
        log("Match graphic C: league badge %s | details %r | "
            "cutouts: %s / %s"
            % ("yes" if league_badge else "no", details_line,
               home_player or "-", away_player or "-"))
    home_cutouts = away_cutouts = None
    if style == "D":
        league_badge = fetch_league_badge(league_id)
        date_part, _tp = _graphic_split_date(date_line)
        round_ar = _graphic_round_ar(ev.get("strRound"))
        parts = [p for p in (round_ar, date_part) if p]
        details_line = " | ".join(parts)
        time_short = _format_time_12h_short(kickoff_cairo)
        home_cutouts, home_players = fetch_team_cutouts(
            ev.get("idHomeTeam"), 2)
        away_cutouts, away_players = fetch_team_cutouts(
            ev.get("idAwayTeam"), 2)
        log("Match graphic D: league badge %s | details %r | "
            "cutouts: %s / %s"
            % ("yes" if league_badge else "no", details_line,
               ", ".join(home_players) or "-",
               ", ".join(away_players) or "-"))
    out_path = os.path.join(workdir, "match-graphic.png")
    ok = compose_match_graphic(team_ar(home), team_ar(away),
                               home_badge, away_badge,
                               home_short, away_short,
                               LEAGUE_AR[league_id], date_line,
                               out_path, workdir, style=style,
                               home_colour=home_colour,
                               away_colour=away_colour,
                               league_badge=league_badge,
                               details_line=details_line,
                               time_short=time_short,
                               home_cutout=home_cutout,
                               away_cutout=away_cutout,
                               home_cutouts=home_cutouts,
                               away_cutouts=away_cutouts)
    if not ok:
        return None
    if not os.path.isfile(out_path) or os.path.getsize(out_path) < 1000:
        return None
    log("Match graphic ready: %s (%d bytes)"
        % (out_path, os.path.getsize(out_path)))
    return out_path


# ---------------------------------------------------------------- main

FLOWS = {
    "episode": (run_episode, "state-episodes.json"),
    "movie": (run_movie, "state-movies.json"),
    "movie2026": (run_movie2026, "state-movies-2026.json"),
    "series": (run_series, "state-series.json"),
    "match": (run_match, "state-matches.json"),
}


def main(argv):
    if len(argv) < 2 or argv[1] not in FLOWS:
        print("usage: fb_post.py <episode|movie|movie2026|series|match> "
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
