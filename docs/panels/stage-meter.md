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

**3. Spot plan** carries out a plan of spots one step at a time, with a drawing of the sample: see [Spot plans](#spot-plans). With no plan running it shows where the stage was last said to be, with **Stage in** and **Stage out** to say so.

**4. Dose** is the description of the dose (the spot, the species, the area and the target), the dark current, the buttons, and while a dose runs its state, fluence, progress to the target, time to target, the beam current it is counting (dark subtracted, over the last 30 s), the charge, and the elapsed, counted and paused times. A warning line says when the display was unreadable or over range during the dose, and how much charge that probably missed.

**5. Recent doses** lists the last ten doses in the fluence log, newest first: when each ended, the spot, the species, the fluence, the charge and its status (complete, or aborted in amber). **Open the log folder** opens `data/fluence/`.

## Controls

| Control | What it does |
|---|---|
| **Full view** | The camera's whole frame, refreshed every 2 s while it is open, with a yellow box where the display was found. For aiming the camera. |
| **Snapshot** | Saves the frame and what was read from it in `data/stage_meter/snapshots/`. For a frame worth looking at later. |
| **Find display** | Searches the whole frame for the display afresh. After moving the camera. |
| **Calibrate...** | The calibration against the Keithley 6221: see [Calibrating](#calibrating-against-the-keithley-6221). |
| **Resistor...** | Another resistor across the meter, for another current range: see [Changing the resistor](#changing-the-resistor). |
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

## Spot plans

A spot plan carries out a sample's spots one after another. At each step the panel says what to set (the stage bias, where to put the stage, when to park the beam) and waits for you to confirm it, and it works out which current to count. It exists for the biased stage: a positive bias makes the stage collect slow secondary electrons as well as the beam, as much again or more, so the stage current is no longer the beam current. A plan can also count its doses by time at the cup's current, for a sample that carries no current at all, and park the beam by itself at the end of each spot (see [Counted by time](#counted-by-time-sapphire-any-insulator)).

### The geometry

The sample hangs on the stage, which you move up and down by hand on its actuator, reading its position with a caliper. The Faraday cup is behind the sample. With the stage fully up (retracted) the beam passes below the sample into the cup. Lowered, the sample's bottom edge cuts the beam, and the further down it goes the higher up the sample the beam lands.

So the first spot is the highest one, with the stage furthest in, and each later spot is lower down. When the stage moves with the beam on, the beam sweeps across the sample between the edge and the spot, so it only ever crosses spots still to come, never a finished one. Each such pass is counted against the spots it crosses (**swept n×** in the table, `passes` in the log). At 200 nA, a 1.1 mm spot and 1 mm/s a pass leaves about 1.5 × 10¹⁴ cm⁻²: nothing against 10¹⁷, but worth parking for at 10¹⁵ (see [Parking the beam](#parking-the-beam)).

**The edge reference** is the caliper reading with the sample's edge on the beam's centre. Retract the stage and take the cup's full reading; lower the stage slowly until the cup reads half of it (the panel shows the cup as a percentage of full); measure the actuator and type the reading. A spot *d* mm into the sample is then at caliper *edge + d*, or *edge − d* if the reading shrinks as the stage goes in. Half the cup's current, rather than "starts to fall" or "gone", because the beam is 1.1 to 1.4 mm across. A plan with no edge reference starts by finding it; one you already know can be typed into the plan.

### Which current is counted

- **Unbiased spots** count the stage current, as an ordinary dose does. Each time the stage goes in, its reading is checked against the cup's just before; more than 10 % apart and the panel says so.
- **Biased spots** count the beam current inferred from the stage's:

      I_beam = k × (I_stage − I_dark),    k = I_cup / (I_stage − I_dark)

  k is measured every time the stage goes in: the cup's steady reading just before, and the stage's median over the first 3 s at the spot. The few seconds counted before k is known are counted with it once it is. The dark current, measured at the spot's bias, is subtracted before k is formed.

k holds while the beam keeps its position and shape on the aperture: the cup sees only what passes through the aperture, and the flood most likely comes from the beam striking the aperture plate. **Measure k again** after anything that moves or reshapes the beam (a re-peak, a lens, the source). The panel also asks for it in two cases:

- the stage current, dark subtracted, has moved more than the plan's **drift** (10 %) from its value when k was measured, as a median over 20 s;
- the plan's **every** time (20 min) has passed since k was measured.

The request is a flashing **MEASURE k AGAIN** line in the step, the alarm `Spot plan '<plan>', spot <spot>: measure k again ...`, and the **Measure k again** button highlighted. Nothing pauses or stops: the dose carries on with the k it has until you measure it again (park or press as you start, retract, the cup is read, back in) or press **Later (5 min)**. Set **every** to 0 to be asked on drift alone.

**The closing check.** At the target, retracting with the beam on (or parking, retracting and coming back to the peak) gives a closing cup reading. The count's beam current just before the stage came out, against that reading, is the spot's closing check (**Done** in the table, `closing_check_pct` in the log). It also gives k on the way out, which bounds the last stretch: if k moved one way between its two measurements, the true fluence lies between the stretch counted with either, and the log keeps that range (`fluence_low_cm2`, `fluence_high_cm2`; the live count is one end of it). Measuring k again mid-spot gives the same for the stretch before.

### The dark current on a biased stage

A biased stage collects some flood even when retracted, with the beam going on to the cup. So its dark current is measured with no beam at all: park the beam (the step has **Park the beam**), let the reading settle, then **Measure dark**. The step shows the reading's drift over the last minute and how long ago the bias was set, because the leakage settles for minutes after a change. Setting the bias before the mass scan gives it that time. A dark measured at the same bias within the hour can be used again.

### Parking the beam

With **Park the beam while the stage moves** (at 27.5 amu by default), the beam is taken off the peak whenever the stage moves, and for the dark current. When you confirm the peak, the service keeps the magnet's setpoint and readback. **Park the beam** sets the magnet to the current for 27.5 amu, scaled from that setpoint through the mass calibration:

    I_park = (I_peak + I_off) × √(27.5 / 28) − I_off

and pauses a dose. **Back to the peak** (or **Stage at ... : back to the peak**) sets exactly the peak's setpoint again, and k is measured only once the readback (its median over 1.5 s, since it jitters) is back within 15 mA of the peak's, and 1 s after that. The panel sends the magnet's setpoint itself, once the service has taken the press. `I_off` is the Mass Scan panel's calibration offset, filled in when the plan is made.

Parking adds one thing to k: the beam must come back to what the cup read. Check it once with the stage out: note the cup, park, come back, and compare. Within a percent or so, park; otherwise move with the beam on and let the passes be counted.

### Counted by time (sapphire, any insulator)

A sample that carries no current to the stage (sapphire, any insulator), or a stage meter you don't trust, can't be counted on the stage current. With **Count the dose by: time at the cup's current**, each dose is the time the beam is on the sample at the Faraday cup's current read just before the stage goes in:

    fluence = I_cup × t / (|q| e) × atoms per ion / area

- **The rate** is the cup's mean over 10 s on the spot's peak, the stage retracted, once it is steady (its mean known to 2 %, its two halves within 5 % of each other), counting only readings taken since the step began and since the magnet came back on the peak. Beams down to a few pA count (the SMU resolves far less), so the sub-nA beams of Cr⁻, Cr₂⁻ and CrO⁻ work. A beam too noisy ever to pass as steady offers **Use the mean: ... ± n %** after 12 s: the mean as it is, noted in the record.
- **The dark step is passed over**, and the stage meter isn't used (its readings are still logged with the dose).
- **The clock** starts at **Stage at ... : back to the peak** and stops at once when you park (no meter lag to wait for). The step shows the percentage done and the time left (**39.8 % · 0:49:47 left**), a bar, the rate, the beam time so far of the total, the clock time it ends and the fluence.
- **At the target the beam is parked by itself.** The service sets the magnet for the park mass (the same current **Park the beam** would send) and the clock stops as the setpoint goes. The step then asks for the closing reading: retract, **Stage retracted: back to the peak**, and the cup's reading at the end brackets the dose with the rate it was counted at (`fluence_low_cm2`, `fluence_high_cm2`; the closing check is the counted rate against it). Nobody has to be there at the end: the closing reading can wait until you come back.
- **If the magnet refuses** (a recipe that set the magnet itself holds its lease, or the magnet service isn't running), the beam is still on the sample, so the clock runs on from the moment the setpoint went, and it is tried again 3 s later, three times in all. Then the step says **PARK THE BEAM NOW**, the alarm flag goes up, and **Park** (or **Beam parked**, if you took it off another way) ends the dose then. Parking must be on in the plan; without it nothing takes the beam off and the plan warns of it.
- **Measure the cup again** (park, retract, back to the peak, the cup's new steady reading, park, back in) carries the clock on at the new reading; the stretch before is bracketed by the two readings. **Ask for the cup again every** *m* min prompts it (0: never, as in the sapphire plan).
- **A restart of the stage meter service** shorter than 2 minutes doesn't stop the clock: the beam was left on the spot, so the time it was down is counted, and the step says to check the beam is still there. A longer one comes back paused, as any dose does (the time it was down is a gap, not counted).

The time a spot takes is worked out before it starts: at its beam's latest steady cup reading (**≈**), or the plan's **Expect (nA)** for it (**~**) until its beam has been read, or **?** if neither. The **Time** column of the spots shows it, the spot under way shows what is left, and a spot done shows what it took. The notes under the table add up the beam time still to do (the stage moves and the tuning come on top).

At tens of pA the cup's own zero matters: with the beam parked it should read well under 1 pA, or the rate counts it too.

### The spot size

The stage lens shrinks a biased spot: the model gives M = 0.796 at +30 kV for a 28 keV beam (ray traced; within 1 % of a thin aperture lens scaled to it). The gap hardly matters in the model, because halving it doubles the field and halves the throw (0.787 with 10 mm, 0.796 with 20 mm), but the suppression ring and the field around the aperture plate are in no model, so M is uncertain until two spot sizes are measured.

So a plan counts fluence **per aperture area** (M = 1) by default. A positive bias only shrinks the spot, so each spot then gets at least its target whatever M turns out to be, at the cost of up to 1/M² ≈ 1.6× the time at +30 kV if the model is right. Once M is measured, the fluence on a spot is the one counted / M². The log's `fluence_m1_cm2` is the count per aperture area for every dose, whichever basis it was counted on, so nothing has to be re-run. **Fluence per: the lens model's spot** counts on aperture × M(bias) instead; a spot's measured diameter can be typed in (**Ø given**).

To make a schedule that gives usable results whatever M is:

- put an unbiased reference spot beside a biased one, at the same fluence per aperture area: their two diameters give M, and the unbiased spot needs no lens;
- keep the spots you compare at one bias: a ladder of fluences at one bias keeps its ratios exactly, only its scale moving with M (**Fill...** makes a ladder);
- space spots for the aperture's size, not the model's (the plan's warnings do);
- keep the suppression ring's voltage the same throughout the plan: it is part of the lens.

### The drawing of the sample

The **Spot plan** group draws the sample to scale (its size is set in the plan), with its bottom edge, the edge reference, at the bottom and the caliper reading beside it. Every spot sits on the dashed line the beam travels as the stage moves, drawn at the lens model's size, with a dotted ring at the aperture's size where that is bigger (the size to keep clear while M is unknown). Each is labelled with its caliper reading:

| Drawn | Means |
|---|---|
| hollow, grey | to do |
| bright outline (flashing fill) | under way |
| filled, green, with its fluence | done |
| red, crossed | aborted |
| grey, struck through | skipped |
| `(n× swept)` | the beam crossed it n times as the stage moved with the beam on |
| `D (2 phases, 1 done)` | the phases of one spot, at one place, drawn as one: under way while any phase is, done when all are, with their fluences added |
| hatched above a dashed line | beyond the stage's reach (the plan's **Stage reaches**) |

The red cross is where the beam meets the sample now, as far as your presses tell: at the spot the stage was put at, at the edge while finding it, or below the sample (the beam on the cup) with the stage retracted; grey when the beam is parked. On a plan that moves with the beam on, the shaded stretch from the edge to the spot is what the beam sweeps on the way in and out. **Bigger view...** opens the drawing in a window of its own, as big as you like. The plan editor shows the same drawing of the plan as you edit it.

### Making a plan

**Plan...** opens the editor, also while the plan runs (see [Changing the plan while it runs](#changing-the-plan-while-it-runs)).

| Field | What it is |
|---|---|
| **Name**, **Species**, **Mass**, **atoms/ion**, **charge/ion** | For the records. **Mass** is the species' mass, for the park current. |
| **Aperture**, round or square | The aperture before the stage (1.4 mm). |
| **Beam at 0 V** | The ions' energy with the stage at 0 V (28 keV). The energy on the sample is this plus the bias, and the lens model needs it. |
| **Fluence per** | The aperture's area (M = 1) or the lens model's spot: see [The spot size](#the-spot-size). |
| **Count the dose by** | The stage meter's current, or time at the cup's current: see [Counted by time](#counted-by-time-sapphire-any-insulator). |
| **Edge reference** | The caliper reading at the edge, or empty to find it first. |
| **The caliper reading grows as the stage goes in** | Which way the caliper counts. |
| **Park the beam while the stage moves, at** | See [Parking the beam](#parking-the-beam). |
| **Mass cal. I_off** | The mass calibration's offset, for the park current. |
| **Measure k again at** *n* % **... or every** *m* min | When to ask for k again. |
| **Closing check** | Read the cup once more after each spot. |
| **Dark averaged over** | The dark measurement's length (30 s). |
| **Sample (W × H)**, **Beam crosses at** | The sample's width and height (from its bottom edge, the edge reference), and where the beam crosses it from its left edge (the middle by default), for the drawing and for the warning when a spot would reach past its top. |
| **Stage reaches** | How far up the sample, from its bottom edge, the stage can bring the beam (**not known** by default). Spots beyond it are warned of, and the drawing hatches the rest of the sample. |
| The spots | Each spot's name, its centre's distance from the edge (**Edge→**, into the sample), its bias, its target, its diameter if measured, notes, and its own **Beam** and **amu** if not the plan's (see [Phases and beams](#phases-at-one-place-and-spots-of-their-own-beam)); **Atoms** counted per ion of its beam if not the plan's (2 for Cr₂⁻: its target is then in Cr atoms per cm²), its ions' energy at 0 V (**keV at 0 V**) if another extraction voltage, and the cup current expected on its peak (**Expect (nA)**), for its time until its beam is read. The caliper reading, the energy on the sample, the model's spot size, the beam time at the expected current and the spot's progress are worked out beside them, and the beam time of all the spots to do under the table. Highest first. |

**Fill...** puts a column of spots down the sample: the first spot's distance, the spacing, how many, the bias, the first target and a factor between targets (1 for all the same, 2 for a ladder of doublings). **Shift...** moves every spot still to do up (or down, negative) the sample by the same distance: for a stage that reaches less far, or further, than the plan assumed. **Load...** and **Save as...** keep plans in `data/fluence/plans/`; **Load...** opens [the plans that come with the software](#the-plans-that-come-with-the-software) in `config/spot_plans/` until you have saved one of your own. The editor shows the plan's warnings as you type (spots out of order, spots closer than 0.5 mm edge to edge, a spot within its radius of the edge or reaching past the sample's top, a spot beyond the stage's reach, a biased spot within 5 mm of the bottom edge, where the field at the stage's edge distorts it), with the drawing of the plan beside the spots. **Send to the service** sets the plan; the progress of spots of the same name is kept, unless **Reset the progress** is ticked. **Start plan** begins at the first spot still to do.

### Phases at one place and spots of their own beam

A spot whose fluence goes in at more than one energy (a 58 keV main stage then a 28 keV polish, or a ramp down through the biases) is several rows at the same distance, one per phase, in the order they go in: `D.1` at +30 kV then `D.2` at 0 V, say. Each phase is a spot of its own to the plan (its own dark, k, record and closing check, the stage retracted between them to read the cup at the new bias), but phases at one place aren't counted as swept by one another, the spacing warning leaves them alone, and the drawing shows them as one spot.

A spot can have its own **Beam** (a SIMS standard of 12C- on a silicon plan, say): it goes in the spot's record, and the **Beam on the peak** step names it. Its **amu** is that beam's mass, for the park current. Parking at 27.5 amu suits a 28Si- plan only: a plan of other beams leaves parking off unless the park mass is clear of every one of them.

On a phase at a new bias with no dark measured there, the dark step offers **Scale the dark from ... (ohmic)**: the last dark measured at another bias of the same sign within the hour, scaled by the ratio of the biases (24 nA at +30 kV gives 12 nA at +15 kV). It assumes the leakage is ohmic, which saves a dark per ramp step; measure it when there is time, since the leakage settles for minutes after a change of bias.

### Changing the plan while it runs

**Plan...** works while the plan runs. Change the spots still to do (their place, bias, target, size, beam), add spots, take them out or reorder them, and **Send to the service**. The spot under way can change its target and notes: a dose already counting takes the new target at once. Its place, bias, size and beam can't change once its dose has begun (skip it and add it again changed), nor can it be taken out (skip or abort it first). Spots done keep their results, and **Reset the progress** waits until the plan is stopped. Each change is in the event log: `Spot plan '<plan>' changed while running: added ...; taken out ...; changed ...; reordered`.

Typical uses: measuring the spot sizes after the first spots and typing the measured diameters into **Ø given** for the spots still to do, so their fluence is counted on the spot as it really is; stopping early by taking out the spots there is no time for; or adding a spot to repeat one that went wrong.

### The plans that come with the software

`config/spot_plans/` has the plans made for the enriched-silicon coupon of December 2026 on a 60 mm piece, the stage reaching 40 mm up it:

| File | What it is |
|---|---|
| `coupon_short_overpolish.json` | The single-position coupon: ten spots, 23 rows, from 38 mm down to 11 mm at 3 mm spacing, highest (and most important) first, so the run can stop after any spot. Over-polish 1.5 × 10¹⁸ cm⁻². |
| `coupon_full_overpolish.json` | The same with the full over-polish, 2.25 × 10¹⁸ cm⁻². |
| `sims_standards.json` | The ToF-SIMS standards (12C-, 16O-, 12C14N-, 63Cu-, 28 keV, unbiased), each its own beam, from 8.75 mm down to 2 mm: below the coupon, done after it once the source has the right cathode. No parking. |

The coupon's spots, in order: **D** (the polish: 58 keV then 28 keV at one place), **S075** (D's 58 keV alone, the biased spot size), **P075** (D's 28 keV alone, the unbiased spot size), **R15** (a stepped ramp from 58 to 28 keV), **R15+O** (R15 then over-polished: the sign of the change tells the physics apart), **A58** and **A45** (1.5 × 10¹⁸ at one energy; A45 gives the spot size at +17 kV), **R075** (a ramp alone, half R15's charge), **F** (a lighter main stage and polish), **S075r** (S075 again, the scatter). Each spot's notes say what it is for. They count fluence on the lens model's spot, with the per-aperture count logged as always. Once S075 and P075 (and A45) are measured, type their diameters into **Ø given** for the spots still to do.

The spots' distances assume the stage brings the beam at most 40 mm up the piece from its bottom edge. If it reaches elsewhere, **Shift...** moves them all.

`sapphire_cr_timed.json` is the Cr-in-sapphire run of December 2026: a 40 mm strip, taped at its ends, eleven rows at nine places from 33 mm down to 9 mm at 3 mm spacing, all at 0 V and [counted by time](#counted-by-time-sapphire-any-insulator), parked at 27.5 amu. Its expected currents are the thesis's table of negative-ion beams (Cr + graphite cathode) scaled to the 1.4 mm aperture (× 250/7000, as ²⁸Si⁻ went from 7 µA to 250 nA); the beams not in the table (O⁻, CrO₂⁻, CrO₃⁻) show **?** until read. In order: **S7ref** (Cr⁻ 28 keV, 3 × 10¹⁴), **S7** (the same, then O⁻ at 10.4 kV, three O per Cr at the Cr's depth), **S5** (that O alone), **S8** and **S9** (S7ref and S7 at three times the fluence), **S1** (Cr at 14 keV per atom from Cr₂⁻ at 28 kV, two Cr per ion), and **S4**, **S3**, **S2** (CrO₃⁻, CrO₂⁻ and CrO⁻ at 26.9, 22.6 and 18.3 kV: each one's Cr at S1's 14 keV, with three, two and one O). Masses 84 and 100 are also C₇⁻ and CrC₄⁻ from a graphite cathode, and 48 (O₃⁻) is C₄⁻: CrO₂⁻ and CrO₃⁻ want a carbon-free cathode.

### Running it

Each step shows what to do, the figures that matter for it (the cup, the stage, the magnet, the dark, k, the inferred beam, the drift) and its buttons. A press made just as the step changed is refused (the step it was meant for has gone). Steps with nothing to do are passed over: the stage already retracted, the bias already set, the dark of an unbiased spot.

| Step | What you do | What the panel does |
|---|---|---|
| **Retract the stage** | Raise it fully. **Stage retracted**. | Counts the pass against the spots below if the beam was on. |
| **Set the stage bias** | Set the supply; **Bias at ...**. | Notes the time (the dark settles from then). |
| **Beam on the peak** | Mass scan on the cup, the magnet to the peak; **Magnet on the peak**. | Keeps the magnet's setpoint and readback. |
| **The dark current** (biased) | **Park the beam**, wait for the drift to settle, **Measure dark**. | Averages the stage current; or **Use** a recent one at the same bias. |
| **Insert the stage** | **Back to the peak** if parked; once the cup is steady, **Park before moving in**, lower the stage to the caliper reading shown, then **Stage at ... : back to the peak** (or, not parking, **Stage at ...** as soon as it is there). | Takes the cup's last steady reading; starts the dose; measures k in its first seconds (biased), or checks the stage against the cup (unbiased). |
| **Implanting** | Watch. **Measure k again** when asked or after a retune; **Park (pauses)** to stop the beam for a while. | Counts, watches drift and time. |
| **Measure k again** (3 steps) | Park (or **Retracting now** as you start), retract, **Stage retracted: back to the peak**; once the cup is steady, park, go back in. | Pauses the dose, keeps k on the way out, takes the cup, resumes, measures k. |
| **Target reached** | **Park the beam** (or **Retracting now (closing check)** with the beam on), retract, **Stage retracted: back to the peak**. | Counts until the beam is off the spot; the closing check; logs the spot. |
| **Complete** | Bias off, stage retracted, beam parked; **Finish**. | |

**Skip spot** (before its dose) and **Abort spot** (during it; logged, marked aborted) move on to the next spot. **Stop plan** ends the run, aborting a dose under way; the plan keeps its progress. While a plan runs, the **Dose** group's **Start**, **Stop & log** and **Abort** are for the plan's steps only; **Pause** and **Resume** still work.

The plan and its progress are kept in `data/stage_meter/dose_plan.json`. If the service restarts during a spot's dose, the dose comes back paused and the step asks whether the stage is still at the spot: **Stage still there: carry on** resumes it (asking for k again on a biased spot; with the beam parked, **Back to the peak** resumes it), or **Abort spot**. A dose counted by time carries on through a restart of under 2 minutes (see [Counted by time](#counted-by-time-sapphire-any-insulator)).

When something looks wrong, the step says so in amber:

| Says | What to do |
|---|---|
| `the stage reads ..., +n % off the cup's ... before it went in` (unbiased) | Is the stage at the spot, the bias really off, the beam steady? |
| `k = ...: the stage reads less than the cup did` | The stage isn't fully at the spot, or part of the beam misses the sample. |
| `the stage reads ..., nothing above its dark` | The stage isn't in the beam, or the beam is off. k is measured again. |
| `the magnet reads ..., not back on the peak's ...` | The magnet's setpoint didn't go (a lease, a fault): set it by hand to the peak's setpoint. k waits for it. |
| `the beam swept across spot ..., already done` | The spots aren't highest first. |
| `the magnet isn't being read: parking is off for this spot` | The magnet service isn't publishing; park by hand. |
| `the automatic park failed (...): trying again`, `the beam couldn't be parked by itself (...): ... park it NOW` | Counted by time: the magnet refused the park (a recipe holds it, or its service is down). Park it yourself, or stop the recipe or take control first. |
| `target reached: take the beam off the sample now (...)` | Counted by time with no parking (or no peak taken from the magnet): take the beam off, then **Beam parked**. |
| `the service restarted: the time it was down was counted ...` | Counted by time: check the beam is still on the spot. |
| **Cup** `OUT (the PLC says)` | The PLC says the Faraday cup is out and it reads no beam: insert it. |

### What the log keeps for a plan's spot

As well as an ordinary dose's columns: `plan`, `mode` (`direct`, `ratio`, or `time` when counted by time), `distance_mm`, `caliper_mm`, `gain` (each k measured; empty when counted by time), `fc_nA` (each cup reading used: counted by time, the rates and the closing reading), `closing_check_pct`, `fluence_low_cm2` and `fluence_high_cm2`, `passes`, and `fluence_m1_cm2`. The notes column has the spot's events (the bias, the dark, each k). A log written before these columns were added is renamed `fluence_log_until_<date>.csv` and a new one started.

## Calibrating against the Keithley 6221

The service turns the display into a current as `I = polarity × (display − offset) / R`, with R = 509 kΩ and no offset to begin with. **Calibrate...** fits R and the offset to points measured with the Keithley 6221:

1. Take the meter, its resistor and its capacitor to the bench, at ground: never calibrate on the HV circuit.
2. Drive the 6221 through the resistor at a few currents across the beam's range (0, 50, 100, 200 nA, say).
3. After each, type the current and press **Capture display** (the mean of the display over the last 5 s), or type the display reading.
4. **Fit**. The fit shows the slope, the offset and the largest residual. With polarity +1 a current into IHI reads positive; if the display falls as the current rises, choose the other polarity.
5. **Save**. The service keeps the result, with the points, the note and the date, as this PC's lab settings for `stage_meter_config.json` (in `config/lab/`), so software updates never touch it.

The calibration is refused while a dose runs.

## Changing the resistor

The meter shows at most 199.9 mV, so the resistor across it sets the current range: full scale 199.9 mV / R, in steps of 0.1 mV / R.

| Resistor | Full scale | Step |
|---|---|---|
| 51 kΩ | 3.92 µA | 1.96 nA |
| 100 kΩ | 2.0 µA | 1.0 nA |
| 509 kΩ (as fitted) | 393 nA | 0.196 nA |
| 1 MΩ | 200 nA | 0.1 nA |
| 5.1 MΩ | 39 nA | 0.02 nA |

To change it, switch the bias off and earth the circuit, fit the new resistor (measure it if you can), and change the capacitor across it to keep R × C at 0.3 to 0.5 s: less lets the supply's ripple onto the display, more makes the display lag the beam. Then **Resistor...**: choose a preset or type the value, and **Save**. The service keeps the new value as this PC's lab settings, as a calibration is kept, with the meter's offset and polarity unchanged and a note in the calibration's record that it hasn't been checked against the 6221 since. Calibrate when you can. A change is refused while a dose is being recorded (between a plan's spots is fine), and every dose's record has the resistor it was counted with (`r_shunt_ohm`). In the simulator the drawn meter follows the new value.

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
| `data/stage_meter/dose_plan.json` | The spot plan, its progress and its step, for a restart. |
| `data/fluence/plans/` | Plans saved from the editor (**Save as...**). |
| `config/spot_plans/` | The plans that come with the software (the December 2026 coupon and its SIMS standards). |

The logger records `ion_beam.endstation.stage_meter.rb_current`, `rb_display`, `stat_valid`, `stat_overrange`, `stat_no_camera`, `rb_read_rate`, and the dose's `ion_beam.endstation.dose.rb_charge`, `rb_fluence`, `rb_progress`, `rb_rate`, `rb_dark_current` and its flags, with the rest of the telemetry: the data viewer plots them. In the simulator, `data_sim/` instead of `data/`.

## Things to know

- The panel only sends commands: closing it, or the HMI, doesn't stop a dose. Another HMI shows the same dose.
- In the simulator the stage is where the plan's steps (or **Stage in** and **Stage out**) last put it: the meter shows the simulated beam while it is in, plus the flood of a biased stage (as much again, a tenth of it retracted), the bias's leakage (0.79 nA per kV, overshooting after a change and settling over a minute) and 1.2 nA; the cup behind it reads the beam only while the stage is out. The faults `stage_meter_no_camera` and `stage_meter_dark` take the camera away or darken the display, and `stage_flood_drift` makes the flood grow, to see the plan ask for k again (see [The simulator](../how-it-works/simulator.md)).
- The service can read a recording, to check the reader on it: `python src/services/service_stage_meter.py --video <file>.mp4` prints each new reading; `--image <file>.jpg` reads one frame.

## See also

- [Faraday Cup & SMU](faraday-cup-smu.md)
- [Alarms](alarms.md)
- [Services and messaging](../how-it-works/services.md)
- [Configuration files and the config editor](../engineering/configuration.md)
- [Messages and what they mean](../messages.md)
