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
                if k == "Printer Classes" and printer_class in re.findall(r'"([^"]+)"', v):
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
    for _k, v in table_from or []:
        parts = [_num(p) for p in v.strip("[]").split(",")]
        if len(parts) >= 2 and parts[0] is not None and parts[1]:
            out["table"].append((parts[1], parts[0]))
    out["table"].sort()
    out["name"] = out["General"].get("Name", "").strip('"')
    return out


def energy(mat: dict, depth: float) -> float:
    """mJ/cm2 to cure ``depth`` mm, along the material's curve (linear between its rows, ends held)."""
    t = mat["table"]
    if not t:
        raise ValueError("the material has no curing table for this printer")
    if depth <= t[0][0]:
        return t[0][1]
    for (h0, e0), (h1, e1) in zip(t, t[1:]):
        if h0 <= depth <= h1:
            return e0 + (e1 - e0) * (depth - h0) / (h1 - h0)
    return t[-1][1]


def layer_energy(mat: dict, layer: float) -> float:
    return energy(mat, layer + _num(mat["Curing"].get("Offset"), 0.0))


def burn_in_energy(mat: dict) -> float:
    return energy(mat, _num(mat["Curing"].get("Burn-In Exposure"), 0.3))


def xy_scale(mat: dict) -> tuple[float, float]:
    m = re.findall(r"[-+]?\d+(?:\.\d+)?", mat["Curing"].get("Scale", ""))
    return (float(m[0]), float(m[1])) if len(m) >= 2 else (1.0, 1.0)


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


def build_ini(tpl: dict, name: str, thickness: list[float], volume_ml: float) -> str:
    """Build.ini for these layers: the template's sections per range, with its own heights and layer counts,
    and the exposure for the range's layer height (the template's own when the height is the same)."""
    mat = tpl["material"]
    burn = 0
    if tpl["burn_in"]:                             # as many first layers as Composer gave them
        burn = int(_num(tpl["burn_in"]["General"].get("Slice Count"),
                        _num(mat["Curing"].get("Burn-In Layers"), 2)) or 0)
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
        if not is_burn:
            t0 = _num(src["General"].get("Slice Thickness"), t)
            if abs(t0 - t) > 1e-9:
                exp0 = _num(cur.get("Exposure Time"), 0.0)
                cur["Exposure Time"] = _f(exp0 * layer_energy(mat, t) / layer_energy(mat, t0))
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


def exposure_times(tpl: dict, thickness: list[float]) -> list[float]:
    """The exposure of every layer, as the Build.ini made from this template gives them."""
    text = build_ini(tpl, "x", thickness, 0.0)
    ini = _ini(text)
    out = []
    for k in range(1, int(ini.get("Parameters", "size")) + 1):
        n = int(ini.get(f"Parameters/{k}/General", "Slice Count"))
        out += [float(ini.get(f"Parameters/{k}/Curing", "Exposure Time"))] * n
    return out


# ---------------------------------------------------------------- the build ZIP

def _render_chunk(layers: list, before: int, downs: list, values: dict, scale: tuple, comp: float) -> list[bytes]:
    """PNG of each layer as the printer shows it (process-pool entry point): the material's XY scale about
    the plate's centre, its XY compensation, turned over both ways, and a down-facing surface held back
    ``downs[i]`` layers (see ``down_layers``). ``layers`` starts with ``before`` layers under the chunk's."""
    import numpy as np
    import shapely.affinity

    from .settings import Config
    from .sla import _png_bytes, render_layer_array
    from .slicing import as_multipolygon
    from PIL import Image
    cfg = Config(dict(values))
    cx, cy = cfg["bed_x"] / 2, cfg["bed_y"] / 2
    pics = []
    for g in layers:
        if not g.is_empty:
            if scale != (1.0, 1.0):
                g = shapely.affinity.scale(g, scale[0], scale[1], 1.0, origin=(cx, cy))
            if comp:
                g = as_multipolygon(g.buffer(comp, join_style="mitre"))
        pics.append(render_layer_array(g, cfg))
    out = []
    for i in range(before, len(layers)):
        pic = pics[i]
        for j in range(1, downs[i - before] + 1):
            if i - j >= 0:
                pic = np.minimum(pic, pics[i - j])
        out.append(_png_bytes(Image.fromarray(pic)))
    return out


def down_layers(mat: dict, thickness: list[float]) -> list[int]:
    """How many layers a down-facing surface starts later, per layer: the light cures ``Offset`` mm deeper
    than the layer (into the one below), so Composer leaves round(Offset / layer height) layers out under a
    surface facing down - 2 at 0.05 mm with DentaFORM's 0.08 mm (found against Composer's own pictures: the
    mismatch fell from 3.1 % to 1.7 %; 1 or 3 layers matched worse). The first layers on the plate keep all."""
    off = _num(mat["Curing"].get("Offset"), 0.0) or 0.0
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
    args = [(job.layers[max(0, a - pad):b], a - max(0, a - pad), downs[a:b], values, scale, comp) for a, b in ranges]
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
        zf.writestr(_zi("Build.ini", True), build_ini(tpl, name, thickness, job.volume_ml))
    if progress:
        progress(1.0)
    return path


CURE_FILES = ("BuildInfo.json", "Build.ini", "Material.ini", "Sprite.png")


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
