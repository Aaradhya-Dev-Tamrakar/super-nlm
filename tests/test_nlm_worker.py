"""Tests for the persistent notebooklm_tools NDJSON worker client and Chrome lock cleanup."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.models import AccountProfile
from backend.nlm import profiles as profiles_mod
from backend.nlm.worker import NlmWorkerClient, NlmWorkerError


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
