"""Atomic PicklePersistence, rotated backups, and corruption self-healing.

All subscriptions, brief times and alert state live in a single pickle. PTB's
stock ``PicklePersistence`` overwrites the file in place, so a crash or full
disk mid-write can truncate it. ``AtomicPicklePersistence`` writes to a same-dir
temporary file, calls ``fsync``, enforces ``0o600`` permissions, and replaces
the target atomically.
"""

from __future__ import annotations

import os
import pickle
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypeVar, cast, final, override

from loguru import logger
from telegram.ext import PicklePersistence

DEFAULT_PERSISTENCE_PATH = "data/bot_data.pickle"

UD = TypeVar("UD")
CD = TypeVar("CD")
BD = TypeVar("BD")

_ALLOWED_PICKLE_MODULES = frozenset({
    "builtins",
    "collections",
    "datetime",
    "zoneinfo",
    "uuid",
    "re",
    "copyreg",
    "_codecs",
})
_FORBIDDEN_BUILTINS = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
})


class _RestrictedUnpickler(pickle.Unpickler):
    """Allow stdlib data containers and telegram objects; block arbitrary code exec."""

    @override
    def persistent_load(self, pid: object) -> object:
        # PTB's _BotPickler emits persistent ids for Bot references.
        return pid

    @override
    def find_class(self, module: str, name: str) -> object:
        if module == "builtins":
            if name in _FORBIDDEN_BUILTINS:
                raise pickle.UnpicklingError(f"forbidden builtin {name!r}")
            return cast(object, super().find_class(module, name))
        if module in _ALLOWED_PICKLE_MODULES or module.startswith(("telegram.", "zoneinfo.", "collections.")):
            return cast(object, super().find_class(module, name))
        raise pickle.UnpicklingError(f"disallowed pickle global: {module}.{name}")


@final
class AtomicPicklePersistence(PicklePersistence[UD, CD, BD]):
    """Drop-in ``PicklePersistence`` with crash-safe atomic single-file writes."""

    @override
    def _dump_singlefile(self) -> None:
        original = Path(self.filepath)
        original.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = original.parent / f".{original.name}.{os.getpid()}.tmp"
        try:
            self.filepath = tmp_path
            super()._dump_singlefile()
            with tmp_path.open("rb") as handle:
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            _ = tmp_path.replace(original)
        finally:
            self.filepath = original
            tmp_path.unlink(missing_ok=True)


def _atomic_copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            with source.open("rb") as original:
                shutil.copyfileobj(original, handle)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        _ = temporary.replace(destination)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def preserve_pre_migration_backup(path: str | Path) -> Path | None:
    """Keep the original subscription format once, independently of rotation."""
    source = Path(path)
    if not source.exists():
        return None
    backup = source.with_suffix(source.suffix + ".pre-v2.bak")
    try:
        descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return backup
    try:
        with os.fdopen(descriptor, "wb") as destination, source.open("rb") as original:
            shutil.copyfileobj(original, destination)
            destination.flush()
            os.fsync(destination.fileno())
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    return backup


def _pickle_loads_cleanly(source: Path) -> bool:
    """Validate that a persistence snapshot deserializes safely without arbitrary globals."""
    try:
        with source.open("rb") as handle:
            _ = cast(object, _RestrictedUnpickler(handle).load())
        return True
    except Exception as error:
        logger.error(
            f"持久化文件损坏或校验失败: {source.name}: {error}。"
        )
        return False


def validate_persistence_file(source: Path) -> bool:
    """Public validator for persistence snapshot readability and safety."""
    return _pickle_loads_cleanly(source)


def recover_corrupted_persistence(path: str | Path, keep: int = 3) -> bool:
    """Restore the latest valid ``.bak1..N`` automatically if the live pickle is corrupt."""
    source = Path(path)
    if not source.exists():
        return False
    if source.stat().st_size > 0 and _pickle_loads_cleanly(source):
        return False
    for index in range(1, max(1, keep) + 1):
        candidate = source.with_suffix(source.suffix + f".bak{index}")
        if not candidate.exists() or candidate.stat().st_size == 0:
            continue
        if not _pickle_loads_cleanly(candidate):
            continue
        quarantine = source.with_suffix(source.suffix + ".corrupt")
        try:
            _ = source.replace(quarantine)
        except OSError:
            pass
        _atomic_copy_file(candidate, source)
        logger.warning(
            "检测到损坏的持久化文件，已自动从 {} 恢复（原损坏文件保留为 {}）",
            candidate.name,
            quarantine.name,
        )
        return True
    return False


def rotate_persistence_backups(path: str | Path, keep: int = 3) -> None:
    """Shift ``file.bak1..bakN`` down and atomically copy the live file into ``bak1``.

    A missing/empty/corrupt source is skipped: backing up garbage would only
    push good generations out of the window.
    """
    if keep <= 0:
        return

    source = Path(path)
    try:
        if not source.exists() or source.stat().st_size == 0:
            return
        if not _pickle_loads_cleanly(source):
            return

        # Stage the new backup BEFORE rotating older generations so a crash
        # during the copy never drops the oldest surviving snapshot.
        staged = source.parent / f".{source.name}.bak1.staged"
        _atomic_copy_file(source, staged)
        try:
            oldest = source.with_suffix(source.suffix + f".bak{keep}")
            if oldest.exists():
                oldest.unlink()
            for index in range(keep - 1, 0, -1):
                older = source.with_suffix(source.suffix + f".bak{index}")
                if older.exists():
                    _ = older.replace(source.with_suffix(source.suffix + f".bak{index + 1}"))
            _ = staged.replace(source.with_suffix(source.suffix + ".bak1"))
        finally:
            staged.unlink(missing_ok=True)
        logger.info(f"持久化文件已备份: {source.name} -> {source.name}.bak1（保留 {keep} 份）")
    except Exception as error:
        # A failed backup must never stop the bot from starting.
        logger.warning(f"持久化备份失败（不影响启动）: {error}")
