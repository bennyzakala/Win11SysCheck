"""Which OpenGL the 3D view draws with, and what happened when it could not (Benny's home computer, 24.12: every
theme change ended in a restart, and the second one in a dead window)."""
from __future__ import annotations

import os
import sys
import time

LOG_NAME = "graphics.log"
MAX_BYTES = 200_000

# Qt's software renderer (Mesa's llvmpipe) draws all that 3.3 asks for, but offers 3.0 unless told so
SOFTWARE_ENV = {"QT_OPENGL": "software", "UNISLICER_SOFTWARE_GL": "1",
                "MESA_GL_VERSION_OVERRIDE": "3.3", "MESA_GLSL_VERSION_OVERRIDE": "330"}


def use_software_library() -> bool:
    """Drawing in software: PyOpenGL must call Qt's own renderer (opengl32sw.dll). It called the system's
    opengl32.dll, which knows nothing of that context - so the software drawing never drew anything."""
    if sys.platform != "win32" or os.environ.get("QT_OPENGL") != "software":
        return False
    try:
        import ctypes

        import OpenGL.platform as platform
        import PySide6
        dll = ctypes.WinDLL(os.path.join(os.path.dirname(PySide6.__file__), "opengl32sw.dll"))
        held = platform.PLATFORM.__dict__
        for name in ("getExtensionProcedure", "GetCurrentContext", "CurrentContextIsValid"):
            held.pop(name, None)                   # worked out from the system's library: found again
        for name in ("GL", "OpenGL", "WGL"):
            held[name] = dll
        for name in ("GetCurrentContext", "CurrentContextIsValid"):
            if name in platform.__dict__:
                setattr(platform, name, getattr(platform.PLATFORM, name))
        return True
    except Exception as exc:
        note("software drawing library", exc)
        return False


def note(what: str, exc: object = "", extra: str = "") -> None:
    """One line in ~/.unislicer/graphics.log: the installed program has no console, so the reason was lost."""
    try:
        import traceback

        from .. import __version__, profiles
        text = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {__version__} {what}: {exc} {extra}".rstrip() + "\n"
        if isinstance(exc, BaseException) and exc.__traceback__ is not None:
            text += "".join("    " + line for line in traceback.format_tb(exc.__traceback__)[-4:])
        os.makedirs(profiles.USER_DIR, exist_ok=True)
        path = os.path.join(profiles.USER_DIR, LOG_NAME)
        if os.path.exists(path) and os.path.getsize(path) > MAX_BYTES:
            os.replace(path, path + ".old")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    except Exception:
        pass
