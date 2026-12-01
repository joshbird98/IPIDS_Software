"""Reads a red seven-segment LED panel meter from a webcam frame, finding the display by itself.

Written for the Lascar EM32-1B-LED (3 1/2 digits, 200 mV full scale, decimal point set by jumper) that measures the
stage current across 509 kOhm in the bias lead, but nothing in it is specific to that meter beyond the defaults in
LedLayout: a row of `positions` digit cells at a fixed pitch, the leftmost of which may be a half digit that can only
show "1" and the minus sign (its b, c and g segments).

How a frame is read
1. LED light. Red-dominant pixels (R - max(G, B)) mark the lit segments and their glow. The largest plausible
   cluster of them in the search region is the display; once a display has been read, the cluster nearest it.
2. Brightness. The segment cores are usually overexposed (R saturated, G and B high, so the core looks pink-white
   and its redness drops), so the digits are read from the mean of R, G and B, kept only near red pixels. That is
   bright wherever a segment is lit and dark in the digits' counters and off segments, and blind to the silver
   bezel and to white reflections.
3. Pose. The camera's roll and the digits' italic slant are found by trying poses and keeping the one whose
   reading best explains the image (a coarse grid the first time, then a slow hill-climb that follows any drift;
   both change only if the camera is knocked). One affine warp makes the digits upright.
4. Decoding. The digit height and the right-hand stroke of the last digit place a model of the display. Seven
   probe boxes per digit are scaled between that digit's own counters (always dark) and the brightest segments in
   the frame. A small search over the model's position and size keeps the most decisive placement.
5. Checks. Every segment must be clearly on or off, every digit a legal pattern, and the display drawn from what
   was read must match the image. A frame that fails any of these is refused, never guessed. The caller should
   also require the same text in a few frames in a row (the service does), which rejects frames caught while the
   meter updates.

    reader = LedMeterReader(LedReaderConfig(), LedLayout())
    r = reader.read(frame_bgr)          # r.ok, r.text ("-00.4"), r.value (-0.4, in display units), r.reason
    thumb = reader.annotate(frame_bgr, r)

Used by src/services/service_stage_meter.py. It needs OpenCV (the opencv-python-headless package):
the import is guarded, so a PC without it can still import the module (the updater's self-check
imports every service), and making a reader then raises MissingOpenCV, which says how to install it.

Checked on the bench's own webcam videos of 1 December 2026 (tests/test_stage_meter_ocr.py has
frames from them): every frame read except those caught while the meter updated, and no reading
confirmed that the meter did not show.

Written with Claude (Anthropic), December 2026.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import List, Optional, Tuple

import numpy as np

try:
    import cv2
except ImportError:         # the service reports it (MissingOpenCV); nothing else here runs without it
    cv2 = None

INSTALL_HINT = "pip install opencv-python-headless"


class MissingOpenCV(ImportError):
    """OpenCV isn't installed on this PC."""

    def __init__(self):
        super().__init__(f"OpenCV is not installed on this PC ({INSTALL_HINT})")


def require_cv2():
    """OpenCV's module, or MissingOpenCV."""
    if cv2 is None:
        raise MissingOpenCV()
    return cv2

# segment order a b c d e f g
SEGMENTS = "abcdefg"
_PATTERNS = {
    "1111110": "0", "0110000": "1", "1101101": "2", "1111001": "3", "0110011": "4", "1011011": "5",
    "1011111": "6", "0011111": "6",                      # 6 with and without its top bar
    "1110000": "7", "1110010": "7",                      # 7 with and without the f stroke
    "1111111": "8", "1111011": "9", "1110011": "9",      # 9 with and without its bottom bar
    "0000000": " ",
}
DIGIT_CODES = {int(k, 2): v for k, v in _PATTERNS.items()}
HALF_PATTERNS = {(0, 0, 0): "", (1, 1, 0): "1", (0, 0, 1): "-", (1, 1, 1): "-1"}   # (b, c, g) of the half digit
_BITS = np.array([64, 32, 16, 8, 4, 2, 1])


@dataclass
class LedLayout:
    """The display's shape, in units of D: the vertical distance between the centres of the top (a) and bottom (d)
    segments. Measured on Josh's EM32-1B-LED: D = 37 px, pitch 24.7 px, strokes 13.7 px apart, 7.5 px wide."""
    positions: int = 4             # digit cells, the half digit included
    half_digit: bool = True        # the leftmost cell shows only "1" and the minus sign
    decimal_places: int = 1        # the jumper: 1 gives "XX.X"
    pitch: float = 0.667           # from one digit to the next
    width: float = 0.37            # from a digit's left stroke to its right stroke (centres)
    stroke: float = 0.20           # stroke width (FWHM, blur included)
    dp_dx: float = 0.15            # the decimal point, after the right stroke
    show_leading_zeros: bool = True    # the EM32 shows "00.3"; a blank full digit is then refused

    def to_dict(self):
        return asdict(self)

    @staticmethod
    def from_dict(d):
        f = LedLayout.__dataclass_fields__
        return LedLayout(**{k: v for k, v in (d or {}).items() if k in f})


@dataclass
class LedReaderConfig:
    search_roi: Optional[List[float]] = None   # [x0, y0, x1, y1] as fractions of the frame; None = whole frame
    red_min: float = 40.0          # lowest red-dominance threshold (0-255)
    red_frac: float = 0.30         # threshold = max(red_min, red_frac x the 99.8th percentile in the region)
    min_D_px: float = 10.0         # plausible digit sizes (D, see LedLayout)
    max_D_px: float = 200.0
    pose_hint: Tuple[float, float] = (7.0, 0.12)   # camera roll (degrees, clockwise) and italic slant (tan)
    max_roll_deg: float = 24.0     # the first search covers roll within this and slant over slant_range
    slant_range: Tuple[float, float] = (-0.06, 0.30)
    min_margin: float = 0.15       # every segment's scaled brightness must be below 0.5 - this or above 0.5 + this
    margin_rel: float = 0.65       # ... and once frames have been read, at least this times their usual margin:
                                   # a frame caught while the meter updates shows the switching segments half lit
                                   # (on Josh's video: 0.19 against 0.43 usual), and the union of two digits is
                                   # often itself a digit (4 then 3 looks like 9)
    min_fit: float = 0.70          # correlation between the image and the display drawn from the reading
    min_contrast: float = 25.0     # lit segments must be this much brighter (0-255) than the digits' counters
    track_frames: int = 15         # pose and size are medians over this many good frames
    lost_after: int = 30           # this many failed frames in a row and the pose is searched for afresh

    def to_dict(self):
        return asdict(self)

    @staticmethod
    def from_dict(d):
        f = LedReaderConfig.__dataclass_fields__
        kw = {k: v for k, v in (d or {}).items() if k in f}
        for key in ("slant_range", "pose_hint"):
            if kw.get(key) is not None:
                kw[key] = tuple(kw[key])
        return LedReaderConfig(**kw)


@dataclass
class LedReading:
    ok: bool
    text: Optional[str] = None     # "-00.4", "127.3"; "1" or "-1" when over range
    value: Optional[float] = None  # in display units (mV on Josh's meter); None when over range or refused
    overrange: bool = False
    blank: bool = False            # nothing lit where the display should be
    margin: float = 0.0            # the least decisive segment (0 = on the threshold, 0.5 = ideal)
    fit: float = 0.0               # correlation of the image with the display drawn from the reading
    reason: str = ""
    chars: List[str] = field(default_factory=list)       # per cell, the half digit first
    seg_values: List[List[float]] = field(default_factory=list)
    geometry: Optional[dict] = None   # where it was found (frame coordinates), for the overlay and the tracker

    def summary(self):
        return {"ok": self.ok, "text": self.text, "value": self.value, "overrange": self.overrange,
                "blank": self.blank, "margin": round(self.margin, 3), "fit": round(self.fit, 3),
                "reason": self.reason}


# ------------------------------------------------------------------------------------------------------------
# small helpers

def _affine(roll_deg, k, centre):
    """3x3 matrix taking crop coordinates to upright ones: rotate by the roll about the centre (undoing a
    clockwise roll), then unslant (x' = x + k (y - cy))."""
    cx, cy = centre
    R = np.vstack([cv2.getRotationMatrix2D((float(cx), float(cy)), float(roll_deg), 1.0), [0, 0, 1]])
    S = np.array([[1.0, k, -k * cy], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
    return S @ R


def _ii_at(ii, x, y):
    """The integral image at fractional edge coordinates; bilinear interpolation is exact for an image that is
    constant over each pixel, so boxes can sit anywhere, not just on pixel edges."""
    h, w = ii.shape[0] - 1, ii.shape[1] - 1
    x = np.clip(x, 0.0, w)
    y = np.clip(y, 0.0, h)
    x0 = np.minimum(np.floor(x).astype(int), w - 1)
    y0 = np.minimum(np.floor(y).astype(int), h - 1)
    fx, fy = x - x0, y - y0
    return (ii[y0, x0] * (1 - fx) * (1 - fy) + ii[y0, x0 + 1] * fx * (1 - fy)
            + ii[y0 + 1, x0] * (1 - fx) * fy + ii[y0 + 1, x0 + 1] * fx * fy)


def _box_means(ii, boxes):
    """Mean of the image under each box [x0, y0, x1, y1] in edge coordinates (pixel i spans [i, i + 1])."""
    b = np.asarray(boxes, float)
    x0, y0, x1, y1 = b[..., 0], b[..., 1], b[..., 2], b[..., 3]
    I = _ii_at(ii, np.stack([x1, x0, x1, x0]), np.stack([y1, y1, y0, y0]))
    return (I[0] - I[1] - I[2] + I[3]) / np.maximum((x1 - x0) * (y1 - y0), 1e-6)


def _peaks(prof, frac):
    """Sub-pixel positions of the local maxima of a profile above frac x its maximum."""
    if prof.size < 3 or prof.max() <= 0:
        return np.zeros(0)
    m, l, r = prof[1:-1], prof[:-2], prof[2:]
    idx = np.nonzero((m >= l) & (m > r) & (m > frac * prof.max()))[0]
    den = l[idx] - 2 * m[idx] + r[idx]
    with np.errstate(divide="ignore", invalid="ignore"):
        dx = np.where(den != 0, 0.5 * (l[idx] - r[idx]) / den, 0.0)
    return idx + 1 + np.clip(dx, -0.5, 0.5)


def _rank(r):
    """How hypotheses compare: a possible display state first (legal patterns that make a reading, so a lone "1"
    is the over-range half digit and not a last digit with blanks before it), then the fit."""
    return (r["legal"] and r.get("valid", True), r["fit"])


class _Crop:
    """The display's neighbourhood in one frame: brightness near red light, ready to be warped upright."""

    def __init__(self, S, on, origin, hgt):
        self.S, self.on, self.origin, self.hgt = S, on, origin, hgt
        self.centre = (0.5 * S.shape[1], 0.5 * S.shape[0])


# ------------------------------------------------------------------------------------------------------------

class LedMeterReader:
    def __init__(self, cfg: Optional[LedReaderConfig] = None, layout: Optional[LedLayout] = None,
                 memory: Optional[dict] = None):
        """`memory` is what remember() returned in an earlier run ({"roll", "k", "D"}): the pose and size are
        tried first, which saves the search. MissingOpenCV if OpenCV isn't installed."""
        require_cv2()
        self.cfg = cfg or LedReaderConfig()
        self.layout = layout or LedLayout()
        self._build_units()
        self.memory = dict(memory or {})
        self.grid_every_s = 5.0
        self._last_grid = -1e9
        self.reset_tracking()

    def reset_tracking(self):
        self.track = []                # recent good geometries (dicts, frame coordinates)
        self.last_centre = None
        self.failures = 0
        self.frames = 0
        self.margins = []              # margins of recent good frames

    def margin_threshold(self):
        """The margin a frame needs: the floor, raised to margin_rel x the recent good frames' median. After a
        run of refusals the floor alone applies, so a change of lighting cannot lock the reader out."""
        if len(self.margins) < 10 or self.failures >= 15:
            return self.cfg.min_margin
        return max(self.cfg.min_margin, self.cfg.margin_rel * float(np.median(self.margins)))

    def remember(self) -> dict:
        """The learned pose and size, to hand to the next reader (the service saves it between runs)."""
        if self.track:
            self.memory = {"roll": self._tracked("roll"), "k": self._tracked("k"), "D": self._tracked("D")}
        return dict(self.memory)

    def _build_units(self):
        """Probe centres and half sizes in units of D, relative to (last digit's right stroke, top segment)."""
        L = self.layout
        n = L.positions
        P, w = L.pitch, L.width
        c = np.zeros((n, 7, 2))
        hs = np.zeros((n, 7, 2))
        holes = np.zeros((n, 2, 2))
        for i in range(n):
            xr = -(n - 1 - i) * P
            xl, xc = xr - w, xr - 0.5 * w
            pos = {"a": (xc, 0.0), "b": (xr, 0.25), "c": (xr, 0.75), "d": (xc, 1.0), "e": (xl, 0.75),
                   "f": (xl, 0.25), "g": (xc, 0.5)}
            for j, s in enumerate(SEGMENTS):
                c[i, j] = pos[s]
                hs[i, j] = (0.28 * w, 0.045) if s in "adg" else (0.045, 0.13)
            holes[i] = [(xc, 0.25), (xc, 0.75)]
        self._u_c, self._u_h, self._u_holes = c, hs, holes
        self._u_hole_h = 0.07 * w

    # --- decoding ------------------------------------------------------------------------------------------
    def _decode_batch(self, ii, X, Y, Dsz, tilt=None):
        """Decode the model at m placements at once: X (last digit's right stroke), Y (top segment), Dsz (size)
        and tilt (a residual roll: the vertical offset per pixel to the left of the anchor), each of shape (m,).
        Returns arrays; _pick() turns one placement into a result."""
        L = self.layout
        X, Y, Dsz = (np.asarray(a, float)[:, None, None] for a in (X, Y, Dsz))
        tl = np.zeros_like(X) if tilt is None else np.asarray(tilt, float)[:, None, None]
        cx = X + 0.5 + self._u_c[None, ..., 0] * Dsz
        cy = Y + 0.5 + self._u_c[None, ..., 1] * Dsz + tl * self._u_c[None, ..., 0] * Dsz
        hx = np.maximum(self._u_h[None, ..., 0] * Dsz, 0.9)
        hy = np.maximum(self._u_h[None, ..., 1] * Dsz, 0.9)
        segs = np.stack([cx - hx, cy - hy, cx + hx, cy + hy], axis=-1)            # (m, n, 7, 4)
        hh = np.maximum(self._u_hole_h * Dsz, 0.8)
        hxc = X + 0.5 + self._u_holes[None, ..., 0] * Dsz
        hyc = Y + 0.5 + self._u_holes[None, ..., 1] * Dsz + tl * self._u_holes[None, ..., 0] * Dsz
        holes = np.stack([hxc - hh, hyc - hh, hxc + hh, hyc + hh], axis=-1)      # (m, n, 2, 4)
        sv = _box_means(ii, segs)
        off = np.maximum(_box_means(ii, holes).mean(axis=-1), 0.0)               # (m, n)
        usable = sv.copy()
        if L.half_digit:
            usable[:, 0, [0, 3, 4, 5]] = -np.inf          # the half digit has no a, d, e, f
        m = sv.shape[0]
        on_ref = np.sort(usable.reshape(m, -1), axis=1)[:, -3:].mean(axis=1)    # (m,)
        v = (sv - off[..., None]) / np.maximum(on_ref[:, None, None] - off[..., None], 1e-6)
        margins = np.abs(v - 0.5)
        lit = v > 0.5
        codes = lit.astype(int) @ _BITS                    # (m, n)
        chars_all, legal, valid = [], np.ones(m, bool), np.zeros(m, bool)
        for p in range(m):
            chars = []
            for i in range(L.positions):
                if L.half_digit and i == 0:
                    ch = HALF_PATTERNS.get((int(lit[p, 0, 1]), int(lit[p, 0, 2]), int(lit[p, 0, 6])))
                    if ch is None or lit[p, 0, [0, 3, 4, 5]].any():
                        legal[p], ch = False, "?"
                else:
                    ch = DIGIT_CODES.get(int(codes[p, i]))
                    if ch is None:
                        legal[p], ch = False, "?"
                chars.append(ch)
            chars_all.append(chars)
            valid[p] = legal[p] and self._compose(chars)[0] is not None
        conf = np.minimum(margins, 0.5).mean(axis=(1, 2))
        return {"v": v, "margins": margins, "chars": chars_all, "legal": legal, "valid": valid, "conf": conf,
                "on_ref": on_ref, "off": off, "segs": segs, "X": X[:, 0, 0], "Y": Y[:, 0, 0], "Dsz": Dsz[:, 0, 0],
                "tilt": tl[:, 0, 0]}

    @staticmethod
    def _pick(b, p):
        off = b["off"][p]
        return {"v": b["v"][p], "margins": b["margins"][p], "chars": b["chars"][p], "legal": bool(b["legal"][p]),
                "valid": bool(b["valid"][p]), "conf": float(b["conf"][p]), "on_ref": float(b["on_ref"][p]),
                "off": off, "segs": b["segs"][p], "x3r": float(b["X"][p]), "ya": float(b["Y"][p]),
                "D": float(b["Dsz"][p]), "tilt": float(b["tilt"][p]),
                "contrast": float(b["on_ref"][p] - np.median(off))}

    def _decode_at(self, ii, x3r, ya, D, scale=1.0, tilt=0.0):
        return self._pick(self._decode_batch(ii, [x3r], [ya], [D * scale], [tilt]), 0)

    def _refine(self, ii, x3r, ya, D, rounds=2):
        """Coordinate descent of the model's position and size near a start; the most decisive decode, legal
        patterns first. The steps are small, so it cannot slide a whole digit across. Each line search is one
        batch."""
        step = max(0.5, 0.025 * D)
        offs = np.array([-2 * step, -step, 0.0, step, 2 * step])
        scales = np.array([0.95, 0.975, 1.0, 1.025, 1.05])
        cur = np.array([0.0, 0.0, 1.0])
        best, best_score = None, -np.inf
        for _ in range(rounds):
            for k in range(3):
                trials = np.repeat(cur[None, :], 5, axis=0)
                trials[:, k] = cur[k] + offs if k < 2 else cur[k] * scales
                b = self._decode_batch(ii, x3r + trials[:, 0], ya + trials[:, 1], D * trials[:, 2])
                score = b["conf"] + b["legal"] + 0.5 * b["valid"]
                p = int(np.argmax(score))
                if score[p] > best_score + 1e-9:
                    best, best_score, cur = (b, p), float(score[p]), trials[p].copy()
        return self._pick(*best)

    # --- one pose ------------------------------------------------------------------------------------------
    def _evaluate(self, crop: _Crop, roll, k, quick=False, place=None):
        """Warp the crop upright for this pose, try the placements of the model that the image suggests, refine
        each, and keep the one that explains the image best. `place` = (anchor in frame coordinates, D) from an
        earlier evaluation of the same frame restricts the search to that placement."""
        L = self.layout
        M = _affine(roll, k, crop.centre)
        h, w = crop.S.shape
        U = cv2.warpAffine(crop.S, M[:2], (w, h), flags=cv2.INTER_LINEAR, borderValue=0)
        if place is not None:
            (ax, ay), Dp = place
            q = M @ np.array([ax - crop.origin[0], ay - crop.origin[1], 1.0])
            ii = cv2.integral(U.astype(np.float64))
            region = self._lit_region(U, crop.on, Dp)
            r = self._refine(ii, float(q[0]), float(q[1]), Dp, rounds=1)
            r["fit"] = self._fit(U, r, region)
            r.update({"M": M, "roll": float(roll), "k": float(k), "ii": ii, "U": U, "region": region})
            return r
        box = self._digit_box(U, crop.on)
        if box is None:
            return None
        ya_est, D_est, peaks, x_lo, x_hi = box
        yc = ya_est + 0.5 * D_est
        D_t = self._tracked("D")
        hyps = []
        ta = self._tracked_anchor(M, crop.origin)
        if ta is not None and D_t:
            hyps.append((ta[0], ta[1], D_t))
        # the lit extent says little about size when only vertical strokes are lit ("11.1"), so without a
        # tracked size several are tried, the remembered one among them; the anchor is the last digit's right
        # stroke (a peak, or in from the light's right edge)
        narrow = x_hi - x_lo < 1.3 * L.pitch * D_est
        if D_t:
            sizes = [D_t]
        else:
            # a lone over-range "1" is all vertical strokes, which stop short of the joints: its height
            # understates the digit size the most
            sizes = [D_est * s for s in ((0.85, 1.0, 1.15, 1.3) if narrow else (0.85, 1.0, 1.15))]
            Dm = self.memory.get("D")
            if Dm and all(abs(Dm / s - 1) > 0.04 for s in sizes) and 0.6 < Dm / D_est < 1.6:
                sizes.append(Dm)
        D0 = sizes[0] if D_t else D_est
        anchors = ([float(peaks.max())] if peaks.size else []) + [x_hi - 0.2 * D0]
        for Dh in sizes:
            for ax in anchors:
                hyps.append((ax, yc - 0.5 * Dh, Dh))
                if x_hi - x_lo < 1.3 * L.pitch * Dh:       # only the half digit lit (over range)
                    hyps.append((ax + (L.positions - 1) * L.pitch * Dh, yc - 0.5 * Dh, Dh))
        uniq = []
        for hx, hy, hD in hyps:
            if all(abs(hx - u[0]) > 1.5 or abs(hD / u[2] - 1) > 0.03 for u in uniq):
                uniq.append((hx, hy, hD))
        ii = cv2.integral(U.astype(np.float64))
        region = self._lit_region(U, crop.on, D0)
        best = None
        for hx, hy, hD in uniq:
            r = self._refine(ii, hx, hy, hD, rounds=1 if quick else 2)
            r["fit"] = self._fit(U, r, region)
            if best is None or _rank(r) > _rank(best):
                best = r
        if best is None:
            return None
        best.update({"M": M, "roll": float(roll), "k": float(k), "ii": ii, "U": U, "region": region})
        return best

    def _polish(self, r):
        """Final fine placement of the chosen reading: small steps of position and size that make its least
        decisive segment as decisive as possible, the characters unchanged. The coarser searches optimise the
        average confidence, which the many dark segments dominate."""
        ii = r["ii"]
        best = r
        best_m = float(r["margins"].min())
        cur = np.array([0.0, 0.0, 1.0, r.get("tilt", 0.0)])
        base = (r["x3r"], r["ya"], r["D"])
        # position, size, and a residual roll (thin horizontal probes are the most sensitive to it, at the ends)
        steps = {0: np.linspace(-1.2, 1.2, 9), 1: np.linspace(-1.2, 1.2, 9), 2: np.array([0.97, 0.985, 1.015, 1.03]),
                 3: np.array([-0.02, -0.01, -0.005, 0.005, 0.01, 0.02])}
        for _ in range(2):
            for k in (1, 3, 0, 2):
                trials = np.repeat(cur[None, :], len(steps[k]), axis=0)
                trials[:, k] = cur[k] * steps[k] if k == 2 else cur[k] + steps[k]
                b = self._decode_batch(ii, base[0] + trials[:, 0], base[1] + trials[:, 1], base[2] * trials[:, 2],
                                       trials[:, 3])
                mins = b["margins"].reshape(len(trials), -1).min(axis=1)
                for p in np.argsort(-mins):
                    if mins[p] <= best_m + 1e-6:
                        break
                    if b["valid"][p] and b["chars"][p] == r["chars"]:
                        best, best_m, cur = self._pick(b, int(p)), float(mins[p]), trials[p].copy()
                        break
        if best is not r:
            for key in ("M", "roll", "k", "ii", "U", "region"):
                best[key] = r[key]
            best["fit"] = self._fit(r["U"], best, r["region"])
        if best["fit"] < self.cfg.min_fit + 0.1:
            best = self._fit_polish(best)
        return best

    def _fit_polish(self, r):
        """For a borderline fit: small moves of the model chosen by the fit itself, the characters unchanged.
        Vertical strokes alone (a lone "1") hardly constrain the probes' height, but the fit sees the ends."""
        best = r
        for k, offs in ((1, np.arange(-3.0, 3.01, 0.75)), (0, np.arange(-2.0, 2.01, 1.0))):
            base = (best["x3r"], best["ya"])
            for o in offs:
                if o == 0:
                    continue
                t = self._decode_at(r["ii"], base[0] + (o if k == 0 else 0.0), base[1] + (o if k == 1 else 0.0),
                                    best["D"], tilt=best.get("tilt", 0.0))
                if t["chars"] != r["chars"] or not t["valid"]:
                    continue
                t["fit"] = self._fit(r["U"], t, r["region"])
                if t["fit"] > best["fit"] + 1e-4:
                    for key in ("M", "roll", "k", "ii", "U", "region"):
                        t[key] = r[key]
                    best = t
        return best

    def _digit_box(self, U, on):
        """Top segment's centre ya, the a-to-d distance D, the right-hand stroke peaks, and the light's x range."""
        b = U > 0.35 * on
        colsum = b.sum(axis=0)
        if colsum.max() <= 0:
            return None
        tall = np.nonzero(colsum > 0.45 * colsum.max())[0]
        if tall.size < 2:
            return None
        ys = np.nonzero(b[:, tall].any(axis=1))[0]
        T, B = int(ys.min()), int(ys.max())
        span = B - T
        if span < 6:
            return None
        ya, D = T + 0.10 * span, 0.82 * span     # stroke centres sit inside the lit extent
        yg = ya + 0.5 * D
        peaks = []
        for y0, y1 in ((ya + 0.12 * D, yg - 0.12 * D), (yg + 0.12 * D, ya + 0.88 * D)):
            y0, y1 = int(round(y0)), int(round(y1))
            if y1 > y0:
                peaks.extend(_peaks(U[y0:y1].mean(axis=0), 0.45).tolist())
        xs = np.nonzero(colsum > 0)[0]
        return ya, D, np.array(peaks), float(xs.min()), float(xs.max())

    def _lit_region(self, U, on, D):
        ys, xs = np.nonzero(U > 0.25 * on)
        if xs.size == 0:
            return 0, 0, U.shape[1], U.shape[0]
        m = 0.2 * D
        return (int(max(0, xs.min() - m)), int(max(0, ys.min() - m)),
                int(min(U.shape[1], xs.max() + m + 1)), int(min(U.shape[0], ys.max() + m + 1)))

    def _cells(self, r):
        L = self.layout
        D = r["D"]
        out = []
        tilt = r.get("tilt", 0.0)
        for i in range(L.positions):
            xr = r["x3r"] - (L.positions - 1 - i) * L.pitch * D
            xl = xr - L.width * D
            dy = tilt * (0.5 * (xl + xr) - r["x3r"])
            out.append({"xl": xl, "xr": xr, "ya": r["ya"] + dy, "yg": r["ya"] + 0.5 * D + dy, "yd": r["ya"] + D + dy})
        return out

    def _render(self, shape, r, lit, dp_level=1.0):
        """The display drawn from a reading (upright coordinates), blurred like the camera; the decimal point at
        the brightness measured (it is faint on Josh's meter)."""
        L = self.layout
        D = r["D"]
        img = np.zeros(shape, np.float32)
        thick = max(1, int(round(0.6 * L.stroke * D)))
        ends = {"a": ("l", "a", "r", "a"), "b": ("r", "a", "r", "g"), "c": ("r", "g", "r", "d"),
                "d": ("l", "d", "r", "d"), "e": ("l", "g", "l", "d"), "f": ("l", "a", "l", "g"),
                "g": ("l", "g", "r", "g")}
        gap = 0.07 * D                   # segments stop short of the joints, as on the display
        for i, cell in enumerate(self._cells(r)):
            X = {"l": cell["xl"], "r": cell["xr"]}
            Y = {"a": cell["ya"], "g": cell["yg"], "d": cell["yd"]}
            for j, s in enumerate(SEGMENTS):
                if lit[i, j]:
                    xa, ya_, xb, yb = ends[s]
                    x0, y0, x1, y1 = X[xa], Y[ya_], X[xb], Y[yb]
                    ln = math.hypot(x1 - x0, y1 - y0)
                    ux, uy = (x1 - x0) / ln, (y1 - y0) / ln
                    cv2.line(img, (int(round((x0 + ux * gap) * 4)), int(round((y0 + uy * gap) * 4))),
                             (int(round((x1 - ux * gap) * 4)), int(round((y1 - uy * gap) * 4))), 1.0,
                             thickness=thick, lineType=cv2.LINE_AA, shift=2)
            if L.decimal_places and i == L.positions - 1 - L.decimal_places and dp_level > 0:
                cv2.circle(img, (int(round((cell["xr"] + L.dp_dx * D) * 4)), int(round(cell["yd"] * 4))),
                           int(max(4, round(0.32 * D))), float(dp_level), -1, lineType=cv2.LINE_AA, shift=2)
        return cv2.GaussianBlur(img, (0, 0), max(0.6, 0.06 * D))

    def _dp_level(self, U, r):
        """Brightness of the decimal point, 0 (dark) to 1 (as bright as the segments)."""
        L = self.layout
        if not L.decimal_places:
            return 0.0
        D = r["D"]
        cell = self._cells(r)[L.positions - 1 - L.decimal_places]
        x, y, h = cell["xr"] + L.dp_dx * D, cell["yd"], max(1.0, 0.06 * D)
        patch = U[max(0, int(round(y - h))):max(0, int(round(y + h)) + 1),
                  max(0, int(round(x - h))):max(0, int(round(x + h)) + 1)]
        if patch.size == 0:
            return 0.0
        off = float(np.median(r["off"]))
        return float(np.clip((patch.mean() - off) / max(r["on_ref"] - off, 1e-6), 0.0, 1.0))

    def _fit(self, U, r, region):
        """Correlation of the upright image with the display drawn from the reading, over the box around all the
        light and the model (light the reading does not explain counts against it)."""
        D = r["D"]
        cells = self._cells(r)
        x0, y0, x1, y1 = region
        x0 = int(min(x0, max(0, cells[0]["xl"] - 0.3 * D)))
        x1 = int(max(x1, min(U.shape[1], cells[-1]["xr"] + 0.3 * D)))
        y0 = int(min(y0, max(0, cells[0]["ya"] - 0.3 * D)))
        y1 = int(max(y1, min(U.shape[0], cells[0]["yd"] + 0.3 * D)))
        if x1 - x0 < 4 or y1 - y0 < 4:
            return 0.0
        lit = r["v"] > 0.5
        if self.layout.half_digit:
            lit[0, [0, 3, 4, 5]] = False
        T = self._render(U.shape, r, lit, self._dp_level(U, r))[y0:y1, x0:x1]
        O = U[y0:y1, x0:x1]
        if T.std() < 1e-6 or O.std() < 1e-6:
            return 0.0
        return float(np.corrcoef(T.ravel(), O.ravel())[0, 1])

    # --- the whole read ---------------------------------------------------------------------------------------
    def _roi_px(self, w, h):
        r = self.cfg.search_roi
        if not r:
            return 0, 0, w, h
        x0, y0, x1, y1 = r
        return (int(max(0, min(w - 1, round(x0 * w)))), int(max(0, min(h - 1, round(y0 * h)))),
                int(max(1, min(w, round(x1 * w)))), int(max(1, min(h, round(y1 * h)))))

    def _find_cluster(self, red, thr, offset):
        """Bounding box (frame coordinates) of the display's red cluster: the components of the red mask, joined
        when they sit side by side (the minus sign, a lone half digit), the largest plausible group kept, or
        while tracking the one nearest the last display."""
        mask = (red > thr).astype(np.uint8)
        n, _, st, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        comps = [(int(st[i, 0]), int(st[i, 1]), int(st[i, 0] + st[i, 2]), int(st[i, 1] + st[i, 3]), int(st[i, 4]))
                 for i in range(1, n) if st[i, 4] >= 6]
        if not comps:
            return None
        comps.sort(key=lambda c: -c[4])
        groups, used = [], [False] * len(comps)
        for i, c in enumerate(comps):
            if used[i]:
                continue
            used[i] = True
            x0, y0, x1, y1, area = c
            changed = True
            while changed:
                changed = False
                hgt = y1 - y0
                for j, d in enumerate(comps):
                    if used[j]:
                        continue
                    gap = max(d[0] - x1, x0 - d[2], 0)
                    ov = min(y1, d[3]) - max(y0, d[1])
                    if gap <= 0.6 * hgt and ov >= 0.25 * min(hgt, d[3] - d[1]):
                        x0, y0, x1, y1 = min(x0, d[0]), min(y0, d[1]), max(x1, d[2]), max(y1, d[3])
                        area += d[4]
                        used[j] = changed = True
            groups.append((x0, y0, x1, y1, area))
        cfg = self.cfg
        best, best_score = None, -1.0
        for x0, y0, x1, y1, area in groups:
            hgt, wid = y1 - y0, x1 - x0
            if not (0.9 * cfg.min_D_px <= hgt <= 1.6 * cfg.max_D_px) or wid > 6.0 * hgt:
                continue
            score = float(area)
            if self.last_centre is not None:
                dist = math.hypot(offset[0] + 0.5 * (x0 + x1) - self.last_centre[0],
                                  offset[1] + 0.5 * (y0 + y1) - self.last_centre[1])
                score *= math.exp(-dist / (4.0 * hgt))
            if score > best_score:
                best, best_score = (x0, y0, x1, y1, area), score
        if best is None:
            return None
        x0, y0, x1, y1, area = best
        return x0 + offset[0], y0 + offset[1], x1 + offset[0], y1 + offset[1], area

    def _tracked(self, key):
        vals = [g[key] for g in self.track if g.get(key) is not None]
        return float(np.median(vals)) if vals else None

    def _tracked_anchor(self, M, origin):
        """The last good anchor (last digit's right stroke, top segment) in this crop's upright coordinates."""
        if not self.track:
            return None
        ax, ay = self.track[-1]["anchor_frame"]
        q = M @ np.array([ax - origin[0], ay - origin[1], 1.0])
        return float(q[0]), float(q[1])

    def _acquire(self, crop, now):
        """Search for the pose: the pose remembered from earlier, then the hint, then (at most every
        grid_every_s) a coarse grid; then a local refinement of the best."""
        cfg = self.cfg
        good = lambda r: r is not None and _rank(r)[0] and r["fit"] >= cfg.min_fit + 0.08
        cands, starts = [], []
        if self.memory.get("roll") is not None:
            starts.append((self.memory["roll"], self.memory["k"]))
        starts.append(tuple(cfg.pose_hint))
        for roll, k in starts:
            r = self._evaluate(crop, roll, k, quick=True)
            if r is not None:
                cands.append(r)
            if good(r):
                break
        if not any(good(r) for r in cands) and now - self._last_grid >= self.grid_every_s:
            # the slant belongs to the display's font, so the grid runs over roll at the expected slant, then
            # over slant at the best roll
            self._last_grid = now
            k0 = self.memory.get("k", cfg.pose_hint[1])
            grid = []
            for roll in np.arange(-cfg.max_roll_deg, cfg.max_roll_deg + 1e-9, 3.0):
                r = self._evaluate(crop, roll, k0, quick=True)
                if r is not None:
                    grid.append(r)
            if grid:
                roll0 = max(grid, key=_rank)["roll"]
                for k in np.arange(cfg.slant_range[0], cfg.slant_range[1] + 1e-9, 0.06):
                    r = self._evaluate(crop, roll0, k, quick=True)
                    if r is not None:
                        grid.append(r)
            cands += grid
        if not cands:
            return None
        cands.sort(key=_rank, reverse=True)
        best = None
        for start in cands[:2]:
            r = self._hill_climb(crop, start)
            if r is not None and (best is None or _rank(r) > _rank(best)):
                best = r
        return best

    def _anchor_frame(self, r, origin):
        q = np.linalg.inv(r["M"]) @ np.array([r["x3r"], r["ya"], 1.0])
        return float(q[0] + origin[0]), float(q[1] + origin[1])

    def _hill_climb(self, crop, start, roll_steps=(1.5, 0.75, 0.3), k_steps=(0.03, 0.015, 0.006)):
        """Refine the pose from a start, keeping the model where the start placed it on the frame."""
        place = (self._anchor_frame(start, crop.origin), start["D"])
        best = self._evaluate(crop, start["roll"], start["k"], place=place)
        if _rank(start) > _rank(best):
            best = start
        for dr, dk in zip(roll_steps, k_steps):
            improved, n = True, 0
            while improved and n < 6:
                improved, n = False, n + 1
                for r_, k_ in ((best["roll"] + dr, best["k"]), (best["roll"] - dr, best["k"]),
                               (best["roll"], best["k"] + dk), (best["roll"], best["k"] - dk)):
                    r = self._evaluate(crop, r_, k_, place=place)
                    if _rank(r) > (_rank(best)[0], best["fit"] + 1e-4):
                        best, improved = r, True
                        place = (self._anchor_frame(r, crop.origin), r["D"])
        return best

    def read(self, frame: np.ndarray, now: Optional[float] = None) -> LedReading:
        cfg, L = self.cfg, self.layout
        self.frames += 1
        now = float(self.frames) if now is None else now
        if frame is None or frame.ndim != 3:
            return LedReading(False, reason="no image")
        fh, fw = frame.shape[:2]
        rx0, ry0, rx1, ry1 = self._roi_px(fw, fh)
        sub = frame[ry0:ry1, rx0:rx1]
        b, g, r = [sub[..., i].astype(np.int16) for i in range(3)]
        red = np.clip(r - np.maximum(g, b), 0, 255).astype(np.uint8)
        p = float(np.percentile(red[::2, ::2], 99.8)) if red.size else 0.0
        thr = max(cfg.red_min, cfg.red_frac * p)
        found = self._find_cluster(red, thr, (rx0, ry0))
        if found is None:
            return self._failed(LedReading(False, blank=True, reason="no display found (nothing red and lit)"))
        x0, y0, x1, y1, _ = found
        hgt = y1 - y0
        padx, pady = int(0.6 * hgt) + 4, int(0.45 * hgt) + 4
        cx0, cy0 = max(0, x0 - padx), max(0, y0 - pady)
        cx1, cy1 = min(fw, x1 + padx), min(fh, y1 + pady)
        c = frame[cy0:cy1, cx0:cx1].astype(np.float32)
        cb, cg, cr = c[..., 0], c[..., 1], c[..., 2]
        near = cv2.dilate((np.clip(cr - np.maximum(cg, cb), 0, None) > thr).astype(np.uint8),
                          cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * int(0.1 * hgt) + 3,) * 2))
        S = (cr + cg + cb) / 3.0 * near
        lit = S[near > 0]
        if lit.size < 20:
            return self._failed(LedReading(False, blank=True, reason="display too faint"))
        crop = _Crop(S, float(np.percentile(lit, 98)), (cx0, cy0), hgt)

        roll_t, k_t = self._tracked("roll"), self._tracked("k")
        if roll_t is None:
            res = self._acquire(crop, now)
        else:
            res = self._evaluate(crop, roll_t, k_t)
            if res is not None:
                # follow slow drift: try one neighbouring pose per frame, the model kept where it was found
                dr, dk = ((0.5, 0.0), (-0.5, 0.0), (0.0, 0.012), (0.0, -0.012))[self.frames % 4]
                alt = self._evaluate(crop, roll_t + dr, k_t + dk,
                                     place=(self._anchor_frame(res, crop.origin), res["D"]))
                if _rank(alt) > (_rank(res)[0], res["fit"] + 0.005):
                    res = alt
        if res is None:
            return self._failed(LedReading(False, reason="no digits in the lit region"))
        if res["valid"]:
            res = self._polish(res)

        margin = float(res["margins"].min())
        reading = LedReading(False, chars=res["chars"], margin=margin, fit=res["fit"],
                             seg_values=[[round(float(x), 3) for x in row] for row in res["v"]])
        reading.geometry = self._geometry_out(res, (cx0, cy0))
        D_t = self._tracked("D")
        if not (cfg.min_D_px <= res["D"] <= cfg.max_D_px):
            reading.reason = f"implausible digit size ({res['D']:.1f} px)"
        elif D_t is not None and abs(res["D"] / D_t - 1) > 0.25:
            reading.reason = f"digit size {res['D']:.1f} px against {D_t:.1f} px before"
        elif res["contrast"] < cfg.min_contrast:
            reading.reason = "display too faint"
        elif not res["legal"]:
            reading.reason = "not a legal pattern: " + "".join(ch if ch else "_" for ch in res["chars"])
        elif margin < self.margin_threshold():
            reading.reason = f"a segment is unclear (margin {margin:.2f}, needs {self.margin_threshold():.2f})"
        elif res["fit"] < cfg.min_fit:
            reading.reason = f"the image does not match the reading (fit {res['fit']:.2f})"
        else:
            text, value, over, why = self._compose(res["chars"])
            if text is None:
                reading.reason = why
            else:
                reading.ok, reading.text, reading.value, reading.overrange = True, text, value, over
        if not reading.ok:
            return self._failed(reading)
        self.failures = 0
        if not reading.overrange:      # two lit segments are always decisive; they would inflate the threshold
            self.margins = (self.margins + [margin])[-120:]
        self.track.append(reading.geometry)
        self.track = self.track[-max(1, int(cfg.track_frames)):]
        self.last_centre = reading.geometry["centre"]
        if len(self.track) >= 5:
            self.remember()
        return reading

    def _failed(self, reading):
        self.failures += 1
        if self.failures >= self.cfg.lost_after and self.track:
            self.track = []            # search for the pose afresh (the camera may have been knocked)
        return reading

    def _compose(self, chars):
        """Text and value from the cells; None and a reason if the combination is impossible."""
        L = self.layout
        half = chars[0] if L.half_digit else ""
        full = chars[1:] if L.half_digit else list(chars)
        sign = "-" if half.startswith("-") else ""
        one = "1" if half.endswith("1") else ""
        if all(c == " " for c in full):
            return (sign + "1", None, True, "") if one else (None, None, False, "display blank")
        if any(c == " " for c in full):
            if L.show_leading_zeros or one:
                return None, None, False, "a digit is blank"
            if " " in "".join(full).lstrip(" "):
                return None, None, False, "a blank inside the number"
        digits = (one + "".join(full)).replace(" ", "")
        dp = int(L.decimal_places or 0)
        text = sign + (digits[:len(digits) - dp] + "." + digits[len(digits) - dp:] if dp > 0 else digits)
        return text, float(text), False, ""

    def _geometry_out(self, r, origin):
        Minv = np.linalg.inv(r["M"])
        cx0, cy0 = origin

        def to_frame(x, y):
            q = Minv @ np.array([x, y, 1.0])
            return [float(q[0] + cx0), float(q[1] + cy0)]
        cells = self._cells(r)
        D = r["D"]
        xl, xr = cells[0]["xl"] - 0.25 * D, cells[-1]["xr"] + 0.3 * D
        ya, yd = cells[0]["ya"] - 0.25 * D, cells[0]["yd"] + 0.25 * D
        probes = [[[to_frame(bx[0], bx[1]), to_frame(bx[2], bx[1]), to_frame(bx[2], bx[3]), to_frame(bx[0], bx[3])]
                   for bx in row] for row in r["segs"]]
        return {"quad": [to_frame(xl, ya), to_frame(xr, ya), to_frame(xr, yd), to_frame(xl, yd)],
                "probes": probes, "anchor_frame": to_frame(r["x3r"], r["ya"]),
                "centre": to_frame(0.5 * (xl + xr), 0.5 * (ya + yd)), "roll": r["roll"], "k": r["k"], "D": D}

    # --- the picture for the HMI --------------------------------------------------------------------------------
    def annotate(self, frame, reading: Optional[LedReading], height=150):
        """A crop of the frame around the display, enlarged, with the model drawn on it: green probes lit, grey
        dark, red unclear; the text read, or why not, underneath."""
        g = reading.geometry if reading is not None and reading.geometry is not None else None
        if g is None and self.track:
            g = self.track[-1]
        fh, fw = frame.shape[:2]
        if g is not None:
            q = np.array(g["quad"])
            x0, y0 = q.min(axis=0)
            x1, y1 = q.max(axis=0)
            mx, my = 0.25 * (x1 - x0) + 10, 0.6 * (y1 - y0) + 10
            x0, y0 = int(max(0, x0 - mx)), int(max(0, y0 - my))
            x1, y1 = int(min(fw, x1 + mx)), int(min(fh, y1 + my))
        else:
            x0, y0, x1, y1 = self._roi_px(fw, fh)
        crop = frame[y0:y1, x0:x1]
        if crop.size == 0:
            crop, x0, y0 = frame, 0, 0
        s = height / float(crop.shape[0])
        img = cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_LINEAR)
        if g is not None and reading is not None and reading.geometry is not None and reading.seg_values:
            v = np.array(reading.seg_values)
            for i, row in enumerate(g["probes"]):
                for j, poly in enumerate(row):
                    if self.layout.half_digit and i == 0 and j in (0, 3, 4, 5):
                        continue
                    val = v[i, j]
                    col = ((40, 40, 255) if abs(val - 0.5) < self.cfg.min_margin
                           else (60, 220, 60) if val > 0.5 else (150, 150, 150))
                    pts = np.array([[(px - x0) * s, (py - y0) * s] for px, py in poly], np.int32)
                    cv2.polylines(img, [pts], True, col, 1, lineType=cv2.LINE_AA)
            pts = np.array([[(px - x0) * s, (py - y0) * s] for px, py in g["quad"]], np.int32)
            cv2.polylines(img, [pts], True, (0, 255, 255) if reading.ok else (0, 120, 255), 1, cv2.LINE_AA)
        bar = np.zeros((26, img.shape[1], 3), np.uint8)
        if reading is not None:
            msg = (f"{reading.text}   fit {reading.fit:.2f}  margin {reading.margin:.2f}" if reading.ok
                   else (reading.reason or "not read"))
            cv2.putText(bar, msg[:60], (6, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                        (90, 230, 90) if reading.ok else (80, 140, 255), 1, cv2.LINE_AA)
        return np.vstack([img, bar])


# ------------------------------------------------------------------------------------------------------------

class ConfirmFilter:
    """Accepts a new display text once it has been read the same in `confirm_frames` frames in a row, and keeps
    the time of its first frame (when the meter updated) and of its latest (that the display still shows it).
    A refused frame breaks the run of a new candidate but not the accepted reading, which goes stale only by
    time."""

    def __init__(self, confirm_frames=3):
        self.n = max(1, int(confirm_frames))
        self.cand, self.cand_n, self.cand_t0 = None, 0, None
        self.text, self.value, self.overrange, self.t0, self.t_conf, self.seq = None, None, False, None, None, 0

    def update(self, ok, text, value, t, overrange=False):
        if not ok:
            self.cand, self.cand_n = None, 0
            return False
        if text == self.text:
            self.t_conf = t
            self.cand, self.cand_n = None, 0
            return False
        if text == self.cand:
            self.cand_n += 1
        else:
            self.cand, self.cand_n, self.cand_t0 = text, 1, t
        if self.cand_n >= self.n:
            self.text, self.value, self.overrange, self.t0, self.t_conf = text, value, overrange, self.cand_t0, t
            self.seq += 1
            self.cand, self.cand_n = None, 0
            return True
        return False
