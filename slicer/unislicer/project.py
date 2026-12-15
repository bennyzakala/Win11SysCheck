"""Project files (.unislicer): models, their placement, support points and settings in one zip."""
from __future__ import annotations

import io
import os
import threading
import time
import json
import zipfile

import numpy as np

from . import __version__
from .mesh import Mesh
from .scene import SceneObject

EXTENSION = ".unislicer"
FORMAT_VERSION = 1


def save(path: str, objects: list[SceneObject], settings_state: dict, plates: list[int] | None = None,
         shown: int = 0, count: int = 0, plate_settings: list | None = None) -> None:
    """Write the project whole or not at all: it goes beside ``path`` first and is put in place when complete
    (a crash during an autosave left a broken project in place of the last good one). ``plates``: the plate
    of each object (the window's plates, Benny 14.12), ``shown`` the plate on screen."""
    part = f"{path}.{os.getpid()}-{threading.get_ident()}.part"     # unique: two windows may save at once
    try:
        _save(part, objects, settings_state, plates, shown, count, plate_settings)
        os.replace(part, path)
        drop_stale_parts(path)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise


def _save(path: str, objects: list[SceneObject], settings_state: dict, plates: list[int] | None = None,
          shown: int = 0, count: int = 0, plate_settings: list | None = None) -> None:
    meshes: dict[int, int] = {}          # id(mesh) -> index, so duplicates share one copy
    entries = []
    # compressed once, quickly: the meshes were packed twice before (savez_compressed inside a deflated zip) at
    # full strength - 24 s for a day's four plates (99 MB), the window frozen meanwhile (15.12); now ~6 s, about
    # the same size. Older UniSlicer versions read it as before.
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for i, o in enumerate(objects):
            key = id(o.mesh)
            if key not in meshes:
                meshes[key] = len(meshes)
                buf = io.BytesIO()
                np.savez(buf, vertices=o.mesh.vertices, faces=o.mesh.faces)
                zf.writestr(f"meshes/{meshes[key]}.npz", buf.getvalue())
            entries.append({
                "name": o.name, "mesh": meshes[key], "x": o.x, "y": o.y,
                "rotation": o.rotation.tolist(), "scale": o.scale.tolist(), "mirror": o.mirror.tolist(),
                "base_rotation": o.base_rotation.tolist(),
                "support_points": None if o.support_points is None else o.support_points.tolist(),
                "drain_holes": o.drain_holes.tolist(), "role": o.role, "z": o.z,
                "direct": o.direct, "material": o.material,
                "regions": [{"name": r.get("name", ""), "shade": r.get("shade", ""),
                             "faces": np.asarray(r["faces"]).tolist()} for r in o.regions],
                "filament": int(o.filament),
                "filament_parts": [{"name": p.get("name", ""), "filament": int(p["filament"]),
                                    "faces": np.asarray(p["faces"]).tolist()} for p in o.filament_parts],
                "fill_cavity": bool(o.fill_cavity), "locked": bool(o.locked), "settings": dict(o.settings),
                "keepout": o.keepout.tolist(), "labels": [dict(lab) for lab in o.labels],
            })
            if plates is not None:
                entries[-1]["plate"] = int(plates[i])
        doc = {"format": FORMAT_VERSION, "generator": f"UniSlicer {__version__}",
               "settings": settings_state, "objects": entries}
        if plates is not None:            # an older UniSlicer reads it too: every model on its one plate
            doc["plates"] = max([int(k) + 1 for k in plates] + [int(shown) + 1, int(count), 1])   # empty ones too
            doc["plate_shown"] = int(shown)
            if plate_settings:                # each plate's own printer, material and settings (Benny 15.12)
                doc["plate_settings"] = [dict(s) if s else None for s in plate_settings]
        zf.writestr("project.json", json.dumps(doc, indent=1, ensure_ascii=False))


def _open_retry(path: str, tries: int = 6, delay: float = 0.25) -> zipfile.ZipFile:
    """Open the project; a file just put in place is held for a moment on Windows (antivirus scanning it:
    "Permission denied" on a lab PC, right after a save), so try again a few times, as replace_retry does."""
    for k in range(tries):
        try:
            return zipfile.ZipFile(path)
        except PermissionError:
            if k == tries - 1:
                raise
            time.sleep(delay)


def load(path: str) -> tuple[list[SceneObject], dict]:
    """Every model of the project (of all its plates) and its settings."""
    objects, state, _plates, _shown = load_book(path)
    return objects, state


def load_book(path: str) -> tuple[list[SceneObject], dict, list[list[SceneObject]], int]:
    """(every model, settings, the models plate by plate, the plate shown when it was saved). A project of
    one plate (or saved before plates): one list."""
    with _open_retry(path) as zf:
        doc = json.loads(zf.read("project.json"))
        if doc.get("format", 0) > FORMAT_VERSION:
            raise ValueError("This project was saved by a newer version of UniSlicer")
        cache: dict[int, Mesh] = {}
        objects = []
        for e in doc["objects"]:
            idx = int(e["mesh"])
            if idx not in cache:
                data = np.load(io.BytesIO(zf.read(f"meshes/{idx}.npz")))
                cache[idx] = Mesh(data["vertices"], data["faces"], e.get("name", ""))
            sp = e.get("support_points")
            objects.append(SceneObject(
                cache[idx], e.get("name", ""), float(e["x"]), float(e["y"]),
                np.array(e["rotation"], dtype=float), np.array(e["scale"], dtype=float),
                np.array(e["base_rotation"], dtype=float), np.array(e.get("mirror", [1, 1, 1]), dtype=float),
                None if sp is None else np.array(sp, dtype=float).reshape(-1, 3),
                np.array(e.get("drain_holes", []), dtype=float).reshape(-1, 6), e.get("role", "model"), float(e.get("z", 0.0)),
                bool(e.get("direct", False)), str(e.get("material", "")),
                [{"name": r.get("name", ""), "shade": r.get("shade", ""), "faces": np.array(r.get("faces", []), dtype=np.int64)}
                 for r in e.get("regions", [])],
                int(e.get("filament", 1) or 1),
                [{"name": p.get("name", ""), "filament": int(p.get("filament", 1)),
                  "faces": np.array(p.get("faces", []), dtype=np.int64)} for p in e.get("filament_parts", [])],
                bool(e.get("fill_cavity", False)), bool(e.get("locked", False)), dict(e.get("settings", {}) or {}),
                np.array(e.get("keepout", []), dtype=float).reshape(-1, 4),
                [dict(lab) for lab in e.get("labels", []) or []]))
    count = max(1, int(doc.get("plates", 1) or 1))
    book = [[] for _ in range(count)]
    for o, e in zip(objects, doc["objects"]):
        k = int(e.get("plate", 0) or 0)
        book[k if 0 <= k < count else 0].append(o)
    shown = int(doc.get("plate_shown", 0) or 0)
    state = dict(doc.get("settings", {}) or {})
    each = doc.get("plate_settings")
    if isinstance(each, list):        # each plate's own printer: handed back with the settings (load_state skips it)
        state["plate_settings"] = (list(each) + [None] * count)[:count]
    return objects, state, book, shown if 0 <= shown < count else 0


def drop_stale_parts(path: str, age: float = 3600.0) -> None:
    """Remove the half-written copies of ``path`` a crash or a power cut left beside it (``<path>.<pid>-<thread>.part``);
    only old ones, as another window may be writing its own right now."""
    import glob
    import time
    for stale in glob.glob(glob.escape(path) + ".*.part"):
        try:
            if time.time() - os.path.getmtime(stale) > age:
                os.remove(stale)
        except OSError:
            pass


def replace_retry(src: str, dst: str, tries: int = 6, delay: float = 0.25) -> bool:
    """Move ``src`` over ``dst``; on Windows a file another program holds for a moment (antivirus,
    OneDrive, a second window) refuses it with WinError 32, so try again a few times. False (and ``src``
    removed) when it stays locked."""
    import time
    for k in range(tries):
        try:
            os.replace(src, dst)
            return True
        except PermissionError:
            if k == tries - 1:
                break
            time.sleep(delay)
    try:
        os.remove(src)
    except OSError:
        pass
    return False
