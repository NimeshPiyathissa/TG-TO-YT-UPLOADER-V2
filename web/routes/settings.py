"""GET/POST /settings (spec section 6): OAuth client, PROJECT_AUDITED toggle,
defaults, concurrency/chunk overrides, retention, quota, restart button, redacted env view."""
from __future__ import annotations

import asyncio
import os
import signal

from fastapi import APIRouter, Depends, Form, Request

from bot.config import settings as app_settings
from web import auth, envfile
from web.csrf import require_csrf
from web.flash import flash, pop_flashes
from yt.quota import BUCKET_LIMITS

router = APIRouter()


@router.get("/settings")
async def settings_page(request: Request):
    templates = request.app.state.templates
    store = request.app.state.store
    # Stored values win; otherwise show what the env file currently gives.
    db_settings = {
        "default_privacy": app_settings.default_privacy,
        "default_category_id": "",
        "max_concurrent_downloads": app_settings.max_concurrent_downloads,
        "max_concurrent_uploads": app_settings.max_concurrent_uploads,
        "upload_chunk_bytes": app_settings.upload_chunk_bytes,
        "job_retention_hours": app_settings.job_retention_hours,
        **await store.all_settings(),
    }
    quota_summary = await store.quota_summary()
    return templates.TemplateResponse(request, "settings.html", {
        "audited": app_settings.project_audited,
        "db_settings": db_settings,
        "quota_summary": quota_summary,
        "bucket_limits": BUCKET_LIMITS,
        "env_lines": envfile.redacted_env_lines(),
        "flashes": pop_flashes(request),
    })


@router.post("/settings/project-audited")
async def toggle_audited(request: Request, value: str = Form(...), csrf_ok: None = Depends(require_csrf)):
    new_value = "true" if value == "true" else "false"
    ok = envfile.set_env_value("PROJECT_AUDITED", new_value)
    user = auth.current_user(request)
    if ok:
        await request.app.state.store.write_audit("app_user", user["username"] if user else None,
                                                    "settings_changed", target="PROJECT_AUDITED", detail={"value": new_value})
        flash(request, f"PROJECT_AUDITED set to {new_value}. Restart the service for it to take effect.", "success")
    else:
        flash(request, "Couldn't write the env file. Check permissions.", "error")
    return _redirect()


@router.post("/settings/defaults")
async def save_defaults(request: Request, default_privacy: str = Form("private"),
                         default_category_id: str = Form(""), csrf_ok: None = Depends(require_csrf)):
    store = request.app.state.store
    default_category_id = default_category_id.strip()
    if default_privacy not in ("private", "unlisted", "public"):
        flash(request, "Privacy must be private, unlisted, or public.", "error")
        return _redirect()
    if default_category_id and not default_category_id.isdigit():
        flash(request, "Category ID must be a number (e.g. 22) or left blank.", "error")
        return _redirect()
    await store.set_setting("default_privacy", default_privacy)
    await store.set_setting("default_category_id", default_category_id)
    flash(request, "Defaults saved. New uploads will use them.", "success")
    return _redirect()


@router.post("/settings/limits")
async def save_limits(request: Request, max_concurrent_downloads: int = Form(2),
                       max_concurrent_uploads: int = Form(1), upload_chunk_bytes: int = Form(8388608),
                       job_retention_hours: int = Form(24), csrf_ok: None = Depends(require_csrf)):
    store = request.app.state.store
    if (min(max_concurrent_downloads, max_concurrent_uploads, job_retention_hours) < 1
            or upload_chunk_bytes <= 0 or upload_chunk_bytes % 262144 != 0):
        flash(request, "Limits must be at least 1, and the chunk size a multiple of 262144.", "error")
        return _redirect()
    # Stored as an override layer over the env file. `bot.config.apply_db_overrides`
    # copies these onto `settings` at process start, so a change here takes effect
    # on the next `systemctl restart tgyt` rather than live (worker pools aren't
    # hot-reloaded).
    await store.set_setting("max_concurrent_downloads", max_concurrent_downloads)
    await store.set_setting("max_concurrent_uploads", max_concurrent_uploads)
    await store.set_setting("upload_chunk_bytes", upload_chunk_bytes)
    await store.set_setting("job_retention_hours", job_retention_hours)
    flash(request, "Saved. Restart the service for these to take effect.", "success")
    return _redirect()


RESTART_DELAY_SECONDS = 0.5
RESTARTING_PAGE = "/static/restarting.html"


def _under_systemd() -> bool:
    # systemd sets INVOCATION_ID for every unit it starts.
    return bool(os.environ.get("INVOCATION_ID"))


async def _begin_shutdown(app) -> None:
    """Runs only AFTER the response has been sent (Starlette background task), so the request
    that asked for the restart is never cut off. /healthz turns 503 at once; the SIGTERM follows
    shortly and takes the normal clean-shutdown path (same as `systemctl stop`): the job queue
    releases its leases, then the process exits and systemd's Restart=always starts a new one."""
    app.state.shutting_down = True
    _send_sigterm_later(RESTART_DELAY_SECONDS)


def _send_sigterm_later(delay: float) -> None:
    asyncio.get_running_loop().call_later(delay, os.kill, os.getpid(), signal.SIGTERM)


@router.post("/settings/restart")
async def restart_service(request: Request, csrf_ok: None = Depends(require_csrf)):
    from fastapi.responses import RedirectResponse
    from starlette.background import BackgroundTask

    from web.app import BOOT_ID

    user = auth.current_user(request)
    await request.app.state.store.write_audit("app_user", user["username"] if user else None, "service_restart_requested")
    if not _under_systemd():
        flash(request, "This process isn't running as the tgyt system service, so nothing would start it again. Restart it by hand.", "error")
        return _redirect()
    # No sudo: the unit sets NoNewPrivileges (a sudoers rule could never work, and would weaken the
    # sandbox). The "detached step" is systemd itself: we reply first, then exit cleanly, and
    # Restart=always starts a fresh process. The browser goes to a self-contained page that
    # polls /healthz until a NEW process (different boot id) answers, then returns to Settings.
    return RedirectResponse(
        f"{RESTARTING_PAGE}?boot={BOOT_ID}&next=/settings", status_code=303,
        background=BackgroundTask(_begin_shutdown, request.app),
    )


def _redirect():
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/settings", status_code=303)
