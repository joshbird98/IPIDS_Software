"""Simulated stage meter: a webcam watching the Lascar EM32-1B-LED panel meter.

render_frame() draws webcam frames of the meter's red seven-segment display, for the stage meter
service in the simulator and for testing the reader (src/drivers/led_meter_ocr.py) on every digit,
the half digit, the minus sign and over range, which the bench's frames do not all show. The look
follows the bench's own frames: italic digits about 7 degrees off upright, the camera rolled about 7
degrees, the LED cores overexposed (R saturated, G and B rising, so they look pink-white), a red glow
around each segment, the display in a black round window in a silver bezel.

    frame = render_frame("-00.4")                      # 1280 x 720 BGR, display near where the bench's camera sees it
    frame = render_frame("127.3", rng=np.random.default_rng(1), jitter=True)

FakeCamera stands in for the webcam (src/drivers/webcam.py) when SINDIE_SIMULATE is set: the meter shows
the current on the sample (SimStage, from the simulated beam of src/sim/smu.py), plus a small leakage
current, across the meter's resistor. Like the meter it updates 2.5 times a second, and now and then a
frame catches it updating.

SimStage is the sample stage: where the operator last said it is (the spot plan's steps, or the panel's
Inserted / Retracted), its bias, and what the meter then reads: the beam while the stage is in, the flood of
secondary electrons a biased stage collects (as much again as the beam, a little even retracted), and the
bias's leakage, which overshoots after a change and settles over a minute or so. The Faraday cup is behind
the sample: it reads the beam only while the stage is out (src/sim/smu.py reads the stage's place from the
stage meter's telemetry).

Injected faults (SINDIE_SIM_FAULTS): stage_meter_no_camera (no frames: the camera unplugged),
stage_meter_dark (frames, but the display is dark: the meter's battery flat, or something in front),
stage_flood_drift (the flood grows by 30 % over two minutes, as if the beam had moved on the aperture: the
spot plan asks for k to be measured again).

Written with Claude (Anthropic), December 2026.
"""
from __future__ import annotations

import math
import time
from typing import Optional

import numpy as np

from src.drivers.led_meter_ocr import LedLayout, require_cv2

try:
    import cv2
except ImportError:         # FakeCamera() says so (MissingOpenCV)
    cv2 = None

SEG_ON = {
    "0": "abcdef", "1": "bc", "2": "abdeg", "3": "abcdg", "4": "bcfg", "5": "acdfg", "6": "acdefg", "7": "abc",
    "8": "abcdefg", "9": "abcdfg", " ": "",
}


def cells_for_text(text: str, layout: LedLayout):
    """Which segments are lit in each cell, the half digit first, for a display text such as "-00.4", "127.3",
    "1" (over range) or "-1". Returns (list of segment strings, decimal point lit)."""
    n = layout.positions
    t = text.strip()
    neg = t.startswith("-")
    t = t.lstrip("-")
    cells = [""] * n
    if t in ("1", ""):                 # over range: the half digit only, the rest blank; the jumper's point stays
        cells[0] = ("bc" if t == "1" else "") + ("g" if neg else "")
        return cells, bool(layout.decimal_places)
    digits = t.replace(".", "")
    full = n - 1 if layout.half_digit else n
    if len(digits) > full:
        if not layout.half_digit or digits[0] != "1" or len(digits) != full + 1:
            raise ValueError(f"cannot show {text!r}")
        cells[0] = "bc"
        digits = digits[1:]
    digits = digits.rjust(full, "0" if layout.show_leading_zeros else " ")
    if neg:
        cells[0] += "g"
    for i, ch in enumerate(digits):
        cells[n - full + i] = SEG_ON[ch]
    return cells, "." in t


def text_for_value(mv: float, layout: Optional[LedLayout] = None) -> str:
    """The text the meter shows for a reading in display units (over range as "1" or "-1")."""
    layout = layout or LedLayout()
    dp = layout.decimal_places
    counts = int(round(abs(mv) * 10 ** dp))
    full = layout.positions - (1 if layout.half_digit else 0)
    limit = 2 * 10 ** full if layout.half_digit else 10 ** full
    sign = "-" if mv < 0 and counts > 0 else ""
    if counts >= limit:
        return sign + "1"
    s = f"{counts:0{full}d}"
    if counts >= 10 ** full:
        s = f"{counts:0{full + 1}d}"
    return sign + (s[:-dp] + "." + s[-dp:] if dp else s)


def _segment_polygon(x0, y0, x1, y1, t):
    """A seven-segment bar from (x0, y0) to (x1, y1), thickness t, with pointed ends (upright coordinates)."""
    dx, dy = x1 - x0, y1 - y0
    L = math.hypot(dx, dy)
    ux, uy = dx / L, dy / L
    nx, ny = -uy, ux
    h = 0.5 * t
    gap = 0.35 * t               # the small gap between neighbouring segments
    ax, ay = x0 + ux * gap, y0 + uy * gap
    bx, by = x1 - ux * gap, y1 - uy * gap
    return np.array([
        [ax, ay], [ax + ux * h + nx * h, ay + uy * h + ny * h], [bx - ux * h + nx * h, by - uy * h + ny * h],
        [bx, by], [bx - ux * h - nx * h, by - uy * h - ny * h], [ax + ux * h - nx * h, ay + uy * h - ny * h]])


def render_frame(text: str, size=(1280, 720), centre=(468.0, 664.0), D=37.0, roll_deg=7.0, italic_k=0.12,
                 layout: Optional[LedLayout] = None, exposure=2.6, blur_px=1.7, glow=0.35, noise=2.5,
                 jpeg_quality: Optional[int] = 85, rng: Optional[np.random.Generator] = None, jitter=False,
                 background=None, blend_with: Optional[str] = None, blend=0.5, glare=None) -> np.ndarray:
    """One BGR frame showing `text`. `jitter` randomises position, size, roll, exposure, blur and noise within
    what a fixed camera might see. `blend_with` mixes in a second reading (a frame caught while the meter
    updates). `glare` = (x, y, radius, strength) adds a white reflection."""
    layout = layout or LedLayout()
    rng = rng or np.random.default_rng()
    if jitter:
        # "realistic": what the fixed camera sees as the room's light and the exposure drift; "harsh" (or True):
        # wider, up to a heavily overexposed, blurred display
        harsh = jitter != "realistic"
        centre = (centre[0] + rng.uniform(-60, 60), centre[1] + rng.uniform(-50, 25))
        D *= rng.uniform(0.8, 1.25)
        roll_deg += rng.uniform(-3, 3)
        italic_k += rng.uniform(-0.02, 0.02)
        exposure *= rng.uniform(0.6, 1.6) if harsh else rng.uniform(0.75, 1.3)
        blur_px *= rng.uniform(0.7, 1.4) if harsh else rng.uniform(0.8, 1.2)
        glow *= rng.uniform(0.6, 1.4) if harsh else rng.uniform(0.8, 1.2)
        noise *= rng.uniform(0.5, 2.0)
        if jpeg_quality is not None:
            jpeg_quality = int(rng.uniform(60, 95))
    W, H = size
    ss = 4                                            # supersampling for the segment shapes
    P, w, t = layout.pitch * D, layout.width * D, 0.135 * D
    n = layout.positions
    # emission map in upright display coordinates, origin at the display's centre
    span_x = (n - 1) * P + w
    pad = 0.8 * D
    uw, uh = int((span_x + 2 * pad) * ss), int((D + 2 * pad) * ss)
    ox, oy = pad, pad                                 # upright coords of the first cell's left stroke, top segment

    def draw(cells, dp):
        E = np.zeros((uh, uw), np.float32)
        for i, segs in enumerate(cells):
            xl = ox + i * P
            xr = xl + w
            ya, yg, yd = oy, oy + 0.5 * D, oy + D
            ends = {"a": (xl, ya, xr, ya), "b": (xr, ya, xr, yg), "c": (xr, yg, xr, yd), "d": (xl, yd, xr, yd),
                    "e": (xl, yg, xl, yd), "f": (xl, ya, xl, yg), "g": (xl, yg, xr, yg)}
            for s in segs:
                poly = _segment_polygon(*ends[s], t) * ss
                cv2.fillPoly(E, [np.round(poly * 16).astype(np.int32)], 1.0, lineType=cv2.LINE_AA, shift=4)
            if dp and layout.decimal_places and i == n - 1 - layout.decimal_places:
                c = ((xr + layout.dp_dx * D) * ss, yd * ss)
                cv2.circle(E, (int(c[0] * 16), int(c[1] * 16)), int(0.085 * D * ss * 16), 1.0, -1,
                           lineType=cv2.LINE_AA, shift=4)
        return E

    cells, dp = cells_for_text(text, layout)
    E = draw(cells, dp)
    if blend_with is not None:
        c2, dp2 = cells_for_text(blend_with, layout)
        E = (1 - blend) * E + blend * draw(c2, dp2)
    # supersampled upright pixels -> frame: scale down, centre, italic (tops lean right), roll (clockwise on
    # screen, y down), place
    E = cv2.resize(E, (uw // ss, uh // ss), interpolation=cv2.INTER_AREA)
    cx_u, cy_u = ox + 0.5 * span_x, oy + 0.5 * D
    Sc = np.array([[1.0, 0, -cx_u], [0, 1.0, -cy_u], [0, 0, 1]])
    It = np.array([[1, -italic_k, 0], [0, 1, 0], [0, 0, 1]], float)
    th = math.radians(roll_deg)
    Rt = np.array([[math.cos(th), -math.sin(th), 0], [math.sin(th), math.cos(th), 0], [0, 0, 1]])
    Tt = np.array([[1, 0, centre[0]], [0, 1, centre[1]], [0, 0, 1]], float)
    A = Tt @ Rt @ It @ Sc
    Ef = cv2.warpAffine(E, A[:2], (W, H), flags=cv2.INTER_LINEAR, borderValue=0)
    Ef = cv2.GaussianBlur(Ef, (0, 0), blur_px)
    halo = cv2.GaussianBlur(Ef, (0, 0), 3.5 * blur_px + 1.0)
    I = Ef + glow * halo
    # background
    if background is None:
        img = _background(W, H, centre, D, rng)
    else:
        img = background.astype(np.float32).copy()
    # camera: red saturates first; green and blue only respond where the light is intense
    e = exposure
    R = 255.0 * np.clip(e * I, 0, 1)
    G = 255.0 * np.clip(1.3 * (e * I - 1.15), 0, 1)
    B = 0.9 * G
    img[..., 2] = np.maximum(img[..., 2], R)
    img[..., 1] = np.maximum(img[..., 1], G)
    img[..., 0] = np.maximum(img[..., 0], B)
    if glare is not None:
        gx, gy, gr, gs = glare
        yy, xx = np.mgrid[0:H, 0:W]
        g = gs * np.exp(-((xx - gx) ** 2 + (yy - gy) ** 2) / (2 * gr * gr))
        img += g[..., None] * 255.0
    if noise > 0:
        img += rng.normal(0, noise, img.shape)
    img = np.clip(img, 0, 255).astype(np.uint8)
    if jpeg_quality:
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, int(jpeg_quality)])
        img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    return img


def _background(W, H, centre, D, rng):
    """A grey bench, the black battery pack, the silver bezel and the meter's black window."""
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    base = 95 + 40 * (xx / W) + 15 * np.sin(yy / H * 3.0)
    img = np.repeat(base[..., None], 3, axis=2)
    img[..., 0] += 6
    cx, cy = centre
    x0, x1 = int(cx - 2.0 * D), int(cx + 5.0 * D)
    cv2.rectangle(img, (x0, int(cy - 11 * D)), (x1, H), (28, 28, 30), -1)
    r_out, r_in = 2.45 * D, 2.0 * D
    cv2.circle(img, (int(cx), int(cy)), int(r_out), (205, 205, 210), -1, lineType=cv2.LINE_AA)
    cv2.circle(img, (int(cx), int(cy)), int(r_in), (6, 6, 8), -1, lineType=cv2.LINE_AA)
    return img


# ------------------------------------------------------------------------------------------------------------
# the fake camera

TRANSMISSION = 1.0          # of the beam the cup sees, what lands on the sample (the bench: they agree)
LEAK_A = 1.2e-9             # the meter circuit's leakage to ground (beam off)
NOISE_A = 0.06e-9
UPDATE_HZ = 2.5             # the EM32's conversion rate


class FakeCamera:
    """The webcam's place in the simulator (the same calls as src/drivers/webcam.Webcam). Frames are drawn
    when asked for: the stage meter service asks at its own frame rate."""

    def __init__(self, cfg: dict, size=(960, 540), centre=(420.0, 300.0), D=37.0, beam=None, faults=None,
                 clock=time.time, seed=None):
        """cfg: the service's settings (r_shunt_ohm, offset_V, polarity, display_unit_V, layout), so that
        the service reads back the current put in. beam(): the current through the meter (A); by default the
        simulated beam while the stage is in (as the stage meter's telemetry says). faults(): the injected
        faults (src/sim)."""
        require_cv2()
        self.cfg = cfg
        self.layout = LedLayout.from_dict(cfg.get("layout"))
        self.size, self.centre, self.D = size, centre, D
        self.clock = clock
        self.rng = np.random.default_rng(seed)
        if beam is None:
            from src.sim.smu import beam as beam_model
            model = beam_model()

            def beam():
                return model.beam_current() * TRANSMISSION if model.stage_in() else 0.0
        self.beam = beam
        if faults is None:
            from src.sim import injected_faults as faults
        self.faults = faults
        self.bg = _background(size[0], size[1], centre, D, self.rng)
        # a few frames of camera noise, added in turn (drawing noise afresh for every frame costs more than
        # the drawing)
        self.noise = [np.round(self.rng.normal(0.0, 1.5, (size[1], size[0], 3))).astype(np.int16) for _ in range(3)]
        self._cache = {}                    # display text -> its frame without noise
        self.text, self.prev_text, self.t_next, self.t_update = None, None, 0.0, 0.0
        self.n, self.t_last = 0, None

    def describe(self) -> str:
        return "simulated camera"

    def start(self):
        pass

    def close(self):
        pass

    def frame_age(self) -> float:
        if "stage_meter_no_camera" in self.faults() or self.t_last is None:
            return float("inf")
        return max(0.0, self.clock() - self.t_last)

    def display_mv(self, current_a: float) -> float:
        """What the meter shows (display units) for a current through its resistor (the service's formula
        backwards)."""
        c = self.cfg
        volts = float(c.get("polarity", 1)) * current_a * float(c["r_shunt_ohm"]) + float(c.get("offset_V") or 0.0)
        return volts / float(c.get("display_unit_V", 0.001))

    def _frame(self, text: str, blend_with: Optional[str] = None, blend: float = 0.5):
        key = (text, blend_with, round(blend, 1))
        img = self._cache.get(key)
        if img is None:
            if text is None:
                img = np.clip(self.bg, 0, 255).astype(np.uint8)
            else:
                img = render_frame(text, size=self.size, centre=self.centre, D=self.D, layout=self.layout,
                                   background=self.bg, noise=0.0, jpeg_quality=None, rng=self.rng,
                                   blend_with=blend_with, blend=blend)
            if len(self._cache) > 64:
                self._cache.clear()
            self._cache[key] = img
        noise = self.noise[self.n % len(self.noise)]
        return np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)

    def latest(self, after_n=None):
        faults = self.faults()
        if "stage_meter_no_camera" in faults:
            return None
        t = self.clock()
        if t >= self.t_next:                # the meter converts: a new reading on its display
            current = self.beam() + LEAK_A + self.rng.normal(0.0, NOISE_A)
            self.prev_text, self.text = self.text, text_for_value(self.display_mv(current), self.layout)
            self.t_update, self.t_next = t, t + 1.0 / UPDATE_HZ
        if "stage_meter_dark" in faults:
            frame = self._frame(None)
        elif self.prev_text and self.prev_text != self.text and t - self.t_update < 0.05 and \
                self.rng.random() < 0.25:   # a frame caught while the meter updates: both readings half lit
            frame = self._frame(self.text, self.prev_text, float(self.rng.choice([0.3, 0.5, 0.7])))
        else:
            frame = self._frame(self.text)
        self.n += 1
        self.t_last = t
        return frame, t, self.n


# ------------------------------------------------------------------------------------------------------------
# the sample stage

FLOOD = 1.0                 # a biased stage collects secondary electrons too: as a share of the beam (the bench: a
FLOOD_KV = 0.3              #   flood from under 1 kV, needing about a kV of suppression per kV of bias)
RETRACTED_FLOOD = 0.1       # ... and a tenth of that even retracted, the beam going on to the cup
LEAK_PER_KV = 0.786e-9      # the bias's leakage through the meter's circuit: 0.40 mV per kV across 509 kOhm
KICK_PER_KV = 0.5e-9        # after a bias change the leakage overshoots by this per kV changed, settling
SETTLE_S = 60.0             #   over about a minute (the bench: minutes)
DRIFT_S = 120.0             # stage_flood_drift: the flood grows 30 % over this long


class SimStage:
    """The sample stage in the simulator (see the module's docstring)."""

    def __init__(self, position=lambda: "retracted", bias=lambda: 0.0, faults=None, clock=time.time):
        """position(): 'retracted', 'inserted', 'moving', 'edge' or 'unknown' (taken as retracted); bias(): kV
        (None as 0)."""
        self.position, self.bias, self.clock = position, bias, clock
        if faults is None:
            from src.sim import injected_faults as faults
        self.faults = faults
        self._bias = 0.0
        self._kick = 0.0
        self._t_change = None
        self._drift_since = None

    def flood(self, bias_kV: float, t: float) -> float:
        if bias_kV <= 0:
            return 0.0
        f = FLOOD * (1.0 - math.exp(-bias_kV / FLOOD_KV))
        if "stage_flood_drift" in self.faults():
            if self._drift_since is None:
                self._drift_since = t
            f *= 1.0 + 0.3 * min(1.0, (t - self._drift_since) / DRIFT_S)
        else:
            self._drift_since = None
        return f

    def _kick_now(self, t: float) -> float:
        return 0.0 if self._t_change is None else self._kick * math.exp(-(t - self._t_change) / SETTLE_S)

    def leak(self, bias_kV: float, t: float) -> float:
        if abs(bias_kV - self._bias) > 1e-6:
            self._kick = self._kick_now(t) + KICK_PER_KV * (bias_kV - self._bias)
            self._bias, self._t_change = bias_kV, t
        return LEAK_PER_KV * bias_kV + self._kick_now(t)

    def current(self, beam_A: float, t: Optional[float] = None) -> float:
        """The current through the stage meter (A) with beam_A reaching the endstation."""
        t = self.clock() if t is None else t
        bias = float(self.bias() or 0.0)
        place = self.position()
        share = 1.0 if place in ("inserted", "moving") else 0.5 if place == "edge" else 0.0
        f = self.flood(bias, t)
        on = beam_A * share * (1.0 + f) + beam_A * (1.0 - share) * f * RETRACTED_FLOOD
        return on + self.leak(bias, t)
