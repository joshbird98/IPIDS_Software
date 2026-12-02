"""Spot plans: a sample's implant spots done one after another, the operator guided step by step.

The stage. The sample hangs on a stage moved up and down by hand on a linear actuator, its position read with a
caliper. The Faraday cup is behind the sample: with the stage fully up (retracted) the beam passes below the
sample into the cup; lowered, the sample's bottom edge cuts the beam, and the further down it goes the higher up
the sample the beam lands. So the first spot is the one with the stage furthest in (highest on the sample) and
each later one lower down: the beam, swept across the sample as the stage goes in and out with it on, only ever
crosses spots still to come, never one finished. (Each pass is counted against the spots it crosses.)

The edge reference. Lowering the stage from retracted until the cup reads half its full current puts the
sample's edge on the beam's centre; the caliper reading there is the reference, and a spot d mm into the sample
is at caliper  edge + d  (or  edge - d  if the reading shrinks as the stage goes in).

The current counted. Unbiased, the stage current is the beam current (it matches the cup's: checked each time
the stage goes in). Biased, the stage also collects slow secondary electrons set free where the beam strikes
the aperture plate, as much again as the beam or more, so the beam current is inferred:

    I_beam = k (I_stage - I_dark),     k = I_cup / (I_stage - I_dark)

k is measured each time the stage goes in: the cup's steady reading just before, the stage's just after (the beam
is steady over the seconds between). The stage's dark current (the bias's leakage through the meter's circuit,
about 0.8 nA per kV, settling for minutes after a change) is measured at the spot's bias first. k holds while the
beam keeps its place and shape on the aperture: if the stage current (dark subtracted) moves more than drift_pct
from its value when k was measured, or recal_min minutes pass, the operator is asked to measure k again
(retract, cup, back in). At the target, retracting with the beam still on gives a closing cup reading: k on the
way out, which bounds the last stretch (src/core/dose_recorder.py: fluence_low_cm2, fluence_high_cm2).

The steps of a spot (the operator confirms each; a step with nothing to do is passed over):
    retract   stage fully up, clear of the beam
    bias      the spot's stage bias set
    peak      beam on the cup, mass scan, magnet on the peak
    dark      (biased) the stage's dark current measured at the bias, once settled
    insert    a steady cup reading, then the stage to the spot's caliper reading: the dose starts
    dose      counting; k measured in its first seconds (biased); drift and time watched
    recal_retract / recal_out / recal_insert    the stage out (dose paused), the cup read, back in
    target    target reached: retract with the beam on (closing check), or park the beam
    close_out / close_fc    retracted, the cup's closing reading; the spot's record is written
Before the first spot, if the plan has no edge reference: edge_full (the cup's full reading, the stage up) and
edge_find (lowered to half of it, the caliper reading typed in).

Counted by time (count_by "time"). For a sample that carries no current to the stage (sapphire, any insulator) or
a stage meter not to be trusted, each dose is counted as the time with the beam on the sample at the Faraday cup's
current on the spot's peak, read steady just before the stage goes in (its mean over TIMED_CUP_S; beams down to a
few pA, the SMU resolving far less): fluence = I_cup t / (|q| e) x atoms per ion / area. The dark step is passed
over. At the target the beam is parked by itself: the service sets the magnet for park_amu (no lease: a recipe
holding the magnet refuses it, and the operator is asked), the clock stopping as the setpoint goes; if it fails
the clock runs on from then (the beam is still on the sample), and it is tried again. Measuring the cup again
(the stage out and back) starts a stretch at the new rate and brackets the last; the closing reading (retracted,
back on the peak, after the park) brackets the last stretch. The time each spot takes is worked out from its
beam's latest steady cup reading, or the current the plan expects for it (expected_nA) until there is one.

Parking (park_amu, 27.5 by default). The beam can be parked off the peak (the magnet set for park_amu) whenever
the stage moves, so it never sweeps across the sample, and for the dark current (a biased stage collects some
flood even retracted, so its dark is measured with no beam at all). The magnet's setpoint and readback are taken
when the operator confirms the peak; Park sets the magnet for park_amu, scaled from that setpoint through the
mass calibration (m = k (I + I_off)^2 / E, so I_park = (I_peak + I_off) sqrt(park_amu / mass_amu) - I_off), and
pauses a dose; Back to the peak sets that same setpoint again, and k is measured only once the readback is back
on the peak's (within MAGNET_TOL_A, for MAGNET_SETTLE_S). The Stage Meter panel sends the magnet's setpoints.

The spot size. The stage lens's magnification is a model's (magnification(), below) until the spots are
measured, so a plan counts its fluence per aperture area by default (area_basis "aperture": M = 1). A positive
bias only shrinks the spot, so each spot then gets at least its target whatever M turns out to be, and the
fluence on the spot is the one counted / M^2 once M is measured (the record's fluence_m1_cm2 is that count for
any plan). area_basis "model" counts on the model's spot instead.

The stage meter service owns one PlanRunner (src/services/service_stage_meter.py), feeds it the stage meter's
readings and the cup's (the SMU's telemetry), and publishes what it says (ion_beam.endstation.dose_plan.*, the
step's instructions and buttons among them); the Stage Meter panel shows it and sends the operator's presses
back. The plan and its progress are kept in data/stage_meter/dose_plan.json, so a restart carries on (a spot
whose dose was under way comes back paused, asking whether the stage is still at the spot).

Written with Claude (Anthropic), December 2026.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from typing import List, Optional

from src.core.dose_recorder import E_CHARGE, DoseSpec

log = logging.getLogger("dose_plan")

LENS_FIT = 0.94             # the stage lens: the thin-lens magnification scaled to the thesis's ray tracing
MIN_CUP_A = 0.5e-9          # a cup reading below this is no beam
SEM_FRAC = 0.015            # a steady cup reading: its mean over CUP_S known to 1.5 % (the beam's own noise
TREND_FRAC = 0.03           #   averaged out), and the two halves of CUP_S within 3 % of each other (not moving)
CUP_S = 4.0                 # the cup's readings averaged
CUP_FRESH_S = 1.5           # the newest cup reading older than this: the cup isn't being read
CAL_SETTLE_S = 0.6          # after the stage goes in: the meter's lag (one update and the frames confirming it)
CAL_S = 5.0                 # the stage's readings averaged after that, for k
CAL_GIVE_UP_S = 20.0        # no readings to measure k with for this long: say so
END_S = 5.0                 # the stage's readings averaged before it comes out (k on the way out)
DRIFT_S = 20.0              # the stage current is watched as its median over this long
SNOOZE_S = 300.0
SLOPE_S = 60.0              # the stage reading's drift (the dark settling) over this long
DARK_REUSE_S = 3600.0       # a dark measured at the same bias this recently can be used again
K_RANGE = (0.05, 1.25)      # k outside this is questioned (below 1: the flood adds; above: the stage reads less)
CHECK_FRAC = 0.10           # unbiased: the stage and the cup disagreeing by more than this is questioned
MAGNET_TOL_A = 0.015        # the magnet's readback (a median: it jitters) this close to the peak's: on the peak
MAGNET_MEDIAN_S = 1.5       # the readback's median over this long
MAGNET_SETTLE_S = 1.0       # and held there this long before k is measured
MAGNET_FRESH_S = 3.0        # the magnet's telemetry older than this: not being read
MAGNET_GIVE_UP_S = 30.0     # not back on the peak after this long: say so
TIMED_MIN_CUP_A = 2e-12     # a timed plan's beams: a cup reading down to this is a beam (sub-nA beams on the SMU)
TIMED_CUP_S = 10.0          # a timed plan's rate: the cup's mean over this long, steady to TIMED_SEM_FRAC (the
TIMED_SEM_FRAC = 0.02       #   mean's error) with its halves within TIMED_TREND_FRAC of each other
TIMED_TREND_FRAC = 0.05
CUP_MEAN_SETTLE_S = 2.0     # the cup's readings this soon after a step began are left out of its mean
AUTO_TRIES = 3              # the automatic park: tries before the operator is asked to park
AUTO_RETRY_S = 3.0          # between tries
AUTO_REPLY_S = 6.0          # a try with no reply after this long has failed (the client gives up at 3 s)
PLAN_FILE = "dose_plan.json"


class PlanError(Exception):
    """An action the plan can't take now (the command is rejected with the message)."""


def magnification(bias_kV, beam_keV=28.0, charge=1) -> float:
    """The aperture's image on the sample over its size. A thin aperture lens at the grounded aperture plate, then
    the steady field to the sample at bias_kV: M = 1 - (sqrt(1 + qU/E) - 1)/2, scaled by LENS_FIT to the thesis's
    ray tracing of the stage as built (analysis/ion_optics/lens_gallery.py, "the stage now", 28 keV: 0.796 at
    +30 kV, 0.920 at +10 kV, 1.103 at -10 kV; this is within 1 % of those). The suppression ring is in neither."""
    e = float(beam_keV or 28.0)
    x = 1.0 + float(charge) * float(bias_kV) / e
    if x <= 0.05:
        raise ValueError(f"a {float(bias_kV):g} kV bias stops a {e:g} keV beam")
    return 1.0 - LENS_FIT * (math.sqrt(x) - 1.0) / 2.0


def fmt_A(a) -> str:
    """'201.3 nA', '1.204 µA', '850 pA', '---'."""
    if a is None:
        return "---"
    x = abs(a)
    if x >= 1e-6:
        return f"{a * 1e6:.3f} µA"
    if x >= 10e-9:
        return f"{a * 1e9:.1f} nA"
    if x >= 1e-9:
        return f"{a * 1e9:.2f} nA"
    return f"{a * 1e12:.0f} pA"


def fmt_kV(v) -> str:
    return "0 V (bias off)" if v is None or abs(v) < 1e-3 else f"{v:+.2f} kV"


def fmt_dur(s) -> str:
    """A countdown or a time taken: '1:52:03', '4:05' (under an hour), '---'."""
    if s is None:
        return "---"
    s = max(0, int(round(s)))
    h, rest = divmod(s, 3600)
    m, sec = divmod(rest, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def fmt_hm(s) -> str:
    """A time worked out ahead: '2 h 37 min', '13 min', '25 s', '---'."""
    if s is None:
        return "---"
    if s < 59.5:
        return f"{s:.0f} s"
    m = int(round(s / 60.0))
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


def _whole(s):
    return None if s is None else float(round(s))


def hhmm(t) -> str:
    return time.strftime("%H:%M", time.localtime(t)) if t else ""


def hms(t) -> str:
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else ""


def _median(vals):
    vals = sorted(vals)
    n = len(vals)
    if not n:
        return None
    return vals[n // 2] if n % 2 else 0.5 * (vals[n // 2 - 1] + vals[n // 2])


# ------------------------------------------------------------------------------------------------------------ the plan
@dataclass
class Spot:
    name: str = ""
    distance_mm: float = 0.0        # the spot's centre from the edge reference, into the sample (mm)
    bias_kV: float = 0.0            # the stage's bias for it
    target_cm2: float = 1e15
    spot_mm: Optional[float] = None     # its diameter, if not the aperture's image at the bias
    notes: str = ""
    species: str = ""               # its own beam, if not the plan's (a SIMS standard, say)
    mass_amu: Optional[float] = None    # and that beam's mass (for the park current)
    atoms_per_ion: Optional[int] = None     # atoms counted per ion of its beam, if not the plan's (2 for Cr2-)
    beam_keV: Optional[float] = None    # its ions' energy at 0 V, if not the plan's (another extraction voltage)
    expected_nA: Optional[float] = None     # the cup current expected on its peak (its time, until it is read)
    status: str = "pending"         # pending, active, done, skipped, aborted
    record_id: str = ""
    result: dict = field(default_factory=dict)
    passes: int = 0                 # times the beam was swept across it (the stage moved, beam on) before its dose

    @property
    def biased(self) -> bool:
        return abs(self.bias_kV) > 1e-3


DEFINITION = ("name", "distance_mm", "bias_kV", "target_cm2", "spot_mm", "notes", "species", "mass_amu",
              "atoms_per_ion", "beam_keV", "expected_nA")


@dataclass
class Plan:
    name: str = ""
    species: str = ""
    atoms_per_ion: int = 1
    charge_per_ion: int = 1
    aperture_mm: float = 1.4
    shape: str = "round"
    beam_energy_keV: float = 28.0       # the ions' energy with the stage at 0 V (keV per ion)
    edge_caliper_mm: Optional[float] = None
    edge_note: str = ""
    caliper_inwards: int = 1            # +1: the caliper reading grows as the stage goes in (down); -1: it shrinks
    drift_pct: float = 10.0
    recal_min: float = 20.0             # 0: never on time alone
    closing_check: bool = True
    dark_s: float = 30.0
    area_basis: str = "aperture"        # count the fluence per "aperture" area (M = 1), or on the lens "model"'s spot
    park_amu: Optional[float] = 27.5    # park the beam here (the magnet) while the stage moves; None: never
    mass_amu: float = 28.0              # the species' mass, for the park current
    mass_offset_A: float = 0.223        # the mass calibration's I_off (m = k (I + I_off)^2 / E)
    sample_w_mm: float = 10.0           # the sample's size, for the panel's drawing and the plan's checks
    sample_h_mm: float = 10.0           # (height: from the edge reference, its bottom edge, to its top edge)
    beam_x_mm: Optional[float] = None   # where the beam crosses the sample, from its left edge (None: the middle)
    reach_mm: Optional[float] = None    # how far up the sample (from its bottom edge) the stage can bring the beam
    count_by: str = "meter"             # "meter": the stage current; "time": time x the cup's current (see above)
    spots: List[Spot] = field(default_factory=list)

    @property
    def timed(self) -> bool:
        return self.count_by == "time"

    def atoms(self, spot: Spot) -> int:
        return int(spot.atoms_per_ion or self.atoms_per_ion)

    def ion_keV(self, spot: Spot) -> float:
        """The spot's ions' energy with the stage at 0 V."""
        return float(spot.beam_keV or self.beam_energy_keV)

    def area_cm2(self, spot: Spot) -> float:
        """The area the fluence is counted on."""
        d = float(self.aperture_mm) * self.count_m(spot) / 10.0
        return d * d if self.shape == "square" else math.pi * d * d / 4.0

    def seconds(self, spot: Spot, I_A) -> Optional[float]:
        """The beam time the spot's target takes at a beam current of I_A (None if that isn't known)."""
        if not I_A or I_A <= 0:
            return None
        return spot.target_cm2 * self.area_cm2(spot) * self.charge_per_ion * E_CHARGE / (self.atoms(spot) * I_A)

    def caliper(self, spot: Spot) -> Optional[float]:
        if self.edge_caliper_mm is None:
            return None
        return self.edge_caliper_mm + self.caliper_inwards * spot.distance_mm

    def model_m(self, spot: Spot) -> float:
        """The spot's size on the sample over the aperture's: its own diameter if given, else the lens model's."""
        if spot.spot_mm:
            return float(spot.spot_mm) / float(self.aperture_mm)
        return magnification(spot.bias_kV, self.ion_keV(spot), self.charge_per_ion)

    def count_m(self, spot: Spot) -> float:
        """The size the fluence is counted on, over the aperture's: 1 (the aperture's area) unless the plan counts
        on the lens model's spot or the spot's own diameter is given."""
        if spot.spot_mm or self.area_basis == "model":
            return self.model_m(spot)
        return 1.0

    def spot_mm(self, spot: Spot) -> float:
        """The spot's expected diameter on the sample."""
        return float(self.aperture_mm) * self.model_m(spot)

    def footprint_mm(self, spot: Spot) -> float:
        """The diameter to keep clear for it: never less than the aperture's (the model may be wrong)."""
        return float(self.aperture_mm) * max(1.0, self.model_m(spot))

    def energy_keV(self, spot: Spot) -> float:
        return self.ion_keV(spot) + self.charge_per_ion * spot.bias_kV

    def spec(self, spot: Spot) -> dict:
        return asdict(DoseSpec(spot=spot.name, species=spot.species or self.species, atoms_per_ion=self.atoms(spot),
                               charge_per_ion=self.charge_per_ion, aperture_mm=self.aperture_mm,
                               magnification=self.count_m(spot), shape=self.shape, target_cm2=spot.target_cm2,
                               bias_kV=spot.bias_kV, notes=spot.notes))

    def definition(self) -> dict:
        d = asdict(self)
        d["spots"] = [{k: s[k] for k in DEFINITION} for s in d["spots"]]
        return d

    @staticmethod
    def from_saved(d: dict) -> "Plan":
        """A plan as kept in dose_plan.json (progress and all)."""
        names = {f.name for f in fields(Plan)} - {"spots"}
        p = Plan(**{k: v for k, v in d.items() if k in names})
        sf = {f.name for f in fields(Spot)}
        p.spots = [Spot(**{k: v for k, v in s.items() if k in sf}) for s in d.get("spots") or []]
        return p


def _num(d, key, default, lo, hi, what, allow_none=False):
    v = d.get(key, default)
    if v is None or (isinstance(v, str) and not v.strip()):
        if allow_none:
            return None
        raise PlanError(f"{what} is missing")
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise PlanError(f"{what} must be a number, not {v!r}") from None
    if not math.isfinite(v) or v < lo or v > hi:
        raise PlanError(f"{what} must be {lo:g} to {hi:g} (not {v:g})")
    return v


def check_plan(value, old: Optional[Plan] = None):
    """(Plan, warnings) for a plan sent by the panel; PlanError if it can't be used. The progress of the spots of
    the same name in old is kept (unless value has reset_progress)."""
    if not isinstance(value, dict):
        raise PlanError("the plan must be an object {name, species, spots: [...], ...}")
    p = Plan(name=str(value.get("name") or "").strip()[:80], species=str(value.get("species") or "").strip()[:40])
    if not p.name:
        raise PlanError("give the plan a name")
    p.atoms_per_ion = int(_num(value, "atoms_per_ion", 1, 1, 50, "atoms per ion"))
    p.charge_per_ion = int(_num(value, "charge_per_ion", 1, 1, 5, "charge per ion"))
    p.aperture_mm = _num(value, "aperture_mm", 1.4, 0.01, 100.0, "the aperture")
    p.shape = "square" if value.get("shape") == "square" else "round"
    p.beam_energy_keV = _num(value, "beam_energy_keV", 28.0, 0.1, 500.0, "the beam's energy at 0 V")
    p.edge_caliper_mm = _num(value, "edge_caliper_mm", None, -1000.0, 1000.0, "the edge's caliper reading",
                             allow_none=True)
    p.edge_note = str(value.get("edge_note") or "")[:120]
    p.caliper_inwards = -1 if str(value.get("caliper_inwards", 1)).strip() in ("-1", "-1.0", "False", "false") \
        else 1
    p.drift_pct = _num(value, "drift_pct", 10.0, 1.0, 100.0, "the drift allowed")
    p.recal_min = _num(value, "recal_min", 20.0, 0.0, 1440.0, "the time between measurements of k")
    p.closing_check = bool(value.get("closing_check", True))
    p.dark_s = _num(value, "dark_s", 30.0, 2.0, 300.0, "the dark measurement's length")
    p.area_basis = "model" if value.get("area_basis") == "model" else "aperture"
    p.park_amu = _num(value, "park_amu", 27.5, 0.5, 500.0, "the mass to park the beam at", allow_none=True)
    p.mass_amu = _num(value, "mass_amu", 28.0, 0.5, 500.0, "the species' mass")
    p.mass_offset_A = _num(value, "mass_offset_A", 0.223, -50.0, 50.0, "the mass calibration's offset")
    p.sample_w_mm = _num(value, "sample_w_mm", 10.0, 0.5, 300.0, "the sample's width")
    p.sample_h_mm = _num(value, "sample_h_mm", 10.0, 0.5, 300.0, "the sample's height")
    p.beam_x_mm = _num(value, "beam_x_mm", None, 0.0, p.sample_w_mm, "where the beam crosses the sample",
                       allow_none=True)
    p.reach_mm = _num(value, "reach_mm", None, 0.5, 500.0, "how far up the sample the stage reaches", allow_none=True)
    p.count_by = "time" if str(value.get("count_by") or "").strip() == "time" else "meter"
    if p.park_amu is not None and abs(p.park_amu - p.mass_amu) < 0.1:
        raise PlanError(f"parking at {p.park_amu:g} amu is on the {p.mass_amu:g} amu peak itself")
    spots = value.get("spots")
    if not isinstance(spots, list) or not spots:
        raise PlanError("the plan has no spots")
    if len(spots) > 100:
        raise PlanError("at most 100 spots")
    names = set()
    for k, d in enumerate(spots):
        if not isinstance(d, dict):
            raise PlanError(f"spot {k + 1} isn't described ({{name, distance_mm, bias_kV, target_cm2}})")
        name = str(d.get("name") or "").strip()[:40] or str(k + 1)
        if name in names:
            raise PlanError(f"two spots are called '{name}'")
        names.add(name)
        atoms = _num(d, "atoms_per_ion", None, 1, 50, f"spot {name}'s atoms per ion", allow_none=True)
        if atoms is not None and abs(atoms - round(atoms)) > 1e-9:
            raise PlanError(f"spot {name}'s atoms per ion must be a whole number (not {atoms:g})")
        s = Spot(name=name,
                 distance_mm=_num(d, "distance_mm", None, 0.0, 500.0, f"spot {name}'s distance from the edge"),
                 bias_kV=_num(d, "bias_kV", 0.0, -60.0, 60.0, f"spot {name}'s bias"),
                 target_cm2=_num(d, "target_cm2", None, 1e6, 1e21, f"spot {name}'s target fluence"),
                 spot_mm=_num(d, "spot_mm", None, 0.01, 100.0, f"spot {name}'s diameter", allow_none=True),
                 notes=str(d.get("notes") or "")[:200], species=str(d.get("species") or "").strip()[:40],
                 mass_amu=_num(d, "mass_amu", None, 0.5, 500.0, f"spot {name}'s mass", allow_none=True),
                 atoms_per_ion=None if atoms is None else int(round(atoms)),
                 beam_keV=_num(d, "beam_keV", None, 0.1, 500.0, f"spot {name}'s beam energy at 0 V", allow_none=True),
                 expected_nA=_num(d, "expected_nA", None, 1e-6, 1e6, f"spot {name}'s expected current (nA)",
                                  allow_none=True))
        try:
            p.model_m(s)
        except ValueError as e:
            raise PlanError(f"spot {name}: {e}") from None
        mass = s.mass_amu or p.mass_amu
        if p.park_amu is not None and abs(p.park_amu - mass) < 0.1:
            raise PlanError(f"spot {name}: parking at {p.park_amu:g} amu is on its {mass:g} amu peak itself")
        p.spots.append(s)
    if old is not None and not value.get("reset_progress"):
        before = {s.name: s for s in old.spots}
        for s in p.spots:
            o = before.get(s.name)
            if o is not None:
                s.status, s.record_id, s.result, s.passes = o.status, o.record_id, o.result, o.passes
    return p, plan_warnings(p)


BIAS_EDGE_MM = 5.0      # a biased spot nearer the bottom edge than this is distorted by the field at the stage's edge


def plan_warnings(p: Plan) -> list:
    """What looks wrong in a plan, though it can be used."""
    out = []
    if not p.species and any(not s.species for s in p.spots):
        out.append("no species given (it goes in each spot's record)")
    if p.edge_caliper_mm is None:
        out.append("no edge reference yet: the plan starts by finding it")
    if p.timed and p.park_amu is None:
        out.append("counted by time with no parking: nothing takes the beam off a spot at its end, so be there when "
                   "each is due (or set a mass to park at)")
    spots = p.spots
    for a, b in zip(spots, spots[1:]):
        if b.distance_mm > a.distance_mm:
            out.append(f"spot {b.name} is higher up the sample than spot {a.name} before it: taking the stage in to "
                       f"{b.name} sweeps the beam across {a.name}, done by then (put the spots highest first)")
    for k, a in enumerate(spots):
        da = p.footprint_mm(a)          # (the aperture's size at least: the lens model may be wrong)
        if a.distance_mm < da / 2 + 0.3:
            out.append(f"spot {a.name} ({da:.2f} mm across) is within {a.distance_mm:.2f} mm of the edge: part of "
                       f"the beam may miss the sample")
        if a.distance_mm + da / 2 > p.sample_h_mm - 0.3:
            out.append(f"spot {a.name} ({da:.2f} mm across, {a.distance_mm:.2f} mm from the edge) reaches past the "
                       f"top of the {p.sample_h_mm:g} mm sample")
        if p.reach_mm is not None and a.distance_mm > p.reach_mm:
            out.append(f"spot {a.name} is {a.distance_mm:.2f} mm up the sample, beyond the {p.reach_mm:g} mm the "
                       f"stage reaches")
        if a.biased and a.distance_mm < BIAS_EDGE_MM:
            out.append(f"spot {a.name} is biased and {a.distance_mm:.2f} mm from the bottom edge, where the stage's "
                       f"edge bends the field and distorts the spot (keep biased spots {BIAS_EDGE_MM:g} mm or more up)")
        for b in spots[k + 1:]:
            if abs(a.distance_mm - b.distance_mm) < 1e-6:
                continue                # (the same place: phases of one spot, one after the other)
            gap = abs(a.distance_mm - b.distance_mm) - (da + p.footprint_mm(b)) / 2
            if gap < 0.5:
                out.append(f"spots {a.name} and {b.name} are {abs(a.distance_mm - b.distance_mm):.2f} mm apart, "
                           f"centre to centre: " + ("they overlap" if gap < 0 else f"{gap:.2f} mm between them"))
    return out


# ------------------------------------------------------------------------------------------------------------ the runner
class PlanRunner:
    """The steps of the plan (see the module's docstring), driven by the service."""

    def __init__(self, recorder, path=None, clock=time.time, event=None, meta=None):
        """recorder: the stage meter's DoseRecorder. path: where the plan and its progress are kept (None: not
        kept). event(text, severity="INFO"): the service's event log. meta(): fields for the records from the
        service (r_shunt_ohm, offset_mV)."""
        self.rec = recorder
        self.path = path
        self.clock = clock
        self.event = event or (lambda text, severity="INFO": None)
        self.meta = meta or (lambda: {})
        self.plan: Optional[Plan] = None
        self.plan_warnings: list = []
        self.running = False
        self.step = "idle"
        self.step_t = None
        self.i: Optional[int] = None
        self.stage = "unknown"          # as the operator last said: retracted, moving, inserted, edge, unknown
        self.stage_at: Optional[int] = None     # the spot it was put at
        self.bias_kV: Optional[float] = None    # the bias as the operator last said (None: not said)
        self.bias_t: Optional[float] = None
        self.beam_parked = False
        self.cup = deque()              # (t, A) the cup's readings, last 30 s
        self.cup_in = None              # the PLC's "Faraday cup inserted" (None: not known)
        self.st = deque()               # (t, A) the stage meter's confirmed readings, last 2 min
        self.cup_ref = None             # {"I", "t"} the cup's steady reading in this step
        self.cal = None                 # {"t", "I_fc", "I_stage", "dark", "k"} the measurement of k in use
        self.cal_job = None             # {"t0", "I_fc", "vals"}: the stage's readings after it went in
        self.end = None                 # {"t", "I"} the stage just before it came out
        self.edge_full = None           # {"I", "t"} the cup's full reading, finding the edge
        self.dark = None                # {"A", "sd", "t", "bias", "how"} the dark current in use
        self.darks = []                 # the darks measured, newest last
        self.dark_waiting = False
        self.prompt = ""                # why k should be measured again ('' if it needn't)
        self.drift = None
        self.snooze_until = 0.0
        self.attention = ""             # something the operator should look at now
        self.notes = []                 # this spot's events, for its record
        self.cups = []                  # this spot's cup readings (A)
        self.mag = None                 # {"sp", "rb", "t"} the magnet's telemetry
        self.mag_hist = deque()         # (t, readback) over the last few seconds
        self.peak = None                # {"sp", "rb", "t"} the magnet when the operator confirmed the peak
        self.on_peak_since = None       # since when the magnet's readback has been on the peak's (None: it isn't)
        self.rate = None                # {"I", "t"} (counted by time) the cup's current the clock counts now
        self.last_cup = {}              # species -> {"I", "t"}: the cup's latest steady reading on that beam's peak
        self.auto = None                # (counted by time) the automatic park at the target: {"state", ...}
        self.load()

    # ------------------------------------------------------------------ the plan
    @property
    def spot(self) -> Optional[Spot]:
        if self.plan is None or self.i is None or not 0 <= self.i < len(self.plan.spots):
            return None
        return self.plan.spots[self.i]

    @property
    def mode(self) -> str:
        sp = self.spot
        return "" if sp is None else ("time" if self.plan.timed else "ratio" if sp.biased else "direct")

    @property
    def timed(self) -> bool:
        return self.plan is not None and self.plan.timed

    def set_plan(self, value, t=None) -> list:
        """Replace the plan (the progress of spots of the same name kept). Returns the warnings.

        While the plan runs, the spots still to do can be changed, added, taken out or reordered, and the spot under
        way can have its target and notes changed (a dose already counting takes the new target at once); its
        place, bias, size and beam can't change, nor can it be taken out (skip or abort it first)."""
        old = self.plan
        if self.running and isinstance(value, dict) and value.get("reset_progress"):
            raise PlanError("the plan is running: stop it before resetting its progress")
        p, warnings = check_plan(value, old)
        if old is not None and old.edge_caliper_mm is not None:
            if p.edge_caliper_mm is None and self.running:      # (the sample can't have changed: its edge stays)
                p.edge_caliper_mm = old.edge_caliper_mm
                warnings = plan_warnings(p)
            if p.edge_caliper_mm == old.edge_caliper_mm and not p.edge_note:
                p.edge_note = old.edge_note                     # (how it was found)
        cur = self.spot if self.running else None
        at = old.spots[self.stage_at].name if (old and self.stage_at is not None and self.stage_at < len(old.spots)) \
            else None
        if old is not None and p.count_by != old.count_by and self._dosing():
            raise PlanError("a dose is under way: how the plan counts (the stage meter or time) can't change until "
                            "it ends")
        if cur is not None:
            new = next((s for s in p.spots if s.name == cur.name), None)
            if new is None:
                raise PlanError(f"spot {cur.name} is under way: it can't be taken out of the plan (skip or abort it "
                                f"first)")
            same = (abs(new.distance_mm - cur.distance_mm) < 1e-9 and abs(new.bias_kV - cur.bias_kV) < 1e-9 and
                    new.spot_mm == cur.spot_mm and new.species == cur.species and new.mass_amu == cur.mass_amu and
                    new.atoms_per_ion == cur.atoms_per_ion and new.beam_keV == cur.beam_keV)
            if not same and self.step not in ("retract", "bias"):
                raise PlanError(f"spot {cur.name} is under way: its place, bias, size and beam can't change now "
                                f"(its target and notes can; or skip it and add it again changed)")
        for s in p.spots:
            if s.status == "active" and (cur is None or s.name != cur.name):
                s.status = "pending"
        changes = self._changes(old, p) if self.running else ""
        self.plan, self.plan_warnings = p, warnings
        if cur is not None:
            self.i = next(k for k, s in enumerate(p.spots) if s.name == cur.name)
            new = p.spots[self.i]
            if self.rec.active and new.record_id == self.rec.s.record_id and \
                    (new.target_cm2 != float(self.rec.s.spec.get("target_cm2") or 0) or
                     new.notes != (self.rec.s.spec.get("notes") or "")):
                self.rec.s.spec["target_cm2"] = new.target_cm2
                self.rec.s.spec["notes"] = new.notes
                self.rec.save()
        self.stage_at = next((k for k, s in enumerate(p.spots) if s.name == at), None) if at else None
        if self.running:
            self.event(f"Spot plan '{p.name}' changed while running: {changes or 'settings only'}")
        else:
            self.event(f"Spot plan '{p.name}' set: {len(p.spots)} spots, " +
                       (f"edge at caliper {p.edge_caliper_mm:.2f} mm" if p.edge_caliper_mm is not None
                        else "no edge yet"))
        self.save()
        return warnings

    @staticmethod
    def _changes(old, new) -> str:
        if old is None:
            return ""
        a = {s.name: s for s in old.spots}
        b = {s.name: s for s in new.spots}
        out = []
        added = [n for n in b if n not in a]
        gone = [n for n in a if n not in b]
        changed = [n for n in b if n in a and any(getattr(a[n], k) != getattr(b[n], k) for k in DEFINITION)]
        if added:
            out.append("added " + ", ".join(added))
        if gone:
            out.append("taken out " + ", ".join(gone))
        if changed:
            out.append("changed " + ", ".join(changed))
        if [n for n in b if n in a] != [n for n in a if n in b]:
            out.append("reordered")
        return "; ".join(out)

    def clear(self):
        if self.running:
            raise PlanError("the plan is running: stop it first")
        self.plan, self.plan_warnings, self.i = None, [], None
        self.save()

    # ------------------------------------------------------------------ inputs
    def on_stage_reading(self, t, I):
        """A newly confirmed stage meter reading (A; None if over range), first seen at t."""
        if I is None:
            return
        self.st.append((t, I))
        while self.st and self.st[0][0] < t - 120.0:
            self.st.popleft()
        if self.cal_job is not None and not self.cal_job.get("wait") and t >= self.cal_job["t0"] + CAL_SETTLE_S:
            self.cal_job["vals"].append(I)

    def on_cup(self, t, I=None, inserted=None):
        """The Faraday cup's reading (A, its size; None if not read now) and the PLC's flag (None: not known)."""
        if inserted is not None:
            self.cup_in = bool(inserted)
        if I is not None:
            self.cup.append((t, abs(I)))
        while self.cup and self.cup[0][0] < t - 30.0:
            self.cup.popleft()

    def on_magnet(self, t, sp=None, rb=None):
        """The analysing magnet's setpoint and readback (A)."""
        if sp is not None or rb is not None:
            old = self.mag or {}
            self.mag = {"sp": old.get("sp") if sp is None else float(sp),
                        "rb": old.get("rb") if rb is None else float(rb), "t": t}
            if rb is not None:
                self.mag_hist.append((t, float(rb)))
        while self.mag_hist and self.mag_hist[0][0] < t - 5.0:
            self.mag_hist.popleft()

    def magnet_rb(self, t) -> Optional[float]:
        """The magnet's readback now: its median over the last MAGNET_MEDIAN_S (None: not being read)."""
        if not self.magnet_fresh(t):
            return None
        return _median([rb for tt, rb in self.mag_hist if tt >= t - MAGNET_MEDIAN_S]) or \
            (self.mag or {}).get("rb")

    def magnet_fresh(self, t):
        return self.mag is not None and t - self.mag["t"] < MAGNET_FRESH_S

    def park_current(self) -> Optional[float]:
        """The magnet's current for park_amu, from the peak's setpoint (None: no parking)."""
        p = self.plan
        if p is None or not p.park_amu or not self.peak or self.peak.get("sp") is None:
            return None
        off = p.mass_offset_A
        sp = self.spot
        mass = (sp.mass_amu if sp is not None and sp.mass_amu else None) or p.mass_amu
        return (self.peak["sp"] + off) * math.sqrt(p.park_amu / mass) - off

    def at_peak(self, t) -> Optional[bool]:
        """The magnet's readback back on the peak's (None: the magnet isn't being read)."""
        rb = self.magnet_rb(t)
        if rb is None or not self.peak or self.peak.get("rb") is None:
            return None
        return abs(rb - self.peak["rb"]) <= MAGNET_TOL_A

    def cup_now(self, t):
        if self.cup and t - self.cup[-1][0] < CUP_FRESH_S:
            return self.cup[-1][1]
        return None

    def _cup_since(self, t):
        """The cup's readings count from the step's start, and, in the steps that follow this spot's peak, from the
        magnet's arrival on the peak where it is read: none while it is off the peak (on its way back from parking)."""
        if self.step not in ("insert", "recal_insert", "close_fc"):
            return self.step_t
        at = self.at_peak(t)
        if at is False:
            return t
        if at and self.on_peak_since is not None:
            return max(self.step_t or self.on_peak_since, self.on_peak_since)
        return self.step_t

    def min_cup(self) -> float:
        """A cup reading below this is no beam (a plan counted by time goes down to a few pA)."""
        return TIMED_MIN_CUP_A if self.timed else MIN_CUP_A

    def cup_steady(self, t, since=None):
        """The cup's mean over the last CUP_S if it is a beam and steady (and all of it after since), else None.
        Steady means not moving, not quiet: a sputter source's beam jitters by a few percent from reading to reading,
        which the mean averages out; a stage cutting into the beam, or a magnet still slewing, moves it. Counted by
        time, the mean is the dose's rate: over TIMED_CUP_S, to TIMED_SEM_FRAC and TIMED_TREND_FRAC."""
        window, sem, drift, need = ((TIMED_CUP_S, TIMED_SEM_FRAC, TIMED_TREND_FRAC, 10) if self.timed else
                                    (CUP_S, SEM_FRAC, TREND_FRAC, 6))
        t0 = t - window
        if since is not None and since > t0:
            return None
        pts = [(tt, I) for tt, I in self.cup if tt >= t0]
        if len(pts) < need or t - self.cup[-1][0] > CUP_FRESH_S:
            return None
        vals = [I for _, I in pts]
        n = len(vals)
        mean = sum(vals) / n
        if mean < self.min_cup():
            return None
        sd = (sum((v - mean) ** 2 for v in vals) / (n - 1)) ** 0.5
        first = [I for tt, I in pts if tt < t0 + window / 2]
        second = [I for tt, I in pts if tt >= t0 + window / 2]
        if len(first) < 3 or len(second) < 3:
            return None
        trend = abs(sum(second) / len(second) - sum(first) / len(first))
        return mean if (sd / n ** 0.5 <= sem * mean and trend <= drift * mean) else None

    def cup_mean(self, t, since=None):
        """{"I", "sem", "n", "s"}: the cup's mean over the last TIMED_CUP_S (or since the step began, its first
        CUP_MEAN_SETTLE_S left out), steady or not; None if it isn't a beam or there are too few readings. For a beam
        too noisy ever to pass as steady."""
        t0 = t - TIMED_CUP_S
        if since is not None:
            t0 = max(t0, since + CUP_MEAN_SETTLE_S)
        pts = [(tt, I) for tt, I in self.cup if tt >= t0]
        if len(pts) < 5 or t - self.cup[-1][0] > CUP_FRESH_S or pts[-1][0] - pts[0][0] < 3.0:
            return None
        vals = [I for _, I in pts]
        n = len(vals)
        mean = sum(vals) / n
        if mean < self.min_cup():
            return None
        sd = (sum((v - mean) ** 2 for v in vals) / (n - 1)) ** 0.5
        return {"I": mean, "sem": sd / n ** 0.5, "n": n, "s": pts[-1][0] - pts[0][0]}

    def stage_median(self, t0, t1):
        vals = [I for tt, I in self.st if t0 <= tt <= t1]
        return _median(vals), len(vals)

    def stage_slope(self, t, since=None):
        """The stage reading's drift (A per minute) over the last SLOPE_S, or since `since` (the bias set) if that is
        later: a straight line through it. None until there are 30 s of readings."""
        t0 = t - SLOPE_S if since is None else max(t - SLOPE_S, since + 2.0)
        pts = [(tt, I) for tt, I in self.st if tt >= t0]
        if len(pts) < 8 or pts[-1][0] - pts[0][0] < 0.5 * SLOPE_S:
            return None
        n = len(pts)
        mt = sum(p[0] for p in pts) / n
        mi = sum(p[1] for p in pts) / n
        sxx = sum((p[0] - mt) ** 2 for p in pts)
        return 60.0 * sum((p[0] - mt) * (p[1] - mi) for p in pts) / sxx if sxx > 0 else None

    def dark_A(self) -> float:
        return float(self.dark["A"]) if self.dark else 0.0

    # ------------------------------------------------------------------ steps
    def _goto(self, step, t):
        """Enter a step (one with nothing to do is passed over)."""
        sp = self.spot
        if step == "retract" and self.stage == "retracted":
            step = "bias"
        if step == "bias" and sp is not None and self.bias_kV is not None and abs(self.bias_kV - sp.bias_kV) < 0.005:
            step = "peak"
        if step == "dark" and sp is not None and self.timed:
            self.dark = {"A": 0.0, "sd": None, "t": t, "bias": sp.bias_kV, "how": "counted by time: none needed"}
            step = "insert"
        if step == "dark" and sp is not None and not sp.biased:
            self.dark = {"A": 0.0, "sd": None, "t": t, "bias": 0.0, "how": "unbiased: none subtracted"}
            step = "insert"
        self.step, self.step_t = step, t
        if step in ("insert", "recal_insert", "close_fc", "edge_full"):
            self.cup_ref = None
        self.save()

    def _begin_spot(self, k, t):
        self.i = k
        self.spot.status = "active"
        self.notes, self.cups = [], []
        self.cal = self.cal_job = self.end = self.rate = self.auto = None
        self.prompt, self.drift, self.attention = "", None, ""
        self._goto("retract", t)

    def _next(self, t):
        for k, s in enumerate(self.plan.spots):
            if s.status in ("pending", "active"):
                return self._begin_spot(k, t)
        self.i = None
        self.event(f"Spot plan '{self.plan.name}': every spot done")
        self._goto("done", t)

    def _sweep(self, top: Spot):
        """The beam swept from the edge up to the spot top, or back, with the beam on: each spot below crossed."""
        if self.beam_parked or top is None:
            return
        for s in self.plan.spots:
            if s.distance_mm < top.distance_mm:
                s.passes += 1
                if s.status == "done":
                    self.attention = (f"the beam swept across spot {s.name}, already done, as the stage moved "
                                      f"(it is below spot {top.name})")

    def _note(self, text, t=None, event=True, severity="INFO"):
        self.notes.append(text)
        if event:
            sp = self.spot
            self.event(f"Spot plan '{self.plan.name}'" + (f", spot {sp.name}" if sp else "") + f": {text}",
                       severity)

    def start(self, t=None):
        t = self.clock() if t is None else t
        if self.plan is None:
            raise PlanError("there is no plan: make one first (Plan...)")
        if self.running:
            raise PlanError("the plan is running already")
        if self.rec.active:
            raise PlanError("a dose is being recorded: stop it first")
        todo = [s for s in self.plan.spots if s.status in ("pending", "active")]
        if not todo:
            raise PlanError("every spot of the plan is done or skipped (Plan... > Reset progress to go again)")
        self.running = True
        self.event(f"Spot plan '{self.plan.name}' started: {len(todo)} of {len(self.plan.spots)} spots to do")
        if self.plan.edge_caliper_mm is None:
            self.edge_full = None
            self._goto("edge_full", t)
        else:
            self._next(t)
        return f"plan '{self.plan.name}' started"

    def stop(self, t=None, why="stopped by the operator"):
        """Stop the plan (a dose under way is aborted, and logged). Its progress is kept."""
        t = self.clock() if t is None else t
        if not self.running:
            raise PlanError("the plan isn't running")
        sp = self.spot
        if self.rec.active and sp is not None and sp.record_id == self.rec.s.record_id:
            self._stop_dose(t, "aborted", note=f"plan {why}", now=True)
            sp.status = "aborted"
        elif sp is not None and sp.status == "active":
            sp.status = "pending"
        self.running, self.cal_job, self.auto = False, None, None
        self.event(f"Spot plan '{self.plan.name}' {why}")
        self._goto("idle", t)
        return "plan stopped"

    def _stop_dose(self, t, status, note=None, closing=None, now=False):
        sp, p = self.spot, self.plan
        meta = dict(self.meta())
        cal = p.caliper(sp)
        meta.update({"source": "plan", "plan": p.name, "mode": self.mode, "distance_mm": f"{sp.distance_mm:.3f}",
                     "caliper_mm": "" if cal is None else f"{cal:.3f}", "passes": sp.passes,
                     "fc_nA": "; ".join(f"{I * 1e9:.4g}" for I in self.cups),
                     "closing_check_pct": "" if closing is None else f"{closing:+.2f}"})
        if p.count_m(sp) == 1.0 and not sp.spot_mm and sp.biased:
            self.rec.s.notes.append(f"counted per aperture area (M = 1); the lens model's M is {p.model_m(sp):.3f}: "
                                    f"the fluence on the spot is the one counted / M^2")
        if self.rec.s.timed:
            self.rec.s.notes.append("counted by time: the beam time x the cup's current read before (fc_nA), not on "
                                    "the stage meter")
        for n in self.notes:
            self.rec.s.notes.append(n)
        ks = [g["k"] for g in self.rec.s.gsegs if g.get("k") is not None]
        sp.result = dict(sp.result, closing_check_pct=closing, cups_nA=[round(I * 1e9, 4) for I in self.cups],
                         k=[] if self.rec.s.timed else [round(k, 5) for k in ks],
                         rates_nA=[round(k * 1e9, 4) for k in ks] if self.rec.s.timed else [])
        return self.rec.stop(status, t, note=note, meta=meta, now=now)

    def on_record(self, rec: dict):
        """A dose's record has been written: the plan's spot of that record keeps its results."""
        if self.plan is None:
            return
        for s in self.plan.spots:
            if s.record_id and s.record_id == rec.get("record_id"):
                s.result = dict(s.result, fluence_cm2=rec.get("fluence_cm2"), charge_uC=rec.get("charge_uC"),
                                status=rec.get("status"), low_cm2=rec.get("fluence_low_cm2"),
                                high_cm2=rec.get("fluence_high_cm2"), beam_s=rec.get("beam_s"),
                                end=rec.get("end"))
                self.save()

    # ------------------------------------------------------------------ the operator's actions
    def act(self, action, value=None, step=None, t=None) -> str:
        """An operator's press: returns what was done, raises PlanError if it can't be."""
        t = self.clock() if t is None else t
        if action == "start":
            return self.start(t)
        if action == "stage":                   # (no plan running: say where the stage is)
            if self.running:
                raise PlanError("the plan is running: its steps say where the stage is")
            if value not in ("retracted", "inserted"):
                raise PlanError("the stage is 'retracted' or 'inserted'")
            self.stage, self.stage_at = value, None
            self.save()
            return f"stage {value}"
        if not self.running:
            raise PlanError("the plan isn't running")
        if step is not None and step != self.step:
            raise PlanError("that was for an earlier step (the panel was behind): look again and press again")
        if action == "stop_plan":
            return self.stop(t)
        if action in ("park", "unpark"):
            before, self.attention = self.attention, ""
            try:
                return self._park(t) if action == "park" else self._unpark(t)
            except PlanError:
                self.attention = before
                raise
        sp = self.spot
        if action == "skip_spot":
            if sp is None:
                raise PlanError("no spot to skip")
            if self.rec.active and sp.record_id == self.rec.s.record_id:
                raise PlanError("its dose has begun: abort the spot instead")
            sp.status = "skipped"
            self._note("skipped")
            self._next(t)
            return f"spot {sp.name} skipped"
        if action == "abort_spot":
            if sp is None:
                raise PlanError("no spot")
            if self.rec.active and sp.record_id == self.rec.s.record_id:
                self._stop_dose(t, "aborted", note="aborted from the plan")
            sp.status = "aborted"
            self._note("aborted", severity="WARNING")
            self.cal_job, self.prompt = None, ""
            if self.stage in ("inserted", "moving"):
                self.stage = "inserted"
            self._next(t)
            return f"spot {sp.name} aborted"
        handler = getattr(self, f"_act_{self.step}", None)
        if handler is None:
            raise PlanError(f"nothing to press in this step ({self.step})")
        before, self.attention = self.attention, ""        # (seen: a press clears it, unless the press says more)
        try:
            return handler(action, value, t)
        except PlanError:
            self.attention = before
            raise

    def _dosing(self) -> bool:
        sp = self.spot
        return sp is not None and self.rec.active and sp.record_id == self.rec.s.record_id

    def _park(self, t):
        """The beam parked (the panel sets the magnet for park_amu): a dose on the spot pauses."""
        I_park = self.park_current()
        if I_park is None:
            raise PlanError("no peak taken from the magnet (or parking off in the plan): park the beam by hand")
        if self.beam_parked:
            raise PlanError("the beam is parked already")
        sp = self.spot
        if self._dosing() and self.stage == "inserted" and self.rec.s.state == "running":
            if not self.timed:
                self._coming_out(t)             # (the stage's reading just before: for k on the way out)
            self.stage = "inserted"
            self.rec.pause(t, now=self.timed)   # (counted by time: the clock stops at the press, no meter lag)
        if self.step in ("insert", "recal_insert") and self.cup_ref is not None:
            self.cup_ref = dict(self.cup_ref, frozen=True)
        self.beam_parked = True
        self.auto = None
        self._note(f"beam parked: magnet {I_park:.3f} A ({self.plan.park_amu:g} amu)", event=False)
        if self.step == "recal_retract":
            self._goto("recal_out", t)
        elif self.step == "target":
            if self.plan.closing_check:
                self._goto("close_out", t)
            else:
                self._stop_dose(t, "complete", note="beam parked at the target")
                sp.status = "done"
                self._note("target reached, beam parked: done")
                self._next(t)
        else:
            self.save()
        return f"beam parked ({I_park:.3f} A)"

    def _unpark(self, t):
        """The beam back on the peak (the panel sets the peak's setpoint again)."""
        if not self.beam_parked:
            raise PlanError("the beam isn't parked")
        self.beam_parked = False
        if self._dosing() and self.stage == "inserted":
            if self.rec.s.state == "paused" or self.rec.pending is not None:
                self.rec.resume(t)
            if self.cal_job is not None:
                self.cal_job.update(wait=True, t_wait=t, vals=[])
        self._note("beam back on the peak" + (f" (magnet {self.peak['sp']:.3f} A)" if self.peak else ""),
                   event=False)
        self.save()
        return "back to the peak"

    def _bad(self, action):
        raise PlanError(f"'{action}' isn't an action of this step ({self.step})")

    def _act_edge_full(self, action, value, t):
        if action != "edge_full":
            self._bad(action)
        if self.cup_ref is None:
            raise PlanError("the cup's reading isn't steady yet")
        self.edge_full = dict(self.cup_ref)
        self.stage, self.stage_at = "retracted", None
        self._goto("edge_find", t)
        return f"full reading {fmt_A(self.edge_full['I'])}"

    def _act_edge_find(self, action, value, t):
        if action == "back":
            self._goto("edge_full", t)
            return "back"
        if action != "edge":
            self._bad(action)
        try:
            c = float(value)
        except (TypeError, ValueError):
            raise PlanError("type the caliper reading (mm)") from None
        if not math.isfinite(c) or abs(c) > 1000:
            raise PlanError("the caliper reading must be a number of mm")
        now = self.cup_now(t)
        full = self.edge_full["I"] if self.edge_full else None
        share = f", the cup at {100 * now / full:.0f} % of its full {fmt_A(full)}" if (now and full) else ""
        self.plan.edge_caliper_mm = c
        self.plan.edge_note = f"found {time.strftime('%Y-%m-%d %H:%M', time.localtime(t))}{share}"
        self.plan_warnings = plan_warnings(self.plan)
        self.stage, self.stage_at = "edge", None
        self.event(f"Spot plan '{self.plan.name}': edge reference at caliper {c:.2f} mm{share}")
        self._next(t)
        return f"edge at {c:.2f} mm"

    def _act_retract(self, action, value, t):
        if action != "retracted":
            self._bad(action)
        self._retracted(t)
        self._goto("bias", t)
        return "stage retracted"

    def _retracted(self, t):
        if self.stage in ("inserted", "moving") and self.stage_at is not None:
            self._sweep(self.plan.spots[self.stage_at])
        self.stage, self.stage_at = "retracted", None

    def _act_bias(self, action, value, t):
        if action == "back":
            self.stage = "unknown"
            self._goto("retract", t)
            return "back"
        if action != "bias_set":
            self._bad(action)
        changed = self.bias_kV is None or abs(self.bias_kV - self.spot.bias_kV) > 0.005
        self.bias_kV = self.spot.bias_kV
        if changed:
            self.bias_t = t
        self._note(f"stage bias {fmt_kV(self.bias_kV)}")
        self._goto("peak", t)
        return f"bias {fmt_kV(self.bias_kV)}"

    def _act_peak(self, action, value, t):
        if action == "back":
            self.bias_kV = None
            self._goto("bias", t)
            return "back"
        if action != "on_peak":
            self._bad(action)
        self.beam_parked = False
        now = self.cup_now(t)
        if self.magnet_fresh(t) and self.mag.get("sp") is not None:
            self.peak = dict(self.mag, rb=self.magnet_rb(t), t=t)
        else:
            self.peak = None
            if self.plan.park_amu:
                self.attention = "the magnet isn't being read: parking is off for this spot (park by hand)"
        mag = f", magnet {self.peak['sp']:.3f} A (read {self.peak['rb']:.3f} A)" if self.peak else ""
        self._note(f"magnet on the {self.spot.species or self.plan.species or 'beam'} peak" +
                   (f", cup {fmt_A(now)}" if now else "") + mag,
                   event=False)
        self._goto("dark", t)
        return "on the peak"

    def _act_dark(self, action, value, t):
        sp = self.spot
        if action == "back":
            self._goto("peak", t)
            return "back"
        if action == "measure_dark":
            if self.rec.dark_job is not None:
                raise PlanError("measuring already")
            self.rec.measure_dark(self.plan.dark_s, t)
            self.dark_waiting = True
            return f"measuring the dark current for {self.plan.dark_s:g} s"
        if action == "use_dark":
            last = self._reusable_dark(t)
            if last is None:
                raise PlanError(f"no dark measured at {fmt_kV(sp.bias_kV)} in the last hour")
            self.dark = dict(last, how=f"measured {hhmm(last['t'])}, used again")
            self._note(f"dark {fmt_A(last['A'])} (measured {hhmm(last['t'])}) used again", event=False)
            self._goto("insert", t)
            return "dark used again"
        if action == "scale_dark":
            src = self._scalable_dark(t)
            if src is None:
                raise PlanError("no dark measured at another bias in the last hour to scale")
            A = src["A"] * sp.bias_kV / src["bias"]
            self.dark = {"A": A, "sd": src.get("sd"), "t": t, "bias": sp.bias_kV,
                         "how": f"scaled from {fmt_A(src['A'])} at {fmt_kV(src['bias'])} (ohmic)"}
            self._note(f"dark {fmt_A(A)}, scaled from {fmt_A(src['A'])} at {fmt_kV(src['bias'])} "
                       f"(measured {hhmm(src['t'])}; the leakage taken as ohmic)", event=False)
            self._goto("insert", t)
            return "dark scaled"
        if action == "zero_dark":
            self.dark = {"A": 0.0, "sd": None, "t": t, "bias": sp.bias_kV, "how": "none subtracted (operator)"}
            self._note("no dark subtracted (the operator's choice)", severity="WARNING")
            self._goto("insert", t)
            return "no dark subtracted"
        self._bad(action)

    def _scalable_dark(self, t):
        """The latest dark measured at another bias of the same sign, within the hour (to scale: the leakage is
        ohmic to a few percent below about 20 kV, Josh's bench; above, it settles a few percent lower)."""
        sp = self.spot
        for d in reversed(self.darks):
            if d["bias"] * sp.bias_kV > 0 and abs(d["bias"] - sp.bias_kV) >= 0.005 and t - d["t"] < DARK_REUSE_S \
                    and d.get("how") == "measured":
                return d
        return None

    def _reusable_dark(self, t):
        sp = self.spot
        for d in reversed(self.darks):
            if abs(d["bias"] - sp.bias_kV) < 0.005 and t - d["t"] < DARK_REUSE_S:
                return d
        return None

    def _remember_cup(self, sp, I, t):
        """The cup's steady reading on the spot's beam: the time the spots of that beam take is worked out from it."""
        self.last_cup[sp.species or self.plan.species] = {"I": float(I), "t": t}

    def _use_cup_mean(self, t):
        """(Counted by time) the cup's mean taken as its reading, steady or not: a beam too noisy to pass as steady."""
        if not self.timed:
            raise PlanError("only a plan counted by time takes the cup's mean as it is")
        if self.cup_ref is not None:
            raise PlanError("the cup's reading is steady already")
        m = self.cup_mean(t, since=self._cup_since(t))
        if m is None:
            raise PlanError("not enough cup readings yet (or no beam)")
        self.cup_ref = {"I": m["I"], "t": t, "sem": m["sem"], "mean_of_s": m["s"]}
        self._note(f"the cup's mean over {m['s']:.0f} s taken as its reading: {fmt_A(m['I'])} ± "
                   f"{100 * m['sem'] / m['I']:.1f} % (not steady)", severity="WARNING")
        return m

    def _act_insert(self, action, value, t):
        sp, p = self.spot, self.plan
        if action == "back":
            self._goto("dark" if (sp.biased and not p.timed) else "peak", t)
            return "back"
        if action == "use_cup_mean":
            m = self._use_cup_mean(t)
            return f"the cup's mean {fmt_A(m['I'])} taken"
        if action != "inserted":
            self._bad(action)
        if p.timed and self.cup_ref is None:
            raise PlanError("no steady cup reading yet: the clock counts the cup's current")
        if sp.biased and self.cup_ref is None:
            raise PlanError("no steady cup reading yet: k can't be measured without it")
        self.stage, self.stage_at = "inserted", self.i
        self._sweep(sp)
        if self.cup_ref is not None:
            self.cups.append(self.cup_ref["I"])
            self._remember_cup(sp, self.cup_ref["I"], t)
        if p.timed:
            I = self.cup_ref["I"]
            self.rate = {"I": I, "t": self.cup_ref["t"]}
            self.rec.start(p.spec(sp), t, gain=I, timed=True)
            sp.record_id = self.rec.s.record_id
            self.cal = self.cal_job = None
            self._note(f"stage in at caliper {p.caliper(sp):.2f} mm, the clock started at the cup's {fmt_A(I)}: "
                       f"{fmt_hm(p.seconds(sp, I))} to the target")
            if self.beam_parked:
                self._unpark(t)
            self._goto("dose", t)
            return "dose started (counted by time)"
        self.rec.start(p.spec(sp), t, dark_A=self.dark_A(), dark_sd_A=(self.dark or {}).get("sd"),
                       gain=None if sp.biased else 1.0)
        sp.record_id = self.rec.s.record_id
        self.cal = None
        self.cal_job = {"t0": t, "I_fc": None if self.cup_ref is None else self.cup_ref["I"], "vals": [],
                        "first": True}
        cal = p.caliper(sp)
        self._note(f"stage in at caliper {cal:.2f} mm, dose started"
                   + (f", cup {fmt_A(self.cup_ref['I'])}" if self.cup_ref else "")
                   + (f", dark {fmt_A(self.dark_A())}" if sp.biased else ""))
        if self.beam_parked:
            self._unpark(t)
        self._goto("dose", t)
        return "dose started"

    def _act_dose(self, action, value, t):
        sp = self.spot
        if action == "recalibrate":
            if self.timed:
                if self.beam_parked:
                    raise PlanError("the beam is parked: back to the peak first, or retract and read the cup")
                self._goto("recal_retract", t)
                return "measuring the cup again"
            if not sp.biased:
                raise PlanError("an unbiased spot is counted on the stage current itself: no k to measure")
            if self.cal_job is not None:
                raise PlanError("k is being measured now")
            self._goto("recal_retract", t)
            return "recalibrating"
        if action == "snooze":
            self.snooze_until = t + SNOOZE_S
            self.prompt = ""
            return "asked again in 5 min if still due"
        self._bad(action)

    def _act_recal_retract(self, action, value, t):
        if action == "cancel":
            self._goto("dose", t)
            return "carrying on"
        if action != "retracting":
            self._bad(action)
        self._coming_out(t)
        self.rec.pause(t, now=self.timed)
        self._goto("recal_out", t)
        return "dose pausing"

    def _coming_out(self, t):
        m, n = self.stage_median(t - END_S, t)
        self.end = {"t": t, "I": m, "n": n}
        self.stage = "moving"

    def _act_recal_out(self, action, value, t):
        if action != "retracted":
            self._bad(action)
        self._retracted(t)
        if self.beam_parked:
            self._unpark(t)
        self._goto("recal_insert", t)
        return "stage retracted"

    def _act_recal_insert(self, action, value, t):
        sp = self.spot
        if action == "use_cup_mean":
            m = self._use_cup_mean(t)
            return f"the cup's mean {fmt_A(m['I'])} taken"
        if action != "inserted":
            self._bad(action)
        if self.cup_ref is None:
            raise PlanError("no steady cup reading yet")
        I_fc = self.cup_ref["I"]
        self.cups.append(I_fc)
        self._remember_cup(sp, I_fc, t)
        if self.timed:
            old = self.rate["I"] if self.rate else None
            self.rec.end_gain(I_fc, {"I_fc_nA": I_fc * 1e9})       # (the stretch before: its rate going out)
            self.rec.set_gain(I_fc, t, {"I_fc_nA": I_fc * 1e9})    # (a new stretch at the new rate)
            self.rate = {"I": I_fc, "t": self.cup_ref["t"]}
            self.stage, self.stage_at = "inserted", self.i
            self._sweep(sp)
            self.rec.resume(t)
            if self.beam_parked:
                self._unpark(t)
            self.prompt = ""
            self._note(f"stage back in: cup {fmt_A(I_fc)}" +
                       (f" (was {fmt_A(old)}, {100 * (I_fc / old - 1):+.1f} %)" if old else "") +
                       ": the clock carries on at it")
            self._goto("dose", t)
            return "back in: the clock carries on"
        k_end = self._k(I_fc, self.end)
        if k_end is not None:
            self.rec.end_gain(k_end, {"I_fc_nA": I_fc * 1e9, "I_stage_nA": self.end["I"] * 1e9})
        self.stage, self.stage_at = "inserted", self.i
        self._sweep(sp)
        self.rec.pend_gain(t)
        self.rec.resume(t)
        self.cal_job = {"t0": t, "I_fc": I_fc, "vals": [], "first": False}
        if self.beam_parked:
            self._unpark(t)
        self.prompt, self.drift = "", None
        old = self.cal["k"] if self.cal else None
        self._note(f"stage back in: cup {fmt_A(I_fc)}" + (f", k on the way out {k_end:.4f}" if k_end else "") +
                   (f" (was {old:.4f})" if old else ""))
        self._goto("dose", t)
        return "back in: measuring k"

    def _k(self, I_fc, end):
        if not end or end.get("I") is None:
            return None
        net = end["I"] - self.dark_A()
        return I_fc / net if net > 0.02 * I_fc else None

    def _act_target(self, action, value, t):
        sp = self.spot
        if action == "retracting":
            if not self.plan.closing_check:
                raise PlanError("the plan has no closing check: park the beam")
            self._coming_out(t)
            self.rec.pause(t, now=self.timed)
            self.auto = None
            self._goto("close_out", t)
            return "dose pausing"
        if action == "parked":
            self.beam_parked = True
            self.auto = None
            self._stop_dose(t, "complete", note="beam parked at the target", now=self.timed)
            sp.status = "done"
            self._note("target reached, beam parked: done")
            self._next(t)
            return f"spot {sp.name} done"
        self._bad(action)

    def _act_close_out(self, action, value, t):
        if action == "skip_check":
            return self._act_close_fc(action, value, t)
        if action != "retracted":
            self._bad(action)
        self._retracted(t)
        if self.beam_parked:
            self._unpark(t)
        self._goto("close_fc", t)
        return "stage retracted"

    def _act_close_fc(self, action, value, t):
        if action == "use_cup_mean":
            m = self._use_cup_mean(t)
            self._close_spot(t, m["I"])
            return f"closed on the cup's mean {fmt_A(m['I'])}"
        if action != "skip_check":
            self._bad(action)
        self._close_spot(t, None)
        return "done without the closing check"

    def _close_spot(self, t, I_fc):
        sp = self.spot
        closing = None
        if I_fc is not None and self.timed:
            self.cups.append(I_fc)
            self._remember_cup(sp, I_fc, t)
            if self.rate and I_fc > 0:
                closing = 100.0 * (self.rate["I"] / I_fc - 1.0)     # (the rate counted against the cup at the end)
            self.rec.end_gain(I_fc, {"I_fc_nA": I_fc * 1e9})       # (brackets the last stretch)
        elif I_fc is not None:
            self.cups.append(I_fc)
            gain = self.cal["k"] if (sp.biased and self.cal) else 1.0
            net = None if self.end is None or self.end.get("I") is None else self.end["I"] - self.dark_A()
            if net is not None and I_fc > 0:
                closing = 100.0 * (gain * net / I_fc - 1.0)
                k_end = self._k(I_fc, self.end)
                if sp.biased and k_end is not None:
                    self.rec.end_gain(k_end, {"I_fc_nA": I_fc * 1e9, "I_stage_nA": self.end["I"] * 1e9})
        self._stop_dose(t, "complete", closing=closing, now=True,
                        note=None if I_fc is not None else "no closing cup reading")
        sp.status = "done"
        self._note("done" + (f": closing cup {fmt_A(I_fc)}, the count {closing:+.1f} % off it"
                             if closing is not None else " (no closing check)"),
                   severity="INFO" if closing is None or abs(closing) <= self.plan.drift_pct else "WARNING")
        self._next(t)

    def _act_done(self, action, value, t):
        if action != "finish":
            self._bad(action)
        self.running = False
        self._goto("idle", t)
        return "plan finished"

    def _act_interrupted(self, action, value, t):
        sp = self.spot
        if action != "still_there":
            self._bad(action)
        if not self.rec.active:
            raise PlanError("its dose is no longer there (see the log): abort the spot")
        self.stage, self.stage_at = "inserted", self.i
        if not self.beam_parked:                # (parked: Back to the peak carries on)
            self.rec.resume(t)
        if sp.biased and not self.timed:
            self.prompt = "the service restarted during the dose: measure k again"
        self._note("carried on after a restart")
        target_reached = self._fluence_reached(t)
        self._goto("target" if target_reached else "dose", t)
        return "carrying on"

    # ------------------------------------------------------------------ time passing
    def _fluence_reached(self, t):
        snap = self.rec.snapshot(t)
        return bool(snap.get("dose.target_reached"))

    def tick(self, t=None):
        """Every loop of the service."""
        t = self.clock() if t is None else t
        if not self.running:
            return
        at = self.at_peak(t)
        if at is False:
            self.on_peak_since = None
        elif at and self.on_peak_since is None:
            self.on_peak_since = t
        steady = self.cup_steady(t, since=self._cup_since(t)) if not self.beam_parked else None
        if self.step in ("insert", "recal_insert", "edge_full") and steady is not None:
            self.cup_ref = {"I": steady, "t": t}
        if self.step == "close_fc" and steady is not None:
            self._close_spot(t, steady)
            return
        if self.step == "dark" and self.dark_waiting and self.rec.dark_job is None:
            self.dark_waiting = False
            d = self.rec.dark_last or {}
            if d.get("dark_A") is None:
                self.attention = f"the dark measurement failed: {d.get('error') or 'no readings'}"
            else:
                sp = self.spot
                self.dark = {"A": d["dark_A"], "sd": d.get("sd_A"), "t": t, "bias": sp.bias_kV, "how": "measured"}
                self.darks = (self.darks + [dict(self.dark)])[-20:]
                settle = "" if self.bias_t is None else f", {(t - self.bias_t) / 60:.0f} min after the bias was set"
                self._note(f"dark {fmt_A(d['dark_A'])}" + (f" ± {fmt_A(d['sd_A'])}" if d.get("sd_A") else "") +
                           f" at {fmt_kV(sp.bias_kV)}{settle}")
                self._goto("insert", t)
        if self.cal_job is not None:
            self._calibrate(t)
        if self.step in ("dose", "recal_retract") and self.rec.active:
            if self._fluence_reached(t):
                self.prompt = ""
                self._note(f"target {self.spot.target_cm2:.3g} cm-2 reached")
                self._goto("target", t)
                if self.timed:
                    self._auto_park_begin(t)
                return
            self._watch(t)
        if self.timed and self.step == "target" and self.auto is None and self._dosing() and \
                self.rec.s.state == "running" and not self.beam_parked:
            self._auto_park_begin(t)            # (back from a restart at the target)
        a = self.auto
        if a is not None and a.get("state") == "sent" and t > a["t_sent"] + AUTO_REPLY_S:
            self.magnet_reply(a.get("id"), False, "no reply from the magnet's service", t)
        if self.step in ("dose", "recal_retract", "recal_out", "recal_insert", "target", "close_out", "close_fc") \
                and not self.rec.active:
            sp = self.spot                      # (its dose ended some other way)
            if sp is not None and sp.status == "active":
                sp.status = "aborted"
                self._note("its dose was ended outside the plan", severity="WARNING")
                if self.stage == "moving":
                    self.stage = "inserted"
                self._next(t)

    def _calibrate(self, t):
        job, sp = self.cal_job, self.spot
        if job.get("wait"):                     # (back from parking: the magnet must be on the peak again first)
            if self.beam_parked:
                return
            at = self.at_peak(t)
            if at is None:
                at = t >= job["t_wait"] + 2.0   # (the magnet isn't being read: give it 2 s)
            if not at:
                job["vals"] = []
                if t > job["t_wait"] + MAGNET_GIVE_UP_S:
                    rb = self.magnet_rb(t)
                    self.attention = (f"the magnet reads {rb:.3f} A, not back on the peak's {self.peak['rb']:.3f} A: "
                                      f"k waits for it (set the magnet to {self.peak['sp']:.3f} A)"
                                      if (rb is not None and self.peak) else
                                      "the magnet isn't back on the peak: k waits for it")
                return
            job.update(wait=False, t0=t + MAGNET_SETTLE_S - CAL_SETTLE_S, vals=[])
            return
        if t < job["t0"] + CAL_SETTLE_S + CAL_S:
            return
        if len(job["vals"]) < 3:
            if t > job["t0"] + CAL_GIVE_UP_S:
                self.attention = "the stage meter isn't being read: k can't be measured until it is"
            return
        med = _median(job["vals"])
        I_fc, dark = job["I_fc"], self.dark_A()
        self.cal_job = None
        self.attention = ""
        if not sp.biased:
            if I_fc:
                off = med / I_fc - 1.0
                sp.result = dict(sp.result, stage_vs_cup_pct=round(100 * off, 2))
                self._note(f"stage {fmt_A(med)} against the cup's {fmt_A(I_fc)} ({100 * off:+.1f} %)", event=False)
                if abs(off) > CHECK_FRAC:
                    self.attention = (f"the stage reads {fmt_A(med)}, {100 * off:+.0f} % off the cup's {fmt_A(I_fc)} "
                                      f"before it went in: is the stage at the spot, the bias off, the beam steady?")
            return
        net = med - dark
        if net <= 0.02 * I_fc:
            self.attention = (f"the stage reads {fmt_A(med)}, nothing above its dark ({fmt_A(dark)}): is it at the "
                              f"spot? is the beam on? (measuring k again)")
            self.cal_job = {"t0": t, "I_fc": I_fc, "vals": [], "first": job["first"]}
            return
        k = I_fc / net
        self.rec.set_gain(k, t, {"I_fc_nA": I_fc * 1e9, "I_stage_nA": med * 1e9, "dark_nA": dark * 1e9})
        self.cal = {"t": t, "I_fc": I_fc, "I_stage": med, "dark": dark, "k": k}
        self._note(f"k = {k:.4f} (cup {fmt_A(I_fc)}, stage {fmt_A(med)}, dark {fmt_A(dark)})")
        self.save()
        if not K_RANGE[0] <= k <= K_RANGE[1]:
            self.attention = (f"k = {k:.3f}: " + ("the stage reads less than the cup did: is the stage fully at the "
                                                  "spot, the whole beam on the sample?" if k > 1 else
                                                  "the stage reads over 20 times the cup: is the bias as planned?"))

    def _watch(self, t):
        """The stage current against its value when k was measured; and the time since. Counted by time: the time
        since the cup was read (recal_min)."""
        sp, cal, p = self.spot, self.cal, self.plan
        if p.timed:
            if not p.recal_min or self.rate is None or self.rec.s.state != "running" or t < self.snooze_until:
                return
            if t - self.rate["t"] > 60.0 * p.recal_min:
                self.prompt = f"{(t - self.rate['t']) / 60:.0f} min since the cup was read"
            return
        if not sp.biased or cal is None or self.cal_job is not None or self.rec.s.state != "running":
            return
        m, n = self.stage_median(max(t - DRIFT_S, cal["t"]), t)
        ref = cal["I_stage"] - cal["dark"]
        if n >= 5 and ref > 0:
            self.drift = (m - self.dark_A()) / ref - 1.0
        if t < self.snooze_until:
            return
        if self.drift is not None and abs(self.drift) * 100 > p.drift_pct:
            self.prompt = (f"the stage current (dark subtracted) has {'risen' if self.drift > 0 else 'fallen'} "
                           f"{100 * abs(self.drift):.0f} % since k was measured at {hhmm(cal['t'])}")
        elif p.recal_min and t - cal["t"] > 60.0 * p.recal_min:
            self.prompt = f"{(t - cal['t']) / 60:.0f} min since k was measured"
        elif not self.prompt.startswith("the service restarted"):
            self.prompt = ""

    # ------------------------------------------------------------------ the automatic park (counted by time)
    def _auto_park_begin(self, t):
        """A dose counted by time at its target: the beam is to be parked from here (the service sends the magnet's
        setpoint: magnet_request, magnet_sent, magnet_reply)."""
        I_park = self.park_current()
        if I_park is None:
            why = "parking is off in the plan" if not self.plan.park_amu else "no peak was taken from the magnet"
            self.auto = {"state": "none", "reason": why}
            self.attention = f"target reached: take the beam off the sample now ({why}, so it isn't parked by itself)"
            self._note(f"target reached, not parked by itself: {why}", severity="WARNING")
            return
        self.auto = {"state": "send", "amps": I_park, "t": t, "tries": 0, "id": None, "t_sent": None, "next_t": t,
                     "reason": ""}

    def magnet_request(self, t) -> Optional[float]:
        """The magnet's current the service is to send now for the automatic park (None: nothing to send)."""
        a = self.auto
        if a is None or a.get("state") != "send" or t < a.get("next_t", 0.0):
            return None
        return float(a["amps"])

    def magnet_sent(self, cmd_id, t):
        """The service has sent the setpoint (cmd_id: the command's id): the clock stops now, and runs on from now
        if the magnet refuses it."""
        a = self.auto
        if a is None or a.get("state") != "send":
            return
        a.update(state="sent", id=cmd_id, t_sent=t, tries=a["tries"] + 1)
        if self._dosing() and self.rec.s.state == "running":
            self.rec.pause(t, now=True)
        self.save()

    def magnet_reply(self, cmd_id, ok, reason, t):
        """The magnet's service's answer to the automatic park."""
        a = self.auto
        if a is None or a.get("state") != "sent" or a.get("id") != cmd_id:
            return
        if ok:
            self.auto = None
            self.beam_parked = True
            self.attention = ""
            text = f"beam parked by itself at {hms(a['t_sent'])} (magnet {a['amps']:.3f} A, {self.plan.park_amu:g} amu)"
            sp = self.spot
            if self.step == "target" and self._dosing():
                if self.plan.closing_check:
                    self._note(text + ": the closing cup reading next")
                    self._goto("close_out", t)
                else:
                    self._stop_dose(a["t_sent"], "complete", note="beam parked by itself at the target", now=True)
                    sp.status = "done"
                    self._note(text + ": done")
                    self._next(t)
            else:
                self._note(text)
                self.save()
            return
        if self._dosing() and self.rec.s.state == "paused":     # (the beam is still on the sample: counted)
            self.rec.resume(a["t_sent"])
        last = a["tries"] >= AUTO_TRIES
        a.update(state="failed" if last else "send", next_t=t + AUTO_RETRY_S, reason=str(reason or "refused"))
        if last:
            self.attention = (f"the beam couldn't be parked by itself ({a['reason']}): it is still on the sample, "
                              f"and counted - park it NOW")
        else:
            self.attention = f"the automatic park failed ({a['reason']}): trying again"
        self._note(f"automatic park, try {a['tries']} of {AUTO_TRIES}, failed: {a['reason']}",
                   severity="ERROR" if last else "WARNING")
        self.save()

    def time_basis(self, sp) -> tuple:
        """(A, how) the beam current a spot's time is worked out at: its beam's latest steady cup reading, else the
        current the plan expects for it; (None, '') if neither."""
        last = self.last_cup.get(sp.species or self.plan.species)
        if last:
            return last["I"], f"the cup at {hhmm(last['t'])}"
        if sp.expected_nA:
            return sp.expected_nA * 1e-9, "the plan's guess"
        return None, ""

    def spot_times(self, t) -> dict:
        """name -> {"s": the beam time it takes (or took), "left": what is left of it, "I": the current that is
        worked out at, "how"}; the spot under way from its dose."""
        p, out = self.plan, {}
        if p is None:
            return out
        for k, s in enumerate(p.spots):
            if s.status == "done":
                try:
                    took = float(s.result.get("beam_s"))
                except (TypeError, ValueError):
                    took = None
                out[s.name] = {"s": took, "left": 0.0, "I": None, "how": "taken"}
            elif s.status in ("skipped", "aborted"):
                out[s.name] = {"s": None, "left": None, "I": None, "how": ""}
            elif self.running and k == self.i and self._dosing():
                snap = self.rec.snapshot(t)
                left = snap.get("dose.eta_s")
                done_s = snap.get("dose.beam_s") or 0.0
                I = self.rate["I"] if (self.timed and self.rate) else snap.get("dose.rate_nA") and \
                    snap["dose.rate_nA"] * 1e-9
                if snap.get("dose.target_reached"):
                    left = 0.0
                out[s.name] = {"s": None if left is None else done_s + left, "left": left, "I": I or None,
                               "how": "the dose's rate", "done_s": done_s, "progress": snap.get("dose.progress")}
            else:
                I, how = self.time_basis(s)
                secs = p.seconds(s, I)
                out[s.name] = {"s": secs, "left": secs, "I": I, "how": how}
        return out

    # ------------------------------------------------------------------ what the panel shows
    def beam_at_mm(self) -> Optional[float]:
        """Where the beam meets the sample, from its edge (mm), as far as the operator's presses tell: the spot the
        stage was put at, 0 at the edge, None while the stage is retracted (the beam on the cup) or not known."""
        p = self.plan
        if p is None:
            return None
        if self.stage in ("inserted", "moving") and self.stage_at is not None and self.stage_at < len(p.spots):
            return p.spots[self.stage_at].distance_mm
        return 0.0 if self.stage == "edge" else None

    def beam_now(self, t):
        """The beam current inferred now (A): the stage's latest reading, dark subtracted, times k (counted by time:
        the cup's current the clock counts)."""
        if self.timed:
            return self.rate["I"] if (self.rate and self.spot is not None) else None
        if not self.st or t - self.st[-1][0] > 5.0 or self.spot is None:
            return None
        gain = self.cal["k"] if (self.spot.biased and self.cal) else (1.0 if not self.spot.biased else None)
        return None if gain is None else gain * (self.st[-1][1] - self.dark_A())

    def view(self, t) -> dict:
        """The step's title, its big figure, what to do, the live figures and the buttons."""
        p, sp = self.plan, self.spot
        v = {"title": "", "hero": "", "text": "", "values": [], "buttons": [], "input": None}
        if not self.running:
            return v
        B = v["buttons"]

        def button(action, label, tone=None, enabled=True, tip="", magnet=None):
            b = {"action": action, "label": label, "tone": tone, "enabled": bool(enabled), "tip": tip}
            if magnet is not None:
                b["magnet"] = round(float(magnet), 4)       # (the panel sets the magnet to this first)
            B.append(b)

        def value(label, text, tone=None):
            v["values"].append([label, text, tone])

        cup_now, step = self.cup_now(t), self.step
        I_park = self.park_current()
        peak_sp = self.peak["sp"] if (self.peak and self.peak.get("sp") is not None) else None

        def park_button(label="Park the beam", tone=None, tip=""):
            if I_park is not None and not self.beam_parked:
                button("park", f"{label} at {p.park_amu:g} amu", tone, tip=(tip + " " if tip else "") +
                       f"(the magnet to {I_park:.3f} A)", magnet=I_park)

        def unpark_button(label="Back to the peak", tone=None):
            if self.beam_parked and peak_sp is not None:
                button("unpark", label, tone, tip=f"The magnet to {peak_sp:.3f} A, the peak's setpoint", magnet=peak_sp)

        def magnet_value():
            rb = self.magnet_rb(t)
            if self.peak is None or rb is None:
                return
            if self.beam_parked and I_park is not None:
                value("Magnet", f"{rb:.3f} A (parked: {I_park:.3f})", "ok" if abs(rb - I_park) < 0.02 else "warn")
            elif self.beam_parked:
                value("Magnet", f"{rb:.3f} A (parked by hand)")
            else:
                value("Magnet", f"{rb:.3f} A (peak {self.peak['rb']:.3f})", "ok" if self.at_peak(t) else "warn")

        def in_label(base):
            """The insert button: with the beam parked it also sets the magnet back to the peak."""
            if self.beam_parked and peak_sp is not None:
                return base + ": back to the peak", peak_sp
            return base, None

        floor = self.min_cup()

        def cup_value(ref_needed):
            if self.beam_parked:
                if ref_needed and self.cup_ref is not None:
                    value("Cup", f"{fmt_A(self.cup_ref['I'])} steady, taken before parking", "ok")
                else:
                    value("Cup", f"{fmt_A(cup_now)} (the beam parked)" if cup_now is not None else "beam parked")
            elif self.cup_in is False and (cup_now is None or cup_now < floor):
                value("Cup", "OUT (the PLC says): insert it", "fault")
            elif cup_now is None:
                value("Cup", "not read (SMU)", "fault")
            elif ref_needed and self.cup_ref is not None:
                value("Cup", f"{fmt_A(self.cup_ref['I'])} " + ("(a mean, not steady)" if self.cup_ref.get("sem")
                                                              else "steady"), "ok")
            elif ref_needed:
                what = "the closing reading" if step == "close_fc" else "the rate"
                value("Cup", f"{fmt_A(cup_now)}: waiting for it to be steady" +
                      (f" (its mean over {TIMED_CUP_S:g} s is {what})" if self.timed else ""),
                      "warn" if cup_now < floor else None)
            else:
                value("Cup", fmt_A(cup_now), "warn" if cup_now < floor else None)

        def mean_button():
            """(Counted by time) take the cup's mean as it is, for a beam too noisy to pass as steady."""
            if self.timed and self.cup_ref is None and not self.beam_parked and self.step_t is not None and \
                    t - self.step_t > TIMED_CUP_S + CUP_MEAN_SETTLE_S:
                m = self.cup_mean(t, since=self._cup_since(t))
                if m is not None:
                    button("use_cup_mean", f"Use the mean: {fmt_A(m['I'])} ± {100 * m['sem'] / m['I']:.1f} %",
                           tip=f"The cup's mean over the last {m['s']:.0f} s, taken as its reading though it isn't "
                               f"steady (a noisy beam): it goes in the record")

        def time_value(I, label="Time", how=""):
            """(The spot's time at a beam current I.)"""
            secs = p.seconds(sp, I) if sp is not None else None
            if secs is not None:
                value(label, f"{fmt_hm(secs)} at {fmt_A(I)}" + (f" ({how})" if how else "") +
                      f": done about {hhmm(t + secs)} if it started now")

        head = f"Spot {sp.name} ({self.i + 1} of {len(p.spots)})" if sp else p.name
        cal_mm = p.caliper(sp) if sp else None
        cal_txt = f"{cal_mm:.2f} mm" if cal_mm is not None else "(no edge reference)"
        if step == "edge_full":
            v["title"] = "Edge reference (1 of 2): the cup's full reading"
            v["hero"] = "Retract fully ↑"
            v["text"] = ("Raise the stage all the way, beam on, so the whole beam goes past the sample into the "
                         "Faraday cup. Once the cup reading is steady, take it as the full reading.")
            cup_value(True)
            button("edge_full", "Take the full reading", "primary", self.cup_ref is not None,
                   "" if self.cup_ref is not None else "waiting for a steady cup reading")
        elif step == "edge_find":
            full = self.edge_full["I"] if self.edge_full else None
            v["title"] = "Edge reference (2 of 2): half the beam on the sample's edge"
            v["hero"] = f"Cup to {fmt_A(full / 2)}" if full else "Cup to half"
            v["text"] = ("Lower the stage slowly until the cup reads half its full reading: the sample's edge is "
                         "then on the beam's centre. Measure the actuator with the caliper and type the reading.")
            if cup_now is not None and full:
                share = cup_now / full
                value("Cup", f"{fmt_A(cup_now)} = {100 * share:.0f} % of full",
                      "ok" if 0.45 <= share <= 0.55 else None)
            else:
                cup_value(False)
            v["input"] = {"action": "edge", "label": "Caliper reading (mm)", "button": "Edge here"}
            button("back", "Back")
        elif step == "retract":
            v["title"] = f"{head}: retract the stage"
            v["hero"] = "Retract fully ↑"
            v["text"] = "Raise the stage all the way, clear of the beam, so the beam goes on to the Faraday cup."
            if not self.beam_parked and self.stage in ("inserted", "moving", "edge"):
                v["text"] += " With the beam on, it sweeps across the spots below on the way (counted against them)."
                park_button("Park first")
            button("retracted", "Stage retracted", "primary")
        elif step == "bias":
            v["title"] = f"{head}: set the stage bias"
            v["hero"] = fmt_kV(sp.bias_kV)
            if p.timed:
                v["text"] = ((f"Set the stage bias supply to {sp.bias_kV:+.2f} kV" if sp.biased else
                              "Turn the stage bias off (0 V)") +
                             f" ({p.energy_keV(sp):.1f} keV on the sample). The dose is counted by time at the cup's "
                             f"current: the stage meter isn't used.")
            elif sp.biased:
                v["text"] = (f"Set the stage bias supply to {sp.bias_kV:+.2f} kV ({p.energy_keV(sp):.1f} keV on the "
                             f"sample). The leakage through the meter settles for minutes after a change: the mass "
                             f"scan next gives it time.")
            else:
                v["text"] = ("Turn the stage bias off (0 V): this spot is counted on the stage current itself "
                             f"({p.energy_keV(sp):.1f} keV on the sample).")
            if abs(p.ion_keV(sp) - p.beam_energy_keV) > 1e-6:
                value("Beam at 0 V", f"{p.ion_keV(sp):g} keV (the plan's is {p.beam_energy_keV:g}): set the "
                                     f"extraction for it", "warn")
            value("Spot", f"{p.spot_mm(sp):.3f} mm across if the lens model holds (M {p.model_m(sp):.3f})")
            button("bias_set", f"Bias at {fmt_kV(sp.bias_kV)}", "primary")
            button("back", "Back")
        elif step == "peak":
            v["title"] = f"{head}: beam on the peak"
            species = sp.species or p.species
            v["hero"] = species or "the beam"
            v["text"] = (f"With the stage retracted, put the beam on the Faraday cup, run a mass scan and set the "
                         f"magnet to the {species or 'beam'}'s peak." +
                         (" (This spot's beam differs from the plan's: change the source's target if need be.)"
                          if sp.species and sp.species != p.species else "") +
                         (f" Its ions at {p.ion_keV(sp):g} keV with the stage at 0 V."
                          if abs(p.ion_keV(sp) - p.beam_energy_keV) > 1e-6 else ""))
            cup_value(False)
            if p.timed and cup_now is not None and cup_now >= floor and not self.beam_parked:
                time_value(cup_now, "Time")
            button("on_peak", "Magnet on the peak", "primary")
            button("back", "Back")
        elif step == "dark":
            measuring = self.rec.dark_job is not None
            st_now = self.st[-1][1] if self.st and t - self.st[-1][0] < 5 else None
            v["title"] = f"{head}: the stage's dark current at {fmt_kV(sp.bias_kV)}"
            if measuring:
                left = max(0.0, self.rec.dark_job["until"] - t)
                v["hero"] = f"Measuring … {left:.0f} s"
            else:
                v["hero"] = fmt_A(st_now) if st_now is not None else "stage not read"
            v["text"] = ("Park the beam: a biased stage collects some flood even retracted, so its dark is measured "
                         "with no beam at all. Let the stage reading settle (the drift below), then measure. The dark "
                         "is subtracted from the stage current before k is formed.")
            magnet_value()
            slope = self.stage_slope(t, since=self.bias_t)
            if slope is None:
                value("Drift", "being measured (30 s of readings since the bias was set)")
            else:
                settled = abs(slope) <= max(0.1e-9, 0.01 * abs(st_now or 0.0))
                value("Drift", f"{slope * 1e9:+.2f} nA/min " + ("(settled)" if settled else "(still settling)"),
                      "ok" if settled else "warn")
            if self.bias_t is not None:
                value("Bias set", f"{(t - self.bias_t) / 60:.0f} min ago")
            last = self._reusable_dark(t)
            if not measuring:
                park_button(tone="primary")
                button("measure_dark", f"Measure dark ({p.dark_s:.0f} s)",
                       "primary" if (self.beam_parked or I_park is None) else None)
                if last is not None:
                    button("use_dark", f"Use {fmt_A(last['A'])} ({hhmm(last['t'])})")
                src = self._scalable_dark(t)
                if src is not None and last is None:
                    button("scale_dark", f"Scale {fmt_A(src['A'] * sp.bias_kV / src['bias'])} from "
                                         f"{fmt_kV(src['bias'])}",
                           tip="Take the leakage as ohmic: the dark measured at the other bias, scaled by the biases "
                               "(it overshoots for a minute or two after a change)")
                button("zero_dark", "Use none",
                       tip="Count without subtracting a dark current (it goes in the record)")
                button("back", "Back")
        elif step == "insert" and p.timed:
            v["title"] = f"{head}: insert the stage (counted by time)"
            v["hero"] = f"Caliper {cal_txt}"
            if self.beam_parked and self.cup_ref is None:
                v["text"] = ("Bring the beam back to the peak, onto the cup: its steady reading is the current the "
                             "clock counts.")
            elif I_park is not None:
                v["text"] = (f"Once the cup reading is steady (the current the clock counts), park the beam, lower the "
                             f"stage to caliper {cal_txt} ({sp.distance_mm:.2f} mm from the edge), then press the "
                             f"button: the beam goes back to the peak and the clock starts. At the target the beam is "
                             f"parked by itself.")
            else:
                v["text"] = (f"Once the cup reading is steady (the current the clock counts), lower the stage to caliper "
                             f"{cal_txt} ({sp.distance_mm:.2f} mm from the edge) and press the button as soon as it is "
                             f"there: the clock starts then. Parking is off, so nothing takes the beam off at the "
                             f"target: be here then.")
            cup_value(True)
            magnet_value()
            per = ("per aperture area" if p.count_m(sp) == 1.0 and not sp.spot_mm else f"on {p.spot_mm(sp):.3f} mm")
            value("Target", f"{sp.target_cm2:.3g} cm⁻² {per}" +
                  (f", {p.atoms(sp)} atoms per ion" if p.atoms(sp) > 1 else ""))
            if self.cup_ref is not None:
                time_value(self.cup_ref["I"])
            elif cup_now is not None and cup_now >= floor and not self.beam_parked:
                time_value(cup_now, how="the reading now")
            if self.beam_parked and self.cup_ref is None:
                unpark_button(tone="primary")
            elif self.cup_ref is not None:
                park_button("Park before moving in", "primary")
            mean_button()
            label, mag = in_label(f"Stage at {cal_txt}")
            ready = self.cup_ref is not None
            button("inserted", label, "primary" if (ready and (self.beam_parked or I_park is None)) else None,
                   ready and cal_mm is not None, "" if ready else "waiting for a steady cup reading (the rate)",
                   magnet=mag)
            button("back", "Back")
        elif step == "insert":
            v["title"] = f"{head}: insert the stage"
            v["hero"] = f"Caliper {cal_txt}"
            if self.beam_parked and self.cup_ref is None:
                v["text"] = ("Bring the beam back to the peak, onto the cup: its steady reading is taken before the "
                             "stage goes in.")
            elif I_park is not None:
                v["text"] = (f"Park the beam, lower the stage to caliper {cal_txt} ({sp.distance_mm:.2f} mm from the "
                             f"edge), then press the button: the beam goes back to the peak and counting starts.")
            else:
                v["text"] = (f"Once the cup reading is steady, lower the stage to caliper {cal_txt} "
                             f"({sp.distance_mm:.2f} mm from the edge) and press the button as soon as it is there: "
                             f"counting starts then.")
            if sp.biased:
                v["text"] += " k is measured from the cup's reading and the stage's in the first seconds."
            cup_value(True)
            magnet_value()
            if sp.biased:
                value("Dark", fmt_A(self.dark_A()))
            per = ("per aperture area: at least that on the spot whatever M is" if p.count_m(sp) == 1.0 and
                   not sp.spot_mm else f"on {p.spot_mm(sp):.3f} mm")
            value("Target", f"{sp.target_cm2:.3g} cm⁻² {per}")
            ready = self.cup_ref is not None or not sp.biased
            if self.beam_parked and self.cup_ref is None:
                unpark_button(tone="primary")
            elif self.cup_ref is not None:
                park_button("Park before moving in", "primary")
            label, mag = in_label(f"Stage at {cal_txt}")
            button("inserted", label, "primary" if (self.beam_parked or I_park is None) else None,
                   ready and cal_mm is not None, "" if ready else "waiting for a steady cup reading (k needs it)",
                   magnet=mag)
            button("back", "Back")
        elif step in ("dose", "target") and p.timed:
            snap = self.rec.snapshot(t)
            prog, phi = snap.get("dose.progress"), snap.get("dose.fluence_cm2")
            left, done_s = snap.get("dose.eta_s"), snap.get("dose.beam_s") or 0.0
            rate = self.rate["I"] if self.rate else None
            a = self.auto or {}
            if step == "dose":
                v["title"] = f"{head}: implanting (counted by time)"
                v["hero"] = (f"{100 * prog:.1f} %  ·  {fmt_dur(left)} left" if prog is not None else "---")
                v["text"] = (f"The clock counts the cup's {fmt_A(rate)} (read at {hhmm(self.rate['t'])}) as the beam on "
                             f"the sample; the stage meter isn't used. " if rate else "") + \
                    ("At the target the beam is parked by itself." if I_park is not None else
                     "Parking is off: take the beam off the sample at the target yourself.")
                if self.beam_parked:
                    v["text"] = "The beam is parked: the clock is stopped. " + v["text"]
            elif a.get("state") in ("send", "sent"):
                v["title"] = f"{head}: target reached"
                v["hero"] = "Parking the beam …"
                v["text"] = (f"The beam is being parked by itself (the magnet to {a['amps']:.3f} A, "
                             f"{p.park_amu:g} amu)" + (f", try {a['tries'] + (a['state'] == 'send')} of {AUTO_TRIES}"
                                                       if a.get("tries") else "") + ".")
            elif a.get("state") == "failed":
                v["title"] = f"{head}: TARGET REACHED"
                v["hero"] = "PARK THE BEAM NOW"
                v["text"] = (f"The beam couldn't be parked by itself ({a.get('reason')}): it is still on the sample, "
                             f"and the clock still counts it.")
            else:
                v["title"] = f"{head}: TARGET REACHED"
                v["hero"] = "TAKE THE BEAM OFF"
                v["text"] = ("Take the beam off the sample now: the clock counts until you do. " +
                             ("Retract for the closing cup reading (press as you start), or say it is parked."
                              if p.closing_check else "Say when it is parked."))
            value("Rate", f"{fmt_A(rate)} (the cup at {hhmm(self.rate['t'])})" if rate else "---")
            total = None if left is None else done_s + left
            value("Beam time", f"{fmt_dur(done_s)} of {fmt_dur(total)}" if total is not None else fmt_dur(done_s))
            if step == "dose" and left is not None:
                value("Ends", f"{hms(t + left)}" if (self.rec.s.state == "running" and not self.beam_parked) else
                      "when the beam is back on the peak (stopped now)")
            value("Fluence", f"{phi:.4g} of {sp.target_cm2:.4g} cm⁻²" if phi is not None else "---")
            magnet_value()
            if step == "dose":
                if self.beam_parked:
                    unpark_button("Back to the peak: carry on", "primary")
                else:
                    button("recalibrate", "Measure the cup again", "primary" if self.prompt else None,
                           tip="Park, retract, read the cup on the peak and go back in: the clock carries on at the "
                               "new reading, and the stretch before is bracketed by the two")
                    if self.prompt:
                        button("snooze", "Later (5 min)")
                    park_button("Park", tip="Stops the clock until Back to the peak")
            elif a.get("state") not in ("send", "sent"):
                if I_park is not None:
                    park_button(tone="primary")
                elif p.closing_check:
                    button("retracting", "Retracting now (closing check)", "primary")
                button("parked", "Beam parked", None if (I_park is not None or p.closing_check) else "primary",
                       tip="The beam was taken off the sample another way: the dose ends now")
            button("abort_spot", "Abort spot", "danger")
        elif step in ("dose", "target"):
            snap = self.rec.snapshot(t)
            prog, phi = snap.get("dose.progress"), snap.get("dose.fluence_cm2")
            if step == "dose":
                v["title"] = f"{head}: implanting"
                v["hero"] = f"{100 * prog:.1f} %" if prog is not None else "---"
                v["text"] = ("Counting k × (stage − dark). Measure k again after anything that moves or reshapes "
                             "the beam (a re-peak, a lens, the source)." if sp.biased else
                             "Counting the stage current.")
                if self.cal_job is not None:
                    v["hero"] = "Measuring k …" if sp.biased else v["hero"]
            else:
                v["title"] = f"{head}: TARGET REACHED"
                v["hero"] = f"{phi:.4g} cm⁻²" if phi is not None else "target reached"
                v["text"] = ("Take the beam off the sample now: counting goes on until you do. " +
                             ("Retract with the beam still on for the closing cup reading (press as you start), or "
                              "park the beam." if p.closing_check else "Park the beam."))
            st_now = self.st[-1][1] if self.st and t - self.st[-1][0] < 5 else None
            value("Stage", fmt_A(st_now))
            magnet_value()
            if sp.biased:
                value("k", f"{self.cal['k']:.4f} ({hhmm(self.cal['t'])})" if self.cal else "being measured")
                value("Beam", f"{fmt_A(self.beam_now(t))} (inferred)")
                if self.drift is not None:
                    value("Drift", f"{100 * self.drift:+.1f} %",
                          "warn" if abs(self.drift) * 100 > p.drift_pct else "ok")
            eta = snap.get("dose.eta_s")
            if eta is not None and step == "dose":
                value("To go", time.strftime("%H:%M:%S", time.gmtime(eta)) if eta < 86400 else f"{eta / 3600:.0f} h")
            if step == "dose":
                if self.beam_parked:
                    v["text"] = "The beam is parked: the dose is paused. " + v["text"]
                    unpark_button("Back to the peak: carry on", "primary")
                if sp.biased and not self.beam_parked:
                    button("recalibrate", "Measure k again", "primary" if self.prompt else None,
                           self.cal_job is None)
                if self.prompt and not self.beam_parked:
                    button("snooze", "Later (5 min)")
                if not self.beam_parked:
                    park_button("Park", tip="Pauses the dose until Back to the peak")
            elif I_park is not None:
                v["text"] = ("Take the beam off the sample now: counting goes on until you do. Park it" +
                             (", then retract the stage for the closing cup reading." if p.closing_check else "."))
                park_button(tone="primary")
                if p.closing_check:
                    button("retracting", "Retracting now, beam on (closing check)")
            else:
                if p.closing_check:
                    button("retracting", "Retracting now (closing check)", "primary")
                button("parked", "Beam parked", None if p.closing_check else "primary")
            button("abort_spot", "Abort spot", "danger")
        elif step == "recal_retract":
            what = "the cup" if p.timed else "k"
            v["title"] = f"{head}: measure {what} again (1 of 3)"
            v["hero"] = "Retract ↑"
            if p.timed and I_park is not None:
                v["text"] = "Park the beam: the clock stops. Then raise the stage all the way."
                park_button("Park, then retract", "primary")
            elif p.timed:
                v["text"] = "Press the button as you start to retract: the clock stops. Then raise the stage all the way."
                button("retracting", "Retracting now", "primary")
            elif I_park is not None:
                v["text"] = ("Park the beam: the dose pauses and the stage's reading just before is kept. Then raise "
                             "the stage all the way.")
                park_button("Park, then retract", "primary")
            else:
                v["text"] = ("Press the button as you start to retract: the dose pauses (after the meter's lag) and "
                             "the stage's reading just before is kept. Then raise the stage all the way.")
                button("retracting", "Retracting now", "primary")
            button("cancel", "Cancel")
        elif step in ("recal_out", "close_out"):
            v["title"] = f"{head}: " + (f"measure {'the cup' if p.timed else 'k'} again (2 of 3)" if step == "recal_out"
                                        else "closing check (1 of 2)")
            v["hero"] = "Retract fully ↑"
            v["text"] = "Raise the stage all the way, clear of the beam, so the beam goes on to the Faraday cup."
            if step == "close_out" and p.timed:
                v["text"] += (" The beam then goes back to the peak for the cup's closing reading: the rate at the "
                              "end, which brackets the dose with the rate it was counted at.")
            magnet_value()
            if self.beam_parked and peak_sp is not None:
                button("retracted", "Stage retracted: back to the peak", "primary", magnet=peak_sp)
            else:
                button("retracted", "Stage retracted", "primary")
            if step == "close_out":
                button("skip_check", "Skip the check")
        elif step == "recal_insert" and p.timed:
            v["title"] = f"{head}: measure the cup again (3 of 3)"
            v["hero"] = f"Caliper {cal_txt}"
            v["text"] = ("Once the cup reading is steady (the new rate), " +
                         ("park the beam, " if I_park is not None else "") +
                         f"lower the stage back to caliper {cal_txt} and press the button as soon as it is there: "
                         f"the clock carries on at the new reading.")
            cup_value(True)
            magnet_value()
            rate = self.rate["I"] if self.rate else None
            if rate:
                value("Rate so far", f"{fmt_A(rate)} (the cup at {hhmm(self.rate['t'])})")
            if self.cup_ref is not None and rate:
                value("Change", f"{100 * (self.cup_ref['I'] / rate - 1):+.1f} %")
            if self.cup_ref is not None:
                park_button("Park before moving in", "primary")
            mean_button()
            label, mag = in_label(f"Stage at {cal_txt}")
            button("inserted", label, "primary" if (self.beam_parked or I_park is None) else None,
                   self.cup_ref is not None, "" if self.cup_ref is not None else "waiting for a steady cup reading",
                   magnet=mag)
        elif step == "recal_insert":
            v["title"] = f"{head}: measure k again (3 of 3)"
            v["hero"] = f"Caliper {cal_txt}"
            v["text"] = ("Once the cup reading is steady, " + ("park the beam, " if I_park is not None else "") +
                         f"lower the stage back to caliper {cal_txt} and press the button as soon as it is there: "
                         f"counting carries on, and k is measured again.")
            cup_value(True)
            magnet_value()
            if self.cup_ref is not None:
                k_end = self._k(self.cup_ref["I"], self.end)
                if k_end is not None and self.cal:
                    value("k on the way out", f"{k_end:.4f} (was {self.cal['k']:.4f}, "
                                              f"{100 * (k_end / self.cal['k'] - 1):+.1f} %)")
                park_button("Park before moving in", "primary")
            label, mag = in_label(f"Stage at {cal_txt}")
            button("inserted", label, "primary" if (self.beam_parked or I_park is None) else None,
                   self.cup_ref is not None, "" if self.cup_ref is not None else "waiting for a steady cup reading",
                   magnet=mag)
        elif step == "close_fc":
            v["title"] = f"{head}: closing check (2 of 2)"
            v["hero"] = "Reading the cup …"
            v["text"] = "The closing reading is taken once the cup is steady; the spot's record is written then."
            cup_value(True)
            magnet_value()
            if p.timed and self.rate:
                value("Counted at", f"{fmt_A(self.rate['I'])} (the cup at {hhmm(self.rate['t'])})")
            mean_button()
            button("skip_check", "Skip the check")
        elif step == "done":
            done = sum(1 for s in p.spots if s.status == "done")
            v["title"] = f"Plan '{p.name}' complete"
            v["hero"] = f"{done} of {len(p.spots)} spots done"
            v["text"] = "Turn the stage bias off, retract the stage and park the beam."
            button("finish", "Finish", "primary")
        elif step == "interrupted":
            v["title"] = f"{head}: interrupted by a restart"
            v["hero"] = f"Caliper {cal_txt}"
            v["text"] = (f"The stage meter service restarted while spot {sp.name} was being implanted; its dose is "
                         f"paused. If the stage is still at caliper {cal_txt}, carry on."
                         + (" The clock starts again (the time the service was down is in the record, not counted)."
                            if p.timed else " You will be asked to measure k again." if sp.biased else ""))
            if self.beam_parked:
                v["text"] += " The beam is parked: Back to the peak carries on after that."
            button("still_there", "Stage still there: carry on", "primary", self.rec.active)
            button("abort_spot", "Abort spot", "danger")
        dosing = sp is not None and self.rec.active and sp.record_id == self.rec.s.record_id
        if sp is not None and step not in ("done", "dose", "target", "interrupted"):
            if dosing:
                button("abort_spot", "Abort spot", "danger")
            else:
                button("skip_spot", "Skip spot")
        button("stop_plan", "Stop plan", "danger" if step not in ("done",) else None)
        return v

    def snapshot(self, t=None) -> dict:
        """The keys the service publishes (under ion_beam.endstation.dose_plan.)."""
        t = self.clock() if t is None else t
        p, sp = self.plan, self.spot
        view = self.view(t)
        spots = []
        times = self.spot_times(t)
        if p is not None:
            for s in p.spots:
                cal = p.caliper(s)
                tm = times.get(s.name) or {}
                spots.append({"name": s.name, "distance_mm": s.distance_mm, "caliper_mm": cal, "bias_kV": s.bias_kV,
                              "energy_keV": p.energy_keV(s), "spot_mm": p.spot_mm(s), "model_m": p.model_m(s),
                              "footprint_mm": p.footprint_mm(s), "count_m": p.count_m(s), "target_cm2": s.target_cm2,
                              "status": s.status, "passes": s.passes, "notes": s.notes, "species": s.species,
                              "atoms_per_ion": p.atoms(s), "ion_keV": p.ion_keV(s), "expected_nA": s.expected_nA,
                              "fluence_cm2": s.result.get("fluence_cm2"),
                              "closing_check_pct": s.result.get("closing_check_pct"),
                              "k": s.result.get("k") or [], "record_id": s.record_id,
                              "time_s": _whole(tm.get("s")), "left_s": _whole(tm.get("left")),
                              "dosing": bool(s is sp and self._dosing()),
                              "time_nA": None if tm.get("I") is None else tm["I"] * 1e9, "time_how": tm.get("how", "")})
        todo = [times[s.name]["left"] for s in p.spots if s.status in ("pending", "active")] if p else []
        mine = times.get(sp.name) if (sp is not None and self._dosing()) else None
        attention = bool(self.running and (self.prompt or self.attention))
        what = "the cup" if self.timed else "k"
        return {
            "loaded": p is not None, "name": p.name if p else "", "running": self.running, "step": self.step,
            "spot_index": self.i, "spot": sp.name if sp else "", "mode": self.mode,
            "count_by": p.count_by if p else "",
            "title": view["title"], "hero": view["hero"], "text": view["text"], "values": view["values"],
            "buttons": view["buttons"], "input": view["input"], "prompt": self.prompt if self.running else "",
            "attention_text": self.attention if self.running else "", "stat_attention": 1.0 if attention else 0.0,
            "stat_recalibrate": 1.0 if (self.running and self.prompt) else 0.0,
            "recalibrate_message": (f"Spot plan '{p.name}', spot {sp.name}: measure {what} again in the Stage Meter "
                                    f"panel - {self.prompt}") if (self.running and self.prompt and p and sp) else "",
            "time_left_s": sum(x for x in todo if x is not None) if todo else None,
            "time_unknown": sum(1 for x in todo if x is None),
            "progress": mine.get("progress") if mine else None,
            "dose_left_s": mine.get("left") if mine else None, "dose_time_s": mine.get("s") if mine else None,
            "dose_done_s": mine.get("done_s") if mine else None,
            "auto_park": (self.auto or {}).get("state", "") if self.running else "",
            "stage": self.stage, "stage_at": p.spots[self.stage_at].name if (p and self.stage_at is not None and
                                                                             self.stage_at < len(p.spots)) else "",
            "bias_kV": self.bias_kV, "beam_parked": self.beam_parked,
            "peak_sp": self.peak.get("sp") if self.peak else None, "peak_rb": self.peak.get("rb") if self.peak else None,
            "park_A": self.park_current(), "magnet_rb": self.mag.get("rb") if self.mag else None,
            "area_basis": p.area_basis if p else "",
            "sample": {"w_mm": p.sample_w_mm, "h_mm": p.sample_h_mm, "beam_x_mm": p.beam_x_mm,
                       "reach_mm": p.reach_mm} if p else None,
            "beam_at_mm": self.beam_at_mm(),
            "rb_gain": self.cal["k"] if (self.cal and sp is not None and sp.biased) else None,
            "rb_beam": self.beam_now(t) if self.step in ("dose", "target") else None,
            "rb_cup": self.cup_now(t), "rb_cup_ref": self.cup_ref["I"] if self.cup_ref else None,
            "rb_drift": self.drift if self.step in ("dose", "target") else None,
            "rb_dark": self.dark_A() if self.dark else None,
            "spots": spots, "definition": p.definition() if p else None, "warnings": list(self.plan_warnings),
            "edge_caliper_mm": p.edge_caliper_mm if p else None, "edge_note": p.edge_note if p else "",
        }

    # ------------------------------------------------------------------ kept on disk
    def save(self):
        if self.path is None:
            return
        state = {"plan": asdict(self.plan) if self.plan else None, "warnings": self.plan_warnings,
                 "running": self.running, "step": self.step, "i": self.i, "stage": self.stage,
                 "stage_at": self.stage_at, "bias_kV": self.bias_kV, "bias_t": self.bias_t,
                 "beam_parked": self.beam_parked, "dark": self.dark, "darks": self.darks, "cal": self.cal,
                 "end": self.end, "edge_full": self.edge_full, "notes": self.notes, "cups": self.cups,
                 "prompt": self.prompt, "peak": self.peak, "rate": self.rate, "last_cup": self.last_cup,
                 "saved": self.clock()}
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(state, f, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("Could not save the spot plan: %s", e)

    def load(self):
        """The plan and its progress as left by the last run (see the module's docstring for a dose under way)."""
        if self.path is None:
            return
        try:
            with open(self.path) as f:
                st = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("The spot plan in %s couldn't be read: %s", self.path, e)
            return
        try:
            self.plan = Plan.from_saved(st["plan"]) if st.get("plan") else None
        except (TypeError, ValueError) as e:
            log.warning("The spot plan in %s couldn't be used: %s", self.path, e)
            return
        self.plan_warnings = st.get("warnings") or []
        for key in ("i", "stage", "stage_at", "bias_kV", "bias_t", "beam_parked", "dark", "cal", "end", "edge_full",
                    "notes", "cups", "prompt", "peak", "rate"):
            if key in st:
                setattr(self, key, st[key])
        self.darks = st.get("darks") or []
        self.last_cup = dict(st.get("last_cup") or {})
        self.notes, self.cups = list(self.notes or []), list(self.cups or [])
        step = st.get("step") or "idle"
        self.running = bool(st.get("running")) and self.plan is not None
        if not self.running:
            self.step = "idle"
            return
        sp = self.spot
        dosing = step in ("dose", "recal_retract", "recal_out", "recal_insert", "target", "close_out", "close_fc",
                          "interrupted")
        mine = dosing and sp is not None and self.rec.active and self.rec.s.record_id == sp.record_id
        if mine and self.rec.s.timed and self.rec.s.state == "running" and step in ("dose", "target",
                                                                                  "recal_retract"):
            self.step = step                    # (a short restart: the recorder's clock carried on through it)
            self.attention = ("the service restarted: the time it was down was counted, the beam taken as still on "
                              "the spot - check that it is")
        elif mine and self.rec.s.timed and step in ("recal_out", "recal_insert", "close_out", "close_fc"):
            self.step = step                    # (the clock was stopped for these: carry on with the step)
        elif mine:
            self.step = "interrupted"
        elif dosing and sp is not None:
            sp.status = "pending"
            self.stage = "unknown"
            self.attention = "the service restarted after this spot's dose had ended: see the fluence log"
            self.step = "retract"
        else:
            self.step = step
        self.step_t = self.clock()
