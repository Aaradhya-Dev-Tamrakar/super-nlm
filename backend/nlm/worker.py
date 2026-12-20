"""Async client for the persistent notebooklm_tools NDJSON worker process."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

from backend.nlm import process as _process
from backend.nlm.process import _bind_to_nlm_job, _resolve_nlm_python

logger = logging.getLogger("backend.nlm_worker")

_WORKER_ENTRY = Path(__file__).with_name("worker_entry.py")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


class NlmWorkerError(RuntimeError):
    """Raised when the persistent worker cannot fulfill a request."""


class NlmWorkerClient:
    """Manages a single warm worker subprocess with concurrent NDJSON RPC calls."""

    def __init__(self, python_executable: str | None = None, entry_script: Path | None = None) -> None:
        self._python_override = python_executable
        self._entry_script = entry_script or _WORKER_ENTRY
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._pending: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future[Any]]] = {}

    def _resolve_python(self) -> str | None:
        if self._python_override:
            return self._python_override
        return _resolve_nlm_python()

    def is_available(self) -> bool:
        if os.environ.get("SUPER_NLM_USE_WORKER", "1").strip().lower() in ("0", "false", "no", "off"):
            return False
        py_exe = self._resolve_python()
        return bool(py_exe and self._entry_script.is_file())

    def _fail_all_pending(self, exc: Exception) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for loop, fut in pending:
            if not fut.done():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(fut.set_exception, exc)

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        stdout = proc.stdout
        try:
            if stdout is None:
                return
            for line in stdout:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    msg = json.loads(stripped)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON line from nlm worker: %s", stripped[:200])
                    continue
                req_id = msg.get("id")
                if not req_id:
                    continue
                with self._lock:
                    entry = self._pending.pop(req_id, None)
                if entry is None:
                    continue
                loop, fut = entry
                if fut.done():
                    continue
                if msg.get("ok"):
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(fut.set_result, msg.get("result"))
                else:
                    err = NlmWorkerError(msg.get("error") or "Worker request failed")
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(fut.set_exception, err)
        except Exception as exc:
            logger.debug("NLM worker reader exited with error: %s", exc)
        finally:
            self._fail_all_pending(NlmWorkerError("NLM worker process exited unexpectedly"))

    def _ensure_started(self) -> subprocess.Popen[str]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            py_exe = self._resolve_python()
            if not py_exe:
                raise NlmWorkerError("notebooklm_tools Python runtime not found")
            if not self._entry_script.is_file():
                raise NlmWorkerError(f"Worker entry script not found: {self._entry_script}")

            extra_kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                extra_kwargs["creationflags"] = _CREATE_NO_WINDOW

            env = os.environ.copy()
            env.setdefault("PYTHONUNBUFFERED", "1")
            env.setdefault("PYTHONIOENCODING", "utf-8")

            proc = subprocess.Popen(
                [py_exe, "-u", str(self._entry_script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **extra_kwargs,
            )
            _bind_to_nlm_job(proc)
            self._proc = proc
            self._reader_thread = threading.Thread(
                target=self._reader_loop,
                args=(proc,),
                daemon=True,
                name="nlm-worker-reader",
            )
            self._reader_thread.start()
            return proc

    def shutdown(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                with contextlib.suppress(OSError):
                    proc.kill()
        self._fail_all_pending(NlmWorkerError("NLM worker shut down"))

    async def call(self, op: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> Any:
        last_err: Exception | None = None
        for attempt in range(2):
            proc = self._ensure_started()
            loop = asyncio.get_running_loop()
            req_id = uuid.uuid4().hex
            fut: asyncio.Future[Any] = loop.create_future()
            with self._lock:
                self._pending[req_id] = (loop, fut)
            payload = json.dumps({"id": req_id, "op": op, "params": params or {}}, separators=(",", ":")) + "\n"
            try:
                with self._write_lock:
                    if proc.stdin is None:
                        raise NlmWorkerError("NLM worker stdin unavailable")
                    proc.stdin.write(payload)
                    proc.stdin.flush()
            except OSError as exc:
                with self._lock:
                    self._pending.pop(req_id, None)
                self.shutdown()
                last_err = NlmWorkerError(f"Failed writing to NLM worker: {exc}")
                if attempt == 0:
                    continue
                raise last_err from exc

            try:
                return await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError as exc:
                with self._lock:
                    self._pending.pop(req_id, None)
                raise NlmWorkerError(f"NLM worker op '{op}' timed out after {timeout}s") from exc
            except NlmWorkerError as exc:
                last_err = exc
                if "exited unexpectedly" in str(exc) and attempt == 0:
                    continue
                raise
        raise last_err or NlmWorkerError(f"NLM worker op '{op}' failed")


_worker_client = NlmWorkerClient()


def get_nlm_worker() -> NlmWorkerClient:
    return _worker_client


def should_use_worker(facade: Any) -> bool:
    """Return True when the warm worker is available and CLI execution is not mocked."""
    return facade.run_nlm_cmd is _process.run_nlm_cmd and get_nlm_worker().is_available()


def shutdown_nlm_worker() -> None:
    _worker_client.shutdown()


atexit.register(shutdown_nlm_worker)
