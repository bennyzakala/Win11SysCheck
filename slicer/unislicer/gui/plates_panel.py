"""The main window's plates (Benny 14.12): a "Plates" card on the left - the plate seen from above, arrows from
plate to plate, + for a new empty plate - and the plate's name in the 3D view (a glass badge: PLATE (1) / 3).
Cases from ZOE fill the plate the user is on and go on to the next plates by themselves."""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QIcon, QLinearGradient, QPainter, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from . import theme
from .i18n import tr

PIC_H = 110


def _gradient() -> str:
    """The rounds' fill, in the theme's own colour (it was one pink in every theme, Benny 24.12)."""
    return (f"qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {theme.ACCENT_HOVER},"
            f" stop:1 {theme.ACCENT_PRESSED})")


def _arrow(name: str) -> QIcon:
    """An arrow's picture, with its own colour when it is off (Qt's grey was lost on the dark themes)."""
    ic = QIcon(theme.icon(name, theme.ON_ACCENT, 18))
    ic.addPixmap(theme.icon(name, theme.ACCENT_DISABLED_TEXT, 18).pixmap(18, 18), QIcon.Disabled)
    return ic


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
    return render(pic, plate_rect(cfg), width=width, legend=False,
                  colours=(theme.SURFACE_2, theme.SURFACE_3, theme.BORDER_HOVER))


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
        self.pic.setStyleSheet(f"border: 2px solid {theme.ACCENT}; border-radius: 8px;"
                               f" background: {theme.SURFACE_2};")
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
        self.move_btn.setStyleSheet(f"QPushButton {{ border: 1px solid {theme.ACCENT}; border-radius: 8px;"
                                    f" padding: 5px; color: {theme.ON_ACCENT}; font-weight: 700;"
                                    f" background: {theme.ACCENT}; }}"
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
        b.setIcon(theme.icon(icon, theme.ACCENT, 18) if flat else _arrow(icon))
        b.setIconSize(QSize(18, 18))
        b.setFixedSize(34, 34)
        b.setToolTip(tip)
        b.setCursor(Qt.PointingHandCursor)
        b.setStyleSheet(
            f"QToolButton {{ border-radius: 17px; border: 1px dashed {theme.ACCENT};"
            f" background: transparent; }}"
            if flat else
            f"QToolButton {{ border-radius: 17px; border: none; background: {_gradient()}; }}"
            f" QToolButton:disabled {{ background: {theme.ACCENT_DISABLED}; }}")
        return b

    def show_state(self, index: int, total: int, png: bytes | None = None):
        self.index, self.total = index, total
        if self.layoutDirection() == Qt.RightToLeft:
            self.count.setText(f"⁦{tr('plates_n').format(index + 1, total)}⁩")
        else:
            self.count.setText(tr("plates_n").format(index + 1, total))
        rtl = self.layoutDirection() == Qt.RightToLeft          # the arrows point the way they go
        self.prev.setIcon(_arrow("chevron" if rtl else "chevron_left"))
        self.next.setIcon(_arrow("chevron_left" if rtl else "chevron"))
        self.prev.setEnabled(index > 0)
        self.next.setEnabled(index < total - 1)
        self.trash.setVisible(total > 1)                   # one plate: nothing to delete (New project clears it)
        if png is not None:
            self.pic.set_png(png)


class PlateBadge(QWidget):
    """The plate's name over the 3D view: a glass pill - PLATE, the number in a round, "/ N" - and under it the
    plate's printer and material (each plate has its own, Benny 15.12). About half the size since 22.12, with the
    plates' numbers to click under it (PlateNumbers)."""
    SCALE = 0.54
    PILL = 43                                  # the pill's height with its glow
    CAPTION = 20

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.number, self.total, self.printer, self.material = 1, 1, "", ""
        self.setFixedSize(420, self.PILL + self.CAPTION + 2)

    def set_plate(self, number: int, total: int, printer: str = "", material: str = ""):
        new = (number, total, printer, material)
        if new != (self.number, self.total, self.printer, self.material):
            self.number, self.total, self.printer, self.material = new
            self.update()

    def caption(self) -> str:
        return "  ·  ".join(x for x in (self.printer, self.material) if x)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        k = self.SCALE
        if self.caption():
            cap = QFont()
            cap.setPixelSize(12)
            cap.setBold(True)
            p.setFont(cap)
            fm = p.fontMetrics()
            text = fm.elidedText(self.caption(), Qt.ElideRight, self.width() - 28)
            w = fm.horizontalAdvance(text) + 24
            box = QRectF((self.width() - w) / 2, self.PILL + 1, w, self.CAPTION)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(*theme.OVERLAY, 190))
            p.drawRoundedRect(box, 10, 10)
            p.setPen(QColor(theme.TEXT))
            p.drawText(box, Qt.AlignCenter, text)
        r = QRectF((self.width() - 252 * k) / 2, 2, 252 * k, 72 * k)
        glass = (255, 255, 255) if theme.DARK else theme.OVERLAY     # a light theme: a white pill, dark words
        p.setPen(QPen(QColor(255, 255, 255, 60) if theme.DARK else QColor(theme.BORDER_HOVER), 1))
        g = QLinearGradient(r.topLeft(), r.bottomRight())
        g.setColorAt(0, QColor(*glass, 40 if theme.DARK else 235))
        g.setColorAt(1, QColor(*glass, 12 if theme.DARK else 190))
        p.setBrush(QBrush(g))
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        word = QFont()
        word.setPixelSize(round(20 * k))
        word.setBold(True)
        word.setLetterSpacing(QFont.AbsoluteSpacing, 5 * k)
        p.setFont(word)
        p.setPen(QColor(theme.TEXT))
        p.drawText(QRectF(r.left() + 22 * k, r.top(), 110 * k, r.height()), Qt.AlignVCenter | Qt.AlignLeft, "PLATE")
        d = r.height() - 12 * k
        circle = QRectF(r.left() + 130 * k, r.top() + 6 * k, d, d)
        cg = QLinearGradient(circle.topLeft(), circle.bottomRight())
        cg.setColorAt(0, QColor(theme.ACCENT_HOVER))
        cg.setColorAt(1, QColor(theme.ACCENT_PRESSED))
        p.setPen(Qt.NoPen)
        glow = QColor(theme.ACCENT)
        glow.setAlpha(70)
        p.setBrush(glow)
        p.drawEllipse(circle.adjusted(-3, -3, 3, 3))
        p.setBrush(QBrush(cg))
        p.drawEllipse(circle)
        num = QFont()
        num.setPixelSize(int(d * 0.62) if self.number < 10 else int(d * 0.48))
        num.setBold(True)
        p.setFont(num)
        p.setPen(QColor(theme.ON_ACCENT))
        p.drawText(circle, Qt.AlignCenter, str(self.number))
        of = QFont()
        of.setPixelSize(12)
        p.setFont(of)
        p.setPen(QColor(theme.on_bed(theme.TEXT_DIM)))
        p.drawText(QRectF(circle.right() + 10 * k, r.top(), 60, r.height()), Qt.AlignVCenter | Qt.AlignLeft,
                   f"/ {self.total}")
        p.end()


class PlateNumbers(QWidget):
    """The plates' numbers under the badge, a click shows that plate (Benny 22.12): 1..N from left to right, ten
    in a row, the plate shown in the theme's colour. Hidden with one plate. Only the rounds take the mouse: between them the
    3D view is turned and moved as anywhere else."""
    goto = Signal(int)                         # index of the plate to show
    SIZE, GAP, ROW = 30, 8, 10

    def __init__(self, below: int = 0, parent=None):
        super().__init__(parent)
        self.setObjectName("Overlay")
        self.setLayoutDirection(Qt.LeftToRight)
        self.below = below                     # free room kept under the numbers (the hint line)
        self.buttons: list = []
        self.index, self.total = -1, 0
        self.show_state(0, 1)

    def show_state(self, index: int, total: int):
        if (index, total) == (self.index, self.total):
            return
        self.index, self.total = index, total
        while len(self.buttons) < total:
            k = len(self.buttons)
            b = QToolButton(self)
            b.setText(str(k + 1))
            b.setFixedSize(self.SIZE, self.SIZE)
            b.setCursor(Qt.PointingHandCursor)
            b.setFocusPolicy(Qt.NoFocus)       # the keyboard stays with the 3D view
            b.setToolTip(tr("plates_goto").format(k + 1))
            b.clicked.connect(lambda _=False, i=k: self.goto.emit(i))
            self.buttons.append(b)
        rows = [range(s, min(s + self.ROW, total)) for s in range(0, total, self.ROW)]
        step = self.SIZE + self.GAP
        width = len(rows[0]) * step
        region = QRegion()
        for i, row in enumerate(rows):
            x0 = (width - len(row) * step + self.GAP) // 2
            for j, k in enumerate(row):
                b = self.buttons[k]
                b.move(x0 + j * step, 4 + i * step)
                b.setStyleSheet(self._style(k == index))
                region = region.united(QRegion(b.geometry().adjusted(-2, -2, 2, 2), QRegion.Ellipse))
        for k, b in enumerate(self.buttons):
            b.setVisible(k < total)
        self.setFixedSize(width, 4 + len(rows) * step + self.below)
        self.setMask(region)
        self.setVisible(total > 1)

    def _style(self, shown: bool) -> str:
        r = self.SIZE // 2
        base = f"border-radius: {r}px; font-size: 14px; font-weight: 700; padding: 0;"
        if shown:
            return (f"QToolButton {{ {base} color: {theme.ON_ACCENT}; border: 2px solid"
                    f" {theme.ACCENT_PRESSED}; background: {_gradient()}; }}")
        return (f"QToolButton {{ {base} color: {theme.TEXT}; border: 1px solid {theme.BORDER_HOVER};"
                f" background: {theme.SURFACE_2}; }}"
                f" QToolButton:hover {{ border: 2px solid {theme.ACCENT}; background: {theme.SURFACE_3}; }}")


def debounce(parent, ms: int, fn) -> QTimer:
    t = QTimer(parent)
    t.setSingleShot(True)
    t.setInterval(ms)
    t.timeout.connect(fn)
    return t
