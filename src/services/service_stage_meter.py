"""Stage current meter: the beam current on the sample, read off a panel meter by a webcam, and dose
(fluence) recording.

The meter is a Lascar EM32-1B-LED (3 1/2 digits, 200 mV full scale) across a 509 kOhm resistor in the
sample's bias lead. Its positive terminal (IHI) goes to the supply side of the resistor and its negative
terminal (ILO, tied to the meter's 0 V by J2) to the feedthrough, so a negative-ion beam landing on the
sample reads positive (polarity +1). The decimal point jumper is set for XX.X mV and CAL trimmed against
the Keithley 6221 so the display shows true mV: 1 mV is 1.96 nA, full scale (199.9 mV) 393 nA. The meter,
its battery and leads float at the sample's potential, so their own leakage to ground counts as beam
current: measure the dark current with the beam off and the bias on.

    I = polarity x (display x display_unit_V - offset_V) / r_shunt_ohm

A frame is read by src/drivers/led_meter_ocr.py, which refuses any frame it can't read with confidence;
a new value counts only once three frames in a row agree (confirm_frames). The doses are counted by
src/core/dose_recorder.py, here in the service, so a dose goes on counting whatever the HMI does.

Telemetry (TOPIC_STAGE_METER_DATA on ZMQ_PORT_STAGE_METER_PUB, 10 times a second):
    ion_beam.endstation.stage_meter.rb_current     the beam current on the sample (A); null unless the
                                                   reading is fresh and in range (stat_valid)
    ion_beam.endstation.stage_meter.rb_display     what the display shows (mV), null unless valid
    ion_beam.endstation.stage_meter.stat_valid / stat_overrange / stat_no_camera
    ion_beam.endstation.stage_meter.status         why it isn't reading ('' while it is)
    ... and the calibration (cal_*), the read rate, the latest frame's verdict
    ion_beam.endstation.dose.*                     the dose being recorded: state, rb_charge (C),
                                                   rb_fluence (cm-2), rb_progress, rb_eta (s), the dark
                                                   current, stat_target_reached, stat_not_counting ...
    ion_beam.endstation.dose_plan.*                the spot plan (src/core/dose_plan.py): its step, what the
                                                   operator is to do (title, hero, text, values, buttons),
                                                   the spots and their progress, rb_gain (k), rb_beam (the
                                                   beam inferred), rb_cup, stat_recalibrate, stat_attention
Pictures (TOPIC_STAGE_METER_IMAGE on ZMQ_PORT_STAGE_METER_IMG): [topic, JSON header, JPEG] twice a second,
the display as the reader saw it; the whole frame after cmd_full_frame.

Commands (src/core/commands.py, subsystem "stage_meter"):
    ion_beam.endstation.dose.cmd_start        {spot, species, atoms_per_ion, charge_per_ion, aperture_mm,
                                               magnification, shape, area_cm2, target_cm2, bias_kV, notes}
    ion_beam.endstation.dose.cmd_pause / cmd_resume
    ion_beam.endstation.dose.cmd_stop         "complete" or "aborted" (logged either way)
    ion_beam.endstation.dose.cmd_measure_dark seconds (beam off, bias on)
    ion_beam.endstation.dose.cmd_set_dark     amps
    ion_beam.endstation.dose.cmd_plan_set     the plan {name, species, aperture_mm, beam_energy_keV,
                                               edge_caliper_mm, caliper_inwards, drift_pct, recal_min, reach_mm,
                                               count_by ("meter" or "time"), spots: [{name, distance_mm, bias_kV,
                                               target_cm2, spot_mm, notes, species, mass_amu, atoms_per_ion,
                                               beam_keV, expected_nA}], ...}; while it runs, the spots still to do
                                               can change, and the spot under way's target and notes
    ion_beam.endstation.dose.cmd_plan_clear / cmd_plan_start / cmd_plan_stop
    ion_beam.endstation.dose.cmd_plan_action  {action, step, value}: the operator's press in a step
    ion_beam.endstation.stage_meter.cmd_calibration  {r_shunt_ohm, offset_V, polarity, points, note}:
                                               saved as this PC's lab settings (config/lab/)
    ion_beam.endstation.stage_meter.cmd_resistor     ohms: another resistor fitted (another current range),
                                               the offset and polarity kept; saved the same way
    ion_beam.endstation.stage_meter.cmd_snapshot / cmd_full_frame / cmd_find_display

The Faraday cup's current for the spot plan comes from the SMU's telemetry (ion_beam.beamline.faraday.smu
.rb_current, its size, once the range has settled), whether the cup is in from the PLC's, and the analysing
magnet's setpoint and readback (for parking the beam) from the magnet's. A plan counted by time parks the beam by
itself at each spot's target: the service sends the magnet's setpoint (ion_beam.beamline.magnet
.sp_requested_current, origin "stage_meter", under no lease, so a recipe holding the magnet refuses it and the
plan asks the operator to park).

Files (in data/, or data_sim/ in the simulator): fluence/fluence_log.csv (one row per dose),
fluence/readings/ (each dose's readings), stage_meter/readings/ (every confirmed reading, by day),
stage_meter/snapshots/, stage_meter/reader_state.json (where the display is and how big, so a restart
reads at once), stage_meter/dose_plan.json (the spot plan and its progress).

    python src/services/service_stage_meter.py                  run (the service manager starts it)
    python src/services/service_stage_meter.py --image f.jpg    read one saved frame, print what it says
    python src/services/service_stage_meter.py --video f.mp4    read a recording, print each new reading

Needs OpenCV (pip install opencv-python-headless); without it the service runs and says so.

Written with Claude (Anthropic), December 2026, from the earlier DMM camera service on the master branch.
"""
import argparse
import json
import logging
import os
import sys
import threading
import time
from collections import deque
from dataclasses import asdict

if __name__ == "__main__":      # run as a script: the project root on the path, for "src."
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import numpy as np
import orjson
import zmq

from src.core import lab_config, paths
from src.core.commands import SUCCESS, CommandClient, bind_retrying
from src.core.device_service import DeviceService
from src.core.dose_plan import PLAN_FILE, PlanError, PlanRunner
from src.core.dose_recorder import FLUENCE_DIR, DoseRecorder, DoseSpec
from src.core.log_setup import Throttle, setup_logging
from src.core.network_map import (COMMAND_ENDPOINTS, TOPIC_MAGNET_DATA, TOPIC_PLC_DATA, TOPIC_SMU_DATA,
                                  TOPIC_STAGE_METER_DATA, TOPIC_STAGE_METER_IMAGE, ZMQ_PORT_MAGNET_PUB,
                                  ZMQ_PORT_PLC_PUB, ZMQ_PORT_SMU_PUB, ZMQ_PORT_STAGE_METER_CMD,
                                  ZMQ_PORT_STAGE_METER_IMG, ZMQ_PORT_STAGE_METER_PUB)
from src.core.os_helper import harden_windows_process
from src.core.paths import simulation_enabled
from src.drivers import led_meter_ocr as ocr

CONFIG_FILE = "stage_meter_config.json"
METER = "ion_beam.endstation.stage_meter"
DOSE = "ion_beam.endstation.dose"
PLAN = "ion_beam.endstation.dose_plan"
CUP = "ion_beam.beamline.faraday.smu"
CUP_IN = "ion_beam.beamline.diagnostics.stat_fc_inserted"
MAGNET = "ion_beam.beamline.magnet"
MAGNET_SP = f"{MAGNET}.sp_requested_current"
STATE_DIR = os.path.join(paths.DATA_DIR, "stage_meter")
CALIBRATION_KEYS = ("r_shunt_ohm", "offset_V", "polarity", "calibration")
NO_FRAMES_S = 2.0               # no frame for this long: the camera isn't delivering
READ_RATE_S = 5.0               # the share of frames read, over this long

DEFAULTS = {
    "camera": {"index": 0, "backend": "dshow", "width": 1280, "height": 720, "fps": 30, "fourcc": "MJPG",
               "autofocus": 0, "focus": None, "auto_exposure": None, "exposure": None},
    "reader": {},
    "layout": {},
    "display_unit_V": 0.001,
    "r_shunt_ohm": 509000.0,
    "offset_V": 0.0,
    "polarity": 1,
    "calibration": {"date": "", "points": [], "note": ""},
    "confirm_frames": 3,
    "stale_s": 1.5,
    "frames_per_s": 15.0,           # frames read a second: the meter updates 2.5 times a second, so 6 frames
    "sim_frames_per_s": 12.0,       # show each reading, and confirm_frames of them must agree
    "picture_every_s": 0.5,
    "picture_height": 200,
    "log_readings": True,
    "dose_tail_s": 0.8,
    "not_counting_after_s": 3.0,
}

log = logging.getLogger("service_stage_meter")


def merged_config(loaded: dict) -> dict:
    """DEFAULTS with the config file on top, section by section."""
    cfg = json.loads(json.dumps(DEFAULTS))
    for key, value in (loaded or {}).items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    return cfg


def current_from_display(value: float, cfg: dict) -> float:
    """The current (A) for a number on the display (display units)."""
    volts = value * float(cfg["display_unit_V"]) - float(cfg.get("offset_V") or 0.0)
    return float(cfg["polarity"]) * volts / float(cfg["r_shunt_ohm"])


def full_scale_current(cfg: dict) -> float:
    """The largest current the display can show (199.9 mV across the resistor)."""
    layout = ocr.LedLayout.from_dict(cfg.get("layout"))
    full = layout.positions - (1 if layout.half_digit else 0)
    counts = (2 * 10 ** full if layout.half_digit else 10 ** full) - 1
    top = counts / 10 ** layout.decimal_places * float(cfg["display_unit_V"])
    return top / float(cfg["r_shunt_ohm"])


def make_reader(cfg: dict, memory=None):
    return ocr.LedMeterReader(ocr.LedReaderConfig.from_dict(cfg.get("reader")),
                              ocr.LedLayout.from_dict(cfg.get("layout")), memory=memory)


def check_calibration(value) -> tuple:
    """(calibration dict, '') or (None, why not) for a cmd_calibration value."""
    if not isinstance(value, dict):
        return None, "the calibration must be an object {r_shunt_ohm, offset_V, polarity, points, note}"
    try:
        r = float(value["r_shunt_ohm"])
        off = float(value.get("offset_V", 0.0))
        pol = int(value.get("polarity", 1))
    except (KeyError, TypeError, ValueError):
        return None, "r_shunt_ohm, offset_V and polarity must be numbers"
    if not 1e3 <= r <= 1e10:
        return None, f"the slope ({r:g} Ohm) must be between 1 kOhm and 10 GOhm"
    if abs(off) > 0.05:
        return None, f"the offset ({off * 1e3:g} mV) must be within +/-50 mV"
    if pol not in (1, -1):
        return None, "the polarity must be +1 or -1"
    points = []
    for p in value.get("points") or []:
        try:
            points.append([float(p[0]), float(p[1])])
        except (TypeError, ValueError, IndexError):
            return None, f"a calibration point {p!r} isn't [current nA, display mV]"
    if len(points) > 50:
        return None, "at most 50 calibration points"
    note = str(value.get("note") or "")[:200]
    return {"r_shunt_ohm": r, "offset_V": off, "polarity": pol,
            "calibration": {"date": time.strftime("%Y-%m-%d %H:%M"), "points": points, "note": note}}, ""


def check_spec(value) -> tuple:
    """(DoseSpec, '') or (None, why not) for a cmd_start value."""
    if not isinstance(value, dict):
        return None, "the dose must be described: {spot, species, aperture_mm, magnification, target_cm2, ...}"
    try:
        spec = DoseSpec.from_dict(value)
        area = spec.area()
    except (TypeError, ValueError) as e:
        return None, f"the dose's description has a bad value ({e})"
    if not spec.spot.strip():
        return None, "give the spot a name"
    if not (area > 0 and area < 1e3):
        return None, f"the area ({area:g} cm2) must be more than 0"
    if spec.target_cm2 is not None and not spec.target_cm2 > 0:
        return None, "the target fluence must be more than 0 (or none)"
    return spec, ""


def _jpeg(img, quality=80):
    cv2 = ocr.require_cv2()
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    return buf.tobytes() if ok else None


# ----------------------------------------------------------------------------------------------------------
class FrameReader:
    """Reads the display in a thread of its own, so that a slow frame (the first search of the whole frame
    for the display can take a second) never holds up the service's commands and telemetry. The service
    takes the results (time, reading) in order with take(); the newest picture for the panel is in
    picture. Requests (find the display afresh, a whole frame, a snapshot) are carried out in the thread."""

    def __init__(self, source, cfg: dict, memory=None, state_path=None, fps=10.0):
        self.source = source
        self.cfg = cfg
        self.reader = make_reader(cfg, memory)
        self.state_path = state_path
        self.period = 1.0 / max(0.5, float(fps))
        self.lock = threading.Lock()
        self.results = deque(maxlen=600)
        self.picture = None             # (header, jpeg bytes): the newest, taken by the service
        self.requests = deque()
        self.frame = self.reading = None
        self.last_n = None
        self.fps = 0.0
        self._fps_n, self._fps_t = 0, time.monotonic()
        self._t_picture = 0.0
        self._t_saved = time.monotonic()
        self.error = ""
        self._errors = Throttle(300.0)
        self.running = False
        self.thread = threading.Thread(target=self._run, name="stage-meter-reader", daemon=True)

    def start(self):
        self.running = True
        self.thread.start()

    def request(self, what, arg=None):
        self.requests.append((what, arg))

    def take(self):
        """The results since the last call: [(frame time, LedReading)], oldest first."""
        with self.lock:
            out = list(self.results)
            self.results.clear()
        return out

    def take_picture(self):
        with self.lock:
            pic, self.picture = self.picture, None
        return pic

    def _run(self):
        while self.running:
            started = time.monotonic()
            try:
                self._requests()
                self._step()
            except Exception as e:      # one bad frame must not stop the reading
                self.error = f"{type(e).__name__}: {e}"
                if (n := self._errors.ready("step")) is not None:
                    log.exception("Reading a frame failed%s", Throttle.suffix(n))
            spare = self.period - (time.monotonic() - started)
            time.sleep(spare if spare > 0 else 0.002)
        self.save_memory()

    def _step(self):
        got = self.source.latest(self.last_n)
        if got is None:
            return
        frame, t, n = got
        self.last_n = n
        r = self.reader.read(frame, now=t)
        self.frame, self.reading = frame, r
        self.error = ""
        with self.lock:
            self.results.append((t, r))
        self._fps_n += 1
        now = time.monotonic()
        if now - self._fps_t >= 3.0:
            self.fps = self._fps_n / (now - self._fps_t)
            self._fps_n, self._fps_t = 0, now
        if now - self._t_picture >= float(self.cfg.get("picture_every_s") or 0.5):
            self._t_picture = now
            self._picture("display", t)
        if now - self._t_saved >= 60.0:
            self._t_saved = now
            self.save_memory()

    def _picture(self, kind, t):
        if self.frame is None:
            return
        r = self.reading
        if kind == "frame":
            cv2 = ocr.require_cv2()
            h, w = self.frame.shape[:2]
            s = min(1.0, 960.0 / w)
            img = cv2.resize(self.frame, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s < 1.0 else \
                self.frame.copy()
            g = (r.geometry if r is not None and r.geometry else None) or \
                (self.reader.track[-1] if self.reader.track else None)
            if g is not None and g.get("quad"):
                pts = np.array([[x * s, y * s] for x, y in g["quad"]], np.int32)
                cv2.polylines(img, [pts], True, (0, 255, 255), 2, cv2.LINE_AA)
        else:
            img = self.reader.annotate(self.frame, r, height=int(self.cfg.get("picture_height") or 200))
        jpg = _jpeg(img)
        if jpg:
            header = {"kind": kind, "ts": t, "text": r.text if (r is not None and r.ok) else None,
                      "width": int(img.shape[1]), "height": int(img.shape[0])}
            with self.lock:
                self.picture = (header, jpg)

    def _requests(self):
        while self.requests:
            what, arg = self.requests.popleft()
            if what == "find":
                self.reader.reset_tracking()
                self.reader.memory = {}
            elif what == "frame":
                self._picture("frame", time.time())
            elif what == "snapshot":
                self._snapshot(arg)

    def _snapshot(self, path):
        if self.frame is None:
            log.warning("Snapshot asked for, but there is no frame yet")
            return
        cv2 = ocr.require_cv2()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cv2.imwrite(path, self.frame)
        if self.reading is not None:
            with open(os.path.splitext(path)[0] + ".json", "w") as f:
                json.dump(self.reading.summary(), f, indent=1)

    def save_memory(self):
        if not self.state_path:
            return
        mem = self.reader.remember()
        if not mem:
            return
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"reader_memory": mem, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}, f, indent=1)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log.warning("Could not save where the display is: %s", e)

    def stop(self):
        self.running = False
        if self.thread.is_alive():
            self.thread.join(timeout=5.0)


def load_memory(path):
    try:
        with open(path) as f:
            return json.load(f).get("reader_memory") or {}
    except (OSError, ValueError, AttributeError):
        return {}


# ----------------------------------------------------------------------------------------------------------
class StageMeterService(DeviceService):
    NAME = "service_stage_meter"
    DEVICE_LABEL = "stage meter camera"
    PUB_ENDPOINT, CMD_ENDPOINT, TOPIC = ZMQ_PORT_STAGE_METER_PUB, ZMQ_PORT_STAGE_METER_CMD, TOPIC_STAGE_METER_DATA
    POLL_INTERVAL = 0.1
    MAX_CMD_AGE = 1.0
    RECONNECT_DELAYS = (2.0, 5.0, 10.0)
    SUBSYSTEMS = (METER, DOSE)
    REGISTRY_SOURCE = None          # (no setpoints with limits; its tags' source in the registry: service_stage_meter)

    def __init__(self, make_source=None, state_dir=None, fluence_dir=None):
        """make_source(cfg): the frame source to read (the tests' own); by default the webcam, or the
        simulated camera with SINDIE_SIMULATE. state_dir, fluence_dir: elsewhere than data/ (the tests)."""
        super().__init__()
        # The camera is optional equipment: say it is missing once, then every quarter of an hour
        self.throttle = Throttle(900.0)
        self.simulated = make_source is None and simulation_enabled()
        self.cfg = merged_config(self.load_config(CONFIG_FILE, {}))
        self.state_dir = state_dir or STATE_DIR
        self._make = make_source
        self.frames = None
        self.missing_cv = ""                # why the reader can't run on this PC ('' if it can)
        self.address = self._camera_text()

        self.img_socket = self.context.socket(zmq.PUB)
        self.img_socket.setsockopt(zmq.SNDHWM, 2)
        self.img_socket.setsockopt(zmq.LINGER, 0)
        bind_retrying(self.img_socket, ZMQ_PORT_STAGE_METER_IMG)

        self.filter = ocr.ConfirmFilter(self.cfg["confirm_frames"])
        self.recorder = DoseRecorder(fluence_dir or FLUENCE_DIR, tail_s=float(self.cfg["dose_tail_s"]))
        self.recorder.on_record = self._on_record
        if self.recorder.restore():
            sp = self.recorder.spec
            self.events.log_general(f"Dose of spot '{sp.spot}' carried on from before the service restarted: "
                                    f"paused, the time it was down booked as a gap - press Resume in the Stage "
                                    f"Meter panel to go on", severity="WARNING")
        self.plan = PlanRunner(self.recorder, os.path.join(self.state_dir, PLAN_FILE), event=self._plan_event,
                               meta=lambda: self._meta(None))
        if self.plan.step == "interrupted":
            self.events.log_general(f"Spot plan '{self.plan.plan.name}': spot {self.plan.spot.name} was being implanted "
                                    f"when the service stopped - its dose is paused; the Stage Meter panel asks "
                                    f"whether the stage is still at the spot", severity="WARNING")
        self.sub = self.context.socket(zmq.SUB)     # the cup's current (SMU), whether it is in (PLC), the magnet
        self.sub.setsockopt(zmq.LINGER, 0)
        self.sub.setsockopt(zmq.RCVHWM, 50)
        for endpoint in (ZMQ_PORT_SMU_PUB, ZMQ_PORT_PLC_PUB, ZMQ_PORT_MAGNET_PUB):
            self.sub.connect(endpoint)
        for topic in (TOPIC_SMU_DATA, TOPIC_PLC_DATA, TOPIC_MAGNET_DATA):
            self.sub.setsockopt(zmq.SUBSCRIBE, topic)
        # The automatic park of a plan counted by time: the magnet's setpoint sent from here (this thread only)
        self.cmd = CommandClient({"magnet": COMMAND_ENDPOINTS["magnet"]}, context=self.context, default_timeout=3.0)
        self.cmd.connect_all()
        self.sim_stage = None
        self.read_hist = deque()            # (frame time, read) over the last READ_RATE_S
        self.last_reading = None            # the newest frame's verdict
        self._t_rec = 0.0                   # the latest time given to the recorder (it only goes forward)
        self._t_result = time.time()
        self._camera_ok = None
        self._not_counting_since = None
        self._logged_status = ""
        self._log_file, self._log_day = None, None
        self.state[f"{METER}.stat_simulated"] = 1.0 if self.simulated else 0.0

    # ------------------------------------------------------------------ the camera
    def _camera_text(self) -> str:
        if self.simulated:
            return "the simulated camera"
        if self.frames is not None and hasattr(self.frames.source, "describe"):
            return self.frames.source.describe()
        c = self.cfg["camera"]
        return f"camera {c.get('index', 0)} ({c.get('backend') or 'any'}, {c.get('width')} x {c.get('height')})"

    def _make_source(self):
        if self._make is not None:
            return self._make(self.cfg)
        if self.simulated:
            from src.sim.smu import beam as beam_model
            from src.sim.stage_meter import FakeCamera, SimStage
            model = beam_model()
            self.sim_stage = SimStage(position=lambda: self.plan.stage, bias=lambda: self.plan.bias_kV)
            return FakeCamera(self.cfg, beam=lambda: self.sim_stage.current(model.beam_current()))
        from src.drivers.webcam import Webcam
        return Webcam(self.cfg["camera"])

    def connect_device(self) -> bool:
        """Start the camera and the reader (both carry on by themselves: a camera unplugged and plugged
        back in is opened again). Without OpenCV there is nothing to start: the service runs on, says so,
        and still keeps the dose's time; it looks for OpenCV again only when restarted."""
        try:
            source = self._make_source()
            source.start()
            fps = self.cfg["sim_frames_per_s"] if self.simulated else self.cfg["frames_per_s"]
            state_path = os.path.join(self.state_dir, "reader_state.json")
            self.frames = FrameReader(source, self.cfg, load_memory(state_path), state_path, fps=fps)
            self.frames.start()
        except ocr.MissingOpenCV as e:
            self.missing_cv = str(e)
            self.events.log_general(f"Stage meter: {e}. The stage current can't be read until it is installed "
                                    f"(then restart service_stage_meter).", severity="ERROR")
            return True
        self.missing_cv = ""
        return True

    def is_connected(self) -> bool:
        return self.frames is not None or bool(self.missing_cv)

    def after_connect(self, previous_failures: int):
        if self.frames is not None:
            self.events.log_general(f"Stage meter: reading {self._camera_text()}; R = {self._r_text()}, polarity "
                                    f"{int(self.cfg['polarity']):+d}")

    def permit(self, subsystem: str):
        # Doses and the calibration don't need the camera (a dose started blind counts once the meter is read)
        return True, ""

    def close_device(self):
        if self.frames is not None:
            self.frames.stop()
            try:
                self.frames.source.close()
            except Exception:       # letting go of the camera must never stop the shutdown
                log.exception("Closing the camera failed")
        rec = self.recorder
        if rec.pending is not None and rec.pending[0] == "stop":
            status, note, meta = rec.pending[2]
            rec.stop(status, time.time(), note=note, meta=meta, now=True)
        rec.save()
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None
        self.plan.save()
        self.img_socket.close(0)
        self.sub.close(0)
        self.cmd.close()

    def _r_text(self) -> str:
        return f"{float(self.cfg['r_shunt_ohm']) / 1e3:.3f} kOhm"

    # ------------------------------------------------------------------ readings
    def _valid(self, t: float, camera_ok: bool) -> bool:
        f = self.filter
        fresh = f.t_conf is not None and (t - f.t_conf) < float(self.cfg["stale_s"])
        return bool(fresh and camera_ok and not f.overrange)

    def _fresh_overrange(self, t: float) -> bool:
        f = self.filter
        return bool(f.overrange and f.t_conf is not None and (t - f.t_conf) < float(self.cfg["stale_s"]))

    def _feed(self, t: float, reading):
        """One frame's result, in order."""
        self.last_reading = reading
        self.read_hist.append((t, bool(reading.ok)))
        f = self.filter
        if f.update(reading.ok, reading.text, reading.value, t, reading.overrange):
            current = None if f.overrange else current_from_display(f.value, self.cfg)
            self.recorder.on_reading(current, f.t0, f.text, f.value, f.overrange)
            self.plan.on_stage_reading(f.t0, current)
            self._log_reading(f.t0, f.text, f.value, current, "over range" if f.overrange else "")
        self._t_rec = max(self._t_rec, t)
        self.recorder.on_frame(self._t_rec, self._valid(t, True), f.t_conf)

    def poll_device(self):
        if self.frames is None:             # (OpenCV missing)
            self.publish_unknown()
            return
        now = time.time()
        results = self.frames.take()
        for t, reading in results:
            self._feed(t, reading)
        if results:
            self._t_result = now
        camera_ok = self.frames.source.frame_age() < NO_FRAMES_S
        if not results and now - self._t_result > 0.25:     # nothing coming: time still passes for a dose
            self._t_rec = max(self._t_rec, now)
            self.recorder.on_frame(self._t_rec, self._valid(now, camera_ok), self.filter.t_conf)
        if camera_ok != self._camera_ok:
            if self._camera_ok is not None:
                if camera_ok:
                    self.events.log_general(f"Stage meter: frames from {self._camera_text()} again")
                elif (n := self.throttle.ready("frames")) is not None:
                    why = getattr(self.frames.source, "error", "") or "no frames"
                    self.events.log_general(f"Stage meter: {self._camera_text()} isn't delivering frames ({why})"
                                            f"{Throttle.suffix(n)}", severity="WARNING")
            self._camera_ok = camera_ok
        self._read_subs(now)
        self.plan.tick(now)
        self._plan_magnet(now)
        self._publish_meter(now, camera_ok)
        self._publish_dose(now)
        self._publish_plan(now)
        self._send_picture()

    def publish_unknown(self):
        """No reader (OpenCV missing, or not started yet): nothing measured, but a dose's time still passes."""
        now = time.time()
        self._t_rec = max(self._t_rec, now)
        self.recorder.on_frame(self._t_rec, False, self.filter.t_conf)
        self._read_subs(now)
        self.plan.tick(now)
        self._plan_magnet(now)
        self._publish_meter(now, False)
        self._publish_dose(now)
        self._publish_plan(now)

    # ------------------------------------------------------------------ the spot plan
    def _read_subs(self, now: float):
        """The SMU's and the PLC's telemetry since the last loop: the cup's current, whether the cup is in."""
        for _ in range(200):
            try:
                topic, payload = self.sub.recv_multipart(zmq.NOBLOCK)[:2]
            except zmq.Again:
                return
            except (zmq.ZMQError, ValueError):
                return
            try:
                d = orjson.loads(payload)
            except orjson.JSONDecodeError:
                continue
            if topic == TOPIC_SMU_DATA:
                i = d.get(f"{CUP}.rb_current")
                ok = d.get(f"{CUP}.stat_range_settled") == 1.0 and not d.get(f"{CUP}.stat_comms_fail")
                if ok and isinstance(i, (int, float)) and abs(i) < 1e-2:
                    self.plan.on_cup(now, float(i))
            elif topic == TOPIC_PLC_DATA and CUP_IN in d:
                v = d.get(CUP_IN)
                self.plan.on_cup(now, None, inserted=None if v is None else bool(v))
            elif topic == TOPIC_MAGNET_DATA:
                self.plan.on_magnet(now, d.get(f"{MAGNET}.sp_actual_current"), d.get(f"{MAGNET}.rb_current"))

    def _plan_magnet(self, now: float):
        """The spot plan's automatic park (a dose counted by time at its target): the magnet's setpoint goes from
        here, as the operator's would, under no lease; the magnet's answer goes back to the plan."""
        amps = self.plan.magnet_request(now)
        if amps is not None:
            cmd_id = self.cmd.send("magnet", MAGNET_SP, float(amps), origin="stage_meter", timeout=3.0)
            self.plan.magnet_sent(cmd_id, now)
        if amps is None and not self.cmd.inflight:
            return
        for reply in self.cmd.poll(0):
            ok = reply.get("status") in SUCCESS
            self.plan.magnet_reply(reply.get("id"), ok, reply.get("reason") or str(reply.get("status") or ""),
                                   time.time())

    def _plan_event(self, text: str, severity: str = "INFO"):
        self.events.log_general(text, severity=severity)

    def _publish_plan(self, now: float):
        for key, value in self.plan.snapshot(now).items():
            self.state[f"{PLAN}.{key}"] = value

    def _status_text(self, now: float, camera_ok: bool, valid: bool) -> str:
        if self.missing_cv:
            return self.missing_cv
        if self.frames is None:
            return "starting"
        if not camera_ok:
            why = getattr(self.frames.source, "error", "")
            age = self.frames.source.frame_age()
            return (f"no frames from {self._camera_text()}" + (f" for {age:.0f} s" if age != float("inf") else "")
                    + (f" ({why})" if why else ""))
        if self._fresh_overrange(now):
            return f"over range: more than {full_scale_current(self.cfg) * 1e9:.0f} nA (the meter's full scale)"
        if not valid:
            f, r = self.filter, self.last_reading
            why = (r.reason if r is not None and not r.ok else "") or (self.frames.error or "")
            if f.t_conf is None:
                return "display not read yet" + (f" ({why})" if why else "")
            return f"display not read for {now - f.t_conf:.0f} s" + (f" ({why})" if why else "")
        return ""

    def _publish_meter(self, now: float, camera_ok: bool):
        s, f, cfg, r = self.state, self.filter, self.cfg, self.last_reading
        valid = self._valid(now, camera_ok)
        while self.read_hist and self.read_hist[0][0] < now - READ_RATE_S:
            self.read_hist.popleft()
        held = current_from_display(f.value, cfg) if (f.value is not None and not f.overrange) else None
        status = self._status_text(now, camera_ok, valid)
        if status != self._logged_status and bool(status) != bool(self._logged_status):
            self._log_reading(now, status=status or "reading again")
        self._logged_status = status
        cal = cfg.get("calibration") or {}
        s.update({
            f"{METER}.rb_current": held if valid else None,
            f"{METER}.rb_display": (f.value if valid else None),
            f"{METER}.held_current": held,
            f"{METER}.display_text": f.text or "",
            f"{METER}.reading_ts": f.t0,
            f"{METER}.confirmed_ts": f.t_conf,
            f"{METER}.rb_age": (now - f.t_conf) if f.t_conf is not None else None,
            f"{METER}.seq": f.seq,
            f"{METER}.stat_valid": 1.0 if valid else 0.0,
            f"{METER}.stat_overrange": 1.0 if self._fresh_overrange(now) else 0.0,
            f"{METER}.stat_no_camera": 0.0 if camera_ok else 1.0,
            f"{METER}.stat_no_opencv": 1.0 if self.missing_cv else 0.0,
            f"{METER}.status": status,
            f"{METER}.rb_read_rate": (sum(ok for _, ok in self.read_hist) / len(self.read_hist))
            if self.read_hist else (0.0 if camera_ok else None),
            f"{METER}.rb_fps": round(self.frames.fps, 1) if self.frames is not None else None,
            f"{METER}.frame_ok": 1.0 if (r is not None and r.ok) else 0.0,
            f"{METER}.frame_text": r.text if (r is not None and r.ok) else "",
            f"{METER}.frame_reason": r.reason if r is not None else "",
            f"{METER}.frame_margin": round(r.margin, 3) if r is not None else None,
            f"{METER}.frame_fit": round(r.fit, 3) if r is not None else None,
            f"{METER}.cal_r_shunt_ohm": float(cfg["r_shunt_ohm"]),
            f"{METER}.cal_offset_V": float(cfg.get("offset_V") or 0.0),
            f"{METER}.cal_polarity": int(cfg["polarity"]),
            f"{METER}.cal_date": cal.get("date") or "",
            f"{METER}.cal_points": cal.get("points") or [],
            f"{METER}.cal_note": cal.get("note") or "",
            f"{METER}.display_unit_V": float(cfg["display_unit_V"]),
            f"{METER}.full_scale_current": full_scale_current(cfg),
            f"{METER}.camera": self._camera_text(),
        })

    def _publish_dose(self, now: float):
        rec, s = self.recorder, self.state
        snap = rec.snapshot(now)
        active = bool(snap["dose.active"])
        running = rec.s.state == "running" and rec.pending is None
        counting = running and rec.seg_start is not None
        if running and not counting:
            if self._not_counting_since is None:
                self._not_counting_since = now
        else:
            self._not_counting_since = None
        not_counting = (self._not_counting_since is not None and
                        now - self._not_counting_since >= float(self.cfg["not_counting_after_s"]))
        reason = ""
        if not_counting:
            why = s.get(f"{METER}.status") or "the stage meter isn't being read"
            reason = (f"Dose of spot '{rec.spec.spot}' not being counted for {now - self._not_counting_since:.0f} s:"
                      f" {why}")

        def si(key, scale=1.0):
            v = snap.get(key)
            return None if v is None else v * scale
        spec = snap.get("dose.spec") or {}
        s.update({
            f"{DOSE}.state": snap["dose.state"],
            f"{DOSE}.stat_active": 1.0 if active else 0.0,
            f"{DOSE}.stat_counting": 1.0 if counting else 0.0,
            f"{DOSE}.stat_not_counting": 1.0 if not_counting else 0.0,
            f"{DOSE}.not_counting_reason": reason,
            f"{DOSE}.stat_target_reached": 1.0 if (active and snap.get("dose.target_reached")) else 0.0,
            f"{DOSE}.stat_timed": 1.0 if (active and snap.get("dose.timed")) else 0.0,
            f"{DOSE}.record_id": snap.get("dose.record_id") or "",
            f"{DOSE}.spot": spec.get("spot", "") if active else "",
            f"{DOSE}.spec": spec if active else None,
            f"{DOSE}.rb_charge": si("dose.charge_uC", 1e-6),
            f"{DOSE}.rb_raw_charge": si("dose.raw_charge_uC", 1e-6),
            f"{DOSE}.rb_fluence": snap.get("dose.fluence_cm2"),
            f"{DOSE}.rb_target": snap.get("dose.target_cm2"),
            f"{DOSE}.rb_progress": snap.get("dose.progress"),
            f"{DOSE}.rb_eta": snap.get("dose.eta_s"),
            f"{DOSE}.rb_rate": si("dose.rate_nA", 1e-9),
            f"{DOSE}.rb_area": snap.get("dose.area_cm2"),
            f"{DOSE}.rb_spot_size": snap.get("dose.spot_mm"),
            f"{DOSE}.rb_elapsed": snap.get("dose.elapsed_s"),
            f"{DOSE}.rb_beam_time": snap.get("dose.beam_s"),
            f"{DOSE}.rb_paused_time": snap.get("dose.paused_s"),
            f"{DOSE}.rb_gap_time": snap.get("dose.gap_s"),
            f"{DOSE}.rb_missed_charge": si("dose.missed_uC_est", 1e-6),
            f"{DOSE}.rb_overrange_time": snap.get("dose.overrange_s"),
            f"{DOSE}.rb_readings": snap.get("dose.n_readings"),
            f"{DOSE}.tail_until": snap.get("dose.tail_until"),
            f"{DOSE}.notes": snap.get("dose.notes") or [],
            f"{DOSE}.rb_dark_current": si("dose.dark_nA", 1e-9),
            f"{DOSE}.rb_dark_sd": si("dose.dark_sd_nA", 1e-9),
            f"{DOSE}.stat_dark_measuring": 1.0 if snap.get("dose.dark_measuring") else 0.0,
            f"{DOSE}.dark_until": snap.get("dose.dark_until"),
            f"{DOSE}.dark_last": snap.get("dose.dark_last"),
            f"{DOSE}.last_record": snap.get("dose.last_record"),
        })

    def _send_picture(self):
        pic = self.frames.take_picture() if self.frames is not None else None
        if pic is None:
            return
        header, jpg = pic
        try:
            self.img_socket.send_multipart([TOPIC_STAGE_METER_IMAGE, orjson.dumps(header), jpg], zmq.NOBLOCK)
        except zmq.ZMQError:
            pass            # nobody listening, or the panel behind: the next picture will do

    # ------------------------------------------------------------------ the readings log
    def _log_reading(self, t, text="", value=None, current=None, status=""):
        if not self.cfg.get("log_readings", True):
            return
        day = time.strftime("%Y%m%d", time.localtime(t))
        try:
            if day != self._log_day:
                if self._log_file is not None:
                    self._log_file.close()
                folder = os.path.join(self.state_dir, "readings")
                os.makedirs(folder, exist_ok=True)
                path = os.path.join(folder, f"readings_{day}.csv")
                new = not os.path.exists(path)
                self._log_file = open(path, "a", newline="", buffering=1)
                if new:
                    self._log_file.write("time,unix_s,display,display_mV,current_nA,status\n")
                self._log_day = day
            stamp = time.strftime("%H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"
            status = status.replace(",", ";")
            self._log_file.write(f"{stamp},{t:.3f},{text},{'' if value is None else value},"
                                 f"{'' if current is None else format(current * 1e9, '.4f')},{status}\n")
        except OSError as e:
            if (n := self.throttle.ready("readings log")) is not None:
                log.warning("Could not log the reading: %s%s", e, Throttle.suffix(n))

    # ------------------------------------------------------------------ doses
    def _on_record(self, rec: dict):
        if getattr(self, "plan", None) is not None:
            self.plan.on_record(rec)
        where = ("logged in data/fluence/fluence_log.csv" if not rec.get("log_error") else
                 f"NOT added to fluence_log.csv ({rec['log_error']}: is it open in Excel?) - kept in "
                 f"{rec.get('saved_to') or 'the event log only'}")
        self.events.log_general(
            f"Dose {rec['status']}: spot '{rec['spot']}', {rec['charge_uC']} uC, {rec['fluence_cm2']} /cm2 "
            f"over {rec['duration_s']} s ({rec['gap_s']} s not read) - {where}",
            severity="INFO" if rec["status"] == "complete" and not rec.get("log_error") else "WARNING",
            metadata={"dose": rec})

    def _meta(self, cmd) -> dict:
        return {"r_shunt_ohm": float(self.cfg["r_shunt_ohm"]), "offset_mV": 1e3 * float(self.cfg.get("offset_V") or 0),
                "source": (cmd.origin if cmd is not None else "") or "manual"}

    def _seconds(self, cmd, lo, hi, what):
        try:
            v = float(cmd.value)
        except (TypeError, ValueError):
            cmd.reject(f"{what} must be a number of seconds")
            return None
        if not lo <= v <= hi:
            cmd.reject(f"{what} must be {lo:g} to {hi:g} s")
            return None
        return v

    def _set_resistor(self, cmd):
        """Another resistor across the meter: the current range changes (199.9 mV / R), the meter's offset and the
        polarity don't. Kept as this PC's lab settings, as the calibration is, with a note in its record."""
        if self.recorder.active:
            cmd.reject("a dose is being recorded: change the resistor before or after it")
            return
        try:
            r = float(cmd.value)
        except (TypeError, ValueError):
            cmd.reject("the resistor must be a number of ohms")
            return
        if not 1e3 <= r <= 1e10:
            cmd.reject(f"{r:g} Ohm: the resistor must be between 1 kOhm and 10 GOhm")
            return
        old = float(self.cfg["r_shunt_ohm"])
        cal = dict(self.cfg.get("calibration") or {})
        cal["note"] = (f"resistor changed from {old / 1e3:.3f} to {r / 1e3:.3f} kOhm {time.strftime('%Y-%m-%d %H:%M')}"
                       f" (not calibrated against the 6221 since)" + (f"; before: {cal['note']}" if cal.get("note")
                                                                       else ""))[:400]
        try:
            current = lab_config.read(CONFIG_FILE)
        except FileNotFoundError:
            current = {}
        except (OSError, ValueError) as e:
            cmd.fail(f"{CONFIG_FILE} can't be read: {e}")
            return
        current.update({"r_shunt_ohm": r, "calibration": cal})
        try:
            lab_config.write_lab(CONFIG_FILE, current)
        except OSError as e:
            cmd.fail(f"the resistor couldn't be saved: {e}")
            return
        self.cfg.update({"r_shunt_ohm": r, "calibration": cal})     # (in place: the simulated camera shares it)
        top = full_scale_current(self.cfg)
        self.events.log_general(f"Stage meter: resistor {old / 1e3:.3f} -> {r / 1e3:.3f} kOhm: full scale now "
                                f"{top * 1e9:.4g} nA, steps of {1e-4 / r * 1e9:.3g} nA - saved in config/lab/"
                                f"{CONFIG_FILE}", metadata={"r_shunt_ohm": r, "was": old})
        cmd.ok(f"resistor {r / 1e3:.3f} kOhm: full scale {top * 1e9:.4g} nA")

    def _plan_command(self, cmd, leaf: str, now: float):
        plan = self.plan
        try:
            if leaf == "cmd_plan_set":
                warnings = plan.set_plan(cmd.value, now)
                cmd.ok(f"plan '{plan.plan.name}' set: {len(plan.plan.spots)} spots" +
                       (f" ({len(warnings)} warnings)" if warnings else ""))
            elif leaf == "cmd_plan_clear":
                plan.clear()
                cmd.ok("plan cleared")
            elif leaf == "cmd_plan_start":
                cmd.ok(plan.start(now))
            elif leaf == "cmd_plan_stop":
                cmd.ok(plan.stop(now))
            elif leaf == "cmd_plan_action":
                v = cmd.value if isinstance(cmd.value, dict) else {"action": cmd.value}
                action = str(v.get("action") or "")
                if not action:
                    cmd.reject("which action? {action, step, value}")
                    return
                cmd.ok(plan.act(action, v.get("value"), v.get("step"), now))
            else:
                cmd.reject(f"unsupported command '{leaf}'")
        except PlanError as e:
            cmd.reject(str(e))

    def handle_command(self, cmd, subsystem: str, leaf: str):
        now = time.time()
        rec = self.recorder
        if subsystem == DOSE and leaf.startswith("cmd_plan_"):
            self._plan_command(cmd, leaf, now)
            return
        if subsystem == DOSE:
            plan_dose = self.plan.running and rec.active and self.plan.spot is not None and \
                self.plan.spot.record_id == rec.s.record_id
            if leaf == "cmd_start" and self.plan.running:
                cmd.reject("a spot plan is running: its steps start its doses (stop the plan for a dose of your own)")
                return
            if leaf == "cmd_stop" and plan_dose:
                cmd.reject(f"this dose is spot {self.plan.spot.name}'s, of the spot plan: use Abort spot there")
                return
            if leaf == "cmd_start":
                if rec.active:
                    cmd.reject(f"a dose is being recorded already (spot '{rec.spec.spot}'): stop it first")
                    return
                spec, why = check_spec(cmd.value)
                if spec is None:
                    cmd.reject(why)
                    return
                rec.start(asdict(spec), now)
                dark = rec.s.dark_A * 1e9
                target = f"{spec.target_cm2:.3g} /cm2" if spec.target_cm2 else "no target"
                self.events.log_general(f"Dose started: spot '{spec.spot}', {spec.species or 'species not given'}, "
                                        f"{spec.area():.4g} cm2, {target}, dark {dark:.2f} nA subtracted",
                                        metadata={"spec": asdict(spec)})
                blind = "" if self.state.get(f"{METER}.stat_valid") else \
                    " - the meter isn't being read now: nothing is counted until it is"
                cmd.ok(f"dose of spot '{spec.spot}' started{blind}")
            elif leaf == "cmd_pause":
                if rec.s.state != "running":
                    cmd.reject("no dose is running")
                elif rec.pending is not None:
                    cmd.reject("the dose is already pausing or stopping")
                else:
                    rec.pause(now)
                    cmd.ok(f"pausing in {rec.tail_s:g} s (counting while the meter catches up)")
            elif leaf == "cmd_resume":
                if rec.pending is not None and rec.pending[0] == "pause":
                    rec.resume(now)
                    cmd.ok("carrying on (it hadn't paused yet)")
                elif rec.s.state != "paused":
                    cmd.reject("no dose is paused")
                else:
                    rec.resume(now)
                    self.events.log_general(f"Dose of spot '{rec.spec.spot}' resumed")
                    cmd.ok("dose resumed")
            elif leaf == "cmd_stop":
                status, note = cmd.value, None
                if isinstance(status, dict):
                    status, note = status.get("status", "complete"), status.get("note")
                if status not in ("complete", "aborted"):
                    cmd.reject("stop with 'complete' or 'aborted'")
                elif not rec.active:
                    cmd.reject("no dose is being recorded")
                elif rec.pending is not None and rec.pending[0] == "stop":
                    cmd.ok("already stopping")
                else:
                    done = rec.stop(status, now, note=note, meta=self._meta(cmd))
                    cmd.ok("logged" if done is not None else
                           f"stopping in {rec.tail_s:g} s (counting while the meter catches up), then logged")
            elif leaf == "cmd_measure_dark":
                seconds = self._seconds(cmd, 2.0, 300.0, "the dark measurement")
                if seconds is not None:
                    rec.measure_dark(seconds, now)
                    self.events.log_general(f"Stage meter: measuring the dark current for {seconds:g} s")
                    cmd.ok(f"measuring the dark current for {seconds:g} s: keep the beam off and the bias on")
            elif leaf == "cmd_set_dark":
                try:
                    dark = float(cmd.value)
                except (TypeError, ValueError):
                    cmd.reject("the dark current must be a number (A)")
                    return
                if abs(dark) > 1e-6:
                    cmd.reject(f"{dark * 1e9:g} nA is not a believable dark current (at most 1000 nA)")
                    return
                rec.set_dark(dark, None, now)
                self.events.log_general(f"Stage meter: dark current set to {dark * 1e9:.3f} nA")
                cmd.ok(f"dark current {dark * 1e9:.3f} nA")
            else:
                cmd.reject(f"unsupported command '{leaf}'")
            return

        if leaf == "cmd_calibration":
            if rec.active:
                cmd.reject("a dose is being recorded: change the calibration before or after it")
                return
            cal, why = check_calibration(cmd.value)
            if cal is None:
                cmd.reject(why)
                return
            try:
                current = lab_config.read(CONFIG_FILE)
            except FileNotFoundError:
                current = {}
            except (OSError, ValueError) as e:
                cmd.fail(f"{CONFIG_FILE} can't be read: {e}")
                return
            current.update(cal)
            try:
                lab_config.write_lab(CONFIG_FILE, current)
            except OSError as e:
                cmd.fail(f"the calibration couldn't be saved: {e}")
                return
            self.cfg.update(cal)            # (in place: the simulated camera shares it)
            self.events.log_general(f"Stage meter calibrated: R = {cal['r_shunt_ohm'] / 1e3:.3f} kOhm, offset "
                                    f"{cal['offset_V'] * 1e3:+.3f} mV, polarity {cal['polarity']:+d} "
                                    f"({len(cal['calibration']['points'])} points) - saved in config/lab/"
                                    f"{CONFIG_FILE}", metadata=cal)
            cmd.ok(f"saved: R = {cal['r_shunt_ohm'] / 1e3:.3f} kOhm, offset {cal['offset_V'] * 1e3:+.3f} mV, "
                   f"polarity {cal['polarity']:+d}")
        elif leaf == "cmd_resistor":
            self._set_resistor(cmd)
        elif leaf in ("cmd_snapshot", "cmd_full_frame", "cmd_find_display"):
            if self.frames is None:
                cmd.reject(self.missing_cv or "the camera isn't running")
            elif leaf == "cmd_snapshot":
                stamp = time.strftime("%Y%m%d_%H%M%S")
                path = os.path.join(self.state_dir, "snapshots", f"meter_{stamp}.png")
                self.frames.request("snapshot", path)
                cmd.ok(f"saving {path}")
            elif leaf == "cmd_full_frame":
                self.frames.request("frame")
                cmd.ok("sending the whole frame")
            else:
                self.frames.request("find")
                self.events.log_general("Stage meter: searching the frame for the display afresh")
                cmd.ok("searching the frame for the display afresh")
        else:
            cmd.reject(f"unsupported command '{leaf}'")


# ----------------------------------------------------------------------------------------------------------
def read_image(path, cfg):
    cv2 = ocr.require_cv2()
    frame = cv2.imread(path)
    if frame is None:
        raise SystemExit(f"can't read the image {path}")
    r = make_reader(cfg).read(frame)
    out = r.summary()
    if r.ok and not r.overrange:
        out["current_nA"] = round(current_from_display(r.value, cfg) * 1e9, 3)
    print(json.dumps(out, indent=1))


def read_video(path, cfg):
    """Each new confirmed reading of a recorded video, with its time in the video."""
    from src.drivers.webcam import VideoFile
    video = VideoFile(path)
    reader, filt = make_reader(cfg), ocr.ConfirmFilter(cfg["confirm_frames"])
    n = read = 0
    while True:
        got = video.read()
        if got is None:
            break
        frame, t = got
        r = reader.read(frame, now=t)
        read += r.ok
        n += 1
        if filt.update(r.ok, r.text, r.value, t, r.overrange):
            cur = "over range" if filt.overrange else f"{current_from_display(filt.value, cfg) * 1e9:8.2f} nA"
            print(f"{filt.t0:8.2f} s  {filt.text:>7s}  {cur}")
    video.close()
    print(f"{n} frames, {read} read ({100.0 * read / max(n, 1):.1f} %)")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--image", help="read one saved frame and print what it shows")
    ap.add_argument("--video", help="read a recorded video and print each new reading")
    args = ap.parse_args()
    if args.image or args.video:
        cfg = merged_config(lab_config.read(CONFIG_FILE))
        if args.image:
            read_image(args.image, cfg)
        else:
            read_video(args.video, cfg)
        return
    setup_logging("service_stage_meter")
    harden_windows_process()
    service = StageMeterService()
    service.events.log_general("[Stage meter service] starting" + (" (SIMULATED camera)" if service.simulated else ""))
    service.run()


if __name__ == "__main__":
    main()
