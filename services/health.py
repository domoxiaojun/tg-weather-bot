"""Local event-loop and scheduler health, independent of upstream APIs."""
from typing import final

import asyncio
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast


@dataclass(slots=True)
class JobHealth:
    interval: float
    progress: float
    started: float | None = None
    finished: float | None = None
    succeeded: float | None = None
    running: bool = False
    error: str | None = None


@final
class HealthMonitor:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else Path("data/health.json")
        self.jobs: dict[str, JobHealth] = {}
        self.task: asyncio.Task[None] | None = None
        self.stopped = False

    def register(self, name: str, interval: float) -> None:
        self.jobs[name] = JobHealth(interval=interval, progress=time.time())

    def begin(self, name: str) -> None:
        job = self.jobs[name]
        job.started = job.progress = time.time()
        job.running = True
        job.error = None

    def progress(self, name: str, error: str | None = None) -> None:
        job = self.jobs.get(name)
        if job is not None:
            job.progress = time.time()
            if error:
                job.error = error

    def finish(self, name: str) -> None:
        job = self.jobs[name]
        job.finished = job.progress = time.time()
        job.running = False
        if job.error is None:
            job.succeeded = job.finished

    def snapshot(self, now: float | None = None) -> dict[str, object]:
        now = time.time() if now is None else now
        overdue = [name for name, job in self.jobs.items() if now - job.progress > max(2 * job.interval, 300)]
        degraded = [name for name, job in self.jobs.items() if job.error is not None]
        return {
            "heartbeat": now, "pid": os.getpid(),
            "status": "stopped" if self.stopped else "unhealthy" if overdue else "degraded" if degraded else "ok",
            "overdue_jobs": overdue, "degraded_jobs": degraded,
            "jobs": {name: {
                "interval": job.interval, "last_progress": job.progress,
                "last_started": job.started, "last_finished": job.finished,
                "last_success": job.succeeded, "running": job.running, "error": job.error,
            } for name, job in self.jobs.items()},
        }

    def write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, prefix=".health-", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                _ = handle.write(json.dumps(self.snapshot(), ensure_ascii=False))
                handle.flush()
                os.fsync(handle.fileno())
            _ = temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    async def start(self) -> None:
        self.stopped = False
        self.write()

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(30)
                await asyncio.to_thread(self.write)

        self.task = asyncio.create_task(heartbeat(), name="health-heartbeat")

    async def stop(self) -> None:
        if self.task is not None:
            _ = self.task.cancel()
            _ = await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.stopped = True
        self.write()


_MONITORS: dict[int, HealthMonitor] = {}


def register_monitor(application: object, monitor: HealthMonitor) -> None:
    _MONITORS[id(application)] = monitor


def unregister_monitor(application: object) -> None:
    _ = _MONITORS.pop(id(application), None)


def job_progress(application: object, name: str, error: str | None = None) -> None:
    monitor = _MONITORS.get(id(application))
    if monitor is not None:
        monitor.progress(name, error)


def check_health(path: Path, now: float | None = None) -> tuple[bool, str]:
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if not isinstance(raw, dict):
            return False, "invalid health snapshot"
        snapshot = cast(dict[str, object], raw)
        heartbeat = snapshot.get("heartbeat")
        if not isinstance(heartbeat, (int, float)):
            return False, "missing heartbeat"
        age = (time.time() if now is None else now) - heartbeat
        if age > 90 or age < -5:
            return False, "event-loop heartbeat expired"
        if snapshot.get("status") not in {"ok", "degraded"}:
            return False, "process stopped or scheduler stalled"
        return True, str(snapshot.get("status"))
    except (OSError, ValueError):
        return False, "health snapshot unavailable"
