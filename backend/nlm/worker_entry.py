"""Persistent NDJSON RPC worker executed inside the notebooklm-mcp-cli Python runtime.

Avoids repeated cold-start subprocess overhead for high-frequency profile listing,
live auth checks, notebook listing, queries, studio status polling, and sharing.
Caches per-profile NotebookLMClient instances keyed by cookies_file mtime to reuse
warm HTTP/TLS connections. Uses only stdlib + notebooklm_tools.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from notebooklm_tools.core.auth import AuthManager
from notebooklm_tools.core.client import NotebookLMClient

_WRITE_LOCK = threading.Lock()
_CLIENT_LOCK = threading.Lock()
_CLIENT_CACHE: dict[str, tuple[float, float, NotebookLMClient]] = {}
_CLIENT_TTL_SEC = max(60.0, float(os.environ.get("SUPER_NLM_WORKER_CLIENT_TTL_SEC", "1800")))
_MAX_WORKERS = max(4, min(16, int(os.environ.get("SUPER_NLM_FLEET_CONCURRENCY", "8")) * 2))


def _emit(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _WRITE_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _cookies_mtime(am: AuthManager) -> float:
    with contextlib.suppress(OSError):
        return Path(am.cookies_file).stat().st_mtime
    return -1.0


def _close_client(client: NotebookLMClient | None) -> None:
    if client is not None and hasattr(client, "close"):
        with contextlib.suppress(Exception):
            client.close()


def _evict_client(profile_id: str) -> None:
    with _CLIENT_LOCK:
        entry = _CLIENT_CACHE.pop(profile_id, None)
    if entry is not None:
        _close_client(entry[2])


def _get_client(profile_id: str) -> NotebookLMClient:
    am = AuthManager(profile_id)
    if not am.profile_exists():
        _evict_client(profile_id)
        raise RuntimeError(f"Profile not found: {profile_id}")

    mtime = _cookies_mtime(am)
    now_mono = time.monotonic()
    expired_client: NotebookLMClient | None = None
    with _CLIENT_LOCK:
        cached = _CLIENT_CACHE.get(profile_id)
        if cached is not None:
            cached_mtime, created_mono, cached_client = cached
            if cached_mtime == mtime and (now_mono - created_mono) < _CLIENT_TTL_SEC:
                return cached_client
            _CLIENT_CACHE.pop(profile_id, None)
            expired_client = cached_client
    _close_client(expired_client)

    profile = am.load_profile(force_reload=True)
    client = NotebookLMClient(
        cookies=profile.cookies,
        csrf_token=profile.csrf_token,
        session_id=profile.session_id,
    )
    with _CLIENT_LOCK:
        _CLIENT_CACHE[profile_id] = (mtime, time.monotonic(), client)
    return client


def _read_profile_email(profile_id: str) -> str:
    with contextlib.suppress(Exception):
        meta_path = Path(AuthManager(profile_id).metadata_file)
        if meta_path.is_file():
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return str(data.get("email") or "").strip()
    return ""


def _op_ping(_params: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "pid": os.getpid()}


def _op_list_profiles(_params: dict[str, Any]) -> dict[str, str]:
    profiles: dict[str, str] = {}
    for pid in AuthManager().list_profiles():
        profiles[str(pid)] = _read_profile_email(str(pid))
    return profiles


def _op_check_auth(params: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(params["profile_id"])
    timeout = float(params.get("timeout", 12.0))
    am = AuthManager(profile_id)
    if not am.profile_exists():
        _evict_client(profile_id)
        return {
            "valid": False,
            "missing_profile": True,
            "reason": f"Profile not found: {profile_id}",
            "email": "",
        }

    result = am.check_validity(live=True, timeout=timeout)
    if not result.valid:
        _evict_client(profile_id)
    email = _read_profile_email(profile_id)
    return {
        "valid": bool(result.valid),
        "missing_profile": False,
        "reason": str(result.reason) if result.reason else None,
        "email": email,
        "details": result.details if isinstance(result.details, dict) else {},
    }


def _op_list_notebooks(params: dict[str, Any]) -> list[dict[str, Any]]:
    profile_id = str(params["profile_id"])
    try:
        client = _get_client(profile_id)
        notebooks = client.list_notebooks()
    except Exception:
        _evict_client(profile_id)
        raise

    serialized: list[dict[str, Any]] = []
    for nb in notebooks:
        updated_at = getattr(nb, "modified_at", None) or getattr(nb, "created_at", None)
        if updated_at is not None and not isinstance(updated_at, str):
            updated_at = updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at)
        serialized.append(
            {
                "id": str(getattr(nb, "id", "") or ""),
                "title": getattr(nb, "title", None) or "Untitled Notebook",
                "source_count": int(getattr(nb, "source_count", 0) or 0),
                "updated_at": updated_at,
            }
        )
    return serialized


def _op_query_notebook(params: dict[str, Any]) -> dict[str, Any] | None:
    profile_id = str(params["profile_id"])
    notebook_id = str(params["notebook_id"])
    query_text = str(params["query_text"])
    source_ids = params.get("source_ids")
    conversation_id = params.get("conversation_id")
    timeout = float(params.get("timeout", 120.0))
    new_conversation = bool(params.get("new_conversation", False))

    try:
        client = _get_client(profile_id)
        return client.query(
            notebook_id=notebook_id,
            query_text=query_text,
            source_ids=source_ids,
            conversation_id=conversation_id,
            timeout=timeout,
            new_conversation=new_conversation,
        )
    except Exception:
        _evict_client(profile_id)
        raise


def _op_studio_status(params: dict[str, Any]) -> list[dict[str, Any]]:
    profile_id = str(params["profile_id"])
    notebook_id = str(params["notebook_id"])
    try:
        client = _get_client(profile_id)
        res = client.get_studio_status(notebook_id)
    except Exception:
        _evict_client(profile_id)
        raise
    return res if isinstance(res, list) else []


def _op_share_status(params: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(params["profile_id"])
    notebook_id = str(params["notebook_id"])
    try:
        client = _get_client(profile_id)
        status = client.get_share_status(notebook_id)
    except Exception:
        _evict_client(profile_id)
        raise

    raw_collabs = getattr(status, "collaborators", None) or []
    collaborators = [
        {
            "email": str(getattr(c, "email", "") or ""),
            "role": str(getattr(c, "role", "") or ""),
            "is_pending": bool(getattr(c, "is_pending", False)),
            "name": str(getattr(c, "name", "") or ""),
        }
        for c in raw_collabs
    ]
    return {
        "is_public": bool(getattr(status, "is_public", False)),
        "access_level": getattr(status, "access_level", None),
        "collaborators": collaborators,
    }


def _op_share_invite(params: dict[str, Any]) -> bool:
    profile_id = str(params["profile_id"])
    notebook_id = str(params["notebook_id"])
    email = str(params["email"])
    role = str(params.get("role", "editor"))
    try:
        client = _get_client(profile_id)
        return bool(client.add_collaborator(notebook_id, email, role=role))
    except Exception:
        _evict_client(profile_id)
        raise


def _op_get_usage(params: dict[str, Any]) -> dict[str, Any]:
    from notebooklm_tools.services import usage as usage_service

    profile_id = str(params["profile_id"])
    try:
        client = _get_client(profile_id)
        res = usage_service.get_usage(client)
    except Exception:
        _evict_client(profile_id)
        raise
    return res if isinstance(res, dict) else {"windows": [], "tier": ""}


def _op_source_list(params: dict[str, Any]) -> list[dict[str, Any]]:
    profile_id = str(params["profile_id"])
    notebook_id = str(params["notebook_id"])
    try:
        client = _get_client(profile_id)
        res = client.get_notebook_sources_with_types(notebook_id)
    except Exception:
        _evict_client(profile_id)
        raise
    return res if isinstance(res, list) else []


def _op_worker_stats(_params: dict[str, Any]) -> dict[str, Any]:
    with _CLIENT_LOCK:
        cached_profiles = sorted(_CLIENT_CACHE.keys())
    return {
        "pid": os.getpid(),
        "cached_clients": cached_profiles,
        "cached_client_count": len(cached_profiles),
        "client_ttl_sec": _CLIENT_TTL_SEC,
    }


_OPS = {
    "ping": _op_ping,
    "list_profiles": _op_list_profiles,
    "check_auth": _op_check_auth,
    "list_notebooks": _op_list_notebooks,
    "query_notebook": _op_query_notebook,
    "studio_status": _op_studio_status,
    "share_status": _op_share_status,
    "share_invite": _op_share_invite,
    "get_usage": _op_get_usage,
    "source_list": _op_source_list,
    "worker_stats": _op_worker_stats,
}


def _handle_request(raw_line: str) -> None:
    req_id = None
    try:
        req = json.loads(raw_line)
        req_id = req.get("id")
        op = req.get("op")
        params = req.get("params") or {}
        handler = _OPS.get(op)
        if handler is None:
            _emit({"id": req_id, "ok": False, "error": f"Unknown op: {op}"})
            return
        result = handler(params)
        _emit({"id": req_id, "ok": True, "result": result})
    except Exception as exc:
        _emit(
            {
                "id": req_id,
                "ok": False,
                "error": str(exc) or type(exc).__name__,
                "traceback": traceback.format_exc(limit=3),
            }
        )


def main() -> int:
    with ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="nlm-rpc") as pool:
        for line in sys.stdin:
            stripped = line.strip()
            if not stripped:
                continue
            pool.submit(_handle_request, stripped)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
