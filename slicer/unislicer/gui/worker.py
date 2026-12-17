"""Background slicing / export so the UI stays responsive."""
from __future__ import annotations

import sys
import traceback

from PySide6.QtCore import QThread, Signal


_RUNNING: set = set()

# set while the user turns, pans or zooms the 3D view: background analyses (picking tables, collision maps,
# the assistant's orientation check) wait between their steps, so the view keeps its frames - right after
# models were opened they made turning the plate stutter
import threading as _threading  # noqa: E402
VIEW_BUSY = _threading.Event()


def yield_to_view(limit: float = 10.0) -> None:
    """Wait (up to ``limit`` s) while the view is being moved. Called from background threads only."""
    if not VIEW_BUSY.is_set() or _threading.current_thread() is _threading.main_thread():
        return
    import time
    end = time.monotonic() + limit
    while VIEW_BUSY.is_set() and time.monotonic() < end:
        time.sleep(0.02)


def _wait_all_at_exit():
    """A thread still running when the program ends makes Qt abort ("QThread: Destroyed while thread is still
    running"): ask every background task to stop and let it finish first."""
    for t in list(_RUNNING):
        try:
            t.cancel()
            t.wait(10000)
        except RuntimeError:                 # its Qt object is already gone
            pass


import atexit as _atexit  # noqa: E402
_atexit.register(_wait_all_at_exit)


def _disconnect_all(*signals) -> None:
    """Every slot of these signals let go; quiet when a signal has none (PySide warns then)."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        for sig in signals:
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass


class Task(QThread):
    progress = Signal(str, float)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn
        self._cancel = False
        self.started.connect(lambda: _RUNNING.add(self))
        self.finished.connect(self._let_go)

    def _let_go(self):
        """Done: its slots are let go. A task lives on as a child of the window, and the slots kept what they
        closed over - a day's work kept every slice, its job and its models (Benny 17.12: 3.7 GB with the plate
        empty). The succeeded / failed slots have run by now (queued before this); the finished ones run next."""
        _RUNNING.discard(self)
        _disconnect_all(self.progress, self.succeeded, self.failed)

    def start(self, *a, **k):
        _RUNNING.add(self)                   # counted from the moment it is asked to start
        super().start(*a, **k)

    def cancel(self):
        self._cancel = True

    def cancelled(self) -> bool:
        return self._cancel

    def run(self):
        fn, self._fn = self._fn, None           # the work (and the plate it captured) is let go when done
        try:
            result = fn(lambda stage, f: self.progress.emit(stage, float(f)), self.cancelled)
        except InterruptedError:
            self.failed.emit("")
            return
        except Exception as exc:  # report to the UI instead of crashing the thread
            if sys.stderr is not None:          # the windowed Windows build has no console
                traceback.print_exc()
            try:                                 # the assistant keeps a record of background failures too
                from .. import diagnose
                diagnose.CrashLog().record(diagnose.diagnose(exc))
            except Exception:
                pass
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        if not self._cancel:
            self.succeeded.emit(result)
