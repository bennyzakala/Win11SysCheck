"""The printer agent (proposal 21, approved 2026-12-13): a small program with no window that runs on the lab's
server, reads the printers once a minute with UniSlicer's own code (fleet / network) and

1. puts the cards in a shared file on the office network (``<status share>\\fleet\\agent.json``) that every
   UniSlicer's "All printers" shows instead of asking the printers itself - so a Phrozen XL gets ONE short UDP
   status ask a minute from the whole lab, not one per open UniSlicer (never MQTT, never a held link);
2. puts them in UniSlicer Go (remote_status.Publisher), so the phone works at night and over the weekend.

It only READS the printers: no command (pause, stop...) exists here. Its own folder keeps its printer list,
its link to the Google account (remote.json) and a short log; nothing of it is in the production folders.

    UniSlicerAgent.exe              run (the server's Task Scheduler starts it at boot)
    UniSlicerAgent.exe --link       link to UniSlicer Go once: shows a code, asks before allowing the account
    UniSlicerAgent.exe --once       one look, then stop (for a check by hand)"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
import socket
import sys
import time

from . import fleet, network

VERSION = 1
LOOK_EVERY = 60.0                      # seconds between looks (an XL is asked at most once a minute anyway)
FRESH_FOR = 180.0                      # UniSlicer uses the agent's cards up to 3 minutes old, else looks itself
DEFAULT_FILE = r"\\mainserver\K\_unislicer\fleet\agent.json"
SETTINGS = "agent_settings.json"
LOG = "agent.log"
LOG_MAX = 512 * 1024
DEFAULT_NAME = "שרת המדפסות"


# ---- the shared file --------------------------------------------------------------------------------------

def card_to_dict(c: fleet.Card) -> dict:
    return dataclasses.asdict(c)


def card_from_dict(d: dict) -> fleet.Card | None:
    if not isinstance(d, dict) or not d.get("key"):
        return None
    names = {f.name for f in dataclasses.fields(fleet.Card)}
    c = fleet.Card(**{k: v for k, v in d.items() if k in names})
    c.warnings = [tuple(w) if isinstance(w, list) else w for w in (c.warnings or [])]
    return c


def write_cards(path: str, cards, now: float | None = None, name: str = "", go: bool = False,
                cams: dict | None = None) -> bool:
    """All the cards and when they were read, written atomically (a temporary file, then renamed). Never raises.
    ``go``: the agent itself puts them in UniSlicer Go (else a linked UniSlicer does, from this file)."""
    now = time.time() if now is None else now
    data = {"version": VERSION, "computer": socket.gethostname(), "name": name, "at": now, "go": bool(go),
            "written_at": _dt.datetime.fromtimestamp(now).isoformat(timespec="seconds"),
            "cards": [dict(card_to_dict(c), **(cams or {}).get(c.key, {})) for c in cards or []]}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def publishes(path: str) -> bool:
    """The agent puts the printers in UniSlicer Go itself (the lab's server may have no way out: then not)."""
    try:
        with open(path, encoding="utf-8") as fh:
            return bool(json.load(fh).get("go"))
    except (OSError, ValueError, AttributeError):
        return False


def read_cards(path: str, now: float | None = None, fresh_for: float = FRESH_FOR) -> list[fleet.Card] | None:
    """The agent's cards when the file was written in the last ``fresh_for`` seconds, else None (UniSlicer then
    looks itself, as before). A clock a little ahead on the server is not taken as stale."""
    now = time.time() if now is None else now
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        at = float(data.get("at", 0) or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if not isinstance(data.get("cards"), list) or now - at > fresh_for or at - now > fresh_for:
        return None
    cards = [c for c in (card_from_dict(d) for d in data["cards"]) if c is not None]
    # the time left is of the moment the agent looked, up to 3 minutes ago: counted from now it made every
    # end time that much late (the lab 24.12: an Asiga's card did not always match the printer's screen)
    age = max(0.0, now - at)
    return [dataclasses.replace(c, remaining_s=max(0.0, c.remaining_s - age))
            if c.kind == fleet.PRINTING_K and c.remaining_s is not None else c for c in cards]


def file_from_status_root(status_root: str) -> str:
    """The shared file next to ZOE's status folder (``...\\_unislicer\\status`` -> ``...\\_unislicer\\fleet``)."""
    if os.environ.get("UNISLICER_AGENT_FILE"):        # tests (and a lab that keeps it elsewhere)
        return os.environ["UNISLICER_AGENT_FILE"]
    root = (status_root or "").rstrip("\\/")
    if not root:
        return DEFAULT_FILE
    return os.path.join(os.path.dirname(root), "fleet", "agent.json")


def merge_own_sends(cards, now: float | None = None) -> list:
    """A Phrozen XL tells only "printing" in its short status answer: the time left and the bar of a print
    sent from THIS computer still come from this computer's own send record, as before the agent."""
    now = time.time() if now is None else now
    out = []
    for c in cards or []:
        if c.kind == fleet.PRINTING_K and c.remaining_s is None and c.layer is None:
            got = fleet._started_estimate(c.key, now)
            if got and (not c.file or c.file == got[0]):
                total = float(network.started_prints()[c.key].get("time_s", 0) or 0)
                c = dataclasses.replace(c, file=c.file or got[0], remaining_s=got[1], percent=c.percent if
                                        c.percent is not None or total <= 0 else
                                        max(0.0, min(100.0, 100.0 * (1.0 - got[1] / total))))
        out.append(c)
    return out


def with_own_formlabs(cards, tracker, watcher, now: float | None = None) -> list:
    """The agent's cards with this computer's Formlabs printers added. The lab's server has no PreForm Server
    (its agent runs with "formlabs": false), so since the agent the Formlabs printers were missing from
    "All printers" and from the phone: they are read here, from this computer's PreForm Server, as before
    the agent. An agent that has Formlabs cards itself is kept as it is. Never raises."""
    cards = list(cards or [])
    if watcher is None or any(str(c.key).startswith("formlabs:") for c in cards):
        return cards
    try:
        for dev in watcher.poll() or []:
            cards.append(fleet.formlabs_card(dev, tracker, now))
        if watcher.note:
            cards.append(fleet.formlabs_note_card(watcher.note))
    except Exception:
        pass
    return cards


def with_own_stratasys(cards, printers, tracker, queue=None, now: float | None = None) -> list:
    """The agent's cards with the Stratasys printers set up on this computer added (looked at from here, at most once
    a minute); one the agent has itself is not asked again."""
    cards = list(cards or [])
    there = {c.where for c in cards}
    mine = [p for p in printers or [] if p.kind == "stratasys" and p.host not in there]
    return cards + (fleet.collect(mine, tracker, queue, formlabs_fn=lambda: [], now=now) if mine else [])


# ---- the lab's shared send record (percent and time left for a Phrozen XL, whichever computer sent) ----------
# Each UniSlicer writes <fleet folder>\sends\<COMPUTER>.json: {host: {"file", "at", "time_s", "printer",
# "computer"}} - the last print it started on each printer. The agent reads them all: an XL answers only
# "busy" (one UDP status ask a minute, never more), so its bar and time left come from that record.

def sends_dir(agent_file: str) -> str:
    return os.path.join(os.path.dirname(agent_file), "sends")


def note_shared_send(folder: str, host: str, printer: str, file: str, time_s: float, at: float,
                     computer: str | None = None) -> bool:
    """Keep this computer's last started print on ``host`` in the shared record (atomic). Never raises."""
    if not host or not time_s or time_s <= 0:
        return False
    computer = computer or socket.gethostname()
    path = os.path.join(folder, computer + ".json")
    try:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        data[host] = {"file": file, "at": float(at), "time_s": float(time_s), "printer": printer, "computer": computer}
        os.makedirs(folder, exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(path + ".tmp", path)
        return True
    except (OSError, TypeError, ValueError):
        return False


def read_shared_sends(folder: str) -> dict:
    """{host: the latest record from any computer}."""
    best: dict = {}
    try:
        names = [n for n in os.listdir(folder) if n.lower().endswith(".json")]
    except OSError:
        return best
    for n in names:
        try:
            with open(os.path.join(folder, n), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        for host, rec in (data.items() if isinstance(data, dict) else ()):
            try:
                at, t = float(rec.get("at", 0)), float(rec.get("time_s", 0))
            except (AttributeError, TypeError, ValueError):
                continue
            if t > 0 and (host not in best or at > best[host]["at"]):
                best[host] = {"file": str(rec.get("file") or ""), "at": at, "time_s": t,
                              "computer": str(rec.get("computer") or "")}
    return best


def merge_shared_sends(cards, sends: dict, now: float | None = None) -> list:
    """A printing card with no time left gets it from the last print started on that printer (by its address),
    while that print should still run (plus the usual grace); the bar from the printer's own layers when it
    gives them (CS+ / LS+), else from the time. A file the printer names that is another one: left as is."""
    now = time.time() if now is None else now
    out = []
    for c in cards or []:
        rec = sends.get(c.where) if c.kind == fleet.PRINTING_K and c.remaining_s is None else None
        if rec and rec["at"] <= now <= rec["at"] + rec["time_s"] + fleet.STARTED_GRACE_S \
                and (not c.file or c.file == rec["file"]):
            left = max(0.0, rec["at"] + rec["time_s"] - now)
            pct = c.percent
            if pct is None or (not pct and not c.layer):
                pct = max(0.0, min(100.0, 100.0 * (now - rec["at"]) / rec["time_s"]))
            c = dataclasses.replace(c, file=c.file or rec["file"], remaining_s=left, percent=pct)
        out.append(c)
    return out


# ---- camera pictures (ZOE shows them; Sahar 13.12: a file it only reads, nothing asked from the server) ------

def plates_dir(agent_file: str) -> str:
    """Where every UniSlicer leaves the plate it last sent to each printer (ZOE's and Go's printer cards)."""
    return os.path.join(os.path.dirname(agent_file), "plates")


def plate_key(host: str, printer: str = "") -> str:
    """A printer's file name in the plates folder: its address (the same from every computer), else its name."""
    import re
    return re.sub(r"[^A-Za-z0-9._-]+", "_", (host or printer or "").strip()).strip("._") or "printer"


def write_plate(folder: str, key: str, record: dict, picture: bytes = b"") -> bool:
    """<folder>/<key>.json (and <key>.png): the plate last sent to that printer, written atomically, the
    picture first. Never raises."""
    try:
        os.makedirs(folder, exist_ok=True)
        rec = dict(record)
        if picture:
            png = os.path.join(folder, key + ".png")
            with open(png + ".tmp", "wb") as fh:
                fh.write(picture)
            os.replace(png + ".tmp", png)
            rec["picture"] = key + ".png"
        path = os.path.join(folder, key + ".json")
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(rec, fh, ensure_ascii=False, indent=1)
        os.replace(path + ".tmp", path)
        return True
    except (OSError, TypeError, ValueError):
        return False


def read_plates(folder: str) -> dict:
    """{key: record} of every printer's last sent plate."""
    out = {}
    try:
        names = [n for n in os.listdir(folder) if n.lower().endswith(".json")]
    except OSError:
        return out
    for n in names:
        try:
            with open(os.path.join(folder, n), encoding="utf-8") as fh:
                rec = json.load(fh)
            if isinstance(rec, dict):
                out[n[:-5]] = rec
        except (OSError, ValueError):
            pass
    return out


def cams_dir(agent_file: str) -> str:
    return os.path.join(os.path.dirname(agent_file), "cam")


def snapshot(p, path: str, settle: float = 1.0, max_s: float = 15.0) -> None:
    """One picture from the printer's camera into ``path`` (atomic): the video is turned on, one picture taken
    (after ``settle`` seconds - the first RTSP pictures can be grey), and the video turned off again."""
    url = network.camera_url(p)
    frames = None
    try:
        if url.lower().startswith("http://"):
            frames = network.mjpeg_frames(url, max_s=max_s)
        elif network.can_decode_video():
            frames = network.video_frames(url, max_s=max_s, fps=0)
        else:
            raise network.NetworkError("no video decoder for " + url)
        jpg, t0 = None, time.monotonic()
        for jpg in frames:
            if time.monotonic() - t0 >= settle:
                break
        if not jpg:
            raise network.NetworkError("the camera sent no picture")
    finally:
        if frames is not None:
            frames.close()            # the video link closed first (RTSP TEARDOWN), then the video turned off
        network.camera_off(p)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "wb") as fh:
        fh.write(jpg)
    os.replace(path + ".tmp", path)


# ---- the agent --------------------------------------------------------------------------------------------

def load_settings(folder: str) -> dict:
    st = {"name": DEFAULT_NAME, "fleet_file": DEFAULT_FILE, "formlabs": True, "formlabs_exe": "", "go": True,
          "cameras": True}
    try:
        with open(os.path.join(folder, SETTINGS), encoding="utf-8-sig") as fh:     # Notepad adds a BOM
            got = json.load(fh)
        if isinstance(got, dict):
            st.update({k: v for k, v in got.items() if k in st})
    except (OSError, ValueError):
        pass
    return st


class Runner:
    """One look at a time: read the printers, write the shared file, publish to UniSlicer Go when linked."""

    def __init__(self, folder: str, settings: dict | None = None, collect=None, publisher=None, log=None):
        self.folder = folder
        self.settings = settings or load_settings(folder)
        self.tracker = fleet.Tracker()
        self._collect = collect
        self._watcher = None
        self.publisher = publisher
        self.log = log or (lambda text: None)
        self.last_error = ""
        self.cams: dict = {}                     # card key -> {"cam_file", "cam_at"}: the last picture taken
        self._cam_errors: dict = {}

    def collect(self):
        if self._collect is not None:
            return self._collect()
        printers = network.load_printers(self.folder)
        fl = None
        if self.settings.get("formlabs"):
            if self._watcher is None:
                self._watcher = fleet.FormlabsWatcher(str(self.settings.get("formlabs_exe") or ""))
            fl = self._watcher.poll
        cards = fleet.collect(printers, self.tracker, None, formlabs_fn=fl or (lambda: []))
        if self._watcher is not None and self._watcher.note:
            cards.append(fleet.formlabs_note_card(self._watcher.note))
        return cards

    def _go(self):
        if self.publisher is None and self.settings.get("go"):
            from . import remote, remote_status
            cfg = remote.builtin_config()
            if cfg is None:
                return None
            self.publisher = remote_status.Publisher(cfg, self.folder, self.settings.get("name") or DEFAULT_NAME)
            self.publisher.plates_folder = plates_dir(self.settings["fleet_file"])
        return self.publisher

    def once(self, now: float | None = None) -> list:
        cards = merge_shared_sends(self.collect(), read_shared_sends(sends_dir(self.settings["fleet_file"])), now)
        pub, published = self._go(), False      # "go": false - no connection out of the server at all
        if pub is not None:
            from . import remote
            try:
                pub.publish(cards, now)
                published = True
            except remote.RemoteError as e:      # not linked / offline: the shared file still works
                self._note("go", str(e))
            except Exception as e:
                self._note("go", f"{type(e).__name__}: {e}")
        if self.settings.get("cameras") and self._collect is None:
            self.take_pictures(cards, now)
        if not write_cards(self.settings["fleet_file"], cards, now, self.settings.get("name", ""), published,
                           self.cams):
            self._note("file", "cannot write " + self.settings["fleet_file"])
        return cards

    def take_pictures(self, cards, now: float | None = None, snap=None, printers=None, wait: float = 30.0) -> None:
        """One picture from each printer with a camera (the CS+ / LS+; a Phrozen XL has none and is never
        asked), at the same time, into <fleet folder>/cam/<key>.jpg. A printer whose camera is busy (it serves
        only a few viewers) or does not answer keeps its last picture, with its time."""
        import threading
        snap = snap or snapshot
        folder = cams_dir(self.settings["fleet_file"])
        if printers is None:
            printers = network.load_printers(self.folder)
        printers = {p.id: p for p in printers}
        jobs = []
        for c in cards:
            p = printers.get(c.key)
            if not c.camera or c.kind == fleet.OFF or p is None or not network.has_camera_link(p):
                continue
            path = os.path.join(folder, c.key + ".jpg")

            def one(p=p, path=path, key=c.key):
                try:
                    snap(p, path)
                    self.cams[key] = {"cam_file": path, "cam_at": time.time() if now is None else now}
                    self._cam_errors.pop(key, None)
                except Exception as e:
                    text = f"{type(e).__name__}: {e}"
                    if self._cam_errors.get(key) != text:
                        self._cam_errors[key] = text
                        self.log(f"camera {p.name}: {text}")
            t = threading.Thread(target=one, daemon=True)
            t.start()
            jobs.append(t)
        end = time.time() + wait
        for t in jobs:
            t.join(max(0.0, end - time.time()))

    def _note(self, what: str, text: str):
        line = f"{what}: {text}"
        if line != self.last_error:              # a lasting problem is logged once, not every minute
            self.last_error = line
            self.log(line)

    def run(self, stop=None, every: float = LOOK_EVERY):
        """Look every ``every`` seconds until ``stop()`` says so; one failed look never stops the agent."""
        stop = stop or (lambda: False)
        while not stop():
            t0 = time.time()
            try:
                cards = self.once()
                if self.last_error.startswith("look:"):
                    self.last_error = ""
                    self.log(f"look: ok again, {len(cards)} printers")
            except Exception as e:
                self._note("look", f"{type(e).__name__}: {e}")
            while not stop() and time.time() - t0 < every:
                time.sleep(min(1.0, every))
        pub = self.publisher
        if pub is not None:
            pub.goodbye()


def default_folder() -> str:
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(sys.executable), "data")
    return os.path.join(os.path.expanduser("~"), ".unislicer-agent")


def file_log(folder: str):
    path = os.path.join(folder, LOG)

    def log(text: str):
        try:
            os.makedirs(folder, exist_ok=True)
            if os.path.exists(path) and os.path.getsize(path) > LOG_MAX:
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"{_dt.datetime.now():%Y-%m-%d %H:%M:%S}  {text}\n")
        except OSError:
            pass
    return log


def link(folder: str, ask=input, say=print, name: str = "") -> bool:
    """Link this agent to a UniSlicer Go account once, in a command window: shows the 8-character code, and
    asks here before the account that typed it is allowed (as "Allow" on UniSlicer's own screen)."""
    import threading
    from . import remote
    cfg = remote.builtin_config()
    if cfg is None:
        say("UniSlicer Go is not set up in this build.")
        return False
    done, result = threading.Event(), {"ok": False}
    claim = {"who": None}
    asked = threading.Event()

    def on_state(state, detail):
        if state == "pairing":
            say(f"\nבטלפון: UniSlicer Go > ⋮ > קישור מחשב, והקלד את הקוד:   {remote.pretty_code(detail)}\n"
                f"On the phone: UniSlicer Go > ⋮ > Link a computer, type the code:   {remote.pretty_code(detail)}")
        elif state == "linked":
            result["ok"] = True
            done.set()
        elif state == "error":
            say(f"({detail})")

    def on_claim(who):
        claim["who"] = who
        asked.set()

    agent = remote.Agent(cfg, folder, name or load_settings(folder).get("name") or DEFAULT_NAME,
                         on_state=on_state, on_claim=on_claim)
    agent.start()
    try:
        while not done.is_set():
            if asked.wait(1.0):
                asked.clear()
                yes = str(ask(f"\nלאשר לחשבון {claim['who']} לראות את המדפסות? (כן/לא)  "
                              f"Allow {claim['who']}? (y/n): ")).strip().lower()
                agent.answer_claim(yes in ("y", "yes", "כן", "כ"))
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        agent.stop(1.0)
    say("מקושר. Linked." if result["ok"] else "לא קושר. Not linked.")
    return result["ok"]


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    folder = default_folder()
    if "--folder" in argv:
        i = argv.index("--folder")
        folder = argv[i + 1]
    os.makedirs(folder, exist_ok=True)
    if "--link" in argv:
        return 0 if link(folder) else 1
    log = file_log(folder)
    runner = Runner(folder, log=log)
    if "--once" in argv:
        cards = runner.once()
        print(f"{len(cards)} printers -> {runner.settings['fleet_file']}" + (f"  ({runner.last_error})" if runner.last_error else ""))
        return 0
    log(f"start: {len(network.load_printers(folder))} printers, file {runner.settings['fleet_file']}")
    runner.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
