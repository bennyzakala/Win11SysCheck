"""How did it come out? (proposal 1, stage 2): the plates that ended and still wait for a word, each case with
Good / Failed - one click for a whole plate that came out well. Written in the print log, as the marks of the
history window are; nothing is sent to a printer."""
from __future__ import annotations

import datetime as _dt

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QMenu, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from .. import history
from . import theme
from .history_dialog import _hm, _iso, folder_of, kind_text, mark_failed, tell_zoe
from .i18n import is_rtl, tr

DAYS = 7                # older plates no longer wait here (they can still be marked in the history)
REASONS = ("res_r_support", "res_r_plate", "res_r_bent", "res_r_missing", "res_r_stopped")


def to_print_again(jobs) -> list:
    """The failed cases nobody put on a plate again yet."""
    return [j for j in jobs if j.get("result") == "failed" and not j.get("again")]


def waiting(jobs, now: _dt.datetime | None = None, failed: bool = False) -> list:
    """[[jobs of a plate]] - ended, sent in the last DAYS days, with a case not marked yet; the last ended first.
    ``failed``: with the plates that have a failed case not printed again too."""
    since = ((now or _dt.datetime.now()) - _dt.timedelta(days=DAYS)).isoformat()
    plates: dict = {}
    for j in jobs:
        if j.get("end_how") and j.get("at", "") >= since:
            plates.setdefault(j.get("plate"), []).append(j)
    out = [v for v in plates.values() if any(not j.get("result") for j in v)]
    if failed:
        out += [v for v in plates.values() if v not in out and to_print_again(v)]
    return sorted(out, key=lambda v: v[0].get("ended") or v[0].get("at", ""), reverse=True)


def _when(iso: str) -> str:
    try:
        t = _dt.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    return t.strftime("%H:%M" if t.date() == _dt.date.today() else "%d.%m %H:%M")


def _line(html: str) -> str:
    """A line that starts with a Latin name still begins on the window's own side."""
    return f'<div dir="{"rtl" if is_rtl() else "ltr"}">{html}</div>'


class ResultsDialog(QDialog):
    def __init__(self, store, parent=None, jobs: list | None = None, on_change=None):
        super().__init__(parent)
        self.store, self.on_change = store, on_change
        self.setWindowTitle(tr("res_title"))
        self.resize(760, 640)
        lay = QVBoxLayout(self)
        head = QLabel(tr("res_intro"))
        head.setObjectName("Faint")
        head.setWordWrap(True)
        lay.addWidget(head)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.NoFrame)
        lay.addWidget(self.area, 1)
        row = QHBoxLayout()
        self.count = QLabel("")
        self.count.setObjectName("Faint")
        row.addWidget(self.count, 1)
        self.again_btn = QPushButton("")
        self.again_btn.setObjectName("Primary")
        self.again_btn.setToolTip(tr("again_tip"))
        self.again_btn.clicked.connect(self._again)
        row.addWidget(self.again_btn)
        close = QPushButton(tr("close"))
        close.clicked.connect(self.accept)
        row.addWidget(close)
        lay.addLayout(row)
        self.jobs = list(jobs) if jobs is not None else history.read_all(folder_of(store))
        self.plates = waiting(self.jobs, failed=True)          # they stay in view after a mark, until the window closes
        self._fill()

    def _fill(self):
        at = self.area.verticalScrollBar().value()
        body = QWidget()
        v = QVBoxLayout(body)
        v.setSpacing(10)
        for plate in self.plates:
            v.addWidget(self._card(plate))
        if not self.plates:
            none = QLabel(tr("res_none"))
            none.setAlignment(Qt.AlignCenter)
            v.addWidget(none)
        v.addStretch(1)
        old = self.area.takeWidget()              # setWidget would delete it at once, with the button being clicked
        if old is not None:
            old.hide()
            old.deleteLater()
        self.area.setWidget(body)
        self.area.verticalScrollBar().setValue(at)
        self.count.setText(tr("res_count").format(sum(any(not j.get("result") for j in p) for p in self.plates)))
        n = len(self._failed()) if hasattr(self.parent(), "reprint") else 0
        self.again_btn.setText(tr("again_btn").format(n))
        self.again_btn.setVisible(n > 0)

    def _failed(self) -> list:
        return [j for p in self.plates for j in to_print_again(p)]

    def _again(self) -> None:
        """The failed cases go to a plate in the main window; the window closes to show it. Nothing is sent."""
        jobs = [dict(j, only=j["failed_models"]) if j.get("failed_models") else j for j in self._failed()]
        self.accept()
        self.parent().reprint_told(jobs)

    def _card(self, plate: list) -> QFrame:
        j = plate[0]
        box = QFrame()
        box.setObjectName("Card")
        g = QGridLayout(box)
        g.setColumnStretch(0, 1)
        name = QLabel(_line(f"<b>{_iso(j.get('printer', ''))}</b>  ·  {_iso(j.get('material', ''))}"))
        g.addWidget(name, 0, 0)
        how = j.get("end_how")
        bits = [tr("res_sent").format(_when(j.get("at", "")))]
        if j.get("ended"):
            bits.append(tr("res_ended").format(_when(j["ended"])))
        if j.get("real_min"):
            bits.append(tr("res_took").format(_iso(_hm(j["real_min"])))
                        + (" " + tr("res_est").format(_iso(_hm(j["est_min"]))) if j.get("est_min") else ""))
        sub = QLabel("  ·  ".join(bits))
        sub.setObjectName("Faint")
        sub.setWordWrap(True)
        g.addWidget(sub, 1, 0)
        if how in ("short", "failed", "unseen"):
            note = QLabel(("⚠ " if how != "unseen" else "") + tr("res_how_" + how))
            note.setWordWrap(True)
            if how != "unseen":
                note.setStyleSheet(f"color: {theme.WARNING}; font-weight: 600;")
            else:
                note.setObjectName("Faint")
            g.addWidget(note, 2, 0, 1, 2)
        open_ = [x for x in plate if not x.get("result")]
        if len(plate) > 1 and open_:
            all_ok = QPushButton("✓✓  " + tr("res_all_ok" if len(open_) == len(plate) else "res_rest_ok"))
            all_ok.clicked.connect(lambda: self._mark(open_, "ok"))
            g.addWidget(all_ok, 0, 1, 2, 1)
        elif all(x.get("result") == "failed" and not x.get("failed_models") for x in plate) and to_print_again(plate) \
                and j.get("via") in ("network", "formlabs") and hasattr(self.parent(), "print_exactly"):
            exact = QPushButton(tr("exact_title") + "…")         # the whole plate failed: the same file once more
            exact.setToolTip(tr("exact_tip"))
            exact.clicked.connect(lambda: self.parent().print_exactly(j) and self.accept())
            g.addWidget(exact, 0, 1, 2, 1)
        for i, x in enumerate(plate):
            g.addWidget(self._case(x), 3 + i, 0, 1, 2)
        return box

    def _case(self, j: dict) -> QWidget:
        w = QWidget()
        w.setObjectName("CaseRow")
        w.setStyleSheet("#CaseRow { background: transparent; }")
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 2, 0, 2)
        text = QLabel(_line(f"<b>{_iso(j.get('case') or j.get('file', ''))}</b> &nbsp; {kind_text(j)}"))
        h.addWidget(text, 1)
        r = j.get("result")
        said = [_iso(", ".join(j["failed_parts"]))] if r == "failed" and j.get("failed_parts") else []
        said += [j["note"]] if r == "failed" and j.get("note") else []
        if j.get("again"):
            said.append(tr("again_when").format(_when(j["again"])))
        if said:
            n = QLabel("  ·  ".join(said))
            n.setObjectName("Faint")
            h.addWidget(n)
        ok, bad = QPushButton("✓  " + tr("hist_ok")), QPushButton("✗  " + tr("hist_failed"))
        for b, on, colour in ((ok, r == "ok", theme.SUCCESS), (bad, r == "failed", theme.DANGER)):
            b.setMinimumWidth(96)
            b.setCursor(Qt.PointingHandCursor)
            if on:
                b.setStyleSheet(f"background: {colour}; color: #ffffff; font-weight: 700;")
            h.addWidget(b)
        ok.clicked.connect(lambda: self._mark([j], "ok"))
        bad.clicked.connect(lambda: self._why(j, bad))
        return w

    def _why(self, j: dict, button) -> None:
        """What happened: the usual reasons in one click, or in words; first which model, in a case of several."""
        m = QMenu(self)

        def reasons(menu, which):
            for key in REASONS:
                menu.addAction(tr(key), lambda k=key: self._bad(j, which, tr(k)))
            menu.addSeparator()
            menu.addAction(tr("res_r_other") + "…", lambda: self._ask(j, which))
        parts = j.get("parts") or []
        if len(parts) > 1:
            reasons(m.addMenu(tr("hist_whole_case")), None)
            m.addSeparator()
            for k, name in enumerate(parts):
                reasons(m.addMenu(name), k)
        else:
            reasons(m, None)
        m.exec(button.mapToGlobal(button.rect().bottomLeft()))

    def _bad(self, j: dict, which: int | None, note: str) -> None:
        mark_failed(self.store, j, which, note)
        self._fill()
        if self.on_change is not None:
            self.on_change()

    def _ask(self, j: dict, which: int | None = None) -> None:
        note, ok = QInputDialog.getText(self, tr("hist_mark_failed"), tr("hist_note_q"))
        if ok:
            self._bad(j, which, note.strip())

    def _mark(self, jobs: list, result: str, note: str = "") -> None:
        history.mark(folder_of(self.store), [j["id"] for j in jobs], result, note)
        for j in jobs:
            j.update(result=result, note=note, failed_models=[], failed_parts=[])
        tell_zoe(self.store, jobs, result, note)
        self._fill()
        if self.on_change is not None:
            self.on_change()
