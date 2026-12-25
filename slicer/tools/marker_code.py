"""A fingerprint of the files UniSlicer Marker is made of: the build stamps it, and the Marker offers an update only when
the published one differs."""
import hashlib
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = ("run_marker.py", "packaging/marker.iss", "packaging/marker.ico", "unislicer/marker.py",
         "unislicer/gui/marker_window.py",
         "unislicer/history.py", "unislicer/plate_views.py", "unislicer/sent_plates.py", "unislicer/print_watch.py",
         "unislicer/zoe.py", "unislicer/gui/history_dialog.py", "unislicer/gui/results_dialog.py")


def code() -> str:
    h = hashlib.sha256()
    for name in FILES:
        with open(os.path.join(ROOT, *name.split("/")), "rb") as fh:
            h.update(fh.read().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]
