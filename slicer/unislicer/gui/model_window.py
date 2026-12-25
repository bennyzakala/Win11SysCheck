"""A sent model large and in 3D, opened from its picture in the print history: turn it, move it, come closer."""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import QButtonGroup, QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from . import theme
from .i18n import tr
from .viewcube import ViewCube
from .viewer import Viewer

GAP = 6.0                        # mm between the models of a case, side by side


class ModelView(Viewer):
    """The 3D view with models only: every drag turns or moves the view, never a model."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.plain = True
        self.show_defects = False              # light copies: their small gaps are not the model's
        self.set_bed(2e4, 2e4, 2e4, "sla", plate=(-1e4, -1e4, 1e4, 1e4))
        self.setCursor(Qt.OpenHandCursor)

    def mousePressEvent(self, e):
        self._last = e.position()
        self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        b, pos = e.buttons(), e.position()
        dx, dy = pos.x() - self._last.x(), pos.y() - self._last.y()
        self._last = pos
        if not b:
            return
        self.begin_interaction()
        c = self.camera
        if b & (Qt.RightButton | Qt.MiddleButton) or e.modifiers() & Qt.ShiftModifier:
            view, scale = c.view(), c.distance * 0.0016
            c.target = c.target - view[0, :3] * dx * scale + view[1, :3] * dy * scale
        else:
            c.yaw -= dx * 0.4
            c.pitch = float(np.clip(c.pitch + dy * 0.4, -89.9, 89.9))
        self.update()

    def mouseReleaseEvent(self, e):
        self.setCursor(Qt.OpenHandCursor)

    def leaveEvent(self, e):
        pass


class _Load(QThread):
    done = Signal(object)

    def __init__(self, fn, parent):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            got = self._fn()
        except Exception:
            got = []
        self.done.emit(got)


class ModelWindow(QDialog):
    """``load()`` gives the models (unislicer.plate_views.models), called on a thread: they may be on the server.
    ``again(which)`` puts the models shown on a plate once more: one of them, or all (None).
    ``failed(which)`` asks what happened and marks it; ``marks()`` = (the models marked so far, what was said)."""

    def __init__(self, title: str, load, parent=None, again=None, failed=None, marks=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        room = self.screen().availableSize()
        self.resize(min(1200, int(room.width() * 0.9)), min(850, int(room.height() * 0.88)))
        lay = QVBoxLayout(self)
        self.names = QHBoxLayout()
        lay.addLayout(self.names)
        holder = QWidget()
        grid = QGridLayout(holder)
        grid.setContentsMargins(0, 0, 0, 0)
        self.view = ModelView()
        grid.addWidget(self.view, 0, 0)
        self.cube = ViewCube(self.view)
        grid.addWidget(self.cube, 0, 0, Qt.AlignTop | Qt.AlignRight)
        self.view.cameraChanged.connect(self.cube.update)
        self.note = QLabel(tr("mv_loading"))
        self.note.setAlignment(Qt.AlignCenter)
        self.note.setAttribute(Qt.WA_TransparentForMouseEvents)
        grid.addWidget(self.note, 0, 0, Qt.AlignCenter)
        self.view.glFailed.connect(lambda _why: self._say(tr("mv_failed")))
        lay.addWidget(holder, 1)
        foot = QHBoxLayout()
        hint = QLabel(tr("mv_hint"))
        hint.setObjectName("Faint")
        foot.addWidget(hint, 1)
        whole = QPushButton(theme.icon("fit", theme.TEXT, 16), tr("mv_whole"))
        whole.clicked.connect(self.home)
        foot.addWidget(whole)
        self.fail_btn = QPushButton("")
        self.fail_btn.clicked.connect(self._failed)
        self.fail_btn.setEnabled(False)
        self.fail_btn.setVisible(failed is not None)
        self._on_failed, self._marks, self.tabs = failed, marks, []
        foot.addWidget(self.fail_btn)
        self.again_btn = QPushButton(tr("again_one"))
        self.again_btn.setObjectName("Primary")
        self.again_btn.setToolTip(tr("again_tip"))
        self.again_btn.clicked.connect(self._again)
        self.again_btn.setEnabled(False)                    # until the models are read
        self.again_btn.setVisible(again is not None)
        self._on_again, self.which = again, -1
        foot.addWidget(self.again_btn)
        close = QPushButton(tr("close"))
        close.clicked.connect(self.accept)
        foot.addWidget(close)
        lay.addLayout(foot)
        self.models = []
        self._task = _Load(load, self)
        self._task.done.connect(self._loaded)
        self._task.start()

    def _say(self, text: str) -> None:
        self.note.setText(text)
        self.note.setVisible(bool(text))

    def _loaded(self, models) -> None:
        self.models = list(models or [])
        if not self.models:
            return self._say(tr("mv_failed"))
        self._say("")
        if len(self.models) > 1:                       # a case of several models: all of them, or one alone
            group = QButtonGroup(self)
            for i, text in enumerate([tr("mv_all")] + [m.name for m in self.models]):
                b = QPushButton(text if len(text) <= 34 else text[:14] + "…" + text[-18:])
                b.setToolTip(text)
                b.setCheckable(True)
                b.setChecked(i == 0)
                b.clicked.connect(lambda _=False, k=i - 1: self.show_models(k))
                group.addButton(b)
                self.names.addWidget(b)
                self.tabs.append((b, b.text(), text))
            self.names.addStretch(1)
        self.show_models(-1)

    def show_models(self, which: int) -> None:
        """All the models side by side (-1), or one of them; "Print again" is for what is shown."""
        self.which = which
        self.again_btn.setEnabled(True)
        self.fail_btn.setEnabled(True)
        self.fail_btn.setText("✗  " + tr("mv_failed_this" if which >= 0 else "hist_mark_failed") + "…")
        self._show_marks()
        if len(self.models) > 1:
            self.again_btn.setText(tr("mv_again_all" if which < 0 else "mv_again_this"))
        for uid in list(self.view.objects):
            self.view.remove_object(uid)
        x = 0.0
        for i, m in enumerate(self.models):
            if which not in (-1, i):
                continue
            lo, hi = m.bounds
            at = np.eye(4)
            at[:3, 3] = [x - lo[0], -(lo[1] + hi[1]) / 2, -lo[2]]
            self.view.set_object(i, m, at)
            x += hi[0] - lo[0] + GAP
        self.home()

    def _show_marks(self) -> None:
        """The models marked failed so far, on their own buttons."""
        bad, note = self._marks() if self._marks is not None else ([], "")
        for i, (b, text, name) in enumerate(self.tabs):
            b.setText(("✗ " if i - 1 in bad else "") + text)
            b.setToolTip(name + (f"\n✗ {tr('hist_failed')}" + (f" – {note}" if note else "") if i - 1 in bad else ""))

    def _failed(self) -> None:
        if self._on_failed(None if self.which < 0 else self.which):
            self._show_marks()

    def _again(self) -> None:
        self.accept()
        self._on_again(None if self.which < 0 else self.which)

    def home(self) -> None:
        self.view.camera.yaw, self.view.camera.pitch = -62.0, 38.0       # as in the small picture
        self.view.fit_objects()
        self.view.camera.distance *= 0.7                    # a jaw is flat: its ball is much larger than it

    def done(self, r):
        self._task.wait()
        super().done(r)
