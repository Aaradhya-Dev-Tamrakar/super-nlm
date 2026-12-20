"""Studio creation scheduler and generated artifact download routes."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from backend.auth import verify_api_access
from backend.models import (
    BatchScheduleRequest,
    BatchScheduleResponse,
    ScheduledJob,
    SchedulerStatusResponse,
    SingleScheduleRequest,
)

router = APIRouter()


def _app():
    import backend.app as app_mod

    return app_mod


@router.post("/api/scheduler/batch", response_model=BatchScheduleResponse)
async def schedule_batch_creation(req: BatchScheduleRequest, _auth: bool = Depends(verify_api_access)):
    """Schedules a batch of studio creations across multiple notebooks."""
    a = _app()
    cached = await a.get_cached_notebooks()
    nb_map = {n.id: n.title for n in cached}
    return await a.scheduler.schedule_batch(req, nb_map)


@router.post("/api/scheduler/job", response_model=ScheduledJob)
async def schedule_single_creation(req: SingleScheduleRequest, _auth: bool = Depends(verify_api_access)):
    """Schedules a single creation job (immediately, off-peak, or at a custom time)."""
    a = _app()
    cached = await a.get_cached_notebooks()
    nb_title = next((n.title for n in cached if n.id == req.notebook_id), f"Notebook {req.notebook_id[:8]}")
    return await a.scheduler.schedule_job(req, nb_title)


@router.get("/api/scheduler/jobs", response_model=list[ScheduledJob])
async def list_scheduled_jobs(
    status: str | None = Query(
        None,
        description="Filter by status (queued, scheduled, in_progress, completed, failed, download_failed, cancelled)",
    ),
    _auth: bool = Depends(verify_api_access),
):
    """Lists all creation jobs with optional status filter."""
    return _app().scheduler.get_jobs(status_filter=status)


@router.get("/api/scheduler/status", response_model=SchedulerStatusResponse)
async def get_scheduler_status(_auth: bool = Depends(verify_api_access)):
    """Returns live summary of the rotating fleet queue, active workers, and job counts."""
    return _app().scheduler.get_status()


@router.post("/api/scheduler/jobs/{job_id}/run-now")
async def run_job_now(job_id: str, _auth: bool = Depends(verify_api_access)):
    """Forces a queued/scheduled/failed/download_failed job to execute immediately."""
    success = await _app().scheduler.run_job_now(job_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found or cannot be triggered immediately.")
    return {"success": True, "message": f"Job '{job_id}' marked for immediate execution."}


@router.post("/api/scheduler/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, _auth: bool = Depends(verify_api_access)):
    """Cancels a pending queued or scheduled creation job."""
    success = await _app().scheduler.cancel_job(job_id)
    if not success:
        raise HTTPException(status_code=400, detail=f"Job '{job_id}' cannot be cancelled.")
    return {"success": True, "message": f"Job '{job_id}' cancelled."}


@router.delete("/api/scheduler/jobs/{job_id}")
async def delete_job(job_id: str, _auth: bool = Depends(verify_api_access)):
    """Deletes a job from history."""
    success = await _app().scheduler.delete_job(job_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return {"success": True, "message": f"Job '{job_id}' deleted."}


@router.get("/api/scheduler/downloads/{filename}")
async def download_file(filename: str, _auth: bool = Depends(verify_api_access)):
    """Serves a downloaded studio artifact file from the local downloads/ directory."""
    if not filename or Path(filename).name != filename or filename in {".", ".."}:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    base_dir = _app().DOWNLOADS_DIR.resolve()
    file_path = (base_dir / filename).resolve()
    if not file_path.is_relative_to(base_dir):
        raise HTTPException(status_code=400, detail="Invalid file path.")
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail=f"File '{filename}' not found in downloads.")
    return FileResponse(file_path, filename=filename)
