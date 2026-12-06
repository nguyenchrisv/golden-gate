"""Per-device FIFO job queues, link arbitration and reconnects.

Each device has one worker that runs its jobs one at a time. Before a job the
worker brings the link up and connects the adapter; Wi-Fi-AP devices share
wlan0, which can join only one AP at a time, so they hold the radio lock from
link-up until their queue is empty, then leave the AP and release it.

Reconnects: a failed link-up or connect is retried with backoff
(``connect_attempts``). An action that raises is never retried automatically:
re-running a print after a dropped connection could use a second sheet of film.
The device is marked disconnected so the next job reconnects from scratch.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from golden_gate.core.adapter import AdapterError, DeviceState
from golden_gate.core.registry import Device, Registry
from golden_gate.links.base import Link, LinkError, NullLink

log = logging.getLogger("golden_gate.jobs")

STATUS_ACTION = "_status"   # built-in: refresh a device's status, no adapter action


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


@dataclass
class Job:
    device_id: str
    action: str
    inputs: dict[str, Any]
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    state: JobState = JobState.QUEUED
    progress: float = 0.0
    message: str = ""
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    seq: int = 0

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id, "device_id": self.device_id, "action": self.action,
            "state": self.state.value, "progress": self.progress, "message": self.message,
            "result": self.result, "error": self.error, "created_at": self.created_at,
            "started_at": self.started_at, "finished_at": self.finished_at,
        }


class JobManager:
    def __init__(self, registry: Registry, links: dict[str, Link] | None = None,
                 connect_attempts: int = 3, backoff: float = 2.0, keep_jobs: int = 200):
        self.registry = registry
        self.links: dict[str, Link] = {"ble": NullLink(), **(links or {})}
        self.connect_attempts = connect_attempts
        self.backoff = backoff
        self.keep_jobs = keep_jobs
        self.jobs: dict[str, Job] = {}
        self._queues: dict[str, asyncio.Queue[Job]] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._radio_locks: dict[str, asyncio.Lock] = {}
        self._seq = itertools.count(1)

    # -- public -----------------------------------------------------------

    def submit(self, device_id: str, action: str, inputs: dict[str, Any]) -> Job:
        device = self.registry.get(device_id)
        if device is None:
            raise KeyError(device_id)
        job = Job(device_id=device_id, action=action, inputs=inputs, seq=next(self._seq))
        self.jobs[job.id] = job
        self._prune()
        self._queue(device).put_nowait(job)
        return job

    def list(self) -> list[Job]:
        return sorted(self.jobs.values(), key=lambda j: j.seq, reverse=True)

    async def close(self) -> None:
        for task in self._workers.values():
            task.cancel()
        for task in self._workers.values():
            try:
                await task
            except asyncio.CancelledError:
                pass
        for device in self.registry:
            if device.connected:
                await self._disconnect(device)

    async def wait_idle(self) -> None:
        """Test helper: wait until every queued job has finished."""
        for q in list(self._queues.values()):
            await q.join()

    # -- worker -----------------------------------------------------------

    def _queue(self, device: Device) -> asyncio.Queue[Job]:
        q = self._queues.get(device.id)
        if q is None:
            q = self._queues[device.id] = asyncio.Queue()
            self._workers[device.id] = asyncio.create_task(self._worker(device, q), name=f"gg-{device.id}")
        return q

    def _radio_lock(self, device: Device) -> asyncio.Lock | None:
        if device.adapter.link != "wifi_ap":
            return None
        iface = str(device.config.settings.get("interface", "wlan0"))
        return self._radio_locks.setdefault(iface, asyncio.Lock())

    async def _worker(self, device: Device, q: asyncio.Queue[Job]) -> None:
        while True:
            job = await q.get()
            lock = self._radio_lock(device)
            try:
                if lock is None:
                    await self._run(device, job)
                else:
                    async with lock:
                        await self._run(device, job)
                        # Hold the radio for the rest of this device's queue, then leave the AP.
                        while not q.empty():
                            nxt = q.get_nowait()
                            try:
                                await self._run(device, nxt)
                            finally:
                                q.task_done()
                        if device.connected:
                            await self._disconnect(device)
            except Exception:   # never let one bad job kill the worker
                log.exception("worker for %s", device.id)
            finally:
                q.task_done()

    async def _run(self, device: Device, job: Job) -> None:
        job.state, job.started_at = JobState.RUNNING, time.time()
        try:
            await self._ensure_connected(device)
            device.state = DeviceState.BUSY

            async def progress(fraction: float, message: str) -> None:
                job.progress = max(0.0, min(1.0, float(fraction)))
                job.message = str(message)[:200]

            if job.action == STATUS_ACTION:
                result: dict[str, Any] = {}
            else:
                result = await device.adapter.run(job.action, job.inputs, progress)
            job.result = result if isinstance(result, dict) else {"value": result}
            job.state, job.progress = JobState.DONE, 1.0
            device.state, device.last_error = DeviceState.READY, None
            await self._refresh_status(device)
        except (AdapterError, LinkError) as e:
            self._fail(device, job, str(e))
        except asyncio.CancelledError:   # service stopping: don't leave a phantom running job
            self._fail(device, job, "cancelled: service stopped")
            raise
        except Exception as e:   # adapter bug: don't leak internals beyond the type
            log.exception("job %s on %s", job.id, device.id)
            self._fail(device, job, f"internal error ({type(e).__name__})")
        finally:
            job.finished_at = time.time()

    def _fail(self, device: Device, job: Job, message: str) -> None:
        job.state, job.error = JobState.FAILED, message
        device.state, device.last_error = DeviceState.ERROR, message
        device.connected = False   # reconnect from scratch next time

    async def _ensure_connected(self, device: Device) -> None:
        if device.connected:
            return
        link = self.links.get(device.adapter.link, NullLink())
        last: Exception | None = None
        for attempt in range(1, self.connect_attempts + 1):
            device.state = DeviceState.CONNECTING
            try:
                await link.up(device.config)
                await device.adapter.connect()
                device.connected = True
                device.state, device.last_error = DeviceState.READY, None
                return
            except (AdapterError, LinkError) as e:
                last = e
                log.warning("connect %s attempt %d/%d failed: %s", device.id, attempt, self.connect_attempts, e)
                await self._safe(device.adapter.disconnect())
                await self._safe(link.down(device.config))
                if attempt < self.connect_attempts:
                    await asyncio.sleep(self.backoff * attempt)
        raise last if last else LinkError("connect failed")

    async def _refresh_status(self, device: Device) -> None:
        try:
            device.set_status(await device.adapter.status())
        except AdapterError as e:
            device.last_error = str(e)

    async def _disconnect(self, device: Device) -> None:
        await self._safe(device.adapter.disconnect())
        await self._safe(self.links.get(device.adapter.link, NullLink()).down(device.config))
        device.connected = False
        if device.state != DeviceState.ERROR:
            device.state = DeviceState.OFFLINE

    @staticmethod
    async def _safe(coro) -> None:
        try:
            await coro
        except Exception as e:
            log.warning("cleanup: %s", e)

    def _prune(self) -> None:
        finished = [j for j in self.jobs.values() if j.state in (JobState.DONE, JobState.FAILED)]
        excess = len(self.jobs) - self.keep_jobs
        for j in sorted(finished, key=lambda j: j.seq)[:max(0, excess)]:
            del self.jobs[j.id]
