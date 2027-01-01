"""Dental CAD integration (3Shape, exocad, Medit): files arrive from the CAD and are prepared by indication.

How Phrozen DS Slicer works with 3Shape: the printer is a production target in 3Shape (Produce / Unite), the
designs are handed to the slicer, and the slicer orients and supports each part by its dental indication with
validated resin settings. UniSlicer does the same with what every CAD can do without a plug-in:

- a watched folder: 3Shape / exocad / Medit export (or "send to") into it, and every new model is imported;
- "Open with UniSlicer" / "Send to": files handed to UniSlicer while it is running join the open plate;
- the indication (model, die, crown/bridge, splint, surgical guide, denture...) is read from the file name and,
  when present, from the 3Shape order file (*.xml) next to it, and decides orientation, supports and whether
  the part sits flat on the plate.

Only the indication words are read from an order file; patient details are never read or stored."""
from __future__ import annotations

import os
import re

MODEL_EXTS = (".stl", ".3mf", ".obj", ".ply", ".amf")

# indication -> words that name it in file names and CAD order files (3Shape, exocad, Medit, common lab use)
INDICATIONS = (
    # gingiva mask (3Shape: "..._Tissue_17"), before denture: "gingiva mask" must not read as a denture's gingiva
    ("gingiva", ("tissue", "soft tissue", "gingiva mask", "gingivamask", "gingival mask", "gum mask", "gummask",
                 "gingiva shell", "modelgingiva", "model gingiva")),   # exocad's model builder: "...-modelgingiva"
    # denture, incl. 3Shape's names: a monoblock (base + teeth as one), FLD/FUD (full lower / upper denture),
    # PLD/PUD (partial), the base and the teeth of a split design
    ("denture", ("denture", "full denture", "partial denture", "gingiva", "denturebase", "denture base",
                 "dentureteeth", "monolithic", "monoblock", "fld", "fud", "pld", "pud", "fcd",
                 "full lower denture", "full upper denture")),
    ("guide", ("surgical guide", "surgicalguide", "implant guide", "drill guide", "guide")),
    ("splint", ("splint", "nightguard", "night guard", "occlusal", "bite", "bitesplint", "mouthguard",
                "retainer", "tray", "custom tray", "aligner")),
    ("crown", ("crown", "coping", "bridge", "pontic", "inlay", "onlay", "veneer", "provisional", "temporary",
               "temp", "anatomic", "telescope", "abutment", "framework")),
    # 3Shape's model builder names the removable die of a prepared tooth "..._Tooth_14"
    ("die", ("die", "ditched", "stump", "tooth")),
    ("model", ("model", "upperjaw", "lowerjaw", "upper jaw", "lower jaw", "maxilla", "mandible", "antagonist", "antag",
               "preparation", "raw", "scan", "arch", "study", "ortho", "base")),
)
LABEL = {"model": ("מודל", "Model"), "die": ("מודל גדם (Die)", "Die"), "gingiva": ("מסכת חניכיים", "Gingiva mask"), "crown": ("כתר / גשר", "Crown / bridge"),
         "splint": ("סד / שומר לילה", "Splint / night guard"), "guide": ("מדריך כירורגי", "Surgical guide"),
         "denture": ("תותבת", "Denture"), "unknown": ("לא זוהה", "Not recognised")}


_EXT = re.compile(r"\.[A-Za-z][A-Za-z0-9]{1,9}$")


def stem(name: str) -> str:
    """A file or part name without its extension - only a real one (".stl", ".3mf"): a part's name has none,
    and a lab name with a dot in it ("...-044-M-16.14-2-00-P158_Antag") lost everything after the dot, read
    as "...-M-16" - a crown on tooth 16, a jaw model turned over and supported as a crown."""
    base = os.path.basename(name or "")
    return _EXT.sub("", base)


def _words(text: str) -> str:
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)            # UpperJaw -> Upper Jaw
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()) + " "


def detect_indication(path: str, order_text: str = "") -> str:
    """The dental indication of a design file: from its name first, then the CAD order file."""
    for source in (stem(path), order_text):
        w = _words(source)
        squashed = w.replace(" ", "")
        for kind, keys in INDICATIONS:
            for k in keys:
                kw = " " + k + " "
                if kw in w or (len(k) > 5 and " " not in k and k in squashed):
                    return kind
        # a name that says "model" or "wax-up" anywhere (exocad "...-16-15-14-modelbase", a scan's
        # "digitalwaxupmodel"): a model - not read as a bridge by its tooth numbers below, which turned the
        # base over, opening up
        if _MODEL_WORD.search(w) or "model" in squashed:
            return "model"
        if "waxup" in squashed:     # exocad: "...-waxup_cad", "...-waxup_slm_cad" is the crown or bridge drawn from it
            return "crown" if _WAXUP_CAD.search(source.lower()) else "model"
    # a lab order name with a tooth range and a unit count and nothing else said ("...-044-P-14-24-8-A3-",
    # teeth 14 to 24, 8 units): the restoration itself - a crown or bridge, however long the bridge.
    # the unit field may carry a letter code for a provisional / temporary unit ("...-44-44-S1-A35-", an
    # "S1" temporary on tooth 44) as well as a plain count, so both read as the restoration.
    base = os.path.basename(path)
    if _TOOTH_RANGE.search(base) or _RESTORATION_TEETH.search(base):
        return "crown"
    return "unknown"


_FDI = r"(?:[1-4][1-8]|[5-8][1-5])"
_MODEL_WORD = re.compile(r" model[a-z]+ ")
_TOOTH_RANGE = re.compile(rf"-{_FDI}-{_FDI}-[A-Za-z]{{0,2}}\d{{1,2}}(?=[-_.]|$)")
# a lab order with its restoration code and the teeth written another way: single crowns listed apart
# ("...-044-P-12--P-24-P-27-", crowns on 12, 24 and 27) or a range with an empty field ("...-P-15-16--2-")
# teeth from - to with any separator before them ("..._11-23_2"); only with the shape's say (model_type_of)
_LOOSE_TEETH = re.compile(rf"(?:^|[-_ ]){_FDI}-{_FDI}(?=[-_. ]|$)")
_RESTORATION_TEETH = re.compile(rf"-[PM]-{_FDI}(?=[-_.]|$)")
_WAXUP_CAD = re.compile(r"wax-?up_(?:[a-z0-9]+_)*cad(?![a-z])")
# names written another way, always with the shape's say (_points_to_crown): the lab's code of a printed or pressed
# restoration ("...-12-P", "...-044-P--46-1-00-_1", "...-E14-1-A3-"), or one tooth number and nothing else
# ("..._41_1"). The day some names begin with ("2026-12-22_-...") is no tooth
_RESTORATION_CODE = re.compile(rf"[-_ ][PE](?=[-_ ]|$|{_FDI}(?!\d))")
_ONE_TOOTH = re.compile(rf"(?:^|[-_ ]){_FDI}(?=[-_. ]|$)")
_DATE = re.compile(r"(?<!\d)20\d\d-\d\d-\d\d(?!\d)")
CROWN_SOLID = 0.8           # a part with the lab's code is a die only when more solid than this (crowns of 28.12 up to
#                             0.78, dies 0.84-0.88)


def order_text_for(path: str) -> str:
    """Indication-related text of the 3Shape / exocad order file that belongs to this design (patient data
    left out): the only order file in the design's folder (a case folder), or, in a folder that collects
    several cases, the one named like the design - its name starts the design's name, or it carries the
    design's case code - so one case's order (say, a crown) is not lent to another case's model."""
    folder = os.path.dirname(os.path.abspath(path))
    try:
        names = sorted(n for n in os.listdir(folder) if n.lower().endswith((".xml", ".dentalproject", ".constructioninfo")))
    except OSError:
        return ""
    stem_ = stem(path).lower()
    case = re.split(r"[_\-\s.]", stem_)[0]

    def belongs(n: str) -> bool:
        order = stem(n).lower()
        if len(names) == 1:
            return True                          # a case folder with its one order file (as 3Shape exports)
        return bool(order) and (stem_.startswith(order) or (len(case) >= 4 and case in order))
    keep = []
    for n in [n for n in names if belongs(n)][:5]:
        try:
            with open(os.path.join(folder, n), "r", encoding="utf-8", errors="ignore") as fh:
                raw = fh.read(400_000)
        except OSError:
            continue
        # only element/attribute values that describe the work, never names, dates or IDs
        for m in re.finditer(r"<(\w*(?:Type|Indication|Material|Class|Restoration|Product|Item)\w*)[^>]*>([^<]{1,80})</",
                             raw, re.I):
            keep.append(m.group(2))
        for m in re.finditer(r'(?:type|indication|material|class|restorationtype)="([^"]{1,80})"', raw, re.I):
            keep.append(m.group(1))
    return " ".join(keep)


def is_model_file(path: str) -> bool:
    return path.lower().endswith(MODEL_EXTS) and not os.path.basename(path).startswith(("~", "."))


class FolderTracker:
    """Which model files in a folder are new and finished being written (same size on two looks)."""

    def __init__(self, seen=None):
        self.seen = set(seen or [])
        self._sizes: dict[str, int] = {}

    def poll(self, folder: str) -> list[str]:
        ready = []
        try:
            entries = [os.path.join(folder, n) for n in os.listdir(folder)]
        except OSError:
            return []
        for p in sorted(entries):
            if not os.path.isfile(p) or not is_model_file(p):
                continue
            key = f"{p}|{os.path.getmtime(p):.0f}"
            if key in self.seen:
                continue
            size = os.path.getsize(p)
            if size > 0 and self._sizes.get(p) == size:
                ready.append(p)
                self.seen.add(key)
                self._sizes.pop(p, None)
            else:
                self._sizes[p] = size
        return ready

    def mark_existing(self, folder: str) -> None:
        """Files already there when watching starts are not imported (only new arrivals are)."""
        try:
            for n in os.listdir(folder):
                p = os.path.join(folder, n)
                if os.path.isfile(p) and is_model_file(p):
                    self.seen.add(f"{p}|{os.path.getmtime(p):.0f}")
        except OSError:
            pass


def indication_from_shape(mesh) -> str:
    """When the file name says nothing (e.g. a lab code like FYQ-SOD260046892-044-P-16-16-1-00): guess from
    the shape. Longer than 40 mm: a model (arch / antagonist); a single tooth that is solid through most of
    its height: a die; anything else tooth-sized: a crown or bridge (thin walls over a hollow fitting
    surface)."""
    import numpy as np
    lo, hi = mesh.bounds
    size = np.sort(hi - lo)[::-1]
    if size[0] > 40.0:
        return "model"
    if size[0] < 20.0 and _solid_fraction(mesh) > 0.6:
        return "die"
    return "crown"


def _shape_kind(mesh) -> str:
    return _memo(mesh, "_kind", lambda: indication_from_shape(mesh))


def _points_to_crown(name: str, mesh) -> bool:
    """A name that does not say it outright but points to a crown or bridge, and a shape that agrees (Benny 28.12: a
    crown named "...-12-P" stood on 4 of the plate's thin supports instead of 6 strong ones)."""
    if mesh is None:
        return False
    base = _DATE.sub("", stem(name))
    size = float((mesh.bounds[1] - mesh.bounds[0]).max())
    if _RESTORATION_CODE.search(base):
        kind = _shape_kind(mesh)
        return kind == "crown" or (kind == "die" and _memo(mesh, "_solid", lambda: _solid_fraction(mesh)) <= CROWN_SOLID)
    if _LOOSE_TEETH.search(base) or (size < 20.0 and _ONE_TOOTH.search(base)):
        return _shape_kind(mesh) == "crown"
    return False


def _solid_fraction(mesh) -> float:
    """Median share of the height that is solid along vertical rays through the middle of the part, taken
    along the part's tallest axis (a crown is ~0.1-0.3: thin walls over its cavity; a die ~0.8)."""
    import numpy as np
    from .mesh import Mesh
    from .sla_supports import _Caster
    lo, hi = mesh.bounds
    axis = int(np.argmax(hi - lo)) if (hi - lo)[2] < 0.5 * float(np.max(hi - lo)) else 2
    perm = [(axis + 1) % 3, (axis + 2) % 3, axis]
    m = Mesh(np.asarray(mesh.vertices)[:, perm], mesh.faces)
    lo, hi = m.bounds
    height = float(hi[2] - lo[2]) or 1.0
    caster = _Caster(m)
    ratios = []
    for x in np.linspace(lo[0], hi[0], 12)[2:-2]:
        for y in np.linspace(lo[1], hi[1], 12)[2:-2]:
            z, _ = caster.hits(x, y)
            if len(z) >= 2 and len(z) % 2 == 0:
                ratios.append(float(np.sum(z[1::2] - z[0::2])) / height)
    return float(np.median(ratios)) if ratios else 0.0


def case_code(name: str) -> str:
    """The short case code a lab writes on a part, from the file name: the last five digits of the SOD order
    number and the case's letter-and-three-digits code - "DAA-SOD260046614-044-P-25-27-3-00-R003_2" ->
    "46614-R003", "SMG-SOD260045198-N183-E-16-16-1-A35_Antag" -> "45198-N183"; with no such code, the five
    digits alone ("DSY-SOD260046671-044-P-46-46-1-A35" -> "46671"). "" when there is no SOD number."""
    base = os.path.basename(name or "")
    m = re.search(r"SOD\d*?(\d{5})(?=[^0-9]|$)", base, re.IGNORECASE)
    if not m:
        return ""
    codes = [t for t in re.split(r"[-_. ]+", base[m.end():]) if re.fullmatch(r"[A-Za-z]\d{3}", t)]
    return m.group(1) + ("-" + codes[-1].upper() if codes else "")


def _memo(mesh, name: str, compute):
    """A result about a mesh, kept on the mesh itself so it goes when the mesh goes (a global table of them
    kept every mesh ever loaded alive: hundreds of MB after a day's plates)."""
    hit = mesh.__dict__.get(name)
    if hit is not None and hit[0] is mesh.vertices:
        return hit[1]
    value = compute()
    mesh.__dict__[name] = (mesh.vertices, value)
    return value


OPENING_ERRORS: list = []      # the last few failures of opening_direction (shown by the tests)


def opening_direction(mesh):
    """Which way the opening (fitting surface) of a crown or bridge faces, as a unit axis (+-X, +-Y, +-Z),
    or None when there is no clear hollow. Designs come from the CAD along their insertion axis, so the
    answer is the axis the cavity runs along:

    - cross-sections across that axis are rings: the part's outline with the cavity as a hole in it; across
      the other two axes they are not;
    - along it the hole is widest at the opening and narrows to the inside of the biting surface, so the
      side where it is wider is the opening;
    - when that is not clear (a shallow cavity, a hole in one or two cuts only), rays from deep inside the
      hollow say which way they get out. Cached per mesh."""
    def compute():
        try:
            d = _opening_direction(mesh.decimated(6000))
            if d is None and full_arch(mesh):
                d = _arch_opening(mesh)
            return d
        except Exception as exc:                 # no answer: the part is left as it is
            OPENING_ERRORS[:] = (OPENING_ERRORS + [repr(exc)])[-5:]
            return None
    d = _memo(mesh, "_opening", compute)
    return None if d is None else d.copy()


def flat_side(mesh):
    """The outward direction of a gingiva mask's flat side - its largest flat face, the cut it was made with
    (a fifth or more of its surface; the side cuts are much smaller) - or None when it has none that big."""
    def compute():
        import numpy as np
        from .orient import _flat_face_normals
        m = mesh.decimated(20000)
        n, a = m.face_normals(), m.face_areas()
        c = m.vertices[m.faces].mean(axis=1)
        total = float(a.sum()) or 1.0
        best, share = None, 0.0
        for d in _flat_face_normals(m, 6):
            on = (n @ d) > 0.996
            if not on.any():
                continue
            # one plane, not every face that happens to face that way: faces at several heights (steps of a
            # small mask's side) summed up beat its real cut. The 0.5 mm band holding the most area counts
            off, w = c[on] @ d, a[on]
            order = np.argsort(off)
            off, w = off[order], np.cumsum(w[order])
            end = np.searchsorted(off, off + 0.5, side="right") - 1
            band = w[end] - np.concatenate([[0.0], w[:-1]])
            sh = float(band.max()) / total
            if sh < 0.12:
                continue
            # the CAD exports the model standing upright, so the side of the mask that sits on it lies flat
            # (down, or up once turned); a cut of the same size on the mask's flank (a small segment,
            # "...-44-modelgingiva") is its edge. Of two about equal, the one already up: nothing to turn
            dz = float(d[2]) / (float(np.linalg.norm(d)) or 1.0)
            score = sh * (1.0 + abs(dz))
            if best is None or score > share * 1.02 or (score > share * 0.98 and dz > float(best[2]) / (float(np.linalg.norm(best)) or 1.0)):
                best, share = d, max(score, share)
        return None if best is None else best / np.linalg.norm(best)
    d = _memo(mesh, "_flat_side", compute)
    return None if d is None else d.copy()


def opening_directions(meshes) -> list:
    """opening_direction for several parts at once, on several threads (the cuts run in compiled code)."""
    meshes = list(meshes)
    if len(meshes) < 2:
        return [opening_direction(m) for m in meshes]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(4, len(meshes), os.cpu_count() or 1)) as ex:
        return list(ex.map(opening_direction, meshes))


def _arch_frame(mesh):
    """(centre, normal) of an arch: the normal is the axis the part is thinnest along (the arch lies across
    it). Not snapped to X / Y / Z - a full-arch design can come tilted from the CAD."""
    import numpy as np
    v = np.asarray(mesh.vertices, dtype=float)
    c = v.mean(axis=0)
    w, vec = np.linalg.eigh(np.cov((v - c).T))
    return c, vec[:, 0] / (np.linalg.norm(vec[:, 0]) or 1.0)


def full_arch(mesh) -> bool:
    """A full-arch restoration (an implant-supported bridge round the whole jaw, "...-P-27-17-14-"): a big
    U-shaped part - seen along its thinnest axis its outline fills well under two thirds of its own convex
    hull, and it spans more than 40 mm. Cached per mesh."""
    def compute():
        import numpy as np
        from .mesh import rotation_between
        from .layout import _raster_outline
        try:
            _c, n = _arch_frame(mesh)
            M = np.eye(4)
            M[:3, :3] = rotation_between(n, np.array([0.0, 0.0, 1.0]))
            t = mesh.decimated(20000).transform(M)
            size = t.bounds[1] - t.bounds[0]
            if max(size[0], size[1]) < 40.0:
                return False
            outline = _raster_outline(t)
            return bool(outline.area < 0.62 * outline.convex_hull.area)
        except Exception:
            return False
    return _memo(mesh, "_full_arch", compute)


def implant_arch(mesh) -> bool:
    """A full-arch implant bridge: a full arch with no crown-like hollow to fit over (its fitting side is a
    ridge with screw / abutment holes). An ordinary long bridge has its crowns' hollows and is not one.
    These print straight, teeth on the plate - tilted, the screw holes seal in the print. Cached per mesh."""
    def compute():
        try:
            return bool(full_arch(mesh) and _opening_direction(mesh.decimated(6000)) is None
                        and _arch_opening(mesh) is not None)
        except Exception:
            return False
    return _memo(mesh, "_implant_arch", compute)


SCREW_HOLE_MAX_AREA = 22.0     # mm2: a screw channel / Ti-base seat deep in the part (~5 mm across at most)
SCREW_HOLE_MAX_SHARE = 0.2     # of the cut's outline: a crown's own hollow takes far more


def screw_retained(mesh, opening=None) -> bool:
    """An implant (screw-retained / Ti-base) crown or bridge: deep inside, away from the opening's edge
    where the seat flares, its holes are small round screw channels in a solid body - not a crown's wide
    hollow shaped like the prepared tooth. These print straight, teeth on the plate (tilted, the channels
    seal in the print). ``opening``: the fitting side's direction (found when not given). Cached per mesh."""
    def compute():
        import numpy as np
        from shapely.geometry import Polygon
        from .mesh import rotation_between
        from .slicing import slice_mesh
        try:
            d = opening if opening is not None else opening_direction(mesh)
            if d is None:
                return False
            M = np.eye(4)
            M[:3, :3] = rotation_between(np.asarray(d, dtype=float), np.array([0.0, 0.0, 1.0]))
            t = mesh.decimated(40000).transform(M)
            lo, hi = float(t.bounds[0][2]), float(t.bounds[1][2])
            fracs = (0.6, 0.5, 0.4)                       # the opening at the top: these are deep inside
            rows = 0
            for g in slice_mesh(t, [lo + (hi - lo) * f for f in fracs]):
                polys = [p for p in getattr(g, "geoms", [g]) if p.geom_type == "Polygon" and not p.is_empty]
                holes = [h for h in (Polygon(i) for p in polys for i in p.interiors) if h.area > 1.0]
                if not holes:
                    continue
                filled = sum(Polygon(p.exterior).area for p in polys)
                if max(h.area for h in holes) > SCREW_HOLE_MAX_AREA or \
                        sum(h.area for h in holes) > SCREW_HOLE_MAX_SHARE * max(filled, 1e-9):
                    return False                          # a crown's hollow somewhere: not screw-retained
                rows += 1
            return rows >= 2
        except Exception:
            return False
    return _memo(mesh, "_screw_retained", compute)


def _arch_opening(mesh):
    """The fitting side of a full-arch bridge (where its abutment / screw holes open), as a unit vector, or
    None. It has no single hollow for the crown test: the side is told by its teeth - cuts across the arch
    near the biting end fall apart into many cusps and incisal edges, near the fitting side they do not."""
    import numpy as np
    from .mesh import rotation_between
    from .slicing import slice_mesh
    _c, n = _arch_frame(mesh)
    M = np.eye(4)
    M[:3, :3] = rotation_between(n, np.array([0.0, 0.0, 1.0]))
    t = mesh.decimated(60000).transform(M)
    lo, hi = float(t.bounds[0][2]), float(t.bounds[1][2])
    k = 24
    zs = lo + (hi - lo) * (np.arange(k) + 0.5) / k
    pieces = []
    for g in slice_mesh(t, zs):
        pieces.append(sum(1 for p in getattr(g, "geoms", [g]) if p.geom_type == "Polygon" and not p.is_empty))
    pieces = np.asarray(pieces, dtype=float)
    end = max(3, k // 6)
    low, high = float(pieces[:end].max(initial=0)), float(pieces[-end:].max(initial=0))
    if max(low, high) < 5 or abs(high - low) < 3:
        return None                                  # no clear biting end
    return -n if high > low else n                   # the teeth at one end: it fits from the other


def _hole_profile(mesh, axis: int, n: int = 20):
    """For each of ``n`` cross-sections across ``axis`` (low end first): the share of the outline that is hole,
    and the hole's area (mm2)."""
    import numpy as np
    from shapely.geometry import Polygon
    from .mesh import Mesh
    from .slicing import slice_mesh
    perm = [(axis + 1) % 3, (axis + 2) % 3, axis]               # that axis becomes the height
    v = np.asarray(mesh.vertices)[:, perm]
    m = Mesh(v, mesh.faces)
    lo, hi = float(v[:, 2].min()), float(v[:, 2].max())
    zs = lo + (hi - lo) * (np.arange(n) + 0.5) / n
    vz = np.unique(np.round(v[:, 2], 6))
    near = np.abs(vz[np.clip(np.searchsorted(vz, zs), 0, len(vz) - 1)] - zs) < 1e-4
    zs[near] += 3e-4 * (hi - lo) + 1e-3                         # not exactly through a row of vertices
    share, area = np.zeros(n), np.zeros(n)
    for i, g in enumerate(slice_mesh(m, zs)):
        try:
            polys = [p for p in getattr(g, "geoms", [g]) if p.geom_type == "Polygon" and not p.is_empty]
            filled = sum(Polygon(p.exterior).area for p in polys)
            if filled > 0:
                area[i] = max(0.0, filled - sum(p.area for p in polys))
                share[i] = area[i] / filled
        except Exception:                                        # an odd cut: leave it out
            continue
    return share, area


OUT_SURE = 0.35      # of the ways out of the hollow: by this much more on one side and
OUT_NONE = 0.12      # no more than this on the other, it opens there


def _opening_direction(mesh):
    import numpy as np
    # CAD designs mostly stand along Z: holes in the cuts across Z settle it (a crown lying on its side cut
    # across Z gives open C shapes, no hole); only otherwise are X and Y cut too
    z = _hole_profile(mesh, 2)
    if float(z[0].sum()) >= 1.0 and np.count_nonzero(z[0] > 0.03) >= 3:
        axis, (prof, area) = 2, z
    else:
        profiles = [_hole_profile(mesh, 0), _hole_profile(mesh, 1), z]
        totals = [float(p[0].sum()) for p in profiles]
        axis = int(np.argmax(totals))
        prof, area = profiles[axis]
        if totals[axis] < 0.5:
            return None                                          # no hollow: a solid part, a die
    run = np.nonzero(prof > 0.03)[0]
    if len(run) == 0:
        return None
    sign = 0.0
    if len(run) >= 3:
        # the hole is widest at the opening and narrows toward the biting side: measured both as its share of
        # the outline and as its own area (the share also grows where the outside rounds off, the area also
        # where a bridge's units join) - when the two agree, that settles it
        x = (run - run.mean()) / max(1.0, float(run.max() - run.min()))
        slopes = [float(np.polyfit(x, v[run] / max(float(v[run].max()), 1e-9), 1)[0]) for v in (prof, area)]
        if all(abs(k) > 0.1 for k in slopes) and slopes[0] * slopes[1] > 0:
            sign = 1.0 if slopes[0] > 0 else -1.0               # wider toward the high end: it opens there
            # not so where the margins are wavy or the units of a bridge stand at different heights: the cuts near the
            # opening are open there (no hole), and 5 bridges of the lab stood with the opening on the plate (1.1.2027).
            # Which way is out of the hollow says it then, when it says so sharply (there 0.5 against 0.05; an implant
            # bridge, open at both ends by its screw channels, 0.4 against 0.2: left as it was). 467 files looked at
            up, down = _escape_votes(mesh, axis, samples=200)
            if (down - up) * sign > OUT_SURE and min(up, down) < OUT_NONE:
                sign = -sign
    if sign == 0.0:
        up, down = _escape_votes(mesh, axis)
        if max(up, down) < 0.15 or abs(up - down) < 0.15:
            return None
        sign = 1.0 if up > down else -1.0
    d = np.zeros(3)
    d[axis] = sign
    return d


def _escape_votes(mesh, axis: int, voxel: float = 0.3, samples: int = 700, reach: float = 14.0):
    """Shares of the ways out of the hollow that point along +axis and -axis: from spots deep inside the part
    (blocked in most directions), which open directions are left (rays against a voxel copy of the surface)."""
    import math
    import numpy as np
    from .orient import _directions
    t = mesh.triangles
    v = np.asarray(mesh.vertices)
    pts = np.vstack([v, t.mean(axis=1), (t[:, 0] + t[:, 1]) / 2, (t[:, 1] + t[:, 2]) / 2, (t[:, 2] + t[:, 0]) / 2])
    lo = pts.min(axis=0) - 2 * voxel
    idx = np.floor((pts - lo) / voxel).astype(np.int64)
    shape = idx.max(axis=0) + 3
    g = np.zeros(shape, dtype=bool)
    g[idx[:, 0], idx[:, 1], idx[:, 2]] = True
    grid = g.copy()
    for ax in range(3):                                          # close the gaps between the samples
        for s in (1, -1):
            grid |= np.roll(g, s, axis=ax)
    n, a, c = mesh.face_normals(), mesh.face_areas(), t.mean(axis=1)
    rng = np.random.default_rng(0)
    pick = rng.choice(len(a), min(samples, len(a)), replace=False, p=a / a.sum())
    dirs = _directions(200)
    steps = np.arange(1.2, reach, voxel * 0.8)
    e_axis = np.eye(3)[axis]
    cone = math.cos(math.radians(45))
    up = down = 0.0
    count = 0
    for f in pick:
        hemi = dirs[dirs @ n[f] > 0.05]
        q = np.floor((c[f][None, None, :] + hemi[:, None, :] * steps[None, :, None] - lo) / voxel).astype(np.int64)
        inside = np.all((q >= 0) & (q < shape), axis=2)
        q = np.clip(q, 0, shape - 1)
        blocked = (grid[q[..., 0], q[..., 1], q[..., 2]] & inside).any(axis=1)
        if blocked.mean() <= 0.6 or blocked.all():
            continue
        out = hemi[~blocked] @ e_axis
        up += float((out > cone).mean())
        down += float((out < -cone).mean())
        count += 1
    if count < 0.05 * len(pick):
        return 0.0, 0.0
    return up / count, down / count


def model_type_of(name: str, mesh) -> str:
    """Supports > Model type for a part: crown / bridge, guide, model or horseshoe model, splint, denture -
    from its file name (3Shape / exocad words, a lab code's tooth range); "" when the name says nothing, so
    any other part keeps the support settings as they are."""
    from .settings import KIND_MODEL_TYPE
    kind = detect_indication(name or "")       # the name only: a part that says nothing keeps the plate's supports
    if kind == "unknown" and _points_to_crown(name or "", mesh):
        # teeth written with underscores ("SOD260052354_11-23_2", teeth 11 to 23): the name points to a
        # restoration but a date or number ("_12-11") could read the same, so the shape decides - tooth-sized
        # with thin walls over a hollow fitting side
        kind = "crown"
    t = KIND_MODEL_TYPE.get(kind, "")
    if t == "model" and kind == "model" and mesh is not None and _horseshoe(mesh):
        return "model_u"
    return t


def _horseshoe(mesh) -> bool:
    """A U-shaped arch with no palate or base plate between its ends: its outline seen from above fills
    well under two thirds of its own convex hull (cached per mesh)."""
    def compute():
        try:
            from .layout import _raster_outline
            outline = _raster_outline(mesh)
            return bool(outline.area < 0.62 * outline.convex_hull.area)
        except Exception:
            return False
    return _memo(mesh, "_horseshoe", compute)


def kind_of(name: str, mesh) -> str:
    """Indication of a part: from its name, else from its shape (cached per mesh)."""
    kind = detect_indication(name or "")
    if kind != "unknown":
        return kind
    return "crown" if _points_to_crown(name or "", mesh) else _shape_kind(mesh)
