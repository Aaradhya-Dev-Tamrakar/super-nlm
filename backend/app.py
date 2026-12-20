import asyncio
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, ORJSONResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.auth import verify_api_access
from backend.calendar_service import calendar_service
from backend.config import (
    DOWNLOADS_DIR,
    FRONTEND_DIR,
    SUPER_NLM_ALLOWED_ORIGINS,
    SUPER_NLM_FLEET_CONCURRENCY,
)
from backend.drive_sync_service import drive_sync_service, normalize_folder_target
from backend.fleet_api import router as fleet_router
from backend.http_pool import close_http_clients
from backend.models import (
    AccountProfile,
    BatchScheduleRequest,
    BatchScheduleResponse,
    BatchShareRequest,
    CalendarAgendaResponse,
    CrossQueryRequest,
    FleetUsageResponse,
    FolderMapping,
    FolderMappingCreateRequest,
    FolderStatusResponse,
    FolderSyncRequest,
    FolderSyncResponse,
    Notebook,
    NotebookSharingRule,
    ProfileBatchDeleteRequest,
    ProfileCreateRequest,
    ProfileUpdateRequest,
    ProfileUsage,
    QueryRequest,
    ScheduledJob,
    SchedulerStatusResponse,
    SingleScheduleRequest,
    detect_course_info,
)
from backend.nlm.process import shutdown_nlm_executor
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
        # Run non-critical startup sync/reconciliation in parallel without blocking readiness
        asyncio.create_task(_startup_background_sync())
        # Start the background job scheduler daemon
        await scheduler.start()
    except Exception as e:
        logger.error(f"Error during startup initialization: {e}")
    yield
    logger.info("Shutting down Super-NLM Hub...")
    from backend.batch_downloads import downloads
    await downloads.shutdown()
    await scheduler.stop()
    await close_http_clients()
    shutdown_nlm_executor(wait=False)

app = FastAPI(
    title="Super-Gemini Notebook",
    lifespan=lifespan,
    default_response_class=ORJSONResponse,
)
app.include_router(fleet_router)


def validate_profile_id(pid: str) -> str:
    cleaned = pid.strip().lower().replace(" ", "-")
    if not re.match(r'^[a-zA-Z0-9_\-]{1,64}$', cleaned):
        raise HTTPException(status_code=400, detail=f"Invalid profile ID '{pid}'. Must be 1-64 alphanumeric characters, dashes, or underscores.")
    return cleaned

app.add_middleware(GZipMiddleware, minimum_size=1024)
# Allow CORS for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=SUPER_NLM_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _invalidate_fleet_usage_cache() -> None:
    _fleet_usage_cache["data"] = None
    _fleet_usage_cache["timestamp"] = 0.0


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
            # Asynchronously auto-share all detected study course notebooks across all profiles
            asyncio.create_task(auto_share_study_notebooks(notebooks))
        except Exception as e:
            logger.warning(f"Could not trigger background auto-share of study notebooks: {e}")

    return notebooks

# ----------------- PROFILES API -----------------

@app.get("/api/profiles", response_model=list[AccountProfile])
async def list_profiles(_auth: bool = Depends(verify_api_access)):
    profiles = await get_profiles()
    if any(not p.email for p in profiles):
        cli_profiles = await get_cli_profiles()
        for p in profiles:
            if not p.email and p.id in cli_profiles and cli_profiles[p.id]:
                p.email = cli_profiles[p.id]
    return profiles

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

@app.post("/api/profiles", response_model=AccountProfile)
async def create_profile(req: ProfileCreateRequest, launch_login: bool = True, _auth: bool = Depends(verify_api_access)):
    clean_id = validate_profile_id(req.id)
    existing = await get_profile(clean_id)
    if existing:
        raise HTTPException(status_code=400, detail=f"Profile '{clean_id}' already exists")

    email_clean = req.email.strip() if req.email else ""
    email_key = normalize_email_key(email_clean)
    if email_key:
        all_profiles = await get_profiles()
        dup = next((p for p in all_profiles if normalize_email_key(p.email) == email_key), None)
        if dup:
            raise HTTPException(
                status_code=409,
                detail=f"An account for '{email_clean}' already exists under profile '{dup.id}'.",
            )

    profile = AccountProfile(
        id=clean_id,
        displayName=req.displayName.strip(),
        email=email_clean,
        tier=req.tier,
        color=req.color or "#6366f1",
        icon=req.icon or "book-open",
        isDefaultPro=bool(req.isDefaultPro),
        receiveAutoShare=True if req.receiveAutoShare is None else bool(req.receiveAutoShare),
        status="checking" if launch_login else "not_logged_in"
    )
    await save_profile(profile)

    if launch_login:
        proc = launch_cli_login(profile.id, clear=True)
        asyncio.create_task(_watch_cli_login(profile.id, proc))

    return profile

@app.put("/api/profiles/{profile_id}", response_model=AccountProfile)
async def update_profile(profile_id: str, req: ProfileUpdateRequest, _auth: bool = Depends(verify_api_access)):
    clean_id = validate_profile_id(profile_id)
    profile = await get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    target_id = clean_id
    if req.newId and req.newId.strip():
        new_clean_id = validate_profile_id(req.newId)
        if new_clean_id != clean_id:
            existing_target = await get_profile(new_clean_id)
            if existing_target:
                raise HTTPException(status_code=400, detail=f"Profile key '{new_clean_id}' already exists")

            # 1. Rename CLI profile if supported
            try:
                await rename_cli_profile(clean_id, new_clean_id)
            except Exception as e:
                logger.warning(f"Failed to rename CLI profile {clean_id} -> {new_clean_id}: {e}")

            # 2. Rename physical directory in ~/.notebooklm-mcp-cli/profiles if it exists
            try:
                p_dir = Path.home() / ".notebooklm-mcp-cli" / "profiles"
                old_dir = p_dir / clean_id
                new_dir = p_dir / new_clean_id
                if old_dir.exists() and not new_dir.exists():
                    old_dir.rename(new_dir)
            except Exception as e:
                logger.warning(f"Failed to rename profile directory {clean_id} -> {new_clean_id}: {e}")

            profile.id = new_clean_id
            target_id = new_clean_id

    if req.displayName is not None:
        profile.displayName = req.displayName.strip()
    if req.email is not None:
        next_email = req.email.strip()
        next_key = normalize_email_key(next_email)
        if next_key:
            all_profiles = await get_profiles()
            dup = next(
                (p for p in all_profiles if p.id not in {clean_id, target_id} and normalize_email_key(p.email) == next_key),
                None,
            )
            if dup:
                raise HTTPException(
                    status_code=409,
                    detail=f"An account for '{next_email}' already exists under profile '{dup.id}'.",
                )
        profile.email = next_email
    if req.tier is not None:
        profile.tier = req.tier
        if req.tier == "standard" and req.isDefaultPro is None and profile.isDefaultPro:
            profile.isDefaultPro = False
    if req.color is not None:
        profile.color = req.color
    if req.icon is not None:
        profile.icon = req.icon
    if req.receiveAutoShare is not None:
        profile.receiveAutoShare = req.receiveAutoShare
    if req.isDefaultPro is not None:
        profile.isDefaultPro = req.isDefaultPro
        if req.isDefaultPro:
            profile.tier = "pro"

    await save_profile(profile, old_id=clean_id if target_id != clean_id else None)

    # Synchronize cached notebooks metadata with updated profile
    try:
        cached_notebooks = await get_cached_notebooks()
        updated_any = False
        for n in cached_notebooks:
            if n.profileId == clean_id:
                n.profileId = target_id
                n.profileName = profile.displayName
                n.profileEmail = profile.email
                n.tier = profile.tier
                n.color = profile.color
                updated_any = True
        if updated_any:
            await save_cached_notebooks(cached_notebooks)
    except Exception as e:
        logger.warning(f"Failed to update cached notebook metadata for profile {clean_id}: {e}")

    return profile

@app.delete("/api/profiles/{profile_id}")
async def remove_profile(
    profile_id: str,
    unshare: bool = True,
    _auth: bool = Depends(verify_api_access),
):
    clean_id = validate_profile_id(profile_id)
    profile = await get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    if unshare and profile.email:
        try:
            unshare_summary = await unshare_account_from_fleet(clean_id, profile.email)
        except Exception as e:
            logger.warning(f"Failed to unshare fleet notebooks for '{clean_id}': {e}")
            unshare_summary = {
                "success": False,
                "profileId": clean_id,
                "targetEmail": profile.email,
                "unshared": 0,
                "skippedOwner": 0,
                "skippedNotShared": 0,
                "failed": 1,
                "results": [],
                "error": str(e),
            }
    else:
        unshare_summary = {
            "success": True,
            "profileId": clean_id,
            "targetEmail": profile.email,
            "unshared": 0,
            "skippedOwner": 0,
            "skippedNotShared": 0,
            "failed": 0,
            "results": [],
        }

    await delete_profile(clean_id)
    try:
        await delete_cli_profile(clean_id)
    except Exception as e:
        logger.warning(f"Failed to delete CLI profile: {e}")

    await remove_profile_from_sharing_rules(clean_id)

    # Remove cached notebooks belonging to this profile and strip its email from remaining sharedWith lists
    notebooks = await get_cached_notebooks()
    email_lower = (profile.email or "").strip().lower()
    filtered = []
    for n in notebooks:
        if n.profileId == clean_id:
            continue
        if email_lower and isinstance(getattr(n, "sharedWith", None), list):
            n.sharedWith = [
                c for c in n.sharedWith
                if not (isinstance(c, dict) and (c.get("email") or "").strip().lower() == email_lower)
            ]
        filtered.append(n)
    await save_cached_notebooks(filtered)
    _invalidate_fleet_usage_cache()

    return {
        "success": True,
        "message": f"Profile '{clean_id}' removed",
        "unshareSummary": unshare_summary,
    }


_batch_delete_unshare_jobs: dict[str, dict[str, Any]] = {}
_MAX_BATCH_DELETE_JOBS = 50


def _record_batch_delete_job(job_id: str, payload: dict[str, Any]) -> None:
    _batch_delete_unshare_jobs[job_id] = payload
    while len(_batch_delete_unshare_jobs) > _MAX_BATCH_DELETE_JOBS:
        oldest_key = next(iter(_batch_delete_unshare_jobs))
        _batch_delete_unshare_jobs.pop(oldest_key, None)


async def _run_bg_batch_unshare(
    job_id: str,
    leaving_pairs: list[tuple[str, str]],
    profiles_snapshot: list[AccountProfile],
    notebooks_snapshot: list[Notebook],
) -> None:
    try:
        summary = await batch_unshare_accounts_from_fleet(
            leaving_pairs,
            profiles_snapshot=profiles_snapshot,
            cached_notebooks_snapshot=notebooks_snapshot,
        )
        _record_batch_delete_job(
            job_id,
            {
                "jobId": job_id,
                "status": "completed",
                "profileIds": [pid for pid, _ in leaving_pairs],
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "unshareSummary": summary,
            },
        )
    except Exception as exc:
        logger.warning(f"Background batch unshare job {job_id} failed: {exc}")
        _record_batch_delete_job(
            job_id,
            {
                "jobId": job_id,
                "status": "failed",
                "profileIds": [pid for pid, _ in leaving_pairs],
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "error": str(exc),
            },
        )


@app.get("/api/profiles/batch-delete/{job_id}")
async def get_batch_delete_job_status(job_id: str, _auth: bool = Depends(verify_api_access)):
    job = _batch_delete_unshare_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Batch delete unshare job not found")
    return job


@app.post("/api/profiles/batch-delete")
async def batch_delete_profiles(
    req: ProfileBatchDeleteRequest,
    _auth: bool = Depends(verify_api_access),
):
    clean_ids = list(dict.fromkeys(validate_profile_id(pid) for pid in req.profileIds))
    target_set = set(clean_ids)

    all_profiles, all_notebooks = await asyncio.gather(get_profiles(), get_cached_notebooks())
    found_profiles = [p for p in all_profiles if p.id in target_set]
    found_ids = [p.id for p in found_profiles]
    found_set = set(found_ids)
    missing_ids = [pid for pid in clean_ids if pid not in found_set]

    if not found_profiles:
        raise HTTPException(status_code=404, detail="No matching profiles found")

    leaving_emails = {
        (p.email or "").strip().lower()
        for p in found_profiles
        if p.email and p.email.strip()
    }

    removed_ids = await delete_profiles_batch(found_ids)
    await remove_profiles_from_sharing_rules(found_ids)

    filtered_notebooks: list[Notebook] = []
    for n in all_notebooks:
        if n.profileId in found_set:
            continue
        if leaving_emails and isinstance(getattr(n, "sharedWith", None), list):
            updated_nb = n.model_copy(deep=False)
            updated_nb.sharedWith = [
                c
                for c in n.sharedWith
                if not (isinstance(c, dict) and (c.get("email") or "").strip().lower() in leaving_emails)
            ]
            filtered_notebooks.append(updated_nb)
        else:
            filtered_notebooks.append(n)
    await save_cached_notebooks(filtered_notebooks)
    _invalidate_fleet_usage_cache()

    cli_results = await delete_cli_profiles_batch(found_ids)

    leaving_pairs = [(p.id, p.email) for p in found_profiles if p.email and p.email.strip()]
    unshare_status = "skipped"
    unshare_job_id: str | None = None
    unshare_summary: dict[str, Any] | None = None

    if req.unshare and leaving_pairs:
        if req.backgroundUnshare:
            unshare_job_id = str(uuid.uuid4())
            unshare_status = "running"
            _record_batch_delete_job(
                unshare_job_id,
                {
                    "jobId": unshare_job_id,
                    "status": "running",
                    "profileIds": [pid for pid, _ in leaving_pairs],
                    "updatedAt": datetime.now(timezone.utc).isoformat(),
                    "unshareSummary": None,
                },
            )
            asyncio.create_task(
                _run_bg_batch_unshare(unshare_job_id, leaving_pairs, all_profiles, all_notebooks)
            )
        else:
            unshare_status = "completed"
            unshare_summary = await batch_unshare_accounts_from_fleet(
                leaving_pairs,
                profiles_snapshot=all_profiles,
                cached_notebooks_snapshot=all_notebooks,
            )

    return {
        "success": True,
        "removedIds": removed_ids,
        "missingIds": missing_ids,
        "cliResults": cli_results,
        "unshareStatus": unshare_status,
        "unshareJobId": unshare_job_id,
        "unshareSummary": unshare_summary,
    }

@app.post("/api/profiles/{profile_id}/login")
async def trigger_profile_login(profile_id: str, clear: bool = False, _auth: bool = Depends(verify_api_access)):
    clean_id = validate_profile_id(profile_id)
    profile = await get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    profile.status = "checking"
    profile.lastError = None
    await save_profile(profile)
    proc = launch_cli_login(profile.id, clear=clear)
    asyncio.create_task(_watch_cli_login(profile.id, proc))
    return {"success": True, "message": f"Login window launched for '{profile.id}'"}

@app.get("/api/profiles/health")
async def get_profiles_health(_auth: bool = Depends(verify_api_access)):
    """
    Returns summary of authentication and connectivity health across all account profiles.
    """
    profiles = await get_profiles()
    expired = [p for p in profiles if p.status in ("expired", "not_logged_in")]
    connected = [p for p in profiles if p.status == "connected"]
    
    return {
        "healthy": len(expired) == 0,
        "totalProfiles": len(profiles),
        "connectedCount": len(connected),
        "expiredCount": len(expired),
        "expiredProfiles": [
            {
                "id": p.id,
                "displayName": p.displayName,
                "email": p.email,
                "status": p.status,
                "lastError": p.lastError,
                "lastAuthCheck": p.lastAuthCheck
            }
            for p in expired
        ],
        "profiles": profiles
    }

@app.post("/api/profiles/reconcile")
async def reconcile_profiles(_auth: bool = Depends(verify_api_access)):
    """
    Reconcile stored profiles with active CLI profiles (including external `nlm login` sessions),
    promote newly authenticated profiles to connected, and sync their notebooks.
    """
    cli_profiles, profiles = await asyncio.gather(get_cli_profiles(), get_profiles())
    existing_by_id = {p.id: p for p in profiles}
    newly_connected: list[AccountProfile] = []
    changed = False
    sem = asyncio.Semaphore(max(1, SUPER_NLM_FLEET_CONCURRENCY))

    async def _check_existing(p: AccountProfile) -> bool:
        cli_email = cli_profiles[p.id]
        p_changed = False
        local_changed = False
        if not p.email and cli_email:
            p.email = cli_email
            p_changed = True
            local_changed = True
        if p.status in ("checking", "expired", "not_logged_in"):
            prev_status = p.status
            async with sem:
                await check_profile_auth_status(p)
            if p.status != prev_status:
                local_changed = True
            await save_profile(p)
            if p.status == "connected":
                newly_connected.append(p)
        elif p_changed:
            await save_profile(p)
        return local_changed

    existing_to_check = [p for p in profiles if p.id in cli_profiles]
    if existing_to_check:
        existing_results = await asyncio.gather(*(_check_existing(p) for p in existing_to_check))
        if any(existing_results):
            changed = True

    # Discover any brand-new CLI profiles not yet registered in Super-NLM (deduped by canonical email)
    existing_by_email = {
        normalize_email_key(p.email): p
        for p in profiles
        if normalize_email_key(p.email)
    }
    candidates: list[AccountProfile] = []
    for cli_id, cli_email in cli_profiles.items():
        if cli_id not in existing_by_id:
            cli_email_key = normalize_email_key(cli_email or "")
            if cli_email_key and cli_email_key in existing_by_email:
                continue
            try:
                clean_id = validate_profile_id(cli_id)
            except HTTPException:
                continue
            candidates.append(
                AccountProfile(
                    id=clean_id,
                    displayName=clean_id,
                    email=cli_email or "",
                    tier="standard",
                    color="#6366f1",
                    icon="book-open",
                    isDefaultPro=False,
                    status="checking",
                )
            )

    if candidates:
        async def _probe_candidate(new_profile: AccountProfile) -> AccountProfile:
            async with sem:
                await check_profile_auth_status(new_profile)
            return new_profile

        probed = await asyncio.gather(*(_probe_candidate(c) for c in candidates))
        for new_profile in probed:
            if new_profile.status == "connected":
                new_key = normalize_email_key(new_profile.email)
                if new_key and new_key in existing_by_email:
                    continue
                await save_profile(new_profile)
                if new_key:
                    existing_by_email[new_key] = new_profile
                newly_connected.append(new_profile)
                changed = True

    dedup_summary = await deduplicate_stored_profiles()
    if dedup_summary.get("changed"):
        changed = True

    if newly_connected:
        _invalidate_fleet_usage_cache()

        async def _sync_one(p: AccountProfile) -> None:
            async with sem:
                try:
                    await sync_profile_notebooks(p, auto_share_study=True)
                except Exception as sync_err:
                    logger.warning(f"Reconcile notebook sync failed for '{p.id}': {sync_err}")

        await asyncio.gather(*(_sync_one(p) for p in newly_connected))
    elif changed:
        _invalidate_fleet_usage_cache()

    return {
        "changed": changed,
        "newly_connected": [p.id for p in newly_connected],
        "deduplicated": dedup_summary,
        "profiles": await get_profiles(),
    }


@app.post("/api/profiles/deduplicate")
async def deduplicate_profiles_endpoint(_auth: bool = Depends(verify_api_access)):
    """Deduplicates stored profiles using normalized email (Gmail-aware) as primary key."""
    summary = await deduplicate_stored_profiles()
    if summary.get("changed"):
        _invalidate_fleet_usage_cache()
    return summary


@app.post("/api/profiles/{profile_id}/check-auth")
async def check_single_profile_auth(profile_id: str, _auth: bool = Depends(verify_api_access)):
    """
    Probes authentication status for a specific profile, updates storage, and returns diagnostic results.
    """
    clean_id = validate_profile_id(profile_id)
    profile = await get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{clean_id}' not found")

    prev_status = profile.status
    res = await check_profile_auth_status(profile)
    await save_profile(profile)
    if profile.status != prev_status or res.get("is_valid"):
        _invalidate_fleet_usage_cache()
    return res


@app.post("/api/profiles/{profile_id}/sync")
async def sync_single_profile(profile_id: str, _auth: bool = Depends(verify_api_access)):
    """
    Syncs notebooks for a single profile and merges them into the cached notebook store.
    """
    clean_id = validate_profile_id(profile_id)
    profile = await get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{clean_id}' not found")

    try:
        synced = await sync_profile_notebooks(profile, auto_share_study=True)
        return {
            "success": True,
            "profile_id": profile.id,
            "notebook_count": len(synced),
            "notebooks": synced,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to sync profile '{clean_id}': {e}") from e

# ----------------- USAGE & QUOTA LIMITS API -----------------

_fleet_usage_cache: dict[str, Any] = {
    "data": None,
    "timestamp": 0.0
}
FLEET_USAGE_CACHE_TTL = 60.0  # seconds

@app.get("/api/usage", response_model=FleetUsageResponse)
async def get_fleet_usage(force_refresh: bool = Query(False, description="Force bypass cache and query nlm directly"), _auth: bool = Depends(verify_api_access)):
    """
    Returns plan usage and quota limits across all registered Google accounts.
    Uses an in-memory 60s cache unless force_refresh is True.
    """
    now = time.time()
    if not force_refresh and _fleet_usage_cache["data"] and (now - _fleet_usage_cache["timestamp"] < FLEET_USAGE_CACHE_TTL):
        return _fleet_usage_cache["data"]

    profiles = await get_profiles()
    fleet_response = await fetch_fleet_usage(profiles)
    _fleet_usage_cache["data"] = fleet_response
    _fleet_usage_cache["timestamp"] = now
    return fleet_response

@app.get("/api/profiles/{profile_id}/usage", response_model=ProfileUsage)
async def get_single_profile_usage(profile_id: str, _auth: bool = Depends(verify_api_access)):
    """
    Fetches real-time usage limits for a specific Google account profile.
    Also updates the profile in the cached fleet summary if present.
    """
    clean_id = validate_profile_id(profile_id)
    profile = await get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{clean_id}' not found")

    usage = await fetch_profile_usage(profile)

    if _fleet_usage_cache["data"] and hasattr(_fleet_usage_cache["data"], "profiles"):
        updated_profiles = []
        for p in _fleet_usage_cache["data"].profiles:
            if p.profile_id == clean_id:
                updated_profiles.append(usage)
            else:
                updated_profiles.append(p)
        _fleet_usage_cache["data"].profiles = updated_profiles

    return usage

# ----------------- NOTEBOOKS API -----------------

@app.get("/api/notebooks", response_model=list[Notebook])
async def list_notebooks(
    search: str | None = Query(None),
    profile_id: str | None = Query(None),
    tier: str | None = Query(None),
    category: str | None = Query(None),
    _auth: bool = Depends(verify_api_access)
):
    notebooks = await get_cached_notebooks()

    # Enrich notebooks with study/course metadata
    for n in notebooks:
        is_study, course_code, cat = detect_course_info(n.title, n.id)
        n.is_study = is_study
        n.course_code = course_code
        n.category = cat

    if category and category.lower() != "all":
        cat_lower = category.lower().strip()
        if cat_lower in ("study", "courses", "course"):
            notebooks = [n for n in notebooks if n.is_study]
        elif cat_lower in ("projects", "project", "other"):
            notebooks = [n for n in notebooks if not n.is_study]

    if profile_id and profile_id != "all":
        notebooks = [n for n in notebooks if n.profileId == profile_id]

    if tier and tier != "all":
        notebooks = [n for n in notebooks if n.tier == tier]

    if search:
        s = search.lower().strip()
        notebooks = [
            n for n in notebooks
            if s in n.title.lower() or s in n.profileName.lower() or s in n.profileEmail.lower() or (n.course_code and s in n.course_code.lower())
        ]

    return notebooks

@app.post("/api/notebooks/sync", response_model=list[Notebook])
async def sync_notebooks(_auth: bool = Depends(verify_api_access)):
    notebooks = await sync_all_notebooks()
    return notebooks

@app.post("/api/notebooks/batch-share")
async def batch_share_endpoint(req: BatchShareRequest, background_tasks: BackgroundTasks, _auth: bool = Depends(verify_api_access)):
    """
    Batch shares multiple notebooks across target Google accounts.
    If targetProfileIds is omitted, shares with all other registered accounts.
    """
    res = await batch_share_notebooks_to_accounts(
        notebook_ids=req.notebookIds,
        target_profile_ids=req.targetProfileIds,
        role=req.role
    )
    if req.autoSync:
        background_tasks.add_task(sync_all_notebooks, False)
    return res

@app.post("/api/notebooks/auto-share-study")
async def auto_share_study_endpoint(background_tasks: BackgroundTasks, role: str = Query("editor", description="Role to grant: editor or viewer"), _auth: bool = Depends(verify_api_access)):
    """
    Automatically detects all Study / Course notebooks and shares them
    across all configured Google accounts as editor/viewer.
    """
    cached = await get_cached_notebooks()
    res = await auto_share_study_notebooks(cached, role=role)
    background_tasks.add_task(sync_all_notebooks, False)
    return res

@app.get("/api/sharing-rules", response_model=dict[str, NotebookSharingRule])
async def list_sharing_rules(_auth: bool = Depends(verify_api_access)):
    """Returns per-notebook auto-share exclusion rules."""
    return await get_sharing_rules()

@app.get("/api/notebooks/{notebook_id}/sharing-rules", response_model=NotebookSharingRule)
async def read_notebook_sharing_rule(notebook_id: str, _auth: bool = Depends(verify_api_access)):
    """Returns the auto-share exclusion rule for a specific notebook."""
    return await get_notebook_sharing_rule(notebook_id)

@app.put("/api/notebooks/{notebook_id}/sharing-rules", response_model=NotebookSharingRule)
async def write_notebook_sharing_rule(
    notebook_id: str,
    rule: NotebookSharingRule,
    _auth: bool = Depends(verify_api_access)
):
    """Updates auto-share exclusion rules for a notebook without affecting manual shares."""
    rule.notebook_id = notebook_id
    await save_notebook_sharing_rule(rule)
    return rule

@app.delete("/api/notebooks/{notebook_id}")
async def delete_notebook_from_cache(notebook_id: str, _auth: bool = Depends(verify_api_access)):
    """
    Deletes/purges a notebook from the local fleet cache across all profiles.
    """
    removed_count = await delete_cached_notebook(notebook_id)
    return {
        "success": True,
        "notebook_id": notebook_id,
        "removed_count": removed_count,
        "message": f"Successfully deleted notebook {notebook_id} from local cache ({removed_count} profile instances removed)."
    }

# ----------------- HYBRID FOLDER MAPPING & SYNC API -----------------

@app.get("/api/folders/mappings", response_model=dict[str, FolderMapping])
async def list_all_folder_mappings(_auth: bool = Depends(verify_api_access)):
    """Returns all active folder-to-notebook mappings for dashboard badge rendering."""
    return await get_folder_mappings()

@app.get("/api/notebooks/{notebook_id}/folder", response_model=FolderStatusResponse)
async def get_notebook_folder_status(notebook_id: str, _auth: bool = Depends(verify_api_access)):
    """
    Returns the mapped folder status, diffed file list (ingested, new, stale, unsupported),
    and NotebookLM 300-source Pro capacity gauge.
    """
    return await drive_sync_service.get_folder_status(notebook_id)

@app.post("/api/notebooks/{notebook_id}/folder", response_model=FolderStatusResponse)
async def set_notebook_folder_mapping(notebook_id: str, req: FolderMappingCreateRequest, _auth: bool = Depends(verify_api_access)):
    """
    Maps a local directory or Google Drive Web Folder URL/ID to a notebook.
    Automatically identifies folder type and performs initial status scan.
    """
    folder_type, target = normalize_folder_target(req.target_path)
    if req.folder_type:
        folder_type = req.folder_type

    mapping = FolderMapping(
        notebook_id=notebook_id,
        folder_type=folder_type,
        target_path=target,
        display_name=req.display_name.strip() if req.display_name else Path(target).name,
        auto_sync=bool(req.auto_sync),
        recursive=bool(req.recursive),
        last_scanned=datetime.now(timezone.utc).isoformat()
    )
    await save_folder_mapping(mapping)
    return await drive_sync_service.get_folder_status(notebook_id)

@app.delete("/api/notebooks/{notebook_id}/folder")
async def remove_notebook_folder_mapping(notebook_id: str, _auth: bool = Depends(verify_api_access)):
    """Unlinks the mapped folder from the specified notebook."""
    deleted = await delete_folder_mapping(notebook_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="No folder mapping found for this notebook.")
    return {"success": True, "notebook_id": notebook_id, "message": "Folder unlinked successfully."}

@app.post("/api/notebooks/{notebook_id}/folder/sync", response_model=FolderSyncResponse)
async def sync_notebook_folder(notebook_id: str, req: FolderSyncRequest, _auth: bool = Depends(verify_api_access)):
    """
    Executes sequential ingestion of new folder files and refreshes stale Drive sources.
    Uses 1.5s delay between file uploads to protect against quota bursts.
    """
    return await drive_sync_service.sync_folder(
        notebook_id=notebook_id,
        action=req.action,
        selected_files=req.selected_files
    )

# ----------------- QUERY & SYNTHESIS API -----------------

@app.post("/api/query")
async def ask_notebook(req: QueryRequest, _auth: bool = Depends(verify_api_access)):
    profile = await get_profile(req.profileId)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{req.profileId}' not found")

    # Locate the active default Pro profile for fallback
    pro_profile_id = None
    pro_email = None
    profiles = await get_profiles()
    for p in profiles:
        if p.isDefaultPro:
            pro_profile_id = p.id
            pro_email = p.email
            break

    # If the executing profile is not among the profiles known to have this notebook, auto-share
    cached_notebooks = await get_cached_notebooks()
    accessible_profiles = [n.profileId for n in cached_notebooks if n.id == req.notebookId]
    if accessible_profiles and req.profileId not in accessible_profiles:
        source_profile_id = accessible_profiles[0]
        if profile.email:
            try:
                logger.info(f"Auto-sharing notebook {req.notebookId} from '{source_profile_id}' with '{profile.email}' for query execution")
                await ensure_notebook_shared(req.notebookId, source_profile_id, profile.email)
            except Exception as e:
                logger.warning(f"Failed to auto-share notebook {req.notebookId} with {profile.email}: {e}")

    res = await query_notebook_with_pro_fallback(
        profile_id=req.profileId,
        notebook_id=req.notebookId,
        question=req.question,
        conversation_id=req.conversationId,
        pro_profile_id=pro_profile_id,
        pro_email=pro_email
    )
    res["executedProfileId"] = req.profileId
    return res

@app.post("/api/cross-query")
async def ask_cross_notebook(req: CrossQueryRequest, _auth: bool = Depends(verify_api_access)):
    if not req.notebooks:
        raise HTTPException(status_code=400, detail="At least one notebook must be selected")

    # Determine synthesizer profile (default to the pro profile)
    synthesizer = req.synthesizerProfileId
    if not synthesizer:
        profiles = await get_profiles()
        for p in profiles:
            if p.isDefaultPro:
                synthesizer = p.id
                break
        if not synthesizer and profiles:
            synthesizer = profiles[0].id

    res = await synthesize_cross_notebook(req.notebooks, req.question, synthesizer)
    return res

@app.get("/api/rotation/status")
async def get_rotation_diagnostics(_auth: bool = Depends(verify_api_access)):
    """Returns current query counter, per-profile statistics, and cooldown status."""
    return await rotator.get_status()

@app.get("/api/fleet/health")
async def get_fleet_health(_auth: bool = Depends(verify_api_access)):
    """Returns proactive health, auth verification, and cooldown diagnostics across all fleet nodes."""
    return await rotator.check_all_profiles_health()

@app.get("/api/fleet/metrics")
async def get_fleet_metrics(_auth: bool = Depends(verify_api_access)):
    """Returns real-time fleet utilization, in-flight concurrency, and Pro capacity metrics."""
    status = await rotator.get_status()
    total_nodes = status.get("total_profiles_in_pool", 0)
    total_inflight = status.get("total_inflight_queries", 0)
    max_concurrent_capacity = total_nodes * 2  # Recommended safe concurrency = 2 per node
    utilization_pct = round((total_inflight / max(1, max_concurrent_capacity)) * 100.0, 1)

    return {
        "total_nodes": total_nodes,
        "pro_fleet_size": status.get("pro_fleet_size", 0),
        "total_inflight_queries": total_inflight,
        "max_recommended_concurrent_capacity": max_concurrent_capacity,
        "fleet_utilization_percent": min(100.0, utilization_pct),
        "active_cooldowns_count": len(status.get("active_cooldowns", {})),
        "global_queries_served": status.get("global_query_counter", 0),
        "profiles": status.get("profiles", [])
    }

@app.post("/api/query/rotated")
async def ask_notebook_rotated(
    notebook_id: str = Query(..., description="Target notebook UUID"),
    question: str = Query(..., description="Question to ask"),
    conversation_id: str | None = Query(None, description="Optional conversation ID for multi-turn chat"),
    source_ids: str | None = Query(None, description="Optional comma-separated source IDs"),
    timeout: int = Query(120, description="Query timeout in seconds"),
    new_conversation: bool = Query(False, description="Start fresh conversation"),
    use_pro: bool | None = Query(None, description="Directly route to Pro account without rotation"),
    _auth: bool = Depends(verify_api_access)
):
    """
    Queries a notebook with automatic multi-account round-robin rotation, auto-sharing,
    and automatic cooldown fallback if rate-limited. If use_pro is True (or if query mentions 'pro'),
    bypasses rotation and routes directly to the primary Pro AI account.
    """
    return await rotator.execute_query_rotated(
        notebook_id=notebook_id,
        question=question,
        conversation_id=conversation_id,
        source_ids=source_ids,
        timeout=timeout,
        new_conversation=new_conversation,
        require_pro=use_pro
    )

# ----------------- CALENDAR & AGENDA API -----------------

@app.get("/api/calendar/agenda", response_model=CalendarAgendaResponse)
async def get_calendar_agenda(days: int = Query(7, ge=1, le=30, description="Days ahead to retrieve events"), _auth: bool = Depends(verify_api_access)):
    """
    Returns today's and upcoming events from Google Calendar iCal feed,
    with smart automatic matching against user course and study notebooks.
    """
    notebooks = await get_cached_notebooks()
    return await calendar_service.get_agenda(notebooks, days=days, force_refresh=False)

@app.post("/api/calendar/refresh", response_model=CalendarAgendaResponse)
async def refresh_calendar_agenda(days: int = Query(7, ge=1, le=30, description="Days ahead to retrieve events"), _auth: bool = Depends(verify_api_access)):
    """
    Forces a cache bypass and fetches the latest Google Calendar iCal feed.
    """
    notebooks = await get_cached_notebooks()
    return await calendar_service.get_agenda(notebooks, days=days, force_refresh=True)

# ----------------- SCHEDULED CREATION & BATCH QUEUE API -----------------

@app.post("/api/scheduler/batch", response_model=BatchScheduleResponse)
async def schedule_batch_creation(req: BatchScheduleRequest, _auth: bool = Depends(verify_api_access)):
    """
    Schedules a batch of studio creations (e.g. cinematic videos, audio overviews, study guides)
    across multiple notebooks. Jobs are queued and executed round-robin across connected fleet accounts.
    """
    cached = await get_cached_notebooks()
    nb_map = {n.id: n.title for n in cached}
    return await scheduler.schedule_batch(req, nb_map)

@app.post("/api/scheduler/job", response_model=ScheduledJob)
async def schedule_single_creation(req: SingleScheduleRequest, _auth: bool = Depends(verify_api_access)):
    """
    Schedules a single creation job (immediately, off-peak, or at a custom time).
    """
    cached = await get_cached_notebooks()
    nb_title = next((n.title for n in cached if n.id == req.notebook_id), f"Notebook {req.notebook_id[:8]}")
    return await scheduler.schedule_job(req, nb_title)

@app.get("/api/scheduler/jobs", response_model=list[ScheduledJob])
async def list_scheduled_jobs(status: str | None = Query(None, description="Filter by status (queued, scheduled, in_progress, completed, failed, download_failed, cancelled)"), _auth: bool = Depends(verify_api_access)):
    """
    Lists all creation jobs with optional status filter.
    """
    return scheduler.get_jobs(status_filter=status)

@app.get("/api/scheduler/status", response_model=SchedulerStatusResponse)
async def get_scheduler_status(_auth: bool = Depends(verify_api_access)):
    """
    Returns live summary of the rotating fleet queue, active workers, and job counts.
    """
    return scheduler.get_status()

@app.post("/api/scheduler/jobs/{job_id}/run-now")
async def run_job_now(job_id: str, _auth: bool = Depends(verify_api_access)):
    """
    Forces a queued/scheduled/failed/download_failed job to execute immediately.
    """
    success = await scheduler.run_job_now(job_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found or cannot be triggered immediately.")
    return {"success": True, "message": f"Job '{job_id}' marked for immediate execution."}

@app.post("/api/scheduler/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, _auth: bool = Depends(verify_api_access)):
    """
    Cancels a pending queued or scheduled creation job.
    """
    success = await scheduler.cancel_job(job_id)
    if not success:
        raise HTTPException(status_code=400, detail=f"Job '{job_id}' cannot be cancelled.")
    return {"success": True, "message": f"Job '{job_id}' cancelled."}

@app.delete("/api/scheduler/jobs/{job_id}")
async def delete_job(job_id: str, _auth: bool = Depends(verify_api_access)):
    """
    Deletes a job from history.
    """
    success = await scheduler.delete_job(job_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return {"success": True, "message": f"Job '{job_id}' deleted."}

@app.get("/api/scheduler/downloads/{filename}")
async def download_file(filename: str, _auth: bool = Depends(verify_api_access)):
    """
    Serves a downloaded studio artifact file from the local downloads/ directory.
    """
    if not filename or Path(filename).name != filename or filename in {".", ".."}:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    base_dir = DOWNLOADS_DIR.resolve()
    file_path = (base_dir / filename).resolve()
    if not file_path.is_relative_to(base_dir):
        raise HTTPException(status_code=400, detail="Invalid file path.")
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail=f"File '{filename}' not found in downloads.")
    return FileResponse(file_path, filename=filename)

# ----------------- STATIC FRONTEND -----------------

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        # Standard HTTP 204 No Content with strictly empty body
        return Response(status_code=204)

    @app.get("/")
    async def serve_index():
        return FileResponse(FRONTEND_DIR / "index.html")
