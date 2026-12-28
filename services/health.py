"""Local event-loop and scheduler health, independent of upstream APIs."""
from typing import final

import asyncio
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast

from loguru import logger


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
        self.subsystems: dict[str, str] = {}
        self._lock = threading.RLock()
        self.task: asyncio.Task[None] | None = None
        self.stopped = False

    def register(self, name: str, interval: float) -> None:
        with self._lock:
            self.jobs[name] = JobHealth(interval=interval, progress=time.time())

    def set_subsystem(self, name: str, state: str) -> None:
        with self._lock:
            self.subsystems[name] = state

    def begin(self, name: str) -> None:
        with self._lock:
            job = self.jobs[name]
            job.started = job.progress = time.time()
            job.running = True
            job.error = None

    def progress(self, name: str, error: str | None = None) -> None:
        with self._lock:
            job = self.jobs.get(name)
            if job is not None:
                job.progress = time.time()
                if error:
                    job.error = error

    def finish(self, name: str) -> None:
        with self._lock:
            job = self.jobs[name]
            job.finished = job.progress = time.time()
            job.running = False
            if job.error is None:
                job.succeeded = job.finished

    def snapshot(self, now: float | None = None) -> dict[str, object]:
        now = time.time() if now is None else now
        with self._lock:
            jobs_copy = {
                name: (
                    job.interval,
                    job.progress,
                    job.started,
                    job.finished,
                    job.succeeded,
                    job.running,
                    job.error,
                )
                for name, job in self.jobs.items()
            }
            subsystems_copy = dict(self.subsystems)
            stopped = self.stopped
        overdue = [name for name, item in jobs_copy.items() if now - item[1] > max(2 * item[0], 300)]
        degraded = [name for name, item in jobs_copy.items() if item[6] is not None]
        return {
            "heartbeat": now,
            "monotonic": time.monotonic(),
            "pid": os.getpid(),
            "status": "stopped" if stopped else "unhealthy" if overdue else "degraded" if degraded else "ok",
            "overdue_jobs": overdue,
            "degraded_jobs": degraded,
            "subsystems": subsystems_copy,
            "jobs": {
                name: {
                    "interval": item[0],
                    "last_progress": item[1],
                    "last_started": item[2],
                    "last_finished": item[3],
                    "last_success": item[4],
                    "running": item[5],
                    "error": item[6],
                }
                for name, item in jobs_copy.items()
            },
        }

    def write(self) -> None:
        temporary: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, prefix=".health-", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                _ = handle.write(json.dumps(self.snapshot(), ensure_ascii=False))
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # NamedTemporaryFile defaults to 0600; health.json holds only
                # sanitized status (no secrets), so make it readable across UIDs.
                os.chmod(temporary, 0o644)
            except OSError:
                pass
            _ = temporary.replace(self.path)
            temporary = None
        except PermissionError:
            uid = os.getuid() if hasattr(os, "getuid") else -1
            gid = os.getgid() if hasattr(os, "getgid") else -1
            logger.error(
                "无权写入健康快照 {} (当前 uid:gid={}:{})；如使用自定义用户运行容器，请确认宿主机数据目录权限（如 chown -R {}:{} data）。",
                self.path,
                uid,
                gid,
                uid,
                gid,
            )
            raise
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    async def start(self) -> None:
        self.stopped = False
        await asyncio.to_thread(self.write)

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(30)
                try:
                    await asyncio.to_thread(self.write)
                except Exception as error:
                    logger.warning("Health heartbeat write failed (will retry): {}", type(error).__name__)

        self.task = asyncio.create_task(heartbeat(), name="health-heartbeat")

    async def stop(self) -> None:
        if self.task is not None:
            _ = self.task.cancel()
            _ = await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.stopped = True
        try:
            await asyncio.to_thread(self.write)
        except Exception as error:
            logger.warning("Health stop snapshot failed: {}", type(error).__name__)


_MONITORS: dict[int, HealthMonitor] = {}


def register_monitor(application: object, monitor: HealthMonitor) -> None:
    _MONITORS[id(application)] = monitor


def get_monitor(application: object) -> HealthMonitor | None:
    return _MONITORS.get(id(application))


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
        if age > 90 or age < -60:
            return False, "event-loop heartbeat expired"
        if snapshot.get("status") not in {"ok", "degraded"}:
            return False, "process stopped or scheduler stalled"
        return True, str(snapshot.get("status"))
    except (OSError, ValueError):
        return False, "health snapshot unavailable"
