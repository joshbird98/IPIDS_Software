"""The Stage Meter panel (src/gui/control/widgets/stage_meter_widget.py) from telemetry: what it shows offline,
reading, over range and during a dose; the commands its buttons send; the calibration dialog's fit; the
pictures; the trend kept while it is hidden."""
import time

import orjson
import pytest
import zmq
from PyQt6.QtWidgets import QApplication, QMessageBox

from src.core.commands import bind_retrying

METER = "ion_beam.endstation.stage_meter"
DOSE = "ion_beam.endstation.dose"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeCommands:
    def __init__(self):
        self.sent = []

    def send_command(self, subsystem, tag, value):
        self.sent.append((subsystem, tag, value))


@pytest.fixture
def panel(app, tmp_path, monkeypatch):
    from PyQt6.QtCore import QSettings

    from src.gui.control.widgets import stage_meter_widget as smw
    monkeypatch.setattr(smw, "read_log", lambda n=10: [])
    cmds = FakeCommands()
    settings = QSettings(str(tmp_path / "hmi.ini"), QSettings.Format.IniFormat)
    w = smw.StageMeterWidget(cmds, settings=settings, pictures=False)
    w.resize(700, 1600)
    w.show()
    app.processEvents()
    yield w, cmds
    w.close()
    w.deleteLater()
    app.processEvents()


def reading(**extra):
    d = {f"{METER}.stat_valid": 1.0, f"{METER}.rb_current": 61.3e-9, f"{METER}.rb_display": 31.2,
         f"{METER}.held_current": 61.3e-9, f"{METER}.display_text": "31.2", f"{METER}.seq": 7,
         f"{METER}.reading_ts": time.time(), f"{METER}.rb_age": 0.1, f"{METER}.stat_overrange": 0.0,
         f"{METER}.stat_no_camera": 0.0, f"{METER}.stat_no_opencv": 0.0, f"{METER}.status": "",
         f"{METER}.rb_fps": 15.0, f"{METER}.rb_read_rate": 0.97, f"{METER}.cal_r_shunt_ohm": 509000.0,
         f"{METER}.cal_offset_V": 0.0, f"{METER}.cal_polarity": 1, f"{METER}.full_scale_current": 3.927e-7,
         f"{DOSE}.stat_active": 0.0, f"{DOSE}.state": "idle", f"{DOSE}.rb_dark_current": 1.2e-9}
    d.update(extra)
    return d


def test_offline_everything_waits_for_the_service(panel):
    w, cmds = panel
    w.update_telemetry({})
    assert w.chip_status.text().startswith("OFFLINE") and w.lbl_current.text() == "---"
    assert not w.btn_start.isEnabled() and not w.btn_calibrate.isEnabled() and not w.btn_dark.isEnabled()
    assert "no data from the stage meter service" in w.btn_start.toolTip()


def test_reading_over_range_and_no_camera(panel):
    w, _ = panel
    w.update_telemetry(reading())
    assert w.chip_status.text() == "READING" and w.lbl_current.text() == "61.3 nA"
    assert "31.2 mV across 509.0 kΩ" in w.lbl_sub.text() and "15 fps" in w.lbl_rate.text()
    assert w.btn_start.isEnabled() and not w.btn_stop.isEnabled() and w.lbl_dark.text().startswith("Dark: 1.20 nA")
    w.update_telemetry(reading(**{f"{METER}.stat_valid": 0.0, f"{METER}.stat_overrange": 1.0,
                                  f"{METER}.rb_current": None, f"{METER}.status": "over range: more than 393 nA"}))
    assert w.chip_status.text() == "OVER RANGE" and w.lbl_current.text() == "> 392.7 nA"
    w.update_telemetry(reading(**{f"{METER}.stat_valid": 0.0, f"{METER}.stat_no_camera": 1.0,
                                  f"{METER}.rb_current": None, f"{METER}.status": "no frames from camera 0"}))
    assert w.chip_status.text() == "NO CAMERA" and "no frames from camera 0" in w.lbl_sub.text()
    assert w.lbl_current.property("ink") == "faint"           # the held reading, greyed


def test_start_sends_the_dose_and_refuses_without_a_spot(panel, monkeypatch):
    w, cmds = panel
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a: warnings.append(a[2])))
    w.update_telemetry(reading())
    w.btn_start.click()
    assert warnings and "name" in warnings[0] and not cmds.sent
    w.ed_spot.setText("A3")
    w.ed_species.setText("28Si-")
    w.sp_atoms.setValue(2)
    w.sp_aperture.setValue(1.4)
    w.sp_mag.setValue(0.792)
    w.ed_target.setText("1e15")
    w.btn_start.click()
    sub, tag, spec = cmds.sent[-1]
    assert (sub, tag) == ("stage_meter", f"{DOSE}.cmd_start")
    assert spec["spot"] == "A3" and spec["atoms_per_ion"] == 2 and spec["target_cm2"] == 1e15
    assert spec["magnification"] == pytest.approx(0.792) and spec["area_cm2"] is None
    assert w.settings.value("stage_meter/ed_spot") == "A3"     # (the form is kept for next time)


def test_starting_blind_asks_first(panel, monkeypatch):
    w, cmds = panel
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a: asked.append(a[2]) or QMessageBox.StandardButton.No))
    w.update_telemetry(reading(**{f"{METER}.stat_valid": 0.0, f"{METER}.rb_current": None}))
    w.ed_spot.setText("A4")
    w.btn_start.click()
    assert asked and "isn't being read" in asked[0] and not cmds.sent


def test_a_running_dose(panel, monkeypatch):
    w, cmds = panel
    dose = reading(**{f"{DOSE}.stat_active": 1.0, f"{DOSE}.state": "running", f"{DOSE}.stat_counting": 1.0,
                      f"{DOSE}.spot": "A3", f"{DOSE}.rb_fluence": 4.2e14, f"{DOSE}.rb_target": 1e15,
                      f"{DOSE}.rb_progress": 0.42, f"{DOSE}.rb_eta": 125.0, f"{DOSE}.rb_rate": 60.1e-9,
                      f"{DOSE}.rb_charge": 0.6412e-6, f"{DOSE}.rb_elapsed": 90.0, f"{DOSE}.rb_beam_time": 85.0,
                      f"{DOSE}.rb_paused_time": 0.0, f"{DOSE}.rb_gap_time": 3.0, f"{DOSE}.rb_missed_charge": 0.18e-6,
                      f"{DOSE}.stat_target_reached": 0.0})
    w.update_telemetry(dose)
    assert w.lbl_state.text() == "Recording: A3" and w.lbl_fluence.text() == "4.2e+14 cm⁻²"
    assert w.bar_progress.value() == 420 and "42.0 % of 1e+15" in w.bar_progress.format()
    assert "2:05" in w.lbl_eta.text() and "60.1 nA" in w.lbl_eta.text() and w.lbl_charge.text() == "0.6412 µC"
    assert "unreadable for 3 s" in w.lbl_warn.text()
    assert not w.btn_start.isEnabled() and w.btn_stop.isEnabled() and not w.ed_spot.isEnabled()
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a: QMessageBox.StandardButton.Yes))
    w.btn_pause.click()
    w.btn_stop.click()
    assert cmds.sent[-2:] == [("stage_meter", f"{DOSE}.cmd_pause", True), ("stage_meter", f"{DOSE}.cmd_stop",
                                                                           "complete")]
    w.update_telemetry(dict(dose, **{f"{DOSE}.stat_target_reached": 1.0, f"{DOSE}.rb_progress": 1.01}))
    assert w.chip_target.isVisible() and "TARGET REACHED" in w.chip_target.text()
    w.update_telemetry(dict(dose, **{f"{DOSE}.state": "paused", f"{DOSE}.stat_counting": 0.0}))
    assert w.btn_pause.text() == "Resume"
    w.btn_pause.click()
    assert cmds.sent[-1] == ("stage_meter", f"{DOSE}.cmd_resume", True)
    w.update_telemetry(dict(dose, **{f"{DOSE}.stat_counting": 0.0, f"{DOSE}.stat_not_counting": 1.0,
                                     f"{DOSE}.not_counting_reason": "Dose of spot 'A3' not being counted for 5 s"}))
    assert "not counting" in w.lbl_state.text() and w.lbl_warn.text().startswith("Dose of spot 'A3' not being")


def test_the_calibration_fit_and_what_it_sends(panel, app):
    from src.gui.control.widgets.stage_meter_widget import CalibrationDialog
    w, cmds = panel
    dlg = CalibrationDialog(w, reading())
    for nA, mV in ((0.0, 0.1), (100.0, 51.0), (200.0, 101.9)):
        dlg.add_row(nA, mV)
    resistance, offset = dlg.fit()
    assert resistance == pytest.approx(509e3, rel=1e-3) and offset == pytest.approx(0.1e-3, abs=0.02e-3)
    assert dlg.sp_r.value() == pytest.approx(509.0, abs=0.5) and "largest residual" in dlg.lbl_fit.text()
    dlg.cb_polarity.setCurrentIndex(1)
    assert dlg.fit() is None and "other polarity" in dlg.lbl_fit.text()
    dlg.cb_polarity.setCurrentIndex(0)
    dlg.fit()
    dlg.ed_note.setText("bench, 6221")
    dlg.save()
    sub, tag, cal = cmds.sent[-1]
    assert tag == f"{METER}.cmd_calibration" and cal["polarity"] == 1 and cal["note"] == "bench, 6221"
    assert cal["r_shunt_ohm"] == pytest.approx(509e3, rel=1e-3) and len(cal["points"]) == 3


def test_capture_takes_the_time_weighted_mean_of_the_display(panel):
    w, _ = panel
    now = 1000.0
    assert w.mean_display_mv(5.0, now=now) is None
    w.readings.append((now - 60.0, 50.9))                # a steady display: read once, a minute ago
    assert w.mean_display_mv(5.0, now=now) == pytest.approx(50.9)
    w.readings.extend([(now - 9.0, 10.0), (now - 4.0, 20.0), (now - 1.0, 30.0)])
    assert w.mean_display_mv(5.0, now=now) == pytest.approx((10.0 * 1 + 20.0 * 3 + 30.0 * 1) / 5)


def test_the_trend_and_readings_are_kept_while_hidden(panel, app):
    w, _ = panel
    w.hide()
    app.processEvents()
    for k in range(5):
        w.update_telemetry(reading(**{f"{METER}.seq": 100 + k, f"{METER}.rb_display": 31.0 + k}))
    assert len(w.trend) == 5 and [v for _, v in list(w.readings)[-5:]] == [31.0, 32.0, 33.0, 34.0, 35.0]
    assert w.lbl_current.text() == "---"                 # (not redrawn while hidden)


def test_the_picture_arrives_on_its_own_port(panel, app, endpoint):
    import numpy as np
    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice
    from PyQt6.QtGui import QImage

    from src.gui.control.widgets.stage_meter_widget import PictureLink
    w, _ = panel
    pub = zmq.Context.instance().socket(zmq.PUB)
    pub.setsockopt(zmq.LINGER, 0)
    bind_retrying(pub, endpoint)
    w.pictures = PictureLink(endpoint)
    try:
        img = QImage(120, 60, QImage.Format.Format_RGB888)
        img.fill(0x802020)
        data = QByteArray()
        buf = QBuffer(data)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        img.save(buf, "JPG")
        deadline = time.time() + 5
        while time.time() < deadline and (w.lbl_picture.pixmap() is None or w.lbl_picture.pixmap().isNull()):
            pub.send_multipart([b"STAGE_METER_IMAGE", orjson.dumps({"kind": "display", "ts": time.time()}),
                                bytes(data)])
            time.sleep(0.05)
            w.update_telemetry(reading())
            app.processEvents()
        assert w.lbl_picture.pixmap() is not None and not w.lbl_picture.pixmap().isNull()
        assert np.isfinite(w.lbl_picture.pixmap().width())
    finally:
        w.close_link()
        pub.close(0)


PLAN_TAGS = "ion_beam.endstation.dose_plan"


class Ticket:
    """As src/core/commands.CommandTicket: done() a method, ok a property."""

    def __init__(self, ok=True):
        self._ok, self.created = ok, time.time()

    def done(self):
        return True

    @property
    def ok(self):
        return self._ok


class TicketCommands(FakeCommands):
    """Sends that return a ticket (as the HMI's command thread does), taken or refused."""

    def __init__(self, ok=True):
        super().__init__()
        self.ok = ok

    def send_command(self, subsystem, tag, value, origin="hmi"):
        self.sent.append((subsystem, tag, value))
        return Ticket(self.ok)


def plan_runner(tmp_path):
    """A runner at a biased spot's insert step, the beam parked after a steady cup reading (the tests' world)."""
    from tests.test_dose_plan import MagnetWorld, make, plan, press, run
    world = MagnetWorld()
    world, rec, runner, _ = make(tmp_path, plan(park_amu=27.5, sample_w_mm=8, sample_h_mm=11), world)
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
    run(world, rec, runner, 6.0)
    assert runner.cup_ref is not None
    press(runner, "park", world=world)
    run(world, rec, runner, 1.0)
    return runner, world


def test_the_plan_section_shows_the_step_and_its_presses_move_the_magnet(app, tmp_path, monkeypatch):
    from PyQt6.QtCore import QSettings

    from src.gui.control.widgets import stage_meter_widget as smw
    monkeypatch.setattr(smw, "read_log", lambda n=10: [])
    runner, world = plan_runner(tmp_path)
    cmds = TicketCommands()
    w = smw.StageMeterWidget(cmds, settings=QSettings(str(tmp_path / "hmi.ini"), QSettings.Format.IniFormat),
                             pictures=False)
    w.resize(700, 1900)
    w.show()
    d = reading(**{f"{PLAN_TAGS}.{k}": v for k, v in runner.snapshot(world.t).items()})
    w.update_telemetry(d)
    app.processEvents()
    sec = w.plan_section
    assert sec.card.isVisible() and "insert the stage" in sec.lbl_title.text()
    assert sec.lbl_hero.text() == "Caliper 28.00 mm" and not w.btn_start.isEnabled()
    labels = [sec.button_grid.itemAt(k).widget().text() for k in range(sec.button_grid.count())]
    assert "Stage at 28.00 mm: back to the peak" in labels
    insert = next(b for b in d[f"{PLAN_TAGS}.buttons"] if b["action"] == "inserted")
    sec._press(insert)
    assert cmds.sent[0] == ("stage_meter", "ion_beam.endstation.dose.cmd_plan_action",
                            {"action": "inserted", "step": "insert", "value": None})
    assert cmds.sent[1] == ("magnet", "ion_beam.beamline.magnet.sp_requested_current", 23.5)    # (once taken)
    refused = TicketCommands(ok=False)
    w.cmd_thread = refused
    sec._press(insert)
    assert len(refused.sent) == 1                       # (refused: the magnet isn't moved)
    view = sec.drawing.view
    assert view["sample"] == {"w_mm": 8.0, "h_mm": 11.0, "beam_x_mm": None, "reach_mm": None} and view["parking"]
    assert sec.btn_edit.isEnabled() and "while the plan runs" in sec.btn_edit.toolTip()    # (changed on the fly)
    assert view["spots"][0]["status"] == "active" and view["stage"] == "retracted"
    w.close()


def test_the_drawing_the_editor_and_the_resistor_dialog(app, tmp_path, monkeypatch):
    from PyQt6.QtGui import QImage, QPainter

    from src.core.dose_plan import check_plan
    from src.gui.control.widgets.stage_plan_ui import LadderDialog, PlanDialog, ResistorDialog, SampleView
    runner, world = plan_runner(tmp_path)
    snap = runner.snapshot(world.t)
    drawing = SampleView(min_height=200)
    drawing.resize(420, 300)
    for at, stage in ((None, "retracted"), (8.0, "inserted"), (0.0, "edge"), (None, "unknown")):
        drawing.set_view({"sample": snap["sample"], "spots": snap["spots"], "beam_at_mm": at, "stage": stage,
                          "spot": "A1", "parked": False, "edge_mm": 20.0})
        img = QImage(420, 300, QImage.Format.Format_ARGB32)
        drawing.render(QPainter(img))
    dlg = PlanDialog(None, snap["definition"], snap["spots"])
    p, _ = check_plan(dlg.plan())
    assert p.sample_h_mm == 11.0 and p.park_amu == 27.5 and p.spots[0].distance_mm == 8.0
    assert dlg.preview.view["spots"][0]["caliper_mm"] == pytest.approx(28.0)
    ladder = LadderDialog(dlg)
    ladder.sp_first.setValue(9.0)
    ladder.sp_step.setValue(2.5)
    ladder.sp_count.setValue(3)
    ladder.sp_factor.setValue(2.0)
    spots = ladder.spots()
    assert [s["distance_mm"] for s in spots] == [9.0, 6.5, 4.0] and spots[2]["target_cm2"] == pytest.approx(4e17)
    ladder.sp_count.setValue(5)
    with pytest.raises(Exception, match="past the edge"):
        ladder.spots()

    from PyQt6.QtWidgets import QWidget
    host, sent = QWidget(), []
    host.send = lambda tag, value: sent.append((tag, value))
    rd = ResistorDialog(host, {f"{METER}.cal_r_shunt_ohm": 509e3, f"{METER}.full_scale_current": 0.1999 / 509e3})
    rd.cb.setCurrentIndex(rd.cb.findData(100e3))
    assert "Full scale 2 µA, in steps of 1 nA (5.09 × the current range now)" in rd.lbl.text()
    rd.save()
    assert sent == [(f"{METER}.cmd_resistor", 100e3)]


def test_the_editor_with_the_coupon_each_spots_beam_a_shift_and_a_running_plan(app, monkeypatch):
    """The coupon that comes with the software in the editor: each spot's own beam kept, the phases of a spot drawn
    as one, Shift... moving only the spots still to do, and while the plan runs the progress can't be reset."""
    import json
    import os

    from PyQt6.QtGui import QImage, QPainter
    from PyQt6.QtWidgets import QInputDialog

    from src.core.dose_plan import check_plan
    from src.gui.control.widgets import stage_plan_ui as ui
    with open(os.path.join(ui.SHIPPED_PLANS_DIR, "sims_standards.json")) as f:
        std = json.load(f)
    dlg = ui.PlanDialog(None, std)
    p, _ = check_plan(dlg.plan())
    assert [(s.species, s.mass_amu) for s in p.spots] == [("12C-", 12.0), ("16O-", 16.0), ("12C14N-", 26.0),
                                                          ("63Cu-", 63.0)]
    assert dlg.COLS[6:8] == ["Beam", "amu"] and dlg.tbl.item(3, 6).text() == "63Cu-"
    assert dlg.preview.view["sample"]["reach_mm"] == 40.0 and dlg.sp_reach.value() == 40.0

    with open(os.path.join(ui.SHIPPED_PLANS_DIR, "coupon_short_overpolish.json")) as f:
        coupon = json.load(f)
    progress = [{"name": "D.1", "status": "done"}, {"name": "D.2", "status": "active"}]
    dlg = ui.PlanDialog(None, coupon, progress, running=True)
    assert not dlg.cb_reset.isEnabled() and dlg.running
    assert dlg.tbl.item(1, dlg.COLS.index("Status")).text() == "under way"
    monkeypatch.setattr(QInputDialog, "getDouble", staticmethod(lambda *a, **k: (-1.5, True)))
    dlg.shift()
    d = {s["name"]: float(s["distance_mm"]) for s in dlg.plan()["spots"]}
    assert d["D.1"] == d["D.2"] == 38.0 and d["S075"] == 33.5 and d["S075r"] == 9.5   # (done and under way stay)
    places = ui.SampleView._places(dlg.preview.view["spots"])
    assert len(places) == 10 and places[0]["name"] == "D (2 phases, 1 done)" and places[0]["status"] == "active"
    assert places[3]["name"] == "R15 (5 phases)" and places[3]["phase_names"][0] == "R15.1"
    from PyQt6.QtWidgets import QFileDialog
    here = dict(coupon, edge_caliper_mm=31.5, caliper_inwards=-1, mass_offset_A=0.41,
                spots=[{"name": "X", "distance_mm": 5.0, "bias_kV": 0.0, "target_cm2": 1e15}])
    mine = ui.PlanDialog(None, here)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(
        lambda *a, **k: (os.path.join(ui.SHIPPED_PLANS_DIR, "coupon_full_overpolish.json"), "")))
    mine.ed_edge.setText("31.5")
    mine.tbl.setCurrentCell(0, 0)
    mine.tbl.item(0, 1).setText("5,0")                  # (a mistyped distance survives the table being rebuilt)
    mine.add_row()
    mine.move(1)
    assert mine.plan()["spots"][1]["distance_mm"] == "5,0" and mine.ed_edge.text() == "31.5"
    mine.load()                                         # (a plan made in advance: this stage's settings stay)
    q, _ = check_plan(mine.plan())
    assert q.edge_caliper_mm == 31.5 and q.caliper_inwards == -1 and q.mass_offset_A == pytest.approx(0.41)
    assert q.name == "Coupon 2026-12, over-polish 2.25e18" and len(q.spots) == 23
    assert "kept this sample's edge reference (caliper 31.5 mm)" in mine.lbl_loaded.text()
    drawing = ui.SampleView(min_height=200)
    drawing.resize(380, 560)
    drawing.set_view(dict(dlg.preview.view, spot="D.2", beam_at_mm=38.0, stage="inserted"))
    img = QImage(380, 560, QImage.Format.Format_ARGB32)
    drawing.render(QPainter(img))                       # (the reach shaded, the phases drawn as one)
    spread = ui.SampleView._spread([100, 104, 108, 112, 300], 15, 8, 320)
    assert all(b - a >= 15 - 1e-9 for a, b in zip(spread, spread[1:])) and spread[-1] == 300
    assert spread[0] == pytest.approx(106 - 1.5 * 15)  # (a crowd centred on where its labels want to be)


def test_a_plan_counted_by_time_in_the_panel_and_the_editor(app, tmp_path, monkeypatch):
    """The step card's countdown and its bar, each spot's time (what is left, what the next ones take at their
    beams' currents), the beam time still to do; the sapphire plan in the editor: its beams, atoms per ion, energies
    and expected currents, each spot's time worked out, and all of it sent back as it came."""
    import json
    import os

    from PyQt6.QtCore import QSettings

    from src.core.dose_plan import check_plan
    from src.gui.control.widgets import stage_meter_widget as smw
    from src.gui.control.widgets import stage_plan_ui as ui
    from tests.test_dose_plan import SapphireWorld, Service, make, run_with, timed_plan, timed_to_dose
    monkeypatch.setattr(smw, "read_log", lambda n=10: [])
    world = SapphireWorld()
    world, rec, runner, _ = make(tmp_path, timed_plan(), world)
    timed_to_dose(world, rec, runner)
    run_with(Service(world, runner), world, rec, runner, 30.0)
    w = smw.StageMeterWidget(TicketCommands(), settings=QSettings(str(tmp_path / "hmi.ini"),
                                                                    QSettings.Format.IniFormat), pictures=False)
    w.resize(700, 1900)
    w.show()
    d = reading(**{f"{PLAN_TAGS}.{k}": v for k, v in runner.snapshot(world.t).items()})
    d.update({f"{DOSE}.stat_active": 1.0, f"{DOSE}.state": "running", f"{DOSE}.stat_timed": 1.0,
              f"{DOSE}.rb_rate": 1.02e-9, f"{DOSE}.rb_eta": 45.0, f"{DOSE}.spot": "S1"})
    w.update_telemetry(d)
    app.processEvents()
    sec = w.plan_section
    assert "counted by time" in sec.lbl_title.text() and "left" in sec.lbl_hero.text()
    assert sec.bar.isVisible() and "left of" in sec.bar.format() and 300 < sec.bar.value() < 500
    assert sec.tbl.item(0, 7).text().endswith("left") and sec.tbl.item(1, 7).text() == "~15 min"
    assert "the plan's guess" in sec.tbl.item(1, 7).toolTip()
    assert "Beam time still to do: ≈" in sec.lbl_notes.text()
    assert w.lbl_state.text().startswith("Recording by time") and "the cup's" in w.lbl_eta.text()
    labels = [sec.button_grid.itemAt(k).widget().text() for k in range(sec.button_grid.count())]
    assert "Measure the cup again" in labels
    w.close()

    with open(os.path.join(ui.SHIPPED_PLANS_DIR, "sapphire_cr_timed.json")) as f:
        sapphire = json.load(f)
    dlg = ui.PlanDialog(None, sapphire)
    assert dlg.cb_count.currentData() == "time"
    col = dlg.COLS.index
    row = {dlg.tbl.item(r, 0).text(): r for r in range(dlg.tbl.rowCount())}
    assert dlg.tbl.item(row["S1"], col("Atoms")).text() == "2" and dlg.tbl.item(row["S1"], col("Beam")).text() == "52Cr2-"
    assert dlg.tbl.item(row["S2"], col("keV at 0 V")).text() == "18.3"
    assert dlg.tbl.item(row["S2"], col("keV")).text() == "18.3"
    assert dlg.tbl.item(row["S1"], col("Time")).text() == "2 h 37 min"
    assert dlg.tbl.item(row["S7ref"], col("Time")).text() == "13 min" and dlg.tbl.item(row["S4"], col("Time")).text() == ""
    assert "≈ 6 h 26 min + 5 with none expected" in dlg.lbl_time.text()   # (the O- spots, CrO2-, CrO3-)
    sent, _ = check_plan(dlg.plan())
    came, _ = check_plan(sapphire)
    assert sent.definition() == came.definition()
