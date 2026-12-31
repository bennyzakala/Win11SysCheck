"""Resin supports: support points from overhangs, tapered pillars and a raft."""
from __future__ import annotations

import math

import numpy as np
import shapely
from shapely.affinity import scale as shapely_scale
from shapely.geometry import LineString, MultiPoint
from shapely.geometry import Polygon as ShapelyPolygon
from shapely.ops import unary_union

from .mesh import Mesh
from .primitives import ball, frustum, tube
from .settings import Config

SEGMENTS = 10


def _ray_hits(tris: np.ndarray, xy: np.ndarray):
    """Vertical-ray hits of point ``xy`` against triangles. Returns (z values, face indices)."""
    a, b, c = tris[:, 0], tris[:, 1], tris[:, 2]
    v0 = b[:, :2] - a[:, :2]
    v1 = c[:, :2] - a[:, :2]
    v2 = xy - a[:, :2]
    den = v0[:, 0] * v1[:, 1] - v1[:, 0] * v0[:, 1]
    ok = np.abs(den) > 1e-12
    den = np.where(ok, den, 1.0)
    u = (v2[:, 0] * v1[:, 1] - v1[:, 0] * v2[:, 1]) / den
    v = (v0[:, 0] * v2[:, 1] - v2[:, 0] * v0[:, 1]) / den
    inside = ok & (u >= 0) & (v >= 0) & (u + v <= 1)
    idx = np.nonzero(inside)[0]
    z = a[idx, 2] + u[idx] * (b[idx, 2] - a[idx, 2]) + v[idx] * (c[idx, 2] - a[idx, 2])
    return z, idx


import threading
# the tables below are used from the window's thread, support builds and slicing at once: one lock (the
# review found "dictionary changed size during iteration" from two builds keeping a structure together)
_MEMO_LOCK = threading.RLock()
_CASTERS: dict = {}
CASTER_FACE_BUDGET = 4_000_000
# the support structure (heads, pillars, trees, braces) of recent builds: a raft change - its type, margin,
# label - leaves it as it is, so only the raft is built again (a full plate rebuilt every tree and pillar,
# ~5 s, when only the raft under them changed). Within a budget of triangles, most recent last
_STRUCTURES: dict = {}
STRUCTURE_FACE_BUDGET = 3_000_000


def use_worker_budgets() -> None:
    """In a worker process: keep little. The window keeps the ray casters and structures that are used
    again (it builds the same part over and over); a worker gets whichever part comes next, so its copies
    were seldom used again - yet each of up to 8 workers held up to ~280 MB of casters (the lab saw ~5 GB
    for 8 models in Task Manager)."""
    global CASTER_FACE_BUDGET, STRUCTURE_FACE_BUDGET
    CASTER_FACE_BUDGET = 600_000
    STRUCTURE_FACE_BUDGET = 300_000


def _raft_only(key: str) -> bool:
    """A setting only the raft reads: the structure standing on it stays (its thickness moves the feet)."""
    return key.startswith("sla_raft_") and key != "sla_raft_thickness"


def caster_for(mesh: Mesh) -> "_Caster":
    """The ray caster of a mesh, shared: auto supports and the support preview both need it for the same
    placed model (each build takes ~0.5 s on a big scan). Keyed by content, so a moved or turned model
    gets a new one."""
    key = (len(mesh.faces), hash(mesh.vertices.tobytes()), hash(mesh.faces.tobytes()))
    with _MEMO_LOCK:
        hit = _CASTERS.pop(key, None)
    if hit is None:
        hit = _Caster(mesh)
    with _MEMO_LOCK:
        _CASTERS[key] = hit              # most recently used last
        # a full plate of parts is kept, within a budget of triangles (~70 bytes each): 48 big jaw scans used
        # to stay in memory, ~2 GB
        while len(_CASTERS) > 1 and sum(k[0] for k in _CASTERS) > CASTER_FACE_BUDGET:
            _CASTERS.pop(next(iter(_CASTERS)))
    return hit


class _Caster:
    """Vertical rays against one mesh, with a per-triangle XY bounding-box prefilter."""

    def __init__(self, mesh: Mesh, cell: float = 2.0):
        self.tris = mesh.triangles
        self.normals = mesh.face_normals()
        self.tmin = self.tris[:, :, :2].min(axis=1)
        self.tmax = self.tris[:, :, :2].max(axis=1)
        # XY bucket grid: each cell lists the triangles whose footprint touches it, so a vertical ray
        # only looks at a handful of triangles instead of the whole model
        self.cell = cell
        self.origin = self.tmin.min(axis=0) if len(self.tris) else np.zeros(2)
        i0 = np.floor((self.tmin - self.origin) / cell).astype(np.int64)
        i1 = np.floor((self.tmax - self.origin) / cell).astype(np.int64)
        self.ny = int(i1[:, 1].max()) + 1 if len(self.tris) else 1
        w, h = i1[:, 0] - i0[:, 0] + 1, i1[:, 1] - i0[:, 1] + 1
        count = w * h
        tri = np.repeat(np.arange(len(self.tris)), count)
        k = np.arange(int(count.sum())) - np.repeat(np.cumsum(count) - count, count)
        keys = (i0[tri, 0] + k % w[tri]) * self.ny + (i0[tri, 1] + k // w[tri])
        order = np.argsort(keys, kind="stable")
        self.keys, self.bucket = keys[order], tri[order]

    def _near(self, x: float, y: float) -> np.ndarray:
        cx = int(np.floor((x - self.origin[0]) / self.cell))
        cy = int(np.floor((y - self.origin[1]) / self.cell))
        if cx < 0 or cy < 0 or cy >= self.ny:
            return np.zeros(0, dtype=np.int64)
        key = cx * self.ny + cy
        a, b = np.searchsorted(self.keys, [key, key + 1])
        return self.bucket[a:b]

    def hits(self, x: float, y: float, candidates: np.ndarray | None = None):
        """Sorted (z, face index) of all surfaces crossed by the vertical line through (x, y)."""
        idx = candidates if candidates is not None else self._near(x, y)
        sel = idx[(self.tmin[idx, 0] <= x) & (self.tmax[idx, 0] >= x) & (self.tmin[idx, 1] <= y) & (self.tmax[idx, 1] >= y)]
        if len(sel) == 0:
            return np.zeros(0), np.zeros(0, dtype=int)
        z, local = _ray_hits(self.tris[sel], np.array([x, y]))
        order = np.argsort(z)
        return z[order], sel[local[order]]

    def solid_spans(self, x: float, y: float) -> np.ndarray:
        """(k, 2) z ranges where the vertical line through (x, y) is inside the model."""
        z, _ = self.hits(x, y)
        if len(z) > 1:
            z = z[np.concatenate([[True], np.diff(z) > 1e-4])]     # one hit where triangles share an edge
        n = len(z) // 2 * 2
        return z[:n].reshape(-1, 2)

    def column_blocked(self, x: float, y: float, r: float, z0: float, z1: float, tol: float = 0.1) -> bool:
        """True when a vertical column of radius ``r`` from z0 to z1 would run through the model (checked
        on its axis and on a ring around it)."""
        if z1 - z0 <= 2 * tol:
            return False
        ring = [(0.0, 0.0)] + [(r * math.cos(a), r * math.sin(a)) for a in np.linspace(0, 2 * math.pi, 6, endpoint=False)]
        for dx, dy in (ring if r > 1e-6 else ring[:1]):
            spans = self.solid_spans(x + dx, y + dy)
            if len(spans) and np.any((spans[:, 0] < z1 - tol) & (spans[:, 1] > z0 + tol)):
                return True
        return False

    def inside(self, p: np.ndarray) -> bool:
        spans = self.solid_spans(p[0], p[1])
        return bool(len(spans) and np.any((spans[:, 0] < p[2]) & (spans[:, 1] > p[2])))

    def base_below(self, p: np.ndarray) -> float | None:
        """Height where a pillar dropped from ``p`` lands: 0 for the bed, or the top of the model below it."""
        z, faces = self.hits(p[0], p[1])
        below = (z < p[2] - 1e-3) & (self.normals[faces, 2] > 0.3)       # a floor, not a steep wall
        return float(z[below].max()) if np.any(below) else 0.0


def underside_contact(caster: "_Caster", p: np.ndarray) -> np.ndarray | None:
    """Where a support for the clicked point ``p`` must touch: ``p`` itself when it is on a downward-facing
    surface, otherwise the nearest downward-facing surface below it on the same vertical line (so a click
    on top of a part never gives a support that runs through it). None if there is no such surface."""
    z, faces = caster.hits(p[0], p[1])
    if len(z) == 0:
        return None
    k = int(np.argmin(np.abs(z - p[2])))
    if abs(z[k] - p[2]) < 0.5 and caster.normals[faces[k], 2] < -0.02:
        return np.array([p[0], p[1], z[k]])
    below = (z <= p[2] + 1e-6) & (caster.normals[faces, 2] < -0.02)
    if not np.any(below):
        return None
    return np.array([p[0], p[1], float(z[below].max())])


ISLAND_REACH = 0.5     # mm to the side an island's own underside is looked for


def island_contact(caster: "_Caster", p: np.ndarray) -> np.ndarray | None:
    """Where a support for an island found at ``p`` (``island_points``) touches: the model's underside on the
    line through ``p``, else the nearest one up to ``ISLAND_REACH`` mm beside it. None if there is none. (An
    island at a steep edge: its point missed the part's underside by 0.1-0.3 mm, no support was placed, and on
    a jaw model the pillar is not allowed either - Fix left the island however often it was pressed.)"""
    p = np.asarray(p, dtype=np.float64)
    # the underside the island starts at: the nearest one, not the highest just above it. A gingiva mask with a second
    # skin 0.2 mm inside it had its support put to the inner one: the outer skin was in its way, it was never built, and
    # Fix put it there again at every click (Benny 27.12, layer 208)
    z, faces = caster.hits(p[0], p[1])
    own = [float(zz) for zz, k in zip(z, faces) if caster.normals[k, 2] < -0.02 and abs(float(zz) - p[2]) <= 0.3]
    if own:
        return np.array([p[0], p[1], min(own, key=lambda zz: abs(zz - p[2]))])
    c = underside_contact(caster, p + [0, 0, 0.3])
    if c is not None and abs(float(c[2]) - float(p[2])) <= 1.0:
        return c
    for r in np.arange(0.1, ISLAND_REACH + 1e-9, 0.1):
        best = None
        for a in np.linspace(0, 2 * math.pi, 16, endpoint=False):
            q = p + [r * math.cos(a), r * math.sin(a), 0.0]
            z, faces = caster.hits(q[0], q[1])
            for zz, k in zip(z, faces):
                d = abs(float(zz) - float(p[2]))
                if d <= ISLAND_REACH and caster.normals[k, 2] < -0.02 and (best is None or d < best[0]):
                    best = (d, np.array([q[0], q[1], float(zz)]))
        if best is not None:
            return best[1]
    return None


def has_point(points, p, near: float = 0.05) -> bool:
    """Is there a support point at ``p`` already? (It did not hold the island: once more there does not either.)"""
    if points is None or not len(points):
        return False
    return bool((np.linalg.norm(np.asarray(points, dtype=np.float64).reshape(-1, 3) - p, axis=1) < near).any())


def effective_spacing(cfg: Config) -> float:
    """Grid spacing of support points: the set spacing, tightened or loosened by the density percentage
    (never under the setting's own minimum, 0.5 mm - a 0.01 mm spacing asked for millions of points)."""
    return max(0.5, float(cfg["sla_support_spacing"])) / math.sqrt(max(cfg["sla_density"], 1.0) / 100.0)


MIN_PART_POINTS = 3      # a small part never stands on fewer supports than this
MIN_GRID_SPACING = 1.5   # mm: how far the grid is tightened to get them
DIE_MIN_POINTS = 4       # a die (held only at its base) always stands on at least this many
DIE_POINT_SPAN = 4.0     # and gets one more support per this much footprint (mm)
DIE_MAX_POINTS = 8       # but the size floor alone asks for no more than this


def _min_part_points(mesh: Mesh, cfg: Config) -> int:
    """How many supports a part must stand on. MIN_PART_POINTS for any part; for a die held only at its base
    at least DIE_MIN_POINTS, and more the bigger it is - one extra per DIE_POINT_SPAN mm of footprint."""
    base = float(cfg.get("sla_support_base", 0.0) or 0.0)
    if not (0.0 < base < 100.0):
        return MIN_PART_POINTS
    lo, hi = mesh.bounds
    span = float(math.hypot(float(hi[0] - lo[0]), float(hi[1] - lo[1])))   # footprint diagonal
    return int(max(DIE_MIN_POINTS, min(DIE_MAX_POINTS, round(span / DIE_POINT_SPAN))))


# Crowns and bridges (Supports > Model type "Crown / bridge"): the lab's own hand-placed pattern (a 4-unit bridge
# 23-26 supported by hand, 2026-11-30) - every tooth of the bridge held as a unit of its own: a ring of points
# about 1-2 mm in from that tooth's edge (cusps, marginal ridges, the contact with the next tooth), a point every
# ~1.4 mm along it, and a few points inside, ~2.6 mm apart. A grid by area had put 34 points on the molar and 7 in
# one line on the canine; by hand each tooth gets about the same (16 / 13 / 12 / 13).
CROWN_CELL = 0.25          # mm: the underside is mapped on this grid
CROWN_RING = (1.0, 2.0)    # mm in from the tooth's edge: the ring
CROWN_RING_STEP = 0.7      # x the support spacing: points along the ring (2.0 mm spacing: 1.4 mm)
CROWN_INNER_STEP = 1.3     # x the support spacing: points inside the ring (2.6 mm)
CROWN_STEEP = -0.25        # a surface steeper than this (normal z) is a wall, not something to stand on
CROWN_STEEP_NEAR = 0.5     # mm: CROWN_MINIMA_NEAR where the walls get none (sla_crown_steep): no wall support helps out
CROWN_HELD = 0.8           # x the tip's width: or this far, for a wide tip (a point beside it only makes its mark bigger)
CROWN_CROWD = 0.9          # mm: a point of the pattern this close to such a spot's own point is not needed
CROWN_APART = 1.5          # x the tip's width: tips closer than this leave one big mark (that printer's crowns)
CROWN_MIN_POINTS = 5       # and a single crown stands on this many there, if there is room under it
# How much a crown / bridge hangs on its tips: its largest layer (what the film pulls on) over the area of all its
# tips. The lab, CS+ 30.12, at the spacing of 4 mm alone: a solid bridge stood at 19 and a molar at 18, and parts let
# go of their tips. (The limit alone was not enough: see CROWN_GAP.) A part over the limit gets its supports
# closer together, no closer than CROWN_LOAD_SPACING; the light ones keep their few.
CROWN_LOAD = 10.0
CROWN_LOAD_SPACING = 2.5   # mm
CROWN_LOAD_STEP = 0.5      # mm between the heights looked at for the largest layer
# The lab, CS+ 31.12: crowns with these supports let go, and the same ones printed well after Benny had added supports by
# hand in the gaps, most of them in the middle of the teeth. So no spot to stand on is left further than this from a support.
# It follows the spacing: one set by hand on the crown is kept.
CROWN_GAP = 0.5            # x the support spacing (4 mm: 2 mm)
CROWN_PERSIST = 0.4        # mm: a tooth is a bulge of the outline at least this much wider than its neck
CROWN_LOW_BAND = 0.3     # mm over a tooth's lowest point: where it starts, held as closely as its ring
CROWN_MINIMA_NEAR = 1.0  # mm: a cusp tip starting in mid-air further than this from the pattern gets its own point


def _is_crown(cfg: Config) -> bool:
    return cfg.get("sla_model_type") == "cb" and bool(cfg.get("sla_support_overhangs", True)) \
        and not (0.0 < float(cfg.get("sla_support_base", 0.0) or 0.0) < 100.0)


def crown_steep(cfg: Config | None) -> float:
    """The steepest surface (normal z) a crown's / bridge's support stands on: the printer's own limit, or CROWN_STEEP."""
    limit = float(cfg.get("sla_crown_steep") or 0.0) if cfg is not None and _is_crown(cfg) else 0.0
    return -math.cos(math.radians(limit)) if limit > 0 else CROWN_STEEP


def _underside_map(mesh: Mesh, g: float):
    """The part seen from below on a ``g`` grid: for every cell the lowest surface's height and its normal's z
    (inf where nothing is), and the grid's origin."""
    tris = np.asarray(mesh.triangles, dtype=np.float64)
    n = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    n /= np.linalg.norm(n, axis=1)[:, None] + 1e-12
    lo = tris.reshape(-1, 3).min(axis=0)
    hi = tris.reshape(-1, 3).max(axis=0)
    shape = (int((hi[0] - lo[0]) / g) + 2, int((hi[1] - lo[1]) / g) + 2)
    edge = np.max(np.linalg.norm(tris - np.roll(tris, 1, axis=1), axis=2), axis=1)
    steps = np.clip(np.ceil(edge / (0.7 * g)).astype(int), 1, 80)
    spots, owner = [], []
    for k in np.unique(steps):
        idx = np.flatnonzero(steps == k)
        i, j = np.meshgrid(np.arange(k + 1), np.arange(k + 1), indexing="ij")
        keep = (i + j) <= k
        a, b = i[keep] / k, j[keep] / k
        w = np.stack([1 - a - b, a, b], axis=1)
        for c0 in range(0, len(idx), max(1, 400000 // len(w))):
            part = idx[c0:c0 + max(1, 400000 // len(w))]
            spots.append(np.einsum("kw,fwc->fkc", w, tris[part]).reshape(-1, 3))
            owner.append(np.repeat(part, len(w)))
    spots, owner = np.vstack(spots), np.concatenate(owner)
    ix = np.clip(((spots[:, 0] - lo[0]) / g).astype(np.int64), 0, shape[0] - 1)
    iy = np.clip(((spots[:, 1] - lo[1]) / g).astype(np.int64), 0, shape[1] - 1)
    cell = ix * shape[1] + iy
    order = np.lexsort((spots[:, 2], cell))
    cell, first = cell[order], np.ones(len(order), dtype=bool)
    first[1:] = cell[1:] != cell[:-1]
    pick = order[first]
    z = np.full(shape, np.inf)
    nz = np.zeros(shape)
    z.flat[cell[first]] = spots[pick, 2]
    nz.flat[cell[first]] = n[owner[pick], 2]
    return z, nz, lo[:2], g


def _erode(m: np.ndarray) -> np.ndarray:
    o = m.copy()
    o[1:] &= m[:-1]
    o[:-1] &= m[1:]
    o[:, 1:] &= m[:, :-1]
    o[:, :-1] &= m[:, 1:]
    return o


def _close(m: np.ndarray) -> np.ndarray:
    """Fill one-cell gaps of the map (a sparse spot can miss a cell)."""
    d = m.copy()
    d[1:] |= m[:-1]
    d[:-1] |= m[1:]
    d[:, 1:] |= m[:, :-1]
    d[:, :-1] |= m[:, 1:]
    return _erode(d) | m


def _label(m: np.ndarray) -> tuple[np.ndarray, int]:
    """Connected regions of a mask (4-neighbour): a label per cell (-1 outside) and their count."""
    from collections import deque
    lab = -np.ones(m.shape, dtype=np.int64)
    n = 0
    w, h = m.shape
    for s in zip(*np.nonzero(m)):
        if lab[s] >= 0:
            continue
        lab[s] = n
        q = deque([s])
        while q:
            i, j = q.popleft()
            for a, b in ((i + 1, j), (i - 1, j), (i, j + 1), (i, j - 1)):
                if 0 <= a < w and 0 <= b < h and m[a, b] and lab[a, b] < 0:
                    lab[a, b] = n
                    q.append((a, b))
        n += 1
    return lab, n


def _teeth(fp: np.ndarray, g: float) -> tuple[np.ndarray, int]:
    """Split a bridge's outline seen from below into its teeth: each tooth is a bulge of the outline, the
    contacts between them its narrow necks. Eroded step by step, the outline falls apart into one core per
    tooth; the step that leaves the most cores still at least CROWN_PERSIST wider than the neck wins, and every
    cell then goes to the nearest core (inside the outline). A single crown is one tooth."""
    from collections import deque
    depth = np.zeros(fp.shape, dtype=np.int64)
    cur, k = fp.copy(), 0
    while cur.any():
        depth[cur] = k
        cur = _erode(cur)
        k += 1
    best = (0, None, [])
    persist = max(1, int(round(CROWN_PERSIST / g)))
    for k in range(max(1, int(1.0 / g)), int(depth.max()) + 1):
        lab, n = _label(depth >= k)
        if n <= len(best[2]):
            continue
        top = np.full(n, -1)
        np.maximum.at(top, lab[lab >= 0], depth[lab >= 0])
        keep = [i for i in range(n) if top[i] >= k + persist]
        if len(keep) > len(best[2]):
            best = (k, lab, keep)
    teeth = -np.ones(fp.shape, dtype=np.int64)
    if best[1] is None:
        teeth[fp] = 0
        return teeth, int(fp.any())
    for t, i in enumerate(best[2]):
        teeth[best[1] == i] = t
    q = deque(zip(*np.nonzero(teeth >= 0)))
    w, h = fp.shape
    while q:
        i, j = q.popleft()
        for a, b in ((i + 1, j), (i - 1, j), (i, j + 1), (i, j - 1)):
            if 0 <= a < w and 0 <= b < h and fp[a, b] and teeth[a, b] < 0:
                teeth[a, b] = teeth[i, j]
                q.append((a, b))
    return teeth, len(best[2])


def _edge_distance(m: np.ndarray, g: float) -> np.ndarray:
    """For every cell of mask ``m``: how far (mm) it is from the mask's edge."""
    out = np.zeros(m.shape)
    inner = np.argwhere(m)
    if not len(inner):
        return out
    pad = np.pad(m, 1)
    edge = np.argwhere(pad & ~_erode(pad)) - 1      # the mask's own rim cells: half a cell from the edge
    for c0 in range(0, len(inner), 2000):
        c = inner[c0:c0 + 2000]
        d = np.sqrt(((c[:, None, :] - edge[None, :, :]) ** 2).sum(-1)).min(axis=1)
        out[c[:, 0], c[:, 1]] = (d + 0.5) * g
    return out


def _crown_points(mesh: Mesh, cfg: Config, spacing: float, report: dict | None = None,
                  had: np.ndarray | None = None) -> np.ndarray:
    """The crown / bridge pattern above: per tooth a ring of points in from its edge, then a few inside. With ``had``
    (the supports there are): only what is missing between them, see CROWN_GAP."""
    from .dental_cad import _memo

    def ground():
        z, nz, origin, g = _underside_map(mesh, CROWN_CELL)
        teeth, count = _teeth(_close(np.isfinite(z)), g)
        return np.where(np.isfinite(z), z, np.inf), nz, origin, g, teeth, count, {}

    z, nz, origin, g, teeth, count, fit_cache = _memo(mesh, "_crown_ground", ground)   # the same at every spacing
    ring_step, inner_step = CROWN_RING_STEP * spacing, CROWN_INNER_STEP * spacing
    avoid_fit = bool(cfg["sla_avoid_fit"])
    steep = crown_steep(cfg)
    out = []
    for t in range(count):
        m = teeth == t
        dist = _edge_distance(m, g)
        stand = m & np.isfinite(z) & (nz < steep)
        if not stand.any():                       # a tooth with walls only: it still has to stand on something
            stand = m & np.isfinite(z) & (nz < CROWN_STEEP)
        if not stand.any():
            continue
        inset = min(CROWN_RING[0], 0.4 * float(dist[stand].max()))   # a 1 mm incisal strip keeps its points
        cells = np.argwhere(stand & (dist >= inset))
        xy = cells * g + origin + g / 2
        zz = z[cells[:, 0], cells[:, 1]]
        ring = dist[cells[:, 0], cells[:, 1]] <= CROWN_RING[1]
        got: list = []
        d = np.full(len(cells), np.inf)
        for p in ([*had, *out] if had is not None else ()):
            d = np.minimum(d, np.hypot(xy[:, 0] - p[0], xy[:, 1] - p[1]))
        alive = np.ones(len(cells), dtype=bool)

        def take(k: int) -> bool:
            p = np.array([xy[k, 0], xy[k, 1], zz[k]])
            if avoid_fit:
                key = (int(cells[k, 0]) // 4, int(cells[k, 1]) // 4)
                if key not in fit_cache:
                    fit_cache[key] = bool(fitting_surface(mesh, p[None, :])[0])
                if fit_cache[key]:
                    near = np.hypot(xy[:, 0] - p[0], xy[:, 1] - p[1]) < 4 * g
                    alive[near & (np.abs(zz - p[2]) < 0.5)] = False   # a crown's inside: none here
                    return False
            got.append(p)
            d[:] = np.minimum(d, np.hypot(xy[:, 0] - p[0], xy[:, 1] - p[1]))
            return True

        # what the tooth stands on first (a bridge on its incisal edges: a 1 mm strip) is held as closely as the
        # ring - an edge with a point only here and there printed crooked
        low = zz <= float(zz.min()) + CROWN_LOW_BAND
        all_of_it = np.ones(len(cells), dtype=bool)
        for mask, step in (((low, ring_step), (ring, ring_step), (all_of_it, inner_step)) if had is None
                           else ((all_of_it, CROWN_GAP * spacing),)):
            while True:
                score = np.where(mask & alive, d, -1.0)
                if not got and had is None:
                    score = np.where(mask & alive, -zz, -np.inf)       # the tooth's lowest point first
                    if not np.isfinite(score).any():
                        break
                    k = int(np.argmax(score))
                else:
                    k = int(np.argmax(score))
                    if score[k] <= step:
                        break
                take(k)
                if len(got) > 400:
                    break
        out += got
    if report is not None:
        report["teeth"] = count
    return np.array(out, dtype=np.float64).reshape(-1, 3)


def auto_support_points(mesh: Mesh, cfg: Config, report: dict | None = None) -> np.ndarray:
    """Contact points (N, 3) on the underside of ``mesh`` that need support. A part that gets fewer than its
    minimum at the set spacing (a small die at 5.5 mm stood on one) gets its grid tightened, step by step,
    until it has them (or the grid reaches MIN_GRID_SPACING). A die held only at its base asks for more the
    bigger it is."""
    spacing = effective_spacing(cfg)
    need = _min_part_points(mesh, cfg)
    if _is_crown(cfg):
        pts = _crown_points(mesh, cfg, spacing, report)
        if crown_steep(cfg) < CROWN_STEEP:
            best = _crown_enough(mesh, cfg, pts, report, spacing)
            more = _crown_points(mesh, cfg, spacing, had=best) if len(best) else best
            zone = float(cfg.get("sla_support_zone", 0.0) or 0.0)
            if zone > 0:                          # above it the user decides: nothing is added there
                more = more[more[:, 2] - float(mesh.bounds[0][2]) <= zone + 1e-6]
            if report is not None:
                report["gap_points"] = len(more)
            return np.vstack([best, more])
        if len(pts) >= need:
            return _crown_finish(mesh, cfg, pts, report, spacing, need)
    pts = _support_points_at(mesh, cfg, spacing, report)
    while 0 < len(pts) < need and spacing > MIN_GRID_SPACING:
        spacing = max(MIN_GRID_SPACING, spacing * 0.7)
        denser = _support_points_at(mesh, cfg, spacing, report)
        # more points - or as many, standing lower (a base-only part's one point: 6.5 mm up on the part at
        # the set spacing, 0.3 mm above its bottom on a tighter grid)
        if len(denser) > len(pts) or (len(denser) == len(pts) and len(pts)
                                      and float(denser[:, 2].min()) < float(pts[:, 2].min()) - 1e-6):
            pts = denser
    marked = np.zeros((0, 3))
    zone = float(cfg.get("sla_support_zone", 0.0) or 0.0)
    if zone > 0:
        # automatic supports only up to ``zone`` above the part's bottom; higher points are handed back to be
        # marked (red, blinking) for the user to decide - not supported. (Also with no grid point at all: the
        # band is still filled, and never the whole height - a jaw with none got supports 10 mm up.)
        high = pts[:, 2] - float(mesh.bounds[0][2]) > zone + 1e-6 if len(pts) else np.zeros(0, dtype=bool)
        if high.any():
            # inside the hollow under the base (within its outline seen from below) a support stands straight
            # up from the raft into the hollow - it does not climb the model's walls: those stay supported
            inner = _under_base(mesh)
            if inner is not None:
                from shapely.geometry import Point
                high &= ~np.array([inner.contains(Point(float(p[0]), float(p[1]))) for p in pts])
        marked, pts = pts[high], pts[~high]
        if cfg.get("sla_support_overhangs", True):
            pts = _fill_band(mesh, cfg, pts, zone, spacing, avoid_fit=bool(cfg["sla_avoid_fit"]))
    elif cfg.get("sla_support_overhangs", True):          # also when the grid found nothing at all
        lo, hi = mesh.bounds
        big_jaw = cfg["sla_skip_ledges"] and float(np.max(hi[:2] - lo[:2])) > 40.0   # its ledges hold themselves
        base = float(cfg.get("sla_support_base", 0.0) or 0.0)
        if not big_jaw:
            # the whole part (a die: its base band only) - no strip it stands on is left between grid lines
            top = (base / 100.0) * float(hi[2] - lo[2]) if 0.0 < base < 100.0 else float(hi[2] - lo[2])
            before = len(pts)
            pts = _fill_band(mesh, cfg, pts, top, spacing, avoid_fit=bool(cfg["sla_avoid_fit"]))
            if report is not None:
                report["filled"] = len(pts) - before
    if report is not None:
        report["spacing_used"] = spacing
        report["min_points"] = need
        report["marked"] = marked
    return pts


def _crown_apart(cfg: Config) -> float:
    return CROWN_APART * float(cfg["sla_tip_diameter"])


def _crown_enough(mesh: Mesh, cfg: Config, pts: np.ndarray, report: dict | None, spacing: float) -> np.ndarray:
    """The crown pattern on a printer that keeps supports off the walls: a small crown with fewer than
    CROWN_MIN_POINTS gets them closer together (never closer than CROWN_APART). A pointed one with no room for them
    below stands on fewer: none goes up its sides (Benny 28.12; two canines held well on 4)."""
    best = _crown_finish(mesh, cfg, pts, report, spacing, CROWN_MIN_POINTS)
    if len(best) >= CROWN_MIN_POINTS:
        return _crown_held(mesh, cfg, best, report, spacing)
    least = _crown_apart(cfg) / CROWN_RING_STEP
    s = spacing
    while s > least + 1e-6 and len(best) < CROWN_MIN_POINTS:
        s = max(least, 0.8 * s)
        more = _crown_finish(mesh, cfg, _crown_points(mesh, cfg, s, report), report, s, CROWN_MIN_POINTS)
        if len(more) > len(best):
            best = more
    return _crown_held(mesh, cfg, best, report, s) if len(best) else best


def largest_layer(mesh: Mesh) -> float:
    """mm2: the largest layer of a part as it stands."""
    from .slicing import slice_mesh
    lo, hi = float(mesh.bounds[0][2]), float(mesh.bounds[1][2])
    planes = list(np.arange(lo + 0.5 * CROWN_LOAD_STEP, hi, CROWN_LOAD_STEP))
    if not planes:
        return 0.0
    try:
        return max((float(q.area) for q in slice_mesh(mesh, planes)), default=0.0)
    except Exception:
        return 0.0


def _crown_held(mesh: Mesh, cfg: Config, best: np.ndarray, report: dict | None, spacing: float) -> np.ndarray:
    """As many supports as the part's own size asks for (CROWN_LOAD): closer together until they hold it."""
    tip = math.pi * float(cfg["sla_tip_diameter"]) ** 2 / 4.0
    need = math.ceil(largest_layer(mesh) / (CROWN_LOAD * tip)) if tip > 0 else 0
    s, used = spacing, spacing
    while len(best) < need and s > CROWN_LOAD_SPACING + 1e-6:
        s = max(CROWN_LOAD_SPACING, s - 0.25)
        seen: dict = {}
        pts = _crown_points(mesh, cfg, s, seen)
        more = _crown_finish(mesh, cfg, pts, seen, s, CROWN_MIN_POINTS)
        if len(more) > len(best):
            best, used = more, s
            if report is not None:
                report.update(seen)
    if report is not None:
        report["spacing_used"] = used
        report["load_points"] = need
    return best


def _crown_finish(mesh: Mesh, cfg: Config, pts: np.ndarray, report: dict | None, spacing: float,
                  need: int) -> np.ndarray:
    """The crown pattern's points plus every spot where the part starts in mid-air (a cusp tip the pattern
    passed by), and - with a support zone - the points above it handed back to be marked, as for any part."""
    if cfg["sla_support_minima"]:
        extra = _island_minima(mesh, caster_for(mesh), cfg, pts,
                               near=max(CROWN_STEEP_NEAR, CROWN_HELD * float(cfg["sla_tip_diameter"]))
                               if crown_steep(cfg) < CROWN_STEEP else CROWN_MINIMA_NEAR)
        if len(extra) and cfg["sla_avoid_fit"]:
            extra = extra[~fitting_surface(mesh, extra)]
        if report is not None:
            report["minima_added"] = int(len(extra))
        if len(extra):
            if crown_steep(cfg) < CROWN_STEEP:   # the pattern's points right beside them give way: no bunch of tips
                away = np.hypot(pts[:, None, 0] - extra[None, :, 0], pts[:, None, 1] - extra[None, :, 1]).min(axis=1)
                pts = pts[away > max(CROWN_CROWD, _crown_apart(cfg))]
            pts = np.vstack([pts, extra])
    marked = np.zeros((0, 3))
    zone = float(cfg.get("sla_support_zone", 0.0) or 0.0)
    if zone > 0 and len(pts):
        high = pts[:, 2] - float(mesh.bounds[0][2]) > zone + 1e-6
        marked, pts = pts[high], pts[~high]
    if report is not None:
        report["spacing_used"] = spacing
        report["min_points"] = need
        report["marked"] = marked
        report["pattern"] = "crown"
    return pts


def _fill_band(mesh: Mesh, cfg: Config, pts: np.ndarray, zone: float, spacing: float,
               limit: int = 400, avoid_fit: bool = False) -> np.ndarray:
    """Every overhang seen from below up to ``zone`` mm over the part's bottom gets a support within 3/4 of
    the spacing; points are added where it is furthest from any support. The grid alone misses narrow
    strips: a jaw model's 3-4 mm base rim (a 7 mm grid seldom lands on it: 20-25 mm of the rim had none),
    and a bridge's incisal edges, the 1 mm strip it stands on (a 2 mm grid left a lateral's edge with none,
    and the tooth printed crooked). ``avoid_fit``: never on a crown's / guide's inside (fitting surface)."""
    caster = caster_for(mesh)
    tris = caster.tris
    z0 = float(mesh.bounds[0][2])
    threshold = -math.sin(math.radians(cfg["support_angle"]))
    cen = tris.mean(axis=1)
    cand = np.flatnonzero((caster.normals[:, 2] < threshold) & (cen[:, 2] - z0 <= zone))
    if not len(cand):
        return pts
    # one face per 0.5 mm cell (the lowest), then only those nothing of the model hides from below
    cell = np.floor(cen[cand, :2] / 0.5).astype(np.int64)
    order = np.lexsort((cen[cand, 2], cell[:, 1], cell[:, 0]))
    cell, cand = cell[order], cand[order]
    first = np.ones(len(cand), dtype=bool)
    first[1:] = np.any(cell[1:] != cell[:-1], axis=1)
    cand = cand[first]
    seen = []
    for i in cand:
        c = cen[i]
        zs, _faces = caster.hits(c[0], c[1])
        if not len(zs) or float(zs.min()) >= c[2] - 0.05:
            seen.append(i)
    if not seen:
        return pts
    seen = np.array(seen)
    # spots all over every face, ~0.5 mm apart: a large face's edges were further from the supports than its
    # centre showed (a long strip of two triangles got 4 supports over 20 mm). ``owner``: the face of each.
    spots, owner = [cen[seen]], [np.arange(len(seen))]
    t = tris[seen]
    edge = np.max(np.linalg.norm(t - np.roll(t, 1, axis=1), axis=2), axis=1)
    steps = np.clip(np.ceil(edge / 0.5).astype(int), 1, 60)
    for n in np.unique(steps):
        idx = np.flatnonzero(steps == n)
        i, j = np.meshgrid(np.arange(n + 1), np.arange(n + 1), indexing="ij")
        keep = (i + j) <= n
        a, b = i[keep] / n, j[keep] / n
        w = np.stack([1 - a - b, a, b], axis=1)                 # barycentric weights of a triangular grid
        spots.append(np.einsum("kw,fwc->fkc", w, t[idx]).reshape(-1, 3))
        owner.append(np.repeat(idx, len(w)))
    spots, owner = np.vstack(spots), np.concatenate(owner)
    inside = spots[:, 2] <= z0 + zone + 1e-6            # a large face can reach past the zone: not that part of it
    spots, owner = spots[inside], owner[inside]
    if not len(spots):
        return pts
    reach = 0.75 * spacing
    have = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    if len(have):
        d = np.min(np.hypot(spots[:, None, 0] - have[None, :, 0], spots[:, None, 1] - have[None, :, 1]), axis=1)
    else:
        d = np.full(len(spots), np.inf)
    added = []
    fit_checked = {}
    while len(added) < limit:
        k = int(np.argmax(d))
        if d[k] <= reach:
            break
        if avoid_fit:
            # asked only for the spots picked (asking for every face took seconds on a long bridge)
            f = int(owner[k])
            if f not in fit_checked:
                fit_checked[f] = bool(fitting_surface(mesh, cen[seen[f]][None, :])[0])
            if fit_checked[f]:
                d[owner == f] = -1.0                        # the crown's inside: never a support there
                continue
        # up to 1 mm in from the face's edge, towards its middle (at most half way: a 1 mm incisal strip keeps
        # its point on it) - a support right on a part's edge held a sharp corner, and its foot's pad stood
        # out past the part's outline that the layout keeps free
        c = cen[seen[int(owner[k])]]
        step = c - spots[k]
        dist = float(np.linalg.norm(step))
        q = spots[k] + (step * min(0.5, 1.0 / dist) if dist > 1e-9 else 0.0)
        if q[2] > z0 + zone + 1e-6:
            q = spots[k]                                  # moved in, it would climb past the zone
        added.append(q)
        d = np.minimum(d, np.hypot(spots[:, 0] - q[0], spots[:, 1] - q[1]))
    if not added:
        return pts
    return np.vstack([have, np.array(added)])


def _under_base(mesh: Mesh):
    """The area inside a model's bottom outline (its footprint with any hollow under the base filled), set
    in 0.8 mm from the outer edge - or None."""
    try:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union
        from .slicing import slice_mesh
        g = slice_mesh(mesh, [float(mesh.bounds[0][2]) + 0.3])[0]
        polys = [Polygon(p.exterior) for p in getattr(g, "geoms", [g]) if p.geom_type == "Polygon" and not p.is_empty]
        if not polys:
            return None
        area = unary_union(polys).buffer(-0.8)
        return None if area.is_empty else area
    except Exception:
        return None


def _support_points_at(mesh: Mesh, cfg: Config, spacing: float, report: dict | None) -> np.ndarray:
    caster = caster_for(mesh)
    threshold = -math.sin(math.radians(cfg["support_angle"]))
    overhang = caster.normals[:, 2] < threshold
    lo, hi = mesh.bounds
    xs = np.arange(lo[0] + spacing / 2, hi[0], spacing)
    ys = np.arange(lo[1] + spacing / 2, hi[1], spacing)
    points = []
    # "Support overhangs" off: still the part's own underside at its bottom - a die's flat base had nothing
    # under it (only a minimum high up was left) and the part stood on nothing
    # (both off - overhangs and minima - is no automatic supports at all, as asked: none then)
    bottom_only = not cfg["sla_support_overhangs"]
    for gx in (xs if cfg["sla_support_overhangs"] or cfg["sla_support_minima"] else []):
        column = np.nonzero((caster.tmin[:, 0] <= gx) & (caster.tmax[:, 0] >= gx))[0]
        if len(column) == 0:
            continue
        for gy in ys:
            z, faces = caster.hits(gx, gy, column)
            for k in range(len(z)):
                if not overhang[faces[k]]:
                    continue
                if bottom_only and z[k] > lo[2] + 0.5:
                    continue
                if k > 0 and z[k] - z[k - 1] < 1e-3:
                    continue  # duplicate hit on a shared edge
                points.append([gx, gy, z[k]])
    # lowest tips (vertices below all their neighbours) would be missed by a coarse grid
    if cfg["sla_support_minima"]:
        points += _tip_points(mesh, caster.normals, threshold, spacing, points)
    pts = np.array(points, dtype=np.float64).reshape(-1, 3)
    if len(pts) and cfg["sla_skip_ledges"] and float(np.max(hi[:2] - lo[:2])) > 40.0:
        pts = pts[[not _small_ledge(caster, p) for p in pts]]   # a jaw model: its ledges hold themselves
    if len(pts) and cfg["sla_avoid_fit"]:
        fit = fitting_surface(mesh, pts)                        # never on a crown's / guide's / splint's inside
        if report is not None:
            report["fit_dropped"], report["points"] = int(fit.sum()), len(pts)
        pts = pts[~fit]
    # every part but a jaw model (whose own ledges and minima print fine: the model types skip ledges);
    # by type, not size - a long bridge is not a jaw
    if cfg["sla_support_minima"] and not (cfg["sla_skip_ledges"] and float(np.max(hi[:2] - lo[:2])) > 40.0):
        extra = _island_minima(mesh, caster, cfg, pts)
        if len(extra) and cfg["sla_avoid_fit"]:
            extra = extra[~fitting_surface(mesh, extra)]
        if report is not None:
            report["minima_added"] = int(len(extra))
        if len(extra):
            pts = np.vstack([pts, extra])
    # a die: keep the supports in the lower part of the model (a % of its height) so they do not climb it and
    # are easy to pull off. Only drop the higher ones when something is left to stand on.
    base = float(cfg.get("sla_support_base", 0.0) or 0.0)
    if 0.0 < base < 100.0 and len(pts):
        cap = lo[2] + (base / 100.0) * float(hi[2] - lo[2])
        low = pts[pts[:, 2] <= cap + 1e-6]
        if len(low):
            pts = low                                  # keep ONLY the base band - never climb the die. When this
            # is too few, auto_support_points tightens the grid so more land in the band, not higher up.
        else:
            # nothing at all in the base band (a part with no low overhang): keep the single lowest point so it
            # is not left floating, rather than scattering supports up its body - the lowest whose support
            # reaches the plate (the lowest of all could stand on the part itself, and the part stood on
            # nothing: Support only the base at 4% on a crown)
            caster = caster_for(mesh)
            order = np.argsort(pts[:, 2])
            on_bed = [i for i in order if caster.base_below(pts[i]) <= 1e-6]
            pts = pts[[on_bed[0] if on_bed else order[0]]]
        if report is not None:
            report["base_only"] = base
    return pts


TIP_AREA = 8.0           # mm2: a region starting in the air at most this big is a tip, edge or cusp


def _air_starts(mesh: Mesh, lh: float, specks: bool) -> list:
    """(height, region) of everything the part starts with in mid-air, its lowest layer too."""
    from .slicing import slice_mesh
    from .sla import find_islands
    lo, hi = mesh.bounds
    first = (math.floor(lo[2] / lh) + 0.5) * lh                # the print's own cut heights (from z = 0)
    planes = [z for z in np.arange(first, hi[2], lh) if z > lo[2]]
    if len(planes) < 2:
        return []
    try:
        layers = slice_mesh(mesh, planes)
    except Exception:
        return []
    low = [(0, p) for p in getattr(layers[0], "geoms", [layers[0]]) if not p.is_empty]
    return [(planes[i], p) for i, p in low + find_islands(layers, 0.003, specks=specks)]


def _island_minima(mesh: Mesh, caster: "_Caster", cfg: Config, pts: np.ndarray, near: float = 0.5) -> np.ndarray:
    """Every place a part starts in mid-air with open space under it (the lowest point of a cusp, of a
    pontic, of an edge), found by slicing the part at the print's layer height: a support right there unless
    one already touches within ``near`` mm. The grid and the tip search could leave a cusp tip a millimetre
    from its support, so its first layers printed in the air (a test print of temporary crowns needed
    supports added by hand). Not for jaw models: their own minima print fine."""
    from .dental_cad import _memo
    lh = max(0.03, float(cfg["sla_layer_height"]))
    specks = crown_steep(cfg) < CROWN_STEEP
    starts = _memo(mesh, f"_starts_{lh}_{specks}", lambda: _air_starts(mesh, lh, specks))
    out = []
    have = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    import shapely
    from shapely.geometry import Point
    verts = np.asarray(mesh.vertices)
    for z, poly in starts:
        if poly.area > TIP_AREA:
            continue                                  # a broad flat underside: the grid supports it
        # the region's first layer can hold several low spots (its middle a millimetre from the tip that
        # prints first): each vertex there gets a support within ``near``, lowest first, a few per region
        x0, y0, x1, y1 = poly.bounds
        sel = np.nonzero((verts[:, 0] >= x0 - 0.05) & (verts[:, 0] <= x1 + 0.05) & (verts[:, 1] >= y0 - 0.05)
                         & (verts[:, 1] <= y1 + 0.05) & (verts[:, 2] <= z + lh))[0]
        if len(sel):
            sel = sel[shapely.contains_xy(poly.buffer(0.05), verts[sel, 0], verts[sel, 1])]
        spots = verts[sel[np.argsort(verts[sel, 2])]] if len(sel) else \
            np.array([[poly.representative_point().x, poly.representative_point().y, z]])
        added = 0
        for spot in spots:
            if added >= 5:
                break
            both = np.vstack([have] + out) if out else have
            if len(both) and np.any((np.hypot(both[:, 0] - spot[0], both[:, 1] - spot[1]) < near)
                                    & (np.abs(both[:, 2] - spot[2]) < 0.3)):
                continue                              # this spot is held already
            hz, _ = caster.hits(spot[0], spot[1])
            if np.any(hz < z - lh - 0.05):
                continue                              # over the part itself: no support from the plate there
            contact = underside_contact(caster, np.array([spot[0], spot[1], z + lh]))
            if contact is None:
                continue
            out.append(contact[None, :])
            added += 1
    return np.vstack(out) if out else np.zeros((0, 3))


NEAR_IGNORE = 0.8        # mm


def fitting_surface(mesh: Mesh, pts: np.ndarray, reach: float = 12.0) -> np.ndarray:
    """Which contact points lie inside a hollow of the part - the fitting (intaglio) surface of a crown,
    bridge, guide, splint or denture, a guide's sleeve holes: looking out from the point, sideways and down
    (where a support would come from), the part closes around it in at least two thirds of 24 directions.
    On the outside of a part most of those directions are open. Rays go against a light copy of the part."""
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    out = np.zeros(len(pts), dtype=bool)
    if len(pts) == 0:
        return out
    tris = mesh.decimated(5000).triangles
    v0 = tris[:, 0]
    e1, e2 = tris[:, 1] - v0, tris[:, 2] - v0
    tlo, thi = tris.min(axis=1), tris.max(axis=1)
    dirs = []
    for elev in (-15.0, -35.0, -60.0):                           # below the horizon: where supports come from
        c, sz = math.cos(math.radians(elev)), math.sin(math.radians(elev))
        dirs += [(c * math.cos(2 * math.pi * k / 8), c * math.sin(2 * math.pi * k / 8), sz) for k in range(8)]
    dirs = np.array(dirs)
    need = 16
    for i, p in enumerate(pts):
        near = np.all((thi >= p - reach) & (tlo <= p + reach), axis=1)
        if not near.any():
            continue
        a0, a1, a2 = v0[near], e1[near], e2[near]
        sv0 = p - a0
        closed = 0
        for j, d in enumerate(dirs):
            if closed >= need or closed + (len(dirs) - j) < need:
                break                                            # decided either way
            h = np.cross(d, a2)
            det = np.einsum("ij,ij->i", a1, h)
            ok = np.abs(det) > 1e-12
            inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0.0)
            sv = sv0 + d * 0.05                                  # start just off the surface
            u = np.einsum("ij,ij->i", sv, h) * inv
            q = np.cross(sv, a1)
            w = (q @ d) * inv
            t = np.einsum("ij,ij->i", a2, q) * inv
            # hits closer than NEAR_IGNORE do not count: on fine anatomy (cusps, fissures) the start point can
            # lie inside the light copy of the part, which hit it at once and made a crown's biting surface
            # (opening up) look like its inside - nearly all its supports were dropped. A hollow's walls are
            # millimetres away.
            closed += bool(np.any(ok & (u >= 0) & (w >= 0) & (u + w <= 1) & (t > NEAR_IGNORE) & (t < reach)))
        out[i] = closed >= need
    return out


LEDGE_REACH = 1.0          # mm: a flat overhang this close to the wall below it holds itself up


def _small_ledge(caster: "_Caster", p: np.ndarray) -> bool:
    """A point under a narrow overhang of a jaw model (the step between its base and the gingiva, the bulge
    of a tooth over the gum): the model goes on just below it, within LEDGE_REACH to the side, so it prints
    held by that wall and a support there would only climb up the model from the plate."""
    probe = p[2] - 0.15
    for a in np.linspace(0, 2 * math.pi, 8, endpoint=False):
        spans = caster.solid_spans(p[0] + LEDGE_REACH * math.cos(a), p[1] + LEDGE_REACH * math.sin(a))
        # a wall (or the gum) going down at least 2 mm under it - not just the next bit of a sloped underside
        if len(spans) and np.any((spans[:, 0] < probe - 2.0) & (spans[:, 1] > probe)):
            return True
    return False


def drop_keepout(points: np.ndarray, zones: np.ndarray | None) -> np.ndarray:
    """Remove contact points that fall inside a support-free zone ((N, 4) centre + radius)."""
    points = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    if zones is None or len(zones) == 0 or len(points) == 0:
        return points
    z = np.asarray(zones, dtype=np.float64).reshape(-1, 4)
    d = np.linalg.norm(points[:, None, :] - z[None, :, :3], axis=2)
    return points[~np.any(d <= z[None, :, 3], axis=1)]


def _tip_points(mesh: Mesh, normals: np.ndarray, threshold: float, spacing: float, existing: list) -> list:
    """Local lowest points that need their own support. A scanned model (intraoral / desktop scans) has
    thousands of tiny dips from scan noise: only tips on overhanging surface count, taken lowest first,
    and none closer than half the spacing to a support already placed (grid or tip) - so the count stays
    about area / spacing², not one per noisy vertex (which used to run out of memory on big scans)."""
    v, f = mesh.vertices, mesh.faces
    if len(f) == 0:
        return []
    neighbour_min = np.full(len(v), np.inf)
    for a, b in ((0, 1), (1, 2), (2, 0), (1, 0), (2, 1), (0, 2)):
        np.minimum.at(neighbour_min, f[:, a], v[f[:, b], 2])
    down = np.zeros(len(v), dtype=bool)                 # vertex touches an overhanging face
    over = normals[:, 2] < threshold
    for c in range(3):
        down[f[over, c]] = True
    tips = np.nonzero((v[:, 2] < neighbour_min - 1e-6) & down)[0]
    if len(tips) == 0:
        return []
    tips = tips[np.argsort(v[tips, 2], kind="stable")]
    r = spacing * 0.5
    cell = max(r, 1e-3)
    grid: dict = {}

    def near(p):
        cx, cy = int(math.floor(p[0] / cell)), int(math.floor(p[1] / cell))
        for i in (cx - 1, cx, cx + 1):
            for j in (cy - 1, cy, cy + 1):
                for q in grid.get((i, j), ()):
                    if math.hypot(q[0] - p[0], q[1] - p[1]) + abs(q[2] - p[2]) < r:
                        return True
        return False

    def put(p):
        grid.setdefault((int(math.floor(p[0] / cell)), int(math.floor(p[1] / cell))), []).append(p)

    for p in existing:
        put(p)
    out = []
    for t in tips:
        p = v[t]
        if near(p):
            continue
        p = [float(p[0]), float(p[1]), float(p[2])]
        put(p)
        out.append(p)
    return out


def unsupported_faces(mesh: Mesh, cfg: Config, points: np.ndarray | None, reach: float | None = None) -> np.ndarray:
    """Indices of overhanging faces with no support contact within ``reach`` (default: 1.2 x spacing),
    like PreForm's "show minima": the red areas that may fail."""
    normals = mesh.face_normals()
    over = np.flatnonzero(normals[:, 2] < -math.sin(math.radians(cfg["support_angle"])))
    if len(over) == 0:
        return over
    if points is None or len(points) == 0:
        return over
    reach = reach or effective_spacing(cfg) * 1.2
    centres = mesh.triangles[over].mean(axis=1)
    pts = np.asarray(points, dtype=float)
    far = np.ones(len(over), dtype=bool)
    for a in range(0, len(pts), 256):                 # blocks keep memory small on big models
        d = np.linalg.norm(centres[:, None, :] - pts[None, a:a + 256, :], axis=2).min(axis=1)
        far &= d > reach
    return over[far]


def island_points(layers, layer_z, islands) -> np.ndarray:
    """One contact point at the centre of each detected island (layer, polygon), for "support all islands"."""
    out = []
    for i, poly in islands:
        c = poly.representative_point()
        out.append([c.x, c.y, layer_z[i] - 0.001 if i < len(layer_z) else 0.0])
    return np.array(out, dtype=float).reshape(-1, 3)


class _Underside:
    """Height map of the lowest model surface over each XY cell (conservative), for keeping branches clear."""

    def __init__(self, mesh: Mesh, cell: float = 1.0):
        tris = mesh.triangles
        # a scan's triangles are mostly smaller than a cell: the bounding box of such a triangle touches at
        # most 2 x 2 cells, marked directly below; only the bigger ones go through the general rasterisation
        ext = (tris[:, :, :2].max(axis=1) - tris[:, :, :2].min(axis=1)).max(axis=1)
        corners = np.asarray(mesh.vertices)
        small = tris[ext <= cell]
        tris = tris[ext > cell]
        # split large triangles so a bounding-box rasterisation stays tight
        for _ in range(8):
            edges = np.linalg.norm(tris[:, [1, 2, 0], :2] - tris[:, :, :2], axis=2).max(axis=1)
            big = edges > cell * 2
            if not big.any():
                break
            t = tris[big]
            m01, m12, m20 = (t[:, 0] + t[:, 1]) / 2, (t[:, 1] + t[:, 2]) / 2, (t[:, 2] + t[:, 0]) / 2
            split = np.concatenate([np.stack([t[:, 0], m01, m20], 1), np.stack([m01, t[:, 1], m12], 1),
                                    np.stack([m20, m12, t[:, 2]], 1), np.stack([m01, m12, m20], 1)])
            tris = np.concatenate([tris[~big], split])
        self.cell = cell
        lo = corners[:, :2].min(axis=0) - cell
        hi = corners[:, :2].max(axis=0) + cell
        self.origin = lo
        self.shape = (int(np.ceil((hi[0] - lo[0]) / cell)) + 1, int(np.ceil((hi[1] - lo[1]) / cell)) + 1)
        grid = np.full(self.shape, np.inf)
        i0 = np.floor((tris[:, :, 0].min(axis=1) - lo[0]) / cell).astype(int)
        i1 = np.floor((tris[:, :, 0].max(axis=1) - lo[0]) / cell).astype(int)
        j0 = np.floor((tris[:, :, 1].min(axis=1) - lo[1]) / cell).astype(int)
        j1 = np.floor((tris[:, :, 1].max(axis=1) - lo[1]) / cell).astype(int)
        w, h = i1 - i0 + 1, j1 - j0 + 1
        count = w * h
        tri = np.repeat(np.arange(len(tris)), count)
        k = np.arange(count.sum()) - np.repeat(np.cumsum(count) - count, count)
        ii = i0[tri] + k % w[tri]
        jj = j0[tri] + k // w[tri]
        np.minimum.at(grid, (ii, jj), tris[:, :, 2].min(axis=1)[tri])
        if len(small):
            zmin = small[:, :, 2].min(axis=1)
            si = np.floor((small[:, :, 0] - lo[0]) / cell).astype(int)
            sj = np.floor((small[:, :, 1] - lo[1]) / cell).astype(int)
            for ii in (si.min(axis=1), si.max(axis=1)):
                for jj in (sj.min(axis=1), sj.max(axis=1)):
                    np.minimum.at(grid, (ii, jj), zmin)
        # dilate by one cell so branch thickness and diagonal neighbours are covered
        pad = np.pad(grid, 1, constant_values=np.inf)
        self.grid = np.min([pad[1 + dx:1 + dx + self.shape[0], 1 + dy:1 + dy + self.shape[1]]
                            for dx in (-1, 0, 1) for dy in (-1, 0, 1)], axis=0)

    def at(self, xy: np.ndarray) -> np.ndarray:
        idx = np.floor((np.asarray(xy) - self.origin) / self.cell).astype(int)
        inside = (idx[..., 0] >= 0) & (idx[..., 0] < self.shape[0]) & (idx[..., 1] >= 0) & (idx[..., 1] < self.shape[1])
        out = np.full(idx.shape[:-1], np.inf)
        out[inside] = self.grid[idx[inside][:, 0], idx[inside][:, 1]]
        return out

    def clear(self, a: np.ndarray, b: np.ndarray, margin: float) -> bool:
        """True if the straight segment a->b stays ``margin`` below the model everywhere (start excluded)."""
        t = np.linspace(0.15, 1.0, 8)[:, None]
        pts = a + (b - a) * t
        return bool(np.all(pts[:, 2] < self.at(pts[:, :2]) - margin))


def _grow_trees(starts: np.ndarray, under: _Underside, cfg: Config, floor: float, radius):
    """Greedily merge branch ends pairwise (highest meeting point first) into trees.

    Returns (segments [(p, q, r_p, r_q, tips)], roots [(point, weight, tips)]); ``tips`` are start indices."""
    tan_a = math.tan(math.radians(min(max(cfg["sla_branch_angle"], 5.0), 75.0)))
    max_d = cfg["sla_branch_reach"] or max(6.0, effective_spacing(cfg) * 4)
    nodes = [np.array(p, dtype=np.float64) for p in starts]
    weights = [1] * len(nodes)
    members = [(k,) for k in range(len(nodes))]     # which tips feed each branch end
    segments = []
    while len(nodes) > 1:
        x = np.array(nodes)
        w = np.array(weights)
        d = np.linalg.norm(x[:, None, :2] - x[None, :, :2], axis=2)
        mz = np.minimum(x[:, None, 2], x[None, :, 2]) - d / 2 / tan_a
        ok = (d <= max_d) & (mz > floor) & np.triu(np.ones_like(d, dtype=bool), 1)
        if not ok.any():
            break
        cand = np.argwhere(ok)
        order = np.argsort(-mz[ok])[:200]
        merged = False
        for ci in order:
            i, j = cand[ci]
            total = w[i] + w[j]
            m = np.array([(x[i, 0] + x[j, 0]) / 2, (x[i, 1] + x[j, 1]) / 2, mz[i, j]])
            r_m = radius(total)
            if not (under.clear(x[i], m, r_m + 0.5) and under.clear(x[j], m, r_m + 0.5)):
                continue
            segments.append((x[i], m, radius(w[i]), r_m, members[i]))
            segments.append((x[j], m, radius(w[j]), r_m, members[j]))
            joined = members[i] + members[j]
            for k in sorted((i, j), reverse=True):
                del nodes[k]
                del weights[k]
                del members[k]
            nodes.append(m)
            weights.append(int(total))
            members.append(joined)
            merged = True
            break
        if not merged:
            break
    return segments, list(zip(nodes, weights, members))


def _braces(pillars: list, under: "_Underside", cfg: Config, segs: int) -> list[Mesh]:
    """Zig-zag struts between each pillar and its nearest neighbours, every brace interval in height."""
    step = cfg["sla_brace_spacing"]
    reach = max(8.0, effective_spacing(cfg) * 3)
    xy = np.array([[p[0], p[1]] for p in pillars])
    done, out = set(), []
    for i, (x, y, z0, z1, r) in enumerate(pillars):
        d = np.hypot(*(xy - xy[i]).T)
        for j in np.argsort(d)[1:3]:                 # two nearest neighbours
            key = (min(i, j), max(i, j))
            if d[j] > reach or key in done:
                continue
            done.add(key)
            lo = max(z0, pillars[j][2]) + 0.5
            hi = min(z1, pillars[j][3]) - 0.5
            rb = min(r, pillars[j][4]) * 0.5
            z, flip = lo, False
            while z + step <= hi:
                a = np.array([x, y, z + (step if flip else 0)])
                b = np.array([pillars[j][0], pillars[j][1], z + (0 if flip else step)])
                if under.clear(a, b, rb + 0.5) and under.clear(b, a, rb + 0.5):
                    out.append(tube(a, b, rb, rb, max(4, segs // 2)))
                z += step
                flip = not flip
    return out


SHAPE_SEGMENTS = {"cylinder": SEGMENTS, "prism": 6, "cube": 4}


def _sample_convex(poly, n: int | None = None) -> np.ndarray:
    """n points on a convex polygon's boundary at evenly spaced angles around its centroid. By default
    enough of them to sit at most ~0.6 mm apart at the far end: 48 on a 76 mm jaw raft were 5 mm apart there,
    and the chords cut its round ends through the outer support's foot (it stood half over nothing)."""
    c = np.array(poly.centroid.coords[0])
    big = max(poly.bounds[2] - poly.bounds[0], poly.bounds[3] - poly.bounds[1]) * 2 + 1
    if n is None:
        far = float(np.max(np.hypot(*(np.asarray(poly.exterior.coords) - c).T)))
        n = int(min(max(48, math.ceil(2 * math.pi * far / 0.6)), 720))
    pts = []
    ring = poly.exterior
    for a in np.linspace(0, 2 * np.pi, n, endpoint=False):
        far = c + big * np.array([np.cos(a), np.sin(a)])
        hit = LineString([tuple(c), tuple(far)]).intersection(ring)
        coords = [np.array(g.coords[0]) for g in getattr(hit, "geoms", [hit]) if not g.is_empty]
        pts.append(max(coords, key=lambda q: np.hypot(*(q - c))) if coords else c)
    return np.array(pts)


def _slab(poly, z0: float, z1: float, slope_deg: float) -> Mesh:
    """Convex raft slab; with a slope below 90 degrees its top edge is set back (chamfered sides)."""
    inset = 0.0 if slope_deg >= 89.9 else (z1 - z0) / math.tan(math.radians(slope_deg))
    bottom = poly
    top = poly.buffer(-inset) if inset > 0 else poly
    if top.is_empty or top.area < poly.area * 0.2:
        top = poly
    b = _sample_convex(bottom)
    t = _sample_convex(top, len(b))
    n = len(b)
    v = np.vstack([np.column_stack([b, np.full(n, z0)]), np.column_stack([t, np.full(n, z1)]),
                   [[*b.mean(axis=0), z0], [*t.mean(axis=0), z1]]])
    i = np.arange(n)
    j = (i + 1) % n
    sides = np.vstack([np.column_stack([i, j, i + n]), np.column_stack([j, j + n, i + n])])
    caps = np.vstack([np.column_stack([np.full(n, 2 * n), j, i]), np.column_stack([np.full(n, 2 * n + 1), i + n, j + n])])
    return Mesh(v, np.vstack([sides, caps]), "Raft")


def _letters(text: str):
    """The outline of a raft code's letters: made by the window (fonts need it) and handed along with a
    build - a build in the worker pool has no window, and skipped the code and the tab it stands on (the
    lab: Raft & label chosen for 12 parts, only one got it). None when there are no fonts here."""
    from .mesh_tools import _TEXT_CACHE, text_polygons
    hit = _TEXT_CACHE.get((text[:24], 2.0, ""))
    if hit is not None:
        return hit
    from PySide6.QtGui import QGuiApplication
    if QGuiApplication.instance() is None:         # the command line: no fonts
        return None
    return text_polygons(text[:24], 2.0)


def _code_on_raft(text: str, room, raft: float, engrave: float, avoid=None):
    """Where the code goes on the part's own raft. Underside (``engrave`` > 0): mirrored, cut into the
    side on the plate - returns ("under", polygons). Top: standing up on the raft, clear of the support
    feet (``avoid``) - returns ("top", polygons). None when it does not fit at a readable size (or there
    are no fonts here)."""
    try:
        from shapely import affinity
        base = _letters(text)
        if base is None:                           # no fonts here (the command line): no label
            return None
    except Exception:          # pragma: no cover - no Qt fonts here
        return None
    if base.is_empty or room is None or room.is_empty:
        return None
    if engrave > 0:
        placed = fit_text(affinity.scale(base, -1.0, 1.0, origin=(0, 0)), room.buffer(-0.4), min_height=1.0)
        if placed is not None:
            return "under", placed
    top_room = room.buffer(-0.4)
    placed = None
    if avoid is not None and not avoid.is_empty:          # clear of the support feet when there is room
        placed = fit_text(base, top_room.difference(avoid), min_height=1.0)
    if placed is None:
        placed = fit_text(base, top_room)
    return ("top", placed) if placed is not None else None


_FITS: dict = {}


def fit_text(text, room, min_height: float = 0.7, max_height: float = 3.0):
    """``text`` (polygons, 2 mm tall, horizontal) placed wholly inside ``room`` as big as fits (up to
    ``max_height``), or None: straight along the room's long axis, or - on an arch-shaped or otherwise
    bent room (a bridge's raft) - bent along the room's centre line when that lets it be bigger. Kept per
    text and room: the search (a bent room's centre line above all) was half of a raft change's time, again
    for the same raft at every change back to its type."""
    if text.is_empty or room.is_empty:
        return None
    import hashlib
    key = (hashlib.blake2b(shapely.to_wkb(text), digest_size=16).digest(),
           hashlib.blake2b(shapely.to_wkb(room), digest_size=16).digest(), float(min_height), float(max_height))
    with _MEMO_LOCK:
        if key in _FITS:
            hit = _FITS.pop(key)
            _FITS[key] = hit
            return hit
    hit = _fit_text(text, room, min_height, max_height)
    with _MEMO_LOCK:
        _FITS[key] = hit
        while len(_FITS) > 512:
            _FITS.pop(next(iter(_FITS)))
    return hit


def _fit_text(text, room, min_height: float, max_height: float):
    room = room.buffer(0)
    shapely.prepare(room)
    straight = _fit_straight(text, room, min_height, max_height)
    if straight is not None and straight[1] >= max_height * 0.999:
        return straight[0]
    # a room that fills most of its rectangle is not bent: bending cannot do better, skip the costly search
    if room.area >= 0.7 * room.minimum_rotated_rectangle.area:
        return straight[0] if straight is not None else None
    curved = _fit_curved(text, room, min_height, max_height)
    if curved is not None and (straight is None or curved[1] > straight[1] * 1.3):
        return curved[0]
    return straight[0] if straight is not None else None


def _fit_straight(text, room, min_height: float, max_height: float):
    from shapely import affinity
    rect = room.minimum_rotated_rectangle
    xy = np.asarray(rect.exterior.coords)[:4]
    edges = [xy[(k + 1) % 4] - xy[k] for k in range(2)]
    long_edge = max(edges, key=lambda e: float(np.hypot(*e)))
    angle = float(np.degrees(np.arctan2(long_edge[1], long_edge[0])))
    if angle > 90:
        angle -= 180
    elif angle <= -90:
        angle += 180                                   # read left to right, never upside down
    length = float(np.hypot(*long_edge))
    width = float(min(np.hypot(*e) for e in edges))
    tx0, ty0, tx1, ty1 = text.bounds
    tw, th = tx1 - tx0, ty1 - ty0
    centred = affinity.translate(text, -(tx0 + tx1) / 2, -(ty0 + ty1) / 2)
    c = np.asarray(rect.centroid.coords[0])
    axis = long_edge / max(np.hypot(*long_edge), 1e-9)
    k = min(0.92 * length / max(tw, 1e-6), 0.8 * width / max(th, 1e-6), max_height / max(th, 1e-6))
    while k * th >= min_height:
        piece = affinity.rotate(affinity.scale(centred, k, k, origin=(0, 0)), angle, origin=(0, 0))
        span = max(0.0, (length - k * tw) / 2)
        for off in (0.0, -0.25, 0.25, -0.5, 0.5, -0.75, 0.75):
            p = c + axis * off * span
            cand = affinity.translate(piece, p[0], p[1])
            if room.contains(cand):
                return cand, k * th
        k *= 0.9
    return None


def centre_line(room, step: float | None = None) -> np.ndarray | None:
    """The longest path through the room's medial axis (the line midway between its sides), smoothed:
    for an arch-shaped raft, the arch's middle curve. Points in order; None for a degenerate room."""
    import heapq
    if room.is_empty or room.area <= 1e-6:
        return None
    if room.geom_type == "MultiPolygon":
        room = max(room.geoms, key=lambda g: g.area)
    x0, y0, x1, y1 = room.bounds
    if step is None:
        step = max(0.1, min(0.4, min(x1 - x0, y1 - y0) / 12))
    step = max(step, room.length / 400)                    # at most ~400 boundary points: the Voronoi stays fast
    room = room.simplify(step * 0.25)
    ring_pts = []
    for ring in [room.exterior, *room.interiors]:
        ring_pts.append(np.asarray(shapely.segmentize(ring, step).coords)[:-1])
    pts = np.vstack(ring_pts)
    if len(pts) < 4:
        return None
    edges = shapely.voronoi_polygons(MultiPoint(pts), only_edges=True)
    inner = room.buffer(-step * 0.5)
    if inner.is_empty:
        return None
    shapely.prepare(inner)
    graph: dict = {}
    for e in getattr(edges, "geoms", [edges]):
        if not inner.contains(e):
            continue
        cs = np.asarray(e.coords)
        a, b = tuple(np.round(cs[0], 6)), tuple(np.round(cs[-1], 6))
        w = float(np.hypot(*(cs[-1] - cs[0])))
        graph.setdefault(a, []).append((b, w))
        graph.setdefault(b, []).append((a, w))
    if len(graph) < 2:
        return None

    def farthest(start):
        dist, prev, heap = {start: 0.0}, {start: None}, [(0.0, start)]
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist[u]:
                continue
            for v, w in graph[u]:
                if d + w < dist.get(v, float("inf")):
                    dist[v], prev[v] = d + w, u
                    heapq.heappush(heap, (d + w, v))
        end = max(dist, key=dist.get)
        return end, prev

    # the medial axis of the largest connected piece: start from its middle
    start = max(graph, key=lambda n: room.boundary.distance(shapely.Point(n)))
    a, _ = farthest(start)
    b, prev = farthest(a)
    path = []
    while b is not None:
        path.append(b)
        b = prev[b]
    path = np.array(path)
    if len(path) < 2:
        return None
    # resample evenly, then smooth over about a tooth's width: the bumps of each tooth along the outline
    # must not make the text wave, only the arch's own bend should remain
    seg = np.hypot(*np.diff(path, axis=0).T)
    sl = np.concatenate([[0.0], np.cumsum(seg)])
    if sl[-1] <= 1e-6:
        return None
    u = np.linspace(0, sl[-1], max(8, int(sl[-1] / 0.25)))
    path = np.column_stack([np.interp(u, sl, path[:, 0]), np.interp(u, sl, path[:, 1])])
    win = max(3, int(min(8.0, sl[-1] / 3) / 0.25) | 1)
    kernel = np.hanning(win + 2)[1:-1]
    kernel /= kernel.sum()
    for _ in range(2):
        padded = np.vstack([np.repeat(path[:1], win // 2, axis=0), path, np.repeat(path[-1:], win // 2, axis=0)])
        path = np.column_stack([np.convolve(padded[:, k], kernel, mode="valid") for k in range(2)])
    return path


def _bend(text, path: np.ndarray, start: float, k: float):
    """``text`` (centred on y = 0, starting at x = 0) scaled by ``k`` and bent along ``path`` from arc
    length ``start``: x runs along the path, y along its left normal."""
    seg = np.diff(path, axis=0)
    seglen = np.hypot(seg[:, 0], seg[:, 1])
    s = np.concatenate([[0.0], np.cumsum(seglen)])
    tang = seg / np.maximum(seglen, 1e-12)[:, None]
    # tangent at each path point (averaged), so the bend has no kinks at the joints
    tp = np.vstack([tang[:1], tang[:-1] + tang[1:], tang[-1:]])
    tp /= np.maximum(np.hypot(tp[:, 0], tp[:, 1]), 1e-12)[:, None]

    def warp(xy):
        u = start + xy[:, 0] * k
        px = np.interp(u, s, path[:, 0])
        py = np.interp(u, s, path[:, 1])
        tx = np.interp(u, s, tp[:, 0])
        ty = np.interp(u, s, tp[:, 1])
        n = np.hypot(tx, ty)
        tx, ty = tx / np.maximum(n, 1e-12), ty / np.maximum(n, 1e-12)
        v = xy[:, 1] * k
        return np.column_stack([px - ty * v, py + tx * v])

    bent = shapely.transform(text, warp)
    return bent if bent.is_valid else bent.buffer(0)


def _fit_curved(text, room, min_height: float, max_height: float):
    from shapely import affinity
    path = centre_line(room)
    if path is None:
        return None
    seg = np.diff(path, axis=0)
    normal_y = float(np.sum(seg[:, 0]))                    # left normal of (dx, dy) has y = dx
    if normal_y < 0:
        path = path[::-1]                                  # letters stand up, read left to right
    s_total = float(np.sum(np.hypot(*np.diff(path, axis=0).T)))
    tx0, ty0, tx1, ty1 = text.bounds
    tw, th = tx1 - tx0, ty1 - ty0
    if tw <= 1e-6 or th <= 1e-6 or s_total <= 1e-6:
        return None
    base = affinity.translate(text, -tx0, -(ty0 + ty1) / 2)
    base = shapely.segmentize(base, max(th / 10, 0.02))   # enough points for the letters to bend smoothly
    edge = room.boundary                                   # (a raft in several pieces has no single outline)
    half = float(np.min([edge.distance(shapely.Point(p)) for p in path[len(path) // 4: 3 * len(path) // 4 + 1]]))
    k = min(0.95 * s_total / tw, max_height / th, max(1.9 * half, min_height) / th)
    while k * th >= min_height:
        span = max(0.0, s_total - k * tw)
        for off in (0.5, 0.375, 0.625, 0.25, 0.75, 0.125, 0.875):
            cand = _bend(base, path, span * off, k)
            if not cand.is_empty and room.contains(cand):
                return cand, k * th
        k *= 0.92
    return None


def hex_edges(bounds, cell: float) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Wall segments of a honeycomb (flat-topped hexagons, ``cell`` = distance between opposite walls)
    covering ``bounds`` = (minx, miny, maxx, maxy); each wall is listed once."""
    minx, miny, maxx, maxy = bounds
    r = cell / math.sqrt(3.0)                       # centre-to-corner
    dx, dy = 1.5 * r, cell                          # column and row spacing
    edges = {}
    col = 0
    x = minx - r
    while x <= maxx + r:
        y = miny - cell + (cell / 2 if col % 2 else 0.0)
        while y <= maxy + cell:
            corners = [(round(x + r * math.cos(math.radians(60 * k)), 6), round(y + r * math.sin(math.radians(60 * k)), 6))
                       for k in range(6)]
            for k in range(6):
                a, b = corners[k], corners[(k + 1) % 6]
                edges[(min(a, b), max(a, b))] = True
            y += dy
        x += dx
        col += 1
    return list(edges)


def _hex_walls(hull, cell: float, width: float) -> list:
    """Honeycomb walls covering the raft outline (2D wall rectangles, slightly overlapping at the corners)."""
    out = []
    half = max(width, 0.3) / 2
    for a, b in hex_edges(hull.bounds, max(cell, 1.0)):
        a, b = np.asarray(a), np.asarray(b)
        d = b - a
        length = float(np.hypot(*d))
        if length < 1e-6:
            continue
        u = d / length
        n = np.array([-u[1], u[0]]) * half
        a2, b2 = a - u * half, b + u * half          # overlap at the corners: walls join without gaps
        out.append(ShapelyPolygon([tuple(a2 - n), tuple(b2 - n), tuple(b2 + n), tuple(a2 + n)]))
    return out


_OUTLINES: dict = {}


def tooth_outline(mesh: Mesh, inset: float, levels: int = 16):
    """The part's outline seen from above (the union of its cross-sections at several heights), set back by
    ``inset``: a "mini tiny" raft never reaches past the tooth it carries. The sections are kept per part
    (they took ~0.1 s a part, again at every raft change - and again for each raft type, whose inset
    differs: tiny after solid lite sliced every part once more); the inset is applied to the kept shape."""
    key = (*mesh_digest(mesh), levels)
    with _MEMO_LOCK:
        hit = _OUTLINES.pop(key, None)
    if hit is None:
        hit = {"shape": _tooth_sections(mesh, levels)}
    with _MEMO_LOCK:
        _OUTLINES[key] = hit
        while len(_OUTLINES) > 256:
            _OUTLINES.pop(next(iter(_OUTLINES)))
    shape = hit["shape"]
    if shape.is_empty:
        return shape
    inset = float(inset)
    done = hit.get(inset)
    if done is None:
        done = shape.buffer(-inset) if inset > 0 else shape
        done = done.simplify(0.02) if not done.is_empty else done
        hit[inset] = done
    return done


OUTLINE_RAFTS = ("tiny", "raft_label", "solid_lite")      # the raft types made from the part's outline


def needs_outline(mesh: Mesh, cfg: Config, levels: int = 16) -> bool:
    """Would this part's raft work out its outline (not kept yet)?"""
    if cfg["sla_raft_type"] not in OUTLINE_RAFTS:
        return False
    with _MEMO_LOCK:
        return (*mesh_digest(mesh), levels) not in _OUTLINES


def outline_job(mesh: Mesh, levels: int = 16):
    """A part's outline sections, for the worker pool (a plate's parts at once at the first tiny / solid
    lite raft: one by one in the window's build thread it took ~2.4 s for 17 parts)."""
    return (*mesh_digest(mesh), levels), _tooth_sections(mesh, levels)


def keep_outline(key, shape) -> None:
    with _MEMO_LOCK:
        if key not in _OUTLINES:
            _OUTLINES[key] = {"shape": shape}
            while len(_OUTLINES) > 256:
                _OUTLINES.pop(next(iter(_OUTLINES)))


def _tooth_sections(mesh: Mesh, levels: int):
    from .slicing import slice_mesh
    lo, hi = mesh.bounds
    if hi[2] - lo[2] <= 1e-6:
        return ShapelyPolygon()
    planes = list(np.linspace(lo[2], hi[2], levels + 2)[1:-1])
    shape = unary_union([g for g in slice_mesh(mesh, planes, 0.05) if not g.is_empty])
    if shape.is_empty:
        return ShapelyPolygon()
    return shape.buffer(0.2).buffer(-0.2)           # close slivers between neighbouring sections


def _rafts(feet: list, cfg: Config, pad: float, radii: list | None = None, outline_shape=None,
           label: str = "", frame=None) -> list[Mesh]:
    """Raft geometry under the support feet for the chosen raft type, with ``label`` (a tooth's case code
    or the model's name) on the raft itself: engraved, mirrored, into its underside or standing on top."""
    if cfg["sla_raft_type"] == "raft_label":
        return _raft_and_label(feet, cfg, pad, radii, outline_shape, label, frame)
    plan = _raft_plan(feet, cfg, pad, radii, outline_shape)
    if plan is None:
        return []
    raft = cfg["sla_raft_thickness"]
    shape, room, hull = plan
    code = None
    if label and raft >= 0.4:
        depth = cfg["sla_raft_label_depth"]
        engrave = depth if cfg["sla_raft_label_side"] == "bottom" and raft >= depth + 0.3 else 0.0
        default_r = max(cfg["sla_base_diameter"] / 2, pad / 2)
        feet_zone = unary_union([MultiPoint([tuple(np.asarray(q)[:2])]).buffer(
            (radii[k] if radii is not None and k < len(radii) else default_r) + 0.3, quad_segs=6)
            for k, q in enumerate(feet)])
        if hull is not None and cfg["sla_raft_slope"] < 89.9:   # the solid raft's top is set back
            room_top = hull.buffer(-raft / math.tan(math.radians(cfg["sla_raft_slope"])))
        else:
            room_top = room
        if outline_shape is not None and not outline_shape.is_empty:
            # a raft that follows the part's outline: the code under the part itself, never out on the pads
            # under the feet near its edge (they made the room wider there, and the code slid out onto them)
            inner = room.intersection(outline_shape)
            if not inner.is_empty and inner.area > 1.0:
                room = inner
                room_top = room_top.intersection(outline_shape) if not room_top.is_empty else room_top
        try:
            code = _code_on_raft(label, room if engrave else room_top, raft, engrave, feet_zone)
            if code is not None and code[0] == "top" and engrave:
                code = _code_on_raft(label, room_top, raft, 0.0, feet_zone)
        except Exception:              # a label must never cost the part its supports and raft
            code = None
    from .mesh_tools import extrude
    if code is None:
        if hull is not None:
            return [_slab(hull, 0.0, raft, cfg["sla_raft_slope"])]
        return [extrude(shape, 0.0, raft, "Raft")] if not shape.is_empty else []
    where, text = code
    # a patterned or mini raft gets a solid floor under the code, inside its own outline
    if hull is not None:                               # the slab's own (sampled) outline, edge to edge
        floor = ShapelyPolygon(_sample_convex(hull)).buffer(0)
    else:
        floor = unary_union([shape, text.buffer(0.8).intersection(room)]).buffer(0)
    if where == "under":
        depth = cfg["sla_raft_label_depth"]
        top = _slab(hull, depth, raft, cfg["sla_raft_slope"]) if hull is not None else extrude(floor, depth, raft, "Raft")
        return [extrude(floor.difference(text), 0.0, depth, "Raft"), top]
    body = _slab(hull, 0.0, raft, cfg["sla_raft_slope"]) if hull is not None else extrude(floor, 0.0, raft, "Raft")
    return [body, extrude(text, raft - 0.01, raft + 0.4, "Raft label")]


LABEL_RAFT_MARGIN = 0.8     # how far the "raft & label" raft reaches past the model's outline (mm)
MOON_WIDTH = 5.0            # width of its crescent tab
MOON_WRAP = 3.0             # how far back along the model's sides the crescent reaches


def _label_raft_core(feet: list, cfg: Config, pad: float, radii: list | None, outline_shape):
    """The "raft & label" raft without its tab: the model's outline seen from above plus a little, and a
    pad under every foot (no foot is left standing on the plate)."""
    default_r = max(cfg["sla_base_diameter"] / 2, pad / 2)
    pieces = [MultiPoint([tuple(np.asarray(q)[:2])]).buffer(
        max(radii[k] if radii is not None and k < len(radii) else default_r, 0.3) + 0.4, quad_segs=8)
        for k, q in enumerate(feet)]
    if outline_shape is not None and not outline_shape.is_empty:
        pieces.append(outline_shape.buffer(LABEL_RAFT_MARGIN, quad_segs=8))
    core = unary_union(pieces).buffer(1.0, quad_segs=8).buffer(-1.0, quad_segs=8)   # one smooth piece
    return core.simplify(0.02) if not core.is_empty else core


FOOT_PAST_OUTLINE = 2.05   # how far the pads under the outer feet reach past the outline, at most (measured on
#                            the lab's plates: 0.9-2.02 mm)


def solid_lite_reach(outline):
    """What a "solid lite" raft may cover, from the part's outline alone (for the layout, before the supports
    exist): the outline with the pads of its outer feet, and the bulges round its small round parts (found as
    the raft itself finds them - on the outline simplified by 0.02 mm - a little more readily)."""
    outline = outline.simplify(0.02)
    knobs = round_knobs(outline, max_r=5.5, min_turn=85.0, min_len=2.2)
    return unary_union([outline.buffer(FOOT_PAST_OUTLINE, quad_segs=6)] +
                       [k.buffer(KNOB_BULGE + LABEL_RAFT_MARGIN + 0.1, quad_segs=8) for k in knobs])


KNOB_BULGE = 2.2          # how far a "solid lite" raft reaches past a small round part of the outline (mm)


def round_knobs(outline, max_r: float = 5.0, min_turn: float = 100.0, step: float = 0.2, win: float = 0.8,
                min_len: float = 2.5) -> list:
    """Stretches of a part's outline (seen from above) that stand out in a small round bulge - a ball at the
    edge of a bridge, a round pontic: convex, curving tighter than ``max_r`` mm, turning ``min_turn`` degrees
    or more (a plain corner turns 90) along at least ``min_len`` mm, and not the whole outline (a small round
    crown is not a bulge). Each as a LineString along the outline."""
    out = []
    for poly in getattr(outline.simplify(0.005), "geoms", [outline.simplify(0.005)]):
        if poly.is_empty or poly.geom_type != "Polygon":
            continue
        ring = poly.exterior
        coords = list(ring.coords) if ring.is_ccw else list(ring.coords)[::-1]
        line = LineString(coords)
        length = line.length
        n = max(16, int(length / step))
        if n < 16:
            continue
        pts = np.array([line.interpolate(i * length / n).coords[0] for i in range(n)])
        d = np.roll(pts, -1, axis=0) - pts
        ang = np.unwrap(np.arctan2(d[:, 1], d[:, 0]))
        turn = np.diff(np.r_[ang, ang[0] + 2 * math.pi])          # ccw: + where the outline bends outward
        seg = length / n
        k = max(1, int(win / seg))
        smooth = np.convolve(np.r_[turn[-k:], turn, turn[:k]], np.ones(2 * k + 1) / (2 * k + 1), "same")[k:-k]
        mark = (smooth > 0) & (seg / np.maximum(smooth, 1e-9) < max_r)
        if mark.all() or not mark.any():
            continue
        start = int(np.argmin(mark))                   # from a sample outside every bulge: runs never wrap
        run = []
        for i in list(np.roll(np.arange(n), -start)) + [start]:
            if mark[i]:
                run.append(i)
                continue
            if run and len(run) >= 2 and math.degrees(float(turn[run].sum())) >= min_turn \
                    and len(run) * seg >= min_len and math.degrees(float(turn[run].sum())) <= 300:
                out.append(LineString(pts[run]))
            run = []
    return out


def _solid_lite(feet: list, cfg: Config, pad: float, radii: list | None, outline_shape):
    """The "solid lite" raft: solid, along the part's outline (+0.8 mm, a pad under every foot), reaching
    ``KNOB_BULGE`` mm further out around each small round part of the outline, so a ball at the edge stands
    well inside the raft instead of over its edge."""
    core = _label_raft_core(feet, cfg, pad, radii, outline_shape)
    if core.is_empty or outline_shape is None or outline_shape.is_empty:
        return core
    knobs = round_knobs(outline_shape)
    if not knobs:
        return core
    bulge = unary_union([k.buffer(KNOB_BULGE + LABEL_RAFT_MARGIN, quad_segs=12) for k in knobs])
    shape = unary_union([core, bulge]).buffer(0.6, quad_segs=8).buffer(-0.6, quad_segs=8)
    return shape.simplify(0.02) if not shape.is_empty else core


def tab_direction(outline, frame=None) -> np.ndarray:
    """Which way (a unit vector on the plate) a raft & label tab sticks out: along the part's own x, or its
    own y when the part is clearly longer that way, toward + (``frame`` = ``SceneObject.plate_frame``;
    None = the plate's X / Y). Taken from the outline's extent along those two directions only, so the
    auto layout (a coarse outline) and the support build (the exact one) pick the same end."""
    fx, fy = (np.asarray(frame[0], float), np.asarray(frame[1], float)) if frame is not None else \
        (np.array([1.0, 0.0]), np.array([0.0, 1.0]))
    pts = np.asarray([c for g in getattr(outline, "geoms", [outline]) if not g.is_empty
                      for c in g.exterior.coords]) if not outline.is_empty else np.zeros((0, 2))
    if len(pts) < 3:
        return fx
    ext_x, ext_y = float(np.ptp(pts @ fx)), float(np.ptp(pts @ fy))
    return fy if ext_y > 1.15 * ext_x else fx


def label_moon(core, outline_shape=None, frame=None):
    """The crescent tab for the code: a band ``MOON_WIDTH`` wide hugging the end of the model's long axis,
    reaching ``MOON_WRAP`` back along its sides, round at the tips. Empty when there is no room.
    ``frame``: the part's own (x, y) directions on the plate (``SceneObject.plate_frame``); the tab goes at
    its +x end (+y for a part lying along its y), so it turns with the part. None = the plate's X / Y."""
    body = outline_shape if outline_shape is not None and not outline_shape.is_empty else core
    if core.is_empty or body.is_empty:
        return ShapelyPolygon()
    axis = tab_direction(body, frame)       # the same end every time: +x (or +y on a part lying along y)
    lo, hi = np.asarray(body.bounds[:2]), np.asarray(body.bounds[2:])
    n = float(np.hypot(*(hi - lo)))
    if n < 1e-6:
        return ShapelyPolygon()
    side = np.array([-axis[1], axis[0]])
    c = np.asarray(core.centroid.coords[0])
    end = float(np.max(np.asarray(core.exterior.coords if core.geom_type == "Polygon" else
                                  [p for g in core.geoms for p in g.exterior.coords]) @ axis))
    base = c + axis * (end - float(c @ axis) - MOON_WRAP)
    far = 4 * (MOON_WIDTH + n)
    half = ShapelyPolygon([tuple(base + side * far), tuple(base + side * far + axis * far),
                           tuple(base - side * far + axis * far), tuple(base - side * far)])
    ring = core.buffer(MOON_WIDTH, quad_segs=12).difference(core.buffer(-0.01))
    moon = ring.intersection(half).buffer(-1.2, quad_segs=8).buffer(1.2, quad_segs=8)
    if moon.is_empty:
        return ShapelyPolygon()
    moon = max(getattr(moon, "geoms", [moon]), key=lambda g: g.area)
    return moon


def _raft_and_label(feet: list, cfg: Config, pad: float, radii: list | None, outline_shape, label: str,
                    frame=None) -> list[Mesh]:
    """The "raft & label" raft: narrow, along the model's outline, with a crescent tab at the model's end
    carrying ``label`` embossed on top (above the long-exposed bottom layers, so it prints sharp)."""
    from .mesh_tools import extrude
    raft = cfg["sla_raft_thickness"]
    if raft <= 0 or not feet:
        return []
    core = _label_raft_core(feet, cfg, pad, radii, outline_shape)
    if core.is_empty:
        return []
    text = None
    if label and raft >= 0.4:
        moon = label_moon(core, outline_shape, frame)
        if not moon.is_empty:
            try:
                base = _letters(label)
                if base is not None:       # no fonts here (the command line): no code
                    text = fit_text(base, moon.buffer(-0.5), min_height=1.0) if not base.is_empty else None
            except Exception:              # a label must never cost the part its supports and raft
                text = None
        if text is not None:
            core = unary_union([core, moon]).buffer(0)
    parts = [extrude(core, 0.0, raft, "Raft")]
    if text is not None:
        parts.append(extrude(text, raft - 0.01, raft + 0.4, "Raft label"))
    return parts


def _raft_plan(feet: list, cfg: Config, pad: float, radii: list | None = None, outline_shape=None):
    """(raft outline as built, the area inside its outer edge, the solid raft's hull or None) for the
    chosen raft type; None for no raft."""
    kind = cfg["sla_raft_type"]
    raft = cfg["sla_raft_thickness"]
    if kind == "none" or raft <= 0 or not feet:
        return None
    if kind == "raft_label":
        core = _label_raft_core(feet, cfg, pad, radii, outline_shape)
        return (core, core, None) if not core.is_empty else None
    if kind == "solid_lite":
        shape = _solid_lite(feet, cfg, pad, radii, outline_shape)
        return (shape, shape, None) if not shape.is_empty else None
    if kind == "tiny":
        # the tooth's own outline, a little smaller - and a pad under every foot outside it: the feet stand
        # at the raft's height, so outside the outline (or with no outline found) they hung 1 mm in the air
        default_r = max(cfg["sla_base_diameter"] / 2, pad / 2)
        pads = [MultiPoint([tuple(np.asarray(q)[:2])]).buffer(
            max(radii[k] if radii is not None and k < len(radii) else default_r, 0.3) + 0.2, quad_segs=8)
            for k, q in enumerate(feet)]
        pieces = pads + ([outline_shape] if outline_shape is not None and not outline_shape.is_empty else [])
        shape = unary_union(pieces).buffer(0)
        # slivers of the outline with no area (a zero-width wall 1 mm high stood beside a die's raft)
        parts = [g for g in getattr(shape, "geoms", [shape]) if g.area >= 0.01]
        shape = unary_union(parts) if parts else ShapelyPolygon()
        return (shape, shape, None) if not shape.is_empty else None
    pts = np.array(feet)
    margin = pad + cfg["sla_raft_margin"]
    scale = math.sqrt(max(cfg["sla_raft_area_ratio"], 1.0) / 100.0)

    # the solid raft's top is set back from its edge by its slope: the feet stand on the top, so the edge
    # reaches past them by that much too (a 12 deg slope set the top back 4.8 mm, past the 2 mm margin, and
    # the outer feet stood over the slope with a gap under them)
    slope = cfg["sla_raft_slope"]
    setback = raft / math.tan(math.radians(slope)) if kind == "solid" and 0 < slope < 89.9 else 0.0

    def outline(group):
        hull = MultiPoint([tuple(q) for q in group]).convex_hull.buffer(margin, quad_segs=6)  # hull first: buffering thousands of points was ~1 s
        if scale != 1:
            hull = shapely_scale(hull, scale, scale, origin="centroid")
        # never smaller than the feet (Raft area under 100% left the outer ones standing beside it, in the
        # air) plus the top's set-back
        widest = max([float(r) for r in (radii or [])] + [pad * 0.5])        # a wide base (7.8 mm) too
        # x1.45: a square (cube) base reaches its corners at ~1.42x its half-width
        feet_hull = MultiPoint([tuple(q) for q in group]).convex_hull.buffer(widest * 1.45 + 0.5 + setback, quad_segs=6)
        if not feet_hull.within(hull):
            hull = hull.union(feet_hull).convex_hull
        return hull

    if kind == "mini":
        # a small pad under every support foot (as PreForm's mini rafts); overlapping pads join, so the raft
        # follows the supports with open gaps between them instead of one slab under the whole model
        default_r = max(cfg["sla_base_diameter"] / 2, pad / 2)
        pads = []
        for k, q in enumerate(pts):
            foot_r = radii[k] if radii is not None and k < len(radii) else default_r
            pads.append(MultiPoint([tuple(q[:2])]).buffer(max(foot_r, 0.3) * scale + cfg["sla_raft_margin"] * 0.5,
                                                         quad_segs=8))
        shape = unary_union(pads)
        # feet closer than the joining distance are tied by a bar, so a cluster prints as one piece
        reach = cfg["sla_raft_group_reach"]
        bars = []
        for a in range(len(pts)):
            d = np.hypot(*(pts[:, :2] - pts[a, :2]).T)
            for b in np.flatnonzero((d > 0) & (d < reach)):
                if b > a and not shape.contains(LineString([tuple(pts[a, :2]), tuple(pts[b, :2])])):
                    bars.append(LineString([tuple(pts[a, :2]), tuple(pts[b, :2])]).buffer(
                        max(cfg["sla_raft_bar_width"], 0.6) / 2, cap_style="flat"))
        if bars:
            shape = unary_union([shape, *bars])
        shape = shape.simplify(0.01)
        return (shape, shape, None) if not shape.is_empty else None
    hull = outline(pts)
    if kind in ("grid", "hexagon"):
        # outline band, a pad under every foot and the pattern, merged in 2D and extruded once: one clean
        # solid slices fast (overlapping slabs made every raft layer take the slow path for messy layers)
        width = max(cfg["sla_raft_bar_width"], 0.3)
        band = hull.exterior.buffer(max(width * 0.66, 0.3), join_style="mitre").intersection(hull.buffer(0.01))
        pieces = [band]
        # every foot stands on a pad just wider than its own base, never over a gap of the pattern
        default_r = max(cfg["sla_base_diameter"] / 2, pad / 2)
        for k, q in enumerate(pts):
            foot_r = radii[k] if radii is not None and k < len(radii) else default_r
            pieces.append(MultiPoint([tuple(q)]).buffer(max(foot_r, 0.3) + 0.4, quad_segs=6))
        if kind == "hexagon":
            pieces += _hex_walls(hull, cfg["sla_raft_bar_spacing"], width)
        else:
            minx, miny, maxx, maxy = hull.bounds
            step, half = cfg["sla_raft_bar_spacing"], width / 2
            for y in np.arange(miny + step / 2, maxy, step):
                pieces.append(ShapelyPolygon([(minx, y - half), (maxx, y - half), (maxx, y + half), (minx, y + half)]))
            for x in np.arange(minx + step / 2, maxx, step):
                pieces.append(ShapelyPolygon([(x - half, miny), (x + half, miny), (x + half, maxy), (x - half, maxy)]))
        shape = unary_union(pieces).intersection(hull).buffer(0)
        shape = shape.simplify(0.01)
        return (shape, hull, None) if not shape.is_empty else None
    return hull, hull, hull


def head_style(values: dict) -> str:
    """The support head style. Upright with a head tilt set is Adaptive: settings saved before there was a
    style leaned their heads with the tilt alone (picking Upright sets the tilt to 0). Adaptive with a 0 tilt
    leans nowhere, so it is Upright - the picture shown is what is built. Vertical (a curved head) leans 45 deg
    when no tilt is set."""
    style = values.get("sla_head_style", "upright")
    tilt = float(values.get("sla_head_tilt") or 0)
    if style == "upright" and tilt > 0:
        return "adaptive"
    if style == "adaptive" and tilt <= 0:
        return "upright"           # an adaptive head with no tilt does not lean: it is what the screen shows
    return style


def build_supports(mesh: Mesh, cfg: Config, points: np.ndarray | None = None, owners: dict | None = None,
                   cache: dict | None = None, label: str = "", label_frame=None, hand_back: bool = False):
    """Support geometry for a model that already sits at its elevated height.

    ``points`` are contact points in the same coordinates (None = generate them automatically).
    Returns the support mesh and the points that actually got a support. With ``owners`` (a dict),
    it is filled with "faces": the owner group of every support face (-1 = raft) and "groups": for each
    group the indices of ``points`` it belongs to, so a click on any part of a support can find it.
    ``cache`` (a dict kept by the caller for this exact mesh) keeps the ray and underside indexes
    between calls, which makes re-building after adding or removing one support quick."""
    cache = {} if cache is None else cache
    if points is None:
        points = auto_support_points(mesh, cfg)
    points = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    tip_r = cfg["sla_tip_diameter"] / 2
    pillar_r = max(cfg["sla_pillar_diameter"] / 2, tip_r)
    raft = 0.0 if cfg["sla_raft_type"] == "none" else cfg["sla_raft_thickness"]
    skey = structure_key(mesh, cfg, points)
    with _MEMO_LOCK:
        hit = _STRUCTURES.pop(skey, None)
        if hit is not None:
            _STRUCTURES[skey] = hit
    if hit is not None:
        return _finish(mesh, cfg, hit, owners, label, label_frame)
    if "caster" not in cache:
        cache["caster"] = caster_for(mesh)
    caster = cache["caster"]
    depth = cfg["sla_contact_depth"]
    on_model = cfg["sla_supports_on_model"]
    head_len = cfg["sla_head_length"] or max(1.0, pillar_r * 3)
    # the head must reach past the depth it sinks into the model: shorter (a 0.03 mm head, or a 2 mm contact
    # depth with the 1.8 mm default head) the pillar's top was inside the model, every support was taken
    # for one running through it and none was built
    head_len = max(head_len, 2.0 * depth + 0.4)      # its wide half stays out of the model (see blocked)
    segs = SHAPE_SEGMENTS.get(cfg["sla_pillar_shape"], SEGMENTS)
    base_shape = cfg["sla_base_shape"]
    sphere_tip = cfg["sla_tip_shape"] == "sphere"
    tree = cfg["sla_support_type"] == "tree"
    style = head_style(cfg.values)
    # upright: never leaning; adaptive: the head tilt; vertical (a curved head): the tilt, 45 deg unless set
    tilt_deg = 0.0 if style == "upright" else (cfg["sla_head_tilt"] or 45.0)
    max_tilt = math.radians(tilt_deg)
    curved = style == "vertical"
    widen = cfg["sla_pillar_widening"] / 100.0 / 10.0      # extra radius fraction per mm of height
    parts, feet, used, tree_tips, pillars = [], [], [], [], []
    foot_radii = []                    # footprint radius of each foot's base (pads under it on patterned rafts)
    part_owner, groups, tip_index = [], [], []
    cur = [-1]                         # owner group of the parts being added

    class _Parts(list):
        def append(self, m):           # every part remembers which support it belongs to
            super().append(m)
            part_owner.append(cur[0])

        def __iadd__(self, more):
            for m in more:
                self.append(m)
            return self

    parts = _Parts()

    def own(indices) -> None:
        groups.append(tuple(int(i) for i in indices))
        cur[0] = len(groups) - 1

    def widened(r, height):
        return r * (1.0 + widen * max(height, 0.0))

    def head_direction(p):
        """Unit vector from the contact point down along the head: the surface normal, limited to ``max_tilt``."""
        if max_tilt <= 0:
            return None
        z, faces = caster.hits(p[0], p[1])
        if len(z) == 0:
            return None
        n = caster.normals[faces[int(np.argmin(np.abs(z - p[2])))]]
        if n[2] >= -1e-3:
            return None
        horiz = math.hypot(n[0], n[1])
        ang = min(math.atan2(horiz, -n[2]), max_tilt)
        if ang < math.radians(2) or horiz < 1e-9:
            return None
        return np.array([n[0] / horiz * math.sin(ang), n[1] / horiz * math.sin(ang), -math.cos(ang)])

    def foot_on_bed(x, y, r, top):
        """Base standing on the raft (or the plate), from there up to at most ``top``. Returns its top height."""
        feet.append(np.array([x, y]))
        base_r = cfg["sla_base_diameter"] / 2 or r * 2
        foot_radii.append(r if base_shape == "none" else base_r * 1.2 if base_shape == "cube" else base_r)
        if base_shape == "none":
            return raft - 0.05
        h = min(cfg["sla_base_thickness"], (top - raft) * 0.5)
        if base_shape == "disk":
            parts.append(frustum(base_r, base_r, h + 0.05, segs, raft - 0.05, (x, y)))
        elif base_shape == "cube":
            parts.append(frustum(base_r * 1.2, base_r * 1.2, h + 0.05, 4, raft - 0.05, (x, y)))
        else:
            parts.append(frustum(base_r, r, h + 0.05, segs, raft - 0.05, (x, y)))
        return raft + h

    def head(x, y, top, h, r_body, tip=None):
        if tip is None:
            parts.append(frustum(r_body, tip_r, h, segs, top - h, (x, y)))
            tip = np.array([x, y, top])
        elif curved:   # a curved head: up out of the pillar, bending into the surface's normal at the tip
            pts = head_curve(np.array([x, y, top - h]), tip)
            k = len(pts) - 1
            for i in range(k):
                ra = r_body + (tip_r - r_body) * i / k
                rb = r_body + (tip_r - r_body) * (i + 1) / k
                parts.append(tube(pts[i], pts[i + 1], ra, rb, segs))
                if i:
                    parts.append(ball(pts[i], ra, 3, segs))      # smooth joints along the bend
            parts.append(ball(pts[0], r_body, 3, segs))
        else:      # leaning head from the top of the pillar to the contact point
            parts.append(tube([x, y, top - h], tip, r_body, tip_r, segs))
            parts.append(ball([x, y, top - h], r_body, 3, segs))
        if sphere_tip:
            parts.append(ball(tip - [0, 0, tip_r * 0.3], tip_r * 1.25, 4, 10))

    def head_curve(a, tip, n: int = 6):
        """Points of a curved head from the pillar's top ``a`` to ``tip``: it leaves the pillar straight up and
        meets the surface along the head's own lean (a cubic Bezier), so the arc is smooth at both ends."""
        span = float(np.linalg.norm(tip - a))
        lean = tip - a
        lean = lean / (np.linalg.norm(lean) or 1.0)
        c1 = a + np.array([0.0, 0.0, 0.5 * span])
        c2 = tip - lean * (0.35 * span)
        t = np.linspace(0.0, 1.0, n + 1)[:, None]
        return ((1 - t) ** 3) * a + 3 * ((1 - t) ** 2) * t * c1 + 3 * (1 - t) * (t ** 2) * c2 + (t ** 3) * tip

    def blocked(x, y, top, h_len, bottom, contact, tip):
        """Would this support run through the model anywhere but its own tip? (its column, the wide part
        of its head, or a leaning head's arm)"""
        # the ring is checked at half the radius: a pillar's edge grazing the edge of a wall leaves a sliver
        # nobody sees, a pillar that really runs through the model is caught on its core
        # a pillar standing on the model sinks its foot into the (often sloped) surface it stands on
        start = bottom + (0.05 if bottom <= raft + 1e-6 else 2.0 * pillar_r)
        if caster.column_blocked(x, y, 0.5 * widened(pillar_r, top - h_len - bottom), start, top - h_len):
            return True
        if tip is None:
            if caster.column_blocked(x, y, 0.5 * pillar_r, top - h_len, top - h_len / 2):
                return True
            return caster.column_blocked(x, y, 0.0, top - h_len / 2, contact[2] - 0.05)
        a = np.array([x, y, top - h_len])
        # the arm up to the surface (the contact): past it the tip is meant to be inside the model - checked
        # to the tip, a deep contact (2 mm) took every leaning support for one running through the model
        c = np.asarray(contact, dtype=float)
        line = head_curve(a, c)[:-1] if curved else [a + (c - a) * t for t in (0.0, 0.2, 0.4, 0.6, 0.8, 0.9)]
        if any(caster.inside(q) for q in line):
            return True
        # and its thickness: a thick arm, or one squeezed into a narrow gap, went into a wall beside it
        # though its centre line stayed clear
        axis = c - a
        n = float(np.linalg.norm(axis))
        if n < 1e-9:
            return False
        axis /= n
        side = np.cross(axis, [0.0, 0.0, 1.0])
        if np.linalg.norm(side) < 1e-6:
            side = np.array([1.0, 0.0, 0.0])
        side /= np.linalg.norm(side)
        other = np.cross(axis, side)
        r = 0.7 * pillar_r
        for i, q in enumerate(line):
            if i == len(line) - 1 and not curved:
                continue                                 # next to the contact the head is meant to touch
            for off in (side, -side, other, -other):
                if caster.inside(np.asarray(q) + off * r):
                    return True
        return False

    arm = head_len

    def clear_side(p):
        """A slanted head from the contact down and out to a pillar beside it, in the first direction whose
        arm and pillar stay clear of the model (closest to vertical first); None if there is none."""
        for tilt in (25.0, 40.0, 55.0):
            t = math.radians(tilt)
            for k in range(8):
                f = 2 * math.pi * k / 8
                dd = np.array([math.sin(t) * math.cos(f), math.sin(t) * math.sin(f), -math.cos(t)])
                q = p + dd * arm
                b = caster.base_below(q)
                if b > 0 and not on_model:
                    continue
                bed = b <= 1e-6
                lo = raft if bed else b
                tp = q[2] + arm
                if tp - lo - arm < 0.5:
                    continue
                tip = p - dd * depth
                if not blocked(q[0], q[1], tp, arm, lo, p, tip):
                    return dd, tip, q[0], q[1], tp, lo, bed, tp - lo, arm
        return None

    set_depth = depth
    for index, p in enumerate(points):
        contact = underside_contact(caster, p)
        if contact is None:
            continue                     # nothing to hold from below here (e.g. a point on top of the part)
        p = contact
        own([index])
        # never deeper than 40% of the wall above the contact: 2 mm into a crown's 1 mm wall came out through
        # its fitting surface (the head stood inside the crown)
        depth = set_depth
        zs, _faces = caster.hits(p[0], p[1])
        above = zs[zs > p[2] + 1e-3] if len(zs) else zs
        if len(above):
            depth = min(set_depth, max(0.05, 0.4 * float(above.min() - p[2])))
        d = head_direction(p)
        tip = None
        if d is not None:
            # the pillar stands under the far end of the leaning head
            tip = p - d * depth
            q = p + d * head_len
            if caster.base_below(q) > 0 and caster.base_below(p) <= 0:
                d, tip = None, None        # leaning would put the pillar on the model: stay vertical
        base = caster.base_below(p if d is None else q)
        if base > 0 and not on_model:
            continue  # the pillar would have to stand on the model
        if d is None:
            x, y, top = p
            top += depth  # penetrate into the model for a solid bond
        else:
            x, y = q[0], q[1]
            top = q[2] + head_len
        on_bed = base <= 1e-6
        bottom = raft if on_bed else base
        height = top - bottom
        if height < 0.5:
            continue
        h_len = head_len if d is not None else min(head_len, height * 0.5)
        if d is None and h_len < 2.0 * depth + 0.4:
            # a short support with a deep contact: its head cannot reach past the depth - it sinks in less
            # (dropped as one running through the model before: a 2 mm depth under 4 mm supports built none)
            sink = max(0.05, (h_len - 0.4) / 2.0)
            top -= depth - sink
            height = top - bottom
            h_len = min(head_len, height * 0.5)
        if d is not None and (height - h_len < 0.5 or blocked(x, y, top, h_len, bottom, p, tip)):
            # too close to the plate to lean, or the leaning arm / its pillar would cut through the
            # model: a vertical head instead
            d, tip = None, None
            x, y, top = p[0], p[1], p[2] + depth
            base = caster.base_below(p)
            on_bed = base <= 1e-6
            bottom = raft if on_bed else base
            height = top - bottom
            if height < 0.5 or (not on_bed and not on_model):
                continue
            h_len = min(head_len, height * 0.5)
            if h_len < 2.0 * depth + 0.4:                # as above: a short support sinks in less
                top -= depth - max(0.05, (h_len - 0.4) / 2.0)
                height = top - bottom
                h_len = min(head_len, height * 0.5)
        if d is None and blocked(x, y, top, h_len, bottom, p, None):
            # no straight way down: stand the pillar a little to the side, where the way is clear, and
            # reach the contact with a slanted head (as a leaning head does)
            way = clear_side(p)
            if way is None:
                continue                 # no way down that stays clear of the model
            d, tip, x, y, top, bottom, on_bed, height, h_len = way
        used.append(p)
        if tree and on_bed and height > h_len + 3.0:
            # the head is built now; the branch below it is decided when the trees are grown
            head(x, y, top, h_len, pillar_r * 0.8, tip)
            tree_tips.append(np.array([x, y, top - h_len]))
            tip_index.append(index)
            continue
        r_low = widened(pillar_r, top - h_len - bottom) if on_bed else pillar_r
        if on_bed:
            body_z = foot_on_bed(x, y, r_low, top - h_len)
        else:
            foot = min(h_len, height * 0.25)
            parts.append(frustum(tip_r, pillar_r, foot + depth, segs, bottom - depth, (x, y)))
            body_z = bottom + foot
        body_h = top - h_len - body_z
        if body_h > 0:
            parts.append(frustum(r_low, pillar_r, body_h + 0.01, segs, body_z, (x, y)))
            if on_bed:
                pillars.append((x, y, body_z, top - h_len, pillar_r))
        head(x, y, top, h_len, pillar_r, tip)

    def underside():
        if "under" not in cache:
            cache["under"] = _Underside(mesh)
        return cache["under"]

    if tree_tips:
        under = underside()
        branch_r = pillar_r * 0.8

        def radius(weight):
            return min(pillar_r * 2.0, branch_r * math.sqrt(weight))

        segments, roots = _grow_trees(np.array(tree_tips), under, cfg, raft + 3.0, radius)
        for a, b, ra, rb, tips in segments:
            own([tip_index[t] for t in tips])
            parts.append(tube(a, b, ra, rb, segs))
            parts.append(ball(a, ra, 3, SEGMENTS))
            parts.append(ball(b, rb, 3, SEGMENTS))
        for node, weight, tips in roots:
            own([tip_index[t] for t in tips])
            r = radius(weight)
            r_low = widened(r, node[2] - raft)
            body_z = foot_on_bed(node[0], node[1], r_low, node[2])
            if node[2] > body_z:
                parts.append(frustum(r_low, r, node[2] - body_z + 0.01, segs, body_z, (node[0], node[1])))
                pillars.append((node[0], node[1], body_z, node[2], r))
            parts.append(ball(node, r, 3, SEGMENTS))

    cur[0] = -1                        # braces and rafts are shared
    if cfg["sla_bracing"] and len(pillars) > 1:
        parts += _braces(pillars, underside(), cfg, segs)

    structure = Mesh.merge(list(parts), "Supports") if parts else None
    if structure is not None and len(structure.vertices):
        # nothing below the plate: with thick pillars a branch's round joint near the plate is wider than its
        # height above it (the overnight test: -0.26 mm on a bridge) - flattened onto the plate, as printed
        np.maximum(structure.vertices[:, 2], -0.05, out=structure.vertices[:, 2])
    face_owner = np.concatenate([np.full(len(m.faces), o, dtype=np.int64) for m, o in zip(parts, part_owner)]) \
        if parts else np.zeros(0, dtype=np.int64)
    built = (structure, face_owner, tuple(groups), [f.copy() for f in feet], list(foot_radii),
             np.array(used).reshape(-1, 3), pillar_r)
    if not hand_back:                    # a worker hands it back to the window, which keeps it (not each worker)
        keep_structure(skey, built)
    if owners is not None and hand_back:
        owners["_structure"] = (skey, built)     # for a worker to hand back to the window
    return _finish(mesh, cfg, built, owners, label, label_frame)


def structure_key(mesh: Mesh, cfg: Config, points) -> tuple:
    points = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    raft = 0.0 if cfg["sla_raft_type"] == "none" else cfg["sla_raft_thickness"]
    return (*mesh_digest(mesh), points.tobytes(), raft,
            repr(sorted((k, v) for k, v in cfg.values.items() if k.startswith("sla_") and not _raft_only(k))))


def mesh_digest(mesh: Mesh) -> tuple:
    """(faces, digest of the vertices, digest of the faces) - a digest, not hash(): that is salted per process,
    and structures built in the worker pool are kept in the window. Kept on the mesh (a jaw took ~37 ms, on
    the window's thread for every part waiting to be built)."""
    hit = mesh.__dict__.get("_digest")
    if hit is not None and hit[0] is mesh.vertices and hit[1] is mesh.faces:
        return hit[2]
    import hashlib
    value = (len(mesh.faces), hashlib.blake2b(mesh.vertices.tobytes(), digest_size=16).digest(),
             hashlib.blake2b(mesh.faces.tobytes(), digest_size=16).digest())
    mesh.__dict__["_digest"] = (mesh.vertices, mesh.faces, value)
    return value


def has_structure(mesh: Mesh, cfg: Config, points) -> bool:
    """Is this part's support structure already built (only its raft changed)? Then it is quick to finish."""
    key = structure_key(mesh, cfg, points)
    with _MEMO_LOCK:
        return key in _STRUCTURES


def keep_structure(skey, built) -> None:
    with _MEMO_LOCK:
        _STRUCTURES.pop(skey, None)
        _STRUCTURES[skey] = built
        while len(_STRUCTURES) > 1 and sum(len(v[0].faces) if v[0] is not None else 0
                                           for v in _STRUCTURES.values()) > STRUCTURE_FACE_BUDGET:
            _STRUCTURES.pop(next(iter(_STRUCTURES)))


def points_job(mesh: Mesh, matrix, lift: float, cfg: Config):
    """One part's automatic support points (placed, raised by ``lift``), for the worker pool: a plate's parts
    on every core at once, and the window's thread is not held up meanwhile (in a thread it was, ~0.8 s)."""
    world = mesh.transform(matrix).translated([0, 0, lift])
    report = {}
    return auto_support_points(world, cfg, report), report


def build_part(world: Mesh, cfg: Config, points, label: str, label_frame, to_local, texts: dict | None = None):
    """One part's support structure in its own coordinates, with the click owners - for the worker pool, so
    a full plate's supports are built on every core at once (one after another, a support change on 20
    parts took ~10 s). ``texts``: the label's letters, made on the main thread (fonts need it)."""
    if texts:
        from . import mesh_tools
        mesh_tools._TEXT_CACHE.update(texts)
    owners = {}
    try:
        mesh, _ = build_supports(world, cfg, points, owners=owners, label=label, label_frame=label_frame,
                                 hand_back=True)
    except Exception as exc:      # this part only: the others of the batch are still shown
        return None, {"_error": f"{type(exc).__name__}: {exc}"}
    local = mesh.transform(np.linalg.inv(to_local)) if len(mesh.faces) else None
    return local, owners          # owners["_structure"]: the structure, for the window to keep


def _footprint_raft(mesh: Mesh, cfg: Config) -> list[Mesh]:
    """A part standing on its raft (support height 0: no room for supports under it) gets the raft under its
    own footprint as well: only the supports' feet had one, and with none (or one for an overhang inside) the
    part was lifted by the raft's thickness over nothing - its first layers printed in the air."""
    raft = cfg["sla_raft_thickness"]
    if cfg["sla_raft_type"] == "none" or raft <= 0 or len(mesh.faces) == 0:
        return []
    z0 = float(mesh.bounds[0][2])
    if z0 - raft > 0.3:
        return []
    from .slicing import slice_mesh
    from .mesh_tools import extrude
    foot = slice_mesh(mesh, [z0 + 0.06], 0.05)[0]
    if foot.is_empty or foot.area < 0.05:
        return []
    shape = foot.buffer(max(cfg["sla_raft_margin"] * 0.5, 0.5), quad_segs=6).buffer(0)
    return [extrude(shape, 0.0, raft + 0.05, "Raft")] if not shape.is_empty else []


def _finish(mesh: Mesh, cfg: Config, built, owners, label, label_frame):
    """The raft under a built support structure, and the two merged."""
    structure, face_owner, groups, feet, foot_radii, used, pillar_r = built
    tiny = None
    if feet and cfg["sla_raft_type"] in OUTLINE_RAFTS:
        tiny = tooth_outline(mesh, cfg["sla_raft_tiny_inset"] if cfg["sla_raft_type"] == "tiny" else 0.0)
    # the caller chooses the text (the model's name, or a tooth's SOD case code); "" = no label
    rafts = _rafts(feet, cfg, pillar_r * 4, foot_radii, tiny, label, label_frame)
    rafts += _footprint_raft(mesh, cfg)
    pieces = ([structure] if structure is not None else []) + list(rafts)
    merged = Mesh.merge(pieces, "Supports")
    if owners is not None:
        owners["faces"] = np.concatenate([face_owner] + [np.full(len(m.faces), -1, dtype=np.int64) for m in rafts]) \
            if pieces else np.zeros(0, dtype=np.int64)
        owners["groups"] = list(groups)
    return merged, used.copy()


def _signed_area(p: np.ndarray) -> float:
    return 0.5 * float(np.dot(p[:, 0], np.roll(p[:, 1], -1)) - np.dot(p[:, 1], np.roll(p[:, 0], -1)))


# ------------------------------------------------------------------ joined rafts
def raft_outline(supports: Mesh | None, thickness: float):
    """A part's raft seen from above: the triangles of its support structure that lie within the raft's
    thickness (the raft, and the feet that stand in it), as one shape. Empty when it has no raft."""
    from shapely import polygons, union_all
    if supports is None or len(supports.faces) == 0 or thickness <= 0:
        return ShapelyPolygon()
    tri = supports.vertices[supports.faces]
    low = tri[:, :, 2].max(axis=1) <= thickness + 0.02
    tri = tri[low][:, :, :2]
    if len(tri) == 0:
        return ShapelyPolygon()
    area = 0.5 * np.abs((tri[:, 1, 0] - tri[:, 0, 0]) * (tri[:, 2, 1] - tri[:, 0, 1])
                        - (tri[:, 2, 0] - tri[:, 0, 0]) * (tri[:, 1, 1] - tri[:, 0, 1]))
    tri = tri[area > 1e-6]
    if len(tri) == 0:
        return ShapelyPolygon()
    polys = polygons(np.concatenate([tri, tri[:, :1]], axis=1))
    # the support's triangles seen from above meet at near-identical points: GEOS can fail on them ("found two
    # shells in EdgeRing list", "Ring edge missing") - then on a fine grid (0.1 um), then grown by 1 um
    for attempt in (lambda: union_all(polys),
                    lambda: union_all(shapely.set_precision(polys, 1e-4)),
                    lambda: union_all(shapely.buffer(polys, 1e-3, quad_segs=1))):
        try:
            return attempt().buffer(0.05).buffer(-0.05)
        except shapely.errors.GEOSException:
            continue
    return ShapelyPolygon()


NEIGHBOUR_GAP = 5.0      # "join every neighbour": the joints beyond the tree only where two rafts come this close


def raft_joints(outlines: list, thickness, width: float = 10.0, reach: float = 30.0,
                notch: float = 1.0, obstacles=None, every_neighbour: bool = False, nearest: bool = False):
    """Joints that make the rafts of a plate one piece (the lab's "join all rafts"): between each two
    neighbouring rafts - the nearest ones, as a tree, so every raft is reached once - a solid strip ``width``
    mm wide on the plate, as thick as the thinner of the two rafts (``thickness``: one value, or one per
    outline). Next to each raft a ``notch`` mm wide groove, half as thick, breaks cleanly to free that model.
    Rafts further than ``reach`` apart are not joined; a joint never runs over another raft or over
    ``obstacles`` (parts standing on the plate, feet of parts with no raft). Each joint must really reach both
    rafts - else a narrower one, else the next nearest pair. ``nearest`` (the lab's "join at the nearest
    point", used with ``every_neighbour``): every raft is also joined to the raft nearest to it, and each
    joint sits where the two rafts come closest (not in the middle of where they face each other). Returns
    (mesh, number of pieces the plate comes off in)."""
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points
    from shapely.strtree import STRtree
    from .mesh_tools import extrude
    thick = list(thickness) if isinstance(thickness, (list, tuple)) else [thickness] * len(outlines)
    pairs_in = [(o, float(t)) for o, t in zip(outlines, thick) if o is not None and not o.is_empty and t > 1e-6]
    shapes = [o for o, _t in pairs_in]
    tks = [t for _o, t in pairs_in]
    n = len(shapes)
    empty = Mesh(np.zeros((0, 3)), np.zeros((0, 3), dtype=np.int64), "Raft joints")
    if n < 2:
        return empty, n
    block = None if obstacles is None or obstacles.is_empty else obstacles.buffer(0.6)
    tree = STRtree(shapes)
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    # each raft's own grown / shrunk outlines, worked out once (every pair and width tried did them again:
    # 7 jaws joined up to 60 mm apart took ~8 s)
    memo: dict = {}

    def grown(k, d):
        key = (k, d)
        if key not in memo:
            memo[key] = shapes[k].buffer(d)
        return memo[key]

    def joint(gap, i, j, w):
        """The joint between rafts i and j, ``w`` wide - (solid part, notches) - or None when it would not
        join them (another raft or a part standing on the plate in the way)."""
        # where they face each other: the middle of that stretch (two straight edges facing each other gave the
        # nearest pair of corners, and a joint at the very end, half as wide). At the nearest point: only the
        # stretch where they come closest - the middle of it on parallel edges, the near end on tilted ones
        facing = shapes[i].boundary.intersection(shapes[j].buffer(gap + (0.05 if nearest else 0.5)))
        a0 = facing.centroid if not facing.is_empty else nearest_points(shapes[i], shapes[j])[0]
        a = nearest_points(shapes[i].boundary, a0)[0]
        b = nearest_points(shapes[j], a)[0]
        d = a.distance(b)
        if d < 1e-6:
            a, b = nearest_points(shapes[i], shapes[j])
            d = max(a.distance(b), 1e-6)
        dx, dy = b.x - a.x, b.y - a.y
        ux, uy = dx / d, dy / d
        nx, ny = -uy, ux
        mx, my = (a.x + b.x) / 2, (a.y + b.y) / 2
        # a band exactly ``w`` across, along the line between the two rafts
        far = d + w + 20.0
        slab = ShapelyPolygon([(mx + ux * far + nx * w / 2, my + uy * far + ny * w / 2),
                               (mx - ux * far + nx * w / 2, my - uy * far + ny * w / 2),
                               (mx - ux * far - nx * w / 2, my - uy * far - ny * w / 2),
                               (mx + ux * far - nx * w / 2, my + uy * far - ny * w / 2)])
        # each raft's part in the band, near the gap (not across a whole arch): the joint spans between them
        ends = [shapes[i].intersection(slab).intersection(Point(a.x, a.y).buffer(w)),
                shapes[j].intersection(slab).intersection(Point(b.x, b.y).buffer(w))]
        strip = unary_union(ends).convex_hull.intersection(slab)
        # only the gap between them (0.3 mm into each raft, so it is one piece with them)
        strip = strip.difference(unary_union([grown(i, -0.3), grown(j, -0.3)]))
        near = [int(k) for k in tree.query(strip, predicate="dwithin", distance=0.6) if k not in (i, j)]
        if near:
            strip = strip.difference(unary_union([grown(k, 0.6) for k in near]))
        if block is not None:
            strip = strip.difference(block)
        if strip.is_empty:
            return None
        # it must really join the two: one of its pieces touches both rafts (else another pair is tried)
        keep = [g for g in getattr(strip, "geoms", [strip])
                if g.area > 1e-3 and g.distance(shapes[i]) < 0.05 and g.distance(shapes[j]) < 0.05]
        if not keep:
            return None
        strip = unary_union(keep)
        # the notches: a groove next to each raft (one in the middle when the gap is short)
        if gap >= 2 * notch + 1.6:
            grooves = [grown(k, 0.8 + notch).difference(grown(k, 0.8)) for k in (i, j)]
        else:
            grooves = [shapes[i].buffer(gap / 2 + notch / 2).difference(shapes[i].buffer(max(0.0, gap / 2 - notch / 2)))]
        groove = unary_union(grooves).intersection(strip).difference(unary_union([shapes[i], shapes[j]]))
        return strip.difference(groove), groove

    # candidate pairs: only rafts within reach of each other (the index), nearest first
    gaps = []
    for i in range(n):
        for j in tree.query(shapes[i], predicate="dwithin", distance=reach):
            j = int(j)
            if j > i:
                gaps.append((shapes[i].distance(shapes[j]), i, j))
    gaps.sort()
    done_pairs: set = set()
    solid: dict = {}
    thin: dict = {}
    for gap, i, j in gaps:
        if gap > reach:
            break
        if find(i) == find(j):
            continue
        if gap < 0.05:                     # already touching: one piece without a joint
            parent[find(i)] = find(j)
            continue
        made = None
        for w in (width, width / 2, min(width, 3.0)):    # as wide as asked; narrower where there is less room
            made = joint(gap, i, j, w)
            if made is not None:
                break
        if made is None:
            continue
        parent[find(i)] = find(j)
        t = min(tks[i], tks[j])            # never above the thinner raft
        solid.setdefault(t, []).append(made[0])
        if not made[1].is_empty:
            thin.setdefault(t, []).append(made[1])
        done_pairs.add((i, j))
    if every_neighbour:
        # also every other pair of neighbouring rafts that a joint can reach straight across (another raft or a
        # part on the plate in between stops it), unless it would mostly lie on a joint already made
        made_all = unary_union([g for polys in solid.values() for g in polys])
        for gap, i, j in gaps:
            # only short joints where two rafts nearly meet (the lab: no wide plates across a gap)
            if gap > min(reach, NEIGHBOUR_GAP):
                break
            if (i, j) in done_pairs or gap < 0.05:
                continue
            made = None
            for w in (width, width / 2, min(width, 3.0)):
                made = joint(gap, i, j, w)
                if made is not None:
                    break
            if made is None:
                continue
            if not made_all.is_empty and made[0].intersection(made_all).area > 0.3 * made[0].area:
                continue
            done_pairs.add((i, j))
            made_all = made_all.union(made[0])
            t = min(tks[i], tks[j])
            solid.setdefault(t, []).append(made[0])
            if not made[1].is_empty:
                thin.setdefault(t, []).append(made[1])
    if nearest:
        # every raft to the raft nearest to it as well (the tree above may have reached it another way)
        made_all = unary_union([g for polys in solid.values() for g in polys])
        best: dict = {}
        for gap, i, j in gaps:
            for k in (i, j):
                if k not in best:
                    best[k] = (gap, i, j)
        for gap, i, j in sorted(set(best.values())):
            if (i, j) in done_pairs or gap < 0.05 or gap > reach:
                continue
            made = None
            for w in (width, width / 2, min(width, 3.0)):
                made = joint(gap, i, j, w)
                if made is not None:
                    break
            if made is None:
                continue
            if not made_all.is_empty and made[0].intersection(made_all).area > 0.3 * made[0].area:
                continue                   # mostly on a joint already made
            done_pairs.add((i, j))
            parent[find(i)] = find(j)
            made_all = made_all.union(made[0])
            t = min(tks[i], tks[j])
            solid.setdefault(t, []).append(made[0])
            if not made[1].is_empty:
                thin.setdefault(t, []).append(made[1])
    pieces = len({find(k) for k in range(n)})
    # stacked in bands of height, each band one shape: thick and thin joints and their notches used to be
    # separate solids sharing edges, and slicing them together joined loops of different solids - a raft
    # ringed by joints came out covered by a notch-thin layer of joint
    solid_u = {t: unary_union(polys).buffer(0) for t, polys in solid.items()}
    # the notch's height a hair off half the raft: exactly half (0.275 mm of a 0.55 mm raft) lies on a slicing
    # plane ((k + 0.5) layers), and slicing exactly at the band edge came out empty - one missing layer cut
    # the joint above it off from the raft (it printed loose)
    notch_u = {t / 2 + 0.0013: unary_union(polys).buffer(0) for t, polys in thin.items()}
    levels = sorted(set(solid_u) | set(notch_u))
    meshes = []
    z0 = 0.0
    for z1 in levels:
        band = unary_union([g for t, g in solid_u.items() if t >= z1 - 1e-9]
                           + [g for h, g in notch_u.items() if h >= z1 - 1e-9])
        if not band.is_empty:
            meshes.append(extrude(band.buffer(0), z0, z1, "Raft joints"))
        z0 = z1
    return (Mesh.merge(meshes, "Raft joints") if meshes else empty), pieces
