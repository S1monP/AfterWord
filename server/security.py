"""Checks on where a request comes from, for a server others can reach.

* **Host.** A request must name this server: an IP address,
  ``localhost``, this PC's name or its mDNS name (``AFTERWORD_MDNS_NAME``
  + ``.local``), or a name in ``AFTERWORD_ALLOWED_HOSTS`` (comma
  separated; ``.example.com`` allows its subdomains too). When
  ``AFTERWORD_ALLOWED_HOSTS`` is set, only those names (and IP addresses
  and ``localhost``) are accepted. This stops DNS rebinding: a web page
  whose own domain is made to point at this server.
* **Origin.** A browser request that changes something (POST, PUT,
  PATCH, DELETE) must come from one of this server's own pages: its
  ``Origin`` (or else ``Referer``) has to be the address it was sent
  to. The recorder and scripts send neither and are not affected.
* **Headers.** Every response says: run scripts and load content from
  this server only (``Content-Security-Policy``; the pages have no
  inline scripts), never inside another site's frame, don't guess
  content types, send no referrer to other sites; and behind HTTPS
  (``AFTERWORD_COOKIE_SECURE=1``) use HTTPS from now on (HSTS).
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

from flask import Flask, current_app, jsonify, request

_CHANGES = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Style attributes are used for positions and course colours, so
#: styles may be inline; scripts may not.
CSP = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "media-src 'self'",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def init_app(app: Flask) -> None:
    cfg = app.config["AFTERWORD_CONFIG"]
    names = {"localhost"}
    if not cfg.allowed_hosts:
        machine = socket.gethostname().lower()
        names |= {machine, f"{machine}.local"}
        if cfg.mdns_name:
            names.add(f"{cfg.mdns_name.lower()}.local")
    app.config["AFTERWORD_HOST_NAMES"] = frozenset(names | {h.lower() for h in cfg.allowed_hosts})
    app.before_request(_check_request)
    app.after_request(_add_headers)


def _add_headers(response):
    headers = response.headers
    headers.setdefault("Content-Security-Policy", CSP)
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "same-origin")
    if current_app.config["AFTERWORD_CONFIG"].cookie_secure:
        headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _split_host(value: str) -> tuple[str, str]:
    """``"Example.org:8000"`` -> ``("example.org", "8000")``; IPv6 too."""
    value = (value or "").strip().lower()
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        return host, rest.lstrip(":")
    host, _, port = value.partition(":") if value.count(":") == 1 else (value, "", "")
    return host, port


def host_allowed(host: str, names: frozenset[str]) -> bool:
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return host in names or any(n.startswith(".") and host.endswith(n) for n in names)


def _origin_of(url: str) -> tuple[str, str] | None:
    """``(host, port)`` an Origin/Referer URL points at, default ports
    filled in; None if it is not an http(s) URL."""
    parts = urlsplit(url)
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    return parts.hostname.lower(), str(parts.port or _DEFAULT_PORTS[parts.scheme])


def _check_request() -> Any | None:
    host, port = _split_host(request.host)
    if not host_allowed(host, current_app.config["AFTERWORD_HOST_NAMES"]):
        return jsonify(
            {
                "error": "unknown_host",
                "detail": f"this server does not answer to {host!r}; add it to "
                "AFTERWORD_ALLOWED_HOSTS",
            }
        ), 400
    if request.method not in _CHANGES:
        return None
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if not source:
        return None  # not a browser page: the recorder, curl, a script
    origin = _origin_of(source)
    own = (host, port or _DEFAULT_PORTS.get(request.scheme, "80"))
    if origin != own:
        return jsonify(
            {"error": "cross_origin", "detail": "requests must come from this server's pages"}
        ), 403
    return None
