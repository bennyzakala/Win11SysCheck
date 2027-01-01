"""All the lab's printers at a glance (the printers dashboard): one card per printer - what it does, how far it
is, when it ends, what resin it has, what waits for it, and whether someone has to go to it.

Each kind reports what it can:
* network printers (Phrozen SDCP, Creality, OctoPrint, Moonraker, PrusaLink): state, file, layer of layers
  (network.printer_status). When the plate was sent from UniSlicer's queue the end time comes from its own
  estimate; otherwise from how fast the layers go between two looks.
* Formlabs printers: through PreForm Server, when it runs on this computer (GET /devices/) - state, the job and
  its layer, the time left, the resin tank and the cartridge (and how much resin is left in it).
* Asiga: the printer takes builds into its queue; its own state is not read yet (shown as such).

Pure logic (no Qt): fleet_dialog shows the cards; the tests feed it made-up answers."""
from __future__ import annotations

import re
import os
import time
from dataclasses import dataclass, field

from . import network, print_queue, stratasys

PRINTING = {"printing", "receiving file", "exposure test", "device test", "busy", "running", "preprint", "postprint"}
PAUSED = {"paused", "pausing"}
FINISHED = {"complete", "completed", "finished", "done"}
IDLE = {"idle", "ready", "standby", "operational", "stopped", "cancelled", "folder"}
ERROR_WORDS = ("error", "fail", "fault", "offline", "disconnected", "jam", "empty", "alarm")

# card kinds, worst first (the dashboard sorts by them and colours them)
ATTENTION, DONE, PRINTING_K, PAUSED_K, IDLE_K, QUEUE_K, OFF = "attention", "done", "printing", "paused", "idle", \
    "queue", "off"


@dataclass
class Card:
    key: str                         # NetPrinter.id, or "formlabs:<serial>"
    name: str
    vendor: str = ""                 # Phrozen / Formlabs / Asiga / ...
    where: str = ""                  # its address, or "PreForm Server"
    printer_id: str = ""             # the UniSlicer printer profile (its picture)
    kind: str = OFF                  # one of the card kinds above
    state: str = ""                  # the printer's own word
    file: str = ""
    layer: int | None = None
    layers: int | None = None
    percent: float | None = None
    remaining_s: float | None = None
    resin: str = ""                  # what is in it (Formlabs: the tank / cartridge)
    resin_left_ml: float | None = None
    queue: int = 0                   # jobs waiting for it in UniSlicer's queue
    next_job: str = ""
    next_need_ml: float | None = None
    warnings: list = field(default_factory=list)
    error: str = ""
    can_control: bool = False
    sdcp_links: int | None = None    # Phrozen XL (SDCP V2): computers the printer keeps an MQTT link to
    sdcp_links_max: int | None = None
    materials: list = field(default_factory=list)    # Stratasys: every cartridge {name, grams, full, colour, low, missing}
    waste_percent: float | None = None               # Stratasys: how full the waste container is
    own_queue: int = 0               # jobs in the printer's own queue (Stratasys)
    camera: bool = False             # a camera UniSlicer can show (the CS+, SDCP V3)
    address: str = ""                # a Formlabs printer's own address (``where`` says "PreForm Server")

    @property
    def error_kind(self) -> str:
        return error_code(self.error)

    @property
    def ends_at(self) -> float | None:
        return time.time() + self.remaining_s if self.remaining_s is not None else None


def _ml(text) -> float | None:
    """'12.4 ml' / '0.8 L' / 640 -> millilitres."""
    if isinstance(text, (int, float)):
        return float(text)
    m = re.search(r"([\d.]+)\s*(ml|mL|l|L)\b", str(text or ""))
    if not m:
        return None
    v = float(m.group(1))
    return v * 1000.0 if m.group(2).lower() == "l" else v


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def kind_of(state: str, err: str = "") -> str:
    s = (state or "").strip().lower()
    if err:
        return OFF
    if any(w in s for w in ERROR_WORDS):
        return ATTENTION
    if s in PAUSED:
        return PAUSED_K
    if "ready" in s or "idle" in s:
        return IDLE_K                       # Formlabs: READY_TO_PRINT is a free printer, not a printing one
    if s in PRINTING or "print" in s:
        return PRINTING_K
    if s in FINISHED:
        return DONE
    if s == "queue":
        return QUEUE_K
    if s in IDLE or not s:
        return IDLE_K
    return IDLE_K


class Tracker:
    """What the dashboard remembers between looks: when a printer's layer was last seen (for its speed) and
    which printers finished a print since the plate was last emptied."""

    def __init__(self):
        self.seen: dict = {}          # key -> (time, layer, file)
        self.speed: dict = {}         # key -> seconds per layer
        self.was_printing: dict = {}  # key -> the file it was printing
        self.finished: dict = {}      # key -> (file, when)
        self.emptied_files: dict = {}  # key -> the file whose plate was emptied

    def layer_rate(self, key: str, file: str, layer, now: float) -> float | None:
        if layer is None:
            return self.speed.get(key)
        prev = self.seen.get(key)
        self.seen[key] = (now, layer, file)
        if prev and prev[2] == file and layer > prev[1] and now > prev[0]:
            s = (now - prev[0]) / (layer - prev[1])
            old = self.speed.get(key)
            self.speed[key] = s if old is None else 0.6 * old + 0.4 * s     # steadier than one sample
        elif prev and prev[2] != file:
            self.speed.pop(key, None)
        return self.speed.get(key)

    def note(self, card: Card, now: float) -> None:
        """A printer seen printing and now idle has finished: its plate waits to be emptied (until the user
        says it is, or it starts again)."""
        if card.kind == PRINTING_K:
            self.was_printing[card.key] = card.file
            self.finished.pop(card.key, None)
            self.emptied_files.pop(card.key, None)
        elif card.kind in (IDLE_K, DONE) and card.key in self.was_printing:
            self.finished[card.key] = (card.file or self.was_printing.pop(card.key), now)
            self.was_printing.pop(card.key, None)
        # an idle printer still showing an old print at its last layer is NOT taken as finished: the lab's LS+
        # showed "480 / 480" long after its plate was emptied - only a print seen ending here counts
        if card.key in self.finished and card.kind in (IDLE_K, DONE):
            card.kind = DONE
            if not card.file:
                card.file = self.finished[card.key][0]

    def emptied(self, key: str, file: str = "") -> None:
        f = self.finished.pop(key, None)
        if f or file:
            self.emptied_files[key] = f[0] if f else file

    def from_agent(self, cards, queue=None, now: float | None = None) -> list:
        """The printer agent's cards (read on the server) shown here: this computer's own queue on them, and a
        plate emptied here no longer shown "done" (the agent cannot know it was emptied)."""
        now = time.time() if now is None else now
        for c in cards:
            if c.key in self.emptied_files and c.kind == DONE and self.emptied_files[c.key] == c.file:
                c.kind = IDLE_K
            elif c.kind == PRINTING_K:
                self.emptied_files.pop(c.key, None)
            if queue is not None and c.key != "formlabs:note":
                _queue_info(c, queue, c.key)
        return cards


def _queue_info(card: Card, queue: print_queue.Queue | None, printer_key: str) -> None:
    if queue is None:
        return
    waiting = queue.for_printer(printer_key, waiting_only=True)
    card.queue = len(waiting)
    if waiting:
        card.next_job = waiting[0].name or ""
        card.next_need_ml = _ml(waiting[0].material)


def _sent_estimate(queue: print_queue.Queue | None, printer_key: str, file: str, now: float) -> float | None:
    """Seconds left from UniSlicer's own estimate, when this file was sent from the queue."""
    if queue is None or not file:
        return None
    stem = re.sub(r"\.[^.]+$", "", file).lower()
    for j in queue.for_printer(printer_key):
        if j.state == "sent" and j.time_s and j.sent and stem and stem in (j.name or j.path).lower():
            return max(0.0, j.sent + j.time_s - now)
    return None


STARTED_GRACE_S = 1800.0     # a started print's estimate is trusted until this long after it should have ended


def _started_estimate(printer_id: str, now: float):
    """(file, seconds left) from the print UniSlicer started on this printer, or None when there is none
    or it should have ended long ago (the printer is busy with a print started some other way)."""
    rec = network.started_prints().get(printer_id)
    if not rec:
        return None
    try:
        at, t = float(rec.get("at", 0)), float(rec.get("time_s", 0))
    except (TypeError, ValueError):
        return None
    if t <= 0 or now < at or now > at + t + STARTED_GRACE_S:
        return None
    return str(rec.get("file") or ""), max(0.0, at + t - now)


def guess_printer_id(name: str, kind: str = "") -> str:
    """The UniSlicer printer profile a network printer's name points to ("Sonic LS+" -> phrozen_sonic_ls_plus,
    "Sonic XL 4K PLUS" -> phrozen_sonic_xl_4k_plus) - its picture on the card; "" when none or several match.
    A lone number the lab added to tell its printers apart ("Sonic CS+ /1", "CS+/2") is dropped when the name
    matches nothing with it ("ULTRA 50" keeps its 50)."""
    from . import profiles

    def words(t, numbers=True):
        t = t.lower().replace("+", " plus ")
        return [w for w in re.split(r"[^a-z0-9]+", t)
                if w and w not in ("phrozen", "asiga", "formlabs", "dental")
                and (numbers or not (w.isdigit() and len(w) <= 2))]

    def match(want):
        if not want:
            return ""
        best, hits = 0, []
        for pid, prof in profiles.load("printers").items():
            if prof.get("hidden") or prof.get("replaced_by"):
                continue
            have = words(prof.get("name", ""))
            if have and have == want:
                return pid
            score = len(set(want) & set(have)) if set(want) <= set(have) else 0
            if score > best:
                best, hits = score, [pid]
            elif score and score == best:
                hits.append(pid)
        return hits[0] if len(hits) == 1 else ""
    return match(words(name or "")) or match(words(name or "", numbers=False))


def error_code(err: str) -> str:
    """What an unreachable printer's error means: "refused" (WinError 10061 - another device has its old
    address, or its network service is off), "timeout", "unreachable", or "" (shown as it came)."""
    e = (err or "").lower()
    if "10061" in e or "refused" in e:
        return "refused"
    if "10060" in e or "timed out" in e or "timeout" in e:
        return "timeout"
    if "unreachable" in e or "10065" in e or "10051" in e:
        return "unreachable"
    return ""


def network_card(p: network.NetPrinter, status: dict | None, err: str, tracker: Tracker,
                 queue: print_queue.Queue | None = None, now: float | None = None) -> Card:
    now = time.time() if now is None else now
    vendor = {"sdcp": "Phrozen", "asiga": "Asiga", "asiga_cure": "Asiga", "stratasys": "Stratasys", "folder": ""}.get(p.kind, p.kind.title())
    st = status or {}
    card = Card(key=p.id, name=p.name or p.host, vendor=vendor, where=p.host,
                printer_id=p.printer_id or guess_printer_id(p.name or "", p.kind) or _formlabs_unit(p.name or ""),
                state=str(st.get("state", "") or ""), file=str(st.get("file", "") or ""),
                layer=st.get("layer") if isinstance(st.get("layer"), int) else None,
                layers=st.get("layers") if isinstance(st.get("layers"), int) else None,
                percent=_num(st.get("percent")), error=err,
                can_control=network.can_control(p.kind))
    if isinstance(st.get("sdcp_links"), int):
        card.sdcp_links = st["sdcp_links"]
        card.sdcp_links_max = st.get("sdcp_links_max") if isinstance(st.get("sdcp_links_max"), int) else None
    card.kind = kind_of(card.state, err)
    if p.kind == "stratasys":
        card.printer_id = p.printer_id or guess_printer_id(p.name or "") or "stratasys_j5_dentajet"
        card.materials, card.waste_percent = list(st.get("materials") or []), st.get("waste_percent")
        card.own_queue = int(st.get("own_queue") or 0)
        for m in card.materials:
            if m["missing"] or m["low"]:
                card.warnings.append(("no_material" if m["missing"] else "low_material", m["name"], m["grams"]))
        if card.waste_percent is not None and card.waste_percent >= stratasys.WASTE_FULL:
            card.warnings.append(("waste_full", card.waste_percent))
    card.camera = not err and card.sdcp_links is None and network.has_camera_link(p)
    if card.percent is None and card.layer is not None and card.layers:
        card.percent = 100.0 * card.layer / card.layers
    if card.kind == PRINTING_K:
        # an Asiga's build waits in the printer's own queue until it is started there: the time it was sent says
        # nothing about its end, and the printer counts its time left itself
        card.remaining_s = None if p.kind == "asiga" else _sent_estimate(queue, p.id, card.file, now)
        if card.remaining_s is None and isinstance(st.get("remaining_s"), (int, float)):
            card.remaining_s = float(st["remaining_s"])          # the printer's own count (Asiga)
        rate = tracker.layer_rate(p.id, card.file, card.layer, now)
        if card.remaining_s is None and rate and card.layers and card.layer is not None:
            card.remaining_s = max(0.0, (card.layers - card.layer) * rate)
        if card.remaining_s is None and card.layer is None:   # the XL tells only "printing"
            got = _started_estimate(p.id, now)
            if got and (not card.file or card.file == got[0]):
                card.file = card.file or got[0]
                card.remaining_s = got[1]
                total = float(network.started_prints()[p.id].get("time_s", 0) or 0)
                if card.percent is None and total > 0:      # the bar of a print UniSlicer started (the XL)
                    card.percent = max(0.0, min(100.0, 100.0 * (1.0 - got[1] / total)))
    elif (card.kind in (IDLE_K, DONE) and not err and network.started_prints().get(p.id)
          and now > float(network.started_prints()[p.id].get("at", 0) or 0) + 120.0):
        network.forget_started(p.id)           # that print is over: a later one started by hand is not it
    _queue_info(card, queue, p.id)
    tracker.note(card, now)
    return card


# ---------------------------------------------------------------- Formlabs (PreForm Server)
def _dig(d, *keys):
    """The first value under any of ``keys``, searching nested dicts / lists (PreForm Server's device answer
    nests the job under printer_status / current_print_run; the exact shape changes between versions)."""
    want = {k.lower() for k in keys}
    stack = [d]
    while stack:
        x = stack.pop(0)
        if isinstance(x, dict):
            for k, v in x.items():
                if str(k).lower() in want and v not in (None, "", [], {}):
                    return v
            stack.extend(v for v in x.values() if isinstance(v, (dict, list)))
        elif isinstance(x, list):
            stack.extend(v for v in x if isinstance(v, (dict, list)))
    return None


def _formlabs_unit(product: str) -> str:
    """The picture id of a Formlabs post-processing unit PreForm Server lists with the printers ("Form Cure L"):
    its own photo, never a printer's ("" for the ones without one - Form Cure, Form Wash)."""
    n = re.sub(r"[^a-z0-9]+", " ", (product or "").lower()).strip()
    return "formlabs_form_cure_l" if re.search(r"cure ?l\b", n) else ""


def formlabs_card(dev: dict, tracker: Tracker, now: float | None = None) -> Card:
    now = time.time() if now is None else now
    serial = str(dev.get("id") or dev.get("serial") or dev.get("name") or "?")
    product = str(dev.get("product_name") or dev.get("machine_type_id") or "Formlabs")
    pstat = dev.get("printer_status") if isinstance(dev.get("printer_status"), dict) else {}
    run = _dig(dev, "current_print_run") or {}
    state = str(_dig(pstat, "status", "state") or dev.get("status") or "")
    if isinstance(run, dict) and run and str(_dig(run, "status") or "").upper() in ("PRINTING", "PREPRINT", "POSTPRINT"):
        state = state or "printing"
    card = Card(key="formlabs:" + serial, name=f"{product} · {serial}" if serial not in product else product,
                vendor="Formlabs", where="PreForm Server", state=state.lower(), address=str(dev.get("ip_address") or ""))
    pid = {"form 4b": "formlabs_form4b", "form 4bl": "formlabs_form4bl", "form 4": "formlabs_form4",
           "form 4l": "formlabs_form4l", "form 3+": "formlabs_form3_plus", "form 3l": "formlabs_form3l"}
    card.printer_id = pid.get(product.lower().replace("_", " ").strip(), "") or _formlabs_unit(product)
    if isinstance(run, dict) and run:
        card.file = str(_dig(run, "name", "print_name", "job_name") or "")
        card.layer = int(_num(_dig(run, "currently_printing_layer", "current_layer")) or 0) or None
        card.layers = int(_num(_dig(run, "layer_count", "total_layers")) or 0) or None
        ms = _num(_dig(run, "estimated_print_time_remaining_ms", "estimated_time_remaining_ms"))
        card.remaining_s = ms / 1000.0 if ms is not None else None
        if card.layer and card.layers:
            card.percent = 100.0 * card.layer / card.layers
        if str(_dig(run, "status") or "").upper() in ("PRINTING", "PREPRINT", "POSTPRINT", "PAUSING", "PAUSED"):
            state = str(_dig(run, "status")).lower()
            card.state = state
    if card.remaining_s is None:
        ms = _num(dev.get("estimated_print_time_remaining_ms"))
        if ms is not None and ms > 0 and card.state in ("printing", "paused", "pausing", "preprint"):
            card.remaining_s = ms / 1000.0
    card.kind = kind_of(card.state)
    if dev.get("is_connected") is False or str(dev.get("connection_type", "")).upper() == "DISCONNECTED":
        card.kind, card.error = OFF, "not connected"
    _formlabs_time_percent(card, now)
    tank = dev.get("tank_status") if isinstance(dev.get("tank_status"), dict) else {}
    cart = dev.get("cartridge_status")
    cart = cart[0] if isinstance(cart, list) and cart else (cart if isinstance(cart, dict) else {})
    resin = _dig(cart, "material_name", "material", "display_name") or _dig(tank, "material_name", "material")
    carts = dev.get("cartridge_data") if isinstance(dev.get("cartridge_data"), dict) else {}
    carts = [c for k, c in carts.items() if k and isinstance(c, dict) and c.get("cartridgeMaterialCode")]
    if not resin and (carts or dev.get("tank_material_code")):
        code = (carts[0].get("cartridgeMaterialCode") if carts else "") or dev.get("tank_material_code", "")
        resin = FORMLABS_CODES.get(code, code)
    card.resin = str(resin or "")
    left = _num(_dig(cart, "remaining_volume_ml", "volume_remaining_ml", "remaining_ml"))
    if left is None:
        left = _num(_dig(cart, "remaining_volume", "volume_remaining"))
    if left is None and carts:
        vals = [_num(c.get("cartridgeOriginalVolume_mL")) - _num(c.get("cartridgeEstimatedVolumeDispensed_mL"))
                for c in carts if (_num(c.get("cartridgeOriginalVolume_mL")) or 0) > 0
                and _num(c.get("cartridgeEstimatedVolumeDispensed_mL")) is not None]
        left = float(sum(vals)) if vals else None          # Form 4BL: two cartridges
    card.resin_left_ml = left
    if card.resin_left_ml is not None and card.resin_left_ml < 100:
        card.warnings.append(("low_resin", card.resin_left_ml))
    tracker.note(card, now)
    return card


def _formlabs_time_percent(card: Card, now: float) -> None:
    """The lab's PreForm Server (2026-12-07) gives a printing Form 4B / 4BL only its time left: no layer, no
    total, no file name. The bar then goes by time: the print's whole length is its time left when first seen
    printing, kept in ~/.unislicer/started_prints.json so a restart of the dashboard does not lose it. A print
    first seen half way shows from that point on (its earlier half is unknown)."""
    key = card.key
    rec = network.started_prints().get(key)
    if card.kind != PRINTING_K or card.remaining_s is None:
        if card.kind in (IDLE_K, DONE, OFF) and rec is not None and card.kind != OFF:
            network.forget_started(key)
        return
    if card.percent is not None:
        return
    rem = float(card.remaining_s)
    if rec is not None:
        at, total = float(rec.get("at", 0) or 0), float(rec.get("time_s", 0) or 0)
        predicted = at + total - now
        if total <= 0 or rem > predicted + max(1800.0, 0.25 * total):    # a new, longer print
            rec = None
    if rec is None:
        rec = {"file": card.file, "at": now, "time_s": rem}
        network.started_prints()[key] = rec
        network._save_started()
    total = float(rec["time_s"])
    if rem > total:                          # the printer's estimate grew a little: the print is longer
        total = rem + (now - float(rec["at"]))
    if total > 0:
        card.percent = max(0.0, min(100.0, 100.0 * (1.0 - rem / total)))


FORMLABS_CODES = {"FLGPGR05": "Grey V5", "FLGPBK05": "Black V5", "FLGPWH05": "White V5", "FLGPCL05": "Clear V5",
                  "FLGPGR04": "Grey V4", "FLGPCL04": "Clear V4", "FLGPBK04": "Black V4", "FLGPWH04": "White V4"}


def real_devices(devs) -> list[dict]:
    """Only the lab's own Formlabs machines. PreForm Server also lists every machine TYPE it can prepare for
    ("Form 2", "Fuse 1", "Form Cell"... - no serial name, the lab saw them all as cards); a real machine has
    its own name ("Form4-DelicateFawn") or an address."""
    out = []
    for d in devs or []:
        if not isinstance(d, dict):
            continue
        ident = str(d.get("id") or d.get("serial") or d.get("name") or "").strip()
        product = str(d.get("product_name") or d.get("machine_type_id") or "").strip()
        has_ip = any(str(d.get(k) or "").strip() for k in ("ip_address", "ip", "address"))
        if d.get("is_virtual") or d.get("virtual") or str(d.get("connection_type", "")).upper() == "VIRTUAL" \
                or str(d.get("status", "")).lower() == "virtual printer":
            continue                       # PreForm Server's "virtual printers" (one per machine type)
        if not has_ip and (not ident or ident.replace(" ", "").lower() == product.replace(" ", "").lower()):
            continue
        out.append(d)
    return out


def _dump_devices(r) -> None:
    """PreForm Server's raw answer, kept in ~/.unislicer/formlabs_devices.json (to check the cards against)."""
    try:
        import json
        d = os.path.join(os.path.expanduser("~"), ".unislicer")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "formlabs_devices.json"), "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def formlabs_serial(printer: str, devices) -> str:
    """The serial name ("Form4-...") of the Formlabs printer a plate was sent to by its address or serial name; ""
    when PreForm Server does not list it."""
    printer = (printer or "").strip()
    for d in devices or []:
        if printer and printer in (str(d.get("ip_address") or ""), str(d.get("id") or "")):
            return str(d.get("id") or "")
    return ""


def formlabs_devices(timeout: float = 2.0) -> list[dict]:
    """The printers PreForm Server knows, if it runs on this computer ([] when it does not)."""
    from . import formlabs
    try:
        c = formlabs.Client(timeout=timeout)
        _, r = c.request("GET", "/devices/", timeout=timeout)
        return real_devices((r or {}).get("devices", []) or [])
    except Exception:
        return []


class FormlabsWatcher:
    """The dashboard's link to the Formlabs printers. PreForm Server knows them only while it runs - the lab's
    dashboard showed no Formlabs printer at all while it was closed - so: started in the background when it is
    installed (never waited for: the other printers' cards come at once), the printers looked for on the
    network once it answers (and again every few minutes), then read on every look. ``note`` says where it is:
    "not_installed", "starting", "searching", "no_printers" or "" (printers shown)."""

    REDISCOVER_S = 300.0

    def __init__(self, exe: str = "", port: int | None = None):
        from . import formlabs
        self.exe = formlabs.find_server(exe)
        self.client = formlabs.Client(port=port or formlabs.DEFAULT_PORT, timeout=4.0)
        self.started_here = False
        self._starting = None
        self._last_discover = float("-inf")       # look for the printers on the first answer
        self.note = ""

    def _start(self):
        import threading
        if self._starting is not None and self._starting.is_alive():
            return
        self.started_here = True

        def run():
            try:
                self.client.start(self.exe)
            except Exception:
                pass
        self._starting = threading.Thread(target=run, name="preform-server", daemon=True)
        self._starting.start()

    def poll(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        from . import preform_update
        if preform_update.busy():                  # being updated: not started again under the update's feet
            self.note = "starting"
            return []
        if not self.client.running():
            if not self.exe:
                self.note = "not_installed"
                return []
            self._start()
            self.note = "starting"
            return []
        try:
            if now - self._last_discover > self.REDISCOVER_S:
                self.note = "searching"
                self._last_discover = now
                try:
                    self.client.discover(8)
                except Exception:                  # not done in our 4 seconds: it goes on there; the known ones
                    pass                           # are read all the same (they were gone until the next look)
            _, r = self.client.request("GET", "/devices/", timeout=4.0)
            _dump_devices(r)
            devs = real_devices((r or {}).get("devices", []) or [])
        except Exception:
            devs = []
        self.note = "" if devs else "no_printers"
        return devs

    def stop(self):
        """Close PreForm Server when the dashboard started it (not when it was already running)."""
        if self.started_here:
            try:
                self.client.stop()
            except Exception:
                pass


# ---------------------------------------------------------------- the whole board
def check_next_job(card: Card) -> None:
    """A warning when the resin left will not do for the next plate waiting for this printer."""
    if card.next_need_ml and card.resin_left_ml is not None and card.resin_left_ml < card.next_need_ml:
        card.warnings.append(("not_enough", card.resin_left_ml, card.next_need_ml))
    if card.warnings and card.kind not in (OFF,):
        card.kind = ATTENTION if card.kind != PRINTING_K else card.kind


INFO = "info"                # not a printer: what the Formlabs link is doing (PreForm Server starting, ...)
ORDER = {ATTENTION: 0, DONE: 1, PRINTING_K: 2, PAUSED_K: 3, IDLE_K: 4, QUEUE_K: 5, OFF: 6, INFO: 7}


def formlabs_note_card(note: str) -> Card:
    return Card(key="formlabs:note", name="Formlabs", vendor="Formlabs", where="PreForm Server",
                printer_id="formlabs_form4b", kind=INFO, state=note)


def summary(cards: list[Card]) -> dict:
    """Counts per kind and the printer that ends next."""
    out = {k: 0 for k in ORDER}
    for c in cards:
        out[c.kind] = out.get(c.kind, 0) + 1
    ending = [c for c in cards if c.kind == PRINTING_K and c.remaining_s is not None]
    nxt = min(ending, key=lambda c: c.remaining_s) if ending else None
    out["next"] = (nxt.name, nxt.remaining_s) if nxt else None
    return out


def collect(printers: list[network.NetPrinter], tracker: Tracker, queue: print_queue.Queue | None = None,
            status_fn=None, formlabs_fn=None, now: float | None = None) -> list[Card]:
    """Ask every printer (in the caller's thread - the dashboard runs it in the background) and make the cards.
    One printer off never stops the others."""
    status_fn = status_fn or network.printer_status
    formlabs_fn = formlabs_fn if formlabs_fn is not None else formlabs_devices
    cards = []
    for p in printers:
        if p.kind == "asiga_cure":
            continue                               # the curing unit: shown with its printers' builds, not alone
        if p.kind == "folder":
            st, err = {"state": "folder"}, ""
        else:
            try:
                st, err = status_fn(p), ""
            except Exception as exc:
                st, err = None, str(exc) or type(exc).__name__
        cards.append(network_card(p, st, err, tracker, queue, now))
    for dev in formlabs_fn() or []:
        cards.append(formlabs_card(dev, tracker, now))
    for c in cards:
        check_next_job(c)
    return cards
