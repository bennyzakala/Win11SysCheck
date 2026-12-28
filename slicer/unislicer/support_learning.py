"""Learning from the user's own support corrections (the lab asked for it on 2026-12-05).

After "Generate supports" the user adds supports where the automatic ones were too few and removes them where
they were too many. Each correction is remembered with WHERE on the part it was made - the part's type (crown /
bridge, die, model ...) and its zone seen from below:

* ``low``   - where the part starts, the lowest 0.3 mm (a bridge's incisal edges, a cusp tip);
* ``rim``   - up to RIM_MM in from the part's outline seen from below (a crown's margin ring, cusps, contacts);
* ``inner`` - further inside;

and how far the nearest other support was (the spacing the user wanted there).

A zone becomes a RULE only once the user corrected it the same way on MIN_PARTS different parts: "crown rim:
you add supports, about 1.2 mm apart" or "crown inner: you remove some". The next "Generate supports" then adds
points in that zone until none of it is further than the learned gap from a support, or thins it to the learned
gap - shown in green and counted in the status line, one Ctrl+Z away. The spacing and angle on screen are never
changed (the lab asked for that: learned values had quietly moved them before).

Safety: never on a crown's fitting surface (with "avoid the fitting surface"), never above the support zone,
never on a wall, at most MAX_ADD_SHARE more points, never under the part's minimum count, and the ``low`` zone -
what the part stands on first - is never thinned.

Standard library and numpy only (plus sla_supports' own maps); the GUI records, the assistant keeps the counts.
"""
from __future__ import annotations

import math

import numpy as np

from . import sla_supports
from .mesh import Mesh

ZONES = ("low", "rim", "inner")
LOW_MM = sla_supports.CROWN_LOW_BAND      # 0.3 mm over the part's lowest point
RIM_MM = 2.0                               # mm in from the outline seen from below
MIN_PARTS = 3                              # a rule needs corrections on this many different parts
DOMINANCE = 2.0                            # ... at least twice as many in that direction as the other way
MIN_RATE = 0.05                            # ... and at least 1 correction per 20 automatic supports there
MAX_ADD_SHARE = 0.4                        # at most this share more supports from the rules
MAX_REMOVE_SHARE = 0.3                     # at most this share of a zone's supports removed
GAP_LIMITS = (0.8, 8.0)                    # mm: a learned gap is kept within these
KEEP_GAPS = 30                             # the last gaps kept per zone
KEEP_PARTS = 30                            # the last part names kept per zone and direction
WALL_DEG = 0.0                             # a support placed on a wall (overhang angle <= this) teaches nothing


def model_key(cfg) -> str:
    """The part's type as the rules know it ("cb", "die", "model", ...; "other" when not set)."""
    t = str((cfg.get("sla_model_type") if cfg is not None else "") or "")
    return t if t and t not in ("auto", "plate") else "other"


def _grid_for(mesh: Mesh) -> float:
    lo, hi = mesh.bounds
    diag = float(math.hypot(float(hi[0] - lo[0]), float(hi[1] - lo[1])))
    return 0.25 if diag <= 40 else 0.5 if diag <= 100 else 1.0


class Context:
    """One part (as placed, in the same coordinates as its support points) seen from below: which zone a spot is
    in, and where more supports could stand."""

    def __init__(self, mesh: Mesh, steep: float | None = None):
        self.mesh = mesh
        self.steep = sla_supports.CROWN_STEEP if steep is None else steep      # no spot on a wall steeper than this
        g = _grid_for(mesh)
        z, nz, origin, g = sla_supports._underside_map(mesh, g)
        self.g, self.origin = g, np.asarray(origin, dtype=np.float64)
        self.z, self.nz = z, nz
        fp = np.isfinite(z)
        for _ in range(3):                       # a coarse mesh maps sparsely: fill gaps of up to a few cells
            fp = sla_supports._close(fp)
        self.fp = fp
        pad = np.pad(self.fp, 1)
        # the rim: what an erosion by RIM_MM takes away (4- and 8-neighbour steps in turn: close to a disc)
        core, k = pad.copy(), 0              # padded: the map's own border is outside the part too
        while k < int(math.ceil(RIM_MM / g)) and core.any():
            prev, core = core, sla_supports._erode(core)
            if k % 2:
                c = core.copy()
                c[1:, 1:] &= prev[:-1, :-1]
                c[:-1, :-1] &= prev[1:, 1:]
                c[1:, :-1] &= prev[:-1, 1:]
                c[:-1, 1:] &= prev[1:, :-1]
                core = c
            k += 1
        self.rim = self.fp & ~core[1:-1, 1:-1]
        self.zmin = float(mesh.bounds[0][2])

    def _cell(self, p) -> tuple[int, int]:
        i = int((float(p[0]) - self.origin[0]) / self.g)
        j = int((float(p[1]) - self.origin[1]) / self.g)
        return min(max(i, 0), self.z.shape[0] - 1), min(max(j, 0), self.z.shape[1] - 1)

    def zone(self, p) -> str:
        if float(p[2]) - self.zmin <= LOW_MM + 1e-6:
            return "low"
        i, j = self._cell(p)
        if not self.fp[i, j]:
            return "rim"
        return "rim" if self.rim[i, j] else "inner"             # the same band the candidates are taken from
    def zones(self, pts) -> list[str]:
        return [self.zone(p) for p in np.asarray(pts, dtype=np.float64).reshape(-1, 3)]

    def candidates(self, zone: str, top: float | None = None):
        """(N, 3) spots of ``zone`` a support could stand on (the underside, no wall), lowest surface per cell."""
        stand = self.fp & np.isfinite(self.z) & (self.nz < self.steep)
        cells = np.argwhere(stand)
        if not len(cells):
            return np.zeros((0, 3))
        zz = self.z[cells[:, 0], cells[:, 1]]
        h = zz - self.zmin
        rim = self.rim[cells[:, 0], cells[:, 1]]
        if zone == "low":
            keep = h <= LOW_MM
        elif zone == "rim":
            keep = (h > LOW_MM) & rim
        else:
            keep = (h > LOW_MM) & ~rim
        if top is not None:
            keep &= h <= top + 1e-6
        cells, zz = cells[keep], zz[keep]
        xy = cells * self.g + self.origin + self.g / 2
        return np.c_[xy, zz]


def nearest_gap(p, others) -> float:
    """How far (seen from below) the nearest of ``others`` is from ``p`` (inf when there is none)."""
    o = np.asarray(others, dtype=np.float64).reshape(-1, 3)
    if not len(o):
        return math.inf
    return float(np.min(np.hypot(o[:, 0] - float(p[0]), o[:, 1] - float(p[1]))))


def surface_angle(mesh: Mesh, p) -> float:
    """Overhang angle (from vertical) of the surface nearest to ``p``: > 0 an overhang, <= 0 a wall or a top."""
    centers = mesh.triangles.mean(axis=1)
    k = int(np.argmin(((centers - np.asarray(p, dtype=np.float64)) ** 2).sum(axis=1)))
    nz = float(mesh.face_normals()[k, 2])
    return float(np.degrees(np.arcsin(np.clip(-nz, -1, 1))))


# ----------------------------------------------------------------------------------------------- the rules
def _median(vals) -> float | None:
    v = [float(x) for x in vals or [] if isinstance(x, (int, float)) and math.isfinite(x)]
    return float(np.median(v)) if v else None


def rule_of(stats: dict, zone: str) -> dict | None:
    """The rule one zone's counts make, or None: {"kind": "add" | "remove", "gap": mm, "parts": n}."""
    if not isinstance(stats, dict):
        return None
    adds, removes = int(stats.get("adds", 0) or 0), int(stats.get("removes", 0) or 0)
    auto = max(1, int(stats.get("auto", 0) or 0))
    add_parts = len(set(stats.get("add_parts") or []))
    rm_parts = len(set(stats.get("rm_parts") or []))
    if add_parts >= MIN_PARTS and adds >= DOMINANCE * max(removes, 0.5) and adds >= MIN_RATE * auto:
        gap = _median(stats.get("add_gaps"))
        if gap is not None:
            return {"kind": "add", "gap": round(float(np.clip(gap, *GAP_LIMITS)), 2), "parts": add_parts}
    if zone != "low" and rm_parts >= MIN_PARTS and removes >= DOMINANCE * max(adds, 0.5) \
            and removes >= MIN_RATE * auto:
        gap = _median(stats.get("rm_gaps"))
        if gap is not None:
            return {"kind": "remove", "gap": round(float(np.clip(gap, *GAP_LIMITS)), 2), "parts": rm_parts}
    return None


def rules_for(table: dict, model: str, off=()) -> dict:
    """zone -> rule for one model type (the switched-off ones left out)."""
    out = {}
    for zone in ZONES:
        key = f"{model}|{zone}"
        if key in off:
            continue
        r = rule_of((table or {}).get(key), zone)
        if r:
            out[zone] = r
    return out


def record(table: dict, model: str, part: str, auto_zones: list, adds: list, removes: list) -> bool:
    """One finished session on one part into ``table`` (the assistant's "support_zones"):
    ``auto_zones`` the zone of each automatic support, ``adds`` / ``removes`` (zone, gap) of each correction."""
    if not auto_zones and not adds and not removes:
        return False
    for zone in ZONES:
        n_auto = sum(1 for z in auto_zones if z == zone)
        za = [g for z, g in adds if z == zone]
        zr = [g for z, g in removes if z == zone]
        if not (n_auto or za or zr):
            continue
        s = table.setdefault(f"{model}|{zone}", {"auto": 0, "adds": 0, "removes": 0, "add_parts": [],
                                                 "rm_parts": [], "add_gaps": [], "rm_gaps": []})
        s["auto"] = int(s.get("auto", 0)) + n_auto
        if za:
            s["adds"] = int(s.get("adds", 0)) + len(za)
            s["add_parts"] = ([p for p in s.get("add_parts", []) if p != part] + [part])[-KEEP_PARTS:]
            s["add_gaps"] = (list(s.get("add_gaps", [])) + [round(float(g), 3) for g in za
                                                             if math.isfinite(g)])[-KEEP_GAPS:]
        if zr:
            s["removes"] = int(s.get("removes", 0)) + len(zr)
            s["rm_parts"] = ([p for p in s.get("rm_parts", []) if p != part] + [part])[-KEEP_PARTS:]
            s["rm_gaps"] = (list(s.get("rm_gaps", [])) + [round(float(g), 3) for g in zr
                                                           if math.isfinite(g)])[-KEEP_GAPS:]
    return True


def merge_tables(tables: list[dict]) -> dict:
    """The same table from several computers (shared learning): counts the largest seen, parts joined, the
    longest list of gaps."""
    out: dict = {}
    for t in tables:
        for key, s in (t or {}).items():
            if not isinstance(s, dict):
                continue
            o = out.setdefault(key, {"auto": 0, "adds": 0, "removes": 0, "add_parts": [], "rm_parts": [],
                                     "add_gaps": [], "rm_gaps": []})
            for k in ("auto", "adds", "removes"):
                o[k] = max(int(o.get(k, 0)), int(s.get(k, 0) or 0))
            for k in ("add_parts", "rm_parts"):
                o[k] = (o[k] + [p for p in s.get(k) or [] if p not in o[k]])[-KEEP_PARTS:]
            for k in ("add_gaps", "rm_gaps"):
                if len(s.get(k) or []) > len(o[k]):
                    o[k] = list(s[k])[-KEEP_GAPS:]
    return out


# ------------------------------------------------------------------------------------------- applying them
def apply(mesh: Mesh, cfg, pts: np.ndarray, rules: dict, need: int = 0, ctx: Context | None = None):
    """``pts`` (the automatic points of ``mesh``, same coordinates) with the rules applied.
    Returns (points, added, removed): the learned points are the last ``added`` rows."""
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    if not rules or not len(pts):
        return pts, 0, 0
    ctx = ctx or Context(mesh, sla_supports.crown_steep(cfg))
    zone_of = np.array(ctx.zones(pts), dtype=object)
    keep = np.ones(len(pts), dtype=bool)
    removed = 0
    # thin first (so the gaps it leaves are measured by the adding)
    for zone, r in rules.items():
        if r["kind"] != "remove" or zone == "low":
            continue
        idx = np.flatnonzero(zone_of == zone)
        budget = int(MAX_REMOVE_SHARE * len(idx))
        while budget > 0 and keep.sum() > max(need, sla_supports.MIN_PART_POINTS):
            live = np.flatnonzero(keep)
            cand = [k for k in idx if keep[k]]
            if len(cand) < 2:
                break
            p = pts[live]
            best, kbest = math.inf, -1
            for k in cand:
                d = np.hypot(p[:, 0] - pts[k, 0], p[:, 1] - pts[k, 1])
                d[live == k] = math.inf
                m = float(d.min())
                if m < best:
                    best, kbest = m, k
            if kbest < 0 or best >= r["gap"]:
                break
            keep[kbest] = False
            removed += 1
            budget -= 1
    base = pts[keep]
    added: list = []
    limit = max(2, int(MAX_ADD_SHARE * len(pts)))
    zone_top = float(cfg.get("sla_support_zone", 0.0) or 0.0) if cfg is not None else 0.0
    avoid_fit = bool(cfg.get("sla_avoid_fit", False)) if cfg is not None else False
    caster = sla_supports.caster_for(mesh)
    for zone, r in rules.items():
        if r["kind"] != "add" or len(added) >= limit:
            continue
        cand = ctx.candidates(zone, top=zone_top if zone_top > 0 else None)
        if not len(cand):
            continue
        cur = np.vstack([base] + ([np.array(added)] if added else []))
        d = np.full(len(cand), np.inf)
        for c0 in range(0, len(cur), 256):
            c = cur[c0:c0 + 256]
            d = np.minimum(d, np.min(np.hypot(cand[:, 0, None] - c[None, :, 0], cand[:, 1, None] - c[None, :, 1]),
                                     axis=1))
        alive = np.ones(len(cand), dtype=bool)
        while len(added) < limit:
            score = np.where(alive, d, -1.0)
            k = int(np.argmax(score))
            if score[k] <= r["gap"]:
                break
            p = cand[k]
            if avoid_fit and bool(sla_supports.fitting_surface(mesh, p[None, :])[0]):
                near = np.hypot(cand[:, 0] - p[0], cand[:, 1] - p[1]) < 4 * ctx.g
                alive[near & (np.abs(cand[:, 2] - p[2]) < 0.5)] = False
                continue
            # the map keeps each cell's lowest spot: the support touches the surface right at the cell's centre
            zs, faces = caster.hits(p[0], p[1])
            down = caster.normals[faces, 2] < -0.02 if len(zs) else np.zeros(0, dtype=bool)
            near = down & (np.abs(zs - p[2]) < 1.0) if len(zs) else down
            alive[k] = False
            if not np.any(near):
                continue
            q = np.array([p[0], p[1], float(zs[near][np.argmin(np.abs(zs[near] - p[2]))])])
            added.append(q)
            d = np.minimum(d, np.hypot(cand[:, 0] - p[0], cand[:, 1] - p[1]))
    out = np.vstack([base] + ([np.array(added)] if added else []))
    return out, len(added), removed


def points_job(mesh: Mesh, matrix, lift: float, cfg, rules: dict | None = None):
    """sla_supports.points_job, then the learned rules for this part's type - for the worker pool. The map of
    the part's zones is made only when a rule applies (a 600k-triangle jaw takes ~0.6 s)."""
    pts, report = sla_supports.points_job(mesh, matrix, lift, cfg)
    report["learned_added"] = report["learned_removed"] = 0
    if not rules or not len(pts):
        return pts, report
    try:
        world = mesh.transform(matrix).translated([0, 0, lift])
        new, added, removed = apply(world, cfg, pts, rules, int(report.get("min_points", 0) or 0))
        pts = new
        report["learned_added"], report["learned_removed"] = added, removed
    except Exception:                         # the learning never stands in the way of the supports themselves
        pass
    return pts, report
