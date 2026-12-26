"""Small, dependency-free internal HTTP API for another bot to call.

This intentionally uses :func:`asyncio.start_server` instead of adding a web
framework to the Telegram bot image.  The API shares the bot's event loop and
services, so provider/LLM caches and shutdown lifecycle remain consistent.
"""

from __future__ import annotations
from typing import final, Protocol, cast
from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator
from collections.abc import Awaitable, Callable
from adapters.qweather import WeatherProfile
from domain.models import WeatherData
from domain.payloads import ObjectMap
from services.health import HealthMonitor, check_health

import asyncio
import base64
import hmac
import json
from urllib.parse import parse_qs, quote, urlsplit

from loguru import logger

from core.config import settings
from services.chart_cache import chart_cache_key, render_chart_bytes_async
from services.llm import WeatherReportResult
from utils.formatter import format_weather_response
from utils.rich_formatter import build_weather_blocks


MAX_HEADERS = 16 * 1024
CONCURRENCY_ACQUIRE_TIMEOUT = 0.05
GRACEFUL_SHUTDOWN_TIMEOUT = 5.0
CARD_PNG_CACHE_TTL = 120.0
CARD_PNG_CACHE_MAX_ITEMS = 64


def _sanitize_log(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ")[:120]


class WeatherLookup(Protocol):
    async def get_fused_weather(self, location: str, *, profile: WeatherProfile = "full", refresh_qweather: bool = False) -> WeatherData | None: ...


class ReportGenerator(Protocol):
    @property
    def provider(self) -> object | None: ...
    async def generate_weather_report_result(self, data: WeatherData, on_progress: Callable[[str], Awaitable[None]] | None = None) -> WeatherReportResult: ...


def parse_weather_query(city: str | None, location: str | None, include: str = "") -> tuple[str, set[str]]:
    name = (city or location or "").strip()
    if not name:
        raise ValueError("missing_city")
    if len(name) > 100 or any(ord(c) < 32 for c in name):
        raise ValueError("city_too_long")
    parts = {part.strip().lower() for part in include.split(",") if part.strip()}
    if parts - {"report", "image"}:
        raise ValueError("invalid_include")
    return name, parts


class QueryCapacityError(Exception):
    """All shared HTTP/MCP query slots are busy."""


@final
class ExternalWeatherApi:
    """Token-protected HTTP surface for a separate chat-agent bot."""

    def __init__(self, weather_service: WeatherLookup, llm_service: ReportGenerator, *, health: HealthMonitor | None = None):
        self.health = health
        self.weather_service = weather_service
        self.llm_service = llm_service
        self._server: asyncio.Server | None = None
        self._semaphore = asyncio.Semaphore(settings.weather_api_max_concurrency)
        self._active_requests: set[asyncio.Task[object]] = set()
        self._stopping = False
        self._png_cache: dict[str, tuple[float, bytes]] = {}

    async def start(self) -> None:
        if not settings.weather_api_enabled:
            return
        self._stopping = False
        self._server = await asyncio.start_server(
            self._handle_client,
            settings.weather_api_host,
            settings.weather_api_port,
            limit=MAX_HEADERS,
        )
        addresses = ", ".join(str(cast(object, sock.getsockname())) for sock in self._server.sockets or [])
        logger.info("External weather API listening on {}", addresses)

    async def stop(self) -> None:
        self._stopping = True
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        self._server = None

        current = cast(asyncio.Task[object] | None, asyncio.current_task())
        active = [task for task in self._active_requests if task is not current and not task.done()]
        if not active:
            return
        _done, pending = await asyncio.wait(active, timeout=GRACEFUL_SHUTDOWN_TIMEOUT)
        for task in pending:
            _ = task.cancel()
        _ = await asyncio.gather(*pending, return_exceptions=True)

    @property
    def listening_port(self) -> int | None:
        if self._server is None or not self._server.sockets:
            return None
        address = cast(tuple[str, int], self._server.sockets[0].getsockname())
        return address[1]

    @property
    def active_request_count(self) -> int:
        return len(self._active_requests)

    @staticmethod
    def authorized(headers: dict[str, str]) -> bool:
        token = settings.weather_api_token
        if not token:
            return False
        authorization = headers.get("authorization", "")
        candidate = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        candidate = candidate or headers.get("x-weather-api-key", "")
        return bool(candidate) and hmac.compare_digest(candidate, token)

    @staticmethod
    def _response(
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> bytes:
        reason = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            404: "Not Found",
            405: "Method Not Allowed",
            408: "Request Timeout",
            429: "Too Many Requests",
            500: "Internal Server Error",
            503: "Service Unavailable",
        }.get(status, "Error")
        header_lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                header_lines.append(f"{k}: {v}")
        return ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii") + body

    @classmethod
    def _json_response(
        cls,
        status: int,
        payload: ObjectMap,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> bytes:
        return cls._response(
            status,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            extra_headers=extra_headers,
        )

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = cast(asyncio.Task[object] | None, asyncio.current_task())
        if len(self._active_requests) >= settings.weather_api_max_connections:
            try:
                await self._write(writer, self._json_response(503, {"ok": False, "error": "server_busy"}))
            except Exception:
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return
        if task is not None:
            self._active_requests.add(task)
        try:
            if self._stopping:
                await self._write(writer, self._json_response(503, {"ok": False, "error": "shutting_down"}))
                return
            await asyncio.wait_for(
                self._handle_request(reader, writer),
                timeout=settings.weather_api_timeout_seconds,
            )
        except asyncio.LimitOverrunError:
            await self._write(writer, self._json_response(400, {"ok": False, "error": "headers_too_large"}))
        except asyncio.TimeoutError:
            await self._write(writer, self._json_response(408, {"ok": False, "error": "request_timeout"}))
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            logger.exception("External weather API request failed")
            try:
                await self._write(writer, self._json_response(500, {"ok": False, "error": "internal_error"}))
            except Exception:
                pass
        finally:
            if task is not None:
                self._active_requests.discard(task)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        if len(raw_headers) > MAX_HEADERS:
            await self._write(writer, self._json_response(400, {"ok": False, "error": "headers_too_large"}))
            return
        lines = raw_headers.decode("latin-1").split("\r\n")
        request_line = lines[0].split()
        if len(request_line) != 3:
            await self._write(writer, self._json_response(400, {"ok": False, "error": "invalid_request"}))
            return
        method, target, _version = request_line
        headers: dict[str, str] = {}
        duplicate_auth = False
        for line in lines[1:]:
            if not line or ":" not in line:
                continue
            key, value = line.split(":", 1)
            lowered = key.strip().lower()
            if lowered in {"authorization", "x-weather-api-key"} and lowered in headers:
                duplicate_auth = True
            headers[lowered] = value.strip()

        if method.upper() != "GET":
            await self._write(writer, self._json_response(405, {"ok": False, "error": "method_not_allowed"}))
            return

        parsed = urlsplit(target)
        if parsed.path == "/healthz":
            status, health = await asyncio.to_thread(self.health_payload)
            await self._write(writer, self._json_response(status, health))
            return
        if duplicate_auth or not self.authorized(headers):
            logger.warning("External weather API auth rejected (401) path={}", _sanitize_log(parsed.path))
            await self._write(
                writer,
                self._json_response(
                    401,
                    {"ok": False, "error": "unauthorized"},
                    extra_headers={"WWW-Authenticate": "Bearer"},
                ),
            )
            return

        supported_paths = {"/v1/weather", "/v1/weather/report", "/v1/weather/card.png"}
        if parsed.path not in supported_paths:
            await self._write(writer, self._json_response(404, {"ok": False, "error": "not_found"}))
            return

        query = parse_qs(parsed.query, keep_blank_values=True)
        try:
            location, include = parse_weather_query(
                (query.get("city") or [None])[0], (query.get("location") or [None])[0],
                (query.get("include") or [""])[0],
            )
        except ValueError as error:
            await self._write(writer, self._json_response(400, {"ok": False, "error": str(error)}))
            return
        if parsed.path == "/v1/weather/report":
            include = {"report"}

        try:
            async with self.query_slot():
                if parsed.path == "/v1/weather/card.png":
                    status, body, content_type = await self.card_image(location)
                    await self._write(writer, self._response(status, body, content_type))
                    return
                status, payload = await self.weather_payload(location, include)
                await self._write(writer, self._json_response(status, payload))
        except QueryCapacityError:
            await self._write(writer, self._json_response(429, {"ok": False, "error": "too_many_requests"}))

    def health_payload(self) -> tuple[int, ObjectMap]:
        healthy, status = check_health(self.health.path) if self.health is not None else (True, "ok")
        return (200 if healthy else 503), {"ok": healthy, "service": "weather-api", "status": status}

    @asynccontextmanager
    async def query_slot(self) -> AsyncGenerator[None]:
        try:
            _ = await asyncio.wait_for(self._semaphore.acquire(), timeout=CONCURRENCY_ACQUIRE_TIMEOUT)
        except TimeoutError as error:
            raise QueryCapacityError from error
        try:
            yield
        finally:
            self._semaphore.release()

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, response: bytes) -> None:
        writer.write(response)
        await writer.drain()

    async def _fetch(self, location: str, *, profile: WeatherProfile = "full", timeout: float | None = None):
        return await asyncio.wait_for(
            self.weather_service.get_fused_weather(location, profile=profile),
            timeout=timeout if timeout is not None else settings.weather_api_timeout_seconds,
        )

    @staticmethod
    def _remaining(deadline: float) -> float:
        return max(0.0, deadline - asyncio.get_running_loop().time())

    @staticmethod
    def _report_payload(result: WeatherReportResult) -> ObjectMap:
        if result.available and result.text:
            return {"available": True, "text": result.text}
        return {"available": False, "error": result.error or "report_failed", "text": None}

    async def _render_card_cached(self, data: WeatherData, *, timeout: float) -> bytes:
        from datetime import datetime, timezone

        as_of = datetime.now(timezone.utc)
        key = chart_cache_key(data, "card", as_of=as_of)
        now = asyncio.get_running_loop().time()
        cached = self._png_cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
        rendered = await asyncio.wait_for(
            render_chart_bytes_async(data, "card", as_of=as_of),
            timeout=timeout,
        )
        if not rendered:
            raise RuntimeError("card render returned empty bytes")
        if len(self._png_cache) >= CARD_PNG_CACHE_MAX_ITEMS:
            expired = [k for k, (exp, _b) in self._png_cache.items() if exp <= now]
            for k in expired:
                _ = self._png_cache.pop(k, None)
            if len(self._png_cache) >= CARD_PNG_CACHE_MAX_ITEMS:
                _ = self._png_cache.pop(next(iter(self._png_cache)), None)
        self._png_cache[key] = (now + CARD_PNG_CACHE_TTL, rendered)
        return rendered

    async def weather_payload(self, location: str, include: set[str]) -> tuple[int, ObjectMap]:
        deadline = asyncio.get_running_loop().time() + settings.weather_api_timeout_seconds
        try:
            profile = "card" if include == {"image"} else "full"
            data = await self._fetch(location, profile=profile, timeout=self._remaining(deadline))
        except asyncio.TimeoutError:
            return 408, {"ok": False, "error": "weather_timeout"}
        except Exception:
            logger.exception("Weather API provider request failed for {}", _sanitize_log(location))
            return 503, {"ok": False, "error": "weather_provider_unavailable"}
        if data is None:
            return 404, {"ok": False, "error": "city_not_found", "city": location}

        card: ObjectMap = {
            "format": "telegram-rich-blocks",
            "blocks": build_weather_blocks(data),
            "fallback_text": format_weather_response(data),
            "image_path": f"/v1/weather/card.png?city={quote(location, safe='')}",
        }
        payload: ObjectMap = {
            "ok": True,
            "location": data.location_name,
            "updated_at": data.update_time.isoformat(),
            "card": card,
            "weather": data.model_dump(mode="json"),
        }
        if "image" in include:
            try:
                image = await self._render_card_cached(data, timeout=self._remaining(deadline))
            except asyncio.TimeoutError:
                return 408, {"ok": False, "error": "image_timeout"}
            payload["image"] = {
                "media_type": "image/png",
                "base64": base64.b64encode(image).decode("ascii"),
            }
        if "report" in include:
            if self.llm_service.provider is None:
                payload["report"] = {"available": False, "error": "report_unavailable", "text": None}
            else:
                try:
                    result = await asyncio.wait_for(
                        self.llm_service.generate_weather_report_result(data), timeout=self._remaining(deadline),
                    )
                    payload["report"] = self._report_payload(result)
                except asyncio.TimeoutError:
                    payload["report"] = {"available": False, "error": "report_timeout", "text": None}
                except Exception:
                    logger.exception("Weather API report generation failed for {}", _sanitize_log(location))
                    payload["report"] = {"available": False, "error": "report_failed", "text": None}
        return 200, payload

    async def card_image(self, location: str) -> tuple[int, bytes, str]:
        deadline = asyncio.get_running_loop().time() + settings.weather_api_timeout_seconds
        try:
            data = await self._fetch(location, profile="card", timeout=self._remaining(deadline))
        except asyncio.TimeoutError:
            return 408, b"weather_timeout", "text/plain; charset=utf-8"
        except Exception:
            logger.exception("Weather card provider request failed for {}", _sanitize_log(location))
            return 503, b"weather_provider_unavailable", "text/plain; charset=utf-8"
        if data is None:
            return 404, b"city_not_found", "text/plain; charset=utf-8"
        try:
            png = await self._render_card_cached(data, timeout=self._remaining(deadline))
        except asyncio.TimeoutError:
            return 408, b"image_timeout", "text/plain; charset=utf-8"
        return 200, png, "image/png"

__all__ = ["ExternalWeatherApi"]
