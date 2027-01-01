"""What opens in GrabCAD Print, and which shade to pick there for each part (it does not take it from the file)."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

from .. import dental_shades as ds
from . import theme
from .i18n import is_rtl, tr

ROWS_SHOWN = 420                # px of the list before it scrolls


class GrabcadDialog(QDialog):
    """``models`` = [(name, [(shade, kind)])]; ``left_out`` = names of models with something that is not in the
    file (cuts, texts, drain holes). ``pick_shades()`` opens the shades window and returns the new ``models``.
    ``printers`` = the J5s GrabCAD Print knows [{"id", "name"}], ``want`` the one to start on, ``open_on`` the one it
    stands on when it is already open (then only a person can change it there), None = it is closed."""

    def __init__(self, models: list, dental: bool, left_out: list = (), pick_shades=None, parent=None,
                 printers: list = (), want: str = "", open_on: str | None = None):
        super().__init__(parent)
        self.setWindowTitle(tr("gc_title"))
        self.setMinimumWidth(620)
        self.dental, self._pick = dental, pick_shades
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)
        self.head = QLabel()
        lay.addWidget(self.head)
        self.printers = QComboBox()
        for p in printers:
            self.printers.addItem(p["name"], p["id"])
        self.printers.setCurrentIndex(self.printers.findData(want))      # -1: not known, nothing is claimed
        if printers:
            line = QHBoxLayout()
            line.addWidget(QLabel(tr("gc_printer")))
            line.addWidget(self.printers, 1)
            lay.addLayout(line)
        self.open_note = QLabel()
        self.open_note.setWordWrap(True)
        self.open_note.setStyleSheet(f"color: {theme.WARNING};")
        lay.addWidget(self.open_note)

        def differs():
            self.open_note.setText(tr("gc_open_on_other").format(self.printers.currentText()))
            self.open_note.setVisible(open_on is not None and bool(self.printer()) and self.printer() != open_on)
        self.printers.currentIndexChanged.connect(differs)
        differs()
        if dental:
            note = QLabel(tr("gc_shade_note"))
            note.setObjectName("Faint")
            note.setWordWrap(True)
            lay.addWidget(note)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lay.addWidget(self.scroll, 1)
        if left_out:
            warn = QLabel(tr("gc_left_out").format(", ".join(left_out)))
            warn.setWordWrap(True)
            warn.setStyleSheet(f"color: {theme.WARNING};")
            lay.addWidget(warn)
        foot = QLabel(tr("gc_note"))
        foot.setWordWrap(True)
        lay.addWidget(foot)
        row = QHBoxLayout()
        if dental and pick_shades is not None:
            shades = QPushButton(theme.icon("drop", theme.TEXT, 16), " " + tr("shade_menu"))
            shades.clicked.connect(self._shades)
            row.addWidget(shades)
        row.addStretch(1)
        cancel = QPushButton(tr("cancel"))
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        self.open_btn = QPushButton(theme.icon("cube", theme.ON_ACCENT, 18), " " + tr("gc_open"))
        self.open_btn.setObjectName("Primary")
        self.open_btn.setMinimumHeight(38)
        self.open_btn.setDefault(True)
        self.open_btn.clicked.connect(self.accept)
        row.addWidget(self.open_btn)
        lay.addLayout(row)
        self.set_models(models)

    def printer(self) -> str:
        """The id of the printer chosen, "" = none (GrabCAD Print then starts on the one it had last)."""
        return str(self.printers.currentData() or "")

    def _shades(self):
        self.set_models(self._pick())

    @staticmethod
    def shade_text(shade: str) -> tuple[str, bool]:
        """What to show for a part's shade, and whether it can be picked in GrabCAD Print as it is."""
        if not shade:
            return tr("gc_no_shade"), False
        if not ds.in_grabcad(shade):
            return tr("gc_not_there").format(shade), False
        return shade, True

    def set_models(self, models: list):
        head = tr("gc_head_one") if len(models) == 1 else tr("gc_head").format(len(models))
        self.head.setText(f"<b style='font-size:17px'>{head}</b>")
        box = QWidget()
        col = QVBoxLayout(box)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(10)
        for name, parts in models:
            card = QFrame()
            card.setObjectName("Card")
            grid = QGridLayout(card)
            grid.setContentsMargins(14, 10, 14, 10)
            grid.setHorizontalSpacing(14)
            grid.setVerticalSpacing(8)
            title = QLabel(f"\u200f\u2066{name}\u2069" if is_rtl() else name)    # a Latin name at the row's start
            title.setTextFormat(Qt.PlainText)
            title.setStyleSheet("font-weight: bold;")
            title.setWordWrap(True)
            grid.addWidget(title, 0, 0, 1, 4)
            for r, (shade, kind) in enumerate(parts if self.dental else [], 1):
                text, known = self.shade_text(shade)
                rgb = ds.display_rgb(shade)
                chip = QLabel()
                chip.setFixedSize(26, 26)
                fill = "transparent" if rgb is None else "rgb({},{},{})".format(*(round(c * 255) for c in rgb))
                chip.setStyleSheet(f"background: {fill}; border: 1px solid #888; border-radius: 6px;")
                grid.addWidget(chip, r, 0)
                grid.addWidget(QLabel(tr({"gingiva": "gc_base", "tooth": "gc_teeth"}.get(kind, "gc_part"))), r, 1)
                val = QLabel(text)
                val.setStyleSheet("font-weight: bold;" + ("" if known else f" color: {theme.WARNING};"))
                grid.addWidget(val, r, 2)
            grid.setColumnStretch(3, 1)
            col.addWidget(card)
        col.addStretch(1)
        self.scroll.setWidget(box)
        self.scroll.setMinimumHeight(min(ROWS_SHOWN, box.sizeHint().height() + 4))
