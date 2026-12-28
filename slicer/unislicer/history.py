"""The print log: one row per case (SOD order) for every plate UniSlicer sends, so a case can be traced later -
which printer, resin, bottle (LOT), settings, when, by whom, how long, and whether it came out well.

Kept in a folder the lab chooses (normally a shared folder on the lab's own server, e.g.
\\\\SERVER\\UniSlicer\\history) - never in the cloud. Each computer writes only its own monthly file
(``<COMPUTER>_<YYYY-MM>.jsonl``), so two computers never write the same file; the history window reads all of
them. When the folder cannot be reached (server off, network down), rows wait in a local queue
(~/.unislicer/history_queue.jsonl) and move to the folder by themselves later. Nothing is ever deleted.

The file is append-only: a plate adds "job" rows; marking a result or the real print time later adds small
"result" / "end" rows that point at a job's id. Reading folds them together. Writing the log must never stop a
send: every public function here swallows its own errors.

No patient names are kept - the case code from the file name and, when the order file names one, the doctor /
clinic (the lab's decision, 2026-12-08)."""
from __future__ import annotations

import datetime as _dt
import getpass
import functools
import json
import os
import re
import socket
import threading
import uuid

from . import dental_cad

QUEUE = os.path.join(os.path.expanduser("~"), ".unislicer", "history_queue.jsonl")
LOCAL_DIR = os.path.join(os.path.expanduser("~"), ".unislicer", "history")   # when no shared folder is set
_lock = threading.Lock()

_SOD = re.compile(r"SOD(\d{6,})", re.IGNORECASE)
# teeth in a lab code: "...-044-P-25-27-3-00" (from 25 to 27) or "SOD260052354_11-23_2"
_TEETH = (re.compile(r"-[A-Z]-([1-4][1-8])-([1-4][1-8])-\d"), re.compile(r"_([1-4][1-8])-([1-4][1-8])(?:_|$)"))


def computer() -> str:
    """This computer's name, safe in a file name."""
    name = os.environ.get("COMPUTERNAME") or socket.gethostname() or "PC"
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name)[:40] or "PC"


def user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return ""


def case_of(name: str) -> str:
    """The full SOD order number from a file name ("DAA-SOD260046614-044-P-25..." -> "SOD260046614"); ""
    when the name has none (the row is then kept under the file name, marked "no code")."""
    m = _SOD.search(os.path.basename(name or ""))
    return ("SOD" + m.group(1)) if m else ""


def teeth_of(name: str) -> str:
    """The tooth range from a lab file name ("11-23"), "" when the name gives none."""
    base = os.path.splitext(os.path.basename(name or ""))[0]
    for pat in _TEETH:
        m = pat.search(base)
        if m:
            a, b = m.groups()
            return a if a == b else f"{a}-{b}"
    return ""


_DOCTOR_TAGS = re.compile(r"<(\w*(?:Dentist|Doctor|Clinic|Client|Customer|Practice)\w*Name|Dentist|Doctor|Clinic|"
                          r"Customer|ClientName)\b[^>]*>([^<]{2,80})</", re.I)
_DOCTOR_ATTRS = re.compile(r'(?:dentist|doctor|clinic|customer|client)(?:name)?="([^"]{2,80})"', re.I)


def doctor_of(path: str) -> str:
    """The doctor / clinic of a design, when it says so: from the 3Shape / exocad order file next to it (the
    same file the model type is read from); "" when there is none. Patient names are never read (the lab's
    decision: case code and doctor, no patient)."""
    if not path or not os.path.isabs(path):
        return ""
    folder = os.path.dirname(path)
    try:
        names = sorted(n for n in os.listdir(folder) if n.lower().endswith((".xml", ".dentalproject", ".constructioninfo")))
    except OSError:
        return ""
    stem_ = dental_cad.stem(path).lower()
    code = case_of(path).lower()
    for n in names:
        order = dental_cad.stem(n).lower()
        if len(names) > 1 and not (stem_.startswith(order) or (code and code in order)):
            continue                         # another case's order in a shared folder
        try:
            with open(os.path.join(folder, n), encoding="utf-8", errors="ignore") as fh:
                raw = fh.read(400_000)
        except OSError:
            continue
        for m in _DOCTOR_TAGS.finditer(raw):
            if "patient" not in m.group(1).lower() and m.group(2).strip():
                return m.group(2).strip()
        m = _DOCTOR_ATTRS.search(raw)
        if m:
            return m.group(1).strip()
    return ""


def boxes_of(names) -> list:
    """The numbers of the lab's boxes (a letter and three digits: G259) in these file names; often not written there."""
    return list(dict.fromkeys(b for name in names for b in _boxes_in(name or "")))


@functools.lru_cache(maxsize=20000)
def _boxes_in(name: str) -> tuple:                   # asked of every file in the list at every letter typed
    stem = os.path.splitext(name.replace("\\", "/").rsplit("/", 1)[-1])[0]
    return tuple(re.findall(r"(?<![A-Za-z])([A-Z]\d{3})(?!\d)", stem))


def in_names(text: str, names) -> bool:
    """Is ``text`` (lower case) a box number, or the start of one, in the file names? A letter and digits as they are in any
    name are found too (a box typed in another way: WW533)."""
    if any(text in b.lower() for b in boxes_of(names)):
        return True
    return bool(re.fullmatch(r"[a-z]+\d{2,}", text)) and any(
        text in (n or "").replace("\\", "/").rsplit("/", 1)[-1].lower() for n in names)


def cases(parts) -> list:
    """Group a plate's parts into one row per case: ``parts`` = [(file name, model type)]. Parts of the same
    SOD (a model and its antagonist) share one row with all their names; a part without a code gets a row
    of its own under its file name. A part may also be (file name, model type, doctor[, case[, teeth]]): a
    case and teeth given (from ZOE's list) win over what the file name says."""
    rows, by_case = [], {}
    for part in parts:
        name, kind = part[0], part[1]
        doctor = part[2] if len(part) > 2 else ""
        code = (part[3] if len(part) > 3 else "") or case_of(name)
        given_teeth = part[4] if len(part) > 4 else ""
        key = code or ("file:" + (name or ""))
        row = by_case.get(key)
        if row is None:
            row = {"case": code, "file": os.path.basename(name or ""), "short": dental_cad.case_code(name) if code else "",
                   "parts": [], "kinds": [], "teeth": ""}
            by_case[key] = row
            rows.append(row)
        row["parts"].append(os.path.basename(name or ""))
        if kind and kind not in row["kinds"]:
            row["kinds"].append(kind)
        row["teeth"] = row["teeth"] or given_teeth or teeth_of(name)
        if doctor and not row.get("doctor"):
            row["doctor"] = doctor
    return rows


_last_plate = ""


def new_plate_id(now: _dt.datetime | None = None) -> str:
    """P-261207-100712-LAB2: when and from which computer the plate was sent; never the same twice in a row (two
    sends in one second would share their log rows and the kept plate)."""
    global _last_plate
    at = now or _dt.datetime.now()
    pid = f"P-{at:%y%m%d-%H%M%S}-{computer()}"
    if now is None:
        while pid == _last_plate:
            at += _dt.timedelta(seconds=1)
            pid = f"P-{at:%y%m%d-%H%M%S}-{computer()}"
        _last_plate = pid
    return pid


def _write_lines(path: str, rows: list) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _month_file(folder: str, when: str, pc: str = "") -> str:
    month = (when or _dt.datetime.now().isoformat())[:7]
    return os.path.join(folder, f"{pc or computer()}_{month}.jsonl")


def _read_queue() -> list:
    try:
        with open(QUEUE, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError):
        return []


def flush(folder: str) -> bool:
    """Move the rows waiting in the local queue to the log folder. True when nothing is left waiting."""
    folder = folder or LOCAL_DIR
    with _lock:
        waiting = _read_queue()
        if not waiting:
            return True
        try:
            by_file = {}
            for r in waiting:
                by_file.setdefault(_month_file(folder, r.get("at", ""), r.get("computer", "")), []).append(r)
            for path, rows in by_file.items():
                _write_lines(path, rows)
        except OSError:
            return False
        try:
            os.remove(QUEUE)
        except OSError:
            pass
        return True


def append(folder: str, rows: list) -> bool:
    """Add rows to the log. When the folder cannot be written they go to the local queue (written first, so
    a row is never lost) and move later. True when they reached the folder. Never raises."""
    if not rows:
        return True
    try:
        with _lock:
            _write_lines(QUEUE, rows)
        return flush(folder)
    except Exception:
        return False


def record_plate(folder: str, parts, info: dict, now: _dt.datetime | None = None) -> list:
    """Log one sent plate: a "job" row per case on it. ``parts`` = [(file name, model type)]; ``info`` holds
    what the whole plate shares (printer, ip, material, lot, layer_mm, exposure_s, mode, est_min, via, file,
    version...). Returns the rows (with their ids), [] on any error - logging never stops a send."""
    try:
        plate = new_plate_id(now)
        now = now or _dt.datetime.now()
        base = {"t": "job", "plate": plate, "at": now.isoformat(timespec="seconds"), "user": user(),
                "computer": computer()}
        base.update({k: v for k, v in (info or {}).items() if v not in (None, "")})
        rows, found = [], cases(parts)
        for c in found:
            r = dict(base)
            r.update({k: v for k, v in c.items() if v not in (None, "", [])})
            r["id"] = uuid.uuid4().hex[:12]
            r["plate_cases"] = len(found)
            rows.append(r)
        append(folder, rows)
        return rows
    except Exception:
        return []


def mark(folder: str, job_ids, result: str, note: str = "", now: _dt.datetime | None = None,
         models: list | None = None, names: list | None = None) -> bool:
    """Mark jobs "ok" or "failed" (with a note). A later mark replaces an earlier one when reading. ``models``: only
    these of the case's models failed (their places in the job's "parts"), with their ``names``."""
    now = now or _dt.datetime.now()
    some = {"models": models, "names": names or []} if models else {}
    rows = [{"t": "result", "id": j, "result": result, "note": note or "", "at": now.isoformat(timespec="seconds"),
             "user": user(), "computer": computer(), **some} for j in job_ids]
    return append(folder, rows)


def mark_model(folder: str, job: dict, which: int, note: str = "") -> bool:
    """One of a case's models failed (Benny 25.12), besides those marked before it; all of them = the whole case. The
    ``job`` is brought up to date too."""
    before = (job.get("failed_models") or []) if job.get("result") == "failed" else []
    models = sorted({*before, which})
    if before and job.get("note") and note not in job["note"].split("; "):
        note = "; ".join(x for x in (job["note"], note) if x)
    elif before:
        note = job.get("note") or note
    parts = job.get("parts") or []
    names = [parts[k] for k in models if k < len(parts)]
    if len(models) >= len(parts):
        models, names = [], []
    job.update(result="failed", note=note, failed_models=models, failed_parts=names)
    return mark(folder, [job["id"]], "failed", note, models=models, names=names)


def finished(folder: str, plate: str, real_min: float | None, now: _dt.datetime | None = None, how: str = "seen",
             ended: float | None = None, note: str = "") -> bool:
    """A plate's print ended (unislicer.print_watch): how it was seen, when (``ended``, seconds since 1970) and the
    real print time - what was not seen is left out, never guessed."""
    now = now or _dt.datetime.now()
    row = {"t": "end", "plate": plate, "how": how, "at": now.isoformat(timespec="seconds"), "computer": computer()}
    if real_min:
        row["real_min"] = round(float(real_min), 1)
    if ended:
        row["ended"] = _dt.datetime.fromtimestamp(ended).isoformat(timespec="seconds")
    if note:
        row["note"] = note
    return append(folder, [row])


def again(folder: str, job_ids, now: _dt.datetime | None = None) -> bool:
    """Failed cases put on a plate once more: said in the log, so another computer does not print them too."""
    now = now or _dt.datetime.now()
    return append(folder, [{"t": "again", "id": j, "at": now.isoformat(timespec="seconds"), "user": user(),
                            "computer": computer()} for j in job_ids])


def read_all(folder: str) -> list:
    """Every job in the log folder (all computers, all months) plus this computer's rows still waiting,
    with their latest result and real time folded in; newest first."""
    folder = folder or LOCAL_DIR
    raw = []
    try:
        names = sorted(f for f in os.listdir(folder) if f.endswith(".jsonl"))
    except OSError:
        names = []
    for n in names:
        try:
            with open(os.path.join(folder, n), encoding="utf-8") as fh:
                for line in fh:
                    try:
                        raw.append(json.loads(line))
                    except ValueError:
                        continue          # a half-written line (power cut) costs only that line
        except OSError:
            continue
    raw += [dict(r, waiting=True) for r in _read_queue()]
    jobs, seen = {}, set()
    for r in raw:
        if r.get("t") == "job" and r.get("id") not in seen:
            seen.add(r.get("id"))
            jobs[r["id"]] = dict(r)
    for r in sorted((r for r in raw if r.get("t") in ("result", "end", "again")), key=lambda r: r.get("at", "")):
        if r["t"] == "result" and r.get("id") in jobs:
            jobs[r["id"]].update(result=r.get("result"), note=r.get("note", ""), failed_models=r.get("models") or [],
                                 failed_parts=r.get("names") or [])
        elif r["t"] == "again" and r.get("id") in jobs:
            jobs[r["id"]].update(again=r.get("at", ""), again_by=r.get("computer", ""))
        elif r["t"] == "end":
            for j in jobs.values():
                if j.get("plate") == r.get("plate"):
                    j.update(real_min=r.get("real_min"), ended=r.get("ended"), end_how=r.get("how", "seen"),
                             end_note=r.get("note", ""))
    return sorted(jobs.values(), key=lambda j: j.get("at", ""), reverse=True)


CSV_FIELDS = ("case", "short", "doctor", "file", "kinds", "teeth", "plate", "printer", "ip", "material", "lot", "layer_mm",
              "exposure_s", "mode", "at", "user", "computer", "est_min", "real_min", "ended", "result", "failed_parts", "note", "via", "version")


def to_csv(jobs, path: str) -> None:
    """Write jobs to a CSV file Excel opens (UTF-8 with BOM, so Hebrew notes show right)."""
    import csv
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_FIELDS)
        for j in jobs:
            w.writerow([" + ".join(j.get(k) or []) if k in ("kinds", "failed_parts") else j.get(k, "") for k in CSV_FIELDS])
