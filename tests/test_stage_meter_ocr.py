"""The stage meter's display reader (src/drivers/led_meter_ocr.py), on the bench's own webcam frames and on
drawn ones (src/sim/stage_meter.py).

1. Real stills: the three whole frames sent on 1 December 2026 ("-00.4", "-00.1", "00.3"), a cropped frame
   for each of the 34 values in the first webcam video of that day (13.5 to 17.2 mV) and twelve from the
   second (39.1 to 130.5 mV, the half digit included), each read by a fresh reader.
2. Real updates: two stretches of that video across a change of the last digit (15.4 to 15.3, 14.5 to
   14.3). The frame caught while the meter updates lights both digits' segments, and 4 and 3 (or 5 and 3)
   lit together look like a 9: the reader must refuse it, and the confirmation must never pass a value the
   meter didn't show.
3. Drawn sequences: every digit in every place, the half digit with and without the minus, over range, at
   camera placements (position, size, roll, slant, exposure, blur, noise, JPEG) read in sequence the way
   the service reads them, with a frame caught mid-update before each new value.

No wrong reading, ever. (The bench's frames: tests/data/stage_meter/, labels.json says where each is from.)
"""
import json
import os
import time

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from src.drivers import led_meter_ocr as ocr  # noqa: E402
from src.drivers.led_meter_ocr import ConfirmFilter, LedLayout, LedMeterReader  # noqa: E402
from src.sim.stage_meter import cells_for_text, render_frame, text_for_value  # noqa: E402

DATA = os.path.join(os.path.dirname(__file__), "data", "stage_meter")


def labels():
    with open(os.path.join(DATA, "video", "labels.json")) as f:
        return json.load(f)


def test_the_bench_frames_are_read_right_each_by_a_fresh_reader():
    stills = [("lascar_minus_00.4.jpg", "-00.4"), ("lascar_minus_00.1.jpg", "-00.1"), ("lascar_00.3.jpg", "00.3")]
    stills += [(os.path.join("video", k), v) for k, v in labels()["stills"].items()]
    assert len(stills) == 49
    wrong, refused = [], []
    for name, want in stills:
        r = LedMeterReader().read(cv2.imread(os.path.join(DATA, name)))
        if not r.ok:
            refused.append((name, r.reason))
        elif r.text != want:
            wrong.append((name, want, r.text))
    assert not wrong, wrong
    assert not refused, refused


@pytest.mark.parametrize("name", ["seqA", "seqB"])
def test_a_frame_caught_mid_update_is_refused_and_never_confirmed(name):
    seq = labels()["sequences"][name]
    reader, confirm = LedMeterReader(), ConfirmFilter(3)
    confirmed = []
    for k, e in enumerate(seq):
        r = reader.read(cv2.imread(os.path.join(DATA, "video", e["file"])), now=k / 30.0)
        if r.ok:
            assert not e["update"], f"frame {e['frame']} (mid-update) read as {r.text}"
            assert r.text == e["text"], f"frame {e['frame']}: read {r.text}, the meter showed {e['text']}"
        if confirm.update(r.ok, r.text, r.value, k / 30.0, r.overrange):
            confirmed.append(confirm.text)
    assert confirmed == [seq[0]["text"], seq[-1]["text"]]


def _sequences(n_places, seed, level):
    """Each placement reads a sequence of values, with a mid-update blend before each new value. Returns
    (frames, wrong, refused clean frames, clean frames, wrong values confirmed)."""
    rng = np.random.default_rng(seed)
    digits = [f"{d}{d}.{d}" for d in range(10)]
    pool = digits + ["1" + t for t in digits] + ["-" + t for t in digits] + ["-1" + t for t in digits] + \
        ["1", "-1", "00.0", "-00.0"]
    frames = wrong = refused = confirmed_wrong = clean = 0
    for _ in range(n_places):
        place = dict(centre=(468 + rng.uniform(-60, 60), 664 + rng.uniform(-50, 20)), D=37 * rng.uniform(0.8, 1.25),
                     roll_deg=7 + rng.uniform(-3, 3), italic_k=0.12 + rng.uniform(-0.02, 0.02))
        exposure = 2.6 * (rng.uniform(0.75, 1.3) if level == "realistic" else rng.uniform(0.6, 1.6))
        reader, confirm = LedMeterReader(), ConfirmFilter(3)
        seq = [text_for_value(rng.uniform(-30, 30))] + list(rng.choice(pool, 10, replace=False))
        prev = None
        for want in seq:
            shots = [] if prev is None else [(want, prev, float(rng.uniform(0.25, 0.75)))]    # caught updating
            shots += [(want, None, 0.0)] * 4
            for text, other, blend in shots:
                frame = render_frame(text, rng=rng, exposure=exposure * rng.uniform(0.95, 1.05), blend_with=other,
                                     blend=blend, noise=2.5 * rng.uniform(0.5, 2.0),
                                     jpeg_quality=int(rng.uniform(60, 95)), blur_px=1.7 * rng.uniform(0.8, 1.2),
                                     **place)
                r = reader.read(frame, now=frames / 15.0)
                frames += 1
                if other is None:
                    clean += 1
                    refused += not r.ok
                    wrong += bool(r.ok and r.text != text)
                if confirm.update(r.ok, r.text, r.value, frames / 15.0, r.overrange) and \
                        confirm.text not in (text, other):
                    confirmed_wrong += 1
            prev = want
    return frames, wrong, refused, clean, confirmed_wrong


def test_drawn_displays_every_digit_sign_and_over_range():
    """Four placements, one of them a dim, small display that refuses many frames: never a wrong reading."""
    frames, wrong, refused, clean, confirmed_wrong = _sequences(4, seed=5, level="realistic")
    assert wrong == 0 and confirmed_wrong == 0
    assert refused <= 0.15 * clean, f"{refused} of {clean} clean frames refused"


@pytest.mark.slow
@pytest.mark.timeout(600)           # (a minute or two each)
@pytest.mark.parametrize("places, seed, level, most_refused", [(24, 5, "realistic", 0.10), (12, 9, "harsh", 0.20)])
def test_drawn_displays_at_many_camera_placements(places, seed, level, most_refused):
    """The harsh set (up to a heavily overexposed, blurred display) is there to show nothing wrong gets
    through: refusing more of it is the right answer."""
    frames, wrong, refused, clean, confirmed_wrong = _sequences(places, seed, level)
    assert wrong == 0 and confirmed_wrong == 0
    assert refused <= most_refused * clean, f"{refused} of {clean} clean frames refused"


def test_a_reader_learns_the_pose_and_hands_it_on():
    frame = render_frame("12.3", rng=np.random.default_rng(3))
    reader = LedMeterReader()
    for k in range(5):
        assert reader.read(frame, now=k).text == "12.3"
    memory = reader.remember()
    assert set(memory) == {"roll", "k", "D"} and abs(memory["roll"] - 7.0) < 2.0
    started = time.perf_counter()
    assert LedMeterReader(memory=memory).read(frame, now=0).text == "12.3"
    assert time.perf_counter() - started < 2.0


def test_nothing_lit_is_refused_not_guessed():
    blank = np.full((720, 1280, 3), 90, np.uint8)
    r = LedMeterReader().read(blank)
    assert not r.ok and r.text is None and r.reason


def test_the_confirmation_needs_frames_in_a_row():
    c = ConfirmFilter(3)
    assert not c.update(True, "12.3", 12.3, 0.0) and not c.update(True, "12.3", 12.3, 0.1)
    assert c.update(True, "12.3", 12.3, 0.2)
    assert (c.text, c.t0, c.t_conf, c.seq) == ("12.3", 0.0, 0.2, 1)
    assert not c.update(True, "12.4", 12.4, 0.3) and not c.update(False, None, None, 0.4)    # a refusal breaks it
    assert not c.update(True, "12.4", 12.4, 0.5) and not c.update(True, "12.4", 12.4, 0.6)
    assert c.text == "12.3" and c.t_conf == 0.2                       # (the accepted one goes stale by time)
    assert c.update(True, "12.4", 12.4, 0.7) and c.t0 == 0.5 and c.seq == 2


def test_what_the_meter_shows_for_a_value():
    layout = LedLayout()
    assert [text_for_value(v, layout) for v in (0.04, 12.34, -0.4, 150.0, 199.94, 199.96, 250.0, -250.0)] == \
        ["00.0", "12.3", "-00.4", "150.0", "199.9", "1", "1", "-1"]
    assert cells_for_text("-1", layout)[0][0] == "bcg"
    assert cells_for_text("123.4", layout)[0] == ["bc", "abdeg", "abcdg", "bcfg"]


def test_without_opencv_making_a_reader_says_how_to_install_it(monkeypatch):
    monkeypatch.setattr(ocr, "cv2", None)
    with pytest.raises(ocr.MissingOpenCV, match="pip install opencv-python-headless"):
        LedMeterReader()
