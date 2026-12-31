"""What a Stratasys PolyJet printer (the J5 DentaJet) says of itself: its state, the jobs in its own queue, the
print's slices and time left, and how much of every material is left. READ ONLY: one question, the one GrabCAD
Print's own service asks these printers every few seconds; nothing here sends, starts, stops or changes anything.

Checked against a J5 DentaJet's own screen (31.12): the six materials fit it (the screen rounds to 100 g). The
"Waste" amount is the room LEFT in the waste container, not what is in it: 6500 of 6500 while the screen said 0%.
What it answers while it prints was not seen yet; it follows the service's own description of its fields."""
from __future__ import annotations

import http.client
import re
import threading
import time
import xml.etree.ElementTree as ET

PORT = 57001
EVERY = 60.0                 # a printer is asked at most once a minute, however many windows look at it
LOW = 0.10                   # a material under a tenth of its cartridge is called low
WASTE_FULL = 90.0            # percent
_NAME = "GetPrinterStatusAndQueue"
_BODY = ('<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
         f'<{_NAME}Parameters xmlns="http://tempuri.org/"><numberOfArchivedJobs>0</numberOfArchivedJobs>'
         f'<fetchSnapshots>false</fetchSnapshots></{_NAME}Parameters></s:Body></s:Envelope>').encode()
# the printer's word -> the dashboard's
_STATES = {"print": "printing", "processing": "printing", "spooling": "printing", "stopping": "printing",
           "idle": "idle", "ready": "ready", "queue": "idle", "edit": "idle", "stop": "stopped", "finish": "idle",
           "archive": "idle", "scheduled": "idle", "update": "idle", "error": "error",
           "outofmaterial": "material empty", "disconnected": "disconnected"}
_kept: dict = {}             # (host, port) -> (when asked, status or None, error)
_locks: dict = {}
_guard = threading.Lock()


def ask(host: str, port: int = 0, timeout: float = 6.0) -> bytes:
    """The printer's raw answer. OSError when it does not answer or answers something else."""
    c = http.client.HTTPConnection(host, port or PORT, timeout=timeout)
    try:
        c.request("POST", "/PrinterConnectivity", _BODY, {
            "Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"http://tempuri.org/IPrinterConnectivity/{_NAME}"'})
        r = c.getresponse()
        data = r.read()
        if r.status != 200:
            raise OSError(f"the printer answered HTTP {r.status}")
        return data
    except http.client.HTTPException as e:
        raise OSError(f"no proper answer: {e!r}") from e
    finally:
        c.close()


def _tag(e) -> str:
    return e.tag.rsplit("}", 1)[-1]


def _first(e, *path):
    for name in path:
        e = next((c for c in e if _tag(c) == name), None) if e is not None else None
    return e


def _text(e, *path) -> str:
    e = _first(e, *path)
    return (e.text or "").strip() if e is not None else ""


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def seconds(text: str) -> float | None:
    """An XML duration ("PT1H12M30.5S", "P1DT2H") in seconds."""
    m = re.fullmatch(r"(-)?P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?", text or "")
    if not m or not any(m.groups()[1:]):
        return None
    if m.group(1):
        return 0.0
    d, h, mi, s = (float(x or 0) for x in m.groups()[1:])
    return d * 86400 + h * 3600 + mi * 60 + s


def to_status(xml: bytes) -> dict:
    """The answer as the dashboard's status. Raises ValueError when it is not one."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise ValueError(f"not a status answer: {e}") from e
    r = next((e for e in root.iter() if _tag(e) == "PrinterStatusAndQueueResult"), None)
    if r is None or not _text(r, "printerStatus"):
        raise ValueError("not a status answer")
    word = _text(r, "printerStatus")
    out = {"state": _STATES.get(word.lower(), word.lower()), "file": "", "layer": None, "layers": None, "percent": None,
           "remaining_s": None, "materials": [], "waste_percent": None, "own_queue": 0}
    jobs = list(_first(r, "jobs") if _first(r, "jobs") is not None else [])
    running = [j for j in jobs if (_text(j, "Status") or _text(j, "JobStatus", "Status")).lower()
               in ("print", "processing", "spooling", "stopping")]
    out["own_queue"] = sum((_text(j, "Status") or _text(j, "JobStatus", "Status")).lower() in ("queue", "ready", "scheduled")
                           for j in jobs)
    if running and out["state"] in ("printing", "ready", "idle"):
        j = running[0]
        out["state"] = "printing"
        out["file"] = _text(j, "TrayName")
        cur, total = _number(_text(j, "JobStatus", "CurrentSliceNum")), _number(_text(j, "JobStatus", "TotalNumSlices"))
        if cur is not None and total and total > 0:
            out["layer"], out["layers"] = int(max(0, min(cur, total))), int(total)
        out["remaining_s"] = seconds(_text(j, "EstimatedTimeRemaining"))
    tanks = _first(r, "resinTanks")
    for t in sorted(tanks if tanks is not None else [], key=lambda t: _number(_text(t, "Order")) or 0):
        have, full = _number(_text(t, "QuantityInGrams")), _number(_text(t, "MaxQuantityInGrams"))
        if have is None or not full or full <= 0:
            continue
        if _text(t, "Type") == "Waste":
            out["waste_percent"] = max(0.0, min(100.0, 100.0 * (1.0 - have / full)))      # the room left, see above
            continue
        rgb = [int(_number(_text(t, "Color", c)) or 0) for c in ("Red", "Green", "Blue")]
        out["materials"].append({"name": _text(t, "DisplayName") or _text(t, "Name"), "grams": have, "full": full,
                                 "colour": "#%02x%02x%02x" % tuple(max(0, min(255, c)) for c in rgb),
                                 "low": _text(t, "IsRunningOut").lower() == "true" or have < LOW * full,
                                 "missing": _text(t, "IsInPlace").lower() == "false"})
    return out


def status(host: str, port: int = 0, now=time.monotonic) -> dict:
    """The printer's status, asked at most once a minute; between two asks the last answer (or failure) again."""
    key = (host, port or PORT)
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        kept = _kept.get(key)
        if kept is None or now() - kept[0] >= EVERY:
            try:
                kept = (now(), to_status(ask(host, port)), None)
            except (OSError, ValueError) as e:
                kept = (now(), None, e)
            _kept[key] = kept
        if kept[2] is not None:
            raise kept[2]
        return dict(kept[1])
