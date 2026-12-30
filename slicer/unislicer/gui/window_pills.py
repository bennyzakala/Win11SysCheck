"""A window that shrinks into a floating button with its name on the 3D view, instead of closing (Benny 27.12): the
print history and "Jobs from ZOE" step aside once their models are on the plate. A click opens the window again as it
was left - its search, filters and ticks; the small x closes it for good."""
from __future__ import annotations

from ctypes import wintypes

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QToolButton, QVBoxLayout, QWidget

from . import theme
from .fold import PILL_OWN, PILL_STYLE
from .i18n import tr


WM_SYSCOMMAND, SC_MINIMIZE = 0x0112, 0xF020


class Shrinks:
    """For a QDialog run by ``WindowPills.run``: ``shrink()`` puts it aside, and so does its minimise button."""
    shrunk = False
    pills = None                             # set while WindowPills runs the window

    def shrink(self) -> None:
        if self.pills is not None and self.isVisible():
            self.shrunk = True
            self.hide()                      # ends exec(); the window itself stays as it is

    def nativeEvent(self, kind, message):
        """The minimise button puts the window aside before Windows minimises it. Minimised first, Windows looks for the
        next window while UniSlicer is still locked behind this one, and brings another program in front of it: it
        looked as if UniSlicer was minimised too (Benny 30.12)."""
        if self.pills is not None and bytes(kind) == b"windows_generic_MSG":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_SYSCOMMAND and (msg.wParam & 0xFFF0) == SC_MINIMIZE:
                QTimer.singleShot(0, self.shrink)
                return True, 0
        return False, 0

    def changeEvent(self, e):                # minimised in another way (the keyboard, "show the desktop")
        super().changeEvent(e)
        if e.type() == QEvent.WindowStateChange and self.isMinimized() and self.pills is not None:
            QTimer.singleShot(0, self._minimised)

    def _minimised(self) -> None:
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
            self.shrink()

    def back(self) -> None:
        """Called before the window is shown again."""


class WindowPills(QWidget):
    """The buttons of the windows put aside, one over the other at the corner of the 3D view."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Overlay")
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(28, 0, 0, 44)
        self.lay.setSpacing(8)
        self.held: dict = {}                 # name -> (window, its button's row)
        self.hide()

    def window_of(self, key: str):
        return self.held[key][0] if key in self.held else None

    def run(self, key: str, dlg, icon: str) -> None:
        """Show the window until it is closed or put aside."""
        self.take(key)
        dlg.pills, dlg.shrunk = self, False
        dlg.exec()
        dlg.pills = None
        if dlg.shrunk:
            self._put(key, dlg, icon)

    def _put(self, key: str, dlg, icon: str) -> None:
        row = QWidget(self)
        row.setObjectName("Overlay")
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(4)
        pill = QPushButton(theme.icon(icon, "#ffffff", 18), "  " + dlg.windowTitle())
        pill.setObjectName("FoldPill")
        own = theme.THEMES.get(theme.CURRENT, {}).get("PILL")
        pill.setStyleSheet(PILL_OWN.format(*own) if own else
                           PILL_STYLE.format(a=getattr(theme, "GLOW", "#3fd7ff"), b=theme.ACCENT))
        pill.setIconSize(QSize(18, 18))
        pill.setCursor(Qt.PointingHandCursor)
        pill.setFocusPolicy(Qt.NoFocus)      # the keyboard stays with the 3D view
        pill.setToolTip(tr("pill_open_tip"))
        pill.clicked.connect(lambda: self.open(key))
        shut = QToolButton()
        shut.setText("✕")
        shut.setFixedSize(22, 22)
        shut.setCursor(Qt.PointingHandCursor)
        shut.setFocusPolicy(Qt.NoFocus)
        shut.setToolTip(tr("pill_close_tip"))
        shut.setStyleSheet(f"QToolButton {{ background: {theme.overlay(0.9)}; color: {theme.TEXT}; border: none; "
                           "border-radius: 11px; font-size: 11px; padding: 0; }")
        shut.clicked.connect(lambda: self.close_window(key))
        line.addWidget(pill)
        line.addWidget(shut)
        self.lay.addWidget(row, 0, Qt.AlignLeft)
        row.pill, row.shut, row.icon = pill, shut, icon
        self.held[key] = (dlg, row)
        self.show()
        self.raise_()

    def take(self, key: str):
        """The window of this button, which goes away; None when there is none."""
        dlg, row = self.held.pop(key, (None, None))
        if row is not None:
            row.hide()
            self.lay.removeWidget(row)
            row.deleteLater()
            self.setVisible(bool(self.held))
        return dlg

    def open(self, key: str) -> bool:
        """The window again, as it was left. False when it was not put aside."""
        if key not in self.held:
            return False
        icon = self.held[key][1].icon
        dlg = self.take(key)
        dlg.back()
        self.run(key, dlg, icon)
        return True

    def close_window(self, key: str) -> None:
        dlg = self.take(key)
        if dlg is not None:
            dlg.done(0)
            dlg.deleteLater()

    def close_all(self) -> None:
        for key in list(self.held):
            self.close_window(key)
