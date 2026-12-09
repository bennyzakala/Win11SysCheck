"""Jobs from ZOE: the day's cases from ZOE's manifest, filtered by department (MODEL on when it opens), checked
before loading, planned over plates for the chosen printer, and loaded straight from the server - no download.
What was loaded or sent is written to UniSlicer's own status folder for ZOE to show (unislicer.zoe)."""
from __future__ import annotations

import datetime as _dt

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar,
                               QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from .. import zoe
from . import theme
from .i18n import tr

DEFAULT_DEPARTMENTS = ("MODEL",)          # the lab's choice (2026-12-09): models first, the rest by a click
KIND_KEYS = {"model": "zoe_k_model", "antag": "zoe_k_antag", "die": "zoe_k_die", "tissue": "zoe_k_tissue",
             "modelbase": "zoe_k_modelbase", "modeldie": "zoe_k_die", "modelgingiva": "zoe_k_tissue",
             "denture_print": "zoe_k_denture", "denture_monoblock": "zoe_k_monoblock",
             "denture_shell": "zoe_k_shell", "splint": "zoe_k_splint", "crown": "zoe_k_crown"}
SIZE_KEYS = {"units_or_bridge_up_to_4": "zoe_s_units", "half_jaw": "zoe_s_half", "full_jaw": "zoe_s_full"}
WARN_KEYS = {"broken": "zoe_w_broken", "ambiguous": "zoe_w_ambiguous", "no_fixed": "zoe_w_no_fixed",
             "none": "zoe_w_none"}
GREY, AMBER = QColor("#7f8796"), QColor("#f0b44c")


def roots(store) -> tuple[str, str]:
    return (str(store.value("zoe_root", "") or "") or zoe.DEFAULT_ROOT,
            str(store.value("zoe_status", "") or "") or zoe.DEFAULT_STATUS)


def parts_text(parts: list) -> str:
    bits = []
    for kind, n in zoe.parts_summary(parts).items():
        name = tr(KIND_KEYS.get(kind, "zoe_k_other"))
        bits.append(name if n == 1 else f"{n} × {name}")
    return " · ".join(bits)


class ZoeDialog(QDialog):
    def __init__(self, window, parent=None, today: _dt.date | None = None):
        super().__init__(parent or window)
        self.mw = window
        self.store = window.store
        self.setWindowTitle(tr("zoe_title"))
        self.resize(1240, 700)
        self.rows: list[dict] = []
        self.status: dict = {}
        self.plates: list[dict] = []
        self.planned_for: tuple = ()
        today = today or _dt.date.today()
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
        for i in range(8):
            d = today - _dt.timedelta(days=i)
            self.day.addItem(d.strftime("%d.%m.%Y") + (" " + tr("zoe_today") if i == 0 else ""), d)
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
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("zoe_search"))
        self.search.textChanged.connect(self._fill)
        top.addWidget(self.search, 1)
        lay.addLayout(top)

        cols = ["", tr("hist_c_case"), tr("zoe_c_department"), tr("hist_c_kind"), tr("zoe_c_teeth"),
                tr("zoe_c_parts"), tr("zoe_c_state"), tr("zoe_c_note")]
        self.table = QTableWidget(0, len(cols))
        self.table.setHorizontalHeaderLabels(cols)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for c, w in enumerate((34, 150, 80, 110, 120, 300, 90)):
            self.table.setColumnWidth(c, w)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemChanged.connect(self._ticked)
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
        self.load_btn.clicked.connect(self.load)
        bot.addWidget(self.load_btn)
        self.plate_pick = QComboBox()
        self.plate_pick.setVisible(False)
        self.plate_pick.currentIndexChanged.connect(self._plate_label)
        bot.addWidget(self.plate_pick)
        self.split_btn = QPushButton(theme.icon("grid", theme.TEXT, 16), tr("zoe_split_plates") + "…")
        self.split_btn.clicked.connect(lambda: self.plan(max_plates=0))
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
    def current_day(self) -> _dt.date:
        return self.day.currentData()

    def reload(self, *_):
        root, status_root = roots(self.store)
        day = self.current_day()
        folder = zoe.day_folder(root, day)
        try:
            manifest = zoe.read_manifest(root, day)
        except zoe.ZoeError as e:
            self.rows = []
            self.source.setText(tr("zoe_err_" + str(e)).format(folder))
            self._departments([])
            self._fill()
            return
        self.rows = zoe.job_rows(manifest)
        self.status = zoe.read_status(status_root, day)
        when = str(manifest.get("written_at", ""))[11:16]
        n = sum(1 for r in self.rows if r["resin"])
        self.source.setText(tr("zoe_source").format(day.strftime("%d.%m.%Y"), "⁦" + folder + "⁩", when, n))
        self._departments(zoe.resin_departments(manifest))
        self._forget_plan()
        self._fill()

    def _departments(self, names: list[str]):
        while self.dept_box.count():
            w = self.dept_box.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        self.dept_checks = {}
        for name in names:
            c = QCheckBox(name)
            c.setChecked(name in DEFAULT_DEPARTMENTS)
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
        out = []
        for r in self.rows:
            if not r["resin"] or r["department"] not in on:
                continue
            if ready_only and (r["status"] not in ("", "ready") or (self.sent(r) or {}).get("status") in ("sent", "exported")):
                continue
            if text and text not in r["sod"].lower() and text not in " ".join(map(str, r["teeth"])):
                continue
            out.append(r)
        return out

    def _fill(self, *_):
        self.table.blockSignals(True)
        rows = self.visible()
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            st = self.sent(r) or {}
            done = st.get("status") in ("sent", "exported")
            tick = QTableWidgetItem()
            tick.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            if "checked" not in r:
                r["checked"] = not r["warnings"] and not st and r["status"] in ("", "ready") and bool(r["parts"])
            tick.setCheckState(Qt.Checked if r["checked"] else Qt.Unchecked)
            tick.setData(Qt.UserRole, r["sod"])
            self.table.setItem(i, 0, tick)
            teeth = " ".join(map(str, r["teeth"])) if len(r["teeth"]) <= 6 else tr("zoe_n_teeth").format(len(r["teeth"]))
            if st:
                state = tr("zoe_st_" + st.get("status", "loaded"))
            else:
                state = tr("zoe_st_ready") if r["status"] in ("", "ready") else r["status"]
            notes = [tr(WARN_KEYS[w]) for w in r["warnings"] if w in WARN_KEYS]
            if r["skipped"]:
                notes.append(tr("zoe_w_skipped").format(len(r["skipped"])))
            if st:
                notes.insert(0, " · ".join(x for x in (st.get("printer", ""), st.get("plate", ""), st.get("computer", "")) if x))
            cells = (r["sod"], r["department"], tr(SIZE_KEYS.get(r["size_class"], "zoe_s_unknown")), teeth,
                     parts_text(r["parts"]), state, " · ".join(n for n in notes if n))
            for c, text in enumerate(cells, 1):
                it = QTableWidgetItem(text)
                if done:
                    it.setForeground(QBrush(GREY))
                elif c == 7 and r["warnings"]:
                    it.setForeground(QBrush(AMBER))
                self.table.setItem(i, c, it)
        self.table.blockSignals(False)
        self._count()

    def _ticked(self, item):
        if item.column() != 0:
            return
        sod = item.data(Qt.UserRole)
        for r in self.rows:
            if r["sod"] == sod:
                r["checked"] = item.checkState() == Qt.Checked
        self._forget_plan()
        self._count()

    def chosen(self) -> list[dict]:
        return [r for r in self.visible() if r.get("checked") and r["parts"]]

    def _count(self):
        ch = self.chosen()
        self.count.setText(tr("zoe_count").format(len(ch), sum(len(r["parts"]) for r in ch)))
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
        amb = [(r, p) for r in rows for p in r["parts"] if p.get("ambiguous")]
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
            for r in rows:
                items = []
                for p in r["parts"]:
                    why = zoe.check_part(p)
                    if why:
                        bad.append((r["sod"], p["path"], why))
                        continue
                    try:
                        for m in load_mesh(p["path"]):
                            items.append((SceneObject.from_mesh(m), p.get("kind", "")))
                    except Exception:
                        bad.append((r["sod"], p["path"], "read"))
                groups.append((r["sod"], items))
            return groups, bad
        return self.mw._in_background(work)

    def plan(self, max_plates: int = 0):
        from .. import layout
        from ..scene import plate_area
        rows = self.chosen()
        if not rows or not self._ambiguous_choice(rows):
            return
        self.result.setText(tr("zoe_planning"))
        groups, bad = self._read_groups(rows)
        if bad:
            self._report_bad(bad)
        cfg = self.mw.settings.config()
        opts = self.mw._layout_defaults()
        options = layout.LayoutOptions(**{k: opts[k] for k in ("strategy", "spacing", "margin", "rotation", "anchor",
                                                               "sort")})
        def area(g):
            return -sum(float(o.world_size()[0] * o.world_size()[1]) for o, _ in g[1])
        groups.sort(key=area)                                       # the big cases first pack best
        plates = self.mw._in_background(lambda: zoe.plan_plates(groups, plate_area(cfg), options,
                                                                allow_split=self.split.isChecked(),
                                                                max_plates=max_plates))
        self.plates = [p for p in plates if not p.get("later")]
        later = [p for p in plates if p.get("later")]
        self.planned_for = tuple(r["sod"] for r in rows)
        total = sum(len(items) for _, items in groups)
        first = self.plates[0] if self.plates else {"cases": [], "objects": []}
        self.bar.setRange(0, max(1, total))
        self.bar.setValue(len(first["objects"]))
        text = tr("zoe_fit").format(len(first["objects"]), total, len(first["cases"]))
        if first.get("too_big"):
            text = tr("zoe_too_big").format(first["cases"][0])
        if first.get("split"):
            text += " " + tr("zoe_split_note").format(", ".join(first["split"]))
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
    def load(self):
        rows = self.chosen()
        if not rows:
            return
        if self.plates and self.planned_for == tuple(r["sod"] for r in rows):
            i = max(0, self.plate_pick.currentIndex())
            cases = self.plates[i]["cases"]
            split = set(self.plates[i].get("split", []))
            label = f"{i + 1}/{len(self.plates)}"
        else:
            if not self._ambiguous_choice(rows):
                return
            cases, split, label = [r["sod"] for r in rows], set(), ""
        by_case = {r["sod"]: r for r in rows}
        paths, info = [], {}
        for case in dict.fromkeys(cases):
            r = by_case.get(case)
            if r is None:
                continue
            for p in r["parts"]:
                if case in split and p.get("kind") in zoe.DIE_KINDS:
                    continue                      # its dies go with a later plate
                if p["path"] not in info and not zoe.check_part(p):
                    paths.append(p["path"])
                    info[p["path"]] = (case, " ".join(map(str, r["teeth"])))
        bad = [(by_case[c]["sod"], p["path"], zoe.check_part(p)) for c in cases if c in by_case
               for p in by_case[c]["parts"] if p["path"] not in info and zoe.check_part(p)]
        if bad:
            self._report_bad(bad)
        if not paths:
            return
        from .. import profiles
        name = profiles.load("printers").get(self.printer.currentData() or "", {}).get("name", "")
        self.mw.load_from_zoe(paths, info, self.current_day(), label, name or self.printer.currentText())
        self.status = zoe.read_status(roots(self.store)[1], self.current_day())
        for r in rows:                     # what is on a plate now leaves the list; a split case keeps its dies
            r["parts"] = [p for p in r["parts"] if p["path"] not in info]
            if r["sod"] in {case for case, _ in info.values()}:
                r["checked"] = bool(r["parts"])
        self._forget_plan()
        self._fill()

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
