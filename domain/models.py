from datetime import date, datetime, timedelta
from typing import Literal
from pydantic import BaseModel, Field, field_validator, model_validator

# --- Enums & Literals ---
WeatherSource = Literal["qweather", "caiyun", "fusion"]
WeatherProvider = Literal["qweather", "caiyun"]
FeelsLikeSource = WeatherProvider
PrecipitationKind = Literal["amount", "intensity"]


_WARNING_LEVEL_LABELS = {
    "white": "白色",
    "blue": "蓝色",
    "yellow": "黄色",
    "orange": "橙色",
    "red": "红色",
    "extreme": "极端",
    "severe": "严重",
    "moderate": "中等",
    "minor": "轻微",
}
_UNCLASSIFIED_WARNING_LEVELS = {
    "",
    "default",
    "gray",
    "grey",
    "none",
    "unknown",
    "未知",
    "未分级",
}


def normalize_warning_level(value: object) -> str:
    """Convert provider alert enums to a stable Chinese display label."""
    if value is None:
        return ""
    text = str(value).strip()
    key = text.casefold()
    if key in _UNCLASSIFIED_WARNING_LEVELS:
        return ""
    return _WARNING_LEVEL_LABELS.get(key, text)

# --- Core Models ---

class MinutelyPrecipitation(BaseModel):
    """Minute-level precipitation data"""
    time: datetime
    precip: float = Field(..., description="Precipitation in mm")
    probability: (float) | None = Field(default=None, description="Probability of precipitation (0-1)")
    precip_type: (str) | None = Field(default=None, description="Precipitation type, e.g. rain or snow")
    precip_kind: PrecipitationKind = "amount"
    interval_minutes: (int) | None = 5
    source: WeatherProvider = "qweather"

class HourlyForecast(BaseModel):
    """Hourly weather forecast"""
    time: datetime
    temp: float
    feels_like: (float) | None = Field(default=None, description="Feels-like temperature in Celsius")
    feels_like_estimated: bool = Field(
        default=False,
        description="Legacy safety marker; estimated values must not be displayed",
    )
    feels_like_source: (FeelsLikeSource) | None = None
    text: str
    icon: str
    pop: (float) | None = Field(default=None, description="Probability of Precipitation (%)")
    precip: (float) | None = None
    precip_kind: (PrecipitationKind) | None = None
    precip_source: (WeatherProvider) | None = None
    precip_type: (str) | None = None
    wind_dir: str = ""
    wind_scale: str = ""
    wind_speed: (float) | None = Field(default=None, description="Wind speed in km/h")
    wind_gust: (float) | None = Field(default=None, description="Wind gust speed in km/h")
    wind_direction_degrees: (float) | None = None
    humidity: (int) | None = None
    pressure: (float) | None = None
    cloud: (int) | None = None
    dew: (float) | None = None
    uv_index: (float) | None = None
    visibility: (float) | None = None
    radiation: (float) | None = Field(default=None, description="Downward shortwave radiation in W/m²")
    aqi: (float) | None = None
    aqi_code: str = ""
    aqi_display: str = ""
    pm2p5: (float) | None = None
    field_sources: dict[str, WeatherProvider] = Field(default_factory=dict)

    @model_validator(mode="after")
    def discard_estimated_feels_like(self):
        """Never retain locally estimated feels-like values, including old cache data."""
        if self.feels_like_estimated:
            self.feels_like = None
            self.feels_like_estimated = False
            self.feels_like_source = None
        return self

class DailyForecast(BaseModel):
    """Daily weather forecast"""
    date: datetime
    temp_min: float
    temp_max: float
    text_day: str
    icon_day: str
    text_night: str
    icon_night: str
    temp_avg: (float) | None = None
    temp_avg_scope: (Literal["remaining_day", "full_day"]) | None = None
    precip: (float) | None = None
    precip_kind: (PrecipitationKind) | None = None
    precip_source: (WeatherProvider) | None = None
    precip_probability: (float) | None = None
    precip_day: (float) | None = None
    precip_day_kind: (PrecipitationKind) | None = None
    precip_day_window: (str) | None = None
    precip_day_probability: (float) | None = None
    precip_night: (float) | None = None
    precip_night_kind: (PrecipitationKind) | None = None
    precip_night_window: (str) | None = None
    precip_night_probability: (float) | None = None
    humidity: (int) | None = None
    vis: (float) | None = None # Visibility
    uv_index: (str) | None = None
    pressure: (float) | None = None
    cloud: (int) | None = None
    radiation: (float) | None = None
    sunrise: (str) | None = None
    sunset: (str) | None = None
    moon_phase: (str) | None = None
    moon_rise: (str) | None = None
    moon_set: (str) | None = None
    wind_dir_day: (str) | None = None
    wind_scale_day: (str) | None = None
    wind_speed_day: (float) | None = None
    wind_gust_day: (float) | None = None
    wind_direction_day_degrees: (float) | None = None
    wind_dir_night: (str) | None = None
    wind_scale_night: (str) | None = None
    wind_speed_night: (float) | None = None
    wind_gust_night: (float) | None = None
    wind_direction_night_degrees: (float) | None = None
    aqi: (float) | None = None
    aqi_code: str = ""
    aqi_display: str = ""
    pm2p5: (float) | None = None
    field_sources: dict[str, WeatherProvider] = Field(default_factory=dict)

    @model_validator(mode="after")
    def restore_legacy_period_units(self):
        # Old fused cache entries recorded the period source but reused the
        # QWeather daily amount unit. Recover only known Caiyun provenance.
        for period in ("day", "night"):
            field = f"precip_{period}"
            if self.field_sources.get(field) == "caiyun" or self.precip_source == "caiyun":
                if getattr(self, f"{field}_kind") is None:
                    setattr(self, f"{field}_kind", "intensity")
                if getattr(self, f"{field}_window") is None:
                    setattr(self, f"{field}_window", "08–20时" if period == "day" else "20–次日08时")
        return self

class AirQuality(BaseModel):
    aqi: (float) | None = None
    aqi_code: str = ""
    aqi_name: str = ""
    aqi_display: str = ""
    pollutant_units: dict[str, str] = Field(default_factory=dict)
    pollutant_sub_indexes: dict[str, str] = Field(default_factory=dict)
    health_effect: str = ""
    sensitive_advice: str = ""
    category: str  # e.g., "Good", "Moderate"
    primary: str = ""
    pm2p5: (float) | None = None
    pm10: (float) | None = None
    o3: (float) | None = None
    so2: (float) | None = None
    no2: (float) | None = None
    co: (float) | None = None
    description: str = ""
    source: WeatherProvider = "qweather"
    field_sources: dict[str, WeatherProvider] = Field(default_factory=dict)

    @property
    def display_value(self) -> str:
        if self.aqi_display:
            return self.aqi_display
        return f"{self.aqi:g}" if self.aqi is not None else ""

class WarningAlert(BaseModel):
    """Weather Warning Alert"""
    title: str
    type: str  # e.g., "Rainstorm"
    level: str  # e.g., "Red", "Orange"
    text: str
    pub_time: datetime | None = None
    source: str = "Unknown"
    status: (str) | None = None
    alert_id: (str) | None = None
    expire_time: (datetime) | None = None

    @field_validator("level", mode="before")
    @classmethod
    def normalize_level(cls, value: object) -> str:
        return normalize_warning_level(value)

class LifeIndex(BaseModel):
    """Life Suggestion Index"""
    type: str  # e.g., "1" (Sport)
    name: str  # e.g., "运动指数"
    category: str # e.g., "适宜"
    text: str = ""
    date: (datetime) | None = None
    value: (str) | None = None
    source: WeatherProvider = "qweather"


# --- Unified Weather Data ---

class HistoricalDaySummary(BaseModel):
    """Yesterday's observed summary, used for "warmer than yesterday" context.

    QWeather's Time Machine covers the last 10 days excluding today and is
    LocationID-only, so this is a small snapshot rather than a full forecast.
    """
    date: datetime
    temp_max: (float) | None = None
    temp_min: (float) | None = None
    humidity: (int) | None = None
    precip: (float) | None = None
    pressure: (float) | None = None
    source: WeatherProvider = "qweather"


class TideStation(BaseModel):
    """A tide station from GeoAPI POI lookup (type=TSTA)."""
    id: str
    name: str
    lat: (float) | None = None
    lon: (float) | None = None
    distance_km: (float) | None = None


class TideExtreme(BaseModel):
    """A high or low tide moment."""
    time: datetime
    height: float
    is_high: bool


class TideForecast(BaseModel):
    """One day of tide data for one station."""
    station: TideStation
    date: datetime
    extremes: list[TideExtreme] = Field(default_factory=list)
    hourly: list[tuple[datetime, float]] = Field(default_factory=list)
    source: WeatherProvider = "qweather"


class TyphoonWindRadius(BaseModel):
    """Wind-circle radius per quadrant, in km."""
    ne: (float) | None = None
    se: (float) | None = None
    sw: (float) | None = None
    nw: (float) | None = None

    def for_bearing(self, bearing: float) -> (float) | None:
        """Radius in the quadrant a location falls into, measured from north."""
        # Guard against Python float modulo edge (-1e-17 % 360.0 == 360.0).
        quadrant = int((bearing % 360.0) // 90.0) % 4
        return (self.ne, self.se, self.sw, self.nw)[quadrant]


class TyphoonPoint(BaseModel):
    """One observed or forecast position of a tropical cyclone."""
    time: (datetime) | None = None
    lat: float
    lon: float
    type: str = ""
    pressure: (float) | None = None
    wind_speed: (float) | None = None
    move_dir: (str) | None = None
    move_speed: (float) | None = None
    # 30/50/64 knots ≈ Beaufort 7 / 10 / 12 wind circles
    radius30: (TyphoonWindRadius) | None = None
    radius50: (TyphoonWindRadius) | None = None
    radius64: (TyphoonWindRadius) | None = None


class TropicalStorm(BaseModel):
    """A tropical cyclone with its history and forecast track."""
    id: str
    name: str = ""
    basin: str = ""
    year: str = ""
    is_active: bool = True
    now: (TyphoonPoint) | None = None
    track: list[TyphoonPoint] = Field(default_factory=list)
    forecast: list[TyphoonPoint] = Field(default_factory=list)

    @property
    def display_name(self) -> str:
        return f"{self.name}（{self.id}）" if self.name else self.id


class WeatherData(BaseModel):
    """
    Unified Weather Data Model.
    This is what the UI (Bot) will consume, regardless of the source.
    """
    source: WeatherSource = "qweather"
    update_time: datetime = Field(default_factory=datetime.now)

    # Location
    location_name: str
    coords: str # "lon,lat"

    # Realtime
    now_temp: float
    now_feels_like: (float) | None = None
    now_text: str
    now_icon: str
    now_wind_dir: str = ""
    now_wind_scale: str = ""
    now_wind_speed: (float) | None = None
    now_wind_gust: (float) | None = None
    now_wind_direction_degrees: (float) | None = None
    now_humidity: (int) | None = None
    now_precip: (float) | None = None
    now_precip_kind: (PrecipitationKind) | None = None
    now_precip_source: (WeatherProvider) | None = None
    now_precip_type: (str) | None = None
    now_pressure: (float) | None = None # hPa
    now_vis: (float) | None = None # km
    now_cloud: (int) | None = None
    now_dew: (float) | None = None
    now_uv_index: (float) | None = None
    now_radiation: (float) | None = None

    # Key Summary (The "Headline")
    summary: str = ""

    # Air Quality
    air_quality: (AirQuality) | None = None

    # Forecasts
    minutely: list[MinutelyPrecipitation] = Field(default_factory=list)
    hourly: list[HourlyForecast] = Field(default_factory=list)
    daily: list[DailyForecast] = Field(default_factory=list)

    # Alerts
    alerts: list[WarningAlert] = Field(default_factory=list)
    # Only authoritative snapshots may retire previously delivered warnings.
    observed_warning_feeds: set[WeatherProvider] = Field(default_factory=set, exclude=True)

    # Indices
    indices: list[LifeIndex] = Field(default_factory=list)

    # Observed summary for yesterday (Time Machine), for day-over-day context
    yesterday: (HistoricalDaySummary) | None = None
    # Nearby air-quality monitoring stations reported alongside current AQI
    air_stations: list[str] = Field(default_factory=list)

    field_sources: dict[str, WeatherProvider] = Field(default_factory=dict)
    provider_summaries: dict[WeatherProvider, str] = Field(default_factory=dict)
    timezone: (str) | None = None
    attributions: list[str] = Field(default_factory=list)


    # Context
    is_raining: bool = False

    @property
    def local_update_date(self) -> date:
        """Local calendar date carried by the provider update timestamp."""
        if self.update_time.tzinfo is not None:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            from core.config import settings
            try:
                return self.update_time.astimezone(ZoneInfo(self.timezone or settings.timezone)).date()
            except (ZoneInfoNotFoundError, ValueError):
                return self.update_time.astimezone(ZoneInfo(settings.timezone)).date()
        return self.update_time.date()

    @property
    def local_today(self) -> date:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        from core.config import settings
        try:
            zone = ZoneInfo(self.timezone or settings.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            zone = ZoneInfo(settings.timezone)
        return datetime.now(zone).date()

    def get_daily_forecasts(
        self,
        *,
        start_day: int = 0,
        limit: (int) | None = None,
    ) -> list[DailyForecast]:
        """Return non-stale daily forecasts relative to the provider update date."""
        target_date = self.local_update_date + timedelta(days=max(0, start_day))
        forecasts = sorted(
            (day for day in self.daily if day.date.date() >= target_date),
            key=lambda day: day.date,
        )
        if limit is None:
            return forecasts
        return forecasts[:max(0, limit)]

    def get_daily_range(self, *, start_day: int = 0, limit: int = 15) -> list[DailyForecast]:
        """An explicit query is a calendar range, never shifted to a later day."""
        first = self.local_update_date + timedelta(days=start_day)
        end = first + timedelta(days=max(0, limit))
        return sorted((day for day in self.daily if first <= day.date.date() < end), key=lambda day: day.date)

    def get_current_daily_forecast(self) -> (DailyForecast) | None:
        """Select today's forecast, or the first future forecast when today is absent."""
        forecasts = self.get_daily_forecasts(limit=1)
        return forecasts[0] if forecasts else None

    def get_upcoming_hours(self, hours: int = 6) -> list[HourlyForecast]:
        """Select forecast timestamps in [update_time, update_time + hours).

        Aware values compare by instant. Mixed naive/aware timestamps cannot
        be aligned safely and are excluded instead of guessed.
        """
        end = self.update_time + timedelta(hours=hours)
        aware = self.update_time.utcoffset() is not None
        return sorted(
            (h for h in self.hourly
             if (h.time.utcoffset() is not None) == aware
             and self.update_time <= h.time < end),
            key=lambda h: h.time,
        )

    def get_rain_plot_data(self):
        """Helper to get x, y lists for plotting"""
        if not self.minutely:
            return None, None
        return [m.time for m in self.minutely], [m.precip for m in self.minutely]

    def get_hourly_temp_plot_data(self) -> tuple[list[datetime], list[float], list[str]]:
        """返回逐小时温度数据 (times, temps, icons)"""
        if not self.hourly:
            return [], [], []
        times = [h.time for h in self.hourly]
        temps = [h.temp for h in self.hourly]
        icons = [h.icon for h in self.hourly]
        return times, temps, icons

    def get_hourly_feels_like_plot_data(self) -> tuple[list[datetime], list[float | None], list[bool]]:
        """返回逐小时体感温度和旧估算标记 (times, feels_like, estimated_flags)"""
        if not self.hourly:
            return [], [], []
        times = [h.time for h in self.hourly]
        feels_like = [h.feels_like for h in self.hourly]
        estimated_flags = [h.feels_like_estimated for h in self.hourly]
        return times, feels_like, estimated_flags

    def get_daily_temp_plot_data(self) -> tuple[list[datetime], list[float], list[float]]:
        """返回逐日最高/最低温度数据 (dates, max_temps, min_temps)"""
        forecasts = self.get_daily_forecasts()
        if not forecasts:
            return [], [], []
        dates = [d.date for d in forecasts]
        max_temps = [d.temp_max for d in forecasts]
        min_temps = [d.temp_min for d in forecasts]
        return dates, max_temps, min_temps

    def get_hourly_rain_plot_data(self) -> tuple[list[datetime], list[float], list[float]]:
        """返回逐小时降水概率和降水量 (times, pops, precips)"""
        if not self.hourly:
            return [], [], []
        times = [h.time for h in self.hourly]
        pops = [h.pop if h.pop is not None else float("nan") for h in self.hourly]
        precips = [h.precip if h.precip is not None else float("nan") for h in self.hourly]
        return times, pops, precips
