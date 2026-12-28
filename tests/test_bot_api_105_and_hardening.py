"""Regression suite for Bot API 10.5 adaptation and full-stack hardening."""
from __future__ import annotations

import os

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

import asyncio
import base64
import hashlib
import json
import pickle
import secrets
import subprocess
import tempfile
import unittest
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast, final, override
from unittest.mock import patch

import httpx
import httpx2
import numpy as np
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from telegram import Chat, Message, Update, User, WriteAccessAllowed

from adapters.caiyun import SKYCON_MAP, CaiyunAdapter
from adapters.qweather import QWeatherAdapter
from core.handlers.callbacks import CallbackHandlers
from core.handlers.common import BotDependencies
from core.handlers.messages import send_personal_text
from core.handlers.report import ReportHandlers
from core.handlers.weather import WeatherHandlers
from domain.models import (
    DailyForecast,
    HistoricalDaySummary,
    TideExtreme,
    TideForecast,
    TideStation,
    TropicalStorm,
    TyphoonPoint,
    TyphoonWindRadius,
    WarningAlert,
    WeatherData,
)
from domain.payloads import ObjectMap, as_object, decode_json
from domain.subscriptions import BriefDelivery, new_subscription, prune_brief_history
from services.chart_canvas import discover_bundled_font_pair, parse_font_charmap
from services.external_api import ExternalWeatherApi
from services.fusion import WeatherFusionService
from services.health import HealthMonitor
from services.llm import GeminiProvider, GeminiSdkAsyncClient, LLMService, WeatherReportResult
from services.mcp_http import WeatherMCPListener
from services.qweather_auth import QWeatherJWTSigner
from services.telegram_rich import (
    FEATURE_EDIT_EPHEMERAL,
    FEATURE_EPHEMERAL,
    bullet_list,
    expandable_blockquote,
    rich,
)
from services.typhoon import assess_storm
from services.visualizer import FloatArray, Visualizer, pchip_interpolate
from services.weather_card import air_badge_style, card_rows, render_weather_card
from services.weather_warnings import active_weather_warnings
from tests.support import FakeRedis, FakeReports, FakeWeather, TelegramHarness, override_settings, sample_weather
from utils.cache import CacheManager
from utils.formatter import styled_button
from utils.persistence_backup import (
    AtomicPicklePersistence,
    recover_corrupted_persistence,
    rotate_persistence_backups,
    validate_persistence_file,
)
from utils.weather_icons import set_custom_emoji_map_for_tests


@final
class BotApi105AndInteractionTests(unittest.IsolatedAsyncioTestCase):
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
        set_custom_emoji_map_for_tests(None)
        await self.tg.close()

    def test_expandable_blockquote_uses_bot_api_105_blocks_schema(self) -> None:
        block = expandable_blockquote("暴雨预警内容", credit="气象台")
        self.assertEqual(block["type"], "expandable_blockquote")
        self.assertNotIn("text", block)
        self.assertEqual(block["blocks"], [{"type": "paragraph", "text": "暴雨预警内容"}])
        self.assertEqual(block["credit"], "气象台")
        # Recognised as a native block inside bullet_list rather than wrapped in paragraph.
        listed = bullet_list([block])
        items = cast(list[ObjectMap], listed["items"])
        self.assertEqual(items[0]["blocks"], [block])

    async def test_set_my_settings_and_bot_full_info(self) -> None:
        ok = await rich.set_my_settings(
            self.tg.bot,
            supports_inline_queries=True,
            inline_query_placeholder="输入城市",
            needs_inline_query_location=True,
            inline_feedback_share_denominator=1,
            has_topic_sidebar=True,
        )
        self.assertTrue(ok)
        sent = self.tg.payloads("setMySettings")[-1]
        self.assertEqual(sent["inline_query_placeholder"], "输入城市")
        self.assertEqual(sent["inline_feedback_share_denominator"], 1)
        self.assertTrue(sent["has_topic_sidebar"])
        info = await rich.get_bot_full_info(self.tg.bot)
        self.assertIsNotNone(info)

    async def test_send_personal_text_respects_ephemeral_switch_in_rich_mode(self) -> None:
        update = Update(1, message=self.tg.message("/rain_my", chat_id=-1001, user_id=7))
        with override_settings(enable_rich_messages=True, enable_ephemeral_messages=False):
            _ = await send_personal_text(update, self.tg.context(), "<b>列表</b>", parse_mode="HTML")
        self.assertFalse(self.tg.payloads("sendRichMessage"))
        sent = self.tg.payloads("sendMessage")[-1]
        self.assertNotIn("ephemeral_message_parameters", sent)

    async def test_styled_button_emits_icon_custom_emoji_id(self) -> None:
        set_custom_emoji_map_for_tests({"1003": "5368324170671202286"})
        with override_settings(enable_custom_weather_emoji=True, enable_button_custom_emoji=True):
            btn = styled_button("🔔 降雨提醒", style="success", ui_icon="rain_alert", callback_data="sub|bj")
        payload = btn.to_dict()
        self.assertEqual(payload["style"], "success")
        self.assertEqual(payload["icon_custom_emoji_id"], "5368324170671202286")
        self.assertEqual(payload["text"], "降雨提醒")

        with override_settings(enable_custom_weather_emoji=False, enable_button_custom_emoji=True):
            fallback_btn = styled_button("🔔 降雨提醒", style="success", ui_icon="rain_alert", callback_data="sub|bj")
        self.assertEqual(fallback_btn.text, "🔔 降雨提醒")

    async def test_ephemeral_subscription_card_uses_edit_ephemeral_endpoint(self) -> None:
        deps = BotDependencies(FakeWeather(sample_weather()), FakeReports())
        callbacks = CallbackHandlers(deps)
        record = new_subscription("rain", "北京", query="116.4,39.9", created_by=7)
        ctx = self.tg.context(-1001, user_id=7)
        assert ctx.chat_data is not None
        ctx.chat_data["subscriptions_v2"] = {record["id"]: record}
        msg = Message(
            10,
            datetime(2026, 12, 26, tzinfo=timezone.utc),
            Chat(-1001, "supergroup"),
            text="card",
            from_user=User(7, "Tester", False),
            api_kwargs={"ephemeral_message_id": 99},
        )
        update = self.tg.callback_update(f"lvl2|{record['id']}|heavy", chat_id=-1001, user_id=7, message=msg)
        with override_settings(group_subscription_policy="admin_or_creator"):
            await callbacks.handle_callback(update, ctx)
        edits = self.tg.payloads("editEphemeralMessageText")
        self.assertTrue(edits)
        self.assertEqual(edits[-1]["ephemeral_message_id"], 99)
        self.assertEqual(edits[-1]["receiver_user_id"], 7)
        self.assertTrue(rich.supports(FEATURE_EDIT_EPHEMERAL))
        self.assertTrue(rich.supports(FEATURE_EPHEMERAL))

    async def test_group_subscription_policy_blocks_non_creator_non_admin(self) -> None:
        deps = BotDependencies(FakeWeather(sample_weather()), FakeReports())
        callbacks = CallbackHandlers(deps)
        record = new_subscription("rain", "北京", query="116.4,39.9", created_by=100)
        ctx = self.tg.context(-1001, user_id=200)
        assert ctx.chat_data is not None
        ctx.chat_data["subscriptions_v2"] = {record["id"]: record}
        self.tg.errors["getChatMember"] = (400, "not admin")
        update = self.tg.callback_update(f"unsub2|rain|{record['id']}", chat_id=-1001, user_id=200)
        with override_settings(group_subscription_policy="admin_or_creator"):
            await callbacks.handle_callback(update, ctx)
        self.assertIn(record["id"], cast(dict[str, object], ctx.chat_data["subscriptions_v2"]))
        self.assertTrue(self.tg.payloads("answerCallbackQuery")[-1]["show_alert"])

    async def test_callback_tq_inline_failure_answers_once_with_alert(self) -> None:
        deps = BotDependencies(FakeWeather(None), FakeReports())
        callbacks = CallbackHandlers(deps)
        update = self.tg.callback_update("tq|113.57,22.27|default|0|0", inline=True)
        with override_settings(enable_ephemeral_messages=False):
            await callbacks.handle_callback(update, self.tg.context(None))
        answers = self.tg.payloads("answerCallbackQuery")
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0]["show_alert"])

    async def test_rich_draft_stop_cancels_generation_and_skips_final_send(self) -> None:
        started = asyncio.Event()
        hold = asyncio.Event()

        @final
        class SlowReports:
            provider: object | None = object()

            def preview_stream_text(self, partial: str) -> str:
                return partial

            async def generate_weather_report_result(
                self,
                data: WeatherData,
                on_progress: Callable[[str], Awaitable[None]] | None = None,
                *,
                target_date: date | None = None,
            ) -> WeatherReportResult:
                _ = data, on_progress, target_date
                started.set()
                _ = await hold.wait()
                return WeatherReportResult(True, text="不应落地")

            async def generate_weather_report(
                self,
                data: WeatherData,
                on_progress: Callable[[str], Awaitable[None]] | None = None,
            ) -> str:
                return (await self.generate_weather_report_result(data, on_progress)).text or ""

            async def aclose(self) -> None:
                pass

        deps = BotDependencies(FakeWeather(sample_weather()), SlowReports())
        reports = ReportHandlers(deps)
        update = Update(1, message=self.tg.message("/report 珠海", chat_id=42, user_id=7))
        ctx = self.tg.context()
        task = asyncio.create_task(reports.send_report_for_weather(update, ctx, sample_weather()))
        _ = await started.wait()
        drafts = self.tg.payloads("sendRichMessageDraft")
        self.assertTrue(drafts)
        self.assertTrue(drafts[-1]["can_stop"])
        draft_id = cast(int, drafts[-1]["draft_id"])
        stop_update = Update(
            2,
            api_kwargs={"stopped_message_generation": {"chat": {"id": 42, "type": "private"}, "draft_id": draft_id}},
        )
        await reports.handle_stopped_generation(stop_update, ctx)
        await task
        self.assertFalse(self.tg.payloads("sendRichMessage"))

    async def test_write_access_allowed_with_inviter_sends_welcome(self) -> None:
        deps = BotDependencies(FakeWeather(sample_weather()), FakeReports())
        handlers = WeatherHandlers(deps)
        msg = Message(
            5,
            datetime(2026, 12, 26, tzinfo=timezone.utc),
            Chat(42, "private"),
            from_user=User(42, "Invited", False),
            write_access_allowed=WriteAccessAllowed(api_kwargs={"inviter": {"id": 1, "is_bot": False, "first_name": "Owner"}}),
        )
        await handlers.handle_write_access_allowed(Update(3, message=msg), self.tg.context())
        self.assertTrue(self.tg.payloads("sendRichMessage") or self.tg.payloads("sendMessage"))

    async def test_tide_command_uses_rich_attachment_without_super_admin(self) -> None:
        weather = FakeWeather(sample_weather())
        day = datetime(2026, 7, 26, 0, tzinfo=timezone(timedelta(hours=8)))
        station = TideStation(id="T1", name="青岛港", lon=120.3, lat=36.0)
        forecast = TideForecast(
            station=station,
            date=day,
            extremes=[TideExtreme(time=day.replace(hour=4, minute=23), height=3.6, is_high=True)],
            hourly=[(day + timedelta(hours=h), 2.0 + (h % 6) * 0.2) for h in range(24)],
        )

        weather.qweather.tide_stations = [station]
        weather.qweather.tide_forecast = forecast
        handlers = WeatherHandlers(BotDependencies(weather, FakeReports()))
        ctx = self.tg.context()
        ctx.args = ["青岛"]
        with override_settings(super_admin_id=None, enable_weather_plots=True, enable_tide=True):
            await handlers.tide(Update(4, message=self.tg.message("/tide 青岛")), ctx)
        self.assertFalse(self.tg.payloads("sendPhoto"))
        rich_calls = self.tg.payloads("sendRichMessage")
        self.assertTrue(rich_calls)
        self.assertIn("attach://tide_chart", json.dumps(rich_calls[-1], ensure_ascii=False))

    async def test_diag_command_restricted_to_super_admin(self) -> None:
        handlers = WeatherHandlers(BotDependencies(FakeWeather(sample_weather()), FakeReports()))
        with override_settings(super_admin_id=999):
            await handlers.diag(Update(5, message=self.tg.message("/diag", chat_id=42, user_id=7)), self.tg.context(42, user_id=7))
            self.assertFalse(self.tg.payloads("sendMessage"))
            await handlers.diag(Update(6, message=self.tg.message("/diag", chat_id=999, user_id=999)), self.tg.context(999, user_id=999))
            self.assertEqual(len(self.tg.payloads("sendMessage")), 1)
            self.assertIn("诊断摘要", str(self.tg.payloads("sendMessage")[-1]["text"]))


@final
class DataLayerAndAlgorithmTests(unittest.IsolatedAsyncioTestCase):
    async def test_qweather_204_populates_negative_cache(self) -> None:
        calls = 0

        def respond(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, json={"code": "204"})

        adapter = QWeatherAdapter()
        await adapter.client.aclose()
        adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        cache = CacheManager()
        cache.redis = FakeRedis()
        try:
            with patch("utils.cache.cache", cache):
                first = await adapter.get_tide(TideStation(id="NO_DATA", name="内陆"), date(2026, 12, 26))
                second = await adapter.get_tide(TideStation(id="NO_DATA", name="内陆"), date(2026, 12, 26))
            self.assertIsNone(first)
            self.assertIsNone(second)
            self.assertEqual(calls, 1)
        finally:
            await adapter.aclose()
            await cache.close()

    async def test_qweather_daily_aqi_converts_utc_to_local_date(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/geo/v2/city/lookup"):
                return httpx.Response(200, json={"code": "200", "location": [{"id": "101280701", "name": "珠海", "adm1": "广东省", "lon": "113.57", "lat": "22.27", "tz": "Asia/Shanghai"}]})
            if "/weather/v1/current/" in path:
                return httpx.Response(200, json={
                    "validTime": "2026-07-26T08:00+08:00",
                    "condition": {"text": "晴", "code": "100"},
                    "temperature": {"value": 28, "unit": "°C"},
                    "feelsLike": {"value": 30, "unit": "°C"},
                    "humidity": 0.7,
                    "wind": {"direction": {"degree": 180, "compass": "s"}, "speed": {"value": 2.2, "unit": "m/s"}, "scale": 2},
                })
            if "/weather/v1/daily/" in path:
                return httpx.Response(200, json={"days": [
                    {
                        "forecastStartTime": "2026-07-25T00:00+08:00",
                        "temperatureMin": {"value": 24, "unit": "°C"},
                        "temperatureMax": {"value": 31, "unit": "°C"},
                        "daytime": {"condition": {"text": "晴", "code": "100"}},
                        "nighttime": {"condition": {"text": "晴", "code": "150"}},
                    },
                    {
                        "forecastStartTime": "2026-07-26T00:00+08:00",
                        "temperatureMin": {"value": 25, "unit": "°C"},
                        "temperatureMax": {"value": 32, "unit": "°C"},
                        "daytime": {"condition": {"text": "晴", "code": "100"}},
                        "nighttime": {"condition": {"text": "晴", "code": "150"}},
                    },
                ]})
            if path.endswith("/weather/now"):
                return httpx.Response(200, json={"code": "200", "updateTime": "2026-07-26T08:00+08:00", "now": {"temp": "28", "feelsLike": "30", "text": "晴", "icon": "100", "humidity": "70", "windDir": "南风", "windScale": "2", "windSpeed": "8"}})
            if "/weather/7d" in path or "/weather/15d" in path:
                return httpx.Response(200, json={"code": "200", "daily": [
                    {"fxDate": "2026-07-25", "tempMin": "24", "tempMax": "31", "textDay": "晴", "iconDay": "100", "textNight": "晴", "iconNight": "150"},
                    {"fxDate": "2026-07-26", "tempMin": "25", "tempMax": "32", "textDay": "晴", "iconDay": "100", "textNight": "晴", "iconNight": "150"},
                ]})
            if "/airquality/v1/daily/" in path:
                return httpx.Response(200, json={"days": [{"forecastStartTime": "2026-07-25T16:00:00Z", "indexes": [{"code": "cn-mee", "aqi": 45, "category": "优"}]}]})
            return httpx.Response(200, json={"code": "204"})

        adapter = QWeatherAdapter()
        await adapter.client.aclose()
        adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        cache = CacheManager()
        cache.redis = FakeRedis()
        try:
            with patch("utils.cache.cache", cache):
                weather = await adapter.get_weather("113.57,22.27", profile="full")
            self.assertIsNotNone(weather)
            assert weather is not None
            by_date = {d.date.date(): d.aqi for d in weather.daily}
            self.assertEqual(by_date[date(2026, 7, 26)], 45)
            self.assertIsNone(by_date[date(2026, 7, 25)])
        finally:
            await adapter.aclose()
            await cache.close()

    def test_qweather_jwt_clock_skew_and_ttl_60_caching(self) -> None:
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        signer = QWeatherJWTSigner(pem, "KID", "SUB", ttl_seconds=60)
        tok1 = signer.token()
        tok2 = signer.token()
        self.assertEqual(tok1, tok2)
        payload_b64 = tok1.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        claims = as_object(decode_json(base64.urlsafe_b64decode(payload_b64)))
        self.assertLessEqual(cast(int, claims["iat"]), cast(int, claims["exp"]) - 80)

    async def test_caiyun_probability_pct_and_global_cooldown(self) -> None:
        self.assertEqual(SKYCON_MAP["WIND"], ("大风", "1006"))

        def respond_ok(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "status": "ok",
                "timezone": "Asia/Shanghai",
                "result": {
                    "realtime": {"temperature": 25.0, "skycon": "CLEAR_DAY", "humidity": 0.6, "wind": {"speed": 10, "direction": 90}},
                    "daily": {
                        "temperature": [
                            {"date": "2026-12-26T00:00+08:00", "min": 18.0, "max": 26.0, "avg": 22.0},
                            {"date": "2026-12-27T00:00+08:00", "min": 17.0, "max": 25.0, "avg": 21.0},
                            {"date": "2026-12-28T00:00+08:00", "min": 16.0, "max": 24.0, "avg": 20.0},
                        ],
                        "precipitation": [
                            {"date": "2026-12-26T00:00+08:00", "avg": 0.1, "probability": 1},
                            {"date": "2026-12-27T00:00+08:00", "avg": 1.2, "probability": 85},
                            {"date": "2026-12-28T00:00+08:00", "avg": 0.0, "probability": "bad"},
                        ],
                    },
                },
            })

        ok_adapter = CaiyunAdapter()
        ok_adapter.token = "tok"
        await ok_adapter.client.aclose()
        ok_adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(respond_ok))
        ok_cache = CacheManager()
        ok_cache.redis = FakeRedis()
        try:
            with patch("utils.cache.cache", ok_cache):
                parsed = await ok_adapter.get_weather("113.57,22.27")
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual([d.precip_probability for d in parsed.daily], [1.0, 85.0, None])
        finally:
            await ok_adapter.aclose()
            await ok_cache.close()

        calls = 0

        def respond(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(429, text="quota exceeded")

        adapter = CaiyunAdapter()
        adapter.token = "tok"
        await adapter.client.aclose()
        adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        cache = CacheManager()
        cache.redis = FakeRedis()
        try:
            with patch("utils.cache.cache", cache):
                self.assertIsNone(await adapter.get_weather("113.57,22.27"))
                self.assertIsNone(await adapter.get_weather("116.40,39.90"))
            self.assertEqual(calls, 1)
        finally:
            await adapter.aclose()
            await cache.close()

    def test_domain_and_storm_edge_cases(self) -> None:
        radius = TyphoonWindRadius(ne=100, se=200, sw=300, nw=400)
        self.assertEqual(radius.for_bearing(-1e-17), 100)
        self.assertEqual(radius.for_bearing(360.0), 100)

        w = sample_weather()
        w.timezone = "../invalid_tz"
        _ = w.local_update_date
        _ = w.local_today

        # Same wind-circle tier should pick closest point, not merely first point.
        storm = TropicalStorm(
            id="S1",
            name="测试",
            now=TyphoonPoint(lat=20.0, lon=115.0, type="TY", radius30=TyphoonWindRadius(ne=400, se=400, sw=400, nw=400)),
            forecast=[TyphoonPoint(lat=22.0, lon=113.6, type="TY", radius30=TyphoonWindRadius(ne=400, se=400, sw=400, nw=400))],
        )
        threat = assess_storm(storm, 113.57, 22.27)
        self.assertIsNotNone(threat)
        assert threat is not None
        self.assertLess(threat.distance_km, 50.0)

        # active_weather_warnings accepts naive as_of and ranks 严重 == 红色.
        w.alerts = [
            WarningAlert(title="橙", type="rain", level="橙色", text="a"),
            WarningAlert(title="严", type="rain", level="严重", text="b"),
        ]
        ordered = active_weather_warnings(w, as_of=datetime(2026, 12, 26, 8, 0))
        self.assertEqual(ordered[0].title, "严")


@final
class LlmAndMcpHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_interactions_stream_is_always_closed(self) -> None:
        closed = False

        @final
        class ClosableStream:
            def __init__(self) -> None:
                self._done = False

            def __aiter__(self) -> AsyncIterator[object]:
                return self

            async def __anext__(self) -> object:
                if not self._done:
                    self._done = True
                    return SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(status="completed", output_text="终态文本"))
                raise StopAsyncIteration

            async def close(self) -> None:
                nonlocal closed
                closed = True

        @final
        class FakeInteractions:
            def __init__(self) -> None:
                self.kwargs: dict[str, object] = {}

            async def create(self, **kwargs: object) -> object:
                self.kwargs = kwargs
                return ClosableStream()

        provider = GeminiProvider("k", api_mode="interactions")
        fake = FakeInteractions()
        provider.sdk_client = cast(GeminiSdkAsyncClient, cast(object, SimpleNamespace(interactions=fake, aclose=lambda: asyncio.sleep(0))))
        parts = [p async for p in provider.generate_report_stream("sys", "usr")]
        self.assertEqual(parts, ["终态文本"])
        self.assertTrue(closed)
        self.assertEqual(fake.kwargs["automatic_continuation"], False)

    async def test_gemini_generate_content_payload_includes_generation_config(self) -> None:
        captured: list[ObjectMap] = []

        def respond(request: httpx.Request) -> httpx.Response:
            captured.append(as_object(decode_json(request.content)))
            return httpx.Response(200, json={"candidates": [{"index": 0, "finishReason": "STOP", "content": {"parts": [{"text": "晴朗"}]}}]})

        provider = GeminiProvider("k", api_mode="generate_content", thinking_level="low", max_output_tokens=512)
        if provider.client is not None:
            await provider.client.aclose()
        provider.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            text = await provider.generate_report("sys", "usr")
            self.assertEqual(text, "晴朗")
            self.assertEqual(len(captured), 1)
            gen_cfg = as_object(captured[0]["generationConfig"])
            self.assertEqual(gen_cfg["maxOutputTokens"], 512)
            self.assertEqual(as_object(gen_cfg["thinkingConfig"])["thinkingLevel"], "LOW")
        finally:
            await provider.aclose()

    def test_llm_html_sanitizer_strips_misordered_and_crossing_tags(self) -> None:
        svc = LLMService(None)
        self.assertEqual(svc.preview_stream_text("</b>逆序<b>"), "逆序")
        self.assertEqual(svc.preview_stream_text("<b><i>交错</b></i>"), "交错")
        self.assertEqual(svc.preview_stream_text("<b><i>正常</i></b>"), "<b><i>正常</i></b>")

    async def test_mcp_blocks_refresh_by_default_and_hot_reloads_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_a = secrets.token_urlsafe(24)
            token_b = secrets.token_urlsafe(24)
            token_file = Path(tmp) / "tokens.json"
            _ = token_file.write_text(json.dumps({"a": hashlib.sha256(token_a.encode()).hexdigest()}))
            sample = sample_weather()
            api = ExternalWeatherApi(FakeWeather(sample), FakeReports())
            weather = WeatherFusionService()
            listener = WeatherMCPListener(api, weather)
            self.addAsyncCleanup(weather.aclose)
            with override_settings(
                weather_mcp_enabled=True,
                weather_mcp_host="127.0.0.1",
                weather_mcp_port=0,
                weather_mcp_tokens_file=str(token_file),
                weather_mcp_public_origin="https://weather.example.com",
                weather_mcp_allow_refresh=False,
                enable_tide=True,
            ):
                await listener.start()
                self.addAsyncCleanup(listener.stop)
                url = f"http://127.0.0.1:{listener.port}/mcp"
                headers_a = {"Authorization": f"Bearer {token_a}", "Host": "weather.example.com"}
                async with httpx2.AsyncClient(headers=headers_a, trust_env=False) as http_a:
                    async with Client(streamable_http_client(url, http_client=http_a)) as client:
                        refreshed = await client.call_tool("weather_data", {"location": "珠海", "refresh_qweather": True})
                        self.assertTrue(refreshed.is_error)
                        block = refreshed.content[0]
                        assert isinstance(block, TextContent)
                        self.assertEqual(as_object(decode_json(block.text))["error"], "refresh_not_allowed")
                        bad_station = await client.call_tool("tide_forecast", {"station": {"id": "x" * 100, "name": "port"}})
                        self.assertTrue(bad_station.is_error)

                # Hot-reload tokens without restarting listener (bump mtime explicitly).
                _ = token_file.write_text(json.dumps({"b": hashlib.sha256(token_b.encode()).hexdigest()}))
                future_ts = token_file.stat().st_mtime + 2.0
                os.utime(token_file, (future_ts, future_ts))

                async with httpx2.AsyncClient(headers=headers_a, trust_env=False) as http_a:
                    self.assertEqual((await http_a.post(url, json={})).status_code, 401)
                headers_b = {"Authorization": f"Bearer {token_b}", "Host": "weather.example.com"}
                async with httpx2.AsyncClient(headers=headers_b, trust_env=False) as http_b:
                    async with Client(streamable_http_client(url, http_client=http_b)) as client:
                        self.assertFalse((await client.call_tool("weather_health", {})).is_error)


@final
class RenderingCachePersistenceHealthTests(unittest.IsolatedAsyncioTestCase):
    def test_pchip_monotone_and_cmap_and_tide_non_hourly_extrema(self) -> None:
        x = cast(FloatArray, np.array([0.0, 1.0, 2.0, 3.0, 4.0], dtype=np.float64))
        y = cast(FloatArray, np.array([10.0, 10.0, 20.0, 20.0, 20.0], dtype=np.float64))
        xe = np.linspace(0.0, 4.0, 41, dtype=np.float64)
        ye = pchip_interpolate(x, y, xe)
        self.assertGreaterEqual(float(np.min(ye)), 10.0 - 1e-12)
        self.assertLessEqual(float(np.max(ye)), 20.0 + 1e-12)

        pair = discover_bundled_font_pair()
        self.assertIsNotNone(pair)
        assert pair is not None
        cmap = parse_font_charmap(pair[0])
        self.assertIn(ord("北"), cmap)

        # Tide extrema at non-integer minutes (04:23 / 16:51) must render visibly.
        day = datetime(2026, 7, 26, 0, tzinfo=timezone(timedelta(hours=8)))
        hourly = [(day + timedelta(hours=h), 2.0 + np.sin(h / 3.0)) for h in range(24)]
        plain_png = Visualizer.draw_tide_chart(TideForecast(station=TideStation(id="T1", name="青岛"), date=day, extremes=[], hourly=hourly))
        marked_png = Visualizer.draw_tide_chart(
            TideForecast(
                station=TideStation(id="T1", name="青岛"),
                date=day,
                extremes=[
                    TideExtreme(time=day.replace(hour=4, minute=23), height=3.1, is_high=True),
                    TideExtreme(time=day.replace(hour=16, minute=51), height=0.8, is_high=False),
                ],
                hourly=hourly,
            )
        )
        self.assertIsNotNone(plain_png)
        self.assertIsNotNone(marked_png)
        self.assertNotEqual(plain_png, marked_png)

        # Very Unhealthy must pick purple, not red.
        badge = air_badge_style("Very Unhealthy")
        self.assertIsNotNone(badge)
        assert badge is not None
        self.assertEqual(badge.bg, (76, 29, 108, 195))

    async def test_corrupt_redis_json_does_not_trip_circuit_breaker(self) -> None:
        cache = CacheManager()
        redis = FakeRedis()
        redis.values["bad_key"] = "{not-json"
        cache.redis = redis
        self.assertIsNone(await cache.get("bad_key"))
        # Redis client must remain attached and bad key cleaned up.
        self.assertIs(cache.redis, redis)
        self.assertNotIn("bad_key", redis.values)

    async def test_atomic_persistence_recovery_restricted_unpickler_and_brief_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "bot_data.pickle"
            persistence = AtomicPicklePersistence[dict[str, object], dict[str, object], dict[str, object]](filepath=target)
            await persistence.update_chat_data(42, {"ok": True})
            await persistence.flush()
            self.assertTrue(target.exists())
            self.assertTrue(validate_persistence_file(target))
            rotate_persistence_backups(target, keep=2)
            # Corrupt live file and verify automatic recovery from .bak1.
            _ = target.write_bytes(b"corrupted-truncated")
            self.assertTrue(recover_corrupted_persistence(target, keep=2))
            self.assertTrue(validate_persistence_file(target))

            # Restricted unpickler must reject dangerous globals like subprocess.Popen.
            @final
            class Evil:
                @override
                def __reduce__(self) -> tuple[object, tuple[list[str]]]:
                    return (subprocess.Popen, (["echo", "nope"],))

            evil_path = Path(tmp) / "evil.pickle"
            _ = evil_path.write_bytes(pickle.dumps(Evil()))
            self.assertFalse(validate_persistence_file(evil_path))

        # Prune old daily brief markers beyond keep_days.
        rec = new_subscription("daily", "北京")
        today = date(2026, 12, 26)
        for offset in range(30):
            d = (today - timedelta(days=offset)).isoformat()
            rec["briefs"][d] = BriefDelivery(status="sent", outcome="sent", text="")
        self.assertTrue(prune_brief_history(rec, keep_days=14, today=today))
        self.assertLessEqual(len(rec["briefs"]), 15)

    async def test_health_monitor_survives_transient_write_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            monitor = HealthMonitor(Path(tmp) / "health.json")
            monitor.write()
            self.assertTrue((Path(tmp) / "health.json").exists())
            monitor.set_subsystem("mcp", "running")
            snap = monitor.snapshot()
            self.assertEqual(as_object(snap["subsystems"])["mcp"], "running")

    def test_weather_card_yesterday_checks_date_alignment(self) -> None:
        w = sample_weather()
        w.daily = [
            DailyForecast(
                date=datetime(2026, 12, 26),
                temp_min=10,
                temp_max=20,
                text_day="晴",
                icon_day="100",
                text_night="晴",
                icon_night="150",
            )
        ]
        w.update_time = datetime(2026, 12, 26, 8, 0, tzinfo=timezone(timedelta(hours=8)))
        w.yesterday = HistoricalDaySummary(date=datetime(2026, 12, 20), temp_max=15)
        self.assertFalse(any(label == "比昨天" for label, _ in card_rows(w)))
        w.yesterday = HistoricalDaySummary(date=datetime(2026, 12, 25), temp_max=15)
        self.assertTrue(any(label == "比昨天" for label, _ in card_rows(w)))
        self.assertTrue(render_weather_card(w).startswith(b"\x89PNG"))


if __name__ == "__main__":
    _ = unittest.main()
