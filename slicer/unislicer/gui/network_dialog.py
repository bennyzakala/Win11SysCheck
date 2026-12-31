"""Network printers: add / find / test printers on the network, and the "Send to printer" dialog."""
from __future__ import annotations

import dataclasses

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
                               QSpinBox, QVBoxLayout, QWidget)

from .. import network, profiles
from . import i18n, theme
from .i18n import tr
from .worker import Task

KIND_LABEL = {
    "sdcp": ("Phrozen / ELEGOO / ChiTu Wi-Fi (SDCP or UDP) - Sonic, Saturn, Mars", "Phrozen / ELEGOO / ChiTu Wi-Fi (SDCP or UDP) - Sonic, Saturn, Mars"),
    "creality": ("Creality - מצב LAN (SPARKX i7, K1, K2, Hi, Ender-3 V3)", "Creality - LAN mode (SPARKX i7, K1, K2, Hi, Ender-3 V3)"),
    "prusalink": ("Prusa - PrusaLink (SL1, SL1S, MK4, XL, Core One)", "Prusa - PrusaLink (SL1, SL1S, MK4, XL, Core One)"),
    "octoprint": ("OctoPrint", "OctoPrint"),
    "moonraker": ("Klipper / Moonraker (Mainsail, Fluidd, Creality K1, Neptune 4)", "Klipper / Moonraker (Mainsail, Fluidd, Creality K1, Neptune 4)"),
    "asiga": ("Asiga - תור ההדפסות של המדפסת (Ultra, MAX, PRO 4K)", "Asiga - the printer's build queue (Ultra, MAX, PRO 4K)"),
    "asiga_cure": ("Asiga - מכשיר האשפרה (Flash)", "Asiga - curing unit (Flash)"),
    "stratasys": ("Stratasys - צפייה בלבד (J5 DentaJet)", "Stratasys - view only (J5 DentaJet)"),
    "folder": ("תיקייה ברשת / כונן משותף / USB", "Network folder / shared drive / USB"),
}


def kind_label(kind: str) -> str:
    he, en = KIND_LABEL.get(kind, (kind, kind))
    return i18n.pick(he, en)


def lang() -> str:
    return "he" if i18n.LANG == "he" else "en"


def _guess_profile(info: dict) -> str:
    """The printer profile whose name matches what the printer reports (e.g. 'SPARKX i7'), else ''."""
    text = f"{info.get('model', '')} {info.get('name', '')}".lower().replace("-", " ")
    best = ""
    for pid, prof in profiles.load("printers").items():
        name = prof.get("name", "").lower().replace("-", " ")
        words = [w for w in name.split() if w not in ("creality", "elegoo", "prusa", "anycubic", "phrozen")]
        if words and all(w in text for w in words) and len(name) > len(best):
            best = pid
    return best


class NetworkDialog(QDialog):
    """List of the user's network printers with a form to edit the selected one."""

    def __init__(self, current_printer: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("net_title"))
        self.resize(820, 520)
        self.items = network.load_printers()
        self.before = [dataclasses.replace(p) for p in self.items]     # as saved: see _asked_about_changes
        self.current_printer = current_printer
        self._task = None
        lay = QHBoxLayout(self)

        left = QVBoxLayout()
        self.list = QListWidget()
        self.list.setIconSize(QSize(36, 36))
        self.list.currentRowChanged.connect(self._load_row)
        # the user's own order (the "Send to printer" list follows it): drag a printer, or Up / Down
        self.list.setDragDropMode(QAbstractItemView.InternalMove)
        self.list.setDefaultDropAction(Qt.MoveAction)
        self.list.setToolTip(tr("net_order_tip"))
        self.list.model().rowsMoved.connect(self._dragged)
        left.addWidget(self.list, 1)
        row = QHBoxLayout()
        add = QPushButton(theme.icon("plus", theme.TEXT, 16), tr("net_add"))
        add.clicked.connect(self._add)
        self.del_btn = QPushButton(theme.icon("trash", theme.TEXT, 16), tr("delete"))
        self.del_btn.clicked.connect(self._delete)
        self.up_btn = QPushButton("▲ " + tr("net_up"))
        self.up_btn.setToolTip(tr("net_order_tip"))
        self.up_btn.clicked.connect(lambda: self._move(-1))
        self.down_btn = QPushButton("▼ " + tr("net_down"))
        self.down_btn.setToolTip(tr("net_order_tip"))
        self.down_btn.clicked.connect(lambda: self._move(1))
        row.addWidget(add)
        row.addWidget(self.del_btn)
        row.addWidget(self.up_btn)
        row.addWidget(self.down_btn)
        left.addLayout(row)
        self.find_btn = QPushButton(theme.icon("wifi", theme.ACCENT, 16), tr("net_find"))
        self.find_btn.setToolTip(tr("net_find_tip"))
        self.find_btn.clicked.connect(self._discover)
        left.addWidget(self.find_btn)
        lay.addLayout(left, 2)

        right = QVBoxLayout()
        self.form_box = QWidget()
        form = QFormLayout(self.form_box)
        self.name = QLineEdit()
        self.kind = QComboBox()
        for k in network.KINDS:
            self.kind.addItem(kind_label(k), k)
        self.kind.currentIndexChanged.connect(self._kind_changed)
        self.host = QLineEdit()
        self.browse = QPushButton("…")
        self.browse.setFixedWidth(32)
        self.browse.clicked.connect(self._browse)
        hrow = QHBoxLayout()
        hrow.addWidget(self.host, 1)
        hrow.addWidget(self.browse)
        self.port = QSpinBox()
        self.port.setRange(0, 65535)
        self.port.setSpecialValueText(tr("net_port_auto"))
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        self.user = QLineEdit()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.netjobs = QCheckBox(tr("net_v2_jobs"))
        self.netjobs.setToolTip(tr("net_v2_jobs_tip"))
        self.storage = QComboBox()
        self.storage.addItem(tr("net_storage_local"), "local")
        self.storage.addItem("USB", "usb")
        self.printer = QComboBox()
        self.printer.addItem(tr("net_any_printer"), "")
        for pid, prof in sorted(profiles.load("printers").items(), key=lambda kv: profiles.display_name(kv[1])):
            self.printer.addItem(profiles.display_name(prof), pid)
        self.host_label = QLabel(tr("net_host"))
        form.addRow(tr("net_name"), self.name)
        form.addRow(tr("net_kind"), self.kind)
        form.addRow(self.host_label, hrow)
        self.rows = {"port": (QLabel(tr("net_port")), self.port), "api_key": (QLabel(tr("net_api_key")), self.api_key),
                     "user": (QLabel(tr("net_user")), self.user), "password": (QLabel(tr("net_password")), self.password),
                     "storage": (QLabel(tr("net_storage")), self.storage),
                     "netjobs": (QLabel(""), self.netjobs)}
        for label, w in self.rows.values():
            form.addRow(label, w)
        form.addRow(tr("net_profile"), self.printer)
        right.addWidget(self.form_box)
        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        self.hint.setObjectName("Faint")
        right.addWidget(self.hint)
        trow = QHBoxLayout()
        self.test_btn = QPushButton(theme.icon("wifi", theme.TEXT, 16), tr("net_test"))
        self.test_btn.clicked.connect(self._test)
        self.status_btn = QPushButton(theme.icon("info", theme.TEXT, 16), tr("net_status"))
        self.status_btn.clicked.connect(self._status)
        trow.addWidget(self.test_btn)
        trow.addWidget(self.status_btn)
        trow.addStretch(1)
        right.addLayout(trow)
        self.result = QLabel("")
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        right.addWidget(self.result, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText(tr("close"))
        buttons.accepted.connect(self._save_and_close)
        buttons.rejected.connect(self.reject)
        right.addWidget(buttons)
        lay.addLayout(right, 3)

        self._loading = False
        self._refresh_list()
        self.list.setCurrentRow(0 if self.items else -1)
        self._sync_enabled()

    # ---------------------------------------------------------------- list
    def _refresh_list(self):
        self.list.blockSignals(True)
        self.list.clear()
        for p in self.items:
            it = QListWidgetItem(printer_icon(p, 36), f"{p.name}\n{p.host}")
            it.setData(Qt.UserRole, p.id)
            self.list.addItem(it)
        self.list.blockSignals(False)

    def _move(self, step: int):
        """Up / Down: the selected printer one place up or down; the order is saved at once."""
        r = self.list.currentRow()
        to = r + step
        if not (0 <= r < len(self.items) and 0 <= to < len(self.items)):
            return
        self._store_form()
        self.items[r], self.items[to] = self.items[to], self.items[r]
        self._refresh_list()
        self.list.setCurrentRow(to)
        self._save_order()

    def _dragged(self, *_):
        """A printer dragged to another place: the list's new order becomes the printers' order."""
        by_id = {p.id: p for p in self.items}
        ids = [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())]
        if sorted(ids) == sorted(by_id):
            self.items = [by_id[i] for i in ids]
        self._sync_enabled()
        self._save_order()

    def _save_order(self):
        """Only the order is saved (a printer or an edit not saved yet stays for the Save button)."""
        try:
            network.save_order([p.id for p in self.items])
        except OSError as e:
            self.result.setText("⚠ " + str(e))

    def _sync_enabled(self):
        has = self.list.currentRow() >= 0
        for w in (self.form_box, self.test_btn, self.status_btn, self.del_btn):
            w.setEnabled(has)
        r = self.list.currentRow()
        self.up_btn.setEnabled(r > 0)
        self.down_btn.setEnabled(0 <= r < self.list.count() - 1)
        if not has:
            self.hint.setText(tr("net_empty"))

    def _cur(self) -> network.NetPrinter | None:
        r = self.list.currentRow()
        return self.items[r] if 0 <= r < len(self.items) else None

    def _load_row(self, _row):
        p = self._cur()
        self._sync_enabled()
        if p is None:
            return
        self._loading = True
        self.name.setText(p.name)
        self.kind.setCurrentIndex(max(0, self.kind.findData(p.kind)))
        self.host.setText(p.host)
        self.port.setValue(p.port)
        self.api_key.setText(p.api_key)
        self.user.setText(p.user)
        self.password.setText(p.password)
        self.storage.setCurrentIndex(max(0, self.storage.findData(p.storage)))
        self.printer.setCurrentIndex(max(0, self.printer.findData(p.printer_id)))
        self.netjobs.setChecked(bool(p.network_jobs))
        self._loading = False
        self._kind_changed()
        self.result.setText("")

    def _store_form(self):
        p = self._cur()
        if p is None or self._loading:
            return
        p.name = self.name.text().strip() or p.name
        p.kind = self.kind.currentData()
        p.host = self.host.text().strip()
        p.port = self.port.value()
        p.api_key = self.api_key.text().strip()
        p.user = self.user.text().strip()
        p.password = self.password.text()
        p.storage = self.storage.currentData()
        p.printer_id = self.printer.currentData()
        p.network_jobs = self.netjobs.isChecked() and p.kind == "sdcp"
        it = self.list.currentItem()
        if it:
            it.setText(f"{p.name}\n{p.host}")

    def _kind_changed(self):
        k = self.kind.currentData()
        show = {"port": k != "folder", "api_key": k in ("prusalink", "octoprint", "moonraker"),
                "user": k == "prusalink", "password": k == "prusalink", "storage": k == "prusalink",
                "netjobs": k == "sdcp"}
        for key, (label, w) in self.rows.items():
            label.setVisible(show[key])
            w.setVisible(show[key])
        self.browse.setVisible(k == "folder")
        self.host_label.setText(tr("net_folder") if k == "folder" else tr("net_host"))
        self.host.setPlaceholderText(r"\\server\share" if k == "folder" else "192.168.1.50")
        self.hint.setText(tr(f"net_hint_{k}"))

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, tr("net_folder"), self.host.text())
        if d:
            self.host.setText(d)

    def _add(self, _=False, info: dict | None = None):
        self._store_form()
        prof = profiles.load("printers").get(self.current_printer) or {}
        kind = (info or {}).get("kind") or ("sdcp" if "elegoo" in self.current_printer else "prusalink"
                                            if "prusa" in self.current_printer else "asiga"
                                            if "asiga" in self.current_printer else "sdcp")
        p = network.NetPrinter(name=(info or {}).get("name") or profiles.display_name(prof) or tr("net_new"),
                               kind=kind, host=(info or {}).get("host", ""),
                               mainboard_id=(info or {}).get("mainboard_id", ""),
                               port=int((info or {}).get("port", 0) or 0) if (info or {}).get("kind") != "sdcp" else 0,
                               printer_id=self.current_printer if not info else
                               (info.get("printer_id") or _guess_profile(info)))
        self.items.append(p)
        self._refresh_list()
        self.list.setCurrentRow(len(self.items) - 1)

    def _delete(self):
        r = self.list.currentRow()
        if 0 <= r < len(self.items):
            del self.items[r]
            self._refresh_list()
            self.list.setCurrentRow(min(r, len(self.items) - 1))
            self._sync_enabled()

    # ---------------------------------------------------------------- network work (background)
    def _run(self, fn, done, busy: str):
        if self._task is not None and self._task.isRunning():
            return
        self.result.setText(busy)
        self._task = Task(lambda progress, cancelled: fn(), self)
        self._task.succeeded.connect(done)
        self._task.failed.connect(lambda m: self.result.setText("⚠ " + (m.split(": ", 1)[-1] if m else "")))
        self._task.start()

    def _discover(self):
        def found(hits):
            known = {(p.host, p.kind) for p in self.items}
            new = [h for h in hits if (h["host"], h["kind"]) not in known]
            for h in new:
                self._add(info=h)
            if hits:
                self.result.setText(tr("net_found").format(len(hits), len(new)) + "\n" +
                                    "\n".join(f"• {h['model'] or h['name']} - {h['host']} ({kind_label(h['kind']).split(' - ')[0]})"
                                              for h in hits))
            else:
                self.result.setText(tr("net_found_none"))
        self._run(lambda: network.scan(), found, tr("net_searching"))

    def _test(self):
        self._store_form()
        p = self._cur()

        def work():
            try:
                return ("ok", network.test_connection(p))
            except network.NetworkError as e:
                return ("err", network.explain(e, lang()))
        self._run(work, self._show_test, tr("net_testing"))

    def _show_test(self, r):
        kind, text = r
        color = theme.SUCCESS if kind == "ok" else theme.WARNING
        prefix = "✓ " + tr("net_ok") + "\n" if kind == "ok" else "⚠ "
        self.result.setStyleSheet(f"color:{color}")
        self.result.setText(prefix + text)

    def _status(self):
        self._store_form()
        p = self._cur()

        def work():
            try:
                s = network.printer_status(p)
            except network.NetworkError as e:
                return ("err", network.explain(e, lang()))
            parts = [f"{tr('net_state')}: {s.get('state', '')}"]
            if s.get("file"):
                parts.append(f"{tr('net_file')}: {s['file']}")
            if s.get("layers"):
                parts.append(f"{tr('stat_layers')}: {s.get('layer')}/{s['layers']}")
            if s.get("percent") is not None:
                parts.append(f"{s['percent']:.0f}%")
            return ("ok", "\n".join(parts))
        self._run(work, self._show_test, tr("net_testing"))

    def _asked_about_changes(self) -> bool:
        """A saved printer whose kind or address is another now: written over by mistake, or changed on purpose?
        False = back to the window, nothing saved."""
        items = list(self.items)
        side = "\u200f" if i18n.LANG in ("he", "ar") else ""      # Latin names keep to the right there too
        for old, new in network.written_over(self.before, self.items):
            what = lambda p: "\n".join(side + line for line in [p.name, p.host] + (
                [kind_label(p.kind).split(" (")[0]] if old.kind != new.kind else []))
            box = QMessageBox(QMessageBox.Warning, tr("net_over_title"),
                              tr("net_over_text").format(what(old), what(new)), parent=self)
            both = box.addButton(tr("net_over_both"), QMessageBox.AcceptRole)
            change = box.addButton(tr("net_over_change"), QMessageBox.DestructiveRole)
            back = box.addButton(tr("net_over_back"), QMessageBox.RejectRole)
            box.setEscapeButton(back)
            # the same printer at a new address is most likely meant; another name or kind is not
            box.setDefaultButton(change if (old.kind, old.name) == (new.kind, new.name) else both)
            box.exec()
            if box.clickedButton() is both:
                items = network.keep_both(old, new, items)
            elif box.clickedButton() is not change:
                return False
        self.items = items
        return True

    def _save_and_close(self):
        self._store_form()
        if not self._asked_about_changes():
            return
        try:
            network.save_printers(self.items)
        except OSError as e:
            self.result.setText("⚠ " + str(e))
            return
        self.accept()

    def done(self, r):
        if self._task is not None and self._task.isRunning():
            self._task.wait(4000)
        super().done(r)


def printer_icon(p, size: int = 40) -> QIcon:
    """A network printer's own picture (its profile, or guessed from its name: "Sonic XL 4K PLUS"); the Wi-Fi /
    folder sign when there is none."""
    from .. import fleet
    from . import printer_images
    if p.kind != "folder":
        pid = p.printer_id or fleet.guess_printer_id(p.name or "", p.kind)
        printers = profiles.load("printers")
        if pid and pid in printers:
            try:
                return QIcon(printer_images.pixmap(pid, printers[pid], size))
            except Exception:
                pass
    return theme.icon("wifi" if p.kind != "folder" else "open", theme.TEXT, 16)


class SendDialog(QDialog):
    """Pick the network printer, the file name and whether to start printing."""

    def __init__(self, items: list, current_printer: str, file_name: str, can_start_default: bool = True, parent=None,
                 no_cure_material: str = "", has_cure_unit: bool = False, lot: str | None = None, again: str = ""):
        super().__init__(parent)
        self.setWindowTitle(tr("exact_title") if again else tr("net_send"))
        self.no_cure_material, self.has_cure_unit = no_cure_material, has_cure_unit
        self.items = items
        lay = QVBoxLayout(self)
        if again:                                      # a kept plate sent once more: what it is, and what to check
            about = QLabel(again)
            about.setWordWrap(True)
            about.setTextFormat(Qt.RichText)
            about.setObjectName("Card")
            lay.addWidget(about)
        form = QFormLayout()
        self.target = QComboBox()
        self.target.setIconSize(QSize(36, 36))
        best = 0
        for i, p in enumerate(items):
            self.target.addItem(printer_icon(p, 36), f"{p.name}  ({p.host})", i)
            if p.printer_id and p.printer_id == current_printer:
                best = i
        self.target.setCurrentIndex(best)
        self.target.currentIndexChanged.connect(self._target_changed)
        self.name = QLineEdit(file_name)
        self.start = QCheckBox(tr("net_start_print"))
        self.start.setChecked(can_start_default)
        form.addRow(tr("net_printer"), self.target)
        form.addRow(tr("net_file_name"), self.name)
        form.addRow("", self.start)
        # the resin bottle's batch for the print log (optional; None = a print with no resin, no field)
        self.lot = QLineEdit(lot or "")
        self.lot.setPlaceholderText(tr("hist_lot_ph"))
        if lot is not None:
            form.addRow(tr("hist_lot"), self.lot)
        lay.addLayout(form)
        self.warn = QLabel("")
        self.warn.setWordWrap(True)
        self.warn.setStyleSheet(f"color:{theme.WARNING}")
        lay.addWidget(self.warn)
        self.note = QLabel("")                         # blue: the Flash will get no cure program for this material
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"color:{theme.ACCENT}")
        lay.addWidget(self.note)
        manage = QPushButton(theme.icon("settings", theme.TEXT, 16), tr("net_manage"))
        manage.clicked.connect(lambda: self.done(2))
        manage.setVisible(not again)
        b = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        b.button(QDialogButtonBox.Ok).setText(tr("net_send_btn"))
        b.button(QDialogButtonBox.Cancel).setText(tr("cancel"))
        b.accepted.connect(self.accept)
        b.rejected.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(manage)
        row.addStretch(1)
        row.addWidget(b)
        lay.addLayout(row)
        self.current_printer = current_printer
        self._target_changed()

    def selected(self) -> network.NetPrinter:
        return self.items[self.target.currentData()]

    def _target_changed(self):
        p = self.selected()
        self.start.setEnabled(network.can_start(p.kind))
        if not network.can_start(p.kind):
            self.start.setChecked(False)
        mismatch = p.printer_id and self.current_printer and p.printer_id != self.current_printer
        self.warn.setText(tr("net_profile_mismatch") if mismatch else "")
        self.warn.setVisible(bool(mismatch))
        show = p.kind == "asiga" and self.has_cure_unit and bool(self.no_cure_material)
        self.note.setText(tr("net_no_cure_note").format(self.no_cure_material) if show else "")
        self.note.setVisible(show)
