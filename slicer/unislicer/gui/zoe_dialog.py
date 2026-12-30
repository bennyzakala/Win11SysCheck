"""Jobs from ZOE: the day's cases from ZOE's manifest, filtered by department (MODEL on when it opens), checked
before loading, planned over plates for the chosen printer, and loaded straight from the server - no download.
What was loaded or sent is written to UniSlicer's own status folder for ZOE to show (unislicer.zoe)."""
from __future__ import annotations

import copy
import datetime as _dt
import json
import os

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QFrame, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                               QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .. import part_pictures, zoe
from ..history import boxes_of, in_names
from . import theme
from .i18n import tr
from .window_pills import Shrinks

DEFAULT_DEPARTMENTS = ("MODEL",)          # the lab's choice (2026-12-09): models first, the rest by a click
KIND_KEYS = {"model": "zoe_k_model", "antag": "zoe_k_antag", "die": "zoe_k_die", "tissue": "zoe_k_tissue",
             "modelbase": "zoe_k_modelbase", "modeldie": "zoe_k_die", "modelgingiva": "zoe_k_tissue",
             "denture_print": "zoe_k_denture", "denture_monoblock": "zoe_k_monoblock",
             "denture_shell": "zoe_k_shell", "splint": "zoe_k_splint", "crown": "zoe_k_crown"}
SIZE_KEYS = {"units_or_bridge_up_to_4": "zoe_s_units", "half_jaw": "zoe_s_half", "full_jaw": "zoe_s_full"}
WARN_KEYS = {"broken": "zoe_w_broken", "ambiguous": "zoe_w_ambiguous", "no_fixed": "zoe_w_no_fixed",
             "none": "zoe_w_none"}
GREY, AMBER = QColor("#7f8796"), QColor("#f0b44c")
GREEN, RED = QColor("#5fd39a"), QColor("#ff7b7b")


def roots(store) -> tuple[str, str]:
    return (str(store.value("zoe_root", "") or "") or zoe.DEFAULT_ROOT,
            str(store.value("zoe_status", "") or "") or zoe.DEFAULT_STATUS)


def _manifest(root: str, day):
    """ZOE's list of that day, or the ZoeError that says why there is none: handed over, since an error raised on a
    background thread is written down as a fault of the program."""
    try:
        return zoe.read_manifest(root, day)
    except zoe.ZoeError as e:
        return e


def parts_text(parts: list) -> str:
    bits = []
    for kind, n in zoe.parts_summary(parts).items():
        name = tr(KIND_KEYS.get(kind, "zoe_k_other"))
        bits.append(name if n == 1 else f"{n} × {name}")
    return " · ".join(bits)


def _ltr(text: str) -> str:
    """A Latin name such as "LS+" kept in its own order inside a right-to-left table."""
    return "\u2066" + text + "\u2069" if text else ""


def _norm(text: str) -> str:
    return "".join(ch for ch in str(text).lower() if ch.isalnum() or ch == "+")


def _area(group) -> float:
    """Sort key: the biggest case first (packs best)."""
    return -sum(float(o.world_size()[0] * o.world_size()[1]) for o, _ in group[1])


def kind_key(part: dict) -> str:
    return KIND_KEYS.get(part.get("kind") or "", "zoe_k_other")


class _Ready(QObject):
    path = Signal(str)                       # from the picture threads to the window's


class _Choice:
    """What the 3D window needs to tick the models of a case (gui/model_window.py ``choose``)."""

    def __init__(self, dlg, r: dict):
        self.dlg, self.r = dlg, r
        self.parts: list = []                # the part each shown model was read from

    def label(self, i: int) -> str:
        name = os.path.splitext(self.parts[i]["path"].replace("\\", "/").rsplit("/", 1)[-1])[0]
        return tr(kind_key(self.parts[i])) + " · " + _ltr(name if len(name) <= 14 else "…" + name[-13:])

    def on(self, i: int) -> bool:
        return any(self.parts[i] is p for p in self.dlg.picked(self.r))

    def set(self, i: int, on: bool) -> None:
        self.dlg._tick_part(self.r, self.parts[i], on)

    def load(self) -> None:
        self.dlg.load_case(self.r)


class _PartCard(QFrame):
    """One model of an opened case: its tick, picture and the end of its file name."""

    def __init__(self, part: dict, on: bool, ticked, look, parent=None, label: str = ""):
        super().__init__(parent)
        self.part = part
        self.setObjectName("PartCard")
        self.setFixedSize(152, 168)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(7, 6, 7, 6)
        lay.setSpacing(2)
        self.tick = QCheckBox(label or tr(kind_key(part)))
        self.tick.setChecked(on)
        lay.addWidget(self.tick)
        self.pic = QLabel("…")
        self.pic.setAlignment(Qt.AlignCenter)
        self.pic.setCursor(Qt.PointingHandCursor)
        self.pic.setToolTip(tr("mv_tip"))
        self.pic.setStyleSheet("background: transparent;")
        self.pic.mousePressEvent = lambda _e: look(self.part)
        self._fade = QGraphicsOpacityEffect(self.pic)
        self.pic.setGraphicsEffect(self._fade)
        lay.addWidget(self.pic, 1)
        name = os.path.splitext(part["path"].replace("\\", "/").rsplit("/", 1)[-1])[0]
        text = QLabel(_ltr(name if len(name) <= 20 else "…" + name[-19:]))
        text.setObjectName("Faint")
        text.setAlignment(Qt.AlignCenter)
        text.setToolTip(_ltr(name))
        lay.addWidget(text)
        self.show_on(on)
        self.tick.toggled.connect(lambda v: ticked(self.part, v))

    def show_on(self, on: bool) -> None:
        self.tick.blockSignals(True)
        self.tick.setChecked(on)
        self.tick.blockSignals(False)
        self._fade.setOpacity(1.0 if on else 0.4)
        self.setStyleSheet("QFrame#PartCard { background: transparent; border-radius: 10px; border: %s; }"
                           % (f"2px solid {theme.ACCENT}" if on else "1px solid rgba(128,128,128,110)"))

    def show_picture(self, pic) -> None:
        if pic is None:
            self.pic.setText("—")
            self.pic.setToolTip(tr("zoe_no_picture"))
            return
        h, w = pic.shape[:2]
        img = QImage(pic.tobytes(), w, h, w * 4, QImage.Format_RGBA8888).copy()
        self.pic.setPixmap(QPixmap.fromImage(img).scaled(QSize(132, 96), Qt.KeepAspectRatio, Qt.SmoothTransformation))


ARROW, PICTURE = 9, 10                       # the last columns of the table, shown right after the tick
BOX = 12                                     # the box's number, when the file names have it
DAY = 11                                     # which day's list a case is from, shown with "All dates" only
ALL_DAYS = "all"
MOST_ROWS = 300                              # of all dates, the newest: more are found by the search


class ZoeDialog(Shrinks, QDialog):
    def __init__(self, window, parent=None, today: _dt.date | None = None, every_day: bool = False):
        """``every_day``: opens on "All dates" (Benny 30.12), not on today's list."""
        super().__init__(parent or window)
        self.mw = window
        self.store = window.store
        self.setWindowTitle(tr("zoe_title"))
        self.setWindowFlags(Qt.Window | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)
        room = self.screen().availableSize()
        self.resize(min(1330, int(room.width() * 0.95)), min(860, int(room.height() * 0.9)))
        self.rows: list[dict] = []
        self.pristine: dict = {}
        self.order: dict = {}
        self.status: dict = {}
        self.plates: list[dict] = []
        self.more = 0                         # cases found that the list has no room for (all dates)
        self._state_before: str | None = None        # the state filter before "All dates" set it to all
        self.planned_for: tuple = ()
        self.opened: set = set()              # cases whose models are shown one by one
        self._alone, self._alone_shut = None, False        # the one case the search found; closed again by hand
        self.lines: list = []                 # what each table row is: (case row, its models' row?)
        self._cards: dict = {}                # case -> its models' cards
        self._ready = _Ready(self)
        self._ready.path.connect(self._picture_ready)
        self.pics = part_pictures.Maker(self._ready.path.emit)
        today = self.made_on = today or _dt.date.today()
        lay = QVBoxLayout(self)

        src = QHBoxLayout()
        self.source = QLabel("")
        self.source.setObjectName("Faint")
        self.source.setWordWrap(True)
        src.addWidget(self.source, 1)
        folders = QPushButton(theme.icon("open", theme.TEXT, 16), tr("zoe_folders") + "…")
        folders.clicked.connect(self._choose_folders)
        src.addWidget(folders)
        lay.addLayout(src)

        top = QHBoxLayout()
        top.addWidget(QLabel(tr("zoe_day")))
        self.day = QComboBox()
        self.day.addItem(tr("zoe_all_days"), ALL_DAYS)
        for i in range(8):
            d = today - _dt.timedelta(days=i)
            self.day.addItem(d.strftime("%d.%m.%Y") + (" " + tr("zoe_today") if i == 0 else ""), d)
        self.day.setCurrentIndex(0 if every_day else 1)      # all dates / today
        self.day.currentIndexChanged.connect(self.reload)
        top.addWidget(self.day)
        top.addSpacing(12)
        top.addWidget(QLabel(tr("zoe_department")))
        self.dept_box = QHBoxLayout()
        top.addLayout(self.dept_box)
        self.dept_checks: dict[str, QCheckBox] = {}
        top.addSpacing(12)
        top.addWidget(QLabel(tr("zoe_state")))
        self.state = QComboBox()
        self.state.addItem(tr("zoe_state_ready"), "ready")
        self.state.addItem(tr("hist_all"), "all")
        self.state.currentIndexChanged.connect(self._fill)
        top.addWidget(self.state)
        top.addSpacing(12)
        top.addWidget(QLabel(tr("zoe_kind")))
        self.kind = QComboBox()
        self.kind.setToolTip(tr("zoe_kind_tip"))
        self.kind.addItem(tr("hist_all"), "")
        self.kind.currentIndexChanged.connect(self._kind_picked)
        top.addWidget(self.kind)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("zoe_search"))
        self.search.textChanged.connect(self._fill)
        top.addWidget(self.search, 1)
        lay.addLayout(top)

        cols = ["", tr("hist_c_case"), tr("zoe_c_department"), tr("hist_c_kind"), tr("zoe_c_teeth"),
                tr("zoe_c_parts"), tr("zoe_c_state"), tr("zoe_c_hint"), tr("zoe_c_note"), "", tr("hist_c_pic"), tr("zoe_day").rstrip(":"), tr("zoe_c_box")]
        self.table = QTableWidget(0, len(cols))
        self.table.setHorizontalHeaderLabels(cols)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for c, w in enumerate((34, 130, 80, 100, 110, 260, 90, 110, 100, 74, 96, 90, 64)):
            self.table.setColumnWidth(c, w)
        self.table.horizontalHeader().moveSection(ARROW, 1)
        self.table.horizontalHeader().moveSection(PICTURE, 2)
        self.table.horizontalHeader().moveSection(DAY, 4)
        self.table.horizontalHeader().moveSection(BOX, 4)
        self.table.setIconSize(QSize(78, 54))
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setMouseTracking(True)
        self.table.cellClicked.connect(self._clicked)
        self.table.cellEntered.connect(lambda r, c: self.table.viewport().setCursor(
            Qt.PointingHandCursor if c in (ARROW, PICTURE) else Qt.ArrowCursor))
        self.table.verticalScrollBar().valueChanged.connect(self._ask_pictures)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemChanged.connect(self._ticked)
        # the first column's header ticks every job shown, or clears them all (Benny 14.12)
        self.table.horizontalHeader().sectionClicked.connect(self._tick_all_clicked)
        head = self.table.horizontalHeaderItem(0)
        head.setToolTip(tr("zoe_tick_all"))
        big = head.font()
        big.setPointSizeF(max(big.pointSizeF(), 9) * 1.7)
        head.setFont(big)
        lay.addWidget(self.table, 1)

        card = QFrame()
        card.setObjectName("Card")
        cl = QVBoxLayout(card)
        r1 = QHBoxLayout()
        r1.addWidget(QLabel(tr("hist_printer")))
        self.printer = QComboBox()
        self.printer.setMinimumWidth(330)
        self.printer.currentIndexChanged.connect(self._printer_picked)
        r1.addWidget(self.printer)
        r1.addWidget(QLabel(tr("hist_material")))
        self.material = QComboBox()
        self.material.setMinimumWidth(220)
        self.material.currentIndexChanged.connect(self._material_picked)
        r1.addWidget(self.material)
        self.check_btn = QPushButton(theme.icon("arrange", theme.TEXT, 16), tr("zoe_check"))
        self.check_btn.clicked.connect(lambda: self.plan(max_plates=1))
        r1.addWidget(self.check_btn)
        self.split = QCheckBox(tr("zoe_split_dies"))
        self.split.setChecked(self.store.value("zoe_split_dies", "false") == "true")
        self.split.toggled.connect(lambda on: (self.store.setValue("zoe_split_dies", "true" if on else "false"),
                                               self._forget_plan()))
        r1.addWidget(self.split)
        r1.addStretch(1)
        cl.addLayout(r1)
        r2 = QHBoxLayout()
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setMinimumWidth(330)
        self.bar.setValue(0)
        r2.addWidget(self.bar)
        self.result = QLabel(tr("zoe_result_hint"))
        self.result.setWordWrap(True)
        self.result.setTextFormat(Qt.RichText)
        r2.addWidget(self.result, 1)
        cl.addLayout(r2)
        lay.addWidget(card)

        bot = QHBoxLayout()
        self.load_btn = QPushButton(theme.icon("download", None, 16), tr("zoe_load"))
        self.load_btn.setObjectName("Primary")
        self.load_btn.clicked.connect(lambda: self.load() and self.shrink())
        bot.addWidget(self.load_btn)
        self.plate_pick = QComboBox()
        self.plate_pick.setVisible(False)
        self.plate_pick.currentIndexChanged.connect(self._plate_label)
        bot.addWidget(self.plate_pick)
        self.split_btn = QPushButton(theme.icon("grid", theme.TEXT, 16), tr("zoe_board") + "…")
        self.split_btn.clicked.connect(self.open_board)
        bot.addWidget(self.split_btn)
        self.count = QLabel("")
        self.count.setObjectName("Faint")
        bot.addWidget(self.count)
        bot.addStretch(1)
        close = QPushButton(tr("close"))
        close.clicked.connect(self.accept)
        bot.addWidget(close)
        lay.addLayout(bot)

        self._mirror_printers()
        self.reload()

    # ---- data ------------------------------------------------------------------------------------------
    def current_day(self) -> _dt.date | None:
        """The day whose list is shown; None with "All dates"."""
        day = self.day.currentData()
        return None if day == ALL_DAYS else day

    def select_day(self, day: _dt.date) -> None:
        """Show that day's list (a day older than the last week is added to the choice)."""
        i = next((k for k in range(self.day.count()) if self.day.itemData(k) == day), -1)
        if i < 0:
            self.day.addItem(day.strftime("%d.%m.%Y"), day)
            i = self.day.count() - 1
        if i == self.day.currentIndex():
            self.reload()
        else:
            self.day.setCurrentIndex(i)          # reloads

    def take_request(self, cases: list[str], files: dict | None = None,
                     paths: list[str] | None = None) -> tuple[list[str], list[dict]]:
        """ZOE's "open in UniSlicer": tick exactly these cases (their departments shown) and say why any is not
        taken. The board then plans them with what is already on today's board. ``files``: {sod: [names]} -
        only those files of a case (chosen in ZOE); what was not found is in ``self.missing_files``.
        ``paths``: files with no order number, each a case of its own (inside the Design Finish folder only)."""
        cases, files = zoe.match_request(self.rows, list(cases), files or {})
        refused = []
        for path in paths or []:
            row, why = zoe.file_row(path, roots(self.store)[0])
            if row is None:
                refused.append({"sod": os.path.basename(path), "path": path, "reason": why})
                continue
            if row["sod"] not in self.pristine:
                self.rows.append(row)
                self.pristine[row["sod"]] = copy.deepcopy(row)
                self.order[row["sod"]] = len(self.order)
            if row["sod"] not in cases:
                cases.append(row["sod"])
        if any(r["department"] == zoe.FILE_DEPARTMENT for r in self.rows) and zoe.FILE_DEPARTMENT not in self.dept_checks:
            self._departments(list(self.dept_checks) + [zoe.FILE_DEPARTMENT])
        for r in self.rows:                                  # ZOE's request names what to print: no ticks from before
            for p in r["parts"]:
                p.pop("off", None)
        self.missing_files = zoe.choose_files(self.rows, files)
        saved = self.saved_plan()
        on_board = {c for pl in saved.get("plates") or [] for c, _ in pl} \
            if saved.get("printer") == (self.printer.currentData() or "") else set()
        take, skipped = zoe.request_choice(self.rows, cases, self.status, on_board)
        skipped += refused
        for r in self.rows:
            r["checked"] = r["sod"] in take
            if r["sod"] in take and r["department"] in self.dept_checks:
                self.dept_checks[r["department"]].blockSignals(True)
                self.dept_checks[r["department"]].setChecked(True)
                self.dept_checks[r["department"]].blockSignals(False)
        self._forget_plan()
        self._fill()
        self._suggest_printer()
        return take, skipped

    def reload(self, *_):
        root, status_root = roots(self.store)
        day = self.current_day()
        self.split_btn.setEnabled(day is not None)           # a board belongs to one day
        self.split_btn.setToolTip(tr("zoe_board_one_day") if day is None else "")
        if (day is None) != (self._state_before is not None):          # "search in everything": every state too
            state = "all" if day is None else self._state_before
            self._state_before = self.state.currentData() if day is None else None
            self.state.blockSignals(True)
            self.state.setCurrentIndex(self.state.findData(state))
            self.state.blockSignals(False)
        if day is None:
            self._read_all_days(root, status_root)
            return
        folder = zoe.day_folder(root, day)
        manifest, status = self.mw._in_background(lambda: (_manifest(root, day), zoe.read_status(status_root, day)))
        if self.current_day() != day:                        # another day was chosen meanwhile
            return
        if isinstance(manifest, zoe.ZoeError):
            self.rows = []
            self.source.setText(tr("zoe_err_" + str(manifest)).format(folder))
            self._departments([])
            self._fill()
            return
        self.rows = zoe.job_rows(manifest)
        self.pristine = {r["sod"]: copy.deepcopy(r) for r in self.rows}
        self.order = {r["sod"]: i for i, r in enumerate(self.rows)}
        self.status = status
        when = zoe.local_hhmm(manifest.get("written_at", ""))
        n = sum(1 for r in self.rows if r["resin"])
        self.source.setText(tr("zoe_source").format(day.strftime("%d.%m.%Y"), "⁦" + folder + "⁩", when, n))
        self._departments(zoe.resin_departments(manifest))
        self._kinds()
        self._ticks_of_board()
        self._forget_plan()
        self._fill()
        self._suggest_printer()

    def _read_all_days(self, root: str, status_root: str):
        """Every day's list as one. Nothing is ticked by itself here: an old case may have been printed long ago."""
        self.source.setText(tr("zoe_reading_days"))
        got = self.mw._in_background(lambda: zoe.all_days(root, status_root))
        if self.current_day() is not None:                   # another day was chosen meanwhile
            return
        self.rows, self.status = got["rows"], got["status"]
        for r in self.rows:
            r["checked"] = False
        self.pristine = {r["sod"]: copy.deepcopy(r) for r in self.rows}
        self.order = {r["sod"]: i for i, r in enumerate(self.rows)}
        n, days = sum(1 for r in self.rows if r["resin"]), got["days"]
        text = tr("zoe_source_all").format(len(days), f"{days[-1]:%d.%m.%Y}", f"{days[0]:%d.%m.%Y}", n) if days \
            else tr("zoe_err_missing").format("⁦" + root + "⁩")
        if got["failed"]:
            text += " · ⚠ " + tr("zoe_days_failed").format(", ".join(f"{d:%d.%m.%Y}" for d in got["failed"]))
        self.source.setText(text)
        self._departments(got["departments"], every=True)
        self._kinds()
        self._forget_plan()
        self._fill()

    def back(self):
        """Shown again after it was put aside: cases ZOE listed meanwhile are added and the states read anew; the search,
        the filters and what was ticked stay. The printer and resin are the main window's now."""
        root, status_root = roots(self.store)
        day = self.current_day() or self.made_on
        manifest = self.mw._in_background(lambda: _manifest(root, day))
        if not isinstance(manifest, zoe.ZoeError):
            now, every = zoe.job_rows(manifest), self.tick_state() == "all"
            known = {r.get("case") or r["sod"]: r for r in self.rows if self.day_of(r) == day}
            for r in now:
                old = known.get(r["sod"])
                if old is None:
                    if not every or self.current_day() is None:
                        r["checked"] = False             # a choice was made: a new case does not join it by itself
                    if self.current_day() is None:
                        r["case"], r["day"] = r["sod"], day
                        if r["sod"] in self.pristine:
                            r["sod"] = f"{r['sod']} ({day:%d.%m.%Y})"
                    self.rows.append(r)
                    self.order[r["sod"]] = len(self.order)
                    self.pristine[r["sod"]] = copy.deepcopy(r)
                    continue
                had = {p["path"] for p in self.pristine[old["sod"]]["parts"]}      # a file ZOE added to the case since
                for p in r["parts"]:
                    if p["path"] not in had:
                        p["off"] = not old.get("checked")
                        old["parts"].append(p)
                        self.pristine[old["sod"]]["parts"].append(copy.deepcopy(p))
            if self.current_day() is not None:
                when = zoe.local_hhmm(manifest.get("written_at", ""))
                self.source.setText(tr("zoe_source").format(day.strftime("%d.%m.%Y"), "⁦" + zoe.day_folder(root, day) + "⁩",
                                                            when, sum(1 for r in self.rows if r["resin"])))
            self._kinds()
        self._read_status()
        self._mirror_printers()
        self._forget_plan()
        self._fill()

    def day_of(self, r: dict) -> _dt.date:
        return r.get("day") or self.current_day()

    def _read_status(self):
        """What the lab's computers did with the cases listed, read again."""
        root, day = roots(self.store)[1], self.current_day()
        if day is not None:
            self.status = self.mw._in_background(lambda: zoe.read_status(root, day))
            return
        rows = [r for r in self.rows if r["sod"] in self.status or r.get("loaded_now")]
        days = {r["day"] for r in rows}
        read = self.mw._in_background(lambda: {d: zoe.read_status(root, d) for d in days})
        for r in rows:
            if r["case"] in read[r["day"]]:
                self.status[r["sod"]] = read[r["day"]][r["case"]]

    def _kinds(self):
        """The model types in the day's list, to show only one of them."""
        cur, there = self.kind.currentData(), {kind_key(p) for r in self.rows if r["resin"] for p in r["parts"]}
        self.kind.blockSignals(True)
        self.kind.clear()
        self.kind.addItem(tr("hist_all"), "")
        for key in dict.fromkeys((*KIND_KEYS.values(), "zoe_k_other")):
            if key in there:
                self.kind.addItem(tr(key), key)
        self.kind.setCurrentIndex(max(self.kind.findData(cur), 0))
        self.kind.blockSignals(False)

    def _ticks_of_board(self):
        """A case that stands on the day's board with some of its models only: those are the ones ticked."""
        held = {}
        for plate in self.saved_plan().get("plates") or []:
            for case, part in plate:
                held.setdefault(case, []).append(part)
        for r in self.rows:
            parts = held.get(r["sod"])
            if parts and all(isinstance(x, list) for x in parts):
                there = {f for x in parts for f in x}
                for p in r["parts"]:
                    p["off"] = p["path"] not in there

    def _kind_picked(self, *_):
        self._forget_plan()
        self._fill()

    def _suggest_printer(self):
        """ZOE's printer_hint: when every chosen case names the same printer, pick it (the user may change it)."""
        hints = {r.get("printer_hint", "").strip() for r in self.chosen()}
        if len(hints) != 1 or not next(iter(hints)):
            return
        want = _norm(next(iter(hints)))
        for i in range(self.printer.count()):
            if want and (want in _norm(self.printer.itemText(i)) or want == _norm(str(self.printer.itemData(i)))):
                if i != self.printer.currentIndex():
                    self.printer.setCurrentIndex(i)
                    self.result.setText(tr("zoe_hint_picked").format(self.printer.itemText(i)))
                return

    def row_of(self, case: str) -> dict | None:
        return next((r for r in self.rows if r["sod"] == case), None) or getattr(self, "pristine", {}).get(case)

    def case_colour(self, case: str) -> str:
        """A case keeps one colour all day: its place in ZOE's list."""
        order = getattr(self, "order", {})
        return zoe.case_colour(order.get(case, len(order) + abs(hash(case)) % 7))

    def _departments(self, names: list[str], every: bool = False):
        while self.dept_box.count():
            w = self.dept_box.takeAt(0).widget()
            if w is not None:
                w.hide()                         # gone at once (deleted later, it showed in the corner meanwhile)
                w.deleteLater()
        self.dept_checks = {}
        for name in names:
            c = QCheckBox(tr("zoe_file_dept") if name == zoe.FILE_DEPARTMENT else name)
            c.setChecked(every or name in DEFAULT_DEPARTMENTS)
            c.toggled.connect(self._fill)
            self.dept_box.addWidget(c)
            self.dept_checks[name] = c

    def sent(self, row: dict) -> dict | None:
        """This lab's own record of the case (loaded / sent by a UniSlicer), else None."""
        return self.status.get(row["sod"])

    def visible(self) -> list[dict]:
        on = {n for n, c in self.dept_checks.items() if c.isChecked()}
        text = self.search.text().strip().lower()
        ready_only = self.state.currentData() == "ready"
        everything, more = self.current_day() is None, 0
        out = []
        for r in self.rows:
            if not r["resin"] or r["department"] not in on:
                continue
            if ready_only and (r["status"] not in ("", "ready") or (self.sent(r) or {}).get("status") in zoe.DONE_STATUSES):
                continue
            ticked = everything and r.get("checked")          # of all dates: chosen by one search, still there in the next
            if text and not ticked and text not in r["sod"].lower() and text not in " ".join(map(str, r["teeth"])) \
                    and text not in r.get("box", "").lower() and not in_names(text, self.names_of(r)):
                continue
            if self.kind.currentData() and not self.shown_parts(r):
                continue
            if everything and not ticked and len(out) >= MOST_ROWS:
                more += 1
                continue
            out.append(r)
        self.more = more
        return out

    def names_of(self, r: dict) -> list:
        """The case's files in ZOE's list, also those on a plate already."""
        return [p["path"] for p in r.get("all_parts") or r["parts"]]

    def shown_parts(self, r: dict) -> list:
        """The case's models in the list: all of them, or those of the type chosen above."""
        kind = self.kind.currentData()
        return [p for p in r["parts"] if not kind or kind_key(p) == kind]

    def picked(self, r: dict) -> list:
        """The case's models that go to the plate: ticked, and in the list now."""
        return [p for p in self.shown_parts(r) if not p.get("off")] if r.get("checked") else []

    def _tick_case(self, r: dict, on: bool):
        shown = self.shown_parts(r)
        if on and not r.get("checked"):              # models of another type, not in the list now, are not added with it
            for p in r["parts"]:
                p["off"] = p not in shown
        if on:
            for p in shown:
                p["off"] = False
        r["checked"] = bool(on and shown)

    def _tick_part(self, r: dict, part: dict, on: bool):
        if not r.get("checked"):
            for p in r["parts"]:
                p["off"] = True
        part["off"] = not on
        r["checked"] = any(not p.get("off") for p in r["parts"])
        self._forget_plan()
        self._show_ticks(r)
        self._count()

    def _fill(self, *_):
        self.table.blockSignals(True)
        at = self.table.verticalScrollBar().value()
        rows = self.visible()
        alone = rows[0]["sod"] if len(rows) == 1 and self.search.text().strip() else None
        if alone != self._alone:                     # the search found one case: its models are shown at once
            self._alone, self._alone_shut = alone, False
        self.lines, self._cards = [], {}
        self.table.clearSpans()
        self.table.setRowCount(0)
        for r in rows:
            self.lines.append((r, False))
            if self._is_open(r) and self.shown_parts(r):
                self.lines.append((r, True))
        self.table.setRowCount(len(self.lines))
        hints = boxes = False
        for i, (r, cards) in enumerate(self.lines):
            if cards:
                self._put_cards(i, r)
                continue
            st = self.sent(r) or {}
            done = st.get("status") in zoe.DONE_STATUSES
            failed = st.get("status") == zoe.FAILED
            ended = st.get("status") in ("printed", "checked_ok")
            if "checked" not in r:
                # a print that failed is chosen again, to print it once more
                r["checked"] = (not r["warnings"] and (not st or failed) and r["status"] in ("", "ready")
                                and bool(r["parts"]))
            teeth = " ".join(map(str, r["teeth"])) if len(r["teeth"]) <= 6 else tr("zoe_n_teeth").format(len(r["teeth"]))
            if st:
                state = tr("zoe_st_" + st.get("status", "loaded"))
            else:
                state = tr("zoe_st_ready") if r["status"] in ("", "ready") else r["status"]
            notes = [tr(WARN_KEYS[w]) for w in r["warnings"] if w in WARN_KEYS]
            if r["skipped"]:
                notes.append(tr("zoe_w_skipped").format(len(r["skipped"])))
            if st:
                when = zoe.local_hhmm(st.get("at", "")) if st.get("status") in ("printed", "checked_ok", zoe.FAILED) else ""
                notes.insert(0, " · ".join(x for x in (when, st.get("printer", ""), st.get("plate", ""), st.get("computer", ""),
                                                       '"%s"' % st["note"] if failed and st.get("note") else "") if x))
            hint = r.get("printer_hint", "")
            hints = hints or bool(hint)
            cells = (r.get("case") or r["sod"], r["department"], tr(SIZE_KEYS.get(r["size_class"], "zoe_s_unknown")), teeth,
                     "", state, _ltr(hint), " · ".join(n for n in notes if n),
                     ("▾ " if self._is_open(r) else "▸ ") + tr("zoe_pick") if self.shown_parts(r) else "", "",
                     f"{self.day_of(r):%d.%m.%Y}", r.get("box") or " ".join(boxes_of(self.names_of(r))))
            boxes = boxes or bool(cells[BOX - 1])
            for c, text in enumerate(cells, 1):
                it = QTableWidgetItem(text)
                if c == 6 and (ended or failed):
                    it.setForeground(QBrush(GREEN if ended else RED))
                elif done:
                    it.setForeground(QBrush(GREY))
                elif c == 8 and r["warnings"]:
                    it.setForeground(QBrush(AMBER))
                if c == ARROW:
                    it.setTextAlignment(Qt.AlignCenter)
                    it.setToolTip(tr("zoe_open_tip"))
                self.table.setItem(i, c, it)
            self.table.setRowHeight(i, 60)
            self._put_picture(i, r)
            self._show_ticks(r, i)
        self.table.setColumnHidden(7, not hints)     # ZOE suggests no printer today: no empty column
        self.table.setColumnHidden(BOX, not boxes)
        self.table.setColumnHidden(DAY, self.current_day() is not None)
        self.table.verticalScrollBar().setValue(at)
        self.table.blockSignals(False)
        self._count()
        self._ask_pictures()

    def _show_ticks(self, r: dict, i: int | None = None):
        """The case's tick (some of its models: half), what of it goes to the plate, and its cards."""
        if i is None:
            i = next((k for k, (x, cards) in enumerate(self.lines) if x is r and not cards), None)
            if i is None:
                return
        shown, on = self.shown_parts(r), self.picked(r)
        was = self.table.blockSignals(True)
        tick = QTableWidgetItem()
        tick.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        tick.setCheckState(Qt.Unchecked if not on else Qt.Checked if len(on) == len(shown) else Qt.PartiallyChecked)
        tick.setData(Qt.UserRole, r["sod"])
        self.table.setItem(i, 0, tick)
        text = parts_text(shown)
        if on and len(on) < len(shown):
            text += "   " + tr("zoe_some").format(len(on), len(shown))
        self.table.item(i, 5).setText(text)
        self.table.blockSignals(was)
        for card in self._cards.get(r["sod"], []):
            card.show_on(any(card.part is p for p in on))

    # ---- pictures, and the models of a case one by one (Benny 27.12) ------------------------------------
    def _put_cards(self, i: int, r: dict):
        host = QWidget()
        lay = QGridLayout(host)
        lay.setContentsMargins(40, 4, 12, 8)
        lay.setSpacing(10)
        wide = self._cards_wide = self._cards_in_row()
        on = self.picked(r)
        cards = self._cards[r["sod"]] = []
        for p in self.shown_parts(r):
            card = _PartCard(p, any(p is q for q in on), lambda part, v, r=r: self._tick_part(r, part, v),
                             lambda part, r=r: self.show_models(r, [part]))
            if p["path"] in self.pics.got:
                card.show_picture(self.pics.got[p["path"]])
            lay.addWidget(card, len(cards) // wide, len(cards) % wide)
            cards.append(card)
        lay.setColumnStretch(wide, 1)
        self.table.setSpan(i, 0, 1, self.table.columnCount())
        self.table.setCellWidget(i, 0, host)
        self.table.setRowHeight(i, 4 + 178 * max(1, -(-len(cards) // wide)))

    def _cards_in_row(self) -> int:
        return max(1, (self.table.viewport().width() - 52) // 162)

    def _main_part(self, r: dict) -> dict | None:
        """The model whose picture stands for the case: its largest file."""
        return max(self.shown_parts(r), key=lambda p: int(p.get("size") or 0), default=None)

    def _put_picture(self, i: int, r: dict):
        from .history_dialog import _icon
        it, big = self.table.item(i, PICTURE), self._main_part(r)
        if it is None or big is None or big["path"] not in self.pics.got:
            return
        pic = self.pics.got[big["path"]]
        if pic is None:
            it.setText("—")
        else:
            it.setIcon(_icon(pic, len(self.shown_parts(r)) - 1))
        it.setToolTip(tr("zoe_no_picture" if pic is None else "mv_tip"))

    def _picture_ready(self, path: str):
        was = self.table.blockSignals(True)
        for i, (r, cards) in enumerate(self.lines):
            if cards:
                for card in self._cards.get(r["sod"], []):
                    if card.part["path"] == path:
                        card.show_picture(self.pics.got.get(path))
            elif (self._main_part(r) or {}).get("path") == path:
                self._put_picture(i, r)
        self.table.blockSignals(was)

    def _ask_pictures(self, *_):
        """Only the rows in view, the top one first (the last asked is drawn first)."""
        if not self.isVisible() or not self.lines:
            return
        first = max(self.table.rowAt(0), 0)
        last = self.table.rowAt(self.table.viewport().height() - 1)
        last = len(self.lines) - 1 if last < 0 else last
        for i in range(last, first - 1, -1):
            r, cards = self.lines[i]
            for p in (list(reversed(self.shown_parts(r))) if cards else [self._main_part(r)]):
                if p is not None:
                    self.pics.ask(p)

    def showEvent(self, e):
        super().showEvent(e)
        self._ask_pictures()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self._cards and self._cards_in_row() != self._cards_wide:
            self._fill()                     # more or fewer cards side by side
        self._ask_pictures()

    def done(self, code):
        self.pics.stop()
        super().done(code)

    def closeEvent(self, e):
        self.pics.stop()
        super().closeEvent(e)

    def _clicked(self, row: int, col: int):
        if col == 0 or row >= len(self.lines) or self.lines[row][1]:
            return
        r = self.lines[row][0]
        if col == PICTURE:
            self.show_models(r, self.shown_parts(r))
        else:
            self.open_case(r["sod"], not self._is_open(r))

    def _is_open(self, r: dict) -> bool:
        return r["sod"] in self.opened or (r["sod"] == self._alone and not self._alone_shut)

    def open_case(self, case: str, on: bool = True):
        """Show the case's models one by one, each with its picture and tick."""
        (self.opened.add if on else self.opened.discard)(case)
        if case == self._alone:
            self._alone_shut = not on
        self._fill()

    def show_models(self, r: dict, parts: list):
        """These models large and in 3D."""
        if not parts:
            return
        from ..mesh import Mesh, load_mesh
        from ..plate_views import FACES
        from .model_window import ModelWindow

        choose = _Choice(self, r)

        def read():
            out = []
            for p in parts:
                try:
                    for m in load_mesh(p["path"]):
                        light = m.decimated(FACES)
                        choose.parts.append(p)
                        out.append(Mesh(light.vertices, light.faces, os.path.basename(p["path"].replace("\\", "/"))))
                except Exception:            # one damaged file: the others are shown
                    continue
            return out
        d = ModelWindow(" · ".join(x for x in (r.get("case") or r["sod"], parts_text(parts)) if x), read, self,
                        choose=choose)
        d.exec()
        d.deleteLater()

    def load_case(self, r: dict):
        """The ticked models of this case alone go to the plate, whatever else is ticked in the list."""
        parts = self.picked(r)
        row = dict(r, parts=parts, partial=self._is_partial(r, parts))
        if not parts or not self._ambiguous_choice([row]) or not row["parts"]:
            return
        self._keep_choice([row])
        if self.load_entries([(r["sod"], [p["path"] for p in row["parts"]] if row["partial"] else "all")], ""):
            self.shrink()

    ALL_MARKS = {"all": "\u2611", "some": "\u229f", "none": "\u2610"}

    def tick_state(self) -> str:
        """"all", "some" or "none" of the models shown are ticked."""
        rows = [r for r in self.visible() if r["parts"]]
        on, n = sum(len(self.picked(r)) for r in rows), sum(len(self.shown_parts(r)) for r in rows)
        return "none" if not on else ("all" if on == n else "some")

    def tick_all(self, on: bool):
        """Tick every job shown (with parts to print), or clear every one."""
        for r in self.visible():
            self._tick_case(r, on)
        self._forget_plan()
        self._fill()

    def _tick_all_clicked(self, section: int):
        if section == 0:
            self.tick_all(self.tick_state() != "all")

    def _ticked(self, item):
        if item.column() != 0:
            return
        sod = item.data(Qt.UserRole)
        for r in self.rows:
            if r["sod"] == sod:
                self._tick_case(r, item.checkState() == Qt.Checked)
                self._show_ticks(r)
        self._forget_plan()
        self._count()

    def chosen(self) -> list[dict]:
        """The cases to load, each with only its ticked models; ``partial``: that is not the whole case."""
        out = []
        for r in self.visible():
            parts = self.picked(r)
            if parts:
                out.append(dict(r, parts=parts, partial=self._is_partial(r, parts)))
        return out

    def _is_partial(self, r: dict, parts: list) -> bool:
        whole = r["parts"] if r.get("files_chosen") else (self.pristine.get(r["sod"]) or r)["parts"]
        return len(parts) < len(whole)

    def _keep_choice(self, rows: list[dict]):
        """What was left out of these cases stays out: it is not ticked again when the type filter is taken off."""
        for c in rows:
            r = next((x for x in self.rows if x["sod"] == c["sod"]), None)
            for p in (r or {}).get("parts", []):
                if not any(p is q for q in c["parts"]):
                    p["off"] = True

    def _count(self):
        head = self.table.horizontalHeaderItem(0)
        if head is not None:
            head.setText(self.ALL_MARKS[self.tick_state()])
        ch = self.chosen()
        text = tr("zoe_count").format(len(ch), sum(len(r["parts"]) for r in ch))
        if self.more:
            text += " · " + tr("zoe_more_days").format(MOST_ROWS, self.more)
        self.count.setText(text)
        self.load_btn.setEnabled(bool(ch))

    # ---- printer / resin: the main window's own choosers ----------------------------------------------
    def _mirror(self, src: QComboBox, dst: QComboBox):
        dst.blockSignals(True)
        dst.clear()
        for i in range(src.count()):
            dst.addItem(src.itemIcon(i), src.itemText(i), src.itemData(i))
        dst.setCurrentIndex(src.currentIndex())
        dst.blockSignals(False)

    def _mirror_printers(self):
        panel = getattr(self.mw, "settings", None)
        if panel is None:
            return
        self._mirror(panel.printer_combo, self.printer)
        self._mirror(panel.material_combo, self.material)

    def _printer_picked(self, idx):
        panel = self.mw.settings
        pid = self.printer.itemData(idx)
        if pid is not None and pid != panel.printer_combo.currentData():
            panel.select_printer(pid)
        self._mirror_printers()
        self._forget_plan()

    def _material_picked(self, idx):
        panel = self.mw.settings
        j = panel.material_combo.findData(self.material.itemData(idx))
        if j >= 0 and j != panel.material_combo.currentIndex():
            panel.material_combo.setCurrentIndex(j)
        self._forget_plan()

    # ---- plan -----------------------------------------------------------------------------------------
    def _forget_plan(self):
        self.plates = []
        self.planned_for = ()
        self.plate_pick.setVisible(False)
        self.bar.setValue(0)
        self.result.setText(tr("zoe_result_hint"))
        self.load_btn.setText(tr("zoe_load"))

    def _ambiguous_choice(self, rows: list[dict]) -> bool:
        """Two versions of a part ("-2"): the user ticks which to print. False when cancelled."""
        amb = []
        for r in rows:
            two = [p for p in (self.row_of(r["sod"]) or r)["parts"] if p.get("ambiguous")]
            if not any(p.get("off") for p in two):      # one of them was unticked in the list: that is the answer
                amb += [(r, p) for p in r["parts"] if p.get("ambiguous")]
        if not amb:
            return True
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("zoe_w_ambiguous"))
        form = QVBoxLayout(dlg)
        form.addWidget(QLabel(tr("zoe_pick_versions")))
        boxes = []
        for r, p in amb:
            b = QCheckBox("⁦" + p["path"].replace("\\", "/").rsplit("/", 1)[-1] + "⁩")
            form.addWidget(b)
            boxes.append((r, p, b))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addWidget(bb)
        if dlg.exec() != QDialog.Accepted:
            return False
        for r, p, b in boxes:
            if not b.isChecked():
                r["parts"] = [q for q in r["parts"] if q is not p]
                r["partial"] = p["off"] = True
            else:
                p["ambiguous"] = False
        return True

    def _read_groups(self, rows: list[dict]):
        """[(case, [(SceneObject, kind)])] read from the server on a background thread, plus the files that
        failed their check: [(case, file, reason)]."""
        from ..mesh import load_mesh
        from ..scene import SceneObject

        def work():
            groups, bad = [], []
            zoe.check_parts([p for r in rows for p in r["parts"]])      # together; each answer is remembered below
            for r in rows:
                items = []
                for p in r["parts"]:
                    why = zoe.check_part(p)
                    if why:
                        bad.append((r["sod"], p["path"], why))
                        continue
                    try:
                        for m in load_mesh(p["path"]):
                            o = SceneObject.from_mesh(m)
                            o.__dict__["zoe_path"] = p["path"]      # which file, when a case is split
                            items.append((o, p.get("kind", "")))
                    except Exception:
                        bad.append((r["sod"], p["path"], "read"))
                for o, _k in items:
                    o.__dict__["zoe_total"] = len(items)
                    o.__dict__["zoe_partial"] = bool(r.get("partial"))
                groups.append((r["sod"], items))
            return groups, bad
        return self.mw._in_background(work)

    def _fit_setup(self, groups):
        """(plate, layout options with room for rafts, raft border, lift, build height) for the printer and
        resin chosen in the main window; parts that get a "raft & label" tab are marked for the layout."""
        from .. import layout
        from ..scene import plate_area
        cfg = self.mw.settings.config()
        opts = self.mw._layout_defaults()
        options = layout.LayoutOptions(**{k: opts[k] for k in ("strategy", "spacing", "rotation", "anchor", "sort")},
                                       margin=zoe.EDGE_GAP)        # the raft 0.5 mm from the plate's edge
        border, lift = zoe.raft_allowance(cfg)
        tab = cfg.get("technology") == "sla" and bool(cfg.get("support_enable")) and \
            cfg.get("sla_raft_type") == "raft_label"
        for _case, items in groups:
            for o, _k in items:
                o.__dict__["raft_tab"] = tab
        return plate_area(cfg), zoe.raft_on_plate(options, cfg), border, lift, float(cfg.get("max_z", 0) or 0)

    def _plate_and_options(self):
        plate, options, _b, _l, _z = self._fit_setup([])
        return plate, options

    def plan(self, max_plates: int = 0):
        rows = self.chosen()
        if not rows or not self._ambiguous_choice(rows):
            return
        self.result.setText(tr("zoe_planning"))
        groups, bad = self._read_groups(rows)
        if bad:
            self._report_bad(bad)
        plate, options, border, lift, max_z = self._fit_setup(groups)
        groups.sort(key=_area)                                      # the big cases first pack best
        plates = self.mw._in_background(lambda: zoe.plan_plates(groups, plate, options,
                                                                allow_split=self.split.isChecked(),
                                                                max_plates=max_plates, lift=lift, max_z=max_z))
        self.plates = [p for p in plates if not p.get("later")]
        later = [p for p in plates if p.get("later")]
        self.planned_for = tuple(r["sod"] for r in rows)
        total = sum(len(items) for _, items in groups)
        first = self.plates[0] if self.plates else {"cases": [], "objects": []}
        self.bar.setRange(0, max(1, total))
        self.bar.setValue(len(first["objects"]))
        text = tr("zoe_fit_all").format(len(first["objects"]), total, len(first["cases"]),
                                        tr("zoe_with_raft") if (border or lift) else tr("zoe_no_supports"))
        if first.get("too_big"):
            text = tr("zoe_too_big").format(first["cases"][0])
        if first.get("split"):
            text += " " + tr("zoe_split_note").format(", ".join(first["split"]))
        tall = [c for p in self.plates for c in p.get("too_tall", [])]
        if tall:
            text += "<br>⚠ " + tr("zoe_too_tall").format(", ".join(dict.fromkeys(tall)))
        if len(self.plates) > 1:
            text += "<br>" + tr("zoe_plates").format(len(self.plates))
        elif later:
            text += "<br>" + tr("zoe_next").format(len(later[0]["cases"]), ", ".join(later[0]["cases"]))
        self.result.setText(text)
        self.plate_pick.blockSignals(True)
        self.plate_pick.clear()
        for i, p in enumerate(self.plates, 1):
            self.plate_pick.addItem(tr("zoe_plate_n").format(i, len(self.plates), len(p["cases"])), i - 1)
        self.plate_pick.blockSignals(False)
        self.plate_pick.setVisible(len(self.plates) > 1)
        self._plate_label()

    def _plate_label(self, *_):
        if not self.plates:
            return
        i = max(0, self.plate_pick.currentIndex())
        self.load_btn.setText(tr("zoe_load_n").format(len(self.plates[i]["cases"])))

    def _report_bad(self, bad):
        reasons = {"missing": tr("zoe_bad_missing"), "size": tr("zoe_bad_size"), "sha256": tr("zoe_bad_sha"),
                   "read": tr("zoe_bad_read")}
        lines = [f"{sod} · ⁦{path.replace(chr(92), '/').rsplit('/', 1)[-1]}⁩ – {reasons.get(why, why)}"
                 for sod, path, why in bad]
        QMessageBox.warning(self, tr("zoe_title"), tr("zoe_bad_files") + "\n\n" + "\n".join(lines[:20]))

    # ---- load -----------------------------------------------------------------------------------------
    def load(self) -> bool:
        """The ticked cases onto the plate; False when nothing went there."""
        rows = self.chosen()
        if not rows:
            return False
        if self.plates and self.planned_for == tuple(r["sod"] for r in rows):
            i = max(0, self.plate_pick.currentIndex())
            entries = [(e[0], zoe.entry_key(e)) for e in self.plates[i].get("entries", [])]
            label = f"{i + 1}/{len(self.plates)}"
        else:
            if not self._ambiguous_choice(rows):
                return False
            entries = [(r["sod"], [p["path"] for p in r["parts"]] if r["partial"] else "all") for r in rows if r["parts"]]
            label = ""
        self._keep_choice(rows)
        return self.load_entries(entries, label)

    def load_entries(self, entries: list, label: str) -> bool:
        """Load these cases ([(case, part)], part "all", a list of the case's files to load, or the older
        "main" = without its dies / "dies") onto the main window's plate straight from the server. False when
        nothing could be loaded."""
        paths, info, bad, partial, days, loaded, aside = [], {}, [], {}, {}, set(), set()

        def goes(p, part) -> bool:                # else it goes with another plate, with the rest of the case
            die = p.get("kind") in zoe.DIE_KINDS
            return not ((part == "main" and die) or (part == "dies" and not die) or
                        (isinstance(part, list) and p["path"] not in part))

        def parts_of(case) -> list:
            r = self.row_of(case)
            return [] if r is None else r["parts"] or (self.pristine.get(case) or {}).get("parts", [])
        asked = [p for case, part in entries for p in parts_of(case) if goes(p, part)]
        found = {id(p): why for p, why in zip(asked, self.mw._in_background(lambda: zoe.check_parts(asked)))}
        for case, part in entries:
            r = self.row_of(case)
            if r is None:
                continue
            for p in parts_of(case):
                if p["path"] in info or not goes(p, part):
                    continue
                why = found[id(p)] if id(p) in found else zoe.check_part(p)
                if why:
                    bad.append((case, p["path"], why))
                    continue
                paths.append(p["path"])
                info[p["path"]] = (r.get("case") or case, " ".join(map(str, r["teeth"])))
                days[p["path"]] = self.day_of(r)
                loaded.add(case)
            if not r.get("files_chosen"):          # models of the case left out: ZOE is told it went out in part
                failed = {b[1] for b in bad}
                name = r.get("case") or case
                partial[name] = partial.get(name, False) or any(
                    p["path"] not in info and p["path"] not in failed and not p.get("ambiguous")
                    for p in (self.pristine.get(case) or r)["parts"])
                mine = [p["path"] for p in parts_of(case) if p["path"] in info]
                if partial[name] and zoe.leaves_open(self.pristine.get(case) or r, mine):
                    aside.add((name, self.day_of(r)))      # its crown alone: what ZOE knows of its models stays
        if bad:
            self._report_bad(bad)
        if not paths:
            return False
        from .. import profiles
        name = profiles.load("printers").get(self.printer.currentData() or "", {}).get("name", "")
        colours = {(self.row_of(c) or {}).get("case") or c: self.case_colour(c) for c in loaded}
        plate, options = self._plate_and_options()
        self.mw.load_from_zoe(paths, info, days, label, name or self.printer.currentText(),
                              colours=colours, arrange=(plate, options), partial=partial, aside=aside)
        for r in self.rows:                # what is on a plate now leaves the list; a split case keeps its dies
            if r["sod"] in loaded:
                r["loaded_now"] = True
                r["parts"] = [p for p in r["parts"] if p["path"] not in info]
                r["checked"] = any(not p.get("off") for p in r["parts"])
        self._read_status()
        self._forget_plan()
        self._fill()
        return True

    # ---- the day's board -------------------------------------------------------------------------------
    def _plan_key(self) -> str:
        return "zoe_plan_" + zoe.day_name(self.current_day())

    def saved_plan(self) -> dict:
        if self.current_day() is None:
            return {}
        try:
            data = json.loads(str(self.store.value(self._plan_key(), "") or "{}"))
        except (TypeError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def reopen_board(self):
        """The day's board again, as it was left (File › The day's plates, after it was closed): on the
        printer it was planned for. None when there is no board for the day yet."""
        saved = self.saved_plan()
        if not saved.get("plates"):
            return None
        i = self.printer.findData(saved.get("printer", ""))
        if i >= 0 and i != self.printer.currentIndex():
            self.printer.setCurrentIndex(i)
        return self.open_board()

    def save_plan(self, plates: list):
        self.store.setValue(self._plan_key(), json.dumps({
            "printer": self.printer.currentData() or "", "material": self.material.currentText(),
            "plates": zoe.plan_to_json(plates),
            "loaded": [p.get("loaded", "") for p in plates]}))
        # and on the server for ZOE to see which case is planned on which plate (read only for ZOE)
        root, day = roots(self.store)[1], self.current_day()
        doc = zoe.plan_for_zoe(plates, day, self.printer.currentData() or "", self.printer.currentText(),
                               self.material.currentText())
        zoe.write_later("plan", lambda: zoe.write_plan(root, day, [], doc=doc))

    def lock_sent(self, plates: list):
        """A loaded plate whose cases were all sent (by any computer) is locked on the board."""
        self.status = zoe.read_status(roots(self.store)[1], self.current_day())
        for p in plates:
            p["locked"] = bool(p.get("loaded")) and bool(p["cases"]) and all(
                (self.status.get(c) or {}).get("status") in zoe.DONE_STATUSES for c in p["cases"])

    def open_board(self, show: bool = True):
        """Plan the whole day: every chosen case (and the board kept from earlier today) on plates."""
        if self.current_day() is None:
            return None
        saved = self.saved_plan()
        same = saved.get("printer") == (self.printer.currentData() or "") and saved.get("plates")
        rows = self.chosen()
        wanted = list(dict.fromkeys([r["sod"] for r in rows] +
                                    ([c for pl in saved["plates"] for c, _ in pl] if same else [])))
        if not wanted:
            return None
        if rows and not self._ambiguous_choice(rows):
            return None
        self._keep_choice(rows)
        ticked = {r["sod"]: r for r in rows}
        on_board = {c for pl in saved["plates"] for c, _ in pl} if same else set()
        need = []
        for case in wanted:
            r = self.row_of(case)
            if r is None:
                continue
            if case in ticked and case not in on_board:
                r = ticked[case]                     # only the models ticked
            elif case in self.pristine and not r.get("files_chosen") or not r["parts"]:
                r = dict(self.pristine.get(case) or r)        # on the board already: the board says which of its models
            need.append(r)
        self.result.setText(tr("zoe_planning"))
        groups, bad = self._read_groups(need)
        if bad:
            self._report_bad(bad)
        plate, options, border, lift, max_z = self._fit_setup(groups)
        by_case = {c: items for c, items in groups if items}
        if same:
            plates, used = zoe.plan_from_json(saved["plates"], by_case)
            for p, when in zip(plates, saved.get("loaded") or []):
                if when:
                    p["loaded"] = when
            for p in plates:
                zoe.refresh_plate(p, lift, max_z)
                self.mw._in_background(lambda p=p: zoe.fits(zoe.plate_objects(p), plate, options, False))
            unplaced = [(c, zoe.part_of(by_case[c]), by_case[c]) for c in by_case if c not in used]
            for c in used:                           # models of a case on the board that were ticked since
                there = {f for p in plates for e in p["entries"] if e[0] == c for f in zoe.part_paths(e[2])}
                more = [(o, k) for o, k in by_case[c] if o.__dict__.get("zoe_path") not in there
                        and any(o.__dict__.get("zoe_path") == q["path"] for q in ticked.get(c, {}).get("parts", []))]
                if more:
                    unplaced.append((c, "some", more))
        else:
            ordered = sorted(((c, by_case[c]) for c in wanted if c in by_case), key=_area)
            plates = self.mw._in_background(lambda: zoe.plan_plates(ordered, plate, options,
                                                                    allow_split=self.split.isChecked(),
                                                                    lift=lift, max_z=max_z))
            plates = [p for p in plates if not p.get("later")]
            unplaced = []
        self.lock_sent(plates)
        self.save_plan(plates)
        self.result.setText(tr("zoe_board_sum").format(len(by_case), len(plates), len(unplaced)))
        from .zoe_board import ZoeBoard
        title = tr("zoe_board_bar").format(self.printer.currentText(), self.material.currentText())
        old = self.__dict__.get("board")
        if old is not None and old.isVisible():
            # already open (a second request from ZOE): one board, shown again with the new plan
            old.replan(plates, unplaced, plate, options, border, lift, max_z, title)
            return old
        board = ZoeBoard(self, plates, unplaced, plate, options, border, lift, max_z, title)
        self.board = board
        if show:
            board.exec()
        return board

    def _choose_folders(self):
        root, status_root = roots(self.store)
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("zoe_folders"))
        form = QFormLayout(dlg)
        a, b = QLineEdit(root), QLineEdit(status_root)
        for edit in (a, b):
            edit.setMinimumWidth(460)
            edit.setLayoutDirection(Qt.LeftToRight)
        form.addRow(tr("zoe_root"), a)
        form.addRow(tr("zoe_status_root"), b)
        browse = QPushButton(tr("hist_choose_dir") + "…")
        browse.clicked.connect(lambda: a.setText(QFileDialog.getExistingDirectory(dlg, tr("zoe_root"), a.text()) or a.text()))
        form.addRow("", browse)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() == QDialog.Accepted:
            self.store.setValue("zoe_root", a.text().strip() if a.text().strip() != zoe.DEFAULT_ROOT else "")
            self.store.setValue("zoe_status", b.text().strip() if b.text().strip() != zoe.DEFAULT_STATUS else "")
            self.reload()
