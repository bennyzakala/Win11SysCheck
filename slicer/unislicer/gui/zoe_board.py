"""The day's plates from ZOE (stage 2): every chosen case shared out over plates of the chosen printer, with
room for each part's raft and lift; one column per plate with a small top view in case colours; a case is
dragged (or moved from its menu) to another plate and checked at once - it moves only when it fits. The
board is kept for the day (QSettings), so plate 2 can be loaded when the printer is free; a plate whose
cases were all sent is locked."""
from __future__ import annotations

import datetime as _dt

from PySide6.QtCore import QPointF, QSize, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QFrame, QHBoxLayout, QLabel, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout,
                               QWidget)

from .. import zoe
from . import theme
from .i18n import tr


def plate_bounds(plate) -> tuple:
    if isinstance(plate, (tuple, list)):
        return tuple(float(v) for v in plate[:4])
    return tuple(float(v) for v in plate.bounds)


def plate_size(plate) -> float:
    x0, y0, x1, y1 = plate_bounds(plate)
    return plate.area if hasattr(plate, "area") else (x1 - x0) * (y1 - y0)


class PlateThumb(QWidget):
    """A plate seen from above: each part's outline in its case colour."""

    def __init__(self, board, index: int, width: int = 270):
        super().__init__()
        self.board, self.index = board, index
        self.highlight = None   # files picked in "Move chosen models": drawn bright, the rest faded
        x0, y0, x1, y1 = plate_bounds(board.plate)
        self.scale = width / max(1.0, x1 - x0)
        self.setFixedSize(QSize(width, max(60, int((y1 - y0) * self.scale))))

    def paintEvent(self, _):
        from .. import layout
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        x0, y0, x1, y1 = plate_bounds(self.board.plate)
        s = self.scale
        p.setPen(QPen(QColor(theme.BORDER), 1.5))
        p.setBrush(QBrush(QColor(theme.SURFACE_2)))
        p.drawRoundedRect(1, 1, self.width() - 2, self.height() - 2, 6, 6)

        def pt(x, y):
            # the plate's front is at the bottom; mirrored in a right-to-left window like the 3D view is not
            return QPointF((x - x0) * s, self.height() - (y - y0) * s)
        plate = self.board.plates[self.index]
        lit = self.highlight
        on_top = []
        for case, _part, items in plate["entries"]:
            for o, _k in items:
                chosen = lit is not None and str(o.__dict__.get("zoe_path", "")) in lit
                if chosen:
                    on_top.append((case, o))
                    continue
                col = QColor(self.board.colour(case))
                col.setAlphaF(0.85 if lit is None else 0.22)
                p.setBrush(QBrush(col))
                p.setPen(QPen(QColor("#0d1017"), 1))
                self._draw(p, layout.footprint(o), pt)
        for case, o in on_top:
            p.setBrush(QBrush(QColor(self.board.colour(case))))
            p.setPen(QPen(QColor(theme.TEXT), 2.5))
            self._draw(p, layout.footprint(o), pt)
        p.end()

    @staticmethod
    def _draw(p, shape, pt):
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


class CaseList(QListWidget):
    """A plate's cases; drag one onto another plate's list to move it there."""

    def __init__(self, board, index: int):
        super().__init__()
        self.board, self.index = board, index
        locked = index >= 0 and board.plates[index].get("locked")
        self.setDragEnabled(not locked)
        self.setAcceptDrops(not locked)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def dragEnterEvent(self, e):
        if isinstance(e.source(), CaseList) and e.source() is not self:
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        if isinstance(e.source(), CaseList) and e.source() is not self:
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        src = e.source()
        e.setDropAction(Qt.IgnoreAction)      # the board moves it (or not) and draws itself again
        e.accept()
        if isinstance(src, CaseList) and src is not self and src.currentItem() is not None:
            row = src.currentItem().data(Qt.UserRole)
            QTimer.singleShot(0, lambda: self.board.move(src.index, row, self.index))

    def _menu(self, pos):
        it = self.itemAt(pos)
        if it is None or (self.index >= 0 and self.board.plates[self.index].get("locked")):
            return
        row = it.data(Qt.UserRole)
        m = QMenu(self)
        n = len(self.board.plates)
        for k in range(n):
            if k != self.index and not self.board.plates[k].get("locked"):
                m.addAction(tr("zoe_board_to").format(k + 1), lambda k=k: self.board.move(self.index, row, k))
        if self.index >= 0:
            m.addAction(tr("zoe_board_to_new"), lambda: self.board.move(self.index, row, n))
            if len(zoe.part_paths(self.board.plates[self.index]["entries"][row][2])) > 1:
                m.addAction(theme.icon("move", theme.TEXT, 16), tr("zoe_board_move_files") + "…",
                            lambda: self.board.ask_move_files(self.index, row))
        m.addSeparator()
        m.addAction(theme.icon("x", theme.DANGER, 16), tr("zoe_board_remove_case"),
                    lambda: self.board.remove_case(self.index, row))
        m.exec(self.mapToGlobal(pos))


class ZoeBoard(QDialog):
    def __init__(self, dialog, plates: list, unplaced: list, plate, options, border: float, lift: float,
                 max_z: float, title: str):
        super().__init__(dialog)
        self.dlg = dialog
        self.plates, self.unplaced = plates, unplaced
        self.plate, self.options = plate, options
        self.border, self.lift, self.max_z = border, lift, max_z
        self.area = plate_size(plate)
        self._colours: dict[str, str] = {}
        self._colour_all()
        self.setWindowTitle(tr("zoe_board_title"))
        # a window of its own: full screen and minimise like any other (Benny 14.12)
        self.setWindowFlags(Qt.Window | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)
        self.resize(1280, 760)
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.bar = bar = QLabel(title)
        bar.setTextFormat(Qt.RichText)
        top.addWidget(bar)
        top.addStretch(1)
        self.summary = QLabel("")
        self.summary.setObjectName("Faint")
        top.addWidget(self.summary)
        lay.addLayout(top)
        self.hint = hint = QLabel(tr("zoe_board_hint").format(f"{border:g}", f"{lift:g}") if (border or lift)
                      else tr("zoe_board_hint_none"))
        hint.setObjectName("Faint")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        self.message = QLabel("")
        self.message.setWordWrap(True)
        lay.addWidget(self.message)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.viewport().installEventFilter(self)     # the mouse wheel goes from plate to plate
        lay.addWidget(self.scroll, 1)
        bot = QHBoxLayout()
        self.clear_btn = QPushButton(theme.icon("trash", theme.DANGER, 16), tr("zoe_board_clear"))
        self.clear_btn.setToolTip(tr("zoe_board_clear_tip"))
        self.clear_btn.clicked.connect(lambda: self.clear(ask=True))
        bot.addWidget(self.clear_btn)
        bot.addStretch(1)
        rtl = self.layoutDirection() == Qt.RightToLeft
        self.cards: list[QFrame] = []
        self._at = 0
        self.prev_btn = QPushButton(theme.icon("chevron" if rtl else "chevron_left", theme.TEXT, 16), "")
        self.next_btn = QPushButton(theme.icon("chevron_left" if rtl else "chevron", theme.TEXT, 16), "")
        for b, step, tip in ((self.prev_btn, -1, "zoe_board_prev"), (self.next_btn, 1, "zoe_board_next")):
            b.setFixedSize(QSize(36, 30))
            b.setToolTip(tr(tip))
            b.clicked.connect(lambda _=False, step=step: self.step(step))
            bot.addWidget(b)
        bot.addStretch(1)
        self.to_main_btn = QPushButton(theme.icon("layers", theme.TEXT, 16), tr("zoe_to_main"))
        self.to_main_btn.setToolTip(tr("zoe_to_main_tip"))
        self.to_main_btn.clicked.connect(self.to_main)
        bot.addWidget(self.to_main_btn)
        close = QPushButton(tr("close"))
        close.clicked.connect(self.accept)
        bot.addWidget(close)
        lay.addLayout(bot)
        self.lists: list[CaseList] = []
        self.load_buttons: list[QPushButton] = []
        self.drop_buttons: list[QPushButton] = []
        self.build()

    def step(self, k: int) -> int:
        """Show the next (k=1) or previous (k=-1) plate; returns the plate now first in view."""
        if not self.cards:
            return 0
        self._at = max(0, min(len(self.cards) - 1, self._at + k))
        bar = self.scroll.horizontalScrollBar()
        card = self.cards[self._at]
        x = card.mapTo(self.scroll.widget(), card.rect().topLeft()).x()
        if self.layoutDirection() == Qt.RightToLeft:
            x = self.scroll.widget().width() - x - card.width()
        bar.setValue(min(bar.maximum(), x - 6))
        return self._at

    def eventFilter(self, obj, ev):
        from PySide6.QtCore import QEvent
        if ev.type() == QEvent.Wheel and obj is self.scroll.viewport():
            bar = self.scroll.horizontalScrollBar()
            if bar.maximum() > 0:
                d = ev.angleDelta()
                delta = d.x() or d.y()
                bar.setValue(bar.value() - delta)
                return True
        return super().eventFilter(obj, ev)

    def _colour_all(self):
        for p in self.plates:
            for c in p["cases"]:
                self.colour(c)
        for c, _, _ in self.unplaced:
            self.colour(c)

    def replan(self, plates: list, unplaced: list, plate, options, border: float, lift: float, max_z: float,
               title: str):
        """A new request from ZOE while the board is open: the same window shows the new plan (no second
        board - Benny 14.12)."""
        self.plates, self.unplaced = plates, unplaced
        self.plate, self.options = plate, options
        self.border, self.lift, self.max_z = border, lift, max_z
        self.area = plate_size(plate)
        self._colour_all()
        self.bar.setText(title)
        self.hint.setText(tr("zoe_board_hint").format(f"{border:g}", f"{lift:g}") if (border or lift)
                          else tr("zoe_board_hint_none"))
        self.message.setText("")
        self.build()
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def colour(self, case: str) -> str:
        if case not in self._colours:
            self._colours[case] = self.dlg.case_colour(case)
        return self._colours[case]

    # ---- drawing ---------------------------------------------------------------------------------------
    def _chip(self, lst: QListWidget, row: int, case: str, part: str, plate: dict | None, items=None):
        r = self.dlg.row_of(case) or {}
        size = tr(_size_key(r.get("size_class", "")))
        text = case + "  ·  " + size
        if part == "main":
            text += "  ·  " + tr("zoe_board_main_note")
        elif part == "dies":
            text = tr("zoe_board_dies").format(case)
        elif part != "all" and items is not None:
            text += "  ·  " + tr("zoe_board_some").format(len(items))
        if plate is not None and case in plate.get("too_tall", []):
            text += "  ·  ⚠ " + tr("zoe_board_tall")
        it = QListWidgetItem(theme.icon("cube", self.colour(case), 16), text)
        it.setData(Qt.UserRole, row)
        it.setToolTip(" ".join(map(str, r.get("teeth", []))))
        lst.addItem(it)

    def build(self):
        old = self.scroll.takeWidget()
        if old is not None:
            old.deleteLater()
        self.lists, self.load_buttons, self.drop_buttons, self.thumbs = [], [], [], []
        self.cards, self._at = [], 0
        host = QWidget()
        row = QHBoxLayout(host)
        row.setAlignment(Qt.AlignTop)
        n = len(self.plates)
        for i, plate in enumerate(self.plates):
            col = QFrame()
            self.cards.append(col)
            col.setObjectName("Card")
            col.setMinimumWidth(300)
            cl = QVBoxLayout(col)
            pct = round(100 * zoe.fill_ratio(plate, self.area, self.border))
            head = QLabel(tr("zoe_board_plate").format(i + 1, n, len(plate["cases"]), pct))
            if plate.get("too_big"):
                head.setText(head.text() + " · ⚠ " + tr("zoe_board_too_big"))
            hl = QHBoxLayout()
            hl.addWidget(head, 1)
            drop = QPushButton(theme.icon("trash", theme.DANGER, 16), "")
            drop.setObjectName("Flat")
            drop.setFixedSize(QSize(28, 28))
            drop.setToolTip(tr("zoe_board_remove_plate_tip"))
            drop.setEnabled(not plate.get("locked"))
            drop.clicked.connect(lambda _=False, i=i: self.remove_plate(i))
            others = [k for k in range(n) if k != i and not self.plates[k].get("locked")]
            shift = QPushButton(theme.icon("move", theme.TEXT, 16), "")
            shift.setObjectName("Flat")
            shift.setFixedSize(QSize(28, 28))
            shift.setToolTip(tr("zoe_board_move_plate_tip"))
            shift.setEnabled(bool(others) and not plate.get("locked"))
            menu = QMenu(shift)
            for k in others:
                menu.addAction(tr("zoe_board_move_plate_to").format(k + 1), lambda i=i, k=k: self.move_plate(i, k))
            shift.setMenu(menu)
            hl.addWidget(shift)
            hl.addWidget(drop)
            self.drop_buttons.append(drop)
            cl.addLayout(hl)
            thumb = PlateThumb(self, i)
            self.thumbs.append(thumb)
            cl.addWidget(thumb, 0, Qt.AlignHCenter)
            lst = CaseList(self, i)
            for k, (case, part, items) in enumerate(plate["entries"]):
                self._chip(lst, k, case, part, plate, items)
            cl.addWidget(lst, 1)
            self.lists.append(lst)
            acts = QHBoxLayout()
            load = QPushButton(theme.icon("download", None, 16), tr("zoe_board_load").format(i + 1))
            load.setObjectName("Primary")
            load.setEnabled(not plate.get("locked"))
            load.clicked.connect(lambda _=False, i=i: self.load(i))
            acts.addWidget(load)
            self.load_buttons.append(load)
            tag = QLabel(self._tag(plate))
            tag.setObjectName("Faint")
            acts.addWidget(tag, 1)
            cl.addLayout(acts)
            row.addWidget(col)
        if self.unplaced:
            col = QFrame()
            col.setObjectName("Card")
            col.setMinimumWidth(260)
            cl = QVBoxLayout(col)
            cl.addWidget(QLabel(tr("zoe_board_unplaced") + f" ({len(self.unplaced)})"))
            lst = CaseList(self, -1)
            lst.setAcceptDrops(False)
            for k, (case, part, items) in enumerate(self.unplaced):
                self._chip(lst, k, case, part, None, items)
            cl.addWidget(lst, 1)
            self.lists.append(lst)
            place = QPushButton(theme.icon("arrange", theme.TEXT, 16), tr("zoe_board_place"))
            place.clicked.connect(self.place)
            cl.addWidget(place)
            row.addWidget(col)
        row.addStretch(1)
        self.scroll.setWidget(host)
        cases = {c for p in self.plates for c in p["cases"]} | {c for c, _, _ in self.unplaced}
        self.summary.setText(tr("zoe_board_sum").format(len(cases), n, len(self.unplaced)))
        self.clear_btn.setEnabled(any(not p.get("locked") for p in self.plates) or bool(self.unplaced))

    def _tag(self, plate: dict) -> str:
        if plate.get("locked"):
            return tr("zoe_board_locked")
        if plate.get("loaded"):
            return tr("zoe_board_loaded").format(plate["loaded"])
        return tr("zoe_board_waiting")

    # ---- actions ---------------------------------------------------------------------------------------
    def _say(self, text: str, ok: bool):
        self.message.setStyleSheet(f"color: {theme.SUCCESS if ok else theme.DANGER};")
        self.message.setText(text)

    def move(self, src: int, row: int, dst: int) -> bool:
        """Move a case to another plate (``dst == len(plates)`` = a new one); from "not placed" (src -1) it
        goes onto the plate when it fits."""
        if src == -1:
            if not (0 <= row < len(self.unplaced)):
                return False
            entry = self.unplaced[row]
            if dst == len(self.plates):
                self.plates.append({"entries": []})
            target = self.plates[dst]
            objs = zoe.plate_objects(target) + [o for o, _ in entry[2]]
            if target.get("locked") or not zoe.fits(objs, self.plate, self.options, False):
                if not target["entries"]:
                    self.plates.pop(dst)
                else:
                    zoe.fits(zoe.plate_objects(target), self.plate, self.options, False)
                self._say(tr("zoe_board_no_fit").format(entry[0], dst + 1), False)
                return False
            self.unplaced.pop(row)
            target["entries"].append(entry)
            zoe.refresh_plate(target, self.lift, self.max_z)
            ok = True
        else:
            case = self.plates[src]["entries"][row][0] if 0 <= src < len(self.plates) and \
                0 <= row < len(self.plates[src]["entries"]) else ""
            ok = zoe.move_entry(self.plates, src, row, dst, self.plate, self.options, self.lift, self.max_z)
            if not ok:
                self._say(tr("zoe_board_no_fit").format(case, dst + 1), False)
                return False
            entry = (case,)
        where = next((k for k, p in enumerate(self.plates) if any(c == entry[0] for c, _, _ in p["entries"])), dst)
        self._say(tr("zoe_board_moved").format(entry[0], where + 1), True)
        self.save()
        self.build()
        return ok

    def move_files(self, src: int, row: int, paths, dst: int) -> bool:
        """Move the chosen models (files) of a case to another plate; the rest of the case stays."""
        if not (0 <= src < len(self.plates)) or not (0 <= row < len(self.plates[src]["entries"])):
            return False
        case = self.plates[src]["entries"][row][0]
        if not zoe.move_files(self.plates, src, row, paths, dst, self.plate, self.options, self.lift, self.max_z):
            self._say(tr("zoe_board_no_fit").format(case, dst + 1), False)
            return False
        self._say(tr("zoe_board_files_moved").format(len(paths), case, dst + 1), True)
        self.save()
        self.build()
        return True

    def ask_move_files(self, src: int, row: int):
        """Which models of the case, to which plate."""
        from PySide6.QtWidgets import QCheckBox, QComboBox, QDialogButtonBox
        case, _part, items = self.plates[src]["entries"][row]
        d = QDialog(self)
        d.setWindowTitle(tr("zoe_board_move_files"))
        lay = QVBoxLayout(d)
        lay.addWidget(QLabel(tr("zoe_board_pick_files").format(case)))
        # the plate again, in the window (it covers the board): the ticked models stand out
        preview = PlateThumb(self, src, 300)
        preview.highlight = set()
        lay.addWidget(preview, 0, Qt.AlignHCenter)
        self._files_preview = preview
        thumb = self.thumbs[src] if src < len(self.thumbs) else None
        boxes = []

        def lit():
            on = {b.property("path") for b in boxes if b.isChecked()}
            for t in (preview, thumb):
                if t is not None:
                    t.highlight = on if (t is preview or on) else None
                    t.update()
        for path in zoe.part_paths(items):
            b = QCheckBox("\u2066" + path.replace("\\", "/").rsplit("/", 1)[-1] + "\u2069")
            b.setProperty("path", path)
            b.toggled.connect(lambda _on: lit())
            lay.addWidget(b)
            boxes.append(b)
        to = QComboBox()
        for k in range(len(self.plates)):
            if k != src and not self.plates[k].get("locked"):
                to.addItem(tr("zoe_board_to").format(k + 1), k)
        to.addItem(tr("zoe_board_to_new"), len(self.plates))
        lay.addWidget(to)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        lay.addWidget(bb)
        self._files_dialog = d
        ok = d.exec() == QDialog.Accepted
        if thumb is not None:
            thumb.highlight = None
            thumb.update()
        if not ok:
            return False
        chosen = [b.property("path") for b in boxes if b.isChecked()]
        return bool(chosen) and self.move_files(src, row, chosen, to.currentData())

    def move_plate(self, src: int, dst: int) -> bool:
        """Everything on plate ``src`` onto plate ``dst`` (only when it all fits there)."""
        if not zoe.move_plate(self.plates, src, dst, self.plate, self.options, self.lift, self.max_z):
            self._say(tr("zoe_board_plate_no_fit").format(src + 1, dst + 1), False)
            return False
        self._say(tr("zoe_board_plate_moved").format(src + 1, dst + 1), True)
        self.save()
        self.build()
        return True

    def _untick(self, cases):
        """Cases taken off the board are no longer chosen in ZOE's list (else they would come back)."""
        for c in cases:
            r = self.dlg.row_of(c)
            if r is not None:
                r["checked"] = False
        if hasattr(self.dlg, "_fill"):
            self.dlg._fill()

    def remove_case(self, src: int, row: int) -> bool:
        """Take a case off the board - all of it, also its dies on another plate; a plate left empty goes.
        Never from a locked (sent) plate."""
        if src == -1:
            if not (0 <= row < len(self.unplaced)):
                return False
            case = self.unplaced[row][0]
        else:
            if not (0 <= src < len(self.plates)) or not (0 <= row < len(self.plates[src]["entries"])):
                return False
            if self.plates[src].get("locked"):
                return False
            case = self.plates[src]["entries"][row][0]
        self.unplaced = [e for e in self.unplaced if e[0] != case]
        for p in self.plates:
            if not p.get("locked") and any(e[0] == case for e in p["entries"]):
                p["entries"] = [e for e in p["entries"] if e[0] != case]
                zoe.refresh_plate(p, self.lift, self.max_z)
        self.plates[:] = [p for p in self.plates if p["entries"] or p.get("locked")]
        self._untick([case])
        self._say(tr("zoe_board_removed").format(case), True)
        self.save()
        self.build()
        return True

    def remove_plate(self, i: int) -> bool:
        """Delete a plate: its cases go to "not placed" (nothing is lost). Never a locked (sent) plate."""
        if not (0 <= i < len(self.plates)) or self.plates[i].get("locked"):
            return False
        plate = self.plates.pop(i)
        cases = list(dict.fromkeys(e[0] for e in plate["entries"]))
        items = {c: [] for c in cases}
        for e in plate["entries"]:
            items[e[0]] += list(e[2])
        for p in self.plates:                      # a case split over plates (its dies): all of it waits
            if p.get("locked"):
                continue
            mine = [e for e in p["entries"] if e[0] in items]
            if mine:
                for e in mine:
                    items[e[0]] += list(e[2])
                p["entries"] = [e for e in p["entries"] if e[0] not in items]
                zoe.refresh_plate(p, self.lift, self.max_z)
        have = {e[0] for e in self.unplaced}
        self.unplaced += [(c, zoe.part_of(items[c]), items[c]) for c in cases if c not in have]
        self.plates[:] = [p for p in self.plates if p["entries"] or p.get("locked")]
        self._say(tr("zoe_board_plate_removed").format(i + 1, len(plate["cases"])), True)
        self.save()
        self.build()
        return True

    def clear(self, ask: bool = False) -> bool:
        """Clear the board: every plate not yet sent, and "not placed", go; their cases are no longer chosen.
        Sent (locked) plates stay."""
        gone = [e[0] for p in self.plates if not p.get("locked") for e in p["entries"]] + [e[0] for e in self.unplaced]
        if not gone:
            return False
        if ask and QMessageBox.question(self, tr("zoe_board_clear"),
                                        tr("zoe_board_clear_ask").format(len(set(gone)))) != QMessageBox.Yes:
            return False
        self.plates[:] = [p for p in self.plates if p.get("locked")]
        self.unplaced = []
        self._untick(dict.fromkeys(gone))
        self._say(tr("zoe_board_cleared").format(len(set(gone))), True)
        self.save()
        self.build()
        return True

    def place(self):
        left = zoe.place_rest(self.plates, list(self.unplaced), self.plate, self.options, self.lift, self.max_z)
        self.unplaced = left
        if left:
            self._say(tr("zoe_board_no_fit").format(", ".join(c for c, _, _ in left), "-"), False)
        self.save()
        self.build()

    def load(self, i: int):
        plate = self.plates[i]
        label = f"{i + 1}/{len(self.plates)}"
        if self.dlg.load_entries([(e[0], zoe.entry_key(e)) for e in plate["entries"]], label):
            plate["loaded"] = _dt.datetime.now().strftime("%H:%M")
            self.dlg.lock_sent(self.plates)
            self.save()
            self.build()

    def to_main(self) -> list:
        """Every plate of the day not loaded yet goes to the main window's plates, each on a plate of its own
        (the plate shown first when it is empty); the board then closes. The main window's plate indexes."""
        mw = self.dlg.mw
        went = []
        for i, plate in enumerate(self.plates):
            if plate.get("loaded") or plate.get("locked") or not plate.get("entries"):
                continue
            here = [o for o in mw.objects if o.role != "cutter"]
            k = mw.plate_index() if not here and not went else mw.add_plate(show=False)
            mw.switch_plate(k)
            label = f"{i + 1}/{len(self.plates)}"
            if self.dlg.load_entries([(e[0], zoe.entry_key(e)) for e in plate["entries"]], label):
                plate["loaded"] = _dt.datetime.now().strftime("%H:%M")
                went.append(k)
        if went:
            self.dlg.lock_sent(self.plates)
            self.save()
            mw.switch_plate(went[0])
            self.accept()
        return went

    def save(self):
        self.dlg.save_plan(self.plates)


def _size_key(size: str) -> str:
    from .zoe_dialog import SIZE_KEYS
    return SIZE_KEYS.get(size, "zoe_s_unknown")
