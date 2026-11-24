"""
Backend API wrapping the yt-dlp downloader logic.
Run:  python app.py   (listens on http://127.0.0.1:5000)
Videos are saved to ./downloads on the machine running this server.
"""
import os
import subprocess
import threading
import uuid

import yt_dlp
from flask import Flask, jsonify, request, send_from_directory

DOWNLOAD_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "downloads"))
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

app = Flask(__name__)
jobs = {}  # job_id -> progress dict
jobs_lock = threading.Lock()


# ---------- CORS (so a separately hosted UI can call this API) ----------
@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    return resp


@app.route("/api/<path:_>", methods=["OPTIONS"])
def preflight(_):
    return ("", 204)


# ---------- helpers from the original script ----------
def check_ffmpeg():
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True)
        return True
    except FileNotFoundError:
        return False


def get_best_format(target_height, ffmpeg_available):
    if ffmpeg_available:
        return (
            f"bestvideo[height<={target_height}][ext=mp4]+bestaudio[ext=m4a]"
            f"/best[height<={target_height}][ext=mp4]/best"
        )
    return f"best[height<={target_height}][ext=mp4]/best[ext=mp4]/best"


def list_qualities(info, ffmpeg_available):
    heights = set()
    for f in info.get("formats", []):
        h = f.get("height")
        if not h:
            continue
        # Without FFmpeg only formats containing both video and audio work
        if ffmpeg_available or (f.get("acodec") not in (None, "none") and f.get("vcodec") not in (None, "none")):
            heights.add(h)
    return [f"{h}p" for h in sorted(heights)]


# ---------- routes ----------
@app.get("/api/status")
def status():
    return jsonify(ok=True, ffmpeg=check_ffmpeg(), download_dir=DOWNLOAD_DIR)


@app.post("/api/info")
def info():
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if not url:
        return jsonify(error="Missing url"), 400
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "noplaylist": True}) as ydl:
            data = ydl.extract_info(url, download=False)
        ff = check_ffmpeg()
        return jsonify(
            title=data.get("title", "Unknown"),
            duration=int(data.get("duration") or 0),
            thumbnail=data.get("thumbnail"),
            uploader=data.get("uploader"),
            qualities=list_qualities(data, ff),
            ffmpeg=ff,
        )
    except Exception as e:
        return jsonify(error=str(e)), 400


def run_download(job_id, url, quality):
    def hook(d):
        with jobs_lock:
            job = jobs[job_id]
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

    ff = check_ffmpeg()
    height = int(quality.replace("p", ""))
    opts = {
        "progress_hooks": [hook],
        "outtmpl": os.path.join(DOWNLOAD_DIR, "%(title)s.%(ext)s"),
        "format": get_best_format(height, ff),
        "noplaylist": True,
        "quiet": True,
    }
    if ff:
        opts["merge_output_format"] = "mp4"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            rd = info.get("requested_downloads") or []
            path = rd[0].get("filepath") if rd else ydl.prepare_filename(info)
        with jobs_lock:
            jobs[job_id].update(status="done", percent=100, filename=os.path.basename(path))
    except Exception as e:
        with jobs_lock:
            jobs[job_id].update(status="error", error=str(e))


@app.post("/api/download")
def download():
    body = request.get_json(silent=True) or {}
    url, quality = body.get("url", "").strip(), body.get("quality", "")
    if not url or not quality.endswith("p"):
        return jsonify(error="url and quality (e.g. 720p) are required"), 400
    job_id = uuid.uuid4().hex
    with jobs_lock:
        jobs[job_id] = {"status": "starting", "percent": 0}
    threading.Thread(target=run_download, args=(job_id, url, quality), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/progress/<job_id>")
def progress(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        return (jsonify(job), 200) if job else (jsonify(error="Unknown job"), 404)


@app.get("/api/files")
def files():
    out = []
    for name in os.listdir(DOWNLOAD_DIR):
        p = os.path.join(DOWNLOAD_DIR, name)
        if os.path.isfile(p) and not name.endswith((".part", ".ytdl")):
            out.append({"name": name, "size": os.path.getsize(p), "modified": os.path.getmtime(p)})
    out.sort(key=lambda f: f["modified"], reverse=True)
    return jsonify(out)


@app.get("/api/files/<path:name>")
def get_file(name):
    return send_from_directory(DOWNLOAD_DIR, name, as_attachment=request.args.get("dl") == "1")


@app.delete("/api/files/<path:name>")
def delete_file(name):
    p = os.path.abspath(os.path.join(DOWNLOAD_DIR, name))
    if os.path.dirname(p) != DOWNLOAD_DIR or not os.path.isfile(p):
        return jsonify(error="Not found"), 404
    os.remove(p)
    return jsonify(ok=True)


if __name__ == "__main__":
    # Bound to localhost only: this API can write files to your disk.
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
