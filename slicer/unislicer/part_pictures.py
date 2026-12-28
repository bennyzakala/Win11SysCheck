"""Small pictures of the files in ZOE's list, for the "Jobs from ZOE" window (Benny 27.12). They are drawn from the files
on the server (about 0.5 - 2 s each), so they are made on threads and kept on this computer, in ~/.unislicer/pictures, for
two weeks. Nothing is written on the server; only files this module made, known by their name, are deleted."""
from __future__ import annotations

import hashlib
import os
import queue
import re
import threading
import time

import numpy as np

from . import history, plate_views

KEEP_DAYS = 14
_NAME = re.compile(r"^[0-9a-f]{40}\.png$")


def folder() -> str:
    return os.path.join(os.path.dirname(history.LOCAL_DIR), "pictures")


def _file(part: dict) -> str:
    """Where the picture of a file is kept: by its contents as ZOE lists them, so a corrected file gets a new one."""
    key = str(part.get("sha256") or "").lower() or f"{part.get('path')}|{part.get('size')}"
    return os.path.join(folder(), hashlib.sha1(key.encode("utf-8")).hexdigest() + ".png")


def largest(meshes: list):
    return max(meshes, key=lambda m: float(np.prod(np.maximum(m.bounds[1] - m.bounds[0], 1e-3))))


def draw_job(path: str) -> np.ndarray:
    from .mesh import load_mesh
    return plate_views.picture(largest(load_mesh(path)))


def _drawn(path: str) -> np.ndarray:
    """In a worker process while they have nothing else to do: on a thread of the window's own process, reading and drawing
    a big file held the list up again and again."""
    from concurrent.futures.process import BrokenProcessPool

    from . import parallel
    ex = None if parallel.busy() else parallel.pool()
    if ex is not None:
        try:
            return ex.submit(draw_job, path).result(timeout=parallel.hang_limit())
        except (BrokenProcessPool, RuntimeError, TimeoutError):
            pass                             # the workers ended: here
    return draw_job(path)


def picture(part: dict) -> np.ndarray:
    """The file's picture (height x width x RGBA): the kept one, else drawn now and kept."""
    from PIL import Image

    path = _file(part)
    try:
        with Image.open(path) as img:
            return np.asarray(img.convert("RGBA")).copy()
    except (OSError, ValueError):
        pass
    got = _drawn(part["path"])
    try:
        os.makedirs(folder(), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        Image.fromarray(got, "RGBA").save(tmp, "PNG")
        os.replace(tmp, path)
    except OSError:                          # not kept: drawn again the next time
        pass
    return got


def clean(now: float | None = None) -> int:
    """Pictures older than two weeks go."""
    now, n = time.time() if now is None else now, 0
    try:
        names = os.listdir(folder())
    except OSError:
        return 0
    for name in names:
        path = os.path.join(folder(), name)
        try:
            if _NAME.match(name) and now - os.path.getmtime(path) > KEEP_DAYS * 86400:
                os.remove(path)
                n += 1
        except OSError:
            pass
    return n


class Maker:
    """Draws what is asked for on two threads, the last asked first. ``got[path]`` = the picture, or None when the file
    could not be read; ``ready(path)`` is called on the thread that made it."""

    def __init__(self, ready, threads: int = 2):
        self.got: dict = {}
        self._ready, self._n = ready, threads
        self._todo: queue.LifoQueue = queue.LifoQueue()
        self._threads: list = []
        self._stopped = False

    def ask(self, part: dict) -> None:
        if self._stopped or part["path"] in self.got:
            return
        self._todo.put(part)                 # asked again: it moves to the front
        if not self._threads:
            self._threads = [threading.Thread(target=self._work, args=(i == 0,), name="part-pictures", daemon=True)
                             for i in range(self._n)]
            for t in self._threads:
                t.start()

    def _work(self, first: bool) -> None:
        if first:
            clean()
        busy = self.__dict__.setdefault("_busy", set())
        while True:
            part = self._todo.get()
            if part is None or self._stopped:
                return
            path = part["path"]
            if path in self.got or path in busy:
                continue
            busy.add(path)
            try:
                got = picture(part)
            except Exception:                # a damaged file, or the server went away: no picture
                got = None
            self.got[path] = got
            busy.discard(path)
            if self._stopped:
                return
            try:
                self._ready(path)
            except RuntimeError:             # the window closed
                return

    def stop(self) -> None:
        self._stopped = True
        for _ in range(max(1, len(self._threads))):
            self._todo.put(None)
