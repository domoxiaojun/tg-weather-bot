import io
import os
import unittest
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Self, cast, override
from unittest.mock import AsyncMock, patch

from PIL import Image
from telegram import PhotoSize, Update

_ = os.environ.setdefault("BOT_TOKEN", "test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-qweather-key")

from core.bot import weather_commands
from core.handlers.callbacks import CallbackHandlers
from core.handlers.common import BotDependencies, parse_chart_request
from core.handlers.weather import WeatherHandlers
from domain.models import AirQuality, DailyForecast, HistoricalDaySummary, WarningAlert, WeatherData
from domain.payloads import text_value
from services.chart_cache import (
    CHART_PROFILES,
    chart_cache_key,
    get_chart_caption,
    normalize_chart_type,
    render_chart_bytes,
)
from services import weather_card
from services.weather_card import card_rows, render_weather_card
from tests.support import FakeReports, FakeWeather, TelegramHarness, await_arguments
from utils.formatter import get_weather_keyboard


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
        # Edge backdrop pixel must be dark night-mode tone, not sunlit light canvas.
        corner_px = cast(tuple[int, int, int], img.getpixel((10, 10)))
        self.assertLess(max(corner_px), 75)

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

    def test_chart_cache_supports_card_type_and_fingerprint(self) -> None:
        for alias in ("card", "CARD", "卡片", "天气卡片", "天气卡"):
            self.assertEqual(normalize_chart_type(alias), "card")
        self.assertEqual(CHART_PROFILES["card"], "card")

        weather = _make_full_weather()
        self.assertEqual(get_chart_caption(weather, "card"), "🪪 天气卡片")
        rendered = render_chart_bytes(weather, "card")
        assert rendered is not None
        _ = _decode_png(rendered)

        key_before = chart_cache_key(weather, "card")
        self.assertTrue(key_before.startswith("chart:v19:"))
        weather.now_temp += 2
        self.assertNotEqual(key_before, chart_cache_key(weather, "card"))

    def test_card_renders_highest_active_levels_and_overflow(self) -> None:
        weather = _make_full_weather()
        weather.timezone = "Asia/Shanghai"
        weather.alerts = [
            _warning("Blue"),
            _warning("Yellow"),
            _warning("Red"),
            # 17:00 Asia/Shanghai is exactly the reference instant; it is expired.
            _warning("Extreme", datetime(2026, 12, 2, 17)),
        ]
        with (
            patch.object(weather_card, "_draw_pill", wraps=weather_card._draw_pill) as pills,  # pyright: ignore[reportPrivateUsage]
            patch.object(weather_card, "_draw_text_top", wraps=weather_card._draw_text_top) as draw,  # pyright: ignore[reportPrivateUsage]
        ):
            _ = _decode_png(render_weather_card(weather, as_of=_WARNING_CHECK_TIME))

        labels = [text_value(cast(tuple[object, ...], call.args)[3]) for call in pills.call_args_list]
        warnings = [label for label in labels if label.endswith("预警")]
        self.assertEqual(warnings, ["红色预警", "黄色预警"])
        self.assertIn("另有 1 条预警", [call.args[3] for call in draw.call_args_list])

    def test_card_fingerprint_tracks_visible_rows_overflow_and_expiry(self) -> None:
        weather = _make_full_weather()
        blue, yellow = _warning("Blue"), _warning("Yellow")
        red = _warning("Red", _WARNING_CHECK_TIME + timedelta(seconds=1))
        weather.alerts = [blue, yellow]
        base = chart_cache_key(weather, "card", as_of=_WARNING_CHECK_TIME)
        temp_key = chart_cache_key(weather, "temp", as_of=_WARNING_CHECK_TIME)
        weather.alerts.append(red)
        three_alerts = chart_cache_key(weather, "card", as_of=_WARNING_CHECK_TIME)
        self.assertNotEqual(three_alerts, base)
        self.assertEqual(chart_cache_key(weather, "temp", as_of=_WARNING_CHECK_TIME), temp_key)
        self.assertEqual(chart_cache_key(weather, "card", as_of=red.expire_time), base)

        # Adding a lower-ranked item changes only the overflow count.
        weather.alerts.append(_warning("Blue"))
        self.assertNotEqual(chart_cache_key(weather, "card", as_of=_WARNING_CHECK_TIME), three_alerts)

    def test_parse_chart_request_and_weather_keyboard_card_entry(self) -> None:
        self.assertEqual(parse_chart_request(["潮安", "card"]), ("潮安", "card"))
        self.assertEqual(parse_chart_request(["潮安", "卡片"]), ("潮安", "卡片"))

        default_kb = get_weather_keyboard("潮安", coords="116.68,23.46", show_charts=True)
        bottom_row = default_kb.inline_keyboard[-1]
        card_btn = next((btn for btn in bottom_row if btn.callback_data == "chart|潮安|card"), None)
        self.assertIsNotNone(card_btn)
        assert card_btn is not None
        self.assertIn("天气卡片", card_btn.text)
        # When Telegram custom emoji is attached, leading Unicode emoji is stripped to avoid double icons.
        if card_btn.to_dict().get("icon_custom_emoji_id"):
            self.assertEqual(card_btn.text, "天气卡片")

        inline_kb = get_weather_keyboard("潮安", coords="116.68,23.46", show_charts=False)
        all_callbacks = [btn.callback_data for row in inline_kb.inline_keyboard for btn in row]
        self.assertNotIn("chart|潮安|card", all_callbacks)

        chart_kb = get_weather_keyboard("潮安", mode="chart", coords="116.68,23.46")
        chart_bottom_cbs = [btn.callback_data for btn in chart_kb.inline_keyboard[1]]
        self.assertEqual(chart_bottom_cbs, ["chart|潮安|card", "tq|潮安|default|0|0"])
        self.assertEqual(chart_kb.inline_keyboard[1][1].text, "📝 文字天气")
        self.assertIn("card", [cmd.command for cmd in weather_commands()])


_WARNING_CHECK_TIME = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)


def _warning(level: str, expires: datetime | None = None) -> WarningAlert:
    return WarningAlert(title=f"{level}测试预警", type="Rainstorm", level=level, text="", expire_time=expires)


class WeatherCardBotIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg: TelegramHarness = TelegramHarness()
        self.weather: WeatherData = _make_full_weather()
        self.deps: BotDependencies = BotDependencies(FakeWeather(self.weather), FakeReports())

    @override
    async def asyncSetUp(self) -> None:
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        await self.tg.close()

    async def test_card_command_renders_png_and_falls_back_to_last_location(self) -> None:
        handlers = WeatherHandlers(self.deps)

        # No args and no last_location -> usage prompt
        empty_ctx = self.tg.context()
        await handlers.card(Update(1, message=self.tg.message("/card")), empty_ctx)
        self.assertIn("/card", text_value(self.tg.payloads("sendMessage")[-1].get("text")))

        # With explicit city args and cache miss -> renders card PNG via send_photo
        ctx = self.tg.context()
        ctx.args = ["潮安"]
        send_photo_spy = AsyncMock(return_value=self.tg.message())
        remember_spy = AsyncMock()
        with (
            patch("core.handlers.weather.get_cached_chart_file_id", new=AsyncMock(return_value=None)),
            patch("core.handlers.weather.send_photo", new=send_photo_spy),
            patch("core.handlers.weather.remember_chart_file_id", new=remember_spy),
        ):
            await handlers.card(Update(2, message=self.tg.message("/card 潮安")), ctx)

        send_photo_spy.assert_awaited_once()
        _, kwargs = await_arguments(send_photo_spy)
        self.assertEqual(kwargs.get("caption"), "🪪 天气卡片")
        remember_spy.assert_awaited_once()

        # Without args when last_location is present -> reuses coords and cached file_id
        ctx.args = []
        assert ctx.chat_data is not None
        ctx.chat_data["last_location"] = {"name": "潮安, 广东省", "coords": "116.68,23.46"}
        with patch("core.handlers.weather.get_cached_chart_file_id", new=AsyncMock(return_value="cached-card-id")):
            await handlers.card(Update(3, message=self.tg.message("/card")), ctx)

        photos = self.tg.payloads("sendPhoto")
        self.assertEqual(len(photos), 1)
        self.assertEqual(photos[0].get("photo"), "cached-card-id")
        self.assertEqual(photos[0].get("caption"), "🪪 天气卡片")

    async def test_card_command_does_not_reuse_file_id_when_red_arrives_or_expires(self) -> None:
        self.weather.alerts = [_warning("Blue"), _warning("Yellow")]
        without_red_key = chart_cache_key(self.weather, "card", as_of=_WARNING_CHECK_TIME)
        red = _warning("Red", _WARNING_CHECK_TIME + timedelta(seconds=1))
        self.weather.alerts.append(red)
        with_red_key = chart_cache_key(self.weather, "card", as_of=_WARNING_CHECK_TIME)
        photo_msg = self.tg.message()
        object.__setattr__(photo_msg, "photo", (PhotoSize("red-card", "red-uniq", 100, 100),))
        cached = {without_red_key: "pre-red-card"}
        active_clock = _WARNING_CHECK_TIME

        async def read(key: str) -> str | None:
            return cached.get(key)

        async def save(key: str, file_id: str, *, ttl: int) -> None:
            self.assertGreater(ttl, 0)
            cached[key] = file_id

        async def send_while_expiring(*_args: object, **_kwargs: object) -> object:
            nonlocal active_clock
            active_clock += timedelta(seconds=1)
            return photo_msg

        class FixedClock(datetime):
            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> Self:
                return cls.fromtimestamp(active_clock.timestamp(), tz)

        handlers = WeatherHandlers(self.deps)
        ctx = self.tg.context()
        ctx.args = ["潮安"]
        with (
            patch("core.handlers.weather.datetime", FixedClock),
            patch("services.chart_cache.cache.get", new=AsyncMock(side_effect=read)),
            patch("services.chart_cache.cache.set", new=AsyncMock(side_effect=save)),
            patch("core.handlers.weather.send_photo", new=AsyncMock(side_effect=send_while_expiring)) as send,
        ):
            await handlers.card(Update(11, message=self.tg.message("/card 潮安")), ctx)
            send.assert_awaited_once()
            self.assertEqual(cached[with_red_key], "red-card")
            self.assertFalse(self.tg.payloads("sendPhoto"))

            await handlers.card(Update(12, message=self.tg.message("/card 潮安")), ctx)
            send.assert_awaited_once()
            self.assertEqual(self.tg.payloads("sendPhoto")[-1].get("photo"), "pre-red-card")

    async def test_card_callback_sends_photo_and_edits_existing_photo_in_place(self) -> None:
        callbacks = CallbackHandlers(self.deps)
        with patch("core.handlers.callbacks.get_cached_chart_file_id", new=AsyncMock(return_value="card-file-1")):
            # From text message -> sends a new photo message
            await callbacks.handle_callback(
                self.tg.callback_update("chart|116.68,23.46|card"),
                self.tg.context(),
            )
            self.assertIn("天气卡片", text_value(self.tg.payloads("answerCallbackQuery")[-1].get("text")))
            self.assertEqual(len(self.tg.payloads("sendPhoto")), 1)

            # From an existing photo message -> edits media in place without sending a duplicate photo
            photo_msg = self.tg.message()
            object.__setattr__(photo_msg, "photo", (PhotoSize("old-file", "old-uniq", 100, 100),))
            await callbacks.handle_callback(
                self.tg.callback_update("chart|116.68,23.46|card", message=photo_msg),
                self.tg.context(),
            )
            self.assertEqual(len(self.tg.payloads("sendPhoto")), 1)
            self.assertEqual(len(self.tg.payloads("editMessageMedia")), 1)
