#!/usr/bin/env python3
"""UniSlicer Marker: marks which prints failed, for the person who takes them off the printers. Entry point of
UniSlicerMarker.exe; see unislicer/marker.py."""
import multiprocessing
import os
import sys
import tempfile

if __name__ == "__main__":
    multiprocessing.freeze_support()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if sys.stdout is None or sys.stderr is None:           # no console: what goes wrong is in a file
    _log = open(os.path.join(tempfile.gettempdir(), "unislicer_marker.log"), "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

if __name__ == "__main__":
    from unislicer.gui.marker_window import run
    sys.exit(run())
