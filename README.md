# Video Downloader (UI + API)

Two separate pieces:

- `app.py`: backend (Flask + yt-dlp). Saves videos to `./downloads` on the machine running it.
- `index.html`: standalone frontend. No build step; talks to the backend over HTTP.

## Run

```bash
pip install flask yt-dlp
python app.py
```

Then open `index.html` in your browser (double-click it, or serve it with `python -m http.server 8000`).
If the backend runs elsewhere, change the "Backend" URL at the top of the page.

FFmpeg is optional but recommended (needed for 1080p+ and audio/video merging).

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | Health check, FFmpeg status, download folder |
| POST | `/api/info` `{url}` | Title, duration, thumbnail, available qualities |
| POST | `/api/download` `{url, quality}` | Start download, returns `job_id` |
| GET | `/api/progress/<job_id>` | Percent, speed, ETA, final filename |
| GET | `/api/files` | List downloaded files |
| GET | `/api/files/<name>` | Stream file (`?dl=1` to force download) |
| DELETE | `/api/files/<name>` | Delete a file |

The server binds to `127.0.0.1` only. Don't expose it publicly without adding authentication.
