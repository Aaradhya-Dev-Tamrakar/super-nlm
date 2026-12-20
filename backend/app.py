"""Super-NLM Hub FastAPI application entrypoint and shared state facade."""

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.calendar_service import calendar_service
from backend.config import (
    DOWNLOADS_DIR,
    FRONTEND_DIR,
    SUPER_NLM_ALLOWED_ORIGINS,
)
from backend.drive_sync_service import drive_sync_service, normalize_folder_target
from backend.fleet_api import router as fleet_router
from backend.http_pool import close_http_clients
from backend.models import (
    AccountProfile,
    Notebook,
    detect_course_info,
)
from backend.nlm.process import shutdown_nlm_executor
from backend.nlm.worker import shutdown_nlm_worker
from backend.nlm_client import (
    auto_share_study_notebooks,
    batch_share_notebooks_to_accounts,
    batch_unshare_accounts_from_fleet,
    check_profile_auth_status,
    delete_cli_profile,
    delete_cli_profiles_batch,
    ensure_notebook_shared,
    fetch_all_notebooks_concurrently,
    fetch_fleet_usage,
    fetch_notebooks_for_profile,
    fetch_profile_usage,
    get_cli_profiles,
    launch_cli_login,
    mirror_nlm_auth_to_repo,
    query_notebook_with_pro_fallback,
    rename_cli_profile,
    synthesize_cross_notebook,
    unshare_account_from_fleet,
)
from backend.notebook_owners import enrich_notebook_owners
from backend.routers import (
    calendar_router,
    folders_router,
    notebooks_router,
    profiles_router,
    scheduler_router,
)
from backend.routers.scheduler import download_file
from backend.scheduler import scheduler
from backend.storage import (
    deduplicate_stored_profiles,
    delete_cached_notebook,
    delete_folder_mapping,
    delete_profile,
    delete_profiles_batch,
    get_cached_notebooks,
    get_folder_mappings,
    get_notebook_sharing_rule,
    get_profile,
    get_profiles,
    get_sharing_rules,
    normalize_email_key,
    remove_profile_from_sharing_rules,
    remove_profiles_from_sharing_rules,
    save_cached_notebooks,
    save_folder_mapping,
    save_notebook_sharing_rule,
    save_profile,
)
from mcp_server.rotator import rotator

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("super_nlm")

_fleet_usage_cache: dict[str, Any] = {
    "data": None,
    "timestamp": 0.0,
}
FLEET_USAGE_CACHE_TTL = 60.0  # seconds

__all__ = [
    "DOWNLOADS_DIR",
    "FLEET_USAGE_CACHE_TTL",
    "app",
    "auto_share_study_notebooks",
    "batch_share_notebooks_to_accounts",
    "batch_unshare_accounts_from_fleet",
    "calendar_service",
    "check_profile_auth_status",
    "deduplicate_stored_profiles",
    "delete_cached_notebook",
    "delete_cli_profile",
    "delete_cli_profiles_batch",
    "delete_folder_mapping",
    "delete_profile",
    "delete_profiles_batch",
    "download_file",
    "drive_sync_service",
    "enrich_notebook_owners",
    "ensure_notebook_shared",
    "fetch_all_notebooks_concurrently",
    "fetch_fleet_usage",
    "fetch_notebooks_for_profile",
    "fetch_profile_usage",
    "get_cached_notebooks",
    "get_cli_profiles",
    "get_folder_mappings",
    "get_notebook_sharing_rule",
    "get_profile",
    "get_profiles",
    "get_sharing_rules",
    "launch_cli_login",
    "mirror_nlm_auth_to_repo",
    "normalize_email_key",
    "normalize_folder_target",
    "query_notebook_with_pro_fallback",
    "remove_profile_from_sharing_rules",
    "remove_profiles_from_sharing_rules",
    "rename_cli_profile",
    "rotator",
    "save_cached_notebooks",
    "save_folder_mapping",
    "save_notebook_sharing_rule",
    "save_profile",
    "scheduler",
    "sync_all_notebooks",
    "sync_profile_notebooks",
    "synthesize_cross_notebook",
    "unshare_account_from_fleet",
    "validate_profile_id",
]


async def _startup_background_sync():
    """Reconcile CLI profile emails and run initial notebook sync without blocking server startup."""
    try:
        await asyncio.to_thread(mirror_nlm_auth_to_repo)
    except Exception as e:
        logger.debug(f"Error mirroring NLM auth on startup: {e}")

    try:
        cli_profiles, profiles = await asyncio.gather(get_cli_profiles(), get_profiles())
        for p in profiles:
            if not p.email and p.id in cli_profiles and cli_profiles[p.id]:
                p.email = cli_profiles[p.id]
                if p.status == "not_logged_in":
                    p.status = "connected"
                await save_profile(p)
    except Exception as e:
        logger.error(f"Error during background profile reconciliation: {e}")

    try:
        dedup_res = await deduplicate_stored_profiles()
        if dedup_res.get("changed"):
            logger.info("Startup deduplication merged %d duplicate profile(s).", dedup_res["removedCount"])
    except Exception as e:
        logger.error(f"Error during startup profile deduplication: {e}")

    try:
        await sync_all_notebooks(auto_share_study=True)
    except Exception as e:
        logger.error(f"Error during startup notebook sync: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing Super-NLM Hub...")
    try:
        asyncio.create_task(_startup_background_sync())
        await scheduler.start()
    except Exception as e:
        logger.error(f"Error during startup initialization: {e}")
    yield
    logger.info("Shutting down Super-NLM Hub...")
    from backend.batch_downloads import downloads

    await downloads.shutdown()
    await scheduler.stop()
    await close_http_clients()
    shutdown_nlm_worker()
    shutdown_nlm_executor(wait=False)


app = FastAPI(
    title="Super-Gemini Notebook",
    lifespan=lifespan,
)

app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=SUPER_NLM_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(fleet_router)
app.include_router(profiles_router)
app.include_router(notebooks_router)
app.include_router(folders_router)
app.include_router(calendar_router)
app.include_router(scheduler_router)


def validate_profile_id(pid: str) -> str:
    cleaned = pid.strip().lower().replace(" ", "-")
    if not re.match(r"^[a-zA-Z0-9_\-]{1,64}$", cleaned):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid profile ID '{pid}'. Must be 1-64 alphanumeric characters, dashes, or underscores.",
        )
    return cleaned


def _invalidate_fleet_usage_cache() -> None:
    _fleet_usage_cache["data"] = None
    _fleet_usage_cache["timestamp"] = 0.0


async def _watch_cli_login(profile_id: str, proc) -> None:
    """Wait for the spawned CLI login process to exit, then verify auth, sync notebooks, and persist status."""
    try:
        if proc is not None:
            await asyncio.to_thread(proc.wait, timeout=300)
    except Exception as e:
        logger.warning(f"CLI login watcher for '{profile_id}' ended early: {e}")
    try:
        profile = await get_profile(profile_id)
        if not profile:
            return
        if profile.status == "connected":
            # Already verified and synced by active polling or focus reconciliation.
            await asyncio.to_thread(mirror_nlm_auth_to_repo, profile.id)
            return
        await check_profile_auth_status(profile)
        await asyncio.to_thread(mirror_nlm_auth_to_repo, profile.id)
        if not profile.email:
            cli_profiles = await get_cli_profiles()
            if cli_profiles.get(profile.id):
                profile.email = cli_profiles[profile.id]
        await save_profile(profile)
        _invalidate_fleet_usage_cache()
        if profile.status == "connected":
            try:
                await sync_profile_notebooks(profile, auto_share_study=True)
            except Exception as sync_err:
                logger.warning(f"Post-login notebook sync failed for '{profile_id}': {sync_err}")
    except Exception as e:
        logger.warning(f"Post-login auth check failed for '{profile_id}': {e}")


async def sync_profile_notebooks(profile: AccountProfile, auto_share_study: bool = True) -> list[Notebook]:
    """Fetch, enrich, and merge notebooks for a single profile into the cached store."""
    profile_notebooks = await fetch_notebooks_for_profile(profile)
    now_iso = datetime.now(timezone.utc).isoformat()
    profile.lastAuthCheck = now_iso
    profile.status = "connected"
    profile.notebookCount = len(profile_notebooks)
    profile.lastError = None
    await save_profile(profile)

    cached = await get_cached_notebooks()
    other_notebooks = [n for n in cached if n.profileId != profile.id]
    merged = other_notebooks + profile_notebooks
    merged = await enrich_notebook_owners(merged, cached)
    for n in merged:
        is_study, course_code, cat = detect_course_info(n.title, n.id)
        n.is_study = is_study
        n.course_code = course_code
        n.category = cat
    merged.sort(key=lambda n: n.updated_at or "", reverse=True)
    await save_cached_notebooks(merged)
    _invalidate_fleet_usage_cache()

    if auto_share_study:
        try:
            asyncio.create_task(auto_share_study_notebooks(merged))
        except Exception as e:
            logger.warning(f"Could not trigger background auto-share of study notebooks: {e}")

    return [n for n in merged if n.profileId == profile.id]


async def sync_all_notebooks(auto_share_study: bool = True) -> list[Notebook]:
    """Helper to sync all notebooks across all profiles concurrently and auto-share study courses."""
    profiles = await get_profiles()
    cached = await get_cached_notebooks()
    result = await fetch_all_notebooks_concurrently(profiles, fallback_cached=cached)
    notebooks = await enrich_notebook_owners(result["notebooks"], cached)
    for n in notebooks:
        is_study, course_code, cat = detect_course_info(n.title, n.id)
        n.is_study = is_study
        n.course_code = course_code
        n.category = cat
    for p in profiles:
        await save_profile(p)
    await save_cached_notebooks(notebooks)
    _invalidate_fleet_usage_cache()

    if auto_share_study:
        try:
            asyncio.create_task(auto_share_study_notebooks(notebooks))
        except Exception as e:
            logger.warning(f"Could not trigger background auto-share of study notebooks: {e}")

    return notebooks


# ----------------- STATIC FRONTEND -----------------

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return Response(status_code=204)

    @app.get("/")
    async def serve_index():
        return FileResponse(FRONTEND_DIR / "index.html")
