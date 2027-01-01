"""Front bridges lean back on the plate (Benny 28.12: how he turns them by hand, it helps the print).

Straight, with the opening up, the front of the front teeth leans out over the plate: supports stood on it, or little was
left to hold the part. Leaned back until the front no longer hangs over, the supports go under the teeth's edges and to
their inner side. Bridges of front teeth (1-3 of each quarter), also with some premolars ("43-45" too, Benny 1.1.2027)
or round the arch, known by the lab's file name; single crowns, bridges of back teeth and screw-retained parts stand straight, and so does a bridge
whose front is not known for sure. Only on a printer that asks for it (``sla_crown_lean``, the most degrees)."""
from __future__ import annotations

import re

import numpy as np

HANG = 0.17            # normal z: the front hangs over where it leans out more than ~10 degrees
FRONT = 0.3            # a face looks to the front from here on (normal along the front direction)
LEFT = 0.2             # share of the hanging front that may stay: more lean brings little
STEP = 3               # degrees
MIN_LEAN = 9.0         # less than this is not worth turning a part for
ARCH_WIDTH = 20.0      # mm: a bridge this wide shows the arch's curve, which says where its front is
ARCH_DEPTH = 1.0       # mm: how far the curve must bulge for that
POCKETS_SURE = 0.05    # of the outline's hull: how much bigger the gaps between the teeth must be on the inner side
HOLLOW = 0.5           # mm2: a hole this big in a section near the biting edge is a screw channel, not a groove
CANINE_SURE = 0.5      # mm: by at least one of the three signs the canine's end must differ this much from the other
SHORT = 4              # units: up to here half of the teeth in front are enough, in a longer bridge most must be

_FDI = r"[1-4][1-8]"
_COUNTED = re.compile(rf"-({_FDI})-({_FDI})-[A-Za-z]{{0,2}}(\d{{1,2}})(?=[-_.]|$)")      # from - to - how many units
_ORDER = re.compile(rf"-[PMS]-+(?:[A-Z]+\d+-)?({_FDI}(?:-{_FDI})*)(?=[-_. ]|$)")
_LOOSE = re.compile(rf"(?:^|(?<!\b20\d\d)[-_ ])({_FDI})-({_FDI})(?=[-_. ]|$)")             # not a date's month and day


def _span(a: int, b: int) -> list[int]:
    """The teeth from ``a`` to ``b`` round one jaw ([] when they are not in the same jaw)."""
    (qa, na), (qb, nb) = divmod(a, 10), divmod(b, 10)
    if qa == qb:
        return [qa * 10 + n for n in range(min(na, nb), max(na, nb) + 1)]
    if {qa, qb} not in ({1, 2}, {3, 4}):
        return []
    return [qa * 10 + n for n in range(1, na + 1)] + [qb * 10 + n for n in range(1, nb + 1)]


def teeth(name: str) -> list[int]:
    """The teeth of the bridge the lab's file name speaks of; [] when it does not say."""
    name = name or ""
    for m in _COUNTED.finditer(name):
        span = _span(int(m[1]), int(m[2]))
        if len(span) == int(m[3]):
            return span
    listed = [[int(x) for x in m[1].split("-")] for m in _ORDER.finditer(name)]
    if len(listed) == 1 and len(listed[0]) == 2:
        return _span(*listed[0])
    if listed:
        return sorted({x for part in listed for x in part})
    m = _LOOSE.search(name)
    return _span(int(m[1]), int(m[2])) if m else []


def front_teeth(name: str) -> bool:
    """Does the name speak of a bridge that stands on front teeth: half of its teeth in a short one ("13-14", "12-14"),
    most of them in a long one ("44-35"; not "16-26", a whole arch); or of a canine with its premolars ("43-45")?"""
    all_ = teeth(name)
    front = sum(t % 10 <= 3 for t in all_)
    if len(all_) < 2 or len({t // 10 in (1, 2) for t in all_}) != 1:
        return False
    if canine_first(all_):
        return True
    return 2 * front >= len(all_) if len(all_) <= SHORT else 2 * front > len(all_)


def canine_first(all_: list[int]) -> bool:
    """A canine and the premolars behind it, nothing else ("43-44", "43-45")."""
    return sorted(t % 10 for t in all_) in ([3, 4], [3, 4, 5]) and len({t // 10 for t in all_}) == 1


def _about(front, degrees: float) -> np.ndarray:
    """The turn that leans a part back: its ``front`` (a level direction) comes up by ``degrees``."""
    f = np.array([front[0], front[1], 0.0])
    f /= np.linalg.norm(f) or 1.0
    up = np.array([0.0, 0.0, 1.0])
    k = np.cross(f, up)
    K = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    a = np.radians(degrees)
    return np.eye(3) + np.sin(a) * K + (1 - np.cos(a)) * K @ K


def _front_of(mesh):
    """The level direction the front of the teeth looks to, for a part with its opening up: where the arch bulges; in a
    short bridge the side with the smaller gaps between its teeth (they narrow towards the tongue). None when neither
    says it clearly. Checked on 60 bridges of the lab (28.12): right in every one it answered for."""
    p = np.asarray(mesh.vertices, dtype=float)
    z = p[:, 2] - p[:, 2].min()
    height = float(z.max())
    low = p[z < 0.3 * height][:, :2]                    # the biting edges: they run along the teeth
    if len(low) < 10:
        return None
    mid = low.mean(axis=0)
    along, across = np.linalg.svd(low - mid, full_matrices=False)[2]
    u, v = (p[:, :2] - mid) @ along, (p[:, :2] - mid) @ across
    width, centre = float(np.ptp(u)), float(u.max() + u.min()) / 2
    inner, outer = v[np.abs(u - centre) < 0.15 * width], v[np.abs(u - centre) > 0.4 * width]
    if width >= ARCH_WIDTH and len(inner) and len(outer):
        bulge = float(inner.max() + inner.min() - outer.max() - outer.min()) / 2
        if abs(bulge) > ARCH_DEPTH:
            return np.r_[across * np.sign(bulge), 0.0]
    more = _pockets(mesh, mid, along, across, height)
    return np.r_[across * np.sign(more), 0.0] if abs(more) >= POCKETS_SURE else None


def _front_by_canine(mesh, all_: list[int]):
    """The same for a canine with its premolars (``all_``): nearly straight, so neither the curve nor the gaps say it (the
    gaps often name the wrong side). The canine is the end that reaches lower, is taller and is thinner at its edge than the
    last premolar; with the quarter from the name that gives the front. None when the three do not all agree or hardly differ, or the part is
    hollow where it should bite (an implant part the other way up). Right in all 39 of the lab's it answered for (1.1.2027)."""
    from .slicing import slice_mesh
    p = np.asarray(mesh.vertices, dtype=float)
    low, height = float(p[:, 2].min()), float(np.ptp(p[:, 2]))
    for cut in slice_mesh(mesh, [low + height * f for f in (0.03, 0.05)]):   # a thin crown opens from 0.08
        for g in getattr(cut, "geoms", [cut]):
            if g.geom_type == "Polygon" and any(_area(h) > HOLLOW for h in g.interiors):
                return None
    flat = p[:, :2] - p[:, :2].mean(axis=0)
    along = np.r_[np.linalg.svd(flat, full_matrices=False)[2][0], 0.0]
    across = np.cross([0.0, 0.0, 1.0], along)
    u, v = p @ along, p @ across
    tooth = 0.8 * float(np.ptp(u)) / len(all_)
    ends = []
    for end in (u < u.min() + tooth, u > u.max() - tooth):
        z = p[end, 2]
        edge = v[end][z < z.min() + 0.45 * np.ptp(z)]
        ends.append((z.min(), -np.ptp(z), np.ptp(edge)))
    first = {bool(a < b) for a, b in zip(*ends)}         # is the canine the end where ``along`` begins?
    if len(first) != 1 or max(abs(a - b) for a, b in zip(*ends)) < CANINE_SURE:
        return None
    return across * (1 if first.pop() else -1) * (1 if all_[0] // 10 in (1, 3) else -1)


def _area(ring) -> float:
    from shapely.geometry import Polygon
    return float(Polygon(ring).area)


def _pockets(mesh, mid, along, across, height: float) -> float:
    """How much bigger the gaps round the teeth are on the side away from ``across``, as a share of the whole outline."""
    from shapely.geometry import LineString, Polygon
    from shapely.ops import unary_union
    from .slicing import slice_mesh
    base, out = float(mesh.bounds[0][2]), []
    for cut in slice_mesh(mesh, [base + height * f for f in (0.2, 0.3, 0.4)]):
        parts = [Polygon(g.exterior) for g in getattr(cut, "geoms", [cut]) if g.geom_type == "Polygon" and not g.is_empty]
        if not parts:
            continue
        shape = unary_union(parts)
        hull = shape.convex_hull
        side = {True: 0.0, False: 0.0}
        gaps = hull.difference(shape)
        for gap in getattr(gaps, "geoms", [gaps]):
            if gap.is_empty or gap.area < 0.02:
                continue
            c = np.asarray(gap.centroid.coords[0]) - mid
            line = LineString([mid + along * (c @ along) + across * k for k in (-60.0, 60.0)]).intersection(shape)
            at = [(np.asarray(q)[:2] - mid) @ across for g in getattr(line, "geoms", [line]) if not g.is_empty
                  for q in (g.coords[0], g.coords[-1])]
            side[bool(c @ across > (np.mean(at) if at else 0.0))] += gap.area
        out.append((side[False] - side[True]) / hull.area)
    return float(np.mean(out)) if out else 0.0


def _find(mesh):
    """(opening, front, hanging area of the front per STEP of lean), directions in the mesh's own frame; None: unknown."""
    from . import dental_cad
    from .mesh import rotation_between
    opening = dental_cad.opening_direction(mesh)
    if opening is None or dental_cad.implant_arch(mesh) or dental_cad.screw_retained(mesh):
        return None                                      # leaned, a screw channel seals in the print
    up = rotation_between(opening / np.linalg.norm(opening), np.array([0.0, 0.0, 1.0]))
    turn = np.eye(4)
    turn[:3, :3] = up
    stood = mesh.decimated(40000).transform(turn)
    t = np.asarray(stood.triangles, dtype=float)
    named = teeth(mesh.name)
    front = _front_by_canine(stood, named) if canine_first(named) else _front_of(stood)
    if front is None:
        return None
    n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    size = np.linalg.norm(n, axis=1)
    n /= size[:, None] + 1e-15
    face = n @ front > FRONT
    n, size = n[face], size[face]
    hang = [float(size[(n @ _about(front, a).T)[:, 2] < -HANG].sum()) for a in range(0, 61, STEP)]
    return opening / np.linalg.norm(opening), up.T @ front, hang


def _known(mesh):
    from .dental_cad import _memo
    return _memo(mesh, "_front_lean", lambda: _safe(mesh))


def _safe(mesh):
    try:
        return _find(mesh)
    except Exception:                                    # not known: the part stands straight, as before
        return None


def wanted(cfg, name: str) -> bool:
    """Does this printer lean this bridge back?"""
    return float(cfg.get("sla_crown_lean") or 0.0) > 0 and front_teeth(name)


def degrees(mesh, most: float) -> float:
    """How far to lean it back: until a fifth of the hanging front is left, at most ``most``; 0 = it stands straight."""
    known = _known(mesh)
    if known is None or known[2][0] <= 0:
        return 0.0
    for i, area in enumerate(known[2]):
        if i * STEP > most:
            break
        if area <= LEFT * known[2][0]:
            most = i * STEP
            break
    return float(most) if most >= MIN_LEAN else 0.0


def lean(mesh, matrix, most: float) -> np.ndarray:
    """The world turn that leans a part back that stands with its opening up as placed by ``matrix``."""
    a = degrees(mesh, most)
    if not a:
        return np.eye(3)
    return _about(np.asarray(matrix, dtype=float)[:3, :3] @ _known(mesh)[1], a)


def leaning(mesh, matrix) -> bool:
    """Does it lean back as it is placed now: opening up, the front at least MIN_LEAN off upright?"""
    known = _known(mesh)
    if known is None:
        return False
    m = np.asarray(matrix, dtype=float)[:3, :3]
    opening, front = m @ known[0], m @ known[1]
    return bool(opening[2] > 0.5 * np.linalg.norm(opening)
                and front[2] > np.sin(np.radians(MIN_LEAN - 1.0)) * np.linalg.norm(front))
