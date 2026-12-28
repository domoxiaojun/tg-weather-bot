"""High-craft dark frosted-glass raster weather card renderer.

Renders a standalone Apple Weather night-mode / frosted-glass PNG card
(2x supersampled with LANCZOS downsampling, bundled rounded CJK typography
with per-glyph fallback, dynamic atmospheric backdrops, anti-aliased vector
weather glyphs, and a 2-column Bento glass grid) matching the 6 chart cards
while preserving ``card_rows(data)`` and ``render_weather_card(data)``.
"""

from __future__ import annotations

import io
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Literal

import numpy as np
from PIL import Image, ImageDraw

from domain.models import HourlyForecast, WarningAlert, WeatherData, normalize_warning_level
from services import chart_canvas as cc
from services.visualizer import FloatArray, pchip_interpolate
from services.weather_warnings import active_weather_warnings
from utils.formatter import (
    display_summary_lines,
    format_precip_value,
    format_weather_number,
    weekday_cn,
)
from utils.weather_icons import icon_label

RGBColor = tuple[int, int, int]
RGBAColor = tuple[int, int, int, int]

# Logical card dimensions (rendered at 2x internally, then LANCZOS-downsampled).
_SCALE = 2
_CANVAS_W = 1000
_OUTER_MARGIN = 26
_PANEL_W = _CANVAS_W - 2 * _OUTER_MARGIN  # 948
_PANEL_RADIUS = 32
_PAD_X = 44
_PAD_TOP = 38
_PAD_BOTTOM = 34
_INNER_W = _PANEL_W - 2 * _PAD_X  # 860

# Dark Frosted-Glass Tokens (aligned with chart_canvas.py)
_INK_PRIMARY: RGBColor = cc.INK_PRIMARY      # #F8FAFC
_INK_SECONDARY: RGBColor = cc.INK_SECONDARY  # #C4D2E8
_INK_MUTED: RGBColor = cc.INK_MUTED          # #8496B2

_GLASS_PANEL_TINT: RGBAColor = (14, 22, 42, 144)
_GLASS_PANEL_BORDER: RGBAColor = (255, 255, 255, 44)
_GLASS_PANEL_HIGHLIGHT: RGBAColor = (255, 255, 255, 112)

_GLASS_TILE_BG: RGBAColor = (255, 255, 255, 16)
_GLASS_TILE_BORDER: RGBAColor = (255, 255, 255, 34)
_GLASS_PILL_BG: RGBAColor = (255, 255, 255, 20)
_GLASS_PILL_BORDER: RGBAColor = (255, 255, 255, 40)
_DIVIDER: RGBAColor = (255, 255, 255, 28)

_CARD_CORE_BG: RGBColor = (16, 26, 48)

WeatherMood = Literal["sunny", "cloudy", "rain", "thunder", "snow", "fog", "night"]


@dataclass(frozen=True)
class _MoodTheme:
    mood: WeatherMood
    bg_top: RGBColor
    bg_mid: RGBColor
    bg_bottom: RGBColor
    halo_primary: RGBColor
    halo_secondary: RGBColor
    accent: RGBColor
    icon_glow: RGBColor


_MOOD_THEMES: dict[WeatherMood, _MoodTheme] = {
    "sunny": _MoodTheme(
        mood="sunny",
        bg_top=(12, 16, 32),
        bg_mid=(24, 28, 52),
        bg_bottom=(11, 16, 34),
        halo_primary=(249, 115, 22),   # warm amber
        halo_secondary=(56, 189, 248),  # sky blue
        accent=(251, 146, 60),
        icon_glow=(251, 191, 36),
    ),
    "cloudy": _MoodTheme(
        mood="cloudy",
        bg_top=(10, 16, 30),
        bg_mid=(20, 30, 50),
        bg_bottom=(11, 18, 34),
        halo_primary=(100, 142, 196),
        halo_secondary=(56, 189, 248),
        accent=(125, 211, 252),
        icon_glow=(148, 190, 236),
    ),
    "rain": _MoodTheme(
        mood="rain",
        bg_top=(7, 13, 28),
        bg_mid=(13, 25, 48),
        bg_bottom=(9, 17, 34),
        halo_primary=(14, 165, 233),
        halo_secondary=(59, 130, 246),
        accent=(56, 189, 248),
        icon_glow=(56, 189, 248),
    ),
    "thunder": _MoodTheme(
        mood="thunder",
        bg_top=(13, 10, 32),
        bg_mid=(25, 20, 56),
        bg_bottom=(12, 12, 34),
        halo_primary=(139, 92, 246),
        halo_secondary=(245, 158, 11),
        accent=(167, 139, 250),
        icon_glow=(245, 158, 11),
    ),
    "snow": _MoodTheme(
        mood="snow",
        bg_top=(9, 17, 34),
        bg_mid=(18, 34, 62),
        bg_bottom=(11, 20, 40),
        halo_primary=(125, 211, 252),
        halo_secondary=(129, 140, 248),
        accent=(125, 211, 252),
        icon_glow=(186, 230, 253),
    ),
    "fog": _MoodTheme(
        mood="fog",
        bg_top=(14, 18, 28),
        bg_mid=(26, 32, 46),
        bg_bottom=(14, 19, 30),
        halo_primary=(148, 163, 184),
        halo_secondary=(100, 116, 139),
        accent=(186, 200, 218),
        icon_glow=(180, 194, 212),
    ),
    "night": _MoodTheme(
        mood="night",
        bg_top=(7, 9, 24),
        bg_mid=(16, 20, 46),
        bg_bottom=(9, 12, 30),
        halo_primary=(99, 102, 241),
        halo_secondary=(251, 191, 36),
        accent=(129, 140, 248),
        icon_glow=(251, 191, 36),
    ),
}


@dataclass(frozen=True)
class BadgeStyle:
    text: str
    bg: RGBAColor
    border: RGBAColor
    fg: RGBColor


@dataclass(frozen=True)
class _BentoItem:
    icon: str
    label: str
    value: str
    badge: BadgeStyle | None = None
    trend: Literal["up", "down", "flat"] | None = None
    gauge: tuple[Literal["humidity", "uv", "sun", "air"], float, bool] | None = None


def _s(value: float) -> int:
    return int(round(value * _SCALE))


def _fmt(value: object, suffix: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return f"{value}{suffix}"


def card_rows(data: WeatherData) -> list[tuple[str, str]]:
    """Build flat key/value summary rows for backward-compatible callers and tests."""
    day = data.get_current_daily_forecast()
    rows: list[tuple[str, str]] = []
    if day is not None:
        rows.append(("气温", f"{_fmt(day.temp_min)}~{_fmt(day.temp_max)}°C"))
        if day.text_day == day.text_night:
            rows.append(("全天", day.text_day))
        else:
            rows.append(("日间/夜间", f"{day.text_day} → {day.text_night}"))
    if data.now_humidity is not None:
        rows.append(("湿度", _fmt(data.now_humidity, "%")))
    wind = _wind_text(data)
    if wind:
        rows.append(("风况", wind))
    if day is not None and day.precip is not None:
        rows.append(("降水", format_precip_value(day.precip, day.precip_kind)))
    if day is not None and day.uv_index:
        rows.append(("紫外线", str(day.uv_index)))
    if day is not None and (day.sunrise or day.sunset):
        rows.append(("日出/日落", f"{day.sunrise or '—'} / {day.sunset or '—'}"))
    if (
        data.yesterday is not None
        and day is not None
        and data.yesterday.temp_max is not None
        and day.date.date() == data.local_update_date
        and data.yesterday.date.date() == data.local_update_date - timedelta(days=1)
    ):
        delta = day.temp_max - data.yesterday.temp_max
        rows.append(("比昨天", f"最高 {'+' if delta >= 0 else ''}{_fmt(round(delta, 1))}°"))
    if data.air_quality is not None:
        air = data.air_quality
        aqi_text = air.display_value or (_fmt(air.aqi) if air.aqi is not None else "")
        bits = [bit for bit in (aqi_text, air.category) if bit]
        if bits:
            rows.append(("空气质量", " · ".join(bits)))
    return rows


def _wind_text(data: WeatherData) -> str:
    head = " ".join(
        str(part)
        for part in (
            data.now_wind_dir,
            f"{data.now_wind_scale}级" if data.now_wind_scale else None,
        )
        if part
    )
    speed = f"{format_weather_number(data.now_wind_speed)}km/h" if data.now_wind_speed is not None else ""
    if (
        data.now_wind_gust is not None
        and data.now_wind_gust >= 28.0
        and data.now_wind_gust >= (data.now_wind_speed or 0.0) + 8.0
    ):
        gust_txt = f"阵风 {format_weather_number(data.now_wind_gust)}km/h"
        if head:
            return f"{head} · {gust_txt}"
        return f"{speed} · {gust_txt}" if speed else gust_txt
    if head and speed:
        return f"{head} · {speed}"
    return head or speed


def _source_label(source: str) -> str:
    return {
        "qweather": "和风天气",
        "caiyun": "彩云天气",
        "fusion": "和风天气 & 彩云天气",
    }.get(source, source)


def _source_pill_label(source: str) -> str:
    return {
        "qweather": "和风天气",
        "caiyun": "彩云天气",
        "fusion": "和风 & 彩云",
    }.get(source, source)


def _mood_for_icon(icon_code: str) -> WeatherMood:
    code = str(icon_code or "").strip()
    if code in {"150", "151", "152", "153"} or code.startswith("80"):
        return "night"
    if code in {"302", "303", "304"}:
        return "thunder"
    if code.startswith("3") or code == "399":
        return "rain"
    if code.startswith("4") or code in {"499", "901"}:
        return "snow"
    if code.startswith("5"):
        return "fog"
    if code in {"101", "104"}:
        return "cloudy"
    if code in {"100", "102", "103", "900"}:
        return "sunny"
    return "cloudy"


def _uv_badge(value: str | float) -> tuple[str, BadgeStyle]:
    try:
        index = float(value)
    except (TypeError, ValueError):
        return str(value), BadgeStyle("", _GLASS_PILL_BG, _GLASS_PILL_BORDER, _INK_SECONDARY)

    number = format_weather_number(index, 0)
    if index <= 2:
        return number, BadgeStyle("弱", (16, 78, 54, 185), (52, 211, 153, 140), (110, 231, 183))
    if index <= 5:
        return number, BadgeStyle("中等", (20, 56, 108, 185), (56, 189, 248, 140), (125, 211, 252))
    if index <= 7:
        return number, BadgeStyle("强", (92, 58, 14, 185), (251, 191, 36, 145), (253, 224, 71))
    if index <= 10:
        return number, BadgeStyle("很强", (104, 42, 16, 190), (251, 146, 60, 155), (253, 186, 116))
    return number, BadgeStyle("极强", (102, 22, 42, 195), (244, 63, 94, 165), (253, 164, 175))


def air_badge_style(category: str) -> BadgeStyle | None:
    text = category.strip()
    if not text:
        return None
    if "优" in text or "Good" in text:
        return BadgeStyle(text, (16, 78, 54, 185), (52, 211, 153, 145), (110, 231, 183))
    if "良" in text or "Moderate" in text:
        return BadgeStyle(text, (92, 68, 16, 185), (250, 204, 21, 145), (253, 224, 71))
    if "重度" in text or "严重" in text or "Hazardous" in text or "Very Unhealthy" in text:
        return BadgeStyle(text, (76, 29, 108, 195), (192, 132, 252, 165), (233, 213, 255))
    if "轻度" in text or "Sensitive" in text:
        return BadgeStyle(text, (104, 42, 16, 190), (251, 146, 60, 155), (253, 186, 116))
    if "中度" in text or "Unhealthy" in text:
        return BadgeStyle(text, (102, 22, 42, 195), (244, 63, 94, 165), (253, 164, 175))
    return BadgeStyle(text, _GLASS_PILL_BG, _GLASS_PILL_BORDER, _INK_SECONDARY)


def _alert_colors(level: str) -> tuple[RGBAColor, RGBAColor, RGBColor, RGBColor, RGBColor, RGBColor]:
    """Return (bg_rgba, border_rgba, accent_bar, pill_bg, text_fg, pill_fg) for an alert level."""
    normalized = normalize_warning_level(level)
    if normalized in {"红色", "极端", "严重"}:
        return (
            (84, 20, 32, 185),
            (244, 63, 94, 130),
            (244, 63, 94),
            (225, 29, 72),
            (254, 226, 226),
            (255, 255, 255),
        )
    if normalized == "橙色":
        return (
            (78, 36, 14, 185),
            (249, 115, 22, 130),
            (249, 115, 22),
            (234, 88, 12),
            (255, 237, 213),
            (255, 255, 255),
        )
    if normalized in {"黄色", "中等"}:
        return (
            (74, 54, 12, 180),
            (250, 204, 21, 130),
            (250, 204, 21),
            (250, 204, 21),
            (254, 249, 195),
            (24, 24, 27),
        )
    if normalized in {"蓝色", "轻微"}:
        return (
            (18, 46, 92, 185),
            (56, 189, 248, 125),
            (56, 189, 248),
            (37, 99, 235),
            (224, 242, 254),
            (255, 255, 255),
        )
    return (
        (36, 48, 68, 175),
        (148, 163, 184, 100),
        (148, 163, 184),
        (71, 85, 105),
        (226, 232, 240),
        (255, 255, 255),
    )


def _parse_hhmm_minutes(text: str | None) -> int | None:
    if not text:
        return None
    parts = text.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _bento_items(data: WeatherData) -> list[_BentoItem]:
    day = data.get_current_daily_forecast()
    items: list[_BentoItem] = []

    if day is not None:
        if day.text_day == day.text_night:
            items.append(_BentoItem(icon="daynight", label="全天天气", value=day.text_day))
        else:
            items.append(
                _BentoItem(icon="daynight", label="日间 / 夜间", value=f"{day.text_day} → {day.text_night}")
            )

    if data.now_humidity is not None:
        hum_ratio = max(0.0, min(1.0, float(data.now_humidity) / 100.0))
        items.append(
            _BentoItem(
                icon="humidity",
                label="湿度",
                value=f"{data.now_humidity}%",
                gauge=("humidity", hum_ratio, True),
            )
        )

    wind = _wind_text(data)
    if wind:
        items.append(_BentoItem(icon="wind", label="风况", value=wind))

    if day is not None and day.precip is not None:
        items.append(
            _BentoItem(icon="precip", label="降水", value=format_precip_value(day.precip, day.precip_kind))
        )

    uv_source: str | float | None = (
        day.uv_index if (day is not None and day.uv_index not in (None, "")) else data.now_uv_index
    )
    if uv_source is not None:
        uv_val, uv_badge = _uv_badge(uv_source)
        uv_gauge: tuple[Literal["humidity", "uv", "sun", "air"], float, bool] | None = None
        try:
            uv_ratio = max(0.0, min(1.0, float(uv_source) / 12.0))
            uv_gauge = ("uv", uv_ratio, True)
        except (TypeError, ValueError):
            uv_gauge = None
        items.append(
            _BentoItem(
                icon="uv",
                label="紫外线",
                value=uv_val,
                badge=uv_badge if uv_badge.text else None,
                gauge=uv_gauge,
            )
        )

    if day is not None and (day.sunrise or day.sunset):
        sun_gauge: tuple[Literal["humidity", "uv", "sun", "air"], float, bool] | None = None
        sr_m = _parse_hhmm_minutes(day.sunrise)
        ss_m = _parse_hhmm_minutes(day.sunset)
        if sr_m is not None and ss_m is not None and ss_m > sr_m:
            now_m = data.update_time.hour * 60 + data.update_time.minute
            is_day = sr_m <= now_m <= ss_m
            ratio = max(0.0, min(1.0, (now_m - sr_m) / float(ss_m - sr_m)))
            sun_gauge = ("sun", ratio, is_day)
        items.append(
            _BentoItem(
                icon="sun",
                label="日出 / 日落",
                value=f"{day.sunrise or '—'} / {day.sunset or '—'}",
                gauge=sun_gauge,
            )
        )

    if data.air_quality is not None:
        air = data.air_quality
        aqi_str = air.display_value
        value = f"AQI {aqi_str}" if aqi_str else (air.category or "")
        badge = air_badge_style(air.category) if aqi_str and air.category else None
        air_gauge: tuple[Literal["humidity", "uv", "sun", "air"], float, bool] | None = None
        if air.aqi is not None:
            air_gauge = ("air", max(0.0, min(1.0, float(air.aqi) / 300.0)), True)
        if value:
            items.append(_BentoItem(icon="air", label="空气质量", value=value, badge=badge, gauge=air_gauge))

    if (
        data.yesterday is not None
        and day is not None
        and data.yesterday.temp_max is not None
        and day.date.date() == data.local_update_date
        and data.yesterday.date.date() == data.local_update_date - timedelta(days=1)
    ):
        delta = round(day.temp_max - data.yesterday.temp_max, 1)
        if delta == 0:
            items.append(_BentoItem(icon="trend", label="比昨天", value="最高持平", trend="flat"))
        else:
            val_text = f"最高 {'+' if delta > 0 else ''}{_fmt(delta)}°"
            items.append(
                _BentoItem(
                    icon="trend",
                    label="比昨天",
                    value=val_text,
                    trend="up" if delta > 0 else "down",
                )
            )

    return items


# --- Text layout & typography helpers (backed by chart_canvas per-glyph fallback) ---


def _measure_size(text: str, size: float, *, bold: bool = False) -> tuple[int, int]:
    return cc.measure_text(text, size, bold=bold)


def _draw_text_top(
    canvas: Image.Image,
    x: float,
    y: float,
    text: str,
    size: float,
    color: RGBColor | RGBAColor,
    *,
    bold: bool = False,
) -> tuple[int, int]:
    return cc.draw_text(canvas, x, y, text, size, color, bold=bold, anchor="lt")


def _draw_text_centered(
    canvas: Image.Image,
    box: tuple[float, float, float, float],
    text: str,
    size: float,
    color: RGBColor | RGBAColor,
    *,
    bold: bool = False,
) -> None:
    cx = (box[0] + box[2]) / 2.0
    cy = (box[1] + box[3]) / 2.0
    _ = cc.draw_text(canvas, cx, cy, text, size, color, bold=bold, anchor="mm")


def _wrapped_lines(
    text: str,
    size: float,
    max_width: int,
    *,
    bold: bool = False,
) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines() or [""]:
        current = ""
        for char in paragraph:
            candidate = current + char
            if current and _measure_size(candidate, size, bold=bold)[0] > max_width:
                lines.append(current)
                current = char
            else:
                current = candidate
        if current:
            lines.append(current)
    return lines


def _clamp_lines(
    lines: Iterable[str],
    size: float,
    max_width: int,
    max_lines: int,
    *,
    bold: bool = False,
) -> list[str]:
    result = list(lines)
    if len(result) <= max_lines:
        return result
    kept = result[:max_lines]
    tail = kept[-1]
    while tail and _measure_size(f"{tail}…", size, bold=bold)[0] > max_width:
        tail = tail[:-1]
    kept[-1] = f"{tail}…" if tail else "…"
    return kept


def _summary_lines(data: WeatherData) -> list[str]:
    lines = display_summary_lines(data.summary)
    if lines:
        return lines
    raw = (data.summary or "").strip()
    return [line.strip() for line in raw.splitlines() if line.strip()] if raw else []


# --- Backdrop, gradient, halo & vector icon drawing (2x canvas) ---


@lru_cache(maxsize=12)
def _cached_mood_backdrop_small(mood: WeatherMood) -> Image.Image:
    """Pre-compute the low-frequency atmospheric backdrop once per weather mood."""
    theme = _MOOD_THEMES[mood]
    bw, bh = 500, 620
    yy = np.linspace(0.0, 1.0, bh, dtype=np.float32)[:, None, None]
    c_top = np.array(theme.bg_top, dtype=np.float32)[None, None, :]
    c_mid = np.array(theme.bg_mid, dtype=np.float32)[None, None, :]
    c_bot = np.array(theme.bg_bottom, dtype=np.float32)[None, None, :]

    upper_t = np.clip(yy * 2.0, 0.0, 1.0)
    lower_t = np.clip((yy - 0.5) * 2.0, 0.0, 1.0)
    rgb = np.where(
        yy <= 0.5,
        c_top * (1.0 - upper_t) + c_mid * upper_t,
        c_mid * (1.0 - lower_t) + c_bot * lower_t,
    )
    rgb = np.broadcast_to(rgb, (bh, bw, 3)).copy()

    grid_y, grid_x = np.ogrid[0:bh, 0:bw]
    halos = (
        (0.84, 0.16, 0.56, theme.halo_primary, 118),
        (0.16, 0.36, 0.52, theme.halo_secondary, 78),
        (0.55, 0.88, 0.52, theme.halo_primary, 42),
    )
    for cx_f, cy_f, rad_f, col, max_alpha in halos:
        cx = cx_f * bw
        cy = cy_f * bh
        rad = max(1.0, rad_f * max(bw, bh))
        dist = np.sqrt((grid_x - cx) ** 2 + (grid_y - cy) ** 2)
        norm = np.clip(1.0 - dist / rad, 0.0, 1.0)
        strength = (np.power(norm, 2.0) * (max_alpha / 255.0))[..., None]
        col_arr = np.array(col, dtype=np.float32)[None, None, :]
        rgb = rgb * (1.0 - strength) + col_arr * strength

    nx = (grid_x / max(1, bw - 1) - 0.5) * 2.0
    ny = (grid_y / max(1, bh - 1) - 0.5) * 2.0
    vignette = 1.0 - np.clip((nx ** 2 + ny ** 2) - 0.45, 0.0, 1.2) * 0.14
    rgb *= vignette[..., None]

    rng = np.random.default_rng(7)
    noise = rng.uniform(-0.85, 0.85, size=(bh, bw, 3)).astype(np.float32)
    rgb = np.clip(rgb + noise, 0.0, 255.0).astype(np.uint8)
    alpha = np.full((bh, bw, 1), 255, dtype=np.uint8)
    return Image.fromarray(np.concatenate([rgb, alpha], axis=2), mode="RGBA")


def _create_card_backdrop(width: int, height: int, theme: _MoodTheme) -> Image.Image:
    """Create a deep atmospheric gradient backdrop with cached mood orbs."""
    # Backdrop is strictly low-frequency atmospheric gradients + subtle dither;
    # BILINEAR upscale is visually indistinguishable from BICUBIC at ~2.5x speed.
    return _cached_mood_backdrop_small(theme.mood).resize((width, height), Image.Resampling.BILINEAR)


@lru_cache(maxsize=16)
def _cached_card_scene(
    mood: WeatherMood,
    canvas_w: int,
    canvas_h: int,
    panel_x0: int,
    panel_y0: int,
    panel_w: int,
    panel_h: int,
    panel_radius: float,
) -> Image.Image:
    """Pre-composite backdrop + shadow + main frosted-glass panel per (mood, geometry)."""
    theme = _MOOD_THEMES[mood]
    canvas = _create_card_backdrop(canvas_w, canvas_h, theme)
    cc.draw_glass_panel(
        canvas,
        (float(panel_x0), float(panel_y0), float(panel_x0 + panel_w), float(panel_y0 + panel_h)),
        radius=panel_radius,
        tint=_GLASS_PANEL_TINT,
        blur_radius=24,
        border_color=_GLASS_PANEL_BORDER,
        top_highlight=_GLASS_PANEL_HIGHLIGHT,
        shadow=True,
    )
    return canvas


def _draw_bento_micro_gauge(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    kind: Literal["humidity", "uv", "sun", "air"],
    ratio: float,
    active: bool,
) -> None:
    """Render a sleek 5px Apple-Weather-grade micro gauge bar at the bottom of a Bento tile."""
    x0, y0, x1, y1 = box
    w = x1 - x0
    h = max(4, y1 - y0)
    if w < _s(40):
        return
    cy = (y0 + y1) / 2.0
    r = max(0.0, min(1.0, ratio))
    with cc.alpha_overlay(canvas, (x0, y0, x1, y1)) as (draw, ox, oy):
        draw.rounded_rectangle((x0 - ox, y0 - oy, x1 - ox, y1 - oy), radius=h // 2, fill=(255, 255, 255, 26))

    if kind == "humidity":
        fill_w = max(h, int(round(w * r)))
        stops: tuple[RGBColor, ...] = ((56, 189, 248), (125, 211, 252))
        _draw_linear_gradient_bar(canvas, (x0, y0, x0 + fill_w, y1), stops)
        cc.draw_glow_dot(canvas, x0 + fill_w - h / 2.0, cy, 3.0, (125, 211, 252), halo_alpha=75)
    elif kind == "uv":
        uv_stops: tuple[RGBColor, ...] = (
            (52, 211, 153),
            (56, 189, 248),
            (250, 204, 21),
            (251, 146, 60),
            (244, 63, 94),
        )
        _draw_linear_gradient_bar(canvas, (x0, y0, x1, y1), uv_stops)
        dot_x = x0 + h / 2.0 + r * max(0.0, w - h)
        cc.draw_glow_dot(canvas, dot_x, cy, 3.4, cc.sample_gradient(uv_stops, r), halo_alpha=95)
    elif kind == "air":
        air_stops: tuple[RGBColor, ...] = (
            (52, 211, 153),
            (250, 204, 21),
            (251, 146, 60),
            (244, 63, 94),
            (192, 132, 252),
        )
        _draw_linear_gradient_bar(canvas, (x0, y0, x1, y1), air_stops)
        dot_x = x0 + h / 2.0 + r * max(0.0, w - h)
        cc.draw_glow_dot(canvas, dot_x, cy, 3.4, cc.sample_gradient(air_stops, r), halo_alpha=95)
    else:  # sun daylight progress
        if active:
            fill_w = max(h, int(round(w * r)))
            sun_stops: tuple[RGBColor, ...] = ((251, 191, 36), (249, 115, 22))
            _draw_linear_gradient_bar(canvas, (x0, y0, x0 + fill_w, y1), sun_stops)
            dot_x = x0 + h / 2.0 + r * max(0.0, w - h)
            cc.draw_glow_dot(canvas, dot_x, cy, 3.6, (253, 224, 71), halo_alpha=110)
        else:
            # Nighttime subtle indigo shimmer track
            _draw_linear_gradient_bar(canvas, (x0, y0, x1, y1), ((30, 41, 78), (51, 65, 110)))
            dot_x = x0 + h / 2.0 + (0.0 if r <= 0.0 else 1.0) * max(0.0, w - h)
            cc.draw_glow_dot(canvas, dot_x, cy, 3.0, (129, 140, 248), halo_alpha=85)


def _apply_radial_halo(
    target: Image.Image,
    center: tuple[float, float],
    radius: float,
    color: RGBColor,
    max_alpha: int,
) -> None:
    """Composite a smooth radial glow onto ``target`` using NumPy."""
    w, h = target.size
    cx, cy = center
    x0 = max(0, int(cx - radius))
    y0 = max(0, int(cy - radius))
    x1 = min(w, int(cx + radius) + 1)
    y1 = min(h, int(cy + radius) + 1)
    if x1 <= x0 or y1 <= y0:
        return

    yy, xx = np.ogrid[y0:y1, x0:x1]
    dist_sq = (xx - cx) ** 2 + (yy - cy) ** 2
    norm = np.clip(1.0 - np.sqrt(dist_sq) / max(radius, 1.0), 0.0, 1.0)
    alpha = (np.power(norm, 2.0) * max_alpha).astype(np.uint8)

    overlay = np.zeros((y1 - y0, x1 - x0, 4), dtype=np.uint8)
    overlay[..., 0] = color[0]
    overlay[..., 1] = color[1]
    overlay[..., 2] = color[2]
    overlay[..., 3] = alpha

    patch = Image.fromarray(overlay, mode="RGBA")
    target.alpha_composite(patch, dest=(x0, y0))


def _draw_linear_gradient_bar(
    target: Image.Image,
    box: tuple[int, int, int, int],
    stops: tuple[RGBColor, ...],
) -> None:
    """Draw a smooth multi-stop horizontal rounded gradient bar."""
    x0, y0, x1, y1 = box
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)
    ts = np.linspace(0.0, 1.0, w, dtype=np.float32)
    stop_arr = np.array(stops, dtype=np.float32)
    if len(stops) == 1:
        rgb_row = np.broadcast_to(stop_arr, (w, 3))
    else:
        scaled = ts * (len(stops) - 1)
        idx = np.minimum(len(stops) - 2, scaled.astype(np.int32))
        frac = (scaled - idx)[:, None]
        rgb_row = stop_arr[idx] * (1.0 - frac) + stop_arr[idx + 1] * frac

    rgb = np.broadcast_to(rgb_row[None, :, :], (h, w, 3)).clip(0, 255).astype(np.uint8)
    alpha = np.full((h, w, 1), 255, dtype=np.uint8)
    rgba = np.concatenate([rgb, alpha], axis=2)

    bar_img = Image.fromarray(rgba, mode="RGBA")
    mask = cc.rounded_mask((w, h), radius=h // 2)
    bar_img.putalpha(mask)
    target.alpha_composite(bar_img, dest=(x0, y0))


def _draw_glass_box(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    *,
    radius: int,
    fill: RGBAColor,
    border: RGBAColor,
    border_width: int = 2,
    top_highlight: RGBAColor | None = None,
) -> None:
    """Draw a crisp translucent frosted box onto ``canvas``."""
    x0, y0, x1, y1 = box
    w = max(2, x1 - x0)
    h = max(2, y1 - y0)
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    ld.rounded_rectangle(
        (0, 0, w - 1, h - 1),
        radius=min(radius, w // 2, h // 2),
        fill=fill,
        outline=border,
        width=max(1, border_width),
    )
    if top_highlight is not None and w > radius * 2 + 10:
        hl_w = w - 2 * radius
        hl_xs = np.linspace(-1.0, 1.0, max(1, hl_w), dtype=np.float32)
        fade = np.power(np.clip(1.0 - hl_xs ** 2, 0.0, 1.0), 0.7)
        hl_arr = np.zeros((max(2, _s(1.2)), hl_w, 4), dtype=np.uint8)
        hl_arr[..., 0] = top_highlight[0]
        hl_arr[..., 1] = top_highlight[1]
        hl_arr[..., 2] = top_highlight[2]
        hl_arr[..., 3] = (fade * top_highlight[3]).astype(np.uint8)[None, :]
        layer.alpha_composite(Image.fromarray(hl_arr, mode="RGBA"), dest=(radius, 1))
    canvas.alpha_composite(layer, dest=(x0, y0))


def _draw_cloud_shape(
    canvas: Image.Image,
    bbox: tuple[int, int, int, int],
    top_color: RGBColor,
    bottom_color: RGBColor,
) -> None:
    """Draw a smooth multi-lobe cloud with a crisp vertical linear gradient."""
    x0, y0, x1, y1 = bbox
    w = max(4, x1 - x0)
    h = max(4, y1 - y0)

    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)

    base_r = int(h * 0.27)
    base_y1 = int(h * 0.96)
    base_y0 = base_y1 - 2 * base_r
    md.rounded_rectangle((int(w * 0.06), base_y0, int(w * 0.94), base_y1), radius=base_r, fill=255)

    lr = int(w * 0.22)
    lc = (int(w * 0.28), int(h * 0.56))
    md.ellipse((lc[0] - lr, lc[1] - lr, lc[0] + lr, lc[1] + lr), fill=255)

    cr = int(w * 0.29)
    cc_pt = (int(w * 0.52), int(h * 0.42))
    md.ellipse((cc_pt[0] - cr, cc_pt[1] - cr, cc_pt[0] + cr, cc_pt[1] + cr), fill=255)

    rr = int(w * 0.21)
    rc = (int(w * 0.74), int(h * 0.59))
    md.ellipse((rc[0] - rr, rc[1] - rr, rc[0] + rr, rc[1] + rr), fill=255)

    t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    c0 = np.array(top_color, dtype=np.float32)[None, None, :]
    c1 = np.array(bottom_color, dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - t) + c1 * t), (h, w, 3)).clip(0, 255).astype(np.uint8)
    rgba = np.dstack([rgb, np.array(mask, dtype=np.uint8)])
    canvas.alpha_composite(Image.fromarray(rgba, mode="RGBA"), dest=(x0, y0))


def _draw_sun_orb(
    canvas: Image.Image,
    center: tuple[float, float],
    radius: float,
    *,
    with_rays: bool,
    top_color: RGBColor = (254, 215, 102),
    bottom_color: RGBColor = (249, 115, 22),
) -> None:
    cx, cy = center
    if with_rays:
        draw = ImageDraw.Draw(canvas)
        ray_inner = radius * 1.24
        ray_outer = radius * 1.56
        ray_width = max(4, int(radius * 0.14))
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            p0 = (cx + math.cos(rad) * ray_inner, cy + math.sin(rad) * ray_inner)
            p1 = (cx + math.cos(rad) * ray_outer, cy + math.sin(rad) * ray_outer)
            _draw_rounded_segment(draw, p0, p1, ray_width, (253, 186, 62, 235))

    d = max(4, int(round(radius * 2)))
    mask = Image.new("L", (d, d), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, d - 1, d - 1), fill=255)
    t = np.linspace(0.0, 1.0, d, dtype=np.float32)[:, None, None]
    c0 = np.array(top_color, dtype=np.float32)[None, None, :]
    c1 = np.array(bottom_color, dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - t) + c1 * t), (d, d, 3)).clip(0, 255).astype(np.uint8)
    orb = Image.fromarray(np.dstack([rgb, np.array(mask, dtype=np.uint8)]), mode="RGBA")
    canvas.alpha_composite(orb, dest=(int(round(cx - radius)), int(round(cy - radius))))


def _draw_crescent_moon(
    canvas: Image.Image,
    center: tuple[float, float],
    radius: float,
) -> None:
    d = max(8, int(round(radius * 2)))
    mask = Image.new("L", (d, d), 0)
    md = ImageDraw.Draw(mask)
    md.ellipse((0, 0, d - 1, d - 1), fill=255)
    cut_dx = int(radius * 0.56)
    cut_dy = int(-radius * 0.34)
    cut_r = int(radius * 0.86)
    cx = d // 2 + cut_dx
    cy = d // 2 + cut_dy
    md.ellipse((cx - cut_r, cy - cut_r, cx + cut_r, cy + cut_r), fill=0)

    t = np.linspace(0.0, 1.0, d, dtype=np.float32)[:, None, None]
    c0 = np.array((224, 231, 255), dtype=np.float32)[None, None, :]
    c1 = np.array((129, 140, 248), dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - t) + c1 * t), (d, d, 3)).clip(0, 255).astype(np.uint8)
    moon = Image.fromarray(np.dstack([rgb, np.array(mask, dtype=np.uint8)]), mode="RGBA")
    canvas.alpha_composite(moon, dest=(int(round(center[0] - radius)), int(round(center[1] - radius))))

    draw = ImageDraw.Draw(canvas)
    for sx, sy, sr in (
        (center[0] + radius * 0.72, center[1] - radius * 0.55, radius * 0.22),
        (center[0] + radius * 0.92, center[1] + radius * 0.12, radius * 0.14),
    ):
        pts = [
            (sx, sy - sr),
            (sx + sr * 0.28, sy - sr * 0.28),
            (sx + sr, sy),
            (sx + sr * 0.28, sy + sr * 0.28),
            (sx, sy + sr),
            (sx - sr * 0.28, sy + sr * 0.28),
            (sx - sr, sy),
            (sx - sr * 0.28, sy - sr * 0.28),
        ]
        draw.polygon(pts, fill=(253, 224, 71, 245))


def _draw_rounded_segment(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    width: int,
    fill: RGBColor | RGBAColor,
) -> None:
    draw.line([p0, p1], fill=fill, width=width)
    r = width / 2.0
    for px, py in (p0, p1):
        draw.ellipse((px - r, py - r, px + r, py + r), fill=fill)


def _draw_hero_weather_icon(
    target: Image.Image,
    box: tuple[int, int, int, int],
    icon_code: str,
    theme: _MoodTheme,
) -> None:
    """Draw a luminous 2x vector weather illustration tuned for dark frosted glass."""
    x0, y0, x1, y1 = box
    w = x1 - x0
    h = y1 - y0
    icon_canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    _apply_radial_halo(icon_canvas, (w * 0.52, h * 0.48), w * 0.48, theme.icon_glow, 72)
    draw = ImageDraw.Draw(icon_canvas)
    code = str(icon_code or "").strip()

    if code in {"100", "900"}:
        _draw_sun_orb(icon_canvas, (w * 0.50, h * 0.50), w * 0.23, with_rays=True)
    elif code in {"150", "800", "801", "802", "803", "804", "805", "806", "807"}:
        _draw_crescent_moon(icon_canvas, (w * 0.48, h * 0.50), w * 0.28)
    elif code in {"151", "152", "153"}:
        _draw_crescent_moon(icon_canvas, (w * 0.65, h * 0.34), w * 0.17)
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.14), int(h * 0.26), int(w * 0.84), int(h * 0.74)),
            (241, 245, 249),
            (186, 206, 236),
        )
    elif code in {"101", "102", "103"}:
        _draw_sun_orb(icon_canvas, (w * 0.68, h * 0.34), w * 0.16, with_rays=True)
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.12), int(h * 0.28), int(w * 0.84), int(h * 0.76)),
            (248, 250, 252),
            (196, 214, 240),
        )
    elif code == "104":
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.24), int(h * 0.18), int(w * 0.88), int(h * 0.62)),
            (203, 213, 225),
            (148, 163, 184),
        )
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.10), int(h * 0.30), int(w * 0.82), int(h * 0.78)),
            (241, 245, 249),
            (184, 204, 230),
        )
    elif theme.mood == "thunder":
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.12), int(h * 0.16), int(w * 0.88), int(h * 0.64)),
            (226, 232, 248),
            (148, 164, 212),
        )
        bolt = [
            (w * 0.54, h * 0.56),
            (w * 0.43, h * 0.73),
            (w * 0.52, h * 0.73),
            (w * 0.44, h * 0.90),
            (w * 0.62, h * 0.69),
            (w * 0.52, h * 0.69),
        ]
        draw.polygon(bolt, fill=(250, 204, 21, 255))
        _draw_rounded_segment(draw, (w * 0.30, h * 0.69), (w * 0.25, h * 0.81), _s(5), (56, 189, 248, 240))
        _draw_rounded_segment(draw, (w * 0.69, h * 0.69), (w * 0.64, h * 0.81), _s(5), (56, 189, 248, 240))
    elif theme.mood == "rain":
        _draw_sun_orb(
            icon_canvas,
            (w * 0.69, h * 0.31),
            w * 0.10,
            with_rays=False,
            top_color=(125, 211, 252),
            bottom_color=(56, 189, 248),
        )
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.12), int(h * 0.18), int(w * 0.88), int(h * 0.66)),
            (241, 245, 249),
            (178, 206, 244),
        )
        drops = (
            ((w * 0.34, h * 0.70), (w * 0.29, h * 0.83)),
            ((w * 0.50, h * 0.70), (w * 0.44, h * 0.88)),
            ((w * 0.66, h * 0.70), (w * 0.61, h * 0.83)),
        )
        for p0, p1 in drops:
            _draw_rounded_segment(draw, p0, p1, _s(6), (56, 189, 248, 250))
    elif theme.mood == "snow":
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.12), int(h * 0.18), int(w * 0.88), int(h * 0.64)),
            (241, 248, 255),
            (190, 218, 248),
        )
        for cx, cy, sr in ((w * 0.32, h * 0.77, w * 0.055), (w * 0.51, h * 0.83, w * 0.065), (w * 0.69, h * 0.77, w * 0.055)):
            for deg in (0, 60, 120):
                rad = math.radians(deg)
                dx = math.cos(rad) * sr
                dy = math.sin(rad) * sr
                _draw_rounded_segment(draw, (cx - dx, cy - dy), (cx + dx, cy + dy), _s(2.4), (186, 230, 253, 250))
    elif theme.mood == "fog":
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.14), int(h * 0.18), int(w * 0.86), int(h * 0.58)),
            (226, 232, 240),
            (168, 180, 198),
        )
        for y_frac, x0_f, x1_f in ((0.66, 0.18, 0.78), (0.76, 0.25, 0.85), (0.86, 0.20, 0.72)):
            _draw_rounded_segment(
                draw,
                (w * x0_f, h * y_frac),
                (w * x1_f, h * y_frac),
                _s(5),
                (176, 190, 210, 230),
            )
    else:
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.14), int(h * 0.24), int(w * 0.86), int(h * 0.72)),
            (241, 245, 249),
            (184, 206, 236),
        )

    target.alpha_composite(icon_canvas, dest=(x0, y0))


# --- Small UI & Bento vector icons (2x anti-aliased) ---


def _draw_pin_icon(draw: ImageDraw.ImageDraw, cx: float, cy: float, size: float, color: RGBColor) -> None:
    r = size * 0.34
    head_cy = cy - size * 0.12
    tip_y = cy + size * 0.44
    draw.polygon(
        [(cx - r * 0.88, head_cy + r * 0.35), (cx + r * 0.88, head_cy + r * 0.35), (cx, tip_y)],
        fill=color,
    )
    draw.ellipse((cx - r, head_cy - r, cx + r, head_cy + r), fill=color)
    inner_r = r * 0.42
    draw.ellipse((cx - inner_r, head_cy - inner_r, cx + inner_r, head_cy + inner_r), fill=_CARD_CORE_BG)


def _draw_droplet_icon(draw: ImageDraw.ImageDraw, cx: float, cy: float, size: float, color: RGBColor) -> None:
    r = size * 0.28
    top = (cx, cy - size * 0.40)
    base_cy = cy + size * 0.14
    draw.polygon([top, (cx - r * 0.96, base_cy), (cx + r * 0.96, base_cy)], fill=color)
    draw.ellipse((cx - r, base_cy - r, cx + r, base_cy + r), fill=color)
    # Subtle specular inner highlight arc instead of solid light-tile cutout
    hr = r * 0.56
    draw.arc(
        (cx - hr, base_cy - hr, cx + hr, base_cy + hr),
        start=135,
        end=215,
        fill=(255, 255, 255, 180),
        width=max(2, int(round(size * 0.08))),
    )


def _draw_info_spark_icon(draw: ImageDraw.ImageDraw, cx: float, cy: float, size: float, color: RGBColor) -> None:
    r = size * 0.38
    stroke = max(2, int(round(size * 0.10)))
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=color, width=stroke)
    dot_r = max(2, int(round(size * 0.07)))
    draw.ellipse((cx - dot_r, cy - r * 0.45 - dot_r, cx + dot_r, cy - r * 0.45 + dot_r), fill=color)
    _draw_rounded_segment(draw, (cx, cy - r * 0.05), (cx, cy + r * 0.48), stroke, color)


def _draw_inline_arrow(
    draw: ImageDraw.ImageDraw,
    x0: float,
    cy: float,
    length: float,
    color: RGBColor,
    stroke: int,
) -> None:
    x1 = x0 + length
    head = length * 0.34
    _draw_rounded_segment(draw, (x0, cy), (x1, cy), stroke, color)
    _draw_rounded_segment(draw, (x1 - head, cy - head * 0.85), (x1, cy), stroke, color)
    _draw_rounded_segment(draw, (x1 - head, cy + head * 0.85), (x1, cy), stroke, color)


def _draw_bento_icon(
    draw: ImageDraw.ImageDraw,
    kind: str,
    cx: float,
    cy: float,
    size: float,
    color: RGBColor,
) -> None:
    stroke = max(2, int(round(size * 0.10)))
    r = size * 0.36
    if kind == "daynight":
        draw.arc((cx - r * 1.05, cy - r * 0.95, cx + r * 0.25, cy + r * 0.35), start=0, end=360, fill=color, width=stroke)
        _draw_rounded_segment(draw, (cx - r * 0.85, cy + r * 0.82), (cx + r * 0.85, cy - r * 0.82), stroke, color)
        draw.arc((cx - r * 0.15, cy - r * 0.10, cx + r * 1.05, cy + r * 1.05), start=30, end=250, fill=color, width=stroke)
    elif kind == "humidity":
        _draw_droplet_icon(draw, cx, cy, size, (56, 189, 248))
    elif kind == "wind":
        _draw_rounded_segment(draw, (cx - r * 1.10, cy - r * 0.45), (cx + r * 0.78, cy - r * 0.45), stroke, color)
        _draw_rounded_segment(draw, (cx - r * 1.10, cy), (cx + r * 1.10, cy), stroke, color)
        _draw_rounded_segment(draw, (cx - r * 0.72, cy + r * 0.45), (cx + r * 0.62, cy + r * 0.45), stroke, color)
    elif kind == "precip":
        draw.arc((cx - r * 1.15, cy - r * 0.75, cx + r * 0.15, cy + r * 0.45), start=120, end=330, fill=color, width=stroke)
        draw.arc((cx - r * 0.55, cy - r * 1.05, cx + r * 0.65, cy + r * 0.15), start=185, end=355, fill=color, width=stroke)
        draw.arc((cx + r * 0.05, cy - r * 0.65, cx + r * 1.15, cy + r * 0.45), start=240, end=65, fill=color, width=stroke)
        _draw_rounded_segment(draw, (cx - r * 0.75, cy + r * 0.36), (cx + r * 0.75, cy + r * 0.36), stroke, color)
        _draw_rounded_segment(draw, (cx - r * 0.35, cy + r * 0.68), (cx - r * 0.52, cy + r * 1.02), stroke, (56, 189, 248))
        _draw_rounded_segment(draw, (cx + r * 0.32, cy + r * 0.68), (cx + r * 0.15, cy + r * 1.02), stroke, (56, 189, 248))
    elif kind == "uv":
        draw.ellipse((cx - r * 0.52, cy - r * 0.52, cx + r * 0.52, cy + r * 0.52), outline=color, width=stroke)
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            p0 = (cx + math.cos(rad) * r * 0.80, cy + math.sin(rad) * r * 0.80)
            p1 = (cx + math.cos(rad) * r * 1.14, cy + math.sin(rad) * r * 1.14)
            _draw_rounded_segment(draw, p0, p1, stroke, color)
    elif kind == "sun":
        _draw_rounded_segment(draw, (cx - r * 1.15, cy + r * 0.38), (cx + r * 1.15, cy + r * 0.38), stroke, color)
        draw.arc((cx - r * 0.76, cy - r * 0.38, cx + r * 0.76, cy + r * 1.14), start=180, end=360, fill=color, width=stroke)
        _draw_rounded_segment(draw, (cx, cy - r * 0.92), (cx, cy - r * 0.58), stroke, color)
    elif kind == "air":
        draw.arc((cx - r * 0.95, cy - r * 0.95, cx + r * 1.15, cy + r * 1.15), start=180, end=275, fill=color, width=stroke)
        draw.arc((cx - r * 1.15, cy - r * 1.15, cx + r * 0.95, cy + r * 0.95), start=0, end=95, fill=color, width=stroke)
        _draw_rounded_segment(draw, (cx - r * 0.82, cy + r * 0.82), (cx + r * 0.68, cy - r * 0.68), stroke, color)
    else:
        _draw_rounded_segment(draw, (cx - r * 0.52, cy + r * 0.72), (cx - r * 0.52, cy - r * 0.12), stroke + 1, color)
        _draw_rounded_segment(draw, (cx + r * 0.45, cy + r * 0.72), (cx + r * 0.45, cy - r * 0.72), stroke + 1, color)
        _draw_rounded_segment(draw, (cx - r * 1.05, cy + r * 0.75), (cx + r * 1.05, cy + r * 0.75), stroke, color)


def _draw_trend_arrow(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    size: float,
    trend: Literal["up", "down", "flat"],
) -> None:
    stroke = max(2, int(round(size * 0.14)))
    if trend == "flat":
        _draw_rounded_segment(draw, (cx - size * 0.4, cy), (cx + size * 0.4, cy), stroke, _INK_MUTED)
        return
    if trend == "up":
        color: RGBColor = (251, 146, 60)
        p0 = (cx - size * 0.45, cy + size * 0.28)
        p1 = (cx - size * 0.08, cy - size * 0.05)
        p2 = (cx + size * 0.10, cy + size * 0.12)
        p3 = (cx + size * 0.45, cy - size * 0.26)
        _draw_rounded_segment(draw, p0, p1, stroke, color)
        _draw_rounded_segment(draw, p1, p2, stroke, color)
        _draw_rounded_segment(draw, p2, p3, stroke, color)
        _draw_rounded_segment(draw, (p3[0] - size * 0.26, p3[1]), p3, stroke, color)
        _draw_rounded_segment(draw, (p3[0], p3[1] + size * 0.26), p3, stroke, color)
    else:
        color = (56, 189, 248)
        p0 = (cx - size * 0.45, cy - size * 0.26)
        p1 = (cx - size * 0.08, cy + size * 0.08)
        p2 = (cx + size * 0.10, cy - size * 0.10)
        p3 = (cx + size * 0.45, cy + size * 0.28)
        _draw_rounded_segment(draw, p0, p1, stroke, color)
        _draw_rounded_segment(draw, p1, p2, stroke, color)
        _draw_rounded_segment(draw, p2, p3, stroke, color)
        _draw_rounded_segment(draw, (p3[0] - size * 0.26, p3[1]), p3, stroke, color)
        _draw_rounded_segment(draw, (p3[0], p3[1] - size * 0.26), p3, stroke, color)


def _draw_pill(
    canvas: Image.Image,
    x: float,
    y: float,
    text: str,
    font_size: float,
    bg: RGBColor | RGBAColor,
    fg: RGBColor,
    *,
    bold: bool = True,
    pad_x: float = 13,
    pad_y: float = 5,
    border: RGBAColor | None = None,
    dot_color: RGBColor | None = None,
) -> tuple[int, int]:
    tw, th = _measure_size(text, font_size, bold=bold)
    px = _s(pad_x)
    py = _s(pad_y)
    dot_space = _s(15) if dot_color else 0
    pill_w = tw + 2 * px + dot_space
    pill_h = max(th + 2 * py, _s(30))
    radius = pill_h // 2

    ix = int(round(x))
    iy = int(round(y))
    bg_rgba: RGBAColor = bg if len(bg) == 4 else (bg[0], bg[1], bg[2], 255)
    layer = Image.new("RGBA", (pill_w + 4, pill_h + 4), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    ld.rounded_rectangle(
        (2, 2, pill_w + 1, pill_h + 1),
        radius=radius,
        fill=bg_rgba,
        outline=border,
        width=max(2, _s(1)) if border else 0,
    )
    if dot_color:
        dr = _s(4.5)
        dcx = 2 + px + dr
        dcy = 2 + pill_h / 2.0
        ld.ellipse((dcx - dr, dcy - dr, dcx + dr, dcy + dr), fill=(*dot_color, 255))
    canvas.alpha_composite(layer, dest=(ix - 2, iy - 2))

    _draw_text_centered(
        canvas,
        (ix + dot_space, iy, ix + pill_w, iy + pill_h),
        text,
        font_size,
        fg,
        bold=bold,
    )
    return int(pill_w), int(pill_h)


_ARROW_TOKEN = " → "
_ARROW_LEN = 20
_ARROW_GAP = 10


def _measure_value_width(text: str, size: float, *, bold: bool = True) -> int:
    if _ARROW_TOKEN not in text:
        return _measure_size(text, size, bold=bold)[0]
    parts = text.split(_ARROW_TOKEN)
    parts_w = sum(_measure_size(part, size, bold=bold)[0] for part in parts)
    arrow_total = (len(parts) - 1) * _s(_ARROW_LEN + 2 * _ARROW_GAP)
    return parts_w + arrow_total


def _draw_value_line(
    canvas: Image.Image,
    x: float,
    y: float,
    text: str,
    size: float,
    fill: RGBColor,
    *,
    bold: bool = True,
) -> int:
    if _ARROW_TOKEN not in text:
        return _draw_text_top(canvas, x, y, text, size, fill, bold=bold)[0]
    parts = text.split(_ARROW_TOKEN)
    cur_x = x
    sample_h = _measure_size("中雨", size, bold=bold)[1] or _s(30)
    arrow_cy = y + sample_h * 0.56
    draw = ImageDraw.Draw(canvas)
    for i, part in enumerate(parts):
        if part:
            pw, _ = _draw_text_top(canvas, cur_x, y, part, size, fill, bold=bold)
            cur_x += pw
        if i < len(parts) - 1:
            cur_x += _s(_ARROW_GAP)
            _draw_inline_arrow(draw, cur_x, arrow_cy, _s(_ARROW_LEN), _INK_SECONDARY, max(2, _s(2.4)))
            cur_x += _s(_ARROW_LEN + _ARROW_GAP)
    return int(round(cur_x - x))


def _draw_hourly_sparkline_strip(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    hours: Sequence[HourlyForecast],
    accent: RGBColor,
) -> None:
    """Draw a sleek embedded 12-hour temperature & rain-chance sparkline card."""
    x0, y0, x1, y1 = box
    _draw_glass_box(
        canvas,
        box,
        radius=_s(22),
        fill=_GLASS_TILE_BG,
        border=_GLASS_TILE_BORDER,
        border_width=_s(1),
        top_highlight=(255, 255, 255, 76),
    )

    pad_x = _s(26)
    pad_top = _s(18)
    count = len(hours)
    temps = [float(h.temp) for h in hours]
    t_min = min(temps)
    t_max = max(temps)
    span = max(2.0, t_max - t_min)
    pops = [float(h.pop) if h.pop is not None else 0.0 for h in hours]
    max_pop = max(pops) if pops else 0.0

    # Header inside sparkline strip
    cc.draw_glow_dot(canvas, x0 + pad_x + _s(4), y0 + pad_top + _s(10), 3.6, accent, ring_color=None, halo_alpha=95)
    _ = _draw_text_top(
        canvas,
        x0 + pad_x + _s(16),
        y0 + pad_top - _s(1),
        f"未来 {count} 小时走势",
        18.0,
        _INK_SECONDARY,
        bold=True,
    )
    right_bits = [f"{_fmt(round(t_min, 1))}° ~ {_fmt(round(t_max, 1))}°"]
    if max_pop >= 40.0:
        right_bits.append(f"峰值降概 {int(round(max_pop))}%")
    right_txt = " · ".join(right_bits)
    _ = cc.draw_text(canvas, x1 - pad_x, y0 + pad_top + _s(10), right_txt, 16.0, _INK_MUTED, anchor="rm")

    # Inner plot coordinates (leave clear headroom for top temp labels and
    # keep the curve cleanly above the bottom time tick labels).
    px0 = float(x0 + pad_x + _s(16))
    px1 = float(x1 - pad_x - _s(16))
    py0 = float(y0 + _s(62))
    py1 = float(y1 - _s(40))
    plot_w = max(20.0, px1 - px0)
    plot_h = max(20.0, py1 - py0)

    def x_at(idx: float) -> float:
        return px0 + (idx / max(1, count - 1)) * plot_w

    def y_at(temp: float) -> float:
        norm = (temp - t_min) / span
        return py1 - (0.16 + norm * 0.56) * plot_h

    # Subtle baseline & optional micro rain-chance bars hugging the bottom
    with cc.alpha_overlay(canvas, (px0 - _s(6), py0, px1 + _s(6), py1 + _s(4))) as (od, ox, oy):
        od.line([(px0 - ox, py1 - oy), (px1 - ox, py1 - oy)], fill=(255, 255, 255, 24), width=max(1, _s(1)))
        if max_pop >= 30.0:
            bar_w = max(_s(8), int(plot_w / max(1, count) * 0.36))
            for idx, pop_v in enumerate(pops):
                if pop_v < 30.0:
                    continue
                bx = x_at(float(idx)) - ox
                bh = max(_s(5), (min(100.0, pop_v) / 100.0) * (plot_h * 0.46))
                od.rounded_rectangle(
                    (bx - bar_w / 2.0, py1 - bh - oy, bx + bar_w / 2.0, py1 - oy),
                    radius=max(2, _s(3)),
                    fill=(56, 189, 248, 108 if pop_v >= 50.0 else 64),
                )

    # Smooth PCHIP curve + translucent gradient area
    xs_arr: FloatArray = np.arange(count, dtype=np.float64)
    ys_arr: FloatArray = np.array(temps, dtype=np.float64)
    smooth_x: FloatArray = np.linspace(0.0, float(count - 1), max(36, count * 10), dtype=np.float64)
    smooth_y = pchip_interpolate(xs_arr, ys_arr, smooth_x)
    pts = [(x_at(float(xv)), y_at(float(yv))) for xv, yv in zip(smooth_x, smooth_y)]

    curve_col: RGBColor = (251, 146, 60) if t_max >= 26.0 else (56, 189, 248)
    cc.draw_gradient_area(
        canvas,
        pts,
        py1,
        top_color=curve_col,
        bottom_color=curve_col,
        top_alpha=68,
        bottom_alpha=0,
    )
    cc.draw_glow_curve(canvas, pts, curve_col, width=3.2, glow_width=9.0, glow_alpha=72, alpha=250)

    # Key dots: Now + Peak High + Peak Low — always place labels above points
    # so they never collide with the bottom hour axis ticks.
    hi_i = max(range(count), key=lambda i: temps[i])
    lo_i = min(range(count), key=lambda i: temps[i])
    labeled_x: list[float] = []
    for idx in sorted({0, hi_i, lo_i}):
        px = x_at(float(idx))
        py = y_at(temps[idx])
        dot_col: RGBColor = (
            (251, 146, 60) if idx == hi_i else (56, 189, 248) if idx == lo_i else (253, 224, 71)
        )
        cc.draw_glow_dot(canvas, px, py, 4.4, dot_col, halo_alpha=95)
        if any(abs(px - prev_x) < _s(54) for prev_x in labeled_x):
            continue
        labeled_x.append(px)
        anchor_lbl: cc.TextAnchor = "lb" if idx == 0 else "rb" if idx == count - 1 else "mb"
        _ = cc.draw_text(
            canvas,
            px,
            py - _s(11),
            f"{_fmt(round(temps[idx], 1))}°",
            15.0,
            _INK_PRIMARY if idx in {0, hi_i} else (125, 211, 252),
            bold=True,
            anchor=anchor_lbl,
        )

    # Sparse bottom hour ticks (4 evenly spaced ticks)
    tick_indices = sorted({0, count // 3, (2 * count) // 3, count - 1})
    tick_y = py1 + _s(14)
    for idx in tick_indices:
        label = "现在" if idx == 0 else f"{hours[idx].time.strftime('%H')}时"
        _ = cc.draw_text(
            canvas,
            x_at(float(idx)),
            tick_y,
            label,
            14.0,
            _INK_PRIMARY if idx == 0 else _INK_MUTED,
            bold=(idx == 0),
            anchor="mt",
        )


def card_warning_banners(
    data: WeatherData, *, as_of: datetime | None = None
) -> tuple[list[WarningAlert], int]:
    active = active_weather_warnings(data, as_of=as_of or datetime.now(timezone.utc))
    visible = active[:2]
    return visible, len(active) - len(visible)


def render_weather_card(data: WeatherData, *, as_of: datetime | None = None) -> bytes:
    """Return a high-DPI dark frosted-glass PNG weather card."""
    visible_alerts, overflow = card_warning_banners(data, as_of=as_of)
    # Font sizes (logical px -> scaled at 2x by chart_canvas)
    sz_city = 36.0
    sz_date = 21.0
    sz_pill = 18.0
    sz_temp = 102.0
    sz_temp_unit = 28.0
    sz_cond = 32.0
    sz_feels = 19.0
    sz_range = 21.0
    sz_alert_pill = 17.0
    sz_alert_text = 21.0
    sz_summary = 21.0
    sz_tile_label = 19.0
    sz_tile_value = 29.0
    sz_tile_badge = 17.0
    sz_footer = 18.0
    sz_footer_attr = 16.0

    theme = _MOOD_THEMES[_mood_for_icon(data.now_icon)]
    day = data.get_current_daily_forecast()

    # --- 1. Pre-measure Header ---
    source_pill_text = _source_pill_label(str(data.source))
    source_pill_w = _measure_size(source_pill_text, sz_pill, bold=True)[0] + _s(2 * 14 + 16)
    pin_slot_w = _s(34)
    city_max_w = _s(_INNER_W) - pin_slot_w - source_pill_w - _s(20)
    city_lines = _clamp_lines(
        _wrapped_lines(data.location_name or "未知地点", sz_city, max(city_max_w, _s(220)), bold=True),
        sz_city,
        max(city_max_w, _s(220)),
        2,
        bold=True,
    )
    city_line_h = _s(46)
    date_text = f"{data.update_time.strftime('%m-%d')} {weekday_cn(data.update_time)}"
    header_h = len(city_lines) * city_line_h + _s(6 + 30)

    # --- 2. Pre-measure Hero ---
    now_temp_num = _fmt(round(data.now_temp, 1) if isinstance(data.now_temp, float) else data.now_temp)
    condition_text = (data.now_text or "").strip() or icon_label(data.now_icon)
    feels_text = (
        f"体感 {_fmt(round(data.now_feels_like, 1) if isinstance(data.now_feels_like, float) else data.now_feels_like)}°"
        if data.now_feels_like is not None
        else ""
    )
    hero_left_h = _s(108 + 16 + 40)
    if day is not None:
        hero_left_h += _s(24 + 28)
    hero_h = max(hero_left_h, _s(210))

    # --- 3. Pre-measure Alert Banners (up to 2) ---
    alert_layouts: list[tuple[str, str, str]] = []
    alert_heights: list[int] = []
    for alert in visible_alerts:
        lvl = normalize_warning_level(alert.level)
        pill_label = f"{lvl}预警" if lvl else "气象预警"
        title_clean = (alert.title or "").strip()
        body_clean = (alert.text or "").strip().splitlines()[0] if alert.text else ""
        if title_clean and body_clean and body_clean not in title_clean and len(title_clean) < 20:
            full_msg = f"{title_clean} · {body_clean}"
        else:
            full_msg = title_clean or body_clean or "请注意气象预警信息"
        pill_w = _measure_size(pill_label, sz_alert_pill, bold=True)[0] + _s(2 * 12)
        msg_max_w = _s(_INNER_W) - _s(28 + 14 + 22) - pill_w
        wrapped_msg = _clamp_lines(
            _wrapped_lines(full_msg, sz_alert_text, max(msg_max_w, _s(200)), bold=True),
            sz_alert_text,
            max(msg_max_w, _s(200)),
            2,
            bold=True,
        )
        alert_layouts.append((alert.level, pill_label, "\n".join(wrapped_msg)))
        alert_heights.append(max(_s(64), _s(28) + len(wrapped_msg) * _s(32)))
    overflow_text = f"另有 {overflow} 条预警" if overflow else ""
    overflow_gap = _s(10)
    overflow_h = _measure_size(overflow_text, sz_footer)[1] if overflow_text else 0

    # --- 4. Pre-measure Summary Strip ---
    raw_summary = " ".join(_summary_lines(data))
    summary_lines: list[str] = []
    if raw_summary:
        sum_max_w = _s(_INNER_W) - _s(24 + 34 + 22)
        summary_lines = _clamp_lines(
            _wrapped_lines(raw_summary, sz_summary, sum_max_w),
            sz_summary,
            sum_max_w,
            3,
        )
    summary_h = (_s(30) + len(summary_lines) * _s(32)) if summary_lines else 0

    # --- 4b. Optional Embedded 12h Temperature Sparkline Strip ---
    spark_hours = list(data.hourly[:12]) if len(data.hourly) >= 4 else []
    spark_h = _s(164) if spark_hours else 0

    # --- 5. Pre-measure Bento Grid ---
    bento_items = _bento_items(data)
    col_gap = _s(20)
    row_gap = _s(20)
    col_w = (_s(_INNER_W) - col_gap) // 2
    full_w = _s(_INNER_W)

    @dataclass
    class _TileLayout:
        item: _BentoItem
        width: int
        height: int
        value_lines: list[str]
        inline_badge: bool

    tile_rows: list[list[_TileLayout]] = []
    idx = 0
    while idx < len(bento_items):
        remaining = len(bento_items) - idx
        row_items = [bento_items[idx]] if remaining == 1 else [bento_items[idx], bento_items[idx + 1]]
        idx += len(row_items)

        row_layouts: list[_TileLayout] = []
        row_max_h = 0
        for item in row_items:
            tw = full_w if len(row_items) == 1 else col_w
            inner_tile_w = tw - _s(2 * 24)
            badge_w = (
                _measure_size(item.badge.text, sz_tile_badge, bold=True)[0] + _s(2 * 11 + 14)
                if item.badge
                else 0
            )
            trend_w = _s(34) if item.trend else 0
            single_w = _measure_value_width(item.value, sz_tile_value, bold=True)
            inline_badge = single_w + badge_w + trend_w <= inner_tile_w
            val_max_w = inner_tile_w - (badge_w + trend_w if inline_badge else 0)
            if _ARROW_TOKEN in item.value and single_w <= val_max_w:
                v_lines = [item.value]
            else:
                v_lines = _clamp_lines(
                    _wrapped_lines(item.value, sz_tile_value, max(val_max_w, _s(140)), bold=True),
                    sz_tile_value,
                    max(val_max_w, _s(140)),
                    2,
                    bold=True,
                )
            extra_badge_row = _s(36) if (item.badge and not inline_badge) else 0
            gauge_space = _s(18) if item.gauge is not None else 0
            th = _s(22 + 28 + 14) + len(v_lines) * _s(38) + extra_badge_row + gauge_space + _s(22)
            row_max_h = max(row_max_h, th)
            row_layouts.append(_TileLayout(item=item, width=tw, height=th, value_lines=v_lines, inline_badge=inline_badge))

        for tl in row_layouts:
            tl.height = row_max_h
        tile_rows.append(row_layouts)

    bento_total_h = sum(r[0].height for r in tile_rows) + max(0, len(tile_rows) - 1) * row_gap

    # --- 6. Pre-measure Footer ---
    footer_meta = f"{data.update_time.strftime('%m-%d %H:%M')} 更新 · 数据源：{_source_label(str(data.source))}"
    attr_entries = [entry.strip() for entry in (data.attributions or []) if entry.strip()]
    attr_lines: list[str] = []
    if attr_entries:
        attr_text = f"来源声明：{' · '.join(attr_entries)}"
        attr_lines = _clamp_lines(
            _wrapped_lines(attr_text, sz_footer_attr, _s(_INNER_W - 20)),
            sz_footer_attr,
            _s(_INNER_W - 20),
            2,
        )
    footer_h = _s(26 + 26) + (len(attr_lines) * _s(25) + _s(6) if attr_lines else 0)

    # --- Compute Total Height ---
    sec_gap = _s(24)
    panel_content_h = _s(_PAD_TOP) + header_h + _s(22) + hero_h
    for ah in alert_heights:
        panel_content_h += sec_gap + ah
    if overflow_text:
        panel_content_h += overflow_gap + overflow_h
    if summary_h:
        panel_content_h += sec_gap + summary_h
    if spark_h:
        panel_content_h += sec_gap + spark_h
    if bento_total_h:
        panel_content_h += sec_gap + bento_total_h
    panel_content_h += _s(30) + footer_h + _s(_PAD_BOTTOM)

    canvas_w_2x = _s(_CANVAS_W)
    panel_w_2x = _s(_PANEL_W)
    panel_x0 = _s(_OUTER_MARGIN)
    panel_y0 = _s(_OUTER_MARGIN)
    canvas_h_2x = panel_content_h + 2 * _s(_OUTER_MARGIN)

    # --- Render Dark Atmospheric Backdrop + Frosted Glass Panel (cached by mood & geometry) ---
    canvas = _cached_card_scene(
        theme.mood,
        canvas_w_2x,
        canvas_h_2x,
        panel_x0,
        panel_y0,
        panel_w_2x,
        panel_content_h,
        _PANEL_RADIUS,
    ).copy()

    content_x = panel_x0 + _s(_PAD_X)
    content_right = panel_x0 + panel_w_2x - _s(_PAD_X)
    y = panel_y0 + _s(_PAD_TOP)

    # --- Draw 1. Header Bar ---
    draw = ImageDraw.Draw(canvas)
    _draw_pin_icon(draw, content_x + _s(12), y + _s(20), _s(24), theme.accent)
    city_y = y
    for line in city_lines:
        _ = _draw_text_top(canvas, content_x + pin_slot_w, city_y, line, sz_city, _INK_PRIMARY, bold=True)
        city_y += city_line_h
    _ = _draw_text_top(canvas, content_x + pin_slot_w, city_y + _s(6), date_text, sz_date, _INK_SECONDARY)

    _ = _draw_pill(
        canvas,
        content_right - source_pill_w,
        y + _s(4),
        source_pill_text,
        sz_pill,
        bg=_GLASS_PILL_BG,
        fg=_INK_SECONDARY,
        bold=True,
        pad_x=14,
        pad_y=7,
        border=_GLASS_PILL_BORDER,
        dot_color=theme.accent,
    )
    y += header_h + _s(22)

    # --- Draw 2. Hero Realtime Weather Area ---
    hero_y = y
    _apply_radial_halo(canvas, (content_x + _s(110), hero_y + _s(54)), _s(155), theme.accent, 26)
    temp_str = f"{now_temp_num}°"
    temp_w, _ = _draw_text_top(canvas, content_x, hero_y, temp_str, sz_temp, _INK_PRIMARY)
    _ = _draw_text_top(canvas, content_x + temp_w - _s(4), hero_y + _s(58), "C", sz_temp_unit, _INK_MUTED)

    cond_y = hero_y + _s(112)
    cond_w, cond_h = _draw_text_top(canvas, content_x, cond_y, condition_text, sz_cond, _INK_PRIMARY, bold=True)
    if feels_text:
        _ = _draw_pill(
            canvas,
            content_x + cond_w + _s(16),
            cond_y + max(0, (cond_h - _s(34)) // 2),
            feels_text,
            sz_feels,
            bg=_GLASS_PILL_BG,
            fg=_INK_SECONDARY,
            bold=False,
            pad_x=14,
            pad_y=6,
            border=_GLASS_PILL_BORDER,
        )

    if day is not None:
        range_y = cond_y + _s(54)
        min_str = f"{_fmt(day.temp_min)}°"
        max_str = f"{_fmt(day.temp_max)}°"
        min_w, min_h = _draw_text_top(canvas, content_x, range_y, min_str, sz_range, _INK_SECONDARY, bold=True)
        bar_x0 = content_x + min_w + _s(16)
        bar_w = _s(236)
        bar_h = _s(10)
        bar_cy = range_y + min_h // 2 + _s(1)
        bar_y0 = bar_cy - bar_h // 2
        range_stops: tuple[RGBColor, ...] = (
            (56, 189, 248),
            (251, 191, 36),
            (249, 115, 22),
        )
        _draw_linear_gradient_bar(canvas, (bar_x0, bar_y0, bar_x0 + bar_w, bar_y0 + bar_h), range_stops)
        span = day.temp_max - day.temp_min
        ratio = 0.5 if span <= 0 else max(0.0, min(1.0, (data.now_temp - day.temp_min) / span))
        dot_x = bar_x0 + ratio * bar_w
        dot_color = cc.sample_gradient(range_stops, ratio)
        cc.draw_glow_dot(canvas, dot_x, bar_cy, 5.2, dot_color, halo_alpha=120)
        _ = _draw_text_top(canvas, bar_x0 + bar_w + _s(16), range_y, max_str, sz_range, _INK_SECONDARY, bold=True)

    hero_icon_size = _s(200)
    _draw_hero_weather_icon(
        canvas,
        (
            content_right - hero_icon_size - _s(8),
            hero_y + (hero_h - hero_icon_size) // 2 - _s(6),
            content_right - _s(8),
            hero_y + (hero_h + hero_icon_size) // 2 - _s(6),
        ),
        data.now_icon,
        theme,
    )
    y += hero_h

    # --- Draw 3. Alert Banners ---
    for (level, pill_label, wrapped_msg), ah in zip(alert_layouts, alert_heights):
        y += sec_gap
        bg, border_col, bar_col, p_bg, t_fg, p_fg = _alert_colors(level)
        banner_w = content_right - content_x
        banner_img = Image.new("RGBA", (banner_w, ah), bg)
        banner_draw = ImageDraw.Draw(banner_img)
        banner_draw.rectangle((0, 0, _s(7), ah), fill=(*bar_col, 255))
        banner_img.putalpha(cc.rounded_mask((banner_w, ah), radius=_s(18)))
        canvas.alpha_composite(banner_img, dest=(content_x, y))
        _draw_glass_box(
            canvas,
            (content_x, y, content_right, y + ah),
            radius=_s(18),
            fill=(0, 0, 0, 0),
            border=border_col,
            border_width=_s(1.1),
        )
        pw, _ = _draw_pill(
            canvas,
            content_x + _s(24),
            y + (ah - _s(34)) // 2,
            pill_label,
            sz_alert_pill,
            bg=p_bg,
            fg=p_fg,
            bold=True,
            pad_x=12,
            pad_y=5,
        )
        msg_lines = wrapped_msg.split("\n")
        msg_block_h = len(msg_lines) * _s(32)
        msg_y = y + (ah - msg_block_h) // 2 + _s(3)
        msg_x = content_x + _s(24) + pw + _s(14)
        for line in msg_lines:
            _ = _draw_text_top(canvas, msg_x, msg_y, line, sz_alert_text, t_fg, bold=True)
            msg_y += _s(32)
        y += ah
    if overflow_text:
        y += overflow_gap
        _ = _draw_text_top(canvas, content_x + _s(24), y, overflow_text, sz_footer, _INK_SECONDARY)
        y += overflow_h

    # --- Draw 4. Summary Strip ---
    if summary_h:
        y += sec_gap
        _draw_glass_box(
            canvas,
            (content_x, y, content_right, y + summary_h),
            radius=_s(18),
            fill=_GLASS_TILE_BG,
            border=_GLASS_TILE_BORDER,
            border_width=_s(1),
            top_highlight=(255, 255, 255, 68),
        )
        draw = ImageDraw.Draw(canvas)
        if theme.mood in {"rain", "thunder", "snow"}:
            _draw_droplet_icon(draw, content_x + _s(34), y + summary_h / 2.0, _s(26), theme.accent)
        else:
            _draw_info_spark_icon(draw, content_x + _s(34), y + summary_h / 2.0, _s(24), theme.accent)
        sy = y + (summary_h - len(summary_lines) * _s(32)) // 2 + _s(3)
        for line in summary_lines:
            _ = _draw_text_top(canvas, content_x + _s(60), sy, line, sz_summary, _INK_PRIMARY)
            sy += _s(32)
        y += summary_h

    # --- Draw 4b. Embedded 12h Temperature Sparkline Strip ---
    if spark_h and spark_hours:
        y += sec_gap
        _draw_hourly_sparkline_strip(
            canvas,
            (content_x, y, content_right, y + spark_h),
            spark_hours,
            theme.accent,
        )
        y += spark_h

    # --- Draw 5. Bento Metrics Grid ---
    for r_idx, row_layouts in enumerate(tile_rows):
        y += sec_gap if r_idx == 0 else row_gap
        tx = content_x
        row_h = row_layouts[0].height
        for tl in row_layouts:
            _draw_glass_box(
                canvas,
                (tx, y, tx + tl.width, y + row_h),
                radius=_s(22),
                fill=_GLASS_TILE_BG,
                border=_GLASS_TILE_BORDER,
                border_width=_s(1),
                top_highlight=(255, 255, 255, 76),
            )
            pad_tile = _s(24)
            draw = ImageDraw.Draw(canvas)
            _draw_bento_icon(
                draw,
                tl.item.icon,
                tx + pad_tile + _s(11),
                y + _s(22) + _s(12),
                _s(22),
                _INK_SECONDARY,
            )
            _ = _draw_text_top(canvas, tx + pad_tile + _s(30), y + _s(22), tl.item.label, sz_tile_label, _INK_SECONDARY)

            vy = y + _s(22 + 28 + 14)
            last_w = 0
            for v_line in tl.value_lines:
                last_w = _draw_value_line(canvas, tx + pad_tile, vy, v_line, sz_tile_value, _INK_PRIMARY, bold=True)
                vy += _s(38)

            if tl.item.badge is not None:
                if tl.inline_badge:
                    bx = tx + pad_tile + last_w + _s(12)
                    by = y + _s(22 + 28 + 14) + _s(3)
                else:
                    bx = tx + pad_tile
                    by = vy + _s(4)
                _ = _draw_pill(
                    canvas,
                    bx,
                    by,
                    tl.item.badge.text,
                    sz_tile_badge,
                    bg=tl.item.badge.bg,
                    fg=tl.item.badge.fg,
                    bold=True,
                    pad_x=11,
                    pad_y=4,
                    border=tl.item.badge.border,
                )

            if tl.item.trend is not None:
                arrow_cx = tx + pad_tile + last_w + _s(22)
                arrow_cy = y + _s(22 + 28 + 14) + _s(18)
                draw = ImageDraw.Draw(canvas)
                _draw_trend_arrow(draw, arrow_cx, arrow_cy, _s(24), tl.item.trend)

            if tl.item.gauge is not None:
                g_kind, g_ratio, g_active = tl.item.gauge
                g_y1 = y + row_h - _s(18)
                g_y0 = g_y1 - _s(6)
                _draw_bento_micro_gauge(
                    canvas,
                    (tx + pad_tile, g_y0, tx + tl.width - pad_tile, g_y1),
                    g_kind,
                    g_ratio,
                    g_active,
                )

            tx += tl.width + col_gap
        y += row_h

    # --- Draw 6. Footer ---
    y += _s(30)
    div_layer = Image.new("RGBA", (canvas_w_2x, _s(4)), (0, 0, 0, 0))
    ImageDraw.Draw(div_layer).line([(content_x, 1), (content_right, 1)], fill=_DIVIDER, width=max(2, _s(1.1)))
    canvas.alpha_composite(div_layer, dest=(0, y))

    fy = y + _s(22)
    meta_w, _ = _measure_size(footer_meta, sz_footer)
    _ = _draw_text_top(canvas, (canvas_w_2x - meta_w) / 2.0, fy, footer_meta, sz_footer, _INK_SECONDARY)
    fy += _s(30)
    for line in attr_lines:
        lw, _ = _measure_size(line, sz_footer_attr)
        _ = _draw_text_top(canvas, (canvas_w_2x - lw) / 2.0, fy, line, sz_footer_attr, _INK_MUTED)
        fy += _s(25)

    final_img = canvas.resize((_CANVAS_W, canvas_h_2x // _SCALE), Image.Resampling.LANCZOS).convert("RGB")
    buffer = io.BytesIO()
    final_img.save(buffer, format="PNG", compress_level=2)
    return buffer.getvalue()


def render_compare_card(weathers: Sequence[WeatherData]) -> bytes | None:
    """Render a high-craft dark frosted-glass multi-city weather comparison card."""
    items = list(weathers)[:4]
    if len(items) < 2:
        return None

    cmp_w = 1120
    margin = 28
    panel_w = cmp_w - 2 * margin
    pad_x = 42
    inner_w = panel_w - 2 * pad_x

    # Compute shared global temperature scale across all compared cities.
    all_lows: list[float] = []
    all_highs: list[float] = []
    for item in items:
        day = item.get_current_daily_forecast()
        if day is not None:
            all_lows.append(float(day.temp_min))
            all_highs.append(float(day.temp_max))
        all_lows.append(float(item.now_temp))
        all_highs.append(float(item.now_temp))
    global_min = min(all_lows)
    global_max = max(all_highs)
    temp_span = max(1.0, global_max - global_min)

    warmest = max(items, key=lambda w: w.now_temp)
    coolest = min(items, key=lambda w: w.now_temp)

    header_h = _s(104)
    row_h = _s(128)
    row_gap = _s(18)
    rows_h = len(items) * row_h + max(0, len(items) - 1) * row_gap
    footer_h = _s(54)
    panel_h = _s(36) + header_h + _s(24) + rows_h + _s(28) + footer_h + _s(28)

    w_2x = _s(cmp_w)
    h_2x = panel_h + 2 * _s(margin)
    canvas = _cached_card_scene(
        "cloudy",
        w_2x,
        h_2x,
        _s(margin),
        _s(margin),
        _s(panel_w),
        panel_h,
        30.0,
    ).copy()

    x_left = _s(margin + pad_x)
    x_right = _s(margin + panel_w - pad_x)
    y = _s(margin + 36)

    # Header left: kicker + title
    cc.draw_glow_dot(canvas, x_left + _s(5), y + _s(11), 4.5, (56, 189, 248), ring_color=None, halo_alpha=110)
    _ = _draw_text_top(canvas, x_left + _s(18), y, f"{len(items)} 城实时气象横评", 16.0, _INK_SECONDARY, bold=True)
    _ = _draw_text_top(canvas, x_left, y + _s(28), "城市天气对比", 36.0, _INK_PRIMARY, bold=True)
    _ = _draw_text_top(
        canvas,
        x_left,
        y + _s(76),
        f"统一温标 {_fmt(round(global_min, 1))}° ~ {_fmt(round(global_max, 1))}°C",
        17.0,
        _INK_MUTED,
    )

    # Header right: Warmest / Coolest mini KPI pills
    kpi_specs = (
        ("最暖", f"{warmest.location_name.split(',')[0][:6]} {_fmt(round(warmest.now_temp, 1))}°", (251, 146, 60)),
        ("最凉", f"{coolest.location_name.split(',')[0][:6]} {_fmt(round(coolest.now_temp, 1))}°", (56, 189, 248)),
    )
    kpi_gap = _s(14)
    kpi_w_list: list[int] = []
    for k_lbl, k_val, _ in kpi_specs:
        lw, _ = _measure_size(k_lbl, 14.0, bold=False)
        vw, _ = _measure_size(k_val, 21.0, bold=True)
        kpi_w_list.append(max(_s(154), max(lw, vw) + _s(36)))
    kpi_x = x_right - sum(kpi_w_list) - kpi_gap
    kpi_h = _s(84)
    for (k_lbl, k_val, k_col), kw in zip(kpi_specs, kpi_w_list):
        _draw_glass_box(
            canvas,
            (kpi_x, y + _s(6), kpi_x + kw, y + _s(6) + kpi_h),
            radius=_s(18),
            fill=(255, 255, 255, 18),
            border=(255, 255, 255, 38),
            border_width=_s(1),
            top_highlight=(255, 255, 255, 86),
        )
        _ = _draw_text_top(canvas, kpi_x + _s(18), y + _s(18), k_lbl, 14.0, _INK_MUTED)
        _ = _draw_text_top(canvas, kpi_x + _s(18), y + _s(46), k_val, 21.0, k_col, bold=True)
        kpi_x += kw + kpi_gap

    y += header_h + _s(24)

    # City comparison rows
    range_stops: tuple[RGBColor, ...] = ((56, 189, 248), (96, 165, 250), (251, 191, 36), (249, 115, 22))
    bar_track_x0 = x_left + int(_s(inner_w) * 0.44)
    bar_track_x1 = x_left + int(_s(inner_w) * 0.78)
    bar_track_w = max(_s(120), bar_track_x1 - bar_track_x0)
    bar_h = _s(11)

    for item in items:
        active_alerts = active_weather_warnings(item, as_of=datetime.now(timezone.utc))
        _draw_glass_box(
            canvas,
            (x_left, y, x_right, y + row_h),
            radius=_s(22),
            fill=_GLASS_TILE_BG,
            border=_GLASS_TILE_BORDER,
            border_width=_s(1),
            top_highlight=(255, 255, 255, 76),
        )
        if active_alerts:
            _, _, accent_bar, _, _, _ = _alert_colors(active_alerts[0].level)
            with cc.alpha_overlay(canvas, (x_left + _s(4), y + _s(14), x_left + _s(12), y + row_h - _s(14))) as (draw_a, ox, oy):
                draw_a.rounded_rectangle(
                    (x_left + _s(5) - ox, y + _s(16) - oy, x_left + _s(11) - ox, y + row_h - _s(16) - oy),
                    radius=_s(3),
                    fill=(*accent_bar, 245),
                )

        # Micro weather icon
        cc.draw_weather_micro_icon(
            canvas,
            x_left + _s(54),
            y + row_h / 2.0,
            48.0,
            icon_code=item.now_icon,
            text=item.now_text,
        )

        # City name + condition + sub-metrics
        city_short = item.location_name.split(",")[0].strip() or item.location_name
        city_label = city_short if len(city_short) <= 10 else f"{city_short[:9]}…"
        name_w, _ = _draw_text_top(canvas, x_left + _s(96), y + _s(22), city_label, 27.0, _INK_PRIMARY, bold=True)
        if item.now_text:
            _ = _draw_text_top(
                canvas,
                x_left + _s(96) + name_w + _s(12),
                y + _s(29),
                item.now_text[:8],
                19.0,
                _INK_SECONDARY,
            )

        meta_bits: list[str] = []
        if item.now_feels_like is not None:
            meta_bits.append(f"体感 {_fmt(round(item.now_feels_like, 1))}°")
        if item.now_humidity is not None:
            meta_bits.append(f"湿 {item.now_humidity}%")
        if item.air_quality and item.air_quality.display_value:
            cat = item.air_quality.category or ""
            meta_bits.append(f"AQI {item.air_quality.display_value}{f' {cat}' if cat else ''}")
        elif item.now_wind_scale:
            meta_bits.append(f"{item.now_wind_dir or '风'}{item.now_wind_scale}级")
        if active_alerts:
            lvl = normalize_warning_level(active_alerts[0].level)
            meta_bits.append(f"{lvl or '气象'}预警")
        _ = _draw_text_top(
            canvas,
            x_left + _s(96),
            y + _s(72),
            " · ".join(meta_bits[:3]) or "实况数据",
            17.0,
            _INK_MUTED,
        )

        # Shared-scale temperature range bar
        day = item.get_current_daily_forecast()
        lo_v = float(day.temp_min) if day is not None else float(item.now_temp)
        hi_v = float(day.temp_max) if day is not None else float(item.now_temp)
        bar_cy = y + row_h / 2.0
        bar_y0 = int(round(bar_cy - bar_h / 2.0))
        with cc.alpha_overlay(canvas, (bar_track_x0, bar_y0, bar_track_x1, bar_y0 + bar_h)) as (draw_bar, ox, oy):
            draw_bar.rounded_rectangle(
                (bar_track_x0 - ox, bar_y0 - oy, bar_track_x1 - ox, bar_y0 + bar_h - oy),
                radius=bar_h // 2,
                fill=(255, 255, 255, 26),
            )
        t_lo = max(0.0, min(1.0, (lo_v - global_min) / temp_span))
        t_hi = max(t_lo, min(1.0, (hi_v - global_min) / temp_span))
        seg_x0 = int(round(bar_track_x0 + t_lo * bar_track_w))
        seg_x1 = max(seg_x0 + bar_h, int(round(bar_track_x0 + t_hi * bar_track_w)))
        seg_stops = (
            cc.sample_gradient(range_stops, t_lo),
            cc.sample_gradient(range_stops, (t_lo + t_hi) / 2.0),
            cc.sample_gradient(range_stops, t_hi),
        )
        _draw_linear_gradient_bar(canvas, (seg_x0, bar_y0, seg_x1, bar_y0 + bar_h), seg_stops)

        t_now = max(0.0, min(1.0, (float(item.now_temp) - global_min) / temp_span))
        now_dot_x = bar_track_x0 + t_now * bar_track_w
        cc.draw_glow_dot(canvas, now_dot_x, bar_cy, 5.2, cc.sample_gradient(range_stops, t_now), halo_alpha=125)

        if day is not None:
            _ = cc.draw_text(
                canvas,
                bar_track_x0,
                bar_y0 + bar_h + _s(12),
                f"低 {_fmt(day.temp_min)}°",
                15.0,
                (125, 211, 252),
                bold=False,
                anchor="lt",
            )
            _ = cc.draw_text(
                canvas,
                bar_track_x1,
                bar_y0 + bar_h + _s(12),
                f"高 {_fmt(day.temp_max)}°",
                15.0,
                (253, 186, 116),
                bold=False,
                anchor="rt",
            )

        # Right: bold realtime temperature
        temp_label = f"{_fmt(round(item.now_temp, 1))}°"
        _ = cc.draw_text(
            canvas,
            x_right - _s(26),
            bar_cy,
            temp_label,
            44.0,
            _INK_PRIMARY,
            bold=True,
            anchor="rm",
        )

        y += row_h + row_gap

    # Footer
    y += _s(10)
    with cc.alpha_overlay(canvas, (x_left, y - 2, x_right, y + 4)) as (div_draw, ox, oy):
        div_draw.line([(x_left - ox, y - oy), (x_right - ox, y - oy)], fill=_DIVIDER, width=max(2, _s(1.1)))
    stamp = items[0].update_time.strftime("%m-%d %H:%M")
    sources = sorted({_source_label(str(w.source)) for w in items})
    footer_meta = f"{stamp} 更新 · 数据源：{' / '.join(sources)} · 圆点为当前实时气温"
    _ = cc.draw_text(canvas, w_2x / 2.0, y + _s(26), footer_meta, 16.0, _INK_SECONDARY, anchor="mm")

    final_img = canvas.resize((cmp_w, h_2x // _SCALE), Image.Resampling.LANCZOS).convert("RGB")
    buffer = io.BytesIO()
    final_img.save(buffer, format="PNG", compress_level=2)
    return buffer.getvalue()
