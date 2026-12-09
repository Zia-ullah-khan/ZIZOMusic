import os
import re
import shutil
import threading
import yt_dlp
from ffmpeg_bin import ffmpeg_path

_state = threading.Condition()
_user_waiters = 0
_busy = False

_WATCH_ID = re.compile(
    r"(?:v=|/watch(?:\?|/.+\?)v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})"
)


def normalize_youtube_url(url):
    if not url:
        return url
    match = _WATCH_ID.search(url)
    if match:
        return f"https://www.youtube.com/watch?v={match.group(1)}"
    return url


def detected_js_runtimes():
    runtimes = {}
    for name in ("node", "deno", "bun"):
        if shutil.which(name):
            runtimes[name] = {}
    return runtimes


def _js_runtimes():
    runtimes = detected_js_runtimes()
    if not runtimes:
        # yt-dlp needs a JS runtime to solve YouTube's player challenges. Claiming
        # "node" when nothing is installed turns a missing dependency into an
        # opaque extraction failure, so say it out loud instead.
        print(
            "WARNING: no JS runtime (node/deno/bun) on PATH, YouTube extraction "
            "will fail for most tracks"
        )
    return runtimes


def _acquire(priority):
    global _user_waiters, _busy
    with _state:
        if priority:
            _user_waiters += 1
            return
        while _busy or _user_waiters > 0:
            _state.wait()
        _busy = True


def _release(priority):
    global _user_waiters, _busy
    with _state:
        if priority:
            _user_waiters -= 1
        else:
            _busy = False
        _state.notify_all()


def _base_opts(output_dir, filename_template):
    opts = {
        "outtmpl": os.path.join(output_dir, filename_template),
        "noplaylist": True,
        "quiet": False,
        "no_warnings": False,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "concurrent_fragment_downloads": 1,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.youtube.com/",
            "Origin": "https://www.youtube.com",
        },
    }
    runtimes = _js_runtimes()
    if runtimes:
        opts["js_runtimes"] = runtimes

    cookie_file = os.environ.get("ZIZO_YTDLP_COOKIES", "").strip()
    if cookie_file and os.path.exists(cookie_file):
        opts["cookiefile"] = cookie_file

    cookies_from_browser = os.environ.get("ZIZO_YTDLP_COOKIES_FROM_BROWSER", "").strip()
    if cookies_from_browser and not opts.get("cookiefile"):
        opts["cookiesfrombrowser"] = (cookies_from_browser,)

    proxy = os.environ.get("ZIZO_YTDLP_PROXY", "").strip()
    if proxy:
        opts["proxy"] = proxy

    modern = ffmpeg_path()
    if modern:
        opts["ffmpeg_location"] = modern
        # The clients that need no PO Token only offer muxed HLS renditions, so
        # a track can arrive as a 100MB+ video. Keep just the audio on disk.
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "0"}
        ]
    else:
        opts["fixup"] = "never"
    return opts


# Ordered by what YouTube still serves without a GVS PO Token. Per yt-dlp's
# PO-Token-Guide, tv / web_embedded / android_vr need no GVS token, while
# android, ios, mweb, tv_simply, web and web_safari all do, so those only work
# once a PO Token provider plugin (or ZIZO_YTDLP_PO_TOKEN) is in place.
_ATTEMPTS = [
    {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp4]/bestaudio/best",
        "extractor_args": {
            "youtube": {"player_client": ["tv", "web_embedded", "android_vr"]},
        },
    },
    {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp4]/bestaudio/best",
        "extractor_args": {
            "youtube": {"player_client": ["android_sdkless", "android", "ios"]},
        },
    },
    {
        "format": "bestaudio/best/18",
        "extractor_args": {
            "youtube": {"player_client": ["mweb", "tv_simply", "web_safari"]},
        },
    },
    {
        "format": "bestaudio[ext=m4a]/bestaudio/best/18",
        "extractor_args": {
            "youtube": {"player_client": ["default"]},
        },
    },
]


def configured_po_tokens():
    """GVS PO Tokens from ZIZO_YTDLP_PO_TOKEN, in yt-dlp's own format.

    Comma-separated CLIENT.CONTEXT+TOKEN entries, e.g.
    "web.gvs+XXX,mweb.gvs+YYY". A PO Token provider plugin is the better
    answer, since tokens are bound to a video id; this is the manual escape
    hatch.
    """
    raw = os.environ.get("ZIZO_YTDLP_PO_TOKEN", "").strip()
    return [token.strip() for token in raw.split(",") if token.strip()]


def _opts_for_attempt(output_dir, filename_template, attempt):
    opts = _base_opts(output_dir, filename_template)
    opts.update(attempt)

    tokens = configured_po_tokens()
    if tokens:
        extractor_args = {k: dict(v) for k, v in (opts.get("extractor_args") or {}).items()}
        youtube_args = extractor_args.setdefault("youtube", {})
        youtube_args["po_token"] = tokens
        opts["extractor_args"] = extractor_args

    return opts


def probe_extraction(url, output_dir="./downloads"):
    """Run metadata extraction only (no download) and report what each client says.

    Used by /diag to tell a broken-environment failure (no JS runtime, outdated
    yt-dlp) apart from YouTube blocking the server's IP.
    """
    url = normalize_youtube_url(url)
    results = []

    for attempt in _ATTEMPTS:
        opts = _opts_for_attempt(output_dir, "%(title)s.%(ext)s", attempt)
        opts["quiet"] = True
        opts["no_warnings"] = True
        opts["skip_download"] = True
        clients = (
            (attempt.get("extractor_args") or {})
            .get("youtube", {})
            .get("player_client", ["default"])
        )
        entry = {"clients": clients, "format": attempt.get("format")}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            formats = info.get("formats") or []
            entry["ok"] = bool(formats)
            entry["formats"] = len(formats)
            if not formats:
                entry["error"] = "extraction returned no formats"
        except Exception as e:
            entry["ok"] = False
            entry["error"] = f"{type(e).__name__}: {e}"
        results.append(entry)

    return results


def download_audio_from_url(
    url,
    output_dir="./downloads",
    filename_template="%(title)s.%(ext)s",
    priority=False,
):
    os.makedirs(output_dir, exist_ok=True)
    url = normalize_youtube_url(url)
    last_error = None
    _acquire(priority)

    try:
        for attempt in _ATTEMPTS:
            opts = _opts_for_attempt(output_dir, filename_template, attempt)
            clients = (
                (attempt.get("extractor_args") or {})
                .get("youtube", {})
                .get("player_client", ["default"])
            )
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    filename = ydl.prepare_filename(info)
                    downloads = info.get("requested_downloads") or []
                    if downloads:
                        filename = downloads[0].get("filepath") or filename
                    if filename and os.path.exists(filename):
                        return filename, info
                    last_error = RuntimeError(f"Download finished without a file: {filename}")
            except Exception as e:
                last_error = e
                print(f"Download attempt failed ({clients} / {attempt.get('format')}): {e}")
    finally:
        _release(priority)

    hints = []
    if not detected_js_runtimes():
        hints.append("no JS runtime on PATH (install node) so signature solving cannot run")
    if not configured_po_tokens():
        hints.append("no GVS PO Token configured")
    suffix = f" [{'; '.join(hints)}]" if hints else ""
    raise RuntimeError(f"{last_error or f'Failed to download {url}'}{suffix}")
