"""The print log window: every case UniSlicer sent, from all the lab's computers - search by case code, filter by
printer / resin / LOT / date / failed only, mark a result, export to CSV. Reads the shared log folder
(unislicer.history); never changes a printer or a plate."""
from __future__ import annotations

import datetime as _dt
import os
import queue
import threading

from PySide6.QtCore import QObject, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPalette, QPixmap, QTextOption
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QStyle, QStyleOptionViewItem, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
                               QHBoxLayout, QHeaderView, QInputDialog, QMenu, QLabel, QLineEdit, QPushButton, QScrollArea, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from .. import history
from . import theme
from .i18n import tr
from .window_pills import Shrinks

KIND_NAMES = {"cb": "hist_k_cb", "model": "hist_k_model", "model_u": "hist_k_model_u", "die": "hist_k_die",
              "guide": "hist_k_guide", "gingiva": "hist_k_gingiva", "splint_h": "hist_k_splint",
              "splint_v": "hist_k_splint", "denture": "hist_k_denture"}
TODAY = -1                     # since midnight, not the last 24 hours
DAYS = (("hist_days_today", TODAY), ("hist_days_7", 7), ("hist_days_30", 30), ("hist_days_90", 90),
        ("hist_days_365", 365), ("hist_days_all", 0))


def folder_of(store) -> str:
    """The log folder this computer uses (Settings: the shared folder on the lab's server), else the local one."""
    return str(store.value("history_dir", "") or "") or history.LOCAL_DIR


def kind_text(job: dict) -> str:
    kinds = [tr(KIND_NAMES[k]) for k in job.get("kinds") or [] if k in KIND_NAMES]
    text = " + ".join(dict.fromkeys(kinds))
    if job.get("teeth"):
        text = (text + " " if text else "") + job["teeth"]
    return text


def model_kind(job: dict, i: int) -> str:
    """What one model of a case is: from its file name, else from the case's own type when it has only one."""
    parts, low = job.get("parts") or [], ""
    if i < len(parts):
        low = parts[i].lower()
    for words, key in ((("antag",), "zoe_k_antag"), (("tissue", "gingiva"), "hist_k_gingiva"),
                       (("_tooth", "_die"), "hist_k_die"), (("model", "upperjaw", "lowerjaw"), "hist_k_model")):
        if any(x in low for x in words):
            return tr(key)
    kinds = {KIND_NAMES[k] for k in job.get("kinds") or [] if k in KIND_NAMES}
    return tr(next(iter(kinds)) if len(kinds) == 1 else "zoe_k_other")


class _Choice:
    """The ticks of the 3D window (gui/model_window.py ``choose``) are the history window's own."""

    def __init__(self, dlg, job: dict):
        self.dlg, self.job = dlg, job

    def label(self, i: int) -> str:
        parts = self.job.get("parts") or []
        name = os.path.splitext(parts[i])[0] if i < len(parts) else ""
        return model_kind(self.job, i) + " \u00b7 " + _iso(name if len(name) <= 14 else "…" + name[-13:])

    def on(self, i: int) -> bool:
        return i in self.dlg.chosen_models(self.job)

    def set(self, i: int, on: bool) -> None:
        self.dlg.choose_model(self.job, i, on)

    def load(self) -> None:
        self.dlg._again([self.job])


def tell_zoe(store, jobs, result: str, note: str = "") -> None:
    """Cases from ZOE's list: "checked_ok" / "print_failed" in ZOE's status file too. Never stops the log."""
    try:
        from .. import zoe
        from .zoe_dialog import roots
        zoe.log_results(roots(store)[1], jobs, result, note)
    except Exception:
        pass


def tell_zoe_failed(store, job: dict) -> None:
    """A failed case as its row now says; ZOE marks whole cases, so the models that failed are named in the note."""
    tell_zoe(store, [job], "failed", ": ".join(x for x in (", ".join(job.get("failed_parts") or []), job.get("note", "")) if x))


def mark_failed(store, job: dict, which: int | None, note: str) -> None:
    """A case, or one of its models (``which``), failed: the log, the ``job`` itself and ZOE."""
    if which is None:
        history.mark(folder_of(store), [job["id"]], "failed", note)
        job.update(result="failed", note=note, failed_models=[], failed_parts=[])
    else:
        history.mark_model(folder_of(store), job, which, note)
    tell_zoe_failed(store, job)


def result_text(job: dict) -> str:
    r = job.get("result")
    if r == "ok":
        return "✓ " + tr("hist_ok")
    if r == "failed":
        some = job.get("failed_models")
        which = tr("hist_failed_some").format(len(some), len(job.get("parts") or some)) if some else tr("hist_failed")
        return "✗ " + which + (" – " + job["note"] if job.get("note") else "")
    return ""


class _Pictures(QObject):
    """The models' pictures of the rows in view, read on a thread (the plates are on the server): one plate at a time, the
    rows looked at last first."""
    ready = Signal(str)

    def __init__(self, folder: str, parent=None):
        super().__init__(parent)
        from .. import sent_plates
        self.where = sent_plates.root(folder)
        self.plates = {}                      # plate -> (path, what is said of each part, their pictures)
        self._asked = set()
        self._todo = queue.LifoQueue()
        self._thread = None

    def ask(self, plate: str) -> None:
        if plate and plate not in self._asked:
            self._asked.add(plate)
            self._todo.put(plate)
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name="history-pictures", daemon=True)
                self._thread.start()

    def _work(self):
        from .. import plate_views
        while True:
            plate = self._todo.get()
            if plate is None:
                return
            try:
                path = plate_views.find(self.where, plate)
                got = (path, *plate_views.pictures(path)) if path else ("", [], [])
            except Exception:                 # a damaged file, or the server went away: no picture
                got = ("", [], [])
            self.plates[plate] = got
            try:
                self.ready.emit(plate)
            except RuntimeError:              # the window closed
                return

    def stop(self) -> None:
        self._todo.put(None)

    def of(self, job: dict):
        """(the plate's file, which of its parts, the picture of the largest one) of a row; None while not known."""
        from .. import plate_views
        got = self.plates.get(job.get("plate", ""))
        if got is None:
            return None
        path, index, pics = got
        mine = plate_views.of_job(index, job)
        if not mine:
            return "", [], None
        big = max(mine, key=lambda i: index[i]["size"][0] * index[i]["size"][1] * index[i]["size"][2])
        return path, mine, pics[big]


def _icon(pic, more: int) -> QIcon:
    """The picture as an icon, with "+1" on it when the case has more models."""
    h, w = pic.shape[:2]
    img = QPixmap.fromImage(QImage(pic.tobytes(), w, h, w * 4, QImage.Format_RGBA8888).copy())
    if more > 0:
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        f = QFont()
        f.setPixelSize(38)
        f.setBold(True)
        p.setFont(f)
        box = QRectF(w - 66, h - 50, 64, 48)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(12, 12, 24, 215))
        p.drawRoundedRect(box, 12, 12)
        p.setPen(QColor("#ffffff"))
        p.drawText(box, Qt.AlignCenter, f"+{more}")
        p.end()
    icon = QIcon()
    for mode in (QIcon.Normal, QIcon.Selected):            # a chosen row does not tint it
        icon.addPixmap(img, mode)
    return icon


class HistoryDialog(Shrinks, QDialog):
    def __init__(self, store, parent=None, jobs: list | None = None):
        super().__init__(parent)
        self.store = store
        self.setWindowTitle(tr("hist_title"))
        room = self.screen().availableSize()
        self.resize(min(1280, int(room.width() * 0.95)), min(800, int(room.height() * 0.9)))
        self.setWindowFlag(Qt.WindowMinMaxButtonsHint, True)
        self.pics = None
        lay = QVBoxLayout(self)

        where = QHBoxLayout()
        self.where = QLabel("")
        self.where.setObjectName("Faint")
        where.addWidget(self.where, 1)
        pick = QPushButton(theme.icon("open", theme.TEXT, 16), tr("hist_choose_dir") + "…")
        pick.clicked.connect(self._choose_dir)
        where.addWidget(pick)
        lay.addLayout(where)

        bar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("hist_search"))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._fill)
        bar.addWidget(self.search, 2)
        self.printer = QComboBox()
        self.kind = QComboBox()
        self.material = QComboBox()
        self.days = QComboBox()
        for text, n in DAYS:
            self.days.addItem(tr(text), n)
        self.days.setCurrentIndex(self.days.findData(0))             # all dates (Benny 30.12)
        for label, box in ((tr("hist_printer"), self.printer), (tr("hist_kind"), self.kind), (tr("hist_material"), self.material),
                           (tr("hist_date"), self.days)):
            bar.addWidget(QLabel(label))
            bar.addWidget(box, 1)
            box.currentIndexChanged.connect(self._fill)
        self.failed_only = QCheckBox(tr("hist_failed_only"))
        self.failed_only.toggled.connect(self._fill)
        bar.addWidget(self.failed_only)
        lay.addLayout(bar)

        self.cols = ("pic", "case", "doctor", "kind", "printer", "material", "lot", "at", "time", "plate", "result")
        self.table = QTableWidget(0, len(self.cols))
        self.table.setHorizontalHeaderLabels([tr("hist_c_" + c) for c in self.cols])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.setAlternatingRowColors(True)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeToContents)
        h.setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._details)
        self.table.setItemDelegate(_LatinCells(self.table))
        self.table.setIconSize(QSize(78, 54))
        self.table.verticalHeader().setDefaultSectionSize(60)
        h.setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 90)
        self.table.setMouseTracking(True)
        self.table.cellClicked.connect(lambda r, c: self.show_model(r) if c == 0 else None)
        self.table.cellEntered.connect(lambda r, c: self.table.viewport().setCursor(
            Qt.PointingHandCursor if c == 0 and self._picture(r) else Qt.ArrowCursor))
        self.table.verticalScrollBar().valueChanged.connect(self._ask_pictures)
        lay.addWidget(self.table, 1)

        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.RichText)
        self.detail.setObjectName("Card")
        self.detail.setMinimumHeight(64)
        lay.addWidget(self.detail)
        # the models of the row chosen, each with its picture and a tick: only the ticked ones are printed again (Benny 27.12)
        self.left_out: dict = {}              # job id -> its models that stay off the plate
        self.cards, self._cards_of = [], None
        self.strip = QScrollArea()
        self.strip.setFrameShape(QFrame.NoFrame)
        self.strip.setWidgetResizable(True)
        self.strip.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.strip.setFixedHeight(188)
        self.strip.hide()
        lay.addWidget(self.strip)

        acts = QHBoxLayout()
        self.ok_btn = QPushButton("✓  " + tr("hist_mark_ok"))
        self.ok_btn.clicked.connect(lambda: self._mark("ok"))
        self.fail_btn = QPushButton("✗  " + tr("hist_mark_failed") + "…")
        self.fail_btn.clicked.connect(lambda: self._mark("failed"))
        self.plate_ok_btn = QPushButton("✓✓  " + tr("hist_plate_ok"))
        self.plate_ok_btn.clicked.connect(self._plate_ok)
        for b in (self.ok_btn, self.fail_btn, self.plate_ok_btn):
            acts.addWidget(b)
        self.again_btn = QPushButton(tr("again_one"))
        self.again_btn.setToolTip(tr("again_tip"))
        self.again_btn.clicked.connect(lambda: self._again())
        self.again_btn.setVisible(hasattr(parent, "reprint"))
        acts.addWidget(self.again_btn)
        self.exact_btn = QPushButton(tr("exact_title") + "…")
        self.exact_btn.setToolTip(tr("exact_tip"))
        self.exact_btn.clicked.connect(self._exactly)
        self.exact_btn.setVisible(hasattr(parent, "print_exactly"))
        acts.addWidget(self.exact_btn)
        acts.addStretch(1)
        self.count = QLabel("")
        self.count.setObjectName("Faint")
        acts.addWidget(self.count)
        csv = QPushButton(theme.icon("download", theme.TEXT, 16), tr("hist_csv"))
        csv.clicked.connect(self._csv)
        acts.addWidget(csv)
        close = QPushButton(tr("close"))
        close.clicked.connect(self.accept)
        acts.addWidget(close)
        lay.addLayout(acts)

        self._fixed = jobs                    # tests / pictures: a given list instead of the folder
        self.reload()

    # ------------------------------------------------------------------ data
    def reload(self):
        folder = folder_of(self.store)
        history.flush(folder)                 # rows waiting since the server was off move now
        if self.pics is not None:
            self.pics.stop()
        self.pics = _Pictures(folder, self)
        self.pics.ready.connect(self._picture_ready)
        self.jobs = list(self._fixed) if self._fixed is not None else history.read_all(folder)
        shared = bool(self.store.value("history_dir", ""))
        self.where.setText(tr("hist_where_shared" if shared else "hist_where_local").format(folder))
        for box, key in ((self.printer, "printer"), (self.material, "material")):
            cur = box.currentData()
            box.blockSignals(True)
            box.clear()
            box.addItem(tr("hist_all"), "")
            for v in sorted({j.get(key) for j in self.jobs if j.get(key)}):
                box.addItem(v, v)
            i = box.findData(cur)
            box.setCurrentIndex(max(i, 0))
            box.blockSignals(False)
        cur = self.kind.currentData()             # only the types that are in the log, in their own order
        there = {KIND_NAMES.get(k) for j in self.jobs for k in j.get("kinds") or []}
        self.kind.blockSignals(True)
        self.kind.clear()
        self.kind.addItem(tr("hist_all"), "")
        for name in dict.fromkeys(KIND_NAMES.values()):
            if name in there:
                self.kind.addItem(tr(name), name)
        self.kind.setCurrentIndex(max(self.kind.findData(cur), 0))
        self.kind.blockSignals(False)
        self._fill()

    def visible_jobs(self) -> list:
        q = self.search.text().strip().lower()
        p, m, days = self.printer.currentData(), self.material.currentData(), self.days.currentData()
        kind = self.kind.currentData()
        since = ""
        if days == TODAY:
            since = _dt.date.today().isoformat()
        elif days:
            since = (_dt.datetime.now() - _dt.timedelta(days=days)).isoformat()
        out = []
        for j in self.jobs:
            if q and not any(q in str(j.get(k, "")).lower() for k in ("case", "short", "doctor", "file", "lot", "note", "plate")) \
                    and not history.in_names(q, j.get("parts") or []):
                continue
            if (p and j.get("printer") != p) or (m and j.get("material") != m):
                continue
            if kind and not any(KIND_NAMES.get(k) == kind for k in j.get("kinds") or []):
                continue                      # a case with a model and a gingiva is found under both
            if since and j.get("at", "") < since:
                continue
            if self.failed_only.isChecked() and j.get("result") != "failed":
                continue
            out.append(j)
        return out

    def _fill(self):
        self.shown = self.visible_jobs()
        self.table.setRowCount(len(self.shown))
        for r, j in enumerate(self.shown):
            at = j.get("at", "")
            when = f"{at[8:10]}.{at[5:7]}.{at[2:4]} {at[11:16]}" if len(at) >= 16 else at
            est, real = j.get("est_min"), j.get("real_min")
            time = _hm(real) if real else ("~" + _hm(est) if est else "")
            others = (j.get("plate_cases") or 1) - 1
            plate = _short_plate(j.get("plate", "")) + (f"  (+{others})" if others > 0 else "")
            vals = {"pic": "", "case": j.get("case") or (j.get("file", "") + "  · " + tr("hist_no_code")),
                    "doctor": j.get("doctor", ""), "kind": self._kind_cell(j), "printer": j.get("printer", ""), "material": j.get("material", ""),
                    "lot": j.get("lot", ""), "at": when, "time": time, "plate": plate, "result": result_text(j)}
            for c, key in enumerate(self.cols):
                it = QTableWidgetItem(vals[key])
                if key == "result" and j.get("result") == "failed":
                    it.setForeground(Qt.GlobalColor.red)
                elif key == "result" and j.get("result") == "ok":
                    it.setForeground(Qt.GlobalColor.darkGreen)
                self.table.setItem(r, c, it)
            self._put_picture(r)
        self._ask_pictures()
        self.count.setText(tr("hist_count").format(len(self.shown), len(self.jobs)))
        self._details()

    # ------------------------------------------------------------------ pictures
    def showEvent(self, e):
        super().showEvent(e)
        self._ask_pictures()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._ask_pictures()

    def done(self, r):
        self.pics.stop()
        super().done(r)

    def _ask_pictures(self, *_):
        """Only the rows in view are read, a plate at a time."""
        if not self.isVisible():
            return
        first = max(self.table.rowAt(0), 0)
        last = self.table.rowAt(self.table.viewport().height() - 1)
        last = len(self.shown) - 1 if last < 0 else last
        for r in range(min(last, len(self.shown) - 1), first - 1, -1):      # the last asked is read first: the top row
            self.pics.ask(self.shown[r].get("plate", ""))

    def _picture_ready(self, plate: str):
        for r, j in enumerate(self.shown):
            if j.get("plate") == plate:
                self._put_picture(r)
        self._show_cards()

    def _picture(self, row: int):
        """What is kept of a row's models ((path, parts, picture)), or None."""
        got = self.pics.of(self.shown[row]) if row < len(self.shown) else None
        return got if got and got[0] else None

    def _put_picture(self, row: int):
        it, got = self.table.item(row, 0), self.pics.of(self.shown[row])
        if it is None or got is None:
            return
        if got[0]:
            it.setIcon(_icon(got[2], len(got[1]) - 1))
        it.setToolTip(tr("mv_tip" if got[0] else "mv_none"))

    # ------------------------------------------------------------------ which models of a case
    def chosen_models(self, job: dict) -> list:
        """The case's models that are printed again: all of them, unless some were unticked."""
        out = self.left_out.get(job.get("id"), ())
        return [i for i in range(len(job.get("parts") or [])) if i not in out]

    def choose_model(self, job: dict, i: int, on: bool) -> None:
        out = self.left_out.setdefault(job.get("id"), set())
        (out.discard if on else out.add)(i)
        if not out:
            del self.left_out[job.get("id")]
        for r, j in enumerate(self.shown):
            if j.get("id") == job.get("id"):
                self.table.item(r, self.cols.index("kind")).setText(self._kind_cell(j))
        if self._cards_of == job.get("id"):
            for k, card in enumerate(self.cards):
                card.show_on(k in self.chosen_models(job))
        self.again_btn.setEnabled(any(self.chosen_models(j) or not j.get("parts") for j in self.selected()))

    def _kind_cell(self, job: dict) -> str:
        n, on = len(job.get("parts") or []), len(self.chosen_models(job))
        return kind_text(job) + ("   " + tr("zoe_some").format(on, n) if on < n else "")

    def _show_cards(self) -> None:
        """The models of the one row chosen, when it has several and their pictures are kept."""
        sel = self.selected()
        job = sel[0] if len(sel) == 1 else {}
        got = self.pics.of(job) if job and len(job.get("parts") or []) > 1 else None
        if not got or not got[0] or len(got[1]) != len(job["parts"]):
            self.strip.hide()
            self.cards, self._cards_of = [], None
            return
        if self._cards_of == job.get("id"):
            return
        from .zoe_dialog import _PartCard
        self._cards_of = job.get("id")
        host = QWidget()
        line = QHBoxLayout(host)
        line.setContentsMargins(2, 2, 2, 2)
        line.setSpacing(10)
        pics, on = self.pics.plates[job["plate"]][2], self.chosen_models(job)
        self.cards = []
        for k, name in enumerate(job["parts"]):
            card = _PartCard({"path": name}, k in on, lambda _p, v, k=k, job=job: self.choose_model(job, k, v),
                             lambda _p, job=job: self._look(job), label=model_kind(job, k))
            card.show_picture(pics[got[1][k]])
            line.addWidget(card)
            self.cards.append(card)
        line.addStretch(1)
        self.strip.setWidget(host)
        self.strip.show()

    def _look(self, job: dict) -> None:
        row = next((r for r, j in enumerate(self.shown) if j.get("id") == job.get("id")), None)
        if row is not None:
            self.show_model(row)

    def show_model(self, row: int) -> None:
        """The row's models large and in 3D."""
        got = self._picture(row)
        if got is None:
            return
        from .. import plate_views
        from .model_window import ModelWindow
        row_job, path = self.shown[row], got[0]
        job = dict(row_job)

        def failed(which):
            note, ok = QInputDialog.getText(d, tr("hist_mark_failed"), tr("hist_note_q"))
            if ok:
                mark_failed(self.store, row_job, which, note.strip())
                self._fill()
            return ok
        d = ModelWindow(" · ".join(x for x in (job.get("case") or job.get("file", ""), kind_text(job)) if x),
                        lambda: plate_views.models(path, job), self,
                        choose=_Choice(self, row_job) if hasattr(self.parent(), "reprint_told") else None,
                        failed=failed, marks=lambda: (row_job.get("failed_models") or [], row_job.get("note", "")))
        d.exec()
        d.deleteLater()

    def selected(self) -> list:
        rows = sorted({i.row() for i in self.table.selectionModel().selectedIndexes()})
        return [self.shown[r] for r in rows if r < len(self.shown)]

    def _details(self):
        sel = self.selected()
        for b in (self.ok_btn, self.fail_btn, self.plate_ok_btn):
            b.setEnabled(bool(sel))
        self.again_btn.setEnabled(any(self.chosen_models(j) or not j.get("parts") for j in sel))
        self._show_cards()
        self.exact_btn.setEnabled(len({j.get("plate") for j in sel}) == 1 and sel[0].get("via") in ("network", "formlabs"))
        if len(sel) != 1:
            self.detail.setText(tr("hist_pick"))
            return
        j = sel[0]
        bits = [f"<b>{j.get('case') or j.get('file', '')}</b>  {kind_text(j)}"
                + (f"  ·  {tr('hist_c_doctor')}: {j['doctor']}" if j.get("doctor") else "")]
        if j.get("parts"):
            bits.append(tr("hist_d_parts") + ": " + ", ".join(j["parts"]))
        line = [j.get("printer", "")]
        if j.get("ip"):
            line[0] += f" ({j['ip']})"
        if j.get("material"):
            line.append(_iso(j["material"]) + (" · " + _iso(f"LOT {j['lot']}") if j.get("lot") else ""))
        bits.append(" · ".join(x for x in line if x))
        sets = []
        if j.get("layer_mm"):
            sets.append(_iso(f"{j['layer_mm']} mm"))
        if j.get("exposure_s"):
            sets.append(_iso(f"{j['exposure_s']} s"))
        if j.get("mode"):
            sets.append(j["mode"])
        if sets:
            bits.append(tr("hist_d_settings") + ": " + " · ".join(sets))
        via = tr("via_" + j["via"]) if j.get("via") in ("network", "formlabs", "file") else j.get("via", "")
        bits.append(tr("hist_d_sent").format(j.get("user", ""), j.get("computer", ""), j.get("version", ""), via))
        if j.get("end_how"):
            at = j.get("ended") or ""
            end = tr("hist_d_ended").format(f"{at[8:10]}.{at[5:7]} {at[11:16]}") if at else ""
            how = tr("res_how_" + j["end_how"]) if j["end_how"] in ("short", "failed", "unseen") else ""
            bits.append("  ·  ".join(x for x in (end, how) if x))
        if j.get("failed_parts"):
            bits.append("✗ " + tr("hist_d_failed").format(", ".join(j["failed_parts"])) + (f" – {j['note']}" if j.get("note") else ""))
        if j.get("again"):
            a = j["again"]
            bits.append(tr("again_when").format(f"{a[8:10]}.{a[5:7]} {a[11:16]}"))
        if j.get("waiting"):
            bits.append("<i>" + tr("hist_waiting") + "</i>")
        from .i18n import is_rtl
        bits = [_iso(b) if "<" not in b else b for b in bits]
        self.detail.setText((f'<div dir="rtl">' if is_rtl() else "<div>") + "<br>".join(bits) + "</div>")

    # ------------------------------------------------------------------ actions
    def _mark(self, result: str):
        sel = self.selected()
        if not sel:
            return
        note, which = "", None
        if result == "failed":
            if len(sel) == 1 and len(sel[0].get("parts") or []) > 1:            # which of the case's models?
                m = QMenu(self)
                m.addAction(tr("hist_whole_case"))
                m.addSeparator()
                for k, name in enumerate(sel[0]["parts"]):
                    m.addAction(name).setData(k)
                a = m.exec(self.fail_btn.mapToGlobal(self.fail_btn.rect().topLeft()))
                if a is None:
                    return
                which = a.data()
            note, ok = QInputDialog.getText(self, tr("hist_mark_failed"), tr("hist_note_q"))
            if not ok:
                return
        if which is not None:
            mark_failed(self.store, sel[0], which, note.strip())
            return self._fill()
        history.mark(folder_of(self.store), [j["id"] for j in sel], result, note.strip())
        for j in sel:                         # show it at once, also before the folder is read again
            j.update(result=result, note=note.strip(), failed_models=[], failed_parts=[])
        self._tell_zoe(sel, result, note.strip())
        self._fill()

    def _tell_zoe(self, jobs, result: str, note: str = "") -> None:
        tell_zoe(self.store, jobs, result, note)

    def _plate_ok(self):
        """Every case on the selected plates that has no result yet: done well (then ✗ only the one that failed)."""
        plates = {j.get("plate") for j in self.selected()}
        todo = [j for j in self.jobs if j.get("plate") in plates and not j.get("result")]
        if todo:
            history.mark(folder_of(self.store), [j["id"] for j in todo], "ok")
            for j in todo:
                j.update(result="ok", note="", failed_models=[], failed_parts=[])
            self._tell_zoe(todo, "ok")
        self._fill()

    def _again(self, jobs=None):
        """The chosen cases on a plate in the main window; this window becomes a button there, to show it."""
        jobs = [j if len(on) == len(j.get("parts") or []) else dict(j, only=on)
                for j in jobs or self.selected() for on in [self.chosen_models(j)] if on or not j.get("parts")]
        if not jobs:
            return
        if self.pills is not None:
            self.shrink()
        else:
            self.accept()
        self.parent().reprint_told(jobs)

    def back(self):
        """Shown again: the log is read anew, the search, filters and place in the list stay."""
        at = self.table.verticalScrollBar().value()
        self.reload()
        self.table.verticalScrollBar().setValue(at)

    def _exactly(self):
        """The whole plate of the chosen row sent once more, the same print file; asked first."""
        job = self.selected()[0]
        if self.parent().print_exactly(job):
            self.accept()

    def _csv(self):
        last = str(self.store.value("export_dir", os.path.expanduser("~")))
        path, _ = QFileDialog.getSaveFileName(self, tr("hist_csv"),
                                              os.path.join(last, f"print_log_{_dt.date.today():%Y-%m-%d}.csv"), "CSV (*.csv)")
        if path:
            history.to_csv(self.shown, path)

    def _choose_dir(self):
        d = QFileDialog.getExistingDirectory(self, tr("hist_choose_dir"), folder_of(self.store))
        if d:
            self.store.setValue("history_dir", d)
            self.reload()


class _LatinCells(QStyledItemDelegate):
    """In a right-to-left window, a cell with only Latin text ("Phrozen XL (.28)", "~2:05") is drawn left to
    right - the styled view otherwise mirrors its brackets and signs - still aligned like the other cells."""

    def paint(self, painter, option, index):
        text = str(index.data() or "")
        if option.direction != Qt.RightToLeft or not text or any("\u0590" <= ch <= "\u06ff" for ch in text):
            return super().paint(painter, option, index)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, widget)
        rect = style.subElementRect(QStyle.SE_ItemViewItemText, opt, widget)
        to = QTextOption(Qt.AlignRight | Qt.AlignVCenter)
        to.setTextDirection(Qt.LeftToRight)
        to.setWrapMode(QTextOption.NoWrap)
        painter.save()
        fg = index.data(Qt.ForegroundRole)
        selected = bool(opt.state & QStyle.State_Selected)
        painter.setPen(opt.palette.color(QPalette.HighlightedText) if selected else
                       (fg.color() if hasattr(fg, "color") else (fg if fg is not None else opt.palette.color(QPalette.Text))))
        painter.setFont(opt.font)
        painter.setLayoutDirection(Qt.LeftToRight)
        painter.drawText(QRectF(rect.adjusted(2, 0, -4, 0)), opt.fontMetrics.elidedText(text, Qt.ElideRight, rect.width() - 6), to)
        painter.restore()


def _iso(text: str) -> str:
    """Text with Latin letters or digits kept in its own direction inside a right-to-left table, so
    "Phrozen XL (.28)" or "~2:05" do not come out mirrored."""
    if not text or not any(ch.isascii() and ch.isalnum() for ch in text):
        return text
    if any("\u0590" <= ch <= "\u06ff" for ch in text):       # Hebrew / Arabic inside: leave to the bidi rules
        return text
    return "\u202a" + text + "\u202c"


def _hm(minutes) -> str:
    try:
        m = int(round(float(minutes)))
    except (TypeError, ValueError):
        return ""
    return f"{m // 60}:{m % 60:02d}"


def _short_plate(plate: str) -> str:
    """P-261207-100712-LAB2 -> 07.12 10:07 · LAB2 is long; the table shows P-1007-LAB2 style: time + computer."""
    parts = plate.split("-")
    if len(parts) >= 4:
        return f"P-{parts[2][:4]}-{parts[3]}"
    return plate
