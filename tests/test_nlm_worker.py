"""Tests for the persistent notebooklm_tools NDJSON worker client and Chrome lock cleanup."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.models import AccountProfile
from backend.nlm import profiles as profiles_mod
from backend.nlm import query as query_mod
from backend.nlm import sharing as sharing_mod
from backend.nlm import studio as studio_mod
from backend.nlm.worker import NlmWorkerClient, NlmWorkerError
from backend.studio_service import StudioCommandError


def _write_fake_worker(tmp_path: Path) -> Path:
    script = tmp_path / "fake_worker.py"
    script.write_text(
        """
import json, sys, threading, time
lock = threading.Lock()
def emit(obj):
    with lock:
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()
def handle(raw):
    req = json.loads(raw)
    rid = req["id"]
    op = req["op"]
    params = req.get("params") or {}
    if op == "echo":
        delay = float(params.get("delay", 0.0))
        if delay:
            time.sleep(delay)
        emit({"id": rid, "ok": True, "result": {"value": params.get("value"), "delay": delay}})
    elif op == "fail":
        emit({"id": rid, "ok": False, "error": "boom"})
    else:
        emit({"id": rid, "ok": False, "error": f"unknown:{op}"})
threads = []
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    t = threading.Thread(target=handle, args=(line,), daemon=True)
    t.start()
    threads.append(t)
for t in threads:
    t.join(timeout=2)
""",
        encoding="utf-8",
    )
    return script


@pytest.mark.asyncio
async def test_worker_concurrent_demux_and_error_handling(tmp_path: Path):
    script = _write_fake_worker(tmp_path)
    client = NlmWorkerClient(python_executable=sys.executable, entry_script=script)
    try:
        slow, fast = await asyncio.gather(
            client.call("echo", {"value": "slow", "delay": 0.12}, timeout=5.0),
            client.call("echo", {"value": "fast", "delay": 0.0}, timeout=5.0),
        )
        assert slow["value"] == "slow"
        assert fast["value"] == "fast"

        with pytest.raises(NlmWorkerError, match="boom"):
            await client.call("fail", timeout=5.0)
    finally:
        client.shutdown()


@pytest.mark.asyncio
async def test_worker_timeout_raises_worker_error(tmp_path: Path):
    script = _write_fake_worker(tmp_path)
    client = NlmWorkerClient(python_executable=sys.executable, entry_script=script)
    try:
        with pytest.raises(NlmWorkerError, match="timed out"):
            await client.call("echo", {"value": "hang", "delay": 1.0}, timeout=0.1)
    finally:
        client.shutdown()


@pytest.mark.asyncio
async def test_check_profile_auth_status_falls_back_to_cli_on_worker_error():
    profile = AccountProfile(id="proj", displayName="Project", email="", tier="pro", status="checking")
    fake_worker = AsyncMock()
    fake_worker.is_available = lambda: True
    fake_worker.call = AsyncMock(side_effect=NlmWorkerError("worker unavailable"))

    mock_cli = AsyncMock(
        return_value={
            "success": True,
            "stdout": "✓ Authentication valid!\n  Account: proj@gmail.com\n",
            "stderr": "",
        }
    )

    with (
        patch.object(profiles_mod, "get_nlm_worker", return_value=fake_worker),
        patch.object(profiles_mod, "_should_use_worker", return_value=True),
        patch("backend.nlm_client.run_nlm_cmd", mock_cli),
    ):
        res = await profiles_mod.check_profile_auth_status(profile)

    assert res["is_valid"] is True
    assert profile.status == "connected"
    assert profile.email == "proj@gmail.com"
    mock_cli.assert_awaited_once()


@pytest.mark.asyncio
async def test_query_notebook_worker_happy_path_and_fallback():
    fake_worker = AsyncMock()
    fake_worker.call = AsyncMock(
        return_value={"answer": "42", "citations": [{"id": "c1"}], "conversation_id": "conv-1"}
    )
    with (
        patch.object(query_mod, "should_use_worker", return_value=True),
        patch.object(query_mod, "get_nlm_worker", return_value=fake_worker),
    ):
        res = await query_mod.query_notebook("default", "nb-1", "What is the answer?", source_ids="s1,s2")
    assert res["success"] is True
    assert res["answer"] == "42"
    assert res["conversationId"] == "conv-1"
    assert fake_worker.call.call_args.args[1]["source_ids"] == ["s1", "s2"]

    fake_worker.call = AsyncMock(side_effect=NlmWorkerError("worker down"))
    mock_cli = AsyncMock(
        return_value={
            "success": True,
            "stdout": json.dumps({"answer": "cli-42", "citations": [], "conversation_id": "conv-2"}),
            "stderr": "",
        }
    )
    with (
        patch.object(query_mod, "should_use_worker", return_value=True),
        patch.object(query_mod, "get_nlm_worker", return_value=fake_worker),
        patch("backend.nlm_client.run_nlm_cmd", mock_cli),
    ):
        res_fb = await query_mod.query_notebook("default", "nb-1", "What?")
    assert res_fb["success"] is True
    assert res_fb["answer"] == "cli-42"
    mock_cli.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_studio_status_worker_happy_path_and_fallback():
    fake_worker = AsyncMock()
    fake_worker.call = AsyncMock(return_value=[{"id": "a1", "type": "video", "status": "completed"}])
    with (
        patch.object(studio_mod, "should_use_worker", return_value=True),
        patch.object(studio_mod, "get_nlm_worker", return_value=fake_worker),
    ):
        items = await studio_mod.get_studio_status("default", "nb-1")
    assert items == [{"id": "a1", "type": "video", "status": "completed"}]

    fake_worker.call = AsyncMock(side_effect=NlmWorkerError("worker down"))
    mock_cli = AsyncMock(
        return_value={"success": True, "stdout": json.dumps([{"id": "a2", "status": "completed"}]), "stderr": ""}
    )
    with (
        patch.object(studio_mod, "should_use_worker", return_value=True),
        patch.object(studio_mod, "get_nlm_worker", return_value=fake_worker),
        patch("backend.nlm_client.run_nlm_cmd", mock_cli),
    ):
        items_fb = await studio_mod.get_studio_status("default", "nb-1")
    assert items_fb == [{"id": "a2", "status": "completed"}]
    mock_cli.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_notebook_shared_worker_paths_and_fallback():
    # Already shared
    fake_worker = AsyncMock()
    fake_worker.call = AsyncMock(
        return_value={"collaborators": [{"email": "peer@gmail.com", "role": "editor", "is_pending": False}]}
    )
    with (
        patch.object(sharing_mod, "should_use_worker", return_value=True),
        patch.object(sharing_mod, "get_nlm_worker", return_value=fake_worker),
    ):
        assert await sharing_mod.ensure_notebook_shared("nb-1", "default", "peer@gmail.com") is True
    assert fake_worker.call.await_count == 1

    # Pending invite raises StudioCommandError
    fake_worker.call = AsyncMock(
        return_value={"collaborators": [{"email": "peer@gmail.com", "role": "editor", "is_pending": True}]}
    )
    with (
        patch.object(sharing_mod, "should_use_worker", return_value=True),
        patch.object(sharing_mod, "get_nlm_worker", return_value=fake_worker),
        pytest.raises(StudioCommandError),
    ):
        await sharing_mod.ensure_notebook_shared("nb-1", "default", "peer@gmail.com")

    # Invite when absent
    fake_worker.call = AsyncMock(side_effect=[{"collaborators": []}, True])
    with (
        patch.object(sharing_mod, "should_use_worker", return_value=True),
        patch.object(sharing_mod, "get_nlm_worker", return_value=fake_worker),
    ):
        assert await sharing_mod.ensure_notebook_shared("nb-1", "default", "new@gmail.com") is True
    assert fake_worker.call.await_count == 2
    assert fake_worker.call.call_args_list[1].args[0] == "share_invite"

    # Fallback on worker error
    fake_worker.call = AsyncMock(side_effect=NlmWorkerError("worker down"))
    mock_cli = AsyncMock(
        return_value={
            "success": True,
            "stdout": json.dumps({"collaborators": [{"email": "peer@gmail.com", "is_pending": False}]}),
            "stderr": "",
        }
    )
    with (
        patch.object(sharing_mod, "should_use_worker", return_value=True),
        patch.object(sharing_mod, "get_nlm_worker", return_value=fake_worker),
        patch("backend.nlm_client.run_nlm_cmd", mock_cli),
    ):
        assert await sharing_mod.ensure_notebook_shared("nb-1", "default", "peer@gmail.com") is True
    mock_cli.assert_awaited_once()


def test_clear_stale_chrome_locks_only_removes_lock_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path))
    p_dir = tmp_path / "chrome-profiles" / "project"
    p_dir.mkdir(parents=True)
    for name in ("SingletonLock", "lockfile", "Preferences"):
        (p_dir / name).write_text("x", encoding="utf-8")

    removed = profiles_mod._clear_stale_chrome_locks("project")
    assert set(removed) == {"SingletonLock", "lockfile"}
    assert not (p_dir / "SingletonLock").exists()
    assert not (p_dir / "lockfile").exists()
    assert (p_dir / "Preferences").exists()


@pytest.mark.asyncio
async def test_fetch_profile_usage_worker_happy_path_and_fallback():
    from backend.nlm import usage as usage_mod

    profile = AccountProfile(id="default", displayName="Primary", email="a@gmail.com", tier="pro", status="connected")
    fake_worker = AsyncMock()
    fake_worker.call = AsyncMock(
        return_value={
            "windows": [
                {"window": "rolling", "percent_used": 12.345, "percent_remaining": 87.655, "resets_at": "2026-12-20T22:00:00Z"}
            ],
            "tier": "NOTEBOOKLM_TIER_PRO_CONSUMER_USER",
        }
    )
    with (
        patch.object(usage_mod, "should_use_worker", return_value=True),
        patch.object(usage_mod, "get_nlm_worker", return_value=fake_worker),
    ):
        res = await usage_mod.fetch_profile_usage(profile)

    assert res.status == "connected"
    assert res.windows[0].percent_used == 12.35
    assert res.tier == "pro"

    fake_worker.call = AsyncMock(side_effect=NlmWorkerError("worker down"))
    mock_cli = AsyncMock(
        return_value={
            "success": True,
            "stdout": json.dumps({"windows": [{"window": "rolling", "percent_used": 5.0, "percent_remaining": 95.0}]}),
            "stderr": "",
        }
    )
    with (
        patch.object(usage_mod, "should_use_worker", return_value=True),
        patch.object(usage_mod, "get_nlm_worker", return_value=fake_worker),
        patch("backend.nlm_client.run_nlm_cmd", mock_cli),
    ):
        res_fb = await usage_mod.fetch_profile_usage(profile)
    assert res_fb.status == "connected"
    assert res_fb.windows[0].percent_used == 5.0
    mock_cli.assert_awaited_once()


@pytest.mark.asyncio
async def test_studio_service_worker_dispatch_and_fallback():
    from backend import studio_service

    fake_worker = AsyncMock()
    fake_worker.is_available = lambda: True

    async def fake_call(op, params, timeout=45.0):
        if op == "source_list":
            return [{"id": "s1", "title": "Lecture 1"}]
        if op == "studio_status":
            return [{"id": "a1", "type": "slide_deck", "status": "completed"}]
        if op == "share_status":
            return {"is_public": False, "collaborators": [{"email": "a@gmail.com", "role": "owner", "is_pending": False}]}
        raise AssertionError(f"Unexpected op: {op}")

    fake_worker.call = AsyncMock(side_effect=fake_call)
    p = AccountProfile(id="default", displayName="Primary", email="a@gmail.com", tier="pro", status="connected")

    from backend.nlm import process as process_mod

    with (
        patch.object(studio_service, "run_nlm_cmd", process_mod.run_nlm_cmd),
        patch.object(studio_service, "get_nlm_worker", return_value=fake_worker),
        patch.object(studio_service, "get_cached_notebooks", new_callable=AsyncMock, return_value=[]),
        patch.object(studio_service, "get_profiles", new_callable=AsyncMock, return_value=[p]),
    ):
        srcs = await studio_service.sources("nb-1", "default")
        arts = await studio_service.artifacts("nb-1", "default")
        share = await studio_service.get_share_status("nb-1", "default")

    assert srcs == [{"id": "s1", "title": "Lecture 1"}]
    assert arts[0]["type"] == "slides"
    assert share["success"] is True
    assert share["accounts"][0]["role"] == "owner"

    # Fallback to run_nlm_cmd when worker raises NlmWorkerError
    fake_worker.call = AsyncMock(side_effect=NlmWorkerError("worker down"))
    with (
        patch.object(studio_service, "run_nlm_cmd", process_mod.run_nlm_cmd),
        patch.object(studio_service, "get_nlm_worker", return_value=fake_worker),
    ):
        handled, _ = await studio_service._try_worker_inspect(["source", "list", "nb-1"], "nb-1", "default")
    assert handled is False


@pytest.mark.asyncio
async def test_batch_share_notebooks_uses_worker_helpers():
    p_owner = AccountProfile(id="default", displayName="Primary", email="owner@gmail.com", tier="pro", status="connected")
    p_peer = AccountProfile(id="peer", displayName="Peer", email="peer@gmail.com", tier="standard", status="connected")

    fake_worker = AsyncMock()
    fake_worker.call = AsyncMock(
        side_effect=[
            {"collaborators": [{"email": "owner@gmail.com", "role": "owner", "is_pending": False}]},
            True,
        ]
    )
    with (
        patch.object(sharing_mod, "should_use_worker", return_value=True),
        patch.object(sharing_mod, "get_nlm_worker", return_value=fake_worker),
        patch("backend.storage.get_profiles", new_callable=AsyncMock, return_value=[p_owner, p_peer]),
        patch("backend.storage.get_cached_notebooks", new_callable=AsyncMock, return_value=[]),
        patch("backend.storage.get_sharing_rules", new_callable=AsyncMock, return_value={}),
    ):
        res = await sharing_mod.batch_share_notebooks_to_accounts(["nb-1"], target_profile_ids=["peer"], role="editor")

    assert res["shared"] == 1
    assert fake_worker.call.call_args_list[0].args[0] == "share_status"
    assert fake_worker.call.call_args_list[1].args[0] == "share_invite"


def test_worker_telemetry_and_fleet_worker_endpoints(tmp_path: Path):
    from fastapi.testclient import TestClient

    from backend.app import app

    script = _write_fake_worker(tmp_path)
    fake_client = NlmWorkerClient(python_executable=sys.executable, entry_script=script)
    try:
        res_echo = asyncio.run(fake_client.call("echo", {"value": "ok"}, timeout=5.0))
        assert res_echo["value"] == "ok"
        with pytest.raises(NlmWorkerError):
            asyncio.run(fake_client.call("fail", timeout=5.0))
        stats = fake_client.get_stats()
        assert stats["running"] is True
        assert stats["total_calls"] == 2
        assert stats["total_errors"] == 1
        assert stats["ops"]["echo"]["calls"] == 1
        assert stats["ops"]["fail"]["errors"] == 1
    finally:
        fake_client.shutdown()

    mock_worker = AsyncMock()
    mock_worker.get_stats = lambda: {
        "enabled": True,
        "running": True,
        "pid": 12345,
        "uptime_sec": 12.5,
        "restarts": 0,
        "inflight": 0,
        "total_calls": 4,
        "total_errors": 0,
        "ops": {},
    }
    mock_worker.call = AsyncMock(return_value={"pid": 12345, "cached_clients": ["default"], "cached_client_count": 1})
    mock_worker.restart = AsyncMock(return_value={"restarted": True, "stats": {"running": True}})

    client = TestClient(app)
    with patch("backend.nlm.worker.get_nlm_worker", return_value=mock_worker):
        r_get = client.get("/api/fleet/worker")
        r_post = client.post("/api/fleet/worker/restart")

    assert r_get.status_code == 200
    body = r_get.json()
    assert body["pid"] == 12345
    assert body["cached_client_count"] == 1
    assert r_post.status_code == 200
    assert r_post.json()["restarted"] is True


@pytest.mark.asyncio
async def test_worker_drains_large_stderr_without_deadlock(tmp_path: Path):
    script = tmp_path / "noisy_worker.py"
    script.write_text(
        """
import json, sys
for line in sys.stdin:
    req = json.loads(line.strip())
    for i in range(1200):
        sys.stderr.write(f"stderr-spam-line-{i}-" + ("x" * 90) + "\\n")
    sys.stderr.flush()
    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"done": True}}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    client = NlmWorkerClient(python_executable=sys.executable, entry_script=script)
    try:
        res = await client.call("noisy", timeout=5.0)
        assert res == {"done": True}
        stats = client.get_stats()
        assert stats["recent_stderr"]
        assert any("stderr-spam-line-" in line for line in stats["recent_stderr"])
    finally:
        client.shutdown()


@pytest.mark.asyncio
async def test_drive_sync_get_notebook_sources_worker_and_fallback():
    from backend import drive_sync_service as dss_mod
    from backend.nlm import process as process_mod

    svc = dss_mod.DriveSyncService()
    fake_worker = AsyncMock()
    fake_worker.is_available = lambda: True
    fake_worker.call = AsyncMock(return_value=[{"id": "src-1", "title": "Notes.pdf"}])

    with (
        patch.object(dss_mod, "run_nlm_cmd", process_mod.run_nlm_cmd),
        patch.object(dss_mod, "get_nlm_worker", return_value=fake_worker),
    ):
        items = await svc.get_notebook_sources("nb-1", "default")
    assert items == [{"id": "src-1", "title": "Notes.pdf"}]

    fake_worker.call = AsyncMock(side_effect=NlmWorkerError("worker down"))
    mock_cli = AsyncMock(
        return_value={"success": True, "stdout": json.dumps([{"id": "src-cli", "title": "CLI.pdf"}]), "stderr": ""}
    )
    with (
        patch.object(dss_mod, "get_nlm_worker", return_value=fake_worker),
        patch.object(dss_mod, "run_nlm_cmd", mock_cli),
    ):
        items_fb = await svc.get_notebook_sources("nb-1", "default")
    assert items_fb == [{"id": "src-cli", "title": "CLI.pdf"}]
    mock_cli.assert_awaited_once()


@pytest.mark.asyncio
async def test_rotator_health_includes_worker_telemetry():
    from mcp_server.rotator import AccountRotator

    rot = AccountRotator()
    with (
        patch("mcp_server.rotator.get_profiles", new_callable=AsyncMock, return_value=[]),
        patch("mcp_server.rotator.get_cli_profiles", new_callable=AsyncMock, return_value={}),
    ):
        health = await rot.check_all_profiles_health()

    assert "worker" in health
    assert "running" in health["worker"]
    assert "recent_stderr" in health["worker"]


def test_frontend_worker_status_strip_wiring():
    from tests.frontend_helpers import read_frontend_js_sources

    root = Path(__file__).resolve().parent.parent
    html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    js = read_frontend_js_sources()

    assert 'id="usage-worker-status"' in html
    assert 'id="btn-restart-worker"' in html
    assert "/api/fleet/worker" in js
    assert "/api/fleet/worker/restart" in js

