"""Keeping PreForm Server (Formlabs' background program behind "Send to Formlabs") on the version checked for
UniSlicer.

The lab's rule (2026-12-04): a new PreForm Server is first checked (its API against what "Send to Formlabs" uses,
UniSlicer's tests) and approved; only then does UniSlicer carry it. ``APPROVED`` / ``APPROVED_URL`` are that
version - the same one the installer downloads for a computer that has none. UniSlicer reads the version of the
PreFormServer.exe on this computer (from the file itself, "3.65.1.672") and, when it is older than the approved
one, offers to update it: the server is stopped, the approved zip downloaded and unpacked next to it, and only
then swapped in - a failed download or unpack leaves the old one working. Never newer than approved."""
from __future__ import annotations

import mmap
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile

from . import certs

certs.install()

APPROVED = "3.66.1"
APPROVED_URL = ("https://downloads.formlabs.com/PreFormServer/Release/3.66.1/"
                "PreForm_Server_win_3.66.1_release_releaser_681_144394.zip")


class UpdateError(RuntimeError):
    pass


# set while an update swaps the PreForm Server folder: whatever would start the server (the printers' watch
# behind All printers / UniSlicer Go) waits - in the lab (20.12) it started it again at once, so the folder
# was in use and the update failed with "the process cannot access the file"
UPDATING = threading.Event()


def busy() -> bool:
    return UPDATING.is_set()


def exe_version(path: str) -> str:
    """The version written in PreFormServer.exe ("3.65.1.672"), read from its version resource; "" if none."""
    try:
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as m:
            for key in ("ProductVersion", "FileVersion"):
                i = m.rfind(key.encode("utf-16-le"))
                if i < 0:
                    continue
                text = m[i:i + 120].decode("utf-16-le", "replace")
                hit = re.search(r"(\d+(?:\.\d+){1,3})", text[len(key):])
                if hit:
                    return hit.group(1)
    except (OSError, ValueError):
        pass
    return ""


def _key(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)


def needs_update(installed: str, approved: str = APPROVED) -> bool:
    """True when the installed version is older than the approved one (never pushes past approved; an unknown
    installed version is not touched)."""
    if not installed:
        return False
    return _key(installed) < _key(approved)


def _running_count() -> int:
    """How many PreFormServer.exe processes run on this computer (Windows; 0 elsewhere or if unknown)."""
    if sys.platform != "win32":
        return 0
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq PreFormServer.exe", "/NH"], capture_output=True,
                             text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return out.lower().count("preformserver.exe")
    except Exception:
        return 0


def _stop_running(client=None, wait: float = 20.0) -> None:
    try:
        if client is not None:
            client.stop()
    except Exception:
        pass
    if sys.platform == "win32":                   # one started by another program / an earlier UniSlicer
        subprocess.run(["taskkill", "/F", "/IM", "PreFormServer.exe"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        end = time.monotonic() + wait             # taskkill returns before the process is gone
        while _running_count() and time.monotonic() < end:
            time.sleep(0.3)


def _swap(src: str, dst: str, tries: int = 20, pause: float = 0.5) -> None:
    """os.replace, tried again for a while: Windows lets go of a closed program's files a moment later."""
    for k in range(tries):
        try:
            os.replace(src, dst)
            return
        except OSError:
            if k == tries - 1:
                raise
            time.sleep(pause)


def update(exe: str, progress=None, cancelled=None, url: str = APPROVED_URL, approved: str = APPROVED,
           client=None, download=None) -> str:
    """Replace the PreFormServer folder holding ``exe`` with the approved version. Returns the new exe's path.
    Raises UpdateError (the old one left as it was) when anything fails before the swap."""
    folder = os.path.dirname(os.path.abspath(exe))
    parent = os.path.dirname(folder)
    work = tempfile.mkdtemp(prefix=".unislicer_pfs_", dir=parent)       # same drive: the swap is a rename
    try:
        zpath = os.path.join(work, "PreFormServer.zip")
        try:
            if download is not None:
                download(url, zpath, progress)
            else:
                with urllib.request.urlopen(url, timeout=60) as r, open(zpath, "wb") as out:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        if cancelled and cancelled():
                            raise UpdateError("cancelled")
                        block = r.read(1 << 20)
                        if not block:
                            break
                        out.write(block)
                        got += len(block)
                        if progress and total:
                            progress(0.85 * got / total)
        except UpdateError:
            raise
        except Exception as e:
            raise UpdateError(f"download failed: {e}") from e
        unpacked = os.path.join(work, "x")
        try:
            with zipfile.ZipFile(zpath) as z:
                z.extractall(unpacked)
        except Exception as e:
            raise UpdateError(f"the download is not a good zip: {e}") from e
        new_exe = next((os.path.join(d, f) for d, _s, fs in os.walk(unpacked) for f in fs
                        if f.lower() == "preformserver.exe"), "")
        if not new_exe:
            raise UpdateError("no PreFormServer.exe in the download")
        got_version = exe_version(new_exe)
        if got_version and _key(got_version) != _key(approved):
            raise UpdateError(f"the download is version {got_version}, not the approved {approved}")
        if progress:
            progress(0.9)
        UPDATING.set()                               # nothing starts the server again until the swap is done
        try:
            _stop_running(client)
            old = folder + ".old"
            shutil.rmtree(old, ignore_errors=True)
            try:
                _swap(folder, old)
            except OSError as e:
                raise UpdateError(f"PreForm Server is still in use - close it and try again ({e})") from e
            try:
                _swap(os.path.dirname(new_exe), folder)
            except OSError as e:
                os.replace(old, folder)                  # back as it was
                raise UpdateError(f"could not put the new version in place: {e}") from e
            shutil.rmtree(old, ignore_errors=True)
        finally:
            UPDATING.clear()
        if progress:
            progress(1.0)
        return os.path.join(folder, os.path.basename(new_exe))
    finally:
        shutil.rmtree(work, ignore_errors=True)
