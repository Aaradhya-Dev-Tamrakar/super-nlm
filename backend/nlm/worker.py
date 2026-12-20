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
import time
import uuid
from collections import deque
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
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=50)
        self._pending: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future[Any]]] = {}
        self._started_at: float | None = None
        self._restarts = 0
        self._total_calls = 0
        self._total_errors = 0
        self._op_stats: dict[str, dict[str, Any]] = {}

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

    def _stderr_reader_loop(self, proc: subprocess.Popen[str]) -> None:
        stderr = proc.stderr
        try:
            if stderr is None:
                return
            for line in stderr:
                stripped = line.rstrip()
                if not stripped:
                    continue
                with self._lock:
                    self._stderr_tail.append(stripped)
                logger.debug("nlm-worker stderr: %s", stripped[:400])
        except Exception as exc:
            logger.debug("NLM worker stderr reader exited with error: %s", exc)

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
            if self._started_at is not None:
                self._restarts += 1
            self._started_at = time.time()
            self._proc = proc
            self._reader_thread = threading.Thread(
                target=self._reader_loop,
                args=(proc,),
                daemon=True,
                name="nlm-worker-reader",
            )
            self._reader_thread.start()
            self._stderr_thread = threading.Thread(
                target=self._stderr_reader_loop,
                args=(proc,),
                daemon=True,
                name="nlm-worker-stderr",
            )
            self._stderr_thread.start()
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

    def _record_call(self, op: str, elapsed_ms: float, ok: bool) -> None:
        with self._lock:
            self._total_calls += 1
            if not ok:
                self._total_errors += 1
            bucket = self._op_stats.setdefault(op, {"calls": 0, "errors": 0, "total_ms": 0.0})
            bucket["calls"] += 1
            if not ok:
                bucket["errors"] += 1
            bucket["total_ms"] += elapsed_ms

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            running = proc is not None and proc.poll() is None
            pid = proc.pid if running and proc is not None else None
            uptime_sec = round(max(0.0, time.time() - self._started_at), 2) if running and self._started_at else 0.0
            ops = {
                op: {
                    "calls": s["calls"],
                    "errors": s["errors"],
                    "avg_ms": round(s["total_ms"] / s["calls"], 1) if s["calls"] else 0.0,
                }
                for op, s in sorted(self._op_stats.items())
            }
            return {
                "enabled": self.is_available(),
                "running": running,
                "pid": pid,
                "uptime_sec": uptime_sec,
                "restarts": self._restarts,
                "inflight": len(self._pending),
                "total_calls": self._total_calls,
                "total_errors": self._total_errors,
                "recent_stderr": list(self._stderr_tail)[-10:],
                "ops": ops,
            }

    async def restart(self) -> dict[str, Any]:
        self.shutdown()
        if not self.is_available():
            return {"restarted": False, "reason": "worker disabled or unavailable", "stats": self.get_stats()}
        await self.call("ping", timeout=15.0)
        return {"restarted": True, "stats": self.get_stats()}

    async def call(self, op: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> Any:
        last_err: Exception | None = None
        t0 = time.perf_counter()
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
                self._record_call(op, (time.perf_counter() - t0) * 1000.0, False)
                raise last_err from exc

            try:
                result = await asyncio.wait_for(fut, timeout=timeout)
                self._record_call(op, (time.perf_counter() - t0) * 1000.0, True)
                return result
            except asyncio.TimeoutError as exc:
                with self._lock:
                    self._pending.pop(req_id, None)
                self._record_call(op, (time.perf_counter() - t0) * 1000.0, False)
                raise NlmWorkerError(f"NLM worker op '{op}' timed out after {timeout}s") from exc
            except NlmWorkerError as exc:
                last_err = exc
                if "exited unexpectedly" in str(exc) and attempt == 0:
                    continue
                self._record_call(op, (time.perf_counter() - t0) * 1000.0, False)
                raise
        self._record_call(op, (time.perf_counter() - t0) * 1000.0, False)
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
