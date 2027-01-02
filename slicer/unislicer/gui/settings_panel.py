"""Profile pickers and the schema-driven settings editor."""
from __future__ import annotations

import json
from collections.abc import Mapping

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFrame, QHBoxLayout, QInputDialog,
                               QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QProxyStyle, QScrollArea,
                               QSizePolicy, QSpinBox, QPushButton, QStyle, QToolButton, QVBoxLayout, QWidget)

from .. import profiles
from ..gcode import default_end_gcode, default_start_gcode
from ..settings import (CATEGORIES, MODEL_TYPE_KEYS, SCHEMA_BY_KEY, SIMPLE_KEYS, SUPPORT_PRESETS, Config,
                        applies_to_format, applies_to_process, visible_settings)

PRINTER_PICTURE = 44           # px: each printer's picture in the printer menu (and on its button)
MATERIAL_PICTURE = 44          # px: each resin's bottle in the resin list


class _MenuPictures(QProxyStyle):
    """Menu icons as large as the printers' pictures (Qt draws menu icons at the small icon size)."""

    def __init__(self, size: int):
        super().__init__()
        self._size = size

    def pixelMetric(self, metric, option=None, widget=None):
        if metric == QStyle.PM_SmallIconSize:
            return self._size
        return super().pixelMetric(metric, option, widget)


# what a resin is for, from its name (the order also sets the order of the sections in the resin menu)
RESIN_TYPES = ("model", "crown", "splint", "guide", "gingiva", "denture", "castable", "other")
_RESIN_TYPE_WORDS = (("castable", ("castable", "wax", "cast ")), ("gingiva", ("gingiva", "gum", "tissue")),
                     ("denture", ("denture",)), ("guide", ("guide", "surgical")),
                     ("splint", ("splint", "guard", "occlusal", "bite", "aligner", "retainer", "ortho flex", "flex")),
                     ("crown", ("crown", "bridge", "c&b", "temp", "tooth", "teeth", "veneer", "permanent", "inlay",
                                "try-in", "a1", "a2", "a3", "b1")),
                     ("model", ("model", "study", "ortho", "die", "washable", "dental")))


def resin_type(prof: dict) -> str:
    if prof.get("resin_type") in RESIN_TYPES:          # set by its maker's own use (Asiga's names say nothing)
        return prof["resin_type"]
    name = " " + str(prof.get("name") or "").lower() + " "
    for kind, words in _RESIN_TYPE_WORDS:
        if any(w in name for w in words):
            return kind
    return "other"


PROCESS_BADGE = {"lcd": "LCD", "dlp": "DLP", "laser": "SLA", "polyjet": "POLYJET"}
# UniSlicer is for resin printers only: filament (FDM) printers, materials and settings are not offered
# (the FDM engine stays in the code, out of reach of the interface)
FDM_ENABLED = False
KINDS = ("filament", "resin", "uv") if FDM_ENABLED else ("resin", "uv")
DEFAULT_PRINTER = "phrozen_sonic_ls_plus"


def offered(printer_id: str, printers: dict | None = None) -> bool:
    """Whether a printer is offered in the interface (a resin printer, unless FDM is enabled)."""
    printers = printers if printers is not None else profiles.load("printers")
    p = printers.get(printer_id)
    return p is not None and (FDM_ENABLED or profiles.technology_of(p) != "fdm")


def current_printer(pid: str, printers: dict | None = None) -> str:
    """The profile to use for ``pid``: one that was replaced (an estimate - the lab's two MAX 2 guesses, kept
    for old projects) gives its successor, so the lab is not left on it."""
    printers = printers if printers is not None else profiles.load("printers")
    seen = set()
    while pid in printers and printers[pid].get("replaced_by") in printers and pid not in seen:
        seen.add(pid)
        pid = printers[pid]["replaced_by"]
    return pid


def default_printer() -> str:
    printers = profiles.load("printers")
    if offered(DEFAULT_PRINTER, printers):
        return DEFAULT_PRINTER
    return next((pid for pid in printers if offered(pid, printers) and not printers[pid].get("hidden")), DEFAULT_PRINTER)


def printer_kind(printer: dict) -> str:
    """filament (FDM), resin (LCD / DLP / laser SLA) or uv (PolyJet / material jetting, UV-cured)."""
    if profiles.technology_of(printer) == "fdm":
        return "filament"
    return "uv" if profiles.process_of(printer) == "polyjet" else "resin"
from . import theme
from . import i18n
from .i18n import category_label, label, option_label, tip, tr

FIRST_MATERIAL = "phrozen_ds_phrozen_dental_washable_dental_model"    # a Phrozen dental printer with nothing chosen on it yet
PLATE_KEYS = ("plate_width", "plate_depth", "plate_offset_x", "plate_offset_y")
# the machine's own values: changed on one printer, they are its own (and its resin's) - the lab changed the
# exposure on the LS+ and every other printer took it. Kept per printer + material, the rest stays shared
MACHINE_KEYS = ("resolution_x", "resolution_y", "mirror_x", "mirror_y", "max_z", "bed_x", "bed_y", "sla_format")
# set by hand on one printer, they stay that printer's, whatever its resin: 2 mm of raft set on the Asiga came
# along to the CS+, and its crowns stood on 2 mm instead of 1 (the lab, 24.12)
PRINTER_KEYS = ("sla_raft_thickness",)


def per_printer_key(key: str) -> bool:
    """Is ``key`` kept for each printer (+ material) on its own (exposure and motion, the machine's values)?"""
    s = SCHEMA_BY_KEY.get(key)
    return s is not None and (s.category == "exposure" or key in MACHINE_KEYS)
EXPANDED_BY_DEFAULT = {"quality", "walls", "infill", "support", "adhesion", "material", "exposure", "hollow"}


class _NoWheelMixin:
    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class NoWheelDouble(_NoWheelMixin, QDoubleSpinBox):
    pass


class NoWheelInt(_NoWheelMixin, QSpinBox):
    pass


class NoWheelCombo(_NoWheelMixin, QComboBox):
    pass


def two_lines(text: str) -> str:
    """A long name on two lines, broken at the space nearest its middle ("חלילה וחורי ניקוז")."""
    if len(text) <= 9 or " " not in text:
        return text
    mid = len(text) / 2
    k = min((i for i, ch in enumerate(text) if ch == " "), key=lambda i: abs(i - mid))
    return text[:k] + "\n" + text[k + 1:]


TILE_COLUMNS = 4         # the section tiles: four to a row, so the seven sections take two rows


class Section(QFrame):
    """Card with an icon header: a left click opens the section in its own window. The settings show
    inside the panel only while searching (the matches)."""
    openRequested = Signal()

    def __init__(self, title: str, icon_name: str, expanded: bool):
        super().__init__()
        self.setObjectName("Card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 8)
        lay.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(0)
        self.header = QToolButton()
        self.header.setObjectName("SectionHeader")
        self.header.setText("  " + title.replace("&", "&&"))
        self._icon_name = icon_name
        self.header.setIcon(theme.icon(icon_name, theme.ACCENT, 18))
        self.header.setIconSize(QSize(18, 18))
        self.header.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.header.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.header.setCursor(Qt.PointingHandCursor)
        self.header.setToolTip(tr("section_open"))
        self.header.clicked.connect(self.openRequested.emit)
        head.addWidget(self.header, 1)
        self.toggle = QToolButton()
        self.toggle.setObjectName("SectionToggle")
        self.toggle.setCheckable(True)
        self.toggle.setCursor(Qt.PointingHandCursor)
        self.toggle.setAutoRaise(True)
        self.toggle.setVisible(False)            # no folding in the panel: the header opens the window
        lay.addLayout(head)
        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(12, 2, 10, 2)
        self.body_layout.setSpacing(6)
        lay.addWidget(self.body)
        self.toggle.toggled.connect(self._fold)
        self.toggle.setChecked(expanded)
        self._fold(expanded)

    def as_tile(self, title: str):
        """A tile of the section grid: the icon above the full name (on two lines when long), so every
        section shows in the panel at once with no scrolling."""
        lay = self.layout()
        lay.setContentsMargins(0, 0, 0, 0)
        self.setObjectName("TileCard")            # the tile is the card: no second frame round it
        self.header.setObjectName("SectionTile")
        self.header.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.header.setIconSize(QSize(22, 22))
        self.header.setIcon(theme.icon(self._icon_name, theme.ACCENT, 22))
        self.header.setText(two_lines(title).replace("&", "&&"))
        self.header.setToolTip(title + "\n" + tr("section_open"))
        self.header.setMinimumWidth(10)
        self.header.setFixedHeight(64)

    def _fold(self, on: bool):
        self.body.setVisible(on)
        self.toggle.setIcon(theme.icon("chevron_down" if on else "chevron", theme.TEXT_DIM, 16))

    def add_row(self, widget):
        self.body_layout.addWidget(widget)


MICRON_KEYS = {"sla_layer_height", "sla_layer_min", "sla_layer_max"}     # edited in µm, stored in mm


class SettingRow(QWidget):
    """One setting: label, reset, (Apply) and its editor.

    With ``staged`` a typed or picked value waits in the row: its own "Apply" button commits that one
    setting (``changed`` then ``applied``), so nothing else changes with it. On/off switches act at once."""
    changed = Signal(str, object)
    reset = Signal(str)
    applied = Signal(str)

    def __init__(self, setting, value, modified: bool, cfg: Config, staged: bool = False):
        super().__init__()
        self.setting = setting
        s = setting
        self.key = s.key
        self.staged = staged and s.kind != "bool"
        self._pending = None
        self._has_pending = False
        tall = (s.kind == "text" and s.key.endswith("gcode")) or s.key == "sla_head_style"
        outer = QVBoxLayout(self) if tall else QHBoxLayout(self)
        outer.setContentsMargins(0, 2, 0, 2)
        outer.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(4)
        self.label = QLabel(label(s))
        self.label.setWordWrap(True)
        self.label.setToolTip(tip(s) or f"{s.key}")
        self.label.setObjectName("Dim")
        head.addWidget(self.label, 1)
        # made inside the row: a button without a parent that is shown (a changed setting) is a window of its
        # own for a moment - it flashed in the corner of the screen at start-up and on every language switch
        self.reset_btn = QToolButton(self)
        self.reset_btn.setObjectName("Reset")
        self.reset_btn.setIcon(theme.icon("reset", theme.ACCENT, 14))
        self.reset_btn.setToolTip(tr("reset_setting"))
        self.reset_btn.setCursor(Qt.PointingHandCursor)
        self.reset_btn.clicked.connect(lambda: self.reset.emit(self.key))
        self.reset_btn.setVisible(modified)
        head.addWidget(self.reset_btn)
        self.apply_btn = None
        if self.staged and s.key != "sla_head_style":      # the pictures act at once: no Apply for them
            self.apply_btn = QPushButton(tr("apply_settings"))
            self.apply_btn.setObjectName("RowApply")
            self.apply_btn.setCursor(Qt.PointingHandCursor)
            self.apply_btn.setToolTip(tr("apply_setting_tip"))
            self.apply_btn.setProperty("pending", "false")
            self.apply_btn.clicked.connect(self.apply)
            head.addWidget(self.apply_btn)
        self.editor = self._make_editor(s, value, cfg)
        if tall:
            outer.addLayout(head)
            outer.addWidget(self.editor)
        else:
            outer.addLayout(head, 1)
            outer.addWidget(self.editor)
        if modified:
            self.label.setStyleSheet(f"color: {theme.TEXT}; font-weight: 600;")

    def _picked(self, value):
        """A picture picked: applied at once (the row's Apply, without waiting for a click on it)."""
        if not self.staged:
            self.changed.emit(self.key, value)
            return
        self._pending, self._has_pending = value, True
        self.apply()

    def _edited(self, value):
        if not self.staged:
            self.changed.emit(self.key, value)
            return
        self._pending, self._has_pending = value, True
        self._mark(True)

    def _mark(self, pending: bool):
        """Lit (filled) while a changed value waits; always clickable."""
        if self.apply_btn is not None:
            self.apply_btn.setProperty("pending", "true" if pending else "false")
            self.apply_btn.style().unpolish(self.apply_btn)
            self.apply_btn.style().polish(self.apply_btn)

    @property
    def pending(self) -> bool:
        return self._has_pending

    def editor_value(self):
        w, kind = self.editor, self.setting.kind
        if kind == "bool":
            return w.isChecked()
        if kind == "enum":
            return w.currentData()
        if kind == "text":
            return w.toPlainText() if hasattr(w, "toPlainText") else w.text()
        if hasattr(w, "interpretText"):
            w.interpretText()                      # a number typed but not yet confirmed counts
        if self.setting.key in MICRON_KEYS:
            return round(w.value() / 1000.0, 4)
        return int(w.value()) if kind == "int" else float(w.value())

    def apply(self):
        """Commit what the editor shows (only this setting) and make it take effect now. Clickable at any
        time: with nothing changed it runs the setting's action with its current value."""
        value = self.editor_value()
        edited = self._has_pending
        self._pending, self._has_pending = None, False
        self._mark(False)
        # only a value the user changed is committed: with several models selected the row shows the FIRST
        # one's value, and an Apply without a change wrote it into all of them (the lab, 2026-12-06: one crown
        # selected first, then all - every model got Crown / bridge supports)
        if edited:
            self.changed.emit(self.key, value)
        self.applied.emit(self.key)

    def set_value(self, value):
        """Show ``value`` without emitting a change (a waiting, unapplied value is dropped)."""
        if self._has_pending:
            self._pending, self._has_pending = None, False
            self._mark(False)
        w = self.editor
        w.blockSignals(True)
        try:
            if self.setting.kind == "bool":
                w.setChecked(bool(value))
            elif self.setting.kind == "enum":
                w.setCurrentIndex(max(0, w.findData(value)))
            elif self.setting.kind == "text":
                if hasattr(w, "setPlainText"):
                    w.setPlainText(str(value))
                else:
                    w.setText(str(value))
            elif self.setting.key in MICRON_KEYS:
                w.setValue(int(round(float(value) * 1000)))
            elif self.setting.kind == "int":
                w.setValue(int(value))
            else:
                w.setValue(float(value))
        finally:
            w.blockSignals(False)

    def _make_editor(self, s, value, cfg: Config):
        if s.kind == "bool":
            w = QCheckBox()
            w.setChecked(bool(value))
            w.setCursor(Qt.PointingHandCursor)
            w.toggled.connect(self._edited)
            return w
        if s.kind == "enum" and s.key == "sla_head_style":     # three pictures, as in other slicers
            from .support_pictures import StylePicker
            from ..sla_supports import head_style
            value = head_style({**cfg.values, "sla_head_style": value})
            w = StylePicker(s.options, value, theme.ACCENT, "#8a8f98")
            # a picture acts at once, as a switch does: picked, the supports are built that way (it waited
            # for its row's Apply, and a picked picture seemed to do nothing)
            w.currentIndexChanged.connect(lambda i: self._picked(w.itemData(i)))
            return w
        if s.kind == "enum":
            w = NoWheelCombo()
            w.setFocusPolicy(Qt.StrongFocus)
            for opt in s.options:
                w.addItem(option_label(opt), opt[0])
            w.setCurrentIndex(max(0, [o[0] for o in s.options].index(value) if value in [o[0] for o in s.options] else 0))
            w.setMinimumWidth(150)
            w.currentIndexChanged.connect(lambda i: self._edited(w.itemData(i)))
            return w
        if s.kind == "text":
            if s.key.endswith("gcode"):
                w = QPlainTextEdit()
                w.setPlainText(value)
                default = default_start_gcode(cfg) if s.key == "start_gcode" else default_end_gcode(cfg)
                w.setPlaceholderText(default)
                w.setFixedHeight(150)
                w.setLayoutDirection(Qt.LeftToRight)
                w.textChanged.connect(lambda: self._edited(w.toPlainText()))
                return w
            w = QLineEdit(str(value))
            w.setFixedWidth(150)
            w.editingFinished.connect(lambda: self._edited(w.text()))
            w.returnPressed.connect(lambda: self.apply() if self.staged else None)
            return w
        if s.key in MICRON_KEYS:                    # layer thickness: shown in microns (32 µm, not 0.032 mm)
            w = NoWheelInt()
            w.setFocusPolicy(Qt.StrongFocus)
            w.setRange(int(round((s.minimum or 0.005) * 1000)), int(round((s.maximum or 0.3) * 1000)))
            w.setSingleStep(1)
            w.setValue(int(round(float(value) * 1000)))
            w.setSuffix(" " + tr("micron_unit"))
            w.setKeyboardTracking(False)
            w.setFixedWidth(118)
            w.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            w.setButtonSymbols(QSpinBox.NoButtons)
            w.valueChanged.connect(lambda v: self._edited(round(v / 1000.0, 4)))
            if self.staged:
                w.lineEdit().returnPressed.connect(lambda: QTimer.singleShot(0, self.apply))
            return w
        if s.kind == "int":
            w = NoWheelInt()
            w.setFocusPolicy(Qt.StrongFocus)
            w.setRange(int(s.minimum if s.minimum is not None else -10 ** 6), int(s.maximum if s.maximum is not None else 10 ** 6))
            w.setValue(int(value))
        else:
            w = NoWheelDouble()
            w.setFocusPolicy(Qt.StrongFocus)
            decimals = 3 if s.step < 0.01 else 2 if s.step < 1 else 1
            w.setDecimals(decimals)
            w.setRange(s.minimum if s.minimum is not None else -1e6, s.maximum if s.maximum is not None else 1e6)
            w.setSingleStep(s.step)
            w.setValue(float(value))
        if s.unit:
            w.setSuffix(f" {s.unit}")
        w.setKeyboardTracking(False)
        w.setFixedWidth(118)
        w.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        w.setButtonSymbols(QSpinBox.NoButtons)
        w.valueChanged.connect(self._edited)
        if self.staged:                             # Enter in the box = Apply
            w.lineEdit().returnPressed.connect(lambda: QTimer.singleShot(0, self.apply))
        return w


class SettingRows(Mapping):
    """The panel's settings, key -> SettingRow, each row made when it is first asked for. Shown as tiles, the
    panel shows none of its ~90 rows (a tile opens its own window with its own rows), and making them all again
    stopped the window 1-2 s on every choice of a printer or a material (the lab's log, 24.12)."""

    def __init__(self):
        self._make = {}
        self.built: dict[str, SettingRow] = {}       # the rows that exist: only these need new values shown

    def add(self, key: str, make):
        self._make[key] = make

    def __getitem__(self, key) -> SettingRow:
        if key not in self.built:
            self.built[key] = self._make[key]()
        return self.built[key]

    def __contains__(self, key) -> bool:             # Mapping's own would make the row
        return key in self._make

    def __iter__(self):
        return iter(self._make)

    def __len__(self) -> int:
        return len(self._make)


class SettingsPanel(QWidget):
    """Printer / material / quality pickers plus all editable settings."""
    changed = Signal()
    valueEdited = Signal(str, object)      # a value the user typed or picked
    technologyChanged = Signal(str)
    filamentEditRequested = Signal()
    cfsSyncRequested = Signal()
    settingApplied = Signal(str)           # a row's "Apply": that one setting should take effect now
    simpleChanged = Signal(bool)           # Simple / Full switched
    scopeEdited = Signal(str, object)      # a support / raft value for the selected models only
    scopeReset = Signal(str)               # a selected model's own support / raft value dropped

    # with models selected these go to those models (their own settings), not to the plate; the on / off
    # switches stay the plate's
    PLATE_ONLY = frozenset({"support_enable", "sla_raft_join", "sla_raft_join_mode", "sla_raft_join_width", "sla_raft_join_reach", "sla_internal_supports", "sla_internal_spacing",
                            "sla_cavity_pillars", "sla_cavity_outside", "sla_cavity_spacing", "sla_cavity_diameter"})

    def __init__(self, printer: str, material: str | None, quality: str | None, overrides: dict, show_advanced: bool):
        super().__init__()
        replaced = current_printer(printer) != printer
        printer = current_printer(printer)
        self.printer_id = printer if offered(printer) else default_printer()
        self.material_id = material
        self.quality_id = quality
        self.overrides = {k: v for k, v in (overrides or {}).items()
                          if k in SCHEMA_BY_KEY and not (replaced and k in PLATE_KEYS)}
        self.show_advanced = show_advanced
        self.filter_text = ""
        self._building = False
        self._expanded: dict[str, bool] = {}
        self.scope = None                  # callable: the selected models (support / raft edits go to them)
        self._scope_banner = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        card = QFrame()
        card.setObjectName("Card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 12, 14, 14)
        cl.setSpacing(6)
        self.printer_combo = self._profile_combo()
        self.material_combo = self._profile_combo()
        self.quality_combo = self._profile_combo()
        # printer families: FILAMENT (FDM) / RESIN (LCD, DLP, SLA) / UV (PolyJet: UV-cured jetting)
        self.kind = printer_kind(profiles.load("printers").get(self.printer_id, {}))
        self._prefs().setValue(f"last_printer_{self.kind}", self.printer_id)
        kinds = QHBoxLayout()
        kinds.setSpacing(4)
        self.kind_buttons = {}
        for kind in KINDS:
            b = QToolButton()
            b.setText(tr("kind_" + kind))
            b.setToolTip(tr("kind_" + kind + "_tip"))
            b.setCheckable(True)
            b.setAutoExclusive(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setObjectName("KindTab")
            b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            b.setChecked(kind == self.kind)
            b.clicked.connect(lambda _=False, k=kind: self._on_kind(k))
            kinds.addWidget(b)
            self.kind_buttons[kind] = b
        cl.addLayout(kinds)
        for key, icon_name, combo in (("printer", "printer", self.printer_combo), ("material", "spool", self.material_combo),
                                      ("quality", "layers", self.quality_combo)):
            row = QHBoxLayout()
            ic = QLabel()
            ic.setPixmap(theme.icon(icon_name, theme.TEXT_DIM, 16).pixmap(16, 16))
            row.addWidget(ic)
            t = QLabel(tr(key))
            t.setObjectName("SectionTitle")
            row.addWidget(t)
            row.addStretch(1)
            if key in ("printer", "material"):
                lib = QToolButton()
                lib.setIcon(theme.icon("settings", theme.TEXT_DIM, 16))
                lib.setToolTip(tr("manage_printers") if key == "printer" else tr("manage_materials"))
                lib.setCursor(Qt.PointingHandCursor)
                # open after the click event has unwound: open_library rebuilds the panel (both these gear
                # buttons included) when the dialog closes, and doing that inside the button's own clicked
                # emission deleted the button mid-signal - a use-after-free that crashed natively, often only
                # on the next gear click (open one gear, close, open the other)
                lib.clicked.connect(lambda _=False, k=key: QTimer.singleShot(
                    0, lambda k=k: self.open_library("printers" if k == "printer" else "materials")))
                row.addWidget(lib)
            if key == "material":
                # back to the resin's original settings: drops edits in the panel and changes saved over the profile
                self.material_default_btn = QToolButton()
                self.material_default_btn.setObjectName("MaterialDefault")
                self.material_default_btn.setText(tr("material_default"))
                self.material_default_btn.setIcon(theme.icon("reset", theme.TEXT_DIM, 16))
                self.material_default_btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
                self.material_default_btn.setToolTip(tr("material_default_tip"))
                self.material_default_btn.setCursor(Qt.PointingHandCursor)
                self.material_default_btn.clicked.connect(self.ask_material_default)
                row.addWidget(self.material_default_btn)
            if key == "printer":
                printer_row = row
                # favorites: star the printers you use; the filter switches between favorites and all printers
                self.fav_btn = QToolButton()
                self.fav_btn.setCursor(Qt.PointingHandCursor)
                self.fav_btn.clicked.connect(self._toggle_favorite)
                row.addWidget(self.fav_btn)
                self.fav_only_btn = QToolButton()
                self.fav_only_btn.setCheckable(True)
                self.fav_only_btn.setCursor(Qt.PointingHandCursor)
                self.fav_only_btn.setChecked(self._prefs().value("favorites_only", "false") == "true")
                self.fav_only_btn.toggled.connect(self._on_favorites_only)
                row.addWidget(self.fav_only_btn)
                self.profile_menu_btn = QToolButton()
                self.profile_menu_btn.setIcon(theme.icon("save", theme.TEXT_DIM, 16))
                self.profile_menu_btn.setPopupMode(QToolButton.InstantPopup)
                self.profile_menu_btn.setCursor(Qt.PointingHandCursor)
                self.profile_menu_btn.setMenu(self._profile_menu())
                row.addWidget(self.profile_menu_btn)
            cl.addLayout(row)
            cl.addWidget(combo)
            if key == "printer":
                # the printers grouped under their maker: the combo stays as the hidden state store, and this
                # button opens a menu of vendors, each with its own printers (the flat list was long)
                combo.hide()
                self.printer_button = QToolButton()
                self.printer_button.setObjectName("PrinterPick")
                self.printer_button.setPopupMode(QToolButton.InstantPopup)
                self.printer_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
                self.printer_button.setCursor(Qt.PointingHandCursor)
                self.printer_button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                cl.addWidget(self.printer_button)
                combo.currentIndexChanged.connect(self._sync_printer_button)
            if key == "material":
                # the resins grouped by company, then by what they are for (models, crowns, splints...): the combo
                # stays as the hidden state store, as for the printers
                combo.hide()
                self.material_button = QToolButton()
                self.material_button.setObjectName("PrinterPick")
                self.material_button.setPopupMode(QToolButton.InstantPopup)
                self.material_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
                self.material_button.setIconSize(QSize(MATERIAL_PICTURE, MATERIAL_PICTURE))
                self.material_button.setCursor(Qt.PointingHandCursor)
                self.material_button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                self.material_button.setContextMenuPolicy(Qt.CustomContextMenu)
                self.material_button.customContextMenuRequested.connect(
                    lambda pos: self._material_photo_menu(pos, self.material_button))
                # a click on the bottle shows it large (its label can be read); on the name, the resin menu
                self.material_button.installEventFilter(self)
                self.material_button.setToolTip(tr("bottle_click_tip"))
                cl.addWidget(self.material_button)
                combo.currentIndexChanged.connect(self._sync_material_button)
            if key == "quality":
                # resin mode (Stable / Fast) right under the quality: picks the maker's exposure and motion row
                self.mode_combo = self._profile_combo()
                for opt in SCHEMA_BY_KEY["exposure_mode"].options:
                    self.mode_combo.addItem(option_label(opt), opt[0])
                self.mode_combo.currentIndexChanged.connect(self._on_mode)
                cl.addWidget(self.mode_combo)
            if key == "printer":
                # build plate of the chosen printer (full plate or a smaller/other plate size)
                prow = QHBoxLayout()
                pl = QLabel(tr("plate"))
                pl.setObjectName("Faint")
                prow.addWidget(pl)
                self.plate_combo = NoWheelCombo()
                self.plate_combo.setFocusPolicy(Qt.StrongFocus)
                self.plate_combo.currentIndexChanged.connect(self._on_plate)
                prow.addWidget(self.plate_combo, 1)
                cl.addLayout(prow)
        lay.addWidget(card)
        # the whole card folds into a floating button in its place (Benny 14.12)
        from .fold import Fold
        self.top_card = card
        self.fold = Fold(card, lay, printer_row, "printer", self.fold_summary, "fold_printer_card", self._prefs(),
                         picture=lambda: self.printer_button.icon())
        self.printer_combo.currentIndexChanged.connect(self.fold.refresh)
        self.material_combo.currentIndexChanged.connect(self.fold.refresh)

        from .filament_panel import FilamentPanel
        self.filament_panel = FilamentPanel()
        self.filament_panel.valuesChanged.connect(self._apply_filament_values)
        self.filament_panel.syncRequested.connect(self.cfsSyncRequested.emit)
        self.filament_panel.edit_btn.clicked.connect(self.filamentEditRequested.emit)
        lay.addWidget(self.filament_panel)

        tools = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("search"))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._on_search)
        tools.addWidget(self.search, 1)
        self.reset_all_btn = QToolButton()
        self.reset_all_btn.setIcon(theme.icon("reset", theme.TEXT_DIM, 18))
        self.reset_all_btn.setToolTip(tr("reset_all"))
        self.reset_all_btn.clicked.connect(self.reset_all)
        tools.addWidget(self.reset_all_btn)
        lay.addLayout(tools)
        # Simple: only the supports and the raft, the settings changed day to day; Full: every section
        mode = QHBoxLayout()
        mode.setSpacing(0)
        self.simple_btn = QToolButton()
        self.simple_btn.setText(tr("settings_simple"))
        self.simple_btn.setToolTip(tr("settings_simple_tip"))
        self.full_btn = QToolButton()
        self.full_btn.setText(tr("settings_full"))
        from PySide6.QtWidgets import QButtonGroup
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        for b in (self.simple_btn, self.full_btn):
            b.setCheckable(True)
            b.setToolButtonStyle(Qt.ToolButtonTextOnly)
            b.setMinimumWidth(90)
            self._mode_group.addButton(b)
            mode.addWidget(b)
        mode.addStretch(1)
        self.simple = False
        self.full_btn.setChecked(True)
        self.simple_btn.clicked.connect(lambda: self.set_simple(True, user=True))
        self.full_btn.clicked.connect(lambda: self.set_simple(False, user=True))
        lay.addLayout(mode)
        self.advanced = QCheckBox(tr("show_advanced"))
        self.advanced.setChecked(show_advanced)
        self.advanced.toggled.connect(self._on_advanced)
        lay.addWidget(self.advanced)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lay.addWidget(self.scroll, 1)

        self.printer_combo.currentIndexChanged.connect(self._on_printer)
        self.material_combo.currentIndexChanged.connect(self._on_material)
        # each resin's bottle beside its name; right-click sets the resin's own photo (the maker's bottle)
        self.material_combo.setIconSize(QSize(MATERIAL_PICTURE, MATERIAL_PICTURE))
        self.material_combo.setContextMenuPolicy(Qt.CustomContextMenu)
        self.material_combo.customContextMenuRequested.connect(self._material_photo_menu)
        self.quality_combo.currentIndexChanged.connect(self._on_quality)
        self._fill_printers()
        self._fill_dependent()
        self._default_plate()
        self.rebuild()
        self.changed.connect(self._update_material_default)
        self.changed.connect(self._refresh_mode_combo)
        self._update_material_default()

    # -------------------------------------------------------------- profiles
    def _profile_combo(self):
        c = NoWheelCombo()
        c.setObjectName("ProfileCombo")
        c.setFocusPolicy(Qt.StrongFocus)
        c.setMaxVisibleItems(20)
        return c

    def _profile_menu(self):
        m = QMenu(self)
        m.addAction(theme.icon("printer"), tr("save_printer"), lambda: self._save_profile("printers"))
        m.addAction(theme.icon("spool"), tr("save_material"), lambda: self._save_profile("materials"))
        m.addSeparator()
        m.addAction(theme.icon("trash"), tr("delete_profile"), self._delete_profile)
        return m

    def _printer_kind(self) -> tuple[str, str]:
        """(technology, process) of the printer: asked for hundreds of times per action (every config() and
        every model drawn), each reading and parsing the printer file - kept until the printer or a
        profile file changes (on Windows each read is also scanned by the antivirus)."""
        key = (self.printer_id, profiles.files_stamp())
        hit = getattr(self, "_kind_cache", None)
        if hit is None or hit[0] != key:
            p = profiles.load("printers")[self.printer_id]
            hit = self._kind_cache = (key, (profiles.technology_of(p), profiles.process_of(p)))
        return hit[1]

    @property
    def technology(self) -> str:
        return self._printer_kind()[0]

    @property
    def process(self) -> str:
        return self._printer_kind()[1]

    # ---------------------------------------------------------------- favorite printers
    @staticmethod
    def _prefs():
        from PySide6.QtCore import QSettings
        return QSettings(QSettings.defaultFormat(), QSettings.UserScope, "UniSlicer", "UniSlicer")

    def favorites(self) -> list[str]:
        try:
            fav = json.loads(str(self._prefs().value("favorite_printers", "[]")))
        except ValueError:
            fav = []
        return [f for f in fav if isinstance(f, str)]

    def _set_favorites(self, fav: list[str]) -> None:
        s = self._prefs()
        s.setValue("favorite_printers", json.dumps(fav))
        s.sync()

    def _toggle_favorite(self):
        fav = self.favorites()
        if self.printer_id in fav:
            fav.remove(self.printer_id)
        else:
            fav.append(self.printer_id)
        self._set_favorites(fav)
        self._fill_printers()

    def _on_favorites_only(self, on: bool):
        s = self._prefs()
        s.setValue("favorites_only", "true" if on else "false")
        s.sync()
        self._fill_printers()

    def _update_fav_buttons(self):
        if not hasattr(self, "fav_btn"):
            return
        starred = self.printer_id in self.favorites()
        self.fav_btn.setIcon(theme.icon("star_fill" if starred else "star", theme.WARNING if starred else theme.TEXT_DIM, 16))
        self.fav_btn.setToolTip(tr("fav_remove") if starred else tr("fav_add"))
        only = self.fav_only_btn.isChecked()
        self.fav_only_btn.setIcon(theme.icon("star_fill" if only else "layers", theme.ACCENT if only else theme.TEXT_DIM, 16))
        tip = tr("fav_all") if only else tr("fav_only")
        if only and not self.favorites():
            tip = tr("fav_none")
        self.fav_only_btn.setToolTip(tip)

    def _on_kind(self, kind: str):
        """Show one printer family; switching family moves to the last printer used in it."""
        if kind == self.kind:
            return
        self.kind = kind
        printers = profiles.load("printers")
        last = str(self._prefs().value(f"last_printer_{kind}", ""))
        target = last if last in printers and printer_kind(printers[last]) == kind else None
        if target is None:
            fav = [p for p in self.favorites() if p in printers and printer_kind(printers[p]) == kind]
            members = sorted((pid for pid, p in printers.items() if printer_kind(p) == kind),
                             key=lambda pid: (printers[pid].get("vendor") != "Generic", printers[pid].get("vendor", ""),
                                              printers[pid]["name"]))
            target = (fav or members or [self.printer_id])[0]
        self._fill_printers()
        idx = self.printer_combo.findData(target)
        if idx >= 0:
            self.printer_combo.blockSignals(True)
            self.printer_combo.setCurrentIndex(idx)
            self.printer_combo.blockSignals(False)
            self._on_printer(idx)

    def select_printer(self, pid: str) -> bool:
        """Choose a printer from code (switches the printer family tab when needed)."""
        printers = profiles.load("printers")
        if not offered(pid, printers):
            return False
        kind = printer_kind(printers[pid])
        if kind != self.kind:
            self.kind = kind
            self.kind_buttons[kind].setChecked(True)
            self._fill_printers()
        idx = self.printer_combo.findData(pid)
        if idx < 0:
            return False
        if idx == self.printer_combo.currentIndex() and pid != self.printer_id:
            self._on_printer(idx)
        else:
            self.printer_combo.setCurrentIndex(idx)
        return True

    def _mode_key(self) -> str:
        """What the mode list under the quality chooses: the Asiga print mode on an Asiga printer (fast +
        Separation Detect / fast / regular, as Composer's print window), else the resin's Stable / Fast row."""
        return "asiga_mode" if self.config()["sla_format"] == "asiga" else "exposure_mode"

    def _on_mode(self, index):
        if self._building or index < 0:
            return
        mode = self.mode_combo.itemData(index)
        key = getattr(self.mode_combo, "_key", "exposure_mode")
        if mode and mode != self.config()[key]:
            self.set_value(key, mode)
            self.rebuild()
            self.changed.emit()

    def _refresh_mode_combo(self):
        combo = getattr(self, "mode_combo", None)
        if combo is None:
            return
        sla = self.technology == "sla"
        combo.setVisible(sla)
        if not sla:
            return
        key = self._mode_key()
        combo.blockSignals(True)
        if getattr(combo, "_key", "exposure_mode") != key:          # the options of what it chooses now
            combo.clear()
            for opt in SCHEMA_BY_KEY[key].options:
                combo.addItem(option_label(opt), opt[0])
            combo._key = key
        if key == "asiga_mode":
            combo.setEnabled(True)
            combo.setToolTip(tip(SCHEMA_BY_KEY["asiga_mode"]))
        else:
            table = (profiles.load("materials").get(self.material_id or "", {}).get("layer_table", {})
                     .get(self.printer_id))
            combo.setEnabled(bool(table))
            combo.setToolTip(tr("mode_tip") if table else tr("mode_no_table"))
        i = combo.findData(self.config()[key])
        combo.setCurrentIndex(max(0, i))
        combo.blockSignals(False)

    def _refresh_filament_panel(self):
        self._refresh_mode_combo()
        panel = getattr(self, "filament_panel", None)
        if panel is not None:
            fdm = self.technology == "fdm"
            panel.setVisible(fdm)
            if fdm:
                panel.refresh(self.config())

    def _apply_filament_values(self, values: dict):
        for k, v in values.items():
            self.set_value(k, v)
        self._refresh_filament_panel()
        self.changed.emit()

    def fold_summary(self) -> str:
        """The folded card's button: the printer and the resin, short."""
        def short(text: str, last: bool) -> str:
            parts = [x.strip() for x in str(text or "").replace("\u2605", "").split("\u00b7") if x.strip()]
            return (parts[-1] if last else parts[0]) if parts else ""
        import re
        printer = re.sub(r"\s*\([^)]*\)", "", short(self.printer_combo.currentText(), False)).strip()
        words = printer.split()
        if len(words) >= 3:
            printer = " ".join(words[1:])          # without the maker: "Sonic XL 4K Plus", "MAX 2"
        material = short(self.material_combo.currentText(), True)
        return " \u00b7 ".join(x for x in (printer, material) if x)

    def _sync_printer_button(self, *_):
        """Show the chosen printer on the button, and rebuild the vendor menu from the combo's items."""
        btn = getattr(self, "printer_button", None)
        if btn is None:
            return
        combo = self.printer_combo
        i = combo.currentIndex()
        name = combo.itemText(i) if i >= 0 else tr("printer")
        btn.setText("  " + name + "    ▾  ")
        # the chosen printer's picture on the button too: a look-alike (XL 4K 2020 for the XL 4K Plus) shows
        pid = combo.itemData(i) if i >= 0 else None
        if pid:
            from PySide6.QtGui import QIcon
            from . import printer_images
            btn.setIcon(QIcon(printer_images.pixmap(pid, profiles.load("printers").get(pid, {}), PRINTER_PICTURE * 2)))
            btn.setIconSize(QSize(PRINTER_PICTURE, PRINTER_PICTURE))
            btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        btn.setMenu(self._build_printer_menu())

    def _build_printer_menu(self) -> QMenu:
        """A menu of the printers now in the combo, grouped under each maker; picking one selects it (which
        goes through the combo, so every bit of printer-change logic runs as before)."""
        import collections
        combo = self.printer_combo
        printers = profiles.load("printers")
        by_vendor: dict = collections.OrderedDict()
        for i in range(combo.count()):
            pid = combo.itemData(i)
            if not pid:                                  # a separator between vendor groups in the combo
                continue
            vendor = printers.get(pid, {}).get("vendor") or tr("vendor_other")
            by_vendor.setdefault(vendor, []).append(i)
        from PySide6.QtGui import QIcon
        from . import printer_images
        menu = QMenu(self.printer_button)
        pictures = _MenuPictures(PRINTER_PICTURE)
        pictures.setParent(menu)
        cur = combo.currentIndex()
        starred = lambda i: combo.itemText(i).lstrip().startswith("★")
        for vendor, idxs in by_vendor.items():
            # the favourites (★) float to the top of the maker's submenu, a thin line under them; the rest keep order
            idxs = sorted(idxs, key=lambda i: 0 if starred(i) else 1)
            favs = sum(1 for i in idxs if starred(i))
            sub = menu.addMenu(f"  {vendor}    ({len(idxs)})")
            sub.setStyle(pictures)
            for n, i in enumerate(idxs):
                if n == favs and 0 < favs < len(idxs):
                    sub.addSeparator()
                act = sub.addAction(combo.itemText(i))
                pid = combo.itemData(i)
                act.setIcon(QIcon(printer_images.pixmap(pid, printers.get(pid, {}), PRINTER_PICTURE * 2)))
                note = combo.itemData(i, Qt.ToolTipRole)
                if note:
                    act.setToolTip(str(note))
                act.setCheckable(True)
                act.setChecked(i == cur)
                act.triggered.connect(lambda _=False, i=i: self.printer_combo.setCurrentIndex(i))
        # the chosen printer's photo: the maker's product photo, or one of the machine in the lab
        pid = combo.itemData(cur) if cur >= 0 else None
        if pid:
            menu.addSeparator()
            menu.addAction(tr("printer_photo_set"), lambda: QTimer.singleShot(0, lambda: self._choose_printer_photo(pid)))
            if printer_images.has_own_photo(pid):
                menu.addAction(tr("printer_photo_clear"), lambda: QTimer.singleShot(0, lambda: self._clear_printer_photo(pid)))
        return menu

    def _choose_printer_photo(self, pid: str):
        import os
        from . import printer_images
        path, _ = QFileDialog.getOpenFileName(self, tr("printer_photo_set"), os.path.expanduser("~"),
                                              "Images (*.png *.jpg *.jpeg *.webp *.bmp)")
        if not path:
            return
        try:
            printer_images.set_photo(pid, path)
        except (OSError, ValueError):
            QMessageBox.warning(self, tr("printer_photo_set"), tr("printer_photo_bad"))
            return
        self._sync_printer_button()

    def _material_photo_menu(self, pos, widget=None):
        from . import printer_images
        mid = self.material_id
        if not mid:
            return
        widget = widget or self.material_combo
        m = QMenu(self)
        m.addAction(tr("material_photo_set"), lambda: QTimer.singleShot(0, lambda: self._choose_material_photo(mid)))
        if printer_images.has_own_photo(mid, "materials"):
            m.addAction(tr("material_photo_clear"), lambda: QTimer.singleShot(0, lambda: self._clear_material_photo(mid)))
        m.exec(widget.mapToGlobal(pos))

    def _on_bottle(self, btn, x: float) -> bool:
        """Is this x (in the button) on its bottle? The bottle sits at the start of the text's side: the left,
        or the right in a right-to-left language."""
        room = btn.iconSize().width() + 14
        return x >= btn.width() - room if btn.layoutDirection() == Qt.RightToLeft else x <= room

    def eventFilter(self, obj, ev):
        btn = getattr(self, "material_button", None)
        if obj is btn and btn is not None and ev.type() == QEvent.Type.MouseButtonPress \
                and ev.button() == Qt.LeftButton and self._on_bottle(btn, ev.position().x()):
            if self.show_bottle():
                return True                      # the menu stays closed
        return super().eventFilter(obj, ev)

    def show_bottle(self) -> bool:
        """The chosen resin's bottle, large. False when it has no photo (a drawn bottle: the menu opens)."""
        from . import printer_images
        from .bottle_view import BottleView
        mid = self.material_id
        path = printer_images.large_photo_path(mid) if mid else None
        if not path:
            return False
        prof = profiles.load("materials").get(mid, {})
        vendor = prof.get("vendor") or ""
        name = profiles.display_name(prof, i18n.LANG)
        title = f"{vendor} · {name}" if vendor and vendor != "Generic" else name
        self._bottle_view = BottleView(title, path, self.window())
        self._bottle_view.open()
        return True

    def _sync_material_button(self, *_):
        """Show the chosen resin (its bottle and name) on the button, and rebuild the company / type menu."""
        btn = getattr(self, "material_button", None)
        if btn is None:
            return
        combo = self.material_combo
        i = combo.currentIndex()
        btn.setText("  " + (combo.itemText(i) if i >= 0 else tr("material")) + "    ▾  ")
        btn.setIcon(combo.itemIcon(i) if i >= 0 else QIcon())
        btn.setMenu(self._build_material_menu())

    def _build_material_menu(self) -> QMenu:
        """The resins now in the list: a submenu per company (those with resins made for this printer first),
        and in it a section per kind of resin; the lab's own saved profiles in a submenu of their own. Picking
        one selects it through the combo, so every bit of material-change logic runs as before."""
        import collections
        from . import printer_images
        combo = self.material_combo
        mats = profiles.load("materials")
        pictures = _MenuPictures(MATERIAL_PICTURE)
        menu = QMenu(self.material_button)
        pictures.setParent(menu)
        cur = combo.currentIndex()
        groups: dict = collections.OrderedDict()
        for i in range(combo.count()):
            mid = combo.itemData(i)
            if not mid:
                continue
            prof = mats.get(mid, {})
            company = tr("my_profiles") if str(mid).startswith("user_") else (prof.get("vendor") or tr("vendor_other"))
            groups.setdefault(company, []).append(i)
        starred = lambda i: combo.itemText(i).lstrip().startswith("★")
        mine = next((c for c, idxs in groups.items() if cur in idxs), None)       # the chosen resin's company first
        order = sorted(groups, key=lambda c: (c != tr("my_profiles"), c != mine,
                                              not any(starred(i) for i in groups[c]), c.lower()))
        amp = lambda t: t.replace("&", "&&")              # a menu reads "&" as a shortcut mark ("Crown & bridge")
        for company in order:
            idxs = groups[company]
            mark = "★ " if any(starred(i) for i in idxs) else ""
            sub = menu.addMenu(amp(f"  {mark}{company}    ({len(idxs)})"))
            sub.setStyle(pictures)
            by_type: dict = collections.OrderedDict((k, []) for k in RESIN_TYPES)
            for i in idxs:
                by_type[resin_type(mats.get(combo.itemData(i), {}))].append(i)
            for kind, members in by_type.items():
                if not members:
                    continue
                head = sub.addAction(amp(tr("mtype_" + kind)))
                head.setEnabled(False)
                f = head.font()
                f.setBold(True)
                head.setFont(f)
                for i in sorted(members, key=lambda i: (0 if starred(i) else 1, combo.itemText(i).lower())):
                    text = combo.itemText(i)
                    prefix = f"{company} · "
                    short = text.replace(prefix, "", 1) if prefix in text else text
                    act = sub.addAction(combo.itemIcon(i), "   " + amp(short))
                    note = combo.itemData(i, Qt.ToolTipRole)
                    if note:
                        act.setToolTip(str(note))
                    act.setCheckable(True)
                    act.setChecked(i == cur)
                    act.triggered.connect(lambda _=False, i=i: self.material_combo.setCurrentIndex(i))
                sub.addSeparator()
        mid = combo.itemData(cur) if cur >= 0 else None
        if mid:
            menu.addSeparator()
            menu.addAction(tr("material_photo_set"), lambda: QTimer.singleShot(0, lambda: self._choose_material_photo(mid)))
            if printer_images.has_own_photo(mid, "materials"):
                menu.addAction(tr("material_photo_clear"), lambda: QTimer.singleShot(0, lambda: self._clear_material_photo(mid)))
        return menu

    def _choose_material_photo(self, mid: str):
        import os
        from . import printer_images
        path, _ = QFileDialog.getOpenFileName(self, tr("material_photo_set"), os.path.expanduser("~"),
                                              "Images (*.png *.jpg *.jpeg *.webp *.bmp)")
        if not path:
            return
        try:
            printer_images.set_photo(mid, path, "materials")
        except (OSError, ValueError):
            QMessageBox.warning(self, tr("material_photo_set"), tr("printer_photo_bad"))
            return
        self._fill_dependent()

    def _clear_material_photo(self, mid: str):
        from . import printer_images
        printer_images.clear_photo(mid, "materials")
        self._fill_dependent()

    def _clear_printer_photo(self, pid: str):
        from . import printer_images
        printer_images.clear_photo(pid)
        self._sync_printer_button()

    def _fill_printers(self):
        self._building = True
        self.printer_combo.clear()
        items = sorted(profiles.load("printers").items(),
                       key=lambda kv: (profiles.technology_of(kv[1]) != "fdm", kv[1].get("vendor") != "Generic",
                                       kv[1].get("vendor", ""), kv[1]["name"]))
        fav = set(self.favorites())
        # a profile marked hidden (an unfinished template, e.g. one whose screen would print stretched) is not
        # offered - unless it is the one in use, so a saved choice is not lost
        loaded = dict(items)
        items = [kv for kv in items if (not kv[1].get("hidden") or kv[0] == self.printer_id) and offered(kv[0], loaded)]
        kind = getattr(self, "kind", None)
        if kind:
            items = [kv for kv in items if printer_kind(kv[1]) == kind]
        if getattr(self, "fav_only_btn", None) is not None and self.fav_only_btn.isChecked() and fav:
            # favorites only (the printer in use stays listed so the selection is never lost)
            items = [kv for kv in items if kv[0] in fav or kv[0] == self.printer_id]
        last = None
        for pid, p in items:
            tech = profiles.technology_of(p)
            group = (tech, p.get("vendor", ""))
            if last is not None and group != last:
                self.printer_combo.insertSeparator(self.printer_combo.count())
            last = group
            badge = "FDM" if tech == "fdm" else PROCESS_BADGE.get(p.get("values", {}).get("sla_process", "lcd"), "RESIN")
            star = "★ " if pid in fav else ""
            self.printer_combo.addItem(f"{star}{p['name']}   ·  {badge}", pid)
            if p.get("note"):
                self.printer_combo.setItemData(self.printer_combo.count() - 1, p["note"], Qt.ToolTipRole)
        self.printer_combo.setCurrentIndex(max(0, self.printer_combo.findData(self.printer_id)))
        self._building = False
        self._sync_printer_button()                      # the vendor menu follows the printers now listed
        self._update_fav_buttons()

    def _default_plate(self):
        """A printer with manufacturer plates starts on its first one unless a plate was chosen."""
        if not any(k in self.overrides for k in PLATE_KEYS):
            first = (profiles.plates(self.printer_id) or [None])[0]
            if first:
                self.overrides.update({"plate_width": first["width"], "plate_depth": first["depth"]})

    def _fill_plates(self):
        self._building = True
        self.plate_combo.clear()
        base = self.base_config()
        cfg = self.config()
        shape = base.get("bed_shape", "rect")
        if shape == "ring":
            label = tr("plate_ring").format(base["bed_x"], base.get("bed_inner_diameter", 0))
        elif shape == "round":
            label = tr("plate_round").format(base["bed_x"])
        else:
            label = tr("plate_full").format(base["bed_x"], base["bed_y"])
        self.plate_combo.addItem(label, None)
        current = (cfg["plate_width"], cfg["plate_depth"], cfg["plate_offset_x"], cfg["plate_offset_y"])
        select = 0
        for p in profiles.plates(self.printer_id):
            label = tr("plate_item").format(p["name"], p["width"], p["depth"])
            self.plate_combo.addItem(label, p)
            if (p["width"], p["depth"], p.get("offset_x", 0.0), p.get("offset_y", 0.0)) == current:
                select = self.plate_combo.count() - 1
        self.plate_combo.insertSeparator(self.plate_combo.count())
        self.plate_combo.addItem(tr("plate_add"), "add")
        if select == 0 and current[0] > 0:   # a size typed in the settings, not in the list
            self.plate_combo.insertItem(1, tr("plate_item").format(tr("custom"), current[0], current[1]), "custom")
            select = 1
        self.plate_combo.setCurrentIndex(select)
        self._building = False

    def _on_plate(self, index):
        if self._building or index < 0:
            return
        data = self.plate_combo.itemData(index)
        if data == "custom":
            return
        if data == "add":
            self._add_plate()
            return
        values = {"plate_width": 0.0, "plate_depth": 0.0, "plate_offset_x": 0.0, "plate_offset_y": 0.0}
        if isinstance(data, dict):
            values = {"plate_width": float(data["width"]), "plate_depth": float(data["depth"]),
                      "plate_offset_x": float(data.get("offset_x", 0.0)), "plate_offset_y": float(data.get("offset_y", 0.0))}
        for k, v in values.items():
            if v:
                self.overrides[k] = v
            else:
                self.overrides.pop(k, None)
        self.rebuild()
        self.changed.emit()

    def _add_plate(self):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout
        base = self.base_config()
        dlg = QDialog(self.window())
        dlg.setWindowTitle(tr("plate_add_title"))
        form = QFormLayout(dlg)
        name = QLineEdit()
        name.setPlaceholderText(tr("plate_name_hint"))
        width, depth, ox, oy = (NoWheelDouble() for _ in range(4))
        for sb, value, hi in ((width, base["bed_x"], base["bed_x"]), (depth, base["bed_y"], base["bed_y"]),
                              (ox, 0.0, base["bed_x"] / 2), (oy, 0.0, base["bed_y"] / 2)):
            sb.setRange(-hi if sb in (ox, oy) else 1.0, hi)
            sb.setDecimals(2)
            sb.setSuffix(" mm")
            sb.setValue(value)
        form.addRow(tr("plate_name"), name)
        form.addRow(tr("plate_width"), width)
        form.addRow(tr("plate_depth"), depth)
        form.addRow(tr("plate_offset_x"), ox)
        form.addRow(tr("plate_offset_y"), oy)
        note = QLabel(tr("plate_add_note"))
        note.setObjectName("Faint")
        note.setWordWrap(True)
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            self._fill_plates()
            return
        label = name.text().strip() or tr("plate_default_name")
        profiles.add_plate(self.printer_id, label, width.value(), depth.value(), ox.value(), oy.value())
        self.overrides.update({"plate_width": width.value(), "plate_depth": depth.value()})
        for k, sb in (("plate_offset_x", ox), ("plate_offset_y", oy)):
            if sb.value():
                self.overrides[k] = sb.value()
            else:
                self.overrides.pop(k, None)
        self.rebuild()
        self.changed.emit()

    def _fill_dependent(self):
        self._building = True
        tech = self.technology
        printer = profiles.load("printers").get(self.printer_id or "") or {}
        for combo, kind, attr in ((self.material_combo, "materials", "material_id"), (self.quality_combo, "qualities", "quality_id")):
            combo.clear()
            available = profiles.for_technology(kind, tech, self.process)
            def linked(prof):
                return self.printer_id in prof.get("printers", [])
            ordered = sorted(available.items(), key=lambda kv: (not linked(kv[1]), kv[1].get("vendor", "Generic") != "Generic",
                                                                kv[1].get("vendor", ""), bool(kv[1].get("calculated")),
                                                                profiles.display_name(kv[1])))   # checked ones first
            if kind == "qualities":            # by layer thickness, thickest first: 100, 50, 32, 25 µm
                ordered = sorted(available.items(), key=lambda kv: -float((kv[1].get("values") or {}).get(
                    "sla_layer_height" if tech == "sla" else "layer_height", 0) or 0))
            last_group = None
            for pid, p in ordered:
                if p.get("printers_only") and not linked(p):     # e.g. Phrozen DS resins: only on their printers
                    continue
                if kind == "materials" and profiles.hidden_on(self.printer_id, p, printer):
                    continue                     # Phrozen's non-dental resins on a Phrozen dental printer
                vendor = p.get("vendor", "")
                group = (linked(p), vendor)
                if kind == "materials" and last_group is not None and group != last_group:
                    combo.insertSeparator(combo.count())
                last_group = group
                label = profiles.display_name(p, i18n.LANG)
                if kind == "materials" and vendor and vendor != "Generic":
                    label = f"{vendor} · {label}"
                if kind == "materials" and linked(p):
                    label = "★ " + label
                if kind == "materials":
                    from PySide6.QtGui import QIcon
                    from . import printer_images
                    combo.addItem(QIcon(printer_images.material_pixmap(pid, p, MATERIAL_PICTURE * 2)), label, pid)
                else:
                    combo.addItem(label, pid)
                if p.get("note"):
                    combo.setItemData(combo.count() - 1, p["note"], Qt.ToolTipRole)
            current = getattr(self, attr)
            shown_order = [combo.itemData(i) for i in range(combo.count()) if combo.itemData(i) is not None]
            shown = set(shown_order)
            if current in available and current not in shown and shown:
                # a resin made for other printers only (e.g. "Phrozen · Washable Dental Model" chosen on the XL,
                # then the LS+): it is not in the list here, but it stayed in use behind it - with the generic
                # values it has off its own printers (6 s exposure instead of 1 s). The same-named resin made for
                # this printer is taken instead (Phrozen Dental · Washable Dental Model), else the first one for it
                name = profiles.display_name(available[current])
                same = [k for k in shown_order if linked(available[k]) and profiles.display_name(available[k]) == name]
                firsts = [k for k in shown_order if linked(available[k])]       # the list's first, not any
                own = self._own_material(shown_order, firsts) if kind == "materials" else ""
                current = (same or ([own] if own else firsts) or [combo.itemData(0)])[0]
                setattr(self, attr, current)
            if current not in available:
                # the first resin made for this printer among those LISTED: one linked but hidden here (the
                # generic DLP resin on an Asiga printer, which lists only Asiga's) was taken, out of sight,
                # while the list showed another
                linked_ids = [k for k, v in available.items() if self.printer_id in v.get("printers", [])
                              and (k in shown or not shown)]
                current = linked_ids[0] if linked_ids else next(iter(available), None)
                if kind == "materials":
                    current = self._own_material(shown_order, linked_ids) or current
                if kind == "qualities":
                    current = "standard" if "standard" in available else ("sla_normal" if "sla_normal" in available else current)
                setattr(self, attr, current)
            combo.setCurrentIndex(max(0, combo.findData(current)))
        self._building = False
        self._sync_material_button()

    # ---- the material each printer was last used with
    def _last_materials(self) -> dict:
        import json as _json
        try:
            d = _json.loads(str(self._prefs().value("material_per_printer", "{}") or "{}"))
        except (TypeError, ValueError):
            d = {}
        return d if isinstance(d, dict) else {}

    def _remember_material(self):
        """The material the user chose is this printer's from now on (Benny 2.1: the XL came up with the generic
        "Dental model resin", the first in its list, when the resin of the printer before is not made for it)."""
        if self.printer_id and self.material_id:
            import json as _json
            d = self._last_materials()
            if d.get(self.printer_id) != self.material_id:
                d[self.printer_id] = self.material_id
                self._prefs().setValue("material_per_printer", _json.dumps(d))

    def _own_material(self, listed, linked) -> str:
        """What a printer starts on: the material last chosen on it, else the lab's model resin when it is made
        for it (never the generic one, whose exposure is not the printer's); "" when there is neither."""
        last = self._last_materials().get(self.printer_id)
        if last in listed:
            return last
        return FIRST_MATERIAL if FIRST_MATERIAL in linked else ""

    # ---- values kept per printer + material (exposure and motion, the machine's own)
    def _machine_store(self) -> dict:
        store = getattr(self, "_machine_values", None)
        if store is None:
            import json as _json
            try:
                store = _json.loads(str(self._prefs().value("overrides_per_printer", "{}") or "{}"))
            except (TypeError, ValueError):
                store = {}
            self._machine_values = store if isinstance(store, dict) else {}
        return self._machine_values

    def _stash_machine(self):
        """Put the present printer + material's own changes aside (they are not the next printer's)."""
        if not self.printer_id:
            return
        own = {k: v for k, v in self.overrides.items() if per_printer_key(k)}
        store = self._machine_store()
        key = f"{self.printer_id}|{self.material_id or ''}"
        if own:
            store[key] = own
        else:
            store.pop(key, None)
        for k in own:
            self.overrides.pop(k, None)
        self._save_machine_store()

    def _unstash_machine(self):
        """Bring back the changes made before on this printer + material."""
        for k in [k for k in self.overrides if per_printer_key(k)]:
            self.overrides.pop(k, None)
        self.overrides.update(self._machine_store().get(f"{self.printer_id}|{self.material_id or ''}", {}))

    def _stash_printer(self):
        """The same for what belongs to the printer with any resin (PRINTER_KEYS): called when the printer changes."""
        if not self.printer_id:
            return
        own = {k: self.overrides.pop(k) for k in PRINTER_KEYS if k in self.overrides}
        store, key = self._machine_store(), f"{self.printer_id}|*"
        if own:
            store[key] = own
        else:
            store.pop(key, None)
        self._save_machine_store()

    def _unstash_printer(self):
        for k in PRINTER_KEYS:
            self.overrides.pop(k, None)
        self.overrides.update(self._machine_store().get(f"{self.printer_id}|*", {}))

    def _save_machine_store(self):
        import json as _json
        try:
            self._prefs().setValue("overrides_per_printer", _json.dumps(self._machine_store()))
        except Exception:
            pass

    def _drop_overrides_for(self, kind: str, pid: str | None):
        if not pid:
            return
        keys = profiles.load(kind).get(pid, {}).get("values", {}).keys()
        for k in keys:
            self.overrides.pop(k, None)

    def _on_printer(self, index):
        if self._building or index < 0:
            return
        pid = self.printer_combo.itemData(index)
        if not pid:
            return
        old_tech = self.technology
        self._stash_machine()                   # the old printer's own exposure / machine values stay its own
        self._stash_printer()
        self.printer_id = pid
        printer_now = profiles.load("printers").get(pid, {})
        self._prefs().setValue(f"last_printer_{printer_kind(printer_now)}", pid)
        if printer_kind(printer_now) != getattr(self, "kind", None):
            self.kind = printer_kind(printer_now)
            if getattr(self, "kind_buttons", None):
                self.kind_buttons[self.kind].setChecked(True)
            self._fill_printers()
        self._update_fav_buttons()
        self._drop_overrides_for("printers", pid)
        for k in PLATE_KEYS:              # a new printer starts on its first plate
            self.overrides.pop(k, None)
        first_plate = (profiles.plates(pid) or [None])[0]
        if first_plate:
            self.overrides.update({"plate_width": first_plate["width"], "plate_depth": first_plate["depth"]})
        # printers with their own validated resins start on one of them
        printer = profiles.load("printers")[pid]
        mats = profiles.for_technology("materials", profiles.technology_of(printer), profiles.process_of(printer))
        linked = [m for m, prof in mats.items() if pid in prof.get("printers", []) and not profiles.hidden_on(pid, prof, printer)]
        listed = [m for m, prof in mats.items() if (m in linked or not prof.get("printers_only"))
                  and not profiles.hidden_on(pid, prof, printer)]
        first = self._own_material(listed, linked)
        if first:
            self.material_id = first
        elif linked and self.material_id not in linked:
            # the same resin made for this printer when there is one, not just the first in the list
            name = profiles.display_name(mats[self.material_id]) if self.material_id in mats else None
            same = [m for m in linked if name and profiles.display_name(mats[m]) == name]
            self.material_id = (same or linked)[0]
        self._fill_dependent()                  # (may change the material to one the printer takes)
        self._unstash_machine()                 # what was changed on this printer before comes back
        self._unstash_printer()
        self.rebuild()
        if self.technology != old_tech:
            self.technologyChanged.emit(self.technology)
        self.changed.emit()

    def _on_material(self, index):
        if self._building or index < 0:
            return
        self._stash_machine()                   # the exposure set for the old resin stays with it
        self.material_id = self.material_combo.itemData(index)
        self._remember_material()
        self._drop_overrides_for("materials", self.material_id)
        self._unstash_machine()
        self.rebuild()
        self.changed.emit()

    def material_changed_keys(self) -> list:
        """Settings of the chosen resin that differ from its original profile (panel edits or saved changes)."""
        if not self.material_id:
            return []
        keys = profiles.profile_keys("materials", self.material_id)
        changed = sorted(k for k in keys if k in self.overrides)
        if profiles.is_modified("materials", self.material_id):
            changed.append("profile")
        return changed

    def ask_material_default(self):
        if not self.material_id:
            return
        name = self.material_combo.currentText().strip()
        if not self.material_changed_keys():
            QMessageBox.information(self, tr("material_default"), tr("material_default_none").format(name))
            return
        if QMessageBox.question(self, tr("material_default"), tr("material_default_q").format(name)) == QMessageBox.Yes:
            self.restore_material_default()

    def restore_material_default(self):
        """Put the chosen resin back on its original values."""
        if not self.material_id:
            return
        keys = profiles.profile_keys("materials", self.material_id)
        restored = profiles.restore_default("materials", self.material_id)
        for k in keys:
            self.overrides.pop(k, None)
        if restored:
            self._fill_dependent()
        self.rebuild()
        self._update_material_default()
        self.changed.emit()

    def _update_material_default(self):
        btn = getattr(self, "material_default_btn", None)
        if btn is not None:
            btn.setProperty("pending", bool(self.material_changed_keys()))
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _on_quality(self, index):
        if self._building or index < 0:
            return
        self.quality_id = self.quality_combo.itemData(index)
        self._drop_overrides_for("qualities", self.quality_id)
        self.rebuild()
        self.changed.emit()

    def open_library(self, kind: str):
        from .profile_manager import ProfileManager
        current = self.printer_id if kind == "printers" else self.material_id
        dlg = ProfileManager(kind, self.technology, current, self.window())
        dlg.exec()
        old_tech = self.technology
        if dlg.selected_id:
            if kind == "printers":
                self.printer_id = dlg.selected_id
                self._drop_overrides_for("printers", self.printer_id)
            else:
                self.material_id = dlg.selected_id
                self._remember_material()
                self._drop_overrides_for("materials", self.material_id)
        if not offered(self.printer_id):
            self.printer_id = default_printer()
        self.kind = printer_kind(profiles.load("printers")[self.printer_id])     # the library may pick another family
        if self.kind in self.kind_buttons:
            self.kind_buttons[self.kind].setChecked(True)
        self._fill_printers()
        self._fill_dependent()
        self.rebuild()
        if self.technology != old_tech:
            self.technologyChanged.emit(self.technology)
        self.changed.emit()

    def _save_profile(self, kind: str):
        name, ok = QInputDialog.getText(self, tr("save_printer" if kind == "printers" else "save_material"), tr("profile_name"))
        if not ok or not name.strip():
            return
        cfg = self.config()
        cats = {"printers": {"printer", "gcode", "speed", "retraction", "exposure"}, "materials": {"material"}}[kind]
        values = {s: cfg[s] for s, meta in SCHEMA_BY_KEY.items() if meta.category in cats}
        if kind == "materials":
            values.update({k: cfg[k] for k in ("exposure_time", "bottom_exposure_time")} if self.technology == "sla" else {})
        pid = profiles.save_user_profile(kind, name.strip(), values, self.technology)
        for k in values:
            self.overrides.pop(k, None)
        if kind == "printers":
            self.printer_id = pid
            self._fill_printers()
        else:
            self.material_id = pid
            self._remember_material()
            self._fill_dependent()
        self.rebuild()
        self.changed.emit()

    def _delete_profile(self):
        for kind, pid in (("printers", self.printer_id), ("materials", self.material_id)):
            if pid and pid.startswith("user_"):
                if QMessageBox.question(self, tr("delete_profile"), f"{tr('delete_profile')}: {pid}?") == QMessageBox.Yes:
                    profiles.delete_user_profile(kind, pid)
                    if kind == "printers":
                        self.printer_id = default_printer()
                        self._fill_printers()
                    else:
                        self.material_id = None
                    self._fill_dependent()
                    self.rebuild()
                    self.changed.emit()
                return

    SETTINGS_REV = 3        # 2: a hand-set support value no longer switches the model type to "plate"
                            # 3: the plate's model type back to Automatic (a saved "Crown / bridge" stuck, 2026-12-06)

    @staticmethod
    def migrate_overrides(overrides: dict, rev) -> dict:
        """Settings saved before rev 2 had their model type switched to "As the support settings" ("plate")
        by any hand edit of a support value - not chosen by the user, and it turned every part's own type
        rules off (a crown's no-supports-on-the-fitting-surface among them). Back to Automatic; the values
        set by hand stay and still win, key by key."""
        out = dict(overrides or {})
        try:
            old = int(rev or 0) < SettingsPanel.SETTINGS_REV
        except (TypeError, ValueError):
            old = True
        if old and out.get("sla_model_type") == "plate":
            out.pop("sla_model_type")
        try:
            before3 = int(rev or 0) < 3
        except (TypeError, ValueError):
            before3 = True
        if before3:
            # the lab, 2026-12-06: "Crown / bridge" had become the plate's type and stayed after every restart -
            # every model then got crown / bridge supports. Automatic (by file name) is the default.
            out.pop("sla_model_type", None)
        return out

    def state(self) -> dict:
        return {"printer": self.printer_id, "material": self.material_id, "quality": self.quality_id,
                "overrides": dict(self.overrides), "settings_rev": self.SETTINGS_REV}

    def load_state(self, state: dict):
        printers = profiles.load("printers")
        old_tech = self.technology
        wanted = state.get("printer") or ""
        replaced = current_printer(wanted, printers) != wanted
        same = (self.printer_id, self.material_id, self.quality_id) == \
            (wanted, state.get("material"), state.get("quality")) and not replaced
        shape_before = self._panel_shape() if same else None
        if offered(current_printer(wanted, printers), printers):
            self.printer_id = current_printer(wanted, printers)
        self.material_id = state.get("material")
        self.quality_id = state.get("quality")
        self.overrides = {k: v for k, v in self.migrate_overrides(state.get("overrides"), state.get("settings_rev")).items()
                          if k in SCHEMA_BY_KEY and not (replaced and k in PLATE_KEYS)}   # the estimate's plate went with it
        if same and getattr(self, "_rows", None) and self._panel_shape() == shape_before:
            # another plate of the same printer and material: only its values change - shown in the rows as they
            # are (a whole new panel took 1.5-5 s on each plate switch in the lab, Benny 17.12)
            self._refresh_values()
            self.changed.emit()
            return
        self._fill_printers()
        self._fill_dependent()
        self.rebuild()
        if self.technology != old_tech:
            self.technologyChanged.emit(self.technology)
        self.changed.emit()

    # the settings that change which rows the panel has (rebuild then)
    SHAPE_KEYS = ("technology", "sla_process", "sla_support_preset", "sla_model_type", "sla_format")

    def _panel_shape(self):
        cfg = self.config()
        return tuple(cfg.values.get(k) for k in self.SHAPE_KEYS)

    def _refresh_values(self):
        """Every row shows the value and the changed-mark it has now (no new panel)."""
        self._refresh_filament_panel()
        self._fill_plates()
        cfg = self.config()
        self._building = True
        try:
            for key, row in self._rows.built.items():
                row.set_value(cfg[key])
                modified = key in self.overrides
                row.reset_btn.setVisible(modified)
                row.label.setStyleSheet(f"color: {theme.TEXT}; font-weight: 600;" if modified else "")
        finally:
            self._building = False
        self._scope_memo = None
        self.show_scope()

    def config_for(self, state: dict | None) -> Config:
        """The settings a plate with ``state`` (as state() gives it: another plate's own printer, Benny 15.12)
        prints with, the panel left as it is."""
        if not state or (state.get("printer"), state.get("material"), state.get("quality"),
                         dict(state.get("overrides") or {})) == (self.printer_id, self.material_id, self.quality_id,
                                                                  self.overrides):
            return self.config()
        printer = state.get("printer") or ""
        p = profiles.load("printers").get(printer)
        if p is None:
            return self.config()
        ov = {k: v for k, v in dict(state.get("overrides") or {}).items() if k in SCHEMA_BY_KEY}
        cfg = profiles.build_config(printer, state.get("material"), state.get("quality")).update(ov)
        cfg.values["_raft_chosen"] = "sla_raft_type" in ov
        cfg.values["_user_keys"] = tuple(sorted(ov))
        if profiles.technology_of(p) == "sla":
            profiles.apply_layer_table(cfg, printer, state.get("material"), ov)
        return cfg

    # -------------------------------------------------------------- values
    def base_config(self) -> Config:
        return profiles.build_config(self.printer_id, self.material_id, self.quality_id)

    def config(self) -> Config:
        # built from the profile files on every call it read them ~6 times each (dragging a model asked for it
        # ~20 times per step): kept until the printer / material / quality, a setting or a profile file changes
        import json as _json
        key = (self.printer_id, self.material_id, self.quality_id, self.technology,
               _json.dumps(self.overrides, sort_keys=True, default=str), profiles.files_stamp())
        hit = getattr(self, "_cfg_cache", None)
        if hit is None or hit[0] != key:
            cfg = self.base_config().update(self.overrides)
            # a raft type chosen for the plate goes for every part; else the dental types get their own
            # (settings.TYPE_RAFT: Solid lite for gingiva, models and dies)
            cfg.values["_raft_chosen"] = "sla_raft_type" in self.overrides
            cfg.values["_user_keys"] = tuple(sorted(self.overrides))    # set by hand: win over a model type
            if self.technology == "sla":
                profiles.apply_layer_table(cfg, self.printer_id, self.material_id, self.overrides)
            hit = self._cfg_cache = (key, cfg)
        return hit[1].copy()

    def set_value(self, key: str, value):
        """Programmatic override (e.g. the overhang toggle in the viewport). Only that row is refreshed;
        the whole panel is rebuilt only when the change alters which settings exist (process, preset)."""
        self._programmatic = True     # not a user habit: don't teach the assistant
        try:
            self._on_changed(key, value)
        finally:
            self._programmatic = False
        if key.startswith("filament_"):
            self._refresh_filament_panel()
        if key not in self._rows or key in ("sla_process", "sla_support_preset", "sla_model_type", "technology"):
            self.rebuild()
            return
        row = self._rows.built.get(key)
        if row is None:                      # behind its tile: made with the value of then
            return
        row.set_value(self.config()[key])
        if self.scoped_key(key):
            self._scope_memo = None          # the row just showed the plate's value: show the model's again
            self.show_scope()

    def _set_linked(self, key, value):
        """Change a setting that follows another one (no assistant learning, the row is refreshed)."""
        if value == self.base_config()[key]:
            self.overrides.pop(key, None)
        else:
            self.overrides[key] = value
        row = self._rows.built.get(key)
        if row is not None:
            row.set_value(value)
            row.reset_btn.setVisible(key in self.overrides)

    def scoped_key(self, key) -> bool:
        """A support / raft setting a selected model can have as its own."""
        s = SCHEMA_BY_KEY.get(key)
        return (self.technology == "sla" and s is not None and s.category in ("support", "raft")
                and key not in self.PLATE_ONLY)

    def scope_group(self) -> list:
        try:
            return [o for o in (self.scope() if self.scope else []) if getattr(o, "role", None) != "cutter"]
        except Exception:
            return []

    def _shown(self, key, cfg, view, group) -> tuple:
        """The value a support / raft row shows, and whether it was set by hand: the first selected model's, or
        the plate's with nothing selected (``view`` is the settings that model prints with)."""
        if not group:
            return cfg[key], key in self.overrides
        own = key in group[0].settings
        if key == "sla_model_type":
            # the model's own choice ("Automatic" unless one was set), not the type Automatic found from its
            # file name: a crown selected showed "Crown / bridge" as if it had become the setting, and an
            # Apply then gave every selected model crown / bridge supports (the lab, 2026-12-06)
            return group[0].settings.get(key, cfg[key]), own
        return view[key], own

    def _make_row(self, s, sec) -> SettingRow:
        """The row of setting ``s`` in its section, with the value it has now."""
        cfg = self.config()
        value, own = cfg[s.key], s.key in self.overrides
        if self.scoped_key(s.key):
            group = self.scope_group()
            value, own = self._shown(s.key, cfg, group[0].config(cfg) if group else cfg, group)
        row = SettingRow(s, value, own, cfg, staged=True)
        row.changed.connect(self._on_changed)
        row.applied.connect(self.settingApplied.emit)
        row.reset.connect(self._on_reset)
        sec.add_row(row)
        return row

    def show_scope(self):
        """The support / raft rows show the first selected model's values (its own ones marked), or the
        plate's with nothing selected; a note on top says which."""
        group = self.scope_group() if self.technology == "sla" else []
        rows = getattr(self, "_rows", None) or SettingRows()
        cfg = self.config()
        # only when the selection, its own values, the plate or the rows changed: ~25 ms on a full panel, and
        # it would drop a value being typed in a row whenever the plate is refreshed
        memo = (id(rows), tuple(o.uid for o in group), repr(sorted(group[0].settings.items())) if group else "",
                getattr(self, "_cfg_cache", (None,))[0])
        last = getattr(self, "_scope_memo", None)
        if memo == last:
            return
        same_selection = last is not None and last[0] == memo[0] and last[1] == memo[1]
        self._scope_memo = memo
        view = group[0].config(cfg) if group else cfg
        for key, row in rows.built.items():
            if not self.scoped_key(key):
                continue
            shown, own = self._shown(key, cfg, view, group)
            if not (same_selection and getattr(row, "_has_pending", False)):
                row.set_value(shown)                 # a value typed in another row (not applied yet) stays
            row.reset_btn.setVisible(own)
            row.label.setStyleSheet(f"color: {theme.TEXT}; font-weight: 600;" if own else "")
        b = self._scope_banner
        if b is not None:
            try:
                b.setVisible(bool(group))
                if group:
                    b.setText(tr("scope_selected").format(len(group)))
            except RuntimeError:             # the panel was rebuilt
                self._scope_banner = None

    def _on_changed(self, key, value):
        if self._building:
            return
        if self.scoped_key(key) and not getattr(self, "_programmatic", False) and self.scope_group():
            # models selected: their supports / raft only - the plate (every other model) keeps its values
            self.scopeEdited.emit(key, value)
            QTimer.singleShot(0, self.show_scope)
            return
        # an internal infill needs a hollow model: picking one turns hollowing on, turning hollowing off drops it
        if key == "hollow_infill" and value != "none" and not self.config()["hollow_enable"]:
            self._set_linked("hollow_enable", True)
        elif key == "hollow_enable" and not value and self.config()["hollow_infill"] != "none":
            self._set_linked("hollow_infill", "none")
        # dropped only when the plate gives that value anyway without it - compared with the plate's settings
        # less this key, not with the bare profile: a value set by hand equal to the profile's default (no
        # supports on the fitting surface turned off) was dropped and the plate's model type put its own back
        rest = {k: v for k, v in self.overrides.items() if k != key}
        base = profiles.build_config(self.printer_id, self.material_id, self.quality_id, rest)[key]
        if value == base or (isinstance(base, float) and abs(float(value) - base) < 1e-9):
            self.overrides.pop(key, None)
        else:
            self.overrides[key] = value
        # a pick by hand is told either way: Solid lite picked where the printer's default is Solid lite too
        # was not remembered as the last raft, and New project brought back the Solid picked before it
        if not getattr(self, "_programmatic", False):
            self.valueEdited.emit(key, value)
        if key == "sla_process":
            QTimer.singleShot(0, self.rebuild)       # the process decides which settings apply
        if key == "sla_head_style":
            # the head tilt goes with the style: upright never leans, adaptive needs a tilt to lean at all
            if value == "upright" and self.config()["sla_head_tilt"]:
                self._set_linked("sla_head_tilt", 0.0)
            elif value == "adaptive" and not self.config()["sla_head_tilt"]:
                self._set_linked("sla_head_tilt", 45.0)
        if key == "sla_support_preset":
            # the preset supplies tip/pillar/spacing: drop manual values and refresh the editors
            for k in SUPPORT_PRESETS["medium"]:
                self.overrides.pop(k, None)
            QTimer.singleShot(0, self.rebuild)
        elif key in SUPPORT_PRESETS["medium"] and self.config()["sla_support_preset"] != "custom":
            self.overrides["sla_support_preset"] = "custom"
            QTimer.singleShot(0, self.rebuild)
        if key == "sla_model_type":
            # the model type supplies its supports: drop manual values and refresh the editors
            for k in MODEL_TYPE_KEYS:
                self.overrides.pop(k, None)
            QTimer.singleShot(0, self.rebuild)
        # a value set by hand wins over the model types key by key (settings.Config.update): the plate's type
        # is no longer switched to "As the support settings", which dropped every type's other values
        row = self._rows.built.get(key)
        if row is not None:
            modified = key in self.overrides
            row.reset_btn.setVisible(modified)
            row.label.setStyleSheet(f"color: {theme.TEXT}; font-weight: 600;" if modified else "")
        self.changed.emit()

    def _on_reset(self, key):
        if self.scoped_key(key) and self.scope_group():
            self.scopeReset.emit(key)
            self.show_scope()
            return
        self.overrides.pop(key, None)
        if key in ("sla_head_style", "sla_head_tilt"):        # the two go together: back to the default pair
            self.overrides.pop("sla_head_style", None)
            self.overrides.pop("sla_head_tilt", None)
        self.rebuild()
        self.changed.emit()

    # ------------------------------------------------- section in a large window
    def _section_menu(self, cat, global_pos):
        """Right-click on a section header: open it in a large window, or open / close all sections."""
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.addAction(theme.icon("fit"), tr("section_open"), lambda: self.open_section_window(cat))
        menu.exec(global_pos)

    def _expand_all(self, on: bool):
        for sec in self._sections.values():
            sec.toggle.setChecked(on)

    def open_section_window(self, cat):
        """All settings of one section (advanced ones too) in a window 80% of the screen."""
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QGridLayout, QScrollArea
        dlg = QDialog(self.window())
        dlg.setWindowTitle(category_label(cat))
        screen = (self.window().screen() or self.screen()).availableGeometry()
        dlg.resize(int(screen.width() * 0.8), int(screen.height() * 0.8))
        dlg.move(screen.x() + int(screen.width() * 0.1), screen.y() + int(screen.height() * 0.1))
        outer = QVBoxLayout(dlg)
        head = QHBoxLayout()
        title = QLabel(category_label(cat))
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        icon = QLabel()
        icon.setPixmap(theme.icon(cat[3], theme.ACCENT, 22).pixmap(22, 22))
        head.addWidget(icon)
        head.addWidget(title, 1)
        search = QLineEdit()
        search.setPlaceholderText(tr("search"))
        search.setFixedWidth(260)
        head.addWidget(search)
        outer.addLayout(head)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll, 1)

        def fill():
            cfg = self.config()
            items = [x for x in visible_settings(cat[0], self.technology, True) if x.key != "technology"]
            if self.technology == "sla":
                items = [x for x in items if applies_to_process(x, cfg["sla_process"])
                         and applies_to_format(x, cfg["sla_format"])]
            text = search.text().strip().lower()
            if text:
                items = [x for x in items if text in label(x).lower() or text in x.key or text in x.en.lower()]
            if cat[0] == "raft":                             # only what the chosen raft type uses
                from ..settings import raft_key_applies
                group_ = self.scope_group()
                view_ = group_[0].config(cfg) if group_ else cfg
                items = [x for x in items if raft_key_applies(x.key, view_)]
            box = QWidget()
            grid = QGridLayout(box)
            grid.setContentsMargins(8, 8, 8, 8)
            grid.setHorizontalSpacing(28)
            grid.setVerticalSpacing(8)
            cols = 2 if dlg.width() > 1100 else 1
            per_col = (len(items) + cols - 1) // cols
            # models selected: their supports / raft values (the edits go to them, as in the side panel)
            group = self.scope_group()
            view = group[0].config(cfg) if group else cfg
            for k, setting in enumerate(items):
                scoped = bool(group) and self.scoped_key(setting.key)
                row = SettingRow(setting, (view if scoped else cfg)[setting.key],
                                 (setting.key in group[0].settings) if scoped else setting.key in self.overrides,
                                 view if scoped else cfg, staged=True)
                row.setToolTip(tip(setting))
                row.changed.connect(changed)
                row.applied.connect(self.settingApplied.emit)
                row.reset.connect(reset)
                grid.addWidget(row, k % per_col if per_col else 0, k // per_col if per_col else 0)
            grid.setRowStretch(per_col + 1, 1)
            scroll.setWidget(box)

        def changed(key, value):
            self._on_changed(key, value)
            if key in ("sla_process", "sla_support_preset", "sla_model_type", "sla_raft_type", "sla_raft_join"):
                QTimer.singleShot(0, fill)

        def reset(key):
            if self.scoped_key(key) and self.scope_group():
                self.scopeReset.emit(key)            # the selected models' own value, as in the side panel
            else:
                self.overrides.pop(key, None)
                self.changed.emit()
            fill()

        search.textChanged.connect(lambda _t: fill())
        fill()
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText(tr("close"))
        buttons.rejected.connect(dlg.reject)
        outer.addWidget(buttons)
        dlg.finished.connect(lambda _r: self.rebuild())      # the side panel shows the new values
        dlg.exec()

    def reset_all(self):
        self.overrides.clear()
        self.rebuild()
        self.changed.emit()

    def _on_advanced(self, v):
        self.show_advanced = v
        self.rebuild()

    def set_simple(self, on: bool, user: bool = False):
        """Simple: the panel shows only the supports and the raft (open, their day-to-day settings);
        Full: every section as before. Nothing is reset or lost either way."""
        on = bool(on)
        (self.simple_btn if on else self.full_btn).setChecked(True)
        if on == self.simple and not user:
            return
        self.simple = on
        self.advanced.setVisible(not on)
        self.rebuild()
        self.simpleChanged.emit(on)

    def _on_search(self, text):
        self.filter_text = text.strip().lower()
        self.rebuild()

    def rebuild(self):
        """(Re)create the settings sections for the current technology."""
        self._refresh_filament_panel()
        old = self.scroll.widget()
        if old is not None:
            for cat, sec in getattr(self, "_sections", {}).items():
                self._expanded[cat] = sec.toggle.isChecked()
        self._fill_plates()
        self._building = True
        cfg = self.config()
        tech = self.technology
        container = QWidget()
        v = QVBoxLayout(container)
        v.setContentsMargins(0, 0, 4, 0)
        v.setSpacing(10)
        # the sections as a grid of tiles (no scrolling) - unless their settings show in the panel
        # (a search's matches, Simple), when they stay cards one under another
        tiles = not (bool(self.filter_text) or (getattr(self, "simple", False) and not self.filter_text))
        grid = None
        if tiles:
            from PySide6.QtWidgets import QGridLayout
            grid_box = QWidget()
            grid = QGridLayout(grid_box)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(6)
            for c in range(TILE_COLUMNS):
                grid.setColumnStretch(c, 1)
            v.addWidget(grid_box)
        self._rows = SettingRows()
        self._sections = {}
        simple = getattr(self, "simple", False) and not self.filter_text
        for cat in CATEGORIES:
            if simple and cat[0] not in SIMPLE_KEYS:
                continue
            items = visible_settings(cat[0], tech, self.show_advanced or bool(self.filter_text) or simple)
            if simple:
                items = [s for s in items if s.key in SIMPLE_KEYS[cat[0]]]
            items = [s for s in items if s.key != "technology"]
            if tech == "sla":
                items = [s for s in items if applies_to_process(s, cfg["sla_process"])
                         and applies_to_format(s, cfg["sla_format"])]
            if self.filter_text:
                items = [s for s in items if self.filter_text in label(s).lower() or self.filter_text in s.key
                         or self.filter_text in s.en.lower()]
            if not items:
                continue
            expanded = bool(self.filter_text) or simple   # search results / Simple show in the panel
            sec = Section(category_label(cat), cat[3], expanded)
            sec.header.setContextMenuPolicy(Qt.CustomContextMenu)
            sec.header.customContextMenuRequested.connect(
                lambda pos, c=cat, h=sec.header: self._section_menu(c, h.mapToGlobal(pos)))
            sec.openRequested.connect(lambda c=cat: self.open_section_window(c))
            for s in items:
                self._rows.add(s.key, lambda s=s, sec=sec: self._make_row(s, sec))
                if expanded:                 # behind a tile no row is seen: made only if one is asked for
                    self._rows[s.key]
            if grid is not None:
                sec.as_tile(category_label(cat))
                k = len(self._sections)
                grid.addWidget(sec, k // TILE_COLUMNS, k % TILE_COLUMNS)
            else:
                v.addWidget(sec)
            self._sections[cat[0]] = sec
        if grid is not None:                 # tiles the window adds (the "Flip gingiva" switch), after the sections
            k = len(self._sections)
            for make in getattr(self, "extra_tiles", []):
                w = make(tech)
                if w is not None:
                    grid.addWidget(w, k // TILE_COLUMNS, k % TILE_COLUMNS)
                    k += 1
        v.addStretch(1)
        banner = QLabel()
        banner.setObjectName("ScopeBanner")
        banner.setWordWrap(True)
        banner.setStyleSheet(f"background: {theme.ACCENT}; color: {theme.ON_ACCENT}; border-radius: 6px; padding: 6px 8px;"
                             " font-weight: 600;")
        banner.setVisible(False)
        v.insertWidget(0, banner)
        self._scope_banner = banner
        theme.replace_scroll_widget(self.scroll, container)
        self._building = False
        self._scope_memo = None              # new rows: show the selection's values on them
        self.show_scope()
