"""Application bootstrap."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import weakref

from PySide6.QtCore import QEventLoop, QSettings, Qt, QTimer
from PySide6.QtWidgets import QApplication

from . import i18n, theme
from .main_window import SETTINGS_ORG, MainWindow
from .viewer import Viewer


def _trace(msg: str) -> None:
    if SMOKE:
        print(f"[smoke] {msg}", file=sys.stderr, flush=True)


SMOKE = bool(os.environ.get("UNISLICER_SMOKE_TEST"))


def default_language() -> str:
    """The system language when UniSlicer has it (Hebrew, Russian, Arabic), otherwise English; the installer
    stores an explicit choice."""
    from PySide6.QtCore import QLocale
    return {QLocale.Hebrew: "he", QLocale.Russian: "ru", QLocale.Arabic: "ar"}.get(QLocale.system().language(), "en")


RESUME_AGAIN_S = 120        # a restart that stops drawing sooner than this is not tried on the graphics card again


def _relaunch_with_software_opengl(resume: bool = False) -> int:
    """Restart the app using Qt's bundled software renderer (opengl32sw.dll on Windows); with ``resume`` it opens
    the plate that was on the screen."""
    from .gl_platform import SOFTWARE_ENV
    env = dict(os.environ, **SOFTWARE_ENV)
    cmd = [sys.executable] + (sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv)
    if resume:
        env["UNISLICER_RESUME"] = "1"
        cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else sys.argv[:1])
    _trace(f"OpenGL 3.3 unavailable, relaunching with software rendering: {cmd}")
    return subprocess.call(cmd, env=env)


def _relaunch_resuming() -> int:
    """The 3D view stopped drawing in a program that had drawn: a fresh start on the graphics card, which opens
    the plate that was on the screen. It does not count as a failed start: a second theme change went on from
    there to the software drawing."""
    env = dict(os.environ, UNISLICER_RESUME="1")
    env.pop("UNISLICER_GL_RETRY", None)
    # without the files it was started with: their models are on the saved plate
    cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else sys.argv[:1])
    _trace(f"the 3D view stopped drawing, starting again: {cmd}")
    return subprocess.call(cmd, env=env)


def _relaunch_with_gpu_again() -> int:
    """The graphics driver gave no usable OpenGL context this time (it happens to a program started by the
    installer, with its elevated rights, or while the driver is busy): try the graphics card once more in a
    fresh process before settling for the slow software renderer."""
    env = dict(os.environ, UNISLICER_GL_RETRY="1")
    cmd = [sys.executable] + (sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv)
    _trace(f"OpenGL context failed, retrying the graphics card: {cmd}")
    return subprocess.call(cmd, env=env)


_MUTEX = None


def _hold_app_mutex() -> None:
    """Windows: a named mutex the installer checks, so it can ask to close UniSlicer before updating."""
    global _MUTEX
    if sys.platform == "win32" and _MUTEX is None:
        try:
            import ctypes
            _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "UniSlicerAppMutex")
        except Exception:
            pass


def release_app_mutex() -> None:
    """Let go of the mutex before the program closes for an update, so the installer goes on at once."""
    global _MUTEX
    if sys.platform == "win32" and _MUTEX:
        try:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(_MUTEX)
        except Exception:
            pass
    _MUTEX = None


SERVER_NAME = "UniSlicer-open-" + (os.environ.get("USERNAME") or os.environ.get("USER") or "user")
if os.environ.get("UNISLICER_ISOLATED_SETTINGS") and os.environ.get("HOME"):
    # tests: a name of their own, so a test's "Open with UniSlicer" never reaches a UniSlicer open on the same PC
    import zlib as _zlib
    SERVER_NAME += "-test-%08x" % _zlib.crc32(os.environ["HOME"].encode("utf-8"))


def _hand_to_running(paths: list[str]) -> bool:
    """'Open with UniSlicer' / 'Send to' while UniSlicer is open: give the files to that window."""
    import json
    from PySide6.QtNetwork import QLocalSocket
    sock = QLocalSocket()
    sock.connectToServer(SERVER_NAME)
    if not sock.waitForConnected(400):
        return False
    # one line of JSON; the running UniSlicer answers "ok" once it has the files (Windows pipes can drop data
    # that is still in flight when the sender hangs up, so wait for the answer before disconnecting)
    # a link from ZOE (unislicer://open?req=...) is handed on as it is, a file by its full path
    sock.write(json.dumps([p if str(p).lower().startswith("unislicer:") else os.path.abspath(p)
                           for p in paths]).encode("utf-8") + b"\n")
    sock.flush()
    sock.waitForBytesWritten(2000)
    ok = sock.waitForReadyRead(5000) and bytes(sock.readAll()).strip().startswith(b"ok")
    sock.disconnectFromServer()
    return ok


def _listen_for_files(app, window_getter):
    """Receive files from later 'Open with' launches and add them to the open plate."""
    import json
    from PySide6.QtNetwork import QLocalServer
    QLocalServer.removeServer(SERVER_NAME)
    server = QLocalServer(app)
    if not server.listen(SERVER_NAME):
        return None

    def on_connection():
        sock = server.nextPendingConnection()
        if sock is None:
            return
        buf = bytearray()

        def read():
            buf.extend(bytes(sock.readAll()))
            if b"\n" not in buf:
                return                                # the rest of the line is still coming
            line = bytes(buf).split(b"\n", 1)[0]
            buf.clear()
            try:
                paths = [p for p in json.loads(line.decode("utf-8")) if isinstance(p, str)]
            except ValueError:
                paths = []
            sock.write(b"ok\n")
            sock.flush()
            win = window_getter()
            links = [p for p in paths if p.lower().startswith("unislicer:")]
            files = [p for p in paths if p not in links]
            if files and win is not None:
                QTimer.singleShot(0, lambda: win.import_from_cad(files))
            for link in links[:1]:                    # ZOE's "open in UniSlicer"
                if win is not None:
                    QTimer.singleShot(0, lambda link=link: win.open_zoe_request(link))
        sock.readyRead.connect(read)
        sock.disconnected.connect(sock.deleteLater)
    server.newConnection.connect(on_connection)
    return server


def run(paths: list[str] | None = None) -> int:
    _hold_app_mutex()
    if SMOKE:
        import faulthandler
        faulthandler.dump_traceback_later(45, exit=True)  # print where it is stuck, then exit
        _trace("starting")
    Viewer.configure_default_format()
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication.instance() or QApplication(sys.argv)
    if paths and not SMOKE and _hand_to_running(paths):
        return 0                                   # the running UniSlicer took the files
    app.setApplicationName("UniSlicer")
    app.setOrganizationName(SETTINGS_ORG)
    store = QSettings(QSettings.defaultFormat(), QSettings.UserScope, SETTINGS_ORG, SETTINGS_ORG)
    theme.set_theme(str(store.value("theme", "dark")), str(store.value("logo_file", "")))
    theme.apply(app)
    app.setWindowIcon(theme.app_icon())
    _trace(f"QApplication ready, platform={app.platformName()}")
    from .crash_dialog import CrashReporter
    reporter = CrashReporter(lambda: state["window"], app)
    previous_crash = reporter.install()          # catches every error from here on and explains it
    reporter.reported.connect(lambda d: state["window"] is not None and state["window"].on_crash_reported(d))

    # safe mode after a native crash: do less of whatever crashed, so the machine never hits it again. The
    # area is keyed off the diagnosed top frame (what the user sees as "Where"), not the whole dump - the
    # remote and worker threads show in every dump, so matching the whole stack would misfire.
    from .. import parallel
    def _native_crash_in(d, module: str) -> bool:
        if d is None or getattr(d, "error", "") != "Fatal error (native crash)":
            return False
        return module in str(getattr(d, "where", ""))
    # 1) worker-process path (prepare / slicing on a heavy plate): cap the worker count.
    SAFE_WORKERS = 2                                     # fewer cores: much less memory in flight, most of the speed
    crashed_in_workers = _native_crash_in(previous_crash, "parallel.py")
    if crashed_in_workers:
        store.setValue("safe_workers", str(SAFE_WORKERS))
    try:
        cap = int(store.value("safe_workers", "0"))
    except (TypeError, ValueError):
        cap = 0
    if cap > 0:
        parallel.set_safe_cap(cap)

    state = {"window": None, "software_gl": False, "retry_gpu": False, "resume": False, "drawn": False,
             "switched": False}
    resumed_at = time.monotonic() if os.environ.get("UNISLICER_RESUME") else None
    can_fall_back = sys.platform == "win32" and not os.environ.get("UNISLICER_SOFTWARE_GL")

    def on_gl_failed(viewer):
        # No usable OpenGL 3.3 context: restart once on the graphics card, then on Qt's software renderer.
        win = state["window"]
        if win is None or viewer is not win.viewer:
            return                                # a window being replaced: nobody looks at it any more
        if can_fall_back and not state["software_gl"] and not state["retry_gpu"] and not state["resume"]:
            if state["drawn"] or getattr(viewer, "drawn", False):
                state["resume"] = True            # the card works: a fresh process, with the same plate
                # (a theme or language switch is the user's own doing, so it cannot go round by itself: always the
                # graphics card again - at Benny's home the software drawing was the white window, 24.12)
                if not state["switched"] and resumed_at is not None and time.monotonic() - resumed_at < RESUME_AGAIN_S:
                    state["software_gl"] = True   # that fresh process stopped too: not round and round for ever
            elif not os.environ.get("UNISLICER_GL_RETRY"):
                state["retry_gpu"] = True         # first: the graphics card again, in a fresh process
            else:
                state["software_gl"] = True       # it failed twice: the software renderer
            QTimer.singleShot(0, app.quit)

    def open_window(objects=None, old=None):
        """The main window; ``old`` = the window it replaces (language / theme switch): the new one is built
        while the old one stays on the screen, takes over its plate, supports, view and history, shows in
        its place, and only then the old one closes - no empty moment, nothing built again."""
        i18n.set_language(store.value("language", default_language()))
        direction = Qt.RightToLeft if i18n.is_rtl() else Qt.LeftToRight
        carry = None
        if old is not None:
            carry = old.handover()
            carry["direction"] = direction
            old._sup_pending.clear()                   # the new window builds what is still missing
        else:
            app.setLayoutDirection(direction)
        _trace("creating main window")
        win = MainWindow(objects, carry=carry)
        # through ``state``: a signal holding its own window kept every replaced window in the memory
        win.languageSwitchRequested.connect(lambda code: switch_language(state["window"], code))
        win.themeChangeRequested.connect(lambda name, logo: switch_theme(state["window"], name, logo))
        win.viewer.glFailed.connect(lambda _message, v=weakref.ref(win.viewer): on_gl_failed(v()))
        theme.decorate(win)
        if old is not None:
            state["switched"] = True
            state["drawn"] = state["drawn"] or getattr(old.viewer, "drawn", False)
        state["window"] = win
        if carry is not None and carry.get("maximized"):
            win.showMaximized()
        else:
            win.show()
        if old is not None:
            # the new window is drawn before the old one closes: closing waits for the old one's background work,
            # and until then the new window stood empty - white (Benny 24.12)
            old.being_replaced()
            for _ in range(3):
                app.processEvents(QEventLoop.ExcludeUserInputEvents)
            old.close()
            old.release()                              # its plate data is the new window's now: let it go
            old.deleteLater()                          # a closed window stayed in memory (~1 GB a full plate)
            app.setLayoutDirection(direction)          # dialogs from now on (the new window has its own)
        _trace("main window shown")
        return win

    def switch_theme(win, name, logo):
        # every widget reads the theme colours when it is built, so rebuild the window (models are kept)
        store.setValue("theme", name)
        store.setValue("logo_file", logo)
        theme.set_theme(name, logo)
        theme.apply(app)
        open_window(win.objects, old=win)

    def switch_language(win, code):
        if code == i18n.LANG:
            return
        store.setValue("language", code)
        open_window(win.objects, old=win)

    win = open_window()
    state["file_server"] = _listen_for_files(app, lambda: state["window"])     # kept alive with the app
    links = [p for p in paths or [] if str(p).lower().startswith("unislicer:")]
    paths = [p for p in paths or [] if p not in links]
    if links:                                         # started by ZOE's "open in UniSlicer"
        QTimer.singleShot(600, lambda: win.open_zoe_request(links[0]))
    if paths:
        win.load_files(paths)
    elif not SMOKE and not links:
        QTimer.singleShot(400, win.offer_recovery)      # plate from autosave after a crash
    if previous_crash is not None and not SMOKE:
        reporter.show_previous(previous_crash)          # the last run closed suddenly: say why
    if crashed_in_workers and not SMOKE and win is not None:
        win.note_safe_mode()                            # tell them prepare now runs on fewer cores, and how to undo
    if SMOKE:
        QTimer.singleShot(0, lambda: _trace("event loop running"))
        QTimer.singleShot(4000, app.quit)  # used by the build pipeline to check the app starts
    code = app.exec()
    try:                                           # no worker process outlives the program
        from .. import parallel
        parallel.terminate(final=True)
    except Exception:
        pass
    reporter.uninstall()
    _trace(f"exited with {code}")
    if state["resume"]:
        saved = state["window"].save_for_restart()
        state["window"].close()
        if saved:
            store.setValue("autosave_clean", "false")      # closing wrote "nothing to recover"
            store.sync()
        return _relaunch_with_software_opengl(resume=True) if state["software_gl"] else _relaunch_resuming()
    if state["retry_gpu"]:
        state["window"].close()
        return _relaunch_with_gpu_again()
    if state["software_gl"]:
        state["window"].close()
        return _relaunch_with_software_opengl()
    return code
