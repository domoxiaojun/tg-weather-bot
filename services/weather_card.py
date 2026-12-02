"""High-craft raster weather card renderer for callers without Telegram Rich blocks.

Renders a standalone light-editorial PNG card (2x supersampled with LANCZOS
downsampling, bundled rounded CJK typography, dynamic atmospheric halos,
anti-aliased vector weather glyphs, and a 2-column Bento metrics grid) while
preserving ``card_rows(data)`` and ``render_weather_card(data)`` contracts.
"""

from __future__ import annotations

import io
import math
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from domain.models import WeatherData, WarningAlert, normalize_warning_level
from services.weather_warnings import active_weather_warnings
from utils.formatter import (
    display_summary_lines,
    format_precip_value,
    format_weather_number,
    weekday_cn,
)
from utils.weather_icons import icon_label

FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont
RGBColor = tuple[int, int, int]
RGBAColor = tuple[int, int, int, int]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_BUNDLED_FONT_DIR = _PROJECT_ROOT / "resources" / "fonts"

_REGULAR_FONT_CANDIDATES = (
    str(_BUNDLED_FONT_DIR / "ResourceHanRoundedCN-Regular.ttf"),
    "/usr/share/fonts/opentype/bundled/ResourceHanRoundedCN-Regular.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
)

_BOLD_FONT_CANDIDATES = (
    str(_BUNDLED_FONT_DIR / "ResourceHanRoundedCN-Bold.ttf"),
    "/usr/share/fonts/opentype/bundled/ResourceHanRoundedCN-Bold.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
    *_REGULAR_FONT_CANDIDATES,
)

# Logical card dimensions (rendered at 2x internally, then LANCZOS-downsampled).
_SCALE = 2
_CANVAS_W = 1000
_OUTER_MARGIN = 28
_PANEL_W = _CANVAS_W - 2 * _OUTER_MARGIN  # 944
_PANEL_RADIUS = 34
_PAD_X = 44
_PAD_TOP = 38
_PAD_BOTTOM = 34
_INNER_W = _PANEL_W - 2 * _PAD_X  # 856

# Sunlit Editorial base tokens
_BG_CANVAS: RGBColor = (249, 249, 247)      # #f9f9f7
_SURFACE_CARD: RGBColor = (252, 252, 251)   # #fcfcfb
_SURFACE_TILE: RGBColor = (244, 244, 242)   # #f4f4f2
_SURFACE_PILL: RGBColor = (240, 240, 237)   # #f0f0ed
_BORDER_PANEL: RGBColor = (225, 224, 217)   # #e1e0d9
_BORDER_TILE: RGBColor = (232, 231, 226)    # #e8e7e2
_INK_PRIMARY: RGBColor = (26, 28, 27)       # #1a1c1b
_INK_SECONDARY: RGBColor = (82, 81, 78)     # #52514e
_INK_MUTED: RGBColor = (120, 118, 114)      # #787672
_DIVIDER: RGBColor = (228, 227, 221)        # #e4e3dd

WeatherMood = Literal["sunny", "cloudy", "rain", "thunder", "snow", "fog", "night"]


@dataclass(frozen=True)
class _MoodTheme:
    mood: WeatherMood
    halo_primary: RGBColor
    halo_secondary: RGBColor
    accent: RGBColor
    accent_soft: RGBColor
    icon_glow: RGBColor


_MOOD_THEMES: dict[WeatherMood, _MoodTheme] = {
    "sunny": _MoodTheme(
        mood="sunny",
        halo_primary=(255, 228, 186),
        halo_secondary=(219, 236, 255),
        accent=(235, 104, 52),
        accent_soft=(255, 241, 224),
        icon_glow=(253, 164, 79),
    ),
    "cloudy": _MoodTheme(
        mood="cloudy",
        halo_primary=(218, 229, 244),
        halo_secondary=(243, 237, 227),
        accent=(68, 104, 146),
        accent_soft=(234, 240, 247),
        icon_glow=(253, 186, 116),
    ),
    "rain": _MoodTheme(
        mood="rain",
        halo_primary=(209, 228, 255),
        halo_secondary=(227, 237, 248),
        accent=(36, 116, 210),
        accent_soft=(228, 240, 255),
        icon_glow=(253, 117, 64),
    ),
    "thunder": _MoodTheme(
        mood="thunder",
        halo_primary=(216, 210, 255),
        halo_secondary=(208, 226, 255),
        accent=(74, 58, 167),
        accent_soft=(235, 232, 252),
        icon_glow=(245, 158, 11),
    ),
    "snow": _MoodTheme(
        mood="snow",
        halo_primary=(212, 240, 255),
        halo_secondary=(230, 242, 250),
        accent=(34, 130, 204),
        accent_soft=(228, 244, 255),
        icon_glow=(125, 211, 252),
    ),
    "fog": _MoodTheme(
        mood="fog",
        halo_primary=(232, 228, 218),
        halo_secondary=(224, 229, 235),
        accent=(114, 105, 92),
        accent_soft=(239, 237, 232),
        icon_glow=(180, 173, 162),
    ),
    "night": _MoodTheme(
        mood="night",
        halo_primary=(214, 222, 252),
        halo_secondary=(228, 224, 248),
        accent=(63, 81, 181),
        accent_soft=(232, 235, 250),
        icon_glow=(251, 191, 36),
    ),
}


@dataclass(frozen=True)
class _BadgeStyle:
    text: str
    bg: RGBColor
    fg: RGBColor


@dataclass(frozen=True)
class _BentoItem:
    icon: str
    label: str
    value: str
    badge: _BadgeStyle | None = None
    trend: Literal["up", "down", "flat"] | None = None


def _s(value: float) -> int:
    return int(round(value * _SCALE))


@lru_cache(maxsize=48)
def _font(size: int, *, bold: bool = False) -> FontType:
    candidates = _BOLD_FONT_CANDIDATES if bold else _REGULAR_FONT_CANDIDATES
    scaled_size = _s(size)
    for path in candidates:
        if not os.path.exists(path):
            continue
        try:
            return ImageFont.truetype(path, size=scaled_size)
        except OSError:
            continue
    return ImageFont.load_default()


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
    if data.yesterday is not None and day is not None and data.yesterday.temp_max is not None:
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


def _uv_badge(value: str | float) -> tuple[str, _BadgeStyle]:
    try:
        index = float(value)
    except (TypeError, ValueError):
        return str(value), _BadgeStyle(text="", bg=_SURFACE_PILL, fg=_INK_SECONDARY)

    number = format_weather_number(index, 0)
    if index <= 2:
        return number, _BadgeStyle("弱", (220, 252, 231), (21, 128, 61))
    if index <= 5:
        return number, _BadgeStyle("中等", (219, 234, 254), (29, 78, 216))
    if index <= 7:
        return number, _BadgeStyle("强", (254, 243, 199), (180, 83, 9))
    if index <= 10:
        return number, _BadgeStyle("很强", (255, 237, 213), (194, 65, 12))
    return number, _BadgeStyle("极强", (255, 228, 230), (190, 18, 60))


def _air_badge(category: str) -> _BadgeStyle | None:
    text = category.strip()
    if not text:
        return None
    if "优" in text or "Good" in text:
        return _BadgeStyle(text, (220, 252, 231), (21, 128, 61))
    if "良" in text or "Moderate" in text:
        return _BadgeStyle(text, (254, 249, 195), (161, 98, 7))
    if "轻度" in text or "Sensitive" in text:
        return _BadgeStyle(text, (255, 237, 213), (194, 65, 12))
    if "中度" in text or "Unhealthy" in text:
        return _BadgeStyle(text, (254, 226, 226), (185, 28, 28))
    if "重度" in text or "严重" in text or "Hazardous" in text:
        return _BadgeStyle(text, (243, 232, 255), (126, 34, 206))
    return _BadgeStyle(text, _SURFACE_PILL, _INK_SECONDARY)


def _alert_colors(level: str) -> tuple[RGBColor, RGBColor, RGBColor, RGBColor, RGBColor]:
    """Return (bg, accent_bar, pill_bg, pill_fg, text_fg) for an alert level."""
    normalized = normalize_warning_level(level)
    if normalized in {"红色", "极端", "严重"}:
        return ((254, 226, 226), (220, 38, 38), (220, 38, 38), (255, 255, 255), (127, 29, 29))
    if normalized == "橙色":
        return ((255, 237, 224), (249, 115, 22), (249, 115, 22), (255, 255, 255), (124, 45, 18))
    if normalized in {"黄色", "中等"}:
        return ((254, 243, 199), (217, 119, 6), (217, 119, 6), (255, 255, 255), (120, 53, 15))
    if normalized in {"蓝色", "轻微"}:
        return ((219, 234, 254), (37, 99, 235), (37, 99, 235), (255, 255, 255), (30, 58, 138))
    return ((241, 245, 249), (100, 116, 139), (100, 116, 139), (255, 255, 255), (30, 41, 59))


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
        items.append(_BentoItem(icon="humidity", label="湿度", value=f"{data.now_humidity}%"))

    wind = _wind_text(data)
    if wind:
        items.append(_BentoItem(icon="wind", label="风况", value=wind))

    if day is not None and day.precip is not None:
        items.append(
            _BentoItem(icon="precip", label="降水", value=format_precip_value(day.precip, day.precip_kind))
        )

    if day is not None and day.uv_index not in (None, ""):
        uv_val, uv_badge = _uv_badge(day.uv_index)
        items.append(
            _BentoItem(
                icon="uv",
                label="紫外线",
                value=uv_val,
                badge=uv_badge if uv_badge.text else None,
            )
        )

    if day is not None and (day.sunrise or day.sunset):
        items.append(
            _BentoItem(icon="sun", label="日出 / 日落", value=f"{day.sunrise or '—'} / {day.sunset or '—'}")
        )

    if data.air_quality is not None:
        air = data.air_quality
        aqi_str = air.display_value
        value = f"AQI {aqi_str}" if aqi_str else (air.category or "")
        badge = _air_badge(air.category) if aqi_str and air.category else None
        if value:
            items.append(_BentoItem(icon="air", label="空气质量", value=value, badge=badge))

    if data.yesterday is not None and day is not None and data.yesterday.temp_max is not None:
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


# --- Text layout & typography helpers ---


def _measure_size(draw: ImageDraw.ImageDraw, text: str, font: FontType) -> tuple[int, int]:
    if not text:
        return (0, 0)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return int(right - left), int(bottom - top)


def _draw_text_top(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: FontType,
    fill: RGBColor | RGBAColor,
) -> tuple[int, int]:
    """Draw text whose visual bounding box starts cleanly at (x, y)."""
    if not text:
        return (0, 0)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    draw.text((x - left, y - top), text, font=font, fill=fill)
    return int(right - left), int(bottom - top)


def _draw_text_centered(
    draw: ImageDraw.ImageDraw,
    box: tuple[float, float, float, float],
    text: str,
    font: FontType,
    fill: RGBColor | RGBAColor,
) -> None:
    if not text:
        return
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    cx = (box[0] + box[2]) / 2.0
    cy = (box[1] + box[3]) / 2.0
    tx = cx - (left + right) / 2.0
    ty = cy - (top + bottom) / 2.0
    draw.text((tx, ty), text, font=font, fill=fill)


def _wrapped_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: FontType,
    max_width: int,
) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines() or [""]:
        current = ""
        for char in paragraph:
            candidate = current + char
            if current and _measure_size(draw, candidate, font)[0] > max_width:
                lines.append(current)
                current = char
            else:
                current = candidate
        if current:
            lines.append(current)
    return lines


def _clamp_lines(
    draw: ImageDraw.ImageDraw,
    lines: Iterable[str],
    font: FontType,
    max_width: int,
    max_lines: int,
) -> list[str]:
    result = list(lines)
    if len(result) <= max_lines:
        return result
    kept = result[:max_lines]
    tail = kept[-1]
    while tail and _measure_size(draw, f"{tail}…", font)[0] > max_width:
        tail = tail[:-1]
    kept[-1] = f"{tail}…" if tail else "…"
    return kept


def _summary_lines(data: WeatherData) -> list[str]:
    lines = display_summary_lines(data.summary)
    if lines:
        return lines
    raw = (data.summary or "").strip()
    return [line.strip() for line in raw.splitlines() if line.strip()] if raw else []


# --- Gradient, halo, shadow & vector icon drawing (2x canvas) ---


def _apply_radial_halo(
    card_img: Image.Image,
    center: tuple[float, float],
    radius: float,
    color: RGBColor,
    max_alpha: int,
) -> None:
    """Composite a smooth radial glow onto ``card_img`` using NumPy."""
    w, h = card_img.size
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
    alpha = (np.power(norm, 1.8) * max_alpha).astype(np.uint8)

    overlay = np.zeros((y1 - y0, x1 - x0, 4), dtype=np.uint8)
    overlay[..., 0] = color[0]
    overlay[..., 1] = color[1]
    overlay[..., 2] = color[2]
    overlay[..., 3] = alpha

    patch = Image.fromarray(overlay, mode="RGBA")
    card_img.alpha_composite(patch, dest=(x0, y0))


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return mask


def _draw_linear_gradient_bar(
    target: Image.Image,
    box: tuple[int, int, int, int],
    left_color: RGBColor,
    right_color: RGBColor,
) -> None:
    x0, y0, x1, y1 = box
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)
    t = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :, None]
    c0 = np.array(left_color, dtype=np.float32)[None, None, :]
    c1 = np.array(right_color, dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - t) + c1 * t), (h, w, 3)).astype(np.uint8)
    alpha = np.full((h, w, 1), 255, dtype=np.uint8)
    rgba = np.concatenate([rgb, alpha], axis=2)

    bar_img = Image.fromarray(rgba, mode="RGBA")
    mask = _rounded_mask((w, h), radius=h // 2)
    bar_img.putalpha(mask)
    target.alpha_composite(bar_img, dest=(x0, y0))


def _draw_cloud_shape(
    canvas: Image.Image,
    bbox: tuple[int, int, int, int],
    top_color: RGBColor,
    bottom_color: RGBColor,
) -> None:
    """Draw a smooth multi-lobe cloud with a clean vertical linear gradient."""
    x0, y0, x1, y1 = bbox
    w = max(4, x1 - x0)
    h = max(4, y1 - y0)

    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)

    base_r = int(h * 0.27)
    base_y1 = int(h * 0.96)
    base_y0 = base_y1 - 2 * base_r
    md.rounded_rectangle((int(w * 0.06), base_y0, int(w * 0.94), base_y1), radius=base_r, fill=255)

    # Left lobe
    lr = int(w * 0.22)
    lc = (int(w * 0.28), int(h * 0.56))
    md.ellipse((lc[0] - lr, lc[1] - lr, lc[0] + lr, lc[1] + lr), fill=255)

    # Center tall dome
    cr = int(w * 0.29)
    cc = (int(w * 0.52), int(h * 0.42))
    md.ellipse((cc[0] - cr, cc[1] - cr, cc[0] + cr, cc[1] + cr), fill=255)

    # Right lobe
    rr = int(w * 0.21)
    rc = (int(w * 0.74), int(h * 0.59))
    md.ellipse((rc[0] - rr, rc[1] - rr, rc[0] + rr, rc[1] + rr), fill=255)

    t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    c0 = np.array(top_color, dtype=np.float32)[None, None, :]
    c1 = np.array(bottom_color, dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - t) + c1 * t), (h, w, 3)).astype(np.uint8)
    rgba = np.dstack([rgb, np.array(mask, dtype=np.uint8)])
    cloud_img = Image.fromarray(rgba, mode="RGBA")
    canvas.alpha_composite(cloud_img, dest=(x0, y0))


def _draw_sun_orb(
    canvas: Image.Image,
    center: tuple[float, float],
    radius: float,
    *,
    with_rays: bool,
    top_color: RGBColor = (255, 198, 72),
    bottom_color: RGBColor = (245, 118, 42),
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
            draw.line([p0, p1], fill=(247, 152, 54, 230), width=ray_width)

    d = max(4, int(round(radius * 2)))
    mask = Image.new("L", (d, d), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, d - 1, d - 1), fill=255)
    t = np.linspace(0.0, 1.0, d, dtype=np.float32)[:, None, None]
    c0 = np.array(top_color, dtype=np.float32)[None, None, :]
    c1 = np.array(bottom_color, dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - t) + c1 * t), (d, d, 3)).astype(np.uint8)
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
    c0 = np.array((124, 146, 232), dtype=np.float32)[None, None, :]
    c1 = np.array((63, 81, 181), dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - t) + c1 * t), (d, d, 3)).astype(np.uint8)
    moon = Image.fromarray(np.dstack([rgb, np.array(mask, dtype=np.uint8)]), mode="RGBA")
    canvas.alpha_composite(moon, dest=(int(round(center[0] - radius)), int(round(center[1] - radius))))

    # Small four-point stars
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
        draw.polygon(pts, fill=(245, 185, 56, 235))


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
    """Draw an anti-aliased vector hero weather illustration inside ``box``."""
    x0, y0, x1, y1 = box
    w = x1 - x0
    h = y1 - y0
    icon_canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    _apply_radial_halo(icon_canvas, (w * 0.54, h * 0.46), w * 0.46, theme.icon_glow, 48)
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
            (221, 232, 250),
            (172, 194, 232),
        )
    elif code in {"101", "102", "103"}:
        _draw_sun_orb(icon_canvas, (w * 0.68, h * 0.34), w * 0.16, with_rays=True)
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.12), int(h * 0.28), int(w * 0.84), int(h * 0.76)),
            (226, 236, 252),
            (178, 204, 246),
        )
    elif code == "104":
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.24), int(h * 0.18), int(w * 0.88), int(h * 0.62)),
            (226, 232, 240),
            (196, 206, 220),
        )
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.10), int(h * 0.30), int(w * 0.82), int(h * 0.78)),
            (213, 226, 247),
            (168, 192, 232),
        )
    elif theme.mood == "thunder":
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.12), int(h * 0.16), int(w * 0.88), int(h * 0.64)),
            (199, 212, 244),
            (141, 158, 214),
        )
        bolt = [
            (w * 0.54, h * 0.56),
            (w * 0.43, h * 0.73),
            (w * 0.52, h * 0.73),
            (w * 0.44, h * 0.90),
            (w * 0.62, h * 0.69),
            (w * 0.52, h * 0.69),
        ]
        draw.polygon(bolt, fill=(245, 158, 11, 255))
        _draw_rounded_segment(draw, (w * 0.30, h * 0.69), (w * 0.25, h * 0.81), _s(5), (56, 118, 214, 235))
        _draw_rounded_segment(draw, (w * 0.69, h * 0.69), (w * 0.64, h * 0.81), _s(5), (56, 118, 214, 235))
    elif theme.mood == "rain":
        # Subtle warm glow circle peeking behind cloud like Stitch hero icon
        _draw_sun_orb(
            icon_canvas,
            (w * 0.69, h * 0.31),
            w * 0.11,
            with_rays=False,
            top_color=(255, 206, 174),
            bottom_color=(253, 168, 126),
        )
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.12), int(h * 0.18), int(w * 0.88), int(h * 0.66)),
            (213, 227, 255),
            (164, 196, 252),
        )
        drops = (
            ((w * 0.34, h * 0.70), (w * 0.29, h * 0.83)),
            ((w * 0.50, h * 0.70), (w * 0.44, h * 0.88)),
            ((w * 0.66, h * 0.70), (w * 0.61, h * 0.83)),
        )
        for p0, p1 in drops:
            _draw_rounded_segment(draw, p0, p1, _s(6), (26, 108, 206, 250))
    elif theme.mood == "snow":
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.12), int(h * 0.18), int(w * 0.88), int(h * 0.64)),
            (226, 240, 255),
            (182, 215, 248),
        )
        for cx, cy, sr in ((w * 0.32, h * 0.77, w * 0.055), (w * 0.51, h * 0.83, w * 0.065), (w * 0.69, h * 0.77, w * 0.055)):
            for deg in (0, 60, 120):
                rad = math.radians(deg)
                dx = math.cos(rad) * sr
                dy = math.sin(rad) * sr
                _draw_rounded_segment(draw, (cx - dx, cy - dy), (cx + dx, cy + dy), _s(2.4), (52, 140, 218, 240))
    elif theme.mood == "fog":
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.14), int(h * 0.18), int(w * 0.86), int(h * 0.58)),
            (224, 224, 220),
            (194, 192, 186),
        )
        for y_frac, x0_f, x1_f in ((0.66, 0.18, 0.78), (0.76, 0.25, 0.85), (0.86, 0.20, 0.72)):
            _draw_rounded_segment(
                draw,
                (w * x0_f, h * y_frac),
                (w * x1_f, h * y_frac),
                _s(5),
                (148, 144, 136, 225),
            )
    else:
        _draw_cloud_shape(
            icon_canvas,
            (int(w * 0.14), int(h * 0.24), int(w * 0.86), int(h * 0.72)),
            (221, 232, 248),
            (180, 200, 232),
        )

    target.alpha_composite(icon_canvas, dest=(x0, y0))


# --- Small UI & Bento vector icons (2x anti-aliased) ---


def _draw_pin_icon(draw: ImageDraw.ImageDraw, cx: float, cy: float, size: float, color: RGBColor) -> None:
    r = size * 0.34
    head_cy = cy - size * 0.12
    tip_y = cy + size * 0.44
    stroke = max(2, int(round(size * 0.12)))
    draw.polygon(
        [(cx - r * 0.88, head_cy + r * 0.35), (cx + r * 0.88, head_cy + r * 0.35), (cx, tip_y)],
        fill=color,
    )
    draw.ellipse((cx - r, head_cy - r, cx + r, head_cy + r), fill=color)
    inner_r = r * 0.42
    draw.ellipse((cx - inner_r, head_cy - inner_r, cx + inner_r, head_cy + inner_r), fill=_SURFACE_CARD)
    _ = stroke


def _draw_droplet_icon(draw: ImageDraw.ImageDraw, cx: float, cy: float, size: float, color: RGBColor) -> None:
    r = size * 0.28
    top = (cx, cy - size * 0.40)
    base_cy = cy + size * 0.14
    draw.polygon([top, (cx - r * 0.96, base_cy), (cx + r * 0.96, base_cy)], fill=color)
    draw.ellipse((cx - r, base_cy - r, cx + r, base_cy + r), fill=color)
    ir = r * 0.54
    draw.ellipse((cx - ir, base_cy - ir * 0.88, cx + ir, base_cy + ir * 1.1), fill=_SURFACE_TILE)
    draw.polygon(
        [(cx, cy - size * 0.18), (cx - ir * 0.88, base_cy), (cx + ir * 0.88, base_cy)],
        fill=_SURFACE_TILE,
    )


def _draw_info_spark_icon(draw: ImageDraw.ImageDraw, cx: float, cy: float, size: float, color: RGBColor) -> None:
    """Clean rounded info circle icon for non-rain weather summary strips."""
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
    """Draw a crisp horizontal arrow '→' independent of font glyph coverage."""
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
        # Sun-and-moon split motif (distinct from UV rays)
        draw.arc((cx - r * 1.05, cy - r * 0.95, cx + r * 0.25, cy + r * 0.35), start=0, end=360, fill=color, width=stroke)
        _draw_rounded_segment(draw, (cx - r * 0.85, cy + r * 0.82), (cx + r * 0.85, cy - r * 0.82), stroke, color)
        draw.arc((cx - r * 0.15, cy - r * 0.10, cx + r * 1.05, cy + r * 1.05), start=30, end=250, fill=color, width=stroke)
    elif kind == "humidity":
        _draw_droplet_icon(draw, cx, cy, size, color)
    elif kind == "wind":
        _draw_rounded_segment(draw, (cx - r * 1.10, cy - r * 0.45), (cx + r * 0.78, cy - r * 0.45), stroke, color)
        _draw_rounded_segment(draw, (cx - r * 1.10, cy), (cx + r * 1.10, cy), stroke, color)
        _draw_rounded_segment(draw, (cx - r * 0.72, cy + r * 0.45), (cx + r * 0.62, cy + r * 0.45), stroke, color)
    elif kind == "precip":
        # Mini rain cloud + 2 slanted drops
        draw.arc((cx - r * 1.15, cy - r * 0.75, cx + r * 0.15, cy + r * 0.45), start=120, end=330, fill=color, width=stroke)
        draw.arc((cx - r * 0.55, cy - r * 1.05, cx + r * 0.65, cy + r * 0.15), start=185, end=355, fill=color, width=stroke)
        draw.arc((cx + r * 0.05, cy - r * 0.65, cx + r * 1.15, cy + r * 0.45), start=240, end=65, fill=color, width=stroke)
        _draw_rounded_segment(draw, (cx - r * 0.75, cy + r * 0.36), (cx + r * 0.75, cy + r * 0.36), stroke, color)
        _draw_rounded_segment(draw, (cx - r * 0.35, cy + r * 0.68), (cx - r * 0.52, cy + r * 1.02), stroke, color)
        _draw_rounded_segment(draw, (cx + r * 0.32, cy + r * 0.68), (cx + r * 0.15, cy + r * 1.02), stroke, color)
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
        # Clean diagonal leaf outline + midrib
        draw.arc((cx - r * 0.95, cy - r * 0.95, cx + r * 1.15, cy + r * 1.15), start=180, end=275, fill=color, width=stroke)
        draw.arc((cx - r * 1.15, cy - r * 1.15, cx + r * 0.95, cy + r * 0.95), start=0, end=95, fill=color, width=stroke)
        _draw_rounded_segment(draw, (cx - r * 0.82, cy + r * 0.82), (cx + r * 0.68, cy - r * 0.68), stroke, color)
    else:  # trend / comparison bars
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
        color: RGBColor = (194, 65, 12)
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
        color = (29, 78, 216)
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
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: FontType,
    bg: RGBColor,
    fg: RGBColor,
    *,
    pad_x: float = 13,
    pad_y: float = 5,
    border: RGBColor | None = None,
    dot_color: RGBColor | None = None,
) -> tuple[int, int]:
    tw, th = _measure_size(draw, text, font)
    px = _s(pad_x)
    py = _s(pad_y)
    dot_space = _s(15) if dot_color else 0
    pill_w = tw + 2 * px + dot_space
    pill_h = max(th + 2 * py, _s(30))
    radius = pill_h // 2
    draw.rounded_rectangle(
        (x, y, x + pill_w, y + pill_h),
        radius=radius,
        fill=bg,
        outline=border,
        width=_s(1) if border else 0,
    )
    if dot_color:
        dr = _s(4.5)
        dcx = x + px + dr
        dcy = y + pill_h / 2.0
        draw.ellipse((dcx - dr, dcy - dr, dcx + dr, dcy + dr), fill=dot_color)
    _draw_text_centered(draw, (x + dot_space, y, x + pill_w, y + pill_h), text, font, fg)
    return int(pill_w), int(pill_h)


_ARROW_TOKEN = " → "
_ARROW_LEN = 20
_ARROW_GAP = 10


def _measure_value_width(draw: ImageDraw.ImageDraw, text: str, font: FontType) -> int:
    if _ARROW_TOKEN not in text:
        return _measure_size(draw, text, font)[0]
    parts = text.split(_ARROW_TOKEN)
    parts_w = sum(_measure_size(draw, part, font)[0] for part in parts)
    arrow_total = (len(parts) - 1) * _s(_ARROW_LEN + 2 * _ARROW_GAP)
    return parts_w + arrow_total


def _draw_value_line(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: FontType,
    fill: RGBColor,
) -> int:
    if _ARROW_TOKEN not in text:
        return _draw_text_top(draw, x, y, text, font, fill)[0]
    parts = text.split(_ARROW_TOKEN)
    cur_x = x
    sample_h = _measure_size(draw, "中雨", font)[1] or _s(30)
    arrow_cy = y + sample_h * 0.56
    for i, part in enumerate(parts):
        if part:
            pw, _ = _draw_text_top(draw, cur_x, y, part, font, fill)
            cur_x += pw
        if i < len(parts) - 1:
            cur_x += _s(_ARROW_GAP)
            _draw_inline_arrow(draw, cur_x, arrow_cy, _s(_ARROW_LEN), _INK_SECONDARY, max(2, _s(2.4)))
            cur_x += _s(_ARROW_LEN + _ARROW_GAP)
    return int(round(cur_x - x))


def _lerp_color(c0: RGBColor, c1: RGBColor, t: float) -> RGBColor:
    clamped = max(0.0, min(1.0, t))
    return (
        int(round(c0[0] + (c1[0] - c0[0]) * clamped)),
        int(round(c0[1] + (c1[1] - c0[1]) * clamped)),
        int(round(c0[2] + (c1[2] - c0[2]) * clamped)),
    )


def card_warning_banners(
    data: WeatherData, *, as_of: datetime | None = None
) -> tuple[list[WarningAlert], int]:
    active = active_weather_warnings(data, as_of=as_of or datetime.now(timezone.utc))
    visible = active[:2]
    return visible, len(active) - len(visible)


def render_weather_card(data: WeatherData, *, as_of: datetime | None = None) -> bytes:
    """Return a high-DPI PNG weather card styled after the Stitch editorial design."""
    visible_alerts, overflow = card_warning_banners(data, as_of=as_of)
    measure_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))

    # Fonts (logical px -> scaled internally at 2x)
    f_city = _font(36, bold=True)
    f_date = _font(22)
    f_pill = _font(19, bold=True)
    f_temp = _font(104)
    f_temp_unit = _font(28)
    f_cond = _font(32, bold=True)
    f_feels = _font(20)
    f_range = _font(21, bold=True)
    f_alert_pill = _font(18, bold=True)
    f_alert_text = _font(22, bold=True)
    f_summary = _font(22)
    f_tile_label = _font(20)
    f_tile_value = _font(30, bold=True)
    f_tile_badge = _font(18, bold=True)
    f_footer = _font(19)
    f_footer_attr = _font(17)

    theme = _MOOD_THEMES[_mood_for_icon(data.now_icon)]
    day = data.get_current_daily_forecast()

    # --- 1. Pre-measure Header ---
    source_pill_text = _source_pill_label(str(data.source))
    source_pill_w = _measure_size(measure_draw, source_pill_text, f_pill)[0] + _s(2 * 14 + 16)
    pin_slot_w = _s(34)
    city_max_w = _s(_INNER_W) - pin_slot_w - source_pill_w - _s(20)
    city_lines = _clamp_lines(
        measure_draw,
        _wrapped_lines(measure_draw, data.location_name or "未知地点", f_city, max(city_max_w, _s(220))),
        f_city,
        max(city_max_w, _s(220)),
        2,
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
    alert_layouts: list[tuple[str, str, str]] = []  # (level, pill_label, text)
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
        pill_w = _measure_size(measure_draw, pill_label, f_alert_pill)[0] + _s(2 * 12)
        msg_max_w = _s(_INNER_W) - _s(28 + 14 + 22) - pill_w
        wrapped_msg = _clamp_lines(
            measure_draw,
            _wrapped_lines(measure_draw, full_msg, f_alert_text, max(msg_max_w, _s(200))),
            f_alert_text,
            max(msg_max_w, _s(200)),
            2,
        )
        alert_layouts.append((alert.level, pill_label, "\n".join(wrapped_msg)))
        alert_heights.append(max(_s(64), _s(28) + len(wrapped_msg) * _s(32)))
    overflow_text = f"另有 {overflow} 条预警" if overflow else ""
    overflow_gap = _s(8)
    overflow_h = _measure_size(measure_draw, overflow_text, f_footer)[1] if overflow_text else 0

    # --- 4. Pre-measure Summary Strip ---
    raw_summary = " ".join(_summary_lines(data))
    summary_lines: list[str] = []
    if raw_summary:
        sum_max_w = _s(_INNER_W) - _s(24 + 34 + 22)
        summary_lines = _clamp_lines(
            measure_draw,
            _wrapped_lines(measure_draw, raw_summary, f_summary, sum_max_w),
            f_summary,
            sum_max_w,
            3,
        )
    summary_h = (_s(30) + len(summary_lines) * _s(32)) if summary_lines else 0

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
                _measure_size(measure_draw, item.badge.text, f_tile_badge)[0] + _s(2 * 11 + 14)
                if item.badge
                else 0
            )
            trend_w = _s(34) if item.trend else 0
            single_w = _measure_value_width(measure_draw, item.value, f_tile_value)
            inline_badge = single_w + badge_w + trend_w <= inner_tile_w
            val_max_w = inner_tile_w - (badge_w + trend_w if inline_badge else 0)
            if _ARROW_TOKEN in item.value and single_w <= val_max_w:
                v_lines = [item.value]
            else:
                v_lines = _clamp_lines(
                    measure_draw,
                    _wrapped_lines(measure_draw, item.value, f_tile_value, max(val_max_w, _s(140))),
                    f_tile_value,
                    max(val_max_w, _s(140)),
                    2,
                )
            extra_badge_row = _s(36) if (item.badge and not inline_badge) else 0
            th = _s(22 + 28 + 14) + len(v_lines) * _s(38) + extra_badge_row + _s(22)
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
            measure_draw,
            _wrapped_lines(measure_draw, attr_text, f_footer_attr, _s(_INNER_W - 20)),
            f_footer_attr,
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
    if bento_total_h:
        panel_content_h += sec_gap + bento_total_h
    panel_content_h += _s(30) + footer_h + _s(_PAD_BOTTOM)

    canvas_w_2x = _s(_CANVAS_W)
    panel_w_2x = _s(_PANEL_W)
    panel_x0 = _s(_OUTER_MARGIN)
    panel_y0 = _s(_OUTER_MARGIN)
    canvas_h_2x = panel_content_h + 2 * _s(_OUTER_MARGIN)

    # --- Render Canvas + Soft Ambient Drop Shadow ---
    canvas = Image.new("RGBA", (canvas_w_2x, canvas_h_2x), (*_BG_CANVAS, 255))

    shadow_layer = Image.new("RGBA", (canvas_w_2x, canvas_h_2x), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow_layer)
    shadow_draw.rounded_rectangle(
        (panel_x0, panel_y0 + _s(6), panel_x0 + panel_w_2x, panel_y0 + panel_content_h + _s(8)),
        radius=_s(_PANEL_RADIUS),
        fill=(11, 11, 11, 16),
    )
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=_s(14)))
    canvas.alpha_composite(shadow_layer)

    # --- Render Panel Surface with Top Atmospheric Halo ---
    panel = Image.new("RGBA", (panel_w_2x, panel_content_h), (*_SURFACE_CARD, 255))
    _apply_radial_halo(
        panel,
        center=(panel_w_2x * 0.84, _s(120)),
        radius=_s(420),
        color=theme.halo_primary,
        max_alpha=155,
    )
    _apply_radial_halo(
        panel,
        center=(panel_w_2x * 0.16, _s(160)),
        radius=_s(310),
        color=theme.halo_secondary,
        max_alpha=110,
    )
    panel_mask = _rounded_mask((panel_w_2x, panel_content_h), radius=_s(_PANEL_RADIUS))
    panel.putalpha(panel_mask)
    canvas.alpha_composite(panel, dest=(panel_x0, panel_y0))

    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (panel_x0, panel_y0, panel_x0 + panel_w_2x - 1, panel_y0 + panel_content_h - 1),
        radius=_s(_PANEL_RADIUS),
        outline=_BORDER_PANEL,
        width=_s(1.5),
    )

    content_x = panel_x0 + _s(_PAD_X)
    content_right = panel_x0 + panel_w_2x - _s(_PAD_X)
    y = panel_y0 + _s(_PAD_TOP)

    # --- Draw 1. Header Bar ---
    _draw_pin_icon(draw, content_x + _s(12), y + _s(20), _s(24), theme.accent)
    city_y = y
    for line in city_lines:
        _ = _draw_text_top(draw, content_x + pin_slot_w, city_y, line, f_city, _INK_PRIMARY)
        city_y += city_line_h
    _ = _draw_text_top(draw, content_x + pin_slot_w, city_y + _s(6), date_text, f_date, _INK_SECONDARY)

    _ = _draw_pill(
        draw,
        content_right - source_pill_w,
        y + _s(4),
        source_pill_text,
        f_pill,
        bg=_SURFACE_TILE,
        fg=_INK_SECONDARY,
        pad_x=14,
        pad_y=7,
        border=_BORDER_TILE,
        dot_color=theme.accent,
    )
    y += header_h + _s(22)

    # --- Draw 2. Hero Realtime Weather Area ---
    hero_y = y
    temp_str = f"{now_temp_num}°"
    temp_w, _ = _draw_text_top(draw, content_x, hero_y, temp_str, f_temp, _INK_PRIMARY)
    _ = _draw_text_top(draw, content_x + temp_w - _s(4), hero_y + _s(58), "C", f_temp_unit, _INK_MUTED)

    cond_y = hero_y + _s(112)
    cond_w, cond_h = _draw_text_top(draw, content_x, cond_y, condition_text, f_cond, _INK_PRIMARY)
    if feels_text:
        _ = _draw_pill(
            draw,
            content_x + cond_w + _s(16),
            cond_y + max(0, (cond_h - _s(34)) // 2),
            feels_text,
            f_feels,
            bg=_SURFACE_PILL,
            fg=_INK_SECONDARY,
            pad_x=14,
            pad_y=6,
            border=_BORDER_TILE,
        )

    if day is not None:
        range_y = cond_y + _s(54)
        min_str = f"{_fmt(day.temp_min)}°"
        max_str = f"{_fmt(day.temp_max)}°"
        min_w, min_h = _draw_text_top(draw, content_x, range_y, min_str, f_range, _INK_SECONDARY)
        bar_x0 = content_x + min_w + _s(16)
        bar_w = _s(236)
        bar_h = _s(10)
        bar_cy = range_y + min_h // 2 + _s(1)
        bar_y0 = bar_cy - bar_h // 2
        _draw_linear_gradient_bar(
            canvas,
            (bar_x0, bar_y0, bar_x0 + bar_w, bar_y0 + bar_h),
            (36, 116, 210),
            (253, 117, 64),
        )
        span = day.temp_max - day.temp_min
        ratio = 0.5 if span <= 0 else max(0.0, min(1.0, (data.now_temp - day.temp_min) / span))
        dot_x = bar_x0 + ratio * bar_w
        outer_r = _s(9.5)
        inner_r = _s(6.5)
        draw.ellipse((dot_x - outer_r, bar_cy - outer_r, dot_x + outer_r, bar_cy + outer_r), fill=_SURFACE_CARD)
        dot_color = _lerp_color((36, 116, 210), (253, 117, 64), ratio)
        draw.ellipse((dot_x - inner_r, bar_cy - inner_r, dot_x + inner_r, bar_cy + inner_r), fill=dot_color)
        _ = _draw_text_top(draw, bar_x0 + bar_w + _s(16), range_y, max_str, f_range, _INK_SECONDARY)

    hero_icon_size = _s(196)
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
        bg, bar_col, p_bg, p_fg, t_fg = _alert_colors(level)
        banner_w = content_right - content_x
        banner_img = Image.new("RGBA", (banner_w, ah), (*bg, 255))
        banner_draw = ImageDraw.Draw(banner_img)
        banner_draw.rectangle((0, 0, _s(7), ah), fill=(*bar_col, 255))
        banner_img.putalpha(_rounded_mask((banner_w, ah), radius=_s(18)))
        canvas.alpha_composite(banner_img, dest=(content_x, y))
        pw, _ = _draw_pill(
            draw,
            content_x + _s(24),
            y + (ah - _s(34)) // 2,
            pill_label,
            f_alert_pill,
            bg=p_bg,
            fg=p_fg,
            pad_x=12,
            pad_y=5,
        )
        msg_lines = wrapped_msg.split("\n")
        msg_block_h = len(msg_lines) * _s(32)
        msg_y = y + (ah - msg_block_h) // 2 + _s(3)
        msg_x = content_x + _s(24) + pw + _s(14)
        for line in msg_lines:
            _ = _draw_text_top(draw, msg_x, msg_y, line, f_alert_text, t_fg)
            msg_y += _s(32)
        y += ah
    if overflow_text:
        y += overflow_gap
        _ = _draw_text_top(draw, content_x + _s(24), y, overflow_text, f_footer, _INK_SECONDARY)
        y += overflow_h

    # --- Draw 4. Summary Strip ---
    if summary_h:
        y += sec_gap
        draw.rounded_rectangle(
            (content_x, y, content_right, y + summary_h),
            radius=_s(18),
            fill=_SURFACE_TILE,
            outline=_BORDER_TILE,
            width=_s(1),
        )
        if theme.mood in {"rain", "thunder", "snow"}:
            _draw_droplet_icon(draw, content_x + _s(34), y + summary_h / 2.0, _s(26), theme.accent)
        else:
            _draw_info_spark_icon(draw, content_x + _s(34), y + summary_h / 2.0, _s(24), theme.accent)
        sy = y + (summary_h - len(summary_lines) * _s(32)) // 2 + _s(3)
        for line in summary_lines:
            _ = _draw_text_top(draw, content_x + _s(60), sy, line, f_summary, _INK_PRIMARY)
            sy += _s(32)
        y += summary_h

    # --- Draw 5. Bento Metrics Grid ---
    for r_idx, row_layouts in enumerate(tile_rows):
        y += sec_gap if r_idx == 0 else row_gap
        tx = content_x
        row_h = row_layouts[0].height
        for tl in row_layouts:
            draw.rounded_rectangle(
                (tx, y, tx + tl.width, y + row_h),
                radius=_s(22),
                fill=_SURFACE_TILE,
                outline=_BORDER_TILE,
                width=_s(1),
            )
            pad_tile = _s(24)
            _draw_bento_icon(
                draw,
                tl.item.icon,
                tx + pad_tile + _s(11),
                y + _s(22) + _s(12),
                _s(22),
                _INK_SECONDARY,
            )
            _ = _draw_text_top(draw, tx + pad_tile + _s(30), y + _s(22), tl.item.label, f_tile_label, _INK_SECONDARY)

            vy = y + _s(22 + 28 + 14)
            last_w = 0
            for v_line in tl.value_lines:
                last_w = _draw_value_line(draw, tx + pad_tile, vy, v_line, f_tile_value, _INK_PRIMARY)
                vy += _s(38)

            if tl.item.badge is not None:
                if tl.inline_badge:
                    bx = tx + pad_tile + last_w + _s(12)
                    by = y + _s(22 + 28 + 14) + _s(3)
                else:
                    bx = tx + pad_tile
                    by = vy + _s(4)
                _ = _draw_pill(
                    draw,
                    bx,
                    by,
                    tl.item.badge.text,
                    f_tile_badge,
                    bg=tl.item.badge.bg,
                    fg=tl.item.badge.fg,
                    pad_x=11,
                    pad_y=4,
                )

            if tl.item.trend is not None:
                arrow_cx = tx + pad_tile + last_w + _s(22)
                arrow_cy = y + _s(22 + 28 + 14) + _s(18)
                _draw_trend_arrow(draw, arrow_cx, arrow_cy, _s(24), tl.item.trend)

            tx += tl.width + col_gap
        y += row_h

    # --- Draw 6. Footer ---
    y += _s(30)
    draw.line([(content_x, y), (content_right, y)], fill=_DIVIDER, width=_s(1.2))
    fy = y + _s(22)
    meta_w, _ = _measure_size(draw, footer_meta, f_footer)
    _ = _draw_text_top(draw, (canvas_w_2x - meta_w) / 2.0, fy, footer_meta, f_footer, _INK_SECONDARY)
    fy += _s(30)
    for line in attr_lines:
        lw, _ = _measure_size(draw, line, f_footer_attr)
        _ = _draw_text_top(draw, (canvas_w_2x - lw) / 2.0, fy, line, f_footer_attr, _INK_MUTED)
        fy += _s(25)

    final_img = canvas.convert("RGB").resize((_CANVAS_W, canvas_h_2x // _SCALE), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    final_img.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
