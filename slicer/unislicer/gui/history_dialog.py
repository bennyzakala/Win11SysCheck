"""The print log window: every case UniSlicer sent, from all the lab's computers - search by case code, filter by
printer / resin / LOT / date / failed only, mark a result, export to CSV. Reads the shared log folder
(unislicer.history); never changes a printer or a plate."""
from __future__ import annotations

import datetime as _dt
import os

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPalette, QTextOption
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QStyle, QStyleOptionViewItem, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QPushButton, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout)

from .. import history
from . import theme
from .i18n import tr

KIND_NAMES = {"cb": "hist_k_cb", "model": "hist_k_model", "model_u": "hist_k_model_u", "die": "hist_k_die",
              "guide": "hist_k_guide", "gingiva": "hist_k_gingiva", "splint_h": "hist_k_splint",
              "splint_v": "hist_k_splint", "denture": "hist_k_denture"}
DAYS = (("hist_days_7", 7), ("hist_days_30", 30), ("hist_days_365", 365), ("hist_days_all", 0))


def folder_of(store) -> str:
    """The log folder this computer uses (Settings: the shared folder on the lab's server), else the local one."""
    return str(store.value("history_dir", "") or "") or history.LOCAL_DIR


def kind_text(job: dict) -> str:
    kinds = [tr(KIND_NAMES[k]) for k in job.get("kinds") or [] if k in KIND_NAMES]
    text = " + ".join(dict.fromkeys(kinds))
    if job.get("teeth"):
        text = (text + " " if text else "") + job["teeth"]
    return text


def tell_zoe(store, jobs, result: str, note: str = "") -> None:
    """Cases from ZOE's list: "checked_ok" / "print_failed" in ZOE's status file too. Never stops the log."""
    try:
        from .. import zoe
        from .zoe_dialog import roots
        zoe.log_results(roots(store)[1], jobs, result, note)
    except Exception:
        pass


def result_text(job: dict) -> str:
    r = job.get("result")
    if r == "ok":
        return "✓ " + tr("hist_ok")
    if r == "failed":
        return "✗ " + tr("hist_failed") + (" – " + job["note"] if job.get("note") else "")
    return ""


class HistoryDialog(QDialog):
    def __init__(self, store, parent=None, jobs: list | None = None):
        super().__init__(parent)
        self.store = store
        self.setWindowTitle(tr("hist_title"))
        self.resize(1100, 640)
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
        self.material = QComboBox()
        self.days = QComboBox()
        for text, n in DAYS:
            self.days.addItem(tr(text), n)
        self.days.setCurrentIndex(1)
        for label, box in ((tr("hist_printer"), self.printer), (tr("hist_material"), self.material),
                           (tr("hist_date"), self.days)):
            bar.addWidget(QLabel(label))
            bar.addWidget(box, 1)
            box.currentIndexChanged.connect(self._fill)
        self.failed_only = QCheckBox(tr("hist_failed_only"))
        self.failed_only.toggled.connect(self._fill)
        bar.addWidget(self.failed_only)
        lay.addLayout(bar)

        self.cols = ("case", "doctor", "kind", "printer", "material", "lot", "at", "time", "plate", "result")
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
        lay.addWidget(self.table, 1)

        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.RichText)
        self.detail.setObjectName("Card")
        self.detail.setMinimumHeight(64)
        lay.addWidget(self.detail)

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
        self.again_btn.clicked.connect(self._again)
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
        self._fill()

    def visible_jobs(self) -> list:
        q = self.search.text().strip().lower()
        p, m, days = self.printer.currentData(), self.material.currentData(), self.days.currentData()
        since = (_dt.datetime.now() - _dt.timedelta(days=days)).isoformat() if days else ""
        out = []
        for j in self.jobs:
            if q and not any(q in str(j.get(k, "")).lower() for k in ("case", "short", "doctor", "file", "lot", "note", "plate")):
                continue
            if (p and j.get("printer") != p) or (m and j.get("material") != m):
                continue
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
            vals = {"case": j.get("case") or (j.get("file", "") + "  · " + tr("hist_no_code")),
                    "doctor": j.get("doctor", ""), "kind": kind_text(j), "printer": j.get("printer", ""), "material": j.get("material", ""),
                    "lot": j.get("lot", ""), "at": when, "time": time, "plate": plate, "result": result_text(j)}
            for c, key in enumerate(self.cols):
                it = QTableWidgetItem(vals[key])
                if key == "result" and j.get("result") == "failed":
                    it.setForeground(Qt.GlobalColor.red)
                elif key == "result" and j.get("result") == "ok":
                    it.setForeground(Qt.GlobalColor.darkGreen)
                self.table.setItem(r, c, it)
        self.count.setText(tr("hist_count").format(len(self.shown), len(self.jobs)))
        self._details()

    def selected(self) -> list:
        rows = sorted({i.row() for i in self.table.selectionModel().selectedIndexes()})
        return [self.shown[r] for r in rows if r < len(self.shown)]

    def _details(self):
        sel = self.selected()
        for b in (self.ok_btn, self.fail_btn, self.plate_ok_btn):
            b.setEnabled(bool(sel))
        self.again_btn.setEnabled(bool(sel))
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
        note = ""
        if result == "failed":
            note, ok = QInputDialog.getText(self, tr("hist_mark_failed"), tr("hist_note_q"))
            if not ok:
                return
        history.mark(folder_of(self.store), [j["id"] for j in sel], result, note.strip())
        for j in sel:                         # show it at once, also before the folder is read again
            j.update(result=result, note=note.strip())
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
                j.update(result="ok", note="")
            self._tell_zoe(todo, "ok")
        self._fill()

    def _again(self):
        """The chosen cases on a plate in the main window, as they were sent; the window closes to show it."""
        jobs = self.selected()
        self.accept()
        self.parent().reprint(jobs)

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
