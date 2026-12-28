from typing import Literal, final, cast
from datetime import date, datetime, timezone
from pydantic import BaseModel
from collections.abc import Sequence
import asyncio
import time


from loguru import logger

from adapters.caiyun import CaiyunAdapter
from adapters.qweather import QWeatherAdapter, WeatherProfile, HourKey
from core.config import settings
from domain.models import WeatherData, HourlyForecast, DailyForecast
from domain.locations import resolve_effective_location


def model_field(model: BaseModel, name: str) -> object:
    """Narrow Pydantic's dynamic field accessor at the merge boundary."""
    return cast(object, getattr(model, name))


@final
class WeatherFusionService:
    """QWeather-first router with optional Caiyun fallback or fusion."""

    _FUSED_CACHE_TTL = 60.0
    _FUSED_CACHE_MAX_ITEMS = 128

    def __init__(self) -> None:
        self.qweather = QWeatherAdapter()
        self.caiyun = CaiyunAdapter()
        # Short-lived in-process hot cache of fused WeatherData objects so
        # rapid view switches (default -> hourly -> daily -> card -> chart)
        # avoid repeated JSON decoding, Pydantic validation, and Caiyun merging.
        self._fused_cache: dict[tuple[str, str, str, float], tuple[float, WeatherData]] = {}
        self._fused_hits = 0
        self._fused_superset_hits = 0
        self._fused_misses = 0

    def clear_fused_cache(self) -> None:
        self._fused_cache.clear()

    def metrics(self) -> dict[str, object]:
        total = self._fused_hits + self._fused_misses
        hit_rate = round((self._fused_hits / total) * 100.0, 1) if total > 0 else 0.0
        return {
            "items": len(self._fused_cache),
            "hits": self._fused_hits,
            "superset_hits": self._fused_superset_hits,
            "misses": self._fused_misses,
            "hit_rate_pct": hit_rate,
        }

    def _caiyun_strategy(self) -> Literal["off", "fallback", "fusion"]:
        if not (self.caiyun_enabled and settings.caiyun_api_token):
            return "off"
        return settings.caiyun_mode

    def _fused_cache_get(self, coords: str, profile: WeatherProfile) -> WeatherData | None:
        now = time.monotonic()
        caiyun_mode = self._caiyun_strategy()
        grid_km = float(settings.grid_weather_distance_km)

        exact_key = (coords, profile, caiyun_mode, grid_km)
        entry = self._fused_cache.get(exact_key)
        if entry is not None:
            if entry[0] > now:
                _ = self._fused_cache.pop(exact_key, None)
                self._fused_cache[exact_key] = entry
                self._fused_hits += 1
                return entry[1].model_copy(deep=True)
            _ = self._fused_cache.pop(exact_key, None)

        # Superset reuse: a fresh 'full' snapshot strictly covers every
        # narrower view profile (hourly/daily/rain/indices/card/alert).
        if profile != "full":
            full_key = (coords, "full", caiyun_mode, grid_km)
            full_entry = self._fused_cache.get(full_key)
            if full_entry is not None:
                if full_entry[0] > now:
                    _ = self._fused_cache.pop(full_key, None)
                    self._fused_cache[full_key] = full_entry
                    self._fused_hits += 1
                    self._fused_superset_hits += 1
                    return full_entry[1].model_copy(deep=True)
                _ = self._fused_cache.pop(full_key, None)

        self._fused_misses += 1
        return None

    def _fused_cache_put(self, coords: str, profile: WeatherProfile, data: WeatherData) -> None:
        now = time.monotonic()
        caiyun_mode = self._caiyun_strategy()
        grid_km = float(settings.grid_weather_distance_km)
        key = (coords, profile, caiyun_mode, grid_km)
        _ = self._fused_cache.pop(key, None)
        self._fused_cache[key] = (now + self._FUSED_CACHE_TTL, data.model_copy(deep=True))
        if len(self._fused_cache) > self._FUSED_CACHE_MAX_ITEMS:
            expired = [k for k, (exp, _) in self._fused_cache.items() if exp <= now]
            for k in expired:
                _ = self._fused_cache.pop(k, None)
            while len(self._fused_cache) > self._FUSED_CACHE_MAX_ITEMS:
                _ = self._fused_cache.pop(next(iter(self._fused_cache)), None)

    def _fused_cache_invalidate(self, coords: str) -> None:
        stale = [k for k in self._fused_cache if k[0] == coords]
        for k in stale:
            _ = self._fused_cache.pop(k, None)

    async def aclose(self) -> None:
        self._fused_cache.clear()
        _ = await asyncio.gather(
            self.qweather.aclose(),
            self.caiyun.aclose(),
            return_exceptions=True,
        )

    @property
    def caiyun_enabled(self) -> bool:
        return settings.enable_caiyun_api

    @staticmethod
    def _hour_key(value: datetime) -> HourKey:
        """Build a timezone-safe key for matching provider hourly records."""
        if value.tzinfo is not None and value.utcoffset() is not None:
            return ("utc", int(value.timestamp() // 3600))
        return ("local", value.year, value.month, value.day, value.hour)

    @classmethod
    def _enrich_hourly_feels_like(cls, qweather_hours: list[HourlyForecast], caiyun_hours: Sequence[HourlyForecast]) -> int:
        """Fill missing QWeather feels-like values with native Caiyun values only."""
        native_caiyun = {
            cls._hour_key(hour.time): hour
            for hour in caiyun_hours
            if hour.feels_like is not None and not hour.feels_like_estimated
        }
        enriched = 0
        for hour in qweather_hours:
            if hour.feels_like is not None:
                continue
            caiyun_hour = native_caiyun.get(cls._hour_key(hour.time))
            if caiyun_hour is None:
                continue
            hour.feels_like = caiyun_hour.feels_like
            hour.feels_like_estimated = False
            hour.feels_like_source = "caiyun"
            enriched += 1
        return enriched

    @classmethod
    def _merge_hourly(cls, qweather_hours: list[HourlyForecast], caiyun_hours: Sequence[HourlyForecast]) -> int:
        """Merge hourly records by timestamp while preserving valid zeroes."""
        enriched_feels_like = cls._enrich_hourly_feels_like(
            qweather_hours,
            caiyun_hours,
        )
        caiyun_by_hour = {
            cls._hour_key(hour.time): hour
            for hour in caiyun_hours
        }
        qweather_keys: set[HourKey] = set()
        optional_fields = (
            "pop",
            "wind_speed",
            "wind_gust",
            "wind_direction_degrees",
            "humidity",
            "pressure",
            "cloud",
            "visibility",
            "uv_index",
            "radiation",
            "aqi",
            "pm2p5",
        )
        for hour in qweather_hours:
            key = cls._hour_key(hour.time)
            qweather_keys.add(key)
            caiyun_hour = caiyun_by_hour.get(key)
            if caiyun_hour is None:
                continue
            for field in optional_fields:
                if model_field(hour, field) is None and model_field(caiyun_hour, field) is not None:
                    setattr(hour, field, model_field(caiyun_hour, field))
                    hour.field_sources[field] = "caiyun"
                    if field == "aqi":
                        hour.aqi_code = caiyun_hour.aqi_code
                        hour.aqi_display = caiyun_hour.aqi_display
            if hour.precip is None and caiyun_hour.precip is not None:
                hour.precip = caiyun_hour.precip
                hour.precip_kind = caiyun_hour.precip_kind
                hour.precip_source = "caiyun"
                hour.field_sources["precip"] = "caiyun"
            if not hour.text and caiyun_hour.text:
                hour.text = caiyun_hour.text
                hour.icon = caiyun_hour.icon
                hour.field_sources["weather"] = "caiyun"

        for caiyun_hour in caiyun_hours:
            if cls._hour_key(caiyun_hour.time) not in qweather_keys:
                qweather_hours.append(caiyun_hour.model_copy(deep=True))

        def sort_ts(hour: HourlyForecast) -> float:
            moment = hour.time
            if moment.tzinfo is not None and moment.utcoffset() is not None:
                return moment.timestamp()
            return moment.replace(tzinfo=timezone.utc).timestamp()

        qweather_hours.sort(key=sort_ts)
        return enriched_feels_like

    @staticmethod
    def _merge_daily(qweather_days: list[DailyForecast], caiyun_days: Sequence[DailyForecast]) -> None:
        caiyun_by_date = {day.date.date(): day for day in caiyun_days}
        qweather_dates: set[date] = set()
        optional_fields = (
            "temp_avg",
            "precip_probability",
            "precip_day",
            "precip_day_probability",
            "precip_night",
            "precip_night_probability",
            "humidity",
            "vis",
            "pressure",
            "cloud",
            "radiation",
            "wind_speed_day",
            "wind_direction_day_degrees",
            "wind_speed_night",
            "wind_direction_night_degrees",
            "aqi",
            "pm2p5",
        )
        for day in qweather_days:
            date_key = day.date.date()
            qweather_dates.add(date_key)
            caiyun_day = caiyun_by_date.get(date_key)
            if caiyun_day is None:
                continue
            for field in optional_fields:
                if model_field(day, field) is None and model_field(caiyun_day, field) is not None:
                    setattr(day, field, model_field(caiyun_day, field))
                    day.field_sources[field] = "caiyun"
                    if field == "aqi":
                        day.aqi_code = caiyun_day.aqi_code
                        day.aqi_display = caiyun_day.aqi_display
                    if field == "temp_avg":
                        day.temp_avg_scope = caiyun_day.temp_avg_scope
                    if field in {"precip_day", "precip_night"}:
                        for suffix in ("kind", "window"):
                            setattr(day, f"{field}_{suffix}", model_field(caiyun_day, f"{field}_{suffix}"))
            if day.precip is None and caiyun_day.precip is not None:
                day.precip = caiyun_day.precip
                day.precip_kind = caiyun_day.precip_kind
                day.precip_source = "caiyun"
                day.field_sources["precip"] = "caiyun"

        for caiyun_day in caiyun_days:
            if caiyun_day.date.date() not in qweather_dates:
                qweather_days.append(caiyun_day.model_copy(deep=True))
        qweather_days.sort(key=lambda day: day.date)

    @staticmethod
    def _merge_realtime(qweather_data: WeatherData, caiyun_data: WeatherData) -> None:
        optional_fields = (
            "now_feels_like",
            "now_wind_speed",
            "now_wind_gust",
            "now_wind_direction_degrees",
            "now_humidity",
            "now_pressure",
            "now_vis",
            "now_cloud",
            "now_dew",
            "now_uv_index",
            "now_radiation",
        )
        for field in optional_fields:
            if model_field(qweather_data, field) is None and model_field(caiyun_data, field) is not None:
                setattr(qweather_data, field, model_field(caiyun_data, field))
                qweather_data.field_sources[field] = "caiyun"
        if qweather_data.now_precip is None and caiyun_data.now_precip is not None:
            qweather_data.now_precip = caiyun_data.now_precip
            qweather_data.now_precip_kind = caiyun_data.now_precip_kind
            qweather_data.now_precip_source = "caiyun"
            qweather_data.field_sources["now_precip"] = "caiyun"
        if not qweather_data.now_text and caiyun_data.now_text:
            qweather_data.now_text = caiyun_data.now_text
            qweather_data.now_icon = caiyun_data.now_icon
            qweather_data.field_sources["now_text"] = "caiyun"

    @staticmethod
    def _merge_air_quality(qweather_data: WeatherData, caiyun_data: WeatherData) -> None:
        if qweather_data.air_quality is None:
            if caiyun_data.air_quality is not None:
                qweather_data.air_quality = caiyun_data.air_quality.model_copy(deep=True)
            return
        if caiyun_data.air_quality is None:
            return
        qweather_air = qweather_data.air_quality
        caiyun_air = caiyun_data.air_quality
        # AQI, category and advice form one standard-specific bundle.
        if qweather_air.aqi is None and not qweather_air.aqi_display and caiyun_air.aqi is not None:
            for field in ("aqi", "aqi_code", "aqi_name", "aqi_display", "category",
                          "primary", "description", "health_effect", "sensitive_advice"):
                setattr(qweather_air, field, model_field(caiyun_air, field))
                qweather_air.field_sources[field] = "caiyun"
            qweather_air.pollutant_sub_indexes.clear()
        for field in ("pm2p5", "pm10", "o3", "so2", "no2", "co"):
            if model_field(qweather_air, field) is None and model_field(caiyun_air, field) is not None:
                setattr(qweather_air, field, model_field(caiyun_air, field))
                qweather_air.field_sources[field] = "caiyun"
                _ = qweather_air.pollutant_units.pop(field, None)
                _ = qweather_air.pollutant_sub_indexes.pop(field, None)
                if field in caiyun_air.pollutant_units:
                    qweather_air.pollutant_units[field] = caiyun_air.pollutant_units[field]

    @classmethod
    def _merge_weather(
        cls,
        qweather_data: WeatherData,
        caiyun_data: WeatherData,
        profile: WeatherProfile,
    ) -> WeatherData:
        """Merge native provider values without replacing valid QWeather fields."""
        # The current Caiyun package has no minutely entitlement. QWeather
        # remains the sole minute-level source even if an unexpected block is
        # present in a provider response.

        cls._merge_realtime(qweather_data, caiyun_data)

        if profile in {"full", "card", "hourly", "rain", "indices", "alert"}:
            cls._merge_air_quality(qweather_data, caiyun_data)

        qweather_data.observed_warning_feeds.update(caiyun_data.observed_warning_feeds)
        if not qweather_data.alerts:
            if caiyun_data.alerts:
                qweather_data.alerts = [alert.model_copy(deep=True) for alert in caiyun_data.alerts]
                qweather_data.field_sources["alerts"] = "caiyun"
        elif caiyun_data.alerts:
            existing_titles = {alert.title.strip().casefold() for alert in qweather_data.alerts}
            for alert in caiyun_data.alerts:
                if alert.title.strip().casefold() not in existing_titles:
                    qweather_data.alerts.append(alert.model_copy(deep=True))
                    existing_titles.add(alert.title.strip().casefold())

        if profile in {"full", "hourly", "rain", "alert"}:
            if not qweather_data.hourly and caiyun_data.hourly:
                qweather_data.hourly = [hour.model_copy(deep=True) for hour in caiyun_data.hourly]
            elif qweather_data.hourly and caiyun_data.hourly:
                enriched = cls._merge_hourly(
                    qweather_data.hourly,
                    caiyun_data.hourly,
                )
                if enriched:
                    logger.info(f"Fusion: added native Caiyun feels-like to {enriched} hours")

        if profile in {"full", "card", "daily", "alert"}:
            if not qweather_data.daily and caiyun_data.daily:
                qweather_data.daily = [day.model_copy(deep=True) for day in caiyun_data.daily]
            elif qweather_data.daily and caiyun_data.daily:
                cls._merge_daily(qweather_data.daily, caiyun_data.daily)

        if profile in {"full", "indices"} and caiyun_data.indices:
            existing_types = {index.type for index in qweather_data.indices}
            qweather_data.indices.extend(
                index.model_copy(deep=True)
                for index in caiyun_data.indices
                if index.type not in existing_types
            )

        if caiyun_data.summary:
            if qweather_data.summary:
                qweather_data.summary = (
                    f"{qweather_data.summary}\n彩云提示：{caiyun_data.summary}"
                )
            else:
                qweather_data.summary = caiyun_data.summary

        qweather_data.provider_summaries.update(caiyun_data.provider_summaries)
        if qweather_data.timezone is None:
            qweather_data.timezone = caiyun_data.timezone

        qweather_data.is_raining = bool(
            qweather_data.is_raining
            or (qweather_data.now_precip or 0) > 0
            or any(item.precip > 0 for item in qweather_data.minutely[:6])
            or any((hour.precip or 0) > 0 for hour in qweather_data.hourly[:3])
        )
        qweather_data.source = "fusion"
        return qweather_data

    async def get_fused_weather(
        self,
        location: str,
        *,
        profile: WeatherProfile = "full",
        refresh_qweather: bool = False,
    ) -> (WeatherData) | None:
        """Fetch QWeather and globally cached Caiyun data for one location."""
        logger.info(f"Fusion: resolving QWeather location for '{location}'")
        loc_info = await self.qweather.get_geo_location(location)

        if not loc_info:
            # Caiyun has no geocoder in the purchased package. It can only be a
            # final fallback when the caller already supplied coordinates.
            if self.caiyun_enabled and settings.caiyun_api_token and "," in location:
                caiyun_only = await self.caiyun.get_weather(location)
                if caiyun_only is not None:
                    logger.warning("Fusion: QWeather Geo failed; returning Caiyun coordinate fallback")
                return caiyun_only
            logger.warning(f"Fusion: could not resolve location '{location}'")
            return None

        resolved = resolve_effective_location(
            location, loc_info, grid_distance_km=settings.grid_weather_distance_km,
            default_timezone=settings.timezone,
        )
        coords = resolved.coords
        if refresh_qweather:
            self._fused_cache_invalidate(coords)
        else:
            cached_fused = self._fused_cache_get(coords, profile)
            if cached_fused is not None:
                return cached_fused

        caiyun_strategy = self._caiyun_strategy()

        if caiyun_strategy != "fusion":
            try:
                qweather_data = await self.qweather.get_weather(
                    location,
                    profile=profile,
                    refresh_qweather=refresh_qweather,
                    loc_info=loc_info,
                    resolved=resolved,
                )
            except Exception as error:
                logger.error(f"Fusion: QWeather failed with {type(error).__name__}")
                qweather_data = None
            if qweather_data is not None:
                self._fused_cache_put(coords, profile, qweather_data)
                return qweather_data
            if caiyun_strategy == "fallback":
                try:
                    caiyun_data = await self.caiyun.get_weather(coords)
                except Exception as error:
                    logger.error(f"Fusion: Caiyun fallback failed with {type(error).__name__}")
                    return None
                if caiyun_data is not None:
                    caiyun_data.location_name = resolved.name
                    caiyun_data.timezone = resolved.timezone
                    caiyun_data.coords = coords
                    logger.warning("Fusion: QWeather failed; returning on-demand Caiyun fallback")
                return caiyun_data
            return None

        qweather_task = asyncio.create_task(
            self.qweather.get_weather(
                location,
                profile=profile,
                refresh_qweather=refresh_qweather,
                loc_info=loc_info,
                resolved=resolved,
            )
        )
        caiyun_task = asyncio.create_task(self.caiyun.get_weather(coords))

        try:
            qweather_data = await qweather_task
        except Exception as error:
            logger.error(f"Fusion: QWeather failed with {type(error).__name__}")
            qweather_data = None

        caiyun_data = None
        if qweather_data is None:
            try:
                caiyun_data = await caiyun_task
            except Exception as error:
                logger.error(f"Fusion: Caiyun failed with {type(error).__name__}")
                caiyun_data = None
            if caiyun_data is not None:
                caiyun_data.location_name = resolved.name
                caiyun_data.timezone = resolved.timezone
                caiyun_data.coords = coords
                logger.warning("Fusion: QWeather weather failed; returning native Caiyun fallback")
            return caiyun_data

        # Give Caiyun a bounded extra wait after QWeather finishes; if it is
        # slow, return QWeather immediately while letting Caiyun populate its
        # 1h cache in the background for subsequent requests.
        try:
            caiyun_data = await asyncio.wait_for(
                asyncio.shield(caiyun_task),
                timeout=settings.caiyun_fusion_wait_seconds,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Fusion: Caiyun exceeded {:.1f}s wait budget; returning QWeather while Caiyun finishes caching",
                settings.caiyun_fusion_wait_seconds,
            )

            def _swallow(done: asyncio.Task[WeatherData | None]) -> None:
                if not done.cancelled():
                    _ = done.exception()

            caiyun_task.add_done_callback(_swallow)
            return qweather_data
        except Exception as error:
            logger.error(f"Fusion: Caiyun failed with {type(error).__name__}")
            return qweather_data

        if caiyun_data is None:
            self._fused_cache_put(coords, profile, qweather_data)
            return qweather_data

        merged = self._merge_weather(qweather_data, caiyun_data, profile)
        self._fused_cache_put(coords, profile, merged)
        return merged
