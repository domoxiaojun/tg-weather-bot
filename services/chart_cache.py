import asyncio
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from collections.abc import Callable

from loguru import logger
from telegram import Bot, InputFile, Message
from domain.payloads import as_object, as_objects, text_value
from adapters.qweather import WeatherProfile

from core.config import settings
from domain.models import WeatherData
from services.visualizer import Visualizer
from services.weather_card import card_warning_banners, render_weather_card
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

# Chart rendering is CPU-bound (Pillow + NumPy); run on a small worker pool
# to keep the asyncio event loop free while bounding peak memory.
_RENDER_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="chart-render")


def shutdown_chart_executor() -> None:
    """Best-effort shutdown hook called during application teardown."""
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
    weather_data: WeatherData, chart_type: str, *, as_of: datetime | None = None
) -> (bytes) | None:
    normalized = normalize_chart_type(chart_type)
    if normalized == "rain":
        return Visualizer.draw_hourly_rain_chart(weather_data)
    if normalized == "daily":
        return Visualizer.draw_daily_temp_chart(weather_data)
    if normalized == "minutely":
        return Visualizer.draw_minutely_rain_chart(weather_data)
    if normalized == "card":
        return render_weather_card(weather_data, as_of=as_of)
    return Visualizer.draw_hourly_temp_chart(weather_data)


async def render_chart_bytes_async(
    weather_data: WeatherData, chart_type: str, *, as_of: datetime | None = None
) -> (bytes) | None:
    return await run_chart_render(render_chart_bytes, weather_data, chart_type, as_of=as_of)


async def prepare_chart(weather_data: WeatherData, chart_type: str) -> (PreparedChart) | None:
    """Resolve cached Telegram media or render bytes for a rich-message upload."""
    normalized = normalize_chart_type(chart_type)
    # Keep the cache lookup, render, and eventual file ID write aligned if a
    # warning expires while the request is uploading to Telegram.
    as_of = datetime.now(timezone.utc) if normalized == "card" else None
    file_id = await get_cached_chart_file_id(weather_data, normalized, as_of=as_of)
    if file_id:
        return PreparedChart(
            chart_type=normalized,
            caption=get_chart_caption(weather_data, normalized),
            file_id=file_id,
            as_of=as_of,
        )

    png_bytes = await render_chart_bytes_async(weather_data, normalized, as_of=as_of)
    if not png_bytes:
        return None
    return PreparedChart(
        chart_type=normalized,
        caption=get_chart_caption(weather_data, normalized),
        png_bytes=png_bytes,
        as_of=as_of,
    )


def chart_cache_key(weather_data: WeatherData, chart_type: str, *, as_of: datetime | None = None) -> str:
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
    weather_data: WeatherData, chart_type: str, message: Message, *, as_of: datetime | None = None
) -> None:
    """Store the file_id of an already-sent chart photo for instant reuse.

    Telegram returns the uploaded photo's file_id on every send; caching it
    means the next request for the same data skips both render and upload.
    """
    try:
        file_id = message.photo[-1].file_id if message.photo else None
        if not file_id:
            rich_message = as_object(message.api_kwargs.get("rich_message"))
            for block in as_objects(rich_message.get("blocks")):
                if block.get("type") != "photo":
                    continue
                photos = as_objects(block.get("photo"))
                if photos:
                    file_id = text_value(photos[-1].get("file_id")) or None
                if file_id:
                    break
        if file_id:
            await cache.set(chart_cache_key(weather_data, chart_type, as_of=as_of), file_id, ttl=CHART_CACHE_TTL)
    except Exception as e:
        logger.debug(f"Failed to remember chart file_id: {e}")


async def get_cached_chart_file_id(
    weather_data: WeatherData, chart_type: str, *, as_of: datetime | None = None
) -> (str) | None:
    cached = await cache.get(chart_cache_key(weather_data, chart_type, as_of=as_of))
    if cached == _CHART_FAILURE_SENTINEL:
        return None
    return cached if isinstance(cached, str) and cached else None


async def get_or_create_chart_file_id(
    bot: Bot, weather_data: WeatherData, chart_type: str, *, as_of: datetime | None = None
) -> (str) | None:
    if as_of is None and normalize_chart_type(chart_type) == "card":
        as_of = datetime.now(timezone.utc)
    cached = await get_cached_chart_file_id(weather_data, chart_type, as_of=as_of)
    if cached:
        return cached

    if not settings.super_admin_id:
        logger.warning("SUPER_ADMIN_ID is not configured; inline chart file_id cache cannot be created.")
        return None

    key = chart_cache_key(weather_data, chart_type, as_of=as_of)

    async def upload_chart() -> (str) | None:
        # Failures are cached briefly so a persistently failing chart does not
        # re-render (CPU) and re-upload on every request.
        img_bytes = await render_chart_bytes_async(weather_data, chart_type, as_of=as_of)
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
