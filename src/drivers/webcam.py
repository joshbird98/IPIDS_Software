"""A webcam read in its own thread, keeping only the newest frame, for the stage meter service.

    cam = Webcam({"index": 0, "backend": "dshow", "width": 1280, "height": 720, "fps": 30, "fourcc": "MJPG"})
    cam.start()
    got = cam.latest(after_n=None)       # (frame, time, number) of the newest frame, or None
    cam.frame_age()                      # seconds since the last frame (inf before the first)
    cam.close()

The thread reads the camera as fast as it delivers and keeps only the newest frame and the time it
arrived, so a slow reader never builds up lag in the driver's buffer. If the camera can't be opened,
or stops giving frames, the thread tries again every couple of seconds on its own (unplugged and
plugged back in, it comes back).

Settings (config/stage_meter_config.json "camera"): index (0 = the first camera Windows lists), backend
("dshow", "msmf" or "any": DirectShow opens most webcams quickly on Windows), width, height, fps, fourcc
("MJPG" lets a USB 2 webcam give 1280 x 720 at 30 fps), and optionally autofocus, focus, auto_exposure,
exposure (what a value means depends on the backend and the camera: on DirectShow often
auto_exposure 0.25 for manual and an exposure such as -6). null leaves the camera's own setting.

Needs OpenCV (opencv-python-headless), imported only when the camera is opened.

Written with Claude (Anthropic), December 2026.
"""
import logging
import threading
import time

from src.drivers.led_meter_ocr import require_cv2

log = logging.getLogger("webcam")

REOPEN_AFTER_FAILS = 15         # reads in a row without a frame, then the camera is opened afresh
RETRY_S = 2.0                   # between attempts to open it


class Webcam:
    def __init__(self, cfg: dict):
        self.c = dict(cfg or {})
        self.cap = None
        self.lock = threading.Lock()
        self.frame, self.t, self.n = None, None, 0
        self.opened = False
        self.error = ""                 # why it isn't delivering ('' while it is)
        self.running = False
        self.thread = None

    def describe(self) -> str:
        c = self.c
        return (f"camera {c.get('index', 0)} ({str(c.get('backend') or 'any')}, "
                f"{c.get('width', '?')} x {c.get('height', '?')})")

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        require_cv2()
        self.running = True
        self.thread = threading.Thread(target=self._loop, name="webcam", daemon=True)
        self.thread.start()

    def _open(self) -> bool:
        cv2 = require_cv2()
        c = self.c
        backend = {"dshow": cv2.CAP_DSHOW, "msmf": cv2.CAP_MSMF}.get(str(c.get("backend") or "").lower(),
                                                                       cv2.CAP_ANY)
        self._release()
        cap = cv2.VideoCapture(int(c.get("index", 0)), backend)
        if c.get("fourcc"):
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*str(c["fourcc"])[:4].ljust(4)))
        for prop, key in ((cv2.CAP_PROP_FRAME_WIDTH, "width"), (cv2.CAP_PROP_FRAME_HEIGHT, "height"),
                          (cv2.CAP_PROP_FPS, "fps"), (cv2.CAP_PROP_AUTOFOCUS, "autofocus"),
                          (cv2.CAP_PROP_FOCUS, "focus"), (cv2.CAP_PROP_AUTO_EXPOSURE, "auto_exposure"),
                          (cv2.CAP_PROP_EXPOSURE, "exposure")):
            if c.get(key) is not None:
                try:
                    cap.set(prop, float(c[key]))
                except (cv2.error, TypeError, ValueError):     # a property this camera doesn't have
                    pass
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except cv2.error:
            pass
        self.cap = cap
        ok = bool(cap.isOpened())
        self.error = "" if ok else f"{self.describe()} could not be opened (not plugged in, or in use?)"
        return ok

    def _release(self):
        if self.cap is not None:
            try:
                self.cap.release()
            except Exception:   # (OpenCV raises its own error types; letting go must never fail)
                pass
            self.cap = None

    def _loop(self):
        fails = 0
        while self.running:
            if self.cap is None or not self.opened:
                self.opened = self._open()
                if not self.opened:
                    time.sleep(RETRY_S)
                    continue
            try:
                ok, frame = self.cap.read()
            except Exception as e:      # a driver error mid-read: treat as no frame
                ok, frame = False, None
                self.error = f"{type(e).__name__}: {e}"
            t = time.time()
            if not ok or frame is None:
                fails += 1
                if fails >= REOPEN_AFTER_FAILS:
                    self.error = f"{self.describe()} stopped giving frames"
                    log.warning("%s - opening it again", self.error)
                    fails = 0
                    self.opened = False
                    time.sleep(RETRY_S)
                else:
                    time.sleep(0.02)
                continue
            fails = 0
            self.error = ""
            with self.lock:
                self.frame, self.t, self.n = frame, t, self.n + 1

    def latest(self, after_n=None):
        """(frame, time, number) of the newest frame, or None if there is none newer than after_n."""
        with self.lock:
            if self.frame is None or (after_n is not None and self.n <= after_n):
                return None
            return self.frame, self.t, self.n

    def frame_age(self) -> float:
        with self.lock:
            return float("inf") if self.t is None else max(0.0, time.time() - self.t)

    def close(self):
        self.running = False
        if self.thread is not None:
            self.thread.join(timeout=3.0)
        self._release()


class VideoFile:
    """A recorded video read as if it were the camera (its own clock: frame number / fps), for checking the
    reader on the bench's recordings (service_stage_meter.py --video)."""

    def __init__(self, path: str):
        cv2 = require_cv2()
        self.cap = cv2.VideoCapture(path)
        if not self.cap.isOpened():
            raise OSError(f"can't open the video {path}")
        self.fps = self.cap.get(cv2.CAP_PROP_FPS) or 30.0
        self.n, self.done = 0, False

    def read(self):
        """(frame, time in the video) of the next frame, or None at the end."""
        ok, frame = self.cap.read()
        if not ok:
            self.done = True
            return None
        self.n += 1
        return frame, (self.n - 1) / self.fps

    def close(self):
        self.cap.release()
