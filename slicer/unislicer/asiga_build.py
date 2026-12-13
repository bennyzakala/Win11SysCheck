"""Asiga print jobs ("builds") written here and sent straight to an Asiga printer - no Composer.

What an Asiga printer takes (read from a lab's Composer 2.1.7 build for an Asiga Ultra, and from the network
capture of Composer sending it):

- a ZIP: ``slice001.png ...`` - one 8-bit grey picture per layer at the projector's resolution, drawn turned
  over both ways (Composer's ``[Projector] Flip X/Y``) with the material's XY scale (shrinkage) already in it -
  then ``Material.ini`` (the material file as Asiga signs it, checksum included: passed on unchanged),
  ``BuildInfo.json``, ``Preview.png``, ``Sprite.png`` and ``Build.ini`` (per height range: layer height and
  count, light intensity, exposure, heater, separation / approach mechanics, waits);
- sent with an ordinary HTTP upload, ``POST http://<printer>:42512/upload`` (multipart field ``file``); the
  printer answers ``Received "<name>.zip" ...`` and the build waits in its queue (started on the printer).

The mechanics and most of Build.ini are the printer's own defaults that Composer writes, not the material's:
they come from a TEMPLATE - a real Composer build of that printer model and material (``Build.ini`` +
``Material.ini``), bundled or imported from a build downloaded from the printer's web page. Only the height
ranges and their layer counts change; at a layer height other than the template's, the exposure follows the
material's curing curve the way Composer computes it: the energy for (layer + Offset) from the Z table, over
the light intensity and the build tray's transmittance - 15 mJ/cm2 / 7 mW/cm2 / 0.92 = 2.329 s for 0.05 mm
DentaFORM Beige on the Ultra, as in Composer's file."""
from __future__ import annotations

import configparser
import datetime as _dt
import getpass
import hashlib
import io
import json
import math
import os
import re
import socket
import zipfile

TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "profiles", "asiga")
PORT = 42512


# ---------------------------------------------------------------- material file

def _num(text, default=None):
    m = re.match(r"\s*([-+]?\d+(?:\.\d+)?)", str(text if text is not None else ""))
    return float(m.group(1)) if m else default


def _sections(text: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """The file's sections in order, each with its (key, value) lines - repeated keys (Z=) kept."""
    out: list = [("", [])]
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            out.append((line[1:-1], []))
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            out[-1][1].append((k.strip(), v.split(";", 1)[0].strip()))
    return out


def _class_list(v: str) -> list[str]:
    """``["Max 2", Ultra, MAX]`` -> its names (Asiga writes some unquoted)."""
    return [x.strip().strip('"').strip() for x in v.strip().strip("[]").split(",") if x.strip()]


# the light the lab's printers report, used where a material file leaves the light to the printer (no Light
# Intensity for its class: DentaMODEL on the MAX 2). Read from Composer's own summaries on the real printer:
# prodentix2 prints DentaMODEL at 11.82 mW/cm2, prodentix1 at 8.92 (see energy() for the curve).
PRINTER_LIGHT = {"Max 2": 11.82, "Ultra": 8.92}
# worked out from the material file and found equal to Composer's own Build Summary on the lab's printer, value
# for value in all three modes (3Delta Gingiva Mask: on prodentix2
# 2026-12-07): not "calculated" any more
VERIFIED = {"Max 2": {"Asiga DentaMODEL", "Voxelprint Ceramic A1-LT_003", "3Delta Gingiva Mask",
                      "BJM Uni-P Crown_003"},     # with its build ZIP: the parts at grey 213 (support_exposure)
            "Ultra": {"Asiga DentaMODEL", "Voxelprint Ceramic A1-LT_003"}}


def material_values(text: str, printer_class: str) -> dict:
    """The material's values for one printer class (e.g. "Ultra"): the plain sections, then every
    ``[:/<group>/...]`` section whose group lists the class (later ones override earlier ones, as Composer
    reads them). Returns {"name", "Curing": {...}, "Delays": {...}, "General": {...}, "table": [(mm, mJ)]}."""
    secs = _sections(text)
    groups = set()
    for name, items in secs:
        m = re.match(r":/([^/]+)/General$", name)
        if m:
            for k, v in items:
                if k == "Printer Classes" and printer_class in _class_list(v):
                    groups.add(m.group(1))
    out: dict = {"General": {}, "Curing": {}, "Delays": {}, "Mechanics": {}, "table": []}
    table_from = None
    for name, items in secs:
        m = re.match(r":/([^/]+)/(\w+)$", name)
        if m:
            if m.group(1) not in groups:
                continue
            kind = m.group(2)
        else:
            kind = name
        if kind not in out:
            continue
        rows = [(k, v) for k, v in items if k == "Z"]
        if rows and kind == "Curing":
            table_from = rows                     # the last matching curve wins
        for k, v in items:
            if k != "Z":
                out[kind][k] = v
    curves: dict = {}
    for _k, v in table_from or []:
        parts = [_num(p) for p in v.strip("[]").split(",")]
        if len(parts) >= 2 and parts[0] is not None and parts[1]:
            level = round(parts[2], 2) if len(parts) > 2 and parts[2] is not None else None
            curves.setdefault(level, []).append((parts[1], parts[0]))
    for rows in curves.values():
        rows.sort()
    out["curves"] = curves
    li = _num(out["Curing"].get("Light Intensity"))
    out["light_from_printer"] = False
    if li is None and printer_class in PRINTER_LIGHT and curves:
        li = PRINTER_LIGHT[printer_class]                 # the printer's own light, its nearest curve
        out["Curing"]["Light Intensity"] = repr(li)
        out["light_from_printer"] = True
        level = min((k for k in curves if k is not None), key=lambda k: abs(k - li), default=None)
        out["table"] = curves[level] if level is not None else next(iter(curves.values()))
    elif len(curves) == 1:
        out["table"] = next(iter(curves.values()))
    elif curves and li is not None:                # the curve measured at the light the material prints with
        level = min((k for k in curves if k is not None), key=lambda k: abs(k - li), default=None)
        if level is not None and abs(level - li) <= 0.15:
            out["table"] = curves[level]
    out["name"] = out["General"].get("Name", "").strip('"')
    return out


def computable(mat: dict) -> str:
    """'' when the build can be worked out from the material file the way it was checked against Composer
    (one curing curve, or curves at several lights; a light in the file or reported by the printer; no exposure
    multiplier) - else why not."""
    c = mat["Curing"]
    if _num(c.get("Light Intensity")) is None:
        return "no light intensity in the file (Composer chooses it)"
    if any(k.lower().startswith("multiplier") for k in c):
        return "an exposure multiplier"
    if not mat["table"] and len([k for k in mat.get("curves") or {} if k is not None]) < 2:
        return "no curing curve at its light intensity"
    return ""


def energy(mat: dict, depth: float, intensity: float | None = None) -> float:
    """mJ/cm2 to cure ``depth`` mm, along the material's curve: linear between its rows and, past either end,
    on along the end segment's line - as Composer does: VoxelPrint Ceramic A1-LT's 0.67 mm burn-in on its curve
    ending at 0.4 mm (0.29 -> 11.2, 0.40 -> 18.4) is 36.073 mJ/cm2, Composer's 36.073 s at 1 mW/cm2 on the MAX 2."""
    levels = sorted(k for k in (mat.get("curves") or {}) if k is not None)
    if intensity is not None and len(levels) > 1:
        # curves measured at several lights: Composer goes along them at the light reaching the resin (the
        # printer's light x the tray's transmittance), straight between the two either side, the nearest one
        # outside them. DentaMODEL burns in on the Ultra at 2 mW/cm2 x 92 % = 1.84: between its 1.03 and 5.06
        # curves at 0.30 mm, 171.7 -> 127.5 mJ/cm2 -> 162.82 = Composer's 88.487 s x 2 x 0.92; its layers at
        # 8.92 x 0.92 = 8.21 and on the MAX 2 at 11.82: past its 8.03 curve, on that one (1.730 s / 1.201 s).
        def on(level):
            return energy({"table": mat["curves"][level]}, depth)
        if intensity <= levels[0]:
            return on(levels[0])
        if intensity >= levels[-1]:
            return on(levels[-1])
        lo = max(k for k in levels if k <= intensity)
        hi = min(k for k in levels if k >= intensity)
        if hi == lo:
            return on(lo)
        return on(lo) + (on(hi) - on(lo)) * (intensity - lo) / (hi - lo)
    t = mat["table"]
    if not t:
        raise ValueError("the material has no curing table for this printer")
    if len(t) == 1:
        return t[0][1]
    if depth <= t[0][0]:
        (h0, e0), (h1, e1) = t[0], t[1]
    elif depth >= t[-1][0]:
        (h0, e0), (h1, e1) = t[-2], t[-1]
    else:
        (h0, e0), (h1, e1) = next(((a, b) for a, b in zip(t, t[1:]) if a[0] <= depth <= b[0]))
    if h1 == h0:
        return e1
    return max(1e-6, e0 + (e1 - e0) * (depth - h0) / (h1 - h0))

def burn_in_light(mat: dict, printer_class: str) -> tuple[float, float]:
    """(fast, regular) burn-in light. The file's own Burn-In Light Intensity; a printer that sets its own (the
    Ultra: 2) raises it in fast mode. With none in the file it is the printer's own burn-in light, else - as
    Composer's Base.ini says - the normal light (DentaMODEL on the MAX 2: burn-in at 11.82 like its layers)."""
    own = _num(mat["Curing"].get("Burn-In Light Intensity"))
    printer = PRINTER_BURN_IN.get(printer_class, {}).get("light")
    if own is None:
        base = printer or _num(mat["Curing"].get("Light Intensity"), 1.0) or 1.0
        fast, regular = base, base
    else:
        fast, regular = max(own, printer or own), own
    # "Burn-In Light Intensity/Maximum=2 ;dont touch this" (3Delta Tray Rose, BJM Uni-P Crown) is only the top of
    # Composer's setting, not the light: its Build Summary of BJM Uni-P Crown on the MAX 2 burns in at 6 mW/cm2,
    # the file's normal light (2026-12-07)
    return fast, regular


def layer_energy(mat: dict, layer: float, intensity: float | None = None) -> float:
    return energy(mat, layer + _num(mat["Curing"].get("Offset"), 0.0), intensity)


def burn_in_energy(mat: dict, intensity: float | None = None) -> float:
    return energy(mat, _num(mat["Curing"].get("Burn-In Exposure"), 0.3), intensity)


def support_exposure(mat: dict, burn: bool = False) -> tuple[float, float]:
    """(time factor, the parts' grey level) for the file's Support / Fill Exposure: Composer lengthens the layer
    by the larger of them and draws the parts darker so they keep their own dose - BJM Uni-P Crown ("Support
    Exposure=120") on the MAX 2: 1.880 s for its 1.567 s at 0.05 mm, parts at grey 213 (255 / 1.2) and supports
    and raft at 255 in its build (2026-12-07), with or without supports on the plate. The burn-in takes its own
    Burn-In Support Exposure where the file has one (VoxelPrint: 100)."""
    c = mat["Curing"]
    fill = _num(c.get("Fill Exposure"), 100.0) or 100.0
    sup = _num(c.get("Burn-In Support Exposure")) if burn else None
    if sup is None:
        sup = _num(c.get("Support Exposure"), 100.0) or 100.0
    top = max(fill, sup)
    return top / 100.0, fill / top


def xy_scale(mat: dict) -> tuple[float, float]:
    """The material's shrinkage scale: Asiga's own files write Scale=[x, y, z], the open-library ones (Pac-Dent,
    FGM) XY Scale=1.005."""
    m = re.findall(r"[-+]?\d+(?:\.\d+)?", mat["Curing"].get("Scale", ""))
    if len(m) >= 2:
        return (float(m[0]), float(m[1]))
    one = _num(mat["Curing"].get("XY Scale"))
    return (one, one) if one else (1.0, 1.0)


# ---------------------------------------------------------------- templates

def _template_roots() -> list[str]:
    from . import profiles
    return [os.path.join(profiles.USER_DIR, "asiga"), TEMPLATE_DIR]


def _safe(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "material"


def templates(model: str) -> dict[str, str]:
    """Material name -> template folder for one printer model ("Ultra"); imported ones before bundled."""
    out: dict = {}
    for root in _template_roots():
        d = os.path.join(root, _safe(model))
        if not os.path.isdir(d):
            continue
        for sub in sorted(os.listdir(d)):
            p = os.path.join(d, sub)
            if os.path.isfile(os.path.join(p, "Build.ini")) and os.path.isfile(os.path.join(p, "Material.ini")):
                out.setdefault(_read_material_name(p) or sub, p)
    return out


def _read_material_name(folder: str) -> str:
    try:
        with open(os.path.join(folder, "Material.ini"), encoding="utf-8-sig", errors="replace") as fh:
            m = re.search(r'^\s*Name\s*=\s*"?([^"\r\n]+)"?', fh.read(), re.M)
        return m.group(1).strip() if m else ""
    except OSError:
        return ""


def import_build(zip_path: str) -> tuple[str, str]:
    """A Composer build (the ZIP downloaded from the printer's web page or the one Composer sends) kept as a
    template: its Build.ini and Material.ini. Returns (printer model, material name)."""
    from . import profiles
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        if not {"Build.ini", "Material.ini"} <= names:
            raise ValueError("not an Asiga build: Build.ini / Material.ini missing")
        build = zf.read("Build.ini")
        material = zf.read("Material.ini")
    ini = _ini(build.decode("utf-8-sig", "replace"))
    model = ini.get("General", "Printer Model", fallback="").strip('"')
    mat = ini.get("General", "Material", fallback="").strip('"')
    if not model or not mat:
        raise ValueError("the build does not name its printer model and material")
    d = os.path.join(profiles.USER_DIR, "asiga", _safe(model), _safe(mat))
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "Build.ini"), "wb") as fh:
        fh.write(build)
    with open(os.path.join(d, "Material.ini"), "wb") as fh:
        fh.write(material)
    return model, mat


def _ini(text: str) -> configparser.ConfigParser:
    ini = configparser.ConfigParser(strict=False, interpolation=None)
    ini.optionxform = str
    ini.read_string(text)
    return ini


def load_template(model: str, material: str | None = None) -> dict:
    """{"folder", "material_text", "material", "build": ConfigParser, "burn_in": {section: {k: v}},
    "normal": {...}, "printer_class"} for a printer model and material (the first one when not named)."""
    found = templates(model)
    if material and material not in found and material != CHECKED:
        path = material_files().get(material)
        if path:                                       # worked out from Asiga's material file
            with open(path, "rb") as fh:
                return computed_template(model, fh.read())
    if not found:
        raise LookupError(f"no Asiga template for the {model}: import a build of it (downloaded from the "
                          "printer's web page) first")
    folder = found.get(material or "") or next(iter(found.values()))
    with open(os.path.join(folder, "Material.ini"), "rb") as fh:
        mtext_raw = fh.read()
    with open(os.path.join(folder, "Build.ini"), encoding="utf-8-sig", errors="replace") as fh:
        build = _ini(fh.read())
    count = int(build.get("Parameters", "size", fallback="1"))
    ranges = []
    for k in range(1, count + 1):
        sec = {}
        for s in build.sections():
            if s.startswith(f"Parameters/{k}/"):
                sec[s.split("/", 2)[2]] = dict(build.items(s))
        ranges.append(sec)
    if not ranges:
        raise ValueError("the template's Build.ini has no parameter ranges")
    model_name = build.get("General", "Printer Model", fallback=model).strip('"')
    mat = material_values(mtext_raw.decode("utf-8-sig", "replace"), model_name)
    return {"folder": folder, "material_raw": mtext_raw, "material": mat, "build": build,
            "burn_in": ranges[0] if len(ranges) > 1 else None, "normal": ranges[-1], "printer_class": model_name}


# ---------------------------------------------------------------- templates worked out from a material file

MATERIAL_DIR = os.path.join(TEMPLATE_DIR, "materials")
CHECKED = "Asiga DentaFORM Beige"                  # the base: the printer's own Composer build of it


def _canon(keys, key: str) -> str | None:
    low = key.lower().replace("hardstop", "hard stop")
    return next((k for k in keys if k.lower() == low), None)


def _fmt(value: str, like: str) -> str:
    """A material's value written the way Build.ini writes the key (300 -> 300.0, 1 -> true)."""
    v = value.strip().strip('"')
    if like.lower() in ("true", "false"):
        return "true" if v.lower() in ("1", "true", "yes") else "false"
    n = _num(v)
    if n is None:
        return v
    return repr(float(n)) if "." in like or "e" in like.lower() else str(int(n)) if n == int(n) else repr(float(n))


def computed_template(model: str, material_raw: bytes) -> dict:
    """A template for a material with no Composer build of its own: the printer's checked build (its
    mechanics, tray, extents) with the material's own values put in as Composer does - burn-in and normal
    exposure from its curve (energy / light intensity / tray transmittance), the burn-in light no lower than
    the printer's own (the Ultra burns in at 2 mW/cm2 where the file says 1), its layer counts, waits, heater
    and mechanics for this printer's class. Checked on DentaFORM Beige: it gives back Composer's own Build.ini
    on the Ultra and the MAX 2. Raises ValueError when the material is not of that kind (see computable)."""
    base = load_template(model, CHECKED)
    if base["folder"] is None or _read_material_name(base["folder"]) != CHECKED:
        raise LookupError(f"no checked {CHECKED} build for the {model}")
    cls = base["printer_class"]
    mat = material_values(material_raw.decode("utf-8-sig", "replace"), cls)
    why = computable(mat)
    if why:
        raise ValueError(why)
    build = configparser.ConfigParser(strict=False, interpolation=None)
    build.optionxform = str
    build.read_dict({s: dict(base["build"].items(s)) for s in base["build"].sections()})
    build.set("General", "Material", '"' + mat["name"] + '"')
    burn = {s: dict(v) for s, v in (base["burn_in"] or base["normal"]).items()}
    normal = {s: dict(v) for s, v in base["normal"].items()}
    c, d, g = mat["Curing"], mat["Delays"], mat["General"]
    tray = (_num(normal["Curing"].get("Build Tray Transmittance"), 100.0) or 100.0) / 100.0
    li = _num(c.get("Light Intensity"))
    li_burn = burn_in_light(mat, cls)[0]
    for sec, light, energy_mj in ((burn, li_burn, burn_in_energy(mat, li_burn * tray)),
                                  (normal, li, layer_energy(mat, 0.05, li * tray))):
        sec["Curing"]["Light Intensity"] = repr(float(light))
        sec["Curing"]["Exposure Time"] = _f(energy_mj / light / tray * support_exposure(mat, sec is burn)[0])
        # the printer runs at its own light where the file leaves it to the printer (not the Ultra's burn-in,
        # which keeps its own 2 mW/cm2 under control)
        if mat.get("light_from_printer") and (sec is normal or light == li):
            have = _canon(sec["Curing"], "Light Intensity Control")
            sec["Curing"][have or "Light Intensity Control"] = "false"
        sec["General"]["Slice Thickness"] = "0.05"
    burn["General"]["Slice Count"] = str(PRINTER_BURN_IN.get(cls, {}).get("layers")
                                         or int(_num(c.get("Burn-In Layers"), 1) or 1))   # the Ultra: always 2
    for sec, prefix in ((burn, "Burn-In"), (normal, "Normal")):
        for what in ("After Exposure", "After Separation", "After Approach"):
            v = d.get(f"{prefix} Wait Time ({what})")
            sec["Delays"][f"Wait Time ({what})"] = repr(float(_num(v, 0.0) or 0.0))
        for k in ("Heater Temperature", "Minimum Temperature", "Heater Enable"):
            have = _canon(sec["General"], k)
            if have and k in g:
                sec["General"][have] = _fmt(g[k], sec["General"][have])
        for k, v in mat["Mechanics"].items():
            have = _canon(sec["Mechanics"], k)
            if have:
                if have.lower() == "viscosity range" and _num(v) is not None:
                    v = str(round(float(_num(v)), 2))     # Composer keeps two places: BJM's 0.5397 -> 0.54
                sec["Mechanics"][have] = _fmt(v, sec["Mechanics"][have])
    return {"folder": None, "material_raw": material_raw, "material": mat, "build": build,
            "burn_in": burn if base["burn_in"] else None, "normal": normal, "printer_class": cls,
            "calculated": True}


def material_files() -> dict[str, str]:
    """Asiga's material files shipped (and the lab's own, in the user folder): name -> path."""
    from . import profiles
    out: dict = {}
    for d in (os.path.join(profiles.USER_DIR, "asiga", "materials"), MATERIAL_DIR):
        if not os.path.isdir(d):
            continue
        for n in sorted(os.listdir(d)):
            if n.lower().endswith(".ini"):
                p = os.path.join(d, n)
                out.setdefault(_read_material_name_file(p) or os.path.splitext(n)[0], p)
    return out


def _read_material_name_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            m = re.search(r'^\s*Name\s*=\s*"?([^"\r\n]+)"?', fh.read(), re.M)
        return m.group(1).strip() if m else ""
    except OSError:
        return ""


def calculated_materials(model: str) -> dict[str, str]:
    """Materials of the shipped files that can be worked out for this printer model and have no Composer build
    of their own here: name -> path."""
    have = templates(model)
    out = {}
    for name, path in material_files().items():
        if name in have:
            continue
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
            computed_template(model, raw)
        except (ValueError, LookupError, OSError, KeyError, configparser.Error):
            continue
        out[name] = path
    return out


# ---------------------------------------------------------------- Build.ini

def _f(v: float) -> str:
    s = f"{v:.3f}".rstrip("0")
    return s + "0" if s.endswith(".") else s


def _section_text(name: str, values: dict) -> str:
    return f"[{name}]\n" + "".join(f"{k}={v}\n" for k, v in values.items()) + "\n"


def height_ranges(thickness: list[float], burn_in: int) -> list[tuple[int, int, float, bool]]:
    """Runs of layers printed alike: (first, last + 1, layer height, burn-in?)."""
    out = []
    for i, t in enumerate(thickness):
        b = i < burn_in
        t = round(float(t), 6)
        if out and out[-1][2] == t and out[-1][3] == b:
            out[-1] = (out[-1][0], i + 1, t, b)
        else:
            out.append((i, i + 1, t, b))
    return out


# Composer's three print modes (its print window: FAST PRINT MODE, which ticks Separation Detect with it), as
# Composer's printer files define them (SPS.ini / Ultra.ini, sent by the lab) and its build summaries on the lab's
# prodentix1 (Ultra) and prodentix2 (MAX 2) show:
#  - the tray motion: the printer's defaults, then the material's own values for the printer class, then the
#    mode's presets - Fast Print Mode: approach ramps and separation deceleration 18 mm/s2, tare every 0.3 mm;
#    Separation Detect: a detect window (Ultra 100 g / 0.5 s at 2.475 mm/s, over the material's speed; MAX 10 g /
#    0.4 s); off, no window.
#  - not the exposure: it counts the build tray's light loss and burns in at the printer's burn-in light (Ultra
#    2 mW/cm2) in every mode - see _mode_exposures.
MODES = ("fast_sep", "fast", "regular")
PRINTER_MECHANICS = {        # Composer's defaults (Ultra.ini, MAX.ini)
    "Ultra": {"Separation Velocity": 4.3, "Separation Deceleration": 0.0, "Approach Acceleration": 0.0,
              "Approach Deceleration": 0.0, "Tare Interval": 0.001},
    "Max 2": {"Separation Velocity": 2.475, "Separation Deceleration": 0.0, "Approach Acceleration": 0.0,
              "Approach Deceleration": 0.0, "Tare Interval": 0.001},
}
FAST_PRESET = {"Separation Deceleration": 18.0, "Approach Acceleration": 18.0, "Approach Deceleration": 18.0,
               "Tare Interval": 0.3}
DETECT_PRESET = {"Ultra": {"Separation Velocity": 2.475, "Separation Detect Window": 100,
                           "Separation Detect Window Time": 0.5},
                 "Max 2": {"Separation Detect Window": 10, "Separation Detect Window Time": 0.4}}
NO_DETECT = {"Separation Detect Window": 0, "Separation Detect Window Time": 0.0}
PRINTER_BURN_IN = {"Ultra": {"layers": 2, "light": 2.0}}     # Ultra.ini, its tray: over the material's


def mode_mechanics(model: str, mat: dict, mode: str) -> dict:
    """The motion values a mode sets, printer default <- material <- mode preset."""
    own = {k.lower(): v for k, v in (mat.get("Mechanics") or {}).items()}
    out = {}
    for key, default in PRINTER_MECHANICS.get(model, PRINTER_MECHANICS["Ultra"]).items():
        out[key] = _num(own.get(key.lower()), default)
    if mode in ("fast", "fast_sep"):
        out.update(FAST_PRESET)
    out.update(DETECT_PRESET.get(model, DETECT_PRESET["Max 2"]) if mode == "fast_sep" else NO_DETECT)
    return out


def material_version(raw: bytes) -> int:
    m = re.search(rb"^\s*Version\s*=\s*(\d+)", raw.lstrip(b"\xef\xbb\xbf"), re.M)
    return int(m.group(1)) if m else 0


def template_mode(tpl: dict) -> str:
    """The mode the template's own build was made in, read from its mechanics."""
    m = tpl["normal"].get("Mechanics", {})
    fast = (_num(m.get("Tare Interval"), 0.0) or 0.0) >= 0.1
    sep = (_num(m.get("Separation Detect Window"), 0.0) or 0.0) > 0
    return "fast_sep" if fast and sep else "fast" if fast else "regular"


def _mode_exposures(tpl: dict, mode: str) -> tuple[float | None, float | None]:
    """(burn-in, normal) exposure at the template's layer height in ``mode``, from the material's curve."""
    mat = tpl["material"]
    normal = tpl["normal"]
    tray = (_num(normal["Curing"].get("Build Tray Transmittance"), 100.0) or 100.0) / 100.0
    li = _num(normal["Curing"].get("Light Intensity"), 0.0) or 0.0
    t0 = _num(normal["General"].get("Slice Thickness"), 0.05) or 0.05
    li_b = burn_in_light(mat, tpl["printer_class"])[0]
    # the print mode never changes the exposure: in all three modes Composer gave the same times for DentaFORM
    # Beige and DentaMODEL on the Ultra and the MAX 2 and VoxelPrint A1-LT on the MAX 2. (One regular summary of
    # VoxelPrint on the Ultra had them without the tray and at 1 mW/cm2 burn-in, as did the first of DentaFORM,
    # which a second one did not repeat - taken as made before Composer had the printer's tray.)
    if li > 0:
        n = layer_energy(mat, t0, li * tray) / li / tray * support_exposure(mat)[0]
    else:
        n = _num(normal["Curing"].get("Exposure Time"))
    b = None
    if tpl["burn_in"]:
        b = burn_in_energy(mat, li_b * tray) / (li_b * tray) * support_exposure(mat, True)[0]
    return b, n


def burn_in_layers(tpl: dict) -> int:
    """How many first layers burn in: as many as Composer gave them."""
    if not tpl["burn_in"]:
        return 0
    return int(_num(tpl["burn_in"]["General"].get("Slice Count"),
                    _num(tpl["material"]["Curing"].get("Burn-In Layers"), 2)) or 0)


def build_ini(tpl: dict, name: str, thickness: list[float], volume_ml: float, mode: str | None = None) -> str:
    """Build.ini for these layers: the template's sections per range, with its own heights and layer counts,
    the exposure for the range's layer height (the template's own when the height and mode are the same)
    and the print mode's mechanics (``mode`` None: the template's own)."""
    mat = tpl["material"]
    mode = mode if mode in MODES else template_mode(tpl)
    burn_exp, normal_exp = _mode_exposures(tpl, mode)
    motion = mode_mechanics(tpl["printer_class"], mat, mode)
    burn = burn_in_layers(tpl)                     # as many first layers as Composer gave them
    runs = height_ranges(thickness, burn)
    build = tpl["build"]
    general = dict(build.items("General")) if build.has_section("General") else {}
    general["Name"] = '"' + name.replace('"', "'") + '"'
    general["Material Volume"] = _f(volume_ml)
    text = _section_text("General", general)
    text += _section_text("Parameters", {"size": len(runs)})
    z = 0.0
    for k, (a, b, t, is_burn) in enumerate(runs, start=1):
        src = tpl["burn_in"] if is_burn else tpl["normal"]
        sec = {s: dict(v) for s, v in src.items()}
        top = z + t * (b - a)
        sec["Print Range"] = {"Start": _f(z), "End": _f(top), "Height": _f(top - z)}
        sec["General"]["Slice Thickness"] = _f(t)
        sec["General"]["Slice Count"] = str(b - a)
        cur = sec["Curing"]
        if is_burn:
            if burn_exp is not None:
                cur["Exposure Time"] = _f(burn_exp)
        elif normal_exp is not None:
            t0 = _num(src["General"].get("Slice Thickness"), t)
            li = _num(src["Curing"].get("Light Intensity"))
            tr = (_num(src["Curing"].get("Build Tray Transmittance"), 100.0) or 100.0) / 100.0
            at = li * tr if li else None
            scale = layer_energy(mat, t, at) / layer_energy(mat, t0, at) if abs(t0 - t) > 1e-9 else 1.0
            cur["Exposure Time"] = _f(normal_exp * scale)
        mech = sec.get("Mechanics", {})
        for key, val in motion.items():
            have = _canon(mech, key)
            if have is None:
                continue
            like = mech[have]
            mech[have] = str(int(val)) if "." not in like and float(val) == int(val) else repr(float(val))
        for s in ("Print Range", "General", "Curing", "Mechanics", "Delays", "Build Extents"):
            if s in sec:
                text += _section_text(f"Parameters/{k}/{s}", sec[s])
        for s, v in sec.items():                  # anything else the template carries, kept
            if s not in ("Print Range", "General", "Curing", "Mechanics", "Delays", "Build Extents"):
                text += _section_text(f"Parameters/{k}/{s}", v)
        z = top
    for s in build.sections():
        if s not in ("General", "Parameters") and not s.startswith("Parameters/"):
            text += _section_text(s, dict(build.items(s)))
    return text


# Print time as Composer estimates it: its own [Build Estimation] (Composer's printer files Base.ini + SPS.ini,
# sent by the lab): per layer the exposure, the waits, the separation and approach moves (speed with its
# acceleration / deceleration ramps; Separation Detect cuts the separation to 4 mm, adds its window time and,
# with a hard stop, no deceleration), a layer-time compensation; plus the pressure tares (every Tare Interval
# mm: 0.5 s and moves to 2 mm). The compensation is 3.5 s by default - Composer gave 2:21:35 for a 496-layer
# Ultra plate on the generic "Ultra (50)", this gives 2:21:34 - but the lab's connected printers report their
# own: worked back from Composer's estimates on them, 1.86 s on prodentix1 (Ultra, 335 layers 48:54) and 8.03 s
# on prodentix2 (MAX 2, 421 layers 2:13:38). To be confirmed with more of their estimates / real print times.
LAYER_TIME_COMPENSATION = {"Ultra": 1.86, "Max 2": 8.03}
_INF = float("inf")


def _range_time(sec: dict, n: int, compensation: float) -> float:
    g, c, m, d = sec["General"], sec["Curing"], sec["Mechanics"], sec["Delays"]

    def num(dct, k, default):
        v = dct.get(k)
        if v is None:
            return default
        low = str(v).strip().lower()
        if low in ("true", "false"):
            return 1.0 if low == "true" else 0.0
        return _num(v, default)
    t = num(g, "Slice Thickness", 0.05) or 0.05
    dist = num(m, "Separation Distance", 0.0)
    wait_sep = num(d, "Wait Time (After Separation)", 0.0)
    hard_stop = False
    detect = num(m, "Separation Detect Window Time", 0.0) * (num(m, "Separation Detect Window", 0.0) > 0)
    if detect > 0:
        dist = min(dist, 4.0)
        wait_sep += detect
        hard_stop = bool(num(m, "Separation Detect Hard Stop", 0.0))

    def move(distance, prefix):
        if distance <= 0:
            return 0.0
        speed = num(m, f"{prefix} Velocity", 0.0)
        accel = num(m, f"{prefix} Acceleration", _INF)
        decel = _INF if (prefix == "Separation" and hard_stop) else num(m, f"{prefix} Deceleration", _INF)
        if speed <= 0:
            speed = distance
        if accel <= 0:
            accel = speed
        if decel <= 0:
            decel = speed
        ta = min(math.sqrt(distance / accel), speed / accel) if math.isfinite(accel) else 0.0
        td = min(math.sqrt(distance / decel), speed / decel) if math.isfinite(decel) else 0.0
        a = 0.5 * accel * ta * ta if ta else 0.0
        dd = 0.5 * decel * td * td if td else 0.0
        return max(0.0, ta + max(0.0, distance - a - dd) / speed + td)
    layer = num(c, "Exposure Time", 0.0) + num(d, "Wait Time (After Exposure)", 0.0)
    if dist >= t:
        layer += move(dist, "Separation") + wait_sep
        layer += move(dist - t, "Approach") + num(d, "Wait Time (After Approach)", 0.0)
    layer = max(0.0, layer + compensation)
    approach = dist - t
    tare = 0.5 + (move(2.0 - approach, "Separation") if 2.0 > approach else move(approach - 2.0, "Approach"))
    tare += move(2.0, "Approach") - move(approach, "Approach")
    interval = num(m, "Tare Interval", 0.0)
    if interval > 0 and n > 0:
        tare *= math.floor((n - 1) / max(1, math.floor(interval / t))) + 1
    return layer * n + tare


def estimate_time(cfg, thickness: list[float]) -> float:
    """Seconds the printer will take, as Composer estimates it (see LAYER_TIME_COMPENSATION)."""
    tpl = load_template(cfg["asiga_model"], cfg["asiga_material"] or None)
    mode = cfg["asiga_mode"] if cfg["asiga_mode"] in MODES else template_mode(tpl)
    ini = _ini(build_ini(tpl, "x", thickness, 0.0, mode))
    comp = LAYER_TIME_COMPENSATION.get(tpl["printer_class"], 3.5)
    total = 0.0
    for k in range(1, int(ini.get("Parameters", "size")) + 1):
        sec = {s: dict(ini.items(f"Parameters/{k}/{s}")) for s in ("General", "Curing", "Mechanics", "Delays")
               if ini.has_section(f"Parameters/{k}/{s}")}
        for s in ("General", "Curing", "Mechanics", "Delays"):
            sec.setdefault(s, {})
        total += _range_time(sec, int(sec["General"].get("Slice Count", 0)), comp)
    return total


def exposure_times(tpl: dict, thickness: list[float], mode: str | None = None) -> list[float]:
    """The exposure of every layer, as the Build.ini made from this template gives them."""
    text = build_ini(tpl, "x", thickness, 0.0, mode)
    ini = _ini(text)
    out = []
    for k in range(1, int(ini.get("Parameters", "size")) + 1):
        n = int(ini.get(f"Parameters/{k}/General", "Slice Count"))
        out += [float(ini.get(f"Parameters/{k}/Curing", "Exposure Time"))] * n
    return out


# ---------------------------------------------------------------- the build ZIP

def _render_chunk(layers: list, before: int, downs: list, values: dict, scale: tuple, comp: float,
                  parts: list | None = None, levels: list | None = None) -> list[bytes]:
    """PNG of each layer as the printer shows it (process-pool entry point): the material's XY scale about
    the plate's centre, its XY compensation, turned over both ways, and a down-facing surface held back
    ``downs[i]`` layers (see ``down_layers``). ``layers`` starts with ``before`` layers under the chunk's.
    ``levels``: per layer the parts' grey (1.0: white) where the file's Support Exposure lengthens the layer -
    the parts (``parts``: the models' own section per layer; none: the whole layer) drawn that much darker, the
    supports and raft white (see ``support_exposure``)."""
    import numpy as np
    import shapely.affinity

    from .settings import Config
    from .sla import _png_bytes, render_layer_array
    from .slicing import as_multipolygon
    from PIL import Image
    cfg = Config(dict(values))
    cx, cy = cfg["bed_x"] / 2, cfg["bed_y"] / 2
    def placed(g):
        if g is not None and not g.is_empty:
            if scale != (1.0, 1.0):
                g = shapely.affinity.scale(g, scale[0], scale[1], 1.0, origin=(cx, cy))
            if comp:
                g = as_multipolygon(g.buffer(comp, join_style="mitre"))
        return g

    pics = []
    for k, g in enumerate(layers):
        level = levels[k] if levels else 1.0
        g = placed(g)
        if level >= 1.0 or g.is_empty:
            pics.append(render_layer_array(g, cfg))
            continue
        part = placed(parts[k]) if parts else None
        if part is None:
            whole, rest = g, None
        else:
            whole, rest = _split_by_part(g, part)
        pic = np.floor(render_layer_array(whole, cfg).astype(np.float32) * level + 0.5).astype(np.uint8)
        if rest is not None and not rest.is_empty:
            pic = np.maximum(pic, render_layer_array(rest, cfg))
        pics.append(pic)
    out = []
    for i in range(before, len(layers)):
        pic = pics[i]
        for j in range(1, downs[i - before] + 1):
            if i - j >= 0:
                pic = np.minimum(pic, pics[i - j])
        out.append(_png_bytes(Image.fromarray(pic)))
    return out


def _split_by_part(g, part):
    """(the layer's area inside the parts, the rest - the supports). An outline that crosses itself (a model
    with a twisted or doubled wall) makes GEOS refuse ("side location conflict", 13.12 on the MAX 2): then both
    are mended first (make_valid) and split again - a valid layer is split exactly as before."""
    from shapely.errors import GEOSException
    from .slicing import as_multipolygon
    try:
        return as_multipolygon(g.intersection(part)), as_multipolygon(g.difference(part))
    except GEOSException:
        import shapely
        g, part = as_multipolygon(shapely.make_valid(g)), as_multipolygon(shapely.make_valid(part))
        try:
            return as_multipolygon(g.intersection(part)), as_multipolygon(g.difference(part))
        except GEOSException:
            return g, None          # the last way out: the whole layer at the parts' light, never a failed file


def down_layers(mat: dict, thickness: list[float]) -> list[int]:
    """How many layers a down-facing surface starts later, per layer: the light cures ``Offset`` mm deeper
    than the layer (into the one below), so Composer leaves round(Offset / layer height) layers out under a
    surface facing down - 2 at 0.05 mm with DentaFORM's 0.08 mm (found against Composer's own pictures: the
    mismatch fell from 3.1 % to 1.7 %; 1 or 3 layers matched worse). The first layers on the plate keep all."""
    # a file's own Z Compensation says it (0: none - Rodin; 0.05: VoxelPrint); without one it is the Offset,
    # as the material files note ("remove this value if Z Comp should be equal to the Offset") and Composer's
    # summary of DentaFORM Beige shows (Z Compensation 0.080 = its Offset)
    zc = _num(mat["Curing"].get("Z Compensation"))
    off = zc if zc is not None else (_num(mat["Curing"].get("Offset"), 0.0) or 0.0)
    return [min(i, int(round(off / t))) if t > 0 else 0 for i, t in enumerate(thickness)]


def _sprite(preview) -> bytes:
    """Sprite.png: 50 frames of 320 x 320 in a 5 x 10 grid with the keys Composer writes (the printer's
    screen plays it); here the one preview in every frame."""
    from PIL import Image, PngImagePlugin
    frame = preview.convert("RGB").copy()
    frame.thumbnail((320, 320))
    tile = Image.new("RGB", (320, 320), (0, 0, 0))
    tile.paste(frame, ((320 - frame.width) // 2, (320 - frame.height) // 2))
    sheet = Image.new("RGB", (1600, 3200), (0, 0, 0))
    for k in range(50):
        sheet.paste(tile, ((k % 5) * 320, (k // 5) * 320))
    info = PngImagePlugin.PngInfo()
    for key, val in (("FrameCount", "50"), ("FrameCountX", "5"), ("FrameCountY", "10"),
                     ("FrameNumberSEIsometric", "49"), ("FrameNumberTop", "0"), ("VideoFrameRate", "20"),
                     ("VideoFrameSizeH", "320"), ("VideoFrameSizeW", "320")):
        info.add_text(key, val)
    buf = io.BytesIO()
    sheet.save(buf, "PNG", pnginfo=info)
    return buf.getvalue()


def write(job, cfg, path: str, name: str, progress=None, cancelled=None) -> str:
    """The build ZIP for a sliced job (see the module's notes)."""
    from PIL import Image

    from . import parallel
    from .ctb import make_preview
    tpl = load_template(cfg["asiga_model"], cfg["asiga_material"] or None)
    mat = tpl["material"]
    n = job.layer_count
    thickness = list(job.layer_thickness) if getattr(job, "layer_thickness", None) else [job.layer_height] * n
    values = dict(cfg.values)
    flip = tpl["build"]
    values["mirror_x"] = flip.get("Projector", "Flip X", fallback="true").lower() == "true"
    values["mirror_y"] = flip.get("Projector", "Flip Y", fallback="true").lower() == "true"
    scale = xy_scale(mat)
    comp = _num(mat["Curing"].get("XY Compensation"), 0.0) or 0.0
    width = max(3, len(str(n)))
    downs = down_layers(mat, thickness)
    pad = max(downs, default=0)
    ranges = parallel.chunk_ranges(n, 8, parallel.workers() * 4)
    burn = burn_in_layers(tpl)
    lv_burn, lv_normal = support_exposure(mat, True)[1], support_exposure(mat)[1]
    levels = [lv_burn if i < burn else lv_normal for i in range(n)]
    dim = any(v < 1.0 for v in levels)
    parts = list(getattr(job, "model_layers", None) or []) if dim else []
    if len(parts) != n:
        parts = None
    args = [(job.layers[max(0, a - pad):b], a - max(0, a - pad), downs[a:b], values, scale, comp,
             parts[max(0, a - pad):b] if parts else None,
             levels[max(0, a - pad):b] if dim else None) for a, b in ranges]
    with zipfile.ZipFile(path, "w") as zf:
        chunks = parallel.run_chunks(_render_chunk, args,
                                     (lambda f: progress(f * 0.92)) if progress else None, cancelled,
                                     [b - a for a, b in ranges])
        for (a, _b), pngs in zip(ranges, chunks):
            for j, data in enumerate(pngs):
                zf.writestr(zipfile.ZipInfo(f"slice{a + j + 1:0{width}d}.png", _now_tuple()), data)
        zf.writestr(_zi("Material.ini", True), tpl["material_raw"])
        info = {
            "build_time": int(round(job.time_s)), "computer_name": socket.gethostname(),
            "created": _dt.datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"),
            "modified_material_ini": False, "modified_parameters": False,
            "parts": [{"dimension_x": f"{(m.bounds[1][0] - m.bounds[0][0]):.3f}",
                       "dimension_y": f"{(m.bounds[1][1] - m.bounds[0][1]):.3f}",
                       "dimension_z": f"{(m.bounds[1][2] - m.bounds[0][2]):.3f}",
                       "name": m.name or f"part {k + 1}",
                       "sha1": hashlib.sha1(m.vertices.tobytes() + m.faces.tobytes()).hexdigest()}
                      for k, m in enumerate(job.models)],
            "username": _user(),
        }
        zf.writestr(_zi("BuildInfo.json", True), json.dumps(info, separators=(",", ":")))
        preview = make_preview(job.layers, cfg, (1918, 899), job.models, job.supports)
        buf = io.BytesIO()
        preview.convert("RGB").save(buf, "PNG")
        zf.writestr(_zi("Preview.png", False), buf.getvalue())
        zf.writestr(_zi("Sprite.png", False), _sprite(preview if isinstance(preview, Image.Image) else
                                                      Image.new("RGB", (320, 320))))
        zf.writestr(_zi("Build.ini", True), build_ini(tpl, name, thickness, job.volume_ml, cfg["asiga_mode"]))
    if progress:
        progress(1.0)
    return path


CURE_FILES = ("BuildInfo.json", "Build.ini", "Material.ini", "Sprite.png")


def has_cure_program(material_raw: bytes) -> bool:
    """Whether the material file carries a curing program for the Flash (a [Cure] section with settings).
    Composer and UniSlicer pass the file on unchanged, so without one the build shows on the Flash with no
    cure set - the cure is chosen on the unit by hand (BJM Uni-P Crown's official file has none)."""
    text = material_raw.decode("utf-8-sig", "replace")
    return any(name.strip().lower() == "cure" and items for name, items in _sections(text))


def material_without_cure(cfg) -> str:
    """The material's name when the job's Asiga material has no cure program for the Flash, else "" (also
    when it cannot be told)."""
    try:
        if cfg["sla_format"] != "asiga" or not cfg["asiga_model"]:
            return ""
        tpl = load_template(cfg["asiga_model"], cfg["asiga_material"] or None)
        if has_cure_program(tpl["material_raw"]):
            return ""
        m = re.search(r'^\s*Name\s*=\s*"?([^"\r\n]+)"?', tpl["material_raw"].decode("utf-8-sig", "replace"), re.M)
        name = (m.group(1).strip() if m else "") or (cfg["asiga_material"] or "")
        return re.sub(r"_\d+$", "", name) or "?"
    except Exception:
        return ""


def cure_copy(build_path: str, out_path: str) -> str:
    """What Composer sends the Asiga curing unit (Flash) with each build - the same build without its layer
    pictures: BuildInfo.json, Build.ini, Material.ini (with the material's [Cure] temperature, dose and
    vacuum) and Sprite.png, byte for byte as in the printer's build (seen in a capture)."""
    with zipfile.ZipFile(build_path) as src, zipfile.ZipFile(out_path, "w") as dst:
        names = set(src.namelist())
        for n in CURE_FILES:
            if n in names:
                zi = zipfile.ZipInfo(n, src.getinfo(n).date_time)
                zi.compress_type = zipfile.ZIP_DEFLATED
                dst.writestr(zi, src.read(n))
    return out_path


def _now_tuple():
    return _dt.datetime.now().timetuple()[:6]


def _zi(name: str, deflate: bool) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo(name, _now_tuple())
    zi.compress_type = zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED
    return zi


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "UniSlicer"
