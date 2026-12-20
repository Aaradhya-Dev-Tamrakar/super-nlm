"""Hybrid folder mapping and Drive/local sync routes."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from backend.auth import verify_api_access
from backend.models import (
    FolderMapping,
    FolderMappingCreateRequest,
    FolderStatusResponse,
    FolderSyncRequest,
    FolderSyncResponse,
)

router = APIRouter()


def _app():
    import backend.app as app_mod

    return app_mod


@router.get("/api/folders/mappings", response_model=dict[str, FolderMapping])
async def list_all_folder_mappings(_auth: bool = Depends(verify_api_access)):
    """Returns all active folder-to-notebook mappings for dashboard badge rendering."""
    return await _app().get_folder_mappings()


@router.get("/api/notebooks/{notebook_id}/folder", response_model=FolderStatusResponse)
async def get_notebook_folder_status(notebook_id: str, _auth: bool = Depends(verify_api_access)):
    """Returns the mapped folder status, diffed file list, and 300-source capacity gauge."""
    return await _app().drive_sync_service.get_folder_status(notebook_id)


@router.post("/api/notebooks/{notebook_id}/folder", response_model=FolderStatusResponse)
async def set_notebook_folder_mapping(
    notebook_id: str,
    req: FolderMappingCreateRequest,
    _auth: bool = Depends(verify_api_access),
):
    """Maps a local directory or Google Drive Web Folder URL/ID to a notebook."""
    a = _app()
    folder_type, target = a.normalize_folder_target(req.target_path)
    if req.folder_type:
        folder_type = req.folder_type

    mapping = FolderMapping(
        notebook_id=notebook_id,
        folder_type=folder_type,
        target_path=target,
        display_name=req.display_name.strip() if req.display_name else Path(target).name,
        auto_sync=bool(req.auto_sync),
        recursive=bool(req.recursive),
        last_scanned=datetime.now(timezone.utc).isoformat(),
    )
    await a.save_folder_mapping(mapping)
    return await a.drive_sync_service.get_folder_status(notebook_id)


@router.delete("/api/notebooks/{notebook_id}/folder")
async def remove_notebook_folder_mapping(notebook_id: str, _auth: bool = Depends(verify_api_access)):
    """Unlinks the mapped folder from the specified notebook."""
    deleted = await _app().delete_folder_mapping(notebook_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="No folder mapping found for this notebook.")
    return {"success": True, "notebook_id": notebook_id, "message": "Folder unlinked successfully."}


@router.post("/api/notebooks/{notebook_id}/folder/sync", response_model=FolderSyncResponse)
async def sync_notebook_folder(
    notebook_id: str,
    req: FolderSyncRequest,
    _auth: bool = Depends(verify_api_access),
):
    """Executes sequential ingestion of new folder files and refreshes stale Drive sources."""
    return await _app().drive_sync_service.sync_folder(
        notebook_id=notebook_id,
        action=req.action,
        selected_files=req.selected_files,
    )
