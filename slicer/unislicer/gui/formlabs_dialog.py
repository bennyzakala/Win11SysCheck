"""Send to Formlabs: the plate's models go through PreFormServer (Formlabs' Local API) to a Form printer."""
from __future__ import annotations

import json
import os
import shutil
import tempfile

import numpy as np

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QProgressBar, QPushButton, QRadioButton, QVBoxLayout)

from .. import formlabs
from .i18n import tr
from .worker import Task

MIN_SEND_GAP = 2.0       # mm: parts never reach the printer closer than this, so a tight plate cannot fuse


def eased_positions(meshes, build, gap: float = MIN_SEND_GAP):
    """Where to place each model (x, y) so the plate keeps its arrangement but no two parts' real outlines
    (model, supports and raft) reach the printer nearer than ``gap`` mm - any that would touch are eased apart,
    kept inside the ``build`` (bx, by) bed. Returns (positions, eased, full): ``eased`` if any part was moved,
    ``full`` if the bed is too packed to guarantee the gap (some may still be close)."""
    from ..layout import spread_to_gap
    from shapely.geometry import MultiPoint
    centers = [((m.bounds[0, :2] + m.bounds[1, :2]) / 2.0) for _n, m in meshes]
    group = (np.min(centers, axis=0) + np.max(centers, axis=0)) / 2.0
    base = [(float(c[0] - group[0]), float(c[1] - group[1])) for c in centers]
    hulls = [MultiPoint(m.vertices[:, :2] - group).convex_hull for _n, m in meshes]
    bed = (-float(build[0]) / 2 + 1.0, -float(build[1]) / 2 + 1.0,
           float(build[0]) / 2 - 1.0, float(build[1]) / 2 - 1.0) if build and len(build) >= 2 else None
    offs, ok = spread_to_gap(hulls, gap, bed)
    eased = any(abs(dx) > 1e-2 or abs(dy) > 1e-2 for dx, dy in offs)
    pos = [(base[k][0] + offs[k][0], base[k][1] + offs[k][1]) for k in range(len(base))]
    return pos, eased, (not ok)


def job_plate_name(job: str) -> str:
    """The name of the one-file plate sent when UniSlicer's arrangement is kept."""
    return (job or "").strip() or "UniSlicer plate"


STEP_KEYS = {"scene": "fl_step_scene", "import": "fl_step_import", "orient": "fl_step_orient",
             "supports": "fl_step_supports", "layout": "fl_step_layout", "check": "fl_step_check",
             "save": "fl_step_save", "print": "fl_step_print", "done": "fl_step_done"}


class _Failed:
    def __init__(self, message: str):
        self.message = message


class FormlabsDialog(QDialog):
    """``export_meshes(mode)`` returns [(name, Mesh)] of the models to send ("auto"/"mini_rafts_on_bp": models
    alone; "none": with UniSlicer's supports)."""

    def __init__(self, store, export_meshes, job_name: str, client: formlabs.Client | None = None, parent=None,
                 material: str = ""):
        super().__init__(parent)
        self.wanted_material = material      # the Formlabs resin chosen in UniSlicer (e.g. "Grey V5")
        self.setWindowTitle(tr("fl_title"))
        self.setMinimumWidth(560)
        self.store = store
        self.export_meshes = export_meshes
        self.client = client or formlabs.Client(port=int(store.value("formlabs_port", formlabs.DEFAULT_PORT)))
        self.types: list[dict] = []
        self.devices: list[dict] = []
        self.task: Task | None = None
        lay = QVBoxLayout(self)
        intro = QLabel(tr("fl_intro"))
        intro.setWordWrap(True)
        intro.setObjectName("Faint")
        lay.addWidget(intro)
        form = QFormLayout()
        lay.addLayout(form)
        # PreFormServer
        self.exe = QLineEdit(formlabs.find_server(str(store.value("formlabs_exe", "") or "")))
        self.exe.setPlaceholderText("PreFormServer.exe")
        browse = QPushButton(tr("fl_browse"))
        browse.clicked.connect(self._browse)
        get = QPushButton(tr("fl_download"))
        get.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(formlabs.DOWNLOAD_PAGE)))
        row = QHBoxLayout()
        row.addWidget(self.exe, 1)
        row.addWidget(browse)
        row.addWidget(get)
        form.addRow(tr("fl_server"), row)
        self.server_state = QLabel(tr("fl_not_connected"))
        self.connect_btn = QPushButton(tr("fl_connect"))
        self.connect_btn.clicked.connect(self._connect)
        row = QHBoxLayout()
        row.addWidget(self.server_state, 1)
        row.addWidget(self.connect_btn)
        form.addRow("", row)
        # printer
        self.printer = QComboBox()
        self.printer.setEditable(True)                 # a serial name or an IP address can be typed in
        self.printer.lineEdit().setPlaceholderText(tr("fl_printer_hint"))
        last = str(store.value("formlabs_printer", "") or "")
        if last:
            self.printer.addItem(last, {"id": last})
        self.find_btn = QPushButton(tr("fl_find"))
        self.find_btn.clicked.connect(self._find)
        self.printer.currentIndexChanged.connect(self._printer_chosen)
        row = QHBoxLayout()
        row.addWidget(self.printer, 1)
        row.addWidget(self.find_btn)
        form.addRow(tr("fl_printer"), row)
        # material
        self.ptype, self.material, self.setting = QComboBox(), QComboBox(), QComboBox()
        self.ptype.currentIndexChanged.connect(self._fill_materials)
        self.material.currentIndexChanged.connect(self._fill_settings)
        form.addRow(tr("fl_type"), self.ptype)
        form.addRow(tr("fl_material"), self.material)
        form.addRow(tr("fl_layer"), self.setting)
        # the resin bottle's batch for the print log (optional, remembered per resin until it changes)
        self.lot = QLineEdit()
        self.lot.setPlaceholderText(tr("hist_lot_ph"))
        form.addRow(tr("hist_lot"), self.lot)
        self.material.currentIndexChanged.connect(
            lambda _i: self.lot.setText(str(self.store.value("lot/fl/" + self.material.currentText(), "") or "")))
        self._ready = None             # the plate PreForm prepared to be looked at: sent as it was seen
        self.may_send = None           # asked with the resin's name before a plate goes to a printer
        self.on_sent = None            # called (printer, info) after a plate reached a printer: the print log
        # how
        self.supports = QComboBox()
        self.supports.addItem(tr("fl_sup_auto"), "auto")
        self.supports.addItem(tr("fl_sup_mine"), "none")
        self.supports.addItem(tr("fl_sup_plate"), "mini_rafts_on_bp")
        self._lab = None                 # is it a printer with the lab's own supports (Form 4B, 4BL)?
        self._supports_for_printer()
        self.ptype.currentIndexChanged.connect(self._supports_for_printer)
        self.printer.currentIndexChanged.connect(self._supports_for_printer)
        form.addRow(tr("fl_supports"), self.supports)
        self.orient = QCheckBox(tr("fl_orient"))
        self.orient.setChecked(str(store.value("formlabs_orient", "false")) == "true")
        form.addRow("", self.orient)
        self.job = QLineEdit(job_name)
        form.addRow(tr("fl_job"), self.job)
        self.now = QRadioButton(tr("fl_now"))
        self.queue = QRadioButton(tr("fl_queue"))
        (self.queue if str(store.value("formlabs_queue", "false")) == "true" else self.now).setChecked(True)
        row = QHBoxLayout()
        row.addWidget(self.now)
        row.addWidget(self.queue)
        row.addStretch(1)
        form.addRow("", row)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.hide()
        self.status = QLabel("")
        self.status.setWordWrap(True)
        lay.addWidget(self.bar)
        lay.addWidget(self.status)
        buttons = QHBoxLayout()
        self.form_btn = QPushButton(tr("fl_save_form"))
        self.form_btn.clicked.connect(self._save_form)
        self.show_btn = QPushButton(tr("flp_show"))
        self.show_btn.setToolTip(tr("flp_show_tip"))
        self.show_btn.clicked.connect(self._show_plate)
        self.send_btn = QPushButton(tr("fl_send"))
        self.send_btn.setObjectName("Primary")
        self.send_btn.setDefault(True)
        self.send_btn.clicked.connect(self._send)
        close = QPushButton(tr("close"))
        close.clicked.connect(self.reject)
        buttons.addWidget(self.form_btn)
        buttons.addStretch(1)
        buttons.addWidget(close)
        buttons.addWidget(self.show_btn)
        buttons.addWidget(self.send_btn)
        lay.addLayout(buttons)
        self._busy(False)

    # ------------------------------------------------------------ helpers
    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("fl_server"), os.path.dirname(self.exe.text()),
                                              "PreFormServer (PreFormServer*)")
        if path:
            self.exe.setText(path)
            self.store.setValue("formlabs_exe", path)

    def _busy(self, on: bool, text: str = ""):
        for w in (self.connect_btn, self.find_btn, self.send_btn, self.show_btn, self.form_btn):
            w.setEnabled(not on and (w is self.connect_btn or bool(self.types)))
        self.bar.setVisible(on)
        if text or not on:
            self.status.setText(text)

    def _run(self, fn, done, text: str):
        if self.task is not None and self.task.isRunning():
            return
        self._busy(True, text)

        def guarded(progress, cancelled):
            try:
                return fn(progress, cancelled)
            except formlabs.FormlabsError as e:     # PreForm's answer: shown here, not a program-bug report
                return _Failed(str(e))

        self.task = Task(guarded, self)
        self.task.progress.connect(lambda stage, f: self.status.setText(tr(STEP_KEYS.get(stage, "fl_working"))))

        def ok(result):
            if isinstance(result, _Failed):
                self._busy(False, tr("fl_failed").format(result.message))
                return
            self._busy(False)
            done(result)

        def bad(message):
            self._busy(False, tr("fl_failed").format(message) if message else "")

        self.task.succeeded.connect(ok)
        self.task.failed.connect(bad)
        self.task.start()

    def ensure_connected(self, progress=None, cancelled=None):
        exe = self.exe.text().strip()
        self.client.start(exe)
        return self.client.version(), self.client.materials()

    # ------------------------------------------------------------ actions
    def _connect(self):
        self.store.setValue("formlabs_exe", self.exe.text().strip())

        def done(result):
            version, types = result
            self.types = types
            self.server_state.setText(tr("fl_connected").format(version))
            self.ptype.blockSignals(True)
            self.ptype.clear()
            for t in types:
                self.ptype.addItem(t["label"])
            self.ptype.blockSignals(False)
            want = str(self.store.value("formlabs_type", "") or "")
            self.ptype.setCurrentIndex(max(0, self.ptype.findText(want)))
            self._fill_materials()
            self._busy(False)

        self._run(lambda p, c: self.ensure_connected(p, c), done, tr("fl_starting"))

    def _find(self):
        ip = self.printer.currentText().strip() if self.printer.currentText().strip().count(".") == 3 else ""

        def done(devices):
            self.devices = devices
            current = self.printer.currentText()
            self.printer.blockSignals(True)
            self.printer.clear()
            for d in devices:
                label = f"{d.get('id', '')} · {d.get('product_name', '')} · {d.get('ip_address', '')} · {d.get('status', '')}"
                self.printer.addItem(label, d)
            if not devices and current:
                self.printer.addItem(current, {"id": current})
            self.printer.blockSignals(False)
            self._printer_chosen()
            self.status.setText(tr("fl_found").format(len(devices)))

        self._run(lambda p, c: self.client.discover(10, ip, c), done, tr("fl_searching"))

    def _printer_chosen(self, *_):
        """Pick the printer type (and the resin of the tank in it) for the chosen printer."""
        d = self.printer.currentData() or {}
        i = formlabs.match_printer_type(self.types, d.get("product_name", ""))
        if i >= 0:
            self.ptype.setCurrentIndex(i)
        tank = d.get("tank_material_code") or ""
        if tank and 0 <= self.ptype.currentIndex() < len(self.types):
            for k, m in enumerate(self.types[self.ptype.currentIndex()]["materials"]):
                if any(s["scene_settings"].get("material_code") == tank for s in m["settings"]):
                    self.material.setCurrentIndex(k)
                    break

    def _supports_for_printer(self, *_):
        """The Form 4B and 4BL have the lab's own supports and raft in place of PreForm's usual ones, and
        remember their own choice, so one made for another Formlabs printer never comes along."""
        d = self.printer.currentData()
        product = d.get("product_name", "") if isinstance(d, dict) else ""
        lab = formlabs.has_lab_supports(product or self.ptype.currentText())
        if lab == self._lab:
            return
        self._lab = lab
        k = self.supports.findData("lab")
        if lab:
            self.supports.insertItem(0, tr("fl_sup_lab"), "lab")
        elif k >= 0:
            self.supports.removeItem(k)
        self.supports.setItemText(self.supports.findData("auto"), tr("fl_sup_usual" if lab else "fl_sup_auto"))
        idx = self.supports.findData(str(self.store.value(self._supports_key(), "") or ""))
        self.supports.setCurrentIndex(max(0, idx))

    def _supports_key(self) -> str:
        return "formlabs_supports_lab" if self._lab else "formlabs_supports"

    def _fill_materials(self, *_):
        self.material.blockSignals(True)
        self.material.clear()
        i = self.ptype.currentIndex()
        mats = self.types[i]["materials"] if 0 <= i < len(self.types) else []
        for m in mats:
            self.material.addItem(m["label"])
            self.material.setItemData(self.material.count() - 1, m.get("description", ""), Qt.ToolTipRole)
        self.material.blockSignals(False)
        want = str(self.store.value("formlabs_material", "") or "")
        k = self._match_material(self.wanted_material) if self.wanted_material else -1
        self.material.setCurrentIndex(k if k >= 0 else max(0, self.material.findText(want)))
        self._fill_settings()

    def _match_material(self, name: str) -> int:
        """Index of PreForm's resin named like ``name`` ("Grey V5" matches "Grey V5" or "Grey Resin V5"), -1 if none."""
        def words(t):
            return [w for w in "".join(ch.lower() if ch.isalnum() else " " for ch in t).split() if w != "resin"]
        want = words(name)
        if not want:
            return -1
        for k in range(self.material.count()):
            if words(self.material.itemText(k)) == want:
                return k
        for k in range(self.material.count()):
            have = words(self.material.itemText(k))
            if all(w in have for w in want):
                return k
        return -1

    def _fill_settings(self, *_):
        self.setting.clear()
        for s in self._settings():
            self.setting.addItem(s["label"], s["scene_settings"])
        want = str(self.store.value("formlabs_layer", "") or "")
        self.setting.setCurrentIndex(max(0, self.setting.findText(want)))

    def _settings(self) -> list[dict]:
        i, k = self.ptype.currentIndex(), self.material.currentIndex()
        if 0 <= i < len(self.types) and 0 <= k < len(self.types[i]["materials"]):
            return self.types[i]["materials"][k]["settings"]
        return []

    def _printer_id(self) -> str:
        """The printer to send to: its IP address (or serial name) from the list, or what was typed."""
        d = self.printer.currentData()
        text = self.printer.currentText().strip()
        if isinstance(d, dict) and d.get("id") and text == self.printer.itemText(self.printer.currentIndex()):
            return str(d.get("ip_address") or d["id"])
        return text

    def _choices(self) -> str:
        """All that decides how PreForm prepares the plate: another choice, and the plate seen is not it."""
        return json.dumps([self.setting.currentData(), self.supports.currentData(), self.orient.isChecked()],
                          sort_keys=True, default=str)

    def _drop_ready(self) -> None:
        if self._ready is not None:
            shutil.rmtree(os.path.dirname(self._ready["form"]), ignore_errors=True)
            self._ready = None

    def _job(self, printer: str, save_form: str, look: bool = False):
        scene = self.setting.currentData()
        if not scene:
            self.status.setText(tr("fl_need_material"))
            return
        mode = self.supports.currentData()
        st = self.store.setValue
        st("formlabs_type", self.ptype.currentText())
        st("formlabs_material", self.material.currentText())
        st("formlabs_layer", self.setting.currentText())
        st(self._supports_key(), mode)
        st("formlabs_orient", "true" if self.orient.isChecked() else "false")
        st("formlabs_queue", "true" if self.queue.isChecked() else "false")
        if printer:
            st("formlabs_printer", printer)
        folder = tempfile.mkdtemp(prefix="unislicer-formlabs-")
        from ..mesh import save_stl
        paths = []
        meshes = self.export_meshes(mode)
        # the models already carry UniSlicer's supports and arrangement: keep that exact plate on the printer -
        # send each at its own spot and let PreFormServer skip its auto-layout (otherwise it re-arranges, turns
        # and repacks a full plate, which is both slow and a different plate). Re-centre the group on the bed so
        # it never matters where UniSlicer's origin is.
        positions = None
        gap_eased = gap_full = False
        if mode == "none" and len(meshes) > 1:
            ti = self.ptype.currentIndex()
            bld = self.types[ti].get("build") if 0 <= ti < len(self.types) else []
            positions, gap_eased, gap_full = eased_positions(meshes, bld, MIN_SEND_GAP)
        to_write = meshes
        if positions is not None:
            # PreForm's import takes no position - every model it imports lands at the platform centre, so
            # separate files would all stack there and fuse into one lump. Send the whole plate as ONE file
            # instead, each part moved to its (eased) spot, so the arrangement cannot be lost on the way.
            from ..mesh import Mesh
            placed = []
            for (_name, mesh), (px, py) in zip(meshes, positions):
                c = (mesh.bounds[0, :2] + mesh.bounds[1, :2]) / 2.0
                placed.append(mesh.translated([px - float(c[0]), py - float(c[1]), 0.0]))
            to_write = [(job_plate_name(self.job.text()), Mesh.merge(placed, "plate"))]
        for k, (name, mesh) in enumerate(to_write):
            safe = "".join(ch if ch.isalnum() or ch in "-_ ." else "_" for ch in (name or "model"))[:60] or "model"
            path = os.path.join(folder, f"{k + 1:02d}_{safe}.stl")
            save_stl(mesh, path)
            paths.append(path)
        # PreForm engraves the model's name on its raft: the case's own name, not the temporary file's
        names = [os.path.splitext(n)[0] if n.lower().endswith((".stl", ".obj", ".ply", ".3mf")) else n for n, _m in to_write]
        if not paths:
            self.status.setText(tr("fl_nothing"))
            return
        job_name = self.job.text().strip() or "UniSlicer"
        scene_resin = self.material.currentText()
        print_now = None if not printer else not self.queue.isChecked()
        choices = self._choices()
        ready = self._ready if self._ready is not None and self._ready["choices"] == choices else None
        if ready is None:
            self._drop_ready()
        else:
            gap_eased, gap_full = ready["gaps"]
        if look:
            if ready is not None:
                for p in paths:
                    os.remove(p)
                return self._look(ready)
            save_form = os.path.join(tempfile.mkdtemp(prefix="unislicer_look_"), "plate.form")
        keep = ""
        if printer and self.on_sent is not None:       # the plate as PreForm made it, kept for "print again exactly"
            keep = save_form = os.path.join(tempfile.mkdtemp(prefix="unislicer_send_"), "plate.form")
        footprint = sum(float(np.prod(m.bounds[1, :2] - m.bounds[0, :2])) for _n, m in meshes)
        i = self.ptype.currentIndex()
        build = self.types[i].get("build") if 0 <= i < len(self.types) else []
        plate = float(build[0]) * float(build[1]) if len(build) >= 2 else 0.0

        def work(progress, cancelled):
            try:
                if ready is not None:                  # the very plate that was looked at, nothing made anew
                    if save_form:
                        shutil.copyfile(ready["form"], save_form)
                    if printer:
                        self.client.print_form(ready["form"], printer, job_name, print_now=print_now,
                                               progress=progress, cancelled=cancelled)
                    return dict(ready["result"])
                return self.client.send(paths, dict(scene), printer, job_name, supports=mode, names=names,
                                        orient=self.orient.isChecked(), keep=positions is not None,
                                        print_now=print_now, save_form=save_form,
                                        progress=progress, cancelled=cancelled)
            except formlabs.FormlabsError as e:
                # PreForm's own answer (does not fit, printer not found...) is a message, not a program bug
                if e.code == "LAYOUT_DOES_NOT_FIT":
                    return {"too_big": True}
                if e.code == "LAB_SUPPORTS_NEED_NEWER_SERVER":
                    return {"error": tr("fl_lab_old")}
                if e.code == "LAB_SUPPORTS_NOT_FOR_RESIN":
                    return {"error": tr("fl_lab_resin").format(scene_resin)}
                if e.code == "RAFTS_NOT_JOINED":
                    return {"error": tr("fl_not_joined")}
                return {"error": str(e)}
            except BaseException:                      # stopped: the copy goes nowhere
                if keep:
                    shutil.rmtree(os.path.dirname(keep), ignore_errors=True)
                raise
            finally:
                for p in paths:
                    try:
                        os.remove(p)
                    except OSError:
                        pass

        def done(result):
            logged = False
            try:
                logged = show(result)
            finally:
                if keep and not logged:                # not sent, so nobody took the copy over
                    shutil.rmtree(os.path.dirname(keep), ignore_errors=True)

        def show(result) -> bool:
            logged = False
            if result.get("error"):
                self.status.setText(tr("fl_failed").format(result["error"]))
                return logged
            if result.get("too_big"):
                self.status.setText(tr("fl_too_big").format(len(meshes), footprint / 100.0,
                                                            plate / 100.0 if plate else 0.0, self.ptype.currentText()))
                return logged
            if look:
                self._ready = {"choices": choices, "form": save_form, "result": result, "gaps": (gap_eased, gap_full)}
                self._look(self._ready)
                return logged
            if printer:
                self.store.setValue("lot/fl/" + self.material.currentText(), self.lot.text().strip())
                if self.on_sent is not None:
                    try:
                        self.on_sent(printer, {"material": self.material.currentText(), "lot": self.lot.text().strip(),
                                               "setting": self.setting.currentText(),
                                               "time_s": result.get("print_time_s"), "job": job_name,
                                               "form": keep if os.path.isfile(keep) else ""})
                        logged = os.path.isfile(keep)
                    except Exception:
                        pass                       # the log never stops a send
            lines = [tr("fl_sent").format(printer) if printer else tr("fl_saved").format(save_form)]
            lines += self._notes(result, gap_eased, gap_full)
            self.status.setText("\n".join(lines))
            return logged

        self._run(work, done, tr("fl_sending").format(len(meshes)))

    @staticmethod
    def _notes(result, gap_eased: bool, gap_full: bool) -> list[str]:
        bad = formlabs.validation_problems(result.get("validation"))
        lines = []
        if int(result.get("pieces") or 0) > 1:
            lines.append("⚠ " + tr("fl_pieces").format(result["pieces"]))
        elif result.get("pieces"):
            lines.append(tr("fl_one_piece"))
        if gap_full:
            lines.append(tr("fl_gap_full").format(MIN_SEND_GAP))
        elif gap_eased:
            lines.append(tr("fl_gap_eased").format(MIN_SEND_GAP))
        if result.get("print_time_s"):
            from .. import gcode
            lines.append(tr("fl_time").format(gcode.format_duration(result["print_time_s"])))
        if any(bad.values()):
            lines.append(tr("fl_warnings").format(bad["cups"], bad["unsupported_minima"], bad["undersupported"]))
        return lines

    def _look(self, ready) -> None:
        """The plate as PreForm prepared it, in pictures; sent from there it goes exactly as it was seen."""
        from .formlabs_preview import FormlabsPreview
        dlg = FormlabsPreview(self.client, ready["form"], self._notes(ready["result"], *ready["gaps"]), self)
        send = dlg.exec() == QDialog.Accepted
        dlg.deleteLater()
        self.status.setText(tr("flp_ready"))
        if send:
            self._send()

    def _show_plate(self):
        self._job("", "", look=True)

    def _send(self):
        printer = self._printer_id()
        if not printer:
            self.status.setText(tr("fl_need_printer"))
            return
        if self.may_send is not None and not self.may_send(self.material.currentText()):
            return
        self._job(printer, "")

    def _save_form(self):
        last = str(self.store.value("export_dir", os.path.expanduser("~")))
        path, _ = QFileDialog.getSaveFileName(self, tr("fl_save_form"),
                                              os.path.join(last, (self.job.text().strip() or "UniSlicer") + ".form"),
                                              "PreForm (*.form)")
        if path:
            self._job("", path)

    def closeEvent(self, e):
        if self.task is not None and self.task.isRunning():
            self.task.cancel()
            self.task.wait(3000)
        super().closeEvent(e)

    def done(self, result: int) -> None:
        self._drop_ready()
        super().done(result)
