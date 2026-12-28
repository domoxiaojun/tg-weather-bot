import asyncio
import hashlib
import io
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from collections.abc import Callable, Sequence

from loguru import logger
from telegram import Bot, InputFile, Message
from domain.payloads import as_object, as_objects, text_value
from adapters.qweather import WeatherProfile

from core.config import settings
from domain.models import TideForecast, TropicalStorm, WeatherData
from services.visualizer import Visualizer
from services.weather_card import card_warning_banners, render_compare_card, render_weather_card
from utils.cache import cache

ChartType = Literal["temp", "rain", "daily", "minutely", "card"]


@dataclass(frozen=True, slots=True)
class PreparedChart:
    """Chart media ready to embed in one rich weather message."""

    chart_type: ChartType
    caption: str
    file_id: (str) | None = None
    png_bytes: (bytes) | None = None
    as_of: datetime | None = None
    highlight_day: int = 0

# Which QWeather request profile each chart needs.
CHART_PROFILES: dict[str, WeatherProfile] = {
    "daily": "daily",
    "rain": "rain",
    "temp": "hourly",
    "minutely": "rain",
    "card": "card",
}
CHART_CACHE_TTL = 1800
CHART_FAILURE_TTL = 120
_CHART_FAILURE_SENTINEL = "__chart_failed__"

# In-process LRU byte cache + single-flight deduplication for rendered PNGs.
# Shared across Telegram handlers, internal HTTP API, and MCP tools so repeat
# or concurrent renders for identical weather data resolve in <0.1 ms.
_PNG_CACHE_TTL = 300.0
_PNG_CACHE_MAX_ITEMS = 64
_PNG_CACHE_MAX_BYTES = 24 * 1024 * 1024


@dataclass(slots=True)
class _PngCacheState:
    entries: dict[str, tuple[float, bytes]]
    inflight: dict[str, asyncio.Task[bytes | None]]
    total_bytes: int = 0
    hits: int = 0
    misses: int = 0
    single_flight_joins: int = 0
    renders: int = 0
    render_total_ms: float = 0.0


_png_state = _PngCacheState(entries={}, inflight={})

# Chart rendering is CPU-bound (Pillow + NumPy); scale cleanly with available
# cores while bounding peak memory.
_RENDER_WORKERS = min(4, max(2, os.cpu_count() or 2))
_RENDER_EXECUTOR = ThreadPoolExecutor(max_workers=_RENDER_WORKERS, thread_name_prefix="chart-render")


def chart_render_stats() -> dict[str, object]:
    total = _png_state.hits + _png_state.misses
    hit_rate = round((_png_state.hits / total) * 100.0, 1) if total > 0 else 0.0
    avg_ms = round(_png_state.render_total_ms / _png_state.renders, 1) if _png_state.renders > 0 else 0.0
    return {
        "workers": _RENDER_WORKERS,
        "png_cache_items": len(_png_state.entries),
        "png_cache_kb": round(_png_state.total_bytes / 1024.0, 1),
        "png_hits": _png_state.hits,
        "png_misses": _png_state.misses,
        "png_hit_rate_pct": hit_rate,
        "single_flight_joins": _png_state.single_flight_joins,
        "renders": _png_state.renders,
        "avg_render_ms": avg_ms,
    }


def clear_png_memory_cache() -> None:
    """Clear in-process PNG byte cache (useful for tests or memory pressure)."""
    _png_state.entries.clear()
    _png_state.total_bytes = 0


def _png_cache_get(key: str) -> bytes | None:
    entry = _png_state.entries.get(key)
    if entry is None:
        _png_state.misses += 1
        return None
    expires_at, data = entry
    if expires_at <= time.monotonic():
        _ = _png_state.entries.pop(key, None)
        _png_state.total_bytes = max(0, _png_state.total_bytes - len(data))
        _png_state.misses += 1
        return None
    # Refresh LRU recency in O(1).
    _ = _png_state.entries.pop(key, None)
    _png_state.entries[key] = entry
    _png_state.hits += 1
    return data


def _png_cache_put(key: str, data: bytes) -> None:
    if len(data) > _PNG_CACHE_MAX_BYTES:
        return
    old = _png_state.entries.pop(key, None)
    if old is not None:
        _png_state.total_bytes = max(0, _png_state.total_bytes - len(old[1]))
    now = time.monotonic()
    _png_state.entries[key] = (now + _PNG_CACHE_TTL, data)
    _png_state.total_bytes += len(data)
    # Prune expired entries if over limits, then evict oldest LRU entries.
    if len(_png_state.entries) > _PNG_CACHE_MAX_ITEMS or _png_state.total_bytes > _PNG_CACHE_MAX_BYTES:
        expired = [k for k, (exp, _) in _png_state.entries.items() if exp <= now]
        for k in expired:
            removed = _png_state.entries.pop(k, None)
            if removed is not None:
                _png_state.total_bytes = max(0, _png_state.total_bytes - len(removed[1]))
        while _png_state.entries and (
            len(_png_state.entries) > _PNG_CACHE_MAX_ITEMS or _png_state.total_bytes > _PNG_CACHE_MAX_BYTES
        ):
            oldest_key = next(iter(_png_state.entries))
            removed = _png_state.entries.pop(oldest_key, None)
            if removed is not None:
                _png_state.total_bytes = max(0, _png_state.total_bytes - len(removed[1]))


def shutdown_chart_executor() -> None:
    """Best-effort shutdown hook called during application teardown."""
    for task in list(_png_state.inflight.values()):
        if not task.done():
            _ = task.cancel()
    _png_state.inflight.clear()
    _RENDER_EXECUTOR.shutdown(wait=False, cancel_futures=True)


async def run_chart_render[R, **P](func: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    loop = asyncio.get_running_loop()
    from functools import partial
    return await loop.run_in_executor(_RENDER_EXECUTOR, partial(func, *args, **kwargs))


def normalize_chart_type(chart_type: str) -> ChartType:
    normalized = chart_type.strip().lower()
    if normalized == "rain":
        return "rain"
    if normalized == "daily":
        return "daily"
    if normalized in ("minutely", "minute", "分钟"):
        return "minutely"
    if normalized in ("card", "卡片", "天气卡片", "天气卡"):
        return "card"
    return "temp"


def get_chart_caption(weather_data: WeatherData, chart_type: str) -> str:
    """Photo caption under the embedded chart.

    Location already appears on the weather card heading *and* inside the PNG
    header — repeating it in the caption just looks like a duplicate city line.
    """
    del weather_data  # reserved for future per-chart context
    normalized = normalize_chart_type(chart_type)
    if normalized == "rain":
        return "🌧️ 逐小时降水"
    if normalized == "daily":
        return "📈 逐日温度"
    if normalized == "minutely":
        return "☔️ 分钟级降水"
    if normalized == "card":
        return "🪪 天气卡片"
    return "📈 逐小时温度"


def render_chart_bytes(
    weather_data: WeatherData,
    chart_type: str,
    *,
    as_of: datetime | None = None,
    highlight_day: int = 0,
) -> (bytes) | None:
    normalized = normalize_chart_type(chart_type)
    if normalized == "rain":
        return Visualizer.draw_hourly_rain_chart(weather_data)
    if normalized == "daily":
        return Visualizer.draw_daily_temp_chart(weather_data, highlight_day=highlight_day)
    if normalized == "minutely":
        return Visualizer.draw_minutely_rain_chart(weather_data)
    if normalized == "card":
        return render_weather_card(weather_data, as_of=as_of)
    return Visualizer.draw_hourly_temp_chart(weather_data)


async def _render_png_with_cache(key: str, producer: Callable[[], bytes | None]) -> bytes | None:
    """Shared in-process PNG LRU cache + single-flight deduplication across all chart types."""
    cached = _png_cache_get(key)
    if cached is not None:
        return cached

    existing = _png_state.inflight.get(key)
    if existing is not None:
        _png_state.single_flight_joins += 1
        return await asyncio.shield(existing)

    async def _produce() -> bytes | None:
        started = time.perf_counter()
        rendered = await run_chart_render(producer)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        _png_state.renders += 1
        _png_state.render_total_ms += elapsed_ms
        if rendered:
            _png_cache_put(key, rendered)
        return rendered

    task: asyncio.Task[bytes | None] = asyncio.create_task(_produce())
    _png_state.inflight[key] = task

    def _cleanup(done: asyncio.Task[bytes | None]) -> None:
        if _png_state.inflight.get(key) is done:
            _ = _png_state.inflight.pop(key, None)
        if not done.cancelled():
            _ = done.exception()

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


async def render_chart_bytes_async(
    weather_data: WeatherData,
    chart_type: str,
    *,
    as_of: datetime | None = None,
    highlight_day: int = 0,
) -> (bytes) | None:
    normalized = normalize_chart_type(chart_type)
    effective_as_of = as_of or (datetime.now(timezone.utc) if normalized == "card" else None)
    eff_highlight = max(0, highlight_day) if normalized == "daily" else 0
    key = chart_cache_key(
        weather_data,
        normalized,
        as_of=effective_as_of,
        highlight_day=eff_highlight,
    )
    def _render() -> bytes | None:
        if eff_highlight > 0:
            return render_chart_bytes(
                weather_data,
                normalized,
                as_of=effective_as_of,
                highlight_day=eff_highlight,
            )
        return render_chart_bytes(
            weather_data,
            normalized,
            as_of=effective_as_of,
        )

    return await _render_png_with_cache(key, _render)


def compare_card_cache_key(weathers: Sequence[WeatherData]) -> str:
    """Deterministic fingerprint for a 2–4 city comparison PNG."""
    items = list(weathers)[:4]
    payload: list[object] = []
    for item in items:
        day = item.get_current_daily_forecast()
        air = item.air_quality
        payload.append(
            [
                item.coords,
                item.location_name,
                item.now_temp,
                item.now_feels_like,
                item.now_text,
                item.now_icon,
                item.now_humidity,
                item.now_wind_dir,
                item.now_wind_scale,
                str(item.source),
                item.update_time.strftime("%m-%d %H:%M"),
                (day.temp_min, day.temp_max) if day is not None else None,
                (air.display_value, air.category) if air is not None else None,
                [(a.level, a.title) for a in item.alerts[:1]],
            ]
        )
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"chart:compare:v1:{digest}"


async def render_compare_card_async(weathers: Sequence[WeatherData]) -> bytes | None:
    items = list(weathers)[:4]
    if len(items) < 2:
        return None
    key = compare_card_cache_key(items)
    return await _render_png_with_cache(key, lambda: render_compare_card(items))


def tide_chart_cache_key(forecast: TideForecast) -> str:
    """Deterministic fingerprint for a tide curve PNG."""
    payload = {
        "station": [forecast.station.id, forecast.station.name],
        "date": forecast.date.strftime("%Y-%m-%d"),
        "extremes": [(e.time.isoformat(), e.height, e.is_high) for e in forecast.extremes],
        "hourly": [(t.isoformat(), h) for t, h in forecast.hourly],
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"chart:tide:v1:{forecast.station.id}:{digest}"


async def render_tide_chart_async(forecast: TideForecast) -> bytes | None:
    key = tide_chart_cache_key(forecast)
    return await _render_png_with_cache(key, lambda: Visualizer.draw_tide_chart(forecast))


def typhoon_chart_cache_key(
    storm: TropicalStorm,
    user_lon: float | None = None,
    user_lat: float | None = None,
) -> str:
    """Deterministic fingerprint for a tropical cyclone track radar PNG."""
    payload = {
        "id": storm.id,
        "name": storm.display_name,
        "now": (storm.now.lat, storm.now.lon, storm.now.type, storm.now.wind_speed, storm.now.time.isoformat() if storm.now.time else None)
        if storm.now is not None
        else None,
        "track": [(p.lat, p.lon, p.type) for p in storm.track[-24:]],
        "forecast": [(p.lat, p.lon, p.type) for p in storm.forecast[:16]],
        "ref": (round(user_lon, 3), round(user_lat, 3)) if user_lon is not None and user_lat is not None else None,
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"chart:typhoon:v1:{storm.id}:{digest}"


async def render_typhoon_chart_async(
    storm: TropicalStorm,
    user_lon: float | None = None,
    user_lat: float | None = None,
) -> bytes | None:
    key = typhoon_chart_cache_key(storm, user_lon, user_lat)
    return await _render_png_with_cache(
        key,
        lambda: Visualizer.draw_typhoon_track_chart(storm, user_lon, user_lat),
    )


def _extract_message_photo_file_id(message: Message) -> str | None:
    file_id = message.photo[-1].file_id if message.photo else None
    if file_id:
        return file_id
    rich_message = as_object(message.api_kwargs.get("rich_message"))
    for block in as_objects(rich_message.get("blocks")):
        if block.get("type") != "photo":
            continue
        photos = as_objects(block.get("photo"))
        if photos:
            found = text_value(photos[-1].get("file_id")) or None
            if found:
                return found
    return None


async def get_cached_media_file_id(cache_key: str) -> str | None:
    cached = await cache.get(cache_key)
    if cached == _CHART_FAILURE_SENTINEL:
        return None
    return cached if isinstance(cached, str) and cached else None


async def remember_media_file_id(cache_key: str, message: Message) -> None:
    try:
        file_id = _extract_message_photo_file_id(message)
        if file_id:
            await cache.set(cache_key, file_id, ttl=CHART_CACHE_TTL)
    except Exception as e:
        logger.debug(f"Failed to remember media file_id: {e}")


async def warm_chart_bytes(weather_data: WeatherData, chart_type: str = "card") -> None:
    """Best-effort background pre-render so tapping the card button feels instant."""
    if not settings.enable_weather_plots:
        return
    try:
        _ = await render_chart_bytes_async(weather_data, chart_type)
    except Exception:
        pass


async def prepare_chart(
    weather_data: WeatherData,
    chart_type: str,
    *,
    highlight_day: int = 0,
) -> (PreparedChart) | None:
    """Resolve cached Telegram media or render bytes for a rich-message upload."""
    normalized = normalize_chart_type(chart_type)
    eff_highlight = max(0, highlight_day) if normalized == "daily" else 0
    # Keep the cache lookup, render, and eventual file ID write aligned if a
    # warning expires while the request is uploading to Telegram.
    as_of = datetime.now(timezone.utc) if normalized == "card" else None
    file_id = await get_cached_chart_file_id(
        weather_data,
        normalized,
        as_of=as_of,
        highlight_day=eff_highlight,
    )
    if file_id:
        return PreparedChart(
            chart_type=normalized,
            caption=get_chart_caption(weather_data, normalized),
            file_id=file_id,
            as_of=as_of,
            highlight_day=eff_highlight,
        )

    png_bytes = await render_chart_bytes_async(
        weather_data,
        normalized,
        as_of=as_of,
        highlight_day=eff_highlight,
    )
    if not png_bytes:
        return None
    return PreparedChart(
        chart_type=normalized,
        caption=get_chart_caption(weather_data, normalized),
        png_bytes=png_bytes,
        as_of=as_of,
        highlight_day=eff_highlight,
    )


def chart_cache_key(
    weather_data: WeatherData,
    chart_type: str,
    *,
    as_of: datetime | None = None,
    highlight_day: int = 0,
) -> str:
    normalized = normalize_chart_type(chart_type)
    if normalized == "rain":
        values = [
            weather_data.update_time.strftime("%m-%d %H:%M"),
            [
                (hour.time.isoformat(), hour.pop, hour.precip, hour.precip_kind)
                for hour in weather_data.hourly[:Visualizer.HOURLY_POINT_LIMIT]
            ],
        ]
    elif normalized == "daily":
        values = [
            "daily_v2_all_labels",
            max(0, highlight_day),
            weather_data.update_time.strftime("%m-%d %H:%M"),
            [
                (
                    day.date.isoformat(),
                    day.temp_min,
                    day.temp_max,
                    day.precip,
                    day.precip_kind,
                    day.text_day,
                    day.text_night,
                    day.icon_day,
                )
                for day in weather_data.get_daily_forecasts()
            ],
        ]
    elif normalized == "minutely":
        values = [
            weather_data.update_time.strftime("%m-%d %H:%M"),
            weather_data.summary,
            [
                (item.time.isoformat(), item.precip, item.precip_kind, item.interval_minutes)
                for item in weather_data.minutely
            ],
        ]
    elif normalized == "card":
        day = weather_data.get_current_daily_forecast()
        air = weather_data.air_quality
        visible, overflow = card_warning_banners(weather_data, as_of=as_of)
        values = [
            weather_data.now_temp,
            weather_data.now_feels_like,
            weather_data.now_text,
            weather_data.now_icon,
            weather_data.now_humidity,
            weather_data.now_wind_dir,
            weather_data.now_wind_scale,
            weather_data.now_wind_speed,
            weather_data.now_wind_gust,
            weather_data.now_uv_index,
            weather_data.summary,
            str(weather_data.source),
            list(weather_data.attributions),
            weather_data.update_time.strftime("%m-%d %H:%M"),
            (
                day.date.isoformat(),
                day.temp_min,
                day.temp_max,
                day.text_day,
                day.text_night,
                day.precip,
                day.precip_kind,
                day.uv_index,
                day.sunrise,
                day.sunset,
            )
            if day is not None
            else None,
            [(a.level, a.title, a.text) for a in visible],
            overflow,
            (air.display_value, air.category) if air is not None else None,
            weather_data.yesterday.temp_max if weather_data.yesterday is not None else None,
            [
                (h.time.isoformat(), h.temp, h.pop, h.precip)
                for h in weather_data.hourly[:12]
            ]
            if len(weather_data.hourly) >= 4
            else None,
        ]
    else:
        values = [
            weather_data.update_time.strftime("%m-%d %H:%M"),
            [
                (hour.time.isoformat(), hour.temp, hour.feels_like, hour.feels_like_source)
                for hour in weather_data.hourly[:Visualizer.HOURLY_POINT_LIMIT]
            ],
        ]
    fingerprint_payload = {
        "location": weather_data.location_name,
        "values": values,
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            fingerprint_payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:16]
    return f"chart:v19:{weather_data.coords}:{normalized}:{fingerprint}"


async def remember_chart_file_id(
    weather_data: WeatherData,
    chart_type: str,
    message: Message,
    *,
    as_of: datetime | None = None,
    highlight_day: int = 0,
) -> None:
    """Store the file_id of an already-sent chart photo for instant reuse.

    Telegram returns the uploaded photo's file_id on every send; caching it
    means the next request for the same data skips both render and upload.
    """
    await remember_media_file_id(
        chart_cache_key(weather_data, chart_type, as_of=as_of, highlight_day=highlight_day),
        message,
    )


async def get_cached_chart_file_id(
    weather_data: WeatherData,
    chart_type: str,
    *,
    as_of: datetime | None = None,
    highlight_day: int = 0,
) -> (str) | None:
    return await get_cached_media_file_id(
        chart_cache_key(weather_data, chart_type, as_of=as_of, highlight_day=highlight_day)
    )


async def get_or_create_chart_file_id(
    bot: Bot,
    weather_data: WeatherData,
    chart_type: str,
    *,
    as_of: datetime | None = None,
    highlight_day: int = 0,
) -> (str) | None:
    if as_of is None and normalize_chart_type(chart_type) == "card":
        as_of = datetime.now(timezone.utc)
    eff_highlight = max(0, highlight_day) if normalize_chart_type(chart_type) == "daily" else 0
    cached = await get_cached_chart_file_id(
        weather_data, chart_type, as_of=as_of, highlight_day=eff_highlight
    )
    if cached:
        return cached

    if not settings.super_admin_id:
        logger.warning("SUPER_ADMIN_ID is not configured; inline chart file_id cache cannot be created.")
        return None

    key = chart_cache_key(
        weather_data, chart_type, as_of=as_of, highlight_day=eff_highlight
    )

    async def upload_chart() -> (str) | None:
        # Failures are cached briefly so a persistently failing chart does not
        # re-render (CPU) and re-upload on every request.
        img_bytes = await render_chart_bytes_async(
            weather_data, chart_type, as_of=as_of, highlight_day=eff_highlight
        )
        if not img_bytes:
            return _CHART_FAILURE_SENTINEL
        try:
            admin_id = settings.super_admin_id
            if admin_id is None:
                return _CHART_FAILURE_SENTINEL
            msg = await bot.send_photo(
                chat_id=admin_id,
                photo=InputFile(io.BytesIO(img_bytes), filename=f"{normalize_chart_type(chart_type)}.png"),
                disable_notification=True,
            )
            file_id = msg.photo[-1].file_id
            try:
                _ = await msg.delete()
            except Exception:
                pass
            return file_id
        except Exception as e:
            logger.error(f"Failed to upload chart for file_id cache: {e}")
            return _CHART_FAILURE_SENTINEL

    def resolve_ttl(value: str) -> int:
        return CHART_FAILURE_TTL if value == _CHART_FAILURE_SENTINEL else CHART_CACHE_TTL

    value = await cache.get_or_set(key, upload_chart, ttl=resolve_ttl)
    if value == _CHART_FAILURE_SENTINEL:
        return None
    return value if isinstance(value, str) and value else None
