import io
import math
import os
import struct
import unittest
from datetime import datetime, timedelta, timezone
from typing import cast, override
from unittest.mock import AsyncMock, patch

import numpy as np
from PIL import Image

from core.handlers.common import BotDependencies
from tests.support import FakeReports, FakeWeather

_ = os.environ.setdefault("BOT_TOKEN", "test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-qweather-key")

from core.config import settings
from core.handlers.weather import WeatherHandlers, select_auto_chart_type
from domain.models import (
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
from services.chart_cache import PreparedChart, chart_cache_key
from services.telegram_rich import rich
from services.visualizer import FloatArray, Visualizer


LOCAL_TZ = timezone(timedelta(hours=8))
START = datetime(2026, 7, 27, 8, tzinfo=LOCAL_TZ)


def make_weather() -> WeatherData:
    hourly: list[HourlyForecast] = []
    for index in range(24):
        hourly.append(
            HourlyForecast(
                time=START + timedelta(hours=index),
                temp=28 + (index % 7) * 0.6,
                feels_like=None if index == 5 else 30 + (index % 6) * 0.7,
                feels_like_source=None if index == 5 else "caiyun",
                text="晴",
                icon="100",
                pop=10,
                precip=0,
                precip_kind="amount",
                precip_source="qweather",
            )
        )
    daily = [
        DailyForecast(
            date=(START + timedelta(days=index)).replace(tzinfo=None),
            temp_min=23 + index % 4,
            temp_max=31 + index % 5,
            text_day="晴" if index % 3 else "中雨",
            icon_day="100" if index % 3 else "306",
            text_night="多云",
            icon_night="150",
        )
        for index in range(15)
    ]
    return WeatherData(
        update_time=START,
        location_name="广州",
        coords="113.26,23.13",
        now_temp=28,
        now_feels_like=31,
        now_text="晴",
        now_icon="100",
        now_precip=0,
        hourly=hourly,
        daily=daily,
    )


def make_minutely_weather() -> WeatherData:
    data = make_weather().model_copy(deep=True)
    entries: list[MinutelyPrecipitation] = []
    for index in range(24):
        amt = 0.0
        if 4 <= index <= 14:
            amt = max(0.05, 1.15 - abs(index - 9) * 0.2)
        entries.append(
            MinutelyPrecipitation(
                time=START + timedelta(minutes=index * 5),
                precip=amt,
                precip_kind="amount",
                interval_minutes=5,
            )
        )
    data.minutely = entries
    return data


def make_tide_forecast() -> TideForecast:
    day = START.replace(hour=0, minute=0)
    hourly: list[tuple[datetime, float]] = []
    for index in range(24):
        height = 1.65 + 1.05 * math.sin((index - 2) * math.pi / 6.2)
        hourly.append((day + timedelta(hours=index), round(height, 2)))
    extremes = [
        TideExtreme(time=day + timedelta(hours=5), height=2.68, is_high=True),
        TideExtreme(time=day + timedelta(hours=11), height=0.61, is_high=False),
        TideExtreme(time=day + timedelta(hours=17), height=2.62, is_high=True),
        TideExtreme(time=day + timedelta(hours=23), height=0.72, is_high=False),
    ]
    return TideForecast(
        station=TideStation(id="T1", name="厦门港", lat=24.45, lon=118.08),
        date=day,
        extremes=extremes,
        hourly=hourly,
    )


def make_typhoon_storm() -> TropicalStorm:
    now = TyphoonPoint(
        time=START,
        lat=21.8,
        lon=116.8,
        type="TY",
        pressure=955,
        wind_speed=155,
        move_dir="西北",
        move_speed=20,
        radius30=TyphoonWindRadius(ne=280, se=250, sw=220, nw=240),
        radius50=TyphoonWindRadius(ne=140, se=120, sw=110, nw=120),
        radius64=TyphoonWindRadius(ne=70, se=60, sw=55, nw=60),
    )
    track = [
        TyphoonPoint(time=START - timedelta(hours=18), lat=19.6, lon=120.2),
        TyphoonPoint(time=START - timedelta(hours=12), lat=20.3, lon=119.0),
        TyphoonPoint(time=START - timedelta(hours=6), lat=21.1, lon=117.9),
    ]
    forecast = [
        TyphoonPoint(time=START + timedelta(hours=6), lat=22.4, lon=115.6),
        TyphoonPoint(time=START + timedelta(hours=12), lat=23.1, lon=114.5),
        TyphoonPoint(time=START + timedelta(hours=24), lat=23.8, lon=113.1),
    ]
    return TropicalStorm(id="2608", name="韦帕", now=now, track=track, forecast=forecast)


def _decode_png(raw: bytes | None) -> Image.Image:
    assert raw is not None, "Expected rendered PNG bytes"
    assert raw.startswith(b"\x89PNG\r\n\x1a\n"), "Expected PNG magic bytes"
    img = Image.open(io.BytesIO(raw))
    _ = img.load()
    return img


class AutoChartSelectionTests(unittest.TestCase):
    original_enabled: bool = False

    @override
    def setUp(self):
        self.original_enabled = settings.enable_weather_plots
        settings.enable_weather_plots = True

    @override
    def tearDown(self):
        settings.enable_weather_plots = self.original_enabled

    def test_default_card_carries_no_chart(self):
        """默认卡片不自动配图。"""
        data = make_weather()
        self.assertIsNone(select_auto_chart_type(data, "default"))
        self.assertIsNone(select_auto_chart_type(data, "hourly"))
        self.assertIsNone(select_auto_chart_type(data, "indices"))
        self.assertEqual(select_auto_chart_type(data, "daily"), "daily")
        self.assertEqual(select_auto_chart_type(data, "rain"), "rain")

    def test_rain_no_longer_forces_a_chart_onto_the_default_card(self):
        """下雨也不再往默认卡片上塞图 —— 卡片自己就写着降水信息。"""
        current = make_weather().model_copy(update={"is_raining": True})
        self.assertIsNone(select_auto_chart_type(current, "default"))

        snow = make_weather().model_copy(update={"now_text": "小雪"})
        self.assertIsNone(select_auto_chart_type(snow, "default"))

        amount = make_weather().model_copy(deep=True)
        amount.hourly[7].precip = 0.1
        self.assertIsNone(select_auto_chart_type(amount, "default"))

    def test_disabled_plots_win_over_every_view(self):
        data = make_weather()
        settings.enable_weather_plots = False
        for view in ("default", "hourly", "daily", "rain", "indices"):
            self.assertIsNone(select_auto_chart_type(data, view))


class ChartLabelLogicTests(unittest.TestCase):
    def test_rain_label_mask_marks_only_meaningful_hours(self):
        probability = cast(FloatArray, np.array([0.0, 29.0, 40.0, np.nan, 10.0]))
        precipitation = cast(FloatArray, np.array([0.0, 0.0, 0.0, 0.5, np.nan]))
        mask = Visualizer.rain_label_mask(probability, precipitation)
        self.assertEqual(mask.tolist(), [False, False, True, True, False])

    def test_precipitation_units_are_not_mixed(self):
        self.assertEqual(Visualizer.format_precip_label(0.8, "amount"), "0.8")
        self.assertEqual(Visualizer.format_precip_label(1.2, "intensity"), "1.2")

    def test_hourly_temperature_labels_are_glanceable(self):
        actual = cast(FloatArray, np.array([26.0, 27.0, 33.0, 30.0, 25.0, 28.0]))
        planned = Visualizer.plan_hourly_temp_annotations(actual)
        labels = [text for _idx, text in planned]
        self.assertGreaterEqual(len(labels), 2)
        self.assertLessEqual(len(labels), 3)
        self.assertTrue(any(text.startswith("现在 ") for text in labels))
        self.assertTrue(any("33°" in text for text in labels))
        self.assertTrue(any("25°" in text for text in labels))

    def test_daily_temperature_emphasis_stays_sparse(self):
        highs = cast(FloatArray, np.array([31.0, 33.0, 36.0, 32.0, 30.0]))
        lows = cast(FloatArray, np.array([24.0, 25.0, 26.0, 22.0, 23.0]))
        high_emph, low_emph = Visualizer.plan_daily_temp_emphasis(highs, lows)
        self.assertEqual(high_emph, {0, 2})
        self.assertEqual(low_emph, {0, 3})

    def test_rain_chart_plans_each_spell_with_its_total(self):
        """每一场雨标自己的累计雨量，而不是全天只给一个峰值。"""
        precip = cast(FloatArray, np.zeros(24, dtype=float))
        # 第一场：3 小时共 4.0mm；隔一小时后第二场：2 小时共 0.9mm。
        precip[3], precip[4], precip[5] = 1.0, 2.4, 0.6
        precip[8], precip[9] = 0.6, 0.3

        planned = Visualizer.plan_hourly_rain_spells(precip, "amount")
        labels = [spell.label for spell in planned]
        self.assertEqual(labels, ["4mm", "0.9mm"])
        self.assertNotIn("2.4mm", labels)
        self.assertNotIn("0.6mm", labels)

    def test_rain_chart_caps_the_number_of_spell_labels(self):
        """零散小雨很多时只标最大的几场，不让标签糊满整张图。"""
        precip = cast(FloatArray, np.zeros(24, dtype=float))
        for index in range(0, 20, 2):  # 10 场互不相连的雨
            precip[index] = 0.5 + index / 10
        planned = Visualizer.plan_hourly_rain_spells(precip, "amount")
        self.assertLessEqual(len(planned), 3)


class ChartRenderingTests(unittest.TestCase):
    def test_all_six_charts_render_dark_frosted_landscape_pngs(self):
        data = make_minutely_weather()
        data.hourly[3].pop = 65
        data.hourly[3].precip = 0.8
        data.hourly[4].pop = 80
        data.hourly[4].precip = 2.6

        expected = (
            int(round(Visualizer.FIGSIZE[0] * Visualizer.DPI)),
            int(round(Visualizer.FIGSIZE[1] * Visualizer.DPI)),
        )
        self.assertEqual(expected, (1620, 1080))

        pngs: list[tuple[str, bytes | None]] = [
            ("hourly_temp", Visualizer.draw_hourly_temp_chart(data)),
            ("hourly_rain", Visualizer.draw_hourly_rain_chart(data)),
            ("daily_temp", Visualizer.draw_daily_temp_chart(data)),
            ("minutely_rain", Visualizer.draw_minutely_rain_chart(data)),
            ("tide", Visualizer.draw_tide_chart(make_tide_forecast())),
            ("typhoon", Visualizer.draw_typhoon_track_chart(make_typhoon_storm(), 113.26, 23.13)),
        ]
        for name, raw in pngs:
            with self.subTest(chart=name):
                assert raw is not None
                self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(struct.unpack(">II", raw[16:24]), expected)
                img = _decode_png(raw)
                # Corner backdrop pixels must be dark night-mode tones, not bright white.
                corner_pixel = cast(tuple[int, int, int], img.getpixel((12, 12)))
                r, g, b = corner_pixel
                self.assertLess(max(r, g, b), 70, f"{name} 角落底色应为深邃夜间色调")

    def test_boundary_cases_render_cleanly(self):
        # Empty precipitation & missing probability + rare CJK glyphs in location name
        empty_rain = make_weather().model_copy(deep=True)
        empty_rain.location_name = "厦门筼筜湖超长测试观测站点名称边界"
        for idx, hour in enumerate(empty_rain.hourly):
            hour.pop = None if idx % 5 == 0 else 0.0
            hour.precip = 0.0
        _ = _decode_png(Visualizer.draw_hourly_rain_chart(empty_rain))

        # Daily <= 7 days branch + flat min/max day
        short_daily = make_weather().model_copy(deep=True)
        short_daily.daily = short_daily.daily[:7]
        short_daily.daily[2].temp_min = 26
        short_daily.daily[2].temp_max = 26
        _ = _decode_png(Visualizer.draw_daily_temp_chart(short_daily))

        # Zero-rain minutely
        dry_minutely = make_minutely_weather()
        for entry in dry_minutely.minutely:
            entry.precip = 0.0
        _ = _decode_png(Visualizer.draw_minutely_rain_chart(dry_minutely))

        # Typhoon without user coords
        _ = _decode_png(Visualizer.draw_typhoon_track_chart(make_typhoon_storm()))

    def test_cache_namespace_is_bumped_for_new_rendering(self):
        self.assertTrue(chart_cache_key(make_weather(), "temp").startswith("chart:v18:"))


class AutoChartDeliveryTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self):
        rich.reset()

    async def test_chart_preparation_failure_falls_back_without_raising(self):
        data = make_weather()
        handlers = WeatherHandlers(BotDependencies(FakeWeather(data), FakeReports()))

        with patch(
            "core.handlers.weather.prepare_chart",
            new=AsyncMock(side_effect=RuntimeError("cache unavailable")),
        ):
            selected = await handlers.prepare_auto_chart(data, "default")

        self.assertIsNone(selected)

    async def test_chart_is_prepared_only_for_subject_views(self):
        data = make_weather()
        handlers = WeatherHandlers(BotDependencies(FakeWeather(data), FakeReports()))
        prepared = PreparedChart(
            chart_type="daily",
            caption="逐日温度",
            file_id="cached-file-id",
        )

        with patch(
            "core.handlers.weather.prepare_chart", new=AsyncMock(return_value=prepared)
        ) as prepare:
            self.assertIsNone(await handlers.prepare_auto_chart(data, "default"))
            self.assertIsNone(await handlers.prepare_auto_chart(data, "indices"))
            prepare.assert_not_awaited()

            selected = await handlers.prepare_auto_chart(data, "daily")
            self.assertEqual(selected, prepared)
            prepare.assert_awaited_once_with(data, "daily")


if __name__ == "__main__":
    _ = unittest.main()
