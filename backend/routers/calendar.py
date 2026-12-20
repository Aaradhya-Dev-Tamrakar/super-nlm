"""Academic calendar and course agenda routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from backend.auth import verify_api_access
from backend.models import CalendarAgendaResponse

router = APIRouter()


def _app():
    import backend.app as app_mod

    return app_mod


@router.get("/api/calendar/agenda", response_model=CalendarAgendaResponse)
async def get_calendar_agenda(
    days: int = Query(7, ge=1, le=30, description="Days ahead to retrieve events"),
    _auth: bool = Depends(verify_api_access),
):
    """Returns upcoming Google Calendar events matched against user course notebooks."""
    a = _app()
    notebooks = await a.get_cached_notebooks()
    return await a.calendar_service.get_agenda(notebooks, days=days, force_refresh=False)


@router.post("/api/calendar/refresh", response_model=CalendarAgendaResponse)
async def refresh_calendar_agenda(
    days: int = Query(7, ge=1, le=30, description="Days ahead to retrieve events"),
    _auth: bool = Depends(verify_api_access),
):
    """Forces a cache bypass and fetches the latest Google Calendar iCal feed."""
    a = _app()
    notebooks = await a.get_cached_notebooks()
    return await a.calendar_service.get_agenda(notebooks, days=days, force_refresh=True)
