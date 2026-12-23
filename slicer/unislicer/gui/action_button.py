"""The main action buttons (Slice / Export / Send): a picture with one word under it, all exactly the same size."""
from __future__ import annotations

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics, QIcon, QPalette
from PySide6.QtWidgets import QPushButton, QSizePolicy, QStyle, QStyleOptionButton, QStylePainter

from . import theme

HEIGHT, ICON, GAP, SIDE = 62, 20, 3, 10


class ActionButton(QPushButton):
    """``words`` are all the words the buttons of the row may show: each is as wide as the longest needs, so the
    row stays even in every language and does not move when Slice turns into Cancel."""

    def __init__(self, icon: str, text: str, words=(), height: int = HEIGHT):
        super().__init__(text)
        self._icon, self._words, self._height = icon, tuple(words) or (text,), height
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_face(self, icon: str, text: str) -> None:
        self._icon = icon
        self.setText(text)
        self.update()

    def _font(self) -> QFont:
        f = QFont(self.font())
        f.setBold(True)
        f.setPixelSize(13)
        return f

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self._font())
        return QSize(max(fm.horizontalAdvance(w) for w in self._words) + 2 * SIDE, self._height)

    minimumSizeHint = sizeHint

    def paintEvent(self, _event) -> None:
        p = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.text, opt.icon = "", QIcon()
        p.drawControl(QStyle.CE_PushButton, opt)
        if not self.text():                       # the busy snake is writing its own phrase over the button
            return
        colour = self.palette().color(QPalette.Active if self.isEnabled() else QPalette.Disabled, QPalette.ButtonText)
        f = self._font()
        while f.pixelSize() > 9 and QFontMetrics(f).horizontalAdvance(self.text()) > self.width() - 8:
            f.setPixelSize(f.pixelSize() - 1)     # a long word in a narrow tile: smaller, never cut
        p.setFont(f)
        p.setPen(colour)
        line = p.fontMetrics().height()
        top = (self.height() - ICON - GAP - line) // 2
        theme.icon(self._icon, colour.name(), ICON).paint(p, QRect((self.width() - ICON) // 2, top, ICON, ICON))
        p.drawText(QRect(0, top + ICON + GAP, self.width(), line), Qt.AlignCenter, self.text())
