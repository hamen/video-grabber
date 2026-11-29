"""The visual side of grab_mcp: key frames, on-screen text and contact sheets, for videos
whose sound says little (recipe videos with music only, text on screen).

Standard library only. Every child process (ffmpeg, tesseract) runs through a
grab_core.Job, so a deadline or a cancel kills it. The model that called the tool reads
the contact sheets itself: there is no local vision model.
"""
import os
import re
import shlex
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from grab_core import GrabError

SCENE = 0.25          # ffmpeg scene score that counts as a cut
GAP = 1.5             # a frame at least this often (seconds), cut or not
LONG_VIDEO = 180      # above this, decode key frames only and space the frames out
LONG_GAP_FRAMES = 120  # long videos: about this many frames over the whole length
MAX_RAW_FRAMES = 2000
HASH_DIST = 4         # dHash bits; consecutive frames closer than this are the same picture
LONG_SIDE = 768       # frames for OCR
OCR_MIN_CONF = 70
OCR_WORKERS = 4
MAX_TEXT_LINES = 200
MAX_SUBTITLE_CHARS = 20000
FRAMES_FAILED = "could not read the video frames"

# words per minute below which a transcript is too thin to describe the video
MIN_WORDS_PER_MINUTE = 40
LYRICS_REPEAT = 0.35
QUANTITY = re.compile(
    r"\d|\b(one|two|three|four|five|six|seven|eight|nine|ten|twenty|thirty|forty|fifty|"
    r"hundred|half|quarter|grams?|kilos?|cups?|spoons?|tablespoons?|teaspoons?|ounces?|"
    r"oz|ml|liters?|litres?|minutes?|seconds?|degrees?|uno|due|tre|quattro|cinque|sei|"
    r"sette|otto|nove|dieci|cento|mezzo|grammi|cucchiai[on]?|minuti|gradi)\b",
    re.IGNORECASE)


def tesseract_cmd():
    return shlex.split(os.environ.get("GRAB_TESSERACT", "tesseract"))


def ocr_langs():
    return os.environ.get("GRAB_OCR_LANGS", "eng")


def transcript_status(text, duration):
    """ok, empty, too_short (fewer than MIN_WORDS_PER_MINUTE words per minute) or
    likely_lyrics (many repeated word triples and no number or quantity)."""
    words = re.findall(r"\w+", text.lower())
    if not words:
        return "empty"
    if duration and len(words) < MIN_WORDS_PER_MINUTE * duration / 60:
        return "too_short"
    triples = list(zip(words, words[1:], words[2:]))
    if len(triples) >= 12 and not QUANTITY.search(text):
        if 1 - len(set(triples)) / len(triples) >= LYRICS_REPEAT:
            return "likely_lyrics"
    return "ok"


def subtitles(jobdir, stems=("media", "video")):
    """Plain text of the first subtitle file yt-dlp wrote (VTT or SRT), or None."""
    files = sorted(p for s in stems for ext in ("vtt", "srt")
                   for p in Path(jobdir).glob(f"{s}.*.{ext}"))
    for path in files:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines, block = [], None
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                block = None
                continue
            if block is None and line.split(" ")[0] in ("WEBVTT", "NOTE", "STYLE", "REGION"):
                block = "skip"
            if block == "skip" or "-->" in line or line.isdigit():
                continue
            line = re.sub(r"<[^>]*>", "", line).strip()
            if line and (not lines or lines[-1] != line):
                lines.append(line)
        text = "\n".join(lines)[:MAX_SUBTITLE_CHARS].strip()
        if text:
            return text
    return None


def dhash(raw):
    """64-bit difference hash of a 9x8 grey thumbnail (72 bytes, row by row)."""
    bits = 0
    for row in range(8):
        r = raw[row * 9:row * 9 + 9]
        for x in range(8):
            bits = (bits << 1) | (r[x] > r[x + 1])
    return bits


def _probe_video(path, job):
    res = job.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                   "stream=width,height,codec_type", "-of", "csv=p=0", str(path)])
    if res.returncode != 0:
        return None
    for line in res.stdout.decode("utf-8", "replace").splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 3 and "video" in parts:
            nums = [int(x) for x in parts if x.isdigit()]
            if len(nums) == 2:
                return nums[0], nums[1]
    return None


def has_video(path, job):
    """True if the file has a picture (an audio-only download has none)."""
    return _probe_video(path, job) is not None


def is_vertical(path, job):
    size = _probe_video(path, job)
    return size is None or size[1] >= size[0]


def extract_frames(media, outdir, job, duration=None, max_seconds=None):
    """[(time_s, jpg_path, dhash)] for each scene cut plus one frame every GAP seconds.
    Frames are scaled to LONG_SIDE on their long side."""
    outdir = Path(outdir)
    outdir.mkdir(mode=0o700, exist_ok=True)
    long = bool(duration and duration > LONG_VIDEO)
    gap = max(GAP, duration / LONG_GAP_FRAMES) if long else GAP
    select = f"isnan(prev_selected_t)+gt(scene\\,{SCENE})+gte(t-prev_selected_t\\,{gap})"
    scale = (f"scale='if(gt(iw,ih),{LONG_SIDE},-2)':'if(gt(iw,ih),-2,{LONG_SIDE})'")
    graph = (f"[0:v]select='{select}',showinfo,split[a][b];"
             f"[a]{scale}[big];[b]scale=9:8,format=gray[small]")
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info", "-y"]
    if long:
        cmd += ["-skip_frame", "nokey"]
    if max_seconds is not None:
        cmd += ["-t", str(max_seconds)]
    cmd += ["-i", str(media), "-an", "-filter_complex", graph,
            "-map", "[big]", "-fps_mode", "vfr", "-frames:v", str(MAX_RAW_FRAMES),
            "-q:v", "3", str(outdir / "f%05d.jpg"),
            "-map", "[small]", "-fps_mode", "vfr", "-frames:v", str(MAX_RAW_FRAMES),
            "-f", "rawvideo", str(outdir / "hash.raw")]
    res = job.run(cmd, capture_stderr=True)
    if res.returncode != 0:
        raise GrabError(FRAMES_FAILED)
    times = [float(m) for m in re.findall(
        rb"showinfo.*?pts_time:\s*(-?[0-9.]+)", res.stderr or b"")]
    jpgs = sorted(outdir.glob("f*.jpg"))
    try:
        raw = (outdir / "hash.raw").read_bytes()
    except OSError:
        raw = b""
    n = min(len(times), len(jpgs), len(raw) // 72)
    if n == 0:
        raise GrabError(FRAMES_FAILED)
    return [(round(max(times[i], 0.0), 1), jpgs[i], dhash(raw[i * 72:i * 72 + 72]))
            for i in range(n)]


def dedupe(frames, dist=HASH_DIST):
    """Drop a frame that looks like the frame kept just before it."""
    kept = []
    for f in frames:
        if not kept or bin(f[2] ^ kept[-1][2]).count("1") >= dist:
            kept.append(f)
    return kept


def spread(frames, n):
    """At most n frames, evenly over the list, first and last included."""
    if len(frames) <= n:
        return list(frames)
    if n == 1:
        return [frames[0]]
    return [frames[round(i * (len(frames) - 1) / (n - 1))] for i in range(n)]


def _ocr_lines(tsv):
    """Text lines from tesseract TSV output: words under OCR_MIN_CONF and lines that
    look like noise (few letters, mostly symbols) are dropped."""
    groups = {}
    for row in tsv.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        try:
            conf = float(cols[10])
        except ValueError:
            continue
        word = cols[11].strip()
        if conf < OCR_MIN_CONF or not word:
            continue
        groups.setdefault(tuple(cols[1:5]), []).append(word)
    lines = []
    for words in groups.values():
        good = [w for w in words if sum(c.isalnum() for c in w) >= max(2, len(w) * 0.6)
                or w.isdigit()]
        line = " ".join(good)
        letters = sum(c.isalpha() for c in line)
        if len(good) >= 2 and letters >= 4 or len(good) == 1 and letters >= 4:
            lines.append(line)
    return lines


def on_screen_text(frames, job):
    """[{"t", "text"}]: each distinct text line, with the time it first shows up.
    Empty when tesseract is not installed."""
    cmd = tesseract_cmd()
    if not shutil.which(cmd[0]):
        return []
    langs = ocr_langs()

    def one(frame):
        res = job.run(cmd + [str(frame[1]), "stdout", "-l", langs, "--psm", "11", "tsv"])
        if res.returncode != 0:
            return []
        return _ocr_lines(res.stdout.decode("utf-8", "replace"))

    with ThreadPoolExecutor(OCR_WORKERS) as pool:
        per_frame = list(pool.map(one, frames))
    seen, out = set(), []
    for frame, lines in zip(frames, per_frame):
        for line in lines:
            key = re.sub(r"\W+", "", line.lower())
            if key and key not in seen:
                seen.add(key)
                out.append({"t": frame[0], "text": line})
    return out[:MAX_TEXT_LINES]


def stamp(t):
    return f"{int(t // 60)}:{t % 60:04.1f}"


def contact_sheets(frames, outdir, job, vertical=True):
    """JPEG bytes of grid images: 4x2 tiles for a vertical video, 3x3 otherwise, each
    tile with its time written on it. Each sheet stays within 1568 px a side, the size
    the Claude apps take without scaling down."""
    outdir = Path(outdir)
    cols, rows, tile_w = (4, 2, 384) if vertical else (3, 3, 512)
    per = cols * rows
    sheets = []
    for s in range(0, len(frames), per):
        part = frames[s:s + per]
        sdir = outdir / f"sheet{s // per}"
        sdir.mkdir(mode=0o700)
        for k, (t, jpg, _) in enumerate(part):
            label = stamp(t).replace(":", "\\:")
            job.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(jpg),
                     "-vf", f"scale={tile_w}:-2,drawtext=text='{label}':x=8:y=8:"
                     "fontsize=28:fontcolor=white:box=1:boxcolor=black@0.7:boxborderw=6",
                     "-q:v", "3", str(sdir / f"t{k:03d}.jpg")], check=True)
        out = sdir / "sheet.jpg"
        layout = f"{cols}x{rows}" if len(part) == per else (
            f"{min(cols, len(part))}x{-(-len(part) // cols)}")
        job.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-framerate", "1",
                 "-i", str(sdir / "t%03d.jpg"),
                 "-vf", f"tile={layout}:padding=4:color=white", "-frames:v", "1",
                 "-q:v", "4", str(out)], check=True)
        sheets.append(out.read_bytes())
    return sheets
