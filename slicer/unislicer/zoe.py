"""Jobs from ZOE (the lab's production system): read the day's ``manifest.json`` that ZOE writes next to the
day's design folders, pick the cases to print in resin, check the files, plan how many fit on the plate, and
write back - only into UniSlicer's own folder - which cases were loaded / sent, for ZOE to show.

Agreed with ZOE's side (2026-12-09): plain files on the office network, no cloud, no passwords, no patient
names. ZOE writes only the manifest; UniSlicer writes only ``<status root>\\<DDMMYYYY>\\<COMPUTER>.json``
(each computer its own file, written atomically) and never anything inside the production folders."""
from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import json
import os
import re
import threading

from . import history

DEFAULT_ROOT = r"\\mainserver\K\SLM_PRODUCTION\Dropbox\Design Finish"
DEFAULT_STATUS = r"\\mainserver\K\_unislicer\status"
MANIFEST = "manifest.json"
VERSION = 1
PRINTABLE_EXT = (".stl", ".obj", ".3mf", ".ply")
DIE_KINDS = ("die", "modeldie")
_STATUS_LOCK = threading.RLock()      # a sent plate is told on a thread while the window may write too
_PLATES_LOCK = threading.RLock()
SIZE_CLASSES = ("units_or_bridge_up_to_4", "half_jaw", "full_jaw", "unknown")


class ZoeError(Exception):
    """``str(e)`` is a short code: "missing" (no manifest for that day yet), "unreadable", "bad", "version"."""


def day_name(day: _dt.date) -> str:
    return day.strftime("%d%m%Y")


def local_hhmm(stamp: str) -> str:
    """"HH:MM" of a manifest's written_at on this computer's clock: ZOE writes UTC ("...Z") - the window
    showed 13:36 for a list written at 15:36 Israel time. A time without a zone is shown as it is."""
    stamp = str(stamp or "")
    try:
        t = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp[11:16]
    if t.tzinfo is not None:
        t = t.astimezone()
    return t.strftime("%H:%M")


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
                     "printer_hint": str(job.get("printer_hint") or ""),
                     "box": str(job.get("box") or "").strip(),      # the lab's box (A390); the file names often lack it
                     "all_parts": [p for p in parts if _printable(p)]})
    return _unique_cases(rows)


CASE_DEPT_SEP = "/"


def _unique_cases(rows: list[dict]) -> list[dict]:
    """A case is known by its order number; one in two departments (models and a splint, answer 16) is two
    cases on the board, each known as "<SOD>/<department>" (in the status, the plan and done.json too).
    ``order`` keeps the order number itself."""
    count = {}
    for r in rows:
        count[r["sod"]] = count.get(r["sod"], 0) + 1
    seen = set()
    for r in rows:
        r["order"] = r["sod"]
        if r["sod"] and count[r["sod"]] > 1:
            key, n = f"{r['sod']}{CASE_DEPT_SEP}{r['department']}", 2
            while key in seen:
                key, n = f"{r['sod']}{CASE_DEPT_SEP}{r['department']}#{n}", n + 1
            r["sod"] = key
        seen.add(r["sod"])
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
        try:
            now = (path, size, os.stat(path).st_mtime_ns)
            got = _SUMS.get(now)
            if got is None:
                h = hashlib.sha256()
                with open(path, "rb") as fh:
                    for block in iter(lambda: fh.read(1 << 20), b""):
                        h.update(block)
                got = h.hexdigest()
                if len(_SUMS) > 5000:
                    _SUMS.clear()
                _SUMS[now] = got
        except OSError:
            return "missing"
        if got != want:
            return "sha256"
    return ""


_SUMS: dict = {}         # (path, size, time written) -> sha256: a file that did not change is not read again to check it


def check_parts(parts: list[dict]) -> list[str]:
    """``check_part`` of each, a few files at a time (24 files from the server, one after the other: 5 s)."""
    from concurrent.futures import ThreadPoolExecutor
    if len(parts) < 2:
        return [check_part(p) for p in parts]
    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(check_part, parts))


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
    with _STATUS_LOCK:
        return _write_status(status_root, day, entries, now)


def _write_status(status_root: str, day: _dt.date, entries: list[dict], now: _dt.datetime | None) -> bool:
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


def plan_file(status_root: str, day: _dt.date, pc: str = "") -> str:
    """The day's plate plan of a computer, for ZOE to read: ``<status root>\\<DDMMYYYY>\\plans\\<COMPUTER>.json``
    (a folder of its own: a reader of the status files never takes it for one)."""
    return os.path.join(status_root, day_name(day), "plans", f"{pc or history.computer()}.json")


def plan_for_zoe(plates: list, day: _dt.date, printer: str = "", printer_name: str = "", material: str = "",
                 now: _dt.datetime | None = None) -> dict:
    """What the board holds, plate by plate: its cases (whole, or which of their files) and whether the
    plate is only planned, loaded on this computer, or sent (every case sent / exported - locked)."""
    now = now or _dt.datetime.now()
    out = []
    for i, p in enumerate(plates):
        state = "sent" if p.get("locked") else "loaded" if p.get("loaded") else "planned"
        cases = []
        for case, part, items in p.get("entries") or []:
            cases.append({"sod": case, "whole": part == "all", "files": part_paths(items), "count": len(items)})
        out.append({"plate": p.get("label") or f"{i + 1}/{len(plates)}", "state": state,
                    "loaded_at": p.get("loaded", "") or "",
                    "cases": cases})
        if p.get("printer"):          # a plate with its own printer (the main window's plates, Benny 15.12)
            out[-1].update({"printer": p["printer"], "printer_name": p.get("printer_name", ""),
                            "material": p.get("material", "")})
    return {"version": VERSION, "computer": history.computer(), "user": history.user(), "day": day_name(day),
            "written_at": now.isoformat(timespec="seconds"), "printer": printer, "printer_name": printer_name,
            "material": material, "plates": out}


# ---- after the send: printed / failed / checked (proposal approved 2026-12-10) --------------------------------

DONE_STATUSES = ("sent", "exported", "printed", "checked_ok")     # nothing left to print for the case
FAILED = "print_failed"                                          # to print again: chosen again in the window
PLATES_FILE = "zoe_plates.json"          # this computer's plates sent to a printer, waiting to be seen finished
KEEP_DAYS = 4


def _plates_path(folder: str) -> str:
    return os.path.join(folder, PLATES_FILE)


def load_plates(folder: str) -> dict:
    return _read_json(_plates_path(folder))


def _save_plates(folder: str, plates: dict) -> None:
    os.makedirs(folder, exist_ok=True)
    path = _plates_path(folder)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(plates, fh, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)


def remember_plate(folder: str, plate: str, printer: str, host: str, file: str, days: dict,
                   est_s: float = 0.0, now: float | None = None) -> None:
    """A plate of ZOE's cases just sent to a printer: kept until the printer is seen finishing it.
    ``days`` = {case: DDMMYYYY} (the status file of each case's day)."""
    import time
    if not plate or not days:
        return
    now = time.time() if now is None else now
    with _PLATES_LOCK:
        plates = {k: v for k, v in load_plates(folder).items()
                  if isinstance(v, dict) and now - float(v.get("at", 0) or 0) < KEEP_DAYS * 86400}
        before = plates.get(plate) or {}         # its cases opened from files are added a moment later (tell_sent)
        plates[plate] = {"printer": printer, "host": host, "file": os.path.basename(file or ""),
                         "days": {**before.get("days", {}), **days}, "at": before.get("at", now),
                         "est_s": float(est_s or 0)}
        try:
            _save_plates(folder, plates)
        except OSError:
            pass


def _stem(name: str) -> str:
    return os.path.splitext(os.path.basename(name or ""))[0].lower()


def _failed_state(state: str) -> bool:
    """The printer's own word says the print was stopped or failed (not merely offline: that is not a result)."""
    s = (state or "").lower()
    return ("cancel" in s or "fail" in s or "error" in s or "abort" in s) and "offline" not in s


def _same_printer(rec: dict, card) -> bool:
    host, name = str(rec.get("host") or ""), str(rec.get("printer") or "").strip().lower()
    if host and host == card.where:
        return True
    if card.vendor == "Formlabs":            # the Send-to-Formlabs window names the printer by its serial
        return bool(name) and (name in card.name.lower() or name in card.key.lower())
    return bool(name) and name == (card.name or "").strip().lower()


def _plates_locked(fn):
    @functools.wraps(fn)
    def inner(*a, **k):
        with _PLATES_LOCK:
            return fn(*a, **k)
    return inner


@_plates_locked
def finished_plates(cards, folder: str, now: float | None = None) -> list[dict]:
    """The dashboard's cards (fleet.collect, after its tracker): a printer this computer sent a ZOE plate to,
    seen finishing that plate's file, gives {"plate", "status": "printed" | "print_failed", "days", "printer",
    "real_min", "note"} once; the plate is then forgotten. No printer is asked anything here: only the
    dashboard's own reading is used (the XL: one UDP status ask a minute at most, as before).
    Formlabs' PreForm Server gives no file name: its latest plate sent to that printer is the one."""
    import time
    from . import fleet
    now = time.time() if now is None else now
    plates = load_plates(folder)
    if not plates:
        return []
    out = []
    for card in cards or []:
        mine = [(k, v) for k, v in plates.items() if isinstance(v, dict) and _same_printer(v, card)]
        if not mine:
            continue
        seen_file = _stem(card.file)
        if seen_file:
            mine = [(k, v) for k, v in mine if _stem(v.get("file", "")) == seen_file]
        elif card.vendor != "Formlabs":
            continue
        if not mine:
            continue
        plate, rec = max(mine, key=lambda kv: float(kv[1].get("at", 0) or 0))
        # seen printing and now finished (the dashboard's tracker) - not the "done" of a plate before this one,
        # still waiting to be emptied when this one was sent
        ended = card.kind == fleet.DONE and now - float(rec.get("at", now)) >= 120.0
        if not ended and card.kind in (fleet.IDLE_K, fleet.ATTENTION) and seen_file:
            # UniSlicer was closed while it printed: the printer still shows that file at its end - only once
            # the print could have run (a file of the same name printed before shows "complete" at once)
            long_enough = now - float(rec.get("at", now)) >= max(600.0, 0.5 * float(rec.get("est_s", 0) or 0))
            ended = long_enough and (card.state in fleet.FINISHED or bool(card.layers and card.layer == card.layers)
                                     or _failed_state(card.state))
        if not ended:
            continue
        failed = _failed_state(card.state) or _failed_state(card.error)
        out.append({"plate": plate, "status": FAILED if failed else "printed", "days": rec.get("days", {}),
                    "printer": rec.get("printer", ""), "note": (card.state if failed else ""),
                    "real_min": round(max(0.0, now - float(rec.get("at", now))) / 60.0, 1)})
        plates.pop(plate, None)
    if out:
        try:
            _save_plates(folder, plates)
        except OSError:
            pass
    return out


@_plates_locked
def ended_plates(ended: list[dict], folder: str) -> list[dict]:
    """ZOE's plates among those whose end print_watch saw, as rows for write_results; each once. The Phrozen XL gives
    no file name, so finished_plates never knew its plates and their cases stayed "sent" (lab 24.12). An end that was
    far too early or that nobody saw is not called printed: the case stays "sent" until a person marks it."""
    plates = load_plates(folder)
    out = []
    for e in ended:
        rec = plates.get(e["plate"])
        if not isinstance(rec, dict) or e["how"] not in ("seen", "failed"):
            continue
        out.append({"plate": e["plate"], "status": FAILED if e["how"] == "failed" else "printed",
                    "days": rec.get("days", {}), "printer": rec.get("printer", ""), "note": e.get("note", ""),
                    "real_min": e.get("real_min")})
        plates.pop(e["plate"])
    if out:
        try:
            _save_plates(folder, plates)
        except OSError:
            pass
    return out


def log_results(status_root: str, jobs: list[dict], result: str, note: str = "", today: _dt.date | None = None,
                back: int = 10) -> int:
    """The print log's "ok" / "failed" on its rows (case, plate): "checked_ok" / "print_failed" for ZOE, in the
    status file of the day the case was listed in (found in the last ``back`` days' status files). A row whose
    case never came from ZOE's list is left alone."""
    today = today or _dt.date.today()
    want = {(str(j.get("case") or ""), str(j.get("plate") or "")) for j in jobs if j.get("case")}
    if not want:
        return 0
    status = "checked_ok" if result == "ok" else FAILED
    found = {}
    for k in range(back + 1):
        d = today - _dt.timedelta(days=k)
        listed = read_status(status_root, d)
        for case, plate in want:
            e = listed.get(case)
            if status != FAILED and e and e.get("status") == "loaded" and e.get("sent_parts"):
                continue                         # only some of its models went out: the case is not done
            one = e and status == FAILED and plate in (e.get("plates") or [])   # any of the plates its models were on
            if case not in found and e and (one or not plate or not e.get("plate") or e.get("plate") == plate):
                found[case] = (day_name(d), plate)
    results = [{"days": {case: day}, "status": status, "plate": plate, "note": note if status == FAILED else ""}
               for case, (day, plate) in found.items()]
    return write_results(status_root, results)


def write_results(status_root: str, results: list[dict], now: _dt.datetime | None = None) -> int:
    """Write "printed" / "print_failed" / "checked_ok" for each case, in the status file of the case's own day.
    ``results``: [{"days": {case: DDMMYYYY}, "status", "plate", "printer"?, "real_min"?, "note"?}]."""
    by_day = {}
    for r in results:
        extra = {k: r[k] for k in ("printer", "real_min", "note") if r.get(k) not in (None, "")}
        for case, day in (r.get("days") or {}).items():
            by_day.setdefault(day, []).append({"sod": case, "status": r["status"], "plate": r.get("plate", ""), **extra})
    n = 0
    for day, entries in by_day.items():
        try:
            d = _dt.datetime.strptime(str(day), "%d%m%Y").date()
        except ValueError:
            continue
        if write_status(status_root, d, entries, now):
            n += len(entries)
    return n


def write_plan(status_root: str, day: _dt.date, plates: list, printer: str = "", printer_name: str = "",
               material: str = "", now: _dt.datetime | None = None, doc: dict | None = None) -> bool:
    """Write this computer's plan of the day for ZOE (atomically, like the status). Never raises. ``doc``: the plan
    already made (``plan_for_zoe``)."""
    try:
        doc = plan_for_zoe(plates, day, printer, printer_name, material, now) if doc is None else doc
        path = plan_file(status_root, day)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return True
    except Exception:
        return False


_LATER_LOCK = threading.Lock()
_LATER: dict = {}               # what waits to be written: the last one of each kind
_LATER_THREAD: list = [None]


def write_later(key: str, work) -> None:
    """Run ``work()`` (a write to the server) on a thread, in order; of several waiting with one ``key`` only the last.
    The window stood still up to 8 s while the server was slow (27.12). Not a daemon: closing never cuts it short."""
    def run():
        while True:
            with _LATER_LOCK:
                if not _LATER:
                    _LATER_THREAD[0] = None
                    return
                k = next(iter(_LATER))
                fn = _LATER.pop(k)
            try:
                fn()
            except Exception:
                pass
    with _LATER_LOCK:
        _LATER.pop(key, None)
        _LATER[key] = work
        if _LATER_THREAD[0] is None:
            _LATER_THREAD[0] = threading.Thread(target=run, name="zoe-plan")
            _LATER_THREAD[0].start()


def wait_written(timeout: float = 60.0) -> bool:
    """Wait until what ``write_later`` got is written (tests)."""
    t = _LATER_THREAD[0]
    if t is not None:
        t.join(timeout)
    return _LATER_THREAD[0] is None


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


def listed_days(root: str) -> list[_dt.date]:
    """Every day ZOE wrote a list for, the newest first."""
    out = []
    try:
        names = [n for n in os.listdir(root) if re.fullmatch(r"\d{8}", n)]
    except OSError:
        return out
    for n in names:
        try:
            day = _dt.datetime.strptime(n, "%d%m%Y").date()
        except ValueError:
            continue
        if os.path.exists(os.path.join(root, n, MANIFEST)):
            out.append(day)
    return sorted(out, reverse=True)


def all_days(root: str, status_root: str) -> dict:
    """The lists of every day as one (Benny 27.12), the newest day first: {"rows", "status", "departments", "days",
    "failed": days whose list could not be read}. Each row knows its ``day`` and its ``case`` (as in ZOE's list of that
    day); ``sod`` is one of a kind here too: an older day's row of a case listed again later carries its date."""
    from concurrent.futures import ThreadPoolExecutor

    def read(day):
        try:
            manifest = read_manifest(root, day)
            return day, job_rows(manifest), resin_departments(manifest), read_status(status_root, day)
        except ZoeError:
            return day, None, [], {}
    out = {"rows": [], "status": {}, "departments": [], "days": [], "failed": []}
    seen = set()
    with ThreadPoolExecutor(8) as pool:
        read_days = list(pool.map(read, listed_days(root)))
    for day, rows, departments, status in read_days:
        if rows is None:
            out["failed"].append(day)
            continue
        out["days"].append(day)
        out["departments"] += [d for d in departments if d not in out["departments"]]
        for r in rows:
            r["case"], r["day"] = r["sod"], day
            if r["sod"] in seen:
                r["sod"] = f"{r['sod']} ({day:%d.%m.%Y})"
            seen.add(r["sod"])
            if r["case"] in status:
                out["status"][r["sod"]] = status[r["case"]]
            out["rows"].append(r)
    return out


# ---- cases whose files were opened from the folder, not from ZOE's list (Benny 25.12) ---------------------------

MODEL_KINDS = ("model", "modelbase", "antag", "die")
LOOK_BACK_DAYS = 10


def _part_key(path: str) -> str:
    """A part's file name as it is compared: Design Gate's copy ("_fixed", saved again "_fixed-2") is the same part.
    Only a model file's ending is cut: a name without one may hold a dot ("...36-37.46-47_Antag_fixed")."""
    name = re.split(r"[\\/]", path or "")[-1].lower()
    base, ext = os.path.splitext(name)
    return re.sub(r"_fixed(-\d+)?$", "", base if ext in PRINTABLE_EXT else name)


def _needed(row: dict) -> set:
    """What must be sent before the case is "sent". ZOE lists beside a case's models also its crown and its gingiva
    mask, which are printed in another resin or milled: they neither close the case nor hold it open."""
    models = {_part_key(p["path"]) for p in row["parts"] if p.get("kind") in MODEL_KINDS}
    if row["department"] == "MODEL":
        return models
    return {_part_key(p["path"]) for p in row["parts"]}


def leaves_open(row: dict, paths) -> bool:
    """These files of the case are not among its models (its crown, its gingiva mask): loading or printing them alone
    says nothing about the case. A case whose models were printed yesterday stood as "loaded" again, for good, when
    only its crown was loaded today (Benny 30.12)."""
    return not {_part_key(p) for p in paths} & _needed(row)


def _path_day(path: str) -> _dt.date | None:
    """The day folder (DDMMYYYY) a file was opened from."""
    for bit in reversed(re.split(r"[\\/]", path or "")[:-1]):
        if re.fullmatch(r"\d{8}", bit):
            try:
                return _dt.datetime.strptime(bit, "%d%m%Y").date()
            except ValueError:
                pass
    return None


def _back_to_sent(status_root: str, day: _dt.date, case: str, need: set) -> None:
    """A crown went out alone and its case stands as "loaded", though all its models were sent before (written by a
    version up to 809, at the crown's loading): what it was before is written again."""
    with _STATUS_LOCK:
        was = read_status(status_root, day).get(case) or {}
        if was.get("status") == "loaded" and need and need <= set(was.get("sent_parts") or []):
            write_status(status_root, day, [{
                **was, "status": "exported" if was.get("via") == "file" else "printed" if was.get("real_min") else "sent",
                "plate": (was.get("plates") or [""])[-1], "at": None}])


def tell_sent(root: str, status_root: str, files: list[str], plate: str, printer: str, via: str,
              skip=(), today: _dt.date | None = None) -> dict:
    """A plate reached a printer (or a print file) with parts not opened from ZOE's list: those whose very file is in
    her manifest are told to her too. ``files``: their paths, or names when the path is not known; ``skip``: cases
    told already. The day is the folder the file was opened from, else the newest of the last days that lists it.
    A case is "sent" once all its models went out, on however many plates; until then it is "loaded" with
    ``sent_parts`` / ``parts_of``. Returns {case: DDMMYYYY} of the cases now sent. Reads the server: on a thread."""
    today = today or _dt.date.today()
    if not files or not os.path.isdir(root):
        return {}
    days = {}

    def listed(day):
        if day not in days:
            try:
                days[day] = [r for r in job_rows(read_manifest(root, day)) if r["sod"] and r["resin"]]
            except ZoeError:
                days[day] = []
        return days[day]
    hit = {}                                                     # (day, case) -> (its row, the keys of the parts sent)
    for f in files:
        key, own = _part_key(f), _path_day(f)
        if not key:
            continue
        for day in ([own] if own else []) + [today - _dt.timedelta(days=k) for k in range(LOOK_BACK_DAYS + 1)]:
            rows = [r for r in listed(day) if any(_part_key(p["path"]) == key for p in r["all_parts"])]
            if len(rows) > 1:                                    # the same name in two departments: by its folder
                there = [r for r in rows if any(department_key(b) == r["department"]
                                                for b in re.split(r"[\\/]", f)[:-1])]
                rows = there if len(there) == 1 else []
            if rows:
                hit.setdefault((day, rows[0]["sod"]), (rows[0], set()))[1].add(key)
                break
    out = {}
    for (day, case), (row, keys) in hit.items():
        need = _needed(row)
        keys &= need
        if case in skip:
            continue
        if not keys:
            _back_to_sent(status_root, day, case, need)
            continue
        with _STATUS_LOCK:
            was = read_status(status_root, day).get(case) or {}
            have = (set(was.get("sent_parts") or []) | keys) & need
            whole = have == need
            if not whole and was.get("status") in DONE_STATUSES:
                continue                                         # done before; one of its models once more
            plates = [p for p in was.get("plates") or [] if p != plate] + [plate]
            ok = write_status(status_root, day, [{
                "sod": case, "status": ("exported" if via == "file" else "sent") if whole else "loaded",
                "plate": plate, "plates": plates, "printer": printer, "via": via,
                "sent_parts": sorted(have), "parts_of": len(need)}])
        if whole and ok:
            out[case] = day_name(day)
    return out


# ---- how many fit ----------------------------------------------------------------------------------------

CASE_COLOURS = ("#4F8CFF", "#F5B14C", "#5FD39A", "#E0679C", "#A27CF0", "#4FD0D9", "#E8805A", "#C9D36B",
                "#8FB3FF", "#F0D27A", "#9BE3C0", "#F2A3C4")


def case_colour(i: int) -> str:
    """The plate colour of the i-th case (screen only, never printed)."""
    return CASE_COLOURS[i % len(CASE_COLOURS)]


def rgb(hex_colour: str) -> tuple:
    h = hex_colour.lstrip("#")
    return tuple(int(h[k:k + 2], 16) / 255.0 for k in (0, 2, 4))


def raft_allowance(cfg: dict) -> tuple[float, float]:
    """(border, lift) in mm that supports add to a part: the raft's margin around its outline and how far it
    is raised (support height + raft). Nothing when the plate prints without supports."""
    if cfg.get("technology", "sla") != "sla" or not cfg.get("support_enable"):
        return 0.0, 0.0
    kind = str(cfg.get("sla_raft_type", "solid") or "solid")
    margin = max(0.0, float(cfg.get("sla_raft_margin", 0.0) or 0.0))
    lift = max(0.0, float(cfg.get("sla_elevation", 0.0) or 0.0))
    if kind != "none":
        lift += max(0.0, float(cfg.get("sla_raft_thickness", 0.0) or 0.0))
    border = 0.0 if kind in ("none", "tiny") else margin * 0.5 if kind == "mini" else margin
    if kind == "solid_lite":
        # it follows the outline (+0.8 mm) but bulges 2.2 mm more round a small round part of it: 3 mm, not
        # the raft margin setting it does not use (a plate arranged by it had its raft 0.7 mm past the edge)
        from .sla_supports import KNOB_BULGE, LABEL_RAFT_MARGIN
        border = max(border, KNOB_BULGE + LABEL_RAFT_MARGIN)
    return border, lift


EDGE_GAP = 0.5      # mm from the plate's edge to what is printed (the raft), Benny 14.12


def with_allowance(options, border: float):
    """Layout options that keep each part's raft on the plate: the edge margin grows by ``border``. The gap
    between parts stays the user's own (as in the main window's layout): rafts that follow the outline may
    touch between two models - Benny prints that way every day (14.12: 1 mm between models)."""
    import dataclasses
    if border <= 0:
        return options
    return dataclasses.replace(options, margin=options.margin + border)


def raft_on_plate(options, cfg: dict):
    """Layout options that keep what is printed ``options.margin`` from the plate's edge (never under
    ``EDGE_GAP``). A "solid lite" raft follows the part's outline: the layout works out how far each one really
    reaches (``raft_slack``) - 3 mm kept round every part, for a bulge most do not have, left a jaw model
    outside a plate that takes it (22.12). When parts still find no room, the edge margin goes down to
    ``EDGE_GAP``, never below. Other rafts: the raft's margin all round."""
    import dataclasses
    border = raft_allowance(cfg)[0]
    if border <= 0:
        return options
    options = dataclasses.replace(options, margin=max(options.margin, EDGE_GAP))
    out = with_allowance(options, border)
    if str(cfg.get("sla_raft_type", "") or "") == "solid_lite":
        out = dataclasses.replace(out, raft_slack=border)
    return dataclasses.replace(out, spare_margin=max(0.0, options.margin - EDGE_GAP))


def too_tall(items, lift: float, max_z: float) -> bool:
    return bool(max_z) and any(float(o.world_size()[2]) + lift > max_z + 1e-6 for o, _ in items)


def _usable_area(plate, options) -> float:
    if isinstance(plate, (tuple, list)):
        x0, y0, x1, y1 = (float(v) for v in plate[:4])
        m = options.margin - options.raft_slack - options.spare_margin
        m = m if (x1 - x0) > 2 * m and (y1 - y0) > 2 * m else 0.0
        return max(0.0, (x1 - x0 - 2 * m) * (y1 - y0 - 2 * m))
    inner = plate.buffer(-options.margin) if options.margin > 0 else plate
    return float((inner if not inner.is_empty else plate).area)


def fits(objs: list, plate, options, thorough: bool = True) -> bool:
    """Do these parts fit on one plate? A quick sum of their outlines first (too much is "no" at once), then
    rows, then true outlines turned in quarter turns, then the user's own layout (free turning, ~10-18 s
    for a full plate; ``thorough`` is kept for callers but the real layout is always tried before "no"). What
    one of them places is a plate the window can lay out too; the parts are left where it put them."""
    import dataclasses

    from . import layout
    if not objs:
        return True
    need = sum(layout.grown_area(o, layout.part_gap(o, options.spacing) / 2.0) for o in objs)
    if need > _usable_area(plate, options) * 1.02:
        return False
    if not layout.auto_layout(objs, plate, dataclasses.replace(options, strategy="box")):
        return True
    left = None
    if options.strategy != "box" and (options.strategy, options.rotation) != ("contour", "90"):
        quarter = dataclasses.replace(options, strategy="contour", rotation="90" if options.rotation == "free"
                                      else options.rotation)
        left = layout.auto_layout(objs, plate, quarter)
        if not left:
            return True
        if quarter == options:
            return False
    elif options.strategy == "box":
        return False
    # never "no room" before the real layout was tried (14.12: two cases at 40% of the plate were refused
    # although the user's own layout put every part on it)
    return not layout.auto_layout(objs, plate, options)


def part_of(items) -> str:
    """"all", or "some" when only some of the case's models were chosen: such a case is saved and loaded by its files."""
    return "some" if any(o.__dict__.get("zoe_partial") for o, _ in items) else "all"


def plan_plates(groups: list, plate, options, allow_split: bool = False, max_plates: int = 0,
                lift: float = 0.0, max_z: float = 0.0) -> list[dict]:
    """Share the chosen cases out over plates. ``groups`` = [(case, [(SceneObject, kind), ...])], biggest
    first is best. A case stays on one plate; with ``allow_split`` any of its parts (models, antagonists,
    dies) may go to a later plate when the case does not fit whole - the models first, as many as fit.
    Returns [{"cases": [case...], "objects": [...], "split": [case...], "entries": [(case, part, items)],
    "too_tall": [case...]}] (part = "all" or "some" = only these parts of the case); a case too
    big for an empty plate gets a plate of its own with "too_big". ``options`` may already leave room for
    rafts (with_allowance); a part higher than ``max_z`` once raised by ``lift`` is named in "too_tall"."""
    def fit(objs, thorough=True) -> bool:
        return fits(objs, plate, options, thorough)

    def new():
        return {"cases": [], "objects": [], "split": [], "entries": [], "too_tall": []}

    def add(cur, case, part, items):
        if case not in cur["cases"]:
            cur["cases"].append(case)
        cur["objects"] += [o for o, _ in items]
        cur["entries"].append((case, part, list(items)))
        if too_tall(items, lift, max_z) and case not in cur["too_tall"]:
            cur["too_tall"].append(case)

    pending = [(c, part_of(items), list(items)) for c, items in groups if items]
    plates = []
    while pending and (not max_plates or len(plates) < max_plates):
        cur = new()
        rest = []
        misses = 0
        for case, part, items in pending:
            objs = [o for o, _ in items]
            if misses >= 3 and cur["cases"]:  # this plate is full: three cases in a row did not fit
                rest.append((case, part, items))
                continue
            if fit(cur["objects"] + objs, False):      # quick tries only: a day of 27 cases in about a minute
                misses = 0
                add(cur, case, part, items)
                continue
            misses += 1
            rest.append((case, part, items))
        if allow_split and cur["cases"]:
            # the plate has its whole cases; the room left takes part of ONE more case (models first), the
            # rest of it goes on the next plate - never a plate of scraps of many cases
            for k, (case, part, items) in enumerate(rest[:2]):
                if len(items) < 2:
                    continue
                take, leave = [], []
                for it in sorted(items, key=lambda it: (it[1] in DIE_KINDS, -_size(it[0]))):
                    if fit(cur["objects"] + [o for o, _ in take] + [it[0]], False):
                        take.append(it)
                    else:
                        leave.append(it)
                if take and leave:
                    add(cur, case, "some", take)
                    cur["split"].append(case)
                    rest[k] = (case, "some", leave)
                    break
        if not cur["cases"]:                  # the first case left does not fit even on an empty plate
            case, part, items = rest.pop(0)
            cur = new()
            add(cur, case, part, items)
            cur["too_big"] = True
        else:
            fit(cur["objects"], False)        # laid out again as a plate of their own (a miss moved them)
        plates.append(cur)
        pending = rest
    if pending:
        plates.append({"cases": list(dict.fromkeys(c for c, _, _ in pending)), "objects": [], "split": [],
                       "entries": [], "too_tall": [], "later": True})
    return plates


# ---- the day's plates on the board (drag a case between plates) ------------------------------------------

def _size(o) -> float:
    s = o.world_size()
    return float(s[0] * s[1])


def part_paths(items) -> list:
    """The files a part of a case is made of (the window marks each read part with its file)."""
    return sorted({str(o.__dict__.get("zoe_path", "")) for o, _ in items} - {""})


def entry_key(entry):
    """What a board entry holds, as saved and loaded: "all", or the list of its files."""
    case, part, items = entry
    if part == "all":
        return "all"
    paths = part_paths(items)
    return paths if paths else part

def plate_objects(plate: dict) -> list:
    return [o for _, _, items in plate["entries"] for o, _ in items]


def refresh_plate(plate: dict, lift: float = 0.0, max_z: float = 0.0) -> dict:
    """Recompute a board plate's summary fields from its entries."""
    plate["cases"] = list(dict.fromkeys(c for c, _, _ in plate["entries"]))
    plate["objects"] = plate_objects(plate)
    plate["split"] = list(dict.fromkeys(c for c, part, _ in plate["entries"] if part != "all"))
    plate["too_tall"] = [c for c, _, items in plate["entries"] if too_tall(items, lift, max_z)]
    return plate


def move_entry(plates: list, src: int, row: int, dst: int, plate, options, lift: float = 0.0,
               max_z: float = 0.0) -> bool:
    """Move one case (entry ``row`` of plate ``src``) to plate ``dst`` (``dst == len(plates)`` = a new
    plate). True when it fits there and was moved; False leaves everything as it was. An empty plate left
    behind is removed."""
    if not (0 <= src < len(plates)) or not (0 <= row < len(plates[src]["entries"])) or src == dst:
        return False
    if not (0 <= dst <= len(plates)) or plates[src].get("locked") or (dst < len(plates) and plates[dst].get("locked")):
        return False
    entry = plates[src]["entries"][row]
    target = plate_objects(plates[dst]) if dst < len(plates) else []
    if not fits(target + [o for o, _ in entry[2]], plate, options, False):
        for i in {src, dst}:                                   # put both plates back as they were
            if i < len(plates) and plates[i]["entries"]:
                fits(plate_objects(plates[i]), plate, options, False)
        return False
    if dst == len(plates):
        plates.append({"entries": []})
    plates[src]["entries"].pop(row)
    twin = next((k for k, (c, part, _) in enumerate(plates[dst]["entries"])
                 if c == entry[0] and part != "all" and entry[1] != "all"), None)
    if twin is not None:                      # parts of a split case together again on one plate
        c, part, items = plates[dst]["entries"][twin]
        both = items + entry[2]
        total = max((int(o.__dict__.get("zoe_total", 0) or 0) for o, _ in both), default=0)
        whole = part_of(both) == "all" and ((total and len(both) >= total) or {part, entry[1]} == {"main", "dies"})
        plates[dst]["entries"][twin] = (c, "all" if whole else "some", both)
    else:
        plates[dst]["entries"].append(entry)
    for i in (src, dst):
        refresh_plate(plates[i], lift, max_z)
        plates[i].pop("too_big", None)
    if not plates[src]["entries"]:
        plates.pop(src)
    else:
        fits(plate_objects(plates[src]), plate, options, False)
    return True


def move_files(plates: list, src: int, row: int, paths, dst: int, plate, options, lift: float = 0.0,
               max_z: float = 0.0) -> bool:
    """Move only some files of a case (a model chosen on the board) to plate ``dst``; the rest of the case
    stays. All its files: the whole case moves. False leaves everything as it was."""
    if not (0 <= src < len(plates)) or not (0 <= row < len(plates[src]["entries"])):
        return False
    case, part, items = plates[src]["entries"][row]
    want = set(paths or ())
    moving = [(o, k) for o, k in items if str(o.__dict__.get("zoe_path", "")) in want]
    if not moving:
        return False
    if len(moving) == len(items):
        return move_entry(plates, src, row, dst, plate, options, lift, max_z)
    staying = [(o, k) for o, k in items if (o, k) not in moving]
    entries = plates[src]["entries"]
    entries[row] = (case, "some", staying)
    entries.insert(row + 1, (case, "some", moving))
    if move_entry(plates, src, row + 1, dst, plate, options, lift, max_z):
        return True
    entries.pop(row + 1)                                   # did not fit: as it was
    entries[row] = (case, part, items)
    refresh_plate(plates[src], lift, max_z)
    return False


def move_plate(plates: list, src: int, dst: int, plate, options, lift: float = 0.0, max_z: float = 0.0) -> bool:
    """Move a whole plate onto another one (both open): only when everything fits there together. The
    emptied plate goes. False leaves everything as it was."""
    if not (0 <= src < len(plates)) or not (0 <= dst < len(plates)) or src == dst:
        return False
    if plates[src].get("locked") or plates[dst].get("locked"):
        return False
    if not fits(plate_objects(plates[dst]) + plate_objects(plates[src]), plate, options, False):
        for i in (src, dst):
            fits(plate_objects(plates[i]), plate, options, False)
        return False
    source, target = plates[src], plates[dst]
    while any(p is source for p in plates) and source["entries"]:   # the emptied source is removed
        i = next(k for k, p in enumerate(plates) if p is source)
        if not move_entry(plates, i, 0, plates.index(target), plate, options, lift, max_z):
            return False                                   # cannot happen after the check above; stop safely
    fits(plate_objects(target), plate, options, False)
    return True


def place_rest(plates: list, entries: list, plate, options, lift: float = 0.0, max_z: float = 0.0) -> list:
    """Put cases not on any plate yet ([(case, part, items)]) on the first open plate they fit, else on new
    plates. Returns the entries that fit nowhere (too big even for an empty plate)."""
    left = []
    for entry in entries:
        objs = [o for o, _ in entry[2]]
        for p in plates:
            if not p.get("locked") and fits(plate_objects(p) + objs, plate, options, False):
                p["entries"].append(entry)
                refresh_plate(p, lift, max_z)
                break
        else:
            if not fits(list(objs), plate, options, False):
                left.append(entry)
                continue
            plates.append(refresh_plate({"entries": [entry]}, lift, max_z))
    for p in plates:
        if not p.get("locked") and p["entries"]:
            fits(plate_objects(p), plate, options, False)
    return left


def fill_ratio(plate: dict, area: float, border: float = 0.0) -> float:
    """How much of the plate the parts (with their rafts) cover, 0..1."""
    from . import layout
    if area <= 0:
        return 0.0
    total = 0.0
    for o in plate_objects(plate):
        total += layout.grown_area(o, border)
    return min(1.0, total / area)


def plan_to_json(plates: list) -> list:
    return [[[e[0], entry_key(e)] for e in p["entries"]] for p in plates]


def plan_from_json(data, groups: dict) -> tuple[list, set]:
    """A saved board ([[ [case, part], ...], ...]) rebuilt on today's parts ``groups`` = {case: [(obj, kind)]}.
    Returns (plates, cases used); cases no longer there are left out."""
    plates, used = [], set()
    for saved in data if isinstance(data, list) else []:
        entries = []
        for item in saved if isinstance(saved, list) else []:
            if not (isinstance(item, list) and len(item) == 2) or item[0] not in groups:
                continue
            case, part = str(item[0]), item[1]
            items = groups[case]
            if isinstance(part, list):              # these files of the case only
                items = [(o, k) for o, k in items if str(o.__dict__.get("zoe_path", "")) in set(part)]
                part = "some"
            elif part == "main":
                items = [(o, k) for o, k in items if k not in DIE_KINDS]
            elif part == "dies":
                items = [(o, k) for o, k in items if k in DIE_KINDS]
            elif part != "all":
                continue
            key = (case, json.dumps(item[1]))
            if items and key not in used:
                entries.append((case, part, items))
                used.add(key)
        if entries:
            plates.append(refresh_plate({"entries": entries}))
    return plates, {c for c, _ in used}


# ---- "open in UniSlicer" from ZOE (ZOE's answer 5, approved 2026-12-13) ----------------------------------------
# ZOE writes <status root's parent>\requests\<id>.json and the browser opens unislicer://open?req=<id>; UniSlicer
# adds those cases to the day's board ("prepare the whole day") and answers in <id>.done.json next to it.
# The link only names a request file in UniSlicer's own folder: nothing is sent to a printer from it.

REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
SKIP_REASONS = ("not_in_manifest", "not_ready", "file_check_failed", "already_on_board", "already_sent", "not_resin",
                "files_not_found", "path_outside", "not_printable")
FILE_DEPARTMENT = "FILE"         # a file with no order number, asked for by its path (answer 16)


def requests_dir(status_root: str) -> str:
    """``...\\_unislicer\\status`` -> ``...\\_unislicer\\requests``."""
    root = (status_root or DEFAULT_STATUS).rstrip("\\/")
    return os.path.join(os.path.dirname(root), "requests")


def is_request_link(text: str) -> bool:
    return str(text or "").strip().lower().startswith("unislicer:")


def request_id(link: str) -> str:
    """The request id of ``unislicer://open?req=<id>`` ("" for anything else: another action, a bad id)."""
    from urllib.parse import parse_qs, urlsplit
    try:
        u = urlsplit(str(link or "").strip())
    except ValueError:
        return ""
    if u.scheme.lower() != "unislicer" or (u.netloc or u.path.strip("/")).lower() != "open":
        return ""
    rid = (parse_qs(u.query).get("req") or [""])[0].strip()
    return rid if REQUEST_ID.match(rid) and ".." not in rid else ""


def read_request(folder: str, rid: str) -> dict:
    """The request's cases grouped by day: {"id", "mode", "user", "days": {DDMMYYYY: [sod, ...]}, "bad": [sod],
    "files": {sod: [file name, ...]}, "paths": {DDMMYYYY: [path, ...]}} - ``files`` only for a case whose files
    were chosen in ZOE (answer 11). A job with a "department" asks for that department's job of the case only
    ("<SOD>/<department>"); a job with a "path" and no "sod" is a file with no order number (answer 16).
    Raises ZoeError("request_missing" / "request_bad")."""
    path = os.path.join(folder, rid + ".json")
    if not os.path.isfile(path):
        raise ZoeError("request_missing")
    data = _read_json(path)
    if not isinstance(data.get("jobs"), list):
        raise ZoeError("request_bad")
    days, bad, files, paths = {}, [], {}, {}
    for j in data["jobs"]:
        sod, day = str((j or {}).get("sod") or "").strip(), str((j or {}).get("day") or "").strip()
        dept = department_key(str((j or {}).get("department") or ""))
        path = str((j or {}).get("path") or "").strip()
        if sod and dept and CASE_DEPT_SEP not in sod:
            sod = f"{sod}{CASE_DEPT_SEP}{dept}"              # only that department's job of the case
        try:
            _dt.datetime.strptime(day, "%d%m%Y")
        except ValueError:
            if sod or path:
                bad.append(sod or path)
            continue
        if not sod and path:                                  # a file with no order number: by its path
            if path not in paths.setdefault(day, []):
                paths[day].append(path)
            days.setdefault(day, [])
            continue
        if sod and sod not in days.setdefault(day, []):
            days[day].append(sod)
        chosen = (j or {}).get("files")
        if sod and isinstance(chosen, list):
            names = files.setdefault(sod, [])
            names += [str(f).strip() for f in chosen if str(f or "").strip() and str(f).strip() not in names]
    return {"id": rid, "mode": str(data.get("mode") or "plan_day"), "user": str(data.get("user") or ""),
            "days": days, "bad": bad, "files": files, "paths": paths}


def _file_key(name: str) -> str:
    return os.path.basename(str(name).replace("\\", "/")).strip().lower()


def match_request(rows: list[dict], wanted: list[str], files: dict) -> tuple[list[str], dict]:
    """ZOE's cases as the board knows them: an order number in two departments is both (or the one its
    department names); "<SOD>/<department>" of a case in one department only is that case when the
    department is right. Gives (keys, files by key); a key not found stays as asked (not_in_manifest)."""
    by_key = {r["sod"]: r for r in rows}
    by_order = {}
    for r in rows:
        by_order.setdefault(r.get("order", r["sod"]), []).append(r)
    keys, out_files = [], {}

    def add(key, names):
        if key not in keys:
            keys.append(key)
        if names is not None:
            got = out_files.setdefault(key, [])
            got += [n for n in names if n not in got]

    for w in wanted:
        names = files.get(w)
        if w in by_key:
            add(w, names)
        elif CASE_DEPT_SEP not in w and w in by_order:
            for r in by_order[w]:
                add(r["sod"], names)
        elif CASE_DEPT_SEP in w:
            order, dept = w.split(CASE_DEPT_SEP, 1)
            match = [r for r in by_order.get(order, []) if r["department"] == dept]
            if match:
                for r in match:
                    add(r["sod"], names)
            else:
                add(w, names)
        else:
            add(w, names)
    return keys, out_files


def _inside(path: str, root: str) -> bool:
    try:
        p, r = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(root))
        return bool(root) and os.path.commonpath([p, r]) == r
    except ValueError:                                         # another drive
        return False


def file_row(path: str, root: str) -> tuple[dict | None, str]:
    """A file with no order number, asked for by its path (answer 16): a case of its own, known by its file
    name. Only a printable file inside the Design Finish folder; else (None, reason)."""
    name = os.path.basename(str(path).replace("/", "\\").rstrip("\\"))
    if os.path.splitext(name)[1].lower() not in PRINTABLE_EXT:
        return None, "not_printable"
    if ".." in str(path).replace("/", "\\").split("\\") or not _inside(path, root):
        return None, "path_outside"
    part = {"path": path, "kind": "", "name": name}
    if check_part(part):
        return None, "file_check_failed"
    return {"sod": name, "order": "", "department": FILE_DEPARTMENT, "resin": True, "teeth": [],
            "size_class": "unknown", "status": "", "parts": [part], "skipped": [], "warnings": [],
            "printer_hint": "", "all_parts": [part], "path": path}, ""


def choose_files(rows: list[dict], files: dict) -> list[dict]:
    """Only the files chosen in ZOE for a case (its manifest parts matched by file name, with or without the
    folder, any case): the row's parts become those, and a chosen pair of versions is no longer "ambiguous".
    Gives [{"sod", "files": [names not found]}] for done.json; a case with none found is left with no parts
    (request_choice answers "files_not_found")."""
    missing = []
    for r in rows:
        names = files.get(r["sod"])
        if names is None:
            continue
        pool = r.get("all_parts") or r.get("parts") or []
        by_key = {}
        for part in pool:
            by_key.setdefault(_file_key(part["path"]), part)
        got, lost = [], []
        for n in names:
            part = by_key.get(_file_key(n))
            if part is None:
                lost.append(n)
            elif part not in got:
                got.append(part)
        r["parts"] = got
        r["files_chosen"] = True
        r["warnings"] = ["broken"] if any(p.get("broken") for p in got) else []
        if lost:
            missing.append({"sod": r["sod"], "files": lost})
    return missing


def request_choice(rows: list[dict], wanted: list[str], status: dict, on_board=()) -> tuple[list[str], list[dict]]:
    """Which of the requested cases go to the board, and why the others do not (ZOE shows the reasons)."""
    by_sod = {r["sod"]: r for r in rows}
    take, skipped = [], []
    for sod in wanted:
        r = by_sod.get(sod)
        reason = ""
        if r is None:
            reason = "not_in_manifest"
        elif not r.get("resin"):
            reason = "not_resin"
        elif (status.get(sod) or {}).get("status") in DONE_STATUSES:
            reason = "already_sent"
        elif str(r.get("status") or "") not in ("", "ready"):
            reason = "not_ready"
        elif r.get("files_chosen") and not r.get("parts"):
            reason = "files_not_found"
        elif not r.get("parts") or set(r.get("warnings") or ()) & {"broken", "none", "ambiguous"}:
            reason = "file_check_failed"
        elif sod in on_board:
            reason = "already_on_board"
        if reason:
            skipped.append({"sod": sod, "reason": reason})
        else:
            take.append(sod)
    return take, skipped


def write_done(folder: str, rid: str, loaded: list, skipped: list, now: _dt.datetime | None = None,
               missing_files: list | None = None) -> bool:
    """The answer next to the request (written atomically); never raises."""
    now = now or _dt.datetime.now()
    data = {"id": rid, "computer": history.computer(), "user": history.user(),
            "at": now.isoformat(timespec="seconds"), "loaded": list(loaded), "skipped": list(skipped),
            "missing_files": list(missing_files or [])}
    try:
        path = os.path.join(folder, rid + ".done.json")
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(path + ".tmp", path)
        return True
    except OSError:
        return False
