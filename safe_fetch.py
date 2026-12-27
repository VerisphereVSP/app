"""safe_fetch.py — outbound HTTP fetch that cannot be pointed at our own network.

patch_app_hardening_ssrf (2026-10-01, external review: article generation fetched any
user-supplied URL with requests.get, no host filter, redirects followed, no size cap).

Rules, in order:
  1. scheme must be http or https; a hostname must be present; no userinfo; no raw IP
     literals that fail the address check; the hostname "localhost" and the cloud
     metadata names are refused by name.
  2. every address the hostname resolves to (A and AAAA) must be globally routable:
     loopback, private (RFC1918 / fc00::/7), link-local (169.254/16, fe80::/10), the
     carrier-grade NAT range (100.64/10), multicast, reserved and unspecified are refused.
     One bad address refuses the whole name (DNS round-robin cannot smuggle one in).
  3. redirects are not followed by the HTTP client; each Location is re-validated with
     the same rules and followed manually, at most MAX_REDIRECTS times.
  4. the body is streamed and cut at MAX_BYTES; only text/* and *xml/*html/*json
     content types are read at all.
  5. patch_safe_fetch_peer: the address the client actually CONNECTED to is checked with
     rule 2 before any of the body is read. Rules 1-2 judge a DNS answer; the HTTP client
     resolves the name again when it connects, and a name whose answer changes in between
     (rebinding) used to reach an address rule 2 had never seen. If the connected address
     cannot be determined the fetch is refused.
  6. patch_safe_fetch_pinned: rule 5 could only look once the request had been sent, so a name that
     rebinds still had one GET delivered to an inside address before the refusal (the answer was
     withheld; the request was not). The connection is now made to the addresses rule 2 examined:
     for the length of the fetch, this thread's lookups of that host return those addresses and
     nothing else, so there is no second DNS answer to differ. Rule 5 stays as a second check.
"""
from __future__ import annotations

import contextlib
import ipaddress
import socket
import threading
from urllib.parse import urlparse, urljoin

import requests

MAX_REDIRECTS = 3
MAX_BYTES = 1_000_000
TIMEOUT = 15
_BLOCKED_NAMES = {"localhost", "metadata", "metadata.google.internal", "instance-data"}
_READABLE_TYPES = ("text/", "application/xhtml", "application/xml", "application/json")


class UnsafeURL(ValueError):
    pass


def _check_ip(addr: str) -> None:
    ip = ipaddress.ip_address(addr)
    if (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
        or (ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"))
        or (ip.version == 6 and ip.ipv4_mapped is not None and (
            ip.ipv4_mapped.is_private or ip.ipv4_mapped.is_loopback or ip.ipv4_mapped.is_link_local))
    ):
        raise UnsafeURL(f"address {addr} is not globally routable")


# ── patch_safe_fetch_pinned ──────────────────────────────────────────────────────────────────
# if this module is loaded a second time the resolver in place is already the pinning one: delegate to what IT wraps
_real_getaddrinfo = getattr(socket.getaddrinfo, "_vsp_wraps", socket.getaddrinfo)
_pins = threading.local()


def _norm_host(host) -> str:
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    return (host or "").lower().rstrip(".") if isinstance(host, str) else ""


def _host_forms(host) -> list:
    """Every spelling a resolver may be asked for this host by: as written, and IDNA-encoded by both the
    standard library's rules (IDNA 2003) and the `idna` package's (IDNA 2008, what requests and urllib3 use)."""
    base = _norm_host(host)
    forms = [base] if base else []
    if base and not base.isascii():
        try:
            forms.append(base.encode("idna").decode("ascii").lower())
        except Exception:
            pass
        try:
            import idna
            for kw in ({"uts46": True}, {}):
                try:
                    forms.append(idna.encode(base, **kw).decode("ascii").lower())
                except Exception:
                    pass
        except Exception:
            pass
    return list(dict.fromkeys(forms))


def _pinned_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """socket.getaddrinfo for this process. A host pinned by the calling thread (see `_pinned`) answers
    with the addresses that were examined, whatever DNS says now; everything else is unchanged."""
    table = getattr(_pins, "hosts", None)
    if table:
        addrs = table.get(_norm_host(host))
        if addrs is not None:
            out = []
            for fam, ip in addrs:
                if family not in (0, fam):
                    continue
                sockaddr = (ip, port or 0) if fam == socket.AF_INET else (ip, port or 0, 0, 0)
                out.append((fam, type or socket.SOCK_STREAM, proto or socket.IPPROTO_TCP, "", sockaddr))
            if not out:
                raise socket.gaierror(socket.EAI_NONAME, "no examined address of that family")
            return out
    return _real_getaddrinfo(host, port, family, type, proto, flags)


def _install_pin() -> None:
    """Idempotent. Whatever getaddrinfo is in place when the module loads stays the one that is delegated to."""
    if socket.getaddrinfo is not _pinned_getaddrinfo:
        _pinned_getaddrinfo._vsp_wraps = _real_getaddrinfo
        socket.getaddrinfo = _pinned_getaddrinfo


@contextlib.contextmanager
def _pinned(host: str, addrs):
    """While open, this thread resolves `host` to `addrs` [(family, ip), ...] only."""
    _install_pin()
    table = getattr(_pins, "hosts", None)
    if table is None:
        table = _pins.hosts = {}
    # patch_safe_fetch_pin_idn (report of 2026-12-25): a name with non-ASCII letters is looked up by the HTTP
    # library in its encoded (xn--) form, not as it was written. The pin was stored under the written form only,
    # so that lookup missed it and went to DNS a second time. It is stored under every form the name can be
    # asked for by.
    before = {}
    for key in _host_forms(host):
        before[key] = table.get(key)
        table[key] = list(addrs)
    try:
        yield
    finally:
        for key, was in before.items():
            if was is None:
                table.pop(key, None)
            else:
                table[key] = was


def resolve_checked(url: str):
    """validate_url, and what it examined: (url, host, [(family, ip), ...]). The list is empty for a
    literal address (there is no name to resolve again)."""
    p = urlparse((url or "").strip())
    if p.scheme not in ("http", "https"):
        raise UnsafeURL("scheme must be http or https")
    if not p.hostname:
        raise UnsafeURL("no host")
    if p.username or p.password:
        raise UnsafeURL("userinfo not allowed")
    host = p.hostname.lower().rstrip(".")
    if host in _BLOCKED_NAMES or host.endswith(".localhost") or host.endswith(".internal"):
        raise UnsafeURL(f"host {host} refused")
    try:
        _check_ip(host)  # literal IP
        return url, host, []
    except ValueError as e:
        if isinstance(e, UnsafeURL):
            raise
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise UnsafeURL(f"cannot resolve {host}: {e}")
    if not infos:
        raise UnsafeURL(f"{host} resolves to nothing")
    addrs = []
    for info in infos:
        _check_ip(info[4][0])
        if (info[0], info[4][0]) not in addrs:
            addrs.append((info[0], info[4][0]))
    return url, host, addrs


def validate_url(url: str) -> str:
    """Return the URL if it may be fetched; raise UnsafeURL otherwise."""
    return resolve_checked(url)[0]


def _peer_address(resp) -> str | None:
    """IP the response's socket is connected to, or None if it cannot be read. The socket sits at a different
    depth for http and https and across urllib3 versions, so several paths are tried."""
    raw = getattr(resp, "raw", None)
    for path in (("_fp", "fp", "raw", "_sock"), ("connection", "sock"), ("_connection", "sock"), ("_original_response", "fp", "raw", "_sock")):
        obj = raw
        for attr in path:
            obj = getattr(obj, attr, None)
            if obj is None:
                break
        if obj is None:
            continue
        try:
            return obj.getpeername()[0]
        except Exception:
            continue
    return None


def _check_peer(resp) -> None:
    addr = _peer_address(resp)
    if addr is None:
        raise UnsafeURL("could not confirm the connected address")
    _check_ip(addr)


def fetch_text(url: str, max_bytes: int = MAX_BYTES, timeout: int = TIMEOUT) -> tuple[str, bytes]:
    """GET a validated URL. Returns (final_url, body) with body cut at max_bytes.
    Raises UnsafeURL for any refused destination (including redirect targets) and
    requests exceptions for network errors."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        current, host, addrs = resolve_checked(current)   # the rules, and the addresses the connection is held to
        with contextlib.ExitStack() as stack:
            if addrs:
                stack.enter_context(_pinned(host, addrs))  # patch_safe_fetch_pinned
            resp = stack.enter_context(requests.get(
                current, timeout=timeout, allow_redirects=False, stream=True,
                headers={"User-Agent": "Verisphere/1.0"},
            ))
            _check_peer(resp)  # patch_safe_fetch_peer: before a redirect is trusted or a byte of the body is read
            if resp.is_redirect or resp.is_permanent_redirect:
                loc = resp.headers.get("Location")
                if not loc:
                    raise UnsafeURL("redirect without Location")
                current = urljoin(current, loc)
                continue
            resp.raise_for_status()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and not ctype.startswith(_READABLE_TYPES):
                raise UnsafeURL(f"content type {ctype} not readable")
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) >= max_bytes:
                    break
            return current, bytes(buf[:max_bytes])
    raise UnsafeURL("too many redirects")
