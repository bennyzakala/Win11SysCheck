"""Built-in and user printer / material / quality profiles."""
from __future__ import annotations

import json
import os
import threading
import time
import re

from .settings import SCHEMA_BY_KEY, Config

BUILTIN_DIR = os.path.join(os.path.dirname(__file__), "profiles")
USER_DIR = os.path.join(os.path.expanduser("~"), ".unislicer")
KINDS = ("printers", "materials", "qualities")


def _load(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _save_json(path: str, data) -> None:
    """Write a profile file whole or not at all (written beside it, then put in place): an interrupted save
    left a broken file, which then read as empty - and the next save kept only its own entry."""
    part = f"{path}.{os.getpid()}-{threading.get_ident()}.part"     # unique: two windows may save at once
    with open(part, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(part, path)
    _STAMP[1] = None                 # a profile changed: the next configuration reads it


_extra_cache: dict = {}


def _builtin_extras(kind: str) -> dict:
    """Profile libraries shipped beside the main file: ``<kind>-<source>.json`` (e.g. materials-phrozen_ds.json)."""
    out = {}
    try:
        names = sorted(n for n in os.listdir(BUILTIN_DIR) if n.startswith(kind + "-") and n.endswith(".json"))
    except OSError:
        return out
    for n in names:
        path = os.path.join(BUILTIN_DIR, n)
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            continue
        cached = _extra_cache.get(path)
        if cached is None or cached[0] != stamp:
            cached = (stamp, _load(path))
            _extra_cache[path] = cached
        out.update(cached[1])
    return out


_STAMP: list = [0.0, None]       # [when, stamp]: asked hundreds of times per action, each listing both folders


def files_stamp() -> tuple:
    """When each profile file last changed: a configuration built from them stays valid while this is equal.
    Kept for 5 s (a support build asked ~400 times, ~2 500 file checks; on the lab's Windows computers one
    look at the files took up to 1.8 s on the window's thread); a save from the program itself is seen at
    once, a file edited by hand within 5 s."""
    now = time.monotonic()
    if _STAMP[1] is not None and now - _STAMP[0] < 5.0:
        return _STAMP[1]
    if _STAMP[1] is not None:
        # stale: the files are looked at on a thread of their own, and the last stamp is used meanwhile - the
        # lab's performance log (2026-11-30) still had the window stop 0.9-1.8 s every few seconds in this look
        # (getmtime, on the window's thread). A file edited by hand shows a few seconds later; a save from the
        # program clears the stamp and is read at once.
        if not _STAMP_BUSY.locked():
            _STAMP[0] = now                           # one look at a time
            threading.Thread(target=_refresh_stamp, name="profile-stamp", daemon=True).start()
        return _STAMP[1]
    _STAMP[1] = _files_stamp()
    _STAMP[0] = now
    return _STAMP[1]


_STAMP_BUSY = threading.Lock()


def _refresh_stamp() -> None:
    with _STAMP_BUSY:
        fresh = _files_stamp()
        if _STAMP[1] is not None:                    # not cleared by a save meanwhile (that one reads it itself)
            _STAMP[1] = fresh
            _STAMP[0] = time.monotonic()


def _files_stamp() -> tuple:
    out = []
    for d in (BUILTIN_DIR, USER_DIR):
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".json"))
        except OSError:
            continue
        for n in names:
            try:
                out.append((d, n, os.path.getmtime(os.path.join(d, n))))
            except OSError:
                pass
    return tuple(out)


_ASIGA_CACHE: list = [None, {}]
# what each Asiga material is for (Asiga's pages): its section in the resin list - the names (DentaFORM, DentaBASE,
# DentaTRAY...) carry none of the words the list sorts by, so every one of them fell under "Other / engineering"
ASIGA_RESIN_TYPES = {
    "rodin titan": "crown", "rodin sculpture": "crown", "pacdent denture": "denture", "rodin denture": "denture",
    "voxelprint ceramic": "crown", "voxelprint temp": "crown", "voxelprint splint": "splint",
    "dentaform": "model", "dentamodel": "model", "dentastudy": "model",
    "dentatooth": "crown", "dentaguide": "guide", "dentagum": "gingiva",
    "dentabase": "denture", "dentatry": "denture", "dentaibt": "splint",
    "dentacast": "castable", "supercast": "castable", "superwax": "castable",
    "3delta gingiva": "gingiva", "3delta tray": "other", "bjm uni-p crown": "crown",
}


def _asiga_vendor(name: str) -> str:
    low = name.lower()
    if low.startswith("3delta"):
        return "DeltaMed"
    if low.startswith("bjm"):
        return "BJM LAB"
    return "Pacdent" if low.startswith(("rodin", "pacdent")) else "FGM" if low.startswith("voxelprint") else "Asiga"


def _asiga_short(name: str) -> str:
    """'Rodin Titan with Cure Settings_006' -> 'Rodin Titan'; 'Asiga DentaFORM Beige' -> 'DentaFORM Beige'."""
    short = re.sub(r"(?i)\s+with cure settings", "", name)
    short = re.sub(r"_\d{3}$", "", short).strip()
    short = re.sub(r"(?i)^pacdent\s+", "Rodin ", short)
    return short[6:] if short.startswith("Asiga ") else short


def _asiga_resin_type(name: str) -> str:
    low = name.lower().replace("asiga ", "")
    return next((t for k, t in ASIGA_RESIN_TYPES.items() if low.startswith(k)), "other")


def _asiga_materials() -> dict:
    """A resin for every Asiga template (asiga_build: bundled, or imported from a build downloaded from the
    printer), linked to the Asiga printers of its model - what the resin list shows on them. Its values name
    the template (``asiga_material``) and show its exposures; the build itself takes them from the template."""
    roots = [os.path.join(USER_DIR, "asiga"), os.path.join(BUILTIN_DIR, "asiga")]
    stamp = []
    for r in roots:
        try:
            for model in sorted(os.listdir(r)):
                d = os.path.join(r, model)
                stamp.append((d, os.path.getmtime(d), tuple(sorted(os.listdir(d)))))
        except OSError:
            continue
    stamp = tuple(stamp)
    if _ASIGA_CACHE[0] == stamp:
        return dict(_ASIGA_CACHE[1])
    out = {}
    try:
        from . import asiga_build
        printers = _load(os.path.join(BUILTIN_DIR, "printers.json"))
        models = {}
        for pid, prof in printers.items():
            m = (prof.get("values") or {}).get("asiga_model")
            if m:
                models.setdefault(m, []).append(pid)
        for model, pids in models.items():
            checked = list(asiga_build.templates(model))
            for name in checked + sorted(asiga_build.calculated_materials(model)):
                try:
                    tpl = asiga_build.load_template(model, name)
                except (LookupError, ValueError, OSError):
                    continue
                burn, normal = tpl["burn_in"] or tpl["normal"], tpl["normal"]
                vals = {"material_name": name, "asiga_material": name,
                        "exposure_time": float(normal["Curing"].get("Exposure Time", 0) or 0),
                        "bottom_exposure_time": float(burn["Curing"].get("Exposure Time", 0) or 0),
                        "bottom_layers": int(float(burn["General"].get("Slice Count", 2) or 2)) if tpl["burn_in"] else 0}
                slug = "".join(ch if ch.isalnum() else "_" for ch in f"{model}_{name}".lower())
                short = _asiga_short(name)                                   # shown after "Asiga ·": not twice
                entry = {"name": name, "name_he": short, "name_en": short, "vendor": _asiga_vendor(name),
                         "technology": "sla",
                         "family": "dental", "resin_type": _asiga_resin_type(name),
                         "processes": ["dlp"], "printers": list(pids), "printers_only": True, "values": vals}
                if tpl.get("calculated") and name not in asiga_build.VERIFIED.get(model, ()):
                    # worked out from Asiga's material file as Composer does it (checked on DentaFORM Beige),
                    # not yet against a Composer build of this material: said so in the list
                    entry.update({"name_he": f"{short} (מחושב)", "name_en": f"{short} (calculated)",
                                  "calculated": True,
                                  "note": "Worked out from Asiga's material file as Composer does (checked on "
                                          "DentaFORM Beige); not yet compared with a Composer build of this "
                                          "material - make a test print first, or import a build of it."})
                out["asigabuild_" + slug] = entry
    except Exception:
        out = {}
    _ASIGA_CACHE[0], _ASIGA_CACHE[1] = stamp, out
    return dict(out)


# the names two resin qualities had before they were written in microns: a copy the user saved then still carries its
# old one, and showed "Fast (0.10)" beside "Fine (32 µm)" (Benny 31.12). A name the user gave stays.
OLD_QUALITY_NAMES = {"sla_fast": ("Fast (0.10)",), "sla_normal": ("Normal (0.05)",)}


def load(kind: str) -> dict:
    """All profiles of a kind; user profiles (marked ``user``) override built-in ones."""
    assert kind in KINDS
    out = _load(os.path.join(BUILTIN_DIR, f"{kind}.json"))
    for pid, prof in _builtin_extras(kind).items():
        out.setdefault(pid, prof)
    if kind == "materials":
        for pid, prof in _asiga_materials().items():
            out.setdefault(pid, prof)
    for pid, prof in _load(os.path.join(USER_DIR, f"{kind}.json")).items():
        prof["user"] = True
        if kind == "qualities" and pid in out and prof.get("name") in OLD_QUALITY_NAMES.get(pid, ()):
            del prof["name"]
            prof.update({k: v for k, v in out[pid].items() if k.startswith("name")})
        out[pid] = prof
    return out


def technology_of(profile: dict) -> str:
    return profile.get("technology") or profile.get("values", {}).get("technology", "fdm")


def process_of(printer: dict) -> str:
    """Photopolymer process of a printer profile: lcd, dlp, laser or polyjet."""
    return printer.get("values", {}).get("sla_process", "lcd")


def for_technology(kind: str, technology: str, process: str | None = None) -> dict:
    """Profiles for a technology; with ``process``, only those meant for it (profiles without a list fit all)."""
    return {k: v for k, v in load(kind).items() if technology_of(v) == technology
            and (process is None or technology != "sla" or process in v.get("processes", [process]))}


# Phrozen's libraries that are not for dental work: not offered on Phrozen's dental printers, where Phrozen
# Dental's own resins (and the dental makers') are the ones to print with
NON_DENTAL_VENDORS = {"Phrozen", "Phrozen Engineering"}


def is_dental_printer(printer: dict | None) -> bool:
    return bool(printer) and "(dental)" in str(printer.get("name") or "").lower()


def hidden_on(printer_id: str | None, material: dict, printer: dict | None = None) -> bool:
    """A resin left out of the list on this printer. On a Phrozen dental printer the list holds only resins made
    for it - each with its own values for this printer (the dental makers', Phrozen Dental's) or a dental
    starting point linked to it: Phrozen's consumer / engineering resins and any resin not made for this
    printer (consumer makers', generic ones, with general values) are left out. The lab's own resins are always
    shown. A list of resins gives the ``printer``'s profile itself: read here, the printer files were read again
    for every resin."""
    if material.get("user"):
        return False
    if printer is None:
        printer = load("printers").get(printer_id or "")
    if printer and (printer.get("values") or {}).get("sla_format") == "asiga":
        # an Asiga printer prints with Asiga's own materials (their signed files go into the build): only those
        return not (material.get("values") or {}).get("asiga_material")
    if printer and str(printer.get("vendor") or "").lower() == "formlabs":
        # a Formlabs printer takes only Formlabs' own cartridges (PreForm prepares the job): only those
        return str(material.get("vendor") or "").lower() != "formlabs"
    if printer and str(printer.get("vendor") or "").lower() == "piocreat":
        # its two light sources and short exposures are set resin by resin: only the ones with values for it
        return printer_id not in material.get("printers", [])
    if not (is_dental_printer(printer) and str(printer.get("vendor") or "").lower().startswith("phrozen")):
        return False
    return material.get("vendor") in NON_DENTAL_VENDORS or printer_id not in material.get("printers", [])


def display_name(profile: dict, lang: str = "en") -> str:
    return (profile.get(f"name_{lang}") or profile.get("name") or profile.get("name_en")
            or profile.get("name_he") or "?")


def _user_path(kind: str) -> str:
    return os.path.join(USER_DIR, f"{kind}.json")


def builtin_ids(kind: str) -> set:
    return set(_load(os.path.join(BUILTIN_DIR, f"{kind}.json"))) | set(_builtin_extras(kind))


def user_profile_ids(kind: str) -> list[str]:
    """Ids of every profile the user made or edited (the ones kept in the user file) - what 'Export all' sends.
    Built-in profiles are left out: they are already on every install, so exporting them would only duplicate."""
    return [pid for pid, prof in load(kind).items() if prof.get("user")]


def builtin(kind: str, pid: str | None) -> dict | None:
    """The shipped (original) profile, ignoring any user change saved under the same id."""
    if not pid:
        return None
    prof = _load(os.path.join(BUILTIN_DIR, f"{kind}.json")).get(pid)
    return prof if prof is not None else _builtin_extras(kind).get(pid)


def profile_keys(kind: str, pid: str | None) -> set:
    """Every setting a profile controls: its values plus, for resins, the keys of its per-printer layer table."""
    keys: set = set()
    for prof in (load(kind).get(pid or ""), builtin(kind, pid)):
        if not prof:
            continue
        keys |= set(prof.get("values", {}))
        for layers in prof.get("layer_table", {}).values():
            for modes in layers.values():
                for row in modes.values():
                    keys |= set(row)
    keys.discard("technology")
    return keys


def is_modified(kind: str, pid: str | None) -> bool:
    """A shipped profile the user changed and saved under its own id."""
    return bool(pid) and builtin(kind, pid) is not None and pid in _load(_user_path(kind))


def restore_default(kind: str, pid: str | None) -> bool:
    """Bring a shipped profile back to its original values (drops the user's saved changes). True if one was dropped."""
    if not is_modified(kind, pid):
        return False
    delete_user_profile(kind, pid)
    return True


def new_id(kind: str, name: str) -> str:
    base = "user_" + (re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "profile")
    existing = load(kind)
    pid, n = base, 2
    while pid in existing:
        pid, n = f"{base}_{n}", n + 1
    return pid


def save_user_profile(kind: str, name: str, values: dict, technology: str, pid: str | None = None,
                      vendor: str = "User") -> str:
    """Store (or overwrite) a user profile and return its id. Saving under a built-in id overrides it."""
    os.makedirs(USER_DIR, exist_ok=True)
    data = _load(_user_path(kind))
    pid = pid or new_id(kind, name)
    clean = {k: v for k, v in values.items() if k in SCHEMA_BY_KEY}
    clean["technology"] = technology
    entry = {"name": name, "vendor": vendor or "User", "technology": technology, "values": clean}
    existing = load(kind).get(pid, {})
    for k, v in existing.items():      # keep what the editor does not show (plates, per-printer layer table, links)
        if k not in entry and k not in ("user", "user_keys") and not k.startswith("name"):
            entry[k] = v
    if entry.get("layer_table"):
        # the per-printer table normally sets exposure and motion; values the user changed from the original win
        orig = (builtin(kind, pid) or {}).get("values", {})
        entry["user_keys"] = sorted(k for k, v in clean.items() if k != "technology" and orig.get(k) != v)
    data[pid] = entry
    _save_json(_user_path(kind), data)
    return pid


def plates(printer_id: str) -> list[dict]:
    """Build plates of a printer: manufacturer plates from the profile plus ones the user added."""
    prof = load("printers").get(printer_id, {})
    return list(prof.get("plates", []))


def add_plate(printer_id: str, name: str, width: float, depth: float, offset_x: float = 0.0, offset_y: float = 0.0) -> None:
    """Store an extra plate size for a printer (in the user's copy of the profile)."""
    os.makedirs(USER_DIR, exist_ok=True)
    data = _load(_user_path("printers"))
    entry = data.get(printer_id) or dict(load("printers").get(printer_id, {}))
    entry.pop("user", None)
    entry.setdefault("values", {})
    entry["plates"] = [p for p in entry.get("plates", []) if p.get("name") != name] + [
        {"name": name, "width": float(width), "depth": float(depth), "offset_x": float(offset_x), "offset_y": float(offset_y), "user": True}]
    data[printer_id] = entry
    _save_json(_user_path("printers"), data)


def delete_user_profile(kind: str, pid: str) -> None:
    """Remove a user profile (for a built-in id this restores the original)."""
    data = _load(_user_path(kind))
    if pid in data:
        del data[pid]
        _save_json(_user_path(kind), data)


def export_profiles(kind: str, pids: list[str], path: str) -> None:
    profiles = load(kind)
    out = {pid: {k: v for k, v in profiles[pid].items() if k != "user"} for pid in pids if pid in profiles}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"unislicer_profiles": kind, "profiles": out}, fh, indent=2, ensure_ascii=False)


def import_profiles(kind: str, path: str) -> list[str]:
    """Add profiles from a file written by :func:`export_profiles`. Returns the new ids."""
    with open(path, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    if doc.get("unislicer_profiles") not in (kind, None):
        raise ValueError(f"This file contains {doc.get('unislicer_profiles')} profiles")
    added = []
    for prof in doc.get("profiles", {}).values():
        values = prof.get("values", {})
        added.append(save_user_profile(kind, prof.get("name", "Imported"), values, technology_of(prof),
                                       vendor=prof.get("vendor", "Imported")))
    return added


def import_phrozen_ds(path: str) -> dict:
    """A Phrozen DS Slicer export (*.xml - all resins, or one) into the resin library: resins not here yet are
    added, ones whose values differ are updated (an update over a built-in one is kept as the user's copy),
    the same ones are left alone. Returns counts and names for the report."""
    import xml.etree.ElementTree as ET
    from . import phrozen_ds
    _geometry, materials, info = phrozen_ds.convert(path)
    have = load("materials")
    data = _load(_user_path("materials"))
    added, updated, same = [], [], 0
    for rid, prof in materials.items():
        old = have.get(rid)
        if old is not None and json.dumps({k: old.get(k) for k in prof}, sort_keys=True) == json.dumps(prof, sort_keys=True):
            same += 1
            continue
        data[rid] = prof
        (updated if old is not None else added).append(f"{prof['vendor']} {prof['name']}")
    if added or updated:
        os.makedirs(USER_DIR, exist_ok=True)
        _save_json(_user_path("materials"), data)
    names = {(e.findtext("PrinterName") or "").strip() for e in ET.parse(path).getroot().iter("ResinConfig")}
    return {"version": info.get("version", ""), "resins": len(materials), "added": added, "updated": updated,
            "same": same, "other_printers": sorted(n for n in names if n and n not in phrozen_ds.PRINTERS)}


def asiga_entry(path: str, printers=None, exposure_005: float | None = None,
                calibrated_on: str | None = None) -> tuple[str, dict, dict]:
    """An Asiga Composer material file converted for these Phrozen printers (see asiga_import), not saved:
    (id, library entry, the converter's profile with its report)."""
    from . import asiga_import
    asiga = asiga_import.parse(path)
    mats = load("materials")
    reference = mats.get(asiga_import.REFERENCE_RESIN) or mats.get(asiga_import.FALLBACK_RESIN) or {}
    have = set(reference.get("layer_table", {}))
    printers = [p for p in (printers or asiga_import.DEFAULT_PRINTERS) if p in have]
    prof = asiga_import.to_material(asiga, printers, reference, exposure_005, calibrated_on)
    pid = "asiga_" + (re.sub(r"[^a-z0-9]+", "_", asiga["name"].lower()).strip("_") or "material")
    entry = {k: v for k, v in prof.items() if k not in ("report", "calibrated")}
    entry["values"] = {k: v for k, v in prof["values"].items() if k in SCHEMA_BY_KEY}
    entry["values"]["technology"] = "sla"
    return pid, entry, prof


def import_asiga(path: str, printers=None, exposure_005: float | None = None,
                 calibrated_on: str | None = None) -> tuple[str, dict]:
    """An Asiga Composer material file as a resin for these Phrozen printers (see asiga_import). Importing the
    same material again (say with the exposure an exposure test found) replaces it. Returns (id, profile)."""
    pid, entry, prof = asiga_entry(path, printers, exposure_005, calibrated_on)
    os.makedirs(USER_DIR, exist_ok=True)
    data = _load(_user_path("materials"))
    data[pid] = entry
    _save_json(_user_path("materials"), data)
    return pid, prof


def _support_raft_key(key: str) -> bool:
    """Support / raft geometry belongs to the printer profile - not to a resin or a layer-height quality. A
    value wrongly saved into a material or quality (e.g. an old learned default) is ignored, so the printer's
    own default stands."""
    from .settings import SCHEMA_BY_KEY
    s = SCHEMA_BY_KEY.get(key)
    return bool(s and s.category in ("support", "raft"))


FAST_KEYS = ("lift_speed", "bottom_lift_speed", "retract_speed", "bottom_retract_speed")
_FAST_RATIOS: dict = {}


def fast_ratios(printer: str) -> dict:
    """How Fast differs from Stable on this printer, learned from the printer maker's own resin tables (Phrozen
    DS Slicer, 171 resins): the same exposure, waits and lift height - only the motion is faster (lift x3,
    retract x2.5 on the XL 4K Plus, CS+, Lumii; x1.2 / x1.5 on the LS+). {} for a printer with no such data."""
    if printer in _FAST_RATIOS:
        return _FAST_RATIOS[printer]
    import statistics
    got: dict = {k: [] for k in FAST_KEYS}
    for prof in load("materials").values():
        for row in ((prof.get("layer_table") or {}).get(printer) or {}).values():
            st, fa = row.get("stable") or {}, row.get("fast") or {}
            for k in FAST_KEYS:
                if isinstance(st.get(k), (int, float)) and st.get(k) and isinstance(fa.get(k), (int, float)):
                    got[k].append(fa[k] / st[k])
    out = {k: statistics.median(v) for k, v in got.items() if len(v) >= 5}
    _FAST_RATIOS[printer] = out
    return out


def _apply_fast(cfg: Config, printer: str, keep: set) -> None:
    """Fast mode for a resin without its own Stable / Fast table (one made in UniSlicer, say): the motion as
    the printer's maker speeds it up for Fast; the exposure is not changed. (The mode switch did nothing for
    such a resin.) Values set by hand stay."""
    for k, r in fast_ratios(printer).items():
        if k in keep or k not in cfg.values:
            continue
        s = SCHEMA_BY_KEY.get(k)
        v = float(cfg[k]) * r
        if s is not None and s.maximum is not None:
            v = min(v, float(s.maximum))
        cfg.values[k] = round(v, 1)


def apply_layer_table(cfg: Config, printer: str | None, material: str | None, overrides: dict | None = None) -> Config:
    """Resins with a per-printer table (e.g. Phrozen DS Slicer profiles): take the row for this printer, the
    layer height nearest to the chosen one and the Stable / Fast mode. Values the user set stay as they are."""
    if not material or not printer:
        return cfg
    prof = load("materials").get(material)
    table = (prof or {}).get("layer_table", {}).get(printer)
    if not table:
        if cfg.get("exposure_mode") == "fast":
            _apply_fast(cfg, printer, set(overrides or {}) | set((prof or {}).get("user_keys", [])))
        return cfg
    want = float(cfg["sla_layer_height"])
    key = min(table, key=lambda k: abs(float(k) - want))
    modes = table[key]
    row = modes.get(cfg["exposure_mode"]) or modes.get("stable") or next(iter(modes.values()))
    keep = set(overrides or {}) | set(prof.get("user_keys", []))
    cfg.update({k: v for k, v in row.items()
                if k not in keep and k != "sla_layer_height" and not _support_raft_key(k)})
    cfg.values["sla_layer_height"] = want if "sla_layer_height" in keep or abs(float(key) - want) > 1e-6 else float(key)
    return cfg


def build_config(printer: str | None = None, material: str | None = None, quality: str | None = None,
                 overrides: dict | None = None) -> Config:
    cfg = Config()
    for kind, pid in (("printers", printer), ("materials", material), ("qualities", quality)):
        if not pid:
            continue
        profs = load(kind)
        if pid not in profs:
            raise KeyError(f"Unknown {kind[:-1]} profile '{pid}'. Available: {', '.join(sorted(profs))}")
        vals = profs[pid].get("values", {})
        if kind != "printers":            # support / raft geometry belongs to the printer, not the resin or quality
            vals = {k: v for k, v in vals.items() if not _support_raft_key(k)}
        # the model type is never a profile's: Automatic (by file name) unless chosen for a plate or a model
        vals = {k: v for k, v in vals.items() if k != "sla_model_type"}
        cfg.update(vals)
    if overrides:
        cfg.update(overrides)
    cfg.values["_raft_chosen"] = bool(overrides and "sla_raft_type" in overrides)   # see settings.TYPE_RAFT
    cfg.values["_user_keys"] = tuple(sorted(overrides)) if overrides else ()   # set by hand: win over a model type
    return apply_layer_table(cfg, printer, material, overrides)
