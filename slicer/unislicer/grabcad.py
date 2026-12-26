"""Opening models in GrabCAD Print (Stratasys): one 3MF per model, handed to the installed program.

Seen in GrabCAD Print 1.118 (26.12): it lays each file out on the tray by itself whatever its coordinates, and
does not take a shade from the file, so each part is written as its own body for the shade to be picked there.
Nothing here speaks to a printer; printing is started by a person in GrabCAD Print."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time

import numpy as np

from . import dental_shades
from .mesh import Mesh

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
    """One 3MF per model into ``folder``; ``models`` = [(name, bodies)]."""
    from .vector_formats import write_3mf
    os.makedirs(folder, exist_ok=True)
    taken: set = set()
    paths = []
    for name, parts in models:
        title = safe_name(name, taken)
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


def _running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {EXE}", "/NH"], capture_output=True, text=True,
                             timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return EXE.lower() in out.lower()


def _log_path() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "Stratasys", "logs", "GrabCADPrint", "print.log")


def _opened_count(path: str, start: int) -> int:
    """How many files GrabCAD Print finished opening since ``start`` (bytes into its own log)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(start if os.path.getsize(path) >= start else 0)       # a new log was started meanwhile
            text = fh.read()
    except OSError:
        return 0
    return len(re.findall(rb"Finished command in \d+ms: open_files", text))


def open_files(exe: str, paths: list[str], progress=None, cancelled=None, wait: float = 60.0,
               cold_wait: float = 180.0, log: str | None = None, poll: float = 0.25) -> int:
    """Hand the files to GrabCAD Print one after another and return how many it was seen to open. It takes one
    file a call, and loses a file handed over while another is still being opened (both tried 26.12), so each
    waits for the one before; when a file is not seen to open the rest are not sent."""
    log = _log_path() if log is None else log
    running = _running()
    for n, path in enumerate(paths):
        if cancelled and cancelled():
            raise InterruptedError
        if progress:
            progress("grabcad", n / len(paths))
        start = os.path.getsize(log) if os.path.exists(log) else 0
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen([exe, f"--project={path}"], cwd=os.path.dirname(exe) or None, close_fds=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=flags)
        end = time.monotonic() + (wait if running else cold_wait)
        while not _opened_count(log, start):
            if cancelled and cancelled():
                raise InterruptedError
            if time.monotonic() > end:
                return n
            time.sleep(poll)
        while running and proc.poll() is None and time.monotonic() < end:    # the call that handed it over ends
            time.sleep(poll)
        running = True
    if progress:
        progress("grabcad", 1.0)
    return len(paths)
