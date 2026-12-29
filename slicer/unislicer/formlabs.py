"""Sending prints to Formlabs printers (Form 4/4B, Form 3+/3B+...) through Formlabs' own Local API.

Formlabs printers only take jobs prepared by PreForm, so the work goes through PreFormServer: Formlabs'
free background program (a zip from Formlabs' "API downloads" page, no account needed for printers on the
local network) or PreForm itself (File > Start PreForm Server). UniSlicer sends the models it arranged and
turned, PreForm makes the layers with the chosen Formlabs material, and the job goes to the printer.

API (0.9.x): http://localhost:44388 - POST /scene/, POST /scene/{id}/import-model/, auto-orient,
auto-support, auto-layout, GET print-validation, POST estimate-print-time, POST /discover-devices/,
GET /devices/, POST /scene/{id}/print/, POST save-form. Long calls run with ?async=true and are polled at
/operations/{id}/. Standard library only."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Callable

DEFAULT_PORT = 44388
DOWNLOAD_PAGE = "https://formlabs.com/support/Formlabs-API-downloads-and-release-notes/"
EXE_NAMES = ("PreFormServer.exe", "PreFormServer")


class FormlabsError(RuntimeError):
    """A PreFormServer error, with Formlabs' stable error code (e.g. PRINTER_IP_NOT_FOUND)."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


def candidate_paths() -> list[str]:
    """Where PreFormServer is usually unzipped (there is no installer, so these are conventions)."""
    out = []
    for env, sub in (("LOCALAPPDATA", r"Formlabs\PreFormServer"), ("LOCALAPPDATA", "PreFormServer"),
                     ("ProgramFiles", r"Formlabs\PreFormServer"), ("ProgramFiles", "PreFormServer"),
                     ("USERPROFILE", r"Downloads\PreFormServer"), ("USERPROFILE", r"Desktop\PreFormServer")):
        base = os.environ.get(env)
        if base:
            out.append(os.path.join(base, sub, EXE_NAMES[0]))
    for name in EXE_NAMES:
        found = shutil.which(name)
        if found:
            out.append(found)
    return out


def find_server(saved: str = "") -> str:
    """Path of PreFormServer: the one the user chose, else the first usual place that has it ("" = not found)."""
    for p in ([saved] if saved else []) + candidate_paths():
        if p and os.path.isfile(p):
            return p
    return ""


class Client:
    """A small Local API client (urllib)."""

    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT, timeout: float = 620.0):
        # 127.0.0.1, not "localhost": Windows tries IPv6 (::1) first, and against a server listening on IPv4
        # only every request would wait for that attempt to fail
        self.base = f"http://{host}:{int(port)}"
        self.timeout = timeout
        self.process: subprocess.Popen | None = None

    # ------------------------------------------------------------ plumbing
    def request(self, method: str, path: str, body: dict | None = None, timeout: float | None = None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                raw = r.read()
                status = r.status
        except urllib.error.HTTPError as e:
            raw = e.read() or b""
            try:
                err = (json.loads(raw) or {}).get("error") or {}
            except ValueError:
                err = {}
            raise FormlabsError(err.get("message") or f"HTTP {e.code}", err.get("code", "")) from None
        except (urllib.error.URLError, OSError) as e:
            raise FormlabsError(f"PreFormServer is not reachable at {self.base} ({e})", "NOT_RUNNING") from None
        if not raw:
            return status, {}
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {}

    def call(self, method: str, path: str, body: dict | None = None, progress: Callable[[float], None] | None = None,
             cancelled: Callable[[], bool] | None = None, poll: float = 0.5):
        """Run a long operation with ?async=true and wait for its result (a 200 answer is also accepted)."""
        sep = "&" if "?" in path else "?"
        status, reply = self.request(method, f"{path}{sep}async=true", body)
        if status != 202:
            return reply
        op = reply.get("operationId") or str(reply.get("operationUrl", "")).rstrip("/").rsplit("/", 1)[-1]
        start = time.time()
        while True:
            if cancelled and cancelled():
                raise InterruptedError()
            _, st = self.request("GET", f"/operations/{op}/?mode=oneshot")
            if progress and isinstance(st.get("progress"), (int, float)):
                progress(float(st["progress"]))
            state = st.get("status")
            if state == "SUCCEEDED":
                return st.get("result") or {}
            if state == "FAILED":
                err = (st.get("result") or {}).get("error") or {}
                raise FormlabsError(err.get("message") or "PreFormServer operation failed", err.get("code", ""))
            if time.time() - start > self.timeout:
                raise FormlabsError("PreFormServer did not finish in time", "TIMEOUT")
            time.sleep(poll)

    # ------------------------------------------------------------ server
    def version(self) -> str:
        _, r = self.request("GET", "/", timeout=3.0)
        return str(r.get("version", ""))

    def running(self) -> bool:
        try:
            self.version()
            return True
        except FormlabsError:
            return False

    def start(self, exe: str, wait: float = 120.0, log: Callable[[str], None] | None = None) -> None:
        """Start PreFormServer (if it is not already answering) and wait for "READY FOR INPUT"."""
        if self.running():
            return
        from . import preform_update
        if preform_update.busy():                 # its folder is being swapped for the approved version
            raise FormlabsError("PreForm Server is being updated - try again in a minute", "UPDATING")
        if not exe or not os.path.isfile(exe):
            raise FormlabsError("PreFormServer was not found", "NOT_INSTALLED")
        port = self.base.rsplit(":", 1)[-1]
        env = dict(os.environ, DISABLE_PREFORMSERVER_TELEMETRY="1")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = subprocess.Popen([exe, "--port", port], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        cwd=os.path.dirname(exe), env=env, creationflags=flags, text=True,
                                        errors="replace")
        ready = threading.Event()
        lines: list[str] = []

        def read():
            for line in self.process.stdout:            # keep reading, or a full pipe would stall the server
                lines.append(line)
                if log:
                    log(line.rstrip())
                if "READY FOR INPUT" in line:
                    ready.set()

        threading.Thread(target=read, daemon=True).start()
        end = time.time() + wait
        while time.time() < end:
            if ready.is_set() or self.running():
                return
            if self.process.poll() is not None:
                tail = "".join(lines[-5:]).strip()
                if "already in use" in tail:
                    raise FormlabsError(f"Port {port} is already in use by another program", "PORT_IN_USE")
                raise FormlabsError("PreFormServer stopped: " + (tail or "no output"), "SERVER_EXITED")
            time.sleep(0.3)
        raise FormlabsError("PreFormServer did not start in time", "TIMEOUT")

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
        self.process = None

    # ------------------------------------------------------------ catalogue and printers
    def materials(self) -> list[dict]:
        """[{"label": "Form 4", "product_names": [...], "materials": [{"label", "settings": [{"label",
        "scene_settings"}]}]}] - straight from the server's own list (codes are never guessed)."""
        _, r = self.request("GET", "/list-materials/")
        out = []
        for pt in r.get("printer_types", []) or []:
            mats = []
            for m in pt.get("materials", []) or []:
                settings = [{"label": s.get("label", ""), "scene_settings": s.get("scene_settings") or {}}
                            for s in m.get("material_settings", []) or [] if s.get("scene_settings")]
                if settings:
                    mats.append({"label": m.get("label", ""), "description": m.get("description", ""),
                                 "settings": settings})
            if mats:
                out.append({"label": pt.get("label", ""), "product_names": list(pt.get("supported_product_names") or []),
                            "build": list(pt.get("build_volume_dimensions_mm") or []),
                            "machine_types": list(pt.get("supported_machine_type_ids") or []), "materials": mats})
        return out

    def discover(self, timeout_s: int = 10, ip: str = "", cancelled=None) -> list[dict]:
        """Look for Formlabs printers on the local network (or at one address), then list every printer the
        server knows that can take a print."""
        body = {"ip_address": ip} if ip else {"timeout_seconds": int(timeout_s)}
        self.call("POST", "/discover-devices/", body, cancelled=cancelled)
        return self.devices()

    def devices(self) -> list[dict]:
        _, r = self.request("GET", "/devices/?can_print=true")
        return [d for d in r.get("devices", []) or [] if isinstance(d, dict)]

    def layout(self, sid: str, count: int, cancelled=None, joined: bool = False) -> int:
        """Arrange the scene; if the models do not fit as they are, retry turning them about Z, closer, with
        overlapping supports. Still too many: a clear error (send fewer models, or a bigger printer).
        ``joined``: the rafts run into each other, so the plate comes off as one casting. Returns in how many
        pieces the rafts are (0: not looked at)."""
        if joined:
            return self._layout_joined(sid, count, cancelled)
        last = None
        for body in LAYOUT_TRIES:
            try:
                self.call("POST", f"/scene/{sid}/auto-layout/", dict(body), cancelled=cancelled)
                return 0
            except FormlabsError as e:
                if not _layout_full(e):
                    raise
                last = e
        raise FormlabsError(f"{last} ({count} models)", "LAYOUT_DOES_NOT_FIT")

    def _layout_joined(self, sid: str, count: int, cancelled=None) -> int:
        """PreForm may let rafts overlap but cannot be told to join them, and every arrangement it makes is
        another one: it is asked again until all the rafts are one piece."""
        start, body, pieces = time.time(), dict(LAYOUT_TRIES[1]), 0
        body.pop("layout_attempts")                    # its own number first: quicker, and mostly enough
        for k in range(JOIN_TRIES):
            try:
                self.call("POST", f"/scene/{sid}/auto-layout/", dict(body), cancelled=cancelled)
            except FormlabsError as e:
                if not _layout_full(e):
                    raise
                if "layout_attempts" in body:
                    raise FormlabsError(f"{e} ({count} models)", "LAYOUT_DOES_NOT_FIT") from None
                body = dict(LAYOUT_TRIES[1])
                continue
            if count < 2:
                return 1
            # as wide as in the lab's project at first; half of it when that does not come
            pieces = self.raft_pieces(sid, JOIN_WIDTH if k < JOIN_TRIES // 2 else JOIN_WIDTH / 2)
            if pieces == 1 or time.time() - start > JOIN_SECONDS:
                break
        return pieces

    def raft_pieces(self, sid: str, width: float) -> int:
        """In how many pieces the rafts of the scene are, a joint narrower than ``width`` mm not counted as one:
        read from PreForm's picture of the scene from straight below."""
        _, scene = self.request("GET", f"/scene/{sid}/")
        boxes = [m["bounding_box"] for m in scene.get("models") or []]
        if not boxes:
            return 0
        wide = max(b["max_corner"]["y"] for b in boxes) - min(b["min_corner"]["y"] for b in boxes)
        folder = tempfile.mkdtemp(prefix="unislicer-formlabs-")
        try:
            path = os.path.join(folder, "below.png")
            self.picture(sid, path, 0, -90, px=1600)
            return count_pieces(path, float(wide), width)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def lab_supports(self, sid: str) -> None:
        """PreForm's supports and raft with the lab's own settings, on every model of the scene. Never falls
        back to other supports: a server that cannot do it, or a model left without them, is an error."""
        try:
            _, r = self.request("POST", "/v1/scene/model/auto-support/", {"scene_id": sid, "settings": dict(LAB_SUPPORTS)})
        except FormlabsError as e:
            if e.code == "NOT_RUNNING" or not (str(e).startswith("HTTP 404") or "NOT_FOUND" in e.code.upper()):
                raise
            raise FormlabsError(str(e), "LAB_SUPPORTS_NEED_NEWER_SERVER") from None
        # a few resins have another kind of supports in PreForm, which leaves these settings out
        if any("NOT_APPLICABLE" in str(w) for w in r.get("warnings") or []):
            raise FormlabsError("this resin has another kind of supports in PreForm", "LAB_SUPPORTS_NOT_FOR_RESIN")
        if r.get("failed_models"):
            raise FormlabsError(f"auto-support: {len(r['failed_models'])} models failed", "LAB_SUPPORTS_FAILED")

    # ------------------------------------------------------------ pictures
    def picture(self, sid: str, path: str, yaw: float, pitch: float, *, px: int = 1600, model: str = "") -> None:
        """PreForm's own picture of the scene (or of one model) with its supports and raft, saved to ``path``."""
        self.request("POST", f"/scene/{sid}/save-screenshot/",
                     {"file": os.path.abspath(path), "view_type": "ZOOM_ON_MODELS", "image_size_px": int(px),
                      "yaw": float(yaw), "pitch": float(pitch), "crop_to_models": True,
                      "models": [model] if model else "ALL"})

    def touchpoints(self, sid: str) -> int:
        """How many points PreForm's supports touch the scene's models at; 0 when the server cannot say."""
        try:
            _, r = self.request("POST", "/v1/scene/model/supports/", {"scene_id": sid})
            return sum(int(m.get("touchpoint_count") or 0) for m in (r.get("per_model_results") or {}).values())
        except (FormlabsError, AttributeError, TypeError, ValueError):
            return 0

    # ------------------------------------------------------------ a job
    def send(self, stl_paths: list[str], scene_settings: dict, printer: str, job_name: str, *, supports: str = "auto",
             names: list[str] | None = None, orient: bool = False, keep: bool = False, print_now: bool | None = None, save_form: str = "",
             progress: Callable[[str, float], None] | None = None, cancelled=None) -> dict:
        """Prepare and send one job. ``supports``: "auto" (PreForm's supports), "lab" (PreForm's supports
        and raft with the lab's own settings, LAB_SUPPORTS), "mini_rafts_on_bp" (on the build platform) or "none" (models already carry UniSlicer's supports, or print straight on the
        platform). ``keep``: KEEP UniSlicer's arrangement - ``stl_paths`` is then one file holding the
        whole plate already laid out (PreForm's import takes no position: every model it imports lands at the
        platform centre, so separate files would all stack there and fuse), and PreForm's auto-orient and
        auto-layout are skipped, so the plate on the printer is the one you see here (used when the models
        carry their own supports). Without it PreForm arranges the plate itself. ``printer`` "" with ``save_form`` only saves the .form file;
        with a printer it is saved beside the send, and a failure to save never stops the send. Returns {"scene", "job_id",
        "validation", "print_time_s"}. ``names``: each model's name in PreForm, which engraves it on the raft."""
        def step(name, f=0.0):
            if progress:
                progress(name, f)

        pieces = 0
        step("scene")
        _, scene = self.request("POST", "/scene/", dict(scene_settings))
        sid = scene["id"]
        try:
            for k, path in enumerate(stl_paths):
                step("import", k / max(1, len(stl_paths)))
                # an explicit position: without one PreForm places each import on the platform at once and gives
                # up ("unable to fit the models into the work area") as soon as it is full. Every import goes to
                # the centre - PreForm does not honour another x/y here (separate models sent to their own spots
                # all landed in the middle and printed fused) - and the layout step below arranges them, or with
                # ``keep`` the one file already holds the arranged plate
                body = {"file": os.path.abspath(path), "repair_behavior": "REPAIR", "units": "MILLIMETERS",
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0}}
                if names and k < len(names) and names[k]:
                    body["name"] = names[k]
                try:
                    self.call("POST", f"/scene/{sid}/import-model/", body, cancelled=cancelled)
                except FormlabsError as e:
                    if not _layout_full(e):
                        raise
                    raise FormlabsError(f"{e} ({k} of {len(stl_paths)} models went in)", "LAYOUT_DOES_NOT_FIT")
            if orient and not keep:                        # keeping the arrangement means keeping its orientation too
                step("orient")
                self.call("POST", f"/scene/{sid}/auto-orient/", {"models": "ALL"}, cancelled=cancelled)
            if supports == "lab":
                step("supports")
                self.lab_supports(sid)
            elif supports in ("auto", "mini_rafts_on_bp"):
                step("supports")
                body = {"models": "ALL"}
                if supports == "mini_rafts_on_bp":
                    body["raft_type"] = "MINI_RAFTS_ON_BP"
                self.call("POST", f"/scene/{sid}/auto-support/", body, cancelled=cancelled)
            if not keep:                                   # keep=True: do NOT re-arrange - the plate stays as sent
                step("layout")
                pieces = self.layout(sid, len(stl_paths), cancelled, joined=supports == "lab")
                if pieces > 1 and printer:             # looked at first it may still be sent: then it was seen
                    raise FormlabsError(f"the rafts are in {pieces} pieces", "RAFTS_NOT_JOINED")
            step("check")
            validation = {}
            try:
                validation = self.call("GET", f"/scene/{sid}/print-validation/", cancelled=cancelled)
            except FormlabsError:
                pass
            seconds = 0.0
            try:
                est = self.call("POST", f"/scene/{sid}/estimate-print-time/", cancelled=cancelled)
                seconds = float(est.get("total_print_time_s") or 0.0)
            except FormlabsError:
                pass                               # not every printer type estimates
            if save_form:
                step("save")
                try:
                    self.call("POST", f"/scene/{sid}/save-form/", {"file": os.path.abspath(save_form)}, cancelled=cancelled)
                except FormlabsError:
                    if not printer:                # beside a send it is only the copy for "print again exactly"
                        raise
            job_id = ""
            if printer:
                step("print")
                body = {"printer": printer, "job_name": job_name or "UniSlicer"}
                if print_now is not None:
                    body["print_now"] = bool(print_now)
                # the upload to the printer can take minutes on a full plate - surface its progress so it does
                # not look stuck (PreForm reports the operation's progress as it sends)
                r = self.call("POST", f"/scene/{sid}/print/", body,
                              progress=lambda f: step("print", f), cancelled=cancelled)
                job_id = str(r.get("job_id", ""))
            step("done", 1.0)
            return {"scene": sid, "job_id": job_id, "validation": validation, "print_time_s": seconds, "pieces": pieces}
        finally:
            try:
                self.request("DELETE", f"/scene/{sid}/", timeout=10.0)
            except FormlabsError:
                pass


    def print_form(self, path: str, printer: str, job_name: str, *, print_now: bool | None = None,
                   progress: Callable[[str, float], None] | None = None, cancelled=None) -> dict:
        """A saved .form file sent as it is: PreForm's own supports and places, nothing made anew."""
        scene = self.call("POST", "/load-form/", {"file": os.path.abspath(path)}, cancelled=cancelled)
        sid = scene["id"]
        try:
            body = {"printer": printer, "job_name": job_name or "UniSlicer"}
            if print_now is not None:
                body["print_now"] = bool(print_now)
            r = self.call("POST", f"/scene/{sid}/print/", body,
                          progress=lambda f: progress and progress("print", f), cancelled=cancelled)
            return {"scene": sid, "job_id": str(r.get("job_id", ""))}
        finally:
            try:
                self.request("DELETE", f"/scene/{sid}/", timeout=10.0)
            except FormlabsError:
                pass


# the lab's supports and raft for the Form 4B and Form 4BL: read by PreForm itself (/v1/scene/model/supports/)
# from the lab's own PreForm project of 29.12.2026, where all 17 models carry exactly these. Sent back
# unchanged but for SupportsV1_reinforcements_density, left out: the project has it at the printer's own value, which
# reads 1 from a saved file but is 1.19 on the Form 4BL and differs with the layer height
LAB_PRINTERS = ("form 4b", "form 4bl")
LAB_SUPPORTS = {
    "raft_type": "FULL_RAFT", "full_raft_thickness_mm": 1.5, "raft_label_enabled": True, "height_above_raft_mm": 5,
    "structure_type": "CLASSIC", "touchpoint_size_mm": 0.4, "tooth_length_minimum_mm": 1.6,
    "SupportsV1_minima_touchpoints_enabled": True,
    "SupportsV1_overhangs_touchpoints_enabled": True, "SupportsV1_overhangs_density": 1.4,
    "SupportsV1_overhangs_angle_deg": 18,
    "SupportsV1_stabilization_touchpoints_enabled": True, "SupportsV1_stabilization_density": 1.57,
    "SupportsV1_reinforcements_touchpoints_enabled": True,
    "internal_supports_enabled": True, "internal_supports_bottom_diameter_mm": 0.6,
    "internal_supports_number_of_teeth_max": 3, "bundled_supports_enabled": False,
    "trussed_pillar_top_diameter_mm": 1.12, "trussed_pillar_bottom_diameter_mm": 1.68,
    "untrussed_pillar_diameter_mm": 1.12, "trussing_distance_from_model_mm": 2,
    "top_truss_width_mm": 1.12, "truss_width_mm": 1.12, "truss_height_mm": 1.12,
}


def has_lab_supports(*names: str) -> bool:
    """Is one of these (the printer's product name, PreForm's printer type) a printer with the lab's supports?"""
    return any((n or "").strip().lower() in LAB_PRINTERS for n in names)


LAYOUT_TRIES = (
    # first as arranged: each model keeps its turn
    {"models": "ALL", "lock_rotation": True},
    # then let PreForm turn them about Z, pack closer and let neighbouring supports overlap, trying harder
    {"models": "ALL", "lock_rotation": False, "model_spacing_mm": 1.0, "allow_overlapping_supports": True,
     "layout_attempts": 1000},
)


# the lab's plate is one casting (Benny 29.12): in its PreForm project all 17 rafts are one piece, joined by at
# least 4 mm everywhere, the models turned about Z to stand close. The models themselves stay 1 mm apart
JOIN_WIDTH, JOIN_TRIES, JOIN_SECONDS = 4.0, 16, 240.0


def count_pieces(path: str, width_mm: float, neck: float) -> int:
    """Pieces of the raft in PreForm's picture from straight below, ``width_mm`` from side to side: the rafts'
    undersides all have one shade there, and nothing else is as large."""
    import numpy as np
    from PIL import Image
    from shapely.geometry import box
    from shapely.ops import unary_union
    a = np.asarray(Image.open(path).convert("RGBA")).astype(int)
    solid = a[..., 3] > 128
    if not solid.any() or width_mm <= 0:
        return 0
    across = np.flatnonzero(solid.any(axis=0))
    scale = (across[-1] - across[0] + 1) / width_mm           # pixels per mm
    shade, n = np.unique(a[solid][:, 0], return_counts=True)
    raft = solid & (abs(a[..., 0] - shade[n.argmax()]) <= 1)
    runs = []
    for y in range(raft.shape[0]):
        d = np.flatnonzero(np.diff(np.concatenate([[0], raft[y].astype(np.int8), [0]])))
        runs += [box(x0, y, x1, y + 1) for x0, x1 in zip(d[::2], d[1::2])]
    whole = unary_union(runs)

    def parts(shape):
        return sum(p.area > 4 * scale * scale for p in getattr(shape, "geoms", [shape]))
    return int(max(parts(whole), parts(whole.buffer(-neck / 2 * scale))))


def _layout_full(e: "FormlabsError") -> bool:
    text = f"{e.code} {e}".lower()
    return "unable to fit" in text or "work area" in text or "build volume" in text or "layout" in e.code.lower()


def validation_problems(validation: dict) -> dict:
    """Totals of PreForm's printability check: {"cups": n, "unsupported_minima": n, "undersupported": n}."""
    out = {"cups": 0, "unsupported_minima": 0, "undersupported": 0}
    for r in (validation or {}).get("per_model_results", {}).values():
        out["cups"] += int(r.get("cups", 0) or 0)
        out["unsupported_minima"] += int(r.get("unsupported_minima", 0) or 0)
        out["undersupported"] += int(bool(r.get("undersupported")))
    return out


def match_printer_type(types: list[dict], product_name: str) -> int:
    """Index of the printer type for a printer's product name ("Form 4B" -> the Form 4 family), or -1."""
    name = (product_name or "").strip().lower()
    for i, t in enumerate(types):
        if any(name == p.lower() for p in t.get("product_names", [])):
            return i
    for i, t in enumerate(types):
        if name and (name.startswith(t["label"].lower()) or t["label"].lower().startswith(name)):
            return i
    return -1
