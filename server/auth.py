"""Access control: a device token for uploads, a password for the web UI.

Both are off unless configured, so local development needs no setup.

* ``AFTERWORD_DEVICE_TOKEN``: the device upload endpoints (announce, chunk PUT,
  finish) require ``Authorization: Bearer <token>``. The firmware sends
  it when ``DEVICE_TOKEN`` is set in secrets.h.
* ``AFTERWORD_WEB_PASSWORD``: every other page and API needs a login (one
  user). Device endpoints never need the login; they rely on the token.
* ``AFTERWORD_SECRET``: key for the login cookie. Without it a random key is
  generated once and kept in ``<data>/db/secret_key``, so logins
  survive restarts.
* ``AFTERWORD_COOKIE_SECURE=1``: send the cookie over HTTPS only (behind Caddy).

The cookie is SameSite=Lax, so other sites cannot post forms with it.

Wrong passwords are limited: after ``MAX_FAILS`` from one address in
``FAIL_WINDOW`` (or ``MAX_FAILS_ALL`` from all), logins are refused
with 429 until the window passes; nothing waits on a server thread.

A login carries the current *login epoch* (kept in the settings
table). "Log out everywhere" moves it on, and so does changing the
password or the secret, so every cookie issued before stops working.
"""

from __future__ import annotations

import collections
import datetime as _dt
import hashlib
import hmac
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from flask import (
    Blueprint,
    Flask,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from config import is_loopback

log = logging.getLogger(__name__)

#: Endpoints the recorder calls. Token-checked; never behind the login.
DEVICE_ENDPOINTS = frozenset(
    {
        "sessions_api.api_create_session",
        "sessions_api.api_put_chunk",
        "sessions_api.api_finish_session",
    }
)
#: Reachable without logging in.
OPEN_ENDPOINTS = frozenset({"auth.login", "static", "healthz"})

#: Wrong passwords allowed from one address, and from all addresses,
#: within FAIL_WINDOW seconds before logins are refused for a while.
MAX_FAILS = 5
MAX_FAILS_ALL = 50
FAIL_WINDOW = 15 * 60
#: settings keys: the login epoch, and a fingerprint of the password and
#: secret it belongs to.
EPOCH_KEY = "login_epoch"
FINGERPRINT_KEY = "login_fingerprint"

bp = Blueprint("auth", __name__)


def init_app(app: Flask) -> None:
    cfg = app.config["AFTERWORD_CONFIG"]
    app.secret_key = cfg.secret_key or _persistent_secret(cfg.data_dir)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cfg.cookie_secure,
        PERMANENT_SESSION_LIFETIME=_dt.timedelta(days=30),
    )
    app.config["AFTERWORD_LOGIN_FAILS"] = _Failures()
    if cfg.web_password:
        _check_fingerprint(app, cfg)
    app.register_blueprint(bp)
    app.before_request(_guard)
    app.context_processor(lambda: {"auth_enabled": bool(cfg.web_password)})
    if not cfg.device_token and not is_loopback(cfg.host):
        log.warning(
            "AFTERWORD_DEVICE_TOKEN is not set; device uploads are open to "
            "anyone who can reach the server."
        )


def _persistent_secret(data_dir: Path) -> str:
    path = Path(data_dir) / "db" / "secret_key"
    try:
        key = path.read_text(encoding="ascii").strip()
        if key:
            return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key, encoding="ascii")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return key


class _Failures:
    """Recent wrong passwords, per client address (in memory)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_addr: dict[str, collections.deque[float]] = {}

    def _prune(self, now: float) -> None:
        for addr in list(self._by_addr):
            times = self._by_addr[addr]
            while times and now - times[0] > FAIL_WINDOW:
                times.popleft()
            if not times:
                del self._by_addr[addr]

    def wait_s(self, addr: str) -> int:
        """Seconds until ``addr`` may try again (0: now)."""
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            mine = self._by_addr.get(addr, collections.deque())
            every = sorted(t for times in self._by_addr.values() for t in times)
            if len(mine) >= MAX_FAILS:
                return int(FAIL_WINDOW - (now - mine[-MAX_FAILS])) + 1
            if len(every) >= MAX_FAILS_ALL:
                return int(FAIL_WINDOW - (now - every[-MAX_FAILS_ALL])) + 1
            return 0

    def add(self, addr: str) -> None:
        with self._lock:
            self._by_addr.setdefault(addr, collections.deque()).append(time.monotonic())

    def clear(self, addr: str) -> None:
        with self._lock:
            self._by_addr.pop(addr, None)


def _store():
    return current_app.config["AFTERWORD_STORAGE"]


def _epoch(store=None) -> int:
    try:
        return int((store or _store()).get_settings().get(EPOCH_KEY) or 0)
    except ValueError:
        return 0


def _next_epoch(store) -> None:
    store.set_setting(EPOCH_KEY, str(_epoch(store) + 1))


def _check_fingerprint(app: Flask, cfg) -> None:
    """A new password (or secret) ends every login made with the old."""
    store = app.config["AFTERWORD_STORAGE"]
    print_ = hashlib.sha256(f"{app.secret_key}\0{cfg.web_password}".encode()).hexdigest()
    known = store.get_settings().get(FINGERPRINT_KEY)
    if known != print_:
        if known is not None:
            _next_epoch(store)
            log.info("the web password changed; earlier logins are logged out")
        store.set_setting(FINGERPRINT_KEY, print_)


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _device_token_ok(expected: str) -> bool:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    return scheme.lower() == "bearer" and _same(token.strip(), expected)


def _guard() -> Any | None:
    cfg = current_app.config["AFTERWORD_CONFIG"]
    endpoint = request.endpoint
    if endpoint in DEVICE_ENDPOINTS:
        if cfg.device_token and not _device_token_ok(cfg.device_token):
            return jsonify({"error": "unauthorized", "detail": "device token required"}), 401
        return None
    if not cfg.web_password or endpoint in OPEN_ENDPOINTS:
        return None
    if session.get("auth") and session.get("epoch") == _epoch():
        return None
    session.clear()  # a login from before "Log out everywhere"
    if request.path.startswith("/api/"):
        return jsonify({"error": "unauthorized", "detail": "log in first"}), 401
    target = request.full_path if request.query_string else request.path
    return redirect(url_for("auth.login", next=target))


def _safe_next(target: str | None) -> str:
    """Only same-site paths, so ?next= cannot send the user elsewhere.

    Browsers drop tabs and newlines from a URL and read a backslash as
    a slash, so "/<TAB>/evil.example" would become "//evil.example":
    any control character or backslash is refused outright."""
    if (
        target
        and target.startswith("/")
        and not target.startswith("//")
        and not any(ch < " " or ch in "\\\x7f" for ch in target)
    ):
        return target
    return "/"


@bp.route("/login", methods=["GET", "POST"])
def login() -> Any:
    cfg = current_app.config["AFTERWORD_CONFIG"]
    next_url = _safe_next(request.values.get("next"))
    if not cfg.web_password:
        return redirect(next_url)
    if request.method == "POST":
        fails = current_app.config["AFTERWORD_LOGIN_FAILS"]
        addr = request.remote_addr or "?"
        wait = fails.wait_s(addr)
        if wait:
            minutes = max(1, round(wait / 60))
            error = f"Too many wrong passwords. Try again in {minutes} minute{'s' if minutes != 1 else ''}."
            return render_template("login.html", error=error, next_url=next_url), 429
        if _same(request.form.get("password", ""), cfg.web_password):
            fails.clear(addr)
            session.clear()
            session["auth"] = True
            session["epoch"] = _epoch()
            session.permanent = True
            return redirect(next_url)
        fails.add(addr)
        log.warning("wrong password from %s", addr)
        return render_template("login.html", error="Wrong password.", next_url=next_url), 401
    return render_template("login.html", error=None, next_url=next_url)


@bp.post("/logout")
def logout() -> Any:
    session.clear()
    return redirect(url_for("auth.login"))


@bp.post("/logout/everywhere")
def logout_everywhere() -> Any:
    """End every login (other browsers, a lost phone), this one too."""
    _next_epoch(_store())
    session.clear()
    return redirect(url_for("auth.login"))
