from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel
from collections import OrderedDict
import os
import re
import secrets
import time
import asyncio
import json
import YouTubeMusicAPI
import yt_dlp
from ytmusicapi import YTMusic
import download as download_module
from download import download_audio_from_url
from fuzzy_search import rank_suggestions
from recommendation_engine import RecommendationEngine
from thumbs import pick_thumbnail
from lyrics import lookup_lyrics
import hls
import party
from security import (
    MAX_SONG_NAME_LEN,
    SecurityHeadersMiddleware,
    allowed_hosts,
    attach_session_if_needed,
    cors_origins,
    ensure_session,
    enforce_rate_limit,
    is_valid_video_id,
    issue_session_token,
    require_media_access,
    session_from_request,
    rewrite_m3u8,
    sanitize_song_name,
    session_from_websocket,
    set_session_cookie,
    signed_hls_master_path,
    signed_stream_path,
)

_DEBUG = os.environ.get("ZIZO_DEBUG", "").lower() in ("1", "true", "yes")
app = FastAPI(
    docs_url="/docs" if _DEBUG else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _DEBUG else None,
)

if not hls.ffmpeg_available():
    print("WARNING: ffmpeg not found, adaptive HLS streaming disabled, falling back to direct streams")
rec_engine = RecommendationEngine()
ytmusic = YTMusic()

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts())
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)

SONGS_DIR = "./songs"
MAPPING_FILE = "song_mappings.json"
os.makedirs(SONGS_DIR, exist_ok=True)

SUGGESTION_CACHE_TTL = 600
SUGGESTION_CACHE_MAX = 256
PREFETCH_SCORE_THRESHOLD = 0.85

_suggestion_cache = OrderedDict()
_prefetching = set()

_last_resolve_error = None


def record_resolve_error(song_name, error):
    global _last_resolve_error
    _last_resolve_error = {
        "song": song_name,
        "error": f"{type(error).__name__}: {error}",
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    print(f"Resolve failed for '{song_name}': {error}")


class PrefetchRequest(BaseModel):
    video_id: str
    query: str = ""

def load_mappings():
    if os.path.exists(MAPPING_FILE):
        try:
            with open(MAPPING_FILE, "r") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"Failed to load mappings: {e}")
            return {}
    return {}

def save_mapping(song_name, filename):
    mappings = load_mappings()
    mappings[song_name] = filename
    with open(MAPPING_FILE, "w") as f:
        json.dump(mappings, f, indent=2)

async def update_profile_async(song_name, user_id):
    print(f"Starting async profile update for {song_name}, user: {user_id}")
    try:
        loop = asyncio.get_running_loop()
        results = await loop.run_in_executor(None, lambda: ytmusic.search(song_name, filter='songs', limit=1))
        if results:
            metadata = results[0]
            print(f"Found metadata for {song_name}, updating profile...")
            rec_engine.update_profile(metadata, user_id)
        else:
            print(f"No metadata found for {song_name}")
    except Exception as e:
        print(f"Error updating profile async: {e}")

_song_locks = {}
PREWARM_COUNT = 1
SONG_ID_PATTERN = re.compile(r"^[0-9a-f]{16}$")
VARIANT_PATTERN = re.compile(r"^v\d{2,3}$")
SEGMENT_PATTERN = re.compile(r"^(seg\d{4}\.(ts|m4s)|init\.mp4|playlist\.m3u8)$")
STREAM_MIME = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".webm": "audio/webm",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
}


def _lock_for(song_name):
    lock = _song_locks.get(song_name)
    if lock is None:
        lock = asyncio.Lock()
        _song_locks[song_name] = lock
    return lock


async def get_song_path(song_name: str, user_id: str = None, priority: bool = True):
    async with _lock_for(song_name):
        return await _get_song_path(song_name, user_id, priority)


async def _get_song_path(song_name: str, user_id: str = None, priority: bool = True):
    song_name = sanitize_song_name(song_name)
    mappings = load_mappings()
    if song_name in mappings:
        mapped_file = mappings[song_name]
        full_path = os.path.join(SONGS_DIR, os.path.basename(mapped_file))
        if os.path.exists(full_path):
            if user_id:
                asyncio.create_task(update_profile_async(song_name, user_id))
            return full_path

    safe_song_name = song_name.replace("/", "_").replace("\\", "_")
    existing_files = os.listdir(SONGS_DIR)
    target_file = None
    
    query_tokens = safe_song_name.lower().split()
    ignored_words = {"by", "official", "video", "lyrics", "audio", "ft", "feat", "prod"}
    filtered_tokens = [t for t in query_tokens if t not in ignored_words]
    
    if not filtered_tokens:
        filtered_tokens = query_tokens
    
    for file in existing_files:
        file_lower = file.lower()
        if all(token in file_lower for token in filtered_tokens):
            target_file = os.path.join(SONGS_DIR, file)
            save_mapping(song_name, file)
            if user_id:
                asyncio.create_task(update_profile_async(song_name, user_id))
            return target_file

    if not target_file:
        print(f"Song '{song_name}' not found locally. Searching and downloading...")
        try:
            loop = asyncio.get_event_loop()
            results = await loop.run_in_executor(None, YouTubeMusicAPI.search, song_name)
            if results and 'url' in results:
                url = results['url']
                result = await loop.run_in_executor(
                    None,
                    download_audio_from_url,
                    url,
                    SONGS_DIR,
                    "%(title)s.%(ext)s",
                    priority,
                )
                target_file, info = result
                
                if user_id:
                    rec_engine.update_profile(info, user_id)
                
                if target_file:
                    save_mapping(song_name, os.path.basename(target_file))
            else:
                return None
        except Exception as e:
            print(f"Error downloading: {e}")
            raise RuntimeError(f"Download failed for '{song_name}': {e}") from e
            
    return target_file

def suggestion_cache_get(key):
    entry = _suggestion_cache.get(key)
    if not entry:
        return None
    timestamp, payload = entry
    if time.time() - timestamp > SUGGESTION_CACHE_TTL:
        _suggestion_cache.pop(key, None)
        return None
    _suggestion_cache.move_to_end(key)
    return payload

def suggestion_cache_put(key, payload):
    _suggestion_cache[key] = (time.time(), payload)
    _suggestion_cache.move_to_end(key)
    while len(_suggestion_cache) > SUGGESTION_CACHE_MAX:
        _suggestion_cache.popitem(last=False)

def search_songs(query, limit):
    return ytmusic.search(query, filter="songs", limit=limit)

def fetch_suggestion_texts(query):
    try:
        return [text for text in ytmusic.get_search_suggestions(query) if isinstance(text, str)]
    except Exception as e:
        print(f"Suggestion texts failed: {e}")
        return []

def is_cached(key):
    if not key:
        return False
    mappings = load_mappings()
    if key not in mappings:
        return False
    return os.path.exists(os.path.join(SONGS_DIR, os.path.basename(mappings[key])))

async def prefetch_audio(video_id, play_key):
    if not is_valid_video_id(video_id):
        print("Rejected invalid video_id")
        return
    if video_id in _prefetching:
        return
    _prefetching.add(video_id)
    print(f"Prefetching audio for {video_id}")
    try:
        url = f"https://www.youtube.com/watch?v={video_id}"
        loop = asyncio.get_running_loop()
        target_file, info = await loop.run_in_executor(
            None, download_audio_from_url, url, SONGS_DIR, "%(title)s.%(ext)s", False
        )
        if target_file:
            filename = os.path.basename(target_file)
            save_mapping(video_id, filename)
            if play_key:
                save_mapping(play_key, filename)
            print(f"Prefetch complete: {filename}")
            if hls.ffmpeg_available():
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, hls.build_hls, target_file, False)
    except Exception as e:
        record_resolve_error(play_key or video_id, e)
    finally:
        _prefetching.discard(video_id)

def maybe_prefetch_top(suggestions):
    if not suggestions:
        return
    top = suggestions[0]
    if top["score"] <= PREFETCH_SCORE_THRESHOLD:
        return
    play_key = f"{top['title']} {top['artist']}".strip()
    if is_cached(top["id"]) or is_cached(play_key):
        return
    asyncio.create_task(prefetch_audio(top["id"], play_key))

@app.post("/session")
async def create_session(request: Request, client: str = ""):
    enforce_rate_limit(request, "session", 20, 60)
    user_id, token = ensure_session(request)
    if token is None:
        token = issue_session_token(user_id)
    payload = {"ok": True, "user_id": user_id}
    if client == "native":
        payload["token"] = token
    response = JSONResponse(payload)
    set_session_cookie(response, token, request)
    return response


@app.get("/search/suggestions")
async def search_suggestions(request: Request, q: str, limit: int = 5):
    enforce_rate_limit(request, "search", 30, 60)
    user_id, token = ensure_session(request)
    query = q.strip()
    limit = max(1, min(limit, 10))
    if len(query) > MAX_SONG_NAME_LEN:
        raise HTTPException(status_code=400, detail="Query too long")
    if len(query) < 2:
        return attach_session_if_needed(JSONResponse({"query": q, "suggestions": []}), request, token)

    cache_key = f"{query.lower()}:{limit}"
    cached = suggestion_cache_get(cache_key)
    if cached:
        maybe_prefetch_top(cached["suggestions"])
        return attach_session_if_needed(JSONResponse(cached), request, token)

    loop = asyncio.get_running_loop()
    results, texts = await asyncio.gather(
        loop.run_in_executor(None, search_songs, query, limit),
        loop.run_in_executor(None, fetch_suggestion_texts, query),
        return_exceptions=True,
    )
    if isinstance(results, Exception):
        print(f"Search failed: {results}")
        results = []
    if isinstance(texts, Exception):
        texts = []

    suggestions = rank_suggestions(query, results, texts, limit)

    top_score = suggestions[0]["score"] if suggestions else 0.0
    if texts and (len(suggestions) < limit or top_score < 0.6):
        corrected = texts[0].strip()
        if corrected and corrected.lower() != query.lower():
            try:
                extra = await loop.run_in_executor(None, search_songs, corrected, limit)
                suggestions = rank_suggestions(query, list(results) + list(extra), texts, limit)
            except Exception as e:
                print(f"Corrected search failed: {e}")

    payload = {"query": q, "suggestions": suggestions}
    suggestion_cache_put(cache_key, payload)
    maybe_prefetch_top(suggestions)
    return attach_session_if_needed(JSONResponse(payload), request, token)

@app.post("/cache/prefetch")
async def cache_prefetch(request: Request, body: PrefetchRequest):
    enforce_rate_limit(request, "prefetch", 10, 60)
    user_id, token = ensure_session(request)
    video_id = body.video_id.strip()
    if not is_valid_video_id(video_id):
        raise HTTPException(status_code=400, detail="Invalid video_id")

    play_key = body.query.strip()[:MAX_SONG_NAME_LEN]
    if is_cached(video_id) or is_cached(play_key):
        return attach_session_if_needed(
            JSONResponse({"status": "cached", "video_id": video_id}), request, token
        )
    if video_id in _prefetching:
        return attach_session_if_needed(
            JSONResponse({"status": "downloading", "video_id": video_id}), request, token
        )

    asyncio.create_task(prefetch_audio(video_id, play_key))
    return attach_session_if_needed(
        JSONResponse({"status": "started", "video_id": video_id}), request, token
    )

async def prewarm_song(song_name: str):
    try:
        target_file = await get_song_path(song_name, priority=False)
        if target_file and os.path.exists(target_file) and hls.ffmpeg_available():
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, hls.build_hls, target_file, False)
    except Exception as e:
        record_resolve_error(song_name, e)


@app.get("/recommend")
async def recommend_songs(request: Request, limit: int = 12):
    enforce_rate_limit(request, "recommend", 10, 60)
    user_id, token = ensure_session(request)
    limit = max(1, min(int(limit), 50))
    recommendations = rec_engine.get_recommendations(user_id, limit=limit)

    for rec in recommendations[:PREWARM_COUNT]:
        query = rec.get("query") if isinstance(rec, dict) else None
        if query and len(query) < 80:
            asyncio.create_task(prewarm_song(query))

    return attach_session_if_needed(
        JSONResponse({"user_id": user_id, "recommendations": recommendations}),
        request,
        token,
    )

def fetch_track_info(song_name: str):
    """Blocking metadata lookup for a song name. Shared by /info and party mode."""
    payload = {"title": song_name, "artist": "Unknown", "thumbnail": ""}
    try:
        results = ytmusic.search(song_name, filter='songs', limit=1)
        if results:
            track = results[0]
            thumbnail_url = pick_thumbnail(track.get('thumbnails', []))
            artists = track.get('artists', [])
            artist_name = artists[0]['name'] if artists else ""
            duration = track.get('duration_seconds') or 0
            payload = {
                "title": track.get('title'),
                "artist": artist_name,
                "thumbnail": thumbnail_url,
                "duration": duration
            }
    except Exception as e:
        print(f"Error fetching info: {e}")
    return payload


@app.get("/info/{song_name}")
async def get_song_info(request: Request, song_name: str):
    enforce_rate_limit(request, "info", 30, 60)
    user_id, token = ensure_session(request)
    song_name = sanitize_song_name(song_name)
    payload = {"title": song_name, "artist": "Unknown", "thumbnail": ""}
    try:
        payload = fetch_track_info(song_name)
    except Exception as e:
        print(f"Error fetching info: {e}")
    return attach_session_if_needed(JSONResponse(payload), request, token)

@app.get("/lyrics")
async def get_track_lyrics(
    request: Request,
    title: str = "",
    artist: str = "",
    q: str = "",
    duration: float = 0,
):
    enforce_rate_limit(request, "lyrics", 20, 60)
    user_id, token = ensure_session(request)
    title = title.strip()[:MAX_SONG_NAME_LEN]
    artist = artist.strip()[:MAX_SONG_NAME_LEN]
    q = q.strip()[:MAX_SONG_NAME_LEN]
    if not title and not q:
        raise HTTPException(status_code=400, detail="title or q is required")

    loop = asyncio.get_running_loop()
    payload = await loop.run_in_executor(
        None,
        lookup_lyrics,
        title,
        artist,
        duration,
        q,
        ytmusic,
    )
    return attach_session_if_needed(JSONResponse(payload), request, token)

@app.websocket("/ws/stream/{song_name}")
async def websocket_endpoint(websocket: WebSocket, song_name: str):
    if not session_from_websocket(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        target_file = await get_song_path(song_name)
        if target_file and os.path.exists(target_file):
            chunk_size = 4096 * 4
            with open(target_file, "rb") as f:
                while True:
                    data = f.read(chunk_size)
                    if not data:
                        break
                    await websocket.send_bytes(data)
                    await asyncio.sleep(0.01)
            await websocket.close()
        else:
            await websocket.close(code=1000, reason="Song not found")
    except Exception as e:
        print(f"WebSocket error: {e}")

@app.get("/play/{song_name}")
async def play_song(request: Request, song_name: str):
    enforce_rate_limit(request, "play", 20, 60)
    user_id, token = ensure_session(request)
    song_name = sanitize_song_name(song_name)
    try:
        target_file = await get_song_path(song_name, user_id)
    except RuntimeError as e:
        record_resolve_error(song_name, e)
        # 503, not 502: Cloudflare replaces an origin 502 with its own error page,
        # which drops the CORS headers and the detail, so the browser reports a
        # misleading CORS failure instead of the real reason.
        raise HTTPException(status_code=503, detail=str(e)) from e

    if not target_file or not os.path.exists(target_file):
        raise HTTPException(status_code=404, detail="Song not found")

    if hls.ffmpeg_available():
        try:
            loop = asyncio.get_running_loop()
            song_id = await loop.run_in_executor(None, hls.build_hls, target_file, True)
            payload = {"type": "hls", "url": signed_hls_master_path(song_id)}
            return attach_session_if_needed(JSONResponse(payload), request, token)
        except Exception as e:
            print(f"HLS transcode failed, falling back to direct stream: {e}")

    payload = {"type": "default", "url": signed_stream_path(song_name)}
    return attach_session_if_needed(JSONResponse(payload), request, token)


def _hls_cache_headers(filename: str):
    if filename.endswith(".m3u8"):
        return {"Cache-Control": "public, max-age=15"}
    return {"Cache-Control": "public, max-age=31536000, immutable"}


@app.get("/hls/{song_id}/master.m3u8")
async def hls_master(request: Request, song_id: str):
    if not SONG_ID_PATTERN.match(song_id):
        raise HTTPException(status_code=404, detail="Not found")
    require_media_access(request, f"hls:{song_id}")

    path = hls.hls_path(song_id, "master.m3u8")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Not found")

    with open(path, "r", encoding="utf-8") as handle:
        body = handle.read()
    exp = request.query_params.get("exp")
    sig = request.query_params.get("sig")
    if exp and sig:
        body = rewrite_m3u8(body, exp, sig)
    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers=_hls_cache_headers("master.m3u8"),
    )


@app.get("/hls/{song_id}/{variant}/{filename}")
async def hls_media(request: Request, song_id: str, variant: str, filename: str):
    if not (SONG_ID_PATTERN.match(song_id) and VARIANT_PATTERN.match(variant) and SEGMENT_PATTERN.match(filename)):
        raise HTTPException(status_code=404, detail="Not found")
    require_media_access(request, f"hls:{song_id}")

    path = hls.hls_path(song_id, variant, filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Not found")

    if filename.endswith(".m3u8"):
        with open(path, "r", encoding="utf-8") as handle:
            body = handle.read()
        exp = request.query_params.get("exp")
        sig = request.query_params.get("sig")
        if exp and sig:
            body = rewrite_m3u8(body, exp, sig)
        return Response(
            content=body,
            media_type="application/vnd.apple.mpegurl",
            headers=_hls_cache_headers(filename),
        )

    if filename.endswith(".m4s") or filename.endswith(".mp4"):
        media_type = "audio/mp4"
    else:
        media_type = "video/mp2t"
    return FileResponse(path, media_type=media_type, headers=_hls_cache_headers(filename))


@app.get("/stream/{song_name}")
async def stream_song(request: Request, song_name: str):
    enforce_rate_limit(request, "stream", 20, 60)
    song_name = sanitize_song_name(song_name)
    require_media_access(request, f"stream:{song_name}")
    user_id = session_from_request(request)
    try:
        target_file = await get_song_path(song_name, user_id)
    except RuntimeError as e:
        record_resolve_error(song_name, e)
        raise HTTPException(status_code=503, detail=str(e)) from e
    if target_file and os.path.exists(target_file):
        ext = os.path.splitext(target_file)[1].lower()
        media_type = STREAM_MIME.get(ext, "application/octet-stream")
        return FileResponse(target_file, media_type=media_type)
    raise HTTPException(status_code=404, detail="File not found")

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    small = os.path.join(os.path.dirname(os.path.abspath(__file__)), "favicon-16.png")
    large = os.path.join(os.path.dirname(os.path.abspath(__file__)), "favicon.png")
    file_path = small if os.path.exists(small) else large
    if os.path.exists(file_path):
        return FileResponse(file_path, headers={"Cache-Control": "public, max-age=31536000"})
    raise HTTPException(status_code=404, detail="Favicon not found")

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    html_content = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>ZIZO Music API</title>
        <style>
            body { font-family: sans-serif; background-color: #000; color: #fff; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; margin: 0; }
            h1 { color: #DC2626; font-size: 3rem; margin-bottom: 1rem; }
        </style>
    </head>
    <body>
        <h1>ZIZO Music API</h1>
        <p>Backend Server Status: <strong>Online</strong></p>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content, status_code=200)

def _error_cors_headers(request: Request):
    """CORS headers for error responses.

    Unhandled exceptions are turned into a response above the CORS middleware,
    so without this the browser sees a CORS failure instead of the real status.
    """
    origin = request.headers.get("origin")
    if not origin or origin not in cors_origins():
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Vary": "Origin",
    }


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    print(f"Unhandled error on {request.method} {request.url.path}: {type(exc).__name__}: {exc}")
    return JSONResponse(
        {"detail": "Internal server error"},
        status_code=500,
        headers=_error_cors_headers(request),
    )


@app.get("/diag")
async def diagnostics(request: Request, probe: str = ""):
    """Environment report for the deployed API. Needs ZIZO_DIAG_TOKEN or ZIZO_DEBUG."""
    expected = os.environ.get("ZIZO_DIAG_TOKEN", "").strip()
    supplied = request.headers.get("x-diag-token", "").strip()
    if not _DEBUG and not (expected and secrets.compare_digest(expected, supplied)):
        raise HTTPException(status_code=404, detail="Not found")

    enforce_rate_limit(request, "diag", 6, 60)

    try:
        songs = [name for name in os.listdir(SONGS_DIR) if not name.startswith(".")]
    except OSError:
        songs = []
    try:
        renditions = os.listdir(hls.HLS_DIR)
    except OSError:
        renditions = []

    payload = {
        "ffmpeg": hls.ffmpeg_path(),
        "js_runtimes": sorted(download_module.detected_js_runtimes().keys()),
        "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
        "cookies_configured": bool(os.environ.get("ZIZO_YTDLP_COOKIES", "").strip()),
        "po_tokens_configured": len(download_module.configured_po_tokens()),
        "proxy_configured": bool(os.environ.get("ZIZO_YTDLP_PROXY", "").strip()),
        "songs_cached": len(songs),
        "hls_renditions": len(renditions),
        "mappings": len(load_mappings()),
        "last_resolve_error": _last_resolve_error,
    }

    if probe:
        loop = asyncio.get_running_loop()
        try:
            search = await loop.run_in_executor(None, YouTubeMusicAPI.search, probe)
            url = (search or {}).get("url")
            payload["probe"] = {"query": probe, "url": url}
            if url:
                payload["probe"]["attempts"] = await loop.run_in_executor(
                    None, download_module.probe_extraction, url, SONGS_DIR
                )
            else:
                payload["probe"]["error"] = "search returned no url"
        except Exception as e:
            payload["probe"] = {"query": probe, "error": f"{type(e).__name__}: {e}"}

    return JSONResponse(payload)


@app.exception_handler(404)
async def custom_404_handler(request: Request, exc: HTTPException):
    html_content = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>404 - Not Found</title>
        <style>
            body { font-family: sans-serif; background-color: #000; color: #fff; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; margin: 0; }
            h1 { color: #DC2626; font-size: 4rem; margin-bottom: 0; }
            p { color: #888; font-size: 1.5rem; }
            a { color: #fff; background: #DC2626; padding: 10px 20px; border-radius: 5px; text-decoration: none; margin-top: 2rem; font-weight: bold; }
            a:hover { background: #b91c1c; }
        </style>
    </head>
    <body>
        <h1>404</h1>
        <p>Page Not Found</p>
        <a href="/">Return Home</a>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content, status_code=404)

# Party mode (TV slideshow kiosk + phone remote). Wired last so the resolver and
# metadata helpers above already exist; party.py never imports this module back.
party.configure(
    resolve_song_path=get_song_path,
    fetch_song_info=fetch_track_info,
    resolve_video_id=prefetch_audio,
    is_cached=is_cached,
)
party.mount(app)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
