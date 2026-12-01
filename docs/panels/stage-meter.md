# Stage Meter

The **Stage Meter** panel shows the beam current landing on the sample and records doses (fluence). The current is measured by a panel meter across a resistor in the sample's bias lead, and a webcam reads the meter's display. The stage meter service (`service_stage_meter`) does the reading and the counting; the panel shows what it publishes and sends it commands, so a dose goes on counting while the panel is closed or the HMI is restarted.

![The Stage Meter panel during a dose: the current read off the meter with the camera's view of its digits, the trend, the dose being recorded and the recent doses](../images/panel-stage-meter.png)

## What it shows

**1. Stage current** has a status chip, the current in nA (µA above 1000 nA), the display and the resistor under it, the frame rate and the share of frames read, and the camera's view of the digits.

| Chip | Colour | Meaning |
|---|---|---|
| **READING** | green | The display is being read: the current is live. |
| **DISPLAY NOT READ** | amber | Frames arrive, but the display can't be read with confidence. The line under the current says for how long, and why (the reader's verdict on the latest frame). The last reading is shown greyed. See [When the display isn't read](#when-the-display-isnt-read). |
| **OVER RANGE** | red | More than the meter's full scale (199.9 mV, 393 nA with 509 kΩ). The current shows as `> 392.7 nA`. Not counted. |
| **NO CAMERA** | red | The webcam isn't delivering frames: unplugged, or in use by another program. The service opens it again every 2 s. |
| **NOT READING: OpenCV missing on this PC** | red | See [OpenCV on the lab PC](#opencv-on-the-lab-pc). |
| **OFFLINE: no data from the stage meter service** | dashed outline | `service_stage_meter` isn't publishing. The last reading is shown greyed, with when it was read. |

In the simulator the chip says **READING (SIMULATED)**.

The camera's view is a crop of the frame around the display, enlarged, with the reader's model drawn on it: each segment's probe green when lit, grey when dark, red when unclear, and underneath what was read (with the fit and the margin, below) or why the frame was refused.

**2. Trend** draws the current over the last 2 min, 10 min, 30 min or 2 h (**Span**), with the dark current as a dashed line. Gaps are where the display wasn't read. The panel keeps the trend while it is hidden behind another tab; it starts again empty when the HMI starts (the data viewer has the whole record).

**3. Dose** is the description of the dose (the spot, the species, the area and the target), the dark current, the buttons, and while a dose runs its state, fluence, progress to the target, time to target, the beam current it is counting (dark subtracted, over the last 30 s), the charge, and the elapsed, counted and paused times. A warning line says when the display was unreadable or over range during the dose, and how much charge that probably missed.

**4. Recent doses** lists the last ten doses in the fluence log, newest first: when each ended, the spot, the species, the fluence, the charge and its status (complete, or aborted in amber). **Open the log folder** opens `data/fluence/`.

## Controls

| Control | What it does |
|---|---|
| **Full view** | The camera's whole frame, refreshed every 2 s while it is open, with a yellow box where the display was found. For aiming the camera. |
| **Snapshot** | Saves the frame and what was read from it in `data/stage_meter/snapshots/`. For a frame worth looking at later. |
| **Find display** | Searches the whole frame for the display afresh. After moving the camera. |
| **Calibrate...** | The calibration against the Keithley 6221: see [Calibrating](#calibrating-against-the-keithley-6221). |
| **Spot**, **Species**, **atoms/ion**, **charge/ion** | What is implanted where. **atoms/ion** is 2 for Si2⁻: each ion puts two atoms in. **charge/ion** is the ion's charge in e (1 for negative ions). |
| **Aperture** × **M**, round or square | The spot is the aperture's image: its size times the magnification at the bias (0.792 at +30 kV, 1.0 at 0 V, from the suppressor-stage optics). The area is worked out from these and shown beside **Area**. |
| **Area (cm²)** | Leave it empty to use the aperture's image; type an area to use that instead. |
| **Target (cm⁻²)** | The fluence to stop at, such as `1e15`. Empty: no target. |
| **Bias**, **Notes** | For the record. |
| **Measure dark** | Averages the current over the time beside it (10 s), with the beam blanked, and uses it as the dark current. |
| **Start** | Starts recording a dose with the description above. If the display isn't being read it asks first: nothing is counted until it is. The description is kept for next time. |
| **Pause** / **Resume** | Stops counting and carries on, keeping the dose. |
| **Stop & log** | Finishes the dose and writes it to the fluence log, after asking. |
| **Abort** | The same, marked aborted. An aborted dose is still logged. |

The description can't be changed while a dose runs. Starting a second dose while one runs is refused. **Pause** and **Stop & log** count on for 0.8 s after they are pressed, because the meter shows the beam up to one update (0.4 s) late: blank the beam, then press.

## Recording a dose

1. Bring the bias up and let it settle for a few minutes: the leakage current falls for a while after each change (see [The dark current](#the-dark-current)).
2. Fill in the description: spot, species, atoms per ion, the aperture and the magnification at the bias (or an area), the target.
3. With the beam blanked, press **Measure dark** and wait for it (the line beside it counts down, then shows the dark current with its spread).
4. **Start**, then unblank the beam. The panel shows the fluence, the progress and the time to the target.
5. At the target the alarm `Dose target reached` sounds and the panel flashes **TARGET REACHED**. Blank the beam, then press **Stop & log**.
6. With the beam still blanked, **Measure dark** again. If it differs much from the first, the dose's dark subtraction was out by about the difference times the dose's time: note it.

While a dose runs and the meter can't be read (no camera, the display not read, over range), nothing is counted: the time is booked as a gap, with an estimate of the charge missed, and after 3 s the alarm `Dose of spot '<spot>' not being counted ...` sounds. A dose survives a restart of the service: it comes back paused, the time the service was down booked as a gap, and an event says so. Press **Resume** to go on.

The fluence is

    fluence (atoms/cm²) = (Q − I_dark × t) / (|q| e) × atoms per ion / area

where Q is the charge counted and t the time counted.

## Calibrating against the Keithley 6221

The service turns the display into a current as `I = polarity × (display − offset) / R`, with R = 509 kΩ and no offset to begin with. **Calibrate...** fits R and the offset to points measured with the Keithley 6221:

1. Take the meter, its resistor and its capacitor to the bench, at ground: never calibrate on the HV circuit.
2. Drive the 6221 through the resistor at a few currents across the beam's range (0, 50, 100, 200 nA, say).
3. After each, type the current and press **Capture display** (the mean of the display over the last 5 s), or type the display reading.
4. **Fit**. The fit shows the slope, the offset and the largest residual. With polarity +1 a current into IHI reads positive; if the display falls as the current rises, choose the other polarity.
5. **Save**. The service keeps the result, with the points, the note and the date, as this PC's lab settings for `stage_meter_config.json` (in `config/lab/`), so software updates never touch it.

The calibration is refused while a dose runs.

## The meter and its wiring

The meter is a Lascar EM32-1B-LED: 3½ digits, red LEDs, 200 mV full scale, 2.5 readings a second. Its decimal point jumper is set for XX.X mV and its CAL trimmer adjusted against the 6221 so that it shows true mV. Across 509 kΩ, 1 mV is 1.96 nA and the 0.1 mV step is 0.2 nA.

As wired on 1 December 2026, its positive terminal (IHI) goes to the supply side of the resistor and its negative terminal (ILO, tied to the meter's 0 V by jumper J2) to the feedthrough. A negative-ion beam landing on the sample then reads positive: polarity +1.

> [!WARNING]
> The meter, its battery and their leads float at the sample's bias. Switch the bias supply off and earth the circuit before touching any of them.

A sample arc puts most of the bias across the resistor and the meter, whose inputs are rated for 60 V. A gas discharge tube across the resistor protects it, and a film capacitor across it (R × C of 0.3 to 0.5 s) keeps the supply's ripple off the display.

### The dark current

With the beam off, the meter still reads whatever leaks from the feedthrough side of the resistor to ground: the cable, the feedthrough, the stage's insulation, and with the present wiring the meter, its battery and their leads too (they sit on the feedthrough side, so their own leakage is counted). Swapping the meter's two leads moves the meter to the supply side, where its leakage is no longer counted; a beam then reads negative, so set the polarity to −1 in the calibration.

On 1 December 2026 the leak grew in proportion to the bias up to about 20 kV, 0.40 mV per kV (about 1.3 TΩ), and then settled lower over a few minutes: 8.0 mV (15.7 nA) at 24 kV. A leak that jumps around by tens of percent between readings is partial discharge and has to be fixed before implanting: the dark subtraction can't follow it.

## The camera

- 1280 × 720 at 30 frames a second (MJPG), fixed focus; the service reads 15 of them a second. The settings are in `config/stage_meter_config.json` (`camera`), changed in the config editor.
- Keep the whole display well inside the frame, the digits sharp and the meter's window free of glare. **Full view** shows what the camera sees. On 1 December 2026 the display sat at the bottom edge of the frame, where a small knock could put it out of view.
- Lock the exposure if the camera allows it (`camera.auto_exposure` and `camera.exposure`; on DirectShow often 0.25 for manual and an exposure such as −6). Overexposed digits are fine; a dark room with automatic exposure can make them bloom.
- The reader searches the whole frame and learns where the display is, how the camera is rolled and how big the digits are, and keeps that in `data/stage_meter/reader_state.json`, so after a restart it reads at once. If other red lights are in view, set `reader.search_roi` to the part of the frame to search, as fractions: `[x0, y0, x1, y1]`.
- Only one program can use the camera: close the Windows Camera app.

## When the display isn't read

The line under the current gives the reader's verdict on the latest frame:

| Verdict | What it means | What to do |
|---|---|---|
| `no display found (nothing red and lit)`, `display too faint`, `no digits in the lit region` | Nothing red and bright enough in the search region. | The meter off, the display out of view or covered: **Full view**. |
| `a segment is unclear (margin <m>, needs <n>)` | A segment is neither clearly on nor clearly off. Normal for the odd frame caught while the meter updates; all the time, it is glare, blur or a display at the edge of the frame. | Shade the meter's window; check the focus; re-aim. |
| `not a legal pattern: <digits>`, `the image does not match the reading (fit <f>)` | What was read isn't a legal display, or doesn't explain the image. | As above. |
| `digit size <a> px against <b> px before`, `implausible digit size (<a> px)` | The display seems to have changed size: the camera was moved, or something else red is in view. | **Find display**; if other red lights are in view, set `reader.search_roi`. |

A refused frame is never guessed: the last reading is held until a new one is confirmed, and goes stale (not counted) after 1.5 s without being seen again.

## How a reading is made, and how far to trust it

Each frame is read on its own: the reader finds the display, straightens the digits, and checks seven probes per digit (`src/drivers/led_meter_ocr.py` has the details). A frame is refused unless every segment is clearly on or off, every digit is a legal pattern, and the display drawn from the reading matches the image. The margin a frame needs rises with the recent frames' margins, which refuses most frames caught while the meter updates: the segments then switching are half lit, and 4 and 3 lit together look like a 9. A new value counts only when three frames in a row agree, which catches the rest.

Checked on the bench's own videos of 1 December 2026: of 4,030 frames (13.7 to 17.2 mV), every frame was read except 33, all at moments when the meter was updating; of 739 frames of a noisy 34 to 130 mV leak, all but 9, again at updates. No reading was ever confirmed that the meter didn't show. The tests (`tests/test_stage_meter_ocr.py`) read 49 labelled frames from those videos, two recorded updates, and drawn displays covering every digit, the half digit, the sign and over range.

## OpenCV on the lab PC

The service needs OpenCV to read the camera. It isn't in `requirements.txt` (a new package there stops the launcher installing an update), so install it once by hand. In a command window, with the project's Python (shown at the bottom of the launcher as `python.exe`):

    <python> -c "import cv2; print(cv2.__version__)"

If that prints a version, nothing to do. If it says `No module named 'cv2'`:

    <python> -m pip install opencv-python-headless

then restart `service_stage_meter` in **Service Manager**. Installing it while the services run is fine: nothing has it open. Until then the service runs, says that OpenCV is missing, and still takes dose commands (counting nothing).

## Files

| File | What it holds |
|---|---|
| `data/fluence/fluence_log.csv` | One row per dose: spot, species, atoms and charge per ion, bias, aperture, magnification, area, target, fluence, charge, dark current, mean current, times, gaps, over range, the calibration used, notes. Opens in Excel; close it there before a dose ends, or Windows won't let the service add the row (the record is then kept in `data/fluence/unsaved/`, and an event says so). |
| `data/fluence/readings/<record>_<spot>.csv` | Each dose's readings: time, display, current. |
| `data/stage_meter/readings/readings_<day>.csv` | Every confirmed reading, and when the display became unreadable or readable again. |
| `data/stage_meter/snapshots/` | **Snapshot**'s frames, each with what was read. |
| `data/fluence/active_dose.json` | The dose running, saved every 2 s, for a restart. |

The logger records `ion_beam.endstation.stage_meter.rb_current`, `rb_display`, `stat_valid`, `stat_overrange`, `stat_no_camera`, `rb_read_rate`, and the dose's `ion_beam.endstation.dose.rb_charge`, `rb_fluence`, `rb_progress`, `rb_rate`, `rb_dark_current` and its flags, with the rest of the telemetry: the data viewer plots them. In the simulator, `data_sim/` instead of `data/`.

## Things to know

- The panel only sends commands: closing it, or the HMI, doesn't stop a dose. Another HMI shows the same dose.
- In the simulator, the meter shows the simulated beam while the Faraday cup is out of the beam path, plus 1.2 nA of leakage; the faults `stage_meter_no_camera` and `stage_meter_dark` take the camera away or darken the display (see [The simulator](../how-it-works/simulator.md)).
- The service can read a recording, to check the reader on it: `python src/services/service_stage_meter.py --video <file>.mp4` prints each new reading; `--image <file>.jpg` reads one frame.

## See also

- [Faraday Cup & SMU](faraday-cup-smu.md)
- [Alarms](alarms.md)
- [Services and messaging](../how-it-works/services.md)
- [Configuration files and the config editor](../engineering/configuration.md)
- [Messages and what they mean](../messages.md)
