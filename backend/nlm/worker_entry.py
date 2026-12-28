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


def _build_client(profile_id: str, profile: Any) -> NotebookLMClient:
    """Build a NotebookLMClient with full profile metadata so base_host and token persistence match CLI."""
    return NotebookLMClient(
        cookies=profile.cookies,
        csrf_token=profile.csrf_token or "",
        session_id=profile.session_id or "",
        build_label=getattr(profile, "build_label", None) or "",
        base_host=getattr(profile, "base_host", None) or "",
        profile_name=profile_id,
    )


def _summarize_error_line(err_text: str, max_len: int = 240) -> str:
    lines = [ln.strip() for ln in (err_text or "").splitlines() if ln.strip()]
    if not lines:
        return "Unknown error"
    summary = lines[-1] if ("traceback" in (err_text or "").lower() or len(lines) > 1) else lines[0]
    return summary if len(summary) <= max_len else summary[: max_len - 3] + "..."


def _classify_error_kind(err_text: str, *, missing_profile: bool = False) -> str:
    if missing_profile:
        return "missing_profile"
    lower = (err_text or "").lower()
    if any(
        n in lower
        for n in (
            "profile not found",
            "not logged in",
            "no credentials",
            "no_tokens",
            "not_configured",
            "create a profile",
        )
    ):
        return "missing_profile"
    if any(
        n in lower
        for n in (
            "importerror",
            "modulenotfounderror",
            "syntaxerror",
            "nameerror",
            "annotated_types",
            "no module named",
            "cannot import name",
            "traceback (most recent call last)",
        )
    ):
        return "runtime_error"
    if any(
        n in lower
        for n in (
            "network_error",
            "timed out",
            "timeout",
            "connection reset",
            "connection refused",
            "connectionerror",
            "connecterror",
            "readerror",
            "unreachable",
            "name or service not known",
            "getaddrinfo failed",
            "ssl",
            "tls",
            "dns",
        )
    ):
        return "network_error"
    if any(n in lower for n in ("429", "rate limit", "rate_limit", "too many requests", "resource_exhausted", "quota")):
        return "rate_limited"
    if any(n in lower for n in ("500", "502", "503", "504", "transient", "unavailable", "bad gateway")):
        return "transient_error"
    if any(
        n in lower
        for n in (
            "auth_expired",
            "authentication expired",
            "credentials have expired",
            "clientauthenticationerror",
            "authenticationerror",
            "unauthenticated",
            "permission_denied",
            "401",
            "403",
            "relogin",
            "re-authenticate",
            "invalid session",
            "session expired",
            "login required",
            "rpcerror(16)",
            "rpcerror(7)",
        )
    ):
        return "auth_expired"
    return "unknown"


def _is_recoverable_rpc_error(exc: Exception) -> bool:
    kind = _classify_error_kind(f"{type(exc).__name__}: {exc}")
    return kind in ("auth_expired", "transient_error", "network_error")


def _get_client(profile_id: str, *, force_fresh: bool = False) -> NotebookLMClient:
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
            if not force_fresh and cached_mtime == mtime and (now_mono - created_mono) < _CLIENT_TTL_SEC:
                return cached_client
            _CLIENT_CACHE.pop(profile_id, None)
            expired_client = cached_client
    _close_client(expired_client)

    profile = am.load_profile(force_reload=True)
    client = _build_client(profile_id, profile)
    with _CLIENT_LOCK:
        _CLIENT_CACHE[profile_id] = (mtime, time.monotonic(), client)
    return client


def _call_with_recovery(profile_id: str, op_fn):
    """Execute a client RPC op, evicting and rebuilding with fresh metadata once on recoverable errors."""
    try:
        client = _get_client(profile_id)
        return op_fn(client)
    except Exception as first_exc:
        _evict_client(profile_id)
        if not _is_recoverable_rpc_error(first_exc):
            raise
        try:
            fresh_client = _get_client(profile_id, force_fresh=True)
            return op_fn(fresh_client)
        except Exception:
            _evict_client(profile_id)
            raise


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
            "recovered": False,
            "missing_profile": True,
            "error_kind": "missing_profile",
            "reason": f"Profile not found: {profile_id}",
            "email": "",
            "details": {},
        }

    result = am.check_validity(live=True, timeout=timeout)
    if result.valid:
        email = _read_profile_email(profile_id)
        return {
            "valid": True,
            "recovered": False,
            "missing_profile": False,
            "error_kind": "ok",
            "reason": None,
            "email": email,
            "details": result.details if isinstance(result.details, dict) else {},
        }

    # Initial probe failed: evict any stale cached client before deciding.
    _evict_client(profile_id)
    raw_reason = str(result.reason or "")
    if raw_reason == "no_tokens":
        return {
            "valid": False,
            "recovered": False,
            "missing_profile": True,
            "error_kind": "missing_profile",
            "reason": "No saved credentials found",
            "email": _read_profile_email(profile_id),
            "details": result.details if isinstance(result.details, dict) else {},
        }

    # Self-recovery: when cookies are still valid, Google can rotate CSRF/session
    # tokens so the homepage probe falsely reports expired. A live RPC call via
    # NotebookLMClient refreshes and persists tokens automatically.
    try:
        from notebooklm_tools.services.auth import confirm_auth_via_api

        ok, api_err = confirm_auth_via_api(profile=profile_id)
        if ok:
            email = _read_profile_email(profile_id)
            return {
                "valid": True,
                "recovered": True,
                "missing_profile": False,
                "error_kind": "ok",
                "reason": None,
                "email": email,
                "details": {
                    "initial_probe_reason": raw_reason or "expired",
                    "recovery": "confirm_auth_via_api",
                },
            }
        final_err = str(api_err or raw_reason or "Authentication check failed")
    except Exception as rec_exc:
        final_err = f"{type(rec_exc).__name__}: {rec_exc}"

    error_kind = _classify_error_kind(final_err)
    return {
        "valid": False,
        "recovered": False,
        "missing_profile": error_kind == "missing_profile",
        "error_kind": error_kind,
        "reason": _summarize_error_line(final_err),
        "email": _read_profile_email(profile_id),
        "details": {
            "initial_probe_reason": raw_reason or None,
            "recovery_error": final_err,
            **(result.details if isinstance(result.details, dict) else {}),
        },
    }


def _op_list_notebooks(params: dict[str, Any]) -> list[dict[str, Any]]:
    profile_id = str(params["profile_id"])
    notebooks = _call_with_recovery(profile_id, lambda client: client.list_notebooks())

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

    return _call_with_recovery(
        profile_id,
        lambda client: client.query(
            notebook_id=notebook_id,
            query_text=query_text,
            source_ids=source_ids,
            conversation_id=conversation_id,
            timeout=timeout,
            new_conversation=new_conversation,
        ),
    )


def _op_studio_status(params: dict[str, Any]) -> list[dict[str, Any]]:
    profile_id = str(params["profile_id"])
    notebook_id = str(params["notebook_id"])
    res = _call_with_recovery(profile_id, lambda client: client.get_studio_status(notebook_id))
    return res if isinstance(res, list) else []


def _op_share_status(params: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(params["profile_id"])
    notebook_id = str(params["notebook_id"])
    status = _call_with_recovery(profile_id, lambda client: client.get_share_status(notebook_id))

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
    return bool(_call_with_recovery(profile_id, lambda client: client.add_collaborator(notebook_id, email, role=role)))


def _op_get_usage(params: dict[str, Any]) -> dict[str, Any]:
    from notebooklm_tools.services import usage as usage_service

    profile_id = str(params["profile_id"])
    res = _call_with_recovery(profile_id, usage_service.get_usage)
    return res if isinstance(res, dict) else {"windows": [], "tier": ""}


def _op_source_list(params: dict[str, Any]) -> list[dict[str, Any]]:
    profile_id = str(params["profile_id"])
    notebook_id = str(params["notebook_id"])
    res = _call_with_recovery(profile_id, lambda client: client.get_notebook_sources_with_types(notebook_id))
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
