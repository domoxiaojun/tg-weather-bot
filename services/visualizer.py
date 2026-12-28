"""High-craft dark frosted-glass weather chart renderer.

Renders 2x supersampled (3240x2160 -> 1620x1080) PNG charts for hourly rain,
hourly temperature, daily temperature, minutely rain, ocean tide, and typhoon
tracks using pure Pillow + NumPy with bundled CJK rounded typography.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from math import ceil, cos, floor, log10, pow as fpow, radians, sin, sqrt
import os
import threading
from typing import cast, final, SupportsIndex

from loguru import logger
import numpy as np
from PIL import Image, ImageDraw

from domain.locations import haversine_distance_km
from domain.models import TideForecast, TropicalStorm, TyphoonWindRadius, WeatherData
from services import chart_canvas as cc
from services.chart_canvas import LegendStyle, RGBAColor, RGBColor, s, sf

type FloatArray = np.ndarray[tuple[int], np.dtype[np.float64]]
type IntArray = np.ndarray[tuple[int], np.dtype[np.intp]]
type BoolArray = np.ndarray[tuple[int], np.dtype[np.bool_]]


def number_at(values: FloatArray | IntArray, index: SupportsIndex) -> float:
    """NumPy item() is untyped even with a known numeric dtype and scalar index."""
    return float(cast(float, values.item(int(index))))


def pchip_interpolate(x: FloatArray, y: FloatArray, x_eval: FloatArray) -> FloatArray:
    """Monotone piecewise cubic Hermite interpolation (Fritsch-Carlson / PCHIP).

    Pure-NumPy replacement for ``scipy.interpolate.PchipInterpolator`` — zero
    overshoot on sharp weather transitions and mathematically equivalent.
    """
    n = len(x)
    if n < 2:
        return cast(FloatArray, np.full_like(x_eval, number_at(y, 0) if n == 1 else np.nan, dtype=np.float64))
    h = np.diff(x).astype(np.float64)
    if np.any(h <= 0):
        raise ValueError("x must be strictly increasing")
    delta = cast(FloatArray, np.diff(y).astype(np.float64) / h)
    if n == 2:
        d0 = number_at(delta, 0)
        return cast(FloatArray, number_at(y, 0) + d0 * (x_eval - number_at(x, 0)))

    d = np.zeros(n, dtype=np.float64)
    for k in range(1, n - 1):
        d_prev = number_at(delta, k - 1)
        d_next = number_at(delta, k)
        if d_prev * d_next > 0.0:
            h_prev = number_at(h, k - 1)
            h_next = number_at(h, k)
            w1 = 2.0 * h_next + h_prev
            w2 = h_next + 2.0 * h_prev
            d[k] = (w1 + w2) / (w1 / d_prev + w2 / d_next)

    def _edge_slope(h0: float, h1: float, m0: float, m1: float) -> float:
        slope = ((2.0 * h0 + h1) * m0 - h0 * m1) / (h0 + h1)
        if slope * m0 <= 0.0:
            return 0.0
        if (m0 * m1 <= 0.0) and abs(slope) > abs(3.0 * m0):
            return 3.0 * m0
        return slope

    d[0] = _edge_slope(number_at(h, 0), number_at(h, 1), number_at(delta, 0), number_at(delta, 1))
    d[n - 1] = _edge_slope(
        number_at(h, n - 2), number_at(h, n - 3), number_at(delta, n - 2), number_at(delta, n - 3)
    )

    idx = cast(IntArray, np.clip(np.searchsorted(x, x_eval, side="right") - 1, 0, n - 2))
    hk = h[idx]
    t = (x_eval - x[idx]) / hk
    t2 = t * t
    t3 = t2 * t
    h00 = 2.0 * t3 - 3.0 * t2 + 1.0
    h10 = t3 - 2.0 * t2 + t
    h01 = -2.0 * t3 + 3.0 * t2
    h11 = t3 - t2
    return cast(FloatArray, h00 * y[idx] + h10 * hk * d[idx] + h01 * y[idx + 1] + h11 * hk * d[idx + 1])


# Logical layout geometry (1620 x 1080 space; scaled via cc.s / cc.sf)
_PANEL_BOX: tuple[float, float, float, float] = (56.0, 178.0, 1564.0, 1002.0)
_PLOT_LEFT = 152.0
_PLOT_RIGHT = 1514.0
_PLOT_TOP = 260.0
_PLOT_BOTTOM = 934.0


@dataclass(frozen=True)
class RainSpellAnnotation:
    head: int
    tail: int
    label: str
    value: float
    is_amount: bool


@final
class Visualizer:
    _cjk_font_family: str | None = None
    _weight_regular: int = 400
    _weight_bold: int = 700
    _style_lock = threading.Lock()
    _style_ready = False
    HOURLY_POINT_LIMIT = 24
    _WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    FIGSIZE = (10.8, 7.2)
    DPI = 150
    BAR_WIDTH = 0.64

    _CJK_FONT_CANDIDATES = (
        (
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        ),
        (
            "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
            "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
        ),
        (
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        ),
        (
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
        ),
        (
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ),
        (
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
        ),
        (
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        ),
        (
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        ),
        (
            "/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc",
            "/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc",
        ),
    )

    _BUNDLED_FONT_DIR = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "resources",
        "fonts",
    )

    @classmethod
    def _discover_bundled_fonts(cls) -> tuple[tuple[str, str], ...]:
        pair = cc.discover_bundled_font_pair()
        return (pair,) if pair is not None else ()

    @classmethod
    def _setup_style(cls) -> None:
        """Detect bundled/system CJK font metadata via the real Pillow font path."""
        with cls._style_lock:
            if cls._style_ready:
                return
            prim_reg, prim_bold, _fb_reg = cc.pillow_font_status()
            if prim_reg:
                cls._cjk_font_family = os.path.splitext(os.path.basename(prim_reg))[0]
                cls._weight_regular = 400
                cls._weight_bold = 700 if (prim_bold and prim_bold != prim_reg) else 400
            cls._style_ready = True

    @classmethod
    def font_status(cls) -> tuple[str | None, int, int]:
        """Selected font and weights for the container smoke check."""
        cls._setup_style()
        return cls._cjk_font_family, cls._weight_regular, cls._weight_bold

    # --- Formatting & data helper methods (also used by tests) ---

    @staticmethod
    def _rain_rate_word(rate_mm_h: float) -> str:
        if rate_mm_h >= 16:
            return "暴雨"
        if rate_mm_h >= 8:
            return "大雨"
        if rate_mm_h >= 2.5:
            return "中雨"
        if rate_mm_h >= 1:
            return "小雨"
        if rate_mm_h > 0:
            return "毛毛雨"
        return "无降水"

    @staticmethod
    def _rain_rate_color(rate_mm_h: float) -> RGBColor:
        if rate_mm_h >= 16:
            return (244, 63, 94)    # rose alert
        if rate_mm_h >= 8:
            return (167, 139, 250)  # violet heavy
        if rate_mm_h >= 2.5:
            return (56, 189, 248)   # sky moderate
        if rate_mm_h > 0:
            return (125, 211, 252)  # light cyan
        return cc.INK_SECONDARY

    @staticmethod
    def _precip_spells(series: FloatArray, limit: int = 3) -> list[list[int]]:
        """Segment hourly precipitation into contiguous spells sorted by total volume."""
        spells: list[list[int]] = []
        current: list[int] = []
        for index, value in enumerate(series):
            if np.isfinite(value) and value > 0:
                current.append(index)
            elif current:
                spells.append(current)
                current = []
        if current:
            spells.append(current)
        spells.sort(key=lambda spell: float(np.nansum(series[spell[0]:spell[-1] + 1])), reverse=True)
        return sorted(spells[:limit], key=lambda spell: spell[0])

    @staticmethod
    def _strip_tz(times: Sequence[datetime]) -> list[datetime]:
        return [t.replace(tzinfo=None) for t in times]

    @staticmethod
    def _format_number(value: float, decimals: int = 1) -> str:
        rounded = round(float(value), decimals)
        if abs(rounded - round(rounded)) < 1e-9:
            return str(int(round(rounded)))
        return f"{rounded:.{decimals}f}".rstrip("0").rstrip(".")

    @classmethod
    def _format_temperature(cls, value: float) -> str:
        return f"{cls._format_number(value)}°"

    @staticmethod
    def _format_daily_temperature(value: float) -> str:
        """Whole-degree rounding for multi-day forecasts (consistent across v1 floats and v7 ints)."""
        return f"{int(round(float(value)))}°"

    @staticmethod
    def rain_label_mask(probability: FloatArray, precipitation: FloatArray) -> BoolArray:
        """Hours whose exact rain values are meaningful enough to highlight."""
        probability_signal = np.isfinite(probability) & (probability >= 40)
        precipitation_signal = np.isfinite(precipitation) & (precipitation >= 0.5)
        return probability_signal | precipitation_signal

    @classmethod
    def format_precip_label(cls, value: float, style: str) -> str:
        del style
        return cls._format_number(value)

    @staticmethod
    def _display_location(location: str, max_length: int = 24) -> str:
        compact = " ".join(str(location).split())
        if len(compact) <= max_length:
            return compact
        return f"{compact[:max_length - 1]}…"

    @staticmethod
    def _finite_runs(values: FloatArray) -> list[IntArray]:
        finite = cast(BoolArray, np.isfinite(values))
        runs: list[IntArray] = []
        run_start: int | None = None
        for index, is_finite in enumerate(finite):
            if is_finite and run_start is None:
                run_start = index
            if run_start is not None and (not is_finite or index == len(values) - 1):
                run_end = index if is_finite and index == len(values) - 1 else index - 1
                runs.append(np.arange(run_start, run_end + 1))
                run_start = None
        return runs

    @classmethod
    def _smooth_segments(cls, x: FloatArray, values: FloatArray) -> list[tuple[FloatArray, FloatArray]]:
        segments: list[tuple[FloatArray, FloatArray]] = []
        for indices in cls._finite_runs(values):
            segment_x = cast(FloatArray, x[indices])
            segment_y = cast(FloatArray, values[indices])
            if len(indices) >= 3:
                smooth_x = np.linspace(
                    number_at(segment_x, 0),
                    number_at(segment_x, -1),
                    max(28, len(indices) * 16),
                )
                try:
                    smooth_y = pchip_interpolate(segment_x, segment_y, smooth_x)
                    segments.append((smooth_x, smooth_y))
                    continue
                except (TypeError, ValueError):
                    pass
            segments.append((segment_x, segment_y))
        return segments

    @staticmethod
    def _nice_ticks(vmin: float, vmax: float, target_count: int = 5, *, integer_only: bool = False) -> list[float]:
        span = max(1e-6, vmax - vmin)
        raw_step = span / max(1, target_count - 1)
        magnitude = fpow(10.0, float(floor(log10(raw_step))))
        candidates = (1.0, 2.0, 2.5, 5.0, 10.0) if not integer_only else (1.0, 2.0, 5.0, 10.0)
        step = candidates[-1] * magnitude
        for factor in candidates:
            candidate = factor * magnitude
            if integer_only and candidate < 1.0:
                continue
            if candidate >= raw_step * 0.88:
                step = candidate
                break
        if integer_only:
            step = max(1.0, round(step))
        start = ceil((vmin - 1e-9) / step) * step
        ticks: list[float] = []
        val = start
        while val <= vmax + 1e-9 and len(ticks) < 10:
            ticks.append(float(round(val, 6)))
            val += step
        if not ticks:
            ticks = [float(vmin), float(vmax)]
        return ticks

    # --- Pure annotation planners (cleanly testable without UI mocks) ---

    @classmethod
    def plan_hourly_temp_annotations(cls, actual: FloatArray) -> list[tuple[int, str]]:
        """Plan glanceable labels: 现在 + 最高 + 最低 (2~3 points)."""
        if not len(actual) or not np.any(np.isfinite(actual)):
            return []
        hi_i = int(np.nanargmax(actual))
        lo_i = int(np.nanargmin(actual))
        planned: list[tuple[int, str]] = []
        for idx in sorted({0, hi_i, lo_i}):
            val = number_at(actual, idx)
            if not np.isfinite(val):
                continue
            if idx == 0:
                prefix = "现在 "
            elif idx == hi_i:
                prefix = "高 "
            elif idx == lo_i:
                prefix = "低 "
            else:
                prefix = ""
            planned.append((idx, f"{prefix}{cls._format_temperature(val)}"))
        return planned

    @classmethod
    def plan_hourly_rain_spells(
        cls,
        precip_series: FloatArray | None,
        precip_style: str,
        *,
        limit: int = 3,
    ) -> list[RainSpellAnnotation]:
        """Plan up to `limit` significant rain spells with aggregate amount or peak intensity."""
        if precip_series is None or not np.any(np.isfinite(precip_series)):
            return []
        planned: list[RainSpellAnnotation] = []
        for spell in cls._precip_spells(precip_series, limit=limit):
            head, tail = spell[0], spell[-1]
            values = precip_series[head:tail + 1]
            values = values[np.isfinite(values)]
            if not len(values):
                continue
            if precip_style == "amount":
                val = float(np.sum(values))
                label = f"{cls._format_number(val)}mm"
                planned.append(RainSpellAnnotation(head, tail, label, val, True))
            else:
                val = float(np.max(values))
                label = cls._rain_rate_word(val)
                planned.append(RainSpellAnnotation(head, tail, label, val, False))
        return planned

    @staticmethod
    def plan_daily_temp_emphasis(
        highs: FloatArray,
        lows: FloatArray,
        focus_idx: int = 0,
    ) -> tuple[set[int], set[int]]:
        """Return (high_indices, low_indices) emphasized on daily temperature bars."""
        if not len(highs) or not len(lows):
            return (set(), set())
        anchor = focus_idx if 0 <= focus_idx < len(highs) else 0
        hottest = int(np.argmax(highs))
        coolest = int(np.argmin(lows))
        return ({anchor, hottest}, {anchor, coolest})

    # --- Shared Canvas Helpers ---

    @classmethod
    def _create_scene(
        cls,
        atmosphere: str,
        *,
        kicker: str,
        title: str,
        subtitle: str,
        metrics: Sequence[tuple[str, str, RGBColor | None]],
    ) -> tuple[Image.Image, tuple[float, float, float, float]]:
        cls._setup_style()
        atmo = cc.ATMOSPHERES.get(atmosphere, cc.ATMOSPHERES["rain"])
        canvas = cc.create_scene_backdrop(atmosphere, _PANEL_BOX)
        _ = cc.draw_header(
            canvas,
            kicker=kicker,
            title=title,
            subtitle=subtitle,
            metrics=metrics,
            accent_color=atmo.accent,
        )
        panel_px = (
            sf(_PANEL_BOX[0]),
            sf(_PANEL_BOX[1]),
            sf(_PANEL_BOX[2]),
            sf(_PANEL_BOX[3]),
        )
        return canvas, panel_px

    @classmethod
    def _draw_time_backdrop(
        cls,
        canvas: Image.Image,
        times: Sequence[datetime],
        *,
        plot_left: float,
        plot_right: float,
        plot_top: float,
        plot_bottom: float,
        now_at_start: bool = True,
        show_dates: bool = True,
    ) -> tuple[Callable[[float], float], float]:
        """Draw day separators, night bands, date pills, and bottom time ticks.

        Returns ``(x_to_px, slot_width_px)``.
        """
        count = len(times)
        span_left = sf(plot_left)
        span_right = sf(plot_right)
        top_px = sf(plot_top)
        bot_px = sf(plot_bottom)
        slot_w = (span_right - span_left) / max(1, count)

        def x_to_px(index: float) -> float:
            return span_left + (index + 0.5) * slot_w

        # Tight local overlay for night tint, day sheen, dividers, and "Now" marker
        groups: list[tuple[int, int, datetime]] = []
        start = 0
        for idx in range(1, count + 1):
            if idx == count or times[idx].date() != times[start].date():
                groups.append((start, idx - 1, times[start]))
                start = idx

        with cc.alpha_overlay(canvas, (span_left - s(4), top_px - s(12), span_right + s(4), bot_px + s(2))) as (bd, ox, oy):
            for idx, dt in enumerate(times):
                if dt.hour >= 20 or dt.hour < 6:
                    bx0 = span_left + idx * slot_w - ox
                    bx1 = bx0 + slot_w
                    bd.rectangle((bx0, top_px - oy, bx1, bot_px - oy), fill=cc.NIGHT_BAND)

            for g_idx, (first, last, _day) in enumerate(groups):
                gx0 = span_left + first * slot_w - ox
                gx1 = span_left + (last + 1) * slot_w - ox
                if g_idx % 2 == 1:
                    bd.rectangle((gx0, top_px - oy, gx1, bot_px - oy), fill=(255, 255, 255, 8))
                if first > 0:
                    cc.draw_dashed_line(
                        bd,
                        (gx0, top_px - s(10) - oy),
                        (gx0, bot_px - oy),
                        cc.DAY_DIVIDER,
                        s(1.2),
                        dash=s(6),
                        gap=s(6),
                    )
            if now_at_start and count > 0:
                now_x = x_to_px(0.0) - ox
                bd.rectangle(
                    (now_x - s(1.5), top_px - oy, now_x + s(1.5), bot_px - oy),
                    fill=(255, 255, 255, 58),
                )

        # Top date pills (centered per day span when wide enough)
        if show_dates:
            date_y = sf(plot_top - 32.0)
            for first, last, day in groups:
                if last - first + 1 < 2 and count > 6:
                    continue
                cx = span_left + ((first + last + 1) / 2.0) * slot_w
                label = f"{day.month:02d}/{day.day:02d} {cls._WEEKDAYS[day.weekday()]}"
                _ = cc.draw_pill(
                    canvas,
                    cx,
                    date_y,
                    label,
                    bg=(255, 255, 255, 16),
                    border=(255, 255, 255, 30),
                    fg=cc.INK_SECONDARY,
                    font_size=14,
                    pad_x=11,
                    pad_y=4,
                    bold=False,
                )

        # X-axis tick labels (~5-6 sparse ticks)
        step = max(1, (count + 4) // 5)
        tick_indices = list(range(0, count, step))
        if tick_indices[-1] != count - 1:
            if (count - 1) - tick_indices[-1] < max(2, step // 2):
                tick_indices[-1] = count - 1
            else:
                tick_indices.append(count - 1)

        tick_y = bot_px + s(18)
        for idx in tick_indices:
            tx = x_to_px(float(idx))
            is_now = now_at_start and idx == 0
            label = "现在" if is_now else f"{times[idx].strftime('%H')}时"
            _ = cc.draw_text(
                canvas,
                tx,
                tick_y,
                label,
                16,
                cc.INK_PRIMARY if is_now else cc.INK_MUTED,
                bold=is_now,
                anchor="mt",
            )

        return x_to_px, slot_w

    @classmethod
    def _draw_horizontal_grid(
        cls,
        canvas: Image.Image,
        y_ticks: Sequence[tuple[float, str]],
        y_to_px: Callable[[float], float],
        *,
        left: float = _PLOT_LEFT,
        right: float = _PLOT_RIGHT,
        baseline_value: float | None = None,
        unit_label: str | None = None,
    ) -> None:
        lx0 = sf(left)
        lx1 = sf(right)
        if y_ticks:
            ys = [y_to_px(val) for val, _ in y_ticks]
            with cc.alpha_overlay(canvas, (lx0 - 2, min(ys) - s(4), lx1 + 2, max(ys) + s(4))) as (ld, ox, oy):
                for val, _ in y_ticks:
                    py = y_to_px(val) - oy
                    is_base = baseline_value is not None and abs(val - baseline_value) < 1e-6
                    if is_base:
                        ld.line([(lx0 - ox, py), (lx1 - ox, py)], fill=(255, 255, 255, 56), width=s(1.4))
                    else:
                        cc.draw_dashed_line(ld, (lx0 - ox, py), (lx1 - ox, py), cc.GRID_LINE, s(1.0), dash=s(6), gap=s(6))

        label_x = lx0 - s(14)
        for val, text in y_ticks:
            py = y_to_px(val)
            _ = cc.draw_text(canvas, label_x, py, text, 15, cc.INK_MUTED, bold=False, anchor="rm")
        if unit_label:
            _ = cc.draw_text(
                canvas,
                lx0 - s(14),
                sf(_PLOT_TOP - 32.0),
                unit_label,
                14,
                cc.INK_SECONDARY,
                bold=True,
                anchor="rm",
            )

    @classmethod
    def _draw_safely(cls, draw_fn: Callable[[WeatherData], bytes | None], data: WeatherData) -> bytes | None:
        try:
            return draw_fn(data)
        except Exception:
            logger.exception("Chart rendering failed")
            return None

    # --- Public Entry Points ---

    @classmethod
    def draw_hourly_temp_chart(cls, data: WeatherData) -> bytes | None:
        return cls._draw_safely(cls._render_hourly_temp_chart, data)

    @classmethod
    def draw_hourly_rain_chart(cls, data: WeatherData) -> bytes | None:
        return cls._draw_safely(cls._render_hourly_rain_chart, data)

    @classmethod
    def draw_daily_temp_chart(
        cls,
        data: WeatherData,
        *,
        highlight_day: int = 0,
    ) -> bytes | None:
        try:
            return cls._render_daily_temp_chart(data, highlight_day=highlight_day)
        except Exception:
            logger.exception("Chart rendering failed")
            return None

    @classmethod
    def draw_minutely_rain_chart(cls, data: WeatherData) -> bytes | None:
        return cls._draw_safely(cls._render_minutely_rain_chart, data)

    @classmethod
    def draw_tide_chart(cls, forecast: TideForecast) -> bytes | None:
        try:
            return cls._render_tide_chart(forecast)
        except Exception:
            logger.exception("Tide chart rendering failed")
            return None

    @classmethod
    def draw_typhoon_track_chart(
        cls,
        storm: TropicalStorm,
        user_lon: float | None = None,
        user_lat: float | None = None,
    ) -> bytes | None:
        try:
            return cls._render_typhoon_track_chart(storm, user_lon, user_lat)
        except Exception:
            logger.exception("Typhoon track rendering failed")
            return None

    # --- Chart 1: Hourly Precipitation ---

    @classmethod
    def _render_hourly_rain_chart(cls, data: WeatherData) -> bytes | None:
        result = data.get_hourly_rain_plot_data()
        if not result or len(result) < 2:
            return None
        times = list(result[0][:cls.HOURLY_POINT_LIMIT])
        pops = list(result[1][:cls.HOURLY_POINT_LIMIT])
        precips = (
            list(result[2][:cls.HOURLY_POINT_LIMIT])
            if len(result) > 2
            else [float("nan")] * len(times)
        )
        if not times:
            return None

        times = cls._strip_tz(times)
        probability = cast(FloatArray, np.array(pops, dtype=float))
        precipitation = cast(FloatArray, np.array(precips, dtype=float))

        has_probability_data = bool(np.any(np.isfinite(probability)))
        amount = cast(FloatArray, np.full(len(times), np.nan))
        intensity = cast(FloatArray, np.full(len(times), np.nan))
        unknown_unit = np.zeros(len(times), dtype=bool)
        for index, hour in enumerate(data.hourly[:len(times)]):
            if index >= len(precipitation) or not np.isfinite(number_at(precipitation, index)):
                continue
            if hour.precip_kind == "amount":
                amount[index] = number_at(precipitation, index)
            elif hour.precip_kind == "intensity":
                intensity[index] = number_at(precipitation, index)
            else:
                unknown_unit[index] = True

        has_amount = bool(np.any(np.isfinite(amount)))
        has_intensity = bool(np.any(np.isfinite(intensity)))
        max_probability = float(np.nanmax(probability)) if has_probability_data else None
        max_amount = float(np.nanmax(amount)) if has_amount else None
        max_intensity = float(np.nanmax(intensity)) if has_intensity else None
        has_unknown_positive = bool(
            np.any(unknown_unit & np.isfinite(precipitation) & (precipitation > 0))
        )
        has_visual_signal = any(
            value is not None and value > 0
            for value in (max_probability, max_amount, max_intensity)
        )

        metrics: list[tuple[str, str, RGBColor | None]] = []
        if max_probability is not None:
            metrics.append(("峰值概率", f"{int(round(max_probability))}%", (56, 189, 248)))
        if max_amount is not None:
            total_amount = float(np.nansum(amount))
            metrics.append(("预计雨量", f"{cls._format_number(total_amount)} mm", (125, 211, 252)))
        elif max_intensity is not None:
            metrics.append(("雨势最强", cls._rain_rate_word(max_intensity), cls._rain_rate_color(max_intensity)))
        if not metrics:
            metrics.append(("数据状态", "暂不可用", cc.INK_SECONDARY))

        subtitle = f"{cls._display_location(data.location_name, 22)}  ·  {data.update_time.strftime('%m/%d %H:%M')}"
        canvas, _ = cls._create_scene(
            "rain",
            kicker=f"未来 {len(times)} 小时 · 当地时间",
            title="逐小时降水",
            subtitle=subtitle,
            metrics=metrics,
        )

        # Single-axis percentage coordinate system: 0-112% headroom for peak pills.
        y_top_val = 112.0
        bot_px = sf(_PLOT_BOTTOM)
        top_px = sf(_PLOT_TOP)

        def y_to_px(val: float) -> float:
            ratio = max(0.0, min(1.0, val / y_top_val))
            return bot_px - ratio * (bot_px - top_px)

        x_to_px, slot_w = cls._draw_time_backdrop(
            canvas,
            times,
            plot_left=_PLOT_LEFT,
            plot_right=_PLOT_RIGHT,
            plot_top=_PLOT_TOP,
            plot_bottom=_PLOT_BOTTOM,
            now_at_start=True,
            show_dates=True,
        )
        cls._draw_horizontal_grid(
            canvas,
            [(0.0, "0%"), (50.0, "50%"), (100.0, "100%")],
            y_to_px,
            baseline_value=0.0,
            unit_label="概率",
        )

        valid_probability = np.isfinite(probability)
        missing_probability = ~valid_probability
        bar_w = slot_w * cls.BAR_WIDTH
        bar_obstacles: list[tuple[float, float, float, float]] = []

        if np.any(valid_probability):
            bar_specs: list[
                tuple[tuple[float, float, float, float], Sequence[RGBColor], int, int, RGBAColor]
            ] = []
            glow_specs: list[tuple[tuple[float, float, float, float], float, RGBColor, int]] = []
            for idx in range(len(times)):
                pop_val = number_at(probability, idx)
                if not np.isfinite(pop_val) or pop_val <= 0:
                    continue
                cx = x_to_px(float(idx))
                bx0 = cx - bar_w / 2.0
                bx1 = cx + bar_w / 2.0
                # Ensure tiny positive signals remain faintly visible as a sleek glass sliver.
                display_pop = max(3.5, min(100.0, pop_val))
                by0 = y_to_px(display_pop)
                box = (bx0, by0, bx1, bot_px)
                bar_obstacles.append(box)

                if pop_val >= 75:
                    stops: Sequence[RGBColor] = ((103, 232, 249), (14, 165, 233), (37, 99, 235))
                    a_top, a_bot = 250, 175
                    glow_specs.append((box, 8.0, (14, 165, 233), 48))
                elif pop_val >= 50:
                    stops = ((56, 189, 248), (37, 99, 235))
                    a_top, a_bot = 232, 145
                    glow_specs.append((box, 8.0, (56, 189, 248), 28))
                elif pop_val >= 25:
                    stops = ((56, 189, 248), (30, 64, 175))
                    a_top, a_bot = 190, 95
                else:
                    stops = ((125, 211, 252), (59, 130, 246))
                    a_top, a_bot = 115, 42

                bar_specs.append((box, stops, a_top, a_bot, (255, 255, 255, 130 if pop_val >= 50 else 65)))

            # Render all bar blooms in a single downscaled Gaussian blur pass.
            cc.draw_batched_bar_glows(canvas, glow_specs)
            for box, stops, a_top, a_bot, hi in bar_specs:
                cc.draw_rounded_gradient_bar(
                    canvas,
                    box,
                    stops,
                    radius=8,
                    alpha_top=a_top,
                    alpha_bottom=a_bot,
                    round_bottom=False,
                    top_highlight=hi,
                    glow_color=None,
                    glow_alpha=0,
                )

            label_obstacles: list[tuple[float, float, float, float]] = []
            clamp_x = (sf(_PLOT_LEFT + 8.0), sf(_PLOT_RIGHT - 8.0))
            clamp_y = (sf(_PLOT_TOP - 8.0), bot_px - s(16))

            # Peak probability pill (single point)
            peak_pop = int(np.nanargmax(probability))
            peak_val = number_at(probability, peak_pop)
            if peak_val > 0:
                peak_cx = x_to_px(float(peak_pop))
                peak_y = y_to_px(max(3.5, peak_val)) - s(26)
                peak_rect = cc.draw_pill(
                    canvas,
                    peak_cx,
                    peak_y,
                    f"{int(round(peak_val))}%",
                    bg=(12, 32, 62, 224),
                    border=(56, 189, 248, 220),
                    fg=cc.INK_PRIMARY,
                    font_size=18,
                    pad_x=14,
                    pad_y=6,
                    bold=True,
                    clamp_x=clamp_x,
                    clamp_y=clamp_y,
                )
                label_obstacles.append(peak_rect)

            # Rain transition marker ("14时转雨")
            crossing: int | None = None
            for index in range(len(probability)):
                val = number_at(probability, index)
                if not np.isfinite(val) or val < 50:
                    continue
                if index == 0:
                    break
                prev = number_at(probability, index - 1)
                if np.isfinite(prev) and prev < 50:
                    crossing = index
                break
            if crossing is not None:
                cross_x = sf(_PLOT_LEFT) + crossing * slot_w
                with cc.alpha_overlay(canvas, (cross_x - s(4), top_px, cross_x + s(4), bot_px)) as (ld, ox, oy):
                    cc.draw_dashed_line(
                        ld,
                        (cross_x - ox, top_px + s(4) - oy),
                        (cross_x - ox, bot_px - oy),
                        (56, 189, 248, 210),
                        s(1.8),
                        dash=s(8),
                        gap=s(6),
                    )

                turn_text = f"{times[crossing].strftime('%H')}时转雨"
                turn_sz = cc.measure_pill_size(turn_text, font_size=15, pad_x=12, pad_y=5, bold=True)
                turn_cx, turn_cy = cc.place_pill_avoiding(
                    cross_x + turn_sz[0] / 2.0 + s(10),
                    y_to_px(99.0),
                    turn_sz,
                    clamp_x=clamp_x,
                    clamp_y=clamp_y,
                    obstacles=label_obstacles,
                    offsets=[
                        (0.0, 0.0),
                        (0.0, s(38)),
                        (-turn_sz[0] - s(20), 0.0),
                        (0.0, s(76)),
                    ],
                    pad=s(8),
                )
                turn_rect = cc.draw_pill(
                    canvas,
                    turn_cx,
                    turn_cy,
                    turn_text,
                    bg=(10, 42, 72, 220),
                    border=(56, 189, 248, 185),
                    fg=(125, 211, 252),
                    font_size=15,
                    pad_x=12,
                    pad_y=5,
                    bold=True,
                    clamp_x=clamp_x,
                    clamp_y=clamp_y,
                )
                label_obstacles.append(turn_rect)

            # Rain spell aggregate tags (up to 3 spells, never obscuring bars awkwardly)
            precip_series = amount if has_amount else intensity if has_intensity else None
            precip_style = "amount" if has_amount else "intensity"
            spells = cls.plan_hourly_rain_spells(precip_series, precip_style)
            if spells:
                with cc.alpha_overlay(canvas, (sf(_PLOT_LEFT), bot_px - s(8), sf(_PLOT_RIGHT), bot_px + s(2))) as (sd, ox, oy):
                    for spell in spells:
                        span_x0 = x_to_px(float(spell.head)) - bar_w / 2.0 - ox
                        span_x1 = x_to_px(float(spell.tail)) + bar_w / 2.0 - ox
                        sd.rounded_rectangle(
                            (span_x0, bot_px - s(5) - oy, span_x1, bot_px - oy),
                            radius=s(2.5),
                            fill=(56, 189, 248, 220),
                        )
            for spell in spells:
                head, tail = spell.head, spell.tail
                span_x0 = x_to_px(float(head)) - bar_w / 2.0
                span_x1 = x_to_px(float(tail)) + bar_w / 2.0

                span_pops = probability[head:tail + 1]
                valid_span = span_pops[np.isfinite(span_pops)]
                span_peak_pop = float(np.max(valid_span)) if len(valid_span) else 0.0
                centre_x = (span_x0 + span_x1) / 2.0
                # Default: float cleanly above that spell's highest bar
                pref_y = y_to_px(max(10.0, span_peak_pop)) - s(26)
                pill_sz = cc.measure_pill_size(
                    spell.label,
                    font_size=15,
                    pad_x=11,
                    pad_y=5,
                    bold=True,
                    has_droplet=True,
                )
                # Avoid both existing pills and tall neighboring bars where possible
                px, py = cc.place_pill_avoiding(
                    centre_x,
                    pref_y,
                    pill_sz,
                    clamp_x=clamp_x,
                    clamp_y=clamp_y,
                    obstacles=label_obstacles,
                    offsets=[
                        (0.0, 0.0),
                        (0.0, -s(42)),
                        (s(66), 0.0),
                        (-s(66), 0.0),
                        (0.0, s(48)),
                        (s(96), s(42)),
                        (-s(96), s(42)),
                    ],
                    pad=s(10),
                )
                spell_rect = cc.draw_pill(
                    canvas,
                    px,
                    py,
                    spell.label,
                    bg=(12, 36, 68, 228),
                    border=(56, 189, 248, 200),
                    fg=(224, 242, 254),
                    font_size=15,
                    pad_x=11,
                    pad_y=5,
                    bold=True,
                    has_droplet=True,
                    droplet_color=(56, 189, 248),
                    clamp_x=clamp_x,
                    clamp_y=clamp_y,
                )
                label_obstacles.append(spell_rect)

        elif has_visual_signal:
            msg_w, msg_h = s(420), s(88)
            mx = (sf(_PLOT_LEFT) + sf(_PLOT_RIGHT)) / 2.0
            my = (top_px + bot_px) / 2.0
            cc.draw_glass_panel(
                canvas,
                (mx - msg_w / 2.0, my - msg_h / 2.0, mx + msg_w / 2.0, my + msg_h / 2.0),
                radius=18,
                tint=(22, 36, 64, 175),
            )
            _ = cc.draw_text(
                canvas,
                mx,
                my,
                "API 未返回小时降水概率",
                18,
                cc.INK_SECONDARY,
                bold=True,
                anchor="mm",
            )

        if np.any(missing_probability):
            draw = ImageDraw.Draw(canvas)
            my = bot_px - s(16)
            arm = s(5)
            for idx in np.flatnonzero(missing_probability):
                mx = x_to_px(float(idx))
                cc.draw_rounded_segment(draw, (mx - arm, my - arm), (mx + arm, my + arm), s(2), (*cc.INK_MUTED, 190))
                cc.draw_rounded_segment(draw, (mx - arm, my + arm), (mx + arm, my - arm), s(2), (*cc.INK_MUTED, 190))

        if not has_visual_signal:
            if has_unknown_positive:
                empty_title, empty_detail = "部分降水数据格式异常", "已忽略，不影响概率展示"
            elif not has_probability_data and not has_amount and not has_intensity:
                empty_title, empty_detail = "暂无可用的逐小时降水数据", "API 未返回的数据不会按 0 处理"
            else:
                empty_title, empty_detail = "未来时段暂无降水信号", "概率与雨量均为 0"
            cx = (sf(_PLOT_LEFT) + sf(_PLOT_RIGHT)) / 2.0
            cy = (top_px + bot_px) / 2.0 - s(10)
            cw, ch = s(480), s(136)
            cc.draw_glass_panel(
                canvas,
                (cx - cw / 2.0, cy - ch / 2.0, cx + cw / 2.0, cy + ch / 2.0),
                radius=22,
                tint=(20, 34, 62, 178),
                border_color=(255, 255, 255, 48),
            )
            _ = cc.draw_text(canvas, cx, cy - s(16), empty_title, 22, cc.INK_PRIMARY, bold=True, anchor="mm")
            _ = cc.draw_text(canvas, cx, cy + s(20), empty_detail, 16, cc.INK_MUTED, bold=False, anchor="mm")

        footer = "柱越高表示降雨概率越大 · 胶囊标示单场累计雨量"
        if np.any(missing_probability):
            footer += " · × 处无数据"
        legend: list[tuple[LegendStyle, RGBColor, str]] = []
        if has_visual_signal and (has_amount or has_intensity):
            legend.append(("rain_icon", (56, 189, 248), "单场雨量"))
        cc.draw_footer(canvas, footer, legend)
        return cc.export_png(canvas)

    # --- Chart 2: Hourly Temperature ---

    @classmethod
    def _render_hourly_temp_chart(cls, data: WeatherData) -> bytes | None:
        result = data.get_hourly_temp_plot_data()
        if not result or len(result) < 2:
            return None
        times = list(result[0][:cls.HOURLY_POINT_LIMIT])
        temps = list(result[1][:cls.HOURLY_POINT_LIMIT])
        if not times or not temps:
            return None

        times = cls._strip_tz(times)
        x = np.arange(len(times), dtype=np.float64)
        actual = cast(FloatArray, np.array(temps, dtype=float))
        feels_values = [
            hour.feels_like if not hour.feels_like_estimated else None
            for hour in data.hourly[:len(times)]
        ]
        has_feels_like = any(value is not None for value in feels_values)
        feels_like = cast(
            FloatArray,
            np.array([float(v) if v is not None else np.nan for v in feels_values], dtype=float),
        )

        finite_actual = actual[np.isfinite(actual)]
        if not len(finite_actual):
            return None
        combined = finite_actual
        if has_feels_like:
            combined = np.concatenate((combined, feels_like[np.isfinite(feels_like)]))
        data_min = float(np.min(combined))
        data_max = float(np.max(combined))
        padding = max(2.2, (data_max - data_min) * 0.24)
        y_bottom = float(floor(data_min - padding))
        y_top = float(ceil(data_max + padding))
        if y_top - y_bottom < 6:
            mid = (y_top + y_bottom) / 2.0
            y_bottom = mid - 3.0
            y_top = mid + 3.0

        metrics: list[tuple[str, str, RGBColor | None]] = [
            ("最高", cls._format_temperature(float(np.nanmax(actual))), (251, 146, 60)),
            ("最低", cls._format_temperature(float(np.nanmin(actual))), (56, 189, 248)),
        ]
        subtitle = f"{cls._display_location(data.location_name, 22)}  ·  {data.update_time.strftime('%m/%d %H:%M')}"
        canvas, _ = cls._create_scene(
            "temp",
            kicker=f"未来 {len(times)} 小时 · 当地时间",
            title="逐小时温度",
            subtitle=subtitle,
            metrics=metrics,
        )

        bot_px = sf(_PLOT_BOTTOM)
        top_px = sf(_PLOT_TOP)

        def y_to_px(val: float) -> float:
            ratio = (val - y_bottom) / max(1e-6, y_top - y_bottom)
            return bot_px - ratio * (bot_px - top_px)

        x_to_px, _ = cls._draw_time_backdrop(
            canvas,
            times,
            plot_left=_PLOT_LEFT,
            plot_right=_PLOT_RIGHT,
            plot_top=_PLOT_TOP,
            plot_bottom=_PLOT_BOTTOM,
            now_at_start=True,
            show_dates=True,
        )
        ticks = cls._nice_ticks(y_bottom + 0.3, y_top - 0.3, target_count=5, integer_only=True)
        cls._draw_horizontal_grid(
            canvas,
            [(t, f"{int(round(t))}°") for t in ticks],
            y_to_px,
            unit_label="气温",
        )

        # Feels-like curve (soft violet dashed line, drawn behind main curve)
        feels_color: RGBColor = (167, 139, 250)
        if has_feels_like:
            for sx, sy in cls._smooth_segments(x, feels_like):
                pts = [(x_to_px(float(xv)), y_to_px(float(yv))) for xv, yv in zip(sx, sy)]
                cc.draw_glow_curve(
                    canvas,
                    pts,
                    feels_color,
                    width=2.6,
                    glow_width=8.0,
                    glow_alpha=46,
                    alpha=210,
                    dashed=True,
                    dash_len=10.0,
                    gap_len=8.0,
                )

        # Main actual temperature curve with warm amber glow & translucent area fill
        temp_color: RGBColor = (251, 146, 60)
        for sx, sy in cls._smooth_segments(x, actual):
            pts = [(x_to_px(float(xv)), y_to_px(float(yv))) for xv, yv in zip(sx, sy)]
            cc.draw_gradient_area(
                canvas,
                pts,
                bot_px,
                top_color=(249, 115, 22),
                bottom_color=(249, 115, 22),
                top_alpha=86,
                bottom_alpha=0,
            )
            cc.draw_glow_curve(
                canvas,
                pts,
                temp_color,
                width=4.2,
                glow_width=14.0,
                glow_alpha=105,
                alpha=255,
            )

        # Glanceable labels: 现在 + 最高 + 最低
        hi_i = int(np.nanargmax(actual))
        lo_i = int(np.nanargmin(actual))
        planned = cls.plan_hourly_temp_annotations(actual)
        obstacles: list[tuple[float, float, float, float]] = []
        clamp_x = (sf(_PLOT_LEFT + 6.0), sf(_PLOT_RIGHT - 6.0))
        clamp_y = (sf(_PLOT_TOP - 4.0), bot_px - s(10))

        for idx, text_label in planned:
            is_hi = idx == hi_i
            is_lo = idx == lo_i
            px = x_to_px(float(idx))
            py = y_to_px(number_at(actual, idx))
            dot_col: RGBColor = (251, 146, 60) if is_hi else (56, 189, 248) if is_lo else (253, 186, 116)
            cc.draw_glow_dot(canvas, px, py, 6.8 if (is_hi or is_lo) else 5.5, dot_col, halo_alpha=120)

            pill_sz = cc.measure_pill_size(text_label, font_size=16, pad_x=13, pad_y=6, bold=True)
            pref_dy = s(32) if (is_lo and idx != 0) else -s(32)
            alt_dy = -pref_dy
            cx, cy = cc.place_pill_avoiding(
                px,
                py + pref_dy,
                pill_sz,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
                obstacles=obstacles,
                offsets=[(0.0, 0.0), (0.0, alt_dy - pref_dy), (s(54), 0.0), (-s(54), 0.0)],
                pad=s(8),
            )
            border_col: RGBAColor = (
                (251, 146, 60, 210)
                if is_hi
                else (56, 189, 248, 210)
                if is_lo
                else (253, 186, 116, 185)
            )
            rect = cc.draw_pill(
                canvas,
                cx,
                cy,
                text_label,
                bg=(15, 23, 42, 225),
                border=border_col,
                fg=cc.INK_PRIMARY,
                font_size=16,
                pad_x=13,
                pad_y=6,
                bold=True,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
            )
            obstacles.append(rect)

        legend: list[tuple[LegendStyle, RGBColor, str]] = [("line", temp_color, "气温")]
        if has_feels_like:
            legend.append(("dashed", feels_color, "体感温度"))
        cc.draw_footer(canvas, "夜间深底色段为 20:00–06:00", legend)
        return cc.export_png(canvas)

    # --- Chart 3: Daily Temperature ---

    @classmethod
    def _render_daily_temp_chart(
        cls,
        data: WeatherData,
        *,
        highlight_day: int = 0,
    ) -> bytes | None:
        dates, temps_max, temps_min = data.get_daily_temp_plot_data()
        rows: list[tuple[datetime, float, float]] = []
        for day, high, low in zip(dates, temps_max, temps_min):
            high_v, low_v = float(high), float(low)
            if not (np.isfinite(high_v) and np.isfinite(low_v)):
                continue
            rows.append((day, high_v, low_v))
        if len(rows) < 2:
            return None

        days = cls._strip_tz([row[0] for row in rows])
        highs = cast(FloatArray, np.array([row[1] for row in rows], dtype=float))
        lows = cast(FloatArray, np.array([row[2] for row in rows], dtype=float))
        count = len(days)
        focus_idx = highlight_day if 0 <= highlight_day < count else 0

        data_min = float(np.min(lows))
        data_max = float(np.max(highs))
        span = max(1.0, data_max - data_min)
        y_lo = float(floor(data_min - max(2.4, span * 0.20)))
        y_hi = float(ceil(data_max + max(2.4, span * 0.22)))

        metrics: list[tuple[str, str, RGBColor | None]] = []
        if focus_idx > 0:
            focus_day = days[focus_idx]
            focus_name = "明天" if focus_idx == 1 else "后天" if focus_idx == 2 else f"{focus_day.month}/{focus_day.day}"
            focus_hi = cls._format_daily_temperature(number_at(highs, focus_idx))
            focus_lo = cls._format_daily_temperature(number_at(lows, focus_idx))
            all_hi = cls._format_daily_temperature(data_max)
            all_lo = cls._format_daily_temperature(data_min)
            metrics.extend([
                (focus_name, f"{focus_lo[:-1]}~{focus_hi}", (253, 224, 71)),
                ("全期", f"{all_lo[:-1]}~{all_hi}", (125, 211, 252)),
            ])
            kicker = f"未来 {count} 天 · 焦点 {focus_name} ({focus_day.month}/{focus_day.day})"
        else:
            kicker = f"未来 {count} 天"
            metrics.extend([
                ("最高", cls._format_daily_temperature(data_max), (251, 146, 60)),
                ("最低", cls._format_daily_temperature(data_min), (56, 189, 248)),
            ])
        subtitle = f"{cls._display_location(data.location_name, 22)}  ·  {data.update_time.strftime('%m/%d %H:%M')}"
        canvas, _ = cls._create_scene(
            "daily",
            kicker=kicker,
            title="逐日温度",
            subtitle=subtitle,
            metrics=metrics,
        )

        # Leave room at the bottom inside the glass panel for micro weather icons + date/weekday
        plot_top = 248.0
        plot_bottom = 860.0
        bot_px = sf(plot_bottom)
        top_px = sf(plot_top)

        def y_to_px(val: float) -> float:
            ratio = (val - y_lo) / max(1e-6, y_hi - y_lo)
            return bot_px - ratio * (bot_px - top_px)

        ticks = cls._nice_ticks(y_lo + 0.3, y_hi - 0.3, target_count=4, integer_only=True)
        cls._draw_horizontal_grid(
            canvas,
            [(t, f"{int(round(t))}°") for t in ticks],
            y_to_px,
            left=_PLOT_LEFT,
            right=_PLOT_RIGHT,
        )

        span_left = sf(_PLOT_LEFT)
        span_right = sf(_PLOT_RIGHT)
        slot_w = (span_right - span_left) / max(1, count)
        bar_logical_w = 24.0 if count <= 8 else 18.0 if count <= 14 else 14.0
        bar_w = sf(bar_logical_w)
        bar_rad = bar_logical_w / 2.0

        # Global temperature palette from coolest blue -> warm gold -> hot coral
        palette_stops: tuple[RGBColor, ...] = (
            (56, 189, 248),   # #38BDF8 cool sky
            (96, 165, 250),   # #60A5FA blue
            (251, 191, 36),   # #FBBF24 warm amber
            (249, 115, 22),   # #F97316 coral orange
        )

        # Background glass tracks + subtle focus-day column highlight (true alpha blend)
        track_y0 = top_px + s(12)
        track_y1 = bot_px - s(12)
        with cc.alpha_overlay(canvas, (span_left - s(12), top_px - s(10), span_right + s(12), sf(plot_bottom + 128.0))) as (td, ox, oy):
            if count > 0:
                focus_cx = span_left + (focus_idx + 0.5) * slot_w - ox
                focus_pad = min(slot_w * 0.46, s(56))
                focus_fill = (251, 191, 36, 18) if focus_idx > 0 else (255, 255, 255, 13)
                focus_outline = (251, 191, 36, 78) if focus_idx > 0 else (255, 255, 255, 32)
                td.rounded_rectangle(
                    (focus_cx - focus_pad, top_px - s(6) - oy, focus_cx + focus_pad, sf(plot_bottom + 124.0) - oy),
                    radius=s(20),
                    fill=focus_fill,
                    outline=focus_outline,
                    width=max(1, s(1.1 if focus_idx > 0 else 0.9)),
                )
            for idx in range(count):
                cx = span_left + (idx + 0.5) * slot_w - ox
                td.rounded_rectangle(
                    (cx - bar_w / 2.0, track_y0 - oy, cx + bar_w / 2.0, track_y1 - oy),
                    radius=bar_w / 2.0,
                    fill=(255, 255, 255, 16),
                    outline=(255, 255, 255, 22),
                    width=max(1, s(0.8)),
                )

        # Continuous gradient range bars (batched bloom pass + crisp bars)
        hottest_idx = int(np.argmax(highs))
        coolest_idx = int(np.argmin(lows))
        daily_glows: list[tuple[tuple[float, float, float, float], float, RGBColor, int]] = []
        daily_bars: list[tuple[int, float, float, float, list[RGBColor] | None]] = []
        for idx in range(count):
            low_v = number_at(lows, idx)
            high_v = number_at(highs, idx)
            cx = span_left + (idx + 0.5) * slot_w
            if high_v <= low_v:
                daily_bars.append((idx, cx, low_v, high_v, None))
                continue

            py_top = y_to_px(high_v)
            py_bot = y_to_px(low_v)
            if py_bot - py_top < bar_w:
                mid_py = (py_top + py_bot) / 2.0
                py_top = mid_py - bar_w / 2.0
                py_bot = mid_py + bar_w / 2.0

            t_low = (low_v - data_min) / max(1e-6, data_max - data_min)
            t_high = (high_v - data_min) / max(1e-6, data_max - data_min)
            bar_stops = [
                cc.sample_gradient(palette_stops, t_high - (t_high - t_low) * frac)
                for frac in (0.0, 0.25, 0.5, 0.75, 1.0)
            ]
            if idx in {focus_idx, hottest_idx}:
                daily_glows.append(((cx - bar_w / 2.0, py_top, cx + bar_w / 2.0, py_bot), bar_rad, bar_stops[0], 42 if idx == focus_idx else 34))
            daily_bars.append((idx, cx, py_top, py_bot, bar_stops))

        cc.draw_batched_bar_glows(canvas, daily_glows)
        for idx, cx, a_val, b_val, bar_stops in daily_bars:
            if bar_stops is None:
                t_mid = (a_val - data_min) / max(1e-6, data_max - data_min)
                cc.draw_glow_dot(canvas, cx, y_to_px(a_val), bar_logical_w * 0.48, cc.sample_gradient(palette_stops, t_mid))
            else:
                cc.draw_rounded_gradient_bar(
                    canvas,
                    (cx - bar_w / 2.0, a_val, cx + bar_w / 2.0, b_val),
                    bar_stops,
                    radius=bar_rad,
                    alpha_top=248,
                    alpha_bottom=238,
                    round_bottom=True,
                    top_highlight=(255, 255, 255, 95),
                    glow_color=None,
                    glow_alpha=0,
                )

        # Label EVERY day's high & low cleanly; emphasize focus day + hottest/coolest.
        high_emph, low_emph = cls.plan_daily_temp_emphasis(highs, lows, focus_idx=focus_idx)
        base_size = 17 if count <= 10 else 16 if count <= 16 else 13
        emph_size = 19 if count <= 10 else 18 if count <= 16 else 15
        for idx in range(count):
            cx = span_left + (idx + 0.5) * slot_w
            high_v = number_at(highs, idx)
            low_v = number_at(lows, idx)
            py_top = y_to_px(high_v)
            py_bot = y_to_px(low_v)
            if py_bot - py_top < bar_w:
                mid_py = (py_top + py_bot) / 2.0
                py_top = mid_py - bar_w / 2.0
                py_bot = mid_py + bar_w / 2.0

            hi_label = cls._format_daily_temperature(high_v)
            lo_label = cls._format_daily_temperature(low_v)

            if idx in high_emph:
                hi_color = (253, 186, 116) if idx == hottest_idx and idx != focus_idx else (253, 224, 71) if idx == focus_idx and focus_idx > 0 else cc.INK_PRIMARY
                _ = cc.draw_text(
                    canvas,
                    cx,
                    py_top - s(10),
                    hi_label,
                    emph_size,
                    hi_color,
                    bold=True,
                    anchor="mb",
                )
            else:
                _ = cc.draw_text(
                    canvas,
                    cx,
                    py_top - s(9),
                    hi_label,
                    base_size,
                    (226, 232, 240),
                    bold=False,
                    anchor="mb",
                )

            if idx in low_emph:
                lo_color = (125, 211, 252) if idx == coolest_idx else (253, 224, 71) if idx == focus_idx and focus_idx > 0 else cc.INK_PRIMARY
                _ = cc.draw_text(
                    canvas,
                    cx,
                    py_bot + s(10),
                    lo_label,
                    emph_size,
                    lo_color,
                    bold=True,
                    anchor="mt",
                )
            else:
                _ = cc.draw_text(
                    canvas,
                    cx,
                    py_bot + s(9),
                    lo_label,
                    base_size,
                    (155, 206, 244),
                    bold=False,
                    anchor="mt",
                )

        # Weather micro-icons + dates below the plot zone (show every day up to 16 days)
        info_by_date = {forecast.date.date(): forecast for forecast in data.daily}
        icon_y = sf(plot_bottom + 36.0)
        date_y = sf(plot_bottom + 72.0)
        weekday_y = sf(plot_bottom + 98.0)

        if count <= 16:
            tick_set = set(range(count))
        else:
            tick_step = max(1, (count + 5) // 7)
            tick_indices = list(range(0, count, tick_step))
            if tick_indices[-1] != count - 1:
                tick_indices.append(count - 1)
            tick_set = set(tick_indices) | {0, focus_idx}

        icon_size = 38 if count <= 8 else 26 if count <= 16 else 22
        date_font = 16 if count <= 10 else 14
        week_font = 14 if count <= 10 else 13

        for idx, day in enumerate(days):
            cx = span_left + (idx + 0.5) * slot_w
            forecast = info_by_date.get(day.date())
            if forecast is not None and idx in tick_set:
                icon_code = forecast.icon_day or ""
                text = f"{forecast.text_day or ''} {forecast.text_night or ''}"
                if (forecast.precip or 0) > 0 and "雨" not in text and "雪" not in text:
                    text = f"{text} 雨"
                cc.draw_weather_micro_icon(
                    canvas,
                    cx,
                    icon_y,
                    icon_size,
                    icon_code=icon_code,
                    text=text,
                )
            if idx in tick_set:
                date_label = "今天" if idx == 0 else "明天" if idx == 1 else f"{day.month}/{day.day}"
                week_label = cls._WEEKDAYS[day.weekday()]
                is_focus = idx == focus_idx
                date_color = (
                    (253, 224, 71)
                    if is_focus and focus_idx > 0
                    else cc.INK_PRIMARY if is_focus or idx == 0
                    else cc.INK_SECONDARY
                )
                _ = cc.draw_text(
                    canvas,
                    cx,
                    date_y,
                    date_label,
                    date_font,
                    date_color,
                    bold=(is_focus or idx == 0),
                    anchor="mt",
                )
                _ = cc.draw_text(
                    canvas,
                    cx,
                    weekday_y,
                    week_label,
                    week_font,
                    date_color if is_focus and focus_idx > 0 else cc.INK_MUTED,
                    bold=False,
                    anchor="mt",
                )

        cc.draw_footer(
            canvas,
            "颜色由蓝到橙连续映射全期温差",
            [
                ("dot", (56, 189, 248), "低温端"),
                ("dot", (249, 115, 22), "高温端"),
            ],
        )
        return cc.export_png(canvas)

    # --- Chart 4: Minutely Precipitation ---

    @classmethod
    def _render_minutely_rain_chart(cls, data: WeatherData) -> bytes | None:
        entries = list(data.minutely)
        if len(entries) < 3:
            return None

        times = cls._strip_tz([item.time for item in entries])
        values = cast(FloatArray, np.array([float(item.precip or 0) for item in entries], dtype=float))
        if not np.any(np.isfinite(values)):
            return None

        x = np.arange(len(times), dtype=np.float64)
        kind = entries[0].precip_kind or "amount"
        interval = entries[0].interval_minutes or 5
        rates = values if kind == "intensity" else values * (60.0 / float(interval))
        peak_rate = float(np.nanmax(rates))
        total = float(np.nansum(values)) if kind != "intensity" else None

        metrics: list[tuple[str, str, RGBColor | None]] = [
            ("峰值雨势", cls._rain_rate_word(peak_rate), cls._rain_rate_color(peak_rate))
        ]
        if total is not None:
            metrics.append(("累计雨量", f"{cls._format_number(total, 1)} mm", (125, 211, 252)))

        subtitle = f"{cls._display_location(data.location_name, 22)}  ·  {data.update_time.strftime('%m/%d %H:%M')}"
        canvas, _ = cls._create_scene(
            "minutely",
            kicker=f"未来 {len(times) * interval} 分钟 · 雷达实况推演",
            title="分钟级降水",
            subtitle=subtitle,
            metrics=metrics,
        )

        # Leave right margin inside plot for intensity level tags
        plot_right = 1442.0
        top_val = max(3.6, peak_rate * 1.38)
        bot_px = sf(_PLOT_BOTTOM)
        top_px = sf(_PLOT_TOP)

        def y_to_px(val: float) -> float:
            ratio = max(0.0, min(1.0, val / top_val))
            return bot_px - ratio * (bot_px - top_px)

        span_left = sf(_PLOT_LEFT)
        span_right = sf(plot_right)
        count = len(times)
        slot_w = (span_right - span_left) / max(1, count)

        def x_to_px(val: float) -> float:
            return span_left + (val + 0.5) * slot_w

        # Baseline + intensity ladders (中雨 / 大雨 / 暴雨)
        _ = cc.draw_text(
            canvas,
            span_left - s(14),
            sf(_PLOT_TOP - 32.0),
            "雨势",
            14,
            cc.INK_SECONDARY,
            bold=True,
            anchor="rm",
        )
        threshold_pills: list[tuple[float, str, RGBColor]] = []
        with cc.alpha_overlay(canvas, (span_left - s(4), top_px - s(2), span_right + s(4), bot_px + s(4))) as (gd, ox, oy):
            gd.line([(span_left - ox, bot_px - oy), (span_right - ox, bot_px - oy)], fill=(255, 255, 255, 58), width=s(1.4))
            for threshold, word, tag_col in (
                (2.5, "中雨", (56, 189, 248)),
                (8.0, "大雨", (129, 140, 248)),
                (16.0, "暴雨", (244, 63, 94)),
            ):
                if threshold >= top_val * 0.96:
                    continue
                py = y_to_px(threshold)
                cc.draw_dashed_line(gd, (span_left - ox, py - oy), (span_right - ox, py - oy), (255, 255, 255, 32), s(1.0), dash=s(6), gap=s(6))
                threshold_pills.append((py, word, tag_col))
            now_x = x_to_px(0.0) - ox
            gd.rectangle((now_x - s(1.5), top_px - oy, now_x + s(1.5), bot_px - oy), fill=(255, 255, 255, 56))
        for py, word, tag_col in threshold_pills:
            _ = cc.draw_pill(
                canvas,
                span_right + s(42),
                py,
                word,
                bg=(18, 28, 52, 200),
                border=(*tag_col, 130),
                fg=tag_col,
                font_size=14,
                pad_x=9,
                pad_y=3,
                bold=True,
            )

        # Smooth area + glowing curve
        curve_col: RGBColor = (56, 189, 248)
        for sx, sy in cls._smooth_segments(x, rates):
            clipped = np.clip(sy, 0.0, top_val)
            pts = [(x_to_px(float(xv)), y_to_px(float(yv))) for xv, yv in zip(sx, clipped)]
            cc.draw_gradient_area(
                canvas,
                pts,
                bot_px,
                top_color=(56, 189, 248),
                bottom_color=(99, 102, 241),
                top_alpha=105,
                bottom_alpha=4,
            )
            cc.draw_glow_curve(
                canvas,
                pts,
                curve_col,
                width=4.0,
                glow_width=13.0,
                glow_alpha=100,
            )

        # X-axis time ticks
        step = max(1, count // 7)
        ticks = list(range(0, count, step))
        if ticks[-1] != count - 1:
            if (count - 1) - ticks[-1] < max(2, step // 2):
                ticks[-1] = count - 1
            else:
                ticks.append(count - 1)
        for idx in ticks:
            tx = x_to_px(float(idx))
            label = "现在" if idx == 0 else times[idx].strftime("%H:%M")
            _ = cc.draw_text(
                canvas,
                tx,
                bot_px + s(18),
                label,
                16,
                cc.INK_PRIMARY if idx == 0 else cc.INK_MUTED,
                bold=(idx == 0),
                anchor="mt",
            )

        if peak_rate > 0:
            peak_idx = int(np.nanargmax(rates))
            px = x_to_px(float(peak_idx))
            py = y_to_px(number_at(rates, peak_idx))
            peak_col = cls._rain_rate_color(peak_rate)
            cc.draw_glow_dot(canvas, px, py, 6.8, peak_col, halo_alpha=125)
            _ = cc.draw_pill(
                canvas,
                px,
                py - s(32),
                f"{times[peak_idx].strftime('%H:%M')} {cls._rain_rate_word(peak_rate)}",
                bg=(15, 25, 48, 228),
                border=(peak_col[0], peak_col[1], peak_col[2], 220),
                fg=cc.INK_PRIMARY,
                font_size=16,
                pad_x=13,
                pad_y=6,
                bold=True,
                clamp_x=(span_left + s(6), span_right - s(6)),
                clamp_y=(top_px - s(10), bot_px - s(16)),
            )
        else:
            cx = (span_left + span_right) / 2.0
            cy = (top_px + bot_px) / 2.0
            cw, ch = s(420), s(112)
            cc.draw_glass_panel(canvas, (cx - cw / 2.0, cy - ch / 2.0, cx + cw / 2.0, cy + ch / 2.0), radius=20)
            _ = cc.draw_text(canvas, cx, cy, "未来两小时暂无降水", 20, cc.INK_SECONDARY, bold=True, anchor="mm")

        summary = (data.summary or "").split("\n")[-1].strip()
        footer_text = summary if summary and "温度" not in summary else "数据源：和风天气分钟级降水"
        cc.draw_footer(canvas, footer_text, [("line", curve_col, "雨势变化")])
        return cc.export_png(canvas)

    # --- Chart 5: Ocean Tide ---

    @classmethod
    def _render_tide_chart(cls, forecast: TideForecast) -> bytes | None:
        if len(forecast.hourly) < 3:
            return None

        times = cls._strip_tz([moment for moment, _height in forecast.hourly])
        heights = cast(FloatArray, np.array([height for _moment, height in forecast.hourly], dtype=float))
        x = np.arange(len(times), dtype=np.float64)

        hi_h = float(np.max(heights))
        lo_h = float(np.min(heights))
        span = max(0.6, hi_h - lo_h)
        y_lo = lo_h - span * 0.24
        y_hi = hi_h + span * 0.28

        canvas, _ = cls._create_scene(
            "tide",
            kicker="海洋潮汐 · 和风天气",
            title=f"{forecast.station.name} 潮汐",
            subtitle=forecast.date.strftime("%Y-%m-%d"),
            metrics=[
                ("最高潮位", f"{cls._format_number(hi_h, 2)} m", (45, 212, 191)),
                ("最低潮位", f"{cls._format_number(lo_h, 2)} m", (56, 189, 248)),
            ],
        )

        bot_px = sf(_PLOT_BOTTOM)
        top_px = sf(_PLOT_TOP)

        def y_to_px(val: float) -> float:
            ratio = (val - y_lo) / max(1e-6, y_hi - y_lo)
            return bot_px - ratio * (bot_px - top_px)

        span_left = sf(_PLOT_LEFT)
        span_right = sf(_PLOT_RIGHT)
        count = len(times)
        slot_w = (span_right - span_left) / max(1, count)

        def x_to_px(val: float) -> float:
            return span_left + (val + 0.5) * slot_w

        ticks = cls._nice_ticks(y_lo + span * 0.05, y_hi - span * 0.05, target_count=5)
        cls._draw_horizontal_grid(
            canvas,
            [(t, f"{cls._format_number(t, 1)}m") for t in ticks],
            y_to_px,
            unit_label="潮高",
        )

        # Tide wave smooth curve + ocean teal area fill
        tide_col: RGBColor = (45, 212, 191)
        for sx, sy in cls._smooth_segments(x, heights):
            pts = [(x_to_px(float(xv)), y_to_px(float(yv))) for xv, yv in zip(sx, sy)]
            cc.draw_gradient_area(
                canvas,
                pts,
                bot_px,
                top_color=(45, 212, 191),
                bottom_color=(2, 132, 199),
                top_alpha=96,
                bottom_alpha=6,
            )
            cc.draw_glow_curve(
                canvas,
                pts,
                tide_col,
                width=4.0,
                glow_width=14.0,
                glow_alpha=100,
            )

        # High / low tide extreme markers placed by continuous timestamp interpolation
        # (real tide extrema almost never land on an exact :00 hour boundary).
        origin = times[0]
        time_offsets = cast(FloatArray, np.array([(m - origin).total_seconds() for m in times], dtype=np.float64))
        obstacles: list[tuple[float, float, float, float]] = []
        clamp_x = (span_left + s(6), span_right - s(6))
        clamp_y = (top_px - s(10), bot_px - s(12))

        for extreme in forecast.extremes:
            naive = extreme.time.replace(tzinfo=None) if extreme.time.tzinfo else extreme.time
            offset_sec = (naive - origin).total_seconds()
            if offset_sec < number_at(time_offsets, 0) - 1800 or offset_sec > number_at(time_offsets, -1) + 1800:
                continue
            pos = float(np.interp(offset_sec, time_offsets, x))
            px = x_to_px(pos)
            py = y_to_px(float(extreme.height))
            marker_col: RGBColor = (251, 146, 60) if extreme.is_high else (56, 189, 248)
            cc.draw_glow_dot(canvas, px, py, 6.8, marker_col, halo_alpha=120)

            tag = f"{'高' if extreme.is_high else '低'} {cls._format_number(extreme.height, 2)}m · {naive.strftime('%H:%M')}"
            pill_sz = cc.measure_pill_size(tag, font_size=15, pad_x=11, pad_y=5, bold=True)
            pref_dy = -s(32) if extreme.is_high else s(32)
            cx, cy = cc.place_pill_avoiding(
                px,
                py + pref_dy,
                pill_sz,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
                obstacles=obstacles,
                offsets=[(0.0, 0.0), (0.0, -pref_dy * 2.0), (s(60), 0.0), (-s(60), 0.0)],
                pad=s(8),
            )
            rect = cc.draw_pill(
                canvas,
                cx,
                cy,
                tag,
                bg=(10, 28, 46, 224),
                border=(marker_col[0], marker_col[1], marker_col[2], 200),
                fg=cc.INK_PRIMARY,
                font_size=15,
                pad_x=11,
                pad_y=5,
                bold=True,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
            )
            obstacles.append(rect)

        # Time ticks
        step = max(1, count // 8)
        x_ticks = list(range(0, count, step))
        if x_ticks[-1] != count - 1:
            if (count - 1) - x_ticks[-1] < max(2, step // 2):
                x_ticks[-1] = count - 1
            else:
                x_ticks.append(count - 1)
        for idx in x_ticks:
            _ = cc.draw_text(
                canvas,
                x_to_px(float(idx)),
                bot_px + s(18),
                times[idx].strftime("%H:%M"),
                16,
                cc.INK_MUTED,
                bold=False,
                anchor="mt",
            )

        cc.draw_footer(
            canvas,
            "潮位曲线供参考，海上作业请以官方潮汐表为准",
            [
                ("line", tide_col, "潮位曲线"),
                ("dot", (251, 146, 60), "高潮"),
                ("dot", (56, 189, 248), "低潮"),
            ],
        )
        return cc.export_png(canvas)

    # --- Chart 6: Typhoon Track Radar ---

    @staticmethod
    def _haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
        return haversine_distance_km(lon1, lat1, lon2, lat2)

    @classmethod
    def _draw_wind_circle(
        cls,
        canvas: Image.Image,
        center_lon: float,
        center_lat: float,
        radius_spec: TyphoonWindRadius | None,
        to_px: Callable[[float, float], tuple[float, float]],
        fill_rgba: RGBAColor,
        stroke_rgba: RGBAColor,
        clip_rect: tuple[float, float, float, float],
    ) -> None:
        if radius_spec is None:
            return
        quad_vals = (
            radius_spec.ne or 0.0,
            radius_spec.se or 0.0,
            radius_spec.sw or 0.0,
            radius_spec.nw or 0.0,
        )
        positive = [r for r in quad_vals if r > 0]
        if not positive:
            return
        fallback_r = sum(positive) / len(positive)
        resolved = [r if r > 0 else fallback_r for r in quad_vals]
        # Quadrant centers at 45, 135, 225, 315 degrees; cosine-blend between adjacent quadrants.
        cos_lat = max(0.25, cos(radians(center_lat)))
        pts: list[tuple[float, float]] = []
        for deg in range(0, 360, 3):
            shifted = (float(deg) - 45.0) % 360.0
            q_idx = int(shifted // 90.0) % 4
            next_idx = (q_idx + 1) % 4
            t = (shifted % 90.0) / 90.0
            # Smoothstep cosine ease only across middle transition band so each quadrant stays broad
            smooth_t = 0.5 - 0.5 * cos(t * 3.141592653589793)
            r_km = resolved[q_idx] * (1.0 - smooth_t) + resolved[next_idx] * smooth_t
            d_lat = (r_km / 111.32) * cos(radians(deg))
            d_lon = (r_km / (111.32 * cos_lat)) * sin(radians(deg))
            pts.append(to_px(center_lon + d_lon, center_lat + d_lat))
        if len(pts) < 3:
            return
        rx0, ry0, rx1, ry1 = [int(round(v)) for v in clip_rect]
        cw, ch = max(2, rx1 - rx0), max(2, ry1 - ry0)
        local_pts = [(px - rx0, py - ry0) for px, py in pts]
        layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        ld.polygon(local_pts, fill=fill_rgba)
        ld.line(local_pts + [local_pts[0]], fill=stroke_rgba, width=max(2, s(1.3)), joint="curve")
        mask = cc.rounded_mask((cw, ch), radius=s(16))
        alpha_arr = np.array(layer.getchannel("A"), dtype=np.float32) * (np.array(mask, dtype=np.float32) / 255.0)
        layer.putalpha(Image.fromarray(alpha_arr.clip(0, 255).astype(np.uint8), mode="L"))
        canvas.alpha_composite(layer, dest=(rx0, ry0))

    @classmethod
    def _render_typhoon_track_chart(
        cls,
        storm: TropicalStorm,
        user_lon: float | None,
        user_lat: float | None,
    ) -> bytes | None:
        history = [(point.lon, point.lat) for point in storm.track]
        forecast = [(point.lon, point.lat) for point in storm.forecast]
        current = (storm.now.lon, storm.now.lat) if storm.now else None
        if not forecast and not history and current is None:
            return None

        metrics: list[tuple[str, str, RGBColor | None]] = []
        subtitle_parts: list[str] = []
        if storm.now is not None:
            if storm.now.time:
                subtitle_parts.append(storm.now.time.strftime("%m/%d %H:%M 观测"))
            if storm.now.move_dir:
                move = f"向{storm.now.move_dir}移动"
                if storm.now.move_speed is not None:
                    move += f" {cls._format_number(storm.now.move_speed)} km/h"
                subtitle_parts.append(move)
            if storm.now.wind_speed is not None:
                metrics.append(("中心风速", f"{cls._format_number(storm.now.wind_speed)} km/h", (251, 146, 60)))
            if storm.now.pressure is not None:
                metrics.append(("中心气压", f"{cls._format_number(storm.now.pressure)} hPa", (56, 189, 248)))

        canvas, _ = cls._create_scene(
            "typhoon",
            kicker="热带气旋路径雷达 · 和风天气",
            title=storm.display_name or "热带气旋",
            subtitle="  ·  ".join(subtitle_parts),
            metrics=metrics,
        )

        # Collect all points to compute equal-aspect radar viewport
        all_pts = list(history) + list(forecast)
        if current is not None:
            all_pts.append(current)
        if user_lon is not None and user_lat is not None:
            all_pts.append((user_lon, user_lat))

        lons = [p[0] for p in all_pts]
        lats = [p[1] for p in all_pts]
        mean_lat = sum(lats) / len(lats)
        cos_lat = max(0.3, cos(radians(mean_lat)))

        # Expand bounds to include wind radii if present
        lon_min, lon_max = min(lons), max(lons)
        lat_min, lat_max = min(lats), max(lats)
        if storm.now is not None and storm.now.radius30 is not None:
            max_r = max(
                (v for v in (storm.now.radius30.ne, storm.now.radius30.se, storm.now.radius30.sw, storm.now.radius30.nw) if v),
                default=0.0,
            )
            if max_r > 0:
                dlat_r = max_r / 111.32
                dlon_r = max_r / (111.32 * cos_lat)
                lon_min = min(lon_min, storm.now.lon - dlon_r)
                lon_max = max(lon_max, storm.now.lon + dlon_r)
                lat_min = min(lat_min, storm.now.lat - dlat_r)
                lat_max = max(lat_max, storm.now.lat + dlat_r)

        lon_span = max(3.5, (lon_max - lon_min) * 1.28)
        lat_span = max(3.0, (lat_max - lat_min) * 1.28)
        lon_mid = (lon_min + lon_max) / 2.0
        lat_mid = (lat_min + lat_max) / 2.0

        # Radar plot area inside glass panel
        r_left = sf(134.0)
        r_right = sf(1510.0)
        r_top = sf(228.0)
        r_bottom = sf(936.0)
        pw = r_right - r_left
        ph = r_bottom - r_top

        # Equal geometric scaling: scale = min(pw / (lon_span * cos_lat), ph / lat_span)
        px_per_deg_lat = min(pw / max(1e-4, lon_span * cos_lat), ph / max(1e-4, lat_span))
        px_per_deg_lon = px_per_deg_lat * cos_lat
        cx_px = (r_left + r_right) / 2.0
        cy_px = (r_top + r_bottom) / 2.0

        def to_px(lon: float, lat: float) -> tuple[float, float]:
            return (
                cx_px + (lon - lon_mid) * px_per_deg_lon,
                cy_px - (lat - lat_mid) * px_per_deg_lat,
            )

        # Compute visible geographic bounds for coordinate gridlines
        vis_lon_min = lon_mid - (pw / 2.0) / px_per_deg_lon
        vis_lon_max = lon_mid + (pw / 2.0) / px_per_deg_lon
        vis_lat_min = lat_mid - (ph / 2.0) / px_per_deg_lat
        vis_lat_max = lat_mid + (ph / 2.0) / px_per_deg_lat

        # Radar graticule & compass badge in one tight viewport alpha overlay
        lon_ticks = cls._nice_ticks(vis_lon_min + 0.2, vis_lon_max - 0.2, target_count=6)
        lat_ticks = cls._nice_ticks(vis_lat_min + 0.2, vis_lat_max - 0.2, target_count=5)
        comp_x, comp_y = r_right - s(38), r_top + s(38)
        cr = s(22)
        with cc.alpha_overlay(canvas, (r_left - s(2), r_top - s(2), r_right + s(2), r_bottom + s(2))) as (gd, ox, oy):
            for lo in lon_ticks:
                px, _ = to_px(lo, lat_mid)
                if r_left <= px <= r_right:
                    cc.draw_dashed_line(gd, (px - ox, r_top - oy), (px - ox, r_bottom - oy), (255, 255, 255, 22), s(1.0), dash=s(5), gap=s(7))
            for la in lat_ticks:
                _, py = to_px(lon_mid, la)
                if r_top <= py <= r_bottom:
                    cc.draw_dashed_line(gd, (r_left - ox, py - oy), (r_right - ox, py - oy), (255, 255, 255, 22), s(1.0), dash=s(5), gap=s(7))
            gd.rounded_rectangle(
                (r_left - ox, r_top - oy, r_right - ox, r_bottom - oy),
                radius=s(16),
                outline=(255, 255, 255, 34),
                width=s(1.0),
            )
            gd.ellipse(
                (comp_x - cr - ox, comp_y - cr - oy, comp_x + cr - ox, comp_y + cr - oy),
                fill=(15, 23, 42, 175),
                outline=(255, 255, 255, 50),
                width=s(1.0),
            )

        for lo in lon_ticks:
            px, _ = to_px(lo, lat_mid)
            if r_left + s(24) <= px <= r_right - s(24):
                hemi = "E" if lo >= 0 else "W"
                _ = cc.draw_text(canvas, px, r_bottom + s(16), f"{cls._format_number(abs(lo), 1)}°{hemi}", 14, cc.INK_MUTED, anchor="mt")
        for la in lat_ticks:
            _, py = to_px(lon_mid, la)
            if r_top + s(18) <= py <= r_bottom - s(18):
                hemi = "N" if la >= 0 else "S"
                _ = cc.draw_text(canvas, r_left - s(12), py, f"{cls._format_number(abs(la), 1)}°{hemi}", 14, cc.INK_MUTED, anchor="rm")
        _ = cc.draw_text(canvas, comp_x, comp_y, "N", 14, cc.INK_SECONDARY, bold=True, anchor="mm")

        # Optional user range rings + distance indicator (clipped cleanly inside radar viewport)
        clip_rect = (r_left, r_top, r_right, r_bottom)
        if user_lon is not None and user_lat is not None:
            ux, uy = to_px(user_lon, user_lat)
            rx0, ry0 = int(round(r_left)), int(round(r_top))
            rw, rh = max(2, int(round(pw))), max(2, int(round(ph)))
            ring_layer = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
            rd = ImageDraw.Draw(ring_layer)
            max_vis_km = max(200.0, (vis_lat_max - vis_lat_min) * 111.32 * 0.52)
            ring_step = 100.0 if max_vis_km < 340 else 200.0 if max_vis_km < 680 else 300.0
            pending_ring_labels: list[tuple[float, float, str]] = []
            for mult in (1, 2):
                r_km = ring_step * mult
                r_px = (r_km / 111.32) * px_per_deg_lat
                if s(45) <= r_px <= min(pw, ph) * 0.85:
                    lx_u, ly_u = ux - rx0, uy - ry0
                    rd.ellipse(
                        (lx_u - r_px, ly_u - r_px, lx_u + r_px, ly_u + r_px),
                        outline=(56, 189, 248, 62),
                        width=s(1.2),
                    )
                    candidates = (
                        (ux, uy - r_px + s(10)),
                        (ux, uy + r_px - s(26)),
                        (ux + r_px - s(38), uy),
                    )
                    for cx_cand, cy_cand in candidates:
                        if r_left + s(48) < cx_cand < r_right - s(48) and r_top + s(16) < cy_cand < r_bottom - s(24):
                            pending_ring_labels.append((cx_cand, cy_cand, f"{int(r_km)} km"))
                            break
            ring_mask = cc.rounded_mask((rw, rh), radius=s(16))
            r_alpha = np.array(ring_layer.getchannel("A"), dtype=np.float32) * (np.array(ring_mask, dtype=np.float32) / 255.0)
            ring_layer.putalpha(Image.fromarray(r_alpha.clip(0, 255).astype(np.uint8), mode="L"))
            canvas.alpha_composite(ring_layer, dest=(rx0, ry0))
            for lx, ly, ltxt in pending_ring_labels:
                _ = cc.draw_text(canvas, lx, ly, ltxt, 13, (125, 211, 252, 185), bold=False, anchor="mt")

        # Wind radii around storm center (Beaufort 7 / 10 / 12)
        if storm.now is not None:
            cls._draw_wind_circle(
                canvas,
                storm.now.lon,
                storm.now.lat,
                storm.now.radius30,
                to_px,
                (250, 204, 21, 22),
                (250, 204, 21, 125),
                clip_rect,
            )
            cls._draw_wind_circle(
                canvas,
                storm.now.lon,
                storm.now.lat,
                storm.now.radius50,
                to_px,
                (249, 115, 22, 32),
                (249, 115, 22, 160),
                clip_rect,
            )
            cls._draw_wind_circle(
                canvas,
                storm.now.lon,
                storm.now.lat,
                storm.now.radius64,
                to_px,
                (244, 63, 94, 46),
                (244, 63, 94, 195),
                clip_rect,
            )

        # History track (muted silver dashed)
        hist_col: RGBColor = (148, 163, 184)
        if history:
            h_pts = [to_px(lo, la) for lo, la in history]
            if current is not None and (not h_pts or h_pts[-1] != to_px(*current)):
                h_pts.append(to_px(*current))
            cc.draw_glow_curve(
                canvas,
                h_pts,
                hist_col,
                width=2.4,
                glow_width=0.0,
                glow_alpha=0,
                alpha=185,
                dashed=True,
                dash_len=8.0,
                gap_len=7.0,
            )
            for px, py in h_pts[:-1] if current is not None else h_pts:
                cc.draw_glow_dot(canvas, px, py, 3.6, hist_col, ring_color=None, halo_alpha=0)

        # Forecast track (glowing coral red)
        track_col: RGBColor = (244, 63, 94)
        if forecast:
            f_nodes = ([current] if current is not None else []) + list(forecast)
            f_pts = [to_px(lo, la) for lo, la in f_nodes]
            cc.draw_glow_curve(
                canvas,
                f_pts,
                track_col,
                width=3.8,
                glow_width=13.0,
                glow_alpha=110,
            )
            for px, py in (f_pts[1:] if current is not None else f_pts):
                cc.draw_glow_dot(
                    canvas,
                    px,
                    py,
                    5.2,
                    (15, 23, 42),
                    ring_color=(244, 63, 94, 250),
                    halo_alpha=70,
                )

        obstacles: list[tuple[float, float, float, float]] = []
        clamp_x = (r_left + s(8), r_right - s(8))
        clamp_y = (r_top + s(8), r_bottom - s(8))

        # Reserve marker exclusion boxes so no pill collides with storm center or user dots.
        if user_lon is not None and user_lat is not None:
            ux0, uy0 = to_px(user_lon, user_lat)
            obstacles.append((ux0 - s(20), uy0 - s(20), ux0 + s(20), uy0 + s(20)))
        if current is not None:
            cx0, cy0 = to_px(*current)
            obstacles.append((cx0 - s(28), cy0 - s(28), cx0 + s(28), cy0 + s(28)))

        # Draw markers before pills so pills never get overpainted by glowing dots.
        if current is not None and user_lon is not None and user_lat is not None:
            cx_s, cy_s = to_px(*current)
            ux, uy = to_px(user_lon, user_lat)
            with cc.alpha_overlay(canvas, (min(ux, cx_s) - s(6), min(uy, cy_s) - s(6), max(ux, cx_s) + s(6), max(uy, cy_s) + s(6))) as (dd, ox, oy):
                cc.draw_dashed_line(dd, (ux - ox, uy - oy), (cx_s - ox, cy_s - oy), (125, 211, 252, 145), s(1.6), dash=s(6), gap=s(6))

        if user_lon is not None and user_lat is not None:
            ux, uy = to_px(user_lon, user_lat)
            cc.draw_glow_dot(canvas, ux, uy, 7.2, (56, 189, 248), halo_alpha=135)

        if current is not None:
            cx_s, cy_s = to_px(*current)
            prad = s(30)
            with cc.alpha_overlay(canvas, (cx_s - prad, cy_s - prad, cx_s + prad, cy_s + prad)) as (pd, ox, oy):
                for rad, alpha in ((s(26), 75), (s(17), 125)):
                    pd.ellipse((cx_s - rad - ox, cy_s - rad - oy, cx_s + rad - ox, cy_s + rad - oy), outline=(244, 63, 94, alpha), width=s(1.6))
            cc.draw_glow_dot(canvas, cx_s, cy_s, 8.5, track_col, ring_color=(255, 255, 255, 250), halo_alpha=155)

        # Distance pill between user and storm current center
        if current is not None and user_lon is not None and user_lat is not None:
            cx_s, cy_s = to_px(*current)
            ux, uy = to_px(user_lon, user_lat)
            dist_km = cls._haversine_km(user_lon, user_lat, current[0], current[1])
            mid_x, mid_y = (ux + cx_s) / 2.0, (uy + cy_s) / 2.0
            dx, dy = cx_s - ux, cy_s - uy
            seg_len = max(1.0, sqrt(dx * dx + dy * dy))
            nx_p, ny_p = -dy / seg_len, dx / seg_len
            if ny_p < 0:
                nx_p, ny_p = -nx_p, -ny_p
            dist_txt = f"距你 {int(round(dist_km))} km"
            d_sz = cc.measure_pill_size(dist_txt, font_size=14, pad_x=10, pad_y=4, bold=True)
            dcx, dcy = cc.place_pill_avoiding(
                mid_x + nx_p * s(36),
                mid_y + ny_p * s(36),
                d_sz,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
                obstacles=obstacles,
                offsets=[
                    (0.0, 0.0),
                    (-nx_p * s(72), -ny_p * s(72)),
                    (s(70), s(28)),
                    (-s(70), s(28)),
                    (0.0, s(62)),
                    (0.0, -s(62)),
                ],
                pad=s(10),
            )
            dist_rect = cc.draw_pill(
                canvas,
                dcx,
                dcy,
                dist_txt,
                bg=(12, 28, 52, 224),
                border=(56, 189, 248, 175),
                fg=(186, 230, 253),
                font_size=14,
                pad_x=10,
                pad_y=4,
                bold=True,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
            )
            obstacles.append(dist_rect)

        # Label end of forecast track if timestamp is available
        if forecast and storm.forecast and storm.forecast[-1].time is not None:
            end_pt = storm.forecast[-1]
            ex, ey = to_px(end_pt.lon, end_pt.lat)
            assert end_pt.time is not None
            end_txt = end_pt.time.strftime("%m/%d %H时")
            e_sz = cc.measure_pill_size(end_txt, font_size=13, pad_x=9, pad_y=4, bold=False)
            ecx, ecy = cc.place_pill_avoiding(
                ex,
                ey - s(28),
                e_sz,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
                obstacles=obstacles,
                offsets=[(0.0, 0.0), (0.0, s(56)), (s(52), 0.0), (-s(52), 0.0)],
                pad=s(8),
            )
            e_rect = cc.draw_pill(
                canvas,
                ecx,
                ecy,
                end_txt,
                bg=(34, 16, 30, 210),
                border=(244, 63, 94, 160),
                fg=(254, 205, 211),
                font_size=13,
                pad_x=9,
                pad_y=4,
                bold=False,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
            )
            obstacles.append(e_rect)

        # User label pill
        if user_lon is not None and user_lat is not None:
            ux, uy = to_px(user_lon, user_lat)
            u_sz = cc.measure_pill_size("你的位置", font_size=15, pad_x=11, pad_y=5, bold=True)
            ucx, ucy = cc.place_pill_avoiding(
                ux,
                uy - s(36),
                u_sz,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
                obstacles=obstacles,
                offsets=[
                    (0.0, 0.0),
                    (-s(82), -s(18)),
                    (s(82), -s(18)),
                    (0.0, s(74)),
                    (-s(96), s(36)),
                    (s(96), s(36)),
                    (0.0, -s(72)),
                ],
                pad=s(10),
            )
            u_rect = cc.draw_pill(
                canvas,
                ucx,
                ucy,
                "你的位置",
                bg=(12, 34, 62, 228),
                border=(56, 189, 248, 210),
                fg=cc.INK_PRIMARY,
                font_size=15,
                pad_x=11,
                pad_y=5,
                bold=True,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
            )
            obstacles.append(u_rect)

        # Current storm center label pill
        if current is not None:
            cx_s, cy_s = to_px(*current)
            now_sz = cc.measure_pill_size("台风中心", font_size=15, pad_x=11, pad_y=5, bold=True)
            ncx, ncy = cc.place_pill_avoiding(
                cx_s + s(78),
                cy_s,
                now_sz,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
                obstacles=obstacles,
                offsets=[
                    (0.0, 0.0),
                    (0.0, -s(42)),
                    (0.0, s(42)),
                    (-s(156), 0.0),
                    (s(36), -s(52)),
                    (s(36), s(52)),
                    (-s(78), s(64)),
                ],
                pad=s(10),
            )
            _ = cc.draw_pill(
                canvas,
                ncx,
                ncy,
                "台风中心",
                bg=(42, 14, 28, 232),
                border=(244, 63, 94, 225),
                fg=cc.INK_PRIMARY,
                font_size=15,
                pad_x=11,
                pad_y=5,
                bold=True,
                clamp_x=clamp_x,
                clamp_y=clamp_y,
            )

        cc.draw_footer(
            canvas,
            "路径为数值预报，实际以官方预警为准",
            [
                ("line", track_col, "预测路径"),
                ("dashed", hist_col, "已走路径"),
            ],
        )
        return cc.export_png(canvas)
