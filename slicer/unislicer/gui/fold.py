"""A card that folds into a floating button in its own place (Benny 14.12): the printer / resin / quality card and
the Transform card. Folded, the card is hidden and a round coloured button with the card's short summary stands
where it was; a click opens the card there again. Each card's state is kept between runs."""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics
from PySide6.QtWidgets import QGraphicsDropShadowEffect, QPushButton, QToolButton

from . import theme
from .i18n import tr

PILL_STYLE = ("QPushButton#FoldPill {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {a}, "
              "stop:0.5 #9a5cff, stop:1 {b}); color: white; border: none; border-radius: 22px; padding: 0 16px; "
              "font-weight: 600; min-height: 44px; }}"
              "QPushButton#FoldPill:hover {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #6fe4ff, "
              "stop:0.5 #b07cff, stop:1 {b}); }}")
# a theme with a "PILL" (three colours) of its own: those instead of the cyan-violet
PILL_OWN = ("QPushButton#FoldPill {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {0}, stop:0.5 {1}, "
            "stop:1 {2}); color: white; border: 1px solid {0}; border-radius: 22px; padding: 0 16px; "
            "font-weight: 600; min-height: 44px; }}"
            "QPushButton#FoldPill:hover {{ background: {1}; }}")
PICTURE = 34                   # px: the printer's picture on the button
PILL_MAX = 270                 # px of text on the button (longer names end in "…")


class Fold:
    """``card`` (in ``layout``) folds into a button; ``header`` is the layout the "fold" button goes into
    (at ``header_index``, at its end when None); ``summary`` gives the button's text."""

    def __init__(self, card, layout, header, icon: str, summary: Callable[[], str], key: str, store,
                 header_index: int | None = None, picture: Callable | None = None, compact: bool = False,
                 folded_default: bool = False, fold_icon: str = "chevron_up"):
        self.card, self.layout, self.summary, self.key, self.store = card, layout, summary, key, store
        self.compact = compact          # a small round button with the icon only (the layer mask, Benny 15.12)
        self.picture = picture          # the button's picture instead of the icon (the printer's own picture)
        parent = card.parentWidget()
        self.pill = QPushButton(theme.icon(icon, "#ffffff", 18), "", parent)
        self.pill.setObjectName("FoldPill")
        own = theme.THEMES.get(theme.CURRENT, {}).get("PILL")
        self.pill.setStyleSheet(PILL_OWN.format(*own) if own else
                                PILL_STYLE.format(a=getattr(theme, "GLOW", "#3fd7ff"), b=theme.ACCENT))
        self.pill.setCursor(Qt.PointingHandCursor)
        self.pill.setToolTip(tr("fold_open_tip"))
        shadow = QGraphicsDropShadowEffect(self.pill)
        shadow.setBlurRadius(18)
        shadow.setOffset(0, 3)
        shadow.setColor(QColor(0, 0, 0, 150))
        self.pill.setGraphicsEffect(shadow)
        self.pill.clicked.connect(self.unfold)
        if compact:
            self.pill.setFixedSize(44, 44)
            self.pill.setIconSize(QSize(22, 22))
            self.pill.setStyleSheet(self.pill.styleSheet() + " QPushButton#FoldPill { padding: 0; min-height: 44px; "
                                    "max-height: 44px; min-width: 44px; max-width: 44px; border-radius: 22px; }")
        self.pill.hide()
        layout.insertWidget(layout.indexOf(card), self.pill, 0, Qt.AlignLeading)
        self.button = QToolButton()
        self.button.setObjectName("FoldButton")
        self.button.setIcon(theme.icon(fold_icon, theme.TEXT_DIM, 16))
        self.button.setIconSize(QSize(16, 16))
        self.button.setToolTip(tr("fold_tip"))
        self.button.setCursor(Qt.PointingHandCursor)
        self.button.clicked.connect(self.fold)
        if header_index is None:
            header.addWidget(self.button)
        else:
            header.insertWidget(header_index, self.button)
        if str(store.value(key, "true" if folded_default else "false")) == "true":
            self.fold(save=False)

    folded = False

    def refresh(self, *_):
        """The button's text: the card's summary, shortened to fit (and the picture, when the card has one)."""
        if self.compact:
            self.pill.setText("")
            self.pill.setToolTip((self.summary() or "") + "\n" + tr("fold_open_tip"))
            return
        pic = self.picture() if self.picture else None
        if pic is not None and not pic.isNull():
            self.pill.setIcon(pic)
            self.pill.setIconSize(QSize(PICTURE, PICTURE))
        text = self.summary() or ""
        font = self.pill.font()
        font.setBold(True)
        short = QFontMetrics(font).elidedText(text, Qt.ElideRight, PILL_MAX)
        # printer and resin names are Latin: kept left-to-right also in a Hebrew window (the "…" at their end)
        self.pill.setText("  \u2066" + short + "\u2069" if short.isascii() or short[:1].isascii() else "  " + short)
        self.pill.setToolTip(text + "\n" + tr("fold_open_tip") if text else tr("fold_open_tip"))

    def fold(self, _=False, save: bool = True):
        self.refresh()
        self.card.hide()
        self.pill.show()
        self.folded = True
        if save:
            self.store.setValue(self.key, "true")

    def unfold(self, _=False, save: bool = True):
        self.pill.hide()
        self.card.show()
        self.folded = False
        if save:
            self.store.setValue(self.key, "false")
