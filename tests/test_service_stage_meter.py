"""The stage meter service (src/services/service_stage_meter.py) on drawn webcam frames (src/sim/stage_meter.py):
the current it reads, doses counted and logged, what it refuses, the calibration saved as this PC's lab settings,
the camera lost during a dose (and the alarm flag), a restart in the middle of a dose, the pictures, a PC
without OpenCV, and a spot plan carried out through its commands (the Faraday cup's current published as the
SMU's telemetry would be)."""
import csv
import json
import os
import threading
import time

import orjson
import pytest
import zmq

pytest.importorskip("cv2")

from src.core import commands as C  # noqa: E402
from src.core import lab_config  # noqa: E402
from src.core.network_map import (TOPIC_SMU_DATA, ZMQ_PORT_SMU_PUB, ZMQ_PORT_STAGE_METER_IMG,  # noqa: E402
                                  ZMQ_PORT_STAGE_METER_PUB)
from tests.service_harness import ServiceThread, TelemetryTap  # noqa: E402

METER = "ion_beam.endstation.stage_meter"
DOSE = "ion_beam.endstation.dose"
SPEC = {"spot": "A3", "species": "28Si-", "aperture_mm": 1.4, "magnification": 0.792, "target_cm2": 1e15}


class World:
    """The beam on the sample and the faults, for the drawn camera; with a spot plan (on_stage), the beam reaches
    the sample only while the plan says the stage is in, and the cup behind it otherwise."""

    def __init__(self):
        self.beam = 0.0
        self.faults = set()
        self.svc = None
        self.on_stage = False

    def stage_current(self):
        if not self.on_stage:
            return self.beam
        inserted = self.svc is not None and self.svc.plan.stage in ("inserted", "moving")
        return self.beam if inserted else 0.0

    def cup_current(self):
        inserted = self.svc is not None and self.svc.plan.stage in ("inserted", "moving")
        return 0.0 if inserted else self.beam


class FakeSmuPublisher:
    """The SMU service's telemetry: the cup's current, settled, ten times a second."""

    def __init__(self, world):
        self.world, self.running = world, True
        self.sock = zmq.Context.instance().socket(zmq.PUB)
        self.sock.setsockopt(zmq.LINGER, 0)
        C.bind_retrying(self.sock, ZMQ_PORT_SMU_PUB)
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while self.running:
            self.sock.send_multipart([TOPIC_SMU_DATA, orjson.dumps({
                "ion_beam.beamline.faraday.smu.rb_current": -self.world.cup_current(),
                "ion_beam.beamline.faraday.smu.stat_range_settled": 1.0, "timestamp": time.time()})])
            time.sleep(0.1)
        self.sock.close(0)

    def stop(self):
        self.running = False
        self.t.join(2)


@pytest.fixture
def world():
    return World()


@pytest.fixture
def stack(world, tmp_path, monkeypatch):
    monkeypatch.delenv("SINDIE_SIMULATE", raising=False)
    from src.services.service_stage_meter import StageMeterService
    from src.sim.stage_meter import FakeCamera

    def make(**kw):
        def camera(cfg):
            return FakeCamera(cfg, beam=world.stage_current, faults=lambda: world.faults, seed=1)
        svc = StageMeterService(make_source=camera, state_dir=str(tmp_path / "stage_meter"),
                                fluence_dir=str(tmp_path / "fluence"), **kw)
        svc.cfg["frames_per_s"] = 12.0
        return svc
    started = []

    def start():
        svc = make()
        world.svc = svc
        started.append(ServiceThread(svc))
        return svc
    tap = TelemetryTap(ZMQ_PORT_STAGE_METER_PUB, prefix=METER)
    client = C.CommandClient(default_timeout=3.0)
    yield start, tap, client
    client.close()
    for runner in started:
        runner.stop()
    tap.close()
    lab = lab_config.lab_path("stage_meter_config.json")
    if os.path.exists(lab):
        os.remove(lab)


def request(client, tag, value, wait=3.0):
    """The reply (after a restart of the service the client's connection takes up to a second to come back)."""
    deadline = time.time() + wait
    while True:
        r = client.request("stage_meter", tag, value)
        if r["status"] != C.UNREACHABLE or time.time() > deadline:
            return r
        time.sleep(0.2)


def reading(tap, amps, timeout=10.0):
    return tap.wait_for(lambda d: d[f"{METER}.stat_valid"] == 1.0 and
                        abs(d[f"{METER}.rb_current"] - amps) < 0.25e-9, timeout=timeout)


def test_reads_the_current_off_the_display(stack, world):
    start, tap, client = stack
    world.beam = 100e-9
    svc = start()
    d = reading(tap, 101.2e-9)                          # (and the drawn meter's 1.2 nA of leakage)
    assert d[f"{METER}.rb_display"] == pytest.approx(101.2e-9 * 509e3 * 1e3, abs=0.1)
    assert d[f"{METER}.display_text"] == "51.5" and d[f"{METER}.status"] == ""
    assert d[f"{METER}.stat_no_camera"] == 0.0 and d[f"{METER}.stat_overrange"] == 0.0
    assert d[f"{METER}.permit"] == 1.0 and d[f"{DOSE}.permit"] == 1.0
    world.beam = 500e-9                                  # past the 393 nA full scale
    d = tap.wait_for(lambda d: d[f"{METER}.stat_overrange"] == 1.0, timeout=5)
    assert d[f"{METER}.rb_current"] is None and d[f"{METER}.stat_valid"] == 0.0 and "over range" in d[f"{METER}.status"]
    readings = os.path.join(svc.state_dir, "readings", f"readings_{time.strftime('%Y%m%d')}.csv")
    with open(readings, newline="") as f:
        rows = list(csv.DictReader(f))
    assert any(r["display"] == "51.5" for r in rows) and any(r["status"] == "over range" for r in rows)


def test_a_dose_is_counted_and_logged(stack, world):
    start, tap, client = stack
    world.beam = 60e-9
    svc = start()
    reading(tap, 61.2e-9)
    assert request(client, f"{DOSE}.cmd_set_dark", 1.2e-9)["status"] == C.OK
    r = request(client, f"{DOSE}.cmd_start", SPEC)
    assert r["status"] == C.OK and "started" in r["reason"]
    tap.wait_for(lambda d: d[f"{DOSE}.state"] == "running" and d[f"{DOSE}.stat_counting"] == 1.0, timeout=3)
    time.sleep(4.0)
    r = request(client, f"{DOSE}.cmd_stop", "complete")
    assert r["status"] == C.OK and "stopping" in r["reason"]
    d = tap.wait_for(lambda d: d[f"{DOSE}.stat_active"] == 0.0 and d[f"{DOSE}.last_record"], timeout=4)
    rec = d[f"{DOSE}.last_record"]
    beam_s = float(rec["beam_s"])
    assert rec["spot"] == "A3" and rec["status"] == "complete" and float(rec["gap_s"]) < 0.5
    assert float(rec["charge_uC"]) == pytest.approx(60e-9 * beam_s * 1e6, rel=0.02)
    assert float(rec["fluence_cm2"]) == pytest.approx(float(rec["charge_uC"]) * 1e-6 / 1.602176634e-19
                                                      / float(rec["area_cm2"]), rel=1e-3)
    with open(os.path.join(svc.recorder.dir, "fluence_log.csv"), newline="") as f:
        assert [row["spot"] for row in csv.DictReader(f)] == ["A3"]


@pytest.mark.parametrize("tag, value, words", [
    (f"{DOSE}.cmd_start", {"spot": " "}, "give the spot a name"),
    (f"{DOSE}.cmd_start", "A3", "must be described"),
    (f"{DOSE}.cmd_start", dict(SPEC, area_cm2=-1), "area"),
    (f"{DOSE}.cmd_pause", True, "no dose is running"),
    (f"{DOSE}.cmd_resume", True, "no dose is paused"),
    (f"{DOSE}.cmd_stop", "complete", "no dose is being recorded"),
    (f"{DOSE}.cmd_stop", "finished", "'complete' or 'aborted'"),
    (f"{DOSE}.cmd_measure_dark", 1000, "2 to 300 s"),
    (f"{DOSE}.cmd_set_dark", 5e-6, "not a believable dark current"),
    (f"{METER}.cmd_calibration", {"r_shunt_ohm": 10.0}, "between 1 kOhm and 10 GOhm"),
    (f"{METER}.cmd_calibration", {"r_shunt_ohm": 509e3, "polarity": 2}, "+1 or -1"),
    (f"{METER}.cmd_calibration", {"r_shunt_ohm": 509e3, "offset_V": 0.2}, "within +/-50 mV"),
    (f"{METER}.cmd_teleport", 1, "unsupported command"),
])
def test_refusals_say_why(stack, tag, value, words):
    start, tap, client = stack
    start()
    tap.wait_for(lambda d: f"{METER}.stat_valid" in d, timeout=5)
    r = request(client, tag, value)
    assert r["status"] == C.REJECTED and words in r["reason"], r


def test_one_dose_at_a_time_and_no_calibrating_during_one(stack, world):
    start, tap, client = stack
    world.beam = 20e-9
    start()
    reading(tap, 21.2e-9)
    assert request(client, f"{DOSE}.cmd_start", SPEC)["status"] == C.OK
    r = request(client, f"{DOSE}.cmd_start", dict(SPEC, spot="B1"))
    assert r["status"] == C.REJECTED and "stop it first" in r["reason"]
    r = request(client, f"{METER}.cmd_calibration", {"r_shunt_ohm": 510e3, "offset_V": 0.0, "polarity": 1})
    assert r["status"] == C.REJECTED and "before or after it" in r["reason"]
    assert request(client, f"{DOSE}.cmd_stop", "aborted")["status"] == C.OK


def test_the_calibration_is_saved_as_this_pcs_lab_settings(stack, world):
    start, tap, client = stack
    world.beam = 50e-9
    start()
    reading(tap, 51.2e-9)
    cal = {"r_shunt_ohm": 512000.0, "offset_V": 0.0002, "polarity": 1, "points": [[0, 0.2], [100, 51.4]],
           "note": "6221 on the bench"}
    r = request(client, f"{METER}.cmd_calibration", cal)
    assert r["status"] == C.OK and "512.000 kOhm" in r["reason"]
    with open(lab_config.lab_path("stage_meter_config.json")) as f:
        lab = json.load(f)
    assert set(lab) == {"r_shunt_ohm", "offset_V", "calibration"}          # only what differs (polarity is +1)
    assert lab["calibration"]["points"] == [[0.0, 0.2], [100.0, 51.4]] and lab["calibration"]["date"]
    d = tap.wait_for(lambda d: d[f"{METER}.cal_r_shunt_ohm"] == 512000.0, timeout=3)
    assert d[f"{METER}.cal_note"] == "6221 on the bench" and d[f"{METER}.cal_offset_V"] == 0.0002
    reading(tap, 51.2e-9)                                 # (the drawn meter follows the calibration too)


def test_losing_the_camera_during_a_dose_is_flagged_and_booked_as_a_gap(stack, world):
    start, tap, client = stack
    world.beam = 80e-9
    start()
    reading(tap, 81.2e-9)
    assert request(client, f"{DOSE}.cmd_start", SPEC)["status"] == C.OK
    time.sleep(1.0)
    world.faults.add("stage_meter_no_camera")
    d = tap.wait_for(lambda d: d[f"{DOSE}.stat_not_counting"] == 1.0, timeout=10)
    assert d[f"{METER}.stat_no_camera"] == 1.0 and d[f"{METER}.rb_current"] is None
    assert "not being counted" in d[f"{DOSE}.not_counting_reason"] and "no frames" in d[f"{DOSE}.not_counting_reason"]
    world.faults.clear()
    d = tap.wait_for(lambda d: d[f"{DOSE}.stat_counting"] == 1.0 and d[f"{DOSE}.stat_not_counting"] == 0.0,
                     timeout=10)
    assert d[f"{DOSE}.rb_gap_time"] > 3.0
    world.faults.add("stage_meter_dark")                  # frames, but the display can't be read
    d = tap.wait_for(lambda d: d[f"{DOSE}.stat_not_counting"] == 1.0, timeout=10)
    assert d[f"{METER}.stat_no_camera"] == 0.0 and "display not read" in d[f"{METER}.status"]
    world.faults.clear()
    assert request(client, f"{DOSE}.cmd_stop", "complete")["status"] == C.OK


def test_a_dose_carries_on_after_a_restart_of_the_service(stack, world):
    start, tap, client = stack
    world.beam = 40e-9
    svc = start()
    reading(tap, 41.2e-9)
    assert request(client, f"{DOSE}.cmd_start", SPEC)["status"] == C.OK
    time.sleep(2.5)
    svc.stop()                                            # (the service manager restarting it)
    time.sleep(1.0)
    start()
    d = tap.wait_for(lambda d: d[f"{DOSE}.state"] == "paused", timeout=8)
    assert d[f"{DOSE}.spot"] == "A3" and d[f"{DOSE}.rb_charge"] > 0.08e-6
    assert any("restarted" in n for n in d[f"{DOSE}.notes"])
    assert request(client, f"{DOSE}.cmd_resume", True)["status"] == C.OK
    tap.wait_for(lambda d: d[f"{DOSE}.state"] == "running", timeout=3)
    assert request(client, f"{DOSE}.cmd_stop", "aborted")["status"] == C.OK


def test_pictures_of_the_display_and_of_the_whole_frame(stack, world):
    start, tap, client = stack
    world.beam = 30e-9
    start()
    sub = zmq.Context.instance().socket(zmq.SUB)
    sub.setsockopt(zmq.SUBSCRIBE, b"")
    sub.setsockopt(zmq.LINGER, 0)
    sub.connect(ZMQ_PORT_STAGE_METER_IMG)
    try:
        reading(tap, 31.2e-9)
        kinds = {}
        assert request(client, f"{METER}.cmd_full_frame", True)["status"] == C.OK
        deadline = time.time() + 5
        while time.time() < deadline and len(kinds) < 2:
            if sub.poll(200):
                topic, header, jpg = sub.recv_multipart()
                h = orjson.loads(header)
                kinds[h["kind"]] = (h, jpg)
        assert set(kinds) == {"display", "frame"}
        assert kinds["frame"][0]["width"] == 960 and kinds["frame"][1][:2] == b"\xff\xd8"       # a JPEG
        assert kinds["display"][0]["text"] == "15.9"
    finally:
        sub.close(0)


def test_without_opencv_the_service_runs_says_why_and_still_records_doses(stack, monkeypatch):
    from src.drivers import led_meter_ocr as ocr
    monkeypatch.setattr(ocr, "cv2", None)
    start, tap, client = stack
    start()
    d = tap.wait_for(lambda d: d[f"{METER}.stat_no_opencv"] == 1.0, timeout=5)
    assert "pip install opencv-python-headless" in d[f"{METER}.status"] and d[f"{METER}.rb_current"] is None
    assert request(client, f"{DOSE}.cmd_start", SPEC)["status"] == C.OK
    d = tap.wait_for(lambda d: d[f"{DOSE}.stat_not_counting"] == 1.0, timeout=8)
    assert "OpenCV" in d[f"{DOSE}.not_counting_reason"]
    r = request(client, f"{METER}.cmd_snapshot", True)
    assert r["status"] == C.REJECTED and "OpenCV" in r["reason"]
    assert request(client, f"{DOSE}.cmd_stop", "aborted")["status"] == C.OK


PLAN_TAGS = "ion_beam.endstation.dose_plan"


def test_a_spot_plan_through_the_service(stack, world):
    """An unbiased spot: the steps pressed as the panel would, the cup's reading taken from the SMU's telemetry,
    the stage's checked against it, the dose logged with the plan's columns; and the plan's own refusals."""
    start, tap, client = stack
    world.beam, world.on_stage = 100e-9, True
    smu = FakeSmuPublisher(world)
    try:
        svc = start()
        tap.wait_for(lambda d: d[f"{PLAN_TAGS}.loaded"] is False, timeout=5)
        plan = {"name": "bench", "species": "28Si-", "aperture_mm": 1.4, "edge_caliper_mm": 20.0, "park_amu": None,
                "spots": [{"name": "U1", "distance_mm": 6.0, "bias_kV": 0.0, "target_cm2": 2e14}]}
        bad = request(client, f"{DOSE}.cmd_plan_set", dict(plan, spots=[]))
        assert bad["status"] == C.REJECTED and "no spots" in bad["reason"]
        assert request(client, f"{DOSE}.cmd_plan_set", plan)["status"] == C.OK
        assert request(client, f"{DOSE}.cmd_plan_start", True)["status"] == C.OK
        d = tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == "retract", timeout=3)
        assert [b["action"] for b in d[f"{PLAN_TAGS}.buttons"]][0] == "retracted"
        assert d[f"{PLAN_TAGS}.spots"][0]["caliper_mm"] == pytest.approx(26.0)
        assert request(client, f"{DOSE}.cmd_start", SPEC)["status"] == C.REJECTED        # (the plan's doses only)

        def press(step, action, value=None):
            """In a step (once the telemetry shows it, as the panel would), a press."""
            tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == step, timeout=8)
            r = request(client, f"{DOSE}.cmd_plan_action", {"action": action, "step": step, "value": value})
            assert r["status"] == C.OK, r
            return r
        stale = request(client, f"{DOSE}.cmd_plan_action", {"action": "bias_set", "step": "peak"})
        assert stale["status"] == C.REJECTED and "earlier step" in stale["reason"]
        press("retract", "retracted")
        press("bias", "bias_set")
        press("peak", "on_peak")
        d = tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == "insert" and d[f"{PLAN_TAGS}.rb_cup_ref"], timeout=8)
        assert d[f"{PLAN_TAGS}.rb_cup_ref"] == pytest.approx(100e-9, rel=0.01)
        press("insert", "inserted")
        d = tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == "target", timeout=20)
        assert d[f"{DOSE}.stat_target_reached"] == 1.0
        r = request(client, f"{DOSE}.cmd_stop", "complete")
        assert r["status"] == C.REJECTED and "Abort spot" in r["reason"]
        press("target", "retracting")
        press("close_out", "retracted")
        d = tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == "done", timeout=10)
        spot = d[f"{PLAN_TAGS}.spots"][0]
        assert spot["status"] == "done" and abs(spot["closing_check_pct"]) < 3.0
        rec = tap.wait_for(lambda d: d[f"{DOSE}.last_record"], timeout=3)[f"{DOSE}.last_record"]
        assert rec["plan"] == "bench" and rec["mode"] == "direct" and rec["caliper_mm"] == "26.000"
        assert float(rec["fluence_cm2"]) >= 2e14 and rec["source"] == "plan"
        press("done", "finish")
        tap.wait_for(lambda d: d[f"{PLAN_TAGS}.running"] is False, timeout=3)
        saved = json.load(open(os.path.join(svc.state_dir, "dose_plan.json")))
        assert saved["plan"]["spots"][0]["status"] == "done"
    finally:
        smu.stop()


class FakeMagnet:
    """The magnet's service: its telemetry (the readback follows the setpoint at once) and its commands; the beam
    reaches the endstation only on the peak (PEAK_A). refuse: a reason to refuse setpoints (a recipe's lease)."""
    PEAK_A = 23.5

    def __init__(self, world, refuse=None):
        from src.core.network_map import TOPIC_MAGNET_DATA, ZMQ_PORT_MAGNET_CMD, ZMQ_PORT_MAGNET_PUB
        self.world, self.refuse, self.sp, self.running, self.commands = world, refuse, self.PEAK_A, True, []
        self.topic = TOPIC_MAGNET_DATA
        ctx = zmq.Context.instance()
        self.pub, self.router = ctx.socket(zmq.PUB), ctx.socket(zmq.ROUTER)
        for s in (self.pub, self.router):
            s.setsockopt(zmq.LINGER, 0)
        C.bind_retrying(self.pub, ZMQ_PORT_MAGNET_PUB)
        C.bind_retrying(self.router, ZMQ_PORT_MAGNET_CMD)
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def on_peak(self):
        return abs(self.sp - self.PEAK_A) < 0.01

    def _run(self):
        next_pub = 0.0
        while self.running:
            if self.router.poll(20):
                frames = self.router.recv_multipart()
                msg = orjson.loads(frames[-1])
                self.commands.append((msg["tag"], msg["value"], msg.get("origin")))
                status, reason = (C.REJECTED, self.refuse) if self.refuse else (C.OK, "")
                if not self.refuse:
                    self.sp = float(msg["value"])
                self.router.send_multipart(frames[:-1] + [orjson.dumps({"id": msg["id"], "status": status,
                                                                        "reason": reason, "tag": msg["tag"]})])
            if time.time() >= next_pub:
                next_pub = time.time() + 0.1
                self.pub.send_multipart([self.topic, orjson.dumps({
                    "ion_beam.beamline.magnet.sp_actual_current": self.sp,
                    "ion_beam.beamline.magnet.rb_current": self.sp, "timestamp": time.time()})])
        self.pub.close(0)
        self.router.close(0)

    def stop(self):
        self.running = False
        self.t.join(2)


def test_a_plan_counted_by_time_parks_the_beam_through_the_magnet_s_service(stack, world):
    """Sapphire: nothing on the stage meter, the dose the time at the cup's current; at the target the service sets
    the magnet for 27.5 amu itself (origin stage_meter), and the plan moves on to the closing reading."""
    start, tap, client = stack
    world.on_stage = True
    magnet = FakeMagnet(world)
    world.beam_on_peak = 1.0e-9
    world.stage_current = lambda: 0.0                       # (an insulator: no current reaches the stage)
    base_cup = world.cup_current
    world.cup_current = lambda: base_cup() if magnet.on_peak() else 0.0
    world.beam = 1.0e-9
    smu = FakeSmuPublisher(world)
    try:
        start()
        tap.wait_for(lambda d: d[f"{PLAN_TAGS}.loaded"] is False, timeout=5)
        plan = {"name": "sapphire", "species": "52Cr-", "mass_amu": 52.0, "aperture_mm": 1.4, "edge_caliper_mm": 60.0,
                "caliper_inwards": -1, "sample_h_mm": 40.0, "park_amu": 27.5, "count_by": "time",
                "spots": [{"name": "S1", "distance_mm": 30.0, "bias_kV": 0.0, "target_cm2": 3e12, "expected_nA": 1.0}]}
        assert request(client, f"{DOSE}.cmd_plan_set", plan)["status"] == C.OK
        d = tap.wait_for(lambda d: d[f"{PLAN_TAGS}.loaded"] is True, timeout=3)
        assert d[f"{PLAN_TAGS}.count_by"] == "time" and d[f"{PLAN_TAGS}.spots"][0]["time_s"] == pytest.approx(7.4, abs=0.5)
        assert request(client, f"{DOSE}.cmd_plan_start", True)["status"] == C.OK

        def press(step, action, value=None, magnet_to=None):
            tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == step, timeout=8)
            r = request(client, f"{DOSE}.cmd_plan_action", {"action": action, "step": step, "value": value})
            assert r["status"] == C.OK, r
            if magnet_to is not None:                       # (the panel sets the magnet once the press is taken)
                assert client.request("magnet", "ion_beam.beamline.magnet.sp_requested_current",
                                      magnet_to)["status"] == C.OK
            return r
        press("retract", "retracted")
        press("bias", "bias_set")
        tap.wait_for(lambda d: d.get(f"{PLAN_TAGS}.rb_cup"), timeout=5)
        press("peak", "on_peak")
        d = tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == "insert" and d[f"{PLAN_TAGS}.rb_cup_ref"], timeout=15)
        assert d[f"{PLAN_TAGS}.rb_cup_ref"] == pytest.approx(1.0e-9, rel=0.01)
        press("insert", "inserted")
        d = tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == "close_out", timeout=20)
        assert d[f"{PLAN_TAGS}.beam_parked"] is True
        park = d[f"{PLAN_TAGS}.park_A"]
        assert park == pytest.approx((23.5 + 0.223) * (27.5 / 52.0) ** 0.5 - 0.223)
        assert ("ion_beam.beamline.magnet.sp_requested_current", pytest.approx(park), "stage_meter") in \
            [(t, v, o) for t, v, o in magnet.commands]
        rec = tap.wait_for(lambda d: d[f"{DOSE}.state"] == "paused", timeout=3)
        assert rec[f"{DOSE}.rb_fluence"] == pytest.approx(3e12, rel=0.03) and rec[f"{DOSE}.stat_timed"] == 1.0
        press("close_out", "retracted", magnet_to=FakeMagnet.PEAK_A)
        d = tap.wait_for(lambda d: d[f"{PLAN_TAGS}.step"] == "done", timeout=20)
        last = tap.wait_for(lambda d: d[f"{DOSE}.last_record"], timeout=3)[f"{DOSE}.last_record"]
        assert last["mode"] == "time" and float(last["fluence_cm2"]) == pytest.approx(3e12, rel=0.03)
    finally:
        smu.stop()
        magnet.stop()


def test_another_resistor_changes_the_range_and_is_kept_but_not_during_a_dose(stack, world):
    start, tap, client = stack
    world.beam = 100e-9
    start()
    reading(tap, 101.2e-9)
    r = request(client, f"{METER}.cmd_resistor", 100e3)
    assert r["status"] == C.OK and "full scale 1999 nA" in r["reason"]
    d = reading(tap, 101.2e-9)                          # (the drawn meter follows: the same current read back)
    assert d[f"{METER}.cal_r_shunt_ohm"] == 100e3 and d[f"{METER}.full_scale_current"] == pytest.approx(1.999e-6)
    assert d[f"{METER}.rb_display"] == pytest.approx(101.2e-9 * 100e3 * 1e3, abs=0.1)
    assert "resistor changed from 509.000 to 100.000 kOhm" in d[f"{METER}.cal_note"]
    assert lab_config.read("stage_meter_config.json")["r_shunt_ohm"] == 100e3
    for bad in ("x", 10.0, 1e11):
        assert request(client, f"{METER}.cmd_resistor", bad)["status"] == C.REJECTED
    assert request(client, f"{DOSE}.cmd_start", SPEC)["status"] == C.OK
    r = request(client, f"{METER}.cmd_resistor", 509e3)
    assert r["status"] == C.REJECTED and "dose" in r["reason"]
