"""The main window's plates (Benny 14.12): a "Plates" card on the left - the plate seen from above, arrows from
plate to plate, + for a new empty plate - and the plate's name in the 3D view (a glass badge: PLATE (1) / 3).
Cases from ZOE fill the plate the user is on and go on to the next plates by themselves."""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from . import theme
from .i18n import tr

PINK = "#ff4fae"
PIC_H = 110


def plate_thumb(objects, cfg, width: int = 280, colour_of=None) -> bytes:
    """The plate from above for the card: each part's outline when it is worked out already, else its box
    (never a slow outline on the window's thread), in its ZOE case colour."""
    from shapely.geometry import box

    from .. import layout
    from ..scene import plate_rect
    from .plate_picture import render
    groups: dict = {}
    for o in objects:
        if o.role == "cutter":
            continue
        try:
            if layout.footprint_ready(o):
                shape = layout.footprint(o)
            else:
                b = o.world_bounds()
                shape = box(float(b[0][0]), float(b[0][1]), float(b[1][0]), float(b[1][1]))
        except Exception:
            continue
        colour = (colour_of(o) if colour_of else None) or "#7f8cff"
        groups.setdefault(colour, []).append(shape)
    pic = [("", c, shapes) for c, shapes in groups.items()]
    return render(pic, plate_rect(cfg), width=width, legend=False)


class _Pic(QLabel):
    """The plate's picture: its full height when there is room, smaller on a short screen (never pushes the
    window taller than the screen)."""

    def __init__(self):
        super().__init__()
        self._png = None

    def sizeHint(self):
        return QSize(260, PIC_H)

    def minimumSizeHint(self):
        return QSize(60, 0)

    def set_png(self, png):
        self._png = png
        self._show()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._show()

    def _show(self):
        if self._png is None or self.height() < 24:
            self.clear()
            return
        pm = QPixmap()
        pm.loadFromData(self._png)
        self.setPixmap(pm.scaled(max(60, self.width() - 8), max(16, self.height() - 8), Qt.KeepAspectRatio,
                                 Qt.SmoothTransformation))


class PlatesCard(QWidget):
    """Plates: the picture of the plate, ← plate n / N →, + (a new empty plate)."""
    goto = Signal(int)                 # index of the plate to show
    add = Signal()
    remove = Signal()                  # delete the plate shown (Benny 15.12)

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.pic = _Pic()
        self.pic.setAlignment(Qt.AlignCenter)
        self.pic.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.pic.setStyleSheet(f"border: 2px solid {PINK}; border-radius: 8px; background: #161a22;")
        self.pic.setCursor(Qt.PointingHandCursor)
        lay.addWidget(self.pic)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.prev = self._round("chevron_left", tr("plates_prev"))
        self.next = self._round("chevron", tr("plates_next"))
        self.count = QLabel("")
        self.count.setAlignment(Qt.AlignCenter)
        self.count.setStyleSheet("font-weight: 700;")
        self.plus = self._round("plus", tr("plates_add"), flat=True)
        self.trash = self._round("trash", tr("plates_delete"), flat=True)
        row.addWidget(self.trash)
        row.addWidget(self.prev)
        row.addWidget(self.count, 1)
        row.addWidget(self.next)
        row.addWidget(self.plus)
        lay.addLayout(row)
        from PySide6.QtWidgets import QPushButton
        self.move_btn = QPushButton("")             # "Move N chosen to a plate…" - only with models chosen
        self.move_btn.setCursor(Qt.PointingHandCursor)
        self.move_btn.setStyleSheet(f"QPushButton {{ border: 1px solid {PINK}; border-radius: 8px; padding: 5px;"
                                    f" color: #ffffff; font-weight: 700; background: #e8399a; }}"
                                    f" QPushButton::menu-indicator {{ width: 0; }}")
        self.move_btn.setVisible(False)
        lay.addWidget(self.move_btn)
        self.index, self.total = 0, 1
        self.prev.clicked.connect(lambda: self.goto.emit(self.index - 1))
        self.next.clicked.connect(lambda: self.goto.emit(self.index + 1))
        self.plus.clicked.connect(self.add.emit)
        self.trash.clicked.connect(self.remove.emit)

    def _round(self, icon, tip, flat=False) -> QToolButton:
        b = QToolButton()
        b.setIcon(theme.icon(icon, PINK if flat else "#ffffff", 18))
        b.setIconSize(QSize(18, 18))
        b.setFixedSize(34, 34)
        b.setToolTip(tip)
        b.setCursor(Qt.PointingHandCursor)
        b.setStyleSheet(
            f"QToolButton {{ border-radius: 17px; border: 1px dashed {PINK}; background: transparent; }}"
            if flat else
            f"QToolButton {{ border-radius: 17px; border: none; background: qlineargradient(x1:0, y1:0, x2:1, y2:1,"
            f" stop:0 {theme.ACCENT}, stop:1 {PINK}); }} QToolButton:disabled {{ background: #3a3360; }}")
        return b

    def show_state(self, index: int, total: int, png: bytes | None = None):
        self.index, self.total = index, total
        if self.layoutDirection() == Qt.RightToLeft:
            self.count.setText(f"⁦{tr('plates_n').format(index + 1, total)}⁩")
        else:
            self.count.setText(tr("plates_n").format(index + 1, total))
        rtl = self.layoutDirection() == Qt.RightToLeft          # the arrows point the way they go
        self.prev.setIcon(theme.icon("chevron" if rtl else "chevron_left", "#ffffff", 18))
        self.next.setIcon(theme.icon("chevron_left" if rtl else "chevron", "#ffffff", 18))
        self.prev.setEnabled(index > 0)
        self.next.setEnabled(index < total - 1)
        self.trash.setVisible(total > 1)                   # one plate: nothing to delete (New project clears it)
        if png is not None:
            self.pic.set_png(png)


class PlateBadge(QWidget):
    """The plate's name over the 3D view: a glass pill - PLATE, the number in a round, "/ N" - and under it the
    plate's printer (each plate has its own, Benny 15.12)."""
    PILL = 84

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.number, self.total, self.printer = 1, 1, ""
        self.setFixedSize(320, self.PILL + 26)

    def set_plate(self, number: int, total: int, printer: str = ""):
        if (number, total, printer) != (self.number, self.total, self.printer):
            self.number, self.total, self.printer = number, total, printer
            self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if self.printer:
            cap = QFont()
            cap.setPixelSize(13)
            cap.setBold(True)
            p.setFont(cap)
            fm = p.fontMetrics()
            text = fm.elidedText(self.printer, Qt.ElideRight, self.width() - 40)
            w = fm.horizontalAdvance(text) + 24
            box = QRectF((self.width() - w) / 2, self.PILL - 4, w, 22)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(20, 16, 40, 150))
            p.drawRoundedRect(box, 11, 11)
            p.setPen(QColor("#d9d0ff"))
            p.drawText(box, Qt.AlignCenter, text)
        r = QRectF(34, 6, 252, self.PILL - 12)
        p.setPen(QPen(QColor(255, 255, 255, 60), 1))
        g = QLinearGradient(r.topLeft(), r.bottomRight())
        g.setColorAt(0, QColor(255, 255, 255, 40))
        g.setColorAt(1, QColor(255, 255, 255, 12))
        p.setBrush(QBrush(g))
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        word = QFont()
        word.setPixelSize(20)
        word.setBold(True)
        word.setLetterSpacing(QFont.AbsoluteSpacing, 5)
        p.setFont(word)
        p.setPen(QColor("#e8e3ff"))
        p.drawText(QRectF(r.left() + 22, r.top(), 110, r.height()), Qt.AlignVCenter | Qt.AlignLeft, "PLATE")
        d = r.height() - 12
        circle = QRectF(r.left() + 130, r.top() + 6, d, d)
        cg = QLinearGradient(circle.topLeft(), circle.bottomRight())
        cg.setColorAt(0, QColor(theme.ACCENT))
        cg.setColorAt(1, QColor(PINK))
        p.setPen(Qt.NoPen)
        glow = QColor(PINK)
        glow.setAlpha(70)
        p.setBrush(glow)
        p.drawEllipse(circle.adjusted(-4, -4, 4, 4))
        p.setBrush(QBrush(cg))
        p.drawEllipse(circle)
        num = QFont()
        num.setPixelSize(int(d * 0.62) if self.number < 10 else int(d * 0.48))
        num.setBold(True)
        p.setFont(num)
        p.setPen(QColor("#ffffff"))
        p.drawText(circle, Qt.AlignCenter, str(self.number))
        of = QFont()
        of.setPixelSize(18)
        p.setFont(of)
        p.setPen(QColor("#b9a8ff"))
        p.drawText(QRectF(circle.right() + 10, r.top(), 60, r.height()), Qt.AlignVCenter | Qt.AlignLeft,
                   f"/ {self.total}")
        p.end()


def debounce(parent, ms: int, fn) -> QTimer:
    t = QTimer(parent)
    t.setSingleShot(True)
    t.setInterval(ms)
    t.timeout.connect(fn)
    return t
