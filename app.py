"""
Backend API wrapping the yt-dlp downloader logic, for TikTok videos.

Local run:
    python app.py            -> http://127.0.0.1:5000

Production (Railway / Render / Fly.io / VPS):
    gunicorn app:app --bind 0.0.0.0:$PORT --threads 4 --timeout 300

Videos are saved to ./downloads (or /tmp/downloads on Vercel).
"""

import os
import re
import subprocess
import threading
import uuid
from urllib.parse import parse_qs, urlparse

import yt_dlp
from flask import Flask, jsonify, request, send_from_directory

try:
    import imageio_ffmpeg
except Exception as e:  # keep the app importable even if the package is missing
    print(f"imageio_ffmpeg import error: {e}")
    imageio_ffmpeg = None

# NOTE: Do NOT define `handler = app` or `application = app`.
# Vercel treats a variable named `handler` as an http.server handler class,
# which crashes a Flask app with FUNCTION_INVOCATION_FAILED.
app = Flask(__name__)

# ---------- Configuration ----------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

if os.environ.get("VERCEL"):
    DOWNLOAD_DIR = "/tmp/downloads"
else:
    DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")

DOWNLOAD_DIR = os.path.abspath(DOWNLOAD_DIR)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# Only these hosts (and their subdomains, e.g. www., vm., vt.) are accepted.
ALLOWED_HOSTS = ("tiktok.com", "douyin.com")

# Optional: path to a Netscape-format cookies.txt. Douyin often refuses
# requests without fresh browser cookies.
COOKIES_FILE = os.environ.get("COOKIES_FILE")

# TikTok titles are long captions full of hashtags/emojis, so name files by
# uploader + video id instead, and force filesystem-safe characters.
OUTPUT_TEMPLATE = os.path.join(DOWNLOAD_DIR, "%(uploader|tiktok).40s_%(id)s.%(ext)s")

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

def normalize_tiktok_url(raw):
    """
    Pull a TikTok URL out of whatever the user pasted (share text, missing
    https://, trailing punctuation). Returns a clean URL, or None if invalid.
    """
    raw = (raw or "").strip()

    match = re.search(
        r"(?:https?://)?(?:[a-z0-9-]+\.)*(?:tiktok|douyin)\.com/[^\s]*",
        raw,
        flags=re.IGNORECASE,
    )
    if not match:
        return None

    url = match.group(0).rstrip(".,;)\"'")
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url

    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None

    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        return None

    # Douyin feed/modal links (e.g. /jingxuan/acg?modal_id=123) -> /video/123
    if host.endswith("douyin.com"):
        modal_id = parse_qs(parsed.query).get("modal_id", [None])[0]
        if modal_id and modal_id.isdigit():
            return f"https://www.douyin.com/video/{modal_id}"

    return url


def get_best_format(quality):
    """
    TikTok serves combined audio+video MP4 files (H.264 and sometimes H.265),
    so no merging is needed. Prefer H.264 for the widest player compatibility.
    """
    if quality == "best":
        return "best[vcodec^=h264]/best[ext=mp4]/best"

    h = int(quality.replace("p", ""))
    return (
        f"best[height<={h}][vcodec^=h264]"
        f"/best[height<={h}][ext=mp4]"
        f"/best[height<={h}]"
        f"/best"
    )


def list_qualities(info):
    heights = set()

    for f in info.get("formats", []):
        height = f.get("height")
        has_video = f.get("vcodec") not in (None, "none")
        if height and has_video:
            heights.add(height)

    qualities = [f"{h}p" for h in sorted(heights)]
    # Some TikTok posts (e.g. photo slideshows / odd formats) expose no height.
    return qualities or ["best"]


# ---------- Routes ----------

@app.get("/")
def home():
    return jsonify(
        ok=True,
        message="TikTok Downloader API is running successfully!",
        ffmpeg=FFMPEG_AVAILABLE,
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
        download_dir=DOWNLOAD_DIR,
    )


@app.post("/api/info")
def info():
    raw = (request.get_json(silent=True) or {}).get("url", "")

    if not raw.strip():
        return jsonify(error="Missing url"), 400
    url = normalize_tiktok_url(raw)
    if not url:
        return jsonify(error="Please provide a valid TikTok video link"), 400

    opts = {"quiet": True, "noplaylist": True}
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    if FFMPEG_AVAILABLE:
        opts["ffmpeg_location"] = FFMPEG_PATH

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)

        return jsonify(
            title=data.get("title") or data.get("description") or "TikTok video",
            duration=int(data.get("duration") or 0),
            thumbnail=data.get("thumbnail"),
            uploader=data.get("uploader") or data.get("creator"),
            qualities=list_qualities(data),
            ffmpeg=FFMPEG_AVAILABLE,
        )

    except Exception as e:
        return jsonify(error=str(e)), 400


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
                job.update(status="processing", percent=100)

    opts = {
        "progress_hooks": [hook],
        "outtmpl": OUTPUT_TEMPLATE,
        "format": get_best_format(quality),
        "noplaylist": True,
        "quiet": True,
        "restrictfilenames": True,
    }

    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE

    if FFMPEG_AVAILABLE:
        opts.update({
            "ffmpeg_location": FFMPEG_PATH,
            "merge_output_format": "mp4",
        })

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
            jobs[job_id].update(status="error", error=str(e))


# ---------- Download API ----------

@app.post("/api/download")
def download():
    body = request.get_json(silent=True) or {}

    url = normalize_tiktok_url(body.get("url", ""))
    quality = body.get("quality", "")

    if not re.fullmatch(r"\d+p|best", quality):
        return jsonify(error="quality (e.g. 720p or best) is required"), 400
    if not url:
        return jsonify(error="Please provide a valid TikTok video link"), 400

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
        return jsonify(job), 200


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
