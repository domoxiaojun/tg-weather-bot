#!/usr/bin/env python
"""Fail if Pillow charts/cards would render Chinese as tofu boxes.

Exercises the real Pillow font resolution, OpenType cmap coverage (common +
rare CJK fallback), and all chart/card renderers without Matplotlib or SciPy.
"""

import os
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_ = os.environ.setdefault("BOT_TOKEN", "ci-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "ci-key")

from datetime import datetime, timedelta, timezone  # noqa: E402

from PIL import ImageFont  # noqa: E402

from domain.models import (  # noqa: E402
    DailyForecast,
    HourlyForecast,
    MinutelyPrecipitation,
    TideExtreme,
    TideForecast,
    TideStation,
    TropicalStorm,
    TyphoonPoint,
    TyphoonWindRadius,
    WeatherData,
)
from services import chart_canvas as cc  # noqa: E402
from services.visualizer import Visualizer  # noqa: E402
from services.weather_card import render_compare_card, render_weather_card  # noqa: E402

TZ = timezone(timedelta(hours=8))
PROBE_TEXT = "北京 逐小时温度 周日 降水 潮汐 台风"
RARE_CJK_PROBE = "衢州 亳州 氹仔"


def build_weather() -> WeatherData:
    start = datetime(2026, 7, 26, 8, tzinfo=TZ)
    return WeatherData(
        source="qweather",
        location_name="北京, 北京市",
        coords="116.4,39.9",
        now_temp=30,
        now_text="晴",
        now_icon="100",
        summary="当前 晴",
        update_time=start,
        hourly=[
            HourlyForecast(
                time=start + timedelta(hours=i),
                temp=25 + i % 5,
                feels_like=27 + i % 3,
                text="多云",
                icon="101",
                pop=float(i * 4 % 100),
                precip=0.1 * (i % 3),
                precip_kind="amount",
            )
            for i in range(24)
        ],
        daily=[
            DailyForecast(
                date=datetime(2026, 7, 26) + timedelta(days=i),
                temp_min=22 + i,
                temp_max=31 + i,
                text_day="晴",
                icon_day="100",
                text_night="多云",
                icon_night="151",
            )
            for i in range(5)
        ],
        minutely=[
            MinutelyPrecipitation(
                time=start + timedelta(minutes=5 * i),
                precip=0.15 if 3 <= i <= 10 else 0.0,
                precip_type="rain",
                precip_kind="amount",
                interval_minutes=5,
            )
            for i in range(24)
        ],
    )


def build_tide() -> TideForecast:
    day = datetime(2026, 7, 26, 0, tzinfo=TZ)
    return TideForecast(
        station=TideStation(id="T1", name="青岛港"),
        date=day,
        extremes=[
            TideExtreme(time=day.replace(hour=4, minute=23), height=3.82, is_high=True),
            TideExtreme(time=day.replace(hour=10, minute=47), height=0.74, is_high=False),
        ],
        hourly=[(day + timedelta(hours=h), 2.2 + 1.5 * ((h % 12) / 6.0 - 1.0)) for h in range(24)],
    )


def build_storm() -> TropicalStorm:
    now = datetime(2026, 7, 26, 8, tzinfo=TZ)
    return TropicalStorm(
        id="NP2601",
        name="演示台风",
        basin="NP",
        year="2026",
        now=TyphoonPoint(
            time=now,
            lat=21.2,
            lon=116.5,
            type="TY",
            pressure=965,
            wind_speed=135,
            radius30=TyphoonWindRadius(ne=280, se=260, sw=240, nw=260),
        ),
        forecast=[
            TyphoonPoint(time=now + timedelta(hours=12 * i), lat=21.2 + i * 0.8, lon=116.5 - i * 1.1, type="TY")
            for i in range(1, 5)
        ],
    )


# Debian/Ubuntu fonts-noto-cjk ships these for rare-glyph fallback beyond the GB2312 bundled font.
_REQUIRED_FALLBACK_FILES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
)


def main() -> int:
    failures: list[str] = []

    if sys.platform.startswith("linux"):
        for path in _REQUIRED_FALLBACK_FILES:
            if os.path.isfile(path):
                print(f"system fallback font OK: {path}")
            else:
                failures.append(
                    f"missing system fallback font {path} — install fonts-noto-cjk"
                )

    prim_reg, prim_bold, fb_reg = cc.pillow_font_status()
    family, regular_w, bold_w = Visualizer.font_status()
    print(f"Pillow primary regular={prim_reg!r} bold={prim_bold!r} fallback={fb_reg!r}")
    print(f"Visualizer font_status: family={family!r} regular={regular_w} bold={bold_w}")

    if not prim_reg:
        failures.append("no CJK font resolved for Pillow — charts would fall back to bitmap default")
    else:
        try:
            _ = ImageFont.truetype(prim_reg, size=24)
        except OSError as error:
            failures.append(f"Pillow failed to load primary font {prim_reg}: {error}")

        primary_cmap = cc.parse_font_charmap(prim_reg)
        fallback_cmap: frozenset[int] = cc.parse_font_charmap(fb_reg) if fb_reg else frozenset()
        combined_cmap: frozenset[int] = primary_cmap | fallback_cmap
        missing_common = [ch for ch in PROBE_TEXT if ch.strip() and ord(ch) not in primary_cmap]
        if missing_common:
            failures.append(f"primary font lacks common glyphs: {''.join(missing_common)}")
        else:
            print(f"primary glyph coverage OK ({len(primary_cmap)} codepoints): {PROBE_TEXT}")

        missing_rare = [ch for ch in RARE_CJK_PROBE if ch.strip() and ord(ch) not in combined_cmap]
        if missing_rare:
            failures.append(f"primary+fallback fonts lack rare CJK glyphs: {''.join(missing_rare)}")
        else:
            print(f"rare CJK fallback coverage OK: {RARE_CJK_PROBE}")

    weather = build_weather()
    weather_sh = weather.model_copy(
        update={
            "location_name": "上海, 上海市",
            "coords": "121.47,31.23",
            "now_temp": 27.0,
            "now_text": "多云",
            "now_icon": "101",
        }
    )
    renders: tuple[tuple[str, bytes | None], ...] = (
        ("hourly_temp", Visualizer.draw_hourly_temp_chart(weather)),
        ("hourly_rain", Visualizer.draw_hourly_rain_chart(weather)),
        ("daily_temp", Visualizer.draw_daily_temp_chart(weather)),
        ("minutely_rain", Visualizer.draw_minutely_rain_chart(weather)),
        ("weather_card", render_weather_card(weather)),
        ("compare_card", render_compare_card([weather, weather_sh])),
        ("tide", Visualizer.draw_tide_chart(build_tide())),
        ("typhoon", Visualizer.draw_typhoon_track_chart(build_storm(), 113.57, 22.27)),
    )
    for name, png in renders:
        if not png or not png.startswith(b"\x89PNG"):
            failures.append(f"{name} render failed")
        else:
            print(f"{name}: {len(png)} bytes OK")

    if failures:
        print("\nFAILED:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("\nPillow CJK font & chart smoke check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
