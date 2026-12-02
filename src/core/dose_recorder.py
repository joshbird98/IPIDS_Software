"""Dose (fluence) recording for implants counted on the stage current meter. No Qt: the stage meter
service (src/services/service_stage_meter.py) owns one DoseRecorder and drives it from the readings,
so a dose keeps counting whatever the HMI is doing, and survives a restart of the service (it comes
back paused, the time it was down booked as a gap).

The charge is the integral of the confirmed meter readings, each held from the frame that first showed
it until the next. A reading's lag (the meter's sampling, the camera) is the same when the beam goes on
and off, so it cancels over a dose. While the display cannot be read (stale) nothing is integrated; the
time is booked as a gap, with an estimate of the charge missed (the mean of the readings either side x
the gap) kept apart, not added. Over range (more than full scale) is booked the same way.

    fluence (atoms/cm2) = (Q - I_dark t) / (|q| e) x atoms_per_ion / area

A dose of a spot plan on a biased stage (src/core/dose_plan.py) counts k x (I - I_dark) instead: the stage
then collects secondary electrons as well as the beam, and k (the Faraday cup's reading over the stage's,
dark subtracted) is measured each time the stage goes in. Each stretch between two measurements keeps its
own k; a stretch counted before its k is known (the few seconds the measurement takes) is added once it is.
The k measured again when the stage comes out closes the stretch. If k moved one way between the two, the true
fluence lies between the stretch counted with either: the record gives that range (fluence_low_cm2 and
fluence_high_cm2), the live count being one end of it.

A timed dose (a spot plan counted by time: an insulating sample, or a meter not to be trusted) counts the time
with the beam on the sample at the Faraday cup's current measured before, instead of the meter's readings: the
recorder holds a unit current, and the gain is the cup's current (A), so each stretch between two cup readings
keeps its own rate, and the reading at the end brackets the last stretch as k's does. The meter's readings are
still logged, not counted, and a stale display isn't a gap. A short restart of the service (TIMED_CARRY_S) doesn't
stop the clock: the beam was left where it was, so the time the service was down is counted.

Records go to data/fluence/fluence_log.csv (one row per spot) and the readings of each dose to
data/fluence/readings/ (data_sim/ in the simulator: src/core/paths.py).

Written with Claude (Anthropic), December 2026.
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass, field
from typing import List, Optional

from src.core import paths

log = logging.getLogger("dose_recorder")

E_CHARGE = 1.602176634e-19
FLUENCE_DIR = os.path.join(paths.DATA_DIR, "fluence")
LOG_PATH = os.path.join(FLUENCE_DIR, "fluence_log.csv")
STATE_PATH = os.path.join(FLUENCE_DIR, "active_dose.json")
TIMED_CARRY_S = 120.0           # a timed dose's clock carries on through a restart this short (longer: a gap, paused)

LOG_COLUMNS = [
    "record_id", "source", "status", "spot", "species", "atoms_per_ion", "charge_per_ion", "bias_kV", "aperture_mm",
    "magnification", "spot_mm", "area_cm2", "target_cm2", "fluence_cm2", "progress_pct", "charge_uC", "raw_charge_uC",
    "dark_nA", "dark_sd_nA", "mean_nA", "start", "end", "duration_s", "beam_s", "paused_s", "gap_s", "missed_uC_est",
    "overrange_s", "n_readings", "r_shunt_ohm", "offset_mV", "readings_file", "notes",
    # spot plans (src/core/dose_plan.py)
    "plan", "mode", "distance_mm", "caliper_mm", "gain", "fc_nA", "closing_check_pct", "fluence_low_cm2",
    "fluence_high_cm2", "passes", "fluence_m1_cm2",
]


@dataclass
class DoseSpec:
    """What is being implanted where. The area is the aperture's image (aperture x magnification at the bias)
    unless area_cm2 is given."""
    spot: str = ""
    species: str = ""
    atoms_per_ion: int = 1          # 2 for Si2-, ...
    charge_per_ion: int = 1         # |q| in units of e
    aperture_mm: float = 1.4
    magnification: float = 1.0
    shape: str = "round"            # or "square" (side = aperture x magnification)
    area_cm2: Optional[float] = None
    target_cm2: Optional[float] = None
    bias_kV: Optional[float] = None
    notes: str = ""

    def spot_mm(self) -> float:
        return float(self.aperture_mm) * float(self.magnification)

    def area(self) -> float:
        if self.area_cm2:
            return float(self.area_cm2)
        d_cm = self.spot_mm() / 10.0
        return d_cm * d_cm if self.shape == "square" else math.pi * d_cm * d_cm / 4.0

    @staticmethod
    def from_dict(d):
        f = DoseSpec.__dataclass_fields__
        kw = {k: v for k, v in (d or {}).items() if k in f}
        for k in ("atoms_per_ion", "charge_per_ion"):
            if k in kw and kw[k] is not None:
                kw[k] = max(1, int(kw[k]))
        for k in ("aperture_mm", "magnification"):
            if k in kw and kw[k] is not None:
                kw[k] = float(kw[k])
        for k in ("area_cm2", "target_cm2", "bias_kV"):
            if kw.get(k) in ("", 0, 0.0):
                kw[k] = None
            elif kw.get(k) is not None:
                kw[k] = float(kw[k])
        return DoseSpec(**kw)


@dataclass
class _State:
    state: str = "idle"             # idle, running, paused
    spec: dict = field(default_factory=dict)
    record_id: str = ""
    t_start: Optional[float] = None
    t_end: Optional[float] = None
    Q: float = 0.0                  # integrated (I - dark) over closed segments (C)
    Q_raw: float = 0.0              # the same without the dark subtracted
    beam_s: float = 0.0             # time integrated
    paused_s: float = 0.0
    gap_s: float = 0.0
    missed_C: float = 0.0
    overrange_s: float = 0.0
    dark_A: float = 0.0
    dark_sd_A: Optional[float] = None
    n_readings: int = 0
    notes: List[str] = field(default_factory=list)
    t_saved: Optional[float] = None
    gain: Optional[float] = 1.0     # what (I - dark) is multiplied by now; None while its measurement is under way
    N_pending: float = 0.0          # (I - dark) integrated while the gain was unknown (C)
    gsegs: list = field(default_factory=list)   # stretches of one gain: {k, k_end, t0, t1, N, M}
    gains: list = field(default_factory=list)   # each measurement of the gain (for the record)
    timed: bool = False             # counted as time x the gain (the cup's current, A), not on the meter's readings
    meter_dark: Optional[list] = None   # (timed) the meter's dark before the dose, given back after it


class DoseRecorder:
    def __init__(self, fluence_dir=FLUENCE_DIR, max_gap_s=0.0, tail_s=0.8, clock=time.time):
        """max_gap_s: a stale spell shorter than this is bridged with the reading held; longer spells are gaps
        (the service only calls a reading stale after 1.5 s without it on the display, so 0 is fine).
        tail_s: after Pause or Stop, counting goes on this long, because the meter shows the beam up to one
        update (0.4 s) late: blank the beam, then press Pause or Stop, and the charge comes out right."""
        self.dir = fluence_dir
        self.clock = clock
        self.max_gap_s = float(max_gap_s)
        self.tail_s = float(tail_s)
        self.pending = None             # ("pause" | "stop", due time, stop args)
        self.on_record = None           # called with each record written
        self.s = _State()
        self.I = None                   # the reading holding now (A), None if unknown (1 through a timed dose)
        self.over = False
        self.I_meter, self.over_meter = None, False     # the meter's own reading, whatever is counted
        self.seg_start = None           # start of the open segment (integrating) or None
        self.gap_start = None           # start of the current gap (stale or over range)
        self.pause_start = None
        self.last_I_before_gap = None
        self._rfile = None              # the dose's readings file, appended as readings arrive
        self._rflush = 0.0
        self.recent = []                # (t, charge, beam time) every half second, for the rate and the ETA
        self.dark_job = None            # a dark measurement under way
        self._t_frame = None
        self.last_record = None
        self.target_announced = False
        self.dark_last = None           # result of the last dark measurement

    # --- convenience --------------------------------------------------------------------------------------
    @property
    def spec(self) -> DoseSpec:
        return DoseSpec.from_dict(self.s.spec)

    @property
    def active(self):
        return self.s.state in ("running", "paused")

    def _close(self, t):
        """Close the open segment at t (integrate the reading held since seg_start)."""
        if self.seg_start is not None and self.I is not None and t > self.seg_start:
            dt = t - self.seg_start
            net = (self.I - self.s.dark_A) * dt
            if self.s.gain is None:
                self.s.N_pending += net
            else:
                self.s.Q += self.s.gain * net
            self.s.Q_raw += self._raw(dt)
            self.s.beam_s += dt
            if self.s.gsegs:
                g = self.s.gsegs[-1]
                g["N"] += net
                g["M"] += net * ((self.seg_start + t) / 2.0 - g["t0"])
                g["t1"] = t
        self.seg_start = None

    def _raw(self, dt):
        """The charge without the dark over dt at the reading held (timed: the same as counted)."""
        return (self.s.gain or 0.0) * dt if self.s.timed else self.I * dt

    def _reopen(self, t):
        """After closing at t mid-count: carry on counting from t."""
        if self.s.state == "running" and self.I is not None and not self.over and self.gap_start is None:
            self.seg_start = t

    # --- operator actions ---------------------------------------------------------------------------------
    def start(self, spec: dict, t=None, dark_A=None, dark_sd_A=None, gain=1.0, timed=False):
        """dark_A: the dark current to subtract (default: the last one measured or set). gain: what (I - dark)
        is multiplied by (a spot plan's biased stage), None if it is to be measured once counting has begun.
        timed: count the time at gain (A, the Faraday cup's current) instead of the meter's readings."""
        t = self.clock() if t is None else t
        if timed and not (gain is not None and float(gain) > 0):
            raise ValueError("a timed dose needs the current it counts (A)")
        if self.active:
            self.stop("aborted", t, note="replaced by a new dose", now=True)
        dark = self.s.dark_A if self.s.state == "idle" else 0.0
        dark_sd = self.s.dark_sd_A
        if self.dark_last is not None and self.dark_last.get("dark_A") is not None:
            dark, dark_sd = self.dark_last["dark_A"], self.dark_last["sd_A"]
        if dark_A is not None:
            dark, dark_sd = float(dark_A), dark_sd_A
        meter_dark = None
        if timed:
            meter_dark, dark, dark_sd = [dark, dark_sd], 0.0, None
        self.s = _State(state="running", spec=asdict(DoseSpec.from_dict(spec)),
                        record_id=time.strftime("%Y%m%d_%H%M%S", time.localtime(t)), t_start=t, dark_A=dark,
                        dark_sd_A=dark_sd, gain=None if gain is None else float(gain), timed=bool(timed),
                        meter_dark=meter_dark)
        self.s.gsegs = [{"k": self.s.gain, "k_end": None, "t0": t, "t1": t, "N": 0.0, "M": 0.0}]
        self.recent = []
        self._open_readings(new=True)
        self.target_announced = False
        self.gap_start, self.pause_start = None, None
        if timed:
            self.I, self.over = 1.0, False
        self.seg_start = t if (self.I is not None and not self.over) else None
        if self.seg_start is None:
            self.gap_start = t
        self.save(t)

    def pause(self, t=None, now=False):
        """Pause after the tail (now=True: at once)."""
        t = self.clock() if t is None else t
        if self.s.state != "running":
            return
        if not now and self.tail_s > 0:
            if self.pending is None:
                self.pending = ("pause", t + self.tail_s, None)
            return
        self.pending = None
        self._close(t)
        if self.gap_start is not None:
            self._end_gap(t, None)
        self.s.state, self.pause_start = "paused", t
        self._flush_readings()
        self.save(t)

    def resume(self, t=None):
        t = self.clock() if t is None else t
        if self.pending is not None and self.pending[0] == "pause":
            self.pending = None          # the pause had not happened yet: carry on
            return
        if self.s.state != "paused":
            return
        self.s.paused_s += t - (self.pause_start or t)
        self.pause_start = None
        self.s.state = "running"
        if self.I is not None and not self.over:
            self.seg_start = t
        else:
            self.gap_start = t
        self.save(t)

    def stop(self, status="complete", t=None, note=None, meta=None, now=False):
        """Finish the dose after the tail (now=True, or paused: at once): write its record; returns the record
        (dict), or None while the tail runs (the record is then in last_record once done)."""
        t = self.clock() if t is None else t
        if not self.active:
            return None
        if not now and self.tail_s > 0 and self.s.state == "running":
            self.pending = ("stop", t + self.tail_s, (status, note, meta))
            return None
        self.pending = None
        if self.s.state == "running":
            self._close(t)
            if self.gap_start is not None:
                self._end_gap(t, None)
        else:
            self.s.paused_s += t - (self.pause_start or t)
        if note:
            self.s.notes.append(note)
        self.s.t_end = t
        rec = self.record(status, meta or {})
        self._close_readings()
        try:
            append_record(rec, self.dir)
        except OSError as e:        # (fluence_log.csv open in Excel, which locks it on Windows; a full disk)
            rec["log_error"] = f"{type(e).__name__}: {e}"
            rec["saved_to"] = self._write_aside(rec)
            log.error("Dose %s not added to fluence_log.csv (%s): kept in %s", rec["record_id"], e, rec["saved_to"])
        self.last_record = rec
        if self.on_record is not None:
            try:
                self.on_record(rec)
            except Exception:       # (a caller's callback must not lose the record, which is written)
                log.exception("on_record failed")
        timed = self.s.timed
        dark = (self.s.meter_dark or [0.0, None]) if timed else [self.s.dark_A, self.s.dark_sd_A]
        self.s = _State(dark_A=dark[0], dark_sd_A=dark[1])
        if timed:                   # (the meter's reading holds again)
            self.I, self.over = self.I_meter, self.over_meter
        self.seg_start = self.gap_start = self.pause_start = None
        self.recent = []
        self._clear_saved()
        return rec

    def set_dark(self, dark_A, sd_A=None, t=None):
        t = self.clock() if t is None else t
        if self.s.timed and self.active:        # (nothing to subtract from a timed dose: the meter's, for after it)
            self.s.meter_dark = [float(dark_A), sd_A]
            self.dark_last = {"dark_A": float(dark_A), "sd_A": sd_A, "t": t, "n": None}
            return
        if self.s.state == "running" and self.seg_start is not None:
            self._close(t)
            self._reopen(t)
        self.s.dark_A, self.s.dark_sd_A = float(dark_A), sd_A
        self.dark_last = {"dark_A": float(dark_A), "sd_A": sd_A, "t": t, "n": None}
        if self.active:
            self.s.notes.append(f"dark set to {dark_A * 1e9:.3f} nA at +{t - self.s.t_start:.0f} s")
            self.save(t)

    # --- the gain (a spot plan on a biased stage) -------------------------------------------------------------
    def _split(self, t):
        if self.s.state == "running" and self.seg_start is not None:
            self._close(t)
            self._reopen(t)

    def set_gain(self, k, t=None, info=None):
        """The gain is k from t on; a stretch waiting for it (pend_gain, or start with gain=None) gets it too."""
        t = self.clock() if t is None else t
        k = float(k)
        self._split(t)
        if self.s.gain is None:
            self.s.Q += k * self.s.N_pending
            self.s.N_pending = 0.0
            if self.s.gsegs:
                self.s.gsegs[-1]["k"] = k
        elif self.active:
            self.s.gsegs.append({"k": k, "k_end": None, "t0": t, "t1": t, "N": 0.0, "M": 0.0})
        self.s.gain = k
        if self.active:
            self.s.gains.append(dict(info or {}, k=k, t=t))
            self.save(t)

    def pend_gain(self, t=None):
        """A new stretch from t, its gain to be measured (the stage has come out and is going back in)."""
        t = self.clock() if t is None else t
        if not self.active:
            return
        self._split(t)
        if self.s.gain is None and self.s.N_pending:     # (never measured: the last gain known will have to do)
            k = self.gain_hint()
            self.s.Q += k * self.s.N_pending
            self.s.N_pending = 0.0
            if self.s.gsegs:
                self.s.gsegs[-1]["k"] = k
            self.s.notes.append(f"a stretch counted with the previous k ({k:.4g}): its own wasn't measured")
        self.s.gain = None
        self.s.gsegs.append({"k": None, "k_end": None, "t0": t, "t1": t, "N": 0.0, "M": 0.0})
        self.save(t)

    def end_gain(self, k_end, info=None):
        """The gain measured again as the stage came out, closing the latest stretch counted (for the bracket)."""
        for g in reversed(self.s.gsegs):
            if g["N"] or g["t1"] > g["t0"]:
                g["k_end"] = float(k_end)
                break
        if self.active:
            self.s.gains.append(dict(info or {}, k_end=float(k_end), t=self.clock()))

    def gain_hint(self) -> float:
        """The gain used for what is waiting for its own: the latest one measured (1 if none yet)."""
        for g in reversed(self.s.gsegs):
            if g.get("k") is not None:
                return float(g["k"])
        return 1.0

    def charge_bounds(self):
        """(low, high): the charge with each stretch counted with the smaller and the larger of its gain going in
        and its gain coming out (where that was measured): the true charge lies between if the gain moved one way
        across each stretch. None if no stretch's gain was measured coming out."""
        lo = hi = 0.0
        any_end = False
        for g in self.s.gsegs:
            k = g["k"] if g.get("k") is not None else self.gain_hint()
            ks = (k, g["k_end"]) if g.get("k_end") is not None else (k, k)
            any_end = any_end or g.get("k_end") is not None
            lo += min(ks) * g["N"]
            hi += max(ks) * g["N"]
        return (lo, hi) if any_end else None

    def measure_dark(self, seconds, t=None):
        """Average the current for a while (beam off), then use it as the dark current. The average is over time
        (the reading held between updates), so a steady display counts as much as a changing one."""
        t = self.clock() if t is None else t
        self.dark_job = {"t0": t, "until": t + float(seconds), "sum": 0.0, "sum2": 0.0, "time": 0.0, "n": 0}

    # --- driven by the service ------------------------------------------------------------------------------
    def on_reading(self, I, t0, text="", mV=None, overrange=False):
        """A newly confirmed reading: current I (A; None if over range), first seen at t0."""
        self.I_meter, self.over_meter = (None if overrange else I), bool(overrange)
        if self.dark_job is not None and I is not None and not overrange:
            self.dark_job["n"] += 1
        if self.s.timed:            # (counted on time: the reading is logged, not counted)
            if self.s.state == "running":
                self.s.n_readings += 1
                self._append_reading(t0, text, mV, I)
            return
        if self.s.state == "running":
            if self.seg_start is not None:
                self._close(max(t0, self.seg_start))
            if self.gap_start is not None and not overrange:
                self._end_gap(t0, I)
            if overrange and self.gap_start is None:
                self.gap_start = t0
                self.last_I_before_gap = self.I
            self.s.n_readings += 1
            self._append_reading(t0, text, mV, I)
        self.I, self.over = (None if overrange else I), bool(overrange)
        if self.s.state == "running" and not overrange and self.gap_start is None:
            self.seg_start = max(t0, self.s.t_start or t0)

    def on_frame(self, t, valid, t_conf):
        """Every loop: valid = the reading is fresh; t_conf = the last time the display still showed it."""
        if self.pending is not None and t >= self.pending[1]:
            kind, due, args = self.pending
            if kind == "pause":
                self.pause(due, now=True)
            else:
                status, note, meta = args
                self.stop(status, due, note=note, meta=meta, now=True)
        dt = 0.0 if self._t_frame is None else min(0.25, max(0.0, t - self._t_frame))
        self._t_frame = t
        dj = self.dark_job
        if dj is not None:
            if valid and self.I_meter is not None and not self.over_meter and t > dj["t0"]:
                dj["sum"] += self.I_meter * dt
                dj["sum2"] += self.I_meter * self.I_meter * dt
                dj["time"] += dt
            if t >= dj["until"]:
                if dj["time"] > 0.5 * (dj["until"] - dj["t0"]):
                    mean = dj["sum"] / dj["time"]
                    sd = max(0.0, dj["sum2"] / dj["time"] - mean * mean) ** 0.5
                    self.set_dark(mean, sd, t)
                    self.dark_last.update({"n": dj["n"], "seconds": dj["time"]})
                else:
                    self.dark_last = {"dark_A": None, "sd_A": None, "t": t, "n": dj["n"],
                                      "error": "the display could not be read for most of the time"}
                self.dark_job = None
        if self.s.state != "running":
            return
        if self.s.timed:            # (the time counts whatever the display shows)
            valid = True
        if not valid and self.seg_start is not None and t_conf is not None:
            # the display went stale: stop at the last frame that showed the reading; a short spell is bridged
            if t - t_conf > self.max_gap_s:
                self._close(max(t_conf, self.seg_start))
                self.gap_start = max(t_conf, self.s.t_start)
                self.last_I_before_gap = self.I
        elif valid and self.seg_start is None and self.gap_start is not None and not self.over and \
                self.I is not None:
            self._end_gap(t, self.I)
            self.seg_start = t
        if not self.recent or t - self.recent[-1][0] >= 0.5:
            q, _ = self.charge(t)
            self.recent.append((t, q, self.charge_time(t)))
            self.recent = [x for x in self.recent if x[0] > t - 30.0]
        if self.s.t_saved is None or t - self.s.t_saved > 2.0:
            self._flush_readings()
            self.save(t)

    def _end_gap(self, t, I_after):
        if self.gap_start is None:
            return
        dt = max(0.0, t - self.gap_start)
        if self.over:
            self.s.overrange_s += dt
            self.s.notes.append(f"over range for {dt:.1f} s")
        else:
            self.s.gap_s += dt
            vals = [v for v in (self.last_I_before_gap, I_after) if v is not None]
            if vals:
                self.s.missed_C += max(0.0, sum(vals) / len(vals) - self.s.dark_A) * dt
        self.gap_start = None

    # --- numbers --------------------------------------------------------------------------------------------
    def _totals(self, t):
        """(charge of known gain, raw charge, (I - dark) waiting for its gain) up to t, the open segment in."""
        q, q_raw, pend = self.s.Q, self.s.Q_raw, self.s.N_pending
        if self.s.state == "running" and self.seg_start is not None and self.I is not None:
            dt = max(0.0, t - self.seg_start)
            net = (self.I - self.s.dark_A) * dt
            if self.s.gain is None:
                pend += net
            else:
                q += self.s.gain * net
            q_raw += self._raw(dt)
        return q, q_raw, pend

    def charge(self, t=None):
        """(charge, raw charge): what waits for its gain counted with the latest gain known meanwhile."""
        t = self.clock() if t is None else t
        q, q_raw, pend = self._totals(t)
        if pend:
            q += self.gain_hint() * pend
        return q, q_raw

    def fluence(self, q=None):
        sp = self.spec
        q = self.charge()[0] if q is None else q
        return q / (sp.charge_per_ion * E_CHARGE) * sp.atoms_per_ion / sp.area()

    def rate_A(self):
        """Mean beam current (dark subtracted) over the last 30 s of counting."""
        if len(self.recent) < 2:
            return None
        t0, q0, b0 = self.recent[0]
        t1, q1, b1 = self.recent[-1]
        return (q1 - q0) / (b1 - b0) if b1 - b0 > 1.0 else None

    def snapshot(self, t=None):
        """The dose.* keys the service publishes."""
        t = self.clock() if t is None else t
        sp = self.spec
        state = self.s.state
        if self.pending is not None:
            state = "pausing" if self.pending[0] == "pause" else "stopping"
        out = {"dose.state": state, "dose.active": self.active, "dose.record_id": self.s.record_id,
               "dose.tail_until": None if self.pending is None else self.pending[1],
               "dose.dark_nA": self.s.dark_A * 1e9,
               "dose.dark_sd_nA": None if self.s.dark_sd_A is None else self.s.dark_sd_A * 1e9,
               "dose.dark_measuring": self.dark_job is not None,
               "dose.dark_until": None if self.dark_job is None else self.dark_job["until"],
               "dose.dark_last": self.dark_last}
        if not self.active:
            out.update({"dose.charge_uC": None, "dose.fluence_cm2": None, "dose.last_record": self.last_record})
            return out
        q, q_raw = self.charge(t)
        phi = self.fluence(q)
        target = sp.target_cm2
        rate = self.s.gain if self.s.timed else self.rate_A()
        eta = None
        if target and rate and rate > 0 and (self.s.state == "running" or self.s.timed):   # (timed: paused, too)
            per_s = rate / (sp.charge_per_ion * E_CHARGE) * sp.atoms_per_ion / sp.area()
            eta = max(0.0, (target - phi) / per_s)
        reached = bool(target and phi >= target)
        out.update({
            "dose.spec": asdict(sp), "dose.area_cm2": sp.area(), "dose.spot_mm": sp.spot_mm(),
            "dose.charge_uC": q * 1e6, "dose.raw_charge_uC": q_raw * 1e6, "dose.fluence_cm2": phi,
            "dose.target_cm2": target, "dose.progress": (phi / target) if target else None, "dose.eta_s": eta,
            "dose.target_reached": reached, "dose.elapsed_s": t - self.s.t_start, "dose.beam_s": self.s.beam_s +
            (max(0.0, t - self.seg_start) if (self.seg_start is not None and self.s.state == "running") else 0.0),
            "dose.paused_s": self.s.paused_s + ((t - self.pause_start) if self.pause_start else 0.0),
            "dose.gap_s": self.s.gap_s + ((t - self.gap_start) if (self.gap_start and not self.over) else 0.0),
            "dose.missed_uC_est": self.s.missed_C * 1e6, "dose.overrange_s": self.s.overrange_s,
            "dose.integrating": self.seg_start is not None, "dose.rate_nA": None if rate is None else rate * 1e9,
            "dose.n_readings": self.s.n_readings, "dose.notes": list(self.s.notes[-5:]),
            "dose.last_record": self.last_record, "dose.gain": self.s.gain if self.s.gain is not None else None,
            "dose.gain_pending": self.s.gain is None, "dose.timed": self.s.timed,
        })
        return out

    def record(self, status, meta=None):
        sp = self.spec
        meta = meta or {}
        q = self.s.Q + (self.gain_hint() * self.s.N_pending if self.s.N_pending else 0.0)
        dur = (self.s.t_end or self.clock()) - self.s.t_start
        fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else ""
        phi = self.fluence(q)
        gains = [g["k"] for g in self.s.gsegs if g.get("k") is not None]
        plan_gain = any(abs(k - 1.0) > 1e-12 for k in gains) or len(self.s.gsegs) > 1
        qb = self.charge_bounds()
        extra = {k: meta.get(k, "") for k in ("plan", "mode", "distance_mm", "caliper_mm", "fc_nA",
                                                "closing_check_pct", "passes")}
        extra["gain"] = "; ".join(f"{k:.5g}" for k in gains) if (plan_gain and not self.s.timed) else ""
        extra["fluence_low_cm2"] = f"{self.fluence(qb[0]):.5g}" if qb is not None else ""
        m = float(sp.magnification or 1.0)                 # (the fluence per aperture area: on the spot it is / M^2)
        extra["fluence_m1_cm2"] = "" if sp.area_cm2 else f"{phi * m * m:.5g}"
        extra["fluence_high_cm2"] = f"{self.fluence(qb[1]):.5g}" if qb is not None else ""
        return dict(extra, **{
            "record_id": self.s.record_id, "source": meta.get("source", "manual"), "status": status,
            "spot": sp.spot, "species": sp.species, "atoms_per_ion": sp.atoms_per_ion,
            "charge_per_ion": sp.charge_per_ion, "bias_kV": sp.bias_kV, "aperture_mm": sp.aperture_mm,
            "magnification": sp.magnification, "spot_mm": round(sp.spot_mm(), 4), "area_cm2": f"{sp.area():.6g}",
            "target_cm2": sp.target_cm2, "fluence_cm2": f"{phi:.5g}",
            "progress_pct": f"{100 * phi / sp.target_cm2:.2f}" if sp.target_cm2 else "",
            "charge_uC": f"{q * 1e6:.5f}", "raw_charge_uC": f"{self.s.Q_raw * 1e6:.5f}",
            "dark_nA": f"{self.s.dark_A * 1e9:.3f}",
            "dark_sd_nA": "" if self.s.dark_sd_A is None else f"{self.s.dark_sd_A * 1e9:.3f}",
            "mean_nA": f"{q / self.s.beam_s * 1e9:.3f}" if self.s.beam_s > 0 else "",
            "start": fmt(self.s.t_start), "end": fmt(self.s.t_end), "duration_s": f"{dur:.1f}",
            "beam_s": f"{self.s.beam_s:.1f}", "paused_s": f"{self.s.paused_s:.1f}", "gap_s": f"{self.s.gap_s:.1f}",
            "missed_uC_est": f"{self.s.missed_C * 1e6:.5f}", "overrange_s": f"{self.s.overrange_s:.1f}",
            "n_readings": self.s.n_readings, "r_shunt_ohm": meta.get("r_shunt_ohm", ""),
            "offset_mV": meta.get("offset_mV", ""), "readings_file": self._readings_name(),
            "notes": "; ".join([sp.notes] + self.s.notes if sp.notes else self.s.notes),
        })

    # --- files ------------------------------------------------------------------------------------------------
    def _write_aside(self, rec) -> str:
        """A record the log couldn't take, kept as data/fluence/unsaved/<record>.json (where, or '' if not even
        that could be written)."""
        try:
            d = os.path.join(self.dir, "unsaved")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"{rec['record_id'] or 'dose'}.json")
            with open(path, "w") as f:
                json.dump(rec, f, indent=1)
            return path
        except OSError as e:
            log.error("Could not keep dose %s anywhere: %s - %s", rec.get("record_id"), e, json.dumps(rec))
            return ""

    def _readings_name(self):
        spot = "".join(c if c.isalnum() or c in "-_." else "_" for c in (self.spec.spot or "spot"))
        return f"{self.s.record_id}_{spot}.csv"

    def _open_readings(self, new):
        self._close_readings()
        try:
            d = os.path.join(self.dir, "readings")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, self._readings_name())
            fresh = new or not os.path.exists(path)
            self._rfile = open(path, "w" if new else "a", newline="")
            if fresh:
                self._rfile.write("time,unix_s,display,display_mV,current_nA\n")
        except OSError as e:
            log.warning("Could not open the readings file: %s", e)
            self._rfile = None

    def _append_reading(self, t0, text, mV, I):
        if self._rfile is None:
            return
        stamp = time.strftime("%H:%M:%S", time.localtime(t0)) + f".{int((t0 % 1) * 1000):03d}"
        try:
            self._rfile.write(f"{stamp},{t0:.3f},{text},{'' if mV is None else mV},"
                              f"{'' if I is None else format(I * 1e9, '.4f')}\n")
        except OSError:
            pass

    def _flush_readings(self):
        if self._rfile is not None:
            try:
                self._rfile.flush()
            except OSError:
                pass

    def _close_readings(self):
        if self._rfile is not None:
            try:
                self._rfile.close()
            except OSError:
                pass
            self._rfile = None

    def save(self, t=None):
        """Keep the active dose on disk (every couple of seconds), so a restart can carry on."""
        if not self.active:
            return
        t = self.clock() if t is None else t
        self.s.t_saved = t
        q, q_raw, pend = self._totals(t)
        st = asdict(self.s)
        st.update({"Q": q, "Q_raw": q_raw, "N_pending": pend, "beam_s": self.charge_time(t)})
        if self.s.state == "running" and self.seg_start is not None and self.I is not None and st["gsegs"]:
            g, t0 = st["gsegs"][-1], self.seg_start
            net = (self.I - self.s.dark_A) * max(0.0, t - t0)
            g["N"] += net
            g["M"] += net * ((t0 + t) / 2.0 - g["t0"])
            g["t1"] = max(g["t1"], t)
        try:
            os.makedirs(self.dir, exist_ok=True)
            tmp = os.path.join(self.dir, "active_dose.json.tmp")
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, os.path.join(self.dir, "active_dose.json"))
        except OSError as e:
            log.warning("Could not save the active dose: %s", e)

    def charge_time(self, t):
        return self.s.beam_s + (max(0.0, t - self.seg_start) if (self.seg_start is not None and
                                                                 self.s.state == "running") else 0.0)

    def _clear_saved(self):
        try:
            os.remove(os.path.join(self.dir, "active_dose.json"))
        except OSError:
            pass

    def restore(self, t=None):
        """Pick up a dose left by a previous run: it comes back paused, the time since it was last saved booked
        as a gap. Returns True if there was one."""
        t = self.clock() if t is None else t
        path = os.path.join(self.dir, "active_dose.json")
        try:
            with open(path) as f:
                st = json.load(f)
        except (OSError, ValueError):
            return False
        f = _State.__dataclass_fields__
        self.s = _State(**{k: v for k, v in st.items() if k in f})
        self._open_readings(new=False)
        down = max(0.0, t - (self.s.t_saved or t))
        was = self.s.state
        self.pending, self.gap_start = None, None
        if self.s.timed:
            self.I, self.over = 1.0, False
            if was == "running" and down <= TIMED_CARRY_S:
                # a short restart: the beam was left on the spot, so the clock carries on through it
                self.s.notes.append(f"service restarted: {down:.0f} s without the service, counted (timed)")
                self.pause_start, self.seg_start = None, self.s.t_saved if self.s.t_saved is not None else t
                self.save(t)
                return True
        if was == "running":
            self.s.gap_s += down
            if self.s.timed:
                self.s.missed_C += (self.s.gain or 0.0) * down
        else:
            self.s.paused_s += down
        self.s.state, self.pause_start, self.pending = "paused", t, None
        self.s.notes.append(f"service restarted: {down:.0f} s without readings, {'gap' if was == 'running' else 'paused'}")
        self.seg_start = self.gap_start = None
        self.save(t)
        return True


# ------------------------------------------------------------------------------------------------------------

def append_record(rec: dict, fluence_dir=FLUENCE_DIR):
    """Append one row to the fluence log (header on a new file). A lock file keeps two writers (the service, a
    script) from writing at the same moment."""
    os.makedirs(fluence_dir, exist_ok=True)
    path = os.path.join(fluence_dir, "fluence_log.csv")
    lock = path + ".lock"
    fd = None
    for _ in range(50):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > 10:
                    os.remove(lock)          # left by a crash
                    continue
            except OSError:
                pass
            time.sleep(0.05)
    try:
        new = not os.path.exists(path)
        if not new:
            try:
                with open(path, newline="") as f:
                    header = next(csv.reader(f), None)
            except OSError:
                header = LOG_COLUMNS
            if header and header != LOG_COLUMNS:       # (written before columns were added: start a new log)
                os.replace(path, os.path.join(fluence_dir, f"fluence_log_until_{time.strftime('%Y%m%d_%H%M%S')}.csv"))
                new = True
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=LOG_COLUMNS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({k: ("" if rec.get(k) is None else rec.get(k)) for k in LOG_COLUMNS})
    finally:
        if fd is not None:
            os.close(fd)
            try:
                os.remove(lock)
            except OSError:
                pass


def read_log(n=50, fluence_dir=FLUENCE_DIR):
    """The last n records of the fluence log, newest last."""
    path = os.path.join(fluence_dir, "fluence_log.csv")
    try:
        with open(path, newline="") as f:
            rows = list(csv.DictReader(f))
    except OSError:
        return []
    return rows[-n:]
