"""ZIZO Party Mode: a TV slideshow kiosk plus a phone remote on the same LAN origin.

The TV opens /party (a single static page, no bundler, no hls.js) and the guests
open /remote from the QR code the TV shows. Both talk to the same FastAPI app, so
there is no cross-origin hop to configure and no second port to expose.

Security notes:
  * Phones never send a stream URL. They POST {"song": "<query or videoId>"} and
    the server resolves the track and mints a fresh HMAC-signed /stream URL via
    security.signed_stream_path before broadcasting it.
  * The WebSocket requires a session token, exactly like /ws/stream.
  * The two HTML pages ship their own Content-Security-Policy. The global
    SecurityHeadersMiddleware uses setdefault, so a header set here wins; the
    default `default-src 'none'` policy is right for a JSON API but would stop
    the kiosk page from loading its own images, audio and WebSocket.
"""

import asyncio
import json
import os
import random
import re
import time
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import qr
from security import (
    MAX_SONG_NAME_LEN,
    attach_session_if_needed,
    client_ip,
    enforce_rate_limit,
    ensure_session,
    is_valid_video_id,
    rate_limiter,
    require_session,
    sanitize_song_name,
    session_from_websocket,
    signed_stream_path,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PHOTO_DIR = os.environ.get("ZIZO_PARTY_PHOTOS_DIR", "./party_1080p")
PHOTO_ROUTE = "/party-photos"
PHOTO_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
# Clips shot at the party go in the same folder and join the rotation. The TV
# plays them muted so the music keeps running underneath.
VIDEO_EXTENSIONS = (".mp4", ".m4v", ".mov", ".webm")
MEDIA_EXTENSIONS = PHOTO_EXTENSIONS + VIDEO_EXTENSIONS
PHOTO_CACHE_TTL = 15

MAX_QUEUE = 50
MAX_CLIENTS = 32
MAX_WS_MESSAGE = 2048

# A JSON API wants `default-src 'none'`; these two pages need to load their own
# assets. Inline script/style is required because each page is a single file on
# purpose: the TV browser is slow, so we avoid extra round trips.
PAGE_CSP = (
    "default-src 'none'; "
    "img-src 'self' data: https:; "
    "media-src 'self' data:; "
    "connect-src 'self' ws: wss:; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)
PAGE_HEADERS = {
    "Content-Security-Policy": PAGE_CSP,
    "Cache-Control": "no-store",
}

HOST_PATTERN = re.compile(r"^[A-Za-z0-9.\-]+(?::\d{1,5})?$")

# Where the QR code points. Phones leave the party Wi-Fi, and guests scan from
# wherever they are, so the code encodes the public API host by default rather
# than whichever host the TV happens to have loaded /party from. Override with
# ZIZO_PARTY_PUBLIC_URL for a LAN-only party, e.g. http://192.168.1.50:8000
DEFAULT_PUBLIC_URL = "https://api.zizomusic.com"

router = APIRouter()

# Injected by stream.py so this module never imports it back (no import cycle).
_resolve_song_path = None
_fetch_song_info = None
_resolve_video_id = None
_is_cached = None


def configure(resolve_song_path, fetch_song_info, resolve_video_id=None, is_cached=None):
    """Wire in stream.py's resolver and metadata helpers."""
    global _resolve_song_path, _fetch_song_info, _resolve_video_id, _is_cached
    _resolve_song_path = resolve_song_path
    _fetch_song_info = fetch_song_info
    _resolve_video_id = resolve_video_id
    _is_cached = is_cached


def mount(app):
    """Attach the party routes and the photo directory to the FastAPI app."""
    os.makedirs(PHOTO_DIR, exist_ok=True)
    app.include_router(router)
    app.mount(PHOTO_ROUTE, StaticFiles(directory=PHOTO_DIR), name="party-photos")
    print(f"Party mode ready: photos from {os.path.abspath(PHOTO_DIR)}")


class PlayRequest(BaseModel):
    song: str


class PauseRequest(BaseModel):
    # Omitted means "toggle whatever the TV is doing now".
    paused: Optional[bool] = None


class PartyHub:
    """In-memory fan-out for the TV and the phones. One party, one process."""

    def __init__(self):
        self._clients = {}
        self._lock_instance = None
        self.current_track = None
        self.queue = []
        self.paused = False
        # Last position the TV reported. `at` lets a phone interpolate between
        # updates instead of the TV having to send one every second.
        self.progress = {"position": 0.0, "duration": 0.0, "at": 0.0}

    @property
    def _lock(self):
        # Created on first use, inside the running loop, so the hub can be
        # constructed at import time on any supported Python version.
        if self._lock_instance is None:
            self._lock_instance = asyncio.Lock()
        return self._lock_instance

    async def register(self, websocket, role):
        async with self._lock:
            if len(self._clients) >= MAX_CLIENTS:
                return False
            self._clients[websocket] = role
            return True

    async def unregister(self, websocket):
        async with self._lock:
            self._clients.pop(websocket, None)

    async def counts(self):
        async with self._lock:
            roles = list(self._clients.values())
        return {
            "tv": sum(1 for role in roles if role == "tv"),
            "remotes": sum(1 for role in roles if role != "tv"),
        }

    async def broadcast(self, message):
        async with self._lock:
            targets = list(self._clients.keys())
        stale = []
        for websocket in targets:
            try:
                await websocket.send_json(message)
            except Exception:
                stale.append(websocket)
        if stale:
            async with self._lock:
                for websocket in stale:
                    self._clients.pop(websocket, None)

    async def set_track(self, track):
        async with self._lock:
            self.current_track = track
            self.paused = False
            self.progress = {
                "position": 0.0,
                "duration": float((track or {}).get("duration") or 0.0),
                "at": time.time(),
            }

    async def set_paused(self, paused):
        async with self._lock:
            self.paused = bool(paused)
            # Freeze the clock where it is, so phones stop counting down.
            self.progress["at"] = time.time()
            return self.paused

    async def toggle_paused(self):
        async with self._lock:
            self.paused = not self.paused
            self.progress["at"] = time.time()
            return self.paused

    async def set_progress(self, position, duration, paused):
        async with self._lock:
            self.progress = {
                "position": position,
                "duration": duration,
                "at": time.time(),
            }
            self.paused = paused
            return dict(self.progress)

    async def add_to_queue(self, entry):
        async with self._lock:
            if len(self.queue) >= MAX_QUEUE:
                return False
            self.queue.append(entry)
            return True

    async def pop_next(self):
        async with self._lock:
            if not self.queue:
                return None
            return self.queue.pop(0)

    async def snapshot(self):
        async with self._lock:
            return {
                "current_track": self.current_track,
                "queue": list(self.queue),
                "paused": self.paused,
                "progress": dict(self.progress),
            }


hub = PartyHub()

_photo_cache = {"at": 0.0, "photos": []}


def _list_media():
    """Photos and clips from the party folder, as served URLs.

    The TV tells the two apart by file extension, so the payload stays a plain
    list of strings.
    """
    now = time.time()
    if _photo_cache["photos"] and now - _photo_cache["at"] < PHOTO_CACHE_TTL:
        return list(_photo_cache["photos"])

    try:
        names = os.listdir(PHOTO_DIR)
    except OSError as error:
        print(f"Party photos unavailable: {error}")
        return []

    media = []
    for name in sorted(names):
        if name.startswith("."):
            continue
        if not name.lower().endswith(MEDIA_EXTENSIONS):
            continue
        if not os.path.isfile(os.path.join(PHOTO_DIR, name)):
            continue
        media.append(f"{PHOTO_ROUTE}/{quote(name)}")

    _photo_cache["at"] = now
    _photo_cache["photos"] = media
    return list(media)


def _count_videos(media):
    return sum(1 for url in media if url.lower().endswith(VIDEO_EXTENSIONS))


def _page(filename):
    path = os.path.join(BASE_DIR, filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Not found")
    with open(path, "r", encoding="utf-8") as handle:
        return HTMLResponse(content=handle.read(), headers=dict(PAGE_HEADERS))


def _remote_url():
    configured = os.environ.get("ZIZO_PARTY_PUBLIC_URL", "").strip().rstrip("/")
    if configured:
        scheme, _, host = configured.partition("://")
        if scheme not in ("http", "https") or not HOST_PATTERN.match(host):
            print(f"Ignoring malformed ZIZO_PARTY_PUBLIC_URL: {configured}")
        else:
            return f"{configured}/remote"

    return f"{DEFAULT_PUBLIC_URL}/remote"


def _discard_future(future):
    """Swallow a background lookup's result so asyncio does not log it as unretrieved."""

    def _consume(done):
        try:
            done.exception()
        except BaseException:
            pass

    future.add_done_callback(_consume)


async def _prepare_track(song):
    """Resolve a song to a playable, freshly signed stream URL."""
    if _resolve_song_path is None or _fetch_song_info is None:
        raise HTTPException(status_code=503, detail="Party mode is not configured")

    name = sanitize_song_name(song)

    # A bare videoId is not a search term: resolving it by name would download
    # whatever YouTube Music returns for the literal id string. Download it
    # directly instead, which also records the id -> file mapping that
    # get_song_path then finds.
    if is_valid_video_id(name) and _resolve_video_id is not None:
        already_cached = _is_cached(name) if _is_cached is not None else False
        if not already_cached:
            await _resolve_video_id(name, "")
            if _is_cached is not None and not _is_cached(name):
                raise HTTPException(
                    status_code=503, detail=f"Could not fetch video {name}"
                )

    loop = asyncio.get_running_loop()
    info_future = loop.run_in_executor(None, _fetch_song_info, name)

    try:
        path = await _resolve_song_path(name, None)
    except RuntimeError as error:
        _discard_future(info_future)
        print(f"Party resolve failed for '{name}': {error}")
        # 503 rather than 502: Cloudflare swaps an origin 502 for its own page.
        raise HTTPException(status_code=503, detail=str(error)) from error

    if not path or not os.path.exists(path):
        _discard_future(info_future)
        raise HTTPException(status_code=404, detail="Song not found")

    try:
        info = await info_future
    except Exception as error:
        print(f"Party info lookup failed for '{name}': {error}")
        info = {}

    return {
        "song": name,
        "title": (info.get("title") or name),
        "artist": (info.get("artist") or ""),
        "thumbnail": (info.get("thumbnail") or ""),
        "duration": info.get("duration") or 0,
        # Direct file stream, not HLS: Tizen plays this in a plain <audio> tag
        # without needing hls.js or fMP4 support.
        "url": signed_stream_path(name),
        "started_at": int(time.time()),
    }


async def _display_entry(song):
    """Queue entry: metadata only, so enqueuing never waits on a download."""
    name = sanitize_song_name(song)
    info = {}
    if _fetch_song_info is not None:
        loop = asyncio.get_running_loop()
        try:
            info = await loop.run_in_executor(None, _fetch_song_info, name)
        except Exception as error:
            print(f"Party queue info failed for '{name}': {error}")
            info = {}
    return {
        "song": name,
        "title": (info.get("title") or name),
        "artist": (info.get("artist") or ""),
        "thumbnail": (info.get("thumbnail") or ""),
    }


async def _play_next_from_queue():
    """Promote the next queued song to now-playing. Returns the track or None."""
    entry = await hub.pop_next()
    if not entry:
        return None
    try:
        track = await _prepare_track(entry.get("song", ""))
    except HTTPException as error:
        print(f"Party queue skip, could not resolve '{entry.get('song')}': {error.detail}")
        await _broadcast_queue()
        return None
    await hub.set_track(track)
    await hub.broadcast({"type": "play", "track": track})
    await _broadcast_queue()
    return track


async def _broadcast_queue():
    snapshot = await hub.snapshot()
    await hub.broadcast({"type": "queue_update", "queue": snapshot["queue"]})


@router.get("/party", include_in_schema=False)
async def party_page():
    return _page("party.html")


@router.get("/remote", include_in_schema=False)
async def remote_page():
    return _page("remote.html")


@router.get("/api/party/photos")
async def party_photos(request: Request):
    enforce_rate_limit(request, "party_photos", 60, 60)
    media = _list_media()
    random.shuffle(media)
    videos = _count_videos(media)
    # `photos` holds both stills and clips; the TV branches on the extension.
    return JSONResponse(
        {"photos": media, "count": len(media), "videos": videos},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/party/qr.svg", include_in_schema=False)
async def party_qr(request: Request):
    enforce_rate_limit(request, "party_qr", 30, 60)
    try:
        # quiet=4 is the quiet zone the QR spec requires; the TV panel behind the
        # code is dark, so the white margin is all a phone scanner has to find it.
        markup = qr.svg(_remote_url(), scale=4, quiet=4)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return Response(
        content=markup,
        media_type="image/svg+xml",
        # no-store, not max-age: encoding takes about a millisecond, and a cached
        # QR that survives a config change sends every guest to the wrong host.
        # Cloudflare also edge-caches .svg by default, which no-store prevents.
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@router.get("/api/party/state")
async def party_state(request: Request):
    enforce_rate_limit(request, "party_state", 60, 60)
    user_id, token = ensure_session(request)
    snapshot = await hub.snapshot()
    counts = await hub.counts()
    media = _list_media()
    video_count = _count_videos(media)
    payload = {
        "current_track": snapshot["current_track"],
        "queue": snapshot["queue"],
        "paused": snapshot["paused"],
        "progress": snapshot["progress"],
        "clients": counts,
        "photos": len(media) - video_count,
        "videos": video_count,
        "remote_url": _remote_url(),
    }
    return attach_session_if_needed(
        JSONResponse(payload, headers={"Cache-Control": "no-store"}), request, token
    )


@router.post("/api/party/play")
async def party_play(request: Request, body: PlayRequest):
    enforce_rate_limit(request, "party_play", 20, 60)
    require_session(request)

    song = body.song.strip()[:MAX_SONG_NAME_LEN]
    track = await _prepare_track(song)

    await hub.set_track(track)
    await hub.broadcast({"type": "play", "track": track})
    return JSONResponse({"status": "playing", "track": track})


@router.post("/api/party/queue")
async def party_queue(request: Request, body: PlayRequest):
    enforce_rate_limit(request, "party_queue", 20, 60)
    require_session(request)

    song = body.song.strip()[:MAX_SONG_NAME_LEN]
    entry = await _display_entry(song)
    if not await hub.add_to_queue(entry):
        raise HTTPException(status_code=429, detail="Queue is full")

    snapshot = await hub.snapshot()
    await hub.broadcast({"type": "queue_update", "queue": snapshot["queue"]})
    return JSONResponse({"status": "queued", "entry": entry, "queue": snapshot["queue"]})


@router.post("/api/party/pause")
async def party_pause(request: Request, body: Optional[PauseRequest] = None):
    enforce_rate_limit(request, "party_pause", 30, 60)
    require_session(request)

    desired = body.paused if body is not None else None
    if desired is None:
        paused = await hub.toggle_paused()
    else:
        paused = await hub.set_paused(desired)

    snapshot = await hub.snapshot()
    await hub.broadcast({
        "type": "pause" if paused else "resume",
        "paused": paused,
        "progress": snapshot["progress"],
    })
    return JSONResponse({"status": "paused" if paused else "playing", "paused": paused})


@router.post("/api/party/next-clip")
async def party_next_clip(request: Request):
    """Jump the TV slideshow to the next video clip. Handy for testing clips
    without waiting for the rotation to reach one."""
    enforce_rate_limit(request, "party_clip", 30, 60)
    require_session(request)

    clips = _count_videos(_list_media())
    if not clips:
        raise HTTPException(status_code=404, detail="No clips in the slideshow folder")

    await hub.broadcast({"type": "jump_clip"})
    return JSONResponse({"status": "jumping", "clips": clips})


@router.post("/api/party/skip")
async def party_skip(request: Request):
    enforce_rate_limit(request, "party_skip", 20, 60)
    require_session(request)

    await hub.broadcast({"type": "skip"})
    track = await _play_next_from_queue()
    if track:
        return JSONResponse({"status": "playing", "track": track})
    await hub.set_track(None)
    return JSONResponse({"status": "skipped", "track": None})


def _as_seconds(value, ceiling=24 * 60 * 60):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number or number in (float("inf"), float("-inf")):  # NaN / Infinity
        return 0.0
    return max(0.0, min(number, ceiling))


async def _handle_client_message(raw, role):
    if not raw or len(raw) > MAX_WS_MESSAGE:
        return
    try:
        message = json.loads(raw)
    except (ValueError, TypeError):
        return
    if not isinstance(message, dict):
        return

    kind = message.get("type")

    if kind == "track_ended":
        await _play_next_from_queue()
        return

    if kind == "progress":
        # Only the TV is actually playing audio, so only the TV may report the
        # clock. Otherwise any phone could drive the countdown on every screen.
        if role != "tv":
            return
        progress = await hub.set_progress(
            _as_seconds(message.get("position")),
            _as_seconds(message.get("duration")),
            bool(message.get("paused")),
        )
        await hub.broadcast({
            "type": "progress",
            "position": progress["position"],
            "duration": progress["duration"],
            "paused": bool(message.get("paused")),
        })


@router.websocket("/ws/party")
async def party_socket(websocket: WebSocket):
    if not rate_limiter.allow(f"party_ws:{client_ip(websocket)}", 30, 60):
        await websocket.close(code=4429)
        return

    if not session_from_websocket(websocket):
        # Accept first, then close with 4401: a close sent before the handshake
        # completes reaches the browser as an opaque 1006, so the page could not
        # tell "token expired" from "network dropped" and would retry forever.
        await websocket.accept()
        await websocket.close(code=4401)
        return

    role = "tv" if websocket.query_params.get("role") == "tv" else "remote"
    await websocket.accept()

    if not await hub.register(websocket, role):
        await websocket.close(code=4503)
        return

    try:
        snapshot = await hub.snapshot()
        # Sent on connect so a refreshed TV or a phone joining late lands in sync.
        await websocket.send_json({
            "type": "hello",
            "role": role,
            "current_track": snapshot["current_track"],
            "queue": snapshot["queue"],
            "paused": snapshot["paused"],
            "progress": snapshot["progress"],
        })
        while True:
            raw = await websocket.receive_text()
            await _handle_client_message(raw, role)
    except WebSocketDisconnect:
        pass
    except Exception as error:
        print(f"Party socket error: {type(error).__name__}: {error}")
    finally:
        await hub.unregister(websocket)
