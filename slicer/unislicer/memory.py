"""Giving memory back to the system.

Python and numpy free memory into the C runtime's heap, which keeps much of it for later instead of handing it
back: after a plate was sliced and cleared, ~900 MB stayed "in use" in Task Manager that nothing held any more
(asked to give it back, the program went from 1.9 GB to 1.0 GB). The caches of a plate that is gone are
cleared, and the heap is asked to return what is free."""
from __future__ import annotations

import ctypes
import gc
import sys


def forget_plate_caches() -> None:
    """The work kept for parts no longer on the plate: ray casters, support structures, slice results."""
    from . import sla, sla_supports
    with sla_supports._MEMO_LOCK:
        sla_supports._CASTERS.clear()
        sla_supports._STRUCTURES.clear()
        sla_supports._OUTLINES.clear()
    sla.clear_cache()


def what_is_kept() -> dict:
    """What the program still holds, in numbers only (no names): meshes and slices alive, their MB, and the
    caches - to see after New project what did not go (~2 GB stayed after a morning's work, lab 22.12)."""
    import numpy as np

    from . import sla, sla_supports
    from .mesh import Mesh
    seen, size, meshes, jobs, arrays = set(), 0, 0, 0, 0
    for o in gc.get_objects():
        t = type(o)
        if t is Mesh:
            meshes += 1
            for v in list(o.__dict__.values()):
                if isinstance(v, np.ndarray) and id(v) not in seen:
                    seen.add(id(v))
                    size += v.nbytes
        elif t is sla.SlaJob:
            jobs += 1
    return {"meshes": meshes, "mesh_mb": size >> 20, "slices": jobs, "casters": len(sla_supports._CASTERS),
            "structures": len(sla_supports._STRUCTURES), "outlines": len(sla_supports._OUTLINES),
            "slice_cache": len(sla._cache)}


def note_kept(folder: str, **more) -> None:
    """One line of ``what_is_kept`` in the folder's memory.jsonl (the last ~200 KB). Never fails."""
    import json
    import os
    import time
    try:
        from . import __version__
        line = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), **more, **what_is_kept(), "version": __version__}
        path = os.path.join(folder, "memory.jsonl")
        if os.path.exists(path) and os.path.getsize(path) > 200_000:
            os.replace(path, path + ".old")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
    except Exception:
        pass


def give_back() -> None:
    """Return the heap's free memory to the system (cheap: tens of ms). Never fails."""
    try:
        gc.collect()
        if sys.platform == "win32":
            for lib in ("ucrtbase", "msvcrt"):
                try:
                    getattr(ctypes.cdll, lib)._heapmin()
                    break
                except Exception:
                    continue
        elif sys.platform.startswith("linux"):
            ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass
