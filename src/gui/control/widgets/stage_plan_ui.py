"""The Stage Meter panel's spot plan: the step card (what to do now, the live figures, the buttons), a drawing of
the sample (the spots to scale, their progress, where the beam is), the plan's spots, and the plan editor.

The steps are worked out in the stage meter service (src/core/dose_plan.py): the panel shows what it publishes
(ion_beam.endstation.dose_plan.*) and sends the operator's presses back. A button that also moves the magnet
(Park the beam, Back to the peak) carries the magnet's current: the panel sends the press first and, once the
service has taken it, the magnet's setpoint (as the Mass Scan panel's jumps do).

Help: docs/panels/stage-meter.md ("Spot plans").

Written with Claude (Anthropic), December 2026.
"""
import json
import math
import os
import time

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                             QFileDialog, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
                             QLineEdit, QMessageBox, QProgressBar, QPushButton, QSpinBox, QTableWidget,
                             QTableWidgetItem, QVBoxLayout, QWidget)

from src.core.dose_plan import PlanError, check_plan, fmt_dur, fmt_hm, magnification
from src.core.dose_recorder import E_CHARGE, FLUENCE_DIR
from src.core.paths import CONFIG_DIR
from src.gui import theme
from src.gui.style import chip, set_ink, set_role, set_tone

DOSE = "ion_beam.endstation.dose"
PLAN = "ion_beam.endstation.dose_plan"
MAGNET_SP = "ion_beam.beamline.magnet.sp_requested_current"
PLANS_DIR = os.path.join(FLUENCE_DIR, "plans")             # plans saved from the editor
SHIPPED_PLANS_DIR = os.path.join(CONFIG_DIR, "spot_plans")  # plans that come with the software
CONFIRM = {"abort_spot": "Abort this spot? Its dose so far is logged, marked aborted.",
           "stop_plan": "Stop the plan? A dose under way is aborted (and logged); the plan keeps its progress.",
           "skip_spot": "Skip this spot? It stays in the plan, marked skipped."}
STATUS_TEXT = {"pending": "", "active": "▶ now", "skipped": "skipped", "aborted": "aborted"}


def _num_item(value, fmt="{:g}", editable=True):
    item = QTableWidgetItem("" if value is None else fmt.format(value))
    if not editable:
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return item


def _fmt(v) -> str:
    """A number for a cell or field ('' for none), or the text as typed if it isn't one (the check says why)."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return ""
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return str(v)


def _alpha(c: QColor, a: int) -> QColor:
    c = QColor(c)
    c.setAlpha(a)
    return c


class SampleView(QWidget):
    """The sample drawn to scale: its spots (each the model's size, with the aperture's ring where that is bigger),
    coloured by their progress; the line the beam travels across the sample as the stage moves; where the beam meets
    it now (as far as the operator's presses tell), and the stretch it sweeps on the way in and out.

    set_view(view): {"sample": {w_mm, h_mm, beam_x_mm}, "spots": [{name, distance_mm, spot_mm, footprint_mm, status,
    caliper_mm, passes, fluence_cm2}], "beam_at_mm", "stage", "spot" (the one under way), "parked", "edge_mm"}."""

    def __init__(self, parent=None, min_height=230):
        super().__init__(parent)
        self.setMinimumHeight(min_height)
        self.view = None
        self.flash = False
        self.setToolTip("The sample to scale, its bottom edge (the edge reference) at the bottom. Hollow: to do; "
                        "outlined bright: under way; filled: done; crossed: aborted or skipped. The dashed ring is the "
                        "aperture's size where the lens model's spot is smaller. The cross is where the beam meets the "
                        "sample now, as far as your presses tell; the shaded stretch is what it sweeps as the stage "
                        "moves with the beam on.")

    def sizeHint(self):
        return QSize(420, 280)

    def set_view(self, view, flash=False):
        if view != self.view or flash != self.flash:
            self.view, self.flash = view, flash
            self.update()

    def paintEvent(self, event):
        qp = QPainter(self)
        qp.setRenderHint(QPainter.RenderHint.Antialiasing)
        qp.fillRect(self.rect(), theme.color("plot_bg"))
        v = self.view or {}
        sample = v.get("sample")
        if not sample:
            qp.setPen(theme.color("text_muted"))
            qp.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "The sample is drawn here once a plan is set")
            return
        W, H = float(sample.get("w_mm") or 10.0), float(sample.get("h_mm") or 10.0)
        bx = sample.get("beam_x_mm")
        bx = W / 2 if bx is None else float(bx)
        spots = self._places(v.get("spots") or [])
        font = QFont(self.font())
        qp.setFont(font)
        fm = qp.fontMetrics()
        label_w = max([fm.horizontalAdvance(self._label(s)) for s in spots] + [fm.horizontalAdvance("edge 00.00 mm")])
        left, right, top, bottom = 14, label_w + 46, 16, 46
        aw, ah = max(10, self.width() - left - right), max(10, self.height() - top - bottom)
        k = min(aw / W, ah / H)                             # pixels per mm
        x0 = left + (aw - W * k) / 2
        y0 = top + (ah - H * k) / 2 + H * k                 # the bottom edge

        def X(mm):
            return x0 + mm * k

        def Y(mm):
            return y0 - mm * k
        text, muted, faint = theme.color("text"), theme.color("text_muted"), theme.color("text_faint")
        accent, ok, warn, fault = theme.color("accent"), theme.color("ok"), theme.color("warn"), theme.color("fault")
        qp.setPen(QPen(theme.color("border_strong"), 1.5))
        qp.setBrush(theme.color("card_alt"))
        qp.drawRect(QRectF(X(0), Y(H), W * k, H * k))
        reach = sample.get("reach_mm")
        if reach is not None and 0 < float(reach) < H:     # beyond where the stage can bring the beam
            reach = float(reach)
            qp.setPen(Qt.PenStyle.NoPen)
            qp.setBrush(QBrush(_alpha(theme.color("text_faint"), 70), Qt.BrushStyle.BDiagPattern))
            qp.drawRect(QRectF(X(0), Y(H), W * k, (H - reach) * k))
            qp.setPen(QPen(theme.color("text_muted"), 1, Qt.PenStyle.DashLine))
            qp.drawLine(QPointF(X(0), Y(reach)), QPointF(X(W), Y(reach)))
            fits = [t for t in (f"beyond the stage's reach ({reach:g} mm)", "beyond the stage's reach", "out of reach")
                    if fm.horizontalAdvance(t) <= W * k - 8]
            if fits and (H - reach) * k > fm.height() + 6:
                qp.drawText(QPointF(X(0) + 4, Y(H) + fm.ascent() + 3), fits[0])
        qp.setPen(QPen(accent, 2.5))
        qp.drawLine(QPointF(X(0), Y(0)), QPointF(X(W), Y(0)))
        qp.setPen(QPen(faint, 1, Qt.PenStyle.DashLine))
        qp.drawLine(QPointF(X(bx), Y(0) + 30), QPointF(X(bx), Y(H)))
        at, parked, stage = v.get("beam_at_mm"), bool(v.get("parked")), v.get("stage")   # (None, '': the editor's)
        current = v.get("spot")
        widest = max([float(s.get("footprint_mm") or s.get("spot_mm") or 1.0) for s in spots] + [1.0])
        if at is not None and not parked and at > 0 and not v.get("parking"):     # swept on the way in and out
            qp.setPen(Qt.PenStyle.NoPen)
            qp.setBrush(_alpha(warn, 45))
            qp.drawRect(QRectF(X(bx) - widest * k / 2, Y(at), widest * k, at * k))
        labels = []                                         # (where it points from, its y, text, colour)
        for s in spots:
            d = float(s.get("distance_mm") or 0.0)
            r = float(s.get("spot_mm") or 1.0) * k / 2
            rf = float(s.get("footprint_mm") or 0.0) * k / 2
            c = QPointF(X(bx), Y(d))
            status = s.get("status") or "pending"
            is_current = bool(current) and (s.get("name") == current or current in (s.get("phase_names") or ()))
            if rf > r + 0.5:
                qp.setPen(QPen(faint, 1, Qt.PenStyle.DotLine))
                qp.setBrush(Qt.BrushStyle.NoBrush)
                qp.drawEllipse(c, rf, rf)
            if status == "done":
                qp.setPen(QPen(ok, 1.5))
                qp.setBrush(_alpha(ok, 170))
            elif status == "active" or is_current:
                qp.setPen(QPen(accent, 3.0))
                qp.setBrush(_alpha(accent, 110 if self.flash else 50))
            elif status == "aborted":
                qp.setPen(QPen(fault, 1.5))
                qp.setBrush(Qt.BrushStyle.NoBrush)
            elif status == "skipped":
                qp.setPen(QPen(faint, 1.5))
                qp.setBrush(Qt.BrushStyle.NoBrush)
            else:
                qp.setPen(QPen(muted, 1.5))
                qp.setBrush(Qt.BrushStyle.NoBrush)
            qp.drawEllipse(c, r, r)
            if status in ("aborted", "skipped"):
                qp.drawLine(QPointF(c.x() - r, c.y() - r), QPointF(c.x() + r, c.y() + r))
                if status == "aborted":
                    qp.drawLine(QPointF(c.x() - r, c.y() + r), QPointF(c.x() + r, c.y() - r))
            labels.append((QPointF(c.x() + max(r, rf) + 2, c.y()), c.y(), self._label(s),
                           accent if (status == "active" or is_current) else ok if status == "done" else
                           fault if status == "aborted" else text if status == "pending" else faint))
        edge = v.get("edge_mm")                             # the edge reference, labelled with the spots
        labels.append((QPointF(X(W) + 2, Y(0)), Y(0), "edge" + (f" {edge:.2f} mm" if edge is not None else ""), accent))
        labels.sort(key=lambda a: a[1])
        lx = X(W) + 22
        for (p0, _, label, colour), y in zip(labels, self._spread([a[1] for a in labels], fm.height() + 1,
                                                                   fm.height() / 2, self.height() - 22)):
            qp.setPen(QPen(_alpha(colour, 140) if colour == accent and label.startswith("edge") else faint, 1))
            knee = QPointF(max(p0.x(), X(W) + 4), p0.y())  # (along to the sample's side, then to the label)
            qp.drawLine(p0, knee)
            qp.drawLine(knee, QPointF(lx - 3, y))
            qp.setPen(colour)
            qp.drawText(QPointF(lx, y + fm.ascent() / 2 - 1), label)
        if at is not None:                                  # where the beam meets the sample now
            c = QPointF(X(bx), Y(at))
            qp.setPen(QPen(muted if parked else fault, 2))
            qp.setBrush(Qt.BrushStyle.NoBrush)
            qp.drawLine(QPointF(c.x() - 9, c.y()), QPointF(c.x() + 9, c.y()))
            qp.drawLine(QPointF(c.x(), c.y() - 9), QPointF(c.x(), c.y() + 9))
            qp.drawEllipse(c, 5, 5)
            if parked:
                qp.drawText(QPointF(c.x() + 10, c.y() - 8), "parked")
        elif stage == "retracted":
            c = QPointF(X(bx), Y(0) + 22)
            qp.setPen(QPen(muted if parked else fault, 2))
            qp.drawLine(QPointF(c.x() - 7, c.y()), QPointF(c.x() + 7, c.y()))
            qp.drawLine(QPointF(c.x(), c.y() - 7), QPointF(c.x(), c.y() + 7))
            qp.setPen(muted)
            qp.drawText(QPointF(c.x() + 12, c.y() + fm.ascent() / 2 - 1),
                        "beam parked, stage out" if parked else "stage out: the beam goes on to the cup")
        elif stage:
            qp.setPen(muted)
            qp.drawText(QPointF(X(0), Y(0) + 24), "where the stage is: not said")
        size = f"{W:g} × {H:g} mm"                          # the sample's size, then a 1 mm scale bar beside it
        qp.setPen(QPen(muted, 1.5))
        qp.drawText(QPointF(X(0), self.height() - 6), size)
        sb_x, sb_y = X(0) + fm.horizontalAdvance(size) + 14, self.height() - 10
        qp.drawLine(QPointF(sb_x, sb_y), QPointF(sb_x + k, sb_y))
        qp.drawText(QPointF(sb_x + k + 5, self.height() - 6), "1 mm")

    @staticmethod
    def _spread(ys, gap, lo, hi):
        """Where to put labels that want to be at ys (ascending): at least gap apart, each crowd of labels centred
        on where its labels want to be, all between lo and hi (squeezed closer if they can't all fit)."""
        if not ys:
            return []
        gap = min(gap, (hi - lo) / max(1, len(ys) - 1)) if hi > lo else gap
        groups = [[y, [y]] for y in ys]                     # [the first label's y, where its labels want to be]

        def place(g):
            n = len(g[1])
            g[0] = min(max(sum(g[1]) / n - (n - 1) * gap / 2, lo), max(lo, hi - (n - 1) * gap))
        for g in groups:
            place(g)
        merged = True
        while merged:
            merged = False
            for i in range(len(groups) - 1):
                a, b = groups[i], groups[i + 1]
                if a[0] + len(a[1]) * gap > b[0] + 1e-6:
                    a[1].extend(b[1])
                    del groups[i + 1]
                    place(a)
                    merged = True
                    break
        return [g[0] + j * gap for g in groups for j in range(len(g[1]))]

    @staticmethod
    def _places(spots):
        """Spots at the same place (the phases of one spot, one after another) drawn as one: the largest footprint,
        under way if any phase is, done when all are."""
        out = {}
        for s in spots:
            key = round(float(s.get("distance_mm") or 0.0), 3)
            out.setdefault(key, []).append(s)
        merged = []
        for group in out.values():
            if len(group) == 1:
                merged.append(group[0])
                continue
            st = [g.get("status") or "pending" for g in group]
            status = ("active" if "active" in st else "done" if all(x == "done" for x in st) else
                      "aborted" if "aborted" in st else "skipped" if all(x == "skipped" for x in st) else "pending")
            names = [str(g.get("name") or "") for g in group]
            stem = os.path.commonprefix(names).rstrip(". -_") or " + ".join(names)
            done = sum(1 for x in st if x == "done")
            total = None
            if status == "done":                    # the phases' fluences add up at the one place
                try:
                    total = sum(float(g.get("fluence_cm2")) for g in group)
                except (TypeError, ValueError):
                    total = None
            merged.append(dict(group[0], name=f"{stem} ({len(group)} phases" + (f", {done} done)" if done else ")"),
                               status=status, spot_mm=max(float(g.get("spot_mm") or 0) for g in group),
                               footprint_mm=max(float(g.get("footprint_mm") or 0) for g in group),
                               passes=max(int(g.get("passes") or 0) for g in group),
                               fluence_cm2=total, phase_names=names))
        return merged

    @staticmethod
    def _label(s) -> str:
        cal = s.get("caliper_mm")
        out = f"{s.get('name', '')}  " + (f"{cal:.2f} mm" if cal is not None else f"{s.get('distance_mm', 0):.2f} mm↑")
        status = s.get("status")
        if status == "done":
            phi = s.get("fluence_cm2")
            try:
                out += f"  {float(phi):.2g}" if phi not in (None, "") else "  done"
            except (TypeError, ValueError):
                out += "  done"
        elif status in ("skipped", "aborted"):
            out += f"  {status}"
        if s.get("passes"):
            out += f"  ({s['passes']}× swept)"
        return out


class SampleWindow(QDialog):
    """The sample's drawing in a window of its own, as big as you like."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("The sample")
        self.resize(640, 640)
        lay = QVBoxLayout(self)
        self.drawing = SampleView(self, min_height=300)
        lay.addWidget(self.drawing)


def sample_view(d: dict) -> dict:
    """What SampleView draws, from the stage meter service's telemetry."""
    return {"sample": d.get(f"{PLAN}.sample"), "spots": d.get(f"{PLAN}.spots") or [],
            "beam_at_mm": d.get(f"{PLAN}.beam_at_mm"), "stage": d.get(f"{PLAN}.stage"),
            "spot": d.get(f"{PLAN}.spot") if d.get(f"{PLAN}.running") else "",
            "parked": d.get(f"{PLAN}.beam_parked"), "edge_mm": d.get(f"{PLAN}.edge_caliper_mm"),
            "parking": bool((d.get(f"{PLAN}.definition") or {}).get("park_amu"))}


class PlanSection:
    """The panel's "Spot plan" group. panel: the StageMeterWidget (send, data, settings, cmd_thread)."""

    def __init__(self, panel, title="3. Spot plan"):
        self.panel = panel
        self.pending = []                   # (ticket of a press, the magnet's current to set once it is taken)
        self._buttons_key = None
        self._value_rows = []
        self._spots_key = None
        self.group = QGroupBox(title)
        lay = QVBoxLayout(self.group)
        head = QHBoxLayout()
        self.chip = chip("NO PLAN", "off")
        head.addWidget(self.chip, 1)
        self.btn_edit = QPushButton("Plan...")
        self.btn_edit.setToolTip("Make or change the spot plan: its spots (where, what bias, what fluence), the edge "
                                 "reference, parking, how k is watched")
        self.btn_edit.clicked.connect(self.edit)
        head.addWidget(self.btn_edit)
        self.btn_start = QPushButton("Start plan")
        set_tone(self.btn_start, "primary")
        self.btn_start.clicked.connect(lambda: self.panel.send(f"{DOSE}.cmd_plan_start", True))
        head.addWidget(self.btn_start)
        lay.addLayout(head)

        self.card = QWidget()
        set_role(self.card, "card")
        card = QVBoxLayout(self.card)
        self.lbl_title = QLabel("")
        set_role(self.lbl_title, "title")
        self.lbl_title.setWordWrap(True)
        card.addWidget(self.lbl_title)
        self.lbl_hero = QLabel("")
        set_role(self.lbl_hero, "readout-lg")
        self.lbl_hero.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card.addWidget(self.lbl_hero)
        self.bar = QProgressBar()                   # (the dose under way: done, and the time left)
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(True)
        self.bar.setVisible(False)
        card.addWidget(self.bar)
        self.lbl_text = QLabel("")
        self.lbl_text.setWordWrap(True)
        card.addWidget(self.lbl_text)
        self.chip_prompt = chip("", "warn")
        self.chip_prompt.setWordWrap(True)
        self.chip_prompt.setVisible(False)
        card.addWidget(self.chip_prompt)
        self.lbl_attention = QLabel("")
        self.lbl_attention.setWordWrap(True)
        set_role(self.lbl_attention, "warning")
        self.lbl_attention.setVisible(False)
        card.addWidget(self.lbl_attention)
        self.values = QGridLayout()
        self.values.setColumnStretch(1, 1)
        card.addLayout(self.values)
        self.input_row = QWidget()
        row = QHBoxLayout(self.input_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.lbl_input = QLabel("")
        row.addWidget(self.lbl_input)
        self.ed_input = QLineEdit()
        self.ed_input.setPlaceholderText("mm")
        row.addWidget(self.ed_input, 1)
        self.btn_input = QPushButton("")
        set_tone(self.btn_input, "primary")
        self.btn_input.clicked.connect(self._send_input)
        self.ed_input.returnPressed.connect(self._send_input)
        row.addWidget(self.btn_input)
        self.input_row.setVisible(False)
        card.addWidget(self.input_row)
        self.button_grid = QGridLayout()
        card.addLayout(self.button_grid)
        lay.addWidget(self.card)
        self.card.setVisible(False)

        self.drawing = SampleView(min_height=230)
        lay.addWidget(self.drawing)
        drow = QHBoxLayout()
        self.lbl_drawing = QLabel("")
        set_role(self.lbl_drawing, "caption")
        drow.addWidget(self.lbl_drawing, 1)
        self.btn_bigger = QPushButton("Bigger view...")
        self.btn_bigger.setToolTip("The sample's drawing in a window of its own, as big as you like")
        self.btn_bigger.clicked.connect(self.show_window)
        drow.addWidget(self.btn_bigger)
        lay.addLayout(drow)
        self.window = None

        self.stage_row = QWidget()
        srow = QHBoxLayout(self.stage_row)
        srow.setContentsMargins(0, 0, 0, 0)
        self.lbl_stage = QLabel("")
        set_role(self.lbl_stage, "caption")
        srow.addWidget(self.lbl_stage, 1)
        self.btn_stage_in = QPushButton("Stage in")
        self.btn_stage_in.setToolTip("Say the stage is in the beam (no plan running): in the simulator this moves it")
        self.btn_stage_in.clicked.connect(lambda: self._stage("inserted"))
        self.btn_stage_out = QPushButton("Stage out")
        self.btn_stage_out.setToolTip("Say the stage is retracted, clear of the beam (no plan running)")
        self.btn_stage_out.clicked.connect(lambda: self._stage("retracted"))
        srow.addWidget(self.btn_stage_in)
        srow.addWidget(self.btn_stage_out)
        lay.addWidget(self.stage_row)

        self.tbl = QTableWidget(0, 9)
        self.tbl.setHorizontalHeaderLabels(["Spot", "Edge→ (mm)", "Caliper (mm)", "Bias (kV)", "keV", "Ø (mm)",
                                            "Target (cm⁻²)", "Time", "Done"])
        header = self.tbl.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.tbl.setMinimumHeight(110)
        self.tbl.setMaximumHeight(260)
        self.tbl.setToolTip("The plan's spots, highest on the sample first. Edge→: the spot's centre from the edge "
                            "reference; Ø: its expected diameter (the lens model at its bias); Time: the beam time it "
                            "takes at its beam's latest cup reading (≈, or the plan's guess, ~), what is left of the "
                            "one under way, or what a spot done took; Done: the fluence logged, and the closing check "
                            "(the count against the cup on the way out)")
        lay.addWidget(self.tbl)
        self.lbl_notes = QLabel("")
        self.lbl_notes.setWordWrap(True)
        set_role(self.lbl_notes, "caption")
        lay.addWidget(self.lbl_notes)

    # ------------------------------------------------------------------ the service
    def _stage(self, where):
        self.panel.send(f"{DOSE}.cmd_plan_action", {"action": "stage", "value": where})

    def _press(self, b: dict, value=None):
        d = self.panel.data
        question = CONFIRM.get(b["action"])
        if question and QMessageBox.question(self.group, "Spot plan", question) != QMessageBox.StandardButton.Yes:
            return
        ticket = self.panel.send(f"{DOSE}.cmd_plan_action", {"action": b["action"], "step": d.get(f"{PLAN}.step"),
                                                             "value": value})
        if b.get("magnet") is not None:
            self.pending.append((ticket, float(b["magnet"])))
            self.poll()

    def _send_input(self):
        spec = self.panel.data.get(f"{PLAN}.input") or {}
        text = self.ed_input.text().strip()
        try:
            float(text)
        except ValueError:
            QMessageBox.warning(self.group, "Spot plan", f"Type the {spec.get('label', 'value').lower()} as a number.")
            return
        self._press({"action": spec.get("action", "edge")}, text)
        self.ed_input.clear()

    def poll(self):
        """Presses that also move the magnet: its setpoint goes once the service has taken the press."""
        keep = []
        for ticket, amps in self.pending:
            if ticket is None or not hasattr(ticket, "done"):
                self._magnet(amps)
            elif ticket.done():
                if ticket.ok:                       # (CommandTicket.ok is a property)
                    self._magnet(amps)
            elif time.time() - getattr(ticket, "created", time.time()) < 10.0:
                keep.append((ticket, amps))
        self.pending = keep

    def _magnet(self, amps):
        self.panel.cmd_thread.send_command("magnet", MAGNET_SP, float(amps), origin="hmi")

    # ------------------------------------------------------------------ drawing
    def refresh(self, d: dict, now: float, flash: bool):
        self.poll()
        online = d.get(f"{PLAN}.running") is not None
        loaded, running = bool(d.get(f"{PLAN}.loaded")), bool(d.get(f"{PLAN}.running"))
        spots = d.get(f"{PLAN}.spots") or []
        done = sum(1 for s in spots if s.get("status") == "done")
        name = d.get(f"{PLAN}.name") or ""
        if not online:
            self.chip.setText("OFFLINE: no data from the stage meter service")
            set_tone(self.chip, "unknown")
        elif not loaded:
            self.chip.setText("NO PLAN: Plan... to make one")
            set_tone(self.chip, "off")
        elif running:
            spot = d.get(f"{PLAN}.spot")
            self.chip.setText(f"RUNNING: '{name}'" + (f", spot {spot}" if spot else "") + f" ({done} of {len(spots)} done)")
            set_tone(self.chip, "fault" if (d.get(f"{PLAN}.stat_attention") and flash) else
                     "warn" if d.get(f"{PLAN}.stat_attention") else "seq")
        else:
            todo = sum(1 for s in spots if s.get("status") in ("pending", "active"))
            self.chip.setText(f"'{name}': {done} of {len(spots)} done" + ("" if todo else ", none to do"))
            set_tone(self.chip, "ok" if not todo else "info")
        self.btn_edit.setEnabled(online)
        self.btn_edit.setToolTip("Change the spots still to do, add or take out spots, or change this spot's target, "
                                 "while the plan runs" if running else "")
        self.btn_start.setVisible(not running)
        self.btn_start.setEnabled(online and loaded and not bool(d.get(f"{DOSE}.stat_active")))
        self.card.setVisible(running)
        self.stage_row.setVisible(online and not running)
        stage, bias = d.get(f"{PLAN}.stage") or "unknown", d.get(f"{PLAN}.bias_kV")
        self.lbl_stage.setText(f"Stage: {stage} (as last said)" +
                               (f" · bias {bias:+.2f} kV" if bias else " · bias 0 V" if bias == 0 else ""))
        self.btn_stage_in.setEnabled(stage != "inserted")
        self.btn_stage_out.setEnabled(stage != "retracted")
        if running:
            self._refresh_card(d, flash)
        view = sample_view(d)
        self.tbl.setVisible(loaded)
        self.drawing.setVisible(loaded)
        self.btn_bigger.setVisible(loaded)
        self.drawing.set_view(view, flash)
        if self.window is not None and self.window.isVisible():
            self.window.drawing.set_view(view, flash)
        smp = d.get(f"{PLAN}.sample") or {}
        self.lbl_drawing.setText(f"Sample {smp.get('w_mm', 0):g} × {smp.get('h_mm', 0):g} mm (set in Plan...)"
                                 if smp else "")
        self._refresh_spots(spots, d)
        notes = []
        if loaded:
            notes.append(self.time_left_text(d))
        if loaded and not running:
            edge = d.get(f"{PLAN}.edge_caliper_mm")
            notes.append(f"Edge reference: caliper {edge:.2f} mm ({d.get(f'{PLAN}.edge_note') or 'typed in'})"
                         if edge is not None else "No edge reference yet: the plan starts by finding it.")
            if d.get(f"{PLAN}.count_by") == "time":
                notes.append("Counted by time: each dose is the beam time at the cup's current read on the peak just "
                             "before the stage goes in; the beam is parked by itself at each spot's target.")
            elif d.get(f"{PLAN}.area_basis") == "aperture":
                notes.append("Fluence counted per aperture area (M = 1): at least the target on each spot whatever "
                             "M is; the fluence on a spot is the count / M², once M is measured.")
            notes += [f"⚠ {w}" for w in (d.get(f"{PLAN}.warnings") or [])]
        notes = [n for n in notes if n]
        self.lbl_notes.setText("\n".join(notes))
        self.lbl_notes.setVisible(bool(notes))

    @staticmethod
    def time_left_text(d) -> str:
        """The beam time the spots still to do take, as far as it can be worked out."""
        left, unknown = d.get(f"{PLAN}.time_left_s"), d.get(f"{PLAN}.time_unknown") or 0
        spots = f"{unknown} spot{'s' if unknown > 1 else ''}"
        if left:
            return (f"Beam time still to do: ≈ {fmt_hm(left)}" +
                    (f" + {spots} with no current known yet (read on the cup)" if unknown else "") +
                    " (the stage moves and the tuning on top).")
        if unknown:
            return f"Beam time still to do: not known yet ({spots} with no current known: read on the cup)."
        return ""

    def _refresh_card(self, d, flash):
        self.lbl_title.setText(d.get(f"{PLAN}.title") or "")
        self.lbl_hero.setText(d.get(f"{PLAN}.hero") or "")
        self.lbl_text.setText(d.get(f"{PLAN}.text") or "")
        progress = d.get(f"{PLAN}.progress")
        shown = progress is not None and d.get(f"{PLAN}.step") in ("dose", "target")
        self.bar.setVisible(shown)
        if shown:
            left = d.get(f"{PLAN}.dose_left_s")
            self.bar.setValue(int(1000 * min(1.0, max(0.0, progress))))
            self.bar.setFormat(f"{100 * progress:.1f} %" + (f"  ·  {fmt_dur(left)} left of "
                                                            f"{fmt_dur(d.get(f'{PLAN}.dose_time_s'))}"
                                                            if left is not None else ""))
        prompt = d.get(f"{PLAN}.prompt") or ""
        self.chip_prompt.setVisible(bool(prompt))
        if prompt:
            what = "THE CUP" if d.get(f"{PLAN}.count_by") == "time" else "k"
            self.chip_prompt.setText(f"MEASURE {what} AGAIN: {prompt}")
            set_tone(self.chip_prompt, "fault" if flash else "warn")
        attention = d.get(f"{PLAN}.attention_text") or ""
        self.lbl_attention.setVisible(bool(attention))
        self.lbl_attention.setText(f"⚠ {attention}")
        values = d.get(f"{PLAN}.values") or []
        while len(self._value_rows) < len(values):
            k = len(self._value_rows)
            a, b = QLabel(""), QLabel("")
            set_role(a, "caption")
            b.setWordWrap(True)
            self.values.addWidget(a, k, 0)
            self.values.addWidget(b, k, 1)
            self._value_rows.append((a, b))
        for k, (a, b) in enumerate(self._value_rows):
            shown = k < len(values)
            a.setVisible(shown)
            b.setVisible(shown)
            if shown:
                label, text, tone = (list(values[k]) + [None, None, None])[:3]
                a.setText(str(label))
                b.setText(str(text))
                set_ink(b, tone if tone in ("ok", "warn", "fault", "info") else None)
        spec = d.get(f"{PLAN}.input")
        self.input_row.setVisible(bool(spec))
        if spec:
            self.lbl_input.setText(spec.get("label", ""))
            self.btn_input.setText(spec.get("button", "OK"))
        buttons = d.get(f"{PLAN}.buttons") or []
        key = tuple((b.get("action"), b.get("label"), b.get("tone"), b.get("enabled"), b.get("tip")) for b in buttons)
        if key != self._buttons_key:
            self._buttons_key = key
            while self.button_grid.count():
                w = self.button_grid.takeAt(0).widget()
                if w is not None:
                    w.deleteLater()
            for k, b in enumerate(buttons):
                btn = QPushButton(b.get("label", b.get("action")))
                btn.setEnabled(bool(b.get("enabled", True)))
                btn.setToolTip(b.get("tip") or "")
                if b.get("tone"):
                    set_tone(btn, b["tone"])
                btn.clicked.connect(lambda _=False, b=dict(b): self._press(b))
                self.button_grid.addWidget(btn, k // 2, k % 2)

    def _refresh_spots(self, spots, d):
        key = json.dumps(spots, sort_keys=True, default=str)
        if key == self._spots_key:
            return
        self._spots_key = key
        self.tbl.setRowCount(len(spots))
        current = d.get(f"{PLAN}.spot")
        for r, s in enumerate(spots):
            status = s.get("status", "")
            done = STATUS_TEXT.get(status, status)
            if status == "done":
                phi, cc = s.get("fluence_cm2"), s.get("closing_check_pct")
                done = (f"{float(phi):.3g}" if phi not in (None, "") else "done") + \
                       (f" ({cc:+.1f} %)" if isinstance(cc, (int, float)) else "")
            name = s.get("name", "") + (f" · {s['species']}" if s.get("species") else "")
            time_text, time_tip = self.time_cell(s, s.get("name") == current and status == "active")
            values = [name, f"{s.get('distance_mm', 0):.2f}",
                      "" if s.get("caliper_mm") is None else f"{s['caliper_mm']:.2f}", f"{s.get('bias_kV', 0):+.1f}",
                      f"{s.get('energy_keV', 0):.1f}", f"{s.get('spot_mm', 0):.2f}", f"{s.get('target_cm2', 0):.3g}",
                      time_text, done + (f" · swept {s['passes']}×" if s.get("passes") else "")]
            for c, v in enumerate(values):
                item = QTableWidgetItem(v)
                if c == 7 and time_tip:
                    item.setToolTip(time_tip)
                if s.get("name") == current and status == "active":
                    item.setForeground(theme.color("accent"))
                elif status in ("aborted",):
                    item.setForeground(theme.color("fault"))
                elif status in ("skipped",):
                    item.setForeground(theme.color("text_faint"))
                self.tbl.setItem(r, c, item)

    @staticmethod
    def time_cell(s: dict, under_way: bool) -> tuple:
        """(text, tooltip) for a spot's Time: what it took (done), what is left (under way), or what it will take
        at its beam's latest cup reading (≈) or the plan's guess for it (~); '?' if neither is known."""
        status, secs, left = s.get("status"), s.get("time_s"), s.get("left_s")
        nA, how = s.get("time_nA"), s.get("time_how") or ""
        if status == "done":
            return (fmt_dur(secs), "the beam time it took") if secs is not None else ("", "")
        if status in ("skipped", "aborted"):
            return "", ""
        if under_way and left is not None:
            return f"{fmt_dur(left)} left", (f"of {fmt_dur(secs)}" if secs is not None else "") + \
                (f" at {nA:.4g} nA" if nA else "")
        if under_way and s.get("dosing"):
            return "…", "its dose is under way: the time left shows once its rate is known"
        if secs is None:
            return "?", "no current known for its beam yet: read it on the cup, or give the plan an expected current"
        mark = "~" if how == "the plan's guess" else "≈"
        return f"{mark}{fmt_hm(secs)}", f"at {nA:.4g} nA ({how})" if nA else how

    def show_window(self):
        if self.window is None:
            self.window = SampleWindow(self.group)
        self.window.drawing.set_view(sample_view(self.panel.data))
        self.window.show()
        self.window.raise_()

    # ------------------------------------------------------------------ the editor
    def edit(self):
        d = self.panel.data
        mc = getattr(self.panel, "mass_calibration", None)
        cal = mc() if callable(mc) else None
        dlg = PlanDialog(self.group, d.get(f"{PLAN}.definition"), d.get(f"{PLAN}.spots") or [],
                         mass_offset=None if not cal else cal.get("i_off"), running=bool(d.get(f"{PLAN}.running")))
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_plan is not None:
            self.panel.send(f"{DOSE}.cmd_plan_set", dlg.result_plan)


class LadderDialog(QDialog):
    """Spots in a column down the sample, highest first: the same fluence, or a ladder of fluences."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Fill the spots")
        form = QFormLayout(self)
        self.ed_prefix = QLineEdit("A")
        self.sp_first = QDoubleSpinBox()
        self.sp_first.setRange(0.0, 200.0)
        self.sp_first.setDecimals(2)
        self.sp_first.setValue(9.0)
        self.sp_first.setSuffix(" mm")
        self.sp_first.setToolTip("The first (highest) spot's centre from the edge: the stage furthest in")
        self.sp_step = QDoubleSpinBox()
        self.sp_step.setRange(0.5, 50.0)
        self.sp_step.setDecimals(2)
        self.sp_step.setValue(2.5)
        self.sp_step.setSuffix(" mm")
        self.sp_count = QSpinBox()
        self.sp_count.setRange(1, 50)
        self.sp_count.setValue(3)
        self.sp_bias = QDoubleSpinBox()
        self.sp_bias.setRange(-60.0, 60.0)
        self.sp_bias.setDecimals(2)
        self.sp_bias.setValue(30.0)
        self.sp_bias.setSuffix(" kV")
        self.ed_target = QLineEdit("1e17")
        self.sp_factor = QDoubleSpinBox()
        self.sp_factor.setRange(0.01, 100.0)
        self.sp_factor.setDecimals(3)
        self.sp_factor.setValue(1.0)
        self.sp_factor.setToolTip("Each spot's target over the one before: 1 for all the same, 2 for a ladder of "
                                  "doublings")
        self.cb_replace = QCheckBox("Replace the spots (otherwise add them)")
        self.cb_replace.setChecked(True)
        form.addRow("Names", self.ed_prefix)
        form.addRow("First spot from the edge", self.sp_first)
        form.addRow("Each next one lower by", self.sp_step)
        form.addRow("Spots", self.sp_count)
        form.addRow("Bias", self.sp_bias)
        form.addRow("First target (cm⁻²)", self.ed_target)
        form.addRow("Target × each next", self.sp_factor)
        form.addRow("", self.cb_replace)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        form.addRow(box)

    def spots(self):
        try:
            target = float(self.ed_target.text())
        except ValueError:
            raise PlanError("the first target isn't a number (e.g. 1e17)") from None
        out = []
        for k in range(self.sp_count.value()):
            d = self.sp_first.value() - k * self.sp_step.value()
            if d < 0:
                raise PlanError(f"spot {k + 1} would be {-d:.2f} mm past the edge: fewer spots, or closer")
            out.append({"name": f"{self.ed_prefix.text().strip() or 'S'}{k + 1}", "distance_mm": round(d, 3),
                        "bias_kV": self.sp_bias.value(), "target_cm2": target * self.sp_factor.value() ** k,
                        "spot_mm": None, "notes": ""})
        return out


class PlanDialog(QDialog):
    """Make or change the spot plan. result_plan: the plan to send (a dict), once accepted."""

    COLS = ["Spot", "Edge→ (mm)", "Bias (kV)", "Target (cm⁻²)", "Ø given (mm)", "Notes", "Beam", "amu", "Atoms",
            "keV at 0 V", "Expect (nA)", "Caliper (mm)", "keV", "Ø model (mm)", "Time", "Status"]
    FIRST_WORKED = 11                   # (the columns from here on are worked out, not typed)
    TIPS = {"Beam": "The spot's own beam, if not the plan's species", "amu": "Its beam's mass (for the park current)",
            "Atoms": "Atoms counted per ion of its beam, if not the plan's (2 for Cr₂⁻, 3 for O₃⁻): the target is "
                     "in those atoms per cm²",
            "keV at 0 V": "Its ions' energy with the stage at 0 V, if not the plan's (another extraction voltage)",
            "Expect (nA)": "The cup current expected on its peak: its time is worked out from this until its beam "
                           "is read on the cup",
            "Time": "The beam time to its target at the current expected (the dose's own rate decides in the end)"}

    def __init__(self, parent, definition=None, progress=(), mass_offset=None, running=False):
        super().__init__(parent)
        self.setWindowTitle("Spot plan")
        self.resize(1180, 720)
        self.result_plan = None
        self._filling = False
        self.status = {s.get("name"): s.get("status") for s in progress}
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        lay.addLayout(top)
        left, right = QFormLayout(), QFormLayout()
        top.addLayout(left, 1)
        top.addLayout(right, 1)
        self.ed_name = QLineEdit()
        self.ed_species = QLineEdit()
        self.sp_mass = self._spin(0.5, 500.0, 2, " amu", "The species' mass (for the park current)")
        self.sp_atoms = QSpinBox()
        self.sp_atoms.setRange(1, 50)
        self.sp_charge = QSpinBox()
        self.sp_charge.setRange(1, 5)
        ions = QHBoxLayout()
        for text, w in (("atoms/ion", self.sp_atoms), ("charge/ion", self.sp_charge)):
            ions.addWidget(QLabel(text))
            ions.addWidget(w)
        self.sp_aperture = self._spin(0.01, 100.0, 3, " mm")
        self.cb_shape = QComboBox()
        self.cb_shape.addItems(["round", "square"])
        ap = QHBoxLayout()
        ap.addWidget(self.sp_aperture, 2)
        ap.addWidget(self.cb_shape, 1)
        self.sp_energy = self._spin(0.1, 500.0, 2, " keV", "The ions' energy with the stage at 0 V: the energy on "
                                    "the sample is this plus the bias, and the lens model needs it")
        self.cb_basis = QComboBox()
        self.cb_basis.addItem("the aperture's area (M = 1): at least the target whatever M is", "aperture")
        self.cb_basis.addItem("the lens model's spot (aperture × M at the bias)", "model")
        self.cb_basis.setToolTip("A positive bias shrinks the spot by an M not yet measured. Counting per aperture "
                                 "area gives each spot at least its target whatever M turns out to be; the fluence on "
                                 "the spot is then the count / M² (the log keeps the count at M = 1 for either)")
        self.cb_count = QComboBox()
        self.cb_count.addItem("the stage meter's current", "meter")
        self.cb_count.addItem("time at the cup's current: the beam parked by itself at the end", "time")
        self.cb_count.setToolTip("Time: for a sample that carries no current to the stage (sapphire) or a meter not "
                                 "to be trusted. Each dose is the beam time at the cup's steady reading on the peak "
                                 "just before the stage goes in, and the beam is parked by itself at the target "
                                 "(parking must be on). Measure the cup again whenever you like: the clock carries on "
                                 "at the new reading")
        left.addRow("Name", self.ed_name)
        left.addRow("Species", self.ed_species)
        left.addRow("Mass", self.sp_mass)
        left.addRow("", ions)
        left.addRow("Aperture", ap)
        left.addRow("Beam at 0 V", self.sp_energy)
        left.addRow("Fluence per", self.cb_basis)
        left.addRow("Count the dose by", self.cb_count)

        self.ed_edge = QLineEdit()
        self.ed_edge.setPlaceholderText("empty: find it first (half the cup's current)")
        self.ed_edge.setToolTip("The caliper reading with the sample's edge on the beam's centre (the cup at half "
                                "its full reading)")
        self.cb_inwards = QCheckBox("The caliper reading grows as the stage goes in (down)")
        self.cb_park = QCheckBox("Park the beam while the stage moves, at")
        self.sp_park = self._spin(0.5, 500.0, 2, " amu")
        park = QHBoxLayout()
        park.addWidget(self.cb_park)
        park.addWidget(self.sp_park)
        self.sp_offset = self._spin(-50.0, 50.0, 4, " A", "The mass calibration's I_off (m = k (I + I_off)² / E), "
                                    "for the park current (from the Mass Scan panel where it is open)")
        self.sp_drift = self._spin(1.0, 100.0, 1, " %", "Ask for k again when the stage current (dark subtracted) "
                                   "moves this far from its value when k was measured")
        self.sp_recal = self._spin(0.0, 1440.0, 0, " min", "Ask for k again after this long (0: on drift alone)")
        self.cb_closing = QCheckBox("Closing check: the cup read once more after each spot")
        self.sp_dark = self._spin(2.0, 300.0, 0, " s", "How long the dark current is averaged")
        self.sp_w = self._spin(0.5, 300.0, 2, " mm", "The sample's width")
        self.sp_h = self._spin(0.5, 300.0, 2, " mm", "The sample's height, from its bottom edge (the edge reference) "
                               "to its top")
        self.sp_bx = self._spin(-0.01, 300.0, 2, " mm", "Where the beam crosses the sample, from its left edge (the "
                                "stage only moves up and down, so every spot is on this line)")
        self.sp_bx.setSpecialValueText("the middle")
        self.sp_reach = self._spin(-0.01, 300.0, 2, " mm", "How far up the sample, from its bottom edge, the stage "
                                   "can bring the beam: spots beyond it are flagged, and the drawing shades the rest")
        self.sp_reach.setSpecialValueText("not known")
        size = QHBoxLayout()
        size.addWidget(self.sp_w)
        size.addWidget(QLabel("×"))
        size.addWidget(self.sp_h)
        right.addRow("Edge reference", self.ed_edge)
        right.addRow("", self.cb_inwards)
        right.addRow("", park)
        right.addRow("Mass cal. I_off", self.sp_offset)
        self.lbl_drift, self.lbl_recal = QLabel("Measure k again at"), QLabel("... or every")
        right.addRow(self.lbl_drift, self.sp_drift)
        right.addRow(self.lbl_recal, self.sp_recal)
        right.addRow("", self.cb_closing)
        right.addRow("Dark averaged over", self.sp_dark)
        left.addRow("Sample (W × H)", size)
        left.addRow("Beam crosses at", self.sp_bx)
        left.addRow("Stage reaches", self.sp_reach)

        middle = QHBoxLayout()
        lay.addLayout(middle, 1)
        self.tbl = QTableWidget(0, len(self.COLS))
        self.tbl.setHorizontalHeaderLabels(self.COLS)
        for c, name in enumerate(self.COLS):
            if name in self.TIPS:
                self.tbl.horizontalHeaderItem(c).setToolTip(self.TIPS[name])
        self.tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tbl.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Interactive)
        self.tbl.setColumnWidth(5, 220)                     # (notes run long: the whole note is in its tooltip)
        self.tbl.horizontalHeader().setStretchLastSection(True)
        self.tbl.setToolTip("Highest on the sample first (the stage furthest in): the beam, swept across the sample "
                            "as the stage moves, then only ever crosses spots still to come")
        middle.addWidget(self.tbl, 5)
        self.preview = SampleView(self, min_height=260)
        self.preview.setMinimumWidth(260)
        middle.addWidget(self.preview, 2)
        rows = QHBoxLayout()
        for text, slot in (("Add", self.add_row), ("Remove", self.remove_row), ("Up", lambda: self.move(-1)),
                           ("Down", lambda: self.move(1)), ("Fill...", self.fill), ("Shift...", self.shift)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            rows.addWidget(b)
        rows.addStretch()
        for text, slot in (("Load...", self.load), ("Save as...", self.save_as)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            rows.addWidget(b)
        lay.addLayout(rows)
        self.lbl_loaded = QLabel("")
        set_role(self.lbl_loaded, "caption")
        self.lbl_loaded.setVisible(False)
        lay.addWidget(self.lbl_loaded)
        self.lbl_time = QLabel("")
        set_role(self.lbl_time, "caption")
        lay.addWidget(self.lbl_time)
        self.lbl_warn = QLabel("")
        self.lbl_warn.setWordWrap(True)
        set_role(self.lbl_warn, "warning")
        lay.addWidget(self.lbl_warn)
        bottom = QHBoxLayout()
        self.cb_reset = QCheckBox("Reset the progress (every spot to do again)")
        bottom.addWidget(self.cb_reset)
        self.running = running
        if running:
            self.cb_reset.setEnabled(False)
            note = QLabel("The plan is running: the spots still to do can be changed, added, taken out or reordered; "
                          "the spot under way can change its target and notes only. Spots done keep their results.")
            note.setWordWrap(True)
            set_role(note, "caption")
            lay.addWidget(note)
        bottom.addStretch()
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.btn_send = box.addButton("Send to the service", QDialogButtonBox.ButtonRole.AcceptRole)
        set_tone(self.btn_send, "primary")
        box.accepted.connect(self.send)
        box.rejected.connect(self.reject)
        bottom.addWidget(box)
        lay.addLayout(bottom)

        self.set_plan(definition or self.default_plan(mass_offset))
        for w in (self.sp_energy, self.sp_aperture, self.sp_charge, self.sp_w, self.sp_h, self.sp_bx, self.sp_reach,
                  self.sp_atoms):
            w.valueChanged.connect(lambda _: self.recompute())
        self.ed_edge.textChanged.connect(lambda _: self.recompute())
        self.cb_inwards.toggled.connect(lambda _: self.recompute())
        self.cb_basis.currentIndexChanged.connect(lambda _: self.recompute())
        self.cb_count.currentIndexChanged.connect(lambda _: self._count_changed())
        self._count_changed()
        self.cb_shape.currentIndexChanged.connect(lambda _: self.recompute())
        self.cb_park.toggled.connect(lambda on: self.sp_park.setEnabled(on))
        self.tbl.itemChanged.connect(lambda _: self.recompute())

    def _count_changed(self):
        """Counted by time there is no k and no dark: what is asked again is the cup."""
        timed = self.cb_count.currentData() == "time"
        self.sp_drift.setEnabled(not timed)
        self.sp_dark.setEnabled(not timed)
        self.lbl_recal.setText("Ask for the cup again every" if timed else "... or every")
        self.sp_recal.setToolTip("Ask for the cup to be read again (the stage out and back) after this long: 0, "
                                 "never (it can be read again whenever you like)" if timed else
                                 "Ask for k again after this long (0: on drift alone)")
        self.recompute()

    @staticmethod
    def _spin(lo, hi, decimals, suffix="", tip=""):
        w = QDoubleSpinBox()
        w.setRange(lo, hi)
        w.setDecimals(decimals)
        w.setSuffix(suffix)
        w.setToolTip(tip)
        return w

    @staticmethod
    def default_plan(mass_offset=None):
        return {"name": time.strftime("Plan %Y-%m-%d"), "species": "28Si-", "mass_amu": 28.0, "atoms_per_ion": 1,
                "charge_per_ion": 1, "aperture_mm": 1.4, "shape": "round", "beam_energy_keV": 28.0,
                "area_basis": "aperture", "edge_caliper_mm": None, "caliper_inwards": 1, "park_amu": 27.5,
                "mass_offset_A": 0.223 if mass_offset is None else mass_offset, "drift_pct": 10.0, "recal_min": 20.0,
                "closing_check": True, "dark_s": 30.0, "sample_w_mm": 10.0, "sample_h_mm": 10.0, "beam_x_mm": None,
                "spots": [{"name": "A1", "distance_mm": 8.0, "bias_kV": 30.0, "target_cm2": 1e17, "spot_mm": None,
                           "notes": ""}]}

    # ------------------------------------------------------------------ to and from the form
    def set_plan(self, p: dict):
        self._filling = True
        self.ed_name.setText(str(p.get("name") or ""))
        self.ed_species.setText(str(p.get("species") or ""))
        self.sp_mass.setValue(float(p.get("mass_amu") or 28.0))
        self.sp_atoms.setValue(int(p.get("atoms_per_ion") or 1))
        self.sp_charge.setValue(int(p.get("charge_per_ion") or 1))
        self.sp_aperture.setValue(float(p.get("aperture_mm") or 1.4))
        self.cb_shape.setCurrentText(p.get("shape") or "round")
        self.sp_energy.setValue(float(p.get("beam_energy_keV") or 28.0))
        self.cb_basis.setCurrentIndex(1 if p.get("area_basis") == "model" else 0)
        self.cb_count.setCurrentIndex(1 if p.get("count_by") == "time" else 0)
        self.ed_edge.setText(_fmt(p.get("edge_caliper_mm")))         # (a number, or the text typed: plan()'s)
        self.cb_inwards.setChecked(int(p.get("caliper_inwards", 1) or 1) > 0)
        park = p.get("park_amu")
        self.cb_park.setChecked(park is not None)
        self.sp_park.setValue(float(park if park is not None else 27.5))
        self.sp_park.setEnabled(park is not None)
        self.sp_offset.setValue(float(p.get("mass_offset_A", 0.223)))
        self.sp_drift.setValue(float(p.get("drift_pct", 10.0)))
        self.sp_recal.setValue(float(p.get("recal_min", 20.0)))
        self.cb_closing.setChecked(bool(p.get("closing_check", True)))
        self.sp_dark.setValue(float(p.get("dark_s", 30.0)))
        self.sp_w.setValue(float(p.get("sample_w_mm") or 10.0))
        self.sp_h.setValue(float(p.get("sample_h_mm") or 10.0))
        bx = p.get("beam_x_mm")
        self.sp_bx.setValue(-0.01 if bx in (None, "") else float(bx))
        reach = p.get("reach_mm")
        self.sp_reach.setValue(-0.01 if reach in (None, "") else float(reach))
        self.tbl.setRowCount(0)
        for s in p.get("spots") or []:
            self.add_row(s)
        self._filling = False
        self.recompute()

    def plan(self) -> dict:
        spots = []
        for r in range(self.tbl.rowCount()):
            cell = lambda c: (self.tbl.item(r, c).text().strip() if self.tbl.item(r, c) else "")
            spots.append({"name": cell(0), "distance_mm": cell(1), "bias_kV": cell(2) or 0, "target_cm2": cell(3),
                          "spot_mm": cell(4) or None, "notes": cell(5), "species": cell(6),
                          "mass_amu": cell(7) or None, "atoms_per_ion": cell(8) or None, "beam_keV": cell(9) or None,
                          "expected_nA": cell(10) or None})
        edge = self.ed_edge.text().strip()
        return {"name": self.ed_name.text().strip(), "species": self.ed_species.text().strip(),
                "mass_amu": self.sp_mass.value(), "atoms_per_ion": self.sp_atoms.value(),
                "charge_per_ion": self.sp_charge.value(), "aperture_mm": self.sp_aperture.value(),
                "shape": self.cb_shape.currentText(), "beam_energy_keV": self.sp_energy.value(),
                "area_basis": self.cb_basis.currentData(), "count_by": self.cb_count.currentData(),
                "edge_caliper_mm": edge or None,
                "caliper_inwards": 1 if self.cb_inwards.isChecked() else -1,
                "park_amu": self.sp_park.value() if self.cb_park.isChecked() else None,
                "mass_offset_A": self.sp_offset.value(), "drift_pct": self.sp_drift.value(),
                "recal_min": self.sp_recal.value(), "closing_check": self.cb_closing.isChecked(),
                "dark_s": self.sp_dark.value(), "sample_w_mm": self.sp_w.value(), "sample_h_mm": self.sp_h.value(),
                "beam_x_mm": None if self.sp_bx.value() < 0 else self.sp_bx.value(),
                "reach_mm": None if self.sp_reach.value() < 0.5 else self.sp_reach.value(), "spots": spots}

    # ------------------------------------------------------------------ the spots
    def add_row(self, s=None):
        if s is None or isinstance(s, bool):
            n = self.tbl.rowCount()
            last = self.plan()["spots"][-1] if n else {}
            try:
                d = max(0.0, float(last.get("distance_mm")) - 2.5)
            except (TypeError, ValueError):
                d = 9.0
            s = {"name": f"A{n + 1}", "distance_mm": d, "bias_kV": last.get("bias_kV", 30.0),
                 "target_cm2": last.get("target_cm2") or 1e17}
        self._filling, was = True, self._filling
        r = self.tbl.rowCount()
        self.tbl.insertRow(r)
        self.tbl.setItem(r, 0, QTableWidgetItem(str(s.get("name") or "")))
        for c, key in ((1, "distance_mm"), (2, "bias_kV"), (3, "target_cm2"), (4, "spot_mm")):
            self.tbl.setItem(r, c, QTableWidgetItem(_fmt(s.get(key))))
        notes = QTableWidgetItem(str(s.get("notes") or ""))
        notes.setToolTip(notes.text())
        self.tbl.setItem(r, 5, notes)
        self.tbl.setItem(r, 6, QTableWidgetItem(str(s.get("species") or "")))
        for c, key in ((7, "mass_amu"), (8, "atoms_per_ion"), (9, "beam_keV"), (10, "expected_nA")):
            self.tbl.setItem(r, c, QTableWidgetItem(_fmt(s.get(key))))
        for c in range(self.FIRST_WORKED, len(self.COLS)):
            self.tbl.setItem(r, c, _num_item(None, editable=False))
        self._filling = was
        self.recompute()

    def remove_row(self):
        r = self.tbl.currentRow()
        if r >= 0:
            self.tbl.removeRow(r)
            self.recompute()

    def move(self, step):
        r = self.tbl.currentRow()
        spots = self.plan()["spots"]
        if r < 0 or not 0 <= r + step < len(spots):
            return
        spots[r], spots[r + step] = spots[r + step], spots[r]
        p = self.plan()
        p["spots"] = spots
        self.set_plan(p)
        self.tbl.setCurrentCell(r + step, 0)

    def fill(self):
        dlg = LadderDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            new = dlg.spots()
        except PlanError as e:
            QMessageBox.warning(self, "Fill the spots", str(e))
            return
        p = self.plan()
        p["spots"] = new if dlg.cb_replace.isChecked() else p["spots"] + new
        self.set_plan(p)

    def shift(self):
        """Every spot still to do moved by the same distance (the reachable part of the sample isn't where planned)."""
        from PyQt6.QtWidgets import QInputDialog
        mm, ok = QInputDialog.getDouble(self, "Shift the spots", "Move every spot still to do up the sample by (mm; "
                                        "negative: down)", 0.0, -100.0, 100.0, 2)
        if not ok or not mm:
            return
        p = self.plan()
        for s in p["spots"]:
            if self.status.get(s["name"], "pending") in ("pending", "new", ""):
                try:
                    s["distance_mm"] = round(float(s["distance_mm"]) + mm, 3)
                except (TypeError, ValueError):
                    pass
        self.set_plan(p)

    def recompute(self):
        """The worked-out columns (caliper, energy, the model's spot) and the plan's warnings."""
        if self._filling:
            return
        self._filling = True
        try:
            try:
                edge = float(self.ed_edge.text()) if self.ed_edge.text().strip() else None
            except ValueError:
                edge = None
            inwards = 1 if self.cb_inwards.isChecked() else -1
            ap, charge = self.sp_aperture.value(), self.sp_charge.value()
            total, unknown = 0.0, 0
            for r in range(self.tbl.rowCount()):
                cell = lambda c: (self.tbl.item(r, c).text().strip() if self.tbl.item(r, c) else "")
                secs = None
                try:
                    d, bias = float(cell(1)), float(cell(2) or 0)
                    given = float(cell(4)) if cell(4) else None
                    e0 = float(cell(9)) if cell(9) else self.sp_energy.value()
                    m = given / ap if given else magnification(bias, e0, charge)
                    values = ["" if edge is None else f"{edge + inwards * d:.2f}", f"{e0 + charge * bias:.1f}",
                              f"{ap * m:.3f}"]
                    try:
                        nA = float(cell(10)) if cell(10) else None
                        atoms = int(float(cell(8))) if cell(8) else self.sp_atoms.value()
                        mc = m if (given or self.cb_basis.currentData() == "model") else 1.0
                        d_cm = ap * mc / 10.0
                        area = d_cm * d_cm if self.cb_shape.currentText() == "square" else math.pi * d_cm * d_cm / 4
                        if nA and nA > 0 and atoms > 0:
                            secs = float(cell(3)) * area * charge * E_CHARGE / (atoms * nA * 1e-9)
                    except (TypeError, ValueError, ZeroDivisionError):
                        secs = None
                    values.append("" if secs is None else fmt_hm(secs))
                except (TypeError, ValueError):
                    values = ["", "", "", ""]
                status = self.status.get(cell(0), "") or "new"
                if status in ("pending", "new", "active", ""):
                    if secs is None:
                        unknown += 1
                    else:
                        total += secs
                values.append("under way" if status == "active" else status)
                for c, v in zip(range(self.FIRST_WORKED, self.FIRST_WORKED + 5), values):
                    self.tbl.setItem(r, c, _num_item(None, editable=False))
                    self.tbl.item(r, c).setText(v)
            self.lbl_time.setText(f"Beam time of the spots to do, at the currents expected: ≈ {fmt_hm(total)}" +
                                  (f" + {unknown} with none expected" if unknown else "") +
                                  " (the stage moves and the tuning on top)" if (total or unknown) else "")
        finally:
            self._filling = False
        try:
            plan, warnings = check_plan(self.plan())
            self.lbl_warn.setText("\n".join(f"⚠ {w}" for w in warnings))
            self.preview.set_view({
                "sample": {"w_mm": plan.sample_w_mm, "h_mm": plan.sample_h_mm, "beam_x_mm": plan.beam_x_mm,
                           "reach_mm": plan.reach_mm},
                "spots": [{"name": sp.name, "distance_mm": sp.distance_mm, "spot_mm": plan.spot_mm(sp),
                           "footprint_mm": plan.footprint_mm(sp), "caliper_mm": plan.caliper(sp),
                           "status": self.status.get(sp.name) or "pending"} for sp in plan.spots],
                "beam_at_mm": None, "stage": "", "spot": "", "parked": False, "edge_mm": plan.edge_caliper_mm,
                "parking": plan.park_amu is not None})
        except PlanError as e:
            self.lbl_warn.setText(f"✗ {e}")

    # ------------------------------------------------------------------ files and sending
    def load(self):
        os.makedirs(PLANS_DIR, exist_ok=True)
        start = SHIPPED_PLANS_DIR if (os.path.isdir(SHIPPED_PLANS_DIR) and not os.listdir(PLANS_DIR)) else PLANS_DIR
        path, _ = QFileDialog.getOpenFileName(self, "Load a plan (the software's own are in config/spot_plans)",
                                              start, "Plans (*.json)")
        if not path:
            return
        try:
            with open(path) as f:
                p = json.load(f)
            check_plan(p)
        except (OSError, ValueError, PlanError) as e:
            QMessageBox.warning(self, "Load a plan", f"{os.path.basename(path)} can't be used: {e}")
            return
        kept = []
        if p.get("edge_caliper_mm") in (None, ""):          # a plan made in advance: the stage's own settings stay
            now = self.plan()
            if now.get("edge_caliper_mm") not in (None, ""):
                p["edge_caliper_mm"] = now["edge_caliper_mm"]
                kept.append(f"this sample's edge reference (caliper {now['edge_caliper_mm']} mm)")
            p["caliper_inwards"], p["mass_offset_A"] = now["caliper_inwards"], now["mass_offset_A"]
            kept.append("the caliper's direction and the mass calibration's offset")
        self.set_plan(p)
        self.lbl_loaded.setText(f"Loaded {os.path.basename(path)}" + (": kept " + " and ".join(kept) if kept else ""))
        self.lbl_loaded.setVisible(True)

    def save_as(self):
        os.makedirs(PLANS_DIR, exist_ok=True)
        name = "".join(c if c.isalnum() or c in "-_ " else "_" for c in self.ed_name.text().strip()) or "plan"
        path, _ = QFileDialog.getSaveFileName(self, "Save the plan", os.path.join(PLANS_DIR, f"{name}.json"),
                                              "Plans (*.json)")
        if not path:
            return
        try:
            with open(path, "w") as f:
                json.dump(self.plan(), f, indent=1)
        except OSError as e:
            QMessageBox.warning(self, "Save the plan", f"Couldn't save it: {e}")

    def send(self):
        p = self.plan()
        try:
            check_plan(p)
        except PlanError as e:
            QMessageBox.warning(self, "Spot plan", f"The plan can't be used yet: {e}.")
            return
        if self.cb_reset.isChecked():
            if QMessageBox.question(self, "Spot plan", "Reset the progress: every spot marked to do again? (The "
                                    "fluence log keeps the doses done.)") != QMessageBox.StandardButton.Yes:
                return
            p["reset_progress"] = True
        self.result_plan = p
        self.accept()


class ResistorDialog(QDialog):
    """Another resistor across the stage meter, for another current range: the meter shows 199.9 mV at most, so
    the full scale is 199.9 mV / R and the step 0.1 mV / R. The meter's offset and polarity are kept."""

    PRESETS = (51e3, 100e3, 249e3, 509e3, 1e6, 2.2e6, 5.1e6, 10e6)

    def __init__(self, panel, data):
        super().__init__(panel)
        self.panel = panel
        self.setWindowTitle("Stage meter resistor")
        self.r_now = float(data.get("ion_beam.endstation.stage_meter.cal_r_shunt_ohm") or 509e3)
        fs_now = data.get("ion_beam.endstation.stage_meter.full_scale_current")
        self.fs_volts = fs_now * self.r_now if fs_now else 0.1999      # (199.9 mV on the 3 1/2 digit display)
        lay = QVBoxLayout(self)
        intro = QLabel(f"Now {self.r_now / 1e3:.3f} kΩ: full scale {self._fs(self.r_now)}. Fit another resistor for "
                       f"another current range and set its value here (measured, if you can).")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        form = QFormLayout()
        self.cb = QComboBox()
        self.cb.addItem("Type a value", None)
        for r in self.PRESETS:
            self.cb.addItem(f"{r / 1e3:g} kΩ: full scale {self._fs(r)}", r)
        self.cb.currentIndexChanged.connect(self._preset)
        self.sp = QDoubleSpinBox()
        self.sp.setRange(1.0, 1e7)
        self.sp.setDecimals(3)
        self.sp.setSuffix(" kΩ")
        self.sp.setValue(self.r_now / 1e3)
        self.sp.valueChanged.connect(lambda _: self._show())
        form.addRow("Preset", self.cb)
        form.addRow("Resistor", self.sp)
        lay.addLayout(form)
        self.lbl = QLabel("")
        self.lbl.setWordWrap(True)
        lay.addWidget(self.lbl)
        note = QLabel("Change the capacitor across it too, to keep R × C at 0.3 to 0.5 s (less: the supply's ripple on "
                      "the display; more: the display lags the beam). The meter's offset and polarity are kept; "
                      "calibrate against the 6221 when you can. Not while a dose is being recorded.")
        note.setWordWrap(True)
        set_role(note, "caption")
        lay.addWidget(note)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self.save)
        box.rejected.connect(self.reject)
        lay.addWidget(box)
        self._show()

    def _fs(self, r) -> str:
        a = self.fs_volts / r
        return f"{a * 1e6:.3g} µA" if a >= 1e-6 else f"{a * 1e9:.3g} nA"

    def _preset(self, _):
        r = self.cb.currentData()
        if r:
            self.sp.setValue(r / 1e3)

    def _show(self):
        r = self.sp.value() * 1e3
        step = 1e-4 / r
        self.lbl.setText(f"Full scale {self._fs(r)}, in steps of {step * 1e9:.3g} nA "
                         f"({'the same as now' if abs(r - self.r_now) < 0.5 else f'{self.r_now / r:.3g} × the current range now'}).")

    def save(self):
        self.panel.send("ion_beam.endstation.stage_meter.cmd_resistor", self.sp.value() * 1e3)
        self.accept()
