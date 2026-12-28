"""Auto layout: place parts on the plate (bounding boxes, true footprints, or a grid), with options as in
PreForm, CHITUBOX, Lychee and Asiga Composer: spacing, edge margin, rotation about Z, which parts to place,
where to gather them, sort order and filling the plate with copies."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import shapely
from shapely.ops import unary_union
from shapely import affinity
from shapely.geometry import MultiPoint, Polygon, box

from .scene import SceneObject, arrange


@dataclass
class LayoutOptions:
    strategy: str = "contour"     # box (shelf rows) | contour (true footprints, tight) | grid (equal cells)
    spacing: float = 2.0          # gap between parts
    margin: float = 2.0           # free border inside the plate
    rotation: str = "free"        # none | 90 | free (15° steps) - turning parts about Z only (their tilt stays)
    scope: str = "all"            # all | selected | outside (only parts off the plate)
    anchor: str = "center"        # center | front_left | back_left | front_right | back_right
    sort: str = "area"            # area | height | name | none
    raft_slack: float = 0.0       # part of ``margin`` kept for a "solid lite" raft: the raft's real reach is used instead
    spare_margin: float = 0.0     # part of ``margin`` given up when parts find no room
    other_corners: bool = True    # parts left: packed from the other corners too
    step: float = 0.0             # search grid for contour placement (mm); 0 = from the plate size
    stencils: dict = field(default_factory=dict, repr=False, compare=False)     # the layout's own notes while it runs




def _raster_outline(m) -> Polygon:
    """The part's real outline seen from above (U-shaped dental arches nest), from a fine raster of its
    triangles; holes inside the outline are filled."""
    from PIL import Image, ImageDraw
    if len(m.faces) == 0:
        return Polygon()
    # corner by corner, not triangle by triangle: numpy is some 5 times quicker along the long side, and this is
    # worked out again for every part a layout turns
    xy = np.ascontiguousarray(m.vertices[:, :2])
    p0, p1, p2 = xy[m.faces[:, 0]], xy[m.faces[:, 1]], xy[m.faces[:, 2]]
    used_lo, used_hi = np.minimum(np.minimum(p0, p1), p2), np.maximum(np.maximum(p0, p1), p2)
    lo = first = used_lo.min(axis=0)
    hi = used_hi.max(axis=0)
    res = float(np.clip(max(hi - lo) / 500.0, 0.25, 1.0))      # 0.25 mm: far finer than the 2 mm gaps
    lo = lo - 2 * res
    w, h = (np.ceil((hi - lo) / res)).astype(int) + 2
    # a scan has hundreds of thousands of triangles smaller than a pixel: those just mark the pixels of
    # their corners (vectorised); only the bigger ones are drawn one by one
    span = used_hi - used_lo
    ext = np.maximum(span[:, 0], span[:, 1]) / res

    def corners(which):
        return (np.stack([p0[which], p1[which], p2[which]], axis=1) - lo) / res
    a = np.zeros((int(h), int(w)), dtype=bool)
    lim = [int(w) - 1, int(h) - 1]
    # every vertex (a scan's triangles are mostly under a pixel, so its vertices already cover it) ...
    # pixel k holds the points within half a pixel of k (rounding), so the outline errs equally both ways
    vp = np.clip(np.rint((xy - lo) / res).astype(np.int64), 0, lim)
    a[vp[:, 1], vp[:, 0]] = True
    # ... plus edge midpoints and centres of the 1-2 px triangles, and the bigger ones drawn one by one
    mid = corners((ext > 1.0) & (ext <= 2.0))
    if len(mid):
        samples = np.concatenate([(mid + mid[:, [1, 2, 0]]) / 2, mid.mean(axis=1, keepdims=True)], axis=1)
        pts = np.clip(np.rint(samples.reshape(-1, 2)).astype(np.int64), 0, lim)
        a[pts[:, 1], pts[:, 0]] = True
    big = corners(ext > 2.0).reshape(-1, 6)
    if len(big):
        img = Image.new("1", (int(w), int(h)), 0)
        draw = ImageDraw.Draw(img)
        rows = (big + 0.5).tolist()               # PIL pixel k spans [k, k+1): same centres as above
        try:                                      # straight to PIL's own drawing: its wrapper looks the colour up
            for row in rows:                      # again for every triangle (half the time of an outline)
                draw.draw.draw_polygon(row, 1, 1)
        except (AttributeError, TypeError):       # another PIL
            for row in rows:
                draw.polygon(row, fill=1, outline=1)
        a |= np.asarray(img, dtype=bool)
    rects = []
    for y in np.flatnonzero(a.any(axis=1)):
        e = np.flatnonzero(np.diff(np.concatenate([[0], a[y].astype(np.int8), [0]])))
        rects += [(x0, y, x1, y + 1) for x0, x1 in zip(e[::2], e[1::2])]
    if not rects:
        return MultiPoint(m.vertices[:, :2]).convex_hull
    r = np.array(rects, dtype=float)
    r = r - [0.5, 0.5, 0.5, 0.5]
    g = shapely.union_all(shapely.box(lo[0] + r[:, 0] * res, lo[1] + r[:, 1] * res,
                                      lo[0] + r[:, 2] * res, lo[1] + r[:, 3] * res)).simplify(res * 0.6)
    out = shapely.union_all([Polygon(p.exterior) for p in getattr(g, "geoms", [g]) if not p.is_empty])
    # never wider than the part itself
    return out.intersection(shapely.box(*first, *hi))


KEPT_TURNS = 32          # outlines kept per part: a layout tries 24 turns, from each corner again (they are small)


def _footprint_store(o: SceneObject) -> dict:
    store = o.mesh.__dict__.setdefault("_footprints", {})
    if store.get("_v") is not o.mesh.vertices:
        store.clear()
        store["_v"] = o.mesh.vertices
    return store


def _footprint_key(mat) -> tuple:
    return tuple(np.round(mat[:3, :3], 6).ravel())


def footprint_ready(o: SceneObject) -> bool:
    """Is the part's outline for its present turn worked out already (footprint is then quick)?"""
    return _footprint_key(o.world_matrix()) in _footprint_store(o)


def footprint_job(mesh, mat) -> tuple:
    """A part's outline for the worker pool (made on the window's thread it held the window ~1 s after
    opening models or turning them): (key, outline at the origin) for keep_footprint."""
    m = mesh.transform(mat)
    try:
        shape = _raster_outline(m) if len(m.faces) > 12 else MultiPoint(m.vertices[:, :2]).convex_hull
    except Exception:
        shape = MultiPoint(m.vertices[:, :2]).convex_hull
    if shape.is_empty:
        shape = MultiPoint(m.vertices[:, :2]).convex_hull
    return _footprint_key(mat), affinity.translate(shape, -mat[0, 3], -mat[1, 3])


def keep_footprint(o: SceneObject, key, shape) -> None:
    store = _footprint_store(o)
    if key not in store:
        if len(store) > KEPT_TURNS:
            store.pop(next(k for k in store if k != "_v"))
        store[key] = (shape,)


def footprint(o: SceneObject) -> Polygon:
    """The part as seen from above, in plate coordinates: its real outline (cached; recomputed only when the
    part is turned, tilted or scaled), so concave parts such as dental arches can nest."""
    mat = o.world_matrix()
    key = tuple(np.round(mat[:3, :3], 6).ravel())
    # kept on the mesh (a few orientations), so the outlines go with it - a global table kept every mesh
    # ever arranged alive
    store = o.mesh.__dict__.setdefault("_footprints", {})
    if store.get("_v") is not o.mesh.vertices:
        store.clear()
        store["_v"] = o.mesh.vertices
    hit = store.get(key)
    if hit is None:
        m = o.world_mesh()
        try:
            shape = _raster_outline(m) if len(m.faces) > 12 else MultiPoint(m.vertices[:, :2]).convex_hull
        except Exception:
            shape = MultiPoint(m.vertices[:, :2]).convex_hull
        if shape.is_empty:
            shape = MultiPoint(m.vertices[:, :2]).convex_hull
        hit = (affinity.translate(shape, -mat[0, 3], -mat[1, 3]),)
        if len(store) > KEPT_TURNS:              # the latest turns of this part
            store.pop(next(k for k in store if k != "_v"))
        store[key] = hit
    return affinity.translate(hit[0], mat[0, 3], mat[1, 3])


def spread_to_gap(shapes: list, gap: float, bounds=None, iters: int = 400):
    """Per-shape (dx, dy) so that no two shapes are nearer than ``gap`` mm, moving each as little as possible:
    too-close pairs are pushed apart along the line between their centres, over a few relaxation passes, so an
    arrangement is kept while parts that would touch are eased apart. ``shapes`` are shapely geometries in one
    frame; ``bounds`` (x0, y0, x1, y1), when given, is kept around every shape. Returns (offsets, ok) - ok is
    False when a shape could not be both separated and kept inside ``bounds`` (the plate is too full)."""
    n = len(shapes)
    off = np.zeros((n, 2))
    if n < 2:
        return [(0.0, 0.0)] * n, True
    for _ in range(iters):
        cur = [affinity.translate(shapes[i], off[i, 0], off[i, 1]) for i in range(n)]
        bb = [g.bounds for g in cur]
        moved = False
        for i in range(n):
            for j in range(i + 1, n):
                if (bb[i][0] - bb[j][2] > gap or bb[j][0] - bb[i][2] > gap or
                        bb[i][1] - bb[j][3] > gap or bb[j][1] - bb[i][3] > gap):
                    continue                                   # bounding boxes already far enough apart
                d = cur[i].distance(cur[j])
                if d >= gap - 1e-9:
                    continue
                ci, cj = cur[i].centroid, cur[j].centroid
                v = np.array([ci.x - cj.x, ci.y - cj.y])
                nv = float(np.hypot(*v))
                if nv < 1e-9:
                    v, nv = np.array([1.0, 0.0]), 1.0
                push = (v / nv) * ((gap - d) / 2.0 + 1e-3)
                off[i] += push
                off[j] -= push
                moved = True
        if bounds is not None:
            x0, y0, x1, y1 = bounds
            for i in range(n):
                bx0, by0, bx1, by1 = affinity.translate(shapes[i], off[i, 0], off[i, 1]).bounds
                off[i, 0] += max(0.0, x0 - bx0) - max(0.0, bx1 - x1)
                off[i, 1] += max(0.0, y0 - by0) - max(0.0, by1 - y1)
        if not moved:
            break
    cur = [affinity.translate(shapes[i], off[i, 0], off[i, 1]) for i in range(n)]
    ok = True
    for i in range(n):
        if bounds is not None:
            bx0, by0, bx1, by1 = cur[i].bounds
            if bx0 < bounds[0] - 1e-2 or by0 < bounds[1] - 1e-2 or bx1 > bounds[2] + 1e-2 or by1 > bounds[3] + 1e-2:
                ok = False
        for j in range(i + 1, n):
            if cur[i].distance(cur[j]) < gap - 1e-2:
                ok = False
    return [(float(off[i, 0]), float(off[i, 1])) for i in range(n)], ok


def _rotations(kind: str) -> list[float]:
    # a full turn (Benny 14.12): an arch turned 180 deg nests into another one; half a turn missed that
    return {"none": [0.0], "90": [0.0, 90.0, 180.0, 270.0],
            "free": [float(a) for a in range(0, 360, 15)]}.get(kind, [0.0])


def _scan_order(rect, anchor: str, step: float, w: float, h: float) -> np.ndarray:
    """Candidate centres inside ``rect`` for a footprint of size w x h, nearest to the anchor first."""
    x0, y0, x1, y1 = rect
    xs = np.arange(x0 + w / 2, x1 - w / 2 + 1e-6, step)
    ys = np.arange(y0 + h / 2, y1 - h / 2 + 1e-6, step)
    if len(xs) == 0 or len(ys) == 0:
        return np.zeros((0, 2))
    gx, gy = np.meshgrid(xs, ys)
    pts = np.column_stack([gx.ravel(), gy.ravel()])
    target = {"center": ((x0 + x1) / 2, (y0 + y1) / 2), "front_left": (x0, y0), "back_left": (x0, y1),
              "front_right": (x1, y0), "back_right": (x1, y1)}.get(anchor, ((x0 + x1) / 2, (y0 + y1) / 2))
    if anchor == "center":
        d = np.hypot(pts[:, 0] - target[0], pts[:, 1] - target[1])
    else:   # fill rows from the anchored corner (row first, then along the row)
        d = np.abs(pts[:, 1] - target[1]) * 1000 + np.abs(pts[:, 0] - target[0])
    return pts[np.argsort(d, kind="stable")]


def _order(objs: list[SceneObject], sort: str, prints: dict) -> list[SceneObject]:
    if sort == "area":
        return sorted(objs, key=lambda o: -prints[o.uid].area)
    if sort == "height":
        return sorted(objs, key=lambda o: -o.world_size()[2])
    if sort == "name":
        return sorted(objs, key=lambda o: o.name)
    return list(objs)


def _mask(geom, x0: float, y0: float, res: float, w: int, h: int) -> np.ndarray:
    """Cells of a (w x h) grid at ``res`` mm from (x0, y0) that ``geom`` touches (conservative: the outline
    cells count), as a bool array [row = y, column = x]."""
    from PIL import Image, ImageDraw
    img = Image.new("1", (max(1, w), max(1, h)), 0)
    draw = ImageDraw.Draw(img)
    for p in getattr(geom, "geoms", [geom]):
        if p.is_empty or p.geom_type != "Polygon":
            continue
        pts = [((x - x0) / res, (y - y0) / res) for x, y in np.asarray(p.exterior.coords)[:, :2]]
        if len(pts) >= 3:
            draw.polygon(pts, fill=1, outline=1)
        for ring in p.interiors:
            hole = [((x - x0) / res, (y - y0) / res) for x, y in np.asarray(ring.coords)[:, :2]]
            if len(hole) >= 3:
                draw.polygon(hole, fill=0, outline=1)
    return np.asarray(img, dtype=bool)


def with_raft_tab(o: SceneObject, shape, turn: float = 0.0):
    """``shape`` (the part's outline, turned ``turn`` degrees more for the layout) with the crescent tab of
    a "raft & label" raft added when the part gets one (``o.raft_tab``, set by the window), so neighbours
    keep clear of it. The tab sits at the part's own +x end, so it turns with the part."""
    if not o.__dict__.get("raft_tab") or shape.is_empty:
        return shape
    from .sla_supports import LABEL_RAFT_MARGIN, label_moon
    try:
        (fx, fy) = o.plate_frame()
        a = math.radians(turn)
        rot = np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])
        frame = (rot @ np.asarray(fx), rot @ np.asarray(fy))
        rough = shape.simplify(0.15)              # a layout outline: a coarse one is ~4x quicker to grow
        core = rough.buffer(LABEL_RAFT_MARGIN, quad_segs=4)
        return unary_union([core, label_moon(core, rough, frame)])
    except Exception:
        return shape


def keep_built_raft(o: SceneObject, shape) -> None:
    """The raft already built under the part (plate coordinates; None = not built): the layout then uses it
    instead of an estimate, as long as the part keeps its mesh, tilt and support points."""
    if shape is None or shape.is_empty:
        o.__dict__.pop("_built_raft", None)
        return
    mat = o.world_matrix()
    o.__dict__["_built_raft"] = (np.linalg.inv(mat[:3, :3]), affinity.translate(shape, -mat[0, 3], -mat[1, 3]),
                                 o.mesh, o.support_points)


def _same_points(a, b) -> bool:
    return a is b or (a is not None and b is not None and np.array_equal(a, b))


def share_built_raft(o: SceneObject, twin: SceneObject) -> None:
    """The same for a copy of the part the layout works on (its points are a copy of the part's)."""
    got = o.__dict__.get("_built_raft")
    twin.__dict__.pop("_built_raft", None)
    if got is not None and got[2] is o.mesh and _same_points(got[3], o.support_points):
        twin.__dict__["_built_raft"] = (got[0], got[1], twin.mesh, twin.support_points)


def _turned(rot, inv, shape, mat):
    """``shape`` kept at another turn (``inv``: that turn undone) as the part is now; None when the part was
    tilted or scaled since."""
    t = rot @ inv
    if abs(t[2, 2] - 1) > 1e-6 or not np.allclose(t @ t.T, np.eye(3), atol=1e-6) or np.linalg.det(t) < 0:
        return None
    return affinity.affine_transform(shape, [t[0, 0], t[0, 1], t[1, 0], t[1, 1], mat[0, 3], mat[1, 3]])


def raft_reach(o: SceneObject):
    """A "solid lite" raft's outline under the part as it is turned now, in plate coordinates: the raft built
    under it, else what one may cover at most. Kept per part; another turn about Z is the known one turned."""
    from .sla_supports import _tooth_sections, solid_lite_reach
    mat = o.world_matrix()
    rot = mat[:3, :3]
    built = o.__dict__.get("_built_raft")
    if built is not None and built[2] is o.mesh and _same_points(built[3], o.support_points):
        shape = _turned(rot, built[0], built[1], mat)
        if shape is not None:
            return shape
    store = o.mesh.__dict__.setdefault("_raft_reach", {})
    if store.get("_v") is not o.mesh.vertices:
        store.clear()
        store["_v"] = o.mesh.vertices
        store["shapes"] = []
    for inv, kept in store["shapes"]:
        shape = _turned(rot, inv, kept, mat)
        if shape is not None:
            return shape
    try:
        outline = _tooth_sections(o.world_mesh(), 16)
    except Exception:
        outline = Polygon()
    base = footprint(o)
    outline = base if outline.is_empty else outline
    # the raster outline too: it covers what lies between the sections
    shape = unary_union([solid_lite_reach(outline), base.buffer(1.0, quad_segs=6)])
    shape = affinity.translate(shape.simplify(0.02), -mat[0, 3], -mat[1, 3])
    store["shapes"] = store["shapes"][-5:] + [(np.linalg.inv(rot), shape)]
    return affinity.translate(shape, mat[0, 3], mat[1, 3])


CROWN_GAP = 4.0     # mm between two crowns / bridges (Benny 14.12, an iron rule); models keep the user's own gap


def grown_area(o, d: float) -> float:
    """Area of the part's outline grown by ``d`` mm (kept per part: the plates window asks it again on every
    redraw, and growing a dental outline costs up to a second on the window's thread)."""
    key = (tuple(np.round(o.world_matrix()[:3, :3], 6).ravel()), id(o.mesh.vertices), round(d, 4))
    got = o.__dict__.get("_grown_area")       # the area does not change when the part only moves
    if got is not None and got[0] == key:
        return got[1]
    shape = footprint(o)
    a = shape.simplify(0.05).buffer(d, quad_segs=4).area if d > 0 else shape.area
    o.__dict__["_grown_area"] = (key, a)
    return a


def part_gap(o, spacing: float) -> float:
    """The gap one part wants around it: crowns and bridges (Supports > Model type, or their file name) 4 mm
    apart, every other part - models, dies, antagonists, gingiva - the user's own spacing."""
    own = o.__dict__.get("layout_gap")
    if own is not None:
        return float(own)
    t = (getattr(o, "settings", None) or {}).get("sla_model_type")
    if t in (None, "", "auto"):
        key = (o.name or "", id(o.mesh))           # the guess from the shape is slow: once per part and mesh
        got = o.__dict__.get("_gap_type")
        if got is not None and got[0] == key:
            t = got[1]
        else:
            try:
                from . import dental_cad
                t = dental_cad.model_type_of(o.name or "", o.mesh)
            except Exception:
                t = ""
            o.__dict__["_gap_type"] = (key, t)
    return max(spacing, CROWN_GAP) if t == "cb" else spacing


def _quick_length(n: int) -> int:
    """The next length the Fourier transform is quick at (2, 3 and 5 only): a prime one takes several times longer."""
    while True:
        k = n
        for p in (2, 3, 5):
            while k % p == 0:
                k //= p
        if k == 1:
            return n
        n += 1


GAP_SLACK = 0.1          # mm: the raster outline errs outwards by more than this


def _place_contour(objs, fixed, rect, opt: LayoutOptions, region=None) -> list[SceneObject]:
    """Placement of the parts' real outlines (each grown by half the gap) on a fine grid: for every turn about Z
    all free positions are found at once (FFT correlation of the plate's occupancy with the part's shape), and
    the one nearest the anchor wins. Returns the parts that did not fit (left where they were).
    ``region`` limits placement to a round plate or a ring tray."""
    def half(o):                                   # each part grown by half its own gap
        return part_gap(o, opt.spacing) / 2
    # a "solid lite" raft's real reach: the margin goes round it, not round the part (rectangular plates)
    real_raft = opt.raft_slack > 0 and region is None
    if real_raft:
        s = opt.raft_slack
        rect = (rect[0] - s, rect[1] - s, rect[2] + s, rect[3] + s)
    rx0, ry0, rx1, ry1 = rect
    # the gap is between parts only: at the plate's edge the margin alone counts (Benny 14.12: what is printed
    # 0.5 mm from the edge), so the grid reaches half the largest gap past the margin, and each part may use
    # the band up to its own half gap
    g = max([half(o) for o in list(objs) + list(fixed)] or [0.0])
    x0, y0, x1, y1 = rx0 - g, ry0 - g, rx1 + g, ry1 + g
    res = max(0.25, min(opt.step if opt.step > 0 else 0.5, 1.0))
    W, H = int(math.floor((x1 - x0) / res)), int(math.floor((y1 - y0) / res))
    if W < 2 or H < 2:
        return list(objs)
    occ = np.zeros((H, W), dtype=bool)
    if region is not None:                         # cells outside a round / ring plate are taken
        occ |= ~_mask(region.buffer(-1e-3), x0, y0, res, W, H)[:H, :W]
    for o in fixed:
        occ |= _mask(with_raft_tab(o, footprint(o)).buffer(half(o), quad_segs=4), x0, y0, res, W, H)[:H, :W]

    def edge(h):                                   # the cells past the margin grown by half this part's gap
        out = np.ones((H, W), dtype=bool)
        lo = int(math.ceil((g - h) / res - 1e-6))
        cx1, cy1 = int(math.floor((g + (rx1 - rx0) + h) / res + 1e-6)), int(math.floor((g + (ry1 - ry0) + h) / res + 1e-6))
        out[max(0, lo):min(H, cy1), max(0, lo):min(W, cx1)] = False
        return out
    target = {"center": ((rx0 + rx1) / 2, (ry0 + ry1) / 2), "front_left": (rx0, ry0), "back_left": (rx0, ry1),
              "front_right": (rx1, ry0), "back_right": (rx1, ry1)}.get(opt.anchor, ((rx0 + rx1) / 2, (ry0 + ry1) / 2))
    prints = {o.uid: footprint(o) for o in objs}
    FH, FW = _quick_length(H), _quick_length(W)    # the cells past the plate stay empty and are not read
    stencils = opt.stencils                        # each part's shape at each turn, for the other corners too
    failed = []
    down = [(o, footprint(o)) for o in fixed]

    def put(o, extra) -> bool:                     # ``extra``: mm more round the part than half its gap
        base = prints[o.uid]
        c = tuple(np.asarray(base.centroid.coords[0]))
        occ_f = np.fft.rfft2((occ | edge(half(o))).astype(np.float32), s=(FH, FW))
        best = None
        grown = with_raft_tab(o, base, 0.0).buffer(half(o) + extra, quad_segs=4)   # grown once; a turn of it is the same
        turn = o.world_matrix()[:3, :3].round(6).tobytes()
        raft = None
        if real_raft:                    # a part with a raft type of its own: the whole margin round it
            own = (getattr(o, "settings", None) or {}).get("sla_raft_type")
            raft = (raft_reach(o) if own in (None, "", "solid_lite") else base.buffer(opt.raft_slack)).convex_hull
        for ang in _rotations(opt.rotation):
            key = (id(o.mesh.vertices), turn, bool(o.__dict__.get("raft_tab")), round(half(o) + extra, 6), ang, FH, FW, res)
            kept = stencils.get(key)
            if kept is None:
                shape = affinity.rotate(grown, ang, origin=c) if ang else grown
                bx = shape.bounds
                mw, mh = int(math.ceil((bx[2] - bx[0]) / res)) + 1, int(math.ceil((bx[3] - bx[1]) / res)) + 1
                spectrum = None
                if mw <= W and mh <= H:            # its own rows only: the others are empty
                    m = _mask(shape, bx[0], bx[1], res, mw, mh).astype(np.float32)
                    spectrum = np.conj(np.fft.fft(np.fft.rfft(m, n=FW, axis=1), n=FH, axis=0))
                kept = stencils[key] = (tuple(np.subtract(bx, (*c, *c))), mw, mh, spectrum, o.mesh.vertices)
            (sx0, sy0, sx1, sy1), (mw, mh, spectrum) = np.add(kept[0], (*c, *c)).tolist(), kept[1:4]
            if spectrum is None:
                continue
            rows = np.fft.ifft(occ_f * spectrum, axis=0)[:H - mh + 1]
            ok = np.fft.irfft(rows, n=FW, axis=1)[:, :W - mw + 1] < 0.5
            if raft is not None:
                bx0, by0, bx1, by1 = (affinity.rotate(raft, ang, origin=c) if ang else raft).bounds
                px, py = x0 + np.arange(ok.shape[1]) * res - sx0, y0 + np.arange(ok.shape[0]) * res - sy0
                ok = ok & (((by0 + py >= ry0 - 1e-6) & (by1 + py <= ry1 + 1e-6))[:, None]
                           & ((bx0 + px >= rx0 - 1e-6) & (bx1 + px <= rx1 + 1e-6))[None, :])
            if not ok.any():
                continue
            rows, cols = np.nonzero(ok)
            cx = x0 + cols * res + (sx1 - sx0) / 2          # shape-box centre at each free position
            cy = y0 + rows * res + (sy1 - sy0) / 2
            if opt.anchor == "center":
                score = np.hypot(cx - target[0], cy - target[1])
            else:                                           # rows from the anchored corner, then along the row
                score = np.abs(cy - target[1]) * 1000 + np.abs(cx - target[0])
            k = int(np.argmin(score))
            if best is None or score[k] < best[0] - 1e-6:
                best = (float(score[k]), ang, (cx[k], cy[k]))
        if best is None:
            return False
        _, ang, (tx, ty) = best
        if ang:
            o.apply_world_rotation(_z_rotation(ang))
        now = with_raft_tab(o, footprint(o)).buffer(half(o) + extra, quad_segs=4)   # move so the box centre lands on the chosen spot
        nx, ny = (now.bounds[0] + now.bounds[2]) / 2, (now.bounds[1] + now.bounds[3]) / 2
        o.x += tx - nx
        o.y += ty - ny
        return True

    def clear(o) -> bool:
        """The gap as it came out: the outline is a raster, and turned it can differ by a fraction of a mm from the
        one the place was found for (0.86 mm between two real parts, lab 27.12)."""
        a = footprint(o)
        return all(a.distance(b) >= half(o) + half(other) - GAP_SLACK for other, b in down)

    for o in _order(objs, opt.sort, prints):
        before, placed = o.state(), False
        for extra in (0.0, 0.2, 0.4):
            if not put(o, extra):
                break
            if clear(o):
                placed = True
                break
            o.restore(before)
        if not placed:
            failed.append(o)
            continue
        down.append((o, footprint(o)))
        occ |= _mask(with_raft_tab(o, footprint(o)).buffer(half(o), quad_segs=4), x0, y0, res, W, H)[:H, :W]
    return failed


def _z_rotation(deg: float) -> np.ndarray:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def _place_grid(objs, rect, opt: LayoutOptions) -> list[SceneObject]:
    """Equal cells sized for the largest part (good for many copies of one part)."""
    sizes = np.array([o.world_size()[:2] for o in objs])
    cw, ch = sizes.max(axis=0) + max(part_gap(o, opt.spacing) for o in objs)
    if any(o.__dict__.get("raft_tab") for o in objs):     # room for a "raft & label" tab at either end
        from .sla_supports import LABEL_RAFT_MARGIN, MOON_WIDTH
        cw, ch = cw + 2 * (LABEL_RAFT_MARGIN + MOON_WIDTH), ch + 2 * (LABEL_RAFT_MARGIN + MOON_WIDTH)
    x0, y0, x1, y1 = rect
    cols, rows = max(1, int((x1 - x0) // cw)), max(1, int((y1 - y0) // ch))
    cells = [(c, r) for r in range(rows) for c in range(cols)]
    ox = x0 + ((x1 - x0) - cols * cw) / 2 if opt.anchor == "center" else x0
    oy = y0 + ((y1 - y0) - rows * ch) / 2 if opt.anchor == "center" else y0
    if opt.anchor in ("back_left", "back_right"):
        cells = [(c, rows - 1 - r) for c, r in cells]
    if opt.anchor in ("front_right", "back_right"):
        cells = [(cols - 1 - c, r) for c, r in cells]
    failed = []
    for k, o in enumerate(objs):
        if k >= len(cells):
            failed.append(o)
            continue
        c, r = cells[k]
        o.x, o.y = ox + (c + 0.5) * cw, oy + (r + 0.5) * ch
    return failed


def _split_plate(plate, margin: float):
    """(rect, region): a rectangle (x0, y0, x1, y1), or a round / ring shape with its bounding box."""
    if hasattr(plate, "bounds") and hasattr(plate, "contains"):
        region = plate.buffer(-margin) if margin > 0 and not plate.buffer(-margin).is_empty else plate
        return tuple(plate.bounds), region
    return tuple(plate), None


def auto_layout(objects: list[SceneObject], plate, opt: LayoutOptions,
                selected: list[SceneObject] | None = None) -> list[SceneObject]:
    """Lay out parts on ``plate``: a rectangle (x0, y0, x1, y1) or a round / ring shape (shapely). When some
    find no room, once more with ``spare_margin`` less at the edge. Returns the parts not placed."""
    try:
        return _with_spare(objects, plate, opt, selected)
    finally:
        opt.stencils.clear()


def _with_spare(objects, plate, opt: LayoutOptions, selected) -> list[SceneObject]:
    if opt.spare_margin <= 0:
        return _auto_layout(objects, plate, opt, selected)
    start = [(o, o.state()) for o in objects]
    # the smaller margin (it is allowed) is tried before the other corners: the user's own corner stays
    failed = _auto_layout(objects, plate, LayoutOptions(**{**opt.__dict__, "other_corners": False}), selected)
    if not failed:
        return failed
    first = [o.state() for o, _ in start]
    for o, st in start:
        o.restore(st)
    less = LayoutOptions(**{**opt.__dict__, "margin": opt.margin - opt.spare_margin, "spare_margin": 0.0})
    again = _auto_layout(objects, plate, less, selected)
    if len(again) < len(failed):
        return again
    for (o, _), st in zip(start, first):
        o.restore(st)
    return failed


def _auto_layout(objects: list[SceneObject], plate, opt: LayoutOptions,
                 selected: list[SceneObject] | None = None) -> list[SceneObject]:
    plate, region = _split_plate(plate, opt.margin)
    x0, y0, x1, y1 = plate
    m = opt.margin if (x1 - x0) > 2 * opt.margin and (y1 - y0) > 2 * opt.margin else 0.0
    rect = (x0 + m, y0 + m, x1 - m, y1 - m)
    if m < opt.raft_slack:               # a plate too small for the margin: none kept
        opt = LayoutOptions(**{**opt.__dict__, "raft_slack": m})
    if opt.step <= 0:
        opt = LayoutOptions(**{**opt.__dict__, "step": max(0.5, min(x1 - x0, y1 - y0) / 120)})
    parts = [o for o in objects if o.role != "cutter"]
    if opt.scope == "selected":
        movable = [o for o in (selected or []) if o.role != "cutter"]
    elif opt.scope == "outside":
        p = region if region is not None else box(*plate)
        movable = [o for o in parts if not p.contains(footprint(o))]
    else:
        movable = parts
    movable = [o for o in movable if not getattr(o, "locked", False)]     # locked parts stay where they are
    moving = {id(o) for o in movable}          # by identity: copies of one part have equal values
    fixed = [o for o in parts if id(o) not in moving]
    if not movable:
        return []
    if region is not None:                  # round plate / ring tray: true footprints inside the shape
        failed = _place_with_fallback(movable, fixed, rect, opt, region)
    elif opt.strategy == "grid" and not fixed:
        failed = _place_grid(_order(movable, opt.sort, {o.uid: footprint(o) for o in movable}), rect, opt)
    elif opt.strategy == "box" and not fixed:
        if opt.rotation != "none":           # stand long parts across the rows
            for o in movable:
                s = o.world_size()
                if s[1] > s[0] * 1.15:
                    o.apply_world_rotation(_z_rotation(90))
        ok = arrange(movable, x1 - x0, y1 - y0, max(part_gap(o, opt.spacing) for o in movable), rect=rect)
        failed = [] if ok else [o for o in movable if not box(*plate).contains(footprint(o))]
    else:
        failed = _place_with_fallback(movable, fixed, rect, opt)
    if failed:
        park_outside(failed, plate, opt.spacing)
    return failed


ROOM_TRIES = 4           # layouts tried to make room for new parts
ROOM_SECONDS = 25.0      # and no new try after this long


def add_making_room(objects: list[SceneObject], new: list[SceneObject], plate, opt: LayoutOptions) -> list[SceneObject]:
    """``new`` parts (among ``objects``) onto a plate with parts on it. First into the room left, nothing else moved;
    when some find none, the parts on the plate move too, to make room - but never off it (Benny 27.12). A layout in
    which one of them found no place is not used: it is tried again with fewer new parts. Locked parts, and parts already
    waiting beside the plate, stay where they are. Returns the new parts that found no room (beside the plate)."""
    import time
    fresh = {id(o) for o in new}
    old = [o for o in objects if id(o) not in fresh and o.role != "cutter"]
    held = [(o, o.locked) for o in objects]
    area, region = _split_plate(plate, opt.margin)
    whole = region if region is not None else box(*area)
    on = [o for o in old if not o.locked and whole.buffer(0.01).contains(footprint(o))]
    free = {id(o) for o in on}
    begin = time.monotonic()

    def attempt(wanted, move):
        go = {id(o) for o in wanted} | (free if move else set())
        for o, was in held:
            o.locked = was if id(o) in go else True
        return auto_layout([o for o in objects if id(o) not in fresh or id(o) in go], plate, opt)

    def states():
        return [o.state() for o in objects]

    def back(to):
        for o, st in zip(objects, to):
            o.restore(st)

    start = states()
    try:
        failed = attempt(new, False)
        best, left = states(), failed
        if failed and on:
            size = {id(o): float(footprint(o).area) for o in on + list(new)}
            wanted = sorted(new, key=lambda o: size[id(o)])
            for _ in range(ROOM_TRIES):
                # more than nine tenths of the plate never fits: not tried
                while wanted and sum(size[id(o)] for o in on + wanted) > 0.9 * float(whole.area):
                    wanted.pop()
                if len(new) - len(wanted) >= len(left) or time.monotonic() - begin > ROOM_SECONDS:
                    break                              # no better than what is there already
                back(start)
                out = {id(o) for o in attempt(wanted, True)}
                if out & free:
                    wanted.pop()                       # the largest of the new ones goes on to the next plate
                    continue
                into = {id(o) for o in wanted} - out
                if len(new) - len(into) < len(left):
                    best, left = states(), [o for o in new if id(o) not in into]
                break
        back(best)
    finally:
        for o, was in held:
            o.locked = was
    if left:
        park_outside(left, area, opt.spacing, after=[o for o in old if id(o) not in free])
    return left


def park_outside(parts: list[SceneObject], plate, spacing: float = 2.0, after=()) -> None:
    """The parts that found no room: set out beside the plate (to its right), in columns, each clear of
    the others - never one on or inside another, as the ones left where they were did. They wait there
    for a second plate or for room to be made (Auto layout > "only parts off the plate")."""
    if not parts:
        return
    x0, y0, x1, y1 = plate
    gap = max(2.0, spacing)
    shapes = [with_raft_tab(o, footprint(o)) for o in parts]
    order = sorted(range(len(parts)), key=lambda i: -(shapes[i].bounds[3] - shapes[i].bounds[1]))
    col_x, y, col_w = x1 + max(10.0, 3 * gap), y0, 0.0
    waiting = [footprint(o).bounds[2] for o in after if footprint(o).bounds[2] > x1]
    if waiting:                                       # parts already waiting there: start right of them
        col_x = max(col_x, max(waiting) + gap)
    for i in order:
        bx0, by0, bx1, by1 = shapes[i].bounds
        w, h = bx1 - bx0, by1 - by0
        if y > y0 and y + h > y1:                     # this column is as deep as the plate: start the next one
            col_x, y, col_w = col_x + col_w + gap, y0, 0.0
        parts[i].x += col_x - bx0
        parts[i].y += y - by0
        y += h + gap
        col_w = max(col_w, w)


def _place_with_fallback(movable, fixed, rect, opt: LayoutOptions, region=None) -> list[SceneObject]:
    """Place from the chosen anchor; if some parts do not fit, also try packing from each corner and keep the
    arrangement that fits the most parts (the chosen anchor wins ties)."""
    start = [o.state() for o in movable]
    failed = _place_contour(movable, fixed, rect, opt, region)
    if not failed or not opt.other_corners:
        return failed
    best = (len(failed), [o.state() for o in movable], failed)
    for anchor in ("front_left", "back_left", "front_right", "back_right"):
        if anchor == opt.anchor:
            continue
        for o, st in zip(movable, start):
            o.restore(st)
        trial = LayoutOptions(**{**opt.__dict__, "anchor": anchor})
        f = _place_contour(movable, fixed, rect, trial, region)
        if len(f) < best[0]:
            best = (len(f), [o.state() for o in movable], f)
            if not f:
                break
    for o, st in zip(movable, best[1]):
        o.restore(st)
    return best[2]


def fill_plate(objects: list[SceneObject], source: SceneObject, plate, opt: LayoutOptions,
               limit: int = 200) -> list[SceneObject]:
    """Add copies of ``source`` until the plate is full; returns the copies that fit."""
    plate, region = _split_plate(plate, opt.margin)
    x0, y0, x1, y1 = plate
    if opt.step <= 0:
        opt = LayoutOptions(**{**opt.__dict__, "step": max(0.5, min(x1 - x0, y1 - y0) / 120)})
    added = []
    for _ in range(limit):
        dup = source.duplicate()
        share_built_raft(source, dup)
        rest = _place_contour([dup], [o for o in objects + added if o.role != "cutter"],
                              _inner(plate, opt.margin), opt, region)
        if rest:
            break
        added.append(dup)
    opt.stencils.clear()
    return added


def _inner(plate, margin):
    x0, y0, x1, y1 = plate
    m = margin if (x1 - x0) > 2 * margin and (y1 - y0) > 2 * margin else 0.0
    return (x0 + m, y0 + m, x1 - m, y1 - m)


def layout_stats(objects: list[SceneObject], plate: tuple) -> dict | None:
    """What a finished layout looks like: smallest gap between parts, smallest distance to the plate edge,
    and how far the group's centre sits from the plate centre (0 = centred, 1 = in a corner)."""
    parts = [o for o in objects if o.role != "cutter"]
    if not parts:
        return None
    prints = [footprint(o) for o in parts]
    gaps = [prints[i].distance(prints[j]) for i in range(len(prints)) for j in range(i + 1, len(prints))]
    x0, y0, x1, y1 = plate
    edge = min(min(p.bounds[0] - x0, p.bounds[1] - y0, x1 - p.bounds[2], y1 - p.bounds[3]) for p in prints)
    cx = np.mean([p.centroid.x for p in prints])
    cy = np.mean([p.centroid.y for p in prints])
    off = math.hypot((cx - (x0 + x1) / 2) / ((x1 - x0) / 2 or 1), (cy - (y0 + y1) / 2) / ((y1 - y0) / 2 or 1)) / math.sqrt(2)
    return {"gap": min(gaps) if gaps else None, "edge": edge, "offcentre": off, "count": len(parts)}


def align(objects: list[SceneObject], mode: str) -> None:
    """Align parts by their footprints (as CHITUBOX's Align): left / right / front / back edges, centre X / Y,
    or spread evenly along X / Y ('dist_x' / 'dist_y': equal gaps between neighbours). Locked parts are
    the reference and do not move."""
    parts = [o for o in objects if o.role != "cutter"]
    if len(parts) < 2:
        return
    boxes = {o.uid: footprint(o).bounds for o in parts}
    free = [o for o in parts if not o.locked]
    ref = [o for o in parts if o.locked] or parts
    rb = [boxes[o.uid] for o in ref]
    if mode in ("left", "right", "front", "back", "center_x", "center_y"):
        target = {"left": min(b[0] for b in rb), "right": max(b[2] for b in rb),
                  "front": min(b[1] for b in rb), "back": max(b[3] for b in rb),
                  "center_x": (min(b[0] for b in rb) + max(b[2] for b in rb)) / 2,
                  "center_y": (min(b[1] for b in rb) + max(b[3] for b in rb)) / 2}[mode]
        for o in free:
            b = boxes[o.uid]
            if mode == "left":
                o.x += target - b[0]
            elif mode == "right":
                o.x += target - b[2]
            elif mode == "front":
                o.y += target - b[1]
            elif mode == "back":
                o.y += target - b[3]
            elif mode == "center_x":
                o.x += target - (b[0] + b[2]) / 2
            else:
                o.y += target - (b[1] + b[3]) / 2
        return
    if mode in ("dist_x", "dist_y"):
        k = 0 if mode == "dist_x" else 1
        order = sorted(parts, key=lambda o: (boxes[o.uid][k] + boxes[o.uid][k + 2]) / 2)
        lo = boxes[order[0].uid][k]
        hi = boxes[order[-1].uid][k + 2]
        sizes = [boxes[o.uid][k + 2] - boxes[o.uid][k] for o in order]
        gap = (hi - lo - sum(sizes)) / (len(order) - 1)
        pos = lo
        for o, size in zip(order, sizes):
            if not o.locked:
                shift = pos - boxes[o.uid][k]
                if k == 0:
                    o.x += shift
                else:
                    o.y += shift
            pos += size + gap
        return
    raise ValueError(mode)


def capture_template(objects: list[SceneObject], plate) -> dict | None:
    """The user's own arrangement as a template ("Learn layout"): where each part sits on the plate (as a
    fraction of it), its outline seen from above (so its turn about Z can be matched later), the usual gap
    between neighbours, the border and which side of the plate the group keeps to."""
    parts = [o for o in objects if o.role != "cutter"]
    if len(parts) < 2:
        return None
    if not isinstance(plate, tuple):
        plate = tuple(plate.bounds)
    x0, y0, x1, y1 = plate
    prints = [footprint(o) for o in parts]
    near = []
    for i, p in enumerate(prints):
        near.append(min(p.distance(q) for j, q in enumerate(prints) if j != i))
    if min(near) < 0.3:
        return None                          # touching parts are a mistake, not a layout to copy
    st = layout_stats(parts, plate)
    cx = float(np.mean([p.centroid.x for p in prints]))
    cy = float(np.mean([p.centroid.y for p in prints]))
    if st["offcentre"] < 0.35:
        anchor = "center"
    else:
        anchor = ("front" if cy < (y0 + y1) / 2 else "back") + "_" + ("left" if cx < (x0 + x1) / 2 else "right")
    slots = []
    for p in prints:
        c = p.centroid
        shape = affinity.translate(p, -c.x, -c.y).simplify(0.3)
        ring = shape.exterior if hasattr(shape, "exterior") else shape.convex_hull.exterior
        slots.append({"fx": (c.x - x0) / ((x1 - x0) or 1), "fy": (c.y - y0) / ((y1 - y0) or 1),
                      "area": float(p.area), "outline": [[round(a, 2), round(b, 2)] for a, b in ring.coords]})
    return {"count": len(parts), "spacing": round(float(np.median(near)), 2), "min_gap": round(float(min(near)), 2),
            "margin": round(max(0.0, float(st["edge"])), 2), "anchor": anchor, "plate": [x0, y0, x1, y1], "slots": slots}


def apply_template(objects: list[SceneObject], plate, tpl: dict | None) -> bool:
    """Lay the parts out as the learned template: each part goes to the slot of the most similar size,
    turned about Z (15° steps, tilt kept) to best match the outline it had there. Returns False and leaves
    everything as it was if the parts do not fit that way (other sizes, or they would touch)."""
    parts = [o for o in objects if o.role != "cutter"]
    if not tpl or len(parts) != int(tpl.get("count", -1)) or any(o.locked for o in parts):
        return False
    if not isinstance(plate, tuple):
        plate_shape = plate
        plate = tuple(plate.bounds)
    else:
        plate_shape = box(*plate)
    x0, y0, x1, y1 = plate
    saved = [(o, o.x, o.y, o.base_rotation.copy(), o.rotation.copy()) for o in parts]
    slots = sorted(tpl["slots"], key=lambda q: -q["area"])
    order = sorted(parts, key=lambda o: -footprint(o).area)
    try:
        for o, slot in zip(order, slots):
            target = Polygon(slot["outline"])
            fp = footprint(o)
            c = fp.centroid
            base = affinity.translate(fp, -c.x, -c.y)
            best, best_angle = -1.0, 0.0
            for ang in range(0, 360, 15):
                cand = affinity.rotate(base, ang, origin=(0, 0))
                iou = cand.intersection(target).area / (cand.union(target).area or 1.0)
                if iou > best + 1e-9:
                    best, best_angle = iou, float(ang)
            if best_angle:
                o.apply_world_rotation(_z_rotation(best_angle))
            fp = footprint(o)
            c = fp.centroid
            o.x += x0 + slot["fx"] * (x1 - x0) - c.x
            o.y += y0 + slot["fy"] * (y1 - y0) - c.y
        prints = [footprint(o) for o in parts]
        gap = min(0.5, float(tpl.get("min_gap", 0.5)) * 0.8)
        ok = all(plate_shape.buffer(1e-6).contains(p) for p in prints) and all(
            prints[i].distance(prints[j]) >= gap for i in range(len(prints)) for j in range(i + 1, len(prints)))
    except Exception:
        ok = False
    if not ok:
        for o, x, y, base_rot, rot in saved:          # turns are kept in rotation too (the Rotation fields)
            o.x, o.y, o.base_rotation, o.rotation = x, y, base_rot, rot
    return ok
