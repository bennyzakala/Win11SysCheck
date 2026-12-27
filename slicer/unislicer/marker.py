"""UniSlicer Marker: a small program of its own for the person who takes the prints off the printers (Benny 25.12). It
shows the plates that ended, each from above as it stood, and marks which model failed - in the lab's shared print log,
where UniSlicer's "print only the failed ones again" and ZOE find it. It never slices, sends or asks a printer anything:
it reads the shared log (unislicer.history), the kept plates (sent_plates / plate_views) and the agent's cards.

This module is the part without a window; gui/marker_window.py shows it."""
from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
import re

import numpy as np

from . import history, print_watch, profiles, zoe

DEFAULT_LOG = os.path.join(os.path.dirname(zoe.DEFAULT_STATUS), "history")
DAYS = 7                       # a plate nobody marked in this time is no longer shown (the print history still has it)
FOLDER = os.path.join(os.path.expanduser("~"), ".unislicer", "marker")
ENDS = "ends.json"
PX_MM = 5                      # a model's picture from above: pixels to a millimetre
ENDED, SENT, FILE = "ended", "sent", "file"


@dataclasses.dataclass
class Plate:
    id: str
    jobs: list                 # its rows in the print log
    kind: str                  # ENDED, SENT (no end seen yet) or FILE (saved as a print file)
    how: str = ""              # how its end was seen (print_watch)
    ended: float | None = None
    card: object = None        # its printer's card while it prints

    @property
    def job(self) -> dict:
        return self.jobs[0]

    @property
    def models(self) -> int:
        return sum(len(j.get("parts") or [1]) for j in self.jobs)


def _time(iso) -> float | None:
    try:
        return _dt.datetime.fromisoformat(str(iso)).timestamp()
    except ValueError:
        return None


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _own_ends(plates: dict, cards, folder: str, now: float) -> dict:
    """Ends seen from here, {plate: {"how", "ended"}}: the UniSlicer that sent a plate writes its end in the log, but only
    while it is open. Kept in this computer's own folder; the log is not written."""
    path = os.path.join(folder, ENDS)
    ends = {k: v for k, v in _read(path).items() if k in plates}
    known = print_watch.load(folder)
    for pid, jobs in sorted(plates.items()):
        j = jobs[0]
        if j.get("via") != "file" and not j.get("end_how") and pid not in ends and pid not in known:
            print_watch.remember(folder, pid, j.get("printer", ""), j.get("ip", ""), "" if j.get("via") == "formlabs"
                                 else j.get("sent_file") or j.get("file", ""), 60.0 * float(j.get("est_min") or 0),
                                 now=_time(j.get("at")) or now)
    for e in print_watch.look(cards, folder, now=now):
        if e["plate"] in plates:
            ends[e["plate"]] = {"how": e["how"], "ended": e["ended"]}
    try:
        os.makedirs(folder, exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(ends, fh)
        os.replace(path + ".tmp", path)
    except OSError:
        pass
    return ends


def plates(jobs: list, cards=None, since: str = "", folder: str = FOLDER, now: float | None = None) -> list[Plate]:
    """The plates with a case nobody marked yet, sent after ``since`` (ISO) and in the last DAYS days; those that ended
    first, the last ended on top."""
    now = _dt.datetime.now().timestamp() if now is None else now
    since = max(since or "", _dt.datetime.fromtimestamp(now - DAYS * 86400).isoformat())
    rows: dict = {}
    for j in jobs:
        if j.get("plate") and j.get("at", "") >= since:
            rows.setdefault(j["plate"], []).append(j)
    ends = _own_ends(rows, cards, folder, now)
    out, latest = [], {}
    for pid, js in rows.items():
        j = js[0]
        if j.get("via") != "file":
            who = (j.get("ip") or "", (j.get("printer") or "").lower())
            if j.get("at", "") > latest.get(who, ("", ""))[0]:
                latest[who] = (j["at"], pid)
    for pid, js in rows.items():
        if all(j.get("result") for j in js):
            continue
        j = js[0]
        if j.get("via") == "file":
            out.append(Plate(pid, js, FILE))
        elif j.get("end_how"):
            out.append(Plate(pid, js, ENDED, j["end_how"], _time(j.get("ended"))))
        elif pid in ends:
            out.append(Plate(pid, js, ENDED, ends[pid]["how"], ends[pid]["ended"]))
        else:
            card = None
            if latest.get((j.get("ip") or "", (j.get("printer") or "").lower()), ("", ""))[1] == pid:
                card = next((c for c in cards or [] if c.kind in ("printing", "paused") and zoe._same_printer(
                    {"host": j.get("ip"), "printer": j.get("printer")}, c)), None)
            out.append(Plate(pid, js, SENT, card=card))
    order = {ENDED: 0, SENT: 1, FILE: 2}
    return sorted(out, key=lambda p: (order[p.kind], -(p.ended or _time(p.job.get("at")) or 0)))


def printer_of(job: dict) -> tuple[str, dict]:
    """(its id, the printer) of a print log row; ("", {}) when this version does not know it."""
    name = job.get("profile") or job.get("printer") or ""
    return next(((k, p) for k, p in profiles.load("printers").items() if p.get("name") == name), ("", {}))


def bed(job: dict, boxes: list) -> tuple[float, float]:
    """The plate's width and depth; of a printer not known here, as much as the models take."""
    p = printer_of(job)[1].get("values") or {}
    x, y = float(p.get("bed_x") or 0), float(p.get("bed_y") or 0)
    if x > 0 and y > 0:
        return x, y
    return max([b[1][0] for b in boxes] + [100.0]) + 5, max([b[1][1] for b in boxes] + [60.0]) + 5


_WORDS = (("upperjaw", "mk_upper"), ("lowerjaw", "mk_lower"), ("antag", "mk_antag"), ("tissue", "mk_tissue"))


def model_name(name: str) -> tuple[str, str]:
    """What a model is, in short, from its file name: (key of a word or "", a tooth or the end of the name)."""
    stem = re.sub(r"\.(stl|obj|ply|3mf)$", "", os.path.basename(name or ""), flags=re.I)
    stem = re.sub(r"_fixed(?=$|-|_)", "", stem)
    low = stem.lower()
    m = re.search(r"tooth[_ -]?(\d\d)", low)
    if m:
        return "mk_die", m[1]
    for word, key in _WORDS:
        if word in low:
            return key, ""
    tail = re.sub(r"^.*?SOD\d+[-_ ]*", "", stem, flags=re.I) or stem
    tail = re.sub(r"^\d{3}-(?:[A-Z]-)+", "", tail).strip("-_ ") or tail            # "044-P-46-crown": the lab's own codes
    return "", tail[-22:]


def from_above(mesh) -> np.ndarray:
    """A model seen from above (height x width x RGBA, exactly its own box), lit from the upper left. Its triangles are
    painted from the lowest to the highest: 0.2 s for a jaw where plate_views.picture takes 4 s at this size, and a plate
    can hold twenty. Works on any thread and without a graphics card."""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QColor, QImage, QPainter
    small = mesh.decimated(40_000)
    lo, hi = small.bounds
    w, h = (max(8, int(round((hi[i] - lo[i]) * PX_MM))) for i in (0, 1))
    n = small.face_normals()
    up = n[:, 2] > 0.0
    tris, n = small.triangles[up], n[up]
    order = np.argsort(tris[:, :, 2].mean(axis=1), kind="stable")
    light = np.array([-0.35, 0.45, 0.82])
    shade = (0.30 + 0.70 * np.clip(n @ (light / np.linalg.norm(light)), 0.0, 1.0))[order]
    tone = (shade * 63).round().astype(int).clip(0, 63).tolist()
    pts = tris[order][:, :, :2]
    pts = np.stack([(pts[:, :, 0] - lo[0]) * 2 * w / max(hi[0] - lo[0], 1e-6),
                    (hi[1] - pts[:, :, 1]) * 2 * h / max(hi[1] - lo[1], 1e-6)], 2)
    img = QImage(2 * w, 2 * h, QImage.Format_RGBA8888)         # twice as large, then averaged
    img.fill(0)
    p = QPainter(img)
    p.setPen(Qt.NoPen)
    brushes = [QColor(*(int(c * k / 63) for c in (222, 214, 200))) for k in range(64)]
    last = -1
    for t, k in zip(pts.tolist(), tone):
        if k != last:
            p.setBrush(brushes[k])
            last = k
        p.drawConvexPolygon([QPointF(*t[0]), QPointF(*t[1]), QPointF(*t[2])])
    p.end()
    a = np.frombuffer(img.constBits(), np.uint8).reshape(2 * h, img.bytesPerLine() // 4, 4)[:, :2 * w].astype(np.float32)
    a[:, :, :3] *= a[:, :, 3:] / 255.0
    a = a.reshape(h, 2, w, 2, 4).sum(axis=(1, 3))
    rgb = np.divide(a[:, :, :3] * 255.0, a[:, :, 3:], out=np.zeros_like(a[:, :, :3]), where=a[:, :, 3:] > 0)
    return np.concatenate([rgb, a[:, :, 3:] / 4], axis=2).round().astype(np.uint8)


def read_plate(where: str, plate: Plate) -> list:
    """The plate's models as they stood, [{"job", "which", "name", "lo", "hi", "pic"}]: ``which`` = the model's place in its
    case, ``pic`` = it from above (RGBA). A plate whose models were not kept: no "pic", in rows on the plate."""
    from . import plate_views
    path = plate_views.find(where, plate.id)
    out = []
    if path and plate_views.standing(path):
        for j in plate.jobs:
            for k, m in enumerate(plate_views.models(path, j)):
                lo, hi = m.bounds
                out.append({"job": j, "which": k, "name": m.name, "lo": lo[:2].tolist(), "hi": hi[:2].tolist(),
                            "pic": from_above(m)})
    if out:
        return out
    names = [(j, k, n) for j in plate.jobs for k, n in enumerate(j.get("parts") or [j.get("file", "")])]
    w, d = bed(plate.job, [])
    cols = max(1, int(round((len(names) * w / d) ** 0.5)))
    rows = -(-len(names) // cols)
    for i, (j, k, n) in enumerate(names):
        x, y = (i % cols) * w / cols, d - (i // cols + 1) * d / rows
        out.append({"job": j, "which": k, "name": n, "lo": [x + 2, y + 2], "hi": [x + w / cols - 2, y + d / rows - 2], "pic": None})
    return out


def finish(store, plate: Plate, failed: dict) -> None:
    """The person's word for the whole plate: ``failed`` = {(job id, which model): what happened}; a case with none is good.
    Cases marked before, on any computer, stay as they are unless a model of theirs is marked now."""
    from .gui.history_dialog import folder_of, tell_zoe, tell_zoe_failed
    folder, good = folder_of(store), []
    for j in plate.jobs:
        mine = sorted((k, note) for (jid, k), note in failed.items() if jid == j.get("id"))
        for k, note in mine:
            history.mark_model(folder, j, k, note)
        if mine:
            tell_zoe_failed(store, j)
        elif not j.get("result"):
            good.append(j)
    if good:
        history.mark(folder, [j["id"] for j in good], "ok")
        for j in good:
            j.update(result="ok", note="")
        tell_zoe(store, good, "ok")
