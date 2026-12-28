"""What the window needs to know about a model before it can show it, worked out ahead of time in a worker process: is
it closed, its volume, its type, its outline from above, its collision map, its light copy for a view that moves.
A plate shown for the first time after opening a project worked all of it out at once, on the window's thread: ~5 s for
a full XL plate (Benny 28.12: the work gets heavy with several plates)."""
from __future__ import annotations

import numpy as np

from .mesh import Mesh

MEMOS = ("_horseshoe", "_kind", "_solid")


def outline_job(mesh, matrix, name: str) -> tuple:
    """(a model's outline as it stands now, what its type was told by) for the layout after loading."""
    from . import dental_cad, layout
    shape = layout.footprint_job(mesh, matrix)
    try:
        dental_cad.model_type_of(name, mesh)
    except Exception:
        pass
    return shape, {k: mesh.__dict__[k][1] for k in MEMOS if k in mesh.__dict__}


def job(vertices, faces, name: str, world, placed, light: int) -> dict:
    """``world``: the model's place on its plate; ``placed``: the same raised onto its supports, as it is drawn;
    ``light``: triangles of the light copy."""
    from . import collision, dental_cad, layout
    from .mesh_tools import defect_edges
    m = Mesh(vertices, faces, name)
    out = {"watertight": m.is_watertight(), "volume": m.volume(), "areas": m.face_areas(),
           "footprint": layout.footprint_job(m, world), "defects": defect_edges(m)}
    small = m.decimated(light)
    out["light"] = None if small is m else (small.vertices, small.faces)
    try:
        dental_cad.model_type_of(name, m)
        dental_cad.kind_of(name, m)
    except Exception:
        pass
    out["memos"] = {k: m.__dict__[k][1] for k in MEMOS if k in m.__dict__}
    placed = np.asarray(placed, dtype=np.float64)
    out["map"] = collision.ColumnMap(m.transform(placed))
    return out


def keep(o, res: dict, light: int) -> None:
    """The answers of ``job`` put where the window looks for them; what is known already stays."""
    from . import layout
    m = o.mesh
    if m._watertight is None:
        m._watertight = res["watertight"]
    if m._volume is None:
        m._volume = res["volume"]
    if m.__dict__.get("_areas") is None:
        m._areas = res["areas"]
    if m.__dict__.get("_defects") is None:
        m.__dict__["_defects"] = (m.vertices, m.faces, res["defects"])
    if res["light"] is not None and not m.has_decimated(light):
        m.__dict__.setdefault("_decimated", {})[light] = (m.vertices, m.faces, Mesh(*res["light"], m.name))
    for k, value in res["memos"].items():
        m.__dict__.setdefault(k, (m.vertices, value))
    layout.keep_footprint(o, *res["footprint"])


def known(o, light: int) -> bool:
    from . import layout
    m = o.mesh
    return (m._watertight is not None and m._volume is not None and m.__dict__.get("_areas") is not None
            and m.has_decimated(light) and layout.footprint_ready(o))


def run(jobs: list, cancelled) -> list | None:
    """The answers for ``jobs`` from the worker processes; None when there are none to ask (nothing is made ahead then:
    on a thread of the window's own process it would hold the window itself)."""
    from concurrent.futures import TimeoutError as Late

    from . import parallel
    ex = parallel.pool()
    if ex is None:
        return None
    asked = [ex.submit(job, *a) for a in jobs]
    out = []
    try:
        for f in asked:
            while True:
                if cancelled():
                    raise InterruptedError
                try:
                    out.append(f.result(timeout=0.2))
                    break
                except Late:
                    if f.done():
                        raise
    finally:
        for f in asked:
            f.cancel()
    return out
