import datetime

from typing import TypedDict, Unpack
from collections.abc import Sequence

type Number = int | float

from telegram.helpers import escape_markdown
from telegram import InlineKeyboardMarkup, InlineKeyboardButton
from domain.models import (
    DailyForecast,
    HourlyForecast,
    LifeIndex,
    MinutelyPrecipitation,
    WeatherData,
    normalize_warning_level as normalize_warning_level,
)
from utils.weather_icons import (  # noqa: F401  — re-export for existing imports
    WEATHER_ICONS as WEATHER_ICONS,
    custom_emoji_id_for,
    ui_icon_code,
    ui_icon_md,
    weather_icon as weather_icon,
    weather_icon_html as weather_icon_html,
    weather_icon_md,
    weather_icon_pair_md,
)

# --- Constants & Mappings ---

INDICES_EMOJI = {
    "1": "🏃", "2": "🚗", "3": "👕", "4": "🎣", "5": "☀️", "6": "🏞️",
    "7": "🤧", "8": "😊", "9": "🤒", "10": "🌫️", "11": "❄️", "12": "🕶️",
    "13": "💄", "14": "👔", "15": "🚦", "16": "🧴",
}

CATEGORIES = {
    "户外活动": ["1", "4", "6"],
    "出行建议": ["2", "15"],
    "生活起居": ["3", "8", "11", "14"],
    "健康关注": ["7", "9", "10"],
    "美妆护理": ["5", "12", "13", "16"],
}

# --- Markdown Utilities (Optimized for Safety) ---

def escape_v2(text: object) -> str:
    """Escapes text for Telegram MarkdownV2."""
    if text is None:
        return ""
    return escape_markdown(str(text), version=2)


def format_weather_number(value: (Number) | None, decimals: int = 1, fallback: str = "N/A") -> str:
    """Format API numbers compactly before Telegram escaping."""
    if value is None:
        return fallback
    number = float(value)
    if number.is_integer():
        return str(int(number))
    if decimals <= 0:
        return str(int(round(number)))
    return f"{number:.{decimals}f}".rstrip("0").rstrip(".")


def format_precip_value(value: (Number) | None, kind: (str) | None, decimals: int = 2) -> str:
    """Format precipitation without mixing accumulation and intensity units."""
    if value is None:
        return "N/A"
    unit = "mm/h" if kind == "intensity" else "mm" if kind == "amount" else "（单位未提供）"
    return f"{format_weather_number(value, decimals=decimals)}{unit}"


def format_yesterday_comparison(data: WeatherData) -> str:
    """Today's forecast extremes versus yesterday's observed extremes."""
    day, yesterday = data.get_current_daily_forecast(), data.yesterday
    if (day is None or yesterday is None
            or day.date.date() != data.local_update_date
            or yesterday.date.date() != data.local_update_date - datetime.timedelta(days=1)):
        return ""
    parts: list[str] = []
    for label, forecast, observed in (("最高", day.temp_max, yesterday.temp_max), ("最低", day.temp_min, yesterday.temp_min)):
        if observed is None:
            continue
        delta = round(forecast - observed, 1)
        parts.append(f"{label}持平" if delta == 0 else f"{label} {delta:+g}°C")
    return " · ".join(parts)


def format_attribution(data: WeatherData, limit: int = 2) -> str:
    """Provider attribution line.

    QWeather's terms make attribution a licensing requirement, not an optional
    credit, so every weather surface must carry it (see
    docs/qweather-api-reference-2026-07.md).
    """
    entries = [entry.strip() for entry in data.attributions if entry.strip()]
    if not entries:
        return ""
    shown = entries[:limit]
    suffix = " 等" if len(entries) > limit else ""
    return f"{' · '.join(shown)}{suffix}"


def alert_level_suffix(title: str, level: str) -> str:
    """Render a classified alert level once, suppressing provider placeholders."""
    label = normalize_warning_level(level)
    if not label or label in title:
        return ""
    return f" \\({escape_v2(label)}\\)"

def foldable_text_v2(body_lines: list[str], folding_threshold: int = 8) -> str:
    """Formats a list of escaped strings into a MarkdownV2 foldable block."""
    if len(body_lines) <= folding_threshold:
        return "\n".join(body_lines)

    first = f"**> {body_lines[0]}"
    rest = [f"> {line}" for line in body_lines[1:]]
    all_lines = [first, *rest]

    if all_lines:
        if all_lines[-1].endswith("||"):
             all_lines[-1] += " ||"
        else:
             all_lines[-1] += "||"

    return "\n".join(all_lines)


_WEEKDAYS_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def weekday_cn(value: datetime.date) -> str:
    return _WEEKDAYS_CN[value.weekday()]


def display_summary_lines(summary: (str) | None) -> list[str]:
    """Summary lines worth showing; drops the auto '当前 X，温度 Y' duplicate."""
    if not summary:
        return []
    lines: list[str] = []
    for line in summary.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("当前 ") and "温度" in line:
            continue
        lines.append(line)
    return lines


def _wind_parts(
    direction: (str) | None,
    degrees: (Number) | None,
    scale: (str) | None,
    speed: (Number) | None,
) -> list[str]:
    """统一的风况拼装：方向（或度数回退）、风力等级、风速。已完成 MarkdownV2 转义。"""
    parts: list[str] = []
    if direction:
        parts.append(escape_v2(direction))
    elif degrees is not None:
        parts.append(f"{escape_v2(format_weather_number(degrees, 0))}°")
    if scale:
        parts.append(f"{escape_v2(scale)}级")
    if speed is not None:
        parts.append(f"{escape_v2(format_weather_number(speed))}km/h")
    return parts


def _day_display_fields(day: DailyForecast) -> dict[str, str]:
    """今日详情与多日预报共用的字段准备（取值、回退与转义）。"""
    day_wind = " ".join(
        _wind_parts(day.wind_dir_day, day.wind_direction_day_degrees, day.wind_scale_day, day.wind_speed_day)
    )
    night_wind = " ".join(
        _wind_parts(day.wind_dir_night, day.wind_direction_night_degrees, day.wind_scale_night, day.wind_speed_night)
    )
    return {
        "date_str": day.date.strftime("%m-%d"),
        "weekday": weekday_cn(day.date),
        "moon": escape_v2(day.moon_phase) if day.moon_phase else "",
        "temp_min": escape_v2(format_weather_number(day.temp_min)),
        "temp_max": escape_v2(format_weather_number(day.temp_max)),
        "day_icon": weather_icon_md(day.icon_day),
        "night_icon": weather_icon_md(day.icon_night),
        # Combined fragment for compact daily rows (both sides already MDV2-safe).
        "weather_icons": weather_icon_pair_md(day.icon_day, day.icon_night),
        "text_day": escape_v2(day.text_day),
        "day_wind": day_wind or "N/A",
        "text_night": escape_v2(day.text_night),
        "night_wind": night_wind or "N/A",
        "humid": escape_v2(day.humidity if day.humidity is not None else "N/A"),
        "precip": escape_v2(format_precip_value(day.precip, day.precip_kind)),
        "sunrise": escape_v2(day.sunrise or "N/A"),
        "sunset": escape_v2(day.sunset or "N/A"),
        "vis": escape_v2(format_weather_number(day.vis)) if day.vis is not None else "N/A",
        "uv": escape_v2(day.uv_index or "N/A"),
    }


# --- Formatters (With Strict Manual Escaping) ---

def _format_air_quality_line(data: WeatherData) -> str:
    if not data.air_quality:
        return ""
    aqi = data.air_quality
    air_parts: list[str] = []
    if aqi.display_value:
        air_parts.append(f"{escape_v2(aqi.aqi_name or aqi.aqi_code or 'AQI')} *{escape_v2(aqi.display_value)}*")
    if aqi.category:
        air_parts.append(f"\\({escape_v2(aqi.category)}\\)")
    if aqi.pm2p5 is not None:
        air_parts.append(f"PM2\\.5: {escape_v2(format_weather_number(aqi.pm2p5))}")
    return f"{ui_icon_md('air')} 空气: {' '.join(air_parts)}" if air_parts else ""


def format_realtime_weather(
    data: WeatherData,
    *,
    include_air: bool = True,
    include_cloud: bool = True,
) -> str:
    lines = [
        f"{weather_icon_md(data.now_icon)} *{escape_v2(data.location_name)}*",
        f"🕐 {escape_v2(data.update_time.strftime('%m-%d %H:%M'))} 更新",
        "",
    ]

    for line in display_summary_lines(data.summary):
        lines.append(f"*{escape_v2(line)}*")

    lines.append("")
    temperature_line = (
        f"{ui_icon_md('sun')} 温度: *{escape_v2(format_weather_number(data.now_temp))}°C*"
    )
    if data.now_feels_like is not None:
        temperature_line += (
            f" \\(体感 {escape_v2(format_weather_number(data.now_feels_like))}°C\\)"
        )
    lines.append(temperature_line)
    lines.append(
        f"{weather_icon_md(data.now_icon)} 天气: {escape_v2(data.now_text or '暂无描述')}"
    )

    wind_parts = _wind_parts(
        data.now_wind_dir,
        data.now_wind_direction_degrees,
        data.now_wind_scale,
        data.now_wind_speed,
    )
    if (
        wind_parts
        and data.now_wind_gust is not None
        and data.now_wind_gust >= 28.0
        and data.now_wind_gust >= (data.now_wind_speed or 0.0) + 8.0
    ):
        wind_parts.append(f"\\(阵风 {escape_v2(format_weather_number(data.now_wind_gust))}km/h\\)")
    if wind_parts:
        lines.append(f"{ui_icon_md('wind')} 风况: {' '.join(wind_parts)}")
    if data.now_uv_index is not None:
        lines.append(f"{ui_icon_md('sun')} 实时紫外线: {escape_v2(format_weather_number(data.now_uv_index, 0))}")

    moisture_parts: list[str] = []
    if data.now_humidity is not None:
        moisture_parts.append(f"{ui_icon_md('fog')} 湿度: {escape_v2(data.now_humidity)}%")
    if data.now_precip is not None:
        moisture_parts.append(
            f"{ui_icon_md('rain')} 降水: {escape_v2(format_precip_value(data.now_precip, data.now_precip_kind))}"
        )
    if moisture_parts:
        lines.append(" \\| ".join(moisture_parts))

    environment_parts: list[str] = []
    if data.now_vis is not None:
        environment_parts.append(
            f"{ui_icon_md('fog')} 能见度: {escape_v2(format_weather_number(data.now_vis))}km"
        )
    if data.now_pressure is not None:
        environment_parts.append(
            f"{ui_icon_md('cloud')} 气压: {escape_v2(format_weather_number(data.now_pressure))}hPa"
        )
    if environment_parts:
        lines.append(" \\| ".join(environment_parts))
    if (include_cloud and data.now_cloud is not None) or data.now_radiation is not None:
        extra_parts: list[str] = []
        if include_cloud and data.now_cloud is not None:
            extra_parts.append(f"{ui_icon_md('cloud')} 云量: {escape_v2(data.now_cloud)}%")
        if data.now_radiation is not None:
            extra_parts.append(
                f"{ui_icon_md('sun')} 辐射: {escape_v2(format_weather_number(data.now_radiation))}W/m²"
            )
        lines.append(" \\| ".join(extra_parts))

    if include_air:
        air_line = _format_air_quality_line(data)
        if air_line:
            lines.append(air_line)

    if data.alerts:
        lines.append("")
        for a in data.alerts:
            level = alert_level_suffix(a.title, a.level)
            lines.append(f"{ui_icon_md('storm')} *{escape_v2(a.title)}*{level}")

    return "\n".join(lines)

def format_forecast_header(data: WeatherData, title: (str) | None = None) -> str:
    lines = [
        f"{weather_icon_md(data.now_icon)} *{escape_v2(data.location_name)}*",
        f"🕐 {escape_v2(data.update_time.strftime('%m-%d %H:%M'))} 更新",
    ]
    if title:
        lines.append(f"{ui_icon_md('cloud')} *{escape_v2(title)}*")
    return "\n".join(lines)

def format_today_detail(
    day: DailyForecast,
    indices: Sequence[LifeIndex],
    hourly_data: list[HourlyForecast],
    title: (str) | None = "今日详情",
    cloud: (int) | None = None,
    reference_time: (datetime.datetime) | None = None,
) -> str:
    """专门为今日详情设计的格式，块状布局而非树状"""
    _ = indices  # Kept as a compatible argument; indices have their own section.
    fields = _day_display_fields(day)
    date_str = fields["date_str"]
    moon = fields["moon"]
    temp_min = fields["temp_min"]
    temp_max = fields["temp_max"]
    day_icon = fields["day_icon"]
    text_day = fields["text_day"]
    day_wind = fields["day_wind"]
    night_icon = fields["night_icon"]
    text_night = fields["text_night"]
    night_wind = fields["night_wind"]
    humid = fields["humid"]
    precip = fields["precip"]
    sunrise = fields["sunrise"]
    sunset = fields["sunset"]
    vis = fields["vis"]
    uv = fields["uv"]

    # Only claim a six-hour window when the caller supplies its reference.
    max_pop = None
    if hourly_data and reference_time is not None:
        end = reference_time + datetime.timedelta(hours=6)
        future_6h = [h for h in hourly_data if
                     (h.time.utcoffset() is not None) == (reference_time.utcoffset() is not None)
                     and reference_time <= h.time < end]
        available_pops = [h.pop for h in future_6h if h.pop is not None]
        max_pop = max(available_pops) if available_pops else None

    weekday = fields["weekday"]
    lines = ["━━━━━━━━━━━━━━━━━━━━"]
    if title:
        lines.append(
            f"{ui_icon_md('cloud')} *{escape_v2(title)} \\({escape_v2(date_str)} {weekday}\\)*"
        )
    moon_icon = ui_icon_md("moon")
    lines.extend([
        f"{ui_icon_md('sun')} 气温: {temp_min}\\~{temp_max}°C \\| {moon_icon} {moon} "
        + f"\\(日出 {sunrise} / 日落 {sunset}\\)",
        "",
        f"{ui_icon_md('day')} 日间: {day_icon} {text_day} \\({day_wind}\\)",
        f"{ui_icon_md('night')} 夜间: {night_icon} {text_night} \\({night_wind}\\)",
        "",
    ])
    stats_parts = [f"{ui_icon_md('rain')} 降水 {precip}"]
    if fields["humid"] != "N/A":
        stats_parts.append(f"{ui_icon_md('fog')} 湿度 {humid}%")
    if fields["vis"] != "N/A":
        stats_parts.append(f"{ui_icon_md('fog')} 能见度 {vis}km")
    if cloud is not None:
        stats_parts.append(f"{ui_icon_md('cloud')} 云量 {escape_v2(cloud)}%")
    lines.append(" \\| ".join(stats_parts))

    forecast_parts: list[str] = []
    if fields["uv"] != "N/A":
        forecast_parts.append(f"{ui_icon_md('sun')} UV {uv}")
    if max_pop is not None:
        forecast_parts.append(f"{ui_icon_md('rain')} 未来6h最高降水概率 {escape_v2(format_weather_number(max_pop))}%")
    if day.precip_day_probability is not None:
        forecast_parts.append(f"白天降概 {escape_v2(int(day.precip_day_probability))}%")
    if day.precip_night_probability is not None:
        forecast_parts.append(f"夜间降概 {escape_v2(int(day.precip_night_probability))}%")
    if forecast_parts:
        lines.append(" \\| ".join(forecast_parts))

    return "\n".join(lines)

def format_daily_weather(daily_data: list[DailyForecast]) -> str:
    """用于多日预报的树状格式"""
    result_lines: list[str] = []
    for day in daily_data:
        fields = _day_display_fields(day)
        title = f"🗓 *{escape_v2(fields['date_str'])} {fields['weekday']}*"
        if fields["moon"]:
            title += f" · {fields['moon']}"
        daily_info = [
            title,
            f"{fields['weather_icons']} {fields['text_day']} → {fields['text_night']}"
            + f" · {fields['temp_min']}\\~{fields['temp_max']}°C",
        ]

        if fields["day_wind"] != "N/A" and fields["night_wind"] not in ("N/A", fields["day_wind"]):
            daily_info.append(f"💨 {fields['day_wind']}（夜间 {fields['night_wind']}）")
        elif fields["day_wind"] != "N/A":
            daily_info.append(f"💨 {fields['day_wind']}")

        stats_parts = [f"☔️ 降水 {fields['precip']}"]
        if fields["humid"] != "N/A":
            stats_parts.append(f"💧 {fields['humid']}%")
        if fields["uv"] != "N/A":
            stats_parts.append(f"☀️ UV {fields['uv']}")
        if fields["vis"] != "N/A":
            stats_parts.append(f"👁️ {fields['vis']}km")
        daily_info.append(" · ".join(stats_parts))

        if day.sunrise or day.sunset:
            daily_info.append(f"🌅 {fields['sunrise']} / 🌇 {fields['sunset']}")

        result_lines.append("\n".join(daily_info))
    return "\n\n".join(result_lines)

def format_unavailable_daily_weather(data: WeatherData, start_day: int, limit: int) -> str:
    target_date = data.local_update_date + datetime.timedelta(days=max(0, start_day))
    request_text = target_date.strftime("%m-%d")
    if limit > 1:
        end_date = target_date + datetime.timedelta(days=limit - 1)
        request_text = f"{request_text}~{end_date.strftime('%m-%d')}"

    if data.daily:
        available_start = data.daily[0].date.strftime("%m-%d")
        available_end = data.daily[-1].date.strftime("%m-%d")
        available_text = f"当前可查 {available_start}~{available_end}"
    else:
        available_text = "当前没有可用的逐日预报数据"

    lines = [
        "━━━━━━━━━━━━━━━━━━━━",
        f"⚠️ *暂无 {escape_v2(request_text)} 的逐日预报*",
        f"{escape_v2(available_text)}，请改查范围内日期。",
        f"如需更远预报，请将 {escape_v2('QWEATHER_DAILY_DAYS')} 配成 {escape_v2('15d')} 并确认接口套餐支持。",
    ]
    return "\n".join(lines)


def format_unavailable_current_daily_weather(data: WeatherData) -> str:
    date_text = data.local_update_date.strftime("%m-%d")
    if data.daily:
        latest_date = max(day.date for day in data.daily).strftime("%m-%d")
        detail = f"供应商最新逐日数据停留在 {latest_date}，已停止把过期预报显示为今日。"
    else:
        detail = "供应商当前没有返回可用的逐日预报数据。"
    return "\n".join(
        [
            "━━━━━━━━━━━━━━━━━━━━",
            f"⚠️ *暂无 {escape_v2(date_text)} 的今日预报*",
            escape_v2(detail),
        ]
    )

def format_hourly_weather(hourly_data: list[HourlyForecast]) -> str:
    """紧凑两行/小时的逐小时预报，跨天时插入日期分隔行。"""
    result_lines: list[str] = []
    previous_date = None
    for hour in hourly_data:
        hour_date = hour.time.date() if hasattr(hour.time, "date") else None
        if hour_date is not None and previous_date is not None and hour_date != previous_date:
            result_lines.append(
                f"—— {escape_v2(hour.time.strftime('%m-%d'))} {weekday_cn(hour.time)} ——"
            )
        previous_date = hour_date

        time_str = escape_v2(hour.time.strftime("%H:%M"))
        temp = escape_v2(format_weather_number(hour.temp))
        icon = weather_icon_md(hour.icon)
        text = escape_v2(hour.text)
        precip = escape_v2(format_precip_value(hour.precip, hour.precip_kind))

        head = f"⏰ {time_str} {icon} {text} · 🌡️ {temp}°C"
        if hour.feels_like is not None and not hour.feels_like_estimated:
            feels_like = escape_v2(format_weather_number(hour.feels_like))
            head += f" \\(体感 {feels_like}°C\\)"

        if hour.pop is not None:
            pop = escape_v2(format_weather_number(hour.pop, decimals=0))
            detail_parts = [f"☔️ 降概 {pop}% / 降水 {precip}"]
        else:
            detail_parts = [f"☔️ 降水 {precip}"]
        if hour.humidity is not None:
            detail_parts.append(f"💧 {escape_v2(hour.humidity)}%")
        wind_parts = _wind_parts(
            hour.wind_dir,
            hour.wind_direction_degrees,
            hour.wind_scale,
            hour.wind_speed,
        )
        if wind_parts:
            detail_parts.append(f"💨 {' '.join(wind_parts)}")
        if hour.uv_index is not None:
            detail_parts.append(f"☀️ UV {escape_v2(format_weather_number(hour.uv_index))}")

        result_lines.append(head)
        result_lines.append(" · ".join(detail_parts))
    return "\n".join(result_lines)

def select_indices_for_day(indices: Sequence[LifeIndex], target_date: datetime.date | None = None) -> list[LifeIndex]:
    """Pick one day's indices.

    With QWEATHER_INDICES_DAYS=3d the API returns each type once per day, so
    rendering the raw list would repeat every index three times. Dateless
    entries (older payloads) are treated as today's.
    """
    if not indices:
        return []
    dated = [index for index in indices if index.date is not None]
    if not dated:
        return list(indices)

    available = sorted({index.date.date() for index in dated if index.date is not None})
    chosen = target_date or available[0]
    same_day = [index for index in dated if index.date is not None and index.date.date() == chosen]
    if not same_day:
        same_day = [index for index in dated if index.date is not None and index.date.date() == available[0]]
    # Keep dateless entries visible rather than silently dropping them.
    return same_day + [index for index in indices if index.date is None]


_INDEX_DISPLAY_ORDER = (
    "2", "3", "8", "1", "4", "5", "6", "7",
    "9", "10", "11", "12", "13", "14", "15", "16",
)


def ordered_indices_for_day(indices: Sequence[LifeIndex], target_date: datetime.date | None = None) -> list[LifeIndex]:
    """Return one entry per type, with the most useful daily tips first."""
    selected = select_indices_for_day(indices, target_date)
    unique: dict[str, LifeIndex] = {}
    for index in selected:
        _ = unique.setdefault(index.type, index)
    rank = {type_id: position for position, type_id in enumerate(_INDEX_DISPLAY_ORDER)}
    return sorted(
        unique.values(),
        key=lambda index: (rank.get(index.type, len(rank)), index.name),
    )


_INDEX_PAIR_SEP = "    "  # 4 spaces between two indices on one line


def life_index_short_name(name: str) -> str:
    """Strip trailing 指数 so '穿衣指数' → '穿衣' (keeps full name if bare)."""
    text = (name or "").strip()
    if text.endswith("指数") and len(text) > 2:
        return text[: -len("指数")].strip() or text
    return text


def format_life_index_entry(index: LifeIndex, *, escape: bool = False) -> str:
    """One tip: Unicode emoji + short name + category (no table cells)."""
    emoji = INDICES_EMOJI.get(str(index.type), "ℹ️")
    short = life_index_short_name(index.name)
    category = index.category or ""
    if escape:
        short = escape_v2(short)
        category = escape_v2(category)
    return f"{emoji} {short}：{category}"


def format_life_index_lines(
    indices: Sequence[LifeIndex],
    target_date: datetime.date | None = None,
    *,
    escape: bool = False,
) -> list[str]:
    """Pair life indices two-per-line, separated by spaces (not a table)."""
    ordered = ordered_indices_for_day(indices, target_date)
    if not ordered:
        return []
    entries = [format_life_index_entry(index, escape=escape) for index in ordered]
    lines: list[str] = []
    for offset in range(0, len(entries), 2):
        left = entries[offset]
        if offset + 1 < len(entries):
            lines.append(f"{left}{_INDEX_PAIR_SEP}{entries[offset + 1]}")
        else:
            lines.append(left)
    return lines


def format_index_pairs(
    indices: Sequence[LifeIndex],
    target_date: datetime.date | None = None,
    *,
    include_heading: bool = True,
) -> str:
    """MarkdownV2 life-index block: heading + two tips per line."""
    lines = format_life_index_lines(indices, target_date, escape=True)
    if not lines:
        return ""
    if include_heading:
        return "\n".join(["💡 *生活指数*", *lines])
    return "\n".join(lines)


def format_indices_data(indices: Sequence[LifeIndex]) -> str:
    if not indices:
        return ""
    sections = [format_index_pairs(indices)]
    dated_days = sorted({index.date.date() for index in indices if index.date is not None})
    for offset, day in enumerate(dated_days[1:3], start=1):
        label = "明天" if offset == 1 else "后天"
        pairs = format_index_pairs(indices, day, include_heading=False)
        if pairs:
            sections.append(f"*{label}（{escape_v2(day.strftime('%m-%d'))}）*\n{pairs}")
    return "\n\n".join(section for section in sections if section)

def format_minutely_weather(minutely: list[MinutelyPrecipitation], summary: str) -> str:
    result = [f"📝 {escape_v2(summary)}", "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
    lines: list[str] = []
    for m in minutely:
        time_str = escape_v2(m.time.strftime("%H:%M"))
        precip = escape_v2(format_weather_number(m.precip, decimals=2))
        precip_type = {"rain": "雨", "snow": "雪"}.get(m.precip_type or "", "降水")
        if m.probability is None:
            lines.append(f"⏰ {time_str} \\| 🌧️ {escape_v2(precip_type)} {precip}mm")
        else:
            prob = escape_v2(int(m.probability * 100))
            lines.append(f"⏰ {time_str} \\| 🌧️ {precip}mm \\(概率 {prob}%\\)")
    return "\n".join(result) + "\n" + foldable_text_v2(lines, folding_threshold=5)

def format_rain_weather(data: WeatherData) -> str:
    if data.minutely:
        return format_minutely_weather(data.minutely, data.summary)

    if data.hourly:
        result = [f"📝 {escape_v2(data.summary or '暂无分钟级降水，使用逐小时预报兜底')}", "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
        lines: list[str] = []
        for h in data.hourly[:6]:
            time_str = escape_v2(h.time.strftime("%H:%M"))
            precip = escape_v2(format_precip_value(h.precip, h.precip_kind))
            if h.pop is not None:
                lines.append(f"⏰ {time_str} \\| 降水 {precip} \\| 降概 {escape_v2(int(h.pop))}%")
            else:
                lines.append(f"⏰ {time_str} \\| 降水 {precip}")
        return "\n".join(result) + "\n" + foldable_text_v2(lines, folding_threshold=5)

    return f"📝 {escape_v2(data.summary or '暂无可用降水预报')}"

def single_day_label(data: WeatherData, target: DailyForecast) -> str:
    """Human-friendly relative label for a single-day forecast (今天/明天/后天/MM-DD)."""
    offset = (target.date.date() - data.local_update_date).days
    if offset == 0:
        return "今天"
    if offset == 1:
        return "明天"
    if offset == 2:
        return "后天"
    return f"{target.date.strftime('%m-%d')} {weekday_cn(target.date)}"


def format_single_day_summary(data: WeatherData, target: DailyForecast) -> str:
    """One-line direct answer for single-day queries (warmer/cooler + rain/comfort cue)."""
    low_int = int(round(target.temp_min))
    high_int = int(round(target.temp_max))
    temp_range = f"{low_int}~{high_int}°"
    label = single_day_label(data, target)

    today = data.get_current_daily_forecast()
    parts: list[str] = []
    if today is not None and today.date.date() != target.date.date():
        d_min = target.temp_min - today.temp_min
        d_max = target.temp_max - today.temp_max
        d_avg = (d_min + d_max) / 2.0
        if d_avg <= -3.0 or d_min <= -3.5 or d_max <= -4.0:
            trend = "较今天明显降温"
        elif d_avg >= 3.0 or d_min >= 3.5 or d_max >= 4.0:
            trend = "较今天明显回暖"
        elif d_avg <= -1.2 or d_min <= -2.0 or d_max <= -2.5:
            trend = "较今天略凉"
        elif d_avg >= 1.2 or d_min >= 2.0 or d_max >= 2.5:
            trend = "较今天略暖"
        else:
            trend = "与今天气温相近"

        def _delta_text(delta: float, prefix: str) -> str:
            step = int(round(abs(delta)))
            if step < 1 or abs(delta) < 0.8:
                return f"{prefix}持平"
            arrow = "↑" if delta > 0 else "↓"
            return f"{prefix} {arrow}{step}°"

        deltas = f"{_delta_text(d_min, '最低')} · {_delta_text(d_max, '最高')}"
        parts.append(f"{label}{trend}：{temp_range}（{deltas}）")
    else:
        parts.append(f"{label}气温 {temp_range}")

    rain_likely = (target.precip or 0) > 0 or (target.precip_probability or 0) >= 40
    if rain_likely:
        if target.precip_probability is not None and target.precip_probability >= 40:
            parts.append(f"降水概率 {int(round(target.precip_probability))}%，出门备伞")
        else:
            parts.append("有降水，出门备伞")

    spread = high_int - low_int
    if low_int <= 5:
        parts.append("早晚偏冷注意保暖")
    elif high_int >= 33:
        parts.append("白天炎热注意防暑")
    elif spread >= 10:
        parts.append(f"昼夜温差 {spread}°，早晚添衣")
    elif not rain_likely and low_int >= 12 and high_int <= 28:
        parts.append("体感舒适，无明显降水")
    elif not rain_likely:
        parts.append("无明显降水")

    return " · ".join(parts)


def format_weather_response(data: WeatherData, view_type: str="default", days: (int) | None=None, start_day: int=0) -> str:
    default_view = view_type not in {"daily", "hourly", "indices", "rain"}
    header = format_realtime_weather(
        data,
        include_air=not default_view,
        include_cloud=not default_view,
    )
    body = ""
    index_section = ""
    air_section = ""
    if view_type == "daily":
        s_idx = start_day
        limit = days if days is not None else 15
        daily_data = data.get_daily_range(start_day=s_idx, limit=limit)
        if daily_data:
            if limit == 1 or len(daily_data) == 1:
                target = daily_data[0]
                rel = single_day_label(data, target)
                date_tag = f"{target.date.strftime('%m-%d')} {weekday_cn(target.date)}"
                title_suffix = f"{rel}（{date_tag}）预报" if rel in {"今天", "明天", "后天"} else f"{date_tag} 预报"
                header = format_forecast_header(data, title_suffix)
                summary_line = format_single_day_summary(data, target)
                body = f"🌡️ *{escape_v2(summary_line)}*\n\n{format_daily_weather(daily_data)}"
            else:
                body = format_daily_weather(daily_data)
        else:
            header = format_forecast_header(data)
            body = format_unavailable_daily_weather(data, s_idx, limit)
    elif view_type == "hourly":
        limit = days if days else 24
        body = format_hourly_weather(data.hourly[:limit])
        body = foldable_text_v2(body.split("\n"), folding_threshold=10)
    elif view_type == "indices":
        body = format_indices_data(data.indices)
    elif view_type == "rain":
        body = format_rain_weather(data)
    else:
        # Default: 使用专门的今日详情格式
        current_day = data.get_current_daily_forecast()
        if current_day:
            detail_title = (
                None
                if current_day.date.date() == data.local_update_date
                else "最近预报"
            )
            body = format_today_detail(
                current_day,
                data.indices,
                data.hourly,
                title=detail_title,
                cloud=data.now_cloud,
                reference_time=data.update_time,
            )
            comparison = format_yesterday_comparison(data)
            if comparison:
                body = f"比昨天：{escape_v2(comparison)}\n" + body
            index_section = format_index_pairs(data.indices, current_day.date.date())
        else:
            body = format_unavailable_current_daily_weather(data)
            index_section = format_index_pairs(data.indices, data.local_update_date)
        air_section = _format_air_quality_line(data)

    source_label = {
        "qweather": "和风天气",
        "caiyun": "彩云天气",
        "fusion": "和风天气 & 彩云天气",
    }.get(data.source, data.source.title())
    footer_text = f"数据源: {source_label}"
    attribution = format_attribution(data)
    if attribution:
        footer_text = f"{footer_text} · {attribution}"
    sections = [header, body]
    if index_section:
        sections.append(index_section)
    if air_section:
        sections.append(air_section)
    sections.append(f"_{escape_v2(footer_text)}_")
    return "\n\n".join(section for section in sections if section)

# Telegram limits callback_data to 64 bytes; the longest pattern is
# "refresh|{token}|indices|0|24", so the location token itself must stay small.
_CALLBACK_LOCATION_MAX_BYTES = 40

# In-place switchable views: (view_type, label, start_day, limit)
_VIEW_SWITCHES = (
    ("default", "🌤 实时", 0, 0),
    ("hourly", "⏰ 逐小时", 0, 24),
    ("daily", "📅 未来7天", 0, 7),
    ("indices", "💡 指数", 0, 0),
)


class ButtonOptions(TypedDict, total=False):
    callback_data: str
    url: str
    switch_inline_query: str
    switch_inline_query_current_chat: str


def _strip_leading_emoji(text: str) -> str:
    """Drop a leading decorative Unicode emoji when Telegram renders icon_custom_emoji_id."""
    parts = text.strip().split(None, 1)
    if len(parts) == 2 and len(parts[0]) <= 8 and not any(ch.isalnum() for ch in parts[0]):
        return parts[1]
    return text


def styled_button(
    text: str,
    style: str | None = None,
    *,
    icon_code: str | None = None,
    ui_icon: str | None = None,
    **kwargs: Unpack[ButtonOptions],
) -> InlineKeyboardButton:
    """Inline button with optional Bot API 9.4+ custom emoji icon and 10.x colour.

    Both ``style`` and ``icon_custom_emoji_id`` ride along via ``api_kwargs``
    (verified to reach ``to_dict``); older clients simply ignore them. Only
    semantic actions get colour — colouring everything is noise.
    """
    extra: dict[str, object] = {}
    if style:
        extra["style"] = style
    button_text = text
    resolved_code = icon_code or (ui_icon_code(ui_icon) if ui_icon else None)
    if resolved_code:
        from core.config import settings

        if settings.enable_custom_weather_emoji and settings.enable_button_custom_emoji:
            emoji_id = custom_emoji_id_for(resolved_code)
            if emoji_id:
                extra["icon_custom_emoji_id"] = emoji_id
                button_text = _strip_leading_emoji(text)
    return InlineKeyboardButton(button_text, api_kwargs=extra or None, **kwargs)


def callback_location_token(location_query: str, coords: (str) | None = None) -> str:
    """Return a callback-safe location token, falling back to coordinates."""
    if len(location_query.encode("utf-8")) <= _CALLBACK_LOCATION_MAX_BYTES:
        return location_query
    if coords and len(coords.encode("utf-8")) <= _CALLBACK_LOCATION_MAX_BYTES:
        return coords
    encoded = location_query.encode("utf-8")[:_CALLBACK_LOCATION_MAX_BYTES]
    return encoded.decode("utf-8", errors="ignore")


def get_weather_keyboard(
    location_query: str,
    mode: str = "default",
    show_charts: bool = True,
    coords: (str) | None = None,
    view_type: str = "default",
    start_day: int = 0,
    limit: int | None = None,
) -> InlineKeyboardMarkup:
    """
    生成天气消息的按钮键盘
    :param mode: 'default' (文本模式), 'chart' (图表模式，显示返回按钮)
    :param show_charts: 是否显示图表切换按钮 (Inline模式下因无法切图，建议关闭)
    :param coords: 坐标字符串，地名过长超出 callback_data 限制时作为回退
    :param view_type: 当前视图；刷新保持该视图，切换按钮隐藏当前项
    :param start_day: daily 视图起始天偏移（刷新保留当前查询日）
    :param limit: daily/hourly 视图条目数上限（刷新保留当前范围）
    """
    token = callback_location_token(location_query, coords)
    if mode == "chart":
        # 图表模式：三种图表与天气卡片可互切，并提供回到文字天气的出口。
        keyboard = [
            [
                styled_button("🌡️ 温度趋势", ui_icon="hot", callback_data=f"chart|{token}|temp"),
                styled_button("🌧️ 降水趋势", ui_icon="rain", callback_data=f"chart|{token}|rain"),
                styled_button("📅 逐日图", ui_icon="sun", callback_data=f"chart|{token}|daily"),
            ],
            [
                styled_button("🪪 天气卡片", ui_icon="detail", callback_data=f"chart|{token}|card"),
                styled_button("📝 文字天气", callback_data=f"tq|{token}|default|0|0"),
            ],
        ]
        return InlineKeyboardMarkup(keyboard)

    known_views = {view for view, _, _, _ in _VIEW_SWITCHES}
    current_view = view_type if view_type in known_views else "default"
    current_args = next(
        (view, start, lim) for view, _, start, lim in _VIEW_SWITCHES if view == current_view
    )
    refresh_start = start_day if (current_view == "daily" and (start_day > 0 or limit is not None)) else current_args[1]
    refresh_limit = limit if (current_view in {"daily", "hourly"} and limit is not None and limit > 0) else current_args[2]

    # 第一排：基础功能（刷新携带当前视图与日期范围，刷新后不丢失展示形态）
    row1 = [
        InlineKeyboardButton(
            "🔄 刷新",
            callback_data=f"refresh|{token}|{current_args[0]}|{refresh_start}|{refresh_limit}",
        ),
        styled_button("🔔 降雨提醒", style="success", ui_icon="rain_alert", callback_data=f"sub|{token}"),
        styled_button("📅 早安简报", ui_icon="day", callback_data=f"dsub|{token}"),
    ]
    keyboard = [row1]

    # 第二排：视图切换（原地编辑消息，不刷屏；不显示当前视图）
    view_row = [
        InlineKeyboardButton(label, callback_data=f"view|{token}|{view}|{start}|{limit}")
        for view, label, start, limit in _VIEW_SWITCHES
        if view != current_view
    ]
    keyboard.append(view_row)

    # 第三排：图表按钮 (可选)
    if show_charts:
        keyboard.append([
            styled_button("🌡️ 温度图", ui_icon="hot", callback_data=f"chart|{token}|temp"),
            styled_button("🌧️ 降水图", ui_icon="rain", callback_data=f"chart|{token}|rain"),
            styled_button("📆 逐日图", ui_icon="sun", callback_data=f"chart|{token}|daily"),
        ])

    # 第四排：天气卡片（仅支持切图场景） + AI 日报 + 分享给别人
    bottom_row: list[InlineKeyboardButton] = []
    if show_charts:
        bottom_row.append(styled_button("🪪 天气卡片", ui_icon="detail", callback_data=f"chart|{token}|card"))
    bottom_row.extend([
        styled_button("🤖 AI日报", style="primary", callback_data=f"report|{token}"),
        InlineKeyboardButton("📤 分享", switch_inline_query=location_query),
    ])
    keyboard.append(bottom_row)

    return InlineKeyboardMarkup(keyboard)


def format_compare_response(weathers: Sequence[WeatherData]) -> str:
    """MarkdownV2 fallback formatter for multi-city weather comparison."""
    items = list(weathers)[:4]
    if not items:
        return ""
    warmest = max(items, key=lambda w: w.now_temp)
    coolest = min(items, key=lambda w: w.now_temp)
    spread = round(warmest.now_temp - coolest.now_temp, 1)
    lines = [
        f"{ui_icon_md('detail')} *多城天气对比（{len(items)} 城）*",
        f"_最暖 {escape_v2(warmest.location_name.split(',')[0])} {escape_v2(format_weather_number(warmest.now_temp))}°C"
        + f" · 最凉 {escape_v2(coolest.location_name.split(',')[0])} {escape_v2(format_weather_number(coolest.now_temp))}°C"
        + f" · 温差 {escape_v2(format_weather_number(spread))}°C_",
        "",
    ]
    for item in items:
        city = item.location_name.split(",")[0].strip() or item.location_name
        day = item.get_current_daily_forecast()
        range_str = (
            f"（{escape_v2(format_weather_number(day.temp_min))}\\~{escape_v2(format_weather_number(day.temp_max))}°C）"
            if day is not None
            else ""
        )
        bits = [
            f"{weather_icon_md(item.now_icon)} *{escape_v2(city)}* {escape_v2(item.now_text or '')}",
            f"*{escape_v2(format_weather_number(item.now_temp))}°C*{range_str}",
        ]
        if item.now_humidity is not None:
            bits.append(f"湿 {escape_v2(item.now_humidity)}%")
        if item.air_quality and item.air_quality.display_value:
            bits.append(f"AQI {escape_v2(item.air_quality.display_value)}")
        lines.append(" · ".join(bits))
    lines.append("")
    lines.append(f"_更新：{escape_v2(items[0].update_time.strftime('%m-%d %H:%M'))}_")
    return "\n".join(lines)


def get_compare_keyboard(
    weathers: Sequence[WeatherData],
    compare_token: str,
) -> InlineKeyboardMarkup:
    """Action keyboard under a multi-city comparison card."""
    items = list(weathers)[:4]
    rows: list[list[InlineKeyboardButton]] = [
        [
            styled_button("🪪 对比长图", style="primary", ui_icon="detail", callback_data=f"cmpcard|{compare_token}"),
            InlineKeyboardButton("🔄 刷新对比", callback_data=f"cmpref|{compare_token}"),
        ]
    ]
    city_buttons: list[InlineKeyboardButton] = []
    for item in items:
        short_name = item.location_name.split(",")[0].strip()[:8] or item.location_name[:8]
        token = callback_location_token(short_name, item.coords)
        city_buttons.append(
            InlineKeyboardButton(f"🌤 {short_name}", callback_data=f"tq|{token}|default|0|0")
        )
    for idx in range(0, len(city_buttons), 2):
        rows.append(city_buttons[idx : idx + 2])
    return InlineKeyboardMarkup(rows)
