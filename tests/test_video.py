import os
import threading
import time
from pathlib import Path

from live_tracker import camera, service, video
from live_tracker.service import CameraSpec
from live_tracker.video import FreezeWatch, StreamRecorder, VideoRecorder, ffmpeg_args, folder_name, prune


class FakeProcess:
    """FFmpeg, recording until it's told to stop ("q") or `end` is called."""

    def __init__(self, args: list[str], stderr: list[bytes] | None = None, stdout: list[bytes] | None = None) -> None:
        self.args = args
        self._done = threading.Event()
        self.returncode: int | None = None
        process = self

        class Stdin:
            def write(self, data: bytes) -> None:
                if data == b"q":
                    process.end()

            def flush(self) -> None:
                pass

        class Pipe:
            def __init__(self, lines: list[bytes] | None, last: list[bytes]) -> None:
                self.lines, self.last = lines, last

            def __iter__(self):
                yield from self.lines or ()  # what it says while recording
                process._done.wait()
                yield from self.last

        self.stdin = Stdin()
        self.stderr = Pipe(stderr, [b"[error] rtsp://admin:secret@camera/onvif2: Connection refused\n"])
        self.stdout = Pipe(stdout, [])

    def end(self) -> None:
        self.returncode = 0
        self._done.set()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self._done.wait(timeout)
        return self.returncode or 0

    def kill(self) -> None:
        self.end()


def test_each_stream_is_cut_into_files_named_after_their_start():
    args = ffmpeg_args("ffmpeg", "rtsp://camera/onvif2", "udp", Path("H:/Gravacoes/Portao"), 600)
    assert args[args.index("-rtsp_transport") + 1] == "udp"
    assert int(args[args.index("-buffer_size") + 1]) >= 1024**2
    assert args[args.index("-segment_time") + 1] == "600"
    assert args[-1].replace("\\", "/") == "H:/Gravacoes/Portao/%Y-%m-%d_%H-%M-%S.ts"
    assert args[args.index("-vf") + 1].startswith("freezedetect=")
    assert args[args.index("-progress") + 1] == "pipe:1"


def _report(watch: FreezeWatch, frame: int, dup: int, now: float) -> None:
    for line in (f"frame={frame}", "fps=15.0", f"dup_frames={dup}", "progress=continue"):
        watch.progress(line, now)


def test_a_picture_that_stops_changing_counts_as_frozen():
    watch = FreezeWatch(now=0, freeze_s=60)
    _report(watch, 75, 0, 5)
    _report(watch, 900, 300, 60)  # some copies, but new frames still coming
    _report(watch, 1650, 1050, 110)  # every frame since a copy: no new picture since t=60
    assert not watch.frozen
    _report(watch, 1725, 1125, 120)
    assert watch.frozen

    watch = FreezeWatch(now=0, freeze_s=60)
    watch.log_line("[Parsed_freezedetect_0 @ 0000] lavfi.freezedetect.freeze_duration: 3")
    assert not watch.frozen
    watch.log_line("[Parsed_freezedetect_0 @ 0000] lavfi.freezedetect.freeze_start: 1234.5")
    assert watch.frozen


def test_a_recording_whose_picture_froze_starts_again(tmp_path):
    started: list[FakeProcess] = []

    def popen(args: list[str]) -> FakeProcess:
        lines = [b"[segment @ 0000] [info] Opening 'x.ts' for writing\n",
                 b"[Parsed_freezedetect_0 @ 0000] [info] lavfi.freezedetect.freeze_start: 1234.5\n"]
        started.append(FakeProcess(args, stderr=lines if not started else None))
        return started[-1]

    recorder = StreamRecorder("ffmpeg", "rtsp://camera/onvif2", tmp_path / "Portao", 600, retry_s=0.01,
                              popen=popen).start()
    try:
        for _ in range(300):
            if len(started) == 2:
                break
            threading.Event().wait(0.01)
        assert len(started) == 2 and started[0].returncode == 0  # told to finish its file, then started again
        transports = [p.args[p.args.index("-rtsp_transport") + 1] for p in started]
        assert transports == ["tcp", "udp"]  # the other transport, in case packets were lost
    finally:
        recorder.stop()


def test_folder_names_are_safe_on_windows():
    assert folder_name(["13- Cafe/ Bal Lanch (cima)", "12- Caixa Dentro"]) == "13- Cafe- Bal Lanch (cima) + 12- Caixa Dentro"
    assert folder_name(["  .  "]) == "camera"


def _recording(folder: Path, name: str, age: int) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 10)
    os.utime(path, (1_000_000 + age, 1_000_000 + age))
    return path


def test_the_oldest_recordings_go_when_the_disk_fills_but_never_one_being_written(tmp_path):
    a_old = _recording(tmp_path / "A", "1.mkv", 1)
    b_old = _recording(tmp_path / "B", "2.mkv", 2)
    a_new = _recording(tmp_path / "A", "3.ts", 3)
    b_now = _recording(tmp_path / "B", "4.ts", 4)
    a_now = _recording(tmp_path / "A", "5.ts", 5)
    free = {"bytes": 0}

    def disk_free(path: Path) -> int:
        return free["bytes"] + 100 * sum(not p.exists() for p in (a_old, b_old, a_new))

    assert prune(tmp_path, 150, disk_free) == 2  # the two oldest free enough
    assert not a_old.exists() and not b_old.exists() and a_new.exists()
    assert prune(tmp_path, 10_000, disk_free) == 1  # however full, the files being written stay
    assert b_now.exists() and a_now.exists()
    free["bytes"] = 10_000
    assert prune(tmp_path, 150, disk_free) == 0


def test_a_stream_records_again_after_ffmpeg_stops_and_switches_transport_when_it_ends_at_once(tmp_path):
    started: list[FakeProcess] = []

    def popen(args: list[str]) -> FakeProcess:
        started.append(FakeProcess(args))
        if len(started) == 1:
            started[-1].end()  # the camera refused at once
        return started[-1]

    recorder = StreamRecorder("ffmpeg", "rtsp://camera/onvif2", tmp_path / "Portao", 600, retry_s=0.01,
                              popen=popen).start()
    try:
        for _ in range(200):
            if len(started) == 2:
                break
            threading.Event().wait(0.01)
        transports = [p.args[p.args.index("-rtsp_transport") + 1] for p in started]
        assert transports == ["tcp", "udp"]
        assert (tmp_path / "Portao").is_dir()
    finally:
        recorder.stop()
    assert started[-1].returncode == 0  # told to finish its file


def test_a_camera_that_refuses_the_login_is_left_alone_for_a_while(tmp_path):
    started: list[tuple[float, FakeProcess]] = []
    url = "rtsp://admin:wrong@camera/onvif2"

    def popen(args: list[str]) -> FakeProcess:
        process = FakeProcess(args)
        if not started:
            process.stderr.last = [b"[in#0 @ 0000] [error] Error opening input: Server returned 403 Forbidden "
                                   b"(access denied)\n"]
            process.end()
        started.append((time.monotonic(), process))
        return process

    recorder = StreamRecorder("ffmpeg", url, tmp_path / "Portao", 600, retry_s=0.01, popen=popen,
                              auth_retry_s=0.5).start()
    try:
        for _ in range(50):
            if camera.refused_for(url):
                break
            threading.Event().wait(0.01)
        assert camera.refused_for(url) > 0  # the recognition's own connection waits too
        for _ in range(300):
            if len(started) == 2:
                break
            threading.Event().wait(0.01)
        assert len(started) == 2 and started[1][0] - started[0][0] >= 0.5
    finally:
        recorder.stop()
        camera.clear_refused(url)


def test_nothing_is_recorded_when_the_disk_is_missing(tmp_path, monkeypatch):
    starts: list[str] = []
    monkeypatch.setattr(video.StreamRecorder, "start", lambda self: starts.append(self.url) or self)
    recorder = VideoRecorder("Q:/Nowhere" if not Path("Q:/").exists() else "", 10, 20, ffmpeg="ffmpeg")
    recorder.apply({"rtsp://camera/onvif2": ["Portao"]})
    assert starts == []


def test_the_service_records_each_address_once_named_after_its_cameras(cfg, tmp_path, monkeypatch):
    class Source:
        ended = False

        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self):
            return self

        def stop(self) -> None:
            pass

        def next_frame(self, after_seq, timeout):
            threading.Event().wait(0.01)

    recorded: dict[str, Path] = {}
    monkeypatch.setattr(service, "Camera", Source)
    monkeypatch.setattr(service, "PreviewServer", lambda host, port, receive: None)
    monkeypatch.setattr(video.StreamRecorder, "start", lambda self: recorded.__setitem__(self.url, self.folder) or self)
    monkeypatch.setattr(video.StreamRecorder, "stop", lambda self: recorded.pop(self.url))
    cfg.video.dir, cfg.video.ffmpeg = str(tmp_path / "Gravacoes"), "ffmpeg"
    vision = service.VisionService(cfg)
    url = "rtsp://camera/onvif2"
    try:
        vision._apply([CameraSpec(1, "Lente 1", url, part="top", analysis=""),
                       CameraSpec(2, "Lente 2", url, part="bottom", analysis=""),
                       CameraSpec(3, "Tablet", "browser://ab12", analysis="")])
        assert recorded == {url: tmp_path / "Gravacoes" / "Lente 1 + Lente 2"}  # a browser's camera isn't
        assert vision._status()["video"]["streams"] == 1
        vision._apply([])
        assert recorded == {}
    finally:
        vision._apply([])
