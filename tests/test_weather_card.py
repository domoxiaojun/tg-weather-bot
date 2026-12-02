import io
import os
import unittest
from datetime import datetime, timedelta

from PIL import Image

_ = os.environ.setdefault("BOT_TOKEN", "test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-qweather-key")

from domain.models import AirQuality, DailyForecast, HistoricalDaySummary, WarningAlert, WeatherData
from services.weather_card import card_rows, render_weather_card


def _make_full_weather(
    *,
    location_name: str = "潮安, 广东省",
    now_temp: float = 25,
    now_feels_like: float | None = 27,
    now_text: str = "中雨",
    now_icon: str = "306",
    summary: str = "降雨还将持续 120 分钟，出门请携带雨具。",
) -> WeatherData:
    stamp = datetime(2026, 8, 25, 10, 46)
    return WeatherData(
        source="fusion",
        location_name=location_name,
        coords="116.68,23.46",
        update_time=stamp,
        now_temp=now_temp,
        now_feels_like=now_feels_like,
        now_text=now_text,
        now_icon=now_icon,
        now_wind_dir="东风",
        now_wind_scale="3",
        now_wind_speed=12,
        now_humidity=90,
        summary=summary,
        daily=[
            DailyForecast(
                date=stamp,
                temp_min=24,
                temp_max=29,
                text_day="中雨",
                icon_day="306",
                text_night="暴雨",
                icon_night="310",
                precip=9.5,
                precip_kind="amount",
                uv_index="11",
                sunrise="05:52",
                sunset="19:50",
            )
        ],
        alerts=[
            WarningAlert(
                title="暴雨防御提醒",
                type="Rainstorm",
                level="橙色",
                text="请注意防范强降雨。",
                pub_time=stamp,
                source="QWeather",
            )
        ],
        air_quality=AirQuality(aqi=18, category="优"),
        yesterday=HistoricalDaySummary(date=stamp - timedelta(days=1), temp_max=28, temp_min=23),
        attributions=["气象数据由和风天气与彩云天气提供"],
    )


def _decode_png(raw: bytes) -> Image.Image:
    assert raw.startswith(b"\x89PNG\r\n\x1a\n"), "Expected PNG magic bytes"
    img = Image.open(io.BytesIO(raw))
    _ = img.load()
    return img


class WeatherCardTests(unittest.TestCase):
    def test_render_full_card_returns_valid_png(self) -> None:
        raw = render_weather_card(_make_full_weather())
        img = _decode_png(raw)
        self.assertEqual(img.width, 1000)
        self.assertGreater(img.height, 900)
        self.assertLess(img.height, 2000)

    def test_render_minimal_card_without_optional_fields(self) -> None:
        stamp = datetime(2026, 8, 25, 10, 46)
        minimal = WeatherData(
            source="qweather",
            location_name="拉萨",
            coords="91.11,29.97",
            update_time=stamp,
            now_temp=18,
            now_text="晴",
            now_icon="100",
        )
        raw = render_weather_card(minimal)
        img = _decode_png(raw)
        self.assertEqual(img.width, 1000)
        self.assertGreater(img.height, 300)

    def test_weather_mood_themes_distinct_and_supported(self) -> None:
        icon_samples = ("100", "150", "101", "104", "306", "302", "400", "502", "999")
        rendered: dict[str, Image.Image] = {}
        for code in icon_samples:
            weather = _make_full_weather(now_icon=code)
            rendered[code] = _decode_png(render_weather_card(weather))
            self.assertEqual(rendered[code].width, 1000)

        # Sunny vs thunder top-right atmospheric halo pixels must differ noticeably.
        sunny_px = rendered["100"].getpixel((840, 120))
        thunder_px = rendered["302"].getpixel((840, 120))
        self.assertNotEqual(sunny_px, thunder_px)

    def test_long_text_boundaries_and_odd_bento_items(self) -> None:
        weather = _make_full_weather(
            location_name="新疆维吾尔自治区克孜勒苏柯尔克孜自治州阿图什市",
            summary=(
                "未来两小时内局地仍有较强对流降水，并伴有6到8级短时阵风和雷电活动。"
                + "请注意避开低洼积水路段，户外作业人员及时回到安全室内。" * 2
            ),
        )
        weather.alerts.append(
            WarningAlert(
                title="雷电黄色预警信号生效中请注意防范",
                type="Thunderstorm",
                level="黄色",
                text="预计未来6小时内可能发生雷电活动，局地伴有短时强降水和雷暴大风。",
            )
        )
        # Drop 3 fields to produce an odd count of Bento tiles
        weather.yesterday = None
        weather.air_quality = None
        if weather.daily:
            weather.daily[0].uv_index = None
        weather.attributions = [
            "QWeather Data Service (https://www.qweather.com)",
            "ColorfulClouds Weather (https://caiyunapp.com)",
            "Extra attribution line for wrapping verification",
        ]
        img = _decode_png(render_weather_card(weather))
        self.assertEqual(img.width, 1000)
        self.assertGreater(img.height, 800)

    def test_card_rows_compatibility(self) -> None:
        weather = _make_full_weather()
        rows = dict(card_rows(weather))
        self.assertEqual(rows["气温"], "24~29°C")
        self.assertEqual(rows["日间/夜间"], "中雨 → 暴雨")
        self.assertEqual(rows["湿度"], "90%")
        self.assertEqual(rows["降水"], "9.5mm")
        self.assertEqual(rows["紫外线"], "11")
        self.assertEqual(rows["日出/日落"], "05:52 / 19:50")
        self.assertEqual(rows["比昨天"], "最高 +1°")
        self.assertEqual(rows["空气质量"], "18 · 优")

        weather.daily[0].precip_kind = "intensity"
        self.assertIn(("降水", "9.5mm/h"), card_rows(weather))

        weather.daily[0].text_night = "中雨"
        self.assertIn(("全天", "中雨"), card_rows(weather))
