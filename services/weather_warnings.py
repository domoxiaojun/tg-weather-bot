"""Shared prioritization of active provider warnings."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.config import settings
from domain.models import WarningAlert, WeatherData, normalize_warning_level

_SEVERITY_ORDER = {"红色": 0, "极端": 0, "橙色": 1, "严重": 1, "黄色": 2, "蓝色": 3}


def active_weather_warnings(data: WeatherData, *, as_of: datetime) -> list[WarningAlert]:
    """Exclude expired warnings and keep provider order for equal severity."""
    active: list[WarningAlert] = []
    for alert in data.alerts:
        expires = alert.expire_time
        if expires is not None:
            if expires.tzinfo is None:
                try:
                    zone = ZoneInfo(data.timezone or settings.timezone)
                except (ZoneInfoNotFoundError, ValueError):
                    zone = ZoneInfo(settings.timezone)
                expires = expires.replace(tzinfo=zone)
            if expires.astimezone(timezone.utc) <= as_of:
                continue
        active.append(alert)
    return sorted(active, key=lambda alert: _SEVERITY_ORDER.get(normalize_warning_level(alert.level), 4))
