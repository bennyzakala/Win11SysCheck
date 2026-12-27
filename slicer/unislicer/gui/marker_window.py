"""The window of UniSlicer Marker (see unislicer.marker): the plates that ended, and one plate from above with its models;
a click on a model that failed asks what happened, one button says the rest are good. Large buttons: a touch screen by the
printers is enough. Nothing here is sent to a printer."""
from __future__ import annotations

import datetime as _dt
import json
import os
import queue
import sys
import threading
import time

import numpy as np
from PySide6.QtCore import QObject, QPointF, QRectF, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QMenu,
                               QPushButton, QScrollArea, QStackedWidget, QToolTip, QVBoxLayout, QWidget)

from .. import agent, history, marker, profiles, sent_plates
from . import i18n, theme
from .history_dialog import _hm, _iso, folder_of
from .i18n import is_rtl, tr
from .printer_images import pixmap
from .results_dialog import REASONS

LOOK_S = 60                  # the log and the printers' cards are read this often
RED, GREEN, WARN, SOFT = "#ff4d6d", "#1f9d5c", "#ffb020", "#c9c2ff"
PRIMARY = "background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #35c8ff,stop:.5 #9a55ff,stop:1 #ff3fa8);color:white;border:none;"
PLAIN = "background:#211a52;color:white;border:1px solid #4a3fa0;"
BAD = "background:#3a1030;color:#ffb3c1;border:1px solid #ff4d6d;"
PANEL = "background:#120e33;border:1px solid #342b78;border-radius:16px;"


def store() -> QSettings:
    return QSettings(QSettings.defaultFormat(), QSettings.UserScope, "UniSlicer", "UniSlicerMarker")


def _label(text: str, px: int = 15, colour: str = "#ffffff", bold: bool = False, align=None) -> QLabel:
    w = QLabel(text)
    w.setStyleSheet(f"color:{colour};font-size:{px}px;font-weight:{700 if bold else 400};background:transparent;border:none;")
    if align is not None:
        w.setAlignment(align)
    return w


def _button(text: str, css: str = PLAIN, height: int = 52, px: int = 17) -> QPushButton:
    b = QPushButton(text)
    b.setMinimumHeight(height)
    b.setCursor(Qt.PointingHandCursor)
    b.setStyleSheet(f"QPushButton{{font-size:{px}px;font-weight:700;padding:4px 20px;border-radius:14px;{css}}}"
                    "QPushButton:disabled{color:#6d649e;}")
    return b


def _panel(css: str = PANEL) -> QFrame:
    f = QFrame()
    f.setObjectName("MarkerPanel")
    f.setStyleSheet("#MarkerPanel{" + css + "}")
    return f


def _clock(t: float | None) -> str:
    if not t:
        return ""
    d = _dt.datetime.fromtimestamp(t)
    return d.strftime("%H:%M" if d.date() == _dt.date.today() else "%d.%m %H:%M")


def _when(p: marker.Plate) -> str:
    if p.kind == marker.ENDED and p.ended:
        ago = int((time.time() - p.ended) / 60)
        return tr("mk_ended_ago").format(max(ago, 1)) if ago < 60 else tr("mk_ended_at").format(_clock(p.ended))
    return tr("mk_sent_at").format(_clock(marker._time(p.job.get("at"))))


def _count(p: marker.Plate) -> str:
    return tr("mk_count").format(len(p.jobs), p.models)


def _what(name: str) -> str:
    key, rest = marker.model_name(name)
    return " ".join(x for x in (tr(key) if key else "", rest) if x)


def _image(pic, colour: str = "") -> QImage:
    if colour:
        c = QColor(colour)
        pic = pic.copy()
        for i, v in enumerate((c.red(), c.green(), c.blue())):
            pic[..., i] = (pic[..., i] * (1.15 * v / 255.0)).clip(0, 255)
    h, w = pic.shape[:2]
    return QImage(pic.tobytes(), w, h, 4 * w, QImage.Format_RGBA8888).copy()


class Reader(QObject):
    """Reads the log and the plates on a thread: they are on the lab's server. What is asked last is read first."""
    listed = Signal(object, bool)           # the plates, whether the log folder can be reached
    read = Signal(str)                      # a plate's models are in ``models``

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.store, self.models = settings, {}
        self.folder, self.agent_file, self.since = "", "", ""
        self._todo = queue.PriorityQueue()
        self._n = 0
        self.look()
        self._thread = threading.Thread(target=self._work, name="marker-reader", daemon=True)
        self._thread.start()

    def _ask(self, rank: int, what) -> None:
        self._n += 1
        self._todo.put((rank, -self._n, what))

    def look(self) -> None:
        self.folder = folder_of(self.store)
        self.agent_file = agent.file_from_status_root(str(self.store.value("zoe_status", "") or ""))
        self.since = str(self.store.value("since", "") or "")
        self._ask(0, None)

    def want(self, plate: marker.Plate, now: bool = False) -> None:
        if plate.id not in self.models:
            self._ask(1 if now else 2, plate)

    def stop(self) -> None:
        self._ask(-1, "stop")
        self._thread.join(5)

    def _work(self) -> None:
        while True:
            _, _, what = self._todo.get()
            try:
                if what == "stop":
                    return
                if what is None:
                    there = os.path.isdir(self.folder)
                    if there:
                        history.flush(self.folder)
                    got = marker.plates(history.read_all(self.folder), agent.read_cards(self.agent_file), self.since) if there else []
                    self.listed.emit(got, there)
                elif what.id not in self.models:
                    try:
                        self.models[what.id] = marker.read_plate(sent_plates.root(self.folder), what)
                    except Exception:                    # a damaged file: by name then
                        self.models[what.id] = marker.read_plate("", marker.Plate("", what.jobs, what.kind))
                    self.read.emit(what.id)
            except RuntimeError:                         # the window closed
                return
            except Exception as exc:
                print("marker:", exc, file=sys.stderr)


def _middle(pic) -> tuple[float, float]:
    """Where a model's label goes, as parts of its box: on the model itself, as near the middle of the box as it gets.
    The middle of an arched bridge is empty, or another case's crown stands there (seen on a real plate, 27.12)."""
    h, w = pic.shape[:2]
    c = max(1, min(h, w) // 24)
    full = pic[:h // c * c, :w // c * c, 3].reshape(h // c, c, w // c, c).min(axis=(1, 3)) > 200
    y, x = np.nonzero(full)
    if not len(x):
        return 0.5, 0.5
    x, y = (x + 0.5) * c, (y + 0.5) * c
    k = int(np.argmin((x - w / 2) ** 2 + (y - h / 2) ** 2))
    if (x[k] - w / 2) ** 2 + (y[k] - h / 2) ** 2 < (2 * c) ** 2:
        return 0.5, 0.5
    # further in, to the middle of the model's own width there
    dx, dy = x[k] - w / 2, y[k] - h / 2
    n = max(abs(dx), abs(dy))
    steps = 0
    while True:
        px, py = x[k] + dx / n * (steps + 1), y[k] + dy / n * (steps + 1)
        if not (0 <= px < w and 0 <= py < h) or pic[int(py), int(px), 3] < 200:
            break
        steps += 1
    return float((x[k] + dx / n * steps / 2) / w), float((y[k] + dy / n * steps / 2) / h)


class PlateView(QWidget):
    """A plate from above. ``labels``: the case and model written on each, and a click on one is said."""
    clicked = Signal(int)

    def __init__(self, labels: bool = True, parent=None):
        super().__init__(parent)
        self.labels, self.models, self.size_mm, self.turned = labels, [], (200.0, 125.0), False
        self.bad, self.good, self.hover = set(), set(), -1
        self._pics, self._note = {}, tr("mk_loading")
        self.setMinimumSize(160, 110)
        self.setMouseTracking(labels)

    def show_models(self, job: dict, models: list) -> None:
        self.models, self._pics, self._note = models, {}, ""
        self.size_mm = marker.bed(job, [(m["lo"], m["hi"]) for m in models])
        self.update()

    def _frame(self) -> tuple[QRectF, float]:
        w, d = self.size_mm
        foot = 30 if self.labels else 0
        s = max(0.1, min((self.width() - 12) / w, (self.height() - 12 - foot) / d))
        return QRectF((self.width() - w * s) / 2, (self.height() - foot - d * s) / 2 + (foot if self.turned else 0), w * s, d * s), s

    def rect_of(self, i: int) -> QRectF:
        """Where a model is on the widget."""
        r, s = self._frame()
        m = self.models[i]
        x0, y0, x1, y1 = *m["lo"], *m["hi"]
        if self.turned:                                  # the plate held the other way round
            x0, y0, x1, y1 = self.size_mm[0] - x1, self.size_mm[1] - y1, self.size_mm[0] - x0, self.size_mm[1] - y0
        return QRectF(r.x() + x0 * s, r.bottom() - y1 * s, (x1 - x0) * s, (y1 - y0) * s)

    def _pic(self, i: int) -> QImage | None:
        pic = self.models[i]["pic"]
        key = (i, i in self.bad, self.turned)
        if pic is not None and key not in self._pics:
            self._pics[key] = _image(pic[::-1, ::-1] if self.turned else pic, RED if i in self.bad else "")
        return self._pics.get(key)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r, s = self._frame()
        p.setPen(QPen(QColor(theme.ACCENT), 2))
        p.setBrush(QColor(20, 16, 56))
        p.drawRoundedRect(r, 10, 10)
        p.setPen(QPen(QColor(255, 255, 255, 16), 1))
        for k in range(1, int(self.size_mm[0] / 20) + 1):
            p.drawLine(QPointF(r.x() + k * 20 * s, r.top()), QPointF(r.x() + k * 20 * s, r.bottom()))
        for k in range(1, int(self.size_mm[1] / 20) + 1):
            p.drawLine(QPointF(r.left(), r.bottom() - k * 20 * s), QPointF(r.right(), r.bottom() - k * 20 * s))
        if self._note:
            p.setPen(QColor(SOFT))
            p.drawText(r, Qt.AlignCenter, self._note)
        for i in range(len(self.models)):
            box, pic = self.rect_of(i), self._pic(i)
            if pic is not None:
                p.drawImage(box, pic)
            else:                                        # its shape was not kept: a box with its name
                p.setPen(QPen(QColor(RED if i in self.bad else "#4a3fa0"), 1.5))
                p.setBrush(QColor(60, 6, 22) if i in self.bad else QColor(33, 26, 82))
                p.drawRoundedRect(box, 10, 10)
            if i == self.hover:
                p.setPen(QPen(QColor("#ffffff"), 1.5, Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(box.adjusted(-2, -2, 2, 2), 8, 8)
        if self.labels:
            taken = []
            for i in sorted(range(len(self.models)), key=lambda k: -self.rect_of(k).height()):
                self._write(p, r, i, taken)
            f = QFont(self.font())
            f.setPixelSize(15)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor(theme.ACCENT))
            p.drawText(QRectF(r.x(), r.top() - 28 if self.turned else r.bottom() + 3, r.width(), 25), Qt.AlignCenter, tr("mk_front"))

    def _write(self, p: QPainter, plate: QRectF, i: int, taken: list) -> None:
        m, box = self.models[i], self.rect_of(i)
        case = m["job"].get("case") or m["job"].get("file", "")[:18]
        what = "✗ " + tr("hist_failed") if i in self.bad else ("✓ " if i in self.good else "") + _what(m["name"])
        large = box.height() > 90 and box.width() > 90
        lines = [_iso(case), _iso(what)] if large else [_iso(f"{case[-4:]} · {what}")]       # a die or a crown: the end of the number
        f = QFont(self.font())
        f.setPixelSize(15 if large else 12)
        f.setBold(True)
        p.setFont(f)
        w = max(p.fontMetrics().horizontalAdvance(x) for x in lines) + 18
        h = 42 if large else 20
        if large and m["pic"] is not None:
            if "middle" not in m:
                m["middle"] = _middle(m["pic"])
            fx, fy = m["middle"]
            if self.turned:
                fx, fy = 1 - fx, 1 - fy
            mid = QPointF(box.x() + fx * box.width(), box.y() + fy * box.height())
        else:
            mid = box.center()
        at = QRectF(mid.x() - w / 2, mid.y() - h / 2 if large or m["pic"] is None else box.bottom() + 3, w, h)
        at.moveLeft(max(plate.left() + 3, min(at.left(), plate.right() - w - 3)))
        for k in (0, 1, -1, 2, -2, 3, -3):               # never on another label
            to = at.translated(0, k * (h + 2))
            if plate.contains(to) and not any(to.intersects(t) for t in taken):
                at = to
                break
        taken.append(QRectF(at))
        bad = i in self.bad
        p.setPen(QPen(QColor(RED if bad else GREEN if i in self.good else "#8a7bff"), 1.5))
        p.setBrush(QColor(60, 6, 22, 235) if bad else QColor(14, 10, 40, 225))
        p.drawRoundedRect(at, 8, 8)
        p.setPen(QColor("#ffffff"))
        if large:
            p.drawText(at.adjusted(0, 3, 0, -20), Qt.AlignCenter, lines[0])
            f.setPixelSize(12)
            f.setBold(False)
            p.setFont(f)
            p.setPen(QColor("#ffb3c1" if bad else SOFT))
            p.drawText(at.adjusted(0, 21, 0, -3), Qt.AlignCenter, lines[1])
        else:
            p.drawText(at, Qt.AlignCenter, lines[0])

    def model_at(self, pos) -> int:
        """The model under the finger: the one whose shape is there, else the smallest box around the place."""
        boxes = [(i, self.rect_of(i)) for i in range(len(self.models))]
        here = sorted((b.width() * b.height(), i, b) for i, b in boxes if b.adjusted(-4, -4, 4, 4).contains(pos))
        for _, i, b in here:
            img = self._pic(i)
            if img is None or not b.contains(pos):
                continue
            x, y = (pos.x() - b.x()) / b.width() * img.width(), (pos.y() - b.y()) / b.height() * img.height()
            if img.pixelColor(min(int(x), img.width() - 1), min(int(y), img.height() - 1)).alpha() > 0:
                return i
        return here[0][1] if here else -1

    def mouseMoveEvent(self, e):
        if self.labels:
            i = self.model_at(e.position())
            if i != self.hover:
                self.hover = i
                self.setCursor(Qt.PointingHandCursor if i >= 0 else Qt.ArrowCursor)
                QToolTip.showText(e.globalPosition().toPoint(), self.models[i]["name"] if i >= 0 else "", self)
                self.update()

    def leaveEvent(self, _e):
        self.hover = -1
        self.update()

    def mousePressEvent(self, e):
        if self.labels and e.button() == Qt.LeftButton:
            i = self.model_at(e.position())
            if i >= 0:
                self.clicked.emit(i)
        else:
            e.ignore()


class MarkerWindow(QWidget):
    languageChosen = Signal(str)

    def __init__(self, settings=None, parent=None):
        super().__init__(parent)
        self.store = settings or store()
        self._first_run()
        self.setObjectName("Marker")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("#Marker{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #0b0822,stop:1 #2a1255);}")
        self.setWindowTitle("UniSlicer Marker")
        self.resize(1280, 800)
        self.plates, self.plate, self.popup, self._shown = [], None, None, None
        try:                                             # what was marked on a plate not finished yet
            self.drafts = json.loads(str(self.store.value("drafts", "{}") or "{}"))
        except ValueError:
            self.drafts = {}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.pages = QStackedWidget()
        lay.addWidget(self.pages)
        self._build_home()
        self._build_plate()
        self.reader = Reader(self.store, self)
        self.reader.listed.connect(self._listed)
        self.reader.read.connect(self._read)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.reader.look)
        self.timer.start(LOOK_S * 1000)

    def _first_run(self) -> None:
        """The lab's shared log by itself; and only plates from the last day on: older ones were taken off long ago."""
        if not self.store.value("history_dir", ""):
            self.store.setValue("history_dir", marker.DEFAULT_LOG)
        if not self.store.value("since", ""):
            self.store.setValue("since", (_dt.datetime.now() - _dt.timedelta(days=1)).isoformat(timespec="seconds"))
        self.store.setValue("zoe_status", os.path.join(os.path.dirname(os.path.normpath(folder_of(self.store))), "status"))

    # ------------------------------------------------------------------ the plates
    def _build_home(self) -> None:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(26, 20, 26, 20)
        v.setSpacing(14)
        h = QHBoxLayout()
        h.addWidget(_label(tr("mk_title"), 28, bold=True))
        h.addSpacing(12)
        self.count = _label("", 17, "#ff7ac6", True)
        h.addWidget(self.count)
        h.addStretch(1)
        self.said = _label("", 15, "#9d93d8")
        h.addWidget(self.said)
        self.update_btn = _button(tr("mk_update"), PRIMARY, 40, 14)
        self.update_btn.hide()
        h.addWidget(self.update_btn)
        self.gear = _button("⚙", PLAIN, 40)
        self.gear.setToolTip(tr("mk_settings"))
        self.gear.clicked.connect(self._settings)
        h.addWidget(self.gear)
        v.addLayout(h)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.NoFrame)
        self.area.setStyleSheet("QScrollArea,QScrollArea>QWidget>QWidget{background:transparent;}")
        v.addWidget(self.area, 1)
        foot = QHBoxLayout()
        foot.setSpacing(16)
        self.lists = {}
        for kind, title in ((marker.SENT, "mk_printing"), (marker.FILE, "mk_files")):
            box = _panel()
            box.setFixedHeight(164)
            b = QVBoxLayout(box)
            b.setContentsMargins(16, 10, 10, 10)
            b.addWidget(_label(tr(title), 16, bold=True))
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setFrameShape(QFrame.NoFrame)
            area.setStyleSheet("QScrollArea,QScrollArea>QWidget>QWidget{background:transparent;}")
            b.addWidget(area, 1)
            foot.addWidget(box, 1)
            self.lists[kind] = area
        v.addLayout(foot)
        self.pages.addWidget(page)

    def _listed(self, plates: list, there: bool) -> None:
        if not there:
            self.said.setText(tr("mk_offline").format(_iso(self.reader.folder)))
            self.said.setStyleSheet(self.said.styleSheet().replace("#9d93d8", WARN))
            return
        self.said.setStyleSheet(self.said.styleSheet().replace(WARN, "#9d93d8"))
        self.said.setText(tr("mk_updated").format(_dt.datetime.now().strftime("%H:%M")))
        self.plates = plates
        ids = {p.id for p in plates}
        for gone in [k for k in self.reader.models if k not in ids and (self.plate is None or k != self.plate.id)]:
            self.reader.models.pop(gone, None)
        if any(k not in ids for k in self.drafts) and (self.plate is None or self.plate.id in ids):
            self.drafts = {k: v for k, v in self.drafts.items() if k in ids}
            self._keep_drafts()
        self._fill()
        for p in plates:
            if p.kind == marker.ENDED:
                self.reader.want(p)

    def _fill(self) -> None:
        ended = [p for p in self.plates if p.kind == marker.ENDED]
        self.count.setText(tr("mk_waiting").format(len(ended)) if ended else "")
        rows = [(p.id, p.kind, p.how, _when(p), len(self.drafts.get(p.id, {})),
                 int(getattr(p.card, "remaining_s", None) or 0) // 60) for p in self.plates]
        if rows == self._shown:
            return
        self._shown = rows
        body = QWidget()
        g = QGridLayout(body)
        g.setContentsMargins(0, 0, 0, 0)
        g.setSpacing(16)
        self.cards = {}
        for i, p in enumerate(ended):
            g.addWidget(self._card(p), i // 3, i % 3)
        for c in range(3):
            g.setColumnStretch(c, 1)
        if not ended:
            g.addWidget(_label(tr("mk_none"), 22, SOFT, align=Qt.AlignCenter), 0, 0, 1, 3)
        at = self.area.verticalScrollBar().value()
        theme.replace_scroll_widget(self.area, body)
        self.area.verticalScrollBar().setValue(at)
        for kind, area in self.lists.items():
            body = QWidget()
            v = QVBoxLayout(body)
            v.setContentsMargins(0, 0, 6, 0)
            v.setSpacing(4)
            mine = [p for p in self.plates if p.kind == kind]
            for p in mine:
                v.addLayout(self._line(p))
            if not mine:
                v.addWidget(_label(tr("mk_empty"), 15, "#9d93d8"))
            v.addStretch(1)
            theme.replace_scroll_widget(area, body)

    def _card(self, p: marker.Plate) -> QFrame:
        warn = {"short": tr("mk_short"), "failed": tr("mk_stopped")}.get(p.how, "")
        f = _panel(f"background:#17123f;border:1px solid {WARN if warn else '#4a3fa0'};border-radius:18px;")
        f.setMinimumHeight(430)
        v = QVBoxLayout(f)
        v.setContentsMargins(16, 14, 16, 16)
        v.setSpacing(8)
        top = QHBoxLayout()
        pid, prof = marker.printer_of(p.job)
        if prof:
            pic = QLabel()
            pic.setPixmap(pixmap(pid, prof, 74))
            pic.setStyleSheet("background:transparent;")
            top.addWidget(pic)
        names = QVBoxLayout()
        names.addWidget(_label(_iso(p.job.get("printer", "")), 19, bold=True))
        names.addWidget(_label(_when(p), 14, SOFT))
        top.addLayout(names, 1)
        v.addLayout(top)
        view = PlateView(labels=False)
        if p.id in self.reader.models:
            view.show_models(p.job, self.reader.models[p.id])
        self.cards[p.id] = view
        v.addWidget(view, 1)
        v.addWidget(_label(_count(p), 16, align=Qt.AlignCenter))
        n = len(self.drafts.get(p.id, {}))
        v.addWidget(_label(tr("mk_status").format(n, p.models - n) if n else warn or " ", 14, RED if n else WARN, True, Qt.AlignCenter))
        b = _button(tr("mk_mark"), PRIMARY, 56)
        b.clicked.connect(lambda: self.open_plate(p))
        v.addWidget(b)
        return f

    def _line(self, p: marker.Plate) -> QHBoxLayout:
        h = QHBoxLayout()
        name = _iso(p.job.get("printer", "")) if p.kind == marker.SENT else ""
        h.addWidget(_label(" · ".join(x for x in (name, _when(p), _count(p)) if x), 14))
        h.addStretch(1)
        left = getattr(p.card, "remaining_s", None)
        if left:
            h.addWidget(_label(tr("mk_left").format(_hm(left / 60)), 15, "#35c8ff", True))
        b = _button(tr("mk_file_mark" if p.kind == marker.FILE else "mk_mark"), PLAIN, 32, 14)
        b.clicked.connect(lambda: self.open_plate(p))
        h.addWidget(b)
        return h

    # ------------------------------------------------------------------ one plate
    def _build_plate(self) -> None:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(26, 16, 26, 18)
        v.setSpacing(10)
        h = QHBoxLayout()
        back = _button(("→  " if is_rtl() else "←  ") + tr("mk_back"), PLAIN, 44)
        back.clicked.connect(self.go_home)
        h.addWidget(back)
        h.addSpacing(10)
        self.p_pic = QLabel()
        self.p_pic.setStyleSheet("background:transparent;")
        h.addWidget(self.p_pic)
        names = QVBoxLayout()
        names.setSpacing(0)
        self.p_name, self.p_sub = _label("", 21, bold=True), _label("", 14, SOFT)
        names.addWidget(self.p_name)
        names.addWidget(self.p_sub)
        h.addLayout(names)
        h.addStretch(1)
        turn = _button("⟳  " + tr("mk_turn"), PLAIN, 44)
        turn.clicked.connect(self._turn)
        h.addWidget(turn)
        h.addSpacing(14)
        h.addWidget(_label(tr("mk_hint"), 18, "#ff7ac6", True))
        v.addLayout(h)
        self.p_note = _label("", 15, WARN)
        self.p_note.setWordWrap(True)
        v.addWidget(self.p_note)
        self.view = PlateView()
        self.view.clicked.connect(self.ask)
        v.addWidget(self.view, 1)
        r = QHBoxLayout()
        r.setSpacing(14)
        self.p_status = _label("", 17, "#ffb3c1", True)
        r.addWidget(self.p_status)
        r.addStretch(1)
        self.bad_btn = _button(tr("mk_all_bad") + "…", BAD, 60)
        self.bad_btn.clicked.connect(lambda: self.ask(None))
        r.addWidget(self.bad_btn)
        self.good_btn = _button("", f"background:{GREEN};color:white;border:none;", 60, 20)
        self.good_btn.clicked.connect(self.finish)
        r.addWidget(self.good_btn)
        v.addLayout(r)
        self.pages.addWidget(page)

    def open_plate(self, p: marker.Plate) -> None:
        self.plate = p
        pid, prof = marker.printer_of(p.job)
        self.p_pic.setVisible(bool(prof))
        if prof:
            self.p_pic.setPixmap(pixmap(pid, prof, 54))
        self.p_name.setText(_iso(p.job.get("printer", "")))
        self.p_sub.setText(_when(p) + "  ·  " + _count(p))
        self.view.models, self.view._note = [], tr("mk_loading")
        self.view.turned = str(self.store.value(self._turn_key(), "")) == "1"
        self.pages.setCurrentIndex(1)
        if p.id in self.reader.models:
            self._read(p.id)
        else:
            self._show_marks()
            self.reader.want(p, now=True)

    def _read(self, plate: str) -> None:
        models = self.reader.models.get(plate)
        if models is None:
            return
        if plate in getattr(self, "cards", {}):
            self.cards[plate].show_models(models[0]["job"], models)
        if self.plate is not None and self.plate.id == plate:
            self.view.show_models(self.plate.job, models)
            self.p_note.setText(tr("mk_no_shapes") if models and models[0]["pic"] is None else
                                tr("mk_formlabs") if self.plate.job.get("via") == "formlabs" else "")
            self._show_marks()

    @staticmethod
    def _key(m: dict) -> str:
        return f"{m['job'].get('id')}|{m['which']}"

    def _show_marks(self) -> None:
        marks, v = self.drafts.get(self.plate.id, {}), self.view
        before = {i for i, m in enumerate(v.models) if m["job"].get("result") == "failed"
                  and (not m["job"].get("failed_models") or m["which"] in m["job"]["failed_models"])}
        v.bad = {i for i, m in enumerate(v.models) if self._key(m) in marks} | before
        v.good = {i for i, m in enumerate(v.models) if m["job"].get("result")} - v.bad
        v.update()
        left = len(v.models) - len(v.bad) - len(v.good)
        self.p_status.setText(tr("mk_status").format(len(v.bad), left) if v.bad else "")
        self.p_note.setVisible(bool(self.p_note.text()))
        self.good_btn.setText("✓✓  " + tr("mk_rest_good" if v.bad else "mk_all_good"))
        self.good_btn.setEnabled(bool(v.models))
        self.bad_btn.setEnabled(bool(v.models))

    def _turn_key(self) -> str:
        return "turned/" + "".join(ch if ch.isalnum() else "_" for ch in self.plate.job.get("printer", ""))

    def _turn(self) -> None:
        self.view.turned = not self.view.turned
        self.store.setValue(self._turn_key(), "1" if self.view.turned else "0")
        self._close_popup()
        self.view.update()

    def ask(self, i: int | None) -> None:
        """What happened to a model (None = the whole plate); a model marked by mistake is taken back here."""
        self._close_popup()
        m = self.view.models[i] if i is not None else None
        marked = m is not None and self._key(m) in self.drafts.get(self.plate.id, {})
        if m is not None and not marked and i in self.view.bad:
            return                                       # marked before, in the log already
        f = _panel(f"background:#1b1548;border:2px solid {RED};border-radius:18px;")
        f.setParent(self.pages.currentWidget())
        v = QVBoxLayout(f)
        v.setContentsMargins(18, 14, 18, 16)
        v.setSpacing(8)
        title = tr("mk_all_bad") if m is None else \
            f"{_iso(m['job'].get('case') or m['job'].get('file', ''))} · {_what(m['name'])}"
        v.addWidget(_label(title, 18, bold=True))
        if marked:
            b = _button(tr("mk_not_failed"), f"background:{GREEN};color:white;border:none;", 46)
            b.clicked.connect(lambda: self._mark(i, None))
            v.addWidget(b)
        v.addWidget(_label(tr("mk_what"), 15, SOFT))
        for key in REASONS:
            if i is not None and key == "res_r_stopped":
                continue                                 # a print that stopped is the whole plate's
            b = _button(tr(key), PLAIN, 46)
            b.clicked.connect(lambda _=False, k=key: self._mark(i, tr(k)))
            v.addWidget(b)
        b = _button(tr("res_r_other") + "…", PLAIN, 46)
        b.clicked.connect(lambda: self._other(i))
        v.addWidget(b)
        b = _button(tr("cancel"), f"background:transparent;color:{SOFT};border:none;", 36)
        b.clicked.connect(self._close_popup)
        v.addWidget(b)
        f.adjustSize()
        page = self.pages.currentWidget()
        w, h = max(300, f.sizeHint().width()), f.sizeHint().height()
        x, y = (page.width() - w) // 2, (page.height() - h) // 2
        if m is not None:                                # beside the model, on the side with more room
            box = self.view.rect_of(i).translated(QPointF(self.view.pos()))
            x = int(box.right() + 12 if page.width() - box.right() > box.left() else box.left() - w - 12)
            y = int(box.center().y() - h / 2)
        low = self.view.geometry().bottom() + 1            # not over the buttons below, when there is room
        f.setGeometry(max(8, min(x, page.width() - w - 8)), max(8, min(y, (low if low - h >= 8 else page.height() - 8) - h)), w, h)
        f.show()
        f.raise_()
        self.popup = f

    def _close_popup(self) -> None:
        if self.popup is not None:
            self.popup.hide()
            self.popup.deleteLater()
            self.popup = None

    def _other(self, i: int | None) -> None:
        note, ok = QInputDialog.getText(self, tr("hist_mark_failed"), tr("mk_what"))
        if ok:
            self._mark(i, note.strip())

    def _mark(self, i: int | None, note: str | None) -> None:
        """Kept here until the plate is finished: nothing is written in the log for a wrong touch."""
        self._close_popup()
        marks = self.drafts.setdefault(self.plate.id, {})
        for m in self.view.models if i is None else [self.view.models[i]]:
            if note is None:
                marks.pop(self._key(m), None)
            elif i is not None or self._key(m) not in marks:
                marks[self._key(m)] = note
        if not marks:
            self.drafts.pop(self.plate.id)
        self._keep_drafts()
        self._show_marks()
        if i is None:
            self.finish()

    def _keep_drafts(self) -> None:
        self.store.setValue("drafts", json.dumps(self.drafts, ensure_ascii=False))

    def finish(self) -> None:
        """The models marked failed, all the rest good: in the shared log, and the plate leaves the list."""
        failed = {}
        for key, note in self.drafts.get(self.plate.id, {}).items():
            job, which = key.rsplit("|", 1)
            failed[(job, int(which))] = note
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            marker.finish(self.store, self.plate, failed)
        finally:
            QApplication.restoreOverrideCursor()
        self.drafts.pop(self.plate.id, None)
        self._keep_drafts()
        self.plates = [p for p in self.plates if p.id != self.plate.id]
        self.go_home()
        self.said.setText(tr("mk_saved"))
        self.reader.look()

    def go_home(self) -> None:
        self._close_popup()
        self.plate = None
        self.pages.setCurrentIndex(0)
        self._fill()

    # ------------------------------------------------------------------ settings, update, closing
    def _settings(self) -> None:
        m = QMenu(self)
        for code in i18n.LANGS:
            a = m.addAction(i18n.NATIVE[code], lambda c=code: self.languageChosen.emit(c))
            a.setCheckable(True)
            a.setChecked(code == i18n.LANG)
        m.addSeparator()
        m.addAction(tr("hist_choose_dir") + "…", self._choose_dir)
        m.exec(self.gear.mapToGlobal(self.gear.rect().bottomLeft()))

    def _choose_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, tr("hist_choose_dir"), folder_of(self.store))
        if d:
            self.store.setValue("history_dir", d)
            self._first_run()
            self.reader.look()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._close_popup()

    def closeEvent(self, e):
        self.timer.stop()
        self.reader.stop()
        super().closeEvent(e)


_MUTEX = None


def _only_one() -> bool:
    """One Marker on a computer; the installer looks for the same name before it replaces the files."""
    global _MUTEX
    if sys.platform != "win32":
        return True
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    _MUTEX = k.CreateMutexW(None, False, "UniSlicerMarkerMutex")
    return ctypes.get_last_error() != 183


def run() -> int:
    smoke = bool(os.environ.get("UNISLICER_SMOKE_TEST"))
    if not smoke and not _only_one():
        return 0
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("UniSlicer Marker")
    settings, state = store(), {}
    theme.set_theme("neon")
    theme.apply(app)
    app.setWindowIcon(theme.app_icon("marker_icon.png"))
    if smoke:
        settings.setValue("history_dir", os.path.join(os.path.expanduser("~"), ".unislicer", "history"))

    def show():
        i18n.set_language(str(settings.value("language", "he")))
        app.setLayoutDirection(Qt.RightToLeft if is_rtl() else Qt.LeftToRight)
        old, w = state.get("window"), MarkerWindow(settings)
        w.languageChosen.connect(language)
        w.update_btn.clicked.connect(lambda: _update(w, state))
        w.update_btn.setVisible(bool(state.get("new")))
        state["window"] = w
        if smoke:
            w.show()
        elif old is not None and not old.isMaximized():
            w.setGeometry(old.geometry())
            w.show()
        else:
            w.showMaximized()
        if old is not None:
            old.close()
            old.deleteLater()

    def language(code):
        settings.setValue("language", code)
        QTimer.singleShot(0, show)
    show()
    if smoke:
        QTimer.singleShot(3000, app.quit)
    else:
        _look_for_update(app, state)
    code = app.exec()
    state["window"].close()
    return code


class _News(QObject):
    found = Signal(object)
    ready = Signal(str)


def _look_for_update(app, state: dict) -> None:
    from .. import updater
    code = marker_code()
    if not code:
        return
    news = state["news"] = _News(app)

    def found(info):
        state["new"] = info
        state["window"].update_btn.show()
    news.found.connect(found)

    def ask():
        try:
            info = updater.latest_marker()
            if updater.newer(info, code):
                news.found.emit(info)
        except Exception:                                # no internet: another day
            pass
    look = lambda: threading.Thread(target=ask, name="marker-update", daemon=True).start()        # noqa: E731
    timer = state["update_timer"] = QTimer(app)
    timer.timeout.connect(look)
    timer.start(6 * 3600 * 1000)
    look()


def marker_code() -> str:
    """What this Marker was built from: only its own files count, so not every new UniSlicer is offered here."""
    try:
        from .. import _build
        return str(getattr(_build, "MARKER", "") or "")
    except ImportError:
        return ""


def _update(w: MarkerWindow, state: dict) -> None:
    """Fetch the installer (checked against its published fingerprint), start it and close."""
    import subprocess
    import tempfile
    from .. import updater
    w.update_btn.setEnabled(False)
    w.update_btn.setText(tr("mk_updating"))
    news = state["news"]

    def ready(path):
        if path:
            try:
                subprocess.Popen([path, "/SILENT", "/SP-", "/NOCANCEL", "/NORESTART"], close_fds=True)
                QApplication.instance().quit()
                return
            except OSError:
                pass
        w.update_btn.setEnabled(True)
        w.update_btn.setText(tr("mk_update"))
    news.ready.connect(ready, Qt.SingleShotConnection)

    def work():
        try:
            path = updater.download(state["new"], os.path.join(tempfile.gettempdir(), "UniSlicer-update"))
        except Exception:
            path = ""
        news.ready.emit(path)
    threading.Thread(target=work, name="marker-download", daemon=True).start()
