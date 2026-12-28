from typing import ClassVar, Literal
from urllib.parse import urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator, model_validator


DEFAULT_OPENAI_MODEL = "gpt-5.6-sol"

class Settings(BaseSettings):
    """
    Application Configuration using Pydantic Settings.
    Reads from environment variables and .env file.
    """
    model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False
    )

    # Bot
    bot_token: str = Field(..., description="Telegram Bot Token")
    super_admin_id: (int) | None = Field(default=None, description="Admin User ID for critical alerts")

    # Weather APIs
    # Either an API key or a full JWT credential set must be present; the
    # model validator below enforces that.
    qweather_api_key: (str) | None = Field(default=None, description="HeFeng Weather API Key")
    qweather_auth_mode: str = Field(
        default="auto",
        description="QWeather auth: 'auto' (JWT when configured, else API key), 'jwt', or 'api_key'",
    )
    qweather_jwt_private_key: (str) | None = Field(
        default=None, description="Ed25519 private key (PKCS8 PEM); \\n escapes are accepted"
    )
    qweather_jwt_private_key_file: (str) | None = Field(
        default=None, description="Path to the Ed25519 private key PEM file"
    )
    qweather_jwt_kid: (str) | None = Field(default=None, description="QWeather credential ID (JWT 'kid')")
    qweather_jwt_sub: (str) | None = Field(default=None, description="QWeather project ID (JWT 'sub')")
    qweather_jwt_ttl_seconds: int = Field(
        default=900, description="JWT lifetime in seconds; QWeather allows at most 86400"
    )

    @field_validator("qweather_auth_mode")
    @classmethod
    def validate_qweather_auth_mode(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"auto", "jwt", "api_key"}
        if value not in allowed:
            raise ValueError(f"qweather_auth_mode must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("qweather_jwt_ttl_seconds")
    @classmethod
    def validate_qweather_jwt_ttl(cls, value: int) -> int:
        if not 60 <= value <= 86400:
            raise ValueError("qweather_jwt_ttl_seconds must be between 60 and 86400")
        return value

    @model_validator(mode="after")
    def require_some_qweather_credential(self):
        has_jwt = bool(
            (self.qweather_jwt_private_key or self.qweather_jwt_private_key_file)
            and self.qweather_jwt_kid
            and self.qweather_jwt_sub
        )
        if self.qweather_auth_mode == "jwt" and not has_jwt:
            raise ValueError(
                "qweather_auth_mode=jwt requires qweather_jwt_private_key (or _file), "
                + "qweather_jwt_kid and qweather_jwt_sub"
            )
        if self.qweather_auth_mode == "api_key" and not self.qweather_api_key:
            raise ValueError("qweather_auth_mode=api_key requires qweather_api_key")
        if not self.qweather_api_key and not has_jwt:
            raise ValueError(
                "QWeather needs credentials: set QWEATHER_API_KEY, or the JWT trio "
                + "QWEATHER_JWT_PRIVATE_KEY/_FILE + QWEATHER_JWT_KID + QWEATHER_JWT_SUB"
            )
        return self
    qweather_api_host: str = Field(default="https://api.qweather.com", description="QWeather API root host")
    qweather_api_version: str = Field(
        default="v1",
        description="QWeather core weather API version: 'v1' (1km unified global API) or 'v7' (legacy, EOL 2027-06-01)",
    )
    qweather_daily_days: str = Field(default="15d", description="QWeather daily forecast range: 3d, 7d, 10d, 15d, 30d")
    qweather_hourly_hours: str = Field(default="72h", description="QWeather hourly forecast range: 24h, 72h, 168h, 240h (240h requires v1)")
    # All 16 Chinese life indices: the renderers already group every type and
    # QWeather is free, so requesting a subset only hid data from users.
    qweather_indices_types: str = Field(
        default="1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16",
        description="QWeather life index type ids (China supports 1-16)",
    )
    qweather_enable_minutely: bool = Field(default=True, description="Enable QWeather minutely precipitation")
    qweather_indices_days: str = Field(default="3d", description="QWeather life index range: 1d or 3d")
    # Also acts as the kill switch: a very large value keeps every request on
    # city weather, so a separate enable flag would be redundant.
    grid_weather_distance_km: float = Field(
        default=15.0,
        description="Switch to grid weather when the geocoded city is farther than this from the requested coordinates; set very large to always use city weather",
    )
    enable_tide: bool = Field(default=True, description="Enable /tide (GeoAPI POI type=TSTA + /v7/ocean/tide)")

    @field_validator("qweather_indices_days")
    @classmethod
    def validate_qweather_indices_days(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"1d", "3d"}:
            raise ValueError("qweather_indices_days must be 1d or 3d")
        return value

    @field_validator("grid_weather_distance_km")
    @classmethod
    def validate_grid_distance(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("grid_weather_distance_km must be greater than 0")
        return value
    caiyun_api_token: (str) | None = Field(default=None, description="Caiyun Weather API Token")
    caiyun_mode: Literal["fallback", "fusion"] = Field(
        default="fallback",
        description="Caiyun routing mode when ENABLE_CAIYUN_API=true: 'fallback' (QWeather-only, Caiyun only on QWeather failure) or 'fusion' (parallel merge)",
    )
    caiyun_cache_ttl_seconds: int = Field(default=3600, description="Caiyun successful response cache TTL")
    caiyun_failure_cooldown_seconds: int = Field(default=60, description="Caiyun temporary failure cooldown")
    caiyun_hourly_steps: int = Field(default=72, description="Caiyun hourly forecast steps")
    caiyun_daily_steps: int = Field(default=15, description="Caiyun daily forecast steps")
    caiyun_fusion_wait_seconds: float = Field(
        default=2.0,
        ge=0.1,
        le=10.0,
        description="Max extra wait for Caiyun once QWeather returns; slow Caiyun still fills its 1h cache in background",
    )


    # Infrastructure
    redis_url: str = Field(default="redis://localhost:6379/0", description="Redis Connection URL")

    # Internal HTTP API for a separate chat/agent bot.  It is disabled by
    # default and binds to loopback so enabling it does not accidentally
    # publish the weather provider or LLM credentials to the public internet.
    weather_api_enabled: bool = Field(default=False, description="Enable the token-protected internal weather API")
    weather_api_host: str = Field(default="127.0.0.1", description="Internal weather API bind address")
    weather_api_port: int = Field(default=8080, description="Internal weather API listen port")
    weather_api_token: (str) | None = Field(default=None, description="Bearer token for internal weather API callers")
    weather_api_timeout_seconds: float = Field(default=45.0, description="Maximum wall-clock time for one internal weather API request")
    weather_api_max_concurrency: int = Field(default=4, description="Maximum concurrent internal weather API requests")
    weather_api_max_connections: int = Field(default=32, ge=1, description="Maximum concurrent open TCP connections for the internal weather API")

    weather_mcp_enabled: bool = False
    weather_mcp_host: str = "127.0.0.1"
    weather_mcp_port: int = Field(default=8081, ge=1, le=65535)
    weather_mcp_public_origin: str = ""
    weather_mcp_tokens_file: str = ""
    weather_mcp_max_content_bytes: int = Field(default=8 * 1024 * 1024, gt=0)
    weather_mcp_max_connections: int = Field(default=32, ge=1, description="Maximum concurrent HTTP connections for the MCP listener")
    weather_mcp_allow_refresh: bool = Field(default=False, description="Allow MCP clients to bypass QWeather caches via refresh_qweather=true")

    @model_validator(mode="after")
    def validate_public_mcp(self):
        if self.weather_mcp_enabled:
            origin = urlsplit(self.weather_mcp_public_origin)
            if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                    or origin.password is not None or origin.path or origin.query or origin.fragment
                    or "*" in origin.netloc or any(c.isspace() for c in origin.netloc)):
                raise ValueError("WEATHER_MCP_PUBLIC_ORIGIN must be an HTTPS origin without a path")
            _ = origin.port  # Reject malformed or out-of-range ports during startup.
            if not self.weather_mcp_tokens_file.strip():
                raise ValueError("WEATHER_MCP_TOKENS_FILE is required when MCP is enabled")
        return self

    # Logging
    log_level: str = Field(default="INFO", description="Logging Level")

    # Feature Flags
    enable_caiyun_api: bool = Field(default=False, description="Enable Caiyun as an optional rain enhancement source")
    enable_caiyun_minutely: bool = Field(default=False, description="Deprecated alias for ENABLE_CAIYUN_API")
    enable_weather_plots: bool = True
    enable_rain_alerts: bool = Field(default=True, description="Enable scheduled rain alert checks")
    enable_daily_brief: bool = Field(default=True, description="Enable scheduled daily brief pushes")
    enable_rich_messages: bool = Field(
        default=True,
        description="Use Bot API 10.1/10.2 rich messages (tables, collapsible details); falls back to MarkdownV2/HTML automatically",
    )
    enable_ephemeral_messages: bool = Field(
        default=True,
        description="Use Bot API 10.2 ephemeral messages for personal replies in group chats",
    )
    enable_rich_report_streaming: bool = Field(
        default=True,
        description="Stream AI reports with sendRichMessageDraft in private chats (native animated preview)",
    )
    enable_guest_mode: bool = Field(
        default=True,
        description=(
            "Handle Telegram Guest Mode summons with answerGuestQuery; "
            + "the bot must also be enabled under BotFather MiniApp > Guest Mode"
        ),
    )
    auto_sync_bot_settings: bool = Field(
        default=False,
        description="Sync Bot API 10.5 settings via setMySettings on startup (inline placeholder/location/feedback, guest mode, topic sidebar)",
    )
    enable_private_topic_sidebar: bool = Field(
        default=False,
        description="Enable Bot API 10.5 private chat topic sidebar when AUTO_SYNC_BOT_SETTINGS=true",
    )
    enable_custom_weather_emoji: bool = Field(
        default=True,
        description=(
            "Render QWeather icon codes as Telegram custom emoji when a map "
            + "file is present; falls back to Unicode emoji. Lookup order: "
            + "WEATHER_CUSTOM_EMOJI_MAP_PATH, data/weather_custom_emoji.json, "
            + "resources/weather_custom_emoji.json (bundled). Bot owner needs "
            + "Premium for private/group/supergroup (Bot API 9.4)."
        ),
    )
    enable_button_custom_emoji: bool = Field(
        default=True,
        description="Attach Bot API 9.4+ icon_custom_emoji_id to weather keyboard buttons when custom weather emoji are enabled",
    )
    group_subscription_policy: Literal["all", "admin_or_creator", "admin_only"] = Field(
        default="admin_or_creator",
        description="Who may modify/remove shared group subscriptions: all, admin_or_creator, or admin_only",
    )
    weather_custom_emoji_map_path: str = Field(
        default="data/weather_custom_emoji.json",
        description=(
            "Preferred JSON map of QWeather icon code → custom_emoji_id "
            + "(relative paths are resolved from the project root). If missing, "
            + "falls back to resources/weather_custom_emoji.json shipped in the image."
        ),
    )

    # Scheduling
    timezone: str = Field(default="Asia/Shanghai", description="Timezone for scheduled pushes (daily brief)")
    rain_alert_cooldown_hours: float = Field(default=4.0, description="Minimum hours between rain alerts per chat+location")
    rain_alert_quiet_hours: str = Field(
        default="23:00-07:00",
        description="Quiet window (HH:MM-HH:MM in TIMEZONE) during which rain checks pause; empty disables",
    )
    max_subscriptions_per_chat: int = Field(default=3, description="Max subscribed cities per chat per subscription type")
    rain_check_interval_minutes: int = Field(default=30, description="Minutes between scheduled rain checks")
    # Trace precipitation used to trigger the same alert as a downpour. Values
    # are mm/h after normalising each source's unit (see rate_mm_per_hour).
    # Reference: 小雨 <2.5 · 中雨 2.5-8 · 大雨 8-16 · 暴雨 >=16 mm/h
    rain_alert_min_rate_mm_h: float = Field(
        default=1.0,
        description=(
            "Rate (mm/h) below which rain is treated as trace for the default "
            + "'一般降雨' level. The other two per-subscription levels are fixed: "
            + "'全部降雨' is 0 and '仅大雨' is 8."
        ),
    )
    rain_alert_min_pop_pct: float = Field(
        default=60.0,
        description=(
            "Probability (%) high enough to alert on its own even without a "
            + "forecast amount; 101 disables that channel. '仅大雨' never uses it."
        ),
    )

    @field_validator("rain_alert_min_rate_mm_h")
    @classmethod
    def validate_rain_min_rate(cls, value: float) -> float:
        if value < 0:
            raise ValueError("rain_alert_min_rate_mm_h must be >= 0")
        return value

    @field_validator("rain_alert_min_pop_pct")
    @classmethod
    def validate_rain_min_pop(cls, value: float) -> float:
        if not 0 <= value <= 101:
            raise ValueError("rain_alert_min_pop_pct must be between 0 and 101 (101 disables probability-only alerts)")
        return value
    enable_alert_push: bool = Field(default=True, description="Push official weather warnings to rain-alert subscribers")
    alert_check_interval_minutes: int = Field(default=10, description="Minutes between official warning / derived event checks")
    alert_quiet_hours_exempt_levels: str = Field(
        default="红色,橙色",
        description="Warning levels that ignore quiet hours (life-safety); comma separated, empty means none",
    )
    enable_typhoon_alerts: bool = Field(
        default=True,
        description="Push tropical cyclone alerts to rain-alert subscribers (QWeather supports basin NP only)",
    )
    typhoon_basin: str = Field(default="NP", description="Tropical cyclone basin; QWeather currently only supports NP")
    typhoon_watch_distance_km: float = Field(
        default=500.0,
        description="Distance at which a storm with no reported wind circles still triggers a watch notice",
    )
    enable_derived_event_alerts: bool = Field(
        default=True,
        description="Also alert on derived events: air quality deterioration, extreme temperature, strong wind",
    )
    aqi_alert_threshold: int = Field(default=150, description="AQI at or above which an air-quality alert fires")
    high_temp_alert_threshold: float = Field(default=35.0, description="Daily high (°C) at or above which a heat alert fires")
    low_temp_alert_threshold: float = Field(default=-5.0, description="Daily low (°C) at or below which a cold alert fires")
    wind_alert_scale_threshold: int = Field(default=6, description="Wind scale at or above which a wind alert fires")
    daily_brief_catchup_hours: float = Field(
        default=2.0,
        description="Send a missed daily brief if the bot comes back within this window; 0 disables catch-up",
    )
    enable_rate_limiter: bool = Field(default=True, description="Use PTB's AIORateLimiter to respect Telegram flood limits")
    persistence_backup_count: int = Field(default=3, description="Rotated copies of the persistence file kept at startup; 0 disables")
    persistence_backup_interval_hours: float = Field(
        default=6.0,
        ge=0.0,
        description="Hours between periodic runtime backups of the persistence file; 0 disables",
    )

    @field_validator("typhoon_watch_distance_km")
    @classmethod
    def validate_typhoon_distance(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("typhoon_watch_distance_km must be greater than 0")
        return value

    @field_validator("alert_check_interval_minutes")
    @classmethod
    def validate_alert_interval(cls, value: int) -> int:
        if value < 1:
            raise ValueError("alert_check_interval_minutes must be at least 1")
        return value

    @field_validator("daily_brief_catchup_hours")
    @classmethod
    def validate_catchup_hours(cls, value: float) -> float:
        if value < 0:
            raise ValueError("daily_brief_catchup_hours must be >= 0")
        return value

    @field_validator("persistence_backup_count")
    @classmethod
    def validate_backup_count(cls, value: int) -> int:
        if value < 0:
            raise ValueError("persistence_backup_count must be >= 0")
        return value

    @property
    def alert_exempt_levels(self) -> set[str]:
        return {part.strip() for part in self.alert_quiet_hours_exempt_levels.split(",") if part.strip()}

    @field_validator("rain_check_interval_minutes")
    @classmethod
    def validate_rain_check_interval(cls, value: int) -> int:
        if value < 1:
            raise ValueError("rain_check_interval_minutes must be at least 1")
        return value

    @field_validator("rain_alert_cooldown_hours")
    @classmethod
    def validate_rain_alert_cooldown(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("rain_alert_cooldown_hours must be greater than 0")
        return value

    @field_validator("rain_alert_quiet_hours", mode="before")
    @classmethod
    def validate_rain_alert_quiet_hours(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return ""
            from utils.schedule_times import parse_quiet_hours

            if parse_quiet_hours(value) is None:
                raise ValueError("rain_alert_quiet_hours must look like 23:00-07:00 (or empty to disable)")
        return value

    @field_validator("max_subscriptions_per_chat")
    @classmethod
    def validate_max_subscriptions(cls, value: int) -> int:
        if value < 1:
            raise ValueError("max_subscriptions_per_chat must be at least 1")
        return value

    # LLM Service
    llm_provider: str = Field(default="openai", description="LLM Provider: 'openai' or 'gemini'")
    llm_model: (str) | None = Field(default=None, description="Legacy fallback model name")
    openai_api_key: (str) | None = Field(default=None, description="OpenAI API Key")
    openai_api_base: (str) | None = Field(default=None, description="OpenAI API Base URL")
    openai_model: (str) | None = Field(default=None, description="OpenAI model name")
    openai_api_mode: str = Field(default="responses", description="OpenAI API mode: 'responses' or 'chat_completions'")
    openai_reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] = Field(default="medium", description="OpenAI reasoning effort")
    openai_verbosity: Literal["low", "medium", "high"] = Field(default="medium", description="OpenAI response verbosity")
    openai_temperature: (float) | None = Field(default=None, description="Optional OpenAI temperature")
    openai_timeout_seconds: float = Field(default=60.0, description="OpenAI HTTP request timeout in seconds")
    openai_max_output_tokens: (int) | None = Field(default=None, description="Optional OpenAI max output tokens for weather reports; empty = provider default")
    gemini_api_key: (str) | None = Field(default=None, description="Google Gemini API Key")
    gemini_api_base: (str) | None = Field(default=None, description="Google Gemini API Base URL")
    gemini_model: (str) | None = Field(default=None, description="Google Gemini model name")
    gemini_api_mode: str = Field(default="interactions", description="Gemini API mode: 'interactions' or 'generate_content'")
    gemini_api_version: str = Field(default="v1beta", description="Gemini Developer API version used by google-genai")
    gemini_thinking_level: Literal["minimal", "low", "medium", "high", "xhigh"] | None = Field(default=None, description="Optional Gemini thinking level")
    gemini_max_output_tokens: int | None = Field(default=None, description="Optional Gemini maximum output tokens")
    gemini_timeout_seconds: float = Field(default=60.0, description="Gemini HTTP request timeout in seconds")
    llm_report_timeout_seconds: float = Field(default=60.0, description="AI weather report generation timeout in seconds")
    llm_streaming: bool = Field(default=True, description="Stream AI reports and progressively edit the Telegram message")
    llm_report_cache_ttl_seconds: int = Field(
        default=14400,
        description="AI weather report cache TTL in seconds; 0 disables the cache",
    )
    llm_max_concurrency: int = Field(
        default=4,
        ge=1,
        description="Global maximum concurrent upstream LLM report generations",
    )
    llm_user_cooldown_seconds: float = Field(
        default=15.0,
        ge=0.0,
        description="Minimum seconds between uncached AI report triggers per chat/user; 0 disables",
    )
    llm_daily_limit_per_chat: int = Field(
        default=0,
        ge=0,
        description="Daily uncached AI report quota per chat/user; 0 disables",
    )
    llm_weather_report_prompt: (str) | None = Field(default=None, description="Custom system prompt for AI weather reports")
    llm_weather_report_prompt_file: (str) | None = Field(default=None, description="Path to a custom AI weather report prompt file")

    @field_validator(
        "llm_model",
        "openai_model",
        "gemini_model",
        "openai_api_key",
        "openai_api_base",
        "gemini_api_key",
        "gemini_api_base",
        "gemini_api_version",
        "gemini_thinking_level",
        "llm_weather_report_prompt_file",
        "webhook_url",
        "weather_api_token",
        mode="before",
    )
    @classmethod
    def normalize_optional_string(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("gemini_api_base")
    @classmethod
    def validate_gemini_api_base(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("gemini_api_base must be an http(s) URL with a valid hostname")
        if any(character.isspace() for character in value):
            raise ValueError("gemini_api_base must not contain spaces or inline comments")
        return value.rstrip("/")

    @field_validator("bot_token", mode="before")
    @classmethod
    def validate_required_non_empty_string(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
        if not value:
            raise ValueError("value must not be empty")
        return value

    @field_validator(
        "qweather_api_key",
        "qweather_jwt_private_key",
        "qweather_jwt_private_key_file",
        "qweather_jwt_kid",
        "qweather_jwt_sub",
        mode="before",
    )
    @classmethod
    def normalize_optional_credential(cls, value: object) -> object:
        """Blank credentials mean "not configured", not "empty string"."""
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("llm_weather_report_prompt", mode="before")
    @classmethod
    def normalize_optional_prompt(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return None
            return value.replace("\\n", "\n")
        return value

    @field_validator("openai_temperature", mode="before")
    @classmethod
    def normalize_optional_temperature(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("openai_max_output_tokens", mode="before")
    @classmethod
    def normalize_optional_int(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("qweather_api_host")
    @classmethod
    def normalize_qweather_api_host(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        for suffix in ("/v7", "/geo/v2"):
            if value.endswith(suffix):
                value = value[: -len(suffix)]
        if not value.startswith(("http://", "https://")):
            value = f"https://{value}"
        return value

    @field_validator("caiyun_api_token", mode="before")
    @classmethod
    def normalize_optional_token(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("weather_api_host")
    @classmethod
    def validate_weather_api_host(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("weather_api_host must not be empty")
        return value

    @field_validator("weather_api_port")
    @classmethod
    def validate_weather_api_port(cls, value: int) -> int:
        if not 1 <= value <= 65535:
            raise ValueError("weather_api_port must be between 1 and 65535")
        return value

    @field_validator("weather_api_timeout_seconds")
    @classmethod
    def validate_weather_api_timeout(cls, value: float) -> float:
        if not 1 <= value <= 120:
            raise ValueError("weather_api_timeout_seconds must be between 1 and 120")
        return value

    @field_validator("weather_api_max_concurrency")
    @classmethod
    def validate_weather_api_concurrency(cls, value: int) -> int:
        if value < 1:
            raise ValueError("weather_api_max_concurrency must be at least 1")
        return value

    @model_validator(mode="after")
    def require_weather_api_token(self):
        if self.weather_api_enabled and not self.weather_api_token:
            raise ValueError("WEATHER_API_TOKEN is required when WEATHER_API_ENABLED=true")
        return self

    @field_validator(
        "caiyun_cache_ttl_seconds",
        "caiyun_failure_cooldown_seconds",
        "caiyun_hourly_steps",
        "caiyun_daily_steps",
    )
    @classmethod
    def validate_positive_caiyun_integer(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("Caiyun cache and step settings must be greater than 0")
        return value

    @field_validator("caiyun_mode", mode="before")
    @classmethod
    def validate_caiyun_mode(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("caiyun_mode must be 'fallback' or 'fusion'")
        normalized = value.strip().lower()
        allowed = {"fallback", "fusion"}
        if normalized not in allowed:
            raise ValueError(f"caiyun_mode must be one of: {', '.join(sorted(allowed))}")
        return normalized

    @field_validator("qweather_api_version")
    @classmethod
    def validate_qweather_api_version(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"v1", "v7"}
        if value not in allowed:
            raise ValueError(f"qweather_api_version must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("qweather_daily_days")
    @classmethod
    def validate_qweather_daily_days(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"3d", "7d", "10d", "15d", "30d"}
        if value not in allowed:
            raise ValueError(f"qweather_daily_days must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("qweather_hourly_hours")
    @classmethod
    def validate_qweather_hourly_hours(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"24h", "72h", "168h", "240h"}
        if value not in allowed:
            raise ValueError(f"qweather_hourly_hours must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("qweather_indices_types")
    @classmethod
    def normalize_qweather_indices_types(cls, value: str) -> str:
        values = [part.strip() for part in value.split(",") if part.strip()]
        if not values:
            raise ValueError("qweather_indices_types must not be empty")
        return ",".join(values)

    @field_validator("openai_api_mode")
    @classmethod
    def validate_openai_api_mode(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"responses", "chat_completions"}
        if value not in allowed:
            raise ValueError(f"openai_api_mode must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("llm_provider")
    @classmethod
    def validate_llm_provider(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"openai", "gemini"}
        if value not in allowed:
            raise ValueError(f"llm_provider must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("gemini_api_mode")
    @classmethod
    def validate_gemini_api_mode(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"interactions", "generate_content"}
        if value not in allowed:
            raise ValueError(f"gemini_api_mode must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("gemini_api_version")
    @classmethod
    def validate_gemini_api_version(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"v1", "v1beta", "v1alpha"}:
            raise ValueError("gemini_api_version must be one of: v1, v1beta, v1alpha")
        return value

    @field_validator("gemini_max_output_tokens")
    @classmethod
    def validate_gemini_max_output_tokens(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError("gemini_max_output_tokens must be greater than 0")
        return value

    @field_validator("openai_reasoning_effort")
    @classmethod
    def validate_openai_reasoning_effort(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
        if value not in allowed:
            raise ValueError(f"openai_reasoning_effort must be one of: {', '.join(sorted(allowed))}")
        return value

    @model_validator(mode="after")
    def validate_openai_model_reasoning_pair(self):
        effective_model = self.openai_model or self.llm_model or DEFAULT_OPENAI_MODEL
        if effective_model.startswith("gpt-5.6") and self.openai_reasoning_effort == "minimal":
            raise ValueError("GPT-5.6 does not support minimal reasoning effort; use none or low")
        return self

    @field_validator("openai_verbosity")
    @classmethod
    def validate_openai_verbosity(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"low", "medium", "high"}
        if value not in allowed:
            raise ValueError(f"openai_verbosity must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("openai_timeout_seconds", "llm_report_timeout_seconds", "gemini_timeout_seconds")
    @classmethod
    def validate_positive_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("timeout must be greater than 0")
        return value

    @field_validator("llm_report_cache_ttl_seconds")
    @classmethod
    def validate_report_cache_ttl(cls, value: int) -> int:
        if value < 0:
            raise ValueError("llm_report_cache_ttl_seconds must be >= 0 (0 disables the cache)")
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        value = value.strip()
        from zoneinfo import ZoneInfo

        try:
            _ = ZoneInfo(value)
        except Exception as e:
            raise ValueError(f"invalid timezone: {value}") from e
        return value

    @model_validator(mode="after")
    def fold_deprecated_caiyun_flag(self):
        if self.enable_caiyun_minutely and not self.enable_caiyun_api:
            import warnings

            warnings.warn(
                "ENABLE_CAIYUN_MINUTELY is deprecated; use ENABLE_CAIYUN_API instead",
                DeprecationWarning,
                stacklevel=2,
            )
            self.enable_caiyun_api = True
        return self

    @field_validator("openai_max_output_tokens")
    @classmethod
    def validate_openai_max_output_tokens(cls, value: (int) | None) -> (int) | None:
        if value is not None and value <= 0:
            raise ValueError("openai_max_output_tokens must be greater than 0")
        return value

    # Webhook Configuration
    bot_mode: str = Field(default="polling", description="Bot运行模式: 'polling' 或 'webhook'")
    webhook_url: (str) | None = Field(default=None, description="Webhook URL (e.g. https://yourdomain.com)")
    webhook_port: int = Field(default=8443, description="Webhook 监听端口")
    webhook_path: str = Field(default="/webhook", description="Webhook 路径")
    webhook_secret: (str) | None = Field(default=None, description="Webhook 必填 Secret：1–256 个英文字母、数字、_ 或 -")

    @model_validator(mode="after")
    def require_webhook_secret(self):
        if self.bot_mode == "webhook":
            import re

            if not self.webhook_url:
                raise ValueError("WEBHOOK_URL is required when BOT_MODE=webhook")
            try:
                url = urlsplit(self.webhook_url)
                valid_url = (
                    url.scheme == "https" and bool(url.hostname) and not url.username
                    and not url.password and not url.query and not url.fragment
                    and not any(char.isspace() for char in self.webhook_url)
                    and (url.port is None or 1 <= url.port <= 65535)
                )
            except ValueError:
                valid_url = False
            if not valid_url:
                raise ValueError("WEBHOOK_URL must be a valid HTTPS URL without credentials, query or fragment")
            if not self.webhook_secret or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", self.webhook_secret):
                raise ValueError("WEBHOOK_SECRET must contain 1-256 ASCII letters, digits, underscores or hyphens in webhook mode")
        return self

    @field_validator("bot_mode")
    @classmethod
    def validate_bot_mode(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"polling", "webhook"}
        if value not in allowed:
            raise ValueError(f"bot_mode must be one of: {', '.join(sorted(allowed))}")
        return value

    @field_validator("webhook_path")
    @classmethod
    def normalize_webhook_path(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("webhook_path must not be empty")
        return value if value.startswith("/") else f"/{value}"

    @field_validator("webhook_port")
    @classmethod
    def validate_webhook_port(cls, value: int) -> int:
        if value < 1 or value > 65535:
            raise ValueError("webhook_port must be between 1 and 65535")
        return value

# BaseSettings resolves required fields from the environment and .env at runtime.
from collections.abc import Callable
from typing import cast

settings = cast(Callable[[], Settings], Settings)()
