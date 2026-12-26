"""Versioned, standard-library-only subscription storage inside PTB chat_data."""

from collections.abc import MutableMapping
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from typing import Literal, NotRequired, TypedDict, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter

from core.config import settings

type SubscriptionKind = Literal["rain", "daily"]
type RainLevel = Literal["all", "normal", "heavy"]
type ChatData = MutableMapping[str, object]


class BriefDelivery(TypedDict):
    status: Literal["pending", "sent", "failed_reported"]
    outcome: Literal["sent", "failed_reported"]
    text: str


class Subscription(TypedDict):
    id: str
    kind: SubscriptionKind
    location: str
    query: str
    timezone: str
    thread_id: int | None
    rain_level: RainLevel
    daily_time: str
    rain_episode: bool
    last_rain_alert: datetime | None
    alert_seen: list[str]
    briefs: dict[str, BriefDelivery]
    created_by: NotRequired[int | None]


_LEGACY_KEYS = (
    "subs", "daily_subs", "sub_tz", "daily_sub_tz", "push_thread_id",
    "rain_level", "daily_sub_times", "rain_episode", "last_rain_alert",
    "alert_seen", "daily_brief_last_sent",
)
_ADAPTER = TypeAdapter(dict[str, Subscription])


def _mapping(value: object) -> dict[str, object]:
    # Pickle/JSON boundary: retain only string keys before reading legacy data.
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in cast(dict[object, object], value).items() if isinstance(key, str)}


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in cast(list[object], value) if isinstance(item, str)]


def _text(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def new_subscription(
    kind: SubscriptionKind, location: str, *, query: str | None = None,
    timezone_name: str | None = None, thread_id: int | None = None,
    created_by: int | None = None,
) -> Subscription:
    record = Subscription(
        id=uuid4().hex, kind=kind, location=location, query=query or location,
        timezone=timezone_name or settings.timezone, thread_id=thread_id,
        rain_level="normal", daily_time="08:00", rain_episode=False,
        last_rain_alert=None, alert_seen=[], briefs={},
    )
    if created_by is not None:
        record["created_by"] = created_by
    return record


def prune_brief_history(record: Subscription, *, keep_days: int = 14, today: date | None = None) -> bool:
    """Drop old daily brief delivery markers so bot_data.pickle stays bounded."""
    briefs = record.get("briefs")
    if not briefs or len(briefs) <= keep_days:
        return False
    cutoff = (today or datetime.now(timezone.utc).date()) - timedelta(days=max(1, keep_days))
    stale: list[str] = []
    for day_key in briefs:
        try:
            parsed = date.fromisoformat(day_key)
        except ValueError:
            stale.append(day_key)
            continue
        if parsed < cutoff:
            stale.append(day_key)
    for key in stale:
        _ = briefs.pop(key, None)
    return bool(stale)


def subscriptions(chat_data: ChatData) -> dict[str, Subscription]:
    """Migrate once; live records keep identity across awaits and callbacks."""
    existing = chat_data.get("subscriptions_v2")
    if isinstance(existing, dict):
        # All writes go through this module; loaded snapshots are validated by
        # validate_subscriptions before PTB starts handling updates or jobs.
        return cast(dict[str, Subscription], existing)
    snapshot = {key: deepcopy(chat_data[key]) for key in _LEGACY_KEYS if key in chat_data}
    records: dict[str, Subscription] = {}
    legacy_thread = chat_data.get("push_thread_id")
    for kind in ("rain", "daily"):
        for location in _strings(chat_data.get("subs" if kind == "rain" else "daily_subs")):
            if any(item["kind"] == kind and item["location"].casefold() == location.casefold() for item in records.values()):
                continue
            zone = _text(_mapping(chat_data.get("sub_tz" if kind == "rain" else "daily_sub_tz")).get(location), settings.timezone)
            record = new_subscription(kind, location, timezone_name=zone, thread_id=legacy_thread if isinstance(legacy_thread, int) else None)
            level = _mapping(chat_data.get("rain_level")).get(location)
            if level in ("all", "normal", "heavy"):
                record["rain_level"] = level
            record["daily_time"] = _text(_mapping(chat_data.get("daily_sub_times")).get(location), "08:00")
            record["rain_episode"] = bool(_mapping(chat_data.get("rain_episode")).get(location))
            last = _mapping(chat_data.get("last_rain_alert")).get(location)
            if isinstance(last, datetime):
                if last.tzinfo is None:
                    last = last.replace(tzinfo=ZoneInfo(settings.timezone))
                record["last_rain_alert"] = last.astimezone(timezone.utc)
            record["alert_seen"] = _strings(_mapping(chat_data.get("alert_seen")).get(location))
            last_day = _mapping(chat_data.get("daily_brief_last_sent")).get(location)
            if isinstance(last_day, str):
                record["briefs"][last_day] = BriefDelivery(status="sent", outcome="sent", text="")
            records[record["id"]] = record
    chat_data["subscriptions_legacy_snapshot"] = snapshot
    chat_data["subscriptions_v2"] = records
    chat_data["subscription_schema_version"] = 2
    return records


def validate_subscriptions(chat_data: ChatData) -> None:
    """Validate persisted v2 data once, without executing or geocoding it."""
    raw = chat_data.get("subscriptions_v2")
    if raw is not None:
        chat_data["subscriptions_v2"] = _ADAPTER.validate_python(raw)
    else:
        _ = subscriptions(chat_data)


def list_subscriptions(chat_data: ChatData, kind: SubscriptionKind) -> list[Subscription]:
    return [item for item in subscriptions(chat_data).values() if item["kind"] == kind]


def find_subscription(chat_data: ChatData, kind: SubscriptionKind, location: str) -> Subscription | None:
    key = location.casefold()
    return next((item for item in list_subscriptions(chat_data, kind) if item["location"].casefold() == key or item["query"].casefold() == key), None)


def get_subscription(chat_data: ChatData, kind: SubscriptionKind, subscription_id: str) -> Subscription | None:
    item = subscriptions(chat_data).get(subscription_id)
    return item if item is not None and item["kind"] == kind else None


def remove_subscription(chat_data: ChatData, kind: SubscriptionKind, subscription_id: str) -> str | None:
    item = get_subscription(chat_data, kind, subscription_id)
    if item is None:
        return None
    del subscriptions(chat_data)[subscription_id]
    return item["location"]


def add_subscription(chat_data: ChatData, record: Subscription) -> None:
    subscriptions(chat_data)[record["id"]] = record
