"""UniSlicer Go: the lab's printers on the owner's phone, from anywhere - VIEW ONLY - with notifications.

What the phone shows is what the "All printers" dashboard already knows (fleet.Card): nothing here asks a printer
anything (the lab's Phrozen XL froze on 2026-12-03 after being asked too often), and nothing can be sent back to a
printer - the page has no buttons and this side carries out no command.

How it travels (no port opened on the router, no connection held open):
* every PUBLISH_EVERY seconds UniSlicer makes one short HTTPS call to the lab's Firebase database with the cards
  (only when they changed) and a heartbeat (``info/seen``), signed in as this computer's device account
  (the one linked to the owner's Google account in More > Remote control);
* when a printer finishes / stops / needs someone / is about to finish, ``events`` makes a notification and
  ``Publisher`` hands it to the site's ``notify`` function (Netlify), which checks this computer's sign-in,
  finds its owner's phones and sends the push (Firebase Cloud Messaging). The owner chooses on the page which
  kinds arrive and the quiet hours;
* "the lab computer disconnected" is noticed by the site itself (a scheduled function) when the heartbeat stops
  without UniSlicer saying goodbye.

Standard library only; the tests feed it made-up cards and a stand-in database."""
from __future__ import annotations

import json
import os
import re
import time

from . import fleet, remote

PUBLISH_EVERY = 30.0               # seconds between looks at the cards (a call is made only when they changed)
HEARTBEAT_EVERY = 60.0             # "UniSlicer is running": the site warns when this stops for 5+ minutes
SOON_S = 600                       # "ends in 10 minutes"
OWNER_CHECK_EVERY = 300.0
CHECK_EVERY = 300.0                # the printers in the cloud are read back and put right when they are not ours
LOG_FILE, LOG_MAX = "go_log.jsonl", 200_000    # what was found and sent, in this computer's own folder
NOTIFY_PATH = "/.netlify/functions/notify"
RETRY_S = (20.0, 60.0, 120.0, 300.0)          # a notification that did not go out: tried again after these waits
KEEP_S = {"soon": 300.0}                      # ... until it says nothing new any more ("ends in 10 minutes")
KEEP_OTHER_S = 2 * 3600.0
EVENT_TYPES = ("done", "attention", "soon", "started")

_KEY_BAD = re.compile(r"[.$#\[\]/\s]+")


def safe_key(key: str) -> str:
    """A card key as a database key (no . $ # [ ] / allowed there)."""
    k = _KEY_BAD.sub("_", str(key or "")).strip("_")
    return k[:120] or "printer"


PLATE_WIDTH = 2160                            # the plate's picture on the phone: sharp also when zoomed in
PLATE_MAX_AGE_S = 3 * 24 * 3600               # a printer's last sent plate is shown for three days


def card_plates(cards, folder: str, now: float | None = None) -> dict:
    """{card key as in rows(): the plate last sent to that printer} from the lab's shared plates folder
    (fleet\\plates, written by every UniSlicer on a send), matched by the printer's address, else its name.
    A Formlabs printer: by its address or its serial name, the latest of them - PreForm Server gives one computer
    the printer's IPv4 address and another its IPv6 one (the lab 31.12: no Formlabs plate was ever seen in Go)."""
    from . import agent
    if not folder:
        return {}
    now = time.time() if now is None else now
    recs = agent.read_plates(folder)
    out, seen = {}, set()
    for c in cards or []:
        if c.kind == fleet.INFO:
            continue
        k = safe_key(c.key)
        while k in seen:
            k += "_"
        seen.add(k)
        if str(c.key).startswith("formlabs:"):
            serial = str(c.key)[len("formlabs:"):]
            keys = {agent.plate_key(x) for x in (c.address, serial) if x}
            mine = [r for n, r in recs.items() if r.get("via") == "formlabs" and (n in keys or r.get("serial") == serial)]
            rec = max(mine, key=lambda r: float(r.get("at", 0) or 0), default=None)
        else:
            rec = recs.get(agent.plate_key(c.where or "", c.name or ""))
        if rec and now - float(rec.get("at", 0) or 0) <= PLATE_MAX_AGE_S:
            out[k] = dict(rec, _folder=folder)
    return out


def plate_doc(rec: dict, width: int = PLATE_WIDTH) -> dict:
    """What the phone's plate screen reads: the picture (a small JPEG) and the cases on it."""
    import base64
    import io
    doc = {"at": int(float(rec.get("at", 0) or 0) * 1000), "printer": rec.get("printer", ""),
           "file": rec.get("file", ""), "computer": rec.get("computer", ""),
           "via": rec.get("via", ""),                          # "grabcad": opened there, not sent (the page says so)
           "cases": [{k: v for k, v in {"sod": c.get("sod", ""), "label": c.get("label", ""),
                                         "colour": c.get("colour", ""), "teeth": c.get("teeth", ""),
                                         "models": list(c.get("models") or [])[:40]}.items() if v not in ("", [])}
                     for c in rec.get("cases") or [] if isinstance(c, dict)][:60]}
    pic = os.path.join(rec.get("_folder", ""), rec.get("picture", "")) if rec.get("picture") else ""
    if pic and os.path.isfile(pic):
        try:
            from PIL import Image
            img = Image.open(pic).convert("RGB")
            if img.width > width:
                img = img.resize((width, max(1, int(img.height * width / img.width))), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=85)
            doc["jpg"] = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            pass
    return doc


def card_row(c: fleet.Card, now: float | None = None, plate: dict | None = None) -> dict:
    """What the phone needs for one card - names, state and progress only (no address of anything but the
    printer's last digits, no password, no API key)."""
    now = time.time() if now is None else now
    where = c.where or ""
    if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", where):
        where = "." + where.rsplit(".", 1)[1]                # the lab knows its printers by the last number
    row = {"name": c.name, "vendor": c.vendor, "where": where, "model": c.printer_id or "",
           "kind": c.kind, "state": c.state, "file": c.file, "layer": c.layer, "layers": c.layers,
           "percent": None if c.percent is None else round(float(c.percent), 1),
           "remaining_s": None if c.remaining_s is None else int(c.remaining_s),
           "ends_at": None if c.remaining_s is None else int((now + c.remaining_s) * 1000),
           "resin": c.resin, "error": (c.error or "")[:160], "queue": c.queue or None,
           "camera": True if getattr(c, "camera", False) else None,     # the phone may ask for its camera
           "plate": {"n": len(plate.get("cases") or []), "at": int(float(plate.get("at", 0) or 0) * 1000)}
           if plate else None}                                       # its last sent plate (plates/<key>)
    if c.materials:                                             # a Stratasys: its cartridges, as on the dashboard
        row["materials"] = [{"name": m["name"], "g": int(round(m["grams"])), "full": int(round(m["full"])), "colour": m["colour"],
                             **({"low": True} if m["low"] else {}), **({"missing": True} if m["missing"] else {})}
                            for m in c.materials[:12]]
    if c.waste_percent is not None:
        row["waste"] = int(round(c.waste_percent))
    row["own_queue"] = c.own_queue or None                      # jobs waiting in the printer's own queue
    return {k: v for k, v in row.items() if v not in (None, "")}


def rows(cards, now: float | None = None, plates: dict | None = None) -> dict:
    out = {}
    for c in cards or []:
        if c.kind == fleet.INFO:                       # "PreForm Server is starting": not a printer
            continue
        k = safe_key(c.key)
        while k in out:
            k += "_"
        out[k] = card_row(c, now, (plates or {}).get(k))
    return out


def _printing(r: dict | None) -> bool:
    return bool(r) and r.get("kind") == fleet.PRINTING_K


def events(prev: dict, cur: dict, soon_sent: set) -> list[dict]:
    """The notifications that the change from ``prev`` to ``cur`` (both from ``rows``) calls for. Nothing on the
    first look (prev empty): starting UniSlicer must not ring the phone for every printer."""
    out = []
    if not prev:
        for k, r in cur.items():                       # already near the end when UniSlicer starts: no "soon"
            if _printing(r) and 0 < r.get("remaining_s", SOON_S + 1) <= SOON_S:
                soon_sent.add((k, r.get("file", "")))
        return out
    for k, r in cur.items():
        p = prev.get(k)
        if p is None:
            continue
        name, file = r.get("name", ""), r.get("file") or p.get("file", "")
        kind, was = r.get("kind"), p.get("kind")
        ev = None
        if kind == fleet.DONE and was != fleet.DONE:
            ev = "done"
        elif kind == fleet.IDLE_K and _printing(p) and (
                (p.get("percent") or 0) >= 95 or 0 <= p.get("remaining_s", 10 ** 9) <= 180):
            ev = "done"                               # some printers go straight back to "ready" at the end
        elif kind in (fleet.ATTENTION, fleet.PAUSED_K) and was in (fleet.PRINTING_K, fleet.IDLE_K, fleet.QUEUE_K,
                                                                   fleet.DONE):
            ev = "attention"
        elif kind == fleet.PRINTING_K and was in (fleet.IDLE_K, fleet.QUEUE_K, fleet.DONE, fleet.OFF):
            ev = "started"
        if ev:
            out.append({"type": ev, "printer": name, "file": file, "state": r.get("state", ""),
                        "error": r.get("error", ""), "key": k})
        if _printing(r) and 0 < r.get("remaining_s", SOON_S + 1) <= SOON_S and (k, r.get("file", "")) not in soon_sent:
            soon_sent.add((k, r.get("file", "")))
            if ev != "started":
                out.append({"type": "soon", "printer": name, "file": r.get("file", ""), "key": k,
                            "minutes": max(1, round(r["remaining_s"] / 60))})
    return out


class Publisher:
    """Puts the dashboard's cards in the cloud for the phone; one short call at a time, never held open.
    Raises remote.RemoteError("not_linked") when this computer is not linked to a Google account."""

    def __init__(self, cfg: dict | None, folder: str | None = None, name: str = "", page_url: str = "",
                 post=None):
        self.cfg, self.folder, self.name = cfg, folder, name
        self.page_url = (page_url or (cfg or {}).get("pageURL", "")).rstrip("/")
        self.post = post or self._post
        self.fb: remote.Firebase | None = None
        self.last: dict = {}
        self.soon_sent: set = set()
        self.last_beat = 0.0
        self.last_owner_check = 0.0
        self.sent: list[dict] = []                     # the notifications handed to the site (last ones)
        self.plates_folder = ""                        # the lab's shared plates folder (fleet\\plates)
        self.plates_sent: dict = {}                    # card key -> the plate time put in the cloud
        self.last_check = None                         # when the printers in the cloud were last put or read back
        self._noted = None                             # the Formlabs plates of the last line in the log
        self.error = ""
        self.waiting: list[tuple[float, dict]] = []    # (since when, notification) not handed over yet
        self.tries, self.next_try = 0, 0.0

    def _notify(self, fb, evs: list[dict], now: float) -> None:
        """Hand the new notifications to the site, with those that failed before. The site answered "500" twice on
        27.12 and "401" once, and those alerts never reached the phone."""
        self.waiting += [(now, e) for e in evs]
        over = {(e["key"], "soon") for _, e in self.waiting if e["type"] == "done" and "key" in e}   # it ended meanwhile
        self.waiting = [(t, e) for t, e in self.waiting if now - t <= KEEP_S.get(e["type"], KEEP_OTHER_S)
                        and (e.get("key"), e["type"]) not in over][-50:]
        if not self.waiting or not (evs or now >= self.next_try):
            return
        batch = self.waiting[:20]                      # the site takes 20 at a time
        try:
            self.post(self.page_url + NOTIFY_PATH, {"idToken": fb.token(), "events": [e for _, e in batch]})
        except remote.RemoteError as e:                # the phone page still shows it; never stops publishing
            self.error = str(e)
            self.next_try = now + RETRY_S[min(self.tries, len(RETRY_S) - 1)]
            self.tries += 1
            if str(e).startswith("denied"):
                fb._expires = 0.0                      # its sign-in was not taken: a new one for the next try
            return
        self.waiting = self.waiting[len(batch):]
        self.sent = (self.sent + [e for _, e in batch])[-50:]
        self.error, self.tries, self.next_try = "", 0, 0.0

    def _firebase(self) -> remote.Firebase:
        st = remote.load_state(self.folder)
        if self.cfg is None or not st.get("owner") or not st.get("refresh_token"):
            raise remote.RemoteError("not_linked")
        if self.fb is None or self.fb.refresh_token != st.get("refresh_token"):
            self.fb = remote.Firebase(self.cfg, st["refresh_token"])
            self.fb.sign_in()
            if self.fb.refresh_token != st["refresh_token"] or st.get("uid") != self.fb.uid:
                st["refresh_token"], st["uid"] = self.fb.refresh_token, self.fb.uid
                remote.save_state(st, self.folder)
        return self.fb

    def _post(self, url: str, body: dict):
        return remote._request(url, "POST", body, timeout=20.0)

    def publish(self, cards, now: float | None = None) -> list[dict]:
        """Send what changed; returns the notifications asked for."""
        now = time.time() if now is None else now
        fb = self._firebase()
        if now - self.last_owner_check > OWNER_CHECK_EVERY:
            self.last_owner_check = now
            if fb.get(f"agents/{fb.uid}/owner") != remote.load_state(self.folder).get("owner"):
                st = remote.load_state(self.folder)
                for k in ("owner", "owner_email"):
                    st.pop(k, None)
                remote.save_state(st, self.folder)
                self.last = {}
                raise remote.RemoteError("not_linked")
        plates = card_plates(cards, self.plates_folder, now)
        cur = rows(cards, now, plates)
        soon = set(self.soon_sent)
        evs = events(self.last, cur, soon)
        if cur != self.last:
            fb.put(f"agents/{fb.uid}/printers", cur or None)
            self.last_check = now
        elif self.last_check is None or now - self.last_check >= CHECK_EVERY:
            self._put_right(fb, cur, now)
        self._note_plates(cards, plates, now)
        for k, rec in plates.items():                  # a plate's picture goes up once, when it is new
            if self.plates_sent.get(k) != rec.get("at"):
                fb.put(f"agents/{fb.uid}/plates/{k}", plate_doc(rec))
                self.plates_sent[k] = rec.get("at")
        for k in [k for k in self.plates_sent if k not in plates]:
            fb.put(f"agents/{fb.uid}/plates/{k}", None)
            self.plates_sent.pop(k)
        if cur != self.last or now - self.last_beat >= HEARTBEAT_EVERY:
            fb.patch(f"agents/{fb.uid}/info", {"name": self.name, "online": True, "closed": False,
                                               "seen": remote.SERVER_TIME, "app": "UniSlicer", "view_only": True,
                                               "offline_sent": None})
            self.last_beat = now
        self.last, self.soon_sent = cur, soon          # only now: a look that failed on the way is made again
        if self.page_url:
            self._notify(fb, evs, now)
        return evs

    def _put_right(self, fb, cur: dict, now: float) -> None:
        """Nothing changed for some minutes: what the cloud holds is read back, and put again when it is not what
        this computer sent. A wrong list stayed there for hours on a quiet day, since only a change was sent (the
        Form 4B's plate was missing on the phone while UniSlicer had it, Benny 1.1.2027)."""
        try:
            there = fb.get(f"agents/{fb.uid}/printers")
        except remote.RemoteError as e:                # not read: put again anyway
            there, why = None, str(e)
        else:
            why = ""
            if (there or {}) == json.loads(json.dumps(cur)):
                self.last_check = now
                return
        fb.put(f"agents/{fb.uid}/printers", cur or None)
        self.last_check = now
        if why:
            self._log(now, what="not_read", error=why[:120])
            return
        there = there if isinstance(there, dict) else {}
        diff = {}
        for k in sorted(set(there) | set(cur)):
            a, b = there.get(k), cur.get(k)
            if a != b:
                a, b = (x if isinstance(x, dict) else {} for x in (a, b))
                diff[k] = sorted(f for f in set(a) | set(b) if a.get(f) != b.get(f))
        self._log(now, what="put_right", fields=diff)

    def _note_plates(self, cards, plates: dict, now: float) -> None:
        """One line in the log when the plate found for a Formlabs printer changes (address, found or not)."""
        mine = {str(c.key): {"address": c.address, "plate": (plates.get(safe_key(c.key)) or {}).get("sent_at", "")}
                for c in cards or [] if str(c.key).startswith("formlabs:")}
        if mine != self._noted:
            self._noted = mine
            self._log(now, what="formlabs", printers=mine)

    def _log(self, now: float, **line) -> None:
        """No order numbers and no names of files: printers, fields and times only. Never raises."""
        try:
            from . import profiles
            folder = self.folder or profiles.USER_DIR
            path = os.path.join(folder, LOG_FILE)
            os.makedirs(folder, exist_ok=True)
            if os.path.isfile(path) and os.path.getsize(path) > LOG_MAX:
                os.replace(path, path + ".old")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)), **line},
                                    ensure_ascii=False) + "\n")
        except (OSError, TypeError, ValueError):
            pass

    def goodbye(self) -> None:
        """UniSlicer closes normally: the page says "closed" instead of warning that the computer vanished."""
        fb = self.fb
        if fb is None:
            return
        try:
            fb.patch(f"agents/{fb.uid}/info", {"online": False, "closed": True, "seen": remote.SERVER_TIME})
        except remote.RemoteError:
            pass


def describe(ev: dict, lang: str = "he") -> tuple[str, str]:
    """A notification's title and text (the site writes the same; kept here for the tests and the log)."""
    he = lang == "he"
    p, f = ev.get("printer", ""), ev.get("file", "")
    t = ev.get("type")
    if t == "done":
        return (f"✓ {p} סיימה" if he else f"✓ {p} finished"), f
    if t == "attention":
        return (f"⚠ {p} נעצרה – צריכה מישהו" if he else f"⚠ {p} stopped - needs someone"), \
            " · ".join(x for x in (f, ev.get("error") or ev.get("state", "")) if x)
    if t == "soon":
        m = ev.get("minutes", 10)
        return (f"⏱ {p} מסיימת בעוד {m} דק'" if he else f"⏱ {p} ends in {m} min"), f
    if t == "started":
        return (f"▶ {p} התחילה להדפיס" if he else f"▶ {p} started printing"), f
    return p, json.dumps(ev, ensure_ascii=False)[:120]
