"""UniSlicer Go: a printer's camera on the owner's phone (stage 2: the lab's Phrozen CS+ / LS+).

How it travels - nothing stored, nothing while nobody watches:
* the phone opens a printer's camera: it writes ``agents/<this computer>/camera/<printer>`` = {by, at} and writes
  it again every 15 s while the camera screen is open (removed when it closes);
* UniSlicer looks at that place every few seconds (one short call); a request whose ``at`` changed in the last
  ALIVE_S seconds is "someone watching". It turns the printer's video on (camera_url), reads it here on the lab
  network (MJPEG, or RTSP through PyAV) and puts the newest picture, small, in
  ``agents/<this computer>/camera_frames/<printer>`` about FPS times a second - each one replaces the last;
* when the requests stop (screen closed, phone off, 5 minutes) the picture is removed and the printer's video is
  turned off. Never for the XL (network.has_camera_link)."""
from __future__ import annotations

import base64
import io
import threading
import time

from . import network, remote, remote_status

POLL_S = 3.0              # how often UniSlicer looks for a phone asking
ALIVE_S = 45.0            # a request not renewed for this long: nobody watches any more
FPS = 1.5                 # pictures a second to the phone
WIDTH = 640               # picture width on the phone (pixels)
QUALITY = 60
RETRY_S = 30.0            # a camera busy with other viewers is asked again this often, while the phone watches


def shrink(jpg: bytes, width: int = WIDTH, quality: int = QUALITY) -> bytes:
    """The picture as the phone gets it: at most ``width`` wide, JPEG ``quality``."""
    from PIL import Image
    img = Image.open(io.BytesIO(jpg))
    img = img.convert("RGB")
    if img.width > width:
        img = img.resize((width, max(1, round(img.height * width / img.width))))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality)
    return out.getvalue()


class CameraRelay:
    """One background thread looking for phones asking; one more per printer being watched."""

    def __init__(self, firebase_fn, printers_fn=None, poll_s: float = POLL_S, alive_s: float = ALIVE_S,
                 fps: float = FPS):
        self.firebase_fn = firebase_fn          # -> remote.Firebase (signed in as this computer)
        self.printers_fn = printers_fn or network.load_printers
        self.poll_s, self.alive_s, self.fps = poll_s, alive_s, fps
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.changed: dict[str, tuple] = {}     # printer key -> (its request's at, when that changed here)
        self.active: dict[str, threading.Thread] = {}
        self.sent = 0                           # pictures put in the cloud (for the tests)
        self.error = ""

    def start(self):
        if self.thread is None or not self.thread.is_alive():
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._loop, name="go-camera", daemon=True)
            self.thread.start()

    def stop(self, wait: float = 3.0):
        self.stop_event.set()
        for t in [self.thread, *self.active.values()]:
            if t is not None:
                t.join(wait)

    def watching(self, key: str) -> bool:
        """Someone still has this printer's camera open on the phone (its request renewed lately)."""
        got = self.changed.get(key)
        return (not self.stop_event.is_set() and got is not None
                and time.monotonic() - got[1] < self.alive_s)

    def look(self) -> None:
        """One look at the phones' requests: start a printer's camera when one is asked for."""
        fb = self.firebase_fn()
        reqs = fb.get(f"agents/{fb.uid}/camera") or {}
        now = time.monotonic()
        for key, r in (reqs.items() if isinstance(reqs, dict) else []):
            at = r.get("at") if isinstance(r, dict) else None
            if at is None:
                continue
            old = self.changed.get(key)
            if old is None or old[0] != at:
                self.changed[key] = (at, now)
        for key in list(self.changed):
            if key not in (reqs or {}):
                self.changed.pop(key)
        for key in list(self.changed):
            if self.watching(key) and not (key in self.active and self.active[key].is_alive()):
                p = next((x for x in self.printers_fn() if remote_status.safe_key(x.id) == key), None)
                if p is None or not network.has_camera_link(p):
                    continue                    # not a camera UniSlicer shows (never the XL)
                t = threading.Thread(target=self._watch, args=(fb, key, p), name=f"go-camera-{key}", daemon=True)
                self.active[key] = t
                t.start()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.look()
                self.error = ""
            except remote.RemoteError as e:    # offline / not linked: looked at again in a moment
                self.error = str(e)
            except Exception as e:              # never takes UniSlicer down
                self.error = f"{type(e).__name__}: {e}"
            self.stop_event.wait(self.poll_s)

    def _watch(self, fb, key: str, p: network.NetPrinter):
        path = f"agents/{fb.uid}/camera_frames/{key}"
        stop = lambda: not self.watching(key)  # noqa: E731
        on, frames = False, None
        try:
            while True:
                try:
                    url = network.camera_url(p)
                    break
                except network.NetworkError as e:
                    if "busy" not in str(e):
                        raise
                    fb.put(path, {"error": str(e)[:200], "at": remote.SERVER_TIME})   # the phone says so meanwhile
                    end = time.monotonic() + RETRY_S
                    while self.watching(key) and time.monotonic() < end:
                        self.stop_event.wait(min(1.0, RETRY_S))
                    if not self.watching(key):
                        return
            on = True
            frames = (network.mjpeg_frames(url, stop) if url.lower().startswith("http://")
                      else network.video_frames(url, stop, fps=self.fps))
            last = 0.0
            for jpg in frames:
                if time.monotonic() - last < 1.0 / self.fps:
                    continue
                last = time.monotonic()
                small = shrink(jpg)
                fb.put(path, {"jpg": base64.b64encode(small).decode("ascii"), "at": remote.SERVER_TIME})
                self.sent += 1
        except Exception as e:                  # told to the phone in words
            on = self._let_go(p, frames, on)    # not held while the words are read
            try:
                fb.put(path, {"error": str(e)[:200], "at": remote.SERVER_TIME})
            except remote.RemoteError:
                pass
            self.error = str(e)
            # stays until the phone closes the camera, so the words can be read
            while self.watching(key):
                self.stop_event.wait(1.0)
        finally:
            self._let_go(p, frames, on)
            try:
                fb.delete(path)
            except remote.RemoteError:
                pass

    @staticmethod
    def _let_go(p, frames, on: bool) -> bool:
        """The video link closed first, then the video off at the printer: the other way round it kept the
        viewer's place for ~20 minutes ("busy"). False: nothing is held any more."""
        if frames is not None:
            frames.close()
        if on:
            network.camera_off(p)
        return False
