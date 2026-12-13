"""
Backend API wrapping the yt-dlp downloader logic.

Local run:
    python app.py            -> http://127.0.0.1:5000

Production (Railway / Render / Fly.io / VPS):
    gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 300

IMPORTANT: use ONE worker (--workers 1). Job progress lives in memory, so
multiple workers would not see each other's jobs.

YouTube "Sign in to confirm you're not a bot" fix - provide cookies ONE of these ways:
    1) Local PC:   set YTDLP_COOKIES_BROWSER=chrome   (or firefox, edge, brave, ...)
    2) Cookie file: put cookies.txt next to app.py, or set YTDLP_COOKIES_FILE=/path/cookies.txt
    3) Server env:  set YTDLP_COOKIES to the full text of an exported cookies.txt

Videos are saved to ./downloads.
"""

import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import uuid

import yt_dlp
from flask import Flask, jsonify, request, send_from_directory

try:
    import imageio_ffmpeg
except Exception as e:  # keep the app importable even if the package is missing
    print(f"imageio_ffmpeg import error: {e}")
    imageio_ffmpeg = None

# NOTE: Do NOT define `handler = app` or `application = app`.
app = Flask(__name__)

# ---------- Configuration ----------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

if os.environ.get("VERCEL"):
    DOWNLOAD_DIR = "/tmp/downloads"
else:
    DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")

DOWNLOAD_DIR = os.path.abspath(DOWNLOAD_DIR)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}
jobs_lock = threading.Lock()


# ---------- FFmpeg ----------

def find_ffmpeg():
    """Locate the FFmpeg executable bundled with imageio-ffmpeg."""
    if imageio_ffmpeg is None:
        return None
    try:
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as e:
        print(f"FFmpeg package error: {e}")
        return None


def check_ffmpeg(path):
    """Check whether the FFmpeg executable actually runs."""
    if not path or not os.path.isfile(path):
        return False
    try:
        result = subprocess.run(
            [path, "-version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


FFMPEG_PATH = find_ffmpeg()
FFMPEG_AVAILABLE = check_ffmpeg(FFMPEG_PATH)

print(f"FFmpeg available: {FFMPEG_AVAILABLE}")
if FFMPEG_AVAILABLE:
    print(f"FFmpeg path: {FFMPEG_PATH}")


# ---------- Cookies (fixes the YouTube bot check) ----------

NETSCAPE_HEADER = "# Netscape HTTP Cookie File"


def normalize_cookies(raw):
    """
    Convert whatever cookie text we were given into valid Netscape format.

    Handles the usual problems:
      - JSON exports (EditThisCookie / Cookie-Editor style)
      - tabs turned into spaces (happens when pasting into env var boxes)
      - literal "\\n" instead of real new lines
      - missing "# Netscape HTTP Cookie File" header
      - Windows line endings / BOM
    Returns the fixed text, or None if no cookie lines were found.
    """
    text = raw.lstrip("﻿").strip()
    if not text:
        return None

    # Env var UIs sometimes store new lines as the two characters \ and n
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n")
    text = text.replace("\\t", "\t").replace("\r\n", "\n").replace("\r", "\n")

    lines = []

    # --- JSON export ---
    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                data = data.get("cookies", [])
            for c in data:
                domain = c.get("domain", "")
                if not domain:
                    continue
                include_sub = "TRUE" if domain.startswith(".") else "FALSE"
                expiry = int(c.get("expirationDate") or c.get("expires") or 0)
                lines.append("\t".join([
                    domain,
                    include_sub,
                    c.get("path", "/"),
                    "TRUE" if c.get("secure") else "FALSE",
                    str(expiry),
                    str(c.get("name", "")),
                    str(c.get("value", "")),
                ]))
        except (ValueError, AttributeError, TypeError) as e:
            print(f"Cookies: could not parse JSON cookies: {e}")
            return None

    # --- Netscape-ish text ---
    else:
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            # "#HttpOnly_" lines are real cookies; other "#" lines are comments
            if line.startswith("#") and not line.startswith("#HttpOnly_"):
                continue
            parts = line.split("\t")
            if len(parts) != 7:
                parts = line.split(None, 6)  # tabs became spaces -> re-split
            if len(parts) != 7:
                continue
            lines.append("\t".join(p.strip() for p in parts))

    if not lines:
        return None
    return NETSCAPE_HEADER + "\n" + "\n".join(lines) + "\n"


def build_cookie_opts():
    """
    Build yt-dlp cookie options from the environment.

    The cookie data is always cleaned up and written to a private file in the
    temp directory, because yt-dlp WRITES to its cookie file and the original
    may be read-only or badly formatted.
    """
    tmp_cookie_path = os.path.join(tempfile.gettempdir(), "yt_cookies_clean.txt")

    def save(raw, source):
        fixed = normalize_cookies(raw)
        if not fixed:
            print(f"Cookies: {source} has no valid cookie lines - ignoring it")
            return None
        with open(tmp_cookie_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(fixed)
        count = fixed.count("\n") - 1
        print(f"Cookies: loaded {count} cookies from {source}")
        return {"cookiefile": tmp_cookie_path}

    # 1) Base64 of cookies.txt in an env var (safest for any hosting panel)
    b64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    if b64:
        try:
            raw = base64.b64decode(b64).decode("utf-8", errors="replace")
            opts = save(raw, "YTDLP_COOKIES_B64")
            if opts:
                return opts
        except Exception as e:
            print(f"Cookies: YTDLP_COOKIES_B64 is not valid base64: {e}")

    # 2) Full cookies.txt text in an env var
    cookie_text = os.environ.get("YTDLP_COOKIES", "")
    if cookie_text.strip():
        opts = save(cookie_text, "YTDLP_COOKIES")
        if opts:
            return opts

    # 3) A cookies file on disk
    cookie_file = os.environ.get("YTDLP_COOKIES_FILE", "").strip() or os.path.join(
        BASE_DIR, "cookies.txt"
    )
    if os.path.isfile(cookie_file):
        with open(cookie_file, "r", encoding="utf-8", errors="replace") as f:
            opts = save(f.read(), cookie_file)
        if opts:
            return opts

    # 4) Read cookies straight from a local browser (only works on your own PC)
    browser = os.environ.get("YTDLP_COOKIES_BROWSER", "").strip()
    if browser:
        print(f"Cookies: using browser '{browser}'")
        return {"cookiesfrombrowser": (browser,)}

    print("Cookies: none configured (YouTube may ask you to sign in)")
    return {}


COOKIE_OPTS = build_cookie_opts()


def base_opts():
    """Options shared by every yt-dlp call."""
    opts = {"quiet": True, "noplaylist": True, **COOKIE_OPTS}
    if FFMPEG_AVAILABLE:
        opts["ffmpeg_location"] = FFMPEG_PATH
    return opts


def friendly_error(e):
    """Turn yt-dlp's raw error into something actionable."""
    msg = str(e)
    if "confirm you" in msg and "not a bot" in msg:
        return (
            "YouTube blocked the request (bot check). Add cookies: set "
            "YTDLP_COOKIES_BROWSER, provide cookies.txt, or set YTDLP_COOKIES. "
            "Also update yt-dlp. Datacenter/VPN IPs are often blocked even with cookies."
        )
    return msg


# ---------- CORS ----------

@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    return resp


@app.route("/api/<path:_>", methods=["OPTIONS"])
def preflight(_):
    return ("", 204)


# ---------- Helpers ----------

def get_best_format(target_height, ffmpeg_available):
    if ffmpeg_available:
        return (
            f"bestvideo[height<={target_height}][ext=mp4]+bestaudio[ext=m4a]"
            f"/bestvideo[height<={target_height}]+bestaudio"
            f"/best[height<={target_height}]"
            f"/best"
        )
    return f"best[height<={target_height}][ext=mp4]/best[height<={target_height}]/best"


def list_qualities(info, ffmpeg_available):
    heights = set()

    for f in info.get("formats", []):
        height = f.get("height")
        if not height:
            continue

        # Without FFmpeg, only formats containing video and audio work.
        if ffmpeg_available or (
            f.get("acodec") not in (None, "none")
            and f.get("vcodec") not in (None, "none")
        ):
            heights.add(height)

    return [f"{h}p" for h in sorted(heights)]


# ---------- Routes ----------

@app.get("/")
def home():
    return jsonify(
        ok=True,
        message="Video Downloader API is running successfully!",
        ffmpeg=FFMPEG_AVAILABLE,
        cookies=bool(COOKIE_OPTS),
        endpoints=[
            "/api/status",
            "/api/info",
            "/api/download",
            "/api/progress/<job_id>",
            "/api/files",
        ],
    )


@app.get("/api/status")
def status():
    return jsonify(
        ok=True,
        ffmpeg=FFMPEG_AVAILABLE,
        ffmpeg_path=FFMPEG_PATH if FFMPEG_AVAILABLE else None,
        cookies=bool(COOKIE_OPTS),
        yt_dlp_version=yt_dlp.version.__version__,
        download_dir=DOWNLOAD_DIR,
    )


@app.post("/api/info")
def info():
    url = (request.get_json(silent=True) or {}).get("url", "").strip()

    if not url:
        return jsonify(error="Missing url"), 400

    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            data = ydl.extract_info(url, download=False)

        return jsonify(
            title=data.get("title", "Unknown"),
            duration=int(data.get("duration") or 0),
            thumbnail=data.get("thumbnail"),
            uploader=data.get("uploader"),
            qualities=list_qualities(data, FFMPEG_AVAILABLE),
            ffmpeg=FFMPEG_AVAILABLE,
        )

    except Exception as e:
        return jsonify(error=friendly_error(e)), 400


# ---------- Download Worker ----------

def run_download(job_id, url, quality):

    def hook(d):
        with jobs_lock:
            job = jobs.get(job_id)
            if not job:
                return

            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes", 0)

                job.update(
                    status="downloading",
                    percent=round(done / total * 100, 1) if total else 0,
                    speed=d.get("speed"),
                    eta=d.get("eta"),
                )

            elif d["status"] == "finished":
                # Video and audio download separately, so "finished" can fire
                # twice. Keep the status as processing without forcing 100%.
                job.update(status="processing")

    height = int(quality.replace("p", ""))

    opts = base_opts()
    opts.update({
        "progress_hooks": [hook],
        "outtmpl": os.path.join(DOWNLOAD_DIR, "%(title)s.%(ext)s"),
        "format": get_best_format(height, FFMPEG_AVAILABLE),
    })

    if FFMPEG_AVAILABLE:
        opts["merge_output_format"] = "mp4"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            result = ydl.extract_info(url, download=True)

            downloads = result.get("requested_downloads") or []
            path = (
                downloads[0].get("filepath")
                if downloads
                else ydl.prepare_filename(result)
            )

        with jobs_lock:
            jobs[job_id].update(
                status="done",
                percent=100,
                filename=os.path.basename(path),
            )

    except Exception as e:
        with jobs_lock:
            jobs[job_id].update(status="error", error=friendly_error(e))


# ---------- Download API ----------

@app.post("/api/download")
def download():
    body = request.get_json(silent=True) or {}

    url = body.get("url", "").strip()
    quality = body.get("quality", "")

    if not url or not re.fullmatch(r"\d+p", quality):
        return jsonify(error="url and quality (e.g. 720p) are required"), 400

    job_id = uuid.uuid4().hex

    with jobs_lock:
        jobs[job_id] = {"status": "starting", "percent": 0}

    threading.Thread(
        target=run_download,
        args=(job_id, url, quality),
        daemon=True,
    ).start()

    return jsonify(job_id=job_id)


@app.get("/api/progress/<job_id>")
def progress(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify(error="Unknown job"), 404
        return jsonify(dict(job)), 200


# ---------- Files API ----------

@app.get("/api/files")
def files():
    out = []

    for name in os.listdir(DOWNLOAD_DIR):
        path = os.path.join(DOWNLOAD_DIR, name)

        if os.path.isfile(path) and not name.endswith((".part", ".ytdl")):
            out.append({
                "name": name,
                "size": os.path.getsize(path),
                "modified": os.path.getmtime(path),
            })

    out.sort(key=lambda f: f["modified"], reverse=True)
    return jsonify(out)


@app.get("/api/files/<path:name>")
def get_file(name):
    return send_from_directory(
        DOWNLOAD_DIR,
        name,
        as_attachment=request.args.get("dl") == "1",
    )


@app.delete("/api/files/<path:name>")
def delete_file(name):
    path = os.path.abspath(os.path.join(DOWNLOAD_DIR, name))

    if (
        os.path.commonpath([DOWNLOAD_DIR, path]) != DOWNLOAD_DIR
        or not os.path.isfile(path)
    ):
        return jsonify(error="Not found"), 404

    os.remove(path)
    return jsonify(ok=True)


# ---------- Run Server (local only) ----------

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", 5000)),
        debug=False,
        threaded=True,
    )