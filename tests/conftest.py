import hashlib
import smtplib
import socket
import threading

import numpy as np
import pytest

from live_tracker import mail, models
from live_tracker.config import Config
from live_tracker.db import Database
from live_tracker.faces import ARCFACE_TEMPLATE, Face
from live_tracker.models import ModelFile
from live_tracker.people import People


def publish_model_file(monkeypatch, key: str, content: bytes, url: str = "http://example.invalid/model.onnx") -> None:
    """Pretend a model file with this content is published at url."""
    model_file = ModelFile(f"{key}.onnx", url, hashlib.sha256(content).hexdigest(), "MIT", len(content))
    monkeypatch.setitem(models.FILES, key, model_file)


def place_model_file(models_dir, monkeypatch, key: str) -> None:
    """Pretend a model file is already downloaded, so the app offers that model."""
    content = f"weights of {key}".encode()
    publish_model_file(monkeypatch, key, content)
    models_dir.mkdir(parents=True, exist_ok=True)
    (models_dir / f"{key}.onnx").write_bytes(content)


class FakeDetector:
    """Finds one large, frontal face in any image, so tests don't need the model files."""

    def detect(self, image: np.ndarray) -> list[Face]:
        landmarks = ARCFACE_TEMPLATE * 3 + 100
        return [Face(box=np.array([80.0, 80.0, 336.0, 336.0]), landmarks=landmarks, score=0.99)]


class FakeEmbedder:
    """Embeds an image by its average color: equal images match, different colors don't."""

    def __init__(self, name: str) -> None:
        self.name = name

    def embed(self, image: np.ndarray, face: Face) -> np.ndarray:
        vector = np.concatenate([image.reshape(-1, 3).mean(axis=0), [1.0]]).astype(np.float32)
        return vector / np.linalg.norm(vector)


class FakeTools:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.detector = FakeDetector()

    def embedder(self, model: str) -> FakeEmbedder:
        return FakeEmbedder(model)


@pytest.fixture
def cfg(tmp_path) -> Config:
    config = Config()
    config.paths.data_dir = tmp_path / "data"
    config.paths.models_dir = tmp_path / "models"
    config.preview.port = free_port()  # never a recognition service running on this machine
    config.web.https_port = 0  # tests turn it on when they're about it
    return config


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def db(cfg) -> Database:
    database = Database(cfg.db_path)
    database.migrate()
    return database


@pytest.fixture
def people(cfg) -> People:
    return People(cfg, FakeTools())


def textured(color: tuple[int, int, int], size: int = 480) -> np.ndarray:
    """A sharp image of one dominant color: passes the blur check, embeds by its color."""
    rng = np.random.default_rng(sum(color))
    noise = rng.integers(-40, 40, (size, size, 3))
    return np.clip(np.array(color) + noise, 0, 255).astype(np.uint8)


class FakeMailServer:
    """Stands in for the outgoing mail server: keeps the messages it is given, or fails the way it is told to."""

    def __init__(self) -> None:
        self.connections: list[tuple[str, int, str]] = []  # host, port, and "ssl", "starttls" or "none"
        self.logins: list[tuple[str, str]] = []
        self.messages: list = []
        self.connect_error: Exception | None = None  # raised instead of connecting
        self.login_error: Exception | None = None
        self.refused: list[str] = []  # addresses it won't deliver to

    def plain(self, host, port, timeout=None):
        return self._connect(host, port, "none")

    def ssl(self, host, port, timeout=None, context=None):
        return self._connect(host, port, "ssl")

    def _connect(self, host, port, security):
        if self.connect_error:
            raise self.connect_error
        self.connections.append((host, port, security))
        return _MailConnection(self)


class _MailConnection:
    def __init__(self, server: FakeMailServer) -> None:
        self._server = server

    def __enter__(self):
        return self

    def __exit__(self, *error) -> None:
        pass

    def close(self) -> None:
        pass

    def starttls(self, context=None) -> None:
        host, port, _ = self._server.connections[-1]
        self._server.connections[-1] = (host, port, "starttls")

    def auth(self, mechanism, authobject, **options) -> None:
        """What smtplib's login is made of. Not used here: test_mail.py signs in to a server that really talks."""
        raise NotImplementedError

    def login(self, username, password) -> None:
        if self._server.login_error:
            raise self._server.login_error
        self._server.logins.append((username, password))

    def send_message(self, message) -> dict:
        to = [address.strip() for address in message["To"].split(",")]
        refused = {address: (550, b"No such user") for address in to if address in self._server.refused}
        if len(refused) == len(to):
            raise smtplib.SMTPRecipientsRefused(refused)
        self._server.messages.append(message)
        return refused


@pytest.fixture
def mail_server(monkeypatch) -> FakeMailServer:
    """No email leaves the tests: whatever the system sends goes to this server."""
    server = FakeMailServer()
    monkeypatch.setattr(mail.smtplib, "SMTP", server.plain)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", server.ssl)
    return server
