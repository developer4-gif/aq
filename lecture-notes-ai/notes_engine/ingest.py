"""YouTube -> transcript ingestion for Lecture Notes AI.

Start here: ``get_transcript()`` (section 6).

Public surface:
    IngestError, parse_video_id, get_transcript, get_playlist, parse_playlist_id, chunk_transcript
(plus a few small helpers such as format_timestamp that other modules may use).

Fallback chain for get_transcript():
    1. youtube-transcript-api (v1.x instance API): manual captions > auto captions,
       English first, then any language.
    2. yt-dlp subtitle extraction (json3 / vtt).
    3. Only when a Groq key is supplied: yt-dlp audio download + ffmpeg
       (16 kHz mono, chunked well under 24 MB) + Groq Whisper.

How the file is organised
-------------------------
1. Re-exports - URL parsing, text cleaning, chunking and playlists now live in
   ``notes_engine/transcripts/``; every old name is still importable from here.
2. Small helpers (progress callback, HTTP session with a timeout).
3. Video metadata (title, channel, duration).
4. Stage 1: youtube-transcript-api.
5. Stage 2: yt-dlp subtitles.          Stage 3: Groq Whisper speech-to-text.
6. ``get_transcript`` - runs the stages in order and picks the friendliest error.

Note for maintainers: tests patch ``ingest._get_metadata``, ``ingest._oembed``,
``ingest._ytdlp_info`` and ``ingest._fetch_via_*`` - so those functions, and the code that calls
them, must stay in this module.

Secrets: the Groq key is only ever sent in the Authorization header of the Groq
request; it is never logged and never included in an error message.

Read next: ``transcripts/cleaning.py`` and ``transcripts/chunking.py``.
"""
from __future__ import annotations

import glob
import os
import re  # noqa: F401 - kept for backward compatibility of ``ingest.re``
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlparse

import requests

from . import cache as disk_cache
from .transcripts.chunking import (MARKER_EVERY_SEC, chunk_transcript, format_timestamp, render_chunk, segment_cost,
                                   split_long_text)
from .transcripts.cleaning import (WS_RE, build_segments, clean_text, dedupe_cues, drop_word_overlap, merge_cues,
                                   parse_json3, parse_vtt)
from .transcripts.cleaning import _norm_line, _words, _SENT_END, _VTT_TIME_RE  # noqa: F401 - old names
from .transcripts.errors import (FAILURE_MESSAGES, FAILURE_PRIORITY, MSG_AGE, MSG_BLOCKED, MSG_INVALID, MSG_LIVE,
                                 MSG_NO_CAPTIONS, MSG_NO_CAPTIONS_WHISPER_FAILED, MSG_NOT_PLAYLIST,
                                 MSG_PLAYLIST_BLOCKED, MSG_PLAYLIST_MIX, MSG_PLAYLIST_NOT_FOUND, MSG_PLAYLIST_OTHER,
                                 MSG_PLAYLIST_PRIVATE, MSG_UNAVAILABLE, IngestError, PlaylistError, StageFailure,
                                 ytdlp_error_kind)
from .transcripts.playlists import (PLAYLIST_LIMIT, PLAYLIST_SLACK, get_playlist, plain_text, playlist_entry,
                                    playlist_error, ytdlp_playlist)
from .transcripts.playlists import _CTRL_RE, _DEAD_TITLES  # noqa: F401 - old names
from .transcripts.youtube_urls import (PATH_PREFIXES, PLAYLIST_ID_RE, SHORT_HOSTS, VIDEO_ID_RE, YOUTUBE_HOSTS,
                                       canonical_url, parse_playlist_id, parse_video_id)

TRANSCRIPT_CACHE_DAYS = 30  # a video's captions rarely change; auto-captions may improve, so not forever

__all__ = [
    "IngestError",
    "parse_video_id",
    "get_transcript",
    "get_playlist",
    "parse_playlist_id",
    "chunk_transcript",
    "format_timestamp",
]

# --------------------------------------------------------------------------- #
# 1. Re-exports: old private names -> new homes in notes_engine/transcripts/
# --------------------------------------------------------------------------- #

_YOUTUBE_HOSTS = YOUTUBE_HOSTS
_SHORT_HOSTS = SHORT_HOSTS
_PATH_PREFIXES = PATH_PREFIXES
_canonical_url = canonical_url

_PRIORITY = FAILURE_PRIORITY
_MESSAGES = FAILURE_MESSAGES
_Fail = StageFailure
_ytdlp_error_kind = ytdlp_error_kind

_WS_RE = WS_RE
_drop_word_overlap = drop_word_overlap
_dedupe_cues = dedupe_cues
_merge_cues = merge_cues
_build_segments = build_segments
_parse_json3 = parse_json3
_parse_vtt = parse_vtt

_split_long_text = split_long_text
_render_chunk = render_chunk
_seg_cost = segment_cost

_PLAYLIST_SLACK = PLAYLIST_SLACK
_plain = plain_text
_playlist_error = playlist_error
_playlist_entry = playlist_entry
_ytdlp_playlist = ytdlp_playlist

# --------------------------------------------------------------------------- #
# Constants for the fetch stages
# --------------------------------------------------------------------------- #

_HTTP_TIMEOUT = 20
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3-turbo"
WHISPER_CHUNK_SECONDS = 600          # 10 min of 32 kbps mono mp3 ~ 2.4 MB
WHISPER_MAX_UPLOAD_BYTES = 24 * 1024 * 1024
MAX_AUDIO_BYTES = 600 * 1024 * 1024  # refuse to download absurdly large audio

# shared yt-dlp options: quiet, short timeouts, never follow a playlist, no disk cache
_YTDLP_COMMON = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "socket_timeout": 20,
    "retries": 2,
    "noplaylist": True,
    "cachedir": False,
}

# --------------------------------------------------------------------------- #
# 2. Small helpers
# --------------------------------------------------------------------------- #


def _progress(cb, stage: str, pct: int, msg: str) -> None:
    """Call the progress callback, ignoring any error it raises."""
    if cb is None:
        return
    try:
        cb(stage, int(pct), msg)
    except Exception:
        # A broken progress callback must never break ingestion.
        pass


class _TimeoutSession(requests.Session):
    """requests.Session with a default timeout (youtube-transcript-api sets none)."""

    def request(self, method, url, **kwargs):  # type: ignore[override]
        kwargs.setdefault("timeout", _HTTP_TIMEOUT)
        return super().request(method, url, **kwargs)


# --------------------------------------------------------------------------- #
# 3. Video metadata
# --------------------------------------------------------------------------- #


def _ytdlp_info(video_id: str, cache: dict | None = None) -> dict:
    """yt-dlp metadata (incl. subtitle URLs). Raises _Fail.

    ``cache`` is a per-request dict so we ask yt-dlp at most once per video.
    """
    if cache is not None and "info" in cache:
        return cache["info"]
    try:
        import yt_dlp
    except ImportError:
        raise _Fail("other", "yt-dlp not installed") from None
    opts = dict(_YTDLP_COMMON, skip_download=True)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(_canonical_url(video_id), download=False)
    except Exception as e:  # yt_dlp.utils.DownloadError & friends
        raise _Fail(_ytdlp_error_kind(str(e)), str(e)[:300]) from None
    if not isinstance(info, dict):
        raise _Fail("other", "yt-dlp returned no info")
    if cache is not None:
        cache["info"] = info
    return info


def _oembed(video_id: str) -> tuple[str, str]:
    """(title, channel) via YouTube oEmbed. Raises _Fail on any problem."""
    try:
        r = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": _canonical_url(video_id), "format": "json"},
            timeout=_HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        raise _Fail("other", f"oembed network: {type(e).__name__}") from None
    if r.status_code in (401, 403):
        raise _Fail("other", "oembed not allowed")  # often non-embeddable / age-gated
    if r.status_code == 404:
        raise _Fail("unavailable", "oembed 404")
    if r.status_code != 200:
        raise _Fail("other", f"oembed HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError:
        raise _Fail("other", "oembed bad json") from None
    title = clean_text(str(data.get("title") or "")) or ""
    channel = clean_text(str(data.get("author_name") or "")) or ""
    if not title:
        raise _Fail("other", "oembed empty")
    return title, channel


def _get_metadata(video_id: str, cache: dict) -> tuple[str, str, int | None]:
    """Return (title, channel, duration_sec|None). Never raises.

    oEmbed is fast but has no duration; yt-dlp is the fallback.
    """
    title = channel = ""
    duration = None
    try:
        title, channel = _oembed(video_id)
    except _Fail:
        pass
    if not title:
        try:
            info = _ytdlp_info(video_id, cache)
            title = clean_text(str(info.get("title") or ""))
            channel = clean_text(str(info.get("channel") or info.get("uploader") or ""))
            d = info.get("duration")
            duration = int(d) if isinstance(d, (int, float)) else None
        except _Fail:
            pass
    return title or f"YouTube video {video_id}", channel or "Unknown channel", duration


# --------------------------------------------------------------------------- #
# 4. Stage 1: youtube-transcript-api
# --------------------------------------------------------------------------- #


def _lang_rank(code: str) -> int:
    """0 for English, 1 for any other language (lower is preferred)."""
    c = (code or "").lower()
    if c == "en" or c.startswith("en-") or c.startswith("en_"):
        return 0
    return 1


def _pick_transcript(transcripts) -> object | None:
    """manual > auto, English before other languages -> but English auto beats
    non-English manual only if no English manual exists.

    Order: manual en, auto en, manual other, auto other.
    """
    items = list(transcripts)
    if not items:
        return None

    def key(t):
        return (_lang_rank(t.language_code), 1 if t.is_generated else 0)

    return sorted(items, key=key)[0]


def _classify_api_exception(e: Exception) -> _Fail:
    """Map a youtube-transcript-api exception to a ``_Fail`` with the right kind."""
    import youtube_transcript_api as yta

    name = type(e).__name__
    if isinstance(e, yta.AgeRestricted):
        return _Fail("age", name)
    if isinstance(e, (yta.IpBlocked, yta.RequestBlocked)):
        return _Fail("blocked", name)
    if isinstance(e, (yta.VideoUnavailable, yta.InvalidVideoId)):
        return _Fail("unavailable", name)
    if isinstance(e, (yta.TranscriptsDisabled, yta.NoTranscriptFound)):
        return _Fail("nocaps", name)
    if isinstance(e, yta.VideoUnplayable):
        reason = str(getattr(e, "reason", "") or "") + " " + str(e)
        kind = _ytdlp_error_kind(reason)
        return _Fail(kind if kind != "other" else "unavailable", name)
    if isinstance(e, yta.PoTokenRequired):
        return _Fail("blocked", name)
    if isinstance(e, (requests.Timeout, requests.ConnectionError)):
        return _Fail("other", "network error")
    return _Fail("other", f"{name}: {str(e)[:200]}")


def _fetch_via_api(video_id: str) -> tuple[list[dict], str, str, float]:
    """Return (segments, language_code, source, est_duration)."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        raise _Fail("other", "youtube-transcript-api not installed") from None

    api = YouTubeTranscriptApi(http_client=_TimeoutSession())
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            tlist = api.list(video_id)
            chosen = _pick_transcript(tlist)
            if chosen is None:
                raise _Fail("nocaps", "no transcripts listed")
            fetched = chosen.fetch()
            break
        except _Fail:
            raise
        except Exception as e:
            last_exc = e
            fail = _classify_api_exception(e)
            if fail.kind == "other" and attempt == 0:
                time.sleep(1.5)  # one retry for transient failures
                continue
            raise fail from None
    else:  # pragma: no cover - loop always breaks or raises
        raise _classify_api_exception(last_exc or Exception("unknown"))

    cues = []
    est_end = 0.0
    for snippet in fetched:
        start = float(snippet.start)
        dur = float(getattr(snippet, "duration", 0.0) or 0.0)
        cues.append((start, dur, str(snippet.text).split("\n")))
        est_end = max(est_end, start + dur)
    segments = _build_segments(cues)
    if not segments:
        raise _Fail("nocaps", "transcript empty after cleaning")
    source = "auto-captions" if fetched.is_generated else "captions"
    return segments, fetched.language_code, source, est_end


# --------------------------------------------------------------------------- #
# 5a. Stage 2: yt-dlp subtitles
# --------------------------------------------------------------------------- #


def _pick_ytdlp_track(info: dict) -> tuple[list[dict], str, str] | None:
    """Return (formats, lang, source) for the best subtitle track, or None."""
    subs = info.get("subtitles") or {}
    autos = info.get("automatic_captions") or {}
    video_lang = (info.get("language") or "").lower()

    # candidates sorted by (language rank, manual=0 / auto=1)
    cands: list[tuple[tuple, str, str, list[dict]]] = []
    for lang, fmts in subs.items():
        if fmts and lang != "live_chat":
            cands.append(((_lang_rank(lang), 0), lang, "captions", fmts))
    for lang, fmts in autos.items():
        if not fmts or lang == "live_chat":
            continue
        base = lang.split("-")[0].lower()
        # Auto tracks list ~100 machine-translated languages; keep the original
        # ("xx-orig" or the video's own language) and English.
        orig = lang.endswith("-orig") or (video_lang and base == video_lang and "-" not in lang)
        if orig or lang.lower() == "en":
            cands.append(((_lang_rank(lang), 1), lang, "auto-captions", fmts))
    if not cands:
        return None
    cands.sort(key=lambda c: c[0])
    _, lang, source, fmts = cands[0]
    return fmts, lang, source


def _fetch_via_ytdlp(video_id: str, cache: dict) -> tuple[list[dict], str, str, float]:
    """Return (segments, language_code, source, est_duration) from yt-dlp's subtitle tracks."""
    info = _ytdlp_info(video_id, cache)
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise _Fail("live", "live")
    pick = _pick_ytdlp_track(info)
    if pick is None:
        raise _Fail("nocaps", "yt-dlp found no subtitle tracks")
    fmts, lang, source = pick

    # choose a format we can parse (json3 preferred, then vtt)
    by_ext = {f.get("ext"): f for f in fmts if f.get("url")}
    order = ["json3", "vtt", "srv3"]
    chosen = next((by_ext[e] for e in order if e in by_ext and e != "srv3"), None)
    if chosen is None:
        raise _Fail("nocaps", "no json3/vtt subtitle format")

    # only download from YouTube / Google video hosts
    url = chosen["url"]
    host = (urlparse(url).hostname or "").lower()
    if not (host.endswith(".youtube.com") or host == "youtube.com" or host.endswith(".googlevideo.com")):
        raise _Fail("other", "unexpected subtitle host")
    try:
        r = requests.get(url, timeout=_HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise _Fail("other", f"subtitle download: {type(e).__name__}") from None
    if r.status_code == 429:
        raise _Fail("blocked", "subtitle 429")
    if r.status_code != 200:
        raise _Fail("other", f"subtitle HTTP {r.status_code}")
    try:
        if chosen.get("ext") == "json3":
            cues = _parse_json3(r.json())
        else:
            cues = _parse_vtt(r.content.decode("utf-8", "replace"))
    except ValueError:
        raise _Fail("other", "subtitle parse error") from None
    segments = _build_segments(cues)
    if not segments:
        raise _Fail("nocaps", "subtitles empty after cleaning")
    d = info.get("duration")
    est = float(d) if isinstance(d, (int, float)) else (cues[-1][0] + cues[-1][1] if cues else 0.0)
    cache["duration"] = int(d) if isinstance(d, (int, float)) else None
    return segments, lang, source, est


# --------------------------------------------------------------------------- #
# 5b. Stage 3: Groq Whisper (only with a Groq key)
# --------------------------------------------------------------------------- #


def _find_ffmpeg() -> str | None:
    """FFMPEG_PATH if it points to a file, otherwise ffmpeg on the PATH (or None)."""
    env = (os.environ.get("FFMPEG_PATH") or "").strip()
    if env and os.path.isfile(env):
        return env
    return shutil.which("ffmpeg")


def _download_audio(video_id: str, out_dir: str, cache: dict) -> str:
    """Download the best small audio track into ``out_dir``; return its path."""
    import yt_dlp

    opts = dict(
        _YTDLP_COMMON,
        format="bestaudio[abr<=160]/bestaudio/best",
        outtmpl=os.path.join(out_dir, "audio.%(ext)s"),
        max_filesize=MAX_AUDIO_BYTES,
        skip_download=False,
    )
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(_canonical_url(video_id), download=True)
        if isinstance(info, dict) and "info" not in cache:
            cache["info"] = info
    except Exception as e:
        raise _Fail(_ytdlp_error_kind(str(e)), str(e)[:300]) from None
    files = [f for f in glob.glob(os.path.join(out_dir, "audio.*")) if not f.endswith(".part")]
    if not files:
        raise _Fail("other", "audio download produced no file (maybe too large)")
    return files[0]


def _split_audio(ffmpeg: str, src: str, out_dir: str) -> list[str]:
    """ffmpeg: 16 kHz mono 32 kbps mp3, cut into WHISPER_CHUNK_SECONDS pieces; return the paths."""
    pattern = os.path.join(out_dir, "chunk_%04d.mp3")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
        "-f", "segment", "-segment_time", str(WHISPER_CHUNK_SECONDS),
        "-reset_timestamps", "1", pattern,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise _Fail("other", f"ffmpeg failed: {type(e).__name__}") from None
    if proc.returncode != 0:
        raise _Fail("other", "ffmpeg failed: " + proc.stderr.decode("utf-8", "replace")[-200:])
    chunks = sorted(glob.glob(os.path.join(out_dir, "chunk_*.mp3")))
    if not chunks:
        raise _Fail("other", "ffmpeg produced no audio chunks")
    for c in chunks:
        if os.path.getsize(c) > WHISPER_MAX_UPLOAD_BYTES:
            raise _Fail("other", "audio chunk too large for Groq upload")
    return chunks


# Whisper reports language names; we store ISO codes.
_WHISPER_LANGS = {
    "english": "en", "hindi": "hi", "spanish": "es", "french": "fr", "german": "de",
    "portuguese": "pt", "italian": "it", "russian": "ru", "japanese": "ja", "korean": "ko",
    "chinese": "zh", "arabic": "ar", "turkish": "tr", "dutch": "nl", "polish": "pl",
    "indonesian": "id", "tamil": "ta", "telugu": "te", "marathi": "mr", "bengali": "bn",
    "urdu": "ur", "gujarati": "gu", "ukrainian": "uk", "vietnamese": "vi", "thai": "th",
}


def _groq_transcribe_chunk(path: str, groq_key: str) -> tuple[list[dict], str]:
    """Return (segments, language_code) for one audio chunk (up to 4 tries)."""
    headers = {"Authorization": f"Bearer {groq_key}"}
    last = "unknown error"
    for attempt in range(4):
        try:
            with open(path, "rb") as fh:
                r = requests.post(
                    GROQ_URL,
                    headers=headers,
                    files={"file": (os.path.basename(path), fh, "audio/mpeg")},
                    data={"model": GROQ_MODEL, "response_format": "verbose_json", "temperature": "0"},
                    timeout=300,
                )
        except requests.RequestException as e:
            last = f"network error ({type(e).__name__})"
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code == 200:
            try:
                data = r.json()
                lang = str(data.get("language") or "").lower()
                return data.get("segments") or [], _WHISPER_LANGS.get(lang, lang)
            except ValueError:
                last = "invalid response from Groq"
                continue
        if r.status_code in (401, 403):
            raise _Fail("other", "the Groq API key was rejected (check that it is correct)")
        if r.status_code == 429 or r.status_code >= 500:
            last = "Groq rate limit reached" if r.status_code == 429 else f"Groq server error {r.status_code}"
            try:
                wait = float(r.headers.get("retry-after", 0)) or 5 * (attempt + 1)
            except ValueError:
                wait = 5 * (attempt + 1)
            time.sleep(min(wait, 30))
            continue
        last = f"Groq returned HTTP {r.status_code}"
        break
    raise _Fail("other", last)


def _fetch_via_whisper(video_id: str, groq_key: str, cache: dict, progress) -> tuple[list[dict], str, str, float]:
    """Download audio, split it, transcribe every piece with Groq Whisper, glue the results."""
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        raise _Fail("other", "ffmpeg was not found on this computer")
    tmp = tempfile.mkdtemp(prefix="lna_audio_")
    try:
        _progress(progress, "transcript", 40, "No captions found - downloading audio for speech-to-text...")
        audio = _download_audio(video_id, tmp, cache)
        _progress(progress, "transcript", 55, "Preparing audio...")
        chunks = _split_audio(ffmpeg, audio, tmp)
        cues: list[tuple[float, float, list[str]]] = []
        language = ""
        n = len(chunks)
        for i, ch in enumerate(chunks):
            _progress(progress, "transcript", 60 + int(35 * i / n), f"Transcribing audio {i + 1}/{n}...")
            offset = i * WHISPER_CHUNK_SECONDS  # chunk times start at 0; shift to video time
            segs, lang = _groq_transcribe_chunk(ch, groq_key)
            language = language or lang
            for seg in segs:
                if float(seg.get("no_speech_prob", 0) or 0) > 0.9:
                    continue
                s = float(seg.get("start", 0)) + offset
                e = float(seg.get("end", 0)) + offset
                cues.append((s, max(0.0, e - s), [str(seg.get("text", ""))]))
        segments = _build_segments(cues)
        if not segments:
            raise _Fail("other", "no speech was detected in the audio")
        est = max((c[0] + c[1] for c in cues), default=0.0)
        return segments, language or "en", "whisper", est
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 6. Public: get_transcript
# --------------------------------------------------------------------------- #


def get_transcript(url: str, *, groq_key: str | None = None, progress=None) -> dict:
    """Fetch and clean the transcript for a YouTube video. Raises IngestError.

    Returns {video_id, url, title, channel, duration_sec, language, source, segments}.
    """
    # Step 1: validate the link and check the disk cache
    video_id = parse_video_id(url)
    _progress(progress, "transcript", 3, "Checking the video link...")
    saved = disk_cache.get("transcript", video_id, max_age_sec=TRANSCRIPT_CACHE_DAYS * 86400)
    if isinstance(saved, dict) and saved.get("segments") and saved.get("video_id") == video_id:
        _progress(progress, "transcript", 100, f"Transcript ready ({len(saved['segments'])} segments, saved earlier).")
        return saved
    cache: dict = {}  # per-request scratch space shared by the stages (yt-dlp info, duration)
    groq_key = (groq_key or "").strip() or None

    # Step 2: title / channel / duration
    _progress(progress, "transcript", 8, "Looking up the video title...")
    title, channel, duration = _get_metadata(video_id, cache)

    # Step 3: caption stages, in order, until one works
    failures: list[_Fail] = []
    result = None
    stages = [
        ("api", 15, "Fetching captions from YouTube...", lambda: _fetch_via_api(video_id)),
        ("ytdlp", 30, "Trying another way to fetch captions...", lambda: _fetch_via_ytdlp(video_id, cache)),
    ]
    for _name, pct, msg, fetch in stages:
        _progress(progress, "transcript", pct, msg)
        try:
            result = fetch()
            break
        except _Fail as f:
            failures.append(f)
            # Private/unavailable videos won't get better with another method.
            if f.kind in ("unavailable", "invalid", "live"):
                break
        except Exception as e:  # defensive: never leak raw library errors
            failures.append(_Fail("other", f"{type(e).__name__}: {str(e)[:200]}"))

    # Step 4: speech-to-text, only with a Groq key and only if the video itself is reachable
    whisper_fail: _Fail | None = None
    hard = any(f.kind in ("unavailable", "invalid", "live") for f in failures)
    if result is None and groq_key and not hard:
        try:
            result = _fetch_via_whisper(video_id, groq_key, cache, progress)
        except _Fail as f:
            whisper_fail = f
        except Exception as e:
            whisper_fail = _Fail("other", f"{type(e).__name__}")

    if result is None:
        raise IngestError(_final_message(failures, whisper_fail, bool(groq_key)))

    # Step 5: assemble, cache and return
    segments, language, source, est_end = result
    if duration is None:
        duration = cache.get("duration")
    if duration is None and est_end:
        duration = int(round(est_end))
    _progress(progress, "transcript", 100, f"Transcript ready ({len(segments)} segments).")
    out = {
        "video_id": video_id,
        "url": _canonical_url(video_id),
        "title": title,
        "channel": channel,
        "duration_sec": duration,
        "language": language or "en",
        "source": source,
        "segments": segments,
    }
    disk_cache.put("transcript", video_id, out)
    return out


def _final_message(failures: list[_Fail], whisper_fail: _Fail | None, had_key: bool) -> str:
    """Pick the single most helpful message when every stage failed."""
    kinds = [f.kind for f in failures]
    best = max(kinds, key=lambda k: _PRIORITY.get(k, 0)) if kinds else "other"
    if whisper_fail is not None and best in ("nocaps", "other", "blocked"):
        why = whisper_fail.detail or "unknown error"
        # whisper details are produced by this module (no secrets); trim for safety
        return MSG_NO_CAPTIONS_WHISPER_FAILED.format(why=why[:200])
    if best == "nocaps" and had_key:
        return MSG_NO_CAPTIONS_WHISPER_FAILED.format(why="could not transcribe the audio.")
    return _MESSAGES.get(best, _MESSAGES["other"])
