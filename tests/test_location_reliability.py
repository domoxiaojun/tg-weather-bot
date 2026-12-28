"""The two providers must agree on the effective query coordinates."""
import os

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

import unittest
from datetime import datetime, timezone, tzinfo
from typing import ClassVar, Self, override
from unittest.mock import patch

import httpx

from core.handlers.common import parse_weather_request
from domain.payloads import ObjectMap
from services.fusion import WeatherFusionService
from tests.support import FakeRedis, override_settings, sample_weather
from utils.cache import CacheManager


class LocationTests(unittest.IsolatedAsyncioTestCase):
    async def test_grid_and_city_queries_use_identical_coordinates_for_both_sources(self) -> None:
        for query, expected in (("100.123456,30.654321", "100.123456,30.654321"), ("示例城市", "100.000000,30.000000")):
            with self.subTest(query=query), override_settings(enable_caiyun_api=True, caiyun_mode="fusion", caiyun_api_token="test", qweather_auth_mode="api_key", grid_weather_distance_km=5.0):
                service = WeatherFusionService()
                await service.qweather.client.aclose()
                await service.caiyun.client.aclose()
                requests: list[httpx.Request] = []
                def qweather(request: httpx.Request) -> httpx.Response:
                    requests.append(request)
                    path = request.url.path
                    if path.endswith("city/lookup"):
                        result: ObjectMap = {"code": "200", "location": [{"id": "101", "name": "示例城市", "lon": "100", "lat": "30", "tz": "Asia/Shanghai"}]}
                    elif "/weather/v1/current/" in path:
                        result = {
                            "validTime": "2026-11-04T08:00:00+08:00",
                            "condition": {"text": "晴", "code": "100"},
                            "temperature": {"value": 20.0, "unit": "°C"},
                        }
                    elif path.endswith("/now"):
                        result = {"code": "200", "updateTime": "2026-11-04T08:00:00+08:00", "now": {"temp": "20", "text": "晴", "icon": "100"}}
                    else:
                        result = {"code": "200", "days": [], "daily": [], "indexes": [], "alerts": []}
                    return httpx.Response(200, json=result)
                def caiyun(request: httpx.Request) -> httpx.Response:
                    requests.append(request)
                    return httpx.Response(200, json={"status": "ok", "timezone": "Asia/Shanghai", "result": {"realtime": {"temperature": 21, "skycon": "CLEAR_DAY"}}})
                service.qweather.client = httpx.AsyncClient(transport=httpx.MockTransport(qweather))
                service.caiyun.client = httpx.AsyncClient(transport=httpx.MockTransport(caiyun))
                cache = CacheManager()
                cache.redis = FakeRedis()
                try:
                    with patch("utils.cache.cache", cache):
                        data = await service.get_fused_weather(query, profile="card")
                    assert data is not None
                    self.assertEqual(data.coords, expected)
                    cy_request = next(r for r in requests if r.url.host == "api.caiyunapp.com")
                    self.assertIn(f"/{expected}/weather", cy_request.url.path)
                    air = next(r for r in requests if "/airquality/" in r.url.path)
                    lon, lat = expected.split(",")
                    self.assertTrue(air.url.path.endswith(f"/{lat}/{lon}"))
                    # Weather API v1 unifies city and grid coordinates under /weather/v1/current/{lat}/{lon}.
                    now = next(r for r in requests if "/weather/v1/current/" in r.url.path)
                    self.assertTrue(now.url.path.endswith(f"/{lat}/{lon}"))
                finally:
                    await service.aclose()
                    await cache.close()

    async def test_warning_feed_only_confirms_authoritative_lookups(self) -> None:
        service = WeatherFusionService()
        self.addAsyncCleanup(service.aclose)
        response: ObjectMap = {}

        async def component(_cache_key: str, endpoint: str, *_args: object, **_kwargs: object) -> ObjectMap | None:
            if endpoint.endswith("/now") or "/weather/v1/current/" in endpoint:
                return {"now": {"temp": "20", "text": "晴", "icon": "100"}}
            if endpoint.startswith("/weatheralert/"):
                return response or None
            return None

        cases: list[tuple[ObjectMap, bool]] = [
            ({}, False), ({"__qweather_data_unavailable__": True}, False),
            ({"metadata": {"zeroResult": True}}, True), ({"alerts": []}, True),
            ({"alerts": [{"id": "test", "headline": "暴雨"}]}, True),
        ]
        with patch.object(service.qweather, "_cached_request", side_effect=component):
            for response, observed in cases:
                data = await service.qweather.get_weather("珠海", profile="card", loc_info={
                    "id": "101", "name": "珠海", "lat": "22.27", "lon": "113.57", "adm1": "广东", "tz": "Asia/Shanghai",
                })
                assert data is not None
                self.assertEqual("qweather" in data.observed_warning_feeds, observed)
                if data.alerts:
                    self.assertIsNone(data.alerts[0].pub_time)

    def test_dates_follow_location_timezone_and_configured_fallback(self) -> None:
        class Clock(datetime):
            instant: ClassVar[datetime] = datetime(2026, 11, 4, 1, tzinfo=timezone.utc)
            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> Self:
                return cls.fromtimestamp(cls.instant.timestamp(), tz)
        weather = sample_weather()
        weather.update_time = Clock.instant
        weather.timezone = "America/Los_Angeles"
        with patch("domain.models.datetime", Clock), override_settings(timezone="Asia/Shanghai"):
            self.assertEqual(parse_weather_request(["洛杉矶", "2026-11-04"], weather)[2], 1)
            weather.timezone = None
            self.assertEqual(parse_weather_request(["上海", "2026-11-04"], weather)[2], 0)
            # A cached observation from yesterday does not change what 'today' means.
            weather.update_time = datetime(2026, 11, 3, 8, tzinfo=timezone.utc)
            self.assertEqual(parse_weather_request(["上海", "今天"], weather)[2], 1)
