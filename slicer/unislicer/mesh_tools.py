"""Model editing: extruded text, cutting by height, splitting into parts and mesh repair."""
from __future__ import annotations

import math
import os
import time

import numpy as np
import shapely
from shapely.geometry import MultiPolygon, Polygon

from .mesh import Mesh
from .slicing import _chain, _segments_at, as_multipolygon, loops_to_geometry, polygons_of


def unique_rows(rows: np.ndarray, return_index: bool = False, return_inverse: bool = False,
                return_counts: bool = False):
    """np.unique(rows, axis=0, ...) for an (N, 2) or (N, 3) array of vertex numbers, with the same answer in the
    same order: each row is packed into one whole number and those are sorted. np.unique(axis=0) sorts the rows
    as opaque bytes - 1.2 s for the edges of a 445k-face model against 0.07 s here, holding the whole program
    meanwhile, and one repair asks for it again and again (lab 23.12)."""
    rows = np.asarray(rows)
    n = int(rows.max()) + 1 if rows.size else 1
    if rows.size == 0 or not np.issubdtype(rows.dtype, np.integer) or int(rows.min()) < 0 \
            or n ** rows.shape[1] >= 2 ** 62:
        return np.unique(rows, axis=0, return_index=return_index, return_inverse=return_inverse,
                         return_counts=return_counts)
    k = rows[:, 0].astype(np.int64)
    for c in range(1, rows.shape[1]):
        k = k * n + rows[:, c]
    got = np.unique(k, return_index=return_index, return_inverse=return_inverse, return_counts=return_counts)
    u = got[0] if isinstance(got, tuple) else got
    cols = []
    for _ in range(rows.shape[1]):
        cols.append(u % n)
        u = u // n
    out = np.stack(cols[::-1], axis=1).astype(rows.dtype)
    return (out, *got[1:]) if isinstance(got, tuple) else out


# ------------------------------------------------------------- extrusion
def _cap_triangles(poly: Polygon) -> np.ndarray:
    """Triangles (K, 3, 2) filling a polygon with holes, using only its own vertices."""
    tris = shapely.get_parts(shapely.constrained_delaunay_triangles(poly))
    if len(tris) == 0:
        return np.zeros((0, 3, 2))
    return shapely.get_coordinates(shapely.get_exterior_ring(tris)).reshape(-1, 4, 2)[:, :3]


def extrude(polygons, z0: float, z1: float, name: str = "Extrusion") -> Mesh:
    """Closed prism(s) from 2D polygons (holes allowed) between heights z0 < z1. Whole arrays at a time (a
    triangle at a time it was most of a raft change's time once the rest was kept)."""
    from .mesh import WELD_TOLERANCE
    parts = []
    # snapped to the grid the vertices are welded on: two outline points 0.001 mm apart fell in one weld
    # cell, and the prism came out with an open seam (a raft joint was not watertight)
    snapped = shapely.set_precision(as_multipolygon(polygons), WELD_TOLERANCE)
    for poly in polygons_of(as_multipolygon(snapped)):
        poly = shapely.geometry.polygon.orient(poly, 1.0)          # exterior CCW, holes CW
        cap = _cap_triangles(poly)
        if len(cap):
            a, b, c = cap[:, 0], cap[:, 1], cap[:, 2]
            flip = ((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])) < 0
            b, c = np.where(flip[:, None], c, b), np.where(flip[:, None], b, c)
            k = len(cap)
            top = np.stack([a, b, c], axis=1)                          # top faces up
            bottom = np.stack([a, c, b], axis=1)                       # bottom faces down
            pair = np.empty((k, 2, 3, 3))
            pair[:, 0, :, :2], pair[:, 0, :, 2] = top, z1
            pair[:, 1, :, :2], pair[:, 1, :, 2] = bottom, z0
            parts.append(pair.reshape(-1, 3, 3))
        for ring in [poly.exterior, *poly.interiors]:
            p = np.asarray(ring.coords)[:-1, :2]
            if len(p) == 0:
                continue
            q = np.roll(p, -1, axis=0)
            n = len(p)
            wall = np.empty((n, 2, 3, 3))
            wall[:, 0, 0, :2], wall[:, 0, 1, :2], wall[:, 0, 2, :2] = p, q, q
            wall[:, 0, :, 2] = (z0, z0, z1)
            wall[:, 1, 0, :2], wall[:, 1, 1, :2], wall[:, 1, 2, :2] = p, q, p
            wall[:, 1, :, 2] = (z0, z1, z1)
            parts.append(wall.reshape(-1, 3, 3))
    tris = np.concatenate(parts) if parts else np.zeros((0, 3, 3))
    return Mesh.from_triangles(tris, name)


_TEXT_CACHE: dict = {}


def text_polygons(text: str, height: float, font_family: str = "") -> MultiPolygon:
    """Outline of ``text`` as polygons, ``height`` mm tall (capital height), baseline at y = 0. Kept per
    text: made once on the main thread, a background support build takes it from here (fonts are best used
    on the main thread only)."""
    key = (text, float(height), font_family)
    hit = _TEXT_CACHE.get(key)
    if hit is not None:
        return hit
    out = _text_polygons(text, height, font_family)
    if len(_TEXT_CACHE) > 512:
        _TEXT_CACHE.clear()
    _TEXT_CACHE[key] = out
    return out


_FALLBACK_FAMILIES = ("Segoe UI", "Arial", "Noto Sans", "DejaVu Sans", "Liberation Sans", "Helvetica")


def _text_path(text: str, font_family: str):
    """Qt's outline of ``text``. Qt's default font can draw nothing (a bare process on Windows without the
    app's theme): then the first installed family of a few common ones that does draw is used."""
    from PySide6.QtGui import QFont, QFontDatabase, QPainterPath

    def outline(family):
        font = QFont(family) if family else QFont()
        font.setPointSizeF(100.0)
        path = QPainterPath()
        path.addText(0, 0, font, text)
        return path
    path = outline(font_family)
    if path.isEmpty() and text.strip():
        try:
            installed = set(QFontDatabase.families())
        except Exception:
            installed = set()
        for family in [f for f in _FALLBACK_FAMILIES if f in installed] + sorted(installed)[:20]:
            alt = outline(family)
            if not alt.isEmpty():
                return alt
    return path


def _text_polygons(text: str, height: float, font_family: str = "") -> MultiPolygon:
    path = _text_path(text, font_family)
    rings = []
    for poly in path.toSubpathPolygons():
        pts = [(p.x(), -p.y()) for p in poly]           # Qt's y axis points down
        if len(pts) > 1 and pts[0] == pts[-1]:          # Qt closes each outline: drop the repeated point
            pts = pts[:-1]
        if len(set(pts)) >= 3:                          # a sliver of a glyph (2 points) is not a ring
            try:
                rings.append(Polygon(pts).buffer(0))
            except Exception:
                continue
    if not rings:
        return MultiPolygon()
    # even-odd fill: letters with counters (o, a, ...) become polygons with holes
    shape = rings[0]
    for r in rings[1:]:
        shape = shape.symmetric_difference(r)
    shape = as_multipolygon(shape)
    minx, miny, maxx, maxy = shape.bounds
    k = height / ((maxy - miny) or 1.0)
    return as_multipolygon(shapely.affinity.scale(shape, k, k, origin=(minx, miny)).simplify(0.01))


def text_mesh(text: str, height: float = 8.0, depth: float = 1.5, font_family: str = "") -> Mesh:
    polys = text_polygons(text, height, font_family)
    if polys.is_empty:
        raise ValueError("No printable characters")
    minx, miny, maxx, maxy = polys.bounds
    polys = shapely.affinity.translate(polys, -minx, -miny)
    return extrude(polys, 0.0, depth, f"Text: {text}")


_LABEL_CACHE: dict = {}         # label meshes (its own: sharing the letters' table cleared them for the raft code)


def label_mesh(text: str, point, normal, height: float, depth: float, engrave: bool, width: float = 0.0,
               angle: float = 0.0, mirror: bool = False, surface: np.ndarray | None = None,
               flush: bool = False) -> Mesh:
    """``text`` standing on the surface at ``point`` facing out along ``normal``, readable from outside with its
    letters upright (towards +Z, or +Y on a horizontal face). Embossed text rises ``depth`` out of the surface;
    engraved text (a cutter) goes ``depth`` in. Either reaches 0.3 mm past the surface so it joins cleanly.
    ``width`` > 0 shrinks a long text to fit."""
    if surface is not None and len(surface):
        return _label_on_surface(text, point, normal, height, depth, engrave, width, angle, mirror, surface, flush)
    key = (text, round(height, 4))
    flat = _LABEL_CACHE.get(key)
    if flat is None:
        polys = text_polygons(text, height)
        if polys.is_empty:
            raise ValueError("No printable characters")
        minx, miny, _maxx, _maxy = polys.bounds
        polys = shapely.affinity.translate(polys, -minx, -miny)
        # short edges, so the letters can bend with a curved surface (a long straight stroke would not)
        flat = extrude(shapely.segmentize(polys, 0.25), 0.0, 1.0, f"Text: {text}")
        if len(_LABEL_CACHE) > 64:
            _LABEL_CACHE.clear()
        _LABEL_CACHE[key] = flat
    v = flat.vertices.astype(np.float64).copy()
    w, h = float(v[:, 0].max()), float(v[:, 1].max())
    k = min(1.0, width / w) if width > 0 and w > 0 else 1.0
    x, y = (v[:, 0] - w / 2) * k, (v[:, 1] - h / 2) * k
    faces = flat.faces.copy()
    if mirror:                                      # read from the other side (e.g. through clear resin)
        x = -x
        faces = faces[:, ::-1]                      # keep the triangles facing out
    if angle:                                       # turned in the surface plane
        a = np.radians(angle)
        x, y = x * np.cos(a) - y * np.sin(a), x * np.sin(a) + y * np.cos(a)
    z0, z1 = (-depth, 0.3) if engrave else (-0.3, depth)
    if flush and engrave:                           # the look of a groove (3D view): a thin inlay at the surface
        z0, z1 = -0.05, 0.04
    z = z0 + v[:, 2] * (z1 - z0)
    n = np.asarray(normal, dtype=np.float64)
    n = n / (np.linalg.norm(n) or 1.0)
    ref = np.array([0.0, 0.0, 1.0]) if abs(n[2]) < 0.9 else np.array([0.0, 1.0, 0.0])
    up = ref - n * (ref @ n)
    up /= np.linalg.norm(up)
    right = np.cross(up, n)
    if surface is not None and len(surface):
        # hug the model: every point of the text keeps its depth from the surface right under it, so on a
        # curved wall (a die, a rounded base) no letter stands in the air or sinks too deep
        z = z + _surface_grid_offsets(surface, np.asarray(point, dtype=np.float64), right, up, n, x, y)
    out = np.asarray(point, dtype=np.float64) + np.outer(x, right) + np.outer(y, up) + np.outer(z, n)
    return Mesh(out, faces, f"Label: {text}")


def _label_frame(normal):
    n = np.asarray(normal, dtype=np.float64)
    n = n / (np.linalg.norm(n) or 1.0)
    ref = np.array([0.0, 0.0, 1.0]) if abs(n[2]) < 0.9 else np.array([0.0, 1.0, 0.0])
    up = ref - n * (ref @ n)
    up /= np.linalg.norm(up)
    return np.cross(up, n), up, n


def surface_region(tris: np.ndarray, point, right, up, n, reach: float, bounds=None):
    """The part of the label's plane that has model surface under it (facing out, within ``reach`` of the
    plane): letters are kept inside it, so none hangs in the air past a wall's edge or over a recess."""
    local = (np.asarray(tris, dtype=np.float64).reshape(-1, 3, 3) - point) @ np.stack([right, up, n]).T
    cr = np.cross(local[:, 1] - local[:, 0], local[:, 2] - local[:, 0])
    facing = cr[:, 2] > 0.3 * np.linalg.norm(cr, axis=1)
    close = np.abs(local[:, :, 2]).min(axis=1) <= reach
    if bounds is not None:                           # only what lies under the text
        x0, y0, x1, y1 = bounds
        lo, hi = local[:, :, :2].min(axis=1), local[:, :, :2].max(axis=1)
        close &= (hi[:, 0] >= x0) & (lo[:, 0] <= x1) & (hi[:, 1] >= y0) & (lo[:, 1] <= y1)
    keep = local[facing & close]
    if len(keep) == 0:
        return Polygon()
    polys = shapely.polygons(keep[:, :, :2])
    polys = polys[shapely.area(polys) > 1e-9]
    region = shapely.union_all(polys)
    return region.buffer(0.05).buffer(-0.05)       # close hairline cracks between triangles


def _label_on_surface(text, point, normal, height, depth, engrave, width, angle, mirror, surface, flush) -> Mesh:
    """The label fitted to the model: kept to where the surface is (cut at a wall's edge rather than left
    in the air), and every point at its depth from the surface under it."""
    key = ("poly", text, round(height, 4))
    polys = _LABEL_CACHE.get(key)
    if polys is None:
        polys = text_polygons(text, height)
        if polys.is_empty:
            raise ValueError("No printable characters")
        minx, miny, maxx, maxy = polys.bounds
        polys = shapely.affinity.translate(polys, -(minx + maxx) / 2, -(miny + maxy) / 2)
        if len(_LABEL_CACHE) > 64:
            _LABEL_CACHE.clear()
        _LABEL_CACHE[key] = polys
    minx, _miny, maxx, _maxy = polys.bounds
    w = maxx - minx
    k = min(1.0, width / w) if width > 0 and w > 0 else 1.0
    g = shapely.affinity.scale(polys, -k if mirror else k, k, origin=(0, 0))
    if angle:
        g = shapely.affinity.rotate(g, angle, origin=(0, 0))
    right, up, n = _label_frame(normal)
    p0 = np.asarray(point, dtype=np.float64)
    # the surface's height under the text, sampled once on a grid: it gives both where the surface is (the
    # text is kept inside that) and how far each point of the text sits from it
    step = 0.3
    bx = g.bounds
    gx = np.arange(bx[0] - 0.5, bx[2] + 0.5 + step, step)
    gy = np.arange(bx[1] - 0.5, bx[3] + 0.5 + step, step)
    X, Y = np.meshgrid(gx, gy, indexing="ij")
    H = _surface_offsets(surface, p0, right, up, n, X.ravel(), Y.ravel(), reach=max(2.0, depth + 1.5),
                         fill=False).reshape(X.shape)
    found = ~np.isnan(H)
    if not found.any():
        raise ValueError("No room for the label here")
    # a missed sample between found neighbours (on a shared edge) counts as found
    inner = np.zeros_like(found)
    inner[1:-1, :] |= found[:-2, :] & found[2:, :]
    inner[:, 1:-1] |= found[:, :-2] & found[:, 2:]
    found = found | inner
    ii, jj = np.nonzero(found)
    cells = shapely.box(gx[ii] - step / 2, gy[jj] - step / 2, gx[ii] + step / 2, gy[jj] + step / 2)
    region = shapely.coverage_union_all(cells) if hasattr(shapely, "coverage_union_all") else shapely.union_all(cells)
    # close single missed samples (a ray along an edge shared by two triangles can miss both)
    region = region.buffer(step * 1.01, join_style="mitre").buffer(-step * 1.01, join_style="mitre")
    g = as_multipolygon(g.intersection(region.buffer(-0.15)))
    if g.is_empty:
        raise ValueError("No room for the label here")
    if np.isnan(H).any():                            # fill the gaps with the nearest height
        known = ~np.isnan(H)
        idx = np.flatnonzero(known.ravel())
        pts = np.column_stack([X.ravel(), Y.ravel()])
        flat = H.ravel()
        for q in np.flatnonzero(~known.ravel()):
            flat[q] = flat[idx[np.argmin(np.hypot(*(pts[idx] - pts[q]).T))]]
        H = flat.reshape(X.shape)
    mesh = extrude(shapely.segmentize(g, 0.25), 0.0, 1.0, f"Label: {text}")
    v = mesh.vertices.astype(np.float64)
    x, y = v[:, 0], v[:, 1]
    fx = np.clip((x - gx[0]) / step, 0, len(gx) - 1.000001)
    fy = np.clip((y - gy[0]) / step, 0, len(gy) - 1.000001)
    a, b = np.floor(fx).astype(int), np.floor(fy).astype(int)
    a1, b1 = np.minimum(a + 1, len(gx) - 1), np.minimum(b + 1, len(gy) - 1)
    tx, ty = fx - a, fy - b
    hz = (H[a, b] * (1 - tx) + H[a1, b] * tx) * (1 - ty) + (H[a, b1] * (1 - tx) + H[a1, b1] * tx) * ty
    z0, z1 = (-depth, 0.3) if engrave else (-0.3, depth)
    if flush and engrave:
        z0, z1 = -0.05, 0.04
    z = z0 + v[:, 2] * (z1 - z0) + hz
    out = p0 + np.outer(x, right) + np.outer(y, up) + np.outer(z, n)
    return Mesh(out, mesh.faces, f"Label: {text}")


def _surface_grid_offsets(tris, point, right, up, n, x, y, step: float = 0.3) -> np.ndarray:
    """``_surface_offsets`` sampled on a ``step`` grid under the text and interpolated: thousands of text
    points cost a few hundred rays, so a label follows the mouse smoothly."""
    x0, x1, y0, y1 = float(x.min()), float(x.max()), float(y.min()), float(y.max())
    gx = np.arange(x0, x1 + step, step)
    gy = np.arange(y0, y1 + step, step)
    if len(gx) * len(gy) >= len(x):                  # tiny text: no gain
        return _surface_offsets(tris, point, right, up, n, x, y)
    X, Y = np.meshgrid(gx, gy, indexing="ij")
    H = _surface_offsets(tris, point, right, up, n, X.ravel(), Y.ravel()).reshape(X.shape)
    fx = np.clip((x - x0) / step, 0, len(gx) - 1.000001)
    fy = np.clip((y - y0) / step, 0, len(gy) - 1.000001)
    i, j = np.floor(fx).astype(int), np.floor(fy).astype(int)
    i1, j1 = np.minimum(i + 1, len(gx) - 1), np.minimum(j + 1, len(gy) - 1)
    tx, ty = fx - i, fy - j
    return ((H[i, j] * (1 - tx) + H[i1, j] * tx) * (1 - ty) + (H[i, j1] * (1 - tx) + H[i1, j1] * tx) * ty)


def label_room(tris: np.ndarray, point, normal, height: float, max_sag: float = 0.8, reach: float = 40.0) -> float:
    """How wide a label can be at ``point``: along the label's line, how far the surface stays within
    ``max_sag`` of the label's plane on both sides (a small round die leaves little room, a flat base a lot)."""
    n = np.asarray(normal, dtype=np.float64)
    n = n / (np.linalg.norm(n) or 1.0)
    ref = np.array([0.0, 0.0, 1.0]) if abs(n[2]) < 0.9 else np.array([0.0, 1.0, 0.0])
    up = ref - n * (ref @ n)
    up /= np.linalg.norm(up)
    right = np.cross(up, n)
    xs = np.arange(0.0, reach, 0.4)
    room = []
    for sign in (1.0, -1.0):
        ys = np.zeros(len(xs))
        hs = _surface_offsets(tris, np.asarray(point, dtype=np.float64), right, up, n, sign * xs, ys,
                              reach=max(3.0, height), fill=False)
        ok = ~np.isnan(hs) & (np.abs(hs) <= max_sag)
        bad = np.flatnonzero(~ok)
        room.append(xs[bad[0]] if len(bad) else xs[-1])
    return 2.0 * float(min(room))


def _surface_offsets(tris: np.ndarray, point, right, up, n, x, y, reach: float = 6.0, fill: bool = True) -> np.ndarray:
    """Height of the model's surface above the label's plane at each (x, y) of the text, along ``n``. Where
    no surface is found near (the text runs past the model's edge) it follows the nearest found point, or
    is NaN with ``fill`` off."""
    from .sla_supports import _Caster
    frame = np.stack([right, up, n])                 # world -> label frame
    local = (np.asarray(tris, dtype=np.float64) - point) @ frame.T
    local = local.reshape(-1, 3, 3)
    caster = _Caster(Mesh(local.reshape(-1, 3), np.arange(len(local) * 3).reshape(-1, 3)))   # no weld needed
    out = np.full(len(x), np.nan)
    cache: dict = {}
    for i, (px, py) in enumerate(zip(x, y)):
        key = (round(float(px), 4), round(float(py), 4))
        hit = cache.get(key)
        if hit is None:
            zs, faces = caster.hits(float(px), float(py))
            outward = caster.normals[faces, 2] > 0 if len(zs) else np.zeros(0, dtype=bool)
            near = zs[outward & (np.abs(zs) <= reach)] if len(zs) else zs
            hit = float(near[np.argmin(np.abs(near))]) if len(near) else np.nan
            cache[key] = hit
        out[i] = hit
    if not fill:
        return out
    found = ~np.isnan(out)
    if not found.any():
        return np.zeros(len(x))
    if not found.all():                              # past the model's edge: follow the nearest found point
        xy = np.column_stack([x, y])
        idx = np.flatnonzero(found)
        for i in np.flatnonzero(~found):
            out[i] = out[idx[np.argmin(np.hypot(*(xy[idx] - xy[i]).T))]]
    return out


def label_spot(mesh: Mesh) -> tuple[np.ndarray, np.ndarray, float, float] | None:
    """Where a label fits on a model by itself: the biggest flat, near-vertical side in the lower part of the
    model (on a dental model, the side of its base). Returns (point on the surface, outward normal, free width,
    free height), or None."""
    t = mesh.triangles.astype(np.float64)
    if len(t) == 0:
        return None
    cr = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    area = 0.5 * np.linalg.norm(cr, axis=1)
    nrm = cr / np.maximum(2 * area, 1e-12)[:, None]
    c = t.mean(axis=1)
    lo, hi = mesh.bounds
    side = (np.abs(nrm[:, 2]) < 0.3) & (area > 0) & (c[:, 2] <= lo[2] + 0.6 * (hi[2] - lo[2]))
    if not side.any():
        side = (np.abs(nrm[:, 2]) < 0.5) & (area > 0)
    # outer walls only: near the edge of the model's outline and facing out of it (not the inside of a
    # horseshoe-shaped arch)
    hull = shapely.MultiPoint(mesh.vertices[:, :2]).convex_hull
    if hull.geom_type == "Polygon" and side.any():
        idx = np.flatnonzero(side)
        edge = shapely.distance(shapely.points(c[idx, :2]), hull.exterior)
        out = ~shapely.contains_xy(hull, c[idx, 0] + nrm[idx, 0] * 3.0, c[idx, 1] + nrm[idx, 1] * 3.0)
        keep = idx[(edge < 2.5) & out]
        side = np.zeros(len(t), dtype=bool)
        side[keep] = True
    if not side.any():
        return None
    ang = np.arctan2(nrm[:, 1], nrm[:, 0])
    bins = ((ang + np.pi) / (2 * np.pi) * 12).astype(int) % 12
    totals = np.bincount(bins[side], weights=area[side], minlength=12)
    b = int(np.argmax(totals))
    pick = side & (bins == b)
    wa = area[pick]
    n = (nrm[pick] * wa[:, None]).sum(axis=0)
    n[2] = 0.0
    n /= np.linalg.norm(n) or 1.0
    # the flattest, best-aligned stretch: upright faces of that side close to the dominant normal
    good = pick & (nrm @ n > 0.9) & (np.abs(nrm[:, 2]) < 0.15)
    if not good.any():
        good = pick
    verts = t[good].reshape(-1, 3)
    up = np.array([0.0, 0.0, 1.0])
    right = np.cross(up, n)
    depth = verts @ n
    # only the part that stays flat: within 0.3 mm of the label's plane (a curved wall falls away from it)
    plane = float(np.percentile(depth, 75))
    flat = np.abs(depth - plane) < 0.3
    if flat.sum() >= 3:
        verts = verts[flat]
    along, height = verts @ right, verts[:, 2]
    a0, a1 = np.percentile(along, [3, 97])
    z0, z1 = np.percentile(height, [3, 97])
    span_x, span_z = float(a1 - a0), float(z1 - z0)
    surface = right * (a0 + a1) / 2 + up * (z0 + z1) / 2 + n * plane
    return surface, n, span_x, span_z


# -------------------------------------------------------------------- cut
def cut_mesh(mesh: Mesh, z: float) -> tuple[Mesh, Mesh]:
    """Split a closed mesh at height ``z`` into (below, above), both closed with a flat cap."""
    tris = mesh.triangles
    if len(tris) == 0:
        raise ValueError("Empty mesh")
    zs = tris[:, :, 2]
    if np.any(np.abs(zs - z) < 1e-7):   # avoid vertices exactly on the plane
        z += 1e-5
    below, above = [], []
    for t in tris:
        side = t[:, 2] > z
        n_above = int(side.sum())
        if n_above == 0:
            below.append(t)
            continue
        if n_above == 3:
            above.append(t)
            continue
        # one vertex alone on one side: split into a triangle and a quad
        lone = int(np.flatnonzero(side if n_above == 1 else ~side)[0])
        a, b, c = t[lone], t[(lone + 1) % 3], t[(lone + 2) % 3]
        pab = a + (b - a) * (z - a[2]) / (b[2] - a[2])
        pac = a + (c - a) * (z - a[2]) / (c[2] - a[2])
        tri = [a, pab, pac]
        quad = [[pab, b, c], [pab, c, pac]]
        if n_above == 1:
            above.append(tri)
            below.extend(quad)
        else:
            below.append(tri)
            above.extend(quad)
    normals = mesh.face_normals()
    section = loops_to_geometry(_chain(_segments_at(tris, normals, z)))
    caps = [(_cap_triangles(p)) for p in polygons_of(section)]
    for cap in caps:
        for t in cap:
            a, b, c = t
            if (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) < 0:
                b, c = c, b
            below.append([[*a, z], [*b, z], [*c, z]])      # lid of the lower part faces up
            above.append([[*a, z], [*c, z], [*b, z]])      # floor of the upper part faces down
    lo = Mesh.from_triangles(np.array(below).reshape(-1, 3, 3), f"{mesh.name} (bottom)")
    hi = Mesh.from_triangles(np.array(above).reshape(-1, 3, 3), f"{mesh.name} (top)")
    return lo, hi


# ------------------------------------------------------------------ split
def shell_labels(mesh: Mesh) -> np.ndarray:
    """Per face, the number of the shell (vertex-connected piece) it belongs to: 0, 1, 2..."""
    f = mesh.faces
    parent = np.arange(len(mesh.vertices))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for a, b in np.vstack([f[:, [0, 1]], f[:, [1, 2]]]):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    roots = np.array([find(i) for i in range(len(parent))])
    _, labels = np.unique(roots[f[:, 0]], return_inverse=True)
    return labels.ravel()


def shell_count(mesh: Mesh) -> int:
    """How many separate shells (parts that share no vertices) the mesh has."""
    f = mesh.faces
    if len(f) == 0:
        return 0
    return len(np.unique(_vertex_components(max(len(mesh.vertices), int(f.max()) + 1), f)[f[:, 0]]))


def split_parts(mesh: Mesh) -> list[Mesh]:
    """Separate shells that share no vertices."""
    f = mesh.faces
    if len(f) == 0:
        return []
    face_root = _vertex_components(max(len(mesh.vertices), int(f.max()) + 1), f)[f[:, 0]]
    order = np.argsort(face_root, kind="stable")
    cuts = np.flatnonzero(np.diff(face_root[order])) + 1
    out = []
    for k, idx in enumerate(np.split(order, cuts)):
        sub = f[idx]
        used, inv = np.unique(sub, return_inverse=True)       # keep only this shell's vertices
        out.append(Mesh(mesh.vertices[used], inv.reshape(-1, 3), f"{mesh.name} ({k + 1})"))
    out.sort(key=lambda m: -len(m.faces))
    return out


# ----------------------------------------------------------------- repair
def _vertex_components(n_vertices: int, f: np.ndarray) -> np.ndarray:
    """Connected-component label per vertex (min-label propagation with pointer jumping, all in numpy)."""
    lab = np.arange(n_vertices)
    a = np.concatenate([f[:, 0], f[:, 1], f[:, 2]])
    b = np.concatenate([f[:, 1], f[:, 2], f[:, 0]])
    for _ in range(10000):
        m = np.minimum(lab[a], lab[b])
        new = lab.copy()
        np.minimum.at(new, a, m)
        np.minimum.at(new, b, m)
        new = new[new]                       # pointer jumping: follow labels to their own labels
        new = new[new]
        if np.array_equal(new, lab):
            break
        lab = new
    return lab


def _lid(v: np.ndarray, loop: list, centre_index: int):
    """Faces that close one hole ``loop`` (vertex indices, in the order that faces it): a fan from its centre
    (index ``centre_index``, a new vertex at the loop's mean) when every fan triangle faces the way the hole
    does - else the fan folds over itself (a horseshoe-shaped open base: a web of resin between its arms)
    and the loop is ear-clipped. Returns (faces, uses_centre)."""
    pts = v[loop]
    c = pts.mean(axis=0)
    try:
        _, _, vt = np.linalg.svd(pts - c)
        u, w = vt[0], vt[1]
        p2 = np.column_stack([(pts - c) @ u, (pts - c) @ w])
        q = np.roll(p2, -1, axis=0)
        cross = p2[:, 0] * q[:, 1] - p2[:, 1] * q[:, 0]          # each fan triangle (centre, k, k+1), twice its area
        total = cross.sum()
        star = abs(total) > 1e-12 and np.all(cross * np.sign(total) > -1e-9 * abs(total))
    except Exception:
        star = True
    if star or len(loop) > 2000:                                  # (a huge loop: ear clipping would take too long)
        return [[loop[k], loop[(k + 1) % len(loop)], centre_index] for k in range(len(loop))], True
    tris = _triangulate_loop(pts)
    faces = [[loop[a], loop[b], loop[cc]] for a, b, cc in tris]
    # ear clipping works in the loop's own winding: keep the winding the fan would have had
    if faces:
        a, b, cc = faces[0]
        n_tri = np.cross(v[b] - v[a], v[cc] - v[a])
        ref = np.zeros(3)
        for k in range(len(loop)):
            ref += np.cross(v[loop[k]] - c, v[loop[(k + 1) % len(loop)]] - c)
        if n_tri @ ref < 0:
            faces = [[x, z, y] for x, y, z in faces]
    return faces, False


def _repair_fast(v: np.ndarray, f: np.ndarray, report: dict, fill_holes: bool, name: str):
    """``repair`` for the usual case, vectorised: every edge shared by at most two faces that already wind
    consistently (a scan with holes). Returns None when the mesh needs the general repair."""
    if len(f) == 0:
        return None
    n = int(max(int(f.max()) + 1, len(v)))
    u = np.concatenate([f[:, 0], f[:, 1], f[:, 2]]).astype(np.int64)
    w = np.concatenate([f[:, 1], f[:, 2], f[:, 0]]).astype(np.int64)
    # sort-based checks (much faster than np.unique on a few hundred thousand keys)
    directed = np.sort(u * n + w)
    if np.any(directed[1:] == directed[:-1]):
        return None                          # two faces run along an edge the same way: inconsistent winding
    lo, hi = np.minimum(u, w), np.maximum(u, w)
    und = np.sort(lo * n + hi)
    if len(und) > 2 and np.any(und[2:] == und[:-2]):
        return None                          # non-manifold edges
    # each closed shell should have positive volume (normals outward)
    lab = _vertex_components(n, f)
    face_lab = lab[f[:, 0]]
    t = v[f]
    vol = np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2]))
    per = np.bincount(face_lab, weights=vol, minlength=n)
    flip = per[face_lab] < 0
    f = np.where(flip[:, None], f[:, ::-1], f)
    report["flipped"] = int(flip.sum())
    if not fill_holes:
        out = Mesh(v, f, name)
        out.remove_degenerate()
        return out
    # fill holes: boundary edges (whose reverse is missing) form loops; close each with a fan
    u = np.concatenate([f[:, 0], f[:, 1], f[:, 2]]).astype(np.int64)
    w = np.concatenate([f[:, 1], f[:, 2], f[:, 0]]).astype(np.int64)
    fwd = np.sort(u * n + w)
    rev = w * n + u
    pos = np.minimum(np.searchsorted(fwd, rev), len(fwd) - 1)
    open_ = fwd[pos] != rev
    nxt: dict = {}
    for a, b in zip(u[open_].tolist(), w[open_].tolist()):
        nxt.setdefault(b, []).append(a)      # walk the hole opposite to the faces around it
    new_faces, extra = [], []
    used: set = set()
    for start in list(nxt):
        if start in used:
            continue
        loop, cur = [], start
        while cur not in used and cur in nxt and nxt[cur]:
            used.add(cur)
            loop.append(cur)
            cur = nxt[cur][0]
        if len(loop) >= 3 and cur == start:
            centre = len(v) + len(extra)
            faces, fanned = _lid(v, loop, centre)
            if fanned:
                extra.append(v[loop].mean(axis=0))
            new_faces += faces
            report["holes_filled"] += 1
    if new_faces:
        f = np.vstack([f, np.array(new_faces)])
        if extra:
            v = np.vstack([v, np.array(extra)])
    out = Mesh(v, f, name)
    out.remove_degenerate()
    return out


def repair(mesh: Mesh, fill_holes: bool = True) -> tuple[Mesh, dict]:
    """Remove duplicate/degenerate faces, make the winding consistent and outward, fill holes (rims that run
    side by side - a crown's unjoined margin - are stitched together first, not lidded)."""
    report = {"duplicates": 0, "flipped": 0, "holes_filled": 0}
    if fill_holes:
        closed = mask_closing(mesh)              # a gingiva mask sent open: its opening stays open
        if closed is not None:
            return closed, dict(report, holes_filled=1, rims_stitched=0, mask=True)
        try:
            mesh, report["rims_stitched"] = stitch_paired_rims(mesh)
        except Exception:
            report["rims_stitched"] = 0
    f = mesh.faces.copy()
    key = np.sort(f, axis=1)
    nv = int(f.max()) + 1 if len(f) else 1
    if nv ** 3 < 2 ** 62:
        # one integer per face, then sort: far faster than np.unique(axis=0)
        k1 = (key[:, 0].astype(np.int64) * nv + key[:, 1]) * nv + key[:, 2]
        order = np.argsort(k1, kind="stable")
        ks = k1[order]
        first = np.ones(len(ks), dtype=bool)
        first[1:] = ks[1:] != ks[:-1]
        keep = order[first]
    else:
        _, keep = unique_rows(key, return_index=True)
    report["duplicates"] = len(f) - len(keep)
    f = f[np.sort(keep)]
    v = mesh.vertices
    fast = _repair_fast(v, f, report, fill_holes, mesh.name)
    if fast is not None:
        return fast, report

    # consistent winding: neighbours across an edge must traverse it in opposite directions
    edges = {}
    for fi, (a, b, c) in enumerate(f):
        for u, w in ((a, b), (b, c), (c, a)):
            edges.setdefault((min(u, w), max(u, w)), []).append(fi)
    flip = np.zeros(len(f), dtype=bool)
    seen = np.zeros(len(f), dtype=bool)

    def directed(fi):
        a, b, c = f[fi][::-1] if flip[fi] else f[fi]
        return {(a, b), (b, c), (c, a)}
    components = []
    for start in range(len(f)):
        if seen[start]:
            continue
        stack, comp = [start], []
        seen[start] = True
        while stack:
            fi = stack.pop()
            comp.append(fi)
            mine = directed(fi)
            a, b, c = f[fi]
            for u, w in ((a, b), (b, c), (c, a)):
                around = edges[(min(u, w), max(u, w))]
                if len(around) != 2:
                    # a non-manifold edge (3+ faces): "the neighbour" means nothing there - spreading the
                    # winding across it turned whole good regions of a scan inside out
                    continue
                for nb in around:
                    if nb == fi or seen[nb]:
                        continue
                    if mine & directed(nb):      # same direction on the shared edge: flip the neighbour
                        flip[nb] = True
                    seen[nb] = True
                    stack.append(nb)
        components.append(comp)
    # a patch is consistent in itself; of its two windings keep the one most of its faces already had
    for comp in components:
        if 2 * int(flip[comp].sum()) > len(comp):
            flip[comp] = ~flip[comp]
    f = np.where(flip[:, None], f[:, ::-1], f)
    # normals outward: judged on each whole shell (connected through its vertices), not on a patch -
    # an open patch has no inside, its "volume" was noise and flipped good patches
    lab = _vertex_components(int(max(int(f.max()) + 1, len(v))), f)
    face_lab = lab[f[:, 0]]
    t = v[f]
    vol = np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2]))
    per = np.bincount(face_lab, weights=vol, minlength=int(lab.max()) + 1)
    out_flip = per[face_lab] < 0
    f = np.where(out_flip[:, None], f[:, ::-1], f)
    flip ^= out_flip
    report["flipped"] = int(flip.sum())

    # fill holes: boundary edges (used once) form loops; close each with a fan
    if not fill_holes:
        out = Mesh(v, f, mesh.name)
        out.remove_degenerate()
        return out, report
    count = {}
    for a, b, c in f:
        for u, w in ((a, b), (b, c), (c, a)):
            count[(u, w)] = count.get((u, w), 0) + 1
    boundary = {(u, w) for (u, w) in count if (w, u) not in count}
    nxt = {}
    for u, w in boundary:
        nxt.setdefault(w, []).append(u)              # walk the hole opposite to the faces around it
    new_faces, verts = [], list(v)
    used = set()
    for start in list(nxt):
        if start in used:
            continue
        loop, cur = [], start
        while cur not in used and cur in nxt and nxt[cur]:
            used.add(cur)
            loop.append(cur)
            cur = nxt[cur][0]
        if len(loop) >= 3 and cur == start:
            centre = len(verts)
            faces, fanned = _lid(v, loop, centre)
            if fanned:
                verts.append(v[loop].mean(axis=0))
            new_faces += faces
            report["holes_filled"] += 1
    if new_faces:
        f = np.vstack([f, np.array(new_faces)])
    out = Mesh(np.array(verts), f, mesh.name)
    out.remove_degenerate()
    return out, report


# ------------------------------------------------------- advanced repair
def analyze(mesh: Mesh) -> dict:
    """Health report: open edges (holes), non-manifold edges, degenerate and duplicate faces, shells."""
    f = mesh.faces
    if len(f) == 0:
        return {"faces": 0, "open_edges": 0, "nonmanifold_edges": 0, "degenerate": 0, "duplicates": 0,
                "shells": 0, "watertight": False}
    e = np.sort(f[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
    keys = np.sort(e[:, 0].astype(np.int64) * (int(e.max()) + 1) + e[:, 1])
    starts = np.flatnonzero(np.r_[True, keys[1:] != keys[:-1]])     # sort + run lengths: faster than unique
    counts = np.diff(np.r_[starts, len(keys)])
    t = mesh.triangles
    area = 0.5 * np.linalg.norm(np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]), axis=1)
    degenerate = int(((f[:, 0] == f[:, 1]) | (f[:, 1] == f[:, 2]) | (f[:, 0] == f[:, 2]) | (area < 1e-10)).sum())
    fs = np.sort(f, axis=1).astype(np.int64)
    nv = int(fs.max()) + 1
    if nv ** 3 < 2 ** 62:
        fk = np.sort((fs[:, 0] * nv + fs[:, 1]) * nv + fs[:, 2])
        duplicates = int(np.count_nonzero(fk[1:] == fk[:-1]))
    else:
        duplicates = len(f) - len(unique_rows(fs))
    return {"faces": len(f), "open_edges": int((counts == 1).sum()), "nonmanifold_edges": int((counts > 2).sum()),
            "degenerate": degenerate, "duplicates": duplicates, "shells": shell_count(mesh),
            "watertight": bool(np.all(counts == 2))}


def defect_edges(mesh: Mesh) -> tuple[np.ndarray, np.ndarray]:
    """Where the surface is broken, as line segments in the model's own coordinates:
    (open edges - the rim of a hole, used by one face only; non-manifold edges - shared by 3+ faces),
    each an (n, 2, 3) array. Shown in red / orange on the model so the user sees where it is not closed."""
    f = np.asarray(mesh.faces)
    v = np.asarray(mesh.vertices, dtype=np.float32)
    empty = np.zeros((0, 2, 3), dtype=np.float32)
    if len(f) == 0:
        return empty, empty
    e = np.sort(f[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1).astype(np.int64)
    keys = e[:, 0] * (int(e.max()) + 1) + e[:, 1]
    order = np.argsort(keys, kind="stable")
    ks = keys[order]
    starts = np.flatnonzero(np.r_[True, ks[1:] != ks[:-1]])
    counts = np.diff(np.r_[starts, len(ks)])
    first = order[starts]
    open_e = e[first[counts == 1]]
    bad_e = e[first[counts > 2]]
    return (v[open_e] if len(open_e) else empty), (v[bad_e] if len(bad_e) else empty)


def _triangulate_loop(points: np.ndarray) -> list[tuple[int, int, int]]:
    """Ear-clipping of a hole loop projected on its best-fit plane (falls back to a fan)."""
    n = len(points)
    if n == 3:
        return [(0, 1, 2)]
    c = points.mean(axis=0)
    _, _, vt = np.linalg.svd(points - c)
    u, v = vt[0], vt[1]
    p2 = np.column_stack([(points - c) @ u, (points - c) @ v])
    area = 0.5 * np.sum(p2[:, 0] * np.roll(p2[:, 1], -1) - p2[:, 1] * np.roll(p2[:, 0], -1))
    idx = list(range(n)) if area > 0 else list(range(n))[::-1]

    def inside(p, a, b, cc):
        d1 = (p[0] - b[0]) * (a[1] - b[1]) - (a[0] - b[0]) * (p[1] - b[1])
        d2 = (p[0] - cc[0]) * (b[1] - cc[1]) - (b[0] - cc[0]) * (p[1] - cc[1])
        d3 = (p[0] - a[0]) * (cc[1] - a[1]) - (cc[0] - a[0]) * (p[1] - a[1])
        return not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0))

    tris, guard = [], 0
    while len(idx) > 3 and guard < n * n:
        guard += 1
        for k in range(len(idx)):
            i0, i1, i2 = idx[k - 1], idx[k], idx[(k + 1) % len(idx)]
            a, b, cc = p2[i0], p2[i1], p2[i2]
            if (b[0] - a[0]) * (cc[1] - a[1]) - (b[1] - a[1]) * (cc[0] - a[0]) <= 1e-12:
                continue                                        # reflex corner: not an ear
            if any(inside(p2[j], a, b, cc) for j in idx if j not in (i0, i1, i2)):
                continue
            tris.append((i0, i1, i2))
            idx.pop(k)
            break
        else:
            break
    if len(idx) == 3:
        tris.append(tuple(idx))
    elif len(idx) > 3:                                          # not a simple polygon: fan the rest
        tris += [(idx[0], idx[k], idx[k + 1]) for k in range(1, len(idx) - 1)]
    if area <= 0:
        tris = [(a, cc, b) for a, b, cc in tris]
    return tris


def repair_advanced(mesh: Mesh, weld: float = 1e-4, remove_shells_below: float = 0.0,
                    fix_nonmanifold: bool = True, fill_holes: bool = True) -> tuple[Mesh, dict]:
    """Deeper repair than :func:`repair`: weld near vertices, drop degenerate, duplicate and inner
    double-wall faces, cut away faces that make edges non-manifold, drop tiny floating shells
    (``remove_shells_below`` = fraction of the largest shell's faces), fix winding and normals, and
    close holes with a proper triangulation. Returns the mesh and a report with before/after counts."""
    before = analyze(mesh)
    if fill_holes:
        try:
            mesh, _n = stitch_paired_rims(mesh)       # a crown's unjoined margin: stitched, not lidded
        except Exception:
            pass
    tris = mesh.triangles
    m = Mesh.from_triangles(tris, mesh.name, tolerance=max(weld, 1e-9), robust=True)
    f = m.faces
    v = m.vertices
    report = {"before": before}
    # degenerate (repeated index or zero area)
    t = v[f]
    area = 0.5 * np.linalg.norm(np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]), axis=1)
    keep = (f[:, 0] != f[:, 1]) & (f[:, 1] != f[:, 2]) & (f[:, 0] != f[:, 2]) & (area > 1e-10)
    report["degenerate_removed"] = int((~keep).sum())
    f = f[keep]
    # duplicates, and pairs facing each other on the same three vertices (an inner double wall)
    key = np.sort(f, axis=1)
    uniq, inv, cnt = unique_rows(key, return_inverse=True, return_counts=True)
    inv = inv.ravel()
    first = np.full(len(uniq), -1)
    keep = np.zeros(len(f), dtype=bool)
    for i in range(len(f)):
        g = inv[i]
        if cnt[g] == 1:
            keep[i] = True
        elif first[g] < 0:
            first[g] = i
    # a group of 2 with opposite winding is an internal wall: drop both; otherwise keep one
    walls = 0
    # the faces of each repeated group, found once by sorting (a search per group was quadratic: a file with
    # every triangle twice took a minute)
    by_group = np.argsort(inv, kind="stable")
    starts = np.concatenate([[0], np.cumsum(cnt)])
    for g in np.flatnonzero(cnt > 1):
        members = by_group[starts[g]:starts[g + 1]]
        a, b = f[members[0]], f[members[1]]
        opposite = len(members) == 2 and ({(a[0], a[1]), (a[1], a[2]), (a[2], a[0])}
                                         & {(b[1], b[0]), (b[2], b[1]), (b[0], b[2])})
        if opposite:
            walls += 1
        else:
            keep[members[0]] = True
    report["duplicates_removed"] = int(len(f) - keep.sum() - 2 * walls)
    report["inner_walls_removed"] = walls
    f = f[keep]
    # non-manifold edges: keep the two largest faces on each such edge
    nm = 0
    if fix_nonmanifold and len(f):
        e = np.sort(f[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
        ek = e[:, 0] * (len(v) + 1) + e[:, 1]
        order = np.argsort(ek, kind="stable")
        ks = ek[order]
        starts = np.flatnonzero(np.r_[True, ks[1:] != ks[:-1]])
        sizes = np.diff(np.r_[starts, len(ks)])
        t = v[f]
        cr = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
        farea = 0.5 * np.linalg.norm(cr, axis=1)
        unit = cr / np.maximum(2 * farea, 1e-30)[:, None]
        drop = set()
        for s, n in zip(starts[sizes > 2], sizes[sizes > 2]):
            slots = order[s:s + n]
            faces_on_edge = sorted(set((slots // 3).tolist()))
            # keep the pair that carries the surface on: crossing the edge in opposite directions (wound
            # alike) and closest to facing the same way - a sheet inside the model or a fin standing off
            # it goes. "The two largest" kept the sheet and cut the model's own wall
            fwd = {}
            for sl in slots.tolist():
                fi, k = divmod(sl, 3)
                a, b = f[fi][k], f[fi][(k + 1) % 3]
                fwd[fi] = a < b
            best, best_score = None, None
            for x in range(len(faces_on_edge)):
                for y in range(x + 1, len(faces_on_edge)):
                    i, j = faces_on_edge[x], faces_on_edge[y]
                    score = (fwd[i] != fwd[j], float(unit[i] @ unit[j]), farea[i] + farea[j])
                    if best_score is None or score > best_score:
                        best, best_score = (i, j), score
            drop.update(fi for fi in faces_on_edge if fi not in best)
            nm += 1
        if drop:
            mask = np.ones(len(f), dtype=bool)
            mask[list(drop)] = False
            f = f[mask]
        report["nonmanifold_fixed"] = nm
    m = Mesh(v, f, mesh.name)
    # tiny floating shells (scanner noise)
    shells_removed = 0
    if remove_shells_below > 0:
        parts = split_parts(m)
        if len(parts) > 1:
            big = len(parts[0].faces)
            keep_parts = [p for p in parts if len(p.faces) >= big * remove_shells_below]
            shells_removed = len(parts) - len(keep_parts)
            m = Mesh.merge(keep_parts, mesh.name)
    report["shells_removed"] = shells_removed
    # winding, outward normals and simple hole filling from the basic repair
    m, basic = repair(m, fill_holes=False) if not fill_holes else _repair_with_triangulated_holes(m)
    report["flipped"] = basic["flipped"]
    report["holes_filled"] = basic["holes_filled"]
    report["after"] = analyze(m)
    m.name = mesh.name
    return m, report


def repair_advanced_closed(mesh: Mesh, weld: float = 1e-4, remove_shells_below: float = 0.0,
                           fix_nonmanifold: bool = True, fill_holes: bool = True) -> tuple[Mesh, dict]:
    """:func:`repair_advanced` with the chosen options; when that leaves the model open, the full closing
    (:func:`make_watertight`: a second pass with a coarser weld) on the file's mesh - taken only if it
    closes it. ``report["closed_further"]`` says so."""
    if fill_holes:
        # a gingiva mask sent open: its opening stays open (a repair the user had run on such files, learned
        # and run by itself on loading, lidded it shut - lab 20.12)
        closed = mask_closing(mesh)
        if closed is not None:
            return closed, {"before": analyze(mesh), "after": analyze(closed), "degenerate_removed": 0,
                            "duplicates_removed": 0, "inner_walls_removed": 0, "nonmanifold_fixed": 0,
                            "shells_removed": 0, "holes_filled": 1, "flipped": 0, "closed_further": False,
                            "mask": True}
    fixed, rep = repair_advanced(mesh, weld, remove_shells_below, fix_nonmanifold, fill_holes)
    rep["closed_further"] = False
    if fill_holes and not rep["after"]["watertight"]:
        try:
            closed, _steps, ok = make_watertight(mesh, WATERTIGHT_BUDGET)
        except Exception:
            ok = False
        if ok:
            fixed = closed
            rep["after"] = analyze(closed)
            rep["closed_further"] = True
    return fixed, rep


def _repair_with_triangulated_holes(mesh: Mesh) -> tuple[Mesh, dict]:
    """Basic repair for winding, then close each boundary loop by ear clipping instead of a fan."""
    m, rep = repair(Mesh(mesh.vertices, mesh.faces, mesh.name))      # fan-filled holes are redone below
    if rep["holes_filled"] == 0:
        return m, rep
    # redo the holes: undo the fan (faces that use the added centre vertices) and triangulate the loops
    n_orig = len(mesh.vertices)
    f = m.faces
    fan = np.any(f >= n_orig, axis=1)
    base = f[~fan]
    out = [base]
    count = {}
    for a, b, c in base:
        for u, w in ((a, b), (b, c), (c, a)):
            count[(u, w)] = count.get((u, w), 0) + 1
    boundary = [(u, w) for (u, w) in count if (w, u) not in count]
    nxt = {}
    for u, w in boundary:
        nxt.setdefault(w, []).append(u)
    used, filled = set(), 0
    verts = m.vertices[:n_orig]
    for start in list(nxt):
        if start in used:
            continue
        loop, cur = [], start
        while cur not in used and cur in nxt and nxt[cur]:
            used.add(cur)
            loop.append(cur)
            cur = nxt[cur][0]
        if len(loop) >= 3 and cur == start:
            tri = _triangulate_loop(verts[loop])
            out.append(np.array([[loop[a], loop[b], loop[c]] for a, b, c in tri]))
            filled += 1
    res = Mesh(verts, np.vstack(out), mesh.name)
    res.remove_degenerate()
    # keep the outward orientation found by the basic repair
    fixed, again = repair(res)
    rep["holes_filled"] = max(filled, again["holes_filled"])
    return fixed, rep


def _boundary_cycles(f: np.ndarray) -> list[np.ndarray]:
    """The open rims of a mesh as cycles of vertex indices, each in the direction of its faces' edges."""
    d = np.vstack([f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]])
    have = set(map(tuple, d.tolist()))
    nxt = {}
    for a, b in d.tolist():
        if (b, a) not in have:
            nxt.setdefault(a, []).append(b)
    cycles, used = [], set()
    for start in list(nxt):
        if start in used or len(nxt[start]) != 1:
            continue
        cyc, v = [], start
        while v not in used and v in nxt and len(nxt[v]) == 1:
            used.add(v)
            cyc.append(v)
            v = nxt[v][0]
        if v == start and len(cyc) >= 3:
            cycles.append(np.array(cyc))
    return cycles


def stitch_paired_rims(mesh: Mesh, gap: float = 0.1) -> tuple[Mesh, int]:
    """Join rims that run side by side - the outer and the inner surface of a crown exported unjoined at its
    margin, a hair apart - with a strip of triangles, instead of closing each with a flat lid (which covered
    every opening of a bridge). Only rims whose nearest rim is each other and no more than ``gap`` mm away
    (median) are joined. Returns (mesh, number of rims joined)."""
    v, f = np.asarray(mesh.vertices), np.asarray(mesh.faces)
    cycles = _boundary_cycles(f)
    if len(cycles) < 2:
        return mesh, 0
    centres = np.array([v[c].mean(axis=0) for c in cycles])

    def closeness(i, j):
        """Distances from points of rim i to rim j's line (not its vertices: the two rims have different
        vertex counts) - median and largest."""
        a = v[cycles[i]][::max(1, len(cycles[i]) // 80)]
        p0 = v[cycles[j]]
        seg = np.roll(p0, -1, axis=0) - p0
        t = np.clip(np.einsum("ijk,jk->ij", a[:, None, :] - p0[None], seg) / np.maximum((seg * seg).sum(1), 1e-18),
                    0.0, 1.0)
        dist = np.linalg.norm(p0[None] + t[..., None] * seg[None] - a[:, None, :], axis=2).min(axis=1)
        return float(np.median(dist)), float(dist.max())
    partner = {}
    for i in range(len(cycles)):
        order = np.argsort(np.linalg.norm(centres - centres[i], axis=1))
        j = int(order[1]) if len(order) > 1 else -1
        if j >= 0:
            med, worst = closeness(i, j)
            if med <= gap and worst <= 3 * gap:
                partner[i] = j
    new_faces, joined = [], 0
    for i, j in partner.items():
        if partner.get(j) != i or i > j:
            continue
        a = cycles[i]
        b = cycles[j][::-1]                     # the two rims of one seam run opposite ways
        k0 = int(np.argmin(np.linalg.norm(v[b] - v[a[0]], axis=1)))
        b = np.roll(b, -k0)
        n, m = len(a), len(b)
        ia = ib = 0
        tris = []
        while ia < n or ib < m:
            a0, a1 = a[ia % n], a[(ia + 1) % n]
            b0, b1 = b[ib % m], b[(ib + 1) % m]
            if ib >= m or (ia < n and np.linalg.norm(v[a1] - v[b0]) <= np.linalg.norm(v[a0] - v[b1])):
                tris.append((a1, a0, b0))          # uses rim edge a0->a1 the other way round
                ia += 1
            else:
                tris.append((b0, b1, a0))          # rim b runs reversed: its edges are b1->b0 in its faces
                ib += 1
        new_faces += tris
        joined += 2
    if not new_faces:
        return mesh, 0
    out = Mesh(v, np.vstack([f, np.array(new_faces, dtype=np.int64)]), mesh.name)
    return out, joined


def _directed_rims(faces: np.ndarray) -> list[list[int]]:
    """The open rims of a surface whose faces wind consistently, each as a closed loop of vertex indices in
    the direction its faces run along it. [] when a rim cannot be walked as simple loops."""
    f = np.asarray(faces, dtype=np.int64)
    u = np.concatenate([f[:, 0], f[:, 1], f[:, 2]])
    w = np.concatenate([f[:, 1], f[:, 2], f[:, 0]])
    n = int(max(u.max(), w.max())) + 1
    fwd = np.sort(u * n + w)
    rev = w * n + u
    pos = np.minimum(np.searchsorted(fwd, rev), len(fwd) - 1)
    open_ = fwd[pos] != rev
    nxt: dict = {}
    for a, b in zip(u[open_].tolist(), w[open_].tolist()):
        if a in nxt:
            return []                            # two rims through one point: not simple
        nxt[a] = b
    loops, used = [], set()
    for start in nxt:
        if start in used:
            continue
        loop, cur = [], start
        while cur not in used:
            used.add(cur)
            loop.append(cur)
            cur = nxt.get(cur, -1)
            if cur < 0:
                return []
        if cur != start or len(loop) < 3:
            return []
        loops.append(loop)
    return loops


def _clean_rims(f: np.ndarray, n: int, rounds: int = 10) -> np.ndarray:
    """Faces that keep a surface's rims from being walked as simple loops, taken off round by round: faces on
    an edge used three or more times or twice the same way, and faces round a point the rim passes twice
    (a "bowtie"). The rim grows a little there; a mask's closing fills it all the same."""
    for _ in range(rounds):
        if len(f) == 0:
            return f
        pairs = f[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 3, 2)
        und = np.sort(pairs, axis=2)
        k = und[:, :, 0] * n + und[:, :, 1]
        _u, inv, cnt = np.unique(k.ravel(), return_inverse=True, return_counts=True)
        bad = np.any(cnt[inv.ravel()].reshape(-1, 3) > 2, axis=1)
        d = pairs[:, :, 0] * n + pairs[:, :, 1]
        _u, inv, cnt = np.unique(d.ravel(), return_inverse=True, return_counts=True)
        bad |= np.any(cnt[inv.ravel()].reshape(-1, 3) > 1, axis=1)
        rev = pairs[:, :, 1].ravel() * n + pairs[:, :, 0].ravel()
        srt = np.sort(d.ravel())
        pos = np.minimum(np.searchsorted(srt, rev), len(srt) - 1)
        opn = srt[pos] != rev
        pinch = np.bincount(pairs[:, :, 0].ravel()[opn], minlength=n) > 1
        bad |= np.any(pinch[f], axis=1)
        if not bad.any():
            return f
        f = f[~bad]
    return f


def close_open_mask(mesh: Mesh, flat: float = 0.2, cut: float = 1.0) -> Mesh | None:
    """A gingiva mask sent as an open surface of no thickness (3Shape's "..._Tissue_17" not yet "_fixed"):
    its rims lie on the plane it stands on, the rim of its opening above it, and where the mask was cut off
    at its side (SFA-SOD260054346 Tissue_1, 20.12) a stretch of the rim rises over a straight line of that
    plane. Lidding each rim closed the opening (OBV-SOD260053582 Tissue_17) or left the mask open. Closed as
    the "_fixed" masks are: straight walls from the opening's rim down to the plane, a straight wall down
    from the cut side, and the bottom on the plane round the opening - the opening stays open all the way
    through. Tiny holes left by a few broken faces get a small lid. None when the mesh is not such a mask."""
    import shapely
    from shapely.geometry import Polygon
    v = np.asarray(mesh.vertices, dtype=np.float64)
    f = np.asarray(mesh.faces, dtype=np.int64)
    if len(f) == 0:
        return None
    f = _clean_rims(f, len(v))
    loops = _directed_rims(f)
    if len(loops) < 2:
        return None
    spread = [float(np.ptp(v[lp], axis=0).max()) for lp in loops]
    tiny = [lp for lp, sp in zip(loops, spread) if len(lp) <= 16 and sp < 2.0]
    loops = [lp for lp, sp in zip(loops, spread) if not (len(lp) <= 16 and sp < 2.0)]
    if len(loops) < 2:
        return None
    # the plane it stands on: of the flat rims, the one the widest rim lies on most
    widest = max(loops, key=lambda lp: float(np.ptp(v[lp], axis=0).max()))
    planes = []
    for lp in loops:
        pts = v[lp]
        c = pts.mean(axis=0)
        _s, _vals, vt = np.linalg.svd(pts - c, full_matrices=False)
        h = (v - c) @ vt[2]
        if (np.abs((pts - c) @ vt[2]).max() <= flat and min(h.max(), -h.min()) <= flat
                and np.mean(np.abs(h[widest]) <= flat) >= 0.3):
            # flat, the whole mask on one side, and the widest rim much on it (not a plane touching its top)
            planes.append((float(np.mean(np.abs(h[widest]) <= flat)), c, vt))
    if not planes:                               # no rim flat all round: the file's floor (3Shape's masks stand on z = 0)
        c = v[int(np.argmin(v[:, 2]))].copy()
        vt = np.eye(3)
        if np.mean(np.abs(v[widest, 2] - c[2]) <= flat) < 0.3:
            return None
        planes.append((0.0, c, vt))
    _w, c, vt = max(planes, key=lambda t: t[0])
    nrm = vt[2]
    side = (v - c) @ nrm
    if abs(side.max()) < abs(side.min()):        # the normal towards the mask
        nrm, side = -nrm, -side
    ax_u, ax_v = vt[0], np.cross(nrm, vt[0])

    def flat2(p):
        d = np.atleast_2d(p) - c
        return np.stack([d @ ax_u, d @ ax_v], axis=1)
    on = side <= flat
    new_v, walls, rings = [], [], []
    nv = len(v)

    def add(p):
        new_v.append(p)
        return nv + len(new_v) - 1
    for lp in loops:
        if np.min(side[lp]) < -flat:
            return None                          # a rim below the plane: not a mask
        low = {}
        if not on[lp].any():                     # an opening: its rim straight down onto the plane
            for i in lp:
                low[i] = add(v[i] - side[i] * nrm)
        else:                                    # on the plane, and stretches over a straight cut
            m = len(lp)
            start = next(j for j in range(m) if on[lp[j]] and not on[lp[(j + 1) % m]]) if not on[lp].all() else 0
            order = lp[start:] + lp[:start]
            j = 0
            while j < m:
                i = order[j]
                if on[i]:
                    low[i] = i
                    j += 1
                    continue
                k = j
                while not on[order[k % m]]:
                    k += 1
                a_i, b_i = order[j - 1], order[k % m]
                A = v[a_i] - side[a_i] * nrm
                B = v[b_i] - side[b_i] * nrm
                ab = B - A
                L = float(np.linalg.norm(ab))
                if L < 1e-6:
                    return None
                run = order[j:k] if k <= m else order[j:] + order[:k - m]
                q = v[run] - np.outer(side[run], nrm)
                t = (q - A) @ ab / (L * L)
                if np.max(np.linalg.norm(q - (A + np.outer(t, ab)), axis=1)) > cut:
                    return None                  # the stretch does not stand over a straight cut
                t = np.maximum.accumulate(np.clip(t, 0.0, 1.0))
                eps = 1e-4 / L
                t = np.minimum(np.maximum(t, eps + np.arange(len(t)) * eps), 1.0 - eps)
                t = np.maximum.accumulate(t + np.arange(len(t)) * 1e-9)
                if t[-1] >= 1.0:
                    return None
                for i2, tt in zip(run, t):
                    low[i2] = add(A + tt * ab)
                j = k
        for j in range(len(lp)):                 # each open edge a -> b gets its wall b, a, a', b'
            a, b = lp[j], lp[(j + 1) % len(lp)]
            a2, b2 = low[a], low[b]
            for tri in ([b, a, a2], [b, a2, b2]):
                if len(set(tri)) == 3:
                    walls.append(tri)
        rings.append([low[i] for i in lp])
    allv = np.vstack([v, np.array(new_v)]) if new_v else v
    rings2 = [flat2(allv[r]) for r in rings]
    k = int(np.argmax([abs(Polygon(r).area) if len(r) >= 3 else 0.0 for r in rings2]))
    try:
        poly = Polygon(rings2[k], [r for i, r in enumerate(rings2) if i != k])
        if not poly.is_valid:
            return None
        tris = shapely.get_parts(shapely.constrained_delaunay_triangles(poly))
    except Exception:
        return None
    # the bottom's triangles back to the rims' points (no point added: the triangulation uses the corners)
    where = {}
    for r, r2 in zip(rings, rings2):
        for i, p in zip(r, r2):
            where[(float(p[0]), float(p[1]))] = i
    bottom, ccws = [], []
    for t in tris:
        xy = np.asarray(t.exterior.coords)[:3]
        try:
            bottom.append([where[(float(x), float(y))] for x, y in xy])
        except KeyError:
            return None
        ccws.append((xy[1, 0] - xy[0, 0]) * (xy[2, 1] - xy[0, 1]) - (xy[1, 1] - xy[0, 1]) * (xy[2, 0] - xy[0, 0]) > 0)
    # the bottom runs each ring against the faces above it: its edge a -> b is b -> a in the bottom
    ring = rings[k]
    a, b = ring[0], ring[1]
    want = None
    for tri, ccw in zip(bottom, ccws):
        if a in tri and b in tri:
            ia, ib = tri.index(a), tri.index(b)
            want = ccw if (ib + 1) % 3 == ia else not ccw
            break
    if want is None:
        return None
    bottom = [tri if ccw == want else [tri[0], tri[2], tri[1]] for tri, ccw in zip(bottom, ccws)]
    lids = []
    for lp in tiny:                               # a few broken faces' hole: a small lid
        cen = len(allv) + len(lids)
        faces_l, fanned = _lid(allv, lp[::-1], cen)
        if fanned:
            lids.append(allv[lp].mean(axis=0))
        walls += [list(x) for x in faces_l]
    if lids:
        allv = np.vstack([allv, np.array(lids)])
    faces = np.vstack([f, np.array(walls, dtype=np.int64).reshape(-1, 3), np.array(bottom, dtype=np.int64)])
    # a fold in the flat rim: a bottom triangle on the very corners of a surface one - both go (no thickness)
    key = np.sort(faces, axis=1)
    _u, inv, cnt = unique_rows(key, return_inverse=True, return_counts=True)
    faces = faces[cnt[inv.ravel()] == 1]
    out = Mesh(allv, faces, mesh.name)
    if not out.is_watertight():
        return None
    g = out.faces
    d = np.sort(np.concatenate([g[:, 0], g[:, 1], g[:, 2]]) * len(allv) + np.concatenate([g[:, 1], g[:, 2], g[:, 0]]))
    if np.any(d[1:] == d[:-1]):
        return None                              # the faces do not wind one way all round
    t = allv[out.faces]
    if np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2])).sum() < 0:
        out = Mesh(allv, out.faces[:, ::-1].copy(), mesh.name)
    return out


def mask_closing(mesh: Mesh) -> Mesh | None:
    """:func:`close_open_mask` for a part named a gingiva mask that is open, else None. Never raises."""
    try:
        from .dental_cad import detect_indication
        if detect_indication(mesh.name or "") != "gingiva" or mesh.is_watertight():
            return None
        return close_open_mask(mesh)
    except Exception:
        return None


def _open_edges(faces: np.ndarray) -> int:
    """Edges of one face only (the rim of a hole)."""
    if len(faces) == 0:
        return 0
    e = np.sort(np.vstack([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]]), axis=1)
    _u, c = unique_rows(e, return_counts=True)
    return int((c == 1).sum())


def _bad_edges(faces: np.ndarray) -> int:
    """Edges not shared by exactly two faces (open or non-manifold)."""
    if len(faces) == 0:
        return 0
    e = np.sort(np.vstack([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]]), axis=1)
    _u, c = unique_rows(e, return_counts=True)
    return int((c != 2).sum())


def defects_slice_clean(mesh: Mesh) -> bool:
    """Are a mesh's open / non-manifold edges all in faces that are flat (horizontal)? Such faces give no
    section to any layer, so the layers come out as for a closed part. (A gingiva mask whose outer and inner
    bottoms touch in one plane: 10 bad edges, all flat - 153 clean layers, yet "not watertight".)"""
    f = np.asarray(mesh.faces)
    if len(f) == 0:
        return True
    e = np.sort(np.stack([f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]], axis=1), axis=2)
    flat = e.reshape(-1, 2)
    _u, inv, cnt = unique_rows(flat, return_inverse=True, return_counts=True)
    touched = np.any(cnt[inv].reshape(-1, 3) != 2, axis=1)
    if not touched.any():
        return True
    z = np.asarray(mesh.vertices)[f[touched], 2]
    return bool(np.all(z.max(axis=1) - z.min(axis=1) < 1e-3))     # flat to within a 1/50 layer (file rounding)


def drop_stray_faces(mesh: Mesh, rounds: int = 6) -> tuple[Mesh, int]:
    """Faces that only spoil a nearly closed surface: duplicates (the same three corners twice - both go when
    they face opposite ways, a wall of no thickness), and slivers none of whose edges is shared properly (every
    edge open or used three or more times). A gingiva mask's flat bottom had a few of these over its proper
    triangles: 6 open and 4 non-manifold edges, and the full repair tore it open (958 open edges). Returns
    (mesh, faces dropped); the mesh as it was when dropping does not make it better."""
    f = np.asarray(mesh.faces)
    if len(f) == 0:
        return mesh, 0
    start = _bad_edges(f)
    if start == 0:
        return mesh, 0
    key = np.sort(f, axis=1)
    _u, inv, cnt = unique_rows(key, return_inverse=True, return_counts=True)
    keep = np.ones(len(f), dtype=bool)
    for g in np.flatnonzero(cnt > 1):
        idx = np.flatnonzero(inv == g)
        ref = f[idx[0]]
        same = [i for i in idx if _same_turn(f[i], ref)]
        other = [i for i in idx if i not in same]
        if same and other:                      # opposite pairs: a zero-thickness wall - none of them stays
            pairs = min(len(same), len(other))
            keep[same[:pairs]] = False
            keep[other[:pairs]] = False
            rest = same[pairs:] + other[pairs:]
            keep[rest[1:]] = False
        else:
            keep[idx[1:]] = False
    f2 = f[keep]
    for _ in range(rounds):
        e = np.sort(np.stack([f2[:, [0, 1]], f2[:, [1, 2]], f2[:, [2, 0]]], axis=1), axis=2)
        flat = e.reshape(-1, 2)
        _u, inv, cnt = unique_rows(flat, return_inverse=True, return_counts=True)
        per_edge = cnt[inv].reshape(-1, 3)
        stray = np.all(per_edge != 2, axis=1)
        if not stray.any():
            break
        trial = f2[~stray]
        if _bad_edges(trial) >= _bad_edges(f2):
            break
        f2 = trial
    if _bad_edges(f2) >= start:
        return mesh, 0
    return Mesh(mesh.vertices, f2, mesh.name), int(len(f) - len(f2))


def _same_turn(a, b) -> bool:
    """The same three corners in the same turning order (one is a rotation of the other)."""
    a, b = list(a), list(b)
    return any(a == b[k:] + b[:k] for k in range(3))


def part_touching_edges(mesh: Mesh, limit: int = 2000) -> tuple[Mesh, int]:
    """A closed surface that touches itself along an edge (4, 6... faces on it, as many running each way): the
    faces are paired round the edge, each pair with the material between them, and each pair gets a middle point
    of its own there. No point moves and no face changes its place: the shape is the same, but every edge now
    has its two faces. Returns (mesh, edges parted); the mesh as it was when an edge is open or odd.
    (A jaw base with 3 such edges of 0.05-0.1 mm: 47 s of repairs left it "not watertight".)"""
    v, f = np.asarray(mesh.vertices, dtype=np.float64), np.asarray(mesh.faces)
    if len(f) == 0:
        return mesh, 0
    e = np.sort(np.concatenate([f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]]), axis=1)
    u, inv, cnt = unique_rows(e, return_inverse=True, return_counts=True)
    bad = np.flatnonzero(cnt != 2)
    if not len(bad) or len(bad) > limit or np.any(cnt[bad] % 2):
        return mesh, 0
    inv = inv.reshape(-1)
    touched = np.unique(np.flatnonzero(np.isin(inv, bad)) % len(f))
    faces = [tuple(int(i) for i in row) for row in f[touched]]        # only these are worked on
    points, new = [], len(v)
    for a, b in u[bad].tolist():
        p, q = v[a], v[b]
        axis = q - p
        n = float(np.linalg.norm(axis))
        if n < 1e-12:
            return mesh, 0
        axis = axis / n
        x = np.cross(axis, np.eye(3)[int(np.argmin(np.abs(axis)))])
        x /= np.linalg.norm(x)
        y = np.cross(axis, x)
        around = []
        for k, t in enumerate(faces):
            if a in t and b in t:
                i = t.index(a)
                forward = t[(i + 1) % 3] == b
                third = next(w for w in t if w not in (a, b))
                d = (v[third] if third < len(v) else points[third - len(v)]) - p
                around.append((math.atan2(float(d @ y), float(d @ x)) % (2 * math.pi), forward, k, third))
        around.sort(key=lambda r: (r[0], r[1]))
        m = len(around)
        if m < 4 or sum(r[1] for r in around) * 2 != m:
            return mesh, 0
        # the outside of a face running a -> b lies on the side of growing angle: its material is between it
        # and the face before it, so that one must run b -> a. Nested pairs are matched like brackets.
        start = next((i for i in range(m) if _brackets([around[(i + j) % m][1] for j in range(m)])), None)
        if start is None:
            return mesh, 0
        stack, pairs = [], []
        for j in range(m):
            r = around[(start + j) % m]
            if not r[1]:
                stack.append(r)
            else:
                pairs.append((stack.pop(), r))
        for pair in pairs:
            points.append((p + q) / 2)
            mid, new = new, new + 1
            for _ang, forward, k, third in pair:
                s, t = (a, b) if forward else (b, a)
                faces[k] = (s, mid, third)
                faces.append((mid, t, third))
    keep = np.ones(len(f), dtype=bool)
    keep[touched] = False
    out = Mesh(np.vstack([v, np.array(points)]), np.vstack([f[keep], np.array(faces, dtype=f.dtype)]), mesh.name)
    return (out, len(bad)) if out.is_watertight() else (mesh, 0)


def _brackets(forward: list) -> bool:
    depth = 0
    for x in forward:
        depth += -1 if x else 1
        if depth < 0:
            return False
    return depth == 0


FEW_TOUCHING = 50             # so few self-touching edges are parted at once, before any repair


WATERTIGHT_BUDGET = 12.0      # seconds the automatic closing (on load, in every check / slice) may spend


def _open_memo(mesh: Mesh) -> str:
    """The file marking a mesh the closing could not close - shared by the window and every worker process,
    kept between runs (2026-12-06: an exocad model base with an attachment merged in, 580k faces and 377
    non-manifold edges, was tried 9 ways for ~140 s on every island check, Fix and Fix all, and never closed)."""
    import hashlib
    import tempfile
    h = hashlib.blake2b(digest_size=16)
    h.update(b"2")        # the closing learned something new: what it could not close before is tried again
    h.update(np.ascontiguousarray(mesh.vertices).tobytes())
    h.update(np.ascontiguousarray(mesh.faces).tobytes())
    return os.path.join(tempfile.gettempdir(), "unislicer-open", h.hexdigest())


def known_unclosable(mesh: Mesh) -> bool:
    try:
        return os.path.exists(_open_memo(mesh))
    except (OSError, ValueError):
        return False


def _mark_unclosable(mesh: Mesh) -> None:
    try:
        p = _open_memo(mesh)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(mesh.name or "")
    except (OSError, ValueError):
        pass


def make_watertight(mesh: Mesh, budget: float | None = None) -> tuple[Mesh, dict, bool]:
    """Close a mesh as far as possible: the fast repair first (holes, winding); when that leaves it open, the
    advanced repair (weld near vertices, inner double walls, non-manifold edges, holes by triangulation), then
    the same with a coarser weld and without specks of scanner noise. Returns (mesh, report, watertight).
    ``budget``: seconds after which no further attempt starts; a mesh it could not close is remembered (by its
    content, for every process and the next run) and not tried again."""
    if mesh.is_watertight():
        return mesh, {"steps": []}, True
    if known_unclosable(mesh):
        return mesh, {"steps": [("known_open", {})]}, False
    t0 = time.time()
    best, rep, ok = _make_watertight(mesh, None if budget is None else t0 + budget)
    if not ok:
        _mark_unclosable(mesh)
    return best, rep, ok


def _make_watertight(mesh: Mesh, deadline: float | None) -> tuple[Mesh, dict, bool]:
    if 0 < _bad_edges(np.asarray(mesh.faces)) <= FEW_TOUCHING:
        parted, n = part_touching_edges(mesh)
        if n:
            return parted, {"steps": [("parted", {"edges": n})]}, True
    best, rep, ok = _repair_watertight(mesh, deadline)
    if not ok:                                   # no repair closed it: many self-touching edges parted too
        parted, n = part_touching_edges(best)
        if n:
            rep["steps"].append(("parted", {"edges": n}))
            return parted, rep, True
    return best, rep, ok


def _repair_watertight(mesh: Mesh, deadline: float | None) -> tuple[Mesh, dict, bool]:
    steps = []
    try:                                         # duplicate / stray faces over a nearly closed surface
        cleaned, n = drop_stray_faces(mesh)
        if n:
            steps.append(("stray", {"faces": n}))
            mesh = cleaned
            if mesh.is_watertight():
                return mesh, {"steps": steps}, True
    except Exception:
        pass
    try:                                         # rims a hair apart (a crown's margin): joined, not lidded
        stitched, n = stitch_paired_rims(mesh)
        if n:
            steps.append(("stitch", {"rims": n}))
            mesh = stitched
            if mesh.is_watertight():
                return mesh, {"steps": steps}, True
    except Exception:
        pass
    closed = mask_closing(mesh)                  # a gingiva mask sent as an open surface: its opening stays open
    if closed is not None:
        steps.append(("mask", {"faces": len(closed.faces) - len(mesh.faces)}))
        return closed, {"steps": steps}, True
    # what is left open: the attempt with the fewest bad edges, never one worse than the mesh itself (the
    # advanced repair once returned a mask with 958 open edges from one with 10)
    best, best_bad = mesh, _bad_edges(np.asarray(mesh.faces))
    if _open_edges(np.asarray(mesh.faces)):      # the fast repair closes holes: none open, nothing for it
        try:                                     # (a mesh with only non-manifold edges: 3.5 s for nothing)
            fixed, rep = repair(mesh)
            steps.append(("repair", rep))
            if fixed.is_watertight():
                return fixed, {"steps": steps}, True
            if _bad_edges(np.asarray(fixed.faces)) < best_bad:
                best, best_bad = fixed, _bad_edges(np.asarray(fixed.faces))
        except Exception:
            pass
    # the weld joins points by rounding them to a grid of the weld's size: two points a hair apart can fall
    # either side of a grid line, so whether a repair closes a mesh hung on where the mesh sat (a model closed
    # as read from its file, not once centred on the plate). Each weld is tried on the grid shifted too - the
    # mesh moved by a fraction of the weld and moved back exactly after
    # the 1 micron weld first (no part of a print is that fine): it closed model.stl in 3 s where the 0.1 micron
    # one spent 7 s and left it open; the finer weld after it, then the coarse one without scanner specks
    for weld, specks in ((1e-3, 0.0), (1e-4, 0.0), (1e-3, 0.0005)):
        for shift in (None, (0.37, 0.61, 0.23), (0.71, 0.13, 0.52)):
            if deadline is not None and time.time() > deadline:
                steps.append(("out_of_time", {}))
                return best, {"steps": steps}, False
            try:
                if shift is None:
                    fixed, rep = repair_advanced(mesh, weld=weld, remove_shells_below=specks)
                else:
                    d = np.asarray(shift) * weld
                    moved = Mesh(np.asarray(mesh.vertices, dtype=np.float64) + d, mesh.faces, mesh.name)
                    fixed, rep = repair_advanced(moved, weld=weld, remove_shells_below=specks)
                    fixed = Mesh(np.asarray(fixed.vertices, dtype=np.float64) - d, fixed.faces, fixed.name)
            except Exception:
                continue
            steps.append(("advanced", {k: v for k, v in rep.items() if k not in ("before", "after")}))
            if fixed.is_watertight():
                return fixed, {"steps": steps}, True
            if _bad_edges(np.asarray(fixed.faces)) < best_bad:
                best, best_bad = fixed, _bad_edges(np.asarray(fixed.faces))
    return best, {"steps": steps}, False


def repair_job(vertices, faces, name: str, mode: str, args: tuple = ()):
    """Process-pool entry point for the window's repairs (Print check > Fix, a repair learned from the user):
    run in a worker process, not on a thread of the window's own process - the repair's Python loops held the
    window there (stalls of 0.5-1.9 s, one of 69 s, in the lab's performance log of 2026-12-06).
    Returns (vertices, faces, report, watertight, unchanged)."""
    m = Mesh(vertices, faces, name)
    if mode == "watertight":
        fixed, rep, ok = make_watertight(m, *args)
    elif mode == "advanced":
        fixed, rep = repair_advanced_closed(m, *args)
        ok = bool(rep.get("after", {}).get("watertight"))
    else:
        fixed, rep = repair(m)
        ok = fixed.is_watertight()
    same = fixed is m
    return (None, None, rep, ok, True) if same else (fixed.vertices, fixed.faces, rep, ok, False)


def watertight_job(vertices, faces, name: str = ""):
    """Process-pool entry point: (vertices, faces, watertight) of the closed mesh."""
    m, _rep, ok = make_watertight(Mesh(vertices, faces, name), WATERTIGHT_BUDGET)
    return m.vertices, m.faces, ok


BURR_MIN = 0.05        # mm: a flat side this near the plate rests on it (as the contact colour from below)
BURR_MAX = 0.6         # a taller piece under the flat side is a part of the model, not a burr
BURR_FLAT = 0.6        # the flat side fills at least this much of the outline the model stands on
BURR_AREA = 0.05       # and all that sticks out under it covers no more than this much of the flat side


def bottom_burr(mesh: Mesh) -> float | None:
    """``mesh`` as it stands (its lowest point is where the plate is): the height of its flat underside over that
    point when only a small burr holds it up, else None. (Benny 27.12: a gingiva mask put on its flat side stood on a
    1.5 x 0.6 mm burr 0.13 mm high, and the first three layers were nearly empty.)"""
    if not len(mesh.faces):
        return None
    tri = mesh.triangles
    z = tri[:, :, 2]
    low = float(z.min())
    near = z.min(axis=1) < low + BURR_MAX + 0.1
    tri, z = tri[near], z[near] - low
    cross = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    size = np.linalg.norm(cross, axis=1)
    down = -cross[:, 2] / 2                                     # the area each covers on the plate
    flat = (down > 0) & (cross[:, 2] < -0.995 * size)
    if not flat.any():
        return None
    mid = z.mean(axis=1)
    order = np.argsort(mid[flat])
    h, w = mid[flat][order], np.cumsum(down[flat][order])
    end = np.searchsorted(h, h + 0.03, side="right") - 1        # the 0.03 mm band holding the most of it
    band = w[end] - np.concatenate([[0.0], w[:-1]])
    k = int(band.argmax())
    side = slice(k, int(end[k]) + 1)
    height = float(np.average(h[side], weights=np.maximum(down[flat][order][side], 1e-12)))
    if not BURR_MIN < height <= BURR_MAX:
        return None
    area = float(band[k])
    under = down[(down > 0) & (z.min(axis=1) < height - 0.02) & (mid < height - 0.005)].sum()
    if under > BURR_AREA * area:
        return None
    # the outline it stands on: everything facing down up to 1 mm over the flat side. A flat spot on a round
    # model, or one of a jaw's many small ledges, is not a side to stand on
    around = down[(down > 0) & (mid < height + 1.0)].sum()
    if area < 10.0 or area < BURR_FLAT * float(around):
        return None
    return height


def flatten_bottom(mesh: Mesh, matrix, height: float) -> Mesh:
    """``mesh`` (in its own coordinates; ``matrix`` is how it stands) with everything lower than ``height`` over its
    lowest point pressed up to that height. No face is added or taken away, so shades and parts stay with it."""
    m = np.asarray(matrix, dtype=np.float64)
    v = mesh.vertices @ m[:3, :3].T + m[:3, 3]
    plane = float(v[:, 2].min()) + height
    low = v[:, 2] < plane
    v[low, 2] = plane
    out = mesh.vertices.copy()
    out[low] = (v[low] - m[:3, 3]) @ np.linalg.inv(m[:3, :3]).T
    return Mesh(out, mesh.faces, mesh.name)
