"""Profile lifecycle, authentication, reconciliation, batch delete, and usage routes."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.auth import verify_api_access
from backend.config import SUPER_NLM_FLEET_CONCURRENCY
from backend.models import (
    AccountProfile,
    FleetUsageResponse,
    Notebook,
    ProfileBatchDeleteRequest,
    ProfileCreateRequest,
    ProfileUpdateRequest,
    ProfileUsage,
)

logger = logging.getLogger("super_nlm")
router = APIRouter()

_batch_delete_unshare_jobs: dict[str, dict[str, Any]] = {}
_MAX_BATCH_DELETE_JOBS = 50


def _app():
    import backend.app as app_mod

    return app_mod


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
    a = _app()
    try:
        summary = await a.batch_unshare_accounts_from_fleet(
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


@router.get("/api/profiles", response_model=list[AccountProfile])
async def list_profiles(_auth: bool = Depends(verify_api_access)):
    a = _app()
    profiles = await a.get_profiles()
    if any(not p.email for p in profiles):
        cli_profiles = await a.get_cli_profiles()
        for p in profiles:
            if not p.email and p.id in cli_profiles and cli_profiles[p.id]:
                p.email = cli_profiles[p.id]
    return profiles


@router.post("/api/profiles", response_model=AccountProfile)
async def create_profile(
    req: ProfileCreateRequest,
    launch_login: bool = True,
    _auth: bool = Depends(verify_api_access),
):
    a = _app()
    clean_id = a.validate_profile_id(req.id)
    existing = await a.get_profile(clean_id)
    if existing:
        raise HTTPException(status_code=400, detail=f"Profile '{clean_id}' already exists")

    email_clean = req.email.strip() if req.email else ""
    email_key = a.normalize_email_key(email_clean)
    if email_key:
        all_profiles = await a.get_profiles()
        dup = next((p for p in all_profiles if a.normalize_email_key(p.email) == email_key), None)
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
        status="checking" if launch_login else "not_logged_in",
    )
    await a.save_profile(profile)

    if launch_login:
        proc = a.launch_cli_login(profile.id, clear=True)
        asyncio.create_task(a._watch_cli_login(profile.id, proc))

    return profile


@router.put("/api/profiles/{profile_id}", response_model=AccountProfile)
async def update_profile(
    profile_id: str,
    req: ProfileUpdateRequest,
    _auth: bool = Depends(verify_api_access),
):
    a = _app()
    clean_id = a.validate_profile_id(profile_id)
    profile = await a.get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    target_id = clean_id
    if req.newId and req.newId.strip():
        new_clean_id = a.validate_profile_id(req.newId)
        if new_clean_id != clean_id:
            existing_target = await a.get_profile(new_clean_id)
            if existing_target:
                raise HTTPException(status_code=400, detail=f"Profile key '{new_clean_id}' already exists")

            try:
                await a.rename_cli_profile(clean_id, new_clean_id)
            except Exception as e:
                logger.warning(f"Failed to rename CLI profile {clean_id} -> {new_clean_id}: {e}")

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
        next_key = a.normalize_email_key(next_email)
        if next_key:
            all_profiles = await a.get_profiles()
            dup = next(
                (p for p in all_profiles if p.id not in {clean_id, target_id} and a.normalize_email_key(p.email) == next_key),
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

    await a.save_profile(profile, old_id=clean_id if target_id != clean_id else None)

    try:
        cached_notebooks = await a.get_cached_notebooks()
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
            await a.save_cached_notebooks(cached_notebooks)
    except Exception as e:
        logger.warning(f"Failed to update cached notebook metadata for profile {clean_id}: {e}")

    return profile


@router.delete("/api/profiles/{profile_id}")
async def remove_profile(
    profile_id: str,
    unshare: bool = True,
    _auth: bool = Depends(verify_api_access),
):
    a = _app()
    clean_id = a.validate_profile_id(profile_id)
    profile = await a.get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    if unshare and profile.email:
        try:
            unshare_summary = await a.unshare_account_from_fleet(clean_id, profile.email)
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

    await a.delete_profile(clean_id)
    try:
        await a.delete_cli_profile(clean_id)
    except Exception as e:
        logger.warning(f"Failed to delete CLI profile: {e}")

    await a.remove_profile_from_sharing_rules(clean_id)

    notebooks = await a.get_cached_notebooks()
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
    await a.save_cached_notebooks(filtered)
    a._invalidate_fleet_usage_cache()

    return {
        "success": True,
        "message": f"Profile '{clean_id}' removed",
        "unshareSummary": unshare_summary,
    }


@router.get("/api/profiles/batch-delete/{job_id}")
async def get_batch_delete_job_status(job_id: str, _auth: bool = Depends(verify_api_access)):
    job = _batch_delete_unshare_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Batch delete unshare job not found")
    return job


@router.post("/api/profiles/batch-delete")
async def batch_delete_profiles(
    req: ProfileBatchDeleteRequest,
    _auth: bool = Depends(verify_api_access),
):
    a = _app()
    clean_ids = list(dict.fromkeys(a.validate_profile_id(pid) for pid in req.profileIds))
    target_set = set(clean_ids)

    all_profiles, all_notebooks = await asyncio.gather(a.get_profiles(), a.get_cached_notebooks())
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

    removed_ids = await a.delete_profiles_batch(found_ids)
    await a.remove_profiles_from_sharing_rules(found_ids)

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
    await a.save_cached_notebooks(filtered_notebooks)
    a._invalidate_fleet_usage_cache()

    cli_results = await a.delete_cli_profiles_batch(found_ids)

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
            unshare_summary = await a.batch_unshare_accounts_from_fleet(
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


@router.post("/api/profiles/{profile_id}/login")
async def trigger_profile_login(
    profile_id: str,
    clear: bool = False,
    _auth: bool = Depends(verify_api_access),
):
    a = _app()
    clean_id = a.validate_profile_id(profile_id)
    profile = await a.get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    profile.status = "checking"
    profile.lastError = None
    await a.save_profile(profile)
    proc = a.launch_cli_login(profile.id, clear=clear)
    asyncio.create_task(a._watch_cli_login(profile.id, proc))
    return {"success": True, "message": f"Login window launched for '{profile.id}'"}


@router.get("/api/profiles/health")
async def get_profiles_health(_auth: bool = Depends(verify_api_access)):
    """Returns summary of authentication and connectivity health across all account profiles."""
    a = _app()
    profiles = await a.get_profiles()
    expired = [p for p in profiles if p.status in ("expired", "not_logged_in")]
    errored = [p for p in profiles if p.status == "error"]
    connected = [p for p in profiles if p.status == "connected"]

    return {
        "healthy": len(expired) == 0 and len(errored) == 0,
        "totalProfiles": len(profiles),
        "connectedCount": len(connected),
        "expiredCount": len(expired),
        "errorCount": len(errored),
        "expiredProfiles": [
            {
                "id": p.id,
                "displayName": p.displayName,
                "email": p.email,
                "status": p.status,
                "errorKind": p.errorKind,
                "lastError": p.lastError,
                "lastAuthCheck": p.lastAuthCheck,
            }
            for p in expired
        ],
        "errorProfiles": [
            {
                "id": p.id,
                "displayName": p.displayName,
                "email": p.email,
                "status": p.status,
                "errorKind": p.errorKind,
                "lastError": p.lastError,
                "lastAuthCheck": p.lastAuthCheck,
            }
            for p in errored
        ],
        "profiles": profiles,
    }


@router.post("/api/profiles/reconcile")
async def reconcile_profiles(_auth: bool = Depends(verify_api_access)):
    """
    Reconcile stored profiles with active CLI profiles (including external `nlm login` sessions),
    promote newly authenticated profiles to connected, and sync their notebooks.
    """
    a = _app()
    cli_profiles, profiles = await asyncio.gather(a.get_cli_profiles(), a.get_profiles())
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
        if p.status in ("checking", "expired", "error", "not_logged_in"):
            prev_status = p.status
            async with sem:
                await a.check_profile_auth_status(p)
            if p.status != prev_status:
                local_changed = True
            await a.save_profile(p)
            if p.status == "connected":
                newly_connected.append(p)
        elif p_changed:
            await a.save_profile(p)
        return local_changed

    existing_to_check = [p for p in profiles if p.id in cli_profiles]
    if existing_to_check:
        existing_results = await asyncio.gather(*(_check_existing(p) for p in existing_to_check))
        if any(existing_results):
            changed = True

    existing_by_email = {
        a.normalize_email_key(p.email): p
        for p in profiles
        if a.normalize_email_key(p.email)
    }
    candidates: list[AccountProfile] = []
    for cli_id, cli_email in cli_profiles.items():
        if cli_id not in existing_by_id:
            cli_email_key = a.normalize_email_key(cli_email or "")
            if cli_email_key and cli_email_key in existing_by_email:
                continue
            try:
                clean_id = a.validate_profile_id(cli_id)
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
                await a.check_profile_auth_status(new_profile)
            return new_profile

        probed = await asyncio.gather(*(_probe_candidate(c) for c in candidates))
        for new_profile in probed:
            if new_profile.status == "connected":
                new_key = a.normalize_email_key(new_profile.email)
                if new_key and new_key in existing_by_email:
                    continue
                await a.save_profile(new_profile)
                if new_key:
                    existing_by_email[new_key] = new_profile
                newly_connected.append(new_profile)
                changed = True

    dedup_summary = await a.deduplicate_stored_profiles()
    if dedup_summary.get("changed"):
        changed = True

    if newly_connected:
        a._invalidate_fleet_usage_cache()

        async def _sync_one(p: AccountProfile) -> None:
            async with sem:
                try:
                    await a.sync_profile_notebooks(p, auto_share_study=True)
                except Exception as sync_err:
                    logger.warning(f"Reconcile notebook sync failed for '{p.id}': {sync_err}")

        await asyncio.gather(*(_sync_one(p) for p in newly_connected))
    elif changed:
        a._invalidate_fleet_usage_cache()

    return {
        "changed": changed,
        "newly_connected": [p.id for p in newly_connected],
        "deduplicated": dedup_summary,
        "profiles": await a.get_profiles(),
    }


@router.post("/api/profiles/deduplicate")
async def deduplicate_profiles_endpoint(_auth: bool = Depends(verify_api_access)):
    """Deduplicates stored profiles using normalized email (Gmail-aware) as primary key."""
    a = _app()
    summary = await a.deduplicate_stored_profiles()
    if summary.get("changed"):
        a._invalidate_fleet_usage_cache()
    return summary


@router.post("/api/profiles/{profile_id}/check-auth")
async def check_single_profile_auth(profile_id: str, _auth: bool = Depends(verify_api_access)):
    """Probes authentication status for a specific profile, updates storage, and returns diagnostic results."""
    a = _app()
    clean_id = a.validate_profile_id(profile_id)
    profile = await a.get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{clean_id}' not found")

    prev_status = profile.status
    res = await a.check_profile_auth_status(profile)
    await a.save_profile(profile)
    if profile.status != prev_status or res.get("is_valid"):
        a._invalidate_fleet_usage_cache()
    return res


@router.post("/api/profiles/{profile_id}/sync")
async def sync_single_profile(profile_id: str, _auth: bool = Depends(verify_api_access)):
    """Syncs notebooks for a single profile and merges them into the cached notebook store."""
    a = _app()
    clean_id = a.validate_profile_id(profile_id)
    profile = await a.get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{clean_id}' not found")

    try:
        synced = await a.sync_profile_notebooks(profile, auto_share_study=True)
        return {
            "success": True,
            "profile_id": profile.id,
            "notebook_count": len(synced),
            "notebooks": synced,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to sync profile '{clean_id}': {e}") from e


@router.get("/api/usage", response_model=FleetUsageResponse)
async def get_fleet_usage(
    force_refresh: bool = Query(False, description="Force bypass cache and query nlm directly"),
    _auth: bool = Depends(verify_api_access),
):
    """Returns plan usage and quota limits across all registered Google accounts."""
    a = _app()
    now = time.time()
    cache = a._fleet_usage_cache
    if not force_refresh and cache["data"] and (now - cache["timestamp"] < a.FLEET_USAGE_CACHE_TTL):
        return cache["data"]

    profiles = await a.get_profiles()
    fleet_response = await a.fetch_fleet_usage(profiles)
    cache["data"] = fleet_response
    cache["timestamp"] = now
    return fleet_response


@router.get("/api/profiles/{profile_id}/usage", response_model=ProfileUsage)
async def get_single_profile_usage(profile_id: str, _auth: bool = Depends(verify_api_access)):
    """Fetches real-time usage limits for a specific Google account profile."""
    a = _app()
    clean_id = a.validate_profile_id(profile_id)
    profile = await a.get_profile(clean_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{clean_id}' not found")

    usage = await a.fetch_profile_usage(profile)

    cache = a._fleet_usage_cache
    if cache["data"] and hasattr(cache["data"], "profiles"):
        updated_profiles = []
        for p in cache["data"].profiles:
            if p.profile_id == clean_id:
                updated_profiles.append(usage)
            else:
                updated_profiles.append(p)
        cache["data"].profiles = updated_profiles

    return usage
