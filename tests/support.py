"""Typed local transports and weather services; never contact a real provider."""
from collections.abc import Awaitable, Callable, Generator
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timezone
from typing import final, cast
from urllib.parse import parse_qs
from unittest.mock import AsyncMock, patch

import httpx
from telegram import CallbackQuery, Chat, InlineQuery, Location, Message, Update, User
from telegram.ext import ApplicationBuilder, ExtBot, JobQueue
from telegram.request import HTTPXRequest

from adapters.qweather import WeatherProfile
from core.contexts import BotApplication, BotContext, context_types
from core.config import settings
from domain.locations import GeoLocation, parse_geo_location
from domain.models import TideForecast, TideStation, TropicalStorm, WeatherData
from domain.payloads import ObjectMap, as_object, decode_json
from services.llm import WeatherReportResult


def await_arguments(spy: AsyncMock) -> tuple[tuple[object, ...], ObjectMap]:
    call = spy.await_args
    assert call is not None, "the expected async call was not made"
    return cast(tuple[object, ...], call.args), as_object(cast(object, call.kwargs))


@contextmanager
def override_settings(**values: object) -> Generator[None, None, None]:
    with ExitStack() as stack:
        for name, value in values.items():
            _ = stack.enter_context(patch.object(settings, name, value))
        yield


@final
class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.fail = False
        self.race_value: str | None = None
        self.conditionals: list[bool] = []

    async def ping(self) -> bool:
        return True

    async def get(self, name: str) -> str | None:
        if self.fail:
            raise ConnectionError("offline")
        value = self.values.get(name)
        if value is None and self.race_value is not None:
            self.values[name] = self.race_value
            self.race_value = None
        return value

    async def set(self, name: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool | None:
        _ = ex
        if self.fail:
            raise ConnectionError("offline")
        self.conditionals.append(nx)
        if nx and name in self.values:
            return None
        self.values[name] = value
        return True

    async def setex(self, name: str, time: int, value: str) -> bool:
        return bool(await self.set(name, value, ex=time))

    async def delete(self, name: str) -> int:
        if self.fail:
            raise ConnectionError("offline")
        return int(self.values.pop(name, None) is not None)

    async def aclose(self) -> None:
        pass


def sample_weather() -> WeatherData:
    return WeatherData(
        location_name="珠海, 广东省", coords="113.57,22.27",
        update_time=datetime.now(timezone.utc), timezone="Asia/Shanghai",
        now_temp=27, now_text="多云", now_icon="101", summary="未来两小时不会下雨",
    )


@final
class FakeGeo:
    def __init__(self, weather: WeatherData | None) -> None:
        coords = (weather.coords if weather else "113.57,22.27").split(",")
        self.geo: GeoLocation | None = parse_geo_location({
            "id": "101", "name": "珠海", "adm1": "广东省", "lon": coords[0], "lat": coords[1], "tz": "Asia/Shanghai",
        })
        self.tide_stations: list[TideStation] = []
        self.tide_forecast: TideForecast | None = None

    async def get_geo_location(self, location: str) -> GeoLocation | None:
        _ = location
        return self.geo

    async def get_geo_candidates(self, location: str, limit: int = 4) -> list[GeoLocation]:
        _ = location, limit
        return []

    async def get_active_storms(self, basin: str = "NP") -> list[TropicalStorm]:
        _ = basin
        return []

    async def get_tide_stations(self, lon: float, lat: float, limit: int = 5) -> list[TideStation]:
        _ = lon, lat
        return self.tide_stations[:limit]

    async def get_tide(self, station: TideStation, target_date: date | None = None) -> TideForecast | None:
        _ = station, target_date
        return self.tide_forecast


@final
class FakeWeather:
    def __init__(self, weather: WeatherData | None) -> None:
        self.weather = weather
        self.qweather = FakeGeo(weather)
        self.locations: list[str] = []
        self.error: Exception | None = None

    async def get_fused_weather(self, location: str, *, profile: WeatherProfile = "full", refresh_qweather: bool = False) -> WeatherData | None:
        _ = profile, refresh_qweather
        self.locations.append(location)
        if self.error is not None:
            raise self.error
        return self.weather

    async def aclose(self) -> None:
        pass


@final
class FakeReports:
    def __init__(self, result: WeatherReportResult | None = None) -> None:
        self.provider: object | None = object()
        self.result = result or WeatherReportResult(True, text="🌤 今天多云。")
        self.calls = 0

    def preview_stream_text(self, partial: str) -> str:
        return partial

    async def generate_weather_report_result(self, data: WeatherData, on_progress: Callable[[str], Awaitable[None]] | None = None, *, target_date: date | None = None) -> WeatherReportResult:
        _ = data, on_progress, target_date
        self.calls += 1
        return self.result

    async def generate_weather_report(self, data: WeatherData, on_progress: Callable[[str], Awaitable[None]] | None = None) -> str:
        return (await self.generate_weather_report_result(data, on_progress)).text or "生成失败"

    async def aclose(self) -> None:
        pass


@final
class TelegramHarness:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ObjectMap]] = []
        self.errors: dict[str, tuple[int, str]] = {}
        self.once_errors: set[str] = set()
        self.next_message_id = 1
        request = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(self.respond)})
        self.bot = ExtBot[int]("123:test-token", request=request)
        self.app: BotApplication = (
            ApplicationBuilder().bot(self.bot).context_types(context_types())
            .job_queue(JobQueue[BotContext]()).build()
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        payload: ObjectMap = {}
        content_type = str(cast(object, request.headers.get("content-type", "")))
        if "multipart/form-data" in content_type and "boundary=" in content_type:
            boundary = content_type.split("boundary=", 1)[1].strip().strip('"').encode("ascii")
            for part in request.content.split(b"--" + boundary):
                if b"Content-Disposition:" not in part or b"\r\n\r\n" not in part:
                    continue
                head_raw, body_raw = part.split(b"\r\n\r\n", 1)
                body_raw = body_raw.removesuffix(b"\r\n")
                head = head_raw.decode("utf-8", errors="ignore")
                if 'name="' not in head:
                    continue
                name = head.split('name="', 1)[1].split('"', 1)[0]
                if 'filename="' in head:
                    payload[name] = f"<file:{len(body_raw)}B>"
                else:
                    raw = body_raw.decode("utf-8", errors="replace")
                    try:
                        payload[name] = decode_json(raw)
                    except ValueError:
                        payload[name] = raw
        else:
            for key, values in parse_qs(request.content.decode()).items():
                raw = values[0]
                try:
                    payload[key] = decode_json(raw)
                except ValueError:
                    payload[key] = raw
        if endpoint == "getMe":
            result: object = {"id": 1, "is_bot": True, "first_name": "Domo", "username": "DomoWeatherBot"}
        else:
            self.calls.append((endpoint, payload))
            if endpoint in self.errors:
                code, description = self.errors[endpoint]
                if endpoint in self.once_errors:
                    del self.errors[endpoint]
                    self.once_errors.remove(endpoint)
                return httpx.Response(code, json={"ok": False, "error_code": code, "description": description})
            if endpoint == "answerGuestQuery":
                result = {"inline_message_id": "guest-inline-message"}
            elif endpoint.startswith("send") or endpoint.startswith("edit"):
                result = {
                    "message_id": self.next_message_id, "date": 1,
                    "chat": {"id": payload.get("chat_id", 42), "type": "private"},
                    "text": payload.get("text", ""),
                    "rich_message": payload.get("rich_message"),
                    "photo": [{"file_id": "photo-1", "file_unique_id": "photo-1", "width": 100, "height": 100}] if endpoint == "sendPhoto" else [],
                }
                self.next_message_id += 1
            else:
                result = True
        return httpx.Response(200, json={"ok": True, "result": result})

    async def start(self) -> None:
        await self.bot.initialize()

    async def close(self) -> None:
        await self.bot.shutdown()

    def context(self, chat_id: int | None = 42, *, user_id: int = 42) -> BotContext:
        return BotContext(self.app, chat_id=chat_id, user_id=user_id)

    def message(
        self,
        text: str = "",
        *,
        thread_id: int | None = None,
        guest: str | None = None,
        reply: Message | None = None,
        chat_id: int = 42,
        user_id: int = 42,
    ) -> Message:
        message = Message(
            message_id=1, date=datetime.now(timezone.utc), text=text,
            chat=Chat(chat_id, "private" if chat_id > 0 else "supergroup"),
            from_user=User(user_id, "User", False), message_thread_id=thread_id,
            is_topic_message=True if thread_id is not None else None,
            guest_query_id=guest, reply_to_message=reply,
        )
        message.set_bot(self.bot)
        return message

    def inline_update(self, text: str, location: Location | None = None) -> Update:
        query = InlineQuery("inline-query-1", User(42, "User", False), text, "", location=location)
        query.set_bot(self.bot)
        return Update(1, inline_query=query)

    def callback_update(
        self,
        data: str,
        *,
        inline: bool = False,
        message: Message | None = None,
        chat_id: int = 42,
        user_id: int = 42,
    ) -> Update:
        query = CallbackQuery(
            "callback-1", User(user_id, "User", False), "chat-instance", data=data,
            message=(message or self.message(chat_id=chat_id, user_id=user_id)) if not inline else None,
            inline_message_id="inline-1" if inline else None,
        )
        query.set_bot(self.bot)
        return Update(1, callback_query=query)

    def payloads(self, endpoint: str) -> list[ObjectMap]:
        return [as_object(payload) for name, payload in self.calls if name == endpoint]
