from __future__ import annotations

from typing import TYPE_CHECKING, cast
from collections.abc import Callable

if TYPE_CHECKING:
    from loguru import Record

import os
import sys
from datetime import timedelta, timezone
from pathlib import Path

from loguru import logger

try:
    import uvloop

    install = cast(Callable[[], None], getattr(uvloop, "install"))
    install()
except ImportError:
    uvloop = None

from core.bot import create_app
from core.config import settings

# Configure Loguru.
# Timestamps are pinned to CST (UTC+8, no DST) at the record level, so they
# stay Beijing time even if the container/host TZ or tzdata is missing.
_CST = timezone(timedelta(hours=8), name="CST")


def _stamp_cst(record: Record) -> None:
    record["time"] = record["time"].astimezone(_CST)


logger.remove()
_ = logger.configure(patcher=_stamp_cst)
# Traceback locals can include the Telegram bot token and other credentials.
_ = logger.add(sys.stderr, level=settings.log_level.upper(), diagnose=False)

def _current_uid_gid() -> str:
    getuid = cast(Callable[[], int] | None, getattr(os, "getuid", None))
    getgid = cast(Callable[[], int] | None, getattr(os, "getgid", None))
    if getuid is not None and getgid is not None:
        return f"{getuid()}:{getgid()}"
    return "unknown"


def configure_file_logging(log_path: str | Path = "logs/weather_bot.log") -> int | None:
    """Attach the rotating file log sink, degrading gracefully to stderr on permission errors."""
    target = Path(log_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # File sink follows LOG_LEVEL too (owner decision 2026-07-27): one knob
        # controls both sinks instead of a hardcoded DEBUG black box.
        return logger.add(
            str(target),
            rotation="10 MB",
            retention="10 days",
            level=settings.log_level.upper(),
            diagnose=False,
        )
    except OSError as error:
        uid_gid = _current_uid_gid()
        logger.warning(
            "无法写入文件日志 {} ({})，将仅输出到 stderr；如以自定义用户 ({}) 运行容器，请确认宿主机日志目录权限（如 chown -R {} logs）。",
            target,
            error,
            uid_gid,
            uid_gid,
        )
        return None


_ = configure_file_logging()

def main():
    """Main Entry Point"""
    logger.info("Starting DomoWeather Bot...")

    try:
        app = create_app()

        from telegram import Update

        allowed_updates = [*Update.ALL_TYPES, "stopped_message_generation"]

        # Choose mode based on configuration
        if settings.bot_mode.lower() == "webhook":
            # Webhook Mode (Production)
            if not settings.webhook_url:
                logger.error("Webhook模式需要配置 WEBHOOK_URL")
                sys.exit(1)

            logger.info("Bot is starting in WEBHOOK mode...")
            logger.info(f"Webhook URL: {settings.webhook_url}{settings.webhook_path}")
            logger.info(f"Listening on port: {settings.webhook_port}")

            app.run_webhook(
                listen="0.0.0.0",
                port=settings.webhook_port,
                url_path=settings.webhook_path,
                webhook_url=f"{settings.webhook_url}{settings.webhook_path}",
                secret_token=settings.webhook_secret,
                allowed_updates=allowed_updates,
            )
        else:
            # Polling Mode (Development/Default)
            logger.info(f"Bot is starting in POLLING mode... (User: {settings.super_admin_id or 'Unknown'})")
            app.run_polling(allowed_updates=allowed_updates)

    except Exception:
        # Exit non-zero so systemd/Docker restart policies can kick in.
        logger.exception("Fatal Error")
        sys.exit(1)

if __name__ == "__main__":
    main()
