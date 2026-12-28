from typing import override
from domain.payloads import ObjectMap, is_object, as_object, as_objects, as_list, text_value, optional_text, decode_json
from typing import final
import asyncio
import re
import time
from datetime import date, datetime, timedelta
from typing import Literal, TypedDict
from collections.abc import Coroutine, Mapping
from zoneinfo import ZoneInfo

import httpx
from loguru import logger

from adapters.base import WeatherAdapter
from core.config import settings
from domain.locations import (
    GeoLocation,
    ResolvedLocation,
    haversine_distance_km,
    parse_coordinates,
    parse_geo_location,
    resolve_effective_location,
)
from domain.models import (
    AirQuality,
    HistoricalDaySummary,
    DailyForecast,
    HourlyForecast,
    LifeIndex,
    MinutelyPrecipitation,
    TideExtreme,
    TideForecast,
    TideStation,
    TropicalStorm,
    TyphoonPoint,
    TyphoonWindRadius,
    WarningAlert,
    WeatherData,
    normalize_warning_level,
)


type HourKey = tuple[str, int] | tuple[str, int, int, int, int]
type QueryParams = Mapping[str, str | int | float | bool]


class StormMeta(TypedDict):
    id: str
    name: str
    basin: str
    year: str
    is_active: bool


WeatherProfile = Literal["full", "card", "hourly", "daily", "rain", "indices", "alert"]

def profile_for_view(view: str) -> WeatherProfile:
    profiles: dict[str, WeatherProfile] = {"hourly": "hourly", "daily": "daily", "rain": "rain", "indices": "indices"}
    return profiles.get(view, "full")


# Grid weather (numerical model, 3-5 km) is requested instead of city weather
# when the geocoded city sits this far from the coordinates the user supplied.
# Grid responses reuse the city field names but omit vis, feelsLike and pop —
# those simply stay unset rather than being estimated.
GRID_FALLBACK_HOURS = {"24h": "24h", "72h": "72h", "168h": "72h", "240h": "72h"}
GRID_FALLBACK_DAYS = {"3d": "3d", "7d": "7d", "10d": "7d", "15d": "7d", "30d": "7d"}

_COMPASS_TO_CN: dict[str, str] = {
    "n": "北风",
    "nne": "东北偏北风",
    "ne": "东北风",
    "ene": "东北偏东风",
    "e": "东风",
    "ese": "东南偏东风",
    "se": "东南风",
    "sse": "东南偏南风",
    "s": "南风",
    "ssw": "西南偏南风",
    "sw": "西南风",
    "wsw": "西南偏西风",
    "w": "西风",
    "wnw": "西北偏西风",
    "nw": "西北风",
    "nnw": "西北偏北风",
}

_MOON_PHASE_TO_CN: dict[str, str] = {
    "new-moon": "新月",
    "waxing-crescent": "蛾眉月",
    "first-quarter": "上弦月",
    "waxing-gibbous": "盈凸月",
    "full-moon": "满月",
    "waning-gibbous": "亏凸月",
    "last-quarter": "下弦月",
    "waning-crescent": "残月",
}


@final
class QWeatherAdapter(WeatherAdapter):
    # Optional enrichments (history/air panels/indices) get a bounded
    # wait so one hung endpoint cannot drag every /tq to the full HTTP timeout.
    OPTIONAL_COMPONENT_TIMEOUT = 4.0

    """Adapter for QWeather using full-path endpoints and header auth."""

    _UNAVAILABLE_MARKER = "__qweather_data_unavailable__"

    def __init__(self) -> None:
        from services.qweather_auth import build_signer

        self.api_key = settings.qweather_api_key
        self.base_url = settings.qweather_api_host.rstrip("/")
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=4.0, read=8.0, pool=4.0),
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20, keepalive_expiry=60.0),
            http2=True,
        )
        self._request_count = 0
        self._success_count = 0
        self._total_latency_ms = 0.0
        # JWT when credentials are configured, otherwise the long-lived API key.
        self._jwt_signer = build_signer()
        if self._jwt_signer is None:
            logger.info("QWeather auth: API key")

    def metrics(self) -> dict[str, object]:
        avg_ms = round(self._total_latency_ms / self._request_count, 1) if self._request_count else 0.0
        return {
            "requests": self._request_count,
            "success": self._success_count,
            "avg_ms": avg_ms,
        }

    def _auth_headers(self) -> dict[str, str]:
        if self._jwt_signer is not None:
            try:
                return {"Authorization": f"Bearer {self._jwt_signer.token()}"}
            except Exception as error:
                # Never silently downgrade when JWT auth is explicitly mandated.
                logger.error(f"QWeather JWT signing failed: {error}")
                if settings.qweather_auth_mode == "jwt" or not self.api_key:
                    raise
        return {"X-QW-Api-Key": self.api_key or ""}

    async def aclose(self) -> None:
        await self.client.aclose()

    @classmethod
    def _is_unavailable_marker(cls, value: object) -> bool:
        return as_object(value).get(cls._UNAVAILABLE_MARKER) is True

    @staticmethod
    def _is_data_not_available_error(data: object) -> bool:
        error = as_object(as_object(data).get("error"))
        error_type = str(error.get("type") or "")
        error_title = str(error.get("title") or "")
        return "data-not-available" in error_type or error_title.lower() == "data not available"

    @classmethod
    def _unavailable_marker(cls, endpoint: str) -> ObjectMap:
        return {cls._UNAVAILABLE_MARKER: True, "endpoint": endpoint}

    async def _request(
        self,
        endpoint: str,
        params: QueryParams | None = None,
        *,
        allow_data_unavailable: bool = False,
    ) -> (ObjectMap) | None:
        """Request QWeather using the new full-path API style."""
        if not endpoint.startswith("/"):
            raise ValueError(f"QWeather endpoint must start with '/': {endpoint}")

        request_params = dict(params or {})
        _ = request_params.setdefault("lang", "zh")
        headers = self._auth_headers()
        url = f"{self.base_url}{endpoint}"

        max_attempts = 2
        started_at = time.perf_counter()
        self._request_count += 1
        for attempt in range(max_attempts):
            try:
                response = await self.client.get(url, params=request_params, headers=headers)
            except httpx.TransportError as error:
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(0.3)
                    continue
                self._total_latency_ms += (time.perf_counter() - started_at) * 1000.0
                logger.error(f"QWeather API Request Failed: {endpoint} - {error}")
                return None
            except Exception as e:
                self._total_latency_ms += (time.perf_counter() - started_at) * 1000.0
                logger.error(f"QWeather API Request Failed: {endpoint} - {e}")
                return None

            if response.status_code in {502, 503, 504} and attempt + 1 < max_attempts:
                await asyncio.sleep(0.3)
                continue

            self._total_latency_ms += (time.perf_counter() - started_at) * 1000.0
            try:
                data = as_object(decode_json(response.content))
            except ValueError:
                data = None

            if not response.is_success:
                if allow_data_unavailable and self._is_data_not_available_error(data):
                    self._success_count += 1
                    logger.debug(
                        "QWeather optional data unavailable: {} {}",
                        response.status_code,
                        endpoint,
                    )
                    return self._unavailable_marker(endpoint)
                logger.warning(
                    "QWeather API HTTP error: {} {} - {}",
                    response.status_code,
                    endpoint,
                    data if data is not None else response.text[:200],
                )
                return None

            if not data:
                logger.warning(
                    "QWeather API returned non-JSON success body: {} - {}",
                    endpoint,
                    response.text[:200],
                )
                return None

            if endpoint.startswith(("/v7/", "/geo/")):
                code = str(data.get("code") or "")
                if code == "200":
                    self._success_count += 1
                    logger.debug(f"QWeather API Success: {endpoint}")
                    return data
                if allow_data_unavailable and code == "204":
                    self._success_count += 1
                    logger.debug("QWeather optional v7/geo data unavailable (204): {}", endpoint)
                    return self._unavailable_marker(endpoint)
                logger.warning(f"QWeather API Error: {endpoint} - {code} - {data}")
                return None

            self._success_count += 1
            logger.debug(f"QWeather API Success: {endpoint}")
            return data
        return None

    @staticmethod
    def _to_float(value: object, default: float = 0.0) -> float:
        if value is None or value == "":
            return default
        try:
            return float(value) if isinstance(value, (str, int, float)) else default
        except (TypeError, ValueError):
            match = re.search(r"-?\d+(?:\.\d+)?", str(value))
            return float(match.group(0)) if match else default

    @classmethod
    def _to_int(cls, value: object, default: int = 0) -> int:
        return int(round(cls._to_float(value, float(default))))

    @classmethod
    def _optional_float(cls, value: object) -> (float) | None:
        """Parse an optional numeric field; unparseable values are missing, never 0."""
        if value in (None, ""):
            return None
        try:
            return float(value) if isinstance(value, (str, int, float)) else None
        except (TypeError, ValueError):
            match = re.search(r"-?\d+(?:\.\d+)?", str(value))
            return float(match.group(0)) if match else None

    @classmethod
    def _optional_int(cls, value: object) -> (int) | None:
        parsed = cls._optional_float(value)
        return int(round(parsed)) if parsed is not None else None

    @staticmethod
    def _as_text(value: object) -> str:
        if value is None:
            return ""
        if is_object(value):
            value = as_object(value)
            for key in ("name", "text", "category", "code"):
                if value.get(key):
                    return str(value[key])
            return ""
        return str(value)

    @staticmethod
    def _parse_datetime(value: object) -> (datetime) | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            logger.debug(f"Failed to parse QWeather datetime: {value}")
            return None

    @classmethod
    def _coord_location(cls, lon: object, lat: object) -> str:
        return f"{cls._to_float(lon):.2f},{cls._to_float(lat):.2f}"

    @staticmethod
    def _zone_or_none(tz_name: str | None) -> ZoneInfo | None:
        if not tz_name:
            return None
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(str(tz_name))
        except Exception:
            return None

    @staticmethod
    def _distance_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
        """Great-circle distance, used to detect a far-away geo match."""
        return haversine_distance_km(lon1, lat1, lon2, lat2)

    @staticmethod
    def _cache_coord_key(coords: str) -> str:
        """Bucket coordinate cache keys (~110m) to stop GPS jitter cache misses."""
        parsed = parse_coordinates(coords)
        if parsed is None:
            return coords
        return f"{parsed[0]:.3f},{parsed[1]:.3f}"

    @classmethod
    def _parse_coords(cls, location: str) -> tuple[float, float] | None:
        return parse_coordinates(location)

    @staticmethod
    def _seconds_until_local_midnight(tz_name: (str) | None) -> int:
        """Indices are per-location daily data; expire them at the location's midnight."""
        tzinfo = None
        if tz_name:
            try:
                from zoneinfo import ZoneInfo

                tzinfo = ZoneInfo(tz_name)
            except Exception:
                logger.debug(f"Unknown QWeather timezone: {tz_name}")
        now = datetime.now(tzinfo) if tzinfo else datetime.now()
        next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return max(60, int((next_midnight - now).total_seconds()))

    _GEO_CACHE_TTL = 30 * 24 * 3600

    @classmethod
    def _geo_cache_key(cls, location: str) -> str:
        """Normalize coordinate-style locations so nearby lookups share one cache entry."""
        normalized = location.strip().lower()
        parts = normalized.split(",")
        if len(parts) == 2:
            try:
                lon, lat = float(parts[0]), float(parts[1])
            except ValueError:
                pass
            else:
                return f"geo:{lon:.2f},{lat:.2f}"
        return f"geo:{normalized}"

    async def get_geo_location(self, location: str) -> GeoLocation | None:
        """Resolve and validate one city, preserving the provider coordinates."""
        from utils.cache import cache

        cache_key = self._geo_cache_key(location)
        cached = parse_geo_location(await cache.get(cache_key))
        if cached is not None:
            return cached

        async def resolve_location() -> GeoLocation | None:
            data = await self._request("/geo/v2/city/lookup", {"location": location})
            records = as_list(as_object(data).get("location"))
            if records:
                return parse_geo_location(records[0])
            # Only simplify display names, never reinterpret a longitude as a city.
            if "," in location and parse_coordinates(location) is None:
                simple_loc = location.split(",")[0].strip()
                if simple_loc:
                    data = await self._request("/geo/v2/city/lookup", {"location": simple_loc})
                    records = as_list(as_object(data).get("location"))
                    if records:
                        return parse_geo_location(records[0])
            return None

        return parse_geo_location(await cache.get_or_set(cache_key, resolve_location, ttl=self._GEO_CACHE_TTL))

    async def get_geo_candidates(self, location: str, limit: int = 4) -> list[GeoLocation]:
        from utils.cache import cache

        single_key = self._geo_cache_key(location)

        async def resolve_candidates() -> list[GeoLocation] | None:
            data = await self._request("/geo/v2/city/lookup", {"location": location})
            parsed = [
                geo
                for raw in as_list(as_object(data).get("location"))[:10]
                if (geo := parse_geo_location(raw)) is not None
            ]
            if parsed:
                # Warm the single-location cache entry immediately so the
                # follow-up weather fetch never pays a second GeoAPI round-trip.
                if await cache.get(single_key) is None:
                    await cache.set(single_key, parsed[0], ttl=self._GEO_CACHE_TTL)
                return parsed
            return None

        values = await cache.get_or_set(
            f"{single_key}:multi", resolve_candidates, ttl=self._GEO_CACHE_TTL,
        )
        candidates = [geo for raw in as_list(values)[:limit] if (geo := parse_geo_location(raw)) is not None]
        if candidates and await cache.get(single_key) is None:
            await cache.set(single_key, candidates[0], ttl=self._GEO_CACHE_TTL)
        return candidates

    async def _cached_request(
        self,
        cache_key: str,
        endpoint: str,
        params: QueryParams | None,
        *,
        ttl: int,
        unavailable_ttl: (int) | None = None,
        allow_data_unavailable: bool = False,
        force_refresh: bool = False,
    ) -> (ObjectMap) | None:
        from utils.cache import cache

        def resolve_ttl(value: ObjectMap) -> int:
            if unavailable_ttl is not None and self._is_unavailable_marker(value):
                return unavailable_ttl
            return ttl

        value = await cache.get_or_set(
            cache_key,
            lambda: self._request(
                endpoint,
                params,
                allow_data_unavailable=allow_data_unavailable,
            ),
            ttl=resolve_ttl,
            force_refresh=force_refresh,
        )
        return as_object(value) or None

    @classmethod
    def _v1_metric(cls, value: object) -> tuple[float | None, str]:
        if is_object(value):
            obj = as_object(value)
            return cls._optional_float(obj.get("value")), text_value(obj.get("unit")).strip().lower()
        return cls._optional_float(value), ""

    @classmethod
    def _v1_temp(cls, value: object) -> float | None:
        num, _ = cls._v1_metric(value)
        return round(num, 1) if num is not None else None

    @classmethod
    def _v1_speed_kmh(cls, value: object) -> float | None:
        num, unit = cls._v1_metric(value)
        if num is None:
            return None
        if unit in {"m/s", "mps", ""}:
            return round(num * 3.6, 1)
        return round(num, 1)

    @classmethod
    def _v1_distance_km(cls, value: object) -> float | None:
        num, unit = cls._v1_metric(value)
        if num is None:
            return None
        if unit == "m":
            return round(num / 1000.0, 1)
        return round(num, 1)

    @classmethod
    def _v1_pressure_hpa(cls, value: object) -> float | None:
        num, unit = cls._v1_metric(value)
        if num is None:
            return None
        if unit == "pa":
            return round(num / 100.0, 1)
        return round(num, 1)

    @classmethod
    def _v1_ratio_pct(cls, value: object) -> float | None:
        num = cls._optional_float(value)
        if num is None:
            return None
        if 0.0 <= num <= 1.0:
            return round(num * 100.0, 1)
        return round(max(0.0, min(100.0, num)), 1)

    @classmethod
    def _v1_ratio_int_pct(cls, value: object) -> int | None:
        pct = cls._v1_ratio_pct(value)
        return int(round(pct)) if pct is not None else None

    @classmethod
    def _v1_hhmm(cls, value: object) -> str | None:
        raw = optional_text(value)
        if not raw:
            return None
        parsed = cls._parse_datetime(raw)
        if parsed is not None:
            return parsed.strftime("%H:%M")
        return raw

    @staticmethod
    def _v1_precip_type(value: object) -> str | None:
        raw = text_value(value).strip().lower()
        if not raw or raw == "none":
            return None
        return raw

    @classmethod
    def _v1_wind(cls, wind_obj: object) -> tuple[str, str, float | None, float | None]:
        wind = as_object(wind_obj)
        direction = as_object(wind.get("direction"))
        compass = text_value(direction.get("compass")).strip().lower()
        wind_dir = _COMPASS_TO_CN.get(compass, compass.upper() if compass else "")
        wind_deg = cls._optional_float(direction.get("degree"))
        scale_raw = wind.get("scale")
        wind_scale = str(scale_raw).strip() if scale_raw not in (None, "") else ""
        wind_speed = cls._v1_speed_kmh(wind.get("speed"))
        return wind_dir, wind_scale, wind_speed, wind_deg

    @staticmethod
    def _v1_moon_phase(value: object) -> str | None:
        raw = text_value(value).strip()
        if not raw:
            return None
        return _MOON_PHASE_TO_CN.get(raw.lower(), raw)

    # Weather API v1 unifies day/night condition codes to daytime codes (100-103, 300-301, 406-407).
    # Map them back to QWeather's official night codes so night periods and daily night icons show moons.
    _V1_DAY_TO_NIGHT_ICON: dict[str, str] = {
        "100": "150",
        "101": "151",
        "102": "152",
        "103": "153",
        "300": "350",
        "301": "351",
        "406": "456",
        "407": "457",
    }

    @classmethod
    def normalize_v1_icon_code(cls, code: str, *, is_night: bool) -> str:
        clean = code.strip()
        if not is_night or not clean:
            return clean
        return cls._V1_DAY_TO_NIGHT_ICON.get(clean, clean)

    @staticmethod
    def _hhmm_to_minutes(hhmm: str | None) -> int | None:
        if not hhmm or ":" not in hhmm:
            return None
        parts = hhmm.strip().split(":", 1)
        try:
            hour, minute = int(parts[0]), int(parts[1])
        except ValueError:
            return None
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour * 60 + minute
        return None

    @classmethod
    def _build_astro_windows(cls, daily_list: list[DailyForecast]) -> dict[date, tuple[int, int]]:
        windows: dict[date, tuple[int, int]] = {}
        for day in daily_list:
            rise = cls._hhmm_to_minutes(day.sunrise)
            set_ = cls._hhmm_to_minutes(day.sunset)
            if rise is not None and set_ is not None and rise < set_:
                windows[day.date.date()] = (rise, set_)
        return windows

    @staticmethod
    def is_night_moment(
        moment: datetime,
        astro_windows: dict[date, tuple[int, int]] | None = None,
    ) -> bool:
        cur_min = moment.hour * 60 + moment.minute
        window = astro_windows.get(moment.date()) if astro_windows else None
        sunrise_min, sunset_min = window if window is not None else (6 * 60, 18 * 60)
        return cur_min < sunrise_min or cur_min >= sunset_min

    def _map_daily_v1(self, daily_data: ObjectMap) -> list[DailyForecast]:
        daily_list: list[DailyForecast] = []
        for d in as_objects(daily_data.get("days")):
            start_dt = self._parse_datetime(d.get("forecastStartTime"))
            temp_max = self._v1_temp(d.get("temperatureMax"))
            temp_min = self._v1_temp(d.get("temperatureMin"))
            if start_dt is None or temp_min is None or temp_max is None:
                logger.warning(f"Skipping QWeather v1 daily record missing date/temp: {d.get('forecastStartTime')}")
                continue
            forecast_date = start_dt.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
            astro = as_object(d.get("astro"))
            daytime = as_object(d.get("daytime"))
            nighttime = as_object(d.get("nighttime"))
            day_cond = as_object(daytime.get("condition"))
            night_cond = as_object(nighttime.get("condition"))

            day_dir, day_scale, day_speed, day_deg = self._v1_wind(daytime.get("wind"))
            night_dir, night_scale, night_speed, night_deg = self._v1_wind(nighttime.get("wind"))
            day_gust = self._v1_speed_kmh(daytime.get("windGustMax"))
            night_gust = self._v1_speed_kmh(nighttime.get("windGustMax"))

            day_precip_obj = as_object(daytime.get("precipitation"))
            night_precip_obj = as_object(nighttime.get("precipitation"))
            day_amt, _ = self._v1_metric(day_precip_obj.get("amount"))
            night_amt, _ = self._v1_metric(night_precip_obj.get("amount"))
            day_prob = self._v1_ratio_pct(day_precip_obj.get("probability"))
            night_prob = self._v1_ratio_pct(night_precip_obj.get("probability"))

            total_precip: float | None = None
            if day_amt is not None or night_amt is not None:
                total_precip = round((day_amt or 0.0) + (night_amt or 0.0), 2)
            probs = [p for p in (day_prob, night_prob) if p is not None]
            total_prob = max(probs) if probs else None

            hum_vals = [h for h in (self._v1_ratio_int_pct(daytime.get("humidity")), self._v1_ratio_int_pct(nighttime.get("humidity"))) if h is not None]
            humidity = int(round(sum(hum_vals) / len(hum_vals))) if hum_vals else None
            cloud_vals = [c for c in (self._v1_ratio_int_pct(daytime.get("cloudCover")), self._v1_ratio_int_pct(nighttime.get("cloudCover"))) if c is not None]
            cloud = int(round(sum(cloud_vals) / len(cloud_vals))) if cloud_vals else None

            uv_raw = d.get("uvIndexMax")
            uv_str = str(uv_raw).strip() if uv_raw not in (None, "") else None
            temp_avg = self._v1_temp(d.get("temperatureAvg"))

            field_sources: dict[str, Literal["qweather", "caiyun"]] = {
                "temperature": "qweather",
                "weather": "qweather",
            }
            if temp_avg is not None:
                field_sources["temp_avg"] = "qweather"
            if total_prob is not None:
                field_sources["precip_probability"] = "qweather"
            if day_amt is not None:
                field_sources["precip_day"] = "qweather"
            if night_amt is not None:
                field_sources["precip_night"] = "qweather"
            if day_gust is not None:
                field_sources["wind_gust_day"] = "qweather"
            if night_gust is not None:
                field_sources["wind_gust_night"] = "qweather"

            daily_list.append(
                DailyForecast(
                    date=forecast_date,
                    temp_min=temp_min,
                    temp_max=temp_max,
                    temp_avg=temp_avg,
                    temp_avg_scope="full_day" if temp_avg is not None else None,
                    text_day=text_value(day_cond.get("text")),
                    icon_day=self.normalize_v1_icon_code(text_value(day_cond.get("code")), is_night=False),
                    text_night=text_value(night_cond.get("text")) or text_value(day_cond.get("text")),
                    icon_night=self.normalize_v1_icon_code(
                        text_value(night_cond.get("code")) or text_value(day_cond.get("code")),
                        is_night=True,
                    ),
                    precip=total_precip,
                    precip_kind="amount" if total_precip is not None else None,
                    precip_source="qweather" if total_precip is not None else None,
                    precip_probability=total_prob,
                    precip_day=round(day_amt, 2) if day_amt is not None else None,
                    precip_day_kind="amount" if day_amt is not None else None,
                    precip_day_window="07–19时" if day_amt is not None else None,
                    precip_day_probability=day_prob,
                    precip_night=round(night_amt, 2) if night_amt is not None else None,
                    precip_night_kind="amount" if night_amt is not None else None,
                    precip_night_window="19–次日07时" if night_amt is not None else None,
                    precip_night_probability=night_prob,
                    humidity=humidity,
                    uv_index=uv_str,
                    cloud=cloud,
                    sunrise=self._v1_hhmm(astro.get("sunrise")),
                    sunset=self._v1_hhmm(astro.get("sunset")),
                    moon_phase=self._v1_moon_phase(astro.get("moonPhase")),
                    moon_rise=self._v1_hhmm(astro.get("moonrise")),
                    moon_set=self._v1_hhmm(astro.get("moonset")),
                    wind_dir_day=day_dir or None,
                    wind_scale_day=day_scale or None,
                    wind_speed_day=day_speed,
                    wind_gust_day=day_gust,
                    wind_direction_day_degrees=day_deg,
                    wind_dir_night=night_dir or None,
                    wind_scale_night=night_scale or None,
                    wind_speed_night=night_speed,
                    wind_gust_night=night_gust,
                    wind_direction_night_degrees=night_deg,
                    field_sources=field_sources,
                )
            )
        return daily_list

    def _map_daily(self, daily_data: (ObjectMap) | None) -> list[DailyForecast]:
        if not daily_data:
            return []
        if isinstance(daily_data.get("days"), list):
            return self._map_daily_v1(daily_data)
        daily_list: list[DailyForecast] = []

        for d in as_objects(daily_data.get("daily")):
            try:
                forecast_date = datetime.strptime(text_value(d["fxDate"]), "%Y-%m-%d")
                temp_min = self._optional_float(d.get("tempMin"))
                temp_max = self._optional_float(d.get("tempMax"))
            except (KeyError, TypeError, ValueError) as e:
                logger.warning(f"Skipping malformed QWeather daily record: {e}")
                continue
            if temp_min is None or temp_max is None:
                logger.warning(f"Skipping QWeather daily record missing temperature: {d.get('fxDate')}")
                continue
            daily_list.append(
                DailyForecast(
                    date=forecast_date,
                    temp_min=temp_min,
                    temp_max=temp_max,
                    text_day=text_value(d.get("textDay")),
                    icon_day=text_value(d.get("iconDay")),
                    text_night=text_value(d.get("textNight")),
                    icon_night=text_value(d.get("iconNight")),
                    precip=self._optional_float(d.get("precip")),
                    precip_kind="amount" if d.get("precip") not in (None, "") else None,
                    precip_source="qweather" if d.get("precip") not in (None, "") else None,
                    sunrise=optional_text(d.get("sunrise")),
                    sunset=optional_text(d.get("sunset")),
                    moon_phase=optional_text(d.get("moonPhase")),
                    moon_rise=optional_text(d.get("moonrise")),
                    moon_set=optional_text(d.get("moonset")),
                    humidity=self._optional_int(d.get("humidity")),
                    vis=self._optional_float(d.get("vis")),
                    uv_index=optional_text(d.get("uvIndex")),
                    pressure=self._optional_float(d.get("pressure")),
                    cloud=self._optional_int(d.get("cloud")),
                    wind_dir_day=optional_text(d.get("windDirDay")),
                    wind_scale_day=optional_text(d.get("windScaleDay")),
                    wind_speed_day=self._optional_float(d.get("windSpeedDay")),
                    wind_dir_night=optional_text(d.get("windDirNight")),
                    wind_scale_night=optional_text(d.get("windScaleNight")),
                    wind_speed_night=self._optional_float(d.get("windSpeedNight")),
                    field_sources={
                        "temperature": "qweather",
                        "weather": "qweather",
                    },
                )
            )
        return daily_list

    def _map_hourly_v1(
        self,
        hourly_data: ObjectMap,
        now_data: ObjectMap | None,
        astro_windows: dict[date, tuple[int, int]] | None = None,
    ) -> list[HourlyForecast]:
        hourly_list: list[HourlyForecast] = []
        for h in as_objects(hourly_data.get("hours")):
            fx_time = self._parse_datetime(h.get("forecastTime"))
            temp = self._v1_temp(h.get("temperature"))
            if fx_time is None or temp is None:
                logger.warning(f"Skipping QWeather v1 hourly record with missing time/temp: {h.get('forecastTime')}")
                continue
            cond = as_object(h.get("condition"))
            icon_code = self.normalize_v1_icon_code(
                text_value(cond.get("code")),
                is_night=self.is_night_moment(fx_time, astro_windows),
            )
            feels_like = self._v1_temp(h.get("feelsLike"))
            wind_dir, wind_scale, wind_speed, wind_deg = self._v1_wind(h.get("wind"))
            wind_gust = self._v1_speed_kmh(h.get("windGust"))
            precip_obj = as_object(h.get("precipitation"))
            precip_amt, _ = self._v1_metric(precip_obj.get("amount"))
            precip_prob = self._v1_ratio_pct(precip_obj.get("probability"))
            precip_type = self._v1_precip_type(precip_obj.get("type"))
            uv_index = self._optional_float(h.get("uvIndex"))
            visibility = self._v1_distance_km(h.get("visibility"))
            dew = self._v1_temp(h.get("dewPoint"))
            pressure = self._v1_pressure_hpa(h.get("pressure"))

            field_sources: dict[str, Literal["qweather", "caiyun"]] = {
                "temperature": "qweather",
                "weather": "qweather",
            }
            if feels_like is not None:
                field_sources["feels_like"] = "qweather"
            if wind_gust is not None:
                field_sources["wind_gust"] = "qweather"
            if uv_index is not None:
                field_sources["uv_index"] = "qweather"

            hourly_list.append(
                HourlyForecast(
                    time=fx_time,
                    temp=temp,
                    feels_like=feels_like,
                    feels_like_estimated=False,
                    feels_like_source="qweather" if feels_like is not None else None,
                    text=text_value(cond.get("text")),
                    icon=icon_code,
                    pop=precip_prob,
                    precip=round(precip_amt, 2) if precip_amt is not None else None,
                    precip_kind="amount" if precip_amt is not None else None,
                    precip_source="qweather" if precip_amt is not None else None,
                    precip_type=precip_type,
                    wind_dir=wind_dir,
                    wind_scale=wind_scale,
                    wind_speed=wind_speed,
                    wind_gust=wind_gust,
                    wind_direction_degrees=wind_deg,
                    humidity=self._v1_ratio_int_pct(h.get("humidity")),
                    pressure=pressure,
                    cloud=self._v1_ratio_int_pct(h.get("cloudCover")),
                    dew=dew,
                    uv_index=uv_index,
                    visibility=visibility,
                    field_sources=field_sources,
                )
            )

        if hourly_list and now_data and "temperature" in now_data:
            try:
                current_obs_time = self._parse_datetime(now_data.get("validTime"))
                current_temp = self._v1_temp(now_data.get("temperature"))
                if current_obs_time and current_temp is not None:
                    current_hour_time = current_obs_time.replace(minute=0, second=0, microsecond=0)
                    if hourly_list[0].time > current_hour_time:
                        cond = as_object(now_data.get("condition"))
                        feels = self._v1_temp(now_data.get("feelsLike"))
                        w_dir, w_scale, w_speed, w_deg = self._v1_wind(now_data.get("wind"))
                        p_obj = as_object(now_data.get("precipitation"))
                        p_amt, _ = self._v1_metric(p_obj.get("amount"))
                        hourly_list.insert(
                            0,
                            HourlyForecast(
                                time=current_hour_time,
                                temp=current_temp,
                                feels_like=feels,
                                feels_like_estimated=False,
                                feels_like_source="qweather" if feels is not None else None,
                                text=text_value(cond.get("text")),
                                icon=self.normalize_v1_icon_code(
                                    text_value(cond.get("code")),
                                    is_night=self.is_night_moment(current_obs_time, astro_windows),
                                ),
                                pop=None,
                                precip=round(p_amt, 2) if p_amt is not None else None,
                                precip_kind="amount" if p_amt is not None else None,
                                precip_source="qweather" if p_amt is not None else None,
                                precip_type=self._v1_precip_type(p_obj.get("type")),
                                wind_dir=w_dir,
                                wind_scale=w_scale,
                                wind_speed=w_speed,
                                wind_gust=self._v1_speed_kmh(now_data.get("windGust")),
                                wind_direction_degrees=w_deg,
                                humidity=self._v1_ratio_int_pct(now_data.get("humidity")),
                                pressure=self._v1_pressure_hpa(now_data.get("pressure")),
                                cloud=self._v1_ratio_int_pct(now_data.get("cloudCover")),
                                dew=self._v1_temp(now_data.get("dewPoint")),
                                uv_index=self._optional_float(now_data.get("uvIndex")),
                                visibility=self._v1_distance_km(now_data.get("visibility")),
                                field_sources={
                                    "temperature": "qweather",
                                    "weather": "qweather",
                                    **({"feels_like": "qweather"} if feels is not None else {}),
                                },
                            ),
                        )
            except Exception as e:
                logger.warning(f"Failed to prepend QWeather v1 current hour data: {e}")
        return hourly_list

    def _map_hourly(
        self,
        hourly_data: (ObjectMap) | None,
        now_data: ObjectMap,
        astro_windows: dict[date, tuple[int, int]] | None = None,
    ) -> list[HourlyForecast]:
        if hourly_data and isinstance(hourly_data.get("hours"), list):
            return self._map_hourly_v1(hourly_data, now_data, astro_windows)
        hourly_list: list[HourlyForecast] = []
        if hourly_data:
            for h in as_objects(hourly_data.get("hourly")):
                fx_time = self._parse_datetime(h.get("fxTime"))
                temp = self._optional_float(h.get("temp"))
                if fx_time is None or temp is None:
                    logger.warning(
                        f"Skipping QWeather hourly record with missing time/temp: {h.get('fxTime')}"
                    )
                    continue
                humidity = self._optional_int(h.get("humidity"))
                wind_speed = self._optional_float(h.get("windSpeed"))
                dew = self._optional_float(h.get("dew"))
                precip = self._optional_float(h.get("precip"))
                hourly_list.append(
                    HourlyForecast(
                        time=fx_time,
                        temp=temp,
                        text=text_value(h.get("text")),
                        icon=text_value(h.get("icon")),
                        pop=self._optional_float(h.get("pop")),
                        precip=precip,
                        precip_kind="amount" if precip is not None else None,
                        precip_source="qweather" if precip is not None else None,
                        wind_dir=text_value(h.get("windDir")),
                        wind_scale=text_value(h.get("windScale")),
                        wind_speed=wind_speed,
                        humidity=humidity,
                        pressure=self._optional_float(h.get("pressure")),
                        cloud=self._optional_int(h.get("cloud")),
                        dew=dew,
                        uv_index=self._optional_float(h.get("uvIndex")),
                        visibility=self._optional_float(h.get("vis")),
                        field_sources={
                            "temperature": "qweather",
                            "weather": "qweather",
                        },
                    )
                )

        if hourly_list and now_data:
            try:
                now = as_object(now_data["now"])
                current_obs_time = self._parse_datetime(now.get("obsTime"))
                current_temp = self._optional_float(now.get("temp"))
                if current_obs_time and current_temp is not None:
                    current_hour_time = current_obs_time.replace(minute=0, second=0, microsecond=0)
                    if hourly_list[0].time > current_hour_time:
                        current_precip = self._optional_float(now.get("precip"))
                        hourly_list.insert(
                            0,
                            HourlyForecast(
                                time=current_hour_time,
                                temp=current_temp,
                                feels_like=self._optional_float(now.get("feelsLike")),
                                feels_like_estimated=False,
                                feels_like_source="qweather",
                                text=text_value(now.get("text")),
                                icon=text_value(now.get("icon")),
                                pop=None,
                                precip=current_precip,
                                precip_kind="amount" if current_precip is not None else None,
                                precip_source="qweather" if current_precip is not None else None,
                                wind_dir=text_value(now.get("windDir")),
                                wind_scale=text_value(now.get("windScale")),
                                wind_speed=(
                                    self._optional_float(now.get("windSpeed"))
                                ),
                                humidity=self._optional_int(now.get("humidity")),
                                pressure=self._optional_float(now.get("pressure")),
                                cloud=self._optional_int(now.get("cloud")),
                                dew=self._optional_float(now.get("dew")),
                                visibility=self._optional_float(now.get("vis")),
                                field_sources={
                                    "temperature": "qweather",
                                    "weather": "qweather",
                                },
                            ),
                        )
            except Exception as e:
                logger.warning(f"Failed to prepend current hour data: {e}")

        return hourly_list

    def _map_minutely(self, minutely_data: (ObjectMap) | None) -> list[MinutelyPrecipitation]:
        minutely_list: list[MinutelyPrecipitation] = []
        if not minutely_data:
            return minutely_list

        for item in as_objects(minutely_data.get("minutely")):
            fx_time = self._parse_datetime(item.get("fxTime"))
            if fx_time is None:
                logger.warning("Skipping QWeather minutely record with unparseable fxTime")
                continue
            minutely_list.append(
                MinutelyPrecipitation(
                    time=fx_time,
                    precip=self._to_float(item.get("precip")),
                    probability=None,
                    precip_type=optional_text(item.get("type")),
                    precip_kind="amount",
                    interval_minutes=5,
                    source="qweather",
                )
            )
        return minutely_list

    def _map_alerts(self, warning_data: (ObjectMap) | None) -> list[WarningAlert]:
        alerts: list[WarningAlert] = []
        if not warning_data:
            return alerts

        for item in as_objects(warning_data.get("alerts")):
            event_type = item.get("eventType")
            color = self._as_text(item.get("color"))
            severity = self._as_text(item.get("severity"))
            description = text_value(item.get("description"))
            instruction = text_value(item.get("instruction"))
            text = "\n".join(part for part in (description, instruction) if part)
            alerts.append(
                WarningAlert(
                    title=text_value(item.get("headline")) or text_value(item.get("title")) or self._as_text(event_type) or "天气预警",
                    type=self._as_text(event_type),
                    level=normalize_warning_level(color if color else severity),
                    text=text,
                    pub_time=self._parse_datetime(item.get("issuedTime")),
                    source="QWeather",
                    status=self._as_text(item.get("messageType")),
                    alert_id=optional_text(item.get("id")),
                    expire_time=self._parse_datetime(item.get("expireTime")),
                )
            )
        return alerts

    def _map_air_quality(self, air_data: (ObjectMap) | None) -> (AirQuality) | None:
        if not air_data:
            return None

        indexes = as_objects(air_data.get("indexes"))
        if not indexes:
            return None

        preferred_codes = {"cn-mee", "cn_mep", "chn", "china", "cn"}
        selected = next((i for i in indexes if str(i.get("code", "")).lower() in preferred_codes), None)
        selected = selected or next((i for i in indexes if str(i.get("code", "")).lower() != "qaqi"), None)
        selected = selected or indexes[0]

        primary = as_object(selected.get("primaryPollutant"))
        health = as_object(selected.get("health"))
        advice = as_object(health.get("advice"))

        pollutants: dict[str, (float) | None] = {
            "pm2p5": None,
            "pm10": None,
            "o3": None,
            "so2": None,
            "no2": None,
            "co": None,
        }
        units: dict[str, str] = {}
        sub_indexes: dict[str, str] = {}
        for pollutant in as_objects(air_data.get("pollutants")):
            code = re.sub(
                r"[^a-z0-9]",
                "",
                str(pollutant.get("code") or pollutant.get("name") or "").lower(),
            )
            if code in {"pm25", "pm2p5"}:
                target = "pm2p5"
            elif code in pollutants:
                target = code
            else:
                continue
            concentration = as_object(pollutant.get("concentration"))
            pollutants[target] = self._optional_float(concentration.get("value"))
            if concentration.get("unit"):
                units[target] = str(concentration["unit"])
            sub = next((i for i in as_objects(pollutant.get("subIndexes"))
                        if i.get("code") == selected.get("code")), None)
            if sub is not None:
                value = sub.get("aqiDisplay")
                if value in (None, ""):
                    value = sub.get("aqi")
                if value not in (None, ""):
                    sub_indexes[target] = str(value)

        raw_aqi = selected.get("aqi")
        if raw_aqi in (None, ""):
            raw_aqi = selected.get("aqiDisplay")

        return AirQuality(
            aqi=self._optional_float(raw_aqi),
            aqi_code=str(selected.get("code") or ""),
            aqi_name=str(selected.get("name") or ""),
            aqi_display=str(selected.get("aqiDisplay") or ""),
            pollutant_units=units,
            pollutant_sub_indexes=sub_indexes,
            health_effect=self._as_text(health.get("effect")),
            sensitive_advice=self._as_text(advice.get("sensitivePopulation")),
            category=self._as_text(selected.get("category") or selected.get("level")),
            primary=self._as_text(primary),
            pm2p5=pollutants["pm2p5"], pm10=pollutants["pm10"],
            o3=pollutants["o3"], so2=pollutants["so2"],
            no2=pollutants["no2"], co=pollutants["co"],
            description=self._as_text(advice.get("generalPopulation") or health.get("effect")),
            source="qweather",
            field_sources={
                "aqi": "qweather",
                **({key: "qweather" for key, value in pollutants.items() if value is not None}),
            },
        )

    def _map_hourly_air_quality(
        self,
        air_data: (ObjectMap) | None,
    ) -> dict[HourKey, AirQuality]:
        if not air_data:
            return {}
        records = air_data.get("hours") or air_data.get("hourly")
        mapped: dict[HourKey, AirQuality] = {}
        for record in as_objects(records):
            forecast_time = self._parse_datetime(
                record.get("forecastTime") or record.get("fxTime") or record.get("time")
            )
            air_quality = self._map_air_quality(record)
            if forecast_time is None or air_quality is None:
                continue
            if forecast_time.tzinfo is not None and forecast_time.utcoffset() is not None:
                key = ("utc", int(forecast_time.timestamp() // 3600))
            else:
                key = (
                    "local",
                    forecast_time.year,
                    forecast_time.month,
                    forecast_time.day,
                    forecast_time.hour,
                )
            mapped[key] = air_quality
        return mapped

    def _map_daily_air_quality(
        self,
        air_data: (ObjectMap) | None,
        *,
        tz_name: str | None = None,
    ) -> dict[date, AirQuality]:
        if not air_data:
            return {}
        target_zone = self._zone_or_none(tz_name) or self._zone_or_none(settings.timezone)
        records = air_data.get("days") or air_data.get("daily")
        mapped: dict[date, AirQuality] = {}
        for record in as_objects(records):
            forecast_time = self._parse_datetime(
                record.get("forecastStartTime")
                or record.get("forecastDate")
                or record.get("fxDate")
            )
            air_quality = self._map_air_quality(record)
            if forecast_time is not None and air_quality is not None:
                if forecast_time.tzinfo is not None and target_zone is not None:
                    local_day = forecast_time.astimezone(target_zone).date()
                else:
                    local_day = forecast_time.date()
                mapped[local_day] = air_quality
        return mapped

    def _map_history(self, history_data: (ObjectMap) | None) -> (HistoricalDaySummary) | None:
        """Map Time Machine's weatherDaily block (field names differ from /v7/weather)."""
        if not history_data or self._is_unavailable_marker(history_data):
            return None
        daily = as_object(history_data.get("weatherDaily"))
        if not daily:
            return None
        raw_date = str(daily.get("date") or "")
        try:
            parsed_date = datetime.strptime(raw_date[:10], "%Y-%m-%d")
        except ValueError:
            parsed_date = self._parse_datetime(raw_date)
            if parsed_date is None:
                logger.debug(f"Unparseable historical date: {raw_date}")
                return None
        return HistoricalDaySummary(
            date=parsed_date,
            temp_max=self._optional_float(daily.get("tempMax")),
            temp_min=self._optional_float(daily.get("tempMin")),
            humidity=self._optional_int(daily.get("humidity")),
            precip=self._optional_float(daily.get("precip")),
            pressure=self._optional_float(daily.get("pressure")),
        )

    @staticmethod
    def _map_air_stations(air_data: (ObjectMap) | None) -> list[str]:
        """Nearby station names, already present in the current AQI response."""
        if not is_object(air_data):
            return []
        names: list[str] = []
        for station in as_objects(air_data.get("stations")):
            if station:
                name = str(station.get("name") or "").strip()
                if name and name not in names:
                    names.append(name)
        return names[:5]

    def _map_indices(self, indices_data: (ObjectMap) | None) -> list[LifeIndex]:
        if not indices_data:
            return []
        indices: list[LifeIndex] = []
        for i in as_objects(indices_data.get("daily")):
            try:
                indices.append(
                    LifeIndex(
                        type=text_value(i["type"]),
                        name=text_value(i["name"]),
                        category=text_value(i["category"]),
                        text=text_value(i.get("text")),
                        date=self._parse_datetime(i.get("date")),
                        value=str(i.get("level")) if i.get("level") not in (None, "") else None,
                        source="qweather",
                    )
                )
            except (KeyError, TypeError, ValueError) as e:
                logger.warning(f"Skipping malformed QWeather index record: {e}")
        return indices

    # ------------------------------------------------------------------ #
    # Tides (GeoAPI POI type=TSTA, then /v7/ocean/tide)
    # ------------------------------------------------------------------ #

    async def get_tide_stations(self, lon: float, lat: float, limit: int = 5) -> list[TideStation]:
        """Nearest tide stations. /v7/ocean/tide needs a station id, not a city."""
        coord = self._coord_location(lon, lat)
        data = await self._cached_request(
            f"qw:poi:tsta:{coord}",
            "/geo/v2/poi/lookup",
            {"location": coord, "type": "TSTA", "number": 10},
            ttl=self._GEO_CACHE_TTL,
            unavailable_ttl=86400,
            allow_data_unavailable=True,
        )
        if not data or self._is_unavailable_marker(data):
            return []

        # Verified against the live API: POI lookup returns "poi" (city lookup
        # is the one that uses "location").
        records = data.get("poi")
        stations: list[TideStation] = []
        for raw in as_objects(records):
            if not raw.get("id"):
                continue
            station_lon = self._optional_float(raw.get("lon"))
            station_lat = self._optional_float(raw.get("lat"))
            distance = (
                self._distance_km(lon, lat, station_lon, station_lat)
                if station_lon is not None and station_lat is not None
                else None
            )
            stations.append(
                TideStation(
                    id=str(raw["id"]),
                    name=str(raw.get("name") or raw["id"]),
                    lon=station_lon,
                    lat=station_lat,
                    distance_km=distance,
                )
            )
        stations.sort(key=lambda s: s.distance_km if s.distance_km is not None else 1e9)
        return stations[:limit]

    async def get_tide(self, station: TideStation, target_date: date | None = None) -> (TideForecast) | None:
        """Tide table for one station and date (up to 10 days ahead)."""
        target_date = target_date or datetime.now(self._zone_or_none(settings.timezone)).date()
        stamp = target_date.strftime("%Y%m%d")
        data = await self._cached_request(
            f"qw:tide:{station.id}:{stamp}",
            "/v7/ocean/tide",
            {"location": station.id, "date": stamp},
            ttl=43200,
            unavailable_ttl=21600,
            allow_data_unavailable=True,
        )
        if not data or self._is_unavailable_marker(data):
            return None

        extremes: list[TideExtreme] = []
        for raw in as_objects(data.get("tideTable")):
            moment = self._parse_datetime(raw.get("fxTime"))
            height = self._optional_float(raw.get("height"))
            if moment is None or height is None:
                continue
            extremes.append(
                TideExtreme(
                    time=moment,
                    height=height,
                    is_high=str(raw.get("type") or "").upper().startswith("H"),
                )
            )

        hourly: list[tuple[datetime, float]] = []
        for raw in as_objects(data.get("tideHourly")):
            moment = self._parse_datetime(raw.get("fxTime"))
            height = self._optional_float(raw.get("height"))
            if moment is not None and height is not None:
                hourly.append((moment, height))

        if not extremes and not hourly:
            return None
        return TideForecast(
            station=station,
            date=datetime.combine(target_date, datetime.min.time()),
            extremes=extremes,
            hourly=hourly,
        )

    # ------------------------------------------------------------------ #
    # Tropical cyclones (basin NP only, per QWeather)
    # ------------------------------------------------------------------ #

    @classmethod
    def _map_wind_radius(cls, raw: object) -> (TyphoonWindRadius) | None:
        raw = as_object(raw)
        if not raw:
            return None
        radius = TyphoonWindRadius(
            ne=cls._optional_float(raw.get("neRadius")),
            se=cls._optional_float(raw.get("seRadius")),
            sw=cls._optional_float(raw.get("swRadius")),
            nw=cls._optional_float(raw.get("nwRadius")),
        )
        if all(value is None for value in (radius.ne, radius.se, radius.sw, radius.nw)):
            return None
        return radius

    @classmethod
    def _map_storm_point(cls, raw: object) -> (TyphoonPoint) | None:
        raw = as_object(raw)
        if not raw:
            return None
        lat = cls._optional_float(raw.get("lat"))
        lon = cls._optional_float(raw.get("lon"))
        if lat is None or lon is None:
            return None
        # Observed points use "time"/"pubTime"; forecast points use "fxTime".
        stamp = raw.get("fxTime") or raw.get("time") or raw.get("pubTime")
        return TyphoonPoint(
            time=cls._parse_datetime(stamp),
            lat=lat,
            lon=lon,
            type=cls._as_text(raw.get("type")),
            pressure=cls._optional_float(raw.get("pressure")),
            wind_speed=cls._optional_float(raw.get("windSpeed")),
            move_dir=optional_text(raw.get("moveDir")) or None,
            move_speed=cls._optional_float(raw.get("moveSpeed")),
            radius30=cls._map_wind_radius(raw.get("windRadius30")),
            radius50=cls._map_wind_radius(raw.get("windRadius50")),
            radius64=cls._map_wind_radius(raw.get("windRadius64")),
        )

    async def get_storm_list(self, basin: str = "NP", year: (str) | None = None) -> list[StormMeta]:
        """Storms for a basin. QWeather currently only supports NP (西北太平洋)."""
        year = year or str(datetime.now().year)
        data = await self._cached_request(
            f"qw:storm-list:{basin}:{year}",
            "/v7/tropical/storm-list",
            {"basin": basin, "year": year},
            ttl=3600,
            unavailable_ttl=3600,
            allow_data_unavailable=True,
        )
        if not data or self._is_unavailable_marker(data):
            return []
        storms: list[StormMeta] = []
        for raw in as_objects(data.get("storm")):
            if not raw.get("id"):
                continue
            storms.append({
                "id": str(raw["id"]),
                "name": str(raw.get("name") or ""),
                "basin": str(raw.get("basin") or basin),
                "year": str(raw.get("year") or year),
                "is_active": str(raw.get("isActive") or "0") == "1",
            })
        return storms

    async def get_storm_detail(self, storm_meta: StormMeta) -> (TropicalStorm) | None:
        """Current position + history + forecast track for one storm."""
        storm_id = storm_meta["id"]
        track_data, forecast_data = await asyncio.gather(
            self._cached_request(
                f"qw:storm-track:{storm_id}",
                "/v7/tropical/storm-track",
                {"stormid": storm_id},
                ttl=1800,
                unavailable_ttl=3600,
                allow_data_unavailable=True,
            ),
            self._cached_request(
                f"qw:storm-forecast:{storm_id}",
                "/v7/tropical/storm-forecast",
                {"stormid": storm_id},
                ttl=1800,
                unavailable_ttl=3600,
                allow_data_unavailable=True,
            ),
            return_exceptions=True,
        )

        def usable(value: object) -> ObjectMap | None:
            return as_object(value) if as_object(value) and not self._is_unavailable_marker(value) else None

        track_data = usable(track_data)
        forecast_data = usable(forecast_data)
        if track_data is None and forecast_data is None:
            return None

        now_point = self._map_storm_point((track_data or {}).get("now"))
        track = [
            point
            for point in (self._map_storm_point(raw) for raw in as_objects((track_data or {}).get("track")))
            if point is not None
        ]
        forecast = [
            point
            for point in (
                self._map_storm_point(raw) for raw in as_objects((forecast_data or {}).get("forecast"))
            )
            if point is not None
        ]
        if now_point is None and track:
            now_point = track[-1]
        if now_point is None and forecast:
            now_point = forecast[0]
        if now_point is None:
            return None

        # storm-track carries its own isActive; trust it over the list snapshot.
        is_active = storm_meta.get("is_active", True)
        if track_data and track_data.get("isActive") is not None:
            is_active = str(track_data.get("isActive")) == "1"

        return TropicalStorm(
            id=storm_id,
            # The forecast endpoint does not return a name, so it comes from the list.
            name=storm_meta.get("name", ""),
            basin=storm_meta.get("basin", ""),
            year=storm_meta.get("year", ""),
            is_active=is_active,
            now=now_point,
            track=track,
            forecast=forecast,
        )

    async def get_active_storms(self, basin: str = "NP") -> list[TropicalStorm]:
        """Every currently active storm in the basin, with tracks resolved."""
        now_local = datetime.now(self._zone_or_none(settings.timezone))
        years = [str(now_local.year)]
        # A late-December storm can remain active into early January under the prior year.
        if now_local.month == 1 and now_local.day <= 10:
            years.append(str(now_local.year - 1))
        seen_ids: set[str] = set()
        metas: list[StormMeta] = []
        for year in years:
            for meta in await self.get_storm_list(basin, year):
                if meta["is_active"] and meta["id"] not in seen_ids:
                    seen_ids.add(meta["id"])
                    metas.append(meta)
        if not metas:
            return []
        details = await asyncio.gather(
            *(self.get_storm_detail(meta) for meta in metas), return_exceptions=True
        )
        storms: list[TropicalStorm] = []
        for meta, detail in zip(metas, details):
            if isinstance(detail, BaseException):
                logger.error(f"Storm detail failed for {meta['id']}: {type(detail).__name__}")
                continue
            if detail is not None and detail.is_active:
                storms.append(detail)
        return storms

    @override
    async def get_weather(
        self,
        location: str,
        *,
        profile: WeatherProfile = "full",
        refresh_qweather: bool = False,
        loc_info: (GeoLocation) | None = None,
        resolved: ResolvedLocation | None = None,
    ) -> (WeatherData) | None:
        profile_components = {
            "full": {
                "minutely", "air", "air_hourly", "air_daily", "warning",
                "daily", "hourly", "indices", "history",
            },
            # Compact profile for the standalone PNG card: realtime data is
            # always fetched, while only the visible daily/AQI/warning fields
            # are added. This avoids paying for hourly, indices and history
            # data that the raster card cannot display.
            "card": {"air", "warning", "daily", "history"},
            # Lean profile for scheduled official-warning + derived-event checks:
            # drops minutely, hourly/daily air panels, indices, and history (-5 calls).
            "alert": {"air", "warning", "daily", "hourly"},
            "hourly": {"air", "air_hourly", "warning", "hourly"},
            "daily": {"air_daily", "warning", "daily"},
            "rain": {"minutely", "air", "warning", "hourly"},
            "indices": {"air", "warning", "indices"},
        }
        if profile not in profile_components:
            raise ValueError(f"Unsupported QWeather profile: {profile}")

        resolved_location = loc_info or await self.get_geo_location(location)
        if not resolved_location:
            logger.warning(f"Could not resolve location: {location}")
            return None

        loc_id = resolved_location["id"]
        resolved = resolved or resolve_effective_location(
            location, resolved_location, grid_distance_km=settings.grid_weather_distance_km,
            default_timezone=settings.timezone,
        )
        coords = resolved.coords
        lon, lat = coords.split(",")
        loc_name = resolved.name
        grid_location = coords if resolved.grid else None
        coord_location = coords
        cache_coord = self._cache_coord_key(coords)

        seconds_until_midnight = self._seconds_until_local_midnight(resolved_location.get("tz"))
        components = profile_components[profile]
        use_v1 = settings.qweather_api_version == "v1"
        v1_daily_days = max(1, min(30, int(settings.qweather_daily_days.rstrip("d"))))
        v1_hourly_hours = max(1, min(240, int(settings.qweather_hourly_hours.rstrip("h"))))
        v7_hourly_hours = "168h" if settings.qweather_hourly_hours == "240h" else settings.qweather_hourly_hours

        requests: dict[str, Coroutine[object, object, ObjectMap | None]] = {}
        if use_v1:
            requests["now"] = self._cached_request(
                f"qw:v1:current:{cache_coord}",
                f"/weather/v1/current/{lat}/{lon}",
                {"lang": "zh", "localTime": "true"},
                ttl=600,
                force_refresh=refresh_qweather,
            )
        elif grid_location:
            requests["now"] = self._cached_request(
                f"qw:grid-now:{cache_coord}",
                "/v7/grid-weather/now",
                {"location": grid_location},
                ttl=600,
                force_refresh=refresh_qweather,
            )
        else:
            requests["now"] = self._cached_request(
                f"qw:now:{loc_id}",
                "/v7/weather/now",
                {"location": loc_id},
                ttl=600,
                force_refresh=refresh_qweather,
            )
        if "minutely" in components and settings.qweather_enable_minutely:
            requests["minutely"] = self._cached_request(
                f"qw:minutely:{cache_coord}",
                "/v7/minutely/5m",
                {"location": coord_location},
                ttl=300,
                unavailable_ttl=3600,
                allow_data_unavailable=True,
                force_refresh=refresh_qweather,
            )
        if "air" in components:
            requests["air"] = self._cached_request(
                f"qw:air:v1:{cache_coord}",
                f"/airquality/v1/current/{lat}/{lon}",
                None,
                ttl=3600,
                unavailable_ttl=21600,
                allow_data_unavailable=True,
                force_refresh=refresh_qweather,
            )
        if "air_hourly" in components:
            requests["air_hourly"] = self._cached_request(
                f"qw:air-hourly:v1:{cache_coord}",
                f"/airquality/v1/hourly/{lat}/{lon}",
                None,
                ttl=3600,
                unavailable_ttl=21600,
                allow_data_unavailable=True,
                force_refresh=refresh_qweather,
            )
        if "air_daily" in components:
            requests["air_daily"] = self._cached_request(
                f"qw:air-daily:v1:{cache_coord}",
                f"/airquality/v1/daily/{lat}/{lon}",
                None,
                ttl=43200,
                unavailable_ttl=21600,
                allow_data_unavailable=True,
                force_refresh=refresh_qweather,
            )
        if "warning" in components:
            requests["warning"] = self._cached_request(
                f"qw:warning:v1:{cache_coord}",
                f"/weatheralert/v1/current/{lat}/{lon}",
                {"localTime": "true"},
                # Warnings are the only life-safety data here; keep them fresh
                # enough that a red alert is not delayed by half an hour.
                ttl=300,
                unavailable_ttl=300,
                allow_data_unavailable=True,
                force_refresh=refresh_qweather,
            )
        if "daily" in components:
            if use_v1:
                requests["daily"] = self._cached_request(
                    f"qw:v1:daily:{v1_daily_days}:{cache_coord}",
                    f"/weather/v1/daily/{lat}/{lon}",
                    {"days": v1_daily_days, "lang": "zh", "localTime": "true"},
                    ttl=21600,
                    force_refresh=refresh_qweather,
                )
            elif grid_location:
                grid_days = GRID_FALLBACK_DAYS.get(settings.qweather_daily_days, "7d")
                requests["daily"] = self._cached_request(
                    f"qw:grid-daily:{grid_days}:{cache_coord}",
                    f"/v7/grid-weather/{grid_days}",
                    {"location": grid_location},
                    ttl=21600,
                    force_refresh=refresh_qweather,
                )
            else:
                requests["daily"] = self._cached_request(
                    f"qw:daily:{settings.qweather_daily_days}:{loc_id}",
                    f"/v7/weather/{settings.qweather_daily_days}",
                    {"location": loc_id},
                    ttl=21600,
                    force_refresh=refresh_qweather,
                )
        if "hourly" in components:
            if use_v1:
                requests["hourly"] = self._cached_request(
                    f"qw:v1:hourly:{v1_hourly_hours}:{cache_coord}",
                    f"/weather/v1/hourly/{lat}/{lon}",
                    {"hours": v1_hourly_hours, "lang": "zh", "localTime": "true"},
                    ttl=3600,
                    force_refresh=refresh_qweather,
                )
            elif grid_location:
                grid_hours = GRID_FALLBACK_HOURS.get(settings.qweather_hourly_hours, "72h")
                # 1h TTL: QWeather refreshes hourly forecasts every hour, and a
                # 6h-stale forecast made rain alerts judge hours already past.
                requests["hourly"] = self._cached_request(
                    f"qw:grid-hourly:{grid_hours}:{cache_coord}",
                    f"/v7/grid-weather/{grid_hours}",
                    {"location": grid_location},
                    ttl=3600,
                    force_refresh=refresh_qweather,
                )
            else:
                requests["hourly"] = self._cached_request(
                    f"qw:hourly:{v7_hourly_hours}:{loc_id}",
                    f"/v7/weather/{v7_hourly_hours}",
                    {"location": loc_id},
                    ttl=3600,
                    force_refresh=refresh_qweather,
                )
        if "indices" in components:
            # Indices are city-scoped only, so they always use the resolved city.
            requests["indices"] = self._cached_request(
                f"qw:indices:{settings.qweather_indices_days}:{settings.qweather_indices_types}:{loc_id}",
                f"/v7/indices/{settings.qweather_indices_days}",
                {"location": loc_id, "type": settings.qweather_indices_types},
                ttl=seconds_until_midnight,
                force_refresh=refresh_qweather,
            )
        if "history" in components:
            # Yesterday's summary powers "warmer/cooler than yesterday" in the
            # AI report. LocationID only, and today is not available.
            history_date = (
                datetime.now(self._zone_or_none(resolved_location.get("tz"))) - timedelta(days=1)
            ).strftime("%Y%m%d")
            requests["history"] = self._cached_request(
                f"qw:history:{loc_id}:{history_date}",
                "/v7/historical/weather",
                {"location": loc_id, "date": history_date},
                ttl=86400,
                unavailable_ttl=21600,
                allow_data_unavailable=True,
                force_refresh=False,
            )

        # Optional enrichments must not hold the whole reply hostage: with the
        # plain gather, one hung endpoint dragged EVERY /tq to the full HTTP
        # timeout. Core components keep it; extras get a 4s budget. The cache
        # loader runs as its own task, so a timed-out wait does not cancel the
        # upstream request — the result still lands in cache for next time.
        optional_components = {"history", "air_daily", "air_hourly", "indices"}
        keys = list(requests)
        awaitables = [
            asyncio.wait_for(request, timeout=self.OPTIONAL_COMPONENT_TIMEOUT)
            if key in optional_components
            else request
            for key, request in requests.items()
        ]
        values = await asyncio.gather(*awaitables, return_exceptions=True)
        payloads: dict[str, (ObjectMap) | None] = {}
        for key, value in zip(keys, values):
            if isinstance(value, asyncio.TimeoutError):
                logger.warning(f"QWeather optional component slow, degrading: {key}")
                payloads[key] = None
            elif isinstance(value, BaseException):
                logger.error(f"QWeather component failed: component={key} type={type(value).__name__}")
                payloads[key] = None
            else:
                payloads[key] = value

        now_data = payloads.get("now")
        is_v1_now = bool(now_data and "temperature" in now_data)
        if not now_data or (not is_v1_now and not isinstance(now_data.get("now"), dict)):
            return None

        minutely_data = payloads.get("minutely")
        air_data = payloads.get("air")
        hourly_air_data = payloads.get("air_hourly")
        daily_air_data = payloads.get("air_daily")
        warning_data = payloads.get("warning")
        daily_data = payloads.get("daily")
        hourly_data = payloads.get("hourly")
        indices_data = payloads.get("indices")
        history_data = payloads.get("history")

        daily_list = self._map_daily(daily_data)
        astro_windows = self._build_astro_windows(daily_list)
        hourly_list = self._map_hourly(hourly_data, now_data, astro_windows)
        minutely_list = self._map_minutely(minutely_data)
        alerts_list = self._map_alerts(warning_data)
        aqi_obj = self._map_air_quality(air_data)
        indices_list = self._map_indices(indices_data)
        yesterday = self._map_history(history_data)
        air_stations = self._map_air_stations(air_data)

        hourly_air = self._map_hourly_air_quality(hourly_air_data)
        for hour in hourly_list:
            if hour.time.tzinfo is not None and hour.time.utcoffset() is not None:
                air_key = ("utc", int(hour.time.timestamp() // 3600))
            else:
                air_key = ("local", hour.time.year, hour.time.month, hour.time.day, hour.time.hour)
            forecast_air = hourly_air.get(air_key)
            if forecast_air is not None:
                hour.aqi = forecast_air.aqi
                hour.aqi_code = forecast_air.aqi_code
                hour.aqi_display = forecast_air.display_value
                hour.pm2p5 = forecast_air.pm2p5
                if forecast_air.aqi is not None:
                    hour.field_sources["aqi"] = "qweather"
                if forecast_air.pm2p5 is not None:
                    hour.field_sources["pm2p5"] = "qweather"

        daily_air = self._map_daily_air_quality(daily_air_data, tz_name=resolved.timezone)
        for day in daily_list:
            forecast_air = daily_air.get(day.date.date())
            if forecast_air is not None:
                day.aqi = forecast_air.aqi
                day.aqi_code = forecast_air.aqi_code
                day.aqi_display = forecast_air.display_value
                day.pm2p5 = forecast_air.pm2p5
                if forecast_air.aqi is not None:
                    day.field_sources["aqi"] = "qweather"
                if forecast_air.pm2p5 is not None:
                    day.field_sources["pm2p5"] = "qweather"

        now_wind_gust: float | None = None
        now_wind_deg: float | None = None
        now_dew: float | None = None
        now_uv_index: float | None = None
        now_precip_type: str | None = None
        if is_v1_now:
            now_temp = self._v1_temp(now_data.get("temperature"))
            if now_temp is None:
                logger.warning(f"QWeather v1 current response missing temperature for {loc_id}")
                return None
            cond = as_object(now_data.get("condition"))
            now_text = text_value(cond.get("text"))
            update_time = (
                self._parse_datetime(now_data.get("validTime"))
                or datetime.now(self._zone_or_none(resolved.timezone) or self._zone_or_none(settings.timezone))
            )
            now_icon = self.normalize_v1_icon_code(
                text_value(cond.get("code")),
                is_night=self.is_night_moment(update_time, astro_windows),
            )
            now_feels_like = self._v1_temp(now_data.get("feelsLike"))
            now_wind_dir, now_wind_scale, now_wind_speed, now_wind_deg = self._v1_wind(now_data.get("wind"))
            now_wind_gust = self._v1_speed_kmh(now_data.get("windGust"))
            now_humidity = self._v1_ratio_int_pct(now_data.get("humidity"))
            precip_obj = as_object(now_data.get("precipitation"))
            raw_precip, _ = self._v1_metric(precip_obj.get("amount"))
            now_precip = round(raw_precip, 2) if raw_precip is not None else None
            now_precip_type = self._v1_precip_type(precip_obj.get("type"))
            now_pressure = self._v1_pressure_hpa(now_data.get("pressure"))
            now_vis = self._v1_distance_km(now_data.get("visibility"))
            now_cloud = self._v1_ratio_int_pct(now_data.get("cloudCover"))
            now_dew = self._v1_temp(now_data.get("dewPoint"))
            now_uv_index = self._optional_float(now_data.get("uvIndex"))
        else:
            now_weather = as_object(now_data["now"])
            now_temp = self._optional_float(now_weather.get("temp"))
            if now_temp is None:
                logger.warning(f"QWeather current response missing temperature for {loc_id}")
                return None
            now_text = text_value(now_weather.get("text"))
            now_icon = text_value(now_weather.get("icon"))
            now_feels_like = self._optional_float(now_weather.get("feelsLike"))
            now_wind_dir = text_value(now_weather.get("windDir"))
            now_wind_scale = text_value(now_weather.get("windScale"))
            now_wind_speed = self._optional_float(now_weather.get("windSpeed"))
            now_humidity = self._optional_int(now_weather.get("humidity"))
            now_precip = self._optional_float(now_weather.get("precip"))
            now_pressure = self._optional_float(now_weather.get("pressure"))
            now_vis = self._optional_float(now_weather.get("vis"))
            now_cloud = self._optional_int(now_weather.get("cloud"))
            now_dew = self._optional_float(now_weather.get("dew"))
            update_time = (
                self._parse_datetime(now_data.get("updateTime"))
                or self._parse_datetime(now_weather.get("obsTime"))
                or datetime.now(self._zone_or_none(resolved.timezone) or self._zone_or_none(settings.timezone))
            )

        minutely_summary = minutely_data.get("summary") if minutely_data else ""
        summary = f"当前 {now_text}，温度 {now_temp:g}°C。"
        if minutely_summary:
            summary = f"{summary}\n{minutely_summary}"

        is_raining = (now_precip or 0) > 0 or any(item.precip > 0 for item in minutely_list[:6])

        attributions: list[str] = []
        for payload in payloads.values():
            if not is_object(payload):
                continue
            for attribution in as_list(as_object(payload.get("metadata")).get("attributions")):
                if is_object(attribution):
                    record = as_object(attribution)
                    name = str(record.get("name") or "").strip()
                    url = str(record.get("url") or "").strip()
                    text = " ".join(part for part in (name, url) if part)
                else:
                    text = str(attribution).strip()
                if text and text not in attributions:
                    attributions.append(text)

        field_sources: dict[str, Literal["qweather", "caiyun"]] = {
            "now_temp": "qweather",
            "now_text": "qweather",
        }
        if now_wind_gust is not None:
            field_sources["now_wind_gust"] = "qweather"
        if now_uv_index is not None:
            field_sources["now_uv_index"] = "qweather"

        return WeatherData(
            source="qweather",
            timezone=resolved.timezone,
            update_time=update_time,
            location_name=loc_name,
            coords=coords,
            now_temp=now_temp,
            now_feels_like=now_feels_like,
            now_text=now_text,
            now_icon=now_icon,
            now_wind_dir=now_wind_dir,
            now_wind_scale=now_wind_scale,
            now_wind_speed=now_wind_speed,
            now_wind_gust=now_wind_gust,
            now_wind_direction_degrees=now_wind_deg,
            now_humidity=now_humidity,
            now_precip=now_precip,
            now_precip_kind="amount" if now_precip is not None else None,
            now_precip_source="qweather" if now_precip is not None else None,
            now_precip_type=now_precip_type,
            now_pressure=now_pressure,
            now_vis=now_vis,
            now_cloud=now_cloud,
            now_dew=now_dew,
            now_uv_index=now_uv_index,
            summary=summary,
            provider_summaries={"qweather": summary},
            field_sources=field_sources,
            daily=daily_list,
            hourly=hourly_list,
            minutely=minutely_list,
            air_quality=aqi_obj,
            alerts=alerts_list,
            observed_warning_feeds={"qweather"} if warning_data and (
                isinstance(warning_data.get("alerts"), list)
                or as_object(warning_data.get("metadata")).get("zeroResult") is True
            ) else set(),
            indices=indices_list,
            is_raining=is_raining,
            attributions=attributions,
            yesterday=yesterday,
            air_stations=air_stations,
        )
