"""Real Streamable HTTP requests with isolated credentials and offline providers."""
import base64
import hashlib
import json
import os
import secrets
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import final, override
from unittest.mock import patch

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, ImageContent, TextContent

from domain.models import TideForecast, TideStation, TropicalStorm
from domain.payloads import ObjectMap, decode_json
from services.external_api import ExternalWeatherApi
from services.fusion import WeatherFusionService
from services.mcp_http import WeatherMCPListener, load_digests
from services.weather_card import render_weather_card
from tests.support import FakeReports, FakeWeather, override_settings, sample_weather


def text_value(result: CallToolResult) -> object:
    block = result.content[0]
    assert isinstance(block, TextContent)
    return decode_json(block.text)


@final
class WeatherMCPTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.stack = ExitStack()
        self.directory = tempfile.TemporaryDirectory()
        self.token = secrets.token_urlsafe(32)
        self.other = secrets.token_urlsafe(32)
        self.file = Path(self.directory.name) / "tokens.json"
        self.sample = sample_weather()
        self.fake = FakeWeather(self.sample)
        self.reports = FakeReports()
        with override_settings(weather_api_max_concurrency=1):
            self.api = ExternalWeatherApi(self.fake, self.reports)
        self.weather = WeatherFusionService()
        self.listener = WeatherMCPListener(self.api, self.weather)

    @override
    async def asyncSetUp(self) -> None:
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.stack.close)
        self.addAsyncCleanup(self.weather.aclose)
        self.write_tokens(self.token, self.other)
        _ = self.stack.enter_context(override_settings(
            weather_mcp_enabled=True, weather_mcp_host="127.0.0.1", weather_mcp_port=0,
            weather_mcp_tokens_file=str(self.file), weather_mcp_public_origin="https://weather.example.com",
            enable_weather_plots=True, enable_typhoon_alerts=True, enable_tide=True,
        ))
        await self.listener.start()
        self.addAsyncCleanup(self.listener.stop)

    def write_tokens(self, *tokens: str) -> None:
        _ = self.file.write_text(json.dumps({f"agent-{i}": hashlib.sha256(t.encode()).hexdigest() for i,t in enumerate(tokens)}))

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.listener.port}/mcp"

    def http(self, token: str) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}", "Host": "weather.example.com"}, trust_env=False)

    async def test_auth_origin_and_rotation(self) -> None:
        async with self.http(self.token) as http:
            for headers, status in (({"Authorization": ""}, 401), ({"Authorization": "Bearer wrong"}, 401),
                                    ({"Origin": "https://elsewhere.invalid"}, 403)):
                self.assertEqual((await http.post(self.url, json={}, headers=headers)).status_code, status)
        await self.listener.stop()
        self.write_tokens(self.other)
        await self.listener.start()
        async with self.http(self.token) as retired, self.http(self.other) as active:
            self.assertEqual((await retired.post(self.url, json={})).status_code, 401)
            async with Client(streamable_http_client(self.url, http_client=active)) as client:
                self.assertFalse((await client.call_tool("weather_health", {})).is_error)
        for contents in ("{}", '{"agent":"invalid"}'):
            _ = self.file.write_text(contents)
            with self.assertRaises(ValueError):
                _ = load_digests(self.file)

    async def test_full_catalog_over_http(self) -> None:
        geo: ObjectMap = {"id":"1", "lon":"113.57", "lat":"22.27", "name":"珠海"}
        station = TideStation(id="port", name="港口")
        forecast = TideForecast(station=station, date=self.sample.update_time)
        storm = TropicalStorm(id="storm", name="测试")
        png = render_weather_card(self.sample)
        for method, value in (("get_geo_location", geo), ("get_geo_candidates", [geo]),
                              ("get_tide_stations", [station]), ("get_tide", forecast),
                              ("get_storm_list", [{"id": "storm"}]), ("get_storm_detail", storm),
                              ("get_active_storms", [storm]), ("get_weather", self.sample)):
            _ = self.stack.enter_context(patch.object(self.weather.qweather, method, return_value=value))
        _ = self.stack.enter_context(patch.object(self.weather, "get_fused_weather", return_value=self.sample))
        _ = self.stack.enter_context(patch("services.mcp_tools.render_chart_bytes_async", return_value=png))
        _ = self.stack.enter_context(patch("services.mcp_tools.render_tide_chart_async", return_value=png))
        _ = self.stack.enter_context(patch("services.mcp_tools.render_typhoon_chart_async", return_value=png))
        _ = self.stack.enter_context(patch("services.external_api.render_compare_card_async", return_value=png))
        second = self.sample.model_copy(update={"location_name": "北京", "coords": "116.40,39.90", "now_temp": 21})

        async def _fake_get_fused(location: str, *, profile: str = "full", refresh_qweather: bool = False):
            _ = profile, refresh_qweather
            self.fake.locations.append(location)
            return second if "北京" in location else self.sample

        _ = self.stack.enter_context(patch.object(self.fake, "get_fused_weather", side_effect=_fake_get_fused))
        station_arg = station.model_dump(mode="json")
        cases: dict[str, ObjectMap] = {
            "weather_health": {}, "weather_get": {"city": "珠海", "include": "report,image"},
            "weather_report": {"location": "珠海"}, "weather_card_png": {"city": "珠海"},
            "weather_compare": {"cities": "珠海,北京"}, "weather_compare_png": {"cities": "珠海,北京"},
            "weather_data": {"location": "珠海"}, "location_lookup": {"location": "珠海"},
            "location_search": {"location": "珠海"}, "storm_list": {}, "storm_active": {},
            "storm_detail": {"storm_id":"storm"}, "tide_stations": {"lon":113.57, "lat":22.27},
            "tide_forecast": {"station":station_arg, "date":"2026-12-02"},
            "weather_chart_png": {"location":"珠海", "kind":"daily"},
            "tide_chart_png": {"station":station_arg}, "storm_track_png": {"storm_id":"storm"},
        }
        async with self.http(self.token) as http, Client(streamable_http_client(self.url, http_client=http)) as client:
            self.assertEqual(client.protocol_version, "2026-07-28")
            self.assertEqual({tool.name for tool in (await client.list_tools()).tools}, set(cases))
            for name, arguments in cases.items():
                with self.subTest(name=name):
                    result = await client.call_tool(name, arguments)
                    self.assertFalse(result.is_error, str(result.content)[:150])
                    if name.endswith("_png"):
                        image = result.content[0]
                        assert isinstance(image, ImageContent)
                        self.assertEqual(image.mime_type, "image/png")
                        self.assertEqual(base64.b64decode(image.data), png)
                    elif name == "weather_get":
                        self.assertEqual(self.fake.locations, ["珠海"])
                        _, expected = await self.api.weather_payload("珠海", {"report", "image"})
                        self.assertEqual(text_value(result), expected)
            for name, args in (("weather_get", {"include":"other", "city":"珠海"}),
                               ("tide_stations", {"lon":181,"lat":22}), ("storm_track_png", {"storm_id":"storm","user_lat":2})):
                self.assertTrue((await client.call_tool(name,args)).is_error)
            with override_settings(enable_tide=False):
                self.assertTrue((await client.call_tool("tide_stations", cases["tide_stations"])).is_error)
            async with self.api.query_slot():
                busy = await client.call_tool("weather_get", {"city":"珠海"})
                self.assertEqual(text_value(busy), {"ok":False, "error":"too_many_requests"})
            with override_settings(weather_mcp_max_content_bytes=100):
                too_big = await client.call_tool("weather_card_png", {"city": "珠海"})
                self.assertEqual(text_value(too_big), {"ok": False, "error": "result_too_large"})
            self.reports.provider = None
            partial = await client.call_tool("weather_report", {"city":"珠海"})
            self.assertFalse(partial.is_error)
            self.assertIn('"report_unavailable"', json.dumps(text_value(partial)))
