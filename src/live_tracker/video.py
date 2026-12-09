"""Continuous video recording: each camera's stream, in files of a few minutes, in a folder per camera on a disk of
its own; when the disk runs out of room, the oldest files are deleted.

One FFmpeg process per stream address, apart from the recognition service's own connection: the two lenses of a
two-lens camera arrive in one picture, recorded once. The cheap Wi-Fi cameras send H.265 whose packets often carry
no timestamps, which FFmpeg can't copy into a file as they are, so the video is encoded again, as H.264, with the
time it arrives. That also makes files every player opens. The files are MPEG-TS (.ts), which carries no index or
length to write at the end: the file being written plays and seeks as it grows, and one cut short by a lost camera or
a power cut plays up to that moment. (Matroska only writes them when a file closes, so Windows' player showed the
file being written as a still picture.)

These cameras' H.265 can also break FFmpeg's decoding while the connection stays up: from then on it writes the last
picture it decoded, over and over, for hours, into files that look like video. So each FFmpeg is watched: when the
picture it receives stops changing (the camera's own clock in the corner changes it every second), or every frame
it writes is a copy, for FREEZE_S, it is started again.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from live_tracker.camera import AUTH_RETRY_S, TRANSPORTS, clear_refused, is_rtsp, mark_refused, redact

log = logging.getLogger(__name__)

EXTENSION = ".ts"
OLD_EXTENSIONS = (".mkv",)  # earlier recordings, still pruned
NAME_PATTERN = "%Y-%m-%d_%H-%M-%S"  # each file is named after the time it starts
PRUNE_EVERY_S = 60.0
SHORT_RUN_S = 15.0  # FFmpeg ending this soon after starting: the camera may want the other transport
MAX_RETRY_S = 60.0
STOP_WAIT_S = 10.0
FREEZE_S = 60  # the picture not changing this long: FFmpeg is stuck, start it again
FREEZE_NOISE = 0.0001  # frames closer than this count as the same picture; the camera's clock alone is ~0.001
PROGRESS_EVERY_S = 5
UDP_BUFFER_BYTES = 8 * 1024**2
REFUSED = re.compile(r"(Server returned|failed:) 40[13]\b")  # the camera turned the login down (RTSP 401/403)
LEVEL = re.compile(r"\[(panic|fatal|error|warning|info|verbose|debug|trace)\] ")
QUIET_LEVELS = ("info", "verbose", "debug", "trace")  # what FFmpeg says when nothing is wrong
GB = 1024**3


def find_ffmpeg(configured: str = "") -> str | None:
    """The FFmpeg program: the one configured, one on the PATH, or the one the imageio-ffmpeg package brings."""
    if configured:
        return configured
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return None


def folder_name(names: list[str]) -> str:
    """A folder name for the cameras one stream carries, safe on Windows."""
    name = " + ".join(names)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name).strip(" .")
    return name[:120] or "camera"


def ffmpeg_args(ffmpeg: str, url: str, transport: str, folder: Path, segment_s: int) -> list[str]:
    # Info level for freezedetect's reports, each line marked with its level so the rest can be told apart; the
    # frame counts go to stdout.
    args = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "level+info",
            "-progress", "pipe:1", "-stats_period", str(PROGRESS_EVERY_S)]
    if is_rtsp(url):
        args += ["-rtsp_transport", transport, "-timeout", "10000000"]  # gives up on a silent camera after 10 s
        if transport == "udp":  # room for a burst of packets while FFmpeg waits for the CPU: one lost breaks H.265
            args += ["-buffer_size", str(UDP_BUFFER_BYTES)]
    return args + [
        "-use_wallclock_as_timestamps", "1",
        "-i", url,
        "-map", "0:v:0", "-an",
        "-vf", f"freezedetect=n={FREEZE_NOISE}:d={FREEZE_S}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-g", "30", "-threads", "2",
        "-f", "segment", "-segment_time", str(segment_s), "-segment_atclocktime", "1",
        "-reset_timestamps", "1", "-strftime", "1",
        str(folder / f"{NAME_PATTERN}{EXTENSION}"),
    ]


def _popen(args: list[str]) -> subprocess.Popen:
    flags = 0
    if sys.platform == "win32":  # no window. Not below the recognition's priority: that takes every core it gets,
        # and an FFmpeg left behind loses the camera's packets, which breaks its H.265 for good (see FREEZE_S)
        flags = subprocess.CREATE_NO_WINDOW
    return subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=flags)


def _finish(process: subprocess.Popen) -> None:
    """Asks FFmpeg to finish the file it is writing ("q"), and ends it if it doesn't."""
    if process.poll() is not None:
        return
    try:
        process.stdin.write(b"q")
        process.stdin.flush()
    except (OSError, ValueError):
        pass
    try:
        process.wait(STOP_WAIT_S)
    except subprocess.TimeoutExpired:
        process.kill()


class FreezeWatch:
    """Whether a recording's picture froze, from FFmpeg's progress reports (frames written, and how many of them
    were copies of the one before) and its freezedetect lines."""

    def __init__(self, now: float, freeze_s: float = FREEZE_S) -> None:
        self._freeze_s = freeze_s
        self._fresh = -1  # frames that weren't copies, at the last report
        self._fresh_at = now
        self._report: dict[str, str] = {}
        self.frozen = False

    def progress(self, line: str, now: float) -> None:
        key, _, value = line.strip().partition("=")
        self._report[key] = value
        if key != "progress":
            return
        try:
            fresh = int(self._report.get("frame", 0)) - int(self._report.get("dup_frames", 0))
        except ValueError:
            return
        if fresh > self._fresh:
            self._fresh, self._fresh_at = fresh, now
        elif now - self._fresh_at >= self._freeze_s:
            self.frozen = True

    def log_line(self, line: str) -> None:
        if "freezedetect.freeze_start" in line:
            self.frozen = True


class StreamRecorder:
    """Keeps one stream recording into its folder, starting FFmpeg again whenever it stops."""

    def __init__(self, ffmpeg: str, url: str, folder: Path, segment_s: int, retry_s: float = 2.0,
                 popen: Callable[[list[str]], subprocess.Popen] = _popen, auth_retry_s: float = AUTH_RETRY_S) -> None:
        self.url, self.folder = url, folder
        self._ffmpeg, self._segment_s, self._retry_s, self._popen = ffmpeg, segment_s, retry_s, popen
        self._auth_retry_s = auth_retry_s
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"video {folder.name}", daemon=True)
        self.recording = False

    def start(self) -> StreamRecorder:
        clear_refused(self.url)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            process = self._process
        if process:
            _finish(process)
        self._thread.join(timeout=STOP_WAIT_S + 5)

    def _watch(self, process: subprocess.Popen, watch: FreezeWatch) -> None:
        """Reads FFmpeg's progress reports, and has it start again when its picture froze."""
        for line in process.stdout or ():
            if watch.frozen:
                continue  # still read, so FFmpeg never waits on a full pipe
            watch.progress(line.decode(errors="replace"), time.monotonic())
            if watch.frozen:
                threading.Thread(target=_finish, args=(process,), daemon=True).start()

    def _run(self) -> None:
        transport, delay = TRANSPORTS[0], self._retry_s
        while not self._stop.is_set():
            self.folder.mkdir(parents=True, exist_ok=True)
            started = time.monotonic()
            try:
                with self._lock:
                    if self._stop.is_set():
                        break
                    self._process = self._popen(ffmpeg_args(self._ffmpeg, self.url, transport, self.folder,
                                                            self._segment_s))
            except OSError as e:
                log.error("video recording can't start FFmpeg: %s", e)
                self._stop.wait(MAX_RETRY_S)
                continue
            self.recording = True
            process, watch = self._process, FreezeWatch(started)
            watcher = threading.Thread(target=self._watch, args=(process, watch), daemon=True,
                                       name=f"video watch {self.folder.name}")
            watcher.start()
            errors: deque[str] = deque(maxlen=3)  # only its last words: a flaky stream complains all day
            for raw in process.stderr or ():
                line = raw.decode(errors="replace").strip()
                marked = LEVEL.search(line)  # "[hevc @ 0x..] [error] text": the level after where it comes from
                level, text = (marked[1], line[:marked.start()] + line[marked.end():]) if marked else ("", line)
                if level in QUIET_LEVELS:
                    if not watch.frozen:
                        watch.log_line(text)
                        if watch.frozen:
                            threading.Thread(target=_finish, args=(process,), daemon=True).start()
                elif text:
                    errors.append(text)
            process.wait()
            watcher.join(timeout=5)
            self.recording = False
            if self._stop.is_set():
                break
            ran = time.monotonic() - started
            if watch.frozen:  # mostly packets lost over UDP: the other transport may hold
                if is_rtsp(self.url):
                    transport = "udp" if transport == "tcp" else "tcp"
                log.warning("video recording of %s: the picture stopped changing for %ds; starting FFmpeg again "
                            "over %s", self.folder.name, FREEZE_S, transport.upper())
                self._stop.wait(self._retry_s)
                continue
            message = redact(" | ".join(e for e in errors if e))[-300:]
            if REFUSED.search(message):  # retrying soon would keep the camera locking us out: see AUTH_RETRY_S
                mark_refused(self.url, self._auth_retry_s)  # the recognition's connection waits too
                log.warning("video recording of %s: the camera refused the login (a wrong password, or locked out "
                            "after too many tries); retrying in %.0fs: %s", self.folder.name, self._auth_retry_s,
                            message)
                delay = self._retry_s
                self._stop.wait(self._auth_retry_s)
                continue
            log.warning("video recording of %s stopped after %.0fs%s; retrying in %.0fs", self.folder.name, ran,
                        f": {message}" if message else "", delay)
            if ran < SHORT_RUN_S:
                if is_rtsp(self.url):
                    transport = "udp" if transport == "tcp" else "tcp"
                delay = min(delay * 2, MAX_RETRY_S)
            else:
                delay = self._retry_s
            self._stop.wait(delay)


def prune(root: Path, keep_free_bytes: int, free: Callable[[Path], int] | None = None) -> int:
    """Deletes the oldest recordings under `root` until its disk has `keep_free_bytes` free. The newest file of
    each camera is the one being written, and is kept. Returns how many files were deleted."""
    free = free or (lambda path: shutil.disk_usage(path).free)
    if not root.is_dir() or free(root) >= keep_free_bytes:
        return 0
    files: list[tuple[float, Path]] = []
    for folder in (p for p in root.iterdir() if p.is_dir()):
        found = sorted((p for p in folder.iterdir() if p.suffix in (EXTENSION, *OLD_EXTENSIONS)),
                       key=lambda p: p.stat().st_mtime)
        files += [(p.stat().st_mtime, p) for p in found[:-1]]
    deleted = 0
    for _, path in sorted(files):
        if free(root) >= keep_free_bytes:
            break
        try:
            path.unlink()
            deleted += 1
        except OSError as e:  # a player may have it open
            log.warning("can't delete old recording %s: %s", path, e)
    return deleted


class VideoRecorder:
    """Every camera's stream recording to `root`, which the service keeps up to date with the cameras."""

    def __init__(self, root: str, segment_minutes: int, keep_free_gb: float, ffmpeg: str = "",
                 retry_s: float = 2.0) -> None:
        self.root = Path(root) if root else None
        self._segment_s = max(1, segment_minutes) * 60
        self._keep_free = int(keep_free_gb * GB)
        self._retry_s = retry_s
        self._ffmpeg = find_ffmpeg(ffmpeg) if self.root else None
        self._streams: dict[str, StreamRecorder] = {}
        self._last_prune = float("-inf")
        self._warned = False
        if self.root and not self._ffmpeg:
            log.error("video recording is off: FFmpeg wasn't found (pip install imageio-ffmpeg)")

    @property
    def enabled(self) -> bool:
        return self.root is not None and self._ffmpeg is not None

    def _disk_ready(self) -> bool:
        """The disk is there. A missing drive records nothing, rather than filling the disk Windows runs on."""
        assert self.root is not None
        anchor = Path(self.root.anchor) if self.root.anchor else Path.cwd()
        if anchor.exists():
            self._warned = False
            return True
        if not self._warned:
            log.error("video recording paused: %s isn't connected", anchor)
            self._warned = True
        return False

    def apply(self, streams: dict[str, list[str]]) -> None:
        """Records each stream address, named after its cameras; stops those no camera uses any more."""
        if not self.enabled:
            return
        assert self.root is not None
        wanted = {url: self.root / folder_name(names) for url, names in streams.items() if is_rtsp(url)}
        if not self._disk_ready():
            wanted = {}
        for url, recorder in list(self._streams.items()):
            if wanted.get(url) != recorder.folder:
                recorder.stop()
                del self._streams[url]
        for url, folder in wanted.items():
            if url not in self._streams:
                self._streams[url] = StreamRecorder(self._ffmpeg, url, folder, self._segment_s, self._retry_s).start()
                log.info("video recording %s to %s", folder.name, folder)

    def tick(self, streams: dict[str, list[str]]) -> None:
        """Called from the service's loop: keeps room on the disk, and follows the disk coming and going."""
        if not self.enabled or time.monotonic() - self._last_prune < PRUNE_EVERY_S:
            return
        self._last_prune = time.monotonic()
        self.apply(streams)
        if self._streams:
            deleted = prune(self.root, self._keep_free)
            if deleted:
                log.info("video: deleted the %d oldest recordings to keep %.0f GB free", deleted,
                         self._keep_free / GB)

    def stop(self) -> None:
        for recorder in self._streams.values():
            recorder.stop()
        self._streams.clear()

    def status(self) -> dict:
        if not self.enabled:
            return {"enabled": False}
        assert self.root is not None
        info: dict = {"enabled": True, "dir": str(self.root),
                      "recording": sum(r.recording for r in self._streams.values()), "streams": len(self._streams)}
        try:
            info["free_gb"] = round(shutil.disk_usage(self.root).free / GB, 1)
        except OSError:
            pass
        return info
