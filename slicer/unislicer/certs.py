"""Security certificates for the sites UniSlicer reads (GitHub, Firebase, Formlabs).

Windows keeps old copies of certificates beside the ones in use. When such a copy has expired, OpenSSL picks it over
the valid one the site itself sends and stops with "certificate has expired", although the site and the computer are
in order (one computer with an old "ISRG Root X2", 29.12). Expired certificates never prove anything, so they are left
out; every other check stays as it was: the chain, the site's name and the site's own dates."""

from __future__ import annotations

import http.client
import ssl
import sys
import threading
import time
import urllib.request

_lock = threading.Lock()
_context: ssl.SSLContext | None = None
_installed = False


def _windows_certs() -> list[bytes]:
    """The certificates Windows trusts for web sites, as Python itself chooses them."""
    out = []
    for store in ("CA", "ROOT"):
        try:
            for cert, encoding, trust in ssl.enum_certificates(store):
                if encoding == "x509_asn" and (trust is True or ssl.Purpose.SERVER_AUTH.oid in trust):
                    out.append(cert)
        except PermissionError:
            pass
    return out


def without_expired(certs: list[bytes], now: float | None = None) -> list[bytes]:
    now = time.time() if now is None else now
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    probe.load_verify_locations(cadata=b"".join(certs))
    old = {der for der, d in zip(probe.get_ca_certs(True), probe.get_ca_certs())
           if ssl.cert_time_to_seconds(d["notAfter"]) < now}
    return [c for c in certs if c not in old]


def _make() -> ssl.SSLContext:
    if sys.platform == "win32":
        try:
            certs = without_expired(_windows_certs())
            if certs:
                ctx = ssl.create_default_context(cadata=b"".join(certs))
                ctx.set_default_verify_paths()               # SSL_CERT_FILE / SSL_CERT_DIR, as Python does
                return ctx
        except (ssl.SSLError, OSError, ValueError, KeyError):
            pass
    return ssl.create_default_context()


def context() -> ssl.SSLContext:
    global _context
    with _lock:
        if _context is None:
            _context = _make()
            _context.set_alpn_protocols(["http/1.1"])
        return _context


class _Https(urllib.request.HTTPSHandler):
    """https with the certificates above, read only when a site is first asked for."""

    def __init__(self):
        urllib.request.AbstractHTTPHandler.__init__(self)

    def https_open(self, req):
        return self.do_open(http.client.HTTPSConnection, req, context=context())


def install():
    """From here on ``urllib.request.urlopen`` uses these certificates."""
    global _installed
    if _installed:
        return
    _installed = True
    urllib.request.install_opener(urllib.request.build_opener(_Https()))


def is_date_problem(message: str) -> bool:
    """The certificate was refused for its dates: with the old copies left out, that is most likely the computer's clock."""
    low = str(message).lower()
    return "certificate has expired" in low or "certificate is not yet valid" in low
