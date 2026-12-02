"""Stage Meter panel: the beam current on the sample, read off the stage meter by a webcam, its trend, the
camera's view of the digits, spot plans (src/gui/control/widgets/stage_plan_ui.py) and dose (fluence)
recording.

Everything is done in the stage meter service (src/services/service_stage_meter.py): the reading, the
counting, the log. The panel shows what the service publishes and sends it commands, so a dose goes on
counting while the panel is closed or the HMI is restarted, and what the panel shows is what is counted.
The camera's pictures come on a port of their own (ZMQ_PORT_STAGE_METER_IMG), fetched only while the
panel can be seen.

Help: docs/panels/stage-meter.md.

Written with Claude (Anthropic), December 2026.
"""
import math
import time
from collections import deque
from dataclasses import asdict

import numpy as np
import orjson
import pyqtgraph as pg
import zmq
from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices, QPixmap
from PyQt6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
                             QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
                             QProgressBar, QPushButton, QSizePolicy, QSpinBox, QTableWidget, QTableWidgetItem,
                             QVBoxLayout, QWidget)

from src.core.dose_recorder import FLUENCE_DIR, DoseSpec, read_log
from src.core.network_map import ZMQ_PORT_STAGE_METER_IMG
from src.gui import theme
from src.gui.control.last_known import LastKnown, age_text
from src.gui.control.widgets.stage_plan_ui import PlanSection, ResistorDialog
from src.gui.settings import gui_settings
from src.gui.style import chip, set_ink, set_role, set_tone

METER = "ion_beam.endstation.stage_meter"
DOSE = "ion_beam.endstation.dose"
PLAN = "ion_beam.endstation.dose_plan"
SUBSYSTEM = "stage_meter"
TREND_KEEP_S = 2 * 3600
SPANS = (("2 min", 120), ("10 min", 600), ("30 min", 1800), ("2 h", 7200))


def format_current(amps) -> str:
    """'61.3 nA', '1.204 µA', '850 pA'."""
    if amps is None or (isinstance(amps, float) and math.isnan(amps)):
        return "---"
    a = abs(amps)
    if a >= 1e-6:
        return f"{amps * 1e6:.3f} µA"
    if a >= 10e-9:
        return f"{amps * 1e9:.1f} nA"
    if a >= 1e-9:
        return f"{amps * 1e9:.2f} nA"
    return f"{amps * 1e12:.0f} pA"


def format_duration(s) -> str:
    if s is None:
        return "---"
    s = int(round(max(0.0, s)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def positive_or_none(text: str):
    """A number typed in a box, if it is one and above zero ('1e15', '0.0123'), else None."""
    try:
        v = float(str(text).strip())
    except ValueError:
        return None
    return v if v > 0 and math.isfinite(v) else None


class PictureLink:
    """The camera's pictures from the service: a SUB socket on its picture port, read without waiting.
    Only the newest of each kind is kept ("display": the digits as the reader saw them; "frame": the
    whole frame, after cmd_full_frame)."""

    def __init__(self, endpoint=ZMQ_PORT_STAGE_METER_IMG):
        self.sock = zmq.Context.instance().socket(zmq.SUB)
        self.sock.setsockopt(zmq.RCVHWM, 4)
        self.sock.setsockopt(zmq.LINGER, 0)
        self.sock.setsockopt(zmq.SUBSCRIBE, b"")
        self.sock.connect(endpoint)

    def poll(self) -> dict:
        """{kind: (header, jpeg bytes)} of what has come since the last call."""
        newest = {}
        while True:
            try:
                parts = self.sock.recv_multipart(zmq.NOBLOCK)
            except zmq.Again:
                break
            if len(parts) != 3:
                continue
            try:
                header = orjson.loads(parts[1])
            except ValueError:
                continue
            newest[header.get("kind", "display")] = (header, parts[2])
        return newest

    def close(self):
        self.sock.close(0)


def pixmap_from_jpeg(data: bytes) -> QPixmap:
    pix = QPixmap()
    pix.loadFromData(data, "JPG")
    return pix


class FullViewDialog(QDialog):
    """The camera's whole frame, to aim it (the box is where the display was found). Asks the service for
    a fresh frame every 2 s while it is open."""

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.setWindowTitle("Stage meter camera")
        self.resize(760, 500)
        lay = QVBoxLayout(self)
        self.lbl = QLabel("Waiting for a frame from the stage meter service ...")
        self.lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl.setMinimumSize(320, 180)
        self.lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        lay.addWidget(self.lbl, 1)
        hint = QLabel("Keep the whole display well inside the frame, the digits sharp and the meter's window free "
                      "of glare. The yellow box is where the reader found the display.")
        hint.setWordWrap(True)
        set_role(hint, "caption")
        lay.addWidget(hint)
        self._pix = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.panel.ask_for_frame)

    def showEvent(self, event):
        super().showEvent(event)
        self.panel.ask_for_frame()
        self.timer.start(2000)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def show_jpeg(self, data: bytes):
        pix = pixmap_from_jpeg(data)
        if not pix.isNull():
            self._pix = pix
            self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        if self._pix is not None:
            self.lbl.setPixmap(self._pix.scaled(self.lbl.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                                Qt.TransformationMode.SmoothTransformation))


class CalibrationDialog(QDialog):
    """Calibrate against the Keithley 6221: the display reading at a few currents. A straight line through
    the points gives the slope (the resistor, the meter's gain included) and the offset; the service keeps
    them as this PC's lab settings."""

    def __init__(self, panel, data: dict):
        super().__init__(panel)
        self.panel = panel
        self.setWindowTitle("Stage meter calibration")
        self.resize(600, 520)
        lay = QVBoxLayout(self)
        intro = QLabel("With the meter, its resistor and capacitor on the bench at ground (never on the HV "
                       "circuit), drive the 6221 through the resistor at a few currents covering the beam's range. "
                       "After each, press Capture display (the mean of the last 5 s), or type the reading.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["6221 current (nA)", "Display (mV)", "Residual (nA)"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        lay.addWidget(self.table)
        row = QHBoxLayout()
        self.btn_add = QPushButton("Add row")
        self.btn_remove = QPushButton("Remove row")
        self.btn_capture = QPushButton("Capture display")
        self.btn_capture.setToolTip("The mean of the display over the last 5 s, into the selected row (or a new one)")
        self.btn_fit = QPushButton("Fit")
        for b, fn in ((self.btn_add, self.add_row), (self.btn_remove, self._remove), (self.btn_capture, self.capture),
                      (self.btn_fit, self.fit)):
            b.clicked.connect(lambda _=False, f=fn: f())
            row.addWidget(b)
        lay.addLayout(row)
        form = QFormLayout()
        self.sp_r = QDoubleSpinBox()
        self.sp_r.setRange(1.0, 1e7)
        self.sp_r.setDecimals(3)
        self.sp_r.setSuffix(" kΩ")
        self.sp_r.setValue(float(data.get(f"{METER}.cal_r_shunt_ohm") or 509000.0) / 1e3)
        self.sp_offset = QDoubleSpinBox()
        self.sp_offset.setRange(-50.0, 50.0)
        self.sp_offset.setDecimals(3)
        self.sp_offset.setSuffix(" mV")
        self.sp_offset.setValue(1e3 * float(data.get(f"{METER}.cal_offset_V") or 0.0))
        self.cb_polarity = QComboBox()
        self.cb_polarity.addItems(["+1: a beam landing reads positive (IHI to the supply side)",
                                   "-1: a beam landing reads negative (leads swapped)"])
        self.cb_polarity.setCurrentIndex(0 if int(data.get(f"{METER}.cal_polarity") or 1) == 1 else 1)
        self.ed_note = QLineEdit(str(data.get(f"{METER}.cal_note") or ""))
        self.ed_note.setPlaceholderText("e.g. 509k + 1 uF, meter s/n ..., 6221 s/n ...")
        form.addRow("Slope (resistance)", self.sp_r)
        form.addRow("Offset at zero current", self.sp_offset)
        form.addRow("Polarity", self.cb_polarity)
        form.addRow("Note", self.ed_note)
        lay.addLayout(form)
        self.lbl_fit = QLabel("")
        self.lbl_fit.setWordWrap(True)
        set_role(self.lbl_fit, "caption")
        lay.addWidget(self.lbl_fit)
        when = data.get(f"{METER}.cal_date")
        if when:
            self.lbl_fit.setText(f"In use: calibrated {when}.")
        for p in data.get(f"{METER}.cal_points") or []:
            try:
                self.add_row(float(p[0]), float(p[1]))
            except (TypeError, ValueError, IndexError):
                continue
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def polarity(self) -> int:
        return 1 if self.cb_polarity.currentIndex() == 0 else -1

    def add_row(self, nA=None, mV=None):
        r = self.table.rowCount()
        self.table.insertRow(r)
        for c, v in enumerate((nA, mV)):
            self.table.setItem(r, c, QTableWidgetItem("" if v is None else f"{v:g}"))
        item = QTableWidgetItem("")
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.table.setItem(r, 2, item)

    def _remove(self):
        r = self.table.currentRow()
        if r >= 0:
            self.table.removeRow(r)

    def capture(self):
        mv = self.panel.mean_display_mv(5.0)
        if mv is None or not self.panel.data.get(f"{METER}.stat_valid"):
            QMessageBox.warning(self, "Capture", "The display isn't being read now: see the panel's status.")
            return
        r = self.table.currentRow()
        if r < 0 or (self.table.item(r, 1) is not None and self.table.item(r, 1).text().strip()):
            self.add_row()
            r = self.table.rowCount() - 1
        self.table.setItem(r, 1, QTableWidgetItem(f"{mv:.2f}"))

    def points(self) -> list:
        pts = []
        for r in range(self.table.rowCount()):
            try:
                pts.append([float(self.table.item(r, 0).text()), float(self.table.item(r, 1).text())])
            except (AttributeError, ValueError):
                continue
        return pts

    def fit(self):
        pts = self.points()
        if not pts:
            self.lbl_fit.setText("Enter at least one point (current and display).")
            return None
        current = np.array([p[0] for p in pts]) * 1e-9
        volts = np.array([p[1] for p in pts]) * 1e-3
        if len(pts) == 1 or np.ptp(current) == 0:
            if current[0] == 0:
                self.lbl_fit.setText("A single point needs a current that isn't zero.")
                return None
            slope, offset = volts[0] / current[0], 0.0
        else:
            slope, offset = np.polyfit(current, volts, 1)
        pol = self.polarity()
        if slope * pol <= 0:
            self.lbl_fit.setText("The display falls as the current rises: choose the other polarity.")
            return None
        resistance = abs(slope)
        residual = (volts - offset) / (slope) - current
        for r in range(min(self.table.rowCount(), len(residual))):
            self.table.item(r, 2).setText(f"{residual[r] * 1e9:+.3f}")
        self.sp_r.setValue(resistance / 1e3)
        self.sp_offset.setValue(offset * 1e3)
        self.lbl_fit.setText(f"Slope {resistance / 1e3:.3f} kΩ, offset {offset * 1e3:+.3f} mV from {len(pts)} "
                             f"point(s); largest residual {np.abs(residual).max() * 1e9:.3f} nA. The display "
                             f"resolves 0.1 mV, {0.1e-3 / resistance * 1e9:.3f} nA.")
        return resistance, offset

    def save(self):
        self.panel.send(f"{METER}.cmd_calibration", {
            "r_shunt_ohm": self.sp_r.value() * 1e3, "offset_V": self.sp_offset.value() * 1e-3,
            "polarity": self.polarity(), "points": self.points(), "note": self.ed_note.text().strip()})
        self.accept()


class StageMeterWidget(QWidget):
    def __init__(self, cmd_thread, settings=None, pictures: bool = True):
        super().__init__()
        self.cmd_thread = cmd_thread
        self.settings = settings if settings is not None else gui_settings("SurreyIonBeam", "SINDIE_HMI")
        self.pictures = PictureLink() if pictures else None
        self.data = {}
        self.trend = deque()                    # (time, nA or nan), up to TREND_KEEP_S
        self.readings = deque(maxlen=600)       # (time, display) of confirmed readings, for the calibration
        self._last_seq = None
        self._last_record = None
        self._picture = None                    # the newest picture of the display (JPEG), and whether shown
        self._picture_shown = True
        self._last = LastKnown()
        self.full_view = None
        self._flash = False
        self.mass_calibration = None            # () -> the Mass Scan panel's calibration (control_main sets it)
        self.main_layout = QVBoxLayout(self)
        self._init_reading_ui()
        self._init_trend_ui()
        self.plan_section = PlanSection(self)
        self.main_layout.addWidget(self.plan_section.group)
        self._init_dose_ui()
        self._init_records_ui()
        self.main_layout.addStretch()
        self._load_form()
        self.refresh_records()

    # ================================================================== layout
    def _init_reading_ui(self):
        group = QGroupBox("1. Stage current")
        lay = QVBoxLayout(group)
        head = QHBoxLayout()
        self.chip_status = chip("OFFLINE", "unknown")
        self.chip_status.setToolTip("What the stage meter service is doing")
        head.addWidget(self.chip_status, 1)
        self.lbl_rate = QLabel("")
        set_role(self.lbl_rate, "caption")
        self.lbl_rate.setToolTip("Frames read per second, and the share of the last 5 s of frames that could be "
                                 "read (a frame caught while the meter updates is refused)")
        head.addWidget(self.lbl_rate)
        lay.addLayout(head)
        self.lbl_current = QLabel("---")
        self.lbl_current.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_role(self.lbl_current, "readout-hero")
        self.lbl_current.setToolTip("The beam current on the sample: the meter's display across its resistor")
        lay.addWidget(self.lbl_current)
        self.lbl_sub = QLabel("")
        self.lbl_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_sub.setWordWrap(True)
        set_role(self.lbl_sub, "caption")
        lay.addWidget(self.lbl_sub)
        self.lbl_picture = QLabel("no picture")
        self.lbl_picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_picture.setMinimumHeight(150)
        self.lbl_picture.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        set_role(self.lbl_picture, "card")
        self.lbl_picture.setToolTip("The display as the reader sees it: probes green when lit, grey when dark, "
                                    "red when unclear; what was read, or why not, underneath")
        lay.addWidget(self.lbl_picture)
        row = QHBoxLayout()
        self.btn_full_view = QPushButton("Full view")
        self.btn_full_view.setToolTip("The camera's whole frame, to aim it")
        self.btn_full_view.clicked.connect(self._show_full_view)
        self.btn_snapshot = QPushButton("Snapshot")
        self.btn_snapshot.setToolTip("Save this frame and what was read from it (data/stage_meter/snapshots)")
        self.btn_snapshot.clicked.connect(lambda: self.send(f"{METER}.cmd_snapshot", True))
        self.btn_find = QPushButton("Find display")
        self.btn_find.setToolTip("Search the whole frame for the display afresh (after moving the camera)")
        self.btn_find.clicked.connect(lambda: self.send(f"{METER}.cmd_find_display", True))
        self.btn_calibrate = QPushButton("Calibrate...")
        self.btn_calibrate.setToolTip("Fit the slope and offset to Keithley 6221 points")
        self.btn_calibrate.clicked.connect(self._calibrate)
        self.btn_resistor = QPushButton("Resistor...")
        self.btn_resistor.setToolTip("Another resistor across the meter, for another current range")
        self.btn_resistor.clicked.connect(lambda: ResistorDialog(self, self.data).exec())
        for b in (self.btn_full_view, self.btn_snapshot, self.btn_find, self.btn_calibrate, self.btn_resistor):
            row.addWidget(b)
        lay.addLayout(row)
        self.main_layout.addWidget(group)

    def _init_trend_ui(self):
        group = QGroupBox("2. Trend")
        lay = QVBoxLayout(group)
        row = QHBoxLayout()
        lbl = QLabel("Span")
        set_role(lbl, "caption")
        row.addWidget(lbl)
        self.cb_span = QComboBox()
        for label, seconds in SPANS:
            self.cb_span.addItem(label, seconds)
        self.cb_span.setCurrentIndex(1)
        self.cb_span.currentIndexChanged.connect(lambda _: self._refresh_trend())
        row.addWidget(self.cb_span)
        row.addStretch()
        lay.addLayout(row)
        self.plot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem(orientation="bottom")})
        self.plot.setMinimumHeight(150)
        self.plot.setMaximumHeight(240)
        self.plot.setLabel("left", "I", units="A")
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.plot.setMouseEnabled(x=False, y=True)
        self.curve = self.plot.plot([], [], connect="finite")
        self.dark_line = pg.InfiniteLine(angle=0)
        self.dark_line.setVisible(False)
        self.plot.addItem(self.dark_line)
        theme.style_plot(self.plot, restyle=self._restyle)
        lay.addWidget(self.plot)
        self.main_layout.addWidget(group)

    def _restyle(self, plot):
        self.curve.setPen(pg.mkPen(theme.series_color(0), width=1.5))
        self.dark_line.setPen(pg.mkPen(theme.color("text_muted"), style=Qt.PenStyle.DashLine))

    def _init_dose_ui(self):
        group = QGroupBox("4. Dose")
        lay = QVBoxLayout(group)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.ed_spot = QLineEdit()
        self.ed_spot.setPlaceholderText("e.g. A3")
        self.ed_species = QLineEdit()
        self.ed_species.setPlaceholderText("e.g. 28Si-, Si2-, Cr-")
        self.sp_atoms = QSpinBox()
        self.sp_atoms.setRange(1, 50)
        self.sp_atoms.setToolTip("Atoms of the element counted per ion: 2 for Si2-")
        self.sp_charge = QSpinBox()
        self.sp_charge.setRange(1, 5)
        self.sp_charge.setToolTip("Charge per ion, in e")
        ions = QHBoxLayout()
        for text, w in (("atoms/ion", self.sp_atoms), ("charge/ion", self.sp_charge)):
            lbl = QLabel(text)
            set_role(lbl, "caption")
            ions.addWidget(lbl)
            ions.addWidget(w)
        ions.addStretch()
        self.sp_aperture = QDoubleSpinBox()
        self.sp_aperture.setRange(0.01, 100.0)
        self.sp_aperture.setDecimals(3)
        self.sp_aperture.setSuffix(" mm")
        self.sp_mag = QDoubleSpinBox()
        self.sp_mag.setRange(0.05, 10.0)
        self.sp_mag.setDecimals(3)
        self.sp_mag.setSingleStep(0.01)
        self.sp_mag.setToolTip("Spot size over aperture size at this bias (0.792 at +30 kV, 1.0 at 0 V)")
        self.cb_shape = QComboBox()
        self.cb_shape.addItems(["round", "square"])
        aperture = QHBoxLayout()
        aperture.addWidget(self.sp_aperture, 2)
        lbl = QLabel("× M")
        set_role(lbl, "caption")
        aperture.addWidget(lbl)
        aperture.addWidget(self.sp_mag, 1)
        aperture.addWidget(self.cb_shape, 1)
        self.ed_area = QLineEdit()
        self.ed_area.setPlaceholderText("from the aperture")
        self.ed_area.setToolTip("Leave empty to use the aperture's image; type an area to use that instead")
        self.lbl_area = QLabel("")
        set_role(self.lbl_area, "caption")
        area = QHBoxLayout()
        area.addWidget(self.ed_area, 1)
        area.addWidget(self.lbl_area, 1)
        self.ed_target = QLineEdit()
        self.ed_target.setPlaceholderText("e.g. 1e15 (empty: no target)")
        self.sp_bias = QDoubleSpinBox()
        self.sp_bias.setRange(-100.0, 100.0)
        self.sp_bias.setDecimals(2)
        self.sp_bias.setSuffix(" kV")
        self.sp_bias.setToolTip("The sample's bias, for the record")
        self.ed_notes = QLineEdit()
        form.addRow("Spot", self.ed_spot)
        form.addRow("Species", self.ed_species)
        form.addRow("", ions)
        form.addRow("Aperture", aperture)
        form.addRow("Area (cm²)", area)
        form.addRow("Target (cm⁻²)", self.ed_target)
        form.addRow("Bias", self.sp_bias)
        form.addRow("Notes", self.ed_notes)
        lay.addLayout(form)
        for w in (self.sp_aperture, self.sp_mag):
            w.valueChanged.connect(lambda _: self._update_area())
        self.cb_shape.currentIndexChanged.connect(lambda _: self._update_area())
        self.ed_area.textChanged.connect(lambda _: self._update_area())

        dark = QHBoxLayout()
        self.lbl_dark = QLabel("Dark: ---")
        self.lbl_dark.setToolTip("The current with the beam off and the bias on (the meter circuit's leakage), "
                                 "subtracted from the dose")
        dark.addWidget(self.lbl_dark, 1)
        self.sp_dark_secs = QSpinBox()
        self.sp_dark_secs.setRange(2, 300)
        self.sp_dark_secs.setValue(10)
        self.sp_dark_secs.setSuffix(" s")
        dark.addWidget(self.sp_dark_secs)
        self.btn_dark = QPushButton("Measure dark")
        self.btn_dark.setToolTip("Beam blanked, bias as for the implant (let it settle a few minutes first): the "
                                 "mean current over this time becomes the dark current")
        self.btn_dark.clicked.connect(lambda: self.send(f"{DOSE}.cmd_measure_dark", float(self.sp_dark_secs.value())))
        dark.addWidget(self.btn_dark)
        lay.addLayout(dark)

        buttons = QHBoxLayout()
        self.btn_start = QPushButton("Start")
        set_tone(self.btn_start, "primary")
        self.btn_start.clicked.connect(self._start)
        self.btn_pause = QPushButton("Pause")
        self.btn_pause.clicked.connect(self._pause_resume)
        self.btn_stop = QPushButton("Stop && log")
        self.btn_stop.clicked.connect(lambda: self._stop("complete"))
        self.btn_abort = QPushButton("Abort")
        set_tone(self.btn_abort, "danger")
        self.btn_abort.clicked.connect(lambda: self._stop("aborted"))
        for b in (self.btn_start, self.btn_pause, self.btn_stop, self.btn_abort):
            buttons.addWidget(b)
        lay.addLayout(buttons)

        live = QGridLayout()
        self.lbl_state = QLabel("Idle")
        set_role(self.lbl_state, "title")
        live.addWidget(self.lbl_state, 0, 0)
        self.lbl_fluence = QLabel("---")
        set_role(self.lbl_fluence, "readout-lg")
        self.lbl_fluence.setToolTip("Fluence so far: (charge - dark current x time) / (|q| e) x atoms per ion / area")
        live.addWidget(self.lbl_fluence, 0, 1, alignment=Qt.AlignmentFlag.AlignRight)
        self.bar_progress = QProgressBar()
        self.bar_progress.setRange(0, 1000)
        self.bar_progress.setFormat("")
        live.addWidget(self.bar_progress, 1, 0, 1, 2)
        self.chip_target = chip("", "fault")
        self.chip_target.setVisible(False)
        live.addWidget(self.chip_target, 2, 0, 1, 2)
        self.lbl_eta = QLabel("")
        live.addWidget(self.lbl_eta, 3, 0)
        self.lbl_charge = QLabel("")
        set_role(self.lbl_charge, "readout-sm")
        live.addWidget(self.lbl_charge, 3, 1, alignment=Qt.AlignmentFlag.AlignRight)
        self.lbl_times = QLabel("")
        set_role(self.lbl_times, "caption")
        live.addWidget(self.lbl_times, 4, 0, 1, 2)
        self.lbl_warn = QLabel("")
        self.lbl_warn.setWordWrap(True)
        set_role(self.lbl_warn, "warning")
        live.addWidget(self.lbl_warn, 5, 0, 1, 2)
        lay.addLayout(live)
        self.main_layout.addWidget(group)

    def _init_records_ui(self):
        group = QGroupBox("5. Recent doses")
        lay = QVBoxLayout(group)
        self.tbl_records = QTableWidget(0, 6)
        self.tbl_records.setHorizontalHeaderLabels(["End", "Spot", "Species", "Fluence (cm⁻²)", "Charge (µC)",
                                                    "Status"])
        header = self.tbl_records.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        self.tbl_records.verticalHeader().setVisible(False)
        self.tbl_records.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_records.setMinimumHeight(120)
        self.tbl_records.setToolTip("The last ten doses in data/fluence/fluence_log.csv (every column is there)")
        lay.addWidget(self.tbl_records)
        self.btn_open_log = QPushButton("Open the log folder")
        self.btn_open_log.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(FLUENCE_DIR)))
        lay.addWidget(self.btn_open_log)
        self.main_layout.addWidget(group)

    # ================================================================== the dose form
    _FORM = (("ed_spot", "text", ""), ("ed_species", "text", ""), ("sp_atoms", "int", 1), ("sp_charge", "int", 1),
             ("sp_aperture", "float", 1.4), ("sp_mag", "float", 1.0), ("cb_shape", "combo", 0),
             ("ed_area", "text", ""), ("ed_target", "text", ""), ("sp_bias", "float", 0.0),
             ("ed_notes", "text", ""), ("sp_dark_secs", "int", 10))

    def _load_form(self):
        for name, kind, default in self._FORM:
            w = getattr(self, name)
            value = self.settings.value(f"stage_meter/{name}", default)
            try:
                if kind == "text":
                    w.setText(str(value))
                elif kind == "int":
                    w.setValue(int(value))
                elif kind == "float":
                    w.setValue(float(value))
                else:
                    w.setCurrentIndex(int(value))
            except (TypeError, ValueError):
                pass
        self._update_area()

    def _save_form(self):
        for name, kind, _ in self._FORM:
            w = getattr(self, name)
            self.settings.setValue(f"stage_meter/{name}", w.text() if kind == "text" else
                                   w.currentIndex() if kind == "combo" else w.value())

    def spec(self) -> DoseSpec:
        return DoseSpec(spot=self.ed_spot.text().strip(), species=self.ed_species.text().strip(),
                        atoms_per_ion=self.sp_atoms.value(), charge_per_ion=self.sp_charge.value(),
                        aperture_mm=self.sp_aperture.value(), magnification=self.sp_mag.value(),
                        shape=self.cb_shape.currentText(), area_cm2=positive_or_none(self.ed_area.text()),
                        target_cm2=positive_or_none(self.ed_target.text()), bias_kV=self.sp_bias.value(),
                        notes=self.ed_notes.text().strip())

    def _update_area(self):
        sp = self.spec()
        self.lbl_area.setText(f"{sp.area():.4g} cm² (given)" if sp.area_cm2 else
                              f"{sp.area():.4g} cm² ({sp.spot_mm():.3f} mm spot)")

    # ================================================================== the service
    def send(self, tag: str, value):
        return self.cmd_thread.send_command(SUBSYSTEM, tag, value)

    def ask_for_frame(self):
        self.send(f"{METER}.cmd_full_frame", True)

    def online(self) -> bool:
        return self.data.get(f"{METER}.stat_valid") is not None

    def mean_display_mv(self, seconds: float, now: float = None):
        """Time-weighted mean of the display over the last few seconds: each reading held until the next, so
        a display that hasn't changed for a minute counts as what it shows. None if nothing has been read."""
        now = time.time() if now is None else now
        start = now - seconds
        pts = list(self.readings)
        if not pts:
            return None
        held = [i for i, (t, _) in enumerate(pts) if t <= start]
        pts = pts[held[-1]:] if held else pts            # (the reading showing when the time began, and since)
        total = weight = 0.0
        for k, (t, v) in enumerate(pts):
            t_next = pts[k + 1][0] if k + 1 < len(pts) else now
            dt = max(0.0, min(t_next, now) - max(t, start))
            total += v * dt
            weight += dt
        return total / weight if weight > 0 else pts[-1][1]

    def update_telemetry(self, data: dict):
        """Called 10 times a second, whether the panel is in view or not (control_main: the trend and the
        calibration's readings mustn't have holes); the panel itself is redrawn only while it can be seen."""
        now = time.time()
        self.data = data
        self._record(data, now)
        shown = self.isVisible() and not self.visibleRegion().isEmpty()
        full = self.full_view is not None and self.full_view.isVisible()
        if self.pictures is not None:       # (read always, so that the newest is there when the panel is shown)
            for kind, (header, jpg) in self.pictures.poll().items():
                if kind == "frame":
                    if full:
                        self.full_view.show_jpeg(jpg)
                else:
                    self._picture, self._picture_shown = jpg, False
        if shown and not self._picture_shown:
            self._picture_shown = True
            self._show_picture(self._picture)
        self.plan_section.poll()            # (a press that moves the magnet: its setpoint once the press is taken)
        if shown:
            self._flash = int(now * 2) % 2 == 0          # (the target chip flashes twice a second)
            self.refresh(data, now)

    def _record(self, data: dict, now: float):
        current = data.get(f"{METER}.rb_current")
        if data.get(f"{METER}.stat_valid") is not None or self.trend:
            self.trend.append((now, float("nan") if current is None else float(current)))
            while self.trend and self.trend[0][0] < now - TREND_KEEP_S:
                self.trend.popleft()
        seq = data.get(f"{METER}.seq")
        if seq is not None and seq != self._last_seq:
            self._last_seq = seq
            value = data.get(f"{METER}.rb_display")
            if value is not None and data.get(f"{METER}.stat_valid"):
                self.readings.append((data.get(f"{METER}.reading_ts") or now, float(value)))

    def _show_picture(self, jpg: bytes):
        pix = pixmap_from_jpeg(jpg)
        if not pix.isNull():
            h = max(150, self.lbl_picture.height())
            self.lbl_picture.setPixmap(pix.scaled(max(50, self.lbl_picture.width() - 8), h - 8,
                                                  Qt.AspectRatioMode.KeepAspectRatio,
                                                  Qt.TransformationMode.SmoothTransformation))

    # ================================================================== drawing
    def refresh(self, data: dict, now: float = None):
        now = time.time() if now is None else now
        self._refresh_reading(data, now)
        self._refresh_trend(now)
        self.plan_section.refresh(data, now, self._flash)
        self._refresh_dose(data, now)

    def _refresh_reading(self, d: dict, now: float):
        valid = d.get(f"{METER}.stat_valid")
        live = [self.btn_full_view, self.btn_snapshot, self.btn_find, self.btn_calibrate, self.btn_resistor]
        if valid is None:
            self.chip_status.setText("OFFLINE: no data from the stage meter service")
            set_tone(self.chip_status, "unknown")
            self.lbl_rate.setText("")
            held = self._last.value("current") if "current" in self._last else None
            if held is not None:
                self.lbl_current.setText(format_current(held))
                set_ink(self.lbl_current, "faint")
                self.lbl_sub.setText(f"last read {self._last.read_at('current')} "
                                     f"({age_text(self._last.age('current'))} ago)")
            else:
                self.lbl_current.setText("---")
                set_ink(self.lbl_current, "faint")
                self.lbl_sub.setText("")
            for b in live:
                b.setEnabled(False)
                b.setToolTip("Disabled: no data from the stage meter service (service_stage_meter)")
            return
        for b in live:
            b.setEnabled(True)
        self.btn_full_view.setToolTip("The camera's whole frame, to aim it")
        self.btn_snapshot.setToolTip("Save this frame and what was read from it (data/stage_meter/snapshots)")
        self.btn_find.setToolTip("Search the whole frame for the display afresh (after moving the camera)")
        self.btn_calibrate.setToolTip("Fit the slope and offset to Keithley 6221 points")
        self.btn_resistor.setToolTip("Another resistor across the meter, for another current range (now "
                                     f"{(d.get(f'{METER}.cal_r_shunt_ohm') or 0) / 1e3:.1f} kΩ)")
        status = d.get(f"{METER}.status") or ""
        simulated = " (SIMULATED)" if d.get(f"{METER}.stat_simulated") else ""
        fps, rate = d.get(f"{METER}.rb_fps"), d.get(f"{METER}.rb_read_rate")
        self.lbl_rate.setText((f"{fps:.0f} fps" if fps is not None else "") +
                              (f" · {100 * rate:.0f} % read" if rate is not None else ""))
        current = d.get(f"{METER}.rb_current")
        if d.get(f"{METER}.stat_no_opencv"):
            self.chip_status.setText("NOT READING: OpenCV missing on this PC")
            set_tone(self.chip_status, "fault")
        elif d.get(f"{METER}.stat_no_camera"):
            self.chip_status.setText("NO CAMERA")
            set_tone(self.chip_status, "fault")
        elif d.get(f"{METER}.stat_overrange"):
            self.chip_status.setText("OVER RANGE")
            set_tone(self.chip_status, "fault")
        elif not valid:
            self.chip_status.setText("DISPLAY NOT READ")
            set_tone(self.chip_status, "warn")
        else:
            self.chip_status.setText("READING" + simulated)
            set_tone(self.chip_status, "ok")
        self.chip_status.setToolTip(status or "Reading the meter")
        if d.get(f"{METER}.stat_overrange"):
            top = d.get(f"{METER}.full_scale_current")
            self.lbl_current.setText(f"> {format_current(top)}" if top else "OVER RANGE")
            set_ink(self.lbl_current, "fault")
        elif current is not None:
            self._last.update("current", current)
            self.lbl_current.setText(format_current(current))
            set_ink(self.lbl_current, None)
        else:
            held = d.get(f"{METER}.held_current")
            self.lbl_current.setText(format_current(held) if held is not None else "---")
            set_ink(self.lbl_current, "faint")
        text = d.get(f"{METER}.display_text") or ""
        r = d.get(f"{METER}.cal_r_shunt_ohm")
        age = d.get(f"{METER}.rb_age")
        parts = []
        if text and not d.get(f"{METER}.stat_overrange") and text not in ("1", "-1"):
            parts.append(f"{text} mV" + (f" across {r / 1e3:.1f} kΩ" if r else ""))
        if age is not None and not valid:
            parts.append(f"read {age:.0f} s ago")
        if status:
            parts.append(status)
        self.lbl_sub.setText(" · ".join(parts))

    def _refresh_trend(self, now: float = None):
        if not self.trend:
            self.curve.setData([], [])
            return
        now = time.time() if now is None else now
        span = self.cb_span.currentData() or 600
        t = np.fromiter((p[0] for p in self.trend), float, len(self.trend))
        y = np.fromiter((p[1] for p in self.trend), float, len(self.trend))
        k = int(np.searchsorted(t, now - span))
        t, y = t[k:], y[k:]
        if t.size > 3000:                   # (keep the drawing light)
            step = int(math.ceil(t.size / 3000))
            t, y = t[::step], y[::step]
        self.curve.setData(t, y, connect="finite")
        self.plot.setXRange(now - span, now, padding=0)

    def _refresh_dose(self, d: dict, now: float):
        online = d.get(f"{DOSE}.stat_active") is not None
        active = bool(d.get(f"{DOSE}.stat_active"))
        state = d.get(f"{DOSE}.state") or "idle"
        busy = state in ("pausing", "stopping")
        dark = d.get(f"{DOSE}.rb_dark_current")
        if d.get(f"{DOSE}.stat_dark_measuring"):
            left = max(0.0, (d.get(f"{DOSE}.dark_until") or now) - now)
            self.lbl_dark.setText(f"Measuring the dark current ... {left:.0f} s")
        else:
            last = d.get(f"{DOSE}.dark_last") or {}
            sd = d.get(f"{DOSE}.rb_dark_sd")
            if last.get("error"):
                self.lbl_dark.setText(f"Dark: {format_current(dark)} (the last measurement failed: {last['error']})")
            elif not dark and not last:
                self.lbl_dark.setText("Dark: not measured (none subtracted)")
            elif dark is not None:
                when = time.strftime("%H:%M", time.localtime(last["t"])) if last.get("t") else ""
                self.lbl_dark.setText(f"Dark: {format_current(dark)}" + (f" ± {format_current(sd)}" if sd else "")
                                      + (f" ({when})" if when else ""))
            else:
                self.lbl_dark.setText("Dark: ---")
        self.dark_line.setVisible(bool(dark))
        if dark:
            self.dark_line.setValue(dark)
        no_service = "Disabled: no data from the stage meter service (service_stage_meter)"
        planned = bool(d.get(f"{PLAN}.running"))
        self.btn_start.setEnabled(online and not active and not planned)
        self.btn_pause.setEnabled(online and active and not busy)
        self.btn_pause.setText("Resume" if state == "paused" else "Pause")
        self.btn_stop.setEnabled(online and active and not busy and not planned)
        self.btn_abort.setEnabled(online and active and not planned)
        self.btn_dark.setEnabled(online and not d.get(f"{DOSE}.stat_dark_measuring"))
        for b in (self.btn_start, self.btn_pause, self.btn_stop, self.btn_abort, self.btn_dark):
            b.setToolTip(no_service if not online else "")
        if planned:
            for b in (self.btn_start, self.btn_stop, self.btn_abort):
                b.setToolTip("The spot plan is running: its steps start and finish its doses (Stop plan to dose by "
                             "hand)")
        for w in (self.ed_spot, self.ed_species, self.sp_atoms, self.sp_charge, self.sp_aperture, self.sp_mag,
                  self.cb_shape, self.ed_area, self.ed_target, self.sp_bias, self.ed_notes):
            w.setEnabled(not active)
        record = d.get(f"{DOSE}.last_record")
        if record and record.get("record_id") != self._last_record:
            self._last_record = record.get("record_id")
            self.refresh_records()
        if not active:
            self.lbl_state.setText("Idle" if online else "Idle (no data from the service)")
            set_ink(self.lbl_state, None)
            self.lbl_fluence.setText("---")
            self.bar_progress.setValue(0)
            self.bar_progress.setFormat("")
            self.chip_target.setVisible(False)
            self.lbl_eta.setText("")
            self.lbl_charge.setText("")
            self.lbl_times.setText("")
            self.lbl_warn.setText("")
            return
        spot = d.get(f"{DOSE}.spot") or "spot"
        timed = bool(d.get(f"{DOSE}.stat_timed"))
        label = {"running": "Recording by time (the cup's current)" if timed else
                 "Recording" if d.get(f"{DOSE}.stat_counting") else "Recording (meter not read: not counting)",
                 "paused": "Paused (the clock stopped)" if timed else "Paused",
                 "pausing": "Pausing (the meter catching up) ...",
                 "stopping": "Finishing (the meter catching up) ..."}.get(state, state)
        self.lbl_state.setText(f"{label}: {spot}")
        set_ink(self.lbl_state, "ok" if state == "running" and d.get(f"{DOSE}.stat_counting") else "warn")
        fluence = d.get(f"{DOSE}.rb_fluence")
        self.lbl_fluence.setText(f"{fluence:.4g} cm⁻²" if fluence is not None else "---")
        progress, target = d.get(f"{DOSE}.rb_progress"), d.get(f"{DOSE}.rb_target")
        if progress is not None and target:
            self.bar_progress.setValue(int(min(1.0, max(0.0, progress)) * 1000))
            self.bar_progress.setFormat(f"{100 * progress:.1f} % of {target:.3g} cm⁻²")
        else:
            self.bar_progress.setValue(0)
            self.bar_progress.setFormat("no target set")
        reached = bool(d.get(f"{DOSE}.stat_target_reached"))
        self.chip_target.setVisible(reached)
        if reached:
            self.chip_target.setText("TARGET REACHED: see the spot plan's step" if planned else
                                     "TARGET REACHED: blank the beam, then Stop & log")
            set_tone(self.chip_target, "fault" if self._flash else "warn")
        eta, rate = d.get(f"{DOSE}.rb_eta"), d.get(f"{DOSE}.rb_rate")
        self.lbl_eta.setText(("" if reached or eta is None else f"time to target {format_duration(eta)}") +
                             (f"   at {format_current(rate)}" if rate is not None else "") +
                             (" (the cup's, read before)" if timed and rate is not None else ""))
        charge = d.get(f"{DOSE}.rb_charge")
        self.lbl_charge.setText(f"{charge * 1e6:.4f} µC" if charge is not None else "")
        self.lbl_times.setText(f"elapsed {format_duration(d.get(f'{DOSE}.rb_elapsed'))} · beam counted "
                               f"{format_duration(d.get(f'{DOSE}.rb_beam_time'))} · paused "
                               f"{format_duration(d.get(f'{DOSE}.rb_paused_time'))}")
        warn = []
        gap = d.get(f"{DOSE}.rb_gap_time") or 0.0
        if gap > 0.5:
            missed = d.get(f"{DOSE}.rb_missed_charge") or 0.0
            warn.append(f"display unreadable for {gap:.0f} s, not counted (about {missed * 1e6:.3f} µC missed)")
        over = d.get(f"{DOSE}.rb_overrange_time") or 0.0
        if over > 0:
            warn.append(f"over range for {over:.0f} s, not counted")
        if d.get(f"{DOSE}.stat_not_counting"):
            warn.insert(0, d.get(f"{DOSE}.not_counting_reason") or "not being counted now")
        self.lbl_warn.setText("; ".join(warn))

    def refresh_records(self):
        rows = list(reversed(read_log(10)))
        self.tbl_records.setRowCount(len(rows))
        for r, rec in enumerate(rows):
            values = [rec.get("end", "")[-8:], rec.get("spot", ""), rec.get("species", ""),
                      rec.get("fluence_cm2", ""), rec.get("charge_uC", ""), rec.get("status", "")]
            for c, v in enumerate(values):
                item = QTableWidgetItem(v)
                if c == 5 and v != "complete":
                    item.setForeground(theme.color("warn"))
                self.tbl_records.setItem(r, c, item)

    # ================================================================== actions
    def _start(self):
        sp = self.spec()
        if not sp.spot:
            QMessageBox.warning(self, "Start dose", "Give the spot a name first.")
            return
        if self.ed_target.text().strip() and sp.target_cm2 is None:
            QMessageBox.warning(self, "Start dose", "The target fluence isn't a number above zero (e.g. 1e15).")
            return
        if self.ed_area.text().strip() and sp.area_cm2 is None:
            QMessageBox.warning(self, "Start dose", "The area isn't a number above zero (or leave it empty).")
            return
        if not self.data.get(f"{METER}.stat_valid"):
            answer = QMessageBox.question(self, "Start dose", "The meter isn't being read right now, so nothing "
                                          "would be counted until it is. Start anyway?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._save_form()
        self.send(f"{DOSE}.cmd_start", asdict(sp))

    def _pause_resume(self):
        if self.data.get(f"{DOSE}.state") == "paused":
            self.send(f"{DOSE}.cmd_resume", True)
        else:
            self.send(f"{DOSE}.cmd_pause", True)

    def _stop(self, status: str):
        spot = self.data.get(f"{DOSE}.spot") or ""
        if status == "complete":
            text = (f"Stop and log spot '{spot}'?\n\nBlank the beam first: counting goes on for a moment while the "
                    f"meter catches up.")
        else:
            text = f"Abort spot '{spot}'? It is still logged, marked aborted."
        if QMessageBox.question(self, "Dose", text) == QMessageBox.StandardButton.Yes:
            self.send(f"{DOSE}.cmd_stop", status)

    def _show_full_view(self):
        if self.full_view is None:
            self.full_view = FullViewDialog(self)
        self.full_view.show()
        self.full_view.raise_()

    def _calibrate(self):
        CalibrationDialog(self, self.data).exec()

    def close_link(self):
        if self.pictures is not None:
            self.pictures.close()
            self.pictures = None
