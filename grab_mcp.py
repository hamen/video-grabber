#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==2.3.0"]
# ///
"""grab_mcp: the grab tool as a stdio MCP server.

One tool, grab_transcript(url, mode, max_frames): download one TikTok, Instagram, YouTube
or X video with yt-dlp, transcribe its sound with the local STT command, and return the
metadata, the subtitles (if the site has them) and the transcript. When the sound says
little (mode "auto") or when asked ("visual", "both"), it also returns the text it reads
on screen and contact sheets of key frames as images, for the calling model to look at
(grab_visual.py). No file is kept after the call.

Run: uv run grab_mcp.py   (stdio; put an HTTP proxy such as mcp-proxy in front of it)

Environment:
  GRAB_TMP          parent of the per-call job directories (default: <system temp>/grab-mcp)
  GRAB_COOKIE_FILE  optional Netscape cookies.txt; each call uses its own copy
  GRAB_STT_CMD      speech-to-text command (default: stt-file)
  GRAB_YTDLP        yt-dlp command (default: latest release through uvx)
  GRAB_TIMEOUT      seconds per call (default: 600)
  GRAB_BUSY_WAIT    seconds a call waits for the one running before it says "busy" (default: 60)
  GRAB_TESSERACT    OCR command (default: tesseract; no on-screen text if it is missing)
  GRAB_OCR_LANGS    tesseract languages (default: eng), for example eng+ita+rus
"""
import base64
import fcntl
import ipaddress
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, TypedDict
from urllib.parse import urlsplit

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, ImageContent, TextContent

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))
import grab_core  # noqa: E402
import grab_visual  # noqa: E402
from grab_core import GrabError, Stopped  # noqa: E402

# No instagr.am: yt-dlp has no extractor for it (checked with 2026.10.26).
ALLOWED_DOMAINS = ("tiktok.com", "instagram.com", "youtube.com", "youtu.be",
                   "x.com", "twitter.com")
# yt-dlp extractor names (full-match regexes) for those sites. The generic extractor is
# off, so a redirect to any other site fails instead of downloading.
EXTRACTORS = r"tiktok,vm\.tiktok,instagram,youtube,youtubeytbe,twitter"
MAX_DURATION = 1200
DECODE_CAP = MAX_DURATION + 60  # ffmpeg stops here, even if the file lies about its length
MATCH_FILTER = f"duration & duration <= {MAX_DURATION} & !is_live"
MAX_FILESIZE = "300M"
# yt-dlp skips --max-filesize when the size is not known in advance (fragmented formats):
# the file is also watched while it downloads, and checked after.
MAX_FILE_BYTES = 300 * 1024 * 1024
MAX_URL_LENGTH = 2048
MAX_JOB_BYTES = 1 << 30
MAX_FALLBACKS = 3
# Best audio-only format first (smaller download), but never TikTok's "audio" format:
# since yt-dlp 2026.11 it is the post's music track (music.playUrl), not the sound of
# the video, so a voice-over video came back as an instrumental song with no words.
# The filter applies to every site; of the allowed extractors only TikTok uses that id,
# and "/b" still gets a format with its own audio.
AUDIO_FIRST = "ba[format_id!=audio]/b"
# Frames only need the picture: no audio, and at most 1280 px a side, so a vertical 720p
# video qualifies (frames are cut to 768 px). "<=?" lets a format with no size through.
VIDEO_FIRST = "bv*[height<=?1280][width<=?1280]/b"
SUB_LANGS = "it.*,en.*,ru.*"
SUBS_FAILED = b"Unable to download video subtitles"
CHUNK_SECONDS = 300
NOT_MEDIA = (".json", ".vtt", ".srt", ".part", ".ytdl", ".txt")
MODES = ("auto", "audio", "visual", "both")
DEFAULT_MODE = "auto"
DEFAULT_FRAMES = 24
MAX_FRAMES = 48

URL_NOT_ALLOWED = "URL not allowed: give an https link to a TikTok, Instagram, YouTube or X video"
NEEDS_LOGIN = "video needs a login"
UNAVAILABLE = ("the site does not give this video to the server (removed, or blocked for its "
               "region or IP address): a login or a retry does not help")
TOO_LONG = "too long: the video is over 20 minutes, live, of unknown length, or over 300 MB"
DOWNLOAD_FAILED = "download failed"
NO_AUDIO = "no usable audio"
TRANSCRIBE_FAILED = "transcription failed"
BAD_MODE = 'mode must be "auto", "audio", "visual" or "both"'
BAD_FRAMES = f"max_frames must be a whole number from 1 to {MAX_FRAMES}"
BUSY = "busy: another video is in progress, try again in a minute"
TIMED_OUT = "timed out"
INTERNAL = "internal error"

LOGIN_HINT = re.compile(r"log ?in|sign in|cookies|private|age.restricted|confirm your age",
                        re.IGNORECASE)
# yt-dlp's TikTok errors for one refused video; the login itself is fine. Checked before
# LOGIN_HINT, whose words can also be in the advice that yt-dlp adds to an error.
UNAVAILABLE_HINT = re.compile(r"\[TikTok\][^\n]*(IP address is blocked|video not available)",
                              re.IGNORECASE)


def log(msg):
    print(f"grab_mcp: {msg}", file=sys.stderr, flush=True)


def check_url(url):
    """Return the URL if it may be downloaded, else raise GrabError(URL_NOT_ALLOWED).

    https only; the host is one of ALLOWED_DOMAINS or a subdomain of one; no user info,
    no port, no IP literal; at most MAX_URL_LENGTH characters."""
    if (not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH
            or url.startswith("-") or any(c.isspace() or ord(c) < 32 or c == "\\" for c in url)):
        raise GrabError(URL_NOT_ALLOWED)
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        host = host.encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        raise GrabError(URL_NOT_ALLOWED) from None
    if parts.scheme != "https" or "@" in parts.netloc or ":" in parts.netloc or not host:
        raise GrabError(URL_NOT_ALLOWED)
    try:
        ipaddress.ip_address(host)
        raise GrabError(URL_NOT_ALLOWED)
    except ValueError:
        pass
    if not any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS):
        raise GrabError(URL_NOT_ALLOWED)
    return url


def job_bytes(jobdir):
    return sum(p.stat().st_size for p in Path(jobdir).rglob("*") if p.is_file())


def check_space(jobdir):
    if job_bytes(jobdir) > MAX_JOB_BYTES:
        raise GrabError(TOO_LONG)


def copy_cookies(jobdir):
    """A private copy of $GRAB_COOKIE_FILE in the job dir (yt-dlp rewrites the file it
    uses), or None when there is no cookie file."""
    src = os.environ.get("GRAB_COOKIE_FILE")
    if not src:
        return None
    src = os.path.expanduser(src)
    dst = Path(jobdir) / "cookies.txt"
    try:
        with open(src, "rb") as f:
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(f, out)
    except OSError:
        log("cookie file not readable: going on without cookies")
        dst.unlink(missing_ok=True)
        return None
    return dst


def ytdlp_argv(url, jobdir, fmt, cookies, stem="media", subs=False):
    cmd = grab_core.ytdlp_cmd() + [
        "--ignore-config", "--quiet", "--no-warnings", "--no-progress", "--no-simulate",
        # A post with several videos (Instagram carousel, X) is a playlist even with
        # --no-playlist: take the first entry only, and no playlist info JSON, so one
        # media file and one media.info.json describe the same video.
        "--no-playlist", "--playlist-items", "1", "--no-write-playlist-metafiles",
        "--use-extractors", EXTRACTORS, "--match-filters", MATCH_FILTER,
        "--max-filesize", MAX_FILESIZE, "-f", fmt, "--write-info-json",
        "-o", f"{jobdir}/{stem}.%(ext)s", "--print", "after_move:filepath",
    ]
    if subs:
        cmd += ["--write-subs", "--write-auto-subs", "--sub-langs", SUB_LANGS,
                "--sub-format", "vtt/srt/best"]
    if cookies:
        cmd += ["--cookies", str(cookies)]
    return cmd + ["--", url]


def media_bytes(jobdir, stem="media"):
    """Bytes of the media file(s) in jobdir, partial downloads included."""
    return sum(p.stat().st_size for p in Path(jobdir).glob(f"{stem}*")
               if p.is_file() and not p.name.endswith(".info.json"))


def watch_media(jobdir, stem="media"):
    if media_bytes(jobdir, stem) > MAX_FILE_BYTES:
        raise GrabError(TOO_LONG)


def download(url, jobdir, job, fmt, cookies, stem="media", subs=False):
    """Path of the downloaded file inside jobdir, or GrabError with a short message.

    With subs, also the site's subtitles. A failed subtitle download stops the whole
    yt-dlp run (it raises DownloadError in the default error mode): then the run is
    done again without subtitles."""
    check_space(jobdir)
    res = job.run(ytdlp_argv(url, jobdir, fmt, cookies, stem, subs), capture_stderr=True,
                  watch=lambda: watch_media(jobdir, stem))
    if subs and res.returncode != 0 and SUBS_FAILED in res.stderr:
        log("subtitles failed: downloading without them")
        res = job.run(ytdlp_argv(url, jobdir, fmt, cookies, stem), capture_stderr=True,
                      watch=lambda: watch_media(jobdir, stem))
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace")
        if UNAVAILABLE_HINT.search(err):
            raise GrabError(UNAVAILABLE)
        raise GrabError(NEEDS_LOGIN if LOGIN_HINT.search(err) else DOWNLOAD_FAILED)
    lines = [l for l in res.stdout.decode("utf-8", "replace").splitlines() if l.strip()]
    if not lines:  # yt-dlp skips a video that fails --match-filters or --max-filesize
        raise GrabError(TOO_LONG)
    media = Path(lines[-1]).resolve()
    if media.parent != Path(jobdir).resolve() or not media.is_file():
        raise GrabError(DOWNLOAD_FAILED)
    if media.stat().st_size > MAX_FILE_BYTES:
        raise GrabError(TOO_LONG)
    return media


def full_audio(media, jobdir, job):
    """True if the file has an audio track that covers the video, and also covers the
    length in the info JSON (an audio-only file has no video length to compare with:
    TikTok can serve a 2-second audio stub for an 11-minute video)."""
    if grab_core.audio_status(media, job, DECODE_CAP) != "ok":
        return False
    duration = metadata(jobdir)["duration_s"]
    if not duration:
        return True
    return (grab_core.decoded_audio_seconds(media, job, DECODE_CAP)
            >= grab_core.MIN_AUDIO_RATIO * duration)


def media_with_audio(url, jobdir, job, cookies):
    """Download the audio first; if it is missing or cut, try formats with their own audio."""
    media = download(url, jobdir, job, AUDIO_FIRST, cookies, subs=True)
    try:
        if full_audio(media, jobdir, job):
            return media
    except (OSError, ValueError, grab_core.subprocess.CalledProcessError):
        pass
    info = Path(jobdir) / "media.info.json"
    fallbacks = list(dict.fromkeys(["b"] + grab_core.combined_formats(info)))[:MAX_FALLBACKS]
    for fmt in fallbacks:
        job.check()
        media.unlink(missing_ok=True)  # yt-dlp skips a file that is already there
        try:
            media = download(url, jobdir, job, fmt, cookies)
            if full_audio(media, jobdir, job):
                return media
        except Stopped:
            raise
        except (GrabError, OSError, ValueError, grab_core.subprocess.CalledProcessError):
            continue
    raise GrabError(NO_AUDIO)


class ScreenText(TypedDict):
    t: float
    text: str


class Visual(TypedDict):
    frames_s: list[float]
    on_screen_text: list[ScreenText]
    contact_sheets: int


class Transcript(TypedDict):
    title: str | None
    uploader: str | None
    duration_s: float | None
    upload_date: str | None
    webpage_url: str | None
    description: str | None
    subtitles: str | None
    transcript: str
    transcript_status: str
    visual: Visual | None


def metadata(jobdir):
    info = {}
    for stem in ("media", "video"):
        try:
            info = json.loads((Path(jobdir) / f"{stem}.info.json").read_text())
            break
        except (OSError, ValueError):
            continue
    if not isinstance(info, dict):
        info = {}
    text = lambda k: info.get(k) if isinstance(info.get(k), str) else None
    duration = info.get("duration")
    return {
        "title": text("title"),
        "uploader": text("uploader") or text("channel") or text("uploader_id"),
        "duration_s": float(duration) if isinstance(duration, (int, float)) else None,
        "upload_date": text("upload_date"),
        "webpage_url": text("webpage_url"),
        "description": text("description"),
    }


def lock_root(root):
    """Take an exclusive lock on root/.lock and keep it for the life of the process.
    Returns the lock fd, or None if another server process holds it. Raises ValueError
    if root is a symlink or belongs to another user: the startup sweep must not delete
    job-* dirs in a directory that someone else chose."""
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(root)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise ValueError("GRAB_TMP must be a directory of this user, not a symlink")
    os.chmod(root, 0o700)
    fd = os.open(root / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def sweep_stale_jobs(root):
    """Remove job dirs that a killed server left behind (they can hold a cookie copy).
    Call it only while holding lock_root(root), before the first call: this process
    runs one job at a time, so no job dir under root belongs to a live call then.
    Returns (removed, failed)."""
    root = Path(root)
    removed = failed = 0
    if not root.is_dir():
        return removed, failed
    for d in root.glob("job-*"):
        if not d.is_dir() or d.is_symlink():
            continue
        try:
            shutil.rmtree(d)
            removed += 1
        except OSError as e:
            log(f"cannot remove a stale job dir ({type(e).__name__})")
            failed += 1
    return removed, failed


def audio_part(url, jobdir, job, cookies, need_audio):
    """(media path or None, transcript, transcript_status). Without need_audio, a video
    with no usable audio gives status "no_audio" instead of the NO_AUDIO error."""
    try:
        media = media_with_audio(url, jobdir, job, cookies)
    except GrabError as e:
        # A video with no sound at all can have no format that "ba/b" accepts: yt-dlp
        # then fails the download. The visual part tries again, and reports a real
        # download failure itself.
        if isinstance(e, Stopped) or str(e) not in (NO_AUDIO, DOWNLOAD_FAILED) or need_audio:
            raise
        return None, "", "no_audio"
    job.check()
    check_space(jobdir)
    try:
        text = grab_core.transcribe(media, CHUNK_SECONDS, job, tmp_root=jobdir,
                                    max_seconds=DECODE_CAP)
    except Stopped:
        raise
    except (GrabError, OSError, grab_core.subprocess.CalledProcessError):
        raise GrabError(TRANSCRIBE_FAILED) from None
    job.check()
    text = text.strip()
    return media, text, grab_visual.transcript_status(text, metadata(jobdir)["duration_s"])


def visual_part(url, jobdir, job, cookies, media, max_frames):
    """(Visual, [JPEG bytes of each contact sheet]). Reuses a file that the audio part
    downloaded when it has a picture (also one that had no usable audio)."""
    done = [media] if media is not None else sorted(
        p for p in Path(jobdir).glob("media.*") if p.suffix not in NOT_MEDIA)
    media = next((m for m in done if m.is_file() and grab_visual.has_video(m, job)), None)
    if media is None:
        first = not (Path(jobdir) / "media.info.json").exists()
        media = download(url, jobdir, job, VIDEO_FIRST, cookies, stem="video", subs=first)
    job.check()
    check_space(jobdir)
    try:
        frames = grab_visual.extract_frames(media, jobdir / "frames", job,
                                            metadata(jobdir)["duration_s"], DECODE_CAP)
        frames = grab_visual.spread(grab_visual.dedupe(frames), max_frames)
        check_space(jobdir)
        text = grab_visual.on_screen_text(frames, job)
        sheets = grab_visual.contact_sheets(frames, jobdir, job,
                                            grab_visual.is_vertical(frames[0][1], job))
    except (Stopped, GrabError):
        raise
    except (OSError, ValueError, grab_core.subprocess.CalledProcessError):
        raise GrabError(grab_visual.FRAMES_FAILED) from None
    job.check()
    return {"frames_s": [f[0] for f in frames], "on_screen_text": text,
            "contact_sheets": len(sheets)}, sheets


def run_job(url, job, root, mode="auto", max_frames=DEFAULT_FRAMES):
    """The whole call, blocking: download, transcription, frames, cleanup.
    Returns (Transcript, [JPEG bytes of each contact sheet])."""
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    jobdir = Path(tempfile.mkdtemp(prefix="job-", dir=root))  # mode 0700
    try:
        cookies = copy_cookies(jobdir)
        media, text, status = None, "", "skipped"
        if mode != "visual":
            media, text, status = audio_part(url, jobdir, job, cookies, mode == "audio")
        visual, sheets = None, []
        if mode in ("visual", "both") or (mode == "auto" and status != "ok"):
            try:
                visual, sheets = visual_part(url, jobdir, job, cookies, media, max_frames)
            except Stopped:
                raise
            except GrabError as e:
                if not text:  # nothing else to give back
                    raise
                log(f"visual part failed, returning the transcript only: {e}")
        result = {**metadata(jobdir), "subtitles": grab_visual.subtitles(jobdir),
                  "transcript": text, "transcript_status": status, "visual": visual}
        return result, sheets
    finally:
        job.kill_all()
        shutil.rmtree(jobdir, ignore_errors=True)


TIMEOUT = float(os.environ.get("GRAB_TIMEOUT", "600"))
BUSY_WAIT = float(os.environ.get("GRAB_BUSY_WAIT", "60"))
ROOT = os.environ.get("GRAB_TMP") or os.path.join(tempfile.gettempdir(), "grab-mcp")

mcp = MCPServer("grab")
_lock = anyio.Lock()


async def run_in_thread(url, job, mode=DEFAULT_MODE, max_frames=DEFAULT_FRAMES):
    """run_job in a worker thread. On a cancel, kill the children and wait until the
    worker has cleaned up, so the caller frees the lock only after the job dir is gone.
    A worker that has not started yet when the cancel comes never starts."""
    done = threading.Event()
    gate = threading.Lock()
    state = {"started": False, "abandoned": False}

    def work():
        with gate:
            if state["abandoned"]:
                return None
            state["started"] = True
        try:
            return run_job(url, job, ROOT, mode, max_frames)
        finally:
            done.set()

    try:
        return await anyio.to_thread.run_sync(work, abandon_on_cancel=True)
    except anyio.get_cancelled_exc_class():
        job.cancel()
        with gate:
            state["abandoned"] = True
            started = state["started"]
        if started:
            with anyio.CancelScope(shield=True):
                while not done.is_set():
                    await anyio.sleep(0.05)
        log("call cancelled")
        raise


def to_call_result(result, sheets):
    """The JSON as text (for clients that read only content) plus one image per sheet."""
    content = [TextContent(text=json.dumps(result, ensure_ascii=False))]
    content += [ImageContent(data=base64.b64encode(j).decode("ascii"), mime_type="image/jpeg")
                for j in sheets]
    return CallToolResult(content=content, structured_content=result)


@mcp.tool()
async def grab_transcript(url: str, mode: str = DEFAULT_MODE,
                          max_frames: int = DEFAULT_FRAMES) -> Annotated[CallToolResult,
                                                                          Transcript]:
    """Download one TikTok, Instagram, YouTube or X video (https link, at most 20 minutes)
    and return its title, uploader, duration, upload date, description, subtitles (when
    the site has them) and transcript. The transcript comes from local speech-to-text, so
    names and rare words can be wrong; transcript_status says if it is usable: ok, empty,
    too_short, likely_lyrics (a song, not speech), no_audio or skipped.

    mode: "auto" (default) adds the visual part when transcript_status is not ok;
    "audio" never does; "visual" skips the sound; "both" does both.
    The visual part has the text read on screen (OCR, with the time in seconds it first
    shows) and, as images after the JSON, contact sheets of up to max_frames key frames
    (default 24), each frame labelled with its time (m:ss.s). Look at the sheets to
    describe the video, for example the steps, ingredients and amounts of a recipe.
    One video at a time; a call can take a minute."""
    try:
        url = check_url(url)
    except GrabError as e:
        raise ToolError(str(e)) from None
    if mode not in MODES:
        raise ToolError(BAD_MODE)
    if isinstance(max_frames, bool) or not isinstance(max_frames, int) or not (
            1 <= max_frames <= MAX_FRAMES):
        raise ToolError(BAD_FRAMES)
    acquired = False
    try:
        try:
            with anyio.fail_after(BUSY_WAIT):
                await _lock.acquire()
                acquired = True
        except TimeoutError:
            raise ToolError(BUSY) from None
        started = time.monotonic()
        try:
            result, sheets = await run_in_thread(url, grab_core.Job(TIMEOUT), mode, max_frames)
        except Stopped:
            log(f"call timed out after {time.monotonic() - started:.0f} s")
            raise ToolError(TIMED_OUT) from None
        except GrabError as e:
            log(f"call failed: {e}")
            raise ToolError(str(e)) from None
        except Exception as e:  # never forward a message that can hold a path
            log(f"call failed: unexpected {type(e).__name__}")
            raise ToolError(INTERNAL) from None
        log(f"call done in {time.monotonic() - started:.0f} s ({mode}, "
            f"{result['transcript_status']}, {len(sheets)} sheets)")
        return to_call_result(result, sheets)
    finally:
        if acquired:
            _lock.release()


if __name__ == "__main__":
    # One server per GRAB_TMP. A second one that ran without the lock could later have its
    # live job dir swept by a third server that gets the lock after the first one exits.
    try:
        _root_lock = lock_root(ROOT)
    except ValueError as e:
        log(f"{e}: refusing to start")
        sys.exit(1)
    if _root_lock is None:
        log("another server holds the GRAB_TMP lock: refusing to start")
        sys.exit(1)
    removed, failed = sweep_stale_jobs(ROOT)
    if removed or failed:
        log(f"stale job dirs: {removed} removed, {failed} not removed")
    mcp.run()
