"""Spot plans (src/core/dose_plan.py): the steps of a spot with the operator, the current counted on a biased
stage (k from the Faraday cup), the edge reference, recalibration, the closing check, a restart.

A small world stands in for the beamline: a steady beam, the cup behind the sample (it reads the beam only while
the stage is out), and the stage meter reading the beam plus the flood of secondary electrons a biased stage
collects, plus its leakage, 2.5 times a second. The runner and a DoseRecorder are driven as the service drives
them, on a clock of their own.
"""
import math

import pytest

from src.core.dose_plan import PlanError, PlanRunner, check_plan, magnification
from src.core.dose_recorder import E_CHARGE, DoseRecorder, read_log


class World:
    def __init__(self, beam=200e-9, flood=1.0, leak_per_kV=0.8e-9):
        self.t = 1_000_000.0
        self.beam = beam
        self.flood = flood                  # the flood on a biased stage, as a share of the beam
        self.leak_per_kV = leak_per_kV
        self.blanked = False
        self.next_reading = 0.0
        self.true_charge = 0.0              # the beam's charge on the sample while the dose counted

    def b(self):
        """The beam reaching the endstation now."""
        return 0.0 if self.blanked else self.beam

    def step_magnet(self, runner, dt):
        pass

    def stage_current(self, runner):
        inserted = runner.stage in ("inserted", "moving")
        bias = runner.bias_kV or 0.0
        on = self.b() * (1.0 + (self.flood if abs(bias) > 1e-3 else 0.0)) if inserted else 0.0
        return on + self.leak_per_kV * abs(bias)

    def cup_current(self, runner):
        return 0.0 if runner.stage in ("inserted", "moving") else self.b()


class MagnetWorld(World):
    """With the analysing magnet: the beam only on its peak, the magnet's current slewing to its setpoint."""
    PEAK_A = 23.5

    def __init__(self, **kw):
        super().__init__(**kw)
        self.sp = self.rb = self.PEAK_A

    def b(self):
        return super().b() if abs(self.rb - self.PEAK_A) < 0.01 else 0.0

    def step_magnet(self, runner, dt):
        self.rb += max(-0.5 * dt, min(0.5 * dt, self.sp - self.rb))
        runner.on_magnet(self.t, self.sp, round(self.rb, 3))


def make(tmp_path, plan=None, world=None):
    world = world or World()
    clock = lambda: world.t
    rec = DoseRecorder(str(tmp_path / "fluence"), tail_s=0.0, clock=clock)
    events = []
    runner = PlanRunner(rec, str(tmp_path / "plan.json"), clock=clock,
                        event=lambda text, severity="INFO": events.append((severity, text)))
    if plan is not None:
        runner.set_plan(plan)
    rec.on_record = runner.on_record
    return world, rec, runner, events


def run(world, rec, runner, seconds, until=None):
    """Time passing: readings, frames, the runner's tick, 10 times a second."""
    end = world.t + seconds
    while world.t < end:
        world.t += 0.1
        t = world.t
        world.step_magnet(runner, 0.1)
        runner.on_cup(t, world.cup_current(runner) + 0.02e-9, inserted=True)
        if t >= world.next_reading:
            I = world.stage_current(runner)
            rec.on_reading(I, t)
            runner.on_stage_reading(t, I)
            world.next_reading = t + 0.4
        if rec.s.state == "running" and rec.seg_start is not None and runner.stage == "inserted":
            world.true_charge += world.b() * 0.1
        rec.on_frame(t, True, t)
        runner.tick(t)
        if until is not None and until():
            return True
    return False


def press(runner, action, value=None, world=None):
    """A press in the panel: a button that sets the magnet sets it (the world's) first."""
    for b in runner.view(runner.clock())["buttons"]:
        if b["action"] == action and "magnet" in b and world is not None:
            world.sp = b["magnet"]
    return runner.act(action, value, step=runner.step)


def buttons(runner):
    return [b["action"] for b in runner.view(runner.clock())["buttons"]]


def plan(**kw):
    d = {"name": "test", "species": "28Si-", "aperture_mm": 1.4, "beam_energy_keV": 28.0, "edge_caliper_mm": 20.0,
         "drift_pct": 10, "recal_min": 0, "dark_s": 5, "park_amu": None,
         "spots": [{"name": "A1", "distance_mm": 8.0, "bias_kV": 30.0, "target_cm2": 1e16}]}
    d.update(kw)
    return d


def fluence_of(charge, p, spot):
    """The fluence counted on the plan's area for the spot (the aperture's by default)."""
    return charge / E_CHARGE / (math.pi * (p.aperture_mm * p.count_m(spot) / 10) ** 2 / 4)


def to_insert(world, rec, runner):
    """From the start to the insert step of the current spot (blanking the beam for the dark)."""
    if runner.step == "retract":
        press(runner, "retracted")
    if runner.step == "bias":
        press(runner, "bias_set")
    run(world, rec, runner, 2.0)
    press(runner, "on_peak")
    if runner.step == "dark":
        world.blanked = True
        run(world, rec, runner, 5.0)
        press(runner, "measure_dark")
        assert run(world, rec, runner, 10.0, until=lambda: runner.step == "insert")
        world.blanked = False
    assert runner.step == "insert"


def test_the_stage_lens_and_the_caliper_readings():
    assert magnification(0.0) == 1.0
    assert abs(magnification(30.0) - 0.796) < 0.005 and abs(magnification(10.0) - 0.920) < 0.005
    assert abs(magnification(60.0, beam_keV=56.0) - magnification(30.0)) < 1e-12      # (U/E only)
    p, warnings = check_plan(plan(caliper_inwards=-1))
    assert p.caliper(p.spots[0]) == pytest.approx(12.0) and p.energy_keV(p.spots[0]) == pytest.approx(58.0)
    assert p.spot_mm(p.spots[0]) == pytest.approx(1.4 * magnification(30.0))
    assert warnings == []
    assert p.count_m(p.spots[0]) == 1.0 and p.spec(p.spots[0])["magnification"] == 1.0     # (per aperture area)
    m, _ = check_plan(plan(area_basis="model"))
    assert m.spec(m.spots[0])["magnification"] == pytest.approx(magnification(30.0))
    with pytest.raises(PlanError, match="peak itself"):
        check_plan(plan(park_amu=28.0))


def test_a_plan_is_checked_and_its_doubtful_spacing_is_said():
    with pytest.raises(PlanError, match="name"):
        check_plan(plan(name=""))
    with pytest.raises(PlanError, match="two spots"):
        check_plan(plan(spots=[{"name": "A", "distance_mm": 5, "target_cm2": 1e15}] * 2))
    with pytest.raises(PlanError, match="target"):
        check_plan(plan(spots=[{"name": "A", "distance_mm": 5}]))
    with pytest.raises(PlanError, match="stops"):
        check_plan(plan(spots=[{"name": "A", "distance_mm": 5, "bias_kV": -40, "target_cm2": 1e15}]))
    _, warnings = check_plan(plan(edge_caliper_mm=None, species="", spots=[
        {"name": "A", "distance_mm": 4.0, "target_cm2": 1e15}, {"name": "B", "distance_mm": 6.0, "target_cm2": 1e15},
        {"name": "C", "distance_mm": 0.5, "target_cm2": 1e15}, {"name": "D", "distance_mm": 0.9, "target_cm2": 1e15}]))
    text = " | ".join(warnings)
    assert "no species" in text and "no edge reference" in text
    assert "B is higher up the sample than spot A" in text
    assert "spot C (1.40 mm across) is within 0.50 mm of the edge" in text
    assert "spots C and D are 0.40 mm apart" in text and "overlap" in text
    _, warnings = check_plan(plan(spots=[{"name": "A", "distance_mm": 4.0, "bias_kV": 30, "target_cm2": 1e15},
                                         {"name": "B", "distance_mm": 2.6, "bias_kV": 30, "target_cm2": 1e15}]))
    assert any("A and B are 1.40 mm apart" in w for w in warnings)  # (spaced for the aperture, not the model's spot)


def test_a_biased_spot_counts_the_beam_not_the_flood(tmp_path):
    world, rec, runner, events = make(tmp_path, plan())
    p = runner.plan
    runner.act("start")
    assert runner.step == "retract" and runner.spot.name == "A1"
    with pytest.raises(PlanError, match="earlier step"):
        runner.act("bias_set", step="bias")
    to_insert(world, rec, runner)
    assert runner.dark["A"] == pytest.approx(24e-9, rel=0.01)           # 0.8 nA/kV at 30 kV
    run(world, rec, runner, 5.0)
    assert runner.cup_ref["I"] == pytest.approx(200e-9, rel=0.01)
    press(runner, "inserted")
    assert runner.step == "dose" and rec.active and rec.s.gain is None
    run(world, rec, runner, 8.0)
    assert runner.cal["k"] == pytest.approx(0.5, rel=0.01)               # cup / (stage - dark) = 200 / 400
    assert rec.s.gain == pytest.approx(0.5, rel=0.01)
    assert run(world, rec, runner, 200.0, until=lambda: runner.step == "target")
    snap = rec.snapshot(world.t)
    assert snap["dose.fluence_cm2"] >= 1e16
    assert snap["dose.fluence_cm2"] == pytest.approx(fluence_of(world.true_charge, p, p.spots[0]), rel=0.01)
    press(runner, "retracting")
    assert rec.s.state == "paused" and runner.end["I"] == pytest.approx(424e-9, rel=0.01)
    press(runner, "retracted")
    assert runner.step == "close_fc"
    assert run(world, rec, runner, 10.0, until=lambda: runner.step == "done")
    spot = runner.plan.spots[0]
    assert spot.status == "done" and abs(spot.result["closing_check_pct"]) < 1.0
    row = read_log(1, str(tmp_path / "fluence"))[0]
    assert row["plan"] == "test" and row["mode"] == "ratio" and row["caliper_mm"] == "28.000"
    assert float(row["gain"]) == pytest.approx(0.5, rel=0.01) and row["closing_check_pct"]
    assert float(row["fluence_low_cm2"]) == pytest.approx(float(row["fluence_cm2"]), rel=0.01)
    assert float(row["fluence_high_cm2"]) == pytest.approx(float(row["fluence_cm2"]), rel=0.01)
    assert float(row["dark_nA"]) == pytest.approx(24.0, rel=0.01)
    press(runner, "finish")
    assert not runner.running and runner.step == "idle"


def test_a_drifting_flood_asks_for_k_again_and_the_range_holds_the_truth(tmp_path):
    world, rec, runner, events = make(tmp_path, plan(spots=[{"name": "A1", "distance_mm": 8.0, "bias_kV": 30.0,
                                                              "target_cm2": 3e16}]))
    p = runner.plan
    runner.act("start")
    to_insert(world, rec, runner)
    run(world, rec, runner, 5.0)
    press(runner, "inserted")
    run(world, rec, runner, 30.0)
    assert runner.prompt == ""
    for _ in range(30):                     # the flood creeps up 30 % over 30 s (the beam moving on the aperture)
        world.flood += 0.01
        run(world, rec, runner, 1.0)
    assert "risen" in runner.prompt and runner.snapshot()["stat_recalibrate"] == 1.0
    press(runner, "recalibrate")
    press(runner, "retracting")
    press(runner, "retracted")
    run(world, rec, runner, 5.0)
    assert runner.step == "recal_insert" and runner.cup_ref is not None
    press(runner, "inserted")
    run(world, rec, runner, 8.0)
    assert runner.cal["k"] == pytest.approx(1 / 2.3, rel=0.01) and runner.prompt == ""
    assert len([g for g in rec.s.gsegs if g["k"] is not None]) == 2 and rec.s.gsegs[0]["k_end"] is not None
    assert run(world, rec, runner, 600.0, until=lambda: runner.step == "target")
    truth = fluence_of(world.true_charge, p, p.spots[0])
    live = rec.snapshot(world.t)["dose.fluence_cm2"]
    low, high = (rec.fluence(q) for q in rec.charge_bounds())
    assert live > truth * 1.004                # (counted with the old k while the flood rose)
    assert low < truth < high and high == pytest.approx(live, rel=1e-3)     # (live: the open segment in)
    press(runner, "parked")
    assert runner.plan.spots[0].status == "done" and runner.step == "done"
    row = read_log(1, str(tmp_path / "fluence"))[0]
    assert len(row["gain"].split(";")) == 2 and row["fc_nA"].count(";") == 1


def test_an_unbiased_spot_is_counted_directly_and_checked_against_the_cup(tmp_path):
    world, rec, runner, events = make(tmp_path, plan(spots=[{"name": "U1", "distance_mm": 5.0, "bias_kV": 0.0,
                                                              "target_cm2": 1e16}]))
    runner.act("start")
    to_insert(world, rec, runner)                  # (no dark step)
    assert runner.dark["A"] == 0.0
    run(world, rec, runner, 5.0)
    press(runner, "inserted")
    assert rec.s.gain == 1.0
    run(world, rec, runner, 8.0)
    assert runner.attention == "" and abs(runner.spot.result["stage_vs_cup_pct"]) < 1.0
    assert "recalibrate" not in [b["action"] for b in runner.view(world.t)["buttons"]]
    assert run(world, rec, runner, 200.0, until=lambda: runner.step == "target")
    press(runner, "retracting")
    press(runner, "retracted")
    assert run(world, rec, runner, 10.0, until=lambda: runner.step == "done")
    row = read_log(1, str(tmp_path / "fluence"))[0]
    assert row["mode"] == "direct" and row["gain"] == "" and abs(float(row["closing_check_pct"])) < 1.0


def test_an_unbiased_stage_reading_off_the_cup_is_questioned(tmp_path):
    world, rec, runner, events = make(tmp_path, plan(spots=[{"name": "U1", "distance_mm": 5.0, "bias_kV": 0.0,
                                                              "target_cm2": 1e16}]))
    runner.act("start")
    to_insert(world, rec, runner)
    run(world, rec, runner, 5.0)
    world.flood = 0.3
    runner.bias_kV = 0.5                # (the bias wasn't really off: a flood)
    press(runner, "inserted")
    run(world, rec, runner, 8.0)
    assert "+30 % off the cup" in runner.attention


def test_the_edge_reference_is_found_first_and_the_spots_follow_from_it(tmp_path):
    world, rec, runner, events = make(tmp_path, plan(edge_caliper_mm=None, caliper_inwards=-1))
    runner.act("start")
    assert runner.step == "edge_full"
    with pytest.raises(PlanError, match="steady"):
        press(runner, "edge_full")
    run(world, rec, runner, 5.0)
    press(runner, "edge_full")
    assert runner.step == "edge_find" and runner.edge_full["I"] == pytest.approx(200e-9, rel=0.01)
    with pytest.raises(PlanError, match="caliper"):
        press(runner, "edge", "twelve")
    press(runner, "edge", "31.5")
    assert runner.plan.edge_caliper_mm == 31.5 and runner.stage == "edge"
    assert runner.step == "retract" and runner.plan.caliper(runner.spot) == pytest.approx(23.5)
    assert "found" in runner.plan.edge_note


def test_moving_with_the_beam_on_is_counted_against_the_spots_below(tmp_path):
    spots = [{"name": n, "distance_mm": d, "bias_kV": 0.0, "target_cm2": 1e14} for n, d in
             (("A", 9.0), ("B", 6.0), ("C", 3.0))]
    world, rec, runner, events = make(tmp_path, plan(spots=spots))
    runner.act("start")
    to_insert(world, rec, runner)
    run(world, rec, runner, 5.0)
    press(runner, "inserted")                   # in to A: B and C crossed
    assert run(world, rec, runner, 200.0, until=lambda: runner.step == "target")
    press(runner, "parked")                     # parked: retracting crosses nothing
    assert runner.step == "retract" and runner.spot.name == "B"
    to_insert(world, rec, runner)
    run(world, rec, runner, 5.0)
    press(runner, "inserted")                   # in to B: C crossed
    assert [s.passes for s in runner.plan.spots] == [0, 1, 2]
    press(runner, "abort_spot")
    assert runner.plan.spots[1].status == "aborted" and runner.spot.name == "C"
    press(runner, "retracted")                  # out from B, beam on: C crossed again
    assert runner.plan.spots[2].passes == 3


def test_a_restart_during_a_dose_comes_back_paused_and_asks(tmp_path):
    world, rec, runner, events = make(tmp_path, plan())
    runner.act("start")
    to_insert(world, rec, runner)
    run(world, rec, runner, 5.0)
    press(runner, "inserted")
    run(world, rec, runner, 20.0)
    k, q = runner.cal["k"], rec.charge(world.t)[0]
    rec.save(world.t)
    world.t += 30.0                             # the service is down for 30 s
    rec2 = DoseRecorder(str(tmp_path / "fluence"), tail_s=0.0, clock=lambda: world.t)
    assert rec2.restore()
    runner2 = PlanRunner(rec2, str(tmp_path / "plan.json"), clock=lambda: world.t)
    assert runner2.running and runner2.step == "interrupted" and runner2.cal["k"] == pytest.approx(k)
    assert rec2.charge(world.t)[0] == pytest.approx(q, rel=0.02)
    press(runner2, "still_there")
    assert runner2.step == "dose" and rec2.s.state == "running" and "restarted" in runner2.prompt


def test_the_plan_keeps_its_progress_through_changes(tmp_path):
    world, rec, runner, events = make(tmp_path, plan(spots=[
        {"name": "A", "distance_mm": 9.0, "bias_kV": 0.0, "target_cm2": 1e14},
        {"name": "B", "distance_mm": 6.0, "bias_kV": 0.0, "target_cm2": 1e14}]))
    runner.act("start")
    press(runner, "retracted")
    press(runner, "skip_spot")
    assert runner.plan.spots[0].status == "skipped" and runner.spot.name == "B"
    runner.act("stop_plan")
    assert not runner.running and runner.plan.spots[1].status == "pending"
    d = runner.plan.definition()
    d["spots"].append({"name": "C", "distance_mm": 3.0, "bias_kV": 0.0, "target_cm2": 1e14})
    runner.set_plan(d)
    assert [s.status for s in runner.plan.spots] == ["skipped", "pending", "pending"]
    runner.set_plan(dict(d, reset_progress=True))
    assert [s.status for s in runner.plan.spots] == ["pending"] * 3
    runner.act("start")
    with pytest.raises(PlanError, match="running"):
        runner.act("stage", "inserted")


def test_the_schedule_changed_while_it_runs(tmp_path):
    """Spots still to do changed, added, taken out and reordered while a spot's dose counts; that spot's target
    raised on the fly (its dose takes it at once); its place can't change, nor can it be taken out."""
    world, rec, runner, events = make(tmp_path, plan(spots=[
        {"name": "A", "distance_mm": 9.0, "bias_kV": 0.0, "target_cm2": 1e16},
        {"name": "B", "distance_mm": 6.0, "bias_kV": 0.0, "target_cm2": 1e16},
        {"name": "C", "distance_mm": 3.0, "bias_kV": 0.0, "target_cm2": 1e16}]))
    runner.act("start")
    to_insert(world, rec, runner)
    run(world, rec, runner, 5.0)
    press(runner, "inserted")
    run(world, rec, runner, 10.0)
    assert runner.step == "dose" and runner.spot.name == "A"
    d = runner.plan.definition()
    d["spots"] = [dict(d["spots"][0], target_cm2=3e16, notes="longer"),             # A: a higher target
                  {"name": "A2", "distance_mm": 7.5, "bias_kV": 0.0, "target_cm2": 1e16},   # added
                  dict(d["spots"][2], target_cm2=2e16)]                           # C changed; B taken out
    with pytest.raises(PlanError, match="resetting"):
        runner.set_plan(dict(d, reset_progress=True))
    runner.set_plan(d)
    assert [s.name for s in runner.plan.spots] == ["A", "A2", "C"] and runner.spot.name == "A"
    assert rec.s.spec["target_cm2"] == 3e16 and runner.plan.spots[0].status == "active"
    assert runner.plan.spots[runner.stage_at].name == "A"
    assert any("changed while running: added A2; taken out B; changed A, C" in e[1] for e in events)
    runner.plan.edge_note = "found 2026-12-02 09:00"
    template = runner.plan.definition()
    template["edge_caliper_mm"] = None                   # (a plan made in advance, sent while this one runs)
    runner.set_plan(template)
    assert runner.plan.edge_caliper_mm == 20.0 and runner.plan.edge_note == "found 2026-12-02 09:00"
    assert not any("no edge reference" in w for w in runner.plan_warnings)
    moved = runner.plan.definition()
    moved["spots"][0]["distance_mm"] = 8.0
    with pytest.raises(PlanError, match="under way"):
        runner.set_plan(moved)
    gone = runner.plan.definition()
    gone["spots"] = gone["spots"][1:]
    with pytest.raises(PlanError, match="taken out"):
        runner.set_plan(gone)
    assert run(world, rec, runner, 900.0, until=lambda: runner.step == "target")
    assert rec.snapshot(world.t)["dose.fluence_cm2"] >= 3e16
    press(runner, "parked")
    assert runner.spot.name == "A2"


def test_phases_at_one_place_a_spot_of_its_own_beam_and_a_scaled_dark(tmp_path):
    from src.core.dose_plan import plan_warnings
    p, warnings = check_plan(plan(spots=[
        {"name": "D.1", "distance_mm": 9.0, "bias_kV": 30.0, "target_cm2": 1e16},
        {"name": "D.2", "distance_mm": 9.0, "bias_kV": 0.0, "target_cm2": 1e16},
        {"name": "Std C", "distance_mm": 4.0, "bias_kV": 0.0, "target_cm2": 1e15, "species": "12C-", "mass_amu": 12}]))
    assert not any("apart" in w for w in plan_warnings(p))          # (D.1 and D.2: one place, two phases)
    assert p.spec(p.spots[2])["species"] == "12C-" and p.spec(p.spots[0])["species"] == "28Si-"
    world, rec, runner, events = make(tmp_path, plan(spots=[
        {"name": "R.1", "distance_mm": 9.0, "bias_kV": 30.0, "target_cm2": 1e15},
        {"name": "R.2", "distance_mm": 9.0, "bias_kV": 15.0, "target_cm2": 1e15}]))
    runner.act("start")
    to_insert(world, rec, runner)
    run(world, rec, runner, 5.0)
    press(runner, "inserted")
    assert run(world, rec, runner, 200.0, until=lambda: runner.step == "target")
    press(runner, "retracting")
    press(runner, "retracted")
    assert run(world, rec, runner, 10.0, until=lambda: runner.spot.name == "R.2")
    assert runner.plan.spots[1].passes == 0                          # (the same place: not swept)
    press(runner, "bias_set")
    run(world, rec, runner, 2.0)
    press(runner, "on_peak")
    assert runner.step == "dark" and "scale_dark" in buttons(runner)
    press(runner, "scale_dark")
    assert runner.dark["A"] == pytest.approx(12e-9, rel=0.01) and "ohmic" in runner.dark["how"]
def test_parking_the_beam_while_the_stage_moves(tmp_path):
    """Parked at 27.5 amu for the dark and for every move: nothing swept across the spots below, k measured only
    once the magnet is back on the peak, and the count right."""
    spots = [{"name": "A", "distance_mm": 9.0, "bias_kV": 30.0, "target_cm2": 1e16},
             {"name": "B", "distance_mm": 6.0, "bias_kV": 30.0, "target_cm2": 1e16}]
    world = MagnetWorld()
    world, rec, runner, events = make(tmp_path, plan(park_amu=27.5, spots=spots), world)
    p = runner.plan
    runner.act("start")
    press(runner, "retracted")
    press(runner, "bias_set")
    run(world, rec, runner, 2.0)
    press(runner, "on_peak")
    assert runner.peak["sp"] == 23.5 and runner.step == "dark"
    I_park = runner.park_current()
    assert I_park == pytest.approx((23.5 + 0.223) * math.sqrt(27.5 / 28) - 0.223)
    press(runner, "park", world=world)
    assert world.sp == pytest.approx(I_park, abs=1e-4) and runner.beam_parked
    run(world, rec, runner, 3.0)
    assert world.cup_current(runner) == 0.0
    press(runner, "measure_dark")
    assert run(world, rec, runner, 10.0, until=lambda: runner.step == "insert")
    assert "unpark" in buttons(runner) and "park" not in buttons(runner)
    press(runner, "unpark", world=world)
    run(world, rec, runner, 5.0)
    assert runner.cup_ref["I"] == pytest.approx(200e-9, rel=0.01)
    press(runner, "park", world=world)          # before moving in
    run(world, rec, runner, 2.0)
    assert runner.cup_ref["I"] == pytest.approx(200e-9, rel=0.01)     # (kept while parked)
    press(runner, "inserted", world=world)      # "Stage at ...: back to the peak"
    assert world.sp == 23.5 and not runner.beam_parked and runner.cal_job["wait"]
    run(world, rec, runner, 1.0)
    assert runner.cal is None                   # (the magnet still on its way back)
    run(world, rec, runner, 10.0)
    assert runner.cal["k"] == pytest.approx(0.5, rel=0.01)
    assert [s.passes for s in p.spots] == [0, 0]
    assert run(world, rec, runner, 200.0, until=lambda: runner.step == "target")
    press(runner, "park", world=world)          # at the target: parked, the dose paused for the closing check
    assert runner.step == "close_out" and rec.s.state == "paused"
    run(world, rec, runner, 2.0)
    press(runner, "retracted", world=world)     # "Stage retracted: back to the peak"
    assert world.sp == 23.5
    assert run(world, rec, runner, 10.0, until=lambda: runner.spot is not None and runner.spot.name == "B")
    a = p.spots[0]
    assert a.status == "done" and abs(a.result["closing_check_pct"]) < 1.0 and p.spots[1].passes == 0
    row = read_log(1, str(tmp_path / "fluence"))[0]
    assert float(row["fluence_cm2"]) == pytest.approx(fluence_of(world.true_charge, p, a), rel=0.01)
    assert "per aperture area" in row["notes"]
    assert float(row["fluence_m1_cm2"]) == pytest.approx(float(row["fluence_cm2"]))


def test_the_magnet_not_back_on_the_peak_holds_k_and_says_so(tmp_path):
    world = MagnetWorld()
    world, rec, runner, events = make(tmp_path, plan(park_amu=27.5), world)
    runner.act("start")
    press(runner, "retracted")
    press(runner, "bias_set")
    run(world, rec, runner, 2.0)
    press(runner, "on_peak")
    press(runner, "park", world=world)
    run(world, rec, runner, 3.0)
    press(runner, "measure_dark")
    assert run(world, rec, runner, 10.0, until=lambda: runner.step == "insert")
    press(runner, "unpark", world=world)
    run(world, rec, runner, 5.0)
    press(runner, "park", world=world)
    run(world, rec, runner, 2.0)
    press(runner, "inserted")                   # (the magnet command lost: it stays parked)
    run(world, rec, runner, 35.0)
    assert runner.cal is None and "not back on the peak" in runner.attention


def test_a_plan_counted_on_the_lens_model(tmp_path):
    world, rec, runner, events = make(tmp_path, plan(area_basis="model"))
    runner.act("start")
    to_insert(world, rec, runner)
    run(world, rec, runner, 5.0)
    press(runner, "inserted")
    assert run(world, rec, runner, 200.0, until=lambda: runner.step == "target")
    press(runner, "parked")
    row = read_log(1, str(tmp_path / "fluence"))[0]
    m = magnification(30.0)
    assert float(row["magnification"]) == pytest.approx(m, abs=1e-4)
    assert float(row["fluence_m1_cm2"]) == pytest.approx(float(row["fluence_cm2"]) * m * m, rel=1e-4)


def test_a_steady_cup_reading_is_one_not_moving_not_one_without_noise(tmp_path):
    """A sputter source's beam jitters by a few percent from reading to reading: averaged, that is steady. A
    stage cutting into the beam, or a magnet still slewing, moves it: not steady."""
    import random
    world, rec, runner, events = make(tmp_path, plan())
    rng = random.Random(3)
    t0 = world.t
    for k in range(50):                         # 5 s at 10 Hz, 5 % noise
        runner.on_cup(t0 + 0.1 * k, 200e-9 * (1 + rng.gauss(0, 0.05)))
    steady = runner.cup_steady(t0 + 4.9)
    assert steady == pytest.approx(200e-9, rel=0.03)
    for k in range(50):                         # falling 2 % a second over the next 5 s (the stage going in slowly)
        runner.on_cup(t0 + 5 + 0.1 * k, 200e-9 * (1 - 0.02 * 0.1 * k) * (1 + rng.gauss(0, 0.01)))
    assert runner.cup_steady(t0 + 9.9) is None
    assert runner.cup_steady(t0 + 9.9, since=t0 + 8.0) is None        # (not 4 s since the step began)


def test_the_stage_reach_and_the_biased_edge_are_warned_of():
    from src.core.dose_plan import BIAS_EDGE_MM
    _, warnings = check_plan(plan(reach_mm=10.0, sample_h_mm=20.0, spots=[
        {"name": "Hi", "distance_mm": 12.0, "bias_kV": 0.0, "target_cm2": 1e15},
        {"name": "Mid", "distance_mm": 8.0, "bias_kV": 30.0, "target_cm2": 1e15},
        {"name": "Low", "distance_mm": 3.0, "bias_kV": 30.0, "target_cm2": 1e15},
        {"name": "Earthed", "distance_mm": 1.5, "bias_kV": 0.0, "target_cm2": 1e15}]))
    text = " | ".join(warnings)
    assert "spot Hi is 12.00 mm up the sample, beyond the 10 mm the stage reaches" in text
    assert "spot Low is biased and 3.00 mm from the bottom edge" in text and BIAS_EDGE_MM == 5.0
    assert "Mid is biased" not in text and "Earthed is biased" not in text
    p, _ = check_plan(plan(reach_mm=None))
    assert p.reach_mm is None
    with pytest.raises(PlanError, match="reaches"):
        check_plan(plan(reach_mm=0.1))


def test_the_plans_that_come_with_the_software():
    """config/spot_plans: the single-position coupon (two over-polish lengths) and the SIMS standards, each usable
    as it stands: within the stage's reach, highest first, biased spots clear of the bottom edge, phases of a spot
    at one place."""
    import json
    import os

    from src.core.dose_plan import BIAS_EDGE_MM
    from src.core.paths import CONFIG_DIR
    folder = os.path.join(CONFIG_DIR, "spot_plans")
    names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    assert names == ["coupon_full_overpolish.json", "coupon_short_overpolish.json", "sims_standards.json"]
    plans = {}
    for n in names:
        with open(os.path.join(folder, n)) as f:
            p, warnings = check_plan(json.load(f))
        assert warnings == ["no edge reference yet: the plan starts by finding it"], (n, warnings)
        d = [s.distance_mm for s in p.spots]
        assert d == sorted(d, reverse=True) and max(d) <= p.reach_mm <= p.sample_h_mm
        assert all(s.distance_mm >= BIAS_EDGE_MM for s in p.spots if s.biased)
        plans[n] = p
    full, short = plans["coupon_full_overpolish.json"], plans["coupon_short_overpolish.json"]
    places = [s.name.split(".")[0] for s in short.spots]
    assert list(dict.fromkeys(places)) == ["D", "S075", "P075", "R15", "R15+O", "A58", "A45", "R075", "F", "S075r"]
    assert short.park_amu == 27.5 and short.area_basis == "model"
    assert {s.name: s.target_cm2 for s in full.spots}["R15+O.5"] == pytest.approx(0.17 * 1.5e18 + 2.25e18)
    assert {s.name: s.target_cm2 for s in short.spots}["R15+O.5"] == pytest.approx(0.17 * 1.5e18 + 1.5e18)
    one = {s.name.split(".")[0]: {x.distance_mm for x in short.spots if x.name.split(".")[0] == s.name.split(".")[0]}
           for s in short.spots}
    assert all(len(v) == 1 for v in one.values())       # (each spot's phases at one place)
    std = plans["sims_standards.json"]
    assert std.park_amu is None and all(s.species and s.mass_amu for s in std.spots)
    assert max(s.distance_mm for s in std.spots) < min(s.distance_mm for s in short.spots)   # (below the coupon)
