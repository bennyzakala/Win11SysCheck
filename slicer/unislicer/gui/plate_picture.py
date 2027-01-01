"""A sent plate seen from above, for ZOE's and UniSlicer Go's printer cards: each case's parts in its colour,
its order number written on it. Drawn on a QImage (no window), so it can be made off the window's thread."""
from __future__ import annotations

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QImage, QPainter, QPainterPath, QPen

BACK = "#161a22"
PLATE = "#222834"
EDGE = "#3a4252"
NO_PRINT, NO_PRINT_EDGE = "#3a2328", "#7a3c45"       # where a round tray takes no models (the J5)


def render(groups: list, bounds: tuple, width: int = 720, fmt: str = "PNG", quality: int = -1,
           legend: bool = True, colours: tuple | None = None, scale: float = 1.0, region=None,
           hole: float = 0.0) -> bytes:
    """``groups`` = [(label, colour, [shapely polygons in plate mm])], ``bounds`` = (x0, y0, x1, y1) of the
    plate. The plate's front is at the bottom (as on the board). ``colours`` = (behind the plate, the plate, its
    edge): the window's card gives its theme's; the picture sent to ZOE and Go keeps the dark ones. ``scale``: the same picture with that
    many times the pixels each way (Go on a phone: 720 pixels were blurred, Benny 31.12). ``region`` = a round
    tray's printable area (``scene.plate_region``), ``hole`` = the diameter of the hole in its middle: the tray is
    drawn round, the part that takes no models in red."""
    back, face, edge = colours or (BACK, PLATE, EDGE)
    x0, y0, x1, y1 = (float(v) for v in bounds)
    pad = 8
    s = (width - 2 * pad) / max(1.0, x1 - x0)
    plate_h = int((y1 - y0) * s) + 2 * pad
    font = QFont()
    font.setPixelSize(max(11, min(16, int(width / 46))))
    font.setBold(True)
    line = font.pixelSize() + 10
    cols = 2 if width >= 480 else 1
    legend_h = ((len(groups) + cols - 1) // cols) * line + 8 if groups and legend else 0
    height = plate_h + legend_h
    img = QImage(round(width * scale), round(height * scale), QImage.Format_ARGB32)
    img.fill(QColor(back))
    p = QPainter(img)
    p.scale(scale, scale)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor(edge), 2))
    p.setBrush(QBrush(QColor(face)))
    whole = QRectF(pad, pad, width - 2 * pad, plate_h - 2 * pad)
    if region is None:
        p.drawRoundedRect(whole, 8, 8)

    def pt(x, y):
        return QPointF(pad + (x - x0) * s, plate_h - pad - (y - y0) * s)

    if region is not None:
        p.setPen(QPen(QColor(NO_PRINT_EDGE), 1))
        p.setBrush(QBrush(QColor(NO_PRINT)))
        p.drawEllipse(whole)
        path = QPainterPath()
        path.setFillRule(Qt.OddEvenFill)
        for poly in getattr(region, "geoms", [region]):
            for ring in (poly.exterior, *poly.interiors):
                pts = list(ring.coords)
                path.moveTo(pt(*pts[0][:2]))
                for q in pts[1:]:
                    path.lineTo(pt(*q[:2]))
                path.closeSubpath()
        p.setPen(QPen(QColor(edge), 2))
        p.setBrush(QBrush(QColor(face)))
        p.drawPath(path)
        if hole > 0:
            p.setBrush(QBrush(QColor(back)))
            p.drawEllipse(whole.center(), hole / 2 * s, hole / 2 * s)

    labels = []
    for label, colour, shapes in groups:
        col = QColor(colour)
        col.setAlphaF(0.9)
        p.setBrush(QBrush(col))
        p.setPen(QPen(QColor("#0d1017"), 1))
        for shape in shapes:
            biggest = None
            for poly in getattr(shape, "geoms", [shape]):
                if poly.is_empty or not hasattr(poly, "exterior"):
                    continue
                path = QPainterPath()
                pts = list(poly.exterior.coords)
                path.moveTo(pt(*pts[0][:2]))
                for q in pts[1:]:
                    path.lineTo(pt(*q[:2]))
                path.closeSubpath()
                p.drawPath(path)
                if biggest is None or poly.area > biggest.area:
                    biggest = poly
            if biggest is not None and label:    # the order number on every model (Benny 14.12), inside it
                c = biggest.representative_point()
                bx0, by0, bx1, by1 = biggest.bounds
                labels.append((label, pt(c.x, c.y), (bx1 - bx0) * s))
    from PySide6.QtGui import QFontMetrics
    taken = []
    for label, at, room in labels:               # on top of every shape; never on another label
        size = font.pixelSize()
        f = QFont(font)
        while size > 9 and QFontMetrics(f).horizontalAdvance(label) + 10 > max(room, 1):
            size -= 1                            # a small model (a die): a smaller number
            f.setPixelSize(size)
        p.setFont(f)
        fm = p.fontMetrics()
        w, h = fm.horizontalAdvance(label) + 8, fm.height() + 2
        box = QRectF(at.x() - w / 2, at.y() - h / 2, w, h)
        box.moveLeft(min(max(box.left(), 2), width - w - 2))
        box.moveTop(min(max(box.top(), 2), plate_h - h - 2))
        for _ in range(8):
            hit = next((t for t in taken if t.intersects(box)), None)
            if hit is None:
                break
            box.moveTop(hit.bottom() + 2 if hit.bottom() + h + 2 < plate_h else hit.top() - h - 2)
        taken.append(QRectF(box))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(QColor(0, 0, 0, 170)))
        p.drawRoundedRect(box, 5, 5)
        p.setPen(QPen(QColor("#ffffff")))
        p.drawText(box, Qt.AlignCenter, label)
    p.setFont(font)
    fm = p.fontMetrics()
    col_w = (width - 2 * pad) / cols                 # the legend: each case's colour and number
    for i, (label, colour, _shapes) in enumerate(groups if legend else []):
        x = pad + (i % cols) * col_w
        y = plate_h + 4 + (i // cols) * line
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(QColor(colour)))
        p.drawRoundedRect(QRectF(x + 2, y + (line - 14) / 2, 14, 14), 3, 3)
        p.setPen(QPen(QColor("#e8ecf3")))
        p.drawText(QRectF(x + 24, y, col_w - 28, line), Qt.AlignVCenter | Qt.AlignLeft,
                   fm.elidedText(label, Qt.ElideRight, int(col_w - 28)))
    p.end()
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, fmt, quality)
    buf.close()
    return bytes(data)
