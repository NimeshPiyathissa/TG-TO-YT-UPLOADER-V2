"""GET /healthz: a public, login-free readiness probe with nothing sensitive in it.

Used by the "Restarting..." page, `tgyt restart/update` and the installer. It is only served once
the bot, the job queue and the database are up (bot/main.py starts the web server last), so a 200
means the app is ready, and it turns 503 as soon as a shutdown starts.
"""
from __future__ import annotations

import asyncio

import httpx
import pyrogram
import pytest
import uvicorn
from pyrogram.errors import AuthKeyUnregistered

from bot import main, relay, security
from bot.config import settings
from web import app as web_app_module
from web.app import create_app
from web.routes.events import event_stream


@pytest.fixture(autouse=True)
def _reset_relay():
    relay.mark_ok()
    yield
    relay.mark_ok()


async def _get(app, path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://t") as c:
        return await c.get(path)


async def test_healthz_needs_no_login_and_reveals_nothing(store):
    resp = await _get(create_app(store), "/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "boot": web_app_module.BOOT_ID}
    assert resp.headers["cache-control"] == "no-store"
    assert "set-cookie" not in resp.headers               # no session is created for a probe
    assert resp.headers["x-frame-options"] == "DENY"      # the usual security headers still apply


async def test_healthz_reports_stopping_once_a_shutdown_begins(store):
    app = create_app(store)
    app.state.shutting_down = True
    resp = await _get(app, "/healthz")
    assert resp.status_code == 503 and resp.json()["status"] == "stopping"


def test_boot_id_is_random_and_not_a_secret_value():
    assert len(web_app_module.BOOT_ID) == 16 and int(web_app_module.BOOT_ID, 16) >= 0


async def test_panel_and_healthz_come_up_even_with_an_invalid_relay_session(store, monkeypatch):
    """Startup with a revoked relay session: the bot, the queue AND the web panel still start."""
    await store.create_app_user("admin", security.hash_password("a-long-test-password!"), role="owner")
    monkeypatch.setattr(settings, "user_session", "A" * 350)
    served_apps = []

    async def fake_start(self, *a, **kw):
        if self.name == "tgyt-relay":
            raise AuthKeyUnregistered()
        return self

    async def noop(self, *a, **kw):
        return None

    async def fake_serve(self, *a, **kw):
        served_apps.append(self.config.app)
        await asyncio.Event().wait()   # "serving" until cancelled

    class FakeQueue:
        def __init__(self, *a):
            pass

        async def start(self):
            pass

        async def stop(self):
            pass

    monkeypatch.setattr(pyrogram.Client, "start", fake_start)
    monkeypatch.setattr(pyrogram.Client, "stop", noop)
    monkeypatch.setattr(pyrogram.Client, "send_message", noop)
    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    monkeypatch.setattr(main, "JobQueue", FakeQueue)

    serving = asyncio.create_task(main._serve(store))
    try:
        for _ in range(300):
            if served_apps or serving.done():
                break
            await asyncio.sleep(0.01)
        assert not serving.done(), serving.exception()
        assert served_apps, "the web panel was never started"
        resp = await _get(served_apps[0], "/healthz")
        assert resp.status_code == 200 and resp.json()["status"] == "ok"
        assert not relay.available()
    finally:
        serving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await serving


def test_web_server_shutdown_is_bounded():
    # An open live-progress stream must not hold a restart up until systemd kills the process.
    cfg = main._build_uvicorn_config(object()) if settings.oauth_mode != "loopback" else None
    if cfg is not None:
        assert cfg.timeout_graceful_shutdown == main.WEB_SHUTDOWN_GRACE_S
    assert 1 <= main.WEB_SHUTDOWN_GRACE_S <= 10


async def test_live_progress_stream_ends_when_the_app_starts_stopping(store):
    app = create_app(store)

    class Req:
        def __init__(self):
            self.app = app

        async def is_disconnected(self):
            return False

    chunks = []

    async def consume():
        async for c in event_stream(Req(), store, tick=0.02, max_seconds=30):
            chunks.append(c)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.1)
    app.state.shutting_down = True
    await asyncio.wait_for(task, timeout=2)   # ends promptly instead of running for 30 s
    assert chunks
