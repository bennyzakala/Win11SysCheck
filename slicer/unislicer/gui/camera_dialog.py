"""A printer's camera, live, on this computer (stage 1: the lab's Phrozen CS+, SDCP V3).

The printer is asked to turn its video on, the pictures are read from its own address on the lab network and
shown here; closing the window (or 5 minutes) turns the video off again. Nothing is sent to the cloud."""
from __future__ import annotations

import os
import threading
import time

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from .. import network
from .i18n import tr


class _Feed(QObject):
    url = Signal(str)
    frame = Signal(bytes)
    failed = Signal(str)
    rtsp = Signal(str)
    ended = Signal()
    busy = Signal()


RETRY_S = 30.0              # a camera busy with other viewers is asked again this often ...
RETRY_MAX_S = 30 * 60.0     # ... for half an hour (a viewer that vanished keeps its place ~20 minutes)
_open: dict = {}            # thread -> its stop event: the cameras this program has open


def release_all(wait: float = 3.0) -> None:
    """The program closes: every camera still open is let go, so that the printer does not keep its place."""
    for stop in list(_open.values()):
        stop.set()
    end = time.monotonic() + wait
    for t in list(_open):
        t.join(max(0.0, end - time.monotonic()))


def _run(p, feed: _Feed, stop: threading.Event):
    """The camera from its opening to its end, on a thread of its own. The video link is closed first and only then
    is the printer told that the video is off: told while the link was still open, it kept the viewer's place
    for ~20 minutes and answered everyone "busy" (the lab, 13.12)."""
    on, frames = False, None
    try:
        until = time.monotonic() + RETRY_MAX_S
        while True:
            try:
                url = network.camera_url(p)
                break
            except network.NetworkError as exc:
                if "busy" not in str(exc) or time.monotonic() + RETRY_S > until:
                    raise
                feed.busy.emit()
                if stop.wait(RETRY_S):
                    return
        on = True
        if stop.is_set():                    # closed while the printer was answering
            return
        feed.url.emit(url)
        if url.lower().startswith("http://"):
            frames = network.mjpeg_frames(url, stop.is_set)
        elif network.can_decode_video():     # the CS+: RTSP, shown here through PyAV (FFmpeg)
            feed.rtsp.emit(url)              # a video player stays offered as well
            frames = network.video_frames(url, stop.is_set)
        else:
            feed.rtsp.emit("")
            stop.wait()                      # it plays in the player: off when the window closes
            return
        for jpg in frames:
            feed.frame.emit(jpg)
        if not stop.is_set():                # 5 minutes are up: video off, the window says so
            feed.ended.emit()
    except Exception as exc:                  # shown in the window: never a crash
        if not stop.is_set():
            try:
                feed.failed.emit(str(exc))
            except RuntimeError:              # the window is already gone
                pass
    finally:
        if frames is not None:
            frames.close()
        if on:
            network.camera_off(p)
        _open.pop(threading.current_thread(), None)


class CameraDialog(QDialog):
    def __init__(self, parent, printer: network.NetPrinter):
        super().__init__(parent)
        self.p = printer
        self.setWindowTitle(tr("cam_title").format(printer.name or printer.host, printer.host))
        self.resize(720, 520)
        self._stop = threading.Event()
        self._last: bytes = b""
        self.url = ""
        v = QVBoxLayout(self)
        self.view = QLabel(tr("cam_starting"))
        self.view.setAlignment(Qt.AlignCenter)
        self.view.setMinimumSize(480, 320)
        self.view.setStyleSheet("background: #0f1114; color: #c9cdd4; border-radius: 10px;")
        self.view.setWordWrap(True)
        v.addWidget(self.view, 1)
        self.status = QLabel("")
        self.status.setObjectName("Faint")
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        row = QHBoxLayout()
        self.save_btn = QPushButton("📸  " + tr("cam_save"))
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self._save)
        self.player_btn = QPushButton(tr("cam_player"))
        self.player_btn.setVisible(False)
        self.player_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self.url)))
        close = QPushButton(tr("close"))
        close.clicked.connect(self.close)
        row.addWidget(self.save_btn)
        row.addWidget(self.player_btn)
        row.addStretch(1)
        row.addWidget(close)
        v.addLayout(row)
        self.feed = _Feed(self)              # owned by the window: never freed from the camera thread
        self.feed.frame.connect(self._show)
        self.feed.failed.connect(self._failed)
        self.feed.rtsp.connect(self._rtsp)
        self.feed.busy.connect(self._busy)
        self.feed.ended.connect(lambda: self.status.setText(tr("cam_ended")))
        self.feed.url.connect(lambda u: setattr(self, "url", u))
        # the thread holds no reference to the window (a Qt window must never be freed outside the main thread)
        t = threading.Thread(target=_run, args=(self.p, self.feed, self._stop), daemon=True)
        _open[t] = self._stop
        t.start()

    def _show(self, jpg: bytes):
        pm = QPixmap()
        if not pm.loadFromData(jpg):
            return
        self._last = jpg
        self.view.setPixmap(pm.scaled(self.view.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self.save_btn.setEnabled(True)
        self.status.setText(tr("cam_live").format(time.strftime("%H:%M:%S"), network.CAMERA_MAX_S // 60))

    def _failed(self, err: str):
        e = err.lower()
        key = "cam_no_camera" if "no camera" in e else "cam_busy" if "busy" in e else ""
        self.view.setText(tr(key) if key else tr("cam_failed").format(err[:160]))
        self.status.setText(tr("cam_kept").format(os.path.join("~", ".unislicer", f"sdcp_camera_{self.p.host}.json")))

    def _busy(self):
        self.view.setText(tr("cam_busy_wait").format(int(RETRY_S)))
        self.status.setText(tr("cam_busy_at").format(time.strftime("%H:%M:%S")))

    def _rtsp(self, url: str):
        # RTSP: shown here when this build can decode it, and a video player (VLC) is offered as well;
        # "" = it cannot be decoded here: the player only
        if not url:
            self.view.setText(tr("cam_rtsp"))
            self.status.setText(self.url)
        self.player_btn.setVisible(True)

    def _save(self):
        if not self._last:
            return
        name = f"{(self.p.name or self.p.host).replace('/', '-')}_{time.strftime('%Y-%m-%d_%H-%M-%S')}.jpg"
        path, _ = QFileDialog.getSaveFileName(self, tr("cam_save"), os.path.join(os.path.expanduser("~"), "Pictures", name),
                                              "JPEG (*.jpg)")
        if path:
            with open(path, "wb") as f:
                f.write(self._last)

    def closeEvent(self, e):
        self._stop.set()                     # its thread closes the video, then turns it off at the printer
        super().closeEvent(e)
