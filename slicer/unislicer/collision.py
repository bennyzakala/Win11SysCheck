"""Collision check between parts on the plate.

Each part becomes a coarse "column map": for every XY cell under it, the lowest and highest point of the
part there. Two parts collide (or risk touching) when they share a cell whose height ranges overlap, with a
clearance. This follows the real shape, so U-shaped dental arches nested into each other are not flagged
the way bounding boxes or convex hulls would be."""
from __future__ import annotations

import numpy as np

from .mesh import Mesh


class ColumnMap:
    def __init__(self, mesh: Mesh, cell: float = 0.5):
        tris = mesh.triangles
        # small triangles (a scan's are mostly < 0.5 mm) are covered by their corners: only the big ones are
        # split and sampled at corners, edge midpoints and centre (dense enough for a 0.5 mm grid)
        edges = np.linalg.norm(tris[:, [1, 2, 0], :2] - tris[:, :, :2], axis=2).max(axis=1)
        corners = np.asarray(mesh.vertices, dtype=np.float32)
        tris = tris[edges > cell]
        for _ in range(10):
            edges = np.linalg.norm(tris[:, [1, 2, 0], :2] - tris[:, :, :2], axis=2).max(axis=1)
            big = edges > cell * 1.5
            if not big.any():
                break
            t = tris[big]
            m01, m12, m20 = (t[:, 0] + t[:, 1]) / 2, (t[:, 1] + t[:, 2]) / 2, (t[:, 2] + t[:, 0]) / 2
            tris = np.concatenate([tris[~big], np.stack([t[:, 0], m01, m20], 1), np.stack([m01, t[:, 1], m12], 1),
                                   np.stack([m20, m12, t[:, 2]], 1), np.stack([m01, m12, m20], 1)])
        pts = np.concatenate([corners, tris.reshape(-1, 3).astype(np.float32), tris.mean(axis=1).astype(np.float32)])
        self.cell = cell
        self.origin = pts[:, :2].min(axis=0)
        ij = np.floor((pts[:, :2] - self.origin) / cell).astype(np.int64)
        self.shape = (int(ij[:, 0].max()) + 1, int(ij[:, 1].max()) + 1)
        flat = ij[:, 0] * self.shape[1] + ij[:, 1]
        n = self.shape[0] * self.shape[1]
        lo = np.full(n, np.inf)
        hi = np.full(n, -np.inf)
        order = np.argsort(flat, kind="stable")       # grouped reductions: much faster than ufunc.at
        f, z = flat[order], pts[order, 2]
        starts = np.flatnonzero(np.r_[True, f[1:] != f[:-1]])
        lo[f[starts]] = np.minimum.reduceat(z, starts)
        hi[f[starts]] = np.maximum.reduceat(z, starts)
        self.lo = lo.reshape(self.shape)
        self.hi = hi.reshape(self.shape)

    def shifted(self, dx: float, dy: float, dz: float = 0.0) -> "ColumnMap":
        out = object.__new__(ColumnMap)
        out.__dict__.update(self.__dict__)
        out.origin = self.origin + [dx, dy]
        if dz:
            out.lo, out.hi = self.lo + dz, self.hi + dz
        return out


def _dilate(lo, hi, r: int):
    """Grow occupied cells by ``r`` cells (clearance), keeping the widest height range."""
    if r <= 0:
        return lo, hi
    plo = np.pad(lo, r, constant_values=np.inf)
    phi = np.pad(hi, r, constant_values=-np.inf)
    out_lo, out_hi = lo.copy(), hi.copy()
    for dx in range(-r, r + 1):
        for dy in range(-r, r + 1):
            if dx * dx + dy * dy > r * r:
                continue
            out_lo = np.minimum(out_lo, plo[r + dx:r + dx + lo.shape[0], r + dy:r + dy + lo.shape[1]])
            out_hi = np.maximum(out_hi, phi[r + dx:r + dx + lo.shape[0], r + dy:r + dy + lo.shape[1]])
    return out_lo, out_hi


def touching(a: ColumnMap, b: ColumnMap, clearance: float = 0.5, where: bool = False):
    """``where``: the middles (x, y) of a's cells where they do, instead. True if the parts overlap or come closer than ``clearance`` (mm) anywhere - also when they come that
    close just outside each other's grid. ``b`` is grown by the clearance once and kept (_grown)."""
    cell = a.cell
    r = int(np.ceil(clearance / cell))
    alo_all = np.pad(a.lo, r, constant_values=np.inf)
    ahi_all = np.pad(a.hi, r, constant_values=-np.inf)
    off = np.round((b.origin - a.origin) / cell).astype(int) + r          # b's cell (0, 0) in that grid
    x0, y0 = max(0, off[0] - r), max(0, off[1] - r)
    x1, y1 = min(alo_all.shape[0], off[0] + b.shape[0] + r), min(alo_all.shape[1], off[1] + b.shape[1] + r)
    if x1 <= x0 or y1 <= y0:
        return np.zeros((0, 2)) if where else False
    alo, ahi = alo_all[x0:x1, y0:y1], ahi_all[x0:x1, y0:y1]
    glo, ghi = _grown(b, r)                       # b's cell (i, j) is (i + r, j + r) there
    blo = np.full(alo.shape, np.inf)
    bhi = np.full(alo.shape, -np.inf)
    gx0, gy0 = x0 - off[0] + r, y0 - off[1] + r
    sx0, sy0 = max(0, gx0), max(0, gy0)
    sx1, sy1 = min(glo.shape[0], gx0 + alo.shape[0]), min(glo.shape[1], gy0 + alo.shape[1])
    if sx1 > sx0 and sy1 > sy0:
        blo[sx0 - gx0:sx1 - gx0, sy0 - gy0:sy1 - gy0] = glo[sx0:sx1, sy0:sy1]
        bhi[sx0 - gx0:sx1 - gx0, sy0 - gy0:sy1 - gy0] = ghi[sx0:sx1, sy0:sy1]
    if where:
        hit = np.isfinite(alo) & np.isfinite(blo) & (alo <= bhi + clearance) & (blo <= ahi + clearance)
        return a.origin + (np.argwhere(hit) + [x0 - r + 0.5, y0 - r + 0.5]) * cell
    return _meet(alo, ahi, blo, bhi, clearance)


def _touching_window(a: ColumnMap, b: ColumnMap, clearance: float = 0.5) -> bool:
    """True if the parts overlap or come closer than ``clearance`` (mm) anywhere - also when they come that
    close just outside each other's grid (a gap of 0.3 mm between two parts' sides was missed before)."""
    cell = a.cell
    r = int(np.ceil(clearance / cell))
    # a's grid with r empty cells all round, so cells of b just outside it can still meet a's edge
    alo_all = np.pad(a.lo, r, constant_values=np.inf)
    ahi_all = np.pad(a.hi, r, constant_values=-np.inf)
    off = np.round((b.origin - a.origin) / cell).astype(int) + r          # b's cell (0, 0) in that grid
    x0, y0 = max(0, off[0] - r), max(0, off[1] - r)
    x1, y1 = min(alo_all.shape[0], off[0] + b.shape[0] + r), min(alo_all.shape[1], off[1] + b.shape[1] + r)
    if x1 <= x0 or y1 <= y0:
        return False
    alo, ahi = alo_all[x0:x1, y0:y1], ahi_all[x0:x1, y0:y1]
    # b sampled on the window grown by r more (its cells there reach into the window when grown), grown by
    # the clearance, then cut back to the window
    wx0, wy0 = x0 - r, y0 - r
    w = (x1 - x0 + 2 * r, y1 - y0 + 2 * r)
    blo = np.full(w, np.inf)
    bhi = np.full(w, -np.inf)
    bx0, by0 = wx0 - off[0], wy0 - off[1]
    sx0, sy0 = max(0, bx0), max(0, by0)
    sx1, sy1 = min(b.shape[0], bx0 + w[0]), min(b.shape[1], by0 + w[1])
    if sx1 > sx0 and sy1 > sy0:
        blo[sx0 - bx0:sx1 - bx0, sy0 - by0:sy1 - by0] = b.lo[sx0:sx1, sy0:sy1]
        bhi[sx0 - bx0:sx1 - bx0, sy0 - by0:sy1 - by0] = b.hi[sx0:sx1, sy0:sy1]
    blo, bhi = _dilate(blo, bhi, r)
    blo, bhi = blo[r:r + alo.shape[0], r:r + alo.shape[1]], bhi[r:r + alo.shape[0], r:r + alo.shape[1]]
    return _meet(alo, ahi, blo, bhi, clearance)


def _grown(b: ColumnMap, r: int):
    """``b``'s grid with r empty cells all round, grown by r cells - once per map (every pair it was in grew
    it again: on a full plate the window stalled up to 2 s, the lab's performance log)."""
    hit = b.__dict__.get("_grown")
    if hit is None or hit[0] != r or hit[1] is not b.lo:
        lo, hi = _dilate(np.pad(b.lo, r, constant_values=np.inf), np.pad(b.hi, r, constant_values=-np.inf), r)
        hit = (r, b.lo, lo, hi)
        b.__dict__["_grown"] = hit
    return hit[2], hit[3]


def _inner(m: ColumnMap):
    """For every cell the heights the part fills all over it and over the cells round it (none at its edge)."""
    hit = m.__dict__.get("_core")
    if hit is None or hit[0] is not m.lo:
        lo, hi = np.pad(m.lo, 1, constant_values=np.inf), np.pad(m.hi, 1, constant_values=-np.inf)
        for axis in (0, 1):
            lo = np.maximum(np.maximum(lo, np.roll(lo, 1, axis)), np.roll(lo, -1, axis))
            hi = np.minimum(np.minimum(hi, np.roll(hi, 1, axis)), np.roll(hi, -1, axis))
        hit = m.__dict__["_core"] = (m.lo, lo[1:-1, 1:-1], hi[1:-1, 1:-1])
    return hit[1], hit[2]


def surely(a: ColumnMap, b: ColumnMap, depth: float = 0.3) -> bool:
    """One part well inside the other: seen in the coarse maps already, no close look needed (20 parts lying on one
    another are 190 pairs of ~0.5 s each)."""
    off = np.round((b.origin - a.origin) / a.cell).astype(int)
    x0, y0 = max(0, off[0]), max(0, off[1])
    x1, y1 = min(a.shape[0], off[0] + b.shape[0]), min(a.shape[1], off[1] + b.shape[1])
    if x1 <= x0 or y1 <= y0:
        return False
    (alo, ahi), (blo, bhi) = _inner(a), _inner(b)
    mine, its = np.s_[x0:x1, y0:y1], np.s_[x0 - off[0]:x1 - off[0], y0 - off[1]:y1 - off[1]]
    return bool(np.any(np.maximum(alo[mine], blo[its]) + depth <= np.minimum(ahi[mine], bhi[its])))


def _meet(alo, ahi, blo, bhi, clearance) -> bool:
    both = np.isfinite(alo) & np.isfinite(blo)
    if not both.any():
        return False
    return bool(np.any((alo[both] <= bhi[both] + clearance) & (blo[both] <= ahi[both] + clearance)))


FINE, BLOCK = 0.1, 8.0           # mm: the cell of the close look, and the piece of the plate looked at in one go


def _pieces_in(tris: np.ndarray, lo, hi, step: float) -> np.ndarray:
    """The part of a surface over the box lo..hi (x, y), its triangles cut down to ``step`` as seen from above."""
    for _ in range(24):
        t = tris[:, :, :2]
        tris = tris[np.all(t.max(axis=1) >= lo, axis=1) & np.all(t.min(axis=1) <= hi, axis=1)]
        big = np.linalg.norm(tris[:, [1, 2, 0], :2] - tris[:, :, :2], axis=2).max(axis=1) > step
        if not big.any():
            break
        t = tris[big]
        a, b, c = (t[:, 0] + t[:, 1]) / 2, (t[:, 1] + t[:, 2]) / 2, (t[:, 2] + t[:, 0]) / 2
        tris = np.concatenate([tris[~big], np.stack([t[:, 0], a, c], 1), np.stack([a, t[:, 1], b], 1),
                               np.stack([c, b, t[:, 2]], 1), np.stack([a, b, c], 1)])
    return tris


def close_look(a: Mesh, b: Mesh, spots: np.ndarray, clearance: float = 0.5) -> bool:
    """The same question asked again in cells of 0.1 mm, only around the ``spots`` where the 0.5 mm check said yes.
    That one is too coarse to tell 0.5 mm from 1 mm: one pair in ten of real models exactly 1 mm apart - the lab's
    gap - was called touching (25.12). This one says yes up to 0.5 mm, never from 0.8 mm."""
    ta, tb = a.triangles, b.triangles
    for block in np.unique(np.floor(spots / BLOCK), axis=0):
        mine = spots[np.all(np.floor(spots / BLOCK) == block, axis=1)]
        lo, hi = mine.min(axis=0) - 1.5, mine.max(axis=0) + 1.5
        pa, pb = _pieces_in(ta, lo, hi, FINE * 1.5), _pieces_in(tb, lo, hi, FINE * 1.5)
        if len(pa) and len(pb):
            ma, mb = (ColumnMap(Mesh(p.reshape(-1, 3), np.arange(len(p) * 3).reshape(-1, 3)), FINE) for p in (pa, pb))
            if touching(ma, mb, clearance + FINE):
                return True
    return False


def map_job(mesh: Mesh, matrix) -> ColumnMap:
    """A part's map where ``matrix`` puts it, for the worker processes."""
    return ColumnMap(mesh.transform(matrix))


def look_job(a: Mesh, ma, b: Mesh, mb, spots) -> bool:
    """``close_look`` for the worker processes, each part where its matrix puts it."""
    return close_look(a.transform(ma), b.transform(mb), spots, 0.5)


def colliding_pairs(maps: dict, clearance: float = 0.5, close=None) -> list[tuple]:
    """Pairs of keys whose parts touch. ``maps`` = {key: ColumnMap}; bounding boxes are checked first. ``close(key, key,
    spots)`` has the last word on a pair the coarse maps call touching (``close_look``)."""
    keys = list(maps)
    out = []
    for i in range(len(keys)):
        a = maps[keys[i]]
        a_hi = a.origin + np.array(a.shape) * a.cell
        for j in range(i + 1, len(keys)):
            b = maps[keys[j]]
            b_hi = b.origin + np.array(b.shape) * b.cell
            if np.any(a.origin > b_hi + clearance) or np.any(b.origin > a_hi + clearance):
                continue
            if touching(a, b, clearance) and (close is None or surely(a, b)
                                                or close(keys[i], keys[j], touching(a, b, clearance, True))):
                out.append((keys[i], keys[j]))
    return out
