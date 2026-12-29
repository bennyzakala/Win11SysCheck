"""The plate as PreForm prepared it, seen before it is sent (Benny 29.12).

PreForm makes the raft and the supports itself, and gives no geometry of them: a model it exports comes without
them. It does draw them, from any side. So this window asks it for pictures of the very .form file that is sent:
turning the plate asks for a new one (about a second), and meanwhile shows the nearest one there is."""
from __future__ import annotations

import collections
import os
import shutil
import tempfile
import threading

from PySide6.QtCore import QPointF, QRectF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout,
                               QWidget)

from .. import formlabs
from . import theme
from .i18n import tr

SHARP_PX, ROUGH_PX = 2400, 800
START = (45, 25)                                 # yaw, pitch: PreForm's own angles, in degrees
ROUGH = [(yaw, 25) for yaw in range(15, 375, 30)] + [(yaw, -35) for yaw in range(45, 405, 90)]


def angle_apart(a, b) -> float:
    turn = abs((a[0] - b[0] + 180) % 360 - 180)
    return (turn * turn + (a[1] - b[1]) ** 2) ** 0.5


class PictureMaker(QThread):
    """Loads the .form file into PreForm and draws it: the angle asked for last first, then rough pictures from
    all round, which are what is seen while the plate is being turned."""

    opened = Signal(object)                      # [(id, name)] of the models
    counted = Signal(int)                        # contact points, all the models together
    made = Signal(str, object, bool, object)     # model id ("" = the plate), angle, sharp?, the picture
    broken = Signal(str)

    def __init__(self, client, path: str, parent=None):
        super().__init__(parent)
        self.client, self.path = client, path
        self._more = threading.Condition()
        self._want, self._rough, self._stop = ("", START), collections.deque(("", a) for a in ROUGH), False

    def ask(self, model: str, angle, fresh: bool = False) -> None:
        """``fresh``: another model is shown now, so the rough pictures are of it."""
        with self._more:
            self._want = (model, angle)
            if fresh:
                self._rough = collections.deque((model, a) for a in ROUGH)
            self._more.notify()

    def stop(self) -> None:
        with self._more:
            self._stop = True
            self._more.notify()

    def _next(self):
        with self._more:
            while not self._stop:
                if self._want is not None:
                    job, self._want = self._want, None
                    return (*job, True)
                if self._rough:
                    return (*self._rough.popleft(), False)
                self._more.wait()
        return None

    def run(self) -> None:
        folder = tempfile.mkdtemp(prefix="unislicer-formlabs-")
        sid = ""
        try:
            scene = self.client.call("POST", "/load-form/", {"file": os.path.abspath(self.path)},
                                     cancelled=lambda: self._stop)
            sid = scene["id"]
            self.opened.emit([(str(m.get("id", "")), str(m.get("name", ""))) for m in scene.get("models") or []])
            points = self.client.touchpoints(sid)
            if points:
                self.counted.emit(points)
            while (job := self._next()) is not None:
                model, angle, sharp = job
                path = os.path.join(folder, "p.png")
                self.client.picture(sid, path, *angle, px=SHARP_PX if sharp else ROUGH_PX, model=model)
                img = QImage(path)
                if img.isNull():
                    raise formlabs.FormlabsError("no picture", "NO_PICTURE")
                self.made.emit(model, angle, sharp, img)
        except InterruptedError:
            pass
        except Exception as e:                   # PreForm closed, or a picture it could not make: said in the window
            if not self._stop:
                self.broken.emit(str(e))
        finally:
            if sid:
                try:
                    self.client.request("DELETE", f"/scene/{sid}/", timeout=10.0)
                except formlabs.FormlabsError:
                    pass
            shutil.rmtree(folder, ignore_errors=True)


class TurnView(QWidget):
    """Shows a picture; dragging asks for another angle, the wheel zooms, the right button moves."""

    turned = Signal()                            # the angle changed: a picture of it is wanted

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(480, 320)
        self.setCursor(Qt.OpenHandCursor)
        self.angle = tuple(float(v) for v in START)
        self.image, self.note = None, tr("flp_loading")
        self.zoom, self.shift, self._last = 1.0, QPointF(0, 0), None

    def set_angle(self, yaw: float, pitch: float) -> None:
        self.angle = (yaw % 360.0, max(-90.0, min(90.0, pitch)))
        self.turned.emit()

    def show_image(self, image, note: str = "") -> None:
        self.image, self.note = image, note
        self.update()

    def home(self) -> None:
        self.zoom, self.shift = 1.0, QPointF(0, 0)
        self.update()

    def mousePressEvent(self, e):
        self._last = e.position()
        self.setCursor(Qt.ClosedHandCursor)

    def mouseReleaseEvent(self, _e):
        self._last = None
        self.setCursor(Qt.OpenHandCursor)

    def mouseMoveEvent(self, e):
        if self._last is None:
            return
        d, self._last = e.position() - self._last, e.position()
        if e.buttons() & Qt.LeftButton:
            self.set_angle(self.angle[0] + d.x() * 0.4, self.angle[1] + d.y() * 0.4)
        elif e.buttons():
            self.shift += d
            self.update()

    def mouseDoubleClickEvent(self, _e):
        self.home()

    def wheelEvent(self, e):
        before = self.zoom
        self.zoom = max(1.0, min(12.0, self.zoom * 1.2 ** (e.angleDelta().y() / 120.0)))
        # the spot under the mouse stays under it
        at = e.position() - QPointF(self.width() / 2, self.height() / 2)
        self.shift = at - (at - self.shift) * (self.zoom / before) if self.zoom > 1.0 else QPointF(0, 0)
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        p.fillRect(self.rect(), QColor("#f4f5f7"))           # PreForm draws in grey, for a light ground
        if self.image is not None:
            w, h = self.image.width(), self.image.height()
            k = min((self.width() - 24) / w, (self.height() - 24) / h) * self.zoom
            c = QPointF(self.width() / 2, self.height() / 2) + self.shift
            p.drawImage(QRectF(c.x() - w * k / 2, c.y() - h * k / 2, w * k, h * k), self.image)
        if self.note:
            p.setPen(QColor("#30343a"))
            box = self.rect().adjusted(16, 10, -16, -10)
            p.drawText(box, int((Qt.AlignHCenter | Qt.AlignTop) if self.image is not None else Qt.AlignCenter)
                       | int(Qt.TextWordWrap), self.note)


class FormlabsPreview(QDialog):
    """``exec()`` gives Accepted when the plate shown is to be sent."""

    def __init__(self, client, path: str, lines: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("flp_title"))
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        room = self.screen().availableSize()
        self.resize(min(1200, int(room.width() * 0.9)), min(850, int(room.height() * 0.88)))
        self.pictures: dict[tuple, tuple] = {}               # (model, angle) -> (sharp?, picture)
        self.model, self._lines = "", list(lines)
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.which = QComboBox()
        self.which.addItem(tr("flp_whole"), "")
        self.which.setMinimumWidth(320)
        self.which.currentIndexChanged.connect(self._model_chosen)
        top.addWidget(self.which)
        top.addStretch(1)
        self.sides = []
        for key, yaw, pitch in (("flp_corner", *START), ("flp_side", 0, 0), ("flp_top", 0, 90), ("flp_below", 0, -90)):
            b = QPushButton(tr(key))
            b.clicked.connect(lambda _=False, a=(yaw, pitch): self.view.set_angle(*a))
            top.addWidget(b)
            self.sides.append(b)
        lay.addLayout(top)
        self.view = TurnView()
        lay.addWidget(self.view, 1)
        self.info = QLabel("\n".join(self._lines))
        self.info.setWordWrap(True)
        self.info.setVisible(bool(self._lines))
        lay.addWidget(self.info)
        foot = QHBoxLayout()
        hint = QLabel(tr("flp_hint"))
        hint.setObjectName("Faint")
        foot.addWidget(hint, 1)
        close = QPushButton(tr("close"))
        close.clicked.connect(self.reject)
        foot.addWidget(close)
        self.send_btn = QPushButton(tr("flp_send"))
        self.send_btn.setObjectName("Primary")
        self.send_btn.clicked.connect(self.accept)
        foot.addWidget(self.send_btn)
        lay.addLayout(foot)
        close.setAutoDefault(False)
        self.send_btn.setAutoDefault(False)                  # Enter never sends a plate by itself
        for b in self.sides:
            b.setAutoDefault(False)
        self._pause = QTimer(self)                           # a picture is asked for once the turning rests
        self._pause.setSingleShot(True)
        self._pause.setInterval(180)
        self._pause.timeout.connect(self._ask)
        self.view.turned.connect(self._turned)
        self.maker = PictureMaker(client, path, self)
        self.maker.opened.connect(self._opened)
        self.maker.counted.connect(self._counted)
        self.maker.made.connect(self._made)
        self.maker.broken.connect(lambda why: self.view.show_image(self.view.image, tr("flp_failed").format(why)))
        self.maker.start()

    def _angle(self) -> tuple:
        return int(round(self.view.angle[0])) % 360, int(round(self.view.angle[1]))

    def _opened(self, models) -> None:
        for mid, name in models:
            self.which.addItem("\u200e" + (name or mid), mid)      # a file name reads left to right
        self.which.setVisible(len(models) > 1)

    def _counted(self, points: int) -> None:
        self.info.setText("\n".join([tr("flp_points").format(points)] + self._lines))
        self.info.show()

    def _model_chosen(self, _i) -> None:
        self.model = self.which.currentData() or ""
        # the sharp ones are large: those of the model shown before go
        self.pictures = {k: v for k, v in self.pictures.items() if not v[0]}
        self.view.home()
        self._show()
        self.maker.ask(self.model, self._angle(), fresh=not any(k[0] == self.model for k in self.pictures))

    def _turned(self) -> None:
        self._show()
        self._pause.start()

    def _ask(self) -> None:
        if not self.pictures.get((self.model, self._angle()), (False,))[0]:
            self.maker.ask(self.model, self._angle())

    def _made(self, model, angle, sharp, image) -> None:
        if not sharp and (model, angle) in self.pictures:
            return                                           # a rough one never takes a sharp one's place
        self.pictures[(model, angle)] = (sharp, image)
        old = [k for k, v in self.pictures.items() if v[0]]
        for k in old[:-6]:                                   # 20 MB each
            del self.pictures[k]
        if model == self.model:
            self._show()

    def _show(self) -> None:
        now = self._angle()
        mine = [(angle_apart(a, now), not v[0], a) for (m, a), v in self.pictures.items() if m == self.model]
        if not mine:
            return self.view.show_image(None, tr("flp_loading"))
        apart, _rough, a = min(mine)
        sharp, image = self.pictures[(self.model, a)]
        self.view.show_image(image, "" if sharp and apart < 0.5 else tr("flp_drawing"))

    def done(self, result: int) -> None:
        self._pause.stop()
        self.maker.stop()
        self.maker.wait()                                    # the picture being drawn: about a second
        super().done(result)
