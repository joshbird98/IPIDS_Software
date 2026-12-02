"""The dose recorder (src/core/dose_recorder.py) against known charges, on a clock of its own: a steady beam read
every 0.4 s like the stage meter, the dark current, a pause (and its tail), an unreadable spell, over range,
cluster ions, the time to target, a restart in the middle of a dose, and the log it writes."""
import csv
import json
import math
import os

import pytest

from src.core.dose_recorder import E_CHARGE, LOG_COLUMNS, DoseRecorder, DoseSpec, append_record, read_log


class Bench:
    """A meter showing current(t) (A), updating every 0.4 s; frames at 30 a second; the reading confirmed
    3 frames after the update. valid(t) False: the display can't be read; over(t): over range."""

    def __init__(self, rec, current, valid=lambda t: True, over=lambda t: False, t=0.0):
        self.rec, self.current, self.valid, self.over = rec, current, valid, over
        self.t = t
        self.t_conf = None
        self.shown = None
        rec.clock = lambda: self.t

    def run(self, until):
        while self.t < until:
            self.t = round(self.t + 1 / 30.0, 6)
            t = self.t
            update = math.floor(t / 0.4) * 0.4                 # the meter's last update
            if self.valid(t):
                current = None if self.over(update) else self.current(update)
                key = ("over",) if current is None else round(current * 1e12)
                if key != self.shown and t >= update + 0.1:     # confirmed 3 frames after the update
                    self.shown = key
                    self.rec.on_reading(current, update + 1e-3, "x", None, current is None)
                self.t_conf = t
            fresh = self.t_conf is not None and t - self.t_conf < 1.5
            self.rec.on_frame(t, fresh and not self.over(update), self.t_conf)


def area(d_mm=1.4):
    return math.pi * (d_mm / 10) ** 2 / 4


@pytest.fixture
def rec(tmp_path):
    return DoseRecorder(fluence_dir=str(tmp_path))


def test_a_steady_beam_with_the_dark_current_measured_first(rec, tmp_path):
    beam = {"on": False}
    b = Bench(rec, lambda t: 2e-9 + (100e-9 if beam["on"] else 0.0))
    rec.measure_dark(5.0, 0.0)
    b.run(6.0)
    assert rec.s.dark_A == pytest.approx(2e-9, abs=1e-12)
    rec.start({"spot": "A", "aperture_mm": 1.4, "magnification": 1.0, "target_cm2": 1e15}, b.t)
    beam["on"] = True
    b.run(b.t + 100.0)
    beam["on"] = False                                          # blank, then stop: the tail sees the last update
    assert rec.stop("complete", b.t) is None                    # (the tail runs first)
    b.run(b.t + 2.0)
    r = rec.last_record
    assert float(r["charge_uC"]) * 1e-6 == pytest.approx(10e-6, rel=0.005)
    assert float(r["fluence_cm2"]) == pytest.approx(10e-6 / E_CHARGE / area(), rel=0.005)
    rows = read_log(fluence_dir=str(tmp_path))
    assert [x["spot"] for x in rows] == ["A"] and list(rows[0]) == LOG_COLUMNS
    assert not os.path.exists(tmp_path / "active_dose.json")


def test_pause_and_resume_with_the_beam_blanked(rec):
    beam = {"on": False}
    b = Bench(rec, lambda t: 100e-9 if beam["on"] else 0.0)
    rec.start({"spot": "B", "aperture_mm": 1.4}, b.t)
    beam["on"] = True
    b.run(b.t + 20.0)
    beam["on"] = False
    rec.pause(b.t)
    b.run(b.t + 10.0)
    assert rec.s.state == "paused"
    rec.resume(b.t)
    beam["on"] = True
    b.run(b.t + 20.0)
    beam["on"] = False
    rec.stop("complete", b.t)
    b.run(b.t + 2.0)
    assert float(rec.last_record["charge_uC"]) * 1e-6 == pytest.approx(4e-6, rel=0.01)
    assert 9.0 < float(rec.last_record["paused_s"]) < 10.5


def test_resume_before_the_tail_is_over_carries_on(rec):
    b = Bench(rec, lambda t: 50e-9)
    rec.start({"spot": "C", "aperture_mm": 1.4}, b.t)
    b.run(5.0)
    rec.pause(b.t)
    b.run(b.t + 0.3)
    rec.resume(b.t)                                             # (pressed again within the 0.8 s)
    b.run(b.t + 2.0)
    assert rec.s.state == "running" and rec.pending is None


def test_an_unreadable_spell_and_over_range_are_not_counted(rec):
    spells = {"blind": (10.0, 18.0), "over": (30.0, 34.0)}

    def within(t, k):
        return spells[k][0] <= t < spells[k][1]
    b = Bench(rec, lambda t: 100e-9, valid=lambda t: not within(t, "blind"), over=lambda t: within(t, "over"))
    rec.set_dark(2e-9, None, 0.0)
    rec.start({"spot": "C", "aperture_mm": 1.4}, 0.0)
    b.run(50.0)
    rec.stop("complete", b.t, now=True)
    r = rec.last_record
    assert 7.0 < float(r["gap_s"]) < 9.0 and 3.5 < float(r["overrange_s"]) < 4.6
    counted = 50.0 - float(r["gap_s"]) - float(r["overrange_s"])
    assert float(r["charge_uC"]) * 1e-6 == pytest.approx(98e-9 * counted, rel=0.005)
    assert float(r["missed_uC_est"]) == pytest.approx(98e-9 * float(r["gap_s"]) * 1e6, abs=0.01)


def test_cluster_ions_and_the_time_to_target(rec):
    b = Bench(rec, lambda t: 50e-9)
    rec.start({"spot": "D", "species": "Si2-", "atoms_per_ion": 2, "aperture_mm": 1.4, "magnification": 0.792,
               "target_cm2": 1e16}, b.t)
    b.run(30.0)
    snap = rec.snapshot(b.t)
    q = snap["dose.charge_uC"] * 1e-6
    assert snap["dose.fluence_cm2"] == pytest.approx(q / E_CHARGE * 2 / area(1.4 * 0.792), rel=1e-9)
    rate = 50e-9 / E_CHARGE * 2 / area(1.4 * 0.792)
    assert snap["dose.eta_s"] == pytest.approx((1e16 - snap["dose.fluence_cm2"]) / rate, rel=0.02)
    assert not snap["dose.target_reached"]


def test_a_restart_in_the_middle_of_a_dose_comes_back_paused(rec, tmp_path):
    b = Bench(rec, lambda t: 80e-9)
    rec.start({"spot": "E", "aperture_mm": 1.4}, 0.0)
    b.run(10.0)
    rec.save(b.t)
    q_saved = rec.charge(b.t)[0]
    again = DoseRecorder(fluence_dir=str(tmp_path), clock=lambda: b.t + 20.0)
    assert again.restore(b.t + 20.0)
    assert again.s.state == "paused" and again.s.Q == pytest.approx(q_saved, abs=1e-15)
    assert again.s.gap_s == pytest.approx(20.0, abs=0.5)
    again.stop("aborted", b.t + 21.0)
    row = read_log(fluence_dir=str(tmp_path))[-1]
    assert row["status"] == "aborted" and "restarted" in row["notes"]


def test_a_timed_dose_counts_the_time_at_the_cup_s_current(rec, tmp_path):
    """Counted by time (an insulating sample): the meter's readings, stale spells and over range don't count; each
    stretch keeps its rate, the cup read again brackets it; the meter's reading and dark hold again after."""
    reading = {"I": 30e-9, "valid": True}
    b = Bench(rec, lambda t: reading["I"], valid=lambda t: reading["valid"])
    rec.set_dark(1.5e-9, 0.1e-9, 0.0)
    b.run(1.0)
    spec = {"spot": "S1", "species": "Cr2-", "atoms_per_ion": 2, "aperture_mm": 1.4, "target_cm2": 1e13}
    with pytest.raises(ValueError, match="current"):
        rec.start(spec, b.t, timed=True, gain=None)
    rec.start(spec, b.t, gain=40e-12, timed=True)
    t0 = b.t
    assert rec.s.dark_A == 0.0 and rec.s.timed
    b.run(t0 + 20.0)
    reading["valid"] = False                                    # (a stale display: no gap when counted by time)
    b.run(t0 + 40.0)
    reading["valid"] = True
    q = rec.charge(b.t)[0]
    assert q == pytest.approx(40e-12 * 40.0, rel=2e-3) and rec.s.gap_s == 0.0
    snap = rec.snapshot(b.t)
    per_s = 40e-12 / E_CHARGE * 2 / area()
    assert snap["dose.fluence_cm2"] == pytest.approx(per_s * 40.0, rel=2e-3) and snap["dose.timed"]
    rec.pause(b.t, now=True)                                    # (parked: the countdown still says what is left)
    assert rec.snapshot(b.t)["dose.eta_s"] == pytest.approx((1e13 - snap["dose.fluence_cm2"]) / per_s, rel=1e-3)
    rec.end_gain(36e-12)                                        # the cup read again: 10 % down
    rec.set_gain(36e-12, b.t)
    rec.resume(b.t)
    b.run(t0 + 60.0)
    r = rec.stop("complete", b.t, now=True)
    q = 40e-12 * 40.0 + 36e-12 * 20.0
    assert float(r["charge_uC"]) == pytest.approx(q * 1e6, rel=2e-3) and r["gain"] == ""
    assert float(r["raw_charge_uC"]) == pytest.approx(float(r["charge_uC"]), rel=1e-9)
    lo, hi = float(r["fluence_low_cm2"]), float(r["fluence_high_cm2"])
    assert lo == pytest.approx((36e-12 * 60.0) / E_CHARGE * 2 / area(), rel=2e-3)
    assert hi == pytest.approx(float(r["fluence_cm2"]), rel=2e-3)
    assert rec.I == pytest.approx(30e-9) and rec.s.dark_A == pytest.approx(1.5e-9)


def test_a_timed_dose_carries_on_through_a_short_restart(rec, tmp_path):
    b = Bench(rec, lambda t: 0.0)
    rec.start({"spot": "S2", "aperture_mm": 1.4}, 0.0, gain=1e-9, timed=True)
    b.run(10.0)
    rec.save(b.t)
    again = DoseRecorder(fluence_dir=str(tmp_path), clock=lambda: b.t + 30.0)
    assert again.restore(b.t + 30.0)
    assert again.s.state == "running" and again.charge(b.t + 30.0)[0] == pytest.approx(40e-9, rel=1e-2)
    again.save(b.t + 30.0)
    late = DoseRecorder(fluence_dir=str(tmp_path), clock=lambda: b.t + 400.0)
    assert late.restore(b.t + 400.0)                           # (down longer than TIMED_CARRY_S: paused, a gap)
    assert late.s.state == "paused" and late.s.gap_s == pytest.approx(370.0, abs=1.0)
    assert late.s.missed_C == pytest.approx(370e-9, rel=1e-2) and late.charge()[0] == pytest.approx(40e-9, rel=1e-2)


def test_a_log_that_can_t_be_written_keeps_the_record_aside(rec, tmp_path, monkeypatch):
    """fluence_log.csv open in Excel (which locks it on Windows): the dose still finishes, its record kept."""
    from src.core import dose_recorder

    def locked(*a, **kw):
        raise PermissionError(13, "Permission denied", "fluence_log.csv")
    monkeypatch.setattr(dose_recorder, "append_record", locked)
    b = Bench(rec, lambda t: 10e-9)
    rec.start({"spot": "F", "aperture_mm": 1.4}, 0.0)
    b.run(3.0)
    r = rec.stop("complete", b.t, now=True)
    assert rec.s.state == "idle" and "Permission denied" in r["log_error"]
    with open(r["saved_to"]) as f:
        assert json.load(f)["spot"] == "F"


def test_the_spec_and_the_log_file(tmp_path):
    sp = DoseSpec.from_dict({"spot": "G", "aperture_mm": "2", "magnification": 0.5, "shape": "square",
                             "area_cm2": "", "target_cm2": 0, "atoms_per_ion": "2"})
    assert sp.spot_mm() == 1.0 and sp.area() == pytest.approx(0.01) and sp.target_cm2 is None
    assert sp.atoms_per_ion == 2
    assert DoseSpec.from_dict({"area_cm2": 0.5}).area() == 0.5
    for spot in ("H", "I"):
        append_record({"record_id": spot, "spot": spot, "notes": "a, b"}, str(tmp_path))
    with open(tmp_path / "fluence_log.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["spot"] for r in rows] == ["H", "I"] and rows[0]["notes"] == "a, b"
    assert not os.path.exists(tmp_path / "fluence_log.csv.lock")
