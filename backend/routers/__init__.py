"""Modular FastAPI routers for the Super-NLM Hub API."""

from backend.routers.calendar import router as calendar_router
from backend.routers.folders import router as folders_router
from backend.routers.notebooks import router as notebooks_router
from backend.routers.profiles import router as profiles_router
from backend.routers.scheduler import router as scheduler_router

__all__ = [
    "calendar_router",
    "folders_router",
    "notebooks_router",
    "profiles_router",
    "scheduler_router",
]
