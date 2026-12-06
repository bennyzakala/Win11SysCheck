"""UniSlicer Go -> your own dashboard: the lab's printer cards, live, for a server you run.

READ ONLY. It reads what UniSlicer already publishes for UniSlicer Go (agents/<computer>/printers and
agents/<computer>/info) - names, state, file, layer, percent, time left, resin, error. Nothing here can reach a
printer or send it anything.

It signs in to the lab's Firebase as a dedicated *dashboard account* (email + password, made once in the
Firebase console - see README.md). The database rules let that account read only the printers and the
"UniSlicer is running" heartbeat of the computers of the owner who linked it - never pairing codes, commands,
owner e-mails or learning data. No admin key is needed.

Then it keeps one streaming connection per lab computer open to Firebase (server-sent events), so a change
UniSlicer publishes (at most every 30 s) arrives within a second, and serves it on this server:

    GET /printers   -> JSON: {"updated": ms, "computers": {<id>: {"info": {...}, "printers": {...}}}}
    GET /events     -> server-sent events: one "printers" event (the same JSON) on every change
    GET /health     -> "ok" while the Firebase streams are up

Settings (environment variables - keep the password out of any file in the repository):
    DASH_EMAIL, DASH_PASSWORD   the dashboard account
    DASH_API_KEY                the Firebase web API key (public: it is in remote_web/config.js)
    DASH_DB_URL                 the database URL (also in config.js)
    DASH_LISTEN                 host:port to serve on (default 127.0.0.1:8787)
    DASH_TOKEN                  optional: when set, every request needs "Authorization: Bearer <DASH_TOKEN>"

Python 3.9+, standard library only. Run:  python feed.py
"""
from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AUTH_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key="
TOKEN_URL = "https://securetoken.googleapis.com/v1/token?key="
REFRESH_EVERY = 50 * 60          # Firebase ID tokens last an hour
RESCAN_EVERY = 5 * 60            # a computer linked / unlinked meanwhile


# ------------------------------------------------------------------ the merged state (Firebase put / patch)
def apply_event(tree, path: str, data, patch: bool = False):
    """Apply one Firebase streaming event (``put`` replaces at ``path``, ``patch`` merges children) to the
    plain-dict ``tree``; returns the new tree. ``None`` deletes."""
    keys = [k for k in path.split("/") if k]
    if not keys:
        if patch and isinstance(tree, dict) and isinstance(data, dict):
            out = dict(tree)
            for k, v in data.items():
                out = apply_event(out, k, v)
            return out
        return data
    out = dict(tree) if isinstance(tree, dict) else {}
    head, rest = keys[0], "/".join(keys[1:])
    child = apply_event(out.get(head), rest, data, patch)
    if child is None or child == {}:
        out.pop(head, None)
    else:
        out[head] = child
    return out


class State:
    def __init__(self):
        self.lock = threading.Condition()
        self.computers: dict = {}
        self.updated = 0
        self.version = 0
        self.streams_up = 0

    def change(self, agent: str, part: str, path: str, data, patch: bool) -> None:
        with self.lock:
            comp = dict(self.computers.get(agent) or {})
            comp[part] = apply_event(comp.get(part), path, data, patch) or {}
            self.computers[agent] = comp
            self.updated = int(time.time() * 1000)
            self.version += 1
            self.lock.notify_all()

    def drop(self, agent: str) -> None:
        with self.lock:
            if self.computers.pop(agent, None) is not None:
                self.version += 1
                self.lock.notify_all()

    def snapshot(self) -> dict:
        with self.lock:
            return {"updated": self.updated, "computers": json.loads(json.dumps(self.computers))}


# ------------------------------------------------------------------ Firebase
class Firebase:
    def __init__(self, api_key: str, db_url: str, email: str, password: str):
        self.api_key, self.db = api_key, db_url.rstrip("/")
        self.email, self.password = email, password
        self.id_token = self.refresh_token = self.uid = ""
        self.at = 0.0
        self.lock = threading.Lock()

    def _post(self, url: str, body: dict) -> dict:
        req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())

    def token(self) -> str:
        with self.lock:
            if self.id_token and time.time() - self.at < REFRESH_EVERY:
                return self.id_token
            if self.refresh_token:
                try:
                    j = self._post(TOKEN_URL + self.api_key,
                                   {"grant_type": "refresh_token", "refresh_token": self.refresh_token})
                    self.id_token, self.refresh_token = j["id_token"], j["refresh_token"]
                    self.uid, self.at = j["user_id"], time.time()
                    return self.id_token
                except (urllib.error.URLError, KeyError, ValueError):
                    pass
            j = self._post(AUTH_URL + self.api_key,
                           {"email": self.email, "password": self.password, "returnSecureToken": True})
            self.id_token, self.refresh_token, self.uid = j["idToken"], j["refreshToken"], j["localId"]
            self.at = time.time()
            return self.id_token

    def url(self, path: str) -> str:
        return f"{self.db}/{path}.json?auth={urllib.parse.quote(self.token())}"

    def get(self, path: str):
        with urllib.request.urlopen(self.url(path), timeout=20) as r:
            return json.loads(r.read())

    def stream(self, path: str, on_event, stop: threading.Event) -> None:
        """Follow ``path`` until ``stop`` (reconnects by itself; a new token before the old one runs out)."""
        while not stop.is_set():
            try:
                req = urllib.request.Request(self.url(path), headers={"Accept": "text/event-stream"})
                started = time.time()
                with urllib.request.urlopen(req, timeout=90) as r:      # Firebase sends keep-alive every 30 s
                    event = None
                    for raw in r:
                        if stop.is_set() or time.time() - started > REFRESH_EVERY:
                            break
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:") and event in ("put", "patch"):
                            msg = json.loads(line[5:].strip())
                            on_event(msg.get("path", "/"), msg.get("data"), event == "patch")
                        elif event in ("cancel", "auth_revoked"):
                            break
            except (urllib.error.URLError, socket.timeout, ConnectionError, OSError, ssl.SSLError, ValueError) as e:
                print(f"stream {path}: {e}; again in 5 s", file=sys.stderr, flush=True)
                stop.wait(5)


# ------------------------------------------------------------------ the computers of the owner
class Feed:
    def __init__(self, fb: Firebase, state: State):
        self.fb, self.state = fb, state
        self.streams: dict = {}          # agent -> stop event
        self.stop = threading.Event()

    def owner(self) -> str:
        self.fb.token()
        o = self.fb.get(f"dashboards/{self.fb.uid}")
        if not o:
            raise SystemExit(f"This dashboard account (uid {self.fb.uid}) is not linked to an owner yet: "
                             "add dashboards/<uid> = <owner uid> in the Firebase console (README.md).")
        return o

    def rescan(self) -> None:
        agents = set((self.fb.get(f"users/{self.owner()}/agents") or {}).keys())
        for agent in agents - set(self.streams):
            stop = threading.Event()
            self.streams[agent] = stop
            for part in ("info", "printers"):
                threading.Thread(target=self.fb.stream, daemon=True, name=f"{agent}-{part}",
                                 args=(f"agents/{agent}/{part}",
                                       lambda p, d, patch, a=agent, part=part: self.state.change(a, part, p, d, patch),
                                       stop)).start()
        for agent in set(self.streams) - agents:
            self.streams.pop(agent).set()
            self.state.drop(agent)
        with self.state.lock:
            self.state.streams_up = len(self.streams)

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.rescan()
            except (urllib.error.URLError, socket.timeout, OSError, ValueError) as e:
                print(f"rescan: {e}", file=sys.stderr, flush=True)
            self.stop.wait(RESCAN_EVERY)


# ------------------------------------------------------------------ the local server for the dashboard
def make_handler(state: State, token: str = ""):
    class Handler(BaseHTTPRequestHandler):
        def _ok(self) -> bool:
            if token and self.headers.get("Authorization", "") != f"Bearer {token}":
                self.send_error(401)
                return False
            return True

        def do_GET(self):
            if not self._ok():
                return
            if self.path == "/health":
                body = b"ok" if state.streams_up else b"starting"
                self.send_response(200 if state.streams_up else 503)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/printers":
                body = json.dumps(state.snapshot(), ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seen = -1
                try:
                    while True:
                        with state.lock:
                            if state.version == seen:
                                state.lock.wait(25)
                            changed, seen = state.version != seen, state.version
                        if changed:
                            data = json.dumps(state.snapshot(), ensure_ascii=False)
                            self.wfile.write(f"event: printers\ndata: {data}\n\n".encode())
                        else:
                            self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionError, OSError):
                    return
            else:
                self.send_error(404)

        def log_message(self, *a):
            pass
    return Handler


def main() -> None:
    # the project's public web settings (the same as UniSlicer Go's config.js) and the dashboard account's name
    # are defaults; only the password must be given (DASH_PASSWORD, kept out of every file)
    env = {"DASH_EMAIL": "dashboard@unislicer-dash.app", "DASH_API_KEY": "AIzaSyCqoc8_l8k3ZHjsPxRDInzkAEtPaEpjAdY",
           "DASH_DB_URL": "https://unislicer-8cf3e-default-rtdb.europe-west1.firebasedatabase.app",
           **{k: v for k, v in os.environ.items() if v}}
    missing = [k for k in ("DASH_EMAIL", "DASH_PASSWORD", "DASH_API_KEY", "DASH_DB_URL") if not env.get(k)]
    if missing:
        raise SystemExit("missing settings: " + ", ".join(missing) + " (see the top of this file)")
    fb = Firebase(env["DASH_API_KEY"], env["DASH_DB_URL"], env["DASH_EMAIL"], env["DASH_PASSWORD"])
    state = State()
    feed = Feed(fb, state)
    threading.Thread(target=feed.run, daemon=True, name="feed").start()
    host, _, port = env.get("DASH_LISTEN", "127.0.0.1:8787").rpartition(":")
    srv = ThreadingHTTPServer((host or "127.0.0.1", int(port)), make_handler(state, env.get("DASH_TOKEN", "")))
    print(f"serving the lab's printers on http://{host or '127.0.0.1'}:{port}/printers", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
