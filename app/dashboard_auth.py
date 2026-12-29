"""Lightweight dashboard access-token auth.

Active only when the dashboard is reachable off-loopback (--host 0.0.0.0 / a
LAN/remote address) OR TB_DASHBOARD_TOKEN is set.  Loopback binding stays
password-free for local convenience.  When the app is exposed to the network
with no configured token, a random token is minted, persisted to
`data/dashboard_token.txt` (so restarts don't invalidate saved cookies) and
printed at startup.

Every request is checked (cookie `tb_dash_token` or `X-Dashboard-Token`
header); `/login`, `/logout` and `/static/*` are exempt.  API/XHR requests get
a 401 JSON, browsers get redirected to /login.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, make_response, redirect, request, url_for

COOKIE_NAME = "tb_dash_token"

# Brand assets live under /static/brand/, which the guard leaves public.
_LOGIN_PAGE = (
    "<!doctype html><html lang='zh'><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width, initial-scale=1'>"
    "<title>登录 — Token Board</title>"
    "<link rel='icon' type='image/svg+xml' href='/static/brand/favicon.svg'>"
    "<style>body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"
    "'Segoe UI','PingFang SC',sans-serif;display:flex;align-items:center;"
    "justify-content:center;min-height:100vh;background:#f4f1ec;color:#231f1d}"
    "form{background:#fffdfa;padding:32px;border-radius:22px;width:320px;"
    "border:1px solid rgba(59,50,44,.14);"
    "box-shadow:0 2px 5px rgba(61,48,39,.05),0 14px 34px rgba(61,48,39,.09)}"
    "img{display:block;width:240px;height:auto;margin:0 0 20px -6px}"
    "input{width:100%;box-sizing:border-box;padding:10px 12px;margin:0 0 12px;"
    "border-radius:10px;border:1px solid rgba(59,50,44,.24);"
    "background:#fff;color:#231f1d;font:inherit}"
    "input:focus{outline:none;border-color:#a24d38;"
    "box-shadow:0 0 0 4px rgba(162,77,56,.14)}"
    "button{width:100%;padding:10px;border:0;border-radius:10px;font:inherit;"
    "font-weight:600;background:#a24d38;color:#fff;cursor:pointer}"
    "button:hover{background:#863b29}</style>"
    "</head><body><form method='post'>"
    "<img src='/static/brand/token-board-wordmark.svg' alt='Token Board'>"
    "<input type='password' name='token' placeholder='访问口令' "
    "aria-label='访问口令' autofocus>"
    "<button type='submit'>登录</button></form></body></html>"
)


def _safe_login_next(value: str | None) -> str:
    """Allow only same-origin absolute paths for post-login navigation."""
    if not value:
        return "/"
    if any(char in value for char in ("\\", "\r", "\n", "\t")):
        return "/"
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "/"
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return "/"
    if parsed.path.startswith("//"):
        return "/"
    return value


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1") or host.startswith("127.")


def resolve_token(host: str, data_dir: Path) -> str | None:
    """Return the access token, or None to keep auth disabled (loopback)."""
    env = os.environ.get("TB_DASHBOARD_TOKEN", "").strip()
    if env:
        return env
    if _is_loopback(host):
        return None
    token_file = data_dir / "dashboard_token.txt"
    if token_file.exists():
        existing = token_file.read_text().strip()
        if existing:
            return existing
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(24)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token)
    os.chmod(token_file, 0o600)
    return token


def _unauthorized() -> Response:
    if request.path.startswith("/api/") or (
        request.accept_mimetypes.best == "application/json"
    ):
        return jsonify({"error": "unauthorized",
                        "message": "Dashboard access token required"} ), 401
    return redirect(url_for("dashboard_auth.login"))


def install_auth(app: Flask, token: str) -> None:
    """Register token enforcement + /login /logout on an existing app."""

    @app.before_request
    def _guard() -> Response | None:
        if request.path in ("/login", "/logout") or request.path.startswith("/static/"):
            return None
        provided = request.cookies.get(COOKIE_NAME) or request.headers.get("X-Dashboard-Token")
        if provided and secrets.compare_digest(provided, token):
            return None
        return _unauthorized()

    @app.route("/login", methods=["GET", "POST"], endpoint="dashboard_auth.login")
    def login():
        if request.method == "POST":
            value = (request.form.get("token") or "").strip()
            if value and secrets.compare_digest(value, token):
                resp = make_response(redirect(_safe_login_next(
                    request.args.get("next"))))
                resp.set_cookie(COOKIE_NAME, token, httponly=True, samesite="Lax",
                                max_age=30 * 24 * 3600)
                return resp
        return _LOGIN_PAGE

    @app.route("/logout", methods=["POST"], endpoint="dashboard_auth.logout")
    def logout():
        resp = make_response(redirect("/login"))
        resp.delete_cookie(COOKIE_NAME)
        return resp
