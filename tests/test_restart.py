"""Panel Restart button.

Regression (production, 2026-12): clicking Restart led to nginx's bare "502 Bad Gateway". Now:
the request that asks for the restart always gets its full reply first; only then does the app
start a clean shutdown (systemd's Restart=always starts a fresh process; no sudo, the unit sets
NoNewPrivileges). The browser lands on a self-contained "Restarting..." page that polls /healthz,
and nginx shows the same page instead of a raw 502/503/504 while the app is down.
"""
from __future__ import annotations

import contextlib
import re
from pathlib import Path

import httpx
import pytest

from bot import security
from web import app as web_app_module
from web.app import create_app
from web.routes import settings as settings_routes

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "a-long-test-password!"


@contextlib.asynccontextmanager
async def _logged_in(store, transport_app):
    """An open client with an owner session, plus the CSRF token from the Settings page."""
    await store.create_app_user("admin", security.hash_password(PASSWORD), role="owner")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=transport_app), base_url="https://t") as client:
        login = await client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login.text).group(1)
        await client.post("/login", data={"csrf_token": token, "username": "admin", "password": PASSWORD})
        page = await client.get("/settings")
        assert page.status_code == 200
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        yield client, csrf


def _recording(app, events):
    """Wraps the ASGI app and records every message it sends, in order."""
    async def wrapped(scope, receive, send):
        async def rec_send(message):
            if scope["type"] == "http":
                events.append((message["type"], message.get("more_body", False)))
            await send(message)
        await app(scope, receive, rec_send)
    return wrapped


async def test_restart_replies_completely_before_the_shutdown_starts(store, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "0123abcd")
    events = []
    monkeypatch.setattr(settings_routes, "_send_sigterm_later",
                        lambda delay: events.append(("sigterm-scheduled", delay)))
    app = create_app(store)
    async with _logged_in(store, _recording(app, events)) as (client, csrf):
        events.clear()
        resp = await client.post("/settings/restart", data={"csrf_token": csrf})
        events = list(events)          # only the restart request's own messages
        health = await client.get("/healthz")

    # The browser got the whole reply (headers AND final body chunk) before anything was stopped.
    kinds = [e[0] for e in events]
    assert kinds.index("sigterm-scheduled") > kinds.index("http.response.start")
    last_body = max(i for i, e in enumerate(events) if e == ("http.response.body", False))
    assert kinds.index("sigterm-scheduled") > last_body
    assert ("sigterm-scheduled", settings_routes.RESTART_DELAY_SECONDS) in events

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/static/restarting.html?boot={web_app_module.BOOT_ID}&next=/settings"
    # From that moment the health endpoint says "stopping", so nobody is sent back to the old process.
    assert health.status_code == 503 and health.json()["status"] == "stopping"
    assert "service_restart_requested" in [r["action"] for r in await store.list_audit_log()]


async def test_restart_needs_the_csrf_token(store, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "0123abcd")
    monkeypatch.setattr(settings_routes, "_send_sigterm_later",
                        lambda delay: pytest.fail("a forged request must not restart the service"))
    app = create_app(store)
    async with _logged_in(store, app) as (client, _):
        resp = await client.post("/settings/restart", data={"csrf_token": "forged"})
    assert resp.status_code == 403
    assert app.state.shutting_down is False


async def test_restart_needs_a_login(store, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "0123abcd")
    monkeypatch.setattr(settings_routes, "_send_sigterm_later",
                        lambda delay: pytest.fail("an anonymous request must not restart the service"))
    app = create_app(store)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://t") as c:
        resp = await c.post("/settings/restart", data={"csrf_token": "x"})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/login")


async def test_restart_outside_systemd_refuses_instead_of_just_stopping(store, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(settings_routes, "_send_sigterm_later",
                        lambda delay: pytest.fail("must not schedule a shutdown outside systemd"))
    app = create_app(store)
    async with _logged_in(store, app) as (client, csrf):
        resp = await client.post("/settings/restart", data={"csrf_token": csrf}, follow_redirects=True)
    assert "isn&#39;t running as the tgyt system service" in resp.text or "isn't running as the tgyt system service" in resp.text
    assert app.state.shutting_down is False


def test_restart_never_shells_out_to_sudo():
    body = (ROOT / "web" / "routes" / "settings.py").read_text(encoding="utf-8")
    body = body.split("RESTART_DELAY_SECONDS")[1].split("def _redirect")[0]
    for forbidden in ('"sudo"', "create_subprocess", "subprocess.", "os.system", "systemctl"):
        assert forbidden not in body.replace("`systemctl stop`", "")


# --- systemd unit ------------------------------------------------------------------------

def _unit() -> str:
    return (ROOT / "deploy" / "tgyt.service").read_text(encoding="utf-8")


def test_unit_restarts_after_a_clean_exit_and_never_hits_the_start_limit():
    unit = _unit()
    assert "Restart=always" in unit and "NoNewPrivileges=true" in unit
    unit_section = unit.split("[Service]")[0]
    assert "StartLimitIntervalSec=0" in unit_section          # must be in [Unit] to take effect
    restart_sec = int(re.search(r"^RestartSec=(\d+)$", unit, re.M).group(1))
    assert 1 <= restart_sec <= 5
    # A backoff would grow with every panel restart (systemd only resets the counter on a manual start).
    assert "RestartSteps" not in unit.replace("(No RestartSteps", "")
    assert re.search(r"^TimeoutStopSec=\d+$", unit, re.M)


def test_installer_no_longer_grants_sudo_to_the_service():
    installer = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert "NOPASSWD" not in installer
    assert "rm -f /etc/sudoers.d/tgyt-restart" in installer


def test_installer_waits_for_the_health_endpoint():
    installer = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert "/healthz" in installer and "wait_for 90 3 panel_ready" in installer


def test_installer_uses_package_names_that_exist_on_26_04():
    installer = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert " dnsutils" not in installer.replace("bind9-dnsutils", "")


# --- nginx + the Restarting page ---------------------------------------------------------

def test_nginx_shows_the_restarting_page_instead_of_a_bare_502():
    conf = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    assert "error_page 502 503 504 /tgyt-restarting.html;" in conf
    block = conf.split("location = /tgyt-restarting.html {")[1].split("}")[0]
    assert "internal;" in block
    assert "alias __INSTALL_DIR__/web/static/restarting.html;" in block
    assert 'Cache-Control "no-store" always' in block
    # The app's own error responses (e.g. /healthz 503 while stopping) must pass through untouched.
    assert "proxy_intercept_errors on" not in conf


def test_every_nginx_renderer_fills_in_the_install_dir():
    installer = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    cli = (ROOT / "deploy" / "tgyt").read_text(encoding="utf-8")
    assert 's#__INSTALL_DIR__#$INSTALL_DIR#g' in installer
    assert 's#__INSTALL_DIR__#$INSTALL_DIR#g' in cli


def test_restarting_page_is_self_contained_and_polls_health():
    page = (ROOT / "web" / "static" / "restarting.html").read_text(encoding="utf-8")
    assert "fetch('/healthz" in page and "boot" in page
    assert "Restarting, please wait" in page
    assert '<meta http-equiv="refresh"' in page                 # works without JavaScript too
    # nginx serves it while the app is down, so it may not load anything else.
    assert not re.search(r'<(script|link|img)[^>]+(src|href)=', page)
    # ?next= only ever leads to a path on this site (no open redirect via //host or /\host).
    assert r"/^\/(?![\/\\])/" in page


async def test_restarting_page_is_public(store):
    app = create_app(store)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://t") as c:
        resp = await c.get("/static/restarting.html?boot=abc&next=/settings")
    assert resp.status_code == 200 and "Restarting, please wait" in resp.text
