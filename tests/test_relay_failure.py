"""A revoked relay session must not crash the bot.

Regression: Telegram revoked the relay account's session, ``user_client.start()`` raised
AUTH_KEY_UNREGISTERED during startup, and the whole service crash-looped (panel 502). Now the bot
and panel keep running without the relay: files over 20 MB are refused, the error is logged, the
dashboard shows a warning, and the owner gets a Telegram message.
"""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import httpx
import pyrogram
import pytest
import uvicorn
from pyrogram.errors import AuthKeyUnregistered

from bot import main, relay, security
from bot.config import settings
from bot.handlers import ingest
from tests.test_premium_emoji import add_channel
from web.app import create_app

SESSION = "A" * 350


@pytest.fixture(autouse=True)
def _reset_relay():
    relay.mark_ok()
    yield
    relay.mark_ok()


async def test_bot_and_panel_keep_running_when_the_relay_login_fails(store, monkeypatch):
    await store.create_app_user("admin", security.hash_password("a-long-test-password!"), role="owner")
    monkeypatch.setattr(settings, "user_session", SESSION)
    monkeypatch.setattr(settings, "relay_chat_id", -1001234567890)
    started, sent, queues = [], [], []

    async def fake_start(self, *a, **kw):
        if self.name == "tgyt-relay":
            raise AuthKeyUnregistered()
        started.append(self.name)
        return self

    async def fake_send_message(self, chat_id, text, **kw):
        sent.append((chat_id, text))

    async def noop(self, *a, **kw):
        return None

    class FakeQueue:
        def __init__(self, bot_client, user_client, store):
            self.user_client = user_client
            queues.append(self)

        async def start(self):
            pass

        async def stop(self):
            pass

    monkeypatch.setattr(pyrogram.Client, "start", fake_start)
    monkeypatch.setattr(pyrogram.Client, "stop", noop)
    monkeypatch.setattr(pyrogram.Client, "send_message", fake_send_message)
    monkeypatch.setattr(uvicorn.Server, "serve", noop)
    monkeypatch.setattr(main, "JobQueue", FakeQueue)

    serving = asyncio.create_task(main._serve(store))
    for _ in range(200):
        if queues or serving.done():
            break
        await asyncio.sleep(0.01)
    try:
        assert not serving.done(), serving.exception()   # still running, not crashed
        assert started == ["tgyt-bot"]
        assert queues and queues[0].user_client is None   # jobs run without the relay
        assert "AuthKeyUnregistered" in relay.login_error() and not relay.available()
        assert len(sent) == 1 and sent[0][0] == settings.owner_tg_id
        assert "Relay session login failed" in sent[0][1] and "sudo tgyt relay" in sent[0][1]
    finally:
        serving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await serving


async def test_large_video_is_refused_while_the_relay_is_down(store, monkeypatch):
    monkeypatch.setattr(settings, "user_session", SESSION)
    relay.mark_failed("AuthKeyUnregistered: revoked")
    await add_channel(store, "UC1", "Main", default=True)
    handlers = []
    app = SimpleNamespace(on_message=lambda flt: lambda fn: handlers.append(fn) or fn)
    ingest.register(app, store, queue=None)
    replies = []

    async def reply(text, **kw):
        replies.append(text)

    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=settings.owner_tg_id, username="owner", first_name="Owner"),
        chat=SimpleNamespace(id=settings.owner_tg_id), reply=reply, document=None,
        video=SimpleNamespace(file_size=50 * 1024 * 1024, file_id="f", file_unique_id="u"),
    )
    await handlers[0](None, msg)
    assert len(replies) == 1 and "can't log in" in replies[0] and "up to 20 MB still work" in replies[0]
    assert await store.list_active_jobs() == []


async def test_dashboard_warns_only_while_the_relay_is_down(store):
    await store.create_app_user("admin", security.hash_password("a-long-test-password!"), role="owner")
    app = create_app(store)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://t") as c:
        login = await c.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login.text).group(1)
        await c.post("/login", data={"csrf_token": token, "username": "admin", "password": "a-long-test-password!"})
        healthy = await c.get("/")
        relay.mark_failed("AuthKeyUnregistered: <revoked>")
        broken = await c.get("/")
    assert healthy.status_code == broken.status_code == 200
    assert "Relay session login failed" not in healthy.text
    assert "Relay session login failed" in broken.text and "sudo tgyt relay" in broken.text
    assert "&lt;revoked&gt;" in broken.text   # escaped, never raw HTML
