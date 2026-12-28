"""Tests for self-recoverable NotebookLM auth/RPC and structured error classification."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.models import AccountProfile, Notebook
from backend.nlm import profiles as profiles_mod


def test_classify_profile_error_never_mislabels_non_auth_as_expired():
    tb = (
        "Traceback (most recent call last):\n"
        '  File "pydantic/types.py", line 31, in <module>\n'
        "    from annotated_types import BaseMetadata\n"
        "ImportError: cannot import name 'BaseMetadata' from 'annotated_types' (unknown location)"
    )
    status, kind, summary = profiles_mod.classify_profile_error(tb)
    assert status == "error"
    assert kind == "runtime_error"
    assert summary.startswith("ImportError: cannot import name 'BaseMetadata'")
    assert "\n" not in summary

    assert profiles_mod.classify_profile_error("ReadTimeout: timed out after 20s")[:2] == ("error", "network_error")
    assert profiles_mod.classify_profile_error("HTTP 429 RESOURCE_EXHAUSTED")[:2] == ("error", "rate_limited")
    assert profiles_mod.classify_profile_error("503 Service Unavailable")[:2] == ("error", "transient_error")
    assert profiles_mod.classify_profile_error("Profile not found: foo")[:2] == ("not_logged_in", "missing_profile")
    assert profiles_mod.classify_profile_error("Credentials have expired.")[:2] == ("expired", "auth_expired")
    assert profiles_mod.classify_profile_error("Something completely unexpected")[:2] == ("error", "unknown")


@pytest.mark.asyncio
async def test_check_profile_auth_status_records_auto_recovery():
    profile = AccountProfile(
        id="project",
        displayName="Project",
        email="",
        tier="pro",
        status="expired",
        lastError="old error",
        errorKind="auth_expired",
    )
    fake_worker = AsyncMock()
    fake_worker.call = AsyncMock(
        return_value={
            "valid": True,
            "recovered": True,
            "error_kind": "ok",
            "email": "majorprj79001@gmail.com",
            "details": {"recovery": "confirm_auth_via_api"},
        }
    )

    with (
        patch.object(profiles_mod, "_should_use_worker", return_value=True),
        patch.object(profiles_mod, "get_nlm_worker", return_value=fake_worker),
        patch.object(profiles_mod, "mirror_nlm_auth_to_repo"),
    ):
        res = await profiles_mod.check_profile_auth_status(profile)

    assert res["is_valid"] is True
    assert res["recovered"] is True
    assert res["error_kind"] == "ok"
    assert profile.status == "connected"
    assert profile.lastError is None
    assert profile.errorKind is None
    assert profile.lastRecoveredAt is not None
    assert profile.email == "majorprj79001@gmail.com"


@pytest.mark.asyncio
async def test_check_profile_auth_status_marks_runtime_error_not_expired():
    profile = AccountProfile(id="agy-user0", displayName="Agy User 0", status="connected")
    fake_worker = AsyncMock()
    fake_worker.call = AsyncMock(
        return_value={
            "valid": False,
            "recovered": False,
            "missing_profile": False,
            "error_kind": "runtime_error",
            "reason": "ImportError: cannot import name 'BaseMetadata' from 'annotated_types'",
        }
    )

    with (
        patch.object(profiles_mod, "_should_use_worker", return_value=True),
        patch.object(profiles_mod, "get_nlm_worker", return_value=fake_worker),
    ):
        res = await profiles_mod.check_profile_auth_status(profile)

    assert res["is_valid"] is False
    assert res["status"] == "error"
    assert res["error_kind"] == "runtime_error"
    assert profile.status == "error"
    assert profile.errorKind == "runtime_error"
    assert "not an expired login" in res["message"].lower()


@pytest.mark.asyncio
async def test_fetch_all_notebooks_concurrently_preserves_cache_and_classifies_network_error():
    profile = AccountProfile(id="default", displayName="Primary", email="a@gmail.com", status="connected")
    cached_nb = Notebook(
        id="nb-1",
        title="Cached NB",
        profileId="default",
        profileName="Primary",
        profileEmail="a@gmail.com",
    )

    with patch(
        "backend.nlm_client.fetch_notebooks_for_profile",
        new_callable=AsyncMock,
        side_effect=RuntimeError("Failed to fetch notebooks for profile default: ConnectTimeout: timed out"),
    ):
        result = await profiles_mod.fetch_all_notebooks_concurrently([profile], fallback_cached=[cached_nb])

    assert len(result["notebooks"]) == 1
    assert profile.status == "error"
    assert profile.errorKind == "network_error"
    assert "timed out" in (profile.lastError or "").lower()


def _load_worker_entry_with_stubs(monkeypatch):
    """Import backend.nlm.worker_entry without requiring notebooklm_tools in the test venv."""
    pkg = types.ModuleType("notebooklm_tools")
    core_pkg = types.ModuleType("notebooklm_tools.core")
    auth_mod = types.ModuleType("notebooklm_tools.core.auth")
    client_mod = types.ModuleType("notebooklm_tools.core.client")
    services_pkg = types.ModuleType("notebooklm_tools.services")
    svc_auth_mod = types.ModuleType("notebooklm_tools.services.auth")

    class DummyAuthManager:
        def __init__(self, profile_id=None):
            self.profile_id = profile_id
            self.cookies_file = Path("cookies.json")
            self.metadata_file = Path("metadata.json")

        def profile_exists(self):
            return True

        def check_validity(self, live=True, timeout=12.0):
            return SimpleNamespace(valid=False, reason="expired", details={})

        def load_profile(self, force_reload=False):
            return SimpleNamespace(
                cookies=[{"name": "SID", "value": "x"}],
                csrf_token="old",
                session_id="old-sid",
                build_label="bl-1",
                base_host="notebook.google.com",
            )

    created_kwargs: list[dict] = []

    class DummyClient:
        def __init__(self, **kwargs):
            created_kwargs.append(kwargs)

        def close(self):
            pass

    DummyClient.created_kwargs = created_kwargs

    auth_mod.AuthManager = DummyAuthManager
    client_mod.NotebookLMClient = DummyClient
    svc_auth_mod.confirm_auth_via_api = MagicMock(return_value=(True, None))

    monkeypatch.setitem(sys.modules, "notebooklm_tools", pkg)
    monkeypatch.setitem(sys.modules, "notebooklm_tools.core", core_pkg)
    monkeypatch.setitem(sys.modules, "notebooklm_tools.core.auth", auth_mod)
    monkeypatch.setitem(sys.modules, "notebooklm_tools.core.client", client_mod)
    monkeypatch.setitem(sys.modules, "notebooklm_tools.services", services_pkg)
    monkeypatch.setitem(sys.modules, "notebooklm_tools.services.auth", svc_auth_mod)
    sys.modules.pop("backend.nlm.worker_entry", None)

    import backend.nlm.worker_entry as we

    return we, DummyClient, svc_auth_mod


def test_worker_entry_build_client_forwards_host_build_label_and_profile_name(monkeypatch):
    we, dummy_client, _ = _load_worker_entry_with_stubs(monkeypatch)
    profile = SimpleNamespace(
        cookies=[{"name": "SID", "value": "x"}],
        csrf_token="csrf-1",
        session_id="sid-1",
        build_label="boq_labs-tailwind",
        base_host="notebook.google.com",
    )
    we._build_client("project", profile)
    assert dummy_client.created_kwargs[-1] == {
        "cookies": [{"name": "SID", "value": "x"}],
        "csrf_token": "csrf-1",
        "session_id": "sid-1",
        "build_label": "boq_labs-tailwind",
        "base_host": "notebook.google.com",
        "profile_name": "project",
    }


def test_worker_entry_check_auth_self_recovers_stale_tokens(monkeypatch):
    we, _, svc_auth_mod = _load_worker_entry_with_stubs(monkeypatch)
    res = we._op_check_auth({"profile_id": "project", "timeout": 5.0})
    assert res["valid"] is True
    assert res["recovered"] is True
    assert res["error_kind"] == "ok"
    assert res["details"]["initial_probe_reason"] == "expired"
    svc_auth_mod.confirm_auth_via_api.assert_called_once_with(profile="project")


def test_worker_entry_call_with_recovery_retries_once(monkeypatch):
    we, _, _ = _load_worker_entry_with_stubs(monkeypatch)
    calls = []

    def fake_op(_client):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("AuthenticationError: stale csrf")
        return ["ok"]

    assert we._call_with_recovery("project", fake_op) == ["ok"]
    assert len(calls) == 2
