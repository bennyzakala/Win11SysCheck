"""Sending prints to printers over the network (Ethernet / Wi-Fi).

Supported connections (standard library only, no extra packages):

- ``sdcp``      ELEGOO SDCP V3 (Saturn 3/4 Ultra, Mars 5 Ultra and other ChiTu-board printers with network
                file transfer): UDP discovery ("M99999" to port 3000), HTTP upload in 1 MB packets to
                ``http://<ip>:3030/uploadFile/upload``, control and status over ``ws://<ip>:3030/websocket``.
                Older ChiTu boards (Phrozen Sonic XL 4K Plus, Mighty / Mini 4K...) have no port 3030: they take
                G-code lines over UDP 3000 (M4000 status, M28/M29 upload in 1280-byte packets, M6030 print). An
                ``sdcp`` printer that refuses port 3030 but answers on UDP 3000 is driven that way by itself.
- ``prusalink`` Prusa SL1/SL1S, MK4/XL/Core One: ``PUT /api/v1/files/<storage>/<name>``, API key or digest login.
- ``octoprint`` OctoPrint: ``POST /api/files/local`` with select/print.
- ``moonraker`` Klipper / Moonraker (Mainsail, Fluidd, Creality K1, Neptune 4...): ``POST /server/files/upload``.
- ``asiga``     Asiga printers (Ultra, MAX, PRO 4K...): the build ZIP UniSlicer writes (see asiga_build) is
                uploaded as Composer does it, ``POST http://<printer>:42512/upload`` (multipart field ``file``);
                it waits in the printer's build queue and is started on the printer.
- ``asiga_cure`` the Asiga curing unit (Flash): every build sent to an Asiga printer is also sent to it, without
                its layer pictures (asiga_build.cure_copy), as Composer does - it then knows how to cure it.
- ``stratasys`` a Stratasys PolyJet printer (J5 DentaJet): only looked at (see stratasys.py), never sent to.
- ``folder``    a shared network folder, a mapped drive or a USB stick: the file is copied there.

Printers whose makers only allow their own app or cloud (Formlabs, Stratasys, Anycubic cloud...)
are not reachable this way; for them use ``folder`` or export the file."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field, replace
from typing import Callable

from . import profiles

FILE_NAME = "network_printers.json"
KINDS = ("sdcp", "creality", "prusalink", "octoprint", "moonraker", "asiga", "asiga_cure", "stratasys", "folder")
DEFAULT_PORT = {"sdcp": 3030, "creality": 80, "prusalink": 80, "octoprint": 80, "moonraker": 7125, "asiga": 42512,
                "asiga_cure": 42512, "stratasys": 57001,
                "folder": 0}
SDCP_UDP_PORT = 3000
SDCP_CHUNK = 1024 * 1024
CHITU_BLOCK = 1280             # data bytes per UDP packet (as ChiTu's own tools send)

Progress = Callable[[float], None]


class NetworkError(Exception):
    """A failure the user can act on; the message says what happened."""


@dataclass
class NetPrinter:
    name: str
    kind: str                       # one of KINDS
    host: str = ""                  # IP or host name (folder: the folder path)
    port: int = 0                   # 0 = the default for the kind
    api_key: str = ""
    user: str = ""
    password: str = ""
    storage: str = "local"          # PrusaLink storage: local (SL1/SL1S) or usb (MK4, XL...)
    printer_id: str = ""            # the UniSlicer printer profile this machine prints with
    mainboard_id: str = ""          # SDCP
    network_jobs: bool = False      # SDCP V1/V2 (Phrozen XL): send / start / pause / stop over the network -
                                    # off unless the user turns it on for this printer (the controlled test)
    link: str = ""                  # SDCP: how it was last reached - "v2" (MQTT, the XL), "udp" (older ChiTu)
                                    # or "" (the websocket, V3) - kept so a send never guesses again
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def base_url(self) -> str:
        host = self.host.strip()
        if host.startswith(("http://", "https://")):
            return host.rstrip("/")
        port = self.port or DEFAULT_PORT.get(self.kind, 80)
        return f"http://{host}" + ("" if port == 80 else f":{port}")


# ---------------------------------------------------------------- storage
def _path(folder: str | None = None) -> str:
    return os.path.join(folder or profiles.USER_DIR, FILE_NAME)


def load_printers(folder: str | None = None) -> list[NetPrinter]:
    try:
        with open(_path(folder), "r", encoding="utf-8") as fh:
            rows = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        try:
            out.append(NetPrinter(**{k: v for k, v in r.items() if k in NetPrinter.__dataclass_fields__}))
        except TypeError:
            continue
    return out


def save_order(ids: list[str], folder: str | None = None) -> bool:
    """Put the saved printers in the user's order (the "Send to printer" list follows it) and change nothing
    else: a printer not yet saved, or edits not yet saved, stay out. A saved printer missing from ``ids`` keeps
    its place after the ordered ones. False when nothing changed."""
    saved = load_printers(folder)
    rank = {pid: i for i, pid in enumerate(ids)}
    ordered = sorted(saved, key=lambda p: (rank.get(p.id, len(rank)), saved.index(p)))
    if [p.id for p in ordered] == [p.id for p in saved]:
        return False
    save_printers(ordered, folder)
    return True


def written_over(before: list[NetPrinter], items: list[NetPrinter]) -> list[tuple[NetPrinter, NetPrinter]]:
    """(as it was, as it is now) for every printer of the list whose kind or address is now another: a new printer
    typed in without "Add" first writes over the one that was selected."""
    was = {p.id: p for p in before}
    return [(was[p.id], p) for p in items if p.id in was
            and (p.kind != was[p.id].kind or p.host.strip() != was[p.id].host.strip())]


def keep_both(old: NetPrinter, new: NetPrinter, items: list[NetPrinter]) -> list[NetPrinter]:
    """The old printer back in its place, as it was, and what was typed over it as a printer of its own, last."""
    fresh = replace(new, id=uuid.uuid4().hex[:12], mainboard_id="", link="")
    return [replace(old) if p.id == old.id else p for p in items] + [fresh]


def save_printers(items: list[NetPrinter], folder: str | None = None) -> None:
    path = _path(folder)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump([asdict(p) for p in items], fh, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------- HTTP helpers
class _Body:
    """File-like request body (prefix + file + suffix) that reports upload progress."""

    def __init__(self, parts: list, progress: Progress | None, cancelled=None):
        self.parts = parts                         # bytes, or (path, offset, length)
        self.total = sum(len(p) if isinstance(p, bytes) else p[2] for p in parts)
        self.sent = 0
        self.progress = progress
        self.cancelled = cancelled
        self._i = 0
        self._fh = None
        self._left = 0
        self._buf = b""

    def __len__(self):
        return self.total

    def close(self) -> None:
        if self._fh is not None and not self._fh.closed:
            self._fh.close()

    def _rewind(self) -> None:
        self.close()
        self._i, self._fh, self._left, self._buf, self.sent, self._done = 0, None, 0, b"", 0, False

    def read(self, n: int = 65536) -> bytes:
        if self.cancelled and self.cancelled():
            self.close()
            raise InterruptedError()
        if getattr(self, "_done", False):
            # read again after the end: the request is being sent again (the printer asked for the user and
            # password first) - from the start, or it went with no bytes and waited for the time-out
            self._rewind()
        while not self._buf and not self._left and self._i < len(self.parts):
            part = self.parts[self._i]
            self._i += 1
            if isinstance(part, bytes):
                self._buf = part
            else:
                self._fh = open(part[0], "rb")
                self._fh.seek(part[1])
                self._left = part[2]
        if self._buf:
            out, self._buf = self._buf[:n], self._buf[n:]
        elif self._left:
            out = self._fh.read(min(n, self._left))
            self._left -= len(out)
            if not self._left:
                self._fh.close()
        else:
            out = b""
            self._done = True
        self.sent += len(out)
        if self.progress and self.total:
            self.progress(self.sent / self.total)
        return out


def _multipart(fields: dict, file_field: str, filename: str, file_part, progress=None, cancelled=None):
    boundary = "----UniSlicer" + uuid.uuid4().hex
    pre = b""
    for k, v in fields.items():
        pre += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    pre += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode()
    post = f"\r\n--{boundary}--\r\n".encode()
    body = _Body([pre, file_part, post], progress, cancelled)
    return body, f"multipart/form-data; boundary={boundary}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """An upload or a command is not sent on to another address: urllib turns a redirected POST into a GET
    without the file, and the page it lands on answers 200 - the print was reported sent but never arrived."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(p: NetPrinter, method: str, path: str, body=None, headers=None, timeout: float = 15.0):
    url = p.base_url() + path
    h = dict(headers or {})
    if p.api_key:
        h["X-Api-Key"] = p.api_key
    if body is not None and hasattr(body, "read"):
        h["Content-Length"] = str(len(body))
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    handlers = []
    if p.user and not p.api_key:
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, p.base_url(), p.user, p.password)
        handlers += [urllib.request.HTTPDigestAuthHandler(mgr), urllib.request.HTTPBasicAuthHandler(mgr)]
    if method not in ("GET", "HEAD"):
        handlers.append(_NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, raw
    except InterruptedError:
        raise                                 # cancelled by the user: not "the printer does not answer"
    except urllib.error.HTTPError as e:
        raw = e.read() if hasattr(e, "read") else b""
        if e.code in (401, 403):
            raise NetworkError("auth") from e
        if 300 <= e.code < 400:
            where = (e.headers or {}).get("Location", "") if hasattr(e, "headers") else ""
            raise NetworkError(f"HTTP {e.code}: the printer sent the request on to {where or 'another address'}"
                               " - check the printer's address and port") from e
        raise NetworkError(f"HTTP {e.code}: {raw[:200].decode('utf-8', 'replace')}") from e
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        if isinstance(getattr(e, "reason", None), InterruptedError):
            raise e.reason
        reason = getattr(e, "reason", e)
        raise NetworkError(f"unreachable: {reason}") from e
    finally:
        if hasattr(body, "close"):
            body.close()                      # the print file is not held open (Windows could not delete it)


def _lenient_post(host: str, port: int, path: str, body, headers: dict, timeout: float = 60.0) -> tuple[int, bytes]:
    """POST over a plain socket, reading the reply leniently. Phrozen / ChiTu SDCP V3 firmware (e.g. Sonic LS+
    1.1.8) writes its WebSocket status broadcast onto the upload connection before the HTTP reply, so a
    normal HTTP client stops at "BadStatusLine"; here anything before "HTTP/1." is skipped."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        raise NetworkError(f"unreachable: {e}") from e
    try:
        size = len(body)
        head = [f"POST {path} HTTP/1.1", f"Host: {host}:{port}", f"Content-Length: {size}", "Connection: close"]
        head += [f"{k}: {v}" for k, v in headers.items()]
        t0 = time.monotonic()
        sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
        while True:
            block = body.read(1 << 16)
            if not block:
                break
            sock.sendall(block)
        t_sent = time.monotonic()
        data = b""
        # the status broadcasts keep the line busy, so the socket timeout alone may never fire: stop waiting
        # for the reply after ``timeout`` seconds in all (the upload itself is done by now)
        deadline = time.monotonic() + timeout
        while True:
            if time.monotonic() > deadline:
                break
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
            start = data.find(b"HTTP/1.")
            if start >= 0 and b"\r\n\r\n" in data[start:]:
                hdr, _, rest = data[start:].partition(b"\r\n\r\n")
                length = None
                for line in hdr.split(b"\r\n")[1:]:
                    k, _, v = line.partition(b":")
                    if k.strip().lower() == b"content-length":
                        length = int(v.strip() or 0)
                if length is not None and len(rest) >= length:
                    break
                # no length given (the printer keeps the line open with its broadcasts): a whole JSON answer
                # is enough - waiting for the line to close cost seconds on every 1 MB part
                if length is None:
                    i, j = rest.find(b"{"), rest.rfind(b"}")
                    if i >= 0 and j > i and _json(rest[i:j + 1]) is not None:
                        break
    except InterruptedError:
        raise                                 # cancelled by the user
    except OSError as e:
        raise NetworkError(f"unreachable: {e}") from e
    finally:
        sock.close()
        if hasattr(body, "close"):
            body.close()
        try:
            UPLOAD_TIMING["parts"] = UPLOAD_TIMING.get("parts", 0) + 1
            UPLOAD_TIMING["sending_s"] = UPLOAD_TIMING.get("sending_s", 0.0) + (t_sent - t0)
            UPLOAD_TIMING["waiting_s"] = UPLOAD_TIMING.get("waiting_s", 0.0) + (time.monotonic() - t_sent)
        except NameError:                     # failed before sending
            pass
    start = data.find(b"HTTP/1.")
    if start < 0:
        raise NetworkError("no HTTP reply from the printer")
    hdr, _, rest = data[start:].partition(b"\r\n\r\n")
    lines = hdr.split(b"\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        raise NetworkError("bad HTTP reply: " + lines[0][:80].decode("latin-1")) from None
    length = None
    for line in lines[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == b"content-length":
            length = int(v.strip() or 0)
    payload = rest[:length] if length is not None else rest
    # a body may itself be followed (or preceded) by more broadcast frames: keep the JSON object only
    i, j = payload.find(b"{"), payload.rfind(b"}")
    if length is None and i >= 0 and j > i:
        payload = payload[i:j + 1]
    if status >= 400:
        raise NetworkError(f"HTTP {status}: {payload[:200].decode('utf-8', 'replace')}")
    return status, payload


_V2_URL_FORM: dict = {}       # host -> the form of the file link its printer fetched last ("ipaddr" / "address")
UPLOAD_TIMING: dict = {}      # the current send's parts: time sending them vs waiting for the printer's answer


def _json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8") or "null")
    except ValueError:
        return None


# ---------------------------------------------------------------- WebSocket (for SDCP)
class WebSocket:
    """Minimal RFC 6455 client: text frames, ping/pong, close."""

    def __init__(self, host: str, port: int, path: str = "/websocket", timeout: float = 8.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise NetworkError("websocket closed during handshake")
            head += chunk
        head, self._rest = head.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0] + b" ":
            raise NetworkError("websocket refused: " + head.split(b"\r\n", 1)[0].decode("latin-1"))
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        if accept not in head:
            raise NetworkError("websocket handshake mismatch")

    def _recv_exact(self, n: int) -> bytes:
        out = b""
        if self._rest:
            out, self._rest = self._rest[:n], self._rest[n:]
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise NetworkError("websocket closed")
            out += chunk
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        head = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv(self) -> str | None:
        """Next text message (None when the server closes)."""
        while True:
            b0, b1 = self._recv_exact(2)
            op, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if b1 & 0x80 else None
            data = self._recv_exact(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 0x9:
                self._send_frame(0xA, data)
            elif op == 0x8:
                return None
            elif op in (0x1, 0x0):
                return data.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------- SDCP (ELEGOO and ChiTu boards)
def _chitu_parse(raw: bytes, addr: str) -> dict | None:
    """The older boards' answer to M99999: ``ok MAC:<mac> IP:<ip> VER:<version> ID:<id> NAME:<name>``."""
    text = raw.decode("latin-1", "replace").strip()
    if not text.startswith("ok") or "MAC:" not in text and "NAME:" not in text:
        return None
    vals = dict(re.findall(r"(MAC|IP|VER|ID|NAME):(.*?)(?=\s+(?:MAC|IP|VER|ID|NAME):|$)", text))
    name = vals.get("NAME", "").strip()
    return {"kind": "sdcp", "legacy": True, "name": name or addr, "model": name or "ChiTu (UDP)",
            "host": (vals.get("IP") or addr).strip(), "mainboard_id": vals.get("ID", "").strip(),
            "firmware": vals.get("VER", "").strip(), "mac": vals.get("MAC", "").strip(), "resolution": "",
            "brand": ""}


_RAW_HELLO: dict = {}         # host -> its last M99999 answer as it came (kept to a file by _SdcpMqtt._hello)


def _sdcp_parse(raw: bytes, addr: str) -> dict | None:
    if raw[:2] == b"ok":
        return _chitu_parse(raw, addr)
    j = _json(raw)
    if not isinstance(j, dict) or not isinstance(j.get("Data"), dict):
        return None
    d = j["Data"]
    if len(_RAW_HELLO) < 64 or addr in _RAW_HELLO:
        _RAW_HELLO[addr] = j
    a = d.get("Attributes") if isinstance(d.get("Attributes"), dict) else d   # both reply shapes exist
    return {"kind": "sdcp", "name": a.get("Name") or a.get("MachineName") or addr,
            "model": a.get("MachineName", ""), "host": a.get("MainboardIP") or addr,
            "mainboard_id": a.get("MainboardID", ""), "firmware": a.get("FirmwareVersion", ""),
            "resolution": a.get("Resolution", ""), "brand": a.get("BrandName", ""),
            "protocol": a.get("ProtocolVersion", ""), "id": j.get("Id", ""),
            # how many computers the printer keeps an MQTT link to (SDCP V1/V2: it retries them by itself until
            # told "disconnect" - stale ones are the likely cause of the XL freeze of 2026-12-03)
            "sdcp_links": a.get("NumberOfLocalSDCPServicesConnected")
            if isinstance(a.get("NumberOfLocalSDCPServicesConnected"), int) else None,
            "sdcp_links_max": a.get("MaximumLocalSDCPSercicesAllowed", a.get("MaximumLocalSDCPServicesAllowed")),
            "status": d.get("Status") if isinstance(d.get("Status"), dict) else {}}


def discover(timeout: float = 2.0, targets: list[str] | None = None) -> list[dict]:
    """Find SDCP printers: broadcast "M99999" to UDP 3000 and collect the replies."""
    found: dict[str, dict] = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.3)
        s.bind(("", 0))
        for t in targets or ["255.255.255.255"]:
            try:
                s.sendto(b"M99999", (t, SDCP_UDP_PORT))
            except OSError:
                pass
        end = time.time() + timeout
        while time.time() < end:
            try:
                raw, (addr, _port) = s.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            info = _sdcp_parse(raw, addr)
            if info:
                found[info["host"]] = info
    finally:
        s.close()
    return list(found.values())


# ---------------------------------------------------------------- whole-network scan
SCAN_PORTS = (80, 7125, 4408, 4409, 5000, 9999, 3030, 42512, 4840)


def local_networks() -> list[str]:
    """IPv4 prefixes (a.b.c) of this computer's local networks (Wi-Fi and cable)."""
    found = []
    try:                                         # the address used for the default route
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        found.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        found += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    out = []
    for ip in found:
        if ip.startswith(("127.", "169.254.")) or ip.count(".") != 3:
            continue
        prefix = ip.rsplit(".", 1)[0]
        if prefix not in out:
            out.append(prefix)
    return out


def _open_port(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_json(host: str, port: int, path: str, timeout: float = 1.5):
    """(status, json or None, headers) of a GET, without raising."""
    url = f"http://{host}" + ("" if port == 80 else f":{port}") + path
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}),
                                    timeout=timeout) as r:
            return r.status, _json(r.read(65536)), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, None, dict(e.headers or {})
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        # HTTPException: a device that answers with something that is not HTTP (BadStatusLine, e.g. a page
        # without a status line), or hangs up mid-reply - it is simply not a printer we know
        return 0, None, {}


def identify(host: str, ports: set[int]) -> list[dict]:
    """What printer service answers on ``host`` (given its open ports)."""
    out = []
    for port in [p for p in (7125, 4408, 4409, 80) if p in ports]:
        code, j, _ = _http_json(host, port, "/server/info")
        if code == 200 and isinstance(j, dict) and isinstance(j.get("result"), dict):
            _, pi, _ = _http_json(host, port, "/printer/info")
            info = (pi or {}).get("result") or {} if isinstance(pi, dict) else {}
            out.append({"kind": "moonraker", "host": host, "port": port,
                         "name": info.get("hostname") or host, "model": "Klipper / Moonraker"})
            if 9999 in ports:                      # a Creality running Moonraker: say which one
                c = creality_info(host)
                if c is not None:
                    out[-1]["model"] = c["model"] + " (Moonraker)"
                    out[-1]["name"] = c["name"]
            break
    if 80 in ports or 5000 in ports:
        for port in [p for p in (80, 5000) if p in ports]:
            code, j, headers = _http_json(host, port, "/api/version")
            text = json.dumps(j) if j is not None else ""
            auth = (headers.get("WWW-Authenticate") or headers.get("www-authenticate") or "").lower()
            if "prusalink" in text.lower() or "prusa" in text.lower() or (code == 401 and "printer api" in auth):
                out.append({"kind": "prusalink", "host": host, "port": port, "name": (j or {}).get("hostname") or host,
                            "model": (j or {}).get("text") or "Prusa (PrusaLink)"})
                break
            if "octoprint" in text.lower() or (code in (401, 403) and port == 5000):
                out.append({"kind": "octoprint", "host": host, "port": port, "name": host,
                            "model": (j or {}).get("text") or "OctoPrint"})
                break
    if 9999 in ports and not any(o["kind"] == "moonraker" for o in out):
        info = creality_info(host)
        if info is not None:
            out.append(info)
    return out


ASIGA_MODELS = (("ultra", "32", "asiga_ultra_32"), ("ultra", "", "asiga_ultra_50"), ("max", "", "asiga_max2_53"),
                ("pro", "45", "asiga_pro4k_45"), ("pro", "80", "asiga_pro4k_80"), ("pro", "", "asiga_pro4k_65"))


def asiga_identify(host: str, ports: set[int]) -> list[dict]:
    """An Asiga machine: a printer answers on OPC UA (port 4840) with its serial number and takes builds on port
    42512; a curing unit (Flash) takes builds on 42512 without being a printer."""
    from . import asiga_opcua
    if not ports & {42512, 4840}:
        return []
    v = asiga_opcua.identify(host) if 4840 in ports else None
    if v is not None:
        model = (v.get("Model") or "").strip()
        serial = str(v.get("SerialNumber") or "").strip()
        low = model.lower()
        pid = next((p for word, sub, p in ASIGA_MODELS if word in low and sub in low), "") if model else ""
        return [{"kind": "asiga", "host": host, "port": 0, "name": f"Asiga {model or serial or host}".strip(),
                 "model": f"Asiga {model}".strip() if model else "Asiga", "serial": serial, "printer_id": pid}]
    if 42512 in ports:
        try:
            _open(NetPrinter("probe", "asiga", host), "HEAD", "/", timeout=3)
        except (OSError, NetworkError):
            return []
        return [{"kind": "asiga_cure", "host": host, "port": 0, "name": "Asiga Flash", "model": "Asiga Flash"}]
    return []


def scan(progress=None, cancelled=None, timeout: float = 0.3, prefixes: list[str] | None = None) -> list[dict]:
    """Find printers on the local network: SDCP broadcast, then every address of the local network(s)
    probed on the ports printers listen on (Moonraker / Klipper incl. Creality, PrusaLink, OctoPrint,
    Creality LAN mode, ELEGOO SDCP, Asiga printers and their Flash curing unit)."""
    from concurrent.futures import ThreadPoolExecutor
    found: dict[tuple, dict] = {}
    for h in discover(1.5):
        found[(h["host"], "sdcp")] = h
    prefixes = prefixes if prefixes is not None else local_networks()
    hosts = [f"{p}.{i}" for p in prefixes for i in range(1, 255)]
    jobs = [(h, port) for h in hosts for port in SCAN_PORTS]
    open_ports: dict[str, set] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=128) as pool:
        for (h, port), ok in zip(jobs, pool.map(lambda hp: _open_port(hp[0], hp[1], timeout), jobs)):
            done += 1
            if progress and done % 64 == 0:
                progress(0.8 * done / len(jobs))
            if cancelled and cancelled():
                raise InterruptedError()
            if ok:
                open_ports.setdefault(h, set()).add(port)
        candidates = [h for h, ports in open_ports.items()
                      if ports & {80, 7125, 4408, 4409, 5000, 9999, 3030, 42512, 4840}]
        def safe_identify(h):
            try:
                if open_ports[h] & {42512, 4840}:
                    hits = asiga_identify(h, open_ports[h])
                    if hits:
                        return hits
                return identify(h, open_ports[h])
            except Exception:              # one odd device (router page, camera, NAS...) never stops the scan
                return []
        for h, results in zip(candidates, pool.map(safe_identify, candidates)):
            for r in results:
                found.setdefault((r["host"], r["kind"]), r)
            if 3030 in open_ports[h] and (h, "sdcp") not in found:
                found[(h, "sdcp")] = {"kind": "sdcp", "host": h, "name": h, "model": "SDCP (ELEGOO / ChiTu)",
                                      "mainboard_id": ""}
    if progress:
        progress(1.0)
    return sorted(found.values(), key=lambda d: tuple(int(x) for x in d["host"].split(".")) if d["host"].count(".") == 3 else (999,))


def _creality_ws(host: str, timeout: float = 3.0) -> "WebSocket":
    """The Creality LAN-mode WebSocket (port 9999; path "/" on most firmware, "/websocket" on some)."""
    last = None
    for path in ("/", "/websocket"):
        try:
            return WebSocket(host, 9999, path, timeout=timeout)
        except (NetworkError, OSError) as e:
            last = e
    raise NetworkError(f"unreachable: Creality LAN mode (port 9999) did not answer ({last})")


def _creality_read(ws: "WebSocket", until, seconds: float = 3.0) -> dict:
    """Collect the printer's JSON telemetry until ``until(telemetry)`` or the time is up; answers heartbeats."""
    telem: dict = {}
    ws.sock.settimeout(seconds)
    end = time.time() + seconds
    try:
        while time.time() < end:
            msg = ws.recv()
            if msg is None:
                break
            if msg.strip() == "ok":
                continue
            j = _json(msg.encode())
            if not isinstance(j, dict):
                continue
            if j.get("ModeCode") == "heart_beat":
                ws.send("ok")
                continue
            telem.update(j)
            if until(telem):
                break
    except (socket.timeout, OSError, NetworkError):
        pass
    return telem


def _norm_colour(c) -> str:
    """CFS colours come as "#0RRGGBB" / "0RRGGBB" / "#RRGGBB"."""
    h = "".join(ch for ch in str(c or "") if ch in "0123456789abcdefABCDEF")
    return "#" + h[-6:].upper() if len(h) >= 6 else ""


def parse_cfs_boxes(boxs_info) -> list[dict]:
    """The filaments in a Creality CFS (boxsInfo.materialBoxs, as K2 / SPARKX firmware reports it):
    one entry per slot with its label (1A..4D, or EXT for the external spool), colour, type and name."""
    if isinstance(boxs_info, dict) and "boxsInfo" in boxs_info and "materialBoxs" not in boxs_info:
        boxs_info = boxs_info["boxsInfo"]
    boxes = (boxs_info or {}).get("materialBoxs") or [] if isinstance(boxs_info, dict) else []
    out = []
    for box in boxes:
        if not isinstance(box, dict):
            continue
        is_cfs = box.get("type") in (0, 2) and int(box.get("id", 0) or 0) >= 1
        for k, m in enumerate(box.get("materials") or []):
            if not isinstance(m, dict):
                continue
            loaded = bool(m.get("state")) and bool(m.get("vendor") or m.get("type") or m.get("name"))
            idx = int(m.get("id", k) if str(m.get("id", k)).isdigit() else k)
            out.append({
                "slot": f"{int(box.get('id', 1))}{chr(65 + idx)}" if is_cfs else "EXT",
                "colour": _norm_colour(m.get("color")),
                "type": str(m.get("type") or "").upper(),
                "name": str(m.get("name") or ""),
                "vendor": str(m.get("vendor") or ""),
                "loaded": loaded,
                "percent": m.get("percent") if isinstance(m.get("percent"), (int, float)) else None,
            })
    return out


def creality_cfs_slots(host: str, timeout: float = 4.0) -> list[dict]:
    """Ask a Creality printer (LAN mode, port 9999) which filaments are in its CFS slots right now."""
    ws = _creality_ws(host, timeout)
    try:
        ws.send(json.dumps({"method": "get", "params": {"boxsInfo": 1}}))
        telem = _creality_read(ws, lambda t: "boxsInfo" in t, timeout)
    finally:
        ws.close()
    if "boxsInfo" not in telem:
        raise NetworkError("no answer from the printer: no CFS information (is the CFS connected?)")
    return parse_cfs_boxes(telem["boxsInfo"])


def creality_info(host: str) -> dict | None:
    """Creality LAN mode (K1 / K2 / Hi / SPARKX i7 stock firmware): a WebSocket on port 9999 that sends
    the printer's state as JSON. Returns what it says about itself, or None."""
    try:
        ws = _creality_ws(host, 2.0)
    except NetworkError:
        return None
    try:
        ws.send(json.dumps({"method": "get", "params": {"ReqPrinterPara": 1}}))
        info = _creality_read(ws, lambda t: any(k in t for k in ("model", "modelVersion", "hostname")), 2.5)
    finally:
        ws.close()
    model = str(info.get("model") or info.get("modelVersion") or "")
    return {"kind": "creality", "host": host, "port": 80, "name": str(info.get("hostname") or host),
            "model": ("Creality " + model).strip() if not model.lower().startswith("creality") else model}


class _Creality:
    """Creality stock firmware in LAN mode (turn on 'LAN mode' / 'LAN only' in the printer's network
    settings): files are uploaded over HTTP (POST /upload/<name>, field "file") and printed through the
    port-9999 WebSocket. When the printer also runs Moonraker (port 7125), the Moonraker connection is
    used instead because it is documented."""
    GCODE_DIRS = ("/mnt/UDISK/printer_data/gcodes", "/usr/data/printer_data/gcodes")

    def __init__(self, p):
        self.p = p

    def _moonraker(self):
        if _open_port(self.p.host, 7125, 0.8):
            code, j, _ = _http_json(self.p.host, 7125, "/server/info")
            if code == 200 and isinstance(j, dict) and "result" in j:
                return _Moonraker(NetPrinter(self.p.name, "moonraker", self.p.host, 7125, self.p.api_key))
        return None

    def test(self):
        m = self._moonraker()
        info = creality_info(self.p.host)
        if info is None and m is None:
            raise NetworkError("unreachable: no answer on port 9999 - turn on LAN mode in the printer's "
                               "network settings")
        text = info["model"] if info else "Creality"
        return text + (" · Moonraker" if m else " · LAN mode")

    def upload(self, path, name, progress=None, cancelled=None, start=False):
        m = self._moonraker()
        if m is not None:
            return m.upload(path, name, progress, cancelled, start)
        body, ctype = _multipart({}, "file", name, (path, 0, os.path.getsize(path)), progress, cancelled)
        port = self.p.port or 80
        q = NetPrinter(self.p.name, "creality", self.p.host, port, self.p.api_key)
        _open(q, "POST", f"/upload/{urllib.parse.quote(name)}", body, {"Content-Type": ctype}, timeout=180)
        if start:
            self.start(name)

    def start(self, name):
        ws = _creality_ws(self.p.host)
        try:
            ws.send(json.dumps({"method": "get", "params": {"ReqPrinterPara": 1}}))
            telem = _creality_read(ws, lambda t: "model" in t or "hostname" in t, 2.0)
            model = str(telem.get("model", "")).upper()
            folder = self.GCODE_DIRS[1] if ("K1" in model or "HI" in model or "ENDER" in model) else self.GCODE_DIRS[0]
            ws.send(json.dumps({"method": "set", "params": {"opGcodeFile": f"printprt:{folder}/{name}",
                                                             "enableSelfTest": 0}}))
            _creality_read(ws, lambda t: t.get("state") in (1, "1") or "printFileName" in t, 3.0)
        finally:
            ws.close()

    def status(self):
        m = self._moonraker()
        if m is not None:
            return m.status()
        ws = _creality_ws(self.p.host)
        try:
            ws.send(json.dumps({"method": "get", "params": {"ReqPrinterPara": 1}}))
            t = _creality_read(ws, lambda t: "state" in t and "printProgress" in t, 3.0)
        finally:
            ws.close()
        states = {0: "idle", 1: "printing", 2: "paused", 3: "complete"}
        st = t.get("state", t.get("deviceState"))
        try:
            st = states.get(int(st), str(st))
        except (TypeError, ValueError):
            st = str(st or "")
        name = str(t.get("printFileName", "")).split("/")[-1]
        prog = t.get("printProgress", t.get("dProgress"))
        return {"state": st, "file": name, "layer": t.get("layer"), "layers": t.get("TotalLayer"),
                "percent": float(prog) if isinstance(prog, (int, float)) else None}

    def control(self, action):
        m = self._moonraker()
        if m is not None:
            return m.control(action)
        ws = _creality_ws(self.p.host)
        try:
            ws.send(json.dumps({"method": "set", "params": {"pause": {"pause": 1, "resume": 0}[action]}
                                if action in ("pause", "resume") else {"stop": 1}}))
            _creality_read(ws, lambda t: "state" in t, 2.0)
        finally:
            ws.close()


class _Sdcp:
    def __init__(self, p: NetPrinter):
        self.p = p

    def _ids(self) -> str:
        if not self.p.mainboard_id:
            hits = discover(1.5, [self.p.host])
            if not hits:
                raise NetworkError("unreachable: no SDCP reply from " + self.p.host)
            self.p.mainboard_id = hits[0]["mainboard_id"]
            _remember(self.p)                  # kept: it finds the printer again when its address changes
        return self.p.mainboard_id

    def _request(self, cmd: int, data: dict, want: str = "response", timeout: float = 8.0) -> dict:
        mid = self._ids()
        ws = WebSocket(self.p.host, self.p.port or 3030)
        try:
            rid = uuid.uuid4().hex
            ws.send(json.dumps({"Id": uuid.uuid4().hex, "Data": {"Cmd": cmd, "Data": data, "RequestID": rid,
                                "MainboardID": mid, "TimeStamp": int(time.time()), "From": 0},
                                "Topic": f"sdcp/request/{mid}"}))
            end = time.time() + timeout
            ws.sock.settimeout(timeout)
            while time.time() < end:
                msg = ws.recv()
                if msg is None:
                    break
                j = _json(msg.encode())
                if not isinstance(j, dict):
                    continue
                topic = str(j.get("Topic", ""))
                if want == "status" and "status" in topic:
                    return j
                d = j.get("Data") or {}
                if want == "response" and "response" in topic and d.get("RequestID") in (rid, None):
                    return d.get("Data") or {}
            raise NetworkError("no answer from the printer")
        except socket.timeout as e:
            raise NetworkError("no answer from the printer") from e
        finally:
            ws.close()

    def test(self) -> str:
        hits = discover(1.5, [self.p.host])
        if not hits:
            raise NetworkError("unreachable: no SDCP reply from " + self.p.host)
        h = hits[0]
        self.p.mainboard_id = h["mainboard_id"]
        return f"{h['model'] or h['name']} · FW {h['firmware']}".strip(" ·")

    def upload(self, path: str, name: str, progress=None, cancelled=None) -> None:
        size = os.path.getsize(path)
        md5 = hashlib.md5()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                md5.update(block)
        file_id = uuid.uuid4().hex
        offset = 0
        while offset < size or size == 0:
            n = min(SDCP_CHUNK, size - offset)
            body, ctype = _multipart({"S-File-MD5": md5.hexdigest(), "Check": "1", "Offset": str(offset),
                                      "Uuid": file_id, "TotalSize": str(size)}, "File", name,
                                     (path, offset, n),
                                     (lambda f, o=offset, n=n: progress((o + f * n) / max(size, 1))) if progress else None,
                                     cancelled)
            _, raw = _lenient_post(self.p.host, self.p.port or DEFAULT_PORT["sdcp"], "/uploadFile/upload", body,
                                   {"Content-Type": ctype}, timeout=60)
            j = _json(raw) or {}
            if not j.get("success", False):
                raise NetworkError(f"upload refused: {raw[:200].decode('utf-8', 'replace')}")
            offset += n
            if size == 0:
                break

    def start(self, name: str) -> None:
        # just after the upload the printer may still be writing the file: "file not found" (code 2) - the lab's
        # CS+ refused the first start of a 11.6 MB plate this way and took the same send again a minute later
        end = time.time() + 30
        while True:
            ack = self._request(128, {"Filename": name, "StartLayer": 0}).get("Ack", 0)
            if ack != 2 or time.time() > end:
                break
            time.sleep(3)
        if ack:
            reasons = {1: "busy", 2: "file not found", 3: "MD5 check failed", 4: "file read error",
                       5: "wrong resolution for this printer", 6: "unknown file format", 7: "file is for another model"}
            raise NetworkError("printer refused: " + reasons.get(ack, f"code {ack}"))

    def status(self) -> dict:
        j = self._request(0, {}, want="status")
        st = (j.get("Data") or {}).get("Status") or j.get("Status") or {}
        info = st.get("PrintInfo") or {}
        states = {0: "idle", 1: "printing", 2: "receiving file", 3: "exposure test", 4: "device test"}
        cur = st.get("CurrentStatus")
        cur = cur[0] if isinstance(cur, list) and cur else cur
        return {"state": states.get(cur, str(cur)), "file": info.get("Filename", ""),
                "layer": info.get("CurrentLayer"), "layers": info.get("TotalLayer")}

    def control(self, action):
        ack = self._request({"pause": 129, "stop": 130, "resume": 131}[action], {}).get("Ack", 0)
        if ack:
            raise NetworkError(f"printer refused: code {ack}")


# ---------------------------------------------------------------- SDCP V1/V2 (MQTT): Phrozen XL 4K Plus...
class _MqttLink:
    """The tiny MQTT broker an SDCP V1/V2 printer talks to. Those printers keep no port open: told
    "M66666 <port>" on UDP 3000, the printer connects to this computer as an MQTT client, subscribes to
    /sdcp/request/<board> and publishes /sdcp/response|status|attributes/<board> (as in vvuk/cassini)."""

    def __init__(self, host: str, timeout: float = 10.0, port: int | None = None):
        self.host, self.timeout = host, timeout
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        want = V2_PORT if port is None else port
        try:
            self.srv.bind(("", want))
        except OSError as e:
            self.srv.close()
            raise NetworkError(f"busy: UniSlicer's printer port {want} is in use (another UniSlicer window "
                               "talking to a printer?) - try again in a moment") from e
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.conn = None
        self.buf = b""
        self.pid = 0
        self.topics: set[str] = set()

    @staticmethod
    def _len(n: int) -> bytes:
        out = bytearray()
        while True:
            d, n = n % 128, n // 128
            out.append(d | (0x80 if n else 0))
            if not n:
                return bytes(out)

    def _send(self, ptype: int, body: bytes, flags: int = 0):
        self.conn.sendall(bytes([ptype << 4 | flags]) + self._len(len(body)) + body)

    def _packet(self, deadline: float):
        while True:
            if len(self.buf) >= 2:
                n, mult, i = 0, 1, 1
                while i < len(self.buf):
                    n += (self.buf[i] & 0x7F) * mult
                    mult *= 128
                    i += 1
                    if not self.buf[i - 1] & 0x80:
                        break
                else:
                    i = None
                if i is not None and len(self.buf) >= i + n:
                    head, body = self.buf[0], self.buf[i:i + n]
                    self.buf = self.buf[i + n:]
                    return head >> 4, head & 0x0F, body
            left = deadline - time.time()
            if left <= 0:
                raise NetworkError("no answer from the printer")
            self.conn.settimeout(left)
            try:
                chunk = self.conn.recv(65536)
            except socket.timeout as e:
                raise NetworkError("no answer from the printer") from e
            if not chunk:
                raise NetworkError("the printer closed the connection")
            self.buf += chunk

    def accept(self, wait: float) -> bool:
        """Take the printer's own connection (it alone: another device knocking is turned away)."""
        end = time.time() + wait
        while True:
            left = end - time.time()
            if left <= 0:
                return False
            self.srv.settimeout(left)
            try:
                conn, (addr, _p) = self.srv.accept()
            except socket.timeout:
                return False
            if addr == self.host or self.host in ("127.0.0.1", "localhost"):
                self.conn = conn
                return True
            conn.close()

    def open(self, ask: bool = True):
        """``ask``: send "M66666 <port>" first; without it, wait for a printer that already knows this port
        and reconnects by itself (the XL does, until told "disconnect")."""
        if ask:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                u.sendto(f"M66666 {self.port}".encode(), (self.host, SDCP_UDP_PORT))
            finally:
                u.close()
        if not self.accept(self.timeout):
            raise NetworkError("unreachable: the printer did not connect back to UniSlicer (port "
                               f"{self.port}) - allow UniSlicer in the Windows firewall (private network)")
        end = time.time() + self.timeout
        while not self.topics:
            ptype, flags, body = self._packet(end)
            self._handle(ptype, flags, body)

    def _handle(self, ptype, flags, body):
        """Answer what the printer sends; returns (topic, payload) for a PUBLISH."""
        if ptype == 1:                                     # CONNECT
            self._send(2, b"\x00\x00")
        elif ptype == 8:                                   # SUBSCRIBE
            pid, rest = body[:2], body[2:]
            n = struct.unpack("!H", rest[:2])[0]
            self.topics.add(rest[2:2 + n].decode("utf-8", "replace"))
            qos = rest[2 + n] if len(rest) > 2 + n else 0
            self._send(9, pid + bytes([qos]))
        elif ptype == 12:                                  # PINGREQ
            self._send(13, b"")
        elif ptype == 3:                                   # PUBLISH
            n = struct.unpack("!H", body[:2])[0]
            topic = body[2:2 + n].decode("utf-8", "replace")
            pos = 2 + n
            if (flags >> 1) & 3:
                pid = body[pos:pos + 2]
                pos += 2
                self._send(4, pid)                         # PUBACK
            return topic, body[pos:]
        return None

    def publish(self, topic: str, payload: str):
        self.pid = self.pid % 65535 + 1
        t = topic.encode()
        # as cassini (tested on these printers): a packet id is always sent
        self._send(3, struct.pack("!H", len(t)) + t + struct.pack("!H", self.pid) + payload.encode())

    def next_message(self, deadline: float):
        while True:
            got = self._handle(*self._packet(deadline))
            if got:
                return got

    def close(self):
        for s in (self.conn, self.srv):
            try:
                if s is not None:
                    s.close()
            except OSError:
                pass


class _V2Session:
    """One lasting MQTT link to an SDCP V1/V2 printer (kept between the dashboard's looks): the printer
    pushes its full state (layer, file, transfer) every few seconds over it; commands wait for their answer."""

    ALL: dict = {}                     # host -> session

    def __init__(self, host: str, hello: dict, timeout: float = 10.0, ask: bool = True, setup: bool = True):
        import threading
        self.host, self.board, self.ident = host, hello["mainboard_id"], hello.get("id", "")
        self.timeout = timeout
        self.cv = threading.Condition()
        self.responses: dict = {}
        self.status: dict = {}
        self.seq = 0
        self.alive = True
        self.send_lock = threading.Lock()
        self.link = _MqttLink(host, timeout)
        try:
            self.link.open(ask)
        except BaseException:
            self.link.close()
            raise
        threading.Thread(target=self._read, name=f"sdcp-{host}", daemon=True).start()
        if setup:
            self.command(0)
            self.command(1)
            self.command(512, {"TimePeriod": 5000})    # its state every 5 s (for the upload's progress)

    @classmethod
    def get(cls, host: str, hello: dict) -> "_V2Session":
        s = cls.ALL.get(host)
        if s is None or not s.alive:
            s = cls.ALL[host] = cls(host, hello)
        return s

    def _read(self):
        try:
            while self.alive:
                topic, payload = self.link.next_message(time.time() + 60)
                j = _json(payload) or {}
                d = j.get("Data") or {}
                with self.cv:
                    if topic.startswith("/sdcp/response/"):
                        self.responses[d.get("RequestID")] = d.get("Data") or {}
                    elif topic.startswith("/sdcp/status/") and isinstance(d.get("Status"), dict):
                        self.status = d["Status"]
                        self.seq += 1
                        _keep_raw(f"sdcp_{self.host}.json", j)
                    self.cv.notify_all()
        except (OSError, NetworkError):
            pass
        finally:
            self.close()

    def close(self):
        self.alive = False
        self.link.close()
        with self.cv:
            self.cv.notify_all()

    def command(self, cmd: int, data=None, wait: float | None = None) -> dict:
        rid = uuid.uuid4().hex
        with self.send_lock:
            self.link.publish(f"/sdcp/request/{self.board}", json.dumps(
                {"Id": self.ident, "Data": {"Cmd": cmd, "Data": data, "From": 0, "MainboardID": self.board,
                                            "RequestID": rid, "TimeStamp": int(time.time() * 1000)}}))
        end = time.time() + (wait or self.timeout)
        with self.cv:
            while rid not in self.responses:
                if not self.alive:
                    raise NetworkError("the printer closed the connection")
                left = end - time.time()
                if left <= 0:
                    raise NetworkError("no answer from the printer")
                self.cv.wait(left)
            res = self.responses.pop(rid)
        if res.get("Ack", 0):
            raise NetworkError(f"printer refused: code {res.get('Ack')}")
        return res

    def next_status(self, after: int, timeout: float) -> tuple[int, dict]:
        end = time.time() + timeout
        with self.cv:
            while self.seq <= after:
                if not self.alive:
                    raise NetworkError("the printer closed the connection")
                left = end - time.time()
                if left <= 0:
                    raise NetworkError("no answer from the printer")
                self.cv.wait(left)
            return self.seq, dict(self.status)


def _keep_raw(name: str, data) -> None:
    """A printer's last raw answer in ~/.unislicer (to check the dashboard against)."""
    try:
        d = os.path.join(os.path.expanduser("~"), ".unislicer")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except (OSError, TypeError, ValueError):
        pass


def sdcp_state(st: dict) -> dict:
    """The dashboard's view of an SDCP status block (V1/V2 and V3 share these names)."""
    info = st.get("PrintInfo") if isinstance(st.get("PrintInfo"), dict) else {}
    cur = st.get("CurrentStatus")
    cur = cur[0] if isinstance(cur, list) and cur else cur
    ps = info.get("Status")
    if cur in (0, None) and ps in (None, 0, 8, 9, 16):
        state = "idle"
    elif ps in (5, 6):
        state = "paused"
    elif cur in (0, None):
        state = "idle"
    else:
        state = "printing" if info else "busy"
    def num(*names):
        """A number by any of its names - some boards send numbers as text ("12")."""
        for n in names:
            v = info.get(n)
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                return v
            if isinstance(v, str):
                try:
                    return float(v) if "." in v else int(v)
                except ValueError:
                    continue
        return None
    layer, layers = num("CurrentLayer", "Layer"), num("TotalLayer", "TotalLayers")
    out = {"state": state, "file": info.get("Filename", "") or info.get("FileName", "") or "",
           "layer": int(layer) if layer is not None else None,
           "layers": int(layers) if layers is not None and layers > 0 else None}
    tot, now_t = num("TotalTicks", "TotalTime"), num("CurrentTicks", "CurrentTime")
    if state in ("printing", "paused") and isinstance(tot, (int, float)) and isinstance(now_t, (int, float)) \
            and tot > now_t >= 0:
        out["remaining_s"] = (tot - now_t) / 1000.0          # ticks are milliseconds
    return out


# SDCP V1/V2 printers (the lab's Phrozen XL 4K Plus): on 2026-12-03 all four froze mid-print (prints stopped,
# screens frozen) after a day of UniSlicer holding an MQTT link to each and asking every 10 s. Until a way is
# proven safe on a printer that is not printing, UniSlicer only LOOKS at them (M99999, once a minute) and
# never sends, starts, pauses or stops over the network.
V2_JOBS_ENABLED = False               # for every SDCP V2 printer; one printer: NetPrinter.network_jobs (the test)
V2_STATUS_EVERY = 60.0
V2_PORT = 18830                       # ONE fixed port: a link the printer remembers always comes back here
V2_LAST_CHECK: dict = {}              # after the last job: the printer's kept-link count before / after
_V2_LOOKS: dict = {}                  # host -> (time, state or error) of the last look


V2_MEMORY_FULL = "printer refused: code 3 (its memory is full)"      # its answer to the request to take a file


class _SdcpMqtt:
    """SDCP V1/V2 printers (the lab's Phrozen Sonic XL 4K Plus, firmware V1.1.4, protocol V2.0.0): no open
    port; they connect back to UniSlicer over MQTT (after "M66666 <port>" on UDP 3000) and fetch files over
    HTTP from it - one short link per job, closed at once. Its state is read from its UDP answer only."""

    def __init__(self, p: NetPrinter, timeout: float = 10.0):
        self.p, self.timeout = p, timeout

    def _hello(self) -> dict:
        hits = [h for h in discover(1.5, [self.p.host]) if not h.get("legacy")]
        if not hits:
            raise NetworkError("unreachable: no SDCP reply from " + self.p.host)
        h = hits[0]
        if _RAW_HELLO.get(self.p.host) is not None:
            # its last answer as it came (2026-12-06: the XL showed "Printing" with no layer or time left - what
            # its answer holds while printing is in this file)
            _keep_raw(f"sdcp_hello_{self.p.host}.json", _RAW_HELLO[self.p.host])
        if h.get("mainboard_id") and h["mainboard_id"] != self.p.mainboard_id:
            self.p.mainboard_id = h["mainboard_id"]
            _remember(self.p)
        return h

    def _once(self, work):
        """A short MQTT link for one job (send / start / pause / stop), closed at once with "disconnect".
        Never kept open and never opened just to look: on 2026-12-03 the lab's XL printers stopped answering
        (dashboard "cannot be reached", prints reported stuck) while the dashboard held a lasting link to each."""
        hello = self._hello()
        before = hello.get("sdcp_links")
        s = _V2Session(self.p.host, hello, self.timeout)
        try:
            return work(s)
        finally:
            try:
                s.command(64, wait=5)            # disconnect: the printer forgets this computer
            except NetworkError:
                pass
            s.close()
            # the printer must not keep a link to us: its own count, a moment later (kept for the test)
            time.sleep(1.5)
            try:
                after = self._hello().get("sdcp_links")
            except NetworkError:
                after = None
            V2_LAST_CHECK.clear()
            V2_LAST_CHECK.update(host=self.p.host, before=before, after=after, when=time.strftime("%H:%M:%S"))
            _V2_LOOKS.pop(self.p.host, None)

    def clean(self, wait: float = 20.0) -> bool:
        """Clear links the printer still keeps to this computer: it reconnects by itself to the address it
        remembers (UniSlicer's fixed port) - take that connection and tell it "disconnect". True when one came
        and was told; False when none came in ``wait`` seconds (its stale link points elsewhere: restart it
        while idle)."""
        try:
            s = _V2Session(self.p.host, self._hello(), min(self.timeout, wait), ask=False, setup=False)
        except NetworkError:
            return False
        try:
            s.command(64, wait=5)
            return True
        except NetworkError:
            return False
        finally:
            s.close()
            _V2_LOOKS.pop(self.p.host, None)

    def test(self) -> str:
        h = self._hello()
        return f"{h['name']} · FW {h['firmware']} · SDCP {h.get('protocol', '')}".strip(" ·")

    def status(self) -> dict:
        """From the printer's answer to M99999 only (printing / free, and the layer when it gives one), asked
        at most once a minute per printer: the dashboard looks every 10 s and must never load the printer."""
        now = time.time()
        last = _V2_LOOKS.get(self.p.host)
        if last is not None and now - last[0] < V2_STATUS_EVERY:
            if isinstance(last[1], Exception):
                raise last[1]
            return dict(last[1])
        try:
            h = self._hello()
            st = sdcp_state(h.get("status") or {})
            st["sdcp_links"] = h.get("sdcp_links")
            st["sdcp_links_max"] = h.get("sdcp_links_max")
        except NetworkError as e:
            _V2_LOOKS[self.p.host] = (now, e)
            raise
        _V2_LOOKS[self.p.host] = (now, st)
        return dict(st)

    def _allowed(self):
        if not (V2_JOBS_ENABLED or self.p.network_jobs):
            raise NetworkError("blocked: sending to and controlling this printer over the network is turned off "
                               "for safety (the lab's Phrozen XL froze mid-print on 2026-12-03) - use USB")

    def upload(self, path: str, name: str, progress=None, cancelled=None) -> None:
        self._allowed()
        import http.server
        import threading
        size = os.path.getsize(path)
        md5 = hashlib.md5()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                md5.update(block)
        name = _v2_name(name)
        # the file's own name at the end of the link, as the SDCP tools do (the printer may take the name from it)
        route = "/" + name

        fetched = {"asked": [], "sent": 0}      # what the printer did with the link (said when it fails)

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                fetched["asked"].append(("HEAD", self.path))
                self.send_response(200 if self.path == route else 404)
                self.send_header("Content-Length", str(size))
                self.end_headers()

            def do_GET(self):
                fetched["asked"].append(("GET", self.path))
                if self.path != route:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(path, "rb") as f:
                    for block in iter(lambda: f.read(1 << 16), b""):
                        self.wfile.write(block)
                        fetched["sent"] += len(block)

            def log_message(self, *a):
                pass

        httpd = http.server.ThreadingHTTPServer(("", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            def work(s):
                try:                       # this computer's own address as the printer reached it (its MQTT link)
                    me = s.link.conn.getsockname()[0]
                except (AttributeError, OSError, IndexError):
                    me = None
                port = httpd.server_address[1]
                forms = [("ipaddr", f"http://${{ipaddr}}:{port}{route}")]
                if me:
                    forms.append(("address", f"http://{me}:{port}{route}"))
                # the form that worked last time first (2026-12-06: the lab's XL took the file 38 s after the
                # send began - after the 30 s wait on the first form, the protocol's own "${ipaddr}" first now)
                forms.sort(key=lambda f: f[0] != _V2_URL_FORM.get(self.p.host, "ipaddr"))
                for i, (form, url) in enumerate(forms):
                    if self._fetch(s, url, name, size, md5.hexdigest(), fetched, route, progress, cancelled,
                                   last=i == len(forms) - 1):
                        _V2_URL_FORM[self.p.host] = form
                        UPLOAD_TIMING["url_form"] = form
                        return
            self._once(work)
        finally:
            httpd.shutdown()
            httpd.server_close()

    FETCH_WAIT = 30.0      # seconds for the printer to ask for the file before the other form of the link
    STALE_WINDOW = 5.0     # an earlier transfer's "failed" (no name, size 0) comes at once: not this file's

    def _fetch(self, s, url, name, size, md5, fetched, route, progress, cancelled, last=True) -> bool:
        """Command 256 with one form of the link; True when the file is on the printer, False when the printer
        never asked for it in FETCH_WAIT seconds and another form is left to try. A "failed" (3) from an earlier
        transfer - no file name, size 0 (2026-12-06: the XL reported that at once, before it ever asked) - is not
        this file's answer."""
        seq = s.seq
        try:
            s.command(256, {"Check": 0, "CleanCache": 1, "Compress": 0, "FileSize": size, "Filename": name,
                            "MD5": md5, "URL": url})
        except NetworkError as e:
            if str(e) == "printer refused: code 3":       # the lab's XL 4K Plus on 14.12 and 28.12: no room left
                raise NetworkError(V2_MEMORY_FULL) from e
            raise
        busy = False
        seen_mine = False
        t0 = time.time()
        while True:
            if cancelled and cancelled():
                raise NetworkError("cancelled")
            try:
                seq, st = s.next_status(seq, 10)
            except NetworkError:
                if not getattr(s, "alive", True):
                    raise
                st = None
            asked = fetched["asked"]
            if st is None:
                if not asked and not busy and time.time() - t0 > self.FETCH_WAIT and not last:
                    return False
                if time.time() - t0 > 120:
                    raise NetworkError("unreachable: no state from the printer during the transfer")
                continue
            fi = st.get("FileTransferInfo") or {}
            total = fi.get("FileTotalSize") or size
            mine = fi.get("Filename") == name or fi.get("FileTotalSize") == size
            if progress and mine and isinstance(fi.get("DownloadOffset"), int):
                progress(min(1.0, fi["DownloadOffset"] / max(total, 1)))
            cur = st.get("CurrentStatus")
            cur = cur[0] if isinstance(cur, list) and cur else cur
            busy = busy or cur not in (0, None)
            whole = isinstance(fi.get("DownloadOffset"), int) and fi["DownloadOffset"] >= total
            if cur == 0 and fi.get("Status") == 2 and (busy or whole):   # not an earlier file's "done"
                if progress:
                    progress(1.0)
                return True
            seen_mine = seen_mine or (mine and fi.get("Status") in (1, 2))
            # an earlier transfer's "failed" - no name, size 0 - in the first seconds, before this file showed:
            # not this file's, even when the printer already asked for the file (the order the two arrive in
            # is not fixed: on a busy computer the printer's request was counted first)
            stale = (fi.get("Status") == 3 and not fi.get("Filename") and not fi.get("FileTotalSize")
                     and not seen_mine and time.time() - t0 < self.STALE_WINDOW)
            failed = fi.get("Status") == 3 and not stale and (mine or busy or asked)
            waited = time.time() - t0 > self.FETCH_WAIT
            if not failed and not (waited and not asked and not busy):
                continue
            if not asked and not last:
                return False                  # never asked: the other form of the link
            how = (f"it asked {len(asked)}x ({asked[0][0]} {'ok' if asked[0][1] == route else 'wrong path'})"
                   f", {fetched['sent']} of {size} bytes sent" if asked else
                   "it never asked this computer for the file - a firewall, or the address")
            raise NetworkError(f"upload refused: the printer could not fetch the file ({how}; {url}; "
                               f"printer said {json.dumps(fi, ensure_ascii=False)[:160]})")

    def start(self, name: str) -> None:
        self._allowed()
        name = _v2_name(name)
        self._once(lambda s: s.command(128, {"Filename": name, "StartLayer": 0}))

    def control(self, action):
        self._allowed()
        self._once(lambda s: s.command({"pause": 129, "stop": 130, "resume": 131}[action]))


def _v2_name(name: str) -> str:
    """The file's name as an SDCP V1/V2 printer gets it: letters, digits, dot, dash and underscore only (it
    goes into the link the printer fetches, and onto its screen)."""
    import re
    base, ext = os.path.splitext(os.path.basename(name or "print"))
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "print"
    return base[:60] + re.sub(r"[^A-Za-z0-9.]+", "", ext).lower()


_UDP_HOSTS: set[str] = set()      # hosts found to speak the older UDP protocol (asked once per run)
_UDP_LOCAL: dict[str, int] = {}   # host -> local port its answers come to (3000 on some boards)
_MQTT_HOSTS: set[str] = set()     # hosts found to speak SDCP V1/V2 (no port 3030, MQTT back to UniSlicer)


def chitu_probe(host: str, timeout: float = 1.5) -> list[dict]:
    """A printer that did not answer M99999 to UniSlicer's own port: some ChiTu boards answer only to port
    3000, or only to M4000. Ask both ways; any "ok" answer means it speaks the UDP protocol."""
    for local in (SDCP_UDP_PORT, 0):
        for cmd in (b"M99999", b"M4000"):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("", local))
                s.settimeout(timeout)
                s.sendto(cmd, (host, SDCP_UDP_PORT))
                end = time.time() + timeout
                while time.time() < end:
                    raw, (addr, _p) = s.recvfrom(65536)
                    if addr != host or raw == cmd:
                        continue
                    if raw[:2] == b"ok":
                        info = _chitu_parse(raw, addr) or {"kind": "sdcp", "legacy": True, "name": host, "model":
                                                           "ChiTu (UDP)", "host": host, "mainboard_id": "",
                                                           "firmware": "", "resolution": "", "brand": ""}
                        info["host"] = host
                        _UDP_LOCAL[host] = local      # it answers to that port only: talk from it
                        return [info]
            except OSError:
                pass
            finally:
                s.close()
    return []


class _ChituUdp:
    """The older ChiTu boards (Phrozen Sonic XL 4K Plus, Mighty 4K, Mini 4K...): G-code lines over UDP port 3000,
    each answered "ok ..." or "Error..." from the printer to the sender's port. Upload: ``M28 <name>``, then the
    file in packets of data + offset (4 bytes, little endian) + XOR of both + 0x83, each answered "ok" (or
    "resend <offset>"), then ``M29``. Status ``M4000``: ``D:<byte>/<total>/<paused> ... T:<seconds>``."""

    def __init__(self, p: NetPrinter):
        self.p = p

    def _cmd(self, data, timeout: float = 3.0, tries: int = 3) -> str:
        if isinstance(data, str):
            data = data.encode("latin-1", "replace")
        for _ in range(tries):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(timeout)
            try:
                local = _UDP_LOCAL.get(self.p.host, 0)
                if local:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind(("", local))
                s.sendto(data, (self.p.host, SDCP_UDP_PORT))
                parts = []
                while True:
                    raw, _ = s.recvfrom(65536)
                    text = raw.decode("latin-1", "replace")
                    if text.startswith("Error"):
                        raise NetworkError("printer refused: " + text.strip())
                    parts.append(text)
                    if text.startswith(("ok", "resend")):
                        return "".join(parts).strip()
            except socket.timeout:
                continue
            finally:
                s.close()
        raise NetworkError("no answer from the printer (UDP 3000)")

    @staticmethod
    def packet(data: bytes, offset: int) -> bytes:
        off = struct.pack("<I", offset & 0xFFFFFFFF)
        check = 0
        for b in data + off:
            check ^= b
        return data + off + bytes([check, 0x83])

    def test(self) -> str:
        hits = [h for h in discover(1.5, [self.p.host]) if h.get("legacy")]
        if not hits:
            raise NetworkError("unreachable: no reply on UDP 3000 from " + self.p.host)
        h = hits[0]
        return f"{h['model'] or h['name']} · FW {h['firmware']} · UDP".strip(" ·")

    def upload(self, path: str, name: str, progress=None, cancelled=None) -> None:
        size = os.path.getsize(path)
        try:
            self._cmd("M22", timeout=1.5, tries=1)          # closes a file left open by an earlier upload
        except NetworkError:
            pass
        self._cmd(f"M28 {name}", timeout=5.0)
        done = False
        try:
            with open(path, "rb") as fh:
                offset = 0
                while offset < size:
                    if cancelled and cancelled():
                        raise NetworkError("cancelled")
                    fh.seek(offset)
                    block = fh.read(CHITU_BLOCK)
                    reply = self._cmd(self.packet(block, offset), timeout=2.0, tries=4)
                    m = re.match(r"resend\s+(\d+)", reply)
                    offset = int(m.group(1)) if m else offset + len(block)
                    if progress:
                        progress(min(1.0, offset / max(size, 1)))
            done = True
        finally:
            try:
                self._cmd("M29", timeout=5.0, tries=2 if done else 1)
            except NetworkError:
                if done:
                    raise

    def start(self, name: str) -> None:
        self._cmd(f"M6030 ':{name}'", timeout=5.0)

    def status(self) -> dict:
        r = self._cmd("M4000")
        d = re.search(r"D:(\d+)/(\d+)/(\d+)", r)
        t = re.search(r"T:(\d+)", r)
        cur, total, paused = (int(x) for x in d.groups()) if d else (0, 0, 0)
        secs = int(t.group(1)) if t else 0
        busy = secs > 0 or (0 < cur < total)
        state = ("paused" if paused == 1 else "printing") if busy else "idle"
        out = {"state": state, "file": "", "layer": None, "layers": None,
               "percent": round(100.0 * cur / total, 1) if busy and total else None}
        if busy:
            try:
                m = re.search(r"'([^']+)'", self._cmd("M4006", timeout=1.5, tries=1))
                out["file"] = m.group(1).lstrip(":/") if m else ""
            except NetworkError:
                pass
        return out

    def control(self, action):
        self._cmd({"pause": "M25", "resume": "M24", "stop": "M33 I5"}[action])


class _SdcpAuto:
    """An ``sdcp`` printer: the SDCP websocket on port 3030, or - when the printer refuses that port but answers
    on UDP 3000, as the older ChiTu boards (Phrozen XL 4K Plus) do - the UDP protocol."""

    def __init__(self, p: NetPrinter):
        self.p = p

    def _pick(self):
        if self.p.host in _UDP_HOSTS or self.p.link == "udp":
            _UDP_HOSTS.add(self.p.host)
            return _ChituUdp(self.p)
        if self.p.host in _MQTT_HOSTS or self.p.link == "v2":
            # known to be SDCP V1/V2 (the XL): never tried on the websocket (it keeps no port open; on
            # 2026-12-06 a missed UDP answer sent the XL's file to port 3030 and it failed with WinError 10060)
            _MQTT_HOSTS.add(self.p.host)
            return _SdcpMqtt(self.p)
        try:
            socket.create_connection((self.p.host, self.p.port or 3030), 2.0).close()
            return _Sdcp(self.p)
        except OSError as e:
            # refused (on Windows a refused port can also show as a time-out): does it answer on UDP 3000?
            # asked twice - one UDP answer can get lost on a busy network
            hits = (discover(1.5, [self.p.host]) or chitu_probe(self.p.host)
                    or discover(3.0, [self.p.host]))
            if hits and not hits[0].get("legacy"):
                _MQTT_HOSTS.add(self.p.host)       # answers SDCP but keeps no port open: V1/V2 over MQTT
                self._keep("v2", hits[0])
                return _SdcpMqtt(self.p)
            if hits and hits[0].get("legacy"):
                _UDP_HOSTS.add(self.p.host)
                self._keep("udp", hits[0])
                return _ChituUdp(self.p)
            if isinstance(e, ConnectionRefusedError):
                raise
            return _Sdcp(self.p)     # unreachable: let it report that its own way

    def _keep(self, link: str, hit: dict) -> None:
        changed = self.p.link != link
        self.p.link = link
        if hit.get("mainboard_id") and not self.p.mainboard_id:
            self.p.mainboard_id, changed = hit["mainboard_id"], True
        if changed:
            _remember(self.p)

    def test(self):
        return self._pick().test()

    def upload(self, path, name, progress=None, cancelled=None):
        return self._pick().upload(path, name, progress, cancelled)

    def start(self, name):
        return self._pick().start(name)

    def status(self):
        return self._pick().status()

    def control(self, action):
        return self._pick().control(action)


# ---------------------------------------------------------------- HTTP printers
class _OctoPrint:
    def __init__(self, p):
        self.p = p

    def test(self):
        _, raw = _open(self.p, "GET", "/api/version")
        j = _json(raw) or {}
        return j.get("text") or f"OctoPrint {j.get('server', '')}"

    def upload(self, path, name, progress=None, cancelled=None, start=False):
        body, ctype = _multipart({"select": "true" if start else "false", "print": "true" if start else "false"},
                                 "file", name, (path, 0, os.path.getsize(path)), progress, cancelled)
        _open(self.p, "POST", "/api/files/local", body, {"Content-Type": ctype}, timeout=120)

    def status(self):
        _, raw = _open(self.p, "GET", "/api/job")
        j = _json(raw) or {}
        prog = (j.get("progress") or {}).get("completion")
        return {"state": j.get("state", ""), "file": ((j.get("job") or {}).get("file") or {}).get("name", ""),
                "percent": prog}

    def control(self, action):
        body = {"pause": {"command": "pause", "action": "pause"}, "resume": {"command": "pause", "action": "resume"},
                "stop": {"command": "cancel"}}[action]
        _open(self.p, "POST", "/api/job", json.dumps(body).encode(), {"Content-Type": "application/json"})


class _Moonraker:
    def __init__(self, p):
        self.p = p

    def test(self):
        _, raw = _open(self.p, "GET", "/server/info")
        r = (_json(raw) or {}).get("result") or {}
        return f"Klipper: {r.get('klippy_state', '?')} · Moonraker {r.get('moonraker_version', '')}".strip(" ·")

    def upload(self, path, name, progress=None, cancelled=None, start=False):
        body, ctype = _multipart({"root": "gcodes", "print": "true" if start else "false"}, "file", name,
                                 (path, 0, os.path.getsize(path)), progress, cancelled)
        _open(self.p, "POST", "/server/files/upload", body, {"Content-Type": ctype}, timeout=120)

    def status(self):
        _, raw = _open(self.p, "GET", "/printer/objects/query?print_stats&display_status")
        s = ((_json(raw) or {}).get("result") or {}).get("status") or {}
        ps, ds = s.get("print_stats") or {}, s.get("display_status") or {}
        p = ds.get("progress")
        return {"state": ps.get("state", ""), "file": ps.get("filename", ""),
                "percent": None if p is None else round(p * 100, 1)}

    def control(self, action):
        _open(self.p, "POST", "/printer/print/" + {"pause": "pause", "resume": "resume", "stop": "cancel"}[action], b"")


class _PrusaLink:
    def __init__(self, p):
        self.p = p

    def test(self):
        _, raw = _open(self.p, "GET", "/api/version")
        j = _json(raw) or {}
        return j.get("text") or f"PrusaLink {j.get('server', '')}".strip()

    def upload(self, path, name, progress=None, cancelled=None, start=False):
        storage = (self.p.storage or "local").strip("/")
        body = _Body([(path, 0, os.path.getsize(path))], progress, cancelled)
        _open(self.p, "PUT", f"/api/v1/files/{storage}/{urllib.parse.quote(name)}", body,
              {"Content-Type": "application/octet-stream", "Overwrite": "?1",
               "Print-After-Upload": "?1" if start else "?0"}, timeout=180)

    def status(self):
        _, raw = _open(self.p, "GET", "/api/v1/status")
        j = _json(raw) or {}
        job = j.get("job") or {}
        return {"state": (j.get("printer") or {}).get("state", ""), "file": "", "percent": job.get("progress")}

    def control(self, action):
        _, raw = _open(self.p, "GET", "/api/v1/status")
        job = (_json(raw) or {}).get("job") or {}
        if "id" not in job:
            raise NetworkError("not printing")
        if action == "stop":
            _open(self.p, "DELETE", f"/api/v1/job/{job['id']}")
        else:
            _open(self.p, "PUT", f"/api/v1/job/{job['id']}/{action}", b"")


class _Asiga:
    """An Asiga printer's build queue (port 42512), as Composer 2.1.7 uses it: HEAD / to see it is there,
    POST /upload with the build ZIP; the printer answers 'Received "<name>" as "<name>" (<bytes> bytes)'."""
    def __init__(self, p):
        self.p = p

    def test(self):
        _open(self.p, "HEAD", "/", timeout=6)
        return f"Asiga {'curing unit' if self.p.kind == 'asiga_cure' else 'build queue'} ({self.p.host})"

    def upload(self, path, name, progress=None, cancelled=None, start=False):
        if not name.lower().endswith(".zip"):
            name += ".zip"
        body, ctype = _multipart({}, "file", name, (path, 0, os.path.getsize(path)), progress, cancelled)
        _, raw = _open(self.p, "POST", "/upload", body, {"Content-Type": ctype}, timeout=300)
        text = raw.decode("utf-8", "replace")
        if "Received" not in text:
            raise NetworkError("the printer did not take the build: " + (text.strip()[:200] or "no answer"))

    def status(self):
        if self.p.kind == "asiga":
            from . import asiga_opcua     # the live state, as Composer reads it (OPC UA, port 4840)
            try:
                return asiga_opcua.to_status(asiga_opcua.read_status(self.p.host))
            except (OSError, asiga_opcua.OpcUaError):
                pass
        return {"state": "queue", "file": "", "percent": None}

    def control(self, action):
        raise NetworkError("not supported: an Asiga print is started, paused and stopped on the printer")


class _Stratasys:
    """A Stratasys PolyJet printer: its state and materials are read, nothing is ever sent to it."""
    def __init__(self, p):
        self.p = p

    def status(self):
        from . import stratasys
        try:
            return stratasys.status(self.p.host.strip(), self.p.port)
        except OSError as e:
            raise NetworkError(f"unreachable: {e}") from e
        except ValueError as e:
            raise NetworkError(str(e)) from e

    def test(self):
        st = self.status()
        return " · ".join([st["state"]] + [f"{m['name']} {m['grams']:.0f} g" for m in st["materials"]])

    def upload(self, path, name, progress=None, cancelled=None, start=False):
        raise NetworkError("not supported: a Stratasys printer prints only from GrabCAD Print")

    def control(self, action):
        raise NetworkError("not supported: a Stratasys print is paused and stopped on the printer")


class _Folder:
    def __init__(self, p):
        self.p = p

    def test(self):
        d = self.p.host
        if not d or not os.path.isdir(d):
            raise NetworkError("folder not found: " + (d or "-"))
        if not os.access(d, os.W_OK):
            raise NetworkError("auth")
        free = shutil.disk_usage(d).free / 1e9
        return f"{d} · {free:.1f} GB free"

    def upload(self, path, name, progress=None, cancelled=None, start=False):
        self.test()
        dest = os.path.join(self.p.host, name)
        stem, ext = os.path.splitext(name)
        k = 2
        while os.path.exists(dest):           # never over a print file already there (another case's)
            dest = os.path.join(self.p.host, f"{stem} ({k}){ext}")
            k += 1
        size = max(1, os.path.getsize(path))
        done = 0
        part = dest + ".part"
        try:
            with open(path, "rb") as src, open(part, "wb") as out:
                for block in iter(lambda: src.read(1 << 20), b""):
                    if cancelled and cancelled():
                        raise InterruptedError()
                    out.write(block)
                    done += len(block)
                    if progress:
                        progress(done / size)
            os.replace(part, dest)
        except BaseException:
            # cancelled, the drive full, the share or the stick gone: no half-written file left behind
            try:
                os.remove(part)
            except OSError:
                pass
            raise

    def status(self):
        return {"state": "folder", "file": "", "percent": None}

    def control(self, action):
        raise NetworkError("not supported: a folder connection cannot pause or stop a print")


def client(p: NetPrinter):
    return {"sdcp": _SdcpAuto, "creality": _Creality, "octoprint": _OctoPrint, "moonraker": _Moonraker,
            "prusalink": _PrusaLink, "asiga": _Asiga, "asiga_cure": _Asiga, "stratasys": _Stratasys,
            "folder": _Folder}[p.kind](p)


def test_connection(p: NetPrinter) -> str:
    return _relocating(p, lambda: client(p).test())


def send(p: NetPrinter, path: str, name: str | None = None, start: bool = False,
         progress: Progress | None = None, cancelled=None, time_s: float | None = None) -> str:
    """Upload ``path`` to the printer (and start printing if asked). Returns the name used on the printer.
    Every send is timed and kept in ~/.unislicer/network_sends.jsonl (size, seconds, MB/s, the link used) -
    to see where a slow send loses its time; the last one is in LAST_SEND."""
    name = name or os.path.basename(path)
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    t0 = time.time()
    rec = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "printer": p.name, "kind": p.kind, "host": p.host,
           "file": name, "size_mb": round(size / 1e6, 2)}
    t_up = None
    UPLOAD_TIMING.clear()
    try:
        c = client(p)
        if p.kind == "sdcp":
            # not reached at its address (the router gave it another one): found again, the upload starts over
            _relocating(p, lambda: client(p).upload(path, name, progress, cancelled))
            t_up = time.time()
            if start:
                client(p).start(name)
        else:
            c.upload(path, name, progress, cancelled, start=start)
            t_up = time.time()
        if p.kind == "asiga":
            CURE_RESULTS[:] = send_to_cure_units(path, name)
        rec["ok"] = True
        if start and time_s and time_s > 0:
            note_started(p, name, float(time_s))
        return name
    except BaseException as e:
        rec["ok"], rec["error"] = False, (str(e) or type(e).__name__)[:500]
        if (isinstance(e, NetworkError) and str(e).startswith(("unreachable", "no answer")) and p.host
                and p.host not in str(e)):
            raise NetworkError(f"{e} [{p.name} {p.host}]") from e     # which printer did not answer
        raise
    finally:
        end = time.time()
        up = (t_up or end) - t0
        rec.update(link=_link_name(p), upload_s=round(up, 1), total_s=round(end - t0, 1),
                   mb_per_s=round(size / 1e6 / up, 2) if up > 0 and t_up else None)
        if UPLOAD_TIMING.get("url_form"):     # SDCP V2 (the XL): which form of the file link it fetched
            rec["url_form"] = UPLOAD_TIMING["url_form"]
        if UPLOAD_TIMING.get("parts"):        # SDCP V3 (LS+ / CS+): where the time of the 1 MB parts went
            rec.update(parts=UPLOAD_TIMING.get("parts"), sending_s=round(UPLOAD_TIMING.get("sending_s", 0), 1),
                       waiting_s=round(UPLOAD_TIMING.get("waiting_s", 0), 1))
        LAST_SEND.clear()
        LAST_SEND.update(rec)
        _log_send(rec)


LAST_SEND: dict = {}


# ---------------------------------------------------------------- prints UniSlicer started
# The XL's status answer (SDCP V2 over UDP) says only "printing": no file, layer or time. The time left
# shown for it comes from UniSlicer's own estimate of the print it sent and started there.
_STARTED: dict | None = None


def _started_file() -> str:
    return os.path.join(os.path.expanduser("~"), ".unislicer", "started_prints.json")


def started_prints() -> dict:
    """{printer id: {"file", "at", "time_s"}} - the last print UniSlicer started on each printer."""
    global _STARTED
    if _STARTED is None:
        try:
            with open(_started_file(), encoding="utf-8") as f:
                d = json.load(f)
            _STARTED = {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}
        except (OSError, ValueError):
            _STARTED = {}
    return _STARTED


def _save_started() -> None:
    try:
        os.makedirs(os.path.dirname(_started_file()), exist_ok=True)
        with open(_started_file(), "w", encoding="utf-8") as f:
            json.dump(started_prints(), f, ensure_ascii=False, indent=1)
    except (OSError, TypeError, ValueError):
        pass


SEND_HOOKS: list = []           # called (printer, file, time_s, at) after a print is started - the shared record


def note_started(p: NetPrinter, file: str, time_s: float, at: float | None = None) -> None:
    at = time.time() if at is None else at
    started_prints()[p.id] = {"file": file, "at": at, "time_s": time_s}
    _save_started()
    for hook in list(SEND_HOOKS):
        try:
            hook(p, file, time_s, at)
        except Exception:
            pass


def forget_started(printer_id: str) -> None:
    if started_prints().pop(printer_id, None) is not None:
        _save_started()


def _link_name(p: NetPrinter) -> str:
    """Which way a send went: the printer's protocol (the XL: SDCP V2 over MQTT, the printer fetching the file)."""
    if p.kind != "sdcp":
        return p.kind
    if p.host in _MQTT_HOSTS:
        return "sdcp-v2 (mqtt, printer fetches over http)"
    if p.host in _UDP_HOSTS:
        return "chitu udp"
    return "sdcp-v3 (http, 1 MB parts)"


def _log_send(rec: dict, keep: int = 500) -> None:
    try:
        d = os.path.join(os.path.expanduser("~"), ".unislicer")
        os.makedirs(d, exist_ok=True)
        f = os.path.join(d, "network_sends.jsonl")
        lines = []
        if os.path.exists(f):
            with open(f, encoding="utf-8") as fh:
                lines = fh.read().splitlines()[-(keep - 1):]
        lines.append(json.dumps(rec, ensure_ascii=False))
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except (OSError, ValueError):
        pass


CURE_RESULTS: list = []      # (curing unit, error or "") for the last build sent to an Asiga printer


def send_to_cure_units(path: str, name: str, folder: str | None = None) -> list:
    """The build's copy without layer pictures to every Asiga curing unit set up (as Composer does). A unit
    that does not answer does not undo the print sent: returns [(unit name, error text or "")]."""
    units = [u for u in load_printers(folder) if u.kind == "asiga_cure"]
    if not units:
        return []
    import tempfile
    from . import asiga_build
    out = []
    with tempfile.TemporaryDirectory(prefix="unislicer_cure_") as d:
        copy = asiga_build.cure_copy(path, os.path.join(d, name if name.lower().endswith(".zip") else name + ".zip"))
        for u in units:
            try:
                client(u).upload(copy, os.path.basename(copy))
                out.append((u.name, ""))
            except (NetworkError, OSError) as e:
                out.append((u.name, str(e) or e.__class__.__name__))
    return out


def _remember(p: NetPrinter, folder: str | None = None) -> None:
    """Save a printer's address and board id into the saved list (by its id) - nothing else changes."""
    try:
        items = load_printers(folder)
        for x in items:
            if x.id == p.id and (x.host, x.mainboard_id, x.link) != (p.host, p.mainboard_id, p.link):
                x.host, x.mainboard_id, x.link = p.host, p.mainboard_id, p.link
                save_printers(items, folder)
                return
    except OSError:
        pass


def relocate(p: NetPrinter, timeout: float = 2.0, folder: str | None = None) -> bool:
    """A Phrozen / SDCP printer whose address changed (the router gave it another one - the lab's XL 4K Plus
    answered "connection refused" at its old address, another device had it): ask the network who is out
    there and find it again by its board id (or, without one, by a name only it has). Its new address is
    saved. True when it was found somewhere else."""
    if p.kind != "sdcp":
        return False
    try:
        hits = discover(timeout)
    except OSError:
        return False
    match = [h for h in hits if p.mainboard_id and h.get("mainboard_id") == p.mainboard_id]
    if not match and not p.mainboard_id:
        named = [h for h in hits if (h.get("name") or "").strip().lower() == (p.name or "").strip().lower()]
        match = named if len(named) == 1 else []
    if not match or match[0]["host"] == p.host:
        return False
    p.host = match[0]["host"]
    p.mainboard_id = match[0].get("mainboard_id") or p.mainboard_id
    _remember(p, folder)
    return True


def _relocating(p: NetPrinter, fn):
    """Run ``fn`` against the printer; if it cannot be reached at its address, look for it once on the network
    and try again at the new address."""
    try:
        return fn()
    except (OSError, NetworkError):
        if relocate(p):
            return fn()
        raise


def printer_status(p: NetPrinter) -> dict:
    return _relocating(p, lambda: client(p).status())


CONTROL_ACTIONS = ("pause", "resume", "stop")


AUTO_CLEAN: dict = {}           # host -> (time of the last try, True / False / None while it runs)
AUTO_CLEAN_EVERY = 300.0


def maybe_clean_links(p: NetPrinter, links, now: float | None = None) -> bool:
    """The dashboard saw this XL keep network links (its own count above 0): clear them by itself, in the
    background - only by waiting for the printer's OWN reconnection to UniSlicer's fixed port and telling it
    "disconnect"; it is never asked to connect. At most once every 5 minutes per printer. True when started."""
    if p.kind != "sdcp" or not isinstance(links, int) or links <= 0:
        return False
    now = time.time() if now is None else now
    last = AUTO_CLEAN.get(p.host)
    if last is not None and (last[1] is None or now - last[0] < AUTO_CLEAN_EVERY):
        return False
    import threading
    AUTO_CLEAN[p.host] = (now, None)

    def run():
        try:
            ok = clean_links(p)
        except Exception:
            ok = False
        AUTO_CLEAN[p.host] = (time.time(), ok)
    threading.Thread(target=run, name=f"sdcp-clean-{p.host}", daemon=True).start()
    return True


# ---------------------------------------------------------------- printer cameras (stage 1: the CS+, SDCP V3)
CAMERA_MAX_S = 300          # a camera view stops by itself after 5 minutes


def has_camera_link(p: NetPrinter) -> bool:
    """Only the websocket (SDCP V3) Phrozen printers - the lab's CS+. Never the XL (SDCP V1/V2 over MQTT):
    no new link of any kind is opened to it (it froze on 2026-12-03 while a link stayed open)."""
    return (p.kind == "sdcp" and p.link not in ("v2", "udp") and p.host not in _MQTT_HOSTS
            and p.host not in _UDP_HOSTS)


def camera_url(p: NetPrinter) -> str:
    """Turn the printer's video on (SDCP V3 command 386) and give its address (MJPEG over HTTP or RTSP).
    The printer's own answer is kept in ~/.unislicer/sdcp_camera_<ip>.json."""
    if not has_camera_link(p):
        raise NetworkError("no camera link for this printer")
    d = _Sdcp(p)._request(386, {"Enable": 1})
    _keep_raw(f"sdcp_camera_{p.host}.json", d)
    ack = d.get("Ack", 0)
    if ack:
        raise NetworkError({1: "camera busy: too many viewers", 2: "no camera"}.get(ack, f"camera refused: code {ack}"))
    url = str(d.get("VideoUrl") or "").strip()
    if not url:
        raise NetworkError("the printer gave no video address")
    return url if "://" in url else "http://" + url


def camera_off(p: NetPrinter) -> None:
    """Video off again (the printer serves only a few viewers at once)."""
    if has_camera_link(p):
        try:
            _Sdcp(p)._request(386, {"Enable": 0}, timeout=4.0)
        except (NetworkError, OSError):
            pass


def mjpeg_frames(url: str, stop=lambda: False, timeout: float = 8.0, max_s: float = CAMERA_MAX_S):
    """The JPEG pictures of an MJPEG-over-HTTP stream, one by one, until ``stop()`` or ``max_s`` seconds.
    Read on one short HTTP link, closed at the end."""
    from urllib.parse import urlsplit
    u = urlsplit(url)
    if u.scheme != "http":
        raise NetworkError("not an MJPEG address: " + url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.request("GET", (u.path or "/") + (("?" + u.query) if u.query else ""))
        r = conn.getresponse()
        if r.status != 200:
            raise NetworkError(f"camera answered HTTP {r.status}")
        buf, end = b"", time.time() + max_s
        while not stop() and time.time() < end:
            chunk = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                a = buf.find(b"\xff\xd8")
                b = buf.find(b"\xff\xd9", a + 2) if a >= 0 else -1
                if a < 0 or b < 0:
                    break
                yield buf[a:b + 2]
                buf = buf[b + 2:]
            if len(buf) > 4_000_000:        # no picture in 4 MB: not an MJPEG stream
                raise NetworkError("no pictures in the camera stream")
    except (OSError, http.client.HTTPException) as e:
        raise NetworkError(f"camera: {e}") from e
    finally:
        conn.close()


def can_decode_video() -> bool:
    """PyAV (FFmpeg) is in this build: RTSP video can be shown in UniSlicer itself."""
    try:
        import av  # noqa: F401
        return True
    except Exception:
        return False


def video_frames(url: str, stop=lambda: False, max_s: float = CAMERA_MAX_S, fps: float = 8.0):
    """JPEG pictures from an RTSP (or any FFmpeg) video address, at most ``fps`` a second, until ``stop()`` or
    ``max_s`` seconds. The lab's CS+ sends rtsp://<ip>:554/video (its own answer, 2026-12-08). RTSP over TCP
    first, then UDP."""
    import io
    import av
    rtsp = url.lower().startswith("rtsp://")
    tries = [{"rtsp_transport": "tcp"}, {"rtsp_transport": "udp"}] if rtsp else [{}]
    last_err = None
    for opts in tries:
        try:
            c = av.open(url, options=opts, timeout=(8.0, 8.0))
        except Exception as e:               # av.error.* : not reached this way
            last_err = e
            continue
        try:
            st = c.streams.video[0]
            st.thread_type = "AUTO"
            end, shown = time.monotonic() + max_s, None
            for frame in c.decode(st):
                if stop() or time.monotonic() > end:
                    return
                now = time.perf_counter()            # fine-grained (Windows' time.time moves in ~15 ms steps)
                if fps and shown is not None and now - shown < 1.0 / fps:
                    continue
                shown = now
                buf = io.BytesIO()
                frame.to_image().save(buf, "JPEG", quality=80)
                yield buf.getvalue()
            return
        finally:
            c.close()
    raise NetworkError(f"camera video: {last_err}")


def clean_links(p: NetPrinter) -> bool:
    """Phrozen XL (SDCP V2): clear the network links the printer still keeps to this computer (see
    _SdcpMqtt.clean). Asked by the user from the dashboard, never by itself."""
    return _SdcpMqtt(p).clean()


def control(p: NetPrinter, action: str) -> None:
    """Pause, resume or stop the print running on a network printer."""
    if action not in CONTROL_ACTIONS:
        raise NetworkError("unknown action: " + action)
    _relocating(p, lambda: client(p).control(action))


def can_control(kind: str) -> bool:
    return kind not in ("folder", "asiga", "asiga_cure", "stratasys")


def can_print(kind: str) -> bool:
    """A print can be sent there: not to a curing unit, and not to a printer that is only looked at."""
    return kind not in ("asiga_cure", "stratasys")


def can_start(kind: str) -> bool:
    return kind not in ("folder", "asiga", "asiga_cure", "stratasys")   # an Asiga build waits in the printer's queue


def web_page(p) -> str:
    """The printer's own web page, as Composer's "Access printer via web" opens it (an Asiga: port 80, its
    build queue); "" for a printer without one."""
    host = (getattr(p, "host", "") or "").strip()
    if getattr(p, "kind", "") != "asiga" or not host:
        return ""
    return f"http://{host}"


def explain(err: Exception, lang: str = "he") -> str:
    """A NetworkError in plain words, with what to check."""
    msg = str(err)
    he = lang == "he"
    if msg == "auth":
        return ("הגישה נדחתה: בדוק את מפתח ה-API או שם המשתמש והסיסמה (במסך ההגדרות של המדפסת)." if he else
                "Access denied: check the API key or user name and password (in the printer's settings screen).")
    if msg.startswith("unreachable") or msg.startswith("no answer"):
        return ("המדפסת לא עונה. בדוק שהיא דולקת ומחוברת לאותה רשת (Wi-Fi/כבל) כמו המחשב, שכתובת ה-IP נכונה "
                "(מופיעה במסך הרשת של המדפסת), ושחומת האש לא חוסמת את UniSlicer." if he else
                "The printer does not answer. Check it is on and on the same network (Wi-Fi/cable) as this "
                "computer, that the IP address is right (shown on the printer's network screen), and that the "
                "firewall does not block UniSlicer.") + f"\n({msg})"
    if msg.startswith("blocked:"):
        return ("השליחה והשליטה ברשת במדפסת הזאת כבויות כרגע לבטיחות: ב-3.12 מדפסות ה-XL קפאו באמצע הדפסה. "
                "שלח את הקובץ ב-USB." if he else
                "Sending to and controlling this printer over the network is turned off for safety: on 3.12 the "
                "XL printers froze mid-print. Send the file on USB.")
    if msg == V2_MEMORY_FULL:
        return "printer refused: code 3\n\n" + (
            "זיכרון המדפסת מלא. יש למחוק קבצים ישנים במסך של המדפסת ולשלוח שוב." if he else
            "The printer's memory is full. Delete old files on the printer's own screen and send again.")
    if msg.startswith("folder not found"):
        return ("התיקייה לא נמצאה. בדוק שהכונן המשותף או ה-USB מחוברים." if he else
                "Folder not found. Check that the shared drive or USB stick is connected.") + f"\n({msg})"
    return msg
