"""Objects placed on the build plate."""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

import numpy as np

from .mesh import Mesh, euler_angles, euler_matrix

_ids = itertools.count(1)


@dataclass(eq=False)       # each part is itself: compare by identity (copies share a mesh and equal fields)
class SceneObject:
    mesh: Mesh                                  # source mesh, centred on its own origin
    name: str = ""
    x: float = 0.0                              # centre position on the bed (mm)
    y: float = 0.0
    rotation: np.ndarray = field(default_factory=lambda: np.zeros(3))   # degrees, XYZ
    scale: np.ndarray = field(default_factory=lambda: np.ones(3))
    base_rotation: np.ndarray = field(default_factory=lambda: np.eye(3))  # from "lay flat"
    mirror: np.ndarray = field(default_factory=lambda: np.ones(3))         # -1 flips that axis
    # resin support contact points in the mesh's own coordinates; None = place automatically
    support_points: np.ndarray | None = None
    # manual drain holes: (N, 6) surface point and outward normal, in the mesh's own coordinates
    drain_holes: np.ndarray = field(default_factory=lambda: np.zeros((0, 6)))
    role: str = "model"                          # model | cutter (subtracted from the other models)
    z: float = 0.0                               # height of the model's lowest point above the plate
    direct: bool = False                         # resin: printed straight on the plate, no supports or elevation
    material: str = ""                           # PolyJet: material assigned to this part ("" = the default)
    # regions of the part with their own shade (e.g. a denture: gingiva + each tooth):
    # [{"name": str, "faces": int array into mesh.faces, "shade": str}]
    regions: list = field(default_factory=list)
    filament: int = 1                            # FDM: filament number (1 = T0) for the whole model
    # parts of the model printed with their own filament (e.g. from a Bambu / Orca / Creality Print 3MF):
    # [{"name": str, "faces": int array into mesh.faces, "filament": int}]
    filament_parts: list = field(default_factory=list)
    fill_cavity: bool = False                    # resin: fill the model's own cavity (a hollow shell prints solid)
    locked: bool = False                         # position locked: dragging, layout and align leave it in place
    settings: dict = field(default_factory=dict)  # this model's own settings (supports, hollowing...) over the plate's
    # resin: areas automatic supports must not touch (e.g. a splint's biting surface): (N, 4) centre + radius,
    # in the mesh's own coordinates
    keepout: np.ndarray = field(default_factory=lambda: np.zeros((0, 4)))
    # resin: text labels on the model's surface, in the mesh's own coordinates:
    # [{"text": str, "point": [x, y, z], "normal": [x, y, z], "height": mm, "depth": mm, "engrave": bool, "width": mm}]
    labels: list = field(default_factory=list)
    uid: int = field(default_factory=lambda: next(_ids))

    @classmethod
    def from_mesh(cls, mesh: Mesh, name: str = "") -> "SceneObject":
        b = mesh.bounds
        centred = mesh.translated(-(b[0] + b[1]) / 2)
        obj = cls(centred, name or mesh.name)
        obj.__dict__["_design_box"] = (b[0].copy(), b[1].copy())   # the file's own box, for Assemble
        from .dental_shades import find
        mat = getattr(mesh, "material", "") or ""                # e.g. a shade read from a 3MF
        obj.material = find(mat).code if find(mat) else mat
        obj.regions = [dict(r, shade=find(r["shade"]).code if find(r["shade"]) else r["shade"])
                       for r in getattr(mesh, "regions", [])]
        parts = getattr(mesh, "filament_parts", None) or []
        if parts and sum(len(p["faces"]) for p in parts) == len(centred.faces):
            if len({p["filament"] for p in parts}) == 1:
                obj.filament = int(parts[0]["filament"])
            else:
                obj.filament_parts = [dict(p) for p in parts]
                obj.filament = int(parts[0]["filament"])
        return obj

    def config(self, cfg):
        """The plate's settings with this model's own ones on top (supports, hollowing, infill...)."""
        own = self.effective_settings(cfg)
        return cfg.copy().update(own) if own else cfg

    def lift(self, cfg) -> float:
        """How far this model is raised onto its supports: its own support height (a crown stands lower than a
        jaw model on the same plate) over the plate's raft - a part's own raft thickness only changes its raft,
        its feet stand on it. The slicer raises it by the same (sla.model_lift)."""
        from .sla import model_lift
        return model_lift(cfg, self.config(cfg))

    def effective_settings(self, cfg) -> dict:
        """This model's own settings, plus - when Supports > Model type is Automatic - the model type found
        from its file name and shape (its supports come with it). The model's own choices win."""
        own = dict(self.settings)
        if cfg.get("technology") == "sla":
            from . import dental_cad
            mt = own.get("sla_model_type", cfg.get("sla_model_type"))
            if mt == "auto":
                kind = dental_cad.model_type_of(self.name, self.mesh)
                if kind:
                    own = {"sla_model_type": kind, **{k: v for k, v in own.items() if k != "sla_model_type"}}
            elif mt == "plate" and not (own.get("sla_support_base") or cfg.get("sla_support_base")):
                # "As the support settings" keeps the user's own density and the rest of their
                # support choices; a die still gets its supports concentrated at the base so they
                # do not climb it and come off easily after printing. Only the base band is added.
                if dental_cad.model_type_of(self.name, self.mesh) == "die":
                    from .settings import MODEL_TYPE_PRESETS
                    base = MODEL_TYPE_PRESETS.get("die", {}).get("sla_support_base", 35.0)
                    own = {**own, "sla_support_base": base}
            # a front bridge leaning back as it stands now has supports of its own (settings.CROWN_LEAN_GRIP)
            typ = own.get("sla_model_type", mt)
            if typ == "cb" and self.role == "model":
                from . import front_lean
                if front_lean.wanted(cfg, self.name) and front_lean.leaning(self.mesh, self.matrix()):
                    own = {**own, "sla_model_type": typ, "sla_crown_leaning": True}
            # a jaw model: automatic supports only in its bottom few mm - a higher overhang is marked, not held
            # (supports climbing the model's walls were the lab's complaint)
            if "sla_support_zone" not in own and self.role == "model":
                typ = own.get("sla_model_type", mt)
                jaw = typ in ("model", "model_u") or (typ in ("auto", "plate") and
                                                      dental_cad.model_type_of(self.name, self.mesh) in ("model", "model_u"))
                if jaw and float(cfg.get("sla_jaw_zone", 0.0) or 0.0) > 0:
                    own = {**own, "sla_support_zone": float(cfg["sla_jaw_zone"])}
        return own

    def filaments_used(self) -> list[int]:
        if self.filament_parts and sum(len(p["faces"]) for p in self.filament_parts) == len(self.mesh.faces):
            return sorted({int(p["filament"]) for p in self.filament_parts})
        return [int(self.filament)]

    def print_meshes(self) -> list[tuple[Mesh, int]]:
        """World meshes to slice with their filament (0-based T number): one per filament part, else the whole model."""
        world = self.world_mesh()
        parts = self.filament_parts
        if parts and sum(len(p["faces"]) for p in parts) == len(world.faces) and len({p["filament"] for p in parts}) > 1:
            out = []
            for p in parts:
                f = world.faces[np.asarray(p["faces"], dtype=np.int64)]
                if len(f):
                    out.append((Mesh(world.vertices, f, f"{self.name} {p.get('name', '')}".strip()), int(p["filament"]) - 1))
            return out
        return [(world, max(0, int(self.filament) - 1))]

    def matrix(self) -> np.ndarray:
        """Rotation and scale only (no placement)."""
        m = np.eye(4)
        m[:3, :3] = euler_matrix(*self.rotation) @ self.base_rotation @ np.diag(self.scale * self.mirror)
        return m

    def plate_turn(self) -> float:
        """The part's turn about the vertical axis (radians): the direction, seen from above, of the first of
        its own axes that does not stand (nearly) upright. Turning the part about Z adds exactly that turn,
        so ``turn_free_matrix`` and ``plate_frame`` stay the same / turn along with it."""
        m = self.matrix()[:3, :3]
        for k in range(3):
            v = m[:2, k]
            if float(np.hypot(*v)) > 0.3 * max(float(np.linalg.norm(m[:, k])), 1e-9):
                return float(np.arctan2(v[1], v[0]))
        return 0.0

    def turn_free_matrix(self) -> np.ndarray:
        """``matrix()`` with the turn about Z taken out: the same for every turn of the part on the plate (its
        supports, kept in the part's own coordinates, do not depend on that turn)."""
        t = -self.plate_turn()
        rz = np.array([[np.cos(t), -np.sin(t), 0.0], [np.sin(t), np.cos(t), 0.0], [0.0, 0.0, 1.0]])
        return rz @ self.matrix()[:3, :3]

    def plate_frame(self) -> tuple:
        """(x, y) directions on the plate that turn with the part: where its "+X end" is (the raft & label tab)."""
        t = self.plate_turn()
        return (np.cos(t), np.sin(t)), (-np.sin(t), np.cos(t))

    def _linear_bounds(self) -> np.ndarray:
        """Bounds of the rotated/scaled mesh, cached until the rotation, the scale or the mesh change (a
        repair, cut, texture or undo puts a new mesh in place)."""
        lin = self.matrix()[:3, :3]
        key = lin.tobytes()
        cache = self.__dict__.get("_bounds_cache")
        if cache is None or cache[0] != key or cache[2] is not self.mesh or cache[3] is not self.mesh.vertices:
            v = self.mesh.vertices @ lin.T
            cache = (key, np.array([v.min(axis=0), v.max(axis=0)]), self.mesh, self.mesh.vertices)
            self.__dict__["_bounds_cache"] = cache
        return cache[1]

    def world_matrix(self) -> np.ndarray:
        """Full transform to bed coordinates: resting on z = 0 and centred at (x, y)."""
        m = self.matrix()
        b = self._linear_bounds()
        m[:3, 3] = [self.x - (b[0, 0] + b[1, 0]) / 2, self.y - (b[0, 1] + b[1, 1]) / 2, -b[0, 2] + self.z]
        return m

    def world_bounds(self) -> np.ndarray:
        b = self._linear_bounds()
        return b + self.world_matrix()[:3, 3]

    def world_size(self) -> np.ndarray:
        b = self._linear_bounds()
        return b[1] - b[0]

    def world_mesh(self) -> Mesh:
        """Mesh in bed coordinates (a new copy; prefer world_bounds/world_matrix for cheap queries)."""
        out = self.mesh.transform(self.world_matrix())
        out.name = self.name
        return out

    @property
    def volume(self) -> float:
        return self.mesh.volume() * abs(float(np.linalg.det(self.matrix()[:3, :3])))

    def lay_flat(self) -> None:
        current = self.mesh.transform(self.matrix())
        rot = current.lay_flat_rotation()
        self.base_rotation = euler_matrix(*self.rotation).T @ rot @ euler_matrix(*self.rotation) @ self.base_rotation

    def world_support_points(self, lift: float = 0.0) -> np.ndarray | None:
        """Stored support points in bed coordinates (optionally raised by ``lift``)."""
        if self.support_points is None:
            return None
        m = self.world_matrix()
        return self.support_points @ m[:3, :3].T + m[:3, 3] + [0, 0, lift]

    def set_world_support_points(self, points: np.ndarray | None, lift: float = 0.0) -> None:
        if points is None:
            self.support_points = None
            return
        m = self.world_matrix()
        inv = np.linalg.inv(m[:3, :3])
        self.support_points = (np.asarray(points, dtype=np.float64).reshape(-1, 3) - [0, 0, lift] - m[:3, 3]) @ inv.T

    def world_keepout(self, lift: float = 0.0) -> np.ndarray:
        """Support-free zones in bed coordinates: (N, 4) centre + radius (the radius scales with the model).
        Every label is one too, of its own size, so a support head never shows through engraved text."""
        zones = np.zeros((0, 4))
        if len(self.keepout):
            m = self.world_matrix()
            c = self.keepout[:, :3] @ m[:3, :3].T + m[:3, 3] + [0, 0, lift]
            k = abs(float(np.linalg.det(m[:3, :3]))) ** (1.0 / 3.0)
            zones = np.hstack([c, self.keepout[:, 3:4] * k])
        lz = self.label_zones(lift)
        return np.vstack([zones, lz]) if len(lz) else zones

    def label_zones(self, lift: float = 0.0) -> np.ndarray:
        """(N, 4) centre + radius around each label: supports keep out of it."""
        out = []
        for p, _n, lab in self.world_labels(lift):
            h = float(lab["height"])
            half = 0.5 * len(lab.get("text", "")) * 0.62 * h
            out.append([*p, max(h, half) + 1.5 + float(lab.get("depth", 0.0))])
        return np.array(out, dtype=float).reshape(-1, 4)

    def add_world_keepout(self, point, radius: float, lift: float = 0.0) -> None:
        m = self.world_matrix()
        inv = np.linalg.inv(m[:3, :3])
        c = (np.asarray(point, dtype=float) - [0, 0, lift] - m[:3, 3]) @ inv.T
        k = abs(float(np.linalg.det(m[:3, :3]))) ** (1.0 / 3.0) or 1.0
        self.keepout = np.vstack([self.keepout, np.r_[c, radius / k][None, :]])

    def add_world_label(self, text: str, point, normal, height: float, depth: float, engrave: bool,
                        width: float = 0.0, lift: float = 0.0) -> None:
        m = self.world_matrix()
        inv = np.linalg.inv(m[:3, :3])
        p = (np.asarray(point, dtype=float) - [0, 0, lift] - m[:3, 3]) @ inv.T
        n = np.asarray(normal, dtype=float) @ m[:3, :3]
        n /= np.linalg.norm(n) or 1.0
        self.labels.append({"text": str(text), "point": p.tolist(), "normal": n.tolist(), "height": float(height),
                            "depth": float(depth), "engrave": bool(engrave), "width": float(width)})

    def move_label(self, k: int, point, normal, lift: float = 0.0) -> None:
        """Put label ``k`` at a new spot on the surface (bed coordinates), facing out of it there."""
        m = self.world_matrix()
        inv = np.linalg.inv(m[:3, :3])
        p = (np.asarray(point, dtype=float) - [0, 0, lift] - m[:3, 3]) @ inv.T
        n = np.asarray(normal, dtype=float) @ m[:3, :3]
        n /= np.linalg.norm(n) or 1.0
        self.labels[k] = dict(self.labels[k], point=p.tolist(), normal=n.tolist())

    def world_labels(self, lift: float = 0.0) -> list[tuple[np.ndarray, np.ndarray, dict]]:
        """(point, outward normal, label) of each label in bed coordinates."""
        out = []
        if not self.labels:
            return out
        m = self.world_matrix()
        inv_t = np.linalg.inv(m[:3, :3])
        for lab in self.labels:
            p = np.asarray(lab["point"], dtype=float) @ m[:3, :3].T + m[:3, 3] + [0, 0, lift]
            n = np.asarray(lab["normal"], dtype=float) @ inv_t
            out.append((p, n / (np.linalg.norm(n) or 1.0), lab))
        return out

    def world_label_meshes(self, lift: float = 0.0, fit: bool = True,
                           look: bool = False) -> tuple[Mesh | None, Mesh | None]:
        """(embossed text, engraved text) in bed coordinates; the text keeps its size when the model turns."""
        from .mesh_tools import label_mesh
        raised, cut = [], []
        labels = self.world_labels(lift)
        tris = cent = None
        if labels and fit:
            tris = self.world_mesh().triangles + [0, 0, lift]
            cent = tris.mean(axis=1)
        for p, n, lab in labels:
            # only the part of the model around the label is needed to fit the text to its surface
            reach = 0.5 * len(lab.get("text", "")) * 0.7 * float(lab["height"]) + float(lab["height"]) + 2.0
            near = tris[np.linalg.norm(cent - p, axis=1) < reach] if fit else None
            try:
                mesh = label_mesh(lab["text"], p, n, lab["height"], lab["depth"], lab["engrave"], lab.get("width", 0.0),
                                  lab.get("angle", 0.0), bool(lab.get("mirror", False)), surface=near, flush=look)
            except ValueError:
                continue
            (cut if lab["engrave"] else raised).append(mesh)
        return (Mesh.merge(raised, "Labels") if raised else None, Mesh.merge(cut, "Labels") if cut else None)

    def world_drain_holes(self, lift: float = 0.0) -> np.ndarray:
        """Drain holes in bed coordinates as (N, 6) point + unit normal."""
        if len(self.drain_holes) == 0:
            return np.zeros((0, 6))
        m = self.world_matrix()
        pts = self.drain_holes[:, :3] @ m[:3, :3].T + m[:3, 3] + [0, 0, lift]
        n = self.drain_holes[:, 3:] @ np.linalg.inv(m[:3, :3])        # normals use the inverse transpose
        n /= np.linalg.norm(n, axis=1, keepdims=True)
        return np.hstack([pts, n])

    def add_world_drain_hole(self, point, normal, lift: float = 0.0) -> None:
        m = self.world_matrix()
        inv = np.linalg.inv(m[:3, :3])
        p = (np.asarray(point, dtype=float) - [0, 0, lift] - m[:3, 3]) @ inv.T
        n = np.asarray(normal, dtype=float) @ m[:3, :3]
        n /= np.linalg.norm(n) or 1.0
        self.drain_holes = np.vstack([self.drain_holes, np.concatenate([p, n])[None, :]])

    def state(self) -> tuple:
        """Snapshot of everything the user can change (for undo)."""
        sp = None if self.support_points is None else self.support_points.copy()
        return (self.x, self.y, self.rotation.copy(), self.scale.copy(), self.base_rotation.copy(), self.mirror.copy(), sp,
                self.drain_holes.copy(), self.role, self.z, self.direct, self.material,
                [dict(r) for r in self.regions], self.filament, [dict(p) for p in self.filament_parts],
                self.mesh,                    # repairs / cuts replace the mesh object: undo puts it back
                self.fill_cavity, self.locked, dict(self.settings), self.keepout.copy(),
                [dict(lab) for lab in self.labels])

    def restore(self, state: tuple) -> None:
        (self.x, self.y, rot, scale, base, mirror, sp, holes, self.role, self.z, self.direct, self.material,
         regions) = state[:13]
        if len(state) > 13:
            self.filament, parts = state[13], state[14]
            self.filament_parts = [dict(p) for p in parts]
        if len(state) > 15 and state[15] is not None:
            self.mesh = state[15]
        if len(state) > 17:
            self.fill_cavity, self.locked = bool(state[16]), bool(state[17])
        if len(state) > 18:
            self.settings = dict(state[18])
        if len(state) > 19:
            self.keepout = np.array(state[19], dtype=float).reshape(-1, 4)
        if len(state) > 20:
            self.labels = [dict(lab) for lab in state[20]]
        self.regions = [dict(r) for r in regions]
        self.drain_holes = holes.copy()
        self.rotation, self.scale, self.base_rotation, self.mirror = rot.copy(), scale.copy(), base.copy(), mirror.copy()
        self.support_points = None if sp is None else sp.copy()

    def apply_world_rotation(self, rot: np.ndarray) -> None:
        """Turn the object by ``rot`` (in bed coordinates), keeping its other settings. The whole turn is
        kept in ``rotation`` - the angles the Rotation fields show - so after the rings, the 90-degree buttons
        or Auto orient the fields say how the part stands, and typing an angle carries on from there."""
        total = rot @ euler_matrix(*self.rotation) @ self.base_rotation
        self.rotation = euler_angles(total)
        self.base_rotation = np.eye(3)

    def auto_orient(self, technology: str, support_angle: float = 45.0, weights=None, rotation=None) -> None:
        """Turn the part to its best orientation (``rotation``: worked out already, e.g. in the worker pool)."""
        if rotation is None:
            from .orient import best_rotation
            current = self.mesh.transform(self.matrix())
            rotation = best_rotation(current, technology, support_angle, weights=weights)
        self.apply_world_rotation(rotation)

    def duplicate(self) -> "SceneObject":
        sp = None if self.support_points is None else self.support_points.copy()
        return SceneObject(self.mesh, self.name, self.x, self.y, self.rotation.copy(), self.scale.copy(),
                           self.base_rotation.copy(), self.mirror.copy(), sp, self.drain_holes.copy(), self.role, self.z,
                           self.direct, self.material, [dict(r) for r in self.regions], self.filament,
                           [dict(p) for p in self.filament_parts], self.fill_cavity, False, dict(self.settings),
                           self.keepout.copy(), [dict(lab) for lab in self.labels])


def plate_rect(cfg) -> tuple[float, float, float, float]:
    """(x0, y0, x1, y1) of the usable build plate: the chosen plate, centred (plus offset) on the bed."""
    bx, by = float(cfg["bed_x"]), float(cfg["bed_y"])
    w = float(cfg.get("plate_width", 0) or 0) or bx
    d = float(cfg.get("plate_depth", 0) or 0) or by
    w, d = min(w, bx), min(d, by)
    cx = min(max(bx / 2 + float(cfg.get("plate_offset_x", 0) or 0), w / 2), bx - w / 2)
    cy = min(max(by / 2 + float(cfg.get("plate_offset_y", 0) or 0), d / 2), by - d / 2)
    return cx - w / 2, cy - d / 2, cx + w / 2, cy + d / 2


def plate_region(cfg):
    """The printable area as a shapely shape for round plates and ring trays (None for a rectangle)."""
    shape = cfg.get("bed_shape", "rect") if hasattr(cfg, "get") else "rect"
    if shape not in ("round", "ring"):
        return None
    from shapely.geometry import Point
    bx, by = float(cfg["bed_x"]), float(cfg["bed_y"])
    r = min(bx, by) / 2
    disk = Point(bx / 2, by / 2).buffer(r, quad_segs=64)
    inner = float(cfg.get("bed_inner_diameter", 0) or 0) / 2
    if shape == "ring" and 0 < inner < r:
        disk = disk.difference(Point(bx / 2, by / 2).buffer(inner, quad_segs=64))
    width = float(cfg.get("bed_dead_sector", 0) or 0)
    if 0 < width < 360:                     # a wedge where parts may not go (e.g. the J5 tray)
        import math
        from shapely.geometry import Polygon
        start = math.radians(float(cfg.get("bed_dead_sector_start", 0) or 0))
        steps = max(2, int(width / 3))
        pts = [(bx / 2, by / 2)] + [(bx / 2 + (r + 2) * 1.05 * math.cos(start + math.radians(width) * k / steps),
                                     by / 2 + (r + 2) * 1.05 * math.sin(start + math.radians(width) * k / steps))
                                    for k in range(steps + 1)]
        disk = disk.difference(Polygon(pts))
    return disk


def layers_outside(layers, cfg, tol: float = 0.05):
    """(x0, y0, x1, y1) round ``outside_shape``, or None."""
    over = outside_shape(layers, cfg, tol)
    return None if over is None else tuple(float(v) for v in over.bounds)


def outside_owners(over, objects) -> list:
    """The models whose print leaves the plate (``over``: ``outside_shape``): the ones nearest to its outline.
    A raft and supports stay close round their own model, so what is outside is nearer to it than to any other
    model - also when rafts are joined, and when parts at two sides of the plate go past it at once."""
    import shapely

    from .layout import footprint
    objects = [o for o in objects if o.role != "cutter"]
    if over is None or not objects:
        return []
    marks = shapely.points(shapely.get_coordinates(shapely.segmentize(over.boundary, 0.5)))
    away = np.array([shapely.distance(footprint(o), marks) for o in objects])
    of = np.bincount(np.argmin(away, axis=0), minlength=len(objects))
    # a few points of one model's piece can lie nearer to its neighbour
    return [o for o, n in zip(objects, of) if n > 0.05 * len(marks) / max(1, np.count_nonzero(of)) and n > 2] \
        or [objects[int(np.argmax(of))]]


def outside_shape(layers, cfg, tol: float = 0.05):
    """What of the sliced layers - models, supports and raft - leaves the plate, seen from above, or None.
    Only the models were checked before slicing: a raft or supports past the edge were cut off by the screen
    without a word (the lab, 20.12: teeth came out with a flat strip where they went past the plate)."""
    import shapely
    geoms = np.array([g for g in layers if g is not None and not g.is_empty], dtype=object)
    if len(geoms) == 0:
        return None
    x0, y0, x1, y1 = plate_rect(cfg)
    b = shapely.bounds(geoms)
    out = (b[:, 0] < x0 - tol) | (b[:, 1] < y0 - tol) | (b[:, 2] > x1 + tol) | (b[:, 3] > y1 + tol)
    region = plate_region(cfg)
    if region is not None:
        inside = region.buffer(tol)
        shapely.prepare(inside)
        out |= ~shapely.contains(inside, geoms)
        keep = inside
    else:
        keep = shapely.box(x0 - tol, y0 - tol, x1 + tol, y1 + tol)
    if not out.any():
        return None
    over = shapely.union_all([shapely.difference(g, keep) for g in geoms[out]])
    if over.is_empty or over.area < tol * tol:
        return None
    return over


def plate_area(cfg):
    """What layout works in: the plate rectangle, or the round/ring shape."""
    region = plate_region(cfg)
    return region if region is not None else plate_rect(cfg)


def arrange(objects: list[SceneObject], bed_x: float, bed_y: float, spacing: float = 6.0,
            rect: tuple | None = None) -> bool:
    """Shelf-pack object footprints around the plate centre. Returns False if they don't fit."""
    objects = [o for o in objects if o.role != "cutter"]   # cutters stay where the user put them
    if not objects:
        return True
    if rect is not None:
        ox, oy = rect[0], rect[1]
        bed_x, bed_y = rect[2] - rect[0], rect[3] - rect[1]
    else:
        ox = oy = 0.0
    sizes = [np.array(o.world_size(), dtype=float) for o in objects]
    # a "raft & label" raft's crescent tab sits past the part's own +x end (+y for a part lying along its
    # y): the same end the support build picks (sla_supports.tab_direction), turned with the part
    # (the box of the outline with the tab, which also wraps round the end's sides); tabs[i] = how far
    # that box's centre sits from the part's own
    tabs = [np.zeros(2) for _ in objects]
    for i, o in enumerate(objects):
        if o.__dict__.get("raft_tab"):
            from .layout import footprint, with_raft_tab
            body = footprint(o)
            grown = with_raft_tab(o, body)
            gb, bb = np.asarray(grown.bounds), np.asarray(body.bounds)
            sizes[i][:2] = np.maximum(sizes[i][:2], gb[2:] - gb[:2])
            tabs[i] = 2 * ((gb[:2] + gb[2:]) / 2 - (bb[:2] + bb[2:]) / 2)
    order = sorted(range(len(objects)), key=lambda i: -sizes[i][1])
    rows, row, row_w, row_h = [], [], 0.0, 0.0
    for i in order:
        w, h = sizes[i][0] + spacing, sizes[i][1] + spacing
        if row and row_w + w > bed_x:
            rows.append((row, row_w, row_h))
            row, row_w, row_h = [], 0.0, 0.0
        row.append((i, w))
        row_w += w
        row_h = max(row_h, h)
    rows.append((row, row_w, row_h))
    total_h = sum(r[2] for r in rows)
    y = bed_y / 2 + total_h / 2
    for row, row_w, row_h in rows:
        x = bed_x / 2 - row_w / 2
        for i, w in row:
            objects[i].x = ox + x + w / 2 - tabs[i][0] / 2
            objects[i].y = oy + y - row_h / 2 - tabs[i][1] / 2
            x += w
        y -= row_h
    return total_h <= bed_y and all(r[1] <= bed_x + spacing for r in rows)


def out_of_bounds(objects: list[SceneObject], bed_x: float, bed_y: float, max_z: float,
                  rect: tuple | None = None, region=None) -> list[SceneObject]:
    """Parts that leave the plate (rectangle, or the round / ring ``region``) or are too tall."""
    x0, y0, x1, y1 = rect if rect is not None else (0.0, 0.0, bed_x, bed_y)
    bad = []
    for o in objects:
        if o.role == "cutter":
            continue
        b = o.world_bounds()
        if b[0, 0] < x0 - 1e-6 or b[0, 1] < y0 - 1e-6 or b[1, 0] > x1 + 1e-6 or b[1, 1] > y1 + 1e-6 or b[1, 2] > max_z + 1e-6:
            bad.append(o)
        elif region is not None:
            from shapely.geometry import MultiPoint
            hull = MultiPoint(o.world_mesh().vertices[:, :2]).convex_hull
            if not region.buffer(1e-3).contains(hull):
                bad.append(o)
    return bad
