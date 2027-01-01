"""Opening models in GrabCAD Print (Stratasys): one 3MF per model, handed to the installed program.

Seen in GrabCAD Print 1.118 (26.12): it lays each file out on the tray by itself whatever its coordinates, and
does not take a shade from the file, so each part is written as its own body for the shade to be picked there.
Started together with a file it chooses no printer at all; started empty it goes to the printer it had last
(1.1), so it is started empty, on the printer that was asked for, and the files follow.
Nothing here speaks to a printer; printing is started by a person in GrabCAD Print."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time

import numpy as np

from . import dental_shades
from .mesh import Mesh, save_stl

KEEP_DAYS = 14
EXE = "GrabCADPrint.exe"


def program() -> str | None:
    """The installed GrabCAD Print, or None."""
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        root = os.environ.get(var)
        if root:
            path = os.path.join(root, "Stratasys", "GrabCADPrint", EXE)
            if os.path.isfile(path):
                return path
    return None


def bodies(name: str, mesh: Mesh, material: str, regions: list) -> list[tuple[str, Mesh, str, str]]:
    """The model as separate bodies [(name, mesh, shade, kind)], one for each shade: kind is gingiva, tooth or
    "" (a model without regions). Faces in no region are a body of their own."""
    if not regions:
        found = dental_shades.find(material)
        return [(name, mesh, material, found.kind if found else "")]
    groups: dict = {}
    left = np.ones(len(mesh.faces), dtype=bool)
    for r in regions:
        faces = np.asarray(r["faces"], dtype=np.int64)
        left[faces] = False
        found = dental_shades.find(r["shade"])
        kind = found.kind if found else ("gingiva" if r["name"] == "Gingiva" else "tooth")
        groups.setdefault((kind, r["shade"]), []).append(faces)
    if left.any():
        found = dental_shades.find(material)
        groups.setdefault((found.kind if found else "", material), []).append(np.flatnonzero(left))
    words = {"gingiva": "Gingiva", "tooth": "Teeth", "": "Part"}
    out = []
    for (kind, shade), faces in sorted(groups.items(), key=lambda g: (g[0][0] != "gingiva", g[0][0] != "tooth")):
        f = mesh.faces[np.sort(np.concatenate(faces))]
        used, inverse = np.unique(f, return_inverse=True)
        label = words[kind] + (f" {shade}" if shade else "")
        out.append((label, Mesh(mesh.vertices[used], inverse.reshape(-1, 3), label), shade, kind))
    return out


def safe_name(name: str, taken: set) -> str:
    """A file name of its own for the model."""
    stem = re.sub(r"\.(stl|3mf|obj|ply)$", "", name or "", flags=re.I)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem).strip(" .")[:100] or "model"
    out, n = stem, 1
    while out.lower() in taken:
        n += 1
        out = f"{stem} ({n})"
    taken.add(out.lower())
    return out


def write(folder: str, models: list) -> list[str]:
    """One file per model into ``folder`` (3MF, or STL for one without a shade); ``models`` = [(name, bodies)]."""
    from .vector_formats import write_3mf
    os.makedirs(folder, exist_ok=True)
    taken: set = set()
    paths = []
    for name, parts in models:
        title = safe_name(name, taken)
        if len(parts) == 1 and not parts[0][2]:        # no shade: an STL, which it shows in its own colour for a
            path = os.path.join(folder, title + ".stl")  # model (the same part in a 3MF is light blue there, 1.1)
            save_stl(parts[0][1], path)
            paths.append(path)
            continue
        colors = {s: dental_shades.hex_color(s) for _n, _m, s, _k in parts if dental_shades.find(s)}
        path = os.path.join(folder, title + ".3mf")
        write_3mf(path, [(n, m, s) for n, m, s, _k in parts], colors, {"Title": title})
        paths.append(path)
    return paths


def new_folder(root: str) -> str:
    """A folder of its own for this opening; our own ones older than KEEP_DAYS are removed."""
    os.makedirs(root, exist_ok=True)
    for old in os.listdir(root):
        path = os.path.join(root, old)
        try:
            if re.fullmatch(r"\d{8}-\d{6}(-\d+)?", old) and time.time() - os.path.getmtime(path) > KEEP_DAYS * 86400:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path, n = os.path.join(root, stamp), 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(root, f"{stamp}-{n}")
    os.makedirs(path)
    return path


def running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {EXE}", "/NH"], capture_output=True, text=True,
                             timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return EXE.lower() in out.lower()


def _log_path() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "Stratasys", "logs", "GrabCADPrint", "print.log")


def _config_path() -> str:
    return os.path.join(os.environ.get("APPDATA", ""), "Stratasys", "GrabCADPrint", "GCPrint", "user_config.json")


def _printers_path() -> str:
    return os.path.join(os.environ.get("ProgramData", ""), "Stratasys", "GrabCADPrint", "GCPrintServer",
                        "PrinterService", "printers.json")


def printers(path: str | None = None) -> list[dict]:
    """The J5 printers GrabCAD Print knows on this computer: [{"id", "host", "name"}] (read from its own list)."""
    try:
        with open(path or _printers_path(), encoding="utf-8-sig") as fh:
            found = json.load(fh)
        out = [{"id": str(v.get("uniqueId") or ""), "host": str(v.get("ipAddress") or ""),
                "name": str(v.get("name") or v.get("model") or "")}
               for v in found.values() if re.search(r"\bJ5", f"{v.get('model')} {v.get('name')}")]
    except (OSError, ValueError, AttributeError):
        return []
    return [p for p in out if p["id"]]


_LAST = re.compile(r'("lastSelectedPrinter"\s*:\s*)"([^"\\]*)"')


def last_printer(path: str | None = None) -> str:
    """The id of the printer chosen in GrabCAD Print now (or last, when it is closed); "" = not known."""
    try:
        with open(path or _config_path(), encoding="utf-8-sig") as fh:
            found = _LAST.search(fh.read())
    except (OSError, ValueError):
        return ""
    return found.group(2) if found else ""


def choose_printer(printer: str, path: str | None = None) -> bool:
    """Make ``printer`` the one GrabCAD Print starts on; only while it is closed. Nothing else in its settings is
    touched, and a file that is not as expected is left alone."""
    path = path or _config_path()
    if not re.fullmatch(r"[\w-]+", printer or ""):
        return False
    if last_printer(path) == printer:
        return True
    tmp = path + ".unislicer"
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()
        before = json.loads(text.lstrip("\ufeff"))
        new, n = _LAST.subn(lambda m: f'{m.group(1)}"{printer}"', text, count=1)
        if not n or json.loads(new.lstrip("\ufeff")) != {**before, "lastSelectedPrinter": printer}:
            return False
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(new)
        os.replace(tmp, path)
    except (OSError, ValueError, TypeError):
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    return True


def _since(path: str, start: int) -> bytes:
    """What GrabCAD Print wrote in its own log since ``start`` (bytes)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(start if os.path.getsize(path) >= start else 0)       # a new log was started meanwhile
            return fh.read()
    except OSError:
        return b""


_OPENED = re.compile(rb"Finished command in \d+ms: open_files")
_BUSY = re.compile(rb"Could not start commands\.handle_files")
_FAILED = re.compile(rb"Could not open files")
_ON_PRINTER = re.compile(rb"Finished command in \d+ms: select_last_printer")
_NO_PRINTER = re.compile(rb'Completed "start printer poller')


def _call(exe: str, *args):
    return subprocess.Popen([exe, *args], cwd=os.path.dirname(exe) or None, close_fds=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))


def open_files(exe: str, paths: list[str], progress=None, cancelled=None, wait: float = 60.0,
               cold_wait: float = 180.0, log: str | None = None, poll: float = 0.25, printer: str = "",
               settle: float = 2.0) -> int:
    """Hand the files to GrabCAD Print one after another and return how many it was seen to open. ``printer`` = the
    one to start on (an open GrabCAD Print keeps the printer chosen in it). It takes one file a call, loses a file
    handed over while another is still being opened (26.12) and refuses one while a printer is being chosen (31.12:
    three of five never arrived): each waits for the one before, and a refused one is handed over again. When a
    file is neither opened nor refused the rest are not sent."""
    log = _log_path() if log is None else log

    def size() -> int:
        return os.path.getsize(log) if os.path.exists(log) else 0

    def pause():
        if cancelled and cancelled():
            raise InterruptedError
        time.sleep(poll)
    if progress:
        progress("grabcad", 0.0)
    if not running():
        if printer:
            choose_printer(printer)
        start = size()
        _call(exe)
        end, quiet = time.monotonic() + cold_wait, None
        while True:
            text = _since(log, start)
            if _ON_PRINTER.search(text):
                break
            if _NO_PRINTER.search(text) and b"Triggering SelectLastPrinter" not in text:
                quiet = quiet or time.monotonic() + settle       # it had no printer to go to
                if time.monotonic() > quiet:
                    break
            if time.monotonic() > end:
                return 0
            pause()
    opened = 0
    for n, path in enumerate(paths):
        if cancelled and cancelled():
            raise InterruptedError
        if progress:
            progress("grabcad", n / len(paths))
        end = time.monotonic() + wait
        start = size()
        proc = _call(exe, f"--project={path}")
        while True:
            text = _since(log, start)
            if _OPENED.search(text):
                opened += 1
                break
            if _FAILED.search(text):
                break                                  # this one it cannot read; the others still go
            if time.monotonic() > end:
                return opened
            if _BUSY.search(text):                     # it was busy: again, when it may be done
                again = time.monotonic() + settle
                while time.monotonic() < again:
                    pause()
                start = size()
                proc = _call(exe, f"--project={path}")
            pause()
        while proc.poll() is None and time.monotonic() < end:    # the call that handed it over ends
            pause()
    if progress:
        progress("grabcad", 1.0)
    return opened
