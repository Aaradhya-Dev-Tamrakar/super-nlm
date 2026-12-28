"""CLI profile management, login, auth checks, and concurrent notebook fetching."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import backend.config as _config
from backend.config import NLM_EXECUTABLE, SUPER_NLM_FLEET_CONCURRENCY
from backend.models import AccountProfile, Notebook
from backend.nlm.worker import NlmWorkerError, get_nlm_worker
from backend.nlm.worker import should_use_worker as _should_use_worker

logger = logging.getLogger("backend.nlm_client")

_PROFILE_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]{1,64}$")
_MIRROR_PROFILE_FILES = ("cookies.json", "metadata.json", "storage-mode.json")


def mirror_nlm_auth_to_repo(profile_id: str | None = None) -> list[str]:
    """Copy plain-file NotebookLM profile credentials into the gitignored repo mirror (.nlm-auth)."""
    src_root = Path(os.environ.get("NOTEBOOKLM_MCP_CLI_PATH") or (Path.home() / ".notebooklm-mcp-cli"))
    dst_root = Path(_config.NLM_AUTH_MIRROR_DIR)
    if not src_root.exists():
        return []
    try:
        if src_root.resolve() == dst_root.resolve():
            return []
    except OSError:
        pass

    src_profiles = src_root / "profiles"
    if not src_profiles.is_dir():
        return []

    if profile_id is not None:
        if not _PROFILE_ID_RE.match(profile_id):
            return []
        candidates = [src_profiles / profile_id]
    else:
        candidates = sorted((d for d in src_profiles.iterdir() if d.is_dir()), key=lambda d: d.name)

    mirrored: list[str] = []
    for p_dir in candidates:
        if not p_dir.is_dir():
            continue
        files_to_copy = [p_dir / name for name in _MIRROR_PROFILE_FILES if (p_dir / name).is_file()]
        if not any(f.name == "cookies.json" and f.stat().st_size > 0 for f in files_to_copy):
            continue
        target_dir = dst_root / "profiles" / p_dir.name
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            for src_file in files_to_copy:
                if src_file.stat().st_size > 0:
                    shutil.copy2(src_file, target_dir / src_file.name)
            mirrored.append(p_dir.name)
        except OSError as exc:
            logger.debug("Failed to mirror NLM auth for profile '%s': %s", p_dir.name, exc)

    if profile_id is None:
        root_auth = src_root / "auth.json"
        if root_auth.is_file():
            try:
                if root_auth.stat().st_size > 0:
                    dst_root.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(root_auth, dst_root / "auth.json")
            except OSError as exc:
                logger.debug("Failed to mirror root auth.json: %s", exc)

    return mirrored


def _facade():
    import backend.nlm_client as facade

    return facade


async def get_cli_profiles() -> dict[str, str]:
    """
    Discover known CLI profiles and associated emails.
    Uses the persistent notebooklm_tools worker when available, falling back to 'nlm login profile list'.
    Returns a dict of {profile_id: email}.
    """
    facade = _facade()
    if _should_use_worker(facade):
        try:
            result = await get_nlm_worker().call("list_profiles", timeout=15.0)
            if isinstance(result, dict):
                return {str(k): str(v or "") for k, v in result.items()}
        except NlmWorkerError as exc:
            logger.debug("Worker list_profiles failed, falling back to CLI: %s", exc)

    res = await facade.run_nlm_cmd(["login", "profile", "list"], timeout=15)
    profiles = {}
    if res["success"]:
        for raw_line in res["stdout"].splitlines():
            line = raw_line.strip()
            if ":" in line and not line.startswith("Available"):
                parts = line.split(":", 1)
                p_id = parts[0].strip()
                p_email = parts[1].strip()
                profiles[p_id] = p_email
    return profiles


async def fetch_notebooks_for_profile(profile: AccountProfile, retries: int = 1) -> list[Notebook]:
    """
    Fetches all notebooks for a given profile with error resilience and transient retry.
    """
    facade = _facade()
    if _should_use_worker(facade):
        try:
            data = await get_nlm_worker().call(
                "list_notebooks",
                {"profile_id": profile.id},
                timeout=45.0,
            )
            if isinstance(data, list):
                return [
                    Notebook(
                        id=item.get("id", ""),
                        title=item.get("title") or "Untitled Notebook",
                        source_count=item.get("source_count", 0),
                        updated_at=item.get("updated_at"),
                        profileId=profile.id,
                        profileName=profile.displayName,
                        profileEmail=profile.email,
                        tier=profile.tier,
                        color=profile.color,
                    )
                    for item in data
                ]
        except NlmWorkerError as exc:
            logger.debug("Worker list_notebooks failed for '%s', falling back to CLI: %s", profile.id, exc)

    res = await facade.run_nlm_cmd(["notebook", "list", "--profile", profile.id, "--json"], timeout=45)
    if not res["success"] and retries > 0:
        logger.info(f"Retrying notebook fetch for profile '{profile.id}' in 1.5s...")
        await asyncio.sleep(1.5)
        return await fetch_notebooks_for_profile(profile, retries=retries - 1)

    if not res["success"]:
        err_msg = (res.get("stderr") or "").strip() or (res.get("stdout") or "").strip() or "Unknown error"
        logger.warning(f"Failed to fetch notebooks for profile {profile.id}: {err_msg}")
        raise RuntimeError(f"Failed to fetch notebooks for profile {profile.id}: {err_msg}")

    try:
        data = json.loads(res["stdout"])
        notebooks = []
        for item in data:
            notebooks.append(
                Notebook(
                    id=item.get("id", ""),
                    title=item.get("title") or "Untitled Notebook",
                    source_count=item.get("source_count", 0),
                    updated_at=item.get("updated_at"),
                    profileId=profile.id,
                    profileName=profile.displayName,
                    profileEmail=profile.email,
                    tier=profile.tier,
                    color=profile.color,
                )
            )
        return notebooks
    except Exception as e:
        logger.error(f"Error parsing JSON from profile {profile.id}: {e}")
        raise RuntimeError(f"Invalid JSON response from profile {profile.id}: {e}") from e


def _is_missing_profile_error(err_text: str) -> bool:
    lower = (err_text or "").lower()
    return any(
        needle in lower
        for needle in (
            "profile not found",
            "not logged in",
            "no credentials",
            "no_tokens",
            "not_configured",
            "create a profile",
        )
    )


def summarize_error_line(err_text: str, max_len: int = 240) -> str:
    """Extract the concise root-cause line from a CLI/worker error or multi-line traceback."""
    lines = [ln.strip() for ln in (err_text or "").splitlines() if ln.strip()]
    if not lines:
        return "Unknown error"
    lower = (err_text or "").lower()
    summary = lines[-1] if "traceback" in lower or len(lines) > 1 else lines[0]
    return summary if len(summary) <= max_len else summary[: max_len - 3] + "..."


def classify_profile_error(
    err_text: str,
    *,
    missing_profile: bool = False,
    explicit_kind: str | None = None,
) -> tuple[str, str, str]:
    """Classify a profile auth/sync error into (status, error_kind, summary).

    Ensures runtime crashes (e.g. ImportError), network errors, rate limits, and
    transient failures are never misclassified as 'expired' (which could mislead
    users into re-authenticating or clicking 'Remove All Expired').
    """
    summary = summarize_error_line(err_text)
    if missing_profile or explicit_kind == "missing_profile" or _is_missing_profile_error(err_text):
        return "not_logged_in", "missing_profile", summary

    valid_kinds = {
        "runtime_error": "error",
        "network_error": "error",
        "rate_limited": "error",
        "transient_error": "error",
        "auth_expired": "expired",
        "unknown": "error",
    }
    if explicit_kind in valid_kinds:
        return valid_kinds[explicit_kind], explicit_kind, summary

    lower = (err_text or "").lower()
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
        return "error", "runtime_error", summary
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
        return "error", "network_error", summary
    if any(n in lower for n in ("429", "rate limit", "rate_limit", "too many requests", "resource_exhausted", "quota")):
        return "error", "rate_limited", summary
    if any(n in lower for n in ("500", "502", "503", "504", "transient", "unavailable", "bad gateway")):
        return "error", "transient_error", summary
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
        return "expired", "auth_expired", summary
    return "error", "unknown", summary


async def fetch_all_notebooks_concurrently(
    profiles: list[AccountProfile],
    fallback_cached: list[Notebook] | None = None,
) -> dict[str, Any]:
    """
    Fetches notebooks for all profiles with bounded concurrency (SUPER_NLM_FLEET_CONCURRENCY).
    Retains cached notebooks if a profile fails to sync.
    """
    sem = asyncio.Semaphore(SUPER_NLM_FLEET_CONCURRENCY)
    facade = _facade()

    async def _fetch_with_sem(p: AccountProfile):
        async with sem:
            return await facade.fetch_notebooks_for_profile(p)

    tasks = [_fetch_with_sem(p) for p in profiles]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    all_notebooks: list[Notebook] = []
    profile_counts: dict[str, int] = {}
    cached_by_profile: dict[str, list[Notebook]] = {}
    if fallback_cached:
        for n in fallback_cached:
            cached_by_profile.setdefault(n.profileId, []).append(n)

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for profile, res in zip(profiles, results, strict=False):
        profile.lastAuthCheck = now_iso
        if isinstance(res, list):
            all_notebooks.extend(res)
            profile_counts[profile.id] = len(res)
            profile.status = "connected"
            profile.notebookCount = len(res)
            profile.lastError = None
            profile.errorKind = None
        else:
            err_str = str(res).strip()
            if err_str.startswith("Failed to fetch notebooks for profile"):
                err_str = err_str.split(":", 1)[-1].strip()
            logger.warning(f"Profile '{profile.id}' sync failed: {err_str}")
            existing = cached_by_profile.get(profile.id, [])
            if existing:
                all_notebooks.extend(existing)
                profile_counts[profile.id] = len(existing)
                profile.notebookCount = len(existing)
            else:
                profile_counts[profile.id] = 0
                profile.notebookCount = 0
            status, error_kind, summary = classify_profile_error(err_str)
            profile.status = status
            profile.errorKind = error_kind
            profile.lastError = None if status == "not_logged_in" else summary

    all_notebooks.sort(key=lambda n: n.updated_at or "", reverse=True)
    return {
        "notebooks": all_notebooks,
        "profile_counts": profile_counts,
    }


def _status_message(status: str, error_kind: str) -> str:
    if status == "not_logged_in":
        return "Account has not been signed in yet"
    if status == "expired":
        return "Authentication expired or relogin required"
    labels = {
        "runtime_error": "CLI/worker runtime error (not an expired login)",
        "network_error": "Network or timeout error reaching NotebookLM (credentials may be valid)",
        "rate_limited": "Rate limited or quota temporarily exceeded",
        "transient_error": "Temporary NotebookLM backend error (retry shortly)",
    }
    return labels.get(error_kind, "Sync error (not confirmed as expired login)")


async def check_profile_auth_status(profile: AccountProfile, timeout: int = 20) -> dict[str, Any]:
    """
    Probes authentication status for a single profile with automatic token/session recovery.
    Uses the persistent notebooklm_tools worker when available, falling back to 'nlm login --check -p <id>'.
    Updates profile status, errorKind, and concise root-cause lastError.
    """
    facade = _facade()
    if _should_use_worker(facade):
        try:
            worker_res = await get_nlm_worker().call(
                "check_auth",
                {"profile_id": profile.id, "timeout": float(timeout)},
                timeout=float(timeout) + 5.0,
            )
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            profile.lastAuthCheck = now_iso
            if worker_res.get("valid"):
                recovered = bool(worker_res.get("recovered"))
                profile.status = "connected"
                profile.lastError = None
                profile.errorKind = None
                if recovered:
                    profile.lastRecoveredAt = now_iso
                mirror_nlm_auth_to_repo(profile.id)
                parsed_email = str(worker_res.get("email") or "").strip()
                if parsed_email and "@" in parsed_email:
                    profile.email = parsed_email
                return {
                    "profile_id": profile.id,
                    "status": "connected",
                    "is_valid": True,
                    "recovered": recovered,
                    "error_kind": "ok",
                    "message": (
                        "Recovered session automatically (refreshed stale tokens)"
                        if recovered
                        else "Authentication is valid"
                    ),
                    "details": str(worker_res.get("details") or "valid"),
                }
            err_msg = str(worker_res.get("reason") or "Authentication session expired or missing cookies")
            status, error_kind, summary = classify_profile_error(
                err_msg,
                missing_profile=bool(worker_res.get("missing_profile")),
                explicit_kind=worker_res.get("error_kind"),
            )
            profile.status = status
            profile.errorKind = error_kind
            profile.lastError = None if status == "not_logged_in" else summary
            return {
                "profile_id": profile.id,
                "status": status,
                "is_valid": False,
                "recovered": False,
                "error_kind": error_kind,
                "message": _status_message(status, error_kind),
                "details": summary,
            }
        except NlmWorkerError as exc:
            logger.debug("Worker check_auth failed for '%s', falling back to CLI: %s", profile.id, exc)

    res = await facade.run_nlm_cmd(["login", "--check", "-p", profile.id], timeout=timeout)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    profile.lastAuthCheck = now_iso

    out = (res.get("stdout") or "").strip()
    err = (res.get("stderr") or "").strip()

    is_valid = res.get("success", False) and ("Authentication valid" in out or "valid" in out.lower())
    if is_valid:
        profile.status = "connected"
        profile.lastError = None
        profile.errorKind = None
        mirror_nlm_auth_to_repo(profile.id)
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("account:"):
                parsed_email = stripped.split(":", 1)[1].strip()
                if parsed_email and "@" in parsed_email:
                    profile.email = parsed_email
                break
        return {
            "profile_id": profile.id,
            "status": "connected",
            "is_valid": True,
            "recovered": False,
            "error_kind": "ok",
            "message": "Authentication is valid",
            "details": out,
        }

    err_msg = err or out or "Authentication session expired or missing cookies"
    status, error_kind, summary = classify_profile_error(err_msg)
    profile.status = status
    profile.errorKind = error_kind
    profile.lastError = None if status == "not_logged_in" else summary
    return {
        "profile_id": profile.id,
        "status": status,
        "is_valid": False,
        "recovered": False,
        "error_kind": error_kind,
        "message": _status_message(status, error_kind),
        "details": summary,
    }


def _nlm_chrome_profile_dir(profile_id: str) -> Path:
    base = Path(os.environ.get("NOTEBOOKLM_MCP_CLI_PATH") or (Path.home() / ".notebooklm-mcp-cli"))
    return base / "chrome-profiles" / profile_id


def _clear_stale_chrome_locks(profile_id: str) -> list[str]:
    """Remove stale Chromium lock artifacts for a single NLM profile (never touches daily Chrome)."""
    profile_dir = _nlm_chrome_profile_dir(profile_id)
    removed: list[str] = []
    if not profile_dir.is_dir():
        return removed
    for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie", "lockfile"):
        lock_path = profile_dir / lock_name
        if lock_path.exists() or lock_path.is_symlink():
            try:
                lock_path.unlink()
                removed.append(lock_name)
            except OSError as exc:
                logger.debug("Could not remove Chrome lock '%s' for profile '%s': %s", lock_name, profile_id, exc)
    return removed


def launch_cli_login(profile_id: str, clear: bool = True):
    """
    Launches an interactive console window running 'nlm login --profile <id> [--clear]'
    so the user can log into their Google account with Chrome.
    """
    if not re.match(r"^[a-zA-Z0-9_\-]{1,64}$", profile_id):
        raise ValueError(f"Invalid profile_id: {profile_id}")

    _clear_stale_chrome_locks(profile_id)

    flags = ["login", "--profile", profile_id]
    if clear:
        flags.append("--clear")

    cmd_args = [NLM_EXECUTABLE, *flags]
    child_env = os.environ.copy()
    if not child_env.get("NLM_AUTH_STORAGE", "").strip():
        child_env["NLM_AUTH_STORAGE"] = "file"

    if sys.platform == "win32":
        quoted_cmd = subprocess.list2cmdline(cmd_args)
        console_cmd = (
            f'cmd.exe /c "echo Logging in to Super-NLM profile: {profile_id}... '
            f'&& {quoted_cmd} '
            f'|| ((if errorlevel 21 if not errorlevel 22 '
            f'(echo. & echo Profile Chrome instance is still locked ^(code 21^). '
            f'Close any leftover Chrome window for {profile_id} or run: scripts\\login_station.ps1 -ProfileIds {profile_id}) '
            f'else (echo. & echo Login failed or was cancelled.)) & pause)"'
        )
        return subprocess.Popen(
            console_cmd,
            env=child_env,
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )

    logger.info(f"Launching login CLI for profile: {profile_id}")
    return subprocess.Popen(cmd_args, env=child_env)


def _nlm_profiles_root() -> Path:
    return Path(os.environ.get("NOTEBOOKLM_MCP_CLI_PATH") or (Path.home() / ".notebooklm-mcp-cli")) / "profiles"


def _remove_mirrored_auth_dir(profile_id: str) -> None:
    if not _PROFILE_ID_RE.match(profile_id):
        return
    mirror_dir = Path(_config.NLM_AUTH_MIRROR_DIR) / "profiles" / profile_id
    if mirror_dir.exists():
        shutil.rmtree(mirror_dir, ignore_errors=True)


async def delete_cli_profile(profile_id: str) -> bool:
    _remove_mirrored_auth_dir(profile_id)
    profiles_root = _nlm_profiles_root()
    if profiles_root.is_dir() and not (profiles_root / profile_id).exists():
        logger.debug("Skipping 'nlm login profile delete %s': profile directory not found", profile_id)
        return True
    res = await _facade().run_nlm_cmd(["login", "profile", "delete", profile_id], timeout=15)
    return res["success"]


async def delete_cli_profiles_batch(profile_ids: list[str]) -> dict[str, bool]:
    unique_ids = list(dict.fromkeys(profile_ids))
    if not unique_ids:
        return {}
    sem = asyncio.Semaphore(max(1, SUPER_NLM_FLEET_CONCURRENCY))
    facade = _facade()

    async def _delete_one(pid: str) -> tuple[str, bool]:
        async with sem:
            try:
                ok = await facade.delete_cli_profile(pid)
            except Exception as exc:
                logger.warning("Failed to delete CLI profile '%s': %s", pid, exc)
                ok = False
            return pid, ok

    pairs = await asyncio.gather(*(_delete_one(pid) for pid in unique_ids))
    return dict(pairs)


async def rename_cli_profile(old_id: str, new_id: str) -> bool:
    res = await _facade().run_nlm_cmd(["login", "profile", "rename", old_id, new_id], timeout=15)
    return res.get("success", False)
