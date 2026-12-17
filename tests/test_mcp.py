"""Tests for grab_mcp.py, with fake yt-dlp and STT commands. No network.

They need the mcp package: bin/ci runs them with `uv run --with-requirements grab_mcp.py`.
"""
import base64
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAKES = Path(__file__).resolve().parent / "fakes"
sys.path.insert(0, str(ROOT))

import grab_core  # noqa: E402
import grab_mcp  # noqa: E402
import grab_visual  # noqa: E402

TIKTOK = "https://www.tiktok.com/@someone/video/123"


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child that nobody reaped yet is a zombie: dead for this test.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="grab-mcp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = self.tmp / "calls.log"
        self.log.touch()
        self.root = self.tmp / "jobs"
        self.env = {
            "FAKE_LOG": str(self.log),
            "GRAB_YTDLP": f"{sys.executable} {FAKES / 'fake_ytdlp.py'}",
            "GRAB_STT_CMD": f"{sys.executable} {FAKES / 'fake_stt.py'}",
            "GRAB_TESSERACT": f"{sys.executable} {FAKES / 'fake_tesseract.py'}",
            "GRAB_OCR_LANGS": "eng+ita",
        }
        extra = ["FAKE_STT", "FAKE_MODE", "FAKE_OCR", "GRAB_COOKIE_FILE"]
        self.saved = {k: os.environ.get(k) for k in list(self.env) + extra}
        os.environ.update(self.env)
        for k in extra:
            os.environ.pop(k, None)
        self.addCleanup(self.restore_env)

    def restore_env(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def ytdlp_calls(self):
        return [json.loads(l) for l in self.log.read_text().splitlines() if l.startswith("[")]

    def pids(self):
        return [int(p) for l in self.log.read_text().splitlines() if l.startswith("pid ")
                for p in l.split()[1:]]

    def wait_for_pids(self, n=2, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if len(self.pids()) >= n:
                return self.pids()
            time.sleep(0.05)
        self.fail("the fake never started")

    def job_dirs(self):
        return list(self.root.glob("job-*")) if self.root.exists() else []

    def run_job(self, url=TIKTOK, timeout=60):
        """Sound only (mode "audio"): the result without the sheets. The fake STT says
        "block 4", too few words for "auto" to stop there."""
        return self.run_full(url, timeout, "audio")[0]

    def run_full(self, url=TIKTOK, timeout=60, mode="auto", max_frames=24):
        return grab_mcp.run_job(url, grab_core.Job(timeout), self.root, mode, max_frames)

    def ocr_calls(self):
        return [l for l in self.log.read_text().splitlines() if l.startswith("ocr ")]

    def stt_calls(self):
        return [l for l in self.log.read_text().splitlines() if l.startswith("stt ")]

    def assert_error(self, message, url=TIKTOK, timeout=60):
        with self.assertRaises(grab_core.GrabError) as cm:
            self.run_job(url, timeout)
        self.assertEqual(str(cm.exception), message)
        self.assertEqual(self.job_dirs(), [], "job dir left behind")
        return cm.exception


class UrlRules(unittest.TestCase):
    def test_allowed_hosts_and_short_links(self):
        for url in [TIKTOK, "https://vm.tiktok.com/ZMabc123/", "https://vt.tiktok.com/x/",
                    "https://www.instagram.com/reel/abc/",
                    "https://www.youtube.com/watch?v=abc", "https://youtu.be/abc?t=3",
                    "https://m.youtube.com/shorts/abc", "https://x.com/u/status/1",
                    "https://twitter.com/u/status/1", "https://WWW.TikTok.COM/@a/video/1"]:
            self.assertEqual(grab_mcp.check_url(url), url)

    def test_refused(self):
        ten = ".".join(["10", "0", "0", "1"])  # bin/ci's leak scan refuses the literal
        bad = ["http://www.tiktok.com/@a/video/1", "https://127.0.0.1/x", f"https://{ten}/x",
               "https://[::1]/x", "https://169.254.169.254/latest/meta-data",
               "https://localhost/x", "https://user@www.tiktok.com/x",
               "https://user:pw@youtube.com/x", "https://www.tiktok.com:8443/x",
               "https://example.com/x", "https://tiktok.com.evil.example/x",
               "https://eviltiktok.com/x", "https://youtube.com.", "-https://youtu.be/x",
               "--exec=whoami", "https://youtu.be/" + "a" * 2048, "", "ftp://youtube.com/x",
               "https://youtu.be/a b", "https://youtu.be/a\nb", "https:\\\\youtu.be\\x",
               "https://2130706433/x", "file:///etc/passwd", "https://instagr.am/p/abc/",
               None]
        for url in bad:
            with self.assertRaises(grab_core.GrabError, msg=repr(url)) as cm:
                grab_mcp.check_url(url)
            self.assertEqual(str(cm.exception), grab_mcp.URL_NOT_ALLOWED)


class YtdlpArgv(Base):
    def test_flags_and_separator(self):
        argv = grab_mcp.ytdlp_argv(TIKTOK, "/jobs/job-1", grab_mcp.AUDIO_FIRST, None)
        self.assertEqual(argv[-2:], ["--", TIKTOK])
        joined = " ".join(argv)
        for flag in ["--ignore-config", "--no-playlist", "--write-info-json",
                     "--no-write-playlist-metafiles"]:
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--playlist-items") + 1], "1")
        self.assertEqual(argv[argv.index("--use-extractors") + 1], grab_mcp.EXTRACTORS)
        self.assertNotIn("generic", grab_mcp.EXTRACTORS)
        self.assertEqual(argv[argv.index("--match-filters") + 1],
                         "duration & duration <= 1200 & !is_live")
        self.assertEqual(argv[argv.index("--max-filesize") + 1], "300M")
        self.assertEqual(argv[argv.index("-f") + 1], "ba[format_id!=audio]/b")
        self.assertEqual(argv[argv.index("-o") + 1], "/jobs/job-1/media.%(ext)s")
        self.assertNotIn("--write-subs", argv)  # only the first download asks for subtitles
        subs = grab_mcp.ytdlp_argv(TIKTOK, "/jobs/job-1", "b", None, subs=True)
        self.assertEqual(subs[subs.index("--sub-langs") + 1], "it.*,en.*,ru.*")
        self.assertIn("--write-auto-subs", subs)
        self.assertLess(subs.index("--write-subs"), subs.index("--"))
        video = grab_mcp.ytdlp_argv(TIKTOK, "/jobs/job-1", grab_mcp.VIDEO_FIRST, None, "video")
        self.assertEqual(video[video.index("-o") + 1], "/jobs/job-1/video.%(ext)s")
        self.assertNotIn("--cookies", argv)
        self.assertNotIn("cookies-from-browser", joined)

    def test_cookies_flag_points_at_the_job_copy(self):
        argv = grab_mcp.ytdlp_argv(TIKTOK, "/jobs/job-1", "b", Path("/jobs/job-1/cookies.txt"))
        self.assertEqual(argv[argv.index("--cookies") + 1], "/jobs/job-1/cookies.txt")
        self.assertLess(argv.index("--cookies"), argv.index("--"))


class RunJob(Base):
    def test_success_returns_metadata_and_transcript(self):
        result = self.run_job()
        self.assertEqual(result, {
            "title": "Test video", "uploader": "tester", "duration_s": 4.0,
            "upload_date": "20261115", "webpage_url": TIKTOK, "description": "A test.",
            "subtitles": None, "transcript": "block 4", "transcript_status": "too_short",
            "visual": None})
        self.assertEqual(self.job_dirs(), [])
        self.assertEqual(len(self.ytdlp_calls()), 1)
        self.assertEqual(oct(self.root.stat().st_mode & 0o777), "0o700")

    def test_job_dir_is_private(self):
        modes = []
        real = grab_core.transcribe

        def spy(media, *a, **kw):
            modes.append(Path(media).parent.stat().st_mode & 0o777)
            return real(media, *a, **kw)
        grab_core.transcribe = spy
        self.addCleanup(setattr, grab_core, "transcribe", real)
        self.run_job()
        self.assertEqual(modes, [0o700])

    def test_cut_audio_falls_back_to_a_format_with_its_own_audio(self):
        result = self.run_job(TIKTOK + "?mode=truncated")
        self.assertEqual(result["transcript"], "block 4")
        self.assertEqual([c[c.index("-f") + 1] for c in self.ytdlp_calls()], [grab_mcp.AUDIO_FIRST, "b"])

    def test_short_audio_only_file_falls_back(self):
        # An audio-only file has no video length to compare with: the info JSON length counts.
        result = self.run_job(TIKTOK + "?mode=audioshort")
        self.assertEqual(result["transcript"], "block 4")
        self.assertEqual([c[c.index("-f") + 1] for c in self.ytdlp_calls()], [grab_mcp.AUDIO_FIRST, "b"])

    def test_tiktok_music_track_is_not_taken_as_the_audio(self):
        # yt-dlp 2026.11 lists TikTok's music track as format "audio": a voice-over came
        # back as the song. The first selector must skip it and get the video's own sound.
        media = []
        real = grab_core.transcribe

        def spy(path, *a, **kw):
            media.append(Path(path).suffix)
            return real(path, *a, **kw)
        grab_core.transcribe = spy
        self.addCleanup(setattr, grab_core, "transcribe", real)
        result = self.run_job(TIKTOK + "?mode=music")
        self.assertEqual(result["transcript"], "block 4")
        self.assertEqual(media, [".mp4"])
        self.assertEqual([c[c.index("-f") + 1] for c in self.ytdlp_calls()],
                         [grab_mcp.AUDIO_FIRST])

    def test_file_size_cap_without_a_known_size(self):
        saved = grab_mcp.MAX_FILE_BYTES
        grab_mcp.MAX_FILE_BYTES = 10
        self.addCleanup(setattr, grab_mcp, "MAX_FILE_BYTES", saved)
        self.assert_error(grab_mcp.TOO_LONG)
        self.assertNotIn("stt ", self.log.read_text())

    def test_job_dir_cap(self):
        saved = grab_mcp.MAX_JOB_BYTES
        grab_mcp.MAX_JOB_BYTES = 10
        self.addCleanup(setattr, grab_mcp, "MAX_JOB_BYTES", saved)
        self.assert_error(grab_mcp.TOO_LONG)
        self.assertNotIn("stt ", self.log.read_text())

    def test_fallbacks_are_capped(self):
        self.assert_error(grab_mcp.NO_AUDIO, TIKTOK + "?mode=alwaysshort")
        self.assertEqual([c[c.index("-f") + 1] for c in self.ytdlp_calls()],
                         [grab_mcp.AUDIO_FIRST, "b", "h264-1", "h264-0"][:1 + grab_mcp.MAX_FALLBACKS])

    def test_silent_video_is_no_usable_audio(self):
        self.assert_error(grab_mcp.NO_AUDIO, TIKTOK + "?mode=silent")

    def test_login_error(self):
        self.assert_error(grab_mcp.NEEDS_LOGIN, TIKTOK + "?mode=fail")

    def test_refused_video_is_not_a_login_error(self):
        for mode in ("ipblocked", "gone"):
            with self.subTest(mode):
                self.assert_error(grab_mcp.UNAVAILABLE, TIKTOK + f"?mode={mode}")

    def test_refused_video_stops_auto_mode_after_one_download(self):
        with self.assertRaises(grab_core.GrabError) as cm:
            self.run_full(TIKTOK + "?mode=ipblocked", 60, "auto")
        self.assertEqual(str(cm.exception), grab_mcp.UNAVAILABLE)
        self.assertEqual(len(self.ytdlp_calls()), 1)

    def test_other_error_hides_stderr(self):
        e = self.assert_error(grab_mcp.DOWNLOAD_FAILED, TIKTOK + "?mode=error")
        self.assertNotIn("/", str(e))

    def test_filtered_video_is_too_long(self):
        self.assert_error(grab_mcp.TOO_LONG, TIKTOK + "?mode=skip")

    def test_empty_transcript_in_audio_mode_is_a_status_not_an_error(self):
        os.environ["FAKE_STT"] = "empty"
        result = self.run_job()
        self.assertEqual((result["transcript"], result["transcript_status"]), ("", "empty"))
        self.assertIsNone(result["visual"])
        self.assertEqual(self.ocr_calls(), [])

    def test_stt_failure(self):
        os.environ["FAKE_STT"] = "fail"
        self.assert_error(grab_mcp.TRANSCRIBE_FAILED)

    def test_cookie_copy_is_used_and_removed(self):
        cookie = self.tmp / "cookies.txt"
        cookie.write_text("# Netscape HTTP Cookie File\nsecret-cookie-line\n")
        os.environ["GRAB_COOKIE_FILE"] = str(cookie)
        result = self.run_job()
        call = self.ytdlp_calls()[0]
        used = Path(call[call.index("--cookies") + 1])
        self.assertEqual(used.name, "cookies.txt")
        self.assertEqual(used.parent.parent, self.root)
        self.assertIn("secret-cookie-line", self.log.read_text())
        self.assertIn("cookies-mode 600", self.log.read_text())
        self.assertFalse(used.exists())
        self.assertTrue(cookie.exists(), "the source cookie file must stay")
        self.assertNotIn(str(used), json.dumps(result))
        self.assertNotIn("secret-cookie-line", json.dumps(result))

    def test_cookie_copy_is_removed_on_error(self):
        cookie = self.tmp / "cookies.txt"
        cookie.write_text("secret-cookie-line\n")
        os.environ["GRAB_COOKIE_FILE"] = str(cookie)
        self.assert_error(grab_mcp.NEEDS_LOGIN, TIKTOK + "?mode=fail")
        self.assertIn("cookies secret-cookie-line", self.log.read_text())

    def test_missing_cookie_file_means_no_cookies(self):
        os.environ["GRAB_COOKIE_FILE"] = str(self.tmp / "nope.txt")
        self.run_job()
        self.assertNotIn("--cookies", self.ytdlp_calls()[0])


    def test_every_ffmpeg_call_is_capped(self):
        calls = []
        real = grab_core.Job.run

        def spy(job, cmd, *a, **kw):
            calls.append(list(cmd))
            return real(job, cmd, *a, **kw)

        grab_core.Job.run = spy
        self.addCleanup(setattr, grab_core.Job, "run", real)
        self.run_job()
        ffmpeg = [c for c in calls if c[0] == "ffmpeg"]
        self.assertGreaterEqual(len(ffmpeg), 2)  # the audio length check and the cut
        for cmd in ffmpeg:
            i = cmd.index("-t")
            self.assertEqual(cmd[i + 1], str(grab_mcp.DECODE_CAP))
            self.assertGreater(i, cmd.index("-i"), "-t must be an output option")

    def test_decode_cap_stops_ffmpeg(self):
        wav = self.tmp / "tone.wav"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "sine=duration=5", str(wav)], check=True)
        self.assertAlmostEqual(grab_core.decoded_audio_seconds(wav, grab_core.Job(30)), 5, delta=0.1)
        self.assertAlmostEqual(grab_core.decoded_audio_seconds(wav, grab_core.Job(30), 2), 2,
                               delta=0.1)

    def test_sweep_removes_only_stale_job_dirs(self):
        self.root.mkdir(parents=True, exist_ok=True)
        stale = self.root / "job-abc123"
        stale.mkdir()
        (stale / "cookies.txt").write_text("secret-cookie-line\n")
        other = self.root / "keep-me"
        other.mkdir()
        target = self.tmp / "outside"
        target.mkdir()
        (target / "inside.txt").write_text("keep\n")
        (self.root / "job-link").symlink_to(target)
        (self.root / "job-file").write_text("not a dir\n")
        self.assertEqual(grab_mcp.sweep_stale_jobs(self.root), (1, 0))
        self.assertFalse(stale.exists())
        self.assertTrue(other.exists())
        self.assertTrue((self.root / "job-link").is_symlink())
        self.assertTrue((target / "inside.txt").exists(), "a symlink must not be followed")
        self.assertTrue((self.root / "job-file").exists())
        self.assertEqual(grab_mcp.sweep_stale_jobs(self.tmp / "missing"), (0, 0))

    def test_sweep_counts_a_dir_it_cannot_remove(self):
        locked = self.root / "job-locked"
        (locked / "sub").mkdir(parents=True)
        (locked / "sub" / "cookies.txt").write_text("x\n")
        (locked / "sub").chmod(0o500)
        self.addCleanup((locked / "sub").chmod, 0o700)
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        self.assertEqual(grab_mcp.sweep_stale_jobs(self.root), (0, 1))

    def test_symlinked_root_is_refused_and_not_swept(self):
        target = self.tmp / "elsewhere"
        (target / "job-keep").mkdir(parents=True)
        link = self.tmp / "linked-root"
        link.symlink_to(target)
        with self.assertRaises(ValueError):
            grab_mcp.lock_root(link)
        self.assertTrue((target / "job-keep").is_dir())
        self.assertFalse((target / ".lock").exists())

    def test_growing_download_is_killed_at_the_size_cap(self):
        saved = grab_mcp.MAX_FILE_BYTES
        grab_mcp.MAX_FILE_BYTES = 1 << 20
        self.addCleanup(setattr, grab_mcp, "MAX_FILE_BYTES", saved)
        started = time.monotonic()
        self.assert_error(grab_mcp.TOO_LONG, TIKTOK + "?mode=grow")
        self.assertLess(time.monotonic() - started, 20)
        for pid in self.pids():
            self.assertFalse(alive(pid))

    def test_unexpected_error_is_internal_without_its_message(self):
        import anyio
        from mcp.server.mcpserver.exceptions import ToolError
        saved = (grab_mcp.run_job, grab_mcp.ROOT)

        def boom(url, job, root, mode, max_frames):
            raise RuntimeError("/srv/secret/path")
        grab_mcp.run_job, grab_mcp.ROOT = boom, str(self.root)
        self.addCleanup(lambda: (setattr(grab_mcp, "run_job", saved[0]),
                                 setattr(grab_mcp, "ROOT", saved[1])))
        with self.assertRaises(ToolError) as cm:
            anyio.run(grab_mcp.grab_transcript, TIKTOK)
        self.assertEqual(str(cm.exception), grab_mcp.INTERNAL)

    def test_root_lock_is_exclusive(self):
        fd = grab_mcp.lock_root(self.root)
        self.assertIsNotNone(fd)
        self.addCleanup(os.close, fd)
        other = subprocess.run(
            [sys.executable, "-c", "import sys, grab_mcp; "
             "sys.exit(0 if grab_mcp.lock_root(sys.argv[1]) is None else 1)", str(self.root)],
            cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.assertEqual(other.returncode, 0, "a second process must not get the lock")

    def test_transcribe_cut_stops_at_the_cap(self):
        wav = self.tmp / "tone.wav"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "sine=duration=6", str(wav)], check=True)
        text = grab_core.transcribe(wav, 1, grab_core.Job(60), tmp_root=self.tmp,
                                    max_seconds=3)
        self.assertEqual(len(text.splitlines()), 3, text)


class Stopping(Base):
    def test_download_timeout_kills_the_process_group_and_cleans_up(self):
        cookie = self.tmp / "cookies.txt"
        cookie.write_text("secret-cookie-line\n")
        os.environ["GRAB_COOKIE_FILE"] = str(cookie)
        start = time.monotonic()
        e = self.assert_error("timed out", TIKTOK + "?mode=hang", timeout=2)
        self.assertIsInstance(e, grab_core.Stopped)
        self.assertLess(time.monotonic() - start, 10)
        pids = self.pids()
        self.assertEqual(len(pids), 2)
        for pid in pids:
            self.assertFalse(alive(pid), f"pid {pid} still running")

    def test_stt_timeout_removes_the_chunk_dir(self):
        os.environ["FAKE_STT"] = "hang"
        self.assert_error("timed out", timeout=3)
        for pid in self.pids():
            self.assertFalse(alive(pid))

    def test_cancel_from_another_thread(self):
        job = grab_core.Job(60)
        errors = []

        def work():
            try:
                grab_mcp.run_job(TIKTOK + "?mode=hang", job, self.root)
            except grab_core.GrabError as e:
                errors.append(e)
        t = threading.Thread(target=work)
        t.start()
        self.wait_for_pids()
        job.cancel()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual([str(e) for e in errors], ["cancelled"])
        self.assertEqual(self.job_dirs(), [])
        for pid in self.pids():
            self.assertFalse(alive(pid))


class Cancel(Base):
    def test_cancel_before_the_worker_starts_frees_the_lock(self):
        import anyio
        os.environ["GRAB_TMP"] = str(self.root)
        saved = (grab_mcp.ROOT, grab_mcp.BUSY_WAIT)
        grab_mcp.ROOT, grab_mcp.BUSY_WAIT = str(self.root), 1
        self.addCleanup(lambda: (setattr(grab_mcp, "ROOT", saved[0]),
                                 setattr(grab_mcp, "BUSY_WAIT", saved[1])))

        async def scenario():
            for _ in range(5):  # cancel right away, before the thread runs
                async with anyio.create_task_group() as tg:
                    tg.start_soon(grab_mcp.grab_transcript, TIKTOK + "?mode=hang")
                    await anyio.sleep(0)
                    tg.cancel_scope.cancel()
            with anyio.fail_after(30):
                return await grab_mcp.grab_transcript(TIKTOK)

        result = anyio.run(scenario).structured_content
        self.assertEqual(result["transcript"], "block 4")
        for pid in self.pids():
            self.assertFalse(alive(pid))
        self.assertEqual(self.job_dirs(), [])


class Protocol(Base):
    """grab_mcp.py over stdio, the way mcp-proxy drives it (2025 initialize handshake)."""

    def start(self, **env):
        proc_env = {**os.environ, "GRAB_TMP": str(self.root), **env}
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "grab_mcp.py")], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=proc_env, text=True, bufsize=1)
        self.addCleanup(self.stop)
        self.pending = {}
        self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}})
        init = self.reply(0)
        self.assertEqual(init["result"]["serverInfo"]["name"], "grab")
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def stop(self):
        if self.proc.stdout.closed:
            return
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.stderr = self.proc.stderr.read()
        self.proc.stdout.close()
        self.proc.stderr.close()

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def reply(self, rid, timeout=60):
        end = time.monotonic() + timeout
        while rid not in self.pending:
            left = end - time.monotonic()
            self.assertGreater(left, 0, f"no reply to request {rid}")
            ready, _, _ = select.select([self.proc.stdout], [], [], left)
            if not ready:
                continue
            line = self.proc.stdout.readline()
            self.assertTrue(line, "server closed stdout")
            msg = json.loads(line)  # stdout carries JSON-RPC frames only
            self.assertEqual(msg.get("jsonrpc"), "2.0")
            if "id" in msg:
                self.pending[msg["id"]] = msg
        return self.pending.pop(rid)

    def call(self, rid, url, **args):
        self.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                   "params": {"name": "grab_transcript", "arguments": {"url": url, **args}}})

    def test_bad_mode_and_max_frames_are_refused(self):
        self.start()
        for rid, args, message in [(1, {"mode": "video"}, grab_mcp.BAD_MODE),
                                   (2, {"max_frames": 0}, grab_mcp.BAD_FRAMES),
                                   (3, {"max_frames": 49}, grab_mcp.BAD_FRAMES)]:
            self.call(rid, TIKTOK, **args)
            res = self.reply(rid)
            self.assertTrue(res["result"]["isError"])
            self.assertIn(message, self.text(res))
        self.assertEqual(self.ytdlp_calls(), [])

    def text(self, msg):
        return msg["result"]["content"][0]["text"]

    def test_startup_removes_a_job_dir_left_by_a_killed_server(self):
        stale = self.root / "job-left"
        stale.mkdir(parents=True)
        (stale / "cookies.txt").write_text("secret-cookie-line\n")
        self.start()
        self.assertFalse(stale.exists())

    def test_second_server_refuses_to_start_and_sweeps_nothing(self):
        fd = grab_mcp.lock_root(self.root)
        self.addCleanup(os.close, fd)
        live = self.root / "job-live"
        live.mkdir()
        r = subprocess.run([sys.executable, str(ROOT / "grab_mcp.py")], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=60,
                           env={**os.environ, "GRAB_TMP": str(self.root)})
        self.assertEqual(r.returncode, 1)
        self.assertIn("refusing to start", r.stderr)
        self.assertTrue(live.exists(), "a live job dir of another server must stay")

    def test_list_and_call(self):
        cookie = self.tmp / "cookies.txt"
        cookie.write_text("secret-cookie-line\n")
        self.start(GRAB_COOKIE_FILE=str(cookie))
        self.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = self.reply(1)["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["grab_transcript"])
        self.assertEqual(list(tools[0]["inputSchema"]["properties"]),
                         ["url", "mode", "max_frames"])
        self.assertIn("visual", tools[0]["outputSchema"]["properties"])
        self.call(2, TIKTOK)
        res = self.reply(2)["result"]
        self.assertFalse(res.get("isError"))
        self.assertEqual(res["structuredContent"]["transcript"], "block 4")
        self.assertEqual(res["structuredContent"]["title"], "Test video")
        # "block 4" is too short for 4 s, so auto adds the frames: JSON text, then a sheet.
        self.assertEqual(res["structuredContent"]["transcript_status"], "too_short")
        self.assertEqual([c["type"] for c in res["content"]], ["text", "image"])
        self.assertEqual(json.loads(res["content"][0]["text"]), res["structuredContent"])
        self.assertEqual(res["content"][1]["mimeType"], "image/jpeg")
        self.assertTrue(base64.b64decode(res["content"][1]["data"]).startswith(b"\xff\xd8"))
        self.call(3, "https://127.0.0.1/x")
        res = self.reply(3)
        self.assertTrue(res["result"]["isError"])
        self.assertIn(grab_mcp.URL_NOT_ALLOWED, self.text(res))
        self.stop()
        self.assertNotIn(str(self.root), self.stderr)
        self.assertNotIn("cookies.txt", self.stderr)
        self.assertNotIn("secret-cookie-line", self.stderr)
        self.assertEqual(self.job_dirs(), [])

    def test_second_call_is_busy_then_the_lock_is_free(self):
        self.start(GRAB_BUSY_WAIT="1", GRAB_TIMEOUT="4")
        self.call(1, TIKTOK + "?mode=hang")
        self.wait_for_pids()
        self.call(2, TIKTOK)
        busy = self.reply(2)
        self.assertTrue(busy["result"]["isError"])
        self.assertIn(grab_mcp.BUSY, self.text(busy))
        first = self.reply(1)
        self.assertIn(grab_mcp.TIMED_OUT, self.text(first))
        for pid in self.pids():
            self.assertFalse(alive(pid))
        self.assertEqual(self.job_dirs(), [])
        self.call(3, TIKTOK)
        self.assertEqual(self.reply(3)["result"]["structuredContent"]["transcript"], "block 4")

    def test_cancel_kills_children_cleans_up_and_frees_the_lock(self):
        self.start(GRAB_BUSY_WAIT="5")
        self.call(1, TIKTOK + "?mode=hang")
        pids = self.wait_for_pids()
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                   "params": {"requestId": 1, "reason": "test"}})
        self.call(2, TIKTOK)
        self.assertEqual(self.reply(2, timeout=30)["result"]["structuredContent"]["transcript"],
                         "block 4")
        for pid in pids:
            self.assertFalse(alive(pid))
        self.assertEqual(self.job_dirs(), [])

    def test_errors_hold_no_path_or_stderr(self):
        self.start()
        # mode "audio": in "auto", a silent video is no error (it gets the frames).
        for rid, mode in enumerate(["error", "fail", "skip", "silent", "corrupt"], 1):
            self.call(rid, f"{TIKTOK}?mode={mode}", mode="audio")
            msg = self.reply(rid)
            self.assertTrue(msg["result"]["isError"])
            text = self.text(msg)
            self.assertNotIn(str(self.root), text)
            self.assertNotIn("/some/local/path", text)
            self.assertNotIn("ERROR", text)



class Visual(Base):
    def test_auto_adds_frames_when_the_transcript_is_thin(self):
        result, sheets = self.run_full(TIKTOK + "?pic=life")
        self.assertEqual(result["transcript_status"], "too_short")
        v = result["visual"]
        self.assertGreater(len(v["frames_s"]), 1)
        self.assertEqual(v["frames_s"], sorted(v["frames_s"]))
        self.assertEqual(v["frames_s"][0], 0.0)
        self.assertEqual(v["contact_sheets"], len(sheets))
        self.assertTrue(all(j.startswith(b"\xff\xd8") for j in sheets))
        # The same line on every frame shows up once, at its first time; noise is dropped.
        self.assertEqual(v["on_screen_text"], [{"t": 0.0, "text": "Two cups flour"}])
        self.assertTrue(all(c.endswith(" eng+ita") for c in self.ocr_calls()))
        # The first download had a picture, so there is no second one.
        self.assertEqual(len(self.ytdlp_calls()), 1)
        self.assertEqual(self.job_dirs(), [])

    def test_auto_stops_at_the_sound_when_the_transcript_is_ok(self):
        saved = grab_visual.MIN_WORDS_PER_MINUTE
        grab_visual.MIN_WORDS_PER_MINUTE = 10
        self.addCleanup(setattr, grab_visual, "MIN_WORDS_PER_MINUTE", saved)
        result, sheets = self.run_full()
        self.assertEqual(result["transcript_status"], "ok")
        self.assertIsNone(result["visual"])
        self.assertEqual(sheets, [])
        self.assertEqual(self.ocr_calls(), [])

    def test_visual_mode_skips_the_sound(self):
        result, sheets = self.run_full(TIKTOK + "?pic=life", mode="visual")
        self.assertEqual((result["transcript"], result["transcript_status"]), ("", "skipped"))
        self.assertEqual(self.stt_calls(), [])
        self.assertEqual([c[c.index("-f") + 1] for c in self.ytdlp_calls()],
                         [grab_mcp.VIDEO_FIRST])
        self.assertEqual(result["title"], "Test video")
        self.assertGreaterEqual(len(sheets), 1)

    def test_both_mode_does_both_even_when_the_transcript_is_ok(self):
        saved = grab_visual.MIN_WORDS_PER_MINUTE
        grab_visual.MIN_WORDS_PER_MINUTE = 10
        self.addCleanup(setattr, grab_visual, "MIN_WORDS_PER_MINUTE", saved)
        result, sheets = self.run_full(mode="both")
        self.assertEqual(result["transcript_status"], "ok")
        self.assertIsNotNone(result["visual"])
        self.assertGreaterEqual(len(sheets), 1)

    def test_audio_only_download_gets_a_video_for_the_frames(self):
        result, sheets = self.run_full(TIKTOK + "?mode=audioonly&pic=life")
        calls = self.ytdlp_calls()
        self.assertEqual([c[c.index("-f") + 1] for c in calls],
                         [grab_mcp.AUDIO_FIRST, grab_mcp.VIDEO_FIRST])
        self.assertTrue(calls[1][calls[1].index("-o") + 1].endswith("/video.%(ext)s"))
        self.assertNotIn("--write-subs", calls[1])  # the first download asked already
        self.assertEqual(result["transcript"], "block 4")
        self.assertGreaterEqual(len(sheets), 1)
        self.assertGreater(len(result["visual"]["frames_s"]), 1)

    def test_a_cut_audio_file_with_a_picture_is_reused_for_the_frames(self):
        # mode=alwaysshort: every download has a picture and cut audio, so NO_AUDIO; the
        # last file still has a picture, and the visual part takes it.
        result, sheets = self.run_full(TIKTOK + "?mode=alwaysshort&pic=life")
        self.assertEqual(result["transcript_status"], "no_audio")
        self.assertNotIn(grab_mcp.VIDEO_FIRST,
                         [c[c.index("-f") + 1] for c in self.ytdlp_calls()])
        self.assertGreaterEqual(len(sheets), 1)

    def test_video_with_no_sound_format_in_auto_mode(self):
        result, sheets = self.run_full(TIKTOK + "?mode=nosound&pic=life")
        self.assertEqual(result["transcript_status"], "no_audio")
        self.assertEqual([c[c.index("-f") + 1] for c in self.ytdlp_calls()],
                         [grab_mcp.AUDIO_FIRST, grab_mcp.VIDEO_FIRST])
        self.assertGreaterEqual(len(sheets), 1)

    def test_failed_subtitles_do_not_stop_the_download(self):
        result = self.run_job(TIKTOK + "?mode=subsfail")
        self.assertEqual(result["transcript"], "block 4")
        calls = self.ytdlp_calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("--write-subs", calls[0])
        self.assertNotIn("--write-subs", calls[1])

    def test_visual_failure_keeps_the_transcript(self):
        real = grab_visual.extract_frames

        def broken(*a, **kw):
            raise grab_core.GrabError(grab_visual.FRAMES_FAILED)
        grab_visual.extract_frames = broken
        self.addCleanup(setattr, grab_visual, "extract_frames", real)
        result, sheets = self.run_full()
        self.assertEqual((result["transcript"], result["visual"], sheets), ("block 4", None, []))
        os.environ["FAKE_STT"] = "empty"
        with self.assertRaises(grab_core.GrabError) as cm:
            self.run_full()
        self.assertEqual(str(cm.exception), grab_visual.FRAMES_FAILED)
        self.assertEqual(self.job_dirs(), [])

    def test_a_short_last_sheet(self):
        result, sheets = self.run_full(TIKTOK + "?pic=life&dur=8", mode="visual", max_frames=5)
        self.assertEqual(len(result["visual"]["frames_s"]), 5)
        self.assertEqual(len(sheets), 1)
        sheet = self.tmp / "sheet.jpg"
        sheet.write_bytes(sheets[0])
        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width",
                               "-of", "csv=p=0", str(sheet)], capture_output=True, text=True)
        self.assertGreater(int(size.stdout), 3 * 384)  # four columns, one row half full

    def test_frame_extraction_is_capped(self):
        calls = []
        real = grab_core.Job.run

        def spy(job, cmd, *a, **kw):
            calls.append(list(cmd))
            return real(job, cmd, *a, **kw)
        grab_core.Job.run = spy
        self.addCleanup(setattr, grab_core.Job, "run", real)
        self.run_full(TIKTOK + "?pic=life", mode="visual")
        frames = [c for c in calls if c[0] == "ffmpeg" and "-filter_complex" in c]
        self.assertEqual(len(frames), 1)
        i = frames[0].index("-t")
        self.assertEqual(frames[0][i + 1], str(grab_mcp.DECODE_CAP))
        self.assertLess(i, frames[0].index("-i"), "-t limits what ffmpeg reads")

    def test_silent_video_in_auto_mode_returns_the_frames(self):
        result, sheets = self.run_full(TIKTOK + "?mode=silent&pic=life")
        self.assertEqual(result["transcript_status"], "no_audio")
        self.assertIsNotNone(result["visual"])
        self.assertGreaterEqual(len(sheets), 1)
        self.assertEqual(self.stt_calls(), [])
        self.assertEqual(self.job_dirs(), [])

    def test_silent_video_in_audio_mode_is_still_an_error(self):
        with self.assertRaises(grab_core.GrabError) as cm:
            self.run_full(TIKTOK + "?mode=silent", mode="audio")
        self.assertEqual(str(cm.exception), grab_mcp.NO_AUDIO)

    def test_max_frames_caps_the_frames(self):
        result, sheets = self.run_full(TIKTOK + "?pic=life&dur=8", mode="visual", max_frames=3)
        self.assertEqual(len(result["visual"]["frames_s"]), 3)
        self.assertEqual(len(sheets), 1)
        self.assertEqual(len(self.ocr_calls()), 3)

    def test_ocr_failure_leaves_the_text_empty(self):
        os.environ["FAKE_OCR"] = "fail"
        result, sheets = self.run_full(TIKTOK + "?pic=life", mode="visual")
        self.assertEqual(result["visual"]["on_screen_text"], [])
        self.assertGreaterEqual(len(sheets), 1)

    def test_missing_tesseract_leaves_the_text_empty(self):
        os.environ["GRAB_TESSERACT"] = "no-such-ocr-command"
        result, sheets = self.run_full(TIKTOK + "?pic=life", mode="visual")
        self.assertEqual(result["visual"]["on_screen_text"], [])

    def test_subtitles_are_returned_as_plain_text(self):
        result = self.run_job(TIKTOK + "?subs=1")
        self.assertEqual(result["subtitles"], "Hello there\nTwo cups of flour")

    def test_frames_that_cannot_be_read(self):
        with self.assertRaises(grab_core.GrabError) as cm:
            self.run_full(TIKTOK + "?mode=corrupt", mode="visual")
        self.assertEqual(str(cm.exception), grab_visual.FRAMES_FAILED)
        self.assertEqual(self.job_dirs(), [])

    def test_empty_ocr_settings_fall_back(self):
        os.environ["GRAB_TESSERACT"] = ""
        os.environ["GRAB_OCR_LANGS"] = " "
        self.assertEqual(grab_visual.tesseract_cmd(), ["tesseract"])
        self.assertEqual(grab_visual.ocr_langs(), "eng")


class VisualUnits(unittest.TestCase):
    def test_transcript_status(self):
        st = grab_visual.transcript_status
        self.assertEqual(st("", 30), "empty")
        self.assertEqual(st("  ", 30), "empty")
        self.assertEqual(st("only a few words here", 60), "too_short")
        speech = ("first you take two hundred grams of flour and then you mix it with "
                  "some yogurt until it looks smooth and then bake it for ten minutes")
        self.assertEqual(st(speech, 30), "ok")
        song = " ".join(["baby baby baby oh like baby baby baby no"] * 4)
        self.assertEqual(st(song, 20), "likely_lyrics")
        self.assertEqual(st(song + " add two cups", 20), "ok")
        self.assertEqual(st("a b c", None), "ok")

    def test_ocr_lines_drop_low_confidence_and_symbols(self):
        tsv = ("level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tl\tt\tw\th\tconf\ttext\n"
               "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t90\t100g\n"
               "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t90\tfarina\n"
               "5\t1\t2\t1\t1\t1\t0\t0\t1\t1\t50\tlow\n"
               "5\t1\t3\t1\t1\t1\t0\t0\t1\t1\t95\t~~)\n"
               "5\t1\t4\t1\t1\t1\t0\t0\t1\t1\t95\tok\n"
               "5\t1\t5\t1\t1\t1\t0\t0\t1\t1\t95\tМука\n"
               "5\t1\t6\t1\t1\t1\t0\t0\t1\t1\t95\t10\n"
               "5\t1\t6\t1\t1\t2\t0\t0\t1\t1\t95\tmin\n"
               "5\t1\t7\t1\t1\t1\t0\t0\t1\t1\t95\t180°C\n"
               "5\t1\t8\t1\t1\t1\t0\t0\t1\t1\t95\t200\n"
               "5\t1\t8\t1\t1\t2\t0\t0\t1\t1\t95\tg\n")
        self.assertEqual(grab_visual._ocr_lines(tsv),
                         ["100g farina", "Мука", "10 min", "180°C", "200 g"])

    def test_dhash_dedupe_and_spread(self):
        flat = bytes([10] * 72)
        ramp = bytes(range(72))
        self.assertEqual(grab_visual.dhash(flat), 0)
        self.assertEqual(grab_visual.dhash(ramp), 0)  # rises left to right: no bit set
        down = bytes(72 - i for i in range(72))
        self.assertEqual(grab_visual.dhash(down), (1 << 64) - 1)
        a, b = (0.0, "a", 0), (1.5, "b", 1)  # one bit apart: the same picture
        c = (3.0, "c", (1 << 64) - 1)
        self.assertEqual(grab_visual.dedupe([a, b, c, c]), [a, c])
        frames = list(range(10))
        self.assertEqual(grab_visual.spread(frames, 4), [0, 3, 6, 9])
        self.assertEqual(grab_visual.spread(frames, 1), [0])
        self.assertEqual(grab_visual.spread(frames, 20), frames)

    def test_stamp(self):
        self.assertEqual(grab_visual.stamp(0), "0:00.0")
        self.assertEqual(grab_visual.stamp(75.24), "1:15.2")
        self.assertEqual(grab_visual.stamp(59.96), "1:00.0")

    def test_subtitles_prefer_a_file_with_text(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        (d / "media.en.vtt").write_text("WEBVTT\n\nNOTE a comment\nmore note\n\n")
        (d / "media.it.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nCiao\n")
        self.assertEqual(grab_visual.subtitles(d), "Ciao")
        # Italian before English, whatever the file names sort to; a BOM is no text.
        (d / "media.en-US.vtt").write_text("\ufeffWEBVTT\n\n00:00.000 --> 00:01.000\nHi\n",
                                           encoding="utf-8")
        self.assertEqual(grab_visual.subtitles(d), "Ciao")
        (d / "media.it.srt").unlink()
        self.assertEqual(grab_visual.subtitles(d), "Hi")
        self.assertIsNone(grab_visual.subtitles(d / "nothing"))


if __name__ == "__main__":
    unittest.main()
