"""Persistent NDJSON RPC worker executed inside the notebooklm-mcp-cli Python runtime.

Avoids repeated cold-start subprocess overhead for high-frequency profile listing,
live auth checks, and notebook listing. Uses only stdlib + notebooklm_tools.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from notebooklm_tools.core.auth import AuthManager
from notebooklm_tools.core.client import NotebookLMClient

_WRITE_LOCK = threading.Lock()
_MAX_WORKERS = max(4, min(16, int(os.environ.get("SUPER_NLM_FLEET_CONCURRENCY", "8")) * 2))


def _emit(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _WRITE_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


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
        return {
            "valid": False,
            "missing_profile": True,
            "reason": f"Profile not found: {profile_id}",
            "email": "",
        }

    result = am.check_validity(live=True, timeout=timeout)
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
    am = AuthManager(profile_id)
    if not am.profile_exists():
        raise RuntimeError(f"Profile not found: {profile_id}")

    profile = am.load_profile(force_reload=True)
    client = NotebookLMClient(
        cookies=profile.cookies,
        csrf_token=profile.csrf_token,
        session_id=profile.session_id,
    )
    notebooks = client.list_notebooks()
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


_OPS = {
    "ping": _op_ping,
    "list_profiles": _op_list_profiles,
    "check_auth": _op_check_auth,
    "list_notebooks": _op_list_notebooks,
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
