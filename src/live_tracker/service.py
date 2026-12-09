"""The recognition service: every enabled camera from the database, each running its AI model (face
recognition with its liveness check, people and objects, fire and smoke, or falls), and the device output each one
switches, plus the devices (ESP32 boards and Tuya modules) with their connections (devices/). It also saves and
sends the day's timecard every night (timecard.py), since it is the part that is always running.

Run it with `live-tracker run`. It keeps working on its own: the web UI can be stopped or
restarted without affecting the devices. They share the database, and the web UI reads frames and
status from this service's local port (preview.py). Stop the system, in Settings, stops both.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from live_tracker.camera import Camera, Frame, PushedCamera, is_browser, masked, part_of
from live_tracker.config import Config
from live_tracker.db import (
    CAMERAS_VERSION, DEVICES_VERSION, FACES_VERSION, MODELS_VERSION, STOP_REQUESTS, Database, get_setting,
)
from live_tracker.db import Camera as CameraRow
from live_tracker.decision import Decision
from live_tracker.devices.manager import DeviceManager
from live_tracker.drawing import Overlay, render
from live_tracker.embedders import load_embedder
from live_tracker.events import EventLog, face_crop, purge_events
from live_tracker.faces import FaceDetector
from live_tracker.falls import PERSON, FallDetector, FallSettings
from live_tracker.fire import FireDetector, FireSettings
from live_tracker.gallery import Gallery
from live_tracker.i18n import Translator
from live_tracker.liveness import load_liveness
from live_tracker.models import model_path
from live_tracker.dfine import DFineDetector
from live_tracker.objects import ObjectAnalyzer, ObjectDetector, ObjectSettings, Sighting
from live_tracker.people import load_gallery, with_access
from live_tracker.pipeline import RateMeter, Recognizer, RepeatedFrames, Result
from live_tracker.preview import PreviewServer
from live_tracker.recording import APPEAR, DEFAULT_EVERY_S, RecordGate, RecordRule, decision_subject, last_recorded, thing
from live_tracker.switching import make_switch
from live_tracker.timecard import TimecardAutomation
from live_tracker.video import VideoRecorder

log = logging.getLogger(__name__)

DECISION_HOLD_S = 3.0  # how long the recognition screen shows "hello" or "not recognized"
SYNC_EVERY_S = 1.0
PURGE_EVERY_S = 3600.0
# The model file behind each kind of record a camera makes of things, as Event.model.
THING_MODELS = {"objects": "yolox", "fire": "yolo26n-fire", "falls": "yolov8s-pose"}


def thing_model(spec: CameraSpec) -> str:
    """The model file behind a camera's record of a thing: for people and objects, the one its settings chose."""
    if spec.analysis == "objects" and ObjectSettings.parse(spec.settings).model == "dfine_m":
        return "dfine-m"
    return THING_MODELS.get(spec.analysis, spec.analysis)


@dataclass(frozen=True)
class CameraSpec:
    id: int | None  # None for a camera given with --source, which isn't in the database
    name: str
    url: str
    output_id: int | None = None  # the device output it switches for someone with access (DeviceOutput.id)
    part: str = ""  # "": the whole picture; "top" or "bottom": one lens of a two-lens camera
    region: str = ""  # "x,y,w,h" in fractions: the models only look here, the whole picture is still shown
    analysis: str = "faces"  # what runs on the picture: "faces", "objects", "fire", "falls", or "" for nothing
    settings: str = "{}"  # the analysis's own settings, as JSON (Camera.model_settings)
    record_mode: str = APPEAR  # when a photo of what the model finds is kept (recording.RecordRule)
    record_every_s: int = DEFAULT_EVERY_S
    record_while_present: bool = True

    @property
    def channel(self) -> str:
        return f"cam{self.id or 0}"


class CameraWorker:
    """One camera on its own thread: frames for the web UI, and its AI model's analysis.

    `source` may be shared: the two lenses of a two-lens camera arrive in one picture, read once.
    A camera whose model isn't downloaded keeps sending its picture, and says so in its status.
    """

    def __init__(self, spec: CameraSpec, service: VisionService, source: Camera | PushedCamera) -> None:
        self.spec = spec
        self._service = service
        self._camera = source
        self.analyzer: Recognizer | ObjectAnalyzer | None = None
        self.model_missing = False
        rule = RecordRule(spec.record_mode, spec.record_every_s, spec.record_while_present)
        self.gate = RecordGate(rule, service.last_recorded(spec, rule))
        try:
            if spec.analysis == "faces":
                self.analyzer = service.make_recognizer()
            elif spec.analysis == "objects":
                settings = ObjectSettings.parse(spec.settings)
                detector = service.make_dfine_detector() if settings.model == "dfine_m" else service.make_detector()
                self.analyzer = ObjectAnalyzer(detector, settings, service.translate)
            elif spec.analysis == "fire":
                self.analyzer = ObjectAnalyzer(service.make_fire_detector(), FireSettings.parse(spec.settings),
                                               service.translate)
            elif spec.analysis == "falls":
                self.analyzer = ObjectAnalyzer(service.make_fall_detector(), FallSettings.parse(spec.settings),
                                               service.translate, context=(PERSON,))
        except Exception:  # a missing or damaged model file must not stop the other cameras
            log.exception("camera %s: its AI model can't be loaded", spec.name)
            self.model_missing = True
        self.status: dict = {"name": spec.name, "online": False, "state": "offline",
                             "model_missing": self.model_missing}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=spec.channel, daemon=True)

    @property
    def ended(self) -> bool:
        return self._camera.ended

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)

    def _run(self) -> None:
        cfg = self._service.cfg
        rate = RateMeter()
        repeats = RepeatedFrames()
        seq = 0
        held: tuple[str, str | None] | None = None  # (state, person) shown for a moment after a decision
        held_until = 0.0
        while not self._stop.is_set():
            frame = self._camera.next_frame(seq, timeout=cfg.camera.stale_after_s)
            if frame is None:
                if self._camera.ended:
                    break
                self.status = {**self.status, "online": False, "state": "offline", "fps": 0}
                continue
            seq = frame.seq
            frame = part_of(frame, self.spec.part)
            if repeats.skip(frame):
                continue
            # The whole frame is shown and recorded; the models only see inside the analysis region.
            scene = masked(frame, self.spec.region)
            result = self.analyzer.process(scene, repeats.frozen(frame)) if self.analyzer else Result()
            if result.decision:
                keep = self.gate.allow(decision_subject(result.decision.kind, result.decision.person))
                self._service.on_decision(self.spec, frame, result, keep=keep)
                held, held_until = (result.decision.kind, result.decision.person), time.monotonic() + DECISION_HOLD_S
            elif result.staying:
                if self.gate.allow(decision_subject(result.staying.kind, result.staying.person), staying=True):
                    self._service.on_staying(self.spec, frame, result)
            for sighting in result.sightings:
                if self.gate.allow(thing(sighting.kind), staying=sighting.staying):
                    self._service.on_sighting(self.spec, frame, result, sighting)
            state, person = held if held and time.monotonic() < held_until else (result.state, None)
            self._publish(frame, result)
            self.status = {
                "name": self.spec.name,
                "online": True,
                "fps": round(rate.tick(), 1),
                "size": f"{frame.image.shape[1]}x{frame.image.shape[0]}",
                "state": state,
                "problem": result.problem if state == "adjust" else "",
                "person": person,
                "person_name": self._service.gallery.name(person) if person else None,
                "model_missing": self.model_missing,
            }

    def _publish(self, frame: Frame, result: Result) -> None:
        preview = self._service.preview
        channel = self.spec.channel
        preview.publish(f"{channel}-raw", frame.image)
        preview.publish(channel, render(frame.image, result.overlays, []))
        if self.spec.analysis == "faces":  # the recognition screen shows only the main face's box, never names
            boxes = [Overlay(o.face, "", o.tone) for o in result.overlays if o.face is result.face]
            preview.publish(f"{channel}-kiosk", render(frame.image, boxes, []))


class VisionService:
    def __init__(self, cfg: Config, source: str | None = None) -> None:
        self.cfg = cfg
        self.source = source  # a single camera to use instead of the database's, for tests
        self.db = Database(cfg.db_path)
        self.db.migrate()
        self.preview = PreviewServer(cfg.preview.host, cfg.preview.port, self.receive_frame)
        self.gallery = Gallery(cfg.recognition.model, [], [])
        self._translate = Translator(cfg.web.language)
        self._liveness = load_liveness(cfg.paths.models_dir, cfg.liveness.threshold)
        self._events = EventLog(self.db, cfg.paths.data_dir)
        self.devices = DeviceManager(cfg, self.db)
        self._switch = make_switch(cfg.devices.mode, self.devices)
        self._with_access: set[str] = set()
        self._workers: dict[int | None, CameraWorker] = {}
        self._sources: dict[str, Camera | PushedCamera] = {}  # by address: the cameras cut from one picture share it
        self._versions: dict[str, str | None] = {}
        self._stop = threading.Event()
        video = cfg.video
        self.video = VideoRecorder("" if source else video.dir, video.segment_minutes, video.keep_free_gb,
                                   video.ffmpeg, cfg.camera.reconnect_delay_s)
        self._streams: dict[str, list[str]] = {}  # each address recorded, with the cameras it carries
        self.timecard = TimecardAutomation(self.db, self._translate)

    def translate(self, text: str) -> str:
        """UI text in the service's language, for what is drawn on the pictures."""
        return self._translate(text)

    def make_detector(self) -> ObjectDetector:
        return ObjectDetector(model_path(self.cfg.paths.models_dir, "yolox"))

    def make_dfine_detector(self) -> DFineDetector:
        return DFineDetector(model_path(self.cfg.paths.models_dir, "dfine_m"))

    def make_fire_detector(self) -> FireDetector:
        return FireDetector(model_path(self.cfg.paths.models_dir, "fire_yolo26n"))

    def make_fall_detector(self) -> FallDetector:
        return FallDetector(model_path(self.cfg.paths.models_dir, "pose_yolov8s"))

    def make_recognizer(self) -> Recognizer:
        detector = FaceDetector(
            model_path(self.cfg.paths.models_dir, "yunet"),
            self.cfg.detection.score_threshold,
            self.cfg.detection.detect_width,
        )
        embedder = load_embedder(self.cfg.recognition.model, self.cfg.paths.models_dir)
        return Recognizer(self.cfg, detector, embedder, self.gallery, self._liveness, self._translate)

    def run(self) -> None:
        log.info("recognition model %s, devices mode %s", self.cfg.recognition.model, self.cfg.devices.mode)
        if self._liveness.name == "none":
            log.warning("no liveness check: a photo of a person would be accepted. Download it in Settings, AI models.")
        self.preview.start()
        self.devices.start()
        self.timecard.start()
        last_purge = float("-inf")
        try:
            while not self._stop.is_set():
                self._sync()
                if time.monotonic() - last_purge > PURGE_EVERY_S:
                    last_purge = time.monotonic()
                    purged = purge_events(self.db, self.cfg.paths.data_dir, self.cfg.storage.retention_days)
                    if purged:
                        log.info("deleted %d events older than %d days", purged, self.cfg.storage.retention_days)
                self.video.tick(self._streams)
                self.preview.set_status(self._status())
                if self.source and self._workers and all(w.ended for w in self._workers.values()):
                    break
                self._stop.wait(SYNC_EVERY_S)
        except KeyboardInterrupt:
            log.info("stopping")
        finally:
            for worker in self._workers.values():
                worker.stop()
            for source in self._sources.values():
                source.stop()
            self.video.stop()
            self.timecard.stop()
            self.devices.stop()
            self.preview.stop()

    def stop(self) -> None:
        self._stop.set()

    def receive_frame(self, channel: str, jpeg: bytes) -> bool:
        """Called from the local port's threads with a picture a browser took. False unless a running camera on
        that channel is one a browser films for: nothing can stand in for the picture of an IP camera."""
        url = next((w.spec.url for w in list(self._workers.values()) if w.spec.channel == channel), "")
        source = self._sources.get(url)
        return isinstance(source, PushedCamera) and source.push(jpeg)

    def last_recorded(self, spec: CameraSpec, rule: RecordRule) -> dict[str, datetime]:
        """The camera's last photo of each person and kind of thing that its rule still counts."""
        since = rule.remembered_since(datetime.now())
        return last_recorded(self.db, spec.id, since) if spec.id is not None and since else {}

    def on_decision(self, spec: CameraSpec, frame: Frame, result: Result, keep: bool = True) -> None:
        """Called from a camera's thread: switches the camera's device when it should, and records the event
        unless the camera's rule leaves this one out. The device is switched first, and the record says whether it
        was; a device that doesn't answer holds this camera for a few seconds at most."""
        decision = result.decision
        assert decision is not None
        name = self.gallery.name(decision.person) if decision.person else None
        action = ""  # the camera switches no device
        if spec.output_id is not None:
            action = "denied"
            if decision.kind == "recognized" and decision.person in self._with_access:
                action = self._switch.switch(name or "", spec.output_id)
        who = f" {name}" if name else ""
        device = f", device {action}" if action else ""
        if not keep:
            log.info("%s%s (score %.2f) at %s%s, no photo: the camera's rule", decision.kind, who, decision.score,
                     spec.name, device)
            return
        self._record_face(spec, frame, result, decision, name, action)
        log.info("%s%s (score %.2f) at %s%s", decision.kind, who, decision.score, spec.name, device)

    def on_staying(self, spec: CameraSpec, frame: Frame, result: Result) -> None:
        """Called from a camera's thread when the camera's rule wants another photo of someone recognized earlier
        in this visit, still in the picture. It isn't a new visit: no device is switched, and the record says none."""
        staying = result.staying
        assert staying is not None and staying.person is not None
        name = self.gallery.name(staying.person)
        self._record_face(spec, frame, result, staying, name, action="")
        log.info("recognized %s (score %.2f) at %s, still there", name, staying.score, spec.name)

    def _record_face(self, spec: CameraSpec, frame: Frame, result: Result, decision: Decision, name: str | None,
                     action: str) -> None:
        self._events.record(
            decision,
            render(frame.image, result.overlays, [], width=1280),
            face=face_crop(frame.image, result.face.box) if result.face else None,
            camera_id=spec.id,
            person_name=name,
            action=action,
            model=self.cfg.recognition.model,
            liveness=self._liveness.name,
        )

    def on_sighting(self, spec: CameraSpec, frame: Frame, result: Result, sighting: Sighting) -> None:
        """Called from a camera's thread: records a kind of thing that stayed in the picture."""
        self._events.record_sighting(
            sighting,
            render(frame.image, result.overlays, [], width=1280),
            thumbnail=face_crop(frame.image, sighting.box, margin=0.25, size=360),
            camera_id=spec.id,
            model=thing_model(spec),
        )
        log.info("detected %s (%d, score %.2f) at %s", sighting.kind, sighting.count, sighting.score, spec.name)

    def _sync(self) -> None:
        """Reloads faces, cameras and devices when the web UI has changed them, and a camera's model once it's
        downloaded. Stops when Settings stops the system."""
        with self.db.session() as session:
            keys = (FACES_VERSION, CAMERAS_VERSION, MODELS_VERSION, DEVICES_VERSION, STOP_REQUESTS)
            versions = {key: get_setting(session, key, "0") for key in keys}
            # Only a stop asked after this service started: an earlier one was for the service that ran then.
            if self._versions and versions[STOP_REQUESTS] != self._versions[STOP_REQUESTS]:
                log.info("stopping: Settings stopped the system")
                self.stop()
                return
            if versions[FACES_VERSION] != self._versions.get(FACES_VERSION):
                self.gallery = load_gallery(session, self.cfg.recognition.model)
                self._with_access = with_access(session)
                for worker in self._workers.values():
                    if isinstance(worker.analyzer, Recognizer):
                        worker.analyzer.gallery = self.gallery
                log.info("faces loaded: %d people", len(self.gallery.people))
            models_changed = versions[MODELS_VERSION] != self._versions.get(MODELS_VERSION)
            if models_changed:
                self._reload_liveness()
                for key, worker in list(self._workers.items()):  # started again just below, with their model
                    if worker.model_missing:
                        worker.stop()
                        del self._workers[key]
            if models_changed or versions[CAMERAS_VERSION] != self._versions.get(CAMERAS_VERSION):
                if self.source:
                    specs = [CameraSpec(None, "source", self.source)]
                else:
                    rows = session.scalars(select(CameraRow).where(CameraRow.enabled).order_by(CameraRow.id))
                    specs = [CameraSpec(c.id, c.name, c.url, output_id=c.output_id, part=c.part,
                                        region=c.analysis_region, analysis=c.analysis, settings=c.model_settings,
                                        record_mode=c.record_mode, record_every_s=c.record_every_s,
                                        record_while_present=c.record_while_present) for c in rows]
                self._apply(specs)
            if versions[DEVICES_VERSION] != self._versions.get(DEVICES_VERSION):
                self.devices.load(session)
        self._versions = versions

    def _reload_liveness(self) -> None:
        """The liveness check, once its model is downloaded or after it's removed, for every face camera."""
        liveness = load_liveness(self.cfg.paths.models_dir, self.cfg.liveness.threshold)
        if liveness.name == self._liveness.name:
            return
        self._liveness = liveness
        for worker in self._workers.values():
            if isinstance(worker.analyzer, Recognizer):
                worker.analyzer.liveness = liveness
        log.info("liveness check: %s", liveness.name)

    def _apply(self, specs: list[CameraSpec]) -> None:
        wanted = {spec.id: spec for spec in specs}
        for key, worker in list(self._workers.items()):
            if wanted.get(key) != worker.spec:
                worker.stop()
                del self._workers[key]
                log.info("camera %s stopped", worker.spec.name)
        for url in self._sources.keys() - {spec.url for spec in specs}:  # no camera reads it any more
            self._sources.pop(url).stop()
        for key, spec in wanted.items():
            if key not in self._workers:
                if spec.url not in self._sources:
                    self._sources[spec.url] = self._open(spec.url)
                self._workers[key] = CameraWorker(spec, self, self._sources[spec.url])
                self._workers[key].start()
                log.info("camera %s started%s", spec.name, " (switches a device)" if spec.output_id else "")
        if not self._workers:
            log.warning("no cameras: add one in the web UI (Cameras)")
        streams: dict[str, list[str]] = {}
        for spec in specs:
            streams.setdefault(spec.url, []).append(spec.name)
        self._streams = streams
        self.video.apply(streams)

    def _open(self, url: str) -> Camera | PushedCamera:
        if is_browser(url):
            return PushedCamera().start()
        return Camera(url, self.cfg.camera.reconnect_delay_s, loop=self.source is None).start()

    def _status(self) -> dict:
        return {
            "model": self.cfg.recognition.model,
            "liveness": self._liveness.name,
            "devices_mode": self.cfg.devices.mode,
            "people": len(self.gallery.people),
            "cameras": {str(spec_id or 0): worker.status for spec_id, worker in self._workers.items()},
            "video": self.video.status(),
            **self.devices.status(),
        }
