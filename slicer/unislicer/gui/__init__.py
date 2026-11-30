import os as _os

if _os.environ.get("UNISLICER_ISOLATED_SETTINGS") and _os.environ.get("HOME"):
    # tests: every run keeps its window settings in its own HOME, as on Linux - on Windows QSettings writes the
    # registry, shared by every test, so one test's choice (e.g. island pillars on) leaked into the next
    from PySide6.QtCore import QSettings as _QSettings
    _QSettings.setDefaultFormat(_QSettings.IniFormat)
    _QSettings.setPath(_QSettings.IniFormat, _QSettings.UserScope, _os.path.join(_os.environ["HOME"], ".config"))
