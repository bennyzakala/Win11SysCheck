"""Every plate that was sent, kept for three months (proposal 1, stage 2; Benny 24.12), so a case that failed can be
printed again from the very models, supports and settings that were sent - next to the lab's shared print log, in
``<shared folder>\\sent\\<YYYY-MM>\\<plate>.unislicer`` (an ordinary project file) with ``<plate>.json`` beside it:
which part belongs to which case. Never inside the production folders. The print file itself is kept too, with its
checksum, so the whole plate can be printed again exactly, without slicing it anew.

A print log kept only on this computer has its plates in ~/.unislicer/sent, without the print files (its own disk is
not filled with them). A plate made only as a print file is kept as well, so "Print again" works for it too (Benny 25.12).

A plate whose folder cannot be reached waits in ~/.unislicer/sent_waiting and moves later. Only copies this computer
made are ever deleted, by the date in their own name; the print log itself is kept for ever."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import threading

from . import history, project

KEEP_DAYS = 92
WAITING = os.path.join(os.path.expanduser("~"), ".unislicer", "sent_waiting")
WAIT_MAX = 30                  # plates kept on this computer while the lab's folder is away; the oldest go first
PRINT_FILES = ("sl1", "ctb", "goo", "prz", "cxdlpv4", "slc", "cli", "3mf", "zip", "form")     # .form: a Formlabs plate as PreForm made it
_NAME = re.compile(r"^P-(\d{6})-\d{6}-(.+)\.(unislicer|json|" + "|".join((*PRINT_FILES, "view")) + ")$")
_lock = threading.Lock()


def root(log_folder: str) -> str:
    """The lab's folder of kept plates for a print log folder; "" for a log kept only on this computer (local_root)."""
    if not log_folder or os.path.normcase(os.path.abspath(log_folder)) == os.path.normcase(os.path.abspath(history.LOCAL_DIR)):
        return ""
    return os.path.join(os.path.dirname(os.path.normpath(log_folder)), "sent")


def local_root() -> str:
    """Where a computer without a shared log folder keeps its plates."""
    return os.path.join(os.path.dirname(history.LOCAL_DIR), "sent")


def _month(plate: str) -> str:
    m = re.match(r"P-(\d{2})(\d{2})\d{2}-", plate)
    return f"20{m[1]}-{m[2]}" if m else "other"


def _sum(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _write(folder: str, plate: str, objects: list, state: dict, parts: list, printed: dict | None = None) -> None:
    os.makedirs(folder, exist_ok=True)
    base = os.path.join(folder, plate)
    project.save(base + ".unislicer", objects, state)
    try:
        from . import plate_views
        plate_views.write(base + ".view", objects, parts)
    except Exception:                                    # no picture in the print history; the plate is kept all the same
        pass
    note = {"version": 1, "plate": plate, "parts": parts}
    ext = os.path.splitext(printed["path"])[1].lower() if printed else ""
    if ext[1:] in PRINT_FILES:
        try:
            shutil.copyfile(printed["path"], base + ext + ".tmp")
            os.replace(base + ext + ".tmp", base + ext)
            note["print"] = {"ext": ext, "sha256": _sum(printed["path"]),
                             **{k: v for k, v in printed.items() if k != "path"}}
        except OSError:                                  # no room for it: the models are kept all the same
            pass
    with open(base + ".json.tmp", "w", encoding="utf-8") as fh:
        json.dump(note, fh, ensure_ascii=False, indent=1)
    os.replace(base + ".json.tmp", base + ".json")       # last: a plate with its .json is whole


def keep(where: str, plate: str, objects: list, state: dict, parts: list, today: _dt.date | None = None,
         printed: dict | None = None) -> str:
    """Keep one sent plate; the folder it went to ("" when it could not be kept). ``objects`` are copies made when it
    was sent, ``parts`` = [{"name", "case", "teeth", "day", "path"}] in their order. ``printed`` = the print file: {"path",
    "name" (on the printer), "time_s"...}. No ``where`` = this computer's own folder, without the print file. Runs on a
    thread; never raises."""
    if not plate:
        return ""
    if not where:
        where, printed = local_root(), None
    with _lock:
        for folder in (os.path.join(where, _month(plate)), WAITING):
            try:
                _write(folder, plate, objects, state, parts, printed)
                break
            except Exception:
                folder = ""
        try:
            if folder == WAITING:
                _trim_waiting()
            elif folder:
                if where != local_root():                # what waits for the lab's folder stays waiting for it
                    _move_waiting(where)
                clean(where, today)
        except Exception:
            pass
        return folder


def _trim_waiting() -> None:
    plates = sorted(n[:-5] for n in os.listdir(WAITING) if n.endswith(".json") and _NAME.match(n))
    for p in plates[:-WAIT_MAX]:
        _remove(WAITING, p)


def _move_waiting(where: str) -> None:
    if not os.path.isdir(WAITING):
        return
    for n in sorted(os.listdir(WAITING)):
        if not n.endswith(".json") or not _NAME.match(n):
            continue
        plate = n[:-5]
        to = os.path.join(where, _month(plate))
        os.makedirs(to, exist_ok=True)
        exts = [e for e in (f".{x}" for x in (*PRINT_FILES, "view")) if os.path.exists(os.path.join(WAITING, plate + e))]
        for ext in exts + [".unislicer", ".json"]:
            tmp = os.path.join(to, plate + ext + ".tmp")
            shutil.copyfile(os.path.join(WAITING, plate + ext), tmp)
            os.replace(tmp, os.path.join(to, plate + ext))
        _remove(WAITING, plate)


def _remove(folder: str, plate: str) -> None:
    for ext in (".json", ".unislicer", *(f".{x}" for x in (*PRINT_FILES, "view"))):
        try:
            os.remove(os.path.join(folder, plate + ext))
        except OSError:
            pass


def clean(where: str, today: _dt.date | None = None) -> list:
    """Delete this computer's own copies older than KEEP_DAYS, by the date in their name. Nothing else in the
    folder is touched: another computer's plates, or a file with any other name. The plates deleted."""
    today = today or _dt.date.today()
    gone = []
    for month in sorted(os.listdir(where)):
        folder = os.path.join(where, month)
        if not re.fullmatch(r"\d{4}-\d{2}", month) or not os.path.isdir(folder):
            continue
        for n in sorted(os.listdir(folder)):
            m = _NAME.match(n)
            if not m or m[2] != history.computer():
                continue
            try:
                day = _dt.datetime.strptime(m[1], "%y%m%d").date()
            except ValueError:
                continue
            if (today - day).days > KEEP_DAYS:
                os.remove(os.path.join(folder, n))
                gone.append(n)
    return gone


def find(where: str, plate: str) -> str:
    """The kept project file of a plate, "" when there is none (sent before this version, or over three months)."""
    for folder in ([os.path.join(where, _month(plate))] if where else []) + [os.path.join(local_root(), _month(plate)), WAITING]:
        base = os.path.join(folder, plate)
        if os.path.exists(base + ".json") and os.path.exists(base + ".unislicer"):
            return base + ".unislicer"
    return ""


def whole(path: str) -> tuple[list, dict, list, dict]:
    """(every part, settings, what the note says of each, the print file's note or {}) of a kept plate."""
    objects, state = project.load(path)
    with open(path[:-len(".unislicer")] + ".json", encoding="utf-8") as fh:
        note = json.load(fh)
    return objects, state, note["parts"], note.get("print") or {}


def print_note(path: str) -> dict:
    """The kept print file's note ({"name", "ext", "time_s", ...}), {} when only the models were kept."""
    base = path[:-len(".unislicer")]
    try:
        with open(base + ".json", encoding="utf-8") as fh:
            note = json.load(fh).get("print") or {}
        return note if note and os.path.exists(base + note["ext"]) else {}
    except (OSError, ValueError, KeyError):
        return {}


def fetch_print(path: str, to: str) -> None:
    """The kept print file copied to ``to`` and checked: a file that is not the one sent then is refused."""
    base, note = path[:-len(".unislicer")], print_note(path)
    if not note:
        raise OSError("no print file")
    shutil.copyfile(base + note["ext"], to)
    if _sum(to) != note.get("sha256"):
        raise OSError("the kept file changed")


def take(path: str, jobs: list) -> tuple[list, dict]:
    """([(part, what the note beside it says)], settings) of the ``jobs`` (print log rows) on a kept plate: every part
    of their cases, and the plate's cutters (they cut these models too). A job with "only" = [0, 2...]: just these of its
    models, counted as the print history's 3D window shows them (plate_views)."""
    objects, state = project.load(path)
    with open(path[:-len(".unislicer")] + ".json", encoding="utf-8") as fh:
        parts = json.load(fh)["parts"]
    want = {(j.get("case") or "", "" if j.get("case") else j.get("file")): j.get("only") for j in jobs}
    out, seen = [], {}
    for o, p in zip(objects, parts):
        key = (p.get("case") or "", "" if p.get("case") else os.path.basename(p.get("name", "")))
        if key not in want or o.role == "cutter" or not len(o.mesh.faces):
            continue
        n = seen[key] = seen.get(key, -1) + 1
        if want[key] is None or n in want[key]:
            out.append((o, p))
    if out:
        out += [(o, p) for o, p in zip(objects, parts) if o.role == "cutter"]
    return out, state
