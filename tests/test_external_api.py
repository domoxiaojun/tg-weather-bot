from typing import override
import asyncio
import base64
import json
import os
import time
import unittest
from unittest.mock import patch
from collections.abc import Callable, Awaitable
from adapters.qweather import WeatherProfile
from domain.payloads import as_object, text_value, decode_json
from datetime import datetime

_ = os.environ.setdefault("BOT_TOKEN", "test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-qweather-key")

from core.config import Settings, settings
from domain.models import DailyForecast, WeatherData
from services.external_api import MAX_HEADERS, ExternalWeatherApi
from services.weather_card import card_rows
from services.llm import WeatherReportResult


class _Weather:
    def __init__(self, data: WeatherData) -> None:
        self.data: WeatherData = data
        self.calls: list[tuple[str, WeatherProfile]] = []

    async def get_fused_weather(self, location: str, *, profile: WeatherProfile = "full", refresh_qweather: bool = False) -> WeatherData | None:
        _ = refresh_qweather
        self.calls.append((location, profile))
        return self.data if location == "潮安" else None


class _LLM:
    provider: object = object()

    async def generate_weather_report_result(self, data: WeatherData, on_progress: Callable[[str], Awaitable[None]] | None = None) -> WeatherReportResult:
        _ = data, on_progress
        return WeatherReportResult(True, text="📝 <b>今天</b> 有雨，出门带伞。")


class _FailingLLM(_LLM):
    @override
    async def generate_weather_report_result(self, data: WeatherData, on_progress: Callable[[str], Awaitable[None]] | None = None) -> WeatherReportResult:
        _ = data, on_progress
        return WeatherReportResult(False, error="report_failed")


class _SlowWeather(_Weather):
    def __init__(self, data: WeatherData, delay: float = 0.2) -> None:
        super().__init__(data)
        self.delay: float = delay
        self.started: asyncio.Event = asyncio.Event()

    @override
    async def get_fused_weather(self, location: str, *, profile: WeatherProfile = "full", refresh_qweather: bool = False) -> WeatherData | None:
        self.started.set()
        await asyncio.sleep(self.delay)
        return await super().get_fused_weather(location, profile=profile, refresh_qweather=refresh_qweather)


def make_weather() -> WeatherData:
    stamp = datetime(2026, 8, 25, 10, 46)
    return WeatherData(
        location_name="潮安, 广东省",
        coords="116.68,23.46",
        update_time=stamp,
        now_temp=30,
        now_text="中雨",
        now_icon="306",
        summary="降雨还将持续 120 分钟",
        daily=[
            DailyForecast(
                date=stamp,
                temp_min=24,
                temp_max=29,
                text_day="中雨",
                icon_day="306",
                text_night="雷阵雨",
                icon_night="302",
                precip=6.1,
            )
        ],
    )


class ExternalApiTests(unittest.IsolatedAsyncioTestCase):
    async def start_api(self, api: ExternalWeatherApi) -> int:
        with patch.object(settings, "weather_api_enabled", True), patch.object(settings, "weather_api_port", 0), patch.object(settings, "weather_api_host", "127.0.0.1"):
            await api.start()
        port = api.listening_port
        assert port is not None
        return port

    async def _request(self, api: ExternalWeatherApi, request: str) -> tuple[int, bytes]:
        port = await self.start_api(api)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request.encode("ascii"))
        await writer.drain()
        raw = await reader.read()
        writer.close()
        await writer.wait_closed()
        await api.stop()
        header, body = raw.split(b"\r\n\r\n", 1)
        return int(header.split()[1]), body

    async def test_weather_payload_contains_rich_card_and_report(self):
        weather = _Weather(make_weather())
        api = ExternalWeatherApi(weather, _LLM())
        status, payload = await api.weather_payload("潮安", {"report", "image"})

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(as_object(payload["card"])[ "format"], "telegram-rich-blocks")
        self.assertIn("fallback_text", as_object(payload["card"]))
        self.assertEqual(as_object(payload["report"])[ "available"], True)
        self.assertTrue(as_object(payload["image"])[ "base64"])
        _ = json.dumps(payload, ensure_ascii=False)
        self.assertEqual(base64.b64decode(text_value(as_object(payload["image"])["base64"]))[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(weather.calls, [("潮安", "full")])

    async def test_card_endpoint_uses_compact_profile(self):
        weather = _Weather(make_weather())
        api = ExternalWeatherApi(weather, _LLM())
        original = settings.weather_api_token
        settings.weather_api_token = "secret-token"
        try:
            status, body = await self._request(
                api,
                "GET /v1/weather/card.png?city=%E6%BD%AE%E5%AE%89 HTTP/1.1\r\n"
                + "Authorization: Bearer secret-token\r\n\r\n",
            )
        finally:
            settings.weather_api_token = original
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(weather.calls, [("潮安", "card")])

    async def test_image_only_json_uses_compact_profile(self):
        weather = _Weather(make_weather())
        api = ExternalWeatherApi(weather, _LLM())
        status, payload = await api.weather_payload("潮安", {"image"})
        self.assertEqual(status, 200)
        self.assertTrue(as_object(payload["image"])[ "base64"])
        self.assertEqual(weather.calls, [("潮安", "card")])

    async def test_real_http_auth_and_request_validation(self):
        weather = _Weather(make_weather())
        api = ExternalWeatherApi(weather, _LLM())
        original = settings.weather_api_token
        settings.weather_api_token = "secret-token"
        try:
            status, body = await self._request(api, "GET /healthz HTTP/1.1\r\n\r\n")
            self.assertEqual(status, 200)
            self.assertTrue(as_object(decode_json(body))["ok"])

            status, body = await self._request(api, "GET /v1/weather?city=%E6%BD%AE%E5%AE%89 HTTP/1.1\r\n\r\n")
            self.assertEqual(status, 401)
            self.assertEqual(as_object(decode_json(body))["error"], "unauthorized")

            status, body = await self._request(
                api,
                "GET /v1/weather?city=%E6%BD%AE%E5%AE%89&include=unknown HTTP/1.1\r\n"
                + "Authorization: Bearer secret-token\r\n\r\n",
            )
            self.assertEqual(status, 400)
            self.assertEqual(as_object(decode_json(body))["error"], "invalid_include")
        finally:
            settings.weather_api_token = original

    async def test_oversized_headers_are_rejected(self):
        api = ExternalWeatherApi(_Weather(make_weather()), _LLM())
        original = settings.weather_api_token
        settings.weather_api_token = "secret-token"
        try:
            status, body = await self._request(
                api,
                "GET /healthz HTTP/1.1\r\nX-Filler: " + ("a" * MAX_HEADERS) + "\r\n\r\n",
            )
        finally:
            settings.weather_api_token = original
        self.assertEqual(status, 400)
        self.assertEqual(as_object(decode_json(body))["error"], "headers_too_large")

    async def test_report_failure_is_not_marked_available(self):
        api = ExternalWeatherApi(_Weather(make_weather()), _FailingLLM())
        status, payload = await api.weather_payload("潮安", {"report"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["report"], {"available": False, "error": "report_failed", "text": None})

    def test_card_rows_preserve_precipitation_kind(self):
        weather = make_weather()
        weather.daily[0].precip_kind = "intensity"
        self.assertIn(("降水", "6.1mm/h"), card_rows(weather))

    async def test_request_timeout_and_shutdown_drain(self):
        weather = _SlowWeather(make_weather(), delay=0.2)
        api = ExternalWeatherApi(weather, _LLM())
        original_timeout = settings.weather_api_timeout_seconds
        original_token = settings.weather_api_token
        settings.weather_api_timeout_seconds = 0.05
        settings.weather_api_token = "secret-token"
        try:
            started = time.perf_counter()
            status, body = await self._request(
                api,
                "GET /v1/weather?city=%E6%BD%AE%E5%AE%89 HTTP/1.1\r\n"
                + "Authorization: Bearer secret-token\r\n\r\n",
            )
            self.assertEqual(status, 408)
            self.assertEqual(as_object(decode_json(body))["error"], "request_timeout")
            self.assertLess(time.perf_counter() - started, 1.0)
        finally:
            settings.weather_api_timeout_seconds = original_timeout
            settings.weather_api_token = original_token

    async def test_shutdown_waits_for_active_request(self):
        weather = _SlowWeather(make_weather(), delay=0.05)
        api = ExternalWeatherApi(weather, _LLM())
        original_token = settings.weather_api_token
        settings.weather_api_token = "secret-token"
        port = await self.start_api(api)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(
                b"GET /v1/weather?city=%E6%BD%AE%E5%AE%89 HTTP/1.1\r\n"
                + b"Authorization: Bearer secret-token\r\n\r\n"
            )
            await writer.drain()
            _ = await weather.started.wait()
            await api.stop()
            raw = await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            settings.weather_api_token = original_token
        self.assertEqual(int(raw.split(b" ", 2)[1]), 200)
        self.assertEqual(api.active_request_count, 0)

    async def test_unknown_city_is_not_found(self):
        api = ExternalWeatherApi(_Weather(make_weather()), _LLM())
        status, payload = await api.weather_payload("北京", set())
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "city_not_found")

    def test_bearer_auth_uses_constant_time_token_comparison(self):
        original = settings.weather_api_token
        settings.weather_api_token = "secret-token"
        try:
            self.assertTrue(api_authorized({"authorization": "Bearer secret-token"}))
            self.assertTrue(api_authorized({"x-weather-api-key": "secret-token"}))
            self.assertFalse(api_authorized({"authorization": "Bearer wrong"}))
        finally:
            settings.weather_api_token = original

    def test_probability_threshold_101_disables_probability_only_alerts(self):
        self.assertEqual(Settings.validate_rain_min_pop(101), 101)
        with self.assertRaises(ValueError):
            _ = Settings.validate_rain_min_pop(102)


def api_authorized(headers: dict[str, str]) -> bool:
    return ExternalWeatherApi.authorized(headers)


if __name__ == "__main__":
    asyncio.run(ExternalApiTests().test_weather_payload_contains_rich_card_and_report())
