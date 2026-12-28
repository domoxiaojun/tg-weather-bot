"""Fact-grounded weather insights: outing windows and concise action tips.

All insights derive strictly from real provider fields (hourly precipitation,
probability, temperature, UV, wind, AQI). Missing provider metrics (such as
feels-like temperature) are never estimated or fabricated.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from domain.models import HourlyForecast, WeatherData

WindowKind = Literal["dry_window", "rain_clearing", "lightest_rain", "cool_window", "pleasant"]


@dataclass(frozen=True, slots=True)
class OutingWindow:
    """Recommended time window for commuting or outdoor activities."""

    start_time: str
    end_time: str
    kind: WindowKind
    summary: str
    temp_min: float | None = None
    temp_max: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "start_time": self.start_time,
            "end_time": self.end_time,
            "kind": self.kind,
            "summary": self.summary,
            "temp_min_c": round(self.temp_min, 1) if self.temp_min is not None else None,
            "temp_max_c": round(self.temp_max, 1) if self.temp_max is not None else None,
        }


def _is_wet_hour(hour: HourlyForecast) -> bool:
    if hour.precip is not None and hour.precip >= 0.2:
        return True
    if hour.pop is not None and hour.pop >= 50.0:
        return True
    return any(word in (hour.text or "") for word in ("雨", "雪", "冰雹", "雷"))


def _wet_score(hour: HourlyForecast) -> float:
    precip = float(hour.precip or 0.0)
    pop = float(hour.pop or 0.0)
    return precip * 10.0 + pop / 20.0


def _fmt_temp(value: float) -> str:
    rounded = round(value, 1)
    return str(int(rounded)) if rounded.is_integer() else f"{rounded:g}"


def find_best_outing_window(data: WeatherData) -> OutingWindow | None:
    """Identify the best upcoming outing window within the next 12 forecast hours."""
    hours = data.hourly[:12]
    if len(hours) < 3:
        return None

    wet_flags = [_is_wet_hour(hour) for hour in hours]
    wet_count = sum(1 for flag in wet_flags if flag)

    # Case 1: Mixed wet & dry hours -> highlight the most useful rain-free window.
    if 0 < wet_count < len(hours):
        dry_runs: list[tuple[int, int]] = []
        start: int | None = None
        for idx, is_wet in enumerate(wet_flags):
            if not is_wet and start is None:
                start = idx
            elif is_wet and start is not None:
                dry_runs.append((start, idx - 1))
                start = None
        if start is not None:
            dry_runs.append((start, len(hours) - 1))

        # Prefer a dry window >= 2 hours; fall back to the longest single-hour gap.
        viable = [run for run in dry_runs if (run[1] - run[0] + 1) >= 2] or dry_runs
        # Prefer earliest useful window if it starts now and lasts >= 2h; else longest.
        best = (
            viable[0]
            if viable[0][0] == 0 and (viable[0][1] - viable[0][0] + 1) >= 2
            else max(viable, key=lambda r: (r[1] - r[0], -r[0]))
        )
        head, tail = best
        segment = hours[head : tail + 1]
        t_min = min(h.temp for h in segment)
        t_max = max(h.temp for h in segment)
        s_str = hours[head].time.strftime("%H:%M")
        # End hour describes the upper bound of the last dry hour (+1h if another hour follows).
        end_hour_dt = hours[tail + 1].time if tail + 1 < len(hours) else hours[tail].time
        e_str = end_hour_dt.strftime("%H:%M")

        if head == 0 and tail + 1 < len(hours):
            summary = f"{e_str}前无雨适宜出行，{e_str}起可能转雨"
            kind: WindowKind = "dry_window"
        elif head > 0 and tail == len(hours) - 1:
            summary = f"{s_str}后降雨转停，更适合外出"
            kind = "rain_clearing"
        else:
            summary = f"{s_str}–{e_str}为降雨间歇窗口（{_fmt_temp(t_min)}~{_fmt_temp(t_max)}°C）"
            kind = "dry_window"
        return OutingWindow(
            start_time=s_str,
            end_time=e_str,
            kind=kind,
            summary=summary,
            temp_min=t_min,
            temp_max=t_max,
        )

    # Case 2: All upcoming 12h are wet -> find the least-intense 2-hour window.
    if wet_count == len(hours):
        best_idx = min(range(len(hours) - 1), key=lambda i: _wet_score(hours[i]) + _wet_score(hours[i + 1]))
        segment = hours[best_idx : best_idx + 2]
        s_str = segment[0].time.strftime("%H:%M")
        e_str = (hours[best_idx + 2].time if best_idx + 2 < len(hours) else segment[-1].time).strftime("%H:%M")
        return OutingWindow(
            start_time=s_str,
            end_time=e_str,
            kind="lightest_rain",
            summary=f"全程多雨，{s_str}–{e_str}雨势相对最弱",
            temp_min=min(h.temp for h in segment),
            temp_max=max(h.temp for h in segment),
        )

    # Case 3: Dry but hot (>= 33°C peak) -> pick coolest 3-hour daytime/evening slot.
    temps = [h.temp for h in hours]
    peak_temp = max(temps)
    if peak_temp >= 33.0:
        win = min(3, len(hours))
        best_idx = min(
            range(len(hours) - win + 1),
            key=lambda i: sum(temps[i : i + win]) / win,
        )
        segment = hours[best_idx : best_idx + win]
        seg_max = max(h.temp for h in segment)
        if peak_temp - seg_max >= 2.0:
            s_str = segment[0].time.strftime("%H:%M")
            e_str = segment[-1].time.strftime("%H:%M")
            return OutingWindow(
                start_time=s_str,
                end_time=e_str,
                kind="cool_window",
                summary=f"{s_str}–{e_str}相对凉爽（≤{_fmt_temp(seg_max)}°C），避开高温峰",
                temp_min=min(h.temp for h in segment),
                temp_max=seg_max,
            )

    return None


def build_quick_tips(data: WeatherData) -> list[str]:
    """Derive 1–3 concise, fact-grounded outing tips from real weather fields.

    Never fabricates missing metrics and uses plain Chinese text (no system
    emoji) so Rich custom-emoji policy stays spotless.
    """
    tips: list[str] = []
    day = data.get_current_daily_forecast()
    pops = [hour.pop for hour in data.get_upcoming_hours() if hour.pop is not None]
    rain_soon = (
        data.is_raining
        or (data.now_precip or 0) > 0
        or (bool(pops) and max(pops) >= 50)
        or (day is not None and (day.precip or 0) >= 1.0)
    )
    if rain_soon:
        tips.append("建议带伞")

    outing = find_best_outing_window(data)
    if outing is not None and outing.kind in {"dry_window", "rain_clearing", "cool_window"}:
        tips.append(outing.summary)

    try:
        wind_scale = int(str(data.now_wind_scale).split("-")[-1]) if data.now_wind_scale else 0
    except ValueError:
        wind_scale = 0
    gust_candidates = [g for g in (data.now_wind_gust, *(h.wind_gust for h in data.hourly[:12])) if g is not None]
    peak_gust = max(gust_candidates) if gust_candidates else None
    if peak_gust is not None and peak_gust >= 45.0:
        tips.append(f"阵风可达 {int(round(peak_gust))}km/h，外出防风")

    uv_high = False
    if day is not None and day.uv_index not in (None, ""):
        try:
            uv_high = float(day.uv_index) >= 6
        except (TypeError, ValueError):
            uv_high = False
    if not uv_high and data.now_uv_index is not None and data.now_uv_index >= 6:
        uv_high = True
    if uv_high:
        tips.append("紫外线强注意防晒")

    if day is not None:
        if day.temp_max >= 34:
            tips.append("注意防暑降温")
        elif day.temp_min <= 3:
            tips.append("气温偏低注意保暖")
        elif (day.temp_max - day.temp_min) >= 10:
            tips.append("昼夜温差大注意添衣")

    if data.air_quality is not None and data.air_quality.aqi is not None and data.air_quality.aqi >= 150:
        tips.append("空气欠佳减少户外剧烈运动")

    if wind_scale >= 5 and not (peak_gust is not None and peak_gust >= 45.0):
        tips.append("风力较大外出防风")

    if not tips and not data.alerts:
        if 16 <= data.now_temp <= 28 and (data.air_quality is None or (data.air_quality.aqi or 0) < 100):
            tips.append("体感舒适，适宜出行")
    return tips[:3]
