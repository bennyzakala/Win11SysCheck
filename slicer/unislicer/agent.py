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


def write_cards(path: str, cards, now: float | None = None, name: str = "", go: bool = False) -> bool:
    """All the cards and when they were read, written atomically (a temporary file, then renamed). Never raises.
    ``go``: the agent itself puts them in UniSlicer Go (else a linked UniSlicer does, from this file)."""
    now = time.time() if now is None else now
    data = {"version": VERSION, "computer": socket.gethostname(), "name": name, "at": now, "go": bool(go),
            "written_at": _dt.datetime.fromtimestamp(now).isoformat(timespec="seconds"),
            "cards": [card_to_dict(c) for c in cards or []]}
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
    cards = [card_from_dict(d) for d in data["cards"]]
    return [c for c in cards if c is not None]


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


# ---- the agent --------------------------------------------------------------------------------------------

def load_settings(folder: str) -> dict:
    st = {"name": DEFAULT_NAME, "fleet_file": DEFAULT_FILE, "formlabs": True, "formlabs_exe": "", "go": True}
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
        return self.publisher

    def once(self, now: float | None = None) -> list:
        cards = self.collect()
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
        if not write_cards(self.settings["fleet_file"], cards, now, self.settings.get("name", ""), published):
            self._note("file", "cannot write " + self.settings["fleet_file"])
        return cards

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
