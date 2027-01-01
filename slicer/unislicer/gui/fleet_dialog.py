"""The printers dashboard: every printer of the lab on one screen (fleet.py gathers what each one says).

A card per printer - picture, state, progress, when it ends, its resin, its queue - worst first: needing
someone, finished (the plate to empty), printing, idle. Looked at again every few seconds in the background;
a click opens the print queue, the right button pauses / resumes / stops a print where the printer allows it."""
from __future__ import annotations

import dataclasses
import re
import time

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QMenu, QMessageBox,
                               QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from .. import agent, fleet, network, print_queue, profiles
from ..estimate import fmt_time
from . import printer_images, theme
from .i18n import tr
from .worker import Task

POLL_MS = 10000
COLUMNS = 4
BADGE = {fleet.INFO: ("#6a7088", "#ffffff"), fleet.ATTENTION: ("#e8544e", "#ffffff"), fleet.DONE: ("#2f7de8", "#ffffff"),
         fleet.PRINTING_K: ("#1f8a4c", "#ffffff"), fleet.PAUSED_K: ("#f0a030", "#222222"),
         fleet.IDLE_K: ("#6a7088", "#ffffff"), fleet.QUEUE_K: ("#6a7088", "#ffffff"), fleet.OFF: ("#3d4152", "#cfd2dc")}
BORDER = {fleet.ATTENTION: "#e8544e", fleet.DONE: "#f0a030"}


def agent_cards(main) -> list | None:
    """The printer agent's cards from the shared file next to ZOE's status folder, when fresh (else None)."""
    try:
        from .zoe_dialog import roots
        status = roots(main.store)[1]
    except Exception:
        status = ""
    return agent.read_cards(agent.file_from_status_root(status))


def _clock(ts: float | None) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts else ""


def short_material(name: str) -> str:
    """"TrueDent White" -> "White": the family is the same for all of a printer's cartridges."""
    return re.sub(r"^(TrueDent(-D)?|TD)\s+", "", name or "")


class _Level(QWidget):
    """One cartridge, standing: filled from below as far as it is full; a red edge when it is low."""

    def __init__(self, part: float, colour: str, alarm: bool):
        super().__init__()
        self.part, self.colour, self.alarm = max(0.0, min(1.0, part)), colour, alarm
        self.setFixedHeight(48)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = min(26, self.width() - 2)
        box = QRectF((self.width() - w) / 2, 1, w, self.height() - 2)
        shape = QPainterPath()
        shape.addRoundedRect(box, 4, 4)
        p.fillPath(shape, QColor(128, 128, 150, 50))
        p.save()
        p.setClipPath(shape)
        p.fillRect(QRectF(box.x(), box.bottom() - box.height() * self.part, w, box.height() * self.part), QColor(self.colour))
        p.restore()
        p.setPen(QPen(QColor("#e8544e" if self.alarm else "#8a8fa6"), 2 if self.alarm else 1))
        p.drawPath(shape)
        p.end()


class MaterialBars(QWidget):
    """A Stratasys printer's cartridges side by side: how full each is, in its own colour, and its grams; the waste
    container under them."""

    def __init__(self, materials: list, waste: float | None):
        super().__init__()
        g = QGridLayout(self)
        g.setContentsMargins(0, 4, 0, 2)
        g.setHorizontalSpacing(5)
        g.setVerticalSpacing(1)
        self.setLayoutDirection(Qt.LeftToRight)              # in the order they stand on the printer
        for i, m in enumerate(materials):
            bar = _Level(m["grams"] / m["full"], m["colour"], m["low"] or m["missing"])
            bar.setToolTip(f"{m['name']}: {m['grams']:.0f} / {m['full']:.0f} g")
            g.addWidget(bar, 0, i)
            for row, text in ((1, short_material(m["name"])), (2, "-" if m["missing"] else f"{m['grams']:.0f} g")):
                lab = QLabel(text)
                lab.setAlignment(Qt.AlignCenter)
                lab.setStyleSheet("font-size: 9px;" if row == 1 else "font-size: 11px; font-weight: 700;")
                g.addWidget(lab, row, i)
            g.setColumnStretch(i, 1)
        if waste is not None:
            lab = QLabel(tr("fleet_waste").format(waste))
            lab.setObjectName("Faint")
            g.addWidget(lab, 3, 0, 1, max(1, len(materials)))


class CardWidget(QFrame):
    clicked = Signal(object)
    menu_wanted = Signal(object, object)
    camera_wanted = Signal(object)

    def __init__(self, card: fleet.Card):
        super().__init__()
        self.card = card
        self.setObjectName("Card")
        self.setMinimumWidth(250)
        self.setCursor(Qt.PointingHandCursor)
        b = BORDER.get(card.kind)
        if b:
            self.setStyleSheet(f"#Card {{ border: 2px solid {b}; border-radius: 10px; }}")
        v = QVBoxLayout(self)
        v.setSpacing(4)
        top = QHBoxLayout()
        pic = QLabel()
        printers = profiles.load("printers")
        if card.printer_id and card.printer_id in printers:
            pic.setPixmap(printer_images.pixmap(card.printer_id, printers[card.printer_id], 56))
        elif card.printer_id and printer_images.photo_path(card.printer_id):    # a unit with no profile (Form Cure L)
            pic.setPixmap(printer_images.pixmap(card.printer_id, {}, 56))
        pic.setFixedSize(58, 58)
        top.addWidget(pic)
        names = QVBoxLayout()
        nm = QLabel("\u200e" + card.name + "\u200e")
        nm.setStyleSheet("font-weight: 700; font-size: 14px;")
        names.addWidget(nm)
        sub = QLabel(" · ".join(x for x in (card.vendor, card.where) if x))
        sub.setObjectName("Faint")
        names.addWidget(sub)
        top.addLayout(names, 1)
        v.addLayout(top)
        bg, fg = BADGE.get(card.kind, BADGE[fleet.OFF])
        badge = QLabel(tr("fleet_k_" + card.kind))
        badge.setStyleSheet(f"background: {bg}; color: {fg}; border-radius: 8px; padding: 2px 9px; font-weight: 700;")
        row = QHBoxLayout()
        row.addWidget(badge)
        what = QLabel(card.file if card.kind in (fleet.PRINTING_K, fleet.PAUSED_K, fleet.DONE) else "")
        what.setObjectName("Faint")
        what.setWordWrap(True)
        row.addWidget(what, 1)
        v.addLayout(row)
        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setTextVisible(False)
        bar.setFixedHeight(8)
        bar.setValue(int(card.percent or (100 if card.kind == fleet.DONE else 0)))
        v.addWidget(bar)
        lines = []
        if card.layer is not None and card.layers:
            lines.append(tr("fleet_layer").format(card.layer, card.layers, card.percent or 0))
        if card.kind == fleet.PRINTING_K and card.remaining_s is not None:
            lines.append(tr("fleet_ends").format(_clock(card.ends_at), fmt_time(card.remaining_s)))
        if card.kind == fleet.DONE:
            lines.append(tr("fleet_empty_plate"))
        if card.kind == fleet.QUEUE_K:
            lines.append(tr("fleet_asiga_note"))
        if card.kind == fleet.INFO:
            lines.append(tr("fleet_fl_" + card.state))
        if card.kind == fleet.OFF:
            code = card.error_kind
            lines.append(tr("fleet_err_" + code).format(card.where) if code
                         else tr("fleet_off").format((card.error or "")[:70]))
        if card.sdcp_links is not None:      # the XL's own count of computers linked to it (0 = clean)
            lim = f"/{card.sdcp_links_max}" if card.sdcp_links_max else ""
            lines.append(("⚠ " if card.sdcp_links else "") +
                         tr("fleet_sdcp_links" if card.sdcp_links else "fleet_sdcp_links_none").format(
                             f"{card.sdcp_links}{lim}"))
            if card.sdcp_links:
                last = network.AUTO_CLEAN.get(card.where)
                lines.append(tr("fleet_cleaning" if last is None or last[1] is None or last[1] else
                                "fleet_clean_restart"))
        for w in card.warnings:
            if w[0] == "low_resin":
                lines.append("⚠ " + tr("fleet_low_resin").format(w[1]))
            elif w[0] == "not_enough":
                lines.append("⚠ " + tr("fleet_not_enough").format(w[1], w[2]))
            elif w[0] in ("low_material", "no_material"):
                lines.append("⚠ " + tr("fleet_" + w[0]).format(short_material(w[1])))
            elif w[0] == "waste_full":
                lines.append("⚠ " + tr("fleet_waste_full").format(w[1]))
        for text in lines:
            lab = QLabel(text)
            lab.setWordWrap(True)
            v.addWidget(lab)
        if card.resin:
            left = f" · {tr('fleet_left').format(card.resin_left_ml)}" if card.resin_left_ml is not None else ""
            res = QLabel(tr("fleet_resin").format(card.resin) + left)
            res.setWordWrap(True)
            v.addWidget(res)
        if card.materials:
            v.addWidget(MaterialBars(card.materials, card.waste_percent))
        own = card.vendor == "Stratasys"        # printed from GrabCAD Print: the printer's own queue is shown
        if own:
            card = dataclasses.replace(card, queue=card.own_queue)
        q = QLabel(tr("fleet_queue").format(card.queue) + (f" · {card.next_job}" if card.next_job else "")
                   if card.queue else tr("fleet_queue_empty"))
        q.setObjectName("Faint")
        q.setWordWrap(True)
        v.addWidget(q)
        v.addStretch(1)
        self.emptied_btn = None
        if own:
            q.setVisible(card.kind != fleet.OFF)
        if card.kind == fleet.DONE:
            self.emptied_btn = QPushButton(tr("fleet_emptied"))
            v.addWidget(self.emptied_btn)
        if card.camera:                      # the CS+ (stage 1): its camera, live, on this computer
            cam = QPushButton("📷  " + tr("fleet_camera"))
            cam.clicked.connect(lambda _=False: self.camera_wanted.emit(self.card))
            v.addWidget(cam)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.RightButton:
            self.menu_wanted.emit(self.card, e.globalPosition().toPoint())
        elif e.button() == Qt.LeftButton:
            self.clicked.emit(self.card)
        super().mouseReleaseEvent(e)


class FleetDialog(QDialog):
    def __init__(self, main, collect_fn=None):
        # its own window (no owner): minimised it keeps a button in the Windows taskbar - as a child of the
        # main window it vanished when minimised (the lab, 2026-12-03)
        super().__init__(None)
        self.main = main
        self.setWindowTitle(tr("fleet_title"))
        if main is not None and not main.windowIcon().isNull():
            self.setWindowIcon(main.windowIcon())
        self.setWindowFlags(Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint | Qt.WindowCloseButtonHint
                            | Qt.WindowMaximizeButtonHint | Qt.WindowMinimizeButtonHint)
        self.setSizeGripEnabled(True)
        self.resize(1240, 720)
        self._columns = COLUMNS
        self.tracker = fleet.Tracker()
        self.queue = print_queue.Queue.shared()
        self.printers = network.load_printers()
        self.formlabs = None
        if collect_fn is None:
            if hasattr(main, "fleet_formlabs"):         # shared with the phone page's looks
                self.formlabs = main.fleet_formlabs()
            else:
                exe = str(getattr(main, "store", None).value("formlabs_exe", "") or "") if hasattr(main, "store") else ""
                self.formlabs = fleet.FormlabsWatcher(exe)
        self._collect = collect_fn or self._collect_all
        self.cards: list[fleet.Card] = []
        self.cards_at = 0.0                  # when the cards were last read (the phone page uses fresh ones)
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.summary = QLabel(tr("fleet_looking"))
        self.summary.setStyleSheet("font-size: 14px;")
        self.summary.setWordWrap(True)
        bar.addWidget(self.summary, 1)
        refresh = QPushButton(theme.icon("reset"), "  " + tr("queue_refresh"))
        refresh.clicked.connect(self.poll)
        bar.addWidget(refresh)
        queue = QPushButton(theme.icon("layers"), "  " + tr("queue_title") + "…")
        queue.clicked.connect(lambda: self.main.queue_dialog())
        bar.addWidget(queue)
        manage = QPushButton(theme.icon("wifi"), "  " + tr("net_title") + "…")
        manage.clicked.connect(self._manage)
        bar.addWidget(manage)
        v.addLayout(bar)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.box = QWidget()
        self.grid = QGridLayout(self.box)
        self.grid.setSpacing(12)
        self.grid.setAlignment(Qt.AlignTop)
        scroll.setWidget(self.box)
        v.addWidget(scroll, 1)
        self.updated = QLabel("")
        self.updated.setObjectName("Faint")
        v.addWidget(self.updated)
        self._task = None
        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        QTimer.singleShot(150, self.poll)
        self.mini = None                     # the small bar shown in UniSlicer's corner while minimised

    # ------------------------------------------------------------- looking
    def _collect_all(self, printers):
        # the printer agent on the server reads the printers once a minute for the whole lab: its fresh cards
        # are shown (no printer asked from here, the XL above all); older than 3 minutes - this computer looks
        got = agent_cards(self.main)
        if got is not None:
            self.from_agent = True
            got = agent.with_own_formlabs(agent.merge_own_sends(got), self.tracker, self.formlabs)
            return agent.with_own_stratasys(self.tracker.from_agent(got, self.queue), printers, self.tracker)
        self.from_agent = False
        cards = fleet.collect(printers, self.tracker, self.queue, formlabs_fn=self.formlabs.poll)
        if self.formlabs.note:
            cards.append(fleet.formlabs_note_card(self.formlabs.note))
        return cards

    def poll(self):
        if self._task is not None and self._task.isRunning():
            return
        printers = list(self.printers)
        collect = self._collect
        self._task = Task(lambda progress, cancelled: collect(printers), self)
        self._task.succeeded.connect(self.show_cards)
        self._task.start()

    def show_cards(self, cards):
        self.cards = sorted(cards or [], key=lambda c: (fleet.ORDER.get(c.kind, 9), c.name.lower()))
        self.cards_at = time.time()
        # asked of the main window itself: this window has no owner, and through parent() nobody was told - with it
        # open no print was ever seen to end (the lab 31.12)
        watch = getattr(self.main, "zoe_watch", None)
        if callable(watch):                   # a ZOE plate sent from here and now finished: "printed"
            watch(self.cards)
        while self.grid.count():
            w = self.grid.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        if not self.cards:
            empty = QLabel(tr("fleet_none"))
            empty.setWordWrap(True)
            self.grid.addWidget(empty, 0, 0)
        for i, c in enumerate(self.cards):
            w = CardWidget(c)
            w.clicked.connect(lambda card: self.main.queue_dialog())
            w.menu_wanted.connect(self._menu)
            w.camera_wanted.connect(self._camera)
            if w.emptied_btn is not None:
                w.emptied_btn.clicked.connect(lambda _=False, k=c.key: self._emptied(k))
            self.grid.addWidget(w, i // self._columns, i % self._columns)
        for c in self.cards:                 # an XL that keeps old links: cleared by itself in the background
            if c.sdcp_links and not getattr(self, "from_agent", False):
                p = next((x for x in self.printers if x.id == c.key), None)
                if p is not None:
                    network.maybe_clean_links(p, c.sdcp_links)
        s = fleet.summary(self.cards)
        text = tr("fleet_summary").format(s[fleet.PRINTING_K], s[fleet.IDLE_K] + s[fleet.QUEUE_K],
                                          s[fleet.DONE], s[fleet.ATTENTION] + s[fleet.OFF])
        if s.get("next"):
            text += "  |  " + tr("fleet_next").format(s["next"][0], fmt_time(s["next"][1]))
        self.summary.setText(text)
        self.updated.setText(tr("fleet_updated_agent" if getattr(self, "from_agent", False) else "fleet_updated")
                             .format(time.strftime("%H:%M:%S")))
        if self.mini is not None:
            self.mini.show_summary(text, s[fleet.ATTENTION] + s[fleet.DONE])

    def columns_for(self, width: int) -> int:
        """As many cards side by side as the window holds (4 at the usual size, more on a full screen)."""
        return max(1, min(8, (width - 40) // 300))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        n = self.columns_for(self.width())
        if n != self._columns:
            self._columns = n
            if self.cards:
                self.show_cards(self.cards)

    def _emptied(self, key: str):
        self.tracker.emptied(key, next((c.file for c in self.cards if c.key == key), ""))
        for c in self.cards:
            if c.key == key and c.kind == fleet.DONE:
                c.kind = fleet.IDLE_K
        self.show_cards(self.cards)

    def _menu(self, card: fleet.Card, pos):
        p = next((x for x in self.printers if x.id == card.key), None)
        m = QMenu(self)
        m.addAction(tr("queue_title") + "…", lambda: self.main.queue_dialog())
        if p is not None and card.can_control and card.kind in (fleet.PRINTING_K, fleet.PAUSED_K):
            m.addSeparator()
            if card.kind == fleet.PRINTING_K:
                m.addAction(tr("fleet_pause"), lambda: self._control(p, "pause"))
            else:
                m.addAction(tr("fleet_resume"), lambda: self._control(p, "resume"))
            m.addAction(tr("fleet_stop"), lambda: self._control(p, "stop"))
        if p is not None and card.camera:
            m.addAction("📷  " + tr("fleet_camera"), lambda: self._camera(card))
        if p is not None and card.sdcp_links:          # the XL keeps links: clear them (asked, never by itself)
            m.addSeparator()
            m.addAction(tr("fleet_clean_links"), lambda: self._clean_links(p))
        m.exec(pos)

    def _camera(self, card: fleet.Card):
        p = next((x for x in self.printers if x.id == card.key), None)
        if p is None:
            return
        from .camera_dialog import CameraDialog
        dlg = CameraDialog(self, p)
        dlg.setAttribute(Qt.WA_DeleteOnClose)
        dlg.show()

    def _clean_links(self, p):
        try:
            ok = network.clean_links(p)
        except Exception as exc:
            ok = False
            QMessageBox.warning(self, tr("fleet_title"), str(exc))
            return
        QMessageBox.information(self, tr("fleet_title"), tr("fleet_clean_ok" if ok else "fleet_clean_none"))
        self.poll()

    def _control(self, p, action):
        if action == "stop" and QMessageBox.question(self, tr("fleet_title"),
                                                     tr("fleet_stop_q").format(p.name or p.host)) != QMessageBox.Yes:
            return
        try:
            network.control(p, action)
        except Exception as exc:
            QMessageBox.warning(self, tr("fleet_title"), str(exc))
        self.poll()

    def _manage(self):
        self.main.network_printers()
        self.printers = network.load_printers()
        self.poll()

    # ------------------------------------------------------------- minimised
    def changeEvent(self, e):
        super().changeEvent(e)
        from PySide6.QtCore import QEvent
        if e.type() == QEvent.WindowStateChange:
            if self.isMinimized():
                self._show_mini()
            elif self.mini is not None:
                self.mini.hide()

    def _show_mini(self):
        if self.main is None or not hasattr(self.main, "centralWidget"):
            return
        if self.mini is None:
            self.mini = MiniBar(self.main, self.restore)
        s = fleet.summary(self.cards) if self.cards else {}
        self.mini.show_summary(self.summary.text(), (s.get(fleet.ATTENTION, 0) + s.get(fleet.DONE, 0)) if s else 0)
        self.mini.place()
        self.mini.show()
        self.mini.raise_()

    def restore(self):
        """Back from the bar (or the taskbar): the full window, in front."""
        if self.mini is not None:
            self.mini.hide()
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, e):
        self.timer.stop()
        if self.mini is not None:
            self.mini.hide()
            self.mini.deleteLater()
            self.mini = None
        super().closeEvent(e)


class MiniBar(QFrame):
    """The dashboard minimised: a small bar at the bottom of UniSlicer with the same summary, kept up to
    date; it blinks while a printer has finished or needs someone; a click brings the window back. It sits
    fixed in the middle of UniSlicer's status bar."""

    def __init__(self, main, on_click):
        super().__init__(main)
        self.setObjectName("FleetMini")
        self.on_click = on_click
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tr("fleet_mini_tip"))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 1, 10, 1)
        icon = QLabel()
        icon.setPixmap(theme.icon("printer", theme.ACCENT, 18).pixmap(18, 18))
        lay.addWidget(icon)
        self.text = QLabel("")
        self.text.setStyleSheet("font-weight: 600;")
        lay.addWidget(self.text, 1)
        up = QLabel("⤢")
        up.setStyleSheet("font-size: 15px;")
        lay.addWidget(up)
        self._alert = False
        self._phase = False
        self.blink = QTimer(self)
        self.blink.setInterval(600)
        self.blink.timeout.connect(self._tick)
        self._paint()

    def show_summary(self, text: str, attention: int):
        self.text.setText(text)
        self._alert = attention > 0
        if self._alert and not self.blink.isActive():
            self.blink.start()
        elif not self._alert:
            self.blink.stop()
            self._phase = False
            self._paint()
        self.adjustSize()
        if self.isVisible():
            self.place()

    def _tick(self):
        self._phase = not self._phase
        self._paint()

    def _paint(self):
        bg = "#f0a030" if (self._alert and self._phase) else (theme.SURFACE or "#2a2550")
        fg = "#222222" if (self._alert and self._phase) else (theme.TEXT or "#ffffff")
        self.setStyleSheet(f"#FleetMini {{ background: {bg}; border: 2px solid {theme.ACCENT or '#ff4fa0'}; "
                           "border-radius: 10px; }"
                           f" #FleetMini QLabel {{ color: {fg}; background: transparent; }}")

    def place(self):
        """Fixed in the middle of UniSlicer's status bar (where the lab wanted it), never over the 3D view or
        the Slice / Export buttons."""
        par = self.parentWidget()
        if par is None:
            return
        self.adjustSize()
        sb = par.statusBar() if hasattr(par, "statusBar") else None
        if sb is not None and sb.isVisible():
            g = sb.geometry()
            h = min(self.sizeHint().height(), max(22, g.height() - 2))
            self.setFixedHeight(h)
            y = g.y() + (g.height() - h) // 2
        else:
            y = par.height() - self.height() - 4
        x = (par.width() - self.width()) // 2
        self.move(max(0, x), max(0, y))

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:            # a click: the window comes back
            self.on_click()
        super().mouseReleaseEvent(e)
