"""Regression suite for turbo acceleration, premium rendering, and UX upgrades."""
from __future__ import annotations

import asyncio
import io
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from typing import cast, final, override
from unittest.mock import AsyncMock, PropertyMock, patch

import httpx
from PIL import Image
from telegram import Update

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

from adapters.qweather import QWeatherAdapter, WeatherProfile
from core.bot import weather_commands
from core.handlers.callbacks import CallbackHandlers
from core.handlers.common import (
    BotDependencies,
    parse_natural_query,
    recent_locations,
    remember_location,
    strip_bot_mention,
)
from core.handlers.guest import GuestHandlers
from core.handlers.inline import InlineHandlers
from core.handlers.report import ReportHandlers
from core.handlers.weather import WeatherHandlers
from core.scheduler import check_rain_alerts, derived_events
from domain.models import (
    AirQuality,
    DailyForecast,
    HistoricalDaySummary,
    HourlyForecast,
    TideExtreme,
    TideForecast,
    TideStation,
    TropicalStorm,
    TyphoonPoint,
    TyphoonWindRadius,
    WarningAlert,
    WeatherData,
)
from domain.payloads import as_object, as_objects, decode_json, text_value
from domain.subscriptions import add_subscription, new_subscription
from services.chart_cache import (
    chart_cache_key,
    chart_render_stats,
    clear_png_memory_cache,
    compare_card_cache_key,
    render_chart_bytes_async,
    render_compare_card_async,
    render_tide_chart_async,
    render_typhoon_chart_async,
)
from services.external_api import ExternalWeatherApi
from services.fusion import WeatherFusionService
from services.llm import LLMProvider, LLMService
from services.telegram_rich import rich
from services.visualizer import Visualizer
from services.weather_card import render_compare_card, render_weather_card
from services.weather_insights import find_best_outing_window
from tests.support import FakeGeo, FakeReports, FakeWeather, TelegramHarness, override_settings
from utils.cache import CacheManager
from utils.formatter import format_compare_response
from utils.rich_formatter import build_compare_blocks, build_quick_tips, build_realtime_blocks


def _make_city_weather(
    name: str,
    coords: str,
    now_temp: float,
    temp_min: float,
    temp_max: float,
    *,
    now_text: str = "晴",
    now_icon: str = "100",
    humidity: int = 60,
    uv_index: str = "7",
    aqi: int = 38,
    alerts: list[WarningAlert] | None = None,
) -> WeatherData:
    tz = timezone(timedelta(hours=8))
    stamp = datetime(2026, 7, 15, 14, 0, tzinfo=tz)
    return WeatherData(
        source="fusion",
        timezone="Asia/Shanghai",
        update_time=stamp,
        location_name=name,
        coords=coords,
        now_temp=now_temp,
        now_feels_like=now_temp + 1.0,
        now_text=now_text,
        now_icon=now_icon,
        now_wind_dir="东南风",
        now_wind_scale="3",
        now_wind_speed=14.0,
        now_humidity=humidity,
        summary="天气实况稳定。",
        hourly=[
            HourlyForecast(
                time=stamp + timedelta(hours=i),
                temp=now_temp + i * 0.2,
                text=now_text,
                icon=now_icon,
                pop=65.0 if now_icon.startswith("3") else 10.0,
                precip=1.2 if now_icon.startswith("3") else 0.0,
                precip_kind="amount",
            )
            for i in range(6)
        ],
        daily=[
            DailyForecast(
                date=stamp.replace(hour=0, tzinfo=None),
                temp_min=temp_min,
                temp_max=temp_max,
                text_day=now_text,
                icon_day=now_icon,
                text_night="多云",
                icon_night="151",
                precip=2.0 if now_icon.startswith("3") else 0.0,
                precip_kind="amount",
                humidity=humidity,
                uv_index=uv_index,
                sunrise="05:45",
                sunset="19:15",
            )
        ],
        air_quality=AirQuality(aqi=aqi, aqi_display=str(aqi), category="优" if aqi <= 50 else "良"),
        alerts=alerts or [],
        yesterday=HistoricalDaySummary(
            date=stamp.replace(hour=0, tzinfo=None) - timedelta(days=1),
            temp_max=temp_max + 2,
            temp_min=temp_min,
        ),
    )


@final
class _MultiCityFakeWeather:
    def __init__(self, mapping: dict[str, WeatherData]) -> None:
        first = next(iter(mapping.values()))
        self.qweather = FakeGeo(first)
        self.mapping = mapping
        self.locations: list[str] = []

    async def get_fused_weather(
        self,
        location: str,
        *,
        profile: WeatherProfile = "full",
        refresh_qweather: bool = False,
    ) -> WeatherData | None:
        _ = profile, refresh_qweather
        self.locations.append(location)
        for key, value in self.mapping.items():
            if key in location or location == value.coords:
                return value
        return None

    async def aclose(self) -> None:
        pass


@final
class _StubLLMProvider(LLMProvider):
    def __init__(self) -> None:
        self.model = "stub-model"

    @override
    async def generate_report(self, system_prompt: str, user_prompt: str) -> str:
        _ = system_prompt, user_prompt
        return "stub"


@final
class NaturalQueryAndRecentCitiesTests(unittest.TestCase):
    def test_natural_query_conversational_intents(self) -> None:
        wed = date(2026, 7, 15)  # Wednesday

        rain_q = parse_natural_query("北京会下雨吗？", wed)
        self.assertIsNotNone(rain_q)
        assert rain_q is not None
        self.assertEqual((rain_q.kind, rain_q.location, rain_q.view_type), ("weather", "北京", "rain"))

        tomorrow_rain = parse_natural_query("北京明天会下雨吗", wed)
        assert tomorrow_rain is not None
        self.assertEqual(
            (tomorrow_rain.kind, tomorrow_rain.location, tomorrow_rain.view_type, tomorrow_rain.start_day, tomorrow_rain.limit),
            ("weather", "北京", "daily", 1, 1),
        )

        weekend_q = parse_natural_query("上海周末天气怎么样", wed)
        assert weekend_q is not None
        self.assertEqual(
            (weekend_q.kind, weekend_q.location, weekend_q.view_type, weekend_q.start_day, weekend_q.limit),
            ("weather", "上海", "daily", 3, 2),
        )

        wear_q = parse_natural_query("查一下杭州今天穿什么", wed)
        assert wear_q is not None
        self.assertEqual((wear_q.kind, wear_q.location, wear_q.view_type), ("weather", "杭州", "indices"))

        card_q = parse_natural_query("广州天气卡片", wed)
        assert card_q is not None
        self.assertEqual((card_q.kind, card_q.location), ("card", "广州"))

        chart_q = parse_natural_query("深圳降水图", wed)
        assert chart_q is not None
        self.assertEqual((chart_q.kind, chart_q.location, chart_q.chart_type), ("chart", "深圳", "rain"))

        report_q = parse_natural_query("成都AI日报", wed)
        assert report_q is not None
        self.assertEqual((report_q.kind, report_q.location), ("report", "成都"))

        compare_q = parse_natural_query("北京 vs 上海 深圳", wed)
        assert compare_q is not None
        self.assertEqual(compare_q.kind, "compare")
        self.assertEqual(compare_q.locations, ("北京", "上海", "深圳"))

        compare_cn = parse_natural_query("对比 广州 和 珠海", wed)
        assert compare_cn is not None
        self.assertEqual(compare_cn.kind, "compare")
        self.assertEqual(compare_cn.locations, ("广州", "珠海"))

        tide_q = parse_natural_query("青岛涨潮", wed)
        assert tide_q is not None
        self.assertEqual((tide_q.kind, tide_q.location), ("tide", "青岛"))

        typhoon_q = parse_natural_query("珠海有台风吗？", wed)
        assert typhoon_q is not None
        self.assertEqual((typhoon_q.kind, typhoon_q.location), ("typhoon", "珠海"))

        # Plain city names remain untouched (return None so standard path handles them).
        self.assertIsNone(parse_natural_query("北京", wed))
        self.assertIsNone(parse_natural_query("朝阳", wed))

        cities_q = parse_natural_query("我的城市", wed)
        assert cities_q is not None
        self.assertEqual(cities_q.kind, "cities")

    def test_best_outing_window_identifies_dry_clearing_and_cool_windows(self) -> None:
        tz = timezone(timedelta(hours=8))
        base = datetime(2026, 7, 15, 13, 0, tzinfo=tz)

        # Rain starts after 3 dry hours -> dry window before rain.
        w_before = _make_city_weather("珠海", "113.57,22.27", 29.0, 24.0, 32.0)
        w_before.hourly = [
            HourlyForecast(
                time=base + timedelta(hours=i),
                temp=28.0 + i * 0.3,
                text="多云" if i < 3 else "阵雨",
                icon="101" if i < 3 else "300",
                pop=15.0 if i < 3 else 75.0,
                precip=0.0 if i < 3 else 1.8,
                precip_kind="amount",
            )
            for i in range(8)
        ]
        win1 = find_best_outing_window(w_before)
        assert win1 is not None
        self.assertEqual(win1.kind, "dry_window")
        self.assertIn("16:00", win1.summary)

        # Rain clears after 2 hours -> rain_clearing window.
        w_clear = _make_city_weather("珠海", "113.57,22.27", 27.0, 24.0, 30.0)
        w_clear.hourly = [
            HourlyForecast(
                time=base + timedelta(hours=i),
                temp=27.0,
                text="小雨" if i < 2 else "多云",
                icon="305" if i < 2 else "101",
                pop=80.0 if i < 2 else 10.0,
                precip=1.5 if i < 2 else 0.0,
                precip_kind="amount",
            )
            for i in range(8)
        ]
        win2 = find_best_outing_window(w_clear)
        assert win2 is not None
        self.assertEqual(win2.kind, "rain_clearing")
        self.assertIn("15:00", win2.summary)

        # Hot dry afternoon -> cool_window in the evening.
        w_hot = _make_city_weather("吐鲁番", "89.19,42.95", 37.0, 26.0, 39.0)
        w_hot.hourly = [
            HourlyForecast(
                time=base + timedelta(hours=i),
                temp=38.0 - i * 1.2,
                text="晴",
                icon="100",
                pop=0.0,
                precip=0.0,
                precip_kind="amount",
            )
            for i in range(8)
        ]
        win3 = find_best_outing_window(w_hot)
        assert win3 is not None
        self.assertEqual(win3.kind, "cool_window")

    def test_card_with_hourly_renders_sparkline_and_tracks_fingerprint(self) -> None:
        w = _make_city_weather("珠海", "113.57,22.27", 30.0, 24.0, 33.0)
        img_with = Image.open(io.BytesIO(render_weather_card(w)))
        key_with = chart_cache_key(w, "card")
        w.hourly[2].temp += 3.0
        self.assertNotEqual(key_with, chart_cache_key(w, "card"))

        w_no_hourly = w.model_copy(update={"hourly": []})
        img_without = Image.open(io.BytesIO(render_weather_card(w_no_hourly)))
        self.assertEqual(img_with.width, 1000)
        self.assertGreater(img_with.height, img_without.height)

    def test_recent_locations_mru_dedup_and_cap(self) -> None:
        chat_data: dict[str, object] = {}
        user_data: dict[str, object] = {}
        for idx in range(7):
            remember_location(chat_data, user_data, f"城市{idx}", f"{100 + idx}.0,30.0")
        remember_location(chat_data, user_data, "城市4", "104.0,30.0")

        recents = recent_locations(chat_data, user_data)
        self.assertEqual(len(recents), 5)
        self.assertEqual(recents[0]["name"], "城市4")
        self.assertEqual(recents[1]["name"], "城市6")

    def test_quick_tips_and_compare_renderers(self) -> None:
        rainy = _make_city_weather("珠海", "113.57,22.27", 31.0, 24.0, 35.0, now_text="雷阵雨", now_icon="302", uv_index="9")
        sunny = _make_city_weather("北京", "116.40,39.90", 24.0, 16.0, 28.0, now_text="晴", now_icon="100", uv_index="3")
        tips = build_quick_tips(rainy)
        self.assertIn("建议带伞", tips)
        self.assertIn("紫外线强注意防晒", tips)
        self.assertIn("注意防暑降温", tips)

        blocks = build_compare_blocks([rainy, sunny])
        self.assertTrue(any(b.get("type") == "table" for b in blocks))
        md_text = format_compare_response([rainy, sunny])
        self.assertIn("珠海", md_text)
        self.assertIn("北京", md_text)

        png_bytes = render_compare_card([rainy, sunny])
        assert png_bytes is not None
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        img = Image.open(io.BytesIO(png_bytes))
        self.assertEqual(img.width, 1120)
        self.assertGreater(img.height, 450)
        # Ensure micro-gauge card also stays dark & valid.
        card_img = Image.open(io.BytesIO(render_weather_card(rainy)))
        self.assertEqual(card_img.width, 1000)
        corner_px = cast(tuple[int, int, int], card_img.getpixel((10, 10)))
        self.assertLess(max(corner_px), 75)


@final
class TurboAccelerationTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg = TelegramHarness()

    @override
    async def asyncSetUp(self) -> None:
        rich.reset()
        clear_png_memory_cache()
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        rich.reset()
        clear_png_memory_cache()
        await self.tg.close()

    async def test_cache_manager_o1_lru_eviction_and_hit_rate_stats(self) -> None:
        mgr = CacheManager()
        mgr._memory_cache_max_items = 3  # pyright: ignore[reportPrivateUsage]
        mgr._redis_unavailable_until = float("inf")  # pyright: ignore[reportPrivateUsage]
        await mgr.set("k1", {"v": 1}, ttl=60)
        await mgr.set("k2", {"v": 2}, ttl=60)
        await mgr.set("k3", {"v": 3}, ttl=60)
        # Touch k1 so k2 becomes least-recently-used.
        self.assertEqual(await mgr.get("k1"), {"v": 1})
        await mgr.set("k4", {"v": 4}, ttl=60)
        self.assertIsNone(await mgr.get("k2"))
        self.assertEqual(await mgr.get("k1"), {"v": 1})
        stats = mgr.stats()
        self.assertGreater(cast(float, stats["hit_rate_pct"]), 0.0)
        await mgr.close()

    async def test_geo_candidates_warms_single_geo_cache_eliminating_duplicate_http(self) -> None:
        calls = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if request.url.path.endswith("/geo/v2/city/lookup"):
                return httpx.Response(
                    200,
                    json={
                        "code": "200",
                        "location": [
                            {"id": "101010100", "name": "北京", "adm1": "北京市", "lon": "116.40", "lat": "39.90", "tz": "Asia/Shanghai"}
                        ],
                    },
                )
            return httpx.Response(200, json={"code": "204"})

        adapter = QWeatherAdapter()
        await adapter.client.aclose()
        adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        mgr = CacheManager()
        mgr._redis_unavailable_until = float("inf")  # pyright: ignore[reportPrivateUsage]
        try:
            with patch("utils.cache.cache", mgr):
                candidates = await adapter.get_geo_candidates("北京")
                single = await adapter.get_geo_location("北京")
            self.assertEqual(len(candidates), 1)
            self.assertIsNotNone(single)
            self.assertEqual(calls, 1)
            self.assertEqual(adapter.metrics()["requests"], 1)
        finally:
            await adapter.aclose()
            await mgr.close()

    async def test_png_memory_cache_and_single_flight_deduplication(self) -> None:
        weather = _make_city_weather("珠海", "113.57,22.27", 30.0, 24.0, 33.0)
        render_calls = 0

        def fake_render(data: WeatherData, chart_type: str, *, as_of: datetime | None = None) -> bytes:
            nonlocal render_calls
            _ = data, chart_type, as_of
            render_calls += 1
            return b"\x89PNG\r\n\x1a\nfake-card"

        with patch("services.chart_cache.render_chart_bytes", side_effect=fake_render):
            results = await asyncio.gather(
                render_chart_bytes_async(weather, "card", as_of=datetime(2026, 7, 15, tzinfo=timezone.utc)),
                render_chart_bytes_async(weather, "card", as_of=datetime(2026, 7, 15, tzinfo=timezone.utc)),
            )
            cached_again = await render_chart_bytes_async(
                weather, "card", as_of=datetime(2026, 7, 15, tzinfo=timezone.utc)
            )
        self.assertEqual(render_calls, 1)
        self.assertEqual(results[0], b"\x89PNG\r\n\x1a\nfake-card")
        self.assertEqual(cached_again, b"\x89PNG\r\n\x1a\nfake-card")
        stats = chart_render_stats()
        self.assertGreaterEqual(cast(int, stats["png_hits"]), 1)

    async def test_cached_ai_report_skips_draft_and_placeholder_flash(self) -> None:
        weather = _make_city_weather("珠海", "113.57,22.27", 30.0, 24.0, 33.0)
        svc = LLMService(provider=_StubLLMProvider())

        deps = BotDependencies(FakeWeather(weather), svc)
        reports = ReportHandlers(deps)
        ctx = self.tg.context()
        update = Update(1, message=self.tg.message("/report 珠海", chat_id=42, user_id=42))

        with patch.object(LLMService, "peek_cached_report", new=AsyncMock(return_value="🕐 数据时间：07月15日 14:00\n\n☀️ <b>现在</b>\n30°C 晴。")):
            await reports.send_report_for_weather(update, ctx, weather)

        # Must deliver final rich message immediately with zero draft or placeholder edits.
        self.assertFalse(self.tg.payloads("sendRichMessageDraft"))
        self.assertFalse(self.tg.payloads("editMessageText"))
        self.assertEqual(len(self.tg.payloads("sendRichMessage")), 1)

    async def test_compare_command_and_compare_card_callback_end_to_end(self) -> None:
        bj = _make_city_weather("北京市", "116.40,39.90", 26.0, 18.0, 29.0)
        sh = _make_city_weather("上海市", "121.47,31.23", 29.0, 23.0, 31.0)
        router = _MultiCityFakeWeather({"北京": bj, "上海": sh})
        deps = BotDependencies(router, FakeReports())
        weather_handlers = WeatherHandlers(deps)
        callbacks = CallbackHandlers(deps, weather_handlers=weather_handlers)
        ctx = self.tg.context()
        ctx.args = ["北京", "上海"]

        self.assertIn("compare", [cmd.command for cmd in weather_commands()])
        await weather_handlers.compare(Update(10, message=self.tg.message("/compare 北京 上海")), ctx)
        rich_calls = self.tg.payloads("sendRichMessage")
        self.assertEqual(len(rich_calls), 1)
        # Extract the compare card callback button and click it.
        token = weather_handlers.register_compare_locations([bj.coords, sh.coords])
        await callbacks.handle_callback(self.tg.callback_update(f"cmpcard|{token}"), ctx)
        self.assertEqual(len(self.tg.payloads("sendPhoto")), 1)
        self.assertEqual(text_value(self.tg.payloads("sendPhoto")[-1].get("caption")), "🪪 多城天气对比卡片")

    async def test_diag_includes_turbo_metrics(self) -> None:
        weather = _make_city_weather("珠海", "113.57,22.27", 30.0, 24.0, 33.0)
        handlers = WeatherHandlers(BotDependencies(FakeWeather(weather), FakeReports()))
        with override_settings(super_admin_id=999):
            await handlers.diag(
                Update(20, message=self.tg.message("/diag", chat_id=999, user_id=999)),
                self.tg.context(999, user_id=999),
            )
        body = text_value(self.tg.payloads("sendMessage")[-1].get("text"))
        self.assertIn("渲染引擎", body)
        self.assertIn("命中率", body)

    async def test_fusion_hot_cache_superset_reuse_and_refresh_invalidation(self) -> None:
        service = WeatherFusionService()
        full_weather = _make_city_weather("北京", "116.40,39.90", 26.0, 18.0, 29.0)
        qw_calls: list[str] = []

        async def fake_geo(_loc: str) -> dict[str, str]:
            return {"id": "101010100", "name": "北京", "adm1": "北京市", "lon": "116.40", "lat": "39.90", "tz": "Asia/Shanghai"}

        async def fake_qw(_loc: str, *, profile: str = "full", **_kwargs: object) -> WeatherData:
            qw_calls.append(profile)
            return full_weather.model_copy(deep=True)

        try:
            with (
                override_settings(enable_caiyun_api=False),
                patch.object(service.qweather, "get_geo_location", side_effect=fake_geo),
                patch.object(service.qweather, "get_weather", side_effect=fake_qw),
            ):
                _ = await service.get_fused_weather("北京", profile="full")
                # Narrower profiles reuse the fresh full snapshot without touching QWeather again.
                _ = await service.get_fused_weather("北京", profile="hourly")
                _ = await service.get_fused_weather("北京", profile="daily")
                _ = await service.get_fused_weather("北京", profile="card")
                _ = await service.get_fused_weather("北京", profile="alert")
                self.assertEqual(qw_calls, ["full"])
                self.assertEqual(service.metrics()["superset_hits"], 4)

                # Explicit refresh invalidates the cached snapshot and fetches upstream again.
                _ = await service.get_fused_weather("北京", profile="full", refresh_qweather=True)
                self.assertEqual(qw_calls, ["full", "full"])
        finally:
            await service.aclose()

    async def test_rain_alert_embeds_chart_in_single_rich_message(self) -> None:
        record = new_subscription("rain", "珠海", timezone_name="Asia/Shanghai")
        add_subscription(self.tg.app.chat_data[42], record)
        weather = _make_city_weather("珠海", "113.57,22.27", 28.0, 24.0, 31.0, now_text="大雨", now_icon="307")
        weather.now_precip = 10.0
        weather.now_precip_kind = "amount"
        with (
            override_settings(enable_rich_messages=True, enable_weather_plots=True, rain_alert_quiet_hours=""),
            patch("core.scheduler.get_cached_chart_file_id", new=AsyncMock(return_value=None)),
            patch("core.scheduler.render_chart_bytes_async", new=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfake")),
            patch("core.scheduler.remember_chart_file_id", new=AsyncMock()),
        ):
            await check_rain_alerts(self.tg.context(), weather_service=FakeWeather(weather))
        self.assertFalse(self.tg.payloads("sendPhoto"))
        rich_sent = self.tg.payloads("sendRichMessage")
        self.assertEqual(len(rich_sent), 1)
        self.assertIn("attach://rain_chart", str(rich_sent[0]))

    async def test_cities_command_inline_compare_and_guest_compare(self) -> None:
        bj = _make_city_weather("北京市", "116.40,39.90", 26.0, 18.0, 29.0)
        sh = _make_city_weather("上海市", "121.47,31.23", 29.0, 23.0, 31.0)
        router = _MultiCityFakeWeather({"北京": bj, "上海": sh})
        deps = BotDependencies(router, FakeReports())
        weather_handlers = WeatherHandlers(deps)
        callbacks = CallbackHandlers(deps, weather_handlers=weather_handlers)
        ctx = self.tg.context()
        remember_location(ctx.chat_data, ctx.user_data, "北京市", bj.coords)
        remember_location(ctx.chat_data, ctx.user_data, "上海市", sh.coords)

        self.assertIn("cities", [cmd.command for cmd in weather_commands()])
        await weather_handlers.cities(Update(30, message=self.tg.message("/cities")), ctx)
        self.assertEqual(len(self.tg.payloads("sendRichMessage")), 1)
        await callbacks.handle_callback(self.tg.callback_update("clearcities"), ctx)
        self.assertEqual(recent_locations(ctx.chat_data, ctx.user_data), [{"name": "上海市", "coords": sh.coords}])

        # Inline multi-city compare
        await InlineHandlers(deps).handle_inline_query(self.tg.inline_update("北京 vs 上海"), self.tg.context(None))
        inline_results = as_objects(self.tg.payloads("answerInlineQuery")[-1]["results"])
        self.assertEqual(len(inline_results), 1)
        self.assertIn("多城对比", text_value(inline_results[0]["title"]))

        # Guest Mode multi-city compare
        guest_msg = self.tg.message("@DomoWeatherBot 北京 vs 上海", guest="guest-cmp-1")
        await GuestHandlers(deps).handle_guest_message(Update(31, guest_message=guest_msg), self.tg.context())
        guest_payload = self.tg.payloads("answerGuestQuery")[-1]
        self.assertEqual(guest_payload["guest_query_id"], "guest-cmp-1")
        self.assertIn("rich_message", as_object(as_object(guest_payload["result"])["input_message_content"]))

    async def test_external_http_api_compare_json_png_and_insights(self) -> None:
        bj = _make_city_weather("北京市", "116.40,39.90", 26.0, 18.0, 29.0)
        sh = _make_city_weather("上海市", "121.47,31.23", 31.0, 23.0, 33.0, now_text="小雨", now_icon="305")
        router = _MultiCityFakeWeather({"北京": bj, "上海": sh})
        api = ExternalWeatherApi(router, FakeReports())

        status, single_payload = await api.weather_payload("北京", set())
        self.assertEqual(status, 200)
        self.assertIn("insights", single_payload)

        with override_settings(weather_api_enabled=True, weather_api_host="127.0.0.1", weather_api_port=0, weather_api_token="secret"):
            await api.start()
            port = api.listening_port
            assert port is not None
            try:
                async def get(path: str) -> tuple[int, bytes]:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.write(f"GET {path} HTTP/1.1\r\nAuthorization: Bearer secret\r\n\r\n".encode("ascii"))
                    await writer.drain()
                    raw = await reader.read()
                    writer.close()
                    await writer.wait_closed()
                    head, body = raw.split(b"\r\n\r\n", 1)
                    return int(head.split()[1]), body

                c_status, c_body = await get("/v1/weather/compare?cities=%E5%8C%97%E4%BA%AC,%E4%B8%8A%E6%B5%B7")
                self.assertEqual(c_status, 200)
                parsed = as_object(decode_json(c_body))
                self.assertEqual(parsed["count"], 2)
                self.assertEqual(parsed["temp_spread_c"], 5.0)

                p_status, p_body = await get("/v1/weather/compare.png?cities=%E5%8C%97%E4%BA%AC,%E4%B8%8A%E6%B5%B7")
                self.assertEqual(p_status, 200)
                self.assertTrue(p_body.startswith(b"\x89PNG\r\n\x1a\n"))
            finally:
                await api.stop()


def _make_sample_storm(lat: float = 21.8, lon: float = 114.2) -> TropicalStorm:
    base = datetime(2026, 8, 12, 8, 0, tzinfo=timezone(timedelta(hours=8)))
    return TropicalStorm(
        id="NP_2608",
        name="木兰",
        now=TyphoonPoint(
            time=base,
            lat=lat,
            lon=lon,
            type="TY",
            wind_speed=38.0,
            pressure=965.0,
            radius30=TyphoonWindRadius(ne=300, se=280, sw=260, nw=320),
            radius50=TyphoonWindRadius(ne=120, se=110, sw=100, nw=120),
        ),
        track=[
            TyphoonPoint(time=base - timedelta(hours=12), lat=lat - 1.5, lon=lon + 2.2, type="STS"),
            TyphoonPoint(time=base - timedelta(hours=6), lat=lat - 0.7, lon=lon + 1.1, type="TY"),
            TyphoonPoint(time=base, lat=lat, lon=lon, type="TY"),
        ],
        forecast=[
            TyphoonPoint(time=base + timedelta(hours=12), lat=lat + 0.8, lon=lon - 1.0, type="TY"),
            TyphoonPoint(time=base + timedelta(hours=24), lat=lat + 1.5, lon=lon - 2.1, type="STS"),
        ],
    )


@final
class _StormFakeGeo:
    def __init__(self, weather: WeatherData | None, storms: list[TropicalStorm], delay: float = 0.0) -> None:
        self._inner = FakeGeo(weather)
        self._storms = storms
        self._delay = delay

    async def get_geo_location(self, location: str):
        return await self._inner.get_geo_location(location)

    async def get_geo_candidates(self, location: str, limit: int = 4):
        return await self._inner.get_geo_candidates(location, limit)

    async def get_active_storms(self, basin: str = "NP") -> list[TropicalStorm]:
        _ = basin
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        return list(self._storms)

    async def get_tide_stations(self, lon: float, lat: float, limit: int = 5):
        return await self._inner.get_tide_stations(lon, lat, limit)

    async def get_tide(self, station: TideStation, target_date: date | None = None):
        return await self._inner.get_tide(station, target_date)


@final
class _StormFakeWeather:
    def __init__(self, weather: WeatherData, storms: list[TropicalStorm], delay: float = 0.0) -> None:
        self.weather = weather
        self.qweather = _StormFakeGeo(weather, storms, delay=delay)
        self._delay = delay
        self.fetch_calls = 0

    async def get_fused_weather(
        self,
        location: str,
        *,
        profile: WeatherProfile = "full",
        refresh_qweather: bool = False,
    ) -> WeatherData | None:
        _ = location, profile, refresh_qweather
        self.fetch_calls += 1
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        return self.weather

    async def aclose(self) -> None:
        pass


@final
class Wave3EnhancementTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg = TelegramHarness()

    @override
    async def asyncSetUp(self) -> None:
        rich.reset()
        clear_png_memory_cache()
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        rich.reset()
        clear_png_memory_cache()
        await self.tg.close()

    def test_time_first_and_extended_natural_queries(self) -> None:
        ref = date(2026, 8, 12)  # Wednesday

        q1 = parse_natural_query("明天北京会下雨吗", reference_date=ref)
        self.assertIsNotNone(q1)
        assert q1 is not None
        self.assertEqual((q1.kind, q1.location, q1.view_type, q1.start_day, q1.limit), ("weather", "北京", "daily", 1, 1))

        q2 = parse_natural_query("今天深圳要带伞吗", reference_date=ref)
        self.assertIsNotNone(q2)
        assert q2 is not None
        self.assertEqual((q2.kind, q2.location, q2.view_type), ("weather", "深圳", "rain"))

        q3 = parse_natural_query("明天深圳穿什么", reference_date=ref)
        self.assertIsNotNone(q3)
        assert q3 is not None
        self.assertEqual((q3.kind, q3.location, q3.view_type), ("weather", "深圳", "indices"))

        q4 = parse_natural_query("周末杭州天气怎么样", reference_date=ref)
        self.assertIsNotNone(q4)
        assert q4 is not None
        self.assertEqual((q4.kind, q4.location, q4.view_type, q4.start_day, q4.limit), ("weather", "杭州", "daily", 3, 2))

        q5 = parse_natural_query("未来一周广州天气", reference_date=ref)
        self.assertIsNotNone(q5)
        assert q5 is not None
        self.assertEqual((q5.kind, q5.location, q5.view_type, q5.start_day, q5.limit), ("weather", "广州", "daily", 0, 7))

        q6 = parse_natural_query("去北京要带伞吗", reference_date=ref)
        self.assertIsNotNone(q6)
        assert q6 is not None
        self.assertEqual((q6.kind, q6.location, q6.view_type), ("weather", "北京", "rain"))

        q7 = parse_natural_query("北京空气好不好", reference_date=ref)
        self.assertIsNotNone(q7)
        assert q7 is not None
        self.assertEqual((q7.kind, q7.location, q7.view_type), ("weather", "北京", "default"))

        q8 = parse_natural_query("对比常用城市", reference_date=ref)
        self.assertIsNotNone(q8)
        assert q8 is not None
        self.assertEqual((q8.kind, q8.locations), ("compare", ()))

        # Real city names must not be mis-parsed as time-prefixed natural queries.
        for city in ("明光", "周口", "天水", "大庆", "北京"):
            self.assertIsNone(parse_natural_query(city, reference_date=ref))

    async def test_compare_tide_typhoon_png_cache_and_single_flight(self) -> None:
        bj = _make_city_weather("北京", "116.40,39.90", 29.0, 21.0, 32.0)
        sh = _make_city_weather("上海", "121.47,31.23", 25.0, 20.0, 28.0)

        cmp_calls = 0

        def fake_cmp(items: object) -> bytes | None:
            nonlocal cmp_calls
            cmp_calls += 1
            return render_compare_card(cast(list[WeatherData], items))

        with patch("services.chart_cache.render_compare_card", side_effect=fake_cmp):
            a, b = await asyncio.gather(
                render_compare_card_async([bj, sh]),
                render_compare_card_async([bj, sh]),
            )
            c = await render_compare_card_async([bj, sh])
        self.assertEqual(cmp_calls, 1)
        self.assertIsNotNone(a)
        self.assertEqual(a, b)
        self.assertEqual(a, c)

        day = datetime(2026, 8, 12, 0, tzinfo=timezone(timedelta(hours=8)))
        station = TideStation(id="T_CACHE", name="青岛港", lon=120.3, lat=36.0)
        forecast = TideForecast(
            station=station,
            date=day,
            extremes=[TideExtreme(time=day.replace(hour=4, minute=15), height=3.5, is_high=True)],
            hourly=[(day + timedelta(hours=h), 2.0 + (h % 6) * 0.25) for h in range(24)],
        )
        tide_calls = 0
        orig_tide = Visualizer.draw_tide_chart

        def fake_tide(fc: TideForecast) -> bytes | None:
            nonlocal tide_calls
            tide_calls += 1
            return orig_tide(fc)

        with patch("services.visualizer.Visualizer.draw_tide_chart", side_effect=fake_tide):
            t1, t2 = await asyncio.gather(
                render_tide_chart_async(forecast),
                render_tide_chart_async(forecast),
            )
        self.assertEqual(tide_calls, 1)
        self.assertIsNotNone(t1)
        self.assertEqual(t1, t2)

        storm = _make_sample_storm()
        ty_calls = 0
        orig_ty = Visualizer.draw_typhoon_track_chart

        def fake_ty(st: TropicalStorm, ulon: float | None = None, ulat: float | None = None) -> bytes | None:
            nonlocal ty_calls
            ty_calls += 1
            return orig_ty(st, ulon, ulat)

        with patch("services.visualizer.Visualizer.draw_typhoon_track_chart", side_effect=fake_ty):
            s1, s2 = await asyncio.gather(
                render_typhoon_chart_async(storm, 113.57, 22.27),
                render_typhoon_chart_async(storm, 113.57, 22.27),
            )
        self.assertEqual(ty_calls, 1)
        self.assertIsNotNone(s1)
        self.assertEqual(s1, s2)

    async def test_typhoon_parallel_fetch_and_rich_single_message_track_chart(self) -> None:
        zh = _make_city_weather("珠海, 广东省", "113.57,22.27", 28.0, 24.0, 31.0)
        threat_storm = _make_sample_storm(lat=21.9, lon=114.0)
        weather_svc = _StormFakeWeather(zh, [threat_storm], delay=0.05)
        handlers = WeatherHandlers(BotDependencies(weather_svc, FakeReports()))
        ctx = self.tg.context(chat_id=42, user_id=7)
        ctx.args = ["珠海"]

        # Verify parallel execution (< 2x single delay) and single-message rich attachment.
        local_cache = CacheManager()
        with (
            patch("services.chart_cache.cache", local_cache),
            override_settings(enable_typhoon_alerts=True, enable_weather_plots=True, enable_rich_messages=True),
        ):
            started = asyncio.get_running_loop().time()
            await handlers.typhoon(Update(10, message=self.tg.message("/typhoon 珠海")), ctx)
            elapsed = asyncio.get_running_loop().time() - started

            rich_calls = self.tg.payloads("sendRichMessage")
            self.assertEqual(len(rich_calls), 1)
            self.assertFalse(self.tg.payloads("sendPhoto"))
            first_blocks = as_objects(as_object(rich_calls[0]["rich_message"]).get("blocks"))
            photo_blk = next((b for b in first_blocks if b.get("type") == "photo"), None)
            self.assertIsNotNone(photo_blk)
            assert photo_blk is not None
            self.assertEqual(as_object(photo_blk["photo"]).get("media"), "attach://typhoon_chart")
            self.assertLess(elapsed, 0.5)

            # Non-threatening distant storm still embeds lead storm track radar chart in Rich message.
            far_storm = _make_sample_storm(lat=14.0, lon=136.0)
            far_handlers = WeatherHandlers(BotDependencies(_StormFakeWeather(zh, [far_storm]), FakeReports()))
            ctx2 = self.tg.context(chat_id=42, user_id=7)
            ctx2.args = ["珠海"]
            await far_handlers.typhoon(Update(11, message=self.tg.message("/typhoon 珠海")), ctx2)
            rich_calls2 = self.tg.payloads("sendRichMessage")
            self.assertEqual(len(rich_calls2), 2)
            second_blocks = as_objects(as_object(rich_calls2[-1]["rich_message"]).get("blocks"))
            self.assertTrue(any(b.get("type") == "photo" for b in second_blocks))

    async def test_compare_card_image_reuses_cached_file_id(self) -> None:
        bj = _make_city_weather("北京", "116.40,39.90", 29.0, 21.0, 32.0)
        sh = _make_city_weather("上海", "121.47,31.23", 25.0, 20.0, 28.0)
        svc = _MultiCityFakeWeather({"北京": bj, "上海": sh})
        handlers = WeatherHandlers(BotDependencies(svc, FakeReports()))
        ctx = self.tg.context(chat_id=42, user_id=7)
        upd = Update(20, message=self.tg.message("/compare 北京 上海"))
        local_cache = CacheManager()

        with (
            patch("services.chart_cache.cache", local_cache),
            override_settings(enable_weather_plots=True),
        ):
            self.assertTrue(await handlers.send_compare_card_image(upd, ctx, ["北京", "上海"]))
            # Seed simulated Telegram file_id (matching what Telegram returns on real uploads)
            cmp_key = compare_card_cache_key([bj, sh])
            await local_cache.set(cmp_key, "tg-compare-file-id-1", ttl=1800)

            with patch("core.handlers.weather.render_compare_card_async", new=AsyncMock()) as render_mock:
                self.assertTrue(await handlers.send_compare_card_image(upd, ctx, ["北京", "上海"]))
                render_mock.assert_not_awaited()
            photos = self.tg.payloads("sendPhoto")
            self.assertEqual(len(photos), 2)
            self.assertEqual(photos[-1]["photo"], "tg-compare-file-id-1")


@final
class QWeatherV1AndMentionTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg = TelegramHarness()

    @override
    async def asyncSetUp(self) -> None:
        rich.reset()
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        rich.reset()
        await self.tg.close()

    def test_conversational_colder_warmer_and_strip_mention(self) -> None:
        ref = date(2026, 12, 28)

        for phrase in ("潮安明天会更冷吗", "明天潮安会更冷吗", "潮安明天会降温吗", "潮安明天会不会更冷"):
            q = parse_natural_query(phrase, reference_date=ref)
            self.assertIsNotNone(q, phrase)
            assert q is not None
            self.assertEqual((q.kind, q.location, q.view_type, q.start_day, q.limit), ("weather", "潮安", "daily", 1, 1))

        q_wind = parse_natural_query("北京今天风大不大", reference_date=ref)
        self.assertIsNotNone(q_wind)
        assert q_wind is not None
        self.assertEqual((q_wind.kind, q_wind.location, q_wind.view_type), ("weather", "北京", "default"))

        text, mentioned = strip_bot_mention("@DomoWeather_Bot 潮安明天会更冷吗", "domoweather_bot")
        self.assertTrue(mentioned)
        self.assertEqual(text, "潮安明天会更冷吗")

        plain, mentioned2 = strip_bot_mention("大家晚上吃什么", "domoweather_bot")
        self.assertFalse(mentioned2)
        self.assertEqual(plain, "大家晚上吃什么")

    async def test_group_mention_and_private_mention_respond_to_natural_query(self) -> None:
        ca = _make_city_weather("潮安, 广东省", "116.68,23.46", 18.0, 12.0, 21.0)
        svc = FakeWeather(ca)
        handlers = WeatherHandlers(BotDependencies(svc, FakeReports()))
        ctx = self.tg.context(chat_id=-10042, user_id=7)

        # Group message mentioning the bot should respond with tomorrow's daily view.
        msg_group = self.tg.message("@domoweather_bot 潮安明天会更冷吗", chat_id=-10042, user_id=7)
        with (
            patch.object(type(self.tg.bot), "username", new_callable=PropertyMock, return_value="domoweather_bot"),
            patch.object(handlers, "send_weather", new=AsyncMock()) as send_mock,
        ):
            await handlers.handle_group_mention(Update(30, message=msg_group), ctx)
            send_mock.assert_awaited_once()
            assert send_mock.await_args is not None
            call_args = cast(tuple[object, ...], send_mock.await_args.args)
            call_kwargs = cast(dict[str, object], send_mock.await_args.kwargs)
            self.assertEqual(call_args[2], "潮安")
            self.assertEqual(call_kwargs["view_type"], "daily")
            self.assertEqual(call_kwargs["start_day"], 1)
            self.assertEqual(call_kwargs["limit"], 1)

            # Ordinary group chatter without @mention is silently ignored.
            send_mock.reset_mock()
            msg_chatter = self.tg.message("潮安明天会更冷吗", chat_id=-10042, user_id=7)
            await handlers.handle_group_mention(Update(31, message=msg_chatter), ctx)
            send_mock.assert_not_awaited()

            # Private message with @mention prefix also works seamlessly.
            msg_priv = self.tg.message("@domoweather_bot 潮安明天会更冷吗", chat_id=42, user_id=7)
            await handlers.handle_private_text(Update(32, message=msg_priv), self.tg.context(chat_id=42, user_id=7))
            send_mock.assert_awaited_once()

    async def test_inline_skips_single_ascii_keystroke_and_handles_colder_query(self) -> None:
        ca = _make_city_weather("潮安, 广东省", "116.68,23.46", 18.0, 12.0, 21.0)
        svc = FakeWeather(ca)
        inline = InlineHandlers(BotDependencies(svc, FakeReports()))

        await inline.handle_inline_query(self.tg.inline_update("m"), self.tg.context(None))
        self.assertEqual(svc.locations, [])

        await inline.handle_inline_query(self.tg.inline_update("潮安明天会更冷吗"), self.tg.context(None))
        self.assertEqual(svc.locations, ["潮安"])

    async def test_qweather_v1_mapping_units_native_hourly_feels_like_gust_and_v7_fallback(self) -> None:
        seen_paths: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            seen_paths.append(f"{path}?{request.url.query.decode()}")
            if path.endswith("/geo/v2/city/lookup"):
                return httpx.Response(
                    200,
                    json={
                        "code": "200",
                        "location": [
                            {"id": "101010100", "name": "北京", "adm1": "北京市", "lon": "116.40", "lat": "39.90", "tz": "Asia/Shanghai"}
                        ],
                    },
                )
            if "/weather/v1/current/" in path:
                return httpx.Response(
                    200,
                    json={
                        "metadata": {"attributions": ["https://developer.qweather.com/attribution.html"]},
                        "validTime": "2026-12-28T11:45+08:00",
                        "condition": {"text": "晴", "code": "100"},
                        "temperature": {"value": 3.81, "unit": "°C"},
                        "feelsLike": {"value": -1.0, "unit": "°C"},
                        "humidity": 0.26,
                        "wind": {"direction": {"degree": 26, "compass": "nne"}, "speed": {"value": 4.14, "unit": "m/s"}, "scale": 3},
                        "windGust": {"value": 13.5, "unit": "m/s"},
                        "precipitation": {"amount": {"value": 0, "unit": "mm"}, "intensity": {"value": 0, "unit": "mm/h"}, "type": "none"},
                        "pressure": {"value": 1026.86, "unit": "hPa"},
                        "visibility": {"value": 19970, "unit": "m"},
                        "dewPoint": {"value": -13.82, "unit": "°C"},
                        "cloudCover": 0.12,
                        "uvIndex": 7,
                    },
                )
            if "/weather/v1/hourly/" in path:
                return httpx.Response(
                    200,
                    json={
                        "metadata": {"attributions": ["https://developer.qweather.com/attribution.html"]},
                        "hours": [
                            {
                                "forecastTime": "2026-12-28T12:00+08:00",
                                "condition": {"text": "多云", "code": "101"},
                                "temperature": {"value": 3.12, "unit": "°C"},
                                "feelsLike": {"value": 0.56, "unit": "°C"},
                                "humidity": 0.32,
                                "wind": {"direction": {"degree": 10, "compass": "n"}, "speed": {"value": 5.0, "unit": "m/s"}, "scale": 6},
                                "windGust": {"value": 15.0, "unit": "m/s"},
                                "precipitation": {"amount": {"value": 0.4, "unit": "mm"}, "intensity": {"value": 0.4, "unit": "mm/h"}, "type": "rain", "probability": 0.71},
                                "pressure": {"value": 1026.68, "unit": "hPa"},
                                "visibility": {"value": 23640, "unit": "m"},
                                "dewPoint": {"value": -11.97, "unit": "°C"},
                                "cloudCover": 0.25,
                                "uvIndex": 6,
                            }
                        ],
                    },
                )
            if "/weather/v1/daily/" in path:
                return httpx.Response(
                    200,
                    json={
                        "metadata": {"attributions": ["https://developer.qweather.com/attribution.html"]},
                        "days": [
                            {
                                "forecastStartTime": "2026-12-28T00:00+08:00",
                                "forecastEndTime": "2026-12-29T00:00+08:00",
                                "astro": {
                                    "sunrise": "2026-12-28T07:35+08:00",
                                    "sunset": "2026-12-28T16:56+08:00",
                                    "moonrise": "2026-12-28T22:06+08:00",
                                    "moonset": "2026-12-28T10:36+08:00",
                                    "moonPhase": "waning-gibbous",
                                },
                                "temperatureMax": {"value": 5.26, "unit": "°C"},
                                "temperatureMin": {"value": -4.17, "unit": "°C"},
                                "temperatureAvg": {"value": -0.4, "unit": "°C"},
                                "uvIndexMax": 7,
                                "daytime": {
                                    "condition": {"text": "晴", "code": "100"},
                                    "humidity": 0.38,
                                    "wind": {"direction": {"degree": 24, "compass": "nne"}, "speed": {"value": 2.0, "unit": "m/s"}, "scale": 2},
                                    "windGustMax": {"value": 10.0, "unit": "m/s"},
                                    "precipitation": {"amount": {"value": 0.5, "unit": "mm"}, "probability": 0.65, "type": "rain"},
                                    "cloudCover": 0.1,
                                },
                                "nighttime": {
                                    "condition": {"text": "少云", "code": "102"},
                                    "humidity": 0.54,
                                    "wind": {"direction": {"degree": 230, "compass": "sw"}, "speed": {"value": 1.5, "unit": "m/s"}, "scale": 1},
                                    "windGustMax": {"value": 6.0, "unit": "m/s"},
                                    "precipitation": {"amount": {"value": 0.2, "unit": "mm"}, "probability": 0.2, "type": "rain"},
                                    "cloudCover": 0.2,
                                },
                            }
                        ],
                    },
                )
            if path.endswith("/v7/weather/now"):
                return httpx.Response(
                    200,
                    json={"code": "200", "updateTime": "2026-12-28T11:45+08:00", "now": {"temp": "4", "text": "晴", "icon": "100"}},
                )
            return httpx.Response(200, json={"code": "204"})

        adapter = QWeatherAdapter()
        await adapter.client.aclose()
        adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        local_cache = CacheManager()
        try:
            with (
                patch("utils.cache.cache", local_cache),
                override_settings(qweather_api_version="v1", qweather_hourly_hours="240h", qweather_daily_days="15d"),
            ):
                data = await adapter.get_weather("北京", profile="full")
            self.assertIsNotNone(data)
            assert data is not None
            self.assertTrue(any("/weather/v1/hourly/39.900000/116.400000?hours=240" in p for p in seen_paths))
            self.assertEqual(data.now_temp, 3.8)
            self.assertEqual(data.now_feels_like, -1.0)
            self.assertEqual(data.now_humidity, 26)
            self.assertEqual(data.now_wind_dir, "东北偏北风")
            self.assertEqual(data.now_wind_scale, "3")
            self.assertEqual(data.now_wind_speed, 14.9)
            self.assertEqual(data.now_wind_gust, 48.6)
            self.assertEqual(data.now_vis, 20.0)
            self.assertEqual(data.now_dew, -13.8)
            self.assertEqual(data.now_uv_index, 7.0)
            self.assertEqual(data.now_cloud, 12)

            # Hourly: prepended current hour + 12:00 native feels_like & wind_gust & 0..1->% pop.
            self.assertEqual(len(data.hourly), 2)
            h12 = data.hourly[1]
            self.assertEqual(h12.feels_like, 0.6)
            self.assertEqual(h12.feels_like_source, "qweather")
            self.assertFalse(h12.feels_like_estimated)
            self.assertEqual(h12.pop, 71.0)
            self.assertEqual(h12.wind_speed, 18.0)
            self.assertEqual(h12.wind_gust, 54.0)
            self.assertEqual(h12.uv_index, 6.0)
            self.assertEqual(h12.precip_type, "rain")

            # Daily: moonPhase CN, astro HH:MM, windGustMax km/h, precip sum & max prob.
            self.assertEqual(len(data.daily), 1)
            d0 = data.daily[0]
            self.assertEqual(d0.sunrise, "07:35")
            self.assertEqual(d0.sunset, "16:56")
            self.assertEqual(d0.moon_phase, "亏凸月")
            self.assertEqual(d0.temp_avg, -0.4)
            self.assertEqual(d0.wind_gust_day, 36.0)
            self.assertEqual(d0.wind_gust_night, 21.6)
            self.assertEqual(d0.precip, 0.7)
            self.assertEqual(d0.precip_probability, 65.0)

            # New fields propagate through insights, Rich card, PNG card, LLM JSON, and derived events.
            tips = build_quick_tips(data)
            self.assertTrue(any("阵风" in tip for tip in tips))
            blocks_json = str(build_realtime_blocks(data))
            self.assertIn("阵风", blocks_json)
            card_png = render_weather_card(data)
            self.assertTrue(card_png.startswith(b"\x89PNG\r\n\x1a\n"))
            format_fn = cast(object, getattr(LLMService(None), "_format_weather_data"))
            assert callable(format_fn)
            llm_payload = as_object(decode_json(cast(str, format_fn(data))))
            self.assertEqual(as_object(llm_payload["current"])["wind_gust_kmh"], 48.6)
            self.assertEqual(as_object(llm_payload["current"])["uv_index"], 7.0)
            self.assertEqual(as_object(llm_payload["risk_signals"])["peak_wind_gust_kmh_12h"], 54.0)
            ev = derived_events(data)
            self.assertTrue(any("阵风可达 54km/h" in item[3] for item in ev))

            # Explicit v7 fallback switch continues to hit /v7/weather/now cleanly.
            seen_paths.clear()
            with (
                patch("utils.cache.cache", local_cache),
                override_settings(qweather_api_version="v7"),
            ):
                v7_data = await adapter.get_weather("北京", profile="card")
            self.assertIsNotNone(v7_data)
            self.assertTrue(any("/v7/weather/now" in p for p in seen_paths))
        finally:
            await adapter.aclose()
            await local_cache.close()

    async def test_caiyun_fallback_mode_skips_caiyun_when_qweather_succeeds_and_falls_back_on_failure(self) -> None:
        service = WeatherFusionService()
        self.addAsyncCleanup(service.aclose)

        qw_sample = _make_city_weather("潮安, 广东省", "116.68,23.46", 18.0, 12.0, 21.0)
        qw_sample.source = "qweather"
        cy_sample = _make_city_weather("Current Location", "116.68,23.46", 19.0, 13.0, 22.0)
        cy_sample.source = "caiyun"
        cy_sample.summary = "未来两小时不会下雨"

        geo_loc = {
            "id": "101281503",
            "name": "潮安",
            "adm1": "广东省",
            "lon": "116.68",
            "lat": "23.46",
            "tz": "Asia/Shanghai",
        }
        qw_mock = AsyncMock(return_value=qw_sample)
        cy_mock = AsyncMock(return_value=cy_sample)

        with (
            override_settings(enable_caiyun_api=True, caiyun_api_token="tok", caiyun_mode="fallback"),
            patch.object(service.qweather, "get_geo_location", new=AsyncMock(return_value=geo_loc)),
            patch.object(service.qweather, "get_weather", new=qw_mock),
            patch.object(service.caiyun, "get_weather", new=cy_mock),
        ):
            # 1) Normal path: QWeather succeeds -> Caiyun is NEVER called.
            ok_data = await service.get_fused_weather("潮安", profile="card")
            self.assertIsNotNone(ok_data)
            assert ok_data is not None
            self.assertEqual(ok_data.source, "qweather")
            qw_mock.assert_awaited_once()
            cy_mock.assert_not_awaited()

            # 2) Failure path: QWeather fails -> Caiyun is called on demand as fallback.
            service.clear_fused_cache()
            qw_mock.reset_mock()
            qw_mock.side_effect = RuntimeError("qweather outage")
            fallback_data = await service.get_fused_weather("潮安", profile="card")
            self.assertIsNotNone(fallback_data)
            assert fallback_data is not None
            self.assertEqual(fallback_data.source, "caiyun")
            self.assertEqual(fallback_data.location_name, "潮安, 广东省")
            cy_mock.assert_awaited_once()

        # 3) Explicit fusion mode still runs parallel merge.
        service.clear_fused_cache()
        qw_mock = AsyncMock(return_value=qw_sample.model_copy(deep=True))
        cy_mock = AsyncMock(return_value=cy_sample.model_copy(deep=True))
        with (
            override_settings(enable_caiyun_api=True, caiyun_api_token="tok", caiyun_mode="fusion"),
            patch.object(service.qweather, "get_geo_location", new=AsyncMock(return_value=geo_loc)),
            patch.object(service.qweather, "get_weather", new=qw_mock),
            patch.object(service.caiyun, "get_weather", new=cy_mock),
        ):
            fused = await service.get_fused_weather("潮安", profile="card")
            self.assertIsNotNone(fused)
            assert fused is not None
            self.assertEqual(fused.source, "fusion")
            cy_mock.assert_awaited_once()

        # 4) Config validator rejects invalid caiyun_mode values.
        from core.config import Settings

        self.assertEqual(Settings.validate_caiyun_mode(" FALLBACK "), "fallback")
        self.assertEqual(Settings.validate_caiyun_mode("Fusion"), "fusion")
        with self.assertRaises(ValueError):
            _ = Settings.validate_caiyun_mode("invalid")

    async def test_v1_night_icons_single_day_direct_answer_refresh_range_and_daily_chart_highlight(self) -> None:
        from adapters.qweather import QWeatherAdapter
        from services.chart_cache import chart_cache_key
        from services.visualizer import Visualizer
        from utils.formatter import format_single_day_summary, get_weather_keyboard
        from utils.rich_formatter import build_daily_blocks

        # 1) QWeather v1 daytime codes map to official night codes for night periods & daily night.
        self.assertEqual(QWeatherAdapter.normalize_v1_icon_code("100", is_night=True), "150")
        self.assertEqual(QWeatherAdapter.normalize_v1_icon_code("101", is_night=True), "151")
        self.assertEqual(QWeatherAdapter.normalize_v1_icon_code("103", is_night=True), "153")
        self.assertEqual(QWeatherAdapter.normalize_v1_icon_code("300", is_night=True), "350")
        self.assertEqual(QWeatherAdapter.normalize_v1_icon_code("103", is_night=False), "103")
        astro = {datetime(2026, 12, 28).date(): (7 * 60 + 30, 18 * 60 + 15)}
        self.assertTrue(QWeatherAdapter.is_night_moment(datetime(2026, 12, 28, 3, 0), astro))
        self.assertFalse(QWeatherAdapter.is_night_moment(datetime(2026, 12, 28, 14, 0), astro))
        self.assertTrue(QWeatherAdapter.is_night_moment(datetime(2026, 12, 28, 21, 0), astro))

        # 2) Single-day view ("明天冷吗") aligns header date, subtitle, direct answer, period matrix, and refresh range.
        data = _make_city_weather("瑞丽, 云南省", "97.86,24.01", 20.0, 12.1, 22.9)
        data.update_time = datetime(2026, 12, 28, 14, 30, tzinfo=timezone(timedelta(hours=8)))
        data.daily = [
            DailyForecast(
                date=datetime(2026, 12, 28) + timedelta(days=i),
                temp_min=12.1 if i == 0 else (16.1 if i == 1 else max(2.0, 14.0 - i)),
                temp_max=22.9 if i == 0 else (22.8 if i == 1 else 20.0 + (i % 6)),
                text_day="多云",
                icon_day="101",
                text_night="晴间多云",
                icon_night="153",
                precip=0.0,
                uv_index="5",
            )
            for i in range(15)
        ]
        data.hourly = [
            HourlyForecast(
                time=datetime(2026, 12, 28, 12, 0, tzinfo=timezone(timedelta(hours=8))) + timedelta(hours=h),
                temp=16.0 + (h % 6),
                text="晴间多云",
                icon="153" if ((12 + h) % 24 < 7 or (12 + h) % 24 >= 18) else "103",
            )
            for h in range(72)
        ]

        summary = format_single_day_summary(data, data.daily[1])
        self.assertIn("明天较今天明显回暖", summary)
        self.assertIn("最低 ↑4°", summary)

        blocks = build_daily_blocks(data, days=1, start_day=1)
        blocks_str = str(blocks)
        self.assertIn("12-29 周二", blocks_str)
        self.assertIn("明天预报", blocks_str)
        self.assertNotIn("未来 1 天", blocks_str)
        self.assertIn("12-29 周二 时段概览", blocks_str)
        self.assertNotIn("12-30 周三", blocks_str)

        kb = get_weather_keyboard("瑞丽", coords="97.86,24.01", view_type="daily", start_day=1, limit=1)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "refresh|瑞丽|daily|1|1")

        # 3) Daily chart renders cleanly for highlight_day=0 & 1 and separates their cache keys.
        png0 = Visualizer.draw_daily_temp_chart(data, highlight_day=0)
        png1 = Visualizer.draw_daily_temp_chart(data, highlight_day=1)
        self.assertIsNotNone(png0)
        self.assertIsNotNone(png1)
        assert png0 is not None and png1 is not None
        self.assertTrue(png0.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(png1.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertNotEqual(png0, png1)
        self.assertNotEqual(
            chart_cache_key(data, "daily", highlight_day=0),
            chart_cache_key(data, "daily", highlight_day=1),
        )


if __name__ == "__main__":
    _ = unittest.main()
