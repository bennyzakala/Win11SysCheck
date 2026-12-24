"""When did a plate that was sent really end, and how long did it take (proposal 1, stage 2; the lab 24.12)?

Every plate sent to a printer from this computer is remembered in ~/.unislicer/watched_prints.json until its end is
seen in the dashboard's own reading of the printers (the agent's shared file, normally). Nothing is asked of a
printer here. What is written is what was seen:

* "seen"   - it was printing at one look and no longer at the next two: the end is known to the minute, and so is the
             time it took, when the start was seen too (a Phrozen starts with the sending; an Asiga build waits
             in the printer's queue, so its start is the first look that shows it printing after one that did not);
* "short"  - the same, but well before the estimated time: a print that was stopped looks just like this on a
             Phrozen XL (it says only "idle"), so it is not called printed;
* "failed" - the printer's own word says stopped or failed;
* "unseen" - UniSlicer was closed or the network was down at the end: it ended, nobody knows when - no time is made up.
"""
from __future__ import annotations

import json
import os
import time

from . import fleet

FILE = "watched_prints.json"
KEEP_DAYS = 7
GAP_S = 200.0           # looks further apart than this: what happened between them was not seen (one a minute)
AGAIN_S = 45.0          # the look that confirms an end is a new reading, not the same one shown again
SHORT = 0.7             # ended before this part of its estimated time: perhaps stopped


def _path(folder: str) -> str:
    return os.path.join(folder, FILE)


def load(folder: str) -> dict:
    try:
        with open(_path(folder), encoding="utf-8") as fh:
            d = json.load(fh)
        return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(folder: str, plates: dict) -> None:
    os.makedirs(folder, exist_ok=True)
    tmp = _path(folder) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(plates, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, _path(folder))


def remember(folder: str, plate: str, printer: str, host: str, file: str, est_s: float = 0.0,
             now: float | None = None) -> None:
    """A plate just sent to a printer."""
    if not plate:
        return
    now = time.time() if now is None else now
    plates = {k: v for k, v in load(folder).items() if now - float(v.get("at", 0) or 0) < KEEP_DAYS * 86400}
    plates[plate] = {"printer": printer or "", "host": host or "", "file": os.path.basename(file or ""), "at": now,
                     "est_s": float(est_s or 0)}
    try:
        _save(folder, plates)
    except OSError:
        pass


def _row(plate: str, rec: dict, how: str, end: float | None, note: str = "") -> dict:
    start = rec.get("start")
    real = round((end - start) / 60.0, 1) if end and start and end > start else None
    return {"plate": plate, "how": how, "ended": end, "real_min": real, "note": note,
            "printer": rec.get("printer", "")}


def look(cards, folder: str, now: float | None = None) -> list[dict]:
    """One look at the printers' cards: the plates that ended since the last, as rows for the print log
    ({"plate", "how", "ended", "real_min", "note", "printer"}), each once."""
    from .zoe import _failed_state, _same_printer, _stem
    now = time.time() if now is None else now
    plates = load(folder)
    before = json.dumps(plates, sort_keys=True)
    out = []

    def end(plate, how, at, note=""):
        out.append(_row(plate, plates.pop(plate), how, at, note))

    for card in cards or []:
        mine = sorted(((k, v) for k, v in plates.items() if _same_printer(v, card)), key=lambda kv: kv[1].get("at", 0))
        if not mine or card.kind == fleet.OFF:
            continue                                  # no answer is no news
        seen = _stem(card.file)
        running = card.kind in (fleet.PRINTING_K, fleet.PAUSED_K)
        # which of them the card speaks of: by the file it names, else (the XL, Formlabs) the last one sent to it
        named = [k for k, v in mine if seen and _stem(v.get("file", "")) == seen]
        current = named[-1] if named else (mine[-1][0] if not seen else None)
        for k, v in mine:
            last, watched = float(v.get("seen") or 0), float(v.get("look") or 0)
            v["look"] = now
            if running and k == current:
                v.pop("idle", None)
                if not v.get("seen"):
                    if card.vendor != "Asiga":
                        v["start"] = v["at"]          # it started with the sending
                    elif watched and now - watched <= GAP_S:
                        v["start"] = now
                v["seen"] = now
            elif last:                                # it was printing, and is not any more
                failed = k == current and (_failed_state(card.state) or _failed_state(card.error))
                if failed:
                    end(k, "failed", now if now - last <= GAP_S else None, card.state or card.error)
                elif not v.get("idle"):
                    v["idle"] = now                   # one look may be wrong (the XL's short answers): the next decides
                    v["exact"] = now - last <= GAP_S
                elif now - float(v["idle"]) >= AGAIN_S:
                    at = float(v["idle"]) if v.get("exact") else None
                    est, start = float(v.get("est_s") or 0), v.get("start")
                    whole = card.state in fleet.FINISHED or bool(card.layers and card.layer == card.layers)
                    short = bool(at and start and est and not whole and at - start < SHORT * est)
                    end(k, "short" if short else "seen" if at else "unseen", at)
            elif not running and k == current:
                sent, est = float(v.get("at") or 0), float(v.get("est_s") or 0)
                if now - sent < max(600.0, est + 1800.0 if not seen else 0.5 * est):
                    continue                          # it can hardly have been printed yet
                if not seen:
                    if card.vendor != "Asiga":
                        end(k, "unseen", None)
                elif _failed_state(card.state):
                    end(k, "failed", None, card.state)
                elif card.state in fleet.FINISHED or (card.layers and card.layer == card.layers):
                    end(k, "unseen", None)
    if json.dumps(plates, sort_keys=True) != before:
        try:
            _save(folder, plates)
        except OSError:
            return []                                 # told again at the next look, not twice
    return out
