"""Notebook listing, syncing, sharing, query, cross-query, and fleet rotation routes."""

from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query

from backend.auth import verify_api_access
from backend.models import (
    BatchShareRequest,
    CrossQueryRequest,
    Notebook,
    NotebookSharingRule,
    QueryRequest,
    detect_course_info,
)

logger = logging.getLogger("super_nlm")
router = APIRouter()


def _app():
    import backend.app as app_mod

    return app_mod


@router.get("/api/notebooks", response_model=list[Notebook])
async def list_notebooks(
    search: str | None = Query(None),
    profile_id: str | None = Query(None),
    tier: str | None = Query(None),
    category: str | None = Query(None),
    _auth: bool = Depends(verify_api_access),
):
    a = _app()
    notebooks = await a.get_cached_notebooks()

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
            n
            for n in notebooks
            if s in n.title.lower()
            or s in n.profileName.lower()
            or s in n.profileEmail.lower()
            or (n.course_code and s in n.course_code.lower())
        ]

    return notebooks


@router.post("/api/notebooks/sync", response_model=list[Notebook])
async def sync_notebooks(_auth: bool = Depends(verify_api_access)):
    return await _app().sync_all_notebooks()


@router.post("/api/notebooks/batch-share")
async def batch_share_endpoint(
    req: BatchShareRequest,
    background_tasks: BackgroundTasks,
    _auth: bool = Depends(verify_api_access),
):
    """Batch shares multiple notebooks across target Google accounts."""
    a = _app()
    res = await a.batch_share_notebooks_to_accounts(
        notebook_ids=req.notebookIds,
        target_profile_ids=req.targetProfileIds,
        role=req.role,
    )
    if req.autoSync:
        background_tasks.add_task(a.sync_all_notebooks, False)
    return res


@router.post("/api/notebooks/auto-share-study")
async def auto_share_study_endpoint(
    background_tasks: BackgroundTasks,
    role: str = Query("editor", description="Role to grant: editor or viewer"),
    _auth: bool = Depends(verify_api_access),
):
    """Automatically detects all Study / Course notebooks and shares them across accounts."""
    a = _app()
    cached = await a.get_cached_notebooks()
    res = await a.auto_share_study_notebooks(cached, role=role)
    background_tasks.add_task(a.sync_all_notebooks, False)
    return res


@router.get("/api/sharing-rules", response_model=dict[str, NotebookSharingRule])
async def list_sharing_rules(_auth: bool = Depends(verify_api_access)):
    """Returns per-notebook auto-share exclusion rules."""
    return await _app().get_sharing_rules()


@router.get("/api/notebooks/{notebook_id}/sharing-rules", response_model=NotebookSharingRule)
async def read_notebook_sharing_rule(notebook_id: str, _auth: bool = Depends(verify_api_access)):
    """Returns the auto-share exclusion rule for a specific notebook."""
    return await _app().get_notebook_sharing_rule(notebook_id)


@router.put("/api/notebooks/{notebook_id}/sharing-rules", response_model=NotebookSharingRule)
async def write_notebook_sharing_rule(
    notebook_id: str,
    rule: NotebookSharingRule,
    _auth: bool = Depends(verify_api_access),
):
    """Updates auto-share exclusion rules for a notebook without affecting manual shares."""
    rule.notebook_id = notebook_id
    await _app().save_notebook_sharing_rule(rule)
    return rule


@router.delete("/api/notebooks/{notebook_id}")
async def delete_notebook_from_cache(notebook_id: str, _auth: bool = Depends(verify_api_access)):
    """Deletes/purges a notebook from the local fleet cache across all profiles."""
    removed_count = await _app().delete_cached_notebook(notebook_id)
    return {
        "success": True,
        "notebook_id": notebook_id,
        "removed_count": removed_count,
        "message": f"Successfully deleted notebook {notebook_id} from local cache ({removed_count} profile instances removed).",
    }


@router.post("/api/query")
async def ask_notebook(req: QueryRequest, _auth: bool = Depends(verify_api_access)):
    a = _app()
    profile = await a.get_profile(req.profileId)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{req.profileId}' not found")

    pro_profile_id = None
    pro_email = None
    profiles = await a.get_profiles()
    for p in profiles:
        if p.isDefaultPro:
            pro_profile_id = p.id
            pro_email = p.email
            break

    cached_notebooks = await a.get_cached_notebooks()
    accessible_profiles = [n.profileId for n in cached_notebooks if n.id == req.notebookId]
    if accessible_profiles and req.profileId not in accessible_profiles:
        source_profile_id = accessible_profiles[0]
        if profile.email:
            try:
                logger.info(
                    f"Auto-sharing notebook {req.notebookId} from '{source_profile_id}' with '{profile.email}' for query execution"
                )
                await a.ensure_notebook_shared(req.notebookId, source_profile_id, profile.email)
            except Exception as e:
                logger.warning(f"Failed to auto-share notebook {req.notebookId} with {profile.email}: {e}")

    res = await a.query_notebook_with_pro_fallback(
        profile_id=req.profileId,
        notebook_id=req.notebookId,
        question=req.question,
        conversation_id=req.conversationId,
        pro_profile_id=pro_profile_id,
        pro_email=pro_email,
    )
    res["executedProfileId"] = req.profileId
    return res


@router.post("/api/cross-query")
async def ask_cross_notebook(req: CrossQueryRequest, _auth: bool = Depends(verify_api_access)):
    a = _app()
    if not req.notebooks:
        raise HTTPException(status_code=400, detail="At least one notebook must be selected")

    synthesizer = req.synthesizerProfileId
    if not synthesizer:
        profiles = await a.get_profiles()
        for p in profiles:
            if p.isDefaultPro:
                synthesizer = p.id
                break
        if not synthesizer and profiles:
            synthesizer = profiles[0].id

    return await a.synthesize_cross_notebook(req.notebooks, req.question, synthesizer)


@router.get("/api/rotation/status")
async def get_rotation_diagnostics(_auth: bool = Depends(verify_api_access)):
    """Returns current query counter, per-profile statistics, and cooldown status."""
    return await _app().rotator.get_status()


@router.get("/api/fleet/health")
async def get_fleet_health(_auth: bool = Depends(verify_api_access)):
    """Returns proactive health, auth verification, and cooldown diagnostics across all fleet nodes."""
    return await _app().rotator.check_all_profiles_health()


@router.get("/api/fleet/metrics")
async def get_fleet_metrics(_auth: bool = Depends(verify_api_access)):
    """Returns real-time fleet utilization, in-flight concurrency, and Pro capacity metrics."""
    status = await _app().rotator.get_status()
    total_nodes = status.get("total_profiles_in_pool", 0)
    total_inflight = status.get("total_inflight_queries", 0)
    max_concurrent_capacity = total_nodes * 2
    utilization_pct = round((total_inflight / max(1, max_concurrent_capacity)) * 100.0, 1)

    return {
        "total_nodes": total_nodes,
        "pro_fleet_size": status.get("pro_fleet_size", 0),
        "total_inflight_queries": total_inflight,
        "max_recommended_concurrent_capacity": max_concurrent_capacity,
        "fleet_utilization_percent": min(100.0, utilization_pct),
        "active_cooldowns_count": len(status.get("active_cooldowns", {})),
        "global_queries_served": status.get("global_query_counter", 0),
        "profiles": status.get("profiles", []),
    }


@router.get("/api/fleet/worker")
async def get_fleet_worker_stats(_auth: bool = Depends(verify_api_access)):
    """Returns persistent notebooklm_tools worker status, per-op latencies, and cached clients."""
    from backend.nlm.worker import NlmWorkerError, get_nlm_worker

    worker = get_nlm_worker()
    stats = worker.get_stats()
    if stats.get("running"):
        try:
            remote = await worker.call("worker_stats", timeout=5.0)
            if isinstance(remote, dict):
                stats["cached_clients"] = remote.get("cached_clients", [])
                stats["cached_client_count"] = remote.get("cached_client_count", 0)
        except NlmWorkerError as exc:
            stats["remote_stats_error"] = str(exc)
    return stats


@router.post("/api/fleet/worker/restart")
async def restart_fleet_worker(_auth: bool = Depends(verify_api_access)):
    """Gracefully shuts down and restarts the persistent notebooklm_tools worker."""
    from backend.nlm.worker import get_nlm_worker

    return await get_nlm_worker().restart()


@router.post("/api/query/rotated")
async def ask_notebook_rotated(
    notebook_id: str = Query(..., description="Target notebook UUID"),
    question: str = Query(..., description="Question to ask"),
    conversation_id: str | None = Query(None, description="Optional conversation ID for multi-turn chat"),
    source_ids: str | None = Query(None, description="Optional comma-separated source IDs"),
    timeout: int = Query(120, description="Query timeout in seconds"),
    new_conversation: bool = Query(False, description="Start fresh conversation"),
    use_pro: bool | None = Query(None, description="Directly route to Pro account without rotation"),
    _auth: bool = Depends(verify_api_access),
):
    """Queries a notebook with automatic multi-account round-robin rotation and cooldown fallback."""
    return await _app().rotator.execute_query_rotated(
        notebook_id=notebook_id,
        question=question,
        conversation_id=conversation_id,
        source_ids=source_ids,
        timeout=timeout,
        new_conversation=new_conversation,
        require_pro=use_pro,
    )
