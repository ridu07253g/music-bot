import hashlib
import os
import shutil
import tempfile
import threading
import time
from urllib.parse import quote
from flask import Flask, jsonify, request, send_file
import yt_dlp

app = Flask(__name__)

API_KEY = os.getenv("API_KEY", "").strip()
COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE", "").strip()
PROXY_URL = os.getenv("YTDLP_PROXY", "").strip()
CACHE_DIR = os.getenv("AUDIO_CACHE_DIR", "/tmp/grtc_cache")
CACHE_TTL_SEC = int(os.getenv("CACHE_TTL_SEC", "1800"))

os.makedirs(CACHE_DIR, exist_ok=True)
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

CLIENT_PROFILES = [
    ["android", "web_safari"],
    ["tv", "mweb"],
    ["ios", "web"],
]


def _get_lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        if key not in _LOCKS:
            _LOCKS[key] = threading.Lock()
        return _LOCKS[key]


def _authorized(req) -> bool:
    if not API_KEY:
        return True
    token = req.headers.get("X-API-Key", "") or req.args.get("api_key", "")
    return token == API_KEY


def _cleanup_old_cache() -> None:
    now = time.time()
    try:
        for name in os.listdir(CACHE_DIR):
            path = os.path.join(CACHE_DIR, name)
            if os.path.isfile(path) and (now - os.path.getmtime(path)) > CACHE_TTL_SEC:
                os.remove(path)
    except OSError:
        pass


def _ydl_opts(clients: list[str], extra: dict | None = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 20,
        "format": "bestaudio[abr<=128]/bestaudio[ext=m4a]/bestaudio/best",
        "extractor_args": {"youtube": {"player_client": clients}},
    }
    if PROXY_URL:
        opts["proxy"] = PROXY_URL
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    if extra:
        opts.update(extra)
    return opts


def _extract_with_fallback(target: str, download: bool, out_tmpl: str | None = None):
    last_err = None
    for clients in CLIENT_PROFILES:
        extra = {"extract_flat": False, "skip_download": True} if not download else {
            "outtmpl": out_tmpl,
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "96",
            }],
        }
        try:
            with yt_dlp.YoutubeDL(_ydl_opts(clients, extra)) as ydl:
                return ydl.extract_info(target, download=download)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(str(last_err) if last_err else "extraction failed")


@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.get("/search")
def search():
    if not _authorized(request):
        return jsonify({"error": "unauthorized"}), 401

    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"error": "missing q"}), 400

    limit = max(1, min(int(request.args.get("limit", 5)), 5))
    target = q if q.startswith("http") else f"ytsearch{limit}:{q}"

    try:
        info = _extract_with_fallback(target, download=False)
    except Exception as exc:
        return jsonify({"error": str(exc), "results": []}), 502

    entries = info.get("entries") if isinstance(info, dict) and "entries" in info else [info]
    base_url = request.host_url.rstrip("/")
    key_q = f"&api_key={quote(API_KEY)}" if API_KEY else ""
    results = []

    for item in entries or []:
        if not item:
            continue
        vid = item.get("id") or item.get("webpage_url") or ""
        if not vid:
            continue
        results.append({
            "id": vid,
            "title": item.get("title") or "Unknown",
            "duration": item.get("duration") or 0,
            "stream_url": f"{base_url}/stream?id={quote(str(vid))}{key_q}",
        })
        if len(results) >= limit:
            break

    return jsonify({"query": q, "results": results})


@app.get("/stream")
def stream():
    if not _authorized(request):
        return jsonify({"error": "unauthorized"}), 401

    vid = (request.args.get("id") or "").strip()
    if not vid:
        return jsonify({"error": "missing id"}), 400

    _cleanup_old_cache()
    cache_key = hashlib.sha256(vid.encode("utf-8")).hexdigest()[:16]
    cached_mp3 = os.path.join(CACHE_DIR, f"{cache_key}.mp3")
    lock = _get_lock(cache_key)

    with lock:
        if not os.path.isfile(cached_mp3) or os.path.getsize(cached_mp3) < 1024:
            url = vid if vid.startswith("http") else f"https://www.youtube.com/watch?v={vid}"
            tmp_dir = tempfile.mkdtemp(prefix="dl_")
            out_tmpl = os.path.join(tmp_dir, "%(id)s.%(ext)s")
            try:
                _extract_with_fallback(url, download=True, out_tmpl=out_tmpl)
                produced = [
                    os.path.join(tmp_dir, f)
                    for f in os.listdir(tmp_dir)
                    if f.lower().endswith(".mp3")
                ]
                if not produced:
                    return jsonify({"error": "mp3 not generated"}), 502
                shutil.move(produced[0], cached_mp3)
            except Exception as exc:
                return jsonify({"error": str(exc)}), 502
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    return send_file(
        cached_mp3,
        mimetype="audio/mpeg",
        as_attachment=False,
        download_name=f"{cache_key}.mp3",
        conditional=True,
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
