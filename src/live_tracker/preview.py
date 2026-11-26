"""The recognition service's local HTTP port: the latest frame of each channel, and a status document.

The web UI reads it and passes it on to signed-in users; it listens on localhost by default.
Frames are kept as they arrive and only JPEG-encoded when someone asks for them.

    /status.json        cameras, states and counters
    /<channel>.jpg      latest frame
    /<channel>.mjpg     live MJPEG stream
    /mosaic?channels=cam1,cam2&width=480&fps=10
                        several channels' frames down one connection, made smaller (see `mosaic_frame`)

The web UI also hands over, as POST /<channel>.jpg, the pictures a browser takes for a camera it films for.
"""

from __future__ import annotations

import json
import logging
import re
import struct
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import cv2
import numpy as np

log = logging.getLogger(__name__)

_FRAME_PATH = re.compile(r"^/([\w-]+)\.(jpg|mjpg)$")
_CHANNEL = re.compile(r"^[\w-]+$")
MOSAIC = "application/octet-stream"
MOSAIC_QUALITY = 70  # small pictures side by side: lighter than a single picture's 82, and looks the same there
MOSAIC_FPS = 10.0
MAX_MOSAIC_FPS = 15.0
MOSAIC_CHANNELS = 64
KEEPALIVE_S = 2.0  # an empty frame this often while no camera sends, so a viewer that left is noticed


def mosaic_frame(channel: str, jpeg: bytes) -> bytes:
    """One picture in a mosaic stream: the channel's name and the JPEG, each after its length.

    1 byte, the name's length; the name; 4 bytes, the JPEG's length, big-endian; the JPEG. An empty name with
    an empty JPEG only keeps the connection alive.
    """
    name = channel.encode("ascii")
    return bytes([len(name)]) + name + struct.pack(">I", len(jpeg)) + jpeg
_LOOPBACK = ("127.0.0.1", "::1")  # a picture received can switch a device: only the web UI, on this computer, sends


class _HTTPServer(ThreadingHTTPServer):
    # HTTPServer sets SO_REUSEADDR, and on Windows that lets a second server bind a port already in use: a
    # second recognition service would then run beside the first, both recording. Without it, the bind fails.
    allow_reuse_address = sys.platform != "win32"


class PreviewServer:
    def __init__(self, host: str, port: int, receive: Callable[[str, bytes], bool] = lambda channel, jpeg: False) -> None:
        self.receive = receive  # (channel, JPEG) -> whether a camera there took the picture
        self._cond = threading.Condition()
        self._frames: dict[str, tuple[int, np.ndarray]] = {}
        self._jpegs: dict[str, tuple[int, bytes]] = {}
        self._small: dict[tuple[str, int], tuple[int, bytes]] = {}  # (channel, width) -> its newest small JPEG
        self._status: dict = {}
        self._closing = False
        self._httpd = _HTTPServer((host, port), _handler(self))
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="preview", daemon=True)

    def start(self) -> None:
        self._thread.start()
        host, port = self._httpd.server_address[:2]
        log.info("frames and status at http://%s:%d", host, port)

    def stop(self) -> None:
        with self._cond:
            self._closing = True
            self._cond.notify_all()
        self._httpd.shutdown()
        self._httpd.server_close()

    def publish(self, channel: str, image: np.ndarray) -> None:
        with self._cond:
            seq = self._frames[channel][0] + 1 if channel in self._frames else 1
            self._frames[channel] = (seq, image)
            self._cond.notify_all()

    def set_status(self, status: dict) -> None:
        with self._cond:
            self._status = status

    def status(self) -> dict:
        with self._cond:
            return self._status

    def jpeg(self, channel: str, after_seq: int = 0, timeout: float = 5.0) -> tuple[int, bytes] | None:
        """The channel's newest frame as JPEG, waiting up to `timeout` for one newer than `after_seq`.

        Returns the current frame again when nothing newer arrives, and None when the channel doesn't
        exist or the server is closing.
        """

        def current_seq() -> int:
            return self._frames[channel][0] if channel in self._frames else 0

        with self._cond:
            self._cond.wait_for(lambda: self._closing or current_seq() > after_seq, timeout)
            if self._closing or channel not in self._frames:
                return None
            seq, image = self._frames[channel]
            cached = self._jpegs.get(channel)
            if cached and cached[0] == seq:
                return cached
        ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 82])
        if not ok:
            return None
        encoded = (seq, buffer.tobytes())
        with self._cond:
            self._jpegs[channel] = encoded
        return encoded

    @property
    def closing(self) -> bool:
        return self._closing

    def small_jpeg(self, channel: str, width: int, after_seq: int = 0) -> tuple[int, bytes] | None:
        """The channel's newest frame at most `width` wide (0: as it is), if it is newer than `after_seq`.

        Never waits. Viewers asking for one width share the encoding.
        """
        with self._cond:
            if channel not in self._frames or self._frames[channel][0] <= after_seq:
                return None
            seq, image = self._frames[channel]
            cached = self._small.get((channel, width))
            if cached and cached[0] == seq:
                return cached
        if 0 < width < image.shape[1]:
            height = max(1, round(image.shape[0] * width / image.shape[1]))
            image = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
        ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, MOSAIC_QUALITY])
        if not ok:
            return None
        encoded = (seq, buffer.tobytes())
        with self._cond:
            self._small[(channel, width)] = encoded
        return encoded


def _handler(server: PreviewServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/status.json":
                self._reply(json.dumps(server.status()).encode(), "application/json")
                return
            url = urlsplit(self.path)
            if url.path == "/mosaic":
                self._mosaic(parse_qs(url.query))
                return
            match = _FRAME_PATH.match(self.path)
            if not match:
                self.send_error(404)
            elif match.group(2) == "jpg":
                frame = server.jpeg(match.group(1), timeout=2.0)
                if frame:
                    self._reply(frame[1], "image/jpeg")
                else:
                    self.send_error(404, "no such camera, or no frame yet")
            else:
                self._stream(match.group(1))

        def do_POST(self) -> None:
            match = _FRAME_PATH.match(self.path)
            if self.client_address[0] not in _LOOPBACK or not match or match.group(2) != "jpg":
                self.send_error(404)
            elif server.receive(match.group(1), self.rfile.read(int(self.headers.get("Content-Length") or 0))):
                self.send_response(204)
                self.end_headers()
            else:
                self.send_error(404, "no camera taking pictures there")

        def _reply(self, body: bytes, content_type: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _stream(self, channel: str) -> None:
            first = server.jpeg(channel, timeout=2.0)
            if not first:
                self.send_error(404, "no such camera, or no frame yet")
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            frame: tuple[int, bytes] | None = first
            try:
                while frame:
                    seq, jpeg = frame
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg))
                    self.wfile.write(jpeg + b"\r\n")
                    frame = server.jpeg(channel, after_seq=seq)
                    while frame and frame[0] == seq:  # no new frame for a while: keep waiting
                        frame = server.jpeg(channel, after_seq=seq)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _mosaic(self, query: dict[str, list[str]]) -> None:
            """Each channel's new frames, as they come, until the viewer leaves. A slow viewer skips frames."""
            names = dict.fromkeys(query.get("channels", [""])[0].split(","))  # in order, each once
            channels = [name for name in names if _CHANNEL.match(name)][:MOSAIC_CHANNELS]
            try:
                width = max(0, int(query.get("width", ["0"])[0]))
                fps = min(MAX_MOSAIC_FPS, max(1.0, float(query.get("fps", [str(MOSAIC_FPS)])[0])))
            except ValueError:
                self.send_error(400)
                return
            if not channels:
                self.send_error(400, "no channels")
                return
            self.send_response(200)
            self.send_header("Content-Type", MOSAIC)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            sent = dict.fromkeys(channels, 0)
            written = time.monotonic()
            try:
                while not server.closing:
                    started = time.monotonic()
                    for channel in channels:
                        frame = server.small_jpeg(channel, width, sent[channel])
                        if frame:
                            sent[channel] = frame[0]
                            self.wfile.write(mosaic_frame(channel, frame[1]))
                            written = started
                    if started - written >= KEEPALIVE_S:
                        self.wfile.write(mosaic_frame("", b""))
                        written = started
                    self.wfile.flush()
                    time.sleep(max(0.0, 1.0 / fps - (time.monotonic() - started)))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, format: str, *args: object) -> None:
            pass  # keep the console for recognition logs

    return Handler
