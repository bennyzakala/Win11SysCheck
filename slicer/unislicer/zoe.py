"""Jobs from ZOE (the lab's production system): read the day's ``manifest.json`` that ZOE writes next to the
day's design folders, pick the cases to print in resin, check the files, plan how many fit on the plate, and
write back - only into UniSlicer's own folder - which cases were loaded / sent, for ZOE to show.

Agreed with ZOE's side (2026-12-09): plain files on the office network, no cloud, no passwords, no patient
names. ZOE writes only the manifest; UniSlicer writes only ``<status root>\\<DDMMYYYY>\\<COMPUTER>.json``
(each computer its own file, written atomically) and never anything inside the production folders."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re

from . import history

DEFAULT_ROOT = r"\\mainserver\K\SLM_PRODUCTION\Dropbox\Design Finish"
DEFAULT_STATUS = r"\\mainserver\K\_unislicer\status"
MANIFEST = "manifest.json"
VERSION = 1
PRINTABLE_EXT = (".stl", ".obj", ".3mf", ".ply")
DIE_KINDS = ("die", "modeldie")
SIZE_CLASSES = ("units_or_bridge_up_to_4", "half_jaw", "full_jaw", "unknown")


class ZoeError(Exception):
    """``str(e)`` is a short code: "missing" (no manifest for that day yet), "unreadable", "bad", "version"."""


def day_name(day: _dt.date) -> str:
    return day.strftime("%d%m%Y")


def day_folder(root: str, day: _dt.date) -> str:
    return os.path.join(root, day_name(day))


def read_manifest(root: str, day: _dt.date) -> dict:
    path = os.path.join(day_folder(root, day), MANIFEST)
    if not os.path.exists(path):
        raise ZoeError("missing")
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except OSError:
        raise ZoeError("unreadable")
    except ValueError:
        raise ZoeError("bad")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise ZoeError("bad")
    try:
        if int(data.get("version", 0)) > VERSION:
            raise ZoeError("version")
    except (TypeError, ValueError):
        raise ZoeError("bad")
    return data


def department_key(name: str) -> str:
    """"PROTEZ 09.12" -> "PROTEZ": ZOE dates some department folders; they are known by how they start."""
    return re.sub(r"\s+\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?$", "", (name or "").strip()).strip()


def resin_departments(manifest: dict) -> list[str]:
    """The departments printed in resin, by their short name, in ZOE's order. A department ZOE does not mark
    is not (ZOE's rule: an unknown folder is false until the lab decides)."""
    out = []
    for d in manifest.get("departments") or []:
        if isinstance(d, dict) and d.get("printable_on_resin") is True:
            key = department_key(d.get("name", ""))
            if key and key not in out:
                out.append(key)
    return out


def _stem(path: str) -> str:
    return os.path.splitext(os.path.basename(path or ""))[0]


def _printable(part: dict) -> bool:
    path = part.get("path") or ""
    return (part.get("printable", True) is not False and not part.get("broken") and not part.get("superseded")
            and os.path.splitext(path)[1].lower() in PRINTABLE_EXT)


def job_rows(manifest: dict) -> list[dict]:
    """One row per case of the manifest, ready for the window: what to print, and why a case needs a look.
    ``warnings`` codes: "broken" (an empty or damaged file), "ambiguous" (two versions of a part - choose),
    "no_fixed" (a model / antagonist that did not pass Design Gate), "none" (nothing printable)."""
    resin = set(resin_departments(manifest))
    rows = []
    for job in manifest.get("jobs") or []:
        if not isinstance(job, dict):
            continue
        dept = department_key(job.get("department", ""))
        parts = [p for p in job.get("parts") or [] if isinstance(p, dict) and p.get("path")]
        stems = {_stem(p["path"]).lower() for p in parts}
        to_print, skipped, warnings = [], [], []
        for p in parts:
            stem = _stem(p["path"]).lower()
            if not p.get("fixed") and stem + "_fixed" in stems:
                continue                         # the original next to its Design Gate copy: print the copy
            (to_print if _printable(p) else skipped).append(p)
            if p.get("broken"):
                warnings.append("broken")
            if p.get("ambiguous"):
                warnings.append("ambiguous")
            if p.get("kind") in ("model", "antag") and p.get("fixed") is False and _printable(p):
                warnings.append("no_fixed")
        if not to_print:
            warnings.append("none")
        teeth = [int(t) for t in job.get("teeth") or [] if str(t).isdigit()]
        if not teeth:
            teeth = sorted({int(p["tooth"]) for p in to_print if str(p.get("tooth", "")).isdigit()})
        size = job.get("size_class") if job.get("size_class") in SIZE_CLASSES else "unknown"
        rows.append({"sod": str(job.get("sod") or ""), "department": dept, "resin": dept in resin,
                     "teeth": teeth, "size_class": size, "status": str(job.get("status") or ""),
                     "parts": to_print, "skipped": skipped, "warnings": list(dict.fromkeys(warnings)),
                     "printer_hint": str(job.get("printer_hint") or "")})
    return rows


def parts_summary(parts: list[dict]) -> dict:
    """{kind: count} of the parts to print, for the window's "parts" column."""
    out = {}
    for p in parts:
        k = p.get("kind") or "other"
        out[k] = out.get(k, 0) + 1
    return out


def check_part(part: dict) -> str:
    """"" when the file on the server is the one ZOE listed; else "missing", "size" or "sha256"."""
    path = part.get("path") or ""
    try:
        size = os.path.getsize(path)
    except OSError:
        return "missing"
    if part.get("size") is not None and int(part["size"]) != size:
        return "size"
    if size == 0:
        return "size"
    want = (part.get("sha256") or "").lower()
    if want:
        h = hashlib.sha256()
        try:
            with open(path, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    h.update(block)
        except OSError:
            return "missing"
        if h.hexdigest() != want:
            return "sha256"
    return ""


# ---- what UniSlicer writes back --------------------------------------------------------------------------

def status_file(status_root: str, day: _dt.date, pc: str = "") -> str:
    return os.path.join(status_root, day_name(day), f"{pc or history.computer()}.json")


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(status_root: str, day: _dt.date, entries: list[dict], now: _dt.datetime | None = None) -> bool:
    """Add / replace this computer's entries (by case) in its own status file of that day, written
    atomically (a temporary file, then renamed). Never raises: False when the folder cannot be reached."""
    try:
        now = now or _dt.datetime.now()
        path = status_file(status_root, day)
        data = _read_json(path)
        jobs = {j.get("sod"): j for j in data.get("jobs") or [] if isinstance(j, dict) and j.get("sod")}
        for e in entries:
            if e.get("sod"):
                jobs[e["sod"]] = {**jobs.get(e["sod"], {}), **e, "at": e.get("at") or now.isoformat(timespec="seconds")}
        out = {"version": VERSION, "computer": history.computer(), "user": history.user(),
               "written_at": now.isoformat(timespec="seconds"), "jobs": list(jobs.values())}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def read_status(status_root: str, day: _dt.date) -> dict:
    """{case: entry} from every computer's file of that day; the latest entry of a case wins."""
    folder = os.path.join(status_root, day_name(day))
    out = {}
    try:
        names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".json"))
    except OSError:
        return out
    for n in names:
        for j in _read_json(os.path.join(folder, n)).get("jobs") or []:
            if isinstance(j, dict) and j.get("sod"):
                if j["sod"] not in out or str(j.get("at", "")) >= str(out[j["sod"]].get("at", "")):
                    out[j["sod"]] = j
    return out


# ---- how many fit ----------------------------------------------------------------------------------------

def plan_plates(groups: list, plate, options, allow_split: bool = False, max_plates: int = 0) -> list[dict]:
    """Share the chosen cases out over plates. ``groups`` = [(case, [(SceneObject, kind), ...])], biggest
    first is best. A case stays on one plate; with ``allow_split`` its dies may go to a later plate when the
    case does not fit whole. Returns [{"cases": [case...], "objects": [...], "split": [case...]}]; a case too
    big for an empty plate gets a plate of its own with "too_big"."""
    from . import layout

    def fits(objs) -> bool:
        return not layout.auto_layout(objs, plate, options)

    pending = [(c, list(items)) for c, items in groups if items]
    plates = []
    while pending and (not max_plates or len(plates) < max_plates):
        cur = {"cases": [], "objects": [], "split": []}
        rest = []
        for case, items in pending:
            objs = [o for o, _ in items]
            if fits(cur["objects"] + objs):
                cur["cases"].append(case)
                cur["objects"] += objs
                continue
            if allow_split:
                main = [(o, k) for o, k in items if k not in DIE_KINDS]
                dies = [(o, k) for o, k in items if k in DIE_KINDS]
                if main and dies and fits(cur["objects"] + [o for o, _ in main]):
                    cur["cases"].append(case)
                    cur["objects"] += [o for o, _ in main]
                    cur["split"].append(case)
                    rest.append((case, dies))
                    continue
            rest.append((case, items))
        if not cur["cases"]:                  # the first case left does not fit even on an empty plate
            case, items = rest.pop(0)
            cur = {"cases": [case], "objects": [o for o, _ in items], "split": [], "too_big": True}
        plates.append(cur)
        pending = rest
    if pending:
        plates.append({"cases": [c for c, _ in pending], "objects": [], "split": [], "later": True})
    return plates
