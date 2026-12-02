"""An Asiga printer's live state, read as Composer reads it: OPC UA on port 4840 (an open62541 server, no
security, anonymous login), the variables ``Printer.State``, ``Printer.CurrentBuildName``, ``Printer.CurrentLayer``,
``Printer.LayerCount``, ``Printer.Elapsed``, ``Printer.Remaining``, ``Printer.PausedByUser`` and
``Printer.SerialNumber`` (string node ids in namespace 1) - as seen in a capture of Composer talking to the lab's
Asiga Ultra.

Only the small part of OPC UA binary that this needs, with the standard library: Hello, OpenSecureChannel
(policy None), CreateSession, ActivateSession (anonymous), one Read of all the variables, CloseSession,
CloseSecureChannel."""
from __future__ import annotations

import socket
import struct
import time

PORT = 4840
NODES = ("Printer.State", "Printer.CurrentBuildName", "Printer.CurrentLayer", "Printer.LayerCount",
         "Printer.Elapsed", "Printer.Remaining", "Printer.PausedByUser", "Printer.SerialNumber")
POLICY_NONE = "http://opcfoundation.org/UA/SecurityPolicy#None"
ANONYMOUS_POLICY = "open62541-anonymous-policy"

# binary encoding ids of the services used
OPEN_REQ, CREATE_REQ, ACTIVATE_REQ, CLOSE_SESSION_REQ, READ_REQ, CLOSE_CHANNEL_REQ = 446, 461, 467, 473, 631, 452
ANONYMOUS_TOKEN = 321


class OpcUaError(Exception):
    pass


# ---------------------------------------------------------------- encoding
def _u32(v):
    return struct.pack("<I", v)


def _i32(v):
    return struct.pack("<i", v)


def _str(s):
    if s is None:
        return _i32(-1)
    b = s.encode("utf-8")
    return _i32(len(b)) + b


def _node4(i):
    return bytes([1, 0]) + struct.pack("<H", i)


def _now():
    return int((time.time() + 11644473600) * 10_000_000)


def _req_header(token: bytes, handle: int) -> bytes:
    return token + struct.pack("<q", _now()) + _u32(handle) + _u32(0) + _str(None) + _u32(10000) + b"\x00\x00\x00"


class _Reader:
    def __init__(self, b: bytes, pos: int = 0):
        self.b, self.pos = b, pos

    def take(self, n):
        if self.pos + n > len(self.b):
            raise OpcUaError("short answer")
        out = self.b[self.pos:self.pos + n]
        self.pos += n
        return out

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return struct.unpack("<H", self.take(2))[0]

    def u32(self):
        return struct.unpack("<I", self.take(4))[0]

    def i32(self):
        return struct.unpack("<i", self.take(4))[0]

    def string(self):
        n = self.i32()
        return None if n < 0 else self.take(n).decode("utf-8", "replace")

    def node_raw(self) -> bytes:
        start = self.pos
        enc = self.u8() & 0x3F
        if enc == 0:
            self.take(1)
        elif enc == 1:
            self.take(3)
        elif enc == 2:
            self.take(6)
        elif enc in (3, 5):
            self.take(2)
            self.string()
        elif enc == 4:
            self.take(18)
        else:
            raise OpcUaError(f"node id encoding {enc}")
        return self.b[start:self.pos]

    def node_id(self) -> int:
        raw = self.node_raw()
        return raw[1] if raw[0] == 0 else struct.unpack("<H", raw[2:4])[0] if raw[0] == 1 else -1

    def diagnostic(self):
        mask = self.u8()
        for bit, n in ((1, 4), (2, 4), (4, 4), (8, 4)):
            if mask & bit:
                self.take(n)
        if mask & 0x10:
            self.string()
        if mask & 0x20:
            self.u32()
        if mask & 0x40:
            self.diagnostic()

    def ext_object(self):
        self.node_raw()
        if self.u8() & 1:
            self.take(self.i32())

    def response_header(self):
        self.take(8)                      # timestamp
        self.u32()                        # request handle
        result = self.u32()
        self.diagnostic()
        n = self.i32()
        for _ in range(max(n, 0)):
            self.string()
        self.ext_object()
        if result & 0x80000000:
            raise OpcUaError(f"the printer answered status 0x{result:08X}")

    def variant(self):
        t = self.u8()
        if t & 0x80:                      # arrays are not used by these variables: skip them
            raise OpcUaError("array value")
        t &= 0x3F
        fmt = {1: "<?", 2: "<b", 3: "<B", 4: "<h", 5: "<H", 6: "<i", 7: "<I", 8: "<q", 9: "<Q", 10: "<f",
               11: "<d", 13: "<q"}
        if t == 0:
            return None
        if t in fmt:
            return struct.unpack(fmt[t], self.take(struct.calcsize(fmt[t])))[0]
        if t == 12:
            return self.string()
        if t == 21:                       # LocalizedText
            mask = self.u8()
            loc = self.string() if mask & 1 else None
            return self.string() if mask & 2 else loc
        raise OpcUaError(f"value type {t}")

    def data_value(self):
        mask = self.u8()
        value = self.variant() if mask & 1 else None
        if mask & 2:
            self.u32()
        if mask & 4:
            self.take(8)
        if mask & 0x10:
            self.take(2)
        if mask & 8:
            self.take(8)
        if mask & 0x20:
            self.take(2)
        return value


# ---------------------------------------------------------------- the conversation
class Client:
    def __init__(self, host: str, port: int = PORT, timeout: float = 4.0):
        self.host, self.port, self.timeout = host, port, timeout
        self.url = f"opc.tcp://{host}:{port}/"
        self.sock = None
        self.channel = self.token_id = 0
        self.seq = self.req = 0
        self.auth = b"\x00\x00"

    def _recv(self) -> tuple[bytes, bytes]:
        head = b""
        while len(head) < 8:
            chunk = self.sock.recv(8 - len(head))
            if not chunk:
                raise OpcUaError("the printer closed the connection")
            head += chunk
        kind, size = head[:4], struct.unpack("<I", head[4:8])[0]
        body = b""
        while len(body) < size - 8:
            chunk = self.sock.recv(size - 8 - len(body))
            if not chunk:
                raise OpcUaError("the printer closed the connection")
            body += chunk
        if kind[:3] == b"ERR":
            r = _Reader(body)
            code = r.u32()
            raise OpcUaError(f"the printer refused: 0x{code:08X} {r.string() or ''}".strip())
        return kind, body

    def _send(self, kind: bytes, payload: bytes):
        self.sock.sendall(kind + _u32(len(payload) + 8) + payload)

    def _next(self):
        self.seq += 1
        self.req += 1
        return _u32(self.seq) + _u32(self.req)

    def _service(self, type_id: int, body: bytes) -> _Reader:
        self._send(b"MSGF", _u32(self.channel) + _u32(self.token_id) + self._next() + _node4(type_id)
                   + _req_header(self.auth, self.req) + body)
        while True:
            kind, data = self._recv()
            if kind[:3] == b"MSG":
                r = _Reader(data, 16)           # channel, token, sequence, request id
                r.node_id()
                r.response_header()
                return r

    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock.settimeout(self.timeout)
        self._send(b"HELF", _u32(0) + _u32(65536) + _u32(65536) + _u32(0) + _u32(0) + _str(self.url))
        kind, _ = self._recv()
        if kind[:3] != b"ACK":
            raise OpcUaError("not an OPC UA server")
        body = (_u32(0) + _str(POLICY_NONE) + _i32(-1) + _i32(-1) + self._next() + _node4(OPEN_REQ)
                + _req_header(b"\x00\x00", self.req) + _u32(0) + _u32(0) + _u32(1) + _i32(0) + _u32(600000))
        self._send(b"OPNF", body)
        kind, data = self._recv()
        if kind[:3] != b"OPN":
            raise OpcUaError("no secure channel")
        r = _Reader(data)
        r.u32()                                  # channel id (again below)
        r.string()
        n = r.i32()
        r.take(max(n, 0))
        n = r.i32()
        r.take(max(n, 0))
        r.take(8)                                # sequence number, request id
        r.node_id()
        r.response_header()
        r.u32()                                  # server protocol version
        self.channel, self.token_id = r.u32(), r.u32()
        # session
        app = (_str("urn:unislicer:client") + _str(None) + b"\x02" + _str("UniSlicer") + _u32(1)
               + _str(None) + _str(None) + _i32(-1))
        r = self._service(CREATE_REQ, app + _str(None) + _str(self.url) + _str("UniSlicer") + _i32(-1) + _i32(-1)
                          + struct.pack("<d", 120000.0) + _u32(0))
        r.node_raw()                             # session id
        self.auth = r.node_raw()                 # authentication token for every request after this one
        token = _str(ANONYMOUS_POLICY)
        ext = _node4(ANONYMOUS_TOKEN) + b"\x01" + _i32(len(token)) + token
        self._service(ACTIVATE_REQ, _str(None) + _i32(-1) + _i32(-1) + _i32(-1) + ext + _str(None) + _i32(-1))

    def read(self, names=NODES) -> dict:
        items = b"".join(b"\x03" + struct.pack("<H", 1) + _str(n) + _u32(13) + _str(None) + struct.pack("<H", 0)
                         + _str(None) for n in names)
        r = self._service(READ_REQ, struct.pack("<d", 0.0) + _u32(0) + _i32(len(names)) + items)
        n = r.i32()
        return {name: r.data_value() for name, _ in zip(names, range(max(n, 0)))}

    def close(self):
        if self.sock is None:
            return
        try:
            self._service(CLOSE_SESSION_REQ, b"\x01")
            self._send(b"CLOF", _u32(self.channel) + _u32(self.token_id) + self._next() + _node4(CLOSE_CHANNEL_REQ)
                       + _req_header(b"\x00\x00", self.req))
        except (OSError, OpcUaError):
            pass
        finally:
            self.sock.close()
            self.sock = None


def read_status(host: str, port: int = PORT, timeout: float = 4.0) -> dict:
    """All the printer's variables, by name (``Printer.`` dropped): {"State": "Idle", "CurrentLayer": 0, ...}."""
    c = Client(host, port, timeout)
    try:
        c.connect()
        return {k.split(".", 1)[1]: v for k, v in c.read().items()}
    finally:
        c.close()


def to_status(v: dict) -> dict:
    """The dashboard's view of those variables."""
    state = str(v.get("State") or "").strip()
    paused = bool(v.get("PausedByUser"))
    layers = v.get("LayerCount") if isinstance(v.get("LayerCount"), int) and v.get("LayerCount") > 0 else None
    layer = v.get("CurrentLayer") if isinstance(v.get("CurrentLayer"), int) and layers else None
    s = state.lower()
    if paused and s not in ("idle", ""):
        s = "paused"
    out = {"state": s or "idle", "file": str(v.get("CurrentBuildName") or "") if layers else "",
           "layer": layer, "layers": layers, "percent": None}
    rem = v.get("Remaining")
    if layers and isinstance(rem, (int, float)) and rem > 0:
        out["remaining_s"] = float(rem)
    return out


EXTRA_NAMES = ("Printer.Model", "Printer.ModelName", "Printer.Name", "Printer.PrinterName", "Printer.Type",
               "Printer.PrinterType", "Printer.MachineName", "Printer.Hostname")


def identify(host: str, port: int = PORT, timeout: float = 2.0) -> dict | None:
    """An Asiga printer on ``host``: its variables (serial number, state) and, where the printer has one, a model
    name (the names tried are guesses - Composer's capture showed only the eight in NODES); None when no
    Asiga printer answers there."""
    c = Client(host, port, timeout)
    try:
        c.connect()
        v = {k.split(".", 1)[1]: x for k, x in c.read().items()}
        if not v.get("SerialNumber") and not v.get("State"):
            return None
        try:
            extra = c.read(EXTRA_NAMES)
            v["Model"] = next((str(x) for x in extra.values() if isinstance(x, str) and x.strip()), "")
        except (OSError, OpcUaError):
            v["Model"] = ""
        return v
    except (OSError, OpcUaError):
        return None
    finally:
        c.close()
