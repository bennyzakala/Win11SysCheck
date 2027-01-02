"""Main application window."""
from __future__ import annotations

import json
import os
import time
import sys

import numpy as np
from PySide6.QtCore import QEvent, QEventLoop, QObject, QItemSelectionModel, QSettings, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QImage, QKeySequence, QPixmap
from PySide6.QtWidgets import (QApplication, QDialog, QCheckBox, QDoubleSpinBox, QFileDialog, QInputDialog, QFrame, QGridLayout, QHBoxLayout,
                               QLabel, QListWidget, QListWidgetItem, QScrollArea, QMainWindow, QMenu, QMessageBox, QProgressBar,
                               QPushButton, QSizePolicy, QSlider, QToolButton, QVBoxLayout, QWidget)

from .. import __version__, dental_shades, fdm, gcode, orient, primitives, profiles, project, sla, sla_supports
from ..zoe import rgb as zoe_rgb
from ..assistant import Assistant, hollow_saving_ml
from ..mesh import SUPPORTED_EXTENSIONS, Mesh, load_mesh, save_stl
from ..scene import SceneObject, out_of_bounds, plate_area, plate_rect, plate_region
from ..settings import SCHEMA_BY_KEY
from ..slicing import MultiPolygon
from . import i18n, theme
from .action_button import ActionButton
from .assistant_panel import AssistantPanel
from .i18n import label as setting_label, tr
from .preview_data import toolpath_vertices
from .settings_panel import SettingsPanel
from .viewer import Viewer
from .worker import Task

SETTINGS_ORG = "UniSlicer"

# engine messages shown in the UI language
ENGINE_TEXT = {
    "The cavity is too small for the drain holes.": "note_cavity_small",
    "Hollowed without drain holes: uncured resin will stay trapped inside.": "note_no_drain",
    "The model is too thin to hollow with this wall thickness.": "note_too_thin",
    sla.UNIFORM_FORMAT_NOTE: "note_uniform_format",
    sla.RAFT_JOIN_FAILED_NOTE: "note_join_failed",
}


def _same_model(a, b) -> bool:
    """Two network printers of one model, so a print file made for one prints the same on the other: the same printer
    profile, or (the CS+, added without one) the same name up to its number: "Sonic CS+ /1", "Sonic CS+/2"."""
    if a.kind != b.kind:
        return False
    if a.printer_id or b.printer_id:
        return a.printer_id == b.printer_id
    x, y = ((p.name or "").split("/")[0].strip().lower() if "/" in (p.name or "") else "" for p in (a, b))
    return bool(x) and x == y


def zoe_plates_dir() -> str:
    """Where this computer keeps the ZOE plates it sent, until each is seen finished (its own folder)."""
    return os.path.join(os.path.expanduser("~"), ".unislicer")


def _stem(name: str) -> str:
    from ..dental_cad import stem
    return stem(name)


class _OnResize(QObject):
    """Calls ``fn`` when the watched widget is resized (owned by ``parent``: it goes with it)."""

    def __init__(self, parent, fn):
        super().__init__(parent)
        self._fn = fn

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Resize:
            self._fn()
        return False


_ISLAND_TASKS: list = []


def _stop_island_checks_at_exit(task) -> None:
    """An island check still running when Python shuts down (the program ended without closing its window)
    is stopped and waited for first - before the worker pool is ended under it: its thread went on into the
    shutdown and crashed the program (Windows, 0xC0000409)."""
    _ISLAND_TASKS[:] = [t for t in _ISLAND_TASKS if t is not None and _alive(t)]
    _ISLAND_TASKS.append(task)
    if getattr(_stop_island_checks_at_exit, "_registered", False):
        return
    _stop_island_checks_at_exit._registered = True
    import threading

    def stop():
        for t in list(_ISLAND_TASKS):
            try:
                if t.isRunning():
                    t.cancel()
                    t.wait(10000)
            except Exception:
                pass
    try:      # run with the threading shutdown, before the process pool's own exit handler ends its workers
        threading._register_atexit(stop)
    except Exception:
        import atexit
        atexit.register(stop)


def _alive(t) -> bool:
    try:
        return t.isRunning()
    except Exception:            # its C++ object is gone
        return False


def _card(parent=None) -> QFrame:
    f = QFrame(parent)
    f.setObjectName("Card")
    return f


def _title(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setObjectName("SectionTitle")
    return lab


def _spin(lo, hi, step, decimals, suffix="", width=72) -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setDecimals(decimals)
    s.setSuffix(suffix)
    s.setKeyboardTracking(False)
    s.setButtonSymbols(QDoubleSpinBox.NoButtons)
    s.setAlignment(Qt.AlignCenter)
    s.setFixedWidth(width)
    return s


class BarGrip(QLabel):
    """Handle that drags its floating bar around inside the bar's parent; double-click puts it back by the model."""

    def __init__(self, bar, moved, reset):
        super().__init__()
        self._bar, self._moved, self._reset = bar, moved, reset
        self._grab = None
        self.setPixmap(theme.icon("grip", theme.TEXT_DIM, 18).pixmap(18, 18))
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip(tr("bar_drag_tip"))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._grab = e.globalPosition().toPoint() - self._bar.pos()
            e.accept()

    def mouseMoveEvent(self, e):
        if self._grab is None:
            return
        holder = self._bar.parentWidget()
        p = e.globalPosition().toPoint() - self._grab
        x = min(max(0, p.x()), max(0, holder.width() - self._bar.width()))
        y = min(max(0, p.y()), max(0, holder.height() - self._bar.height()))
        self._bar.move(x, y)
        e.accept()

    def mouseReleaseEvent(self, e):
        if self._grab is not None:
            self._grab = None
            self._moved(self._bar.pos())
            e.accept()

    def mouseDoubleClickEvent(self, e):
        self._grab = None
        self._reset()
        e.accept()


class StatTile(QFrame):
    def __init__(self, icon_name: str, caption: str, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"QFrame {{ background: {theme.SURFACE_2}; border-radius: 10px; }}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(8)
        ic = QLabel()
        ic.setPixmap(theme.icon(icon_name, theme.ACCENT, 18).pixmap(18, 18))
        lay.addWidget(ic, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(0)
        self.value = QLabel("—")
        self.value.setObjectName("StatValue")
        self.caption = QLabel(caption)
        self.caption.setObjectName("StatLabel")
        col.addWidget(self.value)
        col.addWidget(self.caption)
        lay.addLayout(col, 1)

    on_set = None                                 # called after every change (the summary next to Slice)

    def set(self, value: str, caption: str | None = None):
        self.value.setText(value)
        if caption:
            self.caption.setText(caption)
        if self.on_set is not None:
            self.on_set()


class _ProjectEnd(list):
    """The undo step New project saves (the whole plate as it was): marks where the next project's steps begin."""


def _dt_today():
    import datetime
    return datetime.date.today()


class MainWindow(QMainWindow):
    languageSwitchRequested = Signal(str)
    themeChangeRequested = Signal(str, str)     # theme name, logo file

    def __init__(self, objects: list[SceneObject] | None = None, carry: dict | None = None):
        """``carry``: what the window this one replaces (a language or theme switch) hands over - see
        ``handover`` - so the plate comes back as it was, supports and all, without building anything again."""
        super().__init__()
        if carry and carry.get("direction") is not None:
            self.setLayoutDirection(carry["direction"])     # set before the children are made
        self.setWindowTitle(f"UniSlicer {__version__}")
        self.setAcceptDrops(True)
        self.store = QSettings(QSettings.defaultFormat(), QSettings.UserScope, SETTINGS_ORG, SETTINGS_ORG)
        self.objects: list[SceneObject] = list(objects or [])
        self.result = None          # ("fdm", plan, text, stats) | ("sla", job, cfg)
        self.result_cfg = None
        self.task: Task | None = None
        self._pre_task: Task | None = None           # background pre-slice (fills the slicer cache)
        # start the worker processes early, in the background: the first slice should not wait for them
        self._later(1500, lambda: __import__("threading").Thread(target=self._prewarm_pool, daemon=True).start())
        self._syncing = False
        self._undo: list = []
        self._redo: list = []
        self._dragging = False
        self._support_cache: dict = {}
        self._sup_pending: dict = {}                 # uid -> a support build waiting for the background
        if carry:                                    # the supports already built, the history, the slice
            self._support_cache.update(carry.get("support_cache") or {})
            self.__dict__["_geometry_cache"] = dict(carry.get("geometry_cache") or {})
            self._undo, self._redo = list(carry.get("undo") or []), list(carry.get("redo") or [])
            self.result, self.result_cfg = carry.get("result"), carry.get("result_cfg")
        self._fit_down: set = set()                  # parts whose fitting surface faced the plate (last generate)
        self.async_supports = os.environ.get("UNISLICER_SYNC_SUPPORTS") != "1"
        self._islands: dict = {}
        self.assistant = Assistant()
        self._orient_gain: dict = {}          # uid -> (orientation key, gain)
        self._model_source: dict = {}         # uid -> "extension|exporting program" (for learned repairs)
        self._model_path: dict = {}           # uid -> the file it came from (print log: the order file's doctor)
        self._burrs: dict = {}                # uid -> (mesh, turn, height): a small burr holds its flat side up
        self._repair_offers: dict = {}        # uid -> repair the user ran on models like this one
        self._orient_task: Task | None = None
        self._dismissed_session: set = set()
        self._seen_problems: set = set()
        self._suggest_timer = QTimer(self)
        self._suggest_timer.setSingleShot(True)
        self._suggest_timer.setInterval(600)
        self._suggest_timer.timeout.connect(lambda: self._after_job(self._suggest_timer, self._refresh_suggestions))

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._build_menu_bar()
        root.addWidget(self._build_top_bar())
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        self.left_panel = self._build_left_panel()
        self.right_panel = self._build_right_panel()
        body.addWidget(self.left_panel)
        body.addWidget(self._build_viewport(), 1)
        body.addWidget(self.right_panel)
        root.addLayout(body, 1)
        self.setCentralWidget(central)
        self.status = QLabel(tr("ready"))
        # a long message must never make the window wider than the screen (the right panel would go off it)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status.setMinimumWidth(0)
        self.statusBar().addWidget(self.status, 1)
        self.outside_btn = QPushButton(tr("plates_outside_next"))   # parts off the plate -> the next plate
        self.outside_btn.setFlat(True)
        self.outside_btn.setCursor(Qt.PointingHandCursor)
        self.outside_btn.setStyleSheet("QPushButton { color: #ff7fcf; font-weight: 700; text-decoration: underline;"
                                       " border: none; padding: 0 8px; }")
        self.outside_btn.setVisible(False)
        self.outside_btn.clicked.connect(self.outside_to_next_plate)
        self.statusBar().addWidget(self.outside_btn)
        if os.environ.get("UNISLICER_SOFTWARE_GL"):
            sw = QLabel("⚠ " + tr("software_gl"))
            sw.setObjectName("Warning")
            sw.setToolTip(tr("software_gl_tip"))
            self.statusBar().addPermanentWidget(sw)
        self.update_btn = QPushButton("⬆ " + tr("upd_available"))
        self.update_btn.setObjectName("Primary")
        self.update_btn.hide()
        self.update_btn.clicked.connect(self.install_update)
        self.statusBar().addPermanentWidget(self.update_btn)
        # a small always-there button by the version number: check for a new version (and install it) on demand
        self.updates_btn = QPushButton(tr("upd_button"))
        self.updates_btn.setObjectName("RowApply")
        self.updates_btn.setCursor(Qt.PointingHandCursor)
        self.updates_btn.setToolTip(tr("upd_button_tip"))
        self.updates_btn.clicked.connect(self.updates_clicked)
        self.statusBar().addPermanentWidget(self.updates_btn)
        ver = QLabel(f"UniSlicer {__version__}")
        ver.setObjectName("Faint")
        self.statusBar().addPermanentWidget(ver)
        self._install_shortcuts()

        for side in ("left", "right"):
            self.set_panel_visible(side, self.store.value(f"{side}_panel", "true") != "false", save=False)
        geo = self.store.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        else:
            self.resize(1560, 940)
        self._fit_to_screen()
        self._apply_printer()
        self._refresh_objects(select=self.objects[0].uid if self.objects else None)
        self.viewer.view_preset("iso")
        self.set_mouse_scheme(str(self.store.value("mouse_scheme", "chitubox")))
        self.settings.set_simple(self.store.value("settings_simple", "false") == "true")
        from .. import updater
        if (self.store.value("upd_auto", "true") == "true" and updater.build_commit()
                and not os.environ.get("UNISLICER_SMOKE_TEST")):
            self._later(5000, lambda: self.check_updates(manual=False))
        if not os.environ.get("UNISLICER_SMOKE_TEST"):     # PreForm Server older than the approved version?
            self._later(20000, lambda: self.check_preform_server(manual=False))
        self.settings.simpleChanged.connect(lambda on: self.store.setValue("settings_simple", "true" if on else "false"))
        self._start_perf_log()
        if carry:
            self._take_over(carry)
        self._plates_changed(now=True)

    def handover(self) -> dict:
        """What a new window needs to carry on where this one is (language / theme switch): the supports
        already built, the geometry indexes, undo / redo, the slice, the camera, the selection and the mode.
        Without it the new window built every model's supports again (14 crowns: ~9 s with the parts shown
        bare meanwhile), and lost the view and the undo history."""
        cam = self.viewer.camera
        return {"support_cache": dict(self._support_cache),
                "geometry_cache": dict(self.__dict__.get("_geometry_cache", {})),
                "undo": list(self._undo), "redo": list(self._redo),
                "result": self.result, "result_cfg": self.result_cfg,
                "camera": (cam.target.copy(), cam.distance, cam.yaw, cam.pitch),
                "selection": [o.uid for o in self.selected_objects()],
                "mode": "preview" if self.preview_btn.isChecked() else "prepare",
                "geometry": self.saveGeometry(), "maximized": self.isMaximized(),
                # models whose holes are being closed: this window's closing is dropped with it, the new one
                # starts it again (they stayed open after a language switch right after loading)
                "closing": [t._uid for t in getattr(self, "_close_tasks", []) if t.isRunning()],
                "plates": self._plates_handover()}

    def being_replaced(self):
        """A new window took this one's place (language / theme switch): nothing new starts here any more, and the
        Go page is not told that UniSlicer closed (a wait of up to 3 s, for something that is not so)."""
        self._replaced = True
        self._sup_pending.clear()
        for t in self.findChildren(QTimer):
            t.stop()
        if getattr(self, "_stall_log", None) is not None:
            self._stall_log.stop()

    def release(self):
        """A window replaced by a language / theme switch drops what it held - the plate, its supports, the
        history, the slice, the model data in the 3D view - so it can be freed (it was kept, and every switch
        added another full plate to the memory)."""
        self._sup_pending.clear()
        for t in self.findChildren(QTimer):            # its timers must not fire on a window that is going
            t.stop()
        from PySide6.QtCore import QThread
        isl = self.__dict__.get("_auto_island_task")
        if isl is not None and isl.isRunning():        # the island check: stopped, not waited for
            isl.cancel()
        for t in self.findChildren(QThread):           # nor its background work outlive it (a thread deleted
            if t.isRunning():                          # while running takes the program down)
                t.wait(15000)
        self._support_cache = {}
        self.__dict__.pop("_geometry_cache", None)
        self._undo, self._redo = [], []
        self.result = None
        self.__dict__.pop("_last_result", None)
        for uid in list(self.viewer.objects):
            self.viewer.remove_object(uid)
        self.objects = []

    def _take_over(self, carry: dict):
        if carry.get("plates"):
            book, i = carry["plates"]
            self.__dict__["_plates"] = book
            self._plate_i = i
        if carry.get("geometry") is not None:
            self.restoreGeometry(carry["geometry"])
        if carry.get("result") is not None:            # building the window cleared it: the slice comes back
            self.result, self.result_cfg = carry["result"], carry.get("result_cfg")
            try:
                _w, n = self._show_result(self.result)   # its layers, slider and estimates, shown again
                self._on_layer(n - 1)
            except Exception:                            # still exportable as it is
                import traceback
                traceback.print_exc()
            self._update_export()
        cam = carry.get("camera")
        if cam is not None:
            c = self.viewer.camera
            c.target, c.distance, c.yaw, c.pitch = np.array(cam[0], dtype=float), cam[1], cam[2], cam[3]
            self.viewer.update()
        uids = {o.uid for o in self.objects}
        sel = [u for u in carry.get("selection") or [] if u in uids]
        self._keep_result = True                     # the same plate, selected again: the slice holds
        try:
            if sel:
                self._refresh_objects(select=sel)
            else:
                self._select_uid(None)
        finally:
            self._keep_result = False
        if carry.get("mode") == "preview" and self.result is not None:
            self._later(0, lambda: self.set_mode("preview", slice_if_needed=False))
        again = set(carry.get("closing") or [])
        if again:                                    # once the old window has gone (it ends the worker processes)
            self._later(0, lambda: [self._start_close(o) for o in self.objects
                                    if o.uid in again and not o.mesh.is_watertight()])

    # ================================================================ layout
    def _fit_to_screen(self):
        """Keep the whole window on its screen (a saved size from a bigger screen, or a long message, must not
        push the right panel off the edge)."""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None or self.isMaximized() or self.isFullScreen():
            return
        avail = screen.availableGeometry()
        g = self.frameGeometry()
        w, h = min(g.width(), avail.width()), min(g.height(), avail.height())
        if (w, h) != (g.width(), g.height()):
            self.resize(max(200, w - (g.width() - self.width())), max(200, h - (g.height() - self.height())))
        g = self.frameGeometry()
        x = min(max(g.x(), avail.x()), avail.right() - g.width() + 1)
        y = min(max(g.y(), avail.y()), avail.bottom() - g.height() + 1)
        if (x, y) != (g.x(), g.y()):
            self.move(x, y)

    def showEvent(self, e):
        super().showEvent(e)
        self._compact_top_bar()
        self._later(0, self._fit_to_screen)

    def _compact_top_bar(self):
        """On a narrow window (small screen, large Windows scaling) the top bar shows icons only, so it never
        forces the window wider than the screen and the labels never clip; the names stay in the tooltips.
        The threshold is the width the bar really needs with full labels (it varies with theme, language and
        font scaling), not a fixed guess - measured once with the labels shown, then cached."""
        tools = getattr(self, "_top_tools", [])
        bar = getattr(self, "_top_bar", None)
        if not tools or bar is None:
            return
        need = getattr(self, "_top_bar_need", None)
        if need is None:
            for b in tools:                              # measure with every label shown
                if b.text():
                    b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            bar.layout().activate()
            need = bar.sizeHint().width()
            if need <= 0:
                return                                   # layout not ready yet; try again on the next resize
            self._top_bar_need = need
        # the window cannot be dragged narrower than its minimum, so a small / scaled screen is the real limit:
        # compare against whichever is smaller, the window or the screen it is on
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry().width() if screen is not None else self.width()
        compact = min(self.width(), avail) < need + 8    # +8 so it does not flip right at the boundary
        style = Qt.ToolButtonIconOnly if compact else Qt.ToolButtonTextBesideIcon
        if tools[0].toolButtonStyle() != style:
            for b in tools:
                if b.text():
                    b.setToolButtonStyle(style)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._compact_top_bar()

    # -------------------------------------------------------------- safe (fewer-cores) processing mode
    SAFE_WORKERS = 2

    def _set_fast_processing(self, on: bool) -> None:
        """The 'Fast processing' menu item: on = all cores, off = the safe cap (fewer cores). Remembered per
        machine, so a known-bad computer keeps the safe cap across restarts until the user turns it back on."""
        from .. import parallel
        if on:
            self.store.setValue("safe_workers", "0")
            parallel.set_safe_cap(None)
            self.status.setText(tr("safe_mode_on"))
        else:
            self.store.setValue("safe_workers", str(self.SAFE_WORKERS))
            parallel.set_safe_cap(self.SAFE_WORKERS)
            self.status.setText(tr("safe_mode_off"))

    def note_safe_mode(self) -> None:
        """Shown once when the safe mode has just turned itself on after a native crash in the worker path."""
        if getattr(self, "safe_mode_act", None) is not None:
            self.safe_mode_act.blockSignals(True)
            self.safe_mode_act.setChecked(False)
            self.safe_mode_act.blockSignals(False)
        self.status.setText(tr("safe_mode_note"))

    def _build_menu_bar(self):
        """Classic File / Edit / Info menus above the toolbar (every action is also on the toolbar or a key).
        Keys are shown as hints only: the window's own shortcuts already handle them, and giving the menu the
        same keys would make Qt treat them as ambiguous and fire neither."""
        bar = self.menuBar()
        bar.setObjectName("MainMenu")

        def add(menu, text, fn, keys="", icon=None):
            text = text.replace("……", "…").replace("…...", "…").replace("...…", "…").replace("......", "...")
            act = menu.addAction(theme.icon(icon) if icon else QIcon(), text + (f"\t{keys}" if keys else ""))
            act.triggered.connect(lambda _c=False: fn())
            return act

        f = bar.addMenu(tr("menu_file"))
        add(f, tr("new_project"), self.new_project, "Ctrl+N", "square")
        add(f, tr("open"), lambda: self._act("open", "menu", self.open_files), "Ctrl+O", "open")
        add(f, tr("open_project"), self.open_project, "", "open")
        recent = f.addMenu(theme.icon("clock"), tr("recent_files"))
        recent.aboutToShow.connect(lambda m=recent: self._fill_recent_into(m))
        add(f, tr("save_project"), lambda: self._act("save_project", "menu", self.save_project), "Ctrl+S", "save")
        f.addSeparator()
        add(f, tr("slice"), lambda: self._act("slice", "menu", self.slice_or_cancel), "Ctrl+R", "layers")
        add(f, tr("export_print"), lambda: self._act("export", "menu", self.export), "Ctrl+E", "download")
        add(f, tr("export_as") + "…", lambda: self.export(ask=True), "", "download")
        add(f, tr("export_stl"), self.export_stl, "", "download")
        add(f, tr("report_save") + "…", lambda: self.save_job_report(), "", "download")
        f.addSeparator()
        add(f, tr("export_library_open"), self.open_export_library, "", "open")
        add(f, tr("export_library_choose") + "…", self.choose_export_library, "", "settings")
        f.addSeparator()
        add(f, tr("net_title") + "…", self.network_printers, "", "wifi")
        add(f, tr("queue_title") + "…", self.queue_dialog, "", "layers")
        add(f, tr("fleet_title") + "…", self.fleet_dialog, "", "wifi")
        add(f, tr("hist_menu") + "…", self.history_dialog, "Ctrl+H", "clock")
        add(f, tr("zoe_menu") + "…", self.zoe_dialog, "Ctrl+J", "download")
        add(f, tr("zoe_board_title") + "…", self.zoe_board_dialog, "Ctrl+Shift+J", "layers")
        f.addSeparator()
        add(f, tr("menu_exit"), self.close, "Alt+F4", "x")

        e = bar.addMenu(tr("menu_edit"))
        add(e, tr("undo"), lambda: self._act("undo", "menu", self.undo), "Ctrl+Z", "undo")
        add(e, tr("redo"), self.redo, "Ctrl+Y", "redo")
        e.addSeparator()
        add(e, tr("select_all"), self.select_all, "Ctrl+A")
        add(e, tr("duplicate"), lambda: self._act("duplicate", "menu", self.duplicate_selected), "Ctrl+D", "copy")
        add(e, tr("multiply") + "…", self.multiply_selected, "", "copy")
        add(e, tr("delete"), self.delete_selected, "Del", "trash")
        e.addSeparator()
        add(e, tr("layout_quick"), lambda: self._act("arrange", "menu", self.arrange_objects), "A", "arrange")
        add(e, tr("auto_layout") + "…", lambda: self.auto_layout(), "Shift+A", "settings")
        self._fill_align_menu(e.addMenu(theme.icon("align"), tr("align_menu")))
        add(e, tr("center"), self.center_selected, "", "center")
        add(e, tr("move_to") + "…", self.move_to_dialog, "", "move")
        add(e, tr("scale_to") + "…", self.scale_dialog, "", "fit")
        add(e, tr("rename"), self.rename_selected, "", "code")
        e.addSeparator()
        add(e, tr("model_settings") + "…", self.model_settings_dialog, "", "settings")
        add(e, tr("texture_title") + "…", self.texture_dialog, "", "grid")
        add(e, tr("void_title") + "…", self.void_body_dialog, "", "drop")
        add(e, tr("cut_height"), self.cut_selected, "", "square")
        add(e, tr("split_parts"), self.split_selected, "", "grid")
        add(e, tr("assemble_models"), self.assemble_selected, "", "align")
        add(e, tr("merge_models"), self.merge_selected, "", "copy")
        add(e, tr("repair_mesh"), self.repair_selected, "", "settings")
        e.addSeparator()
        add(e, tr("hide_models"), self.hide_selected, "", "x")
        add(e, tr("show_all_models"), self.show_all_models)

        i = bar.addMenu(tr("menu_info"))
        add(i, tr("assistant"), self._toggle_assistant, "", "sparkle")
        add(i, tr("estimate_title") + "…", self.estimate_dialog, "", "coin")
        add(i, tr("manual_menu"), self.open_manual, "F1", "bulb")
        add(i, tr("menu_shortcuts"), self.shortcuts_dialog, "", "code")
        i.addSeparator()
        add(i, tr("menu_updates"), self.open_updates_page, "", "download")
        add(i, tr("menu_perf_log"), self.open_perf_log, "", "clock")
        add(i, tr("menu_about") + "…", self.about_dialog, "", "info")
        self.main_menu = bar

    def _fill_recent_into(self, menu):
        """File > Recent: the same list as More > Recent files."""
        menu.clear()
        keep, self.recent_menu = self.recent_menu, menu
        try:
            self._fill_recent()
        finally:
            self.recent_menu = keep

    def shortcuts_dialog(self):
        """Info > Keyboard shortcuts: the guide's shortcut page (made from the same table as the shortcuts)."""
        self.open_manual("shortcuts")

    UPDATES_URL = "https://github.com/bennyzakala/Win11SysCheck/releases/download/unislicer-latest/UniSlicer-Setup.exe"

    def open_updates_page(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl(self.UPDATES_URL))

    def about_dialog(self):
        from .. import __version__
        QMessageBox.about(self, tr("menu_about"), tr("about_text").format(__version__))

    def _build_top_bar(self):
        self._top_tools = []
        bar = QFrame()
        bar.setObjectName("TopBar")
        bar.setFixedHeight(60)
        self._top_bar = bar
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(16, 0, 16, 0)
        lay.setSpacing(6)
        logo = QLabel()
        logo.setPixmap(theme.header_pixmap())
        lay.addWidget(logo)
        word = theme.brand_pixmap("wordmark", 18) if not theme.LOGO_FILE else None
        if word is not None:
            wl = QLabel()
            wl.setPixmap(word)
            lay.addWidget(wl)
            lay.addSpacing(6)
        names = QVBoxLayout()
        names.setSpacing(0)
        t = QLabel("UniSlicer")
        t.setObjectName("AppTitle")
        s = QLabel(tr("app_subtitle"))
        s.setObjectName("AppSubtitle")
        names.addStretch(1)
        names.addWidget(t)
        names.addWidget(s)
        names.addStretch(1)
        lay.addLayout(names)
        lay.addSpacing(24)

        def tool(icon_name, text, tip, slot):
            b = QToolButton()
            b.setObjectName("TextTool")
            b.setIcon(theme.icon(icon_name))
            b.setIconSize(QSize(18, 18))
            b.setText(text)
            b.setToolTip(tip)
            b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            b.setCursor(Qt.PointingHandCursor)
            if slot:
                b.clicked.connect(slot)
            lay.addWidget(b)
            self._top_tools.append(b)
            return b

        tool("square", tr("new_project"), tr("new_project_tip"), lambda: self._act("new_project", "button", self.new_project))
        tool("open", tr("open"), tr("open_tip"), lambda: self._act("open", "button", self.open_files))
        # three buttons of the top bar in one (lab 23.12); each line explains itself on hover, as the buttons did
        self.quick_btn = tool("sparkle", tr("quick_actions"), tr("quick_actions"), None)
        qm = QMenu(self)
        qm.setToolTipsVisible(True)
        for icon, text, tip, slot in (
                ("sparkle", tr("ocp_button"), tr("ocp_tip"), self.one_click_plate),
                ("compass", tr("auto_prepare"), tr("auto_prepare_tip"), self.auto_prepare),
                ("copy", tr("duplicate") + "\tCtrl+D", tr("duplicate"),
                 lambda: self._act("duplicate", "button", self.duplicate_selected))):
            qm.addAction(theme.icon(icon), text, slot).setToolTip(tip)
        self.quick_btn.setMenu(qm)
        self.quick_btn.setPopupMode(QToolButton.InstantPopup)
        arr = tool("arrange", tr("arrange"), tr("arrange_tip"), None)
        am = QMenu(self)
        am.addAction(theme.icon("arrange"), tr("layout_quick") + "\tA", lambda: self._act("arrange", "button", self.arrange_objects))
        am.addAction(theme.icon("settings"), tr("auto_layout") + "…\tShift+A", lambda: self.auto_layout())
        am.addAction(theme.icon("copy"), tr("lay_fill"), self._fill_plate_quick)
        am.addSeparator()
        self._fill_align_menu(am.addMenu(theme.icon("align"), tr("align_menu")))
        arr.setMenu(am)
        arr.setPopupMode(QToolButton.MenuButtonPopup)
        arr.clicked.connect(lambda: self._act("arrange", "button", self.arrange_objects))
        tool("trash", tr("delete"), tr("delete"), self.delete_selected)
        self.undo_btn = tool("undo", "", tr("undo") + " (Ctrl+Z)", lambda: self._act("undo", "button", self.undo))
        self.redo_btn = tool("redo", "", tr("redo") + " (Ctrl+Y)", self.redo)
        # plates that ended and nobody said yet how they came out: seen only while there are such plates
        self.results_btn = tool("clock", "", tr("res_tip"), self.results_dialog)
        self.results_btn.hide()
        more = tool("more", tr("more"), tr("more"), None)
        mm = QMenu(self)
        mm.addAction(theme.icon("square"), tr("new_project") + "\tCtrl+N", self.new_project)
        mm.addAction(theme.icon("open"), tr("open_project"), self.open_project)
        self.recent_menu = mm.addMenu(theme.icon("clock"), tr("recent_files"))
        self.recent_menu.aboutToShow.connect(self._fill_recent)
        mm.addAction(theme.icon("save"), tr("save_project"), lambda: self._act("save_project", "button", self.save_project))
        mm.addSeparator()
        # the rest in groups (lab 20.12: one long list of 40 lines was hard to find things in)
        g_out = mm.addMenu(theme.icon("download"), tr("more_g_export"))
        g_prn = mm.addMenu(theme.icon("wifi"), tr("more_g_printers"))
        shapes = mm.addMenu(theme.icon("shapes"), tr("shapes"))       # was a button of the top bar (moved 23.12)
        shapes.addAction(theme.icon("cube"), tr("shape_cube"), lambda: self.add_mesh(primitives.box(20, 20, 20, "Cube")))
        shapes.addAction(tr("shape_cylinder"), lambda: self.add_mesh(primitives.cylinder(10, 25, 64, "Cylinder")))
        shapes.addAction(tr("shape_sphere"), lambda: self.add_mesh(primitives.sphere(12, 32, 64, "Sphere")))
        shapes.addAction(tr("shape_bridge"), lambda: self.add_mesh(primitives.demo_bridge()))
        shapes.addSeparator()
        shapes.addAction(theme.icon("code"), tr("add_text"), self.add_text)
        shapes.addAction(theme.icon("drop"), tr("void_title") + "…", self.void_body_dialog)
        g_mdl = mm.addMenu(theme.icon("grid"), tr("more_g_model"))
        g_set = mm.addMenu(theme.icon("settings"), tr("more_g_settings"))
        g_hlp = mm.addMenu(theme.icon("bulb"), tr("more_g_help"))
        g_out.addAction(theme.icon("download"), tr("export_as") + "…", lambda: self.export(ask=True))
        g_out.addAction(theme.icon("download"), tr("export_stl"), self.export_stl)
        g_out.addAction(theme.icon("download"), tr("report_save") + "…", lambda: self.save_job_report())
        g_out.addSeparator()
        g_out.addAction(theme.icon("open"), tr("export_library_open"), self.open_export_library)
        g_out.addAction(theme.icon("settings"), tr("export_library_choose") + "…", self.choose_export_library)
        g_out.addSeparator()
        g_out.addAction(theme.icon("coin"), tr("estimate_title") + "…", self.estimate_dialog)
        g_out.addAction(theme.icon("clock"), tr("hist_menu") + "…", self.history_dialog)
        g_out.addAction(theme.icon("clock"), tr("res_title") + "…", self.results_dialog)
        g_out.addSeparator()
        self.report_auto_act = g_out.addAction(tr("report_auto"))
        self.report_auto_act.setCheckable(True)
        self.report_auto_act.setChecked(self.store.value("export_report", "true") == "true")
        self.report_auto_act.toggled.connect(lambda on: self.store.setValue("export_report", "true" if on else "false"))
        self.project_auto_act = g_out.addAction(tr("project_auto"))
        self.project_auto_act.setCheckable(True)
        self.project_auto_act.setChecked(self.store.value("export_project", "true") == "true")
        self.project_auto_act.toggled.connect(lambda on: self.store.setValue("export_project", "true" if on else "false"))
        self.close_holes_act = g_set.addAction(tr("auto_close_holes"))
        self.close_holes_act.setCheckable(True)
        self.close_holes_act.setChecked(self.store.value("auto_close_holes", "true") == "true")
        self.close_holes_act.toggled.connect(lambda on: self.store.setValue("auto_close_holes", "true" if on else "false"))
        self.open_up_act = g_set.addAction(tr("open_up_menu"))
        self.open_up_act.setCheckable(True)
        self.open_up_act.setChecked(self.store.value("crowns_open_up", "true") == "true")
        self.open_up_act.toggled.connect(lambda on: self.store.setValue("crowns_open_up", "true" if on else "false"))
        self.tissue_up_act = g_set.addAction(tr("tissue_up_menu"))
        self.tissue_up_act.setCheckable(True)
        self.tissue_up_act.setChecked(self.store.value("tissue_flat_up", "true") == "true")
        self.tissue_up_act.toggled.connect(lambda on: self.store.setValue("tissue_flat_up", "true" if on else "false"))
        self.tissue_up_btn = None            # the "Flip gingiva" tile of the settings panel (made with the panel)
        self.tissue_up_act.toggled.connect(self._sync_gingiva_tile)
        self.tissue_up_act.toggled.connect(
            lambda on: self.status.setText(tr("tissue_up_on" if on else "tissue_up_off")) if hasattr(self, "status") else None)
        # "Fast processing" is on unless the safe mode turned itself on after a native crash in the worker path
        self.safe_mode_act = g_set.addAction(tr("safe_mode_menu"))
        self.safe_mode_act.setCheckable(True)
        try:
            _cap = int(self.store.value("safe_workers", "0"))
        except (TypeError, ValueError):
            _cap = 0
        self.safe_mode_act.setChecked(_cap <= 0)
        self.safe_mode_act.toggled.connect(self._set_fast_processing)
        g_hlp.addAction(theme.icon("bulb"), tr("manual_menu") + "\tF1", self.open_manual)
        g_hlp.addSeparator()
        g_hlp.addAction(tr("upd_check_now"), lambda: self.check_updates(manual=True))
        self.upd_auto_act = g_hlp.addAction(tr("upd_check_start"))
        self.upd_auto_act.setCheckable(True)
        self.upd_auto_act.setChecked(self.store.value("upd_auto", "true") == "true")
        self.upd_auto_act.toggled.connect(lambda on: self.store.setValue("upd_auto", "true" if on else "false"))
        g_hlp.addAction(tr("pfs_menu"), lambda: self.check_preform_server(manual=True))
        self.parts_act = g_set.addAction(tr("ap_show_menu"))
        self.parts_act.setCheckable(True)
        self.parts_act.setChecked(self.store.value("ap_show", "true") == "true")
        self.parts_act.toggled.connect(lambda on: self.store.setValue("ap_show", "true" if on else "false"))
        self.defects_act = g_set.addAction(tr("show_defects"))
        self.defects_act.setCheckable(True)
        self.defects_act.setChecked(self.store.value("show_defects", "true") == "true")
        self.defects_act.toggled.connect(self._toggle_defects)
        g_set.addSeparator()
        mouse = g_set.addMenu(tr("mouse_menu"))
        self._mouse_acts = {}
        for key in ("chitubox", "classic"):
            act = mouse.addAction(tr(f"mouse_{key}"))
            act.setCheckable(True)
            act.triggered.connect(lambda _=False, k=key: self.set_mouse_scheme(k))
            self._mouse_acts[key] = act
        g_prn.addAction(theme.icon("wifi"), tr("fleet_title") + "…", self.fleet_dialog)
        g_prn.addAction(theme.icon("wifi"), tr("net_title") + "…", self.network_printers)
        g_prn.addAction(theme.icon("wifi"), tr("fl_menu"), self.send_to_formlabs)
        g_prn.addAction(theme.icon("layers"), tr("queue_title") + "…", self.queue_dialog)
        g_prn.addAction(theme.icon("wifi"), tr("remote_title") + "…", self.remote_control)
        g_prn.addSeparator()
        g_prn.addAction(theme.icon("download"), tr("zoe_menu") + "…", self.zoe_dialog)
        g_prn.addAction(theme.icon("sparkle"), tr("cad_title") + "…", self.dental_cad_dialog)
        from .settings_panel import FDM_ENABLED
        if FDM_ENABLED:                                  # filament printing is not offered (resin only)
            g_prn.addAction(theme.icon("layers"), tr("fil_title") + "…", self.filaments_dialog)
        g_mdl.addAction(theme.icon("square"), tr("cut_height"), self.cut_selected)
        g_mdl.addAction(theme.icon("grid"), tr("split_parts"), self.split_selected)
        g_mdl.addAction(theme.icon("copy"), tr("multiply"), self.multiply_selected)
        g_mdl.addSeparator()
        g_mdl.addAction(theme.icon("settings"), tr("repair_mesh"), self.repair_selected)
        g_mdl.addAction(theme.icon("settings"), tr("repair_advanced") + "…", self.repair_advanced_dialog)
        g_mdl.addSeparator()
        g_mdl.addAction(theme.icon("grid"), tr("texture_title") + "…", self.texture_dialog)
        g_mdl.addAction(theme.icon("grid"), tr("pixel_edit") + "…", self.open_layer_editor)
        more.setMenu(mm)
        more.setPopupMode(QToolButton.InstantPopup)
        lay.addStretch(1)

        seg = QFrame()
        seg.setObjectName("Segmented")
        seg.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)   # keep its full width - it must not clip to "epa"/"evi"
        sl = QHBoxLayout(seg)
        sl.setContentsMargins(3, 3, 3, 3)
        sl.setSpacing(2)
        self.prepare_btn = QPushButton(tr("prepare"))
        self.preview_btn = QPushButton(tr("preview"))
        for b in (self.prepare_btn, self.preview_btn):
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            sl.addWidget(b)
        self.prepare_btn.setChecked(True)
        self.prepare_btn.clicked.connect(lambda: self.set_mode("prepare"))
        self.preview_btn.clicked.connect(lambda: self.set_mode("preview"))
        # centre it at its own height - if it fills the bar it covers the separator line under the bar
        lay.addWidget(seg, 0, Qt.AlignVCenter)
        lay.addStretch(1)
        self.assistant_btn = tool("bulb", tr("assistant"), tr("assistant_tip"), self._toggle_assistant)
        look = tool("sun", tr("theme"), tr("theme_tip"), None)
        tm = QMenu(self)
        for name in theme.THEME_NAMES:
            a = tm.addAction(tr(f"theme_{name}"), lambda n=name: self.themeChangeRequested.emit(n, theme.LOGO_FILE))
            a.setCheckable(True)
            a.setChecked(name == theme.CURRENT)
        tm.addSeparator()
        tm.addAction(theme.icon("open"), tr("theme_logo"), self._choose_logo)
        if theme.LOGO_FILE:
            tm.addAction(theme.icon("x"), tr("theme_logo_clear"), lambda: self.themeChangeRequested.emit(theme.CURRENT, ""))
        look.setMenu(tm)
        look.setPopupMode(QToolButton.InstantPopup)
        lang_btn = tool("globe", i18n.NATIVE[i18n.LANG], tr("language_tip"), None)
        lm = QMenu(self)
        for code in i18n.LANGS:
            act = lm.addAction(i18n.NATIVE[code], lambda c=code: self.languageSwitchRequested.emit(c))
            act.setCheckable(True)
            act.setChecked(code == i18n.LANG)
        lang_btn.setMenu(lm)
        lang_btn.setPopupMode(QToolButton.InstantPopup)
        return bar

    def _choose_logo(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("theme_logo"), os.path.expanduser("~"),
                                              "Images (*.png *.svg *.jpg *.jpeg *.webp *.bmp)")
        if path:
            self.themeChangeRequested.emit(theme.CURRENT, path)

    def _build_left_panel(self):
        panel = QFrame()
        panel.setObjectName("SideBar")
        panel.setFixedWidth(320)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(12)

        objects = _card()
        ol = QVBoxLayout(objects)
        ol.setContentsMargins(12, 12, 12, 10)
        ol.addWidget(_title(tr("objects")))
        self.zoe_legend = QFrame()                 # ZOE's cases on the plate, each in its colour (stage 2)
        self.zoe_legend.setVisible(False)
        self.zoe_legend_lay = QVBoxLayout(self.zoe_legend)
        self.zoe_legend_lay.setContentsMargins(0, 0, 0, 4)
        self.zoe_legend_lay.setSpacing(2)
        from PySide6.QtWidgets import QScrollArea
        self._legend_scroll = QScrollArea()              # many cases: the list scrolls, the cards below stay whole
        self._legend_scroll.setWidget(self.zoe_legend)
        self._legend_scroll.setWidgetResizable(True)
        self._legend_scroll.setFrameShape(QFrame.NoFrame)
        self._legend_scroll.setMaximumHeight(92)
        self._legend_scroll.setVisible(False)
        self._legend_scroll.setStyleSheet("QScrollArea { background: transparent; }")
        ol.addWidget(self._legend_scroll)
        self.object_list = QListWidget()
        self.object_list.setMinimumHeight(60)
        self.object_list.setSelectionMode(QListWidget.ExtendedSelection)
        self.object_list.setToolTip(tr("multi_select_tip"))
        self.object_list.currentItemChanged.connect(self._on_list_selection)
        self.object_list.itemSelectionChanged.connect(self._on_list_multi)
        ol.addWidget(self.object_list, 1)
        self.object_info = QLabel("")
        self.object_info.setObjectName("Faint")
        self.object_info.setWordWrap(True)
        ol.addWidget(self.object_info)
        lay.addWidget(objects, 1)

        from .plates_panel import PlatesCard        # the plates (Benny 14.12): picture, arrows, + a plate
        plates = _card()
        pcl = QVBoxLayout(plates)
        pcl.setContentsMargins(10, 10, 10, 8)       # compact: it is pinned, a short screen must still fit
        self.plates_card = PlatesCard()
        self.plates_card.setToolTip(tr("plates"))
        self.plates_card.goto.connect(self.switch_plate)
        self.plates_card.add.connect(self.add_plate)
        self.plates_card.remove.connect(lambda: self.delete_plate(self.plate_index()))
        from PySide6.QtWidgets import QMenu as _QMenu
        self._move_menu = _QMenu(self)
        self._move_menu.aboutToShow.connect(lambda: self.fill_move_menu(self._move_menu))
        self.plates_card.move_btn.setMenu(self._move_menu)
        pcl.addWidget(self.plates_card)
        plates.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)  # only its picture shrinks on a short screen
        self._plates_box = plates                   # pinned under the scrolling cards, over Supports

        tr_card = _card()
        g = QGridLayout(tr_card)
        g.setContentsMargins(12, 12, 12, 12)
        g.setHorizontalSpacing(6)
        g.setVerticalSpacing(8)
        tr_head = QHBoxLayout()
        tr_head.addWidget(_title(tr("transform")))
        tr_head.addStretch(1)
        g.addLayout(tr_head, 0, 0, 1, 4)
        axes = ["X", "Y", "Z"]
        for i, a in enumerate(axes):
            h = QLabel(a)
            h.setAlignment(Qt.AlignCenter)
            h.setStyleSheet(f"color: {['#ff6b7a', '#4fe0a0', '#6aa8ff'][i]}; font-weight: 700;")
            g.addWidget(h, 1, i + 1)
        g.addWidget(QLabel(tr("position")), 2, 0)
        self.pos_x = _spin(-5000, 5000, 1, 1)
        self.pos_y = _spin(-5000, 5000, 1, 1)
        g.addWidget(self.pos_x, 2, 1)
        g.addWidget(self.pos_y, 2, 2)
        self.pos_z = _spin(0, 2000, 0.5, 2)
        self.pos_z.setToolTip(tr("pos_z_tip"))
        g.addWidget(self.pos_z, 2, 3)
        g.addWidget(QLabel(tr("rotation")), 3, 0)
        self.rot = [_spin(-360, 360, 15, 1, "°") for _ in range(3)]
        for i, s in enumerate(self.rot):
            g.addWidget(s, 3, i + 1)
        g.addWidget(QLabel(tr("scale")), 4, 0)
        self.scale = [_spin(0.1, 10000, 5, 1, "%") for _ in range(3)]
        for i, s in enumerate(self.scale):
            g.addWidget(s, 4, i + 1)
        g.addWidget(QLabel(tr("size")), 5, 0)
        self.size_spins = [_spin(0.01, 5000, 1, 2) for _ in range(3)]
        for i, s in enumerate(self.size_spins):
            g.addWidget(s, 5, i + 1)
        self.uniform = QCheckBox(tr("uniform"))
        self.uniform.setChecked(True)
        g.addWidget(self.uniform, 6, 0, 1, 4)
        mirror_row = QHBoxLayout()
        mirror_row.setSpacing(4)
        ml = QLabel(tr("mirror"))
        ml.setObjectName("Dim")
        mirror_row.addWidget(ml)
        for i, a in enumerate("XYZ"):
            b = QPushButton(a)
            b.setStyleSheet("padding: 4px 0; font-weight: 700;")
            b.setToolTip(f"{tr('mirror')} {a}")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, i=i: self.mirror_selected(i))
            mirror_row.addWidget(b)
        g.addLayout(mirror_row, 7, 0, 1, 4)
        turn_row = QHBoxLayout()
        turn_row.setSpacing(4)
        tl90 = QLabel(tr("rotate_90"))
        tl90.setObjectName("Dim")
        turn_row.addWidget(tl90)
        for i, a in enumerate("XYZ"):
            b = QPushButton(a)
            b.setStyleSheet("padding: 4px 0; font-weight: 700;")
            b.setToolTip(tr("rotate_90_tip").format(a))
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, i=i: self.rotate_selected(i, -90 if QApplication.keyboardModifiers() & Qt.ShiftModifier else 90))
            turn_row.addWidget(b)
        g.addLayout(turn_row, 8, 0, 1, 4)
        btns = QGridLayout()
        btns.setSpacing(6)
        for k, (icon_name, text, tip, slot) in enumerate((("compass", tr("auto_orient"), tr("auto_orient_tip"), self.auto_orient_selected),
                                           ("flat", tr("lay_flat"), tr("lay_flat_tip"), self.lay_flat),
                                           ("center", tr("center"), tr("center"), self.center_selected),
                                           ("reset", tr("reset_transform"), tr("reset_transform"), self.reset_transform))):
            b = QPushButton(theme.icon(icon_name, theme.TEXT, 16), text)
            b.setToolTip(tip)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(slot)
            btns.addWidget(b, k // 2, k % 2)
        g.addLayout(btns, 9, 0, 1, 4)
        self.cutter_box = QCheckBox(tr("cutter_role"))
        self.cutter_box.setToolTip(tr("cutter_role_tip"))
        g.addWidget(self.cutter_box, 10, 0, 1, 4)
        self.transform_card = tr_card
        lay.addWidget(tr_card)
        # folds into a floating button in its place (Benny 14.12)
        from .fold import Fold
        self.transform_fold = Fold(tr_card, lay, tr_head, "move", lambda: tr("transform"), "fold_transform_card",
                                   self.store)

        sup = _card()
        sl = QVBoxLayout(sup)
        sl.setContentsMargins(12, 12, 12, 12)
        sl.setSpacing(8)
        head = QHBoxLayout()
        head.addWidget(_title(tr("supports_card")))
        head.addStretch(1)
        self.sup_info = QLabel("")                    # how many points; its tooltip tells the rest
        self.sup_info.setStyleSheet(f"color: {theme.TEXT}; background: {theme.SURFACE_3}; border-radius: 9px; "
                                    "padding: 2px 9px; font-size: 11px; font-weight: 700;")
        keep = self.sup_info.sizePolicy()
        keep.setRetainSizeWhenHidden(True)            # the card does not jump when the first supports come
        self.sup_info.setSizePolicy(keep)
        self.sup_info.hide()
        head.addWidget(self.sup_info)
        sl.addLayout(head)
        # six equal tiles, a picture over one word (the lab chose it 23.12); Clear in red, far from Auto
        row = QGridLayout()
        row.setSpacing(6)

        def tile(icon, key, tip, slot=None):
            b = ActionButton(icon, tr(key), height=54)
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)      # the columns stay equal whatever the word
            b.setToolTip(tip)
            if slot is not None:
                b.clicked.connect(slot)
            k = row.count()
            row.addWidget(b, k // 3, k % 3)
            return b

        self.sup_auto_btn = tile("pillar", "sup_t_auto", tr("sup_auto") + "\n" + tr("sup_auto_tip") + "\n" + tr("sup_none"),
                                 self.generate_supports)
        self.sup_auto_btn.setObjectName("Primary")
        self.sup_add_btn = tile("plus", "sup_t_add", tr("sup_add_tip"))
        self.sup_remove_btn = tile("x", "sup_t_remove", tr("sup_remove_tip"))
        for b, mode in ((self.sup_add_btn, "add"), (self.sup_remove_btn, "remove")):
            b.setCheckable(True)
            b.toggled.connect(lambda on, mode=mode: self._set_pick_mode(mode if on else None))
        self.sup_manual_btn = tile("anchor", "sup_t_manual", tr("sup_manual_tip"), self.manual_supports)
        self.sup_raft_btn = tile("grid", "raft_menu", tr("raft_menu_tip"), self.raft_menu)
        self.sup_clear_btn = tile("trash", "sup_t_clear", tr("sup_clear"), self.clear_supports)
        self.sup_clear_btn.setStyleSheet(f"color: {theme.DANGER};")
        for k in range(3):
            row.setColumnStretch(k, 1)
        sl.addLayout(row)
        # the red marks (high overhangs a jaw model's supports leave): all of them supported at once
        self.sup_marks_btn = QPushButton(theme.icon("pillar", theme.DANGER, 16), tr("sup_all_marks").format(0))
        self.sup_marks_btn.setToolTip(tr("sup_all_marks_tip"))
        self.sup_marks_btn.setCursor(Qt.PointingHandCursor)
        red = QColor(theme.DANGER)
        self.sup_marks_btn.setStyleSheet(
            f"QPushButton {{ background: rgba({red.red()},{red.green()},{red.blue()},0.20); border: 1px solid {theme.DANGER}; "
            f"color: {theme.TEXT}; font-weight: 700; }} "
            f"QPushButton:hover {{ background: rgba({red.red()},{red.green()},{red.blue()},0.34); }}")
        self.sup_marks_btn.clicked.connect(self.support_all_marks)
        self.sup_marks_btn.setVisible(False)
        sl.addWidget(self.sup_marks_btn)
        self.auto_complete_box = QCheckBox(tr("sup_auto_complete_short"))
        self.auto_complete_box.setToolTip(tr("sup_auto_complete") + "\n" + tr("sup_auto_complete_tip"))
        self.auto_complete_box.setChecked(self.store.value("auto_complete_supports", "true") != "false")
        self.auto_complete_box.toggled.connect(
            lambda on: self.store.setValue("auto_complete_supports", "true" if on else "false"))
        sl.addWidget(self.auto_complete_box)
        # what was learned from the user's own corrections (support_learning): added to "Generate supports" as
        # extra / fewer points (green), never by changing the spacing or angle on screen
        self.learned_sup_box = QCheckBox(tr("sup_learned_short"))
        self.learned_sup_box.setToolTip(tr("sup_learned_apply") + "\n" + tr("sup_learned_apply_tip"))
        self.learned_sup_box.setChecked(self.assistant.support_zone_apply)
        self.learned_sup_box.toggled.connect(self._toggle_learned_supports)
        sl.addWidget(self.learned_sup_box)
        self.learned_sup_note = QLabel("")
        self.learned_sup_note.setObjectName("Faint")
        self.learned_sup_note.setWordWrap(True)
        self.learned_sup_note.setVisible(False)
        sl.addWidget(self.learned_sup_note)
        self.supports_card = sup          # pinned under the scrolling part (see below)

        self.pos_x.valueChanged.connect(lambda v: self._edit("x", v))
        self.pos_y.valueChanged.connect(lambda v: self._edit("y", v))
        self.pos_z.valueChanged.connect(lambda v: self._edit("z", v))
        self.cutter_box.toggled.connect(self._toggle_cutter)
        for i in range(3):
            self.rot[i].valueChanged.connect(lambda v, i=i: self._edit("rot", v, i))
            self.scale[i].valueChanged.connect(lambda v, i=i: self._edit("scale", v, i))
            self.size_spins[i].valueChanged.connect(lambda v, i=i: self._edit("size", v, i))
        # short screens: Objects and Transform scroll; the Supports card stays put under them, always in
        # reach (the lab: it scrolled away with the rest)
        scroll = QScrollArea()
        scroll.setObjectName("SideBar")
        scroll.setWidget(panel)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        panel.setFixedWidth(320)
        side = QFrame()
        side.setObjectName("SideBar")
        side.setFixedWidth(330)
        outer = QVBoxLayout(side)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(scroll, 1)
        pinned = QWidget()
        pl = QVBoxLayout(pinned)
        pl.setContentsMargins(12, 0, 12 + 10, 12)
        pl.setSpacing(8)
        pl.addWidget(self._plates_box)              # always whole on screen (Benny 14.12: it was scrolled away)
        pl.addWidget(sup)
        # its full height always: on a short window the scrolling part gives way, never the card (it was
        # squashed on a short screen)
        sup.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        pinned.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)   # the plates' picture may shrink
        scroll.setMinimumHeight(60)
        outer.addWidget(pinned)
        self.left_scroll = scroll
        return side

    def _build_viewport(self):
        holder = QWidget()
        grid = QGridLayout(holder)
        grid.setContentsMargins(0, 0, 0, 0)
        self.viewer = Viewer()
        self.viewer.show_defects = self.store.value("show_defects", "true") == "true"
        self.viewer.objectClicked.connect(self._on_view_click)
        self.viewer.boxSelected.connect(self._on_box_select)
        self.viewer.contextRequested.connect(self._show_context_menu)
        self.viewer.objectDragged.connect(self._on_drag)
        self.viewer.objectHovered.connect(self._on_hover_object)
        self.viewer.objectDragFinished.connect(self._on_drag_finished)
        self.viewer.surfacePicked.connect(self._on_support_add)
        self.viewer.markPicked.connect(self._on_mark_picked)
        self.viewer.rotateStarted.connect(self._on_rotate_start)
        self.viewer.rotateDragged.connect(self._on_rotate_drag)
        self.viewer.rotateFinished.connect(self._on_rotate_end)
        self.viewer.facePicked.connect(self._on_face_picked)
        self.viewer.holePicked.connect(self._on_hole_picked)
        self.viewer.keepoutPicked.connect(self._on_keepout_picked)
        self.viewer.labelPicked.connect(self._on_label_picked)
        self.viewer.labelDragged.connect(self._on_label_dragged)
        self.viewer.labelDragFinished.connect(self._on_label_drag_finished)
        self.viewer.labelWheel.connect(self._on_label_wheel)
        self.viewer.measured.connect(self._on_measured)
        self.viewer.previewObjectClicked.connect(self._on_preview_click)
        self.viewer.rayPicked.connect(self._on_support_remove)
        self.viewer.hoverRay.connect(self._on_support_hover)
        self.viewer.glFailed.connect(self._on_gl_failed)
        grid.addWidget(self.viewer, 0, 0)

        # floating view tools
        tools = _card()
        tools.setStyleSheet(f"QFrame#Card {{ background: {theme.overlay(0.92)}; }}")
        tl = QHBoxLayout(tools)
        tl.setContentsMargins(6, 6, 6, 6)
        tl.setSpacing(2)
        for icon_name, tip, fn in (("view_iso", tr("view_iso"), lambda: self.viewer.view_preset("iso")),
                                   ("view_top", tr("view_top_tip"), lambda: self.viewer.view_or_opposite("top")),
                                   ("view_front", tr("view_front_tip"), lambda: self.viewer.view_or_opposite("front")),
                                   ("view_side", tr("view_side_tip"), lambda: self.viewer.view_or_opposite("side")),
                                   ("fit", tr("view_fit"), self.viewer.fit_objects)):
            b = QToolButton()
            b.setIcon(theme.icon(icon_name, theme.TEXT, 18))
            b.setIconSize(QSize(18, 18))
            b.setToolTip(tip)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(fn)
            tl.addWidget(b)
        sep = QFrame()
        sep.setFixedWidth(1)
        sep.setStyleSheet(f"background: {theme.BORDER};")
        tl.addWidget(sep)
        self.overhang_btn = QToolButton()
        self.overhang_btn.setIcon(theme.icon("overhang", theme.DANGER, 18))
        self.overhang_btn.setIconSize(QSize(18, 18))
        self.overhang_btn.setCheckable(True)
        self.overhang_btn.setToolTip(tr("overhangs"))
        self.overhang_btn.toggled.connect(self._update_overhang)
        tl.addWidget(self.overhang_btn)
        self.minima_btn = QToolButton()
        self.minima_btn.setIcon(theme.icon("pillar", theme.DANGER, 18))
        self.minima_btn.setIconSize(QSize(18, 18))
        self.minima_btn.setCheckable(True)
        self.minima_btn.setToolTip(tr("show_unsupported_tip"))
        self.minima_btn.toggled.connect(lambda _on: self._unsupported_timer.start())
        tl.addWidget(self.minima_btn)
        self.xray_btn = QToolButton()
        self.xray_btn.setIcon(theme.icon("xray", theme.TEXT, 18))
        self.xray_btn.setIconSize(QSize(18, 18))
        self.xray_btn.setCheckable(True)
        self.xray_btn.setToolTip(tr("xray_view_tip"))
        self.xray_btn.toggled.connect(self.viewer.set_xray)
        tl.addWidget(self.xray_btn)
        self.section_btn = QToolButton()
        self.section_btn.setIcon(theme.icon("layers", theme.TEXT, 18))
        self.section_btn.setIconSize(QSize(18, 18))
        self.section_btn.setCheckable(True)
        self.section_btn.setToolTip(tr("section_view_tip"))
        tl.addWidget(self.section_btn)
        self.section_slider = QSlider(Qt.Horizontal)
        self.section_slider.setRange(0, 1000)
        self.section_slider.setValue(1000)
        self.section_slider.setFixedWidth(160)
        self.section_slider.setToolTip(tr("section_view_tip"))
        self.section_slider.hide()
        self.section_label = QLabel("")
        self.section_label.setObjectName("Faint")
        self.section_label.hide()
        from PySide6.QtWidgets import QComboBox
        self.section_axis = QComboBox()
        self.section_axis.addItems(["Z", "X", "Y"])
        self.section_axis.setToolTip(tr("section_axis_tip"))
        self.section_axis.hide()
        self.section_flip = QToolButton()
        self.section_flip.setText("⇄")
        self.section_flip.setCheckable(True)
        self.section_flip.setToolTip(tr("section_flip_tip"))
        self.section_flip.hide()
        tl.addWidget(self.section_axis)
        tl.addWidget(self.section_flip)
        tl.addWidget(self.section_slider)
        tl.addWidget(self.section_label)
        self.section_axis.currentIndexChanged.connect(lambda _i: self._on_section(self.section_slider.value()))
        self.section_flip.toggled.connect(lambda _on: self._on_section(self.section_slider.value()))
        self.section_btn.toggled.connect(self._toggle_section)
        self.section_slider.valueChanged.connect(self._on_section)
        wrap = QWidget()
        wrap.setObjectName("Overlay")
        wl = QHBoxLayout(wrap)
        wl.setContentsMargins(14, 14, 14, 14)
        wl.addWidget(tools)
        wl.addStretch(1)
        wrap.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        grid.addWidget(wrap, 0, 0, Qt.AlignTop | Qt.AlignLeft)

        # manual placement tools
        palette = _card()
        palette.setStyleSheet(f"QFrame#Card {{ background: {theme.overlay(0.92)}; }}")
        pl = QVBoxLayout(palette)
        pl.setContentsMargins(6, 6, 6, 6)
        pl.setSpacing(2)
        self.tool_buttons = {}
        for name, icon_name, key in (("move", "move", "M"), ("rotate", "rotate3d", "R"), ("face", "face", "F"),
                                     ("hole", "drop", "H"), ("keepout", "shield", "K"), ("label", "code", "L"),
                                     ("measure", "ruler", "D")):
            b = QToolButton()
            b.setIcon(theme.icon(icon_name, theme.TEXT, 20))
            b.setIconSize(QSize(20, 20))
            b.setCheckable(True)
            b.setToolTip(f"{tr('tool_' + name)} ({key})\n{tr('tool_' + name + '_tip')}")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, n=name: self.set_tool(n))
            pl.addWidget(b)
            self.tool_buttons[name] = b
        self.tool_buttons["move"].setChecked(True)
        pwrap = QWidget()
        pwrap.setObjectName("Overlay")
        pwl = QVBoxLayout(pwrap)
        pwl.setContentsMargins(14, 0, 14, 0)
        pwl.addWidget(palette)
        grid.addWidget(pwrap, 0, 0, Qt.AlignVCenter | Qt.AlignLeft)
        self.palette_wrap = pwrap

        # empty state
        self._build_edit_bar(holder)
        self.empty_hint = QLabel(tr("no_objects"))
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setStyleSheet(f"color: {theme.TEXT_FAINT}; font-size: 15px; background: transparent;")
        self.empty_hint.setAttribute(Qt.WA_TransparentForMouseEvents)
        grid.addWidget(self.empty_hint, 0, 0, Qt.AlignCenter)

        from .plates_panel import PlateBadge, PlateNumbers
        bwrap = QWidget()
        bwrap.setObjectName("Overlay")
        bwrap.setAttribute(Qt.WA_TransparentForMouseEvents)
        bwl = QVBoxLayout(bwrap)
        self._badge_box = bwl
        self.plate_badge = PlateBadge()
        bwl.addWidget(self.plate_badge, 0, Qt.AlignHCenter)
        grid.addWidget(bwrap, 0, 0, Qt.AlignBottom | Qt.AlignHCenter)
        from .window_pills import WindowPills
        self.window_pills = WindowPills()                 # windows put aside: a floating button with their name
        grid.addWidget(self.window_pills, 0, 0, Qt.AlignBottom | Qt.AlignLeft)
        self.plate_numbers = PlateNumbers(below=30)       # over the hint line; the badge stands on them
        self.plate_numbers.goto.connect(self.switch_plate)
        grid.addWidget(self.plate_numbers, 0, 0, Qt.AlignBottom | Qt.AlignHCenter)
        bwl.setContentsMargins(0, 0, 0, 34)

        nav = QLabel(tr("hint_nav_chitubox"))
        self._nav_label = nav
        nav.setStyleSheet(f"color: {theme.on_bed(theme.TEXT_FAINT)}; font-size: 11px; background: transparent; padding: 10px;")
        nav.setAttribute(Qt.WA_TransparentForMouseEvents)
        grid.addWidget(nav, 0, 0, Qt.AlignBottom | Qt.AlignHCenter)

        # a thin activity bar flush along the bottom of the 3D view, under the hint line - it runs while a print
        # file is being exported (together with the phrases and figures on the Export button)
        from .marquee import MarqueeBar
        self.marquee = MarqueeBar(holder)
        grid.addWidget(self.marquee, 0, 0, Qt.AlignBottom)

        # layer slider
        self.layer_box = _card()
        self.layer_box.setStyleSheet(f"QFrame#Card {{ background: {theme.overlay(0.92)}; }}")
        lb = QVBoxLayout(self.layer_box)
        lb.setContentsMargins(10, 12, 10, 12)
        lb.setSpacing(8)
        self.layer_label = QLabel("")
        self.layer_label.setAlignment(Qt.AlignCenter)
        self.layer_label.setStyleSheet("font-weight: 700;")
        self.layer_z = QLabel("")
        self.layer_z.setAlignment(Qt.AlignCenter)
        self.layer_z.setObjectName("Faint")
        self.layer_slider = QSlider(Qt.Vertical)
        self.layer_slider.setMinimumHeight(320)
        self.layer_slider.valueChanged.connect(self._on_layer)
        lb.addWidget(self.layer_label)
        lb.addWidget(self.layer_z)
        lb.addWidget(self.layer_slider, 1, Qt.AlignHCenter)
        # play the layers bottom to top (as CHITUBOX's preview playback)
        self.play_btn = QToolButton()
        self.play_btn.setIcon(theme.icon("play", theme.ACCENT, 18))
        self.play_btn.setToolTip(tr("layers_play"))
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setCheckable(True)
        self.play_btn.toggled.connect(self._play_layers)
        lb.addWidget(self.play_btn, 0, Qt.AlignHCenter)
        self._play_timer = QTimer(self)
        self._play_timer.setInterval(40)
        self._play_timer.timeout.connect(self._play_step)
        self.island_btn = QToolButton()
        self.island_btn.setIcon(theme.icon("info", theme.DANGER, 18))
        self.island_btn.setToolTip(tr("next_island"))
        self.island_btn.setCursor(Qt.PointingHandCursor)
        self.island_btn.clicked.connect(self._next_island)
        self.island_btn.hide()
        lb.addWidget(self.island_btn, 0, Qt.AlignHCenter)
        self.island_fix_btn = QToolButton()
        self.island_fix_btn.setIcon(theme.icon("pillar", theme.DANGER, 18))
        self.island_fix_btn.setToolTip(tr("islands_support_all"))
        self.island_fix_btn.setCursor(Qt.PointingHandCursor)
        self.island_fix_btn.clicked.connect(self.support_all_islands)
        self.island_fix_btn.hide()
        lb.addWidget(self.island_fix_btn, 0, Qt.AlignHCenter)
        self.pixel_btn = QToolButton()
        self.pixel_btn.setIcon(theme.icon("grid", theme.ACCENT, 18))
        self.pixel_btn.setToolTip(tr("pixel_edit"))
        self.pixel_btn.setCursor(Qt.PointingHandCursor)
        self.pixel_btn.clicked.connect(self.open_layer_editor)
        lb.addWidget(self.pixel_btn, 0, Qt.AlignHCenter)
        lwrap = QWidget()
        lwrap.setObjectName("Overlay")
        lwl = QVBoxLayout(lwrap)
        lwl.setContentsMargins(14, 70, 14, 40)
        lwl.addWidget(self.layer_box)
        grid.addWidget(lwrap, 0, 0, Qt.AlignRight | Qt.AlignVCenter)
        self.layer_wrap = lwrap

        # legend
        self.legend = _card()
        self.legend.setStyleSheet(f"QFrame#Card {{ background: {theme.overlay(0.92)}; }}")
        lg = QVBoxLayout(self.legend)
        lg.setContentsMargins(12, 10, 12, 10)
        lg.setSpacing(4)
        lg.addWidget(_title(tr("legend")))
        for i, kind in enumerate(theme.FEATURE_ORDER):
            row = QHBoxLayout()
            sw = QLabel()
            sw.setFixedSize(12, 12)
            sw.setStyleSheet(f"background: {theme.FEATURE_COLORS[kind]}; border-radius: 3px;")
            cb = QCheckBox(tr(f"feat_{kind}"))
            cb.setChecked(kind != "travel")
            cb.setStyleSheet("QCheckBox::indicator { width: 0; height: 0; border: none; } QCheckBox:!checked { color: " + theme.TEXT_FAINT + "; }")
            cb.setCursor(Qt.PointingHandCursor)
            cb.toggled.connect(lambda v, i=i, sw=sw, kind=kind: (self.viewer.set_feature_visible(i, v), sw.setStyleSheet(
                f"background: {theme.FEATURE_COLORS[kind] if v else theme.SURFACE_3}; border-radius: 3px;")))
            row.addWidget(sw)
            row.addWidget(cb, 1)
            lg.addLayout(row)
        gwrap = QWidget()
        gwrap.setObjectName("Overlay")
        gwl = QVBoxLayout(gwrap)
        gwl.setContentsMargins(14, 14, 14, 36)
        gwl.addWidget(self.legend)
        grid.addWidget(gwrap, 0, 0, Qt.AlignBottom | Qt.AlignLeft)
        self.legend_wrap = gwrap

        # resin layer mask
        self.mask_card = _card()
        self.mask_card.setStyleSheet(f"QFrame#Card {{ background: {theme.overlay(0.95)}; }}")
        ml = QVBoxLayout(self.mask_card)
        ml.setContentsMargins(10, 10, 10, 10)
        mask_head = QHBoxLayout()
        mask_head.addWidget(_title(tr("sla_layer_image")))
        mask_head.addStretch(1)
        ml.addLayout(mask_head)
        self.mask_label = QLabel()
        self.mask_label.setFixedSize(320, 200)
        self.mask_label.setAlignment(Qt.AlignCenter)
        self.mask_label.setStyleSheet("background: black; border-radius: 6px;")
        ml.addWidget(self.mask_label)
        mwrap = QWidget()
        mwrap.setObjectName("Overlay")
        mwl = QVBoxLayout(mwrap)
        mwl.setContentsMargins(14, 14, 14, 36)
        mwl.addWidget(self.mask_card)
        grid.addWidget(mwrap, 0, 0, Qt.AlignBottom | Qt.AlignLeft)
        self.mask_wrap = mwrap
        # folded by default into a small round button at the bottom of the view (Benny 15.12)
        from .fold import Fold
        self.mask_fold = Fold(self.mask_card, mwl, mask_head, "layers", lambda: tr("sla_layer_image"),
                              "fold_layer_mask", self.store, compact=True, folded_default=True,
                              fold_icon="chevron_down")

        # learning assistant
        self.assistant_panel = AssistantPanel()
        # queued: run after the click is finished, so a rebuilt panel never deletes the button mid-click
        self.assistant_panel.applyRequested.connect(self._apply_suggestion, Qt.QueuedConnection)
        self.assistant_panel.dismissed.connect(self._dismiss_suggestion, Qt.QueuedConnection)
        self.assistant_panel.printReported.connect(self._on_print_report)
        self.assistant_panel.learningToggled.connect(self._on_learning_toggled)
        self.assistant_panel.resetRequested.connect(self._on_learning_reset)
        self.assistant_panel.learnLayoutRequested.connect(self.learn_layout_now)
        self.assistant_panel.exportRequested.connect(self.export_learning)
        self.assistant_panel.shareToggled.connect(self._on_share_toggled)
        self.assistant_panel.syncRequested.connect(lambda: self.sync_learning(manual=True))
        self.assistant_panel.importRequested.connect(self.import_learning)
        self.assistant_panel.autoRepairToggled.connect(self._on_auto_repair_toggled)
        self.assistant_panel.supportRuleToggled.connect(self._on_support_rule_toggled)
        self.assistant_panel.supportRulesReset.connect(self._on_support_rules_reset)
        self.assistant_panel.closeRequested.connect(lambda: self.assistant_wrap.hide())
        awrap = QWidget()
        awrap.setObjectName("Overlay")
        awl = QVBoxLayout(awrap)
        awl.setContentsMargins(14, 72, 14, 14)
        awl.addWidget(self.assistant_panel)
        grid.addWidget(awrap, 0, 0, Qt.AlignTop | Qt.AlignLeft)
        self.assistant_wrap = awrap
        awrap.hide()

        # collapse / expand the side panels (state remembered)
        self.left_toggle = QToolButton()
        self.right_toggle = QToolButton()
        for b, side in ((self.left_toggle, "left"), (self.right_toggle, "right")):
            b.setObjectName("PanelToggle")
            b.setFixedSize(16, 64)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet(f"QToolButton#PanelToggle {{ background: {theme.SURFACE_2}; border: 1px solid {theme.BORDER};"
                            f" border-radius: 6px; padding: 0; }} QToolButton#PanelToggle:hover {{ background: {theme.ACCENT_SOFT};"
                            f" border-color: {theme.ACCENT}; }}")
            b.clicked.connect(lambda _=False, side=side: self.toggle_panel(side))
        for b, align in ((self.left_toggle, Qt.AlignLeft), (self.right_toggle, Qt.AlignRight)):
            holder_t = QWidget()
            holder_t.setObjectName("Overlay")
            hl = QVBoxLayout(holder_t)
            hl.setContentsMargins(0, 0, 0, 120)          # low on the edge, clear of the tool palette
            hl.addWidget(b)
            grid.addWidget(holder_t, 0, 0, align | Qt.AlignBottom)

        # collision warning (top centre)
        self.collision_wrap = QWidget()
        self.collision_wrap.setObjectName("Overlay")
        cwl0 = QHBoxLayout(self.collision_wrap)
        cwl0.setContentsMargins(0, 6, 0, 0)               # at the very top: never over the plate
        banner = QFrame()
        banner.setStyleSheet(f"QFrame {{ background: {theme.DANGER}; border-radius: 8px; }} QLabel {{ color: white; font-weight: 600; font-size: 12px; }}")
        bl = QHBoxLayout(banner)
        bl.setContentsMargins(10, 3, 3, 3)
        bl.setSpacing(8)
        self.collision_label = QLabel("")
        # short text (how many models touch); the names are in the tooltip, so the box stays small
        self.collision_label.setWordWrap(False)
        bl.addWidget(self.collision_label)
        fix = QPushButton(tr("auto_layout"))
        fix.setStyleSheet("QPushButton { background: white; color: black; border: none; border-radius: 6px; padding: 3px 10px; font-weight: 600; font-size: 12px; }")
        fix.setCursor(Qt.PointingHandCursor)
        fix.clicked.connect(lambda: self.auto_layout(scope="all", dialog=False))
        bl.addWidget(fix)
        cwl0.addWidget(banner)
        self.collision_banner = banner
        banner.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
        self.collision_wrap.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
        grid.addWidget(self.collision_wrap, 0, 0, Qt.AlignTop | Qt.AlignHCenter)
        self.collision_wrap.hide()

        # a Form 4B / 4BL: the supports drawn are not those that are sent (Benny 29.12 looked for PreForm's here)
        self.fl_note = QWidget()
        self.fl_note.setObjectName("Overlay")
        fnl = QHBoxLayout(self.fl_note)
        fnl.setContentsMargins(0, 110, 0, 0)              # under the offer about a burr
        card = QFrame()
        card.setStyleSheet(f"QFrame {{ background: {theme.WARNING}; border-radius: 8px; }}"
                           " QLabel { color: black; font-weight: 600; font-size: 12px; }")
        cl = QHBoxLayout(card)
        cl.setContentsMargins(10, 3, 3, 3)
        cl.setSpacing(8)
        self.fl_note_label = QLabel("")
        cl.addWidget(self.fl_note_label)
        look = QPushButton(tr("fl_note_open"))
        look.setStyleSheet("QPushButton { background: white; color: black; border: none; border-radius: 6px;"
                           " padding: 3px 10px; font-weight: 600; font-size: 12px; }")
        look.setCursor(Qt.PointingHandCursor)
        look.clicked.connect(self.send_to_formlabs)
        cl.addWidget(look)
        hide = QPushButton("\u2715")
        hide.setToolTip(tr("fl_note_close"))
        hide.setStyleSheet("QPushButton { background: transparent; color: black; border: none; padding: 3px 8px; font-size: 12px; }")
        hide.setCursor(Qt.PointingHandCursor)
        hide.clicked.connect(lambda: (self.__dict__.update(_fl_note_off=True), self._show_formlabs_note()))
        cl.addWidget(hide)
        fnl.addWidget(card)
        card.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
        self.fl_note.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
        grid.addWidget(self.fl_note, 0, 0, Qt.AlignTop | Qt.AlignHCenter)
        self.fl_note.hide()

        # a flat side held up by a small burr: the offer to press it flat
        self.burr_wrap = QWidget()
        self.burr_wrap.setObjectName("Overlay")
        bwl = QHBoxLayout(self.burr_wrap)
        bwl.setContentsMargins(0, 74, 0, 0)               # under the chosen model's tools and the touching warning
        card = QFrame()
        card.setStyleSheet(f"QFrame {{ background: {theme.WARNING}; border-radius: 8px; }}"
                           " QLabel { color: black; font-weight: 600; font-size: 12px; }")
        cl = QHBoxLayout(card)
        cl.setContentsMargins(10, 3, 3, 3)
        cl.setSpacing(8)
        self.burr_label = QLabel("")
        cl.addWidget(self.burr_label)
        self.burr_btn = QPushButton(tr("burr_fix"))
        self.burr_btn.setToolTip(tr("burr_fix_tip"))
        self.burr_btn.setStyleSheet("QPushButton { background: white; color: black; border: none; border-radius: 6px;"
                                    " padding: 3px 10px; font-weight: 600; font-size: 12px; }")
        self.burr_btn.setCursor(Qt.PointingHandCursor)
        self.burr_btn.clicked.connect(self.flatten_burrs)
        cl.addWidget(self.burr_btn)
        leave = QPushButton("\u2715")
        leave.setToolTip(tr("burr_leave"))
        leave.setStyleSheet("QPushButton { background: transparent; color: black; border: none; padding: 3px 8px; font-size: 12px; }")
        leave.setCursor(Qt.PointingHandCursor)
        leave.clicked.connect(lambda: (self._burrs.clear(), self._show_burrs()))
        cl.addWidget(leave)
        bwl.addWidget(card)
        card.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
        self.burr_wrap.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
        grid.addWidget(self.burr_wrap, 0, 0, Qt.AlignTop | Qt.AlignHCenter)
        self.burr_wrap.hide()

        # view cube (top right): click a face, edge or corner to look from there
        from .viewcube import ViewCube
        self.view_cube = ViewCube(self.viewer)
        cwrap = QWidget()
        cwrap.setObjectName("Overlay")
        cwl = QVBoxLayout(cwrap)
        cwl.setContentsMargins(10, 10, 14, 10)
        cwl.addWidget(self.view_cube)
        grid.addWidget(cwrap, 0, 0, Qt.AlignTop | Qt.AlignRight)
        self.viewer.cameraChanged.connect(self.view_cube.update)

        self.layer_wrap.hide()
        self.legend_wrap.hide()
        self.mask_wrap.hide()
        return holder

    def _fit_settings_width(self):
        try:
            holder = self.settings.parentWidget() and self.settings.parentWidget().parentWidget()
        except RuntimeError:                         # the window is going
            return
        if isinstance(holder, QScrollArea):
            self.settings.setFixedWidth(max(100, holder.viewport().width()))

    def _build_right_panel(self):
        panel = QFrame()
        panel.setObjectName("SideBar")
        panel.setFixedWidth(400)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(12)
        s = self.store
        overrides = {}
        try:
            overrides = json.loads(s.value("overrides", "{}"))
        except (TypeError, ValueError):
            pass
        if not isinstance(overrides, dict):
            overrides = {}
        from .settings_panel import SettingsPanel
        overrides = SettingsPanel.migrate_overrides(overrides, s.value("settings_rev", 0))
        s.setValue("settings_rev", SettingsPanel.SETTINGS_REV)
        # every start with Model type on Automatic (by file name): a type chosen for the whole plate is for that
        # plate only - kept, "Crown / bridge" gave every model of the next days crown / bridge supports (2026-12-06)
        overrides.pop("sla_model_type", None)
        rt = s.value("last_raft_type", "")             # the raft type the user last chose stays the default -
        if rt:                                         # it wins even over a stale saved plate raft (e.g. a
            overrides["sla_raft_type"] = rt            # raft&label chosen once and kept in the saved overrides)
        self.settings = SettingsPanel(s.value("printer", "creality_ender3v2"), s.value("material", None),
                                      s.value("quality", None), overrides, s.value("advanced", "false") == "true")
        self.settings.extra_tiles = [self._gingiva_tile]
        self.settings.rebuild()
        try:                                       # settings sections open / closed as last time
            expanded = json.loads(s.value("expanded_sections", "{}"))
            if isinstance(expanded, dict) and expanded:
                self.settings._expanded.update({str(k): bool(v) for k, v in expanded.items()})
                self.settings.rebuild()
        except (TypeError, ValueError):
            pass
        self._unsupported_timer = QTimer(self)
        self._unsupported_timer.setSingleShot(True)
        self._unsupported_timer.setInterval(300)
        self._unsupported_timer.timeout.connect(lambda: self._after_job(self._unsupported_timer, self._show_unsupported))
        # dental CAD hot folder (3Shape / exocad / Medit export here)
        from .. import dental_cad
        self._cad_tracker = dental_cad.FolderTracker()
        self._cad_timer = QTimer(self)
        self._cad_timer.setInterval(1500)
        self._cad_timer.timeout.connect(self._poll_cad_folder)
        self._later(0, self._start_cad_watch)
        from .remote_dialog import RemoteController
        self.remote = RemoteController(parent=self)
        self.remote.commandDone.connect(self._remote_command_done)
        # no persistent cloud connection is kept: learning is synced periodically (below) with a short-lived
        # connect each time, so the link is never held open - it cannot sit open retrying, or crash, between
        # syncs. (Pairing a new computer still opens the connection for that one interactive session.)
        # shared learning between the user's computers: every 15 minutes (and once soon after start)
        self._learn_sync_timer = QTimer(self)
        self._learn_sync_timer.setInterval(15 * 60 * 1000)
        self._learn_sync_timer.timeout.connect(lambda: self.sync_learning(manual=False))
        self._learn_sync_task = None
        self._later(0, self._init_learning_share)      # the assistant panel is built later
        # UniSlicer Go: the printers on the owner's phone (view only), one short call every 30 s while linked
        self._go_timer = QTimer(self)
        self._go_timer.setInterval(int(1000 * 30))
        self._go_timer.timeout.connect(self.publish_go)
        self._go_task = None
        self._go_pub = None
        self._go_tracker = None
        if not os.environ.get("UNISLICER_SMOKE_TEST"):
            self._later(15000, self._go_timer.start)
        # ZOE: a plate sent from here is watched until its printer is seen finishing it ("printed"), once a
        # minute and only while such a plate waits - through the dashboard's own reading (the XL: one UDP
        # status ask a minute at most, kept by network.py whoever asks)
        self._zoe_timer = QTimer(self)
        self._zoe_timer.setInterval(60000)
        self._zoe_timer.timeout.connect(self.zoe_look)
        self._zoe_task = None
        self._zoe_tracker = None
        self._results_task = self._ends_task = None
        self._results_timer = QTimer(self)           # marks made on the lab's other computers
        self._results_timer.setInterval(10 * 60 * 1000)
        self._results_timer.timeout.connect(self.count_results)
        if not os.environ.get("UNISLICER_SMOKE_TEST"):
            self._later(25000, self.count_results)
            self._later(25000, self._results_timer.start)
            self._later(20000, self._zoe_timer.start)
        # every print started from here goes to the lab's shared send record next to the printer agent's file
        # (K:\_unislicer\fleet\sends\<COMPUTER>.json): the agent gives an XL's bar and time left from it
        from .. import network as _net
        _net.SEND_HOOKS[:] = [h for h in _net.SEND_HOOKS if getattr(h, "__name__", "") != "_shared_send"]
        _net.SEND_HOOKS.append(self._shared_send)
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setInterval(120000)          # autosave every 2 minutes while there are models
        self._autosave_timer.timeout.connect(lambda: self._after_job(None, self._autosave))
        self._autosave_timer.start()
        self._collision_timer = QTimer(self)
        self._collision_timer.setSingleShot(True)
        self._collision_timer.setInterval(250)
        self._collision_timer.timeout.connect(lambda: self._after_job(self._collision_timer, self._check_collisions))
        # a burst of edits (typing, spin arrows held down) is handled once, after it settles
        self._settings_timer = QTimer(self)
        self._settings_timer.setSingleShot(True)
        self._settings_timer.setInterval(180)
        self._settings_timer.timeout.connect(self._on_settings_changed)
        self.settings.changed.connect(self._settings_timer.start)
        self.settings.valueEdited.connect(lambda k, v: self.assistant.record_override(k, v))
        self.settings.valueEdited.connect(self._remember_raft)
        self.settings.scopeEdited.connect(lambda k, v: self._remember_raft(k, v, for_models=True))
        self.settings.technologyChanged.connect(lambda _t: self._apply_printer())
        self.settings.filamentEditRequested.connect(self.filaments_dialog)
        self.settings.cfsSyncRequested.connect(self.sync_cfs)
        self.settings.settingApplied.connect(self.apply_setting)
        # models selected: the panel's supports / raft settings are theirs only (the plate keeps its values)
        self.settings.scope = lambda: self.selected_objects() if self.settings.technology == "sla" else []
        self.settings.scopeEdited.connect(self._scope_edit)
        self.settings.scopeReset.connect(self._scope_reset)
        # the panel's top (printer, resin, quality, the selection notice) sits outside the settings' own scroll:
        # its height is the window's least height. On a short screen (Windows scaling, the support progress
        # shown) that was taller than the room above the taskbar, and Windows made the maximized window that
        # tall - the bottom bar with Update went under the taskbar. In a scroll area of its own it scrolls
        # there instead, and the window always fits.
        holder = QScrollArea()
        holder.setObjectName("SettingsHolder")
        holder.setWidgetResizable(True)
        holder.setFrameShape(QFrame.NoFrame)
        holder.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        holder.setStyleSheet("QScrollArea#SettingsHolder, QScrollArea#SettingsHolder > QWidget > QWidget"
                             " { background: transparent; }")
        holder.setMinimumHeight(160)
        holder.setWidget(self.settings)
        # only up and down: the settings always take the panel's own width (a scroll area otherwise gives them
        # the width they ask for - wider with Windows fonts - and the panel's right side was cut off)
        self.settings.setMinimumWidth(0)
        self._width_watch = _OnResize(holder, self._fit_settings_width)
        holder.viewport().installEventFilter(self._width_watch)
        self._fit_settings_width()
        self.settings_holder = holder
        lay.addWidget(holder, 1)

        action = _card()
        al = QVBoxLayout(action)
        al.setContentsMargins(14, 14, 14, 14)
        al.setSpacing(10)
        # time / resin / weight / cost are kept up to date but not shown in the panel (more room for the settings);
        # they are in the job report PDF of every export and in the estimate window
        self.stat_time = StatTile("clock", tr("stat_time"), action)
        self.stat_material = StatTile("spool", tr("stat_filament"), action)
        self.stat_weight = StatTile("weight", tr("stat_weight"), action)
        self.stat_cost = StatTile("coin", tr("stat_cost"), action)
        for tile in (self.stat_time, self.stat_material, self.stat_weight, self.stat_cost):
            tile.hide()
            tile.on_set = self._update_slice_info
        self.warn_label = QLabel("")             # kept as the plain text of the checks (not shown)
        self.warn_label.setObjectName("Warning")
        self.warn_label.setWordWrap(True)
        self.warn_label.hide()
        al.addWidget(self.warn_label)
        # the print check: one row per result, a Fix button next to every problem that has one
        self.warn_box = QWidget()
        self.warn_rows = QVBoxLayout(self.warn_box)
        self.warn_rows.setContentsMargins(0, 0, 0, 0)
        self.warn_rows.setSpacing(3)
        self.warn_box.hide()
        al.addWidget(self.warn_box)
        self.cup_fix_btn = QPushButton(tr("check_fix_all"))          # "Fix all" problems of the print check
        self.cup_fix_btn.setObjectName("Primary")
        self.cup_fix_btn.setIcon(theme.icon("sparkle", theme.ON_ACCENT, 16))
        self.cup_fix_btn.setToolTip(tr("check_fix_all_tip"))
        self.cup_fix_btn.setCursor(Qt.PointingHandCursor)
        self.cup_fix_btn.clicked.connect(self.fix_all_checks)
        self.cup_fix_btn.hide()
        al.addWidget(self.cup_fix_btn)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        self.progress.hide()
        al.addWidget(self.progress)
        self.progress_label = QLabel("")
        self.progress_label.setObjectName("Faint")
        self.progress_label.hide()
        al.addWidget(self.progress_label)
        btns = QHBoxLayout()
        # print time and material of the sliced plate, just above Slice (a full row: the buttons need the width)
        self.slice_info = QLabel("")
        self.slice_info.setObjectName("SliceInfo")
        self.slice_info.setToolTip(tr("slice_info_tip"))
        self.slice_info.hide()
        al.addWidget(self.slice_info, 0, Qt.AlignLeading)
        # three equal buttons, a picture over one word each (the lab chose it 23.12)
        words = [tr(k) for k in ("slice", "cancel", "action_export", "net_send_btn", "gc_btn")]
        self.slice_btn = ActionButton("layers", tr("slice"), words)
        self.slice_btn.setObjectName("Primary")
        self.slice_btn.clicked.connect(lambda: self._act("slice", "button", self.slice_or_cancel))
        self.export_btn = ActionButton("download", tr("action_export"), words)
        self.export_btn.setObjectName("Success")
        self.export_btn.setToolTip(tr("export_gcode"))
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(lambda: self._act("export", "button", self.export))
        self.send_btn = ActionButton("wifi", tr("net_send_btn"), words)
        self.send_btn.setObjectName("Success")
        self.send_btn.setToolTip(tr("net_send_tip"))
        self.send_btn.setEnabled(False)
        self.send_btn.clicked.connect(lambda: self._act("send", "button", self.send_to_printer))
        btns.setSpacing(6)
        for b in (self.slice_btn, self.export_btn, self.send_btn):
            btns.addWidget(b, 1)
        al.addLayout(btns)
        lay.addWidget(action)
        return panel

    def _install_shortcuts(self):
        """The shortcuts of ``shortcuts.SHORTCUTS`` (the same table prints the guide's shortcut page)."""
        from .shortcuts import SHORTCUTS, STANDARD_KEYS

        def via_key(name, fn):
            return lambda: self._act(name, "shortcut", fn)

        def pick(mode):
            if self.supports_card.isVisible():
                self._set_pick_mode(None if self.viewer.pick_mode == mode else mode)

        actions = {
            "new_project": self.new_project,
            "open": via_key("open", self.open_files), "save_project": via_key("save_project", self.save_project),
            "export": via_key("export", self.export), "undo": via_key("undo", self.undo), "redo": self.redo,
            "delete": self.delete_selected, "duplicate": via_key("duplicate", self.duplicate_selected),
            "select_all": self.select_all, "escape": lambda: (self._set_pick_mode(None), self.set_tool("move")),
            "tool_move": lambda: self.set_tool("move"), "tool_rotate": lambda: self.set_tool("rotate"),
            "tool_face": lambda: self.set_tool("face"), "tool_hole": lambda: self.set_tool("hole"),
            "tool_keepout": lambda: self.set_tool("keepout"), "tool_label": lambda: self.set_tool("label"),
            "tool_measure": lambda: self.set_tool("measure"),
            "sup_add": lambda: pick("add"), "sup_remove": lambda: pick("remove"),
            "arrange": via_key("arrange", self.arrange_objects), "auto_layout": lambda: self.auto_layout(),
            "slice": via_key("slice", self.slice_or_cancel),
            "layer_up": lambda: self._step_layer(1), "layer_down": lambda: self._step_layer(-1),
            "panel_left": lambda: self.toggle_panel("left"), "panel_right": lambda: self.toggle_panel("right"),
            "manual": self.open_manual,
            "history": lambda: self.history_dialog(), "zoe": lambda: self.zoe_dialog(),
            "zoe_board": lambda: self.zoe_board_dialog(),
        }
        for name, seqs, _group, _he, _en in SHORTCUTS:
            for seq in seqs:
                key = getattr(QKeySequence, seq) if seq in STANDARD_KEYS else QKeySequence(seq)
                act = QAction(self)
                act.setShortcut(key)
                act.setShortcutContext(Qt.WindowShortcut)
                act.triggered.connect(actions[name])
                self.addAction(act)

    def _start_perf_log(self):
        """The performance log (perflog): stalls of the window, with what it was doing, for support."""
        if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("UNISLICER_PERFLOG"):
            return
        from .perflog import StallLog
        self._stall_log = StallLog(profiles.USER_DIR, self._perf_state)
        self._stall_log.start(self)

    def _perf_state(self) -> dict:
        """Plate numbers for the performance log (no names): read every 50 ms, so only cheap things."""
        objs = self.objects
        t = getattr(self, "task", None)
        return {"models": len(objs), "faces": int(sum(len(o.mesh.faces) for o in objs)),
                "with_supports": sum(1 for o in objs if o.support_points is not None and len(o.support_points)),
                "view_moving": bool(getattr(self.viewer, "interacting", False)),
                "long_job": bool(getattr(self, "_long_job", 0)),
                "support_build": getattr(self, "_sup_task", None) is not None,
                "slicing": bool(t is not None and t.isRunning()),
                "mode": getattr(self.viewer, "mode", "")}

    def open_perf_log(self):
        """Info > Performance log: open the folder that holds it, to send it."""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from .perflog import LOG_NAME
        path = os.path.join(profiles.USER_DIR, LOG_NAME)
        if not os.path.exists(path):
            self.status.setText(tr("perf_log_empty"))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(profiles.USER_DIR))
        self.status.setText(tr("perf_log_hint").format(LOG_NAME))

    def open_manual(self, page: str = ""):
        """Build the user guide from the program as it is now (shortcuts, settings, printers) and open it."""
        from PySide6.QtCore import QStandardPaths, QUrl
        from PySide6.QtGui import QDesktopServices
        from .. import manual
        folder = os.path.join(QStandardPaths.writableLocation(QStandardPaths.AppDataLocation) or
                              os.path.expanduser("~"), "manual")
        lang = "he" if i18n.LANG == "he" else "en"     # Hebrew, or English for the other languages
        try:
            path = manual.write(folder, lang)
        except OSError as e:
            QMessageBox.warning(self, tr("manual_menu"), str(e))
            return
        if page == "shortcuts":                     # the one-page sheet written next to the guide
            path = os.path.join(os.path.dirname(path), manual.file_names(lang)[1])
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    # ---------------------------------------------------------- section view / unsupported areas
    def _toggle_section(self, on: bool):
        self.section_slider.setVisible(on)
        self.section_label.setVisible(on)
        self.section_axis.setVisible(on)
        self.section_flip.setVisible(on)
        if not on:
            self.viewer.section_z = 1e9
            self.viewer.section_axis, self.viewer.section_sign = 2, 1.0
            self.viewer.update()
        else:
            self._on_section(self.section_slider.value())

    def _on_section(self, value):
        """Clipping view (as Asiga Composer's clipping tool): cut every model at a height to look inside."""
        axis = {"Z": 2, "X": 0, "Y": 1}[self.section_axis.currentText()]
        flip = self.section_flip.isChecked()
        if axis == 2:
            lo = 0.0
            hi = max((o.world_bounds()[1, 2] + (self._lift(o) if self._shows_supports(o) else 0) for o in self.objects),
                     default=1.0)
        else:
            boxes = [o.world_bounds() for o in self.objects] or [np.array([[0, 0, 0], [1, 1, 1]], dtype=float)]
            lo, hi = min(b[0, axis] for b in boxes), max(b[1, axis] for b in boxes)
        t = value / 1000.0
        pos = lo + (hi - lo) * (1.0 - t if flip else t)
        full = value >= 1000
        self.viewer.section_axis = axis
        self.viewer.section_sign = -1.0 if flip else 1.0
        # keep what is below / before the cut; flipped: what is above / past it (the shader tests sign * pos > clip)
        self.viewer.section_z = 1e9 if full else (-pos if flip else pos)
        self.section_label.setText(f"{'ZXY'[[2, 0, 1].index(axis)]} {pos:.2f} mm")
        self.viewer.update()

    def _show_unsupported(self):
        """Red overlay on overhangs that no support reaches (PreForm's "show minima")."""
        if not self.minima_btn.isChecked() or self.viewer.technology != "sla":
            self.viewer.set_warning_mesh(None)
            return
        cfg = self.settings.config()
        parts, count = [], 0
        for o in self.objects:
            if o.role == "cutter" or o.direct:
                continue
            lift = self._lift(o, cfg)
            world, geo = self._support_geometry(o, lift)
            if o.support_points is not None:
                pts = o.world_support_points(lift)
            elif cfg["support_enable"]:
                if "auto_points" not in geo:      # with the model's own settings (its type's spacing, zone...)
                    geo["auto_points"] = sla_supports.drop_keepout(sla_supports.auto_support_points(world, o.config(cfg)),
                                                                   o.world_keepout(lift))
                pts = geo["auto_points"]
            else:
                pts = np.zeros((0, 3))
            faces = sla_supports.unsupported_faces(world, cfg, pts)
            if len(faces):
                count += 1
                part = Mesh(world.vertices, world.faces[faces])
                if not self._shows_supports(o):
                    part = part.translated([0, 0, -lift])
                parts.append(part)
        self.viewer.set_warning_mesh(Mesh.merge(parts) if parts else None)
        self.status.setText(tr("unsupported_found").format(count) if parts else tr("unsupported_none"))

    def support_all_islands(self, job=None, undo: bool = True, points=None) -> int:
        """Add one support at every island found by the last slice (PreForm's "support all minima"), or by
        ``job`` (the check after Auto-generate), or at ``points`` (a point under each island, worked out in a
        worker process). Returns how many were added."""
        if points is not None:
            pts = np.asarray(points, dtype=np.float64).reshape(-1, 3)
            if not len(pts):
                return 0
        else:
            if job is None:
                res = self.result or getattr(self, "_fix_result", None)
                if res is None or res[0] != "sla" or not res[1].islands:
                    self.status.setText(tr("islands_none"))
                    return 0
                job = res[1]
            if not job.islands:
                return 0
            pts = sla_supports.island_points(job.layers, job.layer_z, job.islands)
        cfg = self.settings.config()
        if undo:
            self._push_undo()
        added = 0
        for p in pts:
            for o in self.objects:
                if o.role == "cutter" or o.direct:
                    continue
                b = o.world_bounds()
                if not (b[0, 0] - 0.5 <= p[0] <= b[1, 0] + 0.5 and b[0, 1] - 0.5 <= p[1] <= b[1, 1] + 0.5):
                    continue
                lift = self._lift(o, cfg)
                world, geo = self._support_geometry(o, lift)
                if "caster" not in geo:
                    geo["caster"] = sla_supports.caster_for(world)
                contact = sla_supports.island_contact(geo["caster"], p)
                if contact is None:
                    continue        # not the island's own underside (a surface further down): its pillar holds it
                # a jaw model too, above its 3 mm zone: Fix is a click - the user's own decision, as "Support all
                # marks" is (turned into red marks instead, the islands stayed and Fix seemed to do nothing)
                if o.support_points is None:
                    o.set_world_support_points(sla_supports.drop_keepout(sla_supports.auto_support_points(world, o.config(cfg)),
                                                                         o.world_keepout(lift)), lift)
                there = o.world_support_points(lift)
                if sla_supports.has_point(there, contact):
                    continue        # put there before and the island is still loose: its pillar holds it
                o.set_world_support_points(np.vstack([there, contact[None, :]]), lift)
                added += 1
                break
        self._objects_changed(refresh_list=False)
        self.status.setText(tr("islands_supported").format(added))
        return added

    def set_panel_visible(self, side: str, visible: bool, save: bool = True):
        panel = self.left_panel if side == "left" else self.right_panel
        panel.setVisible(visible)
        button = self.left_toggle if side == "left" else self.right_toggle
        # the leading panel is on the right in Hebrew (right-to-left) layout
        physical_left = (side == "left") != (self.layoutDirection() == Qt.RightToLeft)
        points_left = physical_left == visible            # arrow shows where the panel will go
        button.setIcon(theme.icon("chevron_left" if points_left else "chevron", theme.TEXT_DIM, 14))
        button.setToolTip(tr("panel_hide") if visible else tr("panel_show"))
        if save:
            self.store.setValue(f"{side}_panel", "true" if visible else "false")

    def toggle_panel(self, side: str):
        panel = self.left_panel if side == "left" else self.right_panel
        self.set_panel_visible(side, not panel.isVisible())

    def _on_gl_failed(self, message: str):
        text = tr("gl_error").format(message)
        self.status.setText(text)
        self.empty_hint.setText(text)
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setMaximumWidth(520)
        self.empty_hint.setStyleSheet(f"color: {theme.WARNING}; font-size: 14px; background: transparent;")
        self.empty_hint.show()
        self._gl_failed = True

    # ================================================================ objects
    def selected(self) -> SceneObject | None:
        item = self.object_list.currentItem()
        if item is None:
            return None
        uid = item.data(Qt.UserRole)
        return next((o for o in self.objects if o.uid == uid), None)

    def selected_objects(self) -> list[SceneObject]:
        """Every selected object (Ctrl/Shift-click, box select, Ctrl+A); the current one first."""
        uids = [it.data(Qt.UserRole) for it in self.object_list.selectedItems()]
        cur = self.selected()
        if cur is not None and cur.uid not in uids:
            uids.insert(0, cur.uid)
        elif cur is not None:
            uids.remove(cur.uid)
            uids.insert(0, cur.uid)
        by_uid = {o.uid: o for o in self.objects}
        return [by_uid[u] for u in uids if u in by_uid]

    def select_all(self):
        if self.objects:
            self._syncing = True
            self.object_list.selectAll()
            self._syncing = False
            self._on_list_multi()

    def open_files(self):
        last = self.store.value("last_dir", os.path.expanduser("~"))
        paths, _ = QFileDialog.getOpenFileNames(self, tr("open"), last, tr("file_filter"))
        if not paths:
            return
        self.store.setValue("last_dir", os.path.dirname(paths[0]))
        models = [p for p in paths if not p.lower().endswith((".unislicer", ".usp"))]
        if not models or self.store.value("ap_show", "true") != "true":
            self.load_files(paths)
        else:
            from .add_parts_dialog import AddPartsDialog
            def first_mesh(path):
                try:
                    m = load_mesh(path)
                except Exception:
                    return None
                return m[0] if isinstance(m, list) and m else (m if not isinstance(m, list) else None)

            dlg = AddPartsDialog(models, self.store, first_mesh, self)
            if dlg.exec() != QDialog.Accepted:
                return
            self.load_parts(dlg.parts())
            others = [p for p in paths if p not in models]
            if others:
                self.load_files(others)
        for p in paths:
            self._remember_file(p)

    def load_parts(self, parts: list[dict]):
        self._long(True)
        held = self._one_undo_step()
        try:
            self._load_parts(parts)
        finally:
            self._undo_held = held
            self._long(False)
        self._spill_loaded()

    def _spill_loaded(self):
        """After files were opened: those with no room on the plate are on the next one, and the status line says so."""
        if self.__dict__.get("_hold_spill"):
            return                                   # ZOE's jobs: first each model is known by its case (load_from_zoe)
        new = self.__dict__.pop("_just_loaded", None) or []
        said = self.status.text()
        if new and self._spill_added(new):
            self.status.setText(f"{said} · {self.status.text()}")

    def _one_undo_step(self) -> bool:
        """Save the plate once and hold further saves (opening many files is one Ctrl+Z, not one per part -
        which filled the 60-step history so the plate before the load could not be had back). Returns the
        previous hold, to put back afterwards."""
        held = bool(getattr(self, "_undo_held", False))
        if not held:
            self._push_undo()
        self._undo_held = True
        self._held_before_load = held
        return held

    def _load_parts(self, parts: list[dict]):
        """Parts from the Add parts window: each with its type (on the plate or on supports, hollow), units
        and number of copies. Crowns and bridges are turned opening up (see _open_up); every other part keeps
        the file's orientation; placement as a plain Open does; no supports are added here."""
        added = []
        kinds = {}
        paths = list(dict.fromkeys(p["path"] for p in parts))
        read = dict(zip(paths, self._read_files(paths)))       # all files at once, in the background
        for part in parts:
            path = part["path"]
            meshes, source = read[path]
            if isinstance(meshes, Exception):
                meshes = self._rescue_model(path, meshes)
                if not meshes:
                    continue
            meshes = meshes if isinstance(meshes, list) else [meshes]
            group = []
            for m in meshes:
                if part.get("unit") == "inch":
                    m = Mesh(np.asarray(m.vertices) * 25.4, m.faces, m.name)
                for _ in range(max(1, int(part.get("qty", 1)))):
                    o = self.add_mesh(m, rearrange=False)
                    self._model_source[o.uid] = source
                    self._model_path[o.uid] = path
                    group.append(o)
            self._import_project_filaments(meshes)
            self._breathe()
            kind = part.get("kind", "asis")
            preset = self.DENTAL.get("model" if kind == "model_hollow" else kind)
            for o in group:                  # only a crown / bridge is turned (opening up), below
                kinds[o.uid] = kind if kind in ("crown", "gingiva") else "other"
                if kind != "asis":
                    o.__dict__["part_kind"] = kinds[o.uid]     # Auto orient knows a crown picked here
                if preset is not None:
                    o.direct = preset[1]         # a model prints straight on the plate, a crown on supports
                if kind == "model_hollow":
                    o.settings["hollow_enable"] = True
            added += group
        if not added:
            return
        added = self._join_dentures(added)
        self._open_up(added, kinds)
        self._arrange_added(added)
        self._objects_changed()
        self.viewer.fit_objects()
        self._undo_held = self.__dict__.get("_held_before_load", False)
        for o in added:                       # after arranging, so Ctrl+Z first undoes an automatic repair
            self._check_learned_repair(o)
        self._auto_close_holes(added)
        self.status.setText(tr("ap_loaded").format(len(added)))
        self._just_loaded = added

    def load_files(self, paths):
        self._long(True)
        held = self._one_undo_step()
        try:
            self._load_files(paths)
        finally:
            self._undo_held = held
            self._long(False)
        self._spill_loaded()

    def _read_files(self, paths) -> list:
        """[(meshes or the error, source)] for each file, read on several threads in the background with
        what loading asks of each mesh worked out there too (closed or not, the part type, a crown's
        opening, a mask's flat side, the repair fingerprint): one file after another, on the window's
        thread, 14 crowns took ~7 s with the window frozen up to 1.3 s at a time."""
        from concurrent.futures import ThreadPoolExecutor
        from .. import dental_cad
        crowns_on = self.store.value("crowns_open_up", "true") == "true"
        tissue_on = self.store.value("tissue_flat_up", "true") == "true"
        learned = bool(self.assistant.enabled and self.assistant.data.get("repair", {}).get("by_sig"))

        def one(path):
            try:
                meshes = load_mesh(path)
            except Exception as exc:
                return exc, ""
            source = self._file_source(path)
            for m in meshes:
                try:
                    closed = m.is_watertight()
                    kind = dental_cad.kind_of(m.name, m)
                    if kind == "crown" and crowns_on:
                        dental_cad.opening_direction(m)        # kept on the mesh for the turn after loading
                    elif kind == "gingiva" and tissue_on:
                        dental_cad.flat_side(m)
                    # also for every open file: it is closed right after loading, and a repair the user then
                    # runs must be learned for what was wrong with the file, not for the closed copy
                    if (learned or not closed) and not (closed and len(m.faces) > 150_000):
                        from .. import mesh_tools
                        from ..assistant import repair_fingerprint
                        m.__dict__["_repair_fp"] = (m.vertices, repair_fingerprint(mesh_tools.analyze(m), source))
                except Exception:
                    pass                                         # worked out again later, as before
            return meshes, source

        paths = list(paths)
        if len(paths) <= 1:
            # one file read on the window's thread froze it through the parse and the crown-opening cut
            # (~0.1 s, more for a big or open mesh); on a background thread the window keeps repainting
            return self._in_background(lambda: [one(p) for p in paths])
        from .. import file_reading, parallel
        if parallel.pool() is not None and not parallel.busy():
            # in the worker pool: on threads here the parsing held the window up to ~0.9 s at a time
            args = [(p, self._file_source(p), crowns_on, tissue_on, learned) for p in paths]

            def in_pool():
                return parallel.run_chunks(file_reading.read_for_window, args,
                                           weights=[max(1, os.path.getsize(p) if os.path.exists(p) else 1)
                                                    for p in paths])
            try:
                return self._in_background(in_pool)
            except Exception:
                pass                                     # e.g. a result that cannot travel back: read here
        workers = max(1, min(len(paths), (os.cpu_count() or 2), 8))

        def all_files():
            with ThreadPoolExecutor(max_workers=workers) as ex:
                return list(ex.map(one, paths))
        return self._in_background(all_files)

    def _load_files(self, paths):
        added = None
        loaded = []
        for path, (meshes, source) in zip(paths, self._read_files(paths)):
            if isinstance(meshes, Exception):
                meshes = self._rescue_model(path, meshes)     # the assistant tries to recover the file
                if not meshes:
                    continue
            new_objs = []
            for m in meshes:
                hit = m.__dict__.get("_repair_fp")
                added = self.add_mesh(m, rearrange=False)
                self._model_source[added.uid] = source
                self._model_path[added.uid] = path
                if hit is not None:
                    # what was wrong with the file itself: the automatic hole closing right after loading
                    # changes the mesh, and a repair run after it was learned as "clean" - never matched
                    self.__dict__.setdefault("_file_fp", {})[added.uid] = hit[1]
                new_objs.append(added)
                self.status.setText(tr("loaded").format(m.name, len(m.faces)))
            self._import_project_filaments(meshes)
            loaded += new_objs
            self._breathe()
        loaded = self._join_dentures(loaded)
        if added is not None and added not in loaded:
            added = loaded[-1]
        self._open_up(loaded)                     # crowns and bridges: opening up, before arranging
        if added is not None:
            self._warm_outlines(self.objects)
            self._arrange_added(loaded)
            self.viewer.fit_objects()
        self._undo_held = self.__dict__.get("_held_before_load", False)
        for o in loaded:                      # after arranging, so Ctrl+Z first undoes an automatic repair
            self._check_learned_repair(o)
        self._auto_close_holes(loaded)
        self._just_loaded = loaded

    def _warm_outlines(self, objs):
        """The parts' outlines seen from above, which the layout needs, worked out on background threads
        before it runs (kept with each mesh): on the window's thread they froze it for seconds after loading
        a full plate."""
        from .. import layout
        todo = [o for o in objs if o.role != "cutter"]
        if len(todo) < 2:
            return

        from .. import dental_cad

        def one(o):
            layout.footprint(o)
            # the automatic model type (a horseshoe arch or not) - asked when the plate's settings are read,
            # on the window's thread, ~0.4 s an arch (the pre-slice after loading froze it ~1 s); kept on the mesh
            dental_cad.model_type_of(o.name, o.mesh)

        def work():
            from concurrent.futures import ThreadPoolExecutor
            from .. import parallel, ready
            if parallel.pool() is not None and not parallel.busy():      # in the worker processes: threads here hold the window
                got = parallel.run_chunks(ready.outline_job, [(Mesh(o.mesh.vertices, o.mesh.faces), o.world_matrix(), o.name)
                                                              for o in todo], weights=[len(o.mesh.faces) + 1 for o in todo])
                for o, (shape, memos) in zip(todo, got):
                    layout.keep_footprint(o, *shape)
                    for k, value in memos.items():
                        o.mesh.__dict__.setdefault(k, (o.mesh.vertices, value))
                return
            with ThreadPoolExecutor(max_workers=min(4, len(todo), os.cpu_count() or 1)) as ex:
                list(ex.map(one, todo))
        try:
            self._in_background(work)
        except Exception:
            pass                                  # the layout works them out itself

    def _open_up(self, objs, kinds: dict | None = None) -> int:
        """The two automatic turns, and only these: crowns and bridges with their opening (fitting surface)
        up, and gingiva masks with their flat side up, away from the plate. Only parts of those types are
        turned (``kinds``: the type chosen for each part in Add parts; otherwise the part's own model type or
        what its name and shape say); a part already that way up stays as it is; every other part keeps its
        orientation. Each is switched off under More. Returns how many parts were turned."""
        crowns_on = self.store.value("crowns_open_up", "true") == "true"
        tissue_on = self.store.value("tissue_flat_up", "true") == "true"
        if not (crowns_on or tissue_on):
            return 0
        from .. import dental_cad, front_lean
        from ..mesh import rotation_between
        cfg = self.settings.config()
        crowns, tissues = [], []
        for o in objs:
            if o.role == "cutter":
                continue
            kind = (kinds or {}).get(o.uid)
            if kind is None:
                own = o.settings.get("sla_model_type")
                kind = "crown" if own == "cb" else "gingiva" if own == "gingiva" else (
                    None if own not in (None, "auto") else dental_cad.kind_of(o.name, o.mesh))
            if kind == "crown" and crowns_on:
                crowns.append(o)
            elif kind == "gingiva" and tissue_on:
                tissues.append(o)
        if not crowns and not tissues:
            return 0
        # front bridges lean back on a printer that asks for it, the others stand straight
        most = float(cfg.get("sla_crown_lean") or 0.0) if cfg["technology"] == "sla" else 0.0
        leans = {o.uid for o in crowns if most > 0 and front_lean.wanted(cfg, o.name)}

        def look():
            out = (dental_cad.opening_directions([o.mesh for o in crowns])
                   + [dental_cad.flat_side(o.mesh) for o in tissues])
            for o in crowns:
                if o.uid in leans:
                    front_lean.degrees(o.mesh, most)      # kept on the mesh for the turn below
            return out
        found = self._in_background(look)
        turned = 0
        for o, d in zip(crowns + tissues, found):
            if d is None:
                continue
            dw = o.matrix()[:3, :3] @ d
            dw /= np.linalg.norm(dw) or 1.0
            back = front_lean.degrees(o.mesh, most) if o.uid in leans else 0.0
            if back and front_lean.leaning(o.mesh, o.matrix()):
                continue                              # leaning back already
            if dw[2] > 0.98:
                if not back:
                    continue                          # already that side up
                rot = np.eye(3)
            elif dw[2] < -0.98:                         # upside down: turn over about its long side
                size = o.world_size()
                rot = np.diag([1.0, -1.0, -1.0]) if size[0] >= size[1] else np.diag([-1.0, 1.0, -1.0])
            else:
                rot = rotation_between(dw, np.array([0.0, 0.0, 1.0]))
            if back:
                rot = front_lean.lean(o.mesh, rot @ o.matrix()[:3, :3], most) @ rot
            o.apply_world_rotation(rot)
            self._drop_supports(o)
            turned += 1
        if turned:
            self.status.setText(tr("auto_turn_done").format(turned))
        return turned

    # ================================================================ dentures: base and teeth as one
    def _is_stratasys(self) -> bool:
        return profiles.load("printers").get(self.settings.printer_id, {}).get("vendor") == "Stratasys"

    def _is_formlabs(self) -> bool:
        return profiles.load("printers").get(self.settings.printer_id, {}).get("vendor") == "Formlabs"

    def _join_dentures(self, objs, allow_open: bool = False) -> list:
        """A printer that prints a denture in one go (PolyJet): its base and teeth, separate files in the same
        coordinates, become one model exactly as designed, each still with its own shade - laid out as separate
        models they came apart (Benny 26.12). Only parts still lying as in their files. A part with holes waits
        until these are closed (``_on_closed`` comes back here): closing them changes its faces, and the shades'
        regions would be lost. Returns ``objs`` with each joined model in place of its parts."""
        if self.settings.config()["sla_process"] != "polyjet":
            return objs
        from .. import denture_join
        parts = [o for o in objs if o.role != "cutter" and o in self.objects and o.__dict__.get("_design_box")
                 and denture_join.candidate(o.name) and not o.labels and not len(o.drain_holes)]
        if len(parts) < 2:
            return objs

        def offset(o):
            lo, hi = o.__dict__["_design_box"]
            return (lo + hi) / 2                      # the mesh is centred on its own origin
        found = self._in_background(lambda: denture_join.groups(
            [(denture_join.case_key(o.name), o.mesh, offset(o)) for o in parts]))
        out, done = list(objs), 0
        for group in found:
            group = [parts[i] for i in group]
            back = np.linalg.inv(group[0].matrix()[:3, :3])
            rel = [o.matrix()[:3, :3] @ back for o in group[1:]]
            if any(not np.allclose(m[2], [0, 0, 1]) or not np.allclose(m[:, 2], [0, 0, 1])
                   or not np.isclose(np.linalg.det(m), 1) for m in rel):
                continue                              # tilted or scaled on their own: left as the user has them
            #                                           (a turn about the vertical is only how the layout laid them)
            if not allow_open and not all(o.mesh.is_watertight() for o in group):
                continue
            if allow_open and not done:
                self._push_undo()                     # (while loading, the load itself is the one undo step)
            new = self._denture_of(group, [offset(o) for o in group])
            at = min(self.objects.index(o) for o in group)
            for o in group:
                self.objects.remove(o)
                self.viewer.remove_object(o.uid)
            self.objects.insert(at, new)
            at = min(out.index(o) for o in group)
            out = [o for o in out if o not in group]
            out.insert(at, new)
            done += 1
        if done:
            self.status.setText(tr("denture_joined").format(done))
        return out

    def _denture_of(self, group, offsets) -> SceneObject:
        """One model of a base (first) and its teeth, at the base's place on the plate."""
        base = group[0]
        whole = Mesh.merge([o.mesh.translated(c) for o, c in zip(group, offsets)], base.name)
        new = SceneObject.from_mesh(whole, base.name)
        regions, off = [], 0
        teeth = sum(r["name"].startswith("Teeth ") for o in group for r in o.regions)
        for o in group:
            n = len(o.mesh.faces)
            if o.regions:
                regions += [dict(r, faces=np.asarray(r["faces"], dtype=np.int64) + off) for r in o.regions]
            else:
                if o is not base:
                    teeth += 1
                regions.append({"name": "Gingiva" if o is base else f"Teeth {teeth}",
                                "faces": np.arange(off, off + n), "shade": o.material})
            off += n
        new.regions = regions
        new.x, new.y, new.z = base.x, base.y, base.z
        new.rotation, new.scale = base.rotation.copy(), base.scale.copy()
        new.base_rotation, new.mirror = base.base_rotation.copy(), base.mirror.copy()
        new.direct, new.settings = base.direct, dict(base.settings)
        for memo in ("_model_source", "_model_path", "_zoe_case", "_zoe_day"):
            kept = self.__dict__.get(memo)
            if kept and base.uid in kept:
                kept[new.uid] = kept[base.uid]
        joined = self.__dict__.setdefault("_joined_paths", {})              # ZOE lists each of the files
        joined[new.uid] = [f for o in group for f in joined.get(o.uid) or [self._model_path.get(o.uid) or o.name]]
        if getattr(self, "_long_job", 0):
            self._added_in_job = getattr(self, "_added_in_job", []) + [new.uid]
        return new

    # ================================================================ "Flip gingiva" tile
    def _gingiva_tile(self, tech: str):
        """A tile among the resin settings' tiles: on = gingiva masks turned flat side up by themselves, off =
        left as they came from the design (the same as More > Gingiva masks: flat side up)."""
        if tech != "sla":
            return None
        card = QFrame()
        card.setObjectName("TileCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(0, 0, 0, 0)
        b = QToolButton()
        b.setObjectName("SectionTile")
        b.setCheckable(True)
        b.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        b.setIconSize(QSize(22, 22))
        b.setIcon(theme.icon("flat", theme.ACCENT, 22))
        b.setText(tr("tissue_up_btn"))
        b.setToolTip(tr("tissue_up_tip"))
        b.setMinimumWidth(10)
        b.setFixedHeight(64)
        b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        b.setCursor(Qt.PointingHandCursor)
        b.setStyleSheet(f"QToolButton:checked {{ background: {theme.ACCENT}; color: {theme.ON_ACCENT}; "
                        f"border-radius: 8px; }}")
        act = getattr(self, "tissue_up_act", None)
        b.setChecked(act.isChecked() if act is not None else self.store.value("tissue_flat_up", "true") == "true")
        b.toggled.connect(lambda on: self.tissue_up_act.setChecked(on) if getattr(self, "tissue_up_act", None) is not None
                          else self.store.setValue("tissue_flat_up", "true" if on else "false"))
        def paint(on):                       # the picture stays visible on the lit (on) tile
            b.setIcon(theme.icon("flat", theme.ON_ACCENT if on else theme.ACCENT, 22))
        b.toggled.connect(paint)
        paint(b.isChecked())
        lay.addWidget(b)
        self.tissue_up_btn = b
        return card

    def _sync_gingiva_tile(self, on: bool):
        try:
            if self.tissue_up_btn is not None and self.tissue_up_btn.isChecked() != on:
                self.tissue_up_btn.setChecked(on)
        except RuntimeError:                 # the panel was rebuilt: that tile is gone
            self.tissue_up_btn = None

    # ================================================================ learned repairs
    def _file_source(self, path: str) -> str:
        """"extension|exporting program" of a model file (the program that wrote it, when it says so)."""
        from .. import model_rescue
        ext = os.path.splitext(path)[1].lower() or "?"
        try:
            with open(path, "rb") as fh:
                data = fh.read(4096)         # the header says it (4 MB a file was read on the window's thread)
            prog = model_rescue.exporter_of(data) or "-"
        except Exception:
            prog = "-"
        return f"{ext}|{prog}"

    def _repair_fingerprint(self, o) -> str:
        known = self.__dict__.get("_file_fp", {}).get(o.uid)    # the file as it was read
        if known is not None:
            return known
        hit = o.mesh.__dict__.get("_repair_fp")             # worked out while the file was read
        if hit is not None and hit[0] is o.mesh.vertices:
            return hit[1]
        from .. import mesh_tools
        from ..assistant import repair_fingerprint
        return repair_fingerprint(mesh_tools.analyze(o.mesh), self._model_source.get(o.uid, ""))

    def _recipe_text(self, recipe: dict) -> str:
        if recipe.get("mode") != "advanced":
            return tr("rr_basic")
        yes, no = tr("rr_yes"), tr("rr_no")
        return tr("rr_advanced").format(f"{recipe['weld']:g}", f"{recipe['shells'] * 100:g}",
                                        yes if recipe["holes"] else no, yes if recipe["nonmanifold"] else no)

    def _apply_repair_recipe(self, o, recipe: dict) -> dict:
        """Repair a model the way the user repaired similar ones (quick repair, or the advanced options)."""
        mesh = o.mesh
        if recipe.get("mode") == "advanced":
            fixed, rep, _ok = self._repair_in_worker(
                mesh, "advanced", (recipe["weld"], recipe["shells"], recipe["nonmanifold"], recipe["holes"]))
        else:
            fixed, rep, _ok = self._repair_in_worker(mesh, "quick")
        o.mesh = fixed
        o.regions = []                    # faces changed: shaded regions / filament parts no longer apply
        o.filament_parts = []
        self._drop_supports(o)
        return rep

    # ---------------------------------------------------------------- automatic hole closing on load
    def _auto_close_holes(self, objs):
        """Models that load open (not watertight) are closed in the background, in a worker process so the
        program stays responsive (fast repair, then the advanced one). Ctrl+Z gives back the file's mesh."""
        if self.store.value("auto_close_holes", "true") != "true":
            return
        for o in objs:
            try:
                if o.role == "cutter" or o.mesh.is_watertight():
                    continue
            except Exception:
                continue
            self._start_close(o)

    def _start_close(self, o):
        from ..mesh import Mesh  # noqa: F401  (imported here: the worker returns raw arrays)
        mesh = o.mesh

        def work(progress, cancelled):
            from .. import mesh_tools, parallel
            ex = parallel.pool()
            if ex is not None:
                try:
                    return ex.submit(mesh_tools.watertight_job, mesh.vertices, mesh.faces, mesh.name).result()
                except Exception:
                    if cancelled():                  # the program is closing: not again here
                        raise InterruptedError
            if cancelled():
                raise InterruptedError
            return mesh_tools.watertight_job(mesh.vertices, mesh.faces, mesh.name)

        task = Task(work, self)
        task._uid = o.uid
        task.succeeded.connect(lambda res, o=o, mesh=mesh: self._on_closed(o, mesh, res))
        task.finished.connect(self._slice_if_waiting_for_close)
        if not hasattr(self, "_close_tasks"):
            self._close_tasks = []
        self._close_tasks.append(task)
        task.finished.connect(lambda t=task: t in self._close_tasks and self._close_tasks.remove(t))
        self.status.setText(tr("closing_holes").format(o.name or "model"))
        task.start(QThread.LowPriority)

    def _on_closed(self, o, original, res):
        from ..mesh import Mesh
        v, f, ok = res
        if o.mesh is not original:
            return                            # changed meanwhile: leave it alone
        if o not in self.objects:
            # moved to another plate meanwhile: closed there all the same (quietly - no undo step, not drawn)
            if any(o in (st.get("objects") or []) for st in self._book()) and (ok or len(f) != len(original.faces)):
                o.mesh = Mesh(v, f, original.name)
                for memo in ("_horseshoe", "_kind", "_solid", "_opening", "_front_lean"):
                    hit = original.__dict__.get(memo)
                    if hit is not None and hit[0] is original.vertices:
                        o.mesh.__dict__[memo] = (o.mesh.vertices, hit[1])
                o.__dict__.pop("_bounds_cache", None)
                o.regions = []
                o.filament_parts = []
            return
        if not ok and len(f) == len(original.faces):
            self.status.setText(tr("holes_not_closed").format(o.name or "model"))
            return
        self._push_undo()
        if getattr(self, "_auto_islands_running", False):
            self._closed_during_check = True      # the island check under way restarts on the closed mesh
        o.mesh = Mesh(v, f, original.name)
        # what was found about the open file holds for the closed one (closing holes leaves its outline from
        # above and its type as they were): worked out again it took ~0.4 s an arch, on the window's thread
        for memo in ("_horseshoe", "_kind", "_solid", "_opening", "_front_lean"):
            hit = original.__dict__.get(memo)
            if hit is not None and hit[0] is original.vertices:
                o.mesh.__dict__[memo] = (o.mesh.vertices, hit[1])
        o.__dict__.pop("_bounds_cache", None)
        o.regions = []
        o.filament_parts = []
        before = list(self.objects)
        joined = [x for x in self._join_dentures(before) if x not in before] if ok else []
        if joined:                            # the last hole of a denture's parts is closed: now as one model
            self._arrange_added(joined)
        self._objects_changed()
        self.status.setText(tr("holes_closed" if ok else "holes_partly_closed").format(o.name or "model"))

    def _slice_if_waiting_for_close(self):
        """A Slice pressed while holes were being closed: now that the last one is done."""
        def go():
            if self._closing_holes() or not self.__dict__.get("_slice_after_close"):
                return
            self._slice_after_close = False
            self.progress.setRange(0, 1000)
            self.slice()
        self._later(0, go)

    def _closing_holes(self) -> bool:
        """Holes still being closed in a model of the plate shown (models of the other plates are closed in
        the background too, but a slice of this plate does not wait for them)."""
        here = {o.uid for o in self.objects}
        return any(t.isRunning() and getattr(t, "_uid", None) in here for t in getattr(self, "_close_tasks", []))

    def _check_learned_repair(self, o):
        """A model that loaded with problems like ones the user repaired before: repair it the same way
        (automatically when that is switched on), or offer it in the assistant."""
        if not self.assistant.enabled or o.role == "cutter":
            return
        if o.mesh.is_watertight() and len(o.mesh.faces) > 150_000:
            return                        # a big closed model: nothing worth the time to analyse
        if not self.assistant.data.get("repair", {}).get("by_sig"):
            return                        # no repair learned yet: nothing to match (skips a full analysis)
        try:
            fp = self._repair_fingerprint(o)
        except Exception:
            return
        recipe = self.assistant.repair_recipe(fp)
        if recipe is None:
            return
        if self.assistant.auto_repair:
            self._push_undo()                 # Ctrl+Z gives back the model as it was in the file
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                self._apply_repair_recipe(o, recipe)
            except Exception:
                return
            finally:
                QApplication.restoreOverrideCursor()
            self.assistant.note_auto_repair()
            self._objects_changed()
            self.status.setText(tr("rr_auto_done").format(o.name, self._recipe_text(recipe)))
        else:
            self._repair_offers[o.uid] = recipe
            self._schedule_suggestions()

    def _on_auto_repair_toggled(self, on: bool):
        self.assistant.set_auto_repair(on)
        if on and self._repair_offers:          # models already offered: repair them now, as asked
            self._push_undo()
            for o in [x for x in self.objects if x.uid in self._repair_offers]:
                self._apply_repair_recipe(o, self._repair_offers.pop(o.uid))
                self.assistant.note_auto_repair()
            self._objects_changed()
        self._schedule_suggestions()

    def _learn_repair(self, fingerprints: dict, recipe: dict):
        learned = False
        for fp in fingerprints.values():
            learned |= self.assistant.learn_repair(fp, recipe)
        if learned:
            self.status.setText(self.status.text() + "  ·  " + tr("rr_learned"))

    # ================================================================ filaments (multi-colour FDM)
    def _import_project_filaments(self, meshes):
        """A Bambu / Orca / Creality Print project names its filaments: take their colours and types."""
        info = next((getattr(m, "project_filaments", None) for m in meshes if getattr(m, "project_filaments", None)), None)
        if not info or not info.get("colours"):
            return
        from .. import filaments as fil
        cfg = self.settings.config()
        used = max([n for o in self.objects for n in o.filaments_used()] + [1])
        count = max(int(cfg["filament_count"]), min(16, max(used, len(info["colours"]))))
        colours = [fil.normalise_colour(c) for c in info["colours"]][:16]
        types = [t.upper() for t in info.get("types", [])][:16]
        old_c = cfg["filament_colors"].split(";")
        old_t = cfg["filament_types"].split(";")
        colours += old_c[len(colours):count]
        types += old_t[len(types):count]
        self.settings.set_value("filament_count", count)
        self.settings.set_value("filament_colors", ";".join(colours[:count]))
        self.settings.set_value("filament_types", ";".join(t or "PLA" for t in types[:count]))
        if cfg["technology"] == "fdm":
            self.status.setText(tr("fil_imported").format(count))
        self._objects_changed()

    def sync_cfs(self):
        """Read the filaments loaded in the printer's CFS (Creality, LAN mode) and offer them as the print's filaments."""
        from .. import network
        printers = [p for p in network.load_printers() if p.kind == "creality"]
        mine = [p for p in printers if p.printer_id == self.settings.printer_id] or printers
        if not mine:
            QMessageBox.information(self, tr("fil_sync_title"), tr("fil_sync_none"))
            return
        target = mine[0]
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            slots = network.creality_cfs_slots(target.host)
        except Exception as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, tr("fil_sync_title"),
                                tr("fil_sync_failed").format(target.name) + "\n\n" +
                                (network.explain(exc, "he" if i18n.LANG == "he" else "en") if isinstance(exc, network.NetworkError)
                                 else f"{type(exc).__name__}: {exc}"))
            return
        finally:
            if QApplication.overrideCursor() is not None:
                QApplication.restoreOverrideCursor()
        panel = self.settings.filament_panel
        panel.set_cfs_slots(slots)
        loaded = [s for s in slots if s.get("loaded") and s.get("slot") != "EXT"]
        if not loaded:
            QMessageBox.information(self, tr("fil_sync_title"), tr("fil_sync_empty").format(target.name))
            return
        listing = "\n".join(f"• {s['slot']}: {s.get('type', '')} {s.get('name', '')}  {s.get('colour', '')}".rstrip()
                            for s in loaded)
        ans = QMessageBox.question(self, tr("fil_sync_title"), tr("fil_sync_use").format(target.name, listing))
        if ans == QMessageBox.Yes:
            panel.use_printer_slots()
            self._objects_changed()
        self.status.setText(tr("fil_synced").format(len(loaded), target.name))

    def filament_colour_rgb(self, number: int, cfg=None):
        from .. import filaments as fil
        cfg = cfg or self.settings.config()
        flist = fil.filament_list(cfg)
        k = max(0, int(number) - 1)
        return fil.rgb(flist[k].colour) if k < len(flist) else fil.rgb(fil.DEFAULT_COLOURS[k % len(fil.DEFAULT_COLOURS)])

    def _multi_filament_view(self, cfg) -> bool:
        return cfg["technology"] == "fdm" and (int(cfg["filament_count"]) > 1 or
                                               any(o.filaments_used() != [1] for o in self.objects))

    def set_filament_selected(self, number: int):
        """Print the selected models with filament ``number`` (1 = T0); adds filament slots if needed."""
        group = self.selected_objects()
        if not group:
            return
        self._push_undo()
        for o in group:
            o.filament = int(number)
            o.filament_parts = []
        cfg = self.settings.config()
        if number > int(cfg["filament_count"]):
            self.settings.set_value("filament_count", int(number))
        self._objects_changed()
        self.status.setText(tr("fil_assigned").format(number, len(group)))

    def _fill_filament_menu(self, menu):
        from PySide6.QtGui import QColor, QIcon, QPixmap
        from .. import filaments as fil
        cfg = self.settings.config()
        flist = fil.filament_list(cfg)
        group = self.selected_objects()
        current = {n for o in group for n in o.filaments_used()}
        for k in range(max(len(flist), min(16, len(flist) + 1))):
            colour = flist[k].colour if k < len(flist) else fil.DEFAULT_COLOURS[k % len(fil.DEFAULT_COLOURS)]
            pm = QPixmap(16, 16)
            pm.fill(QColor(colour))
            label = (tr("fil_n").format(k + 1) + (f"  ·  {flist[k].type}" if k < len(flist) else "  ·  " + tr("fil_new")))
            act = menu.addAction(QIcon(pm), label, lambda n=k + 1: self.set_filament_selected(n))
            act.setCheckable(True)
            act.setChecked(current == {k + 1})
        if any(o.filament_parts for o in group):
            menu.addSeparator()
            note = menu.addAction(tr("fil_parts_note"))
            note.setEnabled(False)
        menu.addSeparator()
        menu.addAction(theme.icon("settings"), tr("fil_edit") + "…", self.filaments_dialog)

    def filaments_dialog(self):
        """Edit the print's filaments: count, colour, type and temperature of each."""
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import QColorDialog, QComboBox, QGridLayout, QLabel, QPushButton, QSpinBox
        from .. import filaments as fil
        cfg = self.settings.config()
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("fil_title"))
        lay = QVBoxLayout(dlg)
        intro = QLabel(tr("fil_intro"))
        intro.setWordWrap(True)
        lay.addWidget(intro)
        count = QSpinBox()
        count.setRange(1, 16)
        count.setValue(int(cfg["filament_count"]))
        row = QHBoxLayout()
        row.addWidget(QLabel(tr("fil_count")))
        row.addWidget(count)
        row.addStretch(1)
        lay.addLayout(row)
        grid = QGridLayout()
        lay.addLayout(grid)
        state = {"rows": []}
        types = ("PLA", "PETG", "ABS", "ASA", "TPU", "PA", "PC", "PVA", "HIPS")

        def build():
            while grid.count():
                w = grid.takeAt(0).widget()
                if w is not None:
                    w.deleteLater()
            flist = fil.filament_list(self.settings.config().update({"filament_count": count.value(),
                                                                         "filament_colors": ";".join(r["colour"] for r in state["rows"])
                                                                         if state["rows"] else cfg["filament_colors"],
                                                                         "filament_types": ";".join(r["type"].currentText() for r in state["rows"])
                                                                         if state["rows"] else cfg["filament_types"]}))
            old = state["rows"]
            state["rows"] = []
            for h, text in enumerate((tr("fil_slot"), tr("fil_colour"), tr("fil_type"), tr("fil_temp"))):
                lab = QLabel(f"<b>{text}</b>")
                grid.addWidget(lab, 0, h)
            for k, f in enumerate(flist):
                r = {"colour": old[k]["colour"] if k < len(old) else f.colour}
                grid.addWidget(QLabel(f"T{k}  ({tr('fil_n').format(k + 1)})"), k + 1, 0)
                btn = QPushButton(r["colour"])
                btn.setStyleSheet(f"background:{r['colour']}; color:{'#000' if sum(fil.rgb(r['colour'])) > 1.5 else '#fff'}")

                def pick(_=False, r=r, btn=btn):
                    c = QColorDialog.getColor(QColor(r["colour"]), dlg, tr("fil_colour"))
                    if c.isValid():
                        r["colour"] = c.name().upper()
                        btn.setText(r["colour"])
                        btn.setStyleSheet(f"background:{r['colour']}; color:{'#000' if sum(fil.rgb(r['colour'])) > 1.5 else '#fff'}")
                btn.clicked.connect(pick)
                grid.addWidget(btn, k + 1, 1)
                combo = QComboBox()
                combo.setEditable(True)
                combo.addItems(types)
                combo.setCurrentText(old[k]["type"].currentText() if k < len(old) else f.type)
                r["type"] = combo
                grid.addWidget(combo, k + 1, 2)
                temp = QSpinBox()
                temp.setRange(150, 350)
                temp.setSuffix(" °C")
                temp.setValue(old[k]["temp"].value() if k < len(old) else f.temp)
                r["temp"] = temp
                grid.addWidget(temp, k + 1, 3)
                state["rows"].append(r)

        build()
        count.valueChanged.connect(lambda _v: build())
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        ok = QPushButton(tr("apply"))
        ok.setDefault(True)
        cancel = QPushButton(tr("cancel"))
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        lay.addLayout(buttons)
        cancel.clicked.connect(dlg.reject)
        ok.clicked.connect(dlg.accept)
        if dlg.exec() != QDialog.Accepted:
            return
        rows = state["rows"]
        base_temp = int(cfg["nozzle_temp"])
        temps = [r["temp"].value() for r in rows]
        self.settings.set_value("filament_count", len(rows))
        self.settings.set_value("filament_colors", ";".join(r["colour"] for r in rows))
        self.settings.set_value("filament_types", ";".join(r["type"].currentText().strip().upper() or "PLA" for r in rows))
        self.settings.set_value("filament_temps", "" if all(t == base_temp for t in temps) else ";".join(map(str, temps)))
        self._objects_changed()

    def _rescue_model(self, path: str, error: Exception) -> list:
        """A model that did not load: recover it without losing quality, and learn what worked."""
        from .. import model_rescue
        name = os.path.basename(path)
        data_sig = None
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            try:
                with open(path, "rb") as fh:
                    data_sig = model_rescue.signature(path, fh.read(), error)
            except OSError:
                pass
            hint = self.assistant.rescue_order(data_sig) if data_sig else []
            result = model_rescue.rescue(path, error, hint)
        except model_rescue.RescueFailed as fail:
            QApplication.restoreOverrideCursor()
            self.assistant.learn_rescue(getattr(fail, "signature", data_sig or ""), None)
            quiet = self.__dict__.get("_quiet_load")
            if quiet is not None:                    # loading from ZOE: no message box, told in the status line
                quiet.append(name)
                return []
            QMessageBox.warning(self, tr("load_error"), tr("rs_failed").format(name) + "\n\n" +
                                tr("rs_why_" + (fail.reason if fail.reason in model_rescue.REASONS else "unknown")) +
                                (f"\n\n({fail.detail})" if fail.detail else "") + f"\n\n{type(error).__name__}: {error}")
            return []
        finally:
            if QApplication.overrideCursor() is not None:
                QApplication.restoreOverrideCursor()
        self.assistant.learn_rescue(result.signature, result.strategy)
        lines = [f"• {tr(k).format(*a)}" for k, a in result.notes] or [f"• {tr('rs_generic')}"]
        quality = tr("rs_quality").format(result.kept, result.dropped)
        text = tr("rs_done").format(name) + "\n\n" + "\n".join(lines) + "\n\n" + quality
        self.status.setText(tr("rs_status").format(name))
        QMessageBox.information(self, tr("rs_title"), text)
        return result.meshes

    def _settings_now(self) -> None:
        """A printer or setting chosen a moment ago takes effect now, before parts are placed. Its change comes 0.2 s
        late, and one that came after parts were laid out on the new plate moved them once more, as if they still
        stood on the old one: LS+ to CS+ by 15 and 26 mm, the raft past the plate's edge (25.12)."""
        if self._settings_timer.isActive():
            self._settings_timer.stop()
            self._on_settings_changed()

    def add_mesh(self, mesh, rearrange: bool = True):
        self._settings_now()
        self._push_undo()
        obj = SceneObject.from_mesh(mesh)
        cfg = self.settings.config()
        obj.x, obj.y = self._plate_center(cfg)
        # a model added now takes the raft picked last (Solid lite, say) when the plate's is another: picked
        # for one model, the plate stayed on Solid and every part added after it got Solid at Auto-generate
        last = getattr(self, "_new_model_raft", "")
        if cfg["technology"] == "sla" and last and cfg["sla_raft_type"] != last:
            obj.settings["sla_raft_type"] = last
        self.objects.append(obj)
        if rearrange:
            self._arrange(cfg)
        if getattr(self, "_long_job", 0):
            self._added_in_job = getattr(self, "_added_in_job", []) + [obj.uid]
            return obj                    # opening many files: the plate is refreshed once, at the end
        self._refresh_objects(select=obj.uid)
        return obj

    def void_body_dialog(self):
        """Shapes › Insert / void body: a ready hole or pocket (die pin, magnet, implant analog, insert, vent)
        cut into the selected model; it is a cutter part, so it can be dragged to the exact spot."""
        from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout
        from .. import void_body
        target = self.selected()
        if target is not None and target.role == "cutter":
            target = None
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("void_title"))
        form = QFormLayout(dlg)
        preset = QComboBox()
        for key in void_body.PRESETS:
            preset.addItem(tr("void_" + key), key)
        preset.addItem(tr("void_custom"), "custom")
        shape = QComboBox()
        shape.addItem(tr("void_cylinder"), "cylinder")
        shape.addItem(tr("void_box"), "box")
        side = QComboBox()
        for k in void_body.SIDES:
            side.addItem(tr("void_side_" + k), k)

        def spin(lo, hi, step, suffix=" mm"):
            w = QDoubleSpinBox()
            w.setRange(lo, hi)
            w.setDecimals(2)
            w.setSingleStep(step)
            w.setSuffix(suffix)
            return w
        dia, length, depth, clear = spin(0.3, 60, 0.1), spin(0.3, 120, 0.5), spin(0.2, 200, 0.5), spin(0.0, 2.0, 0.05)
        form.addRow(tr("void_preset"), preset)
        form.addRow(tr("void_shape"), shape)
        form.addRow(tr("void_diameter"), dia)
        form.addRow(tr("void_length"), length)
        form.addRow(tr("void_depth"), depth)
        form.addRow(tr("void_clearance"), clear)
        form.addRow(tr("void_side"), side)

        def fill(_i=None):
            key = preset.currentData()
            if key == "custom":
                return
            sp = void_body.PRESETS[key]
            shape.setCurrentIndex(shape.findData(sp.shape))
            dia.setValue(sp.diameter)
            length.setValue(sp.length)
            depth.setValue(sp.depth or 1.0)
            clear.setValue(sp.clearance)
            side.setCurrentIndex(side.findData(sp.side))
            sync()

        def sync(_i=None):
            length.setEnabled(shape.currentData() == "box")
            depth.setEnabled(side.currentData() != "through")
        preset.currentIndexChanged.connect(fill)
        shape.currentIndexChanged.connect(sync)
        side.currentIndexChanged.connect(sync)
        fill()
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(tr("void_add"))
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        spec = void_body.VoidSpec(shape.currentData(), dia.value(), length.value(), depth.value(), clear.value(),
                                  side.currentData())
        self.add_void_body(spec, target, preset.currentText())

    def add_void_body(self, spec, target=None, label: str = ""):
        from .. import void_body
        self._push_undo()
        cfg = self.settings.config()
        if target is not None:
            bounds = target.world_bounds()
        else:
            cx, cy = self._plate_center(cfg)
            bounds = ((cx, cy, 0.0), (cx, cy, spec.depth))
        height = float(bounds[1][2] - bounds[0][2])
        cutter = SceneObject.from_mesh(void_body.body(spec, height))
        cutter.name = (tr("void_name") + " · " + label).strip(" ·") if label else tr("void_name")
        void_body.place(cutter, bounds, spec)
        self.objects.append(cutter)
        self._refresh_objects(select=cutter.uid)
        self.status.setText(tr("void_added"))
        return cutter

    def duplicate_selected(self):
        group = self.selected_objects()
        if group:
            self._push_undo()
            dups = [o.duplicate() for o in group]
            self.objects += dups
            cfg = self.settings.config()
            self._arrange(cfg)
            self._refresh_objects(select=[d.uid for d in dups])

    def _release_old_plate(self):
        """A plate that is gone: its ray casters, support structures and slices are let go, and the memory
        freed is handed back to the system (a cleared plate still showed ~1.9 GB in Task Manager, ~1.0 GB of
        it nothing held). Not while a slice or a support build still uses them."""
        from .. import memory
        self._fix_result = None
        old = self._running_tasks()
        pre = self.__dict__.get("_pre_task")
        if pre in old:
            pre.cancel()                             # sliced ahead for a plate that is gone
        if not old:
            memory.forget_plate_caches()
            self._later(300, memory.give_back)
        # ... and once more when the work still running for that plate has ended: it was skipped then, and a
        # pre-slice ending after New project filled the caches again (~0.5 GB stayed, lab 22.12)
        self._later(1500, lambda: self._release_rest(old, pre))

    def _running_tasks(self) -> list:
        """The slice, pre-slice, support builds and checks running now."""
        out = []
        for name in ("task", "_pre_task", "_sup_task", "_auto_island_task", "_thin_task", "_colmap_task", "_close_task"):
            t = self.__dict__.get(name)
            try:
                if t is not None and t not in out and t.isRunning():
                    out.append(t)
            except RuntimeError:                     # Qt's side of an ended task is gone
                continue
        return out

    def _release_rest(self, old: list, pre=None):
        from .. import memory, parallel
        running = self._running_tasks()
        if any(t in running for t in old):
            self._later(300, lambda: self._release_rest(old, pre))
            return
        # the next plate already being worked on, or sliced ahead: its work is in the caches now, they stay
        if old and not running and self.__dict__.get("_pre_task") in (None, pre) and self.result is None:
            memory.forget_plate_caches()
        memory.give_back()
        if not running:
            parallel.trim_workers()
        log = self.__dict__.get("_stall_log")
        if log is not None and not self.objects and not running:      # an empty plate: what still stays, noted
            from .perflog import memory_mb
            memory.note_kept(os.path.dirname(log.path), mem_mb=memory_mb(), undo=len(self._undo),
                             plates=self.plate_count())

    def _trim_workers_when_idle(self):
        """A while after a slice: the worker processes give back what they kept of it."""
        from .. import parallel
        if self._running_tasks():
            self._worker_trim_timer.start()
        else:
            parallel.trim_workers()

    # ================================================================ plates (Benny 14.12)
    # The window holds several plates; the one shown is self.objects (with its slice, undo and redo), the others
    # wait in self._plates. A part's supports and outlines stay cached while it waits on another plate.
    def _book(self) -> list:
        book = self.__dict__.get("_plates")
        if book is None:
            book = self.__dict__["_plates"] = [{}]
            self._plate_i = 0
        return book

    def plate_count(self) -> int:
        return len(self._book())

    def plate_index(self) -> int:
        self._book()
        return self._plate_i

    def _other_plate_objects(self) -> list:
        book = self.__dict__.get("_plates") or []
        i = self.__dict__.get("_plate_i", 0)
        return [o for k, st in enumerate(book) if k != i for o in (st.get("objects") or [])]

    def _stash_plate(self):
        self._book()[self._plate_i] = {
            "objects": list(self.objects), "result": self.result, "result_cfg": self.result_cfg,
            "undo": list(self._undo), "redo": list(self._redo), "last": self.__dict__.get("_last_result"),
            "settings": self.settings.state()}

    def plate_settings(self, k: int) -> dict:
        """The printer, material, quality and settings of plate ``k`` (the one shown: as they are now). A plate
        never given its own has those of the plate before it (Benny 15.12: a new plate opens with the printer of
        the plate before it; only a change made on it by hand is its own)."""
        book = self._book()
        k = min(int(k), len(book) - 1)
        while k >= 0:
            if k == self._plate_i:
                return self.settings.state()
            s = book[k].get("settings")
            if s:
                return s
            k -= 1
        return self.settings.state()

    def plate_config(self, k: int):
        """The settings plate ``k`` prints with (its own printer)."""
        if k == self.plate_index():
            return self.settings.config()
        return self.settings.config_for(self.plate_settings(k))

    def _same_printer(self, k: int) -> bool:
        return (self.plate_settings(k).get("printer") or "") == (self.settings.printer_id or "")

    def _load_plate_settings(self, state: dict):
        """The plate just shown brings its own printer, material and settings back; its models stand where they
        stood on it (no move to the new plate's middle, no new layout) and its slice holds."""
        from .. import scene
        self.settings.load_state(state)
        self._settings_timer.stop()
        self._plate = scene.plate_rect(self.settings.config())
        self._on_settings_changed()

    def plate_objects(self, k: int) -> list:
        """The parts on plate ``k`` (the one shown: as they are now)."""
        if k == self.plate_index():
            return list(self.objects)
        return list(self._book()[k].get("objects") or [])

    def _plates_handover(self):
        if self.plate_count() < 2:
            return None
        self._stash_plate()
        return [dict(st) for st in self._book()], self._plate_i

    def switch_plate(self, k: int) -> bool:
        """Show plate ``k``: the plate shown waits as it is (its slice, undo and supports kept)."""
        book = self._book()
        if not (0 <= k < len(book)) or k == self._plate_i:
            return False
        if self.task is not None and self.task.isRunning() and self.task is not self.__dict__.get("_pre_task"):
            self.status.setText(tr("plates_busy"))
            return False
        if self.preview_btn.isChecked():
            self.set_mode("prepare")
        self._stash_plate()
        self._drop_sent_slices(leaving=self._plate_i)
        st = book[k]
        for o in self.objects:
            self.viewer.remove_object(o.uid)
        left = self.objects
        self.objects = list(st.get("objects") or [])
        self._drop_view_caches(left)
        self.result, self.result_cfg = st.get("result"), st.get("result_cfg")
        self._undo, self._redo = list(st.get("undo") or []), list(st.get("redo") or [])
        if st.get("last") is not None:
            self.__dict__["_last_result"] = st["last"]
        else:
            self.__dict__.pop("_last_result", None)
        want = self.plate_settings(k) if not st.get("settings") else st["settings"]
        self._plate_i = k
        self._keep_result = True                    # coming back to a sliced plate: its slice holds
        try:
            if want and want != self.settings.state():
                self._load_plate_settings(want)     # its own printer (or the printer of the plate before it)
            self._refresh_objects(select=None)
        finally:
            self._keep_result = False
        self._show_plate_slice()
        self._update_export()
        self._plates_changed(now=True)
        if self.result is None and st.get("slice_sent"):
            self.status.setText(tr("plates_sent_slice"))
        return True

    def _drop_sent_slices(self, leaving: int | None = None):
        """A plate that was sent and is not shown: its slice goes (about 0.33 GB on an XL; the program passed 6 GB on
        28.12 with four sent plates; Benny OKd). Its models and supports stay; Slice makes it again."""
        for k, st in enumerate(self._book()):
            if k == self._plate_i and k != leaving:
                continue
            for key in ("result", "last"):
                r = st.get(key)
                if r is not None and r[0] == "sla" and r[1].__dict__.get("_sent"):
                    st["slice_sent"] = st.get("slice_sent") or key == "result"
                    st[key] = None

    VIEW_CACHES = ("_pick_cache", "_pick_queued", "_tris", "_normals")   # areas kept (small; read on every show)

    def _drop_view_caches(self, objs):
        """What the models of the plate just left (``objs``) keep only to be shown and picked in the view (the
        picking tables and the triangle copies, ~500 MB for a full XL plate) goes; it is made again in the
        background when the plate is shown. The program grew to 7 GB over a morning of five plates (15.12)."""
        shown = {id(o.mesh) for o in self.objects}             # the plate shown now
        sup = self.__dict__.get("_support_cache") or {}
        for o in objs:
            meshes = [o.mesh]
            entry = sup.get(o.uid)
            if entry is not None and isinstance(entry[1], Mesh):
                meshes.append(entry[1])              # its support structure, kept so it is not built again
            for m in meshes:
                if id(m) in shown:                   # a copy of it stays in the view
                    continue
                for k in self.VIEW_CACHES:
                    m.__dict__.pop(k, None)

    def _show_plate_slice(self):
        """The plate just shown with its own slice, or with none: the slice of the plate left (its models and
        supports in the view, its time, resin and notes) stayed drawn over every other plate (Benny 15.12)."""
        if self.result is not None:
            try:
                warnings, _n = self._show_result(self.result)
                self.warn_box.hide()
                self.cup_fix_btn.hide()
                if warnings:
                    self._show_warnings(warnings, self.result)
                return
            except Exception:
                self.result = None
        self.viewer.set_toolpaths(None, 0.4)
        self.viewer.set_extra_meshes([])
        for tile in (self.stat_time, self.stat_material, self.stat_weight, self.stat_cost):
            tile.set("—")
        self.warn_label.hide()
        self.warn_box.hide()
        self.cup_fix_btn.hide()
        self._islands = {}
        self.island_btn.hide()
        self.island_fix_btn.hide()

    def add_plate(self, show: bool = True, settings: dict | None = None) -> int:
        """A new empty plate at the end (shown when ``show``); its index. It has the printer and settings of the
        plate before it (or ``settings``)."""
        book = self._book()
        book.append({"settings": dict(settings or self.plate_settings(len(book) - 1))})
        if show:
            self.switch_plate(len(book) - 1)
        else:
            self._plates_changed(now=True)
        return len(book) - 1

    def delete_plate(self, k: int, ask: bool = True) -> bool:
        """Delete plate ``k`` with what is on it (asked first when it has models); the plate before it is shown
        (the next one when it was the first). Its slice and caches are let go. Not undone with Ctrl+Z."""
        book = self._book()
        if len(book) < 2 or not (0 <= k < len(book)):
            return False
        if self.task is not None and self.task.isRunning() and self.task is not self.__dict__.get("_pre_task"):
            self.status.setText(tr("plates_busy"))
            return False
        n = len([o for o in self.plate_objects(k) if o.role != "cutter"])
        if ask and n and QMessageBox.question(self, tr("plates_delete"), tr("plates_delete_ask").format(k + 1, n)) \
                != QMessageBox.Yes:
            return False
        here = self.plate_index()
        if k == here:
            self.switch_plate(k - 1 if k > 0 else 1)
            here = self.plate_index()
        gone = book.pop(k)
        gone.clear()
        if here > k:
            self._plate_i = here - 1
        self._release_old_plate()
        self._plates_changed(now=True)
        self.status.setText(tr("plates_deleted").format(k + 1))
        if self.__dict__.get("_zoe_case"):
            self.write_zoe_plans(later=True)
        return True

    def _plate_fit(self, k: int | None = None):
        """(plate, layout options) by the iron rule: the user's gap (crowns / bridges 4 mm), the raft 0.5 mm
        from the plate's edge - as for jobs from ZOE. Of plate ``k`` (its own printer), else of the plate shown."""
        from .. import layout, zoe
        from ..scene import plate_area
        cfg = self.settings.config() if k is None else self.plate_config(k)
        opts = self._layout_defaults()
        options = layout.LayoutOptions(**{k: opts[k] for k in ("strategy", "spacing", "rotation", "anchor", "sort")},
                                       margin=zoe.EDGE_GAP)
        return plate_area(cfg), zoe.raft_on_plate(options, cfg)

    def fill_move_menu(self, menu, objs=None):
        """"Move to plate": every plate (this one greyed), and a new plate."""
        menu.clear()
        here = self.plate_index()
        for k in range(self.plate_count()):
            a = menu.addAction(tr("plates_n_short").format(k + 1) + (f"  ({tr('plates_here')})" if k == here else ""),
                               lambda k=k: self.move_to_plate(objs or self.selected_objects(), k))
            a.setEnabled(k != here)
        menu.addSeparator()
        menu.addAction(theme.icon("plus"), tr("plates_new"),
                       lambda: self.move_to_plate(objs or self.selected_objects(), self.plate_count()))
        return menu

    def outside_to_next_plate(self):
        cfg = self.settings.config()
        off = [o for o in out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg.get("max_z", 1e9),
                                        rect=plate_rect(cfg), region=plate_region(cfg)) if o.role != "cutter"]
        return self.move_to_plate(off, self.plate_index() + 1, spill=True)

    def move_to_plate(self, objs, k: int, spill: bool = False) -> dict:
        """Parts of the plate shown go to plate ``k`` (the plate count = a new plate), laid out there by the
        iron rule around what is on it (that stays where it is). The plate the user chose gets them all: what
        does not fit waits beside that plate and the user makes room by hand; with ``spill`` (the "outside to
        the next plate" link) it goes on to the plates after it instead. {plate index: [parts]}. The move between plates is not undone with Ctrl+Z (both plates' history
        starts again)."""
        from .. import layout
        here = self.plate_index()
        objs = [o for o in objs if o in self.objects and o.role != "cutter"]
        if not objs or k == here or k < 0:
            return {}
        if self.task is not None and self.task.isRunning() and self.task is not self.__dict__.get("_pre_task"):
            self.status.setText(tr("plates_busy"))
            return {}
        if self.preview_btn.isChecked():
            self.set_mode("prepare")
        plate, options = self._plate_fit()
        for o in objs:
            self.viewer.remove_object(o.uid)
        self.objects = [o for o in self.objects if o not in objs]
        self._undo, self._redo = [], []
        self._invalidate()
        self._stash_plate()

        last = self.plate_count() - 1             # a new plate: the printer of the plate before it
        fits = {kk: self._plate_fit(kk) for kk in range(last + 1)}     # here, not in the background thread

        def place():
            out, left, kk = {}, list(objs), k
            while left:
                if kk == here:
                    kk += 1
                    continue
                base = [o for o in (self.plate_objects(kk) if kk < self.plate_count() else []) if o.role != "cutter"]
                held = [(o, o.locked) for o in base]
                for o, _ in held:
                    o.locked = True                  # what is on that plate stays where it is
                plate, options = fits.get(kk, fits[last])   # that plate's own printer
                try:
                    failed = layout.auto_layout(base + left, plate, options)
                finally:
                    for o, was in held:
                        o.locked = was
                if failed and not spill:              # the user's choice: beside that plate, clear of what waits there
                    layout.park_outside(failed, layout._split_plate(plate, options.margin)[0],
                                        options.spacing, after=base)
                    failed = []
                placed = [o for o in left if o not in failed]
                if not placed and not base:          # too big even alone: on a plate of its own all the same
                    placed, failed = left[:1], left[1:]
                if placed:
                    out[kk] = placed
                left, kk = [o for o in left if o not in placed], kk + 1
            return out

        out = self._in_background(place) or {}
        book = self._book()
        for kk in sorted(out):
            while kk >= len(book):
                book.append({"settings": dict(self.plate_settings(len(book) - 1))})
            st = book[kk]
            st["objects"] = list(st.get("objects") or []) + out[kk]
            st["result"], st["undo"], st["redo"], st["last"] = None, [], [], None
            st.pop("slice_sent", None)
        self._refresh_objects(select=None)
        self._plates_changed(now=True)
        known = self.__dict__.get("_zoe_case") or {}
        if any(o.uid in known for v in out.values() for o in v):
            self.write_zoe_plans(later=True)                       # ZOE sees the case on its new plate
        self.status.setText(" · ".join(tr("plates_moved").format(len(v), kk + 1) for kk, v in sorted(out.items())))
        return out

    def write_zoe_plans(self, later: bool = False) -> list:
        """The main window's plates as the day's plan for ZOE (``plans\\<COMPUTER>.json``, as the day's board
        writes it): for each Design Finish day of the cases on them, every plate holding one of that day's cases,
        named by its plate here ("2/3"), with the case whole or which of its files. A plate whose cases were all
        sent or exported is "sent". The days written. ``later``: the server is read and written on a thread, the
        window does not wait for it (up to 8 s on a slow moment, 27.12), and the answer is []."""
        import datetime as _dtm
        import types
        from .. import profiles, zoe
        from .zoe_dialog import roots
        cases = self.__dict__.get("_zoe_case") or {}
        days = self.__dict__.get("_zoe_day") or {}
        n = self.plate_count()
        by_day: dict = {}
        for k in range(n):
            for o in self.plate_objects(k):
                if o.uid in cases and o.uid in days:
                    by_day.setdefault(days[o.uid], {}).setdefault(k, {}).setdefault(cases[o.uid][0], []).append(o)
        if not by_day:
            return []
        root = roots(self.store)[1]
        printers, materials = profiles.load("printers"), profiles.load("materials")
        printer = str(self.settings.printer_id or "")
        name = (profiles.load("printers").get(printer, {}) or {}).get("name", "")
        material = (profiles.load("materials").get(self.settings.material_id or "", {}) or {}).get("name", "")
        first = self.__dict__.setdefault("_zoe_planned_at", {})       # when a case first came onto a plate here
        now = _dtm.datetime.now().strftime("%H:%M")
        days_out = []
        for day, plates in sorted(by_day.items(), key=lambda kv: str(kv[0])):
            everywhere = {}                                   # case -> how many of its parts are on any plate
            for k in plates:
                for case, objs in plates[k].items():
                    everywhere[case] = everywhere.get(case, 0) + len(objs)
            out = []
            for k in sorted(plates):
                entries = []
                for case, objs in plates[k].items():
                    whole = everywhere[case] == len(objs) and case not in self.__dict__.get("_zoe_some", ())
                    items = [(types.SimpleNamespace(zoe_path=self._model_path.get(o.uid, "")), "") for o in objs]
                    entries.append((case, "all" if whole else "some", items))
                at = min(first.setdefault(c, now) for c in plates[k])
                own = self.plate_settings(k)                  # each plate its own printer (Benny 15.12)
                pid = str(own.get("printer") or "")
                out.append({"label": f"{k + 1}/{n}", "entries": entries, "loaded": at, "cases": list(plates[k]),
                            "printer": pid, "printer_name": (printers.get(pid, {}) or {}).get("name", ""),
                            "material": (materials.get(own.get("material") or "", {}) or {}).get("name", "")})
            days_out.append((day, out))

        def write():
            written = []
            for day, out in days_out:
                status = zoe.read_status(root, day)
                for p in out:
                    p["locked"] = all((status.get(c) or {}).get("status") in zoe.DONE_STATUSES for c in p["cases"])
                if zoe.write_plan(root, day, out, printer, name, material):
                    written.append(day)
            return written
        if later:
            zoe.write_later("plan", write)
            return []
        return write()

    def _plates_later(self):
        t = self.__dict__.get("_plates_timer")
        if t is None:
            from .plates_panel import debounce
            t = self.__dict__["_plates_timer"] = debounce(self, 350, self._plates_changed)
        t.start()

    def _move_btn_update(self):
        if hasattr(self, "plates_card"):
            n = len([o for o in self.selected_objects() if o.role != "cutter"])
            self.plates_card.move_btn.setText(tr("plates_move_n").format(n))
            self.plates_card.move_btn.setVisible(n > 0)

    def _badge_update(self):
        try:
            pname = (profiles.load("printers").get(self.settings.printer_id or "", {}) or {}).get("name", "")
        except Exception:
            pname = ""
        try:
            mname = (profiles.load("materials").get(self.settings.material_id or "", {}) or {}).get("name", "")
        except Exception:
            mname = ""
        n, i = self.plate_count(), self.plate_index()
        self.plate_badge.set_plate(i + 1, n, pname, mname)
        self.plate_numbers.show_state(i, n)
        self._badge_box.setContentsMargins(0, 0, 0, self.plate_numbers.height() if n > 1 else 34)

    def _plates_changed(self, now: bool = False):
        if not hasattr(self, "plates_card"):
            return
        self._move_btn_update()
        self._badge_update()
        if self.plate_count() > 1:
            self._ahead_soon()
        n, i = self.plate_count(), self.plate_index()
        png = None
        try:
            from .plates_panel import plate_thumb
            png = plate_thumb(self.objects, self.settings.config(), 280,
                              colour_of=lambda o: self._zoe_case_colour(o) or None)
        except Exception:
            pass
        self.plates_card.show_state(i, n, png)

    def new_project(self):
        """File > New project (Ctrl+N): an empty plate - every model goes; the printer, the material and the
        settings stay. One Ctrl+Z brings the whole plate back, and further ones the steps made on it; the
        projects before it are let go (their models added up all day, ~200 MB after four, lab 22.12)."""
        # a fresh project returns to full speed: the safe (fewer-cores) mode is only a temporary net after a crash
        if getattr(self, "safe_mode_act", None) is not None and not self.safe_mode_act.isChecked():
            self.safe_mode_act.setChecked(True)
        others = self._other_plate_objects()
        if others and QMessageBox.question(self, tr("new_project"), tr("plates_new_project").format(
                self.plate_count())) != QMessageBox.Yes:
            return
        if self.plate_count() > 1:                     # one plate again: the others go with the project
            for o in others:
                self.viewer.remove_object(o.uid)
            self.__dict__["_plates"] = [{}]
            self._plate_i = 0
            self._plates_changed(now=True)
        if not self.objects:
            self.status.setText(tr("new_project_empty"))
            return
        self._push_undo()
        ends = [i for i, snap in enumerate(self._undo[:-1]) if isinstance(snap, _ProjectEnd)]
        if ends:
            del self._undo[:ends[-1] + 1]
        self._undo[-1] = _ProjectEnd(self._undo[-1])
        if self.preview_btn.isChecked():
            self.set_mode("prepare")
        for o in list(self.objects):
            self.viewer.remove_object(o.uid)
        self.objects = []
        self._sup_pending.clear()                      # no support builds for parts that are gone
        self._invalidate()
        self.__dict__.pop("_last_result", None)        # nothing of the old plate can be exported any more
        self._refresh_objects(select=None)
        self._restore_last_raft()
        self._new_model_raft = ""                      # the empty plate is on the last raft now
        self._release_old_plate()
        self.status.setText(tr("new_project_done"))

    def delete_selected(self):
        group = self.selected_objects()
        if group:
            self._push_undo()
            for obj in group:
                self.objects.remove(obj)
                self.viewer.remove_object(obj.uid)
            self._refresh_objects(select=self.objects[-1].uid if self.objects else None)

    def _arrange(self, cfg) -> bool:
        """Auto layout of every part with the learned options (used after adding parts). True if all fit."""
        from .. import layout
        opts = self._layout_defaults()
        options = self._raft_on_plate(layout.LayoutOptions(**{k: opts[k] for k in ("strategy", "spacing", "margin",
                                                                                     "rotation", "anchor", "sort")}), cfg)
        self._mark_raft_tabs()
        return not self._layout_off_thread(lambda objs, sel: layout.auto_layout(objs, plate_area(cfg), options))

    @staticmethod
    def _raft_on_plate(options, cfg):
        """The iron rule (Benny 14.12, again 20.12): what is printed - the raft - stays the margin from the
        plate's edge. Arrange kept the MODEL 0.5 mm from it and its 2 mm raft went past the edge (a plate of
        17.12 printed cut there); the edge margin now grows by the raft's own width, as for jobs from ZOE.
        The gap between parts stays the user's."""
        from .. import zoe
        return zoe.raft_on_plate(options, cfg)

    @staticmethod
    def _net_of_raft(stats, key, cfg):
        """A layout's distance to the plate's edge as learned: without the raft's reach, which Arrange adds
        itself (``_raft_on_plate``) - learned with it, the margin grew by the raft at every Arrange."""
        if not stats or stats.get(key) is None:
            return stats
        from .. import zoe
        return dict(stats, **{key: max(0.0, float(stats[key]) - zoe.raft_allowance(cfg)[0])})

    def _layout_off_thread(self, run):
        """``run(parts, selected)`` - a layout - on copies of the parts, on a background thread, then their new
        places and turns are put on the parts: on the window's thread a full plate froze it ~3 s at every
        Arrange, duplicate and load. Copies, so nothing the window draws or checks meanwhile moves halfway.
        Returns what ``run`` returned, with copies in it changed back to the parts."""
        self._settings_now()
        from .. import layout
        parts = list(self.objects)
        selected = {id(o) for o in self.selected_objects()}
        twins = []
        for o in parts:
            c = o.duplicate()
            c.locked = o.locked
            c.__dict__["raft_tab"] = o.__dict__.get("raft_tab", False)
            layout.share_built_raft(o, c)
            twins.append(c)
        back = {id(c): o for c, o in zip(twins, parts)}
        sel = [c for c, o in zip(twins, parts) if id(o) in selected]
        result = self._in_background(lambda: run(twins, sel))
        for c, o in zip(twins, parts):
            if (c.x, c.y) != (o.x, o.y) or not np.array_equal(c.rotation, o.rotation) or \
                    not np.array_equal(c.base_rotation, o.base_rotation):
                o.x, o.y = c.x, c.y
                o.rotation, o.base_rotation = c.rotation.copy(), c.base_rotation.copy()
        if isinstance(result, list):
            return [back.get(id(c), c) for c in result]
        return result

    def _mark_raft_tabs(self):
        """Tell the layout which parts get a "raft & label" crescent tab, so it keeps neighbours clear of it."""
        cfg = self.settings.config()
        on = cfg["technology"] == "sla" and cfg["support_enable"]
        for o in self.objects:
            o.__dict__["raft_tab"] = bool(on and not o.direct and o.role != "cutter"
                                          and o.config(cfg)["sla_raft_type"] == "raft_label")
        self._mark_built_rafts(cfg)

    def _mark_built_rafts(self, cfg):
        """Tell the layout how far each part's own raft reaches, from the supports already built for it (they
        turn with the part); a part without supports yet gets the layout's estimate."""
        from shapely.geometry import MultiPoint

        from .. import layout
        on = (cfg["technology"] == "sla" and cfg["support_enable"] and cfg["sla_raft_type"] == "solid_lite")
        for o in self.objects:
            shape = None
            hit = self._support_cache.get(o.uid) if on and o.role != "cutter" and not o.direct \
                and o.support_points is not None and len(o.support_points) else None
            if hit is not None and hit[1] is not None and hit[0] == self._support_key(o, cfg):
                v = np.asarray(hit[1].transform(self._display_matrix(o)).vertices)
                v = v[v[:, 2] <= float(cfg["sla_raft_thickness"]) + 0.01]
                if len(v) > 2:
                    shape = MultiPoint(v[:, :2]).convex_hull
            layout.keep_built_raft(o, shape)

    def learn_layout_now(self):
        """Assistant › Learn layout: take the arrangement now on the plate as the user's own layout."""
        from .. import layout
        parts = [o for o in self.objects if o.role != "cutter"]
        if len(parts) < 2:
            self.status.setText(tr("learn_layout_need"))
            return
        cfg = self.settings.config()
        if out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=plate_rect(cfg), region=plate_region(cfg)):
            self.status.setText(tr("learn_layout_outside"))
            return
        tpl = layout.capture_template(parts, plate_area(cfg))
        if tpl is None:
            self.status.setText(tr("learn_layout_touching"))
            return
        tpl = self._net_of_raft(tpl, "margin", cfg)
        if not self.assistant.teach_layout(tpl):
            self.status.setText(tr("learn_layout_off"))
            return
        self.status.setText(tr("learn_layout_done").format(tpl["count"], tpl["spacing"]))
        self.assistant_panel.set_learning(self.assistant.enabled, self.assistant.summary())
        self.assistant_panel.set_support_rules(self.assistant.support_zone_rows())

    def arrange_objects(self):
        """Quick auto layout (A) with the options learned from earlier layouts."""
        self.auto_layout(dialog=False)

    def _arrange_added(self, added):
        """Models added to a plate that already has some: into the room that is left, by the same gaps, and those there
        stay where they are. When there is not enough of it they move too, to make room, but never off the plate (Benny
        27.12; a locked one does not move). What finds no room waits beside the plate, for ``_spill_added``. An empty
        plate is laid out as with Arrange."""
        from .. import layout
        new = {o.uid for o in added}
        if not any(o.uid not in new and o.role != "cutter" for o in self.objects):
            self.arrange_objects()
            return
        opts = self._layout_defaults()
        cfg = self.settings.config()
        plate = plate_area(cfg)
        options = self._raft_on_plate(layout.LayoutOptions(**{k: opts[k] for k in ("strategy", "spacing", "margin",
                                                                                     "rotation", "anchor", "sort")}), cfg)
        self._mark_raft_tabs()
        fresh = [o.uid in new for o in self.objects]      # the layout runs on copies, in the same order

        def place(objs, _sel):
            return layout.add_making_room(objs, [o for o, is_new in zip(objs, fresh) if is_new], plate, options)

        self._push_undo()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            failed = self._layout_off_thread(place)
        finally:
            QApplication.restoreOverrideCursor()
        self._layout_pending = True
        self._refresh_objects(select=[o.uid for o in self.selected_objects()] or None)
        self.status.setText(tr("layout_failed").format(len(failed)) if failed else tr("layout_added").format(len(added)))

    def _fill_plate_quick(self):
        if not self.selected():
            self.status.setText(tr("select_first"))
            return
        from .. import layout
        opts = self._layout_defaults()
        self._push_undo()
        options = self._raft_on_plate(layout.LayoutOptions(**{k: opts[k] for k in ("strategy", "spacing", "margin",
                                                                                     "rotation", "anchor", "sort")}),
                                      self.settings.config())
        self._mark_raft_tabs()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            added = layout.fill_plate(self.objects, self.selected(), plate_area(self.settings.config()), options)
        finally:
            QApplication.restoreOverrideCursor()
        self.objects += added
        self._refresh_objects(select=self.selected().uid)
        self.status.setText(tr("fill_done").format(len(added)))

    def _layout_defaults(self) -> dict:
        """Options for Auto layout and Quick layout: what was used last time (remembered between sessions),
        on top of what the assistant learned."""
        cfg = self.settings.config()
        base = {"strategy": "contour", "spacing": cfg["arrange_spacing"], "margin": cfg["arrange_margin"],
                "rotation": "free", "anchor": "center", "sort": "area"}
        self._migrate_layout_defaults()
        out = self.assistant.learned_layout(base)
        try:
            last = json.loads(self.store.value("layout_options", "{}"))
        except (TypeError, ValueError):
            last = {}
        last = last if isinstance(last, dict) else {}
        if self.store.value("layout_defaults_v3", "") != "1":
            # once: the window stored every option, chosen or not; a value equal to the plain default was not
            # a choice - left out, so the layouts learned from the user's own arrangements apply again
            last = {k: v for k, v in last.items() if not (k in base and v == base[k])}
            self.store.setValue("layout_options", json.dumps(last))
            self.store.setValue("layout_defaults_v3", "1")
        for k in base:
            if k in last:
                out[k] = last[k]
        # a gap or border set by hand in the settings is the user's: it wins over the learned and remembered
        # ones (4 mm typed and applied, and Arrange still laid the parts 1.3 mm apart from a taught layout)
        for key, opt in (("arrange_spacing", "spacing"), ("arrange_margin", "margin")):
            if key in self.settings.overrides:
                out[opt] = cfg[key]
        return out

    def _migrate_layout_defaults(self):
        """Once: the old defaults (6 mm gap, no turning) stored from earlier layouts are dropped, so the new
        defaults apply (2 mm, turning about Z) unless the user picks other values again."""
        if self.store.value("layout_defaults_v2", "") == "1":
            return
        try:
            last = json.loads(self.store.value("layout_options", "{}"))
        except (TypeError, ValueError):
            last = {}
        if isinstance(last, dict):
            if last.get("spacing") == 6.0:
                last.pop("spacing")
            if last.get("rotation") == "none":
                last.pop("rotation")
            self.store.setValue("layout_options", json.dumps(last))
        lay = self.assistant.data.get("layout", {}).get("choices", {})
        if "spacing_values" in lay:
            lay["spacing_values"] = [v for v in lay["spacing_values"] if v != 6.0]
        if "rotation" in lay:
            lay["rotation"].pop("none", None)
        self.assistant.save()
        self.store.setValue("layout_defaults_v2", "1")

    def auto_layout(self, scope: str | None = None, dialog: bool = True):
        """Auto layout with PreForm / CHITUBOX / Composer style options; the assistant learns the choices."""
        from .. import layout
        if not self.objects:
            return
        opts = self._layout_defaults()
        shown = dict(opts)                     # what the layout window opened with
        opts["scope"] = scope or ("selected" if len(self.selected_objects()) > 1 and dialog else "all")
        fill = False
        if dialog:
            got = self._layout_dialog(opts)
            if got is None:
                return
            opts, fill = got
        learned = opts.pop("learned", False)
        self._push_undo()
        cfg = self.settings.config()
        plate = plate_area(cfg)
        options = self._raft_on_plate(layout.LayoutOptions(**{k: opts[k] for k in ("strategy", "spacing", "margin",
                                                                                     "rotation", "scope", "anchor",
                                                                                     "sort")}), cfg)
        self._mark_raft_tabs()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            if fill and self.selected():
                added = layout.fill_plate(self.objects, self.selected(), plate, options)
                self.objects += added
                failed = []
                self.status.setText(tr("fill_done").format(len(added)))
            elif options.scope == "all" and self._layout_off_thread(
                    lambda objs, sel: layout.apply_template(objs, plate, self.assistant.taught_layout())):
                failed = []                     # the user's own taught layout
                learned = "taught"
            else:
                failed = self._layout_off_thread(lambda objs, sel: layout.auto_layout(objs, plate, options, sel))
        finally:
            QApplication.restoreOverrideCursor()
        if dialog:
            self.assistant.record_layout_choice(opts)
            # only what the user changed in the window is kept as their choice: every option was stored, so
            # one use of the window and the layouts learned from their own arrangements never applied again
            try:
                last = json.loads(self.store.value("layout_options", "{}"))
            except (TypeError, ValueError):
                last = {}
            last = last if isinstance(last, dict) else {}
            for k in ("strategy", "spacing", "margin", "rotation", "anchor", "sort"):
                if opts.get(k) != shown.get(k):
                    last[k] = opts[k]
            self.store.setValue("layout_options", json.dumps(last))
        self._layout_pending = True            # the final arrangement at slicing time is a lesson
        self._refresh_objects(select=[o.uid for o in self.selected_objects()] or None)
        if failed:
            self.status.setText(tr("layout_failed").format(len(failed)))
        elif not fill:
            self.status.setText(tr("layout_done_taught") if learned == "taught" else
                                tr("layout_done_learned") if learned else tr("layout_done"))

    def _layout_dialog(self, opts: dict):
        from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QFormLayout
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("auto_layout"))
        form = QFormLayout(dlg)

        def combo(items, current):
            c = QComboBox()
            for value, key in items:
                c.addItem(tr(key), value)
            c.setCurrentIndex(max(0, c.findData(current)))
            return c
        strategy = combo((("contour", "lay_contour"), ("box", "lay_box"), ("grid", "lay_grid")), opts["strategy"])
        rotation = combo((("none", "lay_rot_none"), ("90", "lay_rot_90"), ("free", "lay_rot_free")), opts["rotation"])
        scope = combo((("all", "lay_all"), ("selected", "lay_selected"), ("outside", "lay_outside")), opts["scope"])
        anchor = combo((("center", "lay_center"), ("front_left", "lay_front_left"), ("front_right", "lay_front_right"),
                        ("back_left", "lay_back_left"), ("back_right", "lay_back_right")), opts["anchor"])
        sort = combo((("area", "lay_sort_area"), ("height", "lay_sort_height"), ("name", "lay_sort_name"),
                      ("none", "lay_sort_none")), opts["sort"])
        spacing = _spin(0, 50, 0.5, 1, " mm", 110)
        spacing.setValue(opts["spacing"])
        margin = _spin(0, 30, 0.5, 1, " mm", 110)
        margin.setValue(opts["margin"])
        fill = QCheckBox(tr("lay_fill"))
        fill.setToolTip(tr("lay_fill_tip"))
        fill.setEnabled(len(self.selected_objects()) == 1)
        for label, w in (("lay_strategy", strategy), ("lay_spacing", spacing), ("lay_margin", margin),
                         ("lay_rotation", rotation), ("lay_scope", scope), ("lay_anchor", anchor), ("lay_sort", sort)):
            form.addRow(tr(label), w)
        form.addRow(fill)
        if opts.get("learned"):
            note = QLabel(tr("lay_learned_note"))
            note.setObjectName("Faint")
            note.setWordWrap(True)
            form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return None
        out = {"strategy": strategy.currentData(), "spacing": spacing.value(), "margin": margin.value(),
               "rotation": rotation.currentData(), "scope": scope.currentData(), "anchor": anchor.currentData(),
               "sort": sort.currentData(), "learned": opts.get("learned", False)}
        return out, fill.isChecked()

    def lay_flat(self):
        group = self.selected_objects()
        if group:
            self._push_undo()
            for obj in group:
                obj.lay_flat()
                self._drop_supports(obj)
            self._check_burrs(group)
            self._objects_changed()

    def _check_burrs(self, objs):
        """Parts just put on a flat side, or set to print straight on the plate: does a small burr hold one up? Then
        its flat side hangs in the air and the first layers are nearly empty (Benny 27.12). Offered, never done alone."""
        from .. import mesh_tools
        for o in objs:
            self._burrs.pop(o.uid, None)
            if o.role == "cutter" or o.z > 1e-6:
                continue
            try:
                height = mesh_tools.bottom_burr(o.mesh.transform(o.matrix()))
            except Exception:
                continue
            if height:
                self._burrs[o.uid] = (o.mesh, o.matrix()[:3, :3].copy(), height)

    def _show_formlabs_note(self):
        """On a Form 4B / 4BL PreForm makes the lab's raft and supports as the plate is sent, so those drawn here
        are not the ones that are printed: said over the plate, unless UniSlicer's own were chosen to be sent."""
        name = {"formlabs_form4b": "Form 4B", "formlabs_form4bl": "Form 4BL"}.get(self.settings.printer_id or "")
        show = (name is not None and not self.__dict__.get("_fl_note_off")
                and self.viewer.mode == self.viewer.MODE_PREPARE
                and str(self.store.value("formlabs_supports_lab", "") or "lab") != "none"
                and any(o.support_points is not None and len(o.support_points) and not o.direct for o in self.objects))
        if show:
            self.fl_note_label.setText(tr("fl_note").format(name))
            self.fl_note.adjustSize()
            self.fl_note.raise_()
        self.fl_note.setVisible(show)

    def _show_burrs(self):
        """The offer over the plate - gone once the part is turned over, changed or taken away."""
        here = {o.uid: o for o in self.objects}
        for uid, (mesh, turn, _h) in list(self._burrs.items()):
            o = here.get(uid)
            # a turn about the vertical keeps the side it stands on
            if o is None or o.mesh is not mesh or not np.allclose(o.matrix()[2, :3], turn[2], atol=1e-6):
                self._burrs.pop(uid)
        if not self._burrs or self.viewer.mode != self.viewer.MODE_PREPARE:
            self.burr_wrap.hide()
            return
        most = max(h for _m, _t, h in self._burrs.values())
        self.burr_label.setText(tr("burr_one").format(most) if len(self._burrs) == 1
                                else tr("burr_many").format(len(self._burrs), most))
        self.burr_wrap.setToolTip("\n".join(here[u].name for u in self._burrs))
        self.burr_wrap.adjustSize()
        self.burr_wrap.show()
        self.burr_wrap.raise_()

    def flatten_burrs(self):
        """The button of the offer: the burrs are pressed up to the flat side, which then rests on the plate."""
        from .. import mesh_tools
        self._show_burrs()                                # only those that still stand so
        todo = [(o, self._burrs[o.uid]) for o in self.objects if o.uid in self._burrs]
        if not todo:
            return
        self._push_undo()
        for o, (_mesh, _turn, height) in todo:
            o.mesh = mesh_tools.flatten_bottom(o.mesh, o.matrix(), height)
            self._drop_supports(o)
        self._burrs.clear()
        self._objects_changed()
        self.status.setText(tr("burr_done").format(len(todo)))

    def center_selected(self):
        """Move the selection (as one group) to the middle of the plate."""
        group = self.selected_objects()
        if group:
            self._push_undo()
            cx, cy = self._plate_center(self.settings.config())
            gx, gy = np.mean([o.x for o in group]), np.mean([o.y for o in group])
            for obj in group:
                obj.x += cx - gx
                obj.y += cy - gy
            self._objects_changed()

    def reset_transform(self):
        group = self.selected_objects()
        if group:
            self._push_undo()
            for obj in group:
                obj.rotation[:] = 0
                obj.scale[:] = 1
                obj.mirror[:] = 1
                obj.base_rotation = np.eye(3)
                self._drop_supports(obj)
            self._objects_changed()

    def _is_crown(self, o, cfg, by_name: str | None = None) -> bool:
        """Is this part a crown / bridge for Auto orient (opening up, at most 60 deg; implants straight)? As
        _open_up knows it: the part's own type, the type picked in Add parts, its name, the plate's type,
        else its shape - a crown picked in Add parts with a name that said nothing went to the general scorer
        and could land opening-down, an implant bridge tilted."""
        if cfg["technology"] != "sla":
            return False
        from .. import dental_cad
        own = o.settings.get("sla_model_type")
        if own not in (None, "auto"):
            return own == "cb"
        picked = o.__dict__.get("part_kind")
        if picked is not None:
            return picked == "crown"
        t = dental_cad.model_type_of(o.name, o.mesh) if by_name is None else by_name
        if t:
            return t == "cb"
        if cfg.get("sla_model_type") == "cb":
            return True
        return dental_cad.kind_of(o.name, o.mesh) == "crown"

    def auto_orient_selected(self):
        targets = self._support_targets()
        if not targets:
            return
        self._push_undo()
        cfg = self.settings.config()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            tech = cfg["technology"]
            weights = self.assistant.orient_weights(tech)
            from .. import dental_cad
            # a die is always printed standing on its base; the general scorer (supports only) would lay it on
            # a side or flip it, so a die gets upright_rotation instead
            types = [dental_cad.model_type_of(o.name, o.mesh) if tech == "sla" else "" for o in targets]
            dies = [t == "die" for t in types]
            # a crown / bridge keeps its opening (the fitting side) facing up: the general scorer once put a
            # bridge's opening on the plate, supports inside the fitting surface
            # - known as _open_up knows it (see _is_crown)
            crowns = [self._is_crown(o, cfg, t) for t, o in zip(types, targets)]
            from .. import front_lean
            most = [float(cfg["sla_crown_lean"]) if c and front_lean.wanted(cfg, o.name) else 0.0
                    for c, o in zip(crowns, targets)]
            jobs = [(Mesh(o.mesh.vertices, o.mesh.faces, o.mesh.name), o.matrix().copy(), tech, cfg["support_angle"],
                     weights) for o in targets]
            meshes = [o.mesh for o in targets]

            def work():
                # off the window's thread (there it held the window, not even repainted, ~4 s for 10 parts);
                # the window waits without input meanwhile, as for supports. Not in the worker pool: numpy
                # already spreads each part over the cores, the pool was slower (6.3 s against 5.0 s)
                out = []
                for j, die, crown, m, back in zip(jobs, dies, crowns, meshes, most):
                    if die:
                        out.append(orient.upright_rotation(j[0], j[1]))
                    elif crown:
                        # an implant (screw-retained / Ti-base) crown or bridge, a full arch too, goes
                        # straight, teeth on the plate: tilted, its screw channels seal in the print
                        if back and front_lean.degrees(m, back):     # front teeth: straight up, then leaned back
                            up = orient.crown_rotation_job(j[0], j[1], dental_cad.opening_direction(m), *j[2:],
                                                           straight=True)
                            out.append(front_lean.lean(m, up[:3, :3] @ j[1][:3, :3], back) @ up[:3, :3])
                            continue
                        out.append(orient.crown_rotation_job(j[0], j[1], dental_cad.opening_direction(m), *j[2:],
                                                             straight=dental_cad.implant_arch(m)
                                                             or dental_cad.screw_retained(m)))
                    else:
                        out.append(orient.rotation_job(*j))
                return out

            # a long job: the checks on a timer (suggestions, collisions, outlines) wait for it - started
            # meanwhile they took the cores from it (Auto prepare 9 s -> 16 s)
            self._long(True)
            try:
                turns = self._in_background(work)
            finally:
                self._long(False)
            for o, turn in zip(targets, turns):
                o.auto_orient(tech, cfg["support_angle"], weights, rotation=turn)
                self._drop_supports(o)
            # remember the choice; if the user turns the model afterwards, that is a lesson. Its features
            # off the window's thread as well (the performance log found them holding it ~0.75 s)
            placed = [(o.mesh, o.matrix().copy()) for o in targets]
            self._long(True)
            try:
                feats = self._in_background(lambda: [orient.current_features(m.transform(x), tech, cfg["support_angle"])
                                                     for m, x in placed])
            finally:
                self._long(False)
            for o, (_m, x), f in zip(targets, placed, feats):
                o.__dict__["_auto_orient_choice"] = (tech, x.tobytes(), f)
        finally:
            QApplication.restoreOverrideCursor()
        self._objects_changed()

    def auto_prepare(self):
        """PreForm-style one click: orient every model, arrange the plate and (for resin) add supports."""
        if not self.objects:
            self.status.setText(tr("no_models"))
            return
        self._select_uid(None)
        self._long(True)                             # one long job: the checks on a timer wait for its end
        try:
            self.auto_orient_selected()
            cfg = self.settings.config()
            if not self._arrange(cfg):
                self.status.setText(tr("arrange_full"))
            if cfg["technology"] == "sla":
                self.generate_supports()
        finally:
            self._long(False)
        self._objects_changed()
        self.viewer.fit_objects()
        self.status.setText(tr("auto_prepare_done"))

    # ---------------------------------------------------------- manual orientation
    def set_tool(self, name: str):
        self.edit_bar.hide()
        for n, b in self.tool_buttons.items():
            b.setChecked(n == name)
        self.viewer.tool = name
        self.viewer.setCursor(Qt.CrossCursor if name in ("face", "hole", "keepout", "label", "measure") else Qt.ArrowCursor)
        if name != "measure":
            self.viewer.measure_points = []
            self.viewer.measure_hover = None
            self.viewer.measure_label.hide()
        if name != "move":
            self._set_pick_mode(None)
            if self.viewer.mode != "prepare":
                self.set_mode("prepare")
        hint = {"rotate": "tool_rotate_hint", "face": "tool_face_hint", "hole": "tool_hole_hint",
                "measure": "tool_measure_hint"}.get(name)
        if hint:
            self.status.setText(tr(hint))
        if name == "keepout":
            self.status.setText(tr("tool_keepout_hint").format(f"{self.KEEPOUT_DIAMETER:g}"))
        if name == "label":
            sel = self.selected()
            self.status.setText(tr("tool_label_hint").format(self._label_text(sel) if sel else "{name}"))
        self.viewer.update()

    @staticmethod
    def _axis_rotation(axis: int, degrees: float) -> np.ndarray:
        a = np.radians(degrees)
        c, s = np.cos(a), np.sin(a)
        i, j = (axis + 1) % 3, (axis + 2) % 3
        r = np.eye(3)
        r[i, i], r[i, j], r[j, i], r[j, j] = c, -s, s, c
        return r

    def _rotate_group(self, group, axis: int, degrees: float):
        """Turn each object about its own centre; around Z the group also turns as a whole."""
        rot = self._axis_rotation(axis, degrees)
        if axis == 2 and len(group) > 1:
            gx, gy = np.mean([o.x for o in group]), np.mean([o.y for o in group])
            for o in group:
                o.x, o.y = (rot[:2, :2] @ [o.x - gx, o.y - gy]) + [gx, gy]
        for o in group:
            o.apply_world_rotation(rot)

    def rotate_selected(self, axis: int, degrees: float):
        group = self.selected_objects()
        if not group:
            self.status.setText(tr("select_first"))
            return
        self._push_undo()
        self._rotate_group(group, axis, degrees)
        for obj in group:
            self._drop_supports(obj)
        self._objects_changed()

    def _on_rotate_start(self, uid):
        group = self.selected_objects()
        if any(o.uid == uid for o in group):
            self._push_undo()
            self._rot_start = [(o, o.state()) for o in group]

    def _on_rotate_drag(self, uid, axis, degrees):
        if not getattr(self, "_rot_start", None):
            return
        group = [o for o, _ in self._rot_start]
        for o, st in self._rot_start:
            o.restore(st)
        self._rotate_group(group, axis, degrees)
        for o in group:
            self.viewer.set_object_transform(o.uid, self._display_matrix(o))
        sel = self.selected()
        if sel is not None:                       # the Rotation fields follow the drag
            self._syncing = True
            try:
                for i in range(3):
                    self.rot[i].setValue(float(sel.rotation[i]))
            finally:
                self._syncing = False
        self.status.setText(f"{'XYZ'[axis]}: {degrees:+.0f}°   ·   {tr('rotate_snap_hint')}")

    def _on_rotate_end(self, uid):
        start, self._rot_start = getattr(self, "_rot_start", None), None
        if start:
            for o, _ in start:
                self._drop_supports(o)
            self._objects_changed()

    def _on_face_picked(self, uid, normal):
        obj = next((o for o in self.objects if o.uid == uid), None)
        if obj is None:
            return
        from ..mesh import rotation_between
        self._push_undo()
        obj.apply_world_rotation(rotation_between(np.asarray(normal, dtype=float), np.array([0.0, 0.0, -1.0])))
        self._drop_supports(obj)
        self._check_burrs([obj])
        self._objects_changed()
        self.status.setText(tr("face_done"))

    def _on_hole_picked(self, uid, point, normal):
        o = next((x for x in self.objects if x.uid == uid), None)
        if o is None:
            return
        self._push_undo()
        lift = self._lift(o) if self._shows_supports(o) else 0.0
        existing = o.world_drain_holes(lift)
        reach = max(2.0, self.settings.config()["drain_hole_diameter"])
        if len(existing):
            d = np.linalg.norm(existing[:, :3] - np.asarray(point), axis=1)
            k = int(np.argmin(d))
            if d[k] < reach:              # clicking an existing hole removes it
                o.drain_holes = np.delete(o.drain_holes, k, axis=0)
                self._objects_changed(refresh_list=False)
                self.status.setText(tr("hole_removed"))
                return
        o.add_world_drain_hole(point, normal, lift)
        self._objects_changed(refresh_list=False)
        self.status.setText(tr("hole_added").format(len(o.drain_holes)))

    KEEPOUT_DIAMETER = 6.0

    def _on_keepout_picked(self, uid, point):
        """Support-free zone tool: a click adds a zone there; a click on a zone removes it."""
        o = next((x for x in self.objects if x.uid == uid), None)
        if o is None:
            return
        self._push_undo()
        lift = self._lift(o) if self._shows_supports(o) else 0.0
        zones = o.world_keepout(lift)[:len(o.keepout)]          # the clicked zones, not the labels' own
        if len(zones):
            d = np.linalg.norm(zones[:, :3] - np.asarray(point), axis=1)
            k = int(np.argmin(d))
            if d[k] < zones[k, 3]:
                o.keepout = np.delete(o.keepout, k, axis=0)
                self._objects_changed(refresh_list=False)
                self.status.setText(tr("keepout_removed"))
                return
        o.add_world_keepout(point, self.KEEPOUT_DIAMETER / 2, lift)
        if o.support_points is not None and len(o.support_points):   # drop edited supports already inside
            o.set_world_support_points(sla_supports.drop_keepout(o.world_support_points(lift), o.world_keepout(lift)),
                                       lift)
        self._objects_changed(refresh_list=False)
        self.status.setText(tr("keepout_added").format(len(o.keepout)))

    # ---------------------------------------------------------- labels
    def _label_prefs(self) -> dict:
        v = self.store.value
        if v("label_template_v2", "") != "1":           # the short SOD code is the default now
            if str(v("label_template", "{name}")) == "{name}":
                self.store.setValue("label_template", "{code}")
            self.store.setValue("label_template_v2", "1")
        return {"template": str(v("label_template", "{code}")), "height": float(v("label_height", 4.0)),
                "depth": float(v("label_depth", 0.6)), "engrave": str(v("label_engrave", "true")) == "true",
                "max": int(v("label_max", 14))}

    def _label_text(self, o, number: int = 1) -> str:
        import datetime
        import os as _os
        from .. import dental_cad
        prefs = self._label_prefs()
        name = _stem(o.name or "model")
        code = dental_cad.case_code(name) or name           # no SOD number: the file name
        try:
            text = prefs["template"].format(name=name, code=code, n=number,
                                            date=datetime.date.today().strftime("%d.%m.%y"))
        except (KeyError, IndexError, ValueError):
            text = prefs["template"]
        return text.strip()[:max(1, prefs["max"])]

    def _on_label_picked(self, uid, point, normal):
        """Label tool: a click on a label selects it for editing (drag to move it); a click elsewhere on the
        model puts a new label there, facing out of the surface, and selects it."""
        o = next((x for x in self.objects if x.uid == uid), None)
        if o is None:
            return
        prefs = self._label_prefs()
        lift = self._lift(o) if self._shows_supports(o) else 0.0
        hit, best = None, None
        for k, (p, _n, lab) in enumerate(o.world_labels(lift)):
            reach = max(2.0, 0.5 * len(lab["text"]) * 0.62 * lab["height"], lab["height"])
            d = float(np.linalg.norm(p - np.asarray(point)))
            if d < reach and (best is None or d < best):
                hit, best = k, d
        if hit is None:
            from .. import mesh_tools
            self._push_undo()                      # a new label (picking one to edit changes nothing)
            text = self._label_text(o, len(o.labels) + 1)
            size = prefs["height"]
            # as big as the surface there allows: a small round die gets small letters that still hug it
            tris = o.world_mesh().triangles + [0, 0, lift]
            near = tris[np.linalg.norm(tris.mean(axis=1) - np.asarray(point), axis=1) < 40.0]
            room = mesh_tools.label_room(near, point, normal, size)
            if room > 0:
                size = max(1.0, min(size, 0.9 * room / max(1, len(text)) / 0.62))
            o.add_world_label(text, point, normal, size, prefs["depth"], prefs["engrave"], 0.0, lift)
            hit = len(o.labels) - 1
            self._drop_label_supports(o)
            self._objects_changed(refresh_list=False)
        self._label_sel = (o.uid, hit)
        self._label_dragged = False
        self.edit_label(o, hit)

    def _on_label_wheel(self, steps: float, rotate: bool):
        """Label tool, a label selected: Ctrl + wheel resizes it, Alt + wheel turns it."""
        spins = getattr(self, "_label_spins", None)
        ed = getattr(self, "_label_editor", None)
        if spins is None or ed is None or not ed.isVisible():
            self.status.setText(tr("label_wheel_hint"))
            return
        height, angle = spins
        if rotate:
            angle.setValue(angle.value() + 5.0 * steps)
        else:
            height.setValue(round(height.value() * (1.1 ** steps), 1))

    def _drop_label_supports(self, o: SceneObject):
        """Supports already placed under a label (it was added, moved or grown) go away by themselves."""
        if o.support_points is None or len(o.support_points) == 0 or not o.labels:
            return
        lift = self._lift(o) if self._shows_supports(o) else 0.0
        kept = sla_supports.drop_keepout(o.world_support_points(lift), o.label_zones(lift))
        if len(kept) != len(o.support_points):
            o.set_world_support_points(kept, lift)

    def _on_label_dragged(self, uid, point, normal):
        """Dragging the selected label over its model's surface."""
        sel = getattr(self, "_label_sel", None)
        o = next((x for x in self.objects if x.uid == uid), None)
        if sel is None or o is None or sel[0] != uid or sel[1] >= len(o.labels):
            return
        lift = self._lift(o) if self._shows_supports(o) else 0.0
        if not getattr(self, "_label_dragged", False):
            self._push_undo()                      # the first move of a drag: Ctrl+Z puts the label back
        o.move_label(sel[1], point, normal, lift)
        self._label_dragged = True
        self.viewer.set_object_labels(o.uid, self._label_preview(o, self.settings.config(), fit=False))

    def _on_label_drag_finished(self):
        if getattr(self, "_label_dragged", False):
            self._label_dragged = False
            sel = getattr(self, "_label_sel", None)
            o = next((x for x in self.objects if sel and x.uid == sel[0]), None)
            if o is not None:
                self._drop_label_supports(o)
            self._objects_changed(refresh_list=False)

    def edit_label(self, o: SceneObject, k: int):
        """A small window to edit one label: text, size, depth, angle (turn buttons), mirrored, engraved /
        embossed, delete. Every change shows on the model at once; drag the label (label tool) to move it."""
        from PySide6.QtWidgets import QComboBox, QFormLayout, QLineEdit

        def _wrap(a: float) -> float:
            return (a + 180.0) % 360.0 - 180.0
        old = getattr(self, "_label_editor", None)
        if old is not None:
            old.close()
        lab = o.labels[k]
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("label_edit_title"))
        dlg.setWindowFlag(Qt.Tool, True)
        form = QFormLayout(dlg)
        text = QLineEdit(lab["text"])
        height, depth = _spin(0.5, 30, 0.1, 1, " mm", 110), _spin(0.1, 5, 0.1, 2, " mm", 110)
        height.setValue(float(lab["height"]))
        depth.setValue(float(lab["depth"]))
        angle = _spin(-180, 180, 5, 0, "°", 110)
        angle.setValue(float(lab.get("angle", 0.0)))
        mode = QComboBox()
        mode.addItem(tr("label_engrave"), True)
        mode.addItem(tr("label_emboss"), False)
        mode.setCurrentIndex(0 if lab["engrave"] else 1)
        form.addRow(tr("label_text"), text)
        size_row = QHBoxLayout()
        smaller, bigger = QPushButton("-"), QPushButton("+")
        for btn, f in ((smaller, 1 / 1.15), (bigger, 1.15)):
            btn.setFixedWidth(40)
            f_ = btn.font()
            f_.setPointSizeF(f_.pointSizeF() * 1.4)
            f_.setBold(True)
            btn.setFont(f_)
            btn.clicked.connect(lambda _=False, f=f: height.setValue(round(height.value() * f, 1)))
        size_row.addWidget(height)
        size_row.addWidget(smaller)
        size_row.addWidget(bigger)
        size_row.addStretch(1)
        form.addRow(tr("label_size"), size_row)
        form.addRow(tr("text_depth"), depth)
        turn_row = QHBoxLayout()
        turn_row.addWidget(angle)
        for txt, tip, fn in (("↺ 90°", tr("label_turn_left"), lambda: angle.setValue(_wrap(angle.value() + 90))),
                             ("↻ 90°", tr("label_turn_right"), lambda: angle.setValue(_wrap(angle.value() - 90))),
                             ("180°", tr("label_turn_180"), lambda: angle.setValue(_wrap(angle.value() + 180))),
                             (tr("label_upright"), tr("label_upright"), lambda: angle.setValue(0.0))):
            btn = QPushButton(txt)                  # plain text: arrow glyphs like ⟲ are missing in Windows fonts
            btn.setToolTip(tip)
            btn.clicked.connect(fn)
            turn_row.addWidget(btn)
        turn_row.addStretch(1)
        form.addRow(tr("label_angle"), turn_row)
        mirror = QCheckBox(tr("label_mirror"))
        mirror.setChecked(bool(lab.get("mirror", False)))
        form.addRow("", mirror)
        form.addRow(tr("text_mode"), mode)
        hint = QLabel(tr("label_drag_hint"))
        hint.setObjectName("Faint")
        hint.setWordWrap(True)
        form.addRow(hint)
        row = QHBoxLayout()
        delete = QPushButton(theme.icon("trash", theme.DANGER), tr("delete"))
        done = QPushButton(tr("close"))
        done.setDefault(True)
        row.addWidget(delete)
        row.addStretch(1)
        row.addWidget(done)
        form.addRow(row)
        timer = QTimer(dlg)
        timer.setSingleShot(True)
        timer.setInterval(400)
        timer.timeout.connect(lambda: (self._drop_label_supports(o), self._objects_changed(refresh_list=False)))

        def apply(*_):
            if k >= len(o.labels):
                return
            o.labels[k] = dict(o.labels[k], text=text.text().strip() or o.labels[k]["text"], height=height.value(),
                               depth=depth.value(), angle=angle.value(), engrave=bool(mode.currentData()), width=0.0,
                               mirror=mirror.isChecked())
            self.viewer.set_object_labels(o.uid, self._label_preview(o, self.settings.config()))
            timer.start()                        # the slice inputs follow a moment later

        def remove():
            if k < len(o.labels):
                self._push_undo()
                del o.labels[k]
                self._label_sel = None
                self._objects_changed(refresh_list=False)
                self.status.setText(tr("label_removed"))
            dlg.close()

        for w in (height, depth, angle):
            w.valueChanged.connect(apply)
        text.textChanged.connect(apply)
        mode.currentIndexChanged.connect(apply)
        mirror.toggled.connect(apply)
        delete.clicked.connect(remove)
        done.clicked.connect(dlg.close)
        dlg.finished.connect(lambda _r: self._objects_changed(refresh_list=False))
        self._label_editor = dlg
        self._label_spins = (height, angle)        # Ctrl / Alt + mouse wheel over the view change these
        dlg.show()

    def auto_label(self, targets=None) -> int:
        """Put a label on each model by itself: on the largest flat side of its lower part. Crowns and bridges
        are left out: a label on the tooth itself would spoil it (their code goes on the raft)."""
        from .. import dental_cad, mesh_tools
        targets = targets if targets is not None else (self.selected_objects() or
                                                       [o for o in self.objects if o.role != "cutter"])
        prefs = self._label_prefs()
        self._push_undo()
        done, missed, teeth = 0, 0, 0
        for i, o in enumerate(targets):
            if o.role == "cutter":
                continue
            if dental_cad.kind_of(o.name, o.mesh) == "crown":
                teeth += 1                # never on a crown / bridge itself: its code goes on its raft
                continue
            world = o.world_mesh()
            spot = mesh_tools.label_spot(world)
            if spot is None or spot[3] < prefs["height"] * 0.6 or spot[2] < prefs["height"]:
                missed += 1
                continue
            point, normal, width, height = spot
            h = min(prefs["height"], height * 0.8)
            o.add_world_label(self._label_text(o, i + 1), point, normal, h, prefs["depth"], prefs["engrave"],
                              width * 0.85)
            self._drop_label_supports(o)
            done += 1
        self._objects_changed(refresh_list=False)
        msg = tr("label_added").format(done)
        if missed:
            msg += " · " + tr("label_no_spot").format(missed)
        if teeth:
            msg += " · " + tr("label_teeth_skipped").format(teeth)
        self.status.setText(msg)
        return done

    def clear_labels(self):
        targets = [o for o in (self.selected_objects() or self.objects) if o.labels]
        if targets:
            self._push_undo()
            for o in targets:
                o.labels = []
            self._objects_changed(refresh_list=False)

    def label_dialog(self):
        """Labels: text (file name, case number, date...), size, engraved or embossed; label the selected models."""
        from PySide6.QtWidgets import QComboBox, QDialogButtonBox, QFormLayout, QLineEdit, QSpinBox
        prefs = self._label_prefs()
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("label_title"))
        form = QFormLayout(dlg)
        text = QLineEdit(prefs["template"] or "{code}")
        text.setToolTip(tr("label_text_tip"))
        tip = QLabel(tr("label_text_tip"))
        tip.setObjectName("Faint")
        height, depth = _spin(1, 30, 0.5, 1, " mm", 110), _spin(0.2, 5, 0.1, 2, " mm", 110)
        height.setValue(prefs["height"])
        depth.setValue(prefs["depth"])
        most = QSpinBox()
        most.setRange(1, 60)
        most.setValue(prefs["max"])
        mode = QComboBox()
        mode.addItem(tr("label_engrave"), True)
        mode.addItem(tr("label_emboss"), False)
        mode.setCurrentIndex(0 if prefs["engrave"] else 1)
        form.addRow(tr("label_text"), text)
        form.addRow(tip)
        form.addRow(tr("text_height"), height)
        form.addRow(tr("text_depth"), depth)
        form.addRow(tr("label_max"), most)
        form.addRow(tr("text_mode"), mode)
        note = QLabel(tr("label_auto_note"))
        note.setObjectName("Faint")
        note.setWordWrap(True)
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        auto = buttons.addButton(tr("label_auto"), QDialogButtonBox.AcceptRole)
        auto.setDefault(True)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        st = self.store.setValue
        st("label_template", text.text().strip() or "{code}")
        st("label_height", height.value())
        st("label_depth", depth.value())
        st("label_engrave", "true" if mode.currentData() else "false")
        st("label_max", most.value())
        self.auto_label()

    def _label_preview(self, o: SceneObject, cfg, fit: bool = True):
        """(embossed, engraved) label text in the object's own coordinates; engraved text as a dark inlay at
        the surface, so it reads as a groove (``fit`` off: flat, instant - while dragging)."""
        if not o.labels:
            return None
        lift = self._lift(o, cfg) if self._shows_supports(o) else 0.0
        # in the object's own coordinates the result does not change when the part only moves: kept until its
        # mesh, labels, turn / scale or the support lift change (every edit rebuilt all labels: ~1 s a plate)
        key = (id(o.mesh), repr(o.labels), o.matrix()[:3, :3].tobytes(), round(lift, 6), fit)
        cache = self.__dict__.setdefault("_label_cache", {})
        hit = cache.get(o.uid)
        if hit is not None and hit[0] == key and hit[2] is o.mesh:
            return hit[1]
        up, cut = o.world_label_meshes(lift, fit=fit, look=True)
        inv = np.linalg.inv(self._display_matrix(o))
        out = (up.transform(inv) if up is not None else None, cut.transform(inv) if cut is not None else None)
        cache[o.uid] = (key, out, o.mesh)
        return out

    def clear_keepout(self):
        targets = [o for o in self._support_targets() if len(o.keepout)]
        if not targets:
            return
        self._push_undo()
        for o in targets:
            o.keepout = np.zeros((0, 4))
        self._objects_changed(refresh_list=False)

    def _hole_preview(self, o: SceneObject, cfg):
        """Red cylinders marking manual drain holes, in the object's own coordinates."""
        if len(o.drain_holes) == 0:
            return None
        lift = self._lift(o, cfg) if self._shows_supports(o) else 0.0
        tubes = sla.hole_meshes([o.world_drain_holes(lift)], cfg)
        return Mesh.merge(tubes).transform(np.linalg.inv(self._display_matrix(o)))

    def _keepout_preview(self, o: SceneObject, cfg):
        """Blue see-through balls marking the support-free zones, in the object's own coordinates."""
        if len(o.keepout) == 0:
            return None
        from ..primitives import sphere
        lift = self._lift(o, cfg) if self._shows_supports(o) else 0.0
        balls = [sphere(float(z[3]), 10, 20).translated(z[:3] - [0, 0, z[3]]) for z in o.world_keepout(lift)]
        return Mesh.merge(balls).transform(np.linalg.inv(self._display_matrix(o)))

    def _on_measured(self, a, b):
        d = np.asarray(b) - np.asarray(a)
        self.status.setText(tr("measure_result").format(float(np.linalg.norm(d)), *np.abs(d)))

    def _toggle_cutter(self, on):
        if self._syncing:
            return
        group = self.selected_objects()
        if group:
            self._push_undo()
            for obj in group:
                obj.role = "cutter" if on else "model"
                obj.support_points = None
            self._refresh_objects(select=[o.uid for o in group])

    def add_text(self):
        from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLineEdit
        from .. import mesh_tools
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("add_text"))
        form = QFormLayout(dlg)
        text = QLineEdit("UniSlicer")
        height, depth = _spin(1, 200, 1, 1, " mm", 110), _spin(0.2, 50, 0.1, 2, " mm", 110)
        height.setValue(8.0)
        depth.setValue(1.5)
        mode = QComboBox()
        mode.addItem(tr("text_emboss"), "model")
        mode.addItem(tr("text_engrave"), "cutter")
        form.addRow(tr("text_text"), text)
        form.addRow(tr("text_height"), height)
        form.addRow(tr("text_depth"), depth)
        form.addRow(tr("text_mode"), mode)
        note = QLabel(tr("text_note"))
        note.setObjectName("Faint")
        note.setWordWrap(True)
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted or not text.text().strip():
            return
        try:
            mesh = mesh_tools.text_mesh(text.text().strip(), height.value(), depth.value())
        except ValueError as exc:
            QMessageBox.warning(self, tr("add_text"), str(exc))
            return
        obj = self.add_mesh(mesh, rearrange=False)
        obj.role = mode.currentData()
        sel = self.selected()
        self._refresh_objects(select=obj.uid)
        if sel is not None:
            obj.x, obj.y = sel.x, sel.y
        self._objects_changed()

    def cut_selected(self):
        from .. import mesh_tools
        obj = self.selected()
        if not obj:
            self.status.setText(tr("select_first"))
            return
        b = obj.world_bounds()
        z, ok = QInputDialog.getDouble(self, tr("cut_height"), tr("cut_height_q"), round((b[0, 2] + b[1, 2]) / 2, 2),
                                       b[0, 2] + 0.01, b[1, 2] - 0.01, 2)
        if not ok:
            return
        try:
            lo, hi = mesh_tools.cut_mesh(obj.world_mesh(), z)
        except Exception as exc:
            QMessageBox.warning(self, tr("cut_height"), str(exc))
            return
        self._push_undo()
        self._replace_with_parts(obj, [lo, hi])

    def split_selected(self):
        from .. import mesh_tools
        obj = self.selected()
        if not obj:
            self.status.setText(tr("select_first"))
            return
        parts = mesh_tools.split_parts(obj.world_mesh())
        if len(parts) < 2:
            self.status.setText(tr("split_single"))
            return
        self._push_undo()
        self._replace_with_parts(obj, parts)

    def _replace_with_parts(self, obj, meshes):
        """Swap ``obj`` for new objects made from world-space ``meshes``, keeping them where they were."""
        idx = self.objects.index(obj)
        new = []
        for m in meshes:
            if len(m.faces) == 0:
                continue
            b = m.bounds
            o = SceneObject.from_mesh(m)
            o.x, o.y, o.z = (b[0, 0] + b[1, 0]) / 2, (b[0, 1] + b[1, 1]) / 2, max(0.0, b[0, 2])
            new.append(o)
        self.objects[idx:idx + 1] = new
        self.viewer.remove_object(obj.uid)
        self._refresh_objects(select=new[0].uid if new else None)
        self.status.setText(tr("parts_made").format(len(new)))

    def _toggle_defects(self, on: bool):
        self.store.setValue("show_defects", "true" if on else "false")
        self.viewer.set_show_defects(on)

    def repair_selected(self):
        from .. import mesh_tools
        targets = self._support_targets()
        if not targets:
            return
        self._push_undo()
        totals = {"duplicates": 0, "flipped": 0, "holes_filled": 0}
        prints = {}
        if self.assistant.enabled:
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                prints = {o.uid: self._repair_fingerprint(o) for o in targets}
            finally:
                QApplication.restoreOverrideCursor()
        meshes = [o.mesh for o in targets]
        # on a background thread: a full plate of scans froze the window for tens of seconds
        results = self._in_background(lambda: [mesh_tools.repair(m) for m in meshes])
        for o, (fixed, rep) in zip(targets, results):
            self._repair_offers.pop(o.uid, None)
            o.mesh = fixed
            o.regions = []                        # faces changed: shaded regions no longer apply
            for k in totals:
                totals[k] += rep[k]
        self._objects_changed()
        self.status.setText(tr("repair_done").format(totals["flipped"], totals["holes_filled"], totals["duplicates"]))
        self._learn_repair(prints, {"mode": "basic"})

    def open_layer_editor(self):
        """Paint / erase pixels on the sliced layers (resin), as in CHITUBOX Pro."""
        if self.result is None or self.result[0] != "sla":
            QMessageBox.information(self, tr("pixel_edit"), tr("pixel_need_slice"))
            return
        from .layer_editor import LayerEditor
        job, cfg = self.result[1], self.result[2]
        dlg = LayerEditor(job, cfg, self.layer_slider.value(), self)
        if dlg.exec() != QDialog.Accepted:
            return
        changed = dlg.apply()
        if not changed:
            return
        self._islands = {}
        for i, poly in job.islands:
            self._islands.setdefault(i, []).append(poly)
        self.island_btn.setVisible(bool(self._islands))
        self.island_fix_btn.setVisible(bool(self._islands))
        self.stat_material.set(f"{job.volume_ml:.1f} ml", tr("stat_resin"))
        self._on_layer(self.layer_slider.value())
        self.status.setText(tr("pixel_done").format(changed))

    def repair_advanced_dialog(self):
        """Advanced repair: analysis first, chosen fixes, and a before / after report."""
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout
        from .. import mesh_tools
        targets = [o for o in self._support_targets() if o.role != "cutter"]
        if not targets:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("repair_advanced"))
        dlg.setMinimumWidth(520)
        form = QFormLayout(dlg)

        def describe(a):
            return tr("repair_report").format(a["faces"], a["open_edges"], a["nonmanifold_edges"], a["degenerate"],
                                              a["duplicates"], a["shells"], "✓" if a["watertight"] else "✗")
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            info = "\n\n".join(f"{o.name}:\n{describe(mesh_tools.analyze(o.mesh))}" for o in targets[:4])
        finally:
            QApplication.restoreOverrideCursor()
        head = QLabel(info)
        head.setWordWrap(True)
        form.addRow(head)
        weld = _spin(0.0, 1.0, 0.001, 4, " mm", 110)
        weld.setValue(0.0001)
        weld.setToolTip(tr("repair_weld_tip"))
        shells = _spin(0.0, 50.0, 0.5, 1, " %", 110)
        shells.setValue(1.0)
        shells.setToolTip(tr("repair_shells_tip"))
        nonman = QCheckBox(tr("repair_nonmanifold"))
        nonman.setChecked(True)
        holes = QCheckBox(tr("repair_holes"))
        holes.setChecked(True)
        form.addRow(tr("repair_weld"), weld)
        form.addRow(tr("repair_shells"), shells)
        form.addRow(nonman)
        form.addRow(holes)
        note = QLabel(tr("repair_note"))
        note.setObjectName("Faint")
        note.setWordWrap(True)
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(tr("repair_run"))
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        self._push_undo()
        lines = []
        recipe = {"mode": "advanced", "weld": weld.value(), "shells": shells.value() / 100.0,
                  "nonmanifold": nonman.isChecked(), "holes": holes.isChecked()}
        prints = {}
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            if self.assistant.enabled:
                prints = {o.uid: self._repair_fingerprint(o) for o in targets}
            opts = (weld.value(), shells.value() / 100.0, nonman.isChecked(), holes.isChecked())
            meshes = [o.mesh for o in targets]
            results = self._in_background(lambda: [mesh_tools.repair_advanced_closed(m, *opts) for m in meshes])
            for o, (fixed, rep) in zip(targets, results):
                self._repair_offers.pop(o.uid, None)
                o.mesh = fixed
                o.regions = []                    # faces changed: shaded regions no longer apply
                self._drop_supports(o)
                lines.append(f"{o.name}: " + tr("repair_result").format(
                    rep["degenerate_removed"], rep["duplicates_removed"], rep["inner_walls_removed"],
                    rep.get("nonmanifold_fixed", 0), rep["shells_removed"], rep["holes_filled"], rep["flipped"])
                    + ("\n" + tr("repair_closed_further") if rep.get("closed_further") else "")
                    + "\n" + describe(rep["after"]))
        finally:
            QApplication.restoreOverrideCursor()
        self._objects_changed()
        self._learn_repair(prints, recipe)
        QMessageBox.information(self, tr("repair_advanced"), "\n\n".join(lines))

    def _on_preview_click(self, uid):
        self.set_mode("prepare")
        self._select_uid(uid)

    def mirror_selected(self, axis: int):
        group = self.selected_objects()
        if group:
            self._push_undo()
            for obj in group:
                obj.mirror[axis] *= -1
                self._drop_supports(obj)
            self._objects_changed()

    def multiply_selected(self):
        group = self.selected_objects()
        if not group:
            return
        count, ok = QInputDialog.getInt(self, tr("multiply"), tr("multiply_count"), 4, 1, 200)
        if not ok:
            return
        self._push_undo()
        self.objects += [obj.duplicate() for obj in group for _ in range(count)]
        cfg = self.settings.config()
        if not self._arrange(cfg):
            self.status.setText(tr("arrange_full"))
        self._refresh_objects(select=[o.uid for o in group])

    # ---------------------------------------------------------------- undo
    def _snapshot(self):
        return [(o, o.state()) for o in self.objects]

    def _push_undo(self):
        if getattr(self, "_undo_held", False):
            return                          # part of one bigger step that already saved the plate
        self._undo.append(self._snapshot())
        del self._undo[:-60]
        self._redo.clear()

    def _restore(self, snap):
        sel = [o.uid for o in self.selected_objects()]
        self.objects = [o for o, _ in snap]
        for o, st in snap:
            o.restore(st)
        uids = {o.uid for o in self.objects}
        keep = [u for u in sel if u in uids]
        # as it was: nothing selected stays so (it selected the first part, and the panel's supports / raft
        # edits then went to that part alone instead of the plate)
        self._refresh_objects(select=keep or None)

    def undo(self):
        if self._undo:
            self._redo.append(self._snapshot())
            self._restore(self._undo.pop())

    def redo(self):
        if self._redo:
            self._undo.append(self._snapshot())
            self._restore(self._redo.pop())

    def _refresh_objects(self, select=None):
        """Rebuild the object list; ``select`` is a uid or a list of uids (the first becomes current)."""
        chosen = list(select) if isinstance(select, (list, tuple, set)) else ([select] if select is not None else [])
        self._syncing = True
        self.object_list.clear()
        items = {}
        for o in self.objects:
            label = ((o.name or "object") + ("  ✂" if o.role == "cutter" else "") + ("  ⊥" if o.direct else "")
                     + ("  ⚙" if o.settings else "")
                     + (f"  [{o.material}]" if o.material else ""))
            it = QListWidgetItem(theme.icon("cube", theme.DANGER if o.role == "cutter" else theme.TEXT_DIM, 16), label)
            it.setData(Qt.UserRole, o.uid)
            self.object_list.addItem(it)
            items[o.uid] = it
        if chosen and chosen[0] in items:
            self.object_list.setCurrentItem(items[chosen[0]])
        for uid in chosen:
            if uid in items:
                items[uid].setSelected(True)
        self._syncing = False
        self._fill_zoe_legend()
        self._objects_changed(refresh_list=False)
        self._sync_transform()
        self.settings.show_scope()

    # ---------------------------------------------------------- ZOE's cases in colour
    def zoe_colour_on(self) -> bool:
        return str(self.store.value("zoe_colour_by_case", "true")) != "false"

    def _zoe_case_colour(self, o) -> str:
        """The screen colour of a part loaded from ZOE (its case's), or "" (its resin's own colour)."""
        case = (self.__dict__.get("_zoe_case") or {}).get(o.uid)
        if not case or not self.zoe_colour_on() or self.viewer.own_look:     # a J5 plate: as in GrabCAD Print
            return ""
        return (self.__dict__.get("_zoe_colour") or {}).get(case[0], "")

    def zoe_cases_on_plate(self) -> list:
        """[(case, teeth, [uids])] of the parts from ZOE now on the plate, in plate order."""
        known = self.__dict__.get("_zoe_case") or {}
        out: dict = {}
        for o in self.objects:
            if o.uid in known:
                case, teeth = known[o.uid]
                out.setdefault(case, [teeth, []])[1].append(o.uid)
        return [(c, t, u) for c, (t, u) in out.items()]

    def _fill_zoe_legend(self):
        lay = self.zoe_legend_lay
        while lay.count():
            w = lay.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        cases = self.zoe_cases_on_plate()
        self.zoe_legend.setVisible(bool(cases))
        self._legend_scroll.setVisible(bool(cases))
        if not cases:
            return
        head = QLabel(tr("zoe_cases_on_plate").format(len(cases)))
        head.setObjectName("Faint")
        lay.addWidget(head)
        own_look = self.viewer.own_look            # a J5 plate has GrabCAD's colours, not the cases'
        colours = {} if own_look else self.__dict__.get("_zoe_colour") or {}
        for case, teeth, uids in cases:
            b = QToolButton()
            b.setAutoRaise(True)
            b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            b.setIcon(theme.icon("cube", colours.get(case) or theme.TEXT_DIM, 14))
            b.setText(case + (f"  ·  {teeth}" if teeth else "") + f"  ({len(uids)})")
            b.setToolTip(tr("zoe_legend_tip"))
            b.clicked.connect(lambda _=False, uids=uids: self.select_zoe_case(uids))
            lay.addWidget(b)
        if own_look:
            return
        tick = QCheckBox(tr("zoe_colour_by_case"))
        tick.setChecked(self.zoe_colour_on())
        tick.toggled.connect(self._zoe_colour_toggled)
        lay.addWidget(tick)

    def select_zoe_case(self, uids: list):
        from .viewer import SEL_ADD
        uids = [u for u in uids if self._item(u) is not None]
        if not uids:
            return
        self._select_uid(uids[0])
        for u in uids[1:]:
            self._select_uid(u, SEL_ADD)

    def _zoe_colour_toggled(self, on: bool):
        self.store.setValue("zoe_colour_by_case", "true" if on else "false")
        self._objects_changed(refresh_list=False)

    # ================================================================ one-click plate
    def one_click_plate(self):
        """Recognise each part's type (from its name), arrange the plate and generate the supports in one go,
        then show what came out with a fix next to every warning, before slicing. Crowns and bridges whose
        opening faces down are turned opening up; every other part keeps its orientation. The plate's support
        settings and each part's own type decide the supports."""
        if not [o for o in self.objects if o.role != "cutter"]:
            self.status.setText(tr("no_models"))
            return
        self._long(True)
        self._push_undo()                        # one Ctrl+Z gives back the plate as it was before
        self._undo_held = True
        try:
            self._select_uid(None)
            self._open_up([o for o in self.objects if o.role != "cutter"])
            self.arrange_objects()
            if self.settings.config()["technology"] == "sla":
                self.generate_supports()
                self.wait_supports()
        finally:
            self._undo_held = False
            self._long(False)
        self._plate_summary()

    def plate_facts(self) -> dict:
        """What the one-click summary shows: types, placement, supports, warnings, estimate."""
        from .. import collision, dental_cad
        from ..layout import footprint
        from ..scene import plate_rect as _rect
        cfg = self.settings.config()
        models = [o for o in self.objects if o.role != "cutter"]
        counts, unknown, recognised = {}, [], 0
        for o in models:
            own = o.settings.get("sla_model_type")
            t = own if own not in (None, "auto", "plate") else (
                dental_cad.model_type_of(o.name, o.mesh) if cfg["sla_model_type"] == "auto" else
                ("" if cfg["sla_model_type"] == "plate" else cfg["sla_model_type"]))
            if t:
                counts[t] = counts.get(t, 0) + 1
                recognised += 1
            else:
                unknown.append((o.uid, o.name or "model"))
        outside = [o.name or "model" for o in out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg["max_z"],
                                                             rect=plate_rect(cfg), region=plate_region(cfg))]
        pairs = []
        if 1 < len(models) <= 80:
            pairs = collision.colliding_pairs({o.uid: self._column_map(o) for o in models}, 0.5, self._close_look)
        x0, y0, x1, y1 = _rect(cfg)
        try:
            used = sum(footprint(o).area for o in models) / max(1e-6, (x1 - x0) * (y1 - y0)) * 100.0
        except Exception:
            used = 0.0
        sla_mode = cfg["technology"] == "sla" and cfg["support_enable"]
        supported = [o for o in models if not o.direct]
        points = sum(len(o.support_points) for o in supported if o.support_points is not None) if sla_mode else 0
        unsupported = [(o.uid, o.name or "model") for o in supported
                       if sla_mode and (o.support_points is None or len(o.support_points) == 0)]
        codes = 0
        if sla_mode:
            codes = sum(1 for o in supported if o.config(cfg)["sla_raft_type"] != "none"
                        and self._raft_label_text(o, o.config(cfg)))
        est = None
        try:
            e = self.plate_estimate()
            ml = sum(r.model_ml + r.support_ml for r in e.rows)
            from .. import gcode as _g
            est = {"time": _g.format_duration(e.time_s), "ml": f"{ml:.0f}",
                   "material": self.settings.material_id and profiles.load("materials").get(
                       self.settings.material_id, {}).get("name", "") or ""}
        except Exception:
            est = None
        printer = profiles.load("printers").get(self.settings.printer_id, {}).get("name", "")
        return {"types": {"counts": counts, "unknown": unknown, "recognised": recognised},
                "placement": {"outside": outside, "collisions": len(pairs), "count": len(models),
                              "used_pct": f"{used:.0f}"},
                "supports": {"points": points, "models": len(supported) if sla_mode else 0,
                             "direct": len(models) - len(supported) if sla_mode else 0, "codes": codes,
                             "unsupported": unsupported,
                             "fit_down": [(o.uid, o.name or "model") for o in supported if o.uid in self._fit_down]},
                "estimate": est, "printer": printer}

    def _plate_summary(self):
        from .plate_summary import PlateSummary
        facts = self.plate_facts()
        dlg = PlateSummary(facts, {}, self._can_send(), self)
        dlg.exec()
        choice = dlg.choice
        if choice == "slice":
            self.slice()
        elif choice == "send":
            self._send_after_slice = True
            self.slice()
            if self.task is None or not self.task.isRunning():
                self._send_after_slice = False            # the slice did not start (a warning stopped it)
        elif isinstance(choice, tuple) and choice[0] == "fix":
            self._plate_fix(choice[1], choice[2], choice[3])
            self._plate_summary()

    def _plate_fix(self, action, uid, value=None):
        o = next((x for x in self.objects if x.uid == uid), None)
        self._long(True)
        try:
            if action == "arrange":
                self.arrange_objects()
            elif o is not None and action == "type":
                self._push_undo()
                o.settings = {**o.settings, "sla_model_type": value}
                self._regenerate_one(o)
            elif o is not None and action == "turn":
                self._push_undo()                         # Ctrl+Z gives the orientation back
                o.apply_world_rotation(self._axis_rotation(0, 180.0))
                self._objects_changed(refresh_list=False)
                self._regenerate_one(o)
            elif o is not None and action == "supports":
                self._push_undo()                         # Ctrl+Z takes the new supports away again
                o.direct = False
                self._regenerate_one(o)
        finally:
            self._long(False)

    def _regenerate_one(self, o):
        self._select_uid(o.uid)
        self._undo_held = True               # the fix saved the plate once: one Ctrl+Z undoes all of it
        try:
            self.generate_supports()
        finally:
            self._undo_held = False
        self._select_uid(None)
        self.wait_supports()

    def _can_send(self) -> bool:
        if self._is_formlabs():
            return True
        try:
            from .. import network
            return any(network.can_print(p.kind) for p in network.load_printers())
        except Exception:
            return False

    # ================================================================ updates
    def updates_clicked(self):
        """The 'Updates' button by the version number: if a newer build was already found, install it; otherwise
        check now (and if one turns up, the 'Update available' button appears to install it)."""
        if getattr(self, "_update_info", None):
            self.install_update()
            return
        self.status.setText(tr("upd_checking"))
        self.check_updates(manual=True)

    # ================================================================ PreForm Server version
    def check_preform_server(self, manual: bool = False):
        """PreForm Server on this computer older than the version approved for UniSlicer: offer to update it
        (asked at most once a day per approved version at start; any time from the More menu). Never newer than
        the approved version, never in the middle of a send."""
        from .. import formlabs, preform_update
        exe = formlabs.find_server(str(self.store.value("formlabs_exe", "") or ""))
        if not exe:
            if manual:
                QMessageBox.information(self, tr("pfs_title"), tr("pfs_none"))
            return
        installed = preform_update.exe_version(exe)
        approved = preform_update.APPROVED
        if not preform_update.needs_update(installed, approved):
            if manual:
                QMessageBox.information(self, tr("pfs_title"), tr("pfs_current").format(installed or "?", approved))
            return
        stamp = f"{approved}|{time.strftime('%Y-%m-%d')}"
        if not manual and self.store.value("pfs_asked", "") == stamp:
            return
        self.store.setValue("pfs_asked", stamp)
        if any(t.isRunning() for t in getattr(self, "_export_tasks", [])):     # a send runs: not now
            if manual:
                QMessageBox.information(self, tr("pfs_title"), tr("pfs_busy"))
            return
        if QMessageBox.question(self, tr("pfs_title"), tr("pfs_ask").format(installed, approved)) != QMessageBox.Yes:
            return

        def work(progress, cancelled):
            try:
                return ("ok", preform_update.update(exe, lambda f: progress("upload", f), cancelled))
            except preform_update.UpdateError as e:
                return ("err", str(e))

        def done(r):
            if r[0] == "ok":
                self.status.setText(tr("pfs_done").format(approved))
                QMessageBox.information(self, tr("pfs_title"), tr("pfs_done").format(approved))
            else:
                self.status.setText(tr("pfs_failed").format(r[1]))
                QMessageBox.warning(self, tr("pfs_title"), tr("pfs_failed").format(r[1]))
        self._bg_export(work, done, tr("pfs_working").format(approved))

    @staticmethod
    def _upd_failed_text(msg) -> str:
        from .. import certs
        return tr("upd_clock") if certs.is_date_problem(msg) else tr("upd_failed").format(msg)

    def check_updates(self, manual: bool = False):
        """Ask GitHub (in the background) whether a newer build is published; if so the status bar shows
        'Update available'. Nothing about the user or their files is sent."""
        from .. import updater
        current = updater.build_commit()
        if not current:
            if manual:
                self.status.setText(tr("upd_source"))
            return
        if getattr(self, "_upd_task", None) is not None:
            return

        def work(progress, cancelled):
            return updater.latest()

        def done(info):
            self._upd_task = None
            if updater.newer(info, current):
                self._update_info = info
                self.update_btn.setToolTip(tr("upd_tip").format(info.get("date", "")))
                self.update_btn.show()
                self.status.setText(tr("upd_found").format(info.get("date", "")))
            elif manual:
                self.update_btn.hide()
                self.status.setText(tr("upd_latest"))

        def failed(msg):
            self._upd_task = None
            if manual:
                self.status.setText(self._upd_failed_text(msg))

        task = Task(work, self)
        self._upd_task = task
        task.succeeded.connect(done)
        task.failed.connect(failed)
        task.start()

    def install_update(self):
        """Download the newer installer (in the background), then - after asking - install it silently: the
        program closes and opens again when the installation is done."""
        info = getattr(self, "_update_info", None)
        if not info:
            return
        ans = QMessageBox.question(self, tr("upd_title"), tr("upd_ask").format(info.get("date", "")),
                                   QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if ans != QMessageBox.Yes:
            return
        import tempfile
        from .. import updater
        dest = os.path.join(tempfile.gettempdir(), "UniSlicer-update")
        self.update_btn.setEnabled(False)

        def work(progress, cancelled):
            return updater.download(info, dest, lambda f: progress("download", f), cancelled)

        task = Task(work, self)
        task.progress.connect(lambda _s, f: self.status.setText(tr("upd_downloading").format(int(f * 100))))
        task.succeeded.connect(self._run_installer)

        def failed(msg):
            self.update_btn.setEnabled(True)
            self.status.setText(self._upd_failed_text(msg))
        task.failed.connect(failed)
        self._upd_dl = task
        task.start()

    def _run_installer(self, path: str):
        self.update_btn.setEnabled(True)
        if sys.platform != "win32":
            self.status.setText(tr("upd_saved").format(path))
            return
        import subprocess
        try:
            self._save_state()
        except Exception:
            pass
        # the worker processes are copies of UniSlicer.exe: stopped first, so nothing of the program is left
        # running when the installer looks (it stopped with "UniSlicer is currently running")
        self._stop_background()
        # Inno Setup: quiet install, closes this program, then opens it again (the installer's [Run] entry);
        # /FROMAPP=1: the installer waits for this program to finish closing instead of stopping at once
        try:
            subprocess.Popen([path, "/SILENT", "/SP-", "/NOCANCEL", "/CLOSEAPPLICATIONS", "/NORESTART", "/FROMAPP=1"],
                             close_fds=True)
        except OSError as exc:                    # blocked or missing: say so, keep working
            self.status.setText(tr("upd_failed").format(exc))
            return
        from . import app as _app
        _app.release_app_mutex()                  # the window is going: the installer may go on
        self.close()
        QApplication.instance().quit()

    def set_mouse_scheme(self, key: str):
        """Mouse controls: CHITUBOX (right drag turns the view, wheel drag pans, wheel zooms at the cursor,
        left click / drag selects and moves, left drag on empty space frames a selection) or the classic ones."""
        key = key if key in ("chitubox", "classic") else "chitubox"
        self.store.setValue("mouse_scheme", key)
        self.viewer.mouse_scheme = key
        for k, act in getattr(self, "_mouse_acts", {}).items():
            act.setChecked(k == key)
        if getattr(self, "_nav_label", None) is not None:
            self._nav_label.setText(tr("hint_nav_" + key))

    def _breathe(self):
        """During a long job on many models (opening files, generating supports): let the window repaint and
        stay 'responding' between models (about once a second), without taking clicks or keys until the
        job is done."""
        import time as _time
        if getattr(self, "_long_job", 0) and not getattr(self, "_breathing", False):
            now = _time.monotonic()
            if now - getattr(self, "_last_breath", 0.0) < 1.0:
                return
            self._last_breath = now
            self._breathing = True
            try:
                QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
            finally:
                self._breathing = False

    def _after_job(self, timer, fn):
        """A delayed check that fires while a long job is still running waits for the job to end (its result
        would be stale at once and it only slows the job down)."""
        # ... and while the view is being turned or moved (the check runs on the window's thread: the plate
        # stuttered while it was turned right after opening models), it runs once the view is let go
        if getattr(self, "_long_job", 0) or getattr(getattr(self, "viewer", None), "interacting", False):
            if timer is not None:
                timer.start()
            return
        fn()

    def _long(self, on: bool):
        self._long_job = getattr(self, "_long_job", 0) + (1 if on else -1)
        if on:
            import time as _time
            self._last_breath = _time.monotonic()
            QApplication.setOverrideCursor(Qt.WaitCursor)
            return
        QApplication.restoreOverrideCursor()
        added = getattr(self, "_added_in_job", [])
        if not self._long_job and added:          # the models opened during the job: one refresh for all
            self._added_in_job = []
            self._refresh_objects(select=[u for u in added if any(o.uid == u for o in self.objects)][-1:] or None)

    PER_PART_CACHES = ("_support_cache", "_geometry_cache", "_column_maps", "_ahead_tried", "_label_cache", "_slice_label_cache",
                       "_zone_ctx")

    def _forget_removed(self, uids: set):
        """Parts that left the plate (deleted, replaced, undone): their cached previews go, and the meshes
        kept only for undo drop their worked-out data. Before, a day's plates stayed in memory: ~350 MB more
        after every plate, 9 GB after 25."""
        others = self._other_plate_objects()        # the other plates' parts keep theirs: no supports built
        uids = set(uids) | {o.uid for o in others}  # again on coming back to a plate
        for name in self.PER_PART_CACHES:
            cache = self.__dict__.get(name)
            if cache:
                for uid in [u for u in cache if u not in uids]:
                    del cache[uid]
        on_plate = {id(o.mesh) for o in list(self.objects) + others}
        for snap in list(getattr(self, "_undo", [])) + list(getattr(self, "_redo", [])):
            for o, st in snap:
                for m in (o.mesh, st[15] if len(st) > 15 else None):
                    if m is not None and id(m) not in on_plate and len(m.__dict__) > 5:
                        m.drop_caches()

    @staticmethod
    def _engine_text(w: str, cfg) -> str:
        """A slicer warning that carries numbers, in the program's language."""
        if w.startswith("The printer's screen resolution"):
            px, py = cfg["bed_x"] / max(1, int(cfg["resolution_x"])), cfg["bed_y"] / max(1, int(cfg["resolution_y"]))
            return tr("res_mismatch").format(int(cfg["resolution_x"]), int(cfg["resolution_y"]), f"{cfg['bed_x']:g}",
                                             f"{cfg['bed_y']:g}", f"{px * 1000:.0f}", f"{py * 1000:.0f}")
        return w

    def _objects_changed(self, refresh_list: bool = True):
        cfg = self.settings.config()
        if hasattr(self, "viewer"):
            # the see-through cut from below follows the parts' own raft (a model's 2 mm, not the plate's 1 mm:
            # the raft's upper millimetre showed solid from below after models were added)
            self._update_raft_view(cfg)
            self._schedule_joints()                  # joined rafts follow the parts
            if any("marked_points" in o.__dict__ for o in self.objects) or getattr(self.viewer, "marks", None):
                self._show_marks()                   # the red marks follow the parts too
            if any("learned_points" in o.__dict__ for o in self.objects) or getattr(self.viewer, "learned", None):
                self._show_learned()                 # and the green dots of the learned supports
        outside = {o.uid: o.name for o in out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=plate_rect(cfg), region=plate_region(cfg))}
        uids = {o.uid for o in self.objects}
        for uid in list(self.viewer.objects):
            if uid not in uids:
                self.viewer.remove_object(uid)
        self._forget_removed(uids)
        colliding = getattr(self, "_colliding", set())
        multi = self._multi_filament_view(cfg)
        jet = self._is_stratasys()               # the models look as they do in GrabCAD Print, in every theme
        look = dental_shades.grabcad_rgb("") if jet else None
        if look != self.viewer.own_look:
            self.viewer.set_own_look(look)
            self._fill_zoe_legend()
        shade_rgb = dental_shades.grabcad_rgb if jet else lambda code, _gum=False: dental_shades.display_rgb(code)
        for o in self.objects:
            state = "cutter" if o.role == "cutter" else (self._outside_state(o, cfg) if o.uid in outside else
                                                         "collision" if o.uid in colliding else "normal")
            self.viewer.set_object(o.uid, o.mesh, self._display_matrix(o), state)
            if multi:
                self.viewer.set_object_color(o.uid, self.filament_colour_rgb(o.filament, cfg))
                self.viewer.set_object_regions(o.uid, [(p["faces"], self.filament_colour_rgb(p["filament"], cfg))
                                                       for p in o.filament_parts] or None)
            else:
                own = self._zoe_case_colour(o)
                self.viewer.set_object_color(o.uid, zoe_rgb(own) if own else shade_rgb(o.material))
                self.viewer.set_object_regions(o.uid, [(r["faces"], shade_rgb(r["shade"], r["name"] == "Gingiva"))
                                                       for r in o.regions] or None)
            self.viewer.set_object_supports(o.uid, self._support_preview_async(o, cfg))
            self.viewer.set_object_holes(o.uid, self._hole_preview(o, cfg))
            self.viewer.set_object_keepout(o.uid, self._keepout_preview(o, cfg))
            self.viewer.set_object_labels(o.uid, self._label_preview(o, cfg))
            self._breathe()
        sel = self.selected()
        self._update_support_info()
        self.viewer.set_selected(sel.uid if sel else None, [o.uid for o in self.selected_objects()])
        self.empty_hint.setVisible(not self.objects or getattr(self, "_gl_failed", False))
        self._transform_enabled(sel is not None)
        self._plates_later()
        self._sync_transform()
        self._show_burrs()
        self._show_formlabs_note()
        self._invalidate()
        self._schedule_suggestions()
        if not self._dragging:
            self._collision_timer.start()
            if self.minima_btn.isChecked():
                self._unsupported_timer.start()
        # a part moved back on the plate stops pulsing red; one whose raft goes past it, once it is moved
        self.viewer.prune_alert(set(outside) | self._raft_still_outside())
        if outside:
            self.status.setText(tr("out_of_bounds").format(", ".join(sorted(outside.values()))))
        elif self.status.text().startswith(tr("out_of_bounds").split("{")[0]):
            self.status.setText(tr("ready"))            # everything is back on the plate
        if hasattr(self, "outside_btn"):
            self.outside_btn.setVisible(bool(outside))

    def _outside_state(self, o: SceneObject, cfg) -> str:
        """'outside' when the whole model is off the plate (drawn in the theme's outside colour), 'partial'
        when only part of it is (that part is painted purple in the 3D view)."""
        from shapely.geometry import MultiPoint, box
        lo, hi = o.world_bounds()
        if lo[2] > cfg["max_z"]:
            return "outside"
        region = plate_region(cfg)
        plate = region if region is not None else box(*plate_rect(cfg))
        from ..layout import footprint                 # the model's outline from above, cached per shape
        try:
            hull = footprint(o)
        except Exception:
            hull = MultiPoint(o.world_mesh().vertices[:, :2]).convex_hull
        return "partial" if hull.intersection(plate).area > 1e-6 else "outside"

    def _sync_transform(self):
        obj = self.selected()
        self._move_btn_update()                     # the plates card's "Move N chosen" follows the choice
        self._syncing = True
        if obj:
            size = obj.world_size()
            self.pos_x.setValue(obj.x)
            self.pos_y.setValue(obj.y)
            self.pos_z.setValue(obj.z)
            self.cutter_box.setChecked(obj.role == "cutter")
            for i in range(3):
                self.rot[i].setValue(float(obj.rotation[i]))
                self.scale[i].setValue(float(obj.scale[i] * 100))
                self.size_spins[i].setValue(float(size[i]))
            group = self.selected_objects()
            watertight = obj.mesh.is_watertight()   # cached after the first call
            info = f"{len(obj.mesh.faces):,} {tr('triangles')} · {tr('volume')} {obj.volume / 1000:.2f} cm³"
            if not watertight:
                info += f"\n⚠ {tr('not_watertight')}"
                n_open, n_bad = self.viewer.defect_counts(obj.uid)
                if n_open or n_bad:
                    info += "\n" + tr("defects_info").format(n_open, n_bad)
            if len(group) > 1:
                info = tr("group_selected").format(len(group), sum(o.volume for o in group) / 1000) + "\n" + info
            self.object_info.setText(info)
        else:
            self.object_info.setText("")
        self._syncing = False

    def _edit(self, what, value, axis=0):
        if self._syncing:
            return
        obj = self.selected()
        if not obj:
            return
        group = self.selected_objects()     # edits apply to the whole selection
        self._push_undo()
        if what in ("rot", "scale", "size"):
            for o in group:
                self._drop_supports(o)
        if what in ("x", "y", "z"):
            delta = value - getattr(obj, what)   # positions move the group together
            for o in group:
                setattr(o, what, max(0.0, o.z + delta) if what == "z" else getattr(o, what) + delta)
        elif what == "rot":
            for o in group:
                o.rotation[axis] = value
        elif what in ("scale", "size"):
            if what == "size":
                current = obj.world_size()[axis]
                if current <= 0:
                    return
                factor = value / current
            else:
                factor = (value / 100.0) / obj.scale[axis]
            for o in group:
                if self.uniform.isChecked():
                    o.scale *= factor
                else:
                    o.scale[axis] *= factor
        self._objects_changed(refresh_list=False)

    def _on_list_selection(self, current, _previous):
        if self._syncing:
            return
        self._on_list_multi()

    def _on_list_multi(self):
        if self._syncing:
            return
        sel = self.selected()
        self.viewer.set_selected(sel.uid if sel else None, [o.uid for o in self.selected_objects()])
        self._transform_enabled(sel is not None)
        self._sync_transform()
        self.settings.show_scope()                   # supports / raft rows: the selected models' values

    def _item(self, uid):
        for i in range(self.object_list.count()):
            it = self.object_list.item(i)
            if it.data(Qt.UserRole) == uid:
                return it
        return None

    def _select_uid(self, uid, flags: int = 0):
        """Select from the viewport: plain click selects one, Ctrl toggles, Shift adds."""
        from .viewer import SEL_ADD, SEL_TOGGLE
        self._syncing = True
        try:
            if uid is None:
                if not flags:
                    self.object_list.setCurrentItem(None)
                    self.object_list.clearSelection()
                return
            it = self._item(uid)
            if it is None:
                return
            if flags & SEL_TOGGLE and it.isSelected():
                it.setSelected(False)
                rest = self.object_list.selectedItems()
                self.object_list.setCurrentItem(rest[0] if rest else None, QItemSelectionModel.NoUpdate)
            elif flags & (SEL_TOGGLE | SEL_ADD):
                self.object_list.setCurrentItem(it, QItemSelectionModel.Select)
            else:
                self.object_list.setCurrentItem(it, QItemSelectionModel.ClearAndSelect)
        finally:
            self._syncing = False
            self._on_list_multi()

    # ---------------------------------------------------------- floating edit bar
    def _build_edit_bar(self, holder):
        """Bar of the common editing actions that opens next to a model when it is clicked."""
        bar = QFrame(holder)
        bar.setObjectName("Card")
        bar.setStyleSheet(f"QFrame#Card {{ background: {theme.overlay(0.97)}; }}")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(2)
        # drag the bar anywhere by its handle; it then opens where you left it (double-click: back by the model)
        self.edit_grip = BarGrip(bar, self._edit_bar_moved, self._edit_bar_reset)
        lay.addWidget(self.edit_grip)
        self.edit_title = QLabel("")
        self.edit_title.setObjectName("Dim")
        self.edit_title.setMaximumWidth(150)
        lay.addWidget(self.edit_title)

        def button(icon_name, tip, slot=None, menu=None):
            b = QToolButton()
            b.setIcon(theme.icon(icon_name, theme.TEXT, 18))
            b.setIconSize(QSize(18, 18))
            b.setToolTip(tip)
            b.setCursor(Qt.PointingHandCursor)
            if menu is not None:
                b.setMenu(menu)
                b.setPopupMode(QToolButton.InstantPopup)
            else:
                b.clicked.connect(slot)
            lay.addWidget(b)
            return b

        self._orient_menu = QMenu(self)
        self._fill_orientation_menu(self._orient_menu)
        button("rotate3d", tr("ctx_orientation"), menu=self._orient_menu)
        button("compass", tr("auto_orient"), self.auto_orient_selected)
        button("face", tr("ctx_face_tool"), lambda: self.set_tool("face"))
        button("move", tr("move_to"), self.move_to_dialog)
        button("fit", tr("scale_to"), self.scale_dialog)
        mirror = QMenu(self)
        for axis, name in enumerate("XYZ"):
            mirror.addAction(f"{tr('mirror')} {name}", lambda a=axis: self.mirror_selected(a))
        button("view_side", tr("mirror"), menu=mirror)
        button("flat", tr("drop_to_plate"), self.drop_to_plate)
        button("copy", tr("duplicate"), self.duplicate_selected)
        sup_menu = QMenu(self)
        sup_menu.addAction(theme.icon("pillar"), tr("sup_auto"), self.generate_supports)
        sup_menu.addAction(theme.icon("anchor"), tr("sup_manual"), self.manual_supports)
        sup_menu.addAction(theme.icon("plus"), tr("sup_add") + "\tS", lambda: self._set_pick_mode("add"))
        sup_menu.addAction(theme.icon("x"), tr("sup_remove") + "\tShift+S", lambda: self._set_pick_mode("remove"))
        sup_menu.addAction(theme.icon("trash"), tr("sup_clear"), self.clear_supports)
        sup_menu.addAction(theme.icon("shield"), tr("tool_keepout") + "\tK", lambda: self.set_tool("keepout"))
        sup_menu.addAction(tr("keepout_clear"), self.clear_keepout)
        sup_menu.addAction(theme.icon("grid"), tr("raft_menu") + "…", self.raft_menu)
        dens = sup_menu.addMenu(tr("sup_density_selected"))
        for key, he, en in SCHEMA_BY_KEY["sla_support_preset"].options:
            if key != "custom":
                dens.addAction(i18n.pick(he, en), lambda k=key: self.set_selected_support_preset(k))
        dens.addSeparator()
        dens.addAction(tr("sup_density_plate"), lambda: self.set_selected_support_preset(None))
        self.edit_sup_btn = button("pillar", tr("supports_card"), menu=sup_menu)
        button("drop", tr("shade_menu"), self.dental_shades_dialog)
        button("trash", tr("delete"), self.delete_selected)
        button("more", tr("more"), lambda: self._show_context_menu(
            self.selected().uid if self.selected() else None, self.edit_bar.mapToGlobal(self.edit_bar.rect().bottomRight())))
        close = button("x", tr("close"), lambda: self.edit_bar.hide())
        close.setIconSize(QSize(14, 14))
        bar.hide()
        self.edit_bar = bar

    def _fill_orientation_menu(self, menu):
        for axis, name in enumerate("XYZ"):
            for deg in (90, -90, 45, -45):
                menu.addAction(f"{name} {deg:+d}°", lambda a=axis, d=deg: self.rotate_selected(a, d))
            menu.addSeparator()
        menu.addAction(theme.icon("rotate3d"), tr("ctx_rotate_exact"), self.rotate_exact_dialog)
        menu.addAction(theme.icon("rotate3d"), tr("ctx_rotate_tool"), lambda: self.set_tool("rotate"))
        menu.addAction(theme.icon("face"), tr("ctx_face_tool"), lambda: self.set_tool("face"))
        menu.addAction(theme.icon("compass"), tr("auto_orient"), self.auto_orient_selected)
        menu.addAction(theme.icon("flat"), tr("lay_flat"), self.lay_flat)
        menu.addAction(theme.icon("reset"), tr("reset_transform"), self.reset_transform)

    def _update_slice_info(self):
        label = getattr(self, "slice_info", None)
        if label is None:
            return
        t = self.stat_time.value.text()
        if not t or t == "—":
            label.hide()
            return
        if "h" in t:                               # hours: the seconds are noise
            t = " ".join(p for p in t.split() if not p.endswith("s"))
        m = self.stat_material.value.text()
        label.setText(f"⏱  {t}" + (f"   ·   {m}" if m and m != "—" else ""))
        label.show()

    def _edit_bar_place(self):
        """Where the user dragged the edit bar to (None: it opens next to the clicked model)."""
        try:
            x, y = (int(v) for v in str(self.store.value("edit_bar_pos", "") or "").split(","))
            return x, y
        except (TypeError, ValueError):
            return None

    def _edit_bar_moved(self, pos):
        self.store.setValue("edit_bar_pos", f"{pos.x()},{pos.y()}")

    def _edit_bar_reset(self):
        self.store.remove("edit_bar_pos")
        if self.edit_bar.isVisible():
            self._show_edit_bar()

    def _show_edit_bar(self):
        group = self.selected_objects()
        if not group or self.viewer.mode != "prepare" or self.viewer.tool != "move" or self.viewer.pick_mode:
            self.edit_bar.hide()
            return
        self.edit_title.setText(group[0].name if len(group) == 1 else tr("n_models").format(len(group)))
        sla_supports_on = self.viewer.technology == "sla" and self.settings.config()["sla_process"] != "polyjet"
        self.edit_sup_btn.setVisible(sla_supports_on)
        self.edit_bar.adjustSize()
        holder = self.edit_bar.parentWidget()
        placed = self._edit_bar_place()
        if placed is not None:                # the user moved it: keep it there (inside the view)
            x = min(max(0, placed[0]), max(0, holder.width() - self.edit_bar.width()))
            y = min(max(0, placed[1]), max(0, holder.height() - self.edit_bar.height()))
            self.edit_bar.move(x, y)
        else:
            p = self.viewer.mapTo(holder, self.viewer.last_click.toPoint())
            x = min(max(8, p.x() - self.edit_bar.width() // 2), holder.width() - self.edit_bar.width() - 8)
            y = p.y() - self.edit_bar.height() - 24
            if y < 70:
                y = p.y() + 28
            self.edit_bar.move(x, min(y, holder.height() - self.edit_bar.height() - 8))
        self.edit_bar.show()
        self.edit_bar.raise_()

    def move_to_dialog(self):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout
        obj = self.selected()
        if not obj:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("move_to"))
        form = QFormLayout(dlg)
        spins = []
        for name, value in (("X", obj.x), ("Y", obj.y), ("Z", obj.z)):
            sp = _spin(-5000 if name != "Z" else 0, 5000, 1, 2, " mm", 120)
            sp.setValue(value)
            form.addRow(name, sp)
            spins.append(sp)
        note = QLabel(tr("move_to_note"))
        note.setObjectName("Faint")
        note.setWordWrap(True)
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        self._push_undo()
        dx, dy, dz = spins[0].value() - obj.x, spins[1].value() - obj.y, spins[2].value() - obj.z
        for o in self.selected_objects():
            o.x, o.y, o.z = o.x + dx, o.y + dy, max(0.0, o.z + dz)
        self._objects_changed()

    def scale_dialog(self):
        from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QFormLayout
        group = self.selected_objects()
        if not group:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("scale_to"))
        form = QFormLayout(dlg)
        mode = QComboBox()
        mode.addItem(tr("scale_percent"), "percent")
        mode.addItem(tr("scale_fit_height"), "height")
        mode.addItem(tr("scale_fit_longest"), "longest")
        mode.addItem(tr("scale_inch"), "inch")
        value = _spin(0.01, 100000, 1, 2, "", 120)
        value.setValue(100.0)
        mode.currentIndexChanged.connect(lambda _i: value.setValue(
            {"percent": 100.0, "height": float(group[0].world_size()[2]), "longest": float(max(group[0].world_size())),
             "inch": 2540.0}[mode.currentData()]))
        form.addRow(tr("scale_mode"), mode)
        form.addRow(tr("scale_value"), value)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        self._push_undo()
        for o in group:
            size = o.world_size()
            m = mode.currentData()
            if m in ("percent", "inch"):
                factor = value.value() / 100.0
            elif m == "height":
                factor = value.value() / size[2] if size[2] > 0 else 1.0
            else:
                factor = value.value() / max(size) if max(size) > 0 else 1.0
            o.scale *= factor
            self._drop_supports(o)
        self._objects_changed()

    def drop_to_plate(self):
        group = self.selected_objects()
        if group:
            self._push_undo()
            for o in group:
                o.z = 0.0
            self._objects_changed()

    def rename_selected(self):
        obj = self.selected()
        if obj:
            name, ok = QInputDialog.getText(self, tr("rename"), tr("rename"), text=obj.name)
            if ok and name.strip():
                self._push_undo()
                obj.name = name.strip()
                self._refresh_objects(select=[o.uid for o in self.selected_objects()])

    def _on_view_click(self, uid, flags):
        self._select_uid(uid, flags)
        self._later(0, self._show_edit_bar)

    def _show_context_menu(self, uid, pos):
        """Right click in the viewport: orientation and editing for the model under the cursor (or the selection)."""
        if uid is not None and uid not in {o.uid for o in self.selected_objects()}:
            self._select_uid(uid)
        group = self.selected_objects() if uid is not None else []
        menu = QMenu(self)
        if group:
            title = menu.addAction(group[0].name if len(group) == 1 else tr("group_selected").format(
                len(group), sum(o.volume for o in group) / 1000).split("·")[0].strip())
            title.setEnabled(False)
            self.edit_bar.hide()
            orient_menu = menu.addMenu(theme.icon("rotate3d"), tr("ctx_orientation"))
            self._fill_orientation_menu(orient_menu)
            menu.addAction(theme.icon("move"), tr("move_to"), self.move_to_dialog)
            menu.addAction(theme.icon("fit"), tr("scale_to"), self.scale_dialog)
            menu.addAction(theme.icon("flat"), tr("drop_to_plate"), self.drop_to_plate)
            mirror_menu = menu.addMenu(tr("mirror"))
            for axis, name in enumerate("XYZ"):
                mirror_menu.addAction(name, lambda a=axis: self.mirror_selected(a))
            menu.addSeparator()
            menu.addAction(theme.icon("copy"), tr("duplicate") + "\tCtrl+D", self.duplicate_selected)
            menu.addAction(theme.icon("copy"), tr("multiply"), self.multiply_selected)
            menu.addAction(theme.icon("center"), tr("center"), self.center_selected)
            menu.addAction(theme.icon("arrange"), tr("layout_selected"), lambda: self.auto_layout(scope="selected"))
            self.fill_move_menu(menu.addMenu(theme.icon("layers"), tr("plates_move_to")))
            menu.addAction(theme.icon("code"), tr("rename"), self.rename_selected)
            menu.addAction(theme.icon("x"), tr("hide_models"), self.hide_selected)
            if len(group) > 1:
                menu.addAction(theme.icon("align"), tr("assemble_models"), self.assemble_selected)
                menu.addAction(theme.icon("copy"), tr("merge_models"), self.merge_selected)
                self._fill_align_menu(menu.addMenu(theme.icon("align"), tr("align_menu")))
            menu.addAction(theme.icon("settings"), tr("model_settings") + "…", self.model_settings_dialog)
            menu.addAction(theme.icon("grid"), tr("texture_title") + "…", self.texture_dialog)
            lock = menu.addAction(theme.icon("lock"), tr("lock_position"))
            lock.setCheckable(True)
            lock.setChecked(all(o.locked for o in group))
            lock.toggled.connect(self._set_locked)
            if self.viewer.technology != "sla":
                self._fill_filament_menu(menu.addMenu(theme.icon("layers"), tr("fil_menu")))
            menu.addAction(theme.icon("drop"), tr("shade_menu") + "…", self.dental_shades_dialog)
            dental = menu.addMenu(theme.icon("sparkle"), tr("dental_indication"))
            for key in ("model", "splint", "crown", "gingiva", "guide"):
                dental.addAction(tr(f"dental_{key}"), lambda k=key: self.apply_dental_indication(k))
            menu.addAction(theme.icon("download"), tr("export_selection_stl"), lambda: self.export_stl(selection_only=True))
            if self.viewer.technology == "sla" and self.settings.config()["sla_process"] == "polyjet":
                menu.addSeparator()
                menu.addAction(theme.icon("drop"), tr("material_part"), self.set_part_material)
            elif self.viewer.technology == "sla":
                menu.addSeparator()
                menu.addAction(theme.icon("pillar"), tr("sup_auto"), self.generate_supports)
                menu.addAction(theme.icon("anchor"), tr("sup_manual"), self.manual_supports)
                menu.addAction(theme.icon("plus"), tr("sup_add") + "\tS", lambda: self._set_pick_mode("add"))
                menu.addAction(theme.icon("x"), tr("sup_remove") + "\tShift+S", lambda: self._set_pick_mode("remove"))
                menu.addAction(theme.icon("trash"), tr("sup_clear"), self.clear_supports)
                menu.addAction(theme.icon("shield"), tr("tool_keepout") + "\tK", lambda: self.set_tool("keepout"))
                if any(len(o.keepout) for o in group):
                    menu.addAction(tr("keepout_clear"), self.clear_keepout)
                menu.addAction(theme.icon("code"), tr("label_title") + "…", self.label_dialog)
                if len(group) == 1 and group[0].labels:
                    for k, lab in enumerate(group[0].labels[:8]):
                        menu.addAction(theme.icon("code"), f"{tr('label_edit_title')}: {lab['text']}",
                                       lambda o=group[0], k=k: self.edit_label(o, k))
                if any(o.labels for o in group):
                    menu.addAction(tr("label_clear"), self.clear_labels)
                menu.addAction(theme.icon("grid"), tr("raft_menu") + "…", self.raft_menu)
                if any(o.direct for o in group):     # on: say plainly how to turn it off
                    flat = menu.addAction(theme.icon("flat"), tr("direct_off"))
                    flat.setToolTip(tr("direct_off_tip"))
                    flat.triggered.connect(lambda: self._set_direct(False))
                else:
                    flat = menu.addAction(theme.icon("flat"), tr("direct_on_plate"))
                    flat.setToolTip(tr("direct_on_plate_tip"))
                    flat.triggered.connect(lambda: self._set_direct(True))
                fill = menu.addAction(theme.icon("drop"), tr("fill_cavity"))
                fill.setToolTip(tr("fill_cavity_tip"))
                fill.setCheckable(True)
                fill.setChecked(all(o.fill_cavity for o in group))
                fill.toggled.connect(self._set_fill_cavity)
            menu.addSeparator()
            menu.addAction(theme.icon("square"), tr("cut_height"), self.cut_selected)
            menu.addAction(theme.icon("grid"), tr("split_parts"), self.split_selected)
            menu.addAction(theme.icon("settings"), tr("repair_mesh"), self.repair_selected)
            menu.addAction(theme.icon("settings"), tr("repair_advanced") + "…", self.repair_advanced_dialog)
            cutter = menu.addAction(tr("cutter_role"))
            cutter.setCheckable(True)
            cutter.setChecked(all(o.role == "cutter" for o in group))
            cutter.toggled.connect(self._toggle_cutter)
            menu.addSeparator()
            menu.addAction(theme.icon("trash", theme.DANGER), tr("delete") + "\tDel", self.delete_selected)
        menu.addAction(tr("select_all") + "\tCtrl+A", self.select_all)
        if any(self.viewer.objects.get(o.uid, {}).get("hidden") for o in self.objects):
            menu.addAction(tr("show_all_models"), self.show_all_models)
        menu.addAction(theme.icon("arrange"), tr("arrange") + "\tA", self.arrange_objects)
        menu.addAction(theme.icon("fit"), tr("view_fit"), self.viewer.fit_objects)
        menu.exec(pos)

    # ------------------------------------------------------------ dental shades
    def dental_shades_dialog(self, objs=None):
        from .shade_dialog import ShadeDialog
        group = (objs if isinstance(objs, list) else None) or self.selected_objects() or list(self.objects)
        if not group:
            self.status.setText(tr("select_first"))
            return
        dlg = ShadeDialog(group, self)
        dlg.applyRequested.connect(lambda code, objs: self._apply_shade(code, objs))
        dlg.splitRequested.connect(lambda: self.split_denture(dlg))
        dlg.exec()

    def split_denture(self, dialog=None):
        """One-file denture: mark the base as gingiva and each tooth as its own shaded region (numbered along
        the arch). The denture stays one model, so it moves, is laid out and prints as one piece."""
        targets = [o for o in (dialog.objects if dialog is not None else self.selected_objects())]
        done = 0
        for obj in targets:
            regions = dental_shades.denture_regions(obj.mesh)
            if regions:
                if not done:
                    self._push_undo()
                obj.regions = regions
                done += 1
        if not done:
            QMessageBox.information(self, tr("shade_menu"), tr("denture_single"))
            return
        self._refresh_objects(select=[o.uid for o in targets])
        n = sum(len(o.regions) - 1 for o in targets)
        self.status.setText(tr("denture_split").format(n))
        if dialog is not None:
            dialog.set_objects(targets)

    def _apply_shade(self, code: str, targets: list):
        """``targets``: (object, region index or None) pairs."""
        self._push_undo()
        objs = []
        for o, r in targets:
            if r is None:
                o.material = code
            else:
                o.regions[r]["shade"] = code
            if o not in objs:
                objs.append(o)
        self._refresh_objects(select=[o.uid for o in objs])
        self.status.setText(tr("shade_applied").format(code, len(targets)))

    def set_part_material(self):
        group = self.selected_objects()
        if not group:
            return
        name, ok = QInputDialog.getText(self, tr("material_part"), tr("material_part_q"), text=group[0].material)
        if ok:
            self._push_undo()
            for o in group:
                o.material = name.strip()
            self._refresh_objects(select=[o.uid for o in group])

    def _set_direct(self, on: bool):
        group = self.selected_objects()
        if group:
            self._push_undo()
            for o in group:
                o.direct = on
                if on:
                    o.support_points = None
            if on:
                self._check_burrs(group)
            self._refresh_objects(select=[o.uid for o in group])

    def hide_selected(self):
        for o in self.selected_objects():
            self.viewer.set_object_hidden(o.uid, True)
        self._select_uid(None)
        self.status.setText(tr("hidden_hint"))

    def show_all_models(self):
        for o in self.objects:
            self.viewer.set_object_hidden(o.uid, False)

    def assemble_selected(self):
        """Fit the selected models back to their designed positions, so parts made to interlock (a denture's
        teeth sitting in the gingiva, a crown on its die) sit together as the CAD built them. They stay
        separate bodies - each keeps its own material and can still be printed on its own - but they move
        and lay out together (GrabCAD Print's 'Assembly as one'). Uses each file's original box."""
        group = [o for o in self.selected_objects() if o.role != "cutter"]
        if len(group) < 2:
            self.status.setText(tr("merge_need_two"))
            return
        boxes = [o.__dict__.get("_design_box") for o in group]
        if any(b is None for b in boxes):
            # a part opened in an earlier session / from a project has no stored box
            self.status.setText(tr("assemble_no_box"))
            return
        self._push_undo()
        import numpy as _np
        lo = _np.min([b[0] for b in boxes], axis=0)                  # the whole assembly's box (design coords)
        hi = _np.max([b[1] for b in boxes], axis=0)
        gc = (lo + hi) / 2
        cfg = self.settings.config()
        px, py = self._plate_center(cfg)
        for o, (blo, bhi) in zip(group, boxes):
            c = (blo + bhi) / 2
            o.x, o.y = px + (c[0] - gc[0]), py + (c[1] - gc[1])      # keep the parts' relative XY
            o.z = float(blo[2] - lo[2])                              # and their relative height (lowest on the plate)
            o.rotation[:] = 0.0                                      # the file's own orientation
            o.base_rotation = _np.eye(3)
            o.direct = True                                         # an assembly stands as designed, no re-elevation
        self._refresh_objects(select=[o.uid for o in group])
        for o in group:
            self.viewer.flash_object(o.uid)
        self.status.setText(tr("assembled_done").format(len(group)))

    def merge_selected(self):
        """Join the selected models into one (a dental monoblock: a denture's base and its teeth as one
        part). Each source keeps its own material / shade as a region of the merged part, so it prints and
        exports multi-colour (the base in its gingiva shade, the teeth in theirs); the whole moves, turns and
        is laid out as one. They slice as one part."""
        group = [o for o in self.selected_objects() if o.role != "cutter"]
        if len(group) < 2:
            # nothing happened silently before - the lab thought merge was broken; say what is needed
            self.status.setText(tr("merge_need_two"))
            return
        self._push_undo()
        world = [o.world_mesh() for o in group]
        merged = Mesh.merge(world, " + ".join(o.name for o in group)[:60])
        # each source's faces keep its material: a region per source (and the source's own regions carried
        # over, offset), so the monoblock prints each part in its colour
        regions, off = [], 0
        for o, m in zip(group, world):
            n = len(m.faces)
            if o.regions:
                face_mat = dental_shades.face_shades(n, o.material, o.regions)
                for shade in dict.fromkeys(face_mat):
                    faces = [off + i for i, s in enumerate(face_mat) if s == shade]
                    if faces and shade:
                        regions.append({"name": f"{o.name} {shade}"[:40], "faces": faces, "shade": shade})
            elif o.material:
                regions.append({"name": o.name[:40], "faces": list(range(off, off + n)), "shade": o.material})
            off += n
        b = merged.bounds
        new = SceneObject.from_mesh(merged)
        new.x, new.y, new.z = (b[0, 0] + b[1, 0]) / 2, (b[0, 1] + b[1, 1]) / 2, max(0.0, b[0, 2])
        new.material = group[0].material
        if len({r["shade"] for r in regions}) > 1:        # more than one colour: keep them as regions
            new.regions = regions
        idx = min(self.objects.index(o) for o in group)
        for o in group:
            self.objects.remove(o)
            self.viewer.remove_object(o.uid)
        self.objects.insert(idx, new)
        self._refresh_objects(select=new.uid)
        self.viewer.flash_object(new.uid)             # the combined model blinks, so the merge is seen
        self.status.setText(tr("merged_done").format(len(group)))

    # ------------------------------------------------------------ 3D surface texture (GrabCAD Print Pro)
    def texture_dialog(self):
        from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QLabel
        from .. import texture
        group = [o for o in self.selected_objects() if o.role != "cutter"]
        if not group:
            self.status.setText(tr("select_first"))
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("texture_title"))
        form = QFormLayout(dlg)
        kind = QComboBox()
        for k in texture.PATTERNS:
            kind.addItem(tr("texture_" + k), k)
        area = QComboBox()
        for k in texture.AREAS:
            area.addItem(tr("texture_area_" + k), k)
        spacing = QDoubleSpinBox()
        spacing.setRange(0.3, 20.0)
        spacing.setSingleStep(0.1)
        spacing.setSuffix(" mm")
        spacing.setValue(float(self.store.value("texture_spacing", 1.5)))
        depth = QDoubleSpinBox()
        depth.setRange(-3.0, 3.0)
        depth.setSingleStep(0.05)
        depth.setSuffix(" mm")
        depth.setValue(float(self.store.value("texture_depth", 0.3)))
        last = str(self.store.value("texture_kind", "knurl"))
        kind.setCurrentIndex(max(0, kind.findData(last)))
        area.setCurrentIndex(max(0, area.findData(str(self.store.value("texture_area", "sides")))))
        form.addRow(tr("texture_pattern"), kind)
        form.addRow(tr("texture_spacing"), spacing)
        form.addRow(tr("texture_depth"), depth)
        form.addRow(tr("texture_area"), area)
        note = QLabel(tr("texture_note"))
        note.setWordWrap(True)
        note.setObjectName("Faint")
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(tr("texture_apply"))
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        for k, val in (("texture_kind", kind.currentData()), ("texture_area", area.currentData()),
                       ("texture_spacing", spacing.value()), ("texture_depth", depth.value())):
            self.store.setValue(k, val)
        self.apply_texture(group, kind.currentData(), spacing.value(), depth.value(), area.currentData())

    def apply_texture(self, group, kind: str, spacing: float, depth: float, area: str):
        """Press the texture into each model, in plate orientation (so 'sides' / 'top' and the clean base
        follow how the model stands now). Undo puts the smooth mesh back."""
        from .. import texture
        self._push_undo()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for o in group:
                lin = o.matrix()
                inv = np.linalg.inv(lin)
                placed = o.mesh.transform(lin)
                done = texture.apply(placed, kind, spacing, depth, area)
                o.mesh = done.transform(inv)
                o.mesh.name = o.name
                if o.support_points is not None:
                    self._drop_supports(o)
                for cache in ("_support_cache", "_geometry_cache", "_column_maps"):
                    self.__dict__.get(cache, {}).pop(o.uid, None)
                self.viewer.remove_object(o.uid)
        finally:
            QApplication.restoreOverrideCursor()
        self._refresh_objects(select=[o.uid for o in group])
        self.status.setText(tr("texture_done").format(len(group), sum(len(o.mesh.faces) for o in group)))

    # ------------------------------------------------------------ per-model settings (GrabCAD model-level)
    MODEL_KEYS_SLA = ("sla_model_type", "sla_avoid_fit", "sla_support_preset", "sla_support_spacing", "support_angle", "sla_support_type", "sla_elevation",
                      "sla_tip_diameter", "sla_pillar_diameter", "sla_density", "hollow_enable", "hollow_wall",
                      "hollow_mode", "hollow_infill", "hollow_infill_spacing", "hollow_infill_thickness", "drain_holes",
                      "sla_raft_type", "sla_raft_thickness", "sla_raft_margin", "sla_raft_label_teeth")

    def model_settings_dialog(self):
        """Right-click > Model settings: supports and hollowing / infill for the selected models only, over the
        plate's settings (as GrabCAD Print's model-level settings). Ticked rows are the model's own."""
        from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QGridLayout, QLabel, QScrollArea,
                                       QVBoxLayout, QWidget)
        from ..settings import SCHEMA_BY_KEY
        from .settings_panel import SettingRow
        group = [o for o in self.selected_objects() if o.role != "cutter"]
        if not group:
            self.status.setText(tr("select_first"))
            return
        if self.settings.technology != "sla":
            QMessageBox.information(self, tr("model_settings"), tr("model_settings_resin_only"))
            return
        cfg = self.settings.config()
        first = group[0]
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("model_settings") + " · " + (first.name if len(group) == 1 else tr("group_n").format(len(group))))
        dlg.resize(620, 640)
        v = QVBoxLayout(dlg)
        hint = QLabel(tr("model_settings_hint"))
        hint.setWordWrap(True)
        hint.setObjectName("Faint")
        v.addWidget(hint)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        box = QWidget()
        grid = QGridLayout(box)
        rows = {}
        own_cfg = first.config(cfg)
        for r, key in enumerate(self.MODEL_KEYS_SLA):
            setting = SCHEMA_BY_KEY[key]
            check = QCheckBox()
            check.setToolTip(tr("model_settings_own"))
            check.setChecked(key in first.settings)
            row = SettingRow(setting, own_cfg[key], key in first.settings, own_cfg)
            row.changed.connect(lambda _k, _v, c=check: c.setChecked(True))
            row.reset.connect(lambda k, c=check, rw=None: c.setChecked(False))
            grid.addWidget(check, r, 0)
            grid.addWidget(row, r, 1)
            rows[key] = (check, row)
        grid.setRowStretch(len(rows), 1)
        scroll.setWidget(box)
        v.addWidget(scroll, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.Reset)
        buttons.button(QDialogButtonBox.Reset).setText(tr("model_settings_clear"))
        buttons.button(QDialogButtonBox.Reset).clicked.connect(lambda: [c.setChecked(False) for c, _ in rows.values()])
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        v.addWidget(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        values = {key: row.editor_value() for key, (check, row) in rows.items() if check.isChecked()}
        self.set_model_settings(group, values)

    def _scope_group(self):
        return [o for o in self.selected_objects() if o.role != "cutter"]

    def _scope_edit(self, key, value):
        """A supports / raft value from the side panel with models selected: those models' own setting only
        (as Model settings); the plate and every other model keep theirs. Its Apply then rebuilds them."""
        from ..settings import MODEL_TYPE_KEYS, SUPPORT_PRESETS
        group = self._scope_group()
        if not group:
            return
        self._push_undo()
        self._scope_step = True                      # the Apply that follows is part of this one Ctrl+Z
        self._later(0, lambda: setattr(self, "_scope_step", False))
        cfg = self.settings.config()
        for o in group:
            o.settings[key] = value
            if key == "sla_support_preset":          # the preset supplies tip / pillar / spacing
                for k in SUPPORT_PRESETS["medium"]:
                    o.settings.pop(k, None)
            elif key in SUPPORT_PRESETS["medium"] and o.config(cfg)["sla_support_preset"] != "custom":
                o.settings["sla_support_preset"] = "custom"
            if key == "sla_model_type":              # the model type supplies its supports
                for k in MODEL_TYPE_KEYS:
                    o.settings.pop(k, None)
            # a model's own value wins over its type key by key; the type keeps its other values (switching
            # the model to "As the support settings" dropped a crown's fitting-surface rule and spacing)
            if key == "sla_head_style":              # as on the plate: the tilt goes with the style
                tilt = o.config(cfg)["sla_head_tilt"]
                if value == "upright" and tilt:
                    o.settings["sla_head_tilt"] = 0.0
                elif value in ("adaptive", "vertical") and not tilt:
                    o.settings["sla_head_tilt"] = 45.0
        self._refresh_objects(select=[o.uid for o in self.selected_objects()])   # the list marks them ⚙
        self.status.setText(tr("scope_selected").format(len(group)))

    def _scope_reset(self, key):
        """A selected model's own supports / raft value dropped: back to the plate's."""
        group = [o for o in self._scope_group() if key in o.settings]
        if not group:
            return
        self._push_undo()
        for o in group:
            o.settings.pop(key, None)
            if key in ("sla_head_style", "sla_head_tilt"):    # the two go together, as on the plate
                o.settings.pop("sla_head_style", None)
                o.settings.pop("sla_head_tilt", None)
        self._refresh_objects(select=[o.uid for o in self.selected_objects()])

    # what the automatic support points are worked out from (sla_supports.auto_support_points, the presets
    # and the learned density / angle): any other support setting only changes the structure on them
    POINT_KEYS = frozenset(("support_angle", "sla_support_spacing", "sla_density", "sla_support_overhangs",
                            "sla_support_minima", "sla_skip_ledges", "sla_avoid_fit", "sla_model_type",
                            "sla_support_preset", "support_enable", "sla_support_base", "sla_jaw_zone",
                            "sla_model_spacing"))

    def _keeps_points(self, key: str, group=None) -> bool:
        """A change of ``key`` leaves the support points as they are: not a setting the points come from, and
        every part that takes supports has its points already (one without gets them the usual way)."""
        if key in self.POINT_KEYS:
            return False
        parts = [o for o in (group if group is not None else self._support_targets())
                 if o.role != "cutter" and not o.direct]
        return bool(parts) and all(o.support_points is not None and len(o.support_points) for o in parts)

    def _needs_supports(self, group, cfg=None):
        """The parts of ``group`` a raft choice has nothing to show on yet: standing on the plate or with no
        supports, and a raft chosen for them. A raft stands under supports, so these get supports."""
        cfg = cfg or self.settings.config()
        return [o for o in group if o.role != "cutter"
                and (o.direct or o.support_points is None or not len(o.support_points))
                and o.config(cfg)["sla_raft_type"] != "none"]

    def _generate_for(self, parts, keep=None):
        """Supports for exactly ``parts`` (parts on the plate leave it), as one step with the change before it;
        the selection is put back after."""
        if not parts:
            return
        keep = [o.uid for o in self.selected_objects()] if keep is None else keep
        self._syncing = True
        self.object_list.clearSelection()
        self.object_list.setCurrentItem(None)
        for i, o in enumerate(parts):
            it = self._item(o.uid)
            if it is not None:
                if i == 0:
                    self.object_list.setCurrentItem(it)
                it.setSelected(True)
        self._syncing = False
        held, self._undo_held = getattr(self, "_undo_held", False), True
        try:
            self._generate_supports()
        finally:
            self._undo_held = held
        self._refresh_objects(select=keep)

    def set_selected_support_preset(self, preset):
        """Supports light / medium / heavy for the selected models only (their own setting; None: back to the
        plate's); models that had supports get new ones at once. The side panel's preset is the plate's."""
        group = [o for o in self.selected_objects() if o.role != "cutter"]
        if not group:
            self.status.setText(tr("select_first"))
            return
        self._push_undo()
        had = [o for o in group if o.support_points is not None and len(o.support_points)]
        for o in group:
            if preset is None:
                o.settings.pop("sla_support_preset", None)
            else:
                o.settings["sla_support_preset"] = preset
            for k in ("sla_support_spacing", "support_angle", "sla_tip_diameter", "sla_pillar_diameter", "sla_density"):
                o.settings.pop(k, None)          # the preset sets these: an older own value would hide it
        # supports chosen for these parts: they get them - also parts on the plate or with none yet (they leave
        # the plate); back to the plate's density rebuilds only the parts that had supports
        todo = had if preset is None else group
        if todo:
            self._generate_for(todo, keep=[o.uid for o in group])     # one Ctrl+Z for the whole change
        else:
            self._objects_changed(refresh_list=False)
        self.status.setText(tr("sup_density_done").format(len(group)))

    def set_model_settings(self, group, values: dict):
        self._push_undo()
        support_keys = {k for k in values if not k.startswith(("hollow", "drain"))}
        for o in group:
            changed_support = any(o.settings.get(k) != values.get(k) for k in support_keys | {k for k in o.settings
                                                                                              if not k.startswith(("hollow", "drain"))})
            keys = {k for k in support_keys | {k for k in o.settings if not k.startswith(("hollow", "drain"))}
                    if o.settings.get(k) != values.get(k)}
            o.settings = dict(values)
            # supports follow the model's new support settings; a change that leaves its points (the support
            # shape, tip, pillar) rebuilds the structure on them and keeps the points (and hand edits)
            if changed_support and o.support_points is not None and keys & self.POINT_KEYS:
                self._drop_supports(o)
        self._invalidate()
        self._refresh_objects(select=[o.uid for o in group])
        self.status.setText(tr("model_settings_done").format(len(group), len(values)) if values else
                            tr("model_settings_cleared").format(len(group)))

    # ------------------------------------------------------------ align / lock / fill cavity
    ALIGN_MODES = ("left", "center_x", "right", "front", "center_y", "back", "dist_x", "dist_y")

    def _fill_align_menu(self, menu):
        for k, mode in enumerate(self.ALIGN_MODES):
            if k in (3, 6):
                menu.addSeparator()
            menu.addAction(tr("align_" + mode), lambda m=mode: self.align_selected(m))

    def align_selected(self, mode: str):
        """Align the selected models (or all) by their footprints; locked models are the reference."""
        from .. import layout
        group = [o for o in (self.selected_objects() or list(self.objects)) if o.role != "cutter"]
        if len(group) < 2:
            self.status.setText(tr("align_need_two"))
            return
        self._push_undo()
        layout.align(group, mode)
        self._objects_changed(refresh_list=False)
        self.status.setText(tr("align_done").format(len(group)))

    def _set_locked(self, on: bool):
        group = self.selected_objects()
        if not group:
            return
        self._push_undo()
        for o in group:
            o.locked = bool(on)
        self._refresh_objects(select=[o.uid for o in group])
        self.status.setText(tr("locked_on" if on else "locked_off").format(len(group)))

    def _set_fill_cavity(self, on: bool):
        group = self.selected_objects()
        if not group:
            return
        self._push_undo()
        for o in group:
            o.fill_cavity = bool(on)
        self._objects_changed(refresh_list=False)
        self.status.setText(tr("fill_cavity_on" if on else "fill_cavity_off").format(len(group)))

    DENTAL = {
        # indication: (tilt about X in degrees, print straight on the plate). Nothing goes straight on the plate
        # by itself (the lab: it was on for every model at start; the user turns it on per part, right-click >
        # Print directly on the plate) - a model or die keeps its flat orientation and gets supports and raft
        "model": (0.0, False),
        "splint": (45.0, False),
        "crown": (45.0, False),
        "gingiva": (45.0, False),
        "guide": (45.0, False),
        "die": (0.0, False),
        "denture": (45.0, False),
    }

    # ------------------------------------------------------------ dental CAD (3Shape / exocad / Medit)
    def _start_cad_watch(self):
        folder = str(self.store.value("cad_folder", ""))
        on = self.store.value("cad_watch", "false") == "true" and os.path.isdir(folder)
        self._cad_timer.stop()
        if on:
            self._cad_tracker.mark_existing(folder)
            self._cad_timer.start()

    def _poll_cad_folder(self):
        folder = str(self.store.value("cad_folder", ""))
        if not os.path.isdir(folder) or (self.task is not None and self.task.isRunning()):
            return
        new = self._cad_tracker.poll(folder)
        if new:
            self.import_from_cad(new)

    def import_from_cad(self, paths: list[str]):
        """Designs handed over by the dental CAD: import, orient by indication, support and lay out."""
        from .. import dental_cad
        auto = self.store.value("cad_auto", "true") == "true"
        before = {o.uid for o in self.objects}
        kinds = {}
        for p in paths:
            n0 = len(self.objects)
            self.load_files([p])
            kind = dental_cad.detect_indication(p, dental_cad.order_text_for(p))
            for o in self.objects[n0:]:
                kinds[o.uid] = kind if kind != "unknown" else dental_cad.kind_of(os.path.basename(p), o.mesh)
        new = [o for o in self.objects if o.uid not in before]
        if not new:
            return
        if auto:
            for kind in ("model", "die", "crown", "gingiva", "splint", "guide", "denture"):
                group = [o for o in new if kinds.get(o.uid) == kind]
                if group:
                    self._select_uid(group[0].uid)
                    from .viewer import SEL_ADD
                    for o in group[1:]:
                        self._select_uid(o.uid, SEL_ADD)
                    self.apply_dental_indication(kind)
            needs = [o for o in new if not o.direct]
            if needs and self.settings.config()["technology"] == "sla":
                self._select_uid(needs[0].uid)
                from .viewer import SEL_ADD
                for o in needs[1:]:
                    self._select_uid(o.uid, SEL_ADD)
                self.generate_supports()
            self.auto_layout(scope="all", dialog=False)
        names = ", ".join(f"{o.name} ({i18n.pick(*dental_cad.LABEL[kinds.get(o.uid, 'unknown')])})" for o in new[:6])
        self.status.setText(tr("cad_imported").format(len(new), names))
        self._select_uid(None)
        self.raise_()
        self.activateWindow()

    def dental_cad_dialog(self):
        from PySide6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QLineEdit
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("cad_title"))
        dlg.setMinimumWidth(560)
        form = QFormLayout(dlg)
        intro = QLabel(tr("cad_intro"))
        intro.setWordWrap(True)
        form.addRow(intro)
        watch = QCheckBox(tr("cad_watch"))
        watch.setChecked(self.store.value("cad_watch", "false") == "true")
        form.addRow(watch)
        folder = QLineEdit(str(self.store.value("cad_folder", "")))
        browse = QPushButton("…")
        browse.setFixedWidth(32)
        browse.clicked.connect(lambda: folder.setText(QFileDialog.getExistingDirectory(dlg, tr("cad_folder"), folder.text())
                                                      or folder.text()))
        row = QHBoxLayout()
        row.addWidget(folder, 1)
        row.addWidget(browse)
        form.addRow(tr("cad_folder"), row)
        auto = QCheckBox(tr("cad_auto"))
        auto.setChecked(self.store.value("cad_auto", "true") == "true")
        form.addRow(auto)
        how = QLabel(tr("cad_how"))
        how.setWordWrap(True)
        how.setObjectName("Faint")
        form.addRow(how)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        path = folder.text().strip()
        if watch.isChecked() and not os.path.isdir(path):
            try:
                os.makedirs(path, exist_ok=True)
            except OSError:
                QMessageBox.warning(self, tr("cad_title"), tr("cad_bad_folder"))
                return
        self.store.setValue("cad_watch", "true" if watch.isChecked() else "false")
        self.store.setValue("cad_folder", path)
        self.store.setValue("cad_auto", "true" if auto.isChecked() else "false")
        self._start_cad_watch()
        self.status.setText(tr("cad_watching").format(path) if watch.isChecked() else tr("cad_off"))

    def apply_dental_indication(self, kind: str):
        """Starting orientation per dental indication (as Phrozen DS Slicer does per indication)."""
        group = [o for o in self.selected_objects() if o.role != "cutter"]
        if kind not in self.DENTAL or not group:
            return
        self._push_undo()
        self._apply_indication(group, kind)

    def _apply_indication(self, group, kind: str, enable_supports: bool = True):
        if kind not in self.DENTAL:
            return
        tilt, direct = self.DENTAL[kind]
        for o in group:
            o.lay_flat()
            if tilt:
                o.apply_world_rotation(self._axis_rotation(0, tilt))
            o.direct = direct
            o.support_points = None
        if not direct and enable_supports:
            self._ensure_supports_enabled()
        self._objects_changed()
        if f"dental_{kind}_hint" in i18n.STRINGS:
            self.status.setText(tr(f"dental_{kind}_hint"))

    def rotate_exact_dialog(self):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout
        if not self.selected_objects():
            self.status.setText(tr("select_first"))
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("ctx_rotate_exact"))
        form = QFormLayout(dlg)
        spins = [_spin(-360, 360, 5, 1, "°", 110) for _ in range(3)]
        for name, sp in zip("XYZ", spins):
            form.addRow(name, sp)
        note = QLabel(tr("rotate_exact_note"))
        note.setObjectName("Faint")
        note.setWordWrap(True)
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        group = self.selected_objects()
        self._push_undo()
        for axis, sp in enumerate(spins):
            if sp.value():
                self._rotate_group(group, axis, sp.value())
        for o in group:
            self._drop_supports(o)
        self._objects_changed()

    def _on_box_select(self, uids, additive):
        self._syncing = True
        if not additive:
            self.object_list.clearSelection()
        for k, uid in enumerate(uids):
            it = self._item(uid)
            if it is not None:
                if k == 0 and self.selected() is None:
                    self.object_list.setCurrentItem(it, QItemSelectionModel.Select)
                it.setSelected(True)
        self._syncing = False
        self._on_list_multi()
        if uids:
            self.status.setText(tr("group_selected").format(len(self.selected_objects()),
                                                           sum(o.volume for o in self.selected_objects()) / 1000))

    def _on_hover_object(self, uid):
        """Mouse resting on a model: its name and size (W × D × H mm) in a see-through label."""
        o = next((x for x in self.objects if x.uid == uid), None) if uid is not None else None
        if o is None:
            self.viewer.show_hover(None)
            return
        w, d, h = o.world_size()
        self.viewer.show_hover(f"{o.name or 'model'}\n{w:.2f} × {d:.2f} × {h:.2f} mm")

    def _on_drag(self, uid, dx, dy):
        group = self.selected_objects()
        if not any(o.uid == uid for o in group):
            group = [o for o in self.objects if o.uid == uid]
        if group and all(o.locked for o in group):
            self.status.setText(tr("locked_hint"))
            return
        group = [o for o in group if not o.locked]       # locked parts stay in place
        if group:
            self.viewer.begin_interaction()
            if not self._dragging:
                self._push_undo()
                self._dragging = True
                self.edit_bar.hide()
            for obj in group:
                obj.x += dx
                obj.y += dy
                self.viewer.set_object_transform(obj.uid, self._display_matrix(obj))
            lead = self.selected() or group[0]
            self._syncing = True
            self.pos_x.setValue(lead.x)
            self.pos_y.setValue(lead.y)
            self._syncing = False

    def _on_drag_finished(self, _uid):
        self._dragging = False
        self._later(0, self._show_edit_bar)
        self._objects_changed(refresh_list=False)

    # ================================================================ supports
    def _lift(self, o: SceneObject, cfg=None) -> float:
        """How far ``o`` is raised onto its supports (each model by its own support height, as the slicer)."""
        return o.lift(cfg or self.settings.config())

    def _shows_supports(self, o: SceneObject) -> bool:
        return (o.support_points is not None and self.viewer.technology == "sla" and not o.direct
                and self.settings.config()["sla_process"] != "polyjet")

    def _display_matrix(self, o: SceneObject) -> np.ndarray:
        """Where the model is drawn: raised onto its supports when it has edited supports."""
        m = o.world_matrix()
        if self._shows_supports(o):
            m[2, 3] += self._lift(o)
        return m

    @staticmethod
    def _raft_label_text(o: SceneObject, cfg) -> str:
        """What goes on a model's raft: on teeth (crowns / bridges) the case code from the SOD number,
        e.g. 46614-R003; otherwise the model's name when "Model name on the raft" is on."""
        from .. import dental_cad
        if cfg["sla_raft_type"] == "raft_label":         # this raft is there to carry the code: always one
            return dental_cad.case_code(o.name) or dental_cad.stem(o.name or "")
        if cfg["sla_raft_label_teeth"] and dental_cad.kind_of(o.name, o.mesh) == "crown":
            code = dental_cad.case_code(o.name)
            if code:
                return code
        return o.name if cfg["sla_raft_label"] else ""

    def _repair_in_worker(self, mesh, mode: str, args: tuple = ()):
        """A repair of ``mesh`` (mesh_tools.repair_job) in a worker process while the window waits responsive;
        here when there is no pool. Returns (mesh, report, watertight) - the same mesh object when unchanged."""
        from .. import mesh_tools

        def run():
            from concurrent.futures.process import BrokenProcessPool
            from .. import parallel
            ex = parallel.pool()
            if ex is not None:
                try:
                    return ex.submit(mesh_tools.repair_job, mesh.vertices, mesh.faces, mesh.name, mode, args).result()
                except (BrokenProcessPool, RuntimeError):
                    pass                         # the pool ended: here instead
            return mesh_tools.repair_job(mesh.vertices, mesh.faces, mesh.name, mode, args)
        v, f, rep, ok, same = self._in_background(run)
        return (mesh if same else Mesh(v, f, mesh.name)), rep, ok

    def _in_background(self, fn):
        """Run ``fn()`` on a background thread and return its result; meanwhile the window keeps repainting
        and stays 'responding' (clicks and keys wait until it is done)."""
        if not self.async_supports:
            return fn()
        from .worker import Task
        box = {}

        def work(progress, cancelled):
            try:
                box["result"] = fn()
            except Exception as exc:          # handed back to the caller, on the window's thread
                box["error"] = exc
                raise

        task = Task(work, self)
        loop = QEventLoop()
        task.finished.connect(loop.quit)
        task.start()
        if not task.isFinished():
            loop.exec(QEventLoop.ExcludeUserInputEvents)
        task.wait()
        task.deleteLater()
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def _support_key(self, o: SceneObject, cfg):
        # the joints between rafts are built apart: their settings rebuild no part's supports
        keys = sorted(k for k in cfg.values if k.startswith("sla_") and not k.startswith(("sla_layer", "sla_raft_join")))
        # the turn about Z is left out: the structure is kept in the part's own coordinates and turns with it
        # (a flat plate makes a turned structure as good as a new one), so turning a part - by hand or by
        # the auto layout - rebuilds nothing
        # the height above the plate and the mesh itself are in it: a part lifted with Move to... got its
        # old structure floating under it, and a repaired / closed mesh kept the one built on the open one
        # (rounded, and -0.0 made 0.0: a turn by exactly 90 degrees left -1e-17 here on Windows, whose bytes
        # differ from 0.0, and the supports were rebuilt)
        return (o.uid, o.support_points.tobytes(), (np.round(o.turn_free_matrix(), 5) + 0.0).tobytes(),
                tuple(cfg[k] for k in keys), tuple(sorted(o.settings.items())), o.name,
                round(float(o.z), 4), id(o.mesh), id(o.mesh.vertices))

    def _support_preview_async(self, o: SceneObject, cfg) -> Mesh | None:
        """The support structure to draw now: the finished one, or - while a changed one is built in the
        background - the one drawn so far; the view gets the new one when it is ready, so the window never
        waits for a support build (a big jaw model took ~1 s)."""
        if not self._shows_supports(o) or len(o.support_points) == 0:
            return None
        key = self._support_key(o, cfg)
        hit = self._support_cache.get(o.uid)
        if hit is not None and hit[0] == key:
            return hit[1]
        twin = self._twin_supports(o, key)
        if twin is not None:
            return twin[1]
        if not self.async_supports:
            return self._support_preview(o, cfg)
        self._queue_support_build(o, cfg, key)
        return hit[1] if hit is not None else None

    def _twin_supports(self, o: SceneObject, key):
        """A copy's supports from the part it was copied from: a duplicate (or a copy made by Multiply,
        Fill the plate or undo) has the same mesh, points, turn and settings, so its support structure -
        kept in the part's own coordinates - is the same; it is taken over instead of built again (48
        duplicated crowns once rebuilt 24 support structures in the background, and the window lagged)."""
        tail = key[1:]
        meshes = {x.uid: x.mesh for x in self.objects}
        for uid, entry in self._support_cache.items():
            if uid != o.uid and entry[0][1:] == tail and meshes.get(uid) is o.mesh:
                entry = (key, entry[1], dict(entry[2]) if entry[2] else entry[2])
                self._support_cache[o.uid] = entry
                self._sup_pending.pop(o.uid, None)
                return entry
        return None

    def _queue_support_build(self, o: SceneObject, cfg, key):
        running = getattr(self, "_sup_running", None) or ()
        if (o.uid, key) in running or self._sup_pending.get(o.uid, (None,))[0] == key:
            return                                   # already on its way
        ocfg = o.config(cfg)
        # raised as the slicer raises it: by the plate's raft (a part's own raft thickness only changes its raft,
        # its feet stand on it) - at its own, the tips ended short of the model or inside it, in the print too
        lift = self._lift(o, cfg)
        world, geo = self._support_geometry(o, lift)
        label = self._raft_label_text(o, ocfg)
        if label:
            from ..mesh_tools import text_polygons
            try:
                text_polygons(label[:24], 2.0)           # the code's letters, made here on the main thread
            except Exception:
                pass
        self._sup_pending[o.uid] = (key, world, ocfg, o.world_support_points(lift), dict(geo), label,
                                    self._display_matrix(o), geo, o.plate_frame())
        self._start_support_build()

    def _start_support_build(self):
        if getattr(self, "_sup_task", None) is not None or not self._sup_pending:
            return
        while self._sup_pending:
            uid = next(iter(self._sup_pending))
            entry = self._sup_pending.pop(uid)
            o = next((x for x in self.objects if x.uid == uid), None)
            twin = self._twin_supports(o, entry[0]) if o is not None else None
            if twin is None:
                break
            if self._shows_supports(o) and len(o.support_points):     # a copy built already: show it
                self.viewer.set_object_supports(uid, twin[1])
                self._update_support_info()
            entry = None
        if entry is None:
            return
        from .. import parallel
        batch = [(uid, entry)]
        quick = lambda e: sla_supports.has_structure(e[1], e[2], e[3])      # only its raft to build
        slicing = self.task is not None and self.task.isRunning()
        # not while a slice runs (it would step aside at once, again and again, and load the workers it needs)
        if self._sup_pending and quick(entry) and not slicing and not parallel.busy() \
                and self._prefetch_outlines(uid, entry):
            return                                   # the parts' outlines first, on every core; then the rafts
        if self._sup_pending and not slicing and not parallel.busy() and parallel.pool() is not None \
                and not quick(entry):
            # more parts waiting (a setting changed for the whole plate): build them on every core at once;
            # parts whose structure is built already (a raft change) are finished here, quickly, and copies
            # wait for their original's supports (they take them over, nothing is built twice)
            meshes = {x.uid: x.mesh for x in self.objects}
            shapes = {(entry[0][1:], id(meshes.get(uid)))}
            for other in list(self._sup_pending):
                if len(batch) >= 64:
                    break
                e2 = self._sup_pending[other]
                shape = (e2[0][1:], id(meshes.get(other)))
                if quick(e2) or shape in shapes:
                    continue
                o2 = next((x for x in self.objects if x.uid == other), None)
                del self._sup_pending[other]
                if o2 is not None and self._twin_supports(o2, e2[0]) is not None:
                    if self._shows_supports(o2) and len(o2.support_points):
                        self.viewer.set_object_supports(other, self._support_cache[other][1])
                    continue
                shapes.add(shape)
                batch.append((other, e2))
        if len(batch) > 1:
            self._start_support_batch(batch)
            return
        key, world, ocfg, pts, geo, label, disp, shared, frame = entry

        def work(progress, cancelled):
            owners = {}
            mesh, _ = sla_supports.build_supports(world, ocfg, pts, owners=owners, cache=geo, label=label,
                                                  label_frame=frame)
            local = mesh.transform(np.linalg.inv(disp)) if len(mesh.faces) else None
            return uid, key, local, owners, geo

        from .worker import Task
        task = Task(work, self)
        self._sup_task, self._sup_running = task, {(uid, key)}
        task.succeeded.connect(lambda res, shared=shared: self._support_built(res, shared))
        task.failed.connect(lambda _msg: self._support_build_done())
        self._release_when_ended(task)
        task.start()

    def _prefetch_outlines(self, uid, entry) -> bool:
        """A raft change to a type made from the parts' outlines (tiny, solid lite, code raft): the parts
        whose outline is not worked out yet get it on every core at once, then their rafts are finished one
        by one from what is kept (each part's outline in turn held up the first such change ~2.4 s)."""
        from .. import parallel
        waiting = [(uid, entry)] + list(self._sup_pending.items())
        todo, seen = [], set()
        for _uid, e in waiting:
            world, ocfg = e[1], e[2]
            if id(world) not in seen and id(world) not in self.__dict__.get("_outline_failed", ()) \
                    and sla_supports.needs_outline(world, ocfg):
                seen.add(id(world))
                todo.append(world)
        if len(todo) < 2 or parallel.pool() is None:
            return False
        self._sup_pending = {uid: entry, **self._sup_pending}     # this one is built after, as the others

        def work(progress, cancelled):
            return parallel.run_chunks(sla_supports.outline_job, [(Mesh(m.vertices, m.faces, m.name),) for m in todo],
                                       cancelled=cancelled, weights=[len(m.faces) + 1 for m in todo])

        def done(results):
            for key, shape in results:
                sla_supports.keep_outline(key, shape)
            self._support_build_done()

        from .worker import Task
        task = Task(work, self)
        self._sup_task, self._sup_running = task, set()
        def failed(_msg):                            # not tried again for these parts: built one by one
            self.__dict__.setdefault("_outline_failed", set()).update(id(m) for m in todo)
            self._support_build_done()

        task.succeeded.connect(done)
        task.failed.connect(failed)
        self._release_when_ended(task)
        task.start()
        return True

    def _start_support_batch(self, batch):
        """Several parts' supports at once in the worker pool; each part is shown as the batch ends."""
        from .. import parallel
        from ..mesh_tools import text_polygons
        args = []
        for uid, (key, world, ocfg, pts, geo, label, disp, shared, frame) in batch:
            k = (label[:24], 2.0, "")
            texts = None
            if label:                                # made here, now (fonts need the window's thread): a worker
                try:                                 # without them leaves the code - and its tab - out
                    texts = {k: text_polygons(label[:24], 2.0)}
                except Exception:
                    texts = None
            args.append((world, ocfg, pts, label, frame, disp, texts))

        def slicing():
            t = getattr(self, "task", None)
            return t is not None and t.isRunning()

        def work(progress, cancelled):
            # heavy parts first spread best over the cores: the pool keeps the input order in its results. A
            # slice started meanwhile goes first: the parts not started yet step out of its way (it waited
            # behind them - "slicing got very long") and are built again after
            return parallel.run_chunks(sla_supports.build_part, args, cancelled=lambda: cancelled() or slicing(),
                                       weights=[len(a[0].faces) + 1 for a in args])

        def stepped_aside(msg):
            if not msg:                              # stepped aside (a slice): waiting again - a newer request wins
                for uid, entry in batch:
                    self._sup_pending.setdefault(uid, entry)
            # a real failure is not tried again and again (as a single build that fails)
            self._support_build_done()

        def done(results):
            self._sup_batching = True                # each part as one build; the next starts after all
            try:
                for (uid, entry), (local, owners) in zip(batch, results):
                    if "_error" in owners:           # as a failed build of one part: nothing kept for it
                        continue
                    made = owners.pop("_structure", None)
                    if made is not None:             # a raft change next is finished here, quickly
                        sla_supports.keep_structure(*made)
                    self._support_built((uid, entry[0], local, owners, {}), entry[7])
            finally:
                self._sup_batching = False
                # always: left set, no support or raft build would ever start again (the window looked stuck)
                self._support_build_done()

        from .worker import Task
        task = Task(work, self)
        self._sup_task, self._sup_running = task, {(uid, entry[0]) for uid, entry in batch}
        task.succeeded.connect(done)
        task.failed.connect(stepped_aside)
        self._release_when_ended(task)
        task.start()

    def _release_when_ended(self, task):
        """A support build whose thread has ended is never left marked as running: its result handler always
        lets go of it, but should that not happen (an error before, a cancelled build that sends no result),
        nothing would ever build supports or a raft again - the window looked stuck (seen on Windows)."""
        def check():
            if getattr(self, "_sup_task", None) is task:
                self._support_build_done()
        task.finished.connect(lambda: self._later(0, check))

    def _support_build_done(self):
        task, self._sup_task, self._sup_running = getattr(self, "_sup_task", None), None, None
        if task is not None:
            task.wait()
            task.deleteLater()
        self._later(0, self._start_support_build)

    def _support_built(self, res, shared: dict):
        try:
            uid, key, local, owners, geo = res
            for k, v in geo.items():                     # keep the indexes it built for the next build
                shared.setdefault(k, v)
            self._support_cache[uid] = (key, local, owners)
            o = next((x for x in self.objects if x.uid == uid), None)
            if o is not None and self._shows_supports(o) and len(o.support_points):
                cfg = self.settings.config()
                if self._support_key(o, cfg) == key:
                    self.viewer.set_object_supports(uid, local)
                    self._update_support_info()
                    self._schedule_joints()
        finally:
            # always (an error above left the build marked running for good: no support build again)
            if not getattr(self, "_sup_batching", False):
                self._support_build_done()

    def _built_supports(self, o: SceneObject, cfg):
        """The model's support structure as far as it is built: the finished one, else - while the
        background builds it - none (the estimate and hover use what exists; they never wait)."""
        if not self.async_supports:
            return self._support_preview(o, cfg)
        if not self._shows_supports(o) or len(o.support_points) == 0:
            return None
        hit = self._support_cache.get(o.uid)
        return hit[1] if hit is not None and hit[0] == self._support_key(o, cfg) else None

    def wait_supports(self, timeout: float = 120.0):
        """Wait until the work started in the background - support builds, collision maps - has finished,
        and run the collision check it was waiting for (tests, before saving)."""
        import time as _time
        end = _time.monotonic() + timeout
        while (getattr(self, "_sup_task", None) is not None or self._sup_pending
               or getattr(self, "_colmap_task", None) is not None or self.__dict__.get("_close_task") is not None) and _time.monotonic() < end:
            QApplication.processEvents(QEventLoop.AllEvents, 50)
            _time.sleep(0.005)
        if self._collision_timer.isActive():
            self._collision_timer.stop()
            self._check_collisions()
            if self.__dict__.get("_close_task") is not None:       # its close look, and the check after it
                self.wait_supports(max(0.0, end - _time.monotonic()))

    def _support_preview(self, o: SceneObject, cfg) -> Mesh | None:
        """Support structure in the object's own coordinates (cached; moving the object keeps it valid)."""
        if not self._shows_supports(o) or len(o.support_points) == 0:
            return None
        key = self._support_key(o, cfg)
        hit = self._support_cache.get(o.uid)
        if hit is not None and hit[0] == key:
            return hit[1]
        twin = self._twin_supports(o, key)
        if twin is not None:
            return twin[1]
        lift = self._lift(o, cfg)
        cfg = o.config(cfg)                    # the model's own support settings, if any
        disp = self._display_matrix(o)
        world, geo = self._support_geometry(o, lift)
        owners = {}
        mesh, _ = sla_supports.build_supports(world, cfg, o.world_support_points(lift), owners=owners, cache=geo,
                                              label=self._raft_label_text(o, cfg), label_frame=o.plate_frame())
        local = mesh.transform(np.linalg.inv(disp)) if len(mesh.faces) else None
        self._support_cache[o.uid] = (key, local, owners)
        return local

    def _support_geometry(self, o: SceneObject, lift: float):
        """The raised model in bed coordinates and its ray / underside indexes, kept until the model
        moves or turns, so adding or removing one support does not redo them."""
        key = (id(o.mesh), o.world_matrix().tobytes(), lift)
        cache = self.__dict__.setdefault("_geometry_cache", {})
        hit = cache.get(o.uid)
        if hit is None or hit[0] != key:
            world = o.mesh.transform(o.world_matrix()).translated([0, 0, lift])
            hit = (key, world, {})
            cache[o.uid] = hit
        return hit[1], hit[2]

    def _drop_supports(self, o: SceneObject):
        o.__dict__.pop("learned_points", None)
        if o.__dict__.pop("marked_points", None) is not None:
            self._show_marks()
        if o.support_points is not None:
            o.support_points = None
            self.status.setText(tr("supports_cleared"))

    def _set_learned(self, o: SceneObject, world_points, lift: float):
        """Remember which of a part's supports the learned rules added (green dots), in its own frame."""
        pts = np.asarray(world_points, dtype=np.float64).reshape(-1, 3)
        if not len(pts):
            o.__dict__.pop("learned_points", None)
            return
        m = o.world_matrix()
        o.__dict__["learned_points"] = (pts - [0, 0, lift] - m[:3, 3]) @ np.linalg.inv(m[:3, :3]).T

    def _learned_world(self, o: SceneObject, lift: float):
        """The learned supports the part still has (one removed by hand loses its dot), as drawn now."""
        local = o.__dict__.get("learned_points")
        if local is None or not len(local) or o.support_points is None or not len(o.support_points):
            return None
        sp = np.asarray(o.support_points, dtype=np.float64)
        still = np.array([bool(np.any(np.all(np.abs(sp - p) < 1e-5, axis=1))) for p in local])
        if not still.any():
            return None
        m = o.world_matrix()
        return local[still] @ m[:3, :3].T + m[:3, 3] + [0, 0, lift]

    def _show_learned(self):
        if not hasattr(self, "viewer") or not hasattr(self.viewer, "set_learned"):
            return
        cfg = self.settings.config()
        dots = {}
        for o in self.objects:
            if o.role == "cutter" or not self._shows_supports(o):
                continue
            w = self._learned_world(o, self._lift(o, cfg))
            if w is not None:
                dots[o.uid] = w
        self.viewer.set_learned(dots)

    def _set_marks(self, o: SceneObject, world_points, lift: float):
        """Keep a part's unsupported high overhang points (red marks), in its own frame like its supports."""
        pts = np.asarray(world_points, dtype=np.float64).reshape(-1, 3)
        if not len(pts):
            o.__dict__.pop("marked_points", None)
            return
        m = o.world_matrix()
        o.__dict__["marked_points"] = (pts - [0, 0, lift] - m[:3, 3]) @ np.linalg.inv(m[:3, :3]).T

    def _marks_world(self, o: SceneObject, lift: float):
        local = o.__dict__.get("marked_points")
        if local is None or not len(local):
            return None
        m = o.world_matrix()
        return local @ m[:3, :3].T + m[:3, 3] + [0, 0, lift]

    def _show_marks(self):
        """The red marks of every part, where it is drawn now (they follow the part when it moves)."""
        if not hasattr(self, "viewer"):
            return
        cfg = self.settings.config()
        marks = {}
        for o in self.objects:
            if o.role == "cutter" or not self._shows_supports(o):
                continue
            w = self._marks_world(o, self._lift(o, cfg))
            if w is not None:
                marks[o.uid] = w
        self.viewer.set_marks(marks)
        n = sum(len(p) for p in marks.values())
        btn = getattr(self, "sup_marks_btn", None)
        if btn is not None:
            btn.setText(tr("sup_all_marks").format(n))
            btn.setVisible(n > 0)

    def support_all_marks(self, undo: bool = True) -> int:
        """Every red mark gets its support at once (selected models' only, when some are selected) - one Ctrl+Z.
        Returns how many were added."""
        targets = [o for o in (self.selected_objects() or self.objects)
                   if o.role != "cutter" and len(o.__dict__.get("marked_points", ()))]
        if not targets:
            return 0
        if undo:
            self._push_undo()
        self._ensure_supports_enabled()
        cfg = self.settings.config()
        added = 0
        for o in targets:
            lift = self._lift(o, cfg)
            p = self._marks_world(o, lift)
            if o.support_points is None:
                o.support_points = np.zeros((0, 3))
            o.set_world_support_points(np.vstack([o.world_support_points(lift), p]), lift)
            added += len(p)
            o.__dict__.pop("marked_points", None)
        self._objects_changed(refresh_list=False)
        self._show_marks()
        self.status.setText(tr("sup_all_marks_done").format(added))
        return added

    def _on_mark_picked(self, uid, index: int):
        """A red mark clicked: a support goes there (the user decided this overhang needs one)."""
        o = next((x for x in self.objects if x.uid == uid), None)
        local = None if o is None else o.__dict__.get("marked_points")
        if local is None or not (0 <= index < len(local)):
            return
        self._push_undo()
        self._ensure_supports_enabled()
        lift = self._lift(o)
        p = self._marks_world(o, lift)[index]
        if o.support_points is None:
            o.support_points = np.zeros((0, 3))
        o.set_world_support_points(np.vstack([o.world_support_points(lift), p[None, :]]), lift)
        o.__dict__["marked_points"] = np.delete(local, index, axis=0)
        self._objects_changed(refresh_list=False)
        self._show_marks()
        left = sum(len(x.__dict__.get("marked_points", ())) for x in self.objects)
        self.status.setText(tr("sup_mark_added").format(left))

    def _support_targets(self) -> list[SceneObject]:
        return self.selected_objects() or list(self.objects)

    def generate_supports(self):
        if not self.objects:
            return
        self._long(True)
        try:
            self._generate_supports()
        finally:
            self._long(False)

    def _generate_supports(self):
        self._push_undo()
        self._ensure_supports_enabled()
        cfg = self.settings.config()
        chosen = self.selected_objects()
        skipped = 0
        upside = []                               # parts whose fitting surface faces the plate
        jobs = []
        for o in self._support_targets():
            if o.role == "cutter":
                continue
            if o.direct:
                if not chosen:               # the whole plate: parts printed on the plate stay as they are
                    skipped += 1
                    continue
                o.direct = False             # supports asked for this very part: it leaves the plate
            jobs.append((o, o.mesh, o.world_matrix().copy()))

        # the part's own settings (a crown's or a model's preset) with the density and angle learned from earlier
        # edits on top: laid under them, the preset replaced what was learned and dental parts never got it
        ocfgs = [self.assistant.learned_config(o.config(cfg)) for o, _m, _x in jobs]
        lifts = [self._lift(o, cfg) for o, _m, _x in jobs]
        # what was learned from the user's own corrections, per part type (support_learning): extra / fewer
        # points where they always add / remove them - shown green, the settings on screen untouched
        from .. import support_learning
        rules = [self.assistant.support_rules(support_learning.model_key(ocfg)) for ocfg in ocfgs]

        def work():
            # each part's support points on every core at once (the worker pool), off the window's thread (a jaw
            # model takes ~0.5 s); the window waits without input meanwhile
            from .. import parallel
            if parallel.busy():                      # behind a (pre-)slice it would wait: here, as before
                return [(*support_learning.points_job(mesh, matrix, lift, ocfg, rule), ocfg)
                        for (_o, mesh, matrix), lift, ocfg, rule in zip(jobs, lifts, ocfgs, rules)]
            # the geometry only: the mesh carries the view's picking tables (~3x its size) to the workers otherwise
            got = parallel.run_chunks(support_learning.points_job,
                                      [(Mesh(mesh.vertices, mesh.faces, mesh.name), matrix, lift, ocfg, rule)
                                       for (_o, mesh, matrix), lift, ocfg, rule in zip(jobs, lifts, ocfgs, rules)],
                                      weights=[len(mesh.faces) + 1 for _o, mesh, _x in jobs])
            return [(pts, report, ocfg) for (pts, report), ocfg in zip(got, ocfgs)]

        results = self._in_background(work) if jobs else []
        marked_total = 0
        learned_added = learned_removed = 0
        for (o, _mesh, _matrix), lift, (pts, report, ocfg) in zip(jobs, lifts, results):
            n_new = int(report.get("learned_added", 0) or 0)
            learned_removed += int(report.get("learned_removed", 0) or 0)
            new_pts = pts[len(pts) - n_new:] if n_new else np.zeros((0, 3))
            keep = sla_supports.drop_keepout(pts, o.world_keepout(lift))
            if len(keep) != len(pts) and n_new:      # a keep-out zone took some: the learned rows by position
                kept = {tuple(np.round(p, 6)) for p in keep}
                new_pts = np.array([p for p in new_pts if tuple(np.round(p, 6)) in kept]).reshape(-1, 3)
            o.set_world_support_points(keep, lift)
            self._set_learned(o, new_pts, lift)
            learned_added += len(new_pts)
            marks = sla_supports.drop_keepout(np.asarray(report.get("marked", np.zeros((0, 3)))).reshape(-1, 3),
                                              o.world_keepout(lift)) if len(report.get("marked", ())) else np.zeros((0, 3))
            self._set_marks(o, marks, lift)
            marked_total += len(marks)
            if report.get("points", 0) >= 4 and report["fit_dropped"] > 0.4 * report["points"]:
                upside.append(o.name or "model")
                self._fit_down.add(o.uid)
            else:
                self._fit_down.discard(o.uid)
            o.__dict__["support_session"] = {"auto": len(o.support_points), "added": [], "removed": 0,
                                             "threshold": ocfg["support_angle"],
                                             # where it was corrected (support_learning): (zone, gap) of each
                                             # support added / removed by hand
                                             "model": support_learning.model_key(ocfg), "part": o.name or o.uid,
                                             "zone_adds": [], "zone_removes": []}
        self._objects_changed(refresh_list=False)
        msg = tr("sup_generated_hint") + (" " + tr("sup_skipped_direct").format(skipped) if skipped else "")
        if upside:
            msg = "⚠ " + tr("fit_faces_plate").format(", ".join(upside[:3]) + ("…" if len(upside) > 3 else "")) + " " + msg
        if learned_added or learned_removed:
            what = ([tr("sup_learned_added").format(learned_added)] if learned_added else []) + \
                   ([tr("sup_learned_removed").format(learned_removed)] if learned_removed else [])
            msg = tr("sup_learned_applied").format(", ".join(what)) + " " + msg
        if marked_total:
            msg = "⚠ " + tr("sup_marked").format(marked_total, f"{cfg['sla_jaw_zone']:g}") + " " + msg
        if any(c["sla_elevation"] < 0.5 for c in ocfgs):
            # no room under the parts: the points are there but no support can stand under them
            msg = "⚠ " + tr("sup_no_height") + " " + msg
        self.status.setText(msg)
        self._show_marks()
        self._show_learned()
        if jobs and self.auto_complete_box.isChecked():
            # the lab: after Auto-generate, the red marks and the islands get their supports by themselves too
            # (two clicks they made every time) - in the same Ctrl+Z as the generation
            n_marks = self.support_all_marks(undo=False) if marked_total else 0
            self._auto_islands(n_marks, rounds=2)

    def _auto_islands(self, n_marks: int, rounds: int, added_before: int = 0):
        """After Auto-generate: slice the plate in the background, put a support under every island it finds,
        and check once more (a new support can leave a smaller island of its own)."""
        try:
            cfg = self.settings.config()
            models = [o for o in self.objects if o.role != "cutter"]
            if cfg["technology"] != "sla" or cfg["sla_process"] == "polyjet" or not models:
                return
            meshes, kw = self._sla_inputs(models)
        except Exception:
            return
        self.status.setText(tr("auto_islands_checking").format(n_marks))
        self._auto_islands_running = True
        self._closed_during_check = False
        # the plate as checked: an undo or any edit meanwhile, and the islands found belong to another plate
        token = (len(self._undo), id(self._undo[-1]) if self._undo else None)

        # the parts' raised meshes here (cheap); their ray casters are built in the background with the check,
        # only for parts an island is over - built on the window's thread they held it 1.2-1.9 s
        parts = [(o.world_bounds(), *self._support_geometry(o, self._lift(o, cfg))) for o in models
                 if o.role != "cutter" and not o.direct]

        def work(progress, cancelled):
            # in a worker process: here, in the window's process, it held the window (orbiting stuttered)
            from .. import parallel
            ex = parallel.pool()
            res = None
            if ex is not None:
                from concurrent.futures import TimeoutError as _Wait
                try:
                    fut = ex.submit(sla.island_check, meshes, cfg, kw)
                    while res is None:
                        try:
                            res = fut.result(timeout=0.1)
                        except _Wait:
                            if cancelled():          # the program closing: it stops waiting at once
                                fut.cancel()
                                raise InterruptedError
                except InterruptedError:
                    raise
                except Exception:
                    # the pool ended (the program closing, or a worker lost): no check here in its place - run
                    # in this thread while the program shut down it crashed it (Windows, 0xC0000409); the print
                    # check after the next slice still finds any island
                    raise InterruptedError
            if res is None:                      # single-process mode: the check in this thread, as before
                if cancelled() or parallel._final or sys.is_finalizing():
                    raise InterruptedError
                res = sla.island_check(meshes, cfg, kw)
            n, pts = res
            if n:
                for b, world, geo in parts:
                    near = any(b[0, 0] - 0.5 <= p[0] <= b[1, 0] + 0.5 and b[0, 1] - 0.5 <= p[1] <= b[1, 1] + 0.5
                               for p in pts)
                    if near and "caster" not in geo:
                        geo["caster"] = sla_supports.caster_for(world)
            return n, pts

        def finished():
            """The check is over: a Slice pressed meanwhile starts now."""
            if self.__dict__.pop("_slice_after_islands", False):
                self._later(0, self.slice)

        def done(res):
            self._auto_islands_running = False
            n_islands, island_pts = res
            if token != (len(self._undo), id(self._undo[-1]) if self._undo else None):
                if self.__dict__.pop("_closed_during_check", False):
                    # the hole closing after loading ended meanwhile (Auto-generate pressed right after opening
                    # the file): the islands found were on the open mesh - checked again on the closed one
                    # (they were dropped, and the lab had to press Fix)
                    self._auto_islands(n_marks, rounds, added_before)
                    if getattr(self, "_auto_islands_running", False):
                        return
                finished()
                return                       # the plate changed meanwhile: Fix in the print check still works
            added = self.support_all_islands(undo=False, points=island_pts) if n_islands else 0
            total = added_before + added
            if n_islands and (not added or rounds <= 1) and not self.settings.config()["sla_island_pillars"]:
                # islands left that no support from the plate reaches (part of the model under them): the thin
                # pillars under islands take them, as Fix does - Auto-generate left one for the lab to Fix
                self.settings.set_value("sla_island_pillars", True)
            if added and rounds > 1:
                self._auto_islands(n_marks, rounds - 1, total)
                if not getattr(self, "_auto_islands_running", False):
                    finished()               # no next round started after all
                return
            self.status.setText(tr("auto_islands_done").format(n_marks, total))
            finished()

        def failed(*_a):
            self._auto_islands_running = False
            finished()

        task = Task(work, self)
        task.succeeded.connect(done)
        task.failed.connect(failed)
        self._auto_island_task = task
        _stop_island_checks_at_exit(task)
        task.start(QThread.LowPriority)

    RAFT_KEYS = ("sla_raft_type", "sla_raft_thickness", "sla_raft_margin", "sla_raft_area_ratio", "sla_raft_slope",
                 "sla_raft_bar_spacing", "sla_raft_bar_width", "sla_raft_group_reach", "sla_elevation",
                 "sla_raft_join", "sla_raft_join_mode", "sla_raft_join_width", "sla_raft_join_reach")
    PLATE_RAFT_KEYS = ("sla_raft_join", "sla_raft_join_mode", "sla_raft_join_width", "sla_raft_join_reach")

    def _schedule_joints(self):
        t = self.__dict__.get("_joints_timer")
        if t is None:
            t = self._joints_timer = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(120)
            t.timeout.connect(self._update_joints)
        t.start()

    def _update_joints(self):
        """Join all rafts into one piece: the joints between neighbouring rafts, from the rafts as built and
        the same parts the slicer uses (rafts joined; parts on the plate and feet with no raft kept clear of),
        worked out in the background (with many parts it froze the window ~1 s after every move)."""
        cfg = self.settings.config()
        if cfg["technology"] != "sla" or not cfg["support_enable"] or not cfg["sla_raft_join"]:
            self._joints_key = None
            self.viewer.set_joints(None)
            return
        items = []                                   # (kind, mesh, matrix, thickness)
        for o in self.objects:
            if o.role == "cutter":
                continue
            if o.direct:
                items.append(("block", o.mesh, o.world_matrix(), max(cfg["sla_raft_thickness"], 0.5)))
                continue
            if not self._shows_supports(o) or not len(o.support_points):
                continue
            hit = self._support_cache.get(o.uid)
            if hit is None or hit[1] is None:
                continue
            ocfg = o.config(cfg)
            m = self._display_matrix(o)
            if ocfg["sla_raft_type"] == "none" or ocfg["sla_raft_thickness"] <= 0:
                items.append(("block", hit[1], m, max(cfg["sla_raft_thickness"], 0.5)))
            else:
                items.append(("raft", hit[1], m, ocfg["sla_raft_thickness"]))
        params = (cfg["sla_raft_join_width"], cfg["sla_raft_join_reach"], cfg["sla_raft_join_mode"] in ("all", "nearest"),
                  cfg["sla_raft_join_mode"] == "nearest")
        key = (tuple((k, id(mesh), mat.tobytes(), t) for k, mesh, mat, t in items), params)
        if key == getattr(self, "_joints_key", None):
            return
        running = getattr(self, "_joints_task", None)
        if running is not None and running.isRunning():
            self._schedule_joints()                  # once the one on its way is done
            return
        self._joints_key = key
        cache = self.__dict__.setdefault("_outline_cache", {})

        def outline(kind, mesh, mat, t):
            ck = (kind, mat.tobytes(), t)
            got = cache.get(id(mesh))
            if got is not None and got[0] is mesh and got[1] == ck:    # the mesh itself kept: never a reused id
                return got[2]
            shape = sla_supports.raft_outline(mesh.transform(mat), t)
            cache[id(mesh)] = (mesh, ck, shape)
            return shape

        def work(progress, cancelled):
            outs, thick, block = [], [], []
            for kind, mesh, mat, t in items:
                shape = outline(kind, mesh, mat, t)
                if kind == "raft":
                    outs.append(shape)
                    thick.append(t)
                elif not shape.is_empty:
                    block.append(shape)
            from shapely.ops import unary_union
            blocked = unary_union(block) if block else None
            return sla_supports.raft_joints(outs, thick, params[0], params[1], obstacles=blocked,
                                            every_neighbour=params[2], nearest=params[3]), len(outs)

        def done(res):
            (joints, pieces), n = res
            live = {id(mesh) for _k, mesh, _m, _t in items}
            for k in [k for k in cache if k not in live]:
                cache.pop(k, None)
            if getattr(self, "_joints_key", None) != key:
                return                               # the plate changed meanwhile: the next one is on its way
            self.viewer.set_joints(joints)
            if pieces > 1 and n > 1:
                self.status.setText(tr("raft_join_pieces").format(pieces, cfg["sla_raft_join_reach"]))

        from .worker import Task
        task = self._joints_task = Task(work, self)
        task.succeeded.connect(done)
        task.start()
    def raft_menu(self):
        """Raft controls in one small window; every change shows on the supports right away."""
        from PySide6.QtWidgets import QDialog, QDialogButtonBox
        from .settings_panel import SettingRow
        dlg = getattr(self, "_raft_dialog", None)
        if dlg is not None:
            dlg.close()
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("raft_menu"))
        dlg.setMinimumWidth(420)
        lay = QVBoxLayout(dlg)
        note = QLabel(tr("raft_menu_note"))
        note.setObjectName("Faint")
        note.setWordWrap(True)
        lay.addWidget(note)
        rows = {}
        # models selected: the raft of those models only (their own settings, as Model settings); none: the
        # plate's. It always changed the plate - every model's raft - even from a model's right-click menu
        group = [o for o in self.selected_objects() if o.role != "cutter"]
        if group:
            dlg.setWindowTitle(tr("raft_menu") + " · " + (group[0].name if len(group) == 1 else tr("group_n").format(len(group))))
            note.setText(tr("raft_menu_selected").format(len(group)))

        def view_cfg():
            cfg = self.settings.config()
            return group[0].config(cfg) if group else cfg

        def fill():
            from ..settings import raft_key_applies
            cfg = view_cfg()
            for key, row in rows.items():                # only what the chosen raft type uses
                row.setVisible(raft_key_applies(key, cfg))

        def changed(key, value):
            self._ensure_supports_enabled()
            self._remember_raft(key, value, for_models=bool(group))   # picked here too: the next plate's raft
            if group and key not in self.PLATE_RAFT_KEYS:
                self._push_undo()
                for o in group:
                    o.settings[key] = value          # the support mesh is rebuilt from the model's own settings
                if key == "sla_raft_type":
                    # a raft chosen for parts on the plate / with no supports yet: they get supports and the raft
                    self._generate_for(self._needs_supports(group))
            else:
                self.settings.set_value(key, value)
            fill()
            self._objects_changed(refresh_list=False)

        def reset(k):
            if group and k not in self.PLATE_RAFT_KEYS:
                self._push_undo()
                for o in group:
                    o.settings.pop(k, None)          # back to the plate's raft
                self._objects_changed(refresh_list=False)
            else:
                self.settings.set_value(k, self.settings.base_config()[k])
            dlg.close()
            self.raft_menu()
        cfg = view_cfg()
        for key in self.RAFT_KEYS:
            own = (key in group[0].settings) if group and key not in self.PLATE_RAFT_KEYS else key in self.settings.overrides
            row = SettingRow(SCHEMA_BY_KEY[key], cfg[key], own, cfg, staged=True)
            row.changed.connect(changed)
            if not group:
                row.applied.connect(self.apply_setting)
            row.reset.connect(reset)
            lay.addWidget(row)
            rows[key] = row
        fill()
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText(tr("close"))
        buttons.rejected.connect(dlg.close)
        lay.addWidget(buttons)
        self._raft_dialog = dlg
        dlg.show()

    def manual_supports(self):
        """Start the selected models (or all) with no supports, then place each one by clicking."""
        targets = [o for o in self._support_targets() if not o.direct and o.role != "cutter"]
        if not targets:
            return
        self._push_undo()
        self._ensure_supports_enabled()
        for o in targets:
            o.support_points = np.zeros((0, 3))
            o.__dict__.pop("support_session", None)
        self._objects_changed(refresh_list=False)
        self._set_pick_mode("add")
        self.status.setText(tr("sup_manual_hint"))

    def clear_supports(self):
        targets = [o for o in self._support_targets() if o.support_points is not None]
        if targets:
            self._push_undo()
            for o in targets:
                o.support_points = None
            self._objects_changed(refresh_list=False)

    def _ensure_supports_enabled(self):
        if not self.settings.config()["support_enable"]:
            self.settings.set_value("support_enable", True)

    def _set_pick_mode(self, mode):
        for b, m in ((self.sup_add_btn, "add"), (self.sup_remove_btn, "remove")):
            b.blockSignals(True)
            b.setChecked(mode == m)
            b.blockSignals(False)
        self.viewer.pick_mode = mode
        self.viewer.set_marker(None)
        self.viewer.set_highlight(None)
        self._hover_key = None
        self.viewer.setCursor(Qt.CrossCursor if mode else Qt.ArrowCursor)
        if mode:
            self.edit_bar.hide()
            self.status.setText(tr("sup_add_hint") if mode == "add" else tr("sup_remove_hint"))
            if mode == "remove" and not any(self._shows_supports(o) and len(o.support_points) for o in self.objects):
                self.status.setText(tr("sup_remove_none"))

    def _on_support_add(self, uid, point):
        o = next((x for x in self.objects if x.uid == uid), None)
        if o is None:
            return
        self._push_undo()
        self._ensure_supports_enabled()
        cfg = self.settings.config()
        lift = self._lift(o, cfg)
        # the click is on the drawn model, which is raised only once it has edited supports
        p = self._add_point(o, point, lift)
        if p is None:
            self._undo.pop()
            self.status.setText(tr("sup_add_no_underside"))
            return
        if o.support_points is None:
            o.support_points = np.zeros((0, 3))   # only the clicked support, no automatic ones
        pts = o.world_support_points(lift)
        o.set_world_support_points(np.vstack([pts, p[None, :]]), lift)
        session = o.__dict__.get("support_session")
        if session is not None:
            angle = self._surface_angle(o, p - [0, 0, lift])
            session["added"].append(angle)
            self._note_correction(o, session, p, pts, lift, added=True, angle=angle)
        self._objects_changed(refresh_list=False)
        self.status.setText(tr("sup_added_one"))

    def _add_point(self, o: SceneObject, point, lift: float):
        """Contact point (raised coordinates) for a click on the model: on the underside below the click."""
        p = np.asarray(point, dtype=float)
        if not self._shows_supports(o):
            p = p + [0, 0, lift]
        world, geo = self._support_geometry(o, lift)
        if "caster" not in geo:
            geo["caster"] = sla_supports.caster_for(world)
        return sla_supports.underside_contact(geo["caster"], p)

    def _on_support_rule_toggled(self, key: str, on: bool):
        self.assistant.set_support_rule(key, on)
        self._update_learned_note()

    def _on_support_rules_reset(self):
        if QMessageBox.question(self, tr("assistant"), tr("sup_rules_reset_q")) != QMessageBox.Yes:
            return
        self.assistant.reset_support_zones()
        self.assistant_panel.set_support_rules(self.assistant.support_zone_rows())
        self._update_learned_note()

    def _toggle_learned_supports(self, on: bool):
        self.assistant.set_support_zone_apply(on)
        self._update_learned_note()

    def learned_support_text(self, model: str) -> str:
        """One line: what "Generate supports" adds / removes for this part type from what it learned."""
        rules = self.assistant.support_rules(model)
        parts = []
        for zone in ("low", "rim", "inner"):
            r = rules.get(zone)
            if r:
                parts.append(tr("sup_rule_add" if r["kind"] == "add" else "sup_rule_remove")
                             .format(tr("sup_zone_" + zone), f"{r['gap']:.1f}"))
        if not parts:
            return ""
        return tr("sup_learned_note").format(tr("sup_model_" + model) if model != "other" else tr("sup_model_other"),
                                             "; ".join(parts), max(r["parts"] for r in rules.values()))

    def _update_learned_note(self):
        lab = getattr(self, "learned_sup_note", None)
        if lab is None:
            return
        from .. import support_learning
        try:
            o = (self.selected_objects() or list(self.objects) or [None])[0]
            cfg = self.settings.config()
            model = support_learning.model_key(o.config(cfg) if o is not None else cfg)
        except Exception:
            model = "other"
        text = self.learned_support_text(model) if self.learned_sup_box.isChecked() else ""
        lab.setText(text)
        lab.setVisible(bool(text))
        self.learned_sup_box.setVisible(bool(self.assistant.support_zone_rows()))

    def _note_correction(self, o: SceneObject, session: dict, p, others, lift: float, added: bool,
                         angle: float | None = None) -> None:
        """Where a support was added / removed by hand after "Generate supports": its zone on the part (crown
        rim, inside, where it starts ...) and how far the nearest other support was - what support_learning
        learns from. A support put on a wall teaches nothing (placed there for another reason)."""
        from .. import support_learning
        if "zone_adds" not in session:
            return
        if added and angle is not None and angle <= support_learning.WALL_DEG:
            return
        try:
            item = (self._zone_context(o, lift).zone(p), support_learning.nearest_gap(p, others))
        except Exception:
            return
        session["zone_adds" if added else "zone_removes"].append(item)

    def _zone_context(self, o: SceneObject, lift: float):
        """The part's zones seen from below (support_learning.Context), kept while it stays where it is."""
        from .. import support_learning
        key = (o.world_matrix().tobytes(), round(float(lift), 4), id(o.mesh))
        cache = self.__dict__.setdefault("_zone_ctx", {})
        hit = cache.get(o.uid)
        if hit is None or hit[0] != key:
            world = o.mesh.transform(o.world_matrix()).translated([0, 0, lift])
            hit = cache[o.uid] = (key, support_learning.Context(world))
        return hit[1]

    @staticmethod
    def _surface_angle(o: SceneObject, point) -> float:
        """Overhang angle (from vertical) of the model surface nearest to ``point`` (bed coordinates)."""
        mesh = o.mesh.transform(o.world_matrix())
        centers = mesh.triangles.mean(axis=1)
        k = int(np.argmin(((centers - point) ** 2).sum(axis=1)))
        nz = float(mesh.face_normals()[k, 2])
        return float(np.degrees(np.arcsin(np.clip(-nz, -1, 1))))

    def _support_under_ray(self, origin, direction):
        """(object, support index, highlight mesh in bed coordinates) of the support the ray touches first."""
        origin = np.asarray(origin, dtype=float)
        direction = np.asarray(direction, dtype=float)
        best = None
        cfg = self.settings.config()
        for o in self.objects:
            if not self._shows_supports(o) or len(o.support_points) == 0:
                continue
            local = self._built_supports(o, cfg)
            entry = self._support_cache.get(o.uid)
            if local is None or entry is None or len(entry) < 3:
                continue
            disp = self._display_matrix(o)
            inv = np.linalg.inv(disp)
            r = self.viewer._ray_mesh(inv[:3, :3] @ origin + inv[:3, 3], inv[:3, :3] @ direction, local)
            if r is None or (best is not None and r[0] >= best[0]):
                continue
            owners = entry[2]
            g = int(owners["faces"][r[1]])
            if g < 0:
                continue                      # raft or brace: shared, not one support
            group = owners["groups"][g]
            hit = origin + direction * r[0]
            pts = o.world_support_points(self._lift(o, cfg))
            k = min(group, key=lambda i: np.linalg.norm(pts[i, :2] - hit[:2])) if len(group) > 1 else group[0]
            mine = [i for i, grp in enumerate(owners["groups"]) if grp == (k,) or (len(grp) > 1 and grp == group)]
            mask = np.isin(owners["faces"], mine)
            part = Mesh(local.vertices, local.faces[mask]).transform(disp)
            best = (r[0], o, k, part)
        return None if best is None else best[1:]

    def _nearest_support(self, origin, direction):
        """(distance, object, index) of the support whose head or pillar passes closest to the view ray."""
        cfg = self.settings.config()
        origin = np.asarray(origin, dtype=float)
        direction = np.asarray(direction, dtype=float)
        direction = direction / (np.linalg.norm(direction) or 1.0)
        best = None
        t = np.linspace(0.0, 1.0, 12)[None, :, None]
        for o in self.objects:
            if not self._shows_supports(o) or len(o.support_points) == 0:
                continue
            pts = o.world_support_points(self._lift(o, cfg))
            foot = pts.copy()
            foot[:, 2] = 0.0
            # sample each support from the contact point down to the plate; the nearest sample to the ray wins
            samples = pts[:, None, :] + (foot - pts)[:, None, :] * t
            d = np.linalg.norm(np.cross(samples - origin, direction), axis=2).min(axis=1)
            d += np.linalg.norm(np.cross(pts - origin, direction), axis=1) * 0.15   # prefer the head
            k = int(np.argmin(d))
            if best is None or d[k] < best[0]:
                best = (float(d[k]), o, k)
        return best

    def _support_reach(self) -> float:
        cfg = self.settings.config()
        return max(1.5, cfg["sla_pillar_diameter"] * 1.5)

    def _on_support_hover(self, origin, direction, uid, point):
        """Remove mode: the support under the cursor turns red. Add mode: a dot where the support would touch.
        Mouse moves are coalesced: only the latest is handled, at most every ~30 ms."""
        self._hover_args = (origin, direction, uid, point)
        if not hasattr(self, "_hover_timer"):
            self._hover_timer = QTimer(self)
            self._hover_timer.setSingleShot(True)
            self._hover_timer.setInterval(30)
            self._hover_timer.timeout.connect(lambda: self._support_hover_now(*self._hover_args))
        if not self._hover_timer.isActive():
            self._hover_timer.start()

    def _support_hover_now(self, origin, direction, uid, point):
        mode = self.viewer.pick_mode
        if mode == "remove":
            found = self._support_under_ray(origin, direction)
            key = (found[0].uid, found[1]) if found else None
            if key != getattr(self, "_hover_key", None):       # only re-upload when another support is hit
                self._hover_key = key
                self.viewer.set_highlight(found[2] if found else None)
        elif mode == "add":
            o = next((x for x in self.objects if x.uid == uid), None)
            if o is None:
                self.viewer.set_marker(None)
                return
            lift = self._lift(o)
            p = self._add_point(o, point, lift)
            if p is not None and self._shows_supports(o):
                self.viewer.set_marker(p)
            elif p is not None:
                self.viewer.set_marker(p - [0, 0, lift])
            else:
                self.viewer.set_marker(None)

    def _on_support_remove(self, origin, direction):
        """Remove the one support the click touches, wherever on it (tip, pillar, branch or base)."""
        found = self._support_under_ray(origin, direction)
        if found is None:
            best = self._nearest_support(origin, direction)       # a near miss on a thin support
            if best is None or best[0] > self._support_reach():
                return
            _, o, k = best
        else:
            o, k, _ = found
        self._push_undo()
        self.viewer.set_highlight(None)
        self._hover_key = None
        self.status.setText(tr("sup_removed_one"))
        world = o.world_support_points(self._lift(o))
        o.support_points = np.delete(o.support_points, k, axis=0)
        session = o.__dict__.get("support_session")
        if session is not None:
            session["removed"] += 1
            if world is not None and k < len(world):
                self._note_correction(o, session, world[k], np.delete(world, k, axis=0),
                                      self._lift(o), added=False)
        self._objects_changed(refresh_list=False)

    def _show_support_count(self, count: int, tip: str) -> None:
        self.sup_info.setText(tr("sup_points").format(count))
        self.sup_info.setToolTip(tip)
        self.sup_info.setVisible(count > 0)

    def _update_support_info(self):
        sla_mode = self.viewer.technology == "sla" and self.settings.config()["sla_process"] != "polyjet"
        self.supports_card.setVisible(sla_mode)
        if not sla_mode:
            self._set_pick_mode(None)
            return
        counts = [len(o.support_points) for o in self.objects if o.support_points is not None]
        self._show_support_count(sum(counts), tr("sup_count").format(sum(counts)))
        self._update_learned_note()

    # ================================================================ settings
    @staticmethod
    def _plate_center(cfg) -> tuple[float, float]:
        x0, y0, x1, y1 = plate_rect(cfg)
        return (x0 + x1) / 2, (y0 + y1) / 2

    def _update_raft_view(self, cfg):
        tops = [c["sla_raft_thickness"] for c in [o.config(cfg) for o in self.objects if o.role != "cutter"]
                + [cfg] if c["sla_raft_type"] != "none"]
        raft = cfg["technology"] == "sla" and cfg["support_enable"] and bool(tops)
        self.viewer.set_raft_top(max(tops) if raft else 0.0)

    def _apply_printer(self):
        cfg = self.settings.config()
        self._update_raft_view(cfg)
        tech = cfg["technology"]
        rect = plate_rect(cfg)
        old = getattr(self, "_plate", None)
        self.viewer.set_bed(cfg["bed_x"], cfg["bed_y"], cfg["max_z"], tech, rect,
                            cfg["bed_shape"], cfg["bed_inner_diameter"],
                            (cfg["bed_dead_sector_start"], cfg["bed_dead_sector"]))
        if old is not None and old != rect:
            # new printer or plate: bring the models along to the new plate and frame it
            dx = (rect[0] + rect[2] - old[0] - old[2]) / 2
            dy = (rect[1] + rect[3] - old[1] - old[3]) / 2
            for o in self.objects:
                o.x += dx
                o.y += dy
            if out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=rect, region=plate_region(cfg)):
                self._arrange(cfg)
            self.viewer.view_preset("iso")
        self._plate = rect
        self.stat_material.set("—", tr("stat_resin") if tech == "sla" else tr("stat_filament"))
        self.export_btn.setToolTip(tr("export_sla") if tech == "sla" else tr("export_gcode"))
        gc = self._is_stratasys()                # takes jobs only through its own program
        self.send_btn.set_face("cube" if gc else "wifi", tr("gc_btn") if gc else tr("net_send_btn"))
        self.send_btn.setToolTip(tr("gc_tip") if gc else tr("fl_send_tip" if self._is_formlabs() else "net_send_tip"))
        self._update_export()
        self._update_overhang()
        self._objects_changed(refresh_list=False)

    def _update_overhang(self, *_):
        cfg = self.settings.config()
        self.viewer.set_overhang(self.overhang_btn.isChecked(), cfg["support_angle"])

    def _on_settings_changed(self):
        cfg = self.settings.config()
        self._schedule_joints()
        self._update_raft_view(cfg)
        b = self.viewer.bed
        if ((cfg["bed_x"], cfg["bed_y"], cfg["max_z"]) != b or cfg["technology"] != self.viewer.technology
                or (cfg["bed_shape"], cfg["bed_inner_diameter"]) != getattr(self.viewer, "bed_shape", ("rect", 0.0))
                or (cfg["bed_dead_sector_start"], cfg["bed_dead_sector"]) != getattr(self.viewer, "bed_sector", (0.0, 0.0))
                or plate_rect(cfg) != getattr(self, "_plate", None)):
            self._apply_printer()
        else:
            self._update_overhang()
            self._invalidate()
        fkey = (cfg["technology"], cfg["filament_count"], cfg["filament_colors"])
        if fkey != getattr(self, "_filament_view_key", None):      # model colours follow the filament list
            self._filament_view_key = fkey
            self._objects_changed()
        self._save_state()
        self._schedule_suggestions()
        if hasattr(self, "plate_badge"):                 # the plate's printer under its name (only that: cheap)
            self._badge_update()

    # FDM settings that only show in the toolpaths: their Apply slices
    FDM_SLICE_CATEGORIES = ("quality", "walls", "infill", "support", "adhesion", "filaments")

    def setting_action(self, key: str) -> str:
        """What a setting's Apply carries out on the models: 'supports' (generate the supports with it),
        'raft' (rebuild the raft under the supports), 'arrange' (lay the plate out again), 'slice' (its
        result only shows in the sliced layers) or 'save' (kept for the next slice / export)."""
        setting = SCHEMA_BY_KEY.get(key)
        if setting is None:
            return "save"
        cat = setting.category
        if key in ("arrange_spacing", "arrange_margin"):
            return "arrange"
        if self.settings.technology == "sla":
            if cat == "hollow" or key in ("sla_internal_supports", "sla_internal_spacing"):
                return "slice"
            if cat == "support":
                return "supports"
            if cat == "raft":
                return "raft"
            return "save"
        return "slice" if cat in self.FDM_SLICE_CATEGORIES else "save"

    def apply_setting(self, key: str):
        """A setting's own "Apply": that one setting was committed (and saved); now carry it out on the
        models, e.g. supports settings generate the supports, raft settings rebuild the raft, layout
        spacing re-arranges the plate, hollowing / infill slices so the honeycomb shows."""
        if self._settings_timer.isActive():
            self._settings_timer.stop()
        if getattr(self, "_scope_step", False):      # the selected models' own value: one Ctrl+Z with it
            self._scope_step = False
            held, self._undo_held = getattr(self, "_undo_held", False), True
            try:
                return self.apply_setting(key)
            finally:
                self._undo_held = held
        self._on_settings_changed()                  # stores the value (kept after a restart too)
        setting = SCHEMA_BY_KEY.get(key)
        name = setting_label(setting) if setting is not None else key
        action = self.setting_action(key)
        if action != "save" and not self.objects:
            self.status.setText(tr("applied_no_models").format(name))
            return
        if action == "supports":
            if self._keeps_points(key):
                # the support shape, tip or pillar size...: the parts' points stay (and any made by hand),
                # only their structures are built again - every part's points were worked out again first
                # (~4 s with the window held for 17 parts, to switch tree / pillar)
                self._ensure_supports_enabled()
                self._objects_changed(refresh_list=False)
            else:
                self.generate_supports()
            self.status.setText(tr("applied_supports").format(name))
        elif action == "raft" and self._scope_group() and key == "sla_raft_type" \
                and self._needs_supports(self._scope_group()):
            # the selected parts' raft: those on the plate or with no supports get supports and the raft
            self._generate_for(self._needs_supports(self._scope_group()))
            self._update_raft_view(self.settings.config())
            self.status.setText(tr("applied_raft").format(name))
        elif action == "raft":
            if not any(o.support_points is not None and len(o.support_points) for o in self.objects):
                self.generate_supports()             # a raft stands under supports
            else:
                self._ensure_supports_enabled()
                self._objects_changed(refresh_list=False)
            self._update_raft_view(self.settings.config())
            self.status.setText(tr("applied_raft").format(name))
        elif action == "arrange":
            self.arrange_objects()
            self.status.setText(tr("applied_arrange").format(name))
        elif action == "slice":
            if self.task is not None and self.task.isRunning():
                self.task.cancel()
                self.task.wait(5000)
            self.slice()
        else:
            self.status.setText(tr("applied_saved").format(name))

    def _restore_last_raft(self):
        """A new plate starts on the raft the user last chose (Solid lite, say) - it was only put back on the
        next start, so New project fell back to the plate's old raft (Solid)."""
        rt = str(self.store.value("last_raft_type", "") or "")
        if rt and self.settings.overrides.get("sla_raft_type") != rt:
            self.settings.set_value("sla_raft_type", rt)

    def _remember_raft(self, key, value, for_models: bool = False):
        """The raft type the user picks is kept as the default for the next plate, until they change it.
        Picked for some models only (their raft menu, or with models selected), the plate keeps its own - and
        every model added after it takes the picked one (see add_mesh): the plate stayed on Solid, and parts
        added after a Solid lite pick got Solid at Auto-generate. Set on the plate, that is what new models get."""
        if key == "sla_raft_type" and value:
            self.store.setValue("last_raft_type", str(value))
            self._new_model_raft = str(value) if for_models else ""

    def _save_state(self):
        s = self.store
        s.setValue("printer", self.settings.printer_id)
        s.setValue("material", self.settings.material_id or "")
        s.setValue("quality", self.settings.quality_id or "")
        s.setValue("overrides", json.dumps(self.settings.overrides))
        s.setValue("advanced", "true" if self.settings.show_advanced else "false")
        sections = {cat: sec.toggle.isChecked() for cat, sec in getattr(self.settings, "_sections", {}).items()}
        if sections and not self.settings.filter_text:
            s.setValue("expanded_sections", json.dumps({**self.settings._expanded, **sections}))
        s.sync()

    # ================================================================ slicing
    def _invalidate(self):
        if self.__dict__.get("_keep_result"):
            return                               # a slice's own island supports, taken over: the slice holds
        # the plate changed: a slice of the old plate that is done but not yet handed over must not come back
        # as the current one (its result was queued while the window was busy: Export wrote the old plate)
        self._plate_gen = self.__dict__.get("_plate_gen", 0) + 1
        if self.task is not None and self.task.isRunning():
            self.task.cancel()
            self.__dict__.pop("_send_after_slice", None)      # that slice will not finish: nothing to send
        self._schedule_preslice()
        had = self.result is not None
        if self.result is not None:
            self._last_result = self.result      # still exportable: "export" works in any state
        self.result = None
        self._update_export()
        self.viewer.set_toolpaths(None, 0.4)
        self.viewer.set_extra_meshes([])
        for tile in (self.stat_time, self.stat_material, self.stat_weight, self.stat_cost):
            tile.set("—")
        self.warn_label.hide()
        if not getattr(self, "_keep_checks", False):    # a Fix keeps the list: only the fixed line goes
            self.warn_box.hide()
            self.cup_fix_btn.hide()
        if had:
            self.status.setText(tr("dirty"))
        if self.viewer.mode == "preview":
            self.set_mode("prepare", slice_if_needed=False)

    def slice_or_cancel(self):
        if self.task is not None and self.task.isRunning():
            self.task.cancel()
            return
        self.slice()

    def slice(self):
        if not self.objects:
            self.status.setText(tr("no_models"))
            return
        # a setting changed a moment ago (a Fix turning island pillars on, a value typed): applied now, not
        # 0.2 s into this slice - its late arrival cancelled the slice, and Slice had to be pressed again
        if self._settings_timer.isActive():
            self._settings_timer.stop()
            self._on_settings_changed()
        # the island check after Auto-generate still running: stopped - this slice supports the islands itself
        # (it waited for the check, with no progress shown: the lab saw a pause, then a bar jumping to 100%)
        running = self.__dict__.get("_auto_island_task")
        if running is not None and running.isRunning():
            running.cancel()
            self._auto_islands_running = False
        self.__dict__.pop("_slice_after_islands", None)
        if self._closing_holes():
            # holes of a model just opened still being closed: the closed model replaces it when done, which
            # cancelled a slice started meanwhile (it showed "Ready", nothing sliced). Sliced as soon as it is
            # done, the bar showing what is happening meanwhile
            self._slice_after_close = True
            self.progress.setRange(0, 0)
            self.progress.show()
            self.progress_label.setText(tr("slice_after_close"))
            self.progress_label.show()
            return
        self._slice_after_close = False
        cfg = self.settings.config()
        outside = out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=plate_rect(cfg), region=plate_region(cfg))
        if outside:
            self.viewer.set_alert({o.uid for o in outside})      # pulse them red until arranged back
            QMessageBox.warning(self, tr("slice"), tr("out_of_bounds").format(", ".join(o.name for o in outside)))
            return
        models = [o for o in self.objects if o.role != "cutter"]
        if not models:
            self.status.setText(tr("no_models"))
            return
        if not self._confirm_supports(cfg, models):
            return
        self._collisions_now()
        if getattr(self, "_collision_pairs", None):
            ans = QMessageBox.warning(self, tr("collision_title"), getattr(self, "_collision_text", self.collision_label.text()) + "\n\n" + tr("collision_slice_q"),
                                      QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return
        cfg = self.settings.config()
        self._learn_from_scene(cfg)
        meshes, kw = self._sla_inputs(models)
        cutters = kw["cutters"]
        name = self.objects[0].name or "print"
        pre = self._pre_task if self._pre_task is not None and self._pre_task.isRunning() else None
        # "Then support the marks and islands too": islands this slice finds get their supports (thin pillars
        # where none reaches) and the supports are sliced again - in this one slice, on this one bar (the
        # islands were left for Fix, or a second slice ran after this one)
        auto_isl = (cfg["technology"] == "sla" and cfg["support_enable"] and cfg["sla_process"] != "polyjet"
                    and self.auto_complete_box.isChecked())
        isl_parts = []
        if auto_isl:                             # the raised meshes are made in the slice's thread, and only
            for mi, o in enumerate(models):      # if there are islands (made here they held the window ~0.1 s)
                if o.direct or o.support_points is None:
                    continue
                isl_parts.append((mi, o.uid, o.world_bounds(), o.mesh, o.world_matrix().copy(), self._lift(o, cfg), {}))

        def work(progress, cancelled):
            if cfg["technology"] == "sla":
                if pre is not None:          # the background pre-slice of this same plate: let it finish (cached)
                    # its progress on the bar meanwhile: it stood at "Slicing layers 0%" all that time
                    state = pre.__dict__.get("state") or {}
                    while not pre.wait(100):
                        if cancelled():
                            raise InterruptedError
                        progress(state.get("stage", "slice"), state.get("f", 0.0))
                if not auto_isl:
                    job = sla.prepare(meshes, cfg, progress, cancelled, defer_thin=True, **kw)
                    return ("sla", job, cfg)
                return ("sla", *self._slice_with_islands(meshes, cfg, kw, isl_parts, progress, cancelled))
            parts = [mt for o in models for mt in o.print_meshes()]
            fdm_meshes, tools = [m for m, _t in parts], [t for _m, t in parts]
            plan = fdm.plan(fdm_meshes, cfg, progress, cancelled, cutters=cutters, tools=tools)
            progress("gcode", 0.0)
            text, stats = gcode.generate(plan, cfg, name, meshes=fdm_meshes, tools=tools)
            progress("preview", 0.0)
            verts = toolpath_vertices(plan)
            return ("fdm", plan, text, stats, verts, cfg)

        self._start_task(work, self._on_sliced, tr("slicing"))

    # one slice that also supports its islands: the first pass fills most of the bar, the passes for the
    # islands the rest (with no island the bar runs on to the end)
    ISLAND_PASS_SHARE = 0.93

    def _slice_with_islands(self, meshes, cfg, kw, parts, progress, cancelled):
        """(job, cfg) - sliced, and each island found supported: a support under it where its underside is the
        model's own and a support from the plate reaches; else the thin pillars under islands. At most three
        passes. What was added is kept on ``job.auto_islands`` for the window to take over."""
        table = self.SLA_STAGES

        def bar(lo, hi):
            def report(stage, f):
                span = table.get(stage)
                if span is None:
                    return
                inner = span[0] + (span[1] - span[0]) * max(0.0, min(1.0, f))
                progress("@" + stage, lo + (hi - lo) * inner)
            return report
        kw = dict(kw)
        kw["support_points"] = list(kw["support_points"])
        kw["prebuilt_supports"] = list(kw["prebuilt_supports"])
        share = self.ISLAND_PASS_SHARE
        job = sla.prepare(meshes, cfg, bar(0.0, share), cancelled, defer_thin=True, **kw)
        added: dict = {}
        lifts = {p[0]: p[5] for p in parts}
        pillars = False
        spans = ((share, share + (1 - share) / 2), (share + (1 - share) / 2, 1.0), (0.97, 1.0))
        for rnd in range(3):
            if not job.islands or cancelled():
                break
            pts = sla_supports.island_points(job.layers, job.layer_z, job.islands)
            new: dict = {}
            unreached = 0
            for p in pts:
                placed = False
                for mi, uid, b, mesh, matrix, lift, geo in parts:
                    if not (b[0, 0] - 0.5 <= p[0] <= b[1, 0] + 0.5 and b[0, 1] - 0.5 <= p[1] <= b[1, 1] + 0.5):
                        continue
                    if "caster" not in geo:
                        geo["caster"] = sla_supports.caster_for(mesh.transform(matrix).translated([0, 0, lift]))
                    contact = sla_supports.island_contact(geo["caster"], p)
                    if contact is None or sla_supports.has_point(kw["support_points"][mi], contact - [0, 0, lift]):
                        continue
                    new.setdefault(mi, (uid, []))[1].append(contact)
                    placed = True
                    break
                unreached += not placed
            for mi, (uid, cs) in new.items():
                cs = np.asarray(cs, dtype=np.float64)
                base = kw["support_points"][mi]
                base = np.zeros((0, 3)) if base is None else np.asarray(base, dtype=np.float64).reshape(-1, 3)
                kw["support_points"][mi] = np.vstack([base, cs - [0, 0, lifts[mi]]])
                kw["prebuilt_supports"][mi] = None
                added.setdefault(uid, []).extend(cs)
            if (unreached or rnd >= 1 or not new) and not cfg["sla_island_pillars"]:
                cfg = cfg.copy().update({"sla_island_pillars": True})     # where no support reaches
                pillars = True
            elif not new:
                break                                # nothing more this slice can do: the check shows it
            lo, hi = spans[rnd]
            job = sla.prepare(meshes, cfg, bar(lo, hi), cancelled, defer_thin=True, **kw)
        progress("@preview", 1.0)
        job.auto_islands = {"added": {u: np.asarray(v) for u, v in added.items()}, "pillars": pillars,
                            "lifts": {p[1]: p[5] for p in parts}}
        return job, cfg

    def _later(self, ms: int, fn) -> None:
        """Run ``fn`` on the window thread after ``ms`` - unless the window has closed by then: a slice, an
        update check, the online sync or the worker processes' start-up asked for just before closing ran
        after it (new worker processes were started after closing had ended them)."""
        def go():
            if not self.__dict__.get("_closed"):
                fn()
        QTimer.singleShot(ms, self, go)

    @staticmethod
    def _prewarm_pool():
        try:
            from .. import parallel
            parallel.prewarm()
        except Exception:
            pass

    def _update_export(self):
        """Export / Send: on when there is a slice to send - and not while a Fix waits for its new slice (the old
        file, without the fix, could be sent meanwhile)."""
        ok = self._exportable() is not None and not getattr(self, "_fixing", False)
        self.export_btn.setEnabled(ok)
        if self._is_stratasys():                 # GrabCAD Print slices by itself: no slice of ours is needed
            ok = any(o.role != "cutter" for o in self.objects) and not self._opening_grabcad()
        elif self._is_formlabs():                # so does PreForm, with supports of its own (Benny 29.12)
            ok = any(o.role != "cutter" for o in self.objects)
        self.send_btn.setEnabled(ok)

    def _outside_of_plate(self, result):
        """Names of the models whose sliced print (supports and raft too) goes past the plate, [] when it
        cannot tell whose, None when all of it is on the plate. Worked out once per slice. Those models pulse
        red, in the sliced view too, until they are moved or their supports change."""
        if not result or result[0] != "sla":
            return None
        job, cfg = result[1], result[2]
        if "_outside" not in job.__dict__:
            from ..scene import outside_owners, outside_shape
            names, keys = None, {}
            try:
                over = outside_shape(job.layers, cfg)
            except Exception:
                over = None
            if over is not None:
                try:
                    owners = outside_owners(over, self.objects)
                except Exception:
                    owners = []
                names = [o.name or "model" for o in owners]
                keys = {o.uid: self._outside_key(o) for o in owners}
            job.__dict__["_outside"] = (names, keys)
        names, keys = job.__dict__["_outside"]
        if result is self.result or (self.result is None and result is getattr(self, "_last_result", None)):
            self._raft_outside = dict(keys)
            still = self._raft_still_outside()
            if still:
                self.viewer.set_alert(self.viewer._alert | still)
        return names

    def _outside_key(self, o):
        """Changes when what is printed of the model could be somewhere else: it moved, or its supports did."""
        pts = o.support_points
        cfg = self.settings.config()
        return (np.round(o.world_matrix(), 4).tobytes(), id(o.mesh), b"" if pts is None else np.asarray(pts).tobytes(),
                bool(o.direct), repr(sorted(o.settings.items())),
                tuple(str(cfg[k]) for k in ("support_enable", "sla_raft_type", "sla_raft_margin", "bed_x", "bed_y")))

    def _raft_still_outside(self) -> set:
        """The models the last slice found past the plate by their raft or supports, not touched since."""
        keys = self.__dict__.get("_raft_outside")
        if not keys:
            return set()
        still = {o.uid for o in self.objects if o.uid in keys and self._outside_key(o) == keys[o.uid]}
        self._raft_outside = {u: keys[u] for u in still}
        return still

    def _show_outside(self, result):
        """To the models that go past the plate: the plate with them chosen (and pulsing red), ready to move."""
        self._outside_of_plate(result)
        uids = [u for u in result[1].__dict__.get("_outside", (None, {}))[1] if any(o.uid == u for o in self.objects)]
        if uids:
            self.set_mode("prepare")
            from .viewer import SEL_ADD
            for k, u in enumerate(uids):
                self._select_uid(u, SEL_ADD if k else 0)

    def _stop_outside(self, res) -> bool:
        """Export / Send / Queue: a print that goes past the plate is not let out (it would print cut)."""
        names = self._outside_of_plate(res)
        if names is None:
            return False
        QMessageBox.warning(self, tr("slice"), tr("outside_layers").format(", ".join(names) or "-"))
        self._show_outside(res)
        return True

    def _exportable(self):
        """What Export / Send / Queue use: the current slice, else the last one (the plate changed since)."""
        if self.result is not None:
            return self.result
        return getattr(self, "_last_result", None)

    def _bg_export(self, fn, on_done, busy_text):
        """Run an export on its own thread: it is never cancelled by a change on the plate or by slicing, and
        the program stays usable meanwhile (progress in the status line)."""
        stale = self.result is None
        task = Task(fn, self)
        task.progress.connect(lambda _stage, f: self.status.setText(f"{busy_text} {int(f * 100)}%"))

        def done(p):
            on_done(p)
            if stale:
                self.status.setText(self.status.text() + "  ·  " + tr("export_last_slice"))
        task.succeeded.connect(done)
        task.failed.connect(lambda msg: msg and QMessageBox.critical(self, tr("export_error"), msg))
        if not hasattr(self, "_export_tasks"):
            self._export_tasks = []
        self._export_tasks.append(task)
        task.finished.connect(lambda t=task: t in self._export_tasks and self._export_tasks.remove(t))
        # a snake runs around the Export button and nonsense phrases flash while it works (just for fun; it
        # draws on the GUI thread and never touches the export, which runs on its own thread)
        from .busy_button import attach
        busy = attach(self.export_btn)
        busy.start()
        task.finished.connect(busy.stop)
        if getattr(self, "marquee", None) is not None:      # the activity bar along the bottom of the 3D view
            self.marquee.start()
            task.finished.connect(self.marquee.stop)
        self.status.setText(busy_text)
        task.start()
        return task
        return task

    def _sla_inputs(self, models):
        """The model meshes and keyword arguments ``sla.prepare`` gets for these models."""
        cfg = self.settings.config()
        meshes = [o.world_mesh() for o in models]
        kw = dict(support_points=[o.world_support_points(0.0) for o in models], direct=[o.direct for o in models],
                  keepout=[o.world_keepout(0.0) for o in models],
                  labels=[self._slice_labels(o) if o.labels else None for o in models],
                  raft_labels=[self._raft_label_text(o, o.config(cfg)) for o in models],
                  holes=[o.world_drain_holes(0.0) for o in models],
                  cutters=[o.world_mesh() for o in self.objects if o.role == "cutter"],
                  materials=[dental_shades.face_shades(len(o.mesh.faces), o.material, o.regions) if o.regions
                             else o.material for o in models],
                  filled=[o.fill_cavity for o in models], model_settings=[o.effective_settings(cfg) or None for o in models],
                  prebuilt_supports=[self._ready_world_supports(o, cfg) for o in models],
                  raft_label_frames=[o.plate_frame() for o in models])
        return meshes, kw

    def _ready_world_supports(self, o: SceneObject, cfg):
        """The support structure already built for the view, in bed coordinates, when the slicer would build
        exactly the same one (same points, settings and label; no shrink compensation, a closed mesh and no
        support-free zones) - so slicing and export do not build every model's supports a second time
        (48 crowns were 48 more builds in the background after every change). None = let the slicer build."""
        if o.direct or o.support_points is None or not len(o.support_points) or not self._shows_supports(o):
            return None
        ocfg = o.config(cfg)
        if ocfg["shrink_xy"] or ocfg["shrink_z"] or len(o.keepout) or not o.mesh.is_watertight():
            return None
        hit = self._support_cache.get(o.uid)
        if hit is None or hit[1] is None or hit[0] != self._support_key(o, cfg):
            return None
        return hit[1].transform(self._display_matrix(o))

    def _slice_labels(self, o: SceneObject):
        """The part's label meshes on the plate, for slicing. Built in the part's own coordinates and kept
        until its mesh, labels, turn or scale change, then placed where the part is now (the pre-slice after
        every edit rebuilt all of them on the window's thread: ~0.15 s a part)."""
        key = (id(o.mesh), repr(o.labels), o.matrix()[:3, :3].tobytes())
        cache = self.__dict__.setdefault("_slice_label_cache", {})
        m = o.world_matrix()
        hit = cache.get(o.uid)
        if hit is None or hit[0] != key or hit[2] is not o.mesh:
            up, cut = o.world_label_meshes(0.0)
            inv = np.linalg.inv(m)
            hit = (key, (None if up is None else up.transform(inv), None if cut is None else cut.transform(inv)), o.mesh)
            cache[o.uid] = hit
        up, cut = hit[1]
        return (None if up is None else up.transform(m), None if cut is None else cut.transform(m))

    # ---------------------------------------------------------------- background pre-slice
    PRESLICE_DELAY_MS = 2000

    def _schedule_preslice(self):
        """Resin: once the plate has been left alone for a moment, slice and hollow it in the background. The
        results only fill the slicer's cache, so pressing Slice afterwards takes a fraction of the time."""
        if getattr(self, "_pre_task", None) is not None and self._pre_task.isRunning():
            self._pre_task.cancel()                  # the plate changed: that work is for an old plate
        timer = getattr(self, "_preslice_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda: self._after_job(timer, self._preslice))
            self._preslice_timer = timer
        if self.store.value("preslice", "true") == "true":
            timer.start(self.PRESLICE_DELAY_MS)

    def _preslice(self):
        if self.result is not None or (self.task is not None and self.task.isRunning()) \
                or (self._pre_task is not None and self._pre_task.isRunning()):
            return
        if self._closing_holes():                    # the model is about to change: try again afterwards
            self._schedule_preslice()
            return
        try:
            cfg = self.settings.config()
            if cfg["technology"] != "sla" or cfg["sla_process"] == "polyjet":
                return
            models = [o for o in self.objects if o.role != "cutter"]
            if not models or out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=plate_rect(cfg),
                                           region=plate_region(cfg)):
                return
            meshes, kw = self._sla_inputs(models)
        except Exception:
            return

        state = {"stage": "slice", "f": 0.0}            # how far it is: a Slice that waits for it shows this

        def work(progress, cancelled):
            sla.prepare(meshes, cfg, lambda stage, f: state.update(stage=stage, f=float(f)), cancelled, defer_thin=True, **kw)
            return None

        self._pre_task = Task(work, self)
        self._pre_task.__dict__["state"] = state
        if not getattr(self, "_preslice_atexit", False):
            # the program may end while it runs (a Qt thread still running at exit aborts the process)
            import atexit
            import weakref
            ref = weakref.ref(self)
            atexit.register(lambda: ref() is not None and ref()._stop_preslice())
            app = QApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(self._stop_preslice)
            self._preslice_atexit = True
        self._pre_task.start(QThread.LowPriority)

    def _stop_preslice(self):
        self._sup_pending.clear()
        for t in (getattr(self, "_sup_task", None), getattr(self, "_colmap_task", None), self.__dict__.get("_close_task")):
            if t is not None and t.isRunning():
                t.wait(10000)
        timer = getattr(self, "_preslice_timer", None)
        try:
            if timer is not None:
                timer.stop()
            t = self._pre_task
            if t is not None and t.isRunning():
                t.cancel()
                t.wait(15000)
            for t in list(getattr(self, "_export_tasks", [])):
                if t.isRunning():
                    t.wait(60000)                    # an export is never cut short
            for t in list(getattr(self, "_close_tasks", [])):
                if t.isRunning():
                    t.cancel()
                    t.wait(15000)
        except RuntimeError:                         # Qt objects already deleted at exit
            pass

    def _confirm_supports(self, cfg, models) -> bool:
        """Resin: warn before slicing parts that would print with no supports at all."""
        if cfg["technology"] != "sla" or cfg["sla_process"] == "polyjet":
            return True
        if cfg["sla_cavity_pillars"]:          # on the plate with pillars in the cavity: chosen on purpose
            return True
        bare = [o for o in models if not o.direct and (not cfg["support_enable"]
                or (o.support_points is not None and len(o.support_points) == 0))]
        if not bare:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(tr("no_supports_title"))
        box.setText(tr("no_supports_text").format(", ".join(o.name or "model" for o in bare[:6])
                                                  + ("…" if len(bare) > 6 else "")))
        gen = box.addButton(tr("no_supports_generate"), QMessageBox.AcceptRole)
        anyway = box.addButton(tr("no_supports_anyway"), QMessageBox.DestructiveRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(gen)
        box.exec()
        if box.clickedButton() is gen:
            keep = self.selected_objects()
            self._syncing = True
            self.object_list.clearSelection()
            for o in bare:
                it = self._item(o.uid)
                if it is not None:
                    it.setSelected(True)
            self._syncing = False
            self.generate_supports()            # also turns supports on
            self._refresh_objects(select=[o.uid for o in keep] or None)
            return True
        return box.clickedButton() is anyway

    def _start_task(self, fn, on_done, busy_text):
        task = self.task = Task(fn, self)
        gen = self.__dict__.get("_plate_gen", 0)

        def done(result):
            # only the current task's result, and only for the plate as it was sliced
            if task is self.task and self.__dict__.get("_plate_gen", 0) == gen:
                self._bar_to(self.progress.maximum())                 # done: the bar fills to the end
                self.progress_label.setText(self.progress_label.text().rsplit("·", 1)[0].strip() + " · 100%")
                on_done(result)
        self.task.progress.connect(self._on_progress)
        self.task.succeeded.connect(done)
        self.task.failed.connect(self._on_failed)
        self.task.finished.connect(self._on_task_finished)
        anim = self.__dict__.get("_bar_anim")
        if anim is not None:
            anim.stop()
        self._bar_target = 0
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.show()
        self.progress_label.setText(busy_text)
        self.progress_label.show()
        self.slice_btn.set_face("x", tr("cancel"))
        self._update_export()
        self.task.start()

    # where each stage runs on the bar. Filament: slicing, then toolpaths and G-code. Resin: the supports are
    # built first, then slicing the layers is nearly all of the work (the filament split left a finished resin
    # slice at a third of the bar); hollowing reports inside the slicing and does not move it
    FDM_STAGES = {"slice": (0.0, 0.35), "support": (0.35, 0.45), "hollow": (0.35, 0.45), "paths": (0.45, 0.85),
                  "gcode": (0.85, 0.95), "preview": (0.95, 1.0), "export": (0.0, 0.5), "upload": (0.5, 1.0)}
    SLA_STAGES = {"support": (0.0, 0.08), "slice": (0.08, 0.97), "hollow": None, "check": None, "preview": (0.97, 1.0),
                  "export": (0.0, 0.5), "upload": (0.5, 1.0)}

    def _on_progress(self, stage, fraction):
        if stage.startswith("@"):                # a fraction of the whole bar (a slice in several passes)
            stage = stage[1:]
            value = int(max(0.0, min(1.0, fraction)) * 1000)
            self._bar_to(value)
            self.progress_label.setText(f"{tr('stage_' + stage)} · {int(value / 10)}%")
            return
        table = self.SLA_STAGES if self.settings.technology == "sla" else self.FDM_STAGES
        span = table.get(stage, (0.0, 1.0))
        if span is not None:
            lo, hi = span
            value = int((lo + (hi - lo) * max(0.0, min(1.0, fraction))) * 1000)
            self._bar_to(value)
        if stage == "check":                     # one step with no fraction of its own: its name alone
            self.progress_label.setText(tr("stage_check") + "…")
            return
        self.progress_label.setText(f"{tr('stage_' + stage)} · {int(fraction * 100)}%")

    def _bar_to(self, value: int) -> None:
        """The bar moves to ``value`` smoothly (never back): a fast or cached slice jumped from 0 to 100%."""
        from PySide6.QtCore import QPropertyAnimation
        anim = self.__dict__.get("_bar_anim")
        target = max(value, self.progress.value(), getattr(self, "_bar_target", 0))
        if target <= self.progress.value():
            return
        self._bar_target = target
        if anim is None:
            anim = self._bar_anim = QPropertyAnimation(self.progress, b"value", self)
        anim.stop()
        anim.setStartValue(self.progress.value())
        anim.setEndValue(target)
        anim.setDuration(int(min(450, 120 + (target - self.progress.value()) * 0.6)))
        anim.start()

    def _on_task_finished(self):
        if getattr(self, "_bar_target", 0) >= self.progress.maximum() or self.progress.value() >= self.progress.maximum():
            # finished: the full bar stays a moment, then goes (unless a new job started meanwhile)
            self._later(900, self._hide_progress)    # the fill (up to 0.45 s) seen to its end
        else:
            self._hide_progress()
        self.slice_btn.set_face("layers", tr("slice"))
        self._update_export()

    def _hide_progress(self):
        if self.task is not None and self.task.isRunning():
            return
        self.progress.hide()
        self.progress_label.hide()

    def _on_failed(self, message):
        # a slice that failed or was cancelled sends nothing, and leaves no fix waiting for the next one
        self.__dict__.pop("_send_after_slice", None)
        self.__dict__.pop("_auto_fixing", None)
        self._fixing = False
        self._update_export()
        self.__dict__.pop("_cup_fix_pending", None)
        if message:
            QMessageBox.critical(self, tr("slice_error"), message)
            self.status.setText(tr("slice_error"))
        else:
            self.status.setText(tr("ready"))

    def _on_sliced(self, result):
        self.__dict__.pop("_auto_fixing", None)
        self._take_slice_islands(result)
        self._on_sliced_body(result)
        note = self.__dict__.pop("_slice_islands_note", None)
        if note:
            self.status.setText(tr("islands_in_slice").format(note[0]) +
                                (" · " + tr("islands_pillars_note") if note[1] else ""))

    def _take_slice_islands(self, result):
        """The supports (and island pillars) a slice added under its islands become the plate's own - without
        undoing the slice they were made for."""
        try:
            extra = getattr(result[1], "auto_islands", None) if result[0] == "sla" else None
        except Exception:
            extra = None
        if not extra or (not extra["added"] and not extra["pillars"]):
            return
        self._keep_result = True
        try:
            self._push_undo()                        # Ctrl+Z gives back the plate without them
            by_uid = {o.uid: o for o in self.objects}
            for uid, pts in extra["added"].items():
                o = by_uid.get(uid)
                if o is None or o.support_points is None or not len(pts):
                    continue
                lift = extra["lifts"][uid]
                o.set_world_support_points(np.vstack([o.world_support_points(lift), pts]), lift)
            if extra["pillars"] and not self.settings.config()["sla_island_pillars"]:
                self.settings.set_value("sla_island_pillars", True)
                if self._settings_timer.isActive():
                    self._settings_timer.stop()
                    self._on_settings_changed()
            self._objects_changed(refresh_list=False)
        finally:
            self._keep_result = False
        n = sum(len(v) for v in extra["added"].values())
        if n or extra["pillars"]:
            self._slice_islands_note = (n, extra["pillars"])

    def _show_result(self, result):
        """Put a slice on the window: the layers in the 3D view, the layer slider and its heights, the
        estimates. Returns (warnings, layer count). A theme / language switch hands the slice to a new window,
        which shows it again with this - it only had the slice, not its layer heights, and moving the layer
        slider then failed ("no attribute '_layer_z'")."""
        warnings = []
        if result[0] == "fdm":
            _, plan, text, stats, verts, cfg = result
            self.viewer.set_toolpaths(verts, plan.line_width)
            self.viewer.set_extra_meshes([])
            self._islands = {}
            self.island_btn.hide()
            n = len(plan.layers)
            self._layer_z = [l.z for l in plan.layers]
            self.stat_time.set(gcode.format_duration(stats.time_s))
            self.stat_material.set(f"{stats.filament_mm / 1000:.2f} m", tr("stat_filament"))
            self.stat_weight.set(f"{stats.filament_g:.1f} g")
            self.stat_cost.set(f"₪{stats.cost:.2f}")
            warnings = plan.warnings
        else:
            _, job, cfg = result
            extras = [(m, self.viewer.own_look or theme.MODEL_COLOR) for m in job.models]
            if job.supports is not None:
                extras.append((job.supports, theme.SUPPORT_COLOR))
            if getattr(job, "pillars", None) is not None:      # pillars inside the cavity / under overhangs
                extras.append((job.pillars, theme.SUPPORT_COLOR))
            self.viewer.set_toolpaths(None, 0.4)
            shown = [o.uid for o in self.objects if o.role != "cutter"]      # as they were given to the slicer
            self.viewer.set_extra_meshes(extras, shown if len(shown) == len(job.models) else [])
            n = job.layer_count
            self._layer_z = list(job.layer_z) or [(i + 1) * job.layer_height for i in range(n)]
            self._mask_cfg = cfg.copy()
            scale = 320.0 / cfg["resolution_x"]
            self._mask_cfg.values["resolution_x"] = 320
            self._mask_cfg.values["resolution_y"] = max(1, int(round(cfg["resolution_y"] * scale)))
            self._mask_cfg.values["antialiasing"] = "1"
            self.stat_time.set(gcode.format_duration(job.time_s))
            if job.support_layers:
                self.stat_material.set(f"{job.volume_ml:.1f} + {job.support_ml:.1f} ml", tr("stat_model_support"))
            else:
                self.stat_material.set(f"{job.volume_ml:.1f} ml", tr("stat_resin"))
                split = tr("resin_split").format(f"{job.model_ml:.1f}", f"{max(0.0, job.volume_ml - job.model_ml):.1f}",
                                                 f"{job.raft_ml:.1f}", len(job.support_points))
                self._show_support_count(len(job.support_points), split)
                if getattr(self, "slice_info", None) is not None:
                    self.slice_info.setToolTip(split)
            self.stat_weight.set(f"{job.weight_g:.1f} g")
            self.stat_cost.set(f"₪{job.cost:.2f}")
            warnings = self._sla_warnings(job, cfg)
            self._islands = {}
            for i, poly in job.islands:
                self._islands.setdefault(i, []).append(poly)
            self.island_btn.setVisible(bool(self._islands))
            self.island_fix_btn.setVisible(bool(self._islands))
        self._keep_checks = False
        self.result_cfg = cfg
        self.layer_slider.blockSignals(True)
        self.layer_slider.setRange(0, max(0, n - 1))
        self.layer_slider.setValue(n - 1)
        self.layer_slider.blockSignals(False)
        return warnings, n

    def _on_sliced_body(self, result):
        self.result = result
        if self.__dict__.pop("_send_after_slice", False):
            self._later(300, self.send_to_printer)       # One-click plate > Slice & send
        pending = self.__dict__.pop("_cup_fix_pending", 0)
        if pending and result[0] == "sla":
            job, cfg = result[1], result[2]
            left = [a for _i, a in job.cups if a >= self.CUP_BLOCK_AREA]
            rounds = self.__dict__.get("_cup_fix_round", 1)
            owners = self._cup_owners(job, cfg) if left else []
            if left and owners and rounds < 3:
                # a vent can uncover the next pocket up: vent that one too and slice again (at most 3 rounds)
                for o, v, lift in owners:
                    for row in sla.vent_hole_rows(v, cfg, lift):
                        o.add_world_drain_hole(row[:3], row[3:], 0.0)
                self._cup_fix_pending = len(owners)
                self._cup_fix_round = rounds + 1
                self._objects_changed(refresh_list=False)
                self._later(400, self.slice)
            else:
                self.__dict__.pop("_cup_fix_round", None)
                self._later(0, lambda: self.status.setText(
                    tr("cup_fixed") if not left else tr("cup_still").format(len(left))))
        warnings, n = self._show_result(result)
        self._outside_of_plate(result)            # supports / raft past the plate: those models pulse red
        if warnings:
            self._show_warnings(warnings, result)
        self._fixing = False                     # the slice after a Fix is here: export what it made
        self._update_export()
        from .. import memory
        self._later(1500, memory.give_back)      # what slicing used and freed goes back to the system
        if self.__dict__.get("_worker_trim_timer") is None:
            self._worker_trim_timer = QTimer(self)
            self._worker_trim_timer.setSingleShot(True)
            self._worker_trim_timer.setInterval(30_000)
            self._worker_trim_timer.timeout.connect(self._trim_workers_when_idle)
        self._worker_trim_timer.start()
        self.status.setText(f"{tr('stat_layers')}: {n} · {tr('estimate_note')}")
        self.set_mode("preview", slice_if_needed=False)
        self._on_layer(n - 1)
        self._schedule_suggestions()
        if result[0] == "sla":
            self._finish_thin_check(result)

    def set_mode(self, mode: str, slice_if_needed: bool = True):
        self.edit_bar.hide()
        if mode == "preview" and self.result is None:
            if slice_if_needed and self.objects:
                self.slice()
            self.prepare_btn.setChecked(True)
            self.preview_btn.setChecked(False)
            return
        self.viewer.set_mode(mode)
        self.prepare_btn.setChecked(mode == "prepare")
        self.preview_btn.setChecked(mode == "preview")
        preview = mode == "preview" and self.result is not None
        is_sla = preview and self.result[0] == "sla"
        self.layer_wrap.setVisible(preview)
        self.legend_wrap.setVisible(preview and not is_sla)
        self.mask_wrap.setVisible(is_sla)
        self._show_burrs()
        self._show_formlabs_note()

    def _step_layer(self, delta):
        if self.viewer.mode == "preview":
            self.layer_slider.setValue(self.layer_slider.value() + delta)

    def _play_layers(self, on: bool):
        self.play_btn.setIcon(theme.icon("pause" if on else "play", theme.ACCENT, 18))
        if not on:
            self._play_timer.stop()
            return
        top = self.layer_slider.maximum()
        if top <= 0 or self.result is None:
            self.play_btn.setChecked(False)
            return
        if self.layer_slider.value() >= top:
            self.layer_slider.setValue(0)
        # about 8 seconds for the whole print, whatever its layer count
        self._play_stride = max(1, int(round(top / 200)))
        self._play_timer.start()

    def _play_step(self):
        top = self.layer_slider.maximum()
        v = min(top, self.layer_slider.value() + getattr(self, "_play_stride", 1))
        self.layer_slider.setValue(v)
        if v >= top:
            self.play_btn.setChecked(False)

    def _on_layer(self, value):
        if self.result is None:
            return
        n = self.layer_slider.maximum() + 1
        z = self._layer_z[value] if value < len(self._layer_z) else 0.0
        self.layer_label.setText(f"{value + 1} / {n}")
        self.layer_z.setText(f"{z:.2f} mm")
        if self.result[0] == "fdm":
            self.viewer.set_layer_range(0, value)
        else:
            job = self.result[1]
            self.viewer.set_layer_range(0, value, clip_z=z)
            self._schedule_layer_cap(value, z)
            img = sla.render_layer(job.layers[value], self._mask_cfg).convert("RGB")
            if job.support_layers and value < len(job.support_layers) and not job.support_layers[value].is_empty:
                from PIL import Image as _Image      # PolyJet gel support, drawn grey around the model
                gel = sla.render_layer(job.support_layers[value], self._mask_cfg)
                img = _Image.composite(_Image.new("RGB", img.size, (120, 130, 150)), img, gel)
            islands = self._islands.get(value)
            if islands:
                from PIL import Image as _Image
                mask = sla.render_layer(MultiPolygon(islands), self._mask_cfg)
                red = _Image.new("RGB", img.size, (255, 70, 90))
                img = _Image.composite(red, img, mask)
                self.layer_z.setText(f"{z:.2f} mm · {tr('island')}")
            qimg = QImage(img.tobytes(), img.width, img.height, img.width * 3, QImage.Format_RGB888).copy()
            pm = QPixmap.fromImage(qimg).scaled(self.mask_label.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.mask_label.setPixmap(pm)

    def _schedule_layer_cap(self, index: int, z: float):
        """Draw the layer itself at the cut in 3D, a moment after the slider stops (dragging stays smooth)."""
        self._cap_want = (index, z)
        timer = getattr(self, "_cap_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(120)
            timer.timeout.connect(self._show_layer_cap)
            self._cap_timer = timer
        timer.start()

    def _show_layer_cap(self):
        res = self.result
        want = getattr(self, "_cap_want", None)
        if res is None or res[0] != "sla" or want is None:
            self.viewer.set_layer_cap(None)
            return
        index, z = want
        job = res[1]
        if index >= len(job.layers) or index >= self.layer_slider.maximum():
            self.viewer.set_layer_cap(None)          # the top: the whole model shows, nothing to cut
            return
        self.viewer.set_layer_cap(sla.layer_triangles(job.layers[index], z + 0.02))

    def _check_fix(self, text: str, result):
        """The action that fixes one print-check line, or None."""
        cfg = result[2] if result and result[0] == "sla" else None
        if text.startswith(("✓", "▸")):
            return None
        if cfg is not None:
            job = result[1]
            if job.islands and text == tr("check_islands").format(len(job.islands), self._layers_text(job.island_layers)):
                return self.fix_islands
            if job.cups and text.startswith(tr("check_cups").split("{")[0]):
                return self.fix_cups_now
            if job.thin_layers and text.startswith(tr("check_thin").split("{")[0]):
                return lambda: self._fix_setting("sla_thicken_thin", True)
            if text == tr("note_no_drain"):
                return lambda: self._fix_setting("drain_holes", 2)
            if text == tr("note_too_thin"):
                return lambda: (self.settings.set_value("hollow_infill", "none"), self._fix_setting("hollow_enable", False))
        if "watertight" in text:
            return self._repair_all
        return None

    @staticmethod
    def _layers_text(idx) -> str:
        idx = sorted(set(idx))
        return ", ".join(str(i + 1) for i in idx[:6]) + ("…" if len(idx) > 6 else "")

    def _show_check_rows(self, warnings, result):
        self._check_texts = list(warnings)           # what Claude sees as the print check
        while self.warn_rows.count():
            item = self.warn_rows.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.check_fix_buttons = []
        self._check_fixes = []
        for w in warnings:
            color = theme.SUCCESS if w.startswith("✓") else theme.TEXT_DIM if w.startswith("▸") else theme.WARNING
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(6)
            lab = QLabel(w if w.startswith(("✓", "▸")) else "⚠ " + w)
            lab.setWordWrap(True)
            lab.setStyleSheet(f"color: {color};")
            h.addWidget(lab, 1)
            if self._is_outside_line(w, result):         # whose raft it is: seen on the plate
                btn = QPushButton(tr("check_show"))
                btn.setObjectName("RowApply")
                btn.setCursor(Qt.PointingHandCursor)
                btn.setToolTip(tr("check_show_tip"))
                btn.clicked.connect(lambda _c=False, r=result: self._show_outside(r))
                h.addWidget(btn, 0, Qt.AlignTop)
                self.check_show_btn = btn
            fix = self._check_fix(w, result)
            if fix is not None:
                btn = QPushButton(tr("check_fix"))
                btn.setObjectName("RowApply")
                btn.setProperty("pending", "true")
                btn.setCursor(Qt.PointingHandCursor)
                btn.setToolTip(tr("check_fix_tip"))
                btn.clicked.connect(lambda _c=False, f=fix, r=row: self._run_fix(f, r))
                h.addWidget(btn, 0, Qt.AlignTop)
                self.check_fix_buttons.append((w, btn))
                self._check_fixes.append((fix, row))
            self.warn_rows.addWidget(row)
        self.warn_box.show()
        self.cup_fix_btn.setVisible(len(self._check_fixes) > 1)

    @staticmethod
    def _is_outside_line(text, result) -> bool:
        return bool(result and result[0] == "sla" and result[1].__dict__.get("_outside", (None, {}))[1]
                    and text.startswith(tr("outside_layers").split("{")[0]))

    def _run_fix(self, fix, row):
        """One Fix button: the check list stays, that line goes, the others stay until the new slice."""
        self._keep_checks = True
        self._fix_result = self.result
        self._fixing = True                      # no Export until the new slice shows the fix
        self._update_export()
        row.hide()
        self._check_fixes = [(f, r) for f, r in self._check_fixes if r is not row]
        self.cup_fix_btn.setVisible(len(self._check_fixes) > 1)
        try:
            fix()
        finally:
            self._after_fix()

    def fix_all_checks(self):
        """'Fix all': every problem of the print check, then one slice to check them."""
        fixes = list(getattr(self, "_check_fixes", []))
        if not fixes:
            return
        self._keep_checks = True
        self._fix_result = self.result
        self._fixing = True
        self._update_export()
        self._batch_fix = True
        try:
            for fix, row in fixes:
                row.hide()
                try:
                    fix()
                except Exception as exc:            # one fix failing must not stop the others
                    self.status.setText(str(exc))
        finally:
            self._batch_fix = False
        self._check_fixes = []
        self.cup_fix_btn.hide()
        self._after_fix()

    def _after_fix(self):
        """Slice again once (not once per fix) so the check shows what is left."""
        if getattr(self, "_batch_fix", False):
            return
        self._fix_result = None                      # the fixes have used it: the old slice is let go (it was
        #                                              kept until the next Fix, also after New project)
        self.status.setText(tr("check_fixing"))
        if not getattr(self, "_fix_slice_pending", False):
            self._fix_slice_pending = True

            def go():
                self._fix_slice_pending = False
                self.slice()
                if self.task is None or not self.task.isRunning():
                    self._fixing = False         # no slice started (nothing to slice, a question declined)
                    self._update_export()
            self._later(400, go)

    def fix_islands(self):
        """Print check > Fix next to the islands. With supports: a support at every island. Without supports
        (a model straight on the plate), or where no support can reach: a thin pillar under each island."""
        cfg = self.settings.config()
        added = 0
        if cfg["support_enable"]:
            before = sum(len(o.support_points) for o in self.objects if o.support_points is not None)
            self.support_all_islands()
            added = sum(len(o.support_points) for o in self.objects if o.support_points is not None) - before
        # pillars are the safety net: they only go under islands the supports did not reach, so one slice
        # after the fix clears them all (no second round of Fix)
        if not cfg["sla_island_pillars"]:
            self.settings.set_value("sla_island_pillars", True)
        if added <= 0:
            self.status.setText(tr("pillars_on"))

    def _fix_setting(self, key, value):
        """A fix that is a setting: change it (the caller slices again to check)."""
        self.settings.set_value(key, value)

    def fix_cups_now(self):
        """Print check > Fix next to the suction cups: vent holes, sliced again (more rounds if needed)."""
        res = self.result or getattr(self, "_fix_result", None)
        if res is None or res[0] != "sla":
            return
        job, cfg = res[1], res[2]
        owners = self._cup_owners(job, cfg)
        if not owners:
            self._cup_no_vent_dialog(job)
            return
        self._push_undo()
        for o, v, lift in owners:
            for row in sla.vent_hole_rows(v, cfg, lift):
                o.add_world_drain_hole(row[:3], row[3:], 0.0)
        self._objects_changed(refresh_list=False)
        self.status.setText(tr("cup_vents_added").format(len(owners)))
        self._cup_fix_pending = len(owners)

    def _repair_all(self):
        """Print check > Fix next to "not watertight": the full closing repair, on the open parts only (it
        selected every part and ran the quick repair, which could not close what the slicer had already tried
        to); a part it cannot close is named."""
        targets = [o for o in self.objects if o.role != "cutter" and not o.mesh.is_watertight()]
        if not targets:
            return
        self._push_undo()
        meshes = [o.mesh for o in targets]
        # a time limit: a part it cannot close held the window 2+ minutes (2026-12-06, an exocad model base);
        # in a worker process: on a thread here its Python loops held the window anyway
        results = [self._repair_in_worker(m, "watertight", (30.0,)) for m in meshes]
        failed = []
        for o, (fixed, _rep, ok) in zip(targets, results):
            if fixed is not o.mesh:
                self._repair_offers.pop(o.uid, None)
                o.mesh = fixed
                o.regions = []
            if not ok:
                failed.append(o.name)
        self._objects_changed()
        self.status.setText(tr("repair_closed").format(len(targets) - len(failed)) +
                            (" · " + tr("repair_still_open").format(", ".join(failed[:3])) if failed else ""))

    def _sla_warnings(self, job, cfg) -> list[str]:
        warnings = [tr(ENGINE_TEXT[w]) if w in ENGINE_TEXT else self._engine_text(w, cfg) for w in job.warnings]
        warnings = self._print_checks(job) + warnings
        outside = self._outside_of_plate(("sla", job, cfg))
        if outside is not None:                  # supports / raft past the plate: first in the list
            warnings.insert(0, tr("outside_layers").format(", ".join(outside) or "-"))
        if job.saved_ml > 0:
            warnings.insert(0, tr("saved_resin").format(job.saved_ml))
        if job.island_pillars:
            warnings.insert(0, tr("pillars_added").format(job.island_pillars))
        return warnings

    def _show_warnings(self, warnings, result):
        import html

        def line(w):
            color = theme.SUCCESS if w.startswith("✓") else theme.TEXT_DIM if w.startswith("▸") else theme.WARNING
            text = html.escape(w if w.startswith(("✓", "▸")) else "⚠ " + w)
            return f'<div style="color:{color}">{text}</div>'
        self.warn_label.setTextFormat(Qt.RichText)
        self.warn_label.setText("".join(line(w) for w in warnings))
        self._show_check_rows(warnings, result)

    def _finish_thin_check(self, result):
        """The thin-feature check of a fresh slice, in the background once the slice shows (it was a quarter
        of the slicing time); its line in the checks is filled in when it is done."""
        job = result[1]
        if getattr(job, "thin_pending", None) is None:
            return

        def work(progress, cancelled):
            return sla.finish_thin_check(job, cancelled)

        def done(_res):
            if self.result is result and not self.__dict__.get("_closed"):
                self._show_warnings(self._sla_warnings(job, result[2]), result)
        task = self._thin_task = Task(work, self)
        task.succeeded.connect(done)
        task.start(QThread.LowPriority)

    @staticmethod
    def _print_checks(job) -> list[str]:
        """PreForm-style validation lines; ✓ lines are passes, the others are warnings."""
        def layers_text(idx):
            idx = sorted(set(idx))
            return ", ".join(str(i + 1) for i in idx[:6]) + ("…" if len(idx) > 6 else "")
        out = [tr("check_title")]
        if job.islands:
            out.append(tr("check_islands").format(len(job.islands), layers_text(job.island_layers)))
        else:
            out.append("✓ " + tr("check_no_islands"))
        if job.cups:
            first, last = job.cups[0][0], job.cups[-1][0]
            out.append(tr("check_cups").format(first + 1, last + 1, max(a for _, a in job.cups)))
        elif getattr(job, "cups_checked", False):
            out.append("✓ " + tr("check_no_cups"))
        if getattr(job, "thin_pending", None) is not None:
            out.append("▸ " + tr("check_thin_running"))     # worked out right after the slice shows
        elif job.thin_layers:
            out.append(tr("check_thin").format(len(job.thin_layers), job.thin_layers[0] + 1))
        else:
            out.append("✓ " + tr("check_no_thin"))
        return out

    # ------------------------------------------------------------ suction cups
    def _cup_owners(self, job, cfg) -> list[tuple]:
        """(object, vent, lift) for every vent the slicer found, matched to the model it belongs to."""
        out = []
        models = [o for o in self.objects if o.role != "cutter"]
        for v in job.cup_vents:
            best = None
            for o in models:
                lift = self._lift(o, cfg) if cfg["support_enable"] and not o.direct else 0.0
                lo, hi = o.world_mesh().bounds
                if lo[0] - 0.5 <= v["x"] <= hi[0] + 0.5 and lo[1] - 0.5 <= v["y"] <= hi[1] + 0.5 \
                        and lo[2] - 0.5 <= v["z_surface"] - lift <= hi[2] + 0.5:
                    best = (o, lift)
                    break
                # not inside any box (lift or compensation moved it a little): the nearest model in XY
                d = max(lo[0] - v["x"], v["x"] - hi[0], lo[1] - v["y"], v["y"] - hi[1], 0.0)
                if d < 3.0 and (best is None or d < best[2]):
                    best = (o, lift, d)
            if best is not None:
                out.append((best[0], v, best[1]))
        return out

    def _confirm_crown_resin(self, objs, material: dict, cfg: dict) -> bool:
        """Before a plate goes out: crowns or bridges with a model resin chosen. The lab had the crown resin in the vat
        and the model resin chosen here (Benny 30.12): its shrinkage value made the crowns too big."""
        from .settings_panel import resin_type
        if cfg.get("technology") != "sla" or not material or resin_type(material) != "model":
            return True
        crowns = [o.name or "crown" for o in objs if o.role != "cutter"
                  and o.effective_settings(cfg).get("sla_model_type", cfg.get("sla_model_type")) == "cb"]
        if not crowns:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(tr("crown_resin_title"))
        box.setText(tr("crown_resin_text").format(len(crowns), material.get("name", "")))
        box.setInformativeText("\n".join("\u2066" + n + "\u2069" for n in crowns[:6]) + ("\n\u2026" if len(crowns) > 6 else ""))
        anyway = box.addButton(tr("crown_resin_anyway"), QMessageBox.DestructiveRole)
        back = box.addButton(tr("crown_resin_back"), QMessageBox.RejectRole)
        box.setDefaultButton(back)
        box.setEscapeButton(back)
        box.exec()
        return box.clickedButton() is anyway

    def _crowns_fit_resin(self, res) -> bool:
        """_confirm_crown_resin for the plate on screen, sliced as ``res``."""
        return res[0] != "sla" or self._confirm_crown_resin(
            self.objects, profiles.load("materials").get(self.settings.material_id or "", {}), res[2])

    CUP_BLOCK_AREA = 20.0          # mm²: a sealed cavity this big tears layers apart (delamination)

    def _confirm_cups(self) -> bool:
        """Before a resin plate leaves UniSlicer: a big suction cup (a cavity sealed on the plate side, e.g. a
        hollow / honeycomb model with a closed floor) pulls a vacuum on every peel and tears the print apart.
        Offer the fix (vent holes) instead of letting it go out with only a line in the print check."""
        if self.result is None or self.result[0] != "sla":
            return True
        job, cfg = self.result[1], self.result[2]
        big = [a for _i, a in job.cups if a >= self.CUP_BLOCK_AREA]
        if not big:
            return True
        layers = [i for i, a in job.cups if a >= self.CUP_BLOCK_AREA]
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(tr("cup_block_title"))
        box.setText(tr("cup_block_text").format(min(layers) + 1, max(layers) + 1, max(big)))
        fix = box.addButton(tr("cup_block_fix"), QMessageBox.AcceptRole)
        anyway = box.addButton(tr("cup_block_anyway"), QMessageBox.DestructiveRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(fix)
        box.exec()
        if box.clickedButton() is anyway:
            return True
        if box.clickedButton() is fix:
            owners = self._cup_owners(job, cfg)
            if owners:
                self._push_undo()
                for o, v, lift in owners:
                    for row in sla.vent_hole_rows(v, cfg, lift):
                        o.add_world_drain_hole(row[:3], row[3:], 0.0)
                self._objects_changed(refresh_list=False)
                self.status.setText(tr("cup_vents_added").format(len(owners)))
                self._cup_fix_pending = len(owners)
                self._later(400, self.slice)
            else:
                self._cup_no_vent_dialog(job)
        return False

    def _cup_no_vent_dialog(self, job):
        """No spot for an automatic vent (the cavity is boxed in on every side): say so and offer what works."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle(tr("cup_block_title"))
        box.setText(tr("cup_novent_text"))
        tilt = box.addButton(tr("cup_fix_tilt"), QMessageBox.AcceptRole)
        orient_b = box.addButton(tr("cup_fix_orient"), QMessageBox.ActionRole)
        show = box.addButton(tr("cup_fix_show"), QMessageBox.ActionRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        targets = [o for o in self.objects if o.role != "cutter"]
        if box.clickedButton() is show:
            self.set_mode("preview", slice_if_needed=False)
            self.layer_slider.setValue(job.cups[0][0])
        elif box.clickedButton() is tilt:
            self._push_undo()
            a = np.radians(30.0)
            rot = np.array([[1.0, 0, 0], [0, np.cos(a), -np.sin(a)], [0, np.sin(a), np.cos(a)]])
            for o in targets:
                o.apply_world_rotation(rot)
                self._drop_supports(o)
            self._objects_changed()
            self.status.setText(tr("cup_tilted"))
        elif box.clickedButton() is orient_b:
            from .viewer import SEL_ADD
            if targets:
                self._select_uid(targets[0].uid)
                for o in targets[1:]:
                    self._select_uid(o.uid, SEL_ADD)
                self.auto_orient_selected()
                self.status.setText(tr("cup_reoriented"))

    def fix_suction_cups(self):
        """Fix menu for the suction-cup warning: vents, drain holes, orientation, tilt, or show the layer."""
        if self.result is None or self.result[0] != "sla":
            return
        job, cfg = self.result[1], self.result[2]
        owners = self._cup_owners(job, cfg)
        menu = QMenu(self)
        vent = menu.addAction(theme.icon("sparkle", theme.ACCENT, 16), tr("cup_fix_vents").format(len(owners)))
        vent.setEnabled(bool(owners))
        drain = None
        if cfg["hollow_enable"] and int(cfg["drain_holes"]) == 0:
            drain = menu.addAction(tr("cup_fix_drain"))
        orient_a = menu.addAction(theme.icon("compass", theme.TEXT, 16), tr("cup_fix_orient"))
        tilt = menu.addAction(tr("cup_fix_tilt"))
        menu.addSeparator()
        show = menu.addAction(tr("cup_fix_show"))
        btn = self.cup_fix_btn
        chosen = menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        if chosen is None:
            return
        targets = list({o.uid: o for o, _, _ in owners}.values()) or [o for o in self.objects if o.role != "cutter"]
        if chosen == show:
            self.layer_slider.setValue(job.cups[0][0])
            return
        self._push_undo()
        if chosen == vent:
            for o, v, lift in owners:
                for row in sla.vent_hole_rows(v, cfg, lift):
                    o.add_world_drain_hole(row[:3], row[3:], 0.0)
            self._objects_changed(refresh_list=False)
            self.status.setText(tr("cup_vents_added").format(len(owners)))
            self._later(400, self.slice)    # check again (after the change debounce, which would cancel it)
        elif chosen == drain:
            self.settings.set_value("drain_holes", 2)
            self._later(400, self.slice)
        elif chosen == orient_a:
            from .viewer import SEL_ADD
            self._select_uid(targets[0].uid)
            for o in targets[1:]:
                self._select_uid(o.uid, SEL_ADD)
            self.auto_orient_selected()
            self.status.setText(tr("cup_reoriented"))
        elif chosen == tilt:
            a = np.radians(30.0)            # a tilted cavity drains as it rises out of the vat
            rot = np.array([[1.0, 0, 0], [0, np.cos(a), -np.sin(a)], [0, np.sin(a), np.cos(a)]])
            for o in targets:
                o.apply_world_rotation(rot)
                self._drop_supports(o)
            self._objects_changed()
            self.status.setText(tr("cup_tilted"))

    def _next_island(self):
        if not self._islands:
            return
        cur = self.layer_slider.value()
        later = [i for i in sorted(self._islands) if i > cur]
        self.layer_slider.setValue(later[0] if later else min(self._islands))

    # ================================================================ assistant
    def _act(self, name: str, via: str, fn):
        self.assistant.record_action(name, via)
        fn()

    def _toggle_assistant(self):
        show = not self.assistant_wrap.isVisible()
        self.assistant_wrap.setVisible(show)
        if show:
            self._stop_assistant_blink()
            self._refresh_suggestions()

    # the assistant never opens by itself (the lab: "make the lamp blink - I choose whether to open it", also
    # after slicing): something new for it - a problem found, a print to report on - makes its lamp blink until
    # the user opens it
    def _blink_assistant(self):
        if self.assistant_wrap.isVisible():
            return
        t = getattr(self, "_assistant_blink", None)
        if t is None:
            t = self._assistant_blink = QTimer(self)
            t.setInterval(550)
            self._assistant_blink_on = False

            def tick():
                self._assistant_blink_on = not self._assistant_blink_on
                color = theme.WARNING if self._assistant_blink_on else theme.TEXT
                self.assistant_btn.setIcon(theme.icon("bulb", color, 18))
            t.timeout.connect(tick)
        if not t.isActive():
            t.start()

    def assistant_blinking(self) -> bool:
        t = getattr(self, "_assistant_blink", None)
        return bool(t is not None and t.isActive())

    def _stop_assistant_blink(self):
        t = getattr(self, "_assistant_blink", None)
        if t is not None and t.isActive():
            t.stop()

    def _schedule_suggestions(self):
        self._suggest_timer.start()

    def _learn_from_scene(self, cfg):
        """Commit point (slicing): turn what the user changed after the automatic tools into lessons."""
        learned = False
        for o in self.objects:
            state = o.__dict__.pop("_auto_orient_choice", None)
            if state is not None:
                tech, key, auto_features = state
                if o.matrix().tobytes() != key and tech == cfg["technology"]:
                    mesh = o.mesh.transform(o.matrix())
                    user = orient.current_features(mesh, tech, cfg["support_angle"])
                    learned |= self.assistant.learn_orientation(tech, auto_features, user)
            session = o.__dict__.pop("support_session", None)
            if session is not None:
                learned |= self.assistant.learn_support_edits(session["auto"], session["added"], session["removed"],
                                                              session["threshold"])
                if session.get("zone_adds") or session.get("zone_removes"):
                    # corrected: the supports it has now are what the corrections are measured against
                    try:
                        lift = self._lift(o, cfg)
                        now = o.world_support_points(lift)
                        zones = self._zone_context(o, lift).zones(now) if now is not None else []
                    except Exception:
                        zones = []
                    learned |= self.assistant.learn_support_zones(session["model"], session["part"], zones,
                                                                  session["zone_adds"], session["zone_removes"])
        if getattr(self, "_layout_pending", False):
            from .. import layout
            self._layout_pending = False
            learned |= self.assistant.learn_layout(self._net_of_raft(layout.layout_stats(self.objects, plate_rect(cfg)),
                                                                     "edge", cfg))
        if learned:
            self.status.setText(tr("assistant_learned"))
            self._update_learned_note()

    def _scene_context(self) -> dict:
        cfg = self.settings.config()
        objects = []
        for o in self.objects:
            det = abs(float(np.linalg.det(o.matrix()[:3, :3])))
            area = float(o.mesh.face_areas().sum()) * det ** (2 / 3)
            gain = self._orient_gain.get(o.uid)
            objects.append({
                "uid": o.uid, "name": o.name, "watertight": o.mesh.is_watertight(),
                "hollow_saving_ml": hollow_saving_ml(o.volume, area, cfg["hollow_wall"]),
                "orient_gain": gain[1] if gain and gain[0] == self._orient_key(o) else 0.0,
            })
        job = {}
        if self.result is not None and self.result[0] == "sla":
            j = self.result[1]
            job = {"islands": len(j.islands), "cups": len(j.cups), "thin": len(j.thin_layers)}
        free = 0
        if len(self.objects) == 1:
            x0, y0, x1, y1 = plate_rect(cfg)
            sx, sy = self.objects[0].world_size()[:2] + 6
            free = int(((x1 - x0) // sx) * ((y1 - y0) // sy)) - 1
        return {"technology": cfg["technology"], "cfg": cfg, "objects": objects, "job": job,
                "overrides": dict(self.settings.overrides), "plate_free_copies": free,
                "overlapping": self._overlapping_count(), "crashes": self._crash_context(),
                "repair_offers": [{"uid": o.uid, "name": o.name, "recipe_text": self._recipe_text(self._repair_offers[o.uid])}
                                  for o in self.objects if o.uid in self._repair_offers],
                "dismissed_session": self._dismissed_session}

    def _crash_context(self) -> list[dict]:
        from .crash_dialog import entry_diagnosis, recent_crashes
        out = []
        for e in recent_crashes()[:3]:
            try:
                t = i18n.diagnosis_text(entry_diagnosis(e))
            except (TypeError, ValueError, IndexError):
                continue
            out.append({"signature": e["signature"], "area": t["area"] or "-", "title": t["title"],
                        "fix": t["fixes"][0] if t["fixes"] else ""})
        return out

    def on_crash_reported(self, _d):
        """The crash agent diagnosed an error: save the plate and show the problem in the assistant."""
        try:
            self._autosave()
        except Exception:
            pass
        self._later(0, self._schedule_suggestions)

    def _show_crash(self, sig: str):
        from .crash_dialog import CrashDialog, entry_diagnosis, recent_crashes
        for e in recent_crashes():
            if e["signature"] == sig:
                CrashDialog(entry_diagnosis(e), self).exec()
                return

    def _column_map_key(self, o: SceneObject):
        disp = self._display_matrix(o)
        return (id(o.mesh), disp[:3, :3].tobytes())

    def _column_map_ready(self, o: SceneObject) -> bool:
        hit = self.__dict__.get("_column_maps", {}).get(o.uid)
        return hit is not None and hit[0] == self._column_map_key(o)

    def _build_column_maps(self, objs):
        """Build the collision maps of newly placed or turned parts in the background (~0.5 s each for a
        jaw model), then check collisions again."""
        if getattr(self, "_colmap_task", None) is not None:
            return                                         # one at a time; the next check picks up the rest
        from .. import collision
        # the parts are placed in the background too (a jaw's copy took a moment on the window's thread)
        jobs = [(o.uid, self._column_map_key(o), o.mesh, self._display_matrix(o)) for o in objs]

        def work(progress, cancelled):
            from .worker import yield_to_view
            yield_to_view()                              # not while the view is being turned
            return self._made_maps(jobs, cancelled)

        def done(res):
            cache = self.__dict__.setdefault("_column_maps", {})
            for uid, key, cmap, at in res:
                cache[uid] = (key, cmap, at)
            finish()
            self._collision_timer.start()

        def finish():
            t, self._colmap_task = self._colmap_task, None
            if t is not None:
                t.wait()
                t.deleteLater()

        from .worker import Task
        task = Task(work, self)
        self._colmap_task = task
        task.succeeded.connect(done)
        task.failed.connect(lambda _m: finish())
        task.start()

    @staticmethod
    def _made_maps(jobs, cancelled=None) -> list:
        """The collision maps asked for, [(uid, key, mesh, matrix)], several at once in the worker processes: one after the
        other a full plate took ~5 s, and Slice waited for them."""
        from .. import collision, parallel
        args = [(Mesh(mesh.vertices, mesh.faces), disp) for _u, _k, mesh, disp in jobs]
        if len(args) > 1 and not parallel.busy() and parallel.pool() is not None:
            maps = parallel.run_chunks(collision.map_job, args, cancelled=cancelled,
                                       weights=[len(a[0].faces) + 1 for a in args])
        else:
            maps = []
            for a in args:
                if cancelled is not None and cancelled():
                    raise InterruptedError
                maps.append(collision.map_job(*a))
        return [(uid, key, m, disp[:3, 3].copy()) for (uid, key, _mesh, disp), m in zip(jobs, maps)]

    def _column_map(self, o: SceneObject):
        """Collision map of a part where it is drawn (cached per shape; moving only shifts it)."""
        from .. import collision
        disp = self._display_matrix(o)
        key = (id(o.mesh), disp[:3, :3].tobytes())
        cache = self.__dict__.setdefault("_column_maps", {})
        hit = cache.get(o.uid)
        if hit is None or hit[0] != key:
            hit = (key, collision.ColumnMap(o.mesh.transform(disp)), disp[:3, 3].copy())
            cache[o.uid] = hit
        d = disp[:3, 3] - hit[2]
        return hit[1].shifted(d[0], d[1], d[2])

    @staticmethod
    def _pair_key(a, b, mesh_a, mesh_b, ma, mb) -> tuple:
        return (a, b, id(mesh_a), id(mesh_b), ma[:3, :3].tobytes(), mb[:3, :3].tobytes(),
                np.round(mb[:3, 3] - ma[:3, 3], 4).tobytes())

    def _close_look(self, a, b, spots, ask: list | None = None) -> bool:
        """Do two parts really touch, where the coarse maps say they may? Remembered while neither moves by itself.
        ``ask``: what is not known yet is put there instead of being worked out now (``_look_closer``)."""
        from .. import collision
        by_uid = {o.uid: o for o in self.objects}
        oa, ob = by_uid[a], by_uid[b]
        ma, mb = self._display_matrix(oa), self._display_matrix(ob)
        key = self._pair_key(a, b, oa.mesh, ob.mesh, ma, mb)
        known = self.__dict__.setdefault("_touch_known", {})
        if key not in known:
            if len(known) > 5000:
                known.clear()
            if ask is not None:
                ask.append((key, oa.mesh, ma, ob.mesh, mb, spots))
                return False
            known[key] = collision.close_look(oa.mesh.transform(ma), ob.mesh.transform(mb), spots, 0.5)
        return known[key]

    @staticmethod
    def _looked(asked, cancelled=None) -> dict:
        from .. import collision, parallel
        from .worker import yield_to_view
        out = {}
        if len(asked) > 1 and not parallel.busy() and parallel.pool() is not None:
            def only(m):                                 # without what is kept on the mesh
                return Mesh(m.vertices, m.faces)
            try:
                got = parallel.run_chunks(collision.look_job, [(only(ma), xa, only(mb), xb, spots)
                                                               for _k, ma, xa, mb, xb, spots in asked], cancelled=cancelled)
            except InterruptedError:
                return out
            return {a[0]: hit for a, hit in zip(asked, got)}
        for key, mesh_a, ma, mesh_b, mb, spots in asked:
            if cancelled is not None and cancelled():
                break                                    # closing: a pair can take a second
            yield_to_view()                              # not while the view is being turned
            out[key] = collision.close_look(mesh_a.transform(ma), mesh_b.transform(mb), spots, 0.5)
        return out

    def _look_closer(self, asked: list):
        """The close look on a thread, then the check again: it held the window over a second on 15 of the 35 long
        stalls of 27-28.12. Until then those pairs stay as they were."""
        if self.__dict__.get("_close_task") is not None:
            return                                       # one at a time; the check after it asks for the rest

        def finish():
            t, self._close_task = self._close_task, None
            if t is not None:
                t.wait()
                t.deleteLater()

        def done(res):
            self.__dict__.setdefault("_touch_known", {}).update(res)
            finish()
            self._collision_timer.start()

        from .worker import Task
        task = self._close_task = Task(lambda progress, cancelled: self._looked(asked, cancelled), self)
        task.succeeded.connect(done)
        task.failed.connect(lambda _m: finish())
        task.start()

    def _collisions_now(self):
        """The collision check as the parts stand at this moment, for Slice. The usual check leaves its answer to a
        later round while a part's outline is still being worked out, and Slice then went by the round before:
        parts long moved apart were still called touching, and ones just moved together were not (25.12)."""
        from .. import collision
        parts = [o for o in self.objects if o.role != "cutter"]
        if 1 < len(parts) <= 80:
            jobs = [(o.uid, self._column_map_key(o), o.mesh, self._display_matrix(o)) for o in parts
                    if not self._column_map_ready(o)]
            if jobs:
                made = self._in_background(lambda: self._made_maps(jobs))
                cache = self.__dict__.setdefault("_column_maps", {})
                for uid, key, cmap, at in made:
                    cache[uid] = (key, cmap, at)
            asked: list = []
            collision.colliding_pairs({o.uid: self._column_map(o) for o in parts}, 0.5,
                                      lambda a, b, spots: self._close_look(a, b, spots, asked))
            if asked:
                self.__dict__.setdefault("_touch_known", {}).update(self._in_background(lambda: self._looked(asked)))
        self._check_collisions()

    # ---- the other plates, made ready while nothing else is asked for ------------------------------------
    AHEAD_AT_ONCE = 2        # models worked on together: the other processors stay free for what the user does

    def _placed_on(self, o: SceneObject, cfg) -> np.ndarray:
        """``_display_matrix`` of a model on a plate that prints with ``cfg`` (another plate's printer)."""
        m = o.world_matrix()
        if (o.support_points is not None and cfg["technology"] == "sla" and not o.direct
                and cfg["sla_process"] != "polyjet"):
            m[2, 3] += o.lift(cfg)
        return m

    def _ahead_soon(self):
        t = self.__dict__.get("_ahead_timer")
        if t is None:
            t = self._ahead_timer = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(self._prepare_ahead)
        t.start(1200)

    def _prepare_ahead(self):
        """The models of the plates not shown: what showing them, and Slice there, needs to know about them
        (``ready.job``), a few at a time in the worker processes. A slice, a support build and a view that is being
        turned go first."""
        from .. import parallel, ready
        from .viewer import Viewer
        if self.__dict__.get("_closed") or not self.async_supports or self.plate_count() < 2 \
                or _alive(self.__dict__.get("_ahead_task")):
            return                                       # one round at a time; its end asks for the next
        if getattr(self, "_long_job", 0) or self.viewer.interacting or parallel.busy() or self._sup_pending \
                or getattr(self, "_sup_task", None) is not None or (self.task is not None and self.task.isRunning()):
            self._ahead_soon()
            return
        light, n, here = Viewer.LOD_FACES // 2, self.plate_count(), self.plate_index()
        tried, maps = self.__dict__.setdefault("_ahead_tried", {}), self.__dict__.setdefault("_column_maps", {})
        todo = []
        for k in sorted((k for k in range(n) if k != here), key=lambda k: (abs(k - here), k < here)):
            cfg = None
            parts = [o for o in self.plate_objects(k) if o.role != "cutter"]
            for o in parts:
                world = o.world_matrix()
                key = (id(o.mesh), world[:3, :3].tobytes())
                hit = maps.get(o.uid)
                if tried.get(o.uid) == key or (hit is not None and hit[0] == key and ready.known(o, light)):
                    continue
                cfg = cfg if cfg is not None else self.plate_config(k)
                todo.append((o, key, o.mesh, world, self._placed_on(o, cfg)))
                if len(todo) >= self.AHEAD_AT_ONCE:
                    break
            if not todo and self._pairs_ahead(k, parts):
                return
            if todo:
                break
        if not todo:
            return
        args = [(m.vertices, m.faces, o.name or "", world, placed, light) for o, _k, m, world, placed in todo]

        def done(results):
            for (o, key, mesh, _w, placed), res in zip(todo, results or []):
                if o.mesh is mesh:                       # not repaired or closed meanwhile
                    ready.keep(o, res, light)
                    maps[o.uid] = (key, res["map"], placed[:3, 3].copy())

        for o, key, *_rest in todo:                      # asked once: one that fails is worked out when it is shown
            tried[o.uid] = key
        self._run_ahead(lambda progress, cancelled: ready.run(args, cancelled), done)

    def _run_ahead(self, work, done):
        from .worker import Task
        task = self._ahead_task = Task(work, self)

        def ended():
            if self.__dict__.get("_ahead_task") is task:
                self._ahead_task = None
            task.deleteLater()
            if not self.__dict__.get("_closed"):
                self._ahead_timer.start(60)
        task.succeeded.connect(done)
        task.finished.connect(ended)
        task.start()

    def _pairs_ahead(self, k: int, parts: list) -> bool:
        """Do models of plate ``k`` touch, where the coarse maps say they may? Asked ahead, once for the way they stand.
        True when it started."""
        from .. import collision
        if not 1 < len(parts) <= 80:
            return False
        cfg, maps = self.plate_config(k), self._column_maps
        at = {o.uid: (o.mesh, self._placed_on(o, cfg)) for o in parts}
        stand = tuple((u, id(m), x.tobytes()) for u, (m, x) in at.items())
        looked = self.__dict__.setdefault("_ahead_pairs", {})
        if looked.get(k) == stand or any(o.uid not in maps for o in parts):
            return False
        looked[k] = stand
        placed = {}
        for u, (_m, x) in at.items():
            _key, cmap, was = maps[u]
            placed[u] = cmap.shifted(*(x[:3, 3] - was))
        known = self.__dict__.setdefault("_touch_known", {})

        def work(progress, cancelled):
            asked = []

            def close(a, b, spots):
                (ma, xa), (mb, xb) = at[a], at[b]
                key = self._pair_key(a, b, ma, mb, xa, xb)
                if key not in known:
                    asked.append((key, ma, xa, mb, xb, spots))
                return False
            collision.colliding_pairs(placed, 0.5, close)
            return self._looked(asked, cancelled) if asked else {}
        self._run_ahead(work, known.update)
        return True

    def _check_collisions(self):
        """Parts touching or closer than 0.5 mm turn red, with a warning above the view."""
        from .. import collision
        parts = [o for o in self.objects if o.role != "cutter"]
        pairs = []
        if 1 < len(parts) <= 80:
            missing = [o for o in parts if not self._column_map_ready(o)]
            if missing and self.async_supports:
                self._build_column_maps(missing)          # the check runs again when they are ready
                return
            maps = {o.uid: self._column_map(o) for o in parts}
            asked = [] if self.async_supports else None
            pairs = collision.colliding_pairs(maps, 0.5, lambda a, b, spots: self._close_look(a, b, spots, asked))
            if asked:
                before, open_ = getattr(self, "_collision_pairs", []), {(x[0][0], x[0][2]) for x in asked}
                pairs += [p for p in before if p in open_ and p not in pairs]
                self._look_closer(asked)
        colliding = {u for p in pairs for u in p}
        changed = colliding != getattr(self, "_colliding", set())
        self._colliding = colliding
        self._collision_pairs = pairs
        if changed:
            cfg = self.settings.config()
            outside = {o.uid for o in out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=plate_rect(cfg), region=plate_region(cfg))}
            for o in self.objects:
                if o.role != "cutter" and o.uid not in outside:
                    self.viewer.set_object_state(o.uid, "collision" if o.uid in colliding else "normal")
        if pairs:
            names = {o.uid: o.name or "model" for o in self.objects}

            def short(n):
                return n if len(n) <= 28 else n[:12] + "…" + n[-14:]
            text = ", ".join(f"{short(names[a])} ↔ {short(names[b])}" for a, b in pairs[:3]) + ("…" if len(pairs) > 3 else "")
            self._collision_text = "⚠ " + tr("collision_warning").format(text)
            self.collision_label.setText("⚠ " + tr("collision_short").format(len(colliding)))
            tip = "\n".join(f"{names[a]} ↔ {names[b]}" for a, b in pairs)
            self.collision_label.setToolTip(tip)
            self.collision_banner.setToolTip(tip)
            self.collision_wrap.adjustSize()
            self.collision_wrap.show()
            self.collision_wrap.raise_()
        else:
            self.collision_wrap.hide()

    def _overlapping_count(self) -> int:
        """Parts whose footprints overlap another part (they would print fused). Outlines not worked out yet
        are made in the worker pool (on the window's thread they held it ~1 s after opening or turning
        models); meanwhile the last count stands, and the suggestions are looked at again once they are in."""
        from ..layout import footprint, footprint_ready
        parts = [o for o in self.objects if o.role != "cutter"]
        if len(parts) < 2 or len(parts) > 60:
            return 0
        missing = [o for o in parts if not footprint_ready(o)]
        if missing and self.async_supports:
            self._make_footprints(missing)
            return self.__dict__.get("_overlap_last", 0)
        cache = self.__dict__.setdefault("_footprints", {})
        prints = []
        from shapely import affinity
        for o in parts:
            # the outline only changes with rotation / scale; moving just shifts it
            key = (id(o.mesh), o.matrix().tobytes())
            hit = cache.get(o.uid)
            if hit is None or hit[0] != key:
                hit = (key, footprint(o), o.x, o.y)
                cache[o.uid] = hit
            prints.append(affinity.translate(hit[1], o.x - hit[2], o.y - hit[3]))
        bad = set()
        for i in range(len(prints)):
            for j in range(i + 1, len(prints)):
                if prints[i].intersection(prints[j]).area > 1.0:
                    bad |= {i, j}
        self._overlap_last = len(bad)
        return len(bad)

    def _make_footprints(self, parts):
        """The outlines of ``parts`` (as they are turned now) in the worker pool, one batch at a time."""
        if getattr(self, "_fp_task", None) is not None:
            return                                   # the next look at the suggestions picks up the rest
        from .. import layout
        jobs = [(o, Mesh(o.mesh.vertices, o.mesh.faces), o.world_matrix().copy()) for o in parts]

        def work(progress, cancelled):
            from .. import parallel
            args = [(m, mat) for _o, m, mat in jobs]
            if parallel.busy() or parallel.pool() is None:
                return [layout.footprint_job(*a) for a in args]
            return parallel.run_chunks(layout.footprint_job, args, cancelled=cancelled,
                                       weights=[len(m.faces) + 1 for _o, m, _x in jobs])

        def finish():
            t, self._fp_task = self._fp_task, None
            if t is not None:
                t.wait()
                t.deleteLater()

        def done(results):
            for (o, _m, _x), (key, shape) in zip(jobs, results):
                layout.keep_footprint(o, key, shape)
            finish()
            self._schedule_suggestions()

        from .worker import Task
        task = self._fp_task = Task(work, self)
        task.succeeded.connect(done)
        task.failed.connect(lambda _m: finish())
        task.start()

    def _refresh_suggestions(self):
        if not self.assistant.enabled:
            items = []
        else:
            items = self.assistant.suggestions(self._scene_context())
        self.assistant_panel.set_suggestions(items)
        self.assistant_panel.set_learning(self.assistant.enabled, self.assistant.summary())
        self.assistant_panel.set_support_rules(self.assistant.support_zone_rows())
        problems = [s for s in items if s.kind == "problem"]
        self.assistant_btn.setText(f"{tr('assistant')} ({len(items)})" if items else tr("assistant"))
        self.assistant_btn.setIcon(theme.icon("bulb", theme.WARNING if problems else (theme.ACCENT if items else theme.TEXT), 18))
        new = {s.id for s in problems} - self._seen_problems
        if new:
            self._seen_problems |= new
            self._blink_assistant()                   # not opened: its lamp blinks, the user chooses
        self._analyse_orientations()

    def _orient_key(self, o: SceneObject) -> bytes:
        return o.matrix().tobytes() + self.settings.config()["technology"].encode()

    def _analyse_orientations(self):
        """Background: how much better would auto-orient be for each model? (feeds a suggestion)"""
        if self._orient_task is not None and self._orient_task.isRunning():
            return
        cfg = self.settings.config()
        tech, angle = cfg["technology"], cfg["support_angle"]
        todo = [o for o in self.objects if self._orient_gain.get(o.uid, (None,))[0] != self._orient_key(o)]
        if not todo or not self.assistant.enabled:
            return
        o = todo[0]
        key = self._orient_key(o)
        from .. import dental_cad
        if tech == "sla" and (self._is_crown(o, cfg) or dental_cad.model_type_of(o.name, o.mesh) == "die"):
            # turned by their own rules (opening up / standing on the base): measured against the free best,
            # a crown was offered "auto orient" again and again, and Auto orient could never take it
            self._orient_gain[o.uid] = (key, 0.0)
            QTimer.singleShot(0, self._analyse_orientations)
            return
        weights = self.assistant.orient_weights(tech)
        source, placed_at = o.mesh, o.matrix().copy()
        uid = o.uid

        def work(progress, cancelled):
            from .worker import yield_to_view
            yield_to_view()                              # not while the view is being turned
            # a light copy keeps it quick - made here, not on the window's thread (up to 3.3 s there: the
            # lab's performance log)
            mesh = orient.sampled(source, 12000).transform(placed_at)
            now = float(orient.current_features(mesh, tech, angle) @ weights)
            yield_to_view()
            dirs = orient.candidate_directions(mesh, tech, 160)
            yield_to_view()
            best = float((orient.features(mesh, tech, angle, dirs) @ weights).min())
            return 0.0 if now <= 1e-9 else max(0.0, 1.0 - best / now)

        def done(gain):
            self._orient_gain[uid] = (key, gain)
            self._schedule_suggestions()

        self._orient_task = Task(work, self)
        self._orient_task.succeeded.connect(done)
        self._orient_task.start()

    def _apply_suggestion(self, s):
        a, args = s.action, s.action_args
        if a == "set":
            for k, v in args.items():
                self.settings.set_value(k, v)
        elif a == "auto_orient_all":
            self._select_uid(None)
            self.auto_orient_selected()
        elif a == "auto_layout":
            self.auto_layout(scope="all", dialog=False)
        elif a == "auto_orient":
            self._select_uid(args["uid"])
            self.auto_orient_selected()
        elif a == "repair_like_before":
            o = next((x for x in self.objects if x.uid == args["uid"]), None)
            recipe = self._repair_offers.pop(args["uid"], None)
            if o is not None and recipe is not None:
                self._push_undo()
                fp = self._repair_fingerprint(o)
                QApplication.setOverrideCursor(Qt.WaitCursor)
                try:
                    self._apply_repair_recipe(o, recipe)
                finally:
                    QApplication.restoreOverrideCursor()
                self.assistant.learn_repair(fp, recipe)          # choosing it again confirms it
                self._objects_changed()
                self.status.setText(tr("rr_done").format(o.name, self._recipe_text(recipe)))
        elif a in ("support_islands", "denser_supports"):      # "denser_supports": a suggestion saved earlier
            self.support_all_islands()
        elif a == "multiply":
            if self.objects:
                self._select_uid(self.objects[0].uid)
                self.multiply_selected()
        elif a == "save_default":
            self._save_as_default(args["key"], args["value"])
        elif a == "show_crash":
            self._show_crash(args["signature"])
            return                              # keep it listed until dismissed
        self._dismissed_session.add(s.id)
        self._schedule_suggestions()

    def _save_as_default(self, key: str, value):
        """Write a setting the user keeps choosing into their copy of the matching profile."""
        st = self.settings
        cat = SCHEMA_BY_KEY[key].category
        if cat in ("material", "exposure"):
            kind, pid = "materials", st.material_id
        elif cat == "printer" or cat == "gcode":
            kind, pid = "printers", st.printer_id
        else:
            kind, pid = "qualities", st.quality_id
        prof = profiles.load(kind).get(pid)
        if not prof:
            return
        values = dict(prof.get("values", {}))
        values[key] = value
        profiles.save_user_profile(kind, profiles.display_name(prof), values, st.technology, pid=pid,
                                   vendor=prof.get("vendor", "User"))
        st.overrides.pop(key, None)
        st.rebuild()
        self.status.setText(tr("saved_default").format(profiles.display_name(prof)))

    def _dismiss_suggestion(self, s):
        if s.persistent_dismiss:
            self.assistant.dismiss(s.id)
        else:
            self._dismissed_session.add(s.id)
        self._schedule_suggestions()

    def _ask_print_feedback(self):
        self.assistant_panel.ask_print_feedback()
        self._refresh_suggestions()
        self._blink_assistant()                       # after slicing / sending: blinks, does not open

    def _on_print_report(self, outcome):
        cfg = self.settings.config()
        extra = self.assistant.record_print(outcome, cfg["technology"], cfg)
        self.status.setText(tr("print_thanks"))
        items = extra + self.assistant.suggestions(self._scene_context())
        self.assistant_panel.set_suggestions(items)
        self.assistant_panel.set_learning(self.assistant.enabled, self.assistant.summary())
        self.assistant_panel.set_support_rules(self.assistant.support_zone_rows())

    def _on_learning_toggled(self, on):
        self.assistant.set_enabled(on)
        self._refresh_suggestions()

    def _on_learning_reset(self):
        if QMessageBox.question(self, tr("assistant"), tr("learning_reset_q")) == QMessageBox.Yes:
            self.assistant.reset()
            self._refresh_suggestions()

    # ------------------------------------------------------------ shared learning (all the user's computers)
    def _init_learning_share(self):
        share = self.store.value("learning_share", "true") == "true"
        self.assistant_panel.share_box.blockSignals(True)
        self.assistant_panel.share_box.setChecked(share)
        self.assistant_panel.share_box.blockSignals(False)
        if share:
            self._learn_sync_timer.start()
            self._later(90 * 1000, lambda: self.sync_learning(manual=False))
        self._show_sync_status()

    def _on_share_toggled(self, on: bool):
        self.store.setValue("learning_share", "true" if on else "false")
        if on:
            self._learn_sync_timer.start()
            self.sync_learning(manual=True)
        else:
            self._learn_sync_timer.stop()
        self._show_sync_status()

    def _show_sync_status(self, text: str | None = None):
        if text is None:
            last = self.store.value("learning_sync_last", "")
            n = int(self.store.value("learning_sync_peers", 0) or 0)
            if self.store.value("learning_share", "true") != "true":
                text = tr("learn_sync_off")
            elif last:
                text = tr("learn_sync_last").format(last, n)
            else:
                text = tr("learn_sync_never")
        self.assistant_panel.sync_status.setText(text)

    def sync_learning(self, manual: bool = False):
        """Upload what this computer's assistant learned and merge in what the user's other computers learned
        (their Firebase project, under the Google account this computer is linked to)."""
        import socket
        from .. import learning_sync, remote
        if self._learn_sync_task is not None and self._learn_sync_task.isRunning():
            return
        if not self.assistant.enabled:
            if manual:
                self._show_sync_status(tr("learn_layout_off"))
            return
        cfg, st = self.remote.config(), self.remote.state()
        if cfg is None or not st.get("owner") or not st.get("refresh_token"):
            self._show_sync_status(tr("learn_sync_link"))
            if manual and QMessageBox.question(self, tr("learn_share"), tr("learn_sync_link_q")) == QMessageBox.Yes:
                self.remote_control()
            return
        text = learning_sync.snapshot(self.assistant.data)
        name = st.get("name") or socket.gethostname() or "UniSlicer"
        folder = self.remote.folder

        def work(progress, cancelled):
            try:                                     # a short-lived connect: no persistent link is held open
                return remote.sync_learning_once(cfg, folder, text, name)
            except remote.RemoteError as e:          # offline, a blocked or inspected connection: not a bug
                return remote.RemoteError(str(e))

        def done(others):
            import time as _t
            if isinstance(others, remote.RemoteError):
                failed(str(others))
                return
            try:
                seen = json.loads(self.store.value("learning_sync_seen", "{}") or "{}")
            except ValueError:
                seen = {}
            new, seen = learning_sync.fresh(others, seen)
            self.store.setValue("learning_sync_seen", json.dumps(seen))
            merged = learning_sync.merge(self.assistant.data, [{k: v for k, v in o.items() if k != "_from"}
                                                               for o in new])
            for k in learning_sync.LOCAL_ONLY:
                if k in self.assistant.data:
                    merged[k] = self.assistant.data[k]
            self.assistant.data = merged
            self.assistant.save()
            stamp = _t.strftime("%H:%M")
            self.store.setValue("learning_sync_last", stamp)
            self.store.setValue("learning_sync_peers", len(others))
            self._show_sync_status()
            self.assistant_panel.set_learning(self.assistant.enabled, self.assistant.summary())
            self.assistant_panel.set_support_rules(self.assistant.support_zone_rows())
            if manual:
                self.status.setText(tr("learn_sync_done").format(len(others)))

        def failed(msg):
            self._show_sync_status(tr("learn_sync_failed").format(remote.explain(msg) if msg else "?"))

        self._learn_sync_task = Task(work, self)
        self._learn_sync_task.succeeded.connect(done)
        self._learn_sync_task.failed.connect(failed)
        self._learn_sync_task.start()

    def export_learning(self):
        """Assistant › Export learning: everything it learned, as a file to take to another computer."""
        import time as _time
        last = self.store.value("learning_dir", os.path.expanduser("~"))
        name = f"UniSlicer-learning-{_time.strftime('%Y-%m-%d')}.json"
        path, _ = QFileDialog.getSaveFileName(self, tr("learning_export"), os.path.join(last, name), "JSON (*.json)")
        if not path:
            return
        try:
            self.assistant.export_to(path)
        except OSError as exc:
            QMessageBox.critical(self, tr("learning_export"), str(exc))
            return
        self.store.setValue("learning_dir", os.path.dirname(path))
        self.status.setText(tr("learning_exported").format(path))

    def import_learning(self):
        """Assistant › Import learning: replace what it learned here with an exported file."""
        last = self.store.value("learning_dir", os.path.expanduser("~"))
        path, _ = QFileDialog.getOpenFileName(self, tr("learning_import"), last, "JSON (*.json)")
        if not path:
            return
        if QMessageBox.question(self, tr("learning_import"), tr("learning_import_q")) != QMessageBox.Yes:
            return
        if not self.assistant.import_from(path):
            QMessageBox.warning(self, tr("learning_import"), tr("learning_import_bad"))
            return
        self.store.setValue("learning_dir", os.path.dirname(path))
        self._refresh_suggestions()
        self.status.setText(tr("learning_imported"))

    # ================================================================ files
    def save_project(self):
        last = self.store.value("project_dir", os.path.expanduser("~"))
        name = (self.objects[0].name if self.objects else "project") or "project"
        path, _ = QFileDialog.getSaveFileName(self, tr("save_project"), os.path.join(last, name + project.EXTENSION),
                                              tr("project_filter"))
        if not path:
            return
        if not path.endswith(project.EXTENSION):
            path += project.EXTENSION
        objs, plates, shown = self._plates_for_save()
        # written on a background thread from a snapshot, as the autosave is: a day's plates took 24 s with the
        # window frozen (15.12)
        snapshot = [o.duplicate() for o in objs]
        for copy, o in zip(snapshot, objs):
            copy.name = o.name
        state, count = self.settings.state(), self.plate_count()
        each = [self.plate_settings(k) for k in range(count)]

        def work(progress, cancelled):
            project.save(path, snapshot, state, plates, shown, count, each)     # put in place whole, or not at all
            return path

        def failed(msg):
            QMessageBox.critical(self, tr("save_project"), msg)

        def done(_):
            self.store.setValue("project_dir", os.path.dirname(path))
            self.status.setText(tr("export_done").format(path))
        self.status.setText(tr("project_saving").format(os.path.basename(path)))
        task = Task(work, self)
        task.succeeded.connect(done)
        task.failed.connect(failed)
        # a save is never cut short as the window closes (waited for, as an export is)
        self._export_tasks = [t for t in getattr(self, "_export_tasks", []) or [] if t.isRunning()] + [task]
        task.start()

    def _remember_file(self, path: str):
        try:
            recent = json.loads(self.store.value("recent_files", "[]"))
        except (TypeError, ValueError):
            recent = []
        path = os.path.abspath(path)
        recent = [path] + [p for p in recent if p != path]
        self.store.setValue("recent_files", json.dumps(recent[:10]))

    def _fill_recent(self):
        self.recent_menu.clear()
        try:
            recent = [p for p in json.loads(self.store.value("recent_files", "[]")) if os.path.exists(p)]
        except (TypeError, ValueError):
            recent = []
        if not recent:
            a = self.recent_menu.addAction(tr("recent_empty"))
            a.setEnabled(False)
            return
        for p in recent:
            fn = (lambda _=False, p=p: self.open_project(p)) if p.endswith(project.EXTENSION) else (lambda _=False, p=p: self.load_files([p]))
            self.recent_menu.addAction(os.path.basename(p), fn).setToolTip(p)
        self.recent_menu.addSeparator()
        self.recent_menu.addAction(tr("recent_clear"), lambda: self.store.setValue("recent_files", "[]"))

    def _autosave_path(self) -> str:
        return os.path.join(profiles.USER_DIR, "autosave" + project.EXTENSION)

    def _autosave(self):
        """Save the plate every two minutes, so a crash or power cut loses little work."""
        objs, plates, shown = self._plates_for_save()
        if not objs or (self.task is not None and self.task.isRunning()):
            return
        running = getattr(self, "_autosave_task", None)
        if running is not None and running.isRunning():
            return
        # a snapshot is written on a background thread, so the window never pauses for it
        snapshot = [o.duplicate() for o in objs]
        for copy, o in zip(snapshot, objs):
            copy.name = o.name
        state, count = self.settings.state(), self.plate_count()
        each = [self.plate_settings(k) for k in range(count)]
        path = self._autosave_path()

        def work(progress, cancelled):
            os.makedirs(profiles.USER_DIR, exist_ok=True)
            tmp = path + ".tmp"
            project.save(tmp, snapshot, state, plates, shown, count, each)
            return project.replace_retry(tmp, path)   # locked for good: skip this round, the next one saves

        task = Task(work, self)
        task.succeeded.connect(lambda ok: ok and self.store.setValue("autosave_clean", "false"))
        self._autosave_task = task
        task.start()

    def save_for_restart(self) -> bool:
        """The plates written to the autosave now, before the program starts itself again (the 3D view stopped
        drawing): that start opens them. They were lost - closing says there is nothing to recover."""
        objs, plates, shown = self._plates_for_save()
        if not objs:
            return False
        running = getattr(self, "_autosave_task", None)
        if running is not None and running.isRunning():
            running.wait(20000)
        path, count = self._autosave_path(), self.plate_count()
        try:
            os.makedirs(profiles.USER_DIR, exist_ok=True)
            project.save(path + ".tmp", objs, self.settings.state(), plates, shown, count,
                         [self.plate_settings(k) for k in range(count)])
            return bool(project.replace_retry(path + ".tmp", path))
        except Exception as exc:
            from . import gl_platform
            gl_platform.note("saving the plate before a restart", exc)
            return False

    def offer_recovery(self):
        """After a crash: offer the plate saved by autosave. After the program's own restart: open it."""
        resumed = bool(os.environ.pop("UNISLICER_RESUME", ""))
        path = self._autosave_path()
        if self.store.value("autosave_clean", "true") != "false" or not os.path.exists(path) or self.objects \
                or self._other_plate_objects():
            return
        ans = QMessageBox.Yes if resumed else QMessageBox.question(
            self, tr("recover_title"), tr("recover_text"), QMessageBox.Yes | QMessageBox.No)
        if ans == QMessageBox.Yes:
            self.open_project(path)
        self.store.setValue("autosave_clean", "true")

    def open_project(self, path: str | None = None):
        if not path:
            last = self.store.value("project_dir", os.path.expanduser("~"))
            path, _ = QFileDialog.getOpenFileName(self, tr("open_project"), last, tr("project_filter"))
            if not path:
                return
        try:
            objects, state, book, shown = project.load_book(path)
        except Exception as exc:
            QMessageBox.critical(self, tr("project_error"), f"{os.path.basename(path)}\n\n{exc}")
            return
        if len(book) > 1 or self.plate_count() > 1:
            # a project of plates (or the window holds plates): it takes the place of all of them; that is not
            # undone with Ctrl+Z, as a move between plates is not
            if self.task is not None and self.task.isRunning() and self.task is not self.__dict__.get("_pre_task"):
                self.status.setText(tr("plates_busy"))
                return
            if self.preview_btn.isChecked():
                self.set_mode("prepare")
            for o in self.objects + self._other_plate_objects():
                self.viewer.remove_object(o.uid)
            each = list((state or {}).get("plate_settings") or [])
            self.__dict__["_plates"] = [{"objects": list(lst), **({"settings": each[k]} if k < len(each) and each[k]
                                                                    else {})} for k, lst in enumerate(book)]
            self._plate_i = shown
            self.objects = []
            self._undo, self._redo = [], []
            self._invalidate()
            self.__dict__.pop("_last_result", None)
            objects = list(book[shown])
        else:
            self._push_undo()
        self.store.setValue("project_dir", os.path.dirname(path))
        if os.path.abspath(path) != os.path.abspath(self._autosave_path()):
            self._remember_file(path)
        if state:
            self.settings.load_state(state)
            last = str(self.store.value("last_raft_type", "") or "")
            # the project's models keep their rafts; one added to it takes the raft picked last
            self._new_model_raft = last if "sla_raft_type" not in (state.get("overrides") or {}) else ""
            if state.get("printer") == self.settings.printer_id:
                # its models stand where they were saved: not a printer change that brings them along to the new
                # plate's middle or arranges them anew (Benny 1.1.2027). Another printer than the saved one: as before
                self._plate = plate_rect(self.settings.config())
        self.objects = objects
        self._release_old_plate()
        self._apply_printer()
        self._refresh_objects(select=objects[0].uid if objects else None)
        self._plates_changed(now=True)
        self.viewer.fit_objects()

    def _plates_for_save(self) -> tuple[list, list, int]:
        """(every part of every plate, the plate of each, the plate shown) for the project and the autosave."""
        objs, plates = [], []
        for k in range(self.plate_count()):
            for o in self.plate_objects(k):
                objs.append(o)
                plates.append(k)
        return objs, plates, self.plate_index()

    # ------------------------------------------------------------ GrabCAD Print (Stratasys)
    def _opening_grabcad(self) -> bool:
        return _alive(getattr(self, "_grabcad_task", None))

    @staticmethod
    def _grabcad_printers() -> list:
        """The J5 printers of GrabCAD Print's own list, called by the names they have in UniSlicer."""
        from .. import grabcad, network
        names = {p.host.strip(): p.name for p in network.load_printers() if p.kind == "stratasys"}
        found = grabcad.printers()
        return [dict(p, name=names.get(p["host"]) or (p["name"] if len(found) == 1 else f"{p['name']} ({p['host']})"))
                for p in found]

    def open_in_grabcad(self):
        """The plate's models opened in GrabCAD Print, a file for each, with a list of the shades to pick there.
        Nothing is sent to a printer: that is done by a person in GrabCAD Print."""
        from .. import grabcad
        from .grabcad_dialog import GrabcadDialog
        if self._opening_grabcad() or not any(o.role != "cutter" for o in self.objects):
            return
        before = list(self.objects)
        if any(o not in before for o in self._join_dentures(before, allow_open=True)):   # e.g. another printer's
            self._refresh_objects()
        cfg = self.settings.config()
        models = [o for o in self.objects if o.role != "cutter"]

        def parts_of(o):
            mesh = sla._shrink_compensate(o.world_mesh(), cfg)       # set by the user: the file carries it
            return grabcad.bodies(o.name or "model", mesh, o.material, o.regions)

        def listed():
            return [(o.name or "model", [(s, k) for _n, _m, s, k in parts_of(o)]) for o in models]

        def pick():
            self.dental_shades_dialog(models)
            return listed()
        cut = any(o.role == "cutter" for o in self.objects)
        left_out = [o.name or "model" for o in models if cut or o.labels or len(o.drain_holes)]
        dental = "truedent" in str(cfg["pj_material"]).lower() or any(o.regions or o.material for o in models)
        exe = grabcad.program()
        known = self._grabcad_printers() if exe else []
        now = grabcad.last_printer()
        open_now = bool(known) and grabcad.running()
        want = str(self.store.value("grabcad_printer", "") or "")
        if open_now or want not in [p["id"] for p in known]:
            want = now
        dlg = GrabcadDialog(listed(), dental, left_out, pick, self, known, want, now if open_now else None)
        if dlg.exec() != QDialog.Accepted:
            return
        printer = dlg.printer()
        if printer:
            self.store.setValue("grabcad_printer", printer)
        folder = grabcad.new_folder(os.path.join(os.path.expanduser("~"), ".unislicer", "grabcad"))
        ready = [(o.name or "model", parts_of(o)) for o in models]
        total = len(ready)
        # the plate for UniSlicer Go: under the J5 it was opened for (Benny 1.1.2027); it was opened, not sent
        j5 = next((p for p in known if p["id"] == (printer or now) and p.get("host")), None)
        try:
            share = self._plate_to_share("grabcad", j5["name"], j5["host"].strip(), models, "", 0.0, cfg) if j5 else None
        except Exception:                                # only the phone's picture: never in the way of opening
            share = None
        self.status.setText(tr("gc_opening").format(1, total))

        def work(progress, cancelled):
            paths = grabcad.write(folder, ready)
            return (grabcad.open_files(exe, paths, progress, cancelled, printer=printer) if exe else None), folder

        def done(res):
            n, where = res
            if n and share:
                share()
            self.status.setText("")
            if n is None:
                QMessageBox.warning(self, tr("gc_title"), tr("gc_missing").format(where))
            elif n < total:
                QMessageBox.warning(self, tr("gc_title"), tr("gc_some").format(n, total, where))
            else:
                self.status.setText(tr("gc_opened").format(n))
            if n and printer and grabcad.last_printer() != printer:
                name = next((p["name"] for p in known if p["id"] == printer), printer)
                QMessageBox.warning(self, tr("gc_title"), tr("gc_other_printer").format(name))

        task = self._grabcad_task = Task(work, self)
        task.progress.connect(lambda _s, f: self.status.setText(
            tr("gc_opening").format(min(total, int(round(f * total)) + 1), total)))
        task.succeeded.connect(done)
        task.failed.connect(lambda msg: msg and QMessageBox.critical(self, tr("gc_title"), msg))
        task.finished.connect(lambda: self._later(0, self._update_export))
        task.start()
        self._update_export()

    def send_to_formlabs(self):
        """Send the plate (or the selected models) to a Formlabs printer through PreFormServer."""
        from .. import formlabs
        from .formlabs_dialog import FormlabsDialog
        if not [o for o in self.objects if o.role != "cutter"]:
            self.status.setText(tr("fl_nothing"))
            return
        cfg = self.settings.config()
        # the models that will be sent (the selection, or the whole plate): block if any is off the plate, so a
        # part that would be cut off or re-arranged by PreForm is caught here, not on the printer
        chosen = [o for o in (self.selected_objects() or self.objects) if o.role != "cutter"]
        outside = out_of_bounds(chosen, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=plate_rect(cfg),
                                region=plate_region(cfg))
        if outside:
            self.viewer.set_alert({o.uid for o in outside})      # pulse them red until arranged back
            QMessageBox.warning(self, tr("fl_send"), tr("out_of_bounds").format(", ".join(o.name for o in outside)))
            return
        if getattr(self, "_formlabs", None) is None:
            self._formlabs = formlabs.Client(port=int(self.store.value("formlabs_port", formlabs.DEFAULT_PORT)))
            QApplication.instance().aboutToQuit.connect(self._formlabs.stop)

        def meshes(mode):
            chosen = [o for o in (self.selected_objects() or self.objects) if o.role != "cutter"]
            cfg = self.settings.config()
            out = []
            for o in chosen:
                m = o.world_mesh()
                if mode == "none" and cfg["technology"] == "sla" and cfg["support_enable"] and not o.direct:
                    lift = self._lift(o, cfg)
                    m = m.translated([0, 0, lift])
                    ocfg = o.config(cfg)       # each model's own supports (its type, its own settings), as shown
                    sup, _ = sla_supports.build_supports(m, ocfg, o.world_support_points(lift), label=self._raft_label_text(o, ocfg), label_frame=o.plate_frame())
                    m = Mesh.merge([m, sup], o.name)
                out.append((o.name or "model", m))
            return out

        name = _stem(self.objects[0].name or "UniSlicer")
        resin = ""
        mat = profiles.load("materials").get(self.settings.material_id or "", {})
        if mat.get("vendor") == "Formlabs":
            resin = mat.get("values", {}).get("material_name") or mat.get("name", "")
        dlg = FormlabsDialog(self.store, meshes, name, self._formlabs, self, material=resin)
        sent = [o for o in (self.selected_objects() or self.objects) if o.role != "cutter"]
        resins = {v.get("name"): v for v in profiles.load("materials").values() if v.get("vendor") == "Formlabs"}
        dlg.may_send = lambda name: self._confirm_crown_resin(sent, resins.get(name) or {"name": name},
                                                              self.settings.config())
        dlg.on_sent = lambda printer, info: self._log_plate(
            "formlabs", printer, "", sent, material=info.get("material"), lot=info.get("lot"),
            setting=info.get("setting"), est_s=info.get("time_s"), kept=self._sent_copy(sent),
            printed={"path": info["form"], "name": info.get("job") or name, "time_s": info.get("time_s"),
                     "setting": info.get("setting")} if info.get("form") else None)
        dlg.exec()
        self._show_formlabs_note()                       # UniSlicer's own supports may be the choice now

    def export_stl(self, selection_only: bool = False):
        if not self.objects:
            return
        chosen = self.selected_objects() if selection_only else self.objects
        cfg = self.settings.config()
        last = self.store.value("export_dir", os.path.expanduser("~"))
        name = self.objects[0].name or "model"
        path, _ = QFileDialog.getSaveFileName(self, tr("export_stl"), os.path.join(last, name + ".stl"), "STL (*.stl)")
        if not path:
            return
        models = [o for o in chosen if o.role != "cutter"]
        meshes = [o.world_mesh() for o in models]
        if cfg["technology"] == "sla" and cfg["support_enable"] and cfg["sla_process"] != "polyjet":
            parts = []
            for o, m in zip(models, meshes):
                lift = self._lift(o, cfg)
                lifted = m.translated([0, 0, lift])
                ocfg = o.config(cfg)           # each model's own supports (its type, its own settings), as shown
                sup, _ = sla_supports.build_supports(lifted, ocfg, o.world_support_points(lift), label=self._raft_label_text(o, ocfg), label_frame=o.plate_frame())
                parts += [lifted, sup]
            meshes = parts
        try:
            save_stl(Mesh.merge(meshes, name), path)
        except OSError as exc:
            QMessageBox.critical(self, tr("export_error"), str(exc))
            return
        self.store.setValue("export_dir", os.path.dirname(path))
        self.status.setText(tr("export_done").format(path))

    # ================================================================ export
    # ------------------------------------------------------------ estimate & job report (GrabCAD Print)
    def plate_estimate(self):
        from .. import estimate
        cfg = self.settings.config()
        supports = {}
        if cfg["technology"] == "sla" and cfg["support_enable"]:
            for o in self.objects:
                try:
                    local = self._built_supports(o, cfg)
                except Exception:
                    local = None
                if local is not None and len(local.faces):
                    supports[o.uid] = local.transform(self._display_matrix(o))
        return estimate.plate(self.objects, cfg, supports, (lambda o: self._lift(o, cfg)) if cfg["technology"] == "sla" else 0.0,
                              self.result)

    def estimate_dialog(self):
        """Per-model time / material / weight / cost for the plate (before slicing, or from the slice)."""
        from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHeaderView, QLabel, QTableWidget,
                                       QTableWidgetItem, QVBoxLayout)
        from .. import estimate
        if not [o for o in self.objects if o.role != "cutter"]:
            self.status.setText(tr("no_models"))
            return
        est = self.plate_estimate()
        unit = "ml" if est.technology == "sla" else "cm³"
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("estimate_title"))
        dlg.resize(760, 420)
        v = QVBoxLayout(dlg)
        head = QLabel(tr("estimate_head").format(estimate.fmt_time(est.time_s), est.layers, est.total_ml, unit,
                                                 est.weight_g, est.cost))
        head.setStyleSheet("font-weight: 700; font-size: 14px;")
        v.addWidget(head)
        note = QLabel(tr("estimate_sliced") if est.calibrated else tr("estimate_rough"))
        note.setObjectName("Faint")
        v.addWidget(note)
        cols = [tr("est_model"), tr("est_model_ml").format(unit), tr("est_support_ml").format(unit),
                tr("est_total_ml").format(unit), tr("est_weight"), tr("est_cost"), tr("est_height")]
        table = QTableWidget(len(est.rows) + 1, len(cols))
        table.setHorizontalHeaderLabels(cols)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        for i, r in enumerate(est.rows + [None]):
            vals = ([r.name, f"{r.model_ml:.2f}", f"{r.support_ml:.2f}", f"{r.total_ml:.2f}", f"{r.weight_g:.1f}",
                     f"₪{r.cost:.2f}", f"{r.height:.1f}"] if r is not None else
                    [tr("est_total"), "", "", f"{est.total_ml:.2f}", f"{est.weight_g:.1f}", f"₪{est.cost:.2f}", ""])
            for j, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if r is None:
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)
                table.setItem(i, j, item)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        v.addWidget(table, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText(tr("close"))
        copy = buttons.addButton(tr("estimate_copy"), QDialogButtonBox.ActionRole)
        copy.clicked.connect(lambda: (QApplication.clipboard().setText(est.csv()), self.status.setText(tr("estimate_copied"))))
        rep = buttons.addButton(tr("report_save") + "…", QDialogButtonBox.ActionRole)
        rep.clicked.connect(lambda: self.save_job_report())
        buttons.rejected.connect(dlg.reject)
        v.addWidget(buttons)
        self._estimate_dialog = dlg
        dlg.exec()

    def write_job_report(self, path: str, file_path: str = "", png: bytes | None = None) -> str:
        """The job report of the plate as a PDF at ``path`` (returns the path); ``png``: the plate's picture
        when already made."""
        from PySide6.QtCore import QMarginsF, QUrl
        from PySide6.QtGui import QImage, QPageLayout, QPageSize, QPdfWriter, QTextDocument
        from .. import report
        est = self.plate_estimate()
        cfg = self.settings.config()
        if png is None:
            png = report.plate_picture_png(self.objects)
        printer = self.settings.printer_combo.currentText() if hasattr(self.settings, "printer_combo") else cfg.get("printer_model", "")
        material = self.settings.material_combo.currentText() if hasattr(self.settings, "material_combo") else ""
        name = (self.objects[0].name if self.objects else "print") or "print"
        doc = QTextDocument()
        if png:
            doc.addResource(QTextDocument.ImageResource, QUrl("plate.png"), QImage.fromData(png, "PNG"))
        doc.setHtml(report.build_html(est, cfg, printer.replace("★", "").strip(), material.replace("★", "").strip(), name,
                                      picture_src="plate.png" if png else "", file_path=file_path))
        writer = QPdfWriter(path)
        writer.setPageLayout(QPageLayout(QPageSize(QPageSize.A4), QPageLayout.Portrait, QMarginsF(12, 12, 12, 12),
                                         QPageLayout.Millimeter))
        writer.setResolution(110)
        doc.setPageSize(writer.pageLayout().paintRectPixels(writer.resolution()).size().toSizeF())
        doc.print_(writer)
        return path

    def save_job_report(self, path: str | None = None):
        if not [o for o in self.objects if o.role != "cutter"]:
            self.status.setText(tr("no_models"))
            return None
        if path is None:
            from .. import export_library
            name = export_library.safe_name((self.objects[0].name if self.objects else "print") or "print")
            start = os.path.join(self.export_library(), name, name + " - report.pdf")
            os.makedirs(os.path.dirname(start), exist_ok=True)
            path, _ = QFileDialog.getSaveFileName(self, tr("report_save"), start, "PDF (*.pdf)")
            if not path:
                return None
        try:
            self.write_job_report(path)
        except Exception as exc:              # a report must never break exporting
            self.status.setText(tr("report_failed").format(exc))
            return None
        self.status.setText(tr("report_saved").format(path))
        return path

    def _report_with_export(self, print_path: str, made: dict | None = None):
        """After an export: the job report and the project file beside the print file
        (More › Save job report / project file with each export). ``made``: what the export's own background
        work already made (the plate picture, the project saved) - drawn here on the window's thread it froze
        the window for seconds with a full plate."""
        made = made or {}
        base = os.path.splitext(print_path)[0]
        if self.store.value("export_report", "true") == "true":
            try:
                self.write_job_report(base + " - report.pdf", file_path=print_path, png=made.get("png"))
            except Exception:
                pass
        if self.store.value("export_project", "true") == "true" and not made.get("project"):
            try:                              # the plate as a project: open it later to change and export again
                project.save(base + project.EXTENSION, self.objects, self.settings.state())
            except Exception:
                pass

    def _report_pieces(self):
        """A function for the export's background work that makes the slow parts of the report and project
        beside the print file, from the plate as it is now: (print path) -> what it made."""
        want_png = self.store.value("export_report", "true") == "true"
        want_project = self.store.value("export_project", "true") == "true"
        objs, state = list(self.objects), self.settings.state()

        def make(print_path: str) -> dict:
            from .. import report
            out = {}
            base = os.path.splitext(print_path)[0]
            if want_png:
                try:
                    out["png"] = report.plate_picture_png(objs)
                except Exception:
                    pass
            if want_project:
                try:
                    project.save(base + project.EXTENSION, objs, state)
                    out["project"] = True
                except Exception:
                    pass
            return out
        return make

    def export_library(self) -> str:
        """The central folder every print file is exported to (chosen in More › Export folder)."""
        from .. import export_library
        return self.store.value("export_library", "") or export_library.default_library()

    def choose_export_library(self):
        path = QFileDialog.getExistingDirectory(self, tr("export_library_choose"), self.export_library())
        if path:
            self.store.setValue("export_library", path)
            self.status.setText(tr("export_library_set").format(path))

    def _reveal(self, path: str):
        """Open the folder a file was saved in, with the file selected (Windows Explorer)."""
        import subprocess
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        try:
            if os.name == "nt" and os.path.isfile(path):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
                return
        except OSError:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))

    def open_export_library(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        path = self.export_library()
        os.makedirs(path, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _export_ext(self) -> str:
        res = self._exportable()
        if res[0] == "fdm":
            return ".gcode"
        return {"sl1": ".sl1", "ctb": ".ctb", "goo": ".goo", "prz": ".prz", "cxdlpv4": ".cxdlpv4", "slc": ".slc", "cli": ".cli",
                "3mf": ".3mf"}.get(res[2]["sla_format"], ".zip")

    def export(self, ask: bool = False):
        """Export Print File: saved straight into the central library, in a folder named after the file
        (<library>/<name>/<name>.<ext>), no dialog. ``ask`` (More › Export as…) picks the place by hand."""
        from .. import export_library
        res = self._exportable()
        if res is None:
            return
        if self._stop_outside(res):
            return
        if not self._confirm_cups() or not self._crowns_fit_resin(res):
            return
        name = export_library.safe_name((self.objects[0].name if self.objects else "print") or "print")
        ext = self._export_ext()
        if ask:
            last = self.store.value("export_dir", os.path.expanduser("~"))
            path, _ = QFileDialog.getSaveFileName(self, tr("export_gcode") if ext == ".gcode" else tr("export_sla"),
                                                  os.path.join(last, name + ext), f"*{ext}")
            if not path:
                return
            self.store.setValue("export_dir", os.path.dirname(path))
        else:
            try:
                path = export_library.target_path(self.export_library(), name, ext)
            except OSError as exc:
                QMessageBox.critical(self, tr("export_error"), str(exc))
                return
        self.last_export_path = path
        if res[0] == "fdm":
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(res[2])
            except OSError as exc:
                QMessageBox.critical(self, tr("export_error"), str(exc))
                return
            self._report_with_export(path)
            self.status.setText(tr("export_done").format(path))
            self._reveal(path)
            self._ask_print_feedback()
        else:
            job, cfg = res[1], res[2]
            result = res
            base = os.path.splitext(os.path.basename(path))[0]

            pieces, made = self._report_pieces(), {}

            def work(progress, cancelled):
                p = sla.export(job, cfg, path, base, lambda f: progress("export", f), cancelled)
                made.update(pieces(p if isinstance(p, str) and p else path))
                return p

            sent = [o for o in self.objects if o.role != "cutter"]

            def done(p):
                self._log_plate("file", "", "", sent, lot=self._lot(), job=job, cfg=cfg,
                                file=os.path.basename(p if isinstance(p, str) and p else path))
                self._report_with_export(p if isinstance(p, str) and p else path, made)
                self.status.setText(tr("export_done").format(p))
                self._reveal(p if isinstance(p, str) and p else path)
                self._ask_print_feedback()

            self._bg_export(work, done, tr("exporting"))
            res = result

    # ================================================================ UniSlicer Go (phone, view only)
    def fleet_formlabs(self):
        """The one link to the Formlabs printers (PreForm Server), shared by the dashboard and the phone."""
        w = getattr(self, "_fleet_formlabs_w", None)
        if w is None:
            from .. import fleet
            w = fleet.FormlabsWatcher(str(self.store.value("formlabs_exe", "") or ""))
            self._fleet_formlabs_w = w
        return w

    def publish_go(self):
        """Put the printers' cards in the cloud for the phone page. Takes them from the "All printers" window
        while it runs (it already looks every 10 s); otherwise looks itself, the same way (an XL is asked at
        most once a minute whoever asks). Only while this computer is linked to a Google account."""
        from .. import fleet, network, print_queue, remote, remote_status
        if self._go_task is not None and self._go_task.isRunning():
            return
        cfg, st = self.remote.config(), self.remote.state()
        if cfg is None or not st.get("owner") or not st.get("refresh_token"):
            return
        if self._go_pub is None or self._go_pub.cfg != cfg:
            import socket
            self._go_pub = remote_status.Publisher(cfg, self.remote.folder,
                                                   st.get("name") or socket.gethostname() or "UniSlicer",
                                                   self.remote.page_url())
        pub = self._go_pub
        if getattr(self, "_go_camera", None) is None:   # the phone's camera screen (the CS+ / LS+)
            from .. import remote_camera
            self._go_camera = remote_camera.CameraRelay(lambda: self._go_pub._firebase())
        self._go_camera.start()
        dlg = getattr(self, "_fleet_dialog", None)
        cards = None
        try:
            if dlg is not None and dlg.timer.isActive() and time.time() - getattr(dlg, "cards_at", 0) < 60:
                cards = list(dlg.cards)
        except RuntimeError:                         # the window was deleted
            cards = None
        if cards is None:
            if self._go_tracker is None:
                self._go_tracker = fleet.Tracker()
            tracker, watcher = self._go_tracker, self.fleet_formlabs()

            def collect():
                out = fleet.collect(network.load_printers(), tracker, print_queue.Queue.shared(),
                                    formlabs_fn=watcher.poll)
                return out
        else:
            def collect():
                return cards

        from .. import agent
        from .zoe_dialog import roots
        agent_file = agent.file_from_status_root(roots(self.store)[1])
        pub.plates_folder = agent.plates_dir(agent_file)        # each printer's last sent plate, for its card

        def work(progress, cancelled):
            try:
                # the printer agent on the server publishes the printers for the whole lab while it runs:
                # this computer then says "closed" once (no "disconnected" warning, no printer twice on the
                # phone) and takes over again by itself when the agent's file is 3 minutes old
                got = agent.read_cards(agent_file)
                if got is not None and agent.publishes(agent_file):
                    if not getattr(pub, "quiet", False):
                        pub.goodbye()
                        pub.quiet = True
                    return []
                if getattr(pub, "quiet", False):
                    pub.quiet, pub.last = False, {}   # taking over: no notification for what is already so
                # an agent with no way out (the lab's server): its cards go to the phone from here
                if got is not None:                   # + this computer's Formlabs (no PreForm Server on the server)
                    if self._go_tracker is None:
                        self._go_tracker = fleet.Tracker()
                    got = agent.with_own_formlabs(agent.merge_own_sends(got), self._go_tracker,
                                                  self.fleet_formlabs())
                    # and its Stratasys printers (looked at from here only, each at most once a minute)
                    got = agent.with_own_stratasys(got, network.load_printers(), self._go_tracker)
                return pub.publish(got if got is not None else collect())
            except remote.RemoteError as e:          # offline, not linked: tried again in 30 s
                return remote.RemoteError(str(e))

        self._go_task = Task(work, self)
        self._go_task.start()

    # ================================================================ remote control
    def remote_control(self):
        from .remote_dialog import RemoteDialog
        RemoteDialog(self.remote, self).exec()

    def _remote_command_done(self, cmd, ok, msg):
        action = (cmd or {}).get("action", "")
        if action == "refresh":
            return
        text = tr("remote_cmd_" + action) if ("remote_cmd_" + action) in i18n.STRINGS else action
        self.status.setText(tr("remote_cmd_done").format(text) if ok else tr("remote_cmd_failed").format(text, msg))

    # ================================================================ all printers (dashboard)
    def fleet_dialog(self):
        from .fleet_dialog import FleetDialog
        dlg = getattr(self, "_fleet_dialog", None)
        if dlg is None or not dlg.isVisible():
            dlg = FleetDialog(self)
            self._fleet_dialog = dlg
            dlg.show()
        dlg.restore()                                # also from minimised
        return dlg

    # ================================================================ print queue (Schedule view)
    def queue_dialog(self):
        from .queue_dialog import QueueDialog
        dlg = getattr(self, "_queue_dialog", None)
        if dlg is None or not dlg.isVisible():
            dlg = QueueDialog(self)
            self._queue_dialog = dlg
        dlg.show()
        dlg.raise_()
        return dlg

    def add_plate_to_queue(self, printer_id: str, dialog=None):
        """Save the sliced plate into the prints folder and put it at the end of that printer's queue."""
        from .. import export_library, print_queue
        res = self._exportable()
        if res is None:
            QMessageBox.information(self, tr("queue_title"), tr("queue_slice_first"))
            return
        if self._stop_outside(res):
            return
        if not self._confirm_cups() or not self._crowns_fit_resin(res):
            return
        name = export_library.safe_name((self.objects[0].name if self.objects else "print") or "print")
        try:
            path = export_library.target_path(self.export_library(), name, self._export_ext())
        except OSError as exc:
            QMessageBox.critical(self, tr("export_error"), str(exc))
            return
        est = self.plate_estimate()
        unit = "ml" if est.technology == "sla" else "cm³"
        result = res

        pieces, made = self._report_pieces(), {}

        def finish(p):
            queue = dialog.queue if dialog is not None else print_queue.Queue.shared()
            queue.add(printer_id, p, os.path.basename(p), est.time_s, f"{est.total_ml:.1f} {unit}")
            self._report_with_export(p, made)
            self.status.setText(tr("queue_added").format(os.path.basename(p)))
            if dialog is not None:
                dialog.refresh()

        if result[0] == "fdm":
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(result[2])
            except OSError as exc:
                QMessageBox.critical(self, tr("export_error"), str(exc))
                return
            finish(path)
            return
        job, cfg = result[1], result[2]
        base = os.path.splitext(os.path.basename(path))[0]
        def work(progress, cancelled):
            p = sla.export(job, cfg, path, base, lambda f: progress("export", f), cancelled)
            made.update(pieces(p if isinstance(p, str) and p else path))
            return p
        self._bg_export(work, lambda p: finish(p if isinstance(p, str) and p else path), tr("exporting"))
        res = result

    # ================================================================ network printers
    def network_printers(self):
        from .network_dialog import NetworkDialog
        NetworkDialog(self.settings.printer_id, self).exec()

    # ================================================================ print log (history by case code)
    def _lot(self) -> str:
        """The resin bottle's batch last typed for the current resin (kept until the bottle changes)."""
        return str(self.store.value("lot/" + (self.settings.material_id or ""), "") or "")

    def _remember_lot(self, lot: str) -> None:
        if self.settings.material_id:
            self.store.setValue("lot/" + self.settings.material_id, lot)

    def _log_plate(self, via: str, printer: str, ip: str, objs, lot: str = "", job=None, cfg=None, material=None,
                   setting=None, est_s=None, file: str = "", kept: tuple | None = None,
                   state: dict | None = None, printed: dict | None = None) -> None:
        """One row per case of a plate that reached a printer (or a print file), in the print log. Never stops
        or slows a send: any error here is swallowed. ``kept``: the plate as it was when it was sent
        (``_sent_copy``), kept three months to print a failed case again; ``printed``: its print file, kept too.
        ``state``: the settings it was made with, when they are not those on screen."""
        try:
            from .. import __version__, history
            from .history_dialog import folder_of
            pcfg = cfg or self.settings.config()
            prof = profiles.load("printers").get(state["printer"] if state else self.settings.printer_id, {})
            mat = profiles.load("materials").get((state["material"] if state else self.settings.material_id) or "", {})
            parts = []
            for o in objs:
                try:
                    kind = o.effective_settings(pcfg).get("sla_model_type", pcfg.get("sla_model_type", "")) \
                        if pcfg.get("technology") == "sla" else ""
                except Exception:
                    kind = ""
                case, teeth = self.__dict__.get("_zoe_case", {}).get(o.uid, ("", ""))
                parts.append((o.name or "", "" if kind in ("auto", "plate") else kind,
                              history.doctor_of(self._model_path.get(o.uid, "")), case, teeth))
            info = {"via": via, "printer": printer or prof.get("name", ""), "ip": ip, "profile": prof.get("name", ""),
                    "material": material or mat.get("name", ""), "lot": lot, "version": __version__, "file": file,
                    "sent_file": file}                   # each row's "file" becomes its own part's name
            if pcfg.get("technology") == "sla" and via != "formlabs":
                info.update(layer_mm=pcfg.get("sla_layer_height"), exposure_s=pcfg.get("exposure_time"))
            if setting:
                info["mode"] = setting
            t = est_s if est_s else getattr(job, "time_s", None)
            if t:
                info["est_min"] = round(float(t) / 60.0, 1)
            rows = history.record_plate(folder_of(self.store), parts, info)
            if rows and via != "file":            # watched until its end is seen: the real print time (stage 2)
                from .. import print_watch
                print_watch.remember(zoe_plates_dir(), rows[0]["plate"], info["printer"], ip, file, float(t or 0))
            if job is not None and via == "network":
                job.__dict__["_sent"] = True
                self._drop_sent_slices()             # another plate is shown by now: this one's slice can go
            kept = kept or self._sent_copy(objs, job)
            if rows and kept:
                self._keep_sent(rows[0]["plate"], *kept, printed)
                printed = None                               # its temporary copy is that thread's now
            self._zoe_sent(objs, rows, via, info["printer"], ip, file, float(t or 0))
        except Exception:
            pass
        if printed:
            import shutil
            shutil.rmtree(os.path.dirname(printed["path"]), ignore_errors=True)
        if via != "file":
            try:
                self._share_plate(via, printer or "", ip or "", objs, file, float(est_s or getattr(job, "time_s", 0) or 0),
                                  cfg if state else None)
            except Exception:
                pass

    def _sent_copy(self, objs, job=None) -> tuple | None:
        """(copies of the parts sent and the plate's cutters, the settings, which case each belongs to) at the moment
        of sending: the plate may be changed while the file goes up. The meshes are shared, not copied. Supports the
        slice (``job``) placed by itself are kept as points: worked out anew they came out a little different on
        another place of the plate (18 instead of 16 on a crown, 24.12)."""
        try:
            from .. import history
            known, days = self.__dict__.get("_zoe_case", {}), self.__dict__.get("_zoe_day", {})
            objs = list(objs) + [o for o in self.objects if o.role == "cutter" and o not in objs]
            auto = list(getattr(job, "auto_points", None) or [])
            if len(auto) != len([o for o in objs if o.role != "cutter"]):
                auto = []
            copies, parts = [], []
            for i, o in enumerate(objs):
                c = o.duplicate()
                c.name = o.name
                if i < len(auto) and auto[i] is not None and c.support_points is None and not o.direct:
                    c.set_world_support_points(auto[i], 0.0)
                copies.append(c)
                case, teeth = known.get(o.uid, ("", ""))
                day = days.get(o.uid)
                parts.append({"name": o.name or "", "case": case or history.case_of(o.name or ""), "zoe": bool(case),
                              "teeth": teeth or "", "day": day.isoformat() if day else "",
                              "path": self._model_path.get(o.uid, "")})
            return copies, self.settings.state(), parts
        except Exception:
            return None

    def _keep_sent(self, plate: str, copies, state, parts, printed: dict | None = None) -> None:
        """Kept on a thread: a slow network share never holds the window. ``printed``: the print file in a temporary
        folder of its own, deleted when it was copied. No shared folder: kept on this computer (sent_plates.local_root)."""
        import shutil
        import threading
        from .. import sent_plates
        from .history_dialog import folder_of
        where = sent_plates.root(folder_of(self.store))

        def work():
            try:
                sent_plates.keep(where, plate, copies, state, parts, printed=printed)
            finally:
                if printed:
                    shutil.rmtree(os.path.dirname(printed["path"]), ignore_errors=True)
        self._keep_thread = threading.Thread(target=work, name="keep-sent")   # not a daemon: closing never cuts it short
        self._keep_thread.start()

    def print_exactly(self, job: dict) -> bool:
        """A sent plate (any of its print log rows) sent once more exactly: the print file kept when it was sent, not
        sliced anew. Always asked first, in the send window; only to the printer it went to or one of the same model.
        True when the sending began."""
        import datetime as _dtm
        import re
        import tempfile
        from .. import history, network, sent_plates
        from .history_dialog import folder_of
        from .network_dialog import SendDialog, lang
        path = sent_plates.find(sent_plates.root(folder_of(self.store)), job.get("plate", ""))
        note = sent_plates.print_note(path) if path else {}
        if not note:
            QMessageBox.information(self, tr("exact_title"), tr("exact_none"))
            return False
        try:
            objs, state, parts, _ = sent_plates.whole(path)
        except Exception:
            QMessageBox.warning(self, tr("exact_title"), tr("exact_bad"))
            return False
        kept = {"technology": "sla", "sla_model_type": (state.get("overrides") or {}).get("sla_model_type", "auto")}
        resin = profiles.load("materials").get(state.get("material") or "", {})
        if not self._confirm_crown_resin(objs, resin, kept):
            return False
        formlabs_job = note["ext"] == ".form"       # PreForm's own file: only to the printer it was sent to
        printers = [p for p in network.load_printers() if network.can_print(p.kind) and p.kind != "folder"]
        if formlabs_job:
            printers = [network.NetPrinter(name=job.get("printer", ""), kind="formlabs", host=job.get("printer", ""))]
        first = [p for p in printers if p.host == job.get("ip") or p.name == job.get("printer")]
        items = first + [p for p in printers if p not in first and any(_same_model(p, f) for f in first)]
        if not items:
            QMessageBox.information(self, tr("exact_title"), tr("exact_no_printer").format(job.get("printer", "")))
            return False
        cases = sorted({p["case"] or p["name"] for p in parts})
        at = job.get("at", "")
        about = tr("exact_about").format(f"{at[8:10]}.{at[5:7]} {at[11:16]}", len(cases), ", ".join(cases[:12])
                                         + (" …" if len(cases) > 12 else ""), job.get("material", "") or "-")
        stem, ext = os.path.splitext(note.get("name") or "print" + note["ext"])
        if formlabs_job:                            # a job name, not a file name
            stem, ext = note.get("name") or "UniSlicer", ""
        dlg = SendDialog(items, "", re.sub(r"_R\d+$", "", stem) + f"_R{_dtm.datetime.now():%d%H%M}" + ext,
                         not formlabs_job or str(self.store.value("formlabs_queue", "false")) != "true", self,
                         has_cure_unit=False, lot=job.get("lot", ""), again=about)
        self._exact_dialog = dlg
        if dlg.exec() != QDialog.Accepted:
            return False
        target, start, lot = dlg.selected(), dlg.start.isChecked(), dlg.lot.text().strip()
        name = dlg.name.text().strip() or stem + ext
        if not name.lower().endswith(ext.lower()):
            name += ext
        time_s = float(note.get("time_s") or 0) or None
        temp = os.path.join(tempfile.mkdtemp(prefix="unislicer_send_"),
                            "plate.form" if formlabs_job else os.path.basename(name))
        if formlabs_job:
            from .. import formlabs
            if getattr(self, "_formlabs", None) is None:
                self._formlabs = formlabs.Client(port=int(self.store.value("formlabs_port", formlabs.DEFAULT_PORT)))
                QApplication.instance().aboutToQuit.connect(self._formlabs.stop)
            server, exe = self._formlabs, formlabs.find_server(str(self.store.value("formlabs_exe", "") or ""))
        known, days = self.__dict__.setdefault("_zoe_case", {}), self.__dict__.setdefault("_zoe_day", {})
        for o, p in zip(objs, parts):
            if p.get("path"):
                self._model_path[o.uid] = p["path"]
            if p.get("zoe"):
                known[o.uid] = (p["case"], p.get("teeth", ""))
                try:
                    days[o.uid] = _dtm.date.fromisoformat(p.get("day") or "")
                except ValueError:
                    pass

        def work(progress, cancelled):
            import shutil
            try:
                sent_plates.fetch_print(path, temp)
            except OSError:
                shutil.rmtree(os.path.dirname(temp), ignore_errors=True)
                return ("err", tr("exact_bad"))
            if formlabs_job:
                try:
                    server.start(exe)
                    server.print_form(temp, target.host, name, print_now=start,
                                      progress=lambda _s, f: progress("upload", f), cancelled=cancelled)
                    return ("ok", name)
                except BaseException as e:
                    shutil.rmtree(os.path.dirname(temp), ignore_errors=True)
                    if isinstance(e, formlabs.FormlabsError):
                        return ("err", tr("fl_failed").format(e))
                    raise
            try:
                got = network.send(target, temp, name, start, lambda f: progress("upload", f), cancelled, time_s=time_s)
                return ("ok", got)
            except BaseException as e:
                shutil.rmtree(os.path.dirname(temp), ignore_errors=True)
                if isinstance(e, network.NetworkError):
                    return ("err", network.explain(e, lang()))
                raise

        def done(r):
            if r[0] != "ok":
                self.status.setText(tr("net_send_failed"))
                QMessageBox.warning(self, tr("net_send_failed"), r[1])
                return
            msg = tr("net_sent_started" if start else "net_sent").format(r[1], target.name)
            self.status.setText(msg)
            history.again(folder_of(self.store), [j["id"] for j in history.read_all(folder_of(self.store))
                                                  if j.get("plate") == job.get("plate") and j.get("result") == "failed"])
            models = [o for o in objs if o.role != "cutter"]
            self._log_plate("formlabs" if formlabs_job else "network", target.name,
                            "" if formlabs_job else target.host, models, lot=lot, cfg=self.settings.config_for(state),
                            material=job.get("material") if formlabs_job else None, setting=note.get("setting"),
                            est_s=time_s, file="" if formlabs_job else r[1], kept=(objs, state, parts), state=state,
                            printed=dict({k: v for k, v in note.items() if k not in ("ext", "sha256")}, path=temp, name=r[1]))
            self._sent_box(msg, "" if formlabs_job else network.web_page(target))
        self._bg_export(work, done, tr("net_sending").format(target.name))._cancel_on_close = True
        return True

    def reprint_told(self, jobs: list) -> dict:
        """``reprint``, with a message on screen for what did not go on a plate: the status line alone was missed, the
        button seemed to do nothing (Benny 25.12)."""
        out = self.reprint(jobs)
        if out["missing"] or not out["cases"]:
            QMessageBox.information(self, tr("again_one"), self.status.text())
        return out

    def reprint(self, jobs: list) -> dict:
        """Cases of the print log on the plate once more, their models from the plates kept when they were sent - as
        files opened now (Benny 27.12): no supports and no raft, all of them together on the plate shown, with its
        printer and resin, beside what is on it already (which may move on the plate to make room, never off it); what
        finds no room goes on to the next plate. Only models with
        a cutter come on a plate of their own, where they stood (the cutter fits them only there). Nothing is sent.
        {"cases": [...], "plates": [...], "missing": [cases whose plate was not kept]}."""
        import datetime as _dtm
        from .. import history, sent_plates
        from .history_dialog import folder_of
        if self.task is not None and self.task.isRunning() and self.task is not self.__dict__.get("_pre_task"):
            self.status.setText(tr("plates_busy"))
            return {"cases": [], "plates": [], "missing": []}
        folder = folder_of(self.store)
        by_plate: dict = {}
        for j in jobs:
            by_plate.setdefault(j.get("plate", ""), []).append(j)

        def read():
            whole, cuts, done, missing = [], [], [], []
            for plate, js in by_plate.items():
                try:
                    path = sent_plates.find(sent_plates.root(folder), plate)
                    got, state = sent_plates.take(path, js) if path else ([], {})
                except Exception:                              # a copy that cannot be read: told, the others go on
                    got = []
                if not got:
                    missing += js
                    continue
                if any(o.role == "cutter" for o, _ in got):       # a cutter fits its models only where they stood
                    cuts.append((state, got))
                else:
                    whole += got
                done += js
            return ([(None, whole)] if whole else []) + cuts, done, missing

        groups, done, missing = self._in_background(read)
        moved = {}
        shown, known, days = [], self.__dict__.setdefault("_zoe_case", {}), self.__dict__.setdefault("_zoe_day", {})
        for state, got in groups:
            if state is not None:
                if self.objects:
                    self.add_plate(show=True, settings=state)
                else:
                    self._push_undo()
                    self._load_plate_settings(state)
            for o, p in got:
                self._as_opened(o)
                if p.get("path"):
                    self._model_path[o.uid] = p["path"]
                if p.get("zoe"):
                    known[o.uid] = (p["case"], p.get("teeth", ""))
                    try:
                        days[o.uid] = _dtm.date.fromisoformat(p.get("day") or "")
                    except ValueError:
                        pass
            new = [o for o, _ in got]
            if state is not None:
                self.objects = new
                self._refresh_objects(select=None)
            else:
                moved = self._add_reprinted(new)
            shown.append(self.plate_index())
            shown += [k for k in sorted(moved) if k not in shown]
        if done:
            history.again(folder, [j["id"] for j in done])
            now = _dtm.datetime.now().isoformat(timespec="seconds")
            for j in done:
                j.update(again=now, again_by=history.computer())
        self._plates_changed(now=True)
        names = lambda js: ", ".join(j.get("case") or j.get("file", "") for j in js)       # noqa: E731
        text = [tr("again_done").format(len(done), names(done))] if done else []
        text += [tr("plates_moved").format(len(v), k + 1) for k, v in sorted(moved.items())]
        if missing:
            text.append(tr("again_missing").format(names(missing)))
        self.status.setText(" · ".join(text))
        return {"cases": done, "plates": shown, "missing": missing}

    def _as_opened(self, o) -> None:
        """A part of a plate that was sent, as if its file was opened now: no supports, no raft and support settings of
        its own. What was done to the model itself stays: turned, hollowed, drain holes, labels, shades."""
        o.support_points, o.direct, o.locked = None, False, False
        o.settings = {k: v for k, v in o.settings.items() if k.startswith(("hollow", "drain"))}
        for k in ("marked_points", "learned_points", "raft_tab"):
            o.__dict__.pop(k, None)
        cfg, last = self.settings.config(), getattr(self, "_new_model_raft", "")
        if cfg["technology"] == "sla" and last and cfg["sla_raft_type"] != last:
            o.settings["sla_raft_type"] = last            # the raft picked last, as every model added now gets

    def _add_reprinted(self, new: list) -> dict:
        """``new`` parts onto the plate shown, in the room left on it; those that find none go on to the next plate with
        the same printer and resin, or a new one. {plate index: [parts that went there]}."""
        held = self._one_undo_step()
        try:
            self.objects = list(self.objects) + new
            self._refresh_objects(select=None)
            self._arrange_added(new)
        finally:
            self._undo_held = held
        return self._spill_added(new)

    def _spill_added(self, new: list) -> dict:
        """``new`` parts that found no room on the plate shown: on to the next plate with its printer and resin, or a new
        one. {plate index: [parts that went there]}. Nothing goes when the plate shown would be left empty (a part
        bigger than the plate, loaded alone)."""
        cfg = self.settings.config()
        fresh = {o.uid for o in new}
        off = [o for o in out_of_bounds(self.objects, cfg["bed_x"], cfg["bed_y"], cfg.get("max_z", 1e9),
                                        rect=plate_rect(cfg), region=plate_region(cfg))
               if o.uid in fresh and o.role != "cutter"]
        if not off or len(off) >= len([o for o in self.objects if o.role != "cutter"]):
            return {}
        here, mine = self.plate_index(), self.settings.state()
        same = lambda k: all(self.plate_settings(k).get(x) == mine.get(x) for x in ("printer", "material"))    # noqa: E731
        k = next((k for k in range(here + 1, self.plate_count()) if same(k)), self.plate_count())
        # Ctrl+Z still takes the load back on this plate; what went on to another plate is not brought back by it
        gone, undo = {o.uid for o in off}, list(self._undo)
        out = self.move_to_plate(off, k, spill=True)
        if out:
            self._undo = [[(o, st) for o, st in snap if o.uid not in gone] for snap in undo]
        return out

    def _share_plate(self, via: str, printer: str, host: str, objs, file: str, time_s: float,
                     cfg=None) -> None:
        """The plate just sent, for ZOE's and UniSlicer Go's printer cards: <fleet folder>\\plates\\<printer>.json
        - its cases (order number, models, teeth) - and a picture from above, each case in its colour with its
        number. Written on a thread: a slow network share never holds the send."""
        self._plate_to_share(via, printer, host, objs, file, time_s, cfg)()

    def _plate_to_share(self, via: str, printer: str, host: str, objs, file: str, time_s: float, cfg=None):
        """``_share_plate`` in two steps: the plate as it is now, and a call that writes it (opening in GrabCAD
        takes a while, and the plate may be changed meanwhile)."""
        import datetime as _dtm
        import threading
        from .. import agent, fleet, history, layout, zoe
        from ..scene import plate_rect, plate_region
        from .plate_picture import render
        from .zoe_dialog import roots
        known = self.__dict__.get("_zoe_case", {})
        colours = self.__dict__.get("_zoe_colour", {})
        groups = {}
        for o in objs:
            case, teeth = known.get(o.uid, ("", ""))
            case = case or history.case_of(o.name or "")
            label = case or (o.name or "?")
            g = groups.setdefault(label, {"sod": case, "models": [], "teeth": str(teeth or ""), "shapes": []})
            if (o.name or "") not in g["models"]:
                g["models"].append(o.name or "")
            if not g["teeth"]:
                g["teeth"] = history.teeth_of(o.name or "")
            try:
                g["shapes"].append(layout.footprint(o))
            except Exception:
                pass
        if not groups:
            return lambda: None
        for i, (label, g) in enumerate(groups.items()):
            g["colour"] = colours.get(label) or zoe.case_colour(i)
        cfg = cfg or self.settings.config()
        bounds, region = plate_rect(cfg), plate_region(cfg)      # the whole tray, also where nothing may be printed
        hole = float(cfg.get("bed_inner_diameter", 0) or 0) if region is not None else 0.0
        record = {"version": 1, "printer": printer, "host": host, "via": via, "file": file, "time_s": time_s,
                  "computer": history.computer(), "user": history.user(),
                  "cases": [{"sod": g["sod"], "label": label, "colour": g["colour"], "teeth": g["teeth"],
                             "models": g["models"]} for label, g in groups.items()]}
        pic = [(label, g["colour"], g["shapes"]) for label, g in groups.items()]
        folder = agent.plates_dir(agent.file_from_status_root(roots(self.store)[1]))
        key = agent.plate_key(host, printer)

        def work():
            try:
                picture = render(pic, bounds, scale=3, region=region, hole=hole)
            except Exception:
                picture = b""
            if via == "formlabs":                  # known by its serial name too: its address differs between computers
                record["serial"] = fleet.formlabs_serial(host or printer, fleet.formlabs_devices())
            agent.write_plate(folder, key, record, picture)

        def share():
            record.update(at=time.time(), sent_at=_dtm.datetime.now().isoformat(timespec="seconds"))
            self._last_plate_thread = threading.Thread(target=work, name="share-plate", daemon=True)
            self._last_plate_thread.start()
        return share

    def _zoe_sent(self, objs, rows, via: str, printer: str, host: str = "", file: str = "", est_s: float = 0.0) -> None:
        """Cases that came from ZOE's list and just reached a printer (or a print file): "sent" in this
        computer's status file, with the print log's plate number, for ZOE to show."""
        from .. import zoe
        from .zoe_dialog import roots
        some = self.__dict__.get("_zoe_some", set())      # only some of the case's models: told by its files (_zoe_tell)
        cases = {u: v for u, v in self.__dict__.get("_zoe_case", {}).items() if v[0] not in some}
        days = {}
        for o in objs:
            if o.uid in cases:
                case, _ = cases[o.uid]
                days.setdefault(self.__dict__.get("_zoe_day", {}).get(o.uid), set()).add(case)
        plate = rows[0].get("plate", "") if rows else ""
        status = "exported" if via == "file" else "sent"
        for day, sods in days.items():
            if day is not None:
                zoe.write_status(roots(self.store)[1], day, [{"sod": c, "status": status, "plate": plate,
                                                             "printer": printer, "via": via} for c in sorted(sods)])
        if via != "file":                     # watched until the printer is seen finishing it ("printed")
            zoe.remember_plate(zoe_plates_dir(), plate, printer, host, file,
                               {c: zoe.day_name(d) for d, sods in days.items() if d is not None for c in sods}, est_s)
        self._zoe_tell(objs, {c for c, _ in (cases[o.uid] for o in objs if o.uid in cases)}, plate, via, printer,
                       host, file, est_s)

    def _zoe_tell(self, objs, told: set, plate: str, via: str, printer: str, host: str, file: str, est_s: float) -> None:
        """Parts opened straight from their files: the cases ZOE lists them in are told to her as well (Benny 25.12).
        On a thread: her lists are read from the server."""
        import threading
        from .. import zoe
        from .zoe_dialog import roots
        if os.environ.get("UNISLICER_ISOLATED_SETTINGS") and not self.store.value("zoe_root", ""):
            return                               # a test's window never looks at the lab's server
        some = self.__dict__.get("_zoe_some", set())
        known = {u: v for u, v in self.__dict__.get("_zoe_case", {}).items() if v[0] not in some}
        joined = self.__dict__.get("_joined_paths", {})
        files = [f for o in objs if o.uid not in known and o.role != "cutter"
                 for f in joined.get(o.uid) or [self._model_path.get(o.uid) or o.name or ""]]
        if not plate or not files:
            return
        root, status = roots(self.store)
        folder = zoe_plates_dir()

        def work():
            try:
                days = zoe.tell_sent(root, status, files, plate, printer, via, skip=told)
                if days and via != "file":
                    zoe.remember_plate(folder, plate, printer, host, file, days, est_s)
            except Exception:
                pass
        self._tell_thread = threading.Thread(target=work, name="zoe-tell")    # not a daemon: closing never cuts it short
        self._tell_thread.start()

    def zoe_look(self) -> None:
        """Once a minute: read only the printers that have a plate sent from here waiting for its end (none
        waiting: nothing is read). The dashboard, when open, already reads them: its cards are used instead."""
        from .. import zoe, fleet, network, print_watch
        if _alive(self._zoe_task):
            return
        plates = [v for v in zoe.load_plates(zoe_plates_dir()).values() if isinstance(v, dict)]
        plates += print_watch.load(zoe_plates_dir()).values()
        if not plates:
            return
        dlg = getattr(self, "_fleet_dialog", None)
        try:
            if dlg is not None and dlg.timer.isActive() and time.time() - getattr(dlg, "cards_at", 0) < 90:
                return                        # the open dashboard reports its own readings (show_cards)
        except RuntimeError:
            pass
        hosts = {str(v.get("host") or "") for v in plates} - {""}
        names = {str(v.get("printer") or "").strip().lower() for v in plates} - {""}
        printers = [p for p in network.load_printers() if p.host in hosts or (p.name or "").strip().lower() in names]
        want_fl = any(not v.get("host") for v in plates)
        if self._zoe_tracker is None:
            self._zoe_tracker = fleet.Tracker()
        tracker = self._zoe_tracker
        watcher = self.fleet_formlabs() if want_fl else None

        from .. import agent
        from .zoe_dialog import roots
        agent_file = agent.file_from_status_root(roots(self.store)[1])

        def work(progress, cancelled):
            got = agent.read_cards(agent_file)           # the printer agent's look, when fresh: no ask from here
            if got is not None:
                return agent.with_own_formlabs(got, tracker, watcher)
            return fleet.collect(printers, tracker, None, formlabs_fn=watcher.poll if watcher else (lambda: []))

        self._zoe_task = Task(work, self)
        self._zoe_task.succeeded.connect(self.zoe_watch)
        self._zoe_task.start()

    def zoe_watch(self, cards) -> None:
        """The dashboard's cards (any reading of them): a ZOE plate this computer sent, seen finished or
        stopped, becomes "printed" / "print_failed" in ZOE's status file. Never raises."""
        try:
            from .. import zoe
            from .zoe_dialog import roots
            done = zoe.finished_plates(cards, zoe_plates_dir())
            if done:
                zoe.write_results(roots(self.store)[1], done)
        except Exception:
            pass
        self._log_ends(cards)

    def _log_ends(self, cards) -> None:
        """Plates sent from here whose print is seen ended: the end and the real print time in the print log. The
        lab's folder is written on a thread: a slow network share never holds the window. Never raises."""
        try:
            from .. import history, print_watch, zoe
            from .history_dialog import folder_of
            from .zoe_dialog import roots
            ended = print_watch.look(cards, zoe_plates_dir())
            if not ended:
                return
            done = zoe.ended_plates(ended, zoe_plates_dir())       # the XL's: it names no file (see there)
            if done:
                zoe.write_results(roots(self.store)[1], done)
            folder = folder_of(self.store)

            def work(progress, cancelled):
                for e in ended:
                    history.finished(folder, e["plate"], e["real_min"], how=e["how"], ended=e["ended"], note=e["note"])
            self._ends_task = Task(work, self)
            self._ends_task.finished.connect(self.count_results)
            self._ends_task.start()
        except Exception:
            pass

    def _shared_send(self, p, file, time_s, at):
        import threading
        from .. import agent
        from .zoe_dialog import roots
        folder = agent.sends_dir(agent.file_from_status_root(roots(self.store)[1]))
        threading.Thread(target=agent.note_shared_send, args=(folder, p.host, p.name, file, time_s, at),
                         daemon=True).start()           # a slow network share never holds the send

    def open_zoe_request(self, link: str) -> dict | None:
        """unislicer://open?req=<id> from ZOE's production page: the cases ZOE's request file names go to the
        day's board ("prepare the whole day"), and the answer - what went, what did not and why - is written
        next to the request for ZOE. Only a file in UniSlicer's own folder is read: nothing goes to a printer."""
        import datetime as _dtm
        from .. import zoe
        from .zoe_dialog import ZoeDialog, roots
        rid = zoe.request_id(link)
        if not rid:
            self.status.setText(tr("zoe_req_bad_link"))
            return None
        folder = zoe.requests_dir(roots(self.store)[1])
        try:
            req = zoe.read_request(folder, rid)
        except zoe.ZoeError as e:
            QMessageBox.warning(self, tr("zoe_title"), tr("zoe_req_" + str(e)).format(rid))
            return None
        self.showNormal()
        self.raise_()
        self.activateWindow()
        # straight onto the plates of the main window, no window opens (Benny 14.12): the plate shown fills up,
        # what does not fit goes on to the next plates; "Jobs from ZOE" and the board stay closed
        loaded, skipped, missing, placed = [], [{"sod": c, "reason": "not_in_manifest"} for c in req["bad"]], [], {}
        for day_text in sorted(req["days"], key=lambda d: (d[4:], d[2:4], d[:2])):
            dlg = ZoeDialog(self)
            dlg.select_day(_dtm.datetime.strptime(day_text, "%d%m%Y").date())
            take, skip = dlg.take_request(req["days"][day_text], req.get("files"), (req.get("paths") or {}).get(day_text))
            missing += dlg.missing_files
            skipped += skip
            if take:
                got = self.zoe_to_plates(dlg, take)
                loaded += [c for k in got for c in got[k]]
                gone = {c for k in got for c in got[k]}
                skipped += [{"sod": c, "reason": "file_check_failed"} for c in take if c not in gone]
                for k, cs in got.items():
                    placed.setdefault(k, []).extend(cs)
            dlg.deleteLater()
        zoe.write_done(folder, rid, loaded, skipped, missing_files=missing)
        if placed:
            self.write_zoe_plans(later=True)
        text = tr("plates_zoe_loaded").format(len(loaded), ", ".join(str(k + 1) for k in sorted(placed)) or "-")
        bad = self.__dict__.get("_zoe_bad_files") or []
        if bad:
            text += " · " + tr("plates_zoe_bad").format(", ".join(os.path.basename(str(b[1])) for b in bad[:4]))
        if skipped:
            text += tr("plates_zoe_skipped").format(len(skipped), ", ".join(
                f"{s['sod']} ({tr('zoe_req_why_' + s['reason'])})" for s in skipped[:6]))
        self.status.setText(text)
        return {"loaded": loaded, "skipped": skipped, "dialogs": [], "plates": placed}

    def zoe_to_plates(self, dlg, cases: list) -> dict:
        """Cases of ZOE's list (``dlg`` a "Jobs from ZOE" window, not shown) onto the plates: the plate shown
        first, each case whole, with the parts already there left where they are; a case that does not fit goes
        on to the next plate (a new one at the end when needed). {plate index: [cases]}."""
        from .. import zoe
        from .zoe_dialog import _area
        rows = [r for r in (dlg.row_of(c) for c in cases) if r is not None]
        if not rows:
            return {}
        self.status.setText(tr("plates_zoe_loading").format(len(rows)))
        QApplication.processEvents()
        bad_files = self.__dict__["_zoe_bad_files"] = []
        dlg._report_bad = bad_files.extend                  # no message box: told in the status line and to ZOE
        groups, bad = dlg._read_groups(rows)
        bad_files.extend(bad)
        if not groups:
            return {}
        plate, options, _border, _lift, _max_z = dlg._fit_setup(groups)
        groups.sort(key=_area)                                       # the big cases first pack best
        first = self.plate_index()
        count = self.plate_count()
        mine_printer = {k for k in range(count) if self._same_printer(k)}
        here_settings = self.settings.state()

        def place():
            # each case on the first plate (from the one shown) it still fits on: a small case goes back to a
            # plate an earlier big one left room on (plate 1 was left half empty, Benny 15.12)
            out, cur = {}, {}
            for case, items in groups:
                objs = [o for o, _ in items]
                k = first
                while True:
                    if k < count and k not in mine_printer:      # a plate with another printer: not filled from here
                        k += 1
                        continue
                    base = [o for o in (self.plate_objects(k) if k < self.plate_count() else []) if o.role != "cutter"]
                    mine = cur.setdefault(k, [])
                    held = [(o, o.locked) for o in base]
                    for o, _ in held:
                        o.locked = True                              # what is on the plate stays where it is
                    try:
                        ok = zoe.fits(base + mine + objs, plate, options)
                    finally:
                        for o, was in held:
                            o.locked = was
                    if ok or not (base or mine):                      # too big alone: still its own plate
                        out.setdefault(k, []).append(case)
                        mine += objs
                        break
                    k += 1
            return out

        out = self._in_background(place) or {}
        self.__dict__["_quiet_load"] = failed = []
        try:
            for k in sorted(out):
                while k >= self.plate_count():
                    self.add_plate(show=False, settings=here_settings)   # the printer the cases were fitted for
                self.switch_plate(k)
                dlg.load_entries([(c, "all") for c in out[k]], str(k + 1))
        finally:
            self.__dict__.pop("_quiet_load", None)
        cases_of = self.__dict__.get("_zoe_case", {})                   # what really came onto a plate
        present = {cases_of[o.uid][0] for k in range(self.plate_count()) for o in self.plate_objects(k)
                   if o.uid in cases_of}
        out = {k: [c for c in cs if c in present] for k, cs in out.items()}
        out = {k: cs for k, cs in out.items() if cs}
        if out:
            self.switch_plate(min(out))
        if failed:
            self.__dict__.setdefault("_zoe_bad_files", []).extend(("", f, "read") for f in failed)
        return out

    def zoe_dialog(self):
        """File › Jobs from ZOE: the day's cases from ZOE's list, loaded straight from the server."""
        from .zoe_dialog import ZoeDialog
        open_now = self._open_zoe_window()
        if open_now is not None:
            # one window: Ctrl+J again (or the menu) brings back the one that is open
            board = open_now.__dict__.get("board")
            for w in (open_now, board if board is not None and board.isVisible() else None):
                if w is not None:
                    w.showNormal()
                    w.raise_()
                    w.activateWindow()
            return
        aside = self.window_pills.window_of("zoe")
        if aside is not None and aside.made_on == _dt_today():
            self.window_pills.open("zoe")
            return
        self.window_pills.close_window("zoe")            # put aside on another day: its "today" is over
        dlg = ZoeDialog(self, every_day=True)
        self._zoe_window = dlg
        self.window_pills.run("zoe", dlg, "download")

    def _transform_enabled(self, on: bool):
        """The Transform card's fields work only with a model chosen - its fold button always works."""
        keep = getattr(getattr(self, "transform_fold", None), "button", None)
        for c in self.transform_card.findChildren(QWidget, options=Qt.FindDirectChildrenOnly):
            if c is not keep:
                c.setEnabled(on)

    def zoe_board_dialog(self):
        """File › The day's plates: today's board again after it was closed (Benny 14.12) - the one open, or
        the saved one; with none yet, the "Jobs from ZOE" window to make it."""
        from .zoe_dialog import ZoeDialog
        dlg = self._open_zoe_window()
        board = dlg.__dict__.get("board") if dlg is not None else None
        if board is not None and board.isVisible():
            board.showNormal()
            board.raise_()
            board.activateWindow()
            return board
        if dlg is None:
            self.window_pills.close_window("zoe")        # one window only
            dlg = ZoeDialog(self)
            self._zoe_window = dlg
            dlg.show()
        dlg.raise_()
        board = dlg.reopen_board()
        if board is None:
            QMessageBox.information(dlg, tr("zoe_board_title"), tr("zoe_board_none"))
        return board

    def _open_zoe_window(self):
        """The "Jobs from ZOE" window if it is open (there is only ever one)."""
        dlg = self.__dict__.get("_zoe_window")
        try:
            return dlg if dlg is not None and dlg.isVisible() else None
        except RuntimeError:                 # deleted by Qt
            return None

    def load_from_zoe(self, paths: list, info: dict, day, label: str, printer: str, colours: dict | None = None,
                      arrange: tuple | None = None, partial: dict | None = None, aside: set = frozenset()) -> None:
        """Load ZOE's files (``info`` = {path: (case, teeth)}) onto the plate as any opened file, remember
        which case each part belongs to (for the print log and ZOE's status), and tell what did not fit.
        ``partial`` = {case: only some of its models are loaded}: such a case is "sent" once the others went out too.
        ``day``: the day of ZOE's list, or {path: day} for files of several days. ``aside`` = {(case, day)} of which
        only the crown or the gingiva is loaded: ZOE is not told the case is loaded."""
        from .. import zoe
        from .zoe_dialog import roots
        before = {o.uid for o in self.objects}
        self._hold_spill = True
        try:
            self.load_files(paths)
        finally:
            self._hold_spill = False
        self.__dict__.pop("_just_loaded", None)
        new = [o for o in self.objects if o.uid not in before]
        some = self.__dict__.setdefault("_zoe_some", set())
        for case, yes in (partial or {}).items():
            (some.add if yes else some.discard)(case)
        cases = self.__dict__.setdefault("_zoe_case", {})
        days = self.__dict__.setdefault("_zoe_day", {})
        self.__dict__.setdefault("_zoe_colour", {}).update(colours or {})
        for o in new:
            path = self._model_path.get(o.uid, "")
            if path in info:
                cases[o.uid] = info[path]
                days[o.uid] = day[path] if isinstance(day, dict) else day
        if arrange is not None and new:
            # laid out the way the fit check placed them; parts already on the plate stay where they are
            plate, options = arrange
            old = [o for o in self.objects if o.uid in before and o.role != "cutter"]
            held = [(o, o.locked) for o in old]
            here = [(o, o.state()) for o in self.objects]     # as opening the files left them, room made for the new ones
            for o, _ in held:
                o.locked = True
            try:
                fit = self._in_background(lambda: zoe.fits(old + [o for o in new if o.role != "cutter"], plate, options))
            finally:
                for o, was in held:
                    o.locked = was
            if not fit:
                for o, st in here:
                    o.restore(st)
            self._refresh_objects()
        went = {}
        if self.__dict__.get("_quiet_load") is None:          # (ZOE's request shares its cases over the plates itself)
            went = self._spill_added(new)                     # no room here: on to the next plate, as any opened file
            here_now = {o.uid for o in self.objects}
            new = [o for o in new if o.uid in here_now]
        cfg = self.settings.config()
        off = out_of_bounds(new, cfg["bed_x"], cfg["bed_y"], cfg.get("max_z", 1e9), rect=plate_rect(cfg),
                            region=plate_region(cfg))
        loaded = sorted({c for c, _ in info.values()})
        listed: dict = {}
        for path, (c, _) in info.items():
            listed.setdefault(day[path] if isinstance(day, dict) else day, set()).add(c)
        for d, there in listed.items():
            zoe.write_status(roots(self.store)[1], d, [{"sod": c, "status": "loaded", "plate": label,
                                                        "printer": printer} for c in sorted(there)
                                                       if (c, d) not in aside])
        if off:
            outside = sorted({cases[o.uid][0] for o in off if o.uid in cases})
            self.status.setText(tr("zoe_loaded_off").format(len(loaded), len(off), ", ".join(outside)))
        else:
            self.status.setText(tr("zoe_loaded").format(len(loaded), len(new) + sum(map(len, went.values()))))
        if went:
            self.status.setText(self.status.text() + " · " + " · ".join(
                tr("plates_moved").format(len(v), k + 1) for k, v in sorted(went.items())))
        self._fill_zoe_legend()
        self._objects_changed(refresh_list=False)

    def history_dialog(self):
        from .history_dialog import HistoryDialog
        if not self.window_pills.open("history"):
            self.window_pills.run("history", HistoryDialog(self.store, self), "clock")

    def results_dialog(self):
        """How did it come out? - the plates that ended and wait for a word (print log, stage 2)."""
        from .results_dialog import ResultsDialog
        ResultsDialog(self.store, self, on_change=self.count_results).exec()
        self.count_results()

    def count_results(self) -> None:
        """The number on the "how did it come out?" button. The shared log is read on a thread."""
        if _alive(self._results_task):
            return
        from .. import history
        from .history_dialog import folder_of
        from .results_dialog import waiting
        folder = folder_of(self.store)
        self._results_task = Task(lambda progress, cancelled: len(waiting(history.read_all(folder))), self)
        self._results_task.succeeded.connect(self._show_results_count)
        self._results_task.start()

    def _show_results_count(self, n: int) -> None:
        self.results_btn.setText(tr("res_btn").format(n))
        self.results_btn.setVisible(n > 0)

    def _sent_box(self, msg: str, url: str = ""):
        """The "sent" message; for a printer with a web page (Asiga), its address as a link that opens it."""
        if not url:
            QMessageBox.information(self, tr("net_send"), msg)
            return
        import html
        box = QMessageBox(QMessageBox.Information, tr("net_send"), "", QMessageBox.Ok, self)
        box.setTextFormat(Qt.RichText)
        box.setText(html.escape(msg).replace("\n", "<br>") + "<br><br>" + html.escape(tr("net_asiga_web"))
                    + f'<br>\u2066<a href="{html.escape(url)}">{html.escape(url)}</a>\u2069')   # the address left to right
        box.setTextInteractionFlags(Qt.TextBrowserInteraction)     # the link clicks open the browser
        self._last_sent_box = box
        box.exec()

    def send_to_printer(self):
        """Export the sliced plate to a temporary file and send it to a printer on the network (Wi-Fi/LAN)."""
        import tempfile

        from .. import network
        from .network_dialog import NetworkDialog, SendDialog, lang
        if self._is_formlabs():
            self.send_to_formlabs()                 # Formlabs printers take jobs only through PreForm
            return
        if self._is_stratasys():
            self.open_in_grabcad()
            return
        res = self._exportable()
        if res is None:
            return
        if self._stop_outside(res) or not self._crowns_fit_resin(res):
            return
        while True:
            items = [p for p in network.load_printers() if network.can_print(p.kind)]   # not a curing unit, not a J5
            if not items:
                if NetworkDialog(self.settings.printer_id, self).exec() != QDialog.Accepted:
                    return
                items = [p for p in network.load_printers() if network.can_print(p.kind)]
                if not items:
                    return
            base = (self.objects[0].name if self.objects else "print") or "print"
            if res[0] == "fdm":
                ext = ".gcode"
            else:
                ext = {"sl1": ".sl1", "ctb": ".ctb", "goo": ".goo", "prz": ".prz", "cxdlpv4": ".cxdlpv4", "slc": ".slc", "cli": ".cli",
                       "3mf": ".3mf"}.get(res[2]["sla_format"], ".zip")
            no_cure = ""
            if res[0] != "fdm":
                from .. import asiga_build
                no_cure = asiga_build.material_without_cure(res[2])
            dlg = SendDialog(items, self.settings.printer_id, base + ext, True, self, no_cure_material=no_cure,
                             has_cure_unit=any(p.kind == "asiga_cure" for p in network.load_printers()),
                             lot=None if res[0] == "fdm" else self._lot())
            r = dlg.exec()
            if r == 2:                                   # "Manage printers…"
                NetworkDialog(self.settings.printer_id, self).exec()
                continue
            if r != QDialog.Accepted:
                return
            break
        target, start = dlg.selected(), dlg.start.isChecked()
        lot = dlg.lot.text().strip()
        self._remember_lot(lot)
        sent = [o for o in self.objects if o.role != "cutter"]
        kept = self._sent_copy(sent, None if res[0] == "fdm" else res[1])
        name = dlg.name.text().strip() or base + ext
        if not name.lower().endswith(ext):
            name += ext
        result = res
        folder = tempfile.mkdtemp(prefix="unislicer_send_")
        path = os.path.join(folder, name)

        sent_ok = []

        def work(progress, cancelled):
            try:
                if result[0] == "fdm":
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(result[2])
                else:
                    job, cfg = result[1], result[2]
                    sla.export(job, cfg, path, os.path.splitext(name)[0], lambda f: progress("export", f), cancelled)
                progress("upload", 0.0)
                network.CURE_RESULTS.clear()
                network.send(target, path, name, start, lambda f: progress("upload", f), cancelled,
                             time_s=None if result[0] == "fdm" else getattr(result[1], "time_s", None))
                sent_ok.append(True)
                return ("ok", name, list(network.CURE_RESULTS), dict(network.LAST_SEND))
            except network.NetworkError as e:
                return ("err", network.explain(e, lang()))
            finally:
                if not sent_ok:                       # sent: kept for "print again exactly", deleted after that
                    import shutil
                    shutil.rmtree(folder, ignore_errors=True)

        def done(r):
            kind, text = r[0], r[1]
            if kind == "ok":
                msg = tr("net_sent_started" if start else "net_sent").format(text, target.name)
                sp = r[3] if len(r) > 3 else {}
                if sp.get("mb_per_s"):                       # how long the upload took (to find slow links)
                    msg += "\n" + tr("net_send_speed").format(sp["size_mb"], sp["upload_s"], sp["mb_per_s"])
                cured = r[2] if len(r) > 2 else []
                for unit, err in cured:                          # Asiga: the curing unit's copy too
                    msg += "\n" + (tr("net_cure_failed").format(unit, err) if err else tr("net_cure_sent").format(unit))
                if no_cure and any(not err for _u, err in cured):    # the Flash got it, with no cure program
                    msg += "\n\n" + tr("net_no_cure_after").format(no_cure)
                self.status.setText(msg)
                self._log_plate("network", target.name, target.host, sent, lot=lot, job=result[1] if result[0] != "fdm" else None,
                                cfg=None if result[0] == "fdm" else result[2], file=text, kept=kept,
                                printed={"path": path, "name": text, "time_s": getattr(result[1], "time_s", None)
                                         if result[0] != "fdm" else None})
                self._sent_box(msg, network.web_page(target))
                self._ask_print_feedback()
            else:
                self.status.setText(tr("net_send_failed"))
                QMessageBox.warning(self, tr("net_send_failed"), text)

        # closing the program cancels a send (its file is a temporary copy): closing waited for the upload
        # with no word for up to a minute, the window looking hung
        self._bg_export(work, done, tr("net_sending").format(target.name))._cancel_on_close = True
        res = result

    # ================================================================ events
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        paths = [u.toLocalFile() for u in e.mimeData().urls()]
        projects = [p for p in paths if p.lower().endswith(project.EXTENSION)]
        if projects:
            self.open_project(projects[0])
            return
        paths = [p for p in paths if os.path.splitext(p)[1].lower() in SUPPORTED_EXTENSIONS]
        if paths:
            self.load_files(paths)

    def _stop_background(self):
        """Everything running in the background stops now (closing, updating): a print file being written is
        finished first; the other jobs are cancelled, then the worker processes are ended."""
        for t in list(getattr(self, "_export_tasks", []) or []):
            if t is not None and t.isRunning() and getattr(t, "_cancel_on_close", False):
                try:
                    t.cancel()
                except Exception:
                    pass
        for t in list(getattr(self, "_export_tasks", []) or []):
            if t is not None and t.isRunning():
                t.wait(60000)
        for t in [self.task, getattr(self, "_sup_task", None), getattr(self, "_pre_task", None),
                  getattr(self, "_auto_island_task", None), getattr(self, "_grabcad_task", None),
                  self.__dict__.get("_close_task"), self.__dict__.get("_ahead_task")] \
                + list(getattr(self, "_close_tasks", []) or []):
            if t is not None and hasattr(t, "cancel") and t.isRunning():
                try:
                    t.cancel()
                except Exception:
                    pass
        try:
            from .. import parallel
            parallel.terminate()
        except Exception:
            pass

    def closeEvent(self, e):
        self._closed = True                          # nothing asked for with _later runs from now on
        fd = getattr(self, "_fleet_dialog", None)    # its own window now: it closes with UniSlicer
        if fd is not None:
            try:
                fd.close()
            except RuntimeError:
                pass
        if getattr(self, "_stall_log", None) is not None:
            self._stall_log.stop()
        if hasattr(self, "window_pills"):
            self.window_pills.close_all()            # their picture threads end with them
        # everything running in the background stops now: a cancelled task stops waiting for the worker
        # processes, and the worker processes are ended (they went on for minutes after the window closed)
        self._stop_background()
        if self.task is not None and self.task.isRunning():
            self.task.wait(3000)
        # background helpers must finish before the window goes away (a running thread would crash)
        self._stop_preslice()
        self._sup_pending.clear()                    # no new support builds; let a running one finish
        for t in (getattr(self, "_autosave_task", None), getattr(self, "_orient_task", None),
                  getattr(self, "_sup_task", None), getattr(self, "_colmap_task", None), self.__dict__.get("_close_task"),
                  self.__dict__.get("_ahead_task"), getattr(self, "_auto_island_task", None),
                  getattr(self, "_results_task", None), getattr(self, "_ends_task", None),
                  getattr(self, "_joints_task", None), getattr(self, "_thin_task", None),
                  getattr(self, "_grabcad_task", None),
                  *list(getattr(self, "_close_tasks", []) or [])):   # holes being closed: cancelled above, ending
            if t is not None and t.isRunning():
                t.wait(5000)
        go_task, go_pub = getattr(self, "_go_task", None), getattr(self, "_go_pub", None)
        if go_task is not None and go_task.isRunning():
            go_task.wait(3000)
        from . import camera_dialog
        camera_dialog.release_all()                  # a camera window still open: let go at the printer
        if getattr(self, "_go_camera", None) is not None:   # a camera still open on a phone: turned off
            self._go_camera.stop(2.0)
        if go_pub is not None and not getattr(self, "_replaced", False):    # the page says "UniSlicer closed", not "disconnected"
            import threading
            bye = threading.Thread(target=go_pub.goodbye, name="go-goodbye", daemon=True)
            bye.start()
            bye.join(3.0)                            # never holds the closing window up for long
        if getattr(self, "remote", None) is not None:
            self.remote.shutdown()
        self.store.setValue("geometry", self.saveGeometry())
        self._save_state()
        self.store.setValue("autosave_clean", "true")     # a normal exit: nothing to recover next time
        # a window closed for a theme or language switch is not deleted: its timers must not keep running
        # (its autosave wrote the old plate over the new window's every two minutes)
        for t in self.findChildren(QTimer):
            t.stop()
        super().closeEvent(e)
